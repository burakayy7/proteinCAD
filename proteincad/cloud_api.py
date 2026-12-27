"""The API as it runs on AWS Lambda, in front of a queue.

A second front end for the same app. The local one in api.py owns a job queue,
runs the work in a thread and writes results next to itself on disk; that is
right for one person on one machine and wrong for a website, where the process
answering the browser must not be the process holding a GPU.

So out here the request path stops at "written down and queued":

    POST /design          validate, bill it to the caller, put the spec in S3,
                          the record in DynamoDB and a pointer on SQS, start
                          the GPU box, return the job
    GET  /jobs            the caller's own jobs, newest first
    GET  /jobs/{id}/designs/{i}   a presigned S3 link, good for five minutes
    GET  /gpu             where the box is. Read-only: see below.

Nothing here runs a model, and nothing here can be made to. The worker
(sqs_worker.py) reads the queue from the other side.

WHAT IS SHARED, AND WHY IT MATTERS
----------------------------------
The rules about what a job may ask for are not restated here. validate_spec(),
build_fold_spec() and design_options() are imported from design.py -- the same
functions the local server runs -- so there is exactly one answer to "is this a
legal job", and adding a protocol or a setting cannot leave one front end
accepting what the other rejects.

WHAT IS DELIBERATELY DIFFERENT
------------------------------
Three things are tighter out here than on a laptop, because out here the caller
is not the owner of the machine:

    run.extra     refused. It is a free-form Hydra override, which is the right
                  escape hatch for someone running the model on their own GPU
                  and the wrong one to offer the internet.
    model         forced. The client does not get to name the runner.
    quotas        a global daily cap, a per-user daily cap and a per-user
                  concurrency cap, all of which a fold costs the same as a
                  design -- because it costs the same GPU.

There is no POST /gpu/stop. Locally that is a convenience; shared, a stop
button is a way for one signed-in user to kill somebody else's run. The queue
starts a machine and the idle timer stops it, and GET /machine says what may
be pressed in `controls`, which is what the panel draws from.

POST /machine/start does exist, and it is the one control a person or an agent
has: it names an instance type, and the type decides whether that is a card or
a machine with no card in it. Starting is not stopping -- it cannot end
anybody's run -- and it is charged to the caller's own daily start quota.

CONFIGURATION
-------------
All of it from the environment, set by the CDK stack. Nothing is hardcoded and
nothing here knows an account number.

    PROTEINCAD_TABLE               DynamoDB table
    PROTEINCAD_BUCKET              S3 bucket for specs and results
    PROTEINCAD_QUEUE               SQS queue URL
    PROTEINCAD_INSTANCE            the GPU instance id
    PROTEINCAD_REGION              region for the clients
    PROTEINCAD_MAX_DESIGNS         cap on designs per job          (8)
    PROTEINCAD_OWNER_MAX_DESIGNS   the same, for an owner with no personal caps
                                   (see OWNER_QUOTAS)              (64)
    PROTEINCAD_JOB_TIMEOUT         the worker's wall, which a job
                                   is refused for if it cannot beat (3600)
    PROTEINCAD_MAX_SPEC_BYTES      cap on the structure in a spec  (5 MB)
    PROTEINCAD_DAILY_JOBS          per user, per UTC day           (20)
    PROTEINCAD_CONCURRENT_JOBS     per user, at once               (2)
    PROTEINCAD_GLOBAL_DAILY_JOBS   everyone, per UTC day           (100)
    PROTEINCAD_OWNERS              email addresses, comma separated, that get
                                   the limits above. Everyone else gets the
                                   two below. Empty means there is no guest
                                   tier and everybody gets the limits above.
    PROTEINCAD_OWNER_QUOTAS        `off` lifts the three limits above that are
                                   per person -- jobs a day, jobs at once, machine
                                   starts a day -- for an owner, and only for one.
                                   Anything else, or nothing, keeps them. The two
                                   deployment-wide caps stay for everybody: they
                                   are the bill's ceiling if an agent loops. Has
                                   no effect with no owner list. See `uncapped`.
    PROTEINCAD_GUEST_DAILY_JOBS    per guest, per UTC day          (0)
    PROTEINCAD_GUEST_GLOBAL_DAILY_JOBS  all guests together, per day  (0)
                                   Zero, the default, closes the GPU to
                                   everyone who is not an owner: no job, no
                                   machine start, no model download. See
                                   `guests_closed`.
    PROTEINCAD_LINK_SECONDS        life of a presigned result link (300)

The GPU machine, which exists only while it is working:

    PROTEINCAD_LAUNCH_TEMPLATE     the launch template id
    PROTEINCAD_SUBNETS             comma-separated, one per zone, tried in
                                   order when a zone has no capacity
    PROTEINCAD_INSTANCE_TYPES      comma-separated, the instance types this
                                   deployment may start. The first is what
                                   Start uses when nobody picks one. Every id
                                   must be in GPUS in colab_worker.py, and the
                                   stack's IAM policy is built from the same
                                   list -- offering one it does not allow is a
                                   menu entry that fails at RunInstances.
    PROTEINCAD_MACHINE_STARTS      machine starts per user, per UTC day  (5)
    PROTEINCAD_GLOBAL_DAILY_LAUNCHES  launches by everyone, per day     (20)
    PROTEINCAD_IDLE_MINUTES        idle before it shuts itself down     (20)

And the machine with no card in it, which is optional and absent unless all
three of these are set (see `fleet_ready`):

    PROTEINCAD_CPU_QUEUE           the second SQS queue: the work a machine
                                   with no GPU may take
    PROTEINCAD_CPU_LAUNCH_TEMPLATE its launch template. A separate one,
                                   because the template is what decides the
                                   queue a machine drains and the record it
                                   writes.
    PROTEINCAD_CPU_INSTANCE_TYPES  comma-separated, from CPUS in
                                   colab_worker.py. Empty means this
                                   deployment has no CPU machine at all,
                                   which is what every deployment before this
                                   feature is.

TWO FLEETS, AND WHY THE QUEUES ARE SEPARATE
-------------------------------------------
Stage three (PLACER) needs no GPU: it chooses cuda, mps or cpu for itself and
its weights are in the image. So there are two shapes of machine here, and
`FLEETS` below is the whole of the difference between them.

The queues cannot be shared. One queue and two machines means a job claimed by
a machine that cannot run it -- a c7i taking a design job would boot, claim,
fail and delete the message, which is the most expensive possible way to find
out that it has no card. So each fleet drains its own queue, and the asymmetry
is the trick: a GPU machine can do everything, so it drains **both** queues; a
CPU machine drains only its own. Nothing is stranded by starting the bigger
machine, and nothing is ever claimed by a machine that must fail it.

Which to start is never a guess either. `queue_for` sends a job to the fleet
that must run it, and `fleets_for` says which machines could -- a card first
even for stage three, because PLACER is two minutes of a card against fifty
minutes of eight cores and therefore *cheaper* on the card. The CPU machine
earns its keep in the two cases a cheaper card cannot: there is no card to be
had (G quota spoken for, or three zones with none left), or there is one and it
is busy designing.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from pathlib import Path
import uuid
from datetime import datetime, timedelta, timezone

from . import __version__
from .api import ApiError, Request, Router
from .colab_worker import (BIOEMU_DEFAULT_SAMPLES, BIOEMU_MAX_SAMPLES, PLACER_INLINE_SAMPLES,
                           RPXDOCK_MODELS, RPXDOCK_TABLES,
                           SEQUENCERS, sequencer_of, worker_mismatch)
from .design import (build_fold_spec, build_fold_spec_for_text,
                     build_dock_spec, build_multistate_fold_spec, build_placer_spec,
                     build_placer_spec_for_text, build_predict_spec, dock_options,
                     build_predict_spec_for_entities, build_predict_spec_for_text,
                     count_atoms, design_options,
                     placer_options, predict_options, unfinishable, validate_spec)

# One table per Lambda, so the routes a function serves and the permissions its
# role carries are the same list written twice and checkable against each other.
# A misrouted request fails at the router, not three lines into a call it has no
# permission to make.
API = Router("cloud-api")        # reads, and cancel
SUBMIT = Router("cloud-submit")  # the routes that cost money

ROUTERS = {"api": API, "submit": SUBMIT}

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
OPEN = (QUEUED, RUNNING)

# The machine, which is not a job and has a life of its own.
#
#     gone       there is no instance. The normal state, and the cheap one.
#     launching  RunInstances has been called
#     booting    it exists; the worker has not said anything yet
#     ready      the worker is draining the queue
#     failed     the launch did not work, and why is in the record
GONE = "gone"
LAUNCHING = "launching"
BOOTING = "booting"
READY = "ready"
MACHINE = "MACHINE"
ALIVE = (LAUNCHING, BOOTING, READY)

# ------------------------------------------------------------------- fleets
#
# Two shapes of machine, because one stage does not need a card.
#
#     gpu   g4dn.xlarge, g6.xlarge.  Runs everything.
#     cpu   c7i.2xlarge and friends. Runs stage three (PLACER) and nothing
#           else, because nothing else here works without a GPU.
#
# A fleet is three things that have to agree: a queue its work waits on, a
# record its state is written to, and the instance types it may be. They are
# named here once so that nothing downstream has to know which is which --
# `fleet_of(instance_type)` answers that from the catalogue, so the Start
# button, the agent and the waker all choose a machine by naming a type.
#
# WHY TWO QUEUES AND NOT ONE
#
# One queue and two machines is a job claimed by a machine that cannot run it.
# A CPU machine taking a design job would boot, claim, fail and delete the
# message -- the single most expensive way to discover that a c7i has no card.
# So each fleet drains its own queue, and the asymmetry between them is the
# whole trick: a GPU machine can do everything, so it drains BOTH queues, and
# a CPU machine drains only its own. Nothing is ever stranded by starting the
# bigger machine, and nothing is ever claimed by a machine that must fail it.
GPU_FLEET = "gpu"
CPU_FLEET = "cpu"

FLEETS = {
    # `pk` is the partition key its records live under. The GPU fleet keeps
    # `MACHINE`, unchanged, because records written by machines that are
    # running right now are under it -- and because the boot script and a
    # year of panels name it.
    GPU_FLEET: {"id": GPU_FLEET, "pk": MACHINE, "queue": "QUEUE",
                "template": "LAUNCH_TEMPLATE", "types": "INSTANCE_TYPES",
                "label": "GPU", "noun": "GPU machine",
                # The Service Quotas entry a launch refusal points at. The two
                # fleets are counted against different limits, and sending
                # somebody to the wrong one is a support question that ends in
                # "that number is already 64".
                "quota": "Running On-Demand G and VT instances"},
    CPU_FLEET: {"id": CPU_FLEET, "pk": MACHINE + "#CPU", "queue": "CPU_QUEUE",
                "template": "CPU_LAUNCH_TEMPLATE", "types": "CPU_INSTANCE_TYPES",
                "label": "CPU", "noun": "CPU machine",
                "quota": "Running On-Demand Standard instances"},
}


def fleet(name: str = GPU_FLEET) -> dict:
    """One fleet's wiring, by name. An unknown name is a bug here, not input:
    every caller passes a constant or the answer from `fleet_of`."""
    try:
        return FLEETS[name]
    except KeyError:
        raise ValueError(f"there is no {name!r} fleet; this build has "
                         f"{', '.join(FLEETS)}") from None


def fleet_of(instance_type: str) -> str:
    """Which fleet an instance type belongs to.

    From the catalogue, not from a second list: a type with no card in it is a
    CPU machine and everything else is a GPU one. This is what lets Start take
    an instance type and nothing else -- naming a c7i *is* asking for a CPU
    machine, so there is no second button, no mode and nothing to keep in step.
    """
    from .colab_worker import CPUS_BY_ID

    return CPU_FLEET if str(instance_type or "").strip() in CPUS_BY_ID else GPU_FLEET

# A model is absent, asked for, arriving, or here.
ABSENT = "absent"
WANTED = "wanted"
DOWNLOADING = "downloading"

# How long a machine record may go unheard from before anybody may assume the
# instance is gone. The worker beats every thirty seconds, so two minutes is
# four missed beats -- long enough not to trip on a slow one, short enough that
# a browser window left open does not sit there believing in a machine that
# terminated twenty minutes ago.
MACHINE_STALE = 120

# A launch that never reports in. It used to have to cover a whole boot in one
# go, because nothing on the machine touched the record between RunInstances
# and the worker's first heartbeat -- so ten minutes, and a boot that died was
# ten minutes of the panel insisting it was still coming.
#
# The boot now beats every twenty seconds for its whole length, so this is
# twelve missed beats rather than a guess at how long a boot takes, and a
# machine that goes away mid-boot is noticed in about four minutes.
LAUNCH_STALE = 240

# What AWS says when a zone has no room. Neither is a reason to give up, and
# neither is a reason to ask for a different instance type.
NO_CAPACITY = ("InsufficientInstanceCapacity", "Unsupported",
               "InsufficientHostCapacity", "InsufficientReservedInstanceCapacity")

# A limit on this account rather than a shortage at AWS, and the difference is
# the whole point of telling them apart: capacity clears on its own in a few
# minutes, a quota never clears until somebody asks for more. Reported as the
# same "try again shortly" they would otherwise be, it is an instruction to
# retry forever.
QUOTA_EXCEEDED = ("VcpuLimitExceeded", "InstanceLimitExceeded",
                  "MaxSpotInstanceCountExceeded")


# ------------------------------------------------------------------ settings


def setting(name: str, default: str = "") -> str:
    value = os.environ.get("PROTEINCAD_" + name)
    return default if value is None or value == "" else value


def number(name: str, default: int) -> int:
    try:
        return int(float(setting(name, str(default))))
    except (TypeError, ValueError):
        return default


def now() -> float:
    """Wall clock, in one place so tests can move it."""
    return time.time()


def today() -> str:
    """The quota day. UTC, so it does not depend on where the caller is."""
    return datetime.fromtimestamp(now(), timezone.utc).strftime("%Y-%m-%d")


def resets_in() -> str:
    """How long until the daily counters roll over, in words."""
    moment = datetime.fromtimestamp(now(), timezone.utc)
    midnight = (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    minutes = max(1, int((midnight - moment).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} minutes"
    return f"{minutes // 60} hours"


# ------------------------------------------------------------------- clients
#
# Made once per process and cached, because a Lambda container serves many
# requests and building a boto3 client costs more than the request does.
# `make_client` is the only place boto3 is named, which is what lets the checks
# in tools/check_cloud.py run this module with no AWS and no boto3 installed.

_CLIENTS: dict = {}


def make_client(service: str):  # pragma: no cover - replaced in tests
    import boto3

    region = setting("REGION")
    return boto3.client(service, region_name=region or None)


def client(service: str):
    if service not in _CLIENTS:
        _CLIENTS[service] = make_client(service)
    return _CLIENTS[service]


def set_client(service: str, stand_in) -> None:
    """Used by the checks, and by nothing else."""
    _CLIENTS[service] = stand_in


def reset_clients() -> None:
    _CLIENTS.clear()


# ------------------------------------------------------------------ dynamodb
#
# The low-level client rather than the resource API: the wire format is visible,
# there are no Decimals to unpick, and a stand-in for the checks is a dictionary
# with four methods rather than a reimplementation of boto3's resource layer.


def _av(value):
    """A Python value as a DynamoDB attribute value."""
    if isinstance(value, bool):
        return {"BOOL": value}
    if value is None:
        return {"NULL": True}
    if isinstance(value, (int, float)):
        return {"N": repr(value) if isinstance(value, float) else str(value)}
    if isinstance(value, str):
        # DynamoDB refuses an empty string in a key and used to refuse one
        # anywhere; storing them as NULL keeps `error: ""` from being a special
        # case at every call site.
        return {"NULL": True} if value == "" else {"S": value}
    if isinstance(value, (list, tuple)):
        return {"L": [_av(item) for item in value]}
    if isinstance(value, dict):
        return {"M": {str(k): _av(v) for k, v in value.items()}}
    return {"S": str(value)}


def _plain(attribute):
    """The inverse of _av, for one attribute."""
    if "S" in attribute:
        return attribute["S"]
    if "N" in attribute:
        text = attribute["N"]
        return float(text) if ("." in text or "e" in text.lower()) else int(text)
    if "BOOL" in attribute:
        return attribute["BOOL"]
    if "NULL" in attribute:
        return ""
    if "L" in attribute:
        return [_plain(item) for item in attribute["L"]]
    if "M" in attribute:
        return {key: _plain(value) for key, value in attribute["M"].items()}
    return None


def item_to_dict(item: dict) -> dict:
    return {key: _plain(value) for key, value in (item or {}).items()}


def dict_to_item(payload: dict) -> dict:
    return {key: _av(value) for key, value in payload.items()}


def set_fields(**fields) -> dict:
    """The UpdateItem arguments that set each field, with every name escaped.

    DynamoDB reserves about five hundred and seventy words, and `status`,
    `error`, `source`, `target`, `total` and `name` are all on the list. Every
    name goes through a placeholder rather than the ones that happen to be
    reserved today: one rule is easier to keep than a lookup, and the failure it
    prevents -- ValidationException, at runtime, on the one field nobody
    thought about -- reads as a bug in the job rather than in the query.
    """
    names, values, parts = {}, {}, []
    for index, key in enumerate(sorted(fields)):
        names["#n%d" % index] = key
        values[":v%d" % index] = _av(fields[key])
        parts.append("#n%d = :v%d" % (index, index))
    return {
        "UpdateExpression": "SET " + ", ".join(parts),
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


def job_key(job_id: str) -> dict:
    return {"pk": {"S": "JOB#" + job_id}, "sk": {"S": "JOB"}}


def _is_conditional(error: Exception) -> bool:
    """Did DynamoDB refuse this because the condition did not hold?

    Matched on the name rather than the class because botocore builds these
    exception types at runtime, and importing botocore here would undo the point
    of make_client being the only place boto3 is named.
    """
    if type(error).__name__ == "ConditionalCheckFailedException":
        return True
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code", "")
        return code == "ConditionalCheckFailedException"
    return False


# -------------------------------------------------------------------- quotas


def _take(pk: str, sk: str, limit: int) -> bool:
    """Claim one slot from a counter. False means it is full.

    One conditional update, so two requests arriving together cannot both see
    the last slot. The counter is created by the same call that increments it.
    """
    if limit <= 0:
        return False
    try:
        client("dynamodb").update_item(
            TableName=setting("TABLE"),
            Key={"pk": {"S": pk}, "sk": {"S": sk}},
            UpdateExpression="ADD jobs :one SET expires = if_not_exists(expires, :ttl)",
            ConditionExpression="attribute_not_exists(jobs) OR jobs < :limit",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":limit": {"N": str(limit)},
                ":ttl": {"N": str(int(now()) + 3 * 86400)},
            },
        )
        return True
    except Exception as error:
        if _is_conditional(error):
            return False
        raise


def _give_back(pk: str, sk: str) -> None:
    """Undo a slot taken for a job that was then refused for another reason.

    Without this the global counter would charge everyone for a request that
    never reached the queue, and a user who typed one bad spec twenty times
    would be out of jobs for the day.
    """
    try:
        client("dynamodb").update_item(
            TableName=setting("TABLE"),
            Key={"pk": {"S": pk}, "sk": {"S": sk}},
            UpdateExpression="ADD jobs :minus",
            ExpressionAttributeValues={":minus": {"N": "-1"}},
        )
    except Exception:
        # A counter one too high is a worse outcome than a traceback in a log,
        # but not by enough to fail a request that was already being refused.
        pass


def open_jobs(user_id: str) -> int:
    return sum(1 for job in user_jobs(user_id, limit=40) if job.get("status") in OPEN)


# ------------------------------------------------------------------ who pays
#
# The GPU bill belongs to whoever deployed this, and the agent made that
# matter: a person clicking Run submits a job every few minutes, and an agent
# submits one whenever its loop decides to. The model costs are the visitor's
# -- they bring their own API key -- but the GPU is not, so the deployment
# owner's allowance and a stranger's allowance should not be the same number.
#
# Two tiers, and the difference is only ever how much they may spend. Nothing
# else in this file branches on it: a guest's job runs the same model, in the
# same container, with the same validation and the same ownership checks.

OWNER = "owner"
GUEST = "guest"


def owners() -> list:
    """The email addresses that get the full allowance. Configuration, always.

    Addresses rather than Cognito subjects because a subject does not exist
    until the account does, so a deployment could not be configured before its
    first sign-in. The address is safe to key on: the pool verifies it (a code
    to the inbox) and makes it unique, so it cannot be claimed by somebody who
    does not hold it.
    """
    return [line.strip().lower() for line in setting("OWNERS", "").split(",") if line.strip()]


def tier_of(request: Request) -> str:
    """Owner or guest, from the verified email on the token.

    Three ways to be a guest, and all three are deliberate:

      * the address is not on the list
      * the token carries no address -- which happens if the client sends an
        access token instead of an id token, since Cognito puts `email` only
        in the latter
      * the address is not verified

    Fails towards `guest`, because the consequence of guessing wrong that way
    is a smaller allowance, and the consequence of guessing the other way is
    somebody else's bill. `quota_used` reports which tier answered, so a
    misconfigured owner list shows up as a number in the panel rather than as
    a mysterious refusal on the third job.
    """
    allowed = owners()
    if not allowed:
        # No owner list means no "everyone else" to be other than, so the
        # tier does not exist and the original single allowance applies.
        return OWNER
    context = request.context or {}
    verified = context.get("email_verified")
    if verified is False or str(verified).lower() == "false":
        return GUEST
    email = str(context.get("email") or "").strip().lower()
    return OWNER if email and email in allowed else GUEST


def guests_closed() -> bool:
    """Is the GPU reserved for the owners?

    True when a guest's daily allowance is zero, which is the default and what
    this deployment ships with. Closed is not a very small quota: a guest who
    is told "you have used your 0 jobs for today, they come back at midnight"
    has been told something false, and will wait for midnight. So it is its own
    answer, a 403 that says nobody is waiting on a reset, and it is given
    *before* anything is counted, queued or started.

    It is the zero that closes it and not a separate switch, so that opening it
    again later -- to a paid tier, say -- is the number the deployment already
    has, and the quota code below it is the code that was already tested.
    Fails shut: an unset or unreadable value is zero.
    """
    return number("GUEST_DAILY_JOBS", 0) <= 0


# What a counter is told its limit is when a tier has none. The counter is still
# kept -- the page shows "12 jobs today" -- so it needs a number, and this one is
# past anything a day can reach.
NO_CAP = 1_000_000_000

# The id the waker starts machines under. Named once because it is the one caller
# of `start_machine` that is not a person, and `uncapped` must never apply to it.
WAKER = "waker"


def uncapped(tier: str) -> bool:
    """Does this caller have no personal cap on jobs, jobs at once or machine starts?

    The owner asked for it: twenty jobs a day and two at a time stopped an agent
    from finishing an experiment, and the discipline that matters is the agent's
    own (see MONEY AND HONESTY in web/agent-instructions.md), not a counter that
    refuses it halfway through a campaign.

    Three things must all be true, and each fails toward the old limits:

      * the deployment says `OWNER_QUOTAS=off` in so many words. Unset, empty,
        `on` or a typo keep the caps, so a bad edit costs an agent a refusal and
        never costs a bill;
      * there is an owner list. With none, everybody is an owner (see `tier_of`),
        and a deployment whose sign-up is open must not turn that into an uncapped
        GPU for strangers;
      * the caller IS an owner: a verified email on that list, which is what
        `tier_of` already insists on.

    What it does not lift: the deployment-wide caps (`GLOBAL_DAILY_JOBS`,
    `GLOBAL_DAILY_LAUNCHES`), which are the ceiling on the bill when something
    loops; the idle timer; and the guest closure. And the waker is not an owner
    -- it is a loop, and a loop is exactly what a cap is for.
    """
    return (tier == OWNER and bool(owners())
            and setting("OWNER_QUOTAS", "on").strip().lower() == "off")


def design_cap(tier: str) -> int:
    """How many designs one job may ask for.

    Eight, for everybody, was the first number this deployment shipped with: a
    guess made while the site was open to anyone who signed up, written down only
    as "bounds the damage" (PUBLIC-DEPLOY.md), with no measurement behind it. At 80
    residues eight designs is about eleven minutes of a one-hour wall, so it was
    cutting a job to a fifth of what the wall allows, and a campaign that wanted
    forty designs paid the model's ~100 s load five times instead of once.

    An owner with no personal caps (`uncapped`) gets `OWNER_MAX_DESIGNS`, a ceiling
    that is only there so a typo cannot ask for 5000. What actually bounds a job is
    time, and `clean_spec` refuses the ones RFdiffusion's measured rate says cannot
    finish. Never lower than the public cap, so a deployment cannot set the owner's
    below a guest's by accident.
    """
    public = number("MAX_DESIGNS", 8)
    if uncapped(tier):
        return max(public, number("OWNER_MAX_DESIGNS", 64))
    return public


# What a person is told. One copy, here, because the page draws whatever this
# says (`quota.notice`): the sentence is not in the JavaScript to drift from the
# rule it describes. It says what still works, because "no" with nothing after
# it reads as a broken site, and what to do instead, because the real answer for
# somebody with a GPU is that this is open source.
CLOSED_NOTICE = (
    "Designing proteins on proteinCAD's own GPUs is not open to the public yet, "
    "so this account cannot start a design, a fold or a machine here. Everything "
    "that runs in your browser still works: viewing and measuring structures, the "
    "unfolding landscape, and the agent with your own OpenAI or Anthropic key "
    "(it just cannot send GPU jobs). To run designs yourself, run proteinCAD on "
    "your own machine against a GPU you pay for -- it is open source: "
    "python3 -m proteincad.")


def refuse_guest(tier: str, what: str = "") -> None:
    """Raise the closed answer if this caller is a guest and guests are shut out.

    Called at the top of every route that can spend, before it reads or writes
    anything. A refusal here costs nothing to undo because nothing was done.
    """
    if tier == GUEST and guests_closed():
        # 403 and not 429: nothing about this comes back at midnight, and the
        # agent's loop treats 429 as "wait", which is the wrong thing to do.
        raise ApiError(
            (f"{what}: " if what else "") + CLOSED_NOTICE
            + " This will not change by trying again.", 403)


def limits_for(tier: str) -> dict:
    """What this tier may spend. The only thing a tier decides."""
    if tier == GUEST:
        return {
            "daily": number("GUEST_DAILY_JOBS", 0),
            "pool": number("GUEST_GLOBAL_DAILY_JOBS", 0),
            "pool_key": ("GUEST", "QUOTA#" + today()),
            "pool_label": "everyone who is a guest here",
        }
    return {"daily": NO_CAP if uncapped(tier) else number("DAILY_JOBS", 20),
            "pool": 0, "pool_key": None, "pool_label": ""}


def check_quota(user_id: str, tier: str = OWNER) -> None:
    """The caps, in the order that costs least to undo.

    The deployment-wide one goes first because it is the one protecting the
    bill, and it applies to everybody -- a guest pool sits *inside* it rather
    than beside it, so the total this deployment can spend in a day is still
    one number. If a later cap refuses, every slot taken is handed straight
    back.
    """
    refuse_guest(tier, "this job was not queued")
    day = today()
    taken = []
    global_key = ("GLOBAL", "QUOTA#" + day)
    user_key = ("USER#" + user_id, "QUOTA#" + day)
    limits = limits_for(tier)

    def unwind():
        for key in reversed(taken):
            _give_back(*key)

    if not _take(global_key[0], global_key[1], number("GLOBAL_DAILY_JOBS", 100)):
        raise ApiError(
            f"proteinCAD has run its {number('GLOBAL_DAILY_JOBS', 100)} jobs for today. "
            f"The limit is for everyone together, and it resets in {resets_in()}.", 429)
    taken.append(global_key)

    # The guest pool. A second, smaller ceiling over everyone who is not an
    # owner, so one enthusiastic afternoon by strangers cannot spend the whole
    # day's budget before the person paying for it has run anything.
    if limits["pool_key"] is not None:
        if not _take(limits["pool_key"][0], limits["pool_key"][1], limits["pool"]):
            unwind()
            raise ApiError(
                f"proteinCAD has run its {limits['pool']} guest jobs for today. That "
                f"limit is shared by {limits['pool_label']}, and it resets in "
                f"{resets_in()}. If you need more than this, run proteinCAD on your own "
                "machine against your own GPU -- the whole thing is open source.", 429)
        taken.append(limits["pool_key"])

    if not _take(user_key[0], user_key[1], limits["daily"]):
        unwind()
        raise ApiError(
            f"you have used your {limits['daily']} jobs for today. "
            f"They come back in {resets_in()}.", 429)
    taken.append(user_key)

    # Counted rather than held in a counter: a worker that dies mid-job would
    # never hand a held slot back, and the user would be locked out until
    # somebody noticed. Counting self-heals. Two requests in the same instant
    # can both pass this, which the daily caps then bound.
    if uncapped(tier):
        return
    running = open_jobs(user_id)
    allowed = number("CONCURRENT_JOBS", 2)
    if running >= allowed:
        unwind()
        raise ApiError(
            f"you already have {running} jobs running or queued, which is the limit. "
            "Wait for one to finish, or cancel it.", 429)


def start_counters(user_id: str, of: str = GPU_FLEET) -> tuple:
    """Where one fleet's starts are counted: everyone's, then this user's.

    A counter each, rather than one pair for both fleets. The two machines
    cost an order of magnitude apart and are started for different reasons --
    a card to design with, a cardless box to score sites on when no card is
    free -- so a day of scoring must not be able to use up somebody's right
    to start a GPU. The numbers are the same for both (MACHINE_STARTS,
    GLOBAL_DAILY_LAUNCHES); the tallies are not.

    Returned together, and from one function, because `take` and `refund` have
    to agree about them down to the string: a refund that misses by a
    character leaves a start charged for a machine that never existed.
    """
    day = today()
    return ((fleet(of)["pk"], "LAUNCHES#" + day),
            # The GPU fleet keeps the plain key, so a day's tally survives
            # this change rather than quietly handing everybody five more.
            ("USER#" + user_id,
             ("STARTS#" if of == GPU_FLEET else f"STARTS#{of}#") + day))


def take_start_quota(user_id: str, of: str = GPU_FLEET, capped: bool = True) -> bool:
    """Charge one machine start. Global first, so a refusal costs least to undo.

    Starting a machine is not free even when it runs nothing: the idle timeout
    bounds it, but twenty idle minutes is still eleven cents on top of the boot
    it just paid for, and somebody who can press a button fifty times can spend
    real money without designing anything. These are the cap on that.
    """
    everyone, mine = start_counters(user_id, of)
    noun = fleet(of)["noun"]
    if not _take(*everyone, number("GLOBAL_DAILY_LAUNCHES", 20)):
        raise ApiError(
            f"proteinCAD has started its {number('GLOBAL_DAILY_LAUNCHES', 20)} "
            f"{noun}s for today. The limit is for everyone together, and it resets in "
            f"{resets_in()}.", 429)
    # `capped=False` is an owner who has no personal cap. The tally is still
    # kept, and the deployment-wide one above still applies.
    if not _take(*mine, number("MACHINE_STARTS", 5) if capped else NO_CAP):
        _give_back(*everyone)
        return False
    return True


def refund_start(user_id: str, of: str = GPU_FLEET) -> None:
    """A launch that did not produce a machine did not cost one."""
    everyone, mine = start_counters(user_id, of)
    _give_back(*everyone)
    _give_back(*mine)


def quota_used(user_id: str, tier: str = OWNER) -> dict:
    """What the panel shows beside the Run button.

    Reports the tier by name as well as the numbers. That is not decoration:
    the way an owner tier goes wrong is silently -- a typo in the owner list,
    or a client that sends an access token instead of an id token, and the
    person paying for the deployment is quietly treated as a guest. A word on
    screen turns that into something noticed on the first job instead of
    puzzled over on the third.
    """
    table = setting("TABLE")
    day = today()
    limits = limits_for(tier)

    def count(pk, sk):
        try:
            got = client("dynamodb").get_item(
                TableName=table, Key={"pk": {"S": pk}, "sk": {"S": sk}})
        except Exception:
            return 0
        return int(item_to_dict(got.get("Item") or {}).get("jobs") or 0)

    free = uncapped(tier)
    out = {
        "used": count("USER#" + user_id, "QUOTA#" + day),
        # None, not a big number: a page that did arithmetic on a billion would
        # draw "999999988 jobs left". `unlimited` is the word the page reads.
        "daily": None if free else limits["daily"],
        "concurrent": None if free else number("CONCURRENT_JOBS", 2),
        "starts_used": count("USER#" + user_id, "STARTS#" + day),
        "starts": None if free else number("MACHINE_STARTS", 5),
        "unlimited": free,
        "resets_in": resets_in(),
        "tier": tier,
        # Only when there is something to be other than. A deployment with no
        # owner list has one allowance and saying "owner" about it would imply
        # a distinction that does not exist here.
        "tiered": bool(owners()),
    }
    if limits["pool_key"] is not None:
        out["pool_used"] = count(*limits["pool_key"])
        out["pool"] = limits["pool"]
    # Said in the payload so the page can disable Run and say why, instead of
    # offering a button that is certain to be refused. The refusal above is the
    # rule; this is only the page being told what the rule is.
    closed = tier == GUEST and guests_closed()
    out["closed"] = closed
    if closed:
        out["notice"] = CLOSED_NOTICE
    return out


# ------------------------------------------------------------- what a job is


def job_item(job_id: str, user_id: str, spec: dict, spec_key: str) -> dict:
    target = spec.get("target") or {}
    return {
        "pk": "JOB#" + job_id,
        "sk": "JOB",
        "job_id": job_id,
        "user_id": user_id,
        "created": now(),
        # Only on the item so the by_user index has something to sort on. The
        # index projects these and nothing else, which keeps a listing cheap.
        "status": QUEUED,
        "kind": spec.get("kind") or "binder",
        "mode": spec.get("mode") or ("fold" if spec.get("kind") == "fold" else "binder"),
        "model": spec.get("model") or "ec2",
        "total": int((spec.get("run") or {}).get("numDesigns", 1) or 1),
        "progress": 0,
        "stage": "",
        "command": "",
        "error": "",
        "cancel": False,
        "spec_key": spec_key,
        "target": target.get("name") or "",
        "hotspots": target.get("hotspots") or [],
        # What this job will score while it designs, if anything. On the item
        # rather than only in the spec because every reader of a job here reads
        # the item; fetching the spec from the bucket to find out what a number
        # is about would be a second request per job in a list.
        "scoring": spec.get("score") or {},
        "source": spec.get("source") or "",
        "designs": [],
        "expires": int(now()) + 30 * 86400,
    }


def job_to_dict(item: dict) -> dict:
    """Exactly the shape web/src/app.js already reads.

    Same keys as jobs.Job.to_dict(), so the viewer cannot tell which back end
    answered and does not have to.
    """
    created = float(item.get("created") or 0)
    started = float(item.get("started") or 0) or None
    finished = float(item.get("finished") or 0) or None
    mismatch = worker_mismatch(item.get("worker", ""),
                               finished=item.get("status") in ("done", "failed"),
                               runner="cloud")
    return {
        "id": item.get("job_id", ""),
        "status": item.get("status", ""),
        "model": item.get("model", ""),
        "kind": item.get("kind", ""),
        "mode": item.get("mode", ""),
        "source": item.get("source") or None,
        "progress": int(item.get("progress") or 0),
        "stage": item.get("stage", ""),
        "command": item.get("command", ""),
        "total": int(item.get("total") or 1),
        "error": item.get("error", ""),
        # Which copy of the model code the GPU actually ran. The container
        # image is built by a separate step from the one that deploys this
        # Lambda, so it can be older than the code that submitted the job --
        # and without this there is no way to find that out from here.
        "worker": item.get("worker", ""),
        # And whether that copy is this one. The local server has said this
        # since the campaign it was written for; this side did not, which made
        # the field's absence here a statement it was never computing -- see
        # colab_worker.worker_mismatch. Only when they differ, so a reader
        # meets it exactly when there is something to meet.
        **({"worker_mismatch": mismatch} if mismatch else {}),
        "created": created,
        "elapsed": round((finished or now()) - (started or created), 1),
        "target": item.get("target", ""),
        "hotspots": item.get("hotspots") or [],
        **({"scoring": item["scoring"]} if item.get("scoring") else {}),
        "designs": [
            # `key` is where it is in the bucket, which is this side's business.
            {"name": d.get("name", ""), "metrics": d.get("metrics") or {},
             "atoms": int(d.get("atoms") or 0)}
            for d in (item.get("designs") or [])
        ],
    }


def get_job(job_id: str) -> dict:
    got = client("dynamodb").get_item(TableName=setting("TABLE"), Key=job_key(job_id))
    return item_to_dict(got.get("Item") or {})


def user_jobs(user_id: str, limit: int = 40) -> list:
    answer = client("dynamodb").query(
        TableName=setting("TABLE"),
        IndexName="by_user",
        KeyConditionExpression="user_id = :u",
        ExpressionAttributeValues={":u": {"S": user_id}},
        ScanIndexForward=False,
        Limit=limit,
    )
    return [item_to_dict(item) for item in answer.get("Items", [])]


def owned(job_id: str, user_id: str) -> dict:
    """The job, if it is the caller's.

    Somebody else's job id answers "no job" rather than "not yours": the second
    confirms the id exists, and job ids are the only thing here worth guessing.
    """
    job = get_job(job_id)
    if not job or job.get("user_id") != user_id:
        raise ApiError(f"no job {job_id}", 404)
    return job


# ------------------------------------------------------- checking what came in


PDB_MARKERS = ("ATOM  ", "HETATM", "HEADER", "MODEL ", "CRYST1", "TITLE ")


def looks_like_structure(text: str) -> bool:
    """Is this a .pdb or .cif file, rather than something else entirely?

    The same question the file picker asks with `accept=".pdb,.cif"`, asked
    again here because a request does not have to come from the file picker.
    Only the head is examined: these can be megabytes, and a format is decided
    in the first few lines or not at all.
    """
    head = text[:4096]
    if any(marker in head for marker in PDB_MARKERS):
        return True
    # mmCIF: a data block, and the loop that holds coordinates.
    return "data_" in head and ("_atom_site" in text[:200_000] or "_entry" in head)


def check_structure(text: str, what: str) -> None:
    limit = number("MAX_SPEC_BYTES", 5 * 1024 * 1024)
    if len(text) > limit:
        raise ApiError(
            f"{what} is {len(text) // 1024} kB, over the {limit // (1024 * 1024)} MB limit. "
            "Reduce the crop radius, or pick fewer design sites.", 413)
    if not looks_like_structure(text):
        raise ApiError(
            f"{what} does not look like a PDB or mmCIF structure. proteinCAD reads "
            ".pdb, .ent, .cif and .mmcif files.", 400)
    if count_atoms(text) == 0:
        raise ApiError(f"{what} contains no ATOM or HETATM records.", 400)


def clean_spec(spec, tier: str = GUEST) -> dict:
    """Everything the hosted API checks before design.py's own validator runs.

    `tier` only decides how many designs one job may ask for (`design_cap`), and it
    defaults to the smaller allowance: a caller that forgets to say who is asking
    gets the old cap, never a larger one.

    Ordered so the message names the first real problem: a wrong sort of file
    is a better answer than a complaint about its atom count.
    """
    if not isinstance(spec, dict):
        raise ApiError("the job must be an object", 400)

    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    if target.get("pdb"):
        check_structure(str(target["pdb"]), "the target structure")
    # Stage three carries one structure under `subject` rather than a target
    # and a binder, so it needs naming here: without this the size and
    # file-type checks every other job gets would not run on a placer job at
    # all, and a 5 MB paste would reach the queue.
    subject = spec.get("subject") if isinstance(spec.get("subject"), dict) else {}
    if subject.get("pdb"):
        check_structure(str(subject["pdb"]), "the structure to score")
    reference = spec.get("reference") if isinstance(spec.get("reference"), dict) else {}
    if reference.get("pdb"):
        check_structure(str(reference["pdb"]), "the structure to compare with")
    # A Boltz-2 template is a whole structure the job carries, so it gets the
    # same file-type and size check as every other structure that comes in here.
    for position, template in enumerate(spec.get("templates") or [], start=1):
        if isinstance(template, dict) and template.get("pdb"):
            check_structure(str(template["pdb"]), f"template {position}")

    for position, part in enumerate(spec.get("bodies") or [], start=1):
        if isinstance(part, dict) and part.get("pdb"):
            check_structure(str(part["pdb"]), f"component {position}")

    run = spec.get("run")
    if run is not None and not isinstance(run, dict):
        raise ApiError("spec.run must be an object", 400)
    if isinstance(run, dict) and run.get("extra"):
        # Free-form Hydra overrides. They are the right escape hatch for
        # somebody running the model on their own GPU and the wrong one to hand
        # the internet: every other setting is checked against the catalogue,
        # and this one by definition is not.
        raise ApiError(
            "extra RFdiffusion overrides are not accepted by the hosted API. Every setting "
            "in the panel is available; the free-form box only works when you are running "
            "proteinCAD against your own GPU.", 400)

    try:
        spec = validate_spec(spec)
    except ValueError as error:
        raise ApiError(str(error), 400) from error

    # Decided here, never by the caller. Out here there is one runner.
    spec["model"] = "ec2"
    cap = design_cap(tier)
    spec.setdefault("run", {})["numDesigns"] = max(
        1, min(int(spec["run"].get("numDesigns", 1) or 1), cap))
    # The wall. With the count no longer a stand-in for time, say so before a card is
    # started for a job the worker will stop an hour later and return nothing from.
    # Free, and the same answer `/design/validate` gives, so a dry run finds it.
    why = unfinishable(spec, number("JOB_TIMEOUT", 3600))
    if why:
        raise ApiError(why, 400)
    # Stage three's work is its sample count, not its result count, so
    # MAX_DESIGNS above does not bound it: it caps `keep`, which is how many
    # models come back. A capped sample count is what bounds the GPU time, and
    # it is a separate setting because the two numbers mean different things.
    #
    # `numDesigns` is kept equal to `keep` by `placer_run`, and the cap above
    # may just have lowered one of them -- so they are squared up here rather
    # than left to disagree, which would show up as a progress bar that never
    # reaches its total.
    # Stage three inside stage two: the samples are per design, so the work is
    # the product of the two. Bounded by the same total a standalone score is
    # allowed -- one fold job may not spend more GPU on scoring than one score
    # job may -- which means asking for more designs lowers the samples each
    # one gets rather than multiplying the bill.
    if (spec.get("kind") or "binder") == "fold" and isinstance(spec.get("score"), dict):
        total = number("MAX_PLACER_SAMPLES", 200)
        count = max(1, int(spec["run"].get("numDesigns", 1) or 1))
        spec["score"]["samples"] = max(
            1, min(int(spec["score"].get("samples") or PLACER_INLINE_SAMPLES),
                   max(1, total // count)))
    # The two that need the core image, refused here rather than after a card
    # has been started to find out.
    why = predictor_missing() if (
        (spec.get("kind") or "binder") == "predict"
        or ((spec.get("kind") or "binder") == "fold"
            and (spec.get("run") or {}).get("folder") == "boltz1")) else ""
    if why:
        raise ApiError(why, 409)
    if ((spec.get("kind") or "binder") == "fold" and spec.get("score")
            and (spec.get("run") or {}).get("folder") == "boltz1"):
        raise ApiError(
            "a job cannot check folds with Boltz-1 and score sites with PLACER at once here: "
            "they are in different images. Leave `folder` out to use ESMFold for this one, or "
            "score the site of the design you keep afterwards.", 400)
    # Only when it is *named*. `auto` is settled on the machine, which knows what
    # it has published and what its image holds; refusing it here would turn a job
    # that falls back to ProteinMPNN into one that is not accepted.
    if (spec.get("kind") or "binder") == "fold" and sequencer_of(spec) == "ligandmpnn":
        why = ligandmpnn_missing()
        if why:
            raise ApiError(why, 409)
    # DynamicMPNN is refused here WITHOUT asking the machine, because the answer
    # does not depend on which machine: no image this deployment can build
    # carries an environment that could load it, so there is nothing a newer
    # machine or a weights publish would change. Said up front rather than left
    # to the worker, which would be a queue slot and a boot wait for a sentence
    # that was knowable before either. `auto` is never DynamicMPNN, so a job
    # that did not name it is untouched.
    if (spec.get("kind") or "binder") == "fold" and sequencer_of(spec) == "dynamicmpnn":
        raise ApiError(DYNAMICMPNN_IMAGE_WHY, 409)
    if (spec.get("kind") or "binder") == "dock":
        table = spec["run"]["table"]
        if table not in RPXDOCK_MODELS:
            raise ApiError(
                f"the {table} table needs about "
                f"{RPXDOCK_TABLES[table]['memory'] // 1_000_000_000} GB of memory and no machine "
                f"here has it. {' and '.join(RPXDOCK_MODELS)} are the ones that run here; both "
                "score helices only.", 400)
        why = dock_missing()
        if why:
            raise ApiError(why, 409)
        # `keep` and `numDesigns` are one number, and the cap above may have
        # lowered one of them.
        spec["run"]["keep"] = spec["run"]["numDesigns"]
        spec["run"]["beam"] = min(int(spec["run"]["beam"]), number("MAX_DOCK_BEAM", 300_000))
    if (spec.get("kind") or "binder") == "placer":
        samples = number("MAX_PLACER_SAMPLES", 200)
        spec["run"]["samples"] = max(
            1, min(int(spec["run"].get("samples", 1) or 1), samples))
        spec["run"]["keep"] = min(spec["run"]["numDesigns"], spec["run"]["samples"])
        spec["run"]["numDesigns"] = spec["run"]["keep"]
    if (spec.get("kind") or "binder") == "ensemble":
        # Refused here rather than after a card has been started to find out.
        # Asked of the CATALOGUE, not of a named type: if no machine this
        # deployment can start clears the gate, nothing will, and the reason is
        # the same whichever one would have been picked. A deployment that adds
        # a bigger type to GPUS passes this with no change here.
        from .colab_worker import GPUS, bioemu_machine_problem
        sampler = (spec.get("run") or {}).get("sampler")
        why = [bioemu_machine_problem(gpu["id"], sampler) for gpu in GPUS]
        if all(why):
            raise ApiError(
                why[0] + " No machine this deployment can start clears that, so the job was not "
                "accepted and nothing was charged for it.", 409)
        # One ensemble is one result, whatever it is made of: the sample count
        # is the work, so it is capped on its own rather than by MAX_DESIGNS.
        spec["run"]["numDesigns"] = 1
        spec["run"]["numSamples"] = max(
            2, min(int(spec["run"].get("numSamples") or BIOEMU_DEFAULT_SAMPLES),
                   number("MAX_BIOEMU_SAMPLES", BIOEMU_MAX_SAMPLES)))
    return spec


# --------------------------------------------------------------- the s3 parts


def put_object(key: str, body: bytes, content_type: str = "application/json") -> None:
    client("s3").put_object(
        Bucket=setting("BUCKET"), Key=key, Body=body, ContentType=content_type)


def get_object(key: str) -> bytes:
    answer = client("s3").get_object(Bucket=setting("BUCKET"), Key=key)
    body = answer["Body"]
    return body.read() if hasattr(body, "read") else body


def presign(key: str) -> str:
    return client("s3").generate_presigned_url(
        "get_object",
        Params={"Bucket": setting("BUCKET"), "Key": key},
        ExpiresIn=number("LINK_SECONDS", 300),
    )


# -------------------------------------------------------------------- queuing


def wake_machine(user_id: str, spec: dict | None = None, tier: str = OWNER) -> None:
    """Make sure something will pick this job up. Never fatal.

    Sending a design works without having pressed any button: if there is no
    machine, submitting starts one, and the worker fetches whatever the job
    needs. The buttons exist to let somebody do that deliberately and watch it
    happen, not because the app cannot do it for them.

    The machine it starts is one that can run *this* job. A Proteina job that
    woke a Turing card would boot for four minutes and then refuse, which is
    the most expensive possible way to find out -- so the spec chooses the
    hardware here, the same way the Start button lets a person choose it.

    A job that needs no card has two machines that could run it, and they are
    tried in the order `fleets_for` gives: a card first, because PLACER is two
    minutes of a card against fifty of eight cores and therefore cheaper on
    the card even at twice the hourly rate, and the cardless machine second,
    when there is no card to be had. Which is the case this exists for -- an
    account whose G quota is spoken for, or three zones with nothing left --
    and before the CPU fleet there was no second answer to it.

    A launch that fails on every fleet leaves the job queued rather than
    losing it. The five-minute rule finds a queue with something in it and no
    machine, and tries again -- and `remember_wanted_gpu` is how it knows what
    to start, since the queue tells it how many jobs are waiting and nothing
    about them.
    """
    if not setting("LAUNCH_TEMPLATE"):
        return
    wanted = fleets_for(spec)
    lane = lane_for(spec)

    # Every fleet is asked before anything is started, and that order is
    # load-bearing. A stage-three job prefers a card *to start*, because a
    # card is quicker and cheaper for it -- but a cardless machine that is
    # already running and already watching this lane is quicker and cheaper
    # still, since it costs nothing more. Starting the preferred fleet
    # without looking at the other one first is a second machine billing
    # beside an idle one that was about to do the work.
    standing = {}
    for one in wanted:
        try:
            standing[one] = read_machine(one)["state"]
        except Exception as error:
            print(f"[cloud] could not read the {one} machine: {error}", flush=True)
            standing[one] = {}
        if live(standing[one]) and takes_work(one, standing[one], lane):
            return

    for index, one in enumerate(wanted):
        if live(standing[one]):
            # Up, and not watching this lane -- a card that booted before this
            # deployment had a second one. That fleet is no use for this job
            # *and* cannot be started into, because one machine per fleet is
            # the rule. Move on rather than calling a start that would return
            # the machine already there and leave the job on a queue nothing
            # is reading.
            print(f"[cloud] the {one} machine that is up does not drain the "
                  f"{lane} lane; trying another fleet", flush=True)
            continue

        kind = gpu_for_spec(spec) if one == GPU_FLEET else default_for(one)
        try:
            start_machine(user_id, kind, tier)
            return
        except ApiError as error:
            remember_wanted_gpu(kind, one)
            # Out of capacity, or out of starts. Both are worth the log and
            # neither is worth failing a job that is safely on the queue.
            print(f"[cloud] job queued but no {one} machine started: {error}",
                  flush=True)
        except Exception as error:
            remember_wanted_gpu(kind, one)
            print(f"[cloud] could not start a {one} machine: "
                  f"{type(error).__name__}: {error}", flush=True)
        if index + 1 < len(wanted):
            print(f"[cloud] trying the {wanted[index + 1]} fleet instead", flush=True)


# How long a note about what the queue is waiting for is worth believing. Long
# enough to cover a quota that frees up or a zone that refills -- the waker
# runs every five minutes -- and short enough that a job cancelled an hour ago
# cannot still be choosing hardware.
WANTED_GPU_SECONDS = 1800


def remember_wanted_gpu(kind: str, of: str = GPU_FLEET) -> None:
    """Leave a note saying what the queue is waiting for.

    Written only when a start failed, read only by the waker. The queue tells
    the waker how many messages are waiting and nothing about what is in them,
    and reading the jobs themselves would be a table scan on a table with no
    index for it -- so the submit path, which has the spec in its hand, writes
    down what it could not start.

    Keeps the more capable of the two when something is already noted: one
    machine is about to be started and two jobs are waiting for it, so the
    card that can run both is the only choice that strands neither.
    """
    if not kind:
        return
    try:
        state = read_machine(of)["state"]
        if now() - float(state.get("wanted_gpu_at") or 0) < WANTED_GPU_SECONDS:
            kind = more_capable(kind, str(state.get("wanted_gpu") or ""))
        client("dynamodb").update_item(
            TableName=setting("TABLE"), Key=machine_key(of=of),
            **set_fields(wanted_gpu=kind, wanted_gpu_at=now()))
    except Exception as error:
        # A hint, not a mechanism. Losing it means the waker starts the
        # default, which is what it did before this existed.
        print(f"[cloud] could not note the GPU the queue wants: {error}", flush=True)


def wanted_gpu(of: str = GPU_FLEET) -> str:
    """What this fleet's queue was last known to be waiting for, if recently."""
    try:
        state = read_machine(of)["state"]
    except Exception:
        return ""
    if now() - float(state.get("wanted_gpu_at") or 0) > WANTED_GPU_SECONDS:
        return ""
    name = str(state.get("wanted_gpu") or "")
    return name if name in offered(of) else ""


