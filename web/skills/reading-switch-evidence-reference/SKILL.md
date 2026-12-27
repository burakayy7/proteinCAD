---
name: reading-switch-evidence-reference
description: The long form of reading-switch-evidence: switch_evidence, stereochemistry and coupling_plan in full.
listed: false
uses_tools: [compare_states, coupling_plan, fold_design, measure_interface, metal_site, predict_structure, stereochemistry, switch_evidence]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/status.md switch_evidence", "docs/status.md coupling_plan"]
---
WHETHER IT SWITCHED: `switch_evidence`

`compare_states` compares two files. That is geometry, and no number in it is
about your design. The screen that is about the design is `switch_evidence`, and
it is the last gate before you report anything:

    predict the sequence under each condition     predict_structure, several
                                                  samples each -- the sequence
                                                  alone for apo, the sequence
                                                  plus the ligand for holo
    score the WORSE state                         switch_evidence returns
                                                  sc_rmsd_switch, which is the
                                                  worse of the two. Over 5 A is
                                                  not evidence
    check each condition picks its own state      selects_expected. Two
                                                  predictions that merely differ
                                                  are not a switch
    beat a decoy                                  decoys. Without one you have
                                                  not shown the screen can fail

The worse-of-two rule is the one to internalise, because the natural way to
write up a two-state run is to lead with the state that worked. A campaign here
reported "pLDDT 87.6 with calcium against 71.4 without" as encouraging. Scored
properly that design reached its closed state to 0.96 A -- genuinely good -- and
its open state to 7.5 A, so the number is 7.5 and the answer is no. The good
half of a two-state result is not a result.

The decoy is the other half, and it is cheap. Three that work: the designed
sequence with the site mutated out, a scrambled sequence of the same
composition, or your own predictions scored against the two states swapped. The
published screens all carry one -- Diff-Switch folds each sequence against a
swapped template so that a sequence with no real preference scores no better
than its control, DynamicMPNN normalises every number against decoys below TM
0.4, and SwitchCraft co-folded a thousand random miniproteins with random
ligands and reports that none passed its thresholds. A screen that has never
been shown to reject anything is not a screen, and the reply says so when you
leave the control out.

Two limits of this build to carry into the report, both in `not_computed`:

**How the prediction was conditioned.** The reply says which of the two cases
this is, under `conditioning`, and they carry opposite cautions.

*Untemplated* — Boltz-1, which is what `predict_structure` runs unless told
otherwise, has no template input at all. So a prediction that lands on neither
state may mean the sequence is wrong, or only that nothing told the predictor
what to aim at, and you cannot tell which. Say that rather than scoring it as a
failure.

*Templated* — the published form of this screen predicts the sequence against
each endpoint as a template and measures how far it drifts from each.
`predict_structure` with `predictor` `boltz2` and `templates` does that, and
`templated_on: <state>` on each prediction here tells this tool which endpoint
that sample was handed. Then:

- the distance to that endpoint comes back as `drift_from_template`, not as an
  independent hit on it. **A sequence sitting on the structure it was given is
  the predictor holding its input.** What carries weight is the comparison
  between the two templates — the same sequence, same condition, each endpoint
  in turn — which is why `conditioning.both_templates` matters and one template
  alone is reported as not comparable with anything;
- the decoys have to be templated the same way. A templated design against an
  untemplated decoy is refused by name: a prediction handed its target scores
  better than one that was not, whatever the sequence is, so the design would
  win on the method alone. Mixing templated and untemplated samples within one
  design is refused for the same reason — the worse of two would be the worse
  method rather than the worse state;
- `to_untemplated_state` is the other endpoint's distance, the number the
  template did not supply.

**Boltz-2 has not run on any hardware in this deployment** (26 Dec 2026): the
code is wired and the weights are not published. A first templated screen is a
first run and reads as one, and its numbers never go in a column with Boltz-1's.
AlphaFold3 also takes templates and is not here.

