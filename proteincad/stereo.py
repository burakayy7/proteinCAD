"""The canonical stereochemistry backends, and what each one needs.

`web/src/core/stereo.js` measures the geometry a MolProbity-style check is built
on -- torsions, van der Waals overlaps, buried polars -- and refuses to call any
of it a clashscore or an outlier, because those are definitions that come with
reference data and with explicit hydrogens. This module is the other half: the
software that owns those definitions, asked where it is installed and reported
absent where it is not.

Three backends (the second, `cctbx`, lives in proteincad/geometry.py):

    probe     MolProbity's clashscore: `reduce` adds and optimises hydrogens,
              `probe` counts the contacts, and a clash is an overlap of 0.4 A or
              more. RUN, 20 Dec 2026, driven the way cctbx's mmtbx drives them
              and checked against wwPDB's own published clashscore for 37
              entries (docs/molprobity.md has the table, how to read its sets,
              and what it does not show). `python3 -m proteincad.stereo setup`
              builds both from pinned upstream source into ~/.proteincad.
    cctbx     Ramachandran, rotamer and C-beta outlier percentages and bond/angle RMSZ,
              from cctbx's mmtbx and the Top8000 contours (no Phenix), in its own venv
              under ~/.proteincad/cctbx. RUN, 20 Dec 2026, against wwPDB's report for
              18 entries (docs/molprobity.md). `sh tools/cctbx_validate/install.sh`.
    rosetta   PyRosetta: ref2015 scores, per-residue `fa_rep`, and
              InterfaceAnalyzerMover for interface dG, dSASA and its own buried
              unsatisfied hydrogen bonds. NEVER RUN: not installed here, the
              same install `scan_landscape`'s energy backend waits on, and the
              same non-commercial licence.

The clashscore is ONLY a clashscore. Ramachandran, rotamer and C-beta outliers
need reference distributions that `reduce` and `probe` do not carry: those are
the `cctbx` row, and when neither is installed nothing substitutes for them.
"""

from __future__ import annotations

import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import geometry as geometry_backend
from .landscape import ROSETTA_ABSENT, pyrosetta_ready

# How long a validator may take on one structure before it is abandoned.
TIMEOUT = 120

# Setting this pins the lookup to one directory (PATH is then NOT consulted).
# The test suites point it at nothing to prove the absent path on a machine that
# has the tools; a person can point it at another build.
MOLPROBITY_DIR_ENV = "PROTEINCAD_MOLPROBITY_DIR"

# The upstream sources, by tag AND commit: a tag can be moved, a commit cannot,
# and `setup` refuses a checkout that is not the commit that was measured.
REDUCE_SOURCE = ("https://github.com/rlabduke/reduce.git", "v4.7",
                 "8aa9a952d043c70e560d55f2b0f9e0713315f750")
PROBE_SOURCE = ("https://github.com/rlabduke/probe.git", "02.26",
                "d561a5aabe16e90420d6c6c470e9db0da7d68550")

# The recipe: mmtbx's own (`mmtbx/validation/clashscore.py` in cctbx, which is what the wwPDB
# pipeline runs), read on 20 Dec 2026 after a first recipe tuned against wwPDB numbers was found
# to disagree with it on high-resolution entries (docs/molprobity.md, "What changed").
#   reduce: MolProbity's flags -- rotate OH/SH/NH3, flip His/Asn/Gln by hydrogen bonding,
#           consider every alternate conformation.
#   probe:  atoms with occupancy over 10% that are not water, against all such atoms (a clash
#           with a water oxygen counts), main chain and hets included. `-ONCE` lists a pair from
#           both ends when both atoms are in both sets, so pairs are counted once; a pair whose
#           atoms are also hydrogen bonded is not a clash; and the atom count is the one
#           `probe` itself reports (`-dumpatominfo`), not one recounted here.
#   Neutron entries (EXPDTA names NEUTRON) use nuclear X-H distances and radii.
REDUCE_FLAGS = ("-OH", "-HIS", "-FLIP", "-PEN9999", "-KEEP", "-ALLALT")
PROBE_FLAGS = ("-U", "-Quiet", "-MC", "-HET", "-ONCE", "-CON", "-NOVDWOUT")
PROBE_ATOM_FLAGS = ("-Quiet", "-MC", "-HET", "-DUMPATOMINFO")
PROBE_SOURCE_SET, PROBE_TARGET_SET = "ogt10 not water", "ogt10"
BAD_OVERLAP = 0.4            # angstroms: a pair counts when probe's gap is -0.4 or deeper
WATERS = ("HOH", "WAT", "DOD", "H2O", "TIP", "SOL", "MTO")
BACKBONE_AND_CB = {"N", "CA", "C", "O", "OXT", "CB"}
STANDARD = {"ALA", "ARG", "ASN", "ASP", "CYS", "GLN", "GLU", "GLY", "HIS", "ILE",
            "LEU", "LYS", "MET", "PHE", "PRO", "SER", "THR", "TRP", "TYR", "VAL"}
