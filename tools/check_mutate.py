#!/usr/bin/env python3
"""Checks for proteincad/mutate.py: point mutation by side-chain swap on a fixed
backbone, the Python twin of web/src/core/mutate.js.

    python3 tools/check_mutate.py

Three halves.

The first measures the module against real crystal structures, not against its
own tables (tools/fixtures/rcsb: ubiquitin, calmodulin with four calciums, crambin
with hydrogens and alternate conformers, CI2, lysozyme, BPTI) -- the handedness of
the beta carbon, side chains rebuilt from their own measured chi angles, the
proline ring, the peptide bond that must never read as a clash -- the same kinds of
question tools/check_mutate.mjs asks of the JavaScript, because a port that agrees
with a wrong original is still wrong.

The second runs the TEXT round trip, `mutate_pdb_text`: records outside the
mutated residue come back byte for byte, ligands and ions stay, the new residue is
written in the file's own conventions and reads back, in PDB and in mmCIF.

The third runs the same files through web/src/core/mutate.js in node and asks for
the same answer (the chosen rotamer, atoms to 1e-3 A, clash counts, warnings in the
same words, the same refusals), key for key, the way tools/check_shift.py does for
shift.js. Needs node; without it that half is skipped and says so, loudly.

To prove a check can fail, point it at a mutated COPY of the module:

    CHECK_MUTATE_PY=/path/to/copy/of/mutate.py python3 tools/check_mutate.py

Every module and every import of it then comes from that copy.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))


def load_module():
    path = os.environ.get("CHECK_MUTATE_PY")
    if not path:
        from proteincad import mutate
        return mutate
    import proteincad  # noqa: F401  (the package the copy's relative imports resolve against)
    spec = importlib.util.spec_from_file_location("proteincad.mutate_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


M = load_module()

from proteincad import headless, mutations as B  # noqa: E402
from proteincad.structure import parse as basic_parse  # noqa: E402
import cif_text  # noqa: E402

passed = 0
failed = 0
failures: list = []


def check(label: str, condition, detail: str = "") -> bool:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
        return True
    failed += 1
    failures.append(label)
    print(f"  FAIL {label}" + (f"  ({detail})" if detail else ""))
    return False


def section(title: str) -> None:
    print(f"\n{title}")


IDS = ["1ubq", "1cll", "2ci2", "3lzt", "5pti", "1ejg"]
TEXTS = {i: (ROOT / "tools/fixtures/rcsb" / f"{i}.pdb").read_text() for i in IDS}
EXTRA = ROOT / "tools/fixtures/calmodulin-1cll.pdb"
if EXTRA.exists():
    TEXTS["calmodulin-1cll"] = EXTRA.read_text()
FIX = {i: M.read_structure(t, i) for i, t in TEXTS.items()}
KINDS = M.KIND_NAMES


def throws(fn):
    try:
        fn()
    except Exception as error:      # noqa: BLE001 - the point is to look at it
        return error
    return None


def refuses(fn, pattern: str) -> bool:
    import re
    e = throws(fn)
    return isinstance(e, M.MutateError) and re.search(pattern, str(e)) is not None


def is_standard(res) -> bool:
    return res.kind == M.PROTEIN and res.name in M.AMINO["three_to_one"]


def at(s, res, name):
    i = s.atom_in_residue(res, name)
    return None if i < 0 else [s.x[i], s.y[i], s.z[i]]


def dist3(a, b):
    return math.dist(a, b)


def angle3(a, b, c):
    u = [a[k] - b[k] for k in range(3)]
    v = [c[k] - b[k] for k in range(3)]
    return math.degrees(math.acos(sum(p * q for p, q in zip(u, v)) / (math.hypot(*u) * math.hypot(*v))))


def median(values):
    return statistics.median(values) if values else float("nan")


def quantile(values, p):
    b = sorted(values)
    return b[min(len(b) - 1, int(len(b) * p))]


# --------------------------------------------------------------------- text edits

def is_atom_line(line: str) -> bool:
    return line.startswith(("ATOM  ", "HETATM"))


def edit_atoms(text: str, fn) -> str:
    """Rewrite atom lines: `fn(line)` returns the new line, or None to drop it."""
    out = []
    for line in text.split("\n"):
        if is_atom_line(line):
            line = fn(line)
            if line is None:
                continue
        out.append(line)
    return "\n".join(out)


def seq_of(line: str) -> int:
    return int(line[22:26])


def with_insertion(text: str, seq: int, code: str) -> str:
    return edit_atoms(text, lambda l: l[:26] + code + l[27:] if l[21] == "A" and seq_of(l) == seq else l)


def with_resname(text: str, seq: int, name: str) -> str:
    return edit_atoms(text, lambda l: l[:17] + name + l[20:] if l.startswith("ATOM") and seq_of(l) == seq else l)


def without_atom(text: str, seq: int, atom: str) -> str:
    return edit_atoms(text, lambda l: None if l.startswith("ATOM") and seq_of(l) == seq
                      and l[12:16].strip() == atom else l)


def renumber_chain(text: str, chain: str) -> str:
    return edit_atoms(text, lambda l: l[:21] + chain + l[22:])


def dimer_of(text: str) -> str:
    atoms = "\n".join(l for l in text.split("\n") if l.startswith("ATOM"))
    return f"{atoms}\nTER\n{renumber_chain(atoms, 'B')}\nEND\n"


# ===========================================================================
def test_targets():
    section("The 20 amino acids and the targets people type")
    names = M.AMINO["names"]
    check("exactly 20 residues, each with a distinct one-letter and three-letter code",
          len(M.AMINO["list"]) == 20 and len({a["one"] for a in M.AMINO["list"]}) == 20
          and len({a["three"] for a in M.AMINO["list"]}) == 20)
    check("the one-letter alphabet is the standard ACDEFGHIKLMNPQRSTVWY",
          "".join(a["one"] for a in M.AMINO["list"]) == "ACDEFGHIKLMNPQRSTVWY")
    check("the lookup tables are proteincad.mutations' own, and agree with the page's list of 20",
          M.AMINO["three_to_one"] is not B.THREE_TO_ONE and M.AMINO["three_to_one"] == B.THREE_TO_ONE
          and M.AMINO["one_to_three"] == B.ONE_TO_THREE
          and all(M.AMINO["three_to_one"][a["three"]] == a["one"] and M.AMINO["one_to_three"][a["one"]] == a["three"]
                  for a in M.AMINO["list"]))
    check("every target reads as one letter, three letters, any case",
          all(M.amino_target(a["one"]) == a["three"] and M.amino_target(a["one"].lower()) == a["three"]
              and M.amino_target(a["three"]) == a["three"] and M.amino_target(a["three"].lower()) == a["three"]
              and M.amino_target(f" {a['three'][0]}{a['three'][1:].lower()} ") == a["three"]
              for a in M.AMINO["list"]))
    refusals = [("HID", "HID is not one of the 20"), ("HIE", "HIE is not one of the 20"),
                ("HIP", "HIP is not one of the 20"), ("MSE", "MSE is not one of the 20"),
                ("hie", "HIE is not one of the 20"), ("SEC", "SEC is not one of the 20"),
                ("*", "stop codon"), ("stop", "stop codon"), ("-", "deletion"), ("del", "deletion"),
                ("X", "unknown residue"), ("xaa", "unknown residue"),
                ("B", "not one of the 20"), ("J", "not one of the 20"), ("O", "not one of the 20"),
                ("U", "not one of the 20"), ("Z", "not one of the 20"), ("ALAA", "not one of the 20"),
                ("", "no target"), (None, "no target")]
    bad = [t for t, p in refusals if not refuses(lambda t=t: M.amino_target(t), p)]
    check("each non-target is refused by name, in a MutateError that says what it is",
          not bad, f"not refused as expected: {bad}" if bad else f"{len(refusals)} inputs")
    code = lambda t: getattr(throws(lambda: M.amino_target(t)), "code", None)  # noqa: E731
    check("a refusal carries the page's machine-readable code",
          code("HIE") == "not_standard" and code("*") == "stop" and code("X") == "unknown"
          and code("del") == "deletion" and code("") == "no_target")
    check("MutateError is a ValueError (the repo's other refusals are)",
          issubclass(M.MutateError, ValueError) and isinstance(throws(lambda: M.amino_target("HIE")), ValueError))
    check("the 20 residue types have the atoms the crystal structures use, and the page's chi quadruples",
          all(sorted(M.side_chain_names(t)) == sorted(
              {FIX[i].atom_name[k] for i in IDS for r in FIX[i].residues if r.name == t and is_standard(r)
               for k in range(r.start, r.end + 1)
               if FIX[i].atom_name[k] not in ("N", "CA", "C", "O", "OXT") and FIX[i].element[k] != 1})
              for t in names if any(r.name == t for i in IDS for r in FIX[i].residues if is_standard(r)))
          and all(M.chi_definitions(t) == M.CHI_ATOMS.get(t, []) for t in names))


# ===========================================================================
def test_grammar():
    section("Reading what somebody typed: parse_mutations_for")
    ubq = FIX["1ubq"]
    f45 = next(r for r in ubq.residues if r.seq == 45 and r.kind == M.PROTEIN)
    check("1UBQ residue 45 is phenylalanine (the site used below)", f45.name == "PHE")
    expect = {"chain": "A", "number": 45, "insertion": "", "residueIndex": f45.index, "from": "PHE", "to": "TRP"}

    def same(got):
        return len(got) == 1 and all(got[0][k] == v for k, v in expect.items())

    forms = [{"A-45": "TRP"}, {"A-45": "W"}, {"A-45": "trp"}, "A-45-TRP", "A-45-W", "A:F45W", "A:Phe45Trp",
             "A:F45trp", "F45W", "f45w", "Phe45Trp", ["A-45-TRP"], [{"A-45": "W"}], " A-45-TRP "]
    wrong = [f for f in forms if not same(M.parse_mutations_for(f, ubq))]
    check("the same change in fourteen spellings reads as the same one change",
          not wrong, f"differs: {wrong[:1]}" if wrong else f"{len(forms)} forms")
    k = M.parse_mutations_for("A-45-TRP", ubq)[0]
    check("a change carries chain, number, insertion, residueIndex, from, to, a label and a short name",
          k["label"] == "A-45" and k["name"] == "F45W" and k["fromOne"] == "F" and k["toOne"] == "W")
    two = M.parse_mutations_for("F45W, G47A", ubq)
    check("a comma-separated string, a list and a dictionary each give the changes in order",
          [c["number"] for c in two] == [45, 47]
          and [c["number"] for c in M.parse_mutations_for(["A-45-TRP", "A-47-ALA"], ubq)] == [45, 47]
          and [c["number"] for c in M.parse_mutations_for({"A-45": "W", "A-47": "A"}, ubq)] == [45, 47]
          and len(M.parse_mutations_for("A-45-TRP A:G47A", ubq)) == 2)

    # The Boltz-queue parser (proteincad.mutations) reads the same forms: they must not drift.
    chains = ["A"]
    drift = []
    for f in forms + ["F45W, G47A", ["A-45-TRP", "A-47-ALA"], {"A-45": "W", "A-47": "A"}, "A-45-TRP A:G47A"]:
        mine = [(c["chain"], c["number"], c["insertion"], c["to"]) for c in M.parse_mutations_for(f, ubq)]
        theirs = [(r["chain"], r["number"], r["insertion"], r["to"]) for r in B.parse_mutations(f, chains)]
        if mine != theirs:
            drift.append((f, mine, theirs))
    check("proteincad.mutations.parse_mutations reads every accepted spelling the same way (no drift)",
          not drift, str(drift[:1]) if drift else f"{len(forms) + 4} spellings")

    # Insertion codes, chains, refusals.
    withins = M.read_structure(with_insertion(TEXTS["1ubq"], 45, "A"), "ins")
    ins_res = next(r for r in withins.residues if r.seq == 45 and r.kind == M.PROTEIN)
    check("(setup) residue 45 now has insertion code A", ins_res.ins_code == "A")
    ins_forms = ["A-45A-TRP", "A:F45AW", "A:Phe45ATrp", "F45AW", {"A-45A": "W"}]
    bad = [f for f in ins_forms if not (lambda g: len(g) == 1 and g[0]["insertion"] == "A"
                                        and g[0]["residueIndex"] == ins_res.index and g[0]["label"] == "A-45A")(
        M.parse_mutations_for(f, withins))]
    check("an insertion code is read, in every spelling", not bad, str(bad[:1]) if bad else f"{len(ins_forms)} forms")
    check("and 45 without it is then a residue that is not there",
          refuses(lambda: M.parse_mutations_for("A-45-TRP", withins), "not found"))

    dimer = M.read_structure(dimer_of(TEXTS["1ubq"]), "dimer")
    check("(setup) a two-chain structure", len([c for c in dimer.chains if c.kind == M.PROTEIN]) == 2)
    check("a change with no chain is refused when there are two protein chains, and names them",
          refuses(lambda: M.parse_mutations_for("F45W", dimer), r"more than one protein chain \(A, B\)"))
    check("the same change with a chain is fine on the two-chain structure",
          M.parse_mutations_for("B:F45W", dimer)[0]["chain"] == "B"
          and M.parse_mutations_for("A-45-TRP", dimer)[0]["chain"] == "A")
    check("one protein chain plus waters under the same id still counts as one chain",
          len(M.parse_mutations_for("F45W", ubq)) == 1 and any(r.kind == M.WATER for r in ubq.residues))
    water_only = M.read_structure("\n".join(l for l in TEXTS["1ubq"].split("\n") if l.startswith("HETATM")), "w")
    check("a change with no chain is refused when there is no protein at all",
          refuses(lambda: M.parse_mutations_for("F45W", water_only), "no protein chain"))
    check("default_chain names the chain a bare change is read against",
          M.parse_mutations_for("F45W", dimer, default_chain="B")[0]["chain"] == "B")

    def msg(raw, s=ubq):
        e = throws(lambda: M.parse_mutations_for(raw, s))
        return str(e) if e else ""

    def code(raw, s=ubq):
        return getattr(throws(lambda: M.parse_mutations_for(raw, s)), "code", None)

    check("HIE, HID, HIP and MSE as a target: 'not one of the 20'",
          all(f"{t} is not one of the 20" in msg(f"A-45-{t}") for t in ("HIE", "HID", "HIP", "MSE")))
    check("a stop codon is refused as a stop codon", "stop codon" in msg("A-45-*") and "stop codon" in msg("F45*"))
    check("a deletion is refused as a deletion", "deletion" in msg("A-45-del") and "deletion" in msg("F45-"))
    check("X is refused as an unknown residue", "unknown residue" in msg("A-45-X") and "unknown residue" in msg("F45X"))
    wt = "that is already the wild-type residue"
    check("the wild-type residue as the target is refused: 'that is already the wild-type residue'",
          wt in msg("A-45-PHE") and wt in msg("F45F") and wt in msg({"A-45": "f"}))
    check("a stated wild type that is wrong is refused with the structure's residue and a hint about numbering",
          msg("A:L45W") == "A-45 is PHE in this structure, not LEU: numbering?"
          and msg("A:Leu45Trp") == "A-45 is PHE in this structure, not LEU: numbering?"
          and msg("L45W") == "A-45 is PHE in this structure, not LEU: numbering?")
    check("a residue that is not there is not found, and the message says what is",
          "residue A-999 not found in chain A (protein residues 1-76)" in msg("A-999-TRP")
          and "no chain B (chains: A)" in msg("B-45-TRP"))
    check("a water is not a protein residue", "A-77 is HOH, which is not a protein residue" in msg("A-77-ALA"))
    lyz = FIX["3lzt"]
    acetate = next(r for r in lyz.residues if r.name == "ACT")
    check("a ligand is not a protein residue",
          refuses(lambda: M.parse_mutations_for(f"A-{acetate.seq}-ALA", lyz),
                  r"ACT, which is not a protein residue \(ligand\)"))
    seleno = M.read_structure(with_resname(TEXTS["1ubq"], 45, "MSE"), "mse")
    check("a modified residue as the wild type is refused: it is not one of the 20",
          refuses(lambda: M.parse_mutations_for("A-45-ALA", seleno), r"MSE.*not one of the 20"))
    check("one position named twice is refused, whichever way it is named",
          refuses(lambda: M.parse_mutations_for("A-45-TRP,A-45-ALA", ubq), "A-45 is named twice")
          and refuses(lambda: M.parse_mutations_for("A-45-TRP A:F45A", ubq), "A-45 is named twice")
          and refuses(lambda: M.parse_mutations_for(["F45W", {"A-45": "A"}], ubq), "A-45 is named twice"))
    check("nothing at all, and text that is not a mutation, are refused",
          code("") == "empty" and code("hello") == "unreadable" and code({"x y": "W"}) == "unreadable"
          and code(["A-45"]) == "no_target")
    check("every refusal is a MutateError with a code",
          all(isinstance(e, M.MutateError) and e.code for e in
              (throws(lambda r=r: M.parse_mutations_for(r, ubq))
               for r in ("A-45-HIE", "A-45-*", "A-45-PHE", "A:L45W", "A-999-W", "A-77-W", "", "hello"))))
    check("chain ids are case-sensitive and a lower-case one is not silently turned into a capital",
          refuses(lambda: M.parse_mutations_for("a-45-TRP", ubq), "no chain a"))
    neg = M.read_structure(edit_atoms(TEXTS["1ubq"], lambda l: l[:22] + "  -3" + l[26:]
                                      if l.startswith("ATOM") and seq_of(l) == 3 else l), "neg")
    check("a negative residue number is read as one",
          M.parse_mutations_for("A--3-ALA", neg)[0]["number"] == -3
          and M.parse_mutations_for("A:I-3A", neg)[0]["from"] == "ILE")
    check("a structure that is not text or a PdbStructure is refused by name (proteincad.structure.Structure keeps "
          "no insertion codes or serials)",
          getattr(throws(lambda: M.parse_mutations_for("A-45-W", basic_parse(TEXTS["1ubq"]))), "code", None)
          == "bad_input")


# ===========================================================================
def test_geometry():
    section("Geometry: the tables, the construction, and what real structures say")
    ubq = FIX["1ubq"]
    names = M.AMINO["names"]
    # Chi as built against chi as measured on the structure that comes out.
    rows = []
    for t in names:
        need = len(M.chi_definitions(t))
        if not need or t == "PRO":
            continue
        target = [-60, 60, 180, -90][:need]
        if t == "ARG":
            target[3] = 90
        site = next(r for r in ubq.residues if is_standard(r) and r.name not in (t, "PRO") and r.seq > 20)
        out = M.mutate_structure(ubq, [{"residueIndex": site.index, "to": t, "from": site.name,
                                        "number": site.seq, "label": f"A-{site.seq}"}],
                                 chi=target, refine_range=0)
        m = out["structure"]
        measured = M.measure_chi(m, site.index)
        gap = max(abs(((v - target[k] + 540) % 360) - 180) for k, v in enumerate(measured))
        rows.append((t, gap))
    check("a side chain built at chi (-60, 60, 180...) is measured at the same chi on the structure that "
          "comes out, for every type with one", len(rows) == 17 and all(g < 0.2 for _, g in rows),
          f"{len(rows)} types, worst {max(g for _, g in rows):.3f} deg")

    # Ideal bonds and angles over the whole library (a few backbones).
    backbones = [ubq.residues[i] for i in (5, 12, 23, 33, 45, 58, 70)]
    worst_bond = worst_angle = 0.0
    where_bond = where_angle = ""
    built = 0
    import itertools
    for t in names:
        if t in ("GLY", "PRO"):
            continue
        g = M.ideal_geometry(t)
        for res in backbones:
            bb = {"N": at(ubq, res, "N"), "CA": at(ubq, res, "CA"), "C": at(ubq, res, "C")}
            for chis in itertools.product(*M.CHI_SETS[t]):
                b = M.build_side_chain(t, bb, list(chis))
                P = lambda n: b["W"][3 * b["names"].index(n):3 * b["names"].index(n) + 3]  # noqa: E731
                built += 1
                for a, c, length in g["bonds"]:
                    d = abs(dist3(P(a), P(c)) - length)
                    if d > worst_bond:
                        worst_bond, where_bond = d, f"{t} {a}-{c}"
                for a, c, e, deg in g["angles"]:
                    d = abs(angle3(P(a), P(c), P(e)) - deg)
                    if d > worst_angle:
                        worst_angle, where_angle = d, f"{t} {a}-{c}-{e}"
    check("every bond of every non-proline residue type, in every rotamer, is within 0.02 A of ideal",
          worst_bond <= 0.02, f"{built} side chains, worst {worst_bond:.4f} A at {where_bond}")
    check("every angle, in every rotamer, is within 2.5 degrees of ideal",
          worst_angle <= 2.5, f"worst {worst_angle:.2f} deg at {where_angle}")

    # CB handedness against every crystal CB.
    errs, mirror = [], []
    for i in IDS:
        s = FIX[i]
        for res in s.residues:
            if not is_standard(res) or res.name in ("GLY", "PRO"):
                continue
            N, CA, C, CB = (at(s, res, n) for n in ("N", "CA", "C", "CB"))
            if CB is None:
                continue
            b = M.build_side_chain(res.name, {"N": N, "CA": CA, "C": C}, [])
            k = b["names"].index("CB")
            mine = b["W"][3 * k:3 * k + 3]
            errs.append(dist3(mine, CB))
            u = [N[j] - CA[j] for j in range(3)]
            v = [C[j] - CA[j] for j in range(3)]
            nrm = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
            nl = math.hypot(*nrm)
            nrm = [x / nl for x in nrm]
            rel = [mine[j] - CA[j] for j in range(3)]
            dot = sum(rel[j] * nrm[j] for j in range(3))
            mirror.append(dist3([mine[j] - 2 * dot * nrm[j] for j in range(3)], CB))
    check("the beta carbon built from N, CA and C lands near the crystal one: median under 0.12 A, 90% under 0.25 A",
          len(errs) > 400 and median(errs) < 0.12 and quantile(errs, 0.9) < 0.25,
          f"{len(errs)} residues, median {median(errs):.3f} A, 90% {quantile(errs, 0.9):.3f} A")
    check("it is on the right side: the mirror image of it is far from the crystal one (median over 1 A)",
          median(mirror) > 1.0, f"mirror median {median(mirror):.2f} A against {median(errs):.2f} A")

    # Every complete side chain rebuilt from its own chi lands on the crystal atoms.
    swaps = {"ARG": [("NH1", "NH2")], "ASP": [("OD1", "OD2")], "GLU": [("OE1", "OE2")],
             "PHE": [("CD1", "CD2"), ("CE1", "CE2")], "TYR": [("CD1", "CD2"), ("CE1", "CE2")]}
    rmsd, by_type = [], {}
    for i in IDS:
        s = FIX[i]
        for res in s.residues:
            if not is_standard(res) or res.name in ("GLY", "ALA", "PRO"):
                continue
            side = M.side_chain_names(res.name)
            if any(s.atom_in_residue(res, n) < 0 for n in side):
                continue
            chi = M.measure_chi(s, res.index)
            if len(chi) < len(M.chi_definitions(res.name)):
                continue
            b = M.build_side_chain(res.name, {"N": at(s, res, "N"), "CA": at(s, res, "CA"), "C": at(s, res, "C")}, chi)

            def error(swap, b=b, res=res, s=s, side=side):
                total = 0.0
                for n in side:
                    key = n
                    if swap:
                        for p, q in swaps.get(res.name, []):
                            key = q if n == p else p if n == q else key
                    k = b["names"].index(n)
                    total += dist3(b["W"][3 * k:3 * k + 3], at(s, res, key)) ** 2
                return math.sqrt(total / len(side))

            e = min(error(False), error(True) if res.name in swaps else math.inf)
            rmsd.append(e)
            by_type.setdefault(res.name, []).append(e)
    check("every complete side chain, rebuilt from its own measured chi, lands on the crystal atoms: "
          "median RMSD under 0.3 A, 95% under 0.9 A",
          len(rmsd) > 350 and median(rmsd) < 0.3 and quantile(rmsd, 0.95) < 0.9,
          f"{len(rmsd)} side chains, median {median(rmsd):.2f} A, 95% {quantile(rmsd, 0.95):.2f} A")
    check("including the branched ones, whose second branch is a matter of chirality: Val, Ile, Thr, Leu each under 0.3 A",
          all(median(by_type[t]) < 0.3 for t in ("VAL", "ILE", "THR", "LEU")),
          ", ".join(f"{t} {median(by_type[t]):.2f}" for t in ("VAL", "ILE", "THR", "LEU")))

    # Proline.
    pros = [(i, res) for i in IDS for res in FIX[i].residues
            if res.kind == M.PROTEIN and res.name == "PRO"
            and all(FIX[i].atom_in_residue(res, n) >= 0 for n in ("CB", "CG", "CD"))]
    check("(setup) the fixtures have prolines to rebuild", len(pros) >= 15, f"{len(pros)}")
    ideal = M.ideal_geometry("PRO")
    bond_dev = angle_dev = 0.0
    closed = 0
    cd_err, cg_err, cb_err = [], [], []
    for i, res in pros:
        s = FIX[i]
        prev = s.residues[res.index - 1] if res.index else None
        bb = {"N": at(s, res, "N"), "CA": at(s, res, "CA"), "C": at(s, res, "C")}
        ring = M.build_proline(bb, {"CA": at(s, prev, "CA"), "C": at(s, prev, "C")} if prev and prev.link_next else None)
        closed += ring["open"] == 0
        P = lambda W, n: W[3 * ring["names"].index(n):3 * ring["names"].index(n) + 3]  # noqa: E731
        cd_err.append(dist3(P(ring["puckers"][0]["W"], "CD"), at(s, res, "CD")))
        cb_err.append(dist3(P(ring["puckers"][0]["W"], "CB"), at(s, res, "CB")))
        cg_err.append(min(dist3(P(p["W"], "CG"), at(s, res, "CG")) for p in ring["puckers"]))
        for p in ring["puckers"]:
            for a, c, length in ideal["bonds"]:
                bond_dev = max(bond_dev, abs(dist3(P(p["W"], a), P(p["W"], c)) - length))
        angle_dev = max(angle_dev, M.mutate_residue(s, res.index, "PRO")["ring"]["strain"])
    check("the proline ring closes on every native proline backbone", closed == len(pros), f"{closed}/{len(pros)}")
    check("every ring bond (CB-CG, CG-CD, CD-N) is within 0.02 A of ideal", bond_dev <= 0.02, f"worst {bond_dev:.4f} A")
    check("the least-strained pucker is within 12 degrees of ideal at every native site",
          angle_dev <= 12, f"worst ring-angle deviation {angle_dev:.1f} deg")
    check("CD, placed from the previous carbonyl, is within 0.4 A of the crystal CD (median under 0.15 A)",
          max(cd_err) < 0.4 and median(cd_err) < 0.15, f"median {median(cd_err):.2f}, max {max(cd_err):.2f} A")
    check("the proline beta carbon is within 0.35 A of the crystal one, median under 0.15 A",
          max(cb_err) < 0.35 and median(cb_err) < 0.15, f"median {median(cb_err):.2f}, max {max(cb_err):.2f} A")
    check("one of the two puckers puts CG within 0.6 A of the crystal CG (median under 0.35 A)",
          max(cg_err) < 0.6 and median(cg_err) < 0.35, f"median {median(cg_err):.2f}, max {max(cg_err):.2f} A")
    check("proline has no chi to ask for, and build_side_chain refuses it by name",
          refuses(lambda: M.mutate_residue(ubq, 44, "PRO", chi=[30, -30]), "no free chi")
          and refuses(lambda: M.build_side_chain("PRO", {"N": [0, 0, 0], "CA": [1.46, 0, 0], "C": [2, 1.4, 0]}, []),
                      "buildProline"))
    # where it fits and where it does not (phi against the proline range).
    phis = []
    for r in ubq.residues:
        if is_standard(r) and r.index > 0 and ubq.residues[r.index - 1].link_next and r.name != "PRO":
            phis.append((r, M._dihedral(ubq, ubq.residues[r.index - 1].c, r.n, r.ca, r.c)))
    inside = [(r, p) for r, p in phis if -100 <= p <= -40]
    outside = [(r, p) for r, p in phis if p < -100 or p > -40]
    pro_in = [M.mutate_residue(ubq, r.index, "PRO") for r, _ in inside]
    pro_out = [M.mutate_residue(ubq, r.index, "PRO") for r, _ in outside]
    check("proline at phi outside -100..-40 is warned (pro_phi) at every such residue; at phi inside it is not",
          len(inside) >= 15 and len(outside) >= 15
          and all("pro_phi" in r["flags"] for r in pro_out) and all("pro_phi" not in r["flags"] for r in pro_in),
          f"{len(inside)} in, {len(outside)} out")
    open_rows = [r for r in pro_out if "pro_ring_open" in r["flags"] or "pro_ring_strained" in r["flags"]]
    check("where proline cannot close at all the ring is reported open or strained, ranked worst, with a number",
          len(open_rows) >= 5 and all(r["score"] > 0.2 for r in open_rows), f"{len(open_rows)} open or strained")
    opens = [r for r in pro_out if r["ring"]["closes"] is False]
    shut = [r for r in pro_in + pro_out if r["ring"]["closes"]]
    check("a proline ring that cannot close reports chi2 as null (CB, CG and CD are collinear: there is no angle), "
          "chi1 as a number; a ring that closes reports both as numbers",
          len(opens) >= 1 and all(len(r["rotamer"]["chi"]) == 2 and r["rotamer"]["chi"][1] is None
                                  and isinstance(r["rotamer"]["chi"][0], float) for r in opens)
          and len(shut) >= 5 and all(isinstance(v, float) for r in shut for v in r["rotamer"]["chi"]),
          f"{len(opens)} open rings, {len(shut)} closed")
    check("proline at the first residue of a chain has no phi to check, and says so rather than guessing",
          "pro_no_phi" in M.mutate_residue(ubq, 0, "PRO")["flags"])
    gly = [M.mutate_residue(ubq, r.index, "GLY") for r in ubq.residues
           if is_standard(r) and r.name not in ("GLY", "ALA")]
    check("every residue to glycine: just the backbone, nothing built, nothing to clash",
          all([a["name"] for a in g["atoms"]] == ["N", "CA", "C", "O"] and g["clash_count"] == 0
              and g["rotamer"]["chi"] == [] and g["rotamer"]["label"] == "none" for g in gly)
          and all("to_gly" in g["flags"] for g in gly))
    check("every residue to alanine: the backbone and a beta carbon, with no chi",
          all([a["name"] for a in M.mutate_residue(ubq, r.index, "ALA")["atoms"]] == ["N", "CA", "C", "O", "CB"]
              for r in ubq.residues if is_standard(r) and r.name not in ("GLY", "ALA")))


# ===========================================================================
ACROSS_PREV = {"C": ["N", "CA", "CB", "C"], "O": ["N", "CA"], "CA": ["N", "CA"], "N": ["N"], "CB": ["N"]}
ACROSS_NEXT = {"N": ["C", "CA", "O", "CB", "N"], "CA": ["C", "CA", "O"], "C": ["C"], "CB": ["C"]}


def test_exclusion():
    section("Clash accounting: the peptide bond, ions, waters, hydrogens")
    # Built side chains: atoms within three bonds across the peptide bond, listed by hand
    # from the covalent structure (the structure that comes out cannot supply an
    # independent bond graph: two atoms 1.8 A apart would be perceived as bonded).
    would_be = reported = swaps = clashes = 0
    for i, to in (("1ubq", "TRP"), ("1cll", "ARG"), ("2ci2", "LEU"), ("3lzt", "PHE"), ("5pti", "LYS"),
                  ("1ejg", "MET")):
        s = FIX[i]
        picks = [r for r in s.residues if is_standard(r) and r.name not in (to, "PRO")
                 and r.index > 0 and s.residues[r.index - 1].link_next and r.link_next
                 and r.index + 1 < len(s.residues) and s.residues[r.index + 1].name != "PRO"
                 and s.residues[r.index - 1].name != "PRO"][::5]
        for res in picks:
            out = M.mutate_structure(s, [{"residueIndex": res.index, "to": to, "from": res.name,
                                          "number": res.seq, "label": "x"}])
            m = out["structure"]
            mine = m.residues[res.index]
            swaps += 1
            for table, other in ((ACROSS_PREV, m.residues[res.index - 1]), (ACROSS_NEXT, m.residues[res.index + 1])):
                for theirs, ours in table.items():
                    j = m.atom_in_residue(other, theirs)
                    if j < 0:
                        continue
                    for name in ours:
                        a = m.atom_in_residue(mine, name)
                        if a < 0:
                            continue
                        d = math.dist((m.x[a], m.y[a], m.z[a]), (m.x[j], m.y[j], m.z[j]))
                        polar = m.element[a] in (7, 8) and m.element[j] in (7, 8)
                        if d < (2.5 if polar else M.VDW_RADII[m.element[a]] + M.VDW_RADII[m.element[j]] - 0.4):
                            would_be += 1
            for c in out["results"][0]["clashes"]:
                clashes += 1
                o = c["other"]
                if o["number"] == res.seq:
                    continue
                prev_res, next_res = m.residues[res.index - 1], m.residues[res.index + 1]
                is_prev = o["number"] == prev_res.seq
                is_next = o["number"] == next_res.seq
                if is_prev and c["atom"] in ACROSS_PREV.get(o["atom"], []):
                    reported += 1
                if is_next and not is_prev and c["atom"] in ACROSS_NEXT.get(o["atom"], []):
                    reported += 1
    check("(setup) in built side chains there ARE atoms within three bonds across the peptide bond closer than "
          "their contact distance", would_be > 20, f"{would_be} such pairs over {swaps} swaps")
    check("and no clash is ever reported between any such pair",
          reported == 0 and swaps > 40 and clashes > 20,
          f"{swaps} swaps, {clashes} clashes reported, {reported} across the peptide bond within three bonds")

    # Deposited side chains, by an independent bond graph (covalent radii + 0.45).
    would, rep, sites = 0, 0, 0
    for i in IDS:
        s = FIX[i]
        for res in s.residues:
            if not is_standard(res):
                continue
            near = [r for r in (s.residues[res.index - 1] if res.index else None,
                                s.residues[res.index + 1] if res.index + 1 < len(s.residues) else None)
                    if r and r.kind == M.PROTEIN and r.chain_index == res.chain_index]
            side = [k for k in range(res.start, res.end + 1)
                    if s.atom_name[k] not in ("N", "CA", "C", "O", "OXT") and s.element[k] != 1]
            sites += 1
            dep = M.score_deposited(s, res.index)
            reported_pairs = {(c["atom"], c["other"]["chain"], c["other"]["number"], c["other"]["atom"])
                              for c in dep["clashes"]}
            for a in side:
                reach = _within(s, a, 3)
                for other in near:
                    for j in range(other.start, other.end + 1):
                        if j not in reach or s.element[j] == 1:
                            continue
                        d = math.dist((s.x[a], s.y[a], s.z[a]), (s.x[j], s.y[j], s.z[j]))
                        polar = s.element[a] in (7, 8) and s.element[j] in (7, 8)
                        if d < (2.5 if polar else M.VDW_RADII[s.element[a]] + M.VDW_RADII[s.element[j]] - 0.4):
                            would += 1
                            if (s.atom_name[a], s.chains[other.chain_index].id, other.seq, s.atom_name[j]) in reported_pairs:
                                rep += 1
    check("(setup) across the peptide bond in the DEPOSITED structures there are pairs three bonds apart or fewer "
          "that are closer than their contact distance", would > 20, f"{would} pairs over {sites} residues")
    check("and none of them is ever reported as a clash", rep == 0, f"{rep} reported")

    # Calcium is not an obstacle.
    cll = FIX["1cll"]
    coordinating = [r for r in cll.residues if is_standard(r)
                    and any(l["type"] == "metal" for l in M.prepare_site(cll, r.index).links)]
    check("(setup) calmodulin has residues that coordinate calcium", len(coordinating) >= 8, f"{len(coordinating)}")
    ca_clashes = lambda **o: sum(  # noqa: E731
        1 for r in coordinating for c in M.score_deposited(cll, r.index, **o)["clashes"] if c["other"]["name"] == "CA")
    swap_ca = lambda **o: sum(  # noqa: E731
        1 for r in coordinating for to in ("ASP", "GLU", "ASN", "GLN", "SER") if to != r.name
        for c in M.mutate_residue(cll, r.index, to, **o)["clashes"] if c["other"]["name"] == "CA")
    check("a calcium at coordination distance is not a clash, for any of them", ca_clashes() == 0,
          f"{ca_clashes()} clashes with calcium")
    check("a new side chain placed at the same calcium (Asp, Glu, Asn, Gln, Ser) is not clashing with it either",
          swap_ca() == 0, f"{swap_ca()} clashes with calcium")
    check("(sensitivity) the same swaps DO clash with it if the ion is given a full van der Waals radius",
          swap_ca(ion_radius=1.7) >= 4, f"{swap_ca(ion_radius=1.7)} clashes")
    check("swapping a coordinating residue says so (metal_site), and puts the same residue back without saying it",
          "metal_site" in M.mutate_residue(cll, coordinating[0].index, "ALA")["flags"]
          and "metal_site" not in M.mutate_residue(cll, coordinating[0].index, coordinating[0].name)["flags"])

    # Disulfides.
    cys = [(i, r) for i in IDS for r in FIX[i].residues if r.name == "CYS" and r.kind == M.PROTEIN]
    bridged = [(i, r) for i, r in cys if any(l["type"] == "disulfide" for l in M.prepare_site(FIX[i], r.index).links)]
    check("(setup) the fixtures have disulfide-bonded cysteines (BPTI has three bridges)", len(bridged) >= 6,
          f"{len(bridged)}")
    check("a disulfide-bonded cysteine put back has no clash with its partner",
          all(not (c["atom"] == "SG" and c["other"]["name"] == "CYS")
              for i, r in bridged for c in M.mutate_residue(FIX[i], r.index, "CYS")["clashes"]))
    check("and the same cysteine turned into serine is told it loses its disulfide",
          all("disulfide" in M.mutate_residue(FIX[i], r.index, "SER")["flags"] for i, r in bridged))

    # Waters, placeholders, hydrogens, ligands.
    bpti = FIX["5pti"]
    unx = next((r for r in bpti.residues if r.name == "UNX"), None)
    y23 = next(r for r in bpti.residues if r.seq == 23 and r.kind == M.PROTEIN)
    check("an 'unknown atom' placeholder (UNX in 5PTI, 2.3 A from a tyrosine ring) is not an obstacle",
          unx is not None and all(c["other"]["name"] != "UNX" for c in M.score_deposited(bpti, y23.index)["clashes"]))
    crambin = FIX["1ejg"]
    thr = next(r for r in crambin.residues if is_standard(r) and r.name == "THR")
    ser = M.mutate_residue(crambin, thr.index, "SER")
    check("hydrogens: the residue's own are dropped and it says so; neighbours' are ignored",
          "hydrogens_dropped" in ser["flags"] and all(a["element"] != "H" for a in ser["atoms"]))
    lys = FIX["3lzt"]
    near_ligand = [r for r in lys.residues if is_standard(r) and M.prepare_site(lys, r.index).ligands]
    check("a residue touching a ligand (acetate, nitrate) is warned that the swap changes that contact",
          near_ligand and "ligand_contact" in M.mutate_residue(lys, near_ligand[0].index, "ALA")["flags"]
          and any(k in " ".join(M.mutate_residue(lys, near_ligand[0].index, "ALA")["warnings"]) for k in ("ACT", "NO3")),
          f"{len(near_ligand)} residues in contact")
    check("waters are never counted as clashes",
          all(c["other"]["name"] not in ("HOH", "DOD")
              for i in IDS for r in [x for x in FIX[i].residues if is_standard(x)][:30]
              for c in M.mutate_residue(FIX[i], r.index, "TRP" if r.name != "TRP" else "ALA")["clashes"]))
    check("putting the wild type back is allowed (it is how the library is measured) and is flagged",
          "same_as_native" in M.mutate_residue(FIX["1ubq"], 44, "PHE")["flags"])


def _within(s, start, limit):
    """Atoms within `limit` bonds of `start` by covalent radii + 0.45 over the whole structure."""
    cache = getattr(_within, "graphs", None)
    if cache is None:
        cache = _within.graphs = {}
    graph = cache.get(id(s))
    if graph is None:
        graph = cache[id(s)] = {}
        cells = {}
        for k in range(s.atom_count):
            cells.setdefault((int(s.x[k] // 3), int(s.y[k] // 3), int(s.z[k] // 3)), []).append(k)
        for a in range(s.atom_count):
            ca = (int(s.x[a] // 3), int(s.y[a] // 3), int(s.z[a] // 3))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for b in cells.get((ca[0] + dx, ca[1] + dy, ca[2] + dz), []):
                            if b <= a:
                                continue
                            cut = M.COVALENT_RADII[s.element[a]] + M.COVALENT_RADII[s.element[b]] + 0.45
                            d2 = (s.x[a] - s.x[b]) ** 2 + (s.y[a] - s.y[b]) ** 2 + (s.z[a] - s.z[b]) ** 2
                            if 0.16 <= d2 <= cut * cut:
                                graph.setdefault(a, []).append(b)
                                graph.setdefault(b, []).append(a)
    seen = {start: 0}
    front = [start]
    for step in range(1, limit + 1):
        nxt = []
        for u in front:
            for v in graph.get(u, []):
                if v not in seen:
                    seen[v] = step
                    nxt.append(v)
        front = nxt
    return seen


# ===========================================================================
def well_ordered(s):
    cas = [s.b_factor[r.ca] for r in s.residues if r.kind == M.PROTEIN and r.ca >= 0]
    med = median(cas)
    out = []
    for res in s.residues:
        if not is_standard(res) or res.name in ("GLY", "ALA", "PRO"):
            continue
        side = M.side_chain_names(res.name)
        if any(s.atom_in_residue(res, n) < 0 for n in side):
            continue
        if any(s.alt_loc[k] for k in range(res.start, res.end + 1)):
            continue
        if statistics.mean(s.b_factor[s.atom_in_residue(res, n)] for n in side) > med:
            continue
        out.append(res)
    return out


def test_recovery():
    section("Rotamer recovery: put each well-ordered native side chain back (X -> X)")
    n = c1 = n2 = c12 = free = deposited_free = 0
    scores = []
    for i in IDS:
        s = FIX[i]
        for res in well_ordered(s):
            native = M.measure_chi(s, res.index)
            site = M.prepare_site(s, res.index)
            r = M.mutate_residue(s, res.index, res.name, site=site)
            dep = M.score_deposited(s, res.index, site=site)
            n += 1
            ok1 = M.chi_difference(res.name, 0, native[0], r["rotamer"]["chi"][0]) < 40
            c1 += ok1
            if len(native) >= 2:
                n2 += 1
                c12 += ok1 and M.chi_difference(res.name, 1, native[1], r["rotamer"]["chi"][1]) < 40
            free += r["clash_count"] == 0
            deposited_free += dep["clash_count"] == 0
            scores.append((r["score"], dep["score"]))
    check("there are enough well-ordered residues to measure on", n >= 100, f"{n}")
    print(f"       measured: chi1 {100 * c1 / n:.0f}%, chi1+chi2 {100 * c12 / n2:.0f}% (within 40 degrees of the crystal)")
    check("chi1 within 40 degrees of the crystal for at least 78% of put-back side chains", c1 / n >= 0.78, f"{c1}/{n}")
    check("chi1 and chi2 both within 40 degrees for at least 50%", c12 / n2 >= 0.5, f"{c12}/{n2}")
    check("at least 80% of put-back residues are clash-free, and nearly all deposited ones are (85%)",
          free / n >= 0.8 and deposited_free / n >= 0.85, f"{free}/{n} rebuilt, {deposited_free}/{n} deposited")
    check("a native residue put back scores no worse than the deposited one (within 0.1) for at least 95%",
          sum(1 for a, b in scores if a <= b + 0.1) / n >= 0.95)
    check("the library is staggered: with the polish off every sp3 chi is exactly -60, 60 or 180",
          all(v in (-60, 60, 180)
              for i in IDS for res in well_ordered(FIX[i])[:8] if res.name in ("LEU", "ILE", "MET", "LYS", "VAL", "THR", "SER", "CYS")
              for v in M.mutate_residue(FIX[i], res.index, res.name, refine_range=0)["rotamer"]["chi"]))
    check("the polish moves a chi by at most refine_range (20 degrees) from the staggered value it started at",
          all(any(abs(((v - c + 540) % 360) - 180) <= 20.01 for c in M.CHI_SETS[res.name][k])
              for i in IDS[:3] for res in well_ordered(FIX[i])[:20]
              for k, v in enumerate(M.mutate_residue(FIX[i], res.index, res.name)["rotamer"]["chi"])))

    ubq = FIX["1ubq"]
    core = next(r for r in ubq.residues if r.seq == 43)
    rows = M.scan_residue(ubq, core.index)
    row = {r["to"]: r for r in rows}
    check("a leucine: glycine and alanine fit, tryptophan and tyrosine do not",
          row["GLY"]["clash_count"] == 0 and row["ALA"]["clash_count"] == 0
          and row["TRP"]["clash_count"] >= 3 and row["TYR"]["clash_count"] >= 3
          and row["TRP"]["score"] > row["ALA"]["score"] + 1)
    check("a scan has 19 distinct alternatives, none the wild type, best first",
          len(rows) == 19 and len({r["to"] for r in rows}) == 19 and all(r["to"] != "LEU" for r in rows)
          and all(rows[k]["score"] >= rows[k - 1]["score"] for k in range(1, 19)))
    check("scanning does not change what a single swap says (same score, same rotamer)",
          all((lambda one: one["score"] == row[to]["score"] and one["clash_count"] == row[to]["clash_count"]
               and one["rotamer"] == row[to]["rotamer"])(M.mutate_residue(ubq, core.index, to))
              for to in ("TRP", "ALA", "ARG", "PRO", "ILE")))
    rep = M.scan_report(ubq, core.index)
    check("scan_report gives the residue, the alternatives, every threshold and the caveat",
          rep["residue"]["name"] == "LEU" and len(rep["alternatives"]) == 19 and rep["thresholds"]["slack"] == 0.4
          and "MODEL" in rep["caveat"] and rep["caveat"] == M.MODEL_CAVEAT)


# ===========================================================================
def test_one_swap():
    section("One swap: what comes back, and what it refuses")
    ubq = FIX["1ubq"]
    f45 = next(r for r in ubq.residues if r.seq == 45)
    r = M.mutate_residue(ubq, f45.index, "W")
    check("the result has the atoms, rotamer, score, clashes, contacts, warnings and caveat the interface promises",
          isinstance(r["atoms"], list) and isinstance(r["rotamer"]["chi"], list) and isinstance(r["rotamer"]["index"], int)
          and isinstance(r["rotamer"]["label"], str) and isinstance(r["score"], float) and isinstance(r["clashes"], list)
          and isinstance(r["contacts"]["lost"], list) and isinstance(r["warnings"], list) and isinstance(r["caveat"], str)
          and r["from"] == "PHE" and r["to"] == "TRP" and "ring" not in r)
    check("the atoms are the original N, CA, C, O (same coordinates) followed by the new side chain in PDB order",
          [a["name"] for a in r["atoms"]] == "N CA C O CB CG CD1 CD2 NE1 CE2 CE3 CZ2 CZ3 CH2".split()
          and all(abs(r["atoms"][k][c] - at(ubq, f45, n)[j]) < 0.0006
                  for k, n in enumerate(("N", "CA", "C", "O")) for j, c in enumerate("xyz"))
          and all(a["element"] in "NCOS" for a in r["atoms"]))
    check("every threshold is echoed, defaults included, with which were given, and the note says they are conventions",
          all(k in r["thresholds"] for k in M.MUTATE_DEFAULTS) and r["thresholds"]["given"] == []
          and "CONVENTIONS" in r["thresholds"]["note"]
          and M.mutate_residue(ubq, f45.index, "W", slack=0.6)["thresholds"]["given"] == ["slack"]
          and M.mutate_residue(ubq, f45.index, "W", slack=0.6)["thresholds"]["slack"] == 0.6)
    check("a looser overlap rule finds fewer clashes, a tighter one more: the threshold is what is applied",
          M.mutate_residue(ubq, f45.index, "W", slack=1.0)["clash_count"] <= r["clash_count"]
          <= M.mutate_residue(ubq, f45.index, "W", slack=0.0)["clash_count"])
    import re
    forbidden = re.compile(r"\b(verified|validated|validation|confirmed|proven|predicted structure|accurate)\b", re.I)
    strings = []
    for to in M.AMINO["names"]:
        for i in ("1ubq", "3lzt", "1cll"):
            s = FIX[i]
            for res in [x for x in s.residues if is_standard(x)][::7]:
                if to == res.name:
                    continue
                out = M.mutate_residue(s, res.index, to)
                strings += [out["caveat"], out["thresholds"]["note"], *out["warnings"]]
    check("nothing it says about a swap claims to be verified, validated or accurate; the caveat says MODEL and "
          "not a prediction",
          len(strings) > 500 and not any(forbidden.search(t) for t in strings) and "MODEL" in r["caveat"]
          and "not a prediction" in r["caveat"] and "folding, stability, binding or function" in r["caveat"],
          f"{len(strings)} strings read")
    check("the same input gives the same output, byte for byte",
          json.dumps(M.mutate_residue(ubq, f45.index, "W")) == json.dumps(M.mutate_residue(ubq, f45.index, "W")))
    q = M.mutate_residue(ubq, f45.index, "LEU", chi=[-60, 180])
    check("a specific rotamer can be asked for (chi), and comes back as asked",
          q["rotamer"]["chi"] == [-60, 180] and q["rotamer"]["index"] == -1
          and refuses(lambda: M.mutate_residue(ubq, f45.index, "LEU", chi=[-60]), "2 chi angle"))
    text = TEXTS["1ubq"]
    for name in ("N", "CA", "C"):
        cut = M.read_structure(without_atom(text, 45, name), "cut")
        res = next(x for x in cut.residues if x.seq == 45)
        e = throws(lambda cut=cut, res=res: M.mutate_residue(cut, res.index, "TRP"))
        check(f"a residue with no {name} is refused by name: a side chain cannot be placed without it",
              isinstance(e, M.MutateError) and e.code == "missing_backbone"
              and re.search(rf"missing backbone atom.* {name}\b", str(e)) is not None)
    seleno = M.read_structure(with_resname(text, 45, "MSE"), "mse")
    check("a modified residue is refused by name: not one of the 20",
          refuses(lambda: M.mutate_residue(seleno, next(x for x in seleno.residues if x.seq == 45).index, "ALA"),
                  r"MSE.*not one of the 20"))
    water = next(x for x in ubq.residues if x.kind == M.WATER)
    check("a water is refused as not a protein residue",
          refuses(lambda: M.mutate_residue(ubq, water.index, "ALA"), "not a protein residue"))
    check("a residue index that is not there is refused, and so is a negative one (which would wrap)",
          refuses(lambda: M.mutate_residue(ubq, 9999, "ALA"), "no residue with index")
          and refuses(lambda: M.mutate_residue(ubq, -1, "ALA"), "no residue with index"))
    check("a target that is not one of the 20 is refused here as well, not only in the parser",
          refuses(lambda: M.mutate_residue(ubq, f45.index, "HIE"), "HIE is not one of the 20")
          and refuses(lambda: M.mutate_residue(ubq, f45.index, "*"), "stop codon"))
    q = M.mutate_residue(ubq, next(x for x in ubq.residues if x.seq == 43).index, "TYR")
    check("a swap that leaves a deep overlap says so, in a warning, with the atom it overlaps",
          "residual_overlap" in q["flags"] and q["worst_overlap"] > 1.0
          and re.search(r"overlaps .* by [\d.]+ A", " ".join(q["warnings"])) is not None)

    section("A new structure: mutate_structure")
    for i, spec in (("1ubq", "F45W"), ("3lzt", "K13A, N19D"), ("5pti", "Y23F"), ("1cll", "D20N"), ("1ubq", "P19A"),
                    ("1ejg", "T2A")):
        s = FIX[i]
        snapshot = (list(s.x), list(s.y), list(s.z), list(s.atom_name), [(x.name, x.seq, x.ins_code) for x in s.residues],
                    s.atom_count)
        changes = M.parse_mutations_for(spec, s)
        out = M.mutate_structure(s, changes)
        m = out["structure"]
        check(f"{i} {spec}: the input structure is untouched, and the result is a new object",
              snapshot == (list(s.x), list(s.y), list(s.z), list(s.atom_name),
                           [(x.name, x.seq, x.ins_code) for x in s.residues], s.atom_count) and m is not s)
        before, after = M.sequence_of(s), M.sequence_of(m)
        differs = [k for k in range(len(before)) if before[k] != after[k]]
        protein = [x for x in s.residues if x.kind == M.PROTEIN]
        check(f"{i} {spec}: the sequence differs at exactly the changed positions, and by exactly the changes",
              len(differs) == len(changes) and all(
                  any(c["residueIndex"] == protein[k].index and before[k] == c["fromOne"] and after[k] == c["toOne"]
                      for c in changes) for k in differs))
        changed = {c["residueIndex"] for c in changes}
        same_rest = len(m.residues) == len(s.residues)
        for k, a in enumerate(s.residues):
            if not same_rest:
                break
            b = m.residues[k]
            if (a.seq, a.ins_code, a.kind, a.chain_id, a.hetero) != (b.seq, b.ins_code, b.kind, b.chain_id, b.hetero):
                same_rest = False
            if k in changed:
                continue
            if a.name != b.name or a.end - a.start != b.end - b.start:
                same_rest = False
                break
            for j in range(a.end - a.start + 1):
                p, q_ = a.start + j, b.start + j
                if (s.x[p], s.y[p], s.z[p], s.atom_name[p], s.element[p], s.b_factor[p], s.occupancy[p],
                        s.alt_loc[p], s.serial[p]) != (m.x[q_], m.y[q_], m.z[q_], m.atom_name[q_], m.element[q_],
                                                       m.b_factor[q_], m.occupancy[q_], m.alt_loc[q_], m.serial[q_]):
                    same_rest = False
        check(f"{i} {spec}: every other residue, ligand and water keeps its name, numbering, atoms and coordinates bit for bit",
              same_rest)
        old2new, new2old = out["mapping"]["atomOldToNew"], out["mapping"]["atomNewToOld"]
        ok = len(out["mapping"]["changed"]) == len(changes)
        for p in range(s.atom_count):
            q_ = old2new[p]
            if q_ >= 0 and (m.atom_name[q_] != s.atom_name[p] or new2old[q_] != p):
                ok = False
        for c in out["mapping"]["changed"]:
            ok = ok and all(old2new[p] == -1 for p in c["removed"]) and all(new2old[q_] == -1 for q_ in c["added"])
        check(f"{i} {spec}: the mapping sends every unchanged atom to itself and every kept backbone atom to the same name", ok)
    w = M.mutate_structure(ubq, "F45W")
    check("the new structure says what it is: a name, its mutations, and the structure it came from",
          "F45W" in w["structure"].name and len(w["structure"].mutations) == 1
          and w["structure"].mutations[0]["name"] == "F45W" and w["structure"].parent_id == ubq.id
          and w["structure"].id != ubq.id and "MODEL" in w["caveat"])
    two = M.mutate_structure(ubq, "I44W, F45W")
    res45 = next(x for x in two["structure"].residues if x.seq == 45)
    again = M.score_deposited(two["structure"], res45.index)
    check("raw text is parsed for you; two changes at neighbouring positions are applied one after the other",
          len(two["results"]) == 2 and again["clash_count"] == two["results"][1]["clash_count"]
          and abs(again["score"] - two["results"][1]["score"]) < 0.002)
    check("the same position twice, and a change to something that is not there, are refused by mutate_structure too",
          refuses(lambda: M.mutate_structure(ubq, "F45W, F45A"), "named twice")
          and refuses(lambda: M.mutate_structure(ubq, "A-45-HIE"), "not one of the 20")
          and refuses(lambda: M.mutate_structure(ubq, [{"residueIndex": 44, "to": "TRP", "label": "x"},
                                                        {"residueIndex": 44, "to": "ALA", "label": "x"}]), "twice"))
    reflect = M.mutate_structure(ubq, "F45W")["structure"]
    seq = M.sequence_of(M.mutate_structure(reflect, "A-30-ALA")["structure"])
    check("mutating a mutant again works and keeps the first change (chains of edits)",
          seq[44] == "W" and seq[29] == "A" and M.sequence_of(ubq)[29] != "A")
    check("a change may name its target in one letter or three, in the objects mutate_structure is given",
          M.mutate_structure(ubq, [{"residueIndex": f45.index, "to": "w"}])["structure"].residues[f45.index].name == "TRP"
          and M.mutate_structure(ubq, [{"residueIndex": f45.index, "to": "Trp"}])["structure"].residues[f45.index].name == "TRP")


# ===========================================================================
def side_by_side(old: str, new: str, result_atoms: dict, label: str, ligands: bool = True):
    """The record-level facts about one text round trip. `result_atoms` maps a
    residue key (chain, seq, ins) to its result's atoms."""
    old_lines, new_lines = old.split("\n"), new.split("\n")

    def key(line):
        return (line[21], int(line[22:26]), line[26].strip())

    def outside(lines):
        return [l for l in lines if not (is_atom_line(l) and len(l) >= 54 and key(l) in result_atoms)
                and not (l[:6] in ("ANISOU", "SIGATM", "SIGUIJ") and len(l) >= 27 and key(l) in result_atoms)]

    untouched = outside(old_lines) == outside(new_lines)
    problems = []
    for k, atoms in result_atoms.items():
        got = [l for l in new_lines if is_atom_line(l) and len(l) >= 54 and key(l) == k]
        want_names = [a["name"] for a in atoms]
        if [l[12:16].strip() for l in got] != want_names:
            problems.append(f"{k}: atoms {[l[12:16].strip() for l in got]} != {want_names}")
            continue
        for l, a in zip(got, atoms):
            if (float(l[30:38]), float(l[38:46]), float(l[46:54])) != (a["x"], a["y"], a["z"]):
                problems.append(f"{k} {a['name']}: coordinates differ")
    return untouched, problems


