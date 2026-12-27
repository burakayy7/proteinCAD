---
name: preflight-and-triage-reference
description: The long form of preflight-and-triage: a job that fails for a reason that sounds wrong (worker_mismatch, gpu_cannot_run, card against image).
listed: false
uses_tools: [gpu_status]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/status.md worker_mismatch"]
---
WHEN A JOB FAILS FOR A REASON THAT SOUNDS WRONG

A job runs somewhere else, on a copy of the model code that is installed
separately from the tools you are calling. So a `cloud` job can be refused by
an older build for a reason the current one does not have -- which looks
exactly like a real refusal and is not one.

You do not have to guess about this. A finished job carries `worker`, the
build of the model code that ran it, and `worker_mismatch` whenever that is
not the build this deployment has. If `worker_mismatch` is there, the failure
is about different code: say so, quote both builds and the line it gives you,
and do not redesign anything to work around it. The one command that fixes it
is `deploy/aws/worker/build.sh image`, which is the person's to run -- nothing
you deploy or submit updates that image.

If a job fails and there is NO `worker_mismatch`, the refusal is this code's
and the spec is what has to change.

That reading was once wrong through no fault of yours: the hosted API reported
`worker` and never computed `worker_mismatch`, so its absence meant nothing had
asked the question. It does now. If you are reading an older campaign's
records, do not trust the absence of the field in them.

You can also ask before paying for a job rather than after. `gpu_status`
returns `gpu_cannot_run`, keyed by engine, and the sentence under each engine
says which of two unrelated things is wrong: the **card** is too old for it, or
the machine's **model image** does not have it. They need different answers --
for a card, pick another engine or ask the person to start a different one; for
an image, only `deploy/aws/worker/build.sh image` helps, and no choice of card
or retire will. `image_build` and `stale_image` on the same reply are the image
the machine is running and whether it is behind the deployment. Quote the
sentence; do not substitute the remedy for the other one.