**Reaching both states is compatibility, not a switch.** It says the sequence
tolerates both shapes. Which one it actually occupies, and what fraction of the
population is in the other, is a free energy, there is no energy function here
unless PyRosetta is installed locally, and even with one the ligand-binding term
that couples the two states is not in the coordinates. A switch is sold on that
coupling. Hand over the compatibility, name the coupling as unmeasured, and let
the reader decide -- that is a real result, and "it switches" on the strength of
two predictions that differ is not.

One thing has changed and it is narrower than it sounds. A negative `weight` on
a state in `fold_design` lets you ASK for a preference rather than for
compatibility, and the sequence that comes back is demonstrably a different
sequence (see `states` above). What that buys you is a design objective, not a
measurement: it does not produce an occupancy, a population or a free energy,
and nothing here checks that the preference you asked for is the preference you
got. So the honest report is still "designed against the open state at weight
-0.5, coupling unmeasured" -- never "it prefers the closed state", which is a
claim about a population that no tool in this build returns. An all-positive
weighting is not even an attempt at a preference, so do not describe one as a
switch at all.

STRAIN, CLASHES AND BURIED UNSATS: `stereochemistry`

The check a reviewer makes first, and the one this build had no answer for. Run
it on a design once it has a sequence, and on the PREDICTED structure rather
than on the backbone:

    stereochemistry(file, interface={"between": <one lobe>, "and": <the other>})

READ `side_chains` FIRST. A backbone with no side chains cannot fail a
side-chain test. Every engine here returns poly-glycine, so a design before
`fold_design` has no chi angles, no side-chain polars and almost nothing to
overlap -- and a reply full of zeros reads as a pass. The reply says NOTHING TO
CHECK instead and the verdict leads with it. Running this on a bare backbone and
reporting "no clashes" is a mistake this tool is built to make impossible; do not
work around it.

What comes back, and what each is NOT:

    torsions     phi, psi, omega, chi1-chi4, MEASURED. Flagged only where a flag
                 needs no reference data: a cis or twisted peptide bond, a
                 positive phi at a non-glycine, a chi1 off every staggered
                 position. **There is no Ramachandran or rotamer verdict in this
                 build** -- those are defined against distributions over
                 thousands of deposited structures and none has been read in.
                 "No strain flags" is weaker than "the backbone is fine".
    overlaps     non-bonded heavy atoms whose van der Waals spheres overlap, as
                 a count and per 1000 atoms. **NOT a clashscore.** No hydrogens
                 are placed here and most real clashes involve one, so zero
                 overlaps is consistent with any clashscore at all. Ions are
                 excluded -- a metal sits closer than any van der Waals sum to
                 what coordinates it, which is `metal_site`'s question -- and
                 polar pairs at hydrogen-bonding distance are listed apart from
                 the count, because a hydrogen bond overlaps those spheres by
                 construction.
    buried       nitrogens and oxygens that are buried with no partner of the
    unsats       opposite kind nearby. The backbone half reads the same Kabsch &
                 Sander bonds the secondary-structure assignment computes. No
                 angle is measured, because without hydrogens there is no donor
                 direction, so this UNDER-counts.

`interface` is the question a hinge actually poses. Give the two lobes and the
buried polars split into the ones buried wherever they are and the ones buried
BY THE CLOSURE -- exposed when the other lobe is taken away, covered when it is
there. Those are the ones the closed state pays for, and an unsatisfied one among
them is what a reviewer asks about first. It is the same pair of selections
`measure_interface` takes.

`backends` is where the canonical numbers come from, and each row says whether
it answered. `probe` gives the clashscore, `cctbx` the Ramachandran, rotamer and
C-beta outlier percentages and bond/angle RMSZ (the overall MolProbity score
when both answered); PyRosetta gives interface dG and its own buried unsats and
has never run. A row that did not answer carries the one command that would
install it, and **nothing is substituted for its number.** If the person asks for
a clashscore or a MolProbity report and a row is absent, the answer is that
command -- not a number from this tool. Where a row answered, report its numbers
with the caveat in the row (deposited X-ray structures only; a design or a
prediction was never compared).