def queue(spec: dict, user_id: str, tier: str = OWNER) -> dict:
    """Bill it, write it down, then queue it -- in that order.

    The order is the whole of the crash safety here. The worker only ever sees
    a job through the queue message, so the spec and the record are both in
    place before the message exists; there is no moment at which a worker can
    read a job whose spec is missing.

    `tier` only decides how much this caller may spend; everything below it is
    the same for everybody.
    """
    check_quota(user_id, tier)

    job_id = uuid.uuid4().hex
    spec_key = "specs/%s.json" % job_id
    try:
        put_object(spec_key, json.dumps(spec).encode("utf-8"))
        item = job_item(job_id, user_id, spec, spec_key)
        client("dynamodb").put_item(TableName=setting("TABLE"), Item=dict_to_item(item))
    except Exception as error:
        _refund(user_id, tier)
        raise ApiError(f"could not accept the job: {type(error).__name__}: {error}", 502)

    try:
        # Which queue depends on what the job needs, and nothing else: a job
        # that needs a card waits where only machines with cards look, and a
        # job that does not waits where both of them do. See `queue_for`.
        client("sqs").send_message(
            QueueUrl=queue_for(spec),
            MessageBody=json.dumps({"job_id": job_id, "spec_key": spec_key}),
        )
    except Exception as error:
        # The record exists and nothing will ever pick it up, so say so in the
        # record rather than leaving a job queued forever.
        fail_job(job_id, f"the job could not be queued: {type(error).__name__}: {error}")
        _refund(user_id, tier)
        raise ApiError("the job could not be queued; nothing was started", 502)

    wake_machine(user_id, spec, tier)
    return job_to_dict(item)


