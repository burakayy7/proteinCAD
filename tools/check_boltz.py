"""Checks for Boltz-1: the spec, the files, the numbers and the failures.

    python3 tools/check_boltz.py

No model is run and nothing is downloaded. A stand-in program takes the place of
`python -m boltz.main predict`, writes the files boltz 2.2.1's own writer
writes, and fails the way that program fails -- which is by exiting 0.
"""

from __future__ import annotations

import json
import os
import random
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import colab_worker as cw                            # noqa: E402
from proteincad import design, mock_design                          # noqa: E402

passed = failed = 0


def check(label, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
    else:
        failed += 1
        print(f"  FAIL {label}  ({detail})")


def section(title):
    print(f"\n{title}")


def refusal(function, *args):
    try:
        function(*args)
    except ValueError as error:
        return str(error)
    return ""


def sequence(length, seed=1):
    rng = random.Random(seed)
    return "".join(rng.choice("AEKLRQVIDNSTF") for _ in range(length))


def threaded(pdb, chains):
    """Placeholder geometry wearing a sequence, so it is not polyglycine."""
    out = []
    for chain, letters in chains.items():
        out += cw.thread_sequence([l for l in cw.atom_lines(pdb) if l[21] == chain], letters)
    return cw.stack_pdb(out)


def lengths(pdb):
    return {chain: len(points) for chain, points in cw.traces(cw.atom_lines(pdb)).items()}


RING = mock_design.assembly_to_pdb(mock_design.symmetric_assembly(120, 4, seed=3))
SIZE = lengths(RING)
PAIR = mock_design.to_pdb(mock_design.helical_bundle(40, seed=2), chain_id="A")
_shifted = [cw.with_coordinates(l[:21] + "B" + l[22:],
                                [v + 25 for v in cw.coordinates(l)])
            for l in cw.atom_lines(mock_design.to_pdb(
                mock_design.helical_bundle(30, seed=5), chain_id="A"))]
TWO = cw.stack_pdb(list(cw.atom_lines(PAIR)), _shifted)
N = lengths(TWO)
TWO = threaded(TWO, {c: sequence(n, i) for i, (c, n) in enumerate(N.items())})
LIGAND = "".join(
    f"HETATM{9000 + i:5d}  C{i}  ATP C 501    {10 + i:8.3f}{5:8.3f}{5:8.3f}  1.00  0.00           C\n"
    for i in range(4))

section("reading a structure as chains")
read = cw.boltz_chains(TWO)
check("two chains come back as two", [c["id"] for c in read["chains"]] == ["A", "B"])
check("with the sequence that is on them",
      read["chains"][0]["sequence"] == sequence(N["A"], 0), read["chains"][0]["sequence"][:20])
check("and the numbers they came from",
      read["chains"][0]["from"]["numbers"] == list(range(1, N["A"] + 1)))
bare = cw.boltz_chains(PAIR)
check("a backbone with no sequence is refused as one",
      any("polyglycine" in p for p in bare["problems"]), str(bare["problems"])[:70])
gone = {15, 16, 17, 18}
cropped = cw.boltz_chains("\n".join(
    l for l in TWO.splitlines() if not (l.startswith("ATOM") and l[21] == "A"
                                        and int(l[22:26]) in gone)))
pieces = [c for c in cropped["chains"] if c["from"]["chain"] == "A"]
check("a gap in the backbone makes two chains, not one wrong one", len(pieces) == 2,
      str(cropped["notes"]))
check("which keep the file's own numbering",
      pieces[0]["from"]["numbers"][-1] == 14 and pieces[1]["from"]["numbers"][0] == 19)
check("and ids nothing else has", len({c["id"] for c in cropped["chains"]}) == 3)
held = cw.boltz_chains(TWO.replace("END\n", LIGAND + "END\n"))
check("a ligand comes along by its code",
      [(c["type"], c.get("ccd")) for c in held["chains"]][-1] == ("ligand", "ATP"))
check("or by a SMILES, for one the dictionary has not got",
      cw.boltz_chains(TWO.replace("END\n", LIGAND + "END\n"), smiles={"ATP": "CCO"})
      ["chains"][-1].get("smiles") == "CCO")
check("or not at all", len(cw.boltz_chains(TWO.replace("END\n", LIGAND + "END\n"),
                                           ligands=False)["chains"]) == 2)
odd = cw.boltz_chains("\n".join(
    l[:17] + "SEP" + l[20:] if l.startswith("ATOM") and l[21] == "A" and int(l[22:26]) == 5
    else l for l in TWO.splitlines()))
check("a modified residue is kept as one",
      odd["chains"][0]["sequence"][4] == "X"
      and odd["chains"][0]["modifications"] == [{"position": 5, "ccd": "SEP"}])

section("what is refused, and why")
P = {"id": "A", "type": "protein", "sequence": "ACDEFGHIKL"}


def wrong(*chains, **more):
    return " | ".join(cw.boltz_problems({"chains": list(chains), **more}))


check("a good job has nothing wrong with it", wrong(P) == "")
check("nothing to predict", "at least one chain" in wrong())
check("a letter that is not an amino acid", "B is not in the protein alphabet"
      in wrong({**P, "sequence": "ACDB"}))
check("RNA is not DNA", "dna alphabet" in wrong({"id": "A", "type": "dna", "sequence": "ACGU"}))
check("a ligand named twice", "one of the two" in wrong(
    P, {"id": "B", "type": "ligand", "ccd": "ATP", "smiles": "C"}))
check("two chains with one id", "same id" in wrong(P, P))
check("identical chains that differ elsewhere, which upstream would merge",
      "one molecule" in wrong(P, {**P, "id": "B", "cyclic": True}))
check("an alignment that is somebody else's", "chain's own" in wrong(
    {**P, "msa": ">a\nACDEFGHIKV\n"}))
check("but its own, with gaps and insertions, is fine",
      wrong({**P, "msa": ">a\nACDEFGHIKL\n>b\nAC-EFGHaIKL\n"}) == "")
check("a pocket on a residue that is not there", "not a residue" in wrong(
    P, {"id": "B", "type": "ligand", "ccd": "ATP"}, pocket={"binder": "B", "contacts": ["A99"]}))
check("a number out of range", "recycles must be" in wrong(P, run={"recycles": 99}))
check("nought recycles is allowed, because it is a number", wrong(P, run={"recycles": 0}) == "")
check("too big to be sensible", "more than this accepts"
      in wrong({**P, "sequence": "A" * 2001}))

section("the document upstream reads")
body, files = cw.boltz_document({"chains": [
    {**P, "cyclic": True}, {"id": "B", "type": "protein", "sequence": "ACD", "msa": ">x\nACD\n"},
    {"id": "C", "type": "ligand", "ccd": "atp"}],
    "pocket": {"binder": "C", "contacts": ["A3"]}}, "/m")
entries = [next(iter(e.items())) for e in body["sequences"]]
check("a protein with no alignment says so, or upstream drops it",
      entries[0][1]["msa"] == "empty")
check("one with an alignment names its file",
      entries[1][1]["msa"] == "/m/" + next(iter(files)) and list(files.values()) == [">x\nACD\n"])
check("a cyclic chain is marked", entries[0][1]["cyclic"] is True)
check("a ligand code is in capitals", entries[2] == ("ligand", {"id": "C", "ccd": "ATP"}))
check("the pocket has no distance, because this model has only one",
      body["constraints"] == [{"pocket": {"binder": "C", "contacts": [["A", 3]]}}])
check("a residue is found by the number in the file it came from",
      cw.boltz_residue("A120", [{"id": "Z", "type": "protein", "sequence": "AC",
                                 "from": {"chain": "A", "numbers": [119, 120]}}]) == ("Z", 2))

section("numbers read back")


def npy(shape, values):
    header = repr({"descr": "<f4", "fortran_order": False, "shape": shape})
    header += " " * (63 - (10 + len(header)) % 64) + "\n"
    return (b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header.encode()
            + struct.pack(f"<{len(values)}f", *values))


check("an array is read without numpy", cw.npy_floats(npy((2, 2), [1, 2, 3, 4]))[0] == (2, 2)
      and list(cw.npy_floats(npy((2, 2), [1, 2, 3, 4]))[1]) == [1, 2, 3, 4])
check("the error across an interface is both directions",
      cw.boltz_interface_error((2, 2), [0, 4, 8, 0], ["A", "B"], {"B"}) == 6.0)
check("and a matrix of the wrong size is no answer rather than a wrong one",
      cw.boltz_interface_error((3, 3), [0] * 9, ["A", "B"], {"B"}) is None)
check("a target that was not reproduced comes before any interface score",
      "no evidence" in cw.boltz_verdict({"chains": 2, "iptm": 0.95, "target_rmsd": 9.0})["reading"])
check("a confident interface", cw.boltz_verdict({"chains": 2, "iptm": 0.9, "ipae": 4})["good"])
check("a grey one is not called good", not cw.boltz_verdict({"chains": 2, "iptm": 0.7})["good"]
      and "grey" in cw.boltz_verdict({"chains": 2, "iptm": 0.7})["reading"])

section("the program, standing in for boltz.main")
TEMP = Path(tempfile.mkdtemp(prefix="check-boltz-"))
(TEMP / "weights").mkdir()
for name in cw.BOLTZ_WEIGHTS:
    (TEMP / "weights" / name).write_bytes(b"x" * 10)
    cw.BOLTZ_WEIGHTS[name] = {**cw.BOLTZ_WEIGHTS[name], "bytes": 10}
FAKE = TEMP / "fake.py"
FAKE.write_text(r'''
import json, os, sys, struct, zipfile
from pathlib import Path
if sys.argv[1] == "-c":
    print("PROBE " + json.dumps({"modules": {"boltz.main": "ok"}, "cuda": True, "torch": "2.11"}))
    raise SystemExit
args = sys.argv[1:]
assert args[:3] == ["-m", "boltz.main", "predict"], args
def opt(name): return args[args.index(name) + 1]
assert opt("--model") == "boltz1"
mode = os.environ.get("FAKE_BOLTZ", "")
Path(os.environ["FAKE_LOG"]).write_text(json.dumps(args))
inputs, out = Path(args[3]), Path(opt("--out_dir"))
results = out / ("boltz_results_" + inputs.stem) / "predictions"
if mode == "crash":
    print("Traceback (most recent call last):\nRuntimeError: the device is on fire"); sys.exit(1)
geometry = json.loads(Path(os.environ["FAKE_GEOMETRY"]).read_text())
for path in sorted(inputs.glob("*.yaml")):
    doc = json.loads(path.read_text())
    if mode == "skip":
        print("Failed to process %s. Skipping. Error: CCD component QQQ not found!." % path); continue
    if mode == "oom":
        print("| WARNING: ran out of memory, skipping batch"); continue
    folder = results / path.stem; folder.mkdir(parents=True)
    for k in range(int(opt("--diffusion_samples"))):
        lines, serial, tokens = [], 0, []
        for item in doc["sequences"]:
            kind, body = next(iter(item.items()))
            ids = body["id"]
            if kind == "ligand":
                for i in range(3):
                    serial += 1; tokens.append(ids)
                    lines.append("HETATM%5d  C%d  LIG %s%4d    %8.3f%8.3f%8.3f  1.00 80.00           C" % (serial, i, ids, 1, i, 0, 0))
            else:
                three = geometry["three"]
                points = geometry["chains"].get(ids) or [[3.8 * i, 0, 0] for i in range(len(body["sequence"]))]
                for i, letter in enumerate(body["sequence"]):
                    serial += 1; tokens.append(ids)
                    x, y, z = points[i]
                    lines.append("ATOM  %5d  CA  %s %s%4d    %8.3f%8.3f%8.3f  1.00 91.00           C" % (serial, three[letter], ids, i + 1, x, y, z))
            lines.append("TER")
        (folder / ("%s_model_%d.pdb" % (path.stem, k))).write_text("\n".join(lines + ["END", ""]))
        order = list(dict.fromkeys(tokens)); n = len(tokens)
        pairs = {str(a): {str(b): 0.9 if a == b else 0.85 for b in range(len(order))} for a in range(len(order))}
        (folder / ("confidence_%s_model_%d.json" % (path.stem, k))).write_text(json.dumps({
            "confidence_score": 0.9, "ptm": 0.88, "iptm": 0.85 if len(order) > 1 else 0.0, "ligand_iptm": 0.0,
            "protein_iptm": 0.85, "complex_plddt": 0.91, "complex_iplddt": 0.9, "complex_pde": 0.5,
            "complex_ipde": 0.6, "chains_ptm": {}, "pair_chains_iptm": pairs}))
        values = [2.0 if tokens[i] == tokens[j] else 6.0 for i in range(n) for j in range(n)]
        header = repr({"descr": "<f4", "fortran_order": False, "shape": (n, n)})
        header += " " * (63 - (10 + len(header)) % 64) + "\n"
        with zipfile.ZipFile(folder / ("pae_%s_model_%d.npz" % (path.stem, k)), "w") as z:
            z.writestr("pae.npy", b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header.encode() + struct.pack("<%df" % (n * n), *values))
print("Number of failed examples: 0")
''')
PYTHON = TEMP / "python"
PYTHON.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
PYTHON.chmod(0o755)
os.environ.update(FAKE_LOG=str(TEMP / "args.json"), FAKE_GEOMETRY=str(TEMP / "geometry.json"),
                  PROTEINCAD_BOLTZ_DEVICE="gpu")
MODEL = cw.BoltzModel(python=str(PYTHON), weights=str(TEMP / "weights"))


def geometry(chains):
    (TEMP / "geometry.json").write_text(json.dumps(
        {"three": {**cw.THREE_LETTER, "X": "UNK"}, "chains": chains}))


def job():
    return {"designs": [], "error": "", "cancel": False, "progress": 0, "stage": ""}


def run(spec, mode=""):
    os.environ["FAKE_BOLTZ"] = mode
    out = job()
    cw.PredictGenerator(MODEL).generate(spec, out)
    return out


section("a prediction, end to end")
spec = design.validate_spec(design.build_predict_spec_for_text(
    TWO, "two.pdb", {"binder": "B", "samples": 2, "potentials": True}))
geometry({c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(TWO)).items()})
done = run(spec)
check("two samples come back", len(done["designs"]) == 2, done["error"])
first = done["designs"][0]["metrics"]
check("with the model's own confidence", first["iptm"] == 0.85 and first["plddt"] == 91.0)
check("and the error across the interface the binder makes", first["ipae"] == 6.0
      and first["binder_iptm"] == 0.85, str(first.get("ipae")))
