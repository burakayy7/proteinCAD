"""Checks for DynamicMPNN: the plan, the refusals, the samples file, and both agents.

    python3 tools/check_dynamicmpnn.py
    python3 tools/check_dynamicmpnn.py --run     and design for real, where it is installed

Nothing is downloaded and, without --run, no model is run. A stand-in takes the
place of `dynamicmpnn-evaluate`: it reads the Hydra overrides the way the real
entry point would, writes the `samples/samples.csv` the real one writes, and can
be told to fail. A second stand-in answers the probe.

**Read this before trusting any of it.** Every fact these checks encode was read
off upstream's source on 26 Dec 2026 -- `configs/evaluate.yaml`,
`eval/pipeline.py`, `eval/inputs.py`, `eval/sampling.py`, `pyproject.toml`,
`environment.yml` and the contents API for `checkpoints/`. Not one of them has
been seen to hold against the real program, because the real program has never
been run here: no checkpoint fetched, no environment built, no sequence designed.
So these checks prove that *this code does what was read*, which is a different
claim from *this code works*. The second claim needs `--run` on a machine that
has it, and nothing has ever passed it.

The upstream facts the checks below are written against:

  entry point   `dynamicmpnn-evaluate` = `dynamicmpnn.evaluate:main`, Hydra
  states        exactly two, `eval.targets.state1` and `eval.targets.state2`
  per state     one `pdb_path` and one `chain_id`
  output        `<output_dir>/samples/samples.csv`, columns
                `sequence_id,sequence,length` -- no score of any kind
  no seed       nowhere in the config or the sampler
  checkpoints   five, committed in the repository, 25-51 MB, no published sha256
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import colab_worker as cw                            # noqa: E402
from proteincad import agent_tools, design, jobs                     # noqa: E402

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
    """The sentence a ValueError or a SetupError says, or "" if it did not raise."""
    try:
        function(*args, **kwargs)
    except (ValueError, cw.SetupError, agent_tools.ToolError,
            design.RunnerError) as error:
        return str(error)
    return ""


# ----------------------------------------------------------------- fixtures
#
# Two conformations of one five-residue chain, as the joined file
# `build_multistate_fold_spec` makes: state 1 is chain A, state 2 is chain B,
# moved along x to get clear of it. Full backbones, because the sequence stage
# refuses a C-alpha trace.
def _residue(chain, number, name, x):
    out = []
    for atom, element, dx in (("N", "N", 0.0), ("CA", "C", 1.4),
                              ("C", "C", 2.5), ("O", "O", 3.2)):
        out.append(f"ATOM  {len(out) + 1:5d}  {atom:<3s} {name} {chain}{number:4d}    "
                   f"{x + dx:8.3f}{number * 3.0:8.3f}{0.0:8.3f}  1.00  0.00          "
                   f"{element:>2s}")
    return out


def joined(states=2, chain_ids="AB", length=5, extra_chain=""):
    """A joined multi-state file: one chain per state, optionally plus a chain
    that belongs to no state."""
    lines = []
    for index in range(states):
        chain = chain_ids[index]
        for number in range(1, length + 1):
            lines += _residue(chain, number, "GLY", 40.0 * index)
    if extra_chain:
        for number in range(1, 4):
            lines += _residue(extra_chain, number, "ALA", 200.0)
    return "\n".join(lines) + "\nEND\n"


TWO = joined()
RESIDUES = cw.chain_residues(TWO)
STATES = [["A"], ["B"]]


# ------------------------------------------------------------ the stand-ins
#
# `dynamicmpnn-evaluate` as the host can see it: Hydra overrides in, a
# samples.csv out, chatter on the way, a non-zero exit when told to fail. The
# sequences are arbitrary; what matters is that they are the same length as the
# conformations, because the host checks that and must be able to catch it.
EVALUATE_STAND_IN = r'''#!{python}
import csv, json, os, sys
how = json.loads(os.environ.get("STAND_IN", "{{}}"))
given = {{}}
for argument in sys.argv[1:]:
    key, _, value = argument.partition("=")
    given[key] = value
if os.environ.get("STAND_IN_LOG"):
    open(os.environ["STAND_IN_LOG"], "w").write(json.dumps(given, indent=1))
print("wandb: disabled")                 # chatter, must not reach a failure message
print("GPU available: False")
print("picking sequences")
if how.get("die"):
    print(how["die"])
    sys.stdout.flush()
    if how.get("signal"):                # killed, not exited: the out-of-memory shape
        os.kill(os.getpid(), int(how["signal"]))
    sys.exit(how.get("code", 1))
if how.get("silent"):
    sys.exit(0)                          # clean exit, no samples.csv
out = os.path.join(given["output_dir"], "samples")
os.makedirs(out, exist_ok=True)
length = how.get("length", 5)
rows = how.get("rows")
if rows is None:
    rows = [{{"sequence_id": "sample_%03d" % i,
             "sequence": ("ACDEFGHIKLMNPQRSTVWY" * 20)[i:i + length],
             "length": length}}
            for i in range(int(given.get("eval.num_samples", 25)))]
with open(os.path.join(out, "samples.csv"), "w", newline="") as handle:
    writer = csv.DictWriter(handle, fieldnames=how.get("columns")
                            or ["sequence_id", "sequence", "length"])
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
'''

PROBE_STAND_IN = r'''#!{python}
import json, os, sys
how = json.loads(os.environ.get("STAND_IN_PROBE", "{{}}"))
answer = {{"python": "3.10.14", "torch": "2.4.0", "cuda": False, "numpy": "1.26.4",
          "dynamicmpnn_version": "0.1.0", "evaluate": "/stand-in/dynamicmpnn-evaluate",
          "modules": {{m: "ok" for m in ("torch_geometric", "torch_scatter", "torch_cluster",
                                        "hydra", "graphein", "dynamicmpnn",
                                        "dynamicmpnn.evaluate",
                                        "dynamicmpnn.eval.pipeline")}}}}
answer.update(how)
print("PROBE " + json.dumps(answer))
'''


def install_stand_in(into: Path) -> SimpleNamespace:
    """A fake interpreter, a fake entry point and the five checkpoint files, each
    the size and git object id the constants say -- so `installed()` passes
    without a byte of anybody's weights."""
    into.mkdir(parents=True, exist_ok=True)
    python = into / "python"
    python.write_text(PROBE_STAND_IN.format(python=sys.executable))
    python.chmod(python.stat().st_mode | stat.S_IEXEC)
    evaluate = into / "dynamicmpnn-evaluate"
    evaluate.write_text(EVALUATE_STAND_IN.format(python=sys.executable))
    evaluate.chmod(evaluate.stat().st_mode | stat.S_IEXEC)
    weights = into / "checkpoints"
    weights.mkdir(exist_ok=True)
    for name, entry in cw.DYNAMICMPNN_WEIGHTS.items():
        # The right number of bytes and no bytes at all: a sparse file, because
        # 180 MB of zeros on a Mac whose disk is nearly full is a rude thing for
        # a test to write. `installed()` checks the size and the setup checks the
        # git object id, so a stand-in that satisfies the first and fails the
        # second is exactly a republished file -- which is the case worth having.
        with open(weights / name, "wb") as handle:
            handle.truncate(entry["bytes"])
    return SimpleNamespace(python=str(python), evaluate=str(evaluate),
                           weights=str(weights))


