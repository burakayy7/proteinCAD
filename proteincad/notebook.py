"""Campaign memory: what a fresh session should know before it spends anything.

Three layers, one directory per campaign under campaigns/<id>/:

    journal.jsonl  append-only, one record per event. The only source of truth.
    ledger.json    derived from the journal, one row per attempt. Rebuildable.
    brief.md       short, rewritten, capped. The one file read at session start.

plus goal.yaml, which says what the campaign is for.

Two rules are enforced here rather than asked for. A number reaches the ledger
only from a journal record that names the code that produced it, and a brief
over the token cap is not written.

Queries never trust ledger.json: they derive the rows from the journal again.
The file is there to be read and diffed, so editing it changes no answer.

    ./campaign --help
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SCHEMA_VERSION = 1
FIELDS = ("v", "id", "ts", "type", "campaign", "spec_hash", "tool", "inputs",
          "outputs", "verdict", "code_rev", "scorer_version")
TYPES = ("run", "verdict", "lesson", "decision")
VERDICTS = ("pass", "fail", "error", "inconclusive")

UNRECORDED = "unrecorded"
# A git commit, that commit plus a digest of what was uncommitted, or the hash
# a remote model worker reports for itself.
CODE_REV = re.compile(r"^(?:[0-9a-f]{7,40}(?:\+dirty\.[0-9a-f]{12})?|worker:[0-9a-f]{12})$")
# What counts as "the code" for the dirty digest. campaigns/ is left out, or
# logging a result would change the revision the next result is logged under.
CODE_PATHS = ("proteincad", "web/src", "tools", "deploy", "benchmarks/*.py")
# Runners whose model code is a separate copy of this checkout, so the local git
# revision says nothing about what ran. jobs.ELSEWHERE, kept in step by a test.
ELSEWHERE = ("cloud", "remote", "ec2")

BRIEF_TOKEN_CAP = 2000


class NotebookError(ValueError):
    pass


# ------------------------------------------------------------------ hashing


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def spec_digest(spec: dict) -> str:
    """A stable name for one design request, after landscape.request_digest.

    With one difference. That hashes a list of the fields that matter, and a
    field added later and left off the list makes two different questions share
    an answer. This hashes everything except a list of known labels, so the
    mistake it can make is running something again.
    """
    if not isinstance(spec, dict) or not spec:
        raise NotebookError("a spec has to be a non-empty JSON object")
    spec = copy.deepcopy(spec)
    # Labels and back-references: a file name, a job number that restarts at 1
    # with every server. The coordinates they point at are in the spec itself.
    for key in ("source", "name", "label", "preview", "notes"):
        spec.pop(key, None)
    if isinstance(spec.get("target"), dict):
        spec["target"].pop("name", None)
    if isinstance(spec.get("subject"), dict):
        spec["subject"].pop("name", None)
    # The two defaults design.validate_spec fills in, so a spec hashes the same
    # before and after it has been through the validator.
    kind = str(spec.get("kind") or "binder").lower()
    spec["kind"] = kind
    if kind == "binder":
        spec["engine"] = str(spec.get("engine") or "rfdiffusion").lower()
    try:
        return _sha(_canonical(spec))[:16]
    except (TypeError, ValueError) as error:
        raise NotebookError(f"that spec is not plain JSON: {error}") from error


def _elide(value):
    """Long strings (coordinates, sequences) by digest, so the journal stays
    small enough to diff. The spec hash is taken before this."""
    if isinstance(value, dict):
        return {k: _elide(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_elide(v) for v in value]
    if isinstance(value, str) and len(value) > 400:
        return f"<{len(value)} chars, sha256 {_sha(value)[:16]}>"
    return value


def record_id(record: dict) -> str:
    return _sha(_canonical({k: record[k] for k in FIELDS if k != "id"}))[:12]


# --------------------------------------------------------------- provenance


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, timeout=30).stdout


def code_revision(root: Path = ROOT) -> str:
    """The checkout as it is right now, or `unrecorded` if git cannot say."""
    try:
        head = _git(root, "rev-parse", "--short=12", "HEAD").decode().strip()
        changed = _git(root, "diff", "HEAD", "--binary", "--", *CODE_PATHS)
        new = _git(root, "ls-files", "-z", "--others", "--exclude-standard",
                   "--", *CODE_PATHS)
        if not changed and not new:
            return head
        digest = hashlib.sha256(changed)
        for name in sorted(filter(None, new.split(b"\0"))):
            digest.update(name + b"\0")
            digest.update((root / os.fsdecode(name)).read_bytes())
        return f"{head}+dirty.{digest.hexdigest()[:12]}"
    except (OSError, subprocess.SubprocessError):
        return UNRECORDED


def _default_revision(kind: str, inputs: dict, outputs: dict) -> str:
    """The revision for a record that did not name one.

    A worker's own hash wins. A run on a remote runner that reported none is
    unrecorded: stamping it with this checkout would be a guess that looks like
    a fact.
    """
    worker = str(outputs.get("worker") or "")
    if kind == "run":
        if re.fullmatch(r"[0-9a-f]{12}", worker):
            return f"worker:{worker}"
        spec = inputs.get("spec") if isinstance(inputs.get("spec"), dict) else {}
        runners = {inputs.get("runner"), inputs.get("model"), spec.get("model")}
        if runners & set(ELSEWHERE):
            return UNRECORDED
    return code_revision()


# ------------------------------------------------------------------ records


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _one_sentence(text: str) -> bool:
    if "\n" in text:
        return False
    plain = re.sub(r"\b(e\.g|i\.e|vs|cf|approx)\.", r"\1", text.strip())
    return not re.search(r"[.!?]\s+\S", plain)


def check_record(record: dict) -> None:
    """Everything a single record has to satisfy on its own."""
    if set(record) != set(FIELDS):
        extra = sorted(set(record) - set(FIELDS))
        missing = sorted(set(FIELDS) - set(record))
        raise NotebookError(f"a record has exactly these fields: {', '.join(FIELDS)}"
                            + (f"; unknown: {', '.join(extra)}" if extra else "")
                            + (f"; missing: {', '.join(missing)}" if missing else ""))
    if record["v"] != SCHEMA_VERSION:
        raise NotebookError(f"schema version {record['v']!r}; this code reads {SCHEMA_VERSION}")
    kind = record["type"]
    if kind not in TYPES:
        raise NotebookError(f"type has to be one of {', '.join(TYPES)}, not {kind!r}")
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", str(record["ts"])):
        raise NotebookError("ts has to look like 2026-11-29T12:00:00Z")
    inputs, outputs = record["inputs"], record["outputs"]
    if not isinstance(inputs, dict) or not isinstance(outputs, dict):
        raise NotebookError("inputs and outputs have to be objects")
    rev = record["code_rev"]
    if rev != UNRECORDED and not CODE_REV.match(str(rev)):
        raise NotebookError(f"code_rev {rev!r} is not a commit, commit+dirty.<hash>, "
                            f"worker:<hash> or {UNRECORDED!r}")
    spec_hash = record["spec_hash"]
    if spec_hash is not None and not re.fullmatch(r"[0-9a-f]{16}", str(spec_hash)):
        raise NotebookError("spec_hash has to be 16 hex characters or null")
    verdict = record["verdict"]
    if verdict is not None and verdict not in VERDICTS:
        raise NotebookError(f"verdict has to be one of {', '.join(VERDICTS)} or null")

    if kind in ("run", "verdict") and not record["tool"]:
        raise NotebookError(f"a {kind} record needs a tool")
    if kind == "run" and spec_hash is None and rev != UNRECORDED:
        raise NotebookError("a run needs inputs.spec or a spec_hash")
    if kind == "verdict":
        if verdict is None:
            raise NotebookError("a verdict record needs a verdict")
        if not inputs.get("run"):
            raise NotebookError("a verdict record names the run it judges in inputs.run")
        if any(_is_number(v) for v in outputs.values()) and not record["scorer_version"]:
            raise NotebookError("a verdict carrying numbers needs a scorer_version")
    if kind in ("lesson", "decision") and verdict is not None:
        raise NotebookError(f"a {kind} record has no verdict")
    if kind == "lesson":
        text = outputs.get("text")
        if not isinstance(text, str) or not text.strip() or not _one_sentence(text):
            raise NotebookError("a lesson is one imperative sentence in outputs.text")
        evidence = outputs.get("evidence")
        if not isinstance(evidence, (str, list)) or not evidence:
            raise NotebookError("a lesson needs outputs.evidence: record ids or a path")
        n = outputs.get("n")
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise NotebookError("a lesson needs outputs.n, the sample size, as a whole number")
    if kind == "decision" and not (outputs.get("text") and outputs.get("why")):
        raise NotebookError("a decision needs outputs.text and outputs.why")


def make_record(draft: dict, campaign: str) -> dict:
    """Turn what a tool piped in into a full journal record."""
    if not isinstance(draft, dict):
        raise NotebookError("each record has to be a JSON object")
    allowed = set(FIELDS) - {"v", "id"}
    unknown = sorted(set(draft) - allowed)
    if unknown:
        raise NotebookError(f"unknown or reserved field(s): {', '.join(unknown)}")
    if draft.get("campaign") not in (None, campaign):
        raise NotebookError(f"the record says campaign {draft['campaign']!r}, "
                            f"not {campaign!r}")
    inputs = draft.get("inputs") or {}
    outputs = draft.get("outputs") or {}
    if not isinstance(inputs, dict) or not isinstance(outputs, dict):
        raise NotebookError("inputs and outputs have to be objects")
    spec_hash = draft.get("spec_hash")
    if isinstance(inputs.get("spec"), dict):
        computed = spec_digest(inputs["spec"])
        if spec_hash not in (None, computed):
            raise NotebookError(f"spec_hash {spec_hash} does not match inputs.spec ({computed})")
        spec_hash = computed
    record = {
        "v": SCHEMA_VERSION,
        "id": "",
        "ts": draft.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "type": draft.get("type"),
        "campaign": campaign,
        "spec_hash": spec_hash,
        "tool": draft.get("tool"),
        "inputs": _elide(inputs),
        "outputs": _elide(outputs) if draft.get("type") in ("run", "verdict") else outputs,
        "verdict": draft.get("verdict"),
        "code_rev": draft.get("code_rev") or _default_revision(draft.get("type"), inputs, outputs),
        "scorer_version": draft.get("scorer_version"),
    }
    try:
        record["id"] = record_id(record)
    except (TypeError, ValueError) as error:
        raise NotebookError(f"that record is not plain JSON: {error}") from error
    check_record(record)
    return record


# ------------------------------------------------------------------- ledger


def build_ledger(records: list[dict], problems: list[dict] | None = None) -> dict:
    """One row per attempt. The only way anything becomes a row.

    `excluded` keeps ids, hashes and reasons and deliberately no numbers.
    """
    rows: dict[str, dict] = {}
    excluded = list(problems or [])

    def leave_out(record, why):
        excluded.append({"id": record["id"], "type": record["type"],
                         "spec_hash": record["spec_hash"], "reason": why})

    for record in records:
        if record["type"] != "run":
            continue
        if record["code_rev"] == UNRECORDED:
            leave_out(record, "no code revision")
            continue
        rows[record["id"]] = {
            "run": record["id"], "records": [record["id"]], "ts": record["ts"],
            "spec_hash": record["spec_hash"], "tool": record["tool"],
            "inputs": record["inputs"], "outputs": dict(record["outputs"]),
            "verdict": record["verdict"], "code_rev": record["code_rev"],
            "scorer_version": record["scorer_version"],
        }

    judged = [r for r in records if r["type"] == "verdict"]
    for record in sorted(judged, key=lambda r: r["ts"]):  # stable: ties keep file order
        row = rows.get(record["inputs"]["run"])
        if row is None:
            leave_out(record, "the run it judges is not in the ledger")
            continue
        if record["code_rev"] == UNRECORDED:
            leave_out(record, "no code revision")
            continue
        row["records"].append(record["id"])
        row["outputs"].update(record["outputs"])
        row["verdict"] = record["verdict"]
        row["verdict_code_rev"] = record["code_rev"]
        row["scorer_version"] = record["scorer_version"] or row["scorer_version"]

    return {"v": SCHEMA_VERSION,
            "rows": sorted(rows.values(), key=lambda r: (r["ts"], r["run"])),
            "excluded": excluded}


# -------------------------------------------------------------------- brief


def estimate_tokens(text: str) -> int:
    """How many tokens `text` costs, leaning high.

    No tokenizer, because that is a dependency and each model has its own. Words
    count one per four letters, digits one per two, every punctuation mark and
    line break one, anything outside ASCII one per two bytes. It is an estimate
    and not a bound; on ordinary prose it comes out above the usual
    four-characters-a-token figure.
    """
    total = 0
    for piece in re.findall(r"[A-Za-z]+|[0-9]+|\n|[ \t]+|[\x21-\x7e]|[^\x00-\x7f]+|.", text):
        if piece[0].isascii() and piece[0].isalpha():
            total += math.ceil(len(piece) / 4)
        elif piece[0].isascii() and piece[0].isdigit():
            total += math.ceil(len(piece) / 2)
        elif piece[0] in " \t":
            total += len(piece) // 4
        elif not piece[0].isascii():
            total += math.ceil(len(piece.encode("utf-8")) / 2)
        else:
            total += 1
    return total


def check_brief(text: str) -> int:
    tokens = estimate_tokens(text)
    if tokens > BRIEF_TOKEN_CAP:
        raise NotebookError(
            f"the brief is about {tokens} tokens and the cap is {BRIEF_TOKEN_CAP}. "
            "Cut it: drop what is settled, merge lessons that say the same thing, and "
            "leave the detail in the journal.")
    return tokens


# --------------------------------------------------------------------- goal


GOAL_KEYS = ("id", "goal", "metric", "better")


def parse_goal(text: str) -> dict:
    """goal.yaml, as a flat `key: value` subset of YAML, checked strictly."""
    goal: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([a-z_]+):[ \t]+(\S.*?)[ \t]*", line)
        if not match:
            raise NotebookError(f"goal line {number}: only flat `key: value` lines are read")
        key, value = match.groups()
        if key not in GOAL_KEYS or key in goal:
            raise NotebookError(f"goal line {number}: {key!r} is unknown or repeated; "
                                f"the keys are {', '.join(GOAL_KEYS)}")
        if value[0] in "\"'":
            if len(value) < 2 or value[-1] != value[0]:
                raise NotebookError(f"goal line {number}: unterminated quote")
            value = value[1:-1]
        elif value[0] in "|>[{&*!" or " #" in value:
            raise NotebookError(f"goal line {number}: quote the value, or put it on one line")
        goal[key] = value
    if not goal.get("goal"):
        raise NotebookError("the goal file needs a `goal:` line")
    if goal.get("better") not in (None, "lower", "higher"):
        raise NotebookError("`better` is `lower` or `higher`")
    if bool(goal.get("metric")) != bool(goal.get("better")):
        raise NotebookError("`metric` and `better` come together")
    return goal


# ----------------------------------------------------------------- on disk


def campaigns_dir(given=None) -> Path:
    return Path(given or os.environ.get("PROTEINCAD_CAMPAIGNS") or ROOT / "campaigns")


def _write(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


class Campaign:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.id = self.dir.name
        self.journal = self.dir / "journal.jsonl"
        self.ledger_path = self.dir / "ledger.json"
        self.brief_path = self.dir / "brief.md"
        self.goal_path = self.dir / "goal.yaml"

    @classmethod
    def create(cls, root: Path, name: str, goal_text: str) -> "Campaign":
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
            raise NotebookError("a campaign name is lower-case letters, digits, - and _")
        goal = parse_goal(goal_text)
        directory = Path(root) / name
        if directory.exists():
            raise NotebookError(f"{directory} already exists")
        directory.mkdir(parents=True)
        campaign = cls(directory)
        _write(campaign.goal_path, goal_text.rstrip("\n") + "\n")
        campaign.journal.write_text("")
        campaign.write_brief(f"# {name}\n\nGoal: {goal['goal']}\n\n"
                             "## What we believe now\n\n## What failed and why\n\n"
                             "## Open questions\n")
        campaign.rebuild()
        return campaign

    def goal(self) -> dict:
        goal = parse_goal(self.goal_path.read_text(encoding="utf-8"))
        goal.setdefault("id", self.id)
        return goal

    def read(self) -> tuple[list[dict], list[dict]]:
        """(records, problems). A line that cannot be trusted is skipped and
        named, the way done_angles drops a half-written row: one bad line must
        not cost the rest of the history, and must not count either."""
        records, problems, seen = [], [], set()
        if not self.journal.is_file():
            return records, problems
        text = self.journal.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise NotebookError("not an object")
                check_record(record)
                if record["id"] != record_id(record):
                    raise NotebookError("the id does not match the contents: edited by hand?")
                if record["campaign"] != self.id:
                    raise NotebookError("belongs to another campaign")
            except (ValueError, TypeError, KeyError) as error:
                problems.append({"line": number, "reason": f"unreadable: {error}"})
                continue
            if record["id"] not in seen:
                seen.add(record["id"])
                records.append(record)
        return records, problems

    def append(self, drafts: list[dict]) -> list[dict]:
        """Add records, all or none. Returns the ones that were new."""
        existing, _ = self.read()
        seen = {r["id"] for r in existing}
        runs = {r["id"] for r in existing if r["type"] == "run"}
        fresh = []
        for draft in drafts:
            record = make_record(draft, self.id)
            if record["type"] == "verdict" and record["inputs"]["run"] not in runs:
                raise NotebookError(f"inputs.run {record['inputs']['run']!r} is not a run "
                                    "record in this campaign")
            if record["type"] == "run":
                runs.add(record["id"])
            if record["id"] not in seen:
                seen.add(record["id"])
                fresh.append(record)
        if fresh:
            lines = "".join(_canonical(r) + "\n" for r in fresh)
            # A write cut short leaves no newline, and appending straight after
            # it would spoil the next record too.
            if self.journal.is_file() and self.journal.stat().st_size:
                with self.journal.open("rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        lines = "\n" + lines
            with self.journal.open("a", encoding="utf-8") as handle:
                handle.write(lines)
            self.rebuild()
        return fresh

    def ledger(self) -> dict:
        return build_ledger(*self.read())

    def rebuild(self) -> dict:
        ledger = self.ledger()
        _write(self.ledger_path, json.dumps(ledger, indent=1, sort_keys=True) + "\n")
        return ledger

    def write_brief(self, text: str) -> int:
        if not text.strip():
            raise NotebookError("refusing to write an empty brief")
        text = text.rstrip("\n") + "\n"
        tokens = check_brief(text)
        _write(self.brief_path, text)
        return tokens

    def brief(self) -> str:
        """The brief, refused if it is over the cap: it can be edited without
        going through write_brief, and the cap has to hold either way."""
        text = self.brief_path.read_text(encoding="utf-8")
        check_brief(text)
        return text


def all_campaigns(root: Path) -> list[Campaign]:
    if not root.is_dir():
        return []
    return [Campaign(p) for p in sorted(root.iterdir()) if (p / "goal.yaml").is_file()]


def pick(root: Path, name: str | None = None) -> Campaign:
    name = name or os.environ.get("PROTEINCAD_CAMPAIGN")
    found = all_campaigns(root)
    if name:
        for campaign in found:
            if campaign.id == name:
                return campaign
    elif len(found) == 1:
        return found[0]
    have = ", ".join(c.id for c in found) or "none yet: `campaign new`"
    raise NotebookError((f"no campaign called {name!r}" if name else "say which campaign with -c")
                        + f" (have: {have})")


def for_goal(root: Path, goal: str) -> list[Campaign]:
    """Every campaign working on goal G: by the goal's id, or a campaign's name."""
    matched = [c for c in all_campaigns(root) if goal in (c.id, c.goal()["id"])]
    if not matched:
        raise NotebookError(f"no campaign has the goal or name {goal!r}")
    return matched


def dedupe(root: Path, spec: dict) -> tuple[list[dict], list[dict]]:
    """(ledger rows, unprovenanced matches) for this spec, over every campaign.

    Every campaign, because a result does not stop being a result when the goal
    changes.
    """
    wanted = spec_digest(spec)
    rows, unprovenanced = [], []
    for campaign in all_campaigns(root):
        ledger = campaign.ledger()
        rows += [{"campaign": campaign.id, **r} for r in ledger["rows"]
                 if r["spec_hash"] == wanted]
        unprovenanced += [{"campaign": campaign.id, **e} for e in ledger["excluded"]
                          if e.get("type") == "run" and e.get("spec_hash") == wanted]
    return rows, unprovenanced


def best(rows: list[dict], metric: str, better: str, count: int) -> list[dict]:
    scored = [r for r in rows
              if r["verdict"] != "error" and _is_number(r["outputs"].get(metric))]
    scored.sort(key=lambda r: r["outputs"][metric], reverse=better == "higher")
    return scored[:count]


# ---------------------------------------------------------------------- CLI


def _drafts(text: str) -> list:
    """One object, an array of them, or JSON lines."""
    if not text.strip():
        raise NotebookError("nothing on stdin")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        try:
            return [json.loads(line) for line in text.splitlines() if line.strip()]
        except json.JSONDecodeError as error:
            raise NotebookError(f"stdin is not JSON: {error}") from error
    return value if isinstance(value, list) else [value]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="campaign", description=__doc__.splitlines()[0])
    parser.add_argument("--root", help="default: $PROTEINCAD_CAMPAIGNS or campaigns/")
    commands = parser.add_subparsers(dest="command", required=True)

    new = commands.add_parser("new", help="start a campaign")
    new.add_argument("name")
    new.add_argument("--goal", required=True, help="a goal.yaml: goal, and optionally "
                                                   "id, metric, better")

    log = commands.add_parser("log", help="append the JSON records on stdin")
    log.add_argument("-c", "--campaign")

    query = commands.add_parser("query", help="what was tried for a goal, one JSON row a line")
    query.add_argument("--goal", required=True)
    which = query.add_mutually_exclusive_group()
    which.add_argument("--tried", action="store_true", help="every attempt (default)")
    which.add_argument("--failed", action="store_true", help="verdict fail or error")
    which.add_argument("--best", type=int, metavar="N", help="by the goal's metric")

    brief = commands.add_parser("brief", help="print the brief, or rewrite it")
    brief.add_argument("-c", "--campaign")
    brief.add_argument("--write", action="store_true", help="replace it with stdin")
    brief.add_argument("--file", help="with --write: read this instead of stdin")

    same = commands.add_parser("dedupe", help="prior results for a spec; nothing if none")
    same.add_argument("spec", help="a spec.json, or - for stdin")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    root = campaigns_dir(args.root)

    def warn(message):
        print(f"campaign: {message}", file=sys.stderr)

    try:
        if args.command == "new":
            made = Campaign.create(root, args.name, Path(args.goal).read_text(encoding="utf-8"))
            print(made.dir)

        elif args.command == "log":
            drafts = _drafts(sys.stdin.read())
            named = {d.get("campaign") for d in drafts if isinstance(d, dict)} - {None}
            if len(named) > 1:
                raise NotebookError("one `log` call writes to one campaign")
            campaign = pick(root, args.campaign or next(iter(named), None))
            added = campaign.append(drafts)
            out = {e.get("id"): e["reason"] for e in campaign.ledger()["excluded"]}
            for record in added:
                print(record["id"])
                if record["id"] in out:
                    warn(f"{record['id']} is journaled but kept out of the ledger: "
                         f"{out[record['id']]}")

        elif args.command == "query":
            campaigns = for_goal(root, args.goal)
            rows, hidden = [], 0
            for campaign in campaigns:
                ledger = campaign.ledger()
                rows += [{"campaign": campaign.id, **r} for r in ledger["rows"]]
                hidden += sum(1 for e in ledger["excluded"] if e.get("type") == "run")
                broken = sum(1 for e in ledger["excluded"] if "line" in e)
                if broken:
                    warn(f"{campaign.id}: {broken} journal line(s) are unreadable; "
                         "see `excluded` in ledger.json")
            if args.failed:
                rows = [r for r in rows if r["verdict"] in ("fail", "error")]
            elif args.best is not None:
                if args.best < 1:
                    raise NotebookError("--best takes a number above zero")
                wanted = {(g.get("metric"), g.get("better"))
                          for g in (c.goal() for c in campaigns)}
                if len(wanted) != 1 or None in next(iter(wanted)):
                    raise NotebookError("--best needs one `metric` and `better` in goal.yaml, "
                                        "the same across the goal's campaigns")
                rows = best(rows, *next(iter(wanted)), args.best)
                if len({r["scorer_version"] for r in rows}) > 1:
                    warn("these rows come from different scorer versions; "
                         "their numbers may not be comparable")
            for row in rows:
                print(_canonical(row))
            if hidden:
                warn(f"{hidden} journaled run(s) have no code revision and are not shown")

        elif args.command == "brief":
            campaign = pick(root, args.campaign)
            if args.write:
                text = Path(args.file).read_text(encoding="utf-8") if args.file \
                    else sys.stdin.read()
                tokens = campaign.write_brief(text)
                warn(f"wrote {campaign.brief_path} (about {tokens} of {BRIEF_TOKEN_CAP} tokens)")
            else:
                sys.stdout.write(campaign.brief())

        elif args.command == "dedupe":
            text = sys.stdin.read() if args.spec == "-" \
                else Path(args.spec).read_text(encoding="utf-8")
            try:
                spec = json.loads(text)
            except json.JSONDecodeError as error:
                raise NotebookError(f"that spec is not JSON: {error}") from error
            rows, unprovenanced = dedupe(root, spec)
            for row in rows:
                print(_canonical(row))
            if unprovenanced and not rows:
                ids = ", ".join(f"{e['campaign']}/{e['id']}" for e in unprovenanced)
                warn(f"this spec ran before without a code revision, so there is no "
                     f"result to trust ({ids})")
    except (NotebookError, OSError) as error:
        warn(str(error))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