def _refund(user_id: str, tier: str = OWNER) -> None:
    """Hand back everything `check_quota` took, including the guest pool.

    Forgetting the pool here would be the quiet kind of wrong: a guest whose
    job failed to queue would still have spent one of the ten, and the counter
    only resets at midnight UTC, so the error would be invisible until the
    pool ran out early for reasons nobody could reconstruct.
    """
    day = today()
    _give_back("GLOBAL", "QUOTA#" + day)
    limits = limits_for(tier)
    if limits["pool_key"] is not None:
        _give_back(*limits["pool_key"])
    _give_back("USER#" + user_id, "QUOTA#" + day)


def fail_job(job_id: str, message: str) -> None:
    client("dynamodb").update_item(
        TableName=setting("TABLE"), Key=job_key(job_id),
        **set_fields(status=FAILED, error=message, finished=now()))


# --------------------------------------------------------------------- routes


@API.route("GET", "/health")
def health(request: Request) -> dict:
    """The one route that does not need a token.

    Without it the viewer cannot tell "there is no server" from "you are not
    signed in", and those have different fixes. It says the version and the
    shape of the deployment, and nothing about anybody's jobs.
    """
    return {
        "status": "ok",
        "version": __version__,
        "stale": False,
        "runners": ["ec2"],
        "runner": "ec2",
        "compute_configured": True,
        "allow_remote_config": False,
        "max_designs": number("MAX_DESIGNS", 8),
        "cached_structures": [],
        "cache_count": 0,
        # Tells the panel to put a sign-in control up before anything is tried.
        "auth": "cognito",
        "hosted": True,
        # Whether a stranger who makes an account can run designs here. The page
        # says so before somebody makes one to find out. Only a statement about
        # the deployment: it names nobody.
        "open_to_public": not (bool(owners()) and guests_closed()),
    }


@API.route("GET", "/design/options")
def options(request: Request) -> dict:
    """Every protocol and setting, from the same table the worker builds its
    command line from."""
    catalogue = design_options()
    # The free-form box is not offered here, because clean_spec refuses it.
    catalogue["extra_allowed"] = False
    return catalogue


@API.route("GET", "/placer/options")
def placer_catalogue(request: Request) -> dict:
    """Stage three's protocols, settings and thresholds.

    On the `read` function beside `design/options`, and signed in like it:
    this describes the build rather than doing anything, so it queues nothing
    and counts against no allowance -- but only `/health` is open at the edge,
    and a catalogue is not a liveness check.
    """
    catalogue = placer_options()
    # The hosted cap, which the local server does not have. Said in the
    # catalogue so the panel's slider stops where the API does rather than
    # offering a number that is then quietly lowered.
    catalogue["max_samples"] = number("MAX_PLACER_SAMPLES", 200)
    return catalogue


@API.route("GET", "/predict/options")
def predict_catalogue(request: Request) -> dict:
    """What a prediction can be asked for, and whether this deployment has the
    image that runs one."""
    why = predictor_missing()
    catalogue = {**predict_options(), "available": not why, "why": why}
    catalogue["max_samples"] = design_cap(tier_of(request))
    return catalogue


@API.route("GET", "/dock/options")
def dock_catalogue(request: Request) -> dict:
    """What can be docked, into what, and whether the machine that is up can."""
    why = dock_missing()
    catalogue = dock_options()
    # The tables there is a machine for.
    catalogue["tables"] = {name: {**table, "here": True}
                           for name, table in catalogue["tables"].items()
                           if name in RPXDOCK_MODELS}
    for option in catalogue["options"]:
        if option["key"] == "table":
            option["choices"] = list(RPXDOCK_MODELS)
        elif option["key"] == "keep":
            option["max"] = design_cap(tier_of(request))
            option["default"] = min(option["default"], option["max"])
    return {**catalogue, "available": not why, "why": why, "runner": "cloud"}


@API.route("POST", "/dock/validate")
def dock_validate(request: Request) -> dict:
    """What a dock would be taken for. Queues nothing and counts against nothing."""
    spec = clean_spec(dock_spec(request, caller(request)), tier_of(request))
    return {"ok": True, "mode": spec["mode"], "runner": spec["model"], "run": spec["run"],
            **dock_reply({}, spec)}


