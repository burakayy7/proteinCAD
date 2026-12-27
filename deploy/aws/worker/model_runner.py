#!/usr/bin/env python3
"""Runs one job, inside the container, with nothing else to reach.

The container has no network, no credentials and a read-only filesystem. All it
gets is /work: a spec on the way in, coordinates and a progress file on the way
out. Everything AWS happens on the other side of that directory, in
proteincad/sqs_worker.py.

    /work/spec.json        the job, written by the worker
    /work/progress.json    rewritten as the run goes, read by the heartbeat
    /work/designs/*.pdb    what came out
    /work/result.json      what happened

The model itself is colab_worker.py, unmodified -- the same file the Colab
notebook runs. This is an adapter around it, not a second implementation: it
builds the generator, hands it a job dict of exactly the shape the worker's own
HTTP handler builds, and writes the result out as files.

This container never downloads anything. The weights are published once by
deploy/aws/worker/publish-weights.py and fetched from S3 by the worker on the
host, which is the only process here with credentials or a network.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, "/app")

import colab_worker  # noqa: E402


def write(path: Path, payload) -> None:
    """Write a small JSON file the reader may be looking at right now.

    Through a temporary file and a rename, because the heartbeat on the other
    side of this mount reads progress.json on its own schedule and a half
    written file is a crash there rather than a stale number.
    """
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload))
    temporary.replace(path)


class Arguments:
    """What colab_worker.build_generator expects, filled in for this image.

    The paths are the image's own; RFDIFFUSION_DIR and PROTEINMPNN_DIR are set
    in the Dockerfile and honoured by colab_worker's defaults, so they are read
    from the environment here rather than repeated.

    Both backbone engines are built, not one: the image carries the code for
    both and which of them a job wants is in the spec, not in how the container
    was started. An engine whose weights are not on the mount fails that job
    with a message naming them -- which is the right outcome, and a far better
    one than a container that would have run it refusing to because it was
    launched for the other engine.
    """

    generator = os.environ.get(
        "PROTEINCAD_GENERATOR",
        "rfdiffusion,esm3,proteina,rfdiffusion_aa,rfdiffusion3,prodit")
    folder = os.environ.get("PROTEINCAD_FOLDER", "esmfold")
    python = sys.executable
    esmfold_model = os.environ.get("PROTEINCAD_ESMFOLD_MODEL", colab_worker.ESMFOLD_MODEL)
    esm3_model = os.environ.get("PROTEINCAD_ESM3_MODEL", colab_worker.ESM3_MODEL)
    # ESM3 lives in its own virtualenv, so this is not sys.executable and
    # leaving it out is not harmless: build_generator falls back to the main
    # interpreter, which has never heard of `esm`, and every ESM3 job fails
    # with ModuleNotFoundError as though nothing were installed at all.
    esm3_python = os.environ.get("PROTEINCAD_ESM3_PYTHON", "")
    # ESM3 without the weights. With a token the engine calls the hosted model
    # instead of loading the 5.5 GB cache, which is the difference between a
    # deployment that has to publish those weights to S3 first and one that
    # does not. Empty unless a token is set, so an offline image is unchanged.
    esm3_token = os.environ.get("PROTEINCAD_ESM3_TOKEN", "")
    esm3_api_url = (os.environ.get("PROTEINCAD_ESM3_API_URL", colab_worker.ESM3_API_URL)
                    if esm3_token.strip() else "")
    # Proteina-Complexa, same arrangement as ESM3 and for a harder reason: it
    # wants Python 3.12 and torch 2.7 on CUDA 12.6 against an image built on
    # 11.8, so nothing is shared -- its own interpreter, its own torch.
    #
    # Registered on every container, including one on a GPU too old to run it.
    # The GPU is chosen per job now: a Proteina job starts a card that can run
    # it, and the only way a container sees one that cannot is if a machine was
    # already up for something else. That case wants the engine's own message
    # -- which names Ampere, the card it found and the instance types that
    # would work -- and leaving the engine out produces "this worker cannot run
    # a backbone from proteina" instead, which explains nothing.
    #
    # The checkpoint variable is the *parent* of the three protocol
    # directories. See the mounts in sqs_worker.container_command.
    proteina_python = os.environ.get("PROTEINCAD_PROTEINA_PYTHON", "")
    proteina_ckpts = os.environ.get("PROTEINCAD_PROTEINA_CKPTS", "")
    # PLACER, stage three. Its own interpreter like the two above, and unlike
    # them no mount at all: its weights are 61 MB checked into its own
    # repository under a licence that covers them, so they are in the image
    # beside the code. There is nothing in the bucket for this model and
    # nothing for the worker to download -- see `models_for`, which returns an
    # empty list for a placer job.
    placer_python = os.environ.get("PROTEINCAD_PLACER_PYTHON", "")
    placer_home = os.environ.get("PROTEINCAD_PLACER_HOME", "")
    placer_weights = os.environ.get("PROTEINCAD_PLACER_WEIGHTS", "")
    # RFdiffusionAA: its own interpreter for the usual reason -- its torch is
    # pinned to whatever DGL has a wheel for -- its checkout in the image, and
    # unlike PLACER a checkpoint that has to be on a mount, because 1.3 GB in
    # the image is 1.3 GB every deployment pays for whether or not it uses this
    # engine.
    rfaa_python = os.environ.get("PROTEINCAD_RFAA_PYTHON", "")
    rfaa_home = os.environ.get("PROTEINCAD_RFAA_HOME", "")
    rfaa_weights = os.environ.get("PROTEINCAD_RFAA_WEIGHTS", "")
    # RFdiffusion3: the same arrangement and the plainest of them -- one
    # published package in an interpreter of its own, one checkpoint on a mount.
    rfd3_python = os.environ.get("PROTEINCAD_RFD3_PYTHON", "")
    rfd3_weights = os.environ.get("PROTEINCAD_RFD3_WEIGHTS", "")
    # Boltz-1: the same arrangement again, two files on a mount.
    boltz_python = os.environ.get("PROTEINCAD_BOLTZ_PYTHON", "")
    boltz_weights = os.environ.get("PROTEINCAD_BOLTZ_WEIGHTS", "")
    # Boltz-2: the same interpreter, a second mount. One package runs both; what
    # differs is the cache, and the two share no file in it.
    boltz2_weights = os.environ.get("PROTEINCAD_BOLTZ2_WEIGHTS", "")
    # RPXDock: an interpreter of its own with no torch in it, and one folder of
    # score tables per mount. The one thing in here that has no use for a card.
    rpxdock_python = os.environ.get("PROTEINCAD_RPXDOCK_PYTHON", "")
    rpxdock_table_dir = os.environ.get("PROTEINCAD_RPXDOCK_TABLES", "")
    # LigandMPNN: no environment of its own. It ships inside RFdiffusion3's
    # package, so its interpreter is that one unless somebody says otherwise, and
    # what it brings is four 10 MB checkpoints on a mount. Both stay empty when
    # the variables are not set, which is what `build_generator` reads as "the
    # built-in paths" -- /opt/rfd3/bin/python and /models/ligandmpnn.
    ligandmpnn_python = os.environ.get("PROTEINCAD_LIGANDMPNN_PYTHON", "")
    ligandmpnn_weights = os.environ.get("PROTEINCAD_LIGANDMPNN_WEIGHTS", "")
    # DynamicMPNN: the opposite of LigandMPNN above. It cannot borrow any
    # interpreter here -- its environment is python 3.10 with `numpy<2` and
    # compiled graph extensions, against rc-foundry's numpy 2 on 3.12 -- so there
    # is no default to fall back on and NO IMAGE CARRIES ONE YET. On every
    # container built so far both of these are empty and the designer's own
    # `installed()` says so, which is better than a job queued on a machine that
    # could never have run it. Publishing the 180 MB of checkpoints would not
    # change that: weights with no code to read them are not a DynamicMPNN.
    dynamicmpnn_python = os.environ.get("PROTEINCAD_DYNAMICMPNN_PYTHON", "")
    dynamicmpnn_weights = os.environ.get("PROTEINCAD_DYNAMICMPNN_WEIGHTS", "")
    # ProDiT: three paths rather than two, because upstream publish no package
    # -- the checkout IS the model code and reaches the interpreter through
    # PYTHONPATH. NO IMAGE CARRIES IT YET: the Dockerfile layer has not been
    # written (a third torch, 2.2.0 on cu121, beside RFdiffusion's and
    # RFdiffusion3's), so on every container built so far these three are empty
    # and the engine's own `installed()` says which part is missing. It is
    # registered anyway, for the reason Proteina above is: "this worker cannot
    # run a backbone from prodit" explains nothing, and the engine's own answer
    # names the interpreter, the checkout and the checkpoint separately.
    prodit_python = os.environ.get("PROTEINCAD_PRODIT_PYTHON", "")
    prodit_home = os.environ.get("PROTEINCAD_PRODIT_HOME", "")
    prodit_weights = os.environ.get("PROTEINCAD_PRODIT_WEIGHTS", "")
    # BioEmu: an interpreter of its own and one checkpoint on a mount. NEITHER
    # IMAGE CARRIES IT, so both stay empty and the stage's own `installed()` says
    # what is missing. Declared here so that what `build_generator` reads and what
    # this shim carries cannot drift apart (check_cloud.py derives the list).
    bioemu_python = os.environ.get("PROTEINCAD_BIOEMU_PYTHON", "")
    bioemu_weights = os.environ.get("PROTEINCAD_BIOEMU_WEIGHTS", "")
    rfdiffusion = colab_worker.DEFAULT_RFDIFFUSION
    proteinmpnn = colab_worker.DEFAULT_PROTEINMPNN
    extra: list = []
    no_binder_defaults = False


def check_weights(spec: dict) -> str:
    """Are the weights this job needs actually on the mount?

    Worth asking first. With no network the download the model would attempt
    fails a minute into the run, deep inside a loader, naming a URL -- which
    reads as a broken model rather than a box that was set up without one file.
    """
    # First, because every question after it assumes the engine is one this
    # build has.
    #
    # `colab_worker.engine_of` answers an engine it does not recognise with the
    # default one -- correct for an absent key, because every spec written
    # before there was a second engine is an RFdiffusion job, and wrong for a
    # key naming an engine that arrived after this image was built. The job is
    # then checked, run and billed as RFdiffusion. That happened: an
    # RFdiffusionAA job on an image built before that engine existed was
    # refused for having no `Base_ckpt.pt`, a file it does not use, on a mount
    # that held exactly the checkpoint it did need -- because the host fetched
    # the weights the job asked for and the container looked for the weights of
    # the engine it had demoted the job to.
    #
    # The submitting side refuses an unknown engine already (`validate_spec`),
    # so this only ever fires on an image older than the spec it was handed --
    # which is precisely when nothing else will say so.
    asked = str(spec.get("engine") or "").strip().lower()
    if asked and asked not in colab_worker.ENGINES_BY_ID:
        return (f"this job asks for the engine {asked!r} and the model code in this "
                f"container has never heard of it. It has: "
                f"{', '.join(sorted(colab_worker.ENGINES_BY_ID))}. That is not a "
                f"problem with the job -- it is an image built before that engine "
                f"existed, from model code {colab_worker.code_version()}. The one "
                f"command that replaces it is `deploy/aws/worker/build.sh image`, "
                f"after `cdk deploy`; nothing else updates the image.")

    # A sequence job that names LigandMPNN has four small checkpoints on a mount
    # to be missing, and it is asked here for the reason every check above is:
    # with no network, a missing file is found a minute into the run, inside a
    # loader, and reads as a broken model. Only when it is *named*. `auto` was
    # settled by the worker on the host, which knew what it had published, and
    # a job that did not ask for LigandMPNN is checked by its own generator as
    # it always was.
    if ((spec.get("kind") or "binder") == "fold"
            and colab_worker.sequencer_of(spec) == "ligandmpnn"):
        found = colab_worker.LigandMPNN(
            python=Arguments.ligandmpnn_python or Arguments.rfd3_python,
            weights=Arguments.ligandmpnn_weights).installed(
                (spec.get("run") or {}).get("noise"))
        return "; ".join(found)

    # The same, for the designer that has no environment on any image yet. Asked
    # only when it is NAMED, for the reason above: `auto` never settles on it, so
    # a job that did not ask for it is unaffected by its absence.
    if ((spec.get("kind") or "binder") == "fold"
            and colab_worker.sequencer_of(spec) == "dynamicmpnn"):
        found = colab_worker.DynamicMPNN(
            python=Arguments.dynamicmpnn_python,
            weights=Arguments.dynamicmpnn_weights).installed(
                (spec.get("run") or {}).get("checkpoint"))
        return "; ".join(found)

    # Only a backbone job has a checkpoint on a mount to be missing. Stage two
    # is checked by its own generator, and stage three has nothing to check:
    # PLACER's weights are in the image, so the question "are they on the
    # mount" does not apply -- `PlacerGenerator.problems()` asks the one that
    # does, which is whether the checkout completed.
    if (spec.get("kind") or "binder") != "binder":
        return ""

    if colab_worker.engine_of(spec) == "proteina":
        # Asked of the engine rather than answered here. It knows which of the
        # three protocols this job is and therefore which pair of checkpoints
        # to look for, and it names the command that publishes them.
        #
        # Answered before the fall-through below, which is the point: that
        # branch looks for an RFdiffusion checkpoint, and a Proteina job
        # reaching it was told it needed Complex_base_ckpt.pt -- a file its
        # engine has never heard of.
        engine = colab_worker.ProteinaGenerator(
            python=Arguments.proteina_python or colab_worker.PROTEINA_PYTHON,
            ckpts=Arguments.proteina_ckpts or colab_worker.PROTEINA_CKPT_ROOT)
        return "; ".join(engine.missing(spec.get("mode")))

    if colab_worker.engine_of(spec) == "rfdiffusion_aa":
        # One checkpoint and one place it can be, so this is a file test rather
        # than a conversation with the engine. Answered before the
        # fall-through, like Proteina's and for the same reason: that branch
        # looks for an RFdiffusion checkpoint by name, and this engine has
        # never heard of any of them.
        #
        # The size is checked as well as the presence. A truncated 1.3 GB
        # download loads without complaining -- it is a torch pickle, so a
        # short read fails at load with an EOFError that names nothing -- and
        # this is the one place that can see it.
        where = Path(Arguments.rfaa_weights or colab_worker.RFAA_WEIGHTS_DIR)
        checkpoint = where / colab_worker.RFAA_WEIGHTS_FILE
        if not checkpoint.is_file():
            return (f"RFdiffusionAA needs {colab_worker.RFAA_WEIGHTS_FILE} and there is "
                    f"nothing at {checkpoint}. Publish it: "
                    "`deploy/aws/worker/build.sh weights rfdiffusion_aa`.")
        landed = checkpoint.stat().st_size
        if landed != colab_worker.RFAA_WEIGHTS_BYTES:
            return (f"{checkpoint} is {landed} bytes and should be "
                    f"{colab_worker.RFAA_WEIGHTS_BYTES}. A checkpoint that is the wrong "
                    "bytes loads without complaining, so this job is refused rather "
                    "than run on it. Re-publish: "
                    "`deploy/aws/worker/build.sh weights rfdiffusion_aa`.")
        return ""

    if colab_worker.engine_of(spec) == "rfdiffusion3":
        # Presence and size, for the reason given above: a checkpoint that is
        # the wrong bytes is a different failure somewhere less obvious.
        where = Path(Arguments.rfd3_weights or colab_worker.RFD3_WEIGHTS_DIR)
        checkpoint = where / colab_worker.RFD3_WEIGHTS_FILE
        if not checkpoint.is_file():
            return (f"RFdiffusion3 needs {colab_worker.RFD3_WEIGHTS_FILE} and there is "
                    f"nothing at {checkpoint}. Publish it: "
                    "`deploy/aws/worker/build.sh weights rfdiffusion3`.")
        landed = checkpoint.stat().st_size
        if landed != colab_worker.RFD3_WEIGHTS_BYTES:
            return (f"{checkpoint} is {landed} bytes and should be "
                    f"{colab_worker.RFD3_WEIGHTS_BYTES}. Re-publish it: "
                    "`deploy/aws/worker/build.sh weights rfdiffusion3`.")
        return ""

    if colab_worker.engine_of(spec) == "esm3":
        # A token means the model is reached over HTTP and there are no local
        # weights to check for -- which is the point of configuring one.
        if os.environ.get("PROTEINCAD_ESM3_TOKEN", "").strip():
            return ""
        home = Path(os.environ.get("PROTEINCAD_ESM3_HOME", "/models/esm3"))
        # A named local path is checked by the loader itself -- it is the one
        # case where a directory of plain files is the right answer.
        variant = str((spec.get("run") or {}).get("variant") or "").strip()
        if variant and Path(variant).expanduser().exists():
            return ""
        # Otherwise the loader resolves by repo id through a hub cache, and
        # only the cache layout will do. Loose .pth files used to count here,
        # which is how 5.5 GB of correctly-downloaded weights passed this
        # check and then failed a minute later inside the loader: `esm` calls
        # snapshot_download, which looks for
        # <cache>/models--<org>--<name>/snapshots/<rev>/ and finds a flat
        # directory instead. Offline, that is LocalEntryNotFoundError on a
        # mount that is completely full -- the most misleading failure in the
        # system, and the reason this check is specific about the shape.
        if not any((home / "hub").glob("models--*/snapshots/*/*")):
            loose = sorted(p.name for p in home.glob("*.pth"))
            if loose:
                return (
                    f"the ESM3 weights at {home} are a flat directory "
                    f"({', '.join(loose[:3])}...) and the loader cannot use one. It "
                    "resolves the model by repo id through a Hugging Face cache, so "
                    f"what has to be on the mount is {home}/hub/models--"
                    f"{colab_worker.esm3_repo_id().replace('/', '--')}/snapshots/<rev>/. "
                    "Re-publish them: `deploy/aws/worker/build.sh weights esm3`.")
        if any((home / "hub").glob("models--*/snapshots/*/*")):
            # Present is not the same as findable. huggingface_hub names a
            # cache directory after the repo id it was asked for, so weights
            # published under the pre-rename name sit in a folder the loader
            # never looks in -- and offline, that is LocalEntryNotFoundError
            # with a full mount. Caught here, where the directory listing is,
            # rather than a minute into the run from inside a loader.
            wanted = colab_worker.esm3_repo_id().replace("/", "--")
            cached = sorted(p.name for p in (home / "hub").glob("models--*esm3*"))
            if cached and f"models--{wanted}" not in cached:
                return (f"the ESM3 weights on the mount are under {', '.join(cached)}, "
                        f"and this build of `esm` looks for models--{wanted}. The "
                        "organisation was renamed on the hub and the cache directory is "
                        "named after whichever id was asked for, so these will never be "
                        "found. Re-publish them: `deploy/aws/worker/build.sh weights esm3`.")
            return ""
        return (f"this job needs the ESM3 weights and there is no cache at {home}. "
                "They are not fetched by default, so a deployment can be complete without "
                "them: publish them with `deploy/aws/worker/build.sh weights esm3` and the "
                "machine fetches them for the job as it does the rest. The other way is to "
                "skip the weights entirely: set PROTEINCAD_ESM3_TOKEN and the worker calls "
                "the hosted model instead -- 5.5 GB less to publish, at the cost of the "
                "sequence leaving the box and the box needing outbound network.")

    run = spec.get("run") or {}
    hotspots = (spec.get("target") or {}).get("hotspots") or []
    wanted = colab_worker.checkpoint_for(run, hotspots)
    models = Path(colab_worker.DEFAULT_RFDIFFUSION) / "models"
    if (models / wanted).is_file():
        return ""
    present = sorted(p.name for p in models.glob("*.pt")) if models.is_dir() else []
    # Named commands rather than "run fetch-weights on the box", which is what
    # this said for a year and is not a command anywhere in this repository or
    # on the machine. Weights reach a cloud job by themselves -- the worker
    # fetches what `models_for` names before it starts the container -- so an
    # empty mount here means they are not in the bucket to fetch, or that this
    # job was demoted to an engine nobody published weights for.
    return (f"this job needs the {wanted} checkpoint and it is not on the weights mount "
            f"at {models}. Present: {', '.join(present) or 'nothing'}. Publish them: "
            "`deploy/aws/worker/build.sh weights` puts RFdiffusion's in the bucket, and "
            "the machine fetches what a job needs on its own.")


def run(spec_path: Path) -> int:
    work = spec_path.parent
    spec = json.loads(spec_path.read_text())
    designs_dir = work / "designs"
    designs_dir.mkdir(exist_ok=True)

    job = {
        "spec": spec,
        "status": "queued",
        "progress": 0,
        "stage": "queued",
        "total": int((spec.get("run") or {}).get("numDesigns", 1) or 1),
        "designs": [],
        "error": "",
        "cancel": False,
        "created": time.time(),
    }

    # Which copy of colab_worker.py this image was built with. Reported even by
    # the paths that fail before the model starts, because "the image is older
    # than the fix" is exactly the kind of failure that happens there.
    version = colab_worker.code_version()

    missing = check_weights(spec)
    if missing:
        write(work / "result.json", {"status": "failed", "error": missing,
                                     "worker": version, "designs": []})
        print(missing, file=sys.stderr)
        return 1

    # The run takes minutes and says what it is doing through the job dict.
    # Copying that out on a timer is what turns it into the progress line the
    # panel shows; the worker reads this file, never this process.
    stop = threading.Event()

    def report():
        while not stop.wait(5):
            write(work / "progress.json", {
                "stage": job.get("stage", ""),
                "progress": int(job.get("progress", 0) or 0),
                "command": job.get("log", ""),
                "worker": version,
            })

    watcher = threading.Thread(target=report, daemon=True)
    watcher.start()
    try:
        colab_worker.run_job(colab_worker.build_generator(Arguments()), job)
    finally:
        stop.set()
        watcher.join(timeout=2)

    designs = []
    for index, design in enumerate(job["designs"]):
        name = "design_%03d.pdb" % index
        (designs_dir / name).write_text(design.get("pdb") or "")
        designs.append({"name": design.get("name", "design_%d" % (index + 1)),
                        "file": "designs/" + name,
                        "metrics": design.get("metrics") or {}})

    write(work / "result.json", {
        "status": job["status"],
        "error": job["error"],
        "log": job.get("log", ""),
        "worker": job.get("worker") or version,
        "designs": designs,
    })
    write(work / "progress.json", {"stage": "", "progress": len(designs),
                                   "worker": version})
    # Non-zero only when the run itself broke. "The model ran and produced
    # nothing" is a finished job with an explanation in result.json, and the
    # worker reads that; exiting non-zero here would hide it behind a status
    # code.
    return 0 if job["status"] in ("done", "cancelled", "failed") else 1


# Where each engine's environment is, so the report can say which of them this
# image actually has rather than which ones the catalogue lists.
#
# They are not the same list. `ENGINES` is a table in colab_worker.py and it is
# in every image whatever was built, while the environments are four separate
# Docker layers any of which can be left out -- `--build-arg WITH_RFAA=0`,
# which `WITHOUT=rfaa deploy/aws/worker/build.sh image` exists to pass, is the
# documented way to ship the other three when one model's upstream has broken
# the build. An image shipped that way still lists the engine and must not
# claim it can run it: that is a button that does nothing and a paid job that
# fails at the first import.
#
# A file test, not an import. The Dockerfile has already proved each of these
# environments works, with an assertion that fails the build; what is in
# question here is only whether the layer is present at all, and asking that
# with `test -f` costs nothing and cannot itself fail.
def in_image(name: str) -> bool:
    where = {
        # RFdiffusion runs in the container's own interpreter, so what decides
        # it is the checkout: `scripts/run_inference.py` is what the generator
        # actually executes.
        "rfdiffusion": Path(Arguments.rfdiffusion or "") / "scripts" / "run_inference.py",
        "esm3": Path(Arguments.esm3_python or "/nowhere"),
        "proteina": Path(Arguments.proteina_python or "/nowhere"),
        "rfdiffusion_aa": Path(Arguments.rfaa_python or "/nowhere"),
        "rfdiffusion3": Path(Arguments.rfd3_python or "/nowhere"),
        "placer": Path(Arguments.placer_python or "/nowhere"),
        "boltz1": Path(Arguments.boltz_python or "/nowhere"),
        # The same interpreter and the same package: `boltz==2.2.1` IS Boltz-2's
        # code and `--model` picks the checkpoint. So what an image can be
        # missing here is not the program but the model code that knows how to
        # ask for the second one, which is the LigandMPNN question again and is
        # asked the same way.
        "boltz2": (Path(Arguments.boltz_python or "/nowhere")
                   if "boltz2" in getattr(colab_worker, "BOLTZ_MODELS", ()) else None),
        "rpxdock": Path(Arguments.rpxdock_python or "/nowhere"),
        # Its own interpreter is RFdiffusion3's, so the question is whether that
        # one is here -- the Dockerfile has asserted that `mpnn` imports and that
        # LigandMPNN constructs in it -- and whether the model code this image
        # was built from knows how to run it, which an older copy does not.
        "ligandmpnn": (Path(Arguments.ligandmpnn_python or Arguments.rfd3_python or "/nowhere")
                       if hasattr(colab_worker, "LigandMPNN") else None),
        # No fallback interpreter on purpose: unset means no environment, which
        # is true of every image built so far. `None` where the model code is
        # absent, `/nowhere` where it is present and unconfigured -- the same two
        # answers LigandMPNN gives, and they mean the same two things.
        "dynamicmpnn": (Path(Arguments.dynamicmpnn_python or "/nowhere")
                        if hasattr(colab_worker, "DynamicMPNN") else None),
    }.get(name)
    # ESM3 with a token reaches the model over HTTP and needs no environment
    # here at all, which is the point of configuring one.
    if name == "esm3" and Arguments.esm3_token.strip():
        return True
    return bool(where and where.exists())


def report() -> dict:
    """What this image is, asked without starting a job.

    One line of JSON on stdout, so the worker on the host can put it in the
    machine record and the panel and the agent can read it before anybody
    submits anything. It is the pre-flight half of `worker`: that field says
    which build ran a job, which is only knowable after paying for one.

    Two things, because two different questions were being guessed at:

      `worker`   the fingerprint of the model code in this image, the same
                 string a finished job reports, so the two are comparable;
      `engines`  which engines it actually has. A hash answers "is this the
                 current image"; only the list answers "can it run the job I
                 am about to submit", which is the question that costs money.

    An image too old to have this flag exits 2 with argparse's usage message.
    That is an answer as well, and the only one it can give: a copy that
    cannot say what it is predates the asking, so it is not this build.
    """
    return {"worker": colab_worker.code_version(),
            "engines": [name for name in colab_worker.ENGINES_BY_ID if in_image(name)],
            "placer": in_image("placer"),
            "predictors": [name for name in ("boltz1", "boltz2") if in_image(name)],
            "tools": [name for name in ("placer", "boltz1", "boltz2", "rpxdock", "ligandmpnn")
                      if in_image(name)]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="run one proteinCAD job in this container")
    parser.add_argument("spec", nargs="?", default="/work/spec.json")
    parser.add_argument("--report", action="store_true",
                        help="print what this image is as JSON and exit, without "
                             "running anything")
    args = parser.parse_args(argv)
    if args.report:
        print(json.dumps(report()))
        return 0
    return run(Path(args.spec))


if __name__ == "__main__":
    raise SystemExit(main())
