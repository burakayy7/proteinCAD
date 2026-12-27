#!/usr/bin/env python3
"""Checks for what moved between a wild-type prediction and a mutant prediction.

    python3 tools/check_shift.py

Two halves. The first runs `proteincad/shift.py` against ground truth that is made
rather than found: a real deposited structure, parts of it moved by a known amount
after a random rigid-body move of the whole, and the question is whether the
amount comes back. The second runs the same files through `web/src/core/shift.js`
in node and asks for the same answer, key for key and number for number (1e-3 A),
so that the browser and the server cannot drift: that is what
tools/check_shift.mjs and this file agree on.

Every check that matters has a control, the same inputs through the wrong method
shown to fail (plain Kabsch, no noise floor, labels taken at face value), so that
a green line means the method held and not that the question was easy. A measured
shift on a real prediction has no known answer; three geometric measures in this
repo once looked right and were not, and are the reason to distrust any number
that was not checked against a structure whose answer is known.

Needs node for the cross-check; without it that half is skipped and says so.
"""

from __future__ import annotations

import json
import math
import random
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import headless, shift  # noqa: E402
from proteincad.landscape import kabsch_rotation, rotation_about  # noqa: E402
from proteincad.structure import parse  # noqa: E402

passed = 0
failed = 0


def check(label: str, condition, detail: str = "") -> bool:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
        return True
    failed += 1
    print(f"  FAIL {label}" + (f"  ({detail})" if detail else ""))
    return False


def section(title: str) -> None:
    print(f"\n{title}")


def fixture(*candidates: str) -> str:
    for relative in candidates:
        path = ROOT / relative
        if path.exists():
            return path.read_text()
    raise FileNotFoundError(candidates)


UBQ = fixture("tools/fixtures/rcsb/1ubq.pdb", "tools/fixtures/1ubq.pdb")
CLL = fixture("tools/fixtures/rcsb/1cll.pdb", "tools/fixtures/calmodulin-1cll.pdb")
SITE = [{"chain": "A", "number": 45}]
BACKBONE_AND_CB = {"N", "CA", "C", "O", "CB"}


# ------------------------------------------------------------ the inputs


def is_atom(line: str) -> bool:
    return line.startswith("ATOM  ") or line.startswith("HETATM")


def record_of(line: str) -> dict:
    return {"name": line[12:16].strip(), "res_name": line[17:20].strip(), "chain": line[21],
            "seq": int(line[22:26]), "ins": line[26],
            "x": float(line[30:38]), "y": float(line[38:46]), "z": float(line[46:54])}


def rebuild(line: str, r: dict) -> str:
    s = line.ljust(80)
    return (f"{s[:17]}{r['res_name']:<3}{s[20:22]}{r['seq']:>4}{r['ins']}{s[27:30]}"
            f"{r['x']:8.3f}{r['y']:8.3f}{r['z']:8.3f}{s[54:]}")


def remap(text: str, fn) -> str:
    """Rewrite the atom lines: `fn(record)` -> None (keep), False (drop) or the fields to replace."""
    out = []
    for line in text.split("\n"):
        if not is_atom(line):
            out.append(line)
            continue
        r = record_of(line)
        change = fn(r)
        if change is False:
            continue
        out.append(line if change is None else rebuild(line, {**r, **change}))
    return "\n".join(out)


def random_rigid(text: str, seed: int) -> str:
    rand = random.Random(seed)
    axis = [rand.random() - 0.5 for _ in range(3)]
    m = rotation_about(axis, 30 + 120 * rand.random())
    t = [60 * (rand.random() - 0.5) for _ in range(3)]
    return remap(text, lambda r: {
        "x": m[0][0] * r["x"] + m[0][1] * r["y"] + m[0][2] * r["z"] + t[0],
        "y": m[1][0] * r["x"] + m[1][1] * r["y"] + m[1][2] * r["z"] + t[1],
        "z": m[2][0] * r["x"] + m[2][1] * r["y"] + m[2][2] * r["z"] + t[2]})


def displace(text: str, seqs, vector) -> str:
    chosen = set(seqs)
    return remap(text, lambda r: {"x": r["x"] + vector[0], "y": r["y"] + vector[1], "z": r["z"] + vector[2]}
                 if r["seq"] in chosen else None)


def to_alanine(text: str, seq: int) -> str:
    def fn(r):
        if r["seq"] != seq or r["chain"] != "A":
            return None
        return {"res_name": "ALA"} if r["name"] in BACKBONE_AND_CB else False
    return remap(text, fn)


