"""Rosetta FastDesign on a plain CPU: redesign chosen side chains, hold the rest still.

PyRosetta's `FastDesign` is `FastRelax` with a design-enabled packer: repeated
rounds of rotamer packing and gradient minimisation over ref2015, where the
packer may change which amino acid sits at a position. This module is the whole
of proteinCAD's side of it. It takes PDB text, a set of positions to design, a
set to repack without changing identity and a set to leave alone entirely, and
returns a JSON-able record of what changed and what it cost.

**It runs on the CPU.** There is no GPU path and none is needed: ref2015 is a
pairwise-decomposable energy and the packer is a simulated-annealing search over
rotamers, so a laptop is the normal place to run it. It cannot run in a browser
-- PyRosetta is a 1.5 GB compiled extension module -- so this is the Python
server's, and nothing in the hosted static site can reach it.

**What it is not.** ref2015 is a score, in Rosetta Energy Units, not a free
energy and not a binding energy. A lower total score after design is not
evidence that the design folds, binds, or is better than what was there: it is
evidence that the packer found a lower-scoring arrangement of the rotamers it
was allowed to try. Nothing here has been checked against a structure
prediction, a measurement, or anybody else's protocol.

**The licence.** PyRosetta is free for academic and non-profit use and
non-commercial. `python3 -m proteincad.landscape setup-rosetta` prints that and
installs it; `docs/noncommercial.md` is the register. This module never installs
anything and refuses, by name, when the library is absent.

**The time rule** (the owner's, from docs/relax.md, and the same shape here): a
laptop run is estimated from the structure before it starts, and a run estimated
over fifteen minutes stops and asks. `estimate()` needs no PyRosetta, so the
estimate is available on a machine that could not run the job at all.

**Which interpreter.** PyRosetta is a compiled extension and does not exist for
every Python; this repository's own is 3.14 and has no wheel. So the design may
run in another interpreter: `PROTEINCAD_ROSETTA_PYTHON` names it, and
`fastdesign_isolated` sends the job to it. Nothing is installed from here and
nothing is stood in for: with no such interpreter the answer is the refusal.

The one-sided "metastable lid" shape this was written for: a rigid,
pre-organized binder whose residues go in `fixed` and whose backbone is held by
`coordinate_constrain`, and a marginally stable mobile segment whose residues go
in `designable`. Only the closed state is designed. Nothing here says anything
about the open state -- a second state has to be sampled, not assumed
(docs/conformational-shift.md).

Checked by `tools/check_rosetta_design.py`; what has actually run is in
`docs/rosetta-fastdesign.md`.
"""

from __future__ import annotations

import datetime
import json
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .landscape import ROSETTA_LICENCE, pyrosetta_ready

# ------------------------------------------------------------------- what we ask for

# The flags the rest of this package initialises PyRosetta with (proteincad/stereo.py
# and the landscape backend), so a pose built here and a pose built there are the same
# pose. `-ex1 -ex2` widen the rotamer library at chi1 and chi2: standard for design,
# and the reason a designed side chain is packed well rather than merely placed.
#
# They are NOT applied everywhere, and this is worth knowing before reading a surface
# design: Rosetta's `extrachi_cutoff` defaults to 18, so the extra rotamers are built
# only at positions with 18 or more neighbours -- buried ones. A designed lid residue
# on the surface gets the plain rotamer set. `-extrachi_cutoff 0` would widen it
# everywhere and would make the timings below wrong, so it is not set here.
INIT_FLAGS = ("-mute all -ignore_unrecognized_res -ignore_zero_occupancy false "
              "-detect_disulf false -ex1 -ex2")

SCORE_FUNCTION = "ref2015"

# FastDesign's own relax script, `MonomerDesign2019.txt` from this build's database,
# with one thing changed: every `coord_cst_weight` is 1.0 instead of ramping
# 1.0 -> 0.5 -> 0.0 -> 0.0.
#
# Why this file exists. Rosetta's script ramps coordinate constraints OUT, so the last
# two of each cycle's four stages -- including the full-`fa_rep` repack and minimise
# that decides the coordinates that come back -- run with no coordinate constraint at
# all. For a relax that is the point: the constraints keep the structure near its start
# early and then let it settle. For `coordinate_constrain` here it is the opposite of
# what was asked for, and a `constraint_weight` the caller sets would be a weight that
# is zero when it matters. So a run with constraints uses these lines, and the
# `ramp_constraints` option asks for Rosetta's own ramping script instead.
#
# Everything else is verbatim: the same four fa_rep stages, the same minimiser
# tolerances, the same `accept_to_best`. The `repeat` count is written in literally
# rather than left as `%%nrepeats%%`, so nothing has to substitute it.
CONSTANT_CONSTRAINT_SCRIPT = (
    "coord_cst_weight 1.0", "scale:fa_rep 0.059", "repack", "scale:fa_rep 0.092", "min 0.01",
    "coord_cst_weight 1.0", "scale:fa_rep 0.280", "repack", "scale:fa_rep 0.323", "min 0.01",
    "coord_cst_weight 1.0", "scale:fa_rep 0.568", "repack", "scale:fa_rep 0.633", "min 0.01",
    "coord_cst_weight 1.0", "scale:fa_rep 1", "repack", "min 0.00001", "accept_to_best",
)
ROSETTA_RAMP = "MonomerDesign2019 (Rosetta's own, which ramps coordinate constraints to 0)"

# Rosetta's own canonical set, less cysteine. Design to cysteine invites a disulfide
# nobody asked for or a free thiol that oxidises, and most published protocols exclude
# it. It is NOT excluded by default here: the default is Rosetta's own 20, because a
# silently different default is worse than a documented one. Pass this as `allowed_aas`
# to exclude it.
NO_CYSTEINE = "ADEFGHIKLMNPQRSTVWY"
CANONICAL = "ACDEFGHIKLMNPQRSTVWY"

WATERS = ("HOH", "WAT", "DOD", "H2O", "TIP", "SOL", "MTO")

# Rosetta's own neighbour graph: C-beta to C-beta (C-alpha for glycine) within 10 A.
# `extrachi_cutoff` defaults to 18 neighbours, and `-ex1 -ex2` build their extra
# rotamers only at positions above it, which is why a buried designable position
# costs several times a surface one. See `buried_positions`.
NEIGHBOUR_CUTOFF = 10.0
EXTRA_CHI_CUTOFF = 18

# ----------------------------------------------------------------- the time rule

# FIFTEEN minutes, not the ten `docs/relax.md` and `assay_bridge.py` use. The owner
# chose that number for FastDesign on 26 December 2026, and the reason is in the
# measurements: this estimate sits 1.00x to 3.9x ABOVE every run it was fitted to, so
# the ten-minute line was stopping runs that take three. Designing all 76 positions of
# ubiquitin is estimated at 19.2 minutes and took 8 -- still a request at 15, which is
# the one the owner wants asked. At ten minutes a 32-position design (5.2 estimated,
# 2.5 measured) was close enough to the line that widening a lid by a few positions
# crossed it. The line is the laptop's, not a budget's: fifteen minutes is what the
# owner is willing to lose to a run nobody watched, and an `accept_long` run may still
# take the hour below.
REQUEST_OVER_SECONDS = 900          # over fifteen minutes, stop and ask (owner, 26 Dec 2026)
CEILING_MINUTES = 60                # the most an `accept_long` run may take
DEFAULT_LIMIT_MINUTES = 15

