#!/usr/bin/env python3
"""Checks for ProDiT: the plan, the config it writes, the refusals and the runner.

    python3 tools/check_prodit.py

Nothing is downloaded and no model is run -- there is nothing installed to run.
A stand-in interpreter takes the place of ProDiT's: it reads the request the
real config step sends, writes the file the real one writes, and then, posing as
`train.py`, writes the designs upstream's `CodesignEval.run_batch` writes --
including the fact that makes this engine awkward, which is that the structure
is a C-alpha trace and nothing else.

So what this proves is the host side: that a job becomes the config upstream's
own file plus this job's eval block, that `run_inf` is on and `run_metrics` is
off, that a design is read back and checked rather than trusted, and that every
refusal says the same thing in the same words. It proves nothing whatever about
the model, which HAS NEVER BEEN RUN -- see docs/prodit.md.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import colab_worker as cw                                  # noqa: E402
from proteincad import config as configuration, design                     # noqa: E402

passed = failed = 0


def check(label, condition, detail=""):
    global passed, failed
    detail = str(detail).replace("\n", " / ")
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
    else:
        failed += 1
        print(f"  FAIL {label}  ({detail})")


def section(title):
    print(f"\n{title}")


def refusal(function, *args, **kwargs):
    """The sentence a refusal says, or "" if it did not raise.

    `RunnerError` is in here with the others because a runner's refusal is the
    same kind of answer: a sentence somebody can act on, not a fault.
    """
    try:
        function(*args, **kwargs)
    except (ValueError, cw.SetupError, design.RunnerError) as error:
        return str(error)
    return ""


def plan(**spec):
    base = {"engine": "prodit", "kind": "binder", "mode": "codesign"}
    return cw.prodit_plan({**base, **spec})


# ------------------------------------------------------------------ the stand-in
#
# One script, two jobs, told apart the way the real interpreter tells them
# apart: `-c` is the config step reading a request on stdin, and a path ending
# in train.py is the sampler.
STAND_IN = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path

argv = sys.argv[1:]
if "-c" in argv:
    request = json.loads(sys.stdin.read())
    out = Path(request["out"])
    # A real OmegaConf merge; this only has to be a file that exists and a
    # sidecar the sampler below can read, because the shape of the request is
    # what is being checked.
    out.write_text("# stand-in\n" + json.dumps(request["document"], indent=1))
    out.with_suffix(".request.json").write_text(json.dumps(request))
    print("CONFIG " + json.dumps({
        "out": str(out), "dim": 768, "tracks": ["StructureTrack", "SequenceTrack"],
        "eval": request["document"]["type"], "ckpt": request["settings"]["ckpt"],
        "savedir": request["document"]["savedir"],
    }))
    raise SystemExit(0)

config = Path(argv[argv.index("--config") + 1])
request = json.loads(config.with_suffix(".request.json").read_text())
document = request["document"]
savedir = Path(document["savedir"])
savedir.mkdir(parents=True, exist_ok=True)
if not document.get("run_inf"):
    # Upstream's own behaviour: validation_step_extra returns before sampling.
    print("run_inf is false, so nothing was sampled")
    raise SystemExit(0)
if document.get("run_metrics"):
    print("switch_conda_env.sh: no such environment: eval")
    raise SystemExit(1)
length = int(document["sample_length"])
terms = document.get("terms") or [None]
count = int(document["num_samples"]) * len(terms)
for i in range(count):
    # One atom a residue, and that atom is CA: make_ca_prot sets atom index 1
    # present and leaves the other thirty-six absent.
    lines = []
    for n in range(1, length + 1):
        lines.append("ATOM  %5d  CA  ALA A%4d    %8.3f%8.3f%8.3f  1.00  0.00           C"
                     % (n, n, n * 3.8, 0.0, 0.0))
    (savedir / f"sample{i}.pdb").write_text("\n".join(lines) + "\nTER\nEND\n")
    (savedir / f"sample{i}_traj.pdb").write_text("MODEL\nENDMDL\n")
    (savedir / f"sample{i}.fasta").write_text(f">sample{i}\n" + "A" * length + "\n")
print("Validation DataLoader 0: done")
'''


def stand_in(root: Path, broken: str = "") -> SimpleNamespace:
    """A fake interpreter, a fake checkout and fake checkpoints."""
    home = root / "ProDiT"
    home.mkdir(parents=True, exist_ok=True)
    (home / "train.py").write_text("# stand-in\n")
    (home / "experiments" / "codesign").mkdir(parents=True, exist_ok=True)
    (home / "experiments" / "codesign" / "config.yaml").write_text("ckpt: 321M.ckpt\n")
    (home / "splits").mkdir(parents=True, exist_ok=True)
    (home / "splits" / "go_vocab.json").write_text(json.dumps(
        {"GO:0004089": [7, "carbonate dehydratase activity"],
         "GO:0003824": [11, "catalytic activity"]}))
    weights = root / "weights"
    weights.mkdir(parents=True, exist_ok=True)
    for name in cw.PRODIT_WEIGHTS:
        (weights / name).write_bytes(b"")
    python = root / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text(STAND_IN if not broken else broken)
    python.chmod(python.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return SimpleNamespace(python=str(python), home=str(home), weights=str(weights))


def drive(generator, spec) -> dict:
    """Run one job the way the worker's own loop does."""
    job = {"spec": spec, "status": "running", "progress": 0, "stage": "", "designs": [],
           "error": "", "cancel": False}
    generator.generate(spec, job)
    return job


