"""Checks for the clashscore backend: what it counts, what it refuses, and how it installs.

    python3 tools/check_molprobity.py
    python3 tools/check_molprobity.py --run     and score real structures with the real
                                                `reduce` and `probe`, against wwPDB

Without --run nothing is built or downloaded: two stand-in programs take the place of
`reduce` and `probe`, print the lines the real ones print (the format was read off the real
output on 20 Dec 2026, including the row `-ONCE` repeats from both ends) and RECORD the
arguments they were given, so the recipe is pinned as well as the arithmetic. With --run the
real pair is used on six deposited structures and scored against the clashscore wwPDB
publishes for them.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import stereo                                          # noqa: E402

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


# wwPDB's own clashscore, the `clashscore` attribute of <Entry> in each entry's validation
# report (files.rcsb.org/pub/pdb/validation_reports/<2 chars>/<id>/<id>_validation.xml.gz),
# read 20 Dec 2026. The coordinates in tools/fixtures/rcsb/ are byte-identical to the files
# RCSB serves. 3LZT (18% alternate conformers), 5PTI (joint X-ray/neutron with deposited
# hydrogens) and 1EJG (0.0 on one earlier recipe) are the entries the first recipe got wrong.
WWPDB = {"1CLL": 29.17, "1UBQ": 10.56, "2CI2": 18.64, "3LZT": 13.64, "5PTI": 5.45, "1EJG": 1.15}


# --------------------------------------------------------------------- stand-ins
def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def make_install(root: Path, *, reduce=True, probe=True, record=None) -> Path:
    """A fake install. `reduce` echoes its input and logs its arguments; `probe` logs its
    arguments, answers the atom-count run with a number from a file and the contact run with
    the rows in another, and exits the way the REAL probe does on an error: 1."""
    (root / "bin").mkdir(parents=True)
    (root / "atoms_selected").write_text("10")
    if reduce:
        _executable(root / "bin" / "reduce", f"""
case "$1" in -version) echo "reduce.4.7.stand-in"; exit 0;; esac
echo "$@" >> "{root}/reduce_calls.txt"
mode=$(cat "{root}/reduce_mode" 2>/dev/null)
[ "$mode" = "empty" ] && exit 0
tmp=$(mktemp)
cat > "$tmp"
case " $* " in
  *" -TRIM "*) cp "$tmp" "{root}/saw_trim.pdb";;
  *) cp "$tmp" "{root}/saw_build.pdb";;
esac
cat "$tmp"; rm -f "$tmp"
[ "$mode" = "exit2" ] && exit 2
[ "$mode" = "abandoned" ] && case " $* " in *" -OH "*) exit 1;; esac
exit 0
""")
    if probe:
        _executable(root / "bin" / "probe", f"""
case "$1" in -version) echo "probe.2.26.stand-in"; exit 0;; esac
echo "$@" >> "{root}/probe_calls.txt"
mode=$(cat "{root}/probe_mode" 2>/dev/null)
[ "$mode" = "fail" ] && {{ echo "probe: it broke" >&2; exit 2; }}
[ "$mode" = "exit1" ] && {{ echo "ERROR: unrecognized flag, -BOGUSFLAG" >&2; exit 1; }}
code=0; [ "$mode" = "exit1_after_output" ] && code=1
case " $* " in
  *" -DUMPATOMINFO "*)
    [ "$mode" = "atomfail" ] && {{ echo "probe: no atoms" >&2; exit 1; }}
    echo "atoms selected: $(cat "{root}/atoms_selected")"; exit $code;;
