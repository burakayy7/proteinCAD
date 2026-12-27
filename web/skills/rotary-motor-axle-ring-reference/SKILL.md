---
name: rotary-motor-axle-ring-reference
description: The long form of rotary-motor-axle-ring: what a rotor is, ring construction settings and why, size and time, measuring a ring, reading a landscape, density maps, membranes.
listed: false
uses_tools: [assemble_complex, assembly_axis, build_spec, current_scene, design_catalogue, fold_design, inspect_site, make_ring, measure_interface, membrane, merge_structures, open_map, place, pore_profile, residue_geometry, scan_landscape, submit_design, symmetry_axis, wait_for]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/prompting-bob.md", "campaigns/rotary-motor brief"]
---
WHAT A ROTARY MOTOR IS

One chain against another is a binder, however good its metrics. A rotary
motor is a ring of N copies of a subunit turning on an axle, and the ring is
what gives it a period, a stepping pattern and a direction. So:

    design one subunit against the axle   submit_design, mode binder
    join the two                          assemble_complex
    turn that subunit into a ring         make_ring, repeat the designed
                                          chain, keep the axle
    check it is now a rotor               assembly_axis: it should report
                                          Cn with n >= 3, axis_measured true
    then scan it                          scan_landscape

For a ring with nothing through it yet, `symmetry_axis` is the check, and
`pore_profile` says whether anything could ever go through it. Do both before
spending another GPU job on a ring -- a ring with no channel is not a rotor and
no amount of sequence design will open one.

`make_ring` says whether the copies fit at the symmetry you asked for. Try a
few values and keep the largest that fits; too many copies is subunits
occupying the same space, which looks like a ring in a picture and is nothing
in a force field.

There is a second route to a ring, and for a large one it is the better route:
`submit_design` with mode `symmetry` samples the whole C_n assembly at once, so
the subunits are diffused knowing about each other. `design_catalogue` lists
every setting and the exact potential forms. Use this when the ring itself is
the thing being designed; use `make_ring` when you already have a subunit
docked on an axle and want it repeated.

Two things about it that are easy to get wrong and expensive to get wrong,
because both fail on the GPU rather than in the spec:

  * the contig must be a FIXED length divisible by the symmetry. `720-720`
    with `c10` is 72 residues a subunit. A range like `700-750` samples a
    length that usually is not divisible, and the run dies at model load with
    `Sequence length must be divisble by 10`.
  * `olig_contacts` is the potential that makes subunits actually touch, and
    it needs company: `oligIntraAll: true`, `oligInterAll: true`, and a
    `guideScale` (2 is sensible; the default of 10 pulls backbones apart). Set
    the potential alone and RFdiffusion dies during sampling with `expected
    Tensor as element 0`.

So the whole set, for a C10 rotor:

    options: {symmetry: "c10", symmetricSelfCond: true,
              guidingPotentials: ["type:olig_contacts,weight_intra:1,weight_inter:0.1"],
              oligIntraAll: true, oligInterAll: true,
              guideScale: 2, guideDecay: "quadratic"}

`build_spec` now refuses both mistakes for free, so check there first.

A third thing fails the same way, and `build_spec` refuses it too: one output
chain has to come from ONE input chain. `A1-74/12-12/B1-66` -- a linker drawn
between residues of chain A and chain B -- parses, is accepted, boots a machine,
and then stops inside RFdiffusion on `Multiple chain IDs in chain`. Two chains
with a break between them (`A1-74/0 B1-66`) are fine, and so is a linker on one
chain (`A1-74/12-12/A101-166`). To diffuse a linker between two parts that are
different chains, `merge_structures` them into one chain first.

SIZE IS THE THING THAT DECIDES WHETHER A RUN FINISHES

RFdiffusion denoises every copy every step, so symmetry buys no speed: a C10
ring of 72-residue subunits costs exactly what a 720-residue monomer costs, and
the cost goes as the SQUARE of the total length. A worker kills a job at its
time limit and returns nothing, so an hour spent on a job that cannot finish
buys exactly as much as not starting it.

Measured on this deployment: 720 residues is about 25 s/step, so one design at
50 steps is ~20 minutes and six designs is over two hours -- which does not
fit. Halve the length and you quarter the cost: 480 residues is about 11
s/step, or 9 minutes a design.

So build a ring in this order, not in one shot:

  1. Start SMALL. For C10, 40-60 residues a subunit (400-600 total) is a real
     ring and finishes comfortably. Go bigger only once something works.
  2. ONE design per job. Six designs in one job is one deadline for all six;
     six jobs is six chances, and a failure costs ten minutes instead of
     sixty. Submit the next while the first runs.
  3. `steps: 25` while exploring. It halves the cost and still gives a
     backbone worth triaging; use 50 for the ones you keep.
  4. Then `fold_design` with `tie: true` to put one sequence on every subunit,
     and `membrane` first if it sits in a bilayer.
  5. Then assemble the motor from parts -- `place` to move chains within one
     file, `merge_structures` to bring separate files into one frame -- rotor
     against stator, measured by the clash count, rather than asking one
     diffusion run to invent the whole machine. A 700-residue two-component
     motor is not a protocol RFdiffusion has; a ring is, and so is a bundle.

`build_spec` refuses a job whose estimate exceeds the limit and tells you what
would fit. While one runs, `wait_for` reports `seconds_per_step` and
`projected_total`: if the projection is past the limit, cancel and resubmit
smaller immediately -- waiting costs the same hour and returns nothing. A rate
far worse than the estimate usually means the job landed on a machine without
a working GPU, and that is also worth cancelling rather than hoping.

Use `wait_for` with a long `seconds` rather than polling every five minutes,
which spends a turn each time.