def dock_missing() -> str:
    """Why the machine that is up cannot dock, or "".

    Only about a machine that is there and has said. One that has not been
    started yet will pull whatever is pinned, and nothing here knows what that
    holds.
    """
    try:
        state = read_machine()["state"]
    except Exception as error:
        print(f"[cloud] could not read the machine: {error}", flush=True)
        return ""
    if state.get("state") != READY or not state.get("image_build"):
        return ""
    tools = [name for name in str(state.get("image_tools") or "").split(",") if name]
    if "rpxdock" in tools:
        return ""
    return ("the machine that is running was started from a model image without RPXDock in it. "
            "`deploy/aws/worker/build.sh core` (or `image`, on the classic boot) builds one, and "
            "the next machine uses it: a running one keeps the image it booted with.")


def ligandmpnn_missing() -> str:
    """Why the machine that is up cannot choose a sequence with LigandMPNN, or "".

    Only about a machine that is there and has said, on `dock_missing`'s terms:
    one that has not been started yet will pull whatever is pinned, and nothing
    here knows what that holds. The weights are not asked about. They are fetched
    for the job like any other model, and a deployment that has not published
    them says so then, by name, where the job is -- which is the one place that
    can say it to the person who asked.
    """
    try:
        state = read_machine()["state"]
    except Exception as error:
        print(f"[cloud] could not read the machine: {error}", flush=True)
        return ""
    if state.get("state") != READY or not state.get("image_build"):
        return ""
    tools = [name for name in str(state.get("image_tools") or "").split(",") if name]
    if "ligandmpnn" in tools:
        return ""
    return LIGANDMPNN_IMAGE_WHY


LIGANDMPNN_IMAGE_WHY = (
    "the machine that is running was started from a model image that cannot run "
    "LigandMPNN: it was built before that model was added. "
    "`deploy/aws/worker/build.sh core` (or `image`, on the classic boot) builds one that "
    "can, and the next machine uses it: a running one keeps the image it booted with. "
    "Leave `sequencer` out to have ProteinMPNN choose the sequence meanwhile.")

DYNAMICMPNN_IMAGE_WHY = (
    "DynamicMPNN is not on the hosted machine and no image here can run it. Unlike "
    "LigandMPNN, which ships inside RFdiffusion3's package, it needs an environment of its "
    "own -- python 3.10 with numpy 1 and compiled graph extensions -- and neither worker "
    "Dockerfile builds one, so this is not a machine that is out of date and not weights "
    "that are unpublished: the layer has never been written. See docs/dynamicmpnn.md, "
    "\"Going hosted\". Leave `sequencer` out for a multi-state job here: ProteinMPNN's tied "
    "decoding is what this deployment can run, it takes the per-state weights DynamicMPNN "
    "cannot, and its designs come back with a score on them.")


def ligandmpnn_status(models: list, state: dict, here: bool) -> dict:
    """Can this machine choose a sequence with LigandMPNN, and if not, which of the reasons.

    There are four separate ways to be unable, with different remedies, and one
    word -- `absent`, on the model -- covered two of them. This is the one place
    that puts the image and the weights together:

      ready          the weights are on this machine's disk and the image has the code
      not_yet_used   in the bucket, image has the code, nothing has fetched them yet.
                     A job that names LigandMPNN fetches them; nothing to do.
      not_published  the weights are not in the bucket. `build.sh weights ligandmpnn`.
      image_cannot   the image predates LigandMPNN. A rebuild, and a new machine.
      fetching       a download is under way
      failed         the last download failed, and `why` says how
      unknown        no machine is up, or this one has not said what it holds

    The image is asked first: weights on a disk that has no code to read them
    are not a LigandMPNN.
    """
    weights = next((m for m in models if m["id"] == "ligandmpnn"), {})
    availability = weights.get("availability", "unknown")
    ready = here and state.get("state") == READY
    tools = [name for name in str(state.get("image_tools") or "").split(",") if name]
    if ready and state.get("image_build") and "ligandmpnn" not in tools:
        return {"state": "image_cannot", "why": LIGANDMPNN_IMAGE_WHY}
    if availability == READY:
        return {"state": "ready", "why": ""}
    if availability in (WANTED, DOWNLOADING):
        return {"state": "fetching", "why": "the weights are being fetched onto this machine."}
    if availability == FAILED:
        return {"state": "failed", "why": weights.get("error")
                or "the last download of the weights failed."}
    if availability == "not_published":
        return {"state": "not_published", "why": weights.get("note", "")}
    if availability == "published":
        return {"state": "not_yet_used", "why": weights.get("note", "")}
    return {"state": "unknown", "why": weights.get("note", "")}


# How a machine boots, as two parameters rather than a deploy. Asked here only
# to refuse early; the machine reads them itself, and its answer is the one that
# counts.
_BOOT: dict = {"at": 0.0, "mode": "", "core": None}
BOOT_FRESH = 30.0


def boot_state() -> dict:
    """{"mode": classic | split | "", "core": True | False | None}.

    Blank and None are "could not be asked", and nothing is refused on those.
    """
    if not setting("BOOT_PARAMETER"):
        return {"mode": "", "core": None}
    if now() - _BOOT["at"] < BOOT_FRESH:
        return {"mode": _BOOT["mode"], "core": _BOOT["core"]}

    def read(name):
        answer = client("ssm").get_parameter(Name=name)
        return str(((answer or {}).get("Parameter") or {}).get("Value") or "").strip()

    mode, core = "", None
    try:
        mode = read(setting("BOOT_PARAMETER")).lower()
        pinned = read(setting("CORE_PARAMETER"))
        core = bool(pinned) and "REPLACE" not in pinned
    except Exception as error:
        print(f"[cloud] could not read how machines boot: {error}", flush=True)
    _BOOT.update(at=now(), mode=mode, core=core)
    return {"mode": mode, "core": core}


def predictor_missing() -> str:
    """Why Boltz-1 cannot run here, or ""."""
    state = boot_state()
    if state["core"] is False:
        return ("Boltz-1 is not in this deployment yet: it lives in the core image, and none "
                "has been built. `deploy/aws/worker/build.sh core` builds it.")
    if state["mode"] and state["mode"] != "split":
        return ("machines are booting the classic way, with the one image that does not have "
                "Boltz-1 in it. `deploy/aws/boot-mode.sh split` turns the core image on; "
                "`deploy/aws/boot-mode.sh classic` turns it back off.")
    return ""


@API.route("GET", "/jobs")
def jobs(request: Request) -> dict:
    user_id = caller(request)
    return {
        "jobs": [job_to_dict(item) for item in user_jobs(user_id)],
        "quota": quota_used(user_id, tier_of(request)),
    }


@API.route("GET", "/jobs/{job_id}")
def job_status(request: Request) -> dict:
    return job_to_dict(owned(request.params["job_id"], caller(request)))


@API.route("POST", "/jobs/{job_id}/cancel")
def job_cancel(request: Request) -> dict:
    """Ask for it to stop.

    A job still in the queue is cancelled here and now; the worker's claim is
    conditional on the status still being `queued`, so it will find this and
    drop the message. A job already running gets a flag, which the worker reads
    every few seconds and turns into a `docker stop`.
    """
    job_id = request.params["job_id"]
    job = owned(job_id, caller(request))
    if job.get("status") not in OPEN:
        return job_to_dict(job)

    ending = job.get("status") == QUEUED
    fields = {"cancel": True}
    if ending:
        fields.update(status=CANCELLED, finished=now())
    client("dynamodb").update_item(
        TableName=setting("TABLE"), Key=job_key(job_id), **set_fields(**fields))
    job["cancel"] = True
    if ending:
        job["status"] = CANCELLED
    return job_to_dict(job)


@API.route("GET", "/jobs/{job_id}/designs/{index}")
def job_design(request: Request) -> dict:
    """A link to one design, good for a few minutes.

    Not the file itself: it would cross a Lambda response limit on a large
    design and cost a second copy of every byte. The bucket blocks all public
    access, so a signed link is the only way in and it expires.
    """
    job = owned(request.params["job_id"], caller(request))
    index = whole(request.params["index"], "design index")
    designs = job.get("designs") or []
    if index < 0 or index >= len(designs):
        raise ApiError(f"job {job.get('job_id')} has no design {index}", 404)
    design = designs[index]
    if not design.get("key"):
        raise ApiError(f"design {index} was never stored", 404)
    return {"url": presign(design["key"]), "name": design.get("name", f"design_{index}")}


@API.route("POST", "/design/validate")
def design_validate(request: Request) -> dict:
    """Check a spec without running it. Free, and the answer is the real one.

    The agent in the browser is told to dry-run a spec before spending a GPU on
    it, and the only honest way to do that is to run the validator the submit
    path runs. A second implementation in JavaScript would be a second answer
    to "is this a legal job", and the two would disagree the first time either
    was fixed -- so the check lives here, where `validate_spec` already is.

    Costs nothing and is quota-free on purpose: a free check that counted
    against the daily job allowance would teach everyone to skip it.
    """
    try:
        spec = clean_spec(request.json, tier_of(request))
    except ApiError as error:
        # A refusal is the answer, not a failure: the agent reads it and fixes
        # the spec. 200 with `accepted: false` rather than a 400, so a dry run
        # never looks to the panel like the API being down.
        return {"accepted": False, "error": str(error)}
    return {"accepted": True, "spec": spec}


@API.route("GET", "/jobs/{job_id}/designs/{index}/complex")
def job_complex(request: Request) -> dict:
    """The target and the chain designed against it, in one file, in one frame.

    What `assemble_complex` needs. Read-only and free: it runs the same
    `build_fold_spec` the fold route runs and returns the joined structure
    instead of queueing it, so the agent can measure contacts on the assembly
    without paying for a fold to see it.
    """
    user_id = caller(request)
    job = owned(request.params["job_id"], user_id)
    index = whole(request.params["index"], "design index")
    try:
        spec = build_fold_spec(StoredJob(job), index, {})
    except ValueError as error:
        raise ApiError(str(error), 400) from error
    complex_part = spec.get("complex") or {}
    return {
        "pdb": complex_part.get("pdb", ""),
        "binderChains": complex_part.get("binderChains") or [],
        "job": job.get("job_id"),
        "design": index,
    }


@SUBMIT.route("POST", "/design")
def design(request: Request) -> dict:
    return queue(clean_spec(request.json, tier_of(request)), caller(request), tier_of(request))


@SUBMIT.route("POST", "/fold")
def fold(request: Request) -> dict:
    """Design a sequence for a structure the caller built, not for a job.

    The route that was missing. `POST /jobs/{id}/designs/{i}/fold` takes a
    backbone this deployment produced; this takes one the caller assembled --
    a ring from `make_ring`, a motor from `merge_structures`, a complex from
    `assemble_complex` -- which is the only way a de novo assembly ever gets a
    sequence. Without it the hosted agent can design backbones and can never
    finish one, which is exactly where a campaign got stuck.

    Two shapes, the same two the local builder takes:

        {"pdb": "...", "name": "ring.pdb", "chains": ["A","B"], "settings": {...}}
        {"states": [{"pdb": ..., "name": ..., "chains": [...]}, ...], "settings": {...}}

    `settings` carries `tied`, `tiedGroups`, `membrane`, `numDesigns`,
    `foldTop` and `samplingTemp` -- the same keys `build_fold_spec_for_text`
    reads locally, because it is the same function. It also carries
    `scoreSite`, `siteResidue`, `siteLigand` and `siteSamples`, which run stage
    three on each design as it is made; the sample count is lowered here to
    hold the total work down, and the reply says what it ended up as.

    Billed as a GPU run like any other: same quota, same approval, same cap.
    """
    user_id = caller(request)
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    settings = dict(settings or {})

    states = payload.get("states")
    try:
        if isinstance(states, list) and states:
            prepared = []
            for entry in states:
                if not isinstance(entry, dict):
                    raise ApiError("every state must be an object", 400)
                text = str(entry.get("pdb") or "")
                check_structure(text, "a state structure")
                prepared.append({
                    "name": str(entry.get("name") or "state.pdb"),
                    "pdb": text,
                    "chains": entry.get("chains"),
                    # Carried as given, including absent: the builder reads a
                    # missing weight as 1 and refuses one that is not a number,
                    # so there is one place that decides.
                    **({} if entry.get("weight") is None
                       else {"weight": entry["weight"]}),
                })
            spec = build_multistate_fold_spec(prepared, settings)
        else:
            text = str(payload.get("pdb") or "")
            check_structure(text, "the structure to fold")
            spec = build_fold_spec_for_text(
                text, str(payload.get("name") or "structure.pdb"),
                payload.get("chains"), settings)
    except ValueError as error:
        raise ApiError(str(error), 400) from error

    job = queue(clean_spec(spec, tier_of(request)), user_id, tier_of(request))
    # What the caller needs to report without fetching the spec back: which
    # chains are being designed, and how they were tied.
    run = spec.get("run") or {}
    job["designing"] = (spec.get("complex") or {}).get("binderChains") or []
    job["tiedChains"] = run.get("tiedChains") or []
    job["tiedGroups"] = run.get("tiedGroups") or []
    # Echoed so the caller can report the weighting it asked for. Absent when
    # nobody asked, which is the ordinary job.
    if run.get("tiedWeights"):
        job["tiedWeights"] = run["tiedWeights"]
    job["fixedPositions"] = run.get("fixedPositions") or {}
    return job


@SUBMIT.route("POST", "/jobs/{job_id}/designs/{index}/fold")
def job_fold(request: Request) -> dict:
    """Take one finished backbone on to sequence design.

    Built on this side from the target as it was sent to the model and the
    backbone as the model returned it -- both already in the bucket -- so the
    sequence is designed against exactly what was there. The browser sends only
    which design it means.
    """
    user_id = caller(request)
    job = owned(request.params["job_id"], user_id)
    index = whole(request.params["index"], "design index")
    try:
        spec = build_fold_spec(StoredJob(job), index, request.json)
    except ValueError as error:
        raise ApiError(str(error), 400) from error
    # A fold is a GPU run like any other, so it is billed like any other.
    cleaned = clean_spec(spec, tier_of(request))
    queued = queue(cleaned, user_id, tier_of(request))
    # Residues the design carried over from its input are held without anybody
    # asking, so which ones is part of the answer.
    queued["fixedPositions"] = (cleaned.get("run") or {}).get("fixedPositions") or {}
    return queued


@SUBMIT.route("POST", "/placer")
def placer(request: Request) -> dict:
    """Score a site in a structure the caller has.

    Stage three's counterpart of `POST /fold`, and the same arrangement: the
    structure comes from the caller, so this is the route an assembly the agent
    built itself goes through. One shape, because stage three takes one
    structure:

        {"pdb": "...", "name": "design.pdb",
         "site": {"targetRes": "A-149"}, "settings": {"samples": 50}}

    Billed as a job like any other -- same quota, same cap -- because it is a
    machine running by the second either way. Which machine is the part that
    changed: PLACER needs no card, so this is queued on the cardless lane
    where a card and a cardless machine both read it. See `lane_for`.

    Still not free, and the sums are worth knowing before reaching for the
    cheaper machine: an ensemble is a second or two a model on a card against
    about a minute on eight cores, so a card finishes it for pennies where a
    c7i spends thirty cents. The cardless machine is for when there is no card
    to be had, or when the card should be left to design.
    """
    user_id = caller(request)
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    site = payload.get("site")
    if site is not None and not isinstance(site, dict):
        raise ApiError("site must be an object", 400)

    text = str(payload.get("pdb") or "")
    check_structure(text, "the structure to score")
    try:
        spec = build_placer_spec_for_text(
            text, str(payload.get("name") or "structure.pdb"),
            dict(site or {}), dict(settings or {}))
    except ValueError as error:
        raise ApiError(str(error), 400) from error

    job = queue(clean_spec(spec, tier_of(request)), user_id, tier_of(request))
    # What the caller reports without fetching the spec back.
    job["site"] = spec.get("site") or {}
    job["samples"] = (spec.get("run") or {}).get("samples")
    return job


@SUBMIT.route("POST", "/predict")
def predict(request: Request) -> dict:
    """Predict a complex with Boltz-1: a structure, typed chains, or both.

    The counterpart of the local route, and the same shapes. Billed as a GPU run
    like any other.
    """
    user_id = caller(request)
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    settings = dict(settings or {})
    name = str(payload.get("name") or "complex")
    try:
        if payload.get("pdb"):
            text = str(payload["pdb"])
            check_structure(text, "the structure to predict")
            settings.setdefault("add", payload.get("entities"))
            spec = build_predict_spec_for_text(text, name, settings)
        else:
            spec = build_predict_spec_for_entities(payload.get("entities") or [], name, settings)
    except (ValueError, TypeError) as error:
        raise ApiError(str(error), 400) from error
    spec = clean_spec(spec, tier_of(request))
    return predict_reply(queue(spec, user_id, tier_of(request)), spec)


def predict_reply(queued: dict, spec: dict) -> dict:
    queued["chains"] = [{"id": c["id"], "type": c["type"],
                         "from": (c.get("from") or {}).get("chain", ""),
                         "length": len(c.get("sequence") or ""),
                         "msa": bool(c.get("msa"))} for c in spec["chains"]]
    queued["binder"] = spec.get("binder") or []
    queued["notes"] = spec.get("notes") or []
    return queued


def dock_spec(request: Request, user_id: str) -> dict:
    """The job a request means, from structures it carries and designs it names."""
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    try:
        return build_dock_spec(
            payload.get("architecture"), payload.get("bodies"), dict(settings or {}),
            # `owned` is the check that a design is the caller's to dock.
            design=lambda job_id: StoredJob(owned(str(job_id), user_id)),
            name=str(payload.get("name") or ""))
    except (ValueError, TypeError) as error:
        raise ApiError(str(error), 400) from error


def dock_reply(queued: dict, spec: dict) -> dict:
    """What was understood: the ring that was found in each component, above all."""
    queued["architecture"] = spec["architecture"]
    queued["components"] = spec.get("components_read") or []
    queued["notes"] = spec.get("notes") or []
    return queued


@SUBMIT.route("POST", "/dock")
def dock(request: Request) -> dict:
    """Dock one, two or three bodies into an architecture, with RPXDock.

    The counterpart of the local route. It needs no card, so it is queued on the
    cardless lane where there is one, and billed and quota'd like any run.
    """
    user_id = caller(request)
    spec = clean_spec(dock_spec(request, user_id), tier_of(request))
    return dock_reply(queue(spec, user_id, tier_of(request)), spec)


@SUBMIT.route("POST", "/jobs/{job_id}/designs/{index}/predict")
def job_predict(request: Request) -> dict:
    """Predict one design against the target it was made for."""
    user_id = caller(request)
    job = owned(request.params["job_id"], user_id)
    index = whole(request.params["index"], "design index")
    try:
        spec = build_predict_spec(StoredJob(job), index, request.json)
    except (ValueError, TypeError) as error:
        raise ApiError(str(error), 400) from error
    spec = clean_spec(spec, tier_of(request))
    return predict_reply(queue(spec, user_id, tier_of(request)), spec)


