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
      entries[1][1]["msa"] == str(next(iter(files)))
      and str(next(iter(files))).startswith("/m/")
      and list(files.values()) == [">x\nACD\n"])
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
assert opt("--model") in ("boltz1", "boltz2"), opt("--model")
mode = os.environ.get("FAKE_BOLTZ", "")
Path(os.environ["FAKE_LOG"]).write_text(json.dumps(args))
inputs, out = Path(args[3]), Path(opt("--out_dir"))
results = out / ("boltz_results_" + inputs.stem) / "predictions"
if mode == "crash":
    print("Traceback (most recent call last):\nRuntimeError: the device is on fire"); sys.exit(1)
geometry = json.loads(Path(os.environ["FAKE_GEOMETRY"]).read_text())
for path in sorted(inputs.glob("*.yaml")):
    doc = json.loads(path.read_text())
    # The document as upstream actually received it, kept where the test can
    # read it: the work directory is deleted as soon as the job finishes.
    if os.environ.get("FAKE_DOC"):
        Path(os.environ["FAKE_DOC"]).write_text(json.dumps(doc))
    if mode == "skip":
        print("Failed to process %s. Skipping. Error: CCD component QQQ not found!." % path); continue
    if mode == "oom":
        print("| WARNING: ran out of memory, skipping batch"); continue
    folder = results / path.stem; folder.mkdir(parents=True)
    # Boltz-2's affinity: one file per input, not one per sample, written from
    # the top-ranked structure alone -- which is what upstream does.
    if doc.get("properties") and opt("--model") == "boltz2":
        (folder / ("affinity_%s.json" % path.stem)).write_text(json.dumps({
            "affinity_pred_value": -1.5, "affinity_probability_binary": 0.77,
            "affinity_pred_value1": -1.4, "affinity_probability_binary1": 0.75,
            "affinity_pred_value2": -1.6, "affinity_probability_binary2": 0.79}))
    # Every template the document names has to be on disk by now, because
    # upstream parses each one before it predicts anything.
    for template in doc.get("templates") or []:
        assert Path(template["pdb"]).is_file(), template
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
                  FAKE_DOC=str(TEMP / "document.json"), PROTEINCAD_BOLTZ_DEVICE="gpu")
MODEL = cw.BoltzModel(python=str(PYTHON), weights=str(TEMP / "weights"))

# The second checkpoint, with its own cache: two ckpts, the archive, and the
# directory the archive is unpacked to on the machine (`sqs_worker._unpack_mols`),
# which `installed` looks for separately because a read-only mount cannot be
# unpacked into.
(TEMP / "weights2" / cw.BOLTZ2_MOLS_DIR).mkdir(parents=True)
for name in cw.BOLTZ2_WEIGHTS:
    (TEMP / "weights2" / name).write_bytes(b"x" * 10)
    cw.BOLTZ2_WEIGHTS[name] = {**cw.BOLTZ2_WEIGHTS[name], "bytes": 10}
MODEL2 = cw.BoltzModel(python=str(PYTHON), weights=str(TEMP / "weights2"), model="boltz2")


def geometry(chains):
    (TEMP / "geometry.json").write_text(json.dumps(
        {"three": {**cw.THREE_LETTER, "X": "UNK"}, "chains": chains}))


def job():
    return {"designs": [], "error": "", "cancel": False, "progress": 0, "stage": ""}


def run(spec, mode=""):
    os.environ["FAKE_BOLTZ"] = mode
    out = job()
    cw.PredictGenerator(MODEL, {"boltz2": MODEL2}).generate(spec, out)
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

# The tool's Boltz-2 arguments, with a workspace file standing in for every
# structure (`_text` is stubbed below for the mutation section; here it is not
# yet, so the template goes in as typed chains plus a file the stub answers for).
_text_was = agent_tools._text
agent_tools._text = lambda context, name: TWO
try:
    queue2 = Queue("mock", "remote", "rfd3")
    said = ask(queue2, "remote", file="two.pdb", predictor="boltz2",
               templates=[{"file": "shut.pdb", "chains": "A"}])
    sent = queue2.sent[0] if queue2.sent else {}
    check("the tool asks for the second checkpoint, and the job carries it",
          isinstance(said, dict) and sent.get("predictor") == "boltz2", str(said)[:90])
    check("a template reaches the job as coordinates, not as a file name",
          sent.get("templates") and sent["templates"][0]["pdb"].startswith("ATOM"),
          str(sent.get("templates"))[:90])
    check("and the reply says what a template does and does not prove",
          isinstance(said, dict) and "templated on the other state" in
          said.get("how_to_read_templates", "") and said.get("model") == "Boltz-2")
    check("it also says Boltz-2 has not run here, since no reply may imply it has",
          isinstance(said, dict) and "not run on hardware" in said.get("unverified", ""))
    check("a template without Boltz-2 is the tool's refusal, with the way out",
          "`predictor` `boltz2`" in str(ask(queue2, "remote", file="two.pdb",
                                            templates=[{"file": "shut.pdb"}])))
    check("and a template with no file is refused before anything is read",
          "needs a workspace `file`" in str(ask(queue2, "remote", file="two.pdb",
                                                predictor="boltz2", templates=[{}])))
    check("the approval names the checkpoint being paid for",
          "Boltz-2" in agent_tools._why_approval(
              "predict_structure", {"predictor": "boltz2", "samples": 1},
              context(queue2, "remote")))
finally:
    agent_tools._text = _text_was
agent_tools._goal_of = _goal

