"""A relax and a single-point energy, through the sibling `simulations` repository.

OpenMM does not live in proteinCAD. A dedicated repository next to this one,
`simulations`, owns it: its own interpreter, its own calibration of what counts as
a good minimisation, its own record of what has run. This module is the whole of
proteinCAD's side of that: it hands a structure to `python3 -m assay`, reads back
the one JSON document the `--json -` flag prints, and says what came back.

    PROTEINCAD_ASSAY   the folder of that repository. Default: a folder named
                       `simulations` next to this repository's folder.

Standard library only. Nothing here imports OpenMM, and nothing here makes up a
number: when the repository is missing, or a run cannot run, or it is stopped at its
time limit, the answer is an `AssayError` that says which. A relax that did not
happen is never a zero, and a structure that was not relaxed is never returned as
if it were.

**What it is, so nobody reads more into it:** AMBER14 with GBn2 implicit water,
minimised on the CPU, with the heavy atoms optionally held near where they were.
Not Rosetta, and not in Rosetta's energy units; not a binding energy; not a free
energy. Two energies are comparable only as a difference, under the same settings,
code and OpenMM version (`comparable_when` in the reply says so). Ions and
ligands are always dropped in implicit water, so a metal-site design is scored
apo. Only deposited crystal structures have been run through it.

**The time rule.** This machine is a laptop, and a run that takes hours heats it up
and starves it of memory. So a run is estimated before it starts (`estimate`), and
one that would take more than `REQUEST_OVER_SECONDS` is not started by the tool on
its own: `agent_tools` turns it into a request the person accepts or rejects. Either
way a run has a wall-clock limit, and a run still going at the limit is stopped and
reported as stopped. Nothing is ever sent to AWS from here.

Driven by `agent_tools.relax_structure` and `agent_tools.structure_energy`, and checked
by `tools/check_assay_bridge.py`.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ASSAY_ENV = "PROTEINCAD_ASSAY"

# assay/contract.py's FORMAT. A caller in another repository parses it, and the
# contract's own docstring says that renaming a key raises the number. A number this
# code does not know is refused, not guessed at.
CONTRACT_FORMAT = 1

PROTOCOLS = {"relax": "openmm.minimize", "energy": "openmm.energy"}
RESTRAIN = ("none", "ca", "backbone", "heavy")

# Fixed, and not Bob's to choose: they are the only combination that has been run.
# charmm36, amber99, vacuum, explicit water, the GPU and a remote box have never
# produced an energy here (simulations/docs/status.md).
FIXED_SETTINGS = {"platform": "CPU", "water": "implicit", "forcefield": "amber14",
                  "hydrogens": "rebuild"}

# ----------------------------------------------------------------- the time rule

REQUEST_OVER_SECONDS = 600          # the owner's rule: over ten minutes, ask
DEFAULT_LIMIT_MINUTES = 10          # what a run that needs no request may take
CEILING_MINUTES = 60                # the most a request can grant, on this machine

# What was measured (simulations, 20 Dec 2026, this MacBook Air, CPU, six deposited
# structures from 642 to 2,201 atoms with hydrogens): a heavy-restrained relax took
# up to 0.021 s per atom, an unrestrained one up to 0.058 s per atom (1UBQ, 71.5 s
# for 1,231 atoms), and a single-point energy up to 0.0019 s per atom. The estimate
# uses more than the worst of each, because how long a minimisation takes depends on
# how far it has to go and that is not known before it starts.
SECONDS_PER_ATOM = {"relax": 0.08, "energy": 0.005}
MEASURED_UP_TO_ATOMS = 2201
# Atoms with hydrogens per heavy atom: crambin 642/327, ubiquitin 1231/602.
ATOMS_PER_HEAVY = 2.05

ESTIMATE_BASIS = (
    "From the atom count alone. Measured on this laptop for structures up to "
    f"{MEASURED_UP_TO_ATOMS:,} atoms (a relax took at most 100 s there); beyond that the "
    "time is extrapolated, and assumed to grow faster than the atom count, because the "
    "implicit-solvent forces are summed over every pair of atoms. A guess, not a promise.")

# Run-to-run state that must not be shared: one run at a time from this process. Two
# at once would double the heat the time rule exists to limit.
_ONE_AT_A_TIME = threading.Lock()


class AssayError(Exception):
    """The relax or the energy did not happen, and this says why in a sentence."""


# ------------------------------------------------------------------ the repository


def location() -> Path:
    """Where the repository is expected: the env var, else `../simulations`."""
    given = os.environ.get(ASSAY_ENV, "").strip()
    if given:
        return Path(given).expanduser()
    return Path(__file__).resolve().parents[2] / "simulations"


def ready() -> str:
    """"" when the repository is there; otherwise the reason, with the way out."""
    where = location()
    if not (where / "assay" / "__main__.py").is_file():
        return ("relax and energy are computed by OpenMM in the sibling `simulations` "
                "repository, and it was not found where proteinCAD looks for it (a folder "
                f"named `simulations` next to this one, or the folder named in {ASSAY_ENV}). "
                "Nothing is substituted: without it there is no relax and no energy, and no "
                "estimate of either.")
    return ""


# ---------------------------------------------------------------------- estimating


def count_atoms(text: str) -> tuple[int, int]:
    """(heavy atoms, atoms with hydrogens) of the first model's polymer.

    ATOM records only, so waters, ions and ligands (all dropped by the run) are not
    counted; the first alternate location of an atom only; hydrogens in the file are
    not counted, because the run rebuilds them and that is the number it simulates.
    """
    heavy = 0
    for line in str(text).splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith("ATOM  ") or len(line) < 54:
            continue
        if line[16] not in " A1":
            continue
        element = line[76:78].strip().upper() if len(line) >= 78 else ""
        if not element:
            name = line[12:16].strip().upper()
            element = name[1:2] if name[:1].isdigit() else name[:1]
        if element in ("H", "D"):
            continue
        heavy += 1
    return heavy, int(round(heavy * ATOMS_PER_HEAVY))


def estimate(text: str, kind: str) -> dict:
    """How long a run of this structure is expected to take, and on what basis.

    Raises AssayError for a file with no polymer atoms: nothing can be said about it.
    """
    if kind not in SECONDS_PER_ATOM:
        raise AssayError(f"no such kind of run: {kind!r}")
    heavy, atoms = count_atoms(text)
    if not heavy:
        raise AssayError(
            "that file has no polymer atoms (no ATOM records), so there is nothing to relax "
            "or to score. Waters, ions and ligands alone are dropped by the run.")
    per_atom = SECONDS_PER_ATOM[kind]
    seconds = per_atom * atoms
    measured = atoms <= MEASURED_UP_TO_ATOMS
    if not measured:
        seconds *= atoms / MEASURED_UP_TO_ATOMS
    return {"atoms": atoms, "heavy_atoms": heavy, "seconds": round(seconds, 1),
            "minutes": round(seconds / 60.0, 1), "measured": measured,
            "request_over_minutes": REQUEST_OVER_SECONDS // 60, "basis": ESTIMATE_BASIS}


def needs_request(found: dict) -> bool:
    """Is this run expected to take longer than the person has said they will allow unasked?"""
    return found["seconds"] > REQUEST_OVER_SECONDS


# ------------------------------------------------------------------------ running


def _scrub(text: str, *places: tuple[str, str]) -> str:
    """A message without this computer's folders in it."""
    out = str(text)
    for path, label in places:
        if path:
            out = out.replace(path, label)
    return re.sub(r"/(?:Users|home)/[^/\s]+", "<home>", out)