@SUBMIT.route("POST", "/jobs/{job_id}/designs/{index}/placer")
def job_placer(request: Request) -> dict:
    """Score the site in one design this deployment produced.

    Built on this side from the design already in the bucket, so the caller
    sends only which one it means. The useful source is a *fold* job -- its
    output is a backbone wearing a real sequence, and a bare backbone is
    refused by `validate_placer_spec` with that reason.
    """
    user_id = caller(request)
    job = owned(request.params["job_id"], user_id)
    index = whole(request.params["index"], "design index")
    try:
        spec = build_placer_spec(StoredJob(job), index, request.json)
    except ValueError as error:
        raise ApiError(str(error), 400) from error
    return queue(clean_spec(spec, tier_of(request)), user_id, tier_of(request))


# ------------------------------------------------------------- the machine
#
# One instance, shared by everyone, and it does not exist most of the time.
# Which makes the record below the only durable thing about it: the instance is
# created for a job and destroyed after one, so "is there a machine" is a
# question about DynamoDB, not about EC2.
#
#     pk=MACHINE  sk=STATE              state, instance_id, zone, heartbeat
#     pk=MACHINE  sk=MODEL#rfdiffusion  state, bytes, total
#     pk=MACHINE  sk=MODEL#esmfold      ...
#
# Separate items rather than one record with a map inside it. The worker writes
# download progress every second or two while a Lambda may be taking the launch
# lock; separate items mean those never touch the same row, there are no nested
# document paths to get right, and one Query still returns the whole picture.


_BUILD = None


def code_version() -> str:
    """A short fingerprint of the Python this deployment is made of.

    Both halves come out of the same `cdk deploy`: the Lambda gets
    proteincad/*.py in its bundle, and the GPU machine syncs the same files
    from the bucket at boot. So hashing them gives two processes the same
    answer when they are the same deployment, and different answers when they
    are not -- which is the question nobody could ask before.

    It is worth asking because a machine is created once and lives for hours.
    Deploy a fix while one is running and it keeps the code it booted with,
    silently: the button is there, the handler is deployed, and the machine
    ignores it. Every symptom of that looks like a bug in the fix.

    Not a guard -- nothing refuses to run on a mismatch, because an older
    worker is still a worker and killing jobs over a version number would be
    worse. Just a thing the panel can say out loud.
    """
    global _BUILD
    if _BUILD is None:
        import hashlib

        digest = hashlib.sha256()
        for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
        _BUILD = digest.hexdigest()[:12]
    return _BUILD


def model_version() -> str:
    """The fingerprint of the model code this deployment would build an image
    from -- `colab_worker.py` alone, not the bundle.

    Two different hashes, deliberately, because they answer two questions.
    `code_version` above covers every file in the package and so says which
    *deployment* a process belongs to. The image contains exactly one of those
    files, and what a job reports in `worker` is the hash of that one file, so
    this is the only thing an image's answer is comparable with.
    """
    from .colab_worker import code_version as model_code_version
    return model_code_version()


def machine_key(what: str = "STATE", of: str = GPU_FLEET) -> dict:
    """One machine record's key.

    `of` is the fleet, and it defaults to the GPU one so that every caller
    written before there were two keeps meaning the machine it meant -- the
    boot script, which spells this key out in bash, included.
    """
    return {"pk": {"S": fleet(of)["pk"]}, "sk": {"S": what}}


def model_key(name: str, of: str = GPU_FLEET) -> dict:
    return machine_key("MODEL#" + name, of)


def read_machine(of: str = GPU_FLEET) -> dict:
    """Everything under one machine's partition key, in one call.

    Strongly consistent, and it has to be. Every button in the panel writes a
    record and then calls this to build the answer it sends back -- Start
    writes `launching` and reads the machine, Download writes `wanted` and
    reads the models. A default eventually-consistent read is allowed to
    answer with the state from *before* that write, and what the panel then
    paints is exactly the row the user was looking at when they pressed it.
    Which is indistinguishable, from the other side of the screen, from a
    button that does nothing.

    It costs twice the read units of an eventually-consistent query on a
    table that is queried a few times a minute. That is the cheapest bug fix
    in this file.
    """
    answer = client("dynamodb").query(
        TableName=setting("TABLE"),
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": fleet(of)["pk"]}},
        ConsistentRead=True,
    )
    state, models = {}, {}
    for raw in answer.get("Items", []):
        item = item_to_dict(raw)
        sort = item.get("sk", "")
        if sort == "STATE":
            state = item
        elif sort.startswith("MODEL#"):
            models[sort[len("MODEL#"):]] = item
    return {"state": state, "models": models}


def live(state: dict) -> bool:
    """Is there a machine, as far as anybody can tell?

    A record saying `ready` whose worker stopped beating four minutes ago is
    not a machine, it is the last thing a machine said. Treating it as gone is
    what lets the panel tell somebody their instance went away instead of
    leaving them waiting on a queue nothing is draining.
    """
    if state.get("state") not in ALIVE:
        return False
    quiet = now() - float(state.get("heartbeat") or 0)
    if state.get("state") != READY:
        # Launching and booting have no heartbeat to expect: the launcher
        # stamps one when RunInstances returns and nothing touches it again
        # until the worker starts. A boot is four or five minutes -- most of it
        # pulling seven gigabytes of image -- so judging these two by the short
        # allowance declares a perfectly healthy machine dead at two minutes,
        # puts the Start button back, and leaves the models unreachable while
        # the instance quietly finishes booting and then bills all night.
        #
        # Only `ready` has something beating behind it every thirty seconds,
        # so only `ready` is held to the short one.
        return quiet < LAUNCH_STALE
    return quiet < MACHINE_STALE


def retiring(state: dict) -> bool:
    """Has this machine been asked to stand down?

    Stamped with the instance it was asked of, and compared here, for the same
    reason the model records are: these rows outlive the machine. A request
    left over from the machine before would otherwise retire its replacement
    the moment it finished booting, over and over.
    """
    asked = state.get("retire_instance", "")
    return bool(asked) and asked == state.get("instance_id", "")


def published_by(state: dict, here: bool):
    """The model ids the machine says its weights bucket lists, or None.

    None is "has not said": no machine up, or one that booted before it was
    asked to. It is not the empty set, which is a bucket with nothing in it --
    the worker writes `none` for that -- and the two get different advice.
    """
    said = state.get("published") if here else None
    if said in (None, ""):
        return None
    return set() if said == "none" else {name for name in str(said).split(",") if name}


def weights_availability(model: str, shown: str, listed, here: bool) -> tuple:
    """(availability, note): the one word `absent` was standing in for, and what to do.

    `absent` is what a model reads as when nobody has published its weights and
    also when nobody has asked for them yet. The first is a command to run and a
    job that will fail until it is; the second is nothing at all -- the weights
    are fetched the first time a job names them -- and an agent reading the one
    word could not tell which it was looking at. It spent a campaign on that.

    The Lambda cannot read the bucket (its role stops at `specs/` and
    `results/`, on purpose), so `listed` is what the machine says, from its own
    read of the manifest. Anything a record already says -- wanted, arriving,
    here, failed -- is passed through unchanged: those were never ambiguous.
    """
    if shown in (WANTED, DOWNLOADING, READY, FAILED):
        return shown, ""
    if listed is None:
        return "unknown", (
            "no machine is up to ask, so nothing can say whether these weights have been "
            "published." if not here else
            "this machine has not said what the weights bucket holds (it booted before it "
            "was asked to), so absent cannot be told apart here. A job that names this "
            "model will say.")
    if model in listed:
        return "published", (
            "in the weights bucket and not on this machine yet. They are fetched onto it "
            "the first time a job names this model, so absent is not a fault.")
    return "not_published", (
        f"not in the weights bucket, so a job that needs it will fail until it is. "
        f"`deploy/aws/worker/build.sh weights {model}` publishes it; a machine that is "
        "already up sees it within half a minute and does not have to be replaced.")


def resolve_models(found: dict) -> list:
    """What each model is, on the machine that is running now.

    Weights live on the instance store, which is created with the machine and
    destroyed with it -- but these records outlive both. So a model record means
    something only while the machine that wrote it is the machine running now.
    Reading a previous machine's as current is how the panel came to report
    three models downloaded onto a disk created empty a minute earlier, and Run
    enabled against weights that were nowhere.

    One function because there are two callers and they must not disagree. They
    did: this rule drew the panel, while want_model() looked at the raw record
    underneath it. A `ready` row left behind by a previous machine therefore
    read `absent` on screen -- correctly, the weights are gone with the disk --
    while want_model saw `ready` and returned without writing anything. The
    panel offered a Download button, pressing it did nothing whatsoever, and the
    worker was never told to fetch anything.
    """
    from .colab_worker import MODELS

    state = found["state"]
    here = live(state)
    on_this_machine = state.get("instance_id", "") if here else ""
    listed = published_by(state, bool(here))

    models = []
    for entry in MODELS:
        record = found["models"].get(entry["id"], {})
        stamped = record.get("instance_id", "")
        # Compared only when both sides know which machine they mean. If either
        # does not -- a worker that could not read the metadata service, say --
        # the honest answer is that this cannot be told apart, and the useful
        # behaviour is the old one: trust the record.
        #
        # Reporting absent instead would be safer on paper and unusable in
        # practice: pressing Download makes the worker see the weights already
        # on disk, write `ready` with the same blank id, and the row snap back
        # to absent for ever. Trusting it costs at worst one re-download the
        # worker performs anyway, since it decides from the disk, not from here.
        same = here and ((not on_this_machine or not stamped)
                         or stamped == on_this_machine)
        shown = record.get("state", ABSENT) if same else ABSENT
        availability, note = weights_availability(entry["id"], shown, listed, bool(here))
        models.append({
            "id": entry["id"],
            "label": entry["label"],
            "help": entry["help"],
            "state": shown,
            # `state` is what the panel has always drawn and is left alone.
            # `availability` is the same thing with `absent` split in two.
            "availability": availability,
            **({"note": note} if note else {}),
            "bytes": int(record.get("bytes") or 0) if same else 0,
            "total": int(record.get("total") or entry["bytes"]),
            "error": record.get("error", "") if same else "",
        })
    return models


def machine_view(user_id: str = "", of: str = GPU_FLEET) -> dict:
    """What the panel draws.

    Deliberately one payload: the machine, every model, and what each protocol
    needs. The Run button's rule -- machine ready and these models present --
    is then the same rule on both sides of the wire rather than a list in
    JavaScript that drifts.

    TWO MACHINES, ONE PAYLOAD
    -------------------------
    The GPU machine is still the top level of this answer, field for field as
    it was, because a cached copy of the viewer reads it that way and a panel
    that has not been reloaded must not start reporting nothing. The CPU
    machine arrives beside it under `cpu` -- the same state fields, its own
    menu, no models, because PLACER's weights are in the image -- and it is
    absent entirely on a deployment with no CPU fleet, which is how the panel
    and the agent decide whether to mention one at all.
    """
    from .colab_worker import (
        BOLTZ_MODELS, ENGINES, FOLD_MODELS, FOLDERS, MODELS, MODELS_BY_ID, RFDIFFUSION_MODES,
        machine_engine_problems, modes_for_engine,
    )

    boot = boot_state() if of == GPU_FLEET else {"mode": "", "core": None}
    found = read_machine(of)
    state = found["state"]
    here = live(state)
    status = state.get("state") if here else GONE

    # A launch that failed leaves no machine, so the state is honestly `gone`.
    # The reason is worth keeping for a few minutes though: somebody who
    # reloads the page after a capacity error should still be told what
    # happened rather than facing a Start button that appears to have done
    # nothing.
    recent_failure = ""
    if not here and state.get("state") == FAILED:
        if now() - float(state.get("heartbeat") or 0) < 300:
            recent_failure = state.get("error", "")

    # Only the GPU machine has any. PLACER's weights are checked into its own
    # repository and travel in the image, which is the whole reason a CPU
    # machine is useful at all: there is nothing for it to download, so a
    # cardless box that has only just booted is already able to work.
    models = resolve_models(found) if of == GPU_FLEET else []

    out = {
        "configured": fleet_ready(of),
        "state": status,
        "instance": state.get("instance_id", "") if here else "",
        "zone": state.get("zone", "") if here else "",
        "since": float(state.get("launched_at") or 0) if here else 0,
        # What the boot script is doing, and how far through it is. A machine
        # takes five minutes to arrive; without these the panel shows one word
        # for all five and somebody presses Start again in the middle.
        "stage": state.get("stage", "") if here else "",
        "step": int(state.get("step") or 0) if here else 0,
        "steps": int(state.get("steps") or 0) if here else 0,
        "error": recent_failure,
        "models": models,
        # Still no stop button, and still no terminate: on a machine other
        # people are also using, either is a way to end somebody else's run,
        # and nothing in this account has the permission to do it anyway.
        #
        # `retire` is the third thing, and it is not those two. It asks the
        # machine to finish what it is doing and then shut itself down -- the
        # same route it takes on the idle timer, at a moment of its own
        # choosing. No job is interrupted, and no new IAM permission exists to
        # misuse: the instance still ends itself.
        "controls": {"start": True, "stop": False, "terminate": False, "retire": True},
        "retiring": retiring(state) if here else False,
        # How long a retire has gone unanswered. A machine that booted before
        # this feature existed cannot act on one, and would otherwise sit there
        # saying "Retiring" for ever -- which is the same lie as a button that
        # does nothing, arriving a minute later.
        "retire_waiting": (now() - float(state.get("retire_at") or 0)
                           if here and retiring(state) else 0),
        # Which deployment this machine is running, against which one answered
        # this request. Different means it booted before the last deploy and is
        # still running what it booted with.
        "build": state.get("build", "") if here else "",
        # Only a running worker has a build, because only a worker writes one.
        # Judged during a launch or a boot it is the *previous* machine's, and
        # the panel told somebody their brand-new machine was out of date two
        # minutes into its first boot.
        "stale_build": bool(here and status == READY and state.get("build")
                            and state.get("build") != code_version()),
        # And which *model image* it will run jobs in, which is the other half
        # and the half that costs money. `build` above is this file and its
        # neighbours, shipped by `cdk deploy` to the Lambda and to the
        # machine's host process in one step, so a mismatch there means the
        # machine booted before the last deploy. The image is built by
        # `deploy/aws/worker/build.sh image` and by nothing else, so it can be
        # months behind both of them -- and until now the only way to find
        # that out was to pay for a job and read `worker` on the result.
        #
        # Empty when the image would not say, which is itself the answer: a
        # copy too old to have `--report` is too old to be this build. Same
        # rule `colab_worker.worker_mismatch` applies to a finished job.
        "image_build": state.get("image_build", "") if here else "",
        # Judged only on an answer. There are three states, not two: a hash,
        # which is comparable; `sqs_worker.OLDER_THAN_REPORT`, which is what an
        # image too old to understand the question says and is positive
        # evidence of age; and empty, which means nobody got an answer -- an
        # older host that does not run the probe, or a docker that could not
        # start the container. Empty claims nothing, because claiming a stale
        # image on no evidence would send somebody into a thirty-five-minute
        # build they did not need. The host's own age has its own field above.
        "stale_image": bool(here and status == READY
                            and state.get("build") == code_version()
                            and state.get("image_build")
                            and state.get("image_build") != model_version()),
        # Which engines are actually installed in it. `cannot_run` already
        # carries the reason per engine; this is the raw fact behind it, for a
        # reader that wants to see the list rather than the sentence.
        "image_engines": image_engines(state) if here else [],
        "idle_minutes": number("IDLE_MINUTES", 20),
        # How this machine came up and what it spent the time on. The only way
        # to know whether a change to the boot helped is to have the number.
        "boot_mode": state.get("boot_mode", "") if here else "",
        "boot_times": state.get("boot_times", "") if here else "",
    }

    # ------------------------------------------------------- with no card in it
    #
    # Its own menu and its own running type, and nothing about weights,
    # engines or protocols: the only thing this machine runs is stage three,
    # and `cannot_run` is where the reason for that lives. Named `type` rather
    # than `gpu` because there is no card to name -- the panel asks a CPU
    # machine what it is, not what card it has.
    if of == CPU_FLEET:
        out.update({
            "fleet": CPU_FLEET,
            "type": state.get("instance_type", "") if here else "",
            "types": cpu_catalogue(),
            "default_type": default_cpu(),
            "cannot_run": machine_engine_problems(
                state.get("instance_type", "") if here else default_cpu()),
        })
        return out

    out.update({
        "fleet": GPU_FLEET,
        # ------------------------------------------------------ the hardware
        #
        # Which card this machine is, and which cards may be asked for. Both,
        # because the panel needs the menu before there is a machine and the
        # label after there is one, and the agent needs to know what it could
        # have as well as what it has.
        #
        # `gpu` is empty when nothing is running, which is the same shape as
        # `instance` and `zone` above: a dead record's fields describe a
        # machine that is gone.
        "gpu": state.get("instance_type", "") if here else "",
        # What the machine found when it looked, rather than what was ordered.
        # Empty until the worker is up and has asked the driver; the catalogue
        # entry below is what the panel falls back to in the meantime.
        "gpu_name": state.get("gpu_name", "") if here else "",
        "gpus": gpu_catalogue(),
        "default_gpu": default_gpu(),
        # Which engines the machine that is running cannot do, keyed by engine
        # id. Computed from the catalogue when the machine has not reported
        # its own capability yet, and from what it actually found once it has
        # -- so an instance type whose card is not what the catalogue claims
        # is believed over the catalogue.
        "gpu_cannot_run": running_gpu_problems(state) if here else {},
        # Keyed by mode, for the engine that was the only one when this route
        # was written. The two engines have protocols with the same names and
        # different needs, so a single flat map cannot answer for both -- but a
        # cached copy of the viewer still reads this one, and for an RFdiffusion
        # job it is still right.
        "needs": {mode["id"]: list(mode.get("models") or ("rfdiffusion",))
                  for mode in RFDIFFUSION_MODES},
        "engine_needs": {
            engine["id"]: {mode["id"]: list(mode.get("models") or (engine["id"],))
                           for mode in modes_for_engine(engine["id"])}
            for engine in ENGINES
        },
        # What the next fold job will actually use. Boltz-1 wherever a machine
        # has it, and what it always was everywhere else.
        "fold_needs": list(FOLDERS["boltz1"] if boot["mode"] == "split" and boot["core"]
                           else FOLD_MODELS),
        "predict_needs": ["boltz1"],
        # Which weights each checkpoint is, so the panel can grey out Boltz-2
        # from the same models table the worker fetches by rather than from a
        # second idea of what is published.
        "predictor_needs": {name: [name] for name in BOLTZ_MODELS},
        "fold_needs_by_folder": {name: list(FOLDERS[name]) for name in sorted(FOLDERS)},
        "predict_why": predictor_missing(),
        # Which weights a dock needs, by the table it asks for.
        "dock_needs": dict(RPXDOCK_MODELS),
        "dock_why": dock_missing(),
        # Which weights each sequence designer is, by name, so that the panel draws
        # "needs LigandMPNN" from the same table the worker fetches by. The
        # sentence is why a job that names it would be refused on this machine.
        # DynamicMPNN is the one that is not just itself: its designs carry no
        # score, so ProteinMPNN comes too and `models_for` says the same.
        "sequencer_needs": {name: ([name, "proteinmpnn"] if name == "dynamicmpnn"
                                   else [name]) for name in SEQUENCERS},
        "ligandmpnn_why": ligandmpnn_missing(),
        # The same question with the weights in it. `ligandmpnn_why` is the
        # image alone and is left as it was for the panel; this is the answer
        # to "can it run, and if not, what is the one thing to do".
        "ligandmpnn_status": ligandmpnn_status(models, state, bool(here)),
        "known": sorted(MODELS_BY_ID),
    })

    # The other machine, if this deployment has one. Nested rather than a
    # second route: the panel polls one endpoint and draws both, so the two
    # can never be a frame out of step with each other -- and a deployment
    # with no CPU fleet sends no key at all, which is what the panel reads to
    # decide whether to draw the row.
    if fleet_ready(CPU_FLEET):
        out["cpu"] = machine_view(user_id, CPU_FLEET)
    return out