check("and how far it is from the structure it was read from",
      first["rmsd_to_reference"] < 0.05 and first["pose_rmsd"] < 0.05
      and first["target_rmsd"] < 0.05)
check("and one reading of all of it", first["good"] and "ipTM 0.85" in first["reading"],
      first["reading"])
check("saying it had no alignment", first["single_sequence"] == ["A", "B"])
check("the coordinates are on the structure, in its own chains",
      set(lengths(done["designs"][0]["pdb"])) == {"A", "B"})
said = json.loads((TEMP / "args.json").read_text())
check("it asked for Boltz-1 by name, since the package's default is another",
      said[said.index("--model") + 1] == "boltz1")
check("and no network, no workers, no kernels",
      "--use_msa_server" not in said and "--no_kernels" in said
      and said[said.index("--num_workers") + 1] == "0")
check("and passed the physical steering on", "--use_potentials" in said)

moved = {c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(TWO)).items()}
moved["B"] = [[x + 12, y, z] for x, y, z in moved["B"]]
geometry(moved)
first = run(spec)["designs"][0]["metrics"]
check("a binder predicted somewhere else is the right shape in the wrong place",
      first["binder_rmsd"] < 0.05 and 11.9 < first["pose_rmsd"] < 12.1,
      f"{first['binder_rmsd']} / {first['pose_rmsd']}")
