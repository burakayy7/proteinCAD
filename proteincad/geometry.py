"""MolProbity's reference-data half: Ramachandran, rotamer, C-beta, bond and angle RMSZ.

`reduce` and `probe` (proteincad/stereo.py) carry no reference distributions, so they cannot say
whether a backbone is in an allowed region or a side chain in a real rotamer. cctbx's `mmtbx`
does, with the Top8000 contours, and runs without Phenix. It lives in its own venv under
~/.proteincad/cctbx (840 MB, built by `sh tools/cctbx_validate/install.sh`, pinned data
revisions), so `proteincad/` stays standard library only: this module shells out to
`tools/cctbx_validate/validate.py`, which runs `mp_core.py` inside that venv in isolated mode.

The reply is a SUMMARY: the numbers and the worst offenders, not every residue. The agreement
with wwPDB's own report (docs/molprobity.md) is what the `checked_against` text says, and no
more: deposited X-ray structures, nothing designed or predicted.

Absent, it refuses by name and says the one command that installs it. It never substitutes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

CCTBX_DIR_ENV = "PROTEINCAD_CCTBX"                 # the venv; validate.py reads the same variable
VALIDATOR_ENV = "PROTEINCAD_CCTBX_VALIDATE"        # tests point this at a stand-in
TIMEOUT = 300

# The data the agreement with wwPDB was measured on. `install.sh` pins the same two.
CHEM_DATA_REV = "63c6b62318377cd0148f7ae4aad5f4bb84c78e46"
GEOSTD_REV = "749e620dd6cab5df4b595df2450c96981d987156"

INSTALL = "sh tools/cctbx_validate/install.sh (needs uv, git and python3.11; about 0.8 GB, a minute)"
ABSENT = ("The cctbx validator is not installed, so there is no Ramachandran, rotamer, C-beta or "
          f"bond/angle RMSZ number and nothing has been substituted for one. Install it with: {INSTALL}.")

CHECKED_AGAINST = (
    "wwPDB's published validation report, 18 deposited X-ray entries, 20 Dec 2026: rotamer "
    "outlier % identical on 18, Ramachandran outlier % identical on 17 (3LZT reads 0.00 against "
    "0.79), bond RMSZ within 1% on 16, angle RMSZ within 2.2% on 16. The two entries with the most "
    "alternate conformers (3LZT, 1EXR) are further off on RMSZ (up to 62% on angles; cause not "
    "traced). Nothing designed or predicted was compared (docs/molprobity.md).")
NOT_THIS = ("Not a clashscore (that is the `probe` row), not ligand geometry, not a density fit, "
            "not CaBLAM, and not a verdict that a structure is good: these are the percentages "
            "wwPDB reports for a deposited one, on contours made from deposited ones.")


def _venv() -> Path:
    return Path(os.environ.get(CCTBX_DIR_ENV) or Path.home() / ".proteincad" / "cctbx")


def validator() -> Path:
    override = os.environ.get(VALIDATOR_ENV)
    return Path(override) if override else (
        Path(__file__).resolve().parent.parent / "tools" / "cctbx_validate" / "validate.py")


def _provenance() -> dict:
    try:
        return json.loads((_venv() / "PROVENANCE.json").read_text())
    except (OSError, ValueError):
        return {}


def geometry_ready() -> tuple[bool, str]:
    """Is there a venv with cctbx in it, and a wrapper to drive it?"""
    if not validator().is_file():
        return False, ("the wrapper `tools/cctbx_validate/validate.py` is not next to this "
                       f"package (a copy without `tools/`). {ABSENT}")
    if not (_venv() / "bin" / "python").exists():
        return False, ABSENT
    return True, ""


def verified_here() -> bool:
    """True only when the installed reference data is the pair the agreement was measured on."""
    seen = _provenance()
    return bool(seen) and seen.get("chem_data_rev") == CHEM_DATA_REV \
        and seen.get("geostd_rev") == GEOSTD_REV


def backend_row() -> dict:
    ready, why = geometry_ready()
    return {
        "id": "cctbx",
        "label": "MolProbity geometry (cctbx: Ramachandran, rotamer, C-beta, bond/angle RMSZ)",
        "available": ready,
        "why": why,
        "how_to_install": INSTALL,
        "has_ever_run_here": bool(ready and verified_here()),
    }


def _residue(item: dict) -> str:
    return f"{item.get('chain', '')} {item.get('resseq', '')}{item.get('icode', '') or ''} " \
           f"{item.get('resname', '')}".replace("  ", " ").strip()


def _percent(section: dict, key: str):
    value = section.get(key)
    return value if isinstance(value, (int, float)) else None


def _summarise(raw: dict, worst: int, clashscore) -> dict:
    n = max(0, worst)
    rama, rota, cbeta, omega = (raw.get(k) or {} for k in ("ramachandran", "rotamer", "cbeta", "omega"))
    geo = raw.get("geometry") or {}
    bonds, angles, chir = (geo.get(k) or {} for k in ("bonds", "angles", "chirality"))
    seen = raw.get("input") or {}

    def side(section: dict, extra: tuple[str, ...]) -> dict:
        out = {key: section[key] for key in ("status", "n_total", "n_outliers", "percent_outliers",
                                              "percent_favored", "note") + extra if key in section}
        return out

    rama_out = side(rama, ("n_favored", "n_allowed", "percent_allowed"))
    rama_out["worst"] = [
        {"residue": _residue(r), "class": r.get("class"), "phi": r.get("phi"), "psi": r.get("psi"),
         "score_pct": r.get("score_pct")}
        for r in sorted((r for r in rama.get("residues", []) if r.get("eval") == "OUTLIER"),
                        key=lambda r: r.get("score_pct", 100.0))[:n]]
    rota_out = side(rota, ("n_favored",))
    rota_out["worst"] = [
        {"residue": _residue(r), "chi": r.get("chi"), "score_pct": r.get("score_pct")}
        for r in sorted((r for r in rota.get("residues", []) if r.get("eval") == "OUTLIER"),
                        key=lambda r: r.get("score_pct", 100.0))[:n]]
    cbeta_out = side(cbeta, ("cutoff_A",))
    cbeta_out["worst"] = [
        {"residue": _residue(r), "deviation_A": r.get("deviation_A")}
        for r in sorted((r for r in cbeta.get("residues", []) if r.get("outlier")),
                        key=lambda r: -(r.get("deviation_A") or 0.0))[:n]]
    omega_out = {key: omega[key] for key in ("status", "n_peptides", "n_cis_pro", "n_cis_general",
                                             "n_twisted") if key in omega}

    def geometry(section: dict) -> dict:
        out = {key: section[key] for key in ("n_total", "rmsz", "n_outliers_4sigma",
                                              "n_outliers_5sigma", "percent_outliers_4sigma")
               if key in section}
        out["worst"] = [
            {"residue": _residue(r), "atoms": r.get("atoms"), "z": r.get("z"),
             "ideal": r.get("ideal"), "model": r.get("model_value")}
            for r in sorted(section.get("outliers", []), key=lambda r: -abs(r.get("z") or 0.0))[:n]]
        return out

    reply = {
        "available": True, "ran": True,
        "input": {key: seen[key] for key in ("n_models", "n_atoms", "n_protein_residues",
                                             "n_hetero_residues", "hetero_resnames", "n_water",
                                             "has_hydrogens", "protein_backbone_only",
                                             "all_glycine", "residues_missing_sidechain_atoms")
                  if key in seen},
        "ramachandran": rama_out,
        "rotamer": rota_out,
        "cbeta": cbeta_out,
        "omega": omega_out,
        "bonds": geometry(bonds),
        "angles": geometry(angles),
        "chirality": {key: chir[key] for key in ("n_total", "n_inverted", "n_handedness_swaps",
                                                 "n_tetrahedral_outliers") if key in chir},
        "geometry_targets": geo.get("targets"),
        "geometry_scope": geo.get("scope"),
        "warnings": list(raw.get("warnings") or []),
        "not_covered": [item for item in (raw.get("not_covered") or [])
                        if not (clashscore is not None and str(item).startswith("clashscore"))],
        "tools": {"cctbx": raw.get("cctbx_version"),
                  "reference_data": {key: (raw.get("reference_data") or {}).get(key)
                                     for key in ("chem_data_rev", "geostd_rev")}},
        "checked_against": CHECKED_AGAINST,
        "not_this": NOT_THIS,
    }
    score = raw.get("molprobity_score")
    if clashscore is not None and isinstance(score, dict) and isinstance(score.get("value"), (int, float)):
        reply["molprobity_score"] = {
            "value": score["value"], "clashscore": score.get("clashscore"),
            "rota_out_pct": score.get("rota_out_pct"), "rama_fav_pct": score.get("rama_fav_pct"),
            "formula": score.get("formula"),
            "note": "mmtbx's own formula, with the clashscore from the `probe` row. It was NOT "
                    "compared with any published number, and it is a single number built from "
                    "three percentages that are all reported above: read those first."}
    if seen.get("protein_backbone_only") or seen.get("all_glycine"):
        reply["warning"] = ("NO SIDE CHAINS: rotamer and C-beta cannot be measured, and a "
                            "Ramachandran analysis of a poly-glycine backbone uses the glycine "
                            "contour, which allows most of the plane. This is a backbone, not a "
                            "design.")
    if not verified_here():
        reply["warning_data"] = ("the reference data installed is not the pair the agreement "
                                 "with wwPDB above was measured on (or its provenance file is "
                                 "missing): rebuild with tools/cctbx_validate/install.sh.")
    return reply


def geometry(text, *, clashscore: float | None = None, worst: int = 10) -> dict:
    """Run the validator on structure text. `clashscore` (from `probe`) adds the overall score.

    A failure is `ran: false` with the reason; there is no path that returns a zero for one.
    """
    if not isinstance(text, str):
        return {"available": True, "ran": False,
                "why": f"expected structure text (a str), got {type(text).__name__}"}
    ready, why = geometry_ready()
    if not ready:
        return {"available": False, "why": why}
    command = [sys.executable, "-I", str(validator()), "-"]
    if isinstance(clashscore, (int, float)) and not isinstance(clashscore, bool):
        command += ["--clashscore", repr(float(clashscore))]
    try:
        done = subprocess.run(command, input=text, capture_output=True, text=True,
                              timeout=TIMEOUT + 30, env=dict(os.environ))
    except (OSError, subprocess.SubprocessError) as error:
        return {"available": True, "ran": False, "why": f"it would not run: {error}"}
    try:
        raw = json.loads(done.stdout)
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return {"available": True, "ran": False,
                "why": f"the validator printed no JSON (exit {done.returncode})",
                "stderr": done.stderr.strip()[-600:]}
    if done.returncode == 3:
        return {"available": False, "why": ABSENT}
    if done.returncode != 0 or raw.get("error"):
        return {"available": True, "ran": False,
                "why": f"the validator refused or failed (exit {done.returncode}): "
                       f"{str(raw.get('error', ''))[:400]}",
                "stderr": done.stderr.strip()[-600:]}
    if "ramachandran" not in raw:
        return {"available": True, "ran": False,
                "why": "the validator answered with no Ramachandran section; not a result."}
    return _summarise(raw, worst, clashscore)