def renumber(text: str, by: int, start: int = -10 ** 9) -> str:
    return remap(text, lambda r: {"seq": r["seq"] + by} if r["seq"] >= start else None)


def shifted_by(text: str, vectors: dict, factor: float) -> str:
    """Each residue moved by its own vector (times `factor`); residues without one stay."""
    def fn(r):
        v = vectors.get(r["seq"])
        return None if v is None else {"x": r["x"] + factor * v[0], "y": r["y"] + factor * v[1],
                                       "z": r["z"] + factor * v[2]}
    return remap(text, fn)


def unit(rand: random.Random) -> list:
    v = [rand.random() - 0.5 for _ in range(3)]
    n = math.sqrt(sum(c * c for c in v))
    return [c / n for c in v]


def residue_numbers(text: str) -> list:
    return sorted({int(line[22:26]) for line in text.split("\n") if line.startswith("ATOM  ")})


def to_cif(text: str) -> str:
    """The same atoms as mmCIF, in the columns a predictor writes."""
    cols = ["group_PDB", "id", "type_symbol", "label_atom_id", "label_alt_id", "label_comp_id",
            "label_asym_id", "label_entity_id", "label_seq_id", "pdbx_PDB_ins_code", "Cartn_x",
            "Cartn_y", "Cartn_z", "occupancy", "B_iso_or_equiv", "pdbx_PDB_model_num"]
    lines = ["data_x", "#", "loop_"] + [f"_atom_site.{c}" for c in cols]
    for serial, line in enumerate((l for l in text.split("\n") if is_atom(l)), start=1):
        r = record_of(line)
        element = line[76:78].strip() if len(line) >= 78 and line[76:78].strip() else r["name"][0]
        ins = r["ins"].strip() or "?"
        lines.append(" ".join([line[:6].strip(), str(serial), element, r["name"], ".", r["res_name"], r["chain"],
                               "1", str(r["seq"]), ins, f"{r['x']:.3f}", f"{r['y']:.3f}", f"{r['z']:.3f}",
                               "1.00", "10.00", "1"]))
    lines.append("#")
    return "\n".join(lines) + "\n"


def row_of(result: dict, label: str):
    return next((r for r in result["residues"] if r["label"] == label), None)


def raises(call):
    try:
        call()
    except shift.ShiftError as error:
        return error
    except Exception:       # anything else is a bug, not a refusal
        raise
    return None


# --------------------------------------------------------------- the checks


def test_identical():
    section("identical inputs")
    for name, text, site in (("1ubq", UBQ, 45), ("1cll", CLL, 60)):
        same = shift.compare_mutant({"baseline": [text], "mutant": [text],
                                     "mutated": [{"chain": "A", "number": site}]})
        worst = max(r["ca"] for r in same["residues"])
        worst_sc = max(r["sidechain"] or 0 for r in same["residues"])
        check(f"{name}: every Cα and side-chain shift is ~0", worst < 0.01 and worst_sc < 0.01,
              f"largest {worst:.4f} / {worst_sc:.4f} Å over {len(same['residues'])}")
        check(f"{name}: the verdict says nothing moved, and that one sample each cannot be told from noise",
              "nothing moved" in same["verdict"].lower()
              and "one sample each: a shift here cannot be told from sampling noise" in same["verdict"].lower()
              and same["noise"] is None)
        check(f"{name}: the limits are always in the verdict",
              "not a change in stability, binding or function" in same["verdict"]
              and "none is not evidence of no effect" in same["verdict"]
              and "prediction to check, not a finding" in same["verdict"])
        check(f"{name}: all residues pair", same["pairing"]["paired"] == same["pairing"]["baseline_residues"]
              and same["pairing"]["unpaired"]["baseline_count"] == 0)