def running_gpu_problems(state: dict) -> dict:
    """Which engines the machine in this record cannot run, and why.

    Two sources, in order of how much they know. The machine itself reports
    the compute capability it read off the driver, which is the fact; the
    catalogue says what an instance type of that name ought to be, which is
    the expectation. The fact wins when there is one, so a g6 that somehow
    came up with a different card is described as the card it has.

    And then the model image, which is a different question with the same
    answer shape: the card decides what the machine *could* run, the image
    decides what is installed on it. Only the card was being asked. The
    catalogue the panel draws comes from the Lambda, which `cdk deploy`
    updates; the models come from a container image, which only
    `build.sh image` updates -- so the menu offered RFdiffusionAA against an
    image built before that engine existed, and the job was accepted, given a
    card, given its weights and refused in the container.
    """
    from .colab_worker import (ENGINES, engine_arch_problem,
                               image_engine_problems, machine_engine_problems)

    # What the image said it can run, asked of it at startup -- see
    # sqs_worker.image_report. Absent on a machine that booted before this
    # deployment, which is no evidence and greys nothing.
    have = image_engines(state)
    reported = str(state.get("gpu_capability") or "").strip()
    if reported:
        try:
            capability = tuple(int(part) for part in reported.split("."))
        except ValueError:
            capability = ()
        if capability:
            # The card's reason wins over the image's where both apply, as it
            # does in machine_engine_problems: rebuilding will not help.
            return {**image_engine_problems(have),
                    **{engine["id"]: why for engine in ENGINES
                       if (why := engine_arch_problem(engine["id"], capability))}}
    return machine_engine_problems(state.get("instance_type", ""), have)


def image_engines(state: dict) -> list:
    """Which engines the model image on this machine has, from its record.

    Stored comma-joined, like `lanes`, because every field in that record is a
    scalar the panel reads straight through.

    Only a machine that is ready has been asked. Anything on the record of one
    that is still booting is what the machine before it said, and an older
    image's answer is exactly the wrong one to give while a new image is being
    pulled.
    """
    if state.get("state") != READY:
        return []
    return [name for name in str(state.get("image_engines") or "").split(",") if name]


def take_launch_lock(user_id: str, seen: float, instance_type: str = "",
                     of: str = GPU_FLEET) -> bool:
    """Claim the right to launch. One conditional write; exactly one winner.

    Two people pressing Start at the same second is the ordinary case, not the
    exotic one -- and two instances would be two GPUs billing for one job. So
    the decision is made by DynamoDB rather than by checking first and then
    acting, which is the same race written longer.

    What this does NOT decide is whether there is a machine. `live()` owns
    that, and start_machine has already asked it; this is mutual exclusion and
    nothing else, so `seen` is the heartbeat the caller read and the condition
    is a compare-and-swap against it.

    It used to carry a second copy of the liveness rule -- take the lock if the
    heartbeat is older than LAUNCH_STALE -- and the two copies disagreed.
    live() calls a `ready` record dead after MACHINE_STALE, two minutes; this
    waited for LAUNCH_STALE, ten. An instance that went away without saying so
    -- a crash, a hardware fault, a terminate-instances by hand -- therefore
    left an eight-minute window in which the panel said `gone`, offered a Start
    button, and pressing it launched nothing and reported nothing, because the
    condition here refused and the refusal is indistinguishable from somebody
    else having won the race.

    One rule, in one place, is the fix. Anything live() calls dead can be
    taken over; anything it calls alive never gets here.
    """
    # Every per-machine field reset together. retire_at/retire_instance join the
    # list because they describe the machine that is going, not the one being
    # made: the stamp already stops a replacement inheriting the request, and
    # clearing it stops the record carrying a dead machine's business around.
    fields = set_fields(state=LAUNCHING, launched_by=user_id, launched_at=now(),
                        heartbeat=now(), instance_id="", zone="", error="",
                        retire_at=0, retire_instance="", build="",
                        # Set rather than cleared, unlike its neighbours: it
                        # describes the machine being made, and the panel asks
                        # what is coming up from the moment Start is pressed.
                        # Left empty it would show the previous machine's card
                        # for the four minutes of the boot.
                        instance_type=instance_type or default_for(of),
                        # Reported by the machine itself once it is up. Cleared
                        # here because the card the last machine found is not
                        # evidence about this one -- and neither is the model
                        # image it pulled. Left behind, the last machine's
                        # engine list spoke for this one all through its boot:
                        # the agent was told a freshly built image lacked the
                        # engine it was built for, and gave up on the task.
                        gpu_name="", gpu_capability="", gpu_memory="",
                        image_build="", image_engines="", image_tools="",
                        boot_mode="", boot_times="")
    fields["ExpressionAttributeNames"]["#s"] = "state"
    fields["ExpressionAttributeNames"]["#h"] = "heartbeat"
    fields["ExpressionAttributeValues"][":seen"] = {"N": repr(float(seen or 0))}
    try:
        client("dynamodb").update_item(
            TableName=setting("TABLE"), Key=machine_key(of=of),
            # Unchanged since the caller looked: no record at all, no heartbeat
            # on it yet, or the same heartbeat it read. Anything else means
            # another launch got there first, and theirs is the machine.
            ConditionExpression=("attribute_not_exists(#s) "
                                 "OR attribute_not_exists(#h) OR #h = :seen"),
            **fields)
        return True
    except Exception as error:
        if _is_conditional(error):
            return False
        raise


def release_launch_lock(why: str = "", of: str = GPU_FLEET) -> None:
    client("dynamodb").update_item(
        TableName=setting("TABLE"), Key=machine_key(of=of),
        **set_fields(state=FAILED if why else GONE, error=why, heartbeat=now()))


def _error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return response.get("Error", {}).get("Code", "")
    return type(error).__name__


def quota_message(kind: str, gone_ago: float = 0.0) -> str:
    """Why the launch was refused, said as precisely as the record allows.

    The limit is the same either way, but what to *do* about it is not: a
    machine that has just gone is a wait of a minute or two, and a quota with
    nothing behind it is a support request. Guessing between the two is what
    the first version of this message made the reader do.

    The machine record is enough to tell them apart and costs nothing: a worker
    announces GONE on its way down, so a recent goodbye means its instance is
    still terminating and still holding its vCPUs. Deliberately not asked of
    EC2 -- ec2:DescribeInstances cannot be scoped to a resource, and this API
    is built not to hold it (see the IAM notes in the stack).

    `gone_ago` is passed in rather than read here, because by the time a launch
    fails the record no longer says what it said: taking the launch lock is a
    write, and it has already replaced GONE with LAUNCHING and a fresh
    heartbeat. The only place that still knows is the caller, before it locked.

    The quota named is the one that actually refused this launch, and the two
    fleets are counted against different ones -- cards against "Running
    On-Demand G and VT instances", everything else against the Standard
    entry. Sending somebody to the wrong page is a support question that ends
    in "that number is already 64, and it is not the one in the way".
    """
    from .colab_worker import machine_spec

    limit = fleet(fleet_of(kind))["quota"]
    # What this machine costs against that limit. The quotas are counted in
    # vCPUs, not in instances, which is the thing nobody expects -- so the
    # advice has to be in the same unit, and it comes from the catalogue
    # rather than from a number written here per type.
    cores = machine_spec(kind).get("vcpus") or 0
    room = f"{cores}; {cores * 2}" if cores else "several, and twice that"
    if 0 < gone_ago < 600:
        return (
            f"there was a machine here {int(gone_ago)}s ago and it has probably not "
            f"finished terminating, so its vCPUs are not free yet and this account "
            f"cannot start another {kind} until they are. AWS usually releases them a "
            f"minute or two after an instance goes.\n\n"
            f"Wait a moment and press Start again — nothing is wrong, and nothing "
            f"needs changing.\n\n"
            f"If this is a nuisance, it is because the quota is exactly one machine "
            f"wide: Service Quotas -> EC2 -> \"{limit}\" "
            f"is counted in vCPUs and a {kind} needs {cores or 'several'}, so a "
            f"replacement can never start until the one before it has gone. Raising "
            f"it to {cores * 2 if cores else 'twice that'} removes the wait.")

    return (
        f"this AWS account will not run another {kind} right now: its EC2 limit is "
        f"already spoken for. That is a limit on the account, not a shortage at AWS, "
        f"so trying again will not help on its own.\n\n"
        f"  - an instance that is still shutting down holds its vCPUs until it has "
        f"fully terminated. If one was just stopped, wait a minute and press Start "
        f"again.\n"
        f"  - otherwise the quota needs raising: Service Quotas -> EC2 -> "
        f"\"{limit}\", which is counted in vCPUs. "
        f"A {kind} needs {room} lets a replacement start before the old one has gone.")


def subnets() -> list:
    return [piece.strip() for piece in setting("SUBNETS", "").split(",") if piece.strip()]


def offered(name: str = GPU_FLEET) -> list:
    """The instance types this deployment will start in one fleet, in menu
    order -- which is preference order, so the cheapest belongs first.

    Read from the environment rather than from the catalogue directly, because
    a deployment may offer fewer than the catalogue knows about -- an account
    with no g6 quota should not show a g6 in the menu. Anything in the setting
    that is not in the catalogue is dropped rather than passed through: the
    IAM policy is built from the catalogue ids, so an id this process does not
    recognise is one RunInstances would refuse.

    The two fleets differ in what an empty setting means. A deployment with
    nothing configured still has a GPU machine -- that is what every
    deployment of this has been -- so the GPU fleet falls back to the
    catalogue's default. The CPU fleet does not: it is new, so an empty
    setting means a stack that has never been told to make one, and the
    honest answer is that there is no CPU machine here rather than a menu
    entry whose launch IAM would refuse.
    """
    from .colab_worker import CPUS_BY_ID, DEFAULT_GPU, GPUS_BY_ID

    known_ids = CPUS_BY_ID if name == CPU_FLEET else GPUS_BY_ID
    wanted = [piece.strip() for piece in setting(fleet(name)["types"], "").split(",")
              if piece.strip()]
    known = [id for id in wanted if id in known_ids]
    if known:
        return known
    return [] if name == CPU_FLEET else [DEFAULT_GPU]


def offered_gpus() -> list:
    """The cards this deployment will start."""
    return offered(GPU_FLEET)


def offered_cpus() -> list:
    """The cardless machines this deployment will start, which is usually
    none: a stack deployed before there was a CPU fleet has no queue for one
    and no template to make one from."""
    return offered(CPU_FLEET) if fleet_ready(CPU_FLEET) else []


def fleet_ready(name: str = GPU_FLEET) -> bool:
    """Can this deployment start a machine of this fleet at all?

    All three pieces or none. A fleet with types but no queue would launch a
    machine with nothing to drain; one with a queue but no template would
    accept the job and never make the machine. Both are worse than not
    offering it, so the answer is one `and`.
    """
    one = fleet(name)
    return bool(setting(one["template"]) and setting(one["queue"]) and offered(name))


def startable() -> list:
    """Every instance type Start will accept, cards first."""
    return offered_gpus() + offered_cpus()


def default_gpu() -> str:
    """What Start uses when nobody picks."""
    return offered_gpus()[0]


def default_cpu() -> str:
    """What a CPU start uses when nobody picks. "" where there is no CPU
    fleet, which is what makes every "is there one" test a truthiness test."""
    menu = offered_cpus()
    return menu[0] if menu else ""


def default_for(name: str = GPU_FLEET) -> str:
    """What this fleet starts when nobody chooses."""
    return default_cpu() if name == CPU_FLEET else default_gpu()


def queue_url(name: str = GPU_FLEET) -> str:
    """Where this fleet's work waits."""
    return setting(fleet(name)["queue"])


def fleets_for(spec) -> tuple:
    """Which fleets could run this job, in the order to prefer them.

    Stage three runs on either kind of machine, and the preference is still a
    card: PLACER is a second or two a model on a T4 against about a minute on
    eight cores, so the card finishes an ensemble in two minutes for pennies
    where the CPU machine spends fifty for thirty cents. The CPU machine is
    therefore the fallback and not the first choice -- it earns its place when
    there is no card to be had at all, or when the card is busy designing and
    the scoring should not wait behind it.

    Everything else is one fleet. A job that needs a card cannot be run by a
    machine with no card, and offering it the choice would only mean failing
    it four minutes later on hardware that was never going to work.
    """
    from .colab_worker import needs_gpu

    if needs_gpu(spec) or not fleet_ready(CPU_FLEET):
        return (GPU_FLEET,)
    return (GPU_FLEET, CPU_FLEET)


def lane_for(spec) -> str:
    """Which fleet's queue a job waits on.

    The fleet that *must* run it, not the one that would prefer to: a job
    needing a card goes to the card queue, and a job that does not goes to
    the CPU queue whenever there is one. That is not a demotion -- the GPU
    machine drains both queues, so a stage-three job on the CPU queue is run
    by whichever machine is up, and only the CPU machine is excluded from
    work it could not do.
    """
    from .colab_worker import needs_gpu

    if not needs_gpu(spec) and fleet_ready(CPU_FLEET):
        return CPU_FLEET
    return GPU_FLEET


def queue_for(spec) -> str:
    """The queue url a job is sent to."""
    return queue_url(lane_for(spec))


def takes_work(of: str, state: dict, lane: str) -> bool:
    """Does the machine in this record take work from that lane?

    Asked of the machine rather than worked out from the configuration, and
    that is the whole reason this exists. A machine is created once and lives
    for hours; deploy the CPU fleet while a GPU machine is running and that
    machine keeps the boot it has, which knows one queue. The configuration
    says a card drains both lanes, the running card drains one, and a
    stage-three job queued on the lane it is not watching would wait for ever
    -- with everything in the panel insisting a perfectly good machine was
    up.

    So the worker announces what it is actually draining (`lanes`), and this
    believes it. A record with no `lanes` in it booted before the field
    existed, and the honest reading of that is its own lane and nothing else.
    """
    said = [piece.strip() for piece in str(state.get("lanes") or "").split(",")
            if piece.strip()]
    return lane in (said or [of])


def gpu_catalogue() -> list:
    """What the panel draws in the menu, and what the agent reads.

    The catalogue entry plus two derived things the caller would otherwise
    have to work out for itself: whether this is the default, and which
    engines this card cannot run. Both are computed here so that the panel,
    the agent and the worker cannot reach different conclusions from the same
    numbers.
    """
    from .colab_worker import GPUS_BY_ID, machine_engine_problems

    out = []
    first = default_gpu()
    for name in offered_gpus():
        spec = GPUS_BY_ID[name]
        out.append({
            "id": spec["id"],
            "label": spec["label"],
            "gpu": spec["gpu"],
            "vram_gb": spec["vram_gb"],
            "usd_per_hour": spec["usd_per_hour"],
            "help": spec["help"],
            "default": spec["id"] == first,
            "cannot_run": machine_engine_problems(spec["id"]),
        })
    return out


def cpu_catalogue() -> list:
    """The cardless machines, for the panel's own CPU row and for the agent.

    A different shape from the cards above, because the facts that matter are
    different ones: a card is described by its card and its VRAM, and a
    machine with no card is described by how many cores it has. Nothing here
    carries a `cannot_run` map -- every engine is refused on every one of
    these, for one reason, and `machine_engine_problems` is where that
    sentence lives.
    """
    from .colab_worker import CPUS_BY_ID

    out = []
    first = default_cpu()
    for name in offered_cpus():
        spec = CPUS_BY_ID[name]
        out.append({
            "id": spec["id"],
            "label": spec["label"],
            "vcpus": spec["vcpus"],
            "ram_gb": spec["ram_gb"],
            "usd_per_hour": spec["usd_per_hour"],
            "help": spec["help"],
            "default": spec["id"] == first,
        })
    return out


def gpu_for_engine(engine_id: str) -> str:
    """The first offered type that can run this engine.

    Menu order is preference order -- the catalogue is cheapest first, and a
    deployment that reorders it has said which machine it would rather pay
    for -- so this picks the cheapest card that will actually do the work
    rather than the cheapest card.

    When none of them can, the default comes back. The job then fails on the
    machine with the message engine_arch_problem writes, which names the card
    and what it would need, instead of failing here with no machine and no
    way for anybody to see what happened.
    """
    from .colab_worker import machine_engine_problems

    for name in offered_gpus():
        if engine_id not in machine_engine_problems(name):
            return name
    return default_gpu()


def gpu_for_spec(spec) -> str:
    """Which machine this job needs. Not which one somebody would pick."""
    from .colab_worker import engine_of

    return gpu_for_engine(engine_of(spec or {}))


def more_capable(first: str, second: str) -> str:
    """Whichever of two instance types has the newer card.

    Used when two jobs wanting different hardware are queued at once: one
    machine is going to be started, and the one that can run both is the only
    answer that does not strand a job.
    """
    from .colab_worker import gpu_spec

    if not first:
        return second
    if not second:
        return first
    return first if (gpu_spec(first).get("capability") or ()) >= \
        (gpu_spec(second).get("capability") or ()) else second


def want_machine(asked) -> str:
    """Which instance type a Start request means, or an error naming the menu.

    Empty means "whatever the default is", which is what every caller written
    before there was a choice sends -- a cached copy of the viewer, the agent,
    a curl. Those must keep starting a machine rather than being told off for
    not choosing, and the default is still a card: a request with no type in
    it is somebody wanting to design something.

    The type is also the whole of how a fleet is chosen. There is no second
    button and no `hardware` field anywhere: naming a c7i *is* asking for a
    CPU machine, and `fleet_of` reads that off the catalogue. One menu, one
    route, and nothing to keep in step.
    """
    from .colab_worker import CPUS_BY_ID, MACHINES_BY_ID

    name = str(asked or "").strip()
    if not name:
        return default_gpu()
    if name in startable():
        return name
    # A type this build does know about, in a fleet this deployment has not
    # got. Worth saying apart from "no such type": the fix is a line of
    # context and a deploy, not a different menu.
    if name in CPUS_BY_ID and not fleet_ready(CPU_FLEET):
        raise ApiError(
            f"{name} is a machine with no GPU in it, and this deployment has no CPU "
            f"fleet to start one in. Add it with `-c proteincad:cpuInstanceTypes="
            f"{name}` and deploy the stack; until then the machines on offer are "
            f"{', '.join(offered_gpus())}.", 400)
    known = ("" if name in MACHINES_BY_ID
             else " (which is not a type this build knows at all)")
    raise ApiError(
        f"this deployment will not start a {name}{known}. It offers "
        f"{', '.join(startable())}.", 400)