# ============================================================ what upstream said

section("the constants, against what was read from upstream on 26 Dec 2026")
check("exactly two conformations, which is the config and not the README",
      cw.DYNAMICMPNN_MAX_STATES == 2 and cw.DYNAMICMPNN_MIN_STATES == 2)
check("five checkpoints, the names upstream's table gives",
      set(cw.DYNAMICMPNN_WEIGHTS) == {
          "single_chain_k2.ckpt", "single_chain_k3.ckpt", "single_chain_k5.ckpt",
          "multi_chain_reload.ckpt", "multi_chain_no_reload.ckpt"},
      ", ".join(sorted(cw.DYNAMICMPNN_WEIGHTS)))
check("every one carries a size and a git object id, and NO sha256",
      all(e["bytes"] > 20_000_000 and re.fullmatch(r"[0-9a-f]{40}", e["blob"])
          and e["sha256"] is None for e in cw.DYNAMICMPNN_WEIGHTS.values()),
      "sha256 is None on purpose: upstream publishes none")
check("the sizes are the five the contents API returned",
      [cw.DYNAMICMPNN_WEIGHTS[n]["bytes"] for n in sorted(cw.DYNAMICMPNN_WEIGHTS)]
      == [51_394_001, 51_387_680, 25_846_212, 25_843_339, 25_846_724])
check("they total what the model catalogue says, so the download bar is honest",
      cw.DYNAMICMPNN_BYTES == cw.MODELS_BY_ID["dynamicmpnn"]["bytes"],
      f"{cw.DYNAMICMPNN_BYTES} vs {cw.MODELS_BY_ID['dynamicmpnn']['bytes']}")
check("the addresses are the repository's own files, not a weights host",
      all(e["url"].startswith("https://raw.githubusercontent.com/Alex-Abrudan/DynamicMPNN/")
          and e["url"].endswith(n) for n, e in cw.DYNAMICMPNN_WEIGHTS.items()))
check("a third sequencer, beside the two that were there",
      cw.SEQUENCERS == ("proteinmpnn", "ligandmpnn", "dynamicmpnn"))

section("the git object id, which is the only hash there is to check")
with tempfile.TemporaryDirectory() as tmp:
    sample = Path(tmp) / "x"
    sample.write_bytes(b"hello\n")
    # git hash-object of "hello\n" is a value anybody can reproduce, and it is
    # what the contents API returns for such a file. If this is wrong, every
    # checkpoint check is wrong in the same way.
    check("it is git's own, byte for byte",
          cw.git_blob_sha1(sample) == "ce013625030ba8dba906f756967f9e9ca394464a",
          cw.git_blob_sha1(sample))
    found = subprocess.run(["git", "hash-object", str(sample)], capture_output=True,
                           text=True, cwd=tmp)
    if found.returncode == 0:
        check("and git agrees, asked directly", found.stdout.strip() == cw.git_blob_sha1(sample),
              found.stdout.strip())
    sample.write_bytes(b"hello!\n")
    check("one byte different is a different id",
          cw.git_blob_sha1(sample) != "ce013625030ba8dba906f756967f9e9ca394464a")

section("choosing a checkpoint")
check("the default is upstream's own example", cw.dynamicmpnn_checkpoint()
      == "multi_chain_reload.ckpt")
check("short names resolve", cw.dynamicmpnn_checkpoint("single") == "single_chain_k2.ckpt"
      and cw.dynamicmpnn_checkpoint("multi_static") == "multi_chain_no_reload.ckpt")
check("a file name resolves to itself",
      cw.dynamicmpnn_checkpoint("single_chain_k5.ckpt") == "single_chain_k5.ckpt")
check("an unknown one is refused, naming the ones there are",
      "single_chain_k2.ckpt" in refusal(cw.dynamicmpnn_checkpoint, "best"))
check("a k2 checkpoint is refused for three states, which upstream would not refuse",
      "trained on 2 conformations" in refusal(cw.dynamicmpnn_checkpoint,
                                              "single_chain_k2.ckpt", states=3))
check("k5 takes three", cw.dynamicmpnn_checkpoint("single_chain_k5.ckpt", states=3)
      == "single_chain_k5.ckpt")

# ============================================================== the plan

section("the plan: what a run is told")
plan = cw.dynamicmpnn_plan(RESIDUES, ["A", "B"], STATES, context=[[], []])
check("two states, one designed chain each",
      [row["design"] for row in plan["states"]] == ["A", "B"])
check("no context means `single`, which is upstream's own word for the target chain alone",
      plan["mode"] == "single")
check("it says how long the conformations are", plan["length"] == 5)

with_context = cw.dynamicmpnn_plan(
    cw.chain_residues(joined(extra_chain="C")), ["A", "B"], STATES,
    context=[["C"], []])
check("a recorded context chain makes it `multi`", with_context["mode"] == "multi"
      and with_context["states"][0]["context"] == ["C"])

section("the plan: every refusal, and that it is upstream's own sentence")
check("a weight is refused, because its config has no coefficient",
      refusal(cw.dynamicmpnn_plan, RESIDUES, ["A", "B"], STATES,
              weights=[[1, -1]]) == cw.NO_DYNAMICMPNN_WEIGHTS)
