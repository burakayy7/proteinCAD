"""Checks for the `cctbx` backend row: proteincad/geometry.py driving tools/cctbx_validate.

    python3 tools/check_geometry.py
    python3 tools/check_geometry.py --run     and read the real validator's numbers against wwPDB

Without --run nothing heavy is needed: a stand-in validator script prints the JSON shape the
real one prints (read off the real reply on 1CLL on 20 Dec 2026) and exits the way the real one
does (0 analysed, 2 input, 3 not installed, 4 crashed). With --run the real install under
~/.proteincad/cctbx reads three deposited structures and the Ramachandran and rotamer outlier
percentages and the RMSZ are compared with the numbers wwPDB publishes for them.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from proteincad import geometry                                         # noqa: E402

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


# wwPDB's own report for each entry (`percent-rama-outliers`, `percent-rota-outliers`,
# `bonds_rmsz`, `angles_rmsz` on <Entry> in <id>_validation.xml.gz), read 20 Dec 2026.
WWPDB = {"1CLL": (0.00, 17.21, 0.98, 2.01), "1UBQ": (0.00, 8.82, 1.31, 1.87),
         "2CI2": (3.17, 18.64, 0.85, 1.70)}

REAL = {
    "tool": "cctbx-mmtbx", "schema": "proteincad.molprobity/1",
    "input_path": "/Users/someone/private/dir/model.pdb", "cctbx_version": "2025.11",
    "warnings": ["2 non-Gly/Ala residue(s) have no side-chain atoms beyond CB"],
    "reference_data": {"chem_data_rev": geometry.CHEM_DATA_REV, "geostd_rev": geometry.GEOSTD_REV,
                       "installed": "2026-12-20"},
    "input": {"n_models": 1, "n_atoms": 1279, "n_protein_residues": 144, "n_hetero_residues": 5,
              "hetero_resnames": {"CA": 4}, "n_water": 139, "has_hydrogens": True,
              "protein_backbone_only": False, "all_glycine": False,
              "residues_missing_sidechain_atoms": 2},
    "ramachandran": {"status": "ok", "n_total": 142, "n_outliers": 3, "n_favored": 130,
                     "n_allowed": 9, "percent_outliers": 2.11, "percent_favored": 91.55,
                     "residues": [
                         {"chain": "A", "resseq": "5", "icode": "", "resname": "ASP", "eval": "OUTLIER",
                          "class": "General", "phi": 60.0, "psi": -120.0, "score_pct": 0.05},
                         {"chain": "A", "resseq": "7", "icode": "A", "resname": "GLY", "eval": "OUTLIER",
                          "class": "Gly", "phi": 0.0, "psi": 0.0, "score_pct": 0.01},
                         {"chain": "A", "resseq": "9", "icode": "", "resname": "LEU", "eval": "Allowed",
                          "class": "General", "phi": -60.0, "psi": 100.0, "score_pct": 1.5},
                         {"chain": "A", "resseq": "11", "icode": "", "resname": "SER", "eval": "OUTLIER",
                          "class": "General", "phi": 70.0, "psi": 70.0, "score_pct": 0.03}]},
    "rotamer": {"status": "ok", "n_total": 122, "n_outliers": 2, "percent_outliers": 1.64,
                "percent_favored": 90.0, "n_favored": 110,
                "residues": [{"chain": "A", "resseq": "30", "icode": "", "resname": "LYS",
                              "eval": "OUTLIER", "chi": [331.4, 102.0, 207.3, 46.4], "score_pct": 0.02},
                             {"chain": "A", "resseq": "48", "icode": "", "resname": "LEU",
                              "eval": "OUTLIER", "chi": [249.9, 16.5, None, None], "score_pct": 0.0}]},
    "cbeta": {"status": "ok", "n_total": 132, "n_outliers": 2, "percent_outliers": 1.5, "cutoff_A": 0.25,
              "residues": [{"chain": "A", "resseq": "28", "icode": "", "resname": "THR",
                            "deviation_A": 0.371, "outlier": True},
                           {"chain": "A", "resseq": "34", "icode": "", "resname": "THR",
                            "deviation_A": 0.54, "outlier": True},
                           {"chain": "A", "resseq": "40", "icode": "", "resname": "ALA",
                            "deviation_A": 0.1, "outlier": False}]},
    "omega": {"status": "ok", "n_peptides": 143, "n_cis_pro": 0, "n_cis_general": 0, "n_twisted": 0},
    "geometry": {"targets": "conformation-dependent library", "scope": "polymer heavy atoms only",
                 "bonds": {"n_total": 1145, "rmsz": 0.977, "n_outliers_4sigma": 1,
                           "n_outliers_5sigma": 0, "percent_outliers_4sigma": 0.09,
                           "outliers": [{"chain": "A", "resseq": "28", "icode": "", "resname": "THR",
                                         "atoms": ["CA", "CB"], "z": 4.91, "ideal": 1.532,
                                         "model_value": 1.61}]},
                 "angles": {"n_total": 1537, "rmsz": 1.989, "n_outliers_4sigma": 51,
                            "n_outliers_5sigma": 20, "percent_outliers_4sigma": 3.32,
                            "outliers": [{"chain": "A", "resseq": "106", "icode": "", "resname": "ARG",
                                          "atoms": ["CD", "NE", "CZ"], "z": 22.03, "ideal": 124.4,
                                          "model_value": 155.24},
                                         {"chain": "A", "resseq": "28", "icode": "", "resname": "THR",
                                          "atoms": ["N", "CA", "CB"], "z": -11.44, "ideal": 110.46,
                                          "model_value": 92.7},
                                         {"chain": "A", "resseq": "50", "icode": "", "resname": "PHE",
                                          "atoms": ["N", "CA", "C"], "z": -30.5, "ideal": 111.0,
                                          "model_value": 80.0}]},
                 "chirality": {"n_total": 167, "n_inverted": 0, "n_handedness_swaps": 0,
                               "n_tetrahedral_outliers": 1}},
    "molprobity_score": {"value": 3.04, "clashscore": 29.17, "rota_out_pct": 1.64,
                         "rama_fav_pct": 91.55, "formula": "mmtbx"},
    "not_covered": ["clashscore (needs reduce+probe)", "ligand geometry", "density fit"],
}

STAND_IN = r'''
import json, os, sys
args = sys.argv[1:]
mode = open(os.environ["STAND_IN_MODE"]).read().strip() if os.environ.get("STAND_IN_MODE") else ""
open(os.environ["STAND_IN_LOG"], "w").write(json.dumps({"argv": args, "stdin": sys.stdin.read()}))
canned = json.load(open(os.environ["STAND_IN_REPLY"]))
if mode == "exit3":
    print(json.dumps({"error": "cctbx is not installed"})); sys.exit(3)
if mode == "exit2":
    print(json.dumps({"error": "cannot read input"})); sys.exit(2)
if mode == "exit4":
    print(json.dumps({"error": "validator crashed"})); sys.stderr.write("Traceback..."); sys.exit(4)
if mode == "garbage":
    print("this is not json"); sys.exit(0)
if mode == "silent":
    sys.exit(0)
if mode == "error_but_exit0":
    print(json.dumps({"error": "something"})); sys.exit(0)
if mode == "exit4_with_result":
    print(json.dumps(canned)); sys.exit(4)
if mode == "score_always":
    canned["molprobity_score"] = {"value": 9.9, "clashscore": 1.0}
    print(json.dumps(canned)); sys.exit(0)
if mode == "no_rama":
    canned.pop("ramachandran")
if "--clashscore" not in args:
    canned["molprobity_score"] = None
print(json.dumps(canned))
'''


class Install:
    """A stand-in venv plus a stand-in validator, in a temp dir."""

    def __init__(self, root: Path, reply=None, provenance=True):
        self.root = root
        (root / "venv" / "bin").mkdir(parents=True)
        (root / "venv" / "bin" / "python").write_text("")
        if provenance:
            (root / "venv" / "PROVENANCE.json").write_text(json.dumps(
                {"chem_data_rev": geometry.CHEM_DATA_REV, "geostd_rev": geometry.GEOSTD_REV}))
        (root / "validate.py").write_text(STAND_IN)
        (root / "reply.json").write_text(json.dumps(reply if reply is not None else REAL))
        self.env = {geometry.CCTBX_DIR_ENV: str(root / "venv"),
                    geometry.VALIDATOR_ENV: str(root / "validate.py"),
                    "STAND_IN_REPLY": str(root / "reply.json"),
                    "STAND_IN_LOG": str(root / "log.json"),
                    "STAND_IN_MODE": str(root / "mode")}
        (root / "mode").write_text("")

    def mode(self, name):
        (self.root / "mode").write_text(name)

    def run(self, *args, **kw):
        with mock.patch.dict(os.environ, self.env):
            return geometry.geometry(*args, **kw)

    def row(self):
        with mock.patch.dict(os.environ, self.env):
            return geometry.backend_row()

    def seen(self):
        return json.loads((self.root / "log.json").read_text())


# ------------------------------------------------------------------------ the checks
section("absent: refuses by name and substitutes nothing")
with tempfile.TemporaryDirectory() as tmp:
    nothing = {geometry.CCTBX_DIR_ENV: str(Path(tmp) / "nothing")}
    with mock.patch.dict(os.environ, nothing):
        ready, why = geometry.geometry_ready()
        reply = geometry.geometry("ATOM")
        row = geometry.backend_row()
    check("no venv: not ready, and the reason names the install command",
          ready is False and "tools/cctbx_validate/install.sh" in why, why[:70])
    check("an absent reply carries no percentage at all",
          reply["available"] is False and not {"ramachandran", "rotamer", "cbeta", "bonds"} & set(reply))
    check("the row says so and has not run", row["available"] is False and row["has_ever_run_here"] is False
          and row["id"] == "cctbx" and "install.sh" in row["how_to_install"])
    with mock.patch.dict(os.environ, {**nothing, geometry.VALIDATOR_ENV: str(Path(tmp) / "missing.py")}):
        (Path(tmp) / "venv-ok" / "bin").mkdir(parents=True)
        (Path(tmp) / "venv-ok" / "bin" / "python").write_text("")
        with mock.patch.dict(os.environ, {geometry.CCTBX_DIR_ENV: str(Path(tmp) / "venv-ok")}):
            ready, why = geometry.geometry_ready()
    check("a venv with no wrapper beside the package is absent, and says the wrapper is missing",
          ready is False and "validate.py" in why, why[:70])

section("what it returns (stand-in validator printing the real shape)")
with tempfile.TemporaryDirectory() as tmp:
    box = Install(Path(tmp))
    got = box.run("ATOM  stand-in\n", worst=2)
    check("it ran", got.get("ran") is True, str(got.get("why", "")))
    check("Ramachandran percentages are carried as the validator gave them",
          got["ramachandran"]["percent_outliers"] == 2.11 and got["ramachandran"]["n_outliers"] == 3
          and got["ramachandran"]["percent_favored"] == 91.55)
    check("`worst` lists OUTLIERS only, most improbable first, with insertion codes kept",
          [w["residue"] for w in got["ramachandran"]["worst"]] == ["A 7A GLY", "A 11 SER"],
          str([w["residue"] for w in got["ramachandran"]["worst"]]))
    full = box.run("x")
    check("by default `worst` holds every OUTLIER and no residue that is merely allowed",
          [w["residue"] for w in full["ramachandran"]["worst"]] == ["A 7A GLY", "A 11 SER", "A 5 ASP"]
          and [w["residue"] for w in full["cbeta"]["worst"]] == ["A 34 THR", "A 28 THR"],
          str([w["residue"] for w in full["ramachandran"]["worst"]]))
    check("`worst` is capped by the argument", len(box.run("x", worst=1)["ramachandran"]["worst"]) == 1
          and box.run("x", worst=0)["ramachandran"]["worst"] == [])
    check("C-beta worst is the deepest deviation first and leaves out the non-outlier",
          [w["residue"] for w in got["cbeta"]["worst"]] == ["A 34 THR", "A 28 THR"])
    check("bond and angle RMSZ come through, worst by |z| with the sign ignored",
          got["bonds"]["rmsz"] == 0.977 and got["angles"]["rmsz"] == 1.989
          and [w["residue"] for w in box.run("x")["angles"]["worst"]]
          == ["A 50 PHE", "A 106 ARG", "A 28 THR"])
    check("no local path from the validator reaches the reply",
          "/Users/" not in json.dumps(got) and "input_path" not in json.dumps(got))
    check("the reply says what it was checked against, and what it is not",
          "wwPDB" in got["checked_against"] and "Not a clashscore" in got["not_this"])
    check("with no clashscore given there is no overall score and the not-covered list keeps its line",
          "molprobity_score" not in got and "clashscore (needs reduce+probe)" in got["not_covered"])
    box.run("ATOM  stand-in\n")
    seen = box.seen()
    check("the structure goes to the validator on stdin, with no clashscore flag",
          seen["argv"] == ["-"] and seen["stdin"].startswith("ATOM"), str(seen["argv"]))

    with_score = box.run("x", clashscore=29.17)
    check("a clashscore is passed through, and the overall score appears, labelled",
          box.seen()["argv"] == ["-", "--clashscore", "29.17"]
          and with_score["molprobity_score"]["value"] == 3.04
          and "NOT compared" in with_score["molprobity_score"]["note"])
    check("and the stale `clashscore (needs reduce+probe)` line is dropped",
          not any(item.startswith("clashscore") for item in with_score["not_covered"])
          and "density fit" in with_score["not_covered"])
    check("a boolean is not a clashscore", "--clashscore" not in (box.run("x", clashscore=True) and box.seen()["argv"]))
    check("None is not a clashscore", "--clashscore" not in (box.run("x", clashscore=None) and box.seen()["argv"]))
    check("a tested install carries no data warning, and the row says it has run",
          "warning_data" not in got and box.row()["has_ever_run_here"] is True and box.row()["available"])

section("failures are `ran: false` with a reason, never a zero")
with tempfile.TemporaryDirectory() as tmp:
    box = Install(Path(tmp))
    for mode, label, available in (("exit2", "exit 2 (input refused)", True),
                                   ("exit4", "exit 4 (crashed)", True),
                                   ("garbage", "output that is not JSON", True),
                                   ("silent", "no output at all", True),
                                   ("error_but_exit0", "an error object with exit 0", True),
                                   ("no_rama", "a reply with no Ramachandran section", True)):
        box.mode(mode)
        got = box.run("ATOM")
        check(f"validator: {label} -> no number, with the reason",
              got.get("ran") is False and got.get("available") is available
              and not {"ramachandran", "rotamer", "bonds"} & set(got) and got.get("why"),
              str(got.get("why", ""))[:70])
    box.mode("exit4_with_result")
    got = box.run("ATOM")
    check("validator: a COMPLETE answer with exit 4 is still refused (the exit code decides)",
          got.get("ran") is False and "ramachandran" not in got, str(got.get("why", ""))[:70])
    box.mode("score_always")
    got = box.run("ATOM")
    check("a score the validator volunteers without being given a clashscore is not passed on",
          got.get("ran") is True and "molprobity_score" not in got)
    box.mode("exit3")
    got = box.run("ATOM")
    check("validator exit 3 means not installed: absent, with the install command",
          got["available"] is False and "install.sh" in got["why"])
    box.mode("")
    for bad in (b"ATOM", None, 12):
        got = box.run(bad)
        check(f"{type(bad).__name__} instead of text is refused, not raised",
              got.get("ran") is False and "ramachandran" not in got)

section("isolation")
with tempfile.TemporaryDirectory() as tmp:
    box = Install(Path(tmp))
    planted = Path(tmp) / "planted"
    planted.mkdir()
    (planted / "json.py").write_text("raise RuntimeError('a planted module was imported')\n")
    with mock.patch.dict(os.environ, {"PYTHONPATH": str(planted)}):
        got = box.run("ATOM")
    check("the wrapper runs isolated (-I): a planted `json.py` on PYTHONPATH is not imported",
          got.get("ran") is True, str(got.get("why", ""))[:80])

section("provenance and backbone-only")
with tempfile.TemporaryDirectory() as tmp:
    box = Install(Path(tmp), provenance=False)
    got = box.run("x")
    check("data with no provenance file still runs, but the reply warns and the row has not 'run here'",
          got["ran"] is True and "warning_data" in got and box.row()["has_ever_run_here"] is False)
with tempfile.TemporaryDirectory() as tmp:
    box = Install(Path(tmp))
    (box.root / "venv" / "PROVENANCE.json").write_text(json.dumps(
        {"chem_data_rev": "0" * 40, "geostd_rev": geometry.GEOSTD_REV}))
    check("a different chem_data revision than the one measured is flagged",
          "warning_data" in box.run("x") and box.row()["has_ever_run_here"] is False)
backbone = json.loads(json.dumps(REAL))
backbone["input"]["protein_backbone_only"] = True
backbone["rotamer"] = {"status": "not_measured", "note": "no side chains"}
backbone["cbeta"] = {"status": "not_measured", "note": "no side chains"}
with tempfile.TemporaryDirectory() as tmp:
    got = Install(Path(tmp), reply=backbone).run("x")
    check("a bare backbone says NO SIDE CHAINS, and rotamer/C-beta stay not_measured, never 0%",
          "NO SIDE CHAINS" in got["warning"] and got["rotamer"]["status"] == "not_measured"
          and "percent_outliers" not in got["rotamer"] and got["cbeta"]["status"] == "not_measured")

# ---------------------------------------------------------------------- the real install
section("real cctbx validator against wwPDB" if RUN else "real validator (skipped; --run)")
if RUN:
    ready, why = geometry.geometry_ready()
    check("the cctbx install is present", ready, why[:90])
    if ready:
        check("its reference data is the pair the agreement was measured on", geometry.verified_here())
        for entry, (rama, rota, bond, angle) in WWPDB.items():
            got = geometry.geometry((FIXTURES / f"{entry.lower()}.pdb").read_text())
            check(f"{entry}: ran", got.get("ran") is True, str(got.get("why", ""))[:70])
            if not got.get("ran"):
                continue
            check(f"{entry}: Ramachandran outliers equal wwPDB's {rama}%",
                  abs(got["ramachandran"]["percent_outliers"] - rama) < 0.01,
                  f"ours {got['ramachandran']['percent_outliers']}")
            check(f"{entry}: rotamer outliers equal wwPDB's {rota}%",
                  abs(got["rotamer"]["percent_outliers"] - rota) < 0.01,
                  f"ours {got['rotamer']['percent_outliers']}")
            check(f"{entry}: bond RMSZ within 3% of wwPDB's {bond}",
                  abs(got["bonds"]["rmsz"] - bond) / bond <= 0.03, f"ours {got['bonds']['rmsz']}")
            check(f"{entry}: angle RMSZ within 3% of wwPDB's {angle}",
                  abs(got["angles"]["rmsz"] - angle) / angle <= 0.03, f"ours {got['angles']['rmsz']}")
        bare = "".join(line for line in (FIXTURES / "1ubq.pdb").read_text().splitlines(True)
                       if not line.startswith(("ATOM", "HETATM")) or line[12:16].strip() in
                       ("N", "CA", "C", "O"))
        got = geometry.geometry(bare)
        check("a backbone-only ubiquitin: warned, and rotamer and C-beta are not_measured",
              got.get("ran") is True and "NO SIDE CHAINS" in got.get("warning", "")
              and got["rotamer"]["status"] == "not_measured"
              and got["cbeta"]["status"] == "not_measured",
              str(got.get("rotamer", {}).get("status")))
        cll = (FIXTURES / "1cll.pdb").read_text()
        scored = geometry.geometry(cll, clashscore=29.17)
        check("the overall score appears only when a clashscore is given, and is mmtbx's number",
              "molprobity_score" not in geometry.geometry(cll)
              and abs(scored["molprobity_score"]["value"] - 3.04) < 0.01,
              str(scored.get("molprobity_score", {}).get("value")))

print(f"\n{passed} passed, {failed} failed" + ("" if RUN else "  (add --run for the real validator)"))
sys.exit(1 if failed else 0)