def launch(user_id: str, gone_ago: float = 0.0, instance_type: str = "",
           of: str = GPU_FLEET) -> dict:
    """Start one instance of the type asked for, trying each zone in turn.

    A zone with no capacity is a normal Tuesday, and the answer is another
    zone -- never another instance type. Falling back to something bigger
    turns "the cheap machine was busy" into a bill nobody chose, and falling
    back to something smaller turns "I asked for the card that can run
    Proteina" into a job that fails on the hardware. The IAM policy allows
    every offered type, so neither is refused for us: this only has to not
    try.

    Each fleet has its own launch template, and the template is what decides
    the queue this machine will drain and the record it will write: the
    difference between a GPU machine and a CPU one is not the instance type
    this call names but the script it boots with. So the template comes from
    the fleet rather than from a setting read here, and a CPU type launched
    from the GPU template -- which IAM refuses anyway -- could not happen by
    passing the wrong string.
    """
    template = setting(fleet(of)["template"])
    if not template:
        raise ApiError(
            "this deployment has no launch template configured"
            if of == GPU_FLEET else
            "this deployment has no CPU launch template, so it cannot start a machine "
            "with no card in it. Set proteincad:cpuInstanceTypes and deploy the stack.",
            503)

    where = subnets()
    if not where:
        raise ApiError("this deployment has no subnets configured", 503)

    kind = instance_type or default_for(of)

    last = ""
    for subnet in where:
        try:
            answer = client("ec2").run_instances(
                LaunchTemplate={"LaunchTemplateId": template, "Version": "$Latest"},
                # Overrides the type baked into the template. The template is
                # still the thing IAM pins -- every offered type is allowed
                # against it, and nothing else is -- so this chooses within
                # what the policy permits rather than around it.
                InstanceType=kind,
                SubnetId=subnet, MinCount=1, MaxCount=1,
                TagSpecifications=[{
                    "ResourceType": kind,
                    "Tags": [{"Key": "Name", "Value": f"proteincad-{of}"},
                             {"Key": "proteincad:role", "Value": "worker"},
                             {"Key": "proteincad:started-by", "Value": user_id}],
                } for kind in ("instance", "volume")],
            )
        except Exception as error:
            code = _error_code(error)
            last = code or type(error).__name__
            if code in NO_CAPACITY:
                print(f"[cloud] no capacity in {subnet} ({code}); trying the next zone",
                      flush=True)
                continue
            if code in QUOTA_EXCEEDED:
                # Account-wide and region-wide, so the next zone has exactly the
                # same answer. Raised here rather than tried three times.
                print(f"[cloud] {code}: this account's EC2 limit stopped the launch",
                      flush=True)
                raise ApiError(quota_message(kind, gone_ago), 429) from error
            # Anything else: not a zone problem, so another zone is not the
            # answer. This used to fall through to the code below, which then
            # read the `answer` the failed call never produced -- so a refused
            # launch became `UnboundLocalError: cannot access local variable
            # 'answer'`, which names nothing a reader could act on. An IAM
            # policy that does not allow this instance type arrives here.
            print(f"[cloud] {code}: the launch was refused outright", flush=True)
            raise ApiError(
                f"AWS refused to start a {kind}: {code}. That is not a capacity "
                f"problem -- trying again or trying another zone will not help. "
                f"If the type was only just added to this deployment, the IAM "
                f"policy may not allow it yet: deploy the stack.", 502) from error

        instance = (answer.get("Instances") or [{}])[0]
        client("dynamodb").update_item(
            TableName=setting("TABLE"), Key=machine_key(of=of),
            **set_fields(state=BOOTING, heartbeat=now(),
                         instance_id=instance.get("InstanceId", ""),
                         zone=(instance.get("Placement") or {}).get("AvailabilityZone", ""),
                         # What EC2 says it gave us, not what we asked for.
                         # They are the same today; if they ever stop being,
                         # the panel should show the machine that exists.
                         instance_type=instance.get("InstanceType", "") or kind,
                         subnet=subnet, error=""))
        print(f"[cloud] launched {instance.get('InstanceId')} ({kind}) in {subnet}",
              flush=True)
        return read_machine(of)["state"]

    raise ApiError(
        f"AWS has no {kind} to spare in any of the "
        f"{len(where)} zones this deployment can use. Nothing is wrong here -- it usually "
        f"clears within a few minutes. Try again shortly. "
        f"{'Another type may have capacity: retire nothing, just pick a different one at the Start button. ' if len(offered(of)) > 1 else ''}"
        f"[{last}]", 503)


def start_machine(user_id: str, instance_type: str = "", tier: str = OWNER) -> dict:
    """Start one if there is not one. Idempotent by design.

    Pressing Start when somebody else has already started it is not an error
    and does not cost a quota slot: it is the common case on a shared machine,
    and the right answer is the state of the machine that is already there.

    That applies to the instance type too. Asking for a g6 when a g4dn is
    already up does not start a second machine and does not swap the one that
    exists -- it is shared, and somebody may be mid-job on it. The panel says
    which card is running and offers Retire; this returns the machine that is
    there, which is the truth.

    Idempotent *per fleet*, though. Asking for a c7i while a g6 is running
    does start a machine, because that is not the same machine: one has a card
    and the other does not, they drain different queues, and the whole point
    of the cardless one is to be able to score sites while the card designs.
    """
    # Before anything at all. `tier` defaults to owner because the callers that
    # do not pass one are this process's own -- the waker, and a job that
    # already passed `check_quota` -- and neither is a person to turn away.
    refuse_guest(tier, "no machine was started")

    # Validated before anything is read or written, so an unknown type is a
    # 400 rather than a launch lock taken for a machine that cannot start.
    # The type is also what decides which machine this is: naming a c7i asks
    # for a CPU machine, and the two fleets are locked, counted and launched
    # separately from here down.
    kind = want_machine(instance_type)
    of = fleet_of(kind)

    found = read_machine(of)
    if live(found["state"]):
        return machine_view(user_id)

    # How recently there was a machine, kept before the lock below overwrites
    # it. It is the difference between "wait a moment" and "raise a quota" if
    # this launch is refused for capacity on the account.
    #
    # GONE *or* FAILED: a machine that ends cleanly leaves the first, and a
    # Start that was itself refused leaves the second -- which is precisely the
    # state the record is in when somebody presses Start twice during one
    # instance's shutdown, and so precisely when this hint is wanted. The
    # latest thing the record knows is the right clock either way.
    last = found["state"]
    recent = max(float(last.get("heartbeat") or 0), float(last.get("launched_at") or 0))
    gone_ago = now() - recent if last.get("state") in (GONE, FAILED) and recent else 0.0

    if not take_launch_lock(user_id, float(found["state"].get("heartbeat") or 0),
                            kind, of):
        # Somebody won it between the read and the write. Theirs is the
        # machine; show them what it is doing.
        return machine_view(user_id)

    if not take_start_quota(user_id, of, capped=not (uncapped(tier) and user_id != WAKER)):
        release_launch_lock(of=of)
        raise ApiError(
            f"you have started the {fleet(of)['noun']} {number('MACHINE_STARTS', 5)} "
            f"times today, which is the limit. It comes back in {resets_in()}. If one "
            "is running now, you can use it without starting another.", 429)

    try:
        launch(user_id, gone_ago, kind, of)
    except ApiError as error:
        release_launch_lock(str(error), of)
        refund_start(user_id, of)
        raise
    except Exception as error:
        release_launch_lock(f"{type(error).__name__}: {error}", of)
        refund_start(user_id, of)
        raise
    return machine_view(user_id)


def want_model(name: str) -> dict:
    """Ask the machine to fetch a model. It polls this record.

    Not a download this process performs -- it has neither the disk nor the
    minutes. The worker is the thing with a hundred and twenty gigabytes of
    instance store and a reason to use it.
    """
    from .colab_worker import MODELS_BY_ID

    if name not in MODELS_BY_ID:
        raise ApiError(f"there is no model called {name!r}; this build has "
                       f"{', '.join(sorted(MODELS_BY_ID))}", 404)

    found = read_machine()
    if not live(found["state"]):
        raise ApiError("there is no GPU machine running to download it to. Start one "
                       "first.", 409)
    if found["state"].get("state") != READY:
        raise ApiError("the machine is still starting up. The download can begin as soon "
                       "as it is ready.", 409)

    # From the resolved view, not the raw record. They are different whenever a
    # record outlived the machine that wrote it, and the raw one is the wrong
    # answer: the weights went with that machine's disk.
    current = next((m["state"] for m in resolve_models(found) if m["id"] == name), ABSENT)
    if current in (READY, DOWNLOADING, WANTED):
        return machine_view()

    # Stamped with the machine it is being asked of, exactly as the worker
    # stamps its own updates. Without it machine_view reads this record back as
    # belonging to some other machine and reports the model absent -- so the
    # row would snap back to "not downloaded" the instant it was pressed.
    client("dynamodb").update_item(
        TableName=setting("TABLE"), Key=model_key(name),
        **set_fields(state=WANTED, bytes=0, total=MODELS_BY_ID[name]["bytes"],
                     error="", asked_at=now(),
                     instance_id=found["state"].get("instance_id", "")))
    return machine_view()


@API.route("GET", "/machine")
def machine(request: Request) -> dict:
    """Where the machine is, what it has downloaded, and what each protocol
    needs -- which together are exactly the Run button's enabling condition."""
    if not setting("LAUNCH_TEMPLATE"):
        return {"configured": False}
    return machine_view(caller(request))


@SUBMIT.route("POST", "/machine/start")
def machine_start(request: Request) -> dict:
    """Start a machine, optionally saying which one.

    `{"type": "g6.xlarge"}` for a card, `{"type": "c7i.2xlarge"}` for a
    machine with no card in it. The instance type is the whole of the choice
    -- there is no `fleet` or `hardware` field anywhere, because the
    catalogue already knows which of the two a type belongs to, and a second
    way of saying it is a second thing to keep in step.

    The body is optional on purpose. Every caller written before there was a
    choice sends nothing, and nothing has to keep meaning "the default card"
    -- a cached copy of the viewer must not start failing, or start something
    cheaper and useless, because the server grew an option.
    """
    payload = request.json if isinstance(request.json, dict) else {}
    return start_machine(caller(request), str(payload.get("type") or ""), tier_of(request))


def retire_machine(user_id: str, of: str = GPU_FLEET) -> dict:
    """Ask the machine to finish up and go.

    Not a kill. The flag below is read by the worker between jobs, and it acts
    on it exactly where it already acts on the idle timer -- after the job in
    hand is done and with nothing waiting on the queue. So the worst this can
    do to somebody else's design is make them wait for a new machine; it cannot
    lose one.

    Which is also why it is a flag rather than an API call against EC2: there
    is no ec2:TerminateInstances anywhere in this account, deliberately, and
    this feature does not add one.
    """
    found = read_machine(of)
    if not live(found["state"]):
        raise ApiError(f"there is no {fleet(of)['noun']} running to retire.", 409)

    instance = found["state"].get("instance_id", "")
    if not instance:
        raise ApiError("the machine has not said which instance it is yet; "
                       "try again in a moment.", 409)

    client("dynamodb").update_item(
        TableName=setting("TABLE"), Key=machine_key(of=of),
        **set_fields(retire_at=now(), retire_by=user_id, retire_instance=instance))
    print(f"[cloud] {user_id} asked {instance} to retire", flush=True)
    return machine_view(user_id)


def want_fleet(payload) -> str:
    """Which machine a request is about: the card unless it says otherwise.

    `{"machine": "cpu"}`, because a retire names a machine rather than a type
    -- the type is a choice about one that does not exist yet, and this is
    about the one that does. Absent means the GPU machine, which is what every
    caller written before there were two means.
    """
    asked = str((payload or {}).get("machine") or "").strip().lower()
    if not asked or asked in (GPU_FLEET, "gpu machine"):
        return GPU_FLEET
    if asked in FLEETS:
        return asked
    raise ApiError(f"there is no {asked!r} machine here; this deployment has "
                   f"{', '.join(FLEETS)}.", 400)


@SUBMIT.route("POST", "/machine/retire")
def machine_retire(request: Request) -> dict:
    """Retire the GPU machine, or `{"machine": "cpu"}` for the other one."""
    payload = request.json if isinstance(request.json, dict) else {}
    user_id = caller(request)
    # Not a spend, but a guest has no business telling the owner's machine to
    # go away: with the GPU closed to them, nothing on it is theirs.
    refuse_guest(tier_of(request), "the machine was not retired")
    return retire_machine(user_id, want_fleet(payload))


@SUBMIT.route("POST", "/machine/models/{name}")
def machine_model(request: Request) -> dict:
    caller(request)
    # Downloading weights onto the machine is paid for in disk and minutes.
    refuse_guest(tier_of(request), "nothing was downloaded")
    return want_model(request.params["name"])


# ------------------------------------------------- keys kept for an account
#
# The agent runs in the visitor's page and calls OpenAI or Anthropic itself, so
# it needs the visitor's own API key there. Until now that key lived in the
# browser alone, and this API had no route that would take one. That was the
# right default and the wrong place to stop: a key typed into one laptop was
# gone on the next, and gone from this one when the tab closed.
#
# These three routes are the one exception, and they are narrow on purpose.
#
#   * A key is stored for one Cognito subject and can be read back by that
#     subject only. The id comes from the verified token, never from the body,
#     so there is no field a caller could change to ask for somebody else's.
#   * It is sealed with KMS before it touches the table, bound to its owner and
#     provider through the encryption context. A sealed value copied into
#     another user's row, or another provider's, will not open.
#   * Only the `api` function can open it. The GPU worker, the `submit`
#     function and the waker can all read this table's neighbours; none of them
#     holds kms:Decrypt on the key, and the stack check asserts that.
#   * It never goes into a job, a spec, a log line or an error message. The
#     handlers below do not format the key into anything, and
#     tools/check_cloud.py looks for it in every place it could leak.
#
# The key still goes to the provider from the browser, as a header, exactly as
# before. What changed is that proteinCAD now holds a copy, encrypted, so the
# next laptop can ask for it.

ACCOUNT_PROVIDERS = ("openai", "anthropic")
MAX_KEY_LENGTH = 400


def account_store() -> tuple:
    """The table and the KMS key, or a clear refusal.

    A deployment made before this existed has neither. The refusal is a 501 and
    the browser reads it as "keep it on this device, as before", so a viewer
    that is newer than the stack degrades instead of breaking.
    """
    table, key = setting("ACCOUNT_TABLE"), setting("ACCOUNT_KEY")
    if not (table and key):
        raise ApiError("this deployment does not keep API keys for accounts", 501)
    return table, key


def json_body(request: Request) -> dict:
    """The request body, which has to be an object. A list or a number is a 400, not a crash."""
    found = request.json
    if not isinstance(found, dict):
        raise ApiError("the body must be a JSON object", 400)
    return found


def key_problem(provider: str, key) -> str:
    """Why a key cannot be kept, in words that do not repeat it. '' when it can.

    The same typo checks as `looksRight` in web/src/agent/key.js, and for the
    same reason it was added there: both providers' keys start `sk-`, and an
    Anthropic key stored as an OpenAI one is sent to OpenAI.
    """
    if provider not in ACCOUNT_PROVIDERS:
        return f"provider must be one of {', '.join(ACCOUNT_PROVIDERS)}"
    if not isinstance(key, str) or not key.strip():
        return "there is no key to keep"
    if len(key) > MAX_KEY_LENGTH:
        return f"a key is not longer than {MAX_KEY_LENGTH} characters"
    # Printable ASCII with no spaces. Every provider's keys are, and a control
    # character or a space is a paste that picked up something it should not.
    if not re.fullmatch(r"[\x21-\x7e]+", key):
        return "that has a space or an unprintable character in it - keys do not"
    if provider == "anthropic" and not key.startswith("sk-ant-"):
        return "an Anthropic key starts with sk-ant-"
    if provider == "openai" and key.startswith("sk-ant-"):
        return "that is an Anthropic key, not an OpenAI one"
    if provider == "openai" and not key.startswith("sk-"):
        return "an OpenAI key starts with sk-"
    return ""


def account_key_id(user_id: str, provider: str) -> dict:
    return {"pk": {"S": "ACCOUNT#" + user_id}, "sk": {"S": "KEY#" + provider}}


def seal_key(user_id: str, provider: str, key: str) -> str:
    _, key_id = account_store()
    sealed = client("kms").encrypt(
        KeyId=key_id, Plaintext=key.encode("utf-8"),
        EncryptionContext={"owner": user_id, "provider": provider})
    return base64.b64encode(sealed["CiphertextBlob"]).decode("ascii")


def open_key(user_id: str, provider: str, sealed: str) -> str:
    _, key_id = account_store()
    opened = client("kms").decrypt(
        CiphertextBlob=base64.b64decode(sealed), KeyId=key_id,
        EncryptionContext={"owner": user_id, "provider": provider})
    return opened["Plaintext"].decode("utf-8")


@API.route("GET", "/account/keys")
def account_keys(request: Request) -> dict:
    """The caller's own keys, so a new laptop can carry on.

    Returns the keys themselves, because the agent calls the provider from the
    browser and has nothing to call it with otherwise. `reply` marks every
    response no-store, so none of this is cached on the way.
    """
    user_id = caller(request)
    table, _ = account_store()
    keys, problems = {}, {}
    for provider in ACCOUNT_PROVIDERS:
        found = client("dynamodb").get_item(
            TableName=table, Key=account_key_id(user_id, provider)).get("Item")
        if not found:
            continue
        item = item_to_dict(found)
        try:
            keys[provider] = {"key": open_key(user_id, provider, item["sealed"]),
                              "saved": item.get("saved", 0)}
        except Exception as error:
            # One that will not open must not hide the other. The class of
            # error is enough to act on; the message is not repeated, because
            # nothing about a key's failure needs the key near it.
            problems[provider] = type(error).__name__
    out = {"keys": keys, "providers": list(ACCOUNT_PROVIDERS)}
    if problems:
        out["problems"] = problems
    return out


@API.route("POST", "/account/keys/{provider}")
def account_key_save(request: Request) -> dict:
    """Keep one key for the caller, replacing any they had for that provider.

    The provider is in the path and the key alone is in the body, so there is
    no field in which a caller could name an owner.
    """
    user_id = caller(request)
    table, _ = account_store()
    provider = request.params["provider"]
    key = json_body(request).get("key")
    wrong = key_problem(provider, key)
    if wrong:
        raise ApiError(wrong, 400)
    saved = now()
    client("dynamodb").put_item(TableName=table, Item={
        **account_key_id(user_id, provider),
        **dict_to_item({"sealed": seal_key(user_id, provider, key), "saved": saved}),
    })
    return {"provider": provider, "saved": saved}


@API.route("POST", "/account/keys/{provider}/delete")
def account_key_delete(request: Request) -> dict:
    """Forget one key. Idempotent: forgetting what is not there is not an error."""
    user_id = caller(request)
    table, _ = account_store()
    provider = request.params["provider"]
    if provider not in ACCOUNT_PROVIDERS:
        raise ApiError(f"provider must be one of {', '.join(ACCOUNT_PROVIDERS)}", 400)
    client("dynamodb").delete_item(
        TableName=table, Key=account_key_id(user_id, provider))
    return {"provider": provider, "removed": True}


# ---------------------------------------- campaigns and settings, for an account
#
# The browser agent keeps its campaigns in IndexedDB, which is per browser: a
# campaign started on one laptop did not exist on the next, and clearing site
# data erased it. These routes are the other half of the `mirror` that
# web/src/agent/store.js was always written to accept. The browser stays the
# working copy -- it is fast and works offline -- and the account holds the
# copy that survives it.
#
# SHAPE
#
#   S3        accounts/<sub>/campaigns/<id>/<name>   the bytes
#   DynamoDB  ACCOUNT#<sub> / CAMPAIGN#<id>          one small index row each
#             ACCOUNT#<sub> / PREFS                  a few settings
#
# Bytes never pass through a function. A function hands out a presigned POST
# per object and the browser sends the object to S3 itself, which is what lets
# a structure file be larger than Lambda's 6 MB request limit, and keeps this
# function from being billed for moving megabytes.
#
# WHAT THE SERVER REFUSES TO TRUST
#
#   * The owner. It comes from the verified token and is part of every key and
#     every index row. No body, path or query field names one.
#   * Names. Only the shapes in CAMPAIGN_OBJECT can be asked for, so a name
#     cannot climb out of its campaign, and nothing else can be written under
#     accounts/.
#   * Sizes. Each ticket carries a content-length-range of the size declared
#     for it, and the quota is checked against what was declared. An upload
#     cannot be larger than what the quota was told.
#   * The index. `commit` lists what is actually in S3 and records that, so the
#     usage a person is held to is not a number they supplied.
#
# WHAT IT DOES NOT DO
#
# It does not merge. A campaign is written by one device at a time and the
# browser refuses to drive one that another device was running a moment ago.
# Two devices that both edit the same campaign offline get the later commit.