def result_atoms_by_key(structure, results):
    out = {}
    for r in results:
        res = structure.residues[r["residueIndex"]]
        out[(res.chain_id[:1], res.seq, res.ins_code.strip())] = r["atoms"]
    return out


def test_round_trip():
    section("Text in, text out: mutate_pdb_text")
    ubq_text = TEXTS["1ubq"]
    new_text, results = M.mutate_pdb_text(ubq_text, "F45W")
    s_old = M.read_structure(ubq_text, "old")
    keyed = result_atoms_by_key(s_old, results)
    untouched, problems = side_by_side(ubq_text, new_text, keyed, "1ubq F45W")
    check("1ubq F45W: every record outside the mutated residue comes back byte for byte (waters included)", untouched)
    check("1ubq F45W: the new residue's records are N CA C O and the tryptophan side chain, at the result's coordinates",
          not problems, "; ".join(problems[:2]))
    new_struct = M.read_structure(new_text, "new")
    res45 = next(r for r in new_struct.residues if r.seq == 45 and r.kind == M.PROTEIN)
    check("it reads back with the repo's own reader: residue 45 is TRP, nothing else changed name, atom count as expected",
          res45.name == "TRP" and len(new_struct.residues) == len(s_old.residues)
          and sum(1 for a, b in zip(s_old.residues, new_struct.residues) if a.name != b.name) == 1
          and new_struct.atom_count == s_old.atom_count - (s_old.residues[res45.index].end - s_old.residues[res45.index].start + 1)
          + len(results[0]["atoms"]))
    basic = basic_parse(new_text, "basic")
    old_basic = basic_parse(ubq_text, "basic")
    check("and with proteincad.structure.parse: the same residues, 45 now TRP, the waters still waters",
          len(basic.residues) == len(old_basic.residues)
          and [r.name for r in basic.residues if r.seq == 45 and r.kind == "protein"] == ["TRP"]
          and sum(r.kind == "water" for r in basic.residues) == sum(r.kind == "water" for r in old_basic.residues))
    expected = M.mutate_structure(s_old, "F45W")["structure"]
    check("the text agrees with mutate_structure: same sequence, same atoms in the same order, coordinates to 1e-3 A",
          M.sequence_of(new_struct) == M.sequence_of(expected) and new_struct.atom_count == expected.atom_count
          and all(a == b for a, b in zip(new_struct.atom_name, expected.atom_name))
          and max(abs(new_struct.x[k] - expected.x[k]) + abs(new_struct.y[k] - expected.y[k])
                  + abs(new_struct.z[k] - expected.z[k]) for k in range(expected.atom_count)) < 1e-3)
    serials = [int(l[6:11]) for l in new_text.split("\n") if is_atom_line(l)]
    check("serial numbers are not reused: new atoms continue past the largest in the file",
          len(serials) == len(set(serials)))
    ca_line = next(l for l in new_text.split("\n") if is_atom_line(l) and l[21] == "A" and seq_of(l) == 45
                   and l[12:16].strip() == "CA")
    old_ca = next(l for l in ubq_text.split("\n") if is_atom_line(l) and l[21] == "A" and seq_of(l) == 45
                  and l[12:16].strip() == "CA")
    cg_line = next(l for l in new_text.split("\n") if is_atom_line(l) and l[21] == "A" and seq_of(l) == 45
                   and l[12:16].strip() == "CG")
    check("a kept backbone record changes only its residue name (columns 18-20)",
          ca_line[:17] + "PHE" + ca_line[20:] == old_ca)
    check("a new record has the file's own record name, chain, number, insertion code, width and element column",
          cg_line[:6] == old_ca[:6] and cg_line[17:20] == "TRP" and cg_line[20:30] == old_ca[20:30]
          and len(cg_line) == len(old_ca) and cg_line[76:78].strip() == "C" and cg_line[54:60] == "  1.00")
    check("the same input gives the same text, byte for byte", M.mutate_pdb_text(ubq_text, "F45W")[0] == new_text)

    # A ligand and an ion stay; a multi-chain file.
    lzt = TEXTS["3lzt"]
    new_lzt, res_lzt = M.mutate_pdb_text(lzt, "K13A, N19D")
    keyed = result_atoms_by_key(M.read_structure(lzt, "x"), res_lzt)
    ok, problems = side_by_side(lzt, new_lzt, keyed, "3lzt")
    hetero = lambda t: [l for l in t.split("\n") if l.startswith("HETATM")]  # noqa: E731
    check("3lzt K13A, N19D: acetate, nitrate and every water (alternate locations included) come back byte for byte",
          ok and hetero(lzt) == hetero(new_lzt) and not problems and len(hetero(lzt)) > 200, f"{len(hetero(lzt))} HETATM")
    cll = TEXTS["1cll"]
    new_cll, res_cll = M.mutate_pdb_text(cll, "D20N, E31A")
    ok, problems = side_by_side(cll, new_cll, result_atoms_by_key(M.read_structure(cll, "x"), res_cll), "1cll")
    ca_ions = lambda t: [l for l in t.split("\n") if l.startswith("HETATM") and l[17:20].strip() == "CA"]  # noqa: E731
    check("1cll D20N, E31A: the four calciums stay where they were", ok and not problems
          and ca_ions(cll) == ca_ions(new_cll) and len(ca_ions(cll)) == 4)

    multi = dimer_of(ubq_text)
    new_multi, res_multi = M.mutate_pdb_text(multi, "A-45-TRP, B-45-ALA, B:L50A")
    m_old = M.read_structure(multi, "multi")
    ok, problems = side_by_side(multi, new_multi, result_atoms_by_key(m_old, res_multi), "multi")
    check("two chains: mutations on A and on B land on the right chain, and nothing else moves", ok and not problems)
    m_new = M.read_structure(new_multi, "multi2")
    seq_a, seq_b = M.sequence_of(m_new, "A"), M.sequence_of(m_new, "B")
    check("and the sequences say so (A: F45W; B: F45A, L50A)",
          seq_a[44] == "W" and seq_b[44] == "A" and seq_b[49] == "A" and seq_a[49] == "L")

    h = ROOT / "data/cache/4hhb.pdb"
    if h.exists():
        hb = h.read_text()
        hb_old = M.read_structure(hb, "4hhb")
        hb_new, hb_res = M.mutate_pdb_text(hb, "A:V1A, B:H2A, C:S3A, D:T4A")
        ok, problems = side_by_side(hb, hb_new, result_atoms_by_key(hb_old, hb_res), "4hhb")
        hem = lambda t: [l for l in t.split("\n") if l.startswith("HETATM") and l[17:20] == "HEM"]  # noqa: E731
        check("4HHB (four chains, four haems): mutations on all four chains; every haem record is byte for byte the same",
              ok and not problems and hem(hb) == hem(hb_new) and len(hem(hb)) >= 160, f"{len(hem(hb))} haem records")
        hb_struct = M.read_structure(hb_new, "4hhb2")
        check("4HHB: the sequence of each chain differs from the original at exactly its one position",
              all(sum(a != b for a, b in zip(M.sequence_of(hb_old, c), M.sequence_of(hb_struct, c))) == 1
                  for c in "ABCD"))
    else:
        print("       SKIPPED loudly: data/cache/4hhb.pdb is not in this checkout; the multi-chain case above stands in")

    # Alternate locations, hydrogens and ANISOU (crambin 1EJG at 0.54 A).
    ejg = TEXTS["1ejg"]
    e_old = M.read_structure(ejg, "ejg")
    alt_res = [r for r in e_old.residues if is_standard(r) and any(
        line[16] not in " A1" for line in ejg.split("\n") if is_atom_line(line) and line[21] == "A"
        and seq_of(line) == r.seq and len(line) > 54)]
    spec = f"A-{alt_res[0].seq}-{'ALA' if alt_res[0].name != 'ALA' else 'GLY'}" if alt_res else "T2A"
    e_new, e_res = M.mutate_pdb_text(ejg, spec)
    ok, problems = side_by_side(ejg, e_new, result_atoms_by_key(e_old, e_res), "1ejg")
    anisou = lambda t: [l for l in t.split("\n") if l.startswith("ANISOU")]  # noqa: E731
    target = alt_res[0].seq if alt_res else 2
    old_aniso_elsewhere = [l for l in anisou(ejg) if int(l[22:26]) != target]
    new_aniso_elsewhere = [l for l in anisou(e_new) if int(l[22:26]) != target]
    check(f"1ejg {spec} (alternate conformers, hydrogens, ANISOU): everything outside the residue is byte for byte "
          "the same, ANISOU lines included", ok and not problems and old_aniso_elsewhere == new_aniso_elsewhere
          and len(old_aniso_elsewhere) > 200, f"{len(old_aniso_elsewhere)} ANISOU elsewhere")
    mutated_records = [l for l in e_new.split("\n") if is_atom_line(l) and int(l[22:26]) == target and l[21] == "A"]
    check("1ejg: the old side chain's records are gone, hydrogens and other alternate conformers with them; the "
          "new residue has one name",
          len({l[17:20] for l in mutated_records}) == 1 and all(l[17:20] == e_res[0]["to"] for l in mutated_records)
          and not any(l[12:16].strip().startswith("H") and l[12:16].strip() != "H" or l[16] not in " A1"
                      for l in mutated_records if l[12:16].strip() not in ("N", "CA", "C", "O", "OXT")))
    anis_after = [l for l in anisou(e_new) if int(l[22:26]) == target]
    check("1ejg: the ANISOU lines of the kept backbone atoms follow them and carry the new residue name",
          all(l[17:20] == e_res[0]["to"] for l in anis_after))

    # Insertion code, CRLF, no element column.
    ins_text = with_insertion(ubq_text, 45, "A")
    ins_new, ins_res = M.mutate_pdb_text(ins_text, "A-45A-TRP")
    cg = next(l for l in ins_new.split("\n") if is_atom_line(l) and l[12:16].strip() == "CG" and seq_of(l) == 45)
    check("an insertion code is written back on the new atoms", cg[26] == "A" and cg[17:20] == "TRP")
    crlf = ubq_text.replace("\n", "\r\n")
    crlf_new, _ = M.mutate_pdb_text(crlf, "F45W")
    check("CRLF line endings are kept, on the new records too",
          all(l.endswith("\r") for l in crlf_new.split("\n")[:-1]) and crlf_new.replace("\r\n", "\n") == new_text)
    short = edit_atoms(ubq_text, lambda l: l[:66])
    short_new, _ = M.mutate_pdb_text(short, "F45W")
    check("a file with no element column gets new records of the same width",
          all(len(l) == 66 for l in short_new.split("\n") if is_atom_line(l)))

    # mmCIF in (the repo's route is design.as_pdb), PDB out.
    cif = cif_text.pdb_to_cif(ubq_text, entry="1UBQ")
    cif_new, cif_res = M.mutate_pdb_text(cif, "A-45-TRP")
    check("mmCIF text (RCSB column order, written by tools/cif_text.py) is converted with design.as_pdb and mutated; "
          "the result is PDB",
          cif_new.lstrip().startswith(("ATOM", "HETATM")) and "_atom_site" not in cif_new
          and M.sequence_of(M.read_structure(cif_new, "c")) == M.sequence_of(M.read_structure(new_text, "p"))
          and cif_res[0]["rotamer"] == results[0]["rotamer"])
    real_cif = ROOT / "data/cache/1cll.cif"
    if real_cif.exists():
        rc_new, rc_res = M.mutate_pdb_text(real_cif.read_text(), "D20N")
        check("a real RCSB 1cll.cif (data/cache): mutated and read back, residue 20 is ASN",
              next(r for r in M.read_structure(rc_new, "rc").residues if r.seq == 20).name == "ASN"
              and rc_res[0]["from"] == "ASP")
    else:
        print("       SKIPPED loudly: data/cache/1cll.cif is not in this checkout; the converted fixture above stands in")
    check("refusals come through the text layer with their codes",
          getattr(throws(lambda: M.mutate_pdb_text(ubq_text, "A-45-HIE")), "code", None) == "not_standard"
          and getattr(throws(lambda: M.mutate_pdb_text(ubq_text, "A-999-W")), "code", None) == "not_found"
          and getattr(throws(lambda: M.mutate_pdb_text("not a structure", "A-45-W")), "code", None) == "not_found"
          and getattr(throws(lambda: M.mutate_pdb_text("not a structure", "F45W")), "code", None) == "no_chain")