PROBE_OK = (0,)              # probe's `halt()` exits 1 on EVERY error: 1 is never success
REDUCE_OK = (0, 1)           # reduce exits 1 (ABANDONED_RC) when it gave up optimising a
                             # clique but still wrote a valid structure

CHECKED_AGAINST = (
    "wwPDB's published clashscore, on 37 deposited X-ray and neutron entries, 20 Dec 2026: 29 "
    "exact to two decimals, 36 within 2%, the worst 1US0 at 4.5% (docs/molprobity.md). The recipe "
    "is the one in cctbx's mmtbx, read from its source; ten of the 37 were scored once, never "
    "looked at before, and all ten matched exactly. NMR ensembles are scored on model 1 only.")

NOT_THIS = ("Only the clashscore. Ramachandran, rotamer and C-beta outliers and the overall "
            "MolProbity score need reference distributions that `reduce` and `probe` do not "
            "carry, so none is computed and none is implied.")

PROBE_ABSENT = (
    "MolProbity's clashscore needs the Richardson lab's `reduce` (adds the hydrogens) and "
    "`probe` (counts the contacts), and neither is installed. `python3 -m proteincad.stereo "
    "setup` builds both from pinned upstream source into ~/.proteincad/molprobity (needs "
    "git, cmake and a C/C++ compiler). Nothing is substituted while they are absent -- the "
    "overlaps in this reply are heavy-atom overlaps over this build's own radii, which is a "
    "different quantity and is labelled as one."
)


def molprobity_dir() -> Path:
    return Path(os.environ.get(MOLPROBITY_DIR_ENV) or Path.home() / ".proteincad" / "molprobity")


def _find(name: str) -> tuple[str | None, str]:
    """Where a tool is, and which kind of place that is (`install` or `PATH`).

    Our own pinned build wins over PATH, and when the directory is named by
    environment variable PATH is not consulted at all.
    """
    own = molprobity_dir() / "bin" / name
    if own.is_file() and os.access(own, os.X_OK):
        return str(own), "install"
    if os.environ.get(MOLPROBITY_DIR_ENV):
        return None, ""
    found = shutil.which(name)
    return (found, "PATH") if found else (None, "")


def _tool_env() -> dict:
    """The environment `reduce` needs: it finds its het dictionary by variable."""
    env = dict(os.environ)
    dictionary = molprobity_dir() / "share" / "reduce_wwPDB_het_dict.txt"
    if dictionary.is_file():
        env["REDUCE_HET_DICT"] = str(dictionary)
    return env


def _record() -> dict:
    """What `setup` wrote down about the install, or {} if there is none."""
    try:
        return json.loads((molprobity_dir() / "setup.json").read_text())
    except (OSError, ValueError):
        return {}


def probe_ready() -> tuple[bool, str]:
    """Is there anything here that can compute a real clashscore?

    `reduce` and `probe` both, found in our install or on PATH. Phenix is not
    driven: no command for it was ever run, and a guessed one is worse than none.
    """
    reduce_at, _ = _find("reduce")
    probe_at, _ = _find("probe")
    if reduce_at and probe_at:
        return True, ""
    if reduce_at or probe_at:
        missing = "probe" if reduce_at else "reduce"
        return False, (f"`{missing}` is not installed, and a clashscore needs both: "
                       f"{'reduce adds the hydrogens' if missing == 'reduce' else 'probe counts the contacts'}"
                       f". {PROBE_ABSENT}")
    if shutil.which("phenix.molprobity") and not os.environ.get(MOLPROBITY_DIR_ENV):
        return False, ("`phenix.molprobity` is on PATH, but this build does not drive it (no "
                       "command for it has ever been run here). " + PROBE_ABSENT)
    return False, PROBE_ABSENT