# ----------------------------------------------------------- point mutations

from proteincad import mutations                                     # noqa: E402

CAL = (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text()
CAL_CHAINS = cw.boltz_chains(CAL)["chains"]
CAL_SEQ = CAL_CHAINS[0]["sequence"]
CAL_AT = CAL_CHAINS[0]["from"]["numbers"].index(18)            # residue A-18, a LEU


def asked(raw, letters=("A",)):
    return [{k: r[k] for k in ("chain", "number", "insertion", "to")}
            for r in mutations.parse_mutations(raw, letters)]


def says(function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except ValueError as error:
        return str(error)
    return ""


section("a mutation: what can be written")
ONE = [{"chain": "A", "number": 45, "insertion": "", "to": "TRP"}]
for form in ({"A-45": "TRP"}, {"A-45": "w"}, {"A-45": "Trp"}, "A-45-TRP", "A-45-w", "A-45-trp",
             "A:L45W", "A:Leu45Trp", "A:leu45trp", "L45W", "Leu45Trp", ["A-45-TRP"], [{"A-45": "W"}]):
    check(f"{form!r} is Trp at A-45", asked(form) == ONE, str(asked(form)))
check("an insertion code goes after the number, in all four forms",
      all(asked(form) == [{"chain": "A", "number": 45, "insertion": "B", "to": "TRP"}]
          for form in ({"A-45B": "W"}, "A-45B-TRP", "A:L45BW", "A:Leu45BTrp")))
check("a negative number is a number", asked("A--5-W")[0]["number"] == -5
      and asked("L-5W")[0]["number"] == -5)
check("several, in a string, a list or an object",
      [r["number"] for r in asked("A-45-W, A-50-ALA;A-51-G")] == [45, 50, 51]
      and [r["number"] for r in asked(["A-45-W", {"A-50": "A", "A-51": "G"}])] == [45, 50, 51])
check("what the writer says it is now is kept, for the structure to check",
      [r["was"] for r in mutations.parse_mutations("A:L45W", "A")] == ["LEU"]
      and [r["was"] for r in mutations.parse_mutations("A-45-W", "A")] == [""])
check("nothing asked is nothing", mutations.parse_mutations(None) == []
      and mutations.parse_mutations({}) == [] and mutations.parse_mutations("") == [])
check("with no chain, one protein chain is the chain",
      mutations.parse_mutations("L45W", ["B"])[0]["chain"] == "B")
said = says(mutations.parse_mutations, "L45W", ["A", "B"])
check("but two are not guessed between, and the refusal says which to write",
      "more than one protein chain (A, B)" in said and "A:L45W" in said, said)
check("and none is refused", "no protein chain" in says(mutations.parse_mutations, "L45W", []))
check("an explicit chain is fine whatever else is there", mutations.parse_mutations(
    "B:L45W", ["A", "B"])[0]["chain"] == "B")

section("a mutation: what is refused, by name")
for text, needle in (
        ("A-45-HID", "HID"), ("A-45-HIE", "HIE"), ("A-45-HIP", "HIP"), ("A-45-MSE", "MSE"),
        ("A-45-SEP", "SEP"), ("A:L45Hid", "protonation"), ("A-45-SEC", "SEC"),
        ("A-45-X", "unknown residue"), ("L45X", "unknown residue"), ("A-45-Xaa", "unknown"),
        ("A-45-*", "stop"), ("L45*", "stop"), ("L45stop", "stop"), ("A-45-Ter", "stop"),
        ("A-45-del", "deletion"), ("L45Del", "deletion"), ("A-45-B", "not one of the 20"),
        ("A-45-J", "not one of the 20"), ("A-45-Pyl", "not one of the 20")):
    said = says(mutations.parse_mutations, text, ["A"])
    check(f"{text} is refused, and the refusal names it", needle.lower() in said.lower()
          and "20" in said, said[:110])
check("a deletion given as an object is one too", "deletion" in says(
    mutations.parse_mutations, {"A-45": "-"}, ["A"]))
check("a value that is not a residue name is refused", "residue name" in says(
    mutations.parse_mutations, {"A-45": 5}, ["A"]))
check("a key that is not a residue is refused", "chain-number" in says(
    mutations.parse_mutations, {"45": "W"}, ["A"]))
said = says(mutations.parse_mutations, "bogus", ["A"])
check("and what is not a mutation says what is", "A-45-TRP" in said and "L45W" in said, said)
said = says(mutations.parse_mutations, ["A-45-W", {"A-45": "ALA"}], ["A"])
check("one position twice, even by different forms", "A-45 is given twice" in said, said)
check("and with a chain that had to be worked out first",
      "given twice" in says(mutations.parse_mutations, "L45W A-45-ALA", ["A"]))
check("a request is bounded", "more than a point-mutation job takes" in says(
    mutations.parse_mutations, {f"A-{n}": "W" for n in range(1, 52)}, ["A"]))
check("a three-letter code in the wrong place is not guessed at",
      "not a mutation" in says(mutations.parse_mutations, "Le45W", ["A"]))

section("a mutation: onto the sequences of a real structure")


def mutate(raw, pdb=CAL):
    read = cw.boltz_chains(pdb)["chains"]
    letters = sorted({c["from"]["chain"] for c in read if c["type"] == "protein"})
    return read, *mutations.apply_mutations(mutations.parse_mutations(raw, letters), pdb, read)


def differ(a, b):
    return [i for i, (x, y) in enumerate(zip(a, b)) if x != y]


read, changed, why = mutate("A-18-TRP")
check("calmodulin A-18 is a leucine, at an index that is not its number",
      CAL_SEQ[CAL_AT] == "L" and CAL_AT == 14, str(CAL_AT))
check("Leu to Trp changes the sequence at that index", changed[0]["sequence"][CAL_AT] == "W")
check("and nowhere else", differ(CAL_SEQ, changed[0]["sequence"]) == [CAL_AT]
      and len(changed[0]["sequence"]) == len(CAL_SEQ))
check("the provenance says what, where and from what", why == [
    {"chain": "A", "number": 18, "insertion": "", "id": "A", "index": CAL_AT,
     "from": "LEU", "to": "TRP"}], str(why))
check("the chains it was given are not touched", read[0]["sequence"] == CAL_SEQ)
check("and the ligand is the same ligand", changed[1] == read[1])
check("the chain keeps the numbers it came from, so the answer is in the file's own",
      changed[0]["from"] == read[0]["from"])
for number in (CAL_CHAINS[0]["from"]["numbers"][0], CAL_CHAINS[0]["from"]["numbers"][-1]):
    index = CAL_CHAINS[0]["from"]["numbers"].index(number)
    got = mutate(f"A-{number}-D")[1][0]["sequence"] if CAL_SEQ[index] != "D" else CAL_SEQ
    check(f"the first and last residues (A-{number}) are reachable",
          differ(CAL_SEQ, got) == [index] and got[index] == "D")
several = mutate("A:L18W, A-48-ALA")
check("two at once change two places", differ(CAL_SEQ, several[1][0]["sequence"])
      == sorted([CAL_AT, CAL_CHAINS[0]["from"]["numbers"].index(48)])
      and [w["number"] for w in several[2]] == [18, 48])
check("with the name and the number the file gives",
      mutate("A:Leu18Trp")[2] == why and mutate("A:L18W")[2] == why)

for text, needle in (
        ("A-18-LEU", "that is already the wild-type residue"),
        ("A:L18L", "that is already the wild-type residue"),
        ("L18l", "that is already the wild-type residue"),
        ("A:V18W", "A-18 is LEU in this structure, not VAL: numbering?"),
        ("A:Val18Trp", "A-18 is LEU in this structure, not VAL: numbering?"),
        ("A-1-ALA", "A-1 is not in this structure"),
        ("A-9999-ALA", "A-9999 is not in this structure"),
        ("A-18B-ALA", "A-18B is not in this structure"),
        ("Z-18-ALA", "no chain Z"),
        ("A-149-ALA", "A-149 is CA, an ion"),
        ("A-153-ALA", "A-153 is EOH, a ligand"),
        ("A-181-ALA", "A-181 is HOH, a water")):
    said = says(mutate, text)
    check(f"{text}: {needle[:60]}", needle in said and "not a protein residue" in said
          if "ion" in needle or "ligand" in needle or "water" in needle else needle in said, said[:120])
said = says(mutate, "A-1-ALA")
check("a residue that is not there says what the chain does cover",
      "runs 4 to 147" in said, said)

section("a mutation: a structure with a gap, insertion codes and odd residues")


def relabel(pdb, chain, table):
    """Residue numbers and insertion codes rewritten: {old number: (new number, code)}."""
    out = []
    for line in pdb.splitlines():
        if line.startswith(("ATOM", "HETATM")) and line[21] == chain \
                and int(line[22:26]) in table:
            number, code = table[int(line[22:26])]
            line = f"{line[:22]}{number:4d}{code or ' '}{line[27:]}"
        out.append(line)
    return "\n".join(out) + "\n"


def without(pdb, chain, numbers):
    return "\n".join(l for l in pdb.splitlines() if not (
        l.startswith("ATOM") and l[21] == chain and int(l[22:26]) in numbers)) + "\n"


# Chain A: residues 1-14 | gap | 19-40, and 26 and 27 are 25A and 25B.
ORIGINAL = sequence(N["A"], 0)
GAPS = relabel(without(TWO, "A", {15, 16, 17, 18}), "A", {26: (25, "A"), 27: (25, "B")})
pieces = [c for c in cw.boltz_chains(GAPS)["chains"] if c["from"]["chain"] == "A"]
check("the fixture is two pieces, 14 and 22 residues, with 25 three times",
      [len(c["sequence"]) for c in pieces] == [14, 22]
      and pieces[1]["from"]["numbers"].count(25) == 3, str([len(c["sequence"]) for c in pieces]))


def where(raw):
    read, new, why = mutate(raw, GAPS)
    at = [i for i, (a, b) in enumerate(zip(read, new)) if a is not b]
    return read, new, why, at


for text, original, piece, index in (
        ("A-14-W", 14, 0, 13), ("A-19-W", 19, 1, 0), ("A-24-W", 24, 1, 5),
        ("A-25-W", 25, 1, 6), ("A-25A-W", 26, 1, 7), ("A-25B-W", 27, 1, 8),
        ("A-28-W", 28, 1, 9), ("A-40-W", 40, 1, 21)):
    read, new, why, at = where(text)
    check(f"{text} is residue {original} of the original: piece {piece}, index {index}",
          at == [piece] and why[0]["id"] == read[piece]["id"] and why[0]["index"] == index
          and differ(read[piece]["sequence"], new[piece]["sequence"]) == [index]
          and new[piece]["sequence"][index] == "W"
          and read[piece]["sequence"][index] == ORIGINAL[original - 1],
          f"{why}")
check("the number it has is the one it is given, insertion code and all",
      where("A-25A-W")[2][0]["number"] == 25 and where("A-25A-W")[2][0]["insertion"] == "A")
check("a number that is not in the structure because it was cropped away is refused",
      "A-16 is not in this structure" in says(mutate, "A-16-W", GAPS))
said = says(mutate, "A-26-W", GAPS)
check("and so is one that is now an insertion code", "A-26 is not in this structure" in said, said)
said = says(mutate, "A-25C-W", GAPS)
check("one that has no such code says so", "has no insertion code C: write A-25" in said, said)
said = says(mutate, "A-25-W", relabel(without(TWO, "A", {25}), "A", {26: (25, "A"), 27: (25, "B")}))
check("a number with codes only says which to write", "A-25 is not in this structure" in said
      and "insertion code: write A-25A or A-25B" in said, said)

odd_pdb = "\n".join(
    l[:17] + "SEP" + l[20:] if l.startswith("ATOM") and l[21] == "A" and int(l[22:26]) == 5
    else l[:17] + "HID" + l[20:] if l.startswith("ATOM") and l[21] == "A" and int(l[22:26]) == 6
    else l[:17] + "MSE" + l[20:] if l.startswith("ATOM") and l[21] == "A" and int(l[22:26]) == 7
    else l for l in TWO.splitlines()) + "\n"
check("a modified residue has no wild type to mutate from",
      "SEP in this structure, which is not one of the 20" in says(mutate, "A-5-W", odd_pdb))
read, new, why = mutate("A-6-ALA", odd_pdb)
check("a histidine under another name is a histidine", why[0]["from"] == "HIS"
      and new[0]["sequence"][5] == "A" and read[0]["sequence"][5] == "H")
check("and is already one", "already the wild-type" in says(mutate, "A-6-HIS", odd_pdb))
check("a methionine that is selenomethionine is a methionine",
      mutate("A-7-LEU", odd_pdb)[2][0]["from"] == "MET"
      and "already the wild-type" in says(mutate, "A-7-M", odd_pdb))
check("a stated wild type of the same residue under another name is right",
      mutate("A:His6Ala", odd_pdb)[2][0]["from"] == "HIS")

DNA = TWO.replace("END\n", "\n".join(
    cw.pdb_atom(9100 + i, "HETATM", atom, "DT", "B", 900, (20.0 + i, 5.0, 5.0), element=atom[0])
    for i, atom in enumerate(("P", "O5'", "C5'", "C4'"))) + "\nEND\n")
said = says(mutate, "B-900-ALA", DNA)
check("a nucleotide is not a protein residue", "B-900 is DT, a nucleotide" in said, said)

SAME = []
for line in TWO.splitlines():
    SAME.append(line)
    if line.startswith("ATOM") and line[21] == "A" and int(line[22:26]) == 3:
        SAME.append(line[:17] + "SER" + line[20:])
said = says(mutate, "A-3-W", "\n".join(SAME) + "\n")
check("two residue types at one position are not guessed between",
      "A-3 is more than one residue" in said, said)

section("a mutation: the job it makes")
base = design.build_predict_spec_for_text(CAL, "cal.pdb", {})
spec = design.build_predict_spec_for_text(CAL, "cal.pdb", {"mutate": "L18W", "group": "cam-1"})
check("it is a job for the mutant sequence, and for nothing else",
      differ(base["chains"][0]["sequence"], spec["chains"][0]["sequence"]) == [CAL_AT]
      and spec["chains"][0]["sequence"][CAL_AT] == "W"
      and [c for c in spec["chains"][1:]] == base["chains"][1:])
check("compared with the structure as it is, not as it was changed",
      spec["reference"] == base["reference"]
      and "LEU" in spec["reference"]["pdb"] and cw.boltz_chains(
          spec["reference"]["pdb"])["chains"][0]["sequence"] == CAL_SEQ)
check("and it says where, in the spec the queue carries",
      spec["source"] == {"file": "cal.pdb", "group": "cam-1", "mutations": [
          {"chain": "A", "number": 18, "insertion": "", "id": "A", "index": CAL_AT,
           "from": "LEU", "to": "TRP"}]}, str(spec["source"]))
check("named for the change", spec["name"] == "cal.pdb-L18W", spec["name"])
check("with a note a reader cannot miss that the reference is the original",
      any("A-18 LEU->TRP: the model was asked for this sequence" in n
          and "the reference is the unmutated structure" in n and "distance from the original" in n
          for n in spec["notes"]), str(spec["notes"])[:90])
check("and that a predicted mutant is not an energy or an affinity",
      any("not a stability change, an affinity or an effect on function" in n
          for n in spec["notes"]))
check("and, with no seed, that a wild type run with another is not a comparison",
      any("No seed was given" in n and "same `seed`" in n for n in spec["notes"]))
_seeded = design.build_predict_spec_for_text(CAL, "cal.pdb", {"mutate": "L18W", "seed": 7})
check("a seed given is a seed shared, so there is nothing to say",
      not any("No seed" in n for n in _seeded["notes"]) and _seeded["run"]["seed"] == 7
      and design.build_predict_spec_for_text(CAL, "cal.pdb", {"seed": 7})["run"]["seed"] == 7)
check("every form asks for the same job",
      all(design.build_predict_spec_for_text(CAL, "cal.pdb", {"mutate": form})["source"][
          "mutations"] == spec["source"]["mutations"]
          for form in ({"A-18": "TRP"}, "A-18-TRP", "A:L18W", "A:Leu18Trp", "L18W")))
check("it is a job the validator and the queue's far side take",
      design.validate_spec(json.loads(json.dumps(spec)))["source"] == spec["source"])
check("named, in a structure of two chains, with the chain",
      design.build_predict_spec_for_text(TWO, "two.pdb", {"mutate": "B-3-W"})["name"]
      == "two.pdb-B.W3W".replace("W3W", f"{sequence(N['B'], 1)[2]}3W"))
many = design.build_predict_spec_for_text(
    CAL, "cal.pdb", {"mutate": "A-18-W A-48-A A-5-G A-6-G A-7-G"})
check("and a long list is a short name", many["name"].endswith("_2more") and len(many["name"]) < 60,
      many["name"])

unchanged = {"version", "kind", "predictor", "mode", "model", "name", "chains", "binder",
             "reference", "notes", "source", "run"}
for options in ({}, {"mutate": None}, {"mutate": {}}, {"mutate": ""}, {"mutate": []},
                {"group": ""}, {"group": None}):
    plain = design.build_predict_spec_for_text(CAL, "cal.pdb", options)
    check(f"a job asking for no mutation is the job it always was ({options})",
          json.dumps(plain) == json.dumps(base) and plain["source"] == {"file": "cal.pdb"}
          and plain["name"] == "cal.pdb" and set(plain) <= unchanged
          and not plain.get("notes"))
check("with a group alone it is still the wild type, labelled",
      design.build_predict_spec_for_text(CAL, "cal.pdb", {"group": "cam-1"})["source"]
      == {"file": "cal.pdb", "group": "cam-1"}
      and design.build_predict_spec_for_text(CAL, "cal.pdb", {"group": "cam-1"})["chains"]
      == base["chains"])
for bad in ("has space", "a" * 65, "semi;colon", 5, ["x"], "../x"):
    check(f"a group of {str(bad)[:12]!r} is refused", "group is a label" in says(
        design.build_predict_spec_for_text, CAL, "cal.pdb", {"group": bad}))
check("and typed chains can be grouped too",
      design.build_predict_spec_for_entities(TYPED, "t", {"group": "g_1.x-y"})["source"]
      == {"file": "t", "group": "g_1.x-y"})

said = says(design.build_predict_spec_for_text, CAL, "cal.pdb", {"mutate": "A-18-HID"})
check("a bad mutation is refused with its reason, as `mutate`", said.startswith("mutate: ")
      and "HID" in said, said[:90])
check("a chain that is not being predicted is refused by name",
      "B-3 is on chain B, which is not among the chains being predicted (A)" in says(
          design.build_predict_spec_for_text, TWO, "two.pdb", {"chains": "A", "mutate": "B-3-W"}),
      says(design.build_predict_spec_for_text, TWO, "two.pdb", {"chains": "A", "mutate": "B-3-W"}))
check("no chain, two chains: refused, and which to write",
      "write the chain" in says(design.build_predict_spec_for_text, TWO, "two.pdb",
                                {"mutate": "L3W"}))
said = says(design.build_predict_spec_for_entities, TYPED, "t", {"mutate": "A-3-W"})
check("typed chains have no residue numbers to mutate, and say so", "no structure here" in said, said)
said = says(design.build_predict_spec_for_text, CAL, "cal.pdb", {
    "mutate": "L18W", "msa": {"A": ">q\n" + CAL_SEQ + "\n"}})
check("an alignment of the wild type is not passed off as the mutant's",
      "has an alignment, whose first sequence is the wild type's" in said, said)
check("but one for a chain nothing was changed in is fine",
      design.build_predict_spec_for_text(TWO, "two.pdb", {
          "mutate": "A-3-W", "msa": {"B": ">q\n" + sequence(N["B"], 1) + "\n"}})["chains"][1]["msa"])
check("a binder and a mutation go together",
      design.build_predict_spec_for_text(TWO, "two.pdb", {"mutate": "B-3-W", "binder": "B"})[
          "binder"] == ["B"])
check("and the target is untouched when the binder is mutated",
      design.build_predict_spec_for_text(TWO, "two.pdb", {"mutate": "B-3-W"})["chains"][0]
      == design.build_predict_spec_for_text(TWO, "two.pdb", {})["chains"][0])


class Design:
    """A finished design on disk, as much of a job as `build_predict_spec` reads."""

    id = 3
    spec = {"kind": "predict", "model": "mock"}
    designs = [{"name": "boltz_01"}]

    def __init__(self, path):
        self.path = path

    def design_path(self, index):
        return self.path


_file = TEMP / "design.pdb"
_file.write_text(TWO)
mine = design.build_predict_spec(Design(_file), 0, {"mutate": "B-3-W", "group": "d"})
check("a design this deployment made can be mutated and predicted too",
      mine["source"]["job"] == 3 and mine["source"]["design"] == 0
      and mine["source"]["mutations"][0]["to"] == "TRP" and mine["source"]["group"] == "d"
      and mine["chains"][1]["sequence"][2] == "W", str(mine["source"]))

section("a mutation: refused again where it is read, if it lies")


def lying(change):
    copy = json.loads(json.dumps(spec))
    change(copy)
    return says(design.validate_spec, copy)


check("an honest one is accepted", design.validate_spec(json.loads(json.dumps(spec))))
for label, change, needle in (
        ("a wild type that is not the structure's",
         lambda s: s["source"]["mutations"][0].update({"from": "VAL"}), "has LEU there"),
        ("a residue it did not change to",
         lambda s: s["source"]["mutations"][0].update({"to": "ALA"}), "has LEU there"),
        ("a number that is not that residue's",
         lambda s: s["source"]["mutations"][0].update({"number": 19}), "is not where that residue"),
        ("an index that is somewhere else",
         lambda s: s["source"]["mutations"][0].update({"index": CAL_AT + 1}),
         "is not where that residue"),
        ("a chain it is not a piece of",
         lambda s: s["source"]["mutations"][0].update({"id": "B"}), "not a piece of structure"),
        ("a change that was not made",
         lambda s: s["chains"][0].update({"sequence": CAL_SEQ}), "nothing was changed"),
        ("a second change nobody listed",
         lambda s: s["chains"][0].update({"sequence": s["chains"][0]["sequence"][:40] + "W"
                                          + s["chains"][0]["sequence"][41:]}),
         "does not say so"),
        ("a change to itself",
         lambda s: s["source"]["mutations"][0].update({"to": "LEU"}), "to itself"),
        ("a field it should not have",
         lambda s: s["source"]["mutations"][0].update({"extra": 1}), "is {chain"),
        ("a residue that is not one of the 20",
         lambda s: s["source"]["mutations"][0].update({"to": "HID"}), "not what it should be"),
        ("a number that is a string",
         lambda s: s["source"]["mutations"][0].update({"number": "18"}), "not what it should be"),
        ("the same position twice",
         lambda s: s["source"]["mutations"].append(dict(s["source"]["mutations"][0])),
         "same position"),
        ("no structure to be a mutant of",
         lambda s: s.pop("reference"), "carries none"),
        ("a list that is not a list",
         lambda s: s["source"].update({"mutations": {"A-18": "TRP"}}), "must be a list"),
        ("a group that is not a label",
         lambda s: s["source"].update({"group": "no good"}), "group is a label")):
    said = lying(change)
    check(f"{label} is refused", needle in said, said[:140])
check("a spec that claims nothing is not examined for it", design.validate_spec(
    json.loads(json.dumps(base)))["source"] == {"file": "cal.pdb"})
empty = json.loads(json.dumps(spec))
empty["source"]["mutations"] = []
check("and an empty list claims nothing", design.validate_spec(empty))

section("a mutation: what the unchanged worker makes of it")
geometry({c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(TWO)).items()})
wild = design.validate_spec(design.build_predict_spec_for_text(TWO, "two.pdb", {"binder": "B"}))
mutant = design.validate_spec(design.build_predict_spec_for_text(
    TWO, "two.pdb", {"binder": "B", "mutate": "A-10-W B-3-W", "group": "p"}))
there, here = run(wild), run(mutant)
check("the mutant is predicted, from the sequence it was changed to",
      bool(here["designs"]) and not here["error"], here["error"])


def residues(pdb):
    return {(l[21], int(l[22:26])): l[17:20] for l in cw.atom_lines(pdb) if l[12:16] == " CA "}


was, now = residues(there["designs"][0]["pdb"]), residues(here["designs"][0]["pdb"])
check("it comes back changed at those residues, in the numbers of the file, and nowhere else",
      sorted(k for k in was if was[k] != now[k]) == [("A", 10), ("B", 3)]
      and now[("A", 10)] == "TRP" and now[("B", 3)] == "TRP", str(
          sorted(k for k in was if was[k] != now[k])))
mine = here["designs"][0]["metrics"]
check("it is compared with the original, and the distance is reported",
      mine["rmsd_to_reference"] < 0.05 and mine["target_rmsd"] < 0.05 and mine["pose_rmsd"] < 0.05,
      str({k: mine.get(k) for k in ("rmsd_to_reference", "target_rmsd", "pose_rmsd")}))

# Two identical copies, one of them changed: the worker pairs a prediction with
# its reference by chain letter and residue count -- a letter of the sequence is
# never compared -- and groups copies as interchangeable by identical sequence,
# which a mutant of one copy is no longer.
_copy = [cw.with_coordinates(l[:21] + "B" + l[22:], [v + 25 for v in cw.coordinates(l)])
         for l in cw.atom_lines(PAIR)]
HOMO = threaded(cw.stack_pdb(list(cw.atom_lines(PAIR)), _copy),
                {"A": sequence(40, 11), "B": sequence(40, 11)})
geometry({c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(HOMO)).items()})
dimer = design.validate_spec(design.build_predict_spec_for_text(HOMO, "dimer.pdb", {}))
twisted = design.validate_spec(design.build_predict_spec_for_text(
    HOMO, "dimer.pdb", {"mutate": "A-7-W"}))