def test_displacement():
    section("a known 2.0 Å displacement of residues 20-30, after a random rigid move of the whole")
    for name, text, site in (("1ubq", UBQ, 45), ("1cll", CLL, 100)):
        seqs = list(range(20, 31))
        rand = random.Random(7)
        vector = [2.0 * c for c in unit(rand)]
        mutant = random_rigid(displace(to_alanine(text, site), seqs, vector), 11)
        result = shift.compare_mutant({"baseline": [text], "mutant": [mutant],
                                       "mutated": [{"chain": "A", "number": site}]})
        inside = [r for r in result["residues"] if r["number"] in seqs]
        outside = [r for r in result["residues"] if r["number"] not in seqs]
        ca_err = max(abs(r["ca"] - 2.0) for r in inside)
        sc_err = max(abs(r["sidechain"] - 2.0) for r in inside if r["sidechain"] is not None)
        rest = max(max(r["ca"], r["sidechain"] or 0) for r in outside)
        check(f"{name}: the 11 displaced residues report 2.0 ± 0.1 Å, Cα and side chain",
              len(inside) == 11 and ca_err < 0.1 and sc_err < 0.1, f"worst {ca_err:.3f} / {sc_err:.3f} Å")
        check(f"{name}: the rest reports ~0 (the rigid move is removed)", rest < 0.02, f"{rest:.4f} Å")
        check(f"{name}: the displaced residues were kept out of the core", all(not r["core"] for r in inside)
              and result["core_rmsd"] < 0.02, f"{result['core_residues']} core residues")
        painted = result["values"][row_of(result, f"A{seqs[3]}")["index"]]
        check(f"{name}: the paint array is aligned to the baseline's residues, in absolute Å",
              len(result["values"]) == len(parse(text).residues) and abs(painted - 2.0) < 0.1
              and result["scale"]["max"] == shift.DEFAULTS["scale_max"] and result["scale"]["absolute"] is True,
              f"{len(result['values'])} entries")


def plain_kabsch_error(base_text: str, mutant_text: str, moved: set) -> float:
    """The control: every Cα, plain least squares, then how far the unmoved ones are off."""
    def cas(text):
        s = parse(text)
        return {r.seq: s.coords[next(i for i in range(r.start, r.end + 1) if s.atom_names[i] == "CA")]
                for r in s.residues if r.kind == "protein"}
    a, b = cas(base_text), cas(mutant_text)
    keys = [k for k in a if k in b]
    moving, fixed = [list(b[k]) for k in keys], [list(a[k]) for k in keys]
    matrix, _, _ = kabsch_rotation(moving, fixed)
    mc = [sum(p[i] for p in moving) / len(moving) for i in range(3)]
    fc = [sum(p[i] for p in fixed) / len(fixed) for i in range(3)]
    worst = 0.0
    for k, p, q in zip(keys, moving, fixed):
        if k in moved:
            continue
        d = [p[i] - mc[i] for i in range(3)]
        r = [sum(matrix[row][c] * d[c] for c in range(3)) + fc[row] for row in range(3)]
        worst = max(worst, math.dist(r, q))
    return worst


def test_outliers():
    section("30% of the residues displaced by 5 Å: an outlier-robust fit")
    for name, text, site in (("1ubq", UBQ, 45), ("1cll", CLL, 100)):
        numbers = residue_numbers(text)
        count = round(0.3 * len(numbers))
        vector = [5 * c for c in unit(random.Random(3))]
        rand = random.Random(21)
        pool = [n for n in numbers if n != site]
        rand.shuffle(pool)
        for kind, moved in (("a contiguous block", set(numbers[:count])), ("a scatter", set(pool[:count]))):
            moved.discard(site)
            mutant = random_rigid(displace(to_alanine(text, site), sorted(moved), vector), 5)
            result = shift.compare_mutant({"baseline": [text], "mutant": [mutant],
                                           "mutated": [{"chain": "A", "number": site}]})
            still = [r for r in result["residues"] if r["number"] not in moved]
            shifted = [r for r in result["residues"] if r["number"] in moved]
            still_worst = max(r["ca"] for r in still)
            moved_err = max(abs(r["ca"] - 5.0) for r in shifted)
            plain = plain_kabsch_error(text, mutant, moved)
            check(f"{name}, {kind} ({len(moved)} of {len(numbers)}): the unmoved residues still report ~0, "
                  "the moved ones 5.0 Å", still_worst < 0.05 and moved_err < 0.1,
                  f"unmoved worst {still_worst:.4f}, moved error {moved_err:.3f} Å")
            check(f"{name}, {kind}: CONTROL, plain Kabsch on the same inputs puts the unmoved residues far off",
                  plain > 0.5, f"plain Kabsch worst {plain:.2f} Å")
    rand = random.Random(61)
    wobble = {n: [0.4 * c for c in unit(rand)] for n in residue_numbers(UBQ)}
    noisy = random_rigid(displace(shifted_by(to_alanine(UBQ, 45), wobble, 1.0), range(20, 26), [0, 2.0, 0]), 9)
    result = shift.compare_mutant({"baseline": [UBQ], "mutant": [noisy], "mutated": SITE})
    inside = [r for r in result["residues"] if 20 <= r["number"] <= 25]
    outside = [r for r in result["residues"] if not 20 <= r["number"] <= 25]
    check("ubiquitin with 0.4 Å of noise on every residue: most of it is still the core, the displaced stretch "
          "is found at ~2 Å and the rest stays under 1 Å",
          result["core"]["fraction"] > 0.8 and all(1.4 < r["ca"] < 2.6 for r in inside)
          and max(r["ca"] for r in outside) < 1.0,
          f"core {result['core_residues']}/{result['core']['candidates']}, rest up to {max(r['ca'] for r in outside)} Å")
    rand = random.Random(99)
    fixed = [[rand.random() * 40 for _ in range(3)] for _ in range(60)]
    moving = [[p[0] + 4, p[1] + 3, p[2]] if i < 18 else list(p) for i, p in enumerate(fixed)]
    fit = shift.robust_superpose(moving, fixed, list(range(60)))
    check("robust_superpose recovers the 42 undisturbed points of 60 when 18 are displaced 5 Å",
          len(fit["inliers"]) == 42 and all(i >= 18 for i in fit["inliers"]) and fit["rms"] < 1e-9
          and fit["converged"], f"{len(fit['inliers'])} kept, {fit['iterations']} passes")