def _version(path: str) -> str:
    try:
        done = subprocess.run([path, "-version"], capture_output=True, text=True, timeout=20,
                              env=_tool_env())
        return (done.stdout + done.stderr).strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return ""


def backends() -> list[dict]:
    """Every canonical backend, whether it can be asked, and what it would need.

    The shape the reply carries, filled in whether or not anything is installed:
    an absent backend is a row that says so, never a missing row.
    """
    probe_ok, probe_why = probe_ready()
    rosetta_ok, rosetta_why = pyrosetta_ready(ROSETTA_ABSENT)
    # "Has run here" is true only of the build `setup` made and smoke-tested: a
    # binary somebody put on PATH has not been shown to work by this project.
    verified = (probe_ok and _find("probe")[1] == "install" and _find("reduce")[1] == "install"
                and bool(_record().get("smoke", {}).get("passed")))
    return [
        {
            "id": "probe",
            "label": "MolProbity clashscore (reduce + probe)",
            "available": probe_ok,
            "why": probe_why,
            "how_to_install": "python3 -m proteincad.stereo setup (builds Richardson-lab "
                              "`reduce` and `probe` from pinned source; needs git, cmake, a "
                              "C/C++ compiler)",
            "has_ever_run_here": verified,
        },
        geometry_backend.backend_row(),
        {
            "id": "rosetta",
            "label": "Rosetta interface energy and buried unsats (PyRosetta)",
            "available": rosetta_ok,
            "why": rosetta_why,
            "how_to_install": "python3 -m proteincad.landscape setup-rosetta",
            "has_ever_run_here": False,
        },
    ]


def _label(raw: str) -> str:
    """` A  10 GLY  HA2 ` -> `A 10 GLY HA2` (probe pads the fields to fixed width)."""
    return " ".join(raw.split())


def _first_model(text: str) -> tuple[str, int]:
    """The first model of the file, and how many models it holds.

    Deposited NMR files hold many; `reduce` would treat them as one pile of atoms. A file whose
    MODEL records have no ENDMDL is cut at the second MODEL.
    """
    total = len(re.findall(r"^MODEL", text, re.MULTILINE))
    kept: list[str] = []
    seen = 0
    for line in text.splitlines(True):
        if line.startswith("MODEL"):
            seen += 1
            if seen == 2:
                break
        kept.append(line)
        if line.startswith("ENDMDL"):
            break
    return "".join(kept), max(total, 1)


def _fill_occupancy(pdb: str) -> str:
    """Atom lines with no occupancy column get 1.00: `reduce` writes such waters at 0.00, and
    a water at occupancy 0 is not a clash partner (1UBQ read 5.69 instead of 10.69)."""
    lines = []
    for line in pdb.splitlines(True):
        if line.startswith(("ATOM", "HETATM")):
            body = line.rstrip("\r\n")
            if len(body) < 60 or not body[54:60].strip():
                body = body.ljust(54) + "  1.00" + body[60:]
            line = body + "\n"
        lines.append(line)
    return "".join(lines)


def _has_atoms(pdb: str) -> bool:
    return any(line.startswith(("ATOM", "HETATM")) and line[17:20].strip() not in WATERS
               for line in pdb.splitlines())


def _threaded(pdb: str) -> bool:
    """Do most residues have a heavy atom past C-beta? Else this is a backbone, not a design.

    Half is the line, not one: a single stray CG on a poly-glycine backbone does not make it a
    designed protein. Hydrogens are told apart by element where there is one, else by name
    (including the old `1HB` style).
    """
    residues: dict[tuple[str, str], list] = {}
    for line in pdb.splitlines():
        if not line.startswith("ATOM"):
            continue
        resname = line[17:20].strip()
        if resname not in STANDARD:
            continue
        name = line[12:16].strip()
        element = line[76:78].strip().upper()
        hydrogen = element in ("H", "D") or (not element and re.match(r"\d?[HD]", name))
        if hydrogen:
            continue
        entry = residues.setdefault((line[21], line[22:27]), [resname, False])
        if name not in BACKBONE_AND_CB:
            entry[1] = True
    candidates = [entry for entry in residues.values() if entry[0] not in ("GLY", "ALA")]
    return bool(candidates) and sum(1 for entry in candidates if entry[1]) * 2 >= len(candidates)


