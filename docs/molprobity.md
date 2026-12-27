# The clashscore backend: `reduce` + `probe`

`stereochemistry` used to say "no clashscore" on every call, because none was ever
computed. It now asks the Richardson lab's own programs, and the number agrees with the
one wwPDB publishes. This file is the record of how that was established and where it
stops.

This file covers two instruments, both rows of `stereochemistry`'s `backends` in the server
agent. The **clashscore** (`reduce` + `probe`, `proteincad/stereo.py`) is the first half. The
rest of what MolProbity reports -- Ramachandran, rotamer and C-beta outliers, bond and angle
RMSZ -- is the second half, a separate install (`proteincad/geometry.py` driving
`tools/cctbx_validate/`; see "The rest of MolProbity" below). Neither half computes MolProbity's
overall score alone: with both answering, the `cctbx` row carries mmtbx's own formula over the
three percentages, using the clashscore the `probe` row computed. Neither runs on the hosted site
or in the page agent, whose `backends` rows say "not asked here".

## Install

```bash
python3 -m proteincad.stereo setup     # ~12 s; needs git, cmake and a C/C++ compiler
python3 -m proteincad.stereo status    # what was found, and what setup recorded
python3 -m proteincad.stereo score structure.pdb
```

`setup` clones `reduce` v4.7 and `probe` 02.26 from the Richardson lab's GitHub at **pinned
commits** (it refuses a checkout that is not the commit measured here), builds them,
installs `bin/` and the 55 MB `reduce` het dictionary under `~/.proteincad/molprobity`,
and smoke-tests the result. Nothing is vendored into this repository. `reduce` is
distributed under a notice that lets you redistribute and modify it provided the notice
stays and modified versions are also free; read `share/REDUCE-LICENSE.txt` after install,
and `probe.c`'s header, before building on it.

Setting `PROTEINCAD_MOLPROBITY_DIR` pins the lookup to one directory and stops it falling
back to PATH. The test suites use that to prove the absent state on a machine that has the
tools.

## The recipe

```
reduce -TRIM                                       strip any hydrogens the file came with
reduce -OH -HIS -FLIP -PEN9999 -KEEP -ALLALT       MolProbity's own flags
probe  -U -Quiet -MC -HET -ONCE -CON -NOVDWOUT [-NUClear] "ogt10 not water" "ogt10"
probe  -Quiet -MC -HET -DUMPATOMINFO [-NUClear] "ogt10 not water"      <- the atom count
clashscore = unique atom pairs whose gap is -0.4 A or deeper (probe's class `bo`)
             that are not also a hydrogen-bonded pair (`hb`)
             * 1000 / the atoms probe says it selected
```

This is **mmtbx's own recipe** (`mmtbx/validation/clashscore.py` in cctbx, which is what
the wwPDB pipeline runs), read from its source on 20 Dec. It is not a fit.

### What changed on 20 Dec, and why

