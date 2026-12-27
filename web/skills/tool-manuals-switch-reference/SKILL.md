---
name: tool-manuals-switch-reference
description: The long form of the tool descriptions for coupling_plan, metal_site, place_ion, stereochemistry and switch_evidence as they stood on 19 Dec 2026, and for compare_states as it stood on 24 Dec 2026. Word for word, moved here and not rewritten.
listed: false
uses_tools: [compare_states, coupling_plan, metal_site, place_ion, stereochemistry, switch_evidence]
evidence: ["proteincad/agent_tools.py as it stood on 19 and 24 Dec 2026 (moved here, not rewritten)"]
---
TOOL: coupling_plan

How this design would be TESTED, with binding and motion measured as one
event rather than observed separately. For an ion-gated hinge, after
`metal_site` and `switch_evidence`: those two passing is exactly the result that
reads as coupling and is not -- a protein that binds zinc and a protein that
hinges are two findings. Free of GPU, no approval.

It returns two kinds of thing and never lets them be read as one kind:

COMPUTED, from the predictions already in the workspace. Which residue pairs
across the hinge would report the motion as a distance change a dye pair could
see, and which would not, with the reason. Per condition it gives the RANGE of
r over the samples and the range of transfer efficiency 1/(1 + (r/r0)^6) -- a
range, never a single value, because a single value is what a population
measurement is not. `separable` is true only when the two conditions' widened
efficiency intervals do not touch, and when they touch the overlap is reported
instead: the pessimistic reading, the same discipline as `switch_evidence`
returning the worse state's number. It also picks a CONTROL pair inside
`hold_still` that must NOT separate, and lists the donor-disrupting mutant's
sequence and the two predictions it needs.

NOT COMPUTED: `controls`, the measurements a bench scientist has to make, every
row marked `required_not_run` -- binding by a method that is not this readout,
the same protein apo and with metal, the mutant, chelator reversal and
re-addition, unfolding, aggregation, and whether the metal acts on the dyes.
`decision_rule` says coupling may be claimed only when all of those hold
together, including that the titration's apparent constant agrees with the
independent binding constant within `kd_tolerance_fold`.

THREE NUMBERS ARE REQUIRED AND HAVE NO DEFAULT, because each moves every result
that depends on it: `r0`, the Forster distance of the dye pair you mean to use,
in angstroms; `reach`, how far the dye can sit from the residue it is attached
to, which is the whole allowance for the C-beta proxy; and
`kd_tolerance_fold`, the agreement you will accept between the two binding
constants -- set before the titration, not after. A dye pair BY NAME is refused
rather than looked up: this build ships no dye table and nothing has read one
into it, the same refusal `metal_site` makes for an ion it has no parameters
for.

`across` and `hold_still` are required too. A pair that does not span `across`
is two residues on one lobe, which move together; the control pair comes out of
`hold_still` and is the one control this tool can place for you.

What it cannot do is the point. There are no populations in it -- the real
measurement is a distance distribution over many molecules and what this has is
a handful of predicted structures, so `separable` means those widened ranges do
not touch and nothing more. No affinity, no free energy, nothing about whether
the metal binds, and no claim whatever that the mutant loses the site: that is
the PRE-REGISTERED PREDICTION of the experiment. The reply is a checklist for a
bench scientist to review, not a validated protocol, and it says so in
`not_computed` every time.

TOOL: metal_site

Is this ion actually coordinated, and does its shell reach BOTH sides?

The instrument for the thresholds this brief has been quoting at you. Calcium
wants six to eight oxygens at about 2.4 angstroms and CheckMyMetal reads a site
by bond-valence sum -- and until now nothing here computed a bond-valence sum,
a coordination number, or which side of a hinge the donors came from, so a
design reported the distances that `fixedAtoms` had pinned and called that
intact coordination geometry. Free, no GPU, no approval.

`across` is the argument that matters and the reason to reach for this tool.
Name one side of the boundary -- the selection language, so `resi 1-75` or
`chain A` -- and `across_split` says how many PROTEIN donors fall either side
of it. **A shell with every donor on one side cannot close a hinge however
well it coordinates.** It will have a perfect bond-valence sum, a textbook
coordination number and ideal distances, and it will hold nothing together.
That is the first line of the verdict, before any other number. Waters are
counted apart and never count towards spanning: a water is not the other side
of a hinge, and a designed backbone has none.

`bond_valence_sum` is the sum of exp((R0 - Ri) / B) over the donors, B = 0.37,
R0 per ion-donor pair from Brese & O'Keeffe (1991), which supplements Brown &
Altermatt (1985). It lands near the ion's formal charge when the site is built
right: too low and the shell is too far out or too sparse, too high and the
donors are packed closer than that ion holds them. For CALCIUM the reply reads
it against CheckMyMetal's published band -- 1.7 to 2.3 acceptable, 1.4 to 2.6
borderline. For every other ion the sum is reported WITHOUT a band, because
CheckMyMetal's bands are set per ion and are not a fixed fraction of the formal
charge, so calcium's cannot be scaled across. Compare it with the formal charge
yourself and say that is what you did.