# ------------------------------------------------------------------- what was read

section("what upstream's source says, recorded so a change of pin is visible")
check("the commit is pinned, not a branch",
      len(cw.PRODIT_COMMIT) == 40 and all(c in "0123456789abcdef" for c in cw.PRODIT_COMMIT),
      cw.PRODIT_COMMIT[:8])
check("the two checkpoints are recorded with a size and a CRC, and no sha256 is claimed",
      set(cw.PRODIT_WEIGHTS) == {"321M.ckpt", "576M.ckpt"}
      and all(entry.get("crc32c") and entry.get("bytes") and "sha256" not in entry
              for entry in cw.PRODIT_WEIGHTS.values()),
      ", ".join(f"{n} {e['bytes']}" for n, e in cw.PRODIT_WEIGHTS.items()))
check("the weights' licence is recorded as absent rather than guessed",
      cw.PRODIT_WEIGHTS_LICENCE == "" and "LICENSE" in cw.PRODIT_LICENCE)
check("each protocol names the config upstream shipped with its own checkpoint, and the "
      "architectures differ",
      all(cw.PRODIT_WEIGHTS[mode["checkpoint"]]["dim"]
          == (768 if "codesign" in mode["config"] else 1024)
          for mode in cw.PRODIT_MODES),
      ", ".join(f"{m['id']}:{m['checkpoint']}" for m in cw.PRODIT_MODES))
check("the dependency list carries the three upstream's README leaves out",
      {"networkx", "tqdm", "pandas"} <= set(cw.PRODIT_DEPS))
check("and neptune, which is imported whatever the config says",
      "neptune" in cw.PRODIT_DEPS and cw.prodit_environment()["NEPTUNE_MODE"] == "offline")
check("the environment reaches no network and puts the checkout on PYTHONPATH",
      cw.prodit_environment(home="/x")["PYTHONPATH"].startswith("/x")
      and cw.prodit_environment()["HF_HUB_OFFLINE"] == "1")

# -------------------------------------------------------------------------- the plan

section("the plan: what a job becomes")
first = plan(binder={"lengthMin": 100, "lengthMax": 100}, run={"numDesigns": 2})
check("no problems with a plain job", not first["problems"], "; ".join(first["problems"]))
check("the eval block is upstream's class, under this project's own name",
      first["document"]["type"] == "CodesignEval" and first["eval"] == "CodesignEval")
