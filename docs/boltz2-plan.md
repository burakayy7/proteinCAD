# Boltz-2 alongside Boltz-1 — the plan, and what was done to it

**Superseded on 26 December 2026: the code is written. See `docs/boltz.md`.**
This page is kept for the reasoning, and for the three places the plan was
wrong. Nothing has run on hardware; the weights have not been published, and
publishing them is `deploy/aws/worker/build.sh weights boltz2` (6.2 GB, no image
rebuild), which is the owner's to run.

**Where the plan was wrong**, all three read from boltz 2.2.1's own `main.py`:

1. *"`ccd.pkl` is shared."* It is not. Boltz-2 reads a `mols/` directory that
   `mols.tar` unpacks to, and never opens `ccd.pkl`. Separate caches.
2. The archive and the directory are **both** needed: `download_boltz2` tests
   for `mols.tar` before it tests for `mols/`, so a cache holding only the
   unpacked tree tries to download 1.9 GB from a container with no network. The
   machine unpacks it on the host side, because the mount is read-only.
3. `boltz2_aff.ckpt` is checked on **every** Boltz-2 run, whatever the job asked
   for. The affinity checkpoint is not optional, so this is 6.2 GB rather than
   "roughly the size of Boltz-1's 3.6 GB".

One thing the plan did not raise: upstream runs Boltz-2 at `bf16-mixed`, and the
T4 everything here has run on has no bfloat16. Untested either way.

The original text follows.

---

The change request said to stop and write the
plan if the model image cannot be rebuilt from here, and it cannot: the image
is built by CodeBuild inside AWS (`deploy/aws/worker/build.sh image`, ~35 min)
and the weights are published by a second job (`build.sh weights`). Both cost
money and neither is something to start without being asked.

## The finding that changes the size of this

**The image already runs Boltz-2's code.** `colab_worker.py` has
`BOLTZ_DEPS = ("boltz==2.2.1",)` and invokes it as
`--model boltz1` (`colab_worker.py:11109`). `boltz` 2.x is the Boltz-2
codebase; `--model` selects the checkpoint. So this is not a new environment,
a new interpreter or a new 10 GB layer. It is:

1. a second checkpoint published to the weights mount,
2. `--model boltz2` where the job asks for it,
3. two input-YAML features the installed CLI already understands.

That is much smaller than "add a model", and it is why this is worth doing
properly rather than half-landing.

## What is wanted, and what it actually buys

### Templates — the real prize

`switch_evidence` names this in its `not_computed` on every call: without
templates "a prediction that lands on neither state may mean the sequence is
wrong, or only that nothing told the predictor what to aim at, and you cannot
tell which." With templates the published form of the screen becomes possible:
predict the designed sequence against each endpoint as a template and measure
the drift from each.

Boltz-2's YAML has a `templates:` section taking CIF paths. The field-level
schema was not confirmed while writing this — the Boltz docs page for it was
not reachable — so **step one is to read `boltz`'s own schema in the installed
package** (`boltz/data/parse/schema.py` in the image) rather than guessing.

### The affinity head — smaller than it sounds, and worth saying so

Boltz-2 predicts `affinity_pred_value` (log10 IC50 in µM, lower is stronger)
and `affinity_probability_binary`, selected with
`properties: - affinity: {binder: <chain>}`.

**It is for small-molecule ligands only.** The binder must be a single ligand
chain, not a polymer; one ligand per prediction; and protein–protein binding
affinity is not supported. So:

- It does **not** fill the "no affinity number anywhere in this build" gap for
  an interface, a binder, a rotor against a stator, or anything else
  protein–protein. Those remain unmeasured, and the existing `not_computed`
  blocks that say so stay exactly as they are.
- For the **ion-gated hinge specifically it is probably not usable either**: a
  bare Ca²⁺ is not the kind of binder the affinity head was trained on
  (small-molecule IC50 data), and reporting a log10 IC50 for a metal ion would
  be a number with no meaning attached to it.

This is the part of the original request that looks like the wrong shape. The
templates half is worth doing on its own; the affinity half should be scoped as
"for ligand designs from RFdiffusionAA and RFdiffusion3", not as the answer to
the affinity gap, and if it lands it needs a `not_computed` of its own saying
what it is not.

## The work, in order

1. **Read the schema in the image.** `boltz`'s `templates` and `properties`
   blocks, from the installed package. Nothing below is safe to write first.
2. **Publish the weights.** A `boltz2` entry in `BOLTZ_WEIGHTS` with a pinned
   HuggingFace revision, size and sha256 — the way `boltz1_conf.ckpt` is
   pinned now — plus a `build.sh weights boltz2` target. `ccd.pkl` is shared.
   The mount is `/models/boltz1`; it should become `/models/boltz` with both,
   or gain a sibling. **Check the free space on the weights volume first.**
3. **Make the model a variable.** `BOLTZ_MODEL` is a module constant used in
   five places including `BoltzFolder.name` and the `source` field. It has to
   become per-job, and `source` must keep saying which checkpoint ran — that
   convention is what stops numbers from two folders being compared, and it is
   load-bearing here because Boltz-1 and Boltz-2 numbers are not comparable.
4. **Add `boltz2` to the enums**: `folder` in `fold_design`, the model option
   in `predict_structure`, both Python and JS, then re-run
   `tools/export_agent_tools.py`.
5. **Templates through to `switch_evidence`.** Its prediction step takes the
   designed sequence and a condition; it gains an optional template per state.
   Its worse-of-two rule and its decoy requirement do not change — the change
   request is explicit that this tool must not become more permissive, and
   templates make it *stricter* in effect, because "nothing told the predictor
   what to aim at" stops being an excuse.
6. **Affinity as its own field**, with its own provenance note saying: log10
   IC50 in µM, small-molecule ligands only, not an interface affinity, not
   comparable with anything else here.
7. **Update the `not_computed` that becomes wrong.** `switch_evidence`'s
   template complaint stops being true for a Boltz-2 run and stays true for a
   Boltz-1 one. It needs to say which, not be deleted.
8. **Capability reporting.** The deployment already reports `image_tools`; a
   job asking for `boltz2` against an image without it must be refused by name
   before it costs a GPU, the way the other missing capabilities are.

## What must not change

Boltz-1 keeps working and stays the default until Boltz-2 has actually run
here. The `source` field stays. The warning that numbers from different
folders are not comparable stays and gains a case. `switch_evidence` does not
get more permissive.

## Cost to land

One image rebuild (~35 min) only if step 3 touches the Dockerfile; otherwise
`build.sh weights boltz2` plus a redeploy and a new machine. The checkpoint is
roughly the size of Boltz-1's 3.6 GB, which is a real amount of the weights
volume — see "Spending less" in `deploy/aws/SERVERLESS-DEPLOY.md`.
