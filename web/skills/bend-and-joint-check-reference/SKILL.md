---
name: bend-and-joint-check-reference
description: The long form of bend-and-joint-check: normal_modes in full -- collectivity, hinges, the hinge block, joint, converged, and what the controls say.
listed: false
uses_tools: [normal_modes, scan_landscape]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "campaigns/rotary-motor brief (calmodulin 0.991 against 0.992)"]
---
DOES IT BEND WHERE IT SHOULD

`scan_landscape` holds both parts rigid. That is the right model for a bearing
and the wrong one for everything else: it can tell you an orientation is
blocked, and it cannot tell you the part bends out of the way instead. Nothing
in a rigid scan, and nothing in a fold check, answers "does this hinge where I
need it to" -- which for a mechanism is the whole question, because a mechanism
is specified by a motion.

`normal_modes` answers it. An elastic network over the Cα atoms, the lowest
modes of which are the large collective motions a protein actually makes.
Seconds, no GPU, no money, and no reason not to call it.

Two uses, and the first is the one that saves jobs.

**Before you spend a GPU.** A scaffold whose softest modes pivot in the wrong
place is a scaffold to fix now, not after a fold check comes back at 1.4 A and
tells you nothing about the motion. Read `collectivity` first: near 1 is a
whole-domain motion, near 0 is one loop or a terminus flapping, which is not a
mechanism however soft it is. For a collective mode, `hinges` are the residues
that stay still while their neighbours move -- the pivot -- and `moves_most`
and `per_chain` say which parts swing. That is where a joint goes, and it beats
a guess.

Each mode also says which way it turns there. `pivot_centroid` is the centre of
all of its hinges, and `hinge_axis` is the rotation of one side of that point
against the other that best fits the mode: `direction`, `point` (the same
centroid, so the object is an `axis` you can pass straight back), `explained`
and `fitted_over`. `explained` is the share of the motion of the residues that
move most that one turn accounts for -- near 1 is a clean hinge, about 0.3 is a
hinge with a lot else going on, near 0 is a mode that is not a rotation there
and its axis should not be used. It is FITTED, not measured from any symmetry,
and its sign means nothing (an axis and its reverse are the same axis). A mode
with no hinges has neither field: `null`, and that is the answer, not a gap.

`per_chain` is chain-only, so two lobes of one monomer cannot be told apart by
it. Give `parts`, a list of selections read the way `moving` is --
`["resi 1-75", "resi 80-148"]` -- and every mode gains `per_part`: each part's
mean displacement over the whole network's, which is the number `per_chain`
gives for a chain. `1.0` is average; a lobe at 0.3 against 1.7 is a mode in
which one lobe moves and the other holds still. The reply's `parts` says what
each selection was read as.

**A hinge inside one chain.** `parts` says how far each lobe moves. To ask whether
two lobes HINGE about a place you name, give `hinge`: three selections on the
chain as it is. Do not cut the chain or relabel it -- the springs across the cut
are the hinge, so a chain cut in two is a different question.

    hinge: {fixed: "resi 1-75", moving: "resi 82-146", pivot: "resi 76-81"}

The question put to the modes is the two lobes turning against each other about
the centroid of the pivot, counter-rotating by default (`share` 0.5; `share` 1
turns the moving lobe and holds the fixed one still). Residues in neither lobe
are not moved. The reply's `hinge.modes` has, for every mode:

    fixed, moving   `moves` (the number per_chain gives) and `deforms`: the share
                    of that lobe's own motion that is NOT a rigid motion of the
                    lobe. 0 is a rigid body, and it means little where `moves`
                    is small
    overlap         how much of the requested turn this mode holds
    turn            the axis the lobes turn about in THIS mode, measured from
                    their own motion: `direction`, `point`, `pivot_offset` (A
                    from the pivot you named), `pitch` (A slid along it per
                    radian turned; 0 is a pure hinge) and `kind`: a twist of the
                    chain on itself, a bend across it, or between