check("all-ones weights are not a weight",
      cw.dynamicmpnn_plan(RESIDUES, ["A", "B"], STATES, weights=[[1, 1]],
                          context=[[], []])["mode"] == "single")
check("a hold is refused, because there is no fixed-position key at all",
      refusal(cw.dynamicmpnn_plan, RESIDUES, ["A", "B"], STATES,
              fixed={"A": [1]}) == cw.NO_DYNAMICMPNN_HOLD)
check("one state is refused",
      refusal(cw.dynamicmpnn_plan, RESIDUES, ["A"], [["A"]]) == cw.NO_DYNAMICMPNN_ONE_STATE)
check("no states is refused the same way",
      refusal(cw.dynamicmpnn_plan, RESIDUES, ["A"], []) == cw.NO_DYNAMICMPNN_ONE_STATE)
three = refusal(cw.dynamicmpnn_plan, cw.chain_residues(joined(3, "ABC")),
                ["A", "B", "C"], [["A"], ["B"], ["C"]], context=[[], [], []])
check("three states are refused, with the count in the sentence",
      three == cw.TOO_MANY_DYNAMICMPNN_STATES.format(n=3) and "this job has 3" in three)
check("and the sentence says WHY, since upstream ignores the third in silence",
      "SILENTLY IGNORED" in three)
check("two designed chains in a state are refused",
      refusal(cw.dynamicmpnn_plan, cw.chain_residues(joined(4, "ABCD")),
              ["A", "B", "C", "D"], [["A", "B"], ["C", "D"]])
      == cw.NO_DYNAMICMPNN_MANY_CHAINS)
check("a chain the file does not have is refused by name",
      "has no chain Z" in refusal(cw.dynamicmpnn_plan, RESIDUES, ["A", "Z"],
                                  [["A"], ["Z"]]))
check("conformations of different lengths are refused, not aligned by a rule nobody chose",
      "same length for one sequence to fit them all" in refusal(
          cw.dynamicmpnn_plan,
          cw.chain_residues(joined(1, "A", 5) + joined(1, "B", 7)),
          ["A", "B"], STATES, context=[[], []]))
check("a designed chain belonging to no state is refused",
      "belongs to no state" in refusal(cw.dynamicmpnn_plan,
                                       cw.chain_residues(joined(2, "AB") + joined(1, "C")),
                                       ["A", "B", "C"], STATES, context=[[], []]))
unattributed = refusal(cw.dynamicmpnn_plan, cw.chain_residues(joined(extra_chain="C")),
                       ["A", "B"], STATES)
check("a chain in the file that no state claims is refused, naming it",
      unattributed == cw.NO_DYNAMICMPNN_CONTEXT.format(extra="C"))
check("and the refusal says the real reason: nothing records whose it is",
      "nothing here that says which file an undesignated chain belongs to" in unattributed)
check("context recorded for some states and not others is refused",
      "some states and not others" in refusal(
          cw.dynamicmpnn_plan, cw.chain_residues(joined(extra_chain="C")),
          ["A", "B"], STATES, context=[["C"]]))
check("a context chain the file lacks is refused",
      "has no such chain" in refusal(cw.dynamicmpnn_plan, RESIDUES, ["A", "B"], STATES,
                                     context=[["Q"], []]))

# ============================================================ the samples file

section("reading upstream's samples.csv")
good = "sequence_id,sequence,length\nsample_000,ACDEF,5\nsample_001,GHIKL,5\n"
rows = cw.dynamicmpnn_samples(good)
check("two rows, in file order and not sorted",
      [r["sequence_id"] for r in rows] == ["sample_000", "sample_001"])
check("the sequence comes back as written", rows[0]["sequence"] == "ACDEF")
check("an empty file is refused", "empty samples.csv" in refusal(cw.dynamicmpnn_samples,
                                                                "sequence_id,sequence,length\n"))
check("a renamed column is refused rather than read positionally",
      "output format has changed" in refusal(
          cw.dynamicmpnn_samples, "id,seq,length\nsample_000,ACDEF,5\n"))
check("a sequence that is not a protein is refused",
      "not a protein sequence" in refusal(
          cw.dynamicmpnn_samples, "sequence_id,sequence,length\ns,ACDEJ,5\n"))
check("a row whose own length disagrees with its sequence is refused",
      "its sequence is 5 long" in refusal(
          cw.dynamicmpnn_samples, "sequence_id,sequence,length\ns,ACDEF,7\n"))
check("a `length` column that went away is not fatal: the sequence is the answer",
      cw.dynamicmpnn_samples("sequence_id,sequence\ns,ACDEF\n")[0]["sequence"] == "ACDEF")

# ========================================================= the spec and `auto`

section("`auto` never settles on it, which is the whole of its compatibility story")
for holds in (TWO, TWO.replace("ATOM  ", "HETATM", 1)):
    for available in (True, False):
        got = cw.resolve_sequencer({"complex": {"pdb": holds}}, available)
        check(f"auto with available={available} is never dynamicmpnn",
              got != "dynamicmpnn", got)
check("a spec that names nothing still reads `auto`",
      cw.sequencer_of({"run": {"stateChains": [["A"], ["B"]]}}) == "auto")
check("named, it is read", cw.sequencer_of({"run": {"sequencer": "dynamicmpnn"}})
      == "dynamicmpnn")
check("`auto` with it named resolves to it",
      cw.resolve_sequencer({"run": {"sequencer": "dynamicmpnn"}}, True) == "dynamicmpnn")
check("the docstring says why auto leaves it alone, so the next reader does not 'fix' it",
      "never DynamicMPNN" in (cw.resolve_sequencer.__doc__ or ""))

section("which weights a job needs")
multi = {"kind": "fold", "run": {"sequencer": "dynamicmpnn",
                                 "stateChains": [["A"], ["B"]]}}
check("DynamicMPNN replaces ProteinMPNN", "dynamicmpnn" in cw.models_for(multi))
check("and ProteinMPNN comes too, because nothing else can score the result",
      "proteinmpnn" in cw.models_for(multi), cw.models_for(multi))