geometry({"A": [[3.8 * i, 0, 0] for i in range(N["A"])]})
first = run(spec)["designs"][0]["metrics"]
check("a target that did not come back makes the rest no evidence",
      first["target_rmsd"] > 4 and not first["good"] and "no evidence" in first["reading"])

geometry({})
typed = design.validate_spec(design.build_predict_spec_for_entities(
    [{"type": "protein", "sequence": "ACDEFGHIKL", "copies": 2},
     {"type": "ligand", "ccd": "ATP"}], "typed"))
done = run(typed)
check("chains somebody typed need no structure", done["designs"] and not done["error"],
      done["error"])
check("and a ligand comes back under its own name, not LIG",
      "ATP C" in done["designs"][0]["pdb"] and "LIG" not in done["designs"][0]["pdb"])
alone = run(design.validate_spec(design.build_predict_spec_for_entities(
    [{"type": "protein", "sequence": "ACDEFGHIKL"}], "one")))["designs"][0]["metrics"]
check("a chain on its own has no interface score, where upstream reports nought",
      "iptm" not in alone)

section("the ways it fails, which upstream calls success")
check("an input it would not take is an error with its reason",
      "QQQ not found" in run(typed, "skip")["error"], run(typed, "skip")["error"][:70])
check("out of memory is one too", "ran out of memory" in run(typed, "oom")["error"])
check("a crash names the exception", "device is on fire" in run(typed, "crash")["error"])
check("and none of them returns a design", not run(typed, "skip")["designs"])
stopped = job()
stopped["cancel"] = True
os.environ["FAKE_BOLTZ"] = ""
cw.PredictGenerator(MODEL).generate(typed, stopped)
check("a cancelled job is cancelled, not failed", not stopped["error"] and not stopped["designs"])
short = cw.BoltzModel(python=str(PYTHON), weights=str(TEMP / "nowhere"))
refused = job()
cw.PredictGenerator(short).generate(typed, refused)
check("missing weights name the command that publishes them",
      "build.sh weights boltz1" in refused["error"])

