#!/usr/bin/env python3
"""Scan every entry in the manifest and write its descriptors.

    python3 benchmarks/run.py              # run or finish everything
    python3 benchmarks/run.py 8zz0_pomab   # one entry
    python3 benchmarks/run.py --redo       # throw away the points and rescan

A 5-degree scan: 72 angles, rise 0, the geometric backend. Those numbers are
fixed here rather than offered as options, because the point of the file is a
baseline that later runs can be compared against, and a baseline whose step
depends on an argument is not one.

Resumable in the same way `proteincad.landscape` is, and for the same reason:
each scored angle is appended to `results/<id>.points.ndjson` as it finishes, so
a run that is interrupted continues from the angles that are not in the file
rather than from the beginning.

THE SCAN DOES NOT MOVE ANYTHING. `landscape.scan` turns the rotor about the
axis by each angle in turn, starting from the coordinates it was given, and the
rotation at angle 0 is the identity. So angle 0 is the pose as deposited, and
`descriptors()["deposited"]["rank"]` is a real measurement of where the
deposited orientation sits in its own landscape. Nothing is superposed, docked
or minimised first. For a control there is no deposited pose to speak of -- the
parts were placed by a rule, not by nature -- so the rank is written as null
rather than as the 1-to-72 number the descriptor computes regardless.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from common import (CACHE, RESULTS, check_entry, expected_period_of, load_manifest,
                    result_path, structure_path)

from proteincad import landscape as L
from proteincad.structure import parse

STEP = 5.0           # degrees
BACKEND = "geometric"
RISES = (0.0,)
SLOW_SECONDS = 600   # the point at which the brief says to stop and ask


def points_path(entry: dict) -> Path:
    return RESULTS / f"{entry['id']}.points.ndjson"


def scan_one(entry: dict, redo: bool = False) -> dict:
    """Scan one entry, resuming whatever is already on disk."""
    structure = structure_path(entry)
    if not structure.is_file():
        raise L.LandscapeError(f"no structure at {structure.name}; run fetch.py first")

    parsed = parse(structure.read_text(), name=entry["id"])
    rotor, axle = L.split(parsed, entry["rotor_chains"], entry["axle_chains"])

    # The axis is measured from the structure as it stands. `axis_mode` in the
    # manifest overrides it for the handful of entries where the two components
    # have no symmetry to agree on; it is recorded in the result either way.
    override = L.axis_for_mode(entry["axis_mode"], rotor, axle) if entry.get("axis_mode") else None
    axis = L.detect_axis(rotor, axle, override)

    path = points_path(entry)
    if redo and path.is_file():
        path.unlink()
    done = {row["angle"]: row for row in L.done_angles(path)}
    angles = L.angle_list(STEP)
    todo = [a for a in angles if a not in done]

    started = time.time()
    with path.open("a", buffering=1) as sink:
        for row in L.scan(rotor, axle, axis, todo, RISES, BACKEND):
            done[row["angle"]] = row
            sink.write(json.dumps(row) + "\n")
    elapsed = time.time() - started

    points = [done[a] for a in sorted(done)]
    expected = expected_period_of(entry)
    found = L.descriptors(points, expected)

    # What the benchmark reads, kept apart from what the scorer said. The
    # descriptors below are verbatim; everything this file decides is in here,
    # so a reader can tell the measurement from the bookkeeping.
    is_positive = entry["class"] == "positive"
    deposited = found.get("deposited") or {}
    benchmark = {
        "id": entry["id"],
        "class": entry["class"],
        "pdb_id": entry.get("pdb_id"),
        "provenance": entry.get("provenance"),
        "control_rule": entry.get("control_rule"),
        "fold_source": entry["fold_source"],
        "rotor_fold": entry.get("rotor_fold"),
        "axle_fold": entry.get("axle_fold"),
        "expected_period": expected or None,
        # Only an entry whose folds came from outside this codebase can be in
        # the period statistic, and only if the scan could see the period at
        # all -- `period_resolvable` is the descriptor's own answer to that.
        "period_counts": bool(expected) and entry["fold_source"] == "annotated"
                         and bool(found.get("period_resolvable")),
        "period_matches": bool(found.get("period_matches_symmetry")),
        # The share of the curve's power sitting at the order symmetry forces.
        # Reported beside the strict yes/no because the two answer different
        # questions: `period_matches` asks whether the landscape repeats
        # EXACTLY a period apart, which a structure refined without imposed
        # symmetry will fail even when the forced order plainly dominates its
        # spectrum. Both come straight from descriptors(); neither is tuned.
        "expected_period_power": found.get("expected_period_power"),
        # How far the rotor's own chains miss being an exact Cn, in degrees,
        # as proteinCAD's axis detector measures it. Not used for any fold --
        # it is the explanation for the line above, not an input to it.
        "rotor_spread_deg": axis.get("spread"),
        # Null for a control, and null rather than absent, so an aggregate that
        # forgets to check the class gets a TypeError and not a wrong number.
        "deposited_rank": deposited.get("rank") if is_positive else None,
        "deposited_of": deposited.get("of") if is_positive else None,
        "deposited_is_minimum": deposited.get("is_minimum") if is_positive else None,
        "barrier_mean": found.get("barrier_mean"),
        "clash_free_fraction": found.get("clash_free_fraction"),
        "range": found.get("range"),
        # For a control: whether the axle actually fits down the ring's bore,
        # measured when it was built. A pair with no clearance clashes at every
        # angle, so its landscape is a steric wall and its clash-free fraction
        # is zero by geometry rather than by scoring.
        "fit": json.loads((CACHE / f"{entry['id']}.fit.json").read_text())
               if (CACHE / f"{entry['id']}.fit.json").is_file() else None,
        "seconds": round(elapsed, 1),
        "scanned_now": len(todo),
        "slow": elapsed > SLOW_SECONDS,
    }
    return {
        "benchmark": benchmark,
        "scan": {"step": STEP, "angles": len(angles), "rises": list(RISES),
                 "backend": BACKEND,
                 "rotor_chains": entry["rotor_chains"], "rotor_atoms": rotor.count,
                 "axle_chains": entry["axle_chains"], "axle_atoms": axle.count},
        "axis": axis,
        "descriptors": found,
    }


def main(argv: list[str]) -> int:
    redo = "--redo" in argv
    wanted = [a for a in argv if not a.startswith("--")]
    entries = load_manifest()
    if wanted:
        entries = [e for e in entries if e.get("id") in wanted]
        if not entries:
            print(f"no entry called {', '.join(wanted)}", file=sys.stderr)
            return 2

    RESULTS.mkdir(parents=True, exist_ok=True)
    failed = slow = 0
    for entry in entries:
        name = entry.get("id", "(no id)")
        problems = check_entry(entry)
        if problems:
            print(f"  ✗ {name}: {'; '.join(problems)}")
            failed += 1
            continue
        try:
            result = scan_one(entry, redo)
        except (L.LandscapeError, ValueError, OSError) as error:
            print(f"  ✗ {name}: {error}")
            failed += 1
            continue
        result_path(entry).write_text(json.dumps(result, indent=2))
        mark = result["benchmark"]
        if mark["slow"]:
            slow += 1
        rank = mark["deposited_rank"]
        print(f"  ✓ {name:<28} {mark['seconds']:>6.1f}s  "
              f"period {mark['expected_period'] or '-':>5}/{result['descriptors'].get('period', 0):<6} "
              f"rank {rank if rank is not None else '-':>4}/{mark['deposited_of'] or '-':<4} "
              f"clash-free {mark['clash_free_fraction']}")
    print(f"\n{len(entries) - failed} scanned, {failed} failed")
    if slow:
        print(f"{slow} scan(s) took over {SLOW_SECONDS // 60} minutes — the brief says "
              "to stop and ask about those.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
