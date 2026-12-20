# de-novo-hinge

Goal: A de novo two-lobe hinge in one chain, built by construction, then gated with zinc

Opened 20 Dec 2026, after the zinc-gated campaigns (`380486715fca555d`, `42470105eab5eda4`).
Nothing has been submitted under this campaign; no GPU job has run.

## What we believe now

- **Build by construction, not by conjunction.** The 2 Dec zinc stage passed 0 of 52:
  11/52 four donors within 3 A, 2/52 two separated lobes, 3/52 a collective softest mode,
  about 1 in 2,100 if independent, 0.02 expected hits. Two lobes designed apart, placed,
  then joined with `link_lobes` replaces that with four stages each passing most of what
  enters it. ROUND 1 CARRIES NO TRIGGER.
- **The gates are calibrated, on calmodulin 1CLL, free (20 Dec).** `measure_structure`
  split `resi 5-75` against `resi 82-147`: separation 37.8 A, radii 12.17 and 11.56, bar
  21.36, `separate` true. `normal_modes` `hinge {fixed, moving, pivot: resi 76-81}`,
  `iterations: 140`: **`best_mode_overlap` 0.9911 against `typical_axis.best_mode_overlap`
  0.8216** -- it discriminates, while cumulative `overlap` (0.9913 vs 0.9906) does not.
  Mode-1 collectivity is only **0.7181**, so a 0.6 bar is a label, never a door.
- **Do not change the trigger metal.** LigandMPNN has never run hosted (weights not in the
  bucket), so a sugar or nucleotide pocket gets designed away by blind ProteinMPNN;
  calcium's EF-hand mechanism is allosteric and there is no energy function here, and
  calcium already failed (insertion_rmsd 1.63-2.64 A against a 1 A bar, seven donors
  pinned). Zinc His2Cys2 is the only trigger that is a geometric crosslink.
- **Throughput is not the limit.** RFd3 on the hosted T4: ~35 s a design (2, 3 and 6
  designs in 86, 156, 217 s at 140 residues, 200 steps). The quota counts **jobs, not
  designs**, 20 a day. Ask for 8-16 designs a job. ESM3 `generate` has no held-atom
  control, Proteina-Complexa has never produced a design.
- **Order checks by evidence strength:** sequence and fold-check early, screen later. Two
  campaigns spent 9 and 6 GPU jobs on backbone gates and designed no sequence.
- **Retracted gates, do not reinstate:** pivot must sit in the linker; lobes clearly
  unequal in `per_chain`. A pivot at the domain boundary is not a failure, and equal lobe
  amplitudes are what two near-equal counter-rotating lobes look like.

## What failed and why

- **His146 zinc candidate is not an MD target (20 Dec).** Apo/holo lobe separations
  20.71-21.17 vs 22.87-24.22 A differ inside replicate noise and in the direction opposite
  to the hypothesis; His146 is the C-terminal residue, so the bridge tethers a tail; the
  independent apo model has a 2.35 A Cys36 SG to His146 carbonyl clash and fails the
  two-lobe screen, so it is not an open endpoint.
- The earlier calcium hinge typed `merge_structures turn: 40` as its open state: all six
  kept designs failed `architecture` (centres 3-18 A, radii summing 22-29 A).

## Open questions

- Has `link_lobes` ever run on a GPU? No job in any campaign. The dry run is free; the real
  run is unproven end to end.
- What fraction of RFd3 `monomer` designs at 70-75 residues refold under 2.0 A? Unmeasured
  here; it sets the whole budget.
- Round 2 only: can four donors span the split with a site that cannot form in the open
  state? Read `across_split` first.

## The route, as written for Bob

`research/hinge-v2/bob-prompt.md` in the project files: positive control first, one
`monomer` job (12 designs), one `fold_design`, free placement and `link_lobes` dry run, one
`link_lobes` job (8 designs), free gates on all 8, one `fold_design` holding the lobes.
8 GPU jobs. Unrun.
