"""Keeps docs/noncommercial.md from falling behind the engines.

    python3 tools/check_licences.py

Every `NAME_LICENCE = ...` constant in proteincad/ and deploy/aws/worker/ is a licence somebody
chose to surface when they wired an engine in. If one is added and docs/noncommercial.md does
not mention it by name, this fails: the page is the one place the owner looks on the day
proteinCAD stops being non-commercial, so an engine that is missing from it is the dangerous
case. It does not read the licences: the page says which ones were read and when.
"""

from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "noncommercial.md"
SOURCES = ("proteincad", "deploy/aws/worker")
CONSTANT = re.compile(r"^([A-Z][A-Z0-9_]*_LICENCE)\s*=", re.M)
# Words the page must keep, because section 5 and the checklists are written around them.
MUST_SAY = ("non-commercial", "PyRosetta", "willutil", "Top8000", "Checked")

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
    else:
        failed += 1
        print(f"FAIL  {name}" + (f"\n      {detail}" if detail else ""))


def constants(root: Path) -> dict[str, str]:
    """Licence constants under `root`, each with the file that defines it."""
    found: dict[str, str] = {}
    for sub in SOURCES:
        base = root / sub
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            for name in CONSTANT.findall(path.read_text(encoding="utf-8", errors="replace")):
                found.setdefault(name, str(path.relative_to(root)))
    return found


def missing(found: dict[str, str], doc_text: str) -> list[str]:
    """Constants the page does not name. A name inside a longer one does not count."""
    return sorted(n for n in found
                  if not re.search(rf"(?<![A-Z0-9_]){re.escape(n)}(?![A-Z0-9_])", doc_text))


if __name__ == "__main__":
    text = DOC.read_text(encoding="utf-8") if DOC.exists() else ""
    found = constants(ROOT)

    check("the page exists", bool(text))
    check("the code still has licence constants to compare against (a broken regex finds none)",
          len(found) >= 9, f"found {sorted(found)}")
    gone = missing(found, text)
    check("every licence constant in the code is named on the page", not gone,
          "missing: " + ", ".join(f"{n} ({found[n]})" for n in gone))
    for word in MUST_SAY:
        check(f"the page still says {word!r}", word in text)

    # The checker itself, on a scratch tree: a new constant must be caught, a prefix must not
    # satisfy a longer name, and a constant that is named must pass.
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        (t / "proteincad").mkdir()
        (t / "proteincad" / "x.py").write_text('NEWENGINE_LICENCE = "u"\nOLD_LICENCE = "u"\n')
        scratch = constants(t)
        check("a scratch constant is found", set(scratch) == {"NEWENGINE_LICENCE", "OLD_LICENCE"})
        check("a constant the page lacks is reported",
              missing(scratch, "OLD_LICENCE only") == ["NEWENGINE_LICENCE"])
        check("a longer name does not count as the shorter one",
              missing({"OLD_LICENCE": "x"}, "BOLD_LICENCE") == ["OLD_LICENCE"])
        check("a named constant passes", missing(scratch, "NEWENGINE_LICENCE OLD_LICENCE") == [])

    print(f"{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
