---
name: two-state-sequence-design-reference
description: The long form of two-state-sequence-design: weights and preference measured, why a typed rotation is not a state, sampling a second state, the architecture check.
listed: false
uses_tools: [compare_states, fold_design, measure_structure, merge_structures, normal_modes, place, residue_geometry, submit_design, switch_evidence]
evidence: ["docs/dynamicmpnn.md: DynamicMPNN read from upstream source 26 Dec 2026, NOT RUN", "web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "owner chat 2026-11-29", "owner chat 2026-11-30", "campaigns/rotary-motor brief (a weight is an objective, not a preference)"]
---
TWO STATES

A motor needs two shapes and one protein. An ion-driven rotor has a protonated
state and a deprotonated one with different preferred angles; the sequence is
the same in both because it is one molecule. Designing against either shape
alone gives a sequence optimal for that one and arbitrary in the other, which
is the quiet way a mechanism stops being a mechanism.

`fold_design` with `states` instead of `file` designs one sequence for several
conformations at once -- the corresponding positions are tied, so what comes
back scores in both. Name the chains in the same order in every state, and they
must be the same length. Two states is the usual case, not a limit.

**Each state takes a `weight`, and this is the difference between a
compatibility job and a switch.** The tied decoding sums the states' logits
before it picks a residue, and the weight is that state's coefficient in the
sum. Default 1.

- All weights positive: a sequence that suits every state at once. That is
  COMPATIBILITY, it is not a switch, and asking for it is how a two-state
  campaign ends up reporting a mechanism it never designed.
- A NEGATIVE weight on a state asks the sequence to DISFAVOUR that
  conformation. The magnitude is how much. This is the only way to design a
  preference here.

For a hinge meant to sit closed:
`fold_design(states=[{"file": closed, "weight": 1}, {"file": open, "weight": -0.5}])`.

**The useful range is narrow and the cost is steep.** Measured on a 40-degree
calmodulin hinge, 30 Nov 2026, as the second state's weight went +1, 0, -0.5,
-1, with the same seed every time:

    weight on state 2     +1       0     -0.5      -1
    margin between states  0.0060  0.0146  0.0601  0.0906
    its shuffled control   0.0859  0.0685  0.0631  0.0293
    realized              -0.0799 -0.0539 -0.0030 +0.0613
    the design's own score  0.938   0.971   1.184   3.545

So the weight does reach the model and its sign is not inverted -- the margin
rises as the weight falls. But only -1 produced a margin its own shuffled
control did not also produce, and only just, while the sequence stopped being
protein-like (0.938 to 3.545 is a sequence no longer worth folding). **At -0.5
the design showed no preference that shuffling its own residues did not show.**
A negative weight equal in size to the positive one asks one sequence both to
fit a state and to break a state very like it, which is near a contradiction.

So: never report a weight as a preference. Report `preference`.

**`preference`, on every design of a multi-state job, is the measurement the
weight does not make for itself.** It scores that design against each state on
ITS OWN FILE -- the one number here that the states sharing a file cannot
distort -- and against several shuffles of itself:

    states           one score per state; lowest is the one the sequence suits
    prefers          which state that is
    margin           how far clear of the next
    control          the same margin for shuffles of this sequence, mean and
                     spread. Composition held, arrangement destroyed
    realized         margin minus the control's. THIS is the number
    verdict          the reading, in words

Read `realized`, never `margin`. A margin the control reproduces belongs to the
two backbones -- one conformation is simply easier to write any sequence for --
and not to your design. `verdict` says `within noise` when `realized` does not
clear the control's scatter plus the decoding-order spread, and that is the
common case. Say "within noise" when it says so; do not quote the margin
instead.

It is a mean negative log likelihood per residue, lower better. NOT a free
energy, not an affinity, not a fold check -- and it comes from the same model
family that chose the sequence, which is the weakest evidence there is. That is
why the control sits beside it. On a LigandMPNN design it carries a `caveat`:
the scorer is ProteinMPNN, which cannot see the ion, so the number is backbone
preference only.

The reply says `weights` and `weights_by_state` back. Report those, not what you
meant to ask for.

**The states go into the file clear of one another.** They are alternatives, not
an assembly, and they used to go in at their own coordinates -- which for two
conformations of one protein means superposed, with each residue encoded beside
a ghost copy of itself. They are now translated apart, which is what makes an
ion in one state belong to that state. `keep_states_superposed` puts them back
and is only for reproducing a design made before this.

Weights need `sequencer: proteinmpnn`. LigandMPNN runs through Foundry's
sampler, which ties chains by name and takes no per-chain coefficient, so a
weighted job naming it is refused rather than returning a compatibility sequence
labelled as a preference. For an ion site that is a real cost, because LigandMPNN
is the model that can see the ion: run an unweighted LigandMPNN pass for the
pocket and a weighted ProteinMPNN pass for the preference, and read them
together. `tie_groups` entries take the same weights in the object form
`{"chains": [...], "weights": [...]}`.

DYNAMICMPNN, THE MODEL TRAINED ON THIS QUESTION

Everything above is ProteinMPNN's tie file: the states go into one file as extra
chains and position i of one is tied to position i of the next. DynamicMPNN was
trained on the question directly -- several conformations of one protein in, one
sequence out -- and reports beating ProteinMPNN by up to 25% on decoy-normalised
RMSD and 12% on sequence recovery. `sequencer: dynamicmpnn` with `states`, and
`checkpoint` to pick one of its five.

**It has never run.** No checkpoint has been downloaded, no environment built and
no sequence designed, on any machine in this project. It is also absent from the
hosted GPU and cannot be put there by publishing weights: it needs an environment
neither worker image builds (python 3.10, numpy 1, torch_geometric). A hosted job
naming it is accepted by the API and refused by the worker with what is missing.
So plan the ProteinMPNN pass as well, and do not report a DynamicMPNN result you
have not seen arrive.

EXACTLY TWO CONFORMATIONS. Its README says the single-chain checkpoints support up
to five (k=2,3,5) and the shipped evaluation pipeline does not: its config
declares `eval.targets.state1` and `state2`, and `build_request` reads those two
keys by name rather than looping, so a third state is SILENTLY IGNORED and the
answer comes back designed against the first two. Three states are refused by
name with that explanation. One state is refused too: with one structure it has
nothing ProteinMPNN or LigandMPNN does not do better.

Also refused, each because upstream would drop it quietly rather than fail: a
`weight` (there is no per-state coefficient anywhere in its config), a `hold`
(there is no fixed-position key), more than one designed chain per state (each
target is one file and one chain id), a membrane bias, and a chain of the joined
file that no state claims. So what DynamicMPNN answers is the UNWEIGHTED question
-- one sequence that suits both shapes -- and a preference still wants a negative
weight on ProteinMPNN. Those are two different claims about a design: say which
one you ran, and if you ran both, say so.

ITS DESIGNS CARRY NO SCORE. Its sampler writes `samples.csv` with three columns
-- id, sequence, length -- and no likelihood of any kind. The numbers in its
paper come from a second path that folds every sample with a local AlphaFold 3
and normalises against decoy structures, and that AlphaFold 3 is not here. So:

- `mpnn_score` and `mpnn_confidence` are ABSENT from these designs, not zero.
- They come back in the order they were sampled, not best first. Nothing here can
  rank them.
- Every number beside one came from another model. `preference` is ProteinMPNN
  `--score_only` against each state with the design's own shuffled sequence as
  the control -- and ProteinMPNN is the model whose approximation of this
  question DynamicMPNN exists to replace, so a DynamicMPNN sequence that scores
  badly may be a worse sequence or may be one ProteinMPNN would never have
  written. Nothing here tells those apart. The `caveat` on the block says so.
- Never quote a number for one of these designs without naming the model that
  produced it and the control it was measured against. Upstream's own numbers are
  decoy-normalised; the comparable check here is a fold of BOTH states with a
  decoy, which is exactly what `switch_evidence` asks for and refuses to run
  without.

`reproducible: false` on every design, because there is no seed argument anywhere
in its config or its sampler. The same job run twice gives different sequences and
nothing in this code can make it not. Do not promise a rerun.

`auto` never chooses it, even on a two-state job -- nothing has run, it takes no
weight, and its designs have no score to sort by. What it does instead is say in
`sequencer_note` that DynamicMPNN was installed and was not used, so the choice
is visible rather than made for you.

Whether it reads ligand atoms is UNKNOWN: nothing in the files that were read
touches a HETATM record, and the README says only that it generates protein
sequences. That is an absence of evidence, not a confirmed no. A design around a
cofactor or an ion wants LigandMPNN, which is known to see one and has run.

Full account, including every upstream file that was read and what hosting it
would take: docs/dynamicmpnn.md.

WHERE THE SECOND STATE COMES FROM, AND WHAT IS NOT ONE

For a rotor the second state is a rotor turned, and `place` is the right way to
make it, because turning the rotor IS the motion: the two states are two
positions of two rigid chains and nothing inside either chain has to change.

For anything that moves WITHIN a chain -- a hinge, a latch, a domain that swings
-- that is not true, and this is where a two-state campaign goes wrong in a way
that reads like success. The failure, in full, because it has happened here:

    take a designed closed state
    crop it into domain A and domain B
    merge_structures with turn: 40 on domain B
    rebuild the linker with mode partial
    call the result the open state
    design one sequence against the pair
    predict it with the ligand and without
    report that it moved

Every step runs. `compare_states` says the core holds at 0.03 A while a residue
moves 27, which is the signature of a mechanism. But the forty degrees is the
forty you typed, the open state contains no information the closed one did not,
and a sequence cannot be designed to prefer a rigid-body placement -- that is
not a property a sequence has. **A rotation you imposed is not a state.** Nor is
one state relaxed, re-sequenced, or re-predicted.

`compare_states` now says so when it can: `moving_part.fit_rmsd` is what
survives superposing the moving part on ITSELF, and near zero means that part
did not change shape, it was carried. The reply names the angle and refuses to
read it as a stroke. Read that before anything else in the reply.

**And `fold_design` now refuses that pair outright, so the sequence step above
is no longer reachable.** It runs the same check on its own `states` before it
queues anything: every split point along the chain is tried, and if some split
leaves both sides landing on themselves, the two states differ only by a turn of
one part against the other and the job is refused. No `hold_still` is needed --
`compare_states` reports the same thing under `rigid_body` with nothing but two
files, and that is where the refusal gets its answer, so the two cannot disagree.
`same_coordinates` in that block is the sharper fact: it means the shared part is
not merely similar but the SAME atoms, which sampling does not produce, so the
second state was built out of the first.

The refusal applies only when every weight is positive. A NEGATIVE weight on
that state is let through, because penalising a conformation is a coherent thing
to ask of a sequence even when the pair is rigid -- it is claiming a PREFERENCE
for a placement that is not. So the refusal names the negative weight as one way
on and sampling as the other. Two files of one conformation get their own
refusal, since "they differ only by a turn" would be wrong about a pair that does
not differ at all.

So make the second state a sampled conformation rather than a placed one:

  * `submit_design` mode `partial` on the first state, `partialT` stepped from
    about 3 to 12, several designs at each -- an ensemble, not one variant. Then
    keep the member that is most unlike the reference while each domain still
    matches its own starting geometry (`compare_states` per domain). This is
    what the published switch pipelines do: Caliby builds its ensembles by
    partial diffusion, and Diff-Switch adds a bias that pushes successive
    samples apart along a chosen coordinate -- the distance between the two
    domains' centres is the usual one, and `residue_geometry` and
    `measure_structure` give you it.
  * **Better: bias the sampling, rather than sampling and filtering.**
    `partialT` is isotropic noise. It samples NEAR the reference and cannot be
    told to sample ALONG the hinge coordinate, so the second conformation
    arrives by luck and the luck gets worse as the displacement you need grows.
    Two guiding potentials make the coordinate explicit, and `partial` accepts
    guiding potentials:

        type:group_distance,weight:1,group_a:1-75,group_b:76-148,target:30
        type:group_rotation,weight:1,group_a:1-75,group_b:76-148,target:40,
        origin_x:..,origin_y:..,origin_z:..,axis_x:..,axis_y:..,axis_z:..

    Set `guideScale` (2 is a sane start; the default of 10 pulls a backbone
    apart). Residue ranges are one-based and inclusive.

    Two coordinates and not one, because Diff-Switch's own documented failure
    was a centre-of-mass CV that missed an inter-domain rotation: two domains
    can turn against each other without their centres moving apart at all.
    `group_distance` cannot see that motion and `group_rotation` can.

    **Compose `group_rotation` with `normal_modes`.** Each mode returns
    `pivot_centroid`, the centre of its hinges, and `hinge_axis.direction`: the
    first is the `origin_x/y/z` and the second is the `axis_x/y/z`. Take them
    from the same mode, and look at its `explained` first -- the axis is fitted
    to that mode and a mode that is not a rotation there gives one that means
    nothing. When you can name the two lobes, ask with `hinge` instead and take
    `point` and `direction` from a mode's `turn`: it is measured from the lobes'
    own motion, and its `pivot_offset` says how far it passes from the pivot you
    meant. The origin is REQUIRED and there is no default, because
    the obvious one is wrong: the centroid of the two groups lies on the line
    between their centres, which makes the angle 180 degrees always and the
    gradient zero always -- the potential runs, reports a sensible number and
    moves nothing. That is checked for and refused in the spec.

    What `group_rotation` does NOT see: it measures the ORBIT of a group's
    centre about the axis, so a domain spinning about its own centre moves
    neither coordinate. A hinge swings, so this is right for one; an axle
    turning in place is not covered by either.

    **These two are not upstream RFdiffusion.** They are patched into the
    model image, so a deployment running an older image rejects them with
    RFdiffusion's own "not one of the implemented potentials". If that is what
    comes back, the image needs rebuilding and that is not something you can
    do -- say so and stop, rather than working around it.
  * Or exploit a repeat. The published two-state hinges are built on designed
    helical repeat proteins, where the second state is the first one shifted
    along its own repeat axis: because the shift maps the repeat onto itself,
    BOTH states have native-like packing at the interface, which an arbitrary
    forty degrees does not. That shift is still a rigid move, but it is the one
    rigid move that leaves a designable structure at both ends.

And check the architecture before spending anything on the sequence.
`measure_structure` with `split` reports `architecture` for ONE backbone --
`split: "resi 1-74"` is one lobe and the rest of the polymer is the other, and
`against: "resi 101-166"` names the second lobe when there is a linker, so the
linker belongs to neither. `compare_states` reports the same block for two
states. `separation` is centre to centre, `held_radius` is the radius of
gyration of the `split` part and `moving_radius` the other's, `separate` is the
verdict and `reads_as` says it in words: separate means the centres are further
apart than 0.9 of the two radii added, which is what two bodies touching at one
face look like; under that, if the two sides of your domain split have centres
closer together than their own radii, you do not have two domains
with a hinge between them, you have one bundle with a selection drawn through
it. Every tool here will still answer questions about "the two domains", because
each of them takes the selection it is handed. In the calcium-hinge campaign
every one of the six designs whose coordinates were kept failed this test --
centres 3 to 18 A apart against radii summing to 22 to 29 -- and all of them
went on to a tied-state sequence and a fold check anyway. The test costs
nothing and would have stopped the campaign at its first job.