check("two identical copies are interchangeable to the worker, and a mutant of one is not",
      cw.same_sequence_groups(dimer["chains"]) == [["A", "B"]]
      and cw.same_sequence_groups(twisted["chains"]) == [])
first = run(twisted)["designs"][0]
check("and the mutant still comes back paired with the original, chain for chain",
      first["metrics"]["rmsd_to_reference"] < 0.05 and residues(first["pdb"])[("A", 7)] == "TRP"
      and residues(first["pdb"])[("B", 7)] == residues(run(dimer)["designs"][0]["pdb"])[("B", 7)],
      str(first["metrics"].get("rmsd_to_reference")))
check("a mutation that is the same in both copies keeps them interchangeable",
      cw.same_sequence_groups(design.build_predict_spec_for_text(
          HOMO, "dimer.pdb", {"mutate": "A-7-W B-7-W"})["chains"]) == [["A", "B"]])

section("a mutation: the mock, and the agent's tool")
held = Job()
mock.run(mutant, held)
check("the mock takes a mutant like any other job, and still predicts nothing",
      held.designs and held.designs[0][2]["placeholder"])
check("the tool's arguments reach the one options object",
      agent_tools._predict_options(None, {"mutate": "L18W", "group": "g"})
      == {"mutate": "L18W", "group": "g"}
      and agent_tools._predict_options(None, {"mutate": {"A-18": "TRP"}})
      == {"mutate": {"A-18": "TRP"}}
      and agent_tools._predict_options(None, {"mutate": "", "group": None}) == {})