def _stop(process: subprocess.Popen) -> None:
    """Stop the run and everything it started, politely first.

    SIGINT is what assay turns into "cancelled" in its record, so the run is not left
    looking as if it were still going; SIGTERM and SIGKILL follow for a child that is
    not listening. The whole process group, because the engine is a grandchild.
    """
    if os.name != "posix":
        process.kill()
        return
    for sent, wait in ((signal.SIGINT, 15), (signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(os.getpgid(process.pid), sent)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _invoke(argv: list[str], where: Path, limit_seconds: float) -> tuple[int, str, str]:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("PYTHON")}
    try:
        process = subprocess.Popen(
            argv, cwd=str(where), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=environment, start_new_session=(os.name == "posix"))
    except OSError as error:
        raise AssayError(f"could not start the simulations repository's `assay`: "
                         f"{_scrub(error, (str(where), '<simulations>'))}") from error
    try:
        out, err = process.communicate(timeout=limit_seconds)
    except subprocess.TimeoutExpired:
        _stop(process)
        try:
            process.communicate(timeout=10)
        except Exception:
            pass
        minutes = limit_seconds / 60.0
        raise AssayError(
            f"stopped after {minutes:g} minutes: that is the time limit set for this run, "
            "and it had not finished. Nothing was relaxed and no energy was measured. A "
            "bigger limit (up to "
            f"{CEILING_MINUTES} minutes) is a request the person has to accept, and a "
            "structure this size may not suit a laptop at all.") from None
    return process.returncode, out, err


def _structure_of(run: dict) -> str:
    """The text of the file the run wrote, read from inside the run's own folder."""
    path, folder = run.get("structure"), run.get("directory")
    if not path or not folder:
        raise AssayError("the run finished but named no structure file, so there is no "
                         "relaxed structure to hand back.")
    path, folder = Path(path).resolve(), Path(folder).resolve()
    if folder not in path.parents:
        raise AssayError("the run named a structure outside its own folder; it was not read.")
    try:
        if path.stat().st_size > 64 * 1024 * 1024:
            raise AssayError("the structure the run wrote is larger than 64 MB; it was not read.")
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise AssayError(f"the run finished but its structure could not be read: "
                         f"{_scrub(error, (str(folder), '<run>'))}") from error


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "structure").rsplit(".", 1)[0]).strip("._")
    return (stem or "structure")[:48]