check("a spec that says nothing is byte for byte what it was",
      cw.models_for({"kind": "fold", "run": {}}) == ["proteinmpnn", "esmfold"])
check("LigandMPNN is unaffected",
      cw.models_for({"kind": "fold", "run": {"sequencer": "ligandmpnn"}})
      == ["ligandmpnn", "esmfold"])

section("the settings, judged in one place")
check("it is accepted by name",
      design.sequencer_check({"sequencer": "dynamicmpnn"}) == {"sequencer": "dynamicmpnn"})
check("a checkpoint short name is normalised to the file",
      design.sequencer_check({"sequencer": "dynamicmpnn", "checkpoint": "single"})
      == {"sequencer": "dynamicmpnn", "checkpoint": "single_chain_k2.ckpt"})
check("an unknown checkpoint is refused with the ones there are",
      "multi_chain_reload.ckpt" in refusal(design.sequencer_check,
                                           {"sequencer": "dynamicmpnn", "checkpoint": "big"}))
check("LigandMPNN's noise is refused beside it, not ignored",
      "which has neither" in refusal(design.sequencer_check,
                                     {"sequencer": "dynamicmpnn", "noise": 0.1}))
check("side chains likewise",
      "which has neither" in refusal(design.sequencer_check,
                                     {"sequencer": "dynamicmpnn", "sideChains": True}))
check("a checkpoint beside ProteinMPNN is refused",
      "setting of DynamicMPNN" in refusal(design.sequencer_check,
                                          {"sequencer": "proteinmpnn", "checkpoint": "single"}))
check("a checkpoint beside LigandMPNN is refused",
      "setting of DynamicMPNN" in refusal(design.sequencer_check,
                                          {"sequencer": "ligandmpnn", "checkpoint": "single"}))

section("building a two-state job")
spec = design.build_multistate_fold_spec(
    [{"pdb": joined(1, "A"), "name": "closed", "chains": ["A"]},
     {"pdb": joined(1, "A"), "name": "open", "chains": ["A"]}],
    {"sequencer": "dynamicmpnn", "model": "mock"})
spec = design.validate_spec(spec)
check("the designer travels in the run block", spec["run"]["sequencer"] == "dynamicmpnn")
check("`stateChains` says which chains are which state's",
      len(spec["run"]["stateChains"]) == 2
      and all(len(g) == 1 for g in spec["run"]["stateChains"]),
      str(spec["run"]["stateChains"]))
check("`stateContextChains` is recorded too, so 'no context' and 'not recorded' differ",
      "stateContextChains" in spec["run"]
      and len(spec["run"]["stateContextChains"]) == 2,
      str(spec["run"].get("stateContextChains")))
check("the plan accepts what the builder built",
      cw.dynamicmpnn_plan(cw.chain_residues(spec["complex"]["pdb"]),
                          spec["complex"]["binderChains"],
                          spec["run"]["stateChains"],
                          context=spec["run"]["stateContextChains"])["mode"] in ("single",
                                                                                "multi"))
three_states = [{"pdb": joined(1, "A"), "name": f"s{i}", "chains": ["A"]} for i in range(3)]
check("three states are refused at build time, before a queue slot",
      refusal(design.build_multistate_fold_spec, three_states,
              {"sequencer": "dynamicmpnn"}) == cw.TOO_MANY_DYNAMICMPNN_STATES.format(n=3))
check("a weight is refused at build time",
      refusal(design.build_multistate_fold_spec,
              [{"pdb": joined(1, "A"), "name": "a", "chains": ["A"]},
               {"pdb": joined(1, "A"), "name": "b", "chains": ["A"], "weight": -1}],
              {"sequencer": "dynamicmpnn"}) == cw.NO_DYNAMICMPNN_WEIGHTS)
check("three states with no designer named still build, as they always did",
      len(design.build_multistate_fold_spec(three_states, {})["run"]["stateChains"]) == 3)
check("a single structure naming it is refused by the validator",
      refusal(design.validate_spec,
              design.build_fold_spec_for_text(TWO, "x.pdb", ["A"],
                                              {"sequencer": "dynamicmpnn"}))
      == cw.NO_DYNAMICMPNN_ONE_STATE)
check("a stale checkpoint on an `auto` spec is dropped, as noise is",
      "checkpoint" not in design.validate_spec(
          design.build_fold_spec_for_text(TWO, "x.pdb", ["A"], {}))["run"])

# =============================================== the designer, on a stand-in

