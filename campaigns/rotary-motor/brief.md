# rotary-motor

Goal: A de novo protein rotary motor: a rotor, an axle, and eventually a stator

## What we believe now

- **Bob's stops were the harness, not the model.** Over 12 campaigns `medium`
  effort gave 15-180 reasoning tokens a turn, the loop ended on the first prose,
  and twice the person supplied the pivot by hand. 30 Nov: default effort
  `high`; a STOP CHECK after >=6 calls (max 2 pushes, effort floor high, `nudge`
  events); a WORKING A PROBLEM section. **Unmeasured:** reasoning/turn and
  nudges next run.
- **An ion plus the donors that coordinate it is RFdiffusion3 `enzyme` or
  `motif` with the ion as `ligand`, never `ligand`** (it sends no protein, so a
  condition naming a residue is refused). Same six donors, `ligandPose: fixed`:
  both pass preflight, ion held `Z1: ALL`. No GPU job has used this reading.
- **`enzyme` keeps ordered residues through `unindex`, not a contig:**
  `A1-66,12,B1-66` is two whole domains with a 12-residue gap.
- **Template: E-cadherin 1EDH, `metal_site` across chain A 1-100.** A-CA-301's 7
  donors all fall on the far side and it fails; A-CA-302 splits 4 near / 3 far,
  BVS 2.41. A crystal reference, not a design.
- **`place_ion` puts the ion in the file, so a DESIGN can be measured** (in the
  tree). `at` is read ATOM by atom: 1CLL's six coordinating oxygens
  average 0.38 A from the crystal calcium (`metal_site`: CN 6, BVS 2.20,
  acceptable); the same five residues taken WHOLE land 1.69 A inside one of
  their own oxygens and are refused. Name atoms: `(resi 20,22,24 and name OD1)`,
  commas, never plus signs. Donors are held off only to R0 - 0.37 ln z
  (1.71 A for Ca-O), everything else to 2.5 A. `metal_site`, PLACER `ligand`
  and an RFd3 `enzyme` spec naming CA all read what it writes. No GPU job has
  used it.
- **A multi-state `fold_design` puts its states APART; before 30 Nov it did
  not,** so ProteinMPNN's one k-nearest graph saw two fifths of itself as
  foreign contact. **Every earlier multi-state design, the calcium hinge
  included, ran on that geometry.** `keep_states_superposed` reproduces it.
- **A weight is an objective, not a preference.** Hinge sweep, weight on state 2
  from +1 to -1: realized rose from -0.080 to +0.061. Only -1 beat its shuffled
  control, barely, and its sequence stopped being protein-like.
  **Stop quoting -0.5 as a switch.** Read `preference`'s `realized` and
  `verdict`, never `margin`.
- **An ion-gated hinge is a conditional crosslink, not a trigger.** Donors must
  span the hinge, the site must NOT survive in the open state, and the sequence
  must prefer closed-with-ion over open-without-ion. Read `across_split` FIRST.
  **Prefer context to coefficients:** the ion in the closed state only makes
  that state holo and the open one apo in ONE unweighted tied job, and
  LigandMPNN sees up to 25 nearest ligand atoms (doi
  10.1038/s41592-025-02626-1), at 61% native recovery against 53% blind.
  Weights still cannot reach LigandMPNN.
- **`find_placement` takes `require`: put the criterion IN the sweep** (30 Nov,
  in the tree). `max_distance`, `min_distance`, `min_contacts` between two named
  sides -- chains, a selection, or residue labels as a LIST -- tested on every
  arrangement before the ranking. Never read `top` and measure its rows: five of
  two thousand, ranked by a score that never heard of your criterion, which cost
  the sweep below three rounds. C4 rotor, 192 arrangements: 83 clash-free, 60
  also holding A10 25 A from C10; the best-packing clear one (-4.88) FAILS it,
  the best that meets it is -1.85. When nothing passes,
  `required[].across_the_sweep` gives the closest, furthest and most contacts
  the whole sweep reached: relax a bound, do not re-sweep.

## What failed and why

- **Four `enzyme` backbones, seven donors pinned, 120 residues, 200 steps:**
  insertion_rmsd 2.54, 1.63, 2.64, 1.90 against a 1 A bar. Pinning the carboxyl
  groups as well did not help; one unpinned oxygen sat 0.88 A from the Ca. One
  cause, not four draws. Next: pin 3-4 spanning donors, or build by construction
  (duplicated 66-residue domain, 2,085 of 3,888 poses clash free) and design
  only the joint, with the donor distances as `require`. Neither has run.
- The earlier calcium hinge typed `merge_structures turn: 40` for its open state:
  a rotation you impose is not a state, all six designs failed `architecture`,
  and `fold_design` now refuses such a pair unless a weight is negative.
- `group_rotation`'s origin cannot default to the centroid (angle always 180,
  gradient zero). One shuffle is not a control.

## Open questions

- **Nothing here is live.** Guide, instructions, loop, `require` and `place_ion`
  need `tools/push-adumbra.sh`; the reworded refusals and `design.py` need `cdk deploy`;
  `preference` and both potentials need `build.sh image` after it.
- No RFdiffusion run has used `group_distance` or `group_rotation`.
- Does holo-closed/apo-open unweighted LigandMPNN give a preference?
  `preference` scores with ProteinMPNN, which cannot see the ion.
- The weight sweep used a TYPED second state; never run on a sampled pair.
- Boltz-2 unstarted (`docs/boltz2-plan.md`); no calcium affinity from it.
- Has any RFdiffusionAA/3 ligand design gone through LigandMPNN and a fold check
  end to end? No.
- `place_ion` is tested on a crystal's apo form only: no DESIGN has had an ion
  put in, been read with `across`, and been redesigned around it.
- Six older lessons store `evidence` as a string; `check_campaign.py` wants a
  list and fails on them.
