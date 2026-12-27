"""Checks for the MolProbity-style validator (Ramachandran, rotamer, C-beta, geometry).

    python3 tools/check_cctbx.py
    python3 tools/check_cctbx.py --run     and validate real structures with the real cctbx
                                           against what wwPDB publishes for them

This is the instrument, tested alone; tools/check_geometry.py tests the `cctbx` backend row built on it
(proteincad/geometry.py) and docs/molprobity.md says what both do and do not show.
Without --run nothing is installed or downloaded: a stand-in interpreter takes the place of
the cctbx venv's, so the wrapper's contract (always one JSON object, exit codes, option
handling, stdin, environment scrubbing) is checked on any machine.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = ROOT / "tools" / "cctbx_validate" / "validate.py"
FIXTURES = ROOT / "tools" / "fixtures" / "rcsb"
RUN = "--run" in sys.argv
passed = failed = 0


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


# wwPDB's own numbers: attributes of <Entry> in each validation report
# (files.rcsb.org/pub/pdb/validation_reports/<2 chars>/<id>/<id>_validation.xml.gz), read 20 Dec 2026.
#                   rama outliers %, rotamer outliers %, bonds RMSZ, angles RMSZ
WWPDB = {"1CLL": (0.00, 17.21, 0.98, 2.01),
         "1UBQ": (0.00, 8.82, 1.31, 1.87),
         "2CI2": (3.17, 18.64, 0.85, 1.70)}


def wrapper(*args, stdin=None, env=None, timeout=600):
    merged = dict(os.environ)
    merged.update(env or {})
    done = subprocess.run([sys.executable, "-I", str(WRAPPER), *args], input=stdin,
                          capture_output=True, text=True, env=merged, timeout=timeout)
    try:
        body = json.loads(done.stdout.strip().splitlines()[-1]) if done.stdout.strip() else None
    except ValueError:
        body = None
    return done.returncode, body, done.stdout, done.stderr


def stand_in_venv(root: Path, script: str) -> Path:
    (root / "bin").mkdir(parents=True)
    python = root / "bin" / "python"
    python.write_text("#!/bin/sh\n" + script)
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    core = root / "core.py"
    core.write_text("# stand-in core: the stand-in interpreter ignores it\n")
    return root


ECHO = r'''
# argv: -I CORE PATH [options...]; report what arrived, then behave as the file `mode` says.
mode=$(cat "$(dirname "$0")/../mode" 2>/dev/null)
case "$mode" in
  silent) exit 0;;
  slow) sleep 5; exit 0;;
  crash) echo "Traceback: it broke" >&2; exit 1;;
  rejects) printf '{"error":"unreadable"}\n'; exit 2;;
esac
printf '{"ok":true,"args":["%s"],"suffix":"%s","pythonpath":"%s","input_path":"%s"}\n' \
  "$(shift 2; printf '%s","' "$@" | sed 's/","$//')" "${3##*.}" "${PYTHONPATH:-}" "$3"
'''

# ------------------------------------------------------------------ the wrapper
section("not installed: one JSON object, exit 3, and the one command that installs it")
code, body, out, _ = wrapper(str(FIXTURES / "1ubq.pdb"), env={"PROTEINCAD_CCTBX": "/nonexistent-cctbx"})
check("a missing venv is exit 3 with an error and the install command",
      code == 3 and body and "not found" in body["error"]
      and any("tools/cctbx_validate/install.sh" in line for line in body["install"]), out[:90])
check("stdout is exactly one JSON line", len(out.strip().splitlines()) == 1)

section("input and option errors are exit 2, never a traceback")
with tempfile.TemporaryDirectory() as tmp:
    venv = stand_in_venv(Path(tmp) / "venv", ECHO)
    env = {"PROTEINCAD_CCTBX": str(venv), "PROTEINCAD_MP_CORE": str(venv / "core.py")}
    code, body, *_ = wrapper(env=env)
    check("no path given", code == 2 and "give a path" in body["error"])
    code, body, *_ = wrapper("no-such-file.pdb", env=env)
    check("a path that is not a file", code == 2 and "no such file" in body["error"])
    for option in ("--clashscore", "--timeout"):
        code, body, out, err = wrapper(str(FIXTURES / "1ubq.pdb"), option, env=env)
        check(f"{option} with no value", code == 2 and body and "bad option value" in body["error"],
              (err or out)[:70])
    for option in ("--clashscore", "--timeout"):
        code, body, out, err = wrapper(str(FIXTURES / "1ubq.pdb"), option, "abc", env=env)
        check(f"{option} abc", code == 2 and body and "bad option value" in body["error"],
              (err or out)[:70])
    code, body, *_ = wrapper(str(FIXTURES / "1ubq.pdb"), str(FIXTURES / "1cll.pdb"), env=env)
    check("a second path", code == 2 and "unexpected argument" in body["error"])
    code, body, *_ = wrapper("-", stdin="  \n", env=env)
    check("empty stdin", code == 2 and "empty stdin" in body["error"])

section("what the wrapper hands the interpreter, and what it does with the answer")
with tempfile.TemporaryDirectory() as tmp:
    venv = stand_in_venv(Path(tmp) / "venv", ECHO)
    env = {"PROTEINCAD_CCTBX": str(venv), "PROTEINCAD_MP_CORE": str(venv / "core.py"),
           "PYTHONPATH": "/some/other/python"}
    code, body, *_ = wrapper(str(FIXTURES / "1ubq.pdb"), "--clashscore", "3.1", "--no-cdl", env=env)
    check("a path and options reach the interpreter in that order",
          code == 0 and body and body["args"][0].endswith("1ubq.pdb")
          and body["args"][1:] == ["--clashscore", "3.1", "--no-cdl"], str(body)[:110])
    check("PYTHONPATH is not passed on: the venv must not import the caller's modules",
          body and body["pythonpath"] == "", str(body.get("pythonpath")))
    code, body, *_ = wrapper("-", stdin="data_1abc\nloop_\n_atom_site.group_PDB\nATOM 1 N\n", env=env)
    check("mmCIF on stdin is written as .cif and reported as <stdin>",
          body and body["suffix"] == "cif" and body["input_path"] == "<stdin>", str(body)[:80])
    code, body, *_ = wrapper("-", stdin="ATOM      1  N   ALA A   1       0.0   0.0   0.0\n", env=env)
    check("PDB on stdin is written as .pdb", body and body["suffix"] == "pdb", str(body)[:80])
    for mode, expect_code, expect_text in (("silent", 4, "no JSON"), ("crash", 4, "no JSON"),
                                           ("rejects", 2, "unreadable")):
        (venv / "mode").write_text(mode)
        code, body, *_ = wrapper(str(FIXTURES / "1ubq.pdb"), env=env)
        check(f"interpreter that is {mode}: exit {expect_code}, still one JSON object",
              code == expect_code and body and expect_text in json.dumps(body), str(body)[:80])
    (venv / "mode").write_text("slow")
    code, body, *_ = wrapper(str(FIXTURES / "1ubq.pdb"), "--timeout", "0.5", env=env)
    check("a validator that hangs is stopped and says so", code == 4 and body
          and "timed out" in body["error"], str(body)[:80])

# ----------------------------------------------------------------- the real thing
section("real cctbx against wwPDB" if RUN else "real cctbx (skipped; --run)")
if RUN:
    probe_code, probe_body, probe_out, _ = wrapper(str(FIXTURES / "1ubq.pdb"))
    check("cctbx is installed (sh tools/cctbx_validate/install.sh)", probe_code == 0, probe_out[:90])
    if probe_code == 0:
        results = {}
        for entry, (rama, rota, bonds, angles) in WWPDB.items():
            code, body, *_ = wrapper(str(FIXTURES / f"{entry.lower()}.pdb"))
            results[entry] = body
            check(f"{entry}: ran", code == 0 and body and body["ramachandran"]["status"] == "ok")
            r = body["ramachandran"]["percent_outliers"]
            o = body["rotamer"]["percent_outliers"]
            b = body["geometry"]["bonds"]["rmsz"]
            a = body["geometry"]["angles"]["rmsz"]
            check(f"{entry}: Ramachandran outliers {r}% = wwPDB {rama}%", abs(r - rama) <= 0.01)
            check(f"{entry}: rotamer outliers {o}% = wwPDB {rota}%", abs(o - rota) <= 0.01)
            check(f"{entry}: bond RMSZ {b} within 3% of wwPDB {bonds}", abs(b - bonds) / bonds <= 0.03)
            check(f"{entry}: angle RMSZ {a} within 3% of wwPDB {angles}", abs(a - angles) / angles <= 0.03)

        # A control that can fail: the default targets are the ones that reproduce wwPDB. With
        # plain Engh & Huber targets the same structure must NOT agree.
        code, plain, *_ = wrapper(str(FIXTURES / "1cll.pdb"), "--no-cdl")
        gap = abs(plain["geometry"]["bonds"]["rmsz"] - 0.98) / 0.98
        check("without the conformation-dependent targets 1CLL's bond RMSZ is >10% off wwPDB",
              code == 0 and gap > 0.10, f"{plain['geometry']['bonds']['rmsz']} vs 0.98")

        ubq = (FIXTURES / "1ubq.pdb").read_text()

        def shifted(text, low, high, dx, dy):
            lines = []
            for line in text.splitlines():
                if line.startswith(("ATOM", "HETATM")) and low <= int(line[22:26]) <= high:
                    line = (line[:30] + f"{float(line[30:38]) + dx:8.3f}"
                            f"{float(line[38:46]) + dy:8.3f}" + line[46:])
                lines.append(line)
            return "\n".join(lines) + "\n"
        code, damaged, *_ = wrapper("-", stdin=shifted(ubq, 20, 30, 1.0, 0.7))
        native = results["1UBQ"]["geometry"]
        check("ubiquitin with one block pushed ~1.2 A: bond and angle RMSZ both rise by 40%+",
              code == 0 and damaged["geometry"]["bonds"]["rmsz"] >= 1.4 * native["bonds"]["rmsz"]
              and damaged["geometry"]["angles"]["rmsz"] >= 1.4 * native["angles"]["rmsz"],
              f"bonds {native['bonds']['rmsz']} -> {damaged['geometry']['bonds']['rmsz']}, "
              f"angles {native['angles']['rmsz']} -> {damaged['geometry']['angles']['rmsz']}")

        backbone = "\n".join(l for l in ubq.splitlines()
                             if l.startswith("ATOM") and l[12:16].strip() in ("N", "CA", "C", "O")) + "\n"
        code, bare, *_ = wrapper("-", stdin=backbone)
        check("a bare backbone: Ramachandran runs, rotamer and C-beta say not measured, no score",
              code == 0 and bare["ramachandran"]["n_total"] > 0
              and bare["rotamer"]["status"] == "not_measured" and bare["cbeta"]["status"] == "not_measured"
              and bare["molprobity_score"].get("value") is None, str(bare["rotamer"]["status"]))
        cll = results["1CLL"]
        check("1CLL's calcium ions and ethanol are named as not validated, and nothing crashes",
              any("ligands/ions" in w for w in cll["warnings"]), str(cll["warnings"])[:90])
        code, scored, *_ = wrapper(str(FIXTURES / "1ubq.pdb"), "--clashscore", "10.56")
        check("the overall MolProbity score is computed only when a clashscore is supplied",
              code == 0 and scored["molprobity_score"]["value"] is not None
              and results["1UBQ"]["molprobity_score"].get("value") is None,
              str(scored["molprobity_score"].get("value")))

print(f"\n{passed} passed, {failed} failed" + ("" if RUN else "  (add --run for real cctbx)"))
sys.exit(1 if failed else 0)
