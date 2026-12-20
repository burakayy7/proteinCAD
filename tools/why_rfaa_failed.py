#!/usr/bin/env python3
"""Why did the last RFdiffusionAA job fail? Asks AWS, prints the answer.

Three rounds of this have been spent on the same question -- is the image old,
did the rebuild run, or is the failure a real one from current code -- and each
round cost a message to find out. This answers all three from the live account
in one command:

    AWS_PROFILE=proteincad python3 tools/why_rfaa_failed.py

It reads only: ECR image dates, the SSM-pinned image, the last few CodeBuild
results for the image project (and the first failing line of the newest one),
the machine record, and the most recent rfdiffusion_aa job. It changes nothing.
"""
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from proteincad import colab_worker as cw  # noqa: E402

REGION = os.environ.get("AWS_REGION", "us-east-1")


def aws(*argv, soft=False):
    done = subprocess.run(["aws", "--region", REGION, *argv],
                          capture_output=True, text=True)
    if done.returncode != 0:
        if soft:
            return None
        sys.exit("aws " + " ".join(argv[:2]) + " failed:\n" + done.stderr.strip())
    return json.loads(done.stdout) if done.stdout.strip() else None


def head(title):
    print("\n== " + title)


# --- the image, and whether a rebuild has landed -------------------------
head("the model image in ECR")
images = aws("ecr", "describe-images", "--repository-name", "proteincad-model",
             "--query", "reverse(sort_by(imageDetails,&imagePushedAt))[:4]."
                        "{pushed:imagePushedAt,tags:imageTags,digest:imageDigest}")
for image in images or []:
    print("  {pushed}  {tags}".format(**image))
newest = (images or [{}])[0]

pinned = aws("ssm", "get-parameter", "--name", "/proteincad/image",
             "--query", "Parameter.{v:Value,t:LastModifiedDate}", soft=True)
if pinned:
    digest = pinned["v"].split("@")[-1]
    print(f"  pinned: {pinned['t']}  {digest[:19]}…")
    print("  the pinned image IS the newest" if digest == newest.get("digest")
          else "  !! the newest image is NOT the pinned one")

# --- did the rebuild run, and did it work? ------------------------------
head("the last image builds")
ids = aws("codebuild", "list-builds-for-project", "--project-name",
          "proteincad-image", "--query", "ids[:5]") or []
builds = aws("codebuild", "batch-get-builds", "--ids", *ids,
             "--query", "builds[].{s:startTime,r:buildStatus,"
                        "g:logs.groupName,t:logs.streamName}") if ids else []
for build in builds or []:
    print(f"  {build['s']}  {build['r']}")
newest_build = (builds or [None])[0]
if newest_build and newest_build["r"] != "SUCCEEDED":
    print("\n  the newest build failed; its own first complaint was:")
    events = aws("logs", "get-log-events", "--log-group-name", newest_build["g"],
                 "--log-stream-name", newest_build["t"], "--start-from-head",
                 "--limit", "10000", "--query", "events[].message", soft=True) or []
    # The engine setup steps report rather than raise, so the first `!` line
    # is the cause and the gate's ERROR forty lines later is the symptom.
    for line in events:
        text = line.rstrip()
        if "  ! " in text or "No module named" in text or "setup finished with" in text:
            print("   ", text.strip()[:160])

# --- what the running machine says it is --------------------------------
head("the machine record")
table = (aws("cloudformation", "describe-stack-resources", "--stack-name",
             "proteincad", "--query",
             "StackResources[?ResourceType=='AWS::DynamoDB::Table']"
             ".PhysicalResourceId", soft=True) or [None])[0]
if not table:
    print("  could not find the table")
else:
    for fleet, pk in (("gpu", "MACHINE"), ("cpu", "MACHINE#CPU")):
        got = aws("dynamodb", "get-item", "--table-name", table, "--key",
                  json.dumps({"pk": {"S": pk}, "sk": {"S": "STATE"}}),
                  soft=True) or {}
        state = {k: list(v.values())[0] for k, v in (got.get("Item") or {}).items()}
        if not state:
            continue
        print(f"  {fleet}: state={state.get('state')} "
              f"instance={state.get('instance_id')}")
        print(f"      deployment (build) : {state.get('build', '-')}")
        print(f"      image_build        : {state.get('image_build', '(did not say)')}")
        print(f"      image_engines      : {state.get('image_engines', '(did not say)')}")

    # --- and the job itself ---------------------------------------------
    head("the most recent rfdiffusion_aa job")
    # Matched on `mode`, not `engine`: the record carries the protocol and a
    # `spec_key` pointing at S3, and the engine name is only inside that
    # object. `ligand` and `ligand_motif` are RFdiffusionAA's two protocols
    # and nothing else uses them.
    rows = aws("dynamodb", "scan", "--table-name", table,
               "--filter-expression", "sk = :s", "--expression-attribute-values",
               json.dumps({":s": {"S": "JOB"}}), soft=True) or {}
    jobs = []
    for item in rows.get("Items", []):
        flat = {k: list(v.values())[0] for k, v in item.items()}
        if flat.get("mode") in ("ligand", "ligand_motif"):
            jobs.append(flat)
    jobs.sort(key=lambda j: float(j.get("created") or 0), reverse=True)
    if not jobs:
        print("  no ligand or ligand_motif job in the table")
    for job in jobs[:3]:
        when = datetime.datetime.fromtimestamp(
            float(job.get("created") or 0)).strftime("%Y-%m-%d %H:%M")
        print(f"  {when}  {job.get('status')}  mode={job.get('mode')}")
        worker = job.get("worker") or "(did not say)"
        print(f"      worker (model code) : {worker}")
        if worker not in ("(did not say)", cw.code_version()):
            print(f"      !! this ran model code {worker}; the checkout here is "
                  f"{cw.code_version()} -- a different build")
        for field in ("error", "note", "diagnosis"):
            if job.get(field):
                print(f"      {field:19} : {str(job[field])[:300]}")