Every threshold is a CONVENTION, is settable, and is echoed in `thresholds`.
Nothing in this build measured any of them. A design that trips none of these
flags has passed this tool and nothing else; say that, rather than "the
stereochemistry is clean".

COUPLED, NOT OBSERVED SEPARATELY: `coupling_plan`

Everything above is in silico, and the two gates that matter can both pass on a
design that does not work. `metal_site` says the shell is the shape zinc makes.
`switch_evidence` says one sequence reaches both states. Put those two results in
a report and they read as an ion-gated hinge -- and they are a protein that
binds zinc and a protein that hinges, which is two findings. Nothing in this
build measures that they are ONE EVENT, and that is what the design is sold on.

`coupling_plan` is the experiment that would measure it, written down before
there is anything to measure. Run it when you are about to report a two-state
ion design, with the same states and predictions you gave `switch_evidence`:

    coupling_plan(states, predictions, ion, across, hold_still,
                  r0=<your dye pair's Forster distance>, reach=<linker + dye>,
                  kd_tolerance_fold=<agreement you will accept>)

What comes back is two kinds of thing and you must keep them apart in the
report, because the reply does:

    COMPUTED       which residue pairs across the hinge would report the motion
                   as a distance a dye pair could see. Per condition a RANGE of
                   distance over your samples and a RANGE of efficiency,
                   1/(1 + (r/r0)^6). `separable` is true only when the two
                   conditions' ranges, each widened by `reach`, do not touch --
                   and the overlap is what comes back when they do. It also
                   picks a CONTROL pair inside `hold_still` that must NOT
                   separate, and writes the donor-disrupting mutant's sequence.
    NOT COMPUTED   `controls`: the seven bench measurements, every row marked
                   `required_not_run`. Binding by a method that is not this
                   readout, apo against metal on one preparation, the mutant,
                   chelator reversal and re-addition, unfolding, aggregation,
                   and whether the metal is acting on the dyes rather than the
                   protein. `decision_rule` says coupling may be claimed only
                   when all of those hold at once.

Three numbers are required and have no default, and this is deliberate: each of
them moves every result that depends on it, so the tool will not choose one for
you. `r0` is your dye pair's Forster distance in angstroms -- A PAIR NAMED
INSTEAD OF MEASURED IS REFUSED, because there is no dye table in this build and
nothing has read one into it, the same refusal `metal_site` makes for an ion
whose parameters it does not have. `reach` is how far the dye sits from the
residue it is attached to, which is the whole allowance for the C-beta proxy the
distances are measured with. `kd_tolerance_fold` is how closely the titration's
apparent constant must agree with the independent binding constant; set it
before the titration, not after it.

Two things it will not do, and they are the point:

**There are no populations in it.** The real measurement is a distance
distribution over many molecules under each condition. What this has is a
handful of predicted structures, so `separable` means those few widened ranges
do not touch and NOTHING MORE. A spread over three predictions is the predictor
disagreeing with itself, not a population width. Never write "the population
shifts" on the strength of this.

**It does not say the mutant loses the site.** That the donor mutant binds less,
and that its FRET shift goes with its binding, is the PRE-REGISTERED PREDICTION
of the experiment. It is the thing the bench measures, not a thing this
computed. Hand the mutant's two predictions to `switch_evidence` as `decoys`
and report them as a control you have specified, never as one you have run.

The honest sentence this produces is: "the geometry is right, one sequence
reaches both states, and here is the experiment that would show the binding and
the motion are the same event -- none of it run." That is a real result. "It is
an ion-gated hinge" is not, and no number in this build will make it one.
