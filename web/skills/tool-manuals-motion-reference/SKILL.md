---
name: tool-manuals-motion-reference
description: The long form of the tool descriptions for find_placement, link_lobes, merge_structures, normal_modes and scan_status as they stood on 19 Dec 2026, for scan_landscape as it stood on 24 Dec 2026, and for soften_interface, written here on 27 Dec 2026 and never in the prompt. Word for word, moved here and not rewritten.
listed: false
uses_tools: [find_placement, link_lobes, merge_structures, normal_modes, scan_landscape, scan_status, soften_interface, mutate_residue]
evidence: ["proteincad/agent_tools.py as it stood on 19 and 24 Dec 2026 (moved here, not rewritten)", "docs/lid-softening-dial.md, for soften_interface: what it measures, on which structures, and what is unvalidated"]
---
TOOL: find_placement

Where does this part go? Sweep the arrangement and score every one, rather
than guessing one and checking it.

`place` puts a part at one radius, turn and rise and counts the clashes there.
Its own description then says "sweep the radius and keep the smallest that
clears" -- which is this, done properly: every combination scored by the same
packing measure the rotational landscape uses, ranked, and the best clash-free
one written out as a file ready for fold_design.

Said in the frame a motor is described in, which is the frame `place` and
`residue_geometry` both use: a radius out from the axis, an angle round it, a
rise along it.

Defaults sweep the radius from a little inside where the part sits to well
outside it, and a whole turn at 15 degrees. Two things to know about that.
A part whose centroid is already *on* the axis -- a ring, as opposed to a stator
standing off one -- has its radius left alone, because sweeping it would shift
the whole ring sideways off its own axle; the reply says when it did this.
And `rise` defaults to nothing, so give it for anything that has to sit at a
particular height: a stator against a membrane-embedded rotor is clear only at
the right height, and a sweep that holds the height fixed cannot find that.

What comes back: `best_clear` is the answer -- the best-packing arrangement with
no clashes -- and `top` is the ranking, which is worth reading rather than
skipping. Several arrangements within a few per cent of each other means the
score is not deciding and something else should; one clear winner is a result.
`clash_free` out of `arrangements` says how much of the space was even
available.

`require` is how you make your own criteria decide, instead of reading the
shortlist and measuring each row by hand. Give the conditions the arrangement
has to meet and every one of them is tested on EVERY arrangement in the sweep,
before the ranking:

    require: [{"between": ["A45"], "and": ["B12"], "max_distance": 6},
              {"between": "chain A and resi 30-60", "and": "chain B",
               "min_contacts": 20}]

Each side is named the way `measure_interface` names one: chain ids ("B"), a
selection ("chain A and resi 30-60"), or a list of residue labels
(["A45", "A47"]) -- a single residue is a LIST, not the string "A45". Then
`max_distance` (they come at least this close), `min_distance` (they stay at
least this far apart) and `min_contacts` (this many heavy-atom pairs within
`cutoff`, 4.5 A by default) -- at least one, in any combination. Distances are
the closest approach between heavy atoms, measured exactly at any separation.

With `require` given, `best_clear` means the best-packing arrangement that is
clash-free AND meets everything; `top` ranks only those, and `top_is` says so.
Read `required` either way: each entry carries how many arrangements met it, and
`across_the_sweep` -- the closest, the furthest and the most contacts any
arrangement in the whole sweep reached. When nothing passes, that is which
condition excluded it and by how much, so the next call is a decision rather
than another guess. A side must be wholly on the part that moves or wholly on
the part that stays; both sides on one part is a constant, and the reply says so
rather than filtering on it.

This is arrangement, not design. The score is geometry -- buried area against
overlap, arbitrary units, lower is better packed -- so it says which
arrangements *fit*, and nothing at all about whether an interface designed there
would bind. Nothing has been designed when this returns: the file it writes is
the parts moved, and giving it a sequence is fold_design's job.

TOOL: link_lobes

Join two lobes with a linker diffused between them, and get ONE chain back.

Two domains designed apart, placed where they belong, are two chains, and a
chain is the one thing RFdiffusion cannot diffuse between: it builds an output
chain from one input chain. This writes both lobes as one chain, measures the
gap, writes the contig, and runs the job. What comes back is a single
continuous chain -- the first lobe, the linker, the second lobe -- with both
lobes exactly as they went in, every atom, side chains included, and nothing
moved.

`lobes` is the two, in the order the chain runs: the first lobe's LAST residue
is joined to the second's FIRST. To join the other ends, put them the other way
round. Each is one chain of a file (`chains`, when the file has several -- two
placed lobes in one file are just `chains: "A"` and `chains: "B"`). `attach` is
the residue the linker joins and is there to be checked: it must be the end
being joined, because a linker is drawn from the end of a chain and this does
not cut a lobe. If it is not, the reply says what would have to go. Lobes sit
where their files have them; `turn`, `rise`, `shift` and `axis` place one the way
merge_structures does.