def test_noise():
    section("two wild-type samples: the noise floor")
    rand = random.Random(41)
    noisy = set(range(10, 21))
    jitter = {n: [(1.2 if n in noisy else 0.1) * c for c in unit(rand)] for n in residue_numbers(UBQ)}
    second = shifted_by(UBQ, jitter, 1.0)
    mutant = to_alanine(UBQ, 45)
    for n, size in ((15, 1.0), (50, 1.0), (60, 0.3), (35, 3.0)):
        mutant = displace(mutant, [n], [size * c for c in unit(rand)])
    mutant = random_rigid(mutant, 17)
    request = {"baseline": [UBQ, second], "mutant": [mutant], "mutated": SITE}
    result = shift.compare_mutant(request)
    moved = [r["label"] for r in result["moved"]["local"] + result["moved"]["distal"]]
    check("a noise estimate exists and echoes its formula", result["noise"] and result["noise"]["samples"] == 2
          and "max(2 * max(spread_i" in result["noise"]["formula"])
    check("the floor in the noisy stretch is k × the sample-to-sample distance, in the quiet stretch the minimum",
          abs(row_of(result, "A15")["floor"] - 2.4) < 0.15 and row_of(result, "A50")["floor"] == 0.5,
          f"{row_of(result, 'A15')['floor']} / {row_of(result, 'A50')['floor']} Å")
    check("a 1.0 Å displacement inside the noisy stretch is NOT in `moved`; the same in the quiet stretch IS",
          "A15" not in moved and "A50" in moved and "A60" not in moved and "A35" in moved,
          f"moved: {', '.join(moved)}")
    check("the verdict is the calibrated one", "cannot be told from sampling noise" not in result["verdict"]
          and "wild-type sampling spread" in result["verdict"])
    flat = shift.compare_mutant(request, {"noise_k": 0, "noise_min": 0})
    flat_moved = [r["label"] for r in flat["moved"]["local"] + flat["moved"]["distal"]]
    check("CONTROL: with the floor removed the noisy-stretch displacement is flagged",
          "A15" in flat_moved and "A60" in flat_moved and len(flat_moved) > len(moved),
          f"{len(flat_moved)} flagged against {len(moved)}")
    mutant2 = shifted_by(mutant, jitter, -0.5)
    four = shift.compare_mutant({"baseline": [UBQ, second], "mutant": [mutant, mutant2], "mutated": SITE})
    check("two and two: mean-vs-mean, floor × sqrt(1/2 + 1/2)", four["basis"] == "mean_vs_mean"
          and four["comparisons"]["mean_vs_mean"]["balanced"] is True
          and abs(row_of(four, "A15")["floor"] - 2 * 1.2 / math.sqrt(2)) < 0.15)
    lop = shift.compare_mutant({"baseline": [UBQ], "mutant": [mutant, mutant2], "mutated": SITE})
    check("one wild-type sample and two mutant samples: unbalanced, no floor, says so",
          lop["basis"] == "best_vs_best" and lop["comparisons"]["mean_vs_mean"]["balanced"] is False
          and lop["noise"] is None and "one wild-type sample" in lop["verdict"].lower())