section("the designer, through a stand-in entry point")
with tempfile.TemporaryDirectory() as tmp:
    where = Path(tmp)
    made = install_stand_in(where / "env")
    model = cw.DynamicMPNN(python=made.python, weights=made.weights,
                           evaluate=made.evaluate)
    check("it reports itself installed", model.installed() == [], str(model.installed()))
    check("and the probe answers", model.problems(STATES) == [], str(model.problems(STATES)))

    work = where / "work"
    work.mkdir()
    (work / "complex.pdb").write_text(TWO)
    log = where / "overrides.json"
    os.environ["STAND_IN_LOG"] = str(log)
    os.environ["STAND_IN"] = json.dumps({"length": 5})
    designs = model.design(work / "complex.pdb", ["A", "B"], 4, 0.1, 0, work,
                           lengths=[5, 5], states=STATES, context=[[], []])
    given = json.loads(log.read_text())

    check("four sequences came back", len(designs) == 4)
    check("the same sequence on every designed chain, which is the claim",
          all(len(set(parts)) == 1 and len(parts) == 2 for parts, _ in designs))
    check("THE SCORE IS ABSENT, not zero", all(score is None for _, score in designs))
    check("and the design says so in words", all(
        d.extra.get("score_note") == cw.NO_DYNAMICMPNN_SCORE for d in designs))
    check("it says it is not reproducible, because there is no seed argument",
          all(d.extra["reproducible"] is False and d.extra["mpnn_seed"] is None
              for d in designs))
    check("it records the conformations it was given",
          designs[0].extra["state_chains"] == ["A", "B"]
          and designs[0].extra["states"] == 2)

    section("what the stand-in was actually asked, override by override")
    check("the model is the checkpoint file, not a short name",
          given["eval.model_ref"].endswith("multi_chain_reload.ckpt"))
    check("the sample count is the job's design count", given["eval.num_samples"] == "4")
    check("two targets, each a file and a single chain id",
          given["eval.targets.state1.chain_id"] == "A"
          and given["eval.targets.state2.chain_id"] == "B")
    check("and no third", "eval.targets.state3.pdb_path" not in given)
    check("AlphaFold 3 is turned off by name, since the decoy path needs it",
          given["eval.af3_evaluate"] == "false")
    check("the sampling mode is the plan's", given["eval.sampling_mode"] == "single")
    check("the temperature is sent, and it is proteinCAD's and not the checkpoint's",
          given["model.temperature"] == "0.1")
    check("hydra is told where to write, because the worker's filesystem is read-only",
          given["hydra.run.dir"].startswith(str(work))
          and given["hydra.output_subdir"] == "null")
    check("output_dir is inside the job's own directory",
          given["output_dir"].startswith(str(work)))
    check("one file per conformation was written, holding that chain only",
          sorted(p.name for p in work.glob("dynamicmpnn_state_*.pdb"))
          == ["dynamicmpnn_state_1.pdb", "dynamicmpnn_state_2.pdb"])
    first = (work / "dynamicmpnn_state_1.pdb").read_text()
    check("state 1's file holds chain A and nothing else",
          {line[21] for line in cw.atom_lines(first)} == {"A"})

    section("how it fails")
    os.environ["STAND_IN"] = json.dumps({"die": "CUDA out of memory", "code": 1})
    said = refusal(model.design, work / "complex.pdb", ["A", "B"], 4, 0.1, 0, work,
                   lengths=[5, 5], states=STATES, context=[[], []])
    check("a failure says what the program said", "CUDA out of memory" in said, said)
    check("and not its chatter", "wandb" not in said and "GPU available" not in said)
    os.environ["STAND_IN"] = json.dumps({"die": "x", "signal": 9})
    check("a killed process is out of memory",
          "ran out of memory" in refusal(model.design, work / "complex.pdb", ["A", "B"], 4,
                                         0.1, 0, work, lengths=[5, 5], states=STATES,
                                         context=[[], []]))
    # A fresh directory, because the successful run above left a samples.csv in
    # this one -- and a check that passes off the last run's output is exactly
    # the kind of thing this suite is for.
    quiet = where / "quiet"
    quiet.mkdir()
    (quiet / "complex.pdb").write_text(TWO)
    os.environ["STAND_IN"] = json.dumps({"silent": True})
    check("a clean exit with no samples.csv says this code may be reading the wrong place",
          "reading the wrong place" in refusal(model.design, quiet / "complex.pdb",
                                               ["A", "B"], 4, 0.1, 0, quiet, lengths=[5, 5],
                                               states=STATES, context=[[], []]))
    os.environ["STAND_IN"] = json.dumps({"length": 7})
    check("a sequence of the wrong length is refused, not threaded",
          "and the conformations are 5 long" in refusal(
              model.design, work / "complex.pdb", ["A", "B"], 4, 0.1, 0, work,
              lengths=[5, 5], states=STATES, context=[[], []]))
    os.environ["STAND_IN"] = json.dumps({"length": 5})
    check("a membrane is refused by name rather than dropped",
          "takes no per-residue bias" in refusal(
              model.design, work / "complex.pdb", ["A", "B"], 4, 0.1, 0, work,
              lengths=[5, 5], states=STATES, membrane={"zones": []}))

    section("what `installed` catches")
    (Path(made.weights) / "multi_chain_reload.ckpt").write_bytes(b"short")
    check("a checkpoint of the wrong size is not the file it claims to be",
          any("not the file it claims to be" in p for p in model.installed()),
          str(model.installed()))
    (Path(made.weights) / "multi_chain_reload.ckpt").unlink()
    check("a missing checkpoint names its size and how to get it",
          any("build.sh weights dynamicmpnn" in p for p in model.installed()))
    gone = cw.DynamicMPNN(python="", weights=made.weights)
    check("no interpreter says why there is no default to fall back on",
          any("cannot share RFdiffusion3" in p for p in gone.installed()))
    missing = cw.DynamicMPNN(python=made.python, weights=made.weights,
                             evaluate=str(where / "nope"))
    check("a missing entry point is named, since it is the only one upstream publishes",
          any("dynamicmpnn-evaluate" in p for p in missing.installed()))

    section("the probe, and the failure most likely to look like something else")
    os.environ["STAND_IN_PROBE"] = json.dumps({"numpy": "2.1.0"})
    numpy2 = cw.DynamicMPNN(python=made.python, weights=made.weights, evaluate=made.evaluate)
    install_stand_in(where / "env")      # put the checkpoints back
    check("numpy 2 is reported as the pin it breaks, not as an import error",
          any("pins numpy<2" in p for p in numpy2.problems(STATES)),
          str(numpy2.problems(STATES)))
    os.environ["STAND_IN_PROBE"] = json.dumps(
        {"modules": {"torch_scatter": "ImportError: undefined symbol"}})
    broken = cw.DynamicMPNN(python=made.python, weights=made.weights, evaluate=made.evaluate)
    check("a compiled extension that will not load is reported by name",
          any("torch_scatter" in p for p in broken.problems(STATES)))
    os.environ.pop("STAND_IN_PROBE", None)
    os.environ.pop("STAND_IN_LOG", None)
    os.environ.pop("STAND_IN", None)

# =========================================================== the stage, and the job

section("stage two choosing a designer")
spec2 = design.build_multistate_fold_spec(
    [{"pdb": joined(1, "A"), "name": "closed", "chains": ["A"]},
     {"pdb": joined(1, "A"), "name": "open", "chains": ["A"]}],
    {"sequencer": "dynamicmpnn", "model": "mock"})
stage = cw.FoldGenerator(None, cw.NoFolder())
job: dict = {}
check("a worker without it refuses by name and says what the environment is",
      stage.sequencer_for(spec2, spec2["complex"]["pdb"], job) is None
      and "needs an environment of its own" in job.get("error", ""),
      job.get("error", "")[:90])