# ===========================================================================
# Python <-> JavaScript.

NODE_PROGRAM = """
import { parsePDB } from '%(root)s/web/src/io/pdb.js';
import * as M from '%(root)s/web/src/core/mutate.js';
let input = '';
process.stdin.setEncoding('utf8');
for await (const chunk of process.stdin) input += chunk;
const req = JSON.parse(input);
const cache = {};
const get = (key) => (cache[key] ||= parsePDB(req.files[key], key));
const fail = (e) => ({ error: String(e.message), code: e.code === undefined ? null : e.code,
  refusal: e instanceof M.MutateError });
const info = (s) => ({
  name: s.name,
  residues: s.residues.map((r) => ({ name: r.name, seq: r.seq, insCode: r.insCode, chainId: r.chainId,
    kind: r.kind, hetero: r.hetero, linkNext: r.linkNext, start: r.start, end: r.end })),
  chains: s.chains.map((c) => ({ id: c.id, kind: c.kind })),
  atoms: { name: s.atomName, x: Array.from(s.x), y: Array.from(s.y), z: Array.from(s.z),
    element: Array.from(s.element), serial: Array.from(s.serial), altLoc: s.altLoc,
    occupancy: Array.from(s.occupancy), bFactor: Array.from(s.bFactor) },
});
const out = req.jobs.map((job) => {
  try {
    const o = job.options || {};
    switch (job.op) {
      case 'alternatives': {
        const s = get(job.file);
        const results = {};
        for (const to of M.AMINO.names) results[to] = M.mutateResidue(s, job.index, to, o);
        return { results };
      }
      case 'scan': return M.scanReport(get(job.file), job.index, o);
      case 'deposited': return job.indices.map((i) => M.scoreDeposited(get(job.file), i, o));
      case 'site': {
        const site = M.prepareSite(get(job.file), job.index, o);
        return { label: site.label, native: site.native, phi: site.phi, psi: site.psi,
          neighbours: site.neighbours.count, waters: site.waters.length, links: site.links.map((l) => [l.atom, l.type, l.distance]),
          ligands: site.ligands, modified: site.modifiedNeighbours, absent: site.absent,
          hydrogens: site.hydrogens.length, amide: site.amide, nativeChi: site.nativeChi };
      }
      case 'residue': return M.mutateResidue(get(job.file), job.index, job.to, o);
      case 'parse': return M.parseMutations(job.raw, get(job.file), o);
      case 'target': return M.aminoTarget(job.raw);
      case 'struct': {
        const out = M.mutateStructure(get(job.file), job.raw, o);
        return { results: out.results, structure: info(out.structure),
          mapping: { atomOldToNew: Array.from(out.mapping.atomOldToNew), atomNewToOld: Array.from(out.mapping.atomNewToOld),
            changed: out.mapping.changed }, caveat: out.caveat, name: out.structure.name,
          mutations: out.structure.mutations.map((m) => ({ name: m.name, residueIndex: m.residueIndex })) };
      }
      case 'text': return info(parsePDB(job.text, 'text'));
      case 'info': return info(get(job.file));
      case 'sequence': return M.sequenceOf(get(job.file), job.chain);
      default: throw new Error('unknown op ' + job.op);
    }
  } catch (error) { return fail(error); }
});
console.log(JSON.stringify(out));
"""


