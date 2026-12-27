#!/usr/bin/env python3
"""Write web/skills/index.json from the playbooks, and lint them.

    python3 tools/export_skills.py            lint, then write the index
    python3 tools/export_skills.py --check    lint, and say whether the index is current

The page matches a goal against the playbooks and lists them from this index; it
does not parse the SKILL.md headers itself. `--check` is what the push script
runs, so an index older than its playbooks cannot reach the website.

The lint is part of the job, not an extra: a playbook that names a tool that does
not exist, or that has no evidence behind it, is worse than none, because the
agent will follow it.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from proteincad import agent_tools, skills  # noqa: E402


def main(argv: list[str]) -> int:
    pool = skills.load_all(force=True)
    problems = skills.lint(pool, set(agent_tools.TOOLS))
    for line in problems:
        print("  " + line)
    if problems:
        print(f"{len(problems)} problem(s) in web/skills/")
        return 1
    wanted = skills.export_index(pool)
    if "--check" in argv:
        try:
            found = skills.INDEX_FILE.read_text()
        except OSError:
            print("web/skills/index.json is missing; run python3 tools/export_skills.py")
            return 1
        if found != wanted:
            print("web/skills/index.json is out of date with web/skills/*/SKILL.md")
            print("  run: python3 tools/export_skills.py")
            return 1
        print(f"web/skills/index.json matches {len(pool)} playbooks")
        return 0
    skills.INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
    skills.INDEX_FILE.write_text(wanted)
    print(f"wrote {skills.INDEX_FILE} ({len(pool)} playbooks, {len(wanted)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
