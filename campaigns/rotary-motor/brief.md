# rotary-motor

Goal: A de novo protein rotary motor: a rotor, an axle, and eventually a stator

## What we believe now

- **`link_lobes` joins two placed lobes into ONE chain and diffuses the linker (2 Dec, no
  GPU job).** n linker residues span <= (n+1) x 3.8 A.
- **`normal_modes` takes `hinge: {fixed, moving, pivot}` (2 Dec, unused).** A mode's `turn`
  is a `group_rotation` origin and axis. **Read `best_mode_overlap` against `typical_axis`,
  not `overlap`:** rigid lobes turn about any axis (calmodulin 0.991 made-up vs 0.992
  median). **Use `iterations: 140`.**
- **RFdiffusion renumbers a chain it builds from 1.** The worker reads the contig; masked
  (`inpaint_seq`) residues are declined.
- **An ion plus its donors is RFdiffusion3 `enzyme` or `motif` with the ion as `ligand`,
  never the `ligand` protocol** (it sends no protein). No GPU job has used it. `enzyme`
  orders residues through `unindex`: `A1-66,12,B1-66` is two domains, gap 12.
- **`place_ion` puts the ion in the file, so a DESIGN can be measured.** Give `at`, the
  coordinating atoms, never a typed `position` (0.5 A off is refused 18% of the time).
- **PLACER `ligand` refuses a lone ion (1 Dec); `pocket` is preorganisation, not the ion.**
  `ligand` on a molecule fails until `build.sh image` (live image predates the fix).
- **Holo/apo pairs: `strip_ligand`, never `crop_structure`.**
- **A weight is an objective, not a preference** (sweep +1 to -1: only -1 beat its
  shuffled control). Read `realized`, never `margin`.
- **An ion-gated hinge is a conditional crosslink, not a trigger:** donors must span the
  hinge and the site must NOT survive in the open state; read `across_split` FIRST. **Prefer
  context to coefficients:** ion in the closed state only, one unweighted tied LigandMPNN job
  -- which has never run hosted (3 jobs failed in 32 s; needs `build.sh weights ligandmpnn`).
- **`find_placement` takes `require`: put the criterion IN the sweep.** C4 rotor: the
  best-packing arrangement FAILED A10. When none passes, read `required[].across_the_sweep`.
- **Binding and motion passing separately is not coupling (16 Dec; `coupling_plan`).**
  `metal_site` plus `switch_evidence` is a protein that binds zinc and a protein that
  hinges: two findings. The tool returns the experiment that tests them as one event --
  reporter pairs (ranges per condition), a control pair in `hold_still` that must not
  separate, the donor mutant, seven bench controls all `required_not_run`, a decision rule.
  **Judge separation on efficiency, not distance** (E is flat outside 0.1-0.9). `r0`,
  `reach`, `kd_tolerance_fold` required, no default. **Never run on a design.**

- **`stereochemistry`: strain, overlaps, buried unsats (17 Dec).** No MolProbity here, so
  **no clashscore and no Ramachandran or rotamer verdict** -- the angles underneath them,
  thresholds echoed as conventions. Read `side_chains` FIRST: poly-glycine says NOTHING TO
  CHECK and zeros read as a pass. `interface` gives the polars buried BY THE CLOSURE.
  **Check a new geometric measure against a known structure:** three were wrong and each
  looked right (mirrored dihedral, phi +-180, calcium read as the worst clash).

- **A prompt for Bob is a pre-registered protocol (4 Dec; `docs/prompting-bob.md`).** Test
  each load-bearing word; ban inputs for de novo (870 of 870); a positive control through
  every gate first; hit-rate arithmetic; budget in units; a route-change trigger. His stops
  were the harness, not the model: `high` effort and a STOP CHECK after >=6 calls now.
  **All unmeasured**, and effort moved 21 to 133 reasoning tokens a turn, 1 to 2 Dec.

## What failed and why

- **Four `enzyme` backbones, seven donors pinned:** insertion_rmsd 1.63-2.64 against a 1 A
  bar. Next: pin 3-4 spanning donors, or build by construction. Neither has run.
- The earlier calcium hinge TYPED `merge_structures turn: 40` as its open state: all six
  designs failed `architecture`. An imposed rotation is not a state.
- **Gate-first hinge prompts designed no sequence** (9 jobs 1 Dec, 6 on 2 Dec); two of six
  gates were retracted and the benchmark never run through them. Zinc conjunction 0 of 52.

## Open questions

- **Nothing here is live.** Site files (`hinge`, the `place_ion` suggestion, `coupling_plan`)
  go with `tools/push-adumbra.sh`; the lone-ion refusal, `ligandmpnn_status` and `published`
  need `cdk deploy` and a new machine; the linker work also needs `build.sh image`.
- No RFdiffusion run has used `group_distance` or `group_rotation`.
- Does holo-closed/apo-open unweighted LigandMPNN give a preference? Not before its weights
  are published; `preference` uses ProteinMPNN, blind to the ion.
- The weight sweep used a TYPED second state; never run on a sampled pair.
- Boltz-2 unstarted; no calcium affinity from it.
- Will Bob reach for the new gates on a design -- `hinge`, `coupling_plan`,
  `stereochemistry` -- and report "coupling unmeasured" rather than "it switches"? Never
  tried; `web/` is unpushed, so Bob has none of the last two. `hinge`'s thresholds were set
  after looking at calmodulin and ubiquitin. `check_campaign.py` fails on six older lessons
  (lines 44-49); do not edit them.
- Does the section 7 prompt in `docs/prompting-bob.md` beat the 2 Dec one at fixed effort and
  worker? Never run.
