"""Checks for proteincad/assay_bridge.py: relax and energy through the sibling `simulations` repo.

    python3 tools/check_assay_bridge.py
    python3 tools/check_assay_bridge.py --run     and run the real OpenMM on six structures

Without --run nothing heavy is needed and no OpenMM is touched: a stand-in `assay` package
in a temporary folder answers the way the real one's `--json -` flag does (the shape in
simulations/assay/contract.py, FORMAT 1) and fails in each way that contract allows, and
the bridge is checked against every one of them. With --run the real repository relaxes
and scores six deposited structures and the bridge's numbers are read against what was
measured there; that is OpenMM, so it is run by an agent working in the `simulations` repo,
not here (docs/status.md of both repositories say what has run).
"""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from proteincad import assay_bridge as bridge                           # noqa: E402

passed = failed = 0
RUN = "--run" in sys.argv
FIXTURES = ROOT / "tools" / "fixtures" / "rcsb"


def check(label, condition, detail=""):
    global passed, failed
    detail = str(detail).replace("\n", " / ")
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
    else:
        failed += 1
        print(f"  FAIL {label}  ({detail})")


def section(title):
    print(f"\n{title}")


def raises(function, *args, **kwargs):
    """The AssayError a call raised, as text; "" when it did not raise one."""
    try:
        function(*args, **kwargs)
    except bridge.AssayError as error:
        return str(error)
    return ""


# What the simulations repository's own docs report, for the six structures the bridge
# is sized against: atoms with hydrogens, seconds for an UNRESTRAINED relax (the slowest
# kind), seconds for a single-point energy. simulations/docs/status.md, 20 Dec 2026, this
# MacBook Air, CPU. With --run these are measured again.
REPORTED = {"1ejg": (642, 3.2, 1.2), "5pti": (892, 8.3, 1.8), "2ci2": (1076, 8.3, 2.3),
            "1ubq": (1231, 71.5, 2.2), "3lzt": (1960, 86.0, 3.7), "1cll": (2201, 99.0, 3.8)}


from assay_stand_in import STAND_IN, make_repo, pdb_with                # noqa: E402


# -------------------------------------------------------------------- the checks