# MEASURED, not guessed: 18 timed FastDesign runs on 26 Dec 2026, on this MacBook Air
# (Apple M4, single-threaded Rosetta build), PyRosetta 2026.51+release.0bb7e2a08c,
# Python 3.11, on 1UBQ (76 residues), 1CRN (46) and 1CLL (144 + 4 calcium ions + an
# ethanol). Every run, its wall time and the ratio this model gives for it are in
# `docs/rosetta-fastdesign.md` -- read that table before trusting a number from here.
#
# What the runs actually showed, which is not what the first guess here assumed:
#
#   * The designable count dominates, superlinearly. 4, 8, 16, 32 and 76 designable
#     surface positions on ubiquitin cost 12.5, 42, 70.5, 147 and 479 seconds: 3.1 s
#     per position at the low end and 6.3 at the top, because the packer's
#     rotamer-pair table grows with the square of the positions it may change.
#   * WHERE those positions are matters more than how many. Six surface positions on
#     ubiquitin cost 28 s; the same six plus four buried core positions (23, 26, 30,
#     56) cost 190 and 200 s in two runs. Rosetta's `extrachi_cutoff` is the reason --
#     `-ex1 -ex2` build their extra rotamers only above 18 neighbours -- and it is
#     computable from the coordinates alone, so the estimate counts buried designable
#     positions separately (`buried_positions`). The per-buried-position cost is set
#     from that pair of runs, which is the worst case seen: designing all 76 positions
#     (16 of them buried) cost 479 s, far less than 16 x that figure, and why the two
#     differ this much is not understood here.
#   * The size of the protein barely matters at a fixed designable count. 1CLL, at
#     144 residues, took 33 s for 8 designable positions where ubiquitin's 76 took 42
#     and crambin's 46 took 52. So there is NO per-residue-of-the-pose term here. What
#     the first version of this file assumed was wrong.
#   * How strained the input is matters, and cannot be known before the run. Crambin
#     scores +873 REU before design (its three disulfides are read as free cysteines
#     under `-detect_disulf false`) and cost more than a protein twice its size. The
#     estimate is pushed up to cover it, which is why it over-estimates a clean input.
#   * Backbone minimisation is worth having a term for: the same 16-position design
#     took 70.5 s with it and 31.5 s without.
#   * Cycles cost more than their count. One cycle of a 16-position design took 70.5 s
#     and three took 383 -- 5.4x, not 3x, because the first cycle starts from deposited
#     coordinates and the ones after it do not. `cycle_units` is the measured 2n-1.
#
#   * The same configuration run twice is not the same wall time. 16 positions, one
#     cycle, same seed: 70.5 s and 87.1 s in two runs, 1.23x apart. So no estimate of
#     this is worth a second decimal place.
#
#   fixed                     pose construction, two scorings and the dump, once
#   per_designable            seconds per designable position per cycle unit
#   per_buried_designable     and this much again for each one Rosetta reads as buried
#   per_designable_squared    per (designable^2 / 100): the rotamer-pair table
#   per_moving_designable     per (movable x designable / 100): the minimiser
SECONDS = {
    "fixed": 2.0,
    "per_designable": 4.0,
    "per_buried_designable": 35.0,
    "per_designable_squared": 3.0,
    "per_moving_designable": 2.0,
}
# The estimate sits ABOVE every one of the 18 measured wall times, by 1.00x at the
# tightest and 3.9x at the loosest. That asymmetry is the owner's rule in docs/relax.md
# working as intended -- over-estimating a cheap run only means being asked about a job
# that would have been quick, while under-estimating one means a laptop busy for an
# hour it was not asked for. (The OpenMM bridge's estimate sits 2 to 14x above.)
MEASURED_UP_TO_RESIDUES = 149          # 1CLL's pose, the largest run
MEASURED_UP_TO_DESIGNABLE = 76         # all of ubiquitin, the most designed at once
MEASURED_ON = ("1UBQ (76 residues), 1CRN (46) and 1CLL (144 + 4 Ca + ethanol), on a "
               "MacBook Air (Apple M4, 10 cores, single-threaded Rosetta), 26 Dec 2026, "
               "PyRosetta 2026.51+release.0bb7e2a08c")

ESTIMATE_BASIS = (
    "From the designable count, how many of those are buried, the movable count and the "
    "cycles -- not the atom count, and not the size of the protein, which 18 measured "
    f"runs showed barely matters at a fixed designable count ({MEASURED_ON}). Past "
    f"{MEASURED_UP_TO_DESIGNABLE} designable positions or {MEASURED_UP_TO_RESIDUES} "
    "residues it is an extrapolation and is scaled up. It sits above every run that was "
    "measured, by 1.00x at the tightest and 3.9x at the loosest, on purpose: it cannot "
    "know how strained the input is, and how far the minimiser has to go is most of the "
    "cost. The same run twice differed by 1.23x, so no digit after the first means much. "
    "A guess made to be safe rather than accurate, not a promise, and it says nothing "
    "about any machine but the one it was measured on.")

COMPARABLE_WHEN = (
    "Two of these numbers compare only when the score function, the PyRosetta version, "
    f"the flags ({INIT_FLAGS}), the cycle count and the designable/fixed sets all agree, "
    "and then only as a difference. ref2015 is in Rosetta Energy Units; it is not a free "
    "energy, not a binding energy, and a lower score is not a better protein.")

NOT_INSTALLED = (
    "Rosetta FastDesign needs PyRosetta, which is not installed here. It is a free "
    "download for academic and non-profit use (about 1.5 GB, no account) and the install "
    "is one command: `python3 -m proteincad.landscape setup-rosetta`. That is an install "
    "on somebody's machine and an acceptance of a non-commercial licence ("
    + ROSETTA_LICENCE + "), so it is a thing to ask the person for rather than to work "
    "around. Nothing is substituted while it is absent: there is no design, and no "
    "sequence is returned.")

# One run at a time from a process: two packers at once double the heat the time rule
# exists to limit, and the wall times this module reports would stop meaning anything.
_ONE_AT_A_TIME = threading.Lock()


class DesignError(Exception):
    """The design did not happen, and this says why in a sentence."""


def ready() -> tuple[bool, str]:
    """Can FastDesign run in THIS interpreter, and if not, what to do about it.

    Asks `landscape.pyrosetta_ready` rather than writing a third import test, for
    the reason that function exists: two callers must not come to different
    answers about whether the library is usable.
    """
    return pyrosetta_ready(NOT_INSTALLED)


# ------------------------------------------------------- which Python runs it
#
# PyRosetta is a compiled extension built per Python version, and this repository's
# own interpreter is 3.14, for which there is no wheel. The library therefore lives
# in a second interpreter on this machine, and the design is sent to it:
#
#     PROTEINCAD_ROSETTA_PYTHON   the python that has PyRosetta in it
#
# With the variable unset, the child is `sys.executable` -- the behaviour before this
# existed, and the right one when proteinCAD itself runs under a 3.11 that has the
# library. The probe below asks `importlib.util.find_spec`, which looks the package up
# without importing 1.5 GB of it, so it costs a process start and not ten seconds.
ROSETTA_PYTHON_ENV = "PROTEINCAD_ROSETTA_PYTHON"

_PROBE = ("import importlib.util as u, sys;"
          "sys.exit(0 if u.find_spec('pyrosetta') else 3)")
_PROBE_SECONDS = 30
_PROBED: dict[str, tuple[bool, str]] = {}


def interpreter() -> str:
    """The Python the design runs in: the one named in the environment, else this one."""
    return os.environ.get(ROSETTA_PYTHON_ENV, "").strip() or sys.executable


def _named_interpreter_ready(path: str) -> tuple[bool, str]:
    """Does the interpreter named in the environment have PyRosetta? (cached)"""
    found = _PROBED.get(path)
    if found is not None:
        return found
    try:
        done = subprocess.run([path, "-c", _PROBE], capture_output=True, text=True,
                              timeout=_PROBE_SECONDS)
        answer = ((True, "") if done.returncode == 0 else
                  (False, f"{ROSETTA_PYTHON_ENV} names `{path}`, which starts but has no "
                          "PyRosetta in it. " + NOT_INSTALLED))
    except (OSError, subprocess.SubprocessError) as error:
        answer = (False, f"{ROSETTA_PYTHON_ENV} names `{path}`, which could not be run "
                         f"({type(error).__name__}). Point it at the interpreter that has "
                         "PyRosetta, or unset it to use this one. " + NOT_INSTALLED)
    _PROBED[path] = answer
    return answer


