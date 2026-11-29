#!/usr/bin/env python3
"""Read every result and emit results/table.md and results/summary.json.

    python3 benchmarks/aggregate.py

Three numbers, and each is defined here rather than left to the reader.

PERIOD-MATCH RATE. Of the entries whose rotor and axle folds both came from an
annotation outside this codebase, and whose expected period the scan could
actually see, the share where the measured period equals the one symmetry
forces. Entries excluded for either reason are counted and reported separately:
"the test was not run" and "the test failed" are different results and a single
percentage that mixes them is not worth printing.

DEPOSITED RANK PERCENTILE. Where the as-deposited orientation sits in its own
landscape, as 100 x (rank - 1) / (samples - 1). Zero means the deposited pose
scored better than every other angle on the turn; fifty means the scorer put
half the turn below it. Positives only -- a control has no deposited pose and
its rank is null, which is checked for rather than assumed.

SEPARATION. Medians for each class, and the rank-based probability that a
positive beats a control on that measure: the Mann-Whitney statistic, which is
the area under the ROC curve, computed with ties counted as a half. 1.0 is
perfect separation, 0.5 is none, and below 0.5 means the measure runs the other
way. Chosen because it assumes nothing about the distributions and barely
anything about the sample size, both of which matter at twenty-odd entries.
"""

from __future__ import annotations

import json
import statistics
import sys

from common import RESULTS, load_manifest, read_json, result_path


def auc(positives: list[float], controls: list[float]) -> float | None:
    """P(a random positive > a random control), ties counted as a half."""
    if not positives or not controls:
        return None
    wins = sum((1.0 if p > c else 0.5 if p == c else 0.0)
               for p in positives for c in controls)
    return round(wins / (len(positives) * len(controls)), 4)


def summarise(rows: list[dict]) -> dict:
    positives = [r for r in rows if r["class"] == "positive"]
    controls = [r for r in rows if r["class"] == "control"]

    # --- the period test, and who was eligible for it ------------------------
    counted = [r for r in positives if r["period_counts"]]
    matched = [r for r in counted if r["period_matches"]]
    unverified = [r for r in positives if r["fold_source"] != "annotated"]
    unresolvable = [r for r in positives
                    if r["fold_source"] == "annotated" and r.get("expected_period")
                    and not r["period_counts"]]

    # --- where the deposited pose sits --------------------------------------
    percentiles = []
    for row in positives:
        rank, of = row.get("deposited_rank"), row.get("deposited_of")
        if rank is None or not of or of < 2:
            continue
        percentiles.append(100.0 * (rank - 1) / (of - 1))
    at_bottom = [r for r in positives if r.get("deposited_rank") == 1]

    separation = {}
    for measure in ("barrier_mean", "clash_free_fraction"):
        p = [r[measure] for r in positives if r.get(measure) is not None]
        c = [r[measure] for r in controls if r.get(measure) is not None]
        separation[measure] = {
            "positive_median": round(statistics.median(p), 4) if p else None,
            "control_median": round(statistics.median(c), 4) if c else None,
            "positive_n": len(p), "control_n": len(c),
            "auc_positive_over_control": auc(p, c),
        }

    powers = [r["expected_period_power"] for r in positives
              if r.get("expected_period_power") is not None]
    return {
        "entries": len(rows),
        "positives": len(positives),
        "controls": len(controls),
        "period_match": {
            "rate": round(len(matched) / len(counted), 4) if counted else None,
            "matched": len(matched),
            "counted": len(counted),
            "excluded_unverified_fold": len(unverified),
            "excluded_not_resolvable_at_step": len(unresolvable),
            "note": "entries whose folds are unverified, or whose expected period is "
                    "not a whole number of scan steps, are excluded rather than "
                    "counted as failures",
        },
        # The graded version of the same question. A deposited structure is
        # rarely EXACTLY symmetric, so the strict period test mostly measures
        # that fact; the share of spectral power at the forced order says how
        # much of the forced periodicity survives the asymmetry.
        "power_at_forced_order": {
            "median": round(statistics.median(powers), 4) if powers else None,
            "n": len(powers),
            "definition": "descriptors()['expected_period_power']: the fraction of the "
                          "mean-removed curve's power at order 360/expected_period",
        },
        "deposited_rank_percentile": {
            "median": round(statistics.median(percentiles), 2) if percentiles else None,
            "n": len(percentiles),
            "at_global_minimum": len(at_bottom),
            "definition": "100 * (rank - 1) / (samples - 1); 0 is the best angle on the turn",
        },
        "separation": separation,
    }