THE NUMBERS. Consecutive alpha carbons are at most 3.8 A apart, so n linker
residues cannot span more than (n + 1) x 3.8 A however they fold. The reply's
`gap` is the distance, that reach, and the shortest `length` that can span it; a
shorter one is refused with those numbers before anything is run. Leave `length`
out and it is chosen so the linker spans at most 80% of its reach -- a number from
the geometry, not a measured optimum, and `gap.tight` says when a length you asked
for needs a chain that is all but straight.

STABLE NUMBERING. The room between the lobes is exactly the linker, so the design
comes back under the numbers it was sent under: lobe one A1-74, linker A75-86,
lobe two A87-152, in `numbering`. Each lobe's `offset` turns a number in its own
file into the one it has here. One length per job -- for several, submit several;
`num_designs` gives different linkers of the same length.

Coming back: `wait_for`, then `assemble_complex` on the job for the whole chain
as a workspace file, or `save_result`. Each design's `metrics` has `held` (where
each lobe came from and where it is) and `built` (the linker). Ligands and ions
in a lobe are not carried: RFdiffusion holds protein only, and `not_carried` lists
them.

`dry_run: true` does everything but the job: it writes the lobes file and
returns the gap, the contig and the numbering, free, so the lobes can be measured
(`measure_structure` with `split` and `against`) and the length chosen before a
card is booked. Otherwise this is a GPU job and needs approval.

TOOL: merge_structures

Put several workspace files into ONE file, each placed where you say.

This is the step that assembles a machine out of parts designed separately.
Everything else here moves chains around inside a file that already holds them:
`place` arranges what is there, `make_ring` repeats one subunit. Neither can
put an axle designed in one run through a ring designed in another, and until
now nothing could -- a component-by-component build had no way to become an
assembly.

Each part names a `file`, optionally which `chains` of it to take, and how to
put it: `turn` degrees about the axis, `rise` angstroms along it, `shift` for
an explicit translation, and `copies` to write it several times arranged round
the axis (the same arrangement make_ring makes, so one part of a merge can be a
ring without building it separately). The axis defaults to z through the
origin; give `axis` per part to use another.

`as_chain` writes the part as ONE chain of that letter instead of keeping its
own chains. Two lobes designed apart are two chains in a merged file, and a
linker cannot be diffused between two chains: give both `as_chain: "A"` and they
become one chain, numbered so nothing repeats and with room between them --
`A1-74` and `A101-166` -- so a contig like `A1-74/12-12/A101-166` builds a
12-residue linker between them. Parts that share a chain must be next to each
other in `parts`. The reply's `chains` gives the numbers each has.

Coordinates, sequences and atoms are kept exactly as they are -- nothing is
docked and no interface is designed. The reply says which chain ids each part
ended up with, because every later call names them, and carries the clash count
so you can tell an assembly from an interpenetration.

TOOL: normal_modes

Which way this structure bends most easily, where it hinges, and whether
the joint you think you built is the joint you built.

An elastic network model: one node per residue, equal springs between every
pair within 15 angstroms, nothing else. Cheap -- a second, no GPU, no money --
and the lowest few modes of such a network are the large collective motions a
protein actually makes. That is the whole of what it is good for, and it is a
lot, because a mechanism is specified by a motion and nothing else here could
look at a motion before building the thing.

**Where it hinges.** Read `collectivity` first. Near 1 is a whole-domain
motion; near 0 is one loop or a terminus flapping, which is not a mechanism
however soft it is. For a collective mode, `hinges` are the residues that stay
still while their neighbours move -- the pivot -- and `moves_most` and
`per_chain` say which parts swing. That is where a joint goes, and it is a far
better place to put one than a guess.

**About which axis.** Each mode carries `pivot_centroid`, the centre of its
hinges, and `hinge_axis`: the rotation of one side of that point against the
other that best fits the mode's displacement field -- `direction`, `point` (the
centroid, so the object is an `axis` you can hand straight back), and
`explained`, the share of the motion of the residues that move most that this
one turn accounts for. Near 1 is a clean hinge; 0.3 is a hinge with a lot else
going on; near 0 is a mode that is not a rotation there. It is FITTED, not
measured from any symmetry, and its sign means nothing. `pivot_centroid` and
`hinge_axis.direction` are the `origin` and the axis a `group_rotation`
potential needs. A mode with no hinges has neither.

**Parts that are not chains.** `per_chain` cannot see two lobes of one monomer.
Give `parts` -- a list of selections, read the way `moving` is -- and every mode
gains `per_part`, each part's mean displacement over the mean of the whole
network, the number `per_chain` gives for a chain. The reply's `parts` says what
each was read as.

