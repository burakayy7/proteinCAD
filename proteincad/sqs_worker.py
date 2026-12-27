"""The machine side: take one job off the queue, run it in a container, put the
results in the bucket.

Runs on the EC2 instance as a systemd service. Nothing reaches it from the
internet -- its security group has no inbound rules at all -- so the only way to
give it work is to put a message on the queue, and the only thing that can do
that is the submit Lambda, on behalf of a signed-in user.

    SQS  ──►  claim in DynamoDB  ──►  docker run  ──►  S3  ──►  DynamoDB

WHAT RUNS THE MODEL
-------------------
Not this process. This process owns the AWS credentials, and the model is
several hundred megabytes of other people's research code; those two should not
be the same process. So the model runs in a container with `--network=none` and
no credentials of any kind, talking to the outside world through one bind-
mounted directory. If a model run were ever made to execute something it
should not, it would find no network, no instance role, no metadata service and
a read-only filesystem.

RETRIES, AND WHY THERE ARE ALMOST NONE
--------------------------------------
A queue that retries is the usual default and the wrong one here. A job that
fails because the spec asks for something impossible will fail again the same
way, and each attempt costs an hour of a card that bills by the second. So:

    the container exits non-zero, or times out  ->  the job is failed and the
                                                    message is DELETED
    this process dies mid-job                   ->  the message is left, the
                                                    visibility timeout lapses,
                                                    SQS hands it back

Only the second is a retry, and it is the only one worth having. The dead
letter queue therefore collects exactly one kind of thing: a message that has
killed this worker twice, which is the thing worth looking at by hand.

TWO SHAPES OF MACHINE
---------------------
The same process runs on both, and `PROTEINCAD_FLEET` is the whole of the
difference:

    gpu   drains its own lane and the CPU lane as well, because it can run
          anything on either and run it faster. Hands the card to the
          container. Downloads weights when a job needs them.
    cpu   drains only the CPU lane, which is where stage three (PLACER) waits.
          No `--gpus` flag, because there is no card and the nvidia runtime
          would refuse the run. No weights at all: PLACER's are in its own
          repository and travel in the image, which is why a cardless machine
          can be useful the minute it boots.

Nothing else here knows which it is. Same image, same claim, same heartbeat,
same shutdown.

WEIGHTS ARRIVE WHEN THEY ARE WANTED
-----------------------------------
This machine is created for a job and destroyed after one, so it starts with no
weights at all -- only a container image. Models come from the bucket on
demand: because somebody pressed Download, or because a job needs one and
nobody did. Each file is checked against a SHA-256 in weights/manifest.json
before it is used, because a truncated checkpoint that loads and produces
nonsense is a far worse failure than one that stops here.

That is what the machine record in DynamoDB is for. This process writes what it
is doing into it -- booting, ready, downloading, how many bytes of how many --
and the panel reads it. Nothing about a machine that does not exist most of the
time can be discovered by asking EC2.

STOPPING
--------
Nothing else turns this machine off, and nothing else can: no role in the
account has StopInstances or TerminateInstances. When the queue has been empty
and nothing has run for PROTEINCAD_IDLE_MINUTES, this process runs
`shutdown -h now`, and the launch template's InstanceInitiatedShutdownBehavior
turns that into a termination. The instance, its disk and its downloaded
weights all cease to exist, which is the point: idle costs nothing because
there is nothing.

    PROTEINCAD_QUEUE           queue url: this machine's own lane
    PROTEINCAD_ALSO_QUEUES     comma-separated, other lanes this machine will
                               take work from as well. A GPU machine is given
                               the CPU lane here, because it can run anything
                               waiting on it and run it faster; a CPU machine
                               is given nothing.
    PROTEINCAD_FLEET           `gpu` or `cpu`: which machine this is. Decides
                               the record it writes, whether it downloads
                               weights at all, and whether the container is
                               given the card.
    PROTEINCAD_TABLE           DynamoDB table
    PROTEINCAD_BUCKET          S3 bucket
    PROTEINCAD_IMAGE           the model image: a tag or, better, a digest
    PROTEINCAD_INSTANCE        this instance (default: ask the metadata service)
    PROTEINCAD_REGION          region for the clients
    PROTEINCAD_WORK            scratch directory        (/mnt/fast/work)
    PROTEINCAD_WEIGHTS         where models land        (/mnt/fast/weights)
    PROTEINCAD_JOB_TIMEOUT     seconds per job                        (3600)
    PROTEINCAD_JOB_MEMORY      container memory limit                 (12g)
    PROTEINCAD_IDLE_MINUTES    idle before shutting down; 0 never       (20)
    PROTEINCAD_BOOT_MODE       classic or split: how this machine was booted.
                               classic is one image with everything in it and
                               nothing here consults a pack at all      (classic)
    PROTEINCAD_IMAGE_CORE      the small image, in split mode
    PROTEINCAD_CONTROL         where flags for the root helper go; empty when
                               there is no helper
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from .cloud_api import (
    ABSENT, CANCELLED, CPU_FLEET, DONE, DOWNLOADING, FAILED, FLEETS, GONE, GPU_FLEET,
    QUEUED, READY, RUNNING, WANTED,
    _is_conditional, client, code_version, item_to_dict, job_key, machine_key,
    model_key, number, queue_url, read_machine, set_fields, setting,
)
from . import colab_worker
from .colab_worker import (BOLTZ2_MOLS_DIR, BOOT_MODES, DEFAULT_BOOT_MODE, MODELS_BY_ID,
                            RFAA_CACHE_DIRS, RPXDOCK_MODELS, boltz_model_of, folder_of,
                            kind_of, models_for,
                            needs_gpu, pack_for, resolve_folder, resolve_sequencer,
                            sequencer_of)
from .design import count_atoms

# How long a heartbeat may be stale before another worker may take the job.
# Well inside the queue's visibility timeout, so a message is never handed back
# while the worker holding it is still alive.
STALE_AFTER = 180

# SQS long poll. This is also how long a Download press waits before anything
# happens: the loop services downloads, then blocks here, so a button pressed
# one moment after the block started is not noticed until it ends. Twenty
# seconds of a row that says "queued" and a bar that is not moving reads as a
# button that did nothing -- which is what it was. Five costs four times the
# ReceiveMessage calls on one worker that only exists while it is working,
# which is pennies a month, and is the difference between "queued" being a
# blink and being long enough to press again.
POLL_SECONDS = 5
HEARTBEAT = 30

# The dead-man switch, in minutes.
#
# One thing ends a GPU machine: this worker running `shutdown -h now`. Nothing
# in the account may terminate an instance, which is the property that makes
# the whole design safe -- and the hole in it is a machine where this process
# never starts. A boot that hangs somewhere its script did not anticipate
# leaves an instance with no worker, no shutdown and no way for the panel even
# to see it: invisible, immortal, and billing by the second.
#
# So the instance schedules its own death at boot, before anything that could
# hang, and a living worker keeps pushing it back. Ninety minutes is past any
# single job (the timeout is sixty) plus a boot, so a healthy machine always
# ends by one of the ordinary routes long before this fires.
DEADMAN_MINUTES = 90
# How often to push it back. Far enough inside the window that losing one push
# to a slow DynamoDB call or a long download changes nothing.
DEADMAN_EVERY = 600

# How often the machine record is updated while a model is arriving. A boto3
# progress callback fires per chunk -- thousands of times for eight gigabytes --
# and a DynamoDB write per chunk would cost more than the download.
PROGRESS_EVERY = 1.0

MANIFEST = "weights/manifest.json"
# How soon a model the manifest does not list is looked for again.
MANIFEST_RECHECK = 30.0


def say(message: str) -> None:
    print(f"[worker] {message}", flush=True)


def sha256_of(path: Path, block: int = 4 * 1024 * 1024) -> str:
    """Hash a file that may be eight gigabytes, without holding it in memory.

    Done after the download rather than during it because a multipart transfer
    writes its parts out of order, so there is no stream to hash as it goes.
    Reading it back off the instance store costs a few seconds and is the
    entire cost of knowing the weights are the weights.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(block), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------- the machine


def instance_id() -> str:
    """Which instance this is.

    Configured if the stack said so, and otherwise asked of the metadata
    service -- IMDSv2, because the instance requires it and the hop limit is
    one, which is also why no container can ask the same question.
    """
    configured = setting("INSTANCE")
    if configured:
        return configured
    found = metadata("instance-id")
    if not found:
        say("could not ask the metadata service which instance this is")
    return found