The first version of this backend was tuned against wwPDB's numbers on eight entries
(`ogt33`, a recount of atoms in Python, no hydrogen-bond filter, hydrogens always
stripped, never nuclear). Ten entries measured afterwards were within 4.9% and it was
written up as that. An independent reviewer then scored nine more and found the recipe
wrong for high-resolution structures, in ways the ten had not touched (2VB1, a 0.65 A
entry with 1440 alternate-conformer atoms, read 2.10 against wwPDB's 3.63). Reading mmtbx
showed three differences that matter, each one now in the recipe and each pinned by a check:

1. **Occupancy.** mmtbx selects atoms with occupancy over 10% (`ogt10`), not a third, and
   takes the atom count from probe itself. Measured by putting the old cut back on the
   final code: 2VB1 2.09 (wwPDB 3.63), 1EJG 0.00 (1.15), 3LZT 10.59 (13.64); entries with
   almost no alternate conformers (4LZT, 1EXR) move by 1-3%.
2. **A bad overlap that is also a hydrogen bond is not a clash.** Measured by removing the
   filter alone: 2LZM +3.3% and 3NIR +4.0% over wwPDB, and no change on 1UBQ or 1CLL.
3. **Neutron entries use nuclear X-H distances** (`-NUClear`). 5PTI's "+21%" was this, not
   the deposited deuteria as guessed in the first write-up: without the flag the final code
   reads 7.63 against wwPDB's 5.45; with it, 5.45.

Not a difference, though the code follows mmtbx on it: the 0.4 A cut is applied to probe's
`gap` column (field 7) and `worst` reports its `min-gap` (field 6). On 1CLL, 4HHB, 1TIM, 2VB1,
1MBN and 2CI2 the two columns never disagreed about a single row, so only the synthetic rows
in the suite tell them apart.

Two earlier findings stand: **`probe -ONCE` lists a pair from both ends**, so pairs are
counted unordered (counting rows gives 4HHB 234 against 142.3), and **waters are clash
partners** (source `not water`, target everything; stripping ubiquitin's waters takes it
from 10.56 to 5.69).

### Failure is not a zero

`probe` exits 1 on **every** error, so only exit 0 is accepted (the first version accepted
1 and a probe failure read as a clean 0.0). A run that prints no contacts at all for
hundreds of atoms, selects no atoms, or whose `reduce` writes nothing, is `ran: false` with
the reason and stderr. `reduce` exits 1 when it abandons optimising a clique but still
writes a valid structure, so for `reduce` alone 1 is accepted.

## Against wwPDB

wwPDB publishes a clashscore for every entry (`clashscore` on `<Entry>` in the validation
XML, `\sclashscore="` -- a looser pattern also matches the percentile attributes).
Reproduce with `python3 tools/molprobity_vs_wwpdb.py` (needs the network).

**Read the sets honestly.** "First recipe was tuned on" and "first recipe, held out" are
the 18 entries measured before the review. "Added at review" are the nine the reviewer
scored: the recipe was changed *because of* several of them, so they are not independent.
"**Blind**" are ten entries chosen and downloaded after the recipe was final, run once.

| entry | set | this build | wwPDB | diff | atoms |
|---|---|---|---|---|---|
| 1UBQ | first recipe was tuned on | 10.56 | 10.56 | +0.0% | 1231 |
| 1CLL | first recipe was tuned on | 29.17 | 29.17 | +0.0% | 2194 |
| 2LZM | first recipe was tuned on | 11.35 | 11.35 | +0.0% | 2643 |
| 3LZT | first recipe was tuned on | 13.64 | 13.64 | +0.0% | 2272 |
| 5PTI | first recipe was tuned on | 5.45 | 5.45 | +0.0% | 917 |
| 1CRN | first recipe was tuned on | 0.00 | 0.00 | +0.0% | 642 |
| 1TIM | first recipe was tuned on | 114.20 | 114.32 | -0.1% | 7513 |
| 4HHB | first recipe was tuned on | 142.67 | 142.32 | +0.2% | 9014 |
| 1EXR | first recipe, held out | 5.53 | 5.53 | +0.0% | 2893 |
| 3CLN | first recipe, held out | 26.10 | 26.56 | -1.7% | 2184 |
| 1GFL | first recipe, held out | 9.85 | 9.85 | +0.0% | 7206 |
| 1MBN | first recipe, held out | 56.48 | 56.08 | +0.7% | 2532 |
| 1BNI | first recipe, held out | 17.60 | 17.80 | -1.1% | 4944 |
| 1STP | first recipe, held out | 15.81 | 15.81 | +0.0% | 1771 |
| 2PTN | first recipe, held out | 4.26 | 4.26 | +0.0% | 3052 |
| 1A2Y | first recipe, held out | 4.05 | 4.05 | +0.0% | 5428 |
| 1HEL | first recipe, held out | 9.18 | 9.18 | +0.0% | 1960 |
| 2CI2 | first recipe, held out | 18.64 | 18.64 | +0.0% | 1073 |
| 2RH1 | added at review | 5.11 | 5.11 | +0.0% | 7625 |
| 1HSG | added at review | 4.97 | 4.97 | +0.0% | 3218 |
| 1AV1 | added at review | 43.22 | 43.30 | -0.2% | 13188 |
| 1AON | added at review | 68.09 | 68.26 | -0.2% | 119224 |
| 2VB1 | added at review | 3.63 | 3.63 | +0.0% | 2757 |
| 1EJG | added at review | 1.15 | 1.15 | +0.0% | 873 |
| 1US0 | added at review | 3.41 | 3.57 | -4.5% | 6156 |
| 3NIR | added at review | 26.37 | 26.37 | +0.0% | 948 |
| 4LZT | added at review | 2.46 | 2.46 | +0.0% | 2034 |
| 1FKJ | blind | 1.68 | 1.68 | +0.0% | 1789 |
| 2PRK | blind | 15.51 | 15.51 | +0.0% | 3932 |
| 1PGA | blind | 4.68 | 4.68 | +0.0% | 855 |
| 1IGD | blind | 5.39 | 5.39 | +0.0% | 927 |
| 2TRX | blind | 5.61 | 5.61 | +0.0% | 3567 |
| 1BTL | blind | 0.24 | 0.24 | +0.0% | 4083 |
| 3TGI | blind | 4.83 | 4.83 | +0.0% | 4137 |
| 1RRO | blind | 2.45 | 2.45 | +0.0% | 1634 |
| 1CBS | blind | 4.01 | 4.01 | +0.0% | 2246 |
| 1A6M | blind | 9.53 | 9.53 | +0.0% | 2832 |

- **29 of 37 exact to two decimals, 36 within 2%, the worst 1US0 at 4.5%** (21 pairs
  against wwPDB's 22 on 6156 atoms; the cause was not traced).
- **The ten blind entries: all ten exact.** The 27 before them include everything that
  informed the recipe, so the blind ten are the evidence that it generalises; ten is not a
  large sample.
- 1AON (119,224 atoms) takes 8.4 s; most entries 0.3-1.1 s.
- 1CRN is 0.00 on both sides, which says little.

## What this does not show

- **All 37 are deposited X-ray (or X-ray/neutron) structures.** Nothing was compared on a
  predicted or a designed structure, where wwPDB has no number to compare with. The
  clashscore is computed the same way; what it should be read against there is unknown.
- **NMR ensembles are scored on model 1 only**, and the reply says so (`models`). wwPDB's
  figure for an ensemble covers all of them: 1D3Z read 3.28 here against 3.07 in a trial.
- **Ligands beyond haem and four calcium ions were not tested.** `reduce` skips hydrogens on
  a het group missing from its dictionary.
- **A bare backbone reads clean** and the reply says `NO SIDE CHAINS` (fewer than half the
  non-Gly, non-Ala residues have an atom past C-beta). It is the clashscore of a backbone.
- **mmCIF is refused**, not converted; `reduce` here reads PDB format only.
- **It is local.** The hosted site has no Python behind it, and the page agent cannot run
  a binary: its `backends` row stays "not asked here". Hosted use would need `reduce` and
  `probe` in the worker image; nothing has been built for that.
- Phenix's `molprobity` is not driven: no command for it was ever run here.
- Tools found on PATH instead of in the install are used, but the reply carries
  `warning_tools`: the agreement above was measured on the pinned build.

## The checks

`tools/check_molprobity.py`: 55 checks without a download, using stand-in programs that
print real-format rows **and record the arguments they were given**, so the recipe's flags
are pinned as well as its arithmetic. `--run` adds 18 (73 in all) on the real programs: six deposited
structures (`tools/fixtures/rcsb/`: 1CLL, 1UBQ, 2CI2, and the three that broke the first
recipe, 3LZT, 5PTI, 1EJG) within 1% of wwPDB, the premise that real `probe` exits 1 on an
error, the four calcium ions counted, a pushed block of ubiquitin that must score at least
three times worse, and a water-stripped control.

Twenty-three single-line mutations of `stereo.py` were run against the suite on 20 Dec:
all are caught (ignoring `-TRIM`'s output, accepting probe exit 1, dropping the hydrogen-bond
filter, ordered pairs, a third-occupancy cut, never nuclear, dropping `-FLIP`, `-ALLALT` or
`-OH`, cutting on the wrong gap column (synthetic rows only, as above), recounting atoms, keeping every model, skipping the
occupancy fill, accepting reduce's wrong exit codes, no pinned-commit check, swallowing git's
stderr, and others). Three were missed on the first pass and have checks now.

## The rest of MolProbity: Ramachandran, rotamer, C-beta, geometry

`reduce` and `probe` carry no reference distributions, so the clashscore cannot say whether
a backbone is in an allowed region or a side chain in a real rotamer. The PyPI wheel
`cctbx-base` (BSD-3-Clause-LBNL, no Phenix and no registration) plus the Top8000 reference
tables does. It lives in `tools/cctbx_validate/`, and `proteincad/geometry.py` runs it as the
`cctbx` row of `stereochemistry` (a summary: the percentages, the RMSZ and the ten worst of
each; no local path leaves it). `tools/check_geometry.py` pins that row: 36 checks with a
stand-in validator and 51 with the real one, and sixteen single-line mutations of
`geometry.py` all fail it.

```bash
sh tools/cctbx_validate/install.sh            # ~36 s, ~0.8 GB, into ~/.proteincad/cctbx
python3 tools/cctbx_validate/validate.py model.pdb [--clashscore 3.1] [--pretty]
```

`install.sh` needs `uv`, `git` and python3.11, installs `cctbx-base==2025.11`, and checks out
`chem_data` and `geostd` at **pinned commits** (it refuses anything else: the contour tables are
the instrument, and the researcher who built this found a newer table disagreed with wwPDB).
`validate.py` is standard library only and runs `mp_core.py` in the venv in isolated mode;
stdout is always one JSON object, exit 0 analysed / 2 input / 3 not installed / 4 crashed.
Without a structure that has side chains it says `not_measured` for rotamers and C-beta rather
than 0%. The overall MolProbity score is `null` unless a clashscore is passed in, and then it
is mmtbx's own formula.

### Against wwPDB (18 entries, the first eighteen rows of the table above)

| quantity | agreement |
|---|---|
| rotamer outliers % | **identical on 18 of 18** |
| Ramachandran outliers % | identical on 17 of 18; **3LZT is 0.00 against wwPDB's 0.79** |
| bond RMSZ | within 1% on 16 of 18; 3LZT +6.9%, 1EXR +12.0% |
| angle RMSZ | within 2.2% on 16 of 18; **3LZT +62%, 1EXR +34%** |

The researcher who built it compared three entries (1CLL, 4HHB and an NMR ensemble, 1D3Z) and
matched the outlier *sets*, not just the percentages; I ran the other fifteen. The two geometry
failures are the two entries with the most alternate conformers (38% of atoms in 1EXR, 18% in
3LZT; every other entry has under 3%). That is a strong lead and **not a tested cause**: 3LZT is
also the one entry where the Ramachandran number and the clashscore disagree. Until it is
traced, treat a structure with many alternate conformers as one these numbers may not match
wwPDB on.

What was checked by breaking things (researcher, 1CLL and ubiquitin): torsions edited into
forbidden regions are flagged; a scrambled helix takes bond RMSZ from 0.98 to 14; inverted
C-alpha centres are flagged as chirality errors. `tools/check_cctbx.py` (18 fast, 39 with
`--run`) pins the wwPDB agreement on three structures, that plain Engh & Huber targets do
**not** agree (so the default targets are earning their keep), that a pushed block raises the
RMSZ by 40% or more, and the wrapper's contract.

### What it does not cover, and what to check before relying on it

- **No clashscore, no hydrogens, no Asn/Gln/His flips** (that is `reduce` and `probe`, above),
  no ligand geometry (wwPDB uses Mogul), no density fit, no CaBLAM output (data installed,
  not run), no RNA, no planarity.
- Cβ deviation could not be compared with wwPDB: its report does not carry it.
- **Deposited structures only.** Nothing predicted or designed was compared.
- Unknown ligands get a warning and are skipped; ions are excluded and named.
- **Licences were reported by the researcher and not independently checked:** cctbx
  BSD-3-Clause-LBNL; `geostd` BSD-style; the CCP4 monomer library LGPL-2.1 with a linking
  clause; the Top8000 tables CC-BY-4.0 (which needs an attribution before they appear in
  anything this project publishes). Nothing is vendored here: they are fetched onto the
  user's machine by `install.sh`. Read them before redistributing anything.
