#!/usr/bin/env python3
"""Checks for BioEmu: the refusals, the hardware gate, and the ensemble reader.

    python3 tools/check_bioemu2.py

**No BioEmu run is involved.** Neither model is installed here and neither can
be: upstream need Linux and an NVIDIA GPU, and this is a Mac. So what is tested
is everything on this side of the model -- the plan the server and the worker
both run, the VRAM gate, the probe against a STAND-IN interpreter, and the
arithmetic that reads an ensemble once one exists.

The arithmetic is tested against a PLANTED ANSWER rather than against a BioEmu
output, which there is none of: calmodulin's C lobe (`tools/fixtures/`) is
turned through exactly 0, 30 and 60 degrees to make a 3/4/2 split, and the
reader has to come back with three clusters of those sizes and with the three
turned-by-nothing copies sitting on the reference. A whole-molecule rotation
has to come back as zero, because superposition removes it. Both are things a
wrong implementation gets wrong.

What this CANNOT check, and docs/bioemu2.md says so in the same words: whether
`bioemu2` accepts the call the worker builds, whether anything in the image can
turn its .xtc into PDB models, and whether the model fits on any card this
deployment can start.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import colab_worker as worker          # noqa: E402
from proteincad import headless                        # noqa: E402

FIXTURE = ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb"

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}" + (f"  ({detail})" if detail else ""))
    else:
        failed += 1
        print(f"  FAIL {name}" + (f"  ({detail})" if detail else ""))


def section(title: str) -> None:
    print(f"\n{title}")


# ----------------------------------------------------------------- fixtures


def turned(pdb: str, degrees: float, low: int = 82, high: int = 147,
           shift: float = 0.0) -> str:
    """Residues `low`-`high` turned about the z axis, the rest left alone."""
    radians = math.radians(degrees)
    cos, sin = math.cos(radians), math.sin(radians)
    out = []
    for line in pdb.split("\n"):
        if not line.startswith(("ATOM  ", "HETATM")) or len(line) < 54:
            out.append(line)
            continue
        try:
            seq = int(line[22:26])
        except ValueError:
            out.append(line)
            continue
        if not low <= seq <= high:
            out.append(line)
            continue
        x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
        out.append(line[:30] + f"{cos * x - sin * y:8.3f}{sin * x + cos * y:8.3f}"
                   f"{z + shift:8.3f}" + line[54:])
    return "\n".join(out)


def multi_model(pieces: list) -> str:
    body = "\n".join(f"MODEL     {index + 1:4d}\n{text}\nENDMDL"
                     for index, text in enumerate(pieces))
    return f"REMARK 400 a planted ensemble, not a BioEmu output\n{body}\nEND\n"


def planted() -> tuple[str, str, list]:
    """(the ensemble as one file, the reference, the angle of each sample)."""
    reference = FIXTURE.read_text()
    angles = [0, 0, 0, 30, 30, 30, 30, 60, 60]
    pieces = []
    seen: dict = {}
    for angle in angles:
        seen[angle] = seen.get(angle, 0) + 1
        pieces.append(turned(reference, angle, shift=0.01 * (seen[angle] - 1)))
    return multi_model(pieces), reference, angles


# ------------------------------------------------------- the stand-in worker


PROBE_STAND_IN = """#!/usr/bin/env python3
# A stand-in for an interpreter with BioEmu in it. It answers the probe and
# nothing else: there is no model here and nothing pretends there is.
import json, sys
found = json.loads(%s)
for index, argument in enumerate(sys.argv):
    if argument == "-c":
        print("BIOEMU_PROBE " + json.dumps(found))
        sys.exit(0)