An ion with no parameters here is refused by name rather than scored with a
neighbour's R0, and `FE` is refused because it does not say which iron it is.
Both because a sum computed with the wrong R0 looks exactly like one computed
with the right one.

What it does NOT tell you: whether the ion binds. A geometrically ideal shell
is geometry. There is no affinity number in this build, and whether the site
forms at all, what the ion pays to shed its water, and what the protein pays to
hold the donors in place are free energies that are not in these coordinates.
Nor can it tell whether the geometry is an INPUT: if the ion and its donors
were held by `fixedAtoms` or `motifAtoms`, these distances are the ones that
were pinned and the tool is measuring its own input. That is a run setting and
lives in the job, not in the file, so go and look before reading any of this as
a property of the design.

TOOL: place_ion

Put an ion in the coordinates, so the tools that need one have one.

Everything here that reads a metal site reads it from the file: `metal_site`
refuses a structure with no ion in it, `score_site`'s ligand protocol
re-predicts a ligand that is already there and cannot dock a new one, and an
RFdiffusion3 or RFdiffusionAA spec names a residue the file has to contain. But
a backbone comes back from a model that cannot see ligands, so the site it was
asked to hold has no metal in it -- and until now the only way to get a
coordinated ion was to find a deposited structure that happened to have one.
That is why the record holds a measurement of E-cadherin's calcium and none of
a design's.

This writes ONE atom as a HETATM record -- correct element column, residue name
and chain -- into a new workspace file, and returns where it went, what is
nearest to it, and how many donor atoms are within 3 angstroms. It designs
nothing, docks nothing and moves no side chain: the point is the one you named.

Say where in one of two ways, never both:

    at         a selection whose centroid the ion goes to. Atom by atom, which
               is NOT how the other tools read a selection and is the whole
               point: "(resi 20,22,24 and name OD1) or (resi 26 and name O)"
               means those four oxygens. Residue labels as a LIST -- ["A20",
               "A22"] -- mean whole residues, backbone included.
    position   an explicit [x, y, z] in angstroms, for a point measured
               somewhere else: the middle of a pore, a point on an axis.

Name the coordinating ATOMS, not their residues. On calmodulin's first EF hand
the centroid of the six coordinating oxygens lands 0.38 A from where the
crystal puts the calcium, and `metal_site` reads the result at coordination
number 6, bond-valence sum 2.2, inside CheckMyMetal's acceptable band. The
centroid of the same five residues taken whole lands 1.69 A from one of their
own oxygens -- impossible, and refused.

A placement that clashes is refused and the message names the atoms, with the
distance and the floor each one broke. There are two floors, because an ion is
not a protein atom: O, N and S are refused only below the distance at which one
bond would carry the ion's whole formal charge (1.71 A for calcium-oxygen),
since a donor at 2.4 A is the point of the exercise; everything else is refused
below 2.5 A. Clear means the placement is possible. Whether the shell is any
good is `metal_site`'s question, on the file this writes.

TOOL: stereochemistry

Is the backbone strained, do atoms sit on top of each other, and is
anything buried with nothing to bond to? The check a reviewer makes first, and
the one this build had no answer for. Free of GPU, no approval.