def clashscore(text: str, *, worst: int = 10) -> dict:
    """MolProbity's clashscore: bad overlaps (0.4 A or more) per 1000 atoms.

    `reduce` places and optimises the hydrogens, `probe` finds the contacts and counts the
    atoms, and each bad overlap is counted once per atom pair unless the pair is also a hydrogen
    bond (the recipe is mmtbx's own; see the constants above). The reply carries the number,
    how many pairs and atoms it came from, the worst pairs, the exact tool versions and what was
    checked against wwPDB. A run that fails returns `ran: false` and why -- never a zero.
    """
    if not isinstance(text, str):
        return {"available": True, "ran": False,
                "why": f"expected PDB text (a str), got {type(text).__name__}"}
    ready, why = probe_ready()
    if not ready:
        return {"available": False, "why": why}
    reduce_at, reduce_from = _find("reduce")
    probe_at, probe_from = _find("probe")

    # mmCIF atom rows also begin with `ATOM`, so the rows say nothing: the header does.
    if re.search(r"^\s*(data_|loop_|_atom_site\.)", text, re.MULTILINE):
        return {"available": True, "ran": False,
                "why": "this is mmCIF; `reduce` here reads PDB format only, so nothing was "
                       "run. Send the coordinates as PDB."}
    pdb, models = _first_model(text)
    if not re.search(r"^ATOM", pdb, re.MULTILINE):
        return {"available": True, "ran": False,
                "why": "no ATOM records: this scores a protein's atoms, and a file of "
                       "ligands or waters alone has none"}
    if not _has_atoms(pdb):
        return {"available": True, "ran": False, "why": "no atoms to check in this structure"}
    pdb = _fill_occupancy(pdb)
    nuclear = ["-NUClear"] if re.search(r"^EXPDTA.*NEUTRON", pdb, re.MULTILINE) else []

    env = _tool_env()
    with tempfile.TemporaryDirectory() as tmp:
        def run(command: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
            return subprocess.run(command, input=stdin, capture_output=True, text=True,
                                  timeout=TIMEOUT, env=env, cwd=tmp)
        try:
            trimmed = run([reduce_at, "-Quiet", "-TRIM", "-"], pdb)
            built = run([reduce_at, "-Quiet", *REDUCE_FLAGS, "-"], trimmed.stdout)
            if built.returncode not in REDUCE_OK or "ATOM" not in built.stdout:
                return {"available": True, "ran": False,
                        "why": f"`reduce` did not produce a structure (exit {built.returncode}).",
                        "stderr": built.stderr.strip()[-600:]}
            hydrogenated = Path(tmp) / "with_hydrogens.pdb"
            hydrogenated.write_text(built.stdout)
            found = run([probe_at, *PROBE_FLAGS, *nuclear, PROBE_SOURCE_SET, PROBE_TARGET_SET,
                         str(hydrogenated)])
            counted = run([probe_at, *PROBE_ATOM_FLAGS, *nuclear, PROBE_SOURCE_SET,
                           str(hydrogenated)])
        except (OSError, subprocess.SubprocessError) as error:
            return {"available": True, "ran": False, "why": f"it would not run: {error}"}
    for name, done in (("contacts", found), ("atom count", counted)):
        if done.returncode not in PROBE_OK:
            return {"available": True, "ran": False,
                    "why": f"`probe` failed on the {name} run (exit {done.returncode}); its "
                           "exit 1 is every kind of error, so this is not a clean structure.",
                    "stderr": done.stderr.strip()[-600:]}
    selected = re.search(r"atoms selected:\s*(\d+)", counted.stdout)
    if not selected or int(selected.group(1)) == 0:
        return {"available": True, "ran": False,
                "why": "`probe` selected no atoms to count, so no score is reported.",
                "stderr": counted.stderr.strip()[-300:]}
    atoms = int(selected.group(1))

    # Pairs are keyed unordered: `-ONCE` lists one from both ends when both atoms are in both
    # sets, and counting rows roughly doubles the score (4HHB: 234 against wwPDB's 142.3). The
    # column that decides is the second gap (field 7) with the 0.4 A cut, as mmtbx does; the
    # deepest overlap (field 6) is what the `worst` list shows.
    clashes: dict[tuple[str, str], float] = {}
    hbonds: set[tuple[str, str]] = set()
    rows = 0
    for row in found.stdout.splitlines():
        field = row.split(":")
        if len(field) < 8:
            continue
        rows += 1
        key = tuple(sorted((_label(field[3]), _label(field[4]))))
        if field[2] == "hb":
            hbonds.add(key)
        elif field[2] == "bo":
            try:
                gap, deepest = float(field[7]), float(field[6])
            except ValueError:
                continue
            if gap <= -BAD_OVERLAP:
                clashes[key] = min(deepest, clashes.get(key, 0.0))
    if rows == 0 and atoms > 100:
        return {"available": True, "ran": False,
                "why": f"`probe` printed no contacts at all for {atoms} atoms; that is a "
                       "failure to read this file, not a clean structure."}
    for key in list(clashes):
        if key in hbonds:
            del clashes[key]

    score = 1000.0 * len(clashes) / atoms
    ranked = sorted(clashes.items(), key=lambda item: item[1])[:max(0, worst)]
    sources = {reduce_from, probe_from}
    source = reduce_from if len(sources) == 1 else "mixed"
    result = {
        "available": True,
        "ran": True,
        "clashscore": round(score, 2),
        "bad_overlaps": len(clashes),
        "atoms": atoms,
        "definition": f"atom pairs overlapping by {BAD_OVERLAP} A or more and not also hydrogen "
                      "bonded, per 1000 atoms (the atoms `probe` counts: occupancy over 10%, "
                      "not water), after `reduce` placed and optimised the hydrogens; waters "
                      "count as clash partners and are not counted as atoms",
        "worst": [{"atoms": list(pair), "overlap": round(-gap, 2)} for pair, gap in ranked],
        "tools": {"reduce": _version(reduce_at), "probe": _version(probe_at), "from": source},
        "checked_against": CHECKED_AGAINST,
        "not_this": NOT_THIS,
    }
    if models > 1:
        result["models"] = {"in_file": models, "scored": 1,
                            "note": f"only the first of {models} models was scored; wwPDB's "
                                    "number for an ensemble is over all of them"}
    if nuclear:
        result["nuclear"] = "EXPDTA names NEUTRON, so nuclear X-H distances and radii were used"
    if not _threaded(pdb):
        result["warning"] = ("NO SIDE CHAINS: fewer than half the residues have an atom past "
                             "C-beta, so this is the clashscore of a backbone, not of a design. "
                             "It will read clean.")
    if source != "install":
        result["warning_tools"] = ("`reduce`/`probe` came from PATH (or a mix), not from this "
                                   "project's pinned build, so the agreement with wwPDB above "
                                   "was not measured on them.")
    return result


# ---------------------------------------------------------------- install ----

_SMOKE_ALANINE = (
    "ATOM      1  N   ALA A   1      -0.966   0.493   1.500  1.00  0.00           N\n"
    "ATOM      2  CA  ALA A   1       0.257   0.418   0.692  1.00  0.00           C\n"
    "ATOM      3  C   ALA A   1      -0.094   0.017  -0.716  1.00  0.00           C\n"
    "ATOM      4  O   ALA A   1      -1.056  -0.682  -0.923  1.00  0.00           O\n"
    "ATOM      5  CB  ALA A   1       1.204  -0.620   1.296  1.00  0.00           C\n"
)


def _sh(command: list[str], what: str, timeout: int) -> subprocess.CompletedProcess:
    """Run a build step; on failure say WHAT failed and show the tail of its own output."""
    done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        tail = ((done.stderr or "") + (done.stdout or "")).strip()[-800:]
        raise RuntimeError(f"{what} failed (exit {done.returncode}): {tail}")
    return done


def _build(prefix: Path, log) -> dict:
    """Clone both at their pinned commits, build, install, smoke-test. Raises on any miss."""
    need = {"git": shutil.which("git"), "cmake": shutil.which("cmake"),
            "a C++ compiler": shutil.which("c++") or shutil.which("clang++") or shutil.which("g++")}
    missing = [name for name, found in need.items() if not found]
    if missing:
        raise RuntimeError(
            f"missing: {', '.join(missing)}. On macOS: `xcode-select --install` for the "
            "compiler, and `brew install cmake` (or `uv tool install cmake`) for cmake.")
    # Before a minute of building, not after it.
    try:
        (prefix / "bin").mkdir(parents=True, exist_ok=True)
        (prefix / "share").mkdir(parents=True, exist_ok=True)
        marker = prefix / ".writable"
        marker.write_text("")
        marker.unlink()
    except OSError as error:
        raise RuntimeError(f"cannot write to {prefix}: {error}") from error
    record: dict = {"built_on": platform.platform(),
                    "at": datetime.date.today().isoformat()}
    with tempfile.TemporaryDirectory() as work_name:
        work = Path(work_name)
        sources = {"reduce": REDUCE_SOURCE, "probe": PROBE_SOURCE}
        for name, (url, tag, commit) in sources.items():
            log(f"cloning {name} {tag}")
            _sh(["git", "-c", "advice.detachedHead=false", "clone", "-q", "--depth", "1",
                 "--branch", tag, url, str(work / name)], f"cloning {name} {tag} from {url}", 300)
            head = _sh(["git", "-C", str(work / name), "rev-parse", "HEAD"],
                       f"reading the {name} checkout", 30).stdout.strip()
            if head != commit:
                raise RuntimeError(f"{name} {tag} is commit {head}, not the {commit} this was "
                                   "measured on: refusing to build something unmeasured.")
            log(f"building {name}")
            _sh(["cmake", "-S", str(work / name), "-B", str(work / f"{name}-build"),
                 "-DCMAKE_BUILD_TYPE=Release"], f"configuring {name}", 300)
            _sh(["cmake", "--build", str(work / f"{name}-build"), "-j", "4"],
                f"compiling {name}", 900)
            record[name] = {"tag": tag, "commit": commit}
        built = {"reduce": work / "reduce-build" / "reduce_src" / "reduce",
                 "probe": work / "probe-build" / "probe"}
        for name, path in built.items():
            if not path.is_file():
                raise RuntimeError(f"the build finished but {path.name} is not where "
                                   "it was found on 20 Dec 2026; the layout moved.")
        for name, path in built.items():
            shutil.copy2(path, prefix / "bin" / name)
        shutil.copy2(work / "reduce" / "reduce_wwPDB_het_dict.txt", prefix / "share")
        shutil.copy2(work / "reduce" / "LICENSE.txt", prefix / "share" / "REDUCE-LICENSE.txt")
    return record


def setup(prefix: Path | None = None, log=print) -> dict:
    """Build and install `reduce` and `probe`, then prove they run. Returns the record."""
    prefix = prefix or molprobity_dir()
    record = _build(prefix, log)
    saved = os.environ.get(MOLPROBITY_DIR_ENV)
    os.environ[MOLPROBITY_DIR_ENV] = str(prefix)
    try:
        env = _tool_env()
        reduce_at, probe_at = str(prefix / "bin" / "reduce"), str(prefix / "bin" / "probe")
        record["reduce"]["version"] = _version(reduce_at)
        record["probe"]["version"] = _version(probe_at)
        done = subprocess.run([reduce_at, "-Quiet", "-BUILD", "-"], input=_SMOKE_ALANINE,
                              capture_output=True, text=True, timeout=60, env=env)
        added = sum(1 for line in done.stdout.splitlines()
                    if line.startswith("ATOM") and line[76:78].strip() == "H")
        record["smoke"] = {"what": "reduce adds hydrogens to one alanine", "hydrogens": added,
                           "passed": added >= 4 and bool(record["reduce"]["version"])
                           and bool(record["probe"]["version"])}
        (prefix / "setup.json").write_text(json.dumps(record, indent=1) + "\n")
    finally:
        if saved is None:
            os.environ.pop(MOLPROBITY_DIR_ENV, None)
        else:
            os.environ[MOLPROBITY_DIR_ENV] = saved
    return record


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "status"
    if command == "setup":
        try:
            record = setup(log=lambda line: print(line, file=sys.stderr))
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"setup failed: {error}", file=sys.stderr)
            return 1
        print(json.dumps(record, indent=1))
        return 0 if record["smoke"]["passed"] else 1
    if command == "status":
        print(json.dumps({"dir": str(molprobity_dir()), "record": _record(),
                          "backends": backends()}, indent=1))
        return 0
    if command == "score" and len(args) == 2:
        try:
            text = Path(args[1]).read_text()
        except (OSError, UnicodeDecodeError) as error:
            print(f"cannot read {args[1]}: {error}", file=sys.stderr)
            return 1
        print(json.dumps(clashscore(text), indent=1))
        return 0
    print("usage: python3 -m proteincad.stereo setup | status | score FILE.pdb", file=sys.stderr)
    return 2


