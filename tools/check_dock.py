"""Checks for docking: the plan, the assembly, the install, and the agents.

    python3 tools/check_dock.py
    python3 tools/check_dock.py --run     and dock for real, where RPXDock is here

Nothing is downloaded and, without --run, nothing is docked: a stand-in program
takes the place of the search and answers the way the real one does.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import agent_tools, api, design, jobs, mock_design      # noqa: E402
from proteincad import colab_worker as cw                                # noqa: E402

passed = failed = 0


def check(label, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
    else:
        failed += 1
        print(f"  FAIL {label}  ({detail})")


def section(title):
    print(f"\n{title}")


def refusal(function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except ValueError as error:
        return str(error)
    return ""


# ------------------------------------------------------------------- parts


def subunit(length=40, name="ALA", offset=(18.0, 0.0, 0.0), seed=0):
    """A helix with real backbone geometry, well away from the axis it goes round."""
    out, serial = [], 0
    atoms = {"N": (1.46, -28, -0.9), "CA": (2.29, 0, 0.0), "C": (1.66, 26, 1.1),
             "O": (2.00, 24, 2.3), "CB": (3.30, -20, -0.5)}
    for i in range(length):
        for atom, (radius, turn, rise) in atoms.items():
            if atom == "CB" and name == "GLY":
                continue
            angle = math.radians(100 * i + turn + seed)
            point = (radius * math.cos(angle) + offset[0], radius * math.sin(angle) + offset[1],
                     1.5 * i + rise + offset[2])
            serial += 1
            out.append(cw.pdb_atom(serial, "ATOM", atom, name, "A", i + 1, point,
                                   element=atom[0]))
    return out


def turned(lines, angle, rise=0.0):
    c, s = math.cos(angle), math.sin(angle)
    return [cw.with_coordinates(l, (x * c - y * s, x * s + y * c, z + rise))
            for l in lines for x, y, z in [cw.coordinates(l)]]


def tilted(lines):
    """Somewhere else entirely, the way a structure on screen usually is."""
    out = []
    for line in lines:
        x, y, z = cw.coordinates(line)
        c, s = math.cos(0.7), math.sin(0.7)
        y, z = y * c - z * s, y * s + z * c
        c, s = math.cos(1.1), math.sin(1.1)
        x, z = x * c + z * s, -x * s + z * c
        out.append(cw.with_coordinates(line, (x + 31, y - 12.5, z + 77)))
    return out


def ring(n, length=40, rise=0.0, place=tilted, letters="ABCDEFGHIJKL", **kw):
    out = []
    for k in range(n):
        part = turned(subunit(length, **kw), 2 * math.pi * k / n, rise * k)
        out += [l[:21] + letters[k] + l[22:] for l in part]
    return "\n".join(place(out) if place else out) + "\nEND\n"


def points(text, chain, atom="CA"):
    return [cw.coordinates(l) for l in cw.atom_lines(text)
            if l[21] == chain and l[12:16].strip() == atom]


C3, C2 = ring(3), ring(2, seed=40)
MONO = "\n".join(subunit(40)) + "\nEND\n"


def spec_for(arch, *bodies, **settings):
    return design.build_dock_spec(arch, [b if isinstance(b, dict) else {"pdb": b, "name": f"p{i}"}
                                         for i, b in enumerate(bodies)], settings)


def plan_for(arch, *bodies, **settings):
    return cw.dock_plan(spec_for(arch, *bodies, **settings))


# ------------------------------------------------------------ architectures

section("architectures")
for name, mode, folds in (
        ("C5", "cyclic", [1]), ("c5", "cyclic", [1]), ("C3STACK", "stack", [1]),
        ("ASYM", "pair", [1, 1]), ("D3_3", "dihedral", [3]), ("D4_2", "dihedral", [2]),
        ("D52", "dihedral", [5, 2]), ("T3", "cage", [3]), ("T32", "cage", [3, 2]),
        ("I53", "cage", [5, 3]), ("O432", "cage", [4, 3, 2]), ("P6_32", "layer", [3, 2]),
        ("P6_632", "layer", [6, 3, 2]), ("AXLE_4", "axle", [4, 4]),
        ("AXLE_1_3_8", "axle", [3, 8]), ("PLUG_C6", "plug", [1, 6]), ("SCORE", "score", [])):
    found = cw.dock_architecture(name)
    check(f"{name} is a {mode} of {folds}", found["mode"] == mode and found["nfold"] == folds,
          str(found))
for bad, why in (("X9", "not an architecture"), ("C1", "C2 to C60"), ("C61", "C2 to C60"),
                 ("D7_7", "one of"), ("D3_4", "one of"), ("T32D", "dihedral component"),
                 ("AXLE_2_3_4", "AXLE_1_m_n"), ("P4M_4", "not an architecture"),
                 ("F_32_4", "not an architecture"), ("", "not an architecture")):
    check(f"{bad or 'nothing'} is refused with a reason", why in refusal(cw.dock_architecture, bad),
          refusal(cw.dock_architecture, bad)[:70])
check("every protocol's own example is one of its own",
      all(cw.dock_architecture(m["example"])["mode"] == m["id"] for m in cw.DOCK_MODES))

# The panel decides how many rows to draw with its own copy of this.
names = ["C2", "C60", "C61", "C1", "C3STACK", "ASYM", "SCORE", "D2_2", "D7_7", "D3_2", "D3_4",
         "D22", "D82", "D92", "T2", "T32", "T33", "O2", "O43", "I2", "I53", "O432", "I532", "T4",
         "P6_32", "P6_632", "P4M_4", "AXLE_3", "AXLE_1_3_8", "AXLE_2_3_4", "AXLE_0", "PLUG_C3",
         "PLUG_C1", "nope", "", "t32", " C 3 "]
try:
    out = subprocess.run(
        ["node", "--input-type=module", "-e",
         f"import {{ dockArchitecture as d }} from '{ROOT.as_uri()}/web/src/design/spec.js';"
         f"console.log(JSON.stringify({json.dumps(names)}.map((n) => d(n))))"],
        capture_output=True, text=True, timeout=60)
    theirs = json.loads(out.stdout)
except (OSError, ValueError) as error:
    theirs = None
    check("node answers about the panel's copy", False, str(error))
if theirs is not None:
    apart = []
    for name, said in zip(names, theirs):
        try:
            here = cw.dock_architecture(name)
            same = said and said["mode"] == here["mode"] and said["id"] == here["id"] and (
                said["nfold"] == here["nfold"] or here["mode"] == "score")
        except ValueError:
            same = said is None
        if not same:
            apart.append(name)
    check("the panel reads every architecture the way the worker does", not apart, str(apart))

check("a range is two numbers, and the first may be negative",
      cw.dock_range("-30-30", "x") == [[-30.0, 30.0]]
      and cw.dock_range("30-60, 40-80", "x") == [[30.0, 60.0], [40.0, 80.0]]
      and cw.dock_range("", "x") == [])
check("a range that is not one says so", "not a range" in refusal(cw.dock_range, "30", "slide")
      and "ends before" in refusal(cw.dock_range, "60-30", "slide"))

# ----------------------------------------------------------------- settings

section("settings")
keys = {option["key"] for option in cw.DOCK_OPTIONS}
check("every default passes its own check",
      not cw.dock_option_problems({o["key"]: o["default"] for o in cw.DOCK_OPTIONS}),
      str(cw.dock_option_problems({o["key"]: o["default"] for o in cw.DOCK_OPTIONS})))
check("a beam past the end is refused", "above" in " ".join(
    cw.dock_option_problems({"beam": 10 ** 9})))
check("a table this build has never heard of is refused", "not one of" in " ".join(
    cw.dock_option_problems({"table": "everything"})))
check("nought is a setting and not the absence of one",
      cw.dock_run({"redundancy": 0})["redundancy"] == 0.0
      and cw.dock_run({"weightContacts": 0})["weightContacts"] == 0.0)
check("what is kept and what is counted are one number",
      cw.dock_run({"keep": 4})["numDesigns"] == 4 and cw.dock_run({"numDesigns": 6})["keep"] == 6
      and cw.dock_run({"keep": 400})["keep"] == cw.DOCK_KEEP_MAX)
check("the server and the agent offer the same settings",
      set(agent_tools.DOCK_SETTINGS.values()) == keys,
      str(set(agent_tools.DOCK_SETTINGS.values()) ^ keys))
props = agent_tools.TOOLS["dock_structures"]["parameters"]["properties"]
check("and every one of them has a parameter",
      set(agent_tools.DOCK_SETTINGS) <= set(props), str(set(agent_tools.DOCK_SETTINGS) - set(props)))
for name, key in agent_tools.DOCK_SETTINGS.items():
    option = next(o for o in cw.DOCK_OPTIONS if o["key"] == key)
    if option.get("choices") and "enum" in props[name]:
        check(f"`{name}` lists the choices the worker takes",
              list(props[name]["enum"]) == list(option["choices"]))
check("the manual names every setting", all(
    f"`{name}`" in (ROOT / "web/rpxdock-guide.md").read_text()
    for name in agent_tools.DOCK_SETTINGS if name not in ("contact_weight", "pair_weight",
                                                          "num_docks", "keep_clashes")))
served = cw.dock_describe_options()
check("the catalogue is plain enough to be JSON", json.loads(json.dumps(served))["model"] == "RPXDock")

# ----------------------------------------------------------- finding a ring

section("finding a ring")
for n in (2, 3, 4, 5, 7):
    text = ring(n)
    plan = plan_for("AXLE_%d" % n, text, text)
    check(f"a C{n} that is tilted and off centre is found",
          not plan["problems"] and plan["bodies"][0]["rmsd"] < 0.01, str(plan["problems"]))
    body = plan["bodies"][0]
    here = [cw.coordinates(l) for l in body["pdb"].splitlines() if l.startswith("ATOM")]
    # What was handed over is one unit; turned about z it must land on the other
    # copies, carried through the same motion.
    other = [cw._apply(body["frame"], p) for p in points(text, "B")]
    ca = [cw.coordinates(l) for l in body["pdb"].splitlines() if l[12:16].strip() == "CA"]
    best = min(max(math.dist(p, q) for p, q in zip(
        [(x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a), z)
         for x, y, z in ca], other)) for a in [2 * math.pi * k / n for k in range(1, n)])
    check("  and its axis is put on z through the origin", best < 0.01, f"{best:.3f} A")
    check("  with its middle at nought", abs(sum(p[2] for p in here) / len(here)) < 0.6)
check("a lock-washer is not a ring", "climb" in " ".join(
    plan_for("AXLE_3", ring(3, rise=6.0), C3)["problems"]))
check("a trimer is not a tetramer", "multiple of 4" in " ".join(
    plan_for("AXLE_4", C3, C3)["problems"]))
check("one chain is not a trimer, and the way out is said",
      "biological assembly" in " ".join(plan_for("T32", MONO, C2)["problems"]))
check("two copies facing the same way are not a dimer", "face the same way" in " ".join(
    plan_for("AXLE_2", "\n".join(subunit(40)) + "\n" + "\n".join(
        l[:21] + "B" + l[22:] for l in subunit(40, offset=(60, 0, 0))) + "\nEND\n", C2)["problems"]))
quad = ring(4)
check("a quarter turn is not a third", "turned 120" in " ".join(
    plan_for("AXLE_3", {"pdb": quad, "name": "q", "chains": "ABC"}, C3)["problems"]))
hetero = "\n".join(list(cw.atom_lines(C3)) + list(cw.atom_lines(
    ring(3, length=52, letters="XYZ", offset=(40, 0, 0))))) + "\nEND\n"
plan = plan_for("AXLE_3", hetero, C3)
check("a ring of heterodimers is three copies of a pair",
      not plan["problems"] and plan["bodies"][0]["unit"] == ["A", "X"], str(plan["problems"]))
check("every problem is said at once", len(plan_for("T32", MONO, MONO, radius="9")["problems"]) >= 1
      and len(plan_for("T32", MONO, MONO)["problems"]) == 2)

section("components")
check("the wrong number of them is counted", "takes 2 components" in " ".join(
    plan_for("T32", C3)["problems"]))
check("a chain that is not there is named", "no protein chain Q" in " ".join(
    plan_for("C3", {"pdb": MONO, "name": "m", "chains": "Q"})["problems"]))
plan = plan_for("T32", {"pdb": C3, "name": "t", "allowed": "B5-8,C30"}, C2)
check("a site named on another copy is the same residues",
      plan["bodies"][0]["allowed"] == [5, 6, 7, 8, 30], str(plan["bodies"][0]["allowed"]))
check("a site that is not there is refused", "no residue A900" in " ".join(
    plan_for("C3", {"pdb": MONO, "name": "m", "allowed": "A900"})["problems"]))
check("and one that cannot be read", "not a residue" in " ".join(
    plan_for("C3", {"pdb": MONO, "name": "m", "allowed": "leucines"})["problems"]))
bare = "\n".join(subunit(40, name="GLY")) + "\nEND\n"
plan = plan_for("C3", bare)
check("a backbone with no sequence is docked as alanine, and it says so",
      not plan["problems"] and plan["bodies"][0]["placeholder"]
      and " ALA " in plan["bodies"][0]["pdb"] and " GLY " not in plan["bodies"][0]["pdb"]
      and "no sequence" in plan["notes"][0])
broken = "\n".join(l for l in subunit(40) if not (l[22:26].strip() == "9" and l[12:16].strip() == "O"))
plan = plan_for("C3", broken + "\nEND\n")
check("a residue with a hole in its backbone is left out and counted",
      len(plan["bodies"][0]["residues"]) == 39 and "missing backbone" in plan["notes"][0])
check("a ring said to be on z that is not is caught", "through itself" in " ".join(
    plan_for("D3_3", {"pdb": "\n".join(subunit(40, offset=(0, 0, 0))) + "\nEND\n", "name": "x",
                      "aligned": True})["problems"]))
check("nothing but left-out residues is refused", "left out" in " ".join(
    plan_for("C3", "\n".join(subunit(40, name="CYS")) + "\nEND\n")["problems"]))
for label, problem in (
        ("trimming a cage", plan_for("T32", C3, C2, maxTrim=10)),
        ("a radius on a ring", plan_for("C3", MONO, radius="10-20")),
        ("a slide on a cage", plan_for("T32", C3, C2, axial="-5-5")),
        ("three radii for two parts", plan_for("T32", C3, C2, radius="1-2,1-2,1-2")),
        ("strands with a helix table", plan_for("C3", MONO, scoreSs="E"))):
    check(f"{label} is refused rather than ignored", bool(problem["problems"]),
          str(problem["problems"])[:80])
plan = plan_for("AXLE_3", C3, C3)
check("an axle is searched from end to end, both ways from the middle",
      plan["bounds"][0][0] == -plan["bounds"][0][1] and plan["bounds"][0][1] > 55,
      str(plan["bounds"]))
check("a search is allowed as many positions as there is memory for",
      plan["limit"] >= 400_000)
check("`auto` is settled by what is being built",
      plan_for("C3", MONO)["run"]["clash"] == "upstream"
      and plan["run"]["clash"] == "lenient"
      and plan_for("C3", MONO, clash="strict")["run"]["clash"] == "strict")

# -------------------------------------------------------------- the assembly

section("the assembly")


def z_turn(angle, dz=0.0):
    c, s = math.cos(angle), math.sin(angle)
    return [[c, -s, 0, 0], [s, c, 0, 0], [0, 0, 1, dz]]


def dock_of(plan, copies, interface, own, touching=None, trim=None):
    return {"score": 50.0, "copies": copies, "own": own, "interface": interface,
            "touching": touching or [list(range(len(c))) for c in copies],
            "trim": trim or [[0, len(b["residues"]) - 1] for b in plan["bodies"]],
            "contacts": 12, "clashes": 0, "closest": 4.0, "rpx": 48.0, "ncontact": 200.0}


plan = plan_for("AXLE_3", C3, ring(3, length=30, seed=20))
thirds = [2 * math.pi * k / 3 for k in range(3)]
flip = [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, 0]]
axle = [cw._compose(z_turn(a), flip) for a in thirds]
rotor = [z_turn(a + 0.4, 5.0) for a in thirds]
dock = dock_of(plan, [axle, rotor], [[3, 4], [7]], [3, 3])
text, info = cw.dock_assemble(plan, dock)
moved = max(math.dist(p, q) for c, k in zip("ABC", "ABC") for p, q in
            zip(points(text, "A"), points(C3, "A")))
check("the axle comes back where it was handed in, even when the search flipped it",
      moved < 0.01, f"{moved:.3f} A")
check("six chains, and which are copies of which",
      info["tied"] == [["A", "B", "C"], ["D", "E", "F"]] and info["whole"]
      and info["subunits"] == 6, str(info["tied"]))
rise = [cw._apply(plan["bodies"][0]["frame"], p) for p in points(text, "D")]
home = [cw._apply(plan["bodies"][1]["frame"], p) for p in points(ring(3, length=30, seed=20), "A")]
check("and the rotor is where the search put it, seen from the axle",
      abs(abs(cw.centroid(rise)[2] - cw.centroid(home)[2]) - 5.0) < 0.01)
marks = {(l[21], int(l[22:26])): float(l[60:66]) for l in cw.atom_lines(text)
         if l[12:16].strip() == "CA"}
check("a residue in the new interface is free and every other is held",
      marks[("A", 4)] == 0.0 and marks[("A", 5)] == 0.0 and marks[("A", 6)] == 1.0
      and marks[("B", 4)] == 0.0 and marks[("D", 8)] == 0.0 and marks[("D", 9)] == 1.0)
plan = plan_for("C3", bare)
text, info = cw.dock_assemble(plan, dock_of(plan, [[z_turn(a) for a in thirds]], [[3]], [1]))
check("with no sequence to keep, nothing is held",
      all(float(l[60:66]) == 0.0 for l in cw.atom_lines(text)))
plan = plan_for("C3", MONO)
text, info = cw.dock_assemble(plan, dock_of(plan, [[z_turn(a) for a in thirds]], [[8]], [1],
                                            trim=[[5, 35]]))
check("trimmed residues are gone from every copy",
      len(points(text, "A")) == 31 and len(points(text, "C")) == 31)
ligand = MONO.replace("END\n", "") + cw.pdb_atom(
    900, "HETATM", "FE", "HEM", "A", 200, (18, 0, 30), element="FE") + "\n" + cw.pdb_atom(
    901, "HETATM", "O", "HOH", "A", 201, (19, 0, 30), element="O") + "\nEND\n"
plan = plan_for("C3", ligand)
text, info = cw.dock_assemble(plan, dock_of(plan, [[z_turn(a) for a in thirds]], [[8]], [1]))
check("a ligand goes round with its protein and water does not",
      text.count("HEM") == 3 and "HOH" not in text)
check("and the search never saw it", "HEM" not in plan["bodies"][0]["pdb"])

plan = plan_for("I53", ring(5), C3)
many = [[z_turn(0.1 * k, 3.0 * k) for k in range(60)] for _ in range(2)]
text, info = cw.dock_assemble(plan, dock_of(plan, many, [[1], [2]], [5, 3], [[0, 7], [0, 9]]))
check("a hundred and twenty chains do not fit, so one unit and what touches it is written",
      not info["whole"] and info["subunits"] == 120 and info["written"] == 10,
      f"{info['written']} of {info['subunits']}")
check("  with no letter used twice", len(set(info["chains"])) == info["written"])
rows = re.findall(r"^REMARK 350   BIOMT1 +(\d+)", text, re.M)
check("  and the rest as BIOMT records, sixty for each component", len(rows) == 120)
applies = re.findall(r"APPLY THE FOLLOWING TO CHAINS: (\S+)", text)
check("  applying to the first copy of each", len(applies) == 2
      and all(info["chains"][c]["copy"] == 1 for c in applies), str(applies))
matrix = [[float(v) for v in re.search(rf"BIOMT{r} +20 +(\S+) +(\S+) +(\S+) +(\S+)", text).groups()]
          for r in (1, 2, 3)]
twentieth = [cw._apply(matrix, p) for p in points(text, applies[0])]
want = [cw._apply(cw._compose(many[0][19], plan["bodies"][0]["frame"]), p)
        for p in points(ring(5), plan["bodies"][0]["unit"][0])]
check("  which put the twentieth where the search did",
      max(math.dist(p, q) for p, q in zip(twentieth, want)) < 0.02)

check("the sentence never says a dock is good", not re.search(
    r"\b(good|success|binds|will assemble|stable)\b",
    cw.dock_reading({"rank": 1, "considered": 9, "score": 80, "next": 79, "interface": 30})))
check("a near tie is called one", "not a clear winner" in cw.dock_reading(
    {"rank": 1, "considered": 9, "score": 80, "next": 79, "interface": 30}))
check("a clash is said", "clashes" in cw.dock_reading(
    {"rank": 1, "considered": 9, "score": 80, "clashes": 4, "interface": 30}))
check("a score that is all contact is said", "nothing to say" in cw.dock_reading(
    {"rank": 1, "considered": 9, "score": 2, "rpx": 0.1, "interface": 30}))

# ------------------------------------------------------------- running it

section("running it")
tree = ast.parse(cw.RPXDOCK_SCRIPT)
check("the script that is sent is Python", bool(tree))
asked = set(re.findall(r'\brun(?:\.get\()?\[?"(\w+)"', cw.RPXDOCK_SCRIPT))
wanted = set(re.findall(r'request\["(\w+)"\]', cw.RPXDOCK_SCRIPT))

FAKE = r'''#!%s
import json, os, sys
if sys.argv[1] == "-c":
    print("noise"); print("RPXDOCK " + json.dumps({"python": "3.12", "numpy": "2"})); sys.exit(0)
request = json.load(open(sys.argv[2]))
open(os.environ["DOCK_SEEN"], "w").write(json.dumps({"request": request,
    "bodies": [open(b["path"]).read() for b in request["bodies"]],
    "env": {k: os.environ.get(k) for k in ("PYTHONPATH", "PYTHONNOUSERSITE", "TMPDIR")}}))
print("STAGE searching, stage 1 of 5: 10 starting positions", flush=True)
how = os.environ.get("DOCK_FAKE", "")
if how == "problem":
    print("PROBLEM nothing survived stage 1 of the search"); sys.exit(3)
if how == "crash":
    print("Traceback"); print("RuntimeError: bad strides, strides not supported"); sys.exit(1)
if how == "killed":
    os.kill(os.getpid(), 9)
turn = lambda k: [[1, 0, 0, 30.0 * k], [0, 1, 0, 0], [0, 0, 1, 0]]
n = len(request["bodies"])
one = lambda s: {"score": s, "copies": [[turn(0), turn(1), turn(2)]] * n, "own": [1] * n,
    "interface": [[2, 3]] * n, "touching": [[0, 1]] * n, "trim": [[0, 39]] * n, "contacts": 9,
    "clashes": 0, "closest": 4.1, "rpx": s - 1, "ncontact": 100.0}
json.dump({"docks": [one(60.0), one(58.0)], "considered": 7, "dropped": 2,
           "scores": [60.0, 58.0, 40.0], "seconds": 1.0, "loadSeconds": 1.0, "grid": {},
           "ss": ["H" * 30 + "L" * 10] * n, "scorable": [30] * n}, open(request["out"], "w"))
''' % sys.executable

with tempfile.TemporaryDirectory() as box:
    box = Path(box)
    fake = box / "python"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    tables = box / "tables"
    for name in ("ilv_h",):
        (tables / name).mkdir(parents=True)
        for part in cw.RPXDOCK_TABLES[name]["files"]:
            (tables / name / (cw.RPXDOCK_TABLES[name]["prefix"] + part)).write_text("x")
    os.environ["DOCK_SEEN"] = str(box / "seen.json")
    engine = cw.RpxDockGenerator(python=str(fake), tables=str(tables))

    def generate(spec, **state):
        job = {"cancel": False, "stage": "", "error": "", "log": "", "progress": 0, "designs": [],
               **state}
        engine.generate(spec, job)
        return job

    spec = design.validate_spec(spec_for("C3", {"pdb": MONO, "name": "m", "allowed": "A3-9"}))
    left = set(Path(tempfile.gettempdir()).glob("proteincad_dock_*"))
    job = generate(spec)
    check("a job comes back as docks", len(job["designs"]) == 2 and not job["error"],
          job["error"])
    seen = json.loads((box / "seen.json").read_text())
    check("the script is given everything it reads from a request",
          wanted <= set(seen["request"]), str(wanted - set(seen["request"])))
    check("and everything it reads from a run",
          asked <= set(seen["request"]["run"]) | {"get"}, str(asked - set(seen["request"]["run"])))
    check("a site is sent as the unit's own numbering",
          seen["request"]["bodies"][0]["allowed"] == list(range(3, 10)))
    check("the clash schedule is sent as numbers",
          seen["request"]["run"]["clashDistances"] == list(cw.DOCK_CLASH["upstream"]))
    check("no limit on lying flat is past one, or rounding makes it a limit",
          seen["request"]["run"]["flatness"] > 1 and seen["request"]["run"]["maxDeltaH"] == 9999)
    check("the interpreter is not handed this one's packages",
          seen["env"]["PYTHONPATH"] is None and seen["env"]["PYTHONNOUSERSITE"] == "1"
          and seen["env"]["TMPDIR"])
    m = job["designs"][0]["metrics"]
    check("the numbers on a dock are the ones the manual explains",
          all(key in m for key in ("score", "rpx", "interface", "clashes", "closest",
                                   "considered", "dropped", "next", "subunits", "written",
                                   "whole", "tied", "helix", "reading", "site_touched")),
          str([k for k in ("next", "helix") if k not in m]))
    check("the runner-up is beside the best and only there",
          m["next"] == 58.0 and "next" not in job["designs"][1]["metrics"])
    check("how much of the site is in the interface is counted",
          m["site_touched"] == ["2 of 7"], str(m["site_touched"]))
    check("a metric is never something JSON cannot hold",
          json.loads(json.dumps(job["designs"][0]["metrics"], allow_nan=False)))
    check("what is left behind is nothing",
          set(Path(tempfile.gettempdir()).glob("proteincad_dock_*")) <= left)
    for how, words in (("problem", "nothing survived"), ("crash", "bad strides"),
                       ("killed", "ran out of memory")):
        os.environ["DOCK_FAKE"] = how
        job = generate(spec)
        check(f"a search that ends with {how} is a sentence", words in job["error"]
              and not job["designs"], job["error"][:80])
    os.environ.pop("DOCK_FAKE")
    check("a cancel is a cancel", generate(spec, cancel=True)["error"] == "cancelled")
    job = generate({**spec, "run": {**spec["run"], "table": "ailv_h"}})
    check("a table that is not here is named with the command that fetches it",
          "--rpxdock-tables ailv_h" in job["error"], job["error"])
    real_memory = cw.dock_memory
    cw.dock_memory = lambda: 1_000_000_000
    check("a machine too small for the table is told before it starts",
          "of memory" in generate(spec)["error"])
    cw.dock_memory = real_memory
    job = generate({**spec, "architecture": "T32"})
    check("a spec that cannot run is refused where it would run",
          "2 components" in job["error"], job["error"])

    # As a runner, through the queue the app uses.
    runner = design.RpxDockRunner(python=str(fake), tables=str(tables))
    check("the runner is offered when its environment is there", not runner.problems())
    check("and not when it is not",
          "setup --only rpxdock" in design.RpxDockRunner(python="/nowhere").problems()[0]
          and "score table" in design.RpxDockRunner(python=str(fake),
                                                    tables="/nowhere").problems()[0])
    queue = jobs.JobQueue({"rpxdock": runner, "mock": design.MockRunner(0)}, box / "jobs")
    done = queue.submit(design.validate_spec(spec_for("C3", MONO, model="rpxdock")))
    import time as _time
    for _ in range(200):
        if done.status in ("done", "failed"):
            break
        _time.sleep(0.05)
    check("a dock goes through the app's own queue", done.status == "done" and done.kind == "dock"
          and done.to_dict()["mode"] == "cyclic", done.error)
    check("and says what it ran", "--architecture C3" in done.command)

    class Stage:
        id, cancelled, designs = 1, False, []
    for kind in ("binder", "fold", "placer", "predict"):
        try:
            runner.run({"kind": kind}, Stage())
            said = ""
        except design.RunnerError as error:
            said = str(error)
        check(f"a {kind} job sent to it is refused by name",
              "docks and nothing else" in said and kind in said, said[:60])
    mocked = queue.submit(design.validate_spec(spec_for("C3", MONO, model="mock", keep=1)))
    for _ in range(200):
        if mocked.status in ("done", "failed"):
            break
        _time.sleep(0.05)
    check("the mock hands the parts back where they were, and says it docked nothing",
          mocked.designs and mocked.designs[0]["metrics"]["placeholder"]
          and "score" not in mocked.designs[0]["metrics"]
          and points(mocked.design_path(0).read_text(), "A") == points(MONO, "A"))

    # ------------------------------------------------- stage two on a dock
    section("a sequence for a dock")
    fold = design.build_fold_spec(done, 0, {"numDesigns": 4})
    check("only the chains with something free are designed",
          fold["complex"]["binderChains"] == ["A", "B", "C"], str(fold["complex"]["binderChains"]))
    check("copies of one protein get one sequence", fold["run"]["tiedGroups"] == [["A", "B", "C"]])
    check("everything outside the interface is held",
          all(len(v) == 38 and 3 not in v and 4 not in v
              for v in fold["run"]["fixedPositions"].values()),
          str({k: len(v) for k, v in fold["run"]["fixedPositions"].items()}))
    check("the job that comes out is one stage two accepts",
          design.validate_spec(json.loads(json.dumps(fold)))["kind"] == "fold")
    check("`hold: none` designs all of it",
          "fixedPositions" not in design.build_fold_spec(done, 0, {"hold": "none"})["run"])
    more = design.build_fold_spec(done, 0, {"hold": "A3"})["run"]["fixedPositions"]
    check("`hold` adds to what is held", 3 in more["A"] and 4 not in more["A"])
    check("where it came from is kept", fold["source"] == {"job": done.id, "design": 0,
                                                          "name": done.designs[0]["name"]})
    check("a placeholder is not taken on", "nothing was docked" in refusal(
        design.build_fold_spec, mocked, 0, {}))
    done.designs[0]["metrics"]["tied"] = []
    check("a dock whose copies were not listed is designed untied rather than wrongly tied",
          "tiedGroups" not in design.build_fold_spec(done, 0, {})["run"])

    # ------------------------------------------------------ building a spec
    section("what a job is built from")
    again = design.build_dock_spec("C2", [{"job": done.id, "design": 1, "chains": "A"}], {},
                                   design=queue.get)
    check("a design can be a component", again["bodies"][0]["name"] == done.designs[1]["name"]
          and again["source"]["job"] == done.id)
    check("one that is not there is named", "has no design 9" in refusal(
        design.build_dock_spec, "C2", [{"job": done.id, "design": 9}], {}, queue.get))
    check("a placeholder is not docked", "placeholder" in refusal(
        design.build_dock_spec, "C2", [{"job": mocked.id, "design": 0}], {}, queue.get))
    check("a component with nothing in it says so", "has no structure" in refusal(
        design.build_dock_spec, "C2", [{"name": "x"}], {}))
    check("and none at all", "must be a list" in refusal(design.build_dock_spec, "C2", [], {}))
    held = "\n".join(l[:60] + "  1.00" + l[66:] for l in subunit(20)) + "\n" + "\n".join(
        l[:21] + "B" + l[22:] for l in subunit(30)) + "\nEND\n"

    class Binder:
        id, spec = 5, {"kind": "binder", "engine": "rfdiffusion"}
        designs = [{"name": "d", "metrics": {}}]

        def design_path(self, index):
            path = box / "binder.pdb"
            path.write_text(held)
            return path
    taken = design.build_dock_spec("C2", [{"job": 5}], {}, design=lambda _: Binder())
    check("an RFdiffusion design is docked without the target it was made against",
          len(points(taken["bodies"][0]["pdb"], "A")) == 0
          and len(points(taken["bodies"][0]["pdb"], "B")) == 30)
    checked = design.validate_spec(spec_for("T32", C3, C2))
    check("the reply says what each component was taken for",
          [(c["fold"], c["unit"]) for c in checked["components_read"]] == [(3, ["A"]), (2, ["A"])])
    check("a spec survives being sent", design.validate_spec(json.loads(json.dumps(checked)))["mode"]
          == "cage")

    # ------------------------------------------------------------- the routes
    section("the local API")

    class Config:
        runner = "mock"

    class Context:
        jobs, config = queue, Config()

    def call(handler, payload):
        request = api.Request(method="POST", path="", params={}, query={}, body=json.dumps(
            payload).encode(), context=Context()) if "body" in api.Request.__dataclass_fields__ \
            else None
        return handler(request)
    try:
        said = call(api.dock_validate, {"architecture": "T32", "bodies": [
            {"pdb": C3, "name": "t"}, {"pdb": C2, "name": "d"}]})
        check("a check answers without queueing", said["ok"] and said["runner"] == "rpxdock"
              and len(said["components"]) == 2)
        said = call(api.dock, {"architecture": "C3", "bodies": [{"pdb": MONO, "name": "m"}]})
        check("a dock is queued on the runner that is here", said["model"] == "rpxdock"
              and said["components"][0]["residues"] == 40)
        try:
            call(api.dock, {"architecture": "T32", "bodies": [{"pdb": MONO, "name": "m"}]})
            said = ""
        except api.ApiError as error:
            said = str(error)
        check("a refusal is a 400 with the reason", "2 components" in said, said)
        catalogue = call(api.dock_option_catalogue, {})
        check("the catalogue says which tables are on this disk",
              catalogue["available"] and catalogue["tables"]["ilv_h"]["here"]
              and not catalogue["tables"]["ailv_h"]["here"])
    except TypeError as error:
        check("the routes can be called", False, str(error))
    without = jobs.JobQueue({"mock": design.MockRunner(0)}, box / "none")
    check("with nothing here that docks, the runner is the mock and the panel is told",
          design.dock_runner(without, Config()) == "mock")

    # ------------------------------------------------------------- the agent
    section("the agent")

    class Campaign:
        state = {"goal": "dock a trimer"}

        def file_path(self, name):
            return box / name

        def read_file(self, name):
            return (box / name).read_text()

    class Tool:
        jobs, config, campaign = queue, Config(), Campaign()
        approved = set()
    (box / "trimer.pdb").write_text(C3)
    (box / "dimer.pdb").write_text(C2)
    goal = agent_tools._goal_of
    agent_tools._goal_of = lambda context: "dock a real trimer"
    two = [{"file": "trimer.pdb", "site": "A5-9"}, {"file": "dimer.pdb"}]

    def ask(**args):
        try:
            return agent_tools.run_tool(Tool(), "dock_structures", args)
        except agent_tools.ToolError as error:
            return str(error)
        except agent_tools.NeedsApproval as error:
            return f"approval: {error.why}"
    before = len(queue.jobs)
    said = ask(architecture="T32", components=two, dry_run=True, num_docks=3)
    check("a dry run says what it would do and does not do it",
          isinstance(said, dict) and said["dry_run"] and said["settings"]["num_docks"] == 3
          and len(queue.jobs) == before, str(said)[:90])
    said = ask(architecture="T32", components=two, num_docks=3)
    check("a dock on this machine stops for nobody",
          isinstance(said, dict) and said["runner"] == "rpxdock" and said["stage"] == "dock",
          str(said)[:90])
    check("the rule for reading a score comes back with it", "not an energy" in said["how_to_read"])
    check("what was found in each component comes back too",
          said["components"][0]["fold"] == 3 and said["components"][0]["site"] == 5)
    check("a refusal is for the model to read", "2 components" in str(
        ask(architecture="T32", components=two[:1])))
    (box / "mock-ring.pdb").write_text(mock_design.to_pdb(
        mock_design.helical_bundle(60, seed=1), title="mock design (placeholder geometry)"))
    check("placeholder geometry is refused", "placeholder" in str(
        ask(architecture="C3", components=[{"file": "mock-ring.pdb"}], dry_run=True)))

    class Bare:
        jobs, config, campaign = without, Config(), Campaign()
        approved = set()
    try:
        agent_tools.run_tool(Bare(), "dock_structures", {"architecture": "T32", "components": two})
        said = ""
    except agent_tools.ToolError as error:
        said = str(error)
    except agent_tools.NeedsApproval:
        said = "asked for approval"
    check("with nothing that docks it is refused before anybody is asked to pay",
          "refused" in said and "setup --only rpxdock" in said, said[:80])
    agent_tools._goal_of = goal
    # Anything queued above runs the stand-in, which is about to be swept away.
    for _ in range(400):
        if all(j.status in ("done", "failed", "cancelled") for j in queue.jobs.values()):
            break
        _time.sleep(0.05)
    for topic in agent_tools.DOCK_TOPICS:
        page = agent_tools.run_tool(Tool(), "dock_guide", {"topic": topic})
        check(f"the manual has a page on {topic}", len(page["text"]) > 150)

# ------------------------------------------------------------- installing it

section("installing it")
body = io.BytesIO()
with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
    for part in cw.RPXDOCK_TABLES["ilv_h"]["files"]:
        archive.writestr(f"{cw.RPXDOCK_ARCHIVE_ROOT}ilv_h/"
                         f"{cw.RPXDOCK_TABLES['ilv_h']['prefix']}{part}", os.urandom(3000) * 50)
    archive.writestr("something/else.bin", os.urandom(400_000))
ARCHIVE = body.getvalue()
tarball = io.BytesIO()
with tarfile.open(fileobj=tarball, mode="w:gz") as made:
    for name, text in (("rpxdock-abc/rpxdock/__init__.py", "x = 1"),
                       ("rpxdock-abc/rpxdock/bvh/bvh.cpp", "cfg['compiler_args'] = ['-std=c++2a', '-w']"),
                       ("rpxdock-abc/rpxdock/extern/Eigen/src/Core/Transpositions.h",
                        "return P<A, AliasFreeProduct>(matrix.derived(), trt.derived());"),
                       ("rpxdock-abc/rpxdock/data/testdata/big.pickle", "z" * 9999),
                       ("rpxdock-abc/rpxdock/tests/__init__.py", "t = 1"),
                       ("rpxdock-abc/rpxdock/../../evil.py", "boo"),
                       ("rpxdock-abc/README.rst", "hello")):
        info = tarfile.TarInfo(name)
        info.size = len(text)
        made.addfile(info, io.BytesIO(text.encode()))
TARBALL = tarball.getvalue()
served_ranges: list = []


class Server(BaseHTTPRequestHandler):
    def do_GET(self):
        blob = TARBALL if self.path.endswith(".tgz") else ARCHIVE
        asked = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if self.path == "/plain.zip" or not asked:
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return
        first = int(asked.group(1))
        last = min(int(asked.group(2) or len(blob) - 1), len(blob) - 1)
        served_ranges.append(last - first + 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {first}-{last}/{len(blob)}")
        self.end_headers()
        self.wfile.write(blob[first:last + 1])

    def log_message(self, *a):
        pass


server = HTTPServer(("127.0.0.1", 0), Server)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_port}"
real_archive, real_table = cw.RPXDOCK_ARCHIVE, cw.RPXDOCK_TABLES["ilv_h"]
with tempfile.TemporaryDirectory() as box:
    box = Path(box)
    cw.RPXDOCK_ARCHIVE = base + "/hscores.zip"
    digests = {}
    with zipfile.ZipFile(io.BytesIO(ARCHIVE)) as archive:
        for part in real_table["files"]:
            digests[part] = hashlib.sha256(archive.read(
                f"{cw.RPXDOCK_ARCHIVE_ROOT}ilv_h/{real_table['prefix']}{part}")).hexdigest()
    cw.RPXDOCK_TABLES["ilv_h"] = {**real_table, "files": digests, "bytes": 10}
    cw.fetch_rpxdock_table("ilv_h", box, lambda text: None)
    check("one table comes out of the archive by range", cw.dock_table_here("ilv_h", box))
    check("and is the right bytes", all(
        hashlib.sha256((box / "ilv_h" / (real_table["prefix"] + part)).read_bytes()).hexdigest()
        == digest for part, digest in digests.items()))
    served_ranges.clear()
    cw.fetch_rpxdock_table("ilv_h", box, lambda text: None)
    check("one that is already there is not fetched again", not served_ranges)
    one = box / "ilv_h" / (real_table["prefix"] + "base.rpx.txz")
    one.write_bytes(b"truncated")
    cw.fetch_rpxdock_table("ilv_h", box, lambda text: None)
    check("a file that is the wrong bytes is", one.stat().st_size > 1000)
    cw.RPXDOCK_TABLES["ilv_h"] = {**real_table, "files": {**digests, "base.rpx.txz": "0" * 64},
                                  "bytes": 10}
    one.unlink()
    try:
        cw.fetch_rpxdock_table("ilv_h", box, lambda text: None)
        said = ""
    except cw.SetupError as error:
        said = str(error)
    check("a file that is not the one this was written against is refused and not left there",
          "not the file" in said and not one.exists()
          and not list((box / "ilv_h").glob("*.part")), said[:70])
    cw.RPXDOCK_TABLES["ilv_h"] = {**real_table, "files": digests, "bytes": 10 ** 18}
    try:
        cw.fetch_rpxdock_table("ilv_h", box, lambda text: None)
        said = ""
    except cw.SetupError as error:
        said = str(error)
    check("a table that will not fit on the disk is not started", "will not fit" in said)
    cw.RPXDOCK_ARCHIVE = base + "/plain.zip"
    cw.RPXDOCK_TABLES["ilv_h"] = {**real_table, "files": digests, "bytes": 10}
    try:
        cw.fetch_rpxdock_table("ilv_h", box, lambda text: None)
        said = ""
    except cw.SetupError as error:
        said = str(error)
    check("a server that will not answer a range is not asked for seven gigabytes",
          "byte ranges" in said, said[:60])
    cw.RPXDOCK_ARCHIVE, cw.RPXDOCK_TABLES["ilv_h"] = real_archive, real_table

    cw.unpack_package(base + "/rpxdock.tgz", "rpxdock", box / "site", cw.RPXDOCK_SKIP)
    here = {str(p.relative_to(box / "site")) for p in (box / "site").rglob("*") if p.is_file()}
    check("a package is unpacked without its test data", "rpxdock/bvh/bvh.cpp" in here
          and not any("testdata" in p for p in here))
    check("with its test modules, which the other one imports", "rpxdock/tests/__init__.py" in here)
    check("and nothing outside its own folder", not (box / "evil.py").exists()
          and all(p.startswith("rpxdock/") for p in here), str(here))
    for _ in range(2):
        cw.patch_rpxdock(box / "site" / "rpxdock", darwin=True)
    source = (box / "site/rpxdock/bvh/bvh.cpp").read_text()
    check("a Mac gets the flags libc++ needs, once", source.count("REMOVED_TYPE_TRAITS") == 1)
    check("and the Eigen line is corrected everywhere",
          "trt)" in (box / "site/rpxdock/extern/Eigen/src/Core/Transpositions.h").read_text())
    cw.unpack_package(base + "/rpxdock.tgz", "rpxdock", box / "site", cw.RPXDOCK_SKIP)
    cw.patch_rpxdock(box / "site" / "rpxdock", darwin=False)
    check("Linux gets the line and not the flags",
          "REMOVED" not in (box / "site/rpxdock/bvh/bvh.cpp").read_text()
          and "trt)" in (box / "site/rpxdock/extern/Eigen/src/Core/Transpositions.h").read_text())
server.shutdown()
check("every table a machine is given is pinned file by file",
      all(len(d) == 64 for table in cw.RPXDOCK_MODELS
          for d in cw.RPXDOCK_TABLES[table]["files"].values()))

section("the hosted side")
dock_spec = {"kind": "dock", "run": {"table": "ailv_h"}}
check("a dock needs no card", not cw.needs_gpu(dock_spec))
check("it fetches the table it uses and only that", cw.models_for(dock_spec) == ["rpxdock_ailv_h"]
      and cw.models_for({"kind": "dock"}) == ["rpxdock_ilv_h"])
check("it runs in the small image where there are two", cw.pack_for(dock_spec) == "core")
check("every table it can fetch is a model the panel can draw",
      set(cw.RPXDOCK_MODELS.values()) <= set(cw.MODELS_BY_ID))
check("the sizes agree", all(cw.MODELS_BY_ID[model]["bytes"] == cw.RPXDOCK_TABLES[table]["bytes"]
                             for table, model in cw.RPXDOCK_MODELS.items()))
check("a worker that serves jobs has the stage", "dock" in cw.build_generator(
    type("A", (), {"generator": "rfdiffusion", "folder": "none", "python": sys.executable,
                   "rfdiffusion": "/nowhere", "proteinmpnn": "/nowhere", "extra": [],
                   "esmfold_model": "x", "no_binder_defaults": False})()).stages)

# --------------------------------------------------------- a search, for real

if "--run" in sys.argv:
    section("for real")
    engine = cw.RpxDockGenerator()
    if engine.installed():
        print("  --   RPXDock is not on this machine: " + engine.installed()[0])
    else:
        check("the program answers", not engine.problems(), str(engine.problems()))

        def search(arch, *bodies, **settings):
            job = {"cancel": False, "stage": "", "error": "", "log": "", "progress": 0,
                   "designs": []}
            engine.generate(design.validate_spec(spec_for(arch, *bodies, beam=20000, keep=2,
                                                          **settings)), job)
            return job
        bundle = "\n".join(
            l for k in range(3) for l in
            [x[:21] + "A" + f"{int(x[22:26]) + 60 * k:4d}" + x[26:]
             for x in turned(subunit(44, name="LEU", offset=(5.4, 0, 0)), 2 * math.pi * k / 3)])
        bundle += "\nEND\n"
        job = search("C3", bundle)
        check("a ring of helical bundles is found", bool(job["designs"]), job["error"][:200])
        if job["designs"]:
            m = job["designs"][0]["metrics"]
            check("with a score, and nothing in the same place", m["score"] > 5 and not m["clashes"],
                  f"{m['score']}, closest {m['closest']}")
            text = job["designs"][0]["pdb"]
            found = cw.dock_ring([[dict(enumerate(points(text, c))) for c in "ABC"]], 3)
            check("and it is a ring", found["rmsd"] < 0.02, f"{found['rmsd']:.4f} A")
            ring_text = text
            parts = ["\n".join(l for l in cw.atom_lines(text) if l[21] == c) + "\nEND\n"
                     for c in "AB"]
            again = search("SCORE", *parts)
            check("scoring two of its subunits in place gives the search's own number back",
                  again["designs"] and abs(again["designs"][0]["metrics"]["rpx"] - m["rpx"])
                  < 0.02 * max(1.0, m["rpx"]),
                  f"{m['rpx']} and {again['designs'] and again['designs'][0]['metrics']['rpx']}")
            again = search("D3_3", ring_text)
            check("the ring it made can be docked again", bool(again["designs"])
                  or "nothing survived" in again["error"], again["error"][:120])
        job = search("C3", "\n".join(
            cw.with_coordinates(l, (3.3 * int(l[22:26]), (int(l[22:26]) % 2) * 0.9 + 0.3 * i, 0.4 * i))
            for i, l in enumerate(subunit(12, name="ALA"))) + "\nEND\n")
        check("something that is not a protein fold is a sentence and not a traceback",
              job["designs"] or (job["error"] and "Traceback" not in job["error"].splitlines()[0]),
              job["error"][:120])

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