with tempfile.TemporaryDirectory(prefix="assay-bridge-check-") as scratch:
    base = Path(scratch)
    repo = make_repo(base / "simulations")
    logfile = base / "calls.jsonl"
    os.environ[bridge.ASSAY_ENV] = str(repo)
    os.environ["STANDIN_LOG"] = str(logfile)

    def calls():
        if not logfile.exists():
            return []
        return [json.loads(line) for line in logfile.read_text().splitlines() if line.strip()]

    def reset():
        if logfile.exists():
            logfile.unlink()

    small = pdb_with(400)

    section("finding the repository")
    check("the env var names it", bridge.location() == repo, str(bridge.location()))
    check("and it is ready when assay is there", bridge.ready() == "", bridge.ready())
    os.environ[bridge.ASSAY_ENV] = str(base / "nowhere")
    reason = bridge.ready()
    check("a missing folder is a sentence that says what and how", "simulations" in reason
          and bridge.ASSAY_ENV in reason, reason[:90])
    check("and that sentence has no local path in it",
          str(base) not in reason and "/Users/" not in reason, reason)
    check("and says nothing is substituted", "Nothing is substituted" in reason)
    check("so a run with no repository raises rather than returns",
          "simulations" in raises(bridge.relax, small, "a.pdb"))
    del os.environ[bridge.ASSAY_ENV]
    check("with no env var the default is a sibling named simulations",
          bridge.location() == ROOT.parent / "simulations", str(bridge.location()))
    os.environ[bridge.ASSAY_ENV] = str(repo)

    section("counting atoms: what the run will actually simulate")
    check("backbone atoms are counted", bridge.count_atoms(pdb_with(400))[0] == 400)
    check("hydrogens in the file are not counted: the run rebuilds them",
          bridge.count_atoms(pdb_with(400, hydrogens=300))[0] == 400)
    check("waters, ions and ligands are not counted: the run drops them",
          bridge.count_atoms(pdb_with(400, extra="HETATM 9000  O   HOH A 900       1.0 1.0 1.0  1.00 10.00           O\n"
                                                 "HETATM 9001 CA    CA A 901       2.0 2.0 2.0  1.00 10.00          CA\n"))[0] == 400)
    two_models = pdb_with(400).replace("END\n", "ENDMDL\n") + pdb_with(400)
    check("only the first model is counted", bridge.count_atoms(two_models)[0] == 400)
    alt = pdb_with(8).splitlines()
    alt[1] = alt[1][:16] + "B" + alt[1][17:]
    check("the second alternate location of an atom is not counted twice",
          bridge.count_atoms("\n".join(alt) + "\n")[0] == 7)
    check("an element missing from columns 77-78 is read from the name",
          bridge.count_atoms("ATOM      1  CA  ALA A   1       0.0 0.0 0.0  1.00 10.00\n"
                             "ATOM      2  HB2 ALA A   1       0.0 0.0 0.0  1.00 10.00\n"
                             "ATOM      3 1HB  ALA A   1       0.0 0.0 0.0  1.00 10.00\n")[0] == 1)
    ubq = (FIXTURES / "1ubq.pdb").read_text()
    check("1UBQ has 602 heavy atoms, the number the simulations run reported as restrained",
          bridge.count_atoms(ubq)[0] == 602, str(bridge.count_atoms(ubq)))
    for entry, (atoms, _, _) in REPORTED.items():
        guess = bridge.count_atoms((FIXTURES / f"{entry}.pdb").read_text())[1]
        check(f"{entry}: atoms with hydrogens within 8% of the {atoms} the run simulated",
              abs(guess - atoms) / atoms <= 0.08, f"counted {guess}")

    section("the estimate, against what was measured")
    for entry, (atoms, relax_s, energy_s) in REPORTED.items():
        text = (FIXTURES / f"{entry}.pdb").read_text()
        got_relax = bridge.estimate(text, "relax")
        got_energy = bridge.estimate(text, "energy")
        check(f"{entry}: the relax estimate is not below the slowest relax measured ({relax_s} s)",
              got_relax["seconds"] >= relax_s, f"estimated {got_relax['seconds']} s")
        check(f"{entry}: the energy estimate is not below the energy measured ({energy_s} s)",
              got_energy["seconds"] >= energy_s, f"estimated {got_energy['seconds']} s")
    huge = pdb_with(4400)
    big = bridge.estimate(huge, "relax")
    check("a 9,000-atom structure is expected to take over ten minutes",
          bridge.needs_request(big) and not big["measured"], str(big["minutes"]))
    check("a 2,000-atom one is not", not bridge.needs_request(bridge.estimate(pdb_with(1000), "relax")))
    check("the estimate grows faster than the atom count beyond what was measured",
          bridge.estimate(pdb_with(8000), "relax")["seconds"]
          > 2 * bridge.estimate(pdb_with(4000), "relax")["seconds"])
    check("and is linear inside what was measured",
          abs(bridge.estimate(pdb_with(800), "relax")["seconds"]
              - 2 * bridge.estimate(pdb_with(400), "relax")["seconds"]) < 0.3)
    check("the ten-minute line is the owner's: 600 seconds", bridge.REQUEST_OVER_SECONDS == 600)
    check("a file with no polymer atoms has nothing to estimate",
          "no polymer atoms" in raises(bridge.estimate, "HETATM    1  O   HOH A   1       0 0 0\n", "relax"))
    check("an unknown kind is refused", "no such kind" in raises(bridge.estimate, small, "nope"))
    check("the basis is stated, and says it is a guess", "A guess" in big["basis"])

    section("a run through the stand-in")
    reset()
    done = bridge.relax(small, "design one.pdb", restrain="backbone", seed=3)
    seen = calls()
    check("one call was made", len(seen) == 1, str(len(seen)))
    argv = seen[0]["argv"] if seen else []
    check("it asks for the minimise protocol, as JSON on stdout",
          argv[:1] == ["run"] and argv[argv.index("-p") + 1] == "openmm.minimize"
          and argv[argv.index("--json") + 1] == "-", str(argv))
    asked = {item.split("=", 1)[0]: item.split("=", 1)[1]
             for item in (argv[i + 1] for i, a in enumerate(argv) if a == "--set")}
    check("and pins CPU, implicit water, amber14 and rebuilt hydrogens: the only mix that has run",
          all(asked.get(k) == v for k, v in (("platform", "CPU"), ("water", "implicit"),
                                             ("forcefield", "amber14"), ("hydrogens", "rebuild"))),
          str(asked))
    check("and passes the restraint and seed it was given",
          asked.get("restrain") == "backbone" and asked.get("seed") == "3", str(asked))
    check("it runs in the repository's folder", seen and Path(seen[0]["cwd"]).resolve() == repo.resolve())
    check("it passes no PYTHON* variable to the child", seen and seen[0]["python_env"] == [],
          str(seen[0]["python_env"]) if seen else "")
    check("the structure it was handed is a file named for the input, in a scratch folder",
          seen and Path(seen[0]["scratch"]).name.startswith("proteincad-assay-")
          and not Path(seen[0]["scratch"]).exists())
    check("the relaxed file's text comes back, and is the stand-in's file",
          "made by the stand-in" in done["pdb"] and "ATOM" in done["pdb"])
    check("the reply says it ran, and how it was judged", done["ran"] is True and done["judged"] == "pass")
    terms = done["energy"]["terms"]
    check("the energy terms of the real document come through, each in both units",
          {"energy_before", "energy_after", "energy_drop"} <= set(terms)
          and all(abs(v["kj_mol"] / 4.184 - v["kcal_mol"]) < 0.01 for v in terms.values()),
          str(sorted(terms))[:100])
    check("the restraint is reported with what it held and the spring constant",
          done["energy"]["restraint"] and done["energy"]["restraint"].get("k_kj_mol_nm2") == 1000.0,
          str(done["energy"]["restraint"]))
    check("findings come through as sentences, and the dropped calcium is not hidden",
          done["findings"] and all(isinstance(f, str) for f in done["findings"])
          and any(f.startswith("check: dropped 4 metal ions (4 calcium)") for f in done["findings"]),
          str(done["findings"])[:120])
    check("the real document's levels are kept, so a `check` can be told from a `note`",
          any(f.startswith("note: ") for f in done["findings"])
          and any(f.startswith("check: ") for f in done["findings"]))
    check("the engine and code revision are recorded",
          done["engine"]["version"] == "OpenMM stand-in" and done["engine"]["code_rev"] == "abc1234")
    check("the estimate and the limit used are recorded",
          done["estimated_seconds"] > 0 and done["limit_minutes"] == 10.0, str(done["limit_minutes"]))
    check("a clean checkout carries no warning", "warning" not in done)
    leaked = json.dumps({k: v for k, v in done.items() if k != "pdb"})
    check("the reply names no folder of this computer",
          str(repo) not in leaked and "/Users/" not in leaked and "someone" not in leaked, leaked[:100])
    check("the verdict's check rows keep only their numbers, not the engine's free text",
          all(set(row) == {"metric", "op", "limit", "value", "ok"} for row in done["verdict"]["checks"]))

    reset()
    scored = bridge.energy(small, "a.pdb", seed=2)
    argv = calls()[0]["argv"]
    check("an energy asks for the energy protocol and no restraint",
          "openmm.energy" in argv and not any(a.startswith("restrain=") for a in argv), str(argv))
    check("and fixes the same four settings",
          all(f"{k}={v}" in argv for k, v in (("platform", "CPU"), ("water", "implicit"),
                                              ("forcefield", "amber14"), ("hydrogens", "rebuild"))))
    check("and returns the scored file under pdb too", "pdb" in scored)

    os.environ["STANDIN_MODE"] = "dirty"
    check("a revision with uncommitted changes is flagged, because it cannot be traced",
          "uncommitted" in bridge.relax(small, "a.pdb").get("warning", ""))

    check("_findings: a dict becomes `level: text`, a string is kept, an empty or odd one is dropped",
          bridge._findings([{"level": "check", "text": "dropped ions"}, "a plain sentence",
                            {"level": "note", "text": "  "}, {"text": "no level"}, 7, None, ""])
          == ["check: dropped ions", "a plain sentence", "note: no level"])
    check("_findings: a folder of this computer inside a finding is scrubbed",
          "/Users/" not in bridge._findings([{"level": "note", "text": "wrote /Users/someone/x.pdb"}])[0])
    check("_findings: nothing at all is an empty list", bridge._findings(None) == [])

    section("every way it can fail, and none of them a number")
    modes = {
        "exit1": ("could not run", "no usable platform"),
        "exit2": ("refused", "unknown setting"),
        "exit2doc": ("refused", ""),
        "exit1_silent": ("did not answer in JSON", "exit 1"),
        "garbage": ("did not answer in JSON", "exit 0"),
        "empty_exit0": ("did not answer in JSON", "exit 0"),
        "format2": ("contract format", "reads format 1"),
        "tworuns": ("expected one run", ""),
        "outside": ("outside its own folder", ""),
        "nostructure": ("named no structure", ""),
    }
    for mode, (needle, more) in modes.items():
        os.environ["STANDIN_MODE"] = mode
        message = raises(bridge.relax, small, "a.pdb")
        check(f"{mode}: raises, and says {needle!r}", needle in message and more in message, message[:120])
        check(f"{mode}: and the message names no folder of this computer",
              str(repo) not in message and str(base) not in message and "/Users/" not in message
              and "someone" not in message, message[:140])
    os.environ["STANDIN_MODE"] = "ok"
    reset()
    check("the restraint must be one of the four", "restrain" in raises(bridge.relax, small, "a.pdb", restrain="all"))
    check("and nothing was started for it", calls() == [])
    check("a structure with no polymer is refused before anything is run",
          "no polymer atoms" in raises(bridge.energy, "HETATM    1  O   HOH A   1       0 0 0\n", "a.pdb")
          and calls() == [])

    section("the time limit")
    pidfile = base / "grandchild.pid"
    os.environ["STANDIN_MODE"] = "slow"
    os.environ["STANDIN_PIDFILE"] = str(pidfile)
    began = time.time()
    message = raises(bridge._invoke,
                     [sys.executable, "-m", "assay", "run", "-s", str(base / "x.pdb"), "-p", "openmm.minimize"],
                     repo, 2)
    took = time.time() - began
    check("a run past its limit raises, and says nothing was relaxed",
          "stopped after" in message and "Nothing was relaxed" in message, message[:100])
    check("and that is at the limit, not after the child's own sixty seconds", took < 40, f"{took:.1f} s")
    time.sleep(0.5)
    grandchild = int(pidfile.read_text()) if pidfile.exists() else 0
    alive = False
    if grandchild:
        try:
            os.kill(grandchild, 0)
            alive = True
        except ProcessLookupError:
            alive = False
    check("the engine the child started is stopped too, not left heating the laptop",
          grandchild > 0 and not alive, f"pid {grandchild} alive={alive}")
    if alive:
        os.kill(grandchild, signal.SIGKILL)
    check("the message points at the way to ask for more, and its ceiling",
          f"up to {bridge.CEILING_MINUTES} minutes" in message)
    os.environ["STANDIN_MODE"] = "ok"
    check("the default limit is ten minutes and the ceiling an hour",
          bridge.DEFAULT_LIMIT_MINUTES == 10 and bridge.CEILING_MINUTES == 60)
    seen_limits = []
    real_invoke = bridge._invoke

    def capture(argv, where, limit_seconds):
        seen_limits.append(limit_seconds)
        return real_invoke(argv, where, limit_seconds)

    with mock.patch.object(bridge, "_invoke", capture):
        bridge.relax(small, "a.pdb")
        bridge.relax(small, "a.pdb", limit_minutes=30)
        bridge.relax(small, "a.pdb", limit_minutes=500)
        bridge.relax(small, "a.pdb", limit_minutes=0.1)
    check("the limit passed on is what was asked, held between one minute and the ceiling",
          seen_limits == [600.0, 1800.0, 3600.0, 60.0], str(seen_limits))

    section("one run at a time")
    os.environ["STANDIN_MODE"] = "overlap"
    reset()
    threads = [threading.Thread(target=bridge.relax, args=(small, f"t{i}.pdb")) for i in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    spans = sorted((c["began"], c["began"] + 0.6) for c in calls())
    check("two calls from this process never overlap: that would double the heat",
          len(spans) == 2 and spans[0][1] <= spans[1][0] + 0.05, str(spans))
    os.environ["STANDIN_MODE"] = "ok"

    section("input that is not text")
    check("None is not turned into the text 'None' and sent to the engine",
          "no polymer atoms" in raises(bridge.estimate, None, "relax")
          and "no polymer atoms" in raises(bridge.relax, None, "a.pdb"))

# ------------------------------------------------------------------------ the real one
if RUN:
    section("the real repository, real OpenMM (run by an agent in simulations, not here)")
    os.environ.pop(bridge.ASSAY_ENV, None)
    problem = bridge.ready()
    check("the simulations repository is where proteinCAD looks", problem == "", problem)
    if not problem:
        relaxed = {}
        for entry, (atoms, relax_s, energy_s) in REPORTED.items():
            text = (FIXTURES / f"{entry}.pdb").read_text()
            began = time.time()
            got = bridge.relax(text, f"{entry}.pdb", restrain="heavy", seed=1)
            wall = time.time() - began
            relaxed[entry] = got
            metrics = got["metrics"]
            check(f"{entry}: relaxed, judged pass", got["judged"] == "pass", str(got["judged"]))
            check(f"{entry}: the energy went down",
                  metrics["energy_after"] < metrics["energy_before"],
                  f"{metrics['energy_before']} -> {metrics['energy_after']}")
            check(f"{entry}: heavy atoms held near where they were (under 0.5 A)",
                  metrics["rmsd_after_minimization"] < 0.5, str(metrics["rmsd_after_minimization"]))
            check(f"{entry}: the file that came back has atoms", got["pdb"].count("\nATOM") > atoms // 3)
            check(f"{entry}: it took no longer than the estimate ({got['estimated_seconds']} s)",
                  wall <= got["estimated_seconds"], f"{wall:.1f} s")
            check(f"{entry}: engine and settings recorded",
                  got["engine"]["platform"] == "CPU" and got["settings"].get("water") == "implicit",
                  json.dumps(got["engine"])[:90])
            scored = bridge.energy(text, f"{entry}.pdb", seed=1)
            terms = scored["energy"]["terms"]
            check(f"{entry}: a single-point energy is a finite number in both units",
                  "energy_total" in terms and abs(terms["energy_total"]["kcal_mol"] * 4.184
                                                   - terms["energy_total"]["kj_mol"]) < 0.01,
                  json.dumps(terms.get("energy_total")))
        dropped = [f for f in relaxed["1cll"]["findings"]
                   if f.startswith("check: ") and "calcium" in f.lower()]
        check("the 1CLL calcium ions were reported dropped, as a `check` finding",
              bool(dropped), (dropped or relaxed["1cll"]["findings"])[0][:110])
        again = bridge.relax((FIXTURES / "1ubq.pdb").read_text(), "1ubq.pdb", restrain="heavy", seed=1)
        gap = abs(again["metrics"]["energy_after"] - relaxed["1ubq"]["metrics"]["energy_after"])
        check("the same heavy-restrained relax twice: the energies agree within 100 kJ/mol", gap < 100,
              f"{gap:.1f} kJ/mol apart")
        free_a = bridge.relax((FIXTURES / "1ubq.pdb").read_text(), "1ubq.pdb", restrain="none", seed=1)
        free_b = bridge.relax((FIXTURES / "1ubq.pdb").read_text(), "1ubq.pdb", restrain="none", seed=1)
        gap_free = abs(free_a["metrics"]["energy_after"] - free_b["metrics"]["energy_after"])
        check("the same UNrestrained relax twice: measured, and under 500 kJ/mol",
              gap_free < 500, f"{gap_free:.1f} kJ/mol apart (the tool description says tens)")
        from proteincad import stereo
        # Protein atoms only on both sides: the deposited file's waters are clash partners the
        # relaxed file (which has none) does not have, and 10.56 against 0.0 would compare nothing.
        native = stereo.clashscore("".join(
            line for line in (FIXTURES / "1ubq.pdb").read_text().splitlines(True)
            if not line.startswith("HETATM")))
        after = stereo.clashscore(relaxed["1ubq"]["pdb"])
        if native.get("ran") and after.get("ran"):
            check("proteinCAD's own clashscore does not rise after the relax",
                  after["clashscore"] <= native["clashscore"] + 0.01,
                  f"{native['clashscore']} -> {after['clashscore']}")
        else:
            print("  skip proteinCAD's clashscore is not installed here")

print(f"\n{passed} passed, {failed} failed" + ("" if RUN else "  (add --run for the real OpenMM)"))
sys.exit(1 if failed else 0)
