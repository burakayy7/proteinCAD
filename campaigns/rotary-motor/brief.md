# rotary-motor

Goal: A de novo protein rotary motor: a rotor, an axle, and eventually a stator

## What we believe now

- **`link_lobes` joins two placed lobes into ONE chain (2 Dec, no GPU job);** n residues span
  <= (n+1) x 3.8 A.
- **`normal_modes`: read `best_mode_overlap` against `typical_axis`, not `overlap`** -- rigid
  lobes turn about any axis (calmodulin 0.991 made-up vs 0.992 median). `iterations: 140`;
  `hinge: {fixed, moving, pivot}`; a mode's `turn` is a `group_rotation` origin and axis.
- **RFdiffusion renumbers a chain it builds from 1.** The worker reads the contig; masked
  (`inpaint_seq`) residues are declined.
- **An ion plus its donors is RFdiffusion3 `enzyme` or `motif` with the ion as `ligand`, never
  the `ligand` protocol** (it sends no protein; no GPU job has used it). `enzyme` orders
  residues through `unindex`: `A1-66,12,B1-66` is two domains, gap 12.
- **PLACER `ligand` refuses a lone ion (1 Dec); `pocket` is preorganisation, not the ion.**
- **A weight is an objective, not a preference** (sweep +1 to -1: only -1 beat its shuffled
  control). Read `realized`, never `margin`.
- **An ion-gated hinge is a conditional crosslink, not a trigger:** donors must span the hinge
  and the site must NOT survive in the open state; read `across_split` FIRST. **Prefer context
  to coefficients:** ion in the closed state only, one unweighted tied LigandMPNN job -- never
  run hosted (campaign `ligandmpnn-usable`).
- **Binding and motion passing separately is not coupling (16 Dec; `coupling_plan`):**
  `metal_site` plus `switch_evidence` is two findings. **Judge separation on efficiency, not
  distance.** **Never run on a design.**
- **`stereochemistry` (17 Dec): no clashscore, no Ramachandran or rotamer verdict**; read
  `side_chains` FIRST (poly-glycine says NOTHING TO CHECK). **Check a new geometric measure
  against a known structure:** three were wrong and each looked right.
- **Bob's prompt is a pre-registered protocol** (`docs/prompting-bob.md`, playbook
  `goal-to-protocol-brief`); his stops were the harness (`high` effort, STOP CHECK).
  **Unmeasured.**
- **Playbooks and references in `web/skills/`; a 26 KB prompt (was 121), fixed cost per turn
  63,100 -> 31,500 tokens (20 Dec).** `PROTEINCAD_AGENT_SKILLS=0`, `?compact=0` for an A/B.
  **No real model has read any of it.**
- **Pair apo and holo hinge predictions by SEQUENCE (20 Dec).** The adumbra home-page figure
  pairs another sequence and reads as closing (25.6 -> 24.4 A); the matched pairs open
  (20.65 -> 24.38, 21.14 -> 23.14). **Not corrected; the owner decides.**
- **Two deposited states of one protein (24 Dec; `conformational_shift`, `other_states`,
  `shift_frame`, Motion tab; numbers in `docs/conformational-shift.md`).** Pair by SEQUENCE and
  **collapse the crystallographic copies first** (4AKE vs 1ANK: 22.3 A over both copies, 7.2
  over one). Rigid parts FOUND, not typed; four angles match the literature within 1-3 deg. **A rigid-domain path tears the linker unless relaxed** onto
  the deposits' own bond lengths, domains as anchors (9.26 -> 0.33 A). **Render the page before
  calling a panel done:** two defects on the flagship pair survived every suite, both keyed on
  `chains.copies`, which the chain-restricted path never writes.

## What failed and why

- **Four `enzyme` backbones, seven donors pinned:** insertion_rmsd 1.63-2.64 against a 1 A bar.
  Next: pin 3-4 spanning donors, or build by construction. Neither has run.
- The earlier calcium hinge TYPED `merge_structures turn: 40` as its open state: all six
  designs failed `architecture`. An imposed rotation is not a state. (`findDomains` is the
  answer to this: it derives the split instead of being told.)
- **Gate-first hinge prompts designed no sequence** (9 jobs 1 Dec, 6 on 2 Dec); two of six
  gates were retracted and the benchmark never run through them. Zinc conjunction 0 of 52.

## Open questions

- **Only the shift panel is live** (26 Dec). Site files go with
  `tools/push-adumbra.sh`; the lone-ion refusal,
  `ligandmpnn_status` and `published` need `cdk deploy` and a new machine.
- No RFdiffusion run has used `group_distance` or `group_rotation`.
- Does holo-closed/apo-open unweighted LigandMPNN give a preference? `preference` uses
  ProteinMPNN, blind to the ion.
- The weight sweep used a TYPED second state; never run on a sampled pair.
- Will Bob reach for the gates -- `hinge`, `coupling_plan`, `stereochemistry` -- and report
  "coupling unmeasured" rather than "it switches"? Never tried. `hinge`'s
  thresholds were set after looking at calmodulin and ubiquitin. `check_campaign.py` fails on
  six older lessons (lines 44-49); do not edit them.
- Does the section 7 prompt in `docs/prompting-bob.md` beat the 2 Dec one at fixed effort?
  Never run. Does a model given `ion-gated-hinge-two-state` pivot on a failed gate unprompted?
  Count `skills` events, `load_skill` calls and nudges next campaign. Watch for a two-state or
  ion goal that preloads no playbook (a trigger phrase is the fix, not more prompt).
- **Measure a two-state claim against a deposit the path was not built from**
  (`tools/validate_shifts.mjs`): MBP beats the nearer-endpoint control 13 of 17, adenylate
  kinase **inconclusive** (23 of 25 sit at an end). Does Bob call an angle one "between these
  two deposits" rather than "this is how it opens"? Unread by any model.