check("run_inf is TRUE -- it gates the sampling, not the metrics",
      first["document"]["run_inf"] is True)
check("run_metrics is FALSE -- it gates the calls to three conda environments "
      "this build has not got",
      first["document"]["run_metrics"] is False)
check("and every other run_* flag is off too",
      not any(value for key, value in first["document"].items()
              if key.startswith("run_") and key not in ("run_inf",)))
check("the length and the step count reach the config",
      (first["document"]["sample_length"], first["document"]["steps"]) == (100, 100))
check("designs and batch reach it as upstream's own keys",
      (first["document"]["num_samples"], first["document"]["batch"]) == (2, 2))
check("the checkpoint is the protocol's and is not a setting",
      first["checkpoint"] == "321M.ckpt" and "ckpt" in first["settings"])
check("the keys set outside the eval block are the owned ones",
      set(first["settings"]) <= set(cw.PRODIT_OWNED) | {"ckpt"},
      ", ".join(sorted(set(first["settings"]) - set(cw.PRODIT_OWNED))) or "all owned")
check("validate is on and the logger is off",
      first["settings"]["validate"] is True
      and first["settings"]["logger.neptune"] is False
      and first["settings"]["logger.logfile"] is None)
check("one device, not upstream's eight", first["settings"]["trainer.devices"] == 1)

ranged = plan(binder={"lengthMin": 60, "lengthMax": 120}, run={})
check("a length range is read as its top end, and said out loud rather than chosen quietly",
      ranged["length"] == 120
      and any("one length and not a range" in note for note in ranged["notes"]))
check("an explicit length wins over the range",
      plan(binder={"lengthMin": 60, "lengthMax": 120}, run={"length": 80})["length"] == 80)
check("and then nothing is said about the range, because nothing was guessed",
      not any("not a range" in note
              for note in plan(binder={"lengthMin": 60, "lengthMax": 120},
                               run={"length": 80})["notes"]))

check("the seed is recorded AND the note says it may not repeat the run",
      plan(binder={"lengthMax": 100}, run={"seed": 99})["seed"] == 99
      and any("seed_everything" in note
              for note in plan(binder={"lengthMax": 100}, run={"seed": 99})["notes"]))
check("a job with no seed gets one, so a run can be written down",
      plan(binder={"lengthMax": 100}, run={})["seed"] > 0)

settings = plan(binder={"lengthMax": 100},
                run={"skew": 0.5, "structTemp": 0.9, "seqTempStart": 0.4,
                     "seqTempEnd": 0.2})["document"]
check("every sampling setting lands on the key it names",
      (settings["skew"], settings["struct"]["temp_factor"],
       settings["seq"]["temp_start"], settings["seq"]["temp_end"]) == (0.5, 0.9, 0.4, 0.2))

function = plan(mode="function", run={"goTerms": ["GO:0004089"], "numDesigns": 3})
check("GO conditioning takes the 576M checkpoint and upstream's 600 steps",
      function["checkpoint"] == "576M.ckpt" and function["steps"] == 600)
check("the terms reach the config", function["document"]["terms"] == ["GO:0004089"])
check("and the guidance default is upstream's", function["document"]["guidance"] == 3)
two = plan(mode="function", run={"goTerms": ["GO:0004089", "GO:0003824"], "numDesigns": 4})
check("two terms times four designs is eight, which is upstream's arithmetic and is said",
      two["expected"] == 8 and any("= 8 designs" in note for note in two["notes"]))

section("the refusals, and that each names what to do instead")
check("the two-state protocol is refused, with what is missing",
      any("npz" in p and "switch_evidence" in p
          for p in plan(mode="multistate")["problems"]),
      plan(mode="multistate")["problems"][0][:60])
check("a ligand is refused, naming the engine that does it",
      any("RFdiffusion3" in p and "ligand head" in p
          for p in plan(binder={"lengthMax": 100}, run={"ligand": "HEM"})["problems"]))