_text, _placeholder = agent_tools._text, agent_tools._refuse_placeholder_input
agent_tools._text = lambda context, name: CAL
agent_tools._refuse_placeholder_input = lambda context, *names: None
agent_tools._goal_of = lambda _: "design a real binder"
try:
    queue = Queue("mock", "remote")
    # The tool sends the wild type with its mutant (the pair is what compare_mutant reads), so one
    # call queues two jobs, the mutant first. `group` is not an argument the model can set: the
    # tool draws it, so a `group` passed here is ignored.
    said = ask(queue, "remote", file="cal.pdb", mutate="L18W", group="pair-1")
    mutant_spec, wild_spec = (queue.sent + [{}, {}])[:2]
    check("asked for by the tool, a pair is queued: the mutant first, then its wild type",
          isinstance(said, dict) and len(queue.sent) == 2
          and mutant_spec.get("source", {}).get("mutations", [{}])[0].get("to") == "TRP"
          and not wild_spec.get("source", {}).get("mutations"), str(said)[:120])
    check("the pair shares one non-zero seed, one sample count and one group the tool drew",
          len(queue.sent) == 2
          and mutant_spec["run"].get("seed") and mutant_spec["run"]["seed"] == wild_spec["run"].get("seed")
          and mutant_spec["run"]["numDesigns"] == wild_spec["run"]["numDesigns"] >= 2
          and mutant_spec["source"]["group"] == wild_spec["source"]["group"]
          and mutant_spec["source"]["group"] not in ("", "pair-1"),
          f"{mutant_spec.get('run')} / {wild_spec.get('run')}")
    check("and the reply carries the note that it is not an energy",
          isinstance(said, dict) and any("A-18 LEU->TRP" in n for n in said["notes"]))
    queued = len(queue.sent)
    check("a refusal is the tool's, with the reason", "already the wild-type residue" in str(
        ask(queue, "remote", file="cal.pdb", mutate="A-18-LEU")))
    check("typed chains cannot be mutated, and the tool says why", "needs a workspace `file`" in str(
        ask(queue, "remote", entities=TYPED, mutate="A-3-W")))
    check("nothing was queued by a refusal", len(queue.sent) == queued, f"{queued} -> {len(queue.sent)}")