def run_node(files: dict, jobs: list):
    node = headless.node_binary()
    program = NODE_PROGRAM % {"root": ROOT.as_posix()}
    payload = json.dumps({"files": files, "jobs": jobs})
    done = subprocess.run([node, "--input-type=module", "-e", program], input=payload,
                          capture_output=True, text=True, timeout=900, cwd=str(ROOT))
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[:800])
    return json.loads(done.stdout)


def structure_info(s):
    return {
        "name": s.name,
        "residues": [{"name": r.name, "seq": r.seq, "insCode": r.ins_code, "chainId": r.chain_id, "kind": r.kind,
                      "hetero": r.hetero, "linkNext": r.link_next, "start": r.start, "end": r.end}
                     for r in s.residues],
        "chains": [{"id": c.id, "kind": c.kind} for c in s.chains],
        "atoms": {"name": s.atom_name, "x": s.x, "y": s.y, "z": s.z, "element": s.element, "serial": s.serial,
                  "altLoc": s.alt_loc, "occupancy": s.occupancy, "bFactor": s.b_factor},
    }


def python_job(job: dict, files: dict, cache: dict):
    def get(key):
        if key not in cache:
            cache[key] = M.read_structure(files[key], key)
        return cache[key]

    o = dict(job.get("options") or {})
    if "defaultChain" in o:
        o["default_chain"] = o.pop("defaultChain")
    try:
        op = job["op"]
        if op == "alternatives":
            s = get(job["file"])
            return {"results": {to: M.mutate_residue(s, job["index"], to, **o) for to in M.AMINO["names"]}}
        if op == "scan":
            return M.scan_report(get(job["file"]), job["index"], **o)
        if op == "deposited":
            return [M.score_deposited(get(job["file"]), i, **o) for i in job["indices"]]
        if op == "site":
            site = M.prepare_site(get(job["file"]), job["index"], **o)
            return {"label": site.label, "native": site.native, "phi": site.phi, "psi": site.psi,
                    "neighbours": site.neighbours.count, "waters": len(site.waters),
                    "links": [[l["atom"], l["type"], l["distance"]] for l in site.links],
                    "ligands": site.ligands, "modified": site.modified_neighbours, "absent": site.absent,
                    "hydrogens": len(site.hydrogens), "amide": site.amide, "nativeChi": site.native_chi}
        if op == "residue":
            return M.mutate_residue(get(job["file"]), job["index"], job["to"], **o)
        if op == "parse":
            return M.parse_mutations_for(job["raw"], get(job["file"]), **o)
        if op == "target":
            return M.amino_target(job["raw"])
        if op == "struct":
            out = M.mutate_structure(get(job["file"]), job["raw"], **o)
            return {"results": out["results"], "structure": structure_info(out["structure"]),
                    "mapping": out["mapping"], "caveat": out["caveat"], "name": out["structure"].name,
                    "mutations": [{k: v for k, v in (("name", m.get("name")), ("residueIndex", m["residueIndex"]))
                                   if v is not None} for m in out["structure"].mutations]}
        if op == "text":
            return structure_info(M.read_structure(job["text"], "text"))
        if op == "info":
            return structure_info(get(job["file"]))
        if op == "sequence":
            return M.sequence_of(get(job["file"]), job.get("chain"))
        raise RuntimeError(f"unknown op {op}")
    except M.MutateError as error:
        return {"error": str(error), "code": error.code, "refusal": True}