def _run(kind: str, text: str, name: str, settings: dict, limit_minutes: float) -> dict:
    problem = ready()
    if problem:
        raise AssayError(problem)
    found = estimate(text, kind)          # also refuses a file with nothing to run
    where = location()
    limit = max(1.0, min(float(limit_minutes), CEILING_MINUTES)) * 60.0
    with _ONE_AT_A_TIME, tempfile.TemporaryDirectory(prefix="proteincad-assay-") as scratch:
        source = Path(scratch) / f"{_safe_stem(name)}.pdb"
        source.write_text(str(text), encoding="utf-8")
        argv = [sys.executable, "-m", "assay", "run", "-s", str(source),
                "-p", PROTOCOLS[kind], "--json", "-"]
        for key, value in {**FIXED_SETTINGS, **settings}.items():
            argv += ["--set", f"{key}={value}"]
        code, out, err = _invoke(argv, where, limit)
        places = ((str(where), "<simulations>"), (scratch, "<input>"))
        try:
            document = json.loads(out) if out.strip() else None
        except ValueError:
            document = None
        tail = _scrub(err.strip()[-600:], *places)
        if code == 2 or document is None:
            raise AssayError(
                ("assay refused the run before starting it: " if code == 2 else
                 f"assay did not answer in JSON (exit {code}): ") + (tail or "no message"))
        if not isinstance(document, dict) or document.get("format") != CONTRACT_FORMAT:
            raise AssayError(
                f"the simulations repository answered in contract format "
                f"{document.get('format') if isinstance(document, dict) else '?'}, and this "
                f"version of proteinCAD reads format {CONTRACT_FORMAT}: update one of them, "
                "and note that nothing was read from this run.")
        runs = document.get("runs") or []
        if len(runs) != 1 or not isinstance(runs[0], dict):
            raise AssayError(f"expected one run and got {len(runs)}; nothing was read.")
        run = runs[0]
        if not run.get("ran"):
            raise AssayError(
                "the run could not run: "
                + _scrub(run.get("error") or tail or f"status {run.get('status')}", *places))
        return _reply(kind, run, found, _structure_of(run), limit / 60.0)


def _findings(items) -> list[str]:
    """The run's findings as sentences: `level: text`.

    The contract gives each as {"level", "text"}; a bare string is kept as it is, and
    anything else is dropped rather than guessed at. Levels are `check` (something to
    read before trusting the number: ions dropped, a restraint held) and `note`. Found
    on 21 Dec 2026, when a real run crashed a check that had been written against a
    stand-in whose findings were strings.
    """
    out = []
    for item in items or ():
        if isinstance(item, dict):
            text = _scrub(str(item.get("text") or "").strip())
            if text:
                out.append(f"{item.get('level') or 'note'}: {text}")
        elif isinstance(item, str) and item.strip():
            out.append(_scrub(item.strip()))
    return out


def _reply(kind: str, run: dict, found: dict, pdb: str, limit_minutes: float) -> dict:
    verdict = run.get("verdict") or {}
    energy = run.get("energy") or {}
    code_rev = str(run.get("code_rev") or "")
    out = {
        "ran": True,
        "protocol": run.get("protocol"),
        "judged": run.get("state"),
        "verdict": {"failed": verdict.get("failed") or [], "missing": verdict.get("missing") or [],
                    "note": verdict.get("note") or "",
                    "checks": [{key: row.get(key) for key in ("metric", "op", "limit", "value", "ok")}
                               for row in (verdict.get("checks") or [])]},
        "energy": {"terms": energy.get("terms") or {},
                   "restraint": energy.get("restraint"),
                   "comparable_when": energy.get("comparable_when") or ""},
        "metrics": run.get("metrics") or {},
        "settings": run.get("settings") or {},
        "findings": _findings(run.get("findings")),
        "engine": {"version": run.get("engine_version"), "platform": run.get("platform"),
                   "precision": run.get("precision"),
                   "force_field_files": run.get("force_field_files") or [],
                   "code_rev": code_rev},
        "seconds": run.get("seconds"),
        "estimated_seconds": found["seconds"],
        "atoms": found["atoms"],
        "limit_minutes": round(limit_minutes, 1),
        "run": run.get("run"),
        "pdb": pdb,
    }
    if code_rev.endswith("+dirty"):
        out["warning"] = ("the simulations checkout had uncommitted changes when this ran, so "
                          "the result cannot be traced to a commit.")
    return out


def relax(text: str, name: str, *, restrain: str = "heavy", seed: int = 1,
          limit_minutes: float = DEFAULT_LIMIT_MINUTES) -> dict:
    """Minimise a structure. The reply carries the relaxed file's text under `pdb`."""
    if restrain not in RESTRAIN:
        raise AssayError(f"`restrain` is one of {', '.join(RESTRAIN)}, not {restrain!r}.")
    return _run("relax", text, name, {"restrain": restrain, "seed": int(seed)}, limit_minutes)


def energy(text: str, name: str, *, seed: int = 1,
           limit_minutes: float = DEFAULT_LIMIT_MINUTES) -> dict:
    """The energy of a structure as it stands, after hydrogens are placed. `pdb` is the file scored."""
    return _run("energy", text, name, {"seed": int(seed)}, limit_minutes)