finally:
    agent_tools._text, agent_tools._refuse_placeholder_input = _text, _placeholder
    agent_tools._goal_of = _goal

# --------------------------------------------------------------- Boltz-2
#
# The second checkpoint of the same program. NOTHING BELOW HAS RUN ON A GPU: the
# stand-in writes the files boltz 2.2.1 writes, and the field names in the
# document are the ones read from its own `parse_boltz_schema`. What this proves
# is that our side asks for the right thing and reads the answer; it does not
# prove the model does anything with it.

section("Boltz-2: the document, from its own schema")
geometry({})
two_state = design.validate_spec(design.build_predict_spec_for_text(
    TWO, "two.pdb", {"predictor": "boltz2", "binder": "B",
                     "templates": [{"pdb": TWO, "name": "shut", "chains": "A"}]}))
done = run(two_state)
doc = json.loads((TEMP / "document.json").read_text())
check("a template is `pdb` with a path upstream can open, under `templates`",
      isinstance(doc.get("templates"), list) and len(doc["templates"]) == 1
      and doc["templates"][0]["pdb"].endswith("shut.pdb"), str(doc.get("templates"))[:120])
check("the chains it applies to are `chain_id`, which is upstream's name for them",
      doc["templates"][0].get("chain_id") == ["A"], str(doc["templates"][0]))
