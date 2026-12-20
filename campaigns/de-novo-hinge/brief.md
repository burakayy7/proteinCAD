# de-novo-hinge

Goal: A de novo two-lobe hinge in one chain, built by construction, then gated with zinc

Round 1 ran in the browser (Bob campaign `3e82c1be758f8e5c`, 20 Dec 2026): 4 GPU jobs, no
ion, no ligand, no trigger. Job ids are in that campaign's record; no worker hash was
captured here, so nothing is in this ledger.

## What we believe now

- **Round 1 delivered a de novo two-lobe chain, and it is a TETHER, not yet a hinge with
  two states.** `hinge_seq01_sep28.4A_hingeovl0.981_lobeRMSD_0.43_1.42.pdb`: 147 residues,
  lobes refold 0.43 and 1.42 A at pLDDT 86.5, separation 28.37 A against a 19.97 A bar,
  `best_mode_overlap` 0.9811 against a typical axis's 0.7175. **The lobes never touch** --
  no interface, 4 polars buried by the closure, 0 unsatisfied. There is nowhere for an ion
  to bridge, and the gates as written cannot reject a floppy tether.
- **Put `min_contacts` across the pair in the `find_placement` `require` sweep.** What gets
  linked has to be a CLOSED arrangement with a real interface; the open state is then
  sampled, never typed.
- **Gate the predicted inter-lobe orientation too.** All three sequences refolded each lobe
  under 1.5 A while the whole chain came back 9.6-12.1 A away, `moving_part.rotation`
  59-75 degrees: the sequence encodes the lobes, not the arrangement they were linked in.
  Per-lobe refold is evidence about lobes only.
- **Fold one chain per job.** Four lobes merged 150 A apart came back with six real
  ProteinMPNN sequences and `folded: false` on all of them -- the hosted folder predicts one
  chain at a time -- so the lobe gate read 0 of 4 for instrument reasons.
- **The gates are calibrated both ways now.** Calmodulin 1CLL (control, never an input):
  separation 37.8 vs bar 21.36, `best_mode_overlap` 0.9911 vs typical 0.8216, mode-1
  collectivity 0.7181. Decoys, an arbitrary split inside one lobe: `separate: false`,
  `best_mode_overlap` 0.23-0.31. The exact 0.85 and +0.10 lines still rest on one control.
  Collectivity 0.6 stays a LABEL: real calmodulin is 0.72 and the round-1 linkers 0.60-0.62.
- **`link_lobes` works end to end on a GPU** (job 3, contig `A1-73/4-4/A78-147`, 8 designs,
  lobes returned unmoved, numbering held). The placement sweep needs a pre-rotation of the
  second lobe about its own long axis in `merge_structures`, or no arrangement aims its
  N-terminus at the first lobe's C-terminus (closest 26.94 A in 600; 486 clash-free of 1377
  after the fix).
- **Do not change the trigger metal.** LigandMPNN has never run hosted, calcium's EF-hand
  mechanism is allosteric and there is no energy function here (and it failed at
  insertion_rmsd 1.63-2.64 A against a 1 A bar). Zinc His2Cys2 is the only trigger that is a
  geometric crosslink.
- **Throughput is not the limit.** ~35 s a design on the hosted T4; the quota counts JOBS,
  20 a day. Ask 8-16 designs a job. A campaign started from the Bob chat box was silently
  capped at 4 jobs whatever the prompt approved (fixed on branch
  `claude/project-thread-22b37n`, test in `tools/check_bob.mjs`).

## What failed and why

- Round 1's stage 2 lobe gate: 0 of 4, instrument not design (see above).
- Earlier zinc stage: 0 of 52, a ~1 in 2,100 conjunction; earlier calcium hinge: all six
  kept designs failed `architecture` (centres 3-18 A against radii summing 22-29 A).
- His146 zinc candidate is not an MD target: apo/holo separations 20.71-21.17 vs
  22.87-24.22 A differ inside replicate noise and the wrong way, His146 is the C-terminal
  residue, and the independent apo model has a 2.35 A clash and fails the two-lobe screen.

## Open questions

- Can a closed arrangement with a real lobe-lobe interface be linked at all, with a linker
  short enough that the interface survives the diffusion? Unrun.
- Can a sequence hold a designed inter-lobe orientation through an independent prediction?
  Nothing here has.
- Round 2 only: four donors spanning the split, with a site that cannot form in the open
  state. Read `across_split` first.