def table(rows: list[dict]) -> str:
    head = ("| id | class | source | rotor | axle | folds | expected | measured | "
            "period | power | spread | rank | %ile | barrier mean | clash-free | s |")
    rule = "|" + "---|" * 16
    lines = [head, rule]
    for row in sorted(rows, key=lambda r: (r["class"], r["id"])):
        rank, of = row.get("deposited_rank"), row.get("deposited_of")
        percentile = ("—" if rank is None or not of or of < 2
                      else f"{100.0 * (rank - 1) / (of - 1):.0f}")
        if not row["period_counts"]:
            verdict = "not tested"
        else:
            verdict = "match" if row["period_matches"] else "MISMATCH"
        folds = (f"{row.get('rotor_fold') or '?'}/{row.get('axle_fold') or '?'}"
                 if row["fold_source"] == "annotated" else "unverified")
        lines.append(
            f"| {row['id']} | {row['class']} | {row.get('pdb_id') or row.get('control_rule') or '—'} "
            f"| {row['rotor_atoms']} | {row['axle_atoms']} | {folds} "
            f"| {row.get('expected_period') or '—'} | {row.get('measured_period')} | {verdict} "
            f"| {row.get('expected_period_power') if row.get('expected_period_power') is not None else '—'} "
            f"| {row.get('rotor_spread_deg') if row.get('rotor_spread_deg') is not None else '—'} "
            f"| {rank if rank is not None else '—'}/{of or '—'} | {percentile} "
            f"| {row.get('barrier_mean')} | {row.get('clash_free_fraction')} "
            f"| {row.get('seconds')} |")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    rows = []
    missing = []
    for entry in load_manifest():
        found = read_json(result_path(entry))
        if not found:
            missing.append(entry["id"])
            continue
        row = dict(found["benchmark"])
        row["rotor_atoms"] = found["scan"]["rotor_atoms"]
        row["axle_atoms"] = found["scan"]["axle_atoms"]
        row["measured_period"] = found["descriptors"].get("period")
        row["axis_source"] = found["axis"].get("source")
        row["expected_period_power"] = found["benchmark"].get("expected_period_power")
        row["rotor_spread_deg"] = found["benchmark"].get("rotor_spread_deg")
        rows.append(row)

    if not rows:
        print("no results yet — run run.py first", file=sys.stderr)
        return 1

    summary = summarise(rows)
    summary["missing_results"] = missing
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "summary.json").write_text(json.dumps(summary, indent=2))
    (RESULTS / "table.md").write_text(table(rows) + "\n")

    print(f"{summary['entries']} entries "
          f"({summary['positives']} positive, {summary['controls']} control)")
    period = summary["period_match"]
    print(f"period match: {period['matched']}/{period['counted']}"
          f"{'' if not period['counted'] else f'  ({period['rate']:.0%})'}"
          f"   [{period['excluded_not_resolvable_at_step']} not resolvable at this step, "
          f"{period['excluded_unverified_fold']} unverified folds]")
    rank = summary["deposited_rank_percentile"]
    power = summary["power_at_forced_order"]
    print(f"power at the forced order: median {power['median']} over {power['n']} positives")
    print(f"deposited rank percentile: median {rank['median']} over {rank['n']} positives; "
          f"{rank['at_global_minimum']} sit at the global minimum")
    for measure, detail in summary["separation"].items():
        print(f"{measure}: positive {detail['positive_median']} vs control "
              f"{detail['control_median']}, AUC {detail['auc_positive_over_control']}")
    if missing:
        print(f"\nno result for: {', '.join(missing)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