def available() -> tuple[bool, str]:
    """Can a design run from here AT ALL -- this interpreter or the named one.

    `ready()` answers for this process, which is what `fastdesign` needs because it
    imports PyRosetta itself. This answers for `fastdesign_isolated`, which does not:
    it starts `interpreter()`. A caller that only ever goes through the child -- the
    agent tool does -- asks this one.
    """
    path = interpreter()
    if path == sys.executable:
        return ready()
    return _named_interpreter_ready(path)


# ------------------------------------------------------------------ reading the PDB
#
# Standard library only, and deliberately not Rosetta: the estimate and the refusals
# have to work on a machine with no PyRosetta, and `findings` has to be able to say
# what Rosetta dropped, which means counting it before Rosetta sees it.

_POSITION = re.compile(r"^\s*(?:(?P<chain>[A-Za-z0-9])[:_ ]?)??"
                       r"(?P<first>-?\d+)(?P<icode>[A-Za-z])?"
                       r"(?:\s*-\s*(?P<last>-?\d+))?\s*$")


def residues_in(text: str) -> list[dict]:
    """Every residue of the first model, in file order, as plain dicts.

    One entry per (chain, residue number, insertion code), with the first
    alternate location's atoms only -- which is what Rosetta reads by default and
    therefore what the counts here have to describe.
    """
    seen: dict[tuple, dict] = {}
    order: list[dict] = []
    for line in str(text).splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith(("ATOM  ", "HETATM")) or len(line) < 54:
            continue
        if line[16] not in " A1":                       # one altloc only
            continue
        key = (line[21], line[22:26].strip(), line[26].strip())
        entry = seen.get(key)
        if entry is None:
            entry = {
                "chain": line[21],
                "number": _int_or_none(line[22:26]),
                "icode": line[26].strip(),
                "name": line[17:20].strip().upper(),
                "hetero": line.startswith("HETATM"),
                "atoms": 0,
                "heavy": 0,
            }
            seen[key] = entry
            order.append(entry)
        entry["atoms"] += 1
        element = line[76:78].strip().upper() if len(line) >= 78 else ""
        if not element:
            atom = line[12:16].strip().upper()
            element = atom[1:2] if atom[:1].isdigit() else atom[:1]
        if element not in ("H", "D"):
            entry["heavy"] += 1
    return order


def centres(text: str) -> dict:
    """(chain, number, icode) -> the residue's C-beta, or C-alpha where it has none.

    Rosetta counts a residue's neighbours between exactly these points, so this is
    the geometry its `extrachi_cutoff` is measured in -- see `buried_positions`.
    """
    beta: dict = {}
    alpha: dict = {}
    for line in str(text).splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith("ATOM  ") or len(line) < 54 or line[16] not in " A1":
            continue
        name = line[12:16].strip()
        if name not in ("CA", "CB"):
            continue
        key = (line[21], _int_or_none(line[22:26]), line[26].strip())
        point = (float(line[30:38]), float(line[38:46]), float(line[46:54]))
        (beta if name == "CB" else alpha)[key] = point
    return {**alpha, **beta}


def buried_positions(text: str, positions) -> list:
    """Which of `positions` Rosetta will treat as buried, and why that costs time.

    `-ex1 -ex2` build extra rotamers only at positions with at least
    `extrachi_cutoff` neighbours, which defaults to 18 -- so a buried designable
    position gets a much larger rotamer set than a surface one, and the packer pays
    for it. Measured: six surface positions on ubiquitin cost 28 s and the same six
    plus four core positions cost far more, which is why the estimate counts these
    separately rather than counting positions.

    Plain arithmetic on the coordinates: no PyRosetta, because the estimate has to
    work on a machine that cannot run the design.
    """
    points = centres(text)
    out = []
    for position in positions:
        own = points.get(tuple(position))
        if own is None:
            continue
        near = 0
        for key, point in points.items():
            if key == tuple(position):
                continue
            if ((own[0] - point[0]) ** 2 + (own[1] - point[1]) ** 2
                    + (own[2] - point[2]) ** 2) <= NEIGHBOUR_CUTOFF * NEIGHBOUR_CUTOFF:
                near += 1
        if near >= EXTRA_CHI_CUTOFF:
            out.append(position)
    return out


def _int_or_none(field: str):
    try:
        return int(field)
    except ValueError:
        return None


def _is_water(entry: dict) -> bool:
    return entry["name"] in WATERS


def _models(text: str) -> int:
    return max(1, len(re.findall(r"^MODEL", str(text), re.MULTILINE)))


def parse_positions(spec, default_chain: str = "") -> list[tuple[str, int, str]]:
    """`"A:12"`, `"A12"`, `"12"`, `"A:10-20"`, `"A:*"`, `12`, or a list of those.

    Returns (chain, residue number, insertion code) triples in the order given,
    without duplicates. A bare number takes `default_chain`. `A:*` is the whole of
    chain A and is expanded by the caller, which is the only place that knows which
    residues the file holds, so it comes back here as the sentinel number `None`
    wrapped by `_expand`.
    """
    if spec is None:
        return []
    if isinstance(spec, (str, int)):
        spec = [spec]
    out: list[tuple[str, int, str]] = []
    for item in spec:
        if isinstance(item, (list, tuple)) and len(item) in (2, 3):
            chain, number = str(item[0]), int(item[1])
            icode = str(item[2]).strip() if len(item) == 3 else ""
            _add(out, (chain, number, icode))
            continue
        token = str(item).strip()
        if not token:
            continue
        wildcard = re.match(r"^\s*([A-Za-z0-9])\s*[:_ ]?\s*\*\s*$", token)
        if wildcard:
            _add(out, (wildcard.group(1), None, "*"))
            continue
        found = _POSITION.match(token)
        if not found:
            raise DesignError(
                f"{token!r} is not a residue position. Write them as `A:45`, `A45`, `45` "
                "(then `chain` says which chain), a range `A:40-48`, or `A:*` for a whole "
                "chain. Rosetta's own pose numbering is not accepted here on purpose: it "
                "changes when a ligand is dropped, and the PDB numbering does not.")
        chain = found.group("chain") or default_chain
        icode = (found.group("icode") or "").strip()
        first = int(found.group("first"))
        last = found.group("last")
        if last is None:
            _add(out, (chain, first, icode))
            continue
        if icode:
            raise DesignError(f"{token!r}: a range cannot carry an insertion code.")
        stop = int(last)
        if stop < first:
            raise DesignError(f"{token!r}: that range runs backwards.")
        if stop - first > 5000:
            raise DesignError(f"{token!r}: that range is longer than any chain.")
        for number in range(first, stop + 1):
            _add(out, (chain, number, ""))
    return out


def _add(out: list, item: tuple) -> None:
    if item not in out:
        out.append(item)


def _expand(positions: list[tuple], polymer: list[dict]) -> list[tuple[str, int, str]]:
    """Turn every `A:*` into that chain's actual residues, keeping the order."""
    out: list[tuple[str, int, str]] = []
    for chain, number, icode in positions:
        if icode == "*" and number is None:
            for entry in polymer:
                if entry["chain"] == chain:
                    _add(out, (chain, entry["number"], entry["icode"]))
        else:
            _add(out, (chain, number, icode))
    return out


def _label(position: tuple) -> str:
    chain, number, icode = position
    return f"{chain}:{number}{icode}" if chain.strip() else f"{number}{icode}"


# ------------------------------------------------------------------------ estimating