check("and it was written to disk before the model was started, as upstream needs",
      done["designs"] and not done["error"], done["error"])
said = json.loads((TEMP / "args.json").read_text())
check("the second checkpoint is asked for by name",
      said[said.index("--model") + 1] == "boltz2")
check("against its own cache, not Boltz-1's",
      said[said.index("--cache") + 1].endswith("weights2"))
check("and the designs say which checkpoint made them, so no column mixes the two",
      done["designs"][0]["metrics"]["source"] == "boltz2")

section("Boltz-2: the affinity head, and what it is not")
with_ligand = design.validate_spec(design.build_predict_spec_for_entities(
    [{"type": "protein", "sequence": "ACDEFGHIKL", "id": "A"},
     {"type": "ligand", "smiles": "CCO", "id": "B"}], "ligand",
    {"predictor": "boltz2", "affinity": "B"}))
done = run(with_ligand)
doc = json.loads((TEMP / "document.json").read_text())
check("it is asked for as upstream spells it: properties, affinity, binder",
      doc.get("properties") == [{"affinity": {"binder": "B"}}], str(doc.get("properties")))
affinity = (done["designs"][0]["metrics"].get("affinity") or {}) if done["designs"] else {}
check("the number comes back under its own key, in the units upstream reports",
      affinity.get("log10_ic50_um") == -1.5 and "log10 IC50" in affinity.get("units", ""),
      str(affinity)[:120])