def test_site_and_pairing():
    section("the mutated site, and numbering that does not match")
    mutant = random_rigid(to_alanine(UBQ, 45), 23)
    result = shift.compare_mutant({"baseline": [UBQ], "mutant": [mutant], "mutated": SITE})
    site = row_of(result, "A45")
    check("a site that changes type pairs; its side-chain shift is null and the row says why",
          site["name"] == "PHE" and site["mutant_name"] == "ALA" and site["sidechain"] is None
          and "PHE -> ALA" in site["sidechain_note"] and result["pairing"]["paired"] == 76)
    check("the differing atoms are named, and the shared CB is compared separately",
          all(n in site["differing_atoms"]["baseline"] for n in ("CG", "CD1", "CD2", "CE1", "CE2", "CZ"))
          and site["sidechain_atoms"] == 1 and site["sidechain_shared"] < 0.01)
    check("the site and everything within the exclusion radius is out of the core",
          not site["core"] and all(not r["core"] for r in result["residues"]
                                   if r["site_distance"] < shift.DEFAULTS["core_exclusion"]))
    check("local is within the shell of the site's CB", all(r["local"] == (r["site_distance"] <= 8.0)
                                                              for r in result["residues"])
          and 1.3 < site["site_distance"] < 1.7)
    wrong = shift.compare_mutant({"baseline": [UBQ], "mutant": [mutant], "mutated": [{"chain": "A", "number": 46}]})
    check("a residue that changed without being declared is left out, named, and warned about",
          any(m["label"] == "A45" and m["baseline"] == "PHE" and m["other"] == "ALA" for m in wrong["pairing"]["mismatched"])
          and row_of(wrong, "A45") is None and wrong["pairing"]["paired"] == 75
          and any("A45" in w and "without being declared" in w for w in wrong["warnings"]))
    check("the verdict counts what could not be compared",
          "1 of 76 baseline residues could not be compared" in wrong["verdict"])
    check("a wild-type file passed as the mutant is flagged",
          "same residue as the wild type" in shift.compare_mutant(
              {"baseline": [UBQ], "mutant": [UBQ], "mutated": SITE})["verdict"])

    everything = raises(lambda: shift.compare_mutant(
        {"baseline": [UBQ], "mutant": [renumber(to_alanine(UBQ, 45), 3)], "mutated": SITE}))
    check("every residue renumbered by +3: refuses, says 'not compared', names the offset",
          everything is not None and "not comparable" in str(everything) and '"not compared", not "no motion"' in str(everything)
          and "+3" in str(everything) and "of 76 residues by chain, number and name" in str(everything),
          str(everything)[:90])
    missing = raises(lambda: shift.compare_mutant({"baseline": [UBQ], "mutant": [renumber(UBQ, 100)], "mutated": SITE}))
    check("a mutant that does not contain the site names it", missing is not None
          and "A45 is missing from mutant 1" in str(missing))
    tail = shift.compare_mutant({"baseline": [UBQ], "mutant": [renumber(to_alanine(UBQ, 45), 2, 60)], "mutated": SITE})
    check("the tail renumbered by +2: the rest is compared, the rest is counted and named, nothing is miscounted",
          45 < tail["pairing"]["paired"] < 63 and tail["pairing"]["unpaired"]["baseline_count"] >= 13
          and "A61" in tail["pairing"]["unpaired"]["baseline"] and tail["pairing"]["isolated_count"] >= 2
          and max(r["ca"] for r in tail["residues"]) < 0.05
          and "could not be compared" in tail["verdict"],
          f"{tail['pairing']['paired']} paired, {tail['pairing']['isolated_count']} dropped as chance matches")

    def with_code(text):
        return remap(text, lambda r: {"ins": "A"} if r["seq"] == 30 else None)
    coded = shift.compare_mutant({"baseline": [with_code(UBQ)], "mutant": [with_code(to_alanine(UBQ, 45))],
                                  "mutated": [{"chain": "A", "number": 30, "insertion": "A"}]})
    check("an insertion code (from PDB text) is part of the key and of the label",
          coded["mutated"][0]["label"] == "A30A" and row_of(coded, "A30A") is not None)
    lost = shift.compare_mutant({"baseline": [with_code(UBQ)], "mutant": [to_alanine(UBQ, 45)], "mutated": SITE})
    check("a residue with the code in one file and not the other does not pair",
          "A30A" in lost["pairing"]["unpaired"]["baseline"] and "A30" in lost["pairing"]["unpaired"]["mutant"])


