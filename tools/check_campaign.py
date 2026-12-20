"""Checks for campaign memory: dedupe, the brief's cap, and provenance.

    python3 tools/check_campaign.py

Everything runs in a temporary directory, except the last section, which checks
the campaigns committed in this repository.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import jobs, notebook as nb                          # noqa: E402

passed = failed = 0


def check(label, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {label}")
    else:
        failed += 1
        print(f"  FAIL {label}  ({detail})")


def section(title):
    print(f"\n{title}")


def refusal(function, *args):
    try:
        function(*args)
    except nb.NotebookError as error:
        return str(error)
    return ""


def cli(*args, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    before = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nb.main(["--root", str(HOME), *args])
    finally:
        sys.stdin = before
    return code, out.getvalue(), err.getvalue()


SPEC = {"version": 1, "kind": "binder", "mode": "symmetry", "model": "cloud",
        "target": {"name": "de novo", "pdb": "ATOM      1  CA  GLY A   1\n" * 40},
        "binder": {"lengthMin": 480, "lengthMax": 480},
        "run": {"numDesigns": 1, "seed": 7, "symmetry": "c4"}}
REV = "0123456789ab"


def changed(path, value):
    spec = copy.deepcopy(SPEC)
    at = spec
    for key in path[:-1]:
        at = at[key]
    at[path[-1]] = value
    return spec


def run_draft(spec=SPEC, **more):
    return {"type": "run", "tool": "submit_design", "inputs": {"spec": spec},
            "code_rev": REV, **more}


with tempfile.TemporaryDirectory() as temporary:
    HOME = Path(temporary) / "campaigns"
    goal_file = Path(temporary) / "goal.yaml"
    goal_file.write_text('id: rotor\ngoal: "a rotor that turns"\n'
                         "metric: rmsd_to_backbone\nbetter: lower\n")
    spec_file = Path(temporary) / "spec.json"
    spec_file.write_text(json.dumps(SPEC))

    section("the spec hash")
    same = nb.spec_digest(SPEC)
    check("key order does not matter",
          nb.spec_digest(dict(reversed(list(SPEC.items())))) == same)
    check("a file name or job number does not matter",
          nb.spec_digest({**changed(["target", "name"], "x"), "source": {"job": 3}}) == same)
    check("the validator's engine default does not matter",
          nb.spec_digest({**SPEC, "engine": "rfdiffusion"}) == same)
    for label, path, value in [
            ("seed", ["run", "seed"], 8), ("length", ["binder", "lengthMax"], 481),
            ("runner", ["model"], "mock"), ("coordinates", ["target", "pdb"], "ATOM 2"),
            ("a setting nobody listed", ["run", "brandNew"], True)]:
        check(f"{label} does", nb.spec_digest(changed(path, value)) != same)
    check("the caller's spec is left alone", SPEC["target"]["name"] == "de novo")
    check("NaN is refused", refusal(nb.spec_digest, {"x": float("nan")}))

    section("dedupe")
    code, out, _ = cli("new", "c1", "--goal", str(goal_file))
    check("new makes the four files", code == 0 and sorted(
        p.name for p in (HOME / "c1").iterdir()) ==
        ["brief.md", "goal.yaml", "journal.jsonl", "ledger.json"])
    code, out, err = cli("dedupe", str(spec_file))
    check("a spec that never ran prints nothing", (code, out, err) == (0, "", ""), out + err)
    code, out, _ = cli("log", "-c", "c1", stdin=json.dumps(run_draft()))
    run_id = out.strip()
    check("log prints the new record's id", code == 0 and len(run_id) == 12)
    code, out, _ = cli("dedupe", str(spec_file))
    row = json.loads(out) if out else {}
    check("then dedupe prints the prior run", row.get("run") == run_id, out)
    check("with its provenance", row.get("code_rev") == REV)
    check("the coordinates are not in the journal",
          "ATOM      1" not in (HOME / "c1" / "journal.jsonl").read_text())
    spec_file.write_text(json.dumps(changed(["run", "seed"], 99)))
    check("a different seed is not a hit", cli("dedupe", str(spec_file))[1] == "")
    cli("new", "c2", "--goal", str(goal_file))
    spec_file.write_text(json.dumps(SPEC))
    check("a hit is found from any campaign", run_id in cli("dedupe", str(spec_file))[1])
    spec_file.write_text("{ nope")
    check("a broken spec file is an error, not a miss", cli("dedupe", str(spec_file))[0] == 1)

    section("provenance")
    c1 = nb.pick(HOME, "c1")
    old = changed(["run", "seed"], 1)
    c1.append([run_draft(old, code_rev=nb.UNRECORDED, outputs={"plddt": 99})])
    ledger = c1.ledger()
    check("an unrecorded run is journaled", len(c1.read()[0]) == 2)
    check("and is not a ledger row", [r["run"] for r in ledger["rows"]] == [run_id])
    check("and its numbers are nowhere in the ledger",
          "99" not in json.dumps([{k: v for k, v in e.items() if k not in ("id", "spec_hash")}
                                  for e in ledger["excluded"]]))
    spec_file.write_text(json.dumps(old))
    code, out, err = cli("dedupe", str(spec_file))
    check("dedupe gives no result for it, and says why on stderr",
          out == "" and "without a code revision" in err, out + err)
    for runner in nb.ELSEWHERE:
        draft = {"type": "run", "tool": "t", "inputs": {"spec": changed(["model"], runner)}}
        check(f"a {runner} run with no worker hash is not stamped with this checkout",
              nb.make_record(draft, "c1")["code_rev"] == nb.UNRECORDED)
    draft = {"type": "run", "tool": "t", "inputs": {"spec": SPEC},
             "outputs": {"worker": "abcdef012345"}}
    check("a worker's own hash is used",
          nb.make_record(draft, "c1")["code_rev"] == "worker:abcdef012345")
    check("the runner list matches jobs.ELSEWHERE", nb.ELSEWHERE == jobs.ELSEWHERE)
    local = nb.make_record({"type": "run", "tool": "t",
                            "inputs": {"spec": changed(["model"], "mock")}}, "c1")
    check("a local run gets this checkout's revision",
          nb.CODE_REV.match(local["code_rev"]), local["code_rev"])
    check("a made-up revision is refused",
          refusal(c1.append, [run_draft(code_rev="latest")]))
    check("an unknown field is refused", refusal(c1.append, [{**run_draft(), "notes": "x"}]))
    check("a wrong spec_hash is refused",
          refusal(c1.append, [run_draft(spec_hash="0" * 16)]))
    check("the schema has no more than 12 fields", len(nb.FIELDS) <= 12)

    text = (HOME / "c1" / "journal.jsonl").read_text()
    forged = json.loads(text.splitlines()[0])
    forged["outputs"] = {"rmsd_to_backbone": 0.01}
    (HOME / "c1" / "journal.jsonl").write_text(text + json.dumps(forged) + "\n{\"cut")
    records, problems = c1.read()
    check("a hand-edited line and a cut-off line are both skipped",
          len(records) == 2 and len(problems) == 2, problems)
    c1.append([run_draft(changed(["run", "seed"], 2))])
    check("appending after a cut-off line keeps the new record", len(c1.read()[0]) == 3)
    (HOME / "c1" / "journal.jsonl").write_text(
        "".join(l + "\n" for l in (HOME / "c1" / "journal.jsonl").read_text().splitlines()
                if l not in (json.dumps(forged), '{"cut')))
    wanted = c1.rebuild()
    (HOME / "c1" / "ledger.json").write_text('{"rows": [{"run": "invented"}]}')
    check("an edited ledger.json changes no answer",
          "invented" not in cli("query", "--goal", "rotor")[1])
    (HOME / "c1" / "ledger.json").unlink()
    check("the ledger rebuilds from the journal", c1.rebuild() == wanted)

    section("verdicts and queries")
    judge = {"type": "verdict", "tool": "esmfold", "inputs": {"run": run_id},
             "verdict": "fail", "outputs": {"rmsd_to_backbone": 19.8},
             "scorer_version": "esmfold-v1", "code_rev": REV}
    check("numbers without a scorer version are refused",
          refusal(c1.append, [{**judge, "scorer_version": None}]))
    check("a verdict on an unknown run is refused",
          refusal(c1.append, [{**judge, "inputs": {"run": "feedfeedfeed"}}]))
    before = (HOME / "c1" / "journal.jsonl").read_text()
    check("a bad record means none of the batch is written",
          refusal(c1.append, [judge, {"type": "lesson"}])
          and (HOME / "c1" / "journal.jsonl").read_text() == before)
    c1.append([judge])
    c1.append([run_draft(changed(["run", "seed"], 3), verdict="pass",
                         outputs={"rmsd_to_backbone": 0.5}, scorer_version="esmfold-v1")])
    rows = [json.loads(l) for l in cli("query", "--goal", "rotor", "--tried")[1].splitlines()]
    check("--tried is one row an attempt", len(rows) == 3, len(rows))
    judged = next(r for r in rows if r["run"] == run_id)
    check("the verdict lands on its run's row",
          judged["verdict"] == "fail" and judged["outputs"]["rmsd_to_backbone"] == 19.8)
    out = cli("query", "--goal", "rotor", "--failed")[1]
    check("--failed is only the failures", out.count("\n") == 1 and run_id in out)
    out = cli("query", "--goal", "rotor", "--best", "1")[1]
    check("--best follows the goal's metric",
          json.loads(out)["outputs"]["rmsd_to_backbone"] == 0.5, out)
    check("a goal nobody has is an error", cli("query", "--goal", "nope")[0] == 1)

    section("lessons")
    lesson = {"type": "lesson", "code_rev": REV, "outputs": {
        "text": "Pin the length, e.g. 480, for rotors with lengthMax>400 and rmsd 0.5.",
        "evidence": [run_id], "n": 3}}
    check("one sentence with evidence and n is accepted", len(c1.append([lesson])) == 1)
    for label, key, value in [("two sentences", "text", "Do this. Then that."),
                              ("no evidence", "evidence", []), ("no n", "n", None),
                              ("n of zero", "n", 0)]:
        bad = copy.deepcopy(lesson)
        bad["outputs"][key] = value
        check(f"{label} is refused", refusal(c1.append, [bad]))
    check("a decision needs a why", refusal(c1.append, [
        {"type": "decision", "outputs": {"text": "x"}, "code_rev": REV}]))

    section("the cap")
    brief = HOME / "c1" / "brief.md"
    kept = brief.read_text()
    long = "Symmetric rotors need one fixed length.\n" * 400
    code, _, err = cli("brief", "-c", "c1", "--write", stdin=long)
    check("a brief over the cap fails the write", code == 1 and "cap" in err, err)
    check("and leaves the old brief as it was", brief.read_text() == kept)
    edge = "a\n" * (nb.BRIEF_TOKEN_CAP // 2)
    check("exactly at the cap is written",
          nb.estimate_tokens(edge) == nb.BRIEF_TOKEN_CAP
          and cli("brief", "-c", "c1", "--write", stdin=edge)[0] == 0)
    check("one token over is not",
          cli("brief", "-c", "c1", "--write", stdin=edge + "a")[0] == 1)
    for label, dense in [("one unbroken string", "x" * 8100), ("digits", "7" * 4100),
                         ("punctuation", "=" * 2100), ("non-ASCII", "蛋" * 1400)]:
        check(f"{label} cannot slip under it", nb.estimate_tokens(dense) > 2000)
    check("an empty brief is refused", cli("brief", "-c", "c1", "--write", stdin="  \n")[0] == 1)
    brief.write_text(long)
    code, out, _ = cli("brief", "-c", "c1")
    check("a brief edited past the cap by hand is not printed", code == 1 and out == "")
    check("with two campaigns, brief wants to be told which", cli("brief")[0] == 1)

    section("the goal file")
    for label, text in [("nesting", "goal: x\nmore:\n  a: 1\n"), ("a block", "goal: |\n"),
                        ("no goal", "id: a\n"), ("a metric alone", "goal: x\nmetric: m\n")]:
        check(f"{label} is refused", refusal(nb.parse_goal, text))

section("the campaigns in this repository")
for campaign in nb.all_campaigns(ROOT / "campaigns"):
    records, problems = campaign.read()
    check(f"{campaign.id}: every journal line reads back", not problems, problems[:3])
    check(f"{campaign.id}: ledger.json is what the journal gives",
          json.loads(campaign.ledger_path.read_text()) == campaign.ledger())
    check(f"{campaign.id}: the brief is under the cap", not refusal(campaign.brief))
    known = {r["id"] for r in records}
    cited = [e for r in records if r["type"] == "lesson" for e in r["outputs"]["evidence"]]
    # A lesson may cite a record id or a path (CLAUDE.md, and `outputs.evidence` in
    # notebook.py), so a citation resolves if it is either one that exists.
    unresolved = {e for e in cited if e not in known and not (ROOT / str(e)).exists()}
    check(f"{campaign.id}: every cited record or path exists", not unresolved, unresolved)

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