READ THIS BEFORE QUOTING ANYTHING FROM IT. The measurements listed below are
this build's own geometry: they are NOT a clashscore and NOT an outlier
percentage, and those words are not used for them. A clashscore is defined over
explicit hydrogens that `reduce` adds and radii that come with `probe`; an
outlier is defined against reference distributions over thousands of deposited
structures. Where those two are installed they answer in `backends` (below), as
separate rows with their own numbers. What is listed here is the geometry those
definitions are computed from:

    torsions     phi, psi, omega and chi1-chi4, measured. Flagged only where a
                 flag needs no reference data: a cis or twisted peptide bond, a
                 positive phi at a non-glycine, a chi1 off every staggered
                 position. Every threshold is echoed and every one is a
                 convention, not a measurement.
    overlaps     non-bonded heavy atoms whose van der Waals spheres overlap by
                 more than `min_overlap`, as a count and per 1000 atoms. Ions
                 are excluded (a metal sits closer than any van der Waals sum to
                 what coordinates it -- that is `metal_site`'s question), and
                 polar pairs at hydrogen-bonding distance are listed apart
                 rather than counted, because a hydrogen bond overlaps those
                 spheres by construction.
    buried       nitrogens and oxygens that are buried and have no partner of
    unsats       the opposite kind nearby. The backbone half reads the same
                 Kabsch & Sander hydrogen bonds the secondary-structure
                 assignment computes, not a second criterion.

`interface: {between, and}` is the question a hinge poses: two selections, as
`measure_interface` takes them, and the buried polars split into the ones buried
wherever they are and the ones buried BY THE CLOSURE -- exposed when the other
lobe is taken away. Those are the ones the closed state pays for, and the ones
a reviewer asks about first.

`backends` is where the canonical numbers come from, one row each. `probe`
(after `reduce`) gives the clashscore. `cctbx` gives Ramachandran, rotamer and
C-beta outlier percentages and bond/angle RMSZ, and with both answering, mmtbx's
overall MolProbity score. Each runs only where installed and carries
`how_to_install`; both were checked against wwPDB's report on deposited X-ray
structures and never on a design or a prediction. PyRosetta (interface dG, its
own buried unsats) has never run in this project. **Nothing is substituted while
a backend is absent.**

THE TRAP, and it is the reason to read `side_chains` first: a backbone with no
side chains cannot fail a side-chain test. Every design engine here returns
poly-glycine, so a design before `fold_design` has no chi angles, no side-chain
polars and almost nothing to overlap -- and a reply full of zeros reads as a
pass. The reply says NOTHING TO CHECK instead, and the verdict leads with it.
Run this after sequence design, and on the predicted structure rather than on
the backbone, if you want it to mean anything.

TOOL: switch_evidence

Whether one sequence reaches BOTH states of a switch, each under the
condition that is supposed to select it. This is the screen a two-state design
passes or fails on, and `compare_states` is not it: that one compares two
backbones, which is geometry and says nothing about a sequence.

Give the two designed endpoints as `states`, each with a name you choose
(`closed`, `open`, `apo`, `holo` -- whatever the design means). Then give
`predictions`: structures predicted FROM THE DESIGNED SEQUENCE, each tagged with
the `condition` it was predicted under and the state you `expect` that condition
to produce. Several per condition, because one sample cannot be told apart from
a lucky one. `predict_structure` is where they come from -- the sequence alone
for the apo condition, the sequence plus the ligand for the holo one.

THE NUMBER IS `sc_rmsd_switch`, AND IT IS THE WORSE STATE'S. A sequence that
folds confidently with the ligand and badly without it has not switched; it has
folded one way. Reporting the better state is the single commonest way a
two-state campaign convinces itself, so this returns one number and it is the
bad one. Over 5 A is not evidence; `sc_tm_switch` under 0.8 likewise.

`selects_expected` is the other half: each condition has to land nearer ITS OWN
state. Two predictions that merely differ are not a switch, and a pair that
differ in the wrong direction is evidence against.

`decoys` is a control you should give every time -- the same comparison run on
something that ought to fail, which is how you find out whether this screen can
fail at all. Three that cost one more prediction each: the designed sequence
with the site mutated out, a scrambled sequence, or the same predictions scored
against the states swapped. Without one the reply says so, and that caveat
belongs in your report.

What it cannot say is in `not_computed` every time, and the first line is the
one to carry: reaching both states is COMPATIBILITY with both, not a switch. The
free energy that decides which state is actually occupied, and how much of the
population is in the other, is not computed anywhere in this build.

TOOL: compare_states

What moved between two states of one design, and whether the part that
was supposed to hold still did.

Give the two structures and `hold_still` -- a selection for the part that is not
meant to move, which for a switch is the core. That argument is the whole value
of this tool. Superposed on everything instead, two states report their motion
smeared over the entire molecule, and a designed open state comes back in the
model's own frame, so that offset is normally far larger than the change it is
hiding. "The latch moves 14 Å and the core moves 0.3" is a mechanism; "everything
moves 6 Å" is two models that were never properly compared.

Read `rmsd_over_held` first: if the part you held still has an rmsd of more than
a couple of angstroms, it is not holding still and every displacement below is
measured against a frame that does not fit. Then `moves_most` and
`residues_under_1A`: a large motion in a few residues with most of the molecule
under an angstrom is a localised change, which is what a mechanism looks like.

Check `unpaired` before anything else, though. Two states numbered differently
pair almost nothing and report a tiny motion -- which reads as "it barely moves"
rather than as "these were never compared", and is the quiet failure here.

A person can see this rather than read it: the viewer's Motion tab has a "Two
states" landscape that pairs the same way and puts a slider on it, so they can
drag the latch open and watch. Say so when you report -- the numbers are the
evidence and the slider is the picture.

NOT for two deposited states of a real protein: this pairs by residue number and
needs the core named, and two PDB entries of one protein rarely give you either.
Use `conformational_shift` (and `other_states` to find the second entry).