def metadata(path: str) -> str:
    """One field from the instance metadata service, or "" if it will not say.

    IMDSv2, because the instance requires it and the hop limit is one -- which
    is also why no container can ask the same question.
    """
    try:
        token = urllib.request.urlopen(urllib.request.Request(
            "http://169.254.169.254/latest/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=2).read().decode()
        return urllib.request.urlopen(urllib.request.Request(
            f"http://169.254.169.254/latest/meta-data/{path}",
            headers={"X-aws-ec2-metadata-token": token}), timeout=2).read().decode().strip()
    except Exception as error:
        say(f"could not read {path} from the metadata service: {error}")
        return ""


# argparse's exit code for an argument it does not recognise. The container
# answering this is evidence about the container; docker failing to start it is
# not, and the two used to be one empty field. See image_report.
PREDATES_REPORT = 2

# What goes in the record when it answers that way. A value rather than a
# blank, so that blank keeps its one meaning: nobody got an answer, and nothing
# is being claimed.
OLDER_THAN_REPORT = "older than --report"


def image_report(image: str, timeout: int = 120) -> dict:
    """What the model image is, asked of the image rather than assumed.

    The image is built by its own step -- `deploy/aws/worker/build.sh image`,
    which `cdk deploy` does not do -- so it can be any age at all relative to
    the code in this process. Until now that was only discoverable after a job:
    a finished one carries `worker`, the fingerprint of the model code that ran
    it, and comparing those is what `colab_worker.worker_mismatch` is for. The
    gap was everything before the job. An RFdiffusionAA job was accepted,
    started a card, downloaded 1.3 GB of the right weights and was refused by a
    container built before that engine existed -- for the absence of a
    checkpoint belonging to a different engine. Every part of that was paid
    for, and the panel said the engine was available throughout.

    So the image is asked at startup, once, and the answer goes in the machine
    record where the API, the panel and the agent can read it before anybody
    submits anything. Two fields, because two questions:

      build     the fingerprint of the model code in there, comparable with
                the `worker` a job reports and with this deployment's own;
      engines   which engines it has an environment for -- which is not the
                engine *table*, because `--build-arg WITH_RFAA=0` and friends
                ship an image that lists a model and cannot run it.

    Best-effort, exactly like `gpu_report`: an image that will not answer gets
    an empty field and a line in the log, never a refusal to start. An empty
    answer is itself informative -- an image too old to have `--report` exits 2
    on the flag -- and the API reads "would not say" as "not this build",
    which is the same rule `worker_mismatch` already applies to a job.
    """
    out: dict = {}
    try:
        answer = subprocess.run(
            # --pull=never because the boot script has already pulled this
            # image and failed the boot if it could not; a probe that could
            # reach for a registry is a probe that can hang at startup. And no
            # network, like every other container here: it reads two constants
            # out of a file it already has.
            ["docker", "run", "--rm", "--pull=never", "--network", "none",
             "--entrypoint", "python3", image, "/app/model_runner.py", "--report"],
            capture_output=True, text=True, timeout=timeout)
        if answer.returncode == PREDATES_REPORT:
            # The container ran and argparse rejected the flag, which is the
            # one non-zero code that is itself an answer: a copy that cannot
            # say what it is predates the asking, so it is not this build.
            # Recorded as a value rather than left empty, because empty has to
            # keep meaning "nobody got an answer" -- see below.
            say("the model image does not understand --report, so it was built "
                "before this deployment: " + (answer.stderr or "").strip()[-160:])
            out["image_build"] = OLDER_THAN_REPORT
            return out
        if answer.returncode != 0:
            # Docker itself could not run it -- no such image locally, a daemon
            # that is not up, a flag this version has never heard of. That says
            # nothing about the image, and claiming a stale one would send
            # somebody into a thirty-five-minute build they do not need. So
            # nothing is written and the API makes no claim.
            say("could not ask the model image what it is, so nothing is claimed "
                f"about it (docker exit {answer.returncode}): "
                + (answer.stderr or answer.stdout or "").strip()[-200:])
            return out
        said = json.loads((answer.stdout or "").strip().splitlines()[-1])
        out["image_build"] = str(said.get("worker") or "")
        engines = [str(name) for name in (said.get("engines") or [])]
        # A comma-joined string rather than a list: DynamoDB would take either,
        # and every other field in this record is a scalar the panel reads
        # straight through. See cloud_api.image_engines, which splits it.
        out["image_engines"] = ",".join(engines)
        # The stages that are not engines. An image too old to say is an image
        # too old to have them.
        out["image_tools"] = ",".join(str(name) for name in (said.get("tools") or [])) or "none"
        say(f"the model image holds model code {out['image_build']} and can run "
            + (", ".join(engines) if engines else "no engine it will admit to"))
    except Exception as error:
        say(f"could not ask the model image what it is: {error}")
    return {key: value for key, value in out.items() if value}


def gpu_report(cards: bool = True) -> dict:
    """What card this machine actually has, asked of the driver.

    The host has the NVIDIA driver and `nvidia-smi` -- that is most of why the
    Deep Learning Base AMI is the AMI -- so this is answerable without starting
    a container, and it is the only answer that is a fact rather than an
    expectation. The instance type says what was ordered; this says what
    arrived, and the two are worth being able to disagree.

    Everything here is best-effort. A machine that cannot name its own GPU is
    still a machine that can run jobs, so a failure is an empty field and a
    line in the log, never a refusal to start.
    """
    out = {"instance_type": metadata("instance-type")}
    if not cards:
        # Not a failure to report: this machine was asked for without a card,
        # `nvidia-smi` is not installed on it and would say nothing useful if
        # it were. Saying so here keeps the boot log of a CPU machine free of
        # a line that reads like a broken driver.
        say("this machine has no GPU, which is what it was started as: "
            f"{out['instance_type'] or 'instance type unknown'}")
        return {key: value for key, value in out.items() if value}
    try:
        answer = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,compute_cap,memory.total",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=20)
        first = (answer.stdout or "").strip().splitlines()
        if answer.returncode == 0 and first:
            parts = [piece.strip() for piece in first[0].split(",")]
            out["gpu_name"] = parts[0] if parts else ""
            # "8.9", the way engine_arch_problem wants to read it back.
            out["gpu_capability"] = parts[1] if len(parts) > 1 else ""
            out["gpu_memory"] = parts[2] if len(parts) > 2 else ""
        else:
            say(f"nvidia-smi said nothing useful: {(answer.stderr or '').strip()[:200]}")
    except Exception as error:
        say(f"could not ask nvidia-smi what this card is: {error}")
    return {key: value for key, value in out.items() if value}


def check_image(image: str) -> str:
    """Refuse to run anything but a pinned image.

    `latest` means "whatever was pushed most recently", which on a box that
    boots when a job arrives means a job can silently run code nobody chose. A
    digest is better than a tag and both are better than this.
    """
    image = (image or "").strip()
    if not image:
        raise SystemExit(
            "PROTEINCAD_IMAGE is not set. It is written at boot from the SSM parameter "
            "the image build pins, so an empty one means that build has never run: "
            "deploy/aws/worker/build.sh image")
    if image.endswith(":latest") or image == "latest":
        raise SystemExit(
            f"PROTEINCAD_IMAGE is {image!r}. This worker will not run `latest`: a machine "
            "created on demand would pick up whatever happened to be pushed last. "
            "deploy/aws/worker/build.sh image pins a digest.")
    return image


# ------------------------------------------------------------------ the work


# Every directory made inside a job's own directory before the container
# starts, and the reason none of them is left to docker: the daemon creates a
# missing bind-mount source itself, as root, because the daemon is root. This
# process is not -- it runs as a system account -- so a directory it did not
# make arrives in the container owned by root and mounted rw, and the first
# write into it fails with EACCES. That is the same job failing with a less
# honest error than the one being fixed.
#
# Named here rather than written inline so that `container_command` and this
# list can be checked against each other: a mount added to one and not the
# other is exactly the bug above.
#
# The last two are RFdiffusionAA's schedule caches, which it keeps inside its
# own read-only checkout and cannot be told to keep anywhere else.
WORK_DIRS = ("designs", "tmp", "cache", "home", "schedules",
             *(f"rfaa-{cache}" for cache in RFAA_CACHE_DIRS))


class Worker:
    def __init__(self, run_container=None, sleep=time.sleep, clock=time.time,
                 shutdown=None, download=None, deadman=None, ask_image=None,
                 docker=None):
        self.queue = setting("QUEUE")
        # Which machine this is, and therefore which record it writes, whether
        # it has weights to fetch and whether the container is handed a card.
        # From the environment rather than from the hardware: the launch
        # template that made this machine is what decided, and a machine that
        # guessed differently from the Lambda that started it would write its
        # state into the other fleet's record.
        self.fleet = setting("FLEET", GPU_FLEET)
        if self.fleet not in FLEETS:
            raise SystemExit(
                f"PROTEINCAD_FLEET={self.fleet!r} is not one of {', '.join(FLEETS)}. "
                "It is written by the launch template's boot script; an empty one "
                "means the GPU fleet, which is what every machine before there were "
                "two was.")
        self.cards = self.fleet != CPU_FLEET
        # Every lane this machine will take work from, its own first. A GPU
        # machine can run anything on the CPU lane and run it in a fiftieth of
        # the time, so leaving that lane to the cardless machines would be
        # paying for a second machine to do work the first one is idle
        # through. A CPU machine is given nothing extra: everything on the GPU
        # lane needs a card it has not got.
        #
        # Built from the fleet settings the boot script wrote -- the same
        # names the Lambda uses -- rather than from a list of urls of its own,
        # so a machine cannot be told about a queue without being told which
        # fleet it belongs to. A lane whose url was not written is a fleet
        # this deployment has not got.
        self.lanes = [self.fleet]
        self.queues = [self.queue]
        if self.cards:
            for name in FLEETS:
                url = queue_url(name)
                if name != self.fleet and url and url not in self.queues:
                    self.lanes.append(name)
                    self.queues.append(url)
        self.table = setting("TABLE")
        self.bucket = setting("BUCKET")
        self.image = check_image(setting("IMAGE"))
        self.instance = instance_id()
        self.work_root = Path(setting("WORK", "/mnt/fast/work"))
        # How this machine came up. Anything this does not recognise is the old
        # way, which is the answer that always works.
        self.core_image = setting("IMAGE_CORE").strip()
        self.boot_mode = setting("BOOT_MODE", DEFAULT_BOOT_MODE).strip().lower()
        if self.boot_mode not in BOOT_MODES or not self.core_image:
            self.boot_mode = DEFAULT_BOOT_MODE
        self.split = self.boot_mode == "split"
        if self.split:
            check_image(self.core_image)
        self.control = setting("CONTROL").strip()
        self.weights = Path(setting("WEIGHTS", "/mnt/fast/weights"))
        self.timeout = number("JOB_TIMEOUT", 3600)
        self.memory = setting("JOB_MEMORY", "12g")
        self.idle_seconds = number("IDLE_MINUTES", 20) * 60

        # Injected so the checks can drive a whole job -- and a whole machine
        # lifetime -- without Docker, an instance, an hour to wait in, or the
        # ability to turn the test runner's computer off.
        self._run_container = run_container or self._docker
        self._download = download or self._s3_download
        self.shutdown = shutdown or self._poweroff
        self._reschedule = deadman or self._schedule_poweroff
        self._deadman_at = 0.0
        self._sleep = sleep
        self._clock = clock

        self._manifest = None
        # When it was read, so a model it does not list can be asked about again
        # without asking every time. See `manifest_entry`.
        self._manifest_at = 0.0
        # Why the last attempt to say what the bucket holds failed, and when, so a
        # manifest that is not there is asked about once in a while and not on
        # every beat of an idle loop. See `published_names`.
        self._published_error = ""
        self._published_error_at = 0.0
        # Why each model that was asked for and not fetched was not, in the
        # words the fetch failed with. The job's error is built from this, so
        # the person who asked reads the reason where the job is.
        self._fetch_failed: dict = {}
        # What the image said it has besides engines. Empty is "has not said".
        self.tools: list = []
        self._model_locks: dict = {}
        self._locks_guard = threading.Lock()

        # Asking the image what it is starts a container, so it is injected
        # like `run_container` and `download` rather than called straight out
        # of the module: the checks drive the announce without a docker.
        self._ask_image = ask_image or image_report
        # And so is asking docker for an image that is not here.
        self._docker_cli = docker or self._run_docker

        self.last_worked = clock()
        self.stopped = False

    # -- the loop ---------------------------------------------------------

    def run(self, rounds=None) -> None:
        say(f"draining {', '.join(self.queues)}")
        say(f"model image {self.image}")
        # What card this is. Read here rather than in __init__ so that a
        # driver still settling during boot has had the whole boot to do it,
        # and announced with READY rather than separately so the panel learns
        # the hardware in the same write that tells it the machine is usable.
        hardware = gpu_report(self.cards)
        if hardware:
            say("this machine is " + ", ".join(f"{k}={v}" for k, v in hardware.items()))
        # What this machine is actually draining, written down where the API
        # can read it. Not decoration: a machine created before the CPU lane
        # existed drains one queue for the rest of its life, and the API has
        # to be able to tell that from a machine that drains both -- otherwise
        # a stage-three job waits on a lane nothing is watching while the
        # panel insists there is a machine up. See `takes_work`.
        hardware["lanes"] = ",".join(self.lanes)
        # And which model image it will run them with. Here rather than in
        # __init__ for the same reason the card is: this starts a container,
        # and at this point the image has been pulled and docker is up. A
        # couple of seconds, once per machine, against a paid job refused by
        # an image that was never going to be able to run it.
        hardware.update(self._ask_image(self.core_image if self.split else self.image))
        self.tools = [name for name in hardware.get("image_tools", "").split(",") if name]
        if self.split:
            # What the core image said it holds is not what this machine can
            # run: the rest is one download away. No list is no evidence, and
            # nothing is greyed on it.
            hardware["image_engines"] = ""
        hardware["boot_mode"] = self.boot_mode
        hardware["boot_times"] = setting("BOOT_TIMES")
        # Clears the boot stage as well as setting the state: a machine that is
        # ready is not still "downloading the model software".
        self.announce(READY, stage="", step=0, steps=0, **hardware)
        if self.cards:
            # Nothing to reconcile on a machine with no weights. PLACER's are
            # in the image, so a cardless machine owns no model records and
            # must not write any: they belong to the GPU machine's disk, and
            # correcting them from here would describe somebody else's.
            self.reconcile_models()
        turn = 0
        while rounds is None or turn < rounds:
            turn += 1
            self.push_deadman()
            # Somebody may have pressed Download while nothing was queued, and
            # that is the whole point of the button: get the weights in place
            # before there is a job waiting on them.
            found = self.serve_downloads()
            # Asked to stand down. Checked here, between jobs, because that is
            # the only place it can be honoured without interrupting one -- and
            # shut_down() stays up if anything is waiting on the queue, so the
            # worst a retire can do to somebody else is make them wait for a
            # new machine rather than lose a design to this one.
            if self.asked_to_retire(found):
                self.shut_down("asked to retire -- shutting down")
                if self.stopped:
                    return
            message = self.receive()
            if message is not None:
                self.last_worked = self._clock()
                with self.beating():
                    self.handle(message)
                self.last_worked = self._clock()
                continue
            if self.time_to_stop():
                self.shut_down()
                return

    def receive(self):
        """One message from the first lane that has one, own lane first.

        The long poll is spent on this machine's own queue and the others are
        asked without waiting -- so a GPU machine prefers design work, and
        looks at the CPU lane in the gap between one five-second poll and the
        next. Preferring the other way round would mean a card spending its
        minutes on arithmetic eight cores could have done.

        Returned with the queue it came from, because deleting a message
        against the wrong queue silently does nothing and the job would be run
        again when the visibility timeout lapsed.
        """
        for index, url in enumerate(self.queues):
            answer = client("sqs").receive_message(
                QueueUrl=url, MaxNumberOfMessages=1,
                WaitTimeSeconds=POLL_SECONDS if index == 0 else 0,
                VisibilityTimeout=900)
            messages = answer.get("Messages") or []
            if messages:
                message = messages[0]
                message["proteincad:queue"] = url
                return message
        return None

    def queue_depth(self) -> int:
        """How much work is waiting in every lane this machine drains.

        Every lane, because this is what decides whether to shut down: a GPU
        machine that ignored the CPU lane here would turn itself off with
        stage-three work waiting that it is the fastest thing available to
        run.
        """
        # `ApproximateNumberOfMessages` is the one that exists; there is no
        # `...MessagesVisible`, and asking for it made SQS reject the whole
        # call -- including the valid name beside it. `time_to_stop` treats an
        # unreadable depth as "cannot know it is empty, stay up", so the
        # consequence was a machine that never turned itself off: every GPU
        # that ever booted waited for somebody to press Retire or for the
        # dead-man switch ninety minutes later. See `tools/fake_aws.py`, which
        # answered to the invented name and so hid this from every check.
        total = 0
        for url in self.queues:
            attributes = client("sqs").get_queue_attributes(
                QueueUrl=url,
                AttributeNames=["ApproximateNumberOfMessages",
                                "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
            total += (int(attributes.get("ApproximateNumberOfMessages", 0))
                      + int(attributes.get("ApproximateNumberOfMessagesNotVisible", 0)))
        return total

    def time_to_stop(self) -> bool:
        """Idle long enough, and with nothing waiting.

        Both halves matter. A clock alone would stop the box while a message
        sat unread because a receive had just timed out; the queue alone would
        keep it up forever the first time a message was left in flight.
        """
        if not self.idle_seconds or self.stopped:
            return False
        if self._clock() - self.last_worked < self.idle_seconds:
            return False
        try:
            waiting = self.queue_depth()
        except Exception as error:
            # Cannot see the queue, so cannot know it is empty. Staying up
            # costs money; stopping with work waiting costs a job.
            say(f"cannot read the queue depth, staying up: {error}")
            return False
        if waiting:
            say(f"idle, but {waiting} message(s) are waiting")
            self.last_worked = self._clock()
            return False
        return True

    def shut_down(self, why: str = "") -> None:
        """Turn this machine off, which destroys it.

        There is no API call here and there is no permission for one. The
        launch template says InstanceInitiatedShutdownBehavior=terminate, so
        `shutdown -h now` is the whole mechanism: the instance, its root volume
        and every weight downloaded to it stop existing together. Idle costs
        nothing because idle *is* nothing.
        """
        minutes = self.idle_seconds // 60
        say(why or f"idle for {minutes} minutes and the queue is empty -- shutting down")

        # Said before going, so a browser window open on the panel is told the
        # machine has gone rather than working it out from a stale heartbeat
        # two minutes later.
        self.announce(GONE)

        # One last look. A message can arrive between the check that decided to
        # stop and this line; the five-minute rule in the stack catches the
        # gap, but not paying for it is better than catching it.
        try:
            if self.queue_depth():
                say("something arrived while shutting down -- staying up")
                self.announce(READY)
                return
        except Exception as error:
            say(f"could not re-check the queue, going anyway: {error}")

        self.stopped = True
        self.shutdown()

    # Two ways to end this machine, and the first is asked for first.
    #
    # `sudo shutdown` is the original and is still tried, because it is what a
    # machine booted without the helper has. It very likely never worked: this
    # service runs with NoNewPrivileges, which makes sudo refuse, and its output
    # was captured and dropped. Five machines nobody stopped by hand all lived
    # ninety minutes whatever they were doing, which is the dead-man switch
    # going off having never once been pushed back. So the output is said now.
    #
    # The helper is a root service the boot installs (proteincad-power). It
    # watches a directory for two flags and does the one thing each means; this
    # process needs no privilege to leave a file. `deploy/aws/boot-mode.sh
    # power off` boots without it.
    def _flag(self, name: str) -> bool:
        if not self.control:
            return False
        try:
            (Path(self.control) / name).touch()
            return True
        except OSError as error:
            say(f"could not leave the {name} flag: {error}")
            return False

    def _sudo(self, *command) -> bool:  # pragma: no cover - the real thing
        try:
            done = subprocess.run(["sudo", "-n", *command], capture_output=True, text=True,
                                  timeout=20)
        except Exception as error:
            say(f"sudo could not run: {error}")
            return False
        if done.returncode:
            say(f"sudo {command[0]} refused: {(done.stderr or done.stdout).strip()[-160:]}")
        return done.returncode == 0

    def _poweroff(self) -> None:
        if self._flag("poweroff"):
            return
        self._sudo("/sbin/shutdown", "-c")
        self._sudo("/sbin/shutdown", "-h", "now")

    def _schedule_poweroff(self) -> None:
        if self._flag("alive"):
            return
        self._sudo("/sbin/shutdown", "-c")
        self._sudo("/sbin/shutdown", "-h", f"+{DEADMAN_MINUTES}",
                   "proteincad: no worker has reported in; ending this machine")

    def push_deadman(self) -> None:
        """Move the scheduled shutdown further out, because we are still here.

        The instance booted with one already set. Every push is this process
        saying so again; if it stops saying so -- wedged, crashed, killed --
        the last one it set arrives on its own and the machine ends. That is
        the only path that does not depend on this worker being alive to take
        it.
        """
        if self._clock() - self._deadman_at < DEADMAN_EVERY:
            return
        self._deadman_at = self._clock()
        try:
            self._reschedule()
        except Exception as error:
            # Worth a line, never worth the job: a machine that cannot push the
            # switch back still runs what it has, and still ends at the switch.
            say(f"could not push the shutdown deadline back: {error}")

    # -- the machine record ----------------------------------------------

    def announce(self, state: str, **fields) -> None:
        """Say what this machine is doing. The panel reads only this."""
        fields = {**self.published_field(state), **fields}
        try:
            client("dynamodb").update_item(
                TableName=self.table, Key=machine_key(of=self.fleet),
                # `build` is which deployment this machine booted with. The
                # API compares it against its own; a machine created before a
                # deploy keeps running the code it started with, and until it
                # said so there was no way to tell that from a broken fix.
                **set_fields(state=state, heartbeat=self._clock(),
                             instance_id=self.instance, build=code_version(),
                             **fields))
        except Exception as error:
            # A machine that cannot write its own record is still a machine
            # that can run jobs. Losing the panel is not worth losing the work.
            say(f"could not update the machine record: {error}")

    def touch(self) -> None:
        """Say this machine is still here, and change nothing else.

        Only while the record says this machine is ready. A goodbye already
        said must stay said, and a record a launch has since taken belongs to
        the machine being made: beating over either would put back a machine
        that is not there.
        """
        fields = set_fields(heartbeat=self._clock(), **self.published_field(READY))
        fields["ExpressionAttributeNames"].update({"#s": "state", "#i": "instance_id"})
        fields["ExpressionAttributeValues"].update(
            {":ready": {"S": READY}, ":me": {"S": self.instance}})
        try:
            client("dynamodb").update_item(
                TableName=self.table, Key=machine_key(of=self.fleet),
                ConditionExpression="#s = :ready AND #i = :me", **fields)
        except Exception as error:
            if not _is_conditional(error):
                raise

    @contextlib.contextmanager
    def beating(self):
        """Keep the machine's record fresh while the main loop is busy.

        Between jobs the loop announces this machine every few seconds. Inside
        a job, or a download, it is not looping -- and a record nobody has
        touched for MACHINE_STALE reads as a machine that died, however hard
        it is working. Every job over two minutes used to do that.

        Around the two things that take minutes and nothing else, so a loop
        wedged anywhere else still goes quiet, which is what that rule is for.
        """
        beat = MachineHeartbeat(self)
        beat.start()
        try:
            yield
        finally:
            beat.stop()

    def asked_to_retire(self, found: dict) -> bool:
        """Has somebody asked *this* machine to stand down?

        Matched against this instance, not merely present, for the same reason
        the model records are stamped: these rows outlive the machine. An
        unmatched flag left by the machine before would retire its replacement
        the moment it booted, and the one after that, for ever.
        """
        state = (found or {}).get("state") or {}
        asked = state.get("retire_instance", "")
        return bool(asked) and asked == self.instance

    def model_state(self, name: str, state: str, **fields) -> None:
        """Say where a model is, and *whose disk it is on*.

        These records outlive the machine. The weights do not -- they are on an
        instance store that is created and destroyed with the instance -- so a
        record without an instance id beside it is a claim that cannot be
        checked, and the panel believed one from a machine that no longer
        existed.
        """
        try:
            client("dynamodb").update_item(
                TableName=self.table, Key=model_key(name, self.fleet),
                **set_fields(state=state, instance_id=self.instance, **fields))
        except Exception as error:
            say(f"could not update {name}: {error}")

    # -- weights ----------------------------------------------------------

    def manifest(self, again: bool = False) -> dict:
        """What is in the bucket, how big, and what it should hash to.

        Read once. It is the only thing standing between a half-downloaded
        checkpoint and a design that looks plausible and means nothing.
        """
        if self._manifest is None or again:
            self._manifest = json.loads(self.read(MANIFEST).decode("utf-8"))
            self._manifest_at = self._clock()
        return self._manifest

    def manifest_entry(self, name: str):
        """One model's entry, or None if the bucket does not list it.

        The manifest is read once because a checkpoint is only trusted by what
        it says. But "once" is once per machine, and a machine lives for hours:
        publishing a model while one is up left it answering "the manifest has
        no <model>" from the copy it read at boot, which looks exactly like the
        publish having failed. So a model the copy does not list is asked about
        again -- at most every half minute, so a model that really is absent
        costs one small read, not one per job. A model the copy does list is
        never re-read: nothing here distrusts an entry it already has.
        """
        models = self.manifest().get("models") or {}
        if name not in models and self._clock() - self._manifest_at >= MANIFEST_RECHECK:
            models = self.manifest(again=True).get("models") or {}
        return models.get(name)

    def model_dir(self, name: str) -> Path:
        return self.weights / name

    def have_model(self, name: str) -> bool:
        """Written only after every file has matched its hash."""
        return (self.model_dir(name) / ".complete").is_file()

    def _lock_for(self, name: str):
        with self._locks_guard:
            if name not in self._model_locks:
                self._model_locks[name] = threading.Lock()
            return self._model_locks[name]

    def reconcile_models(self) -> None:
        """Make the model records true of *this* disk, once, at startup.

        These records outlive the machine; the weights do not. A machine
        created for one job and destroyed after it starts with an empty
        instance store, and the records from the machine before it are still
        sitting there saying `ready`. The panel then offers weights that are
        nowhere, and Run goes green against them.

        Only a claim of presence is corrected. A model somebody asked for
        before this process restarted is still wanted, and a download that
        failed still failed -- overwriting either would lose a request or hide
        a reason. What cannot survive a new disk is `ready`.
        """
        try:
            found = read_machine(self.fleet)
        except Exception as error:
            # A machine that cannot read its own records can still run jobs.
            say(f"could not reconcile the model records: {error}")
            return

        for name in MODELS_BY_ID:
            record = (found.get("models") or {}).get(name) or {}
            if self.have_model(name):
                # Stamped with this machine, so the panel stops reading it as
                # some other machine's and reporting it absent.
                if (record.get("state") != READY
                        or record.get("instance_id") != self.instance):
                    self.model_state(name, READY)
            elif record.get("state") == READY:
                say(f"{name} is not on this disk; the record said it was")
                self.model_state(name, ABSENT, bytes=0, error="")

    def download_model(self, name: str) -> bool:
        """Fetch one model from the bucket and prove it arrived intact.

        Per-model lock rather than one global one: two models asked for at once
        should both make progress, and they compete for the network rather than
        for each other.
        """
        with self._lock_for(name):
            if self.have_model(name):
                self.model_state(name, READY)
                return True
            try:
                fetched = self._fetch(name)
                self._fetch_failed.pop(name, None)
                return fetched
            except Exception as error:
                message = f"{type(error).__name__}: {error}"
                say(f"{name} failed: {message}")
                self._fetch_failed[name] = message
                self.model_state(name, FAILED, error=message)
                return False

    def _fetch(self, name: str) -> bool:
        entry = self.manifest_entry(name)
        if not entry:
            raise RuntimeError(
                f"the weights manifest has no {name!r}: those weights have not been published "
                f"to this bucket. Run `deploy/aws/worker/build.sh weights {name}`. Nothing "
                "else needs rebuilding, and a machine that is already up sees it within half "
                "a minute -- it does not have to be replaced.")

        files = entry.get("files") or []
        total = int(entry.get("bytes") or sum(int(f.get("bytes") or 0) for f in files))
        where = self.model_dir(name)
        where.mkdir(parents=True, exist_ok=True)

        label = MODELS_BY_ID.get(name, {}).get("label", name)
        say(f"downloading {label}: {len(files)} file(s), {total // 1_000_000} MB")
        self.model_state(name, DOWNLOADING, bytes=0, total=total, error="")

        done = [0]
        last = [0.0]

        def progress(chunk):
            done[0] += chunk
            if self._clock() - last[0] < PROGRESS_EVERY:
                return
            last[0] = self._clock()
            self.model_state(name, DOWNLOADING, bytes=done[0], total=total)

        for item in files:
            key = item["key"]
            # Laid down under the same relative path it was published at, not
            # by basename. ESM3's weights are a Hugging Face cache rather than
            # a directory of files -- the loader resolves them by repo id and
            # opens hub/models--org--name/snapshots/<rev>/ -- so flattening
            # here produces a mount that is full and unusable. The other
            # collections are flat, so for them this is the same path it
            # always was.
            inside = Path(key)
            prefix = Path(f"weights/{name}")
            target = where / (inside.relative_to(prefix)
                              if inside.is_relative_to(prefix) else Path(inside.name))
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_suffix(target.suffix + ".part")
            self._download(key, part, progress)

            got = sha256_of(part)
            want = item.get("sha256", "")
            if want and got != want:
                # Deleted rather than kept: a file that is the right size and
                # the wrong bytes is the one failure mode that would otherwise
                # survive into a design and look like a result.
                part.unlink(missing_ok=True)
                raise RuntimeError(
                    f"{Path(key).name} did not match the manifest.\n"
                    f"  expected {want}\n  got      {got}\n"
                    "The copy in the bucket is damaged; re-run publish-weights.py.")
            part.replace(target)

        self._alias_cache(name, where)
        self._unpack_mols(name, where)
        (where / ".complete").write_text(json.dumps({"at": self._clock(), "bytes": total}))
        self.model_state(name, READY, bytes=total, total=total, error="")
        say(f"{label} ready")
        return True

    def _alias_cache(self, name: str, where: Path) -> None:
        """Make an ESM3 cache answer to the repo's old name as well as its new one.

        The weights are published under whichever id the hub says is current.
        Which id the container asks for depends on the `esm` that happened to
        be installed when the image was built, and an image built before the
        EvolutionaryScale/biohub rename asks for the old one. A link costs
        nothing and removes the question -- see colab_worker.esm3_cache_aliases.

        Relative on purpose: this directory is bind-mounted into the container
        at a different path, and an absolute link would point at the host's.
        """
        if name != "esm3":
            return
        hub = where / "hub"
        if not hub.is_dir():
            return
        aliases = colab_worker.esm3_cache_aliases()
        real = next((alias for alias in aliases if (hub / alias).is_dir()), "")
        if not real:
            return
        for alias in aliases:
            link = hub / alias
            if link.is_symlink() or link.exists():
                continue
            try:
                link.symlink_to(real, target_is_directory=True)
                say(f"  {alias} -> {real}")
            except OSError as error:
                # Not fatal: the name that was published still works, and this
                # only ever helps a build that wanted the other one.
                say(f"  could not link {alias}: {error}")

    def _unpack_mols(self, name: str, where: Path) -> None:
        """Unpack Boltz-2's chemical dictionary, once, beside the archive.

        Boltz-2 reads `mols/` as a directory of components, and upstream unpacks
        `mols.tar` into the cache itself the first time it runs. It cannot here:
        the weights are bind-mounted READ-ONLY and the container cannot write
        anywhere but its own job directory. So it happens on this side, on the
        host, where the weights volume is writable -- once per machine, after the
        download and before `.complete` is written, so a half-unpacked tree is
        never taken for a finished one.

        The archive is kept as well as the tree, and that is not a mistake:
        `download_boltz2` tests for `mols.tar` BEFORE it tests for `mols/`, and
        with no tar and no network it dies trying to fetch 1.9 GB.

        `filter="data"` where the interpreter has it, so a member cannot be
        written outside this directory.
        """
        if name != "boltz2":
            return
        archive = where / "mols.tar"
        if not archive.is_file() or (where / BOLTZ2_MOLS_DIR).is_dir():
            return
        import tarfile

        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        say(f"unpacking {archive.name} ({archive.stat().st_size // 1_000_000} MB)")
        try:
            with tarfile.open(str(archive), "r") as tar:
                tar.extractall(str(where), **kwargs)
        except Exception as error:
            # Left for the model's own check to report by name: `BoltzModel
            # .installed` looks for the directory and says what to do about it.
            # Failing here would mark the weights absent, which is wrong -- they
            # arrived, and what did not happen is this.
            say(f"could not unpack {archive.name}: {error}")
            return
        if not (where / BOLTZ2_MOLS_DIR).is_dir():
            say(f"{archive.name} unpacked without a {BOLTZ2_MOLS_DIR}/ directory in it; "
                "Boltz-2 will refuse the job and say so")

    def _s3_download(self, key: str, path: Path, progress) -> None:  # pragma: no cover
        from boto3.s3.transfer import TransferConfig

        client("s3").download_file(
            self.bucket, key, str(path),
            Config=TransferConfig(max_concurrency=16,
                                  multipart_chunksize=32 * 1024 * 1024,
                                  multipart_threshold=32 * 1024 * 1024),
            Callback=progress)

    def serve_downloads(self) -> dict:
        """Fetch anything somebody pressed the button for.

        Returns the machine record it read, because the loop wants it too and
        one read a turn is enough.

        A thread each, rather than one after another. They share a network
        card, so two together do not finish sooner in total -- but ProteinMPNN
        is a hundred megabytes and ESMFold is eight and a half gigabytes, and
        making the small one wait forty seconds behind the big one is forty
        seconds of somebody watching a row that says `queued`. The per-model
        locks are what make it safe; each writes to its own directory.
        """
        try:
            found = read_machine(self.fleet)
        except Exception as error:
            say(f"could not read the machine record: {error}")
            return {}
        self.announce(READY)
        if not self.cards:
            # No weights anywhere on this machine and no Download button
            # pointed at it: PLACER's are in the image. The announce above is
            # the half of this that matters to a cardless machine -- it is
            # what keeps the record beating between jobs.
            return found

        wanted = [name for name, record in (found.get("models") or {}).items()
                  if record.get("state") == WANTED]
        if not wanted:
            return found
        with self.beating():
            if len(wanted) == 1:
                self.download_model(wanted[0])
                return found

            threads = [threading.Thread(target=self.download_model, args=(name,),
                                        name="download-" + name, daemon=True)
                       for name in wanted]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        return found

    def ensure_models(self, spec: dict) -> list:
        """Everything this job needs, fetched if it is not here.

        Which is what makes the buttons optional rather than required: pressing
        Run with nothing downloaded works, it just spends the download now
        instead of earlier.
        """
        missing = []
        for name in models_for(spec):
            if self.have_model(name):
                self.model_state(name, READY)
                continue
            if not self.download_model(name):
                missing.append(name)
        return missing

    # -- one job ----------------------------------------------------------

    def handle(self, message) -> None:
        """Run one message, and decide what happens to it.

        Every failure inside here is the job's, and ends with the message
        deleted. A failure of this process is not caught, and ends with the
        message still on the queue -- which is the only retry there is.
        """
        try:
            body = json.loads(message["Body"])
            job_id = body["job_id"]
        except Exception as error:
            say(f"unreadable message, dropping it: {error}")
            return self.delete(message)

        job = self.claim(job_id)
        if job is None:
            say(f"job {job_id} was already taken or cancelled")
            return self.delete(message)

        work = self.work_root / job_id
        try:
            self.work(job_id, job, work, message)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.delete(message)

    def claim(self, job_id: str):
        """Take the job, if it is still there to take.

        `queued` is the normal case. The second half is the redelivery case:
        this worker's predecessor died, its heartbeat went stale, and SQS has
        handed the message back. A job whose worker is still alive has a fresh
        heartbeat and cannot be taken.
        """
        stale = self._clock() - STALE_AFTER
        fields = set_fields(status=RUNNING, started=self._clock(),
                            heartbeat=self._clock(), stage="starting")
        fields["ExpressionAttributeNames"]["#s"] = "status"
        fields["ExpressionAttributeNames"]["#h"] = "heartbeat"
        fields["ExpressionAttributeValues"][":queued"] = {"S": QUEUED}
        fields["ExpressionAttributeValues"][":stale"] = {"N": repr(stale)}
        try:
            answer = client("dynamodb").update_item(
                TableName=self.table, Key=job_key(job_id),
                ConditionExpression="#s = :queued OR #h < :stale",
                ReturnValues="ALL_NEW", **fields)
        except Exception as error:
            if _is_conditional(error):
                return None
            raise
        # The same call that takes the job hands back what it now says, so
        # there is no window in which this reads a record somebody else has
        # changed underneath it.
        return item_to_dict((answer or {}).get("Attributes") or {})

    def work(self, job_id, job, work, message) -> None:
        spec = json.loads(self.read(job["spec_key"]).decode("utf-8"))

        # A job that needs a card, on a machine that has none.
        #
        # This should be unreachable: a cardless machine drains only the CPU
        # lane and the API puts a job there only when `needs_gpu` is false of
        # it. It is checked anyway, because the unreachable version of this is
        # the expensive one -- the container would fail on the nvidia runtime
        # and the error would name a device driver. Failed rather than handed
        # back, because a message bouncing between a machine that cannot run
        # it and a lane no card looks at is a job that never finishes and
        # never says why; this says why, and submitting it again puts it on
        # the right lane.
        if needs_gpu(spec) and not self.cards:
            return self.finish(job_id, FAILED, designs=[], worker=self.refused_by(), error=(
                "this job needs a GPU and it was picked up by a machine that has "
                "none -- it was queued on the CPU lane, which only stage three "
                "belongs on. Submit it again and it will go to a card. If it keeps "
                "happening, the API and this worker disagree about which stages need "
                "one (`needs_gpu` in colab_worker.py), which means the machine is "
                "running older code than the Lambda that queued the job."))

        if kind_of(spec) == "fold" and folder_of(spec) == "auto":
            # Settled here because this is the process that knows: which images
            # this machine has, and which weights are in the bucket. The classic
            # boot always answers ESMFold, which is what it always did.
            spec.setdefault("run", {})["folder"] = resolve_folder(
                spec, self.split and self.published("boltz1"))
        if kind_of(spec) == "fold" and sequencer_of(spec) == "auto":
            # And which model chooses the sequence, for the same reason and before
            # the same two questions: what to fetch and which image to start are
            # both answered from it. Only a settled LigandMPNN is written down.
            # `auto` that settles on ProteinMPNN is left as it is, which is what
            # it always meant, so a structure with a ligand on a machine that has
            # no LigandMPNN still gets the container's own sentence saying so
            # beside its designs instead of having it quietly removed here.
            if resolve_sequencer(spec, self.ligandmpnn_here()) == "ligandmpnn":
                spec.setdefault("run", {})["sequencer"] = "ligandmpnn"
        why = self.ensure_image(job_id, spec, work, message)
        if why:
            return self.finish(job_id, *why, worker=self.refused_by())

        # Whatever this job needs, here before the container starts. Nobody had
        # to press a button; pressing one only moves the wait earlier.
        self.stage(job_id, "fetching the models this job needs")
        missing = self.ensure_models(spec)
        if missing:
            return self.finish(job_id, FAILED, designs=[], worker=self.refused_by(),
                               error=self.fetch_error(missing))

        work.mkdir(parents=True, exist_ok=True)
        for name in WORK_DIRS:
            (work / name).mkdir(exist_ok=True)
        (work / "spec.json").write_text(json.dumps(spec))
        (work / "progress.json").write_text(json.dumps({"stage": "starting", "progress": 0}))

        beat = self.heartbeat(job_id, work, message)
        beat.start()
        try:
            outcome = self.run_container(
                job_id, work, pack=self.pack(spec),
                **({"dock": True} if kind_of(spec) == "dock" else {}),
                **({"ligandmpnn": True} if kind_of(spec) == "fold"
                   and sequencer_of(spec) == "ligandmpnn" else {}))
        finally:
            beat.stop()

        if beat.cancelled:
            say(f"job {job_id} cancelled")
            return self.finish(job_id, CANCELLED, error="", designs=[])

        # Read off the mount rather than taken from the heartbeat: a container
        # that dies inside the first heartbeat period never had one, and a
        # container that dies is exactly when which build it was matters.
        ran = self.reported_worker(work)

        if outcome.get("timed_out"):
            return self.finish(job_id, FAILED, designs=[], worker=ran, error=(
                f"the job hit the {self.timeout // 60} minute limit and was stopped. "
                "Fewer designs, or a smaller target, will finish inside it."))

        if outcome.get("code"):
            return self.finish(job_id, FAILED, designs=[], worker=ran, error=(
                f"the model exited with status {outcome['code']}. "
                + (outcome.get("tail") or "There was no output to explain why.")))

        result = self.collect(job_id, work)
        if result["designs"]:
            self.finish(job_id, DONE, designs=result["designs"], error=result["error"],
                        command=result.get("command", ""),
                        worker=result.get("worker", ""))
        else:
            self.finish(job_id, FAILED, designs=[], command=result.get("command", ""),
                        worker=result.get("worker", ""),
                        error=result["error"] or "the model produced no designs")

    def refused_by(self) -> str:
        """Which copy of the model code turned a job away before a container ran.

        A container reports its own build, and that is what `worker` is for. A job
        refused here never had one, and left blank it read, to the other side, as
        "an image too old to say which build it was" -- so a job that failed for
        want of a weights file was told to rebuild the image, which would not have
        touched it. The copy that decided is this machine's, which came out of the
        same deploy as the Lambda unless it is stale, and then saying so is right.
        """
        return colab_worker.code_version()

    def fetch_error(self, missing: list) -> str:
        """What a job that could not get its models says, so nobody has to go and
        read the machine record to find out which model, or why."""
        reasons = " ".join(
            f"{MODELS_BY_ID.get(name, {}).get('label', name)}: "
            f"{self._fetch_failed.get(name) or 'the download did not complete.'}"
            for name in missing)
        return ("could not fetch " + ", ".join(missing) + " from the weights bucket. "
                + reasons)

    def reported_worker(self, work: Path) -> str:
        """Which build of the model code the container said it was.

        model_runner.py writes it into both files it writes, so either will do
        and the first tick of its progress file is enough. Absent means the
        image is older than the field, which is itself the answer to the
        question the field was added for.
        """
        for name in ("result.json", "progress.json"):
            try:
                said = json.loads((work / name).read_text()).get("worker")
            except Exception:
                continue
            if said:
                return str(said)
        return ""

    def stage(self, job_id: str, text: str) -> None:
        """Say what a job is waiting on, before the container exists to say it."""
        say(f"job {job_id}: {text}")
        try:
            client("dynamodb").update_item(
                TableName=self.table, Key=job_key(job_id), **set_fields(stage=text))
        except Exception:
            pass

    def heartbeat(self, job_id: str, work: Path, message):
        """Made through a method so the checks can drive the cancel path
        without waiting out a real one."""
        return Heartbeat(self, job_id, work, message)

    # -- the container ----------------------------------------------------

    # -- which software ---------------------------------------------------

    def pack(self, spec: dict) -> str:
        """Which image this job runs in. `classic` for everything, always, on a
        machine that booted the classic way."""
        return pack_for(spec) if self.split else "classic"

    def image_of(self, pack: str) -> str:
        return self.core_image if pack == "core" else self.image

    def published_field(self, state: str) -> dict:
        """`{"published": ...}` for the machine record, or nothing.

        Only from a ready machine that has weights to fetch, and only when the
        bucket could be read -- a machine that cannot say what is in it says
        nothing, which the API reads as "not known" rather than "nothing".
        """
        if state != READY or not self.cards:
            return {}
        listed = self.published_names()
        return {} if listed is None else {"published": listed}

    def published_names(self):
        """Which models the weights manifest lists, comma-joined, or None.

        Said on the machine's own record because only the machine can: the API's
        role is not allowed to read `weights/`, and widening it to answer this
        would hand a public endpoint a reason to read the bucket's contents. The
        alternative was `absent`, which is what a model reads as both when
        nobody has published it and when nobody has asked for it yet -- two
        states that need two opposite answers, one of which is a command to run
        and the other is nothing to do at all.

        "none" is the empty list, so that a bucket with no models in it and a
        machine that could not read the bucket stay different things.
        """
        now = self._clock()
        if self._published_error and now - self._published_error_at < MANIFEST_RECHECK:
            return None
        try:
            listed = set(self.manifest().get("models") or {})
            if (set(MODELS_BY_ID) - listed) and now - self._manifest_at >= MANIFEST_RECHECK:
                # Something is missing, and it may just have been published.
                listed = set(self.manifest(again=True).get("models") or {})
        except Exception as error:
            said = f"{type(error).__name__}: {error}"
            if said != self._published_error:
                say(f"could not read the weights manifest to say what is published: {said}")
            self._published_error, self._published_error_at = said, now
            return None
        self._published_error = ""
        return ",".join(sorted(set(MODELS_BY_ID) & listed)) or "none"

    def published(self, name: str) -> bool:
        """Are these weights in the bucket at all?"""
        try:
            return self.manifest_entry(name) is not None
        except Exception as error:
            say(f"could not read the weights manifest: {error}")
            return False

    def ligandmpnn_here(self) -> bool:
        """Can this machine sequence with LigandMPNN?

        The weights are in the bucket, and the image -- if it has said what it
        holds -- has the model. An image too old to say is `none`, and a machine
        that has not asked is empty; the second is not evidence against it, and
        the first is.
        """
        return self.published("ligandmpnn") and (
            not self.tools or "ligandmpnn" in self.tools)

    def ensure_image(self, job_id: str, spec: dict, work: Path, message):
        """Have the image this job needs, or say why not.

        None when it is here, and otherwise what `finish` takes: a status, no
        designs, and the reason.
        """
        pack = self.pack(spec)
        if kind_of(spec) == "predict" or (kind_of(spec) == "fold"
                                          and folder_of(spec) in ("boltz1", "boltz2")):
            if not self.split:
                return (FAILED, [], (
                    "Boltz-1 is in the core image, and this machine booted the classic way, "
                    "with the one image that does not have it. `deploy/aws/boot-mode.sh split` "
                    "changes that for the next machine."))
        # Boltz-2 is the same package and the same layer as Boltz-1, so what an
        # image can be missing is not the program but the model code that knows
        # how to ask for the second checkpoint. Refused by name here, before the
        # weights are fetched and before a card is paid for.
        if boltz_model_of(spec) == "boltz2" and self.tools and "boltz2" not in self.tools:
            return (FAILED, [], (
                "this machine was started from a model image that predates Boltz-2: it has the "
                "program but not the code that selects the second checkpoint. "
                f"`deploy/aws/worker/build.sh {'core' if self.split else 'image'}` builds one, "
                "and the next machine uses it. Boltz-1 meanwhile: leave `predictor` out, or "
                "ask for folder `boltz1`."))
        if kind_of(spec) == "dock" and self.tools and "rpxdock" not in self.tools:
            return (FAILED, [], (
                "this machine was started from a model image without RPXDock in it. "
                f"`deploy/aws/worker/build.sh {'core' if self.split else 'image'}` builds one, "
                "and the next machine uses it."))
        if (kind_of(spec) == "fold" and sequencer_of(spec) == "ligandmpnn"
                and self.tools and "ligandmpnn" not in self.tools):
            return (FAILED, [], (
                "this machine was started from a model image that cannot run LigandMPNN: "
                "it was built before that model was added. "
                f"`deploy/aws/worker/build.sh {'core' if self.split else 'image'}` builds one "
                "that can, and the next machine uses it. Leave `sequencer` out to have "
                "ProteinMPNN choose the sequence in the meantime."))
        if not self.split:
            return None               # the boot pulled it, or there is no machine
        image = self.image_of(pack)
        if self._docker_cli(["image", "inspect", image]).get("code") == 0:
            return None
        self.stage(job_id, "downloading the model software this job needs"
                   + (", about 22 GB, once per machine" if pack == "classic" else ""))
        work.mkdir(parents=True, exist_ok=True)
        # Eight minutes is most of the queue's patience, so this is beaten for
        # like a run is.
        beat = self.heartbeat(job_id, work, message)
        beat.start()
        try:
            pulled = self.pull(image)
        finally:
            beat.stop()
        if beat.cancelled:
            say(f"job {job_id} cancelled")
            return (CANCELLED, [], "")
        if pulled.get("code"):
            return (FAILED, [], (
                f"the {pack} model image could not be downloaded, so this job never started: "
                + (pulled.get("tail") or "docker said nothing")[-300:]
                + " `deploy/aws/boot-mode.sh classic` goes back to one image pulled at boot."))
        return None

    def pull(self, image: str) -> dict:
        """Fetch an image, as a user with no home directory to keep a login in."""
        import base64

        registry = image.split("/")[0]
        config = ["--config", str(Path(self.control or self.work_root) / "docker")]
        try:
            answer = client("ecr").get_authorization_token()
            token = base64.b64decode(
                answer["authorizationData"][0]["authorizationToken"]).decode()
        except Exception as error:
            return {"code": 1, "tail": f"could not sign in to the registry: {error}"}
        login = self._docker_cli([*config, "login", "--username", "AWS",
                                  "--password-stdin", registry], token.split(":", 1)[1])
        if login.get("code"):
            return login
        return self._docker_cli([*config, "pull", "--quiet", image])

    def _run_docker(self, arguments: list, given: str | None = None) -> dict:  # pragma: no cover
        try:
            done = subprocess.run(["docker", *arguments], input=given, capture_output=True,
                                  text=True, timeout=2400)
        except Exception as error:
            return {"code": 1, "tail": str(error)}
        return {"code": done.returncode, "tail": ((done.stderr or "") or (done.stdout or ""))[-600:]}

    def dock_mounts(self) -> list:
        """What a dock gets and nothing else does: RPXDock's score tables, one
        folder each, and where the program is.

        Added to whichever command the job was getting rather than written into
        either, so that every other job's container is the one it always had.
        """
        out = []
        for table, model in RPXDOCK_MODELS.items():
            out += ["-v", f"{self.model_dir(model)}:/models/rpxdock/{table}:ro"]
        return out + ["-e", "PROTEINCAD_RPXDOCK_PYTHON=/opt/rpxdock/env/bin/python",
                      "-e", "PROTEINCAD_RPXDOCK_TABLES=/models/rpxdock"]

    def ligandmpnn_mounts(self) -> list:
        """What a sequence job that names LigandMPNN gets and nothing else does:
        the four checkpoints, read only, and where its interpreter is.

        The interpreter is RFdiffusion3's, which both images have at the same
        path, so the one mount and the two variables are the whole of it -- no
        layer, no environment, no change to either image.
        """
        return ["-v", f"{self.model_dir('ligandmpnn')}:/models/ligandmpnn:ro",
                "-e", "PROTEINCAD_LIGANDMPNN_PYTHON=/opt/rfd3/bin/python",
                "-e", "PROTEINCAD_LIGANDMPNN_WEIGHTS=/models/ligandmpnn"]

    def core_command(self, job_id: str, work: Path) -> list:
        """The same cage, for the core image: fewer mounts, because it holds
        fewer models. Every restriction is the classic command's, and
        tools/check_cloud.py holds the two against each other."""
        return [
            "docker", "run", "--rm",
            "--name", "proteincad-" + job_id,
            *(("--gpus", "all") if self.cards else ()),
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--memory", self.memory, "--memory-swap", self.memory,
            "--pids-limit", "512",
            "--tmpfs", "/tmp:size=1g,mode=1777",
            "-v", f"{work}:/work:rw",
            "-v", f"{self.model_dir('proteinmpnn')}:"
                  f"/opt/models/ProteinMPNN/vanilla_model_weights:ro",
            "-v", f"{self.model_dir('rfdiffusion3')}:/models/rfdiffusion3:ro",
            "-v", f"{self.model_dir('boltz1')}:/models/boltz1:ro",
            # Boltz-2's cache, beside Boltz-1's rather than merged with it: the
            # two share no file (Boltz-1 reads ccd.pkl, Boltz-2 a mols/ tree) and
            # a separate mount leaves Boltz-1's directory exactly as it was.
            # Mounted whether or not it has been published -- `ensure_mount_dirs`
            # makes every model's directory as this user first, so an empty one
            # is an empty one and the model says by name what is missing.
            "-v", f"{self.model_dir('boltz2')}:/models/boltz2:ro",
            "-e", "HOME=/work/home",
            "-e", "TMPDIR=/work/tmp",
            "-e", "USER=proteincad",
            "-e", "LOGNAME=proteincad",
            "-e", "XDG_CACHE_HOME=/work/cache",
            "-e", "TORCH_HOME=/work/cache/torch",
            "-e", "MPLCONFIGDIR=/work/cache/mpl",
            "-e", "CUDA_CACHE_DISABLE=1",
            "-e", "PROTEINCAD_RFD3_PYTHON=/opt/rfd3/bin/python",
            "-e", "PROTEINCAD_RFD3_WEIGHTS=/models/rfdiffusion3",
            "-e", "PROTEINCAD_BOLTZ_PYTHON=/opt/boltz/bin/python",
            "-e", "PROTEINCAD_BOLTZ_WEIGHTS=/models/boltz1",
            "-e", "PROTEINCAD_BOLTZ2_WEIGHTS=/models/boltz2",
            "-e", "HF_HUB_OFFLINE=1",
            self.core_image,
            "/work/spec.json",
        ]

    def container_command(self, job_id: str, work: Path) -> list:
        """Everything the model is allowed, written out in one place.

        Read it as a list of things it cannot do: reach the network, write
        anywhere but /work, gain a privilege, see a credential, use more than
        its share of the memory, or outlive the run.
        """
        return [
            "docker", "run", "--rm",
            "--name", "proteincad-" + job_id,
            # The card, where there is one. On a machine with no GPU this flag
            # is not merely pointless: the nvidia container runtime fails the
            # run outright with "could not select device driver nvidia", which
            # is a job that dies before the model is reached and a message
            # that names a driver rather than the machine. Stage three is
            # happy without it -- PLACER picks its own device -- and nothing
            # else is ever sent to a machine that lacks one.
            *(("--gpus", "all") if self.cards else ()),
            # As whoever owns the directory being written to.
            #
            # The image bakes in a `model` user at uid 1000, and the host user
            # this runs as is a *system* account -- `useradd --system` hands
            # out uids below 1000, 995 here. So the job directory belongs to
            # 995, the container writes as 1000, and the run dies on its own
            # output: PermissionError: '/work/result.json.tmp'.
            #
            # Taking the uid from this process rather than naming one keeps
            # the two in step however the host account was created.
            "--user", f"{os.getuid()}:{os.getgid()}",
            # No network at all. The weights are already on disk, and there is
            # nothing this needs to fetch; without this the instance role is
            # one metadata request away.
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            # This instance has 16 GiB. Leaving four for the host and this
            # process is what keeps an over-large job from taking the worker
            # down with it -- the container is killed, the job fails, and the
            # box carries on.
            "--memory", self.memory, "--memory-swap", self.memory,
            "--pids-limit", "512",
            # Small, because the big intermediates belong on the volume rather
            # than in RAM that the model also needs.
            "--tmpfs", "/tmp:size=1g,mode=1777",
            "-v", f"{work}:/work:rw",
            # RFdiffusion caches the IGSO3 schedules it computes in a directory
            # beside its own source, and creates that directory if it is not
            # there -- both of which are writes into an image layer that is
            # read-only here. The model passes
            # `inference.schedule_directory_path` to move them into /work, and
            # this makes the old path writable as well, so the container
            # survives a model that does not: a worker image built before that
            # override existed still runs, instead of dying on
            # `[Errno 30] Read-only file system: '.../schedules'` a minute in.
            #
            # A bind mount rather than a tmpfs, because a cache file here is
            # 10-20 MB and the container's memory limit is the model's.
            "-v", f"{work}/schedules:/opt/models/RFdiffusion/schedules:rw",
            # The image carries the code and the dependency stack; the bucket
            # carries the weights, and they arrive on this machine's instance
            # store minutes before this line runs. Splitting them that way
            # keeps the image around seven gigabytes instead of thirty, and is
            # what makes --network none possible: there is nothing left for a
            # run to download.
            #
            # Each is mounted where its own tool already looks, so nothing has
            # to be told a new path: RFdiffusion reads <repo>/models,
            # ProteinMPNN reads <repo>/vanilla_model_weights, and ESMFold is
            # handed a directory instead of a Hugging Face repo id -- which is
            # why there is no HF cache here at all any more.
            "-v", f"{self.model_dir('rfdiffusion')}:/opt/models/RFdiffusion/models:ro",
            "-v", f"{self.model_dir('proteinmpnn')}:"
                  f"/opt/models/ProteinMPNN/vanilla_model_weights:ro",
            "-v", f"{self.model_dir('esmfold')}:/models/esmfold:ro",
            # ESM3 is the exception to the sentence above: it resolves its files
            # by repo id rather than taking a path, so what is mounted is the
            # hub cache it would otherwise have downloaded into. Read-only like
            # the rest, which is why its lock directory is sent elsewhere --
            # see esm3_environment().
            "-v", f"{self.model_dir('esm3')}:/models/esm3:ro",
            # Proteina-Complexa's three protocols, one mount each, because each
            # has its own denoiser and its own autoencoder and only one is
            # loaded per job. Mounted at /models/<model id> -- the same rule
            # colab_worker.proteina_ckpt_dir applies, with PROTEINA_CKPT_ROOT
            # the parent, so there is no second table of paths here to disagree
            # with that one.
            *[argument
              for name in ("proteina", "proteina_ligand", "proteina_ame")
              for argument in ("-v", f"{self.model_dir(name)}:/models/{name}:ro")],
            # RFdiffusionAA's one checkpoint, mounted by the same rule:
            # /models/<model id>, so the path is derivable from the id and
            # there is no second table here either. One file rather than a
            # directory of eight -- this engine has no checkpoint to choose --
            # and the engine is given the directory, not the file, because that
            # is what a mount is.
            "-v", f"{self.model_dir('rfdiffusion_aa')}:/models/rfdiffusion_aa:ro",
            # RFdiffusion3's, by the same rule again. Nothing beside it needs
            # to be writable: a run was watched for what it wrote and everything
            # went under the job's own directory.
            "-v", f"{self.model_dir('rfdiffusion3')}:/models/rfdiffusion3:ro",
            # And RFdiffusionAA's two schedule caches, which are the same
            # problem as RFdiffusion's `schedules` above with none of the same
            # help. `diffusion.py` builds both paths from its own __file__ --
            # `cached_schedules` for the IGSO3 tables and `schedule_cache` for
            # the chi schedule -- and exposes neither in the config, so there
            # is no `inference.schedule_directory_path` to pass and no way to
            # redirect them. Mounting over the paths is the whole of the fix.
            #
            # Both, because they are reached at different moments: the first
            # while the sampler is built and the second per design. The first
            # real hosted run died on the first of them, which is how we know
            # the second was waiting a minute further in.
            #
            # Writable, per job, and empty to begin with -- the engine copies
            # the image's precomputed seed in before it starts, so an empty
            # mount costs nothing for a job that uses upstream's own step
            # count.
            *[argument
              for cache in RFAA_CACHE_DIRS
              for argument in ("-v", f"{work}/rfaa-{cache}:"
                                     f"/opt/rf_diffusion_all_atom/{cache}:rw")],
            # Every writable path the stack expects is redirected into /work,
            # because the root filesystem is read-only and a library that
            # cannot write its cache fails in a way that reads as a model
            # error.
            "-e", "HOME=/work/home",
            "-e", "TMPDIR=/work/tmp",
            # With --user there is no passwd entry for that uid inside the
            # container, so anything calling getpass.getuser() would raise
            # rather than return a name. Both are checked before pwd is.
            "-e", "USER=proteincad",
            "-e", "LOGNAME=proteincad",
            "-e", "XDG_CACHE_HOME=/work/cache",
            "-e", "TORCH_HOME=/work/cache/torch",
            "-e", "MPLCONFIGDIR=/work/cache/mpl",
            "-e", "CUDA_CACHE_DISABLE=1",
            # A directory, not a repo id. transformers takes either, and a
            # directory needs no cache layout, no symlinks and no lock files --
            # which is what let the Hugging Face cache leave this design.
            "-e", "PROTEINCAD_ESMFOLD_MODEL=/models/esmfold",
            "-e", "PROTEINCAD_ESM3_HOME=/models/esm3",
            "-e", "PROTEINCAD_ESM3_PYTHON=/opt/esm3/bin/python",
            # The parent of the three mounts above, not one of them: the engine
            # appends the model id the protocol names.
            "-e", "PROTEINCAD_PROTEINA_CKPTS=/models",
            "-e", "PROTEINCAD_PROTEINA_PYTHON=/opt/proteina/.venv/bin/python",
            # Stage three. No mount beside it, and that is the whole of what
            # makes PLACER different from everything above: its weights are
            # 61 MB checked into its own repository under a licence that
            # covers them, so they are in the image next to the code. There is
            # nothing in the bucket for this model, nothing in MODELS, nothing
            # in the manifest and nothing for `reconcile_models` to fetch --
            # `models_for` returns an empty list for a placer job, which is
            # also why one can run on a machine that has published no weights.
            "-e", "PROTEINCAD_PLACER_PYTHON=/opt/placer/bin/python",
            "-e", "PROTEINCAD_PLACER_HOME=/opt/PLACER",
            # RFdiffusionAA: its own interpreter like ESM3's and Proteina's,
            # its checkout in the image, and its checkpoint on the mount above
            # -- which is the one thing it cannot have baked in, at 1.3 GB.
            "-e", "PROTEINCAD_RFAA_PYTHON=/opt/rfaa/bin/python",
            "-e", "PROTEINCAD_RFAA_HOME=/opt/rf_diffusion_all_atom",
            "-e", "PROTEINCAD_RFAA_WEIGHTS=/models/rfdiffusion_aa",
            # Where the build left the precomputed schedules, to be copied
            # into the two mounts above. Read-only, and allowed to be missing:
            # an image built without it runs, and pays for the schedules in
            # card time on every job.
            "-e", "PROTEINCAD_RFAA_CACHE_SEED=/opt/rfaa-schedule-cache",
            # RFdiffusion3: its own interpreter, like the three above, and its
            # checkpoint on the mount.
            "-e", "PROTEINCAD_RFD3_PYTHON=/opt/rfd3/bin/python",
            "-e", "PROTEINCAD_RFD3_WEIGHTS=/models/rfdiffusion3",
            # Writable, and deliberately not the mount above: the hub wants to
            # write locks beside a cache it is only reading.
            "-e", "HF_HOME=/work/cache/hf",
            # Belt and braces. With no network these would fail anyway; saying
            # it up front turns a timeout into an immediate, readable error.
            "-e", "HF_HUB_OFFLINE=1",
            "-e", "TRANSFORMERS_OFFLINE=1",
            self.image,
            "/work/spec.json",
        ]

    def ensure_mount_dirs(self) -> None:
        """Make every weights directory before docker is asked to mount one.

        Every one of them is bind-mounted on every run, whether the job needs it
        or not. Docker creates a bind-mount source that is not there -- and creates
        it as **root**, because the daemon is root. This process is not: it runs
        as a system account, so the next download into that directory dies with

            PermissionError: [Errno 13] Permission denied:
              '/mnt/fast/weights/esmfold/CACHEDIR.TAG.part.307CEa'

        (the suffix is boto3's own temporary file, written beside the target).

        Which is why a model could be downloaded happily before the first
        design and refuse ever after: the first container run is what created
        the directories, and it did not create them for us. Making them here,
        as this user, leaves docker nothing to invent.
        """
        for name in MODELS_BY_ID:
            try:
                self.model_dir(name).mkdir(parents=True, exist_ok=True)
            except OSError as error:
                say(f"could not make the weights directory for {name}: {error}")

    def run_container(self, job_id: str, work: Path, pack: str = "classic",
                      dock: bool = False, ligandmpnn: bool = False) -> dict:
        self.ensure_mount_dirs()
        command = (self.core_command(job_id, work) if pack == "core"
                   else self.container_command(job_id, work))
        # Before the image and its argument, which are the last two. Added to the
        # command a job was already getting rather than written into either, so
        # that the container every other job runs in is the one it always was.
        extra = (self.dock_mounts() if dock else []) + (
            self.ligandmpnn_mounts() if ligandmpnn else [])
        if extra:
            command[-2:-2] = extra
        return self._run_container(command, job_id, self.timeout)

    def _docker(self, command: list, job_id: str, timeout: int) -> dict:  # pragma: no cover
        say("$ " + " ".join(command))
        try:
            finished = subprocess.run(command, timeout=timeout, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "stop", "-t", "20", "proteincad-" + job_id],
                           capture_output=True)
            return {"timed_out": True, "code": None, "tail": ""}
        output = (finished.stdout or "") + (finished.stderr or "")
        for line in output.splitlines()[-40:]:
            say("  " + line[:200])
        return {"timed_out": False, "code": finished.returncode,
                "tail": " ".join(output.splitlines()[-4:])[:600]}

    def stop_container(self, job_id: str) -> None:  # pragma: no cover
        subprocess.run(["docker", "stop", "-t", "20", "proteincad-" + job_id],
                       capture_output=True)

    # -- results ----------------------------------------------------------

    def collect(self, job_id: str, work: Path) -> dict:
        """Read what the container left, and put the coordinates in the bucket."""
        try:
            result = json.loads((work / "result.json").read_text())
        except Exception as error:
            return {"designs": [], "error": f"the model left no result file ({error})"}

        designs = []
        for index, design in enumerate(result.get("designs") or []):
            path = work / design.get("file", "")
            if not path.is_file():
                continue
            pdb = path.read_text()
            atoms = count_atoms(pdb)
            if not atoms:
                # A result with no coordinates is not a design. Storing it
                # would turn a run that produced nothing into a job that reads
                # as finished.
                continue
            key = "results/%s/design_%03d.pdb" % (job_id, index)
            client("s3").put_object(Bucket=self.bucket, Key=key,
                                    Body=pdb.encode("utf-8"),
                                    ContentType="chemical/x-pdb")
            designs.append({"name": design.get("name", "design_%d" % (index + 1)),
                            "metrics": design.get("metrics") or {},
                            "atoms": atoms, "key": key})

        return {"designs": designs, "error": result.get("error", ""),
                "command": result.get("log", ""),
                "worker": str(result.get("worker") or "")}

    def finish(self, job_id: str, status: str, designs, error: str = "",
               command: str = "", worker: str = "") -> None:
        say(f"job {job_id} {status}" + (f": {error[:120]}" if error else ""))
        fields = {"status": status, "error": error, "finished": self._clock(),
                  "designs": designs, "progress": len(designs), "stage": ""}
        if command:
            fields["command"] = command
        # Which copy of the model code the container held. The image is built
        # separately from the code that submits to it, so this is the only
        # thing that distinguishes a job the model refused from one an older
        # image refused. See colab_worker.code_version().
        if worker:
            fields["worker"] = worker
        client("dynamodb").update_item(
            TableName=self.table, Key=job_key(job_id), **set_fields(**fields))

    # -- the bits that touch a bucket or a queue --------------------------

    def read(self, key: str) -> bytes:
        body = client("s3").get_object(Bucket=self.bucket, Key=key)["Body"]
        return body.read() if hasattr(body, "read") else body

    def lane(self, message) -> str:
        """Which queue a message came from.

        A receipt handle is only valid against the queue that issued it:
        deleting or extending one against another queue does nothing at all,
        quietly, and the job is handed out again when its visibility timeout
        lapses. `receive` stamps the lane on, and this is the only place that
        reads it -- falling back to this machine's own queue, which is where
        every message came from before there were two.
        """
        return message.get("proteincad:queue") or self.queue

    def delete(self, message) -> None:
        client("sqs").delete_message(QueueUrl=self.lane(message),
                                     ReceiptHandle=message["ReceiptHandle"])


class Heartbeat(threading.Thread):
    """Says the job is still alive, reads what it is doing, and watches for a
    cancel.

    Three jobs in one thread because they share a period and an early exit: all
    three stop the moment the container does, and none of them is worth a
    thread of its own.
    """

    daemon = True

    def __init__(self, worker: Worker, job_id: str, work: Path, message):
        super().__init__(name="proteincad-heartbeat")
        self.worker = worker
        self.job_id = job_id
        self.work = work
        self.message = message
        self.cancelled = False
        self._done = threading.Event()
        self._last = {}

    def stop(self) -> None:
        self._done.set()
        if self.is_alive():
            self.join(timeout=5)

    def run(self) -> None:
        while not self._done.wait(HEARTBEAT):
            try:
                self.beat()
            except Exception as error:  # never take the job down with it
                say(f"heartbeat: {error}")

    def beat(self) -> None:
        # Keep the message out of anybody else's hands while this runs.
        client("sqs").change_message_visibility(
            QueueUrl=self.worker.lane(self.message),
            ReceiptHandle=self.message["ReceiptHandle"],
            VisibilityTimeout=900)

        progress = {}
        try:
            progress = json.loads((self.work / "progress.json").read_text())
        except Exception:
            pass

        fields = {"heartbeat": self.worker._clock()}
        # `worker` among them, so a job killed by the timeout or by a container
        # that exited still says which code was in the image. Those paths never
        # reach result.json, and they are the ones worth identifying.
        for key in ("stage", "progress", "command", "worker"):
            if key in progress and progress[key] != self._last.get(key):
                fields[key] = progress[key]
                self._last[key] = progress[key]

        answer = client("dynamodb").update_item(
            TableName=self.worker.table, Key=job_key(self.job_id),
            ReturnValues="ALL_NEW", **set_fields(**fields))

        job = item_to_dict((answer or {}).get("Attributes") or {})
        if job.get("cancel"):
            self.cancelled = True
            self._done.set()
            say(f"job {self.job_id} was cancelled; stopping the container")
            self.worker.stop_container(self.job_id)


class MachineHeartbeat(threading.Thread):
    """Says the *machine* is here. `Heartbeat` above speaks for the job, whose
    record is a different one, and nobody deciding whether there is a machine
    reads it."""

    daemon = True

    def __init__(self, worker: Worker):
        super().__init__(name="proteincad-machine")
        self.worker = worker
        self._done = threading.Event()

    def stop(self) -> None:
        self._done.set()
        if self.is_alive():
            self.join(timeout=5)

    def run(self) -> None:
        while not self._done.wait(HEARTBEAT):
            try:
                self.worker.touch()
            except Exception as error:  # never take the job down with it
                say(f"machine heartbeat: {error}")


def main(argv=None) -> int:
    for required in ("QUEUE", "TABLE", "BUCKET"):
        if not setting(required):
            raise SystemExit(
                f"PROTEINCAD_{required} is not set. This worker is configured entirely from "
                "/etc/proteincad/worker.env, which the launch template's boot script writes. "
                "If that file is missing or short, the boot failed: "
                "sudo cat /var/log/proteincad-boot.log")
    worker = Worker()
    try:
        worker.run()
    except KeyboardInterrupt:
        say("stopping")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
