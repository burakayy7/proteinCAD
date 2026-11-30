# rotary-motor

Goal: A de novo protein rotary motor: a rotor, an axle, and eventually a stator

## What we believe now

- **A multi-state `fold_design` needs a NEGATIVE weight to be a switch.** Each
  `states` entry takes a `weight`, default 1; the tied decoding sums the
  states' logits and a negative weight subtracts one. All-positive weights buy
  COMPATIBILITY with every state, which is not a switch and is the thing most
  often mistaken for one. Measured 30 Nov on apo calmodulin (1CFC models 1+2,
  148 tied positions, seed 37): `[1,1]` and `[1,-0.5]` give completely
  different sequences through the real ProteinMPNN; scoring each design against
  each state gave 1.4205/1.4091 for `[1,1]` (level) and 2.7898/2.9443 for
  `[1,-1]`, so the negatively weighted state became the worse one. Sign is not
  inverted. Start near -0.5; equal and opposite is near a contradiction.
- Weights need `sequencer: proteinmpnn`. LigandMPNN runs through Foundry's
  sampler, which ties chains by name and has no per-chain coefficient, so a
  weighted job naming it is refused. For an ion site that costs: run an
  unweighted LigandMPNN pass for the pocket and a weighted ProteinMPNN pass for
  the preference, and read them together.
- **`fold_design` now refuses a tied job on two states that differ only by a
  rigid-body turn**, unless a weight is negative. It works the split out
  itself, so no `hold_still` is needed. The six-design failure below cannot
  recur.
- **`metal_site` measures an ion shell**: donors, coordination number,
  bond-valence sum, and `across_split`. Read `across_split` FIRST — every
  donor on one side means the ion cannot close a hinge however perfect the
  sum. Calcium gets CheckMyMetal's band; other ions get the sum with no band,
  because those bands are per ion and not a fixed fraction of formal charge.
- A design built around a ligand, ion or DNA should be sequenced by LigandMPNN,
  not ProteinMPNN. `sequencer` left alone is `auto`. One measured case,
  haemoglobin alpha with haems in view: 61% native recovery against 53% blind
  (16 sequences, one backbone, 30 Nov).
- Hold a residue in every chain of a tied ring or in none. LigandMPNN
  redesigns one held in only some chains and reports no error; the worker
  refuses it.
- LigandMPNN runs locally with no GPU but only chooses a sequence; the fold
  check is a second job. Hosted LigandMPNN is written, tested against fakes,
  and NOT deployed.

## What failed and why

- The calcium-hinge campaign built its "open" state by cropping a closed design
  in two and typing `merge_structures turn: 40`, then ran six designs past it.
  A rotation you impose is not a state, and a sequence cannot prefer a
  placement. Now refused.
- Every one of those six also failed the `architecture` test: one bundle with a
  selection drawn through it, not two domains.
- Nothing in the 42 journaled October runs carries a code revision, so none
  reaches the ledger. Of 68 structures in report/, one was a complete design.
- `group_rotation`'s origin cannot default to the two groups' centroid: that
  point is on the line between their centres, so the angle is always 180° and
  the gradient always zero. It ran and moved nothing. Origin is now required.

## Open questions

- Does a negative weight produce a sequence that actually prefers the closed
  state? Unmeasured. The weight changes the design OBJECTIVE; nothing here
  checks the preference came out, and there is still no free energy, no
  occupancy and no affinity.
- `group_distance` and `group_rotation` are implemented and gradient-tested
  but NOT live: they need `deploy/aws/worker/build.sh image`. No RFdiffusion
  run has used either, so the claim that a biased partial run displaces further
  than an unbiased one at the same `partialT` is untested.
- Boltz-2 is unstarted — see `docs/boltz2-plan.md`. The image already runs
  `boltz==2.2.1` with `--model boltz1`, so it is a checkpoint and a flag, not a
  new environment. Its affinity head is small-molecule only and will not give
  a calcium a meaningful number.
- Has any RFdiffusionAA or RFdiffusion3 ligand design gone through LigandMPNN
  and a fold check end to end? No.
