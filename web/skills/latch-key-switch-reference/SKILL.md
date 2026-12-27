---
name: latch-key-switch-reference
description: The long form of latch-key-switch: a LOCKR-style switch, showing the motion, and what cannot be settled about a switch here.
listed: false
uses_tools: [compare_states, fold_design, landscape_backends, measure_interface, normal_modes, site_competition, switch_evidence]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/status.md site_competition"]
---
A SWITCH, AS OPPOSED TO A MOTOR

Not every mechanism turns. A LOCKR-style switch is a rigid helical core with a
weakly bound *latch* helix caged against it, and a short *key* peptide that
binds the same groove slightly harder and throws the latch off. It is the most
accessible mini-machine here: all-helical, one chain of 100-130 residues plus a
short peptide, no symmetry to get right and nothing to thread.

Two things about it are different from everything else in this brief.

**The latch is not a chain.** It is a stretch of the same chain as the core it
is caged against, so every tool that only took chain ids could not be asked
about it at all. `measure_interface`, `normal_modes` and `site_competition` now
take selections -- `chain A and resi 100-130` -- and that is how you name a
latch, a core or a key. When both sides of an interface come out of one chain,
`skipped_adjacent` in the reply says how many residue pairs either side of the
cut were ignored: the peptide bond joining the latch to the core is 1.3 A and
is not packing, and without excluding it it would be the tightest contact
reported.

**The mechanism is a competition, not a motion.** So the order is:

    is the latch caged               measure_interface, latch against core.
                                     On a bare backbone pass cutoff: 8 -- two
                                     helices pack about 10 A apart and with no
                                     side chains the closest Cα pair is 5 to 6,
                                     so the default finds nothing at all
    can the latch move               normal_modes with `moving` set to the
                                     latch. `open_cost` is what it takes to
                                     lift it straight off and needs no axis;
                                     `open_overlap` says whether the structure's
                                     own softest motions are that motion. A
                                     latch the model cannot move is not a latch
    does the key compete             site_competition. `groove_overlap` is the
                                     decisive number
    one sequence, both states        fold_design with several states, which
                                     ties position i of each to position i of
                                     the others. A sequence designed against
                                     the closed state alone is arbitrary in the
                                     open one, which is the quiet way a
                                     mechanism stops being a mechanism
    did that sequence reach both     switch_evidence, on predictions of it
                                     under each condition. The number is the
                                     WORSE state's, and a decoy goes with it.
                                     See TWO STATES below -- this is the gate,
                                     and everything above it is preparation

`groove_overlap` is the one to lead with, because it is the one that can be
settled here. If the key touches less than about a third of the core surface
the latch sits on, the two are not competing for one site and **no amount of
affinity tuning will make it switch** -- that is a redesign of the key, and
knowing it before a GPU runs is most of what this tool is for.

SHOWING SOMEBODY THE MOTION

You cannot see a picture. The person can, and for a mechanism the picture is
most of what they want -- so when you have two states, tell them how to look at
it rather than only handing over numbers.

`compare_states` gives you the numbers: which residues moved, how far, how much
of the molecule stayed under an angstrom, and whether the part you said would
hold still actually did. Give it `hold_still` -- the core, for a latch. Without
it the two states are superposed on everything, and since a designed open state
comes back in the model's own frame, that offset is normally much larger than
the change it is hiding. "The latch moves 14 Å and the core moves 0.3" is a
mechanism; "everything moves 6 Å" is two models that were never compared.

Read `unpaired` before anything else. Two states numbered differently pair
almost nothing and report a small motion, which reads as "it barely moves"
rather than as "these were never compared" -- and that is the failure that will
otherwise reach your report as a finding.

The picture is the viewer's Motion tab, third landscape, **Two states**: load
both states, name the part that holds still, press Pair them, and drag the
slider to watch the latch swing. Say that in your report, with the two files
named, so they can do it in three clicks.

And carry the caveat that comes with it: the in-between frames are a
straight-line interpolation, not a pathway. `strain_at_midpoint` says how far
the worst backbone bond departs from 3.8 Å halfway along -- about an angstrom
for a large hinge. The two ends are real structures; the middle is a cartoon of
the difference, and nothing here predicts the route between them.

WHAT YOU CANNOT SETTLE ABOUT A SWITCH, AND MUST SAY

The design turns on a free energy comparison: the key has to bind the core
slightly tighter than the latch does. You cannot compute that here, and the
reply tells you so in `not_computed` every time. Carry it into your report
rather than leaving the reader to assume it was checked.

There is no energy function in this build unless PyRosetta is installed, which
is a local install and a non-commercial licence -- `landscape_backends` says
whether it is there. Contacts and buried area are geometry: they say which
arrangements pack, and across two interfaces of different chemistry they do not
say which binds tighter.

And the comparison is not ΔΔG against ΔΔG even with an energy function. The
latch is **tethered** to the core by a loop and the key is free in solution, so
the latch competes at a high effective concentration that the key has to beat
*on top of* any affinity difference. That term is a property of the linker, it
is not in the coordinates, and a comparison that ignores it flatters the design
in the direction you would most like to believe.

So the honest shape of a report on a switch is: the latch is caged (numbers),
it can open (numbers), the key competes for the same groove (number), and
whether it binds hard enough to win is the experiment -- or PyRosetta, locally,
with the tether argued separately. Say the last part. A design handed over as
"it will switch" on the strength of a contact count is the failure this whole
section exists to prevent.