def cycle_units(cycles: int) -> int:
    """Cycles, weighted the way they were measured to cost: 2n-1.

    One cycle of a 16-position ubiquitin design took 70.5 s and three took 382.7 --
    5.4x for 3x the cycles. The first cycle starts from deposited coordinates and has
    little to fix; the ones after it start from a structure the minimiser has already
    pulled on, and the packer has more to undo. 2n-1 (1, 3, 5, 7) is that measurement
    rounded to something explicable, from ONE pair of runs.
    """
    return max(1, 2 * int(cycles) - 1)


def plan(pdb_text: str, *, designable=None, repack_only=None, fixed=None,
         chain: str = "", cycles: int = 1, minimize_backbone: bool = True) -> dict:
    """Who is designed, who is repacked, who is held, and how long that should take.

    No PyRosetta. This is the part that must answer on a machine that cannot run the
    job, because refusing a run nobody could have started is better than starting one.
    """
    if cycles < 1 or cycles > 10:
        raise DesignError(f"cycles is {cycles}: FastDesign takes 1 to 10 here. Each cycle "
                          "is four rounds of pack-and-minimise, and the default for "
                          "FastRelax-shaped protocols is 1 to 5.")
    everything = residues_in(pdb_text)
    polymer = [entry for entry in everything if not entry["hetero"]]
    if not polymer:
        raise DesignError(
            "that structure has no polymer residues (no ATOM records), so there is nothing "
            "to design. A file of ligands, ions and waters alone is dropped by Rosetta.")
    known = {(entry["chain"], entry["number"], entry["icode"]) for entry in polymer}

    design = _expand(parse_positions(designable, chain), polymer)
    repack = [p for p in _expand(parse_positions(repack_only, chain), polymer)
              if p not in design]
    hold = [p for p in _expand(parse_positions(fixed, chain), polymer)
            if p not in design and p not in repack]

    missing = [_label(p) for p in design + repack + hold if p not in known]
    if missing:
        chains = sorted({entry["chain"] for entry in polymer})
        raise DesignError(
            f"these positions are not in the structure: {', '.join(missing[:12])}"
            + (f" (and {len(missing) - 12} more)" if len(missing) > 12 else "")
            + f". The polymer chains here are {', '.join(repr(c) for c in chains)} and the "
            "numbering is the file's own.")
    if not design:
        raise DesignError(
            "nothing was asked to be designed. FastDesign with no designable position is a "
            "relax, and this module will not run one and call it a design: name the "
            "positions in `designable`, or use the relax tool.")

    # Everything not named is repacked but not designed. That is a choice and it is
    # stated: the alternative -- designing everything unnamed -- is how a protocol
    # quietly rewrites a binding site somebody meant to keep.
    named = set(design) | set(repack) | set(hold)
    rest = [(entry["chain"], entry["number"], entry["icode"]) for entry in polymer
            if (entry["chain"], entry["number"], entry["icode"]) not in named]
    repack = repack + rest

    # Whose backbone the minimiser may move. With `minimize_backbone` the designed and
    # repacked residues' backbones move and the held ones' do not; without it no
    # backbone moves anywhere and only side chains are minimised.
    moving = len(design) + len(repack) if minimize_backbone else 0

    units = cycle_units(cycles)
    designed = len(design)
    # Buried designable positions are the expensive kind, and are counted apart from
    # the rest rather than averaged into them.
    buried = buried_positions(pdb_text, design)
    seconds = SECONDS["fixed"] + units * (
        SECONDS["per_designable"] * designed
        + SECONDS["per_buried_designable"] * len(buried)
        + SECONDS["per_designable_squared"] * designed * designed / 100.0
        + SECONDS["per_moving_designable"] * moving * designed / 100.0)
    measured = (len(polymer) <= MEASURED_UP_TO_RESIDUES
                and designed <= MEASURED_UP_TO_DESIGNABLE)
    if len(polymer) > MEASURED_UP_TO_RESIDUES:
        seconds *= len(polymer) / MEASURED_UP_TO_RESIDUES

    return {
        "designable": [_label(p) for p in design],
        "repack_only": [_label(p) for p in repack],
        "fixed": [_label(p) for p in hold],
        "designable_count": len(design),
        "buried_designable": [_label(p) for p in buried],
        "buried_count": len(buried),
        "repack_count": len(repack),
        "fixed_count": len(hold),
        "polymer_residues": len(polymer),
        "hetero_residues": sum(1 for e in everything if e["hetero"] and not _is_water(e)),
        "waters": sum(1 for e in everything if _is_water(e)),
        "models": _models(pdb_text),
        "cycles": cycles,
        "minimize_backbone": bool(minimize_backbone),
        "seconds": round(seconds, 1),
        "minutes": round(seconds / 60.0, 1),
        "measured": measured,
        "request_over_minutes": REQUEST_OVER_SECONDS // 60,
        "basis": ESTIMATE_BASIS,
        "_positions": {"design": design, "repack": repack, "fixed": hold},
    }


def estimate(pdb_text: str, **kwargs) -> dict:
    """`plan` without the private key: how long, and on what basis."""
    found = dict(plan(pdb_text, **kwargs))
    found.pop("_positions", None)
    return found


def needs_request(found: dict) -> bool:
    return float(found.get("seconds") or 0) > REQUEST_OVER_SECONDS


def constrained_positions(pdb_text: str, coordinate_constrain, chain: str = "") -> list:
    """The `coordinate_constrain` positions, resolved against the file, or a refusal.

    Validated here and not left to the pose, because the pose's own complaint would
    say the residue is in the file and Rosetta dropped it, which for a typo is a lie.
    Its own function so that a caller can find out BEFORE a run whether the springs it
    asked for can be made -- `agent_tools.fastdesign` asks above the approval gate --
    with one copy of the sentence rather than two that can drift apart.
    """
    polymer = [e for e in residues_in(pdb_text) if not e["hetero"]]
    constrain = _expand(parse_positions(coordinate_constrain, chain), polymer)
    known = {(e["chain"], e["number"], e["icode"]) for e in polymer}
    astray = [_label(p) for p in constrain if p not in known]
    if astray:
        raise DesignError(
            f"these `coordinate_constrain` positions are not in the structure: "
            f"{', '.join(astray[:12])}"
            + (f" (and {len(astray) - 12} more)" if len(astray) > 12 else "")
            + ". Nothing was run.")
    return constrain


def over_the_line(found: dict, cycles: int) -> str:
    """Why a run past the line stops and asks. ONE copy of the sentence.

    `fastdesign` raises it, and `agent_tools.fastdesign` raises the same words
    above the agent's approval gate so that nobody is asked to accept a run the
    module is going to refuse anyway. Two copies of a refusal eventually become
    two different refusals, which is the thing this avoids.
    """
    return (
        f"this run is estimated at {found['minutes']:g} minutes "
        f"({found['designable_count']} designable positions, "
        f"{found['polymer_residues']} residues, {cycles} cycle(s)) on this computer, not "
        f"on AWS, and the limit before asking is {REQUEST_OVER_SECONDS // 60} minutes. "
        "Nothing was run. Show the person the estimate and pass `accept_long` only if "
        "they accept it; a campaign told not to ask about GPU spending has not accepted "
        "this, because what is being protected is the laptop. " + found["basis"])


# --------------------------------------------------------------------- the findings