esac
cat "{root}/probe_output.txt"; echo "probe: warning something" >&2; exit $code
""")
    if record is not None:
        (root / "setup.json").write_text(json.dumps(record))
    return root


def atom(serial, name, res, number, *, element="C", occupancy=1.00, chain="A", kind="ATOM"):
    return (f"{kind:<6}{serial:>5} {name:<4} {res:>3} {chain}{number:>4}    "
            f"{1.0 * serial:8.3f}{0.0:8.3f}{0.0:8.3f}{occupancy:6.2f}{10.0:6.2f}"
            f"          {element:>2}\n")


def threaded_structure() -> str:
    """A leucine with its side chain, a glycine, one water, one low-occupancy atom."""
    lines = [atom(1, "N", "LEU", 1, element="N"), atom(2, "CA", "LEU", 1), atom(3, "C", "LEU", 1),
             atom(4, "O", "LEU", 1, element="O"), atom(5, "CB", "LEU", 1),
             atom(6, "CG", "LEU", 1), atom(7, "CD1", "LEU", 1), atom(8, "CD2", "LEU", 1),
             atom(9, "N", "GLY", 2, element="N"), atom(10, "CA", "GLY", 2),
             atom(11, "O", "HOH", 90, element="O", kind="HETATM"),
             atom(12, "CG", "LEU", 1, occupancy=0.20)]
    return "".join(lines) + "END\n"


def backbone_of(residue_names, *, extra=()) -> str:
    """N, CA, C, O (and CB for non-glycine) of each residue, plus any `extra` atom lines."""
    lines, serial = [], 0
    for number, resname in enumerate(residue_names, 1):
        for name, element in (("N", "N"), ("CA", "C"), ("C", "C"), ("O", "O")):
            serial += 1
            lines.append(atom(serial, name, resname, number, element=element))
        if resname != "GLY":
            serial += 1
            lines.append(atom(serial, "CB", resname, number))
    return "".join(lines) + "".join(extra) + "END\n"


def probe_row(kind, a, b, gap, deepest=None):
    """One `-U -CON` row: :1->2:type:source:target:dots:min-gap:gap:...

    Field 6 is the deepest overlap probe saw for the pair and field 7 the gap the 0.4 A cut is
    applied to (as mmtbx does); they differ, and one test below depends on it."""
    deepest = gap if deepest is None else deepest
    return (f":1->2:{kind}:{a}:{b}:5:{deepest}:{gap}:1.0:2.0:3.0:0.3:-0.1:C:C:1.0:2.0:3.0:"
            "10.00:10.00\n")


X, Y = " A   1 LEU  HB2 ", " A   2 GLY  HA3 "
ROWS = "".join([
    probe_row("bo", X, Y, -0.55, -0.70),
    probe_row("bo", Y, X, -0.62, -0.62),                                    # same pair, far end
    probe_row("bo", " A   1 LEU  CD1 ", " A  90 HOH  O   ", -0.91, -0.95),  # a water: counts
    probe_row("so", " A   1 LEU  CG  ", " A   2 GLY  N   ", -0.20),         # small overlap
    probe_row("cc", " A   1 LEU  CA  ", " A   2 GLY  CA  ", 0.10),
    probe_row("bo", " A   1 LEU  HD11", " A   1 LEU  HD21", -0.45, -0.50),
    probe_row("bo", " A   1 LEU  HG  ", " A   2 GLY  HA2 ", -0.35, -0.90),  # deep once, gap -0.35
    probe_row("bo", " A   1 LEU  O   ", " A   2 GLY  N   ", -0.50),         # ...and hydrogen
    probe_row("hb", " A   1 LEU  O   ", " A   2 GLY  N   ", -0.50),         # bonded: not a clash
])
SO_AND_CC_ONLY = probe_row("so", X, Y, -0.20) + probe_row("cc", X, Y, 0.10)


def run_with(install: Path, text: str, *, probe_text=ROWS, atoms="10", reduce_mode="",
             probe_mode="", **kw):
    (install / "probe_output.txt").write_text(probe_text)
    (install / "atoms_selected").write_text(atoms)
    (install / "reduce_mode").write_text(reduce_mode)
    (install / "probe_mode").write_text(probe_mode)
    for log in ("reduce_calls.txt", "probe_calls.txt"):
        (install / log).unlink(missing_ok=True)
    with mock.patch.dict(os.environ, {stereo.MOLPROBITY_DIR_ENV: str(install)}):
        return stereo.clashscore(text, **kw)


def calls(install: Path, name: str) -> list[str]:
    path = install / f"{name}_calls.txt"
    return path.read_text().splitlines() if path.exists() else []


# ------------------------------------------------------------------------ the checks
section("absent: refuses by name and substitutes nothing")
with tempfile.TemporaryDirectory() as tmp:
    nothing = Path(tmp) / "nothing"
    fake_path = Path(tmp) / "onpath"
    make_install(fake_path)                                     # reduce+probe that PATH could find
    env = {stereo.MOLPROBITY_DIR_ENV: str(nothing), "PATH": f"{fake_path / 'bin'}:{os.environ['PATH']}"}
    with mock.patch.dict(os.environ, env):
        ready, why = stereo.probe_ready()
        reply = stereo.clashscore(threaded_structure())
        rows = stereo.backends()
    check("an empty install directory is absent, and PATH is NOT consulted when the directory is named",
          ready is False and reply["available"] is False, why[:70])
    check("the refusal names the one command that installs it",
          "python3 -m proteincad.stereo setup" in why)
    check("an absent reply carries no number at all",
          "clashscore" not in reply and "bad_overlaps" not in reply)
    check("the rows keep their order and the probe row is absent",
          [r["id"] for r in rows] == ["probe", "cctbx", "rosetta"] and not rows[0]["available"])

with tempfile.TemporaryDirectory() as tmp:
    half = make_install(Path(tmp) / "half", probe=False)
    with mock.patch.dict(os.environ, {stereo.MOLPROBITY_DIR_ENV: str(half)}):
        ready, why = stereo.probe_ready()
    check("one binary without the other is absent, and says which is missing",
          ready is False and "`probe` is not installed" in why, why[:70])

section("what it counts (stand-in programs printing real-format rows)")
with tempfile.TemporaryDirectory() as tmp:
    install = make_install(Path(tmp) / "mp")
    got = run_with(install, threaded_structure())
    check("it ran", got.get("ran") is True, str(got.get("why", "")))
    check("a pair listed from both ends is ONE overlap (rows: 4 bo for X-Y/Y-X/water/D-E counted)",
          got.get("bad_overlaps") == 3, f"bad_overlaps={got.get('bad_overlaps')}")
    check("a `bo` row whose gap column is above -0.4 is not a clash even if its deepest overlap is",
          not any(w["atoms"] == ["A 1 LEU HG", "A 2 GLY HA2"] for w in got.get("worst", [])))
    check("a pair that is also a hydrogen bond is not a clash",
          not any(w["atoms"] == ["A 1 LEU O", "A 2 GLY N"] for w in got.get("worst", [])))
    check("the atom count is probe's own `atoms selected`: 3 pairs / 10 atoms = 300.0",
          got.get("atoms") == 10 and got.get("clashscore") == 300.0, f"{got.get('clashscore')}")
    twenty = run_with(install, threaded_structure(), atoms="20")
    check("a different count from probe changes the score, so it is not recounted here",
          twenty.get("atoms") == 20 and twenty.get("clashscore") == 150.0, f"{twenty.get('clashscore')}")
    worst = got.get("worst", [])
    check("worst pairs are most overlapping first, by the deepest overlap, as positive angstroms",
          [w["overlap"] for w in worst] == [0.95, 0.7, 0.5]
          and worst[0]["atoms"] == ["A 1 LEU CD1", "A 90 HOH O"], str(worst[:1]))
    only = run_with(install, threaded_structure(), probe_text=SO_AND_CC_ONLY)
    check("small overlaps and close contacts alone make zero clashes, and that is a real result",
          only.get("ran") is True and only.get("bad_overlaps") == 0 and only.get("clashscore") == 0.0)
    check("the reply names the tool versions and that they came from the install",
          got.get("tools") == {"reduce": "reduce.4.7.stand-in", "probe": "probe.2.26.stand-in",
                               "from": "install"}, str(got.get("tools")))
    check("a threaded structure carries no backbone warning", "warning" not in got)
    check("`worst` can be capped", len(run_with(install, threaded_structure(), worst=1)["worst"]) == 1)

    run_with(install, threaded_structure())
    first, second = calls(install, "reduce")[:2]
    check("reduce is run twice: -TRIM, then MolProbity's own flags",
          "-TRIM" in first and second.split()[1:] == ["-OH", "-HIS", "-FLIP", "-PEN9999", "-KEEP", "-ALLALT", "-"],
          f"{first!r} / {second!r}")
    contact, atom_count = calls(install, "probe")[:2]
    check("probe is asked for contacts with the 0.4 A selection and each pair once",
          all(flag in contact.split() for flag in ("-U", "-MC", "-HET", "-ONCE", "-CON"))
          and "ogt10 not water" in contact and contact.count("ogt10") == 2, contact)
    check("probe is asked for its own atom count with the same selection",
          "-DUMPATOMINFO" in atom_count and "ogt10 not water" in atom_count, atom_count)
    check("nuclear distances are not used for an ordinary structure",
          not any("nuclear" in line.lower() for line in calls(install, "probe")))

    neutron = "EXPDTA    X-RAY DIFFRACTION; NEUTRON DIFFRACTION\n" + threaded_structure()
    got_n = run_with(install, neutron)
    check("a neutron entry gets nuclear distances on both probe runs, and the reply says so",
          all("-NUClear" in line for line in calls(install, "probe")[:2])
          and "nuclear" in got_n and len(calls(install, "probe")) == 2, str(got_n.get("nuclear"))[:50])

    bare = run_with(install, backbone_of(["GLY"] * 4 + ["ALA"] * 2), probe_text="")
    check("a bare backbone reads clean AND says it has no side chains",
          bare.get("clashscore") == 0.0 and "NO SIDE CHAINS" in bare.get("warning", ""))
    stray = run_with(install, backbone_of(["LEU"] * 6, extra=[atom(99, "CG", "LEU", 1)]),
                     probe_text="")
    check("one stray side-chain atom does not turn a backbone into a design",
          "NO SIDE CHAINS" in stray.get("warning", ""))
    old_style = backbone_of(["LEU"] * 4, extra=[
        "ATOM  %5d 1HB  LEU A%4d       0.000   0.000   0.000  1.00 10.00\n" % (100 + n, n)
        for n in range(1, 5)])
    check("old-style hydrogen names (`1HB`) are not side-chain atoms",
          "NO SIDE CHAINS" in run_with(install, old_style, probe_text="").get("warning", ""))
    sided = backbone_of(["LEU"] * 4, extra=[atom(100 + n, "CG", "LEU", n) for n in range(1, 4)])
    check("three of four residues with a side-chain atom is a design",
          "warning" not in run_with(install, sided, probe_text=""))

    no_occupancy = "".join(line[:54].rstrip().ljust(54) + "\n" if line.startswith(("ATOM", "HETATM"))
                           else line for line in threaded_structure().splitlines(True))
    run_with(install, no_occupancy)
    sent = [l for l in (install / "saw_trim.pdb").read_text().splitlines() if l.startswith(("ATOM", "HETATM"))]
    check("atoms with no occupancy column are given 1.00 before reduce sees them",
          sent and all(l[54:60] == "  1.00" for l in sent), sent[0][50:62] if sent else "")

    two_models = ("MODEL        1\n" + threaded_structure().replace("END\n", "")
                  + "ENDMDL\nMODEL        2\n" + atom(1, "N", "LEU", 1, element="N") + "ENDMDL\nEND\n")
    got_m = run_with(install, two_models)
    sent = (install / "saw_trim.pdb").read_text()
    check("only the first model reaches reduce, and the reply says it scored one of two",
          "MODEL        2" not in sent and got_m.get("models", {}).get("in_file") == 2
          and got_m["models"]["scored"] == 1, str(got_m.get("models")))
    no_end = ("MODEL        1\n" + threaded_structure().replace("END\n", "")
              + "MODEL        2\n" + atom(1, "N", "LEU", 1, element="N") + "END\n")
    got_m = run_with(install, no_end)
    check("MODEL records with no ENDMDL are cut at the second MODEL, not piled together",
          "MODEL        2" not in (install / "saw_trim.pdb").read_text()
          and got_m.get("models", {}).get("in_file") == 2)
    check("a single-model file carries no `models` note", "models" not in got)

section("failures are `ran: false` with a reason, never a zero")
with tempfile.TemporaryDirectory() as tmp:
    install = make_install(Path(tmp) / "mp")
    for mode, label in (("fail", "exit 2"), ("exit1", "exit 1, which is how the REAL probe reports "
                                                    "every error")):
        reply = run_with(install, threaded_structure(), probe_mode=mode)
        check(f"probe fails with {label}: no score, and the reason and stderr are given",
              reply.get("ran") is False and "clashscore" not in reply and reply.get("stderr"),
              str(reply.get("why", ""))[:70])
    reply = run_with(install, threaded_structure(), probe_mode="exit1_after_output")
    check("probe prints a complete answer and STILL exits 1: refused (1 is its error code), not trusted",
          reply.get("ran") is False and "clashscore" not in reply, str(reply.get("why", ""))[:70])
    reply = run_with(install, threaded_structure(), reduce_mode="exit2")
    check("reduce exits 2 with a structure on stdout: refused",
          reply.get("ran") is False and "clashscore" not in reply, str(reply.get("why", ""))[:70])
    reply = run_with(install, threaded_structure(), reduce_mode="abandoned")
    check("reduce exits 1 (it abandoned optimising a clique but wrote a valid structure): accepted",
          reply.get("ran") is True and reply.get("bad_overlaps") == 3, str(reply.get("why", "")))
    reply = run_with(install, threaded_structure(), probe_mode="atomfail")
    check("probe fails only on the atom-count run: still no score",
          reply.get("ran") is False and "clashscore" not in reply)
    reply = run_with(install, threaded_structure(), atoms="0")
    check("probe selecting no atoms: no score", reply.get("ran") is False and "clashscore" not in reply)
    reply = run_with(install, backbone_of(["LEU"] * 30), probe_text="", atoms="400")
    check("probe printing no contacts at all for hundreds of atoms is a failure, not a clean structure",
          reply.get("ran") is False and "clashscore" not in reply, str(reply.get("why", ""))[:60])
    reply = run_with(install, threaded_structure(), reduce_mode="empty")
    check("reduce prints nothing: no score", reply.get("ran") is False and "clashscore" not in reply)
    for label, text in (("mmCIF", "data_1abc\nloop_\n_atom_site.group_PDB\nATOM 1 N\n"),
                        ("mmCIF with indented headers", "  data_1abc\n  loop_\n  _atom_site.group_PDB\n")):
        reply = run_with(install, text)
        check(f"{label} is refused by name rather than scored", reply.get("ran") is False
              and "mmCIF" in reply.get("why", "") and "clashscore" not in reply)
    check("a file with no atoms is refused",
          run_with(install, "REMARK nothing\nEND\n").get("ran") is False)
    reply = run_with(install, atom(1, "O", "HOH", 1, element="O", kind="HETATM") + "END\n")
    check("water alone, or ligands alone, scores nothing and says why",
          reply.get("ran") is False and "clashscore" not in reply and "ATOM" in reply.get("why", ""))
    reply = run_with(install, atom(1, "O", "HOH", 1, element="O", kind="ATOM") + "END\n")
    check("ATOM records that are all water have no atoms to score",
          reply.get("ran") is False and "clashscore" not in reply and "no atoms" in reply.get("why", ""),
          str(reply.get("why", ""))[:60])
    for bad in (b"ATOM", None, 12):
        reply = run_with(install, bad)
        check(f"{type(bad).__name__} instead of text is refused, not raised",
              reply.get("ran") is False and "clashscore" not in reply)

section("`has_ever_run_here` and provenance")
with tempfile.TemporaryDirectory() as tmp:
    tested = make_install(Path(tmp) / "a", record={"smoke": {"passed": True}})
    untested = make_install(Path(tmp) / "b", record={"smoke": {"passed": False}})
    no_record = make_install(Path(tmp) / "c")

    def probe_row_for(path):
        with mock.patch.dict(os.environ, {stereo.MOLPROBITY_DIR_ENV: str(path)}):
            return stereo.backends()[0]
    check("a tested install: available and has run", probe_row_for(tested)["available"]
          and probe_row_for(tested)["has_ever_run_here"] is True)
    check("a failed smoke test does not count", probe_row_for(untested)["has_ever_run_here"] is False)
    check("binaries with no record do not count", probe_row_for(no_record)["has_ever_run_here"] is False)

    on_path = Path(tmp) / "d"
    make_install(on_path)
    (on_path / "probe_output.txt").write_text(ROWS)
    with mock.patch.dict(os.environ, {"PATH": f"{on_path / 'bin'}:{os.environ['PATH']}"}):
        os.environ.pop(stereo.MOLPROBITY_DIR_ENV, None)
        with mock.patch.object(stereo, "molprobity_dir", return_value=Path(tmp) / "nowhere"):
            on_path_row = stereo.backends()[0]
            on_path_reply = stereo.clashscore(threaded_structure())
    check("tools found on PATH work but have not been shown to, and the reply says so",
          on_path_row["available"] and on_path_row["has_ever_run_here"] is False
          and "warning_tools" in on_path_reply and on_path_reply["tools"]["from"] == "PATH")

    # reduce from PATH, probe from the tested install: the combination nobody measured
    mixed_install = make_install(Path(tmp) / "e", probe=True, reduce=False,
                                 record={"smoke": {"passed": True}})
    (mixed_install / "probe_output.txt").write_text(ROWS)
    with mock.patch.dict(os.environ, {"PATH": f"{on_path / 'bin'}:{os.environ['PATH']}"}):
        os.environ.pop(stereo.MOLPROBITY_DIR_ENV, None)
        with mock.patch.object(stereo, "molprobity_dir", return_value=mixed_install):
            mixed_row = stereo.backends()[0]
            mixed_reply = stereo.clashscore(threaded_structure())
    check("reduce from PATH with probe from the install is `mixed`, not run here, and warned",
          mixed_row["has_ever_run_here"] is False and mixed_reply.get("tools", {}).get("from") == "mixed"
          and "warning_tools" in mixed_reply, str(mixed_reply.get("tools")))

section("setup refuses what it cannot vouch for, and says why when a step fails")


class Done:
    def __init__(self, out="", err="", code=0):
        self.stdout, self.stderr, self.returncode = out, err, code


with tempfile.TemporaryDirectory() as tmp:
    with mock.patch.object(stereo.shutil, "which", return_value=None):
        try:
            stereo._build(Path(tmp) / "p", lambda line: None)
            said = ""
        except RuntimeError as error:
            said = str(error)
    check("no cmake, git or compiler: it says which and how to get them",
          "cmake" in said and "git" in said and "brew install cmake" in said, said[:80])

    def moved_tag(command, **kw):
        if command[:2] == ["git", "-C"]:
            return Done("0" * 40 + "\n")                                   # not the pinned commit
        if "clone" in command:
            Path(command[-1]).mkdir(parents=True, exist_ok=True)
        return Done()
    with mock.patch.object(stereo.shutil, "which", return_value="/usr/bin/true"), \
            mock.patch.object(stereo.subprocess, "run", side_effect=moved_tag):
        try:
            stereo._build(Path(tmp) / "p", lambda line: None)
            said = ""
        except RuntimeError as error:
            said = str(error)
    check("a checkout that is not the pinned commit is refused before anything is built",
          "not the" in said and stereo.REDUCE_SOURCE[2] in said, said[:100])

    def failing_clone(command, **kw):
        return Done("", "fatal: unable to access 'https://github.com/': Could not resolve host", 128)
    with mock.patch.object(stereo.shutil, "which", return_value="/usr/bin/true"), \
            mock.patch.object(stereo.subprocess, "run", side_effect=failing_clone):
        try:
            stereo._build(Path(tmp) / "p", lambda line: None)
            said = ""
        except RuntimeError as error:
            said = str(error)
    check("a failed clone shows git's own words, not just an exit status",
          "Could not resolve host" in said and "128" in said, said[:110])

    a_file = Path(tmp) / "afile"
    a_file.write_text("")
    ran = []
    with mock.patch.object(stereo.shutil, "which", return_value="/usr/bin/true"), \
            mock.patch.object(stereo.subprocess, "run", side_effect=lambda *a, **k: ran.append(a) or Done()):
        try:
            stereo._build(a_file / "sub", lambda line: None)
            said = ""
        except RuntimeError as error:
            said = str(error)
    check("a prefix that cannot be written is refused before a single clone or compile",
          "cannot write" in said and not ran, said[:80])

# ---------------------------------------------------------------------- the real pair
section("real reduce and probe against wwPDB" if RUN else "real reduce and probe (skipped; --run)")
if RUN:
    ready, why = stereo.probe_ready()
    check("reduce and probe are installed", ready, why[:80])
    if ready:
        exe, _ = stereo._find("probe")
        bad_flag = subprocess.run([exe, "-U", "-Quiet", "-BOGUSFLAG", "all", str(FIXTURES / "1ubq.pdb")],
                                  capture_output=True, text=True)
        check("the premise of PROBE_OK: the real probe exits 1 on an unknown flag, and 0 on success",
              bad_flag.returncode == 1 and subprocess.run(
                  [exe, "-Quiet", "-DUMPATOMINFO", "all", str(FIXTURES / "1ubq.pdb")],
                  capture_output=True, text=True).returncode == 0, f"exit {bad_flag.returncode}")
        scores = {}
        for entry, published in WWPDB.items():
            text = (FIXTURES / f"{entry.lower()}.pdb").read_text()
            got = stereo.clashscore(text)
            scores[entry] = got
            check(f"{entry}: ran", got.get("ran") is True, str(got.get("why", ""))[:60])
            if got.get("ran"):
                gap = abs(got["clashscore"] - published) / published * 100
                check(f"{entry}: within 1% of wwPDB's {published}", gap <= 1.0,
                      f"ours {got['clashscore']}, {gap:.1f}% off")
        if scores["5PTI"].get("ran"):
            check("5PTI is read as a neutron entry (its score is only right with nuclear distances)",
              "nuclear" in scores["5PTI"])
        cll = (FIXTURES / "1cll.pdb").read_text()
        without_ions = "".join(l for l in cll.splitlines(True) if not (l.startswith("HETATM") and l[17:20].strip() == "CA"))
        with_ions = scores["1CLL"]
        no_ions = stereo.clashscore(without_ions)
        check("1CLL's four calcium ions are atoms that are counted: removing them removes four",
              with_ions.get("ran") and no_ions.get("ran") and with_ions["atoms"] - no_ions["atoms"] == 4,
              f"{with_ions.get('atoms')} vs {no_ions.get('atoms')}")

        # A control that can fail: break a structure on purpose and the score must move.
        ubq = (FIXTURES / "1ubq.pdb").read_text()

        def shifted(text, low, high, dx, dy):
            out = []
            for line in text.splitlines():
                if line.startswith(("ATOM", "HETATM")) and low <= int(line[22:26]) <= high:
                    line = (line[:30] + f"{float(line[30:38]) + dx:8.3f}"
                            f"{float(line[38:46]) + dy:8.3f}" + line[46:])
                out.append(line)
            return "\n".join(out) + "\n"
        native = scores["1UBQ"]["clashscore"] if scores["1UBQ"].get("ran") else None
        damaged = stereo.clashscore(shifted(ubq, 20, 30, 1.0, 0.7))
        check("a block of ubiquitin pushed ~1.2 A into its neighbours scores at least 3x worse",
              native is not None and damaged.get("ran") and damaged["clashscore"] >= 3 * native
              and damaged["clashscore"] >= native + 20,
              f"native {native}, damaged {damaged.get('clashscore')}")
        no_water = "\n".join(l for l in ubq.splitlines() if l[17:20] != "HOH") + "\n"
        dry = stereo.clashscore(no_water)
        check("the same structure with its waters stripped scores lower: waters are clash partners",
              dry.get("ran") and dry["clashscore"] < native, f"{dry.get('clashscore')} vs {native}")

print(f"\n{passed} passed, {failed} failed" + ("" if RUN else "  (add --run for the real pair)"))
sys.exit(1 if failed else 0)