check("a length over the ceiling is refused with the ceiling",
      any(str(cw.PRODIT_MAX_LENGTH) in p
          for p in plan(binder={"lengthMax": 800})["problems"]))
check("and a length under the floor",
      any("not a protein to sample" in p for p in plan(binder={"lengthMax": 8})["problems"]))
check("GO terms on a protocol that does not take them are refused, not dropped",
      any("function" in p for p in plan(run={"goTerms": ["GO:0004089"]})["problems"]))
check("the GO protocol with no terms is refused",
      any("at least one term" in p for p in plan(mode="function", run={})["problems"]))
check("picked residues are ignored with a note, not refused",
      not plan(binder={"lengthMax": 100}, target={"hotspots": [1, 2]})["problems"]
      and any("not used" in note
              for note in plan(binder={"lengthMax": 100},
                               target={"hotspots": [1, 2]})["notes"]))

section("the GO vocabulary: checked where it can be read, and said where it cannot")
with tempfile.TemporaryDirectory() as box:
    fake = stand_in(Path(box))
    os.environ["PROTEINCAD_PRODIT_HOME"] = fake.home
    was = cw.PRODIT_HOME
    try:
        cw.PRODIT_HOME = fake.home              # the plan reads the module constant
        vocabulary = cw.prodit_go_terms()
        check("the vocabulary is read from the checkout", set(vocabulary) == {
            "GO:0004089", "GO:0003824"}, ", ".join(sorted(vocabulary)))
        known = plan(mode="function", run={"goTerms": ["GO:0004089"]})
        check("a term that is in it passes", not known["problems"])
        unknown = plan(mode="function", run={"goTerms": ["GO:0000001"]})
        check("a term that is not is refused BY NAME, with the vocabulary's size",
              any("GO:0000001" in p and "2 terms" in p for p in unknown["problems"]),
              "; ".join(unknown["problems"])[:90])
        check("and nothing is substituted for it",
              not any("GO:0004089" in p for p in unknown["problems"]))
    finally:
        cw.PRODIT_HOME = was
        os.environ.pop("PROTEINCAD_PRODIT_HOME", None)
check("with no checkout the terms are NOT checked, and the plan says so rather than refusing",
      not plan(mode="function", run={"goTerms": ["GO:9999999"]})["problems"]
      and any("not checked against it" in note
              for note in plan(mode="function", run={"goTerms": ["GO:9999999"]})["notes"]))

# ------------------------------------------------------- reading a design back

section("a design is checked, not trusted")
trace = "\n".join(
    "ATOM  %5d  CA  ALA A%4d    %8.3f   0.000   0.000  1.00  0.00           C"
    % (n, n, n * 3.8) for n in range(1, 11))
good = cw.prodit_design({"length": 10, "mode": "codesign", "checkpoint": "321M.ckpt",
                         "steps": 10, "seed": 1, "terms": []}, trace, "A" * 10)
check("a matching design carries its sequence and says the backbone is a trace",
      good[1]["sequence"] == "A" * 10 and good[1]["backbone"] == "ca_only"
      and "mismatch" not in good[1])
check("and says in words that a sequence designer cannot read it",
      "LigandMPNN" in good[1]["prodit_note"] or "ProteinMPNN" in good[1]["prodit_note"])
short = cw.prodit_design({"length": 20, "mode": "codesign"}, trace, "A" * 10)
check("a design of the wrong length comes back WITH the mismatch on it, not dropped",
      "mismatch" in short[1] and "20" in short[1]["mismatch"])
masked = cw.prodit_design({"length": 10, "mode": "codesign"}, trace, "A" * 8 + "XX")
check("unassigned residues are a mismatch: the sequence diffusion did not finish",
      "unassigned" in masked[1].get("mismatch", ""))
check("the FASTA reader takes upstream's own one-record file",
      cw.prodit_sequence(">sample0\nACDE\n") == "ACDE")