def _findings(plan_: dict, pdb_text: str, pose_residues: int, *,
             constrained: int, allowed_aas: str, cycles: int,
             ramped: bool = False) -> list[str]:
    """What was dropped, what was assumed, and what the numbers are not.

    Every one of these is a thing a reader would otherwise have to discover by
    noticing it missing. Nothing here is silent.
    """
    out: list[str] = []
    waters, hetero = plan_["waters"], plan_["hetero_residues"]
    if waters:
        out.append(
            f"{waters} water molecule(s) were dropped: Rosetta ignores waters by default "
            "(`in:ignore_waters`), so this design was made in the dry.")
    if hetero:
        kept = max(0, pose_residues - plan_["polymer_residues"])
        out.append(
            f"{hetero} non-polymer group(s) (ligands, ions, modified residues) were in the "
            f"file and {kept} residue(s) beyond the polymer are in the pose. Anything "
            "Rosetta has no residue type for was dropped by `-ignore_unrecognized_res`, "
            "and a design made without a ligand is a design made without its ligand: a "
            "metal site redesigned apo will choose residues that do not bind the metal.")
    if plan_["fixed_count"]:
        out.append(
            f"{plan_['fixed_count']} residue(s) were held: their identity does not change, "
            "their side chain is not repacked and the minimiser moves neither their backbone "
            "nor their chi. That is not the same as staying at the same coordinates -- "
            "Rosetta builds coordinates along the fold tree, so a held residue downstream of "
            "a backbone the minimiser moved ends up elsewhere in space with its torsions "
            "untouched. `fixed_max_chi_change` is the number that says what was held; use "
            "`coordinate_constrain` if the requirement is to stay in place.")
    if plan_["models"] > 1:
        out.append(f"the file holds {plan_['models']} models and only the first was read.")
    icodes = sum(1 for entry in residues_in(pdb_text) if entry["icode"])
    if icodes:
        out.append(f"{icodes} residue(s) carry an insertion code; they are addressed here by "
                   "code (`A:52A`) and Rosetta renumbers them internally.")
    if constrained:
        out.append(
            f"{constrained} residue(s) were held by coordinate constraints, so their "
            "backbone could move but was penalised for doing so. The scores reported here "
            "are plain " + SCORE_FUNCTION + " with the constraint term's weight at zero, "
            "measured with a second score function, so the penalty is not hiding in them. "
            "A constraint is a spring, not a wall: `rmsd_constrained` says how far the "
            "held part actually went.")
        out.append(
            "Rosetta's own FastDesign relax script ramps the coordinate-constraint weight "
            "1.0, 0.5, 0.0, 0.0 across each cycle's four stages, so the final full-`fa_rep` "
            "repack and minimise -- the one that decides the coordinates that come back -- "
            + ("ran with the constraints switched off, which is what `ramp_constraints` "
               "asked for. `rmsd_constrained` is the number to read before believing the "
               "region was held."
               if ramped else
               "would run with the constraints switched off. This run did NOT use that "
               "script: it used proteinCAD's copy of it with every `coord_cst_weight` at "
               "1.0, so the weight the caller set applies at every stage. "
               "`ramp_constraints=True` asks for Rosetta's behaviour instead."))
    if allowed_aas and set(allowed_aas) != set(CANONICAL):
        out.append("designable positions were restricted to " + allowed_aas
                   + " (" + str(len(set(allowed_aas))) + " amino acids).")
    elif allowed_aas:
        out.append("designable positions could become any of the 20 canonical amino acids, "
                   "cysteine included; pass `allowed_aas=NO_CYSTEINE` to exclude it.")
    out.append(
        f"{cycles} FastDesign cycle(s) over {SCORE_FUNCTION}. The score is in Rosetta "
        "Energy Units and is not a free energy: a lower total after design means the packer "
        "found a lower-scoring arrangement, not that the protein folds, binds or is better. "
        "Nothing here was checked against a structure prediction or a measurement.")
    return out


# ------------------------------------------------------------------------ the design


def fastdesign(pdb_text: str, *, designable=None, repack_only=None, fixed=None,
               chain: str = "", cycles: int = 1, accept_long: bool = False,
               coordinate_constrain=None, constraint_sd: float = 0.5,
               constrain_ca_only: bool = True, constraint_weight: float = 1.0,
               ramp_constraints: bool = False,
               minimize_backbone: bool = True, allowed_aas: str = "",
               seed: int = 0, keep_pdb: bool = True) -> dict:
    """Redesign `designable`, repack `repack_only`, leave `fixed` alone. One run.

    `coordinate_constrain` names residues whose coordinates are sprung to where
    they started, which is how a rigid pre-organized region stays put while a
    flexible region is designed around it. `fixed` is the stronger statement --
    those side chains are not even repacked and their backbone does not move.
    A constrained run uses `CONSTANT_CONSTRAINT_SCRIPT` rather than Rosetta's own
    relax script, which would ramp the constraint weight to zero before the last
    minimisation; `ramp_constraints=True` asks for Rosetta's behaviour instead, and
    the reply's `relax_script` says which one ran.

    Returns a JSON-able dict. Raises `DesignError` when the run cannot or should
    not happen, including when the estimate is over the fifteen-minute line and
    `accept_long` was not passed: that refusal is the owner's rule and this
    function will not decide it on the person's behalf.
    """
    ok, why = ready()
    if not ok:
        raise DesignError(why)

    found = plan(pdb_text, designable=designable, repack_only=repack_only, fixed=fixed,
                 chain=chain, cycles=cycles, minimize_backbone=minimize_backbone)
    if needs_request(found) and not accept_long:
        raise DesignError(over_the_line(found, cycles))

    positions = found.pop("_positions")
    constrain = constrained_positions(pdb_text, coordinate_constrain, chain)
    allowed = "".join(sorted(set((allowed_aas or "").strip().upper()))) if allowed_aas else ""
    if allowed and set(allowed) - set(CANONICAL):
        raise DesignError(
            f"`allowed_aas` has letters that are not canonical amino acids: "
            f"{''.join(sorted(set(allowed) - set(CANONICAL)))}. Use one-letter codes from "
            + CANONICAL + ".")
    if allowed and len(allowed) < 2:
        raise DesignError("`allowed_aas` with one letter is a mutation, not a design: use "
                          "the point-mutation tool, which reports what it changed.")
    if constrain and (constraint_weight <= 0 or constraint_sd <= 0):
        raise DesignError(
            f"{len(constrain)} residue(s) were given to `coordinate_constrain` with "
            f"weight {constraint_weight} and sd {constraint_sd}. A weight or a width of "
            "zero or less is a constraint that does nothing, and a run that reports a "
            "held region it did not hold is worse than one that refuses. Nothing was run.")

    with _ONE_AT_A_TIME:
        return _run(pdb_text, found, positions, constrain,
                    cycles=cycles, constraint_sd=constraint_sd,
                    constrain_ca_only=constrain_ca_only,
                    constraint_weight=constraint_weight,
                    ramp_constraints=ramp_constraints,
                    minimize_backbone=minimize_backbone,
                    allowed_aas=allowed or CANONICAL, seed=seed, keep_pdb=keep_pdb)


