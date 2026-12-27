#!/bin/sh
# Install cctbx (PyPI wheel) + the reference data MolProbity's validators need,
# into one directory outside any repository. No Phenix, no conda, no registration.
#
#   sh tools/cctbx_validate/install.sh [DEST]     (default DEST=~/.proteincad/cctbx)
#
# The two data repositories are pinned to the commits that reproduced wwPDB's Ramachandran
# and rotamer numbers on 20 Dec 2026, and the checkout is refused if it is anything else:
# the contour tables are the instrument, and a newer table is a different one.
#
# Needs: uv, git, python3.11 (any CPython 3.10-3.14 that cctbx-base has a wheel for).
# Result: ~0.7 GB. About a minute on a fast connection.
set -eu
DEST=${1:-$HOME/.proteincad/cctbx}
PY=${PYTHON:-python3.11}
CCTBX_VERSION=${CCTBX_VERSION:-2025.11}
CHEM_DATA_REV=${CHEM_DATA_REV:-63c6b62318377cd0148f7ae4aad5f4bb84c78e46}
GEOSTD_REV=${GEOSTD_REV:-749e620dd6cab5df4b595df2450c96981d987156}
export GIT_LFS_SKIP_SMUDGE=1 GIT_TERMINAL_PROMPT=0

[ -e "$DEST" ] && { echo "refusing: $DEST exists" >&2; exit 1; }
uv venv --python "$PY" "$DEST"
uv pip install --python "$DEST/bin/python" "cctbx-base==$CCTBX_VERSION"

# chem_data (public, gitlab.com/phenix_project): only the directories validation reads.
# libtbx looks for <venv>/chem_data because the venv root is a repository path.
git clone -q --filter=blob:none --no-checkout --depth 1 \
  https://gitlab.com/phenix_project/chem_data.git "$DEST/chem_data"
git -C "$DEST/chem_data" sparse-checkout init --no-cone
printf '%s\n' /rotarama_data/ /cablam_data/ /rama_z/ /rotamer_chi_angles/ /mon_lib/ \
  /amino_acid_resources/ /__init__.py /.gitignore > "$DEST/chem_data/.git/info/sparse-checkout"
git -C "$DEST/chem_data" fetch -q --depth 1 origin "$CHEM_DATA_REV"
git -C "$DEST/chem_data" -c advice.detachedHead=false checkout -q "$CHEM_DATA_REV"
[ "$(git -C "$DEST/chem_data" rev-parse HEAD)" = "$CHEM_DATA_REV" ] \
  || { echo "chem_data is not at the pinned $CHEM_DATA_REV" >&2; exit 1; }

# geostd (github.com/phenix-project/geostd, ~1.5 GB at HEAD): restraint lists plus
# the residues that appear in designed proteins. Add names here to restrain more ligands.
git clone -q --filter=blob:none --no-checkout --depth 1 \
  https://github.com/phenix-project/geostd.git "$DEST/chem_data/geostd"
git -C "$DEST/chem_data/geostd" sparse-checkout init --no-cone
{
  printf '%s\n' '/*.cif' /list/ /rna_dna/ /LICENSE.txt /COPYRIGHT.txt /README.md
  for r in ALA ARG ASN ASP CYS GLN GLU GLY HIS ILE LEU LYS MET PHE PRO SER THR TRP TYR VAL \
           MSE SEP TPO PTR CSO HYP MLY PCA ACE NH2 NME HOH DOD A C G U DA DC DG DT DU I N UNK \
           SO4 PO4 GOL EDO ACT PEG PG4 MPD DMS FMT TRS EPE MES CIT BME IMD NAG MAN BMA GAL GLC \
           FUC NAD NAP FAD FMN ATP ADP AMP ANP GDP GTP HEM HEC SAM SAH COA PLP BOG LDA OLC PLM \
           MYR CLR EOH IPA PE4 CAS CME KCX LLP M3L OCS; do
    l=$(printf '%s' "$r" | cut -c1 | tr 'A-Z' 'a-z')
    printf '/%s/data_%s.cif\n' "$l" "$r"
  done
} > "$DEST/chem_data/geostd/.git/info/sparse-checkout"
git -C "$DEST/chem_data/geostd" fetch -q --depth 1 origin "$GEOSTD_REV"
git -C "$DEST/chem_data/geostd" -c advice.detachedHead=false checkout -q "$GEOSTD_REV"
[ "$(git -C "$DEST/chem_data/geostd" rev-parse HEAD)" = "$GEOSTD_REV" ] \
  || { echo "geostd is not at the pinned $GEOSTD_REV" >&2; exit 1; }

# Compile the Top8000 contour tables into the pickles mmtbx reads.
SP=$("$DEST/bin/python" -I -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
(cd "$DEST" && "$DEST/bin/python" -I "$SP/mmtbx/command_line/rebuild_rotarama_cache.py" >/dev/null)
(cd "$DEST" && "$DEST/bin/python" -I "$SP/mmtbx/command_line/rebuild_cablam_cache.py" >/dev/null)

printf '{"cctbx_base": "%s", "python": "%s", "chem_data_git": "https://gitlab.com/phenix_project/chem_data.git", "chem_data_rev": "%s", "geostd_git": "https://github.com/phenix-project/geostd.git", "geostd_rev": "%s", "installed": "%s"}\n' \
  "$CCTBX_VERSION" "$("$DEST/bin/python" -I -c 'import platform; print(platform.python_version())')" \
  "$(git -C "$DEST/chem_data" rev-parse HEAD)" "$(git -C "$DEST/chem_data/geostd" rev-parse HEAD)" \
  "$(date -u +%Y-%m-%d)" > "$DEST/PROVENANCE.json"
du -sh "$DEST"