sys.exit("this stand-in only answers the probe")
"""


def stand_in(directory: Path, found: dict) -> str:
    path = directory / "fake-python"
    path.write_text(PROBE_STAND_IN % json.dumps(json.dumps(found)))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


# ------------------------------------------------------------------- the plan


def test_plan() -> None:
    section("the plan: one function the server and the worker both run")

    good = worker.bioemu_plan({"run": {"sequence": "ACDEFGHIKLMNPQRSTVWY" * 4,
                                       "numSamples": 32}})
    check("a sequence and a sample count is a job", not good["problems"],
          str(good["problems"]))
    check("and it resolves to BioEmu-2 by default", good["sampler"] == "bioemu2",
          good["sampler"])
    check("with upstream's own step count", good["steps"] == 200, str(good["steps"]))
    check("the plan says plainly that nothing has ever run",
          "has ever finished in this build" in good["never_run"]
          and "not learned from a run" in good["never_run"], good["never_run"][:70])

    cases = [
        ("no sequence and no structure", {"run": {}}, "needs either a sequence"),
        ("a sequence that is not one", {"run": {"sequence": "MKVZZZ"}},
         "not amino-acid letters"),
        ("one sample", {"run": {"sequence": "MKV" * 10, "numSamples": 1}},
         "two or more samples"),
        ("more samples than the reader takes",
         {"run": {"sequence": "MKV" * 10, "numSamples": 5000}}, "more than this build reads"),
        ("a batch bigger than the ensemble",
         {"run": {"sequence": "MKV" * 10, "numSamples": 8, "batchSize": 99}},
         "cannot be more than"),
        ("a model that is not here", {"run": {"sequence": "MKV" * 10, "sampler": "bioemu9"}},
         "not a BioEmu model here"),
        ("BioEmu-1 and a complex",
         {"run": {"sequences": ["MKV" * 10, "AAA" * 10], "sampler": "bioemu1"}},
         "single-protein model"),
        ("BioEmu-1 and a ligand",
         {"run": {"sequence": "MKV" * 10, "sampler": "bioemu1", "ligands": ["HEM"]}},
         "cannot see a ligand"),
    ]
    for name, spec, wanted in cases:
        plan = worker.bioemu_plan(spec)
        said = " ".join(plan["problems"])
        check(f"refused: {name}", wanted in said, said[:110] or "nothing was said")

    complex_job = worker.bioemu_plan({"run": {"sequences": ["MKV" * 10, "AAA" * 10],
                                              "ligands": ["ATP"]}})
    check("BioEmu-2 takes a complex with a ligand in it", not complex_job["problems"],
          str(complex_job["problems"]))

    here = worker.bioemu_plan({"run": {"sequence": "MKV" * 10}}, here=True)
    if sys.platform == "linux":
        check("on Linux the local check is about the interpreter, not the platform",
              all("macOS and Windows" not in p for p in here["problems"]))
    else:
        check("off Linux it refuses by name, in upstream's own words",
              any("macOS and Windows are not supported" in p for p in here["problems"]),
              " ".join(here["problems"])[:110])


def test_hardware() -> None:
    section("the hardware gate")

    floor = worker.bioemu_min_vram_gb()
    check("the floor is the card the model card calls the smallest tested one",
          floor == 80.0, f"{floor:g} GB")
    check("and it is a setting, not a constant",
          "PROTEINCAD_BIOEMU_MIN_VRAM_GB" in Path(worker.__file__).read_text())

    for machine in worker.GPUS:
        trouble = worker.bioemu_machine_problem(machine["id"])
        if machine["vram_gb"] >= floor:
            check(f"{machine['id']} ({machine['vram_gb']} GB) is allowed", not trouble, trouble[:90])
            continue
        check(f"{machine['id']} ({machine['vram_gb']} GB) is refused", bool(trouble))
        check("  and the refusal quotes the model card", "80 GB A100" in trouble)
        check("  and does not hide the README's own list", "README" in trouble)
        check("  and says how to run it anyway",
              "PROTEINCAD_BIOEMU_MIN_VRAM_GB" in trouble and "GPUS" in trouble)
        check("  and names the roomiest machine this deployment has, from the catalogue",
              max(worker.GPUS, key=lambda gpu: gpu["vram_gb"])["id"] in trouble)
        check("  and names no card the catalogue does not have",
              not re.search(r"\b(p4d|p5|g5)\b", trouble), trouble[:80])

    for machine in worker.CPUS:
        trouble = worker.bioemu_machine_problem(machine["id"])
        check(f"{machine['id']} has no card and is refused for that",
              "no card at all" in trouble, trouble[:80])

    check("a machine this build has never heard of is not refused on a guess",
          worker.bioemu_machine_problem("p5.48xlarge") == "",
          repr(worker.bioemu_machine_problem("p5.48xlarge")))

    os.environ["PROTEINCAD_BIOEMU_MIN_VRAM_GB"] = "16"
    try:
        check("the setting opens the gate for a card that has been measured",
              worker.bioemu_min_vram_gb() == 16.0
              and worker.bioemu_machine_problem("g4dn.xlarge") == "")
        os.environ["PROTEINCAD_BIOEMU_MIN_VRAM_GB"] = "nonsense"
        check("and a setting that is not a number falls back to the card's figure",
              worker.bioemu_min_vram_gb() == 80.0)
    finally:
        os.environ.pop("PROTEINCAD_BIOEMU_MIN_VRAM_GB", None)

    plan = worker.bioemu_plan({"run": {"sequence": "MKV" * 20}},
                              instance_type=worker.DEFAULT_GPU)
    check("the plan carries the machine's refusal, so the API refuses before a boot",
          any("has not been shown to fit" in p for p in plan["problems"]),
          " ".join(plan["problems"])[:90])


def test_submission() -> None:
    section("submitting one: the server and the hosted API")

    from proteincad import design

    spec = design.validate_spec({"kind": "ensemble",
                                 "run": {"sequence": "ACDEFGHIKLMNPQRSTVWY" * 4,
                                         "numSamples": 32}})
    check("a valid ensemble spec is accepted and carries its plan as `preview`",
          spec["preview"]["sampler"] == "bioemu2" and spec["preview"]["samples"] == 32)
    check("and the preview says nothing has run", "never_run" in spec["preview"])
    try:
        design.validate_spec({"kind": "ensemble", "run": {}})
    except ValueError as error:
        check("a spec with no system is refused where it is submitted",
              "needs either a sequence" in str(error), str(error)[:80])
    else:
        check("a spec with no system is refused where it is submitted", False, "accepted")

    class Job:
        error = ""
        designs: list = []

    try:
        design.MockRunner().run({"kind": "ensemble"}, Job())
    except design.RunnerError as error:
        check("the MOCK runner refuses to stand in for an ensemble",
              "cannot stand in" in str(error) and "no way to tell it from a result" in str(error))
    else:
        check("the MOCK runner refuses to stand in for an ensemble", False, "it made one")

    from proteincad import cloud_api

    good = {"kind": "ensemble", "run": {"sequence": "ACDEFGHIKLMNPQRSTVWY" * 4,
                                        "numSamples": 32}}
    try:
        cloud_api.clean_spec(dict(good))
    except cloud_api.ApiError as error:
        check("the hosted API refuses it before a card is started", getattr(error, "status", 0) == 409,
              f"{getattr(error, 'status', 0)}: {str(error)[:70]}")
        check("and says nothing was charged for it", "nothing was charged" in str(error))
        check("and that no machine here clears the gate",
              "No machine this deployment can start" in str(error))
    else:
        check("the hosted API refuses it before a card is started", False,
              "it accepted the job, which means a card would be started for it")

    os.environ["PROTEINCAD_BIOEMU_MIN_VRAM_GB"] = "16"
    try:
        accepted = cloud_api.clean_spec(dict(good))
        check("a deployment that has MEASURED that it fits can run it, with no code change",
              accepted["run"]["numSamples"] == 32 and accepted["run"]["numDesigns"] == 1)
    except cloud_api.ApiError as error:
        check("a deployment that has MEASURED that it fits can run it, with no code change",
              False, str(error)[:80])
    finally:
        os.environ.pop("PROTEINCAD_BIOEMU_MIN_VRAM_GB", None)


def test_worker() -> None:
    section("the worker stage, against a stand-in interpreter")

    check("the stage is named for the kind it answers",
          worker.BioEmuGenerator.name == "ensemble")

    # The route, rather than the name: a stage nothing reaches is a stage that
    # does not exist. Built the way the worker builds it, with an argument
    # namespace that answers every flag with "" -- so nothing is installed and
    # every generator reports what is missing instead of running.
    class Blank:
        def __getattr__(self, attribute):
            if attribute.startswith("__"):
                raise AttributeError(attribute)
            return ""

    arguments = Blank()
    arguments.generator = "rfdiffusion"
    pipeline = worker.build_generator(arguments)
    check("`ensemble` is one of the stages the worker builds",
          "ensemble" in pipeline.stages
          and isinstance(pipeline.stages["ensemble"], worker.BioEmuGenerator),
          ", ".join(sorted(pipeline.stages)))
    routed = {"designs": [], "progress": 0, "cancel": False, "stage": "", "error": ""}
    pipeline.generate({"kind": "ensemble", "run": {"sequence": "MKV" * 10}}, routed)
    check("and a job of that kind reaches it and comes back refused, not unrouted",
          "this BioEmu job was not run" in routed["error"]
          and "cannot run" not in routed["error"], routed["error"][:80])
    check("with no design behind it", routed["designs"] == [])
    check("and an ensemble job needs a card, like every other job that is not stage three",
          worker.needs_gpu({"kind": "ensemble"}))

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        nothing = worker.BioEmuGenerator(python="")
        check("with no interpreter configured it says what installs it",
              "pip install" in " ".join(nothing.installed())
              and "bioemu2[cuda]" in " ".join(nothing.installed()))
        check("and says that nothing here has run it",
              "has run it" in " ".join(nothing.installed()))

        absent = worker.BioEmuGenerator(python=str(directory / "not-here"))
        check("an interpreter that is not there is named",
              "no BioEmu interpreter at" in " ".join(absent.installed()))

        empty = worker.BioEmuGenerator(python=stand_in(directory, {"python": "3.12.0"}))
        check("an environment without the package is refused by name",
              "is importable" in " ".join(empty.problems()), " ".join(empty.problems())[:80])

        no_reader = worker.BioEmuGenerator(
            python=stand_in(directory / "a" if (directory / "a").mkdir() or True else directory,
                            {"bioemu2": "0.1.0rc0", "mdtraj": None, "MDAnalysis": None}))
        check("the package without a trajectory reader is refused, with the reason",
              any("read the trajectory" in problem for problem in no_reader.problems()),
              " ".join(no_reader.problems())[:90])

        (directory / "b").mkdir()
        ready = worker.BioEmuGenerator(
            python=stand_in(directory / "b", {"bioemu2": "0.1.0rc0", "mdtraj": "1.10.0"}))
        check("the package with a reader has no problems to report", not ready.problems(),
              " ".join(ready.problems())[:90])

        # The refusal path must leave nothing behind that looks like a result.
        job = {"designs": [], "progress": 0, "cancel": False, "stage": "", "error": ""}
        ready.generate({"kind": "ensemble", "run": {"sequence": "MKV" * 10,
                                                    "sampler": "bioemu1",
                                                    "ligands": ["HEM"]}}, job)
        check("a job it cannot run comes back as an error", bool(job["error"]))
        check("and NOTHING is appended as a design", job["designs"] == [],
              str(len(job["designs"])))
        check("and the error says which refusal it was",
              "cannot see a ligand" in job["error"], job["error"][:90])


def test_weights_and_licence() -> None:
    section("the weights and the licence")

    for name, entry in worker.BIOEMU_WEIGHTS.items():
        check(f"{name} names its Hugging Face repository and checkpoint",
              entry["repo"].startswith("microsoft/") and entry["checkpoint"])
        check(f"{name} carries a sha256 and a size",
              len(entry["sha256"]) == 64 and entry["bytes"] > 10_000_000,
              f"{entry['bytes']:,} bytes")
        check(f"{name} pins the revision it was read at", len(entry["revision"]) == 40)

    check("the licence constant exists for tools/check_licences.py to find",
          isinstance(worker.BIOEMU_LICENCE, str) and len(worker.BIOEMU_LICENCE) > 100)
    check("and it says MIT for the code AND the weights",
          "MIT" in worker.BIOEMU_LICENCE and "weights" in worker.BIOEMU_LICENCE)
    check("and quotes the card's research-purposes sentence word for word",
          "BioEmu-2 is released for research purposes." in worker.BIOEMU_LICENCE)
    doc = (ROOT / "docs" / "noncommercial.md").read_text()
    check("docs/noncommercial.md names the constant", "BIOEMU_LICENCE" in doc)
    check("and carries the research-purposes wording where the owner will read it",
          "released for research purposes" in doc)

    status = (ROOT / "docs" / "status.md").read_text()
    check("docs/status.md says BioEmu has not run", "BioEmu" in status
          and re.search(r"BioEmu.*(NOT RUN|not run|never)", status) is not None)


# ------------------------------------------------------- the ensemble reader


def test_reader() -> None:
    section("the ensemble reader, against a planted answer")

    ready, why = headless.available()
    if not ready:
        check("node is needed to read an ensemble and is not here", False, why)
        return

    ensemble, reference, angles = planted()
    reply = headless.ensemble_summary(
        [{"name": "samples.pdb", "text": ensemble}],
        reference={"name": "designed.pdb", "text": reference, "what": "the deposit"})

    check("every model in the file is read", reply["samples"] == len(angles),
          f"{reply['samples']} of {len(angles)}")
    sizes = sorted((group["size"] for group in reply["clusters"]), reverse=True)
    check("the planted 4/3/2 split comes back as 4/3/2", sizes == [4, 3, 2], str(sizes))
    check("and the number of states is the number of angles planted",
          reply["states_found"] == 3, str(reply["states_found"]))
    check("the three copies that were not turned sit on the reference",
          reply["to_reference"]["within"]["samples"] == 3,
          str(reply["to_reference"]["within"]))
    check("the count at three cutoffs is reported, not one",
          sorted(reply["clusters_at"]) == ["1.0", "2.0", "3.0"], str(reply["clusters_at"]))
    check("the furthest pair is named, not just its distance",
          bool(reply["spread"]["furthest_pair"]["pair"]),
          str(reply["spread"]["furthest_pair"]))
    check("and it warns that nine samples is few",
          any("few" in warning for warning in reply["warnings"]))
    check("the reply says it is not a trajectory and not a free energy",
          "not a simulation" in reply["not_md"] and "Boltzmann" in reply["not_md"])

    # A rigid rotation of the whole molecule is not a second state: the
    # superposition removes it. This is the check an implementation that
    # forgets to superpose fails.
    rigid = multi_model([reference, turned(reference, 37, 1, 9999)])
    same = headless.ensemble_summary([{"name": "rigid.pdb", "text": rigid}])
    check("a whole-molecule rotation reads as no difference at all",
          same["spread"]["max_pairwise_ca_rmsd"] < 0.01,
          f"{same['spread']['max_pairwise_ca_rmsd']} A")
    check("and as one state", same["states_found"] == 1, str(same["states_found"]))

    # The same samples as separate files must give the same numbers as one
    # multi-model file: the splitter is not allowed to change the answer.
    pieces = [{"name": f"sample-{index + 1}.pdb", "text": turned(reference, angle)}
              for index, angle in enumerate(angles)]
    apart = headless.ensemble_summary(
        pieces, reference={"name": "designed.pdb", "text": reference})
    check("several files and one multi-model file agree",
          apart["states_found"] == reply["states_found"]
          and abs(apart["spread"]["mean_pairwise_ca_rmsd"]
                  - reply["spread"]["mean_pairwise_ca_rmsd"]) < 0.02,
          f"{apart['spread']['mean_pairwise_ca_rmsd']} against "
          f"{reply['spread']['mean_pairwise_ca_rmsd']}")

    section("the control, without which nothing follows")

    check("with no control the verdict says so, in a sentence",
          reply["control"]["has_control"] is False
          and "NO CONTROL" in reply["control"]["verdict"]
          and reply["control"]["shown_it_can_fail"] is False)

    fan = multi_model([turned(reference, index * 12) for index in range(9)])
    with_control = headless.ensemble_summary(
        [{"name": "samples.pdb", "text": ensemble}],
        reference={"name": "designed.pdb", "text": reference},
        control=[{"name": "control.pdb", "text": fan}],
        control_is="the same length, scrambled")
    check("a control is compared and the ratio of the two spreads is reported",
          with_control["control"]["has_control"]
          and with_control["control"]["spread_ratio"] is not None,
          str(with_control["control"]["spread_ratio"]))
    check("and the control's own summary comes back too, not just a verdict",
          with_control["control_summary"]["samples"] == 9)

    # A control that behaves exactly like the design must read as "nothing shown".
    twin = headless.ensemble_summary(
        [{"name": "samples.pdb", "text": ensemble}],
        reference={"name": "designed.pdb", "text": reference},
        control=[{"name": "control.pdb", "text": ensemble}])
    check("a control that behaves like the design says the two were NOT distinguished",
          "NOT distinguished" in twin["control"]["verdict"],
          twin["control"]["verdict"][:110])

    section("what the reader refuses")

    refusals = [
        ("one sample", {"samples": [{"name": "a.pdb", "text": reference}]},
         "two or more samples"),
        ("a multi-model mmCIF",
         {"samples": [{"name": "a.cif", "text": "data_x\n_atom_site.id\nMODEL \n"}]},
         "multi-model mmCIF is not split"),
        ("samples of two different proteins",
         {"samples": [{"name": "a.pdb", "text": reference},
                      {"name": "b.pdb", "text": "\n".join(
                          line for line in reference.split("\n")
                          if not line.startswith(("ATOM  ", "HETATM"))
                          or int(line[22:26] or 0) < 100)}]},
         "Samples of one system have the same residues"),
        ("a cutoff that cannot mean anything",
         {"samples": [{"name": "a.pdb", "text": ensemble}], "cluster_rmsd": 400},
         "RMSD cutoff"),
    ]
    for name, request, wanted in refusals:
        try:
            headless.ensemble_summary(**request)
        except headless.HeadlessError as error:
            check(f"refused: {name}", wanted in str(error), str(error)[:110])
        else:
            check(f"refused: {name}", False, "it answered instead")


# ------------------------------------------------------------- the two agents


class StubCampaign:
    """Just enough campaign for a tool that reads files: a folder of them."""

    def __init__(self, directory: Path):
        self.directory = directory

    def file_path(self, name: str) -> Path:
        return self.directory / name

    def read_file(self, name: str) -> str:
        return (self.directory / name).read_text()

    def write_file(self, name: str, text: str) -> None:
        (self.directory / name).write_text(text)

    def list_files(self) -> list:
        return [{"name": path.name} for path in sorted(self.directory.iterdir())]


def test_tool() -> None:
    section("the agent tool, and the same words in both agents")

    from proteincad import agent_tools

    check("the tool is registered", "ensemble_check" in agent_tools.TOOLS)
    entry = agent_tools.TOOLS["ensemble_check"]
    check("it is free: reading an ensemble spends nothing",
          entry["cost"] == "cpu", entry["cost"])
    description = entry["schema"]["description"] if "schema" in entry else \
        [t for t in agent_tools.schemas() if t["name"] == "ensemble_check"][0]["description"]
    for wanted in ("control", "NOT MD", "multi-model"):
        check(f"the description says {wanted!r}", wanted in description)
    check("the description stays short, because the prompt budget is nearly full",
          len(description) < 500, f"{len(description)} characters")

    ensemble, reference, _ = planted()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "samples.pdb").write_text(ensemble)
        (directory / "designed.pdb").write_text(reference)
        context = agent_tools.ToolContext(config=None, jobs=None, scans=None,
                                          campaign=StubCampaign(directory))
        reply = agent_tools.run_tool(context, "ensemble_check",
                                     {"samples": "samples.pdb", "reference": "designed.pdb"})
        check("the tool reads a workspace file and answers", reply["states_found"] == 3,
              str(reply["states_found"]))
        check("and carries the no-control sentence into the reply",
              "NO CONTROL" in reply["control"]["verdict"])
        try:
            agent_tools.run_tool(context, "ensemble_check", {"samples": []})
        except agent_tools.ToolError as error:
            check("an empty ensemble is refused in a sentence",
                  "One structure is not an ensemble" in str(error), str(error)[:90])
        else:
            check("an empty ensemble is refused in a sentence", False, "it answered")

    # The page's body must refuse in the same words. Compared as literals,
    # the way `tools/check_agent.mjs` compares the rest of them.
    python_source = (ROOT / "proteincad" / "agent_tools.py").read_text()
    page_source = (ROOT / "web" / "src" / "agent" / "tools.js").read_text()
    for sentence in ("One structure is not an ensemble.",
                     "is a workspace file or a list of them"):
        check(f"both agents say {sentence[:34]!r}",
              sentence in python_source and sentence in page_source)
    check("the page knows the tool at all", "body('ensemble_check'" in page_source)
    generated = json.loads((ROOT / "web" / "agent-tools.json").read_text())
    listed = [t for t in (generated.get("tools") or generated) if t["name"] == "ensemble_check"]
    check("and the exported schema is regenerated", len(listed) == 1)


if __name__ == "__main__":
    print(__doc__.strip().split("\n")[0])
    test_plan()
    test_hardware()
    test_submission()
    test_worker()
    test_weights_and_licence()
    test_reader()
    test_tool()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