def _run(pdb_text, found, positions, constrain, *, cycles, constraint_sd,
         constrain_ca_only, constraint_weight, ramp_constraints, minimize_backbone,
         allowed_aas, seed, keep_pdb) -> dict:
    """The PyRosetta half. Imported here, never at module import."""
    import pyrosetta
    from pyrosetta.rosetta.core.kinematics import MoveMap
    from pyrosetta.rosetta.core.pack.task import TaskFactory
    from pyrosetta.rosetta.core.pack.task.operation import (
        IncludeCurrent, InitializeFromCommandline, OperateOnResidueSubset,
        PreventRepackingRLT, RestrictAbsentCanonicalAASRLT, RestrictToRepackingRLT)
    from pyrosetta.rosetta.core.select.residue_selector import ResidueIndexSelector
    from pyrosetta.rosetta.protocols.denovo_design.movers import FastDesign

    flags = INIT_FLAGS + (f" -constant_seed -jran {int(seed)}" if seed else "")
    pyrosetta.init(flags, silent=True)
    pose = _pose_from_pdb(pyrosetta, pdb_text)
    if not pose.total_residue():
        raise DesignError("Rosetta read that structure as empty: no residue it has a type "
                          "for survived `-ignore_unrecognized_res`. Nothing was designed.")
    info = pose.pdb_info()
    if info is None:
        raise DesignError("the pose came back with no PDB numbering, so positions given in "
                          "the file's numbering cannot be found. Nothing was designed.")

    def pose_index(position) -> int:
        chain, number, icode = position
        index = info.pdb2pose(chain or " ", int(number), icode or " ")
        if not index:
            raise DesignError(
                f"Rosetta's pose has no residue {_label(position)}. It is in the file, so "
                "Rosetta dropped it -- most likely an unrecognised residue type. Nothing "
                "was designed, because a design that silently skips a named position is "
                "worse than one that does not run.")
        return int(index)

    design = [pose_index(p) for p in positions["design"]]
    repack = [pose_index(p) for p in positions["repack"]]
    hold = [pose_index(p) for p in positions["fixed"]]
    held_set = set(hold)
    sprung = [pose_index(p) for p in constrain]

    scorefxn = pyrosetta.create_score_function(SCORE_FUNCTION)
    # A second, clean copy for reporting: when coordinate constraints are on, the
    # design score function carries their penalty and a total that includes it is not
    # a ref2015 score. Every number reported comes from this one.
    plain = pyrosetta.create_score_function(SCORE_FUNCTION)

    before_pose = pose.clone()
    score_before = float(plain(before_pose))
    energies_before = _per_residue(pyrosetta, before_pose, plain, design + hold)
    sequence_before = before_pose.sequence()
    start_coords = _ca_coords(before_pose, sprung) if sprung else {}
    start_chis = _chis(before_pose, hold)

    # ---- the task: who may change identity, who may only repack, who is untouched
    factory = TaskFactory()
    factory.push_back(InitializeFromCommandline())      # honours -ex1 -ex2 above
    factory.push_back(IncludeCurrent())                 # the native rotamer stays on the table
    if design:
        restrict = RestrictAbsentCanonicalAASRLT()
        restrict.aas_to_keep(allowed_aas)
        factory.push_back(OperateOnResidueSubset(restrict, _selector(ResidueIndexSelector,
                                                                    design)))
    if repack:
        factory.push_back(OperateOnResidueSubset(RestrictToRepackingRLT(),
                                                 _selector(ResidueIndexSelector, repack)))
    if hold:
        factory.push_back(OperateOnResidueSubset(PreventRepackingRLT(),
                                                 _selector(ResidueIndexSelector, hold)))
    # Everything the caller did not name is in `repack` already (see `plan`), and any
    # residue Rosetta added that is in none of the three sets -- a ligand it kept -- is
    # held, because a ligand is not ours to repack without being asked.
    others = [i for i in range(1, pose.total_residue() + 1)
              if i not in set(design) | set(repack) | held_set]
    if others:
        factory.push_back(OperateOnResidueSubset(PreventRepackingRLT(),
                                                 _selector(ResidueIndexSelector, others)))
        held_set |= set(others)

    # ---- the movemap: which torsions the minimiser may move
    movemap = MoveMap()
    movemap.set_jump(False)
    for index in range(1, pose.total_residue() + 1):
        movable = index not in held_set
        movemap.set_bb(index, bool(movable and minimize_backbone))
        movemap.set_chi(index, bool(movable))

    # ---- the springs that hold a pre-organized region where it is
    constrained_count = constraints_added = 0
    if sprung:
        constrained_count, constraints_added = _constrain(
            pyrosetta, pose, sprung, constraint_sd, constrain_ca_only)
        from pyrosetta.rosetta.core.scoring import ScoreType
        scorefxn.set_weight(ScoreType.coordinate_constraint, float(constraint_weight))

    mover = FastDesign(scorefxn, int(cycles))
    mover.set_task_factory(factory)
    mover.set_movemap(movemap)
    script = ROSETTA_RAMP
    if sprung and not ramp_constraints:
        script = "proteinCAD's copy of MonomerDesign2019 with coord_cst_weight held at 1.0"
        mover.set_script_from_lines(_script(pyrosetta, int(cycles)))

    started = time.time()
    mover.apply(pose)
    wall = time.time() - started

    score_after = float(plain(pose))
    energies_after = _per_residue(pyrosetta, pose, plain, design + hold)
    sequence_after = pose.sequence()

    by_index = {index: _label(p) for index, p in
                list(zip(design, positions["design"]))
                + list(zip(repack, positions["repack"]))
                + list(zip(hold, positions["fixed"]))}

    changes = []
    for index in range(1, min(len(sequence_before), len(sequence_after)) + 1):
        was, now = sequence_before[index - 1], sequence_after[index - 1]
        if was != now:
            changes.append({
                "position": by_index.get(index, _pdb_label(info, index)),
                "pose": index,
                "from": was,
                "to": now,
                "was_designable": index in set(design),
            })

    unchanged_fixed = [by_index.get(i, _pdb_label(info, i)) for i in hold
                       if sequence_before[i - 1] == sequence_after[i - 1]]
    moved_fixed = [by_index.get(i, _pdb_label(info, i)) for i in hold
                   if sequence_before[i - 1] != sequence_after[i - 1]]

    result = {
        "available": True,
        "ran": True,
        "engine": "PyRosetta FastDesign",
        "pyrosetta_version": _version(pyrosetta),
        "score_function": SCORE_FUNCTION,
        "init_flags": INIT_FLAGS,
        "cycles": int(cycles),
        "pose_residues": int(pose.total_residue()),
        "sequence_before": sequence_before,
        "sequence_after": sequence_after,
        "sequence_identity": _identity(sequence_before, sequence_after),
        "designable": found["designable"],
        "designable_count": found["designable_count"],
        "repack_count": found["repack_count"],
        "fixed": found["fixed"],
        "fixed_count": found["fixed_count"],
        "fixed_unchanged": unchanged_fixed,
        "fixed_changed": moved_fixed,
        # What `fixed` promises: identity and side-chain torsions, not coordinates.
        "fixed_max_chi_change": _chi_change(start_chis, _chis(pose, hold)),
        "changes": changes,
        "changed_count": len(changes),
        "designed_changed": sum(1 for c in changes if c["was_designable"]),
        "total_score_before": round(score_before, 3),
        "total_score_after": round(score_after, 3),
        "score_delta": round(score_after - score_before, 3),
        "per_residue": _pair_up(by_index, info, design + hold, energies_before,
                                energies_after, set(design)),
        "wall_seconds": round(wall, 2),
        "estimate_seconds": found["seconds"],
        "estimate_ratio": round(found["seconds"] / wall, 2) if wall > 0 else None,
        "estimate_basis": found["basis"],
        "relax_script": script,
        "constrained_count": constrained_count,
        "constraints_added": constraints_added,
        "constraint_sd": float(constraint_sd) if constrained_count else None,
        "constraint_weight": float(constraint_weight) if constrained_count else None,
        "machine": _machine(),
        "comparable_when": COMPARABLE_WHEN,
        "findings": _findings(found, pdb_text, int(pose.total_residue()),
                              constrained=constrained_count, allowed_aas=allowed_aas,
                              cycles=int(cycles), ramped=bool(ramp_constraints)),
    }
    if sprung:
        result["rmsd_constrained"] = _ca_rmsd(start_coords, _ca_coords(pose, sprung))
    if keep_pdb:
        result["pdb"] = _dump(pose)
    return result


# ------------------------------------------------------------------- small helpers


def _script(pyrosetta, cycles: int):
    """`CONSTANT_CONSTRAINT_SCRIPT` as the vector of strings FastRelax wants."""
    lines = pyrosetta.rosetta.std.vector_std_string()
    lines.append(f"repeat {int(cycles)}")
    for line in CONSTANT_CONSTRAINT_SCRIPT:
        lines.append(line)
    lines.append("endrepeat")
    return lines


