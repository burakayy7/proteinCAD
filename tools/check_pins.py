#!/usr/bin/env python3
"""Does every pinned version in colab_worker.py actually exist on PyPI?

This is a network check, which is why it is not in the offline suites: the
question "is there such a version" can only be answered by the index. It is
worth asking before a 35-minute image build, because a pin PyPI has never
heard of does not fail where you would expect.

`e3nn==0.5.4` was in PLACER_DEPS and RFAA_DEPS for weeks. PyPI publishes
0.5.3 and 0.5.5 and has never published 0.5.4. pip is all-or-nothing, so that
one pin took openbabel-wheel, opt_einsum, networkx, pandas and scipy down with
it, and the Docker gate then reported

    ModuleNotFoundError: No module named 'openbabel'

which is the last package the gate happens to import, not the cause. It cost
two image builds to find.

    python3 tools/check_pins.py          # every pinned dependency tuple
"""
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import colab_worker as cw  # noqa: E402

# Discovered rather than listed. A named list only covers the tuples somebody
# remembered to add to it: the first version of this check named nine and found
# three pins, because four of the names were wrong and nothing said so. This
# walks every module-level tuple of strings in the file, so a new dependency
# list is covered the moment it exists.
PIN = re.compile(r"^([A-Za-z0-9_.-]+)\s*==\s*([^\s,;]+)$")


def versions(name: str):
    url = f"https://pypi.org/pypi/{name}/json"
    try:
        with urllib.request.urlopen(url, timeout=30) as answer:
            return json.load(answer)["releases"]
    except urllib.error.HTTPError as error:
        return {} if error.code == 404 else None
    except Exception:
        return None


def number(text: str):
    return [int(part) if part.isdigit() else part for part in text.split(".")]


def dependency_tuples():
    """Every module-level tuple or list of strings, by name."""
    for name, value in sorted(vars(cw).items()):
        if name.startswith("_") or not isinstance(value, (tuple, list)):
            continue
        if value and all(isinstance(item, str) for item in value):
            yield name, value


bad = 0
seen = set()
pinned_in = {}
for tuple_name, items in dependency_tuples():
    for item in items:
        match = PIN.match(str(item).strip())
        if not match or item in seen:
            continue
        seen.add(item)
        pinned_in[item] = tuple_name
        name, want = match.groups()
        released = versions(name)
        if released is None:
            print(f"  ??   {item:28} could not ask PyPI")
            continue
        if not released:
            print(f"  FAIL {item:28} no project called {name!r} on PyPI "
                  f"({tuple_name})")
            bad += 1
            continue
        if want in released and released[want]:
            print(f"  ok   {item:28} {tuple_name}")
            continue
        near = sorted((v for v in released if released[v]), key=number)[-6:]
        state = "yanked" if want in released else "never published"
        print(f"  FAIL {item:28} {state}; PyPI has … {', '.join(near)} "
              f"({tuple_name})")
        bad += 1

print(f"\n{len(seen) - bad} pins exist, {bad} do not"
      f"  (searched every string tuple in colab_worker.py)")
sys.exit(1 if bad else 0)
