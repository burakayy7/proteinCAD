---
name: preflight-and-triage
description: Before the first paid job on an engine, and when a job dies before sampling: read for free what the machine can run, classify the fault, never pay twice for one blocker, hand over ONE ordered block.
triggers: [preflight, "before sampling", "read only file system", "no module named", "stale image", "worker mismatch", "missing weights", "not published", "smoke test", "pilot job", "older than the server", "first gpu job", rfdiffusionaa, "checkpoint missing"]
uses_tools: [gpu_status, design_catalogue, rfd3_guide, build_spec, submit_design, wait_for, find_placement, load_skill, record_note]
evidence: [docs/prompting-bob.md section 4, docs/status.md design engines, deploy/aws/SERVERLESS-DEPLOY.md troubleshooting, owner chat 2026-11-28, owner chat 2026-12-01, campaigns 27-28 Nov, "owner chat 2026-12-20 (no per-person GPU cap on the owner account: the agent is the cap)"]
min_hits: 1
---
WHEN. Before the first paid job on an engine or protocol this campaign has not used, and the moment any job ends before it sampled: dies in seconds, names a missing file or module, a read-only path, an offline fetch, or has `worker_mismatch`. Found a layer at a time, each after paying for it, in about 40 of 238 owner turns.

STEPS (all free)
1. `gpu_status`. Read: `state` and `error`; `stale_build` (booted before the last deploy); `stale_image` (its model image is older than the deployment); `gpu_cannot_run` (a sentence per engine: card too old, or image lacks it; different remedies, quote it); `models[].availability`, and `ligandmpnn_status.state` if you will name LigandMPNN. A model row of `absent` is not "missing": read `availability`. `configured` false: nothing to read, go to 2.
2. `design_catalogue` with `engine` and `mode`: is the protocol offered, does it need a target, are `real_runners` empty (an expired hosted sign-in; say so). For RFdiffusion3 read the `rfd3_guide` overview and the protocol's section.
3. `build_spec` with the exact arguments you will send; quote `model_input` (RFdiffusion3) or the contig back. Accepted means the validator passed, not that the machine can run it.
4. `record_note` kind plan: what you checked and what you could NOT see. `gpu_status` cannot show the weights mount except for LigandMPNN, so any other engine's missing checkpoint appears only when a job runs. "Ready" in a panel is a claim (28 Nov: RFdiffusionAA read ready; Base_ckpt.pt was absent).
5. PILOT. For an engine or protocol docs/status.md says has never run hosted (RFdiffusionAA, Proteina-Complexa, ten of RFdiffusion3's eleven protocols on 29 Nov): `submit_design` ONE design, smallest settings that still exercise it. `wait_for` it; read `worker`, `worker_mismatch`, `error`. A batch only after it finishes. (From the record, not a measured effect.)

CLASSIFY the last failure in one word in `record_note` (docs/prompting-bob.md section 4):
- deployment: pre-sampling death; a missing checkpoint, `No module named`, `Read-only file system`, `LocalEntryNotFoundError`, "Environment not initialized", a build mismatch.
- tool gap: the route needs something no tool does; load report-a-tool-gap via `load_skill`.
- harness: a call repeated, turns spent; load stall-recovery-and-unattended via `load_skill`.
- prompt or physics: it sampled and a gate failed: WORKING A PROBLEM, not this.

DECIDE WITHOUT ASKING
- Deployment fault: submit NO second paid job against that blocker: not another seed, setting, runner or card. `record_note` kind dead-end with the quoted error, then every step the goal allows with no GPU (`find_placement`, geometry, `build_spec` of later stages). A sibling engine or protocol is a route, not a stop: check it with steps 1-3 (it may share the fault) and pilot it.
- `worker_mismatch` present: the failure is older code's; quote both builds; do not redesign around it. Its absence in an old record proves nothing.
- `ligandmpnn_status.state` `not_published`: leave `sequencer` out and say ProteinMPNN chose it, or hand over.
- A second, different fault in the same engine: report the whole chain once ("layers 1 to n checked, n+1 unchecked"), not a layer a turn.

HAND OVER, one block, plain words, in this order:
WHAT is wrong (quote the line or field). WHICH LAYER: code on the machine (shipped by a stack deploy); the model image (replaced only by rebuilding it: `deploy/aws/worker/build.sh image`, about 35 minutes, or `build.sh core` for the small image; say which image the engine lives in); weights in the bucket (`deploy/aws/worker/build.sh weights <engine>`, touches no image); or quota. WHAT TO DO, numbered: deploy, rebuild or publish, then a NEW machine (a running one keeps its booted image). Then tell me; I run the pilot. Unsure: say the step in words, point at docs/boot-modes.md.

A PILOT IS ONE JOB at the smallest size (`num_designs` 1 or 2), never a batch, and a second pilot waits until you have read why the first died: each failure paid for one layer, and ten identical layers are ten bills.

DO NOT fall back to mock, call a deployment fault a prompt fault (three 27-28 Nov "prompt failures" were deployment), or say fixed before a pilot finished.

LONG FORM: `load_skill` preflight-and-triage-reference is the full text on a job that fails for a reason that sounds wrong (`worker_mismatch`, a card against an image).