def _selector(ResidueIndexSelector, indices):
    """A selector over pose indices. Rosetta takes them as a comma-separated string."""
    return ResidueIndexSelector(",".join(str(i) for i in sorted(set(indices))))


def _pose_from_pdb(pyrosetta, text: str):
    """A pose from PDB text, whichever name this build spells it with.

    `pyrosetta.pose_from_pdbstring` -- the name `proteincad/stereo.py` and
    `docs/rosetta-backend.md` were written against -- does NOT exist in PyRosetta
    2026.51 (checked, 26 Dec 2026: both `pose_from_pdbstring` and
    `pose_from_pdb_string` are absent from the top-level module). What exists is
    `pyrosetta.io.pose_from_pdbstring(pose, text)` and the C++ binding
    `core.import_pose.pose_from_pdbstring(pose, text)`, which takes the pose to
    fill rather than returning one. So: the top-level name first for an older
    build, then the two that are actually here.
    """
    for name in ("pose_from_pdbstring", "pose_from_pdb_string"):
        call = getattr(pyrosetta, name, None)
        if call is not None:
            return call(text)
    last = None
    for module in ("pyrosetta.io", "pyrosetta.rosetta.core.import_pose"):
        try:
            __import__(module)
            call = getattr(sys.modules[module], "pose_from_pdbstring", None)
            if call is None:
                continue
            pose = pyrosetta.Pose()
            call(pose, text)
            return pose
        except Exception as error:                   # pragma: no cover - build-specific
            last = error
    raise DesignError("this PyRosetta build has no way to read a PDB from a string that "
                      f"proteinCAD knows about: {last}")


def _version(pyrosetta) -> str:
    for name in ("__version__", "version"):
        value = getattr(pyrosetta, name, None)
        if isinstance(value, str) and value:
            return value
    try:
        from pyrosetta.rosetta.utility import version
        return str(version())
    except Exception:
        pass
    try:
        import importlib.metadata as metadata
        return metadata.version("pyrosetta")
    except Exception:
        return ""


def _machine() -> dict:
    return {"platform": "CPU", "machine": platform.machine(), "system": platform.system(),
            "python": platform.python_version(),
            "cpus": os.cpu_count(),
            "when": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}


_TERMS = ("fa_atr", "fa_rep", "fa_sol", "fa_elec", "hbond_sc", "fa_dun", "p_aa_pp")


def _per_residue(pyrosetta, pose, scorefxn, indices) -> dict:
    """Total and a few named terms per residue, in REU, for the positions that matter.

    Two things that are easy to get wrong and were got wrong here first:

    The score function must have been called on this pose first. `pose.energies()`
    is the cache from the last scoring, and reading it unscored is how a zero gets
    reported as an energy.

    `residue_total_energies(i)` is the RAW energy map and `residue_total_energy(i)`
    is the WEIGHTED total, so the terms do not add up to the total and are not in the
    same units as it unless each is multiplied by its weight -- which is what the
    `scorefxn` argument is here for. (Measured on this build: `fa_rep` raw 1.7886,
    weight 0.55, and the weighted total is the one that matches the sum.)
    """
    from pyrosetta.rosetta.core.scoring import ScoreType
    energies = pose.energies()
    weights = scorefxn.weights()
    out: dict[int, dict] = {}
    for index in sorted(set(indices)):
        if index < 1 or index > pose.total_residue():
            continue
        row = {"total": round(float(energies.residue_total_energy(index)), 3)}
        emap = energies.residue_total_energies(index)
        for term in _TERMS:
            kind = getattr(ScoreType, term, None)
            if kind is None:
                continue
            try:
                row[term] = round(float(emap[kind]) * float(weights[kind]), 3)
            except Exception:                        # pragma: no cover - build-specific
                continue
        out[index] = row
    return out


def _pair_up(by_index, info, indices, before, after, designed) -> list[dict]:
    rows = []
    for index in sorted(set(indices)):
        was, now = before.get(index), after.get(index)
        if was is None and now is None:
            continue
        rows.append({
            "position": by_index.get(index, _pdb_label(info, index)),
            "pose": index,
            "designable": index in designed,
            "energy_before": (was or {}).get("total"),
            "energy_after": (now or {}).get("total"),
            "energy_delta": (None if not was or not now else
                             round(now["total"] - was["total"], 3)),
            "terms_after": {k: v for k, v in (now or {}).items() if k != "total"},
        })
    return rows


def _pdb_label(info, index: int) -> str:
    try:
        return f"{info.chain(index)}:{info.number(index)}{str(info.icode(index)).strip()}"
    except Exception:                                # pragma: no cover - build-specific
        return str(index)


def _identity(before: str, after: str) -> float:
    pairs = list(zip(before, after))
    if not pairs:
        return 0.0
    return round(100.0 * sum(1 for a, b in pairs if a == b) / len(pairs), 1)


def _constrain(pyrosetta, pose, indices, sd: float, ca_only: bool):
    """Spring the named residues to where they are now. (selected, constraints made).

    `CoordinateConstraintGenerator` is Rosetta's own, so the constraints are made the
    way a RosettaScripts protocol would make them rather than by hand here, and the
    reference is the pose's own coordinates at the moment this is applied -- which is
    before anything has moved, because the caller applies it before `apply`.

    Two counts, because they can differ: a selected residue with no CA contributes no
    constraint when `ca_only` is on, and a `constrained_count` that included it would
    be reporting a hold that was never made.

    The anchor is the atom-tree root -- residue 1's N -- and NOT a virtual residue at
    the centre of mass (`AddConstraints` adds no virtual root; checked on this build).
    The constraints are still absolute: a rigid 1 A translation of ten constrained CAs
    cost exactly 10 x (1/sd)^2. What the N-terminal anchor means in practice is that a
    backbone change at residue 1 swings the whole chain against every constraint at
    once, which is penalised rather than ignored. `core.pose.addVirtualResAsRoot` would
    move the anchor to the centre of mass; it also appends a residue, which would have
    to happen before the task factory and the movemap are built, so it is not done here.
    """
    from pyrosetta.rosetta.protocols.constraint_generator import (
        AddConstraints, CoordinateConstraintGenerator)
    from pyrosetta.rosetta.core.select.residue_selector import ResidueIndexSelector

    generator = CoordinateConstraintGenerator()
    generator.set_residue_selector(_selector(ResidueIndexSelector, indices))
    generator.set_sd(float(sd))
    generator.set_ca_only(bool(ca_only))
    adder = AddConstraints()
    adder.add_generator(generator)
    before = _count_constraints(pose)
    adder.apply(pose)
    return len(set(indices)), _count_constraints(pose) - before


def _count_constraints(pose) -> int:
    try:
        return len(pose.constraint_set().get_all_constraints())
    except Exception:                                # pragma: no cover - build-specific
        return 0


def _chis(pose, indices) -> dict:
    """Side-chain torsions of the named residues, in degrees.

    This, and not the xyz, is what `fixed` promises. Rosetta builds coordinates from
    the fold tree, so a held residue downstream of a backbone the minimiser moved
    ends up somewhere else in space with its own torsions untouched. Reporting the
    torsions says what was actually held; reporting a coordinate RMSD would say a
    held residue moved when nothing about it changed.
    """
    out: dict[int, list] = {}
    for index in sorted(set(indices)):
        if index < 1 or index > pose.total_residue():
            continue
        residue = pose.residue(index)
        try:
            out[index] = [round(float(residue.chi(i)), 3)
                          for i in range(1, residue.nchi() + 1)]
        except Exception:                            # pragma: no cover - build-specific
            continue
    return out