**`turn` is the soft mode's axis.** For a `group_rotation` potential take `point`
as the origin and `direction` as the axis, both from the same mode. When you know
the two lobes, prefer it to `hinge_axis`: it is the exact relative rotation of
the lobes you named in that mode, where `hinge_axis` is a fit that has to guess
where the two sides are.

Read `requested.best_mode_overlap` and `reads_as`, NOT `requested.overlap`. Two
rigid lobes turn against each other about almost any axis through the pivot at
little cost, so the first few modes together hold most of a turn about ANY axis:
a made-up one scored 0.99 on calmodulin. `requested.typical_axis` is what other
axes through the same pivot score, and an axis is singled out only when its best
mode beats that by a margin -- `reads_as` says which. Calmodulin's three lowest
modes are one twist and two bends, each holding its own axis at 0.99, and none of
that shows in the total. A hinge has to be a mode, and the softest one that
carries the turn is the one to read.

With no `axis` it is fitted from the modes (the axis of the mode in which the
lobes turn most like rigid bodies), and then the overlap is the most the modes
could say about their own hinge. To test a design against the hinge it was meant
to have, pass `axis` -- `[x, y, z]`, or any mode's `turn`. That is the question
the modes did not write the answer to.

The overlaps are taken with the rigid-body part of the requested motion taken out
(`rigid_share` says how much that was). A lobe turned about a point also moves
its own centre; that costs nothing and no mode can hold it, so left in it makes a
cheap, clean turn read as 0.3 of the modes where it is 0.9. Counter-rotating
removes some of that and not all, which is why the default alone was not the fix.
The same turn asked with `moving` reads low because of it: `moving`'s
`turn_overlap` is this overlap times the square root of `1 - rigid_share`, exactly.

Two things to check before you believe it. `converged`: while any mode is
unconverged the block says NOT READ YET and every number is provisional; pass
`iterations` 140 (calmodulin at the default had its third-softest mode missing
outright). And the controls that say it can say no: an arbitrary split inside one
lobe, or one compact domain cut in two, comes back "no single mode is this turn".
The thresholds behind `kind` and `reads_as` are rules of thumb, not calibrated.

**After you have built an assembly.** Give `moving` -- the chains that are
supposed to move -- and the reply gains a `joint` block that costs a rigid
slide along the axis and a rigid turn about it. `slide_over_turn` is the
reading:

    well under 1     prismatic: it slides more easily than it turns. A piston
    well over 1      revolute: it turns more easily than it slides. A bearing
    near 1           neither. The part is loosely in contact rather than
                     constrained to one degree of freedom, and calling it a
                     joint would be the overclaim

`slide_overlap` and `turn_overlap` say how much of each motion the modes
account for: near 1 means the structure's own cheapest motion is the one you
asked about, which is what a designed joint looks like from the inside.

When `moving` is a stretch of one chain -- a lobe, a latch -- there is no
symmetry to measure an axis from, and `slide_cost`, `turn_cost` and
`slide_over_turn` used to be `null` for that reason. They are not now: the axis
is fitted from the modes, namely the hinge axis of the mode in which that part
turns most like a rigid body about it, and `joint.axis.source` says which mode
and how well (the cosine with that mode, and how much of its motion the rotation
explains). Read the verdict as being about THAT axis. A low cosine or a low
`explained` says the axis is a poor description, and `joint.axis` is an `axis`
you can replace by passing your own -- any mode's `hinge_axis` is one. Below a
cosine of 0.1 (noise, at this size) nothing is fitted: `slide_cost` and
`turn_cost` stay `null` and the `note` says which mode came closest and by how
much, rather than a verdict read off an axis that describes none of the motion.

The honesty is the same as everywhere else here. It is not a force field. The
eigenvalues are in units of an unset spring constant, so they are ratios --
`stiffness_vs_softest` is the readable one -- and never energies, never
wavenumbers, never comparable with a measurement. And check `unconverged`: a
mode listed there was not resolved and its numbers mean nothing; raise
`iterations` or ask for fewer modes.
