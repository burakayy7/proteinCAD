# Patches applied to upstream checkouts at image build time

## `rfdiffusion-group-potentials.patch`

Adds two guiding potentials to RFdiffusion, `group_distance` and
`group_rotation`, and makes one small change to the potential-string parser.

**Why a patch and not a plug-in.** RFdiffusion's potentials are classes in a
dict, `implemented_potentials` in `rfdiffusion/potentials/potentials.py`, and
its manager asserts membership of that dict before constructing anything. There
is no registration hook, so a new potential has to be in the file.

**What it changes.**

| file | change |
| --- | --- |
| `rfdiffusion/potentials/potentials.py` | `import math`; `_residue_set`; the two classes; both registered |
| `rfdiffusion/potentials/manager.py` | `parse_potential_string` keeps a value that is not a number, instead of raising |

The parser change is required, not cosmetic: upstream casts **every** value
except `type` to `float`, so `group_a:1-75` raises `ValueError` before any
constructor is reached. After the patch a value that will not parse as a float
stays a string. Every upstream potential takes numbers only, so none of them
changes behaviour — there is a check for that in `tools/check_potentials.py`.

**What they compute.**

    type:group_distance,weight:1,group_a:1-75,group_b:76-148,target:30

The distance between two groups' centres of mass, quadratic in the error from
`target` (angstroms). `partialT` is isotropic noise — it samples *near* a
reference and cannot be told to sample *along* a coordinate. This is the along.

    type:group_rotation,weight:1,group_a:1-75,group_b:76-148,target:40,
    origin_x:12.4,origin_y:-3.1,origin_z:8.0,axis_x:0,axis_y:0,axis_z:1

The angle of the two groups' centres about `axis`, seen from `origin`, in
degrees. Two coordinates and not one because Diff-Switch's documented failure
was a centre-of-mass CV that missed an inter-domain rotation: two domains can
turn against each other without their centres moving apart.

`origin` is **required and it is the hinge.** It cannot default to the centroid
of the two groups — that was tried, and it is degenerate: the joint centroid
lies on the line between the two centres by construction, so the projected
vectors are always antiparallel, the angle is always 180° and the gradient is
always zero. The potential ran, reported a sensible value, and moved nothing.
`normal_modes` returns the pivoting residues as `hinges`; their centroid is the
origin to pass, and the soft mode's axis is the axis.

**What `group_rotation` does not see.** The angle is the ORBIT of a group's
centre about the axis. A domain spinning about its own centre moves neither
this nor `group_distance`. A hinge swings, so this is the right coordinate for
one; an axle that turns in place is not covered by either.

**Testing.** `python3 tools/check_potentials.py` checks both against finite
differences and asserts the sign of the gradient, that a 25° swing about the
hinge reads as 25°, and the degenerate cases above. It needs `torch` and skips
with a message when there is none; it does **not** need the RFdiffusion
checkout, the weights, or a GPU.

**This is not live until the image is rebuilt.** The potentials exist only
inside the model image, so a deployment running an older image will reject a
job naming them with RFdiffusion's own "not one of the implemented potentials".
Rebuild with:

    deploy/aws/worker/build.sh image      # about 35 minutes, inside AWS

and the spec-side validation in `colab_worker.option_problems` refuses the
mistakes that would otherwise fail on the GPU rather than in the spec.