class Diff:
    def __init__(self, tolerance=1e-3):
        self.tolerance = tolerance
        self.found: list = []
        self.worst = 0.0
        self.numbers = 0
        self.undefined = 0      # open-ring prolines, whose chi2 is null on both sides

    def walk(self, a, b, path=""):
        if len(self.found) > 12:
            return
        if isinstance(a, bool) or isinstance(b, bool):
            if a is not b:
                self.found.append(f"{path}: {a!r} != {b!r}")
        elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
            self.numbers += 1
            gap = abs(a - b)
            if not (gap <= self.tolerance) and not (a == b):
                self.found.append(f"{path}: {a} != {b}")
            else:
                self.worst = max(self.worst, gap)
        elif isinstance(a, dict) and isinstance(b, dict):
            if set(a) != set(b):
                self.found.append(f"{path}: keys {sorted(set(a) ^ set(b))} differ")
                return
            # A proline whose ring cannot close puts CG on the line from CB to CD, so CA-CB-CG-CD
            # is a torsion of three collinear points. Both sides report it as null, and the walk
            # below compares that null like any other value (a number on one side and a null on
            # the other is a difference), which is what used to be left out of the comparison.
            if isinstance(a.get("rotamer"), dict) and None in (a["rotamer"].get("chi") or []):
                self.undefined += 1
            for k in a:
                self.walk(a[k], b[k], f"{path}.{k}")
        elif isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
            if len(a) != len(b):
                self.found.append(f"{path}: length {len(a)} != {len(b)}")
                return
            for k, (p, q) in enumerate(zip(a, b)):
                self.walk(p, q, f"{path}[{k}]")
        elif a != b:
            self.found.append(f"{path}: {a!r} != {b!r}")