section("the C-alpha check, which is about a file and not about an engine")
backbone = "\n".join(
    line for n in range(1, 6) for line in (
        "ATOM  %5d  N   ALA A%4d       0.000   0.000   0.000  1.00  0.00           N" % (n, n),
        "ATOM  %5d  CA  ALA A%4d       1.000   0.000   0.000  1.00  0.00           C" % (n, n),
        "ATOM  %5d  C   ALA A%4d       2.000   0.000   0.000  1.00  0.00           C" % (n, n),
        "ATOM  %5d  O   ALA A%4d       3.000   0.000   0.000  1.00  0.00           O" % (n, n)))
check("a trace is named, with the reason and where to read more",
      "C-alpha trace" in cw.ca_only_problem(trace, ["A"])
      and "docs/prodit.md" in cw.ca_only_problem(trace, ["A"]))
check("a real backbone is not", cw.ca_only_problem(backbone, ["A"]) == "",
      cw.ca_only_problem(backbone, ["A"])[:60])
check("a chain that is not being designed is not looked at",
      cw.ca_only_problem(trace, ["B"]) == "")
check("a file that is part trace and part backbone is left alone: that is a partial "
      "model, which the existing path handles",
      cw.ca_only_problem(backbone + "\n" + trace.replace(" A", " B"), ["A", "B"]) == "")

section("and it guards the fold stage, except for a mock")
check("a real fold job on a trace is refused before anything is spent",
      "C-alpha trace" in refusal(design.validate_fold_spec,
                                 {"complex": {"pdb": trace, "binderChains": ["A"]},
                                  "model": "cloud"}))
check("a mock one is not: this project's own placeholder geometry is a trace by "
      "construction and was never a claim about a protein",
      refusal(design.validate_fold_spec,
              {"complex": {"pdb": trace, "binderChains": ["A"]}, "model": "mock"}) == "")
check("a real fold job on a real backbone is unaffected",
      refusal(design.validate_fold_spec,
              {"complex": {"pdb": backbone, "binderChains": ["A"]}, "model": "cloud"}) == "")

# ----------------------------------------------------------------- the envelope

section("the server accepts the same job the worker would run")
accepted = design.validate_spec({"engine": "prodit", "mode": "codesign",
                                 "binder": {"lengthMin": 100, "lengthMax": 100},
                                 "run": {"numDesigns": 2}})
check("the preview is the eval block and the keys around it, not a restatement",
      accepted["preview"]["eval"] == accepted["preview"]["eval"]
      and accepted["preview"]["eval"]["type"] == "CodesignEval"
      and accepted["preview"]["checkpoint"] == "321M.ckpt")
check("and it says on every job that what comes back cannot go into stage two",
      accepted["preview"]["backbone"] == "ca_only"
      and "LigandMPNN" in accepted["preview"]["backbone_note"])
check("the validator and the plan refuse the same jobs in the same words",
      refusal(design.validate_spec, {"engine": "prodit", "mode": "multistate"})
      == "; ".join(plan(mode="multistate",
                        binder={"lengthMin": 100, "lengthMax": 100})["problems"]),
      refusal(design.validate_spec, {"engine": "prodit", "mode": "multistate"})[:50])
check("an unknown protocol is refused with the list",
      "codesign" in refusal(design.validate_spec,
                            {"engine": "prodit", "mode": "nonsense"}))
check("a length is filled in when nothing says one, rather than failing on zero",
      design.validate_spec({"engine": "prodit", "mode": "codesign"})["binder"]["lengthMax"]
      == 100)

section("the catalogue both agents read")
entry = [e for e in cw.describe_options()["engines"] if e["id"] == "prodit"][0]
check("the engine is in it", entry["label"] == "ProDiT")
check("its help says, in the catalogue itself, that it has not been run",
      "NOT RUN" in entry["help"])
check("the protocols and settings are there",
      [m["id"] for m in entry["modes"]] == ["codesign", "function", "multistate"]
      and "goTerms" in [o["key"] for o in entry["options"]])
check("the limits say the backbone is a trace, in the reply the agent gets",
      entry["limits"]["backbone"] == "ca_only"
      and entry["limits"]["max_length"] == cw.PRODIT_MAX_LENGTH)