**A hinge inside one chain.** Give `hinge` -- three selections on the chain as it
is, none of it cut or relabelled -- to ask whether two lobes of ONE chain hinge
about a place you name:

    hinge: {fixed: "resi 1-75", moving: "resi 82-146", pivot: "resi 76-81"}

The question put to the modes is the two lobes turning against each other about
the pivot's centroid, counter-rotating by default (`share` 0.5: the moving lobe
+1/2, the fixed lobe -1/2; `share` 1 turns the moving lobe and holds the fixed
one still). Residues in neither lobe are not moved. The reply's `hinge` block
gives, for every mode: how much each lobe moves (`moves`, the number `per_chain`
gives) and how much it deforms (`deforms`, the share of its own motion that is
not a rigid motion of the lobe -- 0 is a rigid body); `overlap`, how much of the
requested turn that mode holds; and `turn`, the screw axis of the two lobes' own
relative motion in that mode, MEASURED rather than fitted: `direction`, `point`,
`pivot_offset` (how far it passes from the pivot you named), `pitch` (0 is a pure
hinge) and `kind` (a twist of the chain on itself, or a bend across it). That
`turn` is each mode's pivot and axis: `point` and `direction` are the `origin`
and the axis a `group_rotation` potential needs.

Read `requested.best_mode_overlap`, not `requested.overlap`. Two rigid lobes turn
against each other about almost any axis through the pivot at little cost, so the
modes together hold most of a turn about ANY axis -- a made-up one scored 0.99 on
calmodulin. `typical_axis` is what other axes through the same pivot score, and
an axis is singled out only when it beats that. With no `axis` given it is
fitted from the modes (the axis of the mode in which the lobes turn most like
rigid bodies), so its overlap is the most the modes could say about their own
hinge; pass the `axis` the design means to ask a question they did not write.
The overlaps are taken with the rigid-body part of the requested motion removed
(`rigid_share` says how much that was): a lobe turned about a point also moves
its own centre, no mode can hold that and it costs nothing, so left in it makes
a clean hinge read low. On a few hundred residues pass `iterations` 140 -- at the
default, calmodulin's third-softest mode was missing outright -- and the block
says NOT READ YET while any mode is unconverged.

**Whether it is a joint.** Give `moving` -- the chains that are supposed to move
-- and the reply gains a `joint` block. It costs a rigid slide of those chains
along the axis and a rigid turn of them about it, and `slide_over_turn` is the
ratio: well under 1 is prismatic (it slides -- a piston), well over 1 is
revolute (it turns -- a bearing), and near 1 means neither and the part is just
loosely in contact. For `moving` that is whole chains the axis is the assembly's
measured symmetry axis. For a stretch of one chain there is no symmetry to
measure, so the axis is FITTED: the hinge axis of the mode in which that part
turns most like a rigid body, with which mode and how well said in `axis.source`
-- or pass `axis` to measure about another. When no mode's hinge axis describes
that part's motion above chance (a cosine under 0.1) nothing is fitted, and the
reply says that instead of reading a verdict off a noise axis. `slide_overlap` and `turn_overlap` say how much of each
motion the modes account for: near 1 means the structure's own cheapest motion
is the one you asked about, which is what a designed joint looks like.

Use it **before** committing a GPU to anything. A scaffold whose softest modes
pivot in the wrong place is a scaffold to fix now rather than after a fold
check. And use it on a design that came back, where it answers a question
`scan_landscape` cannot: that scan holds both parts rigid, so it can say an
orientation is blocked and cannot say the part bends out of the way instead.

What it is not: a force field. The eigenvalues are in units of an unset spring
constant, so they are *ratios* -- `stiffness_vs_softest` is the readable one --
and never energies, frequencies in wavenumbers, or anything comparable with a
measurement. Check `unconverged`: a mode listed there was not resolved by the
subspace and its numbers mean nothing; raise `iterations` or ask for fewer
modes.

TOOL: scan_status

A landscape scan: progress while it runs, and when it is done the curve
plus the two readings of it. Ask for `points` only if you need the raw curve;
these two blocks are the answer.

`descriptors` is the shape of the curve: where the minima are, how deep, the
barrier out of each one, the period, whether that period matches the symmetry,
and `asymmetry` -- forward barrier against reverse, which is what makes a
landscape a ratchet rather than a bearing.

`mechanics` is the same curve differentiated, and it is what a mechanism is
specified in:

    peak_torque        minus the steepest slope, and the angle it is at
    stroke             degrees from one deep well to the next: the step size
    steps_per_turn     how many of those a revolution has
    work_per_step      what it costs to leave a well -- the minimum any fuel
                       driving this has to deliver per step
    mean_stiffness     curvature at the bottom of a well: the torsional spring
    axial              the same three along the axis instead of about it --
                       force_peak, stiffness and travel, in Angstroms. Only
                       present if the scan was given a rise range. This is the
                       block a piston or a sleeve is judged on.
    physical           the same numbers in pN nm and pN, and null unless the
                       scan was scored in kcal/mol