def sites_for(s, per_file=12):
    """The residues a cross-check uses: evenly spaced, the two ends, and one or
    two of every kind of surroundings the page has a warning for."""
    prot = [r for r in s.residues if is_standard(r)]
    pick = [prot[int(k * len(prot) / per_file)].index for k in range(per_file)]
    pick += [prot[0].index, prot[-1].index]
    categories = {"links": [], "ligands": [], "amide": [], "absent": [], "hydrogens": [], "glypro": []}
    for r in prot:
        site = M.prepare_site(s, r.index)
        for name, hit in (("links", site.links), ("ligands", site.ligands), ("amide", site.amide),
                          ("absent", site.absent), ("hydrogens", site.hydrogens),
                          ("glypro", r.name in ("GLY", "PRO"))):
            if hit and len(categories[name]) < 2:
                categories[name].append(r.index)
    for v in categories.values():
        pick += v
    out = []
    for p in pick:
        if p not in out:
            out.append(p)
    return out


def refusal_corpus():
    ubq = TEXTS["1ubq"]
    files = {k: v for k, v in TEXTS.items()}
    files["ins"] = with_insertion(ubq, 45, "A")
    files["dimer"] = dimer_of(ubq)
    files["water"] = "\n".join(l for l in ubq.split("\n") if l.startswith("HETATM"))
    files["mse"] = with_resname(ubq, 45, "MSE")
    files["neg"] = edit_atoms(ubq, lambda l: l[:22] + "  -3" + l[26:] if l.startswith("ATOM") and seq_of(l) == 3 else l)
    for atom in ("N", "CA", "C"):
        files[f"cut_{atom}"] = without_atom(ubq, 45, atom)
    files["empty"] = "not a structure"
    files["dropped_chain"] = edit_atoms(ubq, lambda l: l[:21] + " " + l[22:])      # blank chain id -> 'A'
    cases = []
    ok_forms = [{"A-45": "TRP"}, {"A-45": "W"}, {"A-45": "trp"}, "A-45-TRP", "A-45-W", "A:F45W", "A:Phe45Trp", "A:F45trp",
                "F45W", "f45w", "Phe45Trp", ["A-45-TRP"], [{"A-45": "W"}], " A-45-TRP ", "F45W, G47A",
                ["A-45-TRP", "A-47-ALA"], {"A-45": "W", "A-47": "A"}, "A-45-TRP A:G47A", "F45W;G47A", "F45W\nG47A"]
    cases += [("1ubq", f) for f in ok_forms]
    cases += [("ins", f) for f in ["A-45A-TRP", "A:F45AW", "A:Phe45ATrp", "F45AW", {"A-45A": "W"}, "A-45-TRP"]]
    refusing = ["A-45-HIE", "A-45-HID", "A-45-HIP", "A-45-MSE", "A-45-*", "F45*", "A-45-del", "F45-", "A-45-X", "F45X",
                "A-45-PHE", "F45F", {"A-45": "f"}, "A:L45W", "A:Leu45Trp", "L45W", "A-999-TRP", "B-45-TRP", "A-77-ALA",
                "A-45-B", "A-45-ALAA", "A-45-HSD", "A:B45W", "A:HID45W", "A:HIE45W", "A-45-", "A-45-TRPX", "F45", "F4W",
                "A-45-TRP,A-45-ALA", "A-45-TRP A:F45A", ["F45W", {"A-45": "A"}], "", "hello", {"x y": "W"}, ["A-45"],
                "a-45-TRP", "A-45-W B-45-W", "A:F45", "A-45-STOP", "A-45-TER", "A-45-xaa", "A-45-UNK", "A-45-SEC",
                "A-45-PYL", None, 5, True, [None], {"A-45": None}, {"A-45": 5}, {"A-45": ["W"]}, "A:45W", "F45WW",
                "A-45-*-", "0-45-W", "A-0-W", "A-45-trp,", ",,", "A-45X-TRP", "AA-45-TRP", "A:F45AW", "Q:F45W"]
    cases += [("1ubq", f) for f in refusing]
    cases += [("dimer", f) for f in ["F45W", "B:F45W", "A-45-TRP", "A-45-W B-45-W", "C-45-W", "A:F45W B:F45W"]]
    cases += [("water", f) for f in ["F45W", "A-45-TRP"]]
    cases += [("empty", f) for f in ["F45W", "A-45-TRP", "A-45-W B-45-W"]]
    cases += [("mse", f) for f in ["A-45-ALA", "M45A", "A-45-TRP"]]
    cases += [("neg", f) for f in ["A--3-ALA", "A:I-3A", "A-3-ALA"]]
    cases += [("3lzt", f"A-{r}-ALA") for r in (FIX["3lzt"].residues[-1].seq, FIX["3lzt"].residues[-2].seq)]
    cases += [("3lzt", "A-130-ALA"), ("3lzt", "K1A"), ("3lzt", "A:K1A, A:V2A")]
    cases += [("5pti", "C14A"), ("5pti", "A-14-ALA"), ("1cll", "D20N"), ("1cll", "A-146-ALA")]
    return files, cases