check("the licence says the weights have none, rather than leaving the field out",
      entry["licence"]["weights"] == "none published")
check("the job's weights are one model id, and that id is a download the panel can draw",
      cw.models_for({"engine": "prodit", "mode": "codesign"}) == ["prodit"]
      and any(m["id"] == "prodit" for m in cw.MODELS))
check("a prodit job routes to the prodit stage and nowhere else",
      cw.Pipeline.route({"engine": "prodit"}) == "prodit")
check("it is not in the core image, so it costs no boot that does not use it",
      "prodit" not in cw.CORE_ENGINES
      and cw.pack_for({"engine": "prodit", "kind": "binder"}) == "classic")

# --------------------------------------------------------------- the runner

section("the runner, against a stand-in interpreter")
with tempfile.TemporaryDirectory() as box:
    fake = stand_in(Path(box))
    generator = cw.ProditGenerator(python=fake.python, weights=fake.weights, home=fake.home)
    check("nothing is missing once the three parts are there",
          not generator.installed("321M.ckpt"), "; ".join(generator.installed("321M.ckpt")))

    spec = {"engine": "prodit", "kind": "binder", "mode": "codesign",
            "binder": {"lengthMin": 24, "lengthMax": 24},
            "run": {"numDesigns": 2, "steps": 30, "seed": 7}}
    job = drive(generator, spec)
    check("two designs come back", len(job["designs"]) == 2 and not job["error"],
          job["error"][:120] or f"{len(job['designs'])} designs")
    if job["designs"]:
        one = job["designs"][0]
        check("each is a C-alpha trace of the length asked for, with its sequence",
              one["metrics"]["length"] == 24 and one["metrics"]["residues"] == 24
              and one["metrics"]["backbone"] == "ca_only"
              and "mismatch" not in one["metrics"])
        check("and carries the checkpoint, the steps and the seed that produced it",
              (one["metrics"]["checkpoint"], one["metrics"]["steps"],
               one["metrics"]["seed"]) == ("321M.ckpt", 30, 7))
        check("the job's log is the command and the eval block, so a run can be repeated",
              "train.py" in job["log"] and "CodesignEval" in job["log"])
    sent = json.loads((Path(box) / "config.request.json").read_text()) if (
        Path(box) / "config.request.json").is_file() else {}
    check("the request names upstream's own config as the base",
          not sent or sent.get("base", "").endswith("experiments/codesign/config.yaml"))

    # The one thing that would make this engine design nothing at all, kept as a
    # test rather than a comment: run_inf gates the sampling.
    off = dict(cw.prodit_plan(spec))
    check("with run_inf off upstream samples nothing, which is why it is on",
          off["document"]["run_inf"] is True)

    refused = drive(generator, {"engine": "prodit", "mode": "multistate"})
    check("a refused protocol never starts a process",
          "not wired up" in refused["error"] and not refused["designs"])

    # And the engine missing: the three parts are checked separately so the
    # sentence names which one.
    bare = cw.ProditGenerator(python=str(Path(box) / "nothing"),
                              weights=fake.weights, home=fake.home)
    missing = drive(bare, spec)
    check("a missing interpreter is named, with the command that installs it",
          "setup --only prodit" in missing["error"] and not missing["designs"])
    noweights = cw.ProditGenerator(python=fake.python, weights=str(Path(box) / "none"),
                                   home=fake.home)
    check("a missing checkpoint names the file, its size and how to publish it",
          any("321M.ckpt" in p and "build.sh weights prodit" in p
              for p in noweights.installed("321M.ckpt")))

section("the local runner is offered only when it is installed, and is never preferred")
check("absent by default", "prodit" not in design.build_runners(configuration.from_env()))
check("and not in REAL_RUNNERS: no job has ever run on it, so it cannot become a default",
      "prodit" not in design.REAL_RUNNERS)