def _chi_change(before: dict, after: dict):
    """The largest side-chain torsion change among residues present in both, degrees.

    None when there is nothing to compare -- no residue in both, or one whose identity
    changed and whose chi therefore do not line up. None is not zero: zero is the
    claim that nothing moved, and that claim needs something to have been measured.
    """
    worst = 0.0
    compared = 0
    for index in sorted(set(before) & set(after)):
        first, second = before[index], after[index]
        if len(first) != len(second):
            return None                              # the identity changed: not comparable
        for a, b in zip(first, second):
            gap = abs(a - b) % 360.0
            worst = max(worst, min(gap, 360.0 - gap))
            compared += 1
    # Glycine and alanine have no chi at all, so a held set made only of those
    # compares nothing -- and answering 0.0 there would be the claim that nothing
    # moved, made without measuring anything.
    return round(worst, 3) if compared else None


def _ca_coords(pose, indices) -> dict:
    out = {}
    for index in sorted(set(indices)):
        residue = pose.residue(index)
        if not residue.is_protein() or not residue.has("CA"):
            continue
        point = residue.xyz("CA")
        out[index] = (float(point.x), float(point.y), float(point.z))
    return out


def _ca_rmsd(first: dict, second: dict):
    shared = sorted(set(first) & set(second))
    if not shared:
        return None
    total = 0.0
    for index in shared:
        a, b = first[index], second[index]
        total += sum((a[i] - b[i]) ** 2 for i in range(3))
    return round((total / len(shared)) ** 0.5, 3)


def _dump(pose) -> str:
    with tempfile.TemporaryDirectory(prefix="proteincad-design-") as scratch:
        path = Path(scratch) / "designed.pdb"
        pose.dump_pdb(str(path))
        return path.read_text()


# ------------------------------------------------------- running it with a time limit


def fastdesign_isolated(pdb_text: str, *, max_minutes: float = DEFAULT_LIMIT_MINUTES,
                        **kwargs) -> dict:
    """The same design in a child process, which can actually be stopped at a limit.

    `fastdesign` runs in this process and cannot be interrupted once the packer is
    inside C++: the estimate is the only thing standing between a laptop and an hour
    of heat. This is the version with teeth -- the child is its own process group and
    is killed at the limit, engine and all -- and it is what a tool with a wall-clock
    promise has to use. The estimate is still checked first, in this process, so a
    run nobody could accept is never started.

    The child is `interpreter()`, which is `PROTEINCAD_ROSETTA_PYTHON` when that is
    set: the one path by which a server whose own Python has no PyRosetta can still
    run a design. It is started at the repository root with the root on `PYTHONPATH`,
    because another interpreter has no reason to know where `proteincad` is.
    """
    ok, why = available()
    if not ok:
        raise DesignError(why)
    limit = max(1.0, min(float(max_minutes), CEILING_MINUTES)) * 60.0
    found = plan(pdb_text, **{k: v for k, v in kwargs.items() if k in
                              ("designable", "repack_only", "fixed", "chain", "cycles",
                               "minimize_backbone")})
    if needs_request(found) and not kwargs.get("accept_long"):
        # The same words `fastdesign` raises, from the same function, rather than by
        # calling it: this one may be running under an interpreter that has no
        # PyRosetta at all, and "it is not installed" is the wrong answer to a run
        # that was refused for its length.
        raise DesignError(over_the_line(found, int(kwargs.get("cycles") or 1)))
    if found["seconds"] > limit:
        raise DesignError(
            f"the estimate is {found['minutes']:g} minutes and the limit set for this run is "
            f"{limit / 60:g}. Nothing was run: a run that is expected to outlive its own "
            "limit is refused before anybody is asked to wait for it.")

    job = {"pdb": pdb_text, **kwargs}
    with tempfile.TemporaryDirectory(prefix="proteincad-design-job-") as scratch:
        in_path = Path(scratch) / "job.json"
        in_path.write_text(json.dumps(job))
        root = str(Path(__file__).resolve().parents[1])
        argv = [interpreter(), "-m", "proteincad.rosetta_design", "--job", str(in_path)]
        environment = {**os.environ, "PYTHONPATH": root + os.pathsep
                       + os.environ.get("PYTHONPATH", "")}
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, cwd=root, env=environment,
                                   start_new_session=(os.name == "posix"))
        try:
            out, err = process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            _stop(process)
            raise DesignError(
                f"stopped after {limit / 60:g} minutes: that is the time limit for this run "
                f"and FastDesign had not finished (it was estimated at {found['minutes']:g} "
                "minutes, so the estimate was wrong, low). Nothing was designed and no "
                "sequence is returned.") from None
    try:
        document = json.loads(out) if out.strip() else None
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise DesignError(f"the design process did not answer in JSON (exit "
                          f"{process.returncode}): {(err or '').strip()[-500:] or 'no message'}")
    if document.get("error"):
        raise DesignError(str(document["error"]))
    return document


def _stop(process: subprocess.Popen) -> None:
    """Stop the child and anything it started, politely first, then not."""
    if os.name != "posix":
        process.kill()
        return
    for sent, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(os.getpgid(process.pid), sent)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


# ------------------------------------------------------------------------------ CLI


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--job":
        path = argv[1] if len(argv) > 1 else "-"
        try:
            text = sys.stdin.read() if path == "-" else Path(path).read_text()
            job = json.loads(text)
            pdb = job.pop("pdb", "") or Path(job.pop("pdb_path")).read_text()
            job.pop("accept_long", None)
            print(json.dumps(fastdesign(pdb, accept_long=True, **job)))
        except DesignError as error:
            print(json.dumps({"error": str(error)}))
            return 1
        except Exception as error:                   # the child must still answer in JSON
            print(json.dumps({"error": f"{type(error).__name__}: {error}"}))
            return 1
        return 0
    if argv and argv[0] == "status":
        ok, why = ready()
        print(json.dumps({"available": ok, "why": why, "score_function": SCORE_FUNCTION,
                          "init_flags": INIT_FLAGS, "seconds": SECONDS,
                          "measured_on": MEASURED_ON, "machine": _machine()}, indent=1))
        return 0
    if len(argv) >= 2 and argv[0] in ("design", "estimate"):
        try:
            pdb = Path(argv[1]).read_text()
        except OSError as error:
            print(f"cannot read {argv[1]}: {error}", file=sys.stderr)
            return 1
        options: dict = {}
        for item in argv[2:]:
            key, _, value = item.partition("=")
            key = key.lstrip("-").replace("-", "_")
            if key in ("designable", "repack_only", "fixed", "coordinate_constrain"):
                options[key] = [v for v in value.split(",") if v]
            elif key in ("cycles", "seed"):
                options[key] = int(value)
            elif key in ("constraint_sd", "constraint_weight"):
                options[key] = float(value)
            elif key in ("accept_long", "minimize_backbone", "constrain_ca_only"):
                options[key] = value.lower() not in ("0", "false", "no", "")
            elif key in ("chain", "allowed_aas"):
                options[key] = value
            else:
                print(f"unknown option {key!r}", file=sys.stderr)
                return 2
        try:
            if argv[0] == "estimate":
                allowed = ("designable", "repack_only", "fixed", "chain", "cycles",
                           "minimize_backbone")
                print(json.dumps(estimate(pdb, **{k: v for k, v in options.items()
                                                  if k in allowed}), indent=1))
            else:
                print(json.dumps(fastdesign(pdb, **options), indent=1))
        except DesignError as error:
            print(f"rosetta_design: {error}", file=sys.stderr)
            return 1
        return 0
    print(__doc__.strip().splitlines()[0], file=sys.stderr)
    print("usage: python3 -m proteincad.rosetta_design status", file=sys.stderr)
    print("       python3 -m proteincad.rosetta_design estimate FILE.pdb "
          "designable=A:44,A:45 [cycles=1]", file=sys.stderr)
    print("       python3 -m proteincad.rosetta_design design FILE.pdb "
          "designable=A:44,A:45 [fixed=...] [coordinate_constrain=A:1-60] [cycles=1]",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
