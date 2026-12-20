"""The canonical stereochemistry backends, and what each one needs.

`web/src/core/stereo.js` measures the geometry a MolProbity-style check is built
on -- torsions, van der Waals overlaps, buried polars -- and refuses to call any
of it a clashscore or an outlier, because those are definitions that come with
reference data and with explicit hydrogens. This module is the other half: the
software that owns those definitions, asked where it is installed and reported
absent where it is not.

Two backends, and NEITHER HAS EVER RUN:

    probe     MolProbity's clashscore, which needs `reduce` to add hydrogens and
              `probe` to count the contacts, or `phenix.molprobity` to drive
              both. No machine in this project has them.
    rosetta   PyRosetta: ref2015 scores, per-residue `fa_rep`, and
              InterfaceAnalyzerMover for interface dG, dSASA and its own buried
              unsatisfied hydrogen bonds. Not installed here either -- the same
              install `scan_landscape`'s energy backend waits on, and the same
              non-commercial licence.

What that means for the code below. It is written, it is wired, and it has been
run against nothing, which is said in `docs/status.md` and in the tool's own
reply. The output parsing in particular is a GUESS at a format this project has
never seen: every backend returns its raw output beside whatever it managed to
parse, so a parse that matched the wrong line is visible rather than silent, and
a parse that matched nothing returns nothing rather than a plausible number.
"""

from __future__ import annotations

import re
import shutil
import subprocess

from .landscape import ROSETTA_ABSENT, pyrosetta_ready

# How long a validator may take on one structure before it is abandoned.
TIMEOUT = 120

PROBE_ABSENT = (
    "MolProbity's clashscore needs `reduce` (to add hydrogens) and `probe` (to count the "
    "contacts), or `phenix.molprobity` to drive both, and none of them is on PATH. They are "
    "the Richardson lab's tools: `reduce` and `probe` are free and small, Phenix is a "
    "registration and a licence. Nothing is substituted while they are absent -- the "
    "overlaps in this reply are heavy-atom overlaps over this build's own radii, which is a "
    "different quantity and is labelled as one."
)


def probe_ready() -> tuple[bool, str]:
    """Is there anything here that can compute a real clashscore?

    `phenix.molprobity` first because it drives the pair; then the two binaries
    on their own. The answer names which was found, since the two routes print
    different things and the reply says which one it read.
    """
    phenix = shutil.which("phenix.molprobity")
    if phenix:
        return True, ""
    reduce_at = shutil.which("reduce")
    probe_at = shutil.which("probe")
    if reduce_at and probe_at:
        return True, ""
    if reduce_at or probe_at:
        missing = "probe" if reduce_at else "reduce"
        return False, (f"`{missing}` is not on PATH, and a clashscore needs both: "
                       f"{'reduce adds the hydrogens' if missing == 'reduce' else 'probe counts the contacts'}"
                       f". {PROBE_ABSENT}")
    return False, PROBE_ABSENT


def backends() -> list[dict]:
    """Every canonical backend, whether it can be asked, and what it would need.

    The shape the reply carries, filled in whether or not anything is installed:
    an absent backend is a row that says so, never a missing row.
    """
    probe_ok, probe_why = probe_ready()
    rosetta_ok, rosetta_why = pyrosetta_ready(ROSETTA_ABSENT)
    return [
        {
            "id": "probe",
            "label": "MolProbity clashscore (reduce + probe)",
            "available": probe_ok,
            "why": probe_why,
            "how_to_install": "`reduce` and `probe` from the Richardson lab on PATH, or "
                              "`phenix.molprobity`",
            "has_ever_run_here": False,
        },
        {
            "id": "rosetta",
            "label": "Rosetta interface energy and buried unsats (PyRosetta)",
            "available": rosetta_ok,
            "why": rosetta_why,
            "how_to_install": "python3 -m proteincad.landscape setup-rosetta",
            "has_ever_run_here": False,
        },
    ]


def clashscore(text: str) -> dict:
    """A real clashscore, from whichever of the two routes is installed.

    NEVER RUN. The invocation and the parsing below are written against
    documentation rather than against output, so the raw text comes back with
    the number and the line it was taken from. A clashscore that cannot be
    parsed is reported as unparsed, never as zero.
    """
    ready, why = probe_ready()
    if not ready:
        return {"available": False, "why": why}

    phenix = shutil.which("phenix.molprobity")
    if phenix:
        command = [phenix, "-", "quiet=True"]
    else:
        # reduce writes a structure with hydrogens; probe counts the contacts in
        # it. Piped in one shell command because probe wants a file-like input
        # and reduce writes one.
        command = ["sh", "-c",
                   'reduce -quiet -build - | probe -quiet -self "all" -'  # noqa: Q000
                   ]
    try:
        done = subprocess.run(command, input=text, capture_output=True, text=True,
                              timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return {"available": True, "ran": False, "why": f"it would not run: {error}"}

    output = f"{done.stdout}\n{done.stderr}".strip()
    found = re.search(r"clashscore[^0-9\-]*([0-9]+(?:\.[0-9]+)?)", output, re.IGNORECASE)
    line = ""
    if found:
        for candidate in output.splitlines():
            if found.group(0).split()[0].lower() in candidate.lower():
                line = candidate.strip()
                break
    return {
        "available": True,
        "ran": True,
        "exit_status": done.returncode,
        "clashscore": float(found.group(1)) if found else None,
        "read_from": line or None,
        "parsed": bool(found),
        "why": "" if found else ("this build could not find a clashscore in the output, so "
                                 "none is reported. The raw text is here: read it rather "
                                 "than this field."),
        "raw_output": output[:4000],
        "note": "This project has never had `probe` or Phenix installed, so neither the "
                "command nor the parsing above has ever been exercised. Treat a number from "
                "here as unverified until you have checked it against `raw_output`.",
    }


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
