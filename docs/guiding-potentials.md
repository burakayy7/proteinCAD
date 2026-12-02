# Directed sampling: `group_distance` and `group_rotation`

**Status: implemented and unit-tested, NOT live.** The potentials live inside
the model image. Until `deploy/aws/worker/build.sh image` has run, a job naming
either is rejected by RFdiffusion with "not one of the implemented potentials".

## The problem

`partial` diffusion is undirected. `partialT` is a number of noising steps, and
the noise is isotropic: it samples *near* a reference structure and there is no
way to tell it to sample *along* a particular coordinate. For a second
conformation the consequence is that the conformation arrives by luck, and the
luck gets worse as the displacement needed grows — which is exactly the regime a
hinge is in.

Diff-Switch (Omidi et al., 2026) biases sampling along a user-chosen collective
variable. Their documented failure case was a centre-of-mass CV that missed an
inter-domain rotation, which is why there are two coordinates here and not one:
two domains can turn against each other without their centres moving apart.

## What was added

Both are ordinary RFdiffusion guiding potentials — small differentiable
functions of the coordinates, registered in `implemented_potentials`.

### `group_distance`

    type:group_distance,weight:1,group_a:1-75,group_b:76-148,target:30

The distance between two groups' centres of mass, quadratic in the error from
`target` (angstroms).

### `group_rotation`

    type:group_rotation,weight:1,group_a:1-75,group_b:76-148,target:40,
    origin_x:12.4,origin_y:-3.1,origin_z:8.0,axis_x:0,axis_y:0,axis_z:1

The angle of the two groups' centres about `axis`, seen from `origin`, in
degrees. `atan2`, not `arccos`: `arccos` has an infinite derivative where the
vectors line up, which is where a hinge at its limit sits.

**`origin` is required and it is the hinge.** Defaulting it to the centroid of
the two groups was tried and is degenerate — that point lies on the line between
the two centres by construction, so the projected vectors are always
antiparallel, the angle is always 180° and the gradient is always zero. The
potential ran, reported a plausible value and moved nothing. Compose it with
`normal_modes`, which returns each mode's `pivot_centroid` (the centre of its
`hinges`) and `hinge_axis` (the rotation that best fits the mode about that
point, with `explained` saying how well): the first is the origin and the
direction of the second is the axis. The axis is fitted, not measured, and a mode
that is not a rotation there gives an `explained` near zero. When the two lobes
can be named, ask with `hinge: {fixed, moving, pivot}` and take a mode's `turn`
instead: its `point` and `direction` are measured from those lobes' own motion in
that mode, and its `pivot_offset` says how far it passes from the pivot you meant.

**It measures orbit, not spin.** A domain rotating about its own centre moves
neither coordinate. A hinge swings, so this is the right coordinate for one.

## Where each piece lives

| piece | file | live? |
| --- | --- | --- |
| the potentials | `deploy/aws/worker/patches/rfdiffusion-group-potentials.patch` | only after an image rebuild |
| applying the patch | `deploy/aws/worker/Dockerfile` | at the next build |
| spec validation | `colab_worker.option_problems` → `_group_potential_problems` | **yes** |
| offered as examples | `colab_worker.POTENTIAL_EXAMPLES` | **yes** |
| the brief | `web/agent-instructions.md` | **yes** |
| the maths, checked | `tools/check_potentials.py` | **yes** (needs torch) |

`partial` already offered the potentials group before this change, so no mode
table needed editing.

## What was measured

`tools/check_potentials.py` reads both classes out of the patch itself — so the
tested arithmetic is the shipped arithmetic — and checks, with torch and no
model:

- both gradients against central finite differences (worst error ~1e-9)
- each potential is exactly zero at its target and negative away from it
- ascending the gradient moves the separation towards a larger target and
  towards a smaller one
- a 25° swing of one domain about the hinge reads as 25.000°
- a domain spinning about its own centre moves neither coordinate
- an origin sitting on a group's centre is refused rather than returning zero
- every upstream potential string still parses to pure floats after the
  manager change

**Not measured:** any actual RFdiffusion run. The claim in the change request —
that a partial run with `group_distance` at a larger separation gives a higher
`ca_rmsd_to_input` along that coordinate than an unbiased run at the same
`partialT` — needs a GPU and a rebuilt image, and has not been run.

## The parser change

Upstream's `parse_potential_string` casts every value except `type` to `float`,
so `group_a:1-75` raises before any constructor is reached. The patch makes a
value that will not parse as a float stay a string. Every upstream potential
takes numbers only, so none of them changes behaviour; there is a check for
that in `tools/check_potentials.py`.
