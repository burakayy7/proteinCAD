#!/usr/bin/env python3
"""Write web/agent-tools.json from the tool table in agent_tools.py.

    python3 tools/export_agent_tools.py            write it
    python3 tools/export_agent_tools.py --check    say whether it is current

The hosted agent runs in the browser and cannot import Python, but it must be
offered exactly the tools this build has -- same names, same descriptions, same
parameters. Those descriptions are not labels; they are most of what the model
knows about what it may do, so a hand-written second copy would be a second
agent. This exports the one in Python, and `--check` is what the push script
runs so a stale copy cannot reach the website.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from proteincad.agent_tools import SCHEMA_FILE, export_schemas  # noqa: E402


def main(argv: list[str]) -> int:
    wanted = export_schemas()
    if "--check" in argv:
        try:
            found = SCHEMA_FILE.read_text()
        except OSError:
            print(f"{SCHEMA_FILE.name} is missing; run python3 tools/export_agent_tools.py")
            return 1
        if found != wanted:
            print(f"{SCHEMA_FILE.name} is out of date with proteincad/agent_tools.py")
            print("  run: python3 tools/export_agent_tools.py")
            return 1
        print(f"{SCHEMA_FILE.name} matches agent_tools.py")
        return 0
    SCHEMA_FILE.write_text(wanted)
    print(f"wrote {SCHEMA_FILE} ({len(wanted)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