section("stage two, checked by Boltz-1")


class Mpnn:
    repo = "mpnn"

    def __init__(self, sequences):
        self.sequences = sequences

    def problems(self):
        return []

    def design(self, *_, **__):
        return self.sequences


def fold(pdb, chains, sequences, folder="boltz1", **run_settings):
    out = job()
    cw.FoldGenerator(Mpnn(sequences), cw.NoFolder(), boltz=cw.BoltzFolder(MODEL)).generate(
        {"kind": "fold", "complex": {"pdb": pdb, "binderChains": chains},
         "run": {"numDesigns": len(sequences), "foldTop": 1, "folder": folder,
                 **run_settings}}, out)
    return out


ring = {c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(RING)).items()}
chains = sorted(ring)
# The prediction names its subunits the other way round the ring: the same ring.
geometry({chain: ring[chains[-i]] for i, chain in enumerate(chains)})
one = sequence(SIZE["A"], 9)
done = fold(RING, chains, [([one] * 4, 0.9), ([one] * 4, 1.0)])
first = done["designs"][0]["metrics"] if done["designs"] else {}
check("a ring is predicted whole, which one chain at a time cannot be",
      first.get("fold") == "assembly", done["error"] or str(first)[:90])
check("and compared as a ring: its subunits may come back in any order",
      first.get("rmsd_to_backbone", 9) < 0.05, str(first.get("rmsd_to_backbone")))
