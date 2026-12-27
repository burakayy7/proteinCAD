# What in proteinCAD limits commercial use

**Status, 20 Dec 2026: proteinCAD is non-commercial** (the owner's statement). This page is the
list to open the day that stops being true, or the day anything here is shown to a company, sold,
offered as a paid service, or handed to somebody else as an image. It is not legal advice, and the
rows say plainly which terms were read from the licence itself and which were not.

How to read the **Checked** column: *read* = the licence text or the model card was fetched and
read on 20 Dec 2026 (the sources are listed in the last section); *tag* = read at the exact version this
project pins, which is not always what is on the default branch; *card* = only a one-line licence
tag or a model card was read, not a licence text; *not read* = nothing was.

`tools/check_licences.py` fails if a `*_LICENCE` constant is added to the code and not written
down here, so this page cannot silently fall behind the engines.

## 1. Blocks commercial use

| Component | Constant / where | Terms | Checked |
|---|---|---|---|
| **PyRosetta** (and Rosetta) | `ROSETTA_LICENCE` in `proteincad/landscape.py`; the `rosetta` row of `stereochemistry` (`proteincad/stereo.py`); `scan_landscape`'s energy backend; the RPXDock protocols that need it (`docs/rpxdock.md`). The sibling repo `simulations` has a `pyrosetta` engine too | Free for academic, non-profit and government use. Commercial use needs a **paid licence from the University of Washington (CoMotion)**, and fee-for-service work counts as commercial. Using it as a library inside another program does not remove the need, per a RosettaCommons forum post | read (pyrosetta.org page and a search summary of UW's page; UW's own text not read) |
| **ESM3 open weights** | `ESM3_LICENCE` in `proteincad/colab_worker.py`; the ESM3 engine | **Unresolved, treat as blocking until it is settled.** Our own notes (README, `colab_worker.py`) say EvolutionaryScale's licence is non-commercial; they were written earlier and were not re-checked until now. On 20 Dec 2026 the model card says only "This repository is under a MIT license", pointing at a repository `LICENSE.md` that is MIT, copyright 2026 Chan Zuckerberg Biohub. The card does not say the **weights** are MIT | card, plus the repository LICENSE.md read |

Nothing else read so far restricts commercial use.

## 2. Allowed commercially, with conditions you have to keep

| Component | Constant / where | Terms | Checked |
|---|---|---|---|
| **reduce v4.7 and probe 02.26** (the clashscore) | pinned commits in `proteincad/stereo.py`; built into `~/.proteincad/molprobity`, never vendored | At the **pinned versions** the terms are a custom notice, not Apache: free software, "free to redistribute or modify under the conditions that (1) this notice is not removed or modified in any way and (2) any modified versions of the program are also available for free". `reduce` also carries a UCSF paragraph that asks documentation and advertising to acknowledge UCSF. **probe 02.26 has no licence file at all**: the notice is the header of `probe.c`. The default branch of both is now Apache-2.0, so moving the pins off these tags changes the terms and would need the agreement with wwPDB re-measured | tag |
| **NVIDIA Open Model License** (Proteina-Complexa) | `PROTEINA_LICENCE` in `colab_worker.py` | The card says "ready for commercial use" and the agreement's grant includes "sell". Conditions: anyone you give the model to gets the agreement and a notice file saying "Licensed by NVIDIA Corporation under the NVIDIA Open Model License"; the licence **ends if you bring a copyright or patent suit alleging the model infringes**; **NVIDIA may update the agreement and you must comply or stop** | read (the agreement, June 2024 version) |
| **CCP4 monomer library** (`mon_lib`, used by the cctbx validator) | `tools/cctbx_validate/`, `~/.proteincad/cctbx` | LGPL 2.1 with an extra clause: you may combine or link it into your own work and distribute that on your own terms if you give prominent notice with each copy and provide the library's complete source, including your changes to it | read (local `COPYING`) |
| **cctbx and geostd** | same | BSD-style, three clauses (Regents of the University of California / Lawrence Berkeley National Laboratory): keep the notice in source and in binary documentation, and do not use the names to endorse a product | read |
| **OpenMM** (lives in the `simulations` repo; proteinCAD calls it through `proteincad/assay_bridge.py` and never imports or ships it; the bridge always asks for the CPU platform) | `simulations/.venvs/openmm`, `proteincad/assay_bridge.py` | Core API, Reference and CPU platforms: MIT. **CUDA and OpenCL platforms: LGPL.** One module (PdbxReader) is CC-BY 3.0. Relevant here only if OpenMM ever runs inside a proteinCAD image on a GPU | read |
| **three.js** (vendored in `web/vendor/`) | `web/vendor/` | MIT: keep the notice | read |
| **PDBFixer** | in the `simulations` OpenMM environment | MIT | read |

## 3. Permissive: copyright notice only

| Component | Constant / where | Terms | Checked |
|---|---|---|---|
| RFdiffusion | `RFDIFFUSION_GIT` | BSD, University of Washington: "covers both the source code and model weights" | read |
| RFdiffusion-AllAtom | `RFAA_LICENCE` | BSD, University of Washington; same sentence about weights | read |
| RFdiffusion3 ("foundry") | `RFD3_LICENCE` | BSD 3-Clause, Institute for Protein Design: covers code and weights | read |
| PLACER | `PLACER_LICENCE` | BSD 3-Clause, University of Washington: covers code and weights | read |
| Boltz-1 | `BOLTZ_LICENCE` | MIT code; the Boltz-1 card says "freely used for both academic and commercial purposes", weights included | read |
| Boltz-2 weights | `BOLTZ_LICENCE` | Licence tag MIT, but the model card is **empty**: the tag is all there is | card |
| LigandMPNN | `LIGANDMPNN_LICENCE` | MIT; the README says "the code and model parameters are available under the MIT license". Its side-chain packing uses OpenFold helper functions: **their licence was not checked** | read |
| ProteinMPNN | `PROTEINMPNN_GIT` | MIT code. The weights are not named in what was read | read (code only) |
| ESMFold weights | `ESMFOLD_MODEL` | Licence tag MIT on the model card, nothing more | card |
| RPXDock | `RPXDOCK_LICENCE` | Apache 2.0, Will Sheffler. **But see section 4: willutil** | read |

## 4. Not settled, and worth a decision before anything is shared

- **willutil has no licence.** RPXDock cannot run without it, GitHub detects no licence file and
  its API says `license: null`. With no licence the author keeps all rights, so **the worker
  image that contains it should not be given to anyone**, and commercial use is not covered.
  Ask the author in writing, or stop using it. (`docs/rpxdock.md`)
- **The Top8000 reference data** (`rotarama_data` and the rest of `chem_data`, used for the
  Ramachandran and rotamer percentages): **no licence file ships with it** in the installed
  copy and the project page could not be read. An earlier note here said CC-BY-4.0; that was an
  agent's report and is **not confirmed**. Check before publishing anything built on it.
- **Transitive dependencies were not audited**: PyTorch and friends, DGL, the SE(3)-Transformer
  that RFdiffusion pulls in, OpenFold code, the CUDA base images and their EULA. Each engine's own
  licence is above; what that engine installs is not.
- **Weights in our own bucket** are a redistribution. The BSD and MIT licences above allow that
  with the notice; the NVIDIA agreement needs its notice file; ESM3 depends on how row 1 settles.

## 5. The day proteinCAD is commercial

1. **PyRosetta/Rosetta:** buy the UW licence, or remove the `rosetta` backend row, the landscape
   energy, the RPXDock modes that need it, and the `simulations` `pyrosetta` engine.
2. **ESM3:** read the weights' terms from EvolutionaryScale or Biohub directly and write the
   answer in section 1; do not rely on the card's one line.
3. **willutil:** permission or removal.
4. **reduce and probe:** the "modified versions must also be free" condition applies to you if you
   change them. Either leave them unmodified or move to the Apache-2.0 default branch and re-run
   `tools/molprobity_vs_wwpdb.py`.
5. **A notices file** for everything in sections 2 and 3 (BSD and MIT notices, the NVIDIA line,
   the LGPL source offer for `mon_lib`), shipped with any image or download.
6. **The Top8000 data:** settle its licence first.

## Where each row was read (20 Dec 2026)

The licence files themselves, from their repositories: RosettaCommons/foundry (`LICENSE.md`),
baker-laboratory/rf_diffusion_all_atom, baker-laboratory/PLACER, RosettaCommons/RFdiffusion,
willsheffler/rpxdock, jwohlwend/boltz, dauparas/LigandMPNN, dauparas/ProteinMPNN,
cctbx/cctbx_project, phenix-project/geostd, openmm/openmm (`Licenses.txt`), openmm/pdbfixer,
mrdoob/three.js, evolutionaryscale/esm (`LICENSE.md`); `reduce` at tag v4.7 and the header of
`probe.c` at tag 02.26 (the files `setup` actually builds); the NVIDIA Open Model License
Agreement (June 2024 PDF) as extracted text. Model cards: boltz-community/boltz-1 and boltz-2,
biohub/esm3-sm-open-v1, esmfold_v1, and NVIDIA's Proteina-Complexa card. The willutil row is
GitHub's own report (no licence file, `license: null`). The local files read were the installed
`reduce` licence, `geostd`, and `mon_lib/COPYING`. PyRosetta: the pyrosetta.org licensing page and
a search result from the UW CoMotion product page. A web page or card can change; the date above
is when each was read.
