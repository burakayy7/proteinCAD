#!/usr/bin/env python3
"""What every turn of an agent campaign sends before it has said anything.

The instructions and the tool list ride along on every turn of every campaign,
so they are most of what a long campaign bills for and the one part of it that
can be measured without a model. This prints them, and the biggest pieces of
each, in the unit the bill is in.

    python3 tools/measure_tokens.py             # the fixed part, by piece
    python3 tools/measure_tokens.py --json      # the same, for a script
    PROTEINCAD_AGENT_SKILLS=0 python3 tools/measure_tokens.py   # playbooks off

Tokens are estimated at four characters to one, which is what the other figures
in docs/ use; the real count differs by a tenth or so either way, and the
provider's own `usage` (the panel's "k tokens") is the figure to trust. What
this is good for is comparing two states of the same files.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import agent, agent_tools, skills  # noqa: E402

CHARS_PER_TOKEN = 4


def tokens(chars: int) -> int:
    return -(-chars // CHARS_PER_TOKEN)


def sections(text: str) -> list[tuple[int, str]]:
    """(characters, heading) for each ALL-CAPS heading line, in file order."""
    lines = text.split("\n")
    heads = [i for i, line in enumerate(lines)
             if re.match(r"^[A-Z][A-Z0-9 ,'’:/\-().&;+`]{8,}$", line.strip()) and len(line) < 110]
    out = []
    for n, start in enumerate(heads):
        end = heads[n + 1] if n + 1 < len(heads) else len(lines)
        out.append((sum(len(x) + 1 for x in lines[start:end]), lines[start].strip()))
    return out


def measure() -> dict:
    instructions = agent._instructions()
    schemas = agent_tools.schemas()
    compact = json.dumps(schemas, separators=(",", ":"))
    rows = []
    for tool in schemas:
        description = tool.get("description") or ""
        parameters = json.dumps(tool.get("parameters", {}), separators=(",", ":"))
        rows.append({"tool": tool["name"], "chars": len(description) + len(parameters),
                     "description": len(description), "parameters": len(parameters)})
    rows.sort(key=lambda row: -row["chars"])
    pool = skills.load_all()
    listed = {name: s for name, s in pool.items() if getattr(s, "listed", True)}
    return {
        "instructions": {"chars": len(instructions), "tokens": tokens(len(instructions)),
                         "biggest": [{"heading": h, "chars": c}
                                     for c, h in sorted(sections(instructions), reverse=True)[:8]]},
        "tools": {"count": len(schemas), "chars": len(compact), "tokens": tokens(len(compact)),
                  "biggest": rows[:10]},
        "fixed_tokens": tokens(len(instructions) + len(compact)),
        "playbooks": {"on": skills.enabled(), "listed": len(listed),
                      "reference": len(pool) - len(listed),
                      "index_chars": len(skills.index_text(pool)) if pool else 0,
                      "preload_at_most_chars": skills.PRELOAD_CHARS},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the figures as JSON")
    args = parser.parse_args()
    found = measure()
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    inst, tools_, books = found["instructions"], found["tools"], found["playbooks"]
    print(f"every turn sends        {found['fixed_tokens']:>7,} tokens before the conversation")
    print(f"  instructions          {inst['tokens']:>7,} tokens  ({inst['chars']:,} chars)")
    print(f"  {tools_['count']} tools              {tools_['tokens']:>7,} tokens  "
          f"({tools_['chars']:,} chars, compact)")
    state = "on" if books["on"] else "OFF"
    print(f"playbooks {state}: {books['listed']} listed ({books['index_chars']:,} chars in the "
          f"prompt), {books['reference']} reference; a goal preloads at most "
          f"{books['preload_at_most_chars']:,} chars once")
    print("\nbiggest parts of the instructions")
    for row in inst["biggest"]:
        print(f"  {row['chars']:>7,}  {row['heading'][:70]}")
    print("\nbiggest tools (description + parameters)")
    for row in tools_["biggest"]:
        print(f"  {row['chars']:>7,}  {row['tool']}  "
              f"(prose {row['description']:,}, parameters {row['parameters']:,})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
