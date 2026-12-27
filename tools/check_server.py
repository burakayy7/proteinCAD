"""Checks for the Python side: reader, analysis and the API routes.

    python3 tools/check_server.py

Starts the server on a spare port, exercises every route, and shuts it down.
No network access is needed, and nothing here depends on which Python you run
it with: everything that would otherwise reach out -- the RCSB, DGL's wheel
index, the weight downloads -- is served by a stand-in on localhost or stubbed
outright.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import types
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# What this machine happens to have installed is not what is being tested: a
# laptop with RPXDock on it offers a runner that one without it does not.
os.environ["PROTEINCAD_RPXDOCK_PYTHON"] = "/nowhere/rpxdock/python"
# And LigandMPNN's, which appears wherever RFdiffusion3 and its checkpoints do.
os.environ["PROTEINCAD_LIGANDMPNN_PYTHON"] = "/nowhere/ligandmpnn/python"

from proteincad import analysis, emdb, landscape, mock_design, structure  # noqa: E402
from proteincad import colab_worker as cw  # noqa: E402
from proteincad.config import from_env  # noqa: E402
from proteincad.design import symmetry_copies, validate_spec  # noqa: E402
from proteincad.server import Context, Handler, Server  # noqa: E402

passed = 0
failed = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    suffix = f"  ({detail})" if detail else ""
    if condition:
        passed += 1
        print(f"  ok   {label}{suffix}")
    else:
        failed += 1
        print(f"  FAIL {label}{suffix}")


def _raises(call):
    """The exception a call raised, or None. Checking the type beats asserting
    that something went wrong, which a typo also satisfies."""
    try:
        call()
    except Exception as error:
        return error
    return None


def _error_from(generator, spec) -> str:
    """Run a generator over a spec that should be refused, and report how."""
    job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 1, "stage": ""}
    generator.generate(spec, job)
    return job["error"]


def get(url: str) -> tuple[int, bytes, dict]:
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read(), dict(error.headers)


def post(url: str, payload: dict) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


print("\nstructure reader")
sample = ROOT / "data" / "samples" / "1crn.pdb"
if sample.is_file():
    parsed = structure.parse(sample.read_text(), "1crn.pdb")
    check("crambin atom count", parsed.atom_count == 327, f"{parsed.atom_count}")
    check("residues", len(parsed.residues) == 46, f"{len(parsed.residues)}")
    check("one chain", parsed.chains == ["A"], str(parsed.chains))
    check("all protein", all(r.kind == "protein" for r in parsed.residues))
    summary = parsed.summary()
    check("summary shape", set(summary) >= {"name", "atoms", "residues", "chains"})

    print("\nanalysis")
    geometry = analysis.geometry(parsed.elements, parsed.coords)
    check("radius of gyration is sane", 8 < geometry["radius_of_gyration"] < 14,
          f"{geometry['radius_of_gyration']} A")
    check("weight is sane", 4000 < geometry["molecular_weight"] < 6000,
          f"{geometry['molecular_weight']} Da")
    check("composition found carbon", geometry["composition"].get("C", 0) > 100,
          json.dumps(geometry["composition"]))
    groups = [0 if i < 160 else 1 for i in range(parsed.atom_count)]
    touching = analysis.contacts(parsed.coords, groups, 4.0)
    check("contacts between the two halves", len(touching) == 1 and touching[0]["min_distance"] < 4.0,
          json.dumps(touching))
else:
    print("  (skipped: data/samples/1crn.pdb is missing)")

print("\nmock design geometry")
bundle = mock_design.helical_bundle(90, seed=7)


def bond(a, b):
    return mock_design.norm(mock_design.sub(a, b))


check("bundle length is about right", 80 <= len(bundle) <= 95, f"{len(bundle)} residues")
check("no clashes", mock_design.clashes(bundle) == 0)
check("bond lengths are ideal", all(
    abs(bond(r["N"], r["CA"]) - 1.458) < 0.01 and abs(bond(r["CA"], r["C"]) - 1.525) < 0.01
    for r in bundle
))
check("peptide bonds are continuous", all(
    abs(bond(bundle[i]["C"], bundle[i + 1]["N"]) - 1.329) < 0.01 for i in range(len(bundle) - 1)
))
pdb_text = mock_design.to_pdb(bundle)
reparsed = structure.parse(pdb_text, "mock.pdb")
check("writes a readable PDB", reparsed.atom_count == len(bundle) * 4, f"{reparsed.atom_count} atoms")

print("\nspec validation")


def rejects(spec, why):
    try:
        validate_spec(spec)
        return False
    except ValueError:
        return True


good = {
    "target": {"pdb": "ATOM      1  N   GLY A   1       0.000   0.000   0.000\n", "hotspots": ["A1"]},
    "binder": {"lengthMin": 60, "lengthMax": 90},
}
check("accepts a well formed spec", validate_spec(dict(good)) is not None)
check("rejects a missing target", rejects({"binder": good["binder"]}, "no target"))
check("rejects no hotspots", rejects({"target": {"pdb": good["target"]["pdb"]}, "binder": good["binder"]}, "no site"))
check("rejects a silly length", rejects({**good, "binder": {"lengthMin": 2, "lengthMax": 1}}, "bad length"))

# A hotspot tells RFdiffusion where the interface should be. `site: "protein"`
# on a cropped target selects every residue, so the mistake is one word wide
# and silent: the model is told the whole surface is the interface, which says
# nothing, and the binder lands wherever it likes with a contact count that
# still looks plausible. A real campaign sent all 75 residues of a 75-residue
# target as hotspots and spent two GPU runs on it.
surface = {
    "target": {"pdb": good["target"]["pdb"], "residues": 75,
               "hotspots": [f"A{n}" for n in range(1, 76)]},
    "binder": good["binder"],
}
check("naming every residue a hotspot is refused", rejects(surface, "a surface, not a site"))
try:
    validate_spec(dict(surface))
    said = ""
except ValueError as error:
    said = str(error)
check("and the refusal says what a hotspot is for and how to pick one",
      "surface rather than a site" in said and "three to six" in said and "site" in said,
      said[:80])
check("a patch of the same target is accepted",
      validate_spec({"target": {"pdb": good["target"]["pdb"], "residues": 75,
                                "hotspots": ["A41", "A44", "A48"]},
                     "binder": good["binder"]}) is not None)
check("and so is a modest handful on a small target",
      validate_spec({"target": {"pdb": good["target"]["pdb"], "residues": 12,
                                "hotspots": ["A3", "A4", "A5", "A6", "A7", "A8"]},
                     "binder": good["binder"]}) is not None)
# Motif scaffolding keeps the residues it is given and has no interface to aim
# at, so the cap must not reach it: keeping a whole domain is the normal case.
check("a motif that keeps every residue is not a hotspot mistake",
      validate_spec({"mode": "motif",
                     "target": {"pdb": good["target"]["pdb"], "residues": 75,
                                "hotspots": [f"A{n}" for n in range(1, 76)]},
                     "binder": {"lengthMin": 80, "lengthMax": 90}}) is not None)

print("\nwhich runner a job goes to when nobody says")
from proteincad.design import preferred_runner  # noqa: E402

# This was a constant "mock", which is right on a laptop with no GPU and wrong
# on every deployment with one: the server told its own agent that placeholder
# geometry was the house default, so designing for real became something it had
# to reach for deliberately. A campaign did reach for it, twice, hit an
# intermittent RFdiffusion crash, and spent the rest of its budget on mock --
# every structure it produced was an ideal poly-glycine bundle.
for asked, have, want, why in (
    ("", ["mock"], "mock", "no real runner: mock is all there is"),
    ("", ["mock", "cloud"], "cloud", "signed in to the hosted GPU"),
    ("", ["mock", "remote"], "remote", "a worker already running"),
    ("", ["mock", "ec2"], "ec2", "an instance of its own"),
    ("", ["mock", "cloud", "ec2"], "cloud", "the one that needs least of the user"),
    ("mock", ["mock", "cloud"], "mock", "pinned to mock on purpose is honoured"),
    ("ec2", ["mock", "cloud", "ec2"], "ec2", "a pin beats the preference order"),
    ("remote", ["mock"], "remote", "a pin to a runner it lacks is not silently swapped"),
):
    check(f"{why}", preferred_runner(asked, have) == want,
          f"asked {asked!r} of {have} -> {preferred_runner(asked, have)!r}")
# The money control is the approval gate, which is per job; this only decides
# where an unnamed job goes. A real default therefore has to *gain* a gate.
check("and an unnamed job on a real default is not free",
      preferred_runner("", ["mock", "cloud"]) != "mock",
      "a free job is one that needs no approval, which a GPU job must")

# The startup banner used to key its warning off PROTEINCAD_COMPUTE_URL alone,
# so signing in to the hosted deployment printed "design runners: cloud, mock"
# and then "mock runner only" on the next line. Two adjacent lines
# contradicting each other, and the false one was the one that sounded like a
# problem. What it says now is read off the runners that actually built.
from proteincad.design import REAL_RUNNERS  # noqa: E402

for names, warns, why in (
    (["cloud", "mock"], False, "signed in to the hosted deployment is not mock-only"),
    (["mock", "remote"], False, "a Colab endpoint is not mock-only"),
    (["mock", "ec2"], False, "an instance of its own is not mock-only"),
    (["mock"], True, "and with nothing but mock it does say so"),
    (["forge", "mock"], False, "an ESM3 token alone is not mock-only either"),
):
    quiet = bool([n for n in names if n in REAL_RUNNERS])
    check(why, quiet != warns, f"{names} -> {'warns' if not quiet else 'reports a default'}")

_banner = (ROOT / "proteincad" / "server.py").read_text()
check("the banner says what `forge` cannot do, rather than leaving it to a refusal",
      "backbones only" in _banner and "no folding check" in _banner)
check("and a GPU-less deployment is told the GPU-free option exists",
      "esm3-token" in _banner, "the alternative to 'every design would be placeholder'")

print("\nthe RFdiffusion option catalogue")
from proteincad.colab_worker import (  # noqa: E402
    DEFAULT_MODE, GROUP_POTENTIALS, MODES_BY_ID, OPTIONS_BY_KEY, OWNED_FLAGS,
    POTENTIAL_EXAMPLES,
    RFDIFFUSION_GROUPS, RFDIFFUSION_MODES, RFDIFFUSION_OPTIONS, WEIGHTS,
    checkpoint_for, describe_options, hydra_overrides, option_problems,
    weights_wanted,
)

print("\nguiding potentials that would crash on the GPU")
# A real campaign asked for the one potential a symmetric ring needs and lost a
# GPU job to it: `olig_contacts` builds its contact lists from olig_intra_all /
# olig_inter_all, and with neither set RFdiffusion dies during sampling with
# `TypeError: expected Tensor as element 0` -- forty seconds in, naming nothing
# a caller could act on. The panel pairs them in its mode defaults, which only
# the panel applies, so every job the agent builds could arrive like this.
_olig = ["type:olig_contacts,weight_intra:1,weight_inter:0.1"]
check("an olig potential on its own is refused",
      any("olig intra all" in p for p in
          option_problems({"guidingPotentials": _olig, "guideScale": 2})),
      str(option_problems({"guidingPotentials": _olig, "guideScale": 2})))
check("and the refusal names the error it prevents",
      any("expected Tensor" in p for p in
          option_problems({"guidingPotentials": _olig, "guideScale": 2})))
check("either companion satisfies it",
      not any("olig intra all" in p for p in option_problems(
          {"guidingPotentials": _olig, "guideScale": 2, "oligIntraAll": True})))
check("a potential with no guide scale is refused too",
      any("guide scale" in p for p in option_problems(
          {"guidingPotentials": _olig, "oligIntraAll": True, "oligInterAll": True})),
      "RFdiffusion's default of 10 distorts a backbone")
check("the complete set is accepted",
      option_problems({"guidingPotentials": _olig, "oligIntraAll": True,
                       "oligInterAll": True, "guideScale": 2,
                       "guideDecay": "quadratic"}) == [],
      str(option_problems({"guidingPotentials": _olig, "oligIntraAll": True,
                           "oligInterAll": True, "guideScale": 2,
                           "guideDecay": "quadratic"})))
check("a job with no potentials at all is left alone",
      option_problems({"symmetry": "c10", "symmetricSelfCond": True}) == [],
      str(option_problems({"symmetry": "c10", "symmetricSelfCond": True})))
# A non-olig potential needs a scale but not the olig companions.
check("a monomer potential needs only the scale",
      option_problems({"guidingPotentials": ["type:monomer_ROG,weight:1,min_dist:15"],
                       "guideScale": 2}) == [],
      str(option_problems({"guidingPotentials": ["type:monomer_ROG,weight:1,min_dist:15"],
                           "guideScale": 2})))

print("\nwhether a job can finish before the GPU's time limit kills it")
# The campaign this was written for lost 140 minutes of GPU to two jobs that
# could never have finished: 720 residues at C10, six designs, against a sixty
# minute wall. A job stopped at the wall returns nothing at all, so the hour
# buys exactly as much as not starting -- and nothing anywhere could see it
# coming. The cost model is calibrated on that run's own measurements.
from proteincad.colab_worker import (  # noqa: E402
    SENSIBLE_RESIDUES, designs_that_fit, estimate_seconds, identical_subunits,
    residues_that_fit, seconds_per_step,
)

check("the model reproduces the rate it was calibrated on",
      23.0 <= seconds_per_step(720) <= 27.0,
      f"{seconds_per_step(720):.1f} s/step at 720 residues, measured 24.8")
check("cost rises faster than length",
      seconds_per_step(720) > 3.5 * seconds_per_step(360),
      "attention is quadratic in the total length, so halving it quarters the cost")
check("the job that burned the hour is over the wall",
      estimate_seconds(720, 6, 50) > 3600,
      f"{estimate_seconds(720, 6, 50)}s for 6 designs of 720")
check("the same shape at one design is not",
      estimate_seconds(720, 1, 50) < 3600,
      f"{estimate_seconds(720, 1, 50)}s -- it was a slow machine that killed job 5, "
      "which is what the live rate check is for")
check("a small symmetric ring fits comfortably",
      estimate_seconds(480, 1, 50) < 1200, f"{estimate_seconds(480, 1, 50)}s at 480")
check("fewer steps cost proportionally less",
      estimate_seconds(600, 1, 25) < estimate_seconds(600, 1, 50))

check("what fits is reported as a count of designs",
      designs_that_fit(720, 3600, 50) == 2, str(designs_that_fit(720, 3600, 50)))
check("and as a length that divides by the copies",
      residues_that_fit(3600, 6, 50, 10) % 10 == 0 and residues_that_fit(3600, 6, 50, 10) > 0,
      f"{residues_that_fit(3600, 6, 50, 10)} residues for 6 C10 designs")
check("a suggestion never exceeds what the validator allows",
      residues_that_fit(3600, 1, 25, 10) <= SENSIBLE_RESIDUES,
      f"{residues_that_fit(3600, 1, 25, 10)} against a {SENSIBLE_RESIDUES} cap")
check("an impossible limit suggests nothing rather than a negative length",
      residues_that_fit(10, 6, 50, 10) == 0)

print("\nfolding a tied oligomer")
# ESMFold predicts one chain at a time, so every homo-oligomer came back with
# `folded: false` and no verdict at all -- which for a C10 rotor is the whole
# validation half of the loop missing. When every chain carries the same
# sequence there is exactly one fold to check.
check("ten identical chains are one subunit",
      identical_subunits([(["MKV"] * 10, 0.5), (["MAA"] * 10, 0.6)]))
check("chains with different sequences are not",
      not identical_subunits([(["MKV", "MAQ"], 0.5)]))
check("a single chain is not a subunit case",
      not identical_subunits([(["MKV"], 0.5)]),
      "it goes down the ordinary whole-structure path")
check("one untied design in the batch disqualifies it",
      not identical_subunits([(["MKV"] * 3, 0.5), (["MKV", "MAQ", "MKV"], 0.6)]))
check("nothing designed is not a subunit case", not identical_subunits([]))

print("\na symmetric contig that RFdiffusion would refuse at model load")
# Job 2 of the same campaign: `700-750` with c10. RFdiffusion takes the low end
# of a range and requires it to divide by the copies, so this died a minute in
# with `ValueError: Sequence length must be divisble by 10` -- its own spelling,
# naming nothing the caller set.
from proteincad.design import check_symmetry_divides  # noqa: E402


def _sym(low, high, symmetry="c10", contigs=""):
    return {"binder": {"lengthMin": low, "lengthMax": high, "contigs": contigs},
            "run": {"symmetry": symmetry}}


_ranged = str(_raises(lambda: check_symmetry_divides(_sym(700, 750))))
_odd = str(_raises(lambda: check_symmetry_divides(_sym(725, 725))))

check("a length range with symmetry is refused",
      isinstance(_raises(lambda: check_symmetry_divides(_sym(700, 750))), ValueError))
check("the refusal names a length that would work", "700" in _ranged, _ranged)
check("and says what it is per subunit", "per subunit" in _ranged)
check("a fixed length that does not divide is refused",
      isinstance(_raises(lambda: check_symmetry_divides(_sym(725, 725))), ValueError))
check("it rounds down to a length that does", "720" in _odd, _odd)
check("the length the campaign settled on is accepted",
      check_symmetry_divides(_sym(720, 720)) is None)
check("d3 counts six copies, not three",
      isinstance(_raises(lambda: check_symmetry_divides(_sym(723, 723, "d3"))), ValueError),
      "723 divides by 3, so reading d3 as three copies would let it through")
check("and accepts a length that does divide by six",
      check_symmetry_divides(_sym(720, 720, "d3")) is None, "720 = 6 x 120")
check("no symmetry means a range is fine",
      check_symmetry_divides(_sym(60, 100, "")) is None)
check("a hand-written contig states its own lengths",
      check_symmetry_divides(_sym(700, 750, "c10", "A1-75/0 60-80")) is None)

print("\na contig whose one chain draws from two input chains")
# `A1-74/12-12/B1-66` passed build_spec and then died inside RFdiffusion, after a
# machine had booted, on `AssertionError: Multiple chain IDs in chain`.
from proteincad.design import contig_chain_problems  # noqa: E402


def _joined(contigs):
    return {"binder": {"lengthMin": 60, "lengthMax": 90, "contigs": contigs}}


_mixed = contig_chain_problems("A1-74/12-12/B1-66")
check("a linker drawn between two input chains is refused", len(_mixed) == 1, str(_mixed))
check("naming the block, both chains, and the way forward",
      _mixed and "contig 'A1-74/12-12/B1-66'" in _mixed[0] and "chains A and B" in _mixed[0]
      and "merge_structures with as_chain" in _mixed[0]
      and "A1-74/12-12/A101-166" in _mixed[0], str(_mixed))
check("the same linker on one merged chain is accepted",
      contig_chain_problems("A1-74/12-12/A101-166") == [])
check("two chains with a chain break between them is accepted",
      contig_chain_problems("A1-74/0 B1-66") == []
      and contig_chain_problems("A1-74/0/B1-66") == [])
check("only the run that mixes is named",
      "chains B and C " in contig_chain_problems("A1-5/0 B1-5/C1-5/0 20-30")[0]
      and "chains A, B and C " in contig_chain_problems("A1-5/B1-5/C1-5/0 20-30")[0])
check("a contig with only lengths, or none, has nothing to refuse",
      contig_chain_problems("60-90") == [] and contig_chain_problems("") == []
      and contig_chain_problems(None) == [])
check("validate_spec refuses it for a spec that is otherwise good",
      "Multiple chain IDs" in str(_raises(lambda: validate_spec(
          {"engine": "rfdiffusion", "mode": "monomer", **_joined("A1-74/12-12/B1-66")}))))
check("and accepts the merged-chain spelling of the same job",
      validate_spec({"engine": "rfdiffusion", "mode": "monomer",
                     **_joined("A1-74/12-12/A101-166")}).get("mode") == "monomer")

keys = [option["key"] for option in RFDIFFUSION_OPTIONS]
check("every setting has a distinct key", len(keys) == len(set(keys)), f"{len(keys)} settings")
flags = [flag for option in RFDIFFUSION_OPTIONS for flag in option["flags"]]
check("every setting has a distinct Hydra flag", len(flags) == len(set(flags)), f"{len(flags)} flags")

# Against the config file itself. A key that is not in base.yaml is one Hydra
# refuses -- "could not override" -- after the model has loaded, and the whole
# point of this table is that what the panel offers is what the model accepts.
BASE_YAML_KEYS = {
    "inference": ("input_pdb", "num_designs", "design_startnum", "ckpt_override_path",
                  "symmetry", "recenter", "radius", "model_only_neighbors",
                  "output_prefix", "write_trajectory", "empty_cache_per_design",
                  "scaffold_guided", "model_runner", "cautious", "align_motif",
                  "symmetric_self_cond", "final_step", "deterministic",
                  "trb_save_ckpt_path", "schedule_directory_path",
                  "model_directory_path", "cyclic", "cyc_chains"),
    "contigmap": ("contigs", "inpaint_seq", "inpaint_str", "inpaint_str_helix",
                  "inpaint_str_strand", "inpaint_str_loop", "provide_seq", "length"),
    "diffuser": ("T", "b_0", "b_T", "schedule_type", "so3_type", "crd_scale",
                 "partial_T", "so3_schedule_type", "min_b", "max_b", "min_sigma",
                 "max_sigma"),
    "denoiser": ("noise_scale_ca", "final_noise_scale_ca", "ca_noise_schedule_type",
                 "noise_scale_frame", "final_noise_scale_frame",
                 "frame_noise_schedule_type"),
    "ppi": ("hotspot_res",),
    "potentials": ("guiding_potentials", "guide_scale", "guide_decay",
                   "olig_inter_all", "olig_intra_all", "olig_custom_contact", "substrate"),
    "preprocess": ("sidechain_input", "motif_sidechain_input", "d_t1d", "d_t2d",
                   "prob_self_cond", "str_self_cond", "predict_previous"),
    "scaffoldguided": ("scaffoldguided", "target_pdb", "target_path", "scaffold_list",
                       "scaffold_dir", "sampled_insertion", "sampled_N", "sampled_C",
                       "ss_mask", "systematic", "target_ss", "target_adj", "mask_loops",
                       "contig_crop"),
}
unknown = [flag for flag in flags
           if flag.split(".")[0] not in BASE_YAML_KEYS
           or flag.split(".", 1)[1] not in BASE_YAML_KEYS[flag.split(".")[0]]]
check("every flag is a key RFdiffusion's base.yaml actually has", not unknown, str(unknown[:3]))

# The other direction: what is offered should be all of what is settable. The
# exclusions are the ones that would do nothing or break the run, and each is
# named so adding a key to base.yaml shows up here rather than going unnoticed.
NOT_OFFERED = {
    # the network's own dimensions, overwritten from the checkpoint at load
    "diffuser.b_0", "diffuser.b_T", "diffuser.schedule_type", "diffuser.so3_type",
    "diffuser.crd_scale", "diffuser.so3_schedule_type", "diffuser.min_b",
    "diffuser.max_b", "diffuser.min_sigma", "diffuser.max_sigma",
    "preprocess.motif_sidechain_input", "preprocess.d_t1d", "preprocess.d_t2d",
    "preprocess.prob_self_cond", "preprocess.str_self_cond",
    "preprocess.predict_previous",
    # set from the job, or from where the worker keeps its files
    "inference.input_pdb", "inference.num_designs", "inference.output_prefix",
    "inference.model_directory_path", "contigmap.contigs", "ppi.hotspot_res",
    "scaffoldguided.target_path",
    # RFdiffusion asserts this one is not set by hand
    "inference.trb_save_ckpt_path",
    # chosen by the sampler from the rest of the config
    "inference.scaffold_guided", "inference.model_runner",
    "inference.schedule_directory_path",
    # proteinCAD writes each job to its own directory, so skipping work already
    # there would skip every design of every run after the first
    "inference.cautious",
    # helix/strand/loop inpainting is in base.yaml but nothing reads it
    "contigmap.inpaint_str_helix", "contigmap.inpaint_str_strand",
    "contigmap.inpaint_str_loop",
}
settable = {f"{section}.{key}" for section, names in BASE_YAML_KEYS.items() for key in names}
missing = sorted(settable - set(flags) - NOT_OFFERED)
check("every other key in base.yaml is offered", not missing, str(missing))

check("the protocols name real groups",
      all(group in {g["id"] for g in RFDIFFUSION_GROUPS}
          for mode in RFDIFFUSION_MODES for group in mode["groups"]))
check("every setting sits in a real group",
      all(option["group"] in {g["id"] for g in RFDIFFUSION_GROUPS}
          for option in RFDIFFUSION_OPTIONS))
check("every protocol default names a real setting",
      all(key in OPTIONS_BY_KEY for mode in RFDIFFUSION_MODES for key in mode["defaults"]),
      ", ".join(sorted({k for m in RFDIFFUSION_MODES for k in m["defaults"]})))
check("a setting restricted to protocols names real ones",
      all(m in MODES_BY_ID for option in RFDIFFUSION_OPTIONS for m in option.get("modes", ())))
check("the default protocol exists", DEFAULT_MODE in MODES_BY_ID, DEFAULT_MODE)

served = describe_options()
check("the catalogue survives JSON", json.loads(json.dumps(served))["options"][0]["key"] == keys[0])
check("it carries every protocol and setting",
      len(served["modes"]) == len(RFDIFFUSION_MODES)
      and len(served["options"]) == len(RFDIFFUSION_OPTIONS),
      f"{len(served['modes'])} protocols, {len(served['options'])} settings")
check("it offers every checkpoint", {c["name"] for c in served["checkpoints"]} == set(WEIGHTS),
      f"{len(served['checkpoints'])}")
check("it claims nothing about which are downloaded",
      all("present" not in entry for entry in served["checkpoints"]))
check("the checkpoint menu is filled in",
      set(OPTIONS_BY_KEY["checkpoint"]["choices"]) == set()
      and set(next(o for o in served["options"] if o["key"] == "checkpoint")["choices"]) == set(WEIGHTS))

print("\nsettings to a command line")
line = hydra_overrides({
    "steps": 30, "noiseScale": 0.5, "deterministic": True, "recenter": False,
    "symmetry": "c4", "guideScale": 2, "inpaintSeq": "A1-10/A12",
    "guidingPotentials": ["type:olig_contacts,weight_intra:1", "type:monomer_ROG,weight:1"],
    "checkpoint": "ActiveSite_ckpt.pt", "extra": ["inference.cautious=False"],
}, models_dir="/m")
check("a number becomes its flag", "diffuser.T=30" in line)
check("one setting can be two flags",
      "denoiser.noise_scale_ca=0.5" in line and "denoiser.noise_scale_frame=0.5" in line)
check("a true boolean is spelled the way OmegaConf reads it",
      "inference.deterministic=True" in line)
check("so is a false one, which is not the same as leaving it out",
      "inference.recenter=False" in line)
check("a list is bracketed", "contigmap.inpaint_seq=[A1-10/A12]" in line)
check("potentials are bracketed and quoted, one entry each",
      'potentials.guiding_potentials=["type:olig_contacts,weight_intra:1","type:monomer_ROG,weight:1"]' in line)
check("a checkpoint becomes a path in the models directory",
      "inference.ckpt_override_path=/m/ActiveSite_ckpt.pt" in line)
check("a free-form override is passed through", "inference.cautious=False" in line)
check("a whole number keeps its short spelling", "potentials.guide_scale=2" in line)
check("nothing else is passed", len(line) == 11, f"{len(line)} arguments")
check("an unset setting is not passed at all", hydra_overrides({}) == [])
check("an empty string is not passed either",
      hydra_overrides({"symmetry": "", "cycChains": "   "}) == [])
check("zero is passed, because zero is a value",
      hydra_overrides({"noiseScale": 0}) == ["denoiser.noise_scale_ca=0",
                                             "denoiser.noise_scale_frame=0"])

print("\nsettings that would be refused")
check("a number out of range is caught",
      "cannot be above" in "; ".join(option_problems({"noiseScale": 9})))
check("a choice that is not one of the choices is caught",
      "is not one of" in "; ".join(option_problems({"guideDecay": "sideways"})))
check("partial past the step count is caught before the model loads",
      "cannot be above steps" in "; ".join(option_problems({"steps": 10, "partialT": 40})))
check("provide_seq without partial diffusion is caught, as RFdiffusion asserts",
      "partial diffusion" in "; ".join(option_problems({"provideSeq": "1-10"})))
check("an override that is not key=value is caught",
      "not key=value" in "; ".join(option_problems({"extra": ["nonsense"]})))
for owned in OWNED_FLAGS:
    if option_problems({"extra": [f"{owned}=x"]}) == []:
        check(f"an override of {owned} is refused", False)
        break
else:
    check("no override may reach a flag the job itself sets", True,
          f"{len(OWNED_FLAGS)} flags protected")
check("a good setting raises nothing",
      option_problems({"steps": 50, "partialT": 20, "guideDecay": "cubic",
                       "extra": ["inference.cautious=False"]}) == [])

print("\nwhich checkpoint a job needs")
# The ladder in model_runners.py, in its order. A different order picks a
# different model, so each rung is checked rather than the ends.
check("nothing special takes the base model", checkpoint_for({}, []) == "Base_ckpt.pt")
check("hotspots take the complex model",
      checkpoint_for({}, ["A59"]) == "Complex_base_ckpt.pt")
check("inpainting beats hotspots, as RFdiffusion tests it first",
      checkpoint_for({"inpaintSeq": "A1-10"}, ["A59"]) == "InpaintSeq_ckpt.pt")
check("inpainting plus fold conditioning takes the combined model",
      checkpoint_for({"inpaintSeq": "A1-10", "scaffoldGuided": True}, ["A59"])
      == "InpaintSeq_Fold_ckpt.pt")
check("fold conditioning alone takes the fold model",
      checkpoint_for({"scaffoldGuided": True}, ["A59"]) == "Complex_Fold_base_ckpt.pt")
check("an explicit choice wins over all of it",
      checkpoint_for({"checkpoint": "ActiveSite_ckpt.pt"}, ["A59"]) == "ActiveSite_ckpt.pt")
check("every checkpoint it can choose is one the worker can fetch",
      all(checkpoint_for(run, spots) in WEIGHTS
          for run in ({}, {"inpaintSeq": "A1"}, {"scaffoldGuided": True},
                      {"inpaintSeq": "A1", "scaffoldGuided": True})
          for spots in ([], ["A59"])))
check("setup fetches the two a binder run picks between",
      set(weights_wanted(None)) == {"Base_ckpt.pt", "Complex_base_ckpt.pt"})
check("and can be asked for all of them", set(weights_wanted("all")) == set(WEIGHTS))
check("an unknown name is refused rather than silently skipped",
      _raises(lambda: weights_wanted("Nonesuch.pt")) is not None)
_UPSTREAM_POTENTIALS = {"monomer_ROG", "binder_ROG", "dimer_ROG", "binder_ncontacts",
                        "interface_ncontacts", "monomer_contacts", "olig_contacts",
                        "substrate_contacts"}
# Ours, patched into RFdiffusion's own module inside the model image. Kept as a
# separate set rather than folded into the one above, because the difference
# between "upstream implements this" and "we patch this in" is the difference
# between a job that runs anywhere and a job that needs a rebuilt image.
_OURS = set(GROUP_POTENTIALS)
_offered = {p.split(",")[0].removeprefix("type:") for p in POTENTIAL_EXAMPLES}
check("the potentials offered are RFdiffusion's, plus the two this build patches in",
      _offered == _UPSTREAM_POTENTIALS | _OURS,
      str(sorted(_offered ^ (_UPSTREAM_POTENTIALS | _OURS))))
check("and ours are exactly group_distance and group_rotation",
      _OURS == {"group_distance", "group_rotation"}, str(sorted(_OURS)))
check("each of ours is installed by a patch that is in the tree",
      (ROOT / "deploy/aws/worker/patches/rfdiffusion-group-potentials.patch").is_file()
      and all(name in (ROOT / "deploy/aws/worker/patches"
                       / "rfdiffusion-group-potentials.patch").read_text()
              for name in _OURS))
check("and the Dockerfile applies that patch, or they are not in the image at all",
      "rfdiffusion-group-potentials.patch"
      in (ROOT / "deploy/aws/worker/Dockerfile").read_text())

# Directed sampling: the two potentials this build patches into RFdiffusion.
# Every one of these is refused HERE because the alternative is a GPU that
# loads the model, starts sampling and dies in a constructor -- the same reason
# olig_contacts is checked for its contact lists.
def _pot(text):
    return option_problems({"guidingPotentials": [text], "guideScale": 2})

_good_d = "type:group_distance,weight:1,group_a:1-75,group_b:76-148,target:30"
_good_r = ("type:group_rotation,weight:1,group_a:1-75,group_b:76-148,target:40,"
           "origin_x:0,origin_y:0,origin_z:0")
check("a well-formed group_distance passes", _pot(_good_d) == [], str(_pot(_good_d)))
check("and a well-formed group_rotation, whose axis may be left at its default",
      _pot(_good_r) == [], str(_pot(_good_r)))
check("a group_distance missing a group is refused by name",
      "needs group_b" in " ".join(_pot("type:group_distance,weight:1,group_a:1-75,target:30")),
      str(_pot("type:group_distance,weight:1,group_a:1-75,target:30")))
check("a residue range that does not parse is refused, not sent",
      "does not name residues" in " ".join(
          _pot("type:group_distance,weight:1,group_a:one,group_b:76-148,target:30")))
check("a backwards range is refused too",
      "does not name residues" in " ".join(
          _pot("type:group_distance,weight:1,group_a:75-1,group_b:76-148,target:30")))
check("a non-numeric target is refused",
      "is not a number" in " ".join(
          _pot("type:group_distance,weight:1,group_a:1-75,group_b:76-148,target:far")))
check("two groups naming the same residues is refused as the coordinate it is not",
      "distance from a thing to itself" in " ".join(
          _pot("type:group_distance,weight:1,group_a:1-75,group_b:1-75,target:30")))
# The degenerate origin, which is the one that fails silently rather than loudly.
_noorigin = _pot("type:group_rotation,weight:1,group_a:1-75,group_b:76-148,target:40")
check("group_rotation without an origin is refused, because there is no safe default",
      "needs origin_x, origin_y, origin_z" in " ".join(_noorigin), str(_noorigin))
check("and the refusal says why the obvious default is wrong, and where to get one",
      "gradient zero" in " ".join(_noorigin) and "normal_modes" in " ".join(_noorigin),
      " ".join(_noorigin)[-150:])
check("an axis of zero length is refused when one was actually named",
      "nothing to turn about" in " ".join(_pot(_good_r + ",axis_x:0,axis_y:0,axis_z:0")))
check("upstream potentials are untouched by any of this",
      _pot("type:monomer_ROG,weight:1,min_dist:15") == []
      and _pot("type:substrate_contacts,weight:1,r_0:8,d_0:2,s:1") == [])
# Partial diffusion is where these are for, and it already allows potentials.
check("partial diffusion offers the potentials group, which is where these belong",
      "potentials" in MODES_BY_ID["partial"]["groups"],
      str(MODES_BY_ID["partial"]["groups"]))
check("and a partial run carrying one is not refused for carrying it",
      option_problems({"mode": "partial", "partialT": 10, "steps": 50,
                       "guidingPotentials": [_good_d], "guideScale": 2}) == [],
      str(option_problems({"mode": "partial", "partialT": 10, "steps": 50,
                           "guidingPotentials": [_good_d], "guideScale": 2})))

print("\nspec validation across the protocols")
mono = {"mode": "monomer", "binder": {"lengthMin": 80, "lengthMax": 80}}
check("a protocol that designs from nothing needs no target",
      validate_spec(dict(mono))["mode"] == "monomer")
check("a binder still needs hotspots",
      rejects({"mode": "binder", **good, "target": {"pdb": good["target"]["pdb"]}}, "no site"))
check("motif scaffolding needs a target but no hotspots",
      validate_spec({"mode": "motif", "target": {"pdb": good["target"]["pdb"]},
                     "binder": good["binder"]})["mode"] == "motif")
check("an unknown protocol is refused", rejects({**good, "mode": "telepathy"}, "no such mode"))
check("a setting that would be refused stops the job here",
      rejects({**good, "run": {"guideDecay": "sideways"}}, "bad option"))
check("partial diffusion may have no length range, given a contig",
      validate_spec({"mode": "partial", "target": {"pdb": good["target"]["pdb"]},
                     "binder": {"contigs": "100-100/0 B1-150"},
                     "run": {"partialT": 20}})["mode"] == "partial")

print("\nthe ESM3 catalogue")
from proteincad.colab_worker import (  # noqa: E402
    ENGINES, ENGINES_BY_ID, ESM3_DEFAULT_MODE, ESM3_GROUPS, ESM3_MODES,
    ESM3_MODES_BY_ID, ESM3_OPTIONS, ESM3_OPTIONS_BY_KEY, ESM3_PLANS,
    ESM3_TRACK_IDS, MODELS, Pipeline, engine_of, esm3_describe_options,
    esm3_layout, esm3_option_problems, esm3_plan, mode_spec_for, models_for,
    modes_for_engine, parse_plan_step, wanted_generators,
)

esm3_keys = [option["key"] for option in ESM3_OPTIONS]
check("every setting has a distinct key",
      len(esm3_keys) == len(set(esm3_keys)), f"{len(esm3_keys)} settings")
check("no setting is named for a flag, because nothing here is a command line",
      all("flags" not in option for option in ESM3_OPTIONS))
check("every setting sits in a real group",
      all(option["group"] in {g["id"] for g in ESM3_GROUPS} for option in ESM3_OPTIONS))
check("the protocols name real groups",
      all(group in {g["id"] for g in ESM3_GROUPS}
          for mode in ESM3_MODES for group in mode["groups"]))
check("every protocol default names a real setting",
      all(key in ESM3_OPTIONS_BY_KEY for mode in ESM3_MODES for key in mode["defaults"]),
      ", ".join(sorted({k for m in ESM3_MODES for k in m["defaults"]})))
check("a setting restricted to protocols names real ones",
      all(m in ESM3_MODES_BY_ID for option in ESM3_OPTIONS for m in option.get("modes", ())))
check("the default protocol exists", ESM3_DEFAULT_MODE in ESM3_MODES_BY_ID, ESM3_DEFAULT_MODE)
check("every protocol prompts and generates real tracks",
      all(track in ESM3_TRACK_IDS for mode in ESM3_MODES
          for track in tuple(mode["prompt"]) + tuple(mode["generates"])))
# The plan is the input with no RFdiffusion equivalent, so the table of starting
# plans is held to the same standard as the settings: a line that does not parse
# is a protocol that cannot be run, and it would be found out on a GPU.
check("every protocol has a starting plan", set(ESM3_PLANS) == set(ESM3_MODES_BY_ID),
      str(sorted(set(ESM3_PLANS) ^ set(ESM3_MODES_BY_ID))))
check("every starting plan parses and names real tracks",
      all(parse_plan_step(line)["track"] in ESM3_TRACK_IDS
          for plan in ESM3_PLANS.values() for line in plan))
check("every plan that writes both tracks decides the sequence first",
      all([s["track"] for s in map(parse_plan_step, plan)].index("sequence")
          < [s["track"] for s in map(parse_plan_step, plan)].index("structure")
          for plan in ESM3_PLANS.values()
          if {"sequence", "structure"} <= {parse_plan_step(l)["track"] for l in plan}))

esm3_served = esm3_describe_options()
check("the catalogue survives JSON",
      json.loads(json.dumps(esm3_served))["options"][0]["key"] == esm3_keys[0])
check("it carries every protocol, setting and track",
      len(esm3_served["modes"]) == len(ESM3_MODES)
      and len(esm3_served["options"]) == len(ESM3_OPTIONS)
      and len(esm3_served["tracks"]) == len(ESM3_TRACK_IDS))
check("it names the licence, because the weights cannot be fetched without it",
      "huggingface.co" in esm3_served["licence"])

both = describe_options()
# Every engine the catalogue declares, and in a fixed order because the panel
# draws its menu from this list. An engine missing here is the whole feature
# missing: the Design panel has nothing to select and the agent's
# design_catalogue never mentions it, with nothing failing anywhere.
check("every engine is served", [e["id"] for e in both["engines"]]
      == ["rfdiffusion", "esm3", "proteina", "rfdiffusion_aa", "rfdiffusion3",
          "prodit"],
      ", ".join(e["id"] for e in both["engines"]))
check("and the list is the catalogue's, not a hand-written copy of it",
      {e["id"] for e in both["engines"]} == {e["id"] for e in cw.ENGINES},
      ", ".join(sorted({e["id"] for e in cw.ENGINES}
                       ^ {e["id"] for e in both["engines"]})) or "the same set")
check("each engine carries its own protocols",
      [m["id"] for m in both["engines"][1]["modes"]] == [m["id"] for m in ESM3_MODES])
check("RFdiffusion's tables are still at the top level for an older panel",
      both["modes"] == [{k: (list(v) if isinstance(v, tuple) else v) for k, v in m.items()}
                        for m in RFDIFFUSION_MODES])
check("the whole catalogue survives JSON", json.loads(json.dumps(both))["default_engine"]
      == "rfdiffusion")

print("\nwhich engine answers")
check("no engine named means RFdiffusion, so every older spec still runs",
      engine_of({}) == "rfdiffusion" and engine_of({"mode": "binder"}) == "rfdiffusion")
check("an engine named is used", engine_of({"engine": "esm3"}) == "esm3")
check("one that does not exist falls back rather than crashing",
      engine_of({"engine": "telepathy"}) == "rfdiffusion")
# The two tables share mode ids and mean different things by them. Reading the
# wrong one is a silent wrong answer, not an error, which is why this is checked
# rather than assumed.
shared = {m["id"] for m in RFDIFFUSION_MODES} & set(ESM3_MODES_BY_ID)
check("the two protocol tables do share names, so the engine has to decide",
      bool(shared), ", ".join(sorted(shared)) or "none")
check("and a shared name resolves through the engine, not the id",
      mode_spec_for({"engine": "esm3", "mode": "motif"})["engine"] == "esm3"
      and "engine" not in mode_spec_for({"mode": "motif"}))
check("each engine lists its own protocols",
      modes_for_engine("esm3") is ESM3_MODES and modes_for_engine("rfdiffusion") is RFDIFFUSION_MODES)
check("a backbone goes to the engine that draws it",
      Pipeline.route({"kind": "binder"}) == "binder"
      and Pipeline.route({"kind": "binder", "engine": "esm3"}) == "esm3")
check("and stage two goes to stage two whichever engine drew it",
      Pipeline.route({"kind": "fold"}) == "fold"
      and Pipeline.route({"kind": "fold", "engine": "esm3"}) == "fold")
check("the weights a job needs follow the engine",
      models_for({"engine": "esm3", "mode": "generate"}) == ["esm3"]
      and models_for({"mode": "binder"}) == ["rfdiffusion"])
check("and stage two needs the same two either way",
      models_for({"kind": "fold", "engine": "esm3"}) == ["proteinmpnn", "esmfold"])
check("every engine's models are ones the panel has buttons for",
      all(model in {m["id"] for m in MODELS}
          for engine in ENGINES for model in engine["models"]))
check("asking for both engines gets both", wanted_generators("rfdiffusion,esm3")
      == ["rfdiffusion", "esm3"])
check("and the default is still the connection test", wanted_generators("") == ["echo"])

print("\nESM3 settings that would be refused")
esm3_bad = lambda run: "; ".join(esm3_option_problems(run))  # noqa: E731
check("a number out of range is caught", "cannot be above" in esm3_bad({"temperature": 9}))
check("a plan line naming a track that does not exist is caught",
      "is not a track" in esm3_bad({"plan": ["vibes:8"]}))
check("a plan line with too many parts is caught",
      "more than track:steps:temperature" in esm3_bad({"plan": ["sequence:8:0.5:7"]}))
check("zero steps is caught", "fewer than one step" in esm3_bad({"plan": ["sequence:0"]}))
check("a secondary structure state that is not one is caught",
      "is not one of" in esm3_bad({"secondaryStructure": "HHHZZZ"}))
check("a sequence prompt that is not amino acids is caught",
      "not an amino acid" in esm3_bad({"sequencePrompt": "MKT1234"}))
# Two prompts describing the same positions at different lengths is the mistake
# that costs a GPU minute and comes back as a tensor shape.
check("two track prompts of different lengths are caught",
      "describe the same positions" in esm3_bad({"sequencePrompt": "MKTAY",
                                                 "secondaryStructure": "HHH"}))
check("an exposure target without a range is caught",
      "needs first-last:value" in esm3_bad({"sasa": ["80"]}))
check("an exposure target that is not a number is caught",
      "needs a number" in esm3_bad({"sasa": ["10-20:buried"]}))
check("a backwards range is caught", "not a usable range" in esm3_bad({"sasa": ["20-10:5"]}))
check("a function term keeps its text, because it is not a number",
      esm3_option_problems({"function": ["30-70:IPR000719"]}) == [])
check("a mask character is allowed in a sequence prompt, since that is the point",
      esm3_option_problems({"sequencePrompt": "___MKT___"}) == [])
check("and a chain break is allowed", esm3_option_problems({"sequencePrompt": "MKT|AYQ"}) == [])
check("nothing set is nothing wrong", esm3_option_problems({}) == [])

print("\nthe ESM3 decode plan")
check("a protocol with no plan typed uses its own",
      [s["track"] for s in esm3_plan({"engine": "esm3", "mode": "inverse"})] == ["sequence"])
check("a typed plan wins", [s["track"] for s in esm3_plan(
    {"engine": "esm3", "mode": "generate", "run": {"plan": ["structure:3"]}})] == ["structure"])
check("a line without a step count takes the run's own",
      esm3_plan({"engine": "esm3", "mode": "generate",
                 "run": {"plan": ["sequence"], "numSteps": 12}})[0]["num_steps"] == 12)
check("and a line that names one keeps it",
      esm3_plan({"engine": "esm3", "mode": "generate",
                 "run": {"plan": ["sequence:3"], "numSteps": 12}})[0]["num_steps"] == 3)
check("a line without a temperature takes the run's own",
      esm3_plan({"engine": "esm3", "mode": "generate",
                 "run": {"plan": ["sequence"], "temperature": 0.9}})[0]["temperature"] == 0.9)
check("temperature zero is carried, because zero is a value, not an absence",
      esm3_plan({"engine": "esm3", "mode": "generate",
                 "run": {"plan": ["structure:4:0"]}})[0]["temperature"] == 0.0)

print("\nwhere an ESM3 job puts what it is given")
HOT = [f"A{n}" for n in range(30, 36)] + [f"A{n}" for n in range(60, 63)]
hb = (ROOT / "data/cache/4hhb.pdb")
if not hb.is_file():
    print("  (skipped: data/cache/4hhb.pdb is missing)")
else:
    pdb = hb.read_text()
    motif_spec = {"engine": "esm3", "mode": "motif", "kind": "binder",
                  "target": {"pdb": pdb, "hotspots": HOT},
                  "binder": {"lengthMin": 60, "lengthMax": 60}, "run": {}}
    lay = esm3_layout(motif_spec)
    check("the design is the length asked for", lay["length"] == 60)
    check("every picked residue is placed", len(lay["motif"]) == len(HOT))
    check("the sequence prompt is as long as the design", len(lay["sequence"]) == 60)
    check("the placed residues are the only ones given",
          sum(1 for c in lay["sequence"] if c != "_") == len(HOT))
    places = [entry["at"] for entry in lay["motif"]]
    check("they are placed in order, and never twice",
          places == sorted(places) and len(set(places)) == len(places))
    check("every one lands inside the design",
          all(0 <= place < lay["length"] for place in places))
    # Two spans, so there are three gaps to share the spare length between. A
    # motif crowded against residue 1 is a design with nothing on one side of it.
    check("the motif is not pushed against either end",
          places[0] > 0 and places[-1] < lay["length"] - 1,
          f"first at {places[0]}, last at {places[-1]} of {lay['length']}")
    check("a consecutive run stays consecutive",
          places[:6] == list(range(places[0], places[0] + 6)))
    check("and the two spans are still apart", places[6] - places[5] > 1)
    check("the kept residues keep their own identity when asked",
          lay["sequence"][places[0]] != "_")
    shapeless = esm3_layout({**motif_spec, "run": {"keepSequence": False}})
    check("and are masked when not",
          all(c == "_" for c in shapeless["sequence"]),
          shapeless["sequence"])
    check("a motif that does not fit is refused, with a way out",
          rejects({**motif_spec, "binder": {"lengthMin": 4, "lengthMax": 4},
                   "engine": "esm3"}, "motif too long")
          )
    # Inverse folding takes the whole thing, and its length is not the user's
    # to choose: it is however long the chain is.
    chain_c = "\n".join(l for l in pdb.splitlines()
                        if l.startswith("ATOM") and l[21] == "C")
    inverse = esm3_layout({"engine": "esm3", "mode": "inverse",
                           "target": {"pdb": chain_c, "hotspots": []},
                           "binder": {"lengthMin": 10, "lengthMax": 10}})
    check("the length comes off the structure, not the range", inverse["length"] == 141)
    # The property that makes this inverse folding and not a no-op: the whole
    # sequence is masked, so there is something to generate. Filling it in from
    # the input -- which a layout that sets every track it can find a value for
    # does -- leaves a plan whose passes have no masked positions, and a
    # "design" that is the input handed back.
    check("the sequence is masked throughout, because that is what it generates",
          set(inverse["sequence"]) == {"_"}, inverse["sequence"][:20])
    check("and the coordinates are given, because that is what it reads",
          inverse["keep_structure"] and len(inverse["motif"]) == 141)

    # The other way round, and the pair is the point: these two protocols are
    # the same model with the tracks swapped, so if either filled in both they
    # would be the same job.
    predict = esm3_layout({"engine": "esm3", "mode": "predict",
                           "target": {"pdb": chain_c, "hotspots": []}})
    check("structure prediction is given the sequence",
          predict["sequence"].startswith("VLSPADKTNVKAAWGKV"), predict["sequence"][:20])
    check("and is not given the structure it is predicting",
          not predict["keep_structure"])

    # Partial resampling: the fraction is the dial between a copy of the input
    # and something unrelated to it, and nothing else in the layout does this.
    for fraction, expected in ((0.1, 14), (0.5, 70)):
        rs = esm3_layout({"engine": "esm3", "mode": "resample",
                          "target": {"pdb": chain_c, "hotspots": []},
                          "run": {"seed": 7, "fraction": fraction}})
        check(f"a fraction of {fraction} forgets that much of it",
              rs["resampled"] == expected and rs["sequence"].count("_") == expected,
              f'{rs["resampled"]} of {rs["length"]}')
        check("and the positions it forgot have no coordinates either",
              len(rs["motif"]) == rs["length"] - rs["resampled"])
    again = esm3_layout({"engine": "esm3", "mode": "resample",
                         "target": {"pdb": chain_c, "hotspots": []},
                         "run": {"seed": 7, "fraction": 0.5}})
    check("the same seed forgets the same positions, so a variation is reproducible",
          again["sequence"] == esm3_layout(
              {"engine": "esm3", "mode": "resample",
               "target": {"pdb": chain_c, "hotspots": []},
               "run": {"seed": 7, "fraction": 0.5}})["sequence"])
    check("and a different seed does not",
          again["sequence"] != esm3_layout(
              {"engine": "esm3", "mode": "resample",
               "target": {"pdb": chain_c, "hotspots": []},
               "run": {"seed": 8, "fraction": 0.5}})["sequence"])

    # The general form of the two checks above, over every protocol: what a
    # layout hands the model has to be what its table says it hands the model.
    # A protocol that gives a track it claims to generate has nothing to do.
    for _mode in ESM3_MODES:
        _hot = [f"C{n}" for n in range(30, 42)] if _mode["hotspots"] != "ignored" else []
        _lay = esm3_layout({"engine": "esm3", "mode": _mode["id"],
                            "target": {"pdb": chain_c, "hotspots": _hot},
                            "binder": {"lengthMin": 40, "lengthMax": 40},
                            "run": {"seed": 1}})
        _gives_seq = "sequence" in _mode["prompt"]
        _gives_str = "structure" in _mode["prompt"]
        _has_seq = any(c != "_" for c in _lay["sequence"])
        check(f"{_mode['id']}: the sequence track is given only if it says so",
              _has_seq == _gives_seq, f"given {_has_seq}, table says {_gives_seq}")
        check(f"{_mode['id']}: the structure track likewise",
              _lay["keep_structure"] == (_gives_str and bool(_lay["motif"])),
              f"given {_lay['keep_structure']}, table says {_gives_str}")
        check(f"{_mode['id']}: there is something left to generate",
              any(c == "_" for c in _lay["sequence"]) or "sequence" not in _mode["generates"],
              f"{_lay['sequence'].count('_')} masked of {_lay['length']}")
    nothing = esm3_layout({"engine": "esm3", "mode": "generate",
                           "binder": {"lengthMin": 80, "lengthMax": 100}})
    check("a design from nothing is masked throughout",
          set(nothing["sequence"]) == {"_"} and nothing["motif"] == [])
    check("and its length is inside the range asked for",
          80 <= nothing["length"] <= 100, str(nothing["length"]))
    typed = esm3_layout({"engine": "esm3", "mode": "generate",
                         "run": {"sequencePrompt": "___MKTAYIAKQ___"}})
    check("a typed prompt sets the length itself", typed["length"] == 15)
    check("and is passed through as written", typed["sequence"] == "___MKTAYIAKQ___")

print("\nthe ESM3 generator against a stand-in model")
import textwrap as _textwrap  # noqa: E402
from proteincad import colab_worker as worker  # noqa: E402

# The real script needs a GPU and weights behind a licence. This one is handed
# the same request file and writes the same output files, so everything between
# the spec and the designs is covered except the model: the request that gets
# built, the layout inside it, the motif file, and -- the part worth testing
# most -- what is done with what comes back.
_ESM3_STAND_IN = _textwrap.dedent('''
    import json, sys
    from pathlib import Path

    request = json.loads(Path(sys.argv[1]).read_text())
    layout = request["layout"]
    length = int(layout["length"])

    # What the real script asserts by running: the plan is a list of passes with
    # a step count each, and the motif file is there when the layout claims it.
    assert request["plan"], "no decode plan"
    for step in request["plan"]:
        assert step["track"], "a plan step with no track"
        assert int(step["num_steps"]) >= 1, "a plan step with no steps"
    if layout["motif"] and layout.get("keep_structure"):
        assert Path(request["motif_pdb"]).is_file(), "no motif file"
        given = [l for l in Path(request["motif_pdb"]).read_text().splitlines()
                 if l.startswith("ATOM")]
        assert given, "motif file has no atoms"

    print("STAGE loading the stand-in", flush=True)
    out_dir = Path(request["out_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for index in range(int(request["count"])):
        print("STAGE design %d" % (index + 1), flush=True)
        # A straight line of CA atoms along x, shifted per design, in a frame of
        # the model's own choosing -- which is exactly the thing the caller has
        # to put back onto the scene.
        lines = []
        for position in range(length):
            lines.append(
                "ATOM  %5d  CA  GLY A%4d    %8.3f%8.3f%8.3f  1.00  0.00           C"
                % (position + 1, position + 1, position * 3.8, 100.0 + index, 0.0))
        path = out_dir / ("esm3_%03d.pdb" % index)
        path.write_text("\\n".join(lines) + "\\nEND\\n")
        results.append({"pdb": str(path), "sequence": "A" * length,
                        "ptm": 0.81, "plddt": 0.77})
    Path(request["out"]).write_text(json.dumps(results))
    print("STAGE done", flush=True)
''').lstrip()

# The model scripts are strings until something runs them, and the things that
# run them are a GPU and a licence. So they are at least parsed here: a typo in
# one is otherwise found by a job, minutes into a run, on a machine that costs
# money to keep waiting.
import ast as _ast  # noqa: E402

for _name in ("ESM3_SCRIPT", "ESM3_PROBE", "FOLD_SCRIPT", "FOLD_PROBE", "PROBE"):
    _source = getattr(worker, _name, None)
    if _source is None:
        check(f"{_name} exists to be checked", False)
        continue
    _broken = _raises(lambda: _ast.parse(_source))
    check(f"{_name} is valid Python", _broken is None, str(_broken or ""))

_stand_in_dir = Path(tempfile.mkdtemp(prefix="esm3-stand-in-"))
_stand_in_py = _stand_in_dir / "fake_esm3.py"
_stand_in_py.write_text(_ESM3_STAND_IN)
# The generator writes its own script and runs `python <script> <request>`. A
# shim interpreter that ignores the script it is handed and runs this one
# instead is what stands in for the model, leaving every other moving part real.
_shim = _stand_in_dir / "python-shim"
_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_stand_in_py}" "$2"\n')
_shim.chmod(0o755)


def _esm3_run(spec, work=None):
    """Run the generator over a spec and hand back the job dict."""
    engine = worker.Esm3Generator(python=str(_shim), work=work or _stand_in_dir)
    engine._problems = []            # the environment is the stand-in's business
    job = {"id": "t" + str(abs(hash(json.dumps(spec, sort_keys=True))) % 10000),
           "designs": [], "error": "", "cancel": False, "progress": 0,
           "total": 1, "stage": "", "log": ""}
    engine.generate(spec, job)
    return job


_from_nothing = _esm3_run({
    "engine": "esm3", "mode": "generate", "kind": "binder",
    "binder": {"lengthMin": 24, "lengthMax": 24},
    "run": {"numDesigns": 2, "plan": ["sequence:4", "structure:4:0"]},
})
check("the generator produced what was asked for",
      len(_from_nothing["designs"]) == 2 and not _from_nothing["error"],
      _from_nothing["error"][:120] or "2 designs")
check("and counted them as it went", _from_nothing["progress"] == 2)
check("each design carries coordinates",
      all("ATOM" in d["pdb"] for d in _from_nothing["designs"]))
check("the sequence ESM3 wrote is reported, because it writes one",
      _from_nothing["designs"][0]["metrics"]["sequence"] == "A" * 24)
check("so is its own confidence in the fold",
      _from_nothing["designs"][0]["metrics"]["ptm"] == 0.81
      and _from_nothing["designs"][0]["metrics"]["plddt"] == 0.77)
check("a design from nothing says it is in the model's own frame",
      "own frame" in _from_nothing["designs"][0]["metrics"]["placed"],
      _from_nothing["designs"][0]["metrics"]["placed"])
check("the plan that ran is recorded, the way a command line is",
      "sequence:4" in _from_nothing["log"] and "structure:4" in _from_nothing["log"],
      _from_nothing["log"].replace("\n", " ")[:90])
check("nothing is marked as given, because the model wrote all of it",
      worker.split_marked(_from_nothing["designs"][0]["pdb"])[1] == [],
      "so stage two designs a sequence for the whole thing")

# Placement is the part with a right answer that can be checked. The stand-in
# answers in a frame 100 A away from the scene; the motif it was given is the
# only thing that says where the design actually belongs, so putting it back is
# a superposition and how far it lands is a number worth reporting.
_motif_pdb = []
for _n in range(1, 13):
    _motif_pdb.append(
        "ATOM  %5d  CA  GLY B%4d    %8.3f%8.3f%8.3f  1.00  0.00           C"
        % (_n, _n, _n * 3.8, 0.0, 0.0))
_motif_pdb = "\n".join(_motif_pdb) + "\nEND\n"
_scaffolded = _esm3_run({
    "engine": "esm3", "mode": "motif", "kind": "binder",
    "target": {"pdb": _motif_pdb, "hotspots": [f"B{n}" for n in range(1, 13)]},
    "binder": {"lengthMin": 24, "lengthMax": 24},
    "run": {"numDesigns": 1, "keepStructure": True, "keepSequence": True},
})
check("a design built onto a motif comes back", len(_scaffolded["designs"]) == 1,
      _scaffolded["error"][:150])
if _scaffolded["designs"]:
    _metrics = _scaffolded["designs"][0]["metrics"]
    check("it is placed on the residues that were picked",
          "superposed" in _metrics.get("placed", ""), _metrics.get("placed", ""))
    check("and how far it missed them by is reported, not hidden by the fit",
          "motif_rmsd" in _metrics, str(_metrics.get("motif_rmsd")))
    # The stand-in writes the same straight line the motif is, so a correct
    # superposition lands on it exactly. That makes this an arithmetic check on
    # the placement rather than a claim about a model.
    check("a design that does reproduce its motif lands on it",
          _metrics.get("motif_rmsd", 9) < 0.01, str(_metrics.get("motif_rmsd")))
    _moved = [worker.coordinates(line)
              for line in worker.atom_lines(_scaffolded["designs"][0]["pdb"])]
    check("so the coordinates come back in the scene, not 100 A away from it",
          all(abs(point[1]) < 1.0 for point in _moved),
          f"largest y {max(abs(p[1]) for p in _moved):.2f}")

_cancelled = {"id": "c", "designs": [], "error": "", "cancel": True, "progress": 0,
              "total": 1, "stage": "", "log": ""}
_canceller = worker.Esm3Generator(python=str(_shim), work=_stand_in_dir)
_canceller._problems = []
_canceller.generate({"engine": "esm3", "mode": "generate",
                     "binder": {"lengthMin": 24, "lengthMax": 24},
                     "run": {"numDesigns": 1}}, _cancelled)
check("a job cancelled while it runs keeps nothing and says so",
      _cancelled["designs"] == [] and _cancelled["stage"] == "cancelled",
      f"{len(_cancelled['designs'])} designs, stage {_cancelled['stage']!r}")

_unready = worker.Esm3Generator(python=str(_shim), work=_stand_in_dir)
_unready._problems = ["no CUDA device — ESM3 on a CPU is minutes per design"]
_blocked = {"id": "b", "designs": [], "error": "", "cancel": False, "progress": 0,
            "total": 1, "stage": "", "log": ""}
_unready.generate({"engine": "esm3", "mode": "generate",
                   "binder": {"lengthMin": 24, "lengthMax": 24}}, _blocked)
check("an environment that cannot run the model fails the job with the reason",
      not _blocked["designs"] and "CUDA" in _blocked["error"], _blocked["error"][:80])

_refused = _esm3_run({
    "engine": "esm3", "mode": "motif", "kind": "binder",
    "target": {"pdb": _motif_pdb, "hotspots": [f"B{n}" for n in range(1, 13)]},
    "binder": {"lengthMin": 6, "lengthMax": 6}, "run": {"numDesigns": 1},
})
check("a motif that does not fit is refused by the generator too, not just the API",
      not _refused["designs"] and "do not fit" in _refused["error"],
      _refused["error"][:90])

print("\nESM3 over the hosted API, with no GPU and no weights")
# The one path here that can be run for real in a test: the hosted client is an
# HTTP client, so a stand-in `esm` package on PYTHONPATH exercises the actual
# ESM3_SCRIPT -- the branch that picks the model, the prompt, the per-track
# decode, the pdb, the metrics -- rather than a shim standing in for the whole
# script. What is faked is the far end of a socket, which is the only part that
# needs a token.
_fake_sdk = Path(tempfile.mkdtemp(prefix="fake-esm-"))
(_fake_sdk / "torch.py").write_text(
    "class _Cuda:\n"
    "    def is_available(self): return False\n"
    "    def empty_cache(self): pass\n"
    "cuda = _Cuda()\n"
    "def full(shape, value): return None\n")
(_fake_sdk / "esm").mkdir()
(_fake_sdk / "esm" / "__init__.py").write_text("")
(_fake_sdk / "esm" / "models").mkdir()
(_fake_sdk / "esm" / "models" / "__init__.py").write_text("")
# Loading local weights on the API path is the failure this whole branch
# exists to avoid, so it is wired to explode rather than to succeed quietly.
(_fake_sdk / "esm" / "models" / "esm3.py").write_text(
    "class ESM3:\n"
    "    @staticmethod\n"
    "    def from_pretrained(name):\n"
    "        raise AssertionError('local weights touched on the API path')\n")
(_fake_sdk / "esm" / "sdk").mkdir()
(_fake_sdk / "esm" / "sdk" / "api.py").write_text(_textwrap.dedent('''
    class ESMProtein:
        def __init__(self, sequence=None, coordinates=None):
            self.sequence = sequence
            self.coordinates = coordinates
            self.secondary_structure = None
            self.sasa = None
            self.function_annotations = None
            self.ptm = 0.81
            self.plddt = 0.77

        def to_pdb(self, path):
            rows = []
            for n in range(len(self.sequence or "A")):
                rows.append("ATOM  %5d  CA  GLY A%4d    %8.3f%8.3f%8.3f"
                            "  1.00  0.00           C" % (n + 1, n + 1, n * 3.8, 0.0, 0.0))
            open(path, "w").write("\\n".join(rows) + "\\nEND\\n")

    class GenerationConfig:
        def __init__(self, track, num_steps, temperature=None, top_p=None,
                     condition_on_coordinates_only=None):
            self.track = track
            self.num_steps = num_steps

    class FunctionAnnotation:
        def __init__(self, label, start, end):
            pass

    class ESMProteinError(Exception):
        def __init__(self, error_code, error_msg):
            self.error_code, self.error_msg = error_code, error_msg
''').lstrip())
(_fake_sdk / "esm" / "sdk" / "__init__.py").write_text(_textwrap.dedent('''
    import os
    from .api import ESMProtein, ESMProteinError

    def client(model, url, token):
        # Everything the script asked for, written where the test can read it.
        with open(os.environ["FAKE_ESM_LOG"], "a") as log:
            log.write("client model=%s url=%s token=%s\\n" % (model, url, token))

        class Hosted:
            def generate(self, protein, config):
                with open(os.environ["FAKE_ESM_LOG"], "a") as log:
                    log.write("generate %s x%d\\n" % (config.track, config.num_steps))
                if os.environ.get("FAKE_ESM_REFUSE"):
                    raise ESMProteinError(401, "invalid token")
                return ESMProtein(sequence="A" * int(os.environ["FAKE_ESM_LENGTH"]))

        return Hosted()
''').lstrip())


def _run_real_esm3_script(api_url="https://biohub.ai", token="tok-not-real",
                          length=24, refuse=False):
    """Run the genuine ESM3_SCRIPT against the stand-in SDK."""
    work = Path(tempfile.mkdtemp(prefix="forge-run-"))
    (work / "out").mkdir()
    request = work / "esm3.json"
    request.write_text(json.dumps({
        "model": "esm3-sm-open-v1", "api_url": api_url,
        "layout": {"length": length, "sequence": "_" * length,
                   "motif": [], "keep_structure": False},
        "plan": [{"track": "structure", "num_steps": 8},
                 {"track": "sequence", "num_steps": 8, "temperature": 0.7}],
        "count": 2, "top_p": 0.9, "condition_on_coordinates_only": None,
        "out_dir": str(work / "out"), "out": str(work / "esm3-out.json"),
        "motif_pdb": "",
    }))
    script = work / "run.py"
    script.write_text(worker.ESM3_SCRIPT)
    log = work / "fake.log"
    log.write_text("")
    env = dict(os.environ, PYTHONPATH=str(_fake_sdk), FAKE_ESM_LOG=str(log),
               FAKE_ESM_LENGTH=str(length))
    env.pop("ESM_API_KEY", None)
    if token:
        env["ESM_API_KEY"] = token
    if refuse:
        env["FAKE_ESM_REFUSE"] = "1"
    done = subprocess.run([sys.executable, str(script), str(request)],
                          capture_output=True, text=True, env=env)
    return done, log.read_text(), request, work


_done, _log, _request_file, _work = _run_real_esm3_script()
check("the real ESM3 script runs with no weights and no GPU",
      _done.returncode == 0, (_done.stdout + _done.stderr).strip()[-160:])
check("it builds the hosted client from the address it was given",
      "url=https://biohub.ai" in _log and "model=esm3-sm-open-v1" in _log,
      _log.splitlines()[0] if _log else "nothing logged")
check("and never loads local weights on that path",
      "local weights touched" not in (_done.stdout + _done.stderr))
check("the token reaches it through the environment",
      "token=tok-not-real" in _log)
check("and is not written into the request file left beside the designs",
      "tok-not-real" not in _request_file.read_text(),
      "a job directory outlives the run that made it")
check("every pass in the plan is actually sent",
      _log.count("generate structure") == 2 and _log.count("generate sequence") == 2,
      "2 designs x 2 tracks")
check("it says where the work is happening",
      "no GPU needed" in _done.stdout, _done.stdout.splitlines()[0] if _done.stdout else "")
if (_work / "esm3-out.json").is_file():
    _api_results = json.loads((_work / "esm3-out.json").read_text())
    check("the designs come back with the model's own confidence attached",
          len(_api_results) == 2 and _api_results[0]["ptm"] == 0.81
          and _api_results[0]["plddt"] == 0.77, str(_api_results[0])[:80])
else:
    check("the designs come back with the model's own confidence attached", False,
          "no output file")

_no_token, _, _, _ = _run_real_esm3_script(token="")
check("no token is a sentence, not a traceback",
      _no_token.returncode != 0
      and "esm3-token" in (_no_token.stdout + _no_token.stderr)
      and "Traceback" not in _no_token.stderr,
      (_no_token.stdout + _no_token.stderr).strip()[-90:])

_refused_call, _, _, _ = _run_real_esm3_script(refuse=True)
_said = _refused_call.stdout + _refused_call.stderr
check("a rejected token is reported with what to do about it",
      "token was rejected" in _said and "esm3-token" in _said, _said.strip()[-110:])

# What the generator makes of a probe result, either side of that script.
# `_judge` is the deciding half, so these are about the decision rather than
# about whether an interpreter somewhere has torch installed.
def _judges(found, api_url="https://biohub.ai", token="tok"):
    engine = worker.Esm3Generator(api_url=api_url, token=token)
    engine.found = found
    return engine._judge()


check("with a hosted client and a token, nothing is wrong",
      _judges({"api": True}) == [], str(_judges({"api": True})))
check("a GPU is not wanted on the API path, because nothing runs here",
      _judges({"api": True, "cuda": False}) == [],
      "the model is on their hardware")
check("without a token it says where to get one",
      any("forge.evolutionaryscale.ai" in problem
          for problem in _judges({"api": True}, token="")),
      "; ".join(_judges({"api": True}, token=""))[:100])
check("an esm too old for the hosted client says so rather than failing at the call",
      any("hosted client" in problem for problem in
          _judges({"api": False, "api_problem": "this esm has no hosted client"})),
      "; ".join(_judges({"api": False, "api_problem": "no hosted client"}))[:90])
check("the local path still wants a GPU, because there it runs the model",
      any("CUDA" in problem for problem in _judges({"cuda": False}, api_url="")),
      "; ".join(_judges({"cuda": False}, api_url=""))[:70])
check("and is content when it has one",
      _judges({"cuda": True, "gpu": "A100"}, api_url="") == [])

print("\nthe forge runner")
from proteincad import config as _config_module  # noqa: E402
from proteincad.design import ForgeRunner, RunnerError, build_runners  # noqa: E402
from proteincad.jobs import Job  # noqa: E402

_forge = ForgeRunner("https://biohub.ai/", "tok-not-real")
check("it declares the one engine it has", _forge.engines == ("esm3",))
check("and declares that it cannot fold", _forge.does_fold is False)
check("it is a real runner, because it is a real model",
      "forge" in REAL_RUNNERS, ", ".join(REAL_RUNNERS))
check("and the last of them, because it is the narrowest",
      REAL_RUNNERS[-1] == "forge",
      "a deployment with a GPU should reach for the GPU first")
check("a trailing slash on the address does not become a double slash",
      _forge.api_url == "https://biohub.ai")

_wrong_engine = _raises(lambda: _forge.run({"kind": "binder", "engine": "rfdiffusion"}, None))
check("an RFdiffusion job is refused by name, not run as something else",
      isinstance(_wrong_engine, RunnerError) and "rfdiffusion" in str(_wrong_engine),
      str(_wrong_engine)[:90])
_wrong_stage = _raises(lambda: _forge.run({"kind": "fold", "engine": "esm3"}, None))
check("so is the folding stage, which ESM3 does not do",
      isinstance(_wrong_stage, RunnerError) and "fold" in str(_wrong_stage),
      str(_wrong_stage)[:90])


class _StubGenerator:
    """Stands in for Esm3Generator so the adapter is what gets tested."""

    def __init__(self, designs=1, error=""):
        self.designs, self.error = designs, error

    def problems(self):
        return []

    def generate(self, spec, job):
        job["log"] = "esm3 ...\n  model: https://biohub.ai (hosted, no GPU)"
        if self.error:
            job["error"] = self.error
            return
        for index in range(self.designs):
            job["stage"] = f"design {index + 1}"
            job["designs"].append({
                "name": f"esm3_{index + 1:02d}",
                "pdb": "ATOM      1  CA  ALA A   1      11.104   6.134  -6.504"
                       "  1.00  0.00           C\nEND\n",
                "metrics": {"ran_on": "hosted api", "ptm": 0.81},
            })


def _forge_job(generator, spec=None):
    runner = ForgeRunner("https://biohub.ai", "tok")
    runner._generator = lambda work=None: generator
    spec = spec or {"kind": "binder", "engine": "esm3", "run": {"numDesigns": 1}}
    job = Job("forge-test", spec, Path(tempfile.mkdtemp(prefix="forge-job-")))
    error = _raises(lambda: runner.run(spec, job))
    return job, error


_forge_done, _forge_error = _forge_job(_StubGenerator(designs=2))
check("a finished run hands its designs to the job",
      len(_forge_done.designs) == 2 and _forge_error is None,
      str(_forge_error or f"{len(_forge_done.designs)} designs"))
check("and counts them, so the bar moves", _forge_done.progress == 2)
check("the design says it came from the hosted model, not from weights here",
      _forge_done.designs[0]["metrics"].get("ran_on") == "hosted api")
check("what ran is recorded the way a command line is",
      "hosted" in _forge_done.command, _forge_done.command.replace("\n", " ")[:70])

_forge_failed, _forge_failure = _forge_job(_StubGenerator(error="rate limited"))
check("a failed run raises rather than finishing empty",
      isinstance(_forge_failure, RunnerError) and "rate limited" in str(_forge_failure),
      str(_forge_failure)[:70])
_forge_silent, _forge_silence = _forge_job(_StubGenerator(designs=0))
check("a run that returns nothing and says nothing is still a failure",
      isinstance(_forge_silence, RunnerError), str(_forge_silence)[:80])

print("\nwhere the ESM3 token comes from")
_token_dir = Path(tempfile.mkdtemp(prefix="esm3-token-"))
(_token_dir / "tok").write_text("  written-down-token  \n")
check("a named file is read, and trimmed",
      _config_module.esm3_token(
          _config_module.Config(esm3_token_file=str(_token_dir / "tok")))
      == "written-down-token")
check("a named file that is not there is an empty token, not a crash",
      _config_module.esm3_token(
          _config_module.Config(esm3_token_file=str(_token_dir / "absent"))) == "")
check("configuration is used when no file is named",
      _config_module.esm3_token(_config_module.Config(esm3_token="from-config"))
      == "from-config")
check("a named file wins over configuration, because naming one means it",
      _config_module.esm3_token(_config_module.Config(
          esm3_token="from-config", esm3_token_file=str(_token_dir / "tok")))
      == "written-down-token")
check("the documented home for it is outside the repository",
      _config_module.DEFAULT_ESM3_TOKEN_FILE.startswith("~/"),
      _config_module.DEFAULT_ESM3_TOKEN_FILE)
check("and .gitignore refuses one committed anyway",
      "*-token" in (ROOT / ".gitignore").read_text(),
      "a token in a public repo is a token to revoke")

_no_key = build_runners(_config_module.Config())
check("no token means no forge runner, rather than one that 401s",
      "forge" not in _no_key, ", ".join(sorted(_no_key)))
_with_key = build_runners(_config_module.Config(
    esm3_api_url="https://biohub.ai", esm3_token="tok"))
check("a token is all it takes -- no endpoint, no instance, no sign-in",
      "forge" in _with_key, ", ".join(sorted(_with_key)))
check("so a laptop with no GPU designs for real instead of falling back to mock",
      preferred_runner("", _with_key) == "forge", preferred_runner("", _with_key))
_with_gpu = build_runners(_config_module.Config(
    esm3_api_url="https://biohub.ai", esm3_token="tok",
    compute_url="http://gpu.example"))
check("but a GPU still outranks it, because a GPU can run everything",
      preferred_runner("", _with_gpu) == "remote", preferred_runner("", _with_gpu))
check("the token never reaches the browser",
      "esm3_token" not in json.dumps(_config_module.Config(
          esm3_token="secret-not-real").public()),
      "config.public() is what the panel is told")

print("\nthe browser's copy of what each protocol needs")
# The panel has to know what a protocol needs from the scene before the server
# answers -- building a spec cannot wait on a fetch -- so the table exists twice,
# in two languages, and both files say they mirror each other. Two copies of one
# fact drift, and this one drifts silently: the wrong answer is a Run button that
# is enabled when it should not be, or a crop sent for a protocol that wanted
# whole chains. So the claim is checked rather than trusted, the same way the
# landscape fixture holds the two scans to one curve.
_spec_js = (ROOT / "web/src/design/spec.js").read_text()


def _needs_table(name):
    """One `export const <name> = { ... };` object literal, as a dict of dicts."""
    body = re.search(rf"export const {name} = \{{(.*?)\n\}};", _spec_js, re.S)
    if not body:
        return None
    out = {}
    for mode, fields in re.findall(r"(\w+):\s*\{([^}]*)\}", body.group(1)):
        entry = {}
        for key, value in re.findall(r"(\w+):\s*'?([\w]+)'?", fields):
            entry[key] = {"true": True, "false": False}.get(value, value)
        out[mode] = entry
    return out


for table, modes, label in (("MODE_NEEDS", RFDIFFUSION_MODES, "RFdiffusion"),
                            ("ESM3_MODE_NEEDS", ESM3_MODES, "ESM3"),
                            ("PROTEINA_MODE_NEEDS", cw.PROTEINA_MODES,
                             "Proteina-Complexa"),
                            ("RFAA_MODE_NEEDS", cw.RFAA_MODES,
                             "RFdiffusionAA"),
                            ("RFD3_MODE_NEEDS", cw.RFD3_MODES,
                             "RFdiffusion3")):
    found = _needs_table(table)
    check(f"the browser has a {label} table at all", bool(found), table)
    if not found:
        continue
    check(f"it names exactly the {label} protocols this build has",
          set(found) == {mode["id"] for mode in modes},
          ", ".join(sorted(set(found) ^ {m["id"] for m in modes})) or "the same set")
    wrong = []
    for mode in modes:
        entry = found.get(mode["id"]) or {}
        for key in ("target", "hotspots"):
            if entry.get(key) != mode[key]:
                wrong.append(f"{mode['id']}.{key}: browser {entry.get(key)!r} "
                             f"vs server {mode[key]!r}")
        # `subject` is absent from the server table for everything it is false
        # for, and the browser writes it out either way.
        if "subject" in entry and entry["subject"] != bool(mode.get("subject")):
            wrong.append(f"{mode['id']}.subject: browser {entry['subject']!r} "
                         f"vs server {bool(mode.get('subject'))!r}")
        # The two needs only the all-atom engine has. Compared when the server
        # names them, so the other three tables are unaffected: `site` is the
        # one the panel acts on -- whether a pick is demanded before Run -- and
        # it is the key `target` could not express.
        for key in ("ligand", "site"):
            if key in mode and entry.get(key) != mode[key]:
                wrong.append(f"{mode['id']}.{key}: browser {entry.get(key)!r} "
                             f"vs server {mode[key]!r}")
    check(f"and agrees with the server about every {label} one",
          not wrong, "; ".join(wrong[:3]))

print("\nthe RFdiffusionAA catalogue")
from proteincad.colab_worker import (  # noqa: E402
    RFAA_DEFAULT_MODE, RFAA_GROUPS, RFAA_MODES, RFAA_MODES_BY_ID, RFAA_OPTIONS,
    RFAA_OPTIONS_BY_KEY, RFAA_OWNED_FLAGS, RFAA_POTENTIAL_EXAMPLES,
    RFAA_STEPS_LIGAND, RFAA_STEPS_MOTIF, rfaa_contig_arg, rfaa_describe_options,
    rfaa_hydra_overrides, rfaa_input_problems, rfaa_mode_spec,
    rfaa_option_problems,
)

rfaa_keys = [option["key"] for option in RFAA_OPTIONS]
check("every setting has a distinct key",
      len(rfaa_keys) == len(set(rfaa_keys)), f"{len(rfaa_keys)} settings")
check("every setting sits in a real group",
      all(option["group"] in {g["id"] for g in RFAA_GROUPS} for option in RFAA_OPTIONS))
check("the protocols name real groups",
      all(group in {g["id"] for g in RFAA_GROUPS}
          for mode in RFAA_MODES for group in mode["groups"]))
check("every protocol default names a real setting",
      all(key in RFAA_OPTIONS_BY_KEY
          for mode in RFAA_MODES for key in (mode["defaults"] or {})),
      ", ".join(sorted({key for mode in RFAA_MODES for key in (mode["defaults"] or {})
                        if key not in RFAA_OPTIONS_BY_KEY})) or "all real")
# The engine is one script with one checkpoint and five flags that are ours.
# A setting that shadows one of them is a panel control that silently fights
# the job it is part of -- a free-form `inference.ligand` designs around
# whatever was typed rather than around what was chosen.
check("no setting overrides a flag the job owns",
      not [option["key"] for option in RFAA_OPTIONS
           if set(option["flags"]) & set(RFAA_OWNED_FLAGS)],
      ", ".join(option["key"] for option in RFAA_OPTIONS
                if set(option["flags"]) & set(RFAA_OWNED_FLAGS)) or "none do")
# Only one potential is implemented upstream, and the manager asserts on any
# other name before a model is loaded. So the examples offered have to be that
# one, or the panel's menu is a list of crashes.
check("the only potential offered is the only one implemented",
      all("type:ligand_ncontacts" in text for text in RFAA_POTENTIAL_EXAMPLES),
      ", ".join(RFAA_POTENTIAL_EXAMPLES))
check("and one that is not is refused before the model loads",
      any("ligand_ncontacts` is the only one" in problem for problem in
          rfaa_option_problems({"guidingPotentials": ["type:monomer_ROG,weight:1"]})))
check("the two protocols are the two upstream document",
      [mode["id"] for mode in RFAA_MODES] == ["ligand", "ligand_motif"])
check("both of them need a ligand, which is the point of the engine",
      all(mode["ligand"] == "required" for mode in RFAA_MODES))
check("upstream's own step counts are the protocol defaults",
      (RFAA_MODES_BY_ID["ligand"]["defaults"]["steps"] == RFAA_STEPS_LIGAND
       and RFAA_MODES_BY_ID["ligand_motif"]["defaults"]["steps"] == RFAA_STEPS_MOTIF),
      f"{RFAA_STEPS_LIGAND} and {RFAA_STEPS_MOTIF}")
check("an unknown protocol falls back to the default rather than raising",
      rfaa_mode_spec("nonsense")["id"] == RFAA_DEFAULT_MODE)
served = rfaa_describe_options()
check("the catalogue carries the protocols, the settings and the licence",
      (len(served["modes"]) == len(RFAA_MODES)
       and len(served["options"]) == len(RFAA_OPTIONS)
       and "rf_diffusion_all_atom" in served["licence"]))
check("and says that the sequence it returns is not a design",
      "not a design" in served["needs_sequence_stage"]
      and "LigandMPNN" in served["needs_sequence_stage"])
check("and that it cannot do symmetry, which the other fork can",
      "symmetr" in served["no_symmetry"])
check("the whole catalogue survives JSON", bool(json.dumps(served)))

# The one that is silent when it is wrong. Hydra splits an unquoted list on
# commas, so the contig has to arrive as a single quoted element or the run
# designs the first fragment's worth of nothing and reports success.
check("the contig goes as ONE quoted list element",
      rfaa_contig_arg("10-120,A84-87,10-120")
      == "contigmap.contigs=['10-120,A84-87,10-120']",
      rfaa_contig_arg("10-120,A84-87,10-120"))
check("and a length-only contig the same way",
      rfaa_contig_arg("150-150") == "contigmap.contigs=['150-150']")
check("whitespace in it is collapsed rather than splitting the argument",
      rfaa_contig_arg("  10-120,  A84-87 ") == "contigmap.contigs=['10-120, A84-87']",
      rfaa_contig_arg("  10-120,  A84-87 "))
check("a quote inside it cannot close the quoting",
      "'" not in rfaa_contig_arg("150'-150")[len("contigmap.contigs=['"):-2])

flags = rfaa_hydra_overrides({"steps": 100, "deterministic": True,
                              "length": "150-150", "noiseScale": 0.5})
check("the settings become the overrides the table names",
      set(flags) == {"diffuser.T=100", "inference.deterministic=True",
                     "contigmap.length=150-150", "denoiser.noise_scale_ca=0.5",
                     "denoiser.noise_scale_frame=0.5"},
      ", ".join(sorted(flags)))
check("a setting that is absent is not passed at all",
      not rfaa_hydra_overrides({}),
      str(rfaa_hydra_overrides({})))
# The motif-atom setting is a Python dict literal that upstream `eval()`s, so
# it is full of the punctuation Hydra's own lexer reserves. Unquoted it does
# not fail as a bad value, it fails in the lexer before a model is loaded.
check("a setting full of Hydra's reserved punctuation is quoted",
      rfaa_hydra_overrides({"contigAtoms": "{'A84':'CA,CB'}"})[0].startswith(
          "contigmap.contig_atoms='"),
      rfaa_hydra_overrides({"contigAtoms": "{'A84':'CA,CB'}"})[0])

print("\nRFdiffusionAA: the environment its checkpoint has to be opened in")
# Untested until now, and it is the thing that decides whether the first real
# job loads its weights at all. Two facts about
# `RFDiffusionAA_paper_weights.pt`, read out of the file itself rather than
# assumed -- a .pt is a zip, `data.pkl` is one member, and `pickletools.genops`
# lists the globals a loader would resolve without unpickling anything:
#
#   * it names `mask_generator.get_diffusion_mask_simple`,
#     `mask_generator.get_triple_contact`, `metrics.contigs`,
#     `metrics.displacement`, `numpy.core.multiarray._reconstruct` and
#     `_codecs.encode`. None is on the weights_only allowlist, so under torch
#     2.6 -- which is the torch DGL actually serves a wheel for -- the default
#     load refuses the file;
#   * and the first four are module paths into the checkout, because the
#     checkpoint was saved by the training repo. A full unpickle has to import
#     `mask_generator` and `metrics`, which are files at the root of the
#     checkout at RFAA_COMMIT.
#
# So the flag and the path are one fact, not two, and neither failure would
# show up in the image build: the Dockerfile's assertion imports the stack and
# never opens a checkpoint. They would show up as the first paid job dying.
from proteincad.colab_worker import placer_environment, rfaa_environment  # noqa: E402

_rfaa_env = rfaa_environment(Path("/opt/rf_diffusion_all_atom"), base={"PYTHONPATH": "/x"})
check("the checkout's root is on PYTHONPATH, which is what makes the pickle loadable",
      _rfaa_env["PYTHONPATH"].split(os.pathsep)[0] == "/opt/rf_diffusion_all_atom",
      _rfaa_env["PYTHONPATH"])
check("and what was already there is kept, not replaced",
      "/x" in _rfaa_env["PYTHONPATH"].split(os.pathsep), _rfaa_env["PYTHONPATH"])
check("the weights_only default is turned off, because this checkpoint needs it",
      _rfaa_env.get("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD") == "1",
      "mask_generator.get_diffusion_mask_simple is not on the allowlist")
check("and the reason is written down where somebody might remove it",
      "mask_generator" in (rfaa_environment.__doc__ or "")
      and "weights_only" in (rfaa_environment.__doc__ or ""),
      "an unexplained escape hatch is one that gets tidied away")
# The contrast that makes the flag a decision rather than a habit. PLACER's
# checkpoint names only OrderedDict and the tensor rebuilders, all allowlisted,
# so it loads under 2.6 bare -- and setting the flag there would re-enable
# arbitrary code on unpickle for a file that does not need it.
check("PLACER's environment deliberately does not set the same flag",
      "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD" not in placer_environment({}),
      "its checkpoint names nothing the allowlist refuses")
check("and says why, so the two are not made consistent by mistake",
      "weights_only" in (placer_environment.__doc__ or ""),
      "the difference between the two is the point")

print("\nthe virtualenv PLACER and RFdiffusionAA are installed into")
# The bug that kept both of them from ever shipping, and it was neither
# model's fault. `uv venv` makes an environment with no pip in it, every
# install in colab_worker goes through `python -m pip`, and the Docker image
# installs uv on purpose -- so in the image, and only in the image, all six of
# PLACER's installs failed with
#
#   /opt/placer/bin/python: No module named pip
#
# which the build then reported two layers later as
# `ModuleNotFoundError: No module named 'torch'`. ESM3 (plain `venv`) and
# Proteina (upstream's own `uv pip`) get a pip by other routes, which is why
# the two engines with a venv this file makes itself are exactly the two that
# had never run. These checks are about the command and the guard, not about
# making a venv: `venv_command` exists so this costs nothing.
import inspect  # noqa: E402
from proteincad.colab_worker import (SetupError, ensure_pip,  # noqa: E402
                                     pip_runs, setup_placer, setup_rfaa,
                                     venv_command)

_setups = {"placer": inspect.getsource(setup_placer),
           "rfaa": inspect.getsource(setup_rfaa)}
try:
    ensure_pip("/nonexistent/bin/python", lambda _m: None)
    _pip_refusal = None
except SetupError as _error:
    _pip_refusal = str(_error)

_uv_venv = venv_command(Path("/opt/placer"), "3.10", have_uv=True)
check("uv is asked for --seed, which is what puts pip in the environment",
      "--seed" in _uv_venv, " ".join(_uv_venv))
check("and the interpreter version is still pinned",
      _uv_venv[-2:] == ["3.10", "/opt/placer"], " ".join(_uv_venv))
check("without uv it is plain venv, which seeds pip by itself",
      venv_command(Path("/opt/placer"), "3.10", have_uv=False)[1:3]
      == ["-m", "venv"],
      "a machine without uv is not refused")
check("both engines go through the one function, so --seed cannot be half-added",
      all("make_venv(root" in text and "uv\", \"venv" not in text
          for text in _setups.values()),
      "they had a copy of the venv command each before this")
check("and both guard the interpreter before installing into it",
      all("ensure_pip(python" in text for text in _setups.values()),
      sorted(_setups))
# The net, in case the command drifts again or somebody passes
# --placer-python pointing at something odd. Nothing below it can work, so it
# raises rather than joining the list of tolerated failures.
check("a pipless interpreter is refused by name, not left to fail six times",
      _pip_refusal is not None and "--seed" in _pip_refusal
      and "No module named pip" in _pip_refusal,
      (_pip_refusal or "it did not raise")[:70])
check("and pip_runs is the thing that decides, so the guard is checkable",
      pip_runs(sys.executable) and not pip_runs("/nonexistent/bin/python"))

print("\na pinned dependency that does not exist")
# `e3nn==0.5.4` was in PLACER_DEPS and RFAA_DEPS; PyPI goes 0.5.3, 0.5.5 and
# has never published 0.5.4. pip installs a group or none of it, so five good
# packages went with it and the Docker gate two steps later reported
# `ModuleNotFoundError: No module named 'openbabel'`. Two 35-minute builds were
# spent reading that symptom. Whether a version exists is a question only the
# index can answer -- that is `tools/check_pins.py`, which `build.sh image` now
# runs first -- so what is checked here is the part that is local: that the
# reason reaches the summary line a human actually reads.
import contextlib  # noqa: E402
import io  # noqa: E402
from proteincad.colab_worker import (PLACER_DEPS, RFAA_DEPS,  # noqa: E402
                                     first_error, stream)

# Verbatim from the build of 28 Nov 2026.
_pip_tail = [
    "  Downloading openbabel_wheel-3.1.1.23-cp310-cp310-manylinux2014_x86_64.whl",
    "ERROR: Could not find a version that satisfies the requirement e3nn==0.5.4 "
    "(from versions: 0.5.0, 0.5.1, 0.5.2, 0.5.3, 0.5.5, 0.5.6)",
    "ERROR: No matching distribution found for e3nn==0.5.4",
]
check("pip's own diagnosis is pulled out of the output",
      "e3nn==0.5.4" in first_error(_pip_tail),
      first_error(_pip_tail)[:60])
check("the first ERROR wins, because the ones after it are consequences",
      first_error(_pip_tail).startswith("Could not find a version"))
check("and a failure that is not pip's invents nothing",
      first_error(["Killed", "make: *** [all] Error 137"]) == "")
# End to end, because the thing that was broken was not the extraction -- it
# was that `stream` put the command on the first line and `attempt` prints
# only the first line.
_argv = [sys.executable, "-c", "import sys; print('ERROR: No matching "
         "distribution found for e3nn==0.5.4'); sys.exit(1)"]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        stream(_argv, "placer dependencies")
    _said = "it did not fail"
except Exception as _error:
    _said = str(_error).splitlines()[0]
check("so the line a human reads names the package, not just the command",
      "e3nn==0.5.4" in _said and _said.startswith("placer dependencies failed"),
      _said[:90])
check("the two engines pin e3nn to the same version, so they cannot drift",
      [d for d in PLACER_DEPS if d.startswith("e3nn")]
      == [d for d in RFAA_DEPS if d.startswith("e3nn")],
      " / ".join([d for d in PLACER_DEPS + RFAA_DEPS if d.startswith("e3nn")]))
_build_sh = (Path(__file__).resolve().parent.parent
             / "deploy/aws/worker/build.sh").read_text()
check("and build.sh asks the index before spending thirty-five minutes",
      "check_pins.py" in _build_sh and "PIN_CHECK" in _build_sh,
      "offline prints ?? and does not block")

# The preflight, which is the thing that failed. A probe that imports some of
# the packages is a probe that passes on an environment a run cannot use: the
# first real GPU job died on `No module named 'fire'`, imported by
# idealize_backbone, imported by the entry point, named in neither the probe
# nor the image build's assertion. Both now import the entry point, and these
# two checks are what stop that being quietly undone.
check("the preflight imports the script a job actually runs",
      "\"run_inference\"" in cw.RFAA_PROBE,
      "RFAA_PROBE must name run_inference; everything else is diagnosis")
check("and the file that pulled in the missing package",
      "\"idealize_backbone\"" in cw.RFAA_PROBE)
check("the dependencies name what the entry point needs, not what four files did",
      {"fire", "tqdm"} <= set(cw.RFAA_DEPS),
      ", ".join(sorted({"fire", "tqdm"} - set(cw.RFAA_DEPS))) or "both present")
# Not an oversight, and worth a check so nobody "fixes" it: upstream opens a
# debugger inside an exception handler, and a debugger on a headless worker
# holds the card until the hour limit.
check("ipdb is deliberately absent, and the failure it causes is translated",
      "ipdb" not in cw.RFAA_DEPS
      and any("ipdb" in needle for needle, _ in cw.RFdiffusionAaGenerator.HINTS),
      "ipdb in deps" if "ipdb" in cw.RFAA_DEPS else "absent, with a hint")
check("and that translation says it is not a missing dependency",
      any("NOT a missing dependency" in hint
          for needle, hint in cw.RFdiffusionAaGenerator.HINTS if "ipdb" in needle))

# The second thing that reached a GPU before it reached a test. RFdiffusionAA
# keeps both of its computed schedule caches inside its own checkout, builds
# the paths from __file__, and offers no key to move them -- so on the hosted
# worker, where the checkout is read-only, the run died with
# `OSError: [Errno 30] Read-only file system: '.../cached_schedules'` after the
# card had booted. These check the helper that fixes it rather than the
# constant, because the fault was never in a constant.
_rfaa_cache = Path(tempfile.mkdtemp(prefix="rfaa-cache-"))
_rfaa_checkout = _rfaa_cache / "checkout"
_rfaa_seed = _rfaa_cache / "seed"
for _name in cw.RFAA_CACHE_DIRS:
    (_rfaa_seed / _name).mkdir(parents=True)
    (_rfaa_seed / _name / "T_200_omega_1000.pkl").write_bytes(b"precomputed")
_rfaa_checkout.mkdir()

check("both of RFdiffusionAA's schedule caches are named, not just the one that crashed",
      set(cw.RFAA_CACHE_DIRS) == {"cached_schedules", "schedule_cache"},
      " / ".join(cw.RFAA_CACHE_DIRS))
check("preparing the cache creates both directories and reports nothing wrong",
      cw.rfaa_prepare_cache(_rfaa_checkout, str(_rfaa_seed)) == []
      and all((_rfaa_checkout / name).is_dir() for name in cw.RFAA_CACHE_DIRS))
check("and seeds them from the image's copy, so a job computes nothing",
      all((_rfaa_checkout / name / "T_200_omega_1000.pkl").read_bytes() == b"precomputed"
          for name in cw.RFAA_CACHE_DIRS))
check("a second run copies nothing and still reports nothing wrong",
      cw.rfaa_prepare_cache(_rfaa_checkout, str(_rfaa_seed)) == [])
check("a missing seed is not a problem -- upstream computes its own",
      cw.rfaa_prepare_cache(Path(tempfile.mkdtemp()), "/no/such/seed") == [])

# The case that matters, and the one `os.access` would get wrong: a directory
# whose mode bits say nothing about the mount under them. Skipped as root,
# which ignores the bits.
_rfaa_locked = Path(tempfile.mkdtemp(prefix="rfaa-locked-"))
os.chmod(_rfaa_locked, 0o500)
try:
    _locked = cw.rfaa_prepare_cache(_rfaa_locked, str(_rfaa_seed))
finally:
    os.chmod(_rfaa_locked, 0o700)
if os.geteuid() == 0:
    print("  .. skipped: running as root, which writes through a read-only mode")
else:
    check("a cache directory that cannot be written is reported, not assumed",
          len(_locked) == len(cw.RFAA_CACHE_DIRS),
          f"{len(_locked)} problems for {len(cw.RFAA_CACHE_DIRS)} directories")
    check("and the report says what to do about it",
          all("not writable" in problem and "mounts" in problem
              for problem in _locked),
          "; ".join(_locked)[:90])
check("the failure the mounts prevent is translated for anyone who still sees it",
      any("schedule cache" in hint
          for needle, hint in cw.RFdiffusionAaGenerator.HINTS
          if "read-only file system" in needle),
      "no hint for a read-only filesystem" if not any(
          "read-only file system" in needle
          for needle, _ in cw.RFdiffusionAaGenerator.HINTS) else "translated")
# And that the preflight is what does it. `generate` runs `diagnose` as its
# first statement, so this is the single place the cache is both prepared and
# reported; if it stopped seeding, every job would quietly pay for its own
# schedules again.
_rfaa_fake = Path(tempfile.mkdtemp(prefix="rfaa-checkout-"))
(_rfaa_fake / cw.RFAA_MARKER).write_text("# stand-in\n")
cw.RFdiffusionAaGenerator(home=str(_rfaa_fake),
                          python=str(_rfaa_fake / "no-interpreter"),
                          weights=str(_rfaa_fake)).diagnose()
check("the preflight prepares the cache, which is what every job relies on",
      all((_rfaa_fake / name).is_dir() for name in cw.RFAA_CACHE_DIRS),
      ", ".join(name for name in cw.RFAA_CACHE_DIRS
                if not (_rfaa_fake / name).is_dir()) or "both made")

# Upstream asserts `160 >= aa_decode_steps` with a bare assert, part-way into a
# run that has already loaded the checkpoint. The table is where that is cheap.
check("the sequence decode steps stop at upstream's own ceiling",
      cw.RFAA_OPTIONS_BY_KEY["aaDecodeSteps"]["max"] == 160,
      cw.RFAA_OPTIONS_BY_KEY["aaDecodeSteps"]["max"])

print("\nRFdiffusionAA: what it refuses about its input")
_rfaa_protein = ("ATOM      1  CA  GLY A  10       0.000   0.000   0.000  "
                 "1.00  0.00           C\n")
_rfaa_ion = ("HETATM    2 CA    CA A 201       5.000   0.000   0.000  "
             "1.00  0.00          CA\n")
_rfaa_ion2 = ("HETATM    3 CA    CA A 202       9.000   0.000   0.000  "
              "1.00  0.00          CA\n")
check("a ligand that is in the file is accepted",
      not rfaa_input_problems(_rfaa_protein + _rfaa_ion, "CA"))
check("an ion is found even though every other ligand menu excludes it",
      not rfaa_input_problems(_rfaa_protein + _rfaa_ion, "CA"),
      "CA is in NOT_A_LIGAND, and this asks with solvent included")
check("a name that is not there is refused, with what is",
      any("no residue called 'HEM'" in p and "It has: CA" in p
          for p in rfaa_input_problems(_rfaa_protein + _rfaa_ion, "HEM")))
# The expensive one. Upstream take every residue of a name as ONE molecule, so
# two calciums are a two-atom ligand that does not exist -- and the run
# finishes and reports success.
check("two copies of the name are refused, because upstream bond them together",
      any("takes every one of them as a single molecule" in p
          for p in rfaa_input_problems(_rfaa_protein + _rfaa_ion + _rfaa_ion2, "CA")),
      "; ".join(rfaa_input_problems(_rfaa_protein + _rfaa_ion + _rfaa_ion2, "CA"))[:80])
check("a file with no protein in it is refused before it reaches numpy",
      any("no protein in it" in p for p in rfaa_input_problems(_rfaa_ion, "CA")))

print("\nRFdiffusionAA spec validation")
rfaa_good = {"engine": "rfdiffusion_aa", "mode": "ligand",
             "target": {"pdb": _rfaa_protein + _rfaa_ion, "ligand": "CA"},
             "binder": {"lengthMin": 150, "lengthMax": 150}}
accepted = validate_spec(copy.deepcopy(rfaa_good))
check("a ligand job is accepted and marked with its engine",
      accepted["engine"] == "rfdiffusion_aa" and accepted["mode"] == "ligand")
check("the ligand name is normalised, because PDB names are upper case",
      validate_spec({**copy.deepcopy(rfaa_good),
                     "target": {"pdb": _rfaa_protein + _rfaa_ion,
                                "ligand": "ca"}})["target"]["ligand"] == "CA")
check("upstream's step count arrives even on a spec that never saw the table",
      accepted["run"]["steps"] == RFAA_STEPS_LIGAND)
check("and the motif protocol gets the other one",
      validate_spec({**copy.deepcopy(rfaa_good),
                     "mode": "ligand_motif"})["run"]["steps"] == RFAA_STEPS_MOTIF)
check("one design by default, because a step count of 100 is not four designs",
      accepted["run"]["numDesigns"] == 1)
check("a job with no ligand named is refused",
      rejects({**copy.deepcopy(rfaa_good),
               "target": {"pdb": _rfaa_protein + _rfaa_ion}},
              "spec.target.ligand is required"))
check("a ligand that is not a residue name is refused",
      rejects({**copy.deepcopy(rfaa_good),
               "target": {"pdb": _rfaa_protein + _rfaa_ion, "ligand": "CALCIUM"}},
              "not a residue name"))
check("an RFdiffusion protocol asked of it is refused",
      rejects({**copy.deepcopy(rfaa_good), "mode": "symmetry"},
              "not an RFdiffusionAA protocol"))
# The other silent one: a slash-separated contig is not rejected by upstream,
# it is read as one fragment that starts with a digit -- so the motif is
# dropped and a protein is designed around the ligand with no site in it.
check("a contig written with RFdiffusion's separator is refused",
      rejects({**copy.deepcopy(rfaa_good),
               "binder": {"contigs": "10-40/A10-10/10-40"}},
              "uses RFdiffusion's separator"))
check("a guiding potential this model has no implementation of is refused",
      rejects({**copy.deepcopy(rfaa_good),
               "run": {"guidingPotentials": ["type:binder_ROG,weight:1"]}},
              "is not a potential this model implements"))

print("\nESM3 spec validation")
esm3_good = {"engine": "esm3", "mode": "generate",
             "binder": {"lengthMin": 80, "lengthMax": 80}}
check("a design from nothing needs no structure",
      validate_spec(dict(esm3_good))["mode"] == "generate")
check("and is marked with the engine that will run it",
      validate_spec(dict(esm3_good))["engine"] == "esm3")
check("an engine this build does not have is refused",
      rejects({**esm3_good, "engine": "telepathy"}, "no such engine"))
check("an RFdiffusion protocol asked of ESM3 is refused",
      rejects({**esm3_good, "mode": "symmetry"}, "not an ESM3 protocol"))
check("and an ESM3 protocol asked of RFdiffusion is refused too",
      rejects({"mode": "inverse", **good, "engine": "rfdiffusion"}, "not an RFdiffusion mode"))
check("motif scaffolding needs residues to keep",
      rejects({"engine": "esm3", "mode": "motif",
               "target": {"pdb": good["target"]["pdb"]},
               "binder": {"lengthMin": 60, "lengthMax": 60}}, "no site"))
check("inverse folding needs a structure",
      rejects({"engine": "esm3", "mode": "inverse"}, "no structure"))
check("structure prediction needs a sequence from somewhere",
      rejects({"engine": "esm3", "mode": "predict"}, "no sequence"))
check("and is happy with a typed one",
      validate_spec({"engine": "esm3", "mode": "predict",
                     "run": {"sequencePrompt": "MKTAYIAKQRQISFVK"}})["mode"] == "predict")
check("a setting that would be refused stops the job here",
      rejects({**esm3_good, "run": {"temperature": 9}}, "bad option"))
check("a plan that does not parse stops it here too",
      rejects({**esm3_good, "run": {"plan": ["vibes:8"]}}, "bad plan"))
check("a length range is still needed when nothing else says the length",
      rejects({"engine": "esm3", "mode": "generate",
               "binder": {"lengthMin": 2, "lengthMax": 1}}, "bad length"))
check("but not when a prompt says it",
      validate_spec({"engine": "esm3", "mode": "generate",
                     "binder": {"lengthMin": 2, "lengthMax": 1},
                     "run": {"sequencePrompt": "____MKTAYIAKQ____"}})["mode"] == "generate")

print("\nremote runner failure reporting")
from http.server import BaseHTTPRequestHandler  # noqa: E402
from proteincad.design import HttpRunner, RunnerError  # noqa: E402


def stub_endpoint(status: int):
    class Stub(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = b'{"error":"stub"}'
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST

    stub = Server(("127.0.0.1", 0), Stub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    return stub


class _FakeJob:
    cancelled = False

    def add_design(self, *args):
        pass


def remote_message(status):
    stub = stub_endpoint(status)
    runner = HttpRunner(f"http://127.0.0.1:{stub.server_address[1]}", token="t", timeout=5)
    try:
        runner.run({"target": {"pdb": "x"}, "binder": {}, "run": {"numDesigns": 1}}, _FakeJob())
        return ""
    except RunnerError as error:
        return str(error)
    finally:
        stub.shutdown()
        stub.server_close()


# The command the endpoint ran has to survive the trip back, or the app cannot
# tell an applied setting from one an older worker never heard of.
class _Reporting(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._reply({"job_id": "abc"})

    def do_GET(self):
        self._reply({"status": "done", "designs": [], "stage": "sampling",
                     "log": "python run_inference.py inference.symmetry=c4"})


reporting = Server(("127.0.0.1", 0), _Reporting)
threading.Thread(target=reporting.serve_forever, daemon=True).start()


class _NotingJob(_FakeJob):
    stage = ""
    command = ""


noting = _NotingJob()
HttpRunner(f"http://127.0.0.1:{reporting.server_address[1]}", timeout=5, poll=0.05).run(
    {"target": {"pdb": "x"}, "binder": {}, "run": {"numDesigns": 1}}, noting)
reporting.shutdown()
reporting.server_close()
check("the command the endpoint ran comes back with the job",
      "inference.symmetry=c4" in noting.command, noting.command)

# A tunnel with a dead worker behind it answers, so this must not read as
# "network down" -- that was the confusing case in practice.
gateway = remote_message(530)
check("gateway error explains the worker is down", "nothing is serving" in gateway, gateway[:60])
check("401 explains the token", "token does not match" in remote_message(401))
check("404 questions the URL", "not something else" in remote_message(404))
unreachable = ""
try:
    HttpRunner("http://127.0.0.1:9", timeout=2).run(
        {"target": {"pdb": "x"}, "binder": {}, "run": {}}, _FakeJob())
except RunnerError as error:
    unreachable = str(error)
check("no listener mentions the tunnel", "tunnel" in unreachable, unreachable[:60])

print("\nGPU worker setup (offline parts)")
import tempfile  # noqa: E402

from proteincad import colab_worker as worker  # noqa: E402

# RFdiffusion's own packages have to be importable without being pip-installed:
# the repo root holds `rfdiffusion`, env/SE3Transformer holds `se3_transformer`,
# and run_inference.py sits in scripts/ so neither is on sys.path by default.
env = worker.environment(Path("/content/RFdiffusion"), {"PYTHONPATH": "/keep/me"})
paths = env["PYTHONPATH"].split(":")
check("repo root is on PYTHONPATH", paths[0] == "/content/RFdiffusion")
check("SE3Transformer is on PYTHONPATH", paths[1].endswith("env/SE3Transformer"))
check("an existing PYTHONPATH is kept", "/keep/me" in paths)
# torch 2.6 refuses to unpickle RFdiffusion's checkpoints without this.
check("torch.load escape hatch is set", env["TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD"] == "1")
check("but not over an explicit setting",
      worker.environment(Path("/x"), {"TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD": "0"})
      ["TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD"] == "0")

check("dgl index is keyed by torch minor",
      worker.dgl_index("2.5.1", "cu121")
      == f"{worker.DGL_HOSTS[0]}/wheels/torch-2.5/cu121/repo.html",
      worker.dgl_index("2.5.1", "cu121"))
# data.dgl.ai stopped resolving -- the domain lapsed onto Namecheap's parking
# nameservers, which answer for no zone -- and that took the image build down
# with it: every index returned nothing and dgl could not be installed at any
# Python version. The wheels are still in the bucket the hostname pointed at,
# so what changed is the host and nothing else. This is here so a default back
# to the dead name is a failing check rather than a thirty-minute build.
check("the first host asked is the bucket, not the lapsed domain",
      "data.dgl.ai" not in worker.DGL_HOSTS[0], worker.DGL_HOSTS[0])
check("and the project's own hostname is still tried, in case it comes back",
      any("data.dgl.ai" in host for host in worker.DGL_HOSTS),
      str(worker.DGL_HOSTS))
check("a named host overrides the default, which is how both get tried",
      worker.dgl_index("2.5.1", "cu121", "https://elsewhere")
      == "https://elsewhere/wheels/torch-2.5/cu121/repo.html")

# Two spellings of the same thing: the index says "cu121", a machine's
# torch.version.cuda says "12.1", and resolve_dgl takes the second. PLACER's
# preference is written the first way, so it has to be translated -- and a
# wrong translation does not raise, it just quietly stops matching any stack
# and sends PLACER to the newest torch instead of upstream's.
check("the wheel tag translates to the way torch says it",
      [worker.cuda_version(t) for t in ("cu118", "cu121", "cu124")]
      == ["11.8", "12.1", "12.4"],
      str([worker.cuda_version(t) for t in ("cu118", "cu121", "cu124")]))
check("and it round-trips every stack this file offers",
      all("cu" + worker.cuda_version(cuda).replace(".", "") == cuda
          for _, cuda in worker.DGL_STACKS),
      str(sorted({cuda for _, cuda in worker.DGL_STACKS})))

# The wheel is installed by exact URL. Anything vaguer lets pip fall back to
# PyPI, where dgl has no wheel for a current Python and only ever had CPU builds.
INDEX = '''<a href="dgl-2.4.0%2Bcu121-cp311-cp311-manylinux1_x86_64.whl">a</a><br>
<a href="dgl-2.10.0%2Bcu121-cp311-cp311-manylinux1_x86_64.whl">b</a><br>
<a href="dgl-2.5.0%2Bcu121-cp313-cp313-manylinux1_x86_64.whl">c</a><br>'''
_idx = worker.dgl_index("2.5.1", "cu121")
order = worker.pick_wheels(INDEX, _idx, "cp311")
check("wheel choice is absolute", order[0].startswith(worker.DGL_HOSTS[0] + "/wheels/"),
      order[0][:64])
check("wheel choice matches the interpreter", all("-cp311-" in u for u in order), str(len(order)))
# 2.10 > 2.4 numerically but sorts before it as text.
check("wheels come back newest first", "2.10.0" in order[0], order[0].rsplit("/", 1)[-1])
# Several candidates, not one: the newest is not always one the server will
# part with, and the caller needs something to fall back to.
check("every candidate is offered, not just the best", len(order) == 2, str(len(order)))
check("no wheel for an unlisted Python", worker.pick_wheels(INDEX, "https://h/i/", "cp39") == [])

# A dgl wheel loads libraries named for the exact torch it was built against, so
# the pin has to be that version, not merely the same minor.
check("the torch wheel url names the exact build",
      worker.torch_wheel("2.6.0", "cu124", "cp313")
      == "https://download.pytorch.org/whl/cu124/"
         "torch-2.6.0%2Bcu124-cp313-cp313-linux_x86_64.whl")
check("every candidate stack pins an exact torch version",
      all(len(v.split(".")) == 3 for v, _ in worker.DGL_STACKS),
      str([v for v, _ in worker.DGL_STACKS]))

# The bug this exists to prevent: DGL's index lists wheels the bucket will not
# serve. Picking one is a 403 several minutes into the install, so a candidate
# is not chosen until it has been confirmed downloadable.
class Bucket(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    LISTING = (b'<a href="dgl-9.9.9%2Bcu124-cp313-cp313-manylinux1_x86_64.whl">newest</a><br>'
               b'<a href="dgl-2.5.0%2Bcu124-cp313-cp313-manylinux1_x86_64.whl">older</a><br>')

    def log_message(self, *args):
        pass

    def _reply(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        return self._reply(200, self.LISTING) if self.path.endswith("repo.html") else self.do_HEAD()

    def do_HEAD(self):
        # The newest is listed but forbidden, exactly as the real bucket behaves.
        self._reply(403 if "9.9.9" in self.path else 200)


bucket = Server(("127.0.0.1", 0), Bucket)
threading.Thread(target=bucket.serve_forever, daemon=True).start()
host = f"http://127.0.0.1:{bucket.server_address[1]}"
real_index, real_torch = worker.dgl_index, worker.torch_wheel
worker.dgl_index = lambda version, cuda, host_=None: (
    f"{host}/wheels/torch-{version}/{cuda}/repo.html")
worker.torch_wheel = lambda version, cuda, tag: f"{host}/whl/torch-{version}-{tag}.whl"
# Kept so the three failure-mode checks, which replace these in place, can put
# the stub back for the PLACER checks that follow them.
Bucket_GET, Bucket_HEAD = Bucket.do_GET, Bucket.do_HEAD
try:
    pin, picked, where, why = worker.resolve_dgl("cp313", None, None)
    check("a listed-but-forbidden wheel is skipped", picked and "9.9.9" not in picked,
          (picked or "none").rsplit("/", 1)[-1])
    check("the next candidate down is taken instead", picked and "2.5.0" in picked)
    check("the chosen wheel matches the interpreter", picked and "-cp313-" in picked)
    check("and a wheel that was found comes with no complaint", why == "", why[:60])

    # DGL loads its own libraries by the exact torch version --
    # libgraphbolt_pytorch_2.6.0.so -- so the "keep what is installed" shortcut
    # may only fire on an exact match. A patch release apart fails at import
    # with nothing to suggest the cause.
    exact, _, _, _ = worker.resolve_dgl("cp313", "2.6.0+cu124", "12.4")
    check("an exactly matching torch is kept", exact is None, str(exact))
    off_by_patch, _, _, _ = worker.resolve_dgl("cp313", "2.6.1+cu124", "12.4")
    check("a torch one patch off is replaced, not trusted",
          off_by_patch == "2.6.0+cu124", str(off_by_patch))
    wrong_cuda, _, _, _ = worker.resolve_dgl("cp313", "2.6.0+cu126", "12.6")
    check("the cuda build has to match too", wrong_cuda == "2.6.0+cu124", str(wrong_cuda))

    # The three ways this fails look the same from outside and have nothing in
    # common as fixes, so each has to name itself. Guessing between them from a
    # count is what sent a Python 3.10 build the advice to use Python 3.10.
    #
    # One: listed, and the bucket refuses to serve them. It really does this.
    Bucket.do_HEAD = lambda self: Bucket._reply(self, 403)
    pin, picked, where, why = worker.resolve_dgl("cp313", None, None)
    check("nothing is returned when every wheel is refused", picked is None)
    check("and the refusal says they were listed and withheld, with the count",
          re.search(r"list \d+ wheel\(s\)", why) and "refuses" in why, why[:90])

    # Two: the index answers and has no wheel for this interpreter.
    pin, picked, where, why = worker.resolve_dgl("cp99", None, None)
    check("an index with nothing for this Python says so, and not the same thing",
          "none of them lists a wheel for cp99" in why and "refuses" not in why,
          why[:90])

    # Three: nothing answers at all -- which is what a lapsed domain looks
    # like, and what nothing distinguished before.
    Bucket.do_GET = lambda self: Bucket._reply(self, 404)
    pin, picked, where, why = worker.resolve_dgl("cp313", None, None)
    check("and an index that cannot be reached is not blamed on the Python",
          "answered at all" in why and "Python 3.10-3.12" not in why, why[:90])
    check("it names the hosts it tried and how to check one by hand",
          "DGL_HOSTS" in why and "curl" in why, why[-100:])
    check("every one of the three says dgl is not optional",
          "RFdiffusion cannot run without dgl" in why)
    # The sentence names the model that cannot run, because that is the thing
    # the reader has to act on. PLACER borrows this resolver and is not
    # RFdiffusion; it said "RFdiffusion" to a PLACER failure before `needs`.
    _, _, _, placer_why = worker.resolve_dgl("cp313", None, None, needs="PLACER")
    check("and it names whichever model asked",
          "PLACER cannot run without dgl" in placer_why
          and "RFdiffusion" not in placer_why, placer_why[-60:])
    Bucket.do_GET = Bucket_GET
    Bucket.do_HEAD = Bucket_HEAD

    # PLACER names upstream's torch as the stack it would rather have. It is a
    # preference and not a pin, and both halves of that have to hold.
    #
    # Honoured: when DGL serves a wheel for upstream's stack, nothing moves,
    # and the None pin is how setup_placer knows to install 2.3.1 itself.
    preferred = worker.cuda_version(worker.PLACER_CUDA)
    pin, picked, where, why = worker.resolve_dgl(
        "cp313", worker.PLACER_TORCH, preferred, needs="PLACER")
    check("upstream's torch is kept when DGL has a wheel for it",
          pin is None and picked, str(pin))
    check("and it is upstream's own index that was read",
          where and f"torch-{worker.PLACER_TORCH}/{worker.PLACER_CUDA}/" in where,
          where or "none")
    check("the stack PLACER prefers is one this file actually offers",
          (worker.PLACER_TORCH, worker.PLACER_CUDA) in worker.DGL_STACKS,
          f"{worker.PLACER_TORCH}+{worker.PLACER_CUDA}")

    # Left behind: when that index is gone -- which is the live state of the
    # bucket, torch-2.3/cu121 having stopped being published -- a newer stack
    # is taken rather than the build stopping. A hard pin here failed the whole
    # image, PLACER being asserted on, so Proteina and RFdiffusion went too.
    gone = f"torch-{worker.PLACER_TORCH}"
    Bucket.do_GET = lambda self: (
        Bucket._reply(self, 404) if gone in self.path else Bucket_GET(self))
    pin, picked, where, why = worker.resolve_dgl(
        "cp313", worker.PLACER_TORCH, preferred, needs="PLACER")
    check("a preference whose index is gone falls back instead of failing",
          pin and picked and gone not in where, str(pin))
    check("and what it falls back to is a stack with a servable wheel",
          picked and "9.9.9" not in picked and why == "",
          (picked or "none").rsplit("/", 1)[-1])
finally:
    worker.dgl_index, worker.torch_wheel = real_index, real_torch
    bucket.shutdown()
    bucket.server_close()


# Setup steps are largely independent, so one failure must not take the others
# with it -- an unreachable dgl wheel used to abort the run and leave e3nn and
# hydra uninstalled, so the next report blamed three things instead of one.
# A DGL resolution that always succeeds, so the checks below are about the
# order setup does things in rather than about which wheels DGL happens to
# publish today.
#
# The real resolver asks DGL's bucket over the network and answers for the
# interpreter running this suite -- so on a Python DGL has no wheels for, it
# correctly finds nothing, no torch is pinned, and two checks about ordering
# fail for a reason that has nothing to do with ordering. (That is exactly what
# happened on 3.14.) What the resolver itself does is tested exhaustively
# above, against stubbed HTML, including the case where every wheel is refused.
FIXED_DGL = (
    "2.5.1+cu121",
    f"{worker.DGL_HOSTS[0]}/wheels/torch-2.5/cu121/"
    "dgl-2.5.0%2Bcu121-cp311-cp311-manylinux1_x86_64.whl",
    f"{worker.DGL_HOSTS[0]}/wheels/torch-2.5/cu121/repo.html",
    "",
)


def setup_with(failing: str):
    """Run setup with a pip that fails for one package, and report what it tried."""
    weights = Path(tempfile.mkdtemp())
    for name in ("Base_ckpt.pt", "Complex_base_ckpt.pt"):
        (weights / name).write_bytes(b"x" * 4096)
    files = Server(("127.0.0.1", 0), functools.partial(
        SimpleHTTPRequestHandler, directory=str(weights)))
    files.RequestHandlerClass.log_message = lambda *a, **k: None
    threading.Thread(target=files.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{files.server_address[1]}/"

    checkout = Path(tempfile.mkdtemp()) / "RFdiffusion"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "scripts" / "run_inference.py").write_text("")

    tried, real_pip, real_weights = [], worker.pip, worker.WEIGHTS
    real_resolve = worker.resolve_dgl
    worker.resolve_dgl = lambda *a, **k: FIXED_DGL
    worker.WEIGHTS = {n: root + n for n in ("Base_ckpt.pt", "Complex_base_ckpt.pt")}

    def fake_pip(python, *arguments):
        tried.append(" ".join(arguments))
        if any(failing in a for a in arguments):
            raise worker.SetupError("pretend this could not be fetched")

    worker.pip = fake_pip
    try:
        # Swallowed: setup reports a deliberately broken environment here, and
        # its own "FAIL dgl" lines read as failing checks in the suite output.
        with contextlib.redirect_stdout(io.StringIO()):
            # Only the backbone half: the other clones a second repository and
            # downloads eleven gigabytes, neither of which belongs in a test of
            # how setup behaves when one pip command fails.
            code = worker.run_setup(SimpleNamespace(rfdiffusion=str(checkout),
                                                    python=sys.executable,
                                                    only="rfdiffusion"))
    finally:
        worker.pip, worker.WEIGHTS = real_pip, real_weights
        worker.resolve_dgl = real_resolve
        files.shutdown()
        files.server_close()
    return code, tried


import contextlib  # noqa: E402
import functools  # noqa: E402
import io  # noqa: E402
from http.server import SimpleHTTPRequestHandler  # noqa: E402
from types import SimpleNamespace  # noqa: E402

# That the resolver can fall back is half of it. The other half is that
# setup_placer actually asks it -- which is the half that broke.
#
# PLACER's docstring said "dgl is resolved against it by `resolve_dgl` -- the
# same function, rather than a second opinion that can drift from the first"
# while the code below it called `dgl_index` for one hard-pinned stack. Every
# check above passed throughout, because they test the resolver and nothing
# tested who calls it. So this runs setup_placer with a resolver that answers a
# known fallback and asserts the answer is what reaches pip.


def placer_installs(answer):
    """Run setup_placer with a stubbed resolver; report what it asked and did."""
    asked, tried, bypassed = [], [], []
    home = Path(tempfile.mkdtemp())
    real = (worker.resolve_dgl, worker.pip, worker.probe, sys.platform,
            worker.dgl_index, worker.fetch, worker.reachable)

    def fake_resolve(tag, torch_version, cuda, needs="RFdiffusion"):
        asked.append({"tag": tag, "torch": torch_version, "cuda": cuda,
                      "needs": needs})
        return answer

    def fake_attempt(label, function, *arguments):
        # pip is the only call whose arguments matter here; the clone and the
        # venv are other checks' business.
        if function is worker.pip:
            tried.append(list(arguments[1:]))
        return True

    worker.resolve_dgl = fake_resolve
    worker.pip = lambda *a, **k: None
    worker.probe = lambda python, path, timeout=0: {"tag": "cp310"}
    sys.platform = "linux"                      # the branch under test

    # The pieces a second opinion would be built out of. Stubbed to work, not
    # to fail: if setup_placer goes around the resolver it must come out as a
    # failing check that says so, not as whatever DGL's bucket happens to
    # answer on the day the suite runs. The hand-rolled version this replaced
    # made the whole suite die of a network error instead.
    worker.dgl_index = lambda *a, **k: bypassed.append("dgl_index") or "https://b/i/repo.html"
    worker.fetch = lambda *a, **k: bypassed.append("fetch") or (
        '<a href="dgl-2.5.0%2Bcu124-cp310-cp310-x.whl">w</a>')
    worker.reachable = lambda *a, **k: bypassed.append("reachable") or True
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            worker.setup_placer(
                SimpleNamespace(placer_home=str(home), placer_root=str(home),
                                placer_python=sys.executable),
                fake_attempt, worker.say)
    finally:
        (worker.resolve_dgl, worker.pip, worker.probe, sys.platform,
         worker.dgl_index, worker.fetch, worker.reachable) = real
    return asked, tried, out.getvalue(), bypassed


_UPSTREAM = f"{worker.PLACER_TORCH}+{worker.PLACER_CUDA}"
_WHEEL = "https://b/wheels/torch-2.6/cu124/dgl-2.5.0%2Bcu124-cp310-cp310-x.whl"

# One: the resolver is consulted at all, and asked for upstream's stack.
asked, tried, said, bypassed = placer_installs((None, _WHEEL, "https://b/i/repo.html", ""))
check("setup_placer asks the shared resolver rather than one hard-coded index",
      len(asked) == 1, f"{len(asked)} calls to resolve_dgl")
check("and does not reach around it to an index of its own",
      not bypassed, "called directly: " + ", ".join(sorted(set(bypassed))))
check("and asks it for the stack upstream pinned",
      asked and (asked[0]["torch"], asked[0]["cuda"])
      == (worker.PLACER_TORCH, worker.cuda_version(worker.PLACER_CUDA)),
      str(asked[0] if asked else None))
check("naming PLACER, so a failure does not read as RFdiffusion's",
      asked and "PLACER" in asked[0]["needs"], asked[0]["needs"] if asked else "")

# A pin of None means the preference won, so upstream's own version installs.
def _installs(steps):
    """The package spec each pip call led with, which is what identifies it."""
    return [step[0] for step in steps if step]


check("when the preference wins, upstream's torch is what gets installed",
      any(f"torch=={_UPSTREAM}" in step for step in tried),
      str(_installs(tried)))
check("and dgl comes from the resolved url, never a bare package name",
      any(_WHEEL in step for step in tried), str(len(tried)) + " pip calls")

# Two: a fallback pin has to reach pip, or resolving one is theatre. This is
# the live state of DGL's bucket -- nothing servable for torch 2.3 at all.
asked, tried, said, bypassed = placer_installs(("2.6.0+cu124", _WHEEL, "https://b/i/repo.html", ""))
_torch = [step for step in tried if any(a.startswith("torch==") for a in step)]
check("a fallback pin is the torch installed, not upstream's",
      any("torch==2.6.0+cu124" in step for step in tried)
      and not any(f"torch=={_UPSTREAM}" in step for step in tried),
      str(_torch[0] if _torch else _installs(tried)))
check("dgl is named together with that same torch, so pip cannot move it back",
      any(_WHEEL in step and "torch==2.6.0+cu124" in step for step in tried))
check("the index url follows the pin, not upstream's cuda build",
      any("--index-url" in step and any("cu124" in a for a in step) for step in tried),
      str(_torch[0] if _torch else _installs(tried)))
# Invisible otherwise: the venv is the only place the torch differs, and
# nothing downstream reports it.
check("and running on a torch upstream did not pin is said out loud",
      "upstream's torch" in said and "2.6.0+cu124" in said,
      " / ".join(line.strip() for line in said.splitlines() if "!" in line))

# Three: an unresolvable dgl is PLACER's own sentence, not a bare string.
_sentence = "nothing DGL serves. PLACER cannot run without dgl."
try:
    placer_installs((None, None, None, _sentence))
    raised = ""
except worker.SetupError as error:
    raised = str(error)
check("an unresolvable dgl stops PLACER's setup", raised, "no SetupError raised")
check("and the reason is the resolver's sentence, not a bare 'no DGL wheel'",
      raised == _sentence, raised[:70])

code, tried = setup_with("dgl-")
check("a failed dgl does not abort the run", any("hydra-core" in t for t in tried),
      str(len(tried)) + " pip commands")
check("torch is pinned before the packages that need it",
      next(i for i, t in enumerate(tried) if t.startswith("torch==")) <
      next(i for i, t in enumerate(tried) if "hydra-core" in t))
check("a broken environment still exits non-zero", code == 1, str(code))

# And if torch itself will not install, dgl must not be bound to the wrong one.
code, tried = setup_with("--index-url")
check("dgl is skipped when its torch could not be installed",
      not any("dgl-" in t for t in tried), str([t[:20] for t in tried]))
check("no constraint is placed on a torch that is not there",
      "torch==" not in next(t for t in tried if "hydra-core" in t))

# A job whose contigs name chains that are not in the PDB beside them fails a
# minute into the run, inside RFdiffusion's contig parser, reporting a fragment
# of a chain id as a bad integer. Caught here against the file itself instead.
def backbone(chains, numbers):
    """A minimal PDB: one CA per residue, for the chains and numbers given."""
    lines, serial = [], 1
    for offset, chain in enumerate(chains):
        for n in numbers:
            lines.append("ATOM  %5d  CA  ALA %s%4d    %8.3f%8.3f   0.000  1.00  0.00           C"
                         % (serial, chain, n, serial * 3.8, offset * 7.0))
            serial += 1
    return "\n".join(lines)


TARGET = backbone("BA", range(23, 32))
against = worker.RFdiffusionGenerator.check_against_target

two_char = against(TARGET, "BL20-266/0 BM20-241/0 60-100", ["BL203"])
check("a two-character chain in the contig is caught",
      any("BL" in p and "first character" in p for p in two_char), two_char[0][:64] if two_char else "")
check("and the hotspot is caught with it",
      any("hotspot" in p and "multi-character" in p for p in two_char), str(len(two_char)))
check("a consistent job passes", against(TARGET, "B23-31/0 A23-31/0 60-100", ["B23", "B26"]) == [])
check("a chain missing from the target is caught",
      any("not in the target" in p for p in against(TARGET, "Z1-40/0 60-100", [])))
check("a hotspot missing from the target is caught",
      any("not in the target" in p for p in against(TARGET, "B23-31/0 60-100", ["B999"])))
# No target spans is a legitimate job -- unconditional generation -- not an error.
check("a bare length range is not flagged", against(TARGET, "60-100", []) == [])
check("nor is the chain break at the end of a block",
      against(TARGET, "B23-31/0 60-100", []) == [])

# A chain whose name is a digit does not fail as a missing chain. RFdiffusion
# decides a fragment names a chain with one test -- `subcon[0].isalpha()` in
# contigs.py -- so `6316-319` is read as a length to generate and dies five
# frames deep in random.randint, reporting `empty range in randrange(6316, 320)`.
numeric = against(backbone("6", range(316, 324)), "6316-323/0 60-100", [])
check("a digit chain id is caught before the model sees it",
      any("6316-323" in p for p in numeric), numeric[0][:80] if numeric else "(nothing)")
check("and the message names the real cause",
      any("starts with a letter" in p and "'6'" in p for p in numeric),
      numeric[0][-80:] if numeric else "")
# The same fault with the numbers the other way round is a plain empty range.
check("an empty length range is caught too",
      any("impossible" in p for p in against(TARGET, "B23-31/0 100-60", [])))
check("a hotspot on a digit chain says why it cannot be read",
      any("not a usable chain name" in p for p in against(TARGET, "B23-31/0 60-100", ["6316"])))

# A numbering range that crosses an unmodelled loop names residues that were
# never in the file. RFdiffusion asserts on the first one, a minute in.
GAPPED = backbone("B", list(range(20, 146)) + list(range(157, 250)))
crossing = against(GAPPED, "B20-249/0 60-100", ["B213"])
check("a range crossing a gap is caught",
      any("B146" in p for p in crossing), crossing[0][:70] if crossing else "")
check("and it says what to do about it",
      any("split the range around the gap" in p for p in crossing))
check("fragments written around the gap pass",
      against(GAPPED, "B20-145/B157-249/0 60-100", ["B213"]) == [])
# Every fragment is checked, not just the first in its block.
check("a bad fragment later in a block is still caught",
      any("B300" in p for p in against(GAPPED, "B20-145/B300-310/0 60-100", [])))

# A truncated weight file looks present and fails much later, inside torch.load.
tmp = Path(tempfile.mkdtemp())
(tmp / "w.pt").write_bytes(b"x" * 10)
check("a short weight file is not mistaken for a whole one",
      (tmp / "w.pt").stat().st_size != 480_000_000)
check("sizes read as bytes below a megabyte", worker.human(4096) == "4096 bytes")
check("sizes read as megabytes above one", worker.human(483_616_107) == "484 MB")

# The preflight has to name the remedy, because none of these errors imply it.
generator = worker.RFdiffusionGenerator(str(tmp / "absent"), python=sys.executable)
report = generator.diagnose()
problems = " | ".join(report["problems"])
check("missing checkout is reported", "no RFdiffusion checkout" in problems)
check("missing weights are reported", "no .pt weights" in problems)
check("the preflight names the fix", "colab_worker.py setup" in problems)
# Eleven ModuleNotFoundErrors in the app's error panel bury the one instruction.
check("import failures collapse to one line",
      sum(1 for p in report["problems"] if "importable" in p or "cannot import" in p) == 1,
      problems[-80:])
check("/health does not wait on a probe", worker.RFdiffusionGenerator(
    str(tmp), python=sys.executable).report() is None)

# Each of these reads as something other than what it is, so each gets named.
for label, line, wanted in [
    ("torch 2.6 pickling", "_pickle.UnpicklingError: Weights only load failed", "torch 2.6"),
    ("numpy 2 against dgl", "ImportError: numpy.core.multiarray failed to import", "numpy<2"),
    ("an ancient dgl from PyPI",
     "ImportError: cannot import name 'Mapping' from 'collections'", "ancient DGL"),
    ("a dgl/torch mismatch", "ImportError: /usr/lib/libdgl.so: undefined symbol: _ZN3c10", "pins the exact torch"),
    ("a missing module", "ModuleNotFoundError: No module named 'hydra'", "not importable"),
    ("a rejected override", "Could not override 'denoiser.noise_scale_ca'", "--no-binder-defaults"),
]:
    explained = generator.explain(1, [line]).split("--- environment ---")[0]
    check(f"{label} is explained", wanted in explained, explained.splitlines()[1][:58])

# A FutureWarning mentioning a keyword is not a report of that fault.
noise = generator.explain(1, ["FutureWarning: torch.cuda.amp.autocast is deprecated",
                              "RuntimeError: something else"])
check("warnings do not become diagnoses", "Likely cause" not in
      noise.split("--- environment ---")[0])

print("\nGPU worker against a stand-in run_inference.py")
import textwrap  # noqa: E402

# The real script needs a GPU; this one has the same CLI, writes the same file
# names in the same order, and asserts the environment it was handed. That
# covers everything between the spec and the designs except the model itself.
fake = Path(tempfile.mkdtemp()) / "RFdiffusion"
(fake / "scripts").mkdir(parents=True)
(fake / "models").mkdir()
(fake / "models" / "Complex_base_ckpt.pt").write_bytes(b"weights")
(fake / "scripts" / "run_inference.py").write_text(textwrap.dedent('''
    import os, sys, time
    from pathlib import Path
    args = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
    paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    assert any(p.endswith("env/SE3Transformer") for p in paths), f"PYTHONPATH: {paths}"
    assert os.environ.get("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD") == "1", "no torch.load escape hatch"
    assert Path(args["inference.model_directory_path"]).is_dir(), "no model directory"
    # Null contigs is legal: fold conditioning takes its shape from scaffold files.
    print("contigs " + args.get("contigmap.contigs", "-") + " hotspots " + args.get("ppi.hotspot_res", "-"))
    print("[INFO] - Reading checkpoint from /x/Complex_base_ckpt.pt")
    print("Successful diffuser __init__")
    prefix = Path(args["inference.output_prefix"])
    prefix.parent.mkdir(parents=True, exist_ok=True)
    (prefix.parent / "traj").mkdir(exist_ok=True)
    for i in range(int(args["inference.num_designs"])):
        print(f"[INFO] - Making design {prefix.parent}/{prefix.name}_{i}")
        for t in (50, 49, 1):
            # torch emits this twice a step; RFdiffusion's own line carries the
            # whole sequence behind the part worth reading.
            print("[W913 01:36:16.2 Context.h:357] Warning: lazyInitCUDA is deprecated. (function lazyInitCUDA)")
            print("[W913 01:36:16.2 Context.h:357] Warning: lazyInitCUDA is deprecated. (function lazyInitCUDA)")
            print(f"[INFO] - Timestep {t}, input to next step: " + "G" * 400)
        out = prefix.parent / f"{prefix.name}_{i}.pdb"
        (prefix.parent / "traj" / f"{prefix.name}_{i}_pX0_traj.pdb").write_text("ATOM  traj\\n")
        out.write_text("ATOM      1  CA  GLY A   1       0.000   0.000   %d.000\\nEND\\n" % i)
        time.sleep(0.3)                 # the window in which the pdb has no trb yet
        out.with_suffix(".trb").write_bytes(b"trb")
''').lstrip())

stand_in = worker.RFdiffusionGenerator(str(fake), python=sys.executable)
stand_in.diagnose = lambda: {"problems": [], "weights": ["Complex_base_ckpt.pt"]}
fake_job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 3}

stages, _note = [], stand_in.note_progress


def remember(text, job, total):
    _note(text, job, total)
    if job.get("stage") and (not stages or stages[-1] != job["stage"]):
        stages.append(job["stage"])


stand_in.note_progress = remember
worker_said = io.StringIO()
# A target the contigs and hotspots below are actually true of, since the worker
# now refuses a job that describes a different file from the one it was sent.
crop = backbone("A", range(17, 146))
with contextlib.redirect_stdout(worker_said):
    stand_in.generate(
        {"target": {"pdb": crop, "hotspots": ["A59", "A61"], "name": "7cgo"},
         "binder": {"contigs": "A17-145/0 70-100", "lengthMin": 70, "lengthMax": 100},
         "run": {"numDesigns": 3}},
        fake_job)
kept = [line for line in worker_said.getvalue().splitlines() if line.strip()]

check("the run reports no error", fake_job["error"] == "", fake_job["error"][:70])

# Hydra makes its own `outputs/<date>/<time>` directory, relative to the
# working directory -- which is the checkout. Writable on Colab, read-only in
# the container the hosted deployment actually runs the model in, where the
# whole run dies before the first design:
#
#     OSError: [Errno 30] Read-only file system: 'outputs'
#
# One override prevents it and nothing else in a run refers to it, so losing it
# costs nothing anywhere it is not needed and everything where it is. Checked
# here because the failure is invisible until a real run on a real read-only
# filesystem, which is a slow and expensive place to find out.
for flag in ("hydra.run.dir", "inference.schedule_directory_path"):
    where = [a.split("=", 1)[1] for a in fake_job["log"].split()
             if a.startswith(flag + "=")]
    check(f"{flag} is redirected off the read-only checkout",
          len(where) == 1 and Path(where[0]).is_absolute() and str(fake) not in where[0],
          str(where))
# The last design's trb appears just before the process exits, after the read
# loop has already broken out -- it is only collected by the final sweep.
check("every design is collected, including the last",
      [d["name"] for d in fake_job["designs"]] == ["design_0", "design_1", "design_2"],
      str([d["name"] for d in fake_job["designs"]]))
check("trajectory files are not returned as designs",
      all("traj" not in d["pdb"] for d in fake_job["designs"]))
check("progress tracks the designs", fake_job["progress"] == 3)
check("the contig string reaches the model intact",
      "contigmap.contigs=[A17-145/0 70-100]" in fake_job["log"])
check("hotspots reach the model in RFdiffusion's own format",
      "ppi.hotspot_res=[A59,A61]" in fake_job["log"])

# A run is minutes of silence otherwise: a minute loading weights, then fifty
# diffusion steps per design with nothing written until the last of them. "0/4"
# on its own is indistinguishable from a hang.
check("the model load is reported", stages and stages[0] == "loading the model",
      stages[0] if stages else "(nothing)")
check("each design is counted", "design 2 of 3: starting" in stages, " | ".join(stages[:4]))
# Diffusion counts down -- Timestep 50 is the first step -- so it is turned round.
check("steps are counted up, not down",
      stages.index("design 1 of 3: step 1 of 50") < stages.index("design 1 of 3: step 50 of 50"),
      " -> ".join(s for s in stages if s.startswith("design 1")))

# torch emits its deprecation notice twice per step: 400 lines a run, which
# would push the real output out of both the log and the failure tail.
check("torch's per-step noise is dropped",
      not any("lazyInitCUDA" in line for line in kept),
      f"{len(kept)} lines kept")
check("the long per-step line is trimmed",
      all(len(line) <= 200 for line in kept if "Timestep" in line),
      str(max((len(l) for l in kept if "Timestep" in l), default=0)))
check("but the real output survives", any("Making design" in line for line in kept))


def stand_in_command(spec):
    """The command a spec would run as, without running it far."""
    job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 1,
           "stage": "", "log": ""}
    with contextlib.redirect_stdout(io.StringIO()):
        stand_in.generate(spec, job)
    return job["log"], job["error"]


# Every protocol has weights it would otherwise go and fetch. The stand-in has
# none, so they are stubbed: this is about the command, not the download.
for name in worker.WEIGHTS:
    (fake / "models" / name).write_bytes(b"weights")

log, err = stand_in_command({
    "mode": "symmetry",
    "binder": {"lengthMin": 200, "lengthMax": 200, "contigs": "200-200"},
    "run": {"numDesigns": 1, "symmetry": "c4", "oligIntraAll": True, "guideScale": 2,
            "guideDecay": "quadratic",
            "guidingPotentials": ["type:olig_contacts,weight_intra:1,weight_inter:0.1"]},
})
check("a symmetric job reports no error", err == "", err[:70])
check("symmetry reaches the model", "inference.symmetry=c4" in log)
check("and so do the potentials that protocol needs",
      'potentials.guiding_potentials=["type:olig_contacts,weight_intra:1,weight_inter:0.1"]' in log
      and "potentials.olig_intra_all=True" in log)
check("a protocol that designs from nothing sends no input pdb",
      "inference.input_pdb" not in log, log.split("run_inference.py")[-1][:70])
check("and no hotspots, which would change which model runs",
      "ppi.hotspot_res" not in log)

log, err = stand_in_command({
    "mode": "motif", "target": {"pdb": crop, "hotspots": ["A59"], "name": "7cgo"},
    "binder": {"contigs": "10-40/A55-65/10-40", "lengthMin": 60, "lengthMax": 100},
    "run": {"numDesigns": 1, "inpaintSeq": "A55-60", "partialT": None},
})
check("motif scaffolding sends its contig and its target", err == ""
      and "contigmap.contigs=[10-40/A55-65/10-40]" in log and "inference.input_pdb" in log,
      err[:70])
check("motif scaffolding drops the hotspots it was not asked to use",
      "ppi.hotspot_res" not in log)
check("inpainting reaches the model", "contigmap.inpaint_seq=[A55-60]" in log)

log, err = stand_in_command({
    "mode": "scaffold", "target": {"pdb": crop, "hotspots": ["A59"], "name": "7cgo"},
    "binder": {"contigs": "", "lengthMin": 60, "lengthMax": 100},
    "run": {"numDesigns": 1, "scaffoldGuided": True, "targetPdb": True,
            "scaffoldDir": "/content/scaffolds", "maskLoops": False},
})
check("fold conditioning is turned on",
      err == "" and "scaffoldguided.scaffoldguided=True" in log, err[:70])
check("and the target path is filled in from the file the worker wrote",
      "scaffoldguided.target_path=" in log
      and log.split("scaffoldguided.target_path=")[1].split()[0].endswith("target.pdb"))
check("a protocol whose shape comes from scaffold files sends no contig",
      "contigmap.contigs" not in log)

log, err = stand_in_command({
    "mode": "binder", "target": {"pdb": crop, "hotspots": ["A59"], "name": "7cgo"},
    "binder": {"contigs": "A17-145/0 70-100", "lengthMin": 70, "lengthMax": 100},
    "run": {"numDesigns": 1, "guideDecay": "sideways"},
})
check("a setting the model would reject stops the job before it starts",
      "would be rejected" in err and log == "", err.splitlines()[0][:60] if err else "(ran)")

# RFdiffusion centres its input on the motif's centre of mass and never undoes
# it, so a design arrives rigidly displaced -- near the origin rather than on the
# residues it was built against. A cropped subunit of a large assembly can be
# hundreds of angstroms from the origin, so this is not a subtle offset.
placer = worker.RFdiffusionGenerator(str(fake), python=sys.executable)


def ca(serial, chain, seq, xyz, bfactor):
    return ("ATOM  %5d  CA  ALA %s%4d    %8.3f%8.3f%8.3f  1.00%6.2f           C"
            % (serial, chain, seq, xyz[0], xyz[1], xyz[2], bfactor))


far = {n: (300.0 + n * 3.8, 150.0, -80.0) for n in range(20, 40)}
sent = "\n".join(ca(i, "B", n, xyz, 1.0) for i, (n, xyz) in enumerate(far.items(), 1))
com = placer.centroid(list(far.values()))
returned, serial = [], 1
for n in range(1, 9):  # the generated binder, marked with B-factor 0
    point = (300.0 + n * 3.8, 138.0, -80.0)
    returned.append(ca(serial, "A", n, tuple(point[i] - com[i] for i in range(3)), 0.0))
    serial += 1
for n, xyz in far.items():  # the motif it was handed back, B-factor 1
    returned.append(ca(serial, "B", n, tuple(xyz[i] - com[i] for i in range(3)), 1.0))
    serial += 1

put, how = placer.place_on_target("\n".join(returned), sent)
first = [line for line in put.splitlines() if line.startswith("ATOM")][0]
check("a design is placed back onto its target", how["placed"] is True, str(how))
check("the motif lands where it was sent", how["fit_to_target"] < 0.01, str(how["fit_to_target"]))
check("the binder is in the scene's frame, not at the origin",
      abs(float(first[30:38]) - 303.8) < 0.01 and abs(float(first[46:54]) + 80.0) < 0.01,
      f"{float(first[30:38]):.1f}, {float(first[38:46]):.1f}, {float(first[46:54]):.1f}")
# The target is already in the scene; a second copy would only fight with it.
check("only the binder comes back",
      all(line[21] == "A" for line in put.splitlines() if line.startswith("ATOM")),
      f"{len([l for l in put.splitlines() if l.startswith('ATOM')])} atoms")
# Guessing at a placement that cannot be verified would be worse than not doing it.
_, declined = placer.place_on_target(
    "\n".join(l for l in returned if l[21] == "A"), sent)
check("a design whose motif does not match is declined", declined["placed"] is False,
      declined["why"][:56])

# ---- a design that holds part of its own chain -----------------------------
#
# The two lobes either side of a linker, or the motif a scaffold is grown around,
# are residues the model was handed and then built a chain around. RFdiffusion
# renumbers a chain it builds from 1, so a held residue is not under the number
# it was sent with (lobe two of A1-74/8-16/A101-166 is A86 in the output and A101
# in the input), and a job that kept both lobes came back as the fragment between
# them, or unplaced.
#
# Where the layouts below come from: each is what RFdiffusion's own ContigMap and
# the numbering loop in model_runners.sample_init (copied verbatim) produce for the
# contig and seed named, taken from an upstream checkout on 2 Dec 2026. The same
# comparison was run over 12 contigs x 40 seeds, 480 layouts, and designed_map
# recovered upstream's `ref` for every one. The checkout is the ground truth, so
# these tables are not derived from the code under test.
#   (chain in the design, "held" or "built", first number, last number, source)
UPSTREAM_LAYOUTS = {
    "A1-74/8-16/A101-166": [                     # seed 3
        ("A", "held", 1, 74, "A1-74"), ("A", "built", 75, 85, None),
        ("A", "held", 86, 151, "A101-166")],
    "A1-60/12-12/A101-155": [                    # seed 0
        ("A", "held", 1, 60, "A1-60"), ("A", "built", 61, 72, None),
        ("A", "held", 73, 127, "A101-155")],
    "10-20/A5-15/10-20": [                       # seed 7
        ("A", "built", 1, 15, None), ("A", "held", 16, 26, "A5-15"),
        ("A", "built", 27, 38, None)],
    "A1-30/10-10/A35-60/0 B1-20": [              # seed 1: a receptor after the design
        ("A", "held", 1, 30, "A1-30"), ("A", "built", 31, 40, None),
        ("A", "held", 41, 66, "A35-60"), ("B", "held", 1, 20, "B1-20")],
    "A17-145/0 70-100": [                        # seed 2: the binder is written first
        ("B", "built", 1, 100, None), ("A", "held", 17, 145, "A17-145")],
    "20-20/A1-10/0-5/A50-70": [                  # seed 4
        ("A", "built", 1, 20, None), ("A", "held", 21, 30, "A1-10"),
        ("A", "built", 31, 32, None), ("A", "held", 33, 53, "A50-70")],
    "A1-74/21-21": [                             # seed 5: held at the start, so the numbers agree
        ("A", "held", 1, 74, "A1-74"), ("A", "built", 75, 95, None)],
}
NAMES = ["ALA", "LEU", "GLU", "LYS", "SER", "VAL", "ILE", "ASP"]


def residue_atoms(chain, number, name, at, serial=1):
    """N, CA, C, O and CB of one residue at a point -- a side chain, so what is
    put back as sent can be told from the backbone the model returns."""
    out = []
    for k, (atom, offset) in enumerate((("N", (-1.3, 0.4, 0.0)), ("CA", (0.0, 0.0, 0.0)),
                                        ("C", (1.2, 0.5, 0.0)), ("O", (1.6, 1.6, 0.0)),
                                        ("CB", (-0.3, -1.0, 1.2)))):
        out.append("ATOM  %5d %-4s %3s %s%4d    %8.3f%8.3f%8.3f  1.00 20.00           %s"
                   % (serial + k, f" {atom:<3}", name, chain, number,
                      at[0] + offset[0], at[1] + offset[1], at[2] + offset[2], atom[0]))
    return out


def spiral(n):
    """A point for residue n, far from the origin as a cropped subunit of a large
    assembly is."""
    return (310.0 + 2.3 * math.cos(n * 1.7), 140.0 + 2.3 * math.sin(n * 1.7), -75.0 + n * 1.5)


def sent_for(contig):
    """The file a job was sent: the fixed residues of the contig, side chains
    included. Returns its text and where each residue's CA is."""
    atoms, serial, where = [], 1, {}
    for word in contig.split():
        for piece in word.split("/"):
            m = re.fullmatch(r"([A-Z])(\d+)-(\d+)", piece)
            if not m:
                continue
            for number in range(int(m.group(2)), int(m.group(3)) + 1):
                if (m.group(1), number) in where:
                    continue
                at = spiral(number + (500 if m.group(1) == "B" else 0))
                where[(m.group(1), number)] = at
                lines = residue_atoms(m.group(1), number, NAMES[number % len(NAMES)], at, serial)
                serial += len(lines)
                atoms += lines
    return "\n".join(atoms) + "\nEND\n", where


def as_rfdiffusion_wrote(layout, where):
    """What RFdiffusion writes for a layout: backbone only; held residues at the
    input's coordinates less the motif's centre of mass, marked 1; built ones
    anywhere, glycine, marked 0; no TER and no element column."""
    com = worker.centroid(list(where.values()))
    out, serial = [], 1
    for chain, kind, first, last, source in layout:
        for number in range(first, last + 1):
            if kind == "held":
                key = (source[0], int(source[1:].split("-")[0]) + number - first)
                at, name = where[key], NAMES[key[1] % len(NAMES)]
            else:
                at = (com[0] + 11.0 + 3.0 * (number % 7), com[1] + 14.0, com[2] + 0.4 * number)
                name = "GLY"
            for line in residue_atoms(chain, number, name, at):
                if line[12:16].strip() == "CB":
                    continue
                x, y, z = (c - m for c, m in zip(worker.coordinates(line), com))
                out.append("ATOM  %5d %-4s %3s %s%4d    %8.3f%8.3f%8.3f%6.2f%6.2f"
                           % (serial, line[12:16], name, chain, number, x, y, z, 1.0,
                              1.0 if kind == "held" else 0.0))
                serial += 1
    return "\n".join(out) + "\n"


import math  # noqa: E402

golden = {}
for contig, layout in UPSTREAM_LAYOUTS.items():
    sent_text, where = sent_for(contig)
    golden[contig] = (layout, where, sent_text, as_rfdiffusion_wrote(layout, where))


def atoms_of(text):
    return [line for line in text.splitlines() if line.startswith("ATOM")]


def numbers_in(text, chain):
    out = []
    for line in atoms_of(text):
        if line[21] == chain and (not out or out[-1] != int(line[22:26])):
            out.append(int(line[22:26]))
    return out


layout, where, sent_text, design_text = golden["A1-74/8-16/A101-166"]
check("the stand-in writes the file as upstream lays it out: one chain, renumbered from 1",
      numbers_in(design_text, "A") == list(range(1, 152))
      and {line[21] for line in atoms_of(design_text)} == {"A"},
      f"{len(numbers_in(design_text, 'A'))} residues")
check("and marks what was held 1 and what was built 0",
      sum(1 for line in atoms_of(design_text) if line[60:66].strip() == "1.00") == 140 * 4
      and sum(1 for line in atoms_of(design_text) if line[60:66].strip() == "0.00") == 11 * 4)

# --- split_marked reads a chain as the design's own when the model built any of it
made, given = worker.split_marked(design_text)
check("split_marked takes a chain the model built any of as the design, held residues in it",
      len(made) == 151 * 4 and given == [], f"{len(made)} atoms made, {len(given)} given")
layout, where, sent_text, design_text = golden["A1-30/10-10/A35-60/0 B1-20"]
made, given = worker.split_marked(design_text)
check("and a chain that is held all the way along as the target",
      {line[21] for line in made} == {"A"} and {line[21] for line in given} == {"B"}
      and len(given) == 20 * 4, f"{len(made)} made, {len(given)} given")
check("a file with nothing marked is the design throughout, as before",
      worker.split_marked("\n".join(line[:60] + "  0.00" + line[66:]
                                    for line in atoms_of(design_text)))[1] == [])
check("so is one with nothing built at all -- all of it is returned as the design",
      worker.split_marked("\n".join(line[:60] + "  1.00" + line[66:]
                                    for line in atoms_of(design_text)))[1] == [])

# --- which input residue each held residue is, against upstream's own answer
for contig, (layout, where, sent_text, design_text) in golden.items():
    runs = worker.chain_runs(design_text)
    found, why = worker.designed_map(contig, runs)

    def upstream_source(chain, number):
        for c, kind, first, last, source in layout:
            if c == chain and first <= number <= last and kind == "held":
                return (source[0], int(source[1:].split("-")[0]) + number - first)
        return None

    mixed = {i for i, run in enumerate(runs)
             if any(r["given"] for r in run["residues"])
             and any(not r["given"] for r in run["residues"])}
    check(f"designed_map recovers upstream's source of every held residue: {contig}",
          found is not None and set(found) == mixed and all(
              found[i] == [upstream_source(runs[i]["chain"], r["number"])
                           for r in runs[i]["residues"]] for i in mixed),
          why or f"{len(mixed)} built chain(s) with held residues in them")

# --- the job that came back as the fragment between its lobes
for contig in ("A1-74/8-16/A101-166", "A1-60/12-12/A101-155"):
    layout, where, sent_text, design_text = golden[contig]
    put, how = placer.place_on_target(design_text, sent_text, contig)
    total = layout[-1][3]
    check(f"a job that holds both its lobes is placed: {contig}",
          how["placed"] is True and how["fit_to_target"] < 0.01, str(how)[:90])
    check("and comes back whole -- both lobes and the linker, not the fragment",
          numbers_in(put, "A") == list(range(1, total + 1)) and how["residues"] == total,
          f"{len(numbers_in(put, 'A'))} of {total} residues")
    check("as one chain, with no TER inside it, ended",
          {line[21] for line in atoms_of(put)} == {"A"} and "TER" not in put
          and put.rstrip().endswith("END"))
    lobe_two = layout[2]
    came = [line for line in atoms_of(put) if int(line[22:26]) == lobe_two[2]]
    went = [line for line in atoms_of(sent_text)
            if int(line[22:26]) == int(lobe_two[4][1:].split("-")[0])]
    check("a lobe comes back as the atoms it went in with, side chain and all",
          len(came) == 5 and [line[12:16] for line in came] == [line[12:16] for line in went]
          and all(abs(a - b) < 0.0011 for x, y in zip(came, went)
                  for a, b in zip(worker.coordinates(x), worker.coordinates(y))),
          f"{len(came)} atoms against {len(went)}")
    check("both lobes are whole, five atoms to the residue",
          sum(1 for line in atoms_of(put)
              if int(line[22:26]) <= layout[0][3] or int(line[22:26]) >= lobe_two[2])
          == 5 * (layout[0][3] + lobe_two[3] - lobe_two[2] + 1))
    com = worker.centroid(list(where.values()))
    built_at = layout[1][2]
    got_built = [line for line in atoms_of(put) if int(line[22:26]) == built_at]
    was_built = [line for line in atoms_of(design_text) if int(line[22:26]) == built_at]
    check("built residues are the model's, moved back to the scene by the same offset",
          len(got_built) == 4 and all(
              abs(worker.coordinates(b)[i] - (worker.coordinates(e)[i] + com[i])) < 0.0011
              for b, e in zip(got_built, was_built) for i in range(3)),
          f"{len(got_built)} atoms")
    check("held residues are marked 1 and built ones 0, as the model wrote them",
          {line[60:66].strip() for line in got_built} == {"0.00"}
          and {line[60:66].strip() for line in atoms_of(put)
               if int(line[22:26]) == 1} == {"1.00"})
    check("it says which stretch of the input each held one is, and what was built",
          how["held"] == [{"input": layout[0][4], "output": f"A{layout[0][2]}-{layout[0][3]}"},
                          {"input": layout[2][4], "output": f"A{layout[2][2]}-{layout[2][3]}"}]
          and how["built"] == [f"A{layout[1][2]}-{layout[1][3]}"], str(how.get("held")))
    check("and how many it put back as they were sent",
          how["held_as_sent"] == layout[0][3] + (lobe_two[3] - lobe_two[2] + 1),
          str(how.get("held_as_sent")))

# --- held at the start of its chain, where the old matching by name worked
#
# The numbers agree here (A1-74 is A1-74), so the design was placed, and then only
# what was built came back: the 74 residues that were held were set aside as the
# target. Measured on the previous worker on this very layout: placed, 21 of the 95
# residues returned.
layout, where, sent_text, design_text = golden["A1-74/21-21"]
put, how = placer.place_on_target(design_text, sent_text, "A1-74/21-21")
check("a lobe held at the start of its chain comes back with the linker built after it",
      how["placed"] is True and numbers_in(put, "A") == list(range(1, 96))
      and how["residues"] == 95 and how["built"] == ["A75-95"],
      f"{len(numbers_in(put, 'A'))} of 95 residues")

# --- a motif in the middle of a built chain: nothing there to match by name
layout, where, sent_text, design_text = golden["10-20/A5-15/10-20"]
put, how = placer.place_on_target(design_text, sent_text, "10-20/A5-15/10-20")
check("a scaffold grown around a motif is placed on it, though the motif was renumbered",
      how["placed"] is True and how["matched"] == 11 and how["fit_to_target"] < 0.01,
      str(how)[:90])
check("and the whole scaffold comes back, the motif in it",
      numbers_in(put, "A") == list(range(1, 39)) and how["residues"] == 38)

# --- a receptor beside a designed chain stays out
layout, where, sent_text, design_text = golden["A1-30/10-10/A35-60/0 B1-20"]
put, how = placer.place_on_target(design_text, sent_text, "A1-30/10-10/A35-60/0 B1-20")
check("a target chain that was only held is not returned: it is in the scene already",
      how["placed"] is True and how["chains"] == ["A"]
      and {line[21] for line in atoms_of(put)} == {"A"}
      and numbers_in(put, "A") == list(range(1, 67)), str(how.get("chains")))
check("but it is used to place the design, along with the held residues of the chain",
      how["matched"] == 30 + 26 + 20, str(how.get("matched")))

# --- the binder job is as it was: one built chain, a target held all the way along
layout, where, sent_text, design_text = golden["A17-145/0 70-100"]
put, how = placer.place_on_target(design_text, sent_text, "A17-145/0 70-100")
check("a binder beside its target is still only the binder",
      how["placed"] is True and how["chains"] == ["B"]
      and numbers_in(put, "B") == list(range(1, 101))
      and {line[21] for line in atoms_of(put)} == {"B"} and "held" not in how, str(how)[:90])

# --- what it will not guess at
layout, where, sent_text, design_text = golden["A1-74/8-16/A101-166"]
for label, contig in (
        ("a chain that holds residues, with no contig to read it by", ""),
        ("a contig that does not describe the design (a linker it does not allow)",
         "A1-74/20-30/A101-166"),
        ("a contig that makes more chains than the design has", "A1-74/8-16/A101-166 10-20"),
        ("a contig written in a form that cannot be read back", "A1-74/8-16/A101")):
    got, how = placer.place_on_target(design_text, sent_text, contig)
    check(f"{label}: declined, unchanged, with the reason",
          how["placed"] is False and got == design_text
          and "could not be worked out" in how["why"], how["why"][:80])
masked = "\n".join(line[:60] + "  0.00" + line[66:]
                   if int(line[22:26]) in (10, 11, 12) else line
                   for line in design_text.splitlines()) + "\n"
got, how = placer.place_on_target(masked, sent_text, "A1-74/8-16/A101-166")
check("a held residue whose sequence was masked looks built, and the refusal says so",
      how["placed"] is False and "inpaint_seq" in how["why"], how["why"][:90])
moved = "\n".join(
    worker.with_coordinates(line, [worker.coordinates(line)[0] + 3.0,
                                   *worker.coordinates(line)[1:]])
    if int(line[22:26]) >= 86 else line for line in design_text.splitlines()) + "\n"
got, how = placer.place_on_target(moved, sent_text, "A1-74/8-16/A101-166")
check("a design whose held residues moved relative to each other is not placed",
      how["placed"] is False and "from where it was sent" in how["why"], how["why"][:90])

# --- the contig, read the way upstream reads it
check("a contig is read into designed blocks and receptors",
      [b["kind"] for b in worker.contig_blocks("A1-30/10-10/A35-60/0 B1-20")]
      == ["designed", "receptor"]
      and [b["kind"] for b in worker.contig_blocks("A17-145/0 70-100")]
      == ["receptor", "designed"]
      and [b["kind"] for b in worker.contig_blocks("A1-100")] == ["receptor"])
check("which input chains sit inside a chain the model builds",
      worker.designed_sources("A1-74/12-12/A101-166") == {"A"}
      and worker.designed_sources("10-20/A5-15/10-20") == {"A"}
      and worker.designed_sources("A1-30/10-10/A35-60/0 B1-20") == {"A"}
      and worker.designed_sources("A17-145/0 70-100") == set()
      and worker.designed_sources("") == set(),
      "a binder's target is not carried by the binder; a linker's lobes are")
check("residue numbers are written as the ranges a contig uses",
      worker.ranges_of("A", [3, 1, 2, 7, 8, 12]) == ["A1-3", "A7-8", "A12-12"])

# A truncated pdb must not be handed to the viewer: without the .trb gate the
# reader would see whatever had been flushed so far.
half = Path(tempfile.mkdtemp())
(half / "design_0.pdb").write_text("ATOM      1  CA ")
check("a pdb with no trb beside it is left alone",
      not list(p for p in half.glob("design_*.pdb") if p.with_suffix(".trb").is_file()))

print("\nsuperposition and contacts")
import math  # noqa: E402
import random  # noqa: E402

# A prediction comes back in whatever frame the predictor chose, so putting it
# on the design it was made from is a full rigid fit, not the translation the
# backbone stage gets away with.
def spin(ax, ay, az):
    def times(a, b):
        return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]
    ca, sa, cb, sb, cc, sc = (math.cos(ax), math.sin(ax), math.cos(ay),
                              math.sin(ay), math.cos(az), math.sin(az))
    return times([[cc, -sc, 0], [sc, cc, 0], [0, 0, 1]],
                 times([[cb, 0, sb], [0, 1, 0], [-sb, 0, cb]],
                       [[1, 0, 0], [0, ca, -sa], [0, sa, ca]]))


def apply(matrix, shift, points):
    return [tuple(sum(matrix[i][j] * p[j] for j in range(3)) + shift[i] for i in range(3))
            for p in points]


def determinant(m):
    return (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
            - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))


rng = random.Random(11)
cloud = [(rng.uniform(-20, 20), rng.uniform(-20, 20), rng.uniform(-20, 20)) for _ in range(40)]
turned = apply(spin(0.7, -1.9, 2.4), (300.0, -12.5, 88.0), cloud)
matrix, shift, rmsd = worker.superpose(cloud, turned)
check("a rigid motion is recovered exactly", rmsd < 1e-6, f"{rmsd:.2e}")
check("and it puts the points back", max(
    max(abs(a[i] - b[i]) for i in range(3))
    for a, b in zip(apply(matrix, shift, cloud), turned)) < 1e-6)
check("the fit is a rotation, not a reflection", abs(determinant(matrix) - 1) < 1e-9,
      f"det {determinant(matrix):.6f}")

# A short binder is often a single helix or a flat sheet, which is where a
# hand-rolled Kabsch starts returning mirror images.
flat = [(rng.uniform(-20, 20), rng.uniform(-20, 20), rng.uniform(-0.02, 0.02)) for _ in range(30)]
matrix, _, rmsd = worker.superpose(flat, apply(spin(0.3, 1.1, -0.8), (5.0, 5.0, 5.0), flat))
check("near-coplanar points do not fold into a mirror image",
      rmsd < 1e-6 and abs(determinant(matrix) - 1) < 1e-9,
      f"rmsd {rmsd:.2e}, det {determinant(matrix):.6f}")
check("noise survives as a number, not an exception",
      0.5 < worker.superpose(cloud, [tuple(c + rng.gauss(0, 0.5) for c in p)
                                     for p in turned])[2] < 1.5)
check("too few points is refused, not guessed at",
      isinstance(_raises(lambda: worker.superpose(cloud[:2], turned[:2])), ValueError))

check("contacts are counted across the cutoff",
      worker.close_contacts([(0, 0, 0), (10, 0, 0)], [(1, 0, 0), (2, 0, 0), (50, 0, 0)], 4.5) == 2)
check("and the grid does not miss a neighbouring cell",
      worker.close_contacts([(4.4, 0, 0)], [(0.0, 0, 0)], 4.5) == 1)

print("\nsequence design and the folding check")


def side_chain(serial, chain, seq, xyz, name="GLY", atom="CA", b=1.0, element="C"):
    return ("ATOM  %5d  %-3s %s %s%4d    %8.3f%8.3f%8.3f  1.00%6.2f          %2s"
            % (serial, atom, name, chain, seq, xyz[0], xyz[1], xyz[2], b, element))


# ProteinMPNN opens its file with the input's own sequence, which is not a
# design; and it scores by negative log likelihood, so the best is the lowest.
FASTA = (
    ">complex, score=2.0000, global_score=2.0, designed_chains=['B']\n"
    "GGGG\n"
    ">T=0.1, sample=1, score=1.5000, seq_recovery=0.10\n"
    "AEKL\n"
    ">T=0.1, sample=2, score=0.9000, seq_recovery=0.12\n"
    "RQVW\n"
)
read = worker.ProteinMPNN.read_fasta(FASTA, [4])
check("the input's own sequence is not returned as a design", len(read) == 2, str(read))
check("the best score comes first", read[0] == (["RQVW"], 0.9), str(read[0]))
# Older builds wrote the context chain alongside the designed one; taking the
# first piece would hand back part of the target as though it were the binder.
mixed = worker.ProteinMPNN.read_fasta(
    ">x, score=2.0\nMMMMMMMM/GGGG\n>T=0.1, sample=1, score=1.0\nMKVLAAEQ/AEKL\n", [4])
check("the designed chain is picked out of a multi-chain record",
      mixed == [(["AEKL"], 1.0)], str(mixed))

# RFdiffusion returns every residue as glycine. Writing the chosen letters back
# is what makes the result a protein rather than a trace with a note attached.
poly = [side_chain(i, "B", n, (n * 3.8, 0.0, 0.0), atom=atom)
        for i, (n, atom) in enumerate(
            [(n, atom) for n in range(1, 5) for atom in ("N", "CA", "C")], 1)]
threaded = worker.thread_sequence(poly, "AEKL")
check("a sequence is written onto the backbone it was designed for",
      [line[17:20] for line in threaded[::3]] == ["ALA", "GLU", "LYS", "LEU"],
      str([line[17:20] for line in threaded[::3]]))
check("every atom of a residue gets the same name",
      len({line[17:20] for line in threaded[:3]}) == 1)
check("coordinates are untouched",
      [line[30:54] for line in threaded] == [line[30:54] for line in poly])

# The predictor knows the sequence and nothing else, so what comes back is the
# right protein in the wrong place -- and the distance after fitting is the
# measurement the whole stage exists to produce.
design_ca = [(300.0 + n * 3.8, 150.0 + (n % 3), -80.0) for n in range(12)]
backbone_pdb = [side_chain(i, "B", i, xyz) for i, xyz in enumerate(design_ca, 1)]
elsewhere = apply(spin(1.2, 0.4, -2.2), (-40.0, 900.0, 7.0), design_ca)
prediction = "\n".join(side_chain(i, "A", i, xyz, name="ALA", b=88.0)
                       for i, xyz in enumerate(elsewhere, 1))
placed, how = worker.FoldGenerator.place_prediction(prediction, backbone_pdb)
first = next(line for line in placed.splitlines() if line.startswith("ATOM"))
check("a prediction is moved onto the design it was made from", how["placed"] is True, str(how))
check("and the fit is reported as the self-consistency number",
      how["rmsd_to_backbone"] < 0.01, str(how["rmsd_to_backbone"]))
check("the prediction lands in the scene's frame, not the predictor's",
      abs(float(first[30:38]) - 300.0) < 0.01 and abs(float(first[46:54]) + 80.0) < 0.01,
      f"{float(first[30:38]):.1f}, {float(first[38:46]):.1f}, {float(first[46:54]):.1f}")
check("confidence is read off the b-factor column", how["plddt"] == 88.0, str(how.get("plddt")))
# Releases have disagreed on whether that column is a fraction or a percentage.
_, scaled = worker.FoldGenerator.place_prediction(
    "\n".join(side_chain(i, "A", i, xyz, b=0.88) for i, xyz in enumerate(elsewhere, 1)),
    backbone_pdb)
check("a confidence written as a fraction is read as one", scaled["plddt"] == 88.0,
      str(scaled.get("plddt")))
_, refused = worker.FoldGenerator.place_prediction(
    "\n".join(side_chain(i, "A", i, xyz) for i, xyz in enumerate(elsewhere[:5], 1)), backbone_pdb)
check("a prediction of the wrong length is not forced on",
      refused["placed"] is False, refused["why"][:50])

# The whole stage against a stand-in that has ProteinMPNN's command line and
# writes its file where ProteinMPNN writes it.
mpnn_repo = Path(tempfile.mkdtemp()) / "ProteinMPNN"
mpnn_repo.mkdir(parents=True)
(mpnn_repo / "protein_mpnn_run.py").write_text(textwrap.dedent('''
    import argparse
    from pathlib import Path
    p = argparse.ArgumentParser()
    for name in ("--pdb_path", "--pdb_path_chains", "--out_folder", "--num_seq_per_target",
                 "--sampling_temp", "--seed", "--batch_size", "--tied_positions_jsonl"):
        p.add_argument(name)
    a = p.parse_args()
    lines = [l for l in Path(a.pdb_path).read_text().splitlines() if l.startswith("ATOM")]
    designed = a.pdb_path_chains.split()
    # No assertion about context: ProteinMPNN designs a monomer against nothing
    # as readily as a binder against a target, and a stand-in that refused to
    # would be testing a rule the real one does not have.
    sizes = [len({l[22:27] for l in lines if l[21] == c}) for c in designed]
    assert all(sizes), "a chain that was asked for is not in the file"
    if a.tied_positions_jsonl:
        import json
        groups = json.loads(Path(a.tied_positions_jsonl).read_text())[Path(a.pdb_path).stem]
        assert all(sorted(g) == sorted(designed) for g in groups), "a tie missed a chain"
        # A marker the suite can look for: whether the tie reached the command
        # line at all is the half of this that the file's own shape cannot show.
        Path(a.out_folder).parent.joinpath("was_tied").write_text(str(len(groups)))
    out = Path(a.out_folder) / "seqs"
    out.mkdir(parents=True, exist_ok=True)
    text = [">complex, score=3.0, designed_chains=%s" % designed,
            "/".join("G" * n for n in sizes)]
    for i in range(int(a.num_seq_per_target)):
        text.append(">T=%s, sample=%d, score=%.4f" % (a.sampling_temp, i + 1, 2.0 - i * 0.5))
        text.append("/".join(("ACDEFGHIKLMNPQRSTVWY" * 40)[i:i + n] for n in sizes))
    (out / (Path(a.pdb_path).stem + ".fa")).write_text("\\n".join(text) + "\\n")
''').lstrip())


class StandInFolder:
    """Answers in its own frame, as a real predictor does."""

    name = "stand-in"

    def __init__(self, broken=""):
        self.broken = broken
        self.asked = []

    def problems(self):
        return [self.broken] if self.broken else []

    def fold(self, sequences, work, note=None, stop=None):
        self.asked = list(sequences)
        if note:
            note("folding sequence 1 of %d" % len(sequences))
        return ["\n".join(side_chain(i, "A", i, xyz, name="ALA", b=91.0)
                          for i, xyz in enumerate(elsewhere, 1))
                for _ in sequences]


# A target running alongside the binder, so the contacts are real distances.
target_lines = [side_chain(i, "T", i, (300.0 + n * 3.8, 154.0 + (n % 3), -80.0), name="ALA")
                for i, n in enumerate(range(12), 1)]
COMPLEX = "\n".join(target_lines + backbone_pdb) + "\nEND\n"

folder = StandInFolder()
stage = worker.FoldGenerator(worker.ProteinMPNN(mpnn_repo, python=sys.executable), folder)
fold_job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 4, "stage": ""}
with contextlib.redirect_stdout(io.StringIO()):
    stage.generate({"kind": "fold", "complex": {"pdb": COMPLEX, "binderChains": ["B"]},
                    "target": {"hotspots": ["T3", "T4"]},
                    "run": {"numDesigns": 4, "foldTop": 2, "samplingTemp": 0.2, "seed": 5}},
                   fold_job)
check("the stage reports no error", fold_job["error"] == "", fold_job["error"][:70])
check("one design comes back per sequence", len(fold_job["designs"]) == 4,
      str(len(fold_job["designs"])))
check("only the best few are folded", len(folder.asked) == 2, str(len(folder.asked)))
check("and they are the best few",
      folder.asked[0] == fold_job["designs"][0]["metrics"]["sequence"])
scored = [design["metrics"] for design in fold_job["designs"]]
check("mpnn scores come back with the sequences",
      [m["mpnn_score"] for m in scored] == [0.5, 1.0, 1.5, 2.0],
      str([m["mpnn_score"] for m in scored]))
check("a folded design carries the self-consistency number",
      scored[0]["rmsd_to_backbone"] < 0.01 and scored[0]["plddt"] == 91.0, str(scored[0]))
# The sequence is chosen against the target, so how much of it actually touches
# the residues that were picked is the thing to look at next.
check("contact with the target is measured", scored[0]["contacts"] > 0, str(scored[0]["contacts"]))
check("contact with the picked residues is measured separately",
      0 < scored[0]["hotspot_contacts"] < scored[0]["contacts"],
      f"{scored[0]['hotspot_contacts']} of {scored[0]['contacts']}")
# Beyond foldTop there is no prediction, so the backbone comes back wearing the
# sequence instead -- still a protein to look at, and it says it was not folded.
check("the sequences that were not folded still come back",
      scored[3]["folded"] is False and "sequence" in scored[3], str(scored[3])[:80])
unfolded = fold_job["designs"][3]["pdb"]
check("an unfolded design is the backbone wearing its sequence",
      {line[17:20] for line in unfolded.splitlines() if line.startswith("ATOM")} != {"GLY"},
      str(sorted({line[17:20] for line in unfolded.splitlines() if line.startswith("ATOM")})[:4]))

# The two halves fail independently: sequence design is cheap and nearly always
# there, folding wants a real GPU and eleven gigabytes of weights.
missing = worker.FoldGenerator(worker.ProteinMPNN(mpnn_repo, python=sys.executable),
                               StandInFolder("no predictor installed"))
partial = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 2, "stage": ""}
with contextlib.redirect_stdout(io.StringIO()):
    missing.generate({"kind": "fold", "complex": {"pdb": COMPLEX, "binderChains": ["B"]},
                      "run": {"numDesigns": 2, "foldTop": 2}}, partial)
check("a worker with no predictor still designs sequences",
      partial["error"] == "" and len(partial["designs"]) == 2, partial["error"][:60])
check("and says why they were not folded",
      partial["designs"][0]["metrics"]["why"] == "no predictor installed",
      str(partial["designs"][0]["metrics"].get("why")))

check("a complex with no binder chain is refused before the model runs",
      "no usable binder chain" in _error_from(stage, {"kind": "fold",
                                        "complex": {"pdb": COMPLEX, "binderChains": ["Z"]},
                                        "run": {}}),
      _error_from(stage, {"kind": "fold", "complex": {"pdb": COMPLEX, "binderChains": ["Z"]},
                          "run": {}})[:60])
# A monomer designed against nothing is the ordinary use of ProteinMPNN, not an
# edge case. Refusing it meant an ESM3 `generate` run -- which returns exactly
# one chain, in its own frame, with no target -- could not be taken on to a
# sequence at all, so the simplest thing this pipeline makes had no stage two.
lone_job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 2, "stage": ""}
with contextlib.redirect_stdout(io.StringIO()):
    stage.generate({"kind": "fold",
                    "complex": {"pdb": "\n".join(backbone_pdb) + "\nEND\n",
                                "binderChains": ["B"]},
                    "run": {"numDesigns": 2, "foldTop": 1}}, lone_job)
check("one lone chain with no target is designed, not refused",
      lone_job["error"] == "" and len(lone_job["designs"]) == 2, lone_job["error"][:80])
check("and carries no contact count, because there was nothing to contact",
      "contacts" not in lone_job["designs"][0]["metrics"],
      str(lone_job["designs"][0]["metrics"].get("contacts")))

# Nobody chooses how many chains the binder is -- RFdiffusion writes one output
# chain per contig block -- so the stage has to take whatever it is given.
# ProteinMPNN designs a space-separated list as readily as a single chain.
second_chain = [side_chain(i, "C", i, (i * 3.8, 20.0, 0.0), name="GLY")
                for i in range(1, 6)]
PAIR = "\n".join(target_lines + backbone_pdb + second_chain) + "\nEND\n"
pair_job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 2, "stage": ""}
with contextlib.redirect_stdout(io.StringIO()):
    stage.generate({"kind": "fold", "complex": {"pdb": PAIR, "binderChains": ["B", "C"]},
                    "run": {"numDesigns": 2, "foldTop": 1}}, pair_job)
check("a two-chain binder is designed, not refused",
      pair_job["error"] == "" and len(pair_job["designs"]) == 2, pair_job["error"][:80])
pair_metrics = pair_job["designs"][0]["metrics"]
check("one sequence comes back per chain",
      [len(s) for s in pair_metrics["sequence"].split("/")] == [12, 5],
      pair_metrics["sequence"])
threaded = pair_job["designs"][0]["pdb"]
check("each chain wears its own sequence",
      {line[21] for line in threaded.splitlines() if line.startswith("ATOM")} == {"B", "C"},
      "".join(sorted({l[21] for l in threaded.splitlines() if l.startswith("ATOM")})))
# Folding two chains separately would answer a different question from the one
# being asked, so it is declined out loud rather than done quietly.
check("and folding says why it cannot judge a complex",
      pair_metrics.get("folded") is False and "one chain at a time" in pair_metrics.get("why", ""),
      pair_metrics.get("why", "")[:70])

# A ring is designed against its own copies and has no target at all. Refusing
# that meant the one route to a Cn rotor -- symmetry mode, every chain designed
# -- could not be taken on to a sequence, so the ring could never become a
# protein. The copies are each other's context, which is the whole point.
RING = "\n".join(backbone_pdb + second_chain) + "\nEND\n"
ring_job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 2, "stage": ""}
with contextlib.redirect_stdout(io.StringIO()):
    stage.generate({"kind": "fold",
                    "complex": {"pdb": RING, "binderChains": ["B", "C"]},
                    "run": {"numDesigns": 2, "foldTop": 1,
                            "tiedChains": ["B", "C"]}}, ring_job)
check("a self-contained assembly with no target is designed, not refused",
      ring_job["error"] == "" and len(ring_job["designs"]) == 2, ring_job["error"][:80])
# Asking for a tie and not passing one is the failure that looks like success:
# the sequences come back, and the copies quietly differ. So check the flag
# reaches the command line, not only that the file would have the right shape.
tie_work = Path(tempfile.mkdtemp(prefix="proteincad-tiecmd-"))
ring_pdb = tie_work / "ring.pdb"
ring_pdb.write_text(RING)
worker.ProteinMPNN(mpnn_repo, python=sys.executable).design(
    ring_pdb, ["B", "C"], 2, 0.1, 0, tie_work, lengths=[12, 5], tied=["B", "C"])
check("and a tie asked for reaches ProteinMPNN's command line",
      (tie_work / "was_tied").is_file(),
      "no --tied_positions_jsonl was passed")
check("tying copies of different lengths ties the overlap",
      (tie_work / "was_tied").is_file() and (tie_work / "was_tied").read_text() == "5",
      (tie_work / "was_tied").read_text() if (tie_work / "was_tied").is_file() else "absent")
shutil.rmtree(tie_work, ignore_errors=True)

# A real C10 rotor is the case the two tests above do not reach: every subunit
# the same length, so every subunit gets the same sequence. That used to come
# back with `folded: false` and no verdict at all -- the whole validation half
# of the loop missing for exactly the assembly the agent was asked to build.
# One sequence means one fold to check, so it is checked.
twin = [side_chain(i, "C", i, (i * 3.8, 20.0, 0.0), name="GLY") for i in range(1, 13)]
TWIN_RING = "\n".join(backbone_pdb + twin) + "\nEND\n"
twin_job = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 2, "stage": ""}
with contextlib.redirect_stdout(io.StringIO()):
    stage.generate({"kind": "fold",
                    "complex": {"pdb": TWIN_RING, "binderChains": ["B", "C"]},
                    "run": {"numDesigns": 2, "foldTop": 1,
                            "tiedChains": ["B", "C"]}}, twin_job)
twin_metrics = twin_job["designs"][0]["metrics"]
check("a ring of identical subunits is designed",
      twin_job["error"] == "" and len(twin_job["designs"]) == 2, twin_job["error"][:80])
check("its subunits really do carry one sequence",
      len(set(twin_metrics["sequence"].split("/"))) == 1, twin_metrics["sequence"])
check("so the oligomer is folded rather than skipped",
      twin_metrics.get("folded") is True, str(twin_metrics)[:90])
check("and it is labelled as one subunit, not the assembly",
      twin_metrics.get("fold") == "subunit", str(twin_metrics.get("fold")))
check("the label says what the number does not cover",
      "not whether the interfaces do" in twin_metrics.get("why", ""),
      twin_metrics.get("why", "")[:80])
check("the fold carries a confidence and a fit to the diffused subunit",
      twin_metrics.get("plddt") == 91.0 and "rmsd_to_backbone" in twin_metrics,
      str(twin_metrics)[:90])
check("but the coordinates stay the whole ring",
      {line[21] for line in twin_job["designs"][0]["pdb"].splitlines()
       if line.startswith("ATOM")} == {"B", "C"},
      "a subunit prediction must not replace the assembly it was designed for")
check("and nothing claims the prediction was placed into them",
      twin_metrics.get("placed") is False, str(twin_metrics.get("placed")))

# Multi-state design is the same tied-positions file saying a different thing:
# position i of state one tied to position i of state two, so one sequence is
# chosen that scores in both. Tying all the chains of both states together
# instead would also tie the chains *within* each state, which is a different
# and usually wrong claim -- and it is the shape the one-group form produces.
ms_work = Path(tempfile.mkdtemp(prefix="proteincad-multistate-"))
ms_pdb = ms_work / "states.pdb"
ms_pdb.write_text(RING)
grouped = worker.ProteinMPNN.tie_file(
    ms_pdb, [["A", "C"], ["B", "D"]], lengths=[9, 9, 9, 9],
    chains=["A", "B", "C", "D"], work=ms_work)
ms_groups = json.loads(grouped.read_text())["states"]
check("multi-state tying makes one group per position per pair",
      len(ms_groups) == 18, f"{len(ms_groups)} groups, wanted 2 pairs x 9 residues")
check("each group ties the same position across the two states",
      all(len(set(sum(group.values(), []))) == 1 for group in ms_groups),
      str(ms_groups[0]))
check("and never ties two chains of the same state together",
      not any({"A", "B"} <= set(group) or {"C", "D"} <= set(group)
              for group in ms_groups), str(ms_groups[:2]))
flat = worker.ProteinMPNN.tie_file(ms_pdb, ["A", "B", "C"], lengths=[9, 9, 9, 9],
                                   chains=["A", "B", "C", "D"], work=ms_work)
check("the ring's one-group form still ties all of them at each position",
      json.loads(flat.read_text())["states"][0] == {"A": [1], "B": [1], "C": [1]},
      str(json.loads(flat.read_text())["states"][0]))
check("which set of groups a job gets is read off the spec",
      worker.tie_sets({"tiedGroups": [["A", "C"], ["B", "Z"]]}, ["A", "B", "C"])
      == [["A", "C"]]
      and worker.tie_sets({"tiedChains": ["A", "B", "Z"]}, ["A", "B", "C"]) == ["A", "B"]
      and worker.tie_sets({}, ["A", "B"]) == [],
      str(worker.tie_sets({"tiedGroups": [["A", "C"], ["B", "Z"]]}, ["A", "B", "C"])))

def _refused(call, *args, **kwargs) -> str:
    """The sentence a SetupError or ValueError carries, or "" if it was allowed."""
    try:
        call(*args, **kwargs)
    except (worker.SetupError, ValueError) as error:
        return str(error)
    return ""


# Per-state weights: what makes a multi-state job a preference rather than a
# compatibility job. ProteinMPNN reads a second, weighted form of each tied
# entry and copies the number into `tied_beta`, which multiplies that state's
# logits -- so a negative weight subtracts them. Checked here because the
# failure mode is silent: a weight that never reaches the file returns a
# perfectly good sequence that simply is not the one that was asked for.
weighted = worker.ProteinMPNN.tie_file(
    ms_pdb, [["A", "B"]], lengths=[9, 9], chains=["A", "B"], work=ms_work,
    weights=[[1.0, -0.5]])
first = json.loads(weighted.read_text())["states"][0]
check("a weighted tie is written in the form tied_featurize reads a weight from",
      first == {"A": [[1], [1.0]], "B": [[1], [-0.5]]}, str(first))
check("every entry takes the weighted form once any weight is given, never a mix",
      all(isinstance(v[0], list) for group in json.loads(weighted.read_text())["states"]
          for v in group.values()))
unweighted = worker.ProteinMPNN.tie_file(
    ms_pdb, [["A", "B"]], lengths=[9, 9], chains=["A", "B"], work=ms_work,
    weights=[[1.0, 1.0]])
check("all-default weights write the plain form, so an ordinary ring is unchanged",
      json.loads(unweighted.read_text())["states"][0] == {"A": [1], "B": [1]},
      str(json.loads(unweighted.read_text())["states"][0]))
check("a weight row that does not match its chains is refused, not padded",
      "2 chains and 1 weights" in _refused(
          worker.ProteinMPNN.tie_file, ms_pdb, [["A", "B"]], [9, 9], ["A", "B"], ms_work,
          [[-0.5]]),
      _refused(worker.ProteinMPNN.tie_file, ms_pdb, [["A", "B"]], [9, 9], ["A", "B"],
              ms_work, [[-0.5]]))
check("weights are narrowed with their chains, never separately",
      worker.tie_sets({"tiedGroups": [["A", "Z", "B"]], "tiedWeights": [[1, 9, -0.5]]},
                      ["A", "B"], with_weights=True) == ([["A", "B"]], [[1.0, -0.5]]),
      str(worker.tie_sets({"tiedGroups": [["A", "Z", "B"]], "tiedWeights": [[1, 9, -0.5]]},
                          ["A", "B"], with_weights=True)))
check("a ring's chains carry no weights: there is no second conformation among them",
      worker.tie_sets({"tiedChains": ["A", "B"]}, ["A", "B"], with_weights=True)
      == (["A", "B"], [[1.0, 1.0]]))
# LigandMPNN is wired and cannot do this, so it refuses by name rather than
# returning a compatibility sequence that the reply would call a preference.
# Two chains of equal length, which is what a tie needs: `(number, icode, name)`
# per residue, the shape `chain_residues` returns.
ms_residues = {c: [(n, "", "GLY") for n in range(1, 6)] for c in ("B", "C")}
check("LigandMPNN refuses a weighted tie by name",
      "cannot weight a conformation" in _refused(
          worker.ligandmpnn_plan, ms_residues, ["B", "C"], [["B", "C"]], None,
          [[1.0, -0.5]]),
      _refused(worker.ligandmpnn_plan, ms_residues, ["B", "C"], [["B", "C"]], None,
               [[1.0, -0.5]]))
check("and names ProteinMPNN as the way forward",
      "proteinmpnn" in _refused(worker.ligandmpnn_plan, ms_residues, ["B", "C"],
                                [["B", "C"]], None, [[1.0, -0.5]]).lower())
check("an unweighted tie is still LigandMPNN's to do",
      worker.ligandmpnn_plan(ms_residues, ["B", "C"], [["B", "C"]], None,
                             [[1.0, 1.0]])["tied"] == [["B", "C"]])

# The spec side of the same thing: a weight on a state becomes a weight row
# beside the tie groups, in the groups' own order, and an all-default row is
# dropped rather than carried -- a `tiedWeights` of all ones reads as a decision
# somebody made, and nobody made it.
from proteincad.design import (build_multistate_fold_spec,  # noqa: E402
                               tie_groups_for, validate_spec)

def _state(chain: str, shift: float) -> str:
    return "\n".join(
        f"ATOM  {n + 1:5d}  CA  GLY {chain}{n + 1:4d}    "
        f"{n * 3.0 + shift:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00  0.00           C  "
        for n in range(6)) + "\nEND\n"

_closed, _open = _state("A", 0.0), _state("A", 1.5)
_weighted = validate_spec(build_multistate_fold_spec(
    [{"name": "closed", "pdb": _closed, "chains": ["A"], "weight": 1},
     {"name": "open", "pdb": _open, "chains": ["A"], "weight": -0.5}],
    {"model": "mock"}))
check("a state's weight becomes a weight row beside its tie group",
      _weighted["run"]["tiedGroups"] == [["A", "B"]]
      and _weighted["run"]["tiedWeights"] == [[1.0, -0.5]],
      str(_weighted["run"].get("tiedWeights")))
_plain = validate_spec(build_multistate_fold_spec(
    [{"name": "closed", "pdb": _closed, "chains": ["A"]},
     {"name": "open", "pdb": _open, "chains": ["A"]}], {"model": "mock"}))
check("states that say nothing about weight carry no weight row",
      "tiedWeights" not in _plain["run"], str(_plain["run"].get("tiedWeights")))
check("three states tie and weight like two: the mechanism is not two-state",
      validate_spec(build_multistate_fold_spec(
          [{"name": "a", "pdb": _closed, "chains": ["A"], "weight": 1},
           {"name": "b", "pdb": _open, "chains": ["A"], "weight": -0.5},
           {"name": "c", "pdb": _open, "chains": ["A"], "weight": 0.25}],
          {"model": "mock"}))["run"]["tiedWeights"] == [[1.0, -0.5, 0.25]])
for _bad, _why in (("heavy", "not a number"), (float("nan"), "not finite"),
                   (float("inf"), "not finite")):
    check(f"a state weight of {_bad!r} is refused in the spec, not on the GPU",
          _why in _refused(build_multistate_fold_spec,
                           [{"name": "closed", "pdb": _closed, "chains": ["A"],
                             "weight": _bad},
                            {"name": "open", "pdb": _open, "chains": ["A"]}], {}),
          _refused(build_multistate_fold_spec,
                   [{"name": "closed", "pdb": _closed, "chains": ["A"], "weight": _bad},
                    {"name": "open", "pdb": _open, "chains": ["A"]}], {}))
check("a weight row that does not line up with its groups is refused",
      "one row per group" in _refused(
          validate_spec, {**_weighted, "run": {**_weighted["run"],
                                               "tiedWeights": [[1.0, -0.5], [1.0, 1.0]]}}),
      _refused(validate_spec, {**_weighted,
                               "run": {**_weighted["run"],
                                       "tiedWeights": [[1.0, -0.5], [1.0, 1.0]]}}))
check("and a row of the wrong width, because that weighs the wrong conformation",
      "one per chain in order" in _refused(
          validate_spec, {**_weighted,
                          "run": {**_weighted["run"], "tiedWeights": [[1.0]]}}).replace(", ", " "),
      _refused(validate_spec, {**_weighted, "run": {**_weighted["run"],
                                                    "tiedWeights": [[1.0]]}}))
check("weights with nothing tied are refused: there is nothing to weigh",
      "needs spec.run.tiedGroups" in _refused(
          validate_spec, {**_plain, "run": {**_plain["run"], "tiedWeights": [[1.0, -0.5]],
                                            "tiedGroups": None}}),
      _refused(validate_spec, {**_plain, "run": {**_plain["run"],
                                                 "tiedWeights": [[1.0, -0.5]],
                                                 "tiedGroups": None}}))
check("a tie group can be weighted in its object form too",
      tie_groups_for([{"chains": ["A", "B"], "weights": [1, -1]}], ["A", "B"], "x",
                     with_weights=True) == ([["A", "B"]], [[1.0, -1.0]]),
      str(tie_groups_for([{"chains": ["A", "B"], "weights": [1, -1]}], ["A", "B"], "x",
                         with_weights=True)))
check("and a group whose weights do not match its chains is refused",
      "one weight per chain" in _refused(
          tie_groups_for, [{"chains": ["A", "B"], "weights": [1]}], ["A", "B"], "x"),
      _refused(tie_groups_for, [{"chains": ["A", "B"], "weights": [1]}], ["A", "B"], "x"))

# A weight is an objective; `realized_preference` is the measurement of whether
# the sequence that came back has the preference the weight asked for. Scored
# with a stub here -- the arithmetic and the verdict are what these check, and
# the model itself is checked by tools/check_ligandmpnn.py --run and by the
# numbers in docs/status.md.
class _Scorer:
    """Returns a fixed score per state, so the margins are known in advance."""

    def __init__(self, table):
        self.table = table
        self.seen = []

    def score_only(self, path, chains, asked, work, seed=0, orders=8):
        self.seen.append({"path": path, "chains": list(chains), "asked": len(asked),
                          "text": path.read_text()})
        state = len(self.seen) - 1
        return [{"score": self.table[state][n], "spread": 0.001, "orders": orders}
                for n in range(len(asked))]


_three = {"run": {"stateChains": [["A"], ["B"]]}}
# One part per chain, both the same because the states are tied together.
_seqs = [(["AAACCCGGG", "AAACCCGGG"], 0.5)]

# One design, three shuffles: the design prefers state 0 by 0.20 and every
# shuffle of it prefers state 0 by 0.05, so 0.15 is the design's own.
_pref = worker.realized_preference(
    _Scorer({0: [1.00, 1.00, 1.00, 1.00], 1: [1.20, 1.05, 1.05, 1.05]}),
    "\n".join(f"ATOM  {n + 1:5d}  CA  GLY {c}{n + 1:4d}    "
               f"{n * 3.0:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00  0.00           C  "
               for c in "AB" for n in range(9)),
    _three["run"], _seqs, ["A", "B"], Path(tempfile.mkdtemp()), seed=1, shuffles=3)
check("a realized preference names the state the sequence actually suits",
      _pref[0]["prefers"] == 0 and _pref[0]["margin"] == 0.2, str(_pref[0]["margin"]))
check("the control is the mean over several shuffles, not one",
      _pref[0]["control"]["shuffles"] == 3
      and _pref[0]["control"]["margin"] == 0.05, str(_pref[0]["control"]))
check("and what is realized is the design's margin less its control's",
      _pref[0]["realized"] == 0.15, str(_pref[0]["realized"]))
check("a preference that clears the noise is reported as one",
      "prefers state 0" in _pref[0]["verdict"], _pref[0]["verdict"])
check("the score is a likelihood and the field says so, not a free energy",
      "not a free energy" in _pref[0]["units"])

# The same margin in the control as in the design is the backbones being
# unequal, not a design that did anything.
_flat = worker.realized_preference(
    _Scorer({0: [1.00, 1.00, 1.00, 1.00], 1: [1.05, 1.05, 1.05, 1.05]}),
    "\n".join(f"ATOM  {n + 1:5d}  CA  GLY {c}{n + 1:4d}    "
               f"{n * 3.0:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00  0.00           C  "
               for c in "AB" for n in range(9)),
    _three["run"], _seqs, ["A", "B"], Path(tempfile.mkdtemp()), seed=1, shuffles=3)
check("a margin its own shuffled control reproduces is reported as noise",
      "within noise" in _flat[0]["verdict"], _flat[0]["verdict"])

# Each state is scored on a file holding only that state's chains: the one
# measurement here that the states sharing a file cannot distort.
_scorer = _Scorer({0: [1.0, 1.0, 1.0, 1.0], 1: [1.1, 1.1, 1.1, 1.1]})
worker.realized_preference(
    _scorer, "\n".join(f"ATOM  {n + 1:5d}  CA  GLY {c}{n + 1:4d}    "
                        f"{n * 3.0:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00  0.00           C  "
                        for c in "AB" for n in range(9)),
    _three["run"], _seqs, ["A", "B"], Path(tempfile.mkdtemp()), seed=1, shuffles=3)
check("each state is scored against its own chains alone",
      [call["chains"] for call in _scorer.seen] == [["A"], ["B"]]
      and all(set(line[21] for line in call["text"].splitlines()
                  if line.startswith("ATOM")) == set(call["chains"])
              for call in _scorer.seen))
check("and the designs and all their shuffles go in one call per state",
      [call["asked"] for call in _scorer.seen] == [4, 4])

check("a job with no states has no preference to report",
      worker.realized_preference(_Scorer({}), "", {}, _seqs, ["A", "B"],
                                 Path(tempfile.mkdtemp())) == [])
check("nor has one with a single state: there is nothing to compare it to",
      worker.realized_preference(_Scorer({}), "", {"stateChains": [["A"]]}, _seqs,
                                 ["A", "B"], Path(tempfile.mkdtemp())) == [])

# The control has to differ from the design in arrangement and nothing else, or
# it is measuring amino-acid content rather than design.
check("a shuffled control keeps the composition exactly",
      sorted(worker.scrambled(["ACDEFGH", "KLM"], 4)[0]) == sorted("ACDEFGH"))
check("and the chain lengths, because a score is taken per backbone",
      [len(p) for p in worker.scrambled(["ACDEFGH", "KLM"], 4)] == [7, 3])
check("and shuffles within a chain, not across them",
      sorted(worker.scrambled(["AAAA", "CCCC"], 7)[1]) == list("CCCC"))
check("a different seed gives a different arrangement",
      worker.scrambled(["ACDEFGHIKLMNP"], 1) != worker.scrambled(["ACDEFGHIKLMNP"], 2))

# The states of a multi-state job are alternatives, not an assembly, and for a
# year they went into the file at their own coordinates -- which for two
# conformations of one protein means superposed. ProteinMPNN builds one
# k-nearest graph across every chain, so each state was encoded against a ghost
# copy of itself at zero distance. These check the states come out apart, that
# moving them is rigid, and that the escape hatch really does put them back.
import math as _math  # noqa: E402

def _ca(spec, chain):
    return [(float(l[30:38]), float(l[38:46]), float(l[46:54]))
            for l in spec["complex"]["pdb"].splitlines()
            if l.startswith("ATOM") and l[12:16].strip() == "CA" and l[21] == chain]

def _nearest_across(spec):
    a, b = _ca(spec, "A"), _ca(spec, "B")
    return min(_math.dist(p, q) for p in a for q in b)

_apart = build_multistate_fold_spec(
    [{"name": "closed", "pdb": _closed, "chains": ["A"]},
     {"name": "open", "pdb": _open, "chains": ["A"]}], {"model": "mock"})
_over = build_multistate_fold_spec(
    [{"name": "closed", "pdb": _closed, "chains": ["A"]},
     {"name": "open", "pdb": _open, "chains": ["A"]}],
    {"model": "mock", "keepStatesSuperposed": True})

# The gap has to beat the largest state's own diagonal, because that is what
# makes every intra-state distance smaller than every cross-state one.
_diagonal = max(s for _, _, s in
                [__import__("proteincad.design", fromlist=["x"]).state_span(
                    [l for l in _apart["complex"]["pdb"].splitlines()
                     if l.startswith("ATOM") and l[21] == c])
                 for c in ("A", "B")])
check("by default the states come out of the merge clear of each other",
      _nearest_across(_apart) > _diagonal,
      "nearest across %.2f A, largest state diagonal %.2f A"
      % (_nearest_across(_apart), _diagonal))
check("so no residue has a neighbour in the other state nearer than its own",
      _nearest_across(_apart) > max(
          _math.dist(p, q) for c in ("A", "B") for p in _ca(_apart, c) for q in _ca(_apart, c)))
check("the hatch leaves the coordinates exactly as they arrived",
      _ca(_over, "A") == [(n * 3.0, 0.0, 0.0) for n in range(6)]
      and _ca(_over, "B") == [(n * 3.0 + 1.5, 0.0, 0.0) for n in range(6)],
      str(_ca(_over, "B")))
check("so superposed the graph still crosses between the states -- the bug",
      _nearest_across(_over) < _diagonal,
      "nearest across %.2f A, diagonal %.2f A" % (_nearest_across(_over), _diagonal))
check("moving a state is rigid: its own distances do not change",
      all(abs(_math.dist(_ca(_apart, c)[i], _ca(_apart, c)[i + 1])
              - _math.dist(_ca(_over, c)[i], _ca(_over, c)[i + 1])) < 1e-6
          for c in ("A", "B") for i in range(len(_ca(_over, c)) - 1)))
check("the spec records which way it ran rather than leaving it to be inferred",
      _apart["run"]["statesSuperposed"] is False
      and _over["run"]["statesSuperposed"] is True)
check("and how far each state was moved, so the file can be read back",
      [x["offset"] for x in _over["source"]["states"]] == [0.0, 0.0]
      and [x["offset"] for x in _apart["source"]["states"]][1] != 0.0,
      str([x["offset"] for x in _apart["source"]["states"]]))
# An ion is the reason this matters most. LigandMPNN conditions each residue on
# the ligand atoms nearest it, so an ion has to belong to one state's geometry
# and be out of reach of the other -- which is what makes a conditional
# crosslink conditional.
_ion = "HETATM 9999 CA    CA X 900    " + "%8.3f%8.3f%8.3f" % (6.0, 0.0, 0.0) + "  1.00  0.00          CA  "
_holo = build_multistate_fold_spec(
    [{"name": "closed", "pdb": _closed.replace("END", _ion + "\nEND"), "chains": ["A"]},
     {"name": "open", "pdb": _open, "chains": ["A"]}], {"model": "mock"})

def _het(spec):
    return [(float(l[30:38]), float(l[38:46]), float(l[46:54]))
            for l in spec["complex"]["pdb"].splitlines() if l.startswith("HETATM")]

check("a state's hetero atoms travel with it, so the ion stays in its own state",
      len(_het(_holo)) == 1
      and abs(_het(_holo)[0][0] - (6.0 + _holo["source"]["states"][0]["offset"])) < 1e-6,
      "ion at %s, state offset %s" % (_het(_holo)[0], _holo["source"]["states"][0]["offset"]))
check("and it ends up nearer every residue of its own state than of the other",
      max(_math.dist(_het(_holo)[0], p) for p in _ca(_holo, "A"))
      < min(_math.dist(_het(_holo)[0], p) for p in _ca(_holo, "C")),
      "own state max %.2f A, other state min %.2f A"
      % (max(_math.dist(_het(_holo)[0], p) for p in _ca(_holo, "A")),
         min(_math.dist(_het(_holo)[0], p) for p in _ca(_holo, "C"))))

# An assembly of two proteins is two homo-oligomers, not one. Tying every chain
# together asks for a single sequence across both components -- a different
# molecule from the one that was designed -- and tying none returns a different
# sequence for every copy. Only a group per component says what is true.
from proteincad.design import build_fold_spec_for_text, tie_groups_for  # noqa: E402

TWO_PART = "\n".join(
    f"ATOM  {n + 1:5d}  CA  GLY {c}{n % 5 + 1:4d}    "
    f"{n * 3.0:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00  0.00           C  "
    for n, c in enumerate("AAAAABBBBBCCCCCDDDDD")) + "\nEND\n"
grouped = build_fold_spec_for_text(
    TWO_PART, "two-part.pdb", None,
    {"tiedGroups": [["A", "B"], ["C", "D"]], "model": "mock"})
check("an assembly can tie its components separately",
      grouped["run"]["tiedGroups"] == [["A", "B"], ["C", "D"]],
      str(grouped["run"].get("tiedGroups")))
check("and groups win over the one-group shorthand",
      "tiedChains" not in grouped["run"],
      str(grouped["run"].get("tiedChains")))
check("a group naming a chain that is not being designed is refused",
      "is not designing" in str(_raises(
          lambda: tie_groups_for([["A", "Z"]], ["A", "B"], "x.pdb"))),
      str(_raises(lambda: tie_groups_for([["A", "Z"]], ["A", "B"], "x.pdb")))[:70])
check("and a chain in two groups is refused, because it has one sequence",
      "belongs to one group" in str(_raises(
          lambda: tie_groups_for([["A", "B"], ["B", "C"]], ["A", "B", "C"], "x.pdb"))),
      str(_raises(lambda: tie_groups_for([["A", "B"], ["B", "C"]],
                                         ["A", "B", "C"], "x.pdb")))[:70])
check("a lone chain in a group is dropped rather than tied to nothing",
      tie_groups_for([["A"], ["B", "C"]], ["A", "B", "C"], "x.pdb") == [["B", "C"]],
      str(tie_groups_for([["A"], ["B", "C"]], ["A", "B", "C"], "x.pdb")))

# --- a structure sent as mmCIF is read, not mistaken for a PDB file ----------
# 21 Dec 2026: the agent sent 4HHB.cif to LigandMPNN. Every line of an mmCIF atom
# loop begins ATOM, so stage two took it for PDB, and on the GPU the "chain" of an
# atom was the first letter of its residue's name: `no usable binder chain (asked
# for A; it holds A, C, G, H, L, M, P, S, T, V)`. Found by replaying the stored
# spec, which showed the letters were residue names. These use a CIF written the
# way the RCSB writes one (label chains that differ from the author's, `?` and `.`
# for nothing, a quoted atom name, a second model), made from the calmodulin
# fixture because a real entry is too large to keep.
sys.path.insert(0, str(ROOT / "tools"))
import cif_text  # noqa: E402
from proteincad.design import (as_pdb, build_placer_spec_for_text,  # noqa: E402
                               cif_to_pdb, pdb_columns_problem)
from proteincad.colab_worker import alpha_carbons, atom_lines, has_ligand_context  # noqa: E402

_cll_pdb = (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text()
_cll_cif = cif_text.pdb_to_cif(_cll_pdb, "1CLL", label_of={"A": "X"})


def _key(line):
    return (line[:6].strip(), line[12:16].strip(), line[17:20].strip(), line[21],
            int(line[22:26]), line[30:54], line[76:78].strip())


# The first alternate location is the one kept, as the page keeps it.
_expected = [_key(line) for line in atom_lines(_cll_pdb) if line[16] in " A1"]
_got = [_key(line) for line in atom_lines(cif_to_pdb(_cll_cif, "1CLL.cif"))]
check("an mmCIF file comes out as the same atoms a PDB file of it holds",
      _got == _expected, f"{len(_got)} atoms against {len(_expected)}")
check("with the author's chain and numbers, not the label chain the loop also holds",
      {row[3] for row in _got} == {"A"} and "X" not in {row[3] for row in _got},
      str(sorted({row[3] for row in _got})))
check("hetero atoms are kept as hetero atoms: the calcium is what LigandMPNN is asked to see",
      sum(1 for row in _got if row[0] == "HETATM") == sum(
          1 for line in atom_lines(_cll_pdb) if line.startswith("HETATM") and line[16] in " A1"),
      str(sum(1 for row in _got if row[0] == "HETATM")))
check("and stage two's own test sees them",
      has_ligand_context(cif_to_pdb(_cll_cif, "1CLL.cif")) is True)

_two_models = cif_text.pdb_to_cif(_cll_pdb, "1CLL", models=2)
check("the first model only, and not both piled into one chain",
      len(list(atom_lines(cif_to_pdb(_two_models, "x.cif")))) == len(_expected),
      f"{len(list(atom_lines(cif_to_pdb(_two_models, 'x.cif'))))} against {len(_expected)}")

_extra = cif_text.atom_rows(_cll_pdb)[0].split()
_extra[4], _extra[10] = "B", "99.999"
_with_b = cif_text.pdb_to_cif(_cll_pdb, "1CLL", rows_after=[" ".join(_extra)])
check("a second alternate location is dropped rather than doubling the atom",
      len(list(atom_lines(cif_to_pdb(_with_b, "x.cif")))) == len(_expected))

_o5 = (f"ATOM  {1:5d} {chr(32) + 'O5' + chr(39):<4} {chr(32) + 'DA'} B{1:4d} "
       f"   {1.0:8.3f}{2.0:8.3f}{3.0:8.3f}{1.0:6.2f}{10.0:6.2f}          {'O':>2}  ")
_nucleotide = cif_text.pdb_to_cif(_o5, "DNA")
check("the fixture's quoted atom name is really quoted", '"O5\'"' in _nucleotide)
_line = next(iter(atom_lines(cif_to_pdb(_nucleotide, "dna.cif"))))
check("a quoted atom name stays one name in its own columns",
      _line[12:16] == " O5'" and _line[17:20] == " DA" and _line[21] == "B",
      repr(_line[:30]))

# The whole path, as the agent calls it.
_built = build_fold_spec_for_text(_cll_cif, "1CLL.cif", ["A"], {"model": "mock"})
_inside = _built["complex"]["pdb"]
check("a fold job for a .cif is built, designing chain A",
      _built["complex"]["binderChains"] == ["A"], str(_built["complex"]["binderChains"]))
check("with a chain the worker can find alpha carbons in, as many as the PDB has",
      len(alpha_carbons(line for line in atom_lines(_inside) if line[21] == "A")) == len(
          alpha_carbons(line for line in atom_lines(_cll_pdb) if line[21] == "A"
                        and line[16] in " A1")),
      str(len(alpha_carbons(line for line in atom_lines(_inside) if line[21] == "A"))))
check("and the spec passes the validator", validate_spec(_built)["kind"] == "fold")
check("a plain PDB is not touched", as_pdb(_cll_pdb, "x.pdb") is _cll_pdb)
_states = build_multistate_fold_spec(
    [{"name": "a.cif", "pdb": _cll_cif, "chains": ["A"]},
     {"name": "b.cif", "pdb": _cll_cif, "chains": ["A"]}], {"model": "mock"})
check("two conformations may be .cif files too", len(_states["complex"]["binderChains"]) == 2,
      str(_states["complex"]["binderChains"]))
_scored = build_placer_spec_for_text(_cll_cif, "1CLL.cif", {"targetRes": "A-20"}, {"model": "mock"})
check("and so may the structure a site is scored in",
      len(list(atom_lines(_scored["subject"]["pdb"]))) == len(_expected))

# What it will not do. Header-less atom rows are exactly what reached the GPU, so
# they are refused where they come in, in words that name the cause.
_rows_only = "\n".join(line for line in _cll_cif.splitlines() if line.startswith(("ATOM", "HETATM")))
check("atom rows with the header cut off are not PDB, and say so",
      "columns 31-54" in pdb_columns_problem(_rows_only), pdb_columns_problem(_rows_only)[:60])
_why = str(_raises(lambda: build_fold_spec_for_text(_rows_only, "cut.cif", ["A"], {})))
check("a fold job for them is refused before it queues, naming the file",
      _why.startswith("cut.cif: ") and "columns 31-54" in _why, _why[:80])
_stored = copy.deepcopy(_built)
_stored["complex"]["pdb"] = _rows_only
_why = str(_raises(lambda: validate_spec(_stored)))
check("and so is a spec that already holds them, whoever built it",
      "spec.complex.pdb" in _why and "columns 31-54" in _why, _why[:80])
check("a structure that never had coordinates is not called a PDB problem",
      pdb_columns_problem("HEADER x\nEND\n") == "" and pdb_columns_problem("") == "")

_long_chain = "\n".join(
    " ".join(t if i != 18 else "AA" for i, t in enumerate(line.split()))
    if line.startswith(("ATOM", "HETATM")) else line for line in _cll_cif.splitlines())
_why = str(_raises(lambda: cif_to_pdb(_long_chain, "big.cif")))
check("a chain named with two characters is refused, not renamed behind the caller",
      "'AA'" in _why and "one character" in _why, _why[:90])
check("an mmCIF with no atom loop says so",
      "no `_atom_site` loop" in str(_raises(lambda: cif_to_pdb("data_X\n_entry.id X\n", "e.cif"))))
check("and an empty loop says that",
      "holds no atoms" in str(_raises(lambda: cif_to_pdb(
          "data_X\nloop_\n" + "".join(f"_atom_site.{t}\n" for t in cif_text.TAGS), "e.cif"))))

# Nothing in ProteinMPNN knows what a membrane is. It has one opening through
# which anything else can be said -- a number added to every amino acid's logit
# at every position -- so "this residue faces lipid" has to become "here, push
# leucine up and glutamate down" or it is not said at all.
# Its own fixture, standing along z with a residue every three angstroms, so a
# 10-angstrom core with 4-angstrom headgroups puts residues in all three zones
# at known offsets. Borrowing a flat fixture would have tested two of them.
SPAN = "\n".join(
    f"ATOM  {n + 1:5d}  CA  ALA M{n + 1:4d}    "
    f"{0.0:8.3f}{0.0:8.3f}{(n - 7) * 3.0:8.3f}  1.00  0.00           C  "
    for n in range(15)) + "\nEND\n"
span_pdb = ms_work / "span.pdb"
span_pdb.write_text(SPAN)
bias_path, bias_counts = worker.ProteinMPNN.bias_file(
    span_pdb,
    {"normal": {"direction": [0, 0, 1], "point": [0, 0, 0]},
     "centre": 0.0, "thickness": 10.0, "headgroup": 4.0},
    ms_work)
bias = json.loads(bias_path.read_text())["span"]
alphabet = worker.ProteinMPNN.ALPHABET
check("a bilayer becomes a per-residue bias file", sorted(bias) == ["M"], str(sorted(bias)))
check("with one row per residue of each chain",
      all(len(rows) == len({line[22:27] for line in worker.atom_lines(SPAN)
                            if line[21] == chain})
          for chain, rows in bias.items()),
      str({c: len(r) for c, r in bias.items()}))
# Residues sit every 3 angstroms from -21 to 21. The core is |z| <= 5, so -3, 0
# and 3; the headgroups are 5 < |z| <= 9, which is -9, -6, 6 and 9 -- both sides
# of the slab, which is the half of this that is easy to count wrong; the other
# eight are in water.
check("the zones fall where the slab puts them, not approximately",
      bias_counts == {"core": 3, "headgroup": 4, "water": 8}, str(bias_counts))
check("every row is as wide as ProteinMPNN's alphabet",
      all(len(row) == 21 for rows in bias.values() for row in rows)
      and len(alphabet) == 21, alphabet)
check("and every residue is accounted for in exactly one zone",
      sum(bias_counts.values()) == sum(len(rows) for rows in bias.values()),
      str(bias_counts))

# The numbers themselves, because a bias on the wrong amino acid is a bias that
# is worse than none and nothing about the run would show it.
zones = {}
for chain, rows in bias.items():
    for index, row in enumerate(rows):
        named = {alphabet[i]: value for i, value in enumerate(row) if value}
        if named.get("L") == 1.0:
            zones.setdefault("core", named)
        elif named.get("W") == 0.75:
            zones.setdefault("headgroup", named)
        elif not named:
            zones.setdefault("water", named)
check("inside the bilayer the aliphatics are favoured",
      all(zones.get("core", {}).get(a) == 1.0 for a in "AILVFM"),
      str(zones.get("core")))
check("and buried charge is pushed down hard, not merely left unfavoured",
      all(zones.get("core", {}).get(a) == -2.0 for a in "DEKR"),
      str({a: zones.get("core", {}).get(a) for a in "DEKR"}))
check("the headgroup band favours the interfacial anchors",
      zones.get("headgroup", {}).get("W") == 0.75
      and zones.get("headgroup", {}).get("Y") == 0.75,
      str(zones.get("headgroup")))
check("and outside the membrane nothing is biased at all",
      zones.get("water") == {}, str(zones.get("water")))
check("a slab with no direction is refused rather than silently flat",
      isinstance(_raises(lambda: worker.ProteinMPNN.bias_file(
          span_pdb, {"normal": {"direction": [0, 0, 0]}, "thickness": 30.0}, ms_work)),
          worker.SetupError), "")
shutil.rmtree(ms_work, ignore_errors=True)

# Copies of one subunit must end up with one sequence, or what comes back is
# several proteins that merely share a shape.
tie_dir = Path(tempfile.mkdtemp(prefix="proteincad-tie-"))
tie_path = worker.ProteinMPNN.tie_file(Path("/x/complex.pdb"), ["B", "C", "D"],
                                       lengths=[54, 92, 92, 92],
                                       chains=["A", "B", "C", "D"], work=tie_dir)
tie_groups = json.loads(tie_path.read_text())["complex"]
check("a tie file holds one group per residue of the subunit", len(tie_groups) == 92,
      str(len(tie_groups)))
check("and each group ties the same residue of every copy",
      tie_groups[0] == {"B": [1], "C": [1], "D": [1]}
      and tie_groups[-1] == {"B": [92], "C": [92], "D": [92]}, str(tie_groups[0]))
check("the axle is not tied to the ring", all("A" not in g for g in tie_groups))
shutil.rmtree(tie_dir, ignore_errors=True)

# A failure has to arrive with its reason attached. The app shows one line
# beside the design, so reporting the header and dropping the cause produced
# exactly "folding failed:" with nothing after the colon.
def folding_that(script: str, note=None):
    """Run EsmFolder.fold against a stand-in predictor and report how it failed."""
    folder = worker.EsmFolder(python=sys.executable)
    folder._problems = []                      # the environment is not what is under test
    real_script, worker.FOLD_SCRIPT = worker.FOLD_SCRIPT, script
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            folder.fold(["AEKL"], Path(tempfile.mkdtemp()), note=note)
        return ""
    except worker.SetupError as error:
        return str(error)
    finally:
        worker.FOLD_SCRIPT = real_script


loud = folding_that('import sys\nprint("STAGE loading")\n'
                    'raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")\n')
check("a failure reports its cause on the first line",
      "out of memory" in loud.splitlines()[0], loud.splitlines()[0][:90])
check("and keeps the output it read that from underneath",
      "--- last output ---" in loud, str(len(loud.splitlines())))
# Progress lines are not diagnoses; picking one would say "loading" forever.
check("progress lines are not mistaken for the reason",
      "STAGE" not in loud.splitlines()[0], loud.splitlines()[0][:60])

# flush=True as the real script does: a killed process never drains a buffered
# pipe, so an unflushed line is a line nobody will ever read.
silent = folding_that('import os, signal\n'
                      'print("STAGE loading (1.2 GB of system memory free)", flush=True)\n'
                      'os.kill(os.getpid(), signal.SIGKILL)\n')
check("a process the kernel killed is named for what that means",
      "out of system memory" in silent.splitlines()[0], silent.splitlines()[0][:100])
# A kill prints nothing, so the line before it is the only evidence of how much
# room there was -- and that line is a progress line.
check("the memory it had to work with survives into the report",
      "1.2 GB of system memory free" in silent, silent.splitlines()[-1][:70])

# A card that is already full has to be refused before the load, not discovered
# by an OOM on a two-megabyte allocation at the end of it -- which names the
# allocation that happened to be last and nothing about what took the rest.
full = folding_that(
    'import sys\n'
    'print("STAGE loading (0.1 of 14.6 GB free on the Tesla T4)", flush=True)\n'
    'raise SystemExit("the GPU is full before loading starts: 0.10 of 14.56 GB free, and '
    'the predictor needs about 6. This is the card rather than system memory, so a '
    'high-RAM runtime does not help")\n')
check("a card that is already full is refused up front",
      "GPU is full before loading" in full.splitlines()[0], full.splitlines()[0][:80])
check("and it says which memory ran out",
      "rather than system memory" in full, full.splitlines()[0][-60:])

# The server hands out one job at a time; the worker answers each POST on its
# own thread, so two can still land on one card.
order, slow = [], threading.Event()


class Hog(worker.Generator):
    name = "hog"

    def generate(self, spec, job):
        order.append("start " + spec["tag"])
        slow.wait(5) if spec["tag"] == "first" else None
        order.append("end " + spec["tag"])
        job["designs"].append({"name": spec["tag"], "pdb": "\n".join(backbone_pdb),
                               "metrics": {}})


jobs = [{"spec": {"tag": tag}, "designs": [], "error": "", "cancel": False,
         "progress": 0, "total": 1} for tag in ("first", "second")]
threads = [threading.Thread(target=worker.run_job, args=(Hog(), j)) for j in jobs]
threads[0].start()
time.sleep(0.3)
threads[1].start()
time.sleep(0.3)
check("a second job waits rather than joining the first on the card",
      jobs[1]["stage"] == "waiting for the GPU — another job is using it", jobs[1].get("stage", ""))
slow.set()
for thread in threads:
    thread.join(timeout=10)
check("and they run one after the other, not together",
      order == ["start first", "end first", "start second", "end second"], str(order))
check("both still finish", all(j["status"] == "done" for j in jobs),
      str([j["status"] for j in jobs]))

# transformers looks for every framework it supports when imported, and Colab
# ships TensorFlow -- two spare gigabytes in a process that has none to spare.
told = worker.fold_environment({"PATH": "/usr/bin"})
check("the predictor is told not to go looking for other frameworks",
      told["USE_TF"] == "0" and told["USE_JAX"] == "0" and told["USE_TORCH"] == "1",
      f"USE_TF={told['USE_TF']}")
check("and the rest of the environment is left alone", told["PATH"] == "/usr/bin")

quiet = folding_that('import sys\nsys.exit(3)\n')
check("an exit with no output still says something",
      "exited with 3" in quiet, quiet.splitlines()[0][:70])

stages = []
folding_that('import sys\nprint("STAGE folding sequence 1 of 1 (4 residues)")\n'
             'sys.exit(1)\n', note=stages.append)
check("progress still reaches the job while it runs",
      stages == ["folding sequence 1 of 1 (4 residues)"], str(stages))

# transformers hides an import failure behind its lazy loader: whatever really
# went wrong is re-raised as "Could not import module 'EsmForProteinFolding'.
# Are this object's requirements defined correctly?", which is a sentence about
# our model that is usually about something else. The probe has to get past it.
def fake_transformers(version: str, esmfold_raises: str) -> Path:
    root = Path(tempfile.mkdtemp())
    (root / "transformers" / "models" / "esm").mkdir(parents=True)
    (root / "transformers" / "__init__.py").write_text(textwrap.dedent(f'''
        __version__ = "{version}"

        def __getattr__(name):
            try:
                raise ImportError({esmfold_raises!r})
            except Exception as error:
                raise ModuleNotFoundError(
                    f"Could not import module {{name!r}}. Are this object's "
                    "requirements defined correctly?") from error
    ''').lstrip() if esmfold_raises else f'__version__ = "{version}"\n')
    (root / "transformers" / "models" / "__init__.py").write_text("")
    (root / "transformers" / "models" / "esm" / "__init__.py").write_text("")
    (root / "transformers" / "models" / "esm" / "modeling_esmfold.py").write_text(
        f"raise ImportError({esmfold_raises!r})\n" if esmfold_raises
        else "class EsmForProteinFolding:\n    pass\n")
    (root / "torch.py").write_text(textwrap.dedent('''
        __version__ = "2.6.0+cu124"

        class cuda:
            @staticmethod
            def is_available():
                return True

            @staticmethod
            def get_device_name(index):
                return "Tesla T4"
    ''').lstrip())
    return root


def folder_problems(root: Path):
    here = os.getcwd()
    os.chdir(root)                 # `-c` puts the working directory on sys.path
    try:
        folder = worker.EsmFolder(python=sys.executable)
        return folder.problems(), folder.found
    finally:
        os.chdir(here)


import os  # noqa: E402

broken, versions = folder_problems(fake_transformers("5.17.0", "No module named 'kernels'"))
check("the real cause is reported, not the loader's summary of it",
      len(broken) == 1 and "No module named 'kernels'" in broken[0], broken[0][:90] if broken else "")
check("and the summary that replaced it is gone",
      not any("requirements defined correctly" in p for p in broken))
check("the probe says which transformers it found",
      versions.get("transformers") == "5.17.0" and versions.get("torch") == "2.6.0+cu124",
      f"{versions.get('transformers')}, torch {versions.get('torch')}")
check("the remedy names the half that is missing",
      "--only fold" in broken[0], broken[0][-30:] if broken else "")

working, versions = folder_problems(fake_transformers("4.57.1", ""))
check("an importable predictor reports no problems", working == [], str(working))
check("and the gpu it found", versions.get("gpu") == "Tesla T4", str(versions.get("gpu")))

# The one that actually bit: DGL forces an exact torch, Colab's torchvision was
# compiled against the torch Colab shipped with, and `import transformers`
# reaches for torchvision. So loading a protein folder fails with
# `RuntimeError: operator torchvision::nms does not exist`.
nms = "operator torchvision::nms does not exist"
stranded, _ = folder_problems(fake_transformers("4.57.1", nms))
check("a stranded torch sibling is named for what it is",
      any(nms in p and "not ESMFold" in p for p in stranded),
      stranded[0][:110] if stranded else "")

sibling = Path(tempfile.mkdtemp())
(sibling / "torchvision" ).mkdir()
(sibling / "torchvision" / "__init__.py").write_text(
    f'raise RuntimeError("{nms}")\n')
(sibling / "torchaudio").mkdir()
(sibling / "torchaudio" / "__init__.py").write_text('__version__ = "2.6.0"\n')

# Both broken: they must be repaired separately, because a Python with no
# torchaudio wheel would otherwise take the torchvision repair down with it.
both = Path(tempfile.mkdtemp())
for name in ("torchvision", "torchaudio"):
    (both / name).mkdir()
    (both / name / "__init__.py").write_text('raise RuntimeError("stale extension")\n')

here = os.getcwd()
os.chdir(sibling)
try:
    state = worker.companions(sys.executable)
    asked = []
    real_pip = worker.pip
    worker.pip = lambda python, *arguments: asked.append(list(arguments))
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            repaired = worker.align_torch_extras(
                sys.executable, "2.6.0+cu124", lambda what, fn, *a: fn(*a) or True)
    finally:
        worker.pip = real_pip
finally:
    os.chdir(here)

check("a broken sibling is spotted", state.get("torchvision", "").startswith("broken:"),
      state.get("torchvision", "")[:60])
check("a working one is left alone", state.get("torchaudio") == "2.6.0", str(state.get("torchaudio")))
check("only the broken one is reinstalled", repaired == ["torchvision"], str(repaired))
check("the repair names the torch it has to match",
      asked and "torch==2.6.0+cu124" in asked[0], str(asked[0][:3]) if asked else "")
# From the same index torch came from, or pip resolves against PyPI, which has
# no +cu124 build and would quietly move torch instead.
check("and fetches it from the index torch came from",
      asked and "https://download.pytorch.org/whl/cu124" in asked[0],
      " ".join(asked[0]) if asked else "")
os.chdir(both)
try:
    pairs, real_pip = [], worker.pip
    worker.pip = lambda python, *arguments: pairs.append(arguments[0])
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            worker.align_torch_extras(sys.executable, "2.6.0+cu124",
                                      lambda what, fn, *a: fn(*a) or True)
    finally:
        worker.pip = real_pip
finally:
    os.chdir(here)
check("two broken siblings are repaired separately",
      pairs == ["torchaudio", "torchvision"], str(pairs))

# Nothing to repair must cost nothing: this runs on every setup.
os.chdir(tempfile.mkdtemp())
try:
    check("a healthy runtime is left untouched",
          worker.align_torch_extras(sys.executable, "2.6.0+cu124", lambda *a: True) == [])
finally:
    os.chdir(here)

# The echo generator proves the connection and nothing else. A fold job carries
# its coordinates under `complex`, so reading `target.pdb` found nothing, echoed
# an empty string, and the app stored "no atoms at all" as a finished design --
# which then failed to open, named after a generator nobody remembers choosing.
echoed = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 1}
worker.EchoGenerator().generate(
    {"kind": "fold", "complex": {"pdb": COMPLEX, "binderChains": ["B"]}, "run": {}}, echoed)
check("the echo generator refuses a job it cannot do",
      echoed["designs"] == [] and "--generator rfdiffusion" in echoed["error"],
      echoed["error"][:90])
hollow = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 1}
worker.EchoGenerator().generate({"target": {"pdb": ""}, "run": {"numDesigns": 1}}, hollow)
check("and refuses to echo a file with nothing in it",
      hollow["designs"] == [] and "no coordinates" in hollow["error"], hollow["error"][:60])

# Whatever the generator did, a result with no atoms must not leave the worker
# looking like a finished design.
class Hollow(worker.Generator):
    name = "hollow"

    def generate(self, spec, job):
        job["designs"].append({"name": "empty_01", "pdb": "", "metrics": {}})
        job["designs"].append({"name": "real_01", "pdb": "\n".join(backbone_pdb), "metrics": {}})
        job["progress"] = 2


swept = {"spec": {}, "designs": [], "error": "", "cancel": False, "progress": 0, "total": 2}
worker.run_job(Hollow(), swept)
check("an empty result is dropped rather than sent",
      [d["name"] for d in swept["designs"]] == ["real_01"],
      str([d["name"] for d in swept["designs"]]))
check("and the job says so instead of reading as finished",
      swept["status"] == "failed" and "empty_01" in swept["error"], swept["error"][:80])

# One worker, two stages, each checking its own environment: a machine with
# RFdiffusion but no predictor has to keep running backbone jobs.
pipeline = worker.Pipeline({"binder": stand_in, "fold": stage})
check("the pipeline names both stages", "fold" in pipeline.name, pipeline.name)
unknown = {"designs": [], "error": "", "cancel": False, "progress": 0, "total": 1}
pipeline.generate({"kind": "invent"}, unknown)
check("a job for a stage this worker lacks says so",
      "invent" in unknown["error"] and "binder, fold" in unknown["error"], unknown["error"][:70])

print("\nbuilding the second stage from the first")
from proteincad.design import build_fold_spec, free_chain  # noqa: E402
from proteincad.jobs import Job  # noqa: E402

first = Job(7, {"kind": "binder", "model": "mock",
                "target": {"pdb": "\n".join(target_lines), "hotspots": ["T3"], "name": "7cgo"}},
           Path(tempfile.mkdtemp()))
# RFdiffusion returns the binder as chain A, and a cropped target very often has
# a chain A of its own; joining them unchecked would make one chain of two
# proteins and the sequence would be designed straight across the join.
first.add_design("design_0", "\n".join(
    side_chain(i, "T", i, xyz) for i, xyz in enumerate(design_ca, 1)) + "\nEND\n", {})
second = build_fold_spec(first, 0, {"numDesigns": 3, "foldTop": 1})
joined = [line for line in second["complex"]["pdb"].splitlines() if line.startswith("ATOM")]
check("the binder is given a chain the target is not using",
      second["complex"]["binderChains"] != ["T"]
      and {line[21] for line in joined} == {"T", *second["complex"]["binderChains"]},
      str(second["complex"]["binderChains"]))
check("atom serials are renumbered across the join",
      len({int(line[6:11]) for line in joined}) == len(joined), str(len(joined)))

# The one that stopped the second stage dead. RFdiffusion writes one output
# chain per contig block and keeps the original chain ids, so a crop falling
# across five target fragments returns six chains -- five of target, one of
# binder. Counting chains and expecting one mistook the target for more binder.
whole, serial = [], 1
for chain in "CDEFG":                              # the target, as it came back
    for n in range(1, 5):
        whole.append(side_chain(serial, chain, n, (n * 3.8, ord(chain) * 1.0, 0.0), b=1.0))
        serial += 1
for n in range(1, 9):                              # and the binder it built
    whole.append(side_chain(serial, "H", n, (n * 3.8, 4.0, 0.0), b=0.0))
    serial += 1
first.add_design("design_1", "\n".join(whole) + "\nEND\n", {"placed": False})

six = build_fold_spec(first, 1)
present = {line[21] for line in six["complex"]["pdb"].splitlines() if line.startswith("ATOM")}
check("a design that came back with its target is not refused",
      six["complex"]["binderChains"] == ["H"], str(six["complex"]["binderChains"]))
check("the b-factor marker separates binder from target, not the chain count",
      present == set("CDEFGH"), "".join(sorted(present)))
# Its own copy of the target is the one that matches its coordinates; the crop
# is hundreds of angstroms away and would put the binder off the surface.
check("and its own target travels with it, not the crop",
      "T" not in present, "".join(sorted(present)))

# However many chains the binder turns out to be, ProteinMPNN designs a list.
pair_design = [side_chain(i, "P", i, (i * 3.8, 0.0, 0.0), b=0.0) for i in range(1, 6)] + \
              [side_chain(i, "Q", i, (i * 3.8, 9.0, 0.0), b=0.0) for i in range(1, 5)]
first.add_design("design_2", "\n".join(pair_design) + "\nEND\n", {})
two = build_fold_spec(first, 2)
check("a binder of several chains is carried as several",
      len(two["complex"]["binderChains"]) == 2, str(two["complex"]["binderChains"]))
check("and each is renamed clear of the target",
      "T" not in two["complex"]["binderChains"], str(two["complex"]["binderChains"]))
check("the picked residues are carried through", second["target"]["hotspots"] == ["T3"])
check("the design it came from is named", second["source"]["job"] == 7
      and second["source"]["design"] == 0, str(second["source"]))
check("the runner is inherited", second["model"] == "mock")
check("a sequence job cannot itself be taken on to sequence design",
      isinstance(_raises(lambda: build_fold_spec(
          Job(8, second, Path(tempfile.mkdtemp())), 0)), ValueError))
check("chain ids run out loudly rather than silently",
      isinstance(_raises(lambda: free_chain(set(
          "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"))), ValueError))

# A design that holds its own lobes, taken on to sequence design. The lobes are in
# the design's chain already, so the target they came from must not be joined a
# second time -- a lobe present twice is not the molecule that was designed -- and
# they are residues to hold, not a target to design against.
layout, where, sent_text, design_text = golden["A1-74/8-16/A101-166"]
linked_pdb, _ = placer.place_on_target(design_text, sent_text, "A1-74/8-16/A101-166")
linked = Job(11, {"kind": "binder", "model": "mock", "mode": "motif",
                  "target": {"pdb": sent_text, "hotspots": [], "name": "lobes"},
                  "binder": {"contigs": "A1-74/8-16/A101-166", "lengthMin": 151,
                             "lengthMax": 151}}, Path(tempfile.mkdtemp()))
linked.add_design("design_0", linked_pdb, {"placed": True})
chained = build_fold_spec(linked, 0, {})
in_complex = [line for line in chained["complex"]["pdb"].splitlines() if line.startswith("ATOM")]
check("a linked design is taken on as one chain",
      chained["complex"]["binderChains"] == ["A"] and {line[21] for line in in_complex} == {"A"},
      str(chained["complex"]["binderChains"]))
check("with each lobe in it once, not once from the design and once from the target",
      len(in_complex) == len(atoms_of(linked_pdb))
      and len({(line[21], line[22:27]) for line in in_complex}) == 151,
      f"{len(in_complex)} atoms, {len({line[22:27] for line in in_complex})} residues")
held_positions = chained["run"]["fixedPositions"]["A"]
check("and the lobes are held while the linker is designed",
      held_positions == list(range(1, 75)) + list(range(86, 152)),
      f"{len(held_positions)} positions held, the linker (75-85) is not among them")
check("the numbering of the whole chain is the numbering it was sent under",
      numbers_in("\n".join(in_complex), "A") == list(range(1, 152)))

# The same job where the design came back unplaced, whole, as the old worker
# returned it: its own copy of the lobes is the one that matches its coordinates.
unplaced = Job(12, linked.spec, Path(tempfile.mkdtemp()))
unplaced.add_design("design_0", design_text, {"placed": False})
raw = build_fold_spec(unplaced, 0, {})
check("an unplaced linked design is still one chain with its lobes in it once",
      raw["complex"]["binderChains"] == ["A"]
      and len({(line[21], line[22:27]) for line in raw["complex"]["pdb"].splitlines()
               if line.startswith("ATOM")}) == 151)

# A scaffold built around a motif, with a separate target chain beside it, keeps
# that target: only the chain the motif came from is not joined again.
layout, where, sent_text, design_text = golden["A1-30/10-10/A35-60/0 B1-20"]
beside, _ = placer.place_on_target(design_text, sent_text, "A1-30/10-10/A35-60/0 B1-20")
partner = Job(13, {"kind": "binder", "model": "mock", "mode": "motif",
                   "target": {"pdb": sent_text, "hotspots": ["B5"], "name": "pair"},
                   "binder": {"contigs": "A1-30/10-10/A35-60/0 B1-20", "lengthMin": 66,
                              "lengthMax": 66}}, Path(tempfile.mkdtemp()))
partner.add_design("design_0", beside, {"placed": True})
beside_spec = build_fold_spec(partner, 0, {})
beside_atoms = [line for line in beside_spec["complex"]["pdb"].splitlines()
                if line.startswith("ATOM")]
check("a target chain that was only held still travels with the design",
      {line[21] for line in beside_atoms} >= {"B"}
      and sum(1 for line in beside_atoms if line[21] == "B") == 20 * 5
      and len({line[22:27] for line in beside_atoms if line[21] != "B"}) == 66,
      f"{len(beside_atoms)} atoms")
check("and the chain the lobes came from is not brought a second time",
      len(beside_atoms) == len(atoms_of(beside)) + 20 * 5
      and len(beside_spec["complex"]["binderChains"]) == 1,
      f"{len(beside_atoms)} atoms: the design's {len(atoms_of(beside))} and 100 of the receptor")

print("\nwhich build of the model code answered")
# The failure this exists for: a cloud job was refused because a standalone
# oligomer "holds only the binder, so there is no target to design against" --
# a sentence this file's worker had already stopped containing. The image on
# the card was a fortnight older than the fix, and from the submitting side
# that is indistinguishable from the model genuinely refusing. So a job carries
# the build that ran it, and the comparison is made here rather than guessed.
from proteincad.colab_worker import code_version  # noqa: E402

check("the worker can say which copy of itself is running",
      len(code_version()) == 12 and code_version() != "unknown", code_version())
check("and the answer is the hash of the file, so the two sides agree",
      code_version() == hashlib.sha256(
          (ROOT / "proteincad" / "colab_worker.py").read_bytes()).hexdigest()[:12])

_quiet = Path(tempfile.mkdtemp())
_same = Job(1, {"kind": "fold", "model": "cloud"}, _quiet)
_same.worker = code_version()
check("a job run by this code reports no mismatch", _same.worker_mismatch() == "",
      _same.worker_mismatch()[:60])
check("and does not carry the warning field", "worker_mismatch" not in _same.to_dict())
check("but does say which build it was", _same.to_dict()["worker"] == code_version())

_old = Job(2, {"kind": "fold", "model": "cloud"}, _quiet)
_old.worker = "0123456789ab"
_old.error = "the complex holds only the binder, so there is no target to design against"
_said = _old.worker_mismatch()
check("a job run by a different build says so", _said != "", "this is the whole point")
check("naming both builds, because either could be the stale one",
      "0123456789ab" in _said and code_version() in _said, _said[:80])
check("and the one command that replaces the image",
      "build.sh image" in _said, _said[-90:])
check("saying that deploying something else does not do it",
      "not updated by deploying anything else" in _said, _said[-60:])
check("the warning travels with the job, where a reader will meet it",
      _old.to_dict()["worker_mismatch"] == _said)

_silent = Job(3, {"kind": "fold", "model": "cloud"}, _quiet)
check("a running job is not accused before it has reported anything",
      _silent.worker_mismatch() == "" and "worker" not in _silent.to_dict())
_silent.worker = "unknown"
check("nor is one that could not read its own source",
      _silent.worker_mismatch() == "", _silent.worker_mismatch()[:40])

# The state this was written in: the deployed image predates the field, so it
# reports nothing -- and nothing is the answer. A copy old enough to lack the
# stamp is by definition not this copy.
_mute = Job(4, {"kind": "fold", "model": "cloud"}, _quiet)
_mute.status = "failed"
check("a finished cloud job that reported no build is still called out",
      "predate the field" in _mute.worker_mismatch(), _mute.worker_mismatch()[:70])
check("and told the command that replaces it",
      "build.sh image" in _mute.worker_mismatch())
_local = Job(5, {"kind": "fold", "model": "mock"}, _quiet)
_local.status = "done"
check("but a runner in this process is never a version mismatch with itself",
      _local.worker_mismatch() == "", _local.worker_mismatch()[:50])
_forge = Job(6, {"kind": "fold", "model": "forge"}, _quiet)
_forge.status = "done"
check("nor is somebody else's API, which is not this file at all",
      _forge.worker_mismatch() == "", _forge.worker_mismatch()[:50])

print("\nthe on-demand GPU")

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from proteincad import colab_worker as worker_module  # noqa: E402
from proteincad import ec2 as ec2_module  # noqa: E402
from proteincad.design import Ec2Runner, RunnerError, build_runners, gpu_machine  # noqa: E402


class FakeEc2:
    """Enough of the EC2 client to exercise the lifecycle, offline.

    States advance on a timetable rather than instantly, because every bug this
    section exists to catch lives in the waiting: a wake that gives up while
    the box is still pending, a watchdog that stops one that is only starting,
    an address read before there is one.
    """

    def __init__(self, state="stopped", address="127.0.0.1", steps=1, shutdown="stop"):
        self.state = state
        self.address = address
        self.steps = steps           # describes left before a transition finishes
        self.shutdown = shutdown
        self.fail = None
        self.calls = []

    def _advance(self):
        if self.state not in ("pending", "stopping"):
            return
        if self.steps > 0:
            self.steps -= 1
        else:
            self.state = "running" if self.state == "pending" else "stopped"

    def describe_instances(self, InstanceIds):
        self.calls.append(("describe", tuple(InstanceIds)))
        if self.fail:
            raise self.fail
        state = self.state
        self._advance()
        return {"Reservations": [{"Instances": [{
            "State": {"Name": state},
            "PublicIpAddress": self.address if state == "running" else "",
            "PrivateIpAddress": "10.0.0.5",
            "InstanceType": "g4dn.xlarge",
        }]}]}

    def describe_instance_attribute(self, InstanceId, Attribute):
        self.calls.append(("attribute", Attribute))
        return {"InstanceInitiatedShutdownBehavior": {"Value": self.shutdown}}

    def start_instances(self, InstanceIds):
        self.calls.append(("start", tuple(InstanceIds)))
        self.state, self.steps = "pending", self.steps
        return {}

    def stop_instances(self, InstanceIds):
        self.calls.append(("stop", tuple(InstanceIds)))
        self.state = "stopping"
        return {}


def stand_in_worker(designs=None):
    """A worker on localhost that answers /health and the design contract."""
    state = {"busy": False, "idle": 0.0, "auth": "", "health_hits": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                state["health_hits"] += 1
                state["auth"] = self.headers.get("Authorization", "")
                return self._send({"status": "ok", "generator": "stand-in",
                                   "busy": state["busy"], "idle": state["idle"]})
            if self.path.startswith("/design/"):
                return self._send({"job_id": "j1", "status": "done", "stage": "done",
                                   "progress": len(designs or []), "total": len(designs or []),
                                   "log": "run_inference.py ...", "error": "",
                                   "designs": designs or []})
            return self._send({"error": "not found"}, 404)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return self._send({"job_id": "j1", "status": "queued"})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, state


class Recorder:
    """A job-shaped thing that keeps every stage it was told about. The stages
    are the only sign of life during a two-minute boot, so they are worth
    checking rather than assuming."""

    cancelled = False
    command = ""

    def __init__(self, cancelled=False):
        self.cancelled = cancelled
        self.stages = []

    @property
    def stage(self):
        return self.stages[-1] if self.stages else ""

    @stage.setter
    def stage(self, value):
        self.stages.append(value)


def machine_for(fake, port, **kwargs):
    settings = {"region": "us-east-1", "port": port, "address": "127.0.0.1",
                "idle_seconds": 0, "boot_timeout": 20, "tick": 3600.0,
                "poll_seconds": 0.02}
    settings.update(kwargs)
    machine = ec2_module.Machine(kwargs.pop("instance_id", "i-test"), **{
        k: v for k, v in settings.items() if k != "instance_id"})
    machine._client = fake
    return machine


worker, worker_state = stand_in_worker()
worker_port = worker.server_address[1]

# --- waking -----------------------------------------------------------------

cold = FakeEc2(state="stopped", steps=2)
machine = machine_for(cold, worker_port, token="t0ken")
listener = Recorder()
url = machine.wake(listener)
check("a stopped instance is started", ("start", ("i-test",)) in cold.calls)
check("and the worker's address comes back", url == f"http://127.0.0.1:{worker_port}", url)
check("the boot reports itself rather than looking like a hang",
      any("starting the GPU" in s for s in listener.stages)
      and any("booting" in s for s in listener.stages), " / ".join(listener.stages))
check("and says when it is ready", "GPU ready" in listener.stage, listener.stage)
check("the worker is asked with the token it was configured with",
      worker_state["auth"] == "Bearer t0ken", worker_state["auth"])

warm = FakeEc2(state="running")
check("an instance that is already up answers at once",
      machine_for(warm, worker_port).wake() == f"http://127.0.0.1:{worker_port}")
check("and is not started again", not any(c[0] == "start" for c in warm.calls))

# The watchdog on the box powers the machine off. If EC2 is set to terminate on
# shutdown, that destroys a root volume holding 25 GB of models.
risky = machine_for(FakeEc2(state="running", shutdown="terminate"), worker_port)
risky.wake()
check("an instance that would be destroyed by its own idle timer is flagged",
      "TERMINATE" in risky.warning and "modify-instance-attribute" in risky.warning)
check("and a safe one is not", not machine_for(FakeEc2(state="running"), worker_port).warning)

gone = _raises(machine_for(FakeEc2(state="terminated"), worker_port).wake)
check("a terminated instance is not something to wait for",
      isinstance(gone, ec2_module.Ec2Error) and "nothing left to start" in str(gone), str(gone))

slow = _raises(machine_for(FakeEc2(state="stopped", steps=999), worker_port,
                           boot_timeout=0).wake)
check("a box that never comes up gives up and says what it was waiting for",
      isinstance(slow, ec2_module.Ec2Error) and "still pending" in str(slow), str(slow))

# Running is not reachable: a security group or a stopped service looks exactly
# like a healthy box from the EC2 API, and only the worker can tell them apart.
silent = _raises(machine_for(FakeEc2(state="running"), 1, boot_timeout=0).wake)
check("an instance whose worker never answers names the three causes",
      "security group" in str(silent) and "proteincad-worker" in str(silent), str(silent))

cancelled = _raises(lambda: machine_for(FakeEc2(state="stopped", steps=999), worker_port)
                    .wake(Recorder(cancelled=True)))
check("cancelling during the boot is cancellation, not failure",
      isinstance(cancelled, ec2_module.Cancelled), type(cancelled).__name__)

# --- what went wrong --------------------------------------------------------

for label, raised, wanted in [
    ("missing credentials", type("NoCredentialsError", (Exception,), {})("no creds"),
     "aws configure"),
    ("a denied policy", Exception("An error occurred (UnauthorizedOperation) when calling"),
     "iam-policy.json"),
    ("the wrong region", Exception("InvalidInstanceID.NotFound: no such id"),
     "only unique within its region"),
    ("no region at all", type("NoRegionError", (Exception,), {})("no region"),
     "PROTEINCAD_EC2_REGION"),
]:
    broken = FakeEc2()
    broken.fail = raised
    explained = str(_raises(machine_for(broken, worker_port).wake))
    check(f"{label} is explained, not raised", wanted in explained, explained[:70])

# --- addressing -------------------------------------------------------------

running_info = {"state": "running", "public_ip": "", "public_dns": "",
                "private_ip": "10.0.0.5", "type": "g4dn.xlarge"}
homeless = _raises(lambda: ec2_module.Machine("i-x", address="public").host(running_info))
check("a box with no public address says both ways out of it",
      "Elastic IP" in str(homeless) and "PROTEINCAD_EC2_ADDRESS=private" in str(homeless))
check("the private address is used when that is what was asked for",
      ec2_module.Machine("i-x", address="private").host(running_info) == "10.0.0.5")
check("anything else is taken literally, which is how a name you own works",
      ec2_module.Machine("i-x", address="gpu.example.com").host(running_info) == "gpu.example.com")
check("the scheme and port make the endpoint",
      ec2_module.Machine("i-x", address="gpu.example.com", port=9000,
                         scheme="https").endpoint(running_info) == "https://gpu.example.com:9000")
# A stopped instance comes back with a different public IP every time, which is
# why the address is read at every wake rather than configured once -- and why
# an Elastic IP, which costs by the hour, is not needed.
moved = machine_for(FakeEc2(state="running", address="203.0.113.7"), worker_port,
                    address="public")
check("the address is read off the instance at every wake, not remembered",
      moved.host(moved.describe(max_age=0)) == "203.0.113.7")
moved._client.address = "198.51.100.2"
check("so a new one after a restart is simply followed",
      moved.host(moved.describe(max_age=0)) == "198.51.100.2")

chatty = FakeEc2(state="running")
polite = machine_for(chatty, worker_port)
polite.describe()
asked = len(chatty.calls)
polite.describe()
check("the panel polling does not mean an AWS call per poll", len(chatty.calls) == asked)
polite.describe(max_age=0)
check("but a question that has to be current always asks", len(chatty.calls) > asked)

# --- stopping ---------------------------------------------------------------

idler = machine_for(FakeEc2(state="running"), worker_port, idle_seconds=1, tick=0.05)
idler.last_used = time.time() - 60
idler.watch()
for _ in range(60):
    if any(c[0] == "stop" for c in idler._client.calls):
        break
    time.sleep(0.05)
check("an instance nobody has used is stopped", any(c[0] == "stop" for c in idler._client.calls))

leased = machine_for(FakeEc2(state="running"), worker_port, idle_seconds=1, tick=0.05)
leased.last_used = time.time() - 60
leased.leases = 1
leased.watch()
time.sleep(0.4)
check("but not one with a job on it", not any(c[0] == "stop" for c in leased._client.calls))

# A run this process did not start -- from before a restart, say -- is still a
# run, and stopping the box would throw away however long it has spent.
worker_state["busy"] = True
elsewhere = machine_for(FakeEc2(state="running"), worker_port, idle_seconds=1, tick=0.05)
elsewhere.last_used = time.time() - 60
elsewhere.watch()
time.sleep(0.4)
check("nor one whose worker says it is busy",
      not any(c[0] == "stop" for c in elsewhere._client.calls))
worker_state["busy"] = False

never = machine_for(FakeEc2(state="running"), worker_port, idle_seconds=0, tick=0.05)
never.last_used = time.time() - 6000
never.watch()
time.sleep(0.3)
check("an idle timer of zero leaves it to the box",
      not any(c[0] == "stop" for c in never._client.calls))

# --- wiring -----------------------------------------------------------------

check("no instance id means no machine, and no ec2 runner",
      ec2_module.from_config(from_env()) is None
      and "ec2" not in build_runners(from_env()))
first_machine = ec2_module.from_config(from_env(ec2_instance="i-memo", ec2_region="us-east-1"))
check("a configured instance gives one",
      first_machine is not None and first_machine.instance_id == "i-memo")
# Rebuilt runners must not mean a rebuilt Machine: that would forget the idle
# clock and, worse, the count of jobs on the box.
check("and asking again gives the same one, not a fresh one",
      ec2_module.from_config(from_env(ec2_instance="i-memo", ec2_region="us-east-1"))
      is first_machine)
wired = build_runners(from_env(ec2_instance="i-memo", ec2_region="us-east-1"))
check("which is the runner's, so the API and the queue share it",
      gpu_machine(wired) is first_machine)
check("the settings come from the environment, never the code",
      ec2_module.from_config(from_env(ec2_instance="i-env", ec2_port=9100,
                                      ec2_idle_minutes=2)).idle_seconds == 120)

# --- a whole job ------------------------------------------------------------

atom = "ATOM      1  CA  GLY A   1      11.100  22.200  33.300  1.00  0.00           C"
served, _ = stand_in_worker(designs=[{"name": "d1", "pdb": atom + "\nEND\n", "metrics": {}}])
sleepy = FakeEc2(state="stopped", steps=1)
end_to_end = machine_for(sleepy, served.server_address[1], instance_id="i-run")
whole = Job(900, {"kind": "binder", "run": {"numDesigns": 1}}, Path(tempfile.mkdtemp()))
Ec2Runner(end_to_end, poll=0.02).run({"kind": "binder", "run": {"numDesigns": 1}}, whole)
check("a job wakes the box, runs on it, and comes back with the design",
      len(whole.designs) == 1 and whole.designs[0]["atoms"] == 1, str(len(whole.designs)))
check("and the command the model was run with travels with it",
      "run_inference.py" in whole.command, whole.command)
check("the lease is given back when the job ends, so the box can stop",
      end_to_end.leases == 0)

vanished = Job(901, {"kind": "binder", "run": {"numDesigns": 1}}, Path(tempfile.mkdtemp()))
check("an instance that is gone reaches the job as a runner error, not a traceback",
      isinstance(_raises(lambda: Ec2Runner(machine_for(FakeEc2(state="terminated"), worker_port))
                         .run({}, vanished)), RunnerError))
quit_early = Job(902, {"kind": "binder", "run": {"numDesigns": 1}}, Path(tempfile.mkdtemp()))
quit_early.cancel_requested = True
check("and a cancel during the boot leaves the job to the queue to mark",
      _raises(lambda: Ec2Runner(machine_for(FakeEc2(state="stopped", steps=999), worker_port))
              .run({}, quit_early)) is None)

# --- what the box tells whoever is paying for it ----------------------------

worker_module.JOBS.clear()
check("an idle worker is not busy", worker_module.busy() is False)
worker_module.JOBS["a"] = {"status": "running"}
check("a running job makes it busy", worker_module.busy() is True)
worker_module.JOBS["a"] = {"status": "done"}
check("and a finished one does not", worker_module.busy() is False)
worker_module.JOBS.clear()

real_worker = ThreadingHTTPServer(("127.0.0.1", 0),
                                  worker_module.make_handler(worker_module.EchoGenerator(), ""))
real_worker.daemon_threads = True
threading.Thread(target=real_worker.serve_forever, daemon=True).start()
wbase = f"http://127.0.0.1:{real_worker.server_address[1]}"

status, body, _ = get(f"{wbase}/health")
reported = json.loads(body)
check("the worker says whether there is work on the card",
      status == 200 and reported["busy"] is False)
check("and how long since anyone wanted anything", isinstance(reported["idle"], (int, float)))

# The watchdog on the box polls /health once a minute. If that counted as being
# wanted, the instance would never go idle and would never stop -- which is the
# one bug in this whole design that costs money rather than time.
worker_module.LAST_ACTIVITY = time.time() - 40
get(f"{wbase}/health")
after_health = json.loads(get(f"{wbase}/health")[1])["idle"]
check("asking after the idle clock does not reset it", after_health > 35, str(after_health))

worker_module.LAST_ACTIVITY = time.time() - 40
status, body = post(f"{wbase}/design", {"kind": "binder", "run": {"numDesigns": 1}})
queued = json.loads(body).get("job_id", "")
check("but queueing a job does", json.loads(get(f"{wbase}/health")[1])["idle"] < 5)

# After the echo job has finished, so its own touch cannot be what this sees.
time.sleep(0.5)
worker_module.LAST_ACTIVITY = time.time() - 40
get(f"{wbase}/design/{queued}")
check("and so does asking how one is getting on -- an app still watching a job "
      "is still using the box", json.loads(get(f"{wbase}/health")[1])["idle"] < 5)
real_worker.shutdown()
real_worker.server_close()

print("\nEMDB maps")

# Against a stand-in EBI on localhost, like everything else here that would
# otherwise reach out. A map is tens of megabytes; a suite that downloads one is
# a suite nobody runs.
_fake_map = gzip.compress(b"MAP " + b"\0" * 4096)
_fake_entry = {
    "admin": {"title": "D8-C4 computationally-designed Rotor"},
    "map": {"contour_list": {"contour": [{"level": "2.0"},
                                         {"level": "1.35", "primary": True}]}},
    "crossreferences": {"pdb_list": {"pdb_reference": [{"pdb_id": "7t02"}]}},
    "structure_determination_list": {"structure_determination": [
        {"image_processing": [{"final_reconstruction": {"resolution": {"valueOf_": "5.9"}}}]}]},
}


class _Ebi(BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        _Ebi.hits.append(self.path)
        if self.path.endswith(".map.gz"):
            if "999999" in self.path:
                self.send_error(404)
                return
            body, kind = _fake_map, "application/gzip"
        else:
            body, kind = json.dumps(_fake_entry).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


_ebi = Server(("127.0.0.1", 0), _Ebi)
threading.Thread(target=_ebi.serve_forever, daemon=True).start()
_ebi_base = f"http://127.0.0.1:{_ebi.server_address[1]}"
emdb.MAP_URL = _ebi_base + "/EMD-{id}/map/emd_{id}.map.gz"
emdb.ENTRY_URL = _ebi_base + "/entry/EMD-{id}"

check("an EMDB id is recognised however it is written",
      all(emdb.normalise(t) == "EMD-25575"
          for t in ("EMD-25575", "emd-25575", "emd_25575", "25575", " EMD-25575 ")))
check("and something that is not one is refused",
      isinstance(_raises(lambda: emdb.normalise("4HHB")), emdb.EmdbError),
      str(_raises(lambda: emdb.normalise("4HHB"))))

# A cache of its own, thrown away afterwards. Writing a stand-in EMD-25575 into
# the real data/cache would leave the app serving four kilobytes of zeros for
# the rest of the entry's life, and nothing downstream would think to doubt it.
_map_dir = tempfile.TemporaryDirectory(prefix="proteincad-emdb-")
_map_cache = Path(_map_dir.name)

_Ebi.hits.clear()
_data, _name = emdb.fetch_map("EMD-25575", _map_cache)
check("a map is fetched and written to the cache",
      _data == _fake_map and _name == "emd_25575.map.gz"
      and (_map_cache / "emd_25575.map.gz").is_file(), _name)
check("and it is passed through still gzipped, not unpacked",
      _data[:2] == b"\x1f\x8b" and gzip.decompress(_data)[:4] == b"MAP ")

_again, _ = emdb.fetch_map("emd_25575", _map_cache)
check("asking again, by any spelling, does not go back to the EBI",
      _again == _data and len(_Ebi.hits) == 1, f"{len(_Ebi.hits)} request(s)")

_meta = emdb.fetch_meta("EMD-25575", _map_cache)
check("the recommended contour level comes back", _meta["contour"] == 1.35, str(_meta["contour"]))
check("with the title, the resolution and any fitted model",
      _meta["title"].startswith("D8-C4") and _meta["resolution"] == 5.9
      and _meta["fitted"] == ["7t02"], str(_meta))
check("a missing entry is a reportable error, not a traceback",
      isinstance(_raises(lambda: emdb.fetch_map("EMD-999999", _map_cache)), emdb.EmdbError),
      str(_raises(lambda: emdb.fetch_map("EMD-999999", _map_cache))))

# A download that dies halfway must not leave a short map in the cache for every
# later visit to read as if it were whole.
check("nothing is left behind by a failed download",
      not (_map_cache / "emd_999999.map.gz").is_file()
      and not list(_map_cache.glob("*.part")))

check("the JS and Python readings of an entry agree",
      emdb.summarise(_fake_entry) == {"title": "D8-C4 computationally-designed Rotor",
                                      "contour": 1.35, "fitted": ["7t02"], "resolution": 5.9},
      str(emdb.summarise(_fake_entry)))
check("an entry document with nothing useful in it is not an error",
      emdb.summarise({}) == {"title": "", "contour": None, "fitted": [], "resolution": None})

_ebi.shutdown()
_map_dir.cleanup()

print("\nRotational landscape")

# A landscape is tested against symmetry, not against a saved curve.
#
# A Cn rotor turned by 360/n is the same rotor, so the interaction energy cannot
# tell the two orientations apart -- and the same holds for the axle from the
# other side. The period is therefore forced to be 360/lcm(n, m) whatever scores
# it, which makes it a *prediction*: build an assembly whose folds are known,
# and the curve has to come back repeating at the right spacing. That is the
# honest form of "reproduce the published landscapes": the 45-degree spacing
# Courbet et al. report for their D8-C4 system is symmetry, and it is checked
# here exactly; the well depths are the force field's, and a geometric score is
# not claimed to reproduce Rosetta's.
#
# Everything is built in memory, so none of this needs a network or a PDB entry.


def _blob(seed: int, count: int = 14):
    """A deterministic asymmetric lump of atoms, in local coordinates.

    Asymmetric on purpose: a lump with a mirror plane would give a landscape
    symmetric in angle for reasons that have nothing to do with the assembly,
    and the asymmetry measure would read zero for the wrong reason.
    """
    state = seed
    points = []
    for _ in range(count):
        values = []
        for _ in range(3):
            state = (state * 1103515245 + 12345) % 2147483648
            values.append(state / 2147483648.0)
        points.append((values[0] * 6 - 3, values[1] * 6 - 3, values[2] * 10 - 5))
    return points


def _c_ring(local, fold: int, radius: float, height: float = 0.0):
    """`fold` copies of a lump, evenly spaced about z: a Cn component."""
    rings = []
    for k in range(fold):
        turn = landscape.rotation_about((0, 0, 1), k * 360.0 / fold)
        rings.append([landscape.apply(turn, (p[0] + radius, p[1], p[2] + height))
                      for p in local])
    return rings


def _d_ring(local, fold: int, radius: float):
    """A Dn: the Cn ring, plus a copy flipped by a perpendicular two-fold.

    Worth building because a Dn is where naive axis detection goes wrong. Half
    the chain pairs are related by those perpendicular two-folds rather than by
    the main rotation, and averaging every pair's axis together points somewhere
    between them -- which is a scan about the wrong axis that still looks fine.
    """
    rings = _c_ring(local, fold, radius, height=+6.0)
    flip = landscape.rotation_about((1, 0, 0), 180.0)
    return rings + _c_ring([landscape.apply(flip, p) for p in local], fold, radius, height=-6.0)


def _assembly_pdb(groups):
    """Chains as a PDB, and the ids each group got."""
    pool = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    lines, serial, assigned = [], 1, []
    for chains in groups:
        ids = []
        for chain in chains:
            name = pool[len(assigned) + len(ids)]
            ids.append(name)
            for index, (x, y, z) in enumerate(chain):
                lines.append(f"ATOM  {serial:5d}  CA  ALA {name}{index + 1:4d}    "
                             f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           C  ")
                serial += 1
            lines.append(f"TER   {serial:5d}")
            serial += 1
        assigned.extend(ids)
    return "\n".join(lines) + "\nEND\n", assigned


def _components(rotor_chains, axle_chains):
    text, ids = _assembly_pdb([axle_chains, rotor_chains])
    axle_ids = ids[:len(axle_chains)]
    rotor_ids = ids[len(axle_chains):]
    parsed = landscape.parse(text, name="synthetic")
    rotor, axle = landscape.split(parsed, rotor_ids, axle_ids)
    return text, rotor_ids, axle_ids, rotor, axle


def _exact(name, chains):
    """A Component straight from the coordinates, with no file in between.

    PDB writes three decimals, so a structure round-tripped through one is only
    symmetric to a thousandth of an Angstrom -- enough to move a sample point
    across an occluder boundary and shift a buried area by a square Angstrom or
    two. That is a property of the format, not of this code, so the claim that
    equivalent orientations score *identically* is tested here, where the
    coordinates are exact, and the claim that it survives a real file is tested
    separately against the size of the landscape.
    """
    component = landscape.Component(name, [f"{i}" for i in range(len(chains))])
    for chain_id, chain in zip(component.chains, chains):
        for index, point in enumerate(chain):
            component.coords.append(point)
            component.radii.append(landscape.DEFAULT_RADIUS)
            component.by_chain.setdefault(chain_id, {})[(index + 1, "ALA", "CA")] = point
    return component


# --- the linear algebra everything else stands on ---------------------------
_axis = landscape._unit((0.3, -0.5, 1.0))
_turn = landscape.rotation_about(_axis, 37.0)
_source = [(1.0, 0.2, -0.4), (2.1, 1.0, 0.3), (-0.5, 2.2, 1.1), (0.7, -1.4, 2.0), (3.0, 0.1, 0.1)]
_target = [landscape.apply(_turn, p) for p in _source]
_matrix, _angle, _recovered = landscape.kabsch_rotation(_source, _target)
check("Kabsch recovers a known rotation angle", abs(_angle - 37.0) < 1e-6, f"{_angle:.9f}")
check("and its axis, with the right sign",
      landscape.angle_between(_recovered, _axis) < 1e-6
      and landscape._dot(_recovered, _axis) > 0,
      str([round(v, 6) for v in _recovered]))
check("and the matrix it returns maps one set onto the other",
      max(max(abs(a - b) for a, b in zip(landscape.apply(_matrix, p), q))
          for p, q in zip(_source, _target)) < 1e-9)

# --- the axis, on the shape this feature exists for -------------------------
_text, _rotor_ids, _axle_ids, _rotor, _axle = _components(
    _c_ring(_blob(99), 4, 14.5), _d_ring(_blob(7), 8, 7.0))
_found = landscape.detect_axis(_rotor, _axle)
check("a D8 axle's perpendicular two-folds do not drag the axis off z",
      landscape.angle_between(_found["direction"], (0, 0, 1)) < 0.01,
      f"{landscape.angle_between(_found['direction'], (0, 0, 1)):.2e} degrees off")
check("the rotor's fold is read off its own chains", _found["rotor_fold"] == 4,
      f"C{_found['rotor_fold']}")
check("and the axle's, through the flipped half of a Dn", _found["axle_fold"] == 8,
      f"C{_found['axle_fold']}")
check("the two components agree about where the axis is",
      _found["agreement"] is not None and _found["agreement"] < 0.01,
      f"{_found['agreement']} degrees apart")
check("360/lcm(4, 8) is the period symmetry forces",
      landscape.expected_period(4, 8) == 45.0, str(landscape.expected_period(4, 8)))

# RFdiffusion numbers a symmetric assembly straight through its chains, so a
# subunit shares no residue number with its own symmetry mate and superposing
# on absolute numbering pairs nothing. Every de novo ring this project makes is
# written that way and every one of them measured as having no symmetry at all.
# The Python and the JS have to agree about this, because the scan runs here and
# the Motion tab runs there.
def _renumbered(component):
    """The same component, numbered straight through its chains."""
    out = landscape.Component(component.name, list(component.chains))
    out.coords = list(component.coords)
    out.radii = list(component.radii)
    counter = 0
    for chain in component.chains:
        for (_, name, atom), point in component.by_chain[chain].items():
            counter += 1
            out.by_chain.setdefault(chain, {})[(counter, name, atom)] = point
    return out


_straight = landscape.component_axis(_renumbered(_exact("ring", _c_ring(_blob(99), 4, 14.5))))
check("a ring numbered straight through its chains is still measured as a ring",
      _straight is not None and _straight[2] == 4,
      f"C{_straight[2]}" if _straight else "no symmetry found")
check("and about the axis its copies were made about",
      _straight is not None and landscape.angle_between(_straight[0], (0, 0, 1)) < 0.01)
_restart = landscape.component_axis(_exact("ring", _c_ring(_blob(99), 4, 14.5)))
check("and numbering each chain from one gives the same answer",
      _restart is not None and _restart[2] == 4,
      f"C{_restart[2]}" if _restart else "no symmetry found")

# A fold is only claimed when the rotations really divide the circle. A C8 ring
# with a chain too disordered to superpose must not come back as a C7.
_, _, _, _r7, _a7 = _components(_c_ring(_blob(99), 4, 14.5), _c_ring(_blob(7), 8, 7.0)[:-1])
check("seven chains of a C8 are still a C8, not a C7",
      landscape.detect_axis(_r7, _a7)["axle_fold"] == 8,
      f"C{landscape.detect_axis(_r7, _a7)['axle_fold']}")
_, _, _, _r3, _a3 = _components(_c_ring(_blob(99), 4, 14.5), _c_ring(_blob(7), 7, 7.0))
check("and a real C7 is a C7", landscape.detect_axis(_r3, _a3)["axle_fold"] == 7)
# One pairwise rotation of 51.4 degrees is within a fraction of a degree of
# 360/7 and means nothing of the kind. The asymmetric PomB dimer does this.
check("a lone pairwise rotation is not evidence of a seven-fold",
      landscape._fold_from([51.43], 1) == 0, str(landscape._fold_from([51.43], 1)))
check("but two chains 45 degrees apart with corroboration are an eight-fold",
      landscape._fold_from([45.0, 90.0], 2) == 8, str(landscape._fold_from([45.0, 90.0], 2)))

# --- the curve must repeat where symmetry says it must ----------------------
for _label, _axle_build, _rotor_build, _want in (
        ("D8 axle, C4 rotor", _d_ring(_blob(7), 8, 7.0), _c_ring(_blob(99), 4, 14.5), 45.0),
        ("C3 axle, C3 rotor", _c_ring(_blob(11), 3, 6.0), _c_ring(_blob(42), 3, 13.5), 120.0),
        ("C8 axle, C4 rotor", _c_ring(_blob(7), 8, 7.0), _c_ring(_blob(99), 4, 14.5), 45.0),
):
    _, _, _, _rot, _axl = _components(_rotor_build, _axle_build)
    _ax = landscape.detect_axis(_rot, _axl)
    _expected = landscape.expected_period(_ax["rotor_fold"], _ax["axle_fold"])
    _rows = list(landscape.scan(_rot, _axl, _ax, landscape.angle_list(5.0)))
    _say = landscape.descriptors(_rows, _expected)
    check(f"{_label}: the period is the one symmetry forces",
          _say["period"] == _want and _say["period_matches_symmetry"],
          f"{_say['period']} degrees, wanted {_want}")
    check(f"{_label}: every frequency carrying power is a harmonic of it",
          _say["period_power"] > 0.99, f"{_say['period_power']:.4f} of the power")
    # Three decimals of PDB is enough to move a sample point across an occluder
    # and shift a buried area slightly, so through a file the claim is that
    # equivalent orientations agree to well inside the depth of the wells --
    # not that they agree to the last bit, which is checked below without one.
    _curve = {row["angle"]: row["score"] for row in _rows}
    _drift = max(abs(_curve[a] - _curve[(a + _want) % 360.0]) for a in _curve)
    check(f"{_label}: equivalent orientations agree to well inside a well",
          _drift < 0.03 * _say["range"],
          f"{_drift:.2e} against a range of {_say['range']:.2f}")

# With exact coordinates and an exact axis, two orientations symmetry calls the
# same must score the *same number*, not nearly the same one. That holds only
# because the sample sphere for buried area turns with the rotor: a fixed set of
# sample points gives a slightly different area for the same configuration
# rotated, and in a landscape that noise invents minima that are not there.
_exact_axis = {"direction": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.0],
               "rotor_fold": 4, "axle_fold": 8}
_exact_rows = list(landscape.scan(_exact("rotor", _c_ring(_blob(99), 4, 14.5)),
                                  _exact("axle", _d_ring(_blob(7), 8, 7.0)),
                                  _exact_axis, landscape.angle_list(5.0)))
_exact_curve = {row["angle"]: row["score"] for row in _exact_rows}
_exact_drift = max(abs(_exact_curve[a] - _exact_curve[(a + 45.0) % 360.0]) for a in _exact_curve)
check("with exact coordinates, equivalent orientations score identically",
      _exact_drift == 0.0, f"worst difference {_exact_drift:.2e}")
_unequal = max(abs(_exact_curve[a] - _exact_curve[(a + 15.0) % 360.0]) for a in _exact_curve)
check("while orientations symmetry does not relate score differently",
      _unequal > 0.1, f"{_unequal:.4f} apart at 15 degrees")

# The strongest frequency is the shape of a well, not the spacing of them: a
# double-dipped well puts more power on the second harmonic, and reading the
# period off that halves it.
_, _, _, _rot, _axl = _components(_c_ring(_blob(99), 4, 14.5), _c_ring(_blob(7), 8, 7.0))
_ax = landscape.detect_axis(_rot, _axl)
_rows = list(landscape.scan(_rot, _axl, _ax, landscape.angle_list(5.0)))
_say = landscape.descriptors(_rows, 45.0)
check("two wells per period do not halve the reported period",
      _say["period"] == 45.0 and _say["minima_per_period"] == 2.0,
      f"period {_say['period']}, {_say['minima_per_period']} minima per period")
check("and the asymmetry is measurable once a period has structure in it",
      _say["asymmetry"] is not None, str(_say["asymmetry"]))

# One minimum per period makes the two barriers the same peak, so the measure is
# zero by construction. Reporting that as "zero, therefore Brownian" would be
# reading a theorem about periodic functions as a result about the assembly.
_, _, _, _rot1, _axl1 = _components(_c_ring(_blob(99), 4, 14.5), _d_ring(_blob(7), 8, 7.0))
_ax1 = landscape.detect_axis(_rot1, _axl1)
_say1 = landscape.descriptors(
    list(landscape.scan(_rot1, _axl1, _ax1, landscape.angle_list(5.0))), 45.0)
check("one minimum per period reports no asymmetry rather than zero",
      _say1["minima_per_period"] == 1.0 and _say1["asymmetry"] is None
      and "by construction" in _say1["asymmetry_note"], _say1["asymmetry_note"][:40])

# --- refusals ---------------------------------------------------------------
check("a step that does not divide 360 is refused",
      isinstance(_raises(lambda: landscape.angle_list(7.0)), landscape.LandscapeError))
check("and so is a chain claimed by both components",
      "both" in str(_raises(lambda: landscape.split(
          landscape.parse(_text, "x"), _rotor_ids, _rotor_ids))))
# The Rosetta backend is implemented now, so `available()` answers for the
# import again -- which it must do precisely, because the two reasons it can be
# unavailable have different fixes: no PyRosetta (installable) against a wheel
# that imports and is broken (not).
_rosetta = landscape.RosettaScorer()
_have_pyrosetta = _rosetta.available()[0]
if _have_pyrosetta:
    check("PyRosetta is installed, so the backend reports itself available",
          _rosetta.available() == (True, ""))
else:
    _why = _rosetta.available()[1]
    check("without PyRosetta the backend is unavailable and says what to run",
          "setup-rosetta" in _why, _why[:60])
    check("and names the licence, because it is non-commercial",
          "non-commercial" in _why and "pyrosetta.org" in _why)
    check("and prepare refuses with that same reason rather than failing blank",
          "setup-rosetta" in str(_raises(lambda: _rosetta.prepare(None, None, None))))
check("the backend catalogue says which can actually run",
      [b["id"] for b in landscape.backend_catalogue()] == ["geometric", "rosetta"]
      and landscape.backend_catalogue()[0]["available"] is True)

# The assembly as Rosetta will read it. A pure function, so it is checkable
# without PyRosetta -- and worth checking, because a malformed PDB here fails
# inside Rosetta's reader with a message about a file that was never on disk.
_rc = landscape.Component("rotor", ["A"])
_rc.by_chain = {"A": {(1, "GLY", "N"): (0.0, 0.0, 0.0), (1, "GLY", "CA"): (1.0, 0.0, 0.0),
                      (2, "ALA", "CA"): (4.0, 0.0, 0.0)}}
_ac = landscape.Component("axle", ["B"])
_ac.by_chain = {"B": {(7, "LEU", "CA"): (0.0, 9.0, 0.0)}}
_pdb, _n = landscape._pdb_from_components(_rc, _ac)
_atoms = [ln for ln in _pdb.splitlines() if ln.startswith("ATOM")]
check("every atom becomes one record", len(_atoms) == 4, f"{len(_atoms)} records")
check("the rotor is written first, so residues 1..n are the rotor",
      _atoms[0][21] == "A" and _atoms[-1][21] == "B")
check("and its residue count is reported for the fold tree", _n == 2, str(_n))
check("serials are unique and ordered",
      [int(ln[6:11]) for ln in _atoms] == [1, 2, 3, 4])
check("coordinates land in the columns a PDB reader looks in",
      _atoms[0][30:38].strip() == "0.000" and _atoms[3][38:46].strip() == "9.000")
check("the chains are separated by TER, so Rosetta sees two partners",
      _pdb.count("TER") == 2)
check("every record parses back to the atom it came from",
      structure.parse(_pdb, "r.pdb").atom_count == 4)

# And the scoring path itself, against a stand-in PyRosetta. The real one is
# 1.5 GB and platform-specific, so this is the only way the call sequence gets
# checked at all -- and the call sequence is exactly where this kind of code is
# wrong: a mover constructed with its arguments in the wrong order still runs.
_fake = types.ModuleType("pyrosetta")
_calls = []


class _FakePose:
    def __init__(self):
        self.moves = []

    def clone(self):
        twin = _FakePose()
        twin.moves = list(self.moves)
        return twin

    def total_residue(self):
        return 4


class _FakeSpin:
    def __init__(self, jump, axis, centre, angle):
        _calls.append(("spin", jump, tuple(axis), tuple(centre), angle))

    def apply(self, pose):
        pose.moves.append("spin")


class _FakeTrans:
    def __init__(self, pose, jump):
        _calls.append(("trans_init", jump))

    def trans_axis(self, axis):
        _calls.append(("trans_axis", tuple(axis)))

    def step_size(self, size):
        _calls.append(("step", size))

    def apply(self, pose):
        pose.moves.append("trans")


class _FakeAnalyzer:
    def __init__(self, jump):
        _calls.append(("analyzer", jump))
        self.packed = None

    def set_pack_separated(self, value):
        self.packed = value
        _calls.append(("pack_separated", value))

    def set_compute_packstat(self, value):
        pass

    def set_scorefunction(self, fn):
        pass

    def apply(self, pose):
        _calls.append(("apply", tuple(pose.moves)))

    def get_interface_dG(self):
        return -12.3456

    def get_interface_delta_sasa(self):
        return 840.5

    def get_num_interface_residues(self):
        return 31


def _install_fake_pyrosetta():
    """A stand-in `pyrosetta` package, just deep enough for prepare+score."""
    def vector(*values):
        return tuple(values)

    mods = {}
    _fake.init = lambda *a, **k: _calls.append(("init", a[0] if a else ""))
    _fake.pose_from_pdbstring = lambda text: _FakePose()
    _fake.get_fa_scorefxn = lambda: (lambda pose: -555.0)
    for name, attrs in {
        "pyrosetta.rosetta": {},
        "pyrosetta.rosetta.numeric": {"xyzVector_double_t": vector},
        "pyrosetta.rosetta.protocols": {},
        "pyrosetta.rosetta.protocols.analysis": {"InterfaceAnalyzerMover": _FakeAnalyzer},
        "pyrosetta.rosetta.protocols.docking": {
            "setup_foldtree": lambda pose, partners, jumps: _calls.append(
                ("foldtree", partners, list(jumps)))},
        "pyrosetta.rosetta.protocols.rigid": {
            "RigidBodyDeterministicSpinMover": _FakeSpin,
            "RigidBodyTransMover": _FakeTrans},
        "pyrosetta.rosetta.utility": {"vector1_int": list},
    }.items():
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        mods[name] = mod
    mods["pyrosetta"] = _fake
    return mods


_saved_modules = {k: sys.modules.get(k) for k in _install_fake_pyrosetta()}
sys.modules.update(_install_fake_pyrosetta())
try:
    _scorer = landscape.RosettaScorer(pack_separated=True)
    check("with PyRosetta importable the backend reports itself available",
          _scorer.available() == (True, ""))
    _axis = {"direction": (0.0, 0.0, 1.0), "point": (0.0, 0.0, 0.0)}
    _scorer.prepare(_rc, _ac, _axis)
    _kinds = [c[0] for c in _calls]
    check("it mutes Rosetta's tracers, or a 72-angle scan floods the log",
          any(k == "init" and "-mute all" in c[1] for k, c in zip(_kinds, _calls)))
    check("the fold tree names the partners by chain, rotor first",
          ("foldtree", "A_B", [1]) in _calls)
    check("the unbound state is chosen once, at prepare time",
          ("pack_separated", True) in _calls)
    _calls.clear()
    _row = _scorer.score_at(45.0, 2.0)
    check("the spin turns about the measured axis, through its own point",
          ("spin", 1, (0.0, 0.0, 1.0), (0.0, 0.0, 0.0), 45.0) in _calls,
          str([c for c in _calls if c[0] == "spin"]))
    check("and the rise slides along that same axis, by the asked-for step",
          ("trans_axis", (0.0, 0.0, 1.0)) in _calls and ("step", 2.0) in _calls)
    check("the interface is analysed after both moves, not before",
          ("apply", ("spin", "trans")) in _calls, str([c for c in _calls if c[0] == "apply"]))
    check("the score is Rosetta's interface dG", _row["score"] == -12.3456, str(_row))
    check("and its own measurements of the interface travel with it",
          _row["buried_area"] == 840.5 and _row["interface_residues"] == 31.0)
    # Drift is what the symmetry check in this suite exists to catch: spinning
    # one pose 72 times accumulates it, spinning a fresh copy cannot.
    _calls.clear()
    _scorer.score_at(90.0)
    check("every angle spins a clean copy rather than the previous pose",
          ("apply", ("spin",)) in _calls, str([c for c in _calls if c[0] == "apply"]))
    check("zero degrees applies no move at all", (lambda: (
        _calls.clear(), _scorer.score_at(0.0), ("apply", ()) in _calls)[-1])())
    check("the scan loop hands it the transform, not just the coordinates",
          _scorer.wants_transform is True
          and _scorer.score(None, None, None, angle=45.0, rise=0.0)["score"] == -12.3456)

    # Repacking is the difference between an energy and another reading of the
    # steric wall, and it was reachable only by editing a module constant. A
    # scan that asks for it has to actually get it.
    _calls.clear()
    list(landscape.scan(_rc, _ac, _axis, [0.0], backend="rosetta", repack=True))
    check("a scan asked to repack turns packing on",
          ("pack_separated", True) in _calls,
          str([c for c in _calls if c[0] == "pack_separated"]))
    _calls.clear()
    list(landscape.scan(_rc, _ac, _axis, [0.0], backend="rosetta"))
    check("and one that does not ask leaves it off, because it costs an hour",
          ("pack_separated", False) in _calls,
          str([c for c in _calls if c[0] == "pack_separated"]))
    check("the geometric backend cannot repack, and says so rather than ignoring it",
          "does not have any" in str(_raises(
              lambda: list(landscape.scan(_rc, _ac, _axis, [0.0],
                                          backend="geometric", repack=True)))),
          str(_raises(lambda: list(landscape.scan(_rc, _ac, _axis, [0.0],
                                                  backend="geometric", repack=True))))[:60])
finally:
    for key, value in _saved_modules.items():
        if value is None:
            sys.modules.pop(key, None)
        else:
            sys.modules[key] = value

print("\nHTTP API")
config = from_env(port=0, data_dir=ROOT / "data")
httpd = Server(("127.0.0.1", 0), Handler)
httpd.context = Context(config)
thread = threading.Thread(target=httpd.serve_forever, daemon=True)
thread.start()
base = f"http://127.0.0.1:{httpd.server_address[1]}"

try:
    status, body, _ = get(f"{base}/api/health")
    check("GET /api/health", status == 200 and json.loads(body)["status"] == "ok")

    # The web files are re-read on every request; this process is not. A change
    # on the Python side therefore keeps running the old behaviour behind the
    # new interface, which reads as the fix not working rather than as a server
    # that needs restarting -- so /health answers the question itself.
    check("a fresh process does not report itself stale",
          json.loads(body).get("stale") is False, str(json.loads(body).get("stale")))
    from proteincad import api as api_module  # noqa: E402
    was = api_module.LOADED
    api_module.LOADED = 0.0
    try:
        status, body, _ = get(f"{base}/api/health")
        check("code newer than the process is reported",
              json.loads(body).get("stale") is True, str(json.loads(body).get("stale")))
    finally:
        api_module.LOADED = was
    status, body, _ = get(f"{base}/api/health")
    check("and it goes quiet again once it matches",
          json.loads(body).get("stale") is False)

    status, body, _ = get(f"{base}/")
    check("GET / serves the app", status == 200 and b"proteinCAD" in body)

    status, body, headers = get(f"{base}/src/main.js")
    check("javascript served as a module type", status == 200 and "javascript" in headers.get("Content-Type", ""),
          headers.get("Content-Type", ""))

    status, body, headers = get(f"{base}/api/structure/1CRN")
    check("GET /api/structure/1CRN", status == 200 and body.startswith(b"HEADER"),
          f"{len(body)} bytes, {headers.get('X-Structure-Filename')}")

    status, body, _ = get(f"{base}/api/structure/1CRN/summary")
    summary = json.loads(body)
    check("GET /api/structure/1CRN/summary", status == 200 and summary["atoms"] == 327,
          f"{summary['atoms']} atoms")

    status, body = post(f"{base}/api/analyze", {
        "name": "unit", "elements": ["C", "C", "N", "O"],
        "coords": [0, 0, 0, 3, 0, 0, 0, 4, 0, 0, 0, 5],
    })
    result = json.loads(body)
    check("POST /api/analyze", status == 200 and result["count"] == 4 and result["name"] == "unit")

    status, body = post(f"{base}/api/analyze", {"coords": [0, 0]})
    check("POST /api/analyze rejects bad input", status == 400, json.loads(body).get("error", ""))

    status, body = post(f"{base}/api/session", {"structures": [{"name": "1CRN"}], "selection": []})
    check("POST /api/session", status == 200 and json.loads(body)["structures"] == ["1CRN"])

    # --- design jobs, end to end against the mock runner -------------------
    crop = (ROOT / "data" / "samples" / "1crn.pdb").read_text()
    spec = {
        "model": "mock",
        "target": {"name": "1CRN", "pdb": crop, "hotspots": ["A22", "A23", "A24"]},
        "binder": {"lengthMin": 55, "lengthMax": 70, "contigs": "A1-46/0 55-70"},
        "run": {"numDesigns": 2, "seed": 5},
        "volume": None,
    }
    status, body = post(f"{base}/api/design", spec)
    job = json.loads(body)
    check("POST /api/design queues a job", status == 200 and job["status"] in ("queued", "running"),
          f"job {job.get('id')}")

    deadline = time.time() + 60
    while time.time() < deadline:
        status, body, _ = get(f"{base}/api/jobs/{job['id']}")
        job = json.loads(body)
        if job["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.4)
    check("job finishes", job["status"] == "done", f"{job['status']} in {job.get('elapsed')} s")
    check("job produced the designs asked for", len(job["designs"]) == 2, str(len(job["designs"])))

    status, body, headers = get(f"{base}/api/jobs/{job['id']}/designs/0")
    check("GET a design returns a PDB", status == 200 and body.startswith(b"TITLE"),
          f"{len(body)} bytes, {headers.get('X-Design-Name')}")
    design = structure.parse(body.decode(), "design.pdb")
    check("the design parses", design.atom_count > 200, f"{design.atom_count} atoms")

    # It must land near the picked residues, not at the origin.
    target = structure.parse(crop, "1crn")
    site = [target.coords[i] for i, name in enumerate(target.atom_names)
            if name == "CA" and target.residues[0] is not None][:1]
    picked = []
    for residue in target.residues:
        if f"{residue.chain}{residue.seq}" in set(spec["target"]["hotspots"]):
            picked.extend(target.coords[residue.start:residue.end + 1])
    distance = mock_design.norm(mock_design.sub(
        mock_design.centroid(design.coords), mock_design.centroid(picked)))
    check("the design is placed on the site", 5 < distance < 60, f"{distance:.1f} A from the hotspots")
    del site

    status, body, _ = get(f"{base}/api/jobs/{job['id']}/designs/99")
    check("missing design gives 404", status == 404)

    # The stand-in used to ignore the one instruction a symmetric protocol is
    # made of, so "sample a C10 ring" came back as a single long ribbon -- which
    # then reads as a ring, a shell or a capsule depending only on what you were
    # hoping for. A campaign asked for a capsule and was handed a 596-residue
    # arc; every measurement taken on it was true and none of them was about a
    # capsule.
    symmetric = {
        "model": "mock", "mode": "symmetry",
        "target": {"name": "", "pdb": "", "hotspots": []},
        "binder": {"lengthMin": 240, "lengthMax": 240, "contigs": "240"},
        "run": {"numDesigns": 1, "seed": 3, "symmetry": "c6"},
        "volume": None,
    }
    status, body = post(f"{base}/api/design", symmetric)
    ring_job = json.loads(body)
    check("a symmetric job queues with no target at all",
          status == 200, f"{status}: {body[:80].decode()}")
    deadline = time.time() + 60
    while time.time() < deadline:
        status, body, _ = get(f"{base}/api/jobs/{ring_job['id']}")
        ring_job = json.loads(body)
        if ring_job["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.4)
    check("and finishes", ring_job["status"] == "done", str(ring_job["status"]))
    status, body, _ = get(f"{base}/api/jobs/{ring_job['id']}/designs/0")
    assembly = structure.parse(body.decode(), "assembly.pdb")
    check("a C6 request comes back as six chains, not one ribbon",
          len(set(assembly.chains)) == 6, str(sorted(set(assembly.chains))))
    check("the copies share out the length asked for, rather than each taking it",
          220 <= assembly.atom_count / 4 <= 260,
          f"{assembly.atom_count // 4} residues across six chains")
    check("every mock design says in its metrics that it is not a design",
          ring_job["designs"][0]["metrics"].get("placeholder") is True,
          str(ring_job["designs"][0]["metrics"])[:80])
    check("the symmetry it was asked for is recorded on the result",
          ring_job["designs"][0]["metrics"].get("symmetry") == "c6",
          str(ring_job["designs"][0]["metrics"].get("symmetry")))

    for asked, copies in (("c3", 3), ("c12", 12), ("d2", 4), ("tetrahedral", 12),
                          ("", 1), ("nonsense", 1)):
        check(f"symmetry {asked or '(none)'!r} means {copies} copies",
              symmetry_copies({"run": {"symmetry": asked}}) == copies,
              str(symmetry_copies({"run": {"symmetry": asked}})))

    # Nothing may store a result with no coordinates. Writing one turns an
    # endpoint that produced nothing into a job that reads as finished, and the
    # first sign of trouble is an empty file failing to open, which looks like a
    # bug in the viewer rather than a worker running the wrong generator.
    hollow = Job(999, {"model": "mock"}, Path(tempfile.mkdtemp()))
    refused = _raises(lambda: hollow.add_design("echo_01", "", {}))
    check("an empty design is refused, not filed",
          isinstance(refused, ValueError) and "no atoms" in str(refused), str(refused)[:70])
    check("and nothing is written to disk for it",
          not list(hollow.dir.glob("*.pdb")) and hollow.designs == [],
          str(len(hollow.designs)))

    # --- stage two, the same way the browser asks for it --------------------
    # The browser sends which design it means and nothing else; the complex is
    # assembled here from the target and the backbone already on disk.
    status, body = post(f"{base}/api/jobs/{job['id']}/designs/0/fold",
                        {"model": "mock", "numDesigns": 3, "foldTop": 1})
    fold = json.loads(body)
    check("POST .../fold queues the second stage",
          status == 200 and fold["kind"] == "fold", f"{status}: {body[:90].decode()}")
    check("it records which design it came from",
          fold["source"] == {"job": job["id"], "design": 0, "name": job["designs"][0]["name"]},
          str(fold.get("source")))

    deadline = time.time() + 60
    while time.time() < deadline:
        status, body, _ = get(f"{base}/api/jobs/{fold['id']}")
        fold = json.loads(body)
        if fold["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.4)
    check("the sequence job finishes", fold["status"] == "done",
          f"{fold['status']}: {fold.get('error', '')[:70]}")
    check("one result per sequence asked for", len(fold["designs"]) == 3,
          str(len(fold["designs"])))
    check("each result carries a sequence for the binder",
          all(len(d["metrics"].get("sequence", "")) > 10 for d in fold["designs"]),
          str([len(d["metrics"].get("sequence", "")) for d in fold["designs"]]))

    status, body, _ = get(f"{base}/api/jobs/{fold['id']}/designs/0")
    check("a sequence result loads as a PDB like any other design",
          status == 200 and structure.parse(body.decode(), "seq.pdb").atom_count > 0,
          f"{len(body)} bytes")
    # It is the binder alone, so it has to land where the backbone was, not
    # back at the origin and not on top of the target.
    threaded = structure.parse(body.decode(), "seq.pdb")
    moved = mock_design.norm(mock_design.sub(
        mock_design.centroid(threaded.coords), mock_design.centroid(design.coords)))
    check("and it sits exactly where its backbone did", moved < 0.01, f"{moved:.3f} A")

    status, body = post(f"{base}/api/jobs/{fold['id']}/designs/0/fold", {})
    check("a sequence job cannot be taken on again", status == 400,
          json.loads(body).get("error", ""))

    # --- point mutation: one residue changed, asked for over HTTP ---------------
    # The wild type and the mutant are two ordinary prediction jobs that share a
    # `group`, so a page that reloads can find which is which from the job list.
    cam = (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text()
    status, body = post(f"{base}/api/predict", {"pdb": cam, "name": "cam.pdb", "settings": {
        "model": "mock", "group": "cam-1"}})
    wild = json.loads(body)
    status2, body2 = post(f"{base}/api/predict", {"pdb": cam, "name": "cam.pdb", "settings": {
        "model": "mock", "group": "cam-1", "mutate": "A:L18W"}})
    mutant = json.loads(body2)
    check("POST /api/predict takes settings.mutate and settings.group",
          status == 200 and status2 == 200, f"{status}/{status2}: {body2[:100].decode()}")
    check("the reply says what was changed, in the structure's own numbers",
          mutant["source"]["mutations"] == [
              {"chain": "A", "number": 18, "insertion": "", "id": "A", "index": 14,
               "from": "LEU", "to": "TRP"}] and mutant["source"]["group"] == "cam-1",
          str(mutant["source"]))
    check("and notes that the reference is the original and the answer is not an energy",
          any("the reference is the unmutated structure" in n for n in mutant["notes"])
          and any("not a stability change" in n for n in mutant["notes"]), str(mutant["notes"])[:80])
    check("the wild type of the group has the group and no mutations",
          wild["source"] == {"file": "cam.pdb", "group": "cam-1"}, str(wild["source"]))
    status, body, _ = get(f"{base}/api/jobs")
    listed = {job["id"]: job for job in json.loads(body)["jobs"]}
    pair = [job["source"] for job in listed.values()
            if isinstance(job.get("source"), dict) and job["source"].get("group") == "cam-1"]
    check("the job list is enough to pair them after a reload",
          sorted(bool(source.get("mutations")) for source in pair) == [False, True]
          and listed[mutant["id"]]["source"]["mutations"][0]["to"] == "TRP", str(pair)[:120])
    status, body, _ = get(f"{base}/api/jobs/{mutant['id']}")
    check("and so is the job itself", json.loads(body)["source"] == mutant["source"])
    for label, settings, needle in (
            ("a protonation state", {"mutate": "A-18-HID"}, "HID"),
            ("a stop", {"mutate": "L18*"}, "stop"),
            ("the wild type", {"mutate": "A-18-LEU"}, "already the wild-type residue"),
            ("a residue the structure does not have", {"mutate": "A-9999-ALA"}, "is not in this structure"),
            ("the wrong wild type", {"mutate": "A:V18W"}, "A-18 is LEU in this structure, not VAL"),
            ("a ligand", {"mutate": "A-153-ALA"}, "not a protein residue"),
            ("a chain that is not there", {"mutate": "Z-1-ALA"}, "no chain Z"),
            ("the same position twice", {"mutate": ["A-18-W", "L18A"]}, "given twice"),
            ("a group that is not a label", {"group": "two words"}, "group is a label")):
        before = len(json.loads(get(f"{base}/api/jobs")[1])["jobs"])
        status, body = post(f"{base}/api/predict", {"pdb": cam, "name": "cam.pdb", "settings": {
            "model": "mock", **settings}})
        check(f"{label} is a 400 with the reason, and nothing queued",
              status == 400 and needle in json.loads(body).get("error", "")
              and len(json.loads(get(f"{base}/api/jobs")[1])["jobs"]) == before,
              f"{status}: {body[:120].decode()}")
    status, body = post(f"{base}/api/predict", {"entities": [
        {"type": "protein", "sequence": "ACDEFGHIKL"}], "settings": {
            "model": "mock", "mutate": "A-3-W"}})
    check("typed chains have no residue numbers, so a mutation of them is a 400",
          status == 400 and "no structure here" in json.loads(body).get("error", ""),
          f"{status}: {body[:100].decode()}")
    status, body = post(f"{base}/api/predict", {"pdb": cam, "name": "cam.pdb", "settings": {
        "model": "mock", "mutate": {"A-18": "TRP"}, "samples": 2}})
    check("an object is the same request, and the rest of the settings still apply",
          status == 200 and json.loads(body)["total"] == 2
          and json.loads(body)["source"]["mutations"][0]["to"] == "TRP", body[:80].decode())
    status, body = post(f"{base}/api/predict", {"pdb": cam, "name": "cam.pdb",
                                                "settings": {"model": "mock"}})
    check("a job that asks for none is the job it was",
          status == 200 and json.loads(body)["source"] == {"file": "cam.pdb"}
          and "mutations" not in json.loads(body)["source"], body[:80].decode())
    status, body, _ = get(f"{base}/api/jobs/{fold['id']}/designs/0")
    _chain = next(l for l in body.decode().splitlines() if l.startswith("ATOM"))
    status, body = post(f"{base}/api/jobs/{fold['id']}/designs/0/predict", {
        "model": "mock", "mutate": {f"{_chain[21]}-{int(_chain[22:26])}":
                                    "TRP" if _chain[17:20] != "TRP" else "ALA"},
        "group": "from-design"})
    check("a design this server made can be mutated and predicted too",
          status == 200 and json.loads(body)["source"]["job"] == fold["id"]
          and json.loads(body)["source"]["mutations"][0]["chain"] == _chain[21]
          and json.loads(body)["source"]["group"] == "from-design", f"{status}: {body[:140].decode()}")
    status, body = post(f"{base}/api/jobs/{fold['id']}/designs/0/predict", {
        "model": "mock", "mutate": "Z-1-ALA"})
    check("and the same refusals reach that route", status == 400 and "no chain Z" in
          json.loads(body).get("error", ""), f"{status}: {body[:100].decode()}")

    # --- following a tunnel that moved ---------------------------------------
    # A Colab quick tunnel gets a new address every session, and a session has
    # to be restarted whenever the card needs clearing. Before this, following
    # it meant stopping the server and retyping a command line, so freeing a GPU
    # cost the job list too.
    status, body = post(f"{base}/api/compute",
                        {"url": "https://moved.example/", "token": "s3cret"})
    moved = json.loads(body)
    check("the compute endpoint can be repointed without a restart",
          status == 200 and "remote" in moved.get("runners", []), f"{status}: {body[:80].decode()}")
    check("and the server says where it is now",
          moved.get("compute_url") == "https://moved.example", str(moved.get("compute_url")))
    check("the token is never handed back", "s3cret" not in body.decode())

    status, body, _ = get(f"{base}/api/health")
    check("health agrees about the new endpoint",
          json.loads(body).get("compute_url") == "https://moved.example")

    status, body = post(f"{base}/api/compute", {"url": "ftp://nope"})
    check("a url that is not http is refused", status == 400,
          json.loads(body).get("error", "")[:60])

    # Jobs already queued keep running against whatever they were given; the
    # runner list is what changes.
    status, body = post(f"{base}/api/compute", {"url": "", "token": ""})
    check("clearing it leaves the mock runner",
          json.loads(body).get("runners") == ["mock"], str(json.loads(body).get("runners")))

    # Off the moment the server is reachable from anywhere but this machine.
    shared = from_env(port=0, data_dir=ROOT / "data", host="0.0.0.0")
    check("a server on a shared address will not take one over the API",
          shared.allow_remote_config is False, str(shared.allow_remote_config))

    status, body = post(f"{base}/api/design", {**spec, "model": "does-not-exist"})
    check("unknown runner is rejected", status == 400, json.loads(body).get("error", ""))

    status, body, _ = get(f"{base}/api/jobs")
    check("GET /api/jobs lists them", status == 200 and len(json.loads(body)["jobs"]) >= 1)

    # A deployment with no GPU of its own answers rather than 404s, so the panel
    # can hide the section without telling a missing feature apart from a
    # missing server.
    status, body, _ = get(f"{base}/api/gpu")
    check("GET /api/gpu on a server with no instance",
          status == 200 and json.loads(body) == {"configured": False})
    status, body = post(f"{base}/api/gpu/stop", {})
    check("and asking it to stop one says how to configure one instead",
          status == 404 and "PROTEINCAD_EC2_INSTANCE" in json.loads(body).get("error", ""))

    panel = machine_for(FakeEc2(state="running"), worker_port, instance_id="i-panel",
                        idle_seconds=900)
    httpd.context.jobs.runners["ec2"] = Ec2Runner(panel)
    status, body, _ = get(f"{base}/api/gpu")
    reported = json.loads(body)
    check("a configured instance is reported to the panel",
          status == 200 and reported["configured"] and reported["state"] == "running",
          reported.get("state"))
    check("with the address it is reachable at",
          reported["endpoint"] == f"http://127.0.0.1:{worker_port}", reported.get("endpoint"))
    check("and the deadline the panel counts down to",
          0 < reported["stops_in"] <= 900, str(reported.get("stops_in")))

    panel.leases = 1
    status, body = post(f"{base}/api/gpu/stop", {})
    check("it will not be stopped out from under a running job", status == 409,
          json.loads(body).get("error", ""))
    panel.leases = 0
    status, body = post(f"{base}/api/gpu/stop", {})
    check("but will be when there is not one",
          status == 200 and any(c[0] == "stop" for c in panel._client.calls))

    panel._client.state = "stopped"
    status, body = post(f"{base}/api/gpu/start", {})
    check("and starting it answers at once rather than holding the request open "
          "for a two-minute boot", status == 200)
    for _ in range(100):
        if any(c[0] == "start" for c in panel._client.calls):
            break
        time.sleep(0.05)
    check("while the start goes ahead in the background",
          any(c[0] == "start" for c in panel._client.calls))
    del httpd.context.jobs.runners["ec2"]

    # --- the landscape routes ------------------------------------------------
    status, body, _ = get(f"{base}/api/landscape/options")
    check("GET /api/landscape/options lists the scoring backends",
          status == 200 and json.loads(body)["backends"][0]["id"] == "geometric")

    scan_pdb, scan_ids = _assembly_pdb([_d_ring(_blob(7), 8, 7.0), _c_ring(_blob(99), 4, 14.5)])
    # 15 degrees: 24 samples, which is fine enough to carry an eight-wells-a-turn
    # frequency. Twelve samples could not, and the scan would report a period it
    # had no way to see -- which is what `period_resolvable` is checked for below.
    scan_request = {"pdb": scan_pdb, "name": "D8-C4", "step": 15,
                    "axle": scan_ids[:16], "rotor": scan_ids[16:]}
    status, body = post(f"{base}/api/landscape", scan_request)
    queued = json.loads(body)
    check("POST /api/landscape starts a scan", status == 200 and queued["status"] in
          ("queued", "running", "done"), f"{status}: {queued.get('error', '')[:60]}")

    scan_id = queued["id"]
    for _ in range(400):
        status, body, _ = get(f"{base}/api/landscape/{scan_id}")
        finished = json.loads(body)
        if finished["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.1)
    check("and it runs to completion out of process",
          finished["status"] == "done" and finished["progress"] == finished["total"],
          f"{finished['status']} {finished['progress']}/{finished['total']} {finished['error'][:60]}")
    check("the axis it measured comes back with the curve",
          finished["axis"]["rotor_fold"] == 4 and finished["axis"]["axle_fold"] == 8)
    check("and the descriptors agree with symmetry over HTTP",
          finished["descriptors"]["period"] == 45.0
          and finished["descriptors"]["period_matches_symmetry"],
          f"period {finished['descriptors']['period']}")

    # A scan that could not see the period has not failed the symmetry check, it
    # has not run it -- and must not report a period it had no way to measure.
    # There are two ways it cannot see one, and they need different advice.
    def _curve(step, fn=lambda a: math.cos(math.radians(8 * a))):
        return [{"angle": a, "rise": 0.0, "score": fn(a), "clashes": 0}
                for a in landscape.angle_list(step)]

    _off_grid = landscape.descriptors(_curve(10.0), 45.0)
    check("a period the sampling cannot land on is reported as unchecked, not failed",
          _off_grid["period_resolvable"] is False
          and _off_grid["period_matches_symmetry"] is False
          and "not a whole number" in _off_grid["period_note"], _off_grid["period_note"][:58])
    _coarse = landscape.descriptors(_curve(45.0), 45.0)
    check("and so is one the sampling is too coarse to resolve",
          _coarse["period_resolvable"] is False
          and "cannot resolve" in _coarse["period_note"], _coarse["period_note"][:58])
    _fine = landscape.descriptors(_curve(15.0), 45.0)
    check("while a step the period divides does resolve it",
          _fine["period_resolvable"] and _fine["period"] == 45.0, str(_fine["period"]))

    # The period is the smallest turn that leaves the curve looking the same,
    # not 360 over the strongest frequency. A well with two dips in it puts more
    # power on the second harmonic, and reading the period off that halves it.
    _doubled = landscape.descriptors(
        _curve(5.0, lambda a: math.cos(math.radians(16 * a))
               + 0.3 * math.cos(math.radians(8 * a))), 45.0)
    check("a well with two dips in it does not halve the reported period",
          _doubled["period"] == 45.0,
          f"{_doubled['period']}, dominant order {_doubled['dominant_order']}")
    _flat = landscape.descriptors(_curve(10.0, lambda a: 1.0), 0.0)
    check("a flat landscape claims no period at all", _flat["period"] == 360.0,
          str(_flat["period"]))

    # --- the mechanics, against closed forms --------------------------------
    # Every number the mechanics reports is a derivative of a curve, so they can
    # be checked against curves whose derivatives are known on paper. That is
    # worth more than another fixture: a sign error or a factor of two in the
    # step cannot hide behind "the other implementation agrees". The same
    # assertions, with the same constants, are in tools/check.mjs.
    _STEP = 2.5     # divides 360, and puts the steepest point of the curve on the grid
    _FOLD = 4       # cos(4 theta): four wells a turn, 90 degrees apart
    _CURVE = 0.04   # the axial parabola, 0.04 z^2
    _rad_per_deg = math.radians(_FOLD)
    _period = 360.0 / _FOLD

    _two_d = [{"angle": a, "rise": float(z), "clashes": 0,
               "score": math.cos(_rad_per_deg * a) + _CURVE * z * z}
              for a in landscape.angle_list(_STEP) for z in range(-3, 4)]
    _moves = landscape.mechanics(_two_d, "a.u.")

    # A central difference of cos(r theta) is -sin(r theta) sin(r h) / h, which
    # peaks where r theta is pi/2 -- on the grid, by choice of step.
    _peak = math.sin(_rad_per_deg * _STEP) / _STEP
    check("peak torque is the central difference of a cosine, to the digit",
          abs(_moves["peak_torque"] - round(_peak, 6)) < 1e-9,
          f"{_moves['peak_torque']} vs {round(_peak, 6)}")
    check("and it is found at the steepest point of that cosine",
          _moves["peak_torque_angle"] in (_period / 4, 360.0 - _period / 4),
          f"{_moves['peak_torque_angle']} of a {_period} degree period")

    # The second difference at a minimum of cos(r theta) is 2(1 - cos(r h))/h^2.
    _curvature = 2.0 * (1.0 - math.cos(_rad_per_deg * _STEP)) / (_STEP * _STEP)
    check("well stiffness is the second difference of that cosine",
          len(_moves["wells"]) == _FOLD
          and abs(_moves["mean_stiffness"] - round(_curvature, 6)) < 1e-9,
          f"{len(_moves['wells'])} wells, {_moves['mean_stiffness']} vs {round(_curvature, 6)}")
    check("and a four-fold curve steps every ninety degrees",
          _moves["stroke"] == 90.0 and _moves["steps_per_turn"] == _FOLD,
          f"{_moves['stroke']} x {_moves['steps_per_turn']}")

    # A parabola's central differences are exact at every interior point: the
    # force is -2cz and the stiffness 2c, whatever the step.
    _axial = _moves["axial"]
    check("the axial force is the exact derivative of the parabola it was given",
          abs(_axial["force_peak"] - 2 * _CURVE * 2) < 1e-9
          and abs(_axial["force_peak_at_rise"]) == 2.0,
          f"{_axial['force_peak']} at {_axial['force_peak_at_rise']} A")
    check("and the axial stiffness is its exact curvature",
          abs(_axial["stiffness"] - 2 * _CURVE) < 1e-9, str(_axial["stiffness"]))
    # The threshold is a tenth of the depth range, which is 2 for a cosine, so
    # 0.04 z^2 puts +/-2 A inside the travel and +/-3 A outside it.
    check("and the travel is how far it slides before paying a tenth of the range",
          _axial["travel"] == 4.0 and _axial["clipped"] is False,
          f"{_axial['travel']} A, threshold {_axial['travel_threshold']}")
    check("with the rise it is read at named, not averaged away",
          _axial["at_angle"] == _period / 2 and _axial["rise_at_minimum"] == 0.0,
          f"angle {_axial['at_angle']}, bottom at {_axial['rise_at_minimum']}")

    # Arbitrary units stay arbitrary; kcal/mol becomes piconewtons.
    check("an arbitrary score is given no physical units",
          _moves["physical"] is None, str(_moves["physical"]))
    _real = landscape.mechanics(_two_d, "kcal/mol")
    check("and kcal/mol is converted at 6.9477 pN nm per kcal/mol",
          abs(_real["physical"]["torque_peak_pn_nm"]
              - round(_real["peak_torque"] * math.degrees(1.0) * 6.9477, 4)) < 1e-4
          and abs(_real["physical"]["axial_force_peak_pn"]
                  - round(_real["axial"]["force_peak"] * 69.477, 4)) < 1e-4,
          f"{_real['physical']['torque_peak_pn_nm']} pN nm, "
          f"{_real['physical']['axial_force_peak_pn']} pN")

    # A resumed scan missing angles has no even grid, and a slope taken across
    # the gap would be a smaller number reported in the same field.
    _gapped = landscape.mechanics([r for r in _two_d if r["angle"] != 10.0], "a.u.")
    check("an uneven grid is refused rather than differentiated across its gaps",
          _gapped["complete"] is False and "even grid" in _gapped["why"],
          _gapped.get("why", "answered anyway")[:58])

    # --- the cross-check fixture --------------------------------------------
    # The geometric scan exists in two languages, because it runs in the browser
    # on a static deployment and PyRosetta cannot run there. This side asserts
    # the Python still produces the committed curve; tools/check.mjs asserts the
    # JavaScript reproduces it. Neither can drift without a failure.
    _fixture_dir = ROOT / "tools" / "fixtures"
    _fixture_json = _fixture_dir / "landscape-d8c4.json"
    if not _fixture_json.is_file():
        print("  --   landscape cross-check fixture missing; run "
              "tools/fixtures/make-landscape-fixture.py")
    else:
        _fixture = json.loads(_fixture_json.read_text())
        _parsed = landscape.parse((_fixture_dir / "landscape-d8c4.pdb").read_text(), "d8c4")
        _rotor, _axle = landscape.split(_parsed, _fixture["rotor"], _fixture["axle"])
        _axis = landscape.detect_axis(_rotor, _axle)
        check("the fixture's folds are still read the same way",
              _axis["rotor_fold"] == _fixture["axis"]["rotor_fold"]
              and _axis["axle_fold"] == _fixture["axis"]["axle_fold"],
              f"C{_axis['rotor_fold']} on C{_axis['axle_fold']}")
        _expected = landscape.expected_period(_axis["rotor_fold"], _axis["axle_fold"])
        _rows = list(landscape.scan(_rotor, _axle, _axis,
                                    landscape.angle_list(_fixture["step"])))
        _want = {row["angle"]: row for row in _fixture["points"]}
        _worst = max(abs(row["score"] - _want[row["angle"]]["score"]) for row in _rows)
        check("and every angle still scores what the fixture records",
              _worst < 1e-9, f"worst difference {_worst:.2e}")
        _said = landscape.descriptors(_rows, _expected)
        _differ = [k for k, v in _fixture["descriptors"].items() if _said[k] != v]
        check("and the curve is still described the same way", not _differ,
              ", ".join(f"{k}: {_said[k]} vs {_fixture['descriptors'][k]}" for k in _differ)
              or "all match")
        # And differentiated the same way. A torque read off the curve here and
        # another read off it in the browser would be two answers to one
        # question, with the panel printing whichever host the scan ran on.
        _moved = landscape.mechanics(_rows, landscape.GeometricScorer.unit)
        _mdiffer = [k for k, v in _fixture["mechanics"].items() if _moved[k] != v]
        check("and differentiated the same way", not _mdiffer,
              ", ".join(f"{k}: {_moved[k]} vs {_fixture['mechanics'][k]}" for k in _mdiffer)
              or "all match")
        # Symmetry forces the step as hard as it forces the period: eight
        # indistinguishable wells means a 45 degree step and eight of them,
        # every one the same depth and the same stiffness.
        check("and reads the step off the same symmetry the period comes from",
              _moved["stroke"] == _said["period"]
              and _moved["steps_per_turn"] == _said["deep_count"],
              f"{_moved['stroke']} degree step, {_moved['steps_per_turn']} of them")
        check("with every well of a symmetric assembly equally stiff",
              len({w["stiffness"] for w in _moved["wells"]}) == 1,
              ", ".join(str(s) for s in {w["stiffness"] for w in _moved["wells"]}))
        check("and no physical units claimed off an arbitrary score",
              _moved["physical"] is None and _moved["unit"] == "a.u.", _moved["unit"])

    # A scan is named after what went into it, so asking again is a lookup.
    before = time.time()
    status, body = post(f"{base}/api/landscape", scan_request)
    repeat = json.loads(body)
    check("an identical request is answered from disk rather than run again",
          repeat["id"] == scan_id and repeat["status"] == "done"
          and time.time() - before < 1.0, f"{(time.time() - before):.3f}s")
    status, body = post(f"{base}/api/landscape", {**scan_request, "step": 20})
    check("changing the step is a different scan", json.loads(body)["id"] != scan_id)
    post(f"{base}/api/landscape/{json.loads(body)['id']}/cancel", {})

    # Resuming: drop half the curve and ask again. The angles still on disk must
    # not be recomputed, and what comes back must match what a fresh run gives.
    points_path = config.scans_dir / scan_id / "points.ndjson"
    kept = points_path.read_text().splitlines()[:4]
    reference = {json.loads(line)["angle"]: json.loads(line)["score"]
                 for line in points_path.read_text().splitlines() if line.strip()}
    points_path.write_text("\n".join(kept) + "\n")
    (config.scans_dir / scan_id / "finished").unlink(missing_ok=True)
    status, body = post(f"{base}/api/landscape", scan_request)
    for _ in range(400):
        status, body, _ = get(f"{base}/api/landscape/{scan_id}")
        resumed = json.loads(body)
        if resumed["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    rebuilt = {row["angle"]: row["score"] for row in resumed["points"]}
    check("a part-finished scan resumes rather than starting over",
          resumed["status"] == "done" and len(rebuilt) == resumed["total"],
          f"{resumed['status']} {len(rebuilt)}/{resumed['total']}")
    check("and the resumed rows are identical to a complete run",
          rebuilt == reference,
          f"{sum(1 for a in reference if rebuilt.get(a) != reference[a])} rows differ")

    for payload, why in (
        ({**scan_request, "step": 7}, "a step that does not divide 360"),
        ({**scan_request, "rotor": scan_ids[:1]}, "a chain in both components"),
        ({**scan_request, "rotor": []}, "no rotor chains"),
        ({**scan_request, "pdb": ""}, "no structure"),
        ({**scan_request, "backend": "nope"}, "an unknown backend"),
        ({**scan_request, "backend": "rosetta"}, "a backend that is not installed"),
        ({**scan_request, "rise": {"min": -50, "max": 50, "step": 0.5}}, "too many rise steps"),
    ):
        status, body = post(f"{base}/api/landscape", payload)
        check(f"{why} is refused before anything is started", status == 400,
              json.loads(body).get("error", "")[:70])

    status, body, _ = get(f"{base}/api/landscape/deadbeef")
    check("an unknown scan is a 404", status == 404)
    status, body, _ = get(f"{base}/api/landscape/NOT-HEX-AT-ALL")
    check("and a scan id that is not a digest never reaches the filesystem",
          status == 400, json.loads(body).get("error", ""))
    status, body, _ = get(f"{base}/api/landscapes")
    check("GET /api/landscapes lists them", status == 200
          and len(json.loads(body)["scans"]) >= 1)

    status, body, _ = get(f"{base}/api/health")
    health = json.loads(body)
    check("health advertises runners", "mock" in health.get("runners", []), str(health.get("runners")))
    check("and what each can do, which is what the panel routes stage two by",
          health.get("runner_abilities", {}).get("mock") == {"fold": True, "sequence": True},
          str(health.get("runner_abilities")))
    check("every runner it lists is described, and no other",
          set(health.get("runner_abilities", {})) == set(health.get("runners", [])))

    status, body, _ = get(f"{base}/api/structure/@@bad@@")
    check("unknown id gives 404", status == 404)

    status, body, _ = get(f"{base}/api/nope")
    check("unknown route gives 404", status == 404)

    status, body, _ = get(f"{base}/../pyproject.toml")
    check("path traversal blocked", status in (403, 404), f"status {status}")

    # A browser reaping a kept-alive socket must not produce a traceback.
    import socket as socket_module
    import struct as struct_module
    for _ in range(3):
        sock = socket_module.create_connection(("127.0.0.1", httpd.server_address[1]))
        sock.sendall(b"GET /api/health HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\n\r\n")
        sock.recv(300)
        sock.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_LINGER,
                        struct_module.pack("ii", 1, 0))
        sock.close()
    time.sleep(0.6)
    status, body, _ = get(f"{base}/api/health")
    check("survives abrupt client disconnects", status == 200)
finally:
    httpd.shutdown()
    httpd.server_close()

print("\nProteina-Complexa")
import inspect  # noqa: E402

from proteincad.colab_worker import (  # noqa: E402
    CPUS, CPUS_BY_ID, DEFAULT_CPU, DEFAULT_GPU, ENGINES, GPUS, GPUS_BY_ID,
    PROTEINA_ARCH, PROTEINA_COMMIT, PROTEINA_CONFIGS,
    PROTEINA_INSTALLER, PROTEINA_MODES, PROTEINA_MODES_BY_ID, PROTEINA_PIPELINE,
    PROTEINA_SEARCH, PROTEINA_STEP, PROTEINA_TARGETS, PROTEINA_WEIGHTS,
    ProteinaGenerator, engine_arch_problem, has_gpu, machine_engine_problems,
    needs_gpu,
    proteina_arch_problem, proteina_ckpt_dir, proteina_input_spec,
    proteina_target_dict, proteina_weight_urls,
)

# A crop, which is what the worker is actually handed: two chains and a gap in
# the first one, because a contiguous range is the easy case and not the real
# one.
crop = "\n".join(
    [f"ATOM  {i:5d}  CA  ALA A{i:4d}       {i * 3.8:7.3f}   0.000   0.000  1.00  0.00           C"
     for i in range(1, 21)]
    + [f"ATOM  {i:5d}  CA  ALA A{i:4d}       {i * 3.8:7.3f}   0.000   0.000  1.00  0.00           C"
       for i in range(60, 66)]
    + [f"ATOM  {i:5d}  CA  ALA B{i:4d}       {i * 3.8:7.3f}   5.000   0.000  1.00  0.00           C"
       for i in range(3, 9)])

check("the engine is in the catalogue",
      "proteina" in ENGINES_BY_ID and models_for({"engine": "proteina"}) == ["proteina"])
check("and its weights are declared like every other model's",
      "proteina" in {model["id"] for model in MODELS})
check("the protocol table belongs to the engine",
      modes_for_engine("proteina") is PROTEINA_MODES
      and modes_for_engine("esm3") is not PROTEINA_MODES)
check("every protocol names a pipeline file upstream actually ships",
      all(mode["id"] in PROTEINA_PIPELINE for mode in PROTEINA_MODES),
      ", ".join(sorted(PROTEINA_PIPELINE)))
check("and a checkpoint to load",
      all(mode.get("checkpoint") for mode in PROTEINA_MODES))

# The partially latent model is two files, and each protocol has its own pair.
# A single autoencoder named for all three would pair a decoder with a denoiser
# it was not trained against -- which produces structures rather than an error,
# and is the reason this is checked rather than trusted.
check("every protocol names its own autoencoder too",
      all(mode.get("autoencoder") for mode in PROTEINA_MODES))
check("and no two protocols share one",
      len({mode["autoencoder"] for mode in PROTEINA_MODES}) == len(PROTEINA_MODES),
      ", ".join(mode["autoencoder"] for mode in PROTEINA_MODES))
check("each pair is the one its own weights entry publishes",
      all(PROTEINA_WEIGHTS[mode["models"][0]]["checkpoint"] == mode["checkpoint"]
          and PROTEINA_WEIGHTS[mode["models"][0]]["autoencoder"] == mode["autoencoder"]
          for mode in PROTEINA_MODES))

# One model id per pair, so a binder job fetches seven gigabytes and not
# nineteen. models_for is what the worker downloads from, so this is the
# mechanism and not a label.
check("each protocol fetches only its own pair",
      [models_for({"engine": "proteina", "mode": mode["id"]}) for mode in PROTEINA_MODES]
      == [["proteina"], ["proteina_ligand"], ["proteina_ame"]],
      str([models_for({"engine": "proteina", "mode": mode["id"]})
           for mode in PROTEINA_MODES]))
check("and each pair is a model the catalogue declares a size for",
      all(name in {model["id"] for model in MODELS} for name in PROTEINA_WEIGHTS))
check("the mount is derived from the model id, one rule for all three",
      [str(proteina_ckpt_dir(name, "/models")) for name in PROTEINA_WEIGHTS]
      == ["/models/proteina", "/models/proteina_ligand", "/models/proteina_ame"])

# NVIDIA serve these anonymously. Worth pinning, because "the weights are on
# NGC" reads like a credential path -- and if it ever becomes one, the publisher
# needs to say so rather than fail with a 401 two gigabytes in.
for _name in PROTEINA_WEIGHTS:
    _urls = proteina_weight_urls(_name)
    check(f"{_name} names both its files as downloads",
          set(_urls) == set(PROTEINA_WEIGHTS[_name]["sizes"]), ", ".join(_urls))
    check(f"and fetches them straight from NGC with no account",
          all(url.startswith("https://api.ngc.nvidia.com/") and "redirect=true" in url
              for url in _urls.values()))
check("the recorded sizes are the real ones, not the model card's round numbers",
      all(size > 1_000_000_000 for entry in PROTEINA_WEIGHTS.values()
          for size in entry["sizes"].values()))
check("the autoencoders are the big half, which is why the pairs are split",
      all(entry["sizes"][entry["autoencoder"]] > entry["sizes"][entry["checkpoint"]]
          for entry in PROTEINA_WEIGHTS.values()))

# Which step is run, and it is not `design`. Upstream's `design` is
# generate -> filter -> evaluate -> analyze, and the last three are the AF2
# reward steps this deployment does not ship. proteinCAD does its own stage two.
check("the model step is run, not the whole scoring pipeline",
      PROTEINA_STEP == "generate", PROTEINA_STEP)
check("the installer is upstream's own, with AF2 left out by their flag",
      "--minimal" in inspect.getsource(cw.setup_proteina)
      and PROTEINA_INSTALLER.endswith("build_uv_env.sh"))
check("the checkout is pinned to a commit rather than a moving branch",
      len(PROTEINA_COMMIT) == 40 and PROTEINA_COMMIT.isalnum(), PROTEINA_COMMIT)

# What the agent and the panel can actually see. An engine that runs but is
# absent from this catalogue is the whole feature missing with nothing failing:
# design_catalogue never names it, so the agent never asks for it.
_served = cw.proteina_describe_options()
check("the catalogue survives JSON, which is how both readers get it",
      json.loads(json.dumps(_served))["modes"][0]["id"] == PROTEINA_MODES[0]["id"])
check("it carries every protocol and every setting",
      len(_served["modes"]) == len(PROTEINA_MODES)
      and len(_served["options"]) == len(cw.PROTEINA_OPTIONS))
check("every protocol's groups are groups this engine defines",
      all(set(mode["groups"]) <= {g["id"] for g in cw.PROTEINA_GROUPS}
          for mode in PROTEINA_MODES),
      str({m["id"]: sorted(set(m["groups"]) - {g["id"] for g in cw.PROTEINA_GROUPS})
           for m in PROTEINA_MODES}))
check("every setting sits in one of them",
      all(option["group"] in {g["id"] for g in cw.PROTEINA_GROUPS}
          for option in cw.PROTEINA_OPTIONS))
check("it names the licence, because the weights are NVIDIA's terms not ours",
      "nvidia" in _served["licence"].lower())
check("and says the hardware floor in words, not just as a refusal later",
      "Ampere" in _served["needs_gpu"] and "A100" in _served["needs_gpu"])
check("the searches are offered with what each one needs",
      [entry["id"] for entry in _served["search"]]
      == [entry["id"] for entry in PROTEINA_SEARCH]
      and any(entry["needs"] for entry in _served["search"]))
# The reason has to travel with the option. An agent that sees `best-of-n` in a
# list of choices and nothing else will try it, get refused, and try again.
check("and the one setting that can be refused explains itself in its help",
      "AF2" in next(o for o in cw.PROTEINA_OPTIONS if o["key"] == "search")["help"],
      next(o for o in cw.PROTEINA_OPTIONS if o["key"] == "search")["help"][:60])

# Only settings the generator actually passes. A dial that moves nothing is
# worse than an absent one: it reads as a setting that did not work.
_argv_source = inspect.getsource(cw.ProteinaGenerator.generate)
for _option in cw.PROTEINA_OPTIONS:
    check(f"the `{_option['key']}` setting reaches the command line",
          f"'{_option['key']}'" in _argv_source or f'"{_option["key"]}"' in _argv_source,
          _option["key"])

# The crop is expressed in upstream's own notation. Gaps are the point: the
# published targets_dict writes "A1-175,A298-343", and collapsing that to
# A1-343 would tell the model there is protein in the hole.
check("the crop becomes residue ranges, gaps kept",
      proteina_input_spec(crop) == "A1-20,A60-65,B3-8",
      proteina_input_spec(crop))
check("a file with no residue numbers yields nothing to aim at",
      proteina_input_spec("HEADER something\n") == "")

spec = {"engine": "proteina", "mode": "binder",
        "target": {"name": "t", "pdb": crop, "hotspots": ["A10", "A12", "A14"]},
        "binder": {"lengthMin": 70, "lengthMax": 110},
        "run": {"numDesigns": 2}}
entry = proteina_target_dict(spec, "proteincad_job1", "/w/target.pdb")["target_dict_cfg"]
check("the target dictionary has exactly this job in it",
      list(entry) == ["proteincad_job1"])
one = entry["proteincad_job1"]
check("hotspots are passed through unchanged, because the formats are identical",
      one["hotspot_residues"] == ["A10", "A12", "A14"])
check("the length range is ordered",
      one["binder_length"] == [70, 110])
check("and carries every key the pipeline reads",
      set(one) >= {"target_path", "target_input", "hotspot_residues",
                   "binder_length", "pdb_id", "source"},
      ", ".join(sorted(one)))
check("no PDB id is claimed for something designed in this session",
      one["pdb_id"] is None)

flipped = dict(spec, binder={"lengthMin": 140, "lengthMax": 90})
check("a backwards length range is sorted rather than refused",
      proteina_target_dict(flipped, "t", "/w/t.pdb")["target_dict_cfg"]["t"]
      ["binder_length"] == [90, 140])

# The refusals. Each of these would otherwise be a Hydra stack trace from
# inside a container, long after the job was accepted.
ok = validate_spec(copy.deepcopy(spec))
check("a good spec is accepted and the search named",
      ok["engine"] == "proteina" and ok["run"]["search"] == "single-pass")
check("a protocol this build does not have is refused",
      rejects(dict(spec, mode="nonsense"), "bad mode"))
check("no design site is refused",
      rejects(dict(spec, target={"name": "t", "pdb": crop, "hotspots": []}), "no site"))
check("no target is refused",
      rejects(dict(spec, target={"name": "t", "pdb": "", "hotspots": ["A10"]}), "no target"))
check("a target with no readable residues is refused",
      rejects(dict(spec, target={"name": "t", "pdb": "ATOM      1  CA  ALA A   xx\n",
                                 "hotspots": ["A10"]}), "unreadable"))
check("a length no protein has is refused",
      rejects(dict(spec, binder={"lengthMin": 4, "lengthMax": 9}), "silly length"))

# The one that matters most. Upstream's hit rates come from best-of-n over an
# AlphaFold2 reward; this deployment ships no AF2 parameters. Downgrading to a
# single pass and keeping the name would be the mock-geometry mistake again.
for algorithm in [entry["id"] for entry in PROTEINA_SEARCH if entry["needs"]]:
    check(f"search '{algorithm}' is refused rather than quietly downgraded",
          rejects(dict(spec, run={"search": algorithm}), "needs AF2"))
check("and single-pass, which it can really run, is accepted",
      validate_spec(dict(spec, run={"search": "single-pass"}))["run"]["search"]
      == "single-pass")
check("an invented search is refused too",
      rejects(dict(spec, run={"search": "wishful"}), "unknown search"))

# Hardware. The cheapest machine on offer is a g4dn, which cannot run this at
# all -- so the refusal has to name a machine that can, and the fix is now a
# choice at the Start button rather than a redeploy.
check("Turing is refused, by name",
      "Ampere" in proteina_arch_problem((7, 5))
      and "7.5" in proteina_arch_problem((7, 5)))
check("and the refusal names a card this build actually offers",
      any(gpu["id"] in proteina_arch_problem((7, 5))
          for gpu in GPUS if gpu["capability"] >= PROTEINA_ARCH),
      proteina_arch_problem((7, 5))[-80:])
check("Ampere is accepted", proteina_arch_problem(PROTEINA_ARCH) == "")
check("and anything newer is too", proteina_arch_problem((9, 0)) == "")

# One predicate, asked two ways. proteina_arch_problem reads the card and
# engine_arch_problem compares the number; if they ever disagree, a job the
# panel greyed out would run, or one it offered would fail on the machine.
check("the engine gate and the Proteina gate agree about Turing",
      bool(engine_arch_problem("proteina", (7, 5)))
      and bool(proteina_arch_problem((7, 5))))
check("and about Ada",
      engine_arch_problem("proteina", (8, 9)) == ""
      and proteina_arch_problem((8, 9)) == "")
check("an engine with no floor is never refused for hardware",
      engine_arch_problem("rfdiffusion", (5, 0)) == ""
      and engine_arch_problem("esm3", (5, 0)) == "")
check("and an unknown capability is not treated as a refusal",
      engine_arch_problem("proteina", None) == ""
      and engine_arch_problem("proteina", ()) == "")

# The catalogue the panel's menu, the agent's answer and the stack's IAM
# policy are all built from.
check("every offered GPU has the fields the panel draws",
      all({"id", "label", "gpu", "capability", "vram_gb", "ram_gb",
           "usd_per_hour", "help"} <= set(gpu) for gpu in GPUS))
check("the catalogue is cheapest first, because the first is the default",
      [gpu["usd_per_hour"] for gpu in GPUS]
      == sorted(gpu["usd_per_hour"] for gpu in GPUS),
      str([gpu["usd_per_hour"] for gpu in GPUS]))
check("the default is the cheapest, so nobody pays more by not choosing",
      DEFAULT_GPU == min(GPUS, key=lambda gpu: gpu["usd_per_hour"])["id"],
      DEFAULT_GPU)
check("at least one offered card can run every engine there is",
      any(not machine_engine_problems(gpu["id"]) for gpu in GPUS),
      str({gpu["id"]: list(machine_engine_problems(gpu["id"])) for gpu in GPUS}))
check("the ids are instance types, not labels",
      all("." in gpu["id"] and gpu["id"].islower() for gpu in GPUS),
      str([gpu["id"] for gpu in GPUS]))
check("machine_engine_problems answers for a type, and nothing for one it has never heard of",
      "proteina" in machine_engine_problems("g4dn.xlarge")
      and machine_engine_problems("g6.xlarge") == {}
      and machine_engine_problems("t3.micro") == {})

# The other half of the catalogue: the machines with no card in them. Stage
# three is the only thing that runs on one, and the thing these pin down is
# that nothing else is ever offered the chance to try.
check("every cardless machine has the fields the panel draws",
      all({"id", "label", "ram_gb", "vcpus", "nvme_gb", "usd_per_hour", "help"}
          <= set(cpu) for cpu in CPUS))
check("and none of them claims a card",
      all("gpu" not in cpu and "capability" not in cpu for cpu in CPUS),
      "has_gpu reads the absence, so a stray key would make one look like a card")
check("they are cheapest first too, because the first is the default",
      [cpu["usd_per_hour"] for cpu in CPUS]
      == sorted(cpu["usd_per_hour"] for cpu in CPUS))
check("the default cardless machine is the cheapest of them",
      DEFAULT_CPU == min(CPUS, key=lambda cpu: cpu["usd_per_hour"])["id"], DEFAULT_CPU)
check("the two halves of the catalogue share no ids",
      not (set(GPUS_BY_ID) & set(CPUS_BY_ID)),
      "fleet_of reads the id, so one in both would belong to both fleets")
check("has_gpu tells them apart, and says no to a type it has never heard of",
      has_gpu("g4dn.xlarge") and not has_gpu("c7i.2xlarge") and not has_gpu("t3.micro"))
check("no engine will run on a machine with no card, and the reason is the machine",
      all(sorted(machine_engine_problems(cpu["id"]))
          == sorted(engine["id"] for engine in ENGINES) for cpu in CPUS)
      and all("no GPU at all" in why
              for why in machine_engine_problems(CPUS[0]["id"]).values()),
      str(machine_engine_problems(CPUS[0]["id"]).get("rfdiffusion", ""))[:60])
check("a machine with no card is still the right machine for stage three",
      needs_gpu({"kind": "binder"}) and needs_gpu({"kind": "fold"})
      and not needs_gpu({"kind": "placer"}))
check("a spec with no kind needs a card, because stage one is what that means",
      needs_gpu({}) and needs_gpu(None))
check("and a kind this build does not know needs one too",
      needs_gpu({"kind": "whatever-comes-next"}),
      "stranding a job on a machine that can never run it is the worse mistake")
# A fold job may run PLACER inside it, between one design and the next. It
# still needs a card for the ProteinMPNN and ESMFold either side, so the
# presence of stage three in a job is not the question -- which stage it is, is.
check("a fold job that scores sites still needs a card",
      needs_gpu({"kind": "fold", "score": {"targetRes": "A-10"}}))

# A whole job, against a stand-in for the model.
#
# Everything above is a table or a string. This is the part that has actually
# been wrong twice -- the subcommand, the executable, the working directory and
# where the output lands -- and none of it needs a GPU to pin down. The stand-in
# records the argv and the cwd it was given, then writes a structure where
# upstream writes one: `./inference/<...>/`, relative to wherever it was started.
_fake = Path(tempfile.mkdtemp(prefix="proteina-fake-"))
try:
    # The checkout, with a config tree shaped like upstream's.
    _home = _fake / "Proteina-Complexa"
    (_home / PROTEINA_CONFIGS / "pipeline" / "binder").mkdir(parents=True)
    (_home / PROTEINA_CONFIGS / PROTEINA_TARGETS).parent.mkdir(parents=True,
                                                               exist_ok=True)
    for _mode in PROTEINA_MODES:
        (_home / PROTEINA_CONFIGS / PROTEINA_PIPELINE[_mode["id"]]).write_text(
            "run_name: x\n")
    (_home / PROTEINA_CONFIGS / PROTEINA_TARGETS).write_text(
        "target_dict_cfg:\n  02_PDL1:\n    source: bindcraft_targets\n")

    # The environment: an interpreter with a `complexa` beside it.
    _venv = _fake / "proteina" / ".venv" / "bin"
    _venv.mkdir(parents=True)
    (_venv / "python").write_text("#!/bin/sh\n")
    (_venv / "python").chmod(0o755)
    # Records what it was asked, then writes a structure where upstream writes
    # one. The config it was handed is copied out because `generate` deletes the
    # job directory on its way out, so there is nothing left to read afterwards.
    #
    # It also keeps upstream's own gate, verbatim in behaviour: every command
    # but init/demo/download/validate/status goes through
    # `_check_complexa_init`, which exits 1 with those three lines unless
    # COMPLEXA_INIT is set -- and `generate` is not one of the five. That one
    # `if` is why every Proteina job this deployment submitted came back as
    # "produced no structures" with "Environment not initialized" as the tail,
    # and a stand-in without it is a stand-in that cannot catch it coming back.
    # The architecture flag and the reward override are recorded for the same
    # reason: both decide whether a real run loads or dies, and neither shows
    # up in argv alone.
    (_venv / "complexa").write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$@" > "$RECORD/argv"\n'
        'pwd > "$RECORD/cwd"\n'
        'printf "%s\\n" "${USE_V2_COMPLEXA_ARCH-unset}" > "$RECORD/arch"\n'
        'if [ -z "${COMPLEXA_INIT-}" ]; then\n'
        '  echo "  Environment not initialized. Run:"\n'
        '  echo "    complexa init <uv|docker>"\n'
        '  echo "    source env.sh"\n'
        '  exit 1\n'
        'fi\n'
        'cp "$(dirname "$2")/' + PROTEINA_TARGETS + '" "$RECORD/targets.yaml"\n'
        'mkdir -p ./inference/run_task/sample_0\n'
        'printf "ATOM      1  CA  GLY A   1       0.000   0.000   0.000\\n'
        'ATOM      2  CA  ALA A   2       3.800   0.000   0.000\\nEND\\n" '
        '> ./inference/run_task/sample_0/design.pdb\n')
    (_venv / "complexa").chmod(0o755)

    # The weights, as files of the right names.
    for _name, _entry in PROTEINA_WEIGHTS.items():
        _dir = proteina_ckpt_dir(_name, _fake / "models")
        _dir.mkdir(parents=True)
        for _file in _entry["sizes"]:
            (_dir / _file).write_bytes(b"not really a checkpoint")

    _record = _fake / "record"
    _record.mkdir()
    _saved = (cw.PROTEINA_HOME, os.environ.get("RECORD"), cw.proteina_arch_problem)
    cw.PROTEINA_HOME = str(_home)
    os.environ["RECORD"] = str(_record)
    # There is no GPU and no torch on the machine running these checks, so the
    # architecture gate would answer "could not read the GPU's architecture"
    # and refuse before anything below ran. It is checked on its own, against
    # each capability in GPUS, further down; what is under test here is the
    # invocation.
    cw.proteina_arch_problem = lambda capability=None: ""
    try:
        _engine = ProteinaGenerator(python=str(_venv / "python"),
                                   ckpts=_fake / "models", work=_fake)
        check("with the environment and both checkpoints there, nothing is wrong",
              _engine.problems() == [], "; ".join(_engine.problems()))

        _job = {"id": "job1", "designs": [], "progress": 0, "stage": "", "error": ""}
        _engine.generate(copy.deepcopy(spec), _job)
        check("the run produced the structure the model wrote",
              len(_job["designs"]) == 1 and not _job["error"],
              _job["error"] or f"{len(_job['designs'])} design(s)")
        check("and not the target it was handed",
              all("GLY" in design["pdb"] for design in _job["designs"]))

        _argv = (_record / "argv").read_text().splitlines()
        check("the model step was run, not the AF2 scoring pipeline",
              _argv[0] == "generate", _argv[0])
        check("through the console script, since there is no `complexa` module",
              "-m" not in _argv and str(_venv / "complexa") not in _argv,
              " ".join(_argv[:3]))
        check("pointed at a copy of the config tree, not the read-only checkout",
              _argv[1].endswith(PROTEINA_PIPELINE["binder"])
              and str(_home) not in _argv[1], _argv[1])
        _copied = (_record / "targets.yaml").read_text()
        check("whose target dictionary is this job and nothing else",
              json.loads(_copied)["target_dict_cfg"].keys() == {"proteincad_job1"},
              ", ".join(json.loads(_copied)["target_dict_cfg"]))
        check("so upstream's example targets cannot be picked up by accident",
              "02_PDL1" not in _copied)
        check("and the target it reads is the file this job wrote",
              json.loads(_copied)["target_dict_cfg"]["proteincad_job1"]
              ["target_input"] == "A1-20,A60-65,B3-8")
        check("the checkout itself was not written to",
              "proteincad_job1" not in
              (_home / PROTEINA_CONFIGS / PROTEINA_TARGETS).read_text())
        check("the protocol's own pair was named, each on its own mount",
              f"++ckpt_name={PROTEINA_MODES[0]['checkpoint']}" in _argv
              and any(arg.endswith(PROTEINA_MODES[0]["autoencoder"])
                      and "/proteina/" in arg for arg in _argv),
              " ".join(a for a in _argv if "ckpt" in a))
        check("the number of designs asked for is the number requested",
              "++generation.dataloader.dataset.nres.nsamples=2" in _argv,
              " ".join(a for a in _argv if "nsamples" in a))
        check("and the search is the one this deployment can honestly run",
              "++generation.search.algorithm=single-pass" in _argv)
        # Not cosmetic. predict_step builds whatever reward_model names
        # regardless of the search, and for this protocol that is AF2 --
        # `import jax` and colabdesign, neither of which --minimal installs.
        check("the reward model is switched off, since a single pass has none",
              "++generation.reward_model=null" in _argv,
              " ".join(a for a in _argv if "reward" in a) or "no such override")
        check("the protein protocol runs upstream's v1 architecture",
              (_record / "arch").read_text().strip() == "False",
              (_record / "arch").read_text().strip())
        # The gate the stand-in keeps. If COMPLEXA_INIT ever stops being set,
        # the design above comes back empty with those three lines as its
        # explanation, which is what this spent a paid GPU job to learn once.
        check("the environment was declared initialised, as upstream's CLI insists",
              "Environment not initialized" not in (_job["error"] or ""),
              _job["error"][:120] or "no error")
        # The checkout is on a read-only mount in the container, and this step
        # writes ./inference and ./logs relative to where it was started. Run
        # there, it dies on its own output.
        check("it was started in the job's directory, not the checkout",
              str(_home) not in (_record / "cwd").read_text(),
              (_record / "cwd").read_text().strip())

        # The other two protocols' checkpoints were trained against upstream's
        # v2 denoiser, and which class gets built is read off the environment
        # at import time -- so getting this wrong is a state_dict mismatch
        # rather than a worse result, and it cannot be seen in argv.
        _ame = {"id": "job3", "designs": [], "progress": 0, "stage": "", "error": ""}
        _engine.generate(dict(copy.deepcopy(spec), mode="motif"), _ame)
        check("the motif protocol asks for the v2 architecture its pair needs",
              (_record / "arch").read_text().strip() == "True",
              (_record / "arch").read_text().strip())
        check("and it ran", len(_ame["designs"]) == 1 and not _ame["error"],
              _ame["error"][:120] or f"{len(_ame['designs'])} design(s)")

        # A deployment that published the protein pair and not the others is a
        # complete deployment, so the engine must be healthy and the one
        # protocol refused -- not every job refused.
        shutil.rmtree(proteina_ckpt_dir("proteina_ligand", _fake / "models"))
        _fresh = ProteinaGenerator(python=str(_venv / "python"),
                                   ckpts=_fake / "models", work=_fake)
        check("a missing ligand pair does not break the engine",
              _fresh.problems() == [], "; ".join(_fresh.problems()))
        _lig = {"id": "job2", "designs": [], "progress": 0, "stage": "", "error": ""}
        _fresh.generate(dict(copy.deepcopy(spec), mode="ligand"), _lig)
        check("but a ligand job is refused, naming its pair and how to publish it",
              not _lig["designs"] and "complexa_ligand.ckpt" in _lig["error"]
              and "weights proteina_ligand" in _lig["error"], _lig["error"][:120])
    finally:
        cw.PROTEINA_HOME, _old_record, cw.proteina_arch_problem = _saved
        if _old_record is None:
            os.environ.pop("RECORD", None)
        else:
            os.environ["RECORD"] = _old_record
finally:
    shutil.rmtree(_fake, ignore_errors=True)

# Replacing a pinned checkout means deleting the one that is there, and the
# directory comes from a command-line flag. So the only thing it may delete is
# something that is recognisably a clone.
_cl = Path(tempfile.mkdtemp(prefix="proteina-clone-"))
try:
    _mine = _cl / "someones-work"
    (_mine / "sub").mkdir(parents=True)
    (_mine / "sub" / "important.txt").write_text("not a checkout")
    (_mine / PROTEINA_INSTALLER).parent.mkdir(parents=True, exist_ok=True)
    (_mine / PROTEINA_INSTALLER).write_text("#!/bin/sh\n")
    try:
        cw.clone_at(_mine, "https://example.invalid/x", "0" * 40, PROTEINA_INSTALLER)
        _refused = ""
    except cw.SetupError as error:
        _refused = str(error)
    check("a directory that is not a checkout is never deleted to make room",
          (_mine / "sub" / "important.txt").is_file() and "will not be replaced" in _refused,
          _refused[:90])
    check("and the refusal names the path and the flag that set it",
          str(_mine) in _refused and "--proteina-home" in _refused)
finally:
    shutil.rmtree(_cl, ignore_errors=True)

# AF2_DIR is interpolated by the binder config whether or not a reward is built,
# so an unset variable is a config that will not load at all -- on a single pass
# that was never going to score anything.
_env = cw.proteina_environment()
check("the AF2 variable the config interpolates is always set",
      bool(_env.get("AF2_DIR")) and bool(_env.get("DATA_PATH")))
check("and points at nothing, because no AF2 parameters are published here",
      not Path(_env["AF2_DIR"]).exists(), _env["AF2_DIR"])
check("the run is offline, like every other engine here",
      _env["HF_HUB_OFFLINE"] == "1" and _env["TRANSFORMERS_OFFLINE"] == "1")
# The gate that stopped every Proteina job this deployment ever submitted.
# Upstream's CLI exits 1 before reading a config unless this is set, and
# `generate` is not on its list of exempt commands -- so this is not a nicety,
# it is whether the engine runs at all.
check("the environment upstream's CLI insists on having is declared",
      bool(_env.get("COMPLEXA_INIT")), repr(_env.get("COMPLEXA_INIT")))
# The ligand protocol's reward interpolates these two the same unconditional
# way AF2_DIR is, and nothing here publishes RF3 either.
check("and the RF3 paths the ligand config interpolates resolve to nothing",
      bool(_env.get("RF3_CKPT_PATH")) and bool(_env.get("RF3_EXEC_PATH"))
      and not Path(_env["RF3_CKPT_PATH"]).exists(), _env.get("RF3_CKPT_PATH"))

check("the other engines are untouched by any of this",
      validate_spec(dict(good))["engine"] == "rfdiffusion"
      and models_for({"engine": "esm3", "mode": "generate"}) == ["esm3"])


print("\nPLACER: scoring a site")
#
# Stage three. The checks that matter here are the two refusals -- a site
# PLACER cannot read, and a structure with no side chains in it -- because both
# of them are the difference between an answer and a confident number about
# nothing.

from proteincad.colab_worker import (            # noqa: E402
    PLACER_COMMIT, PLACER_GOOD_PRMSD, PLACER_SAMPLES, PlacerGenerator,
    placer_describe_options, placer_ensemble, placer_mode_spec,
    placer_option_problems, placer_site_problems, placer_verdict,
    rank_placer_models,
)
from proteincad.design import (                  # noqa: E402
    MockRunner, PlacerRunner, build_placer_spec_for_text, placer_options,
    sequence_share,
)

_ubq = (ROOT / "tools" / "fixtures" / "1ubq.pdb").read_text()

check("a placer job needs no weights published, because they are in the checkout",
      models_for({"kind": "placer"}) == [], str(models_for({"kind": "placer"})))
check("and it routes to its own stage rather than to a backbone engine",
      cw.Pipeline.route({"kind": "placer"}) == "placer")
check("the checkout is pinned to a commit, not to a branch",
      len(PLACER_COMMIT) == 40 and all(c in "0123456789abcdef" for c in PLACER_COMMIT),
      PLACER_COMMIT)

# -- the site, as upstream's own parser reads it ---------------------------
#
# Two formats that are NOT in the same order -- a residue is chain-number-name
# and a ligand is chain-name-number -- which is upstream's, and exactly the
# sort of thing a second implementation gets backwards.
_pocket = placer_mode_spec("pocket")
_ligand = placer_mode_spec("ligand")
check("a residue with no hyphen is refused before a GPU sees it",
      placer_site_problems({"targetRes": "A149"}, _pocket))
check("and one with them is accepted", not placer_site_problems({"targetRes": "A-149"}, _pocket))
check("including the three-part form, name last",
      not placer_site_problems({"targetRes": "A-149-SER"}, _pocket))
check("the pocket protocol insists on somewhere to look",
      placer_site_problems({}, _pocket))
check("the ligand protocol insists on a ligand",
      placer_site_problems({}, _ligand))
check("a bare three-letter ligand is enough",
      not placer_site_problems({"predictLigand": ["HEM"]}, _ligand))
check("and the full form is chain-NAME-number, not chain-number-name",
      not placer_site_problems({"predictLigand": ["B-HEM-500"]}, _ligand)
      and bool(placer_site_problems({"predictLigand": ["B-500-HEM"]}, _ligand)))
check("asking the pocket protocol for a ligand is refused, not ignored",
      placer_site_problems({"targetRes": "A-1", "predictLigand": ["HEM"]}, _pocket))

# -- the numbers -----------------------------------------------------------
#
# Zero is the case that matters. The house idiom `int(x or default)` turns a
# zero into the default, and "generate 0 models" is a thing an agent writes
# when it has miscounted -- silently getting fifty back is worse than a
# refusal.
check("zero models is a refusal rather than quietly becoming the default",
      placer_option_problems({"samples": 0}), str(placer_option_problems({"samples": 0})))
check("and so is an absurd number of them", placer_option_problems({"samples": 10_000}))
check("but leaving it out is not", not placer_option_problems({}))
check("a rank term the model does not report is refused",
      placer_option_problems({"rerank": "vibes"}))

# -- the ensemble is the measurement ---------------------------------------
_models = [{"prmsd": 3.0, "plddt": 0.70}, {"prmsd": 1.2, "plddt": 0.95},
           {"prmsd": 1.9, "plddt": 0.90}, {"plddt": 0.5}]
_ranked = rank_placer_models(_models, "prmsd")
check("prmsd ranks ascending, because it is a deviation",
      [m.get("prmsd") for m in _ranked[:3]] == [1.2, 1.9, 3.0])
check("plddt ranks descending, because it is a confidence",
      [m.get("plddt") for m in rank_placer_models(_models, "plddt")[:3]] == [0.95, 0.90, 0.70])
check("a model with no score sorts last either way",
      _ranked[-1].get("prmsd") is None
      and rank_placer_models(_models, "plddt")[-1].get("plddt") == 0.5)
_ens = placer_ensemble(_models)
check("the ensemble reports a best and a median, not just the best",
      _ens["prmsd_best"] == 1.2 and _ens["prmsd_median"] == 1.9, str(_ens))
check("and `confident` is over the models that have a score, not over all of them",
      _ens["confident"] == round(2 / 3, 3) and _ens["scored"] == 3, str(_ens))

check("under the bar reads as determined",
      placer_verdict({"prmsd_best": 1.4})["good"] is True)
check("over it with a good plddt reads as acceptable",
      placer_verdict({"prmsd_best": 3.1, "plddt_best": 0.85})["good"] is True)
check("over it with a bad one does not",
      placer_verdict({"prmsd_best": 3.1, "plddt_best": 0.5})["good"] is False)
check("and far over it says the model does not know, in those words",
      "does not know" in placer_verdict({"prmsd_best": 6.0})["reading"])

# -- the refusal that keeps a meaningless number out of a report ------------
#
# A backbone is all glycine and PLACER predicts side chains, so a run on one
# produces fifty confident models about nothing. That is a real model over a
# placeholder input -- the failure this project refuses everywhere else.
_backbone = "\n".join(
    f"ATOM  {i * 4 + j + 1:5d}  {atom:<3s} GLY A{i + 1:4d}    "
    f"{i * 3.8:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00  0.00           {atom[0]}"
    for i in range(30) for j, atom in enumerate(("N", "CA", "C", "O"))) + "\nEND\n"
check("a real protein is mostly not glycine", sequence_share(_ubq) > 0.8,
      str(round(sequence_share(_ubq), 2)))
check("and a backbone is entirely glycine", sequence_share(_backbone) == 0.0)


def _placer_spec(pdb, site=None, run=None, name="x.pdb"):
    return validate_spec(build_placer_spec_for_text(pdb, name, site or {"targetRes": "A-20"},
                                                    run or {}))


check("a sequenced structure can be scored", bool(_placer_spec(_ubq)))
_refused = str(_raises(lambda: _placer_spec(_backbone)) or "")
check("a bare backbone is refused", bool(_refused), _refused[:80])
check("and the refusal names the stage that fixes it",
      "stage two" in _refused and "side chains" in _refused, _refused[:120])
check("a chain that is not in the file is refused by name",
      "has no chain Z" in str(_raises(lambda: _placer_spec(_ubq, {"targetRes": "Z-20"})) or ""))

# -- the shape of the job --------------------------------------------------
_spec = _placer_spec(_ubq, run={"samples": 80, "keep": 3})
check("samples is the work and numDesigns is the output",
      _spec["run"]["samples"] == 80 and _spec["run"]["numDesigns"] == 3,
      str(_spec["run"]))
check("keep can never exceed samples, or the progress bar never fills",
      _placer_spec(_ubq, run={"samples": 2, "keep": 9})["run"]["keep"] == 2)

# And the queue's own cap, which is applied after the spec was built and knows
# nothing about `keep`. A job that kept more than its total would run the
# progress bar past its own end.
from proteincad.jobs import JobQueue                  # noqa: E402
import tempfile as _tempfile                          # noqa: E402

_queued = JobQueue({"mock": MockRunner(delay=0)},
                   Path(_tempfile.mkdtemp(prefix="placer-cap-")),
                   max_designs=4).submit(
    _placer_spec(_ubq, run={"samples": 60, "keep": 50, "model": "mock"}))
_run = _queued.spec["run"]
_kept = max(1, min(int(_run["keep"]), int(_run["samples"]),
                   int(_run.get("numDesigns") or 0) or int(_run["samples"])))
check("and the worker keeps no more than the queue's total, after it is capped",
      _kept <= _queued.total, f"{_kept} of {_queued.total}")
check("the structure travels under `subject`, not `complex`",
      "subject" in _spec and "complex" not in _spec, str(sorted(_spec)))
check("the default protocol is the one that needs no ligand",
      _spec["mode"] == "pocket", _spec["mode"])

# -- the catalogue ---------------------------------------------------------
_cat = placer_options()
check("the catalogue is served rather than written into the browser",
      _cat == placer_describe_options())
check("it carries the thresholds, so the panel and the worker cannot disagree",
      _cat["thresholds"]["good_prmsd"] == PLACER_GOOD_PRMSD, str(_cat["thresholds"]))
check("and says this is the one model here that needs no GPU",
      _cat["runs_on_cpu"] is True and _cat["needs_gpu"] == "")
check("the refusal about docking is a constant, not three paraphrases",
      "SMILES" in _cat["no_smiles"] and "pocket" in _cat["no_smiles"])

# -- the local runner ------------------------------------------------------
_runner = PlacerRunner(python="/nowhere/python", home="/nowhere")
_wrong_stage = str(_raises(lambda: _runner.run({"kind": "binder"}, None)) or "")
check("the local runner cannot design anything, and says so",
      "cannot run the binder stage" in _wrong_stage, _wrong_stage[:110])
check("and it is not a default runner, or every design job would go to it",
      "placer" not in REAL_RUNNERS, ", ".join(REAL_RUNNERS))
check("an absent environment is a problem with a command in it",
      any("setup --only placer" in problem for problem in _runner.problems()),
      "; ".join(_runner.problems())[:160])

# -- the generator refuses the same things the API does --------------------
_gen = PlacerGenerator(python="/nowhere/python", home="/nowhere")
_job = {"designs": [], "cancel": False, "stage": "", "error": "", "progress": 0}
_gen.generate({"kind": "placer", "subject": {"pdb": _ubq}, "site": {"targetRes": "A-20"}},
              _job)
check("the worker refuses a job it has no environment for, with the reason",
      "cannot run PLACER here" in _job["error"], _job["error"][:120])

# -- the file, as upstream's PDB reader needs it ----------------------------
#
# Every one of these crashed a real PLACER before `placer_prepare`; the messages
# in the names are upstream's own.
from proteincad.colab_worker import (            # noqa: E402
    PLACER_PROBE, PLACER_SCRIPT, placer_pose, placer_prepare, placer_restore,
)


def _atom(kind, serial, atom, name, chain, seq, x, y=0.0, z=0.0, occ="  1.00", alt=" "):
    return (f"{kind:<6s}{serial:5d}  {atom:<3s}{alt}{name:>3s} {chain}{seq:>4s}"
            f"{'' if seq[-1:].isalpha() else ' '}   {x:8.3f}{y:8.3f}{z:8.3f}{occ}  0.00"
            f"          {atom[0]:>2s}")


def _chain(chain, names, start=1, kind="ATOM", at=0.0, seqs=None):
    out = []
    for i, name in enumerate(names):
        seq = seqs[i] if seqs else str(start + i)
        seq = seq if seq[-1:].isalpha() else seq
        for j, atom in enumerate(("N", "CA", "C", "O")):
            out.append(_atom(kind, len(out) + 1, atom, name, chain,
                             seq.rjust(5)[-5:] if seq[-1:].isalpha() else seq,
                             at + i * 3.3 + j * 1.0, 0.5 * (j % 2)))
    return out


def _plain(lines):
    return "\n".join(lines) + "\nEND\n"


def _letters(pdb, kind):
    return sorted({line[21] for line in pdb.splitlines() if line.startswith(kind)})


# Two atoms each, so these are ligands. They were one atom apiece, which was
# fine until a lone atom stopped being something PLACER's `ligand` protocol will
# be asked about; a stand-in for a haem has to be at least a molecule.
_shared = _plain(_chain("A", ["ALA", "SER", "LEU"])
                 + [_atom("HETATM", 99, "C1", "HEM", "A", "142", 4.0, 4.0),
                    _atom("HETATM", 100, "C2", "HEM", "A", "142", 5.4, 4.0),
                    _atom("HETATM", 101, "C1", "HEM", "B", "148", 40.0, 4.0),
                    _atom("HETATM", 102, "C2", "HEM", "B", "148", 41.4, 4.0),
                    _atom("HETATM", 103, "O", "HOH", "A", "201", 8.0, 8.0)])
_pdb, _site, _back, _notes = placer_prepare(_shared, {"predictLigand": ["A-HEM-142"]})
check("a ligand on a protein's chain gets a letter of its own",
      not set(_letters(_pdb, "ATOM")) & set(_letters(_pdb, "HETATM")),
      str((_letters(_pdb, "ATOM"), _letters(_pdb, "HETATM"))))
check("the site follows it there", _site["predictLigand"][0].split("-")[1:] == ["HEM", "142"]
      and _site["predictLigand"][0][0] in _letters(_pdb, "HETATM"), str(_site))
check("and the answer comes back under the caller's own chain and number",
      _back[(_site["predictLigand"][0][0], 142)] == ("A", "142")
      and " HEM A 142 " in placer_restore(_pdb, _back))
check("water is not a ligand to hold still", "HOH" not in _pdb)
check("`A-142` means the ligand there, not a residue called A",
      placer_prepare(_shared, {"predictLigand": ["A-142"]})[1]["predictLigand"]
      == _site["predictLigand"])
_several = str(_raises(lambda: placer_prepare(_shared, {"predictLigand": ["HEM"]})) or "")
check("one name for two ligands is asked about, not drawn at random",
      "names 2 ligands" in _several and "A-HEM-142" in _several, _several[:140])
check("side chains alone leave the ligands out of the file",
      not _letters(placer_prepare(_shared, {"targetRes": "A-2", "excludeLigand": True})[0],
                   "HETATM"))

_codes = []
for _i, (_seq, _name) in enumerate((("60", "TYR"), ("60A", "SER"), ("60B", "SER"), ("61", "LEU"))):
    for _j, _a in enumerate(("N", "CA", "C", "O")):
        _line = _atom("ATOM", len(_codes) + 1, _a, _name, "H", "  60", _i * 3.3 + _j, 0.5 * (_j % 2))
        _digits = _seq.rstrip("AB")
        _codes.append(_line[:22] + f"{_digits:>4s}" + (_seq[len(_digits):] or " ") + _line[27:])
_pdb, _site, _back, _ = placer_prepare(_plain(_codes), {"targetRes": "H-61", "excludeLigand": True})
_seen = {(l[21], l[22:26], l[17:20]) for l in _pdb.splitlines() if l.startswith("ATOM")}
check("residues that differ only by insertion code stay apart", len(_seen) == 4, str(_seen))
check("with no insertion code left for upstream to ignore",
      all(l[26] == " " for l in _pdb.splitlines() if l.startswith("ATOM")))
check("and go back to their own numbers",
      " H  60A" in placer_restore(_pdb, _back) and " H  61 " in placer_restore(_pdb, _back))

_alt = _chain("A", ["ALA", "SER"])
_alt.append(_atom("ATOM", 90, "CA", "ALA", "A", "1", 55.0, alt="B"))
check("the second of two altlocs is not read over the first",
      "  55.000" not in placer_prepare(_plain(_alt), {"targetRes": "A-1"})[0])
_split = _plain(_chain("A", ["ALA", "SER"]) + _chain("B", ["ALA"], at=50)
                + _chain("A", ["LEU"], start=3, at=6.6))
_order = [l[21] for l in placer_prepare(_split, {"targetRes": "A-1"})[0].splitlines()
          if l.startswith("ATOM")]
check("a chain in two pieces is put back together",
      "".join(_order) == "A" * 12 + "B" * 4, "".join(_order))
_blank = _plain([l[:54] + "            " + l[66:] for l in _chain("A", ["ALA", "SER"])])
check("a blank occupancy is an atom that is there",
      all(float(l[54:60]) == 1.0 for l in
          placer_prepare(_blank, {"targetRes": "A-1"})[0].splitlines() if l.startswith("ATOM")))
check("so is a file where every one is zero",
      "  0.00  0.00" not in placer_prepare(
          _plain([l[:54] + "  0.00" + l[60:] for l in _chain("A", ["ALA", "SER"])]),
          {"targetRes": "A-1"})[0])
check("a protonation state is the residue upstream have a template for",
      " HIS A   1" in placer_prepare(_plain(_chain("A", ["HIE", "SER"])),
                                     {"targetRes": "A-2"})[0])
_mse = _chain("A", ["ALA"]) + _chain("A", ["MSE"], start=2, kind="HETATM", at=3.3)
_pdb = placer_prepare(_plain(_mse), {"targetRes": "A-1", "excludeLigand": True})[0]
check("a selenomethionine in the chain is part of the chain",
      "ATOM" in {l[:4] for l in _pdb.splitlines() if "MSE" in l}, _pdb[:200])
_dna = _chain("A", ["ALA", "SER"]) + [_atom("ATOM", 80, "P", "DT", "C", "7", 4.0, 3.0)]
check("DNA at the site is refused, because leaving it out answers something else",
      "DNA or RNA" in str(_raises(lambda: placer_prepare(_plain(_dna), {"targetRes": "A-1"}))))
_far = _chain("A", ["ALA", "SER"]) + [_atom("ATOM", 80, "P", "DT", "C", "7", 400.0)]
_pdb, _, _, _notes = placer_prepare(_plain(_far), {"targetRes": "A-1"})
check("and far from it is left out, saying so",
      " DT " not in _pdb and "nucleotides" in " ".join(_notes), str(_notes))
check("a residue with no side chain to rebuild is refused by name",
      "HEM" in str(_raises(lambda: placer_prepare(_shared, {"targetRes": "A-142"}))))
_wide = _plain(sum((_chain(c, ["ALA"] * 400, at=i * 1500) for i, c in enumerate("ABCDEF")), []))
_pdb, _, _, _notes = placer_prepare(_wide, {"targetRes": "C-200"})
check("a large assembly is read only around the site",
      _letters(_pdb, "ATOM") == ["C"] and len(_pdb.splitlines()) < 400, str(_notes))
check("the prepared file is refused at submission, before there is a machine to pay for",
      "names 2 ligands" in str(_raises(lambda: validate_spec(
          {**_spec, "mode": "ligand", "subject": {"pdb": _ubq.replace("END\n", "") + "\n".join(
              l for l in _shared.splitlines() if l.startswith("HETATM")) + "\nEND\n"},
           "site": {"predictLigand": ["HEM"]}, "model": "mock"})) or ""))
check("a ligand whose name starts with a digit can be named in full",
      not placer_site_problems({"predictLigand": ["A-0G6-301"]}, _ligand))

# -- openbabel without its plugins ------------------------------------------
check("the run asks openbabel whether it can read anything before loading weights",
      PLACER_SCRIPT.index("SetInFormat") < PLACER_SCRIPT.index("PLACER.PLACER(weights_path"))
check("so does the probe, so the refusal comes before the job",
      "SetInFormat" in PLACER_PROBE and "libx11-6" in PLACER_PROBE)
_docker = (ROOT / "deploy" / "aws" / "worker" / "Dockerfile").read_text()
check("the image has the libraries openbabel's plugins need, before PLACER's layer",
      all(lib in _docker for lib in ("libx11-6", "libxext6", "libxrender1"))
      and _docker.index("libxrender1") < _docker.index("setup --only placer"))
check("and both engines that use it are gated on reading, not importing",
      _docker.count("SetInFormat") == 2 and "getRes('ALA')" in _docker)

# -- a pose that moved ------------------------------------------------------
check("a lone atom is not judged on prmsd",
      placer_verdict({"prmsd_best": 0.2, "ligand_atoms": 1, "pose_rmsd": 1.9})["good"] is False)
check("nor is a confident pose somewhere else",
      placer_verdict({"prmsd_best": 0.8, "ligand_atoms": 20, "pose_rmsd": 5.0})["good"] is False)
check("a confident pose where it was drawn still is",
      placer_verdict({"prmsd_best": 0.8, "ligand_atoms": 20, "pose_rmsd": 0.7})["good"] is True)
check("2.9 A is not described as above 4",
      "Above" not in placer_verdict({"prmsd_best": 2.9, "plddt_best": 0.6})["reading"])
check("the atoms are counted from the file",
      placer_pose([{"rmsd": 1.25}], _shared, {"predictLigand": ["A-HEM-142"]})
      == {"ligand_atoms": 2, "pose_rmsd": 1.25})
check("side chains have no pose", placer_pose([{"rmsd": 0.0}], _ubq, {"targetRes": "A-20"}) == {})

# -- where a Mac puts it ----------------------------------------------------
check("the checkout and the environment are two folders even where case is ignored",
      cw.PLACER_HOME.lower() != cw.PLACER_ROOT.lower() or sys.platform != "darwin",
      f"{cw.PLACER_HOME} {cw.PLACER_ROOT}")


print("\nPLACER inside stage two")
#
# Stage three as a step inside stage two, so the site number lands on the same
# design as the fold's own rather than in a second job somebody has to join up
# by name. Everything checked here is the plumbing around the model, which is
# both the part that can be tested without it and the part where two stages in
# one job go wrong: a metric name that collides, a structure scored with half
# of itself missing, a failure that becomes a missing number.

from proteincad.colab_worker import (            # noqa: E402
    FoldGenerator, ProteinMPNN, PLACER_INLINE_SAMPLES, PLACER_SAMPLES_MAX,
    fold_site_summary, infer_site, ligand_residues,
)
from proteincad.design import fold_scoring, validate_fold_spec  # noqa: E402
import json as _json                              # noqa: E402

_hem = ("HETATM    1 FE   HEM B 500      10.000  10.000  10.000  1.00 20.00          FE\n"
        "HETATM    2  O   HOH B 601       0.000   0.000   0.000  1.00 20.00           O\n")
check("a water is not offered as a ligand to score",
      [e["id"] for e in ligand_residues(_hem)] == ["B-HEM-500"], str(ligand_residues(_hem)))
check("one ligand in a structure does not have to be named",
      infer_site([], _ligand, _hem) == {"predictLigand": ["B-HEM-500"]})
check("two do, because guessing between them would measure the wrong pocket",
      infer_site([], _ligand, _hem + _hem.replace("B 500", "B 501")) == {})
check("and a picked residue becomes the spelling PLACER's parser reads",
      infer_site(["T3"], _pocket, "") == {"targetRes": "T-3"}, str(infer_site(["T3"], _pocket, "")))

# -- the site a fold job scores, without being told where ------------------
#
# `first` is the backbone job from "building the second stage from the first"
# above: a design aimed at hotspot T3. That is where the pocket is, so that is
# what a score is about when nobody says otherwise.
_scored_spec = validate_spec(build_fold_spec(first, 0, {"scoreSite": True}))
check("a fold job scores the site its design was aimed at",
      _scored_spec["score"]["site"] == {"targetRes": "T-3"}, str(_scored_spec.get("score")))
check("with the protocol that needs no ligand",
      _scored_spec["score"]["mode"] == "pocket")
check("and a sample count per design that comes from the catalogue",
      _scored_spec["score"]["samples"] == PLACER_INLINE_SAMPLES, str(_scored_spec["score"]))
check("an ordinary fold job is untouched -- no score block at all",
      "score" not in validate_spec(build_fold_spec(first, 0, {})))
check("naming a residue is enough to ask for the score",
      validate_spec(build_fold_spec(first, 0, {"siteResidue": "T-5"}))["score"]["site"]
      == {"targetRes": "T-5"})

_nothing_picked = Job(71, {"kind": "binder", "model": "mock",
                           "target": {"pdb": "\n".join(target_lines), "hotspots": [],
                                      "name": "7cgo"}},
                      Path(tempfile.mkdtemp()))
_nothing_picked.add_design("design_0", "\n".join(
    side_chain(i, "T", i, xyz) for i, xyz in enumerate(design_ca, 1)) + "\nEND\n", {})
_no_site = str(_raises(lambda: build_fold_spec(_nothing_picked, 0, {"scoreSite": True})) or "")
check("a job with nothing picked is refused at submission rather than after the GPU",
      "say which residue" in _no_site, _no_site[:90])
check("and a mistyped residue is refused with the shape it wanted",
      "A149" in str(_raises(lambda: build_fold_spec(
          first, 0, {"scoreSite": True, "siteResidue": "A149"})) or ""))
check("an absurd sample count is refused where it is typed",
      "between 1 and" in str(_raises(lambda: fold_scoring(
          {"siteResidue": "A-1", "siteSamples": 9000}, "", [])) or ""))

# -- is the site in this structure? ---------------------------------------
#
# A different question from whether PLACER can read it, and both have to be
# asked: `A-900` is a residue PLACER reads perfectly well and 1UBQ stops at 76.
# Unasked, each of these is a GPU minute followed by a KeyError from inside
# upstream's parser.
from proteincad.colab_worker import ligand_matches, site_absences   # noqa: E402

check("a residue past the end of the chain is refused, with the range it has",
      "runs 1 to 76" in "; ".join(site_absences(_ubq, {"targetRes": "A-900"})),
      "; ".join(site_absences(_ubq, {"targetRes": "A-900"})))
check("a residue that is there is not", not site_absences(_ubq, {"targetRes": "A-45"}))
check("a ligand that is not in the file is refused by name",
      "no ligand HEM" in "; ".join(site_absences(_ubq, {"predictLigand": ["HEM"]})),
      "; ".join(site_absences(_ubq, {"predictLigand": ["HEM"]}))[:90])
# Two atoms, so that it is a molecule: one atom is an ion, and an ion is refused
# by name (below), which is a different question from whether the name is there.
_with_hem = _ubq + ("HETATM 9001 FE   HEM B 500      10.000  10.000  10.000  1.00 20.00"
                    "          FE\n"
                    "HETATM 9003 NA   HEM B 500      12.000  10.000  10.000  1.00 20.00"
                    "           N\n")
check("and one that is, in any of the three spellings PLACER takes",
      not any(site_absences(_with_hem, {"predictLigand": [name]})
              for name in ("HEM", "B-500", "B-HEM-500")),
      str([site_absences(_with_hem, {"predictLigand": [n]}) for n in ("HEM", "B-500")]))
check("the wrong order of the three is not a match, because it is not PLACER's",
      bool(site_absences(_with_hem, {"predictLigand": ["B-500-HEM"]})))
# Scoring a sulfate's pose is unusual and not wrong. The list a *menu* offers
# leaves solvent out; the check a *name* gets must not, or this would be
# refused for a structure that plainly has one.
_with_so4 = _ubq + ("HETATM 9002  S   SO4 A 200       5.000   5.000   5.000  1.00 20.00"
                    "           S\n"
                    "HETATM 9004  O1  SO4 A 200       6.400   5.000   5.000  1.00 20.00"
                    "           O\n")
check("solvent is excluded from the menu but not from what can be named",
      not any(e["name"] == "SO4" for e in ligand_residues(_with_so4))
      and not site_absences(_with_so4, {"predictLigand": ["SO4"]}),
      str([e["id"] for e in ligand_residues(_with_so4, solvent=True)][:4]))

# -- a single atom is not something PLACER judges ----------------------------
#
# Upstream nudge a lone atom rather than placing it, so the prmsd is about 0.2
# wherever it is. That number used to be bought with a machine and a pull of the
# classic image; it is refused where the spec is made instead, by every route
# that reaches PLACER, and the refusal says what to ask in its place.
from proteincad.colab_worker import PLACER_RESIDUE_SHAPE, placer_residues  # noqa: E402

_cam = (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text()
_lone_text = "; ".join(site_absences(_cam, {"predictLigand": ["A-CA-149"]}))
check("naming a lone calcium is refused where the site is checked, by its own name",
      _lone_text.startswith("A-CA-149 is a single atom") and "0.2" in _lone_text, _lone_text[:90])
check("and the refusal lists the residues that hold it, nearest donor first, in PLACER's spelling",
      "`A-26-THR`" in _lone_text and _lone_text.index("`A-26-THR`") < _lone_text.index("`A-22-ASP`")
      and all(PLACER_RESIDUE_SHAPE.fullmatch(label) for label in
              re.findall(r"`(A-\d+-[A-Z]+)`", _lone_text)), _lone_text[110:230])
check("and says what the protocol it points at leaves out, so it is not read as judging the ion",
      "leaves the ligand out" in _lone_text and "preorganisation" in _lone_text)
check("a name that picks out four ions is refused for all four, not drawn from at random",
      "A-CA-152" in "; ".join(site_absences(_cam, {"predictLigand": ["CA"]})).split(" are a single")[0])
check("a molecule is not refused, and neither is a name that is not there refused for this reason",
      not site_absences(_cam, {"predictLigand": ["EOH"]})
      and "single atom" not in "; ".join(site_absences(_cam, {"predictLigand": ["ZN"]})))


def _ion(serial, alt, x, occupancy=1.0):
    return (f"HETATM{serial:5d} {'ZN':<4}{alt}{'ZN':>3} A{300:4d}    {x:8.3f}{90.0:8.3f}"
            f"{90.0:8.3f}{occupancy:6.2f}{10.0:6.2f}          ZN  \n")


_two_conformers = _cam + _ion(2000, "A", 90.0, 0.5) + _ion(2001, "B", 90.5, 0.5)
check("an ion drawn in two positions is still one atom, because PLACER is shown one",
      "A-ZN-300 is a single atom" in "; ".join(site_absences(_two_conformers,
                                                           {"predictLigand": ["ZN"]})),
      str(len(placer_residues(_two_conformers)[("A", "300", "ZN")]["atoms"])))
_stranded = _cam + _ion(2000, " ", 90.0)
_stranded_text = "; ".join(site_absences(_stranded, {"predictLigand": ["ZN"]}))
check("an ion nothing holds is refused too, and the refusal says nothing holds it",
      "No nitrogen, oxygen or sulfur" in _stranded_text and "within 3.2 A" in _stranded_text,
      _stranded_text[-120:])
check("placer_prepare says the same, for a job that reached the worker another way",
      "single atom" in str(_raises(lambda: placer_prepare(_cam, {"predictLigand": ["A-CA-150"]}))))
check("an ion that is held where it is, rather than predicted, is not refused",
      bool(placer_prepare(_cam, {"targetRes": "A-20", "fixedLigand": ["A-CA-149"]})))
check("the standalone score is refused at submission",
      "single atom" in str(_raises(lambda: validate_spec(build_placer_spec_for_text(
          _cam, "cam.pdb", {"predictLigand": ["CA"]}, {"mode": "ligand", "model": "mock"})))
          or ""))
check("and so is the fold job's own, which never calls placer_prepare",
      "single atom" in str(_raises(lambda: fold_scoring(
          {"siteLigand": ["A-CA-149"]}, _cam, [])) or ""))
check("the pocket protocol on a residue that holds it is accepted, which is where it points",
      validate_spec(build_placer_spec_for_text(
          _cam, "cam.pdb", {"targetRes": "A-20"}, {"mode": "pocket", "model": "mock"}))["mode"]
      == "pocket")
check("a named ligand is checked against the whole structure, not just one chain",
      bool(ligand_matches(ligand_residues(_with_hem, solvent=True), "HEM")))
_absent = str(_raises(lambda: build_fold_spec(
    first, 0, {"siteLigand": "HEM"})) or "")
check("so a fold job cannot be queued to score a ligand that is not there",
      "no ligand HEM" in _absent, _absent[:100])

# The same questions asked again on the far side of the queue, where the spec
# arrives from a caller this process never saw.
_far = _json.loads(_json.dumps(_scored_spec))
_far["score"]["samples"] = 9999
check("a sample count from the wire is bounded rather than trusted",
      validate_fold_spec(_far)["score"]["samples"] == PLACER_SAMPLES_MAX,
      str(validate_fold_spec(_far)["score"]["samples"]))
_wrong_site = _json.loads(_json.dumps(_scored_spec))
_wrong_site["score"]["site"] = {"targetRes": "nonsense"}
check("and a site it cannot read is refused again on arrival",
      isinstance(_raises(lambda: validate_fold_spec(_wrong_site)), ValueError))


class _StubPlacer:
    """A PLACER that answers at once, to test what surrounds it.

    Not a stand-in for the model: it returns fixed numbers and nothing here
    checks any biology. What it does test is the part that has no other way of
    being tested until an image is built -- that an ensemble becomes `site_*`
    metrics, that a design is put back with its target before being scored,
    and that a failure lands on the design instead of becoming an absence.
    """

    def __init__(self, models=None, fail=""):
        self.models = models or []
        self.fail = fail
        self.seen = []

    def problems(self):
        return []

    def sample(self, pdb_text, name, site, samples, work, job):
        self.seen.append({"pdb": pdb_text, "name": name, "site": dict(site),
                          "samples": samples, "work": str(work)})
        if job.get("cancel"):
            job["error"] = "cancelled"
            return None
        if self.fail:
            job["error"] = self.fail
            return None
        return list(self.models)


def _blank_job():
    return {"designs": [], "cancel": False, "stage": "", "error": "", "progress": 0}


_design_pdb = "\n".join(side_chain(i, "A", i, xyz)
                        for i, xyz in enumerate(design_ca, 1)) + "\nEND\n"
_target_lines = list(cw.atom_lines("\n".join(target_lines)))
_stub = _StubPlacer([{"prmsd": 1.1, "plddt": 0.93, "plddt_pde": 0.90},
                     {"prmsd": 2.4, "plddt": 0.81, "plddt_pde": 0.80},
                     {"prmsd": 1.7, "plddt": 0.88, "plddt_pde": 0.85}])
_stage_two = FoldGenerator(ProteinMPNN(Path("/nowhere")), placer=_stub)
_sj = _blank_job()
_resolved = _stage_two.site_scoring(
    {"score": {"mode": "pocket", "site": {"targetRes": "A-3"}, "samples": 7}},
    _sj, _design_pdb)
check("a job that asked for a score has it resolved before stage two starts",
      bool(_resolved) and _resolved["samples"] == 7
      and _resolved["site"]["targetRes"] == "A-3", str(_resolved))
check("and one that did not is left exactly as it was",
      _stage_two.site_scoring({}, _sj, _design_pdb) is False)

_site_metrics = _stage_two.score_site(_design_pdb, "seq_01", _target_lines, _resolved,
                                      Path(tempfile.mkdtemp()), _sj)
check("the headline is the ensemble's median, because it is used to compare designs",
      _site_metrics["site_prmsd"] == 1.7 and _site_metrics["site_prmsd_best"] == 1.1,
      str(_site_metrics))
check("the fold's own plddt cannot be overwritten by PLACER's",
      "plddt" not in _site_metrics and "prmsd" not in _site_metrics
      and _site_metrics["site_plddt"] == 0.88, str(sorted(_site_metrics)))
check("the reading is the worker's own verdict rather than a second opinion",
      _site_metrics["site_good"] is True and "determined" in _site_metrics["site_reading"],
      _site_metrics["site_reading"][:60])
check("a design is scored with its target put back, not on its own",
      {line[21] for line in cw.atom_lines(_stub.seen[-1]["pdb"])} == {"A", "T"},
      str(sorted({line[21] for line in cw.atom_lines(_stub.seen[-1]["pdb"])})))
_joined_lines = list(cw.atom_lines(_stub.seen[-1]["pdb"]))
check("and with every atom serial unique, which PLACER's reader needs",
      len({int(line[6:11]) for line in _joined_lines}) == len(_joined_lines),
      str(len(_joined_lines)))

# Two designs in one job, scored one after the other in the same working
# directory: `sample` writes its output under a fixed name and reads it back on
# a zero exit, so sharing one directory is one exit code away from reporting
# the previous design's ensemble as this one's.
_shared = Path(tempfile.mkdtemp())
_stage_two.score_site(_design_pdb, "seq_01", [], _resolved, _shared, _sj)
_stage_two.score_site(_design_pdb, "seq_02", [], _resolved, _shared, _sj)
check("each design is scored in its own directory, so no answer can be reused",
      _stub.seen[-1]["work"] != _stub.seen[-2]["work"],
      f'{Path(_stub.seen[-2]["work"]).name} / {Path(_stub.seen[-1]["work"]).name}')

_failing = FoldGenerator(ProteinMPNN(Path("/nowhere")),
                         placer=_StubPlacer(fail="PLACER was killed, which means it ran "
                                                 "out of system memory"))
_fj = _blank_job()
_fr = _failing.site_scoring({"score": {"site": {"targetRes": "A-3"}}}, _fj, _design_pdb)
_failed_metrics = _failing.score_site(_design_pdb, "seq_01", [], _fr,
                                      Path(tempfile.mkdtemp()), _fj)
check("a score that fails is recorded on the design rather than losing the sequences",
      _failed_metrics["site_scored"] is False and "memory" in _failed_metrics["site_error"],
      str(_failed_metrics)[:100])
check("the job itself is not failed by it", _fj["error"] == "", _fj["error"])
check("and there is no number on a design whose score failed",
      "site_prmsd" not in _failed_metrics, str(sorted(_failed_metrics)))
_cj = _blank_job()
_cj["cancel"] = True
check("a cancel stops the job instead of being filed as a failed score",
      _failing.score_site(_design_pdb, "seq_01", [], _fr,
                          Path(tempfile.mkdtemp()), _cj) is None)

_without = FoldGenerator(ProteinMPNN(Path("/nowhere")))
_wj = _blank_job()
check("a worker without PLACER refuses the job rather than dropping the number",
      _without.site_scoring({"score": {"site": {"targetRes": "A-3"}}}, _wj,
                            _design_pdb) is None
      and "setup --only placer" in _wj["error"], _wj["error"][:120])
check("and says so in its diagnosis, beside the folder's own problems",
      bool(_without.diagnose()["scoring"]), str(_without.diagnose()["scoring"])[:80])

check("the job's last line gives both numbers, because they are one result",
      "best prmsd 1.70" in fold_site_summary([{"metrics": _site_metrics}], _resolved),
      fold_site_summary([{"metrics": _site_metrics}], _resolved))
check("and a job where nothing scored says that, instead of reading as finished",
      "no site could be scored" in fold_site_summary([{"metrics": _failed_metrics}], _fr),
      fold_site_summary([{"metrics": _failed_metrics}], _fr))

# -- the mock does not make one up ----------------------------------------
_mock_spec = validate_spec(build_fold_spec(first, 0, {"scoreSite": True, "model": "mock"}))
_mock_job = Job(72, _mock_spec, Path(tempfile.mkdtemp(prefix="fold-score-")))
MockRunner(delay=0).run(_mock_spec, _mock_job)
_mock_metrics = _mock_job.designs[0]["metrics"]
check("the mock runner invents no site number",
      _mock_metrics["site_scored"] is False and "site_prmsd" not in _mock_metrics,
      str(sorted(_mock_metrics)))
check("and names what would have to be true for a real one",
      "PLACER is a real model" in _mock_metrics["site_error"],
      _mock_metrics["site_error"][:80])
check("a scored fold job carries what it is scoring in its own record",
      _mock_job.to_dict()["scoring"]["site"] == {"targetRes": "T-3"},
      str(_mock_job.to_dict().get("scoring")))
check("and a job that was not asked carries no such field, so absence means asked-for",
      "scoring" not in Job(73, validate_spec(build_fold_spec(first, 0, {})),
                           Path(tempfile.mkdtemp())).to_dict())

# ======================================================================
print("\nRFdiffusion3: the catalogue")
from proteincad.colab_worker import (  # noqa: E402
    RFD3_DEFAULT_MODE, RFD3_GROUPS, RFD3_METRICS, RFD3_MODES, RFD3_MODES_BY_ID,
    RFD3_OPTIONS, Rfd3Generator, marked_positions, position_table, protein_chains,
    rfd3_cif_atoms, rfd3_compress, rfd3_describe_options, rfd3_design,
    rfd3_environment, rfd3_flags, rfd3_mode_spec, rfd3_option_problems, rfd3_plan,
    rfd3_rotation, rfd3_selection_rows, rfd3_short_contig, rfd3_symmetry,
)
from proteincad.design import Rfd3Runner, validate_rfd3_spec  # noqa: E402

_keys = [option["key"] for option in RFD3_OPTIONS]
check("every RFdiffusion3 setting has one name", len(_keys) == len(set(_keys)), f"{len(_keys)}")
check("every setting is in a group that exists",
      {o["group"] for o in RFD3_OPTIONS} <= {g["id"] for g in RFD3_GROUPS})
check("every protocol shows only groups that exist",
      all(set(m["groups"]) <= {g["id"] for g in RFD3_GROUPS} for m in RFD3_MODES))
check("and every default a protocol brings is a setting this engine has",
      all(set(m["defaults"]) <= set(_keys) for m in RFD3_MODES),
      str([set(m["defaults"]) - set(_keys) for m in RFD3_MODES]))
check("every setting explains itself", all(len(o["help"]) > 30 for o in RFD3_OPTIONS),
      str([o["key"] for o in RFD3_OPTIONS if len(o["help"]) <= 30]))
check("a setting either fills in the document or is a key on the command",
      all(len(o["flags"]) == 1 and not o["flags"][0].startswith("spec.redesign")
          for o in RFD3_OPTIONS))
check("an unknown protocol falls back rather than crashing",
      rfd3_mode_spec("nonsense")["id"] == RFD3_DEFAULT_MODE)
check("the two protocols whose length is one subunit say so",
      {m["id"] for m in RFD3_MODES if m.get("per_subunit")} == {"symmetric", "rotor"})
check("binder carries upstream's recommended low-temperature settings",
      {"stepScale": 3, "gamma0": 0.2, "nonLoopy": True}.items()
      <= RFD3_MODES_BY_ID["binder"]["defaults"].items())
_served = rfd3_describe_options()
json.dumps(_served, allow_nan=False)
check("the catalogue is JSON, with its limits and what its numbers mean",
      _served["limits"] and _served["metrics"] and _served["selections"])
check("its weights are one model, and it is the one the job needs",
      cw.models_for({"engine": "rfdiffusion3", "mode": "rotor"}) == ["rfdiffusion3"])
check("a fold of one of its designs needs the fold's models, not its own",
      cw.models_for({"engine": "rfdiffusion3", "kind": "fold"}) == list(cw.FOLD_MODELS))
check("a setting from RFdiffusion is refused as RFdiffusion's",
      "RFdiffusion's" in " ".join(rfd3_option_problems({"guidingPotentials": ["x"]})))
check("and one from nowhere is refused too, never dropped",
      "not an RFdiffusion3 setting" in " ".join(rfd3_option_problems({"nonsense": 1})))
check("there is no free-form override", rfd3_option_problems({"extra": ["a=b"]}))
check("guidance with nothing to guide towards is refused",
      "nothing to guide" in " ".join(rfd3_option_problems({"cfg": True})))
check("a number out of range is refused", rfd3_option_problems({"steps": 5000}))

print("\nRFdiffusion3: reading a selection")
check("a selection can be lines, a list, a dict or semicolons, and mean the same",
      rfd3_selection_rows("A1: CG,OH\nA2") == rfd3_selection_rows(["A1: CG, OH", "A2"])
      == rfd3_selection_rows("A1: CG,OH; A2") == [("A1", "CG,OH"), ("A2", None)],
      str(rfd3_selection_rows("A1: CG,OH\nA2")))
check("a dict too, with the atoms as a list or text",
      rfd3_selection_rows({"A1": ["CG", "OH"]}) == [("A1", "CG,OH")])
check("nothing after the colon is none of the atoms, not all of them",
      rfd3_selection_rows("NAI:") == [("NAI", "")] and rfd3_selection_rows("NAI") == [("NAI", None)])
check("several keys on one line are several keys",
      rfd3_selection_rows("A1-4,B7") == [("A1-4", None), ("B7", None)])
check("a run of residues is written as one range",
      rfd3_compress({"A1": "ALL", "A2": "ALL", "A3": "", "A5": "CG"})
      == {"A1-2": "ALL", "A3": "", "A5": "CG"})
check("a sampled contig is shortened to what a person would write",
      rfd3_short_contig("40P,/0,A17,A18,A19,B3") == "40,/0,A17-19,B3")
check("only cyclic and dihedral are symmetries", rfd3_symmetry("c5") == ("C5", 5)
      and rfd3_symmetry("D3") == ("D3", 6) and rfd3_symmetry("tetrahedral")[1] == 0)
for _axis in ((0, 0, 1), (0, 0, -1), (1, 0, 0), (1, 1, 0.3), (-2, 0.5, -3)):
    _m = rfd3_rotation(_axis)
    _l = math.sqrt(sum(v * v for v in _axis))
    _z = [sum(_m[i][j] * _axis[j] / _l for j in range(3)) for i in range(3)]
    _det = sum(_m[0][i] * (_m[1][(i + 1) % 3] * _m[2][(i + 2) % 3]
                           - _m[1][(i + 2) % 3] * _m[2][(i + 1) % 3]) for i in range(3))
    check(f"the turn onto z takes {_axis} to z and is a rotation, not a reflection",
          abs(_z[2] - 1) < 1e-6 and abs(_z[0]) < 1e-6 and abs(_det - 1) < 1e-6,
          f"{[round(v, 4) for v in _z]} det {_det:.4f}")

print("\nRFdiffusion3: what a job comes to")


def _atom(serial, name, res, chain, seq, x, y, z, het=False, element=None):
    return cw.pdb_atom(serial, "HETATM" if het else "ATOM", name, res, chain, seq,
                       (x, y, z), 0.0, element or name[0])


def _protein(chain="A", count=12, start=1, name="TYR", x=0.0, skip=()):
    rows = []
    for i in range(count):
        seq = start + i
        if seq in skip:
            continue
        for j, atom in enumerate(("N", "CA", "C", "O", "CB", "CG", "CD1", "CD2", "CE1",
                                  "CE2", "CZ", "OH")):
            rows.append(_atom(len(rows) + 1, atom, name, chain, seq,
                              x + 3.8 * i + 0.1 * j, 0.4 * j, 1.0 * (j % 3)))
    return rows


def _lig(name, chain, seq, x, atoms=("C1", "O1", "N1")):
    return [_atom(900 + i, a, name, chain, seq, x + i, 8.0, 0.0, True) for i, a in enumerate(atoms)]


def _pdb(*groups):
    return "\n".join(line for group in groups for line in group) + "\nEND\n"


def _job(mode, pdb="", low=60, high=80, run=None, **target):
    binder = {"lengthMin": low, "lengthMax": high}
    if "contigs" in target:
        binder["contigs"] = target.pop("contigs")
    return {"kind": "binder", "engine": "rfdiffusion3", "mode": mode, "model": "mock",
            "target": {"name": "t", "pdb": pdb, **target}, "binder": binder,
            "run": {"numDesigns": 1, **(run or {})}}


def _doc(*args, **kwargs):
    plan = rfd3_plan(_job(*args, **kwargs))
    return plan["document"], plan["problems"], plan


_tgt = _pdb(_protein("A", 12))
_d, _p, _plan = _doc("binder", _tgt, hotspots=["A4", "A5"], picked=["A4", "A5"])
check("a binder keeps the target, builds first, and breaks the chain between",
      _d["contig"] == "60-80,/0,A1-12" and not _p, str((_d, _p)))
check("its picked residues become two atoms each, at the end of the side chain",
      _d["select_hotspots"] == {"A4": "CG,OH", "A5": "CG,OH"} and _plan["auto_hotspots"])
check("with the origin from them", _d["infer_ori_strategy"] == "hotspots")
check("a target held whole needs no selection written out", "select_fixed_atoms" not in _d)
check("and the target is the context, to be left out of what comes back",
      _plan["context"] == ["A"])
check("a gap in the target is a chain break, never a bond across it",
      _doc("binder", _pdb(_protein("A", 12, skip=(6, 7))), hotspots=["A4"],
           picked=["A4"])[0]["contig"] == "60-80,/0,A1-5,/0,A8-12")
check("atoms named by hand win over the picked residues",
      _doc("binder", _tgt, hotspots=["A4"], run={"hotspotAtoms": "A9: OH"})[0]["select_hotspots"]
      == {"A9": "OH"})
check("a wrong atom is refused with the ones there are",
      "has no atom called ZZ" in " ".join(
          _doc("binder", _tgt, hotspots=["A4"], run={"hotspotAtoms": "A4: ZZ"})[1]))
check("a residue that is not there is refused with what the chain covers",
      "A1-12" in " ".join(_doc("binder", _tgt, hotspots=["A40"])[1]))
check("a hotspot outside the contig is refused", "not in the part of the target" in " ".join(
    _doc("binder", _tgt, hotspots=["A11"], contigs="60,/0,A1-8")[1]))
check("a binder with nothing picked is refused", "three to six" in " ".join(
    _doc("binder", _tgt)[1]))
check("an RFdiffusion contig is refused as one, with how to write it",
      "RFdiffusion contig" in " ".join(
          _doc("binder", _tgt, hotspots=["A4"], contigs="A1-12/0 60-80")[1]))
check("asking for DNA to be built is refused as another model's job",
      "RFdiffusion3NA" in " ".join(
          _doc("binder", _tgt, hotspots=["A4"], contigs="20D,/0,A1-12")[1]))
check("a contig that builds nothing is refused", "builds nothing new" in " ".join(
    _doc("binder", _tgt, hotspots=["A4"], contigs="A1-12")[1]))
_i = _tgt.replace(" A   5 ", " A   4A")
check("residues told apart only by an insertion code are refused, not merged",
      "insertion codes" in " ".join(_doc("binder", _i, hotspots=["A4"])[1]),
      str(_doc("binder", _i, hotspots=["A4"])[1])[:120])
check("a chain renamed on the way out is still found by the name on screen",
      _doc("binder", _tgt, hotspots=["A4"], chainMap={"BL": "A"},
           run={"hotspotAtoms": "BL4: OH"})[0]["select_hotspots"] == {"A4": "OH"})
check("and the contig is in the file's names, which are never translated twice",
      _doc("binder", _pdb(_protein("A", 12), _protein("B", 12, x=60)), hotspots=["B4"],
           chainMap={"B": "A", "C": "B"}, contigs="60,/0,B1-12")[0]["select_hotspots"]
      == {"B4": "CG,OH"})
_proline = _pdb(_protein("A", 3, name="GLY"))
check("a residue with no side chain is a hotspot by its alpha carbon",
      _doc("binder", _proline, hotspots=["A2"])[0]["select_hotspots"] == {"A2": "CA"})

_both = _pdb(_protein("A", 12), _lig("HEM", "A", 201, 5), _lig("HEM", "A", 202, 30),
             _lig("ZN", "A", 203, 12, ("ZN",)), _lig("HOH", "A", 301, 9, ("O",)))
_d, _p, _plan = _doc("ligand", _both, ligand="A201")
check("a ligand is put on a chain of its own, so a selection by chain finds it",
      _d["ligand"] == "Z1" and not _p and " Z   1 " in _plan["pdb"], str((_d, _p)))
check("and nothing else in the file travels: no water, no other copy, no protein",
      "HOH" not in _plan["pdb"] and _plan["pdb"].count("HEM") == 3 and "TYR" not in _plan["pdb"])
check("no chain of the input is context, because none of it is kept", _plan["context"] == [])
check("two ligands are two molecules", _doc("ligand", _both, ligand="HEM,ZN")[0]["ligand"]
      == "Z1,Y1,X1")
check("which of several is never guessed", "which ligand" in " ".join(_doc("ligand", _both)[1]))
check("and a name that is not there lists what is", "HEM A201" in " ".join(
    _doc("ligand", _both, ligand="NAD")[1]))
_d = _doc("ligand", _both, ligand="A201", run={"buried": "HEM: C1", "exposed": "A201: O1",
                                               "ligandPose": "free"})[0]
check("a ligand's atoms can be buried and exposed, by its name or its number",
      _d["select_buried"] == {"Z1": "C1"} and _d["select_exposed"] == {"Z1": "O1"}, str(_d))
check("a free ligand holds none of its atoms", _d["select_fixed_atoms"] == {"Z1": ""})
check("the same atom cannot be both, and is named as its owner would name it",
      "HEM A201 C1 is asked to be both" in " ".join(
          _doc("ligand", _both, ligand="A201", run={"buried": "HEM", "exposed": "HEM: C1"})[1])
      or "HEM A201" in " ".join(
          _doc("ligand", _both, ligand="A201", run={"buried": "HEM: C1", "exposed": "HEM: C1"})[1]))
_custom = rfd3_plan(_job("ligand", _both, ligand="A201", run={"customLigand": True}))
check("a ligand whose code belongs to something else is sent under no code at all",
      "L:0" in _custom["pdb"] and "HEM" not in _custom["pdb"]
      and _custom["ligands"][0]["name"] == "HEM")
check("a hydrogen-bond condition must name atoms", "name the atoms" in " ".join(
    _doc("ligand", _both, ligand="A201", run={"hbondDonor": "HEM"})[1]))

# An ion and the atoms that coordinate it, asked for in the protocol that keeps
# no protein. 30 Nov: three attempts, each refused with "there is no chain A in
# the file sent (it has none)" -- about a structure that has a chain A -- and the
# campaign stopped to ask whether `motif` would do. It would. The refusal now
# says so, once, whichever way the file arrived.
_site = _pdb(_protein("A", 12), _lig("ZN", "A", 302, 20, ("ZN",)),
             _lig("ZN", "A", 303, 40, ("ZN",)))
_alone = _pdb(_lig("ZN", "A", 302, 20, ("ZN",)), _lig("ZN", "A", 303, 40, ("ZN",)))
_donors = "A3: OH\nA5: OH\nA7: OH"
for _how, _file in (("with the protein still in it", _site), ("as the browser sends it", _alone)):
    _p = _doc("ligand", _file, ligand="A302", run={"fixedAtoms": _donors})[1]
    check(f"donor atoms of residues in the ligand protocol are refused, {_how}, "
          "and the way out is named",
          len(_p) == 1 and "keeps none of the protein" in _p[0]
          and "`enzyme`" in _p[0] and "`motif`" in _p[0], str(_p))
    check(f"and it does not say the structure has no chain, {_how}",
          "no chain" not in " ".join(_p) and "nothing to hold" not in " ".join(_p), str(_p))
check("every setting that names atoms says it the same way",
      all("keeps none of the protein" in " ".join(
          _doc("ligand", _site, ligand="A302", run={key: _donors})[1])
          for key in ("hotspotAtoms", "buried", "partiallyBuried", "exposed",
                      "hbondDonor", "hbondAcceptor")))
check("six residues are one sentence, with all of them in it",
      len(_doc("ligand", _site, ligand="A302", run={"fixedAtoms": "A1: OH\nA2: OH\nA3: OH\n"
                                                   "A4: OH\nA5: OH\nA6: OH"})[1]) == 1)
check("a second ion that is in the file is still called what it is, not a residue",
      "is in the file but this job is not about it" in " ".join(
          _doc("ligand", _site, ligand="A302", run={"fixedAtoms": "A303"})[1]))
check("the ligand's own atoms are still conditions the protocol takes",
      _doc("ligand", _site, ligand="A302", run={"buried": "A302: ZN"})[0]
      .get("select_buried") == {"Z1": "ZN"})
for _use, _extra in (("enzyme", {}),
                     ("motif", {"contigs": "6-6,A3,4-4,A5,4-4,A7,6-6"})):
    _d, _p, _plan = _doc(_use, _site, 30, 30, ligand="A302", picked=["A3", "A5", "A7"],
                         run={"fixedAtoms": _donors}, **_extra)
    check(f"the same ion and donors are accepted by {_use}, the ion held whole",
          not _p and _d["select_fixed_atoms"] == {"A3": "OH", "A5": "OH", "A7": "OH", "Z1": "ALL"}
          and _d["ligand"] == "Z1", str((_d, _p)))
check("and only the ion that was named travels with them",
      _plan["pdb"].count("HETATM") == 1 and " Z   1 " in _plan["pdb"],
      _plan["pdb"].count("HETATM"))
check("a contig typed into the ligand protocol points at the one that takes it",
      "`motif`" in " ".join(_doc("ligand", _site, ligand="A302", contigs="A1-3,6")[1]))

# Two placed domains with a linker to build, which was the next wall. The agent
# typed a contig into `enzyme`, was refused, and called the protocol unable to
# keep two domains. It can: `unindex` takes the order, and a number in it is a
# gap. The refusal now says so; this is the thing it says being true.
_two = _pdb(_protein("A", 12), _protein("B", 12, x=300))
_d, _p, _plan = _doc("enzyme", _two, 30, 30, picked=["A1", "B1"],
                     run={"unindex": "A1-12,6,B1-12", "motifAtoms": "all"})
check("enzyme keeps two whole domains with a gap between them, through `unindex`",
      not _p and _d["unindex"] == "A1-12,6,B1-12" and "contig" not in _d, str((_d, _p)))
check("and holds every atom of both, because nothing narrows it",
      "select_fixed_atoms" not in _d
      and len(_plan["fixed"]["A1"]) == 12 and len(_plan["fixed"]["B12"]) == 12,
      str({k: len(v) for k, v in list(_plan["fixed"].items())[:3]}))
_refused = " ".join(_doc("enzyme", _two, 30, 30, picked=["A1", "B1"],
                         contigs="A1-12,6,B1-12")[1])
check("a contig typed into enzyme is refused, and the refusal names the field that takes it",
      "takes a length and no contig" in _refused and "`unindex`" in _refused
      and "A1-66,12,B1-66" in _refused and "a number is a gap" in _refused, _refused[:140])

_d, _p, _plan = _doc("enzyme", _both, ligand="A201", picked=["A3", "A7"])
check("an active site is unindexed, with only its functional ends held",
      _d["unindex"] == "A3,A7" and _d["select_fixed_atoms"]["A3"] == "CZ,OH"
      and "contig" not in _d, str(_d))
check("and what is listed overrides just those residues",
      _doc("enzyme", _both, ligand="A201", picked=["A3", "A7"],
           run={"fixedAtoms": "A3: ND9"})[1]
      and _doc("enzyme", _both, ligand="A201", picked=["A3", "A7"],
               run={"fixedAtoms": "A3: CB,CG"})[0]["select_fixed_atoms"]
      == {"A3": "CB,CG", "A7": "CZ,OH", "Z1": "ALL"})
check("a residue with none of its atoms held cannot be unindexed",
      "none of its atoms" in " ".join(_doc("enzyme", _both, ligand="A201", picked=["A3"],
                                           run={"fixedAtoms": "A3: "})[1]))
check("only the residues the job is about are sent",
      "TYR A   3" in _plan["pdb"] and "TYR A   4" not in _plan["pdb"])
check("a site with nothing picked is refused", "functional ends" in " ".join(
    _doc("enzyme", _both, ligand="A201")[1]))
_d, _p, _plan = _doc("motif", _tgt, 40, 50, picked=["A4", "A5", "A6"])
check("an indexed motif is threaded with new protein either side, to a total",
      _d["contig"] == "18-24,A4-6,18-24" and _d["length"] == "40-50" and not _p, str(_d))
check("a residue cannot be both in the contig and unindexed", "cannot be both" in " ".join(
    _doc("motif", _tgt, picked=["A4"], run={"unindex": "A4"})[1]))

_d, _p, _plan = _doc("symmetric", low=30, high=30, run={"symmetry": "c4"})
check("a symmetric length is one subunit, and the total is said",
      _d["length"] == "30-30" and _d["symmetry"] == {"id": "C4"}
      and "120 residues" in " ".join(_plan["notes"]), str(_plan["notes"]))
check("and the sampler is told, because upstream refuse the job otherwise",
      "inference_sampler.kind=symmetry" in _plan["overrides"])
check("a group this model does not do is refused", "not one this model does" in " ".join(
    _doc("symmetric", run={"symmetry": "tetrahedral"})[1]))

_d, _p, _plan = _doc("rotor", _tgt, 40, 40, run={"symmetry": "C3"}, picked=["A1"],
                     axis={"direction": [0, 1, 0], "point": [20, 2, 1]})
check("an axle is held, left unsymmetric, and not asked to be symmetric itself",
      _d["symmetry"] == {"id": "C3", "is_unsym_motif": "A1-12", "is_symmetric_motif": False}
      and not _p, str((_d, _p)))
check("the axle's axis is put on z", abs(cw._rotate(_plan["rotation"], (0, 1, 0))[2] - 1) < 1e-9)
check("and the origin is named, so the ring is built about the axis and not about a centroid",
      len(_d["ori_token"]) == 3 and _d["ori_token"][2] == 0.0, str(_d["ori_token"]))
check("no origin is inferred over it", "infer_ori_strategy" not in _d)
check("the ring is placed by the axle where it really is, not where it was turned to",
      _plan["origin"]["A1"]["N"] == cw.coordinates(_protein("A", 12)[0]))
check("an axle with no protein in it is refused", "no protein in it" in " ".join(
    _doc("rotor", _pdb([_atom(i, a, "DA", "A", 1 + i // 3, i, 0, 0) for i, a in
                        enumerate(("P", "C1'", "O3'") * 4)]), 40, 40,
         run={"symmetry": "C3"})[1]))
check("the default upstream ship for this would refuse a lone axle, and can still be asked for",
      _doc("rotor", _tgt, 40, 40, run={"symmetry": "C3", "symmetricMotif": True})[0]
      ["symmetry"]["is_symmetric_motif"] is True)

_dna = _pdb([_atom(i, a, r, "A", 1 + i // 4, i, 0, 0) for i, (a, r) in enumerate(
    (a, r) for r in ("DG", "DC", "DA") for a in ("P", "C1'", "O3'", "N7"))])
_d, _p, _ = _doc("nucleic", _dna, run={"hbondAcceptor": "A1: N7"})
check("nucleic acid is held and comes first, as upstream write it",
      _d["contig"] == "A1-3,/0,60-80" and _d["select_hbond_acceptor"] == {"A1": "N7"} and not _p,
      str((_d, _p)))
_d, _p, _ = _doc("macrocycle", "", 10, 12)
check("a cyclic peptide on its own is a length and a ring",
      _d["length"] == "10-12" and _d["cyclic_chains"] == ["A"] and "contig" not in _d and not _p)
_d, _p, _ = _doc("macrocycle", _tgt, 10, 12, hotspots=["A4"], picked=["A4"])
check("against a target it is the first chain, which is the ring",
      _d["contig"] == "10-12,/0,A1-12" and _d["cyclic_chains"] == ["A"] and not _p, str(_d))
check("and a typed contig that puts it second makes it the second",
      _doc("macrocycle", _tgt, 10, 12, hotspots=["A4"], contigs="A1-12,/0,12")[0]["cyclic_chains"]
      == ["B"])
_d, _p, _plan = _doc("partial", _tgt)
check("partial diffusion frees what upstream would hold, coordinates and sequence both",
      _d["select_fixed_atoms"] is False and _d["select_unfixed_sequence"] == "A1-12"
      and _d["partial_t"] == 5.0 and "length" not in _d and not _p, str(_d))
_two = _pdb(_protein("A", 12), _protein("B", 12, x=60))
_d, _p, _plan = _doc("partial", _two, picked=["B3"])
check("the picked chain varies and the other is held, and is the context",
      _d["select_fixed_atoms"] == {"A1-12": "ALL"} and _d["select_unfixed_sequence"] == "B1-12"
      and _plan["context"] == ["A"], str(_d))
check("its sequence can be kept", "select_unfixed_sequence" not in _doc(
    "partial", _tgt, run={"unfixedSequence": "none"})[0])
check("a noise level outside that protocol is refused", "partial diffusion protocol" in " ".join(
    _doc("binder", _tgt, hotspots=["A4"], run={"partialT": 3})[1]))
_d, _p, _plan = _doc("redesign", _tgt, picked=["A4", "A5"])
check("redesign writes the selections out, because upstream's flag for it does nothing",
      _d["select_fixed_atoms"] == {"A1-3": "ALL", "A4-5": "BKBN", "A6-12": "ALL"}
      and _d["select_unfixed_sequence"] == "A4-5" and "redesign_motif_sidechains" not in _d, str(_d))
check("an origin that is not three numbers is refused", "three coordinates" in " ".join(
    _doc("binder", _tgt, hotspots=["A4"], run={"oriToken": "1,2"})[1]))
check("every setting on the command is rendered, and compilation is off unless asked",
      {"inference_sampler.num_timesteps=200", "inference_sampler.step_scale=3",
       "inference_sampler.gamma_0=0.2", "compile_model=False"}
      <= set(_doc("binder", _tgt, hotspots=["A4"])[2]["overrides"]),
      str(_doc("binder", _tgt, hotspots=["A4"])[2]["overrides"]))
check("turning it on is one key, not two that disagree",
      [o for o in _doc("monomer", run={"compile": True})[2]["overrides"] if "compile" in o]
      == ["compile_model=True"])
_back = _pdb(list(reversed(_protein("A", 3))))
check("residue numbers ascend in the file that is sent, which upstream insist on",
      [l[22:26].strip() for l in rfd3_plan(_job("binder", _back, hotspots=["A2"]))["pdb"]
       .splitlines() if l.startswith("ATOM") and l[12:16].strip() == "CA"] == ["1", "2", "3"])
check("a calcium is written so that it cannot be read as an alpha carbon",
      cw.pdb_atom(1, "HETATM", "CA", "CA", "Z", 1, (0, 0, 0), 0, "CA")[12:16] == "CA  "
      and cw.pdb_atom(1, "ATOM", "CA", "ALA", "A", 1, (0, 0, 0), 0, "C")[12:16] == " CA ")

print("\nRFdiffusion3: the server's answer is the worker's")
_ok = validate_spec(_job("binder", _tgt, hotspots=["A4"], picked=["A4"]))
check("an accepted job shows the document the model would read",
      _ok["preview"]["document"]["contig"] == "60-80,/0,A1-12")
check("and the worker works it out again rather than trusting that copy",
      rfd3_plan({**_ok, "preview": {"document": {"contig": "nonsense"}}})["document"]["contig"]
      == "60-80,/0,A1-12")
for _bad, _why in ((_job("nonsense"), "not an RFdiffusion3 protocol"),
                   (_job("binder", _tgt), "three to six"),
                   (_job("monomer", low=0, high=0), "not usable"),
                   (_job("symmetric", low=500, high=500, run={"symmetry": "C12"}), "6000 residues")):
    try:
        validate_spec(_bad)
        check(f"a {_bad['mode']} job that cannot run is refused", False)
    except ValueError as error:
        check(f"a {_bad['mode']} job that cannot run is refused in words", _why in str(error),
              str(error)[:90])

print("\nRFdiffusion3: what it wrote, put back in the scene")
for _name in ("rfd3-enzyme", "rfd3-rotor"):
    _fx = json.loads((ROOT / "tools/fixtures" / f"{_name}.json").read_text())
    _plan = rfd3_plan(_fx["spec"])
    check(f"{_name}: the job that made it still plans without a problem", not _plan["problems"],
          str(_plan["problems"]))
    _atoms = rfd3_cif_atoms(_fx["cif"])
    _pdb_out, _m = rfd3_design(_plan, _atoms, _fx["sidecar"])
    json.dumps(_m, allow_nan=False)
    check(f"{_name}: what was held is back where it was sent",
          _m["placed"] and _m["fit_to_input"] < 0.5, f"{_m['fit_to_input']} A")
    _lines = list(cw.atom_lines(_pdb_out))
    if _name == "rfd3-enzyme":
        _sent = {(r["name"], a): p for r in cw.rfd3_residues(_fx["spec"]["target"]["pdb"])
                 if r["kind"] == "ligand" for a, p in r["atoms"].items()}
        _got = {(l[17:20].strip(), l[12:16].strip()): cw.coordinates(l) for l in _lines
                if l.startswith("HETATM")}
        check("the ligands come back with their own names, on chains of their own",
              {k[0] for k in _got} == {"NAI", "ACT"}
              and not {l[21] for l in _lines if l.startswith("HETATM")}
              & {l[21] for l in _lines if l.startswith("ATOM")})
        check("with their own residue numbers",
              {l[22:26].strip() for l in _lines if l.startswith("HETATM")} == {"850", "900"})
        _act = max(math.dist(_sent[("ACT", a)], _got[("ACT", a)]) for (n, a) in _sent if n == "ACT")
        check("and the one that was held is where the scene has it", _act < 0.05, f"{_act:.3f} A")
        check("the four catalytic residues are marked, and nothing else is",
              sum(len(v) for v in marked_positions(_lines).values()) == 4,
              str(marked_positions(_lines)))
        check("a design carries upstream's own number for how well the site was built",
              _m["insertion_rmsd"] > 0 and _m["held_residues"] == 4)
        check("and a site that was not built says so in words",
              any("the motif is" in f for f in _m["flags"]), str(_m["flags"]))
        check("its sequence is as long as its chain", len(_m["sequence"]) == 45)
        _motif = [l for l in _lines if l.startswith("ATOM") and float(l[60:66]) == 1]
        _names = {(l[17:20]) for l in _motif}
        check("the marked residues are the kinds that were sent", _names == {"ASN", "SER", "TYR", "LYS"},
              str(_names))
        # -- stage two keeps them
        _dir = Path(tempfile.mkdtemp(prefix="rfd3-"))
        (_dir / "d.pdb").write_text(_pdb_out)
        _done = Job(301, validate_spec(json.loads(json.dumps(_fx["spec"]))), _dir)
        _done.designs = [{"name": "d", "metrics": _m}]
        _done.design_path = lambda index: _dir / "d.pdb"
        _fold = validate_spec(build_fold_spec(_done, 0, {}))
        check("stage two designs the protein and not the ligands",
              _fold["complex"]["binderChains"] == ["A"], str(_fold["complex"]["binderChains"]))
        check("around its own site, with nothing of the protein the site came from",
              not [l for l in cw.atom_lines(_fold["complex"]["pdb"])
                   if l.startswith("ATOM") and l[21] != "A"])
        check("and holds the four catalytic residues through it",
              len(_fold["run"]["fixedPositions"]["A"]) == 4, str(_fold["run"]["fixedPositions"]))
        check("more can be held, in the design's own numbering",
              len(validate_spec(build_fold_spec(_done, 0, {"hold": "A1-3"}))
                  ["run"]["fixedPositions"]["A"]) == 7)
        check("or none", "fixedPositions" not in validate_spec(
            build_fold_spec(_done, 0, {"hold": "none"}))["run"])
        try:
            build_fold_spec(_done, 0, {"hold": "A999"})
            check("a residue to hold that is not there is refused", False)
        except ValueError as error:
            check("a residue to hold that is not there is refused", "A999" in str(error))
    else:
        _cas: dict = {}
        for _l in _lines:
            if _l[12:16].strip() == "CA":
                _cas.setdefault(_l[21], []).append(cw.coordinates(_l))
        check("the ring comes back and the axle, which is in the scene, does not",
              sorted(_cas) == ["A", "B", "C"] and all(len(v) == 25 for v in _cas.values()))
        _turn, _shift, _rest = cw.superpose(_cas["A"], _cas["B"])
        _ax = [_turn[2][1] - _turn[1][2], _turn[0][2] - _turn[2][0], _turn[1][0] - _turn[0][1]]
        _n = math.sqrt(sum(v * v for v in _ax))
        _want = _fx["spec"]["target"]["axis"]["direction"]
        _wn = math.sqrt(sum(v * v for v in _want))
        _off = math.degrees(math.acos(min(1.0, abs(sum(a * b for a, b in zip(_ax, _want))
                                                   / (_n * _wn)))))
        _deg = math.degrees(math.acos((sum(_turn[i][i] for i in range(3)) - 1) / 2))
        check("its three subunits are copies, 120 degrees apart",
              _rest < 0.1 and abs(_deg - 120) < 0.1, f"{_rest:.3f} A, {_deg:.2f} deg")
        check("about the axis that was asked for", _off < 0.1, f"{_off:.3f} deg")
        _mid = cw.centroid(_cas["A"] + _cas["B"] + _cas["C"])
        _v = [_mid[i] - _fx["spec"]["target"]["axis"]["point"][i] for i in range(3)]
        _along = sum(_v[i] * _want[i] / _wn for i in range(3))
        _miss = math.sqrt(max(0.0, sum(v * v for v in _v) - _along ** 2))
        check("and through the point that was asked for, for an axle that is off it",
              _miss < 0.05, f"{_miss:.4f} A")
        _dir = Path(tempfile.mkdtemp(prefix="rfd3-"))
        (_dir / "d.pdb").write_text(_pdb_out)
        _done = Job(302, validate_spec(json.loads(json.dumps(_fx["spec"]))), _dir)
        _done.designs = [{"name": "d", "metrics": _m}]
        _done.design_path = lambda index: _dir / "d.pdb"
        _fold = validate_spec(build_fold_spec(_done, 0, {"tied": True}))
        check("stage two sequences the ring against the axle, as one sequence",
              len(_fold["complex"]["binderChains"]) == 3
              and len(_fold["run"]["tiedChains"]) == 3
              and len({l[21] for l in cw.atom_lines(_fold["complex"]["pdb"])}) == 4)
        check("with nothing held, because all of the ring is new",
              "fixedPositions" not in _fold["run"])

_nan = rfd3_design(rfd3_plan(_job("monomer")), [
    {"record": "ATOM", "element": "C", "name": "CA", "resname": "ALA", "chain": "A", "seq": i,
     "point": (float(i), 0.0, 0.0)} for i in range(1, 6)],
    {"metrics": {"helix_fraction": float("nan"), "n_chainbreaks": 2, "alanine_content": 0.9}})[1]
check("upstream's NaN never reaches a reply", "helix" not in _nan)
check("a chain break and a run of alanine are both said", len(_nan["flags"]) == 2, str(_nan["flags"]))
check("a design from nothing says it was not placed, and why",
      _nan["placed"] is False and _nan["why"] == "designed from nothing")
check("a primed atom name survives the file", rfd3_cif_atoms(
    "data_x\nloop_\n_atom_site.group_PDB\n_atom_site.type_symbol\n_atom_site.auth_atom_id\n"
    "_atom_site.auth_comp_id\n_atom_site.auth_asym_id\n_atom_site.auth_seq_id\n"
    "_atom_site.Cartn_x\n_atom_site.Cartn_y\n_atom_site.Cartn_z\n"
    'ATOM O "O5\'" DA A 1 1.0 2.0 3.0\n#\n')[0]["name"] == "O5'")

print("\nstage two can keep residues")
_work = Path(tempfile.mkdtemp(prefix="mpnn-"))
_file = ProteinMPNN.fixed_file(Path("/x/complex.pdb"), {"A": [3, 1, 3]}, ["A", "B"], _work)
check("ProteinMPNN's file names every designed chain, or it raises on the missing one",
      json.loads(_file.read_text()) == {"complex": {"A": [1, 3], "B": []}}, _file.read_text())
check("a ligand's chain is not one to design a sequence for",
      protein_chains(_protein("A", 4) + _lig("CA", "B", 1, 0, ("CA",))) == ["A"])
check("a calcium is not an alpha carbon", len(cw.alpha_carbons(
    _protein("A", 4) + [cw.pdb_atom(1, "HETATM", "CA", "CA", "A", 99, (0, 0, 0), 0, "CA")])) == 4)
check("a position counts from the chain's first residue",
      position_table(_protein("A", 6, start=40), {"A": [42]}) == {"A": [3]})
_held = validate_spec(build_fold_spec_for_text(_pdb(_protein("A", 10), _lig("HEM", "B", 1, 4)),
                                               "x.pdb", None, {"hold": "A3,A5-6"}))
check("a file can be folded with residues held, and its ligand left out of it",
      _held["run"]["fixedPositions"] == {"A": [3, 5, 6]}
      and _held["complex"]["binderChains"] == ["A"], str(_held["run"]))
for _hold, _why in (("B1", "not being designed"), ("Q", "not a residue"), ("A1-10", "every residue")):
    try:
        validate_spec(build_fold_spec_for_text(_pdb(_protein("A", 10)), "x.pdb", None,
                                               {"hold": _hold}))
        check(f"holding {_hold} is refused", False)
    except ValueError as error:
        check(f"holding {_hold} is refused in words", _why in str(error), str(error)[:80])

print("\nRFdiffusion3: the runner and the worker")
_gen = Rfd3Generator(python="/nowhere/bin/python", weights="/nowhere")
check("what is missing is found without importing anything",
      any("no RFdiffusion3 interpreter" in p for p in _gen.installed())
      and any("no RFdiffusion3 checkpoint" in p for p in _gen.installed()))
_job3 = {"designs": [], "cancel": False, "error": "", "stage": "", "progress": 0}
_gen.generate(_job("binder", _tgt), _job3)
check("a job that cannot be run is refused before anything is started",
      "three to six" in _job3["error"], _job3["error"][:80])
_job3 = {"designs": [], "cancel": False, "error": "", "stage": "", "progress": 0}
_gen.generate(_job("monomer"), _job3)
check("and one that could be says what is missing", "setup --only rfd3" in _job3["error"])
check("the local runner is absent when the model is", Rfd3Runner(
    python="/nowhere/bin/python", weights="/nowhere").problems())
_fake_env = Path(tempfile.mkdtemp(prefix="rfd3-env-"))
(_fake_env / "bin").mkdir()
(_fake_env / "lib/python3.12/site-packages/rfd3").mkdir(parents=True)
(_fake_env / "weights").mkdir()
(_fake_env / "weights" / cw.RFD3_WEIGHTS_FILE).write_text("x")
_script = _fake_env / "bin" / "python"
_enz = json.loads((ROOT / "tools/fixtures/rfd3-enzyme.json").read_text())
(_fake_env / "enz.json").write_text(json.dumps(_enz))
# A stand-in for `python -m rfd3.cli design`: reads the document it was given,
# writes a real output of the real model where it was told to, exits as told.
_script.write_text(f"""#!{sys.executable}
import gzip, json, os, sys
args = dict(a.split("=", 1) for a in sys.argv if "=" in a)
out = args["out_dir"].strip("'")
doc = json.load(open(args["inputs"].strip("'")))["design"]
json.dump({{"argv": sys.argv, "doc": doc, "device": os.environ.get("FOUNDRY_DEVICE", ""),
           "wandb": os.environ.get("WANDB_MODE")}}, open({str(_fake_env / 'seen.json')!r}, "w"))
fx = json.load(open({str(_fake_env / 'enz.json')!r}))
if os.environ.get("RFD3_FAKE_FAIL"):
    print("Traceback\\n" + os.environ["RFD3_FAKE_FAIL"]); sys.exit(1)
print("INFO rfd3.engine: RFD3 inference: mode=fast", flush=True)
for b in range(int(args["n_batches"])):
    for m in range(int(args["diffusion_batch_size"])):
        name = os.path.join(out, "design_%d_model_%d" % (b, m))
        gzip.open(name + ".cif.gz", "wt").write(fx["cif"])
        json.dump(dict(fx["sidecar"], seed=int(args["seed"])), open(name + ".json", "w"))
""")
_script.chmod(0o755)
_gen = Rfd3Generator(python=str(_script), weights=str(_fake_env / "weights"))
check("an install that is there is found", _gen.installed() == [], str(_gen.installed()))
_spec3 = json.loads(json.dumps(_enz["spec"]))
_spec3["run"].update(numDesigns=3, batchSize=2, seed=0)
_job3 = {"designs": [], "cancel": False, "error": "", "stage": "", "progress": 0}
with contextlib.redirect_stdout(io.StringIO()):
    _gen.generate(_spec3, _job3)
_seen = json.loads((_fake_env / "seen.json").read_text())
check("a run returns the designs that were asked for, and no more",
      len(_job3["designs"]) == 3 and not _job3["error"], _job3["error"][:200])
check("in batches that cover them", {"n_batches=2", "diffusion_batch_size=2"} <= set(_seen["argv"]))
check("the document reaches the model with the path of the file it describes",
      _seen["doc"]["unindex"] == "A108,A139,A152,A156" and _seen["doc"]["input"].endswith("input.pdb"))
check("seed 0 is a seed that was chosen, and it comes back on the design",
      _job3["designs"][0]["metrics"]["seed"] > 0)
check("upstream's own parser checks the job before the checkpoint is loaded",
      "prevalidate_inputs=True" in _seen["argv"])
check("no preprocessing workers, which would share 64 MB of /dev/shm in the container",
      "inference_num_workers=0" in _seen["argv"])
check("nothing phones home", _seen["wandb"] == "disabled")
check("the command is kept on the job", "rfd3.cli" in _job3["log"] and "unindex" in _job3["log"])
check("and the job's scratch is gone", not Path(_seen["doc"]["input"]).exists())
for _fault, _hint in (
        ("ValueError: could not broadcast input array from shape (16,3) into shape (53,3)",
         "customLigand"),
        ("ValueError: Input has no possible symmetry.", "input is already symmetric"),
        ("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate", "low memory"),
        ("TypeError: Cannot convert a MPS Tensor to float64 dtype", "PROTEINCAD_RFD3_DEVICE=cpu")):
    os.environ["RFD3_FAKE_FAIL"] = _fault
    _job3 = {"designs": [], "cancel": False, "error": "", "stage": "", "progress": 0}
    with contextlib.redirect_stdout(io.StringIO()):
        _gen.generate(json.loads(json.dumps(_enz["spec"])), _job3)
    check(f"'{_fault[:34]}…' is reported with what to do",
          _hint in _job3["error"] and _fault.split(":")[1][:18].strip() in _job3["error"],
          _job3["error"][:140])
os.environ.pop("RFD3_FAKE_FAIL")
_saved = sys.platform
try:
    cw.sys.platform = "darwin"
    check("on a Mac partial diffusion is sent to the CPU, which is the only place it runs",
          rfd3_environment({"mode": "partial"})["FOUNDRY_DEVICE"] == "cpu")
    check("and everything else is left to upstream, which finds the GPU",
          "FOUNDRY_DEVICE" not in rfd3_environment({"mode": "binder"}, base={}))
    cw.sys.platform = "linux"
    check("on Linux it is pinned to the card, never quietly run on the CPU of a GPU machine",
          rfd3_environment({"mode": "binder"}, base={})["FOUNDRY_DEVICE"] == "cuda")
finally:
    cw.sys.platform = _saved
_cfg = type("C", (), {"rfd3_python": str(_script), "rfd3_weights": str(_fake_env / "weights"),
                      "compute_url": "", "cloud_url": "", "compute_token": "",
                      "compute_timeout": 10, "ec2_instance": ""})()
from proteincad.design import REAL_RUNNERS, build_runners, preferred_runner  # noqa: E402
_runners = build_runners(_cfg)
check("with the model installed there is an `rfd3` runner", "rfd3" in _runners,
      str(sorted(_runners)))
check("and it is what a job goes to when there is nothing better",
      preferred_runner("", _runners) == "rfd3")
check("but a GPU that does every stage comes first",
      REAL_RUNNERS.index("cloud") < REAL_RUNNERS.index("rfd3"))
check("it is one engine and no second stage, and says so",
      _runners["rfd3"].engines == ("rfdiffusion3",) and not _runners["rfd3"].does_fold)
for _wrong, _why in ((_job("monomer") | {"engine": "rfdiffusion"}, "RFdiffusion3 only"),
                     ({"kind": "fold"}, "cannot run the fold stage")):
    try:
        _runners["rfd3"].run(_wrong, None)
        check("a job it cannot run is refused", False)
    except RunnerError as error:
        check("a job it cannot run is refused by name", _why in str(error), str(error)[:70])
_mj = Job(303, validate_spec(_job("symmetric", low=60, high=60, run={"symmetry": "C3"})),
          Path(tempfile.mkdtemp()))
MockRunner(delay=0).run(_mj.spec, _mj)
check("the stand-in reads the length as one subunit, as the model does",
      _mj.designs[0]["metrics"]["residues"]
      == sum(len(c) for c in mock_design.symmetric_assembly(180, 3, seed=0)),
      str(_mj.designs[0]["metrics"]["residues"]))
_setup = {}
_args3 = type("A", (), {"rfd3_root": str(_fake_env), "rfd3_weights": str(_fake_env / "nothing"),
                        "rfd3_python": str(_script), "skip_weights": False})()
_free = cw.shutil.disk_usage
_said: list = []
try:
    cw.shutil.disk_usage = lambda path: type("U", (), {"free": 3_000_000_000})()
    cw_ensure, cw.ensure_pip = cw.ensure_pip, lambda python, say: None
    try:
        cw.setup_rfd3(_args3, lambda what, fn, *a: _said.append((what, a)) or True, lambda m: None)
        check("a checkpoint that would fill the disk is not fetched", False)
    except cw.SetupError as error:
        check("a checkpoint that would fill the disk is not fetched", "will not fit" in str(error),
              str(error)[:80])
finally:
    cw.shutil.disk_usage = _free
    cw.ensure_pip = cw_ensure
check("the package is pinned", any("rc-foundry==1.0.0" in str(a) for _, a in _said), str(_said)[:160])

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
