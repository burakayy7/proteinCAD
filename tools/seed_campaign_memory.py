"""Seed campaigns/rotary-motor from the October agent campaigns. Run once.

    python3 tools/seed_campaign_memory.py

Reads data/agents/*/events.ndjson, which is gitignored, so this only runs where
that history is. It refuses to touch a campaign that already exists.

Every imported run is `unrecorded`: the history never says which code ran, so
these are journaled and none of them reaches the ledger.

The repository is public and the history is not. Only the fields named below are
copied: no goal text, prompts, sequences, notes or error output.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import design, headless, notebook as nb            # noqa: E402

NAME = "rotary-motor"
GOAL = """id: rotary-motor
goal: "A de novo protein rotary motor: a rotor, an axle, and eventually a stator"
metric: rmsd_to_backbone
better: lower
"""

ARGUMENTS = ("engine", "mode", "length_min", "length_max", "num_designs", "seed",
             "crop_radius", "chains", "tie", "fold_top")
OPTIONS = ("steps", "symmetry", "noiseScale", "checkpoint", "guidingPotentials",
           "guideScale", "guideDecay", "oligIntraAll", "oligInterAll",
           "oligCustomContact", "partialT", "provideSeq", "alignMotif",
           "deterministic", "designStartNum", "modelOnlyNeighbors")
METRICS = ("plddt", "ptm", "rmsd_to_backbone", "motif_rmsd", "mpnn_score", "folded")
# Metrics are those of the first design a job lists. pLDDT is as reported: out of
# 100 from the fold check, out of 1 from ESM3.

# Why a job failed, where the saved error is only its length. These were read
# from the agent's own notes, so they are its account rather than a traceback.
NOTED = {
    ("def0c890b6654758", 2): "SVD did not converge (agent note)",
    ("def0c890b6654758", 3): "SVD did not converge, align_motif off (agent note)",
    ("f44b2511ae4b4113", 2): "length range not divisible by symmetry (agent note)",
    ("f44b2511ae4b4113", 3): "TypeError stacking guiding potentials (agent note)",
    ("ba5ff78172b14177", 3): "chain-qualified provideSeq rejected (agent note)",
    ("ba5ff78172b14177", 5): "ESM3 weights not cached (agent note)",
    ("8eb82f4596744f74", 1): "ESM3 weights not cached (agent note)",
    ("8eb82f4596744f74", 2): "ESM3 weights not cached (agent note)",
    ("8eb82f4596744f74", 7): "ESM3 weights not cached (agent note)",
    ("8eb82f4596744f74", 8): "ESM3 weights not cached (agent note)",
}
# Errors short enough to have been saved whole.
SAVED = (("complex holds only the binder", "refused: complex holds only the binder"),
         ("jobs for today", "refused: daily job limit"),
         ("60 minute limit", "stopped at the 60 minute limit"))


def stamp(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def rebuilt_hash(args: dict, recorded: dict) -> str | None:
    """The spec hash of an old design job, only where it can be shown right.

    That means a job designed from nothing: the saved spec is then whole. With a
    target, the cropped coordinates were not saved and cannot be checked.
    """
    if args.get("file") or not recorded:
        return None
    low = int(args.get("length_min") or 60)
    settings = {"lengthMin": low, "lengthMax": int(args.get("length_max") or low),
                "numDesigns": int(args.get("num_designs") or 1),
                "seed": int(args.get("seed") or 0), "cropRadius": 12.0, "contigs": "",
                "includeLigands": False, "ligand": "", "model": args.get("runner"),
                "options": args.get("options") or {}}
    try:
        built = headless.spec("", name="de-novo.pdb", engine=args.get("engine") or "rfdiffusion",
                              mode=args.get("mode"), label=f"de novo {args.get('mode')}",
                              settings=settings)
        spec = design.validate_spec(built["spec"])
    except (ValueError, headless.HeadlessError):
        return None
    keys = ("kind", "mode", "model", "binder", "run", "volume")
    if any(spec.get(k) != recorded.get(k) for k in keys):
        return None
    if spec.get("engine") != recorded.get("engine", spec.get("engine")):
        return None
    return nb.spec_digest(spec)


def attempts(path: Path):
    """Each cloud job submitted in one agent campaign, with how it ended."""
    events = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    calls = {e["call_id"]: e for e in events if e.get("type") == "call"}
    latest, found = {}, []      # job numbers restart, so the latest submit owns one
    for event in events:
        result = event.get("result")
        if event.get("type") != "result" or not isinstance(result, dict):
            continue
        name = event.get("name")
        if name in ("submit_design", "fold_design") and event.get("ok") and "job" in result:
            attempt = {"seq": event["seq"], "at": event["at"], "tool": name,
                       "args": calls.get(event["call_id"], {}).get("arguments") or {},
                       "spec": result.get("spec"), "runner": result.get("runner"),
                       "job": result["job"], "end": None}
            latest[result["job"]] = attempt
            found.append(attempt)
        elif name in ("wait_for", "job_status") and result.get("id") in latest \
                and result.get("status") in ("done", "failed", "cancelled"):
            latest[result["id"]]["end"] = result
    return [a for a in found if a["runner"] == "cloud"]


def draft(agent: str, attempt: dict) -> dict:
    args, end = attempt["args"], attempt["end"]
    inputs = {k: args[k] for k in ARGUMENTS if k in args}
    options = {k: v for k, v in (args.get("options") or {}).items() if k in OPTIONS}
    if options:
        inputs["options"] = options
    if args.get("file"):
        inputs["file"] = args["file"]
    if args.get("site"):
        inputs["site"] = args["site"]
    inputs["runner"] = "cloud"
    inputs["history"] = f"data/agents/{agent}/events.ndjson#seq={attempt['seq']}"

    outputs, verdict = {"job_status": "never reported"}, None
    if end:
        designs = end.get("designs") or []
        outputs = {"job_status": end["status"], "designs": len(designs)}
        if end.get("elapsed") is not None:
            outputs["elapsed_s"] = end["elapsed"]
        if designs:
            first = designs[0].get("metrics") or {}
            outputs.update({k: first[k] for k in METRICS if k in first})
        if end["status"] == "done":
            # Finished is not passed. `folded` only says a structure prediction
            # ran: one job here has it set at 19.8 A from its backbone.
            verdict = "inconclusive"
        else:
            verdict = "error"
            error = end.get("error") or ""
            reason = next((short for part, short in SAVED if part in error), None) \
                or NOTED.get((agent, attempt["job"]))
            if reason:
                outputs["reason"] = reason

    spec_hash = None
    if attempt["tool"] == "submit_design":
        spec_hash = rebuilt_hash(args, attempt["spec"] or {})
    return {"type": "run", "ts": stamp(attempt["at"]), "tool": attempt["tool"],
            "spec_hash": spec_hash, "inputs": inputs, "outputs": outputs,
            "verdict": verdict, "code_rev": nb.UNRECORDED}


def main() -> int:
    home = nb.campaigns_dir()
    drafts = []
    for path in sorted((ROOT / "data" / "agents").glob("*/events.ndjson")):
        drafts += [draft(path.parent.name, a) for a in attempts(path)]
    if not drafts:
        print("no agent history under data/agents; nothing to seed from", file=sys.stderr)
        return 1
    drafts.sort(key=lambda d: (d["ts"], d["inputs"]["history"]))
    campaign = nb.Campaign.create(home, NAME, GOAL)
    added = campaign.append(drafts)
    hashed = sum(1 for r in added if r["spec_hash"])
    print(f"{len(added)} runs journaled, {hashed} with a spec hash, "
          f"{len(campaign.ledger()['rows'])} ledger rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