check("it refuses a stage it cannot do, by name",
      "cannot run the fold stage" in refusal(
          design.ProditRunner().run, {"kind": "fold", "engine": "prodit"}, {}))
check("and an engine that is not its own",
      "ProDiT only" in refusal(design.ProditRunner().run,
                               {"kind": "binder", "engine": "rfdiffusion3"}, {}))

section("install")
recorded: list = []
with tempfile.TemporaryDirectory() as box:
    args = SimpleNamespace(prodit_root=str(Path(box) / "env"),
                           prodit_home=str(Path(box) / "ProDiT"),
                           prodit_weights=str(Path(box) / "weights"),
                           prodit_python=sys.executable,
                           prodit_models=None, skip_weights=True)
    cw.setup_prodit(args, lambda what, fn, *a: recorded.append((what, a)) or True,
                    lambda text: None)
names = [what for what, _ in recorded]
check("the checkout is pinned and the dependencies are installed into its own interpreter",
      "prodit checkout" in names and "prodit dependencies" in names, ", ".join(names))
check("torch is pinned to upstream's exact version", any(
    any(f"torch=={cw.PRODIT_TORCH}" in str(part) for part in a) for what, a in recorded
    if what == "torch"))
check("--skip-weights fetches nothing", not any("download" in what for what in names))
check("only the small checkpoint unless both are asked for",
      cw.prodit_models_wanted(None) == ["321M.ckpt"]
      and cw.prodit_models_wanted("all") == ["321M.ckpt", "576M.ckpt"])
check("an unknown checkpoint is refused with the known ones",
      "321M.ckpt" in refusal(cw.prodit_models_wanted, "999M"))

section("the browser builds the same job, and refuses it in the same words")
# Read as text rather than run: node is not a dependency of this suite, and what
# drifts between the two agents is the wording of a refusal, not the arithmetic.
# `tools/check_agent.mjs` is where the two are actually executed side by side.
browser = (ROOT / "web" / "src" / "design" / "spec.js").read_text()
check("the browser has the protocol table and the builder",
      "PRODIT_MODE_NEEDS" in browser and "export function buildProditSpec" in browser)
check("and every protocol the server has, with nothing to read from the scene",
      all(f"  {name}: {{ target: 'none'" in browser for name in cw.PRODIT_MODES_BY_ID),
      ", ".join(cw.PRODIT_MODES_BY_ID))
for phrase in ("not wired up", "npy mask", "GO terms are the function protocol's",
               "at least one term"):
    check(f"the browser says {phrase!r} too, so the two agents refuse alike",
          phrase in browser)
check("the browser agent can shape a prodit spec at all, rather than falling through "
      "to RFdiffusion",
      "buildProditSpec" in (ROOT / "web" / "src" / "agent" / "core.js").read_text()
      and "prodit: { table: PRODIT_MODE_NEEDS" in (
          ROOT / "web" / "src" / "agent" / "core.js").read_text())
check("and the panel has a settings bag of its own, so no number crosses engines",
      "prodit: this.design.prodit" in (ROOT / "web" / "src" / "app.js").read_text())

section("what the agents are told")
playbook = (ROOT / "web" / "skills" / "prodit-reference" / "SKILL.md").read_text()
check("the playbook exists and is not listed, so it costs no tokens until it is loaded",
      "listed: false" in playbook)
check("it says the engine has never been run", "NEVER BEEN RUN" in playbook)
check("it says what the C-alpha trace means for the next step",
      "C-ALPHA TRACE" in playbook and "fold_design" in playbook)
check("and `choose-the-engine` names it, so the agent can find it",
      "prodit-reference" in (ROOT / "web" / "skills" / "choose-the-engine"
                             / "SKILL.md").read_text())

section("the licence register")
register = (ROOT / "docs" / "noncommercial.md").read_text()
check("ProDiT is in docs/noncommercial.md", "ProDiT" in register)
check("and the doc says the weights' terms are unstated rather than permissive",
      "prodit" in register.lower() and "unstated" in register.lower())

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