check("from the affinity checkpoint, which is not the one that made the structure",
      affinity.get("source") == "boltz2_aff")
check("and it says it is not an interface affinity",
      any("interface" in line for line in affinity.get("not_computed") or []))
check("only the top-ranked sample carries it, because only that one was computed",
      len(done["designs"]) == 1 or "affinity" not in done["designs"][1]["metrics"])
check("a protein binder is refused: there is no protein-protein affinity here",
      "SMALL-MOLECULE" in refusal(
          design.build_predict_spec_for_entities,
          [{"type": "protein", "sequence": "ACDEFGHIKL", "id": "A"}], "x",
          {"predictor": "boltz2", "affinity": "A"}))
check("and a bare ion is refused by name, trained on no such thing",
      "bare ion" in refusal(
          design.build_predict_spec_for_entities,
          [{"type": "protein", "sequence": "ACDEFGHIKL", "id": "A"},
           {"type": "ligand", "ccd": "CA", "id": "B"}], "x",
          {"predictor": "boltz2", "affinity": "B"}))
check("two ligands are refused: the head answers for one",
      "one at a time" in refusal(
          design.build_predict_spec_for_entities,
          [{"type": "protein", "sequence": "ACDEFGHIKL", "id": "A"},
           {"type": "ligand", "smiles": "CCO", "id": "B"},
           {"type": "ligand", "ccd": "ATP", "id": "C"}], "x",
          {"predictor": "boltz2", "affinity": "B"}))

