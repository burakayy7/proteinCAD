#!/usr/bin/env python3
"""One tool call through the Python agent, for tools/check_agent.mjs to compare with the page's.

Reads a request on stdin, runs it through `agent_tools.run_tool` over stand-ins
(tools/mutant_stand_in.py), and prints what came back, as JSON:

    {"tool": "compare_mutant", "args": {...},
     "files": {"1ubq.pdb": "..."},               # the workspace
     "jobs": [{"state": {...}, "texts": ["..."]}],  # finished jobs the queue already holds
     "state": {"budget": {...}, "spent": {...}},  # the campaign's own record
     "approved": true,                            # approve this exact call first
     "fail_on": 2}                                # make the Nth submission raise

and answers {"reply": ...} | {"refused": "..."} | {"asks": "<the approval sentence>"}, plus
`sent` (what the queue was handed: seed, samples, group, mutated) and `cancelled`.

The page and this tool are two implementations of one contract, and the only honest way to say
they agree is to ask them the same question. No model runs; nothing leaves this process.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import mutant_stand_in as stand  # noqa: E402
from proteincad import agent_tools  # noqa: E402


def main() -> int:
    sent = json.load(sys.stdin)
    queue = stand.Queue([stand.Done(j["state"], j["texts"]) for j in sent.get("jobs", [])],
                        fail_on=sent.get("fail_on"))
    context = agent_tools.ToolContext(
        config=stand.Config(), jobs=queue, scans=None,
        campaign=stand.Workspace(sent.get("files"), sent.get("state")))
    name, args = sent["tool"], sent.get("args") or {}
    if sent.get("approved"):
        context.approved.add(agent_tools.approval_key(name, args))
    out: dict = {}
    try:
        out["reply"] = agent_tools.run_tool(context, name, args)
    except agent_tools.NeedsApproval as asked:
        out["asks"] = asked.why
    except agent_tools.ToolError as refused:
        out["refused"] = str(refused)
    out["sent"] = [{"seed": j.spec["run"].get("seed"), "samples": j.spec["run"]["numDesigns"],
                    "group": (j.spec["source"] or {}).get("group"),
                    "mutated": [m["to"] for m in (j.spec["source"] or {}).get("mutations", [])]}
                   for j in queue.sent]
    out["cancelled"] = queue.cancelled
    out["written"] = sorted(set(context.campaign.files) - set(sent.get("files") or {}))
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