def test_symmetric_and_inputs():
    section("symmetric side chains, and the ways of handing structures in")
    s = shift.read_structure(UBQ, "ubq")
    tyr = next(r for r in s.residues if r.name == "TYR" and r.kind == "protein")
    atoms = {record_of(l)["name"]: record_of(l) for l in UBQ.split("\n") if is_atom(l) and record_of(l)["seq"] == tyr.seq}
    swap = {"CD1": "CD2", "CD2": "CD1", "CE1": "CE2", "CE2": "CE1"}
    flipped = remap(UBQ, lambda r: ({"x": atoms[swap[r["name"]]]["x"], "y": atoms[swap[r["name"]]]["y"],
                                     "z": atoms[swap[r["name"]]]["z"]}
                                    if r["seq"] == tyr.seq and r["name"] in swap else None))
    raw = math.sqrt(sum(math.dist([atoms[n][k] for k in "xyz"], [atoms[swap[n]][k] for k in "xyz"]) ** 2
                        for n in swap) / 4)
    far = max(r.seq for r in s.residues if r.kind == "protein" and r.seq != tyr.seq)
    result = shift.compare_mutant({"baseline": [UBQ], "mutant": [flipped], "mutated": [{"chain": "A", "number": far}]})
    check(f"TYR {tyr.seq} with its ring labels swapped is not a side-chain shift",
          row_of(result, f"A{tyr.seq}")["sidechain"] < 0.01, f"{row_of(result, f'A{tyr.seq}')['sidechain']} Å")
    check("CONTROL: taken by atom name the same swap is a large shift", raw > 1.0, f"{raw:.2f} Å")

    mutant = random_rigid(displace(to_alanine(UBQ, 45), [20, 21, 22], [2.5, 0, 0]), 4)
    as_text = shift.compare_mutant({"baseline": [UBQ], "mutant": [mutant], "mutated": SITE})
    as_objects = shift.compare_mutant({"baseline": [parse(UBQ)], "mutant": [parse(mutant)], "mutated": SITE})
    check("PDB text and parsed Structure objects give the same answer",
          [r["ca"] for r in as_text["residues"]] == [r["ca"] for r in as_objects["residues"]])
    as_cif = shift.compare_mutant({"baseline": [to_cif(UBQ)], "mutant": [to_cif(mutant)], "mutated": SITE})
    diffs = [abs(a["ca"] - b["ca"]) for a, b in zip(as_text["residues"], as_cif["residues"])]
    check("and mmCIF text (what a predictor writes) gives it too", len(as_cif["residues"]) == 76 and max(diffs) < 1e-3,
          f"largest difference {max(diffs):.5f} Å")

    second = remap(UBQ, lambda r: {"x": r["x"] + 0.3, "y": r["y"] - 0.2, "z": r["z"]} if r["seq"] % 7 == 0 else None)
    ref = shift.compare_mutant({"baseline": [UBQ, second], "mutant": [mutant], "mutated": SITE,
                                "reference": shift.read_structure(UBQ, "crystal")})
    plain = shift.compare_mutant({"baseline": [UBQ, second], "mutant": [mutant], "mutated": SITE})
    check("a reference reports each sample's distance to it, and says it is not the effect of the substitution",
          len(ref["reference"]["baseline"]) == 2 and ref["reference"]["baseline"][0]["ca_rmsd"] < 0.01
          and ref["reference"]["mutant"][0]["ca_rmsd"] > 0.05
          and "not the effect of the substitution" in ref["reference"]["note"])
    check("and changes none of the shifts", [r["ca"] for r in ref["residues"]] == [r["ca"] for r in plain["residues"]])
    odd = shift.compare_mutant({"baseline": [UBQ], "mutant": [mutant], "mutated": SITE,
                                "reference": renumber(UBQ, 7)})
    check("a reference that does not pair is reported in place and stops nothing",
          "error" in odd["reference"]["baseline"][0] and any("reference could not be paired" in w for w in odd["warnings"]))

    section("refusals")
    check("no mutated site is refused by name", "mutated" in str(raises(lambda: shift.compare_mutant(
        {"baseline": [UBQ], "mutant": [UBQ]}))))
    check("a site that is not in the baseline is refused", "A999 is not a protein residue of baseline 1" in str(raises(
        lambda: shift.compare_mutant({"baseline": [UBQ], "mutant": [UBQ], "mutated": [{"chain": "A", "number": 999}]}))))
    check("an unknown option is refused rather than ignored", "unknown option `noise_kay`" in str(raises(
        lambda: shift.compare_mutant({"baseline": [UBQ], "mutant": [UBQ], "mutated": SITE}, {"noise_kay": 3}))))
    check("something that is not a structure is refused", raises(lambda: shift.compare_mutant(
        {"baseline": [42], "mutant": [UBQ], "mutated": SITE})) is not None)
    check("wild-type samples that disagree about the site are refused",
          "wild-type samples must all be the same sequence" in str(raises(lambda: shift.compare_mutant(
              {"baseline": [UBQ, to_alanine(UBQ, 45)], "mutant": [UBQ], "mutated": SITE}))))
    check("two different proteins have no rigid core, and it says so", raises(lambda: shift.compare_mutant(
        {"baseline": [UBQ], "mutant": [CLL], "mutated": SITE})) is not None)