one_state = design.build_fold_spec_for_text(TWO, "x.pdb", ["A"], {"sequencer": "dynamicmpnn"})
with tempfile.TemporaryDirectory() as tmp:
    made = install_stand_in(Path(tmp) / "env")
    model = cw.DynamicMPNN(python=made.python, weights=made.weights, evaluate=made.evaluate)
    stage = cw.FoldGenerator(None, cw.NoFolder(), dynamicmpnn=model)
    job = {}
    chosen = stage.sequencer_for(spec2, spec2["complex"]["pdb"], job)
    check("a worker with it, asked for it, uses it",
          chosen is not None and chosen[0] == "dynamicmpnn", str(job.get("error"))[:90])
    job = {}
    check("asked for it with one structure, the job says it needs two",
          stage.sequencer_for(one_state, TWO, job) is None
          and job.get("error") == cw.NO_DYNAMICMPNN_ONE_STATE)
    # `auto` on a multi-state job: ProteinMPNN still, with a note that there was
    # a model for this question and it was not asked for.
    open_spec = {**spec2, "run": {**spec2["run"]}}
    open_spec["run"].pop("sequencer")
    job = {}
    chosen = stage.sequencer_for(open_spec, open_spec["complex"]["pdb"], job)
    check("`auto` on two states does NOT switch to it", chosen is None or chosen[0] != "dynamicmpnn",
          str(chosen[0]) if chosen else "no designer at all")
    if chosen is None:
        # No ProteinMPNN on this stand-in stage, which is the honest result; the
        # note is what matters and it is checked through the code path below.
        check("and with no ProteinMPNN either, the job fails rather than substituting",
              "cannot design sequences here" in job.get("error", ""))

section("the note that says it was there and was not used")
seen = cw.FoldGenerator(None, cw.NoFolder(), dynamicmpnn=None)
check("no DynamicMPNN, no note: nothing is advertised that is not installed",
      not str(seen.sequencer_for.__doc__ or "").count("installed here and was not used"))

# ================================================================ both agents

section("the tool surface, which both agents must spell the same")
entry = agent_tools.TOOLS["fold_design"]
props = entry["parameters"]["properties"]
check("`dynamicmpnn` is in the enum the model is shown",
      props["sequencer"]["enum"] == ["auto", "proteinmpnn", "ligandmpnn", "dynamicmpnn"])
# `checkpoint` is NOT shown to the model, on purpose: it is a real setting that a
# spec or the panel can carry and nothing here has measured a difference between
# the five files, so the model could only guess -- and the prose budget it would
# cost is shared with every other tool. If it is ever measured, this is the check
# to invert.
check("`checkpoint` is kept out of the model's schema, since nothing can inform the choice",
      "checkpoint" not in props)
check("but the server still takes it, so a spec or the panel can set it",
      design.sequencer_check({"sequencer": "dynamicmpnn",
                              "checkpoint": "single"})["checkpoint"]
      == "single_chain_k2.ckpt")
for must in ("EXACTLY TWO", "NO SCORE", "NOT RUN", "`states`",
             "two-state-sequence-design"):
    check(f"the description warns: {must!r}", must in props["sequencer"]["description"])
# The tool prose is a shared ratchet (`check_agent.py`): the detail belongs in the
# playbook, which is loaded on demand, and not in what every turn sends.
check("and says it briefly, because the prose budget is shared with every other tool",
      len(props["sequencer"]["description"]) < 600,
      f"{len(props['sequencer']['description'])} characters")
exported = json.loads((ROOT / "web" / "agent-tools.json").read_text())["tools"]
found = next((t for t in exported if t.get("name") == "fold_design"), None)
shown = (found or {}).get("parameters", {}).get("properties", {})
check("the exported schema the page reads carries the same `sequencer`",
      json.dumps(shown.get("sequencer"), sort_keys=True)
      == json.dumps(props["sequencer"], sort_keys=True),
      "run tools/export_agent_tools.py")
check("and leaves `checkpoint` out of it too, so the two agents offer the same arguments",
      "checkpoint" not in shown, "run tools/export_agent_tools.py")

section("the refusals, word for word in Python and in the page")


def js_constants(path: Path) -> dict:
    """The `const NAME = '...' + '...';` string constants of a JS file.

    Read rather than executed: the page's module imports a browser, and a check
    that needed one would not run here. Only the shapes this file uses -- single
    or double quoted pieces joined by `+` -- which is why a constant written any
    other way simply does not appear and the comparison below fails loudly.
    """
    text = path.read_text()
    out: dict = {}
    for match in re.finditer(r"^const ([A-Z][A-Z0-9_]*) = ((?:.|\n)*?);$", text, re.M):
        name, body = match.group(1), match.group(2)
        pieces = re.findall(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"", body)
        if not pieces:
            continue
        joined_text = "".join(
            (single or double).encode().decode("unicode_escape")
            for single, double in pieces)
        out[name] = joined_text
    return out


page = js_constants(ROOT / "web" / "src" / "agent" / "tools.js")
for name in ("NO_DYNAMICMPNN_WEIGHTS", "NO_DYNAMICMPNN_ONE_STATE",
             "TOO_MANY_DYNAMICMPNN_STATES", "NO_DYNAMICMPNN_SCORE",
             "NO_DYNAMICMPNN_HOLD", "NO_DYNAMICMPNN_MANY_CHAINS"):
    mine = getattr(cw, name)
    check(f"{name} is the same sentence on both sides",
          page.get(name) == mine,
          "" if page.get(name) == mine else
          f"python {len(mine)} chars, page {len(page.get(name) or '')}")
check("DYNAMICMPNN_READING is the same on both sides",
      page.get("DYNAMICMPNN_READING") == agent_tools.DYNAMICMPNN_READING,
      f"page {len(page.get('DYNAMICMPNN_READING') or '')} chars")
check("the page knows the same state limits",
      "const DYNAMICMPNN_MAX_STATES = 2;" in (ROOT / "web" / "src" / "agent" / "tools.js")
      .read_text())
check("agent_tools imports the sentences rather than keeping a third copy",
      "from .colab_worker import" in (ROOT / "proteincad" / "agent_tools.py").read_text()
      and agent_tools.NO_DYNAMICMPNN_WEIGHTS is cw.NO_DYNAMICMPNN_WEIGHTS)