section("Boltz-2: neither half is offered to Boltz-1")
check("a template against Boltz-1 is refused rather than dropped",
      "takes none" in refusal(
          design.build_predict_spec_for_text, TWO, "t", {"templates": [{"pdb": TWO}]}))
check("an affinity against Boltz-1 too",
      "has none" in refusal(
          design.build_predict_spec_for_entities,
          [{"type": "protein", "sequence": "ACDEFGHIKL", "id": "A"},
           {"type": "ligand", "smiles": "CCO", "id": "B"}], "x", {"affinity": "B"}))
check("and the worker refuses the same document, in case a spec reached it another way",
      "takes no templates" in refusal(
          cw.boltz_document, {"chains": [{"id": "A", "type": "protein", "sequence": "ACD"}],
                              "templates": [{"pdb": TWO}]}, "/m", "/t"))
check("a predictor this build does not have is refused by name",
      "is not" in refusal(design.validate_predict_spec,
                          {**json.loads(json.dumps(two_state)), "predictor": "boltz3"}))

section("Boltz-2: what is missing says what to publish")
nothing = cw.BoltzModel(python=str(PYTHON), weights=str(TEMP / "nowhere2"), model="boltz2")
check("unpublished weights name the command, and the right model's",
      any("build.sh weights boltz2" in line for line in nothing.installed()),
      str(nothing.installed())[:120])
flat = TEMP / "weights2-flat"
flat.mkdir()
for name in cw.BOLTZ2_WEIGHTS:
    (flat / name).write_bytes(b"x" * 10)
check("and the archive left unpacked is its own fault, with its own sentence",
      any("mols" in line and "unpacked" in line
          for line in cw.BoltzModel(python=str(PYTHON), weights=str(flat),
                                    model="boltz2").installed()),
      str(cw.BoltzModel(python=str(PYTHON), weights=str(flat), model="boltz2").installed()))
refused = job()
cw.PredictGenerator(MODEL, {"boltz2": nothing}).generate(two_state, refused)
check("a job that asks for it on a worker without it is refused, not quietly downgraded",
      "Boltz-2" in refused["error"] and not refused["designs"], refused["error"][:90])

section("Boltz-2: as the folding check")
picked = cw.FoldGenerator(Mpnn([]), cw.NoFolder(), boltz=cw.BoltzFolder(MODEL),
                          boltz2=cw.BoltzFolder(MODEL2))
check("named, it is the folder", picked.folder_for({"run": {"folder": "boltz2"}}).name == "boltz2")
check("but `auto` never settles on it: its numbers are not Boltz-1's",
      picked.folder_for({"run": {}}).name == "boltz1")
check("a worker without it says so rather than folding with the other one",
      "no Boltz-2" in cw.FoldGenerator(Mpnn([]), cw.NoFolder(), boltz=cw.BoltzFolder(MODEL))
      .folder_for({"run": {"folder": "boltz2"}}).problems()[0])
geometry({c: [list(p) for p in points] for c, points in cw.traces(cw.atom_lines(TWO)).items()})
out = job()
cw.FoldGenerator(Mpnn([([sequence(N["B"], 4)], 0.9)]), cw.NoFolder(),
                 boltz=cw.BoltzFolder(MODEL), boltz2=cw.BoltzFolder(MODEL2)).generate(
    {"kind": "fold", "complex": {"pdb": TWO, "binderChains": ["B"]},
     "run": {"numDesigns": 1, "foldTop": 1, "folder": "boltz2"}}, out)
check("and a design it folded is named for it",
      out["designs"] and out["designs"][0]["metrics"]["source"] == "proteinmpnn+boltz2",
      out["error"] or str(out["designs"][0]["metrics"].get("source")))
check("which weights such a job needs is the one answer, and it names boltz2",
      cw.models_for({"kind": "fold", "run": {"folder": "boltz2"}}) == ["proteinmpnn", "boltz2"])
check("and it runs in the core image, because it is the same program as Boltz-1",
      cw.pack_for({"kind": "fold", "run": {"folder": "boltz2"}}) == "core")

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
