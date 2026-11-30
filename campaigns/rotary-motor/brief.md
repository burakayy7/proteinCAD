# rotary-motor

Goal: A de novo protein rotary motor: a rotor, an axle, and eventually a stator

## What we believe now

- **A multi-state `fold_design` puts its states in the file APART from one
  another, and before 30 Nov it did not.** The merge rewrote the chain id and
  nothing else, so two conformations of one protein went in superposed. On a
  40-degree calmodulin hinge: 73 of 144 residues at exactly 0.00 A from their
  own counterpart, and a mean of 18.9 of each residue's 48 nearest neighbours
  belonging to the other state. ProteinMPNN builds one k-nearest graph across
  every chain, so two fifths of it was a contact the model never saw. Now
  translated apart by 1 A more than the largest state's bounding-box diagonal;
  zero foreign neighbours after, rigid to 1e-14 A. **Every multi-state design
  before 30 Nov ran on the broken geometry, including the 29 Nov calcium
  hinge.** `keep_states_superposed` reproduces it.
- **A weight is an objective, not a preference, and the useful range is narrow.**
  Sweep on that hinge (seed 37, 8 decoding orders, control = 5 shuffles), weight
  on state 2 going +1, 0, -0.5, -1:

      margin     0.0060  0.0146  0.0601  0.0906   rises monotonically
      control    0.0859  0.0685  0.0631  0.0293
      realized  -0.0799 -0.0539 -0.0030 +0.0613
      own score   0.938   0.971   1.184   3.545   collapses

  So the weight reaches the model and its sign is not inverted. But **only -1
  beat its own shuffled control, and only just (+0.0613 against 0.0559 of
  noise), while the sequence stopped being protein-like. At -0.5 -- the value
  this campaign recommended -- there was no preference a shuffle did not also
  show.** Stop quoting -0.5 as a switch.
- **`preference` on every multi-state design is how you tell.** That sequence
  scored against each state on its OWN file, plus several shuffles of itself.
  Read `realized` (margin minus control) and `verdict`, never `margin`. Mean
  negative log likelihood per residue, lower better: not a free energy, not an
  affinity, not a fold check, and from the same model family that chose the
  sequence -- which is why the control is beside it.
- **For an ion site, prefer context to coefficients.** LigandMPNN conditions
  each residue on up to 25 nearest ligand atoms, by distance from its virtual
  C-beta (Dauparas et al. 2025, Nature Methods, doi 10.1038/s41592-025-02626-1).
  With the states now apart, an ion in the closed state only makes that state
  holo and the open state apo in ONE unweighted tied job -- a preference by
  context, keeping the model that can see the ion. Weights still cannot reach
  LigandMPNN (Foundry's sampler takes no per-chain coefficient) and are still
  refused with it.
- **An ion-gated hinge is a conditional crosslink, not a trigger.** The ion is a
  staple holding two lobes together by coordinating donors from both at once.
  Nothing is transmitted. So: donors must span the hinge, the site must NOT
  survive in the open state, and the sequence must prefer closed-with-ion over
  open-without-ion.
- **`fold_design` refuses a tied job on two states differing only by a
  rigid-body turn**, unless a weight is negative. It works the split out itself;
  no `hold_still` needed.
- **`metal_site`** gives donors, coordination number, bond-valence sum and
  `across_split`. Read `across_split` FIRST: every donor on one side means the
  ion cannot close a hinge however perfect the sum. Calcium gets CheckMyMetal's
  band; other ions get the sum with no band, those bands being per ion.
- Sequence a ligand/ion/DNA design with LigandMPNN: 61% native recovery against
  53% blind (haemoglobin alpha, 16 sequences, 30 Nov). Hold a residue in every
  chain of a tied ring or in none.

## What failed and why

- The calcium-hinge campaign built its "open" state by cropping a closed design
  in two and typing `merge_structures turn: 40`, then ran six designs past it. A
  rotation you impose is not a state. Now refused -- and it also ran on
  superposed states, so its sequences were chosen against a corrupted graph.
- Those six also failed `architecture`: one bundle with a selection drawn
  through it, not two domains. Of 68 structures in report/, one was a complete
  design, and none of the 42 October runs carries a code revision.
- `group_rotation`'s origin cannot default to the two groups' centroid: that
  point is on the line between their centres, so the angle is always 180 degrees
  and the gradient always zero. It ran and moved nothing. Origin now required.
- One shuffle is not a control: it gave control margins scattered 0.02 to 0.135
  with no trend, wider than every margin it was the baseline for. Default is 3.

## Open questions

- **Nothing in this is live.** The separation is `design.py` and needs
  `cdk deploy` (diff reviewed 30 Nov: asset-hash churn only). `preference` and
  both potentials are `colab_worker.py` and the worker image, and need
  `deploy/aws/worker/build.sh image` after it. Neither was run.
- No RFdiffusion run has used `group_distance` or `group_rotation`, so "a biased
  partial run displaces further than an unbiased one at the same `partialT`" is
  untested.
- Does the holo-closed/apo-open unweighted LigandMPNN route actually produce a
  preference? It is now reachable and unmeasured -- and `preference` scores it
  with ProteinMPNN, which cannot see the ion, so that route needs a scorer that
  can before the number means what it should.
- The weight sweep used a TYPED second state: it tests the mechanism, not a
  design, and has never been run on a sampled pair.
- Boltz-2 unstarted (`docs/boltz2-plan.md`): a checkpoint and a flag, the image
  already running `boltz==2.2.1`. Its affinity head is small-molecule only and
  will not give a calcium a meaningful number.
- Has any RFdiffusionAA or RFdiffusion3 ligand design gone through LigandMPNN and
  a fold check end to end? No.