def test_against_javascript():
    section("The JavaScript and the Python give the same answer on the same files")
    ready, why = headless.available()
    if not ready:
        print(f"       SKIPPED, loudly: the JavaScript cross-check needs node and {why}")
        return
    files = {k: v for k, v in TEXTS.items()}
    cache: dict = {}

    # 1. Reading the files: the same atoms, residues, kinds, links.
    jobs = [{"op": "info", "file": k} for k in files]
    theirs = run_node(files, jobs)
    for job, js in zip(jobs, theirs):
        d = Diff(1e-9)
        d.walk(python_job(job, files, cache), js)
        check(f"{job['file']}: read as the same atoms (names, coordinates, elements, serials, altlocs, B), "
              f"residues, kinds and chain breaks", not d.found, "; ".join(d.found[:2]) or f"{len(js['atoms']['name'])} atoms")

    # 2. Every residue put back, and 19 alternatives at a dozen-plus sites per file.
    jobs, labels = [], []
    for key in files:
        s = FIX.get(key) or M.read_structure(files[key], key)
        for index in sites_for(s):
            jobs.append({"op": "alternatives", "file": key, "index": index})
            labels.append((key, index))
    total_swaps = 19 * len(jobs)
    t0 = time.time()
    js_results = run_node(files, jobs)
    t_js = time.time() - t0
    t0 = time.time()
    py_results = [python_job(j, files, cache) for j in jobs]
    t_py = time.time() - t0
    bad, worst, numbers, rotamer_same, clash_same, warn_same, swaps = [], 0.0, 0, 0, 0, 0, 0
    undefined = 0
    per_file = {}
    for (key, index), mine, js in zip(labels, py_results, js_results):
        if "error" in js or "error" in mine:
            bad.append(f"{key}[{index}]: python {mine.get('error')} | js {js.get('error')}")
            continue
        per_file.setdefault(key, set()).add(index)
        for to, r in mine["results"].items():
            q = js["results"][to]
            d = Diff(1e-3)
            d.walk(r, q, f"{key}[{index}]->{to}")
            swaps += 1
            worst = max(worst, d.worst)
            numbers += d.numbers
            undefined += d.undefined
            rotamer_same += r["rotamer"]["index"] == q["rotamer"]["index"] \
                and r["rotamer"]["chi"] == q["rotamer"]["chi"]
            clash_same += r["clash_count"] == q["clash_count"]
            warn_same += r["warnings"] == q["warnings"] and r["flags"] == q["flags"]
            bad += d.found[:1]
    check("a swap of every residue at every one of these sites to all 20 targets (19 alternatives and X -> X): "
          "the whole result agrees key for key, numbers to 1e-3 A, words exactly",
          not bad and swaps == total_swaps + len(jobs),
          "; ".join(bad[:2]) or f"{swaps} swaps, {numbers} numbers compared, largest difference {worst:.4f}")
    check("the same rotamer is chosen (index and chi angles) in every one of them", rotamer_same == swaps,
          f"{rotamer_same}/{swaps}; {undefined} open-ring prolines report chi2 as null on both sides "
          "(CB, CG and CD are collinear, so there is no angle)")
    check("the same clash count in every one of them", clash_same == swaps, f"{clash_same}/{swaps}")
    check("the same warnings, in the same words and the same order, and the same flags, in every one of them",
          warn_same == swaps, f"{warn_same}/{swaps}")
    check("at least ten sites in every one of the six fixtures and in calmodulin-1cll",
          all(len(per_file.get(k, ())) >= 10 for k in files) and len(files) >= 7,
          ", ".join(f"{k} {len(per_file.get(k, ()))}" for k in files))
    print(f"       time: python {t_py:.1f} s, node {t_js:.1f} s (incl. start-up and the JSON) for {swaps} swaps")

    # 3. X -> X for every standard residue of every file.
    jobs = []
    for key in files:
        s = FIX.get(key) or M.read_structure(files[key], key)
        jobs.append({"op": "deposited", "file": key, "indices": [r.index for r in s.residues if is_standard(r)]})
    theirs = run_node(files, jobs)
    for job, js in zip(jobs, theirs):
        mine = python_job(job, files, cache)
        d = Diff(1e-3)
        d.walk(mine, js)
        check(f"{job['file']}: the deposited side chain of every residue scores the same, clash for clash "
              f"({len(job['indices'])} residues)", not d.found, "; ".join(d.found[:2]) or f"largest difference {d.worst:.4f}")
    jobs = []
    for key in files:
        s = FIX.get(key) or M.read_structure(files[key], key)
        for r in s.residues:
            if is_standard(r):
                jobs.append({"op": "residue", "file": key, "index": r.index, "to": r.name})
    theirs = run_node(files, jobs)
    bad, same = [], 0
    for job, js in zip(jobs, theirs):
        d = Diff(1e-3)
        d.walk(python_job(job, files, cache), js, f"{job['file']}[{job['index']}]")
        same += not d.found
        bad += d.found[:1]
    check("every standard residue of every file put back as itself (X -> X): the same result in all of them",
          not bad, "; ".join(bad[:2]) or f"{same} residues in {len(files)} files")

    # 4. Scan reports, sorted the same way.
    jobs = [{"op": "scan", "file": "1ubq", "index": i} for i in (0, 10, 42, 44, 60)] \
        + [{"op": "scan", "file": "1cll", "index": i} for i in (5, 60, 143)] \
        + [{"op": "scan", "file": "1ubq", "index": 44, "options": {"slack": 0.6, "refine_range": 0}}]
    theirs = run_node(files, jobs)
    bad = []
    for job, js in zip(jobs, theirs):
        d = Diff(1e-3)
        d.walk(python_job(job, files, cache), js, f"{job['file']}[{job['index']}]")
        bad += d.found[:1]
    check("scan_report: the same residue block, the same 19 alternatives in the same order, the same thresholds and caveat",
          not bad, "; ".join(bad[:2]) or f"{len(jobs)} scans")

    # 5. Options.
    jobs = []
    for opts in ({"slack": 0.0}, {"slack": 1.0}, {"refine_range": 0}, {"ion_radius": 1.7}, {"bond_separation": 2},
                 {"shell": 8.0}, {"contact_cut": 4.0, "attraction": 0.1}, {"pro_phi_min": -120, "pro_phi_max": -30},
                 {"chi": [-60, 180]}, {"limit": 3}):
        for to in ("LEU", "PRO", "TRP"):
            jobs.append({"op": "residue", "file": "1ubq", "index": 44, "to": to, "options": opts})
            jobs.append({"op": "residue", "file": "1cll", "index": 110, "to": to, "options": opts})
    theirs = run_node(files, jobs)
    bad = []
    for job, js in zip(jobs, theirs):
        d = Diff(1e-3)
        mine = python_job(job, files, cache)
        d.walk(mine, js, f"{job['file']}->{job['to']} {job['options']}")
        bad += d.found[:1]
        if "error" in js and mine.get("error") != js["error"]:
            bad.append(f"refusal words differ: {mine.get('error')!r} vs {js['error']!r}")
    check("options (slack, refine_range, ion_radius, bond_separation, shell, contact_cut, proline range, chi, limit): "
          "same results and same refusals", not bad, "; ".join(bad[:2]) or f"{len(jobs)} calls")

    # 6. Refusals and the grammar, in words.
    corpus_files, corpus = refusal_corpus()
    jobs = [{"op": "parse", "file": f, "raw": raw} for f, raw in corpus]
    theirs = run_node(corpus_files, jobs)
    cache2: dict = {}
    bad, refused, answered = [], 0, 0
    for job, js in zip(jobs, theirs):
        mine = python_job(job, corpus_files, cache2)
        if isinstance(js, dict) and "error" in js:
            refused += 1
            if not (isinstance(mine, dict) and mine.get("error") == js["error"] and mine.get("code") == js["code"]):
                bad.append(f"{job['file']} {job['raw']!r}: python {mine.get('error') if isinstance(mine, dict) else mine!r} "
                           f"[{mine.get('code') if isinstance(mine, dict) else ''}] | js {js['error']!r} [{js['code']}]")
        else:
            answered += 1
            d = Diff(0)
            d.walk(mine, js, f"{job['file']} {job['raw']!r}")
            bad += d.found[:1]
    check("parse_mutations_for: every spelling is read the same way and every refusal says the same words and has the "
          "same code", not bad and refused >= 60 and answered >= 25,
          "; ".join(bad[:2]) or f"{answered} read, {refused} refused, {len(jobs)} inputs")
    targets = ["W", "trp", "TRP", "Trp", " w ", "HID", "HIE", "HIP", "HSD", "MSE", "SEC", "PYL", "CYX", "CYM", "ASH", "GLH",
               "LYN", "UNK", "ASX", "GLX", "*", "stop", "TER", "end", "TAG", "TAA", "TGA", "-", "del", "deletion", "gap",
               "X", "xaa", "B", "J", "O", "U", "Z", "ALAA", "AL", "", "  ", None, "ZZZ", 5, "1"]
    jobs = [{"op": "target", "raw": t} for t in targets]
    theirs = run_node(files, jobs)
    bad = []
    for job, js in zip(jobs, theirs):
        mine = python_job(job, files, cache)
        if mine != js:
            bad.append(f"{job['raw']!r}: python {mine!r} | js {js!r}")
    check("amino_target: the same answer or the same refusal, in the same words, for every input", not bad,
          "; ".join(bad[:2]) or f"{len(targets)} inputs")

    # Residue-level refusals (words and codes).
    jobs = [{"op": "residue", "file": "1ubq", "index": 9999, "to": "ALA"},
            {"op": "residue", "file": "1ubq", "index": -1, "to": "ALA"},
            {"op": "residue", "file": "1ubq", "index": 1.5, "to": "ALA"},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "HIE"},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "*"},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "PRO", "options": {"chi": [30, -30]}},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "LEU", "options": {"chi": [-60]}},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "GLY", "options": {"chi": [1]}},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "ALA", "options": {"chi": []}},
            {"op": "residue", "file": "1ubq", "index": 44, "to": "PRO", "options": {"chi": []}},
            {"op": "residue", "file": "mse", "index": 44, "to": "ALA"},
            {"op": "residue", "file": "cut_N", "index": 44, "to": "TRP"},
            {"op": "residue", "file": "cut_CA", "index": 44, "to": "TRP"},
            {"op": "residue", "file": "cut_C", "index": 44, "to": "TRP"}]
    water = next(r.index for r in FIX["1ubq"].residues if r.kind == M.WATER)
    jobs += [{"op": "residue", "file": "1ubq", "index": water, "to": "ALA"}]
    theirs = run_node(corpus_files, jobs)
    bad = []
    for job, js in zip(jobs, theirs):
        mine = python_job(job, corpus_files, cache2)
        d = Diff(1e-3)
        d.walk(mine, js, f"{job['file']}[{job['index']}]->{job['to']} {job.get('options')}")
        bad += d.found[:1]
    check("mutate_residue: every refusal (no residue, not a protein residue, missing backbone, not one of the 20, bad chi, "
          "proline with chi) says the same words and carries the same code", not bad,
          "; ".join(bad[:2]) or f"{len(jobs)} cases")

    # 7. mutate_structure: results, mapping, the structure itself.
    cases = [("1ubq", "F45W"), ("3lzt", "K13A, N19D"), ("5pti", "Y23F"), ("1cll", "D20N"), ("1ubq", "P19A"),
             ("1ejg", "T2A"), ("1ubq", "I44W, F45W"), ("1cll", "D20N, E31A, A-100-ARG"), ("2ci2", "L51A, G-10-W"),
             ("5pti", "C14A, C38S"), ("1ubq", "A-1-PRO, A:L73A"), ("1ejg", "A-1-GLY"),
             ("1ubq", [{"residueIndex": 44, "to": "w"}]), ("1ubq", "F45W")]
    jobs = [{"op": "struct", "file": f, "raw": raw, "options": {"name": "mutant"} if k == len(cases) - 1 else {}}
            for k, (f, raw) in enumerate(cases)]
    theirs = run_node(corpus_files, jobs)
    bad = []
    for job, js in zip(jobs, theirs):
        mine = python_job(job, corpus_files, cache2)
        if job["raw"] == [{"residueIndex": 44, "to": "w"}]:
            # A hand-made change with no `name`, `from` or `number` is named from the structure, on both
            # sides: no longer a difference, and pinned so that it cannot come back as `...undefined...`.
            if not (js["name"] == "1UBQ_PHE45TRP" and mine["name"] == "1UBQ_PHE45TRP"):
                bad.append(f"names {mine['name']!r} / {js['name']!r}")
        d = Diff(1e-3)
        d.walk(mine, js, f"{job['file']} {job['raw']!r}")
        bad += d.found[:1]
        if "error" in js and mine.get("error") != js["error"]:
            bad.append(f"words differ {mine.get('error')!r} vs {js['error']!r}")
    check("mutate_structure: the results, the mapping (old atom to new, what was removed and added), the new structure's "
          "atoms, residues and serials, its name and its caveat agree", not bad,
          "; ".join(bad[:2]) or f"{len(jobs)} structures")
    errs = [("1ubq", "F45W, F45A"), ("1ubq", "A-45-HIE"), ("1ubq", [{"residueIndex": 44, "to": "TRP", "label": "x"},
                                                                     {"residueIndex": 44, "to": "ALA", "label": "x"}]),
            ("1ubq", [{"residueIndex": 44, "to": "HIE"}]), ("1ubq", "")]
    jobs = [{"op": "struct", "file": f, "raw": raw} for f, raw in errs]
    theirs = run_node(corpus_files, jobs)
    bad = []
    for job, js in zip(jobs, theirs):
        mine = python_job(job, corpus_files, cache2)
        if not (mine.get("error") == js.get("error") and mine.get("code") == js.get("code") and "error" in js):
            bad.append(f"{job['raw']!r}: python {mine.get('error')!r} [{mine.get('code')}] | js {js.get('error')!r} [{js.get('code')}]")
    check("mutate_structure: its refusals (twice, not one of the 20, empty) say the same words and carry the same code",
          not bad, "; ".join(bad[:2]) or f"{len(errs)} cases")

    # 8. The text the Python writes, read by the page's own parser.
    jobs, pys = [], []
    for name, raw in (("1ubq", "F45W"), ("3lzt", "K13A, N19D"), ("1cll", "D20N, E31A"), ("1ejg", "T2A"), ("5pti", "Y23F"),
                      ("dimer", "A-45-TRP, B-45-ALA")):
        text = corpus_files[name]
        new_text, _ = M.mutate_pdb_text(text, raw)
        py_structure = M.mutate_structure(M.read_structure(text, name), raw)["structure"]
        jobs.append({"op": "text", "text": new_text})
        pys.append((name, structure_info(py_structure)))
    theirs = run_node(corpus_files, jobs)
    bad = []
    for (name, mine), js in zip(pys, theirs):
        # The text writer keeps only what a PDB file holds, so compare what both can say: names, residues, coordinates.
        got = {"residues": [(r["name"], r["seq"], r["insCode"], r["chainId"], r["kind"]) for r in js["residues"]],
               "names": js["atoms"]["name"], "xyz": [js["atoms"]["x"], js["atoms"]["y"], js["atoms"]["z"]]}
        want = {"residues": [(r["name"], r["seq"], r["insCode"], r["chainId"], r["kind"]) for r in mine["residues"]],
                "names": mine["atoms"]["name"], "xyz": [mine["atoms"]["x"], mine["atoms"]["y"], mine["atoms"]["z"]]}
        d = Diff(1.5e-3)
        d.walk(want, got, name)
        bad += d.found[:1]
    check("the PDB text mutate_pdb_text writes is read by the page's own parsePDB as the same structure "
          "(residues, kinds, atom names, coordinates) that mutate_structure built", not bad,
          "; ".join(bad[:2]) or f"{len(jobs)} files")


