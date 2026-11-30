#!/usr/bin/env python3
"""The two guiding potentials this build adds to RFdiffusion, checked.

`deploy/aws/worker/patches/rfdiffusion-group-potentials.patch` adds
`group_distance` and `group_rotation` to RFdiffusion's potentials module, so
that a partial-diffusion run can be biased ALONG a named coordinate instead of
only noised isotropically around its reference.

Those classes live inside the model image and cannot be imported here: the
module they land in pulls RFdiffusion's whole dependency tree. What CAN be
checked here is the only thing that decides whether a potential works -- its
value and its gradient -- so the classes are read out of the patch itself and
exercised directly against finite differences. If this passes, the arithmetic
that goes into the image is the arithmetic that was tested.

Needs torch. Needs no RFdiffusion checkout, no weights and no GPU. Without
torch it says so and exits 0, because the machines that run the rest of the
suite do not all have one.
"""

import ast
import math
import re
import sys
from pathlib import Path

try:
    import torch
except ImportError:
    print("no torch here, so the potentials are not checked -- "
          "`pip install torch` to run this")
    raise SystemExit(0)

ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / "deploy/aws/worker/patches/rfdiffusion-group-potentials.patch"


def classes_from_patch():
    """The two classes, read out of the patch that installs them.

    Read rather than copied so there is one source: a test holding its own
    copy of the arithmetic is a test that passes while the image ships
    something else.
    """
    added = []
    for line in PATCH.read_text().splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    source = "\n".join(added)
    # The patch also touches manager.py and the registry; keep the block from
    # the first helper to the end of the second class.
    start = source.index("def _residue_set(")
    end = source.index("implemented_potentials = {") if "implemented_potentials = {" in source \
        else len(source)
    block = source[start:end]
    # Trim anything after the last complete class body.
    while block and not block.rstrip().endswith("** 2"):
        block = block[:block.rfind("\n")]
    namespace = {"torch": torch, "math": math, "Potential": type("Potential", (), {})}
    exec(compile(ast.parse(block), str(PATCH), "exec"), namespace)
    return namespace


_ns = classes_from_patch()
group_distance = _ns["group_distance"]
group_rotation = _ns["group_rotation"]
_residue_set = _ns["_residue_set"]

ok = fail = 0
def check(what, cond, detail=""):
    global ok, fail
    if cond: ok += 1; print(f"  ok   {what}" + (f"  ({detail})" if detail else ""))
    else: fail += 1; print(f"  FAIL {what}  ({detail})")

check("ranges parse one-based inclusive", _residue_set("1-3") == [0,1,2], str(_residue_set("1-3")))
check("and lists and singletons mix", _residue_set("1-2,5,7-8") == [0,1,4,6,7], str(_residue_set("1-2,5,7-8")))
try: _residue_set("5-1"); check("a backwards range is refused", False)
except ValueError as e: check("a backwards range is refused", True, str(e))

# Two compact domains 25 A apart, offset off the z axis so the rotation about
# z is well defined. Random clouds will not do: 20 Gaussian points either side
# share a centroid, which puts the pair at a separation of ~2 A and exactly
# antiparallel -- a stationary point of the rotation potential and no test of
# anything.
torch.manual_seed(0)
L = 40
xyz = torch.randn(L, 27, 3, dtype=torch.float64) * 2.0
xyz[:20, :, 0] -= 12.0
xyz[:20, :, 1] += 6.0
xyz[20:, :, 0] += 13.0
xyz[20:, :, 1] -= 5.0

def finite_difference(pot, xyz, n=12):
    """Analytic gradient against a central difference, on random coordinates."""
    x = xyz.clone().requires_grad_(True)
    value = pot.compute(x)
    value.backward()
    g = x.grad.clone()
    worst = 0.0
    torch.manual_seed(1)
    for _ in range(n):
        i = int(torch.randint(0, L, (1,))); k = int(torch.randint(0, 3, (1,)))
        h = 1e-6
        up = xyz.clone(); up[i, 1, k] += h
        down = xyz.clone(); down[i, 1, k] -= h
        numeric = (pot.compute(up) - pot.compute(down)) / (2 * h)
        worst = max(worst, abs(float(numeric) - float(g[i, 1, k])))
    return float(value.detach()), worst

# --- group_distance ---
gd = group_distance("1-20", "21-40", target=30.0, weight=1.0)
v, err = finite_difference(gd, xyz)
check("group_distance gradient matches finite differences", err < 1e-5, f"worst {err:.2e}")
# At the target the potential is zero and maximal.
Ca = xyz[:, 1]
d = float(torch.linalg.norm(Ca[20:].mean(0) - Ca[:20].mean(0)))
at = group_distance("1-20", "21-40", target=d, weight=1.0)
check("it is zero exactly at the target separation", abs(float(at.compute(xyz))) < 1e-9,
      f"d={d:.3f} value={float(at.compute(xyz)):.2e}")
check("and negative away from it", float(gd.compute(xyz)) < 0, f"{float(gd.compute(xyz)):.3f}")
# The gradient must push the separation TOWARDS the target, not away.
def moves_towards(pot, xyz, target):
    x = xyz.clone().requires_grad_(True)
    pot.compute(x).backward()
    stepped = xyz + 1e-3 * x.grad          # the manager ascends the gradient
    before = float(torch.linalg.norm(xyz[20:,1].mean(0) - xyz[:20,1].mean(0)))
    after = float(torch.linalg.norm(stepped[20:,1].mean(0) - stepped[:20,1].mean(0)))
    return before, after