# ------------------------------------------------------- JS against Python


NODE_PROGRAM = """
import { parseStructure } from '%(root)s/web/src/io/load.js';
import { compareMutant, ShiftError } from '%(root)s/web/src/core/shift.js';
let input = '';
process.stdin.setEncoding('utf8');
for await (const chunk of process.stdin) input += chunk;
const cases = JSON.parse(input);
const read = (text, name) => parseStructure(text, name + (text.includes('_atom_site.') ? '.cif' : '.pdb'));
const out = cases.map((c) => {
  try {
    const request = {
      baseline: c.baseline.map((t, i) => read(t, `b${i}`)),
      mutant: c.mutant.map((t, i) => read(t, `m${i}`)),
      mutated: c.mutated,
    };
    if (c.reference) request.reference = read(c.reference, 'crystal');
    return { result: compareMutant(request, c.options || {}) };
  } catch (error) {
    return { error: String(error.message), refusal: error instanceof ShiftError };
  }
});
console.log(JSON.stringify(out));
"""


# The one field the two parsers legitimately disagree about: the JavaScript PDB reader
# takes a structure's name from its HEADER record and the Python one is told it.
IGNORED = {".reference.name"}


def differences(a, b, path="", tolerance=1e-3, out=None) -> list:
    """Where two replies differ: numbers to `tolerance`, everything else exactly."""
    out = [] if out is None else out
    if len(out) >= 8 or path in IGNORED:
        return out
    numeric = (int, float)
    if isinstance(a, numeric) and isinstance(b, numeric) and not isinstance(a, bool) and not isinstance(b, bool):
        if abs(a - b) > tolerance:
            out.append(f"{path}: {a} vs {b}")
    elif isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                out.append(f"{path}.{key}: only in {'python' if key in a else 'js'}")
            else:
                differences(a[key], b[key], f"{path}.{key}", tolerance, out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: length {len(a)} vs {len(b)}")
        else:
            for i, (x, y) in enumerate(zip(a, b)):
                differences(x, y, f"{path}[{i}]", tolerance, out)
    elif a != b:
        out.append(f"{path}: {str(a)[:70]!r} vs {str(b)[:70]!r}")
    return out


def cross_cases() -> list:
    """The same inputs as above, as data: JS and Python are handed identical text."""
    cases = []

    def add(label, baseline, mutant, mutated=None, options=None, reference=None):
        cases.append({"label": label, "baseline": baseline, "mutant": mutant, "mutated": mutated or SITE,
                      "options": options or {}, "reference": reference})

    add("identical", [UBQ], [UBQ])
    vector = [2.0 * c for c in unit(random.Random(7))]
    add("a 2 Å displacement after a rigid move", [UBQ],
        [random_rigid(displace(to_alanine(UBQ, 45), range(20, 31), vector), 11)])
    add("the same, on calmodulin", [CLL], [random_rigid(displace(to_alanine(CLL, 100), range(20, 31), vector), 11)],
        [{"chain": "A", "number": 100}])
    block = set(residue_numbers(CLL)[:43]) - {100}
    add("a 5 Å block on calmodulin", [CLL],
        [random_rigid(displace(to_alanine(CLL, 100), sorted(block), [5 * c for c in unit(random.Random(3))]), 5)],
        [{"chain": "A", "number": 100}])
    scatter = random.Random(21)
    pool = [n for n in residue_numbers(UBQ) if n != 45]
    scatter.shuffle(pool)
    add("a 5 Å scatter on ubiquitin", [UBQ],
        [random_rigid(displace(to_alanine(UBQ, 45), pool[:23], [5 * c for c in unit(random.Random(3))]), 5)])
    rand = random.Random(41)
    jitter = {n: [(1.2 if 10 <= n <= 20 else 0.1) * c for c in unit(rand)] for n in residue_numbers(UBQ)}
    second = shifted_by(UBQ, jitter, 1.0)
    mutant = to_alanine(UBQ, 45)
    for n, size in ((15, 1.0), (50, 1.0), (60, 0.3), (35, 3.0)):
        mutant = displace(mutant, [n], [size * c for c in unit(rand)])
    mutant = random_rigid(mutant, 17)
    mutant2 = shifted_by(mutant, jitter, -0.5)
    add("two wild-type samples, one mutant", [UBQ, second], [mutant])
    add("two and two (mean against mean)", [UBQ, second], [mutant, mutant2])
    add("one wild type, two mutants", [UBQ], [mutant, mutant2])
    add("no floor", [UBQ, second], [mutant], options={"noise_k": 0, "noise_min": 0})
    add("a wider shell and a stricter core", [UBQ, second], [mutant], options={"shell": 12, "core_cutoff_floor": 0.6})
    add("mutated site declared wrongly", [UBQ], [to_alanine(UBQ, 45)], [{"chain": "A", "number": 46}])
    add("the tail renumbered", [UBQ], [renumber(to_alanine(UBQ, 45), 2, 60)])
    add("everything renumbered", [UBQ], [renumber(to_alanine(UBQ, 45), 3)])
    add("a site the mutant does not have", [UBQ], [renumber(UBQ, 100)])
    s = shift.read_structure(UBQ, "x")
    tyr = next(r for r in s.residues if r.name == "TYR")
    atoms = {record_of(l)["name"]: record_of(l) for l in UBQ.split("\n") if is_atom(l) and record_of(l)["seq"] == tyr.seq}
    swap = {"CD1": "CD2", "CD2": "CD1", "CE1": "CE2", "CE2": "CE1"}
    flipped = remap(UBQ, lambda r: ({k: atoms[swap[r["name"]]][k] for k in "xyz"}
                                    if r["seq"] == tyr.seq and r["name"] in swap else None))
    add("a flipped ring", [UBQ], [flipped], [{"chain": "A", "number": 76}])
    coded = lambda t: remap(t, lambda r: {"ins": "A"} if r["seq"] == 30 else None)  # noqa: E731
    add("an insertion code", [coded(UBQ)], [coded(to_alanine(UBQ, 45))], [{"chain": "A", "number": 30, "insertion": "A"}])
    add("mmCIF in, mmCIF out", [to_cif(UBQ)], [to_cif(random_rigid(displace(to_alanine(UBQ, 45), [20, 21], [2, 0, 0]), 4))])
    add("a reference", [UBQ, second], [mutant], reference=UBQ)
    add("a reference that does not pair", [UBQ], [mutant], reference=renumber(UBQ, 7))
    add("calmodulin with calcium ions in the files", [CLL, random_rigid(CLL, 2)], [random_rigid(to_alanine(CLL, 100), 3)],
        [{"chain": "A", "number": 100}])
    return cases


def run_node(cases: list):
    node = headless.node_binary()
    program = NODE_PROGRAM % {"root": ROOT.as_posix()}
    done = subprocess.run([node, "--input-type=module", "-e", program], input=json.dumps(cases),
                          capture_output=True, text=True, timeout=300, cwd=str(ROOT))
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[:600])
    return json.loads(done.stdout)