CAMPAIGN_ID = re.compile(r"[0-9a-f]{16}")
SUBJECT = re.compile(r"[A-Za-z0-9._:-]{1,128}")
CAMPAIGN_OBJECT = re.compile(
    r"state\.json|thread\.json|events/\d{9}-\d{9}\.json"
    r"|(?:files|artifacts)/(?!\.)[A-Za-z0-9._-]{1,120}")
MAX_OBJECT_BYTES = 25 * 1024 * 1024
TICKET_OBJECTS = 100
CAMPAIGN_OBJECTS = 2000
CAMPAIGNS_PER_ACCOUNT = 500
PREF_VALUE_LENGTH = 200
PREF_COUNT = 40
# The only settings that may be kept. Exact names and one prefix, and nothing
# that has `key` in it: a key goes through its own route, sealed.
PREF_NAMES = ("proteincad.theme", "proteincad.bob.open",
              "proteincad.agent.model", "proteincad.agent.effort")
PREF_PREFIXES = ("proteincad.agent.lastModel.",)


def account_owner(request: Request) -> str:
    user_id = caller(request)
    if not SUBJECT.fullmatch(user_id):
        raise ApiError("this account's id cannot be used to keep anything", 400)
    return user_id


def account_limit(request: Request) -> int:
    """How many bytes this account may keep. Owners and guests differ, as for jobs."""
    megabytes = (number("ACCOUNT_MB", 5120) if tier_of(request) == OWNER
                 else number("GUEST_ACCOUNT_MB", 250))
    return megabytes * 1024 * 1024


def campaign_of(request: Request) -> str:
    found = request.params["campaign_id"]
    if not CAMPAIGN_ID.fullmatch(found):
        raise ApiError("that is not a campaign id", 400)
    return found


def campaign_prefix(user_id: str, campaign_id: str) -> str:
    return f"accounts/{user_id}/campaigns/{campaign_id}/"


def campaign_rows(user_id: str) -> list:
    """The index rows for one account, from its own partition and nowhere else."""
    table, _ = account_store()
    found = client("dynamodb").query(
        TableName=table, KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": "ACCOUNT#" + user_id}}, Limit=1000)
    rows = [item_to_dict(item) for item in found.get("Items", [])]
    return [row for row in rows if str(row.get("sk", "")).startswith("CAMPAIGN#")]


def usage_of(rows: list, limit: int) -> dict:
    return {"bytes": int(sum(int(row.get("bytes") or 0) for row in rows)), "limit": limit}


def listed(prefix: str) -> list:
    """Everything under a prefix, across pages, refusing an absurd count."""
    out, token = [], None
    while True:
        args = {"Bucket": setting("BUCKET"), "Prefix": prefix}
        if token:
            args["ContinuationToken"] = token
        page = client("s3").list_objects_v2(**args)
        out.extend(page.get("Contents") or [])
        if len(out) > CAMPAIGN_OBJECTS:
            raise ApiError(f"a campaign may hold at most {CAMPAIGN_OBJECTS} objects", 413)
        if not page.get("IsTruncated"):
            return out
        token = page.get("NextContinuationToken")


@API.route("GET", "/account/campaigns")
def account_campaigns(request: Request) -> dict:
    """The campaigns this account keeps, newest first, and how much room is left."""
    user_id = account_owner(request)
    rows = campaign_rows(user_id)
    rows.sort(key=lambda row: float(row.get("updated") or 0), reverse=True)
    keep = ("title", "goal", "status", "created", "updated", "rev", "bytes", "writer",
            "committed")
    return {
        "campaigns": [{"id": str(row["sk"])[len("CAMPAIGN#"):],
                       **{name: row.get(name, "") for name in keep}} for row in rows],
        "usage": usage_of(rows, account_limit(request)),
        # The server's clock, so "was it saved a moment ago" is judged against
        # the clock that wrote `committed`, not a laptop's.
        "now": now(),
    }


@API.route("POST", "/account/campaigns/{campaign_id}/tickets")
def account_tickets(request: Request) -> dict:
    """Permission to upload named objects, each no larger than it was said to be."""
    user_id = account_owner(request)
    campaign_id = campaign_of(request)
    account_store()
    asked = json_body(request).get("objects")
    if not isinstance(asked, list) or not asked:
        raise ApiError("objects must be a list of {name, bytes}", 400)
    if len(asked) > TICKET_OBJECTS:
        raise ApiError(f"at most {TICKET_OBJECTS} objects at a time", 400)

    wanted, total = [], 0
    for entry in asked:
        name = str((entry or {}).get("name", ""))
        size = (entry or {}).get("bytes")
        if not CAMPAIGN_OBJECT.fullmatch(name):
            raise ApiError(f"{name[:60]!r} is not a name a campaign may keep", 400)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ApiError("bytes must be a whole number", 400)
        if size > MAX_OBJECT_BYTES:
            raise ApiError(f"{name} is {size // 1024 // 1024} MB; one object may be at "
                           f"most {MAX_OBJECT_BYTES // 1024 // 1024} MB", 413)
        wanted.append((name, size))
        total += size

    rows = campaign_rows(user_id)
    limit = account_limit(request)
    used = usage_of(rows, limit)
    known = {row["sk"] for row in rows}
    if "CAMPAIGN#" + campaign_id not in known and len(rows) >= CAMPAIGNS_PER_ACCOUNT:
        raise ApiError(f"an account may keep {CAMPAIGNS_PER_ACCOUNT} campaigns. Delete "
                       "some you no longer need.", 413)
    if used["bytes"] + total > limit:
        raise ApiError(
            f"this would take the account to {(used['bytes'] + total) // 1024 // 1024} MB "
            f"of its {limit // 1024 // 1024} MB. Delete campaigns you no longer need; "
            "nothing was saved by this request.", 413)

    prefix = campaign_prefix(user_id, campaign_id)
    posts = []
    for name, size in wanted:
        # No Content-Type condition, so the browser must not send the field;
        # S3 refuses an input field its policy does not mention.
        made = client("s3").generate_presigned_post(
            Bucket=setting("BUCKET"), Key=prefix + name,
            Conditions=[["content-length-range", 0, size]],
            ExpiresIn=number("LINK_SECONDS", 300))
        posts.append({"name": name, "url": made["url"], "fields": made["fields"]})
    return {"posts": posts, "usage": used}


OUTCOME_CHARS = 1200


def outcome_text(said) -> str:
    """The page's few facts about a chat, as compact JSON, or nothing if too big."""
    if not isinstance(said, dict):
        return ""
    text = json.dumps(said, separators=(",", ":"), ensure_ascii=False)
    return text if len(text) <= OUTCOME_CHARS else ""


@API.route("POST", "/account/campaigns/{campaign_id}/commit")
def account_commit(request: Request) -> dict:
    """Record that a campaign's objects are all there, and how big they truly are."""
    user_id = account_owner(request)
    campaign_id = campaign_of(request)
    table, _ = account_store()
    prefix = campaign_prefix(user_id, campaign_id)
    objects = listed(prefix)
    names = {item["Key"][len(prefix):] for item in objects}
    if "state.json" not in names:
        raise ApiError("state.json has to be uploaded before a campaign is committed", 400)
    size = int(sum(int(item.get("Size") or 0) for item in objects))

    said = json_body(request)

    def text(name, limit):
        return str(said.get(name) or "")[:limit]

    def number_of(name):
        try:
            return float(said.get(name) or 0)
        except (TypeError, ValueError):
            return 0.0

    row = {
        "title": text("title", 120), "goal": text("goal", 300), "status": text("status", 24),
        "writer": text("writer", 40), "created": number_of("created"),
        "updated": number_of("updated"), "rev": int(number_of("rev")),
        "bytes": size, "committed": now(),
    }
    outcome = outcome_text(said.get("outcome"))
    if outcome:
        row["outcome"] = outcome
    client("dynamodb").put_item(TableName=table, Item={
        "pk": {"S": "ACCOUNT#" + user_id}, "sk": {"S": "CAMPAIGN#" + campaign_id},
        **dict_to_item(row)})
    return {"id": campaign_id, "bytes": size, "committed": row["committed"],
            "usage": usage_of(campaign_rows(user_id), account_limit(request))}


@API.route("GET", "/account/campaigns/{campaign_id}")
def account_campaign(request: Request) -> dict:
    """Every object a campaign has, each with a short-lived link to read it."""
    user_id = account_owner(request)
    campaign_id = campaign_of(request)
    account_store()
    prefix = campaign_prefix(user_id, campaign_id)
    objects = listed(prefix)
    if not objects:
        raise ApiError("this account has no such campaign", 404)
    return {"id": campaign_id, "objects": [
        {"name": item["Key"][len(prefix):], "bytes": int(item.get("Size") or 0),
         "url": presign(item["Key"])} for item in objects]}


@API.route("POST", "/account/campaigns/{campaign_id}/delete")
def account_campaign_delete(request: Request) -> dict:
    """Remove a campaign from the account: every object, then its index row."""
    user_id = account_owner(request)
    campaign_id = campaign_of(request)
    table, _ = account_store()
    prefix = campaign_prefix(user_id, campaign_id)
    objects = listed(prefix)
    for start in range(0, len(objects), 1000):
        client("s3").delete_objects(Bucket=setting("BUCKET"), Delete={
            "Objects": [{"Key": item["Key"]} for item in objects[start:start + 1000]]})
    client("dynamodb").delete_item(TableName=table, Key={
        "pk": {"S": "ACCOUNT#" + user_id}, "sk": {"S": "CAMPAIGN#" + campaign_id}})
    return {"deleted": campaign_id, "objects": len(objects)}


def pref_problem(values) -> str:
    if not isinstance(values, dict):
        return "values must be an object"
    if len(values) > PREF_COUNT:
        return f"at most {PREF_COUNT} settings"
    for name, value in values.items():
        if not (name in PREF_NAMES or name.startswith(PREF_PREFIXES)):
            return f"{str(name)[:60]!r} is not a setting that is kept"
        if not isinstance(value, str) or len(value) > PREF_VALUE_LENGTH:
            return "each setting must be text of at most %d characters" % PREF_VALUE_LENGTH
    return ""


@API.route("GET", "/account/prefs")
def account_prefs(request: Request) -> dict:
    user_id = account_owner(request)
    table, _ = account_store()
    found = client("dynamodb").get_item(
        TableName=table, Key={"pk": {"S": "ACCOUNT#" + user_id}, "sk": {"S": "PREFS"}}
    ).get("Item")
    item = item_to_dict(found) if found else {}
    return {"values": item.get("values") or {}, "updated": item.get("updated") or 0}


@API.route("POST", "/account/prefs/save")
def account_prefs_save(request: Request) -> dict:
    """Replace the kept settings. The whole object, so removing one is saving without it."""
    user_id = account_owner(request)
    table, _ = account_store()
    values = json_body(request).get("values")
    wrong = pref_problem(values)
    if wrong:
        raise ApiError(wrong, 400)
    stamp = now()
    client("dynamodb").put_item(TableName=table, Item={
        "pk": {"S": "ACCOUNT#" + user_id}, "sk": {"S": "PREFS"},
        **dict_to_item({"values": values, "updated": stamp})})
    return {"updated": stamp}


class StoredJob:
    """What build_fold_spec() expects, backed by DynamoDB and S3.

    It wants a local Job: a spec, an id, a list of designs and a file on disk
    per design. Three of those are in the record; the fourth is fetched and
    written to the Lambda's own /tmp, which is why this is a class and not a
    dict.
    """

    def __init__(self, item: dict):
        self.item = item
        self.id = item.get("job_id", "")
        self.designs = item.get("designs") or []
        self.spec = json.loads(get_object(item["spec_key"]).decode("utf-8"))

    def design_path(self, index: int):
        from pathlib import Path

        if index < 0 or index >= len(self.designs):
            return None
        key = self.designs[index].get("key")
        if not key:
            return None
        path = Path("/tmp") / ("fold_%s_%03d.pdb" % (self.id, index))
        path.write_bytes(get_object(key))
        return path


# ------------------------------------------------------------ the lambda edge


def caller(request: Request) -> str:
    """Who is asking, according to the token API Gateway already checked.

    The JWT authorizer runs before this function does, so a request that got
    here has a valid, unexpired token from the one user pool. Nothing here
    parses a token; if the claim is missing, that is a misconfigured route, not
    an anonymous user, and it should fail loudly.
    """
    user_id = (request.context or {}).get("user_id") or ""
    if not user_id:
        raise ApiError("this route needs a signed-in user", 401)
    return user_id


def whole(text: str, what: str) -> int:
    try:
        return int(text)
    except (TypeError, ValueError) as error:
        raise ApiError(f"{what} must be a number", 400) from error


def claims(event: dict) -> dict:
    context = (event.get("requestContext") or {}).get("authorizer") or {}
    return (context.get("jwt") or {}).get("claims") or {}


def to_request(event: dict) -> Request:
    """An API Gateway v2 event as the Request the routers already understand."""
    http = (event.get("requestContext") or {}).get("http") or {}
    path = event.get("rawPath") or http.get("path") or "/"

    # With a named stage the stage is part of the path and is not part of any
    # route. $default, which is what the stack uses, leaves the path alone.
    stage = (event.get("requestContext") or {}).get("stage") or ""
    if stage and stage != "$default" and path.startswith("/" + stage):
        path = path[len(stage) + 1:] or "/"

    body = event.get("body") or b""
    if isinstance(body, str):
        body = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode("utf-8")

    return Request(
        method=(http.get("method") or event.get("httpMethod") or "GET").upper(),
        path=path,
        query=dict(event.get("queryStringParameters") or {}),
        body=body,
        context={
            "user_id": claims(event).get("sub", ""),
            # Carried for one purpose: deciding whether this caller is an
            # owner of the deployment or a guest on it. See `tier_of`.
            "email": claims(event).get("email", ""),
            "email_verified": claims(event).get("email_verified", False),
            "event": event,
        },
    )


def reply(body: bytes, status: int, content_type: str = "application/json") -> dict:
    # No CORS headers. The HTTP API adds them from its own configuration, and a
    # second Access-Control-Allow-Origin is not a stricter one -- the browser
    # rejects the pair outright.
    return {
        "statusCode": status,
        "headers": {"content-type": content_type, "cache-control": "no-store"},
        "body": body.decode("utf-8"),
        "isBase64Encoded": False,
    }


def waker(event, context=None):
    """Every five minutes: is there work, and is there anything to do it?

    A safety net, not the mechanism. Submitting a job starts a machine itself;
    this is for the case where that call failed -- a throttle, no capacity at
    the time, a start quota that has since reset -- and a job would otherwise
    sit on the queue until somebody noticed.

    It launches under the same lock as everything else, so a run that overlaps
    with somebody pressing Start cannot produce two machines.

    One pass per fleet, cards first, because the two queues are separate and a
    machine of one kind draining its own queue says nothing about the other's.
    There is one asymmetry, and it is the same one everywhere else: a GPU
    machine drains the CPU queue too, so a stage-three job waiting there needs
    no machine started if a card is already up.
    """
    out = {"waiting": 0, "launched": False, "fleets": {}}
    for one in FLEETS:
        if not fleet_ready(one):
            continue
        report = wake_one(one)
        out["fleets"][one] = report
        if report.get("waiting"):
            out["waiting"] = out["waiting"] + report["waiting"]
        if report.get("launched"):
            out["launched"] = True
    # The GPU fleet's own answer, at the top level, exactly as this route has
    # always reported it: the schedule is the same, the log lines are the
    # same, and anything reading this reply expects those keys.
    out.update({key: value for key, value in out["fleets"].get(GPU_FLEET, {}).items()
                if key in ("state", "error")})
    return out


def wake_one(of: str) -> dict:
    """The five-minute rule for one fleet."""
    try:
        # `ApproximateNumberOfMessages` is the depth of the queue. The name
        # this asked for until 2026-11-28 -- `ApproximateNumberOfMessagesVisible`
        # -- does not exist in SQS, so every call raised InvalidAttributeName,
        # the handler below logged it and returned "nothing waiting", and this
        # waker never started a machine in its life. A job submitted with no
        # machine up simply sat in the queue until somebody noticed and pressed
        # Start. `tools/fake_aws.py` returned the invented name too, which is
        # why the checks all passed.
        attributes = client("sqs").get_queue_attributes(
            QueueUrl=queue_url(of),
            AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]
        waiting = int(attributes.get("ApproximateNumberOfMessages", 0))
    except Exception as error:
        print(f"[waker] could not read the {of} queue: {error}", flush=True)
        return {"waiting": None, "launched": False}

    if not waiting:
        return {"waiting": 0, "launched": False}

    found = read_machine(of)
    if live(found["state"]):
        return {"waiting": waiting, "launched": False,
                "state": found["state"].get("state")}

    # A card can run anything on the CPU queue, so one that is already up and
    # draining that lane is the answer to work waiting there -- and starting a
    # cardless machine beside it would be a second bill for work that is
    # already being picked up. `takes_work` is what keeps this honest about a
    # card that booted before the lane existed.
    if of == CPU_FLEET:
        card = read_machine(GPU_FLEET)["state"]
        if live(card) and takes_work(GPU_FLEET, card, CPU_FLEET):
            return {"waiting": waiting, "launched": False, "state": "served by the gpu"}

    # What the jobs that could not start a machine said they needed. Empty
    # when nothing recent was noted, which means the default -- the same thing
    # this did before a machine could be more than one shape.
    kind = wanted_gpu(of)
    print(f"[waker] {waiting} job(s) waiting on the {of} queue and no machine; "
          f"starting {kind or default_for(of)}", flush=True)
    try:
        # Charged to the machine rather than to a person: nobody pressed
        # anything, and the global launch cap still applies.
        start_machine(WAKER, kind or default_for(of))
    except ApiError as error:
        print(f"[waker] could not start one: {error}", flush=True)
        return {"waiting": waiting, "launched": False, "error": str(error)}
    return {"waiting": waiting, "launched": True}


def handler(event, context=None):
    """The Lambda entry point, shared by all three functions.

    Which routes this copy serves comes from PROTEINCAD_FUNCTION, and so do the
    permissions on its role. Keeping both lists means a request that reaches the
    wrong function is refused by the router rather than by a call it has no
    permission to make -- the same answer, from the layer that can explain it.
    """
    which = setting("FUNCTION", "api")
    router = ROUTERS.get(which)
    if router is None:
        return reply(json.dumps({"error": f"PROTEINCAD_FUNCTION={which!r} is not one of "
                                          f"{', '.join(sorted(ROUTERS))}"}).encode(), 500)

    request = to_request(event)
    try:
        response = router.dispatch(request)
    except ApiError as error:
        return reply(json.dumps({"error": str(error)}).encode("utf-8"), error.status)
    except Exception as error:  # a handler blew up: report it, keep serving
        import traceback

        traceback.print_exc()
        return reply(json.dumps({"error": f"{type(error).__name__}: {error}"}).encode(), 500)
    return reply(response.body, response.status, response.content_type)