check("with a confidence on the interfaces between them", first.get("iptm") == 0.85)
check("named for the model that did it", first.get("source") == "proteinmpnn+boltz1")
check("in the chains it was designed in", sorted(lengths(done["designs"][0]["pdb"])) == chains)
check("one that was not folded says nothing about folding",
      done["designs"][1]["metrics"].get("folded") is False)

geometry({c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(TWO)).items()})
binder = sequence(N["B"], 4)
first = fold(TWO, ["B"], [([binder], 0.9)], foldWith="complex")["designs"][0]["metrics"]
check("against its target, it says where the binder went",
      first["fold"] == "complex" and first["pose_rmsd"] < 0.05 and first["ipae"] == 6.0,
      str(first)[:110])
first = fold(TWO, ["B"], [([binder], 0.9)])["designs"][0]["metrics"]
check("on its own by default, which is the question ESMFold answered",
      first["fold"] == "whole" and "pose_rmsd" not in first)
os.environ["FAKE_BOLTZ"] = "oom"
done = fold(TWO, ["B"], [([binder], 0.9)])
check("a fold that failed still returns the sequence, and says why",
      done["designs"] and "memory" in done["designs"][0]["metrics"].get("why", ""),
      done["error"])
os.environ["FAKE_BOLTZ"] = ""
picked = cw.FoldGenerator(Mpnn([]), cw.NoFolder(), boltz=cw.BoltzFolder(MODEL))
check("unspecified means Boltz-1 where it works",
      picked.folder_for({"run": {}}).name == "boltz1")
picked = cw.FoldGenerator(Mpnn([]), cw.EsmFolder(), boltz=cw.BoltzFolder(short))
check("and ESMFold where it does not", picked.folder_for({"run": {}}).name == "esmfold")
check("but asked for by name it is never quietly swapped",
      picked.folder_for({"run": {"folder": "boltz1"}}).name == "boltz1")

section("building the job")
check("a spec from before there was a choice still says nothing about it",
      "folder" not in design.validate_spec({
          "kind": "fold", "complex": {"pdb": TWO, "binderChains": ["B"]}, "run": {}})["run"])