def python_side(case: dict) -> dict:
    reference = shift.read_structure(case["reference"], "crystal") if case["reference"] else None
    request = {"baseline": case["baseline"], "mutant": case["mutant"], "mutated": case["mutated"]}
    if reference is not None:
        request["reference"] = reference
    try:
        return {"result": shift.compare_mutant(request, case["options"])}
    except shift.ShiftError as error:
        return {"error": str(error), "refusal": True}


def test_against_javascript():
    section("the JavaScript and the Python give the same answer on the same files")
    ready, why = headless.available()
    if not ready:
        print(f"       skipping: {why}")
        return
    cases = cross_cases()
    js = run_node(cases)
    check("node answered every case", len(js) == len(cases))
    for case, theirs in zip(cases, js):
        mine = python_side(case)
        if "result" in mine and "result" in theirs:
            found = differences(mine["result"], theirs["result"])
            check(f"{case['label']}: same keys, same numbers (1e-3 Å), same words",
                  not found, "; ".join(found[:3]) or f"{len(mine['result']['residues'])} residues")
        else:
            same = "error" in mine and "error" in theirs and mine["error"] == theirs["error"]
            check(f"{case['label']}: both refuse, in the same words", same,
                  f"python: {mine.get('error', 'answered')[:60]} | js: {theirs.get('error', 'answered')[:60]}")
    answered = [t for t in js if "result" in t]
    refused = [t for t in js if "error" in t]
    check("the cross-check covers both answers and refusals", len(answered) >= 15 and len(refused) >= 2,
          f"{len(answered)} answers, {len(refused)} refusals")


def main() -> int:
    test_identical()
    test_displacement()
    test_outliers()
    test_noise()
    test_site_and_pairing()
    test_symmetric_and_inputs()
    test_against_javascript()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