# ===========================================================================
def test_speed_and_pruning():
    section("Speed, and the neighbour pruning that buys it changes nothing")
    cll = FIX["1cll"]
    protein = [r for r in cll.residues if is_standard(r)]
    timings = []
    for res in protein:
        t0 = time.perf_counter()
        M.scan_residue(cll, res.index)
        timings.append(time.perf_counter() - t0)
    check("one scan (19 alternatives) of one site of a 144-residue protein takes under 3 s in pure Python (worst of all 144)",
          max(timings) < 3.0, f"worst {max(timings) * 1000:.0f} ms, median {median(timings) * 1000:.0f} ms")
    check("scanning every residue of it takes under 60 s", sum(timings) < 60, f"{sum(timings):.1f} s for {len(protein)} residues")
    t0 = time.perf_counter()
    for _ in range(5):
        M.mutate_structure(cll, "D20N")
    per = (time.perf_counter() - t0) / 5
    check("a mutated structure of a 144-residue protein is built in under 300 ms", per < 0.3, f"{per * 1000:.0f} ms")
    # Pruning off must give identical answers (it only skips neighbours no atom can reach).
    if hasattr(M, "_PRUNE"):
        sample = [("1ubq", 12), ("1cll", 60), ("3lzt", 40), ("5pti", 20)]
        same = True
        count = 0
        for key, k in sample:
            s = FIX[key]
            res = [r for r in s.residues if is_standard(r)][k]
            pruned = M.scan_residue(s, res.index)
            M._PRUNE = False
            full = M.scan_residue(s, res.index)
            M._PRUNE = True
            count += 1
            same = same and json.dumps(pruned) == json.dumps(full)
        check("with the neighbour pruning off, scans of several sites give identical rows (bit for bit)", same,
              f"{count} sites")
        site = M.prepare_site(cll, protein[40].index)
        gly = M._compile("GLY")
        ser = M._compile("SER")
        trp = M._compile("TRP")
        check("the pruning really does skip neighbours for a small residue and none for a large one",
              len(site.neighbour_tuples(ser)) < len(site.neighbour_tuples(trp)) == len(site.neighbours.tuples)
              and len(site.neighbour_tuples(gly)) < len(site.neighbour_tuples(ser)),
              f"GLY {len(site.neighbour_tuples(gly))}, SER {len(site.neighbour_tuples(ser))}, "
              f"TRP {len(site.neighbour_tuples(trp))} of {site.neighbours.count}")
        bound_ok = True
        margin = math.inf
        built = 0
        for name in M.AMINO["names"]:
            c = M._compile(name)
            for res in [r for r in FIX["1ubq"].residues if is_standard(r)][:6]:
                bb = {"N": at(FIX["1ubq"], res, "N"), "CA": at(FIX["1ubq"], res, "CA"), "C": at(FIX["1ubq"], res, "C")}
                if name == "PRO":
                    placed = [p["W"] for p in M.build_proline(bb)["puckers"]]
                else:
                    placed = [M.build_side_chain(name, bb, list(chis))["W"]
                              for chis in (c.library or [[]])]
                for W in placed:
                    built += 1
                    for k in range(c.first_side, len(c.names)):
                        gap = c.reach - dist3(W[3 * k:3 * k + 3], bb["CA"])
                        margin = min(margin, gap)
                        bound_ok &= gap >= -1e-3
        check("the reach bound used for pruning (the sum of bond lengths along the path from CA) is never beaten "
              "by a built atom: every type, every rotamer, six backbones", bound_ok and built > 3000,
              f"{built} side chains, smallest margin {margin:.4f} A")


# ===========================================================================
def main() -> int:
    if os.environ.get("CHECK_MUTATE_PY"):
        print(f"(module under test: {os.environ['CHECK_MUTATE_PY']})")
    print(f"python {sys.version.split()[0]}; {len(TEXTS)} fixtures: {', '.join(TEXTS)}")
    test_targets()
    test_grammar()
    test_geometry()
    test_exclusion()
    test_recovery()
    test_one_swap()
    test_round_trip()
    test_speed_and_pruning()
    test_against_javascript()
    print(f"\n{passed} passed, {failed} failed" + (("\nfailed:\n  " + "\n  ".join(failures)) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