before, after = moves_towards(group_distance("1-20","21-40",target=60.0,weight=1.0), xyz, 60.0)
check("ascending its gradient moves the groups towards a LARGER target",
      after > before, f"{before:.3f} -> {after:.3f}, target 60")
before, after = moves_towards(group_distance("1-20","21-40",target=5.0,weight=1.0), xyz, 5.0)
check("and towards a SMALLER one", after < before, f"{before:.3f} -> {after:.3f}, target 5")

# --- group_rotation ---
HINGE = dict(origin_x=0.0, origin_y=-14.0, origin_z=0.0, axis_x=0, axis_y=0, axis_z=1)
gr = group_rotation("1-20", "21-40", target=40.0, weight=1.0, **HINGE)
v, err = finite_difference(gr, xyz)
check("group_rotation gradient matches finite differences", err < 1e-5, f"worst {err:.2e}")
def angle_now(xyz, axis=(0.,0.,1.), origin=(0.,-14.,0.)):
    Ca = xyz[:,1]; n = torch.tensor(axis, dtype=Ca.dtype); n = n/torch.linalg.norm(n)
    a = Ca[:20].mean(0); b = Ca[20:].mean(0)
    o = torch.tensor(origin, dtype=Ca.dtype)
    va, vb = a-o, b-o
    pa = va - torch.dot(va,n)*n; pb = vb - torch.dot(vb,n)*n
    return math.degrees(float(torch.atan2(torch.dot(n, torch.linalg.cross(pa,pb)), torch.dot(pa,pb))))
now = angle_now(xyz)
at = group_rotation("1-20","21-40", target=now, weight=1.0, **HINGE)
check("it is zero exactly at the target angle", abs(float(at.compute(xyz))) < 1e-9,
      f"angle={now:.2f} deg value={float(at.compute(xyz)):.2e}")
# And it turns the right way.
for target in (now + 30, now - 30):
    pot = group_rotation("1-20","21-40", target=target, weight=1.0, **HINGE)
    x = xyz.clone().requires_grad_(True); pot.compute(x).backward()
    after = angle_now(xyz + 1e-2 * x.grad)
    closer = abs(after - target) < abs(now - target)
    check(f"ascending its gradient turns towards {target:.1f} deg", closer,
          f"{now:.2f} -> {after:.2f}")
# The gradient of a single step is small -- RFdiffusion applies it over 200
# denoising steps with a guide scale -- so the size is checked at a step large
# enough to see, which is what says the gradient has magnitude and not just a
# sign.
for target in (now + 30, now - 30):
    pot = group_rotation("1-20","21-40", target=target, weight=1.0, **HINGE)
    x = xyz.clone().requires_grad_(True); pot.compute(x).backward()
    after = angle_now(xyz + 100.0 * x.grad)
    check(f"a large step down its gradient turns a degree or more towards {target:.1f}",
          abs(after - target) < abs(now - target) - 1.0, f"{now:.2f} -> {after:.2f}")

# The motion it exists for: domain B swinging about the hinge. The angle must
# track the rotation that was applied, exactly.
def swing(xyz, degrees, origin=(0., -14., 0.)):
    t = math.radians(degrees)
    rot = torch.tensor([[math.cos(t), -math.sin(t), 0.],
                        [math.sin(t),  math.cos(t), 0.],
                        [0., 0., 1.]], dtype=torch.float64)
    o = torch.tensor(origin, dtype=torch.float64)
    out = xyz.clone()
    out[20:] = (xyz[20:] - o) @ rot.T + o
    return out
swung = swing(xyz, 25.0)
check("a 25 degree swing about the hinge reads as 25 degrees",
      abs((angle_now(swung) - angle_now(xyz)) - 25.0) < 1e-6,
      f"{angle_now(xyz):.3f} -> {angle_now(swung):.3f}")
check("and the potential is at its maximum when the target is that angle",
      abs(float(group_rotation("1-20","21-40", target=angle_now(swung), weight=1.0,
                               **HINGE).compute(swung))) < 1e-9)

# What it does NOT see, said out loud rather than discovered later: the angle
# is the ORBIT of a group's centre about the axis, so a domain spinning about
# its own centre moves neither coordinate. A hinge swings, so this is the right
# coordinate for one; an axle that turns in place needs a different one.
def spin(xyz, degrees):
    t = math.radians(degrees)
    rot = torch.tensor([[math.cos(t), -math.sin(t), 0.],
                        [math.sin(t),  math.cos(t), 0.],
                        [0., 0., 1.]], dtype=torch.float64)
    centre = xyz[20:, 1].mean(0)
    out = xyz.clone()
    out[20:] = (xyz[20:] - centre) @ rot.T + centre
    return out
spun = spin(xyz, 25.0)
check("a domain spinning about its OWN centre moves neither coordinate",
      abs(angle_now(spun) - angle_now(xyz)) < 1e-6
      and abs(float(torch.linalg.norm(spun[20:,1].mean(0) - spun[:20,1].mean(0)))
              - float(torch.linalg.norm(xyz[20:,1].mean(0) - xyz[:20,1].mean(0)))) < 1e-6,
      f"angle {angle_now(xyz):.3f} -> {angle_now(spun):.3f}")

# An origin inside a domain is refused rather than silently flat.
try:
    group_rotation("1-20","21-40", target=0.0, origin_x=-12.0, origin_y=6.0, origin_z=0.0,
                   axis_z=1).compute(xyz)
    check("an origin sitting on a group centre is refused", False)
except ValueError as e:
    check("an origin sitting on a group centre is refused", "no angle about it" in str(e), str(e)[:60])

print(f"\n{ok} passed, {fail} failed")
raise SystemExit(1 if fail else 0)