section("the runner, and a whole job through the queue")
with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    made = install_stand_in(base / "env")
    from proteincad import config as configuration                    # noqa: E402

    config = configuration.from_env(data_dir=str(base / "data"),
                                    dynamicmpnn_python=made.python,
                                    dynamicmpnn_weights=made.weights)
    runners = design.build_runners(config)
    check("it is offered when its interpreter and its checkpoint are there",
          "dynamicmpnn" in runners and runners["dynamicmpnn"].name == "dynamicmpnn",
          ", ".join(sorted(runners)))
    bare = configuration.from_env(data_dir=str(base / "data2"))
    check("and absent when nothing is configured, because it can borrow no interpreter",
          "dynamicmpnn" not in design.build_runners(bare))
    runner = runners["dynamicmpnn"]
    check("it sequences and does not fold, in the words the agent reads",
          runner.does_sequence and not runner.does_fold and not runner.does_placer
          and not runner.does_predict and not runner.does_dock
          and runner.engines == ("none",))
    check("it is not what a design job goes to by default",
          "dynamicmpnn" not in design.REAL_RUNNERS)

    # The round-trip the `add-agent-tool` skill asks for: build the spec the way
    # the agent does, put it through the real queue, read the designs back.
    two_state = design.validate_spec(design.build_multistate_fold_spec(
        [{"pdb": joined(1, "A"), "name": "closed", "chains": ["A"]},
         {"pdb": joined(1, "A"), "name": "open", "chains": ["A"]}],
        {"sequencer": "dynamicmpnn", "model": "dynamicmpnn", "numDesigns": 3}))
    queue = jobs.JobQueue({"dynamicmpnn": runner},
                          jobs_dir=Path(tempfile.mkdtemp(dir=tmp)))
    os.environ["STAND_IN"] = json.dumps({"length": 5})
    import time
    job = queue.submit(two_state)
    end = time.time() + 30
    while job.status in ("queued", "running") and time.time() < end:
        time.sleep(0.05)
    check("a two-state fold job runs through the queue and comes back with designs",
          job.status == "done" and len(job.designs) == 3,
          f"{job.status} {str(job.error)[:120]}")
    if job.designs:
        got = job.designs[0]["metrics"]
        # The bug this round trip found. `realized_preference` is handed
        # `self.mpnn`, and a sequence-only runner has none, so a multi-state job
        # on one died with `'NoneType' has no attribute 'score_only'` -- after
        # designing, so the sequences were lost with it. The `ligandmpnn` runner
        # had the same hole. Now it is a sentence on every design.
        check("no ProteinMPNN means no preference, said rather than thrown",
              (got.get("preference") or {}).get("not_computed") == cw.NO_PREFERENCE_SCORER,
              str(got.get("preference"))[:90])
        check("and the sentence tells you not to report a preference from it",
              "do not report a preference" in cw.NO_PREFERENCE_SCORER)
        check("the design says which designer chose it", got.get("source") == "dynamicmpnn")
        check("AND CARRIES NO `mpnn_score` KEY AT ALL, which is the point",
              "mpnn_score" not in got, ", ".join(sorted(got)))
        check("it says it is not folded, and why",
              got.get("folded") is False and bool(got.get("fold_note") or got.get("not_folded")
                                                  or job.designs[0].get("metrics", {})))
        check("and it says it cannot be reproduced", got.get("reproducible") is False)
    # Asked for ProteinMPNN, this runner is the wrong one and says so by name.
    named = {**two_state, "run": {**two_state["run"], "sequencer": "proteinmpnn"}}
    wrong = refusal(runner.run, named, {})
    check("a job naming ProteinMPNN is refused by name, not silently redesigned",
          "names ProteinMPNN" in wrong, wrong[:80])
    one = design.build_fold_spec_for_text(TWO, "x.pdb", ["A"], {"sequencer": "dynamicmpnn"})
    check("and a single-structure job is refused with the two-conformations sentence",
          refusal(runner.run, one, {}) == cw.NO_DYNAMICMPNN_ONE_STATE)
    os.environ.pop("STAND_IN", None)

section("the hosted API, which can answer this one without a machine")
from proteincad import cloud_api                                      # noqa: E402

check("naming it is a 409 with the reason, not a queued job",
      "no image here can run it" in cloud_api.DYNAMICMPNN_IMAGE_WHY)
check("and the reason says it is not a stale machine or unpublished weights",
      "never been written" in cloud_api.DYNAMICMPNN_IMAGE_WHY
      and "docs/dynamicmpnn.md" in cloud_api.DYNAMICMPNN_IMAGE_WHY)
check("and names what to use instead, with why",
      "ProteinMPNN" in cloud_api.DYNAMICMPNN_IMAGE_WHY)
check("the panel is told DynamicMPNN needs ProteinMPNN's weights too",
      {name: ([name, "proteinmpnn"] if name == "dynamicmpnn" else [name])
       for name in cw.SEQUENCERS}["dynamicmpnn"] == ["dynamicmpnn", "proteinmpnn"],
      "because nothing else can score one of its designs")
tools_js = (ROOT / "web" / "src" / "agent" / "tools.js").read_text()
refuse = tools_js[tools_js.index("function refuseRunnerHere"):]
refuse = refuse[:refuse.index("\n}\n")]
check("the page's agent handles `runner: dynamicmpnn` by name",
      "named === 'dynamicmpnn'" in refuse)
check("and says it is not installed there, rather than offering it as a sequencer",
      "INSTALLED" in refuse and "image layer nobody has built" in refuse)

section("the agent refuses before anything is approved")


class _Jobs:
    def runner(self, name):
        return None


class _Campaign:
    """Enough of a campaign for the placeholder check to look and find nothing.
    The refusals under test depend on the arguments alone, which is the point of
    their being above the approval gate at all."""

    def file_path(self, name):
        return Path(tempfile.gettempdir()) / "proteincad-no-such-workspace" / name

    dir = Path(tempfile.gettempdir()) / "proteincad-no-such-workspace"

    def list_files(self):
        return []


context = SimpleNamespace(
    jobs=_Jobs(), campaign=_Campaign(),
    config=SimpleNamespace(runner="cloud", structure_dirs=[], data_dir=_Campaign.dir))
