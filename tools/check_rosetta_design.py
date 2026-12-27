"""Checks for Rosetta FastDesign: what it designs, what it holds, and what it refuses.

    python3 tools/check_rosetta_design.py          the refusals, the plan and the estimate
    python3 tools/check_rosetta_design.py --run    and a REAL FastDesign on 1UBQ, on the CPU

Without --run nothing imports PyRosetta: `landscape.pyrosetta_ready` is patched both ways,
so the absent path is checked on a machine that has the library and the time rule is checked
on one that does not. Everything about which residues are designed, repacked and held is
decided before PyRosetta is asked for, and that is the part these checks cover.

With --run a real design runs on deposited ubiquitin (tools/fixtures/rcsb/1ubq.pdb, the file
RCSB serves, waters and all) and the claims are checked against it: it runs on the CPU, the
estimate is within 2x of the wall time, the held residues did not change, the designed ones
did, the score went down, and the reply is JSON. Then the fixed-residue logic is BROKEN on
purpose and the same check is confirmed to fail -- a test that cannot fail is not evidence.

--run needs an interpreter with PyRosetta in it, which is not this repository's own (nothing
in proteinCAD depends on it). `docs/rosetta-fastdesign.md` says where the one on this machine
is and how it was installed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import rosetta_design as design                       # noqa: E402

passed = failed = 0
RUN = "--run" in sys.argv
UBQ = ROOT / "tools" / "fixtures" / "rcsb" / "1ubq.pdb"               # RCSB's own bytes
DRY = ROOT / "tools" / "fixtures" / "1ubq.pdb"                        # the same, no waters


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


def raises(call, *args, **kwargs) -> str:
    """The sentence a DesignError carried, or "" if it did not raise one."""
    try:
        call(*args, **kwargs)
    except design.DesignError as error:
        return str(error)
    except Exception as error:                        # anything else is a failure, not a refusal
        return f"!! {type(error).__name__}: {error}"
    return ""


ABSENT = (False, design.NOT_INSTALLED)
PRESENT = (True, "")


def pretend(answer):
    """PyRosetta is / is not installed, whatever this machine actually has."""
    return mock.patch.object(design, "pyrosetta_ready", lambda *a, **k: answer)


# ------------------------------------------------------------------ not installed
section("When PyRosetta is not installed")
with pretend(ABSENT):
    ok, why = design.ready()
    check("ready() says no", ok is False)
    check("and names the one command that installs it", "setup-rosetta" in why, why[:70])
    check("and says the licence is non-commercial",
          "non-commercial" in why and "pyrosetta.org" in why)
    check("and promises nothing in its place",
          "Nothing is substituted" in why and "no sequence is returned" in why)
    message = raises(design.fastdesign, UBQ.read_text(), designable=["A:45"])
    check("fastdesign refuses by name rather than returning an empty design",
          "setup-rosetta" in message, message[:70])
    check("the refusal is the same words `ready` gave", message == why)

# ---------------------------------------------------------------- reading positions
section("Residue positions, in the file's own numbering")
check("`A:45`", design.parse_positions("A:45") == [("A", 45, "")])
check("`A45`", design.parse_positions("A45") == [("A", 45, "")])
check("`45` with a default chain", design.parse_positions("45", "B") == [("B", 45, "")])
check("a bare integer", design.parse_positions(45, "A") == [("A", 45, "")])
check("`A:52A` keeps the insertion code", design.parse_positions("A:52A") == [("A", 52, "A")])
check("`A:10-12` is a range", design.parse_positions("A:10-12")
      == [("A", 10, ""), ("A", 11, ""), ("A", 12, "")])
check("a list of mixed forms", design.parse_positions(["A:1", "A2", ("B", 3)])
      == [("A", 1, ""), ("A", 2, ""), ("B", 3, "")])
check("duplicates collapse", design.parse_positions(["A:1", "A:1"]) == [("A", 1, "")])
check("`A:*` is a chain, carried as a sentinel for the caller to expand",
      design.parse_positions("A:*") == [("A", None, "*")])
check("None is no positions", design.parse_positions(None) == [])
check("nonsense is refused, with the forms that work",
      "A:45" in raises(design.parse_positions, "the loop"))
check("a backwards range is refused", "backwards" in raises(design.parse_positions, "A:20-10"))
check("a range with an insertion code is refused",
      "insertion code" in raises(design.parse_positions, "A:10A-12"))
check("a range longer than a chain is refused",
      "longer than any chain" in raises(design.parse_positions, "A:1-9000"))
check("Rosetta's pose numbering is explicitly not what these are",
      "pose numbering is not accepted" in raises(design.parse_positions, "@"))

# -------------------------------------------------------------------- reading a PDB
section("Reading the structure (no PyRosetta)")
rows = design.residues_in(UBQ.read_text())
polymer = [r for r in rows if not r["hetero"]]
waters = [r for r in rows if r["name"] == "HOH"]
check("1UBQ reads as 76 polymer residues", len(polymer) == 76, len(polymer))
check("and 58 waters, which are HETATM", len(waters) == 58 and all(r["hetero"] for r in waters),
      len(waters))
check("602 heavy atoms, the number docs/relax.md measured", sum(r["heavy"] for r in polymer) == 602,
      sum(r["heavy"] for r in polymer))
check("the fixture without waters has none", not [r for r in design.residues_in(DRY.read_text())
                                                 if r["name"] == "HOH"])
check("a file of waters alone has nothing to design",
      "nothing to design" in raises(design.plan, "\n".join(
          line for line in UBQ.read_text().splitlines() if line.startswith("HETATM")),
          designable=["A:1"]))

# ------------------------------------------------------------------------- the plan
section("Who is designed, who is repacked, who is held")
found = design.plan(UBQ.read_text(), designable=["A:11", "A:12"], fixed=["A:1-10"], cycles=1)
check("the designable set is what was asked for", found["designable"] == ["A:11", "A:12"])
check("the held set is what was asked for", found["fixed_count"] == 10)
check("everything unnamed is repacked, not designed",
      found["repack_count"] == 76 - 12, found["repack_count"])
check("the three sets are disjoint and cover the polymer",
      found["designable_count"] + found["repack_count"] + found["fixed_count"] == 76)
check("the waters are counted and reported, not ignored", found["waters"] == 58)
overlap = design.plan(UBQ.read_text(), designable=["A:11"], repack_only=["A:11"],
                      fixed=["A:11"], cycles=1)
check("a position named twice is designed, the stronger of the two",
      overlap["designable"] == ["A:11"] and overlap["fixed_count"] == 0)
check("a position that is not in the structure is refused, with the chains that are",
      "not in the structure" in raises(design.plan, UBQ.read_text(), designable=["A:999"]))
check("and the refusal names the chain letters", "'A'" in raises(
    design.plan, UBQ.read_text(), designable=["Z:1"]))
check("designing nothing is refused rather than quietly relaxing",
      "will not run one and call it a design" in raises(design.plan, UBQ.read_text()))
check("0 cycles is refused", "cycles is 0" in raises(
    design.plan, UBQ.read_text(), designable=["A:11"], cycles=0))
check("11 cycles is refused", "cycles is 11" in raises(
    design.plan, UBQ.read_text(), designable=["A:11"], cycles=11))
check("`A:*` expands to the whole chain",
      design.plan(UBQ.read_text(), designable=["A:*"])["designable_count"] == 76)

# --------------------------------------------------------------------- the estimate
section("The estimate, and the fifteen-minute rule")
# FIFTEEN, not the ten of docs/relax.md and assay_bridge.py: the owner chose that
# number for FastDesign on 26 December 2026. The estimate sits 1.00x to 3.9x above
# every run it was fitted to, so ten was stopping runs that take three minutes.
check("the line before asking is fifteen minutes, the owner's number for this tool",
      design.REQUEST_OVER_SECONDS == 900, f"{design.REQUEST_OVER_SECONDS} s")
check("and an isolated run's own default limit is the same fifteen",
      design.DEFAULT_LIMIT_MINUTES == 15, design.DEFAULT_LIMIT_MINUTES)
check("an accept_long run may still take the hour, which did not change",
      design.CEILING_MINUTES == 60)
small = design.estimate(UBQ.read_text(), designable=["A:11", "A:12"], cycles=1)
check("the estimate is seconds and minutes, from the residue counts",
      small["seconds"] > 0 and small["minutes"] == round(small["seconds"] / 60, 1))
check("it says what it is based on and that it is a guess",
      "not a promise" in small["basis"] and "18 measured" in small["basis"])
check("it says how far above the measured times it sits, in both directions",
      "1.00x" in small["basis"] and "3.9x" in small["basis"])
check("and that the same run twice was not the same wall time",
      "1.23x" in small["basis"])
check("it says what was measured and extrapolates past that",
      small["measured"] is True and str(design.MEASURED_UP_TO_RESIDUES) in small["basis"]
      and str(design.MEASURED_UP_TO_DESIGNABLE) in small["basis"])
check("the estimate is JSON, with no private keys in it",
      json.loads(json.dumps(small)) == small and "_positions" not in small)
section("Burial: where the positions are, not how many")
# Rosetta's own neighbour count, off the coordinates, with no PyRosetta involved.
core = design.buried_positions(UBQ.read_text(),
                               [("A", n, "") for n in (23, 26, 30, 56, 11, 12, 72, 73)])
check("ubiquitin's core residues 23, 26, 30 and 56 read as buried",
      {p[1] for p in core} == {23, 26, 30, 56}, sorted(p[1] for p in core))
check("and surface and tail positions do not",
      not [p for p in core if p[1] in (11, 12, 72, 73)])
check("the cutoff is Rosetta's own extrachi_cutoff of 18 neighbours",
      design.EXTRA_CHI_CUTOFF == 18 and design.NEIGHBOUR_CUTOFF == 10.0)
check("a glycine with no C-beta is still placed, by its C-alpha",
      ("A", 10, "") in design.centres(UBQ.read_text()))
check("the plan counts the buried ones and names them",
      design.plan(UBQ.read_text(), designable=["A:11", "A:26"])["buried_designable"]
      == ["A:26"])
check("four buried positions are estimated to cost more than four surface ones",
      design.estimate(UBQ.read_text(), designable=["A:23", "A:26", "A:30", "A:56"])["seconds"]
      > 4 * design.estimate(UBQ.read_text(),
                            designable=["A:11", "A:12", "A:13", "A:14"])["seconds"],
      "measured 190 s against 12 s")
check("more designable positions cost more",
      design.estimate(UBQ.read_text(), designable=["A:*"])["seconds"] > small["seconds"])
check("more cycles cost more",
      design.estimate(UBQ.read_text(), designable=["A:11"], cycles=3)["seconds"]
      > design.estimate(UBQ.read_text(), designable=["A:11"], cycles=1)["seconds"])
check("holding the backbone still costs less than minimising it",
      design.estimate(UBQ.read_text(), designable=["A:11"], minimize_backbone=False)["seconds"]
      < design.estimate(UBQ.read_text(), designable=["A:11"])["seconds"])
check("cycles are weighted the way they were measured to cost, 2n-1",
      [design.cycle_units(n) for n in (1, 2, 3, 5)] == [1, 3, 5, 9])
check("a sixteen-position design on ubiquitin is under the fifteen-minute line",
      not design.needs_request(design.estimate(UBQ.read_text(),
                                               designable=[f"A:{i}" for i in range(11, 27)])))
# The run the owner's new number was chosen around: 32 surface positions estimated at
# 5.2 minutes and measured at 2.5, which at a ten-minute line sat close enough that a
# few more lid positions crossed it.
check("and so is a 32-position one, which is what moving the line to fifteen bought",
      not design.needs_request(design.estimate(UBQ.read_text(),
                                               designable=[f"A:{i}" for i in range(11, 43)])),
      f"{design.estimate(UBQ.read_text(), designable=[f'A:{i}' for i in range(11, 43)])['minutes']:g}"
      " min estimated, 147 s measured")
# Measured: designing all 76 at once took 479 s, and the estimate calls it 747. So it
# is refused, and that over-refusal is the safe direction and is recorded as such.
check("designing all 76 positions at once is over it, and so has to be accepted",
      design.needs_request(design.estimate(UBQ.read_text(), designable=["A:*"], cycles=1)),
      f"{design.estimate(UBQ.read_text(), designable=['A:*'])['minutes']:g} min estimated, "
      "479 s measured")

# A structure big enough to cross the line, built rather than downloaded: ubiquitin's
# own residues renumbered into ten copies, so the atom records are real ones.
def repeated(times: int) -> str:
    lines = []
    for copy in range(times):
        for line in UBQ.read_text().splitlines():
            if line.startswith("ATOM  "):
                number = int(line[22:26]) + copy * 100
                lines.append(line[:22] + f"{number:4d}" + line[26:])
    return "\n".join(lines) + "\nEND\n"


big = repeated(10)
over = design.estimate(big, designable=["A:*"], cycles=3)
check("760 residues, all designable, 3 cycles is over the line",
      design.needs_request(over), f"{over['minutes']:g} min")
check("and is flagged as an extrapolation past what was measured", over["measured"] is False)
with pretend(PRESENT):
    message = raises(design.fastdesign, big, designable=["A:*"], cycles=3)
    check("fastdesign stops before it starts and says how long it would take",
          "estimated at" in message and "Nothing was run" in message, message[:80])
    check("the refusal says it is this computer and not AWS",
          "not\non AWS" in message or "not on AWS" in message.replace("\n", " "))
    check("and that a GPU budget is not an acceptance of it",
          "protected is the laptop" in message)
    check("`accept_long` is what gets past it, and nothing else",
          "accept_long" in message)
    check("and it names the owner's fifteen-minute line, not the ten of docs/relax.md",
          "asking is 15 minutes" in message, message[message.find("limit before"):][:40])
    check("the refusal is `over_the_line`'s words, the one copy the agent tool raises too",
          message == design.over_the_line(
              design.estimate(big, designable=["A:*"], cycles=3), 3))
    check("a one-letter `allowed_aas` is a mutation and is refused",
          "point-mutation tool" in raises(design.fastdesign, UBQ.read_text(),
                                          designable=["A:11"], allowed_aas="A"))
    check("`allowed_aas` with a letter that is not an amino acid is refused",
          "not canonical amino acids" in raises(design.fastdesign, UBQ.read_text(),
                                                designable=["A:11"], allowed_aas="AXZ"))
    check("a constrained position that is not in the structure is refused",
          "not in the structure" in raises(
              design.fastdesign, UBQ.read_text(), designable=["A:11"],
              coordinate_constrain=["A:999"]))
    check("a coordinate constraint with no weight is refused, not reported as a hold",
          "a constraint that does nothing" in raises(
              design.fastdesign, UBQ.read_text(), designable=["A:11"],
              coordinate_constrain=["A:1-10"], constraint_weight=0))
    check("and so is one with no width",
          "a constraint that does nothing" in raises(
              design.fastdesign, UBQ.read_text(), designable=["A:11"],
              coordinate_constrain=["A:1-10"], constraint_sd=0))
    check("a run whose estimate outlives its own limit is refused before anybody waits",
          "refused before anybody is asked to wait" in raises(
              design.fastdesign_isolated, big, designable=["A:*"], cycles=3,
              accept_long=True, max_minutes=1))

# ---------------------------------------------------------------------- the findings
section("Findings: what was dropped, said out loud")
watered = design.plan(UBQ.read_text(), designable=["A:11"], fixed=["A:1-10"])
notes = design._findings(watered, UBQ.read_text(), 76, constrained=0, allowed_aas="", cycles=1)
check("the 58 waters are named as dropped", any("58 water" in n for n in notes))
check("the held residues are explained as identity and torsions, not coordinates",
      any("not the same as staying at the same coordinates" in n for n in notes))
check("ref2015 is said not to be a free energy",
      any("not a free energy" in n for n in notes))
check("and that nothing was checked against a prediction or a measurement",
      any("not checked" in n or "Nothing here was checked" in n for n in notes))
dry_notes = design._findings(design.plan(DRY.read_text(), designable=["A:11"]), DRY.read_text(),
                            76, constrained=0, allowed_aas="", cycles=1)
check("a file with no waters gets no water note", not any("water" in n for n in dry_notes))
check("every finding is a sentence and none is a bare number",
      all(isinstance(n, str) and len(n.split()) > 4 for n in notes))
constrained = design._findings(watered, UBQ.read_text(), 76, constrained=60, allowed_aas="",
                               cycles=1)
check("coordinate constraints are called springs, not walls",
      any("a spring, not a wall" in n for n in constrained))
check("and the reported score is said to exclude the constraint term",
      any("weight at zero" in n for n in constrained))
check("a constrained run says it did NOT use Rosetta's ramping relax script",
      any("did NOT use that script" in n for n in constrained))
ramped = design._findings(watered, UBQ.read_text(), 76, constrained=60, allowed_aas="",
                          cycles=1, ramped=True)
check("and one that did says the final minimisation had no constraints at all",
      any("ran with the constraints switched off" in n for n in ramped))

section("The relax script that keeps the constraints on")
script = design.CONSTANT_CONSTRAINT_SCRIPT
check("every coord_cst_weight line in it is 1.0, where Rosetta's ramps to 0",
      [line for line in script if line.startswith("coord_cst_weight")]
      == ["coord_cst_weight 1.0"] * 4)
check("it keeps Rosetta's own four fa_rep stages",
      [line for line in script if line.startswith("scale:fa_rep")]
      == ["scale:fa_rep 0.059", "scale:fa_rep 0.092", "scale:fa_rep 0.280",
          "scale:fa_rep 0.323", "scale:fa_rep 0.568", "scale:fa_rep 0.633",
          "scale:fa_rep 1"])
check("and ends by taking the best structure, like the script it was copied from",
      script[-1] == "accept_to_best")
check("the cycle count is written in, not left for Rosetta to substitute",
      "%%nrepeats%%" not in "".join(script))
hetero = design._findings({**watered, "hetero_residues": 1}, UBQ.read_text(), 76,
                          constrained=0, allowed_aas="", cycles=1)
check("a dropped ligand is spelled out as a design made without it",
      any("without its ligand" in n for n in hetero))

# ----------------------------------------------------------------------- arithmetic
section("The small arithmetic")
check("identity of a sequence with itself is 100", design._identity("ACDE", "ACDE") == 100.0)
check("one change in four is 75", design._identity("ACDE", "ACDQ") == 75.0)
check("chi change wraps around 360", design._chi_change({1: [359.0]}, {1: [1.0]}) == 2.0)
check("no change is 0", design._chi_change({1: [12.0, 30.0]}, {1: [12.0, 30.0]}) == 0.0)
check("the worst of several is the answer",
      design._chi_change({1: [0.0], 2: [0.0]}, {1: [5.0], 2: [40.0]}) == 40.0)
check("a residue whose identity changed is not comparable, and says so",
      design._chi_change({1: [0.0, 0.0]}, {1: [0.0]}) is None)
check("no shared residue is None", design._chi_change({1: [0.0]}, {2: [0.0]}) is None)
check("CA rmsd of a point with itself is 0",
      design._ca_rmsd({1: (1.0, 2.0, 3.0)}, {1: (1.0, 2.0, 3.0)}) == 0.0)
check("and of a 3-4-0 displacement is 5",
      design._ca_rmsd({1: (0.0, 0.0, 0.0)}, {1: (3.0, 4.0, 0.0)}) == 5.0)

# -------------------------------------------------------------- which Python runs it
#
# This repository's own interpreter is 3.14 and there is no PyRosetta wheel for it, so
# the design may be sent to another one. These checks never import PyRosetta: the two
# stand-in "interpreters" are shell scripts that exit the way the probe reads, which is
# the only part of another interpreter this module looks at.
section("The interpreter the design is sent to")
import os                                                            # noqa: E402
import stat                                                          # noqa: E402
import tempfile                                                      # noqa: E402

check("with nothing named, the child is this interpreter",
      design.interpreter() == sys.executable)
scratch = Path(tempfile.mkdtemp(prefix="rosetta-interpreter-"))


def fake(name: str, code: int) -> str:
    path = scratch / name
    path.write_text(f"#!/bin/sh\nexit {code}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


saved = os.environ.get(design.ROSETTA_PYTHON_ENV)
try:
    os.environ[design.ROSETTA_PYTHON_ENV] = fake("has-it", 0)
    check("the environment names the interpreter, and that is the child",
          design.interpreter() == os.environ[design.ROSETTA_PYTHON_ENV])
    with pretend(ABSENT):
        ok, why = design.available()
        check("an interpreter that has PyRosetta makes a design possible from a process "
              "that could not import it", ok is True and why == "", why[:60])
        check("while `ready` still answers for THIS process, which cannot",
              design.ready()[0] is False)
    os.environ[design.ROSETTA_PYTHON_ENV] = fake("has-not", 3)
    ok, why = design.available()
    check("an interpreter without it is refused by name, with the one install command",
          ok is False and "has no PyRosetta in it" in why and "setup-rosetta" in why,
          why[:80])
    check("and nothing is substituted while it is absent", "Nothing is substituted" in why)
    os.environ[design.ROSETTA_PYTHON_ENV] = str(scratch / "not-here")
    ok, why = design.available()
    check("an interpreter that is not there says so, rather than reading as uninstalled",
          ok is False and "could not be run" in why, why[:80])
    check("and the design refuses with that same sentence rather than starting a child",
          raises(design.fastdesign_isolated, UBQ.read_text(), designable=["A:11"]) == why)
finally:
    if saved is None:
        os.environ.pop(design.ROSETTA_PYTHON_ENV, None)
    else:
        os.environ[design.ROSETTA_PYTHON_ENV] = saved

# ------------------------------------------------------------------------- the CLI
section("The command line")


def cli(*args):
    done = subprocess.run([sys.executable, "-m", "proteincad.rosetta_design", *args],
                          capture_output=True, text=True, cwd=str(ROOT))
    return done.returncode, done.stdout, done.stderr


code, out, err = cli()
check("no arguments prints the usage and exits 2", code == 2 and "usage:" in err)
code, out, err = cli("status")
check("`status` is JSON and says whether it can run", code == 0 and "available" in json.loads(out))
code, out, err = cli("estimate", str(UBQ), "designable=A:11,A:12")
check("`estimate` prints an estimate for a real file",
      code == 0 and json.loads(out)["designable_count"] == 2, err[:80])
code, out, err = cli("estimate", str(UBQ), "nonsense=1")
check("an unknown option is refused", code == 2 and "unknown option" in err)
code, out, err = cli("estimate", str(ROOT / "no-such-file.pdb"), "designable=A:1")
check("a file that is not there is refused", code == 1 and "cannot read" in err)
code, out, err = cli("estimate", str(UBQ))
check("`estimate` with nothing to design refuses like the library does",
      code == 1 and "call it a design" in err)

# --------------------------------------------------------------------- the real run
if not RUN:
    print(f"\n{passed} passed, {failed} failed  (add --run for a real FastDesign; it needs an "
          "interpreter with PyRosetta -- see docs/rosetta-fastdesign.md)")
    sys.exit(1 if failed else 0)

section("A real FastDesign on deposited ubiquitin, on the CPU")
ok, why = design.ready()
if not ok:
    check("PyRosetta is installed in this interpreter", False, why[:120])
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1)

TEXT = UBQ.read_text()
# Six surface positions in the beta-grasp's loops and helix face, and four core
# positions held: 26 and 30 are the buried leucine and isoleucine of ubiquitin's
# hydrophobic core, 23 and 56 pack against them. Holding a pre-organized core while
# a flexible region is designed is the shape docs/rosetta-fastdesign.md is about.
DESIGNABLE = ["A:11", "A:12", "A:13", "A:14", "A:24", "A:25"]
HELD = ["A:23", "A:26", "A:30", "A:56"]

result = design.fastdesign(TEXT, designable=DESIGNABLE, fixed=HELD, cycles=1, seed=7)

check("it ran", result.get("ran") is True)
check("on the CPU", result["machine"]["platform"] == "CPU", result["machine"]["machine"])
check("with ref2015", result["score_function"] == "ref2015")
check("and says which PyRosetta it was", bool(result["pyrosetta_version"]),
      result["pyrosetta_version"])
check("the reply is JSON", json.loads(json.dumps(result))["ran"] is True)
check("the estimate is within 2x of the wall time, either way",
      0.5 <= result["estimate_ratio"] <= 2.0,
      f"estimate {result['estimate_seconds']}s, took {result['wall_seconds']}s, "
      f"ratio {result['estimate_ratio']}")

# --- the held residues
fixed_held = (set(result["fixed"]) == set(result["fixed_unchanged"])
              and not result["fixed_changed"])
check("every held residue kept its identity", fixed_held,
      f"changed: {result['fixed_changed']}")
check("and not one of their side-chain torsions moved",
      result["fixed_max_chi_change"] == 0.0, result["fixed_max_chi_change"])
check("the held residues are the ones that were asked for",
      set(result["fixed"]) == set(HELD))

# --- the designed residues
check("at least one designed position changed amino acid",
      result["designed_changed"] >= 1,
      ", ".join(f"{c['position']} {c['from']}->{c['to']}" for c in result["changes"]))
check("every change is at a position that was designable",
      all(c["was_designable"] for c in result["changes"]))
check("the sequence changed by exactly the changes reported",
      sum(1 for a, b in zip(result["sequence_before"], result["sequence_after"]) if a != b)
      == result["changed_count"])
check("the sequence is 76 long, the length of ubiquitin",
      len(result["sequence_after"]) == 76, len(result["sequence_after"]))

# --- the score
check("the total score went down", result["score_delta"] < 0,
      f"{result['total_score_before']} -> {result['total_score_after']} REU")
check("per-residue energies are there for every designed and held position",
      {row["position"] for row in result["per_residue"]} == set(DESIGNABLE) | set(HELD))
check("each has an energy before and after",
      all(row["energy_before"] is not None and row["energy_after"] is not None
          for row in result["per_residue"]))
check("and named ref2015 terms with it",
      all("fa_rep" in row["terms_after"] and "fa_atr" in row["terms_after"]
          for row in result["per_residue"]))

# --- the structure that came back
pdb = result.get("pdb") or ""
check("a PDB came back", pdb.startswith(("ATOM", "HEADER", "REMARK")) or "ATOM" in pdb[:400])
back = [r for r in design.residues_in(pdb) if not r["hetero"]]
check("it has the same 76 residues", len(back) == 76, len(back))
THREE = {"ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F", "GLY": "G", "HIS": "H",
         "ILE": "I", "LYS": "K", "LEU": "L", "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q",
         "ARG": "R", "SER": "S", "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y"}
check("and its sequence is the one reported",
      "".join(THREE.get(r["name"], "X") for r in back) == result["sequence_after"])
check("the waters did not come back: they were never in the pose",
      not [r for r in design.residues_in(pdb) if r["name"] == "HOH"])
check("the findings name the waters that went",
      any("water" in note for note in result["findings"]))

# --- the control that makes the held-residue check mean something
section("Breaking the held-residue logic on purpose")
real_plan = design.plan


def sabotaged(*args, **kwargs):
    """The held set is still reported, but nothing is told to hold it.

    This is the one line between a design that respects `fixed` and one that does
    not: the positions reach the report and never reach the task factory.
    """
    found = real_plan(*args, **kwargs)
    found["_positions"] = {**found["_positions"], "repack": found["_positions"]["repack"]
                           + found["_positions"]["fixed"], "fixed": []}
    return found


with mock.patch.object(design, "plan", sabotaged):
    broken = design.fastdesign(TEXT, designable=DESIGNABLE, fixed=HELD, cycles=1, seed=7)
still_held = (set(broken["fixed"]) == set(broken["fixed_unchanged"])
              and not broken["fixed_changed"])
check("with the held set dropped, the held-residue check FAILS",
      still_held is False,
      f"reported fixed {broken['fixed']}, unchanged {broken['fixed_unchanged']}")
check("so the check above was testing the holding and not the protein", fixed_held and not still_held)
check("and the sabotaged run is otherwise a real run (it still designed)",
      broken.get("ran") is True and broken["designed_changed"] >= 1)

# --- and the control that shows those positions were free to change
section("Were the held residues ever going to change?")
loose = design.fastdesign(TEXT, designable=DESIGNABLE + HELD, cycles=1, seed=7)
moved = [c["position"] for c in loose["changes"] if c["position"] in set(HELD)]
check("designing the held positions instead changes at least one of them",
      bool(moved), f"changed: {moved or 'none -- the held-residue check proves little here'}")

# --- the same design through a child process that can be stopped at a limit
section("The same design in a child process, which can be killed at its limit")
TAIL = ["A:72", "A:73", "A:74"]
here = design.fastdesign(TEXT, designable=TAIL, cycles=1, seed=7)
there = design.fastdesign_isolated(TEXT, designable=TAIL, cycles=1, seed=7, max_minutes=10)
check("it ran, through JSON, in another process", there.get("ran") is True)
check("and with the same seed it is the same design",
      there["sequence_after"] == here["sequence_after"],
      f"{len(there['changes'])} changes either way")
check("and the same score, to the last decimal this reports",
      there["total_score_after"] == here["total_score_after"],
      f"{there['total_score_after']} REU")
check("a limit the estimate already exceeds is refused before the child starts",
      "refused before anybody is asked to wait" in raises(
          design.fastdesign_isolated, TEXT, designable=["A:*"], cycles=1,
          accept_long=True, max_minutes=1))

# --- the springs that hold a pre-organized region in place
#
# The first version of this check designed three tail residues and confirmed the rest
# of the protein had not moved. It passed, and it proved nothing: with only the tail
# designed the rest does not move anyway (measured: 0.134 A constrained, 0.129 A with
# the constraints ramped away, 0.13 A with no constraints at all). A constraint check
# has to design enough to move the thing before holding it means anything. So: sixteen
# positions spread over the chain, the backbone free, once held and once not.
section("Coordinate constraints: a rigid region held while a mobile one is designed")
SPREAD = [f"A:{i}" for i in (11, 12, 13, 14, 24, 25, 28, 32, 33, 34, 35, 36, 37, 38, 39, 40)]


def ca_rmsd(before_text, after_text, low, high):
    def cas(text):
        return {int(line[22:26]): (float(line[30:38]), float(line[38:46]), float(line[46:54]))
                for line in text.splitlines()
                if line.startswith("ATOM") and line[12:16].strip() == "CA"
                and low <= int(line[22:26]) <= high}
    first, second = cas(before_text), cas(after_text)
    shared = sorted(set(first) & set(second))
    if not shared:
        return None
    total = sum(sum((first[i][k] - second[i][k]) ** 2 for k in range(3)) for i in shared)
    return round((total / len(shared)) ** 0.5, 3)


held_lid = design.fastdesign(TEXT, designable=SPREAD, coordinate_constrain=["A:1-60"],
                             constraint_sd=0.5, cycles=1, seed=7)
free_lid = design.fastdesign(TEXT, designable=SPREAD, cycles=1, seed=7)
check("the constrained residues are counted", held_lid["constrained_count"] == 60,
      held_lid["constrained_count"])
check("and so are the constraints that were actually made, which is the honest number",
      held_lid["constraints_added"] == 60, held_lid["constraints_added"])
check("and the constraint width and weight are reported",
      held_lid["constraint_sd"] == 0.5 and held_lid["constraint_weight"] == 1.0)
check("the relax script was the one that keeps the constraint weight up, not Rosetta's",
      "coord_cst_weight" in held_lid["relax_script"], held_lid["relax_script"])
held_moved = ca_rmsd(TEXT, held_lid["pdb"], 1, 60)
free_moved = ca_rmsd(TEXT, free_lid["pdb"], 1, 60)
check("without constraints that region moves, so there is something to hold",
      free_moved is not None and free_moved > 1.0, f"CA rmsd {free_moved} A")
check("with them it stays within half an angstrom of where it began",
      held_moved is not None and held_moved < 0.5, f"CA rmsd {held_moved} A")
check("so the constraints are doing the holding: at least five times less movement",
      free_moved / held_moved >= 5.0, f"{free_moved} A against {held_moved} A")
check("and the reply's own rmsd agrees with the structure it returned",
      abs(held_lid["rmsd_constrained"] - held_moved) < 0.02,
      f"{held_lid['rmsd_constrained']} vs {held_moved}")
check("the designed positions still changed with the region held",
      held_lid["designed_changed"] >= 1, held_lid["designed_changed"])
check("the findings say the constraint penalty is not inside the reported score",
      any("weight at zero" in note for note in held_lid["findings"]))
check("and that Rosetta's own script would have ramped the constraints away",
      any("did NOT use that script" in note for note in held_lid["findings"]))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