Read `unit` before quoting any of it. A geometric scan is in arbitrary units,
where ratios between orientations of one design are real and the absolute
numbers are not -- so "deep wells 45 degrees apart, three times stiffer than
the shallow ones" is supportable and "12 pN nm of torque" is not. `physical` is
null exactly when you must not make that second claim. Every number is also a
rigid-body derivative: nothing repacked, so stiffnesses and barriers are upper
bounds.

When `complete` is false, `why` says what was missing -- usually that the scan
has not finished, so the angles are not yet an even grid to differentiate on.
Wait for it rather than reporting the shape without the slope.

TOOL: scan_landscape

Turn one part of an assembly against the other through a full revolution
and score every step: the energy landscape of a rotation. Returns a scan id --
use wait_for, then scan_status for the curve and its descriptors (barrier,
minima, period). This is what says whether a designed motor has a direction and
a stepping pattern, or is just two parts that touch. Minutes of CPU on this
machine; no GPU and no money.

It scans the axis as well as the angle: give `rise_min`, `rise_max` and
`rise_step` and every (angle, rise) pair is scored, which is the surface a
rotor that also translates moves on. Do give it for anything that is meant to
slide rather than only turn -- a piston, a sleeve, a telescoping strut. The
slide is the only coordinate those have, and without a rise sweep the reply has
no axial force, no axial stiffness and no travel in it, which is to say nothing
about the mechanism you asked about.

`backend` decides what the number means. `geometric` is packing and always
works. `rosetta` is an interface energy in REU and needs PyRosetta, which
`landscape_backends` will tell you about -- it is a free non-commercial
download, installed with `python3 -m proteincad.landscape setup-rosetta`. With
rosetta you can add `repack: true`, which rebuilds the side chains at every
point; that is what makes the result an energy comparable with a published
ddG rather than another reading of the steric wall, and it is why it costs
10-60 s per point instead of under one. A geometric scan cannot establish
rotational dynamics on its own, and should not be described as if it had.

TOOL: soften_interface

How hard a mobile lid is stuck to the part it rests on, as a series of
variants rather than one number.

A PROXY FOR INTERFACE STRENGTH AND NOTHING ELSE. It does NOT predict an
on-rate, a Kd, a ddG, or that anything opens, closes or switches; no method
here predicts kinetics. The only claim these numbers carry is an ORDER between
variants of one design measured the same way. The work this dial comes from
measured on-rates on a bench; this measures surface area on a file.

It reads ONE conformation: the open state is not measured and `segment` is not
shown to be mobile. If you need the open state, strip the ligand, predict the
apo sequence and compare -- that is a different question and a GPU one.

WHAT IT MEASURES. Buried surface area between the two parts, by Shrake and
Rupley with a 1.4 A probe, heavy atoms only, as A(segment) + A(base) - A(both)
-- the area lost on both sides, with `buried_area_per_side` as half of it.
Then the atom pairs within `cutoff`, and how many apolar side chains the base
buries past `min_buried_side_chain`. The ligand, the ions and the waters take
no part in the surface, so the area is the APO lid-base interface: the one a
bound ligand would bridge. Residues within `skip_adjacent` of the cut in the
same chain are left out of the base entirely, because the peptide bond joining
a lid to its base buries area that is the chain continuing, not the lid
resting on anything.

HOW TO READ THE SERIES. Rung 0 is the structure as it stands and everything
else is read against it (`fraction_of_untruncated`). Buried area near zero
means the two parts do not touch in this conformation -- stop, there is no
interface here to soften. Two rungs with identical buried area mean the cut
has run past the end of the interface: they are not different variants of it,
and cutting deeper buys nothing.

THE TWO DIALS. A truncation is modelled by DELETING atoms: the residues that
remain keep the coordinates the file gave them, nothing relaxes and no side
chain is re-placed, and a short helix that would really just unfold reads as a
smaller interface instead. A substitution is not modelled at all, only
located: `softening_candidates` ranks apolar positions by how much side chain
the base buries at each, which is where the grease is, and says nothing about
what a polar residue there would cost. Run `mutate_residue` with `scan` at the
top one next -- free, and it says whether a polar side chain even places on
that backbone.

A rung that would cut into residues within `ligand_shell` of the ligand is
refused by row and names them. The fix is not `allow_cut_into_ligand_shell`:
it is to move the terminus, by circular permutation or by cutting the other
end, and to re-run the dial on that model. A truncation into the binding site
is a different binder, not a looser lid.
