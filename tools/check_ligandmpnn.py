"""Checks for LigandMPNN: the plan, the answer, the refusals, the install and the runner.

    python3 tools/check_ligandmpnn.py
    python3 tools/check_ligandmpnn.py --run     and design for real, where it is installed

Nothing is downloaded and, without --run, no model is run: a stand-in interpreter
takes the place of RFdiffusion3's, reads the request the way the real script does and
writes the file the real script writes -- including the ways the real one is wrong,
which were measured (see the comment above LIGANDMPNN_WEIGHTS in colab_worker.py).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import colab_worker as cw                      # noqa: E402
from proteincad import config as configuration, design, jobs, mock_design   # noqa: E402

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
    except (ValueError, cw.SetupError) as error:
        return str(error)
    return ""


# ------------------------------------------------------------------ the stand-in
#
# What the real script does, at the level the host can see: a request in, a result
# out, STAGE lines on the way, `FAILED ...` and exit 1 when it cannot. Its sequences
# are arbitrary and its confidences are chosen so that the best design is not the
# first one, which is what makes "best first" a thing that can fail.
STAND_IN = r'''#!{python}
import json, os, sys
if sys.argv[1] == "-c":
    print("PROBE " + json.dumps({{"python": "3.12.0", "torch": "2.11.0", "cuda": False,
        "foundry": "1.0.0", "modules": {{m: "ok" for m in ("atomworks", "biotite", "mpnn",
        "mpnn.model.mpnn", "mpnn.inference_engines.mpnn")}}}}))
    sys.exit(0)
request = json.load(open(sys.argv[2]))
how = json.loads(os.environ.get("STAND_IN", "{{}}"))
if os.environ.get("STAND_IN_LOG"):
    with open(os.environ["STAND_IN_LOG"], "a") as log:
        log.write(json.dumps(request) + "\n")
print("STAGE loading LigandMPNN", flush=True)
print("Environment variable CCD_MIRROR_PATH not set. Will not be able to use it.", flush=True)
if how.get("crash"):
    sys.exit(how["crash"])
if how.get("fail"):
    print("FAILED " + how["fail"], flush=True)
    sys.exit(1)
ONE = {{"ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F", "GLY": "G", "HIS": "H",
       "ILE": "I", "LYS": "K", "LEU": "L", "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q",
       "ARG": "R", "SER": "S", "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y"}}
rows = {{}}
for line in open(request["pdb"]):
    if line.startswith(("ATOM", "HETATM")) and line[12:16].strip() == "CA" \
            and line[17:20].strip() != "CA":
        rows.setdefault(line[21], []).append((int(line[22:26]), line[26].strip(), line[17:20].strip()))
drop = {{tuple(x) for x in how.get("drop", [])}}
held = set(request.get("held") or [])
ids, designs = {{}}, []
for i in range(int(request["count"])):
    seqs = {{}}
    for chain in request["chains"]:
        out, first = [], chain not in ids
        ids.setdefault(chain, [])
        for number, icode, name in rows[chain]:
            if (chain, number) in drop:
                continue
            if first:
                ids[chain].append([number, icode])
            if "%s%d%s" % (chain, number, icode) in held:
                out.append("W" if how.get("change_held") else ONE.get(name, "X"))
            else:
                out.append("ACDEFGHIKLMNPQRSTVWY"[(number * 7 + i * 3 + request["seed"] + ord(chain)) % 20])
        seqs[chain] = "".join(out)
    for group in request.get("tied") or []:
        for chain in group[1:]:
            seqs[chain] = seqs[group[0]]
    if how.get("stray") and i == 0:
        ids[request["chains"][0]].append([9999, ""])
        seqs[request["chains"][0]] += "A"
    designs.append({{"sequences": seqs, "confidence": 0.30 + 0.05 * ((i * 3) % 5),
                    "ligand_confidence": None if how.get("no_ligand") else 0.4 + 0.01 * i}})
context = how.get("context", {{"HEM": 1}})
json.dump({{"designs": designs, "ids": ids, "context": context,
           "context_atoms": 43 if context else 0, "device": "cpu", "foundry": "1.0.0",
           "request": request}}, open(request["out"], "w"))
print("STAGE done", flush=True)
'''


def hetatm(serial, name, resname, chain, number, point, element=""):
    return cw.pdb_atom(serial, "HETATM", name, resname, chain, number, point, element=element)


def with_ligand(pdb, resname="HEM", name="FE", element="FE"):
    return pdb.replace("END\n", "") + hetatm(9001, name, resname, "Z", 1, (1.0, 2.0, 3.0), element) + "\nEND\n"


# ------------------------------------------------------------------------ the data

RING = mock_design.assembly_to_pdb(mock_design.symmetric_assembly(120, 4, seed=3))
LENGTH = {chain: len(rows) for chain, rows in cw.chain_residues(RING).items()}
CHAINS = sorted(LENGTH)
SOLO = mock_design.to_pdb(mock_design.helical_bundle(40, seed=2), chain_id="A")
HOLDING = with_ligand(SOLO)

tmp = Path(tempfile.mkdtemp(prefix="check_ligandmpnn_"))
os.environ["STAND_IN_LOG"] = str(tmp / "requests.log")


def last_request():
    """The request the stand-in was most recently given: what the host sent."""
    return json.loads((tmp / "requests.log").read_text().strip().splitlines()[-1])


fake = tmp / "stand-in-python"
fake.write_text(STAND_IN.format(python=sys.executable))
fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
weights = tmp / "weights"
weights.mkdir()
for name, entry in cw.LIGANDMPNN_WEIGHTS.items():
    with open(weights / name, "wb") as handle:
        handle.truncate(entry["bytes"])                     # sparse: the size is all that is looked at


def model(**kwargs):
    return cw.LigandMPNN(python=str(fake), weights=str(weights), **kwargs)


def designed(pdb, chains, how=None, count=4, **kwargs):
    """A design through the host class, with the stand-in behaving as `how` says."""
    work = Path(tempfile.mkdtemp(dir=tmp))
    source = work / "complex.pdb"
    source.write_text(pdb)
    os.environ["STAND_IN"] = json.dumps(how or {})
    try:
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            result = model().design(source, chains, count, 0.1, kwargs.pop("seed", 7), work, **kwargs)
        return result, printed.getvalue()
    finally:
        os.environ.pop("STAND_IN", None)


# ------------------------------------------------------------------------------

section("the weights and what is said about them")
check("four checkpoints, one per noise level, each named by that level",
      sorted(cw.LIGANDMPNN_NOISE.values()) == sorted(cw.LIGANDMPNN_WEIGHTS)
      and all(f"_{int(round(level * 100)):03d}_" in name for level, name in cw.LIGANDMPNN_NOISE.items()),
      str(cw.LIGANDMPNN_NOISE))
check("each is pinned by size and by a SHA-256",
      all(entry["bytes"] > 1_000_000 and len(entry["sha256"]) == 64
          and entry["url"].startswith("https://") for entry in cw.LIGANDMPNN_WEIGHTS.values()))
check("the panel's size is the sum of the files",
      cw.MODELS_BY_ID["ligandmpnn"]["bytes"] == cw.LIGANDMPNN_BYTES
      == sum(entry["bytes"] for entry in cw.LIGANDMPNN_WEIGHTS.values()),
      str(cw.LIGANDMPNN_BYTES))
check("the default is upstream's, 0.10 A", cw.ligandmpnn_checkpoint(None) == "ligandmpnn_v_32_010_25.pt"
      and cw.ligandmpnn_checkpoint("") == "ligandmpnn_v_32_010_25.pt")
check("a noise level that has no checkpoint is a sentence naming the ones that do",
      "0.05, 0.1, 0.2, 0.3" in refusal(cw.ligandmpnn_checkpoint, 0.7))
check("and one that is not a number is the same sentence", bool(refusal(cw.ligandmpnn_checkpoint, "loud")))
check("the licence is written down", "LigandMPNN" in cw.LIGANDMPNN_LICENCE)
check("it is a model the panel can draw, with the words it uses",
      {"id", "label", "bytes", "help", "needs"} <= set(cw.MODELS_BY_ID["ligandmpnn"]))
check("its interpreter is RFdiffusion3's unless said otherwise",
      cw.LIGANDMPNN_PYTHON == os.environ.get("PROTEINCAD_LIGANDMPNN_PYTHON", cw.RFD3_PYTHON))

section("what is asked, and what is fetched for it")
check("a spec that says nothing means `auto`", cw.sequencer_of({"run": {}}) == "auto"
      and cw.sequencer_of({}) == "auto" and cw.sequencer_of(None) == "auto")
check("two names are understood and anything else is auto",
      cw.sequencer_of({"run": {"sequencer": "LigandMPNN"}}) == "ligandmpnn"
      and cw.sequencer_of({"run": {"sequencer": "proteinmpnn"}}) == "proteinmpnn"
      and cw.sequencer_of({"run": {"sequencer": "bogus"}}) == "auto")
check("water is not a ligand", not cw.has_ligand_context(
    SOLO.replace("END\n", "") + hetatm(1, "O", "HOH", "W", 1, (0, 0, 0)) + "\nEND\n"))
check("a haem is", cw.has_ligand_context(HOLDING))
check("so is a zinc ion, which the viewer's own idea of a ligand leaves out",
      cw.has_ligand_context(with_ligand(SOLO, "ZN", "ZN", "ZN")))
check("so is DNA", cw.has_ligand_context(
    SOLO.replace("END\n", "") + cw.pdb_atom(1, "ATOM", "P", "DA", "B", 1, (0, 0, 0)) + "\nEND\n"))
check("and a protein alone is not", not cw.has_ligand_context(SOLO))
fold = {"kind": "fold", "complex": {"pdb": HOLDING}, "run": {}}
check("auto becomes LigandMPNN only where there is something to see and the machine has it",
      cw.resolve_sequencer(fold, True) == "ligandmpnn"
      and cw.resolve_sequencer(fold, False) == "proteinmpnn"
      and cw.resolve_sequencer({"kind": "fold", "complex": {"pdb": SOLO}}, True) == "proteinmpnn")
check("and a name is never overruled",
      cw.resolve_sequencer({**fold, "run": {"sequencer": "proteinmpnn"}}, True) == "proteinmpnn"
      and cw.resolve_sequencer({**fold, "run": {"sequencer": "ligandmpnn"}}, False) == "ligandmpnn")
check("stage two fetches ProteinMPNN's weights unless LigandMPNN is named",
      cw.models_for({"kind": "fold"}) == ["proteinmpnn", "esmfold"]
      and cw.models_for({"kind": "fold", "run": {"sequencer": "proteinmpnn"}}) == ["proteinmpnn", "esmfold"]
      and cw.models_for({"kind": "fold", "run": {"sequencer": "ligandmpnn"}}) == ["ligandmpnn", "esmfold"],
      str(cw.models_for({"kind": "fold", "run": {"sequencer": "ligandmpnn"}})))
check("beside Boltz-1 when that is what checks the fold",
      cw.models_for({"kind": "fold", "run": {"sequencer": "ligandmpnn", "folder": "boltz1"}})
      == ["ligandmpnn", "boltz1"])
check("and the image a job runs in does not change, because it is in both",
      cw.pack_for({"kind": "fold", "run": {"sequencer": "ligandmpnn", "folder": "boltz1"}}) == "core"
      and cw.pack_for({"kind": "fold", "run": {"sequencer": "ligandmpnn"}}) == "classic")
check("it needs a card for the fold either side of it, so it is not a CPU job",
      cw.needs_gpu({"kind": "fold", "run": {"sequencer": "ligandmpnn"}}))

section("the plan, which refuses what LigandMPNN would do wrongly or cannot name")


def plain(numbers, name="GLY"):
    return [(n, "", name) for n in numbers]


residues = {"A": plain(range(1, 11)), "B": plain(range(1, 11)), "C": plain(range(5, 15)),
            "D": plain(range(1, 8))}
plan = cw.ligandmpnn_plan(residues, ["A"], fixed={"A": [2, 4, 4]})
check("held positions are turned back into the residues they name, once each",
      plan["held"] == ["A2", "A4"] and plan["index"] == {"A": [1, 3]}, str(plan))
plan = cw.ligandmpnn_plan(residues, ["C"], fixed={"C": [1, 3]})
check("from the chain's first residue number and not from one",
      plan["held"] == ["C5", "C7"], str(plan["held"]))
check("a held chain that is not being designed says nothing",
      cw.ligandmpnn_plan(residues, ["A"], fixed={"B": [1]})["held"] == [])
check("a tie is a list of chains whichever way it was written",
      cw.ligandmpnn_plan(residues, ["A", "B"], tied=["A", "B"])["tied"] == [["A", "B"]]
      and cw.ligandmpnn_plan(residues, ["A", "B"], tied=[["A", "B"]])["tied"] == [["A", "B"]])
check("a chain that is tied to nothing is not tied",
      cw.ligandmpnn_plan(residues, ["A"], tied=["A"])["tied"] == [])
said = refusal(cw.ligandmpnn_plan, residues, ["A", "B"], tied=["A", "B"], fixed={"A": [3]})
check("a residue held in some of a tie's chains is refused, which is the measured fault",
      "redesigns a held residue" in said and "A: 1" in said, said[:120])
check("held in every one of them is allowed",
      cw.ligandmpnn_plan(residues, ["A", "B"], tied=["A", "B"], fixed={"A": [3], "B": [3]})["held"]
      == ["A3", "B3"])
check("but not at different places in them",
      "differ" in refusal(cw.ligandmpnn_plan, residues, ["A", "B"], tied=["A", "B"],
                          fixed={"A": [3], "B": [4]}))
check("chains of different lengths cannot be tied",
      "A has 10, D has 7" in refusal(cw.ligandmpnn_plan, residues, ["A", "D"], tied=["A", "D"]))
check("a chain is in one tie",
      "two tie groups" in refusal(cw.ligandmpnn_plan, residues, ["A", "B", "C"],
                                  tied=[["A", "B"], ["A", "C"]]) or
      "differ" in refusal(cw.ligandmpnn_plan, residues, ["A", "B", "C"], tied=[["A", "B"], ["A", "C"]]))
check("a chain called by a digit cannot be named to it",
      "by letter" in refusal(cw.ligandmpnn_plan, {"1": plain(range(1, 5))}, ["1"]))
check("a chain that is not there is said, with the ones that are",
      "has A, B, C, D" in refusal(cw.ligandmpnn_plan, residues, ["Q"]))
check("a position the file does not have is refused",
      "does not have" in refusal(cw.ligandmpnn_plan, residues, ["A"], fixed={"A": [99]}))
check("a chain held entirely has nothing to design",
      "nothing in it to design" in refusal(cw.ligandmpnn_plan, residues, ["D"],
                                           fixed={"D": list(range(1, 8))}))
check("a residue numbered below zero cannot be held, because it cannot be named",
      "below zero" in refusal(cw.ligandmpnn_plan, {"A": plain(range(-3, 4))}, ["A"], fixed={"A": [2]}))
check("the same residues the worker counts everywhere else",
      {c: len(v) for c, v in cw.chain_residues(RING).items()}
      == {c: len(cw.alpha_carbons(l for l in cw.atom_lines(RING) if l[21] == c)) for c in CHAINS})
ion = RING.replace("END\n", "") + hetatm(7, "CA", "CA", "A", 99, (1, 1, 1), "CA") + "\nEND\n"
check("and a calcium ion is not one of them", cw.chain_residues(ion)["A"] == cw.chain_residues(RING)["A"])

section("a design through the host class")
sequences, printed = designed(HOLDING, ["A"], lengths=[40], count=6)
check("as many as were asked for, each one a sequence of the chain's length",
      len(sequences) == 6 and all(len(parts[0]) == 40 for parts, _ in sequences))
check("best first, by score, which is the model's own confidence turned into a negative log likelihood",
      [score for _, score in sequences] == sorted(score for _, score in sequences)
      and sequences[0][1] < sequences[-1][1], str([score for _, score in sequences]))
check("and the score is what ProteinMPNN's is: lower is better",
      abs(sequences[0][1] + __import__("math").log(sequences[0].extra["mpnn_confidence"])) < 1e-3)
check("it unpacks as the pair every reader of a design already unpacks",
      all(len(pair) == 2 and isinstance(pair[0], list) for pair in sequences))
extra = sequences[0].extra
check("and says what else it knew: who made it, how sure, what it could see",
      extra["sequencer"] == "ligandmpnn" and extra["ligand_context"] == "HEM"
      and extra["ligand_context_atoms"] == 43 and "ligand_confidence" in extra
      and extra["noise"] == 0.1 and extra["mpnn_seed"] == 7, str(extra))
check("and nothing about residues it did not set aside", "ligand_bound_residues" not in extra)
check("the package's chatter is not in the log", "Environment variable" not in printed, printed[:80])
check("the same request gives the same answer", designed(HOLDING, ["A"], lengths=[40], count=6)[0][0][0]
      == sequences[0][0])
none, _ = designed(SOLO, ["A"], {"context": {}, "no_ligand": True}, lengths=[40], count=2)
check("with nothing bound it says that LigandMPNN had nothing to see",
      "nothing to see" in none[0].extra["sequencer_note"] and "ligand_confidence" not in none[0].extra)
many, _ = designed(HOLDING, ["A"], {"context": {"HEM": 2, "ZN": 1}}, lengths=[40], count=1)
check("context is named once and counted when there are several",
      many[0].extra["ligand_context"] == "HEM ×2, ZN", many[0].extra["ligand_context"])
designed(HOLDING, ["A"], lengths=[40], count=1)
check("with no noise named the request carries upstream's own checkpoint",
      last_request()["checkpoint"].endswith("ligandmpnn_v_32_010_25.pt"))
check("and a noise level is recorded on the design and sent as the checkpoint of that level",
      designed(HOLDING, ["A"], lengths=[40], count=1, noise=0.3)[0][0].extra["noise"] == 0.3
      and last_request()["checkpoint"].endswith("ligandmpnn_v_32_030_25.pt"), last_request()["checkpoint"][-30:])
check("a request names a seed even when the job did not, so that it can be repeated",
      designed(HOLDING, ["A"], lengths=[40], count=1, seed=0)[0][0].extra["mpnn_seed"] > 0
      and last_request()["seed"] > 0)
check("and carries what was held, tied and asked for",
      designed(HOLDING, ["A"], lengths=[40], count=5, fixed={"A": [2]}, side_chains=True)
      and last_request()["held"] == ["A2"] and last_request()["side_chains"] is True
      and last_request()["count"] == 5 and last_request()["chains"] == ["A"])

section("residues LigandMPNN set aside, and what it must not change")
dropped, _ = designed(HOLDING, ["A"], {"drop": [["A", 7], ["A", 12]]}, lengths=[40], count=2)
chain = cw.chain_residues(HOLDING)["A"]
check("a residue it took for part of the ligand is still in the sequence, as it was",
      all(len(parts[0]) == 40 for parts, _ in dropped)
      and dropped[0][0][0][6] == cw.ONE_LETTER.get(chain[6][2], "X"), dropped[0][0][0][:14])
check("and is counted, so that nobody finds it out from a missing letter",
      dropped[0].extra["ligand_bound_residues"] == 2)
held, _ = designed(HOLDING, ["A"], lengths=[40], count=3, fixed={"A": [3, 9]})
check("a held residue comes back as it went in",
      all(parts[0][2] == cw.ONE_LETTER[chain[2][2]] and parts[0][8] == cw.ONE_LETTER[chain[8][2]]
          for parts, _ in held), held[0][0][0][:10])
said = refusal(designed, HOLDING, ["A"], {"change_held": True}, lengths=[40], fixed={"A": [3]})
check("and a result that changed one is not returned",
      "changed held residue A3" in said and "not returned" in said, said[:120])
said = refusal(designed, HOLDING, ["A"], {"stray": True}, lengths=[40])
check("an answer about a residue the file does not have is refused by name",
      "residue A9999" in said, said[:100])
said = refusal(designed, HOLDING, ["A"], lengths=[41])
check("a length that is not the one the job counted is refused before the model runs",
      "has 40 residues" in said and "counted 41" in said, said[:100])

section("a ring: copies of one subunit")
tied, _ = designed(RING, CHAINS, lengths=[LENGTH[c] for c in CHAINS], tied=CHAINS, count=3)
check("tied chains come back with one sequence", all(len(set(parts)) == 1 for parts, _ in tied)
      and len(tied[0][0]) == len(CHAINS))
untied, _ = designed(RING, CHAINS, lengths=[LENGTH[c] for c in CHAINS], count=3)
check("untied they are as different as their positions", any(len(set(parts)) > 1 for parts, _ in untied))
fixed = {c: [2, 5] for c in CHAINS}
held_tied, _ = designed(RING, CHAINS, lengths=[LENGTH[c] for c in CHAINS], tied=CHAINS, fixed=fixed, count=2)
check("a residue held in every chain of the tie stays held",
      all(parts[0][1] == "G" and parts[0][4] == "G" for parts, _ in held_tied))
said = refusal(designed, RING, CHAINS, lengths=[LENGTH[c] for c in CHAINS], tied=CHAINS,
               fixed={CHAINS[0]: [2]})
check("held in one of them is refused before the model is asked", "redesigns a held residue" in said)
groups, _ = designed(RING, CHAINS, lengths=[LENGTH[c] for c in CHAINS], count=2,
                     tied=[CHAINS[:2], CHAINS[2:]])
check("two proteins in one file can each be tied to their own copies",
      groups[0][0][0] == groups[0][0][1] and groups[0][0][2] == groups[0][0][3]
      and groups[0][0][0] != groups[0][0][2])

section("the bilayer")
membrane = {"normal": {"direction": [0, 0, 1], "point": [0, 0, 0]}, "thickness": 30.0,
            "centre": 0.0, "headgroup": 5.0}
work = Path(tempfile.mkdtemp(dir=tmp))
(work / "ring.pdb").write_text(RING)
bias = cw.LigandMPNN.membrane_bias(work / "ring.pdb", membrane, work, cw.chain_residues(RING), ["A"])
check("a bias is written as residue ids and amino acid names",
      bias and all(key[0] == "A" and key[1:].isdigit() for key in bias)
      and all(name in cw.ONE_LETTER for row in bias.values() for name in row), str(next(iter(bias.items()))))
check("one that puts a residue in the lipid pushes the aliphatics up and the charges down",
      any(row.get("LEU") == 1.0 and row.get("GLU") == -2.0 for row in bias.values()))
designed(RING, ["A"], lengths=[LENGTH["A"]], count=1, membrane=membrane)
check("and reaches the request as `bias`, which is what the script reads",
      last_request().get("bias") and next(iter(last_request()["bias"])).startswith("A"))
with_ca = RING.replace("END\n", "") + hetatm(9, "CA", "CA", "A", 500, (0, 0, 0), "CA") + "\nEND\n"
(work / "ion.pdb").write_text(with_ca)
check("a calcium ion is not allowed to shift every residue's bias by one",
      "cannot be said which is which" in refusal(cw.LigandMPNN.membrane_bias, work / "ion.pdb", membrane,
                                                 work, cw.chain_residues(with_ca), ["A"]))

section("how it fails")
said = refusal(designed, HOLDING, ["A"], {"fail": "could not load x.pt: EOFError"}, lengths=[40])
check("a failure the script names is the reason", "LigandMPNN failed: could not load x.pt: EOFError" in said, said[:120])
said = refusal(designed, HOLDING, ["A"], {"crash": 137}, lengths=[40])
check("a process that is killed is out of memory", "ran out of memory" in said, said[:100])
said = refusal(designed, HOLDING, ["A"], {"crash": 3}, lengths=[40])
check("one that exits with a code says the code, and not the package's chatter",
      "exited with 3" in said and "Environment variable" not in said, said[:140])
gone = cw.LigandMPNN(python=str(tmp / "nowhere"), weights=str(weights))
check("no interpreter is a sentence that names the command that makes one",
      "setup --only ligandmpnn" in gone.installed()[0], gone.installed()[0][:100])
bare = cw.LigandMPNN(python=str(fake), weights=str(tmp / "empty"))
check("no checkpoint is one that names the file and the way to publish it",
      "ligandmpnn_v_32_010_25.pt" in bare.installed()[0] and "build.sh weights ligandmpnn" in bare.installed()[0])
(tmp / "short").mkdir()
(tmp / "short" / "ligandmpnn_v_32_010_25.pt").write_bytes(b"x" * 100)
check("a checkpoint cut short is not taken for one",
      "should be 10541943" in cw.LigandMPNN(python=str(fake), weights=str(tmp / "short")).installed()[0])
check("a good install has no problems, and the probe says what it found",
      model().problems() == [] and model().installed() == [])
check("an unknown noise level is a problem and not a crash",
      "not one of them" in model().installed(0.7)[-1])
work = Path(tempfile.mkdtemp(dir=tmp))
(work / "c.pdb").write_text(HOLDING)
os.environ["STAND_IN"] = "{}"
said = refusal(lambda: model().design(work / "c.pdb", ["A"], 2, 0.1, 1, work, stop=lambda: True))
os.environ.pop("STAND_IN")
check("a cancel stops the process and says so", "cancelled" in said, said[:60])

section("stage two with it")
spec = lambda pdb, **run: design.validate_spec(design.build_fold_spec_for_text(
    pdb, "x.pdb", None, {"numDesigns": 3, "model": "ligandmpnn", **run}))


def stage(pdb, ligandmpnn, mpnn=None, how=None, **run):
    job = {"cancel": False, "stage": "", "error": "", "log": "", "progress": 0, "designs": []}
    os.environ["STAND_IN"] = json.dumps(how or {})
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            cw.FoldGenerator(mpnn, cw.NoFolder(), ligandmpnn=ligandmpnn).generate(spec(pdb, **run), job)
    finally:
        os.environ.pop("STAND_IN", None)
    return job


class Protein:
    """A ProteinMPNN that is there and answers the way the real one does."""

    repo = Path("/nowhere/ProteinMPNN")

    def problems(self):
        return []

    def design(self, pdb_path, chains, count, temperature, seed, work, **kwargs):
        text = Path(pdb_path).read_text()
        lengths = [len(cw.chain_residues(text)[c]) for c in chains]
        return [(["A" * n for n in lengths], 0.5 + 0.01 * i) for i in range(count)]


job = stage(HOLDING, model(), sequencer="ligandmpnn")
check("named, it is the one that runs, and every design says so",
      len(job["designs"]) == 3 and all(d["metrics"]["source"] == "ligandmpnn" for d in job["designs"])
      and job["error"] == "", job["error"][:100])
metrics = job["designs"][0]["metrics"]
check("with its own numbers on the row beside the model's score",
      {"mpnn_score", "mpnn_confidence", "ligand_confidence", "ligand_context", "sequence"} <= set(metrics))
check("and honest that nothing folded it", metrics["folded"] is False and "predictor" in metrics["why"], metrics.get("why"))
check("and a sequence that is the one written onto the backbone it came with",
      metrics["sequence"] == "".join(
          cw.ONE_LETTER.get(l[17:20].strip(), "X")
          for l in cw.atom_lines(job["designs"][0]["pdb"]) if l[12:16].strip() == "CA")
      and len(metrics["sequence"]) == 40)
job = stage(HOLDING, model(), Protein(), sequencer="auto")
check("auto goes to LigandMPNN where there is a ligand and it is here",
      job["designs"][0]["metrics"]["source"] == "ligandmpnn")
job = stage(SOLO, model(), Protein())
check("and to ProteinMPNN where there is not", job["designs"][0]["metrics"]["source"] == "proteinmpnn"
      and "sequencer" not in job["designs"][0]["metrics"], str(job["designs"][0]["metrics"]))
job = stage(HOLDING, cw.LigandMPNN(python=str(tmp / "nowhere"), weights=str(weights)), Protein())
check("auto with a ligand and no LigandMPNN falls back, and says that it did",
      job["designs"][0]["metrics"]["source"] == "proteinmpnn"
      and "ProteinMPNN cannot see it" in job["designs"][0]["metrics"]["sequencer_note"],
      job["designs"][0]["metrics"].get("sequencer_note", job["error"])[:100])
job = stage(HOLDING, cw.LigandMPNN(python=str(tmp / "nowhere"), weights=str(weights)), Protein(),
            sequencer="ligandmpnn")
check("named and not here it is an error that says what is missing, and nothing is substituted",
      not job["designs"] and "cannot design sequences with LigandMPNN" in job["error"]
      and "setup --only ligandmpnn" in job["error"], job["error"][:140])
job = stage(HOLDING, None, Protein(), sequencer="ligandmpnn")
check("a worker that has never heard of it says that", "not set up on this worker" in job["error"], job["error"][:100])
job = stage(HOLDING, model(), None, sequencer="proteinmpnn")
check("ProteinMPNN named on a worker without it is its own error",
      "ProteinMPNN is not set up" in job["error"], job["error"][:100])
job = stage(SOLO, None, None)
check("neither designer is a sentence", "cannot design sequences here" in job["error"])
job = stage(RING, model(), None, tied=True, sequencer="ligandmpnn")
check("a ring through stage two comes back as copies of one subunit",
      len(job["designs"]) == 3 and all(len(set(d["metrics"]["sequence"].split("/"))) == 1
                                       for d in job["designs"]), job["error"][:100])
job = stage(HOLDING, model(), sequencer="ligandmpnn", noise=0.2, sideChains=True)
check("the noise reaches the checkpoint it names", job["designs"][0]["metrics"]["noise"] == 0.2)
check("and the side-chain setting reaches the script", last_request()["side_chains"] is True)
job = stage(HOLDING, model(), sequencer="ligandmpnn", hold="A3")
check("a held residue is held through the whole stage",
      all(d["metrics"]["sequence"][2] == cw.ONE_LETTER[cw.chain_residues(HOLDING)["A"][2][2]]
          and d["metrics"]["held_residues"] == 1 for d in job["designs"]), job["error"][:100])
check("the report says what is there and whether the stage can run",
      cw.FoldGenerator(None, cw.NoFolder(), ligandmpnn=model()).diagnose()["problems"] == []
      and cw.FoldGenerator(Protein(), cw.NoFolder(), ligandmpnn=gone).diagnose()["problems"] == []
      and cw.FoldGenerator(None, cw.NoFolder(), ligandmpnn=gone).diagnose()["problems"]
      and "ligandmpnn" in cw.FoldGenerator(None, cw.NoFolder(), ligandmpnn=model()).diagnose())
check("a worker that serves jobs has it, whether or not it is installed",
      cw.build_generator(SimpleNamespace(
          generator="rfdiffusion", folder="none", python=sys.executable, rfdiffusion="/nowhere",
          proteinmpnn="/nowhere", extra=[], esmfold_model="x", no_binder_defaults=False)
      ).stages["fold"].ligandmpnn is not None)

section("the settings, in the spec")
base = design.build_fold_spec_for_text(HOLDING, "x.pdb", None, {"numDesigns": 3})
check("a spec that says nothing about it is byte for byte what it was",
      not {"sequencer", "noise", "sideChains"} & set(base["run"]), str(base["run"]))
spec_ = design.build_fold_spec_for_text(HOLDING, "x.pdb", None,
                                        {"sequencer": "ligandmpnn", "noise": "0.2", "sideChains": True})
check("the three settings travel in the run block, normalised",
      spec_["run"]["sequencer"] == "ligandmpnn" and spec_["run"]["noise"] == 0.2
      and spec_["run"]["sideChains"] is True, str(spec_["run"]))
check("`auto` is left out, as `folder: auto` is",
      "sequencer" not in design.build_fold_spec_for_text(HOLDING, "x.pdb", None, {"sequencer": "auto"})["run"])
check("noise with auto is kept, for the day auto picks LigandMPNN",
      design.build_fold_spec_for_text(HOLDING, "x.pdb", None, {"noise": 0.3})["run"]["noise"] == 0.3)
check("an unknown designer is refused, naming every designer there is",
      "proteinmpnn, ligandmpnn, dynamicmpnn or auto" in refusal(
          design.build_fold_spec_for_text, HOLDING, "x.pdb", None, {"sequencer": "alphafold"}))
check("an unknown noise level is refused with the ones there are",
      "0.05, 0.1, 0.2, 0.3" in refusal(design.build_fold_spec_for_text, HOLDING, "x.pdb", None, {"noise": 0.4}))
check("a LigandMPNN setting beside ProteinMPNN is refused rather than ignored",
      "settings of LigandMPNN" in refusal(design.build_fold_spec_for_text, HOLDING, "x.pdb", None,
                                          {"sequencer": "proteinmpnn", "noise": 0.1})
      and "settings of LigandMPNN" in refusal(design.build_fold_spec_for_text, HOLDING, "x.pdb", None,
                                              {"sequencer": "proteinmpnn", "sideChains": True}))
check("the validator keeps them and normalises a spec that arrived from elsewhere",
      design.validate_spec({**spec_, "run": {**spec_["run"], "noise": 0.2000001}})["run"]["noise"] == 0.2
      and "sequencer" not in design.validate_spec({**base, "run": {**base["run"], "sequencer": "auto"}})["run"])
check("and refuses what the builder would have",
      bool(refusal(design.validate_spec, {**spec_, "run": {**spec_["run"], "noise": 9}})))
multi = design.build_multistate_fold_spec(
    [{"pdb": HOLDING, "name": "open", "chains": ["A"]}, {"pdb": HOLDING, "name": "shut", "chains": ["A"]}],
    {"sequencer": "ligandmpnn"})
check("a two-state design can name it too, and is still checked one chain at a time",
      multi["run"]["sequencer"] == "ligandmpnn" and multi["run"]["folder"] == "esmfold"
      and multi["run"]["tiedGroups"], str(multi["run"]))
check("a held residue and a tie travel with it", design.build_fold_spec_for_text(
    RING, "r.pdb", None, {"tied": True, "hold": "A3,B3,C3,D3", "sequencer": "ligandmpnn"}
)["run"]["fixedPositions"] == {c: [3] for c in CHAINS})

section("the runner")
config = configuration.from_env(data_dir=tempfile.mkdtemp(dir=tmp), ligandmpnn_python=str(fake),
                                ligandmpnn_weights=str(weights))
runners = design.build_runners(config)
check("it is offered when its environment and its checkpoint are there",
      "ligandmpnn" in runners and runners["ligandmpnn"].name == "ligandmpnn")
absent = configuration.from_env(data_dir=tempfile.mkdtemp(dir=tmp), ligandmpnn_python=str(tmp / "nowhere"),
                                ligandmpnn_weights=str(weights))
check("and absent when it is not", "ligandmpnn" not in design.build_runners(absent))
runner = runners["ligandmpnn"]
check("it sequences and does not fold, and says so in the words the agent reads",
      runner.does_sequence and not runner.does_fold and not runner.does_placer
      and not runner.does_predict and not runner.does_dock and runner.engines == ("none",))
check("it is not what a design job goes to by default", "ligandmpnn" not in design.REAL_RUNNERS)
check("and the `preferred_runner` of a deployment that has only it is not it",
      design.preferred_runner("", ["mock", "ligandmpnn"]) == "mock")
queue = jobs.JobQueue({"ligandmpnn": runner, "mock": design.MockRunner(delay=0)},
                      jobs_dir=Path(tempfile.mkdtemp(dir=tmp)))


def run_job(spec, wait=20):
    import time
    job = queue.submit(spec)
    end = time.time() + wait
    while job.status in ("queued", "running") and time.time() < end:
        time.sleep(0.05)
    return job


os.environ["STAND_IN"] = "{}"
job = run_job(spec(HOLDING))
check("a fold job runs through the queue and comes back with designs",
      job.status == "done" and len(job.designs) == 3 and job.designs[0]["metrics"]["source"] == "ligandmpnn",
      f"{job.status} {job.error[:80]}")
os.environ["STAND_IN"] = json.dumps({"context": {}, "no_ligand": True})
job = run_job(spec(SOLO))
os.environ["STAND_IN"] = "{}"
check("with no sequencer named it is still LigandMPNN, because this runner has no other",
      job.status == "done" and job.designs[0]["metrics"]["source"] == "ligandmpnn")
check("and says that there was nothing for it to see",
      "nothing to see" in job.designs[0]["metrics"].get("sequencer_note", ""))
job = run_job(spec(HOLDING, sequencer="proteinmpnn"))
check("ProteinMPNN named on it is refused by name",
      job.status == "failed" and "designs with LigandMPNN" in job.error, job.error[:100])
job = run_job({"kind": "placer", "model": "ligandmpnn", "run": {"numDesigns": 1}})
check("any other stage is refused by name", job.status == "failed" and "chooses a sequence and nothing else" in job.error,
      job.error[:100])
os.environ.pop("STAND_IN", None)

section("the install")
files = {"a.pt": b"a" * 4096, "b.pt": b"b" * 8192}


class Host(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body_too):
        body = files.get(self.path.lstrip("/"))
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body_too:
            self.wfile.write(body)

    def do_HEAD(self):
        self._send(False)

    def do_GET(self):
        self._send(True)


server = HTTPServer(("127.0.0.1", 0), Host)
threading.Thread(target=server.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{server.server_port}/"
real = cw.LIGANDMPNN_WEIGHTS
try:
    cw.LIGANDMPNN_WEIGHTS = {name: {"url": base_url + name, "bytes": len(body),
                                    "sha256": hashlib.sha256(body).hexdigest()}
                             for name, body in files.items()}
    into = tmp / "fetched"
    trouble = []

    def attempt(what, function, *arguments):
        try:
            function(*arguments)
            return True
        except cw.SetupError as error:
            trouble.append(f"{what}: {error}")
            return False

    said = []
    args = SimpleNamespace(ligandmpnn_python=str(fake), ligandmpnn_weights=str(into), skip_weights=False)
    with contextlib.redirect_stdout(io.StringIO()):
        cw.setup_ligandmpnn(args, attempt, said.append)
    check("it fetches each checkpoint, to the byte", all((into / n).read_bytes() == b for n, b in files.items())
          and not trouble, str(trouble))
    said.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        cw.setup_ligandmpnn(args, attempt, said.append)
    check("and does not fetch what is there and intact", sum("already there" in s for s in said) == 2, str(said))
    (into / "a.pt").write_bytes(b"z" * 4096)
    with contextlib.redirect_stdout(io.StringIO()):
        cw.setup_ligandmpnn(args, attempt, said.append)
    check("a file of the right size and the wrong bytes is fetched again, not believed",
          (into / "a.pt").read_bytes() == files["a.pt"], str(trouble))
    files["a.pt"] = b"q" * 4096                    # the host republishes it, same size
    (into / "a.pt").unlink()
    trouble.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        cw.setup_ligandmpnn(args, attempt, said.append)
    check("one the host has changed under the address is refused and removed",
          trouble and "its hash differs" in trouble[0] and not (into / "a.pt").exists(), str(trouble)[:120])
    said.clear()
    skipping = SimpleNamespace(ligandmpnn_python=str(fake), ligandmpnn_weights=str(tmp / "none"),
                               skip_weights=True)
    cw.setup_ligandmpnn(skipping, attempt, said.append)
    check("--skip-weights fetches nothing and says where they go",
          not (tmp / "none").exists() and any("build.sh weights ligandmpnn" in s for s in said), str(said))
finally:
    cw.LIGANDMPNN_WEIGHTS = real
    server.shutdown()
help_text = io.StringIO()
with contextlib.redirect_stdout(help_text), contextlib.suppress(SystemExit):
    cw.main(["setup", "--help"])
check("`setup --only ligandmpnn` is a thing one can say",
      "ligandmpnn" in help_text.getvalue() and "--ligandmpnn-python" in help_text.getvalue())
worker_help = io.StringIO()
with contextlib.redirect_stdout(worker_help), contextlib.suppress(SystemExit):
    cw.main(["--help"])
check("so is the interpreter on the worker itself",
      "--ligandmpnn-python" in worker_help.getvalue() and "--ligandmpnn-weights" in worker_help.getvalue())

section("what the notes say now")
check("the sequence-stage notes no longer say this build does not ship it",
      "does not ship" not in cw.RFAA_SEQUENCE_NOTE and "LigandMPNN" in cw.RFAA_SEQUENCE_NOTE
      and "LigandMPNN" in cw.RFD3_SEQUENCE_NOTE)

# ------------------------------------------------------------ for real, if it is here

if "--run" in sys.argv:
    section("for real")
    real_model = cw.LigandMPNN()
    if real_model.installed():
        print("  --   LigandMPNN is not on this machine: " + real_model.installed()[0])
    else:
        check("the package imports in RFdiffusion3's interpreter", not real_model.problems(),
              str(real_model.problems()))
        rock = tmp / "real"
        rock.mkdir()
        (rock / "c.pdb").write_text(with_ligand(RING, "ZN", "ZN", "ZN"))
        lengths = [LENGTH[c] for c in CHAINS]
        out = real_model.design(rock / "c.pdb", CHAINS, 4, 0.1, 11, rock, lengths=lengths, tied=CHAINS)
        check("a ring with a zinc beside it is sequenced as copies of one subunit",
              len(out) == 4 and all(len(set(parts)) == 1 for parts, _ in out), out[0][0][0][:30])
        check("with the model's own confidence, a ligand confidence and what it saw",
              all(0 < item.extra["mpnn_confidence"] < 1 for item in out)
              and "ZN" in out[0].extra["ligand_context"], str(out[0].extra))
        check("best first", [s for _, s in out] == sorted(s for _, s in out))
        again = real_model.design(rock / "c.pdb", CHAINS, 4, 0.1, 11, rock, lengths=lengths, tied=CHAINS)
        check("the same seed gives the same sequences", [p for p, _ in again] == [p for p, _ in out])
        other = real_model.design(rock / "c.pdb", CHAINS, 4, 0.1, 12, rock, lengths=lengths, tied=CHAINS)
        check("and another seed another", [p for p, _ in other] != [p for p, _ in out])
        held_real = real_model.design(rock / "c.pdb", CHAINS, 3, 0.1, 5, rock, lengths=lengths,
                                      tied=CHAINS, fixed={c: [3, 7] for c in CHAINS})
        check("held residues survive a real tie", all(parts[0][2] == "G" and parts[0][6] == "G"
                                                      for parts, _ in held_real))
        said = refusal(real_model.design, rock / "c.pdb", CHAINS, 2, 0.1, 5, rock, tied=CHAINS,
                       fixed={"A": [3]})
        check("and a partial hold is refused before any of it runs", "redesigns a held residue" in said)
        for level in cw.LIGANDMPNN_NOISE:
            result = real_model.design(rock / "c.pdb", ["A"], 1, 0.1, 3, rock, noise=level)
            check(f"the {level} A checkpoint loads and designs", result[0].extra["noise"] == level)
        membrane_run = real_model.design(rock / "c.pdb", ["A"], 4, 0.1, 5, rock, membrane=membrane)
        plain_run = real_model.design(rock / "c.pdb", ["A"], 4, 0.1, 5, rock)
        count = lambda runs: sum(c in "AILVFM" for parts, _ in runs for c in parts[0]) / len(runs)
        check("a bilayer pushes a sequence toward the aliphatics", count(membrane_run) > count(plain_run),
              f"{count(plain_run):.1f} -> {count(membrane_run):.1f} of {LENGTH['A']}")

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
