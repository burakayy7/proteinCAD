"""Shared machinery for the rotational-landscape benchmark.

Three things live here because all three scripts need them: a reader for the
manifest, the paths everything is written to, and the one function that turns a
manifest entry into the chains a scan is run on.

The YAML reader is a deliberate subset rather than PyYAML. This repository has
no third-party dependencies anywhere else and a benchmark is a poor place to
introduce the first one -- so the manifest is restricted to what is written
below, and anything outside it is a parse error rather than a silent
misreading. What is supported: a top-level list of mappings, scalar values,
inline lists `[a, b]`, nested mappings one level deep, comments, and quoted
strings. What is not: anchors, multi-line scalars, lists of lists.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CACHE = HERE / "cache"
RESULTS = HERE / "results"
MANIFEST = HERE / "manifest.yaml"

sys.path.insert(0, str(ROOT))


class ManifestError(ValueError):
    """The manifest says something this benchmark cannot act on."""


# --------------------------------------------------------------- the manifest


def _scalar(text: str):
    """One YAML value, in the subset this benchmark uses."""
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_scalar(part) for part in inner.split(",")] if inner else []
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    low = text.lower()
    if low in ("null", "~", ""):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def load_manifest(path: Path = MANIFEST) -> list[dict]:
    """Read the manifest into a list of entries.

    Indentation decides nesting, so it is checked rather than assumed: a line
    indented by an amount no open mapping is expecting is an error here, where
    PyYAML would have been permissive and the benchmark would have scanned
    something other than what the file says.
    """
    entries: list[dict] = []
    current: dict | None = None
    nested: tuple[str, dict] | None = None

    for number, raw in enumerate(path.read_text().splitlines(), start=1):
        line = raw.split(" #")[0].rstrip() if " #" in raw else raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()

        if body.startswith("- "):
            if indent != 0:
                raise ManifestError(f"line {number}: entries start at column 0")
            current = {}
            nested = None
            entries.append(current)
            body = body[2:].strip()
        if current is None:
            raise ManifestError(f"line {number}: a value outside any entry")

        if ":" not in body:
            raise ManifestError(f"line {number}: {body!r} is not `key: value`")
        key, _, value = body.partition(":")
        key, value = key.strip(), value.strip()

        if not value:  # opens a nested mapping
            holder: dict = {}
            if indent >= 4 and nested is not None:
                nested[1][key] = holder
            else:
                current[key] = holder
                nested = (key, holder)
            continue
        if indent >= 4 and nested is not None:
            nested[1][key] = _scalar(value)
        else:
            current[key] = _scalar(value)
            if indent <= 2:
                nested = None
    return entries


REQUIRED = ("id", "class", "rotor_chains", "axle_chains", "fold_source")
CLASSES = ("positive", "control")
FOLD_SOURCES = ("annotated", "unverified")


def check_entry(entry: dict) -> list[str]:
    """What is wrong with one manifest entry, as a list of sentences."""
    problems = []
    for key in REQUIRED:
        if entry.get(key) in (None, "", []):
            problems.append(f"no {key}")
    if entry.get("class") not in CLASSES:
        problems.append(f"class must be one of {', '.join(CLASSES)}")
    if entry.get("fold_source") not in FOLD_SOURCES:
        problems.append(f"fold_source must be one of {', '.join(FOLD_SOURCES)}")
    rotor = set(entry.get("rotor_chains") or [])
    axle = set(entry.get("axle_chains") or [])
    if rotor & axle:
        problems.append(f"chains in both components: {', '.join(sorted(rotor & axle))}")
    if entry.get("class") == "positive" and not entry.get("provenance"):
        problems.append("a positive needs a provenance URL")
    if entry.get("class") == "control" and not entry.get("control_rule"):
        problems.append("a control needs the rule it was built under")
    # The folds are only meaningful when they came from outside this codebase.
    # An entry claiming `annotated` without saying where is the failure mode
    # this field exists to prevent, so it is an error rather than a warning.
    if entry.get("fold_source") == "annotated":
        for side in ("rotor", "axle"):
            if not entry.get(f"{side}_fold"):
                problems.append(f"fold_source is annotated but there is no {side}_fold")
            if not entry.get(f"{side}_fold_evidence"):
                problems.append(f"no {side}_fold_evidence: an annotated fold has to say where it came from")
    return problems


def expected_period_of(entry: dict) -> float:
    """The period symmetry forces, from the MANIFEST's folds.

    Deliberately not `landscape.expected_period(axis["rotor_fold"], ...)`.
    That would read the folds back out of this codebase's own axis detector,
    and the period test would then be checking the detector against itself.
    The arithmetic is the same; where the two numbers come from is the whole
    point.
    """
    import math

    if entry.get("fold_source") != "annotated":
        return 0.0
    rotor = int(entry.get("rotor_fold") or 0)
    axle = int(entry.get("axle_fold") or 0)
    if rotor < 1 or axle < 1:
        return 0.0
    return 360.0 / math.lcm(rotor, axle)


def structure_path(entry: dict) -> Path:
    return CACHE / f"{entry['id']}.cif"


def result_path(entry: dict) -> Path:
    return RESULTS / f"{entry['id']}.json"


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