check("folding against the target is asking for the model that can",
      design.build_fold_spec_for_text(TWO, "t", ["B"], {"foldWith": "complex"})["run"]["folder"]
      == "boltz1")
check("and ESMFold cannot", "one chain" in refusal(
    design.build_fold_spec_for_text, TWO, "t", ["B"],
    {"foldWith": "complex", "folder": "esmfold"}))
check("several conformations are one protein, so they are not folded together",
      "not an assembly" in refusal(design.build_multistate_fold_spec, [
          {"pdb": TWO, "name": "a", "chains": ["B"]},
          {"pdb": TWO, "name": "b", "chains": ["B"]}], {"folder": "boltz1"}))
check("a chain that is not there is named", "no chain Q" in refusal(
    design.build_predict_spec_for_text, TWO, "two.pdb", {"chains": "Q"}))
added = design.build_predict_spec_for_text(
    TWO, "two.pdb", {"add": [{"type": "ligand", "smiles": "CCO"}],
                     "pocket": {"contacts": "A3,A4"}})
check("a ligand can be added to a structure, and is what goes in the pocket",
      added["chains"][-1]["type"] == "ligand" and added["pocket"]["binder"]
      == added["chains"][-1]["id"])
check("the weights it needs are these", cw.models_for(spec) == ["boltz1"])
check("it needs a card", cw.needs_gpu(spec))
check("and the core image", cw.pack_for(spec) == "core")

section("the mock, the runners and the agent's tool")
mock = design.MockRunner(delay=0)


class Job:
    cancelled = False

    def __init__(self):
        self.designs = []

    def add_design(self, name, pdb, metrics):
        self.designs.append((name, pdb, metrics))


held = Job()
mock.run(spec, held)
check("the mock predicts nothing and scores nothing",
      held.designs and held.designs[0][2]["placeholder"]
      and not {"iptm", "plddt", "ipae"} & set(held.designs[0][2]))
check("the runners that are one model say they cannot",
      not design.PlacerRunner.does_predict and not design.Rfd3Runner.does_predict
      and design.HttpRunner.does_predict)

from proteincad import agent_tools                                   # noqa: E402


class Queue:
    """As much of the job queue as the tool asks for."""

    def __init__(self, *names):
        self.names, self.sent = names, []

    def runner_names(self):
        return list(self.names)

    def runner(self, name):
        return {"mock": design.MockRunner, "rfd3": design.Rfd3Runner,
                "remote": design.HttpRunner}.get(name)

    def get(self, _):
        return None

    def submit(self, body):
        self.sent.append(body)
        return type("Queued", (), {"id": 7, "status": "queued"})()


def context(queue, runner):
    campaign = type("Campaign", (), {"goal": "a real binder", "state": {}})()
    return agent_tools.ToolContext(config=type("Config", (), {"runner": runner})(),
                                   jobs=queue, scans=None, campaign=campaign)


_goal, agent_tools._goal_of = agent_tools._goal_of, lambda _: "design a real binder"


def ask(queue, default, **arguments):
    try:
        return agent_tools.predict_structure(context(queue, default), arguments)
    except agent_tools.ToolError as error:
        return str(error)


TYPED = [{"type": "protein", "sequence": "ACDEFGHIKL"}]
refused = ask(Queue("mock"), "mock", entities=TYPED)
check("a campaign that wants a real answer is refused the mock's", "refused" in str(refused))
queue = Queue("mock", "remote", "rfd3")
said = ask(queue, "rfd3", entities=TYPED, recycles=0, samples=2)
check("a runner without the model hands over to one with it",
      isinstance(said, dict) and said["runner"] == "remote", str(said)[:80])
check("nought recycles is nought and not the default",
      queue.sent and queue.sent[0]["run"]["recycles"] == 0)
check("the reply carries the rule for reading it, and that there was no alignment",
      "no evidence" in said["how_to_read"] and "no_alignment" in said
      and said["thresholds"]["good_iptm"] == cw.BOLTZ_GOOD_IPTM)
check("named, a runner without it is refused by name",
      "not Boltz-1" in str(ask(Queue("rfd3"), "rfd3", entities=TYPED, runner="rfd3")))
check("and nothing to predict is a sentence",
      "say what to predict" in str(ask(queue, "remote")))
agent_tools._goal_of = _goal

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