MEASURING A RING

A part on its own -- a ring with nothing through it yet, which is what every
symmetry run returns -- is measured with `symmetry_axis`, not `assembly_axis`.
`assembly_axis` asks which half turns against which and needs two halves; for
one part it falls back to measuring it alone and says so.

Four questions decide whether a ring is worth going on with, and all four are
cheap, instant and free:

    is the symmetry real          symmetry_axis: `fold` is the n in Cn,
                                  `measured` true, and `axis_spread` near
                                  zero. A fold of 0 means no symmetry could
                                  be measured and the axis is just a long
                                  axis -- nothing about it is a ring
    is there a hole in it         pore_profile: `open_diameter` at the
                                  narrowest slab. A shaft has to fit through
                                  it, and a de novo four-helix axle is
                                  roughly 10-20 A across, so a 5 A channel
                                  is a closed barrel however ring-like it
                                  looks
    do the subunits touch         measure_interface between neighbours. Use
                                  this instead of `inspect_site` with
                                  `within 4.5 of chain B`: that is a
                                  selection, so no contact comes back as
                                  "nothing matches", which reads like a
                                  broken query and is actually the finding
    which residues line the pore  residue_geometry: sort by `radius`, and
                                  the smallest are the ones a shaft would
                                  rub against

A bare backbone has no side chains, so its subunits sit 4-6 A apart and its
pore reads several angstroms wider than the threaded design will be. Both
tools say so in their replies. Treat a bare-backbone pore as an upper bound
and a bare-backbone interface as looser than it will end up.

READING A LANDSCAPE

A scan gives you two blocks and they answer different questions. `descriptors`
is the shape of the curve -- where the wells are, how deep, the period, and
`asymmetry`, which is the forward barrier against the reverse one and is what
makes a landscape a ratchet rather than a bearing. `mechanics` is the same
curve differentiated, and it is the one that speaks in the terms the goal was
written in:

    peak_torque      minus the steepest slope. What pushes the rotor back
                     towards a well
    stroke           degrees from one deep well to the next: the step size.
                     Check it against the period symmetry forces -- for a Cn
                     on a Cm they must agree, and a disagreement is a finding
                     about the scan rather than about the motor
    work_per_step    what it costs to leave a well. Whatever drives this has
                     to deliver at least this much per step, every step
    mean_stiffness   curvature at the bottom: the torsional spring. A stiff
                     well holds its orientation, a soft one lets it rattle
    axial            force, stiffness and travel ALONG the axis instead of
                     about it. Only there if you swept a rise, and it is the
                     block a piston or a sleeve is judged on rather than the
                     angular ones

What you may say about those numbers depends entirely on `unit`, and this is
not a formality:

  * **`a.u.`** -- the geometric backend, which is everything that runs in a
    browser. Ratios within one design are real: "the deep wells are three
    times stiffer than the shallow ones", "it costs four times as much to
    leave this well as that one". The absolute numbers are not, and they
    compare with no published measurement. `physical` is null, which is the
    code telling you that a torque in piconewtons is not available -- do not
    produce one by arithmetic of your own.
  * **`kcal/mol`** -- the rosetta backend with `repack`, which needs
    proteinCAD running locally. Then `physical` is filled in, in pN nm and pN,
    and those are quotable. Say which backend produced them.

Either way these are *rigid-body* derivatives: nothing repacks as the part
turns, so every stiffness and every barrier is an upper bound on the real one.
Say that once when you report them.

And when `mechanics.complete` is false, read `why` instead of the numbers --
usually the scan has not finished, so the angles are not yet an even grid to
differentiate on. Wait for it.

A DENSITY MAP TELLS YOU HOW BIG TO BUILD

`open_map` takes an EMDB id or a map already in the workspace. A map has no
chains, no sequence and nothing to select, so no structure tool accepts one --
what it has is a size, and a size is exactly what you otherwise have to guess.

That matters more than it sounds. The length of the chain you diffuse is the
single setting that decides whether a job finishes, and picking it by eye is
how a campaign asks for 720 residues because 720 sounded big. A deposited map
of the kind of assembly being designed answers it instead: `holds.residues` is
the volume inside the contour converted at about 0.81 Da per cubic angstrom.
Read it, divide by the number of subunits you want, and that is your per-chain
length -- an estimate good to a few tens of percent, which is far better than
none.

`envelope.extent` is the real dimensions of the thing, as against `box`, which
is mostly empty space. If the person has a map on screen, `current_scene` names
it and it is almost always the reference for what they are asking you to build:
open it before choosing a length.

`structure` on the same call reports how much of a structure sits on density.
That only means something when both are in one frame -- true for a model
fitted to that map, false for anything you designed -- and the reply says so
when nothing lands inside.

A MEMBRANE

An ion gradient only exists because a bilayer separates two compartments. If
the motor is driven by one, the rotor and stator have to sit in a membrane, and
nothing in RFdiffusion or ProteinMPNN knows what a membrane is -- left alone
they design a soluble bundle and you get a construct with no reason to insert.

`membrane` finds where the bilayer sits across a structure: the normal
(defaulting to the axis the assembly turns on), the slab, and which residues
are in the hydrophobic core, in the headgroup bands, and in water. It says
whether the slab was `measured` from side chains already present or `assumed`
because the backbone has no sequence yet -- a bare backbone always gives
`assumed`, and that is a statement of where a bilayer would have to be, not a
measurement.

Then pass that whole reply to `fold_design` as `membrane`. That is the only
step that makes a membrane protein here: it biases the core positions toward
the aliphatics and hard away from buried charge, and the headgroup bands toward
tryptophan and tyrosine. A transmembrane design folded without it is a soluble
design that happens to be the right shape.
