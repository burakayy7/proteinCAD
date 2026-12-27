#!/usr/bin/env python3
"""Score deposited structures with this build's clashscore and compare with wwPDB's.

    python3 tools/molprobity_vs_wwpdb.py                 the 37 entries in docs/molprobity.md
    python3 tools/molprobity_vs_wwpdb.py 1ubq 4hhb       or any entries you name

NEEDS THE NETWORK (files.rcsb.org) and `python3 -m proteincad.stereo setup` run once. Each
entry's coordinates and its validation report are fetched into a temporary directory; the
report's `clashscore` attribute on <Entry> is wwPDB's number, the one to compare with.
"""

from __future__ import annotations

import gzip
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from proteincad import stereo                                          # noqa: E402

# The sets, in the order the entries were met (docs/molprobity.md says how to read them):
#   TUNED    the eight the FIRST recipe was chosen on.
#   FIRST    ten measured once with that recipe fixed.
#   REVIEW   nine an independent reviewer scored; several of them CHANGED the recipe, so
#            they are evidence of agreement, not of generalising.
#   BLIND    ten chosen and downloaded after the recipe was final, run once.
TUNED = "1ubq 1cll 2lzm 3lzt 5pti 1crn 1tim 4hhb".split()
FIRST = "1exr 3cln 1gfl 1mbn 1bni 1stp 2ptn 1a2y 1hel 2ci2".split()
REVIEW = "2rh1 1hsg 1av1 1aon 2vb1 1ejg 1us0 3nir 4lzt".split()
BLIND = "1fkj 2prk 1pga 1igd 2trx 1btl 3tgi 1rro 1cbs 1a6m".split()
SETS = (("tuned", TUNED), ("first", FIRST), ("review", REVIEW), ("blind", BLIND))


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:                # noqa: S310
        return response.read()


def wwpdb_clashscore(entry: str) -> float | None:
    mid = entry[1:3]
    xml = gzip.decompress(fetch("https://files.rcsb.org/pub/pdb/validation_reports/"
                                f"{mid}/{entry}/{entry}_validation.xml.gz")).decode("utf-8", "replace")
    tag = re.search(r"<Entry\b[^>]*>", xml)
    found = re.search(r'\sclashscore="([^"]*)"', tag.group(0)) if tag else None
    return float(found.group(1)) if found else None


def main(argv: list[str]) -> int:
    entries = [e.lower() for e in argv] or [e for _, names in SETS for e in names]
    ready, why = stereo.probe_ready()
    if not ready:
        print(why, file=sys.stderr)
        return 1
    print(f"{'entry':6} {'group':9} {'ours':>8} {'wwPDB':>8} {'diff':>8} {'atoms':>6}")
    for entry in entries:
        group = next((label for label, names in SETS if entry in names), "-")
        try:
            text = fetch(f"https://files.rcsb.org/download/{entry.upper()}.pdb").decode("utf-8", "replace")
            published = wwpdb_clashscore(entry)
        except OSError as error:
            print(f"{entry.upper():6} {group:9} could not fetch: {error}")
            continue
        got = stereo.clashscore(text)
        if not got.get("ran") or published is None:
            print(f"{entry.upper():6} {group:9} no result: {got.get('why', 'no wwPDB clashscore')}")
            continue
        diff = f"{(got['clashscore'] - published) / published * 100:+.1f}%" if published else "n/a"
        print(f"{entry.upper():6} {group:9} {got['clashscore']:8.2f} {published:8.2f} {diff:>8} {got['atoms']:6d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