def rosetta_report(text: str, *, partners: str = "") -> dict:
    """Rosetta's own view: ref2015, the worst `fa_rep` residues, and an interface.

    NEVER RUN. `partners` is Rosetta's own chain spelling, `AB_CD`, and an
    interface is reported only when the two sides are separate CHAINS:
    InterfaceAnalyzerMover works over a jump, and the two lobes of a hinge are
    one chain with a selection drawn through them, which is not a jump. That
    limitation is reported rather than worked around, for the same reason
    `site_competition` says a tethered latch is not a free key.
    """
    ready, why = pyrosetta_ready(ROSETTA_ABSENT)
    if not ready:
        return {"available": False, "why": why}
    try:
        import pyrosetta
        from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover

        # The same flags the landscape backend initialises with: accept a
        # deposited structure without editing it first, and say nothing.
        pyrosetta.init("-mute all -ignore_unrecognized_res -ignore_zero_occupancy false "
                       "-detect_disulf false", silent=True)
        pose = pyrosetta.pose_from_pdbstring(text)
        if not pose.total_residue():
            return {"available": True, "ran": False, "why": "Rosetta read this as empty"}
        scorefxn = pyrosetta.get_fa_scorefxn()
        total = float(scorefxn(pose))
        # Per-residue repulsion: where atoms are on top of each other in
        # Rosetta's own terms, which is the number `fa_rep` exists to carry.
        from pyrosetta.rosetta.core.scoring import fa_rep
        energies = pose.energies()
        worst = []
        for i in range(1, pose.total_residue() + 1):
            worst.append((float(energies.residue_total_energies(i)[fa_rep]), i))
        worst.sort(reverse=True)
        report = {
            "available": True,
            "ran": True,
            "score_function": "ref2015",
            "total_score": round(total, 2),
            "residues": pose.total_residue(),
            "worst_fa_rep": [{"residue": index, "fa_rep": round(value, 2)}
                             for value, index in worst[:20]],
        }
        if partners:
            mover = InterfaceAnalyzerMover(1)
            mover.set_pack_separated(True)
            mover.set_compute_packstat(True)
            mover.set_scorefunction(scorefxn)
            mover.apply(pose)
            # Accessor names differ between PyRosetta builds and this code has
            # never been run against one, so each is asked for rather than
            # assumed: a name that is not there is reported missing instead of
            # raising halfway through a reply.
            asked = {
                "interface_dG": "get_interface_dG",
                "interface_delta_sasa": "get_interface_delta_sasa",
                "buried_unsat_hbonds": "get_interface_delta_hbond_unsat",
                "packstat": "get_interface_packstat",
            }
            interface = {}
            missing = []
            for key, accessor in asked.items():
                call = getattr(mover, accessor, None)
                if call is None:
                    missing.append(accessor)
                    continue
                try:
                    interface[key] = round(float(call()), 3)
                except Exception as error:                 # pragma: no cover - unrun
                    interface[key] = None
                    missing.append(f"{accessor} ({error})")
            report["interface"] = {"partners": partners, **interface,
                                   "accessors_missing": missing}
        else:
            report["interface"] = {
                "partners": None,
                "why": "no `partners` given, so no interface was analysed. Rosetta's "
                       "interface analysis works over a jump between CHAINS; two lobes of "
                       "one chain are a selection and not a jump, so an intra-chain hinge "
                       "interface cannot be asked of it. The buried-polar count in this "
                       "reply is computed from the coordinates instead, and `interface` on "
                       "the tool is how you ask for it.",
            }
        report["note"] = ("PyRosetta has never been installed in this project, so this code "
                          "path has never been exercised. Check any number here against a "
                          "second route before reporting it.")
        return report
    except Exception as error:                             # pragma: no cover - unrun
        return {"available": True, "ran": False,
                "why": f"PyRosetta is installed but this failed: {type(error).__name__}: "
                       f"{error}. This code path has never been run against a real "
                       f"PyRosetta, so the fault may be in it rather than in your install."}


if __name__ == "__main__":
    raise SystemExit(main())