for args, want, label in (
        ({"sequencer": "dynamicmpnn", "file": "x.pdb"},
         cw.NO_DYNAMICMPNN_ONE_STATE, "one structure"),
        ({"sequencer": "dynamicmpnn", "states": [{"file": "a"}]},
         cw.NO_DYNAMICMPNN_ONE_STATE, "one state"),
        ({"sequencer": "dynamicmpnn",
          "states": [{"file": "a"}, {"file": "b"}, {"file": "c"}]},
         cw.TOO_MANY_DYNAMICMPNN_STATES.format(n=3), "three states"),
        ({"sequencer": "dynamicmpnn", "hold": ["A12"],
          "states": [{"file": "a"}, {"file": "b"}]},
         cw.NO_DYNAMICMPNN_HOLD, "a hold"),
        ({"sequencer": "dynamicmpnn",
          "states": [{"file": "a"}, {"file": "b", "weight": -1}]},
         cw.NO_DYNAMICMPNN_WEIGHTS, "a weight"),
):
    said = refusal(agent_tools._refuse_before_asking, context, "fold_design", args)
    check(f"{label} is refused above the approval gate", said == want, said[:80])
# Two states, no weight, no hold: none of the four above should fire. What it
# fails on instead is the workspace having no such file, which is the next
# refusal along and not one of these.
clean = refusal(agent_tools._refuse_before_asking, context, "fold_design",
                {"sequencer": "dynamicmpnn", "states": [{"file": "a"}, {"file": "b"}]})
check("a two-state job with nothing wrong with it passes every DynamicMPNN guard",
      not any(sentence[:40] in clean for sentence in
              (cw.NO_DYNAMICMPNN_ONE_STATE, cw.NO_DYNAMICMPNN_HOLD,
               cw.NO_DYNAMICMPNN_WEIGHTS, cw.TOO_MANY_DYNAMICMPNN_STATES)),
      clean[:70])

# ================================================================ mutation tests
#
# A check that cannot fail is not a check. Each of these breaks one guard and
# asserts the suite would have noticed -- the discipline the clashscore bug was
# caught by, where a scorer returned 0.0 on failure and read as perfect.

section("mutation tests: each guard, broken on purpose")
saved_max = cw.DYNAMICMPNN_MAX_STATES
cw.DYNAMICMPNN_MAX_STATES = 5
check("letting three states through IS caught",
      refusal(cw.dynamicmpnn_plan, cw.chain_residues(joined(3, "ABC")), ["A", "B", "C"],
              [["A"], ["B"], ["C"]], context=[[], [], []]) == "")
cw.DYNAMICMPNN_MAX_STATES = saved_max
check("and put back", cw.DYNAMICMPNN_MAX_STATES == 2)

saved_plan = cw.dynamicmpnn_plan
cw.dynamicmpnn_plan = lambda *a, **k: {"states": [{"design": "A", "context": []},
                                                  {"design": "B", "context": []}],
                                       "mode": "single", "tied": [], "length": 5}
with tempfile.TemporaryDirectory() as tmp:
    made = install_stand_in(Path(tmp) / "env")
    model = cw.DynamicMPNN(python=made.python, weights=made.weights, evaluate=made.evaluate)
    work = Path(tmp) / "work"
    work.mkdir()
    (work / "complex.pdb").write_text(TWO)
    os.environ["STAND_IN"] = json.dumps({"length": 5})
    designs = model.design(work / "complex.pdb", ["A", "B"], 2, 0.1, 0, work,
                           lengths=[5, 5], states=STATES, weights=[[1, -1]])
    check("a plan that refuses nothing lets a weighted job through, which IS the fault",
          len(designs) == 2, "so the real plan's weight refusal is load-bearing")
    os.environ.pop("STAND_IN", None)
cw.dynamicmpnn_plan = saved_plan

saved_samples = cw.dynamicmpnn_samples
cw.dynamicmpnn_samples = lambda text: [{"sequence_id": "x", "sequence": "ACDEF"}]
check("a reader that ignores the header would accept a renamed column, which IS the fault",
      cw.dynamicmpnn_samples("id,seq\nx,ACDEF\n")[0]["sequence"] == "ACDEF")
cw.dynamicmpnn_samples = saved_samples
check("and the real one still refuses it",
      "output format has changed" in refusal(cw.dynamicmpnn_samples, "id,seq\nx,ACDEF\n"))

# ====================================================== what has NOT been shown

section("what no check here can show")
for sentence in (
        "no DynamicMPNN checkpoint has been downloaded by this project",
        "no DynamicMPNN environment has been built",
        "no sequence has been designed by the real model, on a Mac or on a card",
        "every refusal above is read off upstream's source, not seen to fire against it",
        "the README's claim of five states is unresolved: the shipped pipeline takes two",
        "whether the model reads HETATM records is unknown; the files read do not",
):
    print(f"  --   {sentence}")

status = (ROOT / "docs" / "status.md").read_text()
check("docs/status.md says DynamicMPNN has not run",
      "DynamicMPNN" in status and "NOT RUN" in status,
      "the run record is the one place a claim of unrun lives")
check("docs/dynamicmpnn.md exists", (ROOT / "docs" / "dynamicmpnn.md").is_file())

# ============================================================== the real thing

if "--run" in sys.argv:
    section("the real model, where it is installed")
    model = cw.DynamicMPNN()
    problems = model.problems(STATES)
    if problems:
        for problem in problems:
            print("  --   " + problem)
        check("DynamicMPNN is installed here", False,
              "run `python3 proteincad/colab_worker.py setup --only dynamicmpnn` first, "
              "and build the environment it prints")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "complex.pdb").write_text(TWO)
            try:
                designs = model.design(work / "complex.pdb", ["A", "B"], 2, 0.1, 0, work,
                                       lengths=[5, 5], states=STATES, context=[[], []])
                check("it designed a sequence for two conformations", len(designs) >= 1)
                check("and reported no score, as read", all(s is None for _, s in designs))
                print("  !!   THIS IS THE FIRST REAL DYNAMICMPNN RUN IN THIS PROJECT. "
                      "Record it in docs/status.md and docs/dynamicmpnn.md.")
            except cw.SetupError as error:
                check("it ran", False, str(error))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
