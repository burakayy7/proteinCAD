"""GPU-side worker. Run this wherever the model lives.

This file is deliberately standalone -- no proteinCAD imports, standard library
only -- so it can be dropped into a Colab notebook, an EC2 box or a lab
workstation and run as-is:

    python colab_worker.py setup                    # install RFdiffusion
    python colab_worker.py --port 8000 --generator echo
    python colab_worker.py --port 8000 --generator rfdiffusion \\
        --rfdiffusion /content/RFdiffusion

`setup` fetches the checkouts, the weights and the dependencies, then proves the
result by importing the models in the interpreter that will run them. It is
idempotent: re-running it only does what is still missing.

Two stages, run separately and asked for separately, because the first is worth
looking at before paying for the second:

    kind: binder   RFdiffusion draws a backbone against the picked residues.
    kind: fold     ProteinMPNN gives that backbone a sequence -- or LigandMPNN,
                   which also sees the ligands, ions and nucleic acid around
                   it -- and ESMFold folds the sequence on its own to see
                   whether it comes back to the shape it was designed for.

The second stage is the one that says whether the first produced a protein or
only a picture of one.

It serves the contract that proteincad/design.py's HttpRunner speaks:

    GET  /health                 -> {"status": "ok", "generator": "...",
                                     "busy": false, "idle": 12.0}
    POST /design         {spec}  -> {"job_id": "..."}
    GET  /design/{id}            -> {"status", "progress", "total",
                                     "designs": [{"name", "pdb", "metrics"}],
                                     "error"}
    POST /design/{id}/cancel     -> {"status": "cancelled"}

Set PROTEINCAD_WORKER_TOKEN (or pass --token) and the same value as
PROTEINCAD_COMPUTE_TOKEN on the app side; requests then need
`Authorization: Bearer <token>`. On a public tunnel, use one.

`busy` and `idle` on /health are for whoever is paying for the machine: on
Colab nothing reads them, and on a metered box the watchdog in deploy/aws uses
them to decide when to power it off. /health answers before the token check,
because that watchdog runs on the box itself with no token to hand.

Generators
----------
`echo`         returns the target crop back as a "design". Needs no GPU and no
               model; use it first to prove the connection works.
`rfdiffusion`  the real pipeline: both stages above, chosen by each job.
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import math
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin

JOBS: dict = {}
JOBS_LOCK = threading.Lock()

# When this worker was last asked for anything.
#
# The machine underneath may be billing by the second (see deploy/aws), and
# whatever decides to turn it off needs to tell "nobody has asked for half an
# hour" apart from "a job is running and has nothing to say yet". Polling
# counts as being wanted: an app still watching a job is still using this.
# /health deliberately does not count, because the thing that watches for idle
# is itself a caller of /health.
LAST_ACTIVITY = time.time()


def touch() -> None:
    global LAST_ACTIVITY
    LAST_ACTIVITY = time.time()


def busy() -> bool:
    """Is there work on the card right now?"""
    return any(job.get("status") in ("queued", "running") for job in list(JOBS.values()))


def code_version() -> str:
    """Which copy of this file is running, as a short hash of its own bytes.

    This file is the whole model side, and it reaches a GPU by being copied:
    baked into a container image, installed on an instance by setup.sh, pasted
    into a notebook. None of those copies are updated by changing the original,
    so "the fix is in the source" and "the fix is on the card" are different
    claims -- and for a whole campaign there was no way to tell them apart. A
    standalone oligomer failed sequence design with a refusal this file no
    longer contains, the diagnosis was unfalsifiable from the outside, and the
    answer turned out to be a container image two weeks older than the fix.

    So every job records this, and the side that submitted it holds the hash of
    the file it has. Equal means the model ran this code. Different means it
    did not, which is a fact rather than a hypothesis.
    """
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
    except Exception:
        # A worker that cannot read its own source still runs jobs. Saying
        # "unknown" is worth more here than failing one over provenance.
        return "unknown"


def worker_mismatch(worker: str, finished: bool = True,
                    elsewhere: bool = True, runner: str = "model") -> str:
    """Why a job's answer may not be this code's answer.

    The comparison `code_version` exists for, in one place because both sides
    ask it. A job runs somewhere else; when that somewhere else reports which
    copy of the model code it had and it is not the copy here, every conclusion
    drawn from the result is about different code -- including a refusal for a
    reason this version no longer has.

    It lived as a method on `jobs.Job`, which meant the local server said this
    and the hosted API did not -- and the hosted API is the one the browser
    agent talks to. `web/agent-instructions.md` tells the agent that a failure
    with no `worker_mismatch` beside it is this code's refusal and the spec is
    what has to change, so the field's absence was being read as a positive
    statement that the builds agreed. It was not: nothing on that path computed
    one. An RFdiffusionAA job came back from an image built before that engine
    existed, said `Base_ckpt.pt ... Present: nothing` -- the plain RFdiffusion
    answer, because `engine_of` had never heard of the engine asked for -- and
    was reported as a weights problem, which it was not.

    Empty when they agree, or when there is nothing to compare.

      worker     what the runner said it was, "" if it said nothing
      finished   has the job ended? a running job has not reported yet
      elsewhere  is the runner a separate copy of this file at all
      runner     what to call it in the sentence
    """
    here = code_version()
    worker = str(worker or "")
    if not worker:
        # Saying nothing is itself an answer, for a runner that is a copy of
        # this file somewhere else: the field is newer than the copy, so a copy
        # that does not report one is older than this code. Only once the job
        # is over, or every job would start with this.
        if finished and elsewhere:
            return (f"the {runner} runner did not say which build of the model code "
                    "it ran, which means it is old enough to predate the field -- so it "
                    "is not this copy. Rebuild it before reading much into this result: "
                    "`deploy/aws/worker/build.sh image` for the cloud, after `cdk "
                    "deploy`. Nothing else updates that image.")
        return ""
    if worker == "unknown" or here == "unknown" or worker == here:
        return ""
    return (f"this job ran model code {worker}; the copy here is {here}. They are "
            "different builds, so a result -- or a refusal -- from this job is not "
            "necessarily what this version does. A cloud job runs the container image, "
            "which is built by `deploy/aws/worker/build.sh image` and is not updated by "
            "deploying anything else.")


# ------------------------------------------------------------- environment


def environment(repo: Path, base: dict | None = None) -> dict:
    """The environment RFdiffusion has to be run in.

    `run_inference.py` lives in `scripts/`, so Python puts *that* directory on
    sys.path -- not the repo root, where the `rfdiffusion` package actually is.
    `se3_transformer` is buried further down again, in `env/SE3Transformer`.
    Putting both on PYTHONPATH means neither package needs pip-installing, which
    removes two editable installs that could fail and keeps the checkout
    read-only.
    """
    env = dict(base if base is not None else os.environ)
    paths = [str(repo), str(repo / "env" / "SE3Transformer")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    # RFdiffusion's checkpoints are pickled config objects, not bare tensors.
    # torch 2.6 made torch.load refuse those unless asked, and RFdiffusion
    # predates the change, so it dies with an UnpicklingError. This restores the
    # old default. Unknown to older torch, which simply ignores it.
    env.setdefault("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD", "1")
    return env


# Asked of the interpreter that will run RFdiffusion, which is not necessarily
# this one. Importing model_runners is the real test: it pulls in dgl,
# se3_transformer, hydra and e3nn, so one success clears almost everything.
PROBE = r'''
import importlib, json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3]),
       "tag": "cp%d%d" % sys.version_info[:2], "modules": {}}
try:
    import torch
    out["torch"] = torch.__version__
    out["cuda_build"] = torch.version.cuda
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
except BaseException as error:
    out["torch"] = None
    out["cuda"] = False
    out["torch_error"] = "%s: %s" % (type(error).__name__, error)
for name in ("dgl", "e3nn", "hydra", "omegaconf", "opt_einsum", "pyrsistent",
             "scipy", "se3_transformer", "rfdiffusion",
             "rfdiffusion.inference.model_runners"):
    try:
        module = importlib.import_module(name)
        out["modules"][name] = "ok"
        if name == "dgl":
            out["dgl"] = getattr(module, "__version__", "unknown")
    except BaseException as error:
        out["modules"][name] = "%s: %s" % (type(error).__name__, error)
print("PROBE " + json.dumps(out))
'''


def probe(python: str, repo: Path, timeout: int = 600) -> dict:
    """Run PROBE in `python` and return what it found."""
    try:
        done = subprocess.run([python, "-c", PROBE], capture_output=True, text=True,
                              timeout=timeout, env=environment(repo))
    except Exception as error:
        return {"error": f"could not run {python}: {error}", "modules": {}}
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("PROBE "):
            return json.loads(line[6:])
    tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-5:]
    return {"error": f"{python} did not answer: " + " / ".join(tail), "modules": {}}


# ------------------------------------------------------------------- setup


class SetupError(RuntimeError):
    """Something the user has to know about, reported without a traceback."""


RFDIFFUSION_GIT = "https://github.com/RosettaCommons/RFdiffusion.git"

# Stage two. ProteinMPNN keeps its weights in the checkout (a few megabytes), so
# there is nothing to download beyond the clone, and it needs no package that
# RFdiffusion has not already pulled in.
PROTEINMPNN_GIT = "https://github.com/dauparas/ProteinMPNN.git"

# Where the checkouts go unless told otherwise. Colab's working directory, since
# that is where this runs most often; every path is a flag and an environment
# variable as well, so nothing here is baked into a deployment.
DEFAULT_RFDIFFUSION = os.environ.get("RFDIFFUSION_DIR", "/content/RFdiffusion")
DEFAULT_PROTEINMPNN = os.environ.get("PROTEINMPNN_DIR", "/content/ProteinMPNN")

# ESMFold predicts a structure from one sequence, with no alignment step. That
# is not a shortcut here, it is the only honest option: a de novo design has no
# homologues to align to, so a search-based predictor would be searching for
# nothing. Reached through transformers, which carries its own copy of the
# OpenFold helpers, so there is no second CUDA stack to install beside torch.
ESMFOLD_MODEL = "facebook/esmfold_v1"

# Pinned below transformers 5 to keep the import surface small. ESMFold is a
# quiet corner of that library and 5.x rebuilt the machinery underneath it: on
# 4.x the model file reaches numpy, torch and its own vendored OpenFold helpers,
# while on 5.x the same import also passes through `initialization`,
# `masking_utils`, `integrations` and `output_capturing`. Fewer moving parts
# under a model nobody is watching closely is worth the version.
#
# huggingface_hub is deliberately not named here even though it is used: it is
# transformers' own dependency, and pinning it separately is how you end up
# asking pip for a combination that cannot exist.
FOLD_DEPS = ("transformers<5,>=4.40", "accelerate")


def fold_environment(base: dict | None = None) -> dict:
    """The environment the predictor has to be run in.

    transformers looks for every framework it supports when it is imported, and
    Colab ships TensorFlow, so a process that wants nothing but torch loads a
    second deep-learning framework and a couple of gigabytes with it. That is
    free on a machine with memory to spare and fatal on one without: the load
    here needs most of what a Colab session has, and the kernel kills whichever
    process asks for the gigabyte that is not there.
    """
    env = dict(base if base is not None else os.environ)
    env.update(USE_TF="0", USE_JAX="0", USE_TORCH="1", TOKENIZERS_PARALLELISM="false")
    return env


# ------------------------------------------------------------------- esm3
#
# ESM3 is a second way to produce a backbone, and it works nothing like the
# first. RFdiffusion is one script with sixty keys, denoising coordinates from
# noise; ESM3 is a masked generative model over several *tracks* of the same
# protein -- sequence, structure, secondary structure, solvent accessibility,
# function -- that fills in whichever positions are masked, one track at a time,
# conditioning each pass on everything decoded so far.
#
# That difference is the whole reason it gets its own catalogue rather than
# another entry in RFdiffusion's mode table. There is no contig string and no
# Hydra override here. What a job carries instead is:
#
#     a prompt    an ESMProtein with some tracks given and the rest masked
#     a plan      the order to decode the masked tracks in, with how many
#                 iterative steps and how hot to sample each one
#
# The plan is the part that has no analogue in RFdiffusion, and it is not a
# nicety: generating structure from a sequence the model has just written is a
# different question from generating both at once, and the published recipes
# differ by exactly that ordering. So it is offered as data rather than fixed in
# code -- see ESM3_PLANS for the defaults each protocol starts from.
#
# Only the open model is reachable from here. EvolutionaryScale also serve
# larger ones over their own API, and that is a different thing to build: an
# account, a per-token bill and a network call out of the worker. This runs
# weights on a GPU the user is already paying for, like everything else here.
ESM3_MODEL = os.environ.get("PROTEINCAD_ESM3_MODEL", "esm3-sm-open-v1")

# `esm` is published by EvolutionaryScale and is 2.4 MB. Installed with its own
# dependency list it cost 6.3 GB of image -- almost as much as the whole
# RFdiffusion stack -- because that list names torchtext and torchvision, and
# resolving those brings a second copy of torch and its CUDA wheels into an
# environment that can already see one.
#
# So the package goes in without its dependencies and the dependencies are named
# here. That is a list this file now owns, which is a real cost: a dependency
# `esm` adds in a later release will be missing, and missing shows up as a
# ModuleNotFoundError rather than as anything about packaging. Two things make
# it affordable. The list was derived by walking every import in the chain that
# `from esm.models.esm3 import ESM3` actually reaches, not guessed; and the image
# build imports that exact symbol, so an omission fails the build at the step
# that caused it rather than a job three days later.
#
# Not here, on purpose:
#
#   torch, torchvision, torchtext   the first is inherited from the environment
#                                   RFdiffusion already needs; the other two are
#                                   declared by `esm` and never imported by it
#   flash_attn                      imported inside a try/except, so it is a
#                                   faster path when present and nothing when
#                                   not -- and building it costs more than the
#                                   attention it saves on a T4
#
# httpx is here and is the reason this list exists at all: `esm` does not declare
# it and cannot be imported without it, because anything under `esm.sdk` runs
# that package's __init__ and pulls in the Forge HTTP client.
ESM3_PACKAGE = "esm>=3.1.1"
ESM3_DEPS = (
    "httpx", "attrs", "biopython", "biotite>=1.0.0", "brotli", "cloudpathlib",
    "einops", "msgpack", "msgpack-numpy", "pandas", "tenacity", "zstd",
    # `esm` requires this bound, and the folding stage next door wants
    # >=4.40 -- which intersect, but not on the version the image happens to
    # have. Pinned inside ESM3's own environment so neither has to move.
    "transformers<4.48.2",
)

# The weights are public: 5.5 GB over 22 files, downloadable anonymously, with
# no token and no accepted licence needed to fetch them. Checked against the hub
# rather than assumed -- the repo was gated at release and is not now, which is
# the kind of fact worth re-reading rather than remembering.
#
# A token is still honoured when one is set, because anonymous hub downloads are
# rate-limited per address and a machine created for a job is a fresh address
# every time. It is an optimisation, never a requirement.
#
# The licence itself has not gone anywhere: EvolutionaryScale's terms are
# non-commercial. That is a thing to read before building a business on this,
# and not a thing the download enforces.
# The organisation was renamed: EvolutionaryScale became `biohub` on the hub,
# and the old id 307-redirects to the new one. Harmless for a download, and NOT
# harmless for an offline cache -- which is a trap worth spelling out, because
# it cost a run.
#
# huggingface_hub names a cache directory after the repo id it was ASKED for,
# resolving the rename only server-side when fetching bytes. So a publisher
# asking for the old id writes `models--EvolutionaryScale--esm3-sm-open-v1`,
# while `esm` at load time asks for `biohub/esm3-sm-open-v1` and looks for
# `models--biohub--esm3-sm-open-v1`. Two directories, one of which exists. With
# HF_HUB_OFFLINE=1 and no network to fall back on, that is LocalEntryNotFoundError
# on a box whose weights mount is sitting right there, full.
#
# So the id is resolved against the hub when the weights are fetched, and the
# constant below is only the starting point for that lookup.
ESM3_REPO_LEGACY = "EvolutionaryScale/esm3-sm-open-v1"
ESM3_REPO = "biohub/esm3-sm-open-v1"
ESM3_LICENCE = f"https://huggingface.co/{ESM3_REPO}"


def esm3_cache_aliases() -> tuple:
    """Every cache directory name these weights should answer to.

    One snapshot, two names. The organisation was renamed, so which id a given
    build of `esm` asks for depends on when it was installed -- and the GPU
    image pins nothing, so an image built before the rename asks for the old
    name while the publisher, resolving against the hub, writes the new one.
    Offline that is LocalEntryNotFoundError on a full mount, and the cause is
    a release date rather than anything either side did wrong.

    Rather than guess which build is out there, or re-publish 5.5 GB whenever
    one moves, the downloaded cache is made to answer to both. They are the
    same repo -- the hub itself redirects one to the other -- so this is not a
    fiction, it is the rename expressed where the lookup happens.
    """
    names = []
    for repo in (ESM3_REPO, ESM3_REPO_LEGACY):
        name = "models--" + repo.replace("/", "--")
        if name not in names:
            names.append(name)
    return tuple(names)


def esm3_repo_id(asked: str = ESM3_REPO) -> str:
    """The id the installed `esm` will look its weights up by.

    Asked of the library first, because it is the thing that does the lookup
    and the only answer that cannot drift from it. Then of the hub, which
    follows a rename. Then the constant, so a publisher with neither still
    fetches something rather than failing on a name.
    """
    try:
        # The source file, located without importing it: importing pulls in
        # torch, and this has to answer on a machine that only publishes
        # weights. find_spec reads metadata, not code.
        import importlib.util
        spec = importlib.util.find_spec("esm.utils.constants.esm3")
        if spec and spec.origin:
            found = re.search(r'repo_id="([^"]+esm3-sm-open[^"]*)"',
                              Path(spec.origin).read_text())
            if found:
                return found.group(1)
    except BaseException:
        pass
    try:
        from huggingface_hub import HfApi
        return HfApi().model_info(asked).id or asked
    except BaseException:
        # Neither the library nor the hub could be asked. Fall back to the
        # current name rather than echoing a stale one back: a caller holding
        # the pre-rename id is exactly who needs the rename applied, and
        # guessing the newer of two known names beats guessing the older.
        return ESM3_REPO if asked == ESM3_REPO_LEGACY else asked

# ----------------------------------------------- ESM3 without the weights
#
# The same model, reached over EvolutionaryScale's hosted API instead of loaded
# from disk. `esm.sdk.client()` returns an ESM3ForgeInferenceClient, and that
# implements the same ESM3InferenceClient interface the local weights do: an
# ESMProtein and a GenerationConfig in, an ESMProtein with ptm and plddt out.
# Every field the run script sets -- sequence, coordinates, ss8, sasa, function
# annotations, track, num_steps, temperature, top_p, condition_on_coordinates_only
# -- is in the request the client builds. Which is why this costs one branch at
# the line that builds the model rather than a second code path.
#
# What it buys: no 5.5 GB download, no Hugging Face licence click, no gated repo,
# and no GPU. Nothing is loaded, so a design is an HTTP request and a laptop can
# make it.
#
# What it costs: the sequence leaves this machine, an account's rate limit
# decides how fast designs arrive, and the run needs outbound network -- which
# is exactly what the offline container does not have. The two paths are
# alternatives for that reason, not a fallback chain.
ESM3_API_URL = os.environ.get("PROTEINCAD_ESM3_API_URL", "https://biohub.ai")
ESM3_API_MODEL = os.environ.get("PROTEINCAD_ESM3_API_MODEL", ESM3_MODEL)
ESM3_API_SIGNUP = "https://forge.evolutionaryscale.ai"


def esm3_environment(base: dict | None = None) -> dict:
    """The environment ESM3 has to be run in.

    Same reasoning as fold_environment: the stack underneath it looks for every
    framework it can find at import, and on a machine with memory to spare that
    is merely wasteful while on Colab it is the gigabyte that gets the process
    killed.

    PROTEINCAD_ESM3_HOME is how the offline container reaches its weights, and
    it is a hub cache rather than a directory of files. ESMFold could be handed a
    plain directory because transformers takes a path where it takes a repo id;
    ESM3 resolves its own files by repo id internally, so what has to be in place
    is the cache layout it would have downloaded into.

    Which is why the cache directory and the hub's *home* are set separately. The
    weights arrive on a read-only mount, and huggingface_hub writes lock files
    under its home even when it has nothing to fetch -- so pointing both at the
    mount turns a model that is present into a permission error. HF_HUB_CACHE
    points at the blobs, read-only; HF_HOME is left to whatever writable path the
    caller chose.
    """
    env = dict(base if base is not None else os.environ)
    env.update(USE_TF="0", USE_JAX="0", USE_TORCH="1", TOKENIZERS_PARALLELISM="false")
    home = env.get("PROTEINCAD_ESM3_HOME", "").strip()
    if home:
        hub = Path(home) / "hub"
        env["HF_HUB_CACHE"] = str(hub if hub.is_dir() else home)
        env.setdefault("HF_HUB_OFFLINE", "1")
    return env


# RFdiffusion chooses its own checkpoint from the job -- hotspots select the
# complex model, inpainting selects InpaintSeq, fold conditioning selects the
# Fold models -- and choosing one that is not on disk is a crash a minute into
# the run, naming a path. All of them are listed so every protocol the panel
# offers has weights to run on. They are 484 MB each, which is small enough that
# `checkpoint_for` can work out what a job needs and fetch just that one on
# demand rather than anybody downloading 3.9 GB up front.
WEIGHTS = {
    "Base_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/6f5902ac237024bdd0c176cb93063dc4/Base_ckpt.pt",
    "Complex_base_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/e29311f6f1bf1af907f9ef9f44b8328b/Complex_base_ckpt.pt",
    "Complex_Fold_base_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/60f09a193fb5e5ccdc4980417708dbab/Complex_Fold_base_ckpt.pt",
    "InpaintSeq_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/74f51cfb8b440f50d70878e05361d8f0/InpaintSeq_ckpt.pt",
    "InpaintSeq_Fold_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/76d00716416567174cdb7ca96e208296/InpaintSeq_Fold_ckpt.pt",
    "ActiveSite_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/5532d2e1f3a4738decd58b19d633b3c3/ActiveSite_ckpt.pt",
    "Base_epoch8_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/12fc204edeae5b57713c5ad7dcb97d39/Base_epoch8_ckpt.pt",
    "Complex_beta_ckpt.pt":
        "http://files.ipd.uw.edu/pub/RFdiffusion/f572d396fae9206628714fb2ce00f72e/Complex_beta_ckpt.pt",
}

# What setup fetches when nothing is said: the two a binder run picks between,
# which is what the app does by default. The rest arrive when a job needs one.
CORE_WEIGHTS = ("Base_ckpt.pt", "Complex_base_ckpt.pt")

# The three sets of weights, as three things a person can be waiting for.
#
# On Colab and on a box you set up yourself these are files that are either
# there or not, and `setup` fetches them once. On a machine that is created for
# a job and destroyed after it, they are a download every time -- which makes
# them something the person pressing the button has to be told about, with a
# name, a size and a progress bar. So they get a table, like everything else in
# this file that the browser has to draw.
#
#     id       the prefix under weights/ in the bucket, and the button's value
#     bytes    roughly, for "1.4 GB of 3.9 GB" before the manifest is read
#     needs    what stops working without it, in the user's terms
MODELS = (
    {"id": "rfdiffusion", "label": "RFdiffusion", "bytes": 3_900_000_000,
     "help": "Draws the backbone. Every protocol needs it.",
     "needs": "designing anything"},
    {"id": "proteinmpnn", "label": "ProteinMPNN", "bytes": 100_000_000,
     "help": "Gives a backbone a sequence. Small, and quick to fetch.",
     "needs": "designing a sequence"},
    {"id": "ligandmpnn", "label": "LigandMPNN", "bytes": 42_167_772,
     "help": "Gives a backbone a sequence while seeing the ligands, metal ions and "
             "nucleic acid around it, which ProteinMPNN cannot. Four checkpoints, "
             "each trained with a different amount of coordinate noise. Tiny, and "
             "it runs inside RFdiffusion3's environment, so nothing else is needed.",
     "needs": "designing a sequence around a ligand, an ion or DNA"},
    {"id": "esmfold", "label": "ESMFold", "bytes": 8_500_000_000,
     "help": "Folds that sequence on its own to see whether it comes back to "
             "the shape it was designed for. The big one.",
     "needs": "checking a sequence folds"},
    {"id": "esm3", "label": "ESM3-open", "bytes": 5_500_000_000,
     "help": "The other backbone generator. Writes sequence and structure "
             "together rather than a shape to be sequenced afterwards.",
     "needs": "designing with ESM3"},
    {"id": "proteina", "label": "Proteina-Complexa", "bytes": 7_034_391_160,
     "help": "Designs a binder against a protein target: sequence and every "
             "atom at once, not a backbone to be sequenced afterwards. Needs "
             "an Ampere GPU -- see PROTEINA_ARCH.",
     "needs": "designing with Proteina-Complexa"},
    {"id": "proteina_ligand", "label": "Proteina-Complexa (ligand)",
     "bytes": 5_890_739_041,
     "help": "The same model trained against small molecules instead of "
             "proteins. Only the ligand protocol loads it.",
     "needs": "designing a binder to a small molecule"},
    {"id": "proteina_ame", "label": "Proteina-Complexa (motif)",
     "bytes": 5_892_211_805,
     "help": "The all-atom motif-scaffolding checkpoint NVIDIA call AME. Only "
             "the active-site protocol loads it.",
     "needs": "scaffolding an active site"},
    {"id": "rfdiffusion_aa", "label": "RFdiffusionAA", "bytes": 1_337_064_321,
     "help": "The all-atom RFdiffusion. Draws a protein around a ligand that "
             "is already in the file -- a cofactor, a nucleotide, a metal ion "
             "-- rather than against a protein surface. One checkpoint.",
     "needs": "designing around a ligand or an ion"},
    {"id": "rfdiffusion3", "label": "RFdiffusion3", "bytes": 2_690_316_669,
     "help": "All-atom, and one checkpoint for everything it does: binders, "
             "ligand and enzyme sites, DNA and RNA binders, symmetric rings, "
             "and a ring built around an axle that is not symmetric.",
     "needs": "designing with RFdiffusion3"},
    {"id": "boltz1", "label": "Boltz-1", "bytes": 3_941_211_842,
     "help": "Predicts the structure of a complex from its sequences: protein, "
             "DNA, RNA and small molecules together, with a confidence for "
             "every interface. Also the other way to check a design folds.",
     "needs": "predicting a complex"},
    {"id": "rpxdock_ilv_h", "label": "RPXDock tables (ILV)", "bytes": 364_883_728,
     "help": "What a dock is scored against: residue pairs the PDB has seen, between "
             "isoleucine, leucine and valine in helices. The usual one.",
     "needs": "docking"},
    {"id": "rpxdock_ailv_h", "label": "RPXDock tables (AILV)", "bytes": 475_573_948,
     "help": "The same with alanine, for tighter helix packing.",
     "needs": "docking with the ailv_h table"},
)

# Where the checkpoints come from, by the model id that carries them.
#
# Anonymous HTTPS -- no NGC account, no API key and no `complexa` CLI. These are
# the exact URLs upstream's own env/download_startup.sh fetches, which is worth
# knowing because "the weights are on NGC" reads like a credential path and this
# one is not: publish-weights.py downloads them with urllib like the IPD's.
#
# Three pairs rather than one set of six. Each protocol has its own denoiser
# *and* its own autoencoder, and the autoencoders are 4.1 GB each -- so a job
# that fetched all six would spend eighteen gigabytes to use seven. One model id
# per pair is what lets models_for() fetch only the pair the mode names.
#
# The sizes are measured, not from the model card: upstream's table says "~3 GB"
# per variant, which is the denoiser alone and about half of each pair.
NGC_MODELS = "https://api.ngc.nvidia.com/v2/models/org/nvidia/team/clara"

PROTEINA_WEIGHTS = {
    "proteina": {
        "ngc": "proteina_complexa", "version": "1.0",
        "checkpoint": "complexa.ckpt", "autoencoder": "complexa_ae.ckpt",
        "sizes": {"complexa.ckpt": 2_934_289_381,
                  "complexa_ae.ckpt": 4_100_101_779}},
    "proteina_ligand": {
        "ngc": "proteina_complexa_ligand", "version": "1.0",
        "checkpoint": "complexa_ligand.ckpt",
        "autoencoder": "complexa_ligand_ae.ckpt",
        "sizes": {"complexa_ligand.ckpt": 1_790_554_392,
                  "complexa_ligand_ae.ckpt": 4_100_184_649}},
    "proteina_ame": {
        "ngc": "proteina_complexa_ame", "version": "1.0",
        "checkpoint": "complexa_ame.ckpt",
        "autoencoder": "complexa_ame_ae.ckpt",
        "sizes": {"complexa_ame.ckpt": 1_792_013_880,
                  "complexa_ame_ae.ckpt": 4_100_197_925}},
}


def proteina_weight_urls(model: str) -> dict:
    """Every file one proteina model id needs, as filename -> URL.

    `?redirect=true` is what makes these ordinary downloads: NGC answers with a
    302 to a signed object URL, which urllib and wget both follow.
    """
    entry = PROTEINA_WEIGHTS[model]
    return {name: (f"{NGC_MODELS}/{entry['ngc']}/{entry['version']}"
                   f"/files?redirect=true&path={name}")
            for name in sorted(entry["sizes"])}


# The protein-target pair, named for the code that only ever wants that one --
# it is the default protocol and the only pair a deployment has to publish.
PROTEINA_CKPT = PROTEINA_WEIGHTS["proteina"]["checkpoint"]
PROTEINA_AE_CKPT = PROTEINA_WEIGHTS["proteina"]["autoencoder"]

# Published under the NVIDIA Open Model License, which permits commercial use;
# the code is Apache-2.0. Surfaced the same way ESM3's is, so whoever deploys
# this reads the terms rather than inheriting them.
PROTEINA_LICENCE = "https://huggingface.co/nvidia/NV-Proteina-Complexa-Protein-Target-160M-v1"

# The model card says Ampere, tested on A100. A g4dn is Turing, which is the
# deployment default -- so this is not a performance note, it is whether the
# job can run at all. Checked before a job starts rather than discovered as a
# CUDA error forty seconds in.
PROTEINA_ARCH = (8, 0)

# Its own interpreter, for the same reason ESM3 has one: upstream wants Python
# 3.12 and torch 2.7 on CUDA 12.6, and this image is built on 11.8 because that
# is what RFdiffusion's stack resolves against. Sharing one environment is how
# you discover that moving torch for one model broke the other.
#
# `uv venv --python 3.12` is what makes that possible on this image at all:
# Ubuntu 22.04 ships Python 3.10, upstream wants 3.12, and uv fetches a managed
# interpreter rather than needing a PPA added to the build.
PROTEINA_ROOT = os.environ.get("PROTEINCAD_PROTEINA_ROOT", "/opt/proteina")
PROTEINA_PYTHON = os.environ.get("PROTEINCAD_PROTEINA_PYTHON",
                                 PROTEINA_ROOT + "/.venv/bin/python")
PROTEINA_HOME = os.environ.get("PROTEINCAD_PROTEINA_HOME", "/opt/Proteina-Complexa")

# The checkout, pinned. Upstream's default branch is `dev` and there are no
# release tags, so "the newest commit" is not a version anybody can go back to
# -- and this is a model whose output is the product. A commit is.
PROTEINA_GIT = "https://github.com/NVIDIA-BioNeMo/Proteina-Complexa"
PROTEINA_COMMIT = "8fc6f5c85b38a2585ffaac555e708576dc4e8533"

# Upstream's own installer, run rather than reimplemented. `--minimal` is their
# name for the install without JAX, ColabFold and tmol -- which is to say
# without AlphaFold2, and so exactly the deployment this ships: the searches
# that need an AF2 reward are refused in validate_spec by name. Keeping their
# script means the torch, PyG, graphein and atomworks versions stay theirs.
PROTEINA_INSTALLER = "env/build_uv_env.sh"
PROTEINA_PYTHON_VERSION = "3.12"

# The directory the per-variant checkpoint directories sit in, not a checkpoint
# directory itself. One rule -- <root>/<model id> -- so the mount a job reads is
# derivable from the model id the mode names, and sqs_worker.py does not carry a
# second table of paths that could disagree with this one.
PROTEINA_CKPT_ROOT = os.environ.get("PROTEINCAD_PROTEINA_CKPTS", "/models")


def proteina_ckpt_dir(model: str = "proteina", root=None) -> Path:
    """Where one proteina model id's two checkpoints are mounted."""
    return Path(str(root or PROTEINA_CKPT_ROOT)) / model


# The protein-target pair's directory, which is the one every default job uses.
PROTEINA_CKPT_DIR = str(proteina_ckpt_dir("proteina"))

# Upstream ships one pipeline file per protocol. Named here rather than built
# from the mode id, because the mapping is not a pattern -- `motif` is `ame`
# upstream -- and a guessed filename fails inside Hydra with a stack trace
# instead of a sentence.
PROTEINA_PIPELINE = {
    "binder": "search_binder_local_pipeline.yaml",
    "ligand": "search_ligand_binder_local_pipeline.yaml",
    "motif": "search_ame_local_pipeline.yaml",
}

# The config tree inside the checkout, and the file in it that lists targets.
#
# Both matter because of how upstream's CLI finds configs: it passes the
# directory of whatever config file it was given as Hydra's `--config-path`. So
# a job gets its own target dictionary by being handed a *copy* of this tree
# with one file replaced -- 80 files and 260 kB, which is nothing per job -- and
# the checkout stays read-only and unmodified. The alternative, a Hydra
# `++generation.target_dict_cfg={...}` dict literal on the command line, puts
# file paths and hotspot lists through the override grammar's quoting rules.
PROTEINA_CONFIGS = "configs"
PROTEINA_TARGETS = "targets/targets_dict.yaml"

# `generate`, not `design`. Upstream's `design` is the four-step pipeline --
# generate, then filter, evaluate and analyze -- and the three after the first
# are the AlphaFold2 reward steps. proteinCAD does its own stage two with
# ProteinMPNN and ESMFold, so what it wants from Proteina is the model: the step
# their own table marks as the one that needs the GPU.
PROTEINA_STEP = "generate"


# Upstream's CLI refuses to do anything until it has been initialised, and the
# way it checks is this variable: `_check_complexa_init` in
# proteinfoundation/cli/cli_runner.py exits 1 on every command but a handful
# (init, demo, download, validate, status) unless COMPLEXA_INIT is set, with
#
#     Environment not initialized. Run:
#       complexa init <uv|docker>
#       source env.sh
#
# and nothing else. `generate` is not one of the exempt commands, so every
# Proteina job this deployment has ever submitted died at that line, before a
# config was read or a checkpoint opened -- which arrived here as "produced no
# structures" with those three lines as the tail.
#
# What `complexa init uv` actually does is write an env.sh that sources a .env
# and exports this; `source env.sh` is what sets it. There is no .env here and
# no shell to source one in: every variable that file would have set is set
# below, by this function, from the mounts this image has. So the honest thing
# is to declare the environment initialised rather than to generate and source
# a script that would only restate what is already here.
#
# The value is the runtime name upstream would have written -- uv, because that
# is what build_uv_env.sh made. Nothing in the generate path branches on it;
# only the check and upstream's own diagnostics read it.
PROTEINA_INIT = "uv"


def proteina_environment(extra: dict | None = None) -> dict:
    """The environment a Proteina run gets.

    Offline, like every other model here: the image never downloads anything,
    so the hub is told not to try rather than left to time out mid-job.
    """
    env = dict(os.environ)
    env.update({
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        # See PROTEINA_INIT: without this the CLI exits before it reads a
        # config, and the run reports no structures rather than why.
        "COMPLEXA_INIT": env.get("PROTEINCAD_COMPLEXA_INIT") or PROTEINA_INIT,
        # Only ever the fallback for a target whose path is not given, and every
        # target here gives one. Set anyway because the config interpolates it
        # unconditionally: `${oc.env:DATA_PATH}` with no default raises when the
        # variable is unset, and it would raise while resolving a branch of the
        # config this job does not use.
        "DATA_PATH": env.get("PROTEINCAD_PROTEINA_DATA", "/models/proteina/data"),
        # The same problem. The binder config's reward model is AF2RewardModel
        # with `af_params_dir: ${oc.env:AF2_DIR}`, and generate.py resolves the
        # whole of `cfg.generation` on its way to a log line -- so the *string*
        # has to resolve for the run to reach the model at all. Pointing it at
        # a directory that is not there is deliberate: nothing fetches AF2 in
        # this deployment, so a path that does not exist is the truthful value.
        #
        # It is only ever a string here. What stops the model opening it is
        # `++generation.reward_model=null` in `ProteinaGenerator.generate` --
        # this variable was never enough on its own, because `predict_step`
        # builds the reward whether or not the search uses one.
        "AF2_DIR": env.get("PROTEINCAD_AF2_DIR", "/models/af2-not-published"),
        # The ligand protocol's reward is RF3 rather than AF2, and its two
        # paths are interpolated the same unconditional way. Same treatment for
        # the same two reasons.
        "RF3_CKPT_PATH": env.get("PROTEINCAD_RF3_CKPT",
                                 "/models/rf3-not-published/rf3.ckpt"),
        "RF3_EXEC_PATH": env.get("PROTEINCAD_RF3_EXEC",
                                 "/models/rf3-not-published/rf3"),
    })
    env.update(extra or {})
    return env

# ------------------------------------------------------------------ placer
#
# PLACER, from the Baker lab: a graph neural network over *atoms* that rebuilds
# the side chains and any ligand in a small neighbourhood of a structure, and
# says how sure it is.
#
# It is not a fourth backbone engine. It answers a question the other three and
# the folding check all leave open. RFdiffusion, ESM3 and Proteina draw a
# backbone; ProteinMPNN gives it a sequence; ESMFold says whether that sequence
# folds back to that backbone. None of them looks at a side chain, and none of
# them looks at a ligand at all -- so a designed pocket came out of this app
# with no number on it whatsoever. "The fold check passed" says the chain is a
# protein. It does not say the hole in the middle of it is a binding site.
#
# What PLACER does say, from one structure and a place to look:
#
#   * given a ligand already in the file, where that ligand actually sits, and
#     whether the pose is determined or merely drawn;
#   * given no ligand, what the side chains around a residue you name do -- a
#     designed site whose rotamers come back fifty different ways is not a
#     site, however good its pLDDT.
#
# It is stochastic, so the answer is an ensemble rather than a structure, and
# the spread of that ensemble *is* the measurement. `prmsd` -- the model's own
# predicted deviation, in angstroms -- is the one upstream recommend: under 2 A
# is trustworthy, up to 4 is acceptable when `plddt` and `plddt_pde` are above
# 0.8, and above that the model is telling you it does not know.
#
# Three things about it are unlike every other model here, and all three are
# good news:
#
#   **The weights are in the repository.** 61 MB, BSD-3-Clause, the same licence
#   as the code and explicitly covering the weights. So there is nothing to
#   publish to S3, nothing in MODELS, nothing in the manifest and nothing for
#   `models_for` to fetch -- the checkout in the image *is* the deployment. See
#   the empty list in `models_for`.
#
#   **It runs without a GPU.** A model is 1-3 seconds on a card, about a minute
#   on eight CPU cores, and PLACER picks mps on Apple silicon on its own. That
#   makes it the only real model in this app that a laptop can run, which is why
#   there is a `placer` runner in design.py that does not involve a GPU box at
#   all.
#
#   **It needs no contig, no hotspots and no length.** The input is a structure
#   and a place in it. Which is what lets it be offered on anything on screen
#   rather than only on something this app designed.

PLACER_GIT = "https://github.com/baker-laboratory/PLACER"

# Pinned, like Proteina's and for the same reason: upstream commits to `main`
# and there are no release tags, so "the newest commit" is not a version
# anybody can go back to -- and the ensemble this draws is the product.
PLACER_COMMIT = "7dc5563300e7143582d85636bdd413d4c7688e9a"

# Proof the checkout landed, and deliberately the entry point rather than the
# README: a partial fetch that leaves documentation behind is still a checkout
# that cannot run.
PLACER_MARKER = "PLACER.py"

# In the home directory on a Mac, where no sudo is needed to make it -- and under
# two different names, because /opt/PLACER and /opt/placer are one folder on a
# filesystem that ignores case.
_PLACER_LOCAL = Path.home() / ".proteincad" / "placer"
PLACER_HOME = os.environ.get(
    "PROTEINCAD_PLACER_HOME",
    str(_PLACER_LOCAL / "checkout") if sys.platform == "darwin" else "/opt/PLACER")

# Its own virtualenv, for the reason the Dockerfile gives at length about ESM3
# and Proteina: torch here is pinned to the exact build DGL's wheels were
# compiled against, and PLACER wants a different one. Sharing an environment is
# how installing one model breaks another.
PLACER_ROOT = os.environ.get(
    "PROTEINCAD_PLACER_ROOT",
    str(_PLACER_LOCAL / "env") if sys.platform == "darwin" else "/opt/placer")
PLACER_PYTHON = os.environ.get("PROTEINCAD_PLACER_PYTHON",
                               PLACER_ROOT + "/bin/python")

# In the checkout, which is the whole point of the note above. Relative, so a
# checkout anywhere is self-describing.
PLACER_WEIGHTS = "weights/PLACER_model_1.pt"

# BSD-3-Clause, University of Washington, and the copyright notice says in so
# many words that it "covers both the source code and the model weights" --
# which is why they can be in an image at all. Surfaced the way ESM3's and
# Proteina's licences are, so whoever deploys this reads the terms.
PLACER_LICENCE = "https://github.com/baker-laboratory/PLACER/blob/main/LICENSE"

# Upstream's conda environment, as the pip equivalents. The torch version is
# exact because dgl's wheels load libraries named for the build they were made
# against -- the same trap DGL_STACKS exists to document -- but it is a
# PREFERENCE, not a pin: `resolve_dgl` is asked for this stack first and moves
# to the newest one DGL's bucket will actually serve if it has to. It has had
# to. On 2026-11-25 the bucket served no cp310 wheel for any torch older than
# 2.6, torch-2.3/cu121 having stopped being published at all, and a hard pin
# here is what turned that into an image build that could not finish.
#
# Neither of these is ever handed to pip on its own, because the one state that
# must not happen is a torch no dgl was built against: it imports, and then
# fails on `libgraphbolt_pytorch_<version>.so` with nothing to suggest why.
PLACER_TORCH = "2.3.1"
PLACER_CUDA = "cu121"
PLACER_PYTHON_VERSION = "3.10"

# openbabel is the awkward one. Upstream get it from conda-forge; there is no
# conda here, and the PyPI name is not `openbabel` -- that is an unrelated
# stub -- but `openbabel-wheel`, which publishes a built library for every
# platform this runs on, Linux and Apple silicon both. PLACER imports it at the
# top of PLACER.py, so it is not optional for any protocol.
# `e3nn==0.6.0` and not 0.5.4, which is what stood here and which **PyPI has
# never published**: the index goes 0.5.3, 0.5.5, and pip is all-or-nothing, so
# that one pin took openbabel-wheel, opt_einsum, networkx, pandas and scipy down
# with it and the Docker gate reported `No module named 'openbabel'` -- the last
# package it happens to import, not the cause. Two image builds were spent on
# it. `tools/check_pins.py` asks the index about every pin in this file and
# takes three seconds.
#
# 0.6.0 rather than the newest 0.5.x because it is the version this image is
# already proven to work with: the RFdiffusion layer installs `e3nn` unpinned,
# resolves it to 0.6.0, and its own import gate passes `e3nn`,
# `se3_transformer` and `rfdiffusion.inference.model_runners` on torch 2.6.0+
# cu124 and cp310 -- the same interpreter and the same torch these two
# environments get. It also declares `torch>=2.2.0`, which 2.6.0 satisfies, so
# installing it cannot move torch out from under dgl.
PLACER_DEPS = ("openbabel-wheel", "e3nn==0.6.0", "opt_einsum==3.4.0",
               "networkx>=3.2", "pandas==2.2.3", "scipy")

# SE3Transformer, which PLACER's network is built on (modules/SE3_network.py).
# NVIDIA publish it only as a subdirectory of DeepLearningExamples and not on
# PyPI, so it is a git install -- upstream's own environment file does exactly
# this. dllogger is its logging dependency and is a git install for the same
# reason.
PLACER_SE3 = ("se3-transformer @ git+https://github.com/NVIDIA/DeepLearningExamples.git"
              "#subdirectory=DGLPyTorch/DrugDiscovery/SE3Transformer")
PLACER_SE3_DEPS = ("dllogger @ git+https://github.com/NVIDIA/dllogger.git",)

# Apple silicon cannot run NVIDIA's SE3Transformer -- it imports nvtx and the
# DGL CUDA kernels -- so the mps path upstream document uses a fork. Named here
# so that a Mac install is a different wheel rather than a different procedure,
# and only ever reached on darwin.
#
# dgl's newest Mac wheel (2.2.0) carries libraries for torch up to 2.3.0 and not
# for PLACER_TORCH, and it imports `torchdata.datapipes`, which 0.11 removed.
# These are the versions in upstream's own placer_env_mac.yml.
PLACER_MAC_TORCH = ("torch==2.3.0", "torchdata==0.9.0", "pydantic")
PLACER_SE3_MPS = ("se3-transformer @ git+https://github.com/YaoYinYing/SE3Transformer"
                  "@rfdiffusion-mps-test")

# How many models make an answer. Upstream's FAQ: 50 is enough for side-chain
# work, 50-100 for a ligand pose, and more than 200 only when nothing is coming
# back confident. The cap is upstream's own warning about the crop -- a sample
# is cheap, but a job that asks for a thousand is a job nobody is waiting for.
PLACER_SAMPLES = 50
PLACER_SAMPLES_MAX = 400

# How many of the ranked models come back as structures. The ensemble's
# *statistics* are the measurement and they are computed over all of it; the
# coordinates are only worth returning for the ones somebody will look at.
PLACER_KEEP = 5

# Reported in batches so the progress bar moves and a cancel is honoured
# between them. The model stays loaded across batches -- it is one process --
# so the cost of splitting is re-parsing the input per batch, which is
# milliseconds against seconds of sampling.
PLACER_BATCH = 10

# How many models an inline score makes: what stage two uses when it scores
# the site of every design it produces, as opposed to a stage-three job scoring
# one structure.
#
# Fewer than PLACER_SAMPLES, and not because less is better. A standalone score
# asks "is this site determined?" of one structure, and fifty is upstream's
# number for that question. Inline, the question is which of eight designs has
# the better site -- a comparison, where what matters is that every design was
# asked the same thing the same number of times, and where the cost is
# multiplied by however many designs there are. Twenty keeps the scoring of
# eight designs to about a GPU minute rather than five.
PLACER_INLINE_SAMPLES = 20

# Which score ranks the models. Upstream's own list, with their recommendation
# first: "We have seen prmsd offer the best performance in docking tasks."
PLACER_RERANK = ("prmsd", "plddt", "plddt_pde")

# The bar, as upstream state it in the FAQ. Here rather than in the panel
# because the agent, the API and the UI all have to call the same ensemble good
# -- a second opinion about what 2.0 means is how two parts of one app disagree
# about whether a design worked.
PLACER_GOOD_PRMSD = 2.0
PLACER_FAIR_PRMSD = 4.0
PLACER_GOOD_PLDDT = 0.8


def placer_environment(base: dict | None = None) -> dict:
    """The environment a PLACER run gets.

    Offline like every other model here, and with the checkout on the path so
    `import PLACER` resolves without the script knowing where it was installed.

    OMP_NUM_THREADS is set because this is the one model that is expected to
    run on a CPU sometimes, and torch's default of "every core" is slower than
    eight on a laptop as well as being the whole machine.

    What is deliberately NOT here is TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD, which
    `environment` sets for RFdiffusion. torch 2.6 flipped `torch.load` to
    weights_only by default and PLACER.py calls it bare, so the question had to
    be asked when PLACER's torch moved off upstream's 2.3.1 -- but the answer
    is that PLACER_model_1.pt does not need it. Its pickle references three
    globals, OrderedDict, torch._utils._rebuild_tensor_v2 and
    torch.FloatStorage, all of which weights_only allows; loading it under 2.6
    with no arguments returns its 218 tensors. So the flag would buy nothing
    and would turn arbitrary-code-execution-on-unpickle back on for a file
    that does not need it. Do not add it here without a checkpoint that fails.
    """
    env = dict(base or os.environ)
    env.update({
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        # openbabel is loud about every valence it does not like on a de novo
        # ligand, and PLACER silences its log inside the process anyway; this
        # keeps the ones emitted before that line out of the job's output.
        "BABEL_LOGLEVEL": env.get("BABEL_LOGLEVEL", "0"),
        "PYTHONUNBUFFERED": "1",
    })
    env.setdefault("OMP_NUM_THREADS", str(min(8, os.cpu_count() or 1)))
    return env


# ----------------------------------------------------------- rfdiffusion-aa
#
#   RFdiffusionAA is the one engine here that conditions on something that is
#   not a protein. The other three draw a chain against a protein surface, a
#   motif, or nothing at all; this one draws a chain around a ligand that is
#   already in the coordinates -- a cofactor, a nucleotide, a metal ion -- with
#   that ligand's atoms present at every denoising step rather than approximated
#   by the residues near them.
#
#   Which is the gap it closes. Until it was here a design could be aimed at a
#   pocket but never at the thing in it: `includeLigands` decided whether a
#   ligand's atoms survived the crop, and then no model in the build looked at
#   them. A calcium site could be described and not designed.
#
#   Five facts about it shape everything below, and four of them are traps.
#
#   **One checkpoint, 1.3 GB.** No protocol chooses between weights, so there
#   is no `checkpoint_for` here and no eight-entry table: `inference.ckpt_path`
#   is ours and names the one file. The licence is BSD, University of
#   Washington, and its notice says it "covers both the source code and model
#   weights referenced for download in the README" -- which is what lets them
#   sit in the bucket beside RFdiffusion's.
#
#   **The contig is comma-separated and has to arrive as ONE list element.**
#   `contigs.py` reads `self.contigs[0].strip().split()` and splits each block
#   on commas, so `contigmap.contigs=[10-120,A84-87,10-120]` -- which is what
#   Hydra makes of an unquoted list -- becomes a three-element list whose first
#   element is `10-120`, and the run quietly designs 10-120 residues of nothing
#   while looking perfectly healthy. Upstream quote it in the README for this
#   reason. `rfaa_contig_arg` is the one place that quoting happens.
#
#   **The input file needs at least one protein residue, even for a design that
#   keeps none of it.** `aa_model.make_indep` numbers the ligand with
#   `arange(max(idx_prot), ...)`, and `max()` of an empty array raises -- so a
#   file holding nothing but the ion fails five frames inside the sampler. The
#   contig decides what is kept afterwards, and `150-150` keeps none of it. So
#   a crop travels with the ligand whether or not the protocol uses it, and
#   `validate_rfaa_spec` refuses a file with no protein rather than letting
#   that arrive as a ValueError from numpy.
#
#   **The ligand is matched by residue NAME, and every copy of that name is
#   taken as one molecule.** `filter_het` keeps every HETATM whose name columns
#   hold the string asked for, hands the lot to openbabel as a single molecule
#   and bonds it as one graph. Two calciums in the crop are therefore not "the
#   calcium"; they are one two-atom ligand that does not exist. The spec
#   builder writes exactly one copy for this reason and says which.
#
#   **A covalent ligand is refused upstream, by design.** `filter_het` raises
#   when a CONECT record joins a ligand atom to anything outside the ligand.
#   Nothing here needs to do that check, but it is worth knowing that is what
#   the message means when it happens.

RFAA_GIT = "https://github.com/baker-laboratory/rf_diffusion_all_atom.git"

# Pinned, like Proteina's and PLACER's. This repository has no release tags and
# its last commit is from March 2024, so the pin costs nothing today and is the
# difference between a reproducible design and a rebuild that silently picked up
# a new sampler.
RFAA_COMMIT = "f913a19e16f30858ce7a724fe028475b1871319c"

# Proof the checkout landed. The entry point rather than the README, for the
# reason PLACER_MARKER gives: documentation left behind by a partial fetch is
# still a checkout that cannot run.
RFAA_MARKER = "run_inference.py"

# The submodule. RFdiffusionAA is a thin diffusion wrapper around
# RoseTTAFold-All-Atom, which arrives as `lib/rf2aa` with a `rf2aa` symlink
# beside the entry point -- so `import rf2aa` resolves from the repo root once
# the submodule is there, and resolves to a broken symlink when it is not.
# Checked by name in `diagnose`, because the failure is otherwise an
# ImportError about a package that appears to be present.
RFAA_SUBMODULE = "lib/rf2aa"
RFAA_SUBMODULE_MARKER = "lib/rf2aa/rf2aa/chemical.py"

RFAA_HOME = os.environ.get("PROTEINCAD_RFAA_HOME", "/opt/rf_diffusion_all_atom")

# Its own virtualenv, for the reason the Dockerfile gives at length about ESM3,
# Proteina and PLACER: torch here is pinned to the exact build DGL's wheels were
# compiled against, and that is not the torch RFdiffusion's own stack settles
# on. Sharing an environment is how installing one model breaks another.
RFAA_ROOT = os.environ.get("PROTEINCAD_RFAA_ROOT", "/opt/rfaa")
RFAA_PYTHON = os.environ.get("PROTEINCAD_RFAA_PYTHON", RFAA_ROOT + "/bin/python")

# Where setup puts the checkpoint, and where a job looks for it. One file, so
# this is the file rather than a directory -- unlike RFdiffusion, which chooses
# between eight and is given `inference.model_directory_path`.
RFAA_WEIGHTS_DIR = os.environ.get("PROTEINCAD_RFAA_WEIGHTS", "/models/rfdiffusion_aa")
RFAA_WEIGHTS_FILE = "RFDiffusionAA_paper_weights.pt"
RFAA_WEIGHTS_URL = ("http://files.ipd.uw.edu/pub/RF-All-Atom/weights/"
                    + RFAA_WEIGHTS_FILE)

# Measured with a HEAD request rather than taken from the README, which does not
# state it. Checked after the download for the reason PROTEINA_WEIGHTS gives:
# a checkpoint that is the wrong bytes loads without complaining.
RFAA_WEIGHTS_BYTES = 1_337_064_321

RFAA_LICENCE = ("https://github.com/baker-laboratory/rf_diffusion_all_atom/"
                "blob/main/LICENSE")

# Upstream's sanctioned install is an Apptainer image (`rf_se3_diffusion.sif`),
# which is not a thing this deployment can run: the worker is already a
# container and nesting one inside it needs privileges the ECS task does not
# have. So the environment is built from the same pieces the .sif holds, by the
# route RoseTTAFold-All-Atom's own Dockerfile takes.
#
# torch is a PREFERENCE and not a pin, exactly as PLACER_TORCH is: dgl's wheels
# load libraries named for the build they were made against, and `resolve_dgl`
# is asked for this stack first and moves to the newest one DGL's bucket will
# actually serve. 11.8 is upstream's own (`environment.yaml` pins
# cuda-version=11.8 and dgl=1.1.2 built against cuda112).
RFAA_TORCH = "2.3.1"
RFAA_CUDA = "cu121"
RFAA_PYTHON_VERSION = "3.10"

# Everything the two checkouts import that is not torch, dgl or SE3Transformer.
#
# Derived by parsing every `.py` in both trees and keeping the third-party
# top-level names, rather than from upstream's frozen conda solve -- which is a
# full environment specification for one CUDA build and names two hundred
# packages, most of them for the MSA tooling only structure prediction uses.
#
# It was first derived by reading the import lines of the four files that
# obviously matter -- run_inference.py, aa_model.py, inference/model_runners.py
# and rf2aa/util.py -- and that was wrong in the way this shortcut is always
# wrong. `run_inference.py` imports `idealize_backbone` at module scope, and
# that file imports `fire` and `tqdm`; so the first real run died with
# `ModuleNotFoundError: No module named 'fire'` after a machine had booted, an
# image had been pulled and a job had been accepted. Four files read carefully
# is a guess. The whole tree parsed is a list.
#
# Three of these are worth naming individually.
#
# `openbabel-wheel`, for the reason PLACER_DEPS gives: the PyPI name is not
# `openbabel` -- that is an unrelated stub -- and `rf2aa.util` imports it at
# module scope, so it is not optional for any protocol.
#
# `fire` and `tqdm` come only from `idealize_backbone.py`, the step that writes
# the oxygen back onto a finished backbone. They look peripheral and are not:
# the module is imported at the top of the entry point, so without them nothing
# runs at all.
#
# e3nn is pinned to the same version as PLACER_DEPS, for the reason written
# there: 0.5.4 was never published and this is the one the image is proven on.
#
# What is deliberately NOT here is `ipdb`. `aa_model.assert_has_coords` catches
# its own assertion, prints it, and then opens a debugger -- on a headless
# worker that is at best an immediate EOF and at worst a job holding the card
# until the hour limit kills it. Leaving it out makes that a clean exit with
# upstream's own message already printed above it, and HINTS below says what
# the resulting ModuleNotFoundError actually means.
RFAA_DEPS = ("hydra-core", "omegaconf", "icecream", "assertpy", "networkx>=3.2",
             "e3nn==0.6.0", "opt_einsum==3.4.0", "scipy", "pandas==2.2.3",
             "openbabel-wheel", "deepdiff", "fire", "tqdm")

# SE3Transformer, which the network is built on. Unlike PLACER, this one is NOT
# a git install from NVIDIA's DeepLearningExamples: RoseTTAFold-All-Atom vendors
# it at `rf2aa/SE3Transformer` and its own Dockerfile installs that copy
# (`pip install -e ./RoseTTAFold-All-Atom/rf2aa/SE3Transformer --no-deps`). So
# the version is pinned by the submodule pin, which is better than pinning a
# branch of somebody else's monorepo, and there is nothing to fetch.
#
# --no-deps is upstream's own flag and matters: its requirements.txt asks for
# e3nn==0.3.3 and wandb, neither of which the diffusion path uses and the first
# of which would walk e3nn backwards.
RFAA_SE3_SUBDIR = "lib/rf2aa/rf2aa/SE3Transformer"
RFAA_SE3_DEPS = ("dllogger @ git+https://github.com/NVIDIA/dllogger.git",)

# Upstream's two documented step counts, carried into the two protocols'
# defaults below: 100 for a ligand-only binder and 200 for a ligand with a
# protein motif. Named here so the modes and the time estimate agree.
RFAA_STEPS_LIGAND = 100
RFAA_STEPS_MOTIF = 200


# The two directories RFdiffusionAA writes inside its own checkout, and the
# reason this deployment has to know their names.
#
# `diffusion.py` keeps two computed caches beside its own source, and both paths
# are built from `os.path.dirname(os.path.abspath(__file__))`:
#
#   Diffuser.__init__   -> <checkout>/cached_schedules   (the IGSO3 tables)
#   get_chi_betaT       -> <checkout>/schedule_cache     (the chi schedule)
#
# Neither is reachable from the config, and that is the whole difference from
# plain RFdiffusion: that fork grew `inference.schedule_directory_path` for
# exactly this problem (see the parent generator, which passes it) and this one
# never did. There is no key to set, so the only fix is to put something
# writable at the path. Without it the first real hosted run died:
#
#   OSError: [Errno 30] Read-only file system:
#     '/opt/rf_diffusion_all_atom/cached_schedules'
#
# Both of them, not just the one that crashed. The first is reached in
# `Sampler.__init__` and the second in `Denoise`, which is constructed per
# design -- so fixing only the one in the traceback moves the same failure a
# minute later into the run, which is the expensive way to find out.
RFAA_CACHE_DIRS = ("cached_schedules", "schedule_cache")

# A read-only copy of those two directories, computed once at image build time,
# that `rfaa_prepare_cache` copies into the writable ones before a run.
#
# Not a micro-optimisation. The writable directory is the job's own scratch
# space, so it starts empty every time, and what upstream puts in it is a
# 500x1000 table of floats per sigma schedule plus a chi schedule built by half
# a million torch calls in a Python loop. That is minutes of a GPU instance's
# time, paid per job, for a result that is identical every job.
#
# Absent, nothing breaks: the copy is skipped and upstream computes what it
# needs into the writable directory, exactly as it does on Colab. That is why
# the build step that makes this is allowed to fail without failing the build
# -- a missing seed costs time, and only time.
RFAA_CACHE_SEED = os.environ.get("PROTEINCAD_RFAA_CACHE_SEED",
                                 "/opt/rfaa-schedule-cache")


def rfaa_environment(home: Path, base: dict | None = None) -> dict:
    """The environment an RFdiffusionAA run gets.

    `run_inference.py` sits at the repo root and imports `aa_model`, `util`,
    `inference.*` and `rf2aa.*` as top-level names, so the root is what has to
    be on the path -- and `rf2aa` resolves through the symlink into the
    submodule from there. Put on PYTHONPATH rather than pip-installed so the
    checkout stays read-only, which is the same arrangement `environment` uses
    for RFdiffusion.

    TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD is set for the reason it is set there,
    and unlike `placer_environment` -- which deliberately does not set it --
    this one has been checked against the file. torch 2.6 made
    `torch.load(weights_only=True)` the default, and the pickle inside
    `RFDiffusionAA_paper_weights.pt` names, besides `OrderedDict` and the
    tensor rebuilders:

        mask_generator.get_diffusion_mask_simple
        mask_generator.get_triple_contact
        metrics.contigs
        metrics.displacement
        numpy.core.multiarray._reconstruct, numpy.ndarray, numpy.dtype
        _codecs.encode, typing.OrderedDict

    None of those is on the weights_only allowlist, so without this the load
    fails -- and it fails at the first job rather than at the build, because
    the image's assertion imports the stack and never opens the checkpoint.
    (Read without downloading the 1.3 GB: a .pt is a zip, `data.pkl` is one
    member of it, and `pickletools.genops` lists the globals a loader would
    resolve without unpickling anything.)

    The first four of those are why `home` goes on PYTHONPATH here and not
    merely for the imports in the docstring above. `mask_generator` and
    `metrics` are modules at the root of the checkout -- the checkpoint was
    saved by the training repo and refers to its functions by module path --
    so a full unpickle has to be able to import them. Both are present at
    RFAA_COMMIT. Take the root off the path and the checkpoint stops loading
    with `ModuleNotFoundError: No module named 'mask_generator'`, which reads
    as a broken install rather than a missing path.

    BABEL_LOGLEVEL is set for the reason placer_environment sets it -- openbabel
    is loud about every valence it does not like on a ligand it was not trained
    to see, and that is hundreds of lines in front of the run's own output.
    """
    env = dict(base if base is not None else os.environ)
    paths = [str(home)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env.setdefault("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD", "1")
    env.setdefault("BABEL_LOGLEVEL", "0")
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


def rfaa_prepare_cache(home: Path, seed: str = "") -> list:
    """Make RFdiffusionAA's two schedule caches usable, and report what is not.

    Returns problems in the shape `problems()` uses: empty means a run can
    write what it needs to write. Idempotent, and cheap enough to call twice --
    the copy is skipped file by file when the destination is already there.

    Writability is tested by writing, not by asking. `os.access(W_OK)` answers
    from the mode bits, and the mode bits on a read-only bind mount are
    whatever the image layer underneath it says; the question here is whether a
    write succeeds, so the check is a write. This is the same lesson as the
    probe above: a gate that does not do the thing does not test the thing.

    What the failure looks like if this is skipped is a GPU instance booting, a
    checkpoint loading, and then `OSError: [Errno 30] Read-only file system` --
    so a problem returned here is worth a refused job.
    """
    problems = []
    source = Path(seed or RFAA_CACHE_SEED)
    for name in RFAA_CACHE_DIRS:
        target = Path(home) / name
        probe = target / ".proteincad-writable"
        try:
            target.mkdir(parents=True, exist_ok=True)
            probe.touch()
            probe.unlink()
        except OSError as problem:
            problems.append(
                f"{target} is not writable ({problem.strerror or problem}). "
                "RFdiffusionAA computes a schedule cache there, and the path is "
                "hardcoded against its own source -- there is no config key to "
                "move it, unlike RFdiffusion's inference.schedule_directory_path. "
                "The worker mounts a writable directory over "
                + " and ".join(RFAA_CACHE_DIRS)
                + "; a container started without those two mounts cannot run "
                "this engine.")
            continue
        if not source.is_dir():
            continue
        for file in sorted((source / name).glob("*")):
            if not file.is_file():
                continue
            landing = target / file.name
            if landing.exists():
                continue
            try:
                shutil.copyfile(file, landing)
            except OSError as problem:
                # Said and not raised: a seed that will not copy costs the run
                # the time of computing the schedule itself, which is what
                # happens anyway on a machine that has no seed.
                print(f"[proteincad] could not seed {landing}: {problem}", flush=True)
    return problems


# Asked of the interpreter that will run the model, which is not the one running
# this. Kept separate from PROBE above because the module list IS the diagnosis
# -- `rfdiffusion` is not importable here and `aa_model` is not importable
# there, and a probe that asked for both would report a healthy environment as
# broken.
#
# `run_inference` is last and is the one that matters: it is the script a job
# actually executes, so importing it is the only check that covers what the run
# covers. The rest are here to say *which* part is broken when something is,
# and they were once the whole list -- which is how an environment with no
# `fire` in it passed this probe, passed the image build's assertion, accepted
# a job, booted a GPU and then died on the first import. A preflight that does
# not import the entry point is not a preflight.
#
# Importing it is safe and does not run anything: `main` is `@hydra.main`-
# decorated and called only under `if __name__ == "__main__"`.
RFAA_PROBE = r'''
import importlib, json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3]),
       "tag": "cp%d%d" % sys.version_info[:2], "modules": {}}
try:
    import torch
    out["torch"] = torch.__version__
    out["cuda_build"] = torch.version.cuda
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
except BaseException as error:
    out["torch"] = None
    out["cuda"] = False
    out["torch_error"] = "%s: %s" % (type(error).__name__, error)
for name in ("dgl", "e3nn", "hydra", "omegaconf", "icecream", "assertpy",
             "openbabel", "fire", "tqdm", "se3_transformer", "rf2aa",
             "rf2aa.chemical", "aa_model", "inference.model_runners",
             "idealize_backbone", "run_inference"):
    try:
        module = importlib.import_module(name)
        out["modules"][name] = "ok"
        if name == "dgl":
            out["dgl"] = getattr(module, "__version__", "unknown")
    except BaseException as error:
        out["modules"][name] = "%s: %s" % (type(error).__name__, error)
print("PROBE " + json.dumps(out))
'''


def rfaa_probe(python: str, home: Path, timeout: int = 600) -> dict:
    """Run RFAA_PROBE in `python` and return what it found."""
    try:
        done = subprocess.run([python, "-c", RFAA_PROBE], capture_output=True,
                              text=True, timeout=timeout,
                              env=rfaa_environment(home), cwd=str(home)
                              if Path(home).is_dir() else None)
    except Exception as error:                    # noqa: BLE001 - reported
        return {"error": f"could not run {python}: {error}", "modules": {}}
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("PROBE "):
            return json.loads(line[6:])
    tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-5:]
    return {"error": f"{python} did not answer: " + " / ".join(tail), "modules": {}}


# ---------------------------------------------------------- rfdiffusion3
#
# The fifth engine, and the broadest. One model, one checkpoint, and a job that
# is a JSON document rather than a command line: what is held, atom by atom;
# what is to be built; which atoms are hotspots; which are to be buried; which
# residues are a motif whose place in the sequence is the model's to choose.
# Protein, ligand, metal, DNA and RNA are all things it can be conditioned on,
# and a symmetric assembly can be built around something that is not symmetric
# -- which is a ring around an axle, and nothing else here can do that.
#
# WHAT WAS RUN, AND WHERE
# -----------------------
# Every claim in this section was checked against rc-foundry 1.0.0 with the
# published weights on 28 Nov 2026, on Apple silicon (mps): an unconditional
# monomer, a binder with atom hotspots, a ligand held and a ligand free, a
# four-residue theozyme with two ligands, an indexed motif, C4 and D2
# assemblies, a C3 ring around an asymmetric axle, a cyclic peptide, an RNA
# binder, fixed-backbone redesign, and partial diffusion. What was NOT run is
# CUDA, so nothing here is a claim about speed or memory on a T4 or an L4.
#
# FIVE THINGS UPSTREAM DO NOT SAY, WHICH ARE ENCODED BELOW
# --------------------------------------------------------
# * **`redesign_motif_sidechains` does nothing in 1.0.0.** `load_input` fills
#   in `select_fixed_atoms: True` when it is absent, and the default is then
#   applied on top of the relaxation the flag asked for -- so every atom stays
#   fixed. A run with it returns the input, identical, and reports success: 40
#   residues of 40 unchanged. `redesign` here writes the selections out.
# * **`is_symmetric_motif` defaults to True, and that is wrong for an axle.**
#   With it the symmetry frames are read off the input's own chains, so a lone
#   axle is refused ("Multiplicity: 1"). False takes them from the symmetry id.
# * **Partial diffusion holds everything unless told otherwise** -- the same
#   `select_fixed_atoms: True` default -- and returns no index map.
# * **A residue number may not go down within a chain.** One of upstream's own
#   shipped examples fails on it.
# * **A ligand sharing a chain with protein is moved to another chain on the
#   way in**, so a selection by chain and number then names nothing. Every
#   ligand is given a chain of its own before the model sees the file.
# The `rfd3` extra is one line -- pydantic -- and is written out so that the pin
# is a plain one `tools/check_pins.py` can ask PyPI about.
RFD3_DEPS = ("rc-foundry==1.0.0", "pydantic>=2.8")
RFD3_VERSION = "1.0.0"
RFD3_MODULE = "rfd3.cli"

# BSD, University of Washington, and like RFdiffusionAA's the notice covers
# "both the source code and model weights referenced for download in the
# README" -- which is what lets the checkpoint sit in a bucket.
RFD3_LICENCE = "https://github.com/RosettaCommons/foundry/blob/production/LICENSE.md"

RFD3_WEIGHTS_FILE = "rfd3_latest.ckpt"
RFD3_WEIGHTS_URL = ("https://files.ipd.uw.edu/pub/rfd3/"
                    "rfd3_foundry_2025_12_01_remapped.ckpt")
RFD3_WEIGHTS_BYTES = 2_690_316_669

# Where it lives. Two answers, because this is the one backbone engine here
# that a laptop can genuinely run: on a GPU machine it is beside the others
# under /opt, and on a Mac it is in the home directory, where no sudo is needed
# to make it.
_RFD3_LOCAL = Path.home() / ".proteincad" / "rfd3"
RFD3_ROOT = os.environ.get("PROTEINCAD_RFD3_ROOT",
                           str(_RFD3_LOCAL) if sys.platform == "darwin" else "/opt/rfd3")
RFD3_PYTHON = os.environ.get("PROTEINCAD_RFD3_PYTHON", RFD3_ROOT + "/bin/python")
RFD3_WEIGHTS_DIR = os.environ.get(
    "PROTEINCAD_RFD3_WEIGHTS",
    str(_RFD3_LOCAL / "weights") if sys.platform == "darwin" else "/models/rfdiffusion3")

# rc-foundry asks for torch >= 2.11 and Python >= 3.12, which is nobody else's
# torch and nobody else's Python: RFdiffusion's is pinned to whatever DGL built
# against, Proteina's is 2.7. So it has an environment of its own, like them.
#
# cu126 rather than the cu130 PyPI now serves by default, because the CUDA
# minor-version rule lets a 12.x wheel run on any driver from 525 up and the
# machine's driver is the AMI's to choose. Proteina's torch is cu126 on the same
# machine, so this asks nothing new of it.
RFD3_PYTHON_VERSION = "3.12"
RFD3_TORCH = "2.11.0"
RFD3_CUDA = "cu126"

# Upstream ask for this by name: earlier pips trust a certificate authority
# that has been withdrawn.
RFD3_PIP = "pip>=26.2.2"

# Upstream's own step count. Two hundred, not RFdiffusion's fifty.
RFD3_STEPS = 200

# What a whole-atom design costs is not known on these cards, and a number made
# up here would be believed. The default is small and the run is per-design, so
# a job that is too big loses designs rather than everything.
RFD3_DEFAULT_DESIGNS = 1


def rfd3_device(spec: dict | None = None) -> str:
    """Which device to ask for, or "" to let upstream choose.

    `FOUNDRY_DEVICE` is upstream's own switch. It is set in two cases. On a Mac,
    partial diffusion cannot run on mps at all -- the noise level is carried as
    a float64 annotation and Metal has no float64, so it dies with `Cannot
    convert a MPS Tensor to float64` -- and it runs on the CPU instead, which
    for the sizes involved is seconds. And on Linux it is pinned to cuda,
    because upstream's fallback when there is no card is to log an error and
    carry on on the CPU, which on a machine somebody is paying for a GPU on is
    an hour of nothing.
    """
    asked = os.environ.get("PROTEINCAD_RFD3_DEVICE", "").strip().lower()
    if asked:
        return asked
    if sys.platform == "darwin":
        run = (spec or {}).get("run") or {}
        mode = str((spec or {}).get("mode") or "")
        if mode == "partial" or run.get("partialT") not in (None, ""):
            return "cpu"
        return ""
    return "cuda"


def rfd3_environment(spec: dict | None = None, work: Path | None = None,
                     base: dict | None = None) -> dict:
    """The environment a run gets.

    Nothing here may reach the network: the container has none, and neither the
    spec builder nor the sampler needs any -- AtomWorks falls back to the
    chemical component dictionary biotite ships. WANDB is imported by the
    package and is told to stay off, because a library that phones home from a
    design job is a library that hangs in a container with no network.

    The compile cache and numba's are pointed at the job's own scratch. The
    first is only used when somebody turns compilation on; the second is
    written beside the source otherwise, which is a read-only layer.
    """
    env = dict(base if base is not None else os.environ)
    device = rfd3_device(spec)
    if device:
        env["FOUNDRY_DEVICE"] = device
    env.setdefault("WANDB_MODE", "disabled")
    env.setdefault("WANDB_SILENT", "true")
    env.setdefault("HYDRA_FULL_ERROR", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    # typer draws its traceback in a box with the terminal's width, which breaks
    # the one line worth reading across three. Wide and plain, please.
    env.setdefault("TERMINAL_WIDTH", "240")
    env.setdefault("COLUMNS", "240")
    env.setdefault("_TYPER_STANDARD_TRACEBACK", "1")
    if work is not None:
        env.setdefault("RFD3_COMPILE_CACHE_DIR", str(Path(work) / "compile"))
        env.setdefault("NUMBA_CACHE_DIR", str(Path(work) / "numba"))
    return env


# Asked of the interpreter that will run the model. `rfd3.run_inference` is the
# one that matters and is here for the reason RFAA_PROBE ends with
# `run_inference`: it is what a job executes, so importing it is the only check
# that covers what a job covers.
RFD3_PROBE = r'''
import importlib, json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3]), "modules": {}}
try:
    import torch
    out["torch"] = torch.__version__
    out["cuda_build"] = torch.version.cuda
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
    out["mps"] = bool(torch.backends.mps.is_available())
except BaseException as error:
    out["torch"] = None
    out["cuda"] = False
    out["mps"] = False
    out["torch_error"] = "%s: %s" % (type(error).__name__, error)
for name in ("atomworks", "biotite", "lightning", "hydra", "pydantic",
             "rfd3", "rfd3.inference.input_parsing", "rfd3.engine",
             "rfd3.run_inference", "rfd3.cli"):
    try:
        importlib.import_module(name)
        out["modules"][name] = "ok"
    except BaseException as error:
        out["modules"][name] = "%s: %s" % (type(error).__name__, error)
try:
    from importlib.metadata import version
    out["foundry"] = version("rc-foundry")
except BaseException:
    out["foundry"] = None
print("PROBE " + json.dumps(out))
'''


def rfd3_probe(python: str, timeout: int = 600) -> dict:
    """Run RFD3_PROBE in `python` and return what it found."""
    try:
        done = subprocess.run([python, "-c", RFD3_PROBE], capture_output=True,
                              text=True, timeout=timeout, env=rfd3_environment())
    except Exception as error:                    # noqa: BLE001 - reported
        return {"error": f"could not run {python}: {error}", "modules": {}}
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("PROBE "):
            return json.loads(line[6:])
    tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-5:]
    return {"error": f"{python} did not answer: " + " / ".join(tail), "modules": {}}


# -------------------------------------------------------------- boltz-1
#
# A predictor rather than a generator: sequences in, coordinates out, with a
# confidence on every interface. It answers two questions here.
#
#   * `kind: "predict"` -- what does this complex look like, and how sure is the
#     model that the parts touch? Nothing else in this build says anything about
#     an interface: ESMFold folds one chain, PLACER scores one site.
#   * the folding check inside stage two, in place of ESMFold. Unlike ESMFold it
#     can predict an assembly, which is what a ring or a two-chain binder is.
#
# Upstream is the `boltz` package, which now ships Boltz-2 as well. What is run
# is `--model boltz1`, said explicitly because the package's default is the
# other one.
#
# WHAT UPSTREAM DOES THAT IS EASY TO MISS
# ---------------------------------------
# Read from boltz 2.2.1's source; nothing in this section has been run on a GPU
# by this project yet.
#
# * **Failure exits 0.** An input that cannot be parsed prints `Failed to
#   process ... Skipping`, and an out-of-memory prints `ran out of memory,
#   skipping batch`. Both leave a successful exit and no file. So what decides
#   whether a run worked is whether the structure is there.
# * **A protein with no `msa` key is dropped**, unless an alignment server was
#   asked for. There is no network in the container, so every protein here says
#   `empty` or names a file.
# * **Chains with one sequence are one entity**, and the first one's cyclic flag
#   and modifications are used for all of them. Differing ones are refused here.
# * **One pocket per job, at 6 angstroms.** No contact constraints, no
#   templates: both are Boltz-2's.
# * **Every ligand in the PDB it writes is called LIG**, residue 1. The names
#   are put back by `boltz_restore`.
# * **`--no_kernels`**: on a card of compute capability 8 or newer the kernels
#   default on, and they need packages that are not installed here.
BOLTZ_DEPS = ("boltz==2.2.1",)
BOLTZ_VERSION = "2.2.1"
BOLTZ_MODULE = "boltz.main"
BOLTZ_MODEL = "boltz1"
BOLTZ_LICENCE = "https://github.com/jwohlwend/boltz/blob/main/LICENSE"

# Pinned to a revision rather than `main`, so that what is published is the file
# the size and the hash beside it describe. MIT, code and weights.
_BOLTZ_HUB = ("https://huggingface.co/boltz-community/boltz-1/resolve/"
              "7c1d83b779e4c65ecc37dfdf0c6b2788076f31e1/")
BOLTZ_WEIGHTS = {
    "boltz1_conf.ckpt": {
        "url": _BOLTZ_HUB + "boltz1_conf.ckpt", "bytes": 3_595_352_714,
        "sha256": "fea245d912c570ec117b2277c2719f312a6fc109c07b6f6ef741690ee775c2f5"},
    "ccd.pkl": {
        "url": _BOLTZ_HUB + "ccd.pkl", "bytes": 345_859_128,
        "sha256": "2d3b2f03a3c5665944adba51e33263511e51b21c9cd05d902f9c4b7c1e58d2f4"},
}

BOLTZ_ROOT = os.environ.get("PROTEINCAD_BOLTZ_ROOT", "/opt/boltz")
BOLTZ_PYTHON = os.environ.get("PROTEINCAD_BOLTZ_PYTHON", BOLTZ_ROOT + "/bin/python")
BOLTZ_WEIGHTS_DIR = os.environ.get("PROTEINCAD_BOLTZ_WEIGHTS", "/models/boltz1")
# The same Python and torch as RFdiffusion3, on purpose: it is what lets one
# image hold both over a single copy of torch. Its other requirements do not
# agree with RFdiffusion3's, so the two still have an environment each.
BOLTZ_PYTHON_VERSION = "3.12"

# Upstream's defaults, written down so the panel can show them.
BOLTZ_RECYCLES = 3
BOLTZ_STEPS = 200
BOLTZ_STEP_SCALE = 1.638
BOLTZ_SAMPLES = 1

# How an answer is read. The ipTM bands are the ones published for this class
# of model: above 0.8 confident, below 0.6 probably wrong, between them not
# evidence either way. ipAE under 10 is the usual bar for a designed interface.
BOLTZ_GOOD_IPTM = 0.8
BOLTZ_FAIR_IPTM = 0.6
BOLTZ_GOOD_IPAE = 10.0
BOLTZ_GOOD_PLDDT = 80.0
BOLTZ_GOOD_RMSD = 2.0
# A target that comes back this far from the structure it was read from was not
# predicted, and an interface score against it is about a different molecule.
BOLTZ_TARGET_RMSD = 4.0

# A sanity bound, not a claim about memory: what fits a card is found out by
# the card, and the out-of-memory is reported as one.
BOLTZ_MAX_RESIDUES = 2000
BOLTZ_MAX_MSA = 2_000_000
BOLTZ_IDS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"

BOLTZ_ALPHABET = {"protein": frozenset("ACDEFGHIKLMNPQRSTVWYX"),
                  "dna": frozenset("ACGTN"), "rna": frozenset("ACGUN")}

BOLTZ_NO_MSA = (
    "predicted from the sequence alone, with no alignment. That is the right way to "
    "check a designed protein, which has no relatives to align. For a natural protein it "
    "is much weaker, so give it an alignment or read its part of the answer with care.")


def boltz_accelerator() -> str:
    """What to ask Lightning for. On Linux a GPU or nothing: upstream's CPU path
    works and is hours, which on a machine billed by the second is a bad
    surprise rather than a fallback."""
    asked = os.environ.get("PROTEINCAD_BOLTZ_DEVICE", "").strip().lower()
    if asked in ("cpu", "gpu"):
        return asked
    return "cpu" if sys.platform == "darwin" else "gpu"


def boltz_environment(work: Path | None = None, base: dict | None = None) -> dict:
    """The environment a run gets: no network, and every cache in the job's own
    scratch, because the filesystem it runs on is read-only."""
    env = dict(base if base is not None else os.environ)
    env.setdefault("WANDB_MODE", "disabled")
    env.setdefault("WANDB_SILENT", "true")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("COLUMNS", "240")
    if work is not None:
        env.setdefault("NUMBA_CACHE_DIR", str(Path(work) / "numba"))
        env.setdefault("MPLCONFIGDIR", str(Path(work) / "mpl"))
    return env


BOLTZ_PROBE = r'''
import importlib, json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3]), "modules": {}}
try:
    import torch
    out["torch"] = torch.__version__
    out["cuda_build"] = torch.version.cuda
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
except BaseException as error:
    out["torch"], out["cuda"] = None, False
    out["torch_error"] = "%s: %s" % (type(error).__name__, error)
for name in ("numpy", "rdkit", "pytorch_lightning", "numba", "boltz", "boltz.main"):
    try:
        importlib.import_module(name)
        out["modules"][name] = "ok"
    except BaseException as error:
        out["modules"][name] = "%s: %s" % (type(error).__name__, error)
print("PROBE " + json.dumps(out))
'''


def boltz_probe(python: str, timeout: int = 600) -> dict:
    """Run BOLTZ_PROBE in `python` and return what it found."""
    try:
        done = subprocess.run([python, "-c", BOLTZ_PROBE], capture_output=True,
                              text=True, timeout=timeout, env=boltz_environment())
    except Exception as error:                    # noqa: BLE001 - reported
        return {"error": f"could not run {python}: {error}", "modules": {}}
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("PROBE "):
            return json.loads(line[6:])
    tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-5:]
    return {"error": f"{python} did not answer: " + " / ".join(tail), "modules": {}}


# ----------------------------------------------------------- ligandmpnn
#
# Stage two's second sequence designer: ProteinMPNN that can see what is bound
# to the protein. ProteinMPNN is given a backbone and nothing else, so a pocket
# built around a haem, an ion or a strand of DNA is sequenced as though it were
# empty -- the residues that touch the ligand are chosen for a surface that has
# no ligand on it. LigandMPNN takes the nearest atoms of everything that is not
# protein as part of each residue's neighbourhood, and chooses against them.
#
# WHERE IT RUNS
# -------------
# Not from `dauparas/LigandMPNN`. That repository pins numpy 1.23, torch 2.2,
# ProDy 2.4 and an OpenFold fork that calls `np.int`, so on current Python it
# is a second environment with a second torch, and the core image's whole
# design is that there is one. The same model ships inside `rc-foundry` --
# RFdiffusion3's package -- as `mpnn`, from the same group, loading the same
# checkpoints. So it runs in RFdiffusion3's interpreter, which is already in
# both images and on the Mac: no environment, no torch, no layer. The only new
# files are four checkpoints of 10.5 MB.
#
# WHAT WAS MEASURED, ON AN APPLE M4 ON 30 NOV 2026, THROUGH THE CODE BELOW
# -----------------------------------------------------------------------
# * 4HHB, chain A (141 residues), the other three chains and the four haems as
#   context, 16 sequences at T=0.1, one backbone: LigandMPNN recovered 61.3% of
#   the native sequence and gave itself a confidence of 0.551; Foundry's
#   ProteinMPNN, blind to the haem, 52.8% and 0.477. One protein, one seed: it
#   says the context is used, not by how much.
# * Held residues keep their identity -- 0 of 44 changed over four designs --
#   and a fixed chain comes back identical to the input.
# * **A residue held in only some of the chains of a tie group is redesigned,
#   silently.** Position 5 held in chains A and B of six tied came back ALA from
#   GLY in both; held in all six it stayed GLY. Upstream's sampler restores a
#   held residue after the group is sampled and this one does not. So a hold
#   inside a tie must be in every chain of the tie, which `ligandmpnn_plan`
#   enforces, and every held residue is compared with the input afterwards.
# * **A residue bonded to a ligand is not a residue to it.** 4HHB's four
#   proximal histidines, which bind the haem iron through a LINK record, are
#   atomized into the ligand context and leave the sequence: 570 tokens for 574
#   residues. They are kept as they were and counted as `ligand_bound_residues`.
#   A residue with an incomplete N, CA, C, O is dropped the same way.
# * Held and tied selections go in as `A12`-style ids, and those are letters and
#   a non-negative number. A chain called `1`, or a residue numbered -5, cannot
#   be named, so those are refused by name rather than failing in a parser.
# * Same seed, same sequences; a different seed, different ones. All four
#   noise checkpoints load.
#
# The noise in a checkpoint's name is how much coordinate noise it was trained
# with. A model trained on noisier coordinates is less sure and less tied to the
# exact backbone, which is the right trade for one a diffusion model drew and
# not a crystal. On 4HHB the recovery went 59.2, 61.6, 55.4, 52.0% from 0.05 to
# 0.30 A, which is what the trade looks like on a structure that *is* a crystal.
LIGANDMPNN_LICENCE = "https://github.com/dauparas/LigandMPNN/blob/main/LICENSE"
_LIGANDMPNN_HUB = "https://files.ipd.uw.edu/pub/ligandmpnn/"
# Hashes are ours: the host serves no checksum and is not pinned to a revision,
# so these are what was fetched on 30 Nov 2026 and what `publish-weights.py`
# compares against, so a file that changes under the address is noticed.
LIGANDMPNN_WEIGHTS = {
    "ligandmpnn_v_32_005_25.pt": {
        "url": _LIGANDMPNN_HUB + "ligandmpnn_v_32_005_25.pt", "bytes": 10_541_943,
        "sha256": "ee07a7afb53bce98a0b1d33996bbe3b46b0831df5ce0684d3cbd55eed1aa9263"},
    "ligandmpnn_v_32_010_25.pt": {
        "url": _LIGANDMPNN_HUB + "ligandmpnn_v_32_010_25.pt", "bytes": 10_541_943,
        "sha256": "161cd264061fda9680cbb940255522ae42f2966c552d045d87913d9452a80970"},
    "ligandmpnn_v_32_020_25.pt": {
        "url": _LIGANDMPNN_HUB + "ligandmpnn_v_32_020_25.pt", "bytes": 10_541_943,
        "sha256": "42caaa5cdb380867d2b31c30de4ab53ea89171279b3a0732ddf94bc4d3cb6981"},
    "ligandmpnn_v_32_030_25.pt": {
        "url": _LIGANDMPNN_HUB + "ligandmpnn_v_32_030_25.pt", "bytes": 10_541_943,
        "sha256": "ed13e130787f70b6c385efba56949220d16a1d1a98073ada3002b3701a6a8ecf"},
}
LIGANDMPNN_BYTES = sum(entry["bytes"] for entry in LIGANDMPNN_WEIGHTS.values())
# Angstroms of training noise to the checkpoint that has it. 0.10 is upstream's
# own default and what Foundry registers.
LIGANDMPNN_NOISE = {0.05: "ligandmpnn_v_32_005_25.pt", 0.1: "ligandmpnn_v_32_010_25.pt",
                    0.2: "ligandmpnn_v_32_020_25.pt", 0.3: "ligandmpnn_v_32_030_25.pt"}
LIGANDMPNN_DEFAULT_NOISE = 0.1

# Its own interpreter is RFdiffusion3's, which is also where the weights of the
# one on a Mac are kept apart from: that one is a 2.7 GB checkpoint and this is
# four of 10 MB.
_LIGANDMPNN_LOCAL = Path.home() / ".proteincad" / "ligandmpnn"
LIGANDMPNN_PYTHON = os.environ.get("PROTEINCAD_LIGANDMPNN_PYTHON", RFD3_PYTHON)
LIGANDMPNN_WEIGHTS_DIR = os.environ.get(
    "PROTEINCAD_LIGANDMPNN_WEIGHTS",
    str(_LIGANDMPNN_LOCAL) if sys.platform == "darwin" else "/models/ligandmpnn")

# Sequences drawn at once. The memory is the batch times the length, and a ring
# of a dozen chains is the large case.
LIGANDMPNN_BATCH = 8

# What is not worth the model's attention as context. The parser removes these
# itself; this is only so that "the file holds a ligand" is not answered yes by
# a structure whose only HETATM records are water.
LIGANDMPNN_SOLVENT = frozenset(("HOH", "DOD", "WAT", "SOL", "TIP", "TP3", "H2O"))
LIGANDMPNN_NUCLEOTIDES = frozenset("A C G U I DA DC DG DT DU DI".split())

SEQUENCERS = ("proteinmpnn", "ligandmpnn")

# What the package prints on every start that is not worth a line in a log, or a
# place in the explanation of a failure. atomworks asks for two environment
# variables it does not need here, and the parser says what it does to a chain
# that has a ligand in it.
LIGANDMPNN_CHATTER = ("Environment variable", "(1) add the line", "(2) set it in",
                      "(3) write it to", "DeprecationWarning", "data = parse(",
                      "mpnn_pair_bias", "separating them for processing",
                      "bonds exceeding distance")


def sequencer_of(spec) -> str:
    """`proteinmpnn`, `ligandmpnn`, or `auto` when the job leaves it open.

    Absent means what it always did, which is why `auto` exists at all: every
    spec written before there was a second designer has to run unchanged.
    """
    asked = str(((spec or {}).get("run") or {}).get("sequencer") or "").strip().lower()
    return asked if asked in SEQUENCERS else "auto"


def has_ligand_context(pdb_text: str) -> bool:
    """Is there anything in this file for LigandMPNN to see?

    A ligand, a metal, or nucleic acid: everything that is not a standard amino
    acid and not water. Asked of the text rather than of a parse because it is
    asked by the API, on a Lambda, and by the worker deciding what to fetch.
    """
    for line in atom_lines(pdb_text):
        name = line[17:20].strip().upper()
        if line.startswith("HETATM"):
            if name and name not in LIGANDMPNN_SOLVENT:
                return True
        elif name in LIGANDMPNN_NUCLEOTIDES:
            return True
    return False


def resolve_sequencer(spec: dict, available: bool) -> str:
    """Settle `auto`, for somebody who knows what they have.

    LigandMPNN where the structure has something for it to see and this machine
    has it; ProteinMPNN everywhere else, which is what the stage always used.
    """
    asked = sequencer_of(spec)
    if asked != "auto":
        return asked
    pdb = str(((spec or {}).get("complex") or {}).get("pdb") or "")
    return "ligandmpnn" if available and has_ligand_context(pdb) else "proteinmpnn"


def ligandmpnn_checkpoint(noise=None) -> str:
    """The checkpoint file for a training-noise level, or a SetupError naming
    the ones there are."""
    wanted = LIGANDMPNN_DEFAULT_NOISE if noise in (None, "") else noise
    try:
        key = round(float(wanted), 2)
    except (TypeError, ValueError):
        key = None
    if key not in LIGANDMPNN_NOISE:
        raise SetupError(f"LigandMPNN has checkpoints for noise {', '.join(str(n) for n in LIGANDMPNN_NOISE)} "
                         f"A; {wanted!r} is not one of them")
    return LIGANDMPNN_NOISE[key]


def ligandmpnn_environment(base: dict | None = None) -> dict:
    """The environment a run gets: nothing that reaches the network, and no
    framework this one does not use."""
    env = dict(base if base is not None else os.environ)
    env.setdefault("WANDB_MODE", "disabled")
    env.setdefault("WANDB_SILENT", "true")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONWARNINGS", "ignore")
    env.setdefault("TOKENIZERS_PARALLELISM", "false")
    return env


LIGANDMPNN_PROBE = r'''
import importlib, json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3]), "modules": {}}
try:
    import torch
    out["torch"] = torch.__version__
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
except BaseException as error:
    out["torch"], out["cuda"] = None, False
    out["torch_error"] = "%s: %s" % (type(error).__name__, error)
for name in ("atomworks", "biotite", "mpnn", "mpnn.model.mpnn", "mpnn.inference_engines.mpnn"):
    try:
        importlib.import_module(name)
        out["modules"][name] = "ok"
    except BaseException as error:
        out["modules"][name] = "%s: %s" % (type(error).__name__, error)
try:
    from importlib.metadata import version
    out["foundry"] = version("rc-foundry")
except BaseException:
    out["foundry"] = None
print("PROBE " + json.dumps(out))
'''


def ligandmpnn_probe(python: str, timeout: int = 600) -> dict:
    """Run LIGANDMPNN_PROBE in `python` and return what it found."""
    try:
        done = subprocess.run([python, "-c", LIGANDMPNN_PROBE], capture_output=True,
                              text=True, timeout=timeout, env=ligandmpnn_environment())
    except Exception as error:                    # noqa: BLE001 - reported
        return {"error": f"could not run {python}: {error}", "modules": {}}
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("PROBE "):
            return json.loads(line[6:])
    tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-5:]
    return {"error": f"{python} did not answer: " + " / ".join(tail), "modules": {}}


MODELS_BY_ID = {model["id"]: model for model in MODELS}

# Stage two is a kind rather than a mode, so its models are named here instead
# of on an entry in the table below.
FOLD_MODELS = ("proteinmpnn", "esmfold")

# What checks the fold, and what each choice downloads. `auto` is for a spec
# that does not say, which is every spec written before there was a second
# answer: whoever runs the job resolves it against what they actually have, and
# ESMFold is the answer everywhere that has not been given Boltz-1.
FOLDERS = {"esmfold": ("proteinmpnn", "esmfold"),
           "boltz1": ("proteinmpnn", "boltz1")}


def folder_of(spec) -> str:
    """`esmfold`, `boltz1`, or `auto` when the job leaves it open."""
    asked = str(((spec or {}).get("run") or {}).get("folder") or "").strip().lower()
    return asked if asked in FOLDERS else "auto"


# ----------------------------------------------------- which image a job needs
#
# An image is the software, as `MODELS` is the weights, and for a year there was
# one with everything in it. It reached 22 GB, and since a machine pulls it
# whole, every model added made every boot longer -- about eighteen seconds a
# gigabyte, whichever model the job wanted.
#
# `core` is what is pulled at boot. `classic` is the image as it always was:
# every engine, untouched, fetched when a job needs something core has not got.
# A model added from here on joins core only if it earns a place in every boot,
# and otherwise costs the boots that do not use it nothing.
#
# WHICH IS IN USE IS A SWITCH, NOT A DEPLOY. `deploy/aws/boot-mode.sh classic`
# puts every machine from the next one on back to one image pulled at boot, and
# nothing below is consulted at all.
PACKS = ("core", "classic")
BOOT_MODES = ("classic", "split")
DEFAULT_BOOT_MODE = "classic"
CORE_ENGINES = ("rfdiffusion3",)
CORE_PREDICTORS = ("boltz1",)


def pack_for(spec) -> str:
    """Which image a job runs in, when there is more than one."""
    kind = kind_of(spec)
    if kind in ("predict", "dock"):
        return "core"
    if kind == "fold":
        # A fold that also scores each site needs PLACER in the same container.
        return ("core" if folder_of(spec) == "boltz1" and not (spec or {}).get("score")
                else "classic")
    if kind == "binder" and engine_of(spec) in CORE_ENGINES:
        return "core"
    return "classic"


def resolve_folder(spec: dict, boltz_here: bool) -> str:
    """Settle `auto`, for somebody who knows what they have.

    Boltz-1 where it is available, because it predicts assemblies and comes
    without ESMFold's eight gigabytes. Never for a job that scores sites as it
    goes: that needs PLACER beside it.
    """
    asked = folder_of(spec)
    if asked != "auto":
        return asked
    return "boltz1" if boltz_here and not (spec or {}).get("score") else "esmfold"


def models_for(spec) -> list:
    """Which weights a job cannot run without.

    The one answer to that question. The panel greys out Run from it, the API
    reports it, and the worker fetches from it -- so a protocol that grows a
    dependency grows it in one place.

    Two axes decide it. `kind` says which stage the job is -- a backbone, or the
    sequence design and folding check that turn one into a protein -- and for a
    backbone, `engine` says which model draws it. A stage-two job is the same
    either way: what it needs is a backbone, not the thing that produced one.
    """
    spec = spec or {}
    kind = (spec.get("kind") or "binder").lower()
    # PLACER is the exception to the whole arrangement: its weights are checked
    # into its own repository under a licence that covers them, so they are in
    # the image and there is nothing in the bucket to fetch. An empty list is
    # the truthful answer, and it is also what lets the button be live on a
    # deployment that has published no weights at all.
    if kind == "placer":
        return []
    if kind == "predict":
        return ["boltz1"]
    if kind == "dock":
        table = str((spec.get("run") or {}).get("table") or RPXDOCK_DEFAULT_TABLE)
        return [RPXDOCK_MODELS[table]] if table in RPXDOCK_MODELS else []
    if kind == "fold":
        wanted = list(FOLDERS.get(folder_of(spec), FOLD_MODELS))
        # Only when it is said. `auto` is settled by whoever knows what they
        # have -- see `resolve_sequencer` -- and unsettled it is what it always was.
        if sequencer_of(spec) == "ligandmpnn":
            wanted = ["ligandmpnn" if name == "proteinmpnn" else name for name in wanted]
        return wanted
    engine = engine_of(spec)
    if engine == "esm3":
        return list(esm3_mode_spec(spec.get("mode")).get("models") or ("esm3",))
    if engine == "proteina":
        return list(proteina_mode_spec(spec.get("mode")).get("models")
                    or ("proteina",))
    if engine == "rfdiffusion_aa":
        return list(rfaa_mode_spec(spec.get("mode")).get("models")
                    or ("rfdiffusion_aa",))
    if engine == "rfdiffusion3":
        return list(rfd3_mode_spec(spec.get("mode")).get("models")
                    or ("rfdiffusion3",))
    return list(mode_spec(spec.get("mode")).get("models") or ("rfdiffusion",))

# DGL is the awkward dependency, for three separate reasons.
#
# It must not come from PyPI: the newest release there has no wheel for a
# current Python, so pip falls back to a source build of an ancient version and
# the failure surfaces as `cannot import name 'Mapping' from 'collections'` --
# which reads as a Python problem and is really a wrong-index problem. PyPI also
# only ever carried the CPU build, which is no use here.
#
# Its own index has CUDA wheels, but each is built against one torch minor
# version, so torch has to be a version DGL built for.
#
# And the index cannot be trusted: it lists wheels the bucket will not actually
# serve. Some objects return 403 AccessDenied while their neighbours download
# fine, so every candidate is probed before it is offered to pip. That is what
# `_reachable` is for, and it is not paranoia -- picking a listed-but-forbidden
# wheel is exactly how this failed in practice.
#
# The torch version here has to be exact, not just the right minor. A dgl wheel
# ships libraries named for the build it was made against --
# `libdgl_sparse_pytorch_2.6.0.so`, `libtensoradapter_pytorch_2.6.0.so` -- and
# loads them by that name at import. torch 2.6.1 would resolve to the same index
# and then fail to find its own libraries.
#
# Newest first. Only 2.6 has a wheel for Python 3.13 that is served at all.
DGL_STACKS = (
    ("2.6.0", "cu124"),
    ("2.6.0", "cu118"),
    ("2.4.1", "cu121"),
    ("2.4.1", "cu124"),
    ("2.3.1", "cu121"),
    ("2.2.2", "cu121"),
    ("2.1.2", "cu121"),
)

# Everything RFdiffusion and SE3Transformer import that is not torch or dgl.
# scipy, opt_einsum and numpy are already on Colab; named so a bare box works.
PURE_DEPS = ("hydra-core", "omegaconf", "pyrsistent", "e3nn", "opt_einsum", "scipy")

TORCH_INDEX = "https://download.pytorch.org/whl/"


# Where to ask for those wheels, in the order to try.
#
# The bucket first, and the project's own hostname second, which is the wrong
# way round until you know why: `data.dgl.ai` stopped resolving. The `.ai`
# registry still delegates dgl.ai to dns101/dns102.registrar-servers.com --
# Namecheap's default nameservers -- and those answer for no zone, so every
# public resolver returns SERVFAIL. The domain lapsed; the wheels did not.
#
# `data.dgl.ai` was a CNAME onto this bucket, and the bucket is untouched: the
# same keys, the same `repo.html` per torch minor, the same mixture of objects
# that serve and objects that 403. So this is the origin rather than a mirror
# somebody else made, which is why it is first and why no version pin had to
# change with it.
#
# The hostname is kept behind it because a lapsed domain is the kind of thing
# that gets renewed, and if it comes back this keeps working without anybody
# noticing it had gone. It costs one DNS failure per index, and only on a build
# where the bucket has already failed.
#
# What this is not: PyPI. `dgl` there stops at 2.2.1, whose only Linux wheels
# are for 2.1.0, and those are CPU builds -- no CUDA kernels, so a graph can
# never move to the card and RFdiffusion fails at the first `.to(device)`.
DGL_HOSTS = (
    "https://dgl-data.s3.us-west-2.amazonaws.com",
    "https://data.dgl.ai",
)


def dgl_index(torch_version: str, cuda_tag: str, host: str = "") -> str:
    """Where DGL keeps the wheels built against this torch."""
    minor = ".".join(torch_version.split(".")[:2])
    return f"{host or DGL_HOSTS[0]}/wheels/torch-{minor}/{cuda_tag}/repo.html"


def cuda_version(cuda_tag: str) -> str:
    """"cu121" the way a machine says it: `torch.version.cuda` is "12.1".

    `resolve_dgl` takes the second spelling, because that is what `probe` reads
    off an interpreter that already has a torch. A caller whose preference is
    written the first way -- PLACER's is, because that is how the index spells
    it -- has to translate, and this is that translation, named rather than
    inlined because getting it wrong does not fail: it silently drops the
    preferred stack to the back of the queue.
    """
    digits = cuda_tag[2:] if cuda_tag.startswith("cu") else cuda_tag
    return f"{digits[:-1]}.{digits[-1]}"


def pick_wheels(html: str, index: str, tag: str) -> list:
    """Every DGL wheel in this index built for Python `tag`, newest first.

    A list rather than a single choice, because the newest is not always one the
    server will part with. Absolute URLs: handing pip the exact wheel is what
    stops it wandering off to PyPI and installing the unusable CPU release.
    """
    found = []
    for href in re.findall(r'href="([^"]+\.whl)"', html):
        name = href.rsplit("/", 1)[-1]
        if f"-{tag}-" not in name:
            continue
        match = re.match(r"dgl-(\d+(?:\.\d+)*)", name)
        version = tuple(int(p) for p in match.group(1).split(".")) if match else (0,)
        found.append((version, urljoin(index, href)))
    return [url for _, url in sorted(found, reverse=True)]


def torch_wheel(version: str, cuda: str, tag: str) -> str:
    """The exact torch wheel a pinned stack needs, so it can be probed too."""
    return (f"{TORCH_INDEX}{cuda}/torch-{version}%2B{cuda}"
            f"-{tag}-{tag}-linux_x86_64.whl")


def fetch(url: str, timeout: int = 30) -> str | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except Exception:
        return None


def reachable(url: str, timeout: int = 20) -> bool:
    """Will this actually download? Being listed is not the same thing."""
    try:
        request = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def resolve_dgl(tag: str, torch_version: str | None, cuda_build: str | None,
                needs: str = "RFdiffusion"):
    """Find a (torch pin, dgl wheel) pair that this machine can actually install.

    `torch_version` and `cuda_build` name the PREFERRED stack: it is sorted to
    the front and only left behind when nothing in it can be downloaded. Two
    callers mean two things by it and both reduce to the same request. For
    RFdiffusion it is the torch already installed, and preferring it avoids a
    multi-gigabyte download. For PLACER it is the torch upstream pinned, which
    is not installed anywhere yet, and preferring it keeps the environment
    upstream's whenever DGL makes that possible.

    `needs` is the model named in the failure sentence, since it is the thing
    the reader has to go and do something about.

    Returns (pin, wheel url, index url, why). A pin of None with a wheel means
    the preferred stack was the one chosen, so there is nothing to change about
    the caller's intent -- RFdiffusion keeps the torch it has, PLACER installs
    the one upstream asked for. With no wheel, `why` is a sentence saying which
    of the three ways this fails happened, written here because this is the only
    place that knows:

      nothing answered  -- the host is gone or the network is blocked
      answered, nothing for this Python -- the Python is too new or too old
      listed, all refused -- the index advertises objects the bucket will not
                             serve, which it really does

    Those read almost identically from the outside and have nothing in common
    as fixes, and telling them apart by hand meant reading a CodeBuild log.

    Nothing is returned unless it has been confirmed downloadable, and the torch
    match is exact: DGL resolves its own libraries by
    `f"libgraphbolt_pytorch_{torch.__version__.split('+')[0]}.so"`, so 2.6.1
    against a wheel built for 2.6.0 fails at import with nothing to suggest why.
    """
    installed = (torch_version or "").split("+")[0]
    installed_cuda = "cu" + cuda_build.replace(".", "") if cuda_build else None

    # A stack that is already installed goes first; sorting is stable, so the
    # rest keep their newest-first order.
    order = sorted(DGL_STACKS,
                   key=lambda stack: stack != (installed, installed_cuda))

    listed = 0
    answered = 0
    for version, cuda in order:
        for host in DGL_HOSTS:
            index = dgl_index(version, cuda, host)
            html = fetch(index)
            if not html:
                continue
            answered += 1
            wheels = pick_wheels(html, index, tag)
            listed += len(wheels)
            here = (version, cuda) == (installed, installed_cuda)
            for wheel in wheels:
                if not reachable(wheel):
                    continue
                if here:
                    return None, wheel, index, ""
                # The torch wheel is probed too: a dgl built against a torch
                # this Python has no build of is not a usable pair.
                if reachable(torch_wheel(version, cuda, tag)):
                    return f"{version}+{cuda}", wheel, index, ""
            # This host answered, so the other one has nothing to add about
            # this stack: they are the same bucket under two names.
            break

    if not answered:
        why = (f"none of DGL's {len(DGL_STACKS)} wheel indexes answered at all, on any of "
               f"{', '.join(host.split('//')[-1] for host in DGL_HOSTS)}. That is not a "
               "Python or a torch problem -- nothing was read, so nothing could be chosen. "
               "Either this machine has no route out, or the host has moved again: check "
               f"`curl -sI {dgl_index(DGL_STACKS[0][0], DGL_STACKS[0][1])}` and see DGL_HOSTS.")
    elif not listed:
        why = (f"DGL's indexes answered but none of them lists a wheel for {tag}. "
               "Python 3.10-3.12 has far more choices than 3.13 -- that is the way out "
               "if this persists.")
    else:
        why = (f"DGL's indexes list {listed} wheel(s) for {tag} and the bucket refuses to "
               "serve any of them. This is the index advertising objects it will not part "
               "with, which it does; the usual answer is to wait, or to add a stack to "
               "DGL_STACKS whose objects are served.")
    return None, None, None, f"{why} {needs} cannot run without dgl."


def say(message: str) -> None:
    print(message, flush=True)


def first_error(tail: list, limit: int = 200) -> str:
    """pip's own one-line diagnosis, for the summary line.

    `attempt` prints only the *first* line of a failure under "Steps that did
    not finish", and this used to be the command -- so an image build summary
    read

        ! placer dependencies: pip install openbabel-wheel e3nn==0.5.4 … failed:

    and said nothing at all about why, while `No matching distribution found
    for e3nn==0.5.4` sat fifteen lines above it in the same log. Both builds
    that chased `No module named 'openbabel'` instead were reading that
    summary.

    Pattern-free on purpose: pip puts every diagnosis on a line beginning
    `ERROR: `, the first of which is the cause and the rest consequences, so
    this needs no table of messages to keep up to date.
    """
    for line in tail:
        text = line.strip()
        if text.startswith("ERROR: "):
            text = text[len("ERROR: "):].strip()
            return text if len(text) <= limit else text[:limit - 1] + "…"
    return ""


def stream(command: list, label: str) -> None:
    """Run something slow, showing its output as it goes.

    Shown rather than captured because these are multi-gigabyte downloads: with
    the output swallowed, the cell sits silent for minutes and looks hung. The
    tail is kept so a failure can still be reported in full -- hiding the output
    is how a missing dependency becomes a mystery an hour later.
    """
    say("  $ " + label)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, bufsize=1)
    tail: list = []
    for line in process.stdout:
        line = line.rstrip()
        # pip redraws its progress bar with \r; keep one line, not thousands.
        print("    " + line, flush=True)
        tail.append(line)
        del tail[:-40]
    if process.wait() != 0:
        reason = first_error(tail)
        raise SetupError(f"{label} failed" + (" -- " + reason if reason else "")
                         + ":\n" + "\n".join(tail[-15:]))


def pip(python: str, *args: str) -> None:
    stream([python, "-m", "pip", "install", *args], "pip install " + " ".join(args))


def pip_runs(python: str) -> bool:
    """Whether `python -m pip` exists in that interpreter at all."""
    try:
        done = subprocess.run([python, "-m", "pip", "--version"],
                              capture_output=True, text=True, timeout=300)
    except Exception:
        return False
    return done.returncode == 0


def ensure_pip(python: str, say) -> None:
    """Make an interpreter able to run pip, or say plainly why it cannot.

    `uv venv` makes an environment with no pip in it. That is deliberate on
    uv's part -- it installs with its own resolver and has no use for one --
    and it is silently fatal here, because every install in this file goes
    through `pip()`, which is `python -m pip`. Each install then fails on its
    own with

        /opt/placer/bin/python: No module named pip

    so one missing package manager reads as six unrelated dependency failures,
    and then, two Docker layers later, as `ModuleNotFoundError: No module named
    'torch'` from the step that checks the engine can run. That is exactly how
    the image build of 27 Nov 2026 failed, and why PLACER and RFdiffusionAA had
    never run: they are the two engines whose virtualenv this file makes
    itself. ESM3's is a plain `venv` (which seeds pip) and Proteina's is built
    by upstream's own `uv pip` script, so both had a working pip by other
    routes and neither showed the bug.

    `make_venv` passes --seed now, so pip should already be here. This stays as
    the net, because ensurepip carries its own wheel inside the interpreter --
    the repair needs no network -- and the alternative is finding out at the end
    of a forty-minute build.
    """
    if pip_runs(python):
        return
    say(f"  {python} has no pip -- bootstrapping it with ensurepip")
    try:
        done = subprocess.run([python, "-m", "ensurepip", "--upgrade"],
                              capture_output=True, text=True, timeout=900)
        trouble = (done.stdout + done.stderr)[-600:]
    except Exception as error:
        trouble = f"{type(error).__name__}: {error}"
    if not pip_runs(python):
        raise SetupError(
            f"{python} cannot run pip and ensurepip did not change that, so "
            f"every install after this point would fail with `No module named "
            f"pip` and this engine would look like a pile of unrelated "
            f"dependency problems rather than one missing package manager. An "
            f"environment made by `uv venv` has no pip unless it was made with "
            f"`--seed`.\n  " + trouble)
    say("  pip bootstrapped")


def venv_command(root: Path, want_python: str, have_uv: bool | None = None) -> list:
    """The command that makes an engine's environment.

    Its own function so a check can read the command without spending two
    seconds and a managed interpreter download on making one -- and so the
    --seed that both engines were missing is a single visible token.
    """
    if have_uv is None:
        have_uv = bool(shutil.which("uv"))
    if have_uv:
        # --seed is what puts pip in it. Without it nothing below installs;
        # see ensure_pip for what that looks like from the outside.
        return ["uv", "venv", "--seed", "--python", want_python, str(root)]
    # Plain venv seeds pip itself, so it needs no equivalent.
    return [sys.executable, "-m", "venv", str(root)]


def make_venv(root: Path, want_python: str, label: str, attempt, say) -> str:
    """Create the environment for one engine and return its interpreter.

    `uv venv` where uv is available -- the Docker image installs it for
    Proteina -- because a managed interpreter is the only way to get the Python
    a model's wheels were built for onto an image whose system Python is
    something else: Ubuntu 22.04 ships 3.10, and uv will fetch 3.12 for
    Proteina or hold 3.10 for PLACER whatever the system has. Plain `venv`
    otherwise, so a machine without uv is not refused.

    One function for both engines because they had a copy each, identical down
    to the timeout -- and the --seed that both of them were missing would have
    had to be added twice to be added at all.
    """
    root.mkdir(parents=True, exist_ok=True)
    tool = venv_command(root, want_python)

    def build() -> None:
        done = subprocess.run(tool, capture_output=True, text=True, timeout=1800)
        if done.returncode != 0:
            raise SetupError(" ".join(tool[:3]) + " failed:\n  "
                             + (done.stdout + done.stderr)[-800:])

    attempt(f"{label} environment", build)
    python = str(root / "bin" / "python")
    say(f"  interpreter: {python}")
    return python


# Fetching the weights at setup rather than on the first job, so that a fold
# that is going to take eleven gigabytes of download says so in the cell where
# downloads are expected instead of appearing to hang halfway through a run.
PREFETCH = ("import sys;from huggingface_hub import snapshot_download;"
            "print(snapshot_download(sys.argv[1]))")


def prefetch(python: str, model: str) -> None:
    stream([python, "-c", PREFETCH, model], f"download {model}")


# Compiled against one exact torch and released in lockstep with it. Nothing
# here uses them; Colab ships them, and moving torch out from under them is what
# turns them into a trap.
TORCH_COMPANIONS = ("torchvision", "torchaudio")

COMPANION_PROBE = r'''
import importlib, importlib.util, json, sys
out = {}
for name in sys.argv[1:]:
    if importlib.util.find_spec(name) is None:
        continue
    try:
        out[name] = importlib.import_module(name).__version__
    except BaseException as error:
        out[name] = "broken: %s: %s" % (type(error).__name__, error)
print("COMPANIONS " + json.dumps(out))
'''


def companions(python: str) -> dict:
    """Which of torch's compiled siblings are installed, and whether they load."""
    try:
        done = subprocess.run([python, "-c", COMPANION_PROBE, *TORCH_COMPANIONS],
                              capture_output=True, text=True, timeout=300)
    except Exception:
        return {}
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("COMPANIONS "):
            return json.loads(line[11:])
    return {}


def align_torch_extras(python: str, torch_version: str, attempt) -> list:
    """Repair what pinning torch broke on the way past.

    DGL forces an exact torch, and Colab's torchvision was compiled against the
    torch Colab shipped with. Once torch moves, torchvision's extension can no
    longer register its own operators -- and because `import transformers`
    reaches for torchvision, the failure surfaces as

        RuntimeError: operator torchvision::nms does not exist

    while the model being loaded is a protein folder. It reads as a problem with
    ESMFold and is really the wreckage of a step three sections earlier.

    Only touched when a companion is installed *and* actually broken, and
    repaired by naming the torch version and letting pip pick the sibling built
    for it: the wheels pin their torch exactly, so the resolver already knows the
    answer and there is no version table here to go stale.
    """
    state = companions(python)
    broken = sorted(name for name, value in state.items() if value.startswith("broken:"))
    cuda = torch_version.split("+")[1] if "+" in torch_version else ""
    # One at a time, not one command for all of them: the two are built for the
    # same torch but not always for the same Python, and asking for both at once
    # means a missing wheel for the one nobody needs takes the repair of the one
    # that is actually in the way down with it.
    for name in broken:
        say(f"  {name} was built against a different torch: {state[name][8:]}")
        attempt(name, pip, python, name, f"torch=={torch_version}",
                *(["--index-url", TORCH_INDEX + cuda] if cuda else []),
                "--extra-index-url", "https://pypi.org/simple")
    return broken


def clone(repo: Path, url: str = RFDIFFUSION_GIT,
          marker: str = "scripts/run_inference.py") -> None:
    """Put a checkout at `repo`, keeping anything already there.

    Cloned into a staging directory and merged in, rather than straight to the
    target, because the weights live inside the checkout: once ~1 GB has been
    downloaded into `models/`, git would refuse the directory as non-empty and
    the only way forward would be to delete the weights and fetch them again.
    """
    if (repo / marker).is_file():
        say(f"  checkout already at {repo}")
        return
    if not shutil.which("git"):
        raise SetupError("git is not installed, so the checkout cannot be fetched")

    staging = repo.parent / (repo.name + ".clone")
    shutil.rmtree(staging, ignore_errors=True)
    repo.parent.mkdir(parents=True, exist_ok=True)
    try:
        done = subprocess.run(["git", "clone", "--depth", "1", url, str(staging)],
                              capture_output=True, text=True)
        if done.returncode != 0:
            raise SetupError("git clone failed:\n" + (done.stdout + done.stderr)[-1000:])
        repo.mkdir(parents=True, exist_ok=True)
        kept = 0
        for item in staging.iterdir():
            target = repo / item.name
            if target.exists():
                kept += 1           # whatever is already there wins, weights included
                continue
            item.replace(target)
        say(f"  cloned into {repo}" + (f" (kept {kept} existing entries)" if kept else ""))
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def clone_at(repo: Path, url: str, commit: str, marker: str,
             flag: str = "--proteina-home", submodules: bool = False) -> None:
    """A checkout of one exact commit, left alone if it is already that commit.

    `clone` above fetches a tip; this pins. The difference matters for a model
    whose default branch is where development happens: a rebuild six weeks from
    now that silently picked up a new sampler would change the designs without
    changing anything anybody wrote down.

    `submodules` is RFdiffusionAA's: it is a thin wrapper whose model lives in
    a submodule, and the symlink it imports through (`rf2aa` beside the entry
    point) exists either way -- so without this the checkout looks complete and
    fails at `import rf2aa.chemical`. The gitlink is a sha recorded in the
    commit above, so initialising it pins the model as exactly as the pin
    above pins the wrapper.
    """
    if (repo / marker).is_file():
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True)
        found = (head.stdout or "").strip()
        if found == commit:
            say(f"  checkout already at {repo} ({commit[:8]})")
            return
        say(f"  {repo} is at {found[:8] or 'an unknown commit'}, wanted {commit[:8]}")

    # Replacing a checkout means deleting it, and this path takes a directory
    # from --proteina-home. So it is only ever allowed to delete something that
    # is recognisably a clone: a .git of its own. Anything else -- a directory
    # somebody keeps work in, a wrong path, a typo -- stops here with the path
    # named, rather than being removed to make room.
    if repo.exists():
        if not (repo / ".git").exists():
            raise SetupError(
                f"{repo} already exists and is not a git checkout, so it will not be "
                f"replaced. Move it aside, or point {flag} somewhere else.")
        shutil.rmtree(repo)
    if not shutil.which("git"):
        raise SetupError("git is not installed, so the checkout cannot be fetched")

    repo.parent.mkdir(parents=True, exist_ok=True)
    # Fetched by sha rather than cloned and reset: --depth 1 on a branch cannot
    # reach an older commit, and a full clone of this repository is most of a
    # gigabyte of history nothing here will read.
    for argv in (["git", "init", "--quiet", str(repo)],
                 ["git", "-C", str(repo), "remote", "add", "origin", url],
                 ["git", "-C", str(repo), "fetch", "--depth", "1", "--quiet",
                  "origin", commit],
                 ["git", "-C", str(repo), "checkout", "--quiet", "FETCH_HEAD"]):
        done = subprocess.run(argv, capture_output=True, text=True)
        if done.returncode != 0:
            raise SetupError(f"{' '.join(argv[:4])} failed:\n"
                             + (done.stdout + done.stderr)[-1000:])
    if submodules:
        # Shallow, like the fetch above: the submodule here is
        # RoseTTAFold-All-Atom, whose full history is most of a gigabyte and
        # none of which gets read.
        argv = ["git", "-C", str(repo), "submodule", "update", "--init",
                "--recursive", "--depth", "1", "--quiet"]
        done = subprocess.run(argv, capture_output=True, text=True)
        if done.returncode != 0:
            raise SetupError("git submodule update failed:\n"
                             + (done.stdout + done.stderr)[-1000:])
    say(f"  cloned {url} at {commit[:8]} into {repo}"
        + (" with its submodules" if submodules else ""))


def setup_proteina(args, attempt, say) -> None:
    """Proteina-Complexa, installed by upstream's own script.

    Their `build_uv_env.sh --minimal` rather than a transcription of it. The
    script pins torch 2.7.0+cu126, the PyTorch Geometric wheels built against
    it, graphein, atomworks, rc-foundry and biotite, and those pins are theirs
    to change -- a copy here would be a second opinion about a dependency graph
    this does not own, and the way that breaks is a silently different model.

    `--minimal` is the load-bearing flag. It is upstream's switch for "without
    JAX, ColabFold and tmol", which is to say without AlphaFold2 -- the reward
    model their search algorithms score against. That is the same line drawn in
    `validate_proteina_spec`, where asking for one of those searches is refused
    by name: the install and the refusal agree, rather than one of them being a
    surprise about the other.

    uv is installed with pip first so the script's own fallback -- curl piped
    into sh -- never runs in an image build.
    """
    home = Path(getattr(args, "proteina_home", None) or PROTEINA_HOME).expanduser()
    root = Path(getattr(args, "proteina_root", None) or PROTEINA_ROOT).expanduser()

    attempt("proteina checkout", clone_at, home, PROTEINA_GIT, PROTEINA_COMMIT,
            PROTEINA_INSTALLER)
    installer = home / PROTEINA_INSTALLER
    if not installer.is_file():
        raise SetupError(f"{installer} is not in the checkout; upstream moved it, "
                         "and PROTEINA_INSTALLER names where it used to be")

    # Asked before twenty seconds of wheels rather than discovered inside one.
    # cpdb-protein 0.2.0 publishes no wheel for Python 3.12, so pip compiles its
    # C extension -- and on a machine without a compiler the whole install dies
    # with `error: [Errno 2] No such file or directory: 'cc'`, attributed to a
    # package the person has never heard of and did not ask for. Everything else
    # in upstream's dependency list has a cp312 wheel; this is the one that
    # makes a compiler a requirement rather than a nicety.
    if not (shutil.which("cc") or shutil.which("gcc")):
        raise SetupError(
            "no C compiler here, and Proteina-Complexa needs one: its dependency "
            "cpdb-protein has no wheel for Python 3.12, so it is built from "
            "source. Install one first -- `apt-get install -y build-essential` "
            "on Debian or Ubuntu -- and run this again. Nothing else in the "
            "install needs it.")

    if not shutil.which("uv"):
        attempt("uv", pip, getattr(args, "python", None) or sys.executable, "uv")
    uv = shutil.which("uv") or str(Path(sys.executable).parent / "uv")

    say(f"  installing into {root} (python {PROTEINA_PYTHON_VERSION}, --minimal:"
        " no JAX, no ColabFold, no AF2)")
    root.mkdir(parents=True, exist_ok=True)

    def run_installer() -> None:
        env = dict(os.environ)
        # The script calls bare `uv`, and pip puts it somewhere that is on PATH
        # for this process but not necessarily for a subshell.
        env["PATH"] = str(Path(uv).parent) + os.pathsep + env.get("PATH", "")
        env.setdefault("UV_HTTP_TIMEOUT", "300")
        done = subprocess.run(
            ["bash", str(installer), "--minimal",
             "--python", PROTEINA_PYTHON_VERSION, "--root", str(root)],
            cwd=str(home), env=env, capture_output=True, text=True, timeout=7200)
        if done.returncode != 0:
            tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-25:]
            raise SetupError("build_uv_env.sh failed:\n  " + "\n  ".join(tail))
        for line in (done.stdout or "").splitlines():
            if line.startswith(("[", "      Python:", "Error")):
                say("  " + line.rstrip())

    attempt("proteina environment", run_installer)


def setup_rfaa(args, attempt, say) -> None:
    """RFdiffusionAA, in an environment of its own.

    Upstream's sanctioned install is an Apptainer image -- `wget
    rf_se3_diffusion.sif` and run the script inside it. That is not available
    here: the hosted worker is already a container and nesting one needs
    privileges the ECS task does not have, and on Colab there is no apptainer
    at all. So this builds the same environment the .sif holds, by the route
    RoseTTAFold-All-Atom's own Dockerfile takes.

    Four steps and one of them is not obvious.

      * the checkout, pinned, **with its submodule** -- the model is in
        `lib/rf2aa` and the symlink it imports through is there either way;
      * the checkpoint, 1.3 GB, size-checked after the fact for the reason
        `collect_proteina` gives: a truncated checkpoint loads quietly;
      * its own virtualenv, because torch here is whatever dgl's wheels were
        built against and that is not RFdiffusion's torch;
      * SE3Transformer from **the checkout**, not from NVIDIA's monorepo. This
        is the one real difference from `setup_placer`, which git-installs
        NVIDIA's copy: RoseTTAFold-All-Atom vendors it, so the version is
        pinned by the submodule and there is nothing to fetch. `--no-deps` is
        upstream's own flag, and it matters -- the vendored requirements.txt
        asks for e3nn==0.3.3, which would walk e3nn backwards under the rest
        of the stack.

    macOS is refused rather than attempted. PLACER has a Mac path because
    upstream document an mps fork of SE3Transformer and PLACER is the one model
    here a laptop can usefully run; there is no such fork for this one, the
    vendored SE3Transformer wants CUDA, and a 32-block diffusion model over a
    hundred steps is not a laptop's work anyway. Saying so beats installing a
    stack that cannot run and finding out at the first job.
    """
    if sys.platform == "darwin":
        raise SetupError(
            "RFdiffusionAA has no macOS path. Its network is the vendored NVIDIA "
            "SE3Transformer, which needs CUDA, and upstream's only supported "
            "install is a CUDA Apptainer image. Run `setup --only rfaa` on the GPU "
            "machine -- on a hosted deployment that is what "
            "`deploy/aws/worker/build.sh image` does. PLACER is the model here that "
            "does run on a Mac.")

    home = Path(getattr(args, "rfaa_home", None) or RFAA_HOME).expanduser()
    root = Path(getattr(args, "rfaa_root", None) or RFAA_ROOT).expanduser()
    python = str(getattr(args, "rfaa_python", "") or "")
    into = Path(getattr(args, "rfaa_weights", None) or RFAA_WEIGHTS_DIR).expanduser()

    attempt("rfdiffusion-aa checkout", clone_at, home, RFAA_GIT, RFAA_COMMIT,
            RFAA_MARKER, "--rfaa-home", True)
    if not (home / RFAA_SUBMODULE_MARKER).is_file():
        say(f"  ! {home / RFAA_SUBMODULE} is empty, so the model itself is not "
            f"here. `import rf2aa` will fail through the symlink beside "
            f"{RFAA_MARKER}; re-run with git able to reach github.com")

    checkpoint = into / RFAA_WEIGHTS_FILE
    if getattr(args, "skip_weights", False):
        say(f"  not fetching {RFAA_WEIGHTS_FILE}; publish it to {into} with")
        say("  `deploy/aws/worker/build.sh weights rfdiffusion_aa`")
    elif checkpoint.is_file() and checkpoint.stat().st_size == RFAA_WEIGHTS_BYTES:
        say(f"  checkpoint already at {checkpoint} ({human(RFAA_WEIGHTS_BYTES)})")
    else:
        into.mkdir(parents=True, exist_ok=True)
        say(f"  fetching {RFAA_WEIGHTS_FILE} — {human(RFAA_WEIGHTS_BYTES)}, once")
        if attempt(f"download {RFAA_WEIGHTS_FILE}", download, RFAA_WEIGHTS_URL,
                   checkpoint) and checkpoint.is_file():
            landed = checkpoint.stat().st_size
            if landed != RFAA_WEIGHTS_BYTES:
                say(f"  ! {RFAA_WEIGHTS_FILE} came back as {human(landed)} and should "
                    f"be {human(RFAA_WEIGHTS_BYTES)}. Either the IPD have republished "
                    f"it -- in which case update RFAA_WEIGHTS_BYTES -- or the download "
                    f"did not finish. Do not run a design on it either way: a "
                    f"checkpoint that is the wrong bytes loads without complaining.")

    if python:
        say(f"  installing into the interpreter given: {python}")
    else:
        python = make_venv(root, RFAA_PYTHON_VERSION, "rfdiffusion-aa",
                           attempt, say)

    if not Path(python).exists():
        raise SetupError(f"no interpreter at {python} after making the environment, "
                         "so there is nothing to install into")

    ensure_pip(python, say)
    attempt("pip", pip, python, "--upgrade", "pip")

    # The tag is all this is for -- cp310, cp311 -- which is what decides which
    # dgl wheels exist at all. `probe` only wants an interpreter and a path.
    probed = probe(python, home, timeout=300)
    tag = probed.get("tag") or ""
    if not tag:
        raise SetupError(f"could not ask {python} what wheels it takes: "
                         + str(probed.get("error") or "no tag reported"))
    pin, wheel, where, why = resolve_dgl(
        tag, RFAA_TORCH, cuda_version(RFAA_CUDA),
        needs="RFdiffusionAA, whose network is built on SE3Transformer (a DGL model),")
    if not wheel:
        raise SetupError(why)
    settled = pin or f"{RFAA_TORCH}+{RFAA_CUDA}"
    say(f"  dgl from {where}")
    if pin:
        say(f"  ! DGL serves nothing for upstream's torch {RFAA_TORCH}+{RFAA_CUDA}; "
            f"RFdiffusionAA will run on {settled}")
    attempt("torch", pip, python, f"torch=={settled}",
            "--index-url", TORCH_INDEX + settled.split("+")[1],
            "--extra-index-url", "https://pypi.org/simple")
    # Named together for the reason setup_rfdiffusion_deps gives: dgl's own
    # loose torch requirement is otherwise licence to move it straight back.
    attempt("dgl", pip, python, wheel, f"torch=={settled}")
    se3 = home / RFAA_SE3_SUBDIR
    if se3.is_dir():
        attempt("se3-transformer", pip, python, "--no-deps", str(se3))
    else:
        say(f"  ! {se3} is not there, so SE3Transformer cannot be installed from "
            f"the checkout — the submodule did not land")
    attempt("se3-transformer dependencies", pip, python, *RFAA_SE3_DEPS)
    # After torch, never before: e3nn requires it, and installing it first on a
    # fresh environment drags in whatever torch PyPI offers today -- which is
    # not the one dgl's bundled libraries are named for.
    attempt("rfdiffusion-aa dependencies", pip, python, *RFAA_DEPS)


def setup_rfd3(args, attempt, say) -> None:
    """RFdiffusion3, in an environment of its own.

    The simplest install here: one published package and one file. No checkout,
    no submodule, no DGL, no SE3Transformer -- and so the only backbone engine
    with a macOS path, which is not a courtesy. Upstream's README says a Mac
    needs somebody's fork; 1.0.0 does not, and a forty-residue design took
    twenty-four seconds on an M4 when this was written.

    Python 3.12 and torch 2.11 are upstream's floors, and nobody else's here.
    On Linux torch is installed first, from the CUDA index, and then named again
    beside the package: `rc-foundry` asks for `torch>=2.11` and left to itself
    pip would fetch whichever build PyPI serves by default today, which is a
    newer CUDA than the driver this was chosen for.
    """
    root = Path(getattr(args, "rfd3_root", None) or RFD3_ROOT).expanduser()
    into = Path(getattr(args, "rfd3_weights", None) or RFD3_WEIGHTS_DIR).expanduser()
    python = str(getattr(args, "rfd3_python", "") or "")

    if python:
        say(f"  installing into the interpreter given: {python}")
    else:
        if not shutil.which("uv") and sys.version_info[:2] < (3, 12):
            raise SetupError(
                f"RFdiffusion3 needs Python 3.12 or newer and this is "
                f"{sys.version_info[0]}.{sys.version_info[1]}. Install `uv` (it fetches the "
                "right Python by itself), or run this with a newer interpreter.")
        python = make_venv(root, RFD3_PYTHON_VERSION, "rfdiffusion3", attempt, say)
    if not Path(python).exists():
        raise SetupError(f"no interpreter at {python} after making the environment, "
                         "so there is nothing to install into")
    ensure_pip(python, say)
    attempt("pip", pip, python, "--upgrade", RFD3_PIP)
    pinned: list = []
    if sys.platform != "darwin":
        torch = f"torch=={RFD3_TORCH}+{RFD3_CUDA}"
        attempt("torch", pip, python, torch, "--index-url", TORCH_INDEX + RFD3_CUDA,
                "--extra-index-url", "https://pypi.org/simple")
        pinned = [torch, "--extra-index-url", TORCH_INDEX + RFD3_CUDA]
    attempt("rfdiffusion3 package", pip, python, *RFD3_DEPS, *pinned)

    checkpoint = into / RFD3_WEIGHTS_FILE
    if getattr(args, "skip_weights", False):
        say(f"  not fetching {RFD3_WEIGHTS_FILE}; publish it to {into} with")
        say("  `deploy/aws/worker/build.sh weights rfdiffusion3`")
    elif checkpoint.is_file() and checkpoint.stat().st_size == RFD3_WEIGHTS_BYTES:
        say(f"  checkpoint already at {checkpoint} ({human(RFD3_WEIGHTS_BYTES)})")
    else:
        into.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(str(into)).free
        if free < RFD3_WEIGHTS_BYTES + 2_000_000_000:
            raise SetupError(
                f"{human(RFD3_WEIGHTS_BYTES)} of checkpoint will not fit: {into} has "
                f"{human(free)} free, and filling a disk is worse than not having a model. "
                "Free some space, or point --rfd3-weights at another disk.")
        say(f"  fetching {RFD3_WEIGHTS_FILE} — {human(RFD3_WEIGHTS_BYTES)}, once")
        attempt(f"download {RFD3_WEIGHTS_FILE}", download, RFD3_WEIGHTS_URL, checkpoint)


def setup_boltz(args, attempt, say) -> None:
    """Boltz-1, in an environment of its own.

    One published package and two files. With `--boltz-python` it installs into
    the interpreter given, which is how the image shares one torch between this
    and RFdiffusion3: the environment is made with --system-site-packages over
    an interpreter that already has it, and pip sees the requirement as met.
    """
    root = Path(getattr(args, "boltz_root", None) or BOLTZ_ROOT).expanduser()
    into = Path(getattr(args, "boltz_weights", None) or BOLTZ_WEIGHTS_DIR).expanduser()
    python = str(getattr(args, "boltz_python", "") or "")
    if python:
        say(f"  installing into the interpreter given: {python}")
    else:
        python = make_venv(root, BOLTZ_PYTHON_VERSION, "boltz", attempt, say)
    if not Path(python).exists():
        raise SetupError(f"no interpreter at {python} after making the environment, "
                         "so there is nothing to install into")
    ensure_pip(python, say)
    attempt("pip", pip, python, "--upgrade", RFD3_PIP)
    if sys.platform != "darwin" and not getattr(args, "boltz_python", ""):
        attempt("torch", pip, python, f"torch=={RFD3_TORCH}+{RFD3_CUDA}",
                "--index-url", TORCH_INDEX + RFD3_CUDA,
                "--extra-index-url", "https://pypi.org/simple")
    attempt("boltz package", pip, python, *BOLTZ_DEPS)
    if getattr(args, "skip_weights", False):
        say(f"  not fetching the weights; publish them to {into} with")
        say("  `deploy/aws/worker/build.sh weights boltz1`")
        return
    into.mkdir(parents=True, exist_ok=True)
    for name, entry in BOLTZ_WEIGHTS.items():
        path = into / name
        if path.is_file() and path.stat().st_size == entry["bytes"]:
            say(f"  {name} already there ({human(entry['bytes'])})")
            continue
        free = shutil.disk_usage(str(into)).free
        if free < entry["bytes"] + 2_000_000_000:
            raise SetupError(
                f"{human(entry['bytes'])} of {name} will not fit: {into} has "
                f"{human(free)} free. Free some space, or point --boltz-weights at "
                "another disk.")
        attempt(f"download {name}", download, entry["url"], path)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def setup_ligandmpnn(args, attempt, say) -> None:
    """LigandMPNN: four checkpoints, and RFdiffusion3's package if it is not there.

    It ships inside `rc-foundry`, so the only thing it has of its own is the
    weights. Where RFdiffusion3 is installed already this is a few seconds and
    40 MB; where it is not, the package goes in first -- without that engine's
    2.7 GB checkpoint, which nothing here needs.

    Each file is checked against the hash this build was written against. The
    host serves no checksum and is not pinned to a revision, so a size that
    matches is not yet the file that was measured.
    """
    python = str(getattr(args, "ligandmpnn_python", "") or LIGANDMPNN_PYTHON)
    into = Path(getattr(args, "ligandmpnn_weights", None) or LIGANDMPNN_WEIGHTS_DIR).expanduser()
    if Path(python).exists():
        say(f"  using {python}")
    else:
        say(f"  no interpreter at {python}. LigandMPNN is part of RFdiffusion3's package, so "
            "that goes in first, without the engine's 2.7 GB checkpoint")
        given = copy.copy(args)
        given.skip_weights = True
        if getattr(args, "ligandmpnn_python", ""):
            given.rfd3_python = args.ligandmpnn_python
        setup_rfd3(given, attempt, say)

    if getattr(args, "skip_weights", False):
        say(f"  not fetching the checkpoints; publish them to {into} with")
        say("  `deploy/aws/worker/build.sh weights ligandmpnn`")
        return
    into.mkdir(parents=True, exist_ok=True)
    for name, entry in LIGANDMPNN_WEIGHTS.items():
        path = into / name
        if (path.is_file() and path.stat().st_size == entry["bytes"]
                and file_sha256(path) == entry["sha256"]):
            say(f"  {name} already there ({human(entry['bytes'])})")
            continue
        free = shutil.disk_usage(str(into)).free
        if free < entry["bytes"] + 200_000_000:
            raise SetupError(f"{human(entry['bytes'])} of {name} will not fit: {into} has "
                             f"{human(free)} free")
        path.unlink(missing_ok=True)
        attempt(f"download {name}", download, entry["url"], path)
        if path.is_file() and file_sha256(path) != entry["sha256"]:
            path.unlink(missing_ok=True)
            attempt(f"check {name}", _refuse, f"{name} is not the file this build was written "
                    "against: its hash differs. The host may have republished it; the hashes "
                    "are LIGANDMPNN_WEIGHTS")


def _refuse(message: str) -> None:
    raise SetupError(message)


def setup_placer(args, attempt, say) -> None:
    """PLACER, in an environment of its own.

    Short compared with the other three, for three reasons that are all
    properties of the model rather than of this code:

      * there are no weights to fetch -- they are checked into the repository
        under BSD-3-Clause, 61 MB, and the clone brings them;
      * there is no installer to run and no package to install, because
        upstream is a checkout you put on sys.path rather than a distribution;
      * and the dependency list is short enough to name, which is why it is
        named in PLACER_DEPS rather than resolved from a conda file this would
        have to parse.

    What is not short is dgl, and it is the same dgl problem RFdiffusion has:
    its wheels load libraries named for the exact torch they were built
    against, its own index lists wheels the bucket refuses to serve, and PyPI
    has only an ancient CPU build. So upstream's torch is asked for first and
    dgl is resolved against it by `resolve_dgl` -- the same function, rather
    than a second opinion that can drift from the first.

    It drifted. This called `dgl_index` directly for one hard-pinned stack
    while saying the sentence above, and when DGL's bucket stopped serving any
    wheel for torch 2.3 that one index was the whole of PLACER's options, so
    `setup --only placer` failed, and because the image asserts on PLACER it
    took Proteina, RFdiffusion and ESM3 down with it.

    On macOS none of that applies: there is no CUDA, dgl comes from PyPI, and
    SE3Transformer has to be the mps fork because NVIDIA's imports nvtx. The
    branch is here because this is the one model in proteinCAD a laptop can
    actually run, so a Mac install is a supported path rather than an accident.
    """
    home = Path(getattr(args, "placer_home", None) or PLACER_HOME).expanduser()
    root = Path(getattr(args, "placer_root", None) or PLACER_ROOT).expanduser()
    python = str(getattr(args, "placer_python", "") or "")

    attempt("placer checkout", clone_at, home, PLACER_GIT, PLACER_COMMIT,
            PLACER_MARKER, "--placer-home")

    # The weights, as a check rather than a download. Saying so out loud is
    # worth a line: every other model in this file has a publish step, and
    # somebody reading the setup output will look for PLACER's and not find it.
    weights = home / PLACER_WEIGHTS
    if weights.is_file():
        say(f"  weights: {weights} ({human(weights.stat().st_size)}), from the "
            f"checkout — there is nothing to publish for this model")
    else:
        say(f"  ! {weights} is not in the checkout, which should not happen: "
            f"PLACER ships its weights in git")

    if python:
        say(f"  installing into the interpreter given: {python}")
    else:
        python = make_venv(root, PLACER_PYTHON_VERSION, "placer", attempt, say)

    if not Path(python).exists():
        raise SetupError(f"no interpreter at {python} after making the environment, "
                         "so there is nothing to install into")

    ensure_pip(python, say)
    attempt("pip", pip, python, "--upgrade", "pip")

    if sys.platform == "darwin":
        # No CUDA and no NVIDIA SE3Transformer. dgl's macOS wheels are on PyPI
        # and are CPU-only, which is what mps wants anyway: PLACER runs its
        # graph construction on the CPU and the network on the device.
        say("  macOS: cpu/mps build — dgl from PyPI, SE3Transformer from the "
            "mps fork upstream document")
        attempt("torch", pip, python, *PLACER_MAC_TORCH)
        attempt("dgl", pip, python, "dgl==2.2.0")
        attempt("se3-transformer", pip, python, *PLACER_SE3_DEPS,
                PLACER_SE3_MPS, "nvtx")
    else:
        # `probe` only wants an interpreter; the path is what it puts on
        # PYTHONPATH, and the checkout is the right thing to put there. What is
        # being read out of it is `tag` -- cp310, cp311 -- which is what decides
        # which dgl wheels exist at all.
        probed = probe(python, home, timeout=300)
        tag = probed.get("tag") or ""
        if not tag:
            raise SetupError(f"could not ask {python} what wheels it takes: "
                             + str(probed.get("error") or "no tag reported"))
        # Upstream's stack is the preference and every other stack is the
        # fallback, which is the whole difference between this and what it
        # replaced. A model whose output is the product is a poor place to
        # discover whether it survived two minor versions of torch -- that was
        # the argument for the hard pin, and it is still a good argument. It
        # loses to the fact that there is no dgl to pair with torch 2.3 at all:
        # torch-2.3/cu121 is not published, and every other old index lists
        # wheels the bucket then refuses. A pin whose wheel cannot be fetched
        # is not caution, it is a build that stops.
        #
        # So resolve_dgl decides, with upstream's stack named as the preferred
        # one. It stays on 2.3.1+cu121 the day DGL serves it again, with no
        # change here.
        pin, wheel, where, why = resolve_dgl(
            tag, PLACER_TORCH, cuda_version(PLACER_CUDA),
            needs="PLACER, whose network is built on SE3Transformer (a DGL model),")
        if not wheel:
            raise SetupError(why)
        # None means the preferred stack won, so upstream's pin is what to
        # install -- unlike RFdiffusion, nothing is installed here yet.
        settled = pin or f"{PLACER_TORCH}+{PLACER_CUDA}"
        say(f"  dgl from {where}")
        if pin:
            # Said out loud and kept in the report: "PLACER ran on a torch
            # upstream did not pin" is the first thing to reach for if a score
            # ever looks wrong, and it is invisible otherwise.
            say(f"  ! DGL serves nothing for upstream's torch "
                f"{PLACER_TORCH}+{PLACER_CUDA}; PLACER will run on {settled}")
        attempt("torch", pip, python, f"torch=={settled}",
                "--index-url", TORCH_INDEX + settled.split("+")[1],
                "--extra-index-url", "https://pypi.org/simple")
        # Named together for the reason setup_rfdiffusion_deps gives: dgl's own
        # loose torch requirement is otherwise licence to move it straight back.
        attempt("dgl", pip, python, wheel, f"torch=={settled}")
        attempt("se3-transformer", pip, python, "--no-deps", PLACER_SE3)
        attempt("se3-transformer dependencies", pip, python, *PLACER_SE3_DEPS)

    # After torch, never before: e3nn requires it, and installing it first on a
    # fresh environment drags in whatever torch PyPI offers today -- which is
    # not the one dgl's bundled libraries are named for.
    attempt("placer dependencies", pip, python, *PLACER_DEPS)


def human(size: int) -> str:
    """Sizes the way a person reads them. A weight file truncated to a few
    hundred bytes -- an error page saved as a .pt -- has to not print as `0 MB`."""
    return f"{size / 1e6:.0f} MB" if size >= 1e6 else f"{size} bytes"


def download(url: str, path: Path) -> None:
    """Fetch unless an intact copy is already there.

    Weights are ~480 MB each and a cut-off download leaves a file that looks
    present but fails much later, inside torch.load. Comparing against the
    declared length is what makes re-running this cell trustworthy.
    """
    request = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            expected = int(response.headers.get("Content-Length") or 0)
    except Exception as error:
        raise SetupError(f"cannot reach {url}: {error}") from error

    if path.is_file() and (not expected or path.stat().st_size == expected):
        say(f"  {path.name} already complete ({human(path.stat().st_size)})")
        return
    if path.is_file():
        say(f"  {path.name} is {human(path.stat().st_size)}, expected "
            f"{human(expected)} — fetching again")

    part = path.with_suffix(path.suffix + ".part")
    say(f"  downloading {path.name} ({human(expected)})")
    try:
        with urllib.request.urlopen(url, timeout=120) as response, open(part, "wb") as out:
            shutil.copyfileobj(response, out, 1 << 20)
    except Exception as error:
        part.unlink(missing_ok=True)
        raise SetupError(f"download of {path.name} failed: {error}") from error
    if expected and part.stat().st_size != expected:
        size = part.stat().st_size
        part.unlink(missing_ok=True)
        raise SetupError(f"{path.name} came back as {size} bytes, not {expected}")
    part.replace(path)


def weights_wanted(choice) -> list:
    """Which checkpoints to fetch up front.

    `core` is the default because a binder run only ever picks between two of
    them and 3.9 GB of weights is a slow first cell for capabilities most jobs
    never reach. Nothing is lost by it: a job that needs another one says so and
    the worker fetches it then.
    """
    text = str(choice or "core").strip()
    if text == "all":
        return sorted(WEIGHTS)
    if text in ("core", ""):
        return list(CORE_WEIGHTS)
    if text == "none":
        return []
    names, unknown = [], []
    for name in re.split(r"[,\s]+", text):
        if not name:
            continue
        (names if name in WEIGHTS else unknown).append(name)
    if unknown:
        raise SetupError(f"no such checkpoint: {', '.join(unknown)}. "
                         f"Known: {', '.join(sorted(WEIGHTS))}")
    return names


def proteina_models_wanted(text) -> list:
    """Which of the three checkpoint pairs to fetch. The protein one by default.

    `all` is spelled out rather than being the default: the three pairs are
    nineteen gigabytes together and seven on their own, and the protocol most
    people want is the one the published binder numbers came from.
    """
    text = str(text or "proteina").strip()
    if text in ("all", "*"):
        return list(PROTEINA_WEIGHTS)
    names, unknown = [], []
    for name in re.split(r"[,\s]+", text):
        if not name:
            continue
        (names if name in PROTEINA_WEIGHTS else unknown).append(name)
    if unknown:
        raise SetupError(f"no such proteina checkpoint: {', '.join(unknown)}. "
                         f"Known: {', '.join(PROTEINA_WEIGHTS)}, or `all`.")
    return names or ["proteina"]


def run_setup(args) -> int:
    if getattr(args, "only", None) == "rpxdock":
        # Shares nothing with the rest of this: no torch, no card, no checkout.
        return setup_rpxdock(args)
    repo = Path(args.rfdiffusion).expanduser()
    python = args.python
    # Which halves of the pipeline to build. Both by default; separately when
    # one is already in place and only the other is wanted.
    only = getattr(args, "only", None) or "all"
    backbone, folding = only in ("all", "rfdiffusion"), only in ("all", "fold")
    # ESM3 is deliberately not part of `all`. It is a second backbone engine
    # rather than a missing piece of the first, and 5.5 GB that most runs of
    # `setup` have no use for is not something to fetch by default.
    esm3 = only == "esm3"
    # Proteina is excluded from `all` for the same reason and one more: its
    # environment is a second Python, a second torch and a second CUDA stack,
    # and building it is a quarter of an hour on a box that may not have a card
    # new enough to run it. Asked for by name or not at all.
    proteina = only == "proteina"
    # PLACER is excluded from `all` like the two above, but for the opposite
    # reason: it is small. There is nothing to download -- 61 MB of weights
    # arrive with the clone -- and the whole of it is one virtualenv. It is
    # named rather than default only because it is a second torch, and a
    # machine that wanted the backbone engines should not grow one by surprise.
    placer = only == "placer"
    # Excluded from `all` for Proteina's reasons exactly: a second torch in a
    # second virtualenv, a 1.3 GB checkpoint, and a checkout with a submodule.
    # Asked for by name or not at all.
    rfaa = only == "rfaa"
    # And this one, for the size of it: a torch of its own and 2.7 GB.
    rfd3 = only == "rfd3"
    boltz = only == "boltz"
    ligandmpnn = only == "ligandmpnn"
    troubles: list = []

    def attempt(what, function, *arguments):
        """Run a step, remember a failure, and carry on.

        Steps here are largely independent -- the dependencies that are not dgl
        do not care whether dgl worked -- so stopping at the first failure just
        hides the rest of the picture. That is exactly what happened in practice:
        one unreachable wheel aborted the run and left e3nn and hydra
        uninstalled, so the next report blamed three things instead of one.
        """
        try:
            function(*arguments)
            return True
        except SetupError as error:
            say(f"  ! {what}: {error}")
            troubles.append(f"{what}: {error}")
            return False

    before = probe(python, repo, timeout=300)
    if before.get("error"):
        raise SetupError(before["error"])
    tag = before["tag"]
    say(f"python {before['python']} ({tag}), torch {before.get('torch')}, "
        f"cuda build {before.get('cuda_build')}\n")

    models = repo / "models"
    pin, pinned = None, False
    if backbone:
        say("=== 1/5  RFdiffusion checkout")
        attempt("checkout", clone, repo)

        say("\n=== 2/5  model weights")
        models.mkdir(parents=True, exist_ok=True)
        for name in weights_wanted(getattr(args, "weights", None)):
            attempt(f"download {name}", download, WEIGHTS[name], models / name)

        say("\n=== 3/5  dependencies")
        pin, pinned = setup_rfdiffusion_deps(python, before, tag, attempt, troubles, say)

    # After torch has settled, whether it moved in this run or an earlier one:
    # anything compiled against the torch that used to be here is broken now,
    # and the failure it produces names something else entirely.
    settled = (pin if pinned else None) or before.get("torch")
    if settled:
        align_torch_extras(python, settled, attempt)

    if folding:
        say("\n=== 4/5  sequence design and the folding check")
        attempt("ProteinMPNN", clone, Path(getattr(args, "proteinmpnn", None)
                                           or DEFAULT_PROTEINMPNN).expanduser(),
                PROTEINMPNN_GIT, "protein_mpnn_run.py")
        attempt("folding dependencies", pip, python, *FOLD_DEPS,
                *([f"torch=={settled}"] if settled else []))
        model = getattr(args, "esmfold_model", None) or ESMFOLD_MODEL
        if getattr(args, "skip_weights", False):
            say(f"  not fetching {model}; the first fold job will download it")
        else:
            say(f"  fetching {model} — about 8.5 GB, once")
            attempt(f"download {model}", prefetch, python, model)

    if esm3:
        say("\n=== 4/5  ESM3")
        where = getattr(args, "esm3_python", "") or python
        # The torch pin is RFdiffusion's, and it only applies where RFdiffusion
        # lives. Carrying it into an interpreter of ESM3's own would impose a
        # constraint for the sake of a model that is not installed there.
        pinned_torch = [f"torch=={settled}"] if settled and where == python else []
        if where != python:
            say(f"  installing into {where}")
        # The package first and alone, so pip cannot reach its dependency list.
        attempt("esm3 package", pip, where, "--no-deps", ESM3_PACKAGE)
        attempt("esm3 dependencies", pip, where, *ESM3_DEPS, *pinned_torch)
        model = getattr(args, "esm3_model", None) or ESM3_MODEL
        # A token means the weights are never loaded here, so fetching them
        # would be 5.5 GB spent on a file nothing opens. The package is still
        # wanted -- it is the client -- which is why this skips the download
        # and not the install above it.
        if (getattr(args, "esm3_token", "")
                or os.environ.get("PROTEINCAD_ESM3_TOKEN", "")).strip():
            say(f"  a token is set, so {model} is reached over {ESM3_API_URL};")
            say("  nothing to download, and no GPU needed for it")
        elif getattr(args, "skip_weights", False):
            say(f"  not fetching {model}; the first job will download it")
        elif Path(model).expanduser().exists():
            say(f"  {model} is a local path; nothing to fetch")
        else:
            say(f"  fetching {model} — about 5.5 GB, once")
            say(f"  (or set PROTEINCAD_ESM3_TOKEN from {ESM3_API_SIGNUP} and skip this)")
            attempt(f"download {model}", prefetch_esm3, where, model)

    if proteina:
        say("\n=== 4/5  Proteina-Complexa")
        setup_proteina(args, attempt, say)
        root = Path(getattr(args, "proteina_ckpts", None) or PROTEINA_CKPT_ROOT)
        if getattr(args, "skip_weights", False):
            say(f"  not fetching checkpoints; publish them to {root} with")
            say("  `deploy/aws/worker/build.sh weights proteina`")
        else:
            for name in proteina_models_wanted(getattr(args, "proteina_models", None)):
                into = proteina_ckpt_dir(name, root)
                into.mkdir(parents=True, exist_ok=True)
                say(f"  {name} — {human(sum(PROTEINA_WEIGHTS[name]['sizes'].values()))}")
                for file, url in proteina_weight_urls(name).items():
                    attempt(f"download {file}", download, url, into / file)

    if placer:
        say("\n=== 4/5  PLACER")
        setup_placer(args, attempt, say)

    if rfaa:
        say("\n=== 4/5  RFdiffusionAA")
        setup_rfaa(args, attempt, say)

    if rfd3:
        say("\n=== 4/5  RFdiffusion3")
        setup_rfd3(args, attempt, say)

    if boltz:
        say("\n=== 4/5  Boltz-1")
        setup_boltz(args, attempt, say)
        # Asked of its own interpreter and answered here: the report below is
        # about RFdiffusion's, which an install of this one alone need not have.
        where = (getattr(args, "boltz_python", "") or
                 str(Path(getattr(args, "boltz_root", None) or BOLTZ_ROOT) / "bin" / "python"))
        found = boltz_probe(where)
        wrong = list(troubles) + ([found["error"]] if found.get("error") else [])
        wrong += [f"cannot import {name} ({state})"
                  for name, state in (found.get("modules") or {}).items() if state != "ok"]
        for problem in wrong:
            say("  ! " + problem)
        say("Boltz-1 is " + ("not ready." if wrong else "ready."))
        return 1 if wrong else 0

    if ligandmpnn:
        say("\n=== 4/5  LigandMPNN")
        setup_ligandmpnn(args, attempt, say)
        where = str(getattr(args, "ligandmpnn_python", "") or LIGANDMPNN_PYTHON)
        found = ligandmpnn_probe(where) if Path(where).exists() else {
            "error": f"no interpreter at {where}", "modules": {}}
        wrong = list(troubles) + ([found["error"]] if found.get("error") else [])
        wrong += [f"cannot import {name} ({state})"
                  for name, state in (found.get("modules") or {}).items() if state != "ok"]
        if not getattr(args, "skip_weights", False):
            wrong += LigandMPNN(where, getattr(args, "ligandmpnn_weights", None) or "").installed()
        for problem in wrong:
            say("  ! " + problem)
        say("LigandMPNN is " + ("not ready." if wrong else "ready."))
        return 1 if wrong else 0

    say("\n=== 5/5  checking it can actually run")
    return report_setup(args, python, repo, models, troubles, attempt, backbone, folding,
                        esm3=esm3, proteina=proteina, placer=placer, rfaa=rfaa, rfd3=rfd3)


# ESM3's weights are not a Hugging Face repo id the hub will snapshot blindly:
# the loader resolves several files -- the model, the structure encoder and
# decoder, the function tokeniser -- and which ones depend on the variant. So
# the fetch is done by asking the library to load it, once, and letting its own
# resolver pull what it needs into the cache the next run will read.
PREFETCH_ESM3 = ("import sys;from esm.models.esm3 import ESM3;"
                 "ESM3.from_pretrained(sys.argv[1]);print('fetched')")


def prefetch_esm3(python: str, model: str) -> None:
    done = subprocess.run([python, "-c", PREFETCH_ESM3, model],
                          capture_output=True, text=True, env=esm3_environment())
    if done.returncode != 0:
        tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-4:]
        hint = ""
        if any("401" in line or "403" in line or "gated" in line.lower()
               or "awaiting" in line.lower() for line in tail):
            # These download anonymously today, so an authorisation error means
            # the repo has been gated since this was written rather than that a
            # token was forgotten. The two have different fixes.
            hint = (f" — these weights were public when this was written, so that reads as "
                    f"the repo having been gated since. Check {ESM3_LICENCE} and set "
                    "HF_TOKEN from an account allowed to read it")
        raise SetupError(f"could not fetch {model}: " + " / ".join(tail) + hint)


def setup_rfdiffusion_deps(python, before, tag, attempt, troubles, say):
    """torch, dgl and the rest, in the one order that works. Returns the torch
    pin that was chosen and whether it actually installed."""
    pin, wheel, where, why = resolve_dgl(tag, before.get("torch"),
                                         before.get("cuda_build"))
    pinned = False
    if not wheel:
        # The reason comes from resolve_dgl rather than being guessed from a
        # count here. It used to be guessed, and the guess was wrong in the
        # one case that mattered: when the host stopped resolving, every index
        # returned nothing, which looked identical to "no build for this
        # Python" -- so a build on Python 3.10 was advised to move to Python
        # 3.10, and the actual cause took a trawl through a CodeBuild log.
        troubles.append(f"no installable DGL for Python {before['python']} ({tag}): {why}")
        say(f"  ! {troubles[-1]}")
    else:
        say(f"  dgl from {where}")
        if pin and not before.get("torch"):
            say(f"  no torch here yet; installing {pin}")
        elif pin:
            say(f"  dgl has no build for torch {before.get('torch')}; pinning torch {pin}")
        else:
            say(f"  keeping torch {before.get('torch')}, which dgl built against")
        # PyPI stays in the search path for torch's own dependencies, which the
        # CUDA index does not necessarily carry. There is no ambiguity about
        # torch itself: PyPI has no `+cu124` build to be confused with.
        pinned = not pin or attempt(
            "torch", pip, python, f"torch=={pin}",
            "--index-url", TORCH_INDEX + pin.split("+")[1],
            "--extra-index-url", "https://pypi.org/simple")

        # dgl's wheel links against libtorch, so it has to be reinstalled
        # whenever torch moves -- a dgl that imported fine a moment ago will not
        # survive the change. Naming the torch version in the same command stops
        # pip treating dgl's own loose torch requirement as licence to move it
        # straight back.
        if not pinned:
            # Installing it anyway would bind it to the torch that is still here,
            # which is precisely the one dgl has no build for.
            say("  skipping dgl: it has to match the torch that would not install")
        elif pin or before["modules"].get("dgl") != "ok":
            if pin:
                subprocess.run([python, "-m", "pip", "uninstall", "-y", "dgl"],
                               capture_output=True, text=True)
            attempt("dgl", pip, python, wheel, f"torch=={pin or before.get('torch')}")

    # After torch, never before: e3nn requires torch, so installing it first on a
    # machine without one would drag in whatever torch PyPI offers today -- which
    # is not the version dgl's bundled libraries are named for. Naming the version
    # again here stops e3nn's own requirement from moving it afterwards -- but
    # only the one actually installed, or pip is handed a constraint nothing meets.
    settled = (pin if pinned else None) or before.get("torch")
    attempt("dependencies", pip, python, *PURE_DEPS,
            *([f"torch=={settled}"] if settled else []))
    return pin, pinned


def report_setup(args, python, repo, models, troubles, attempt, backbone, folding,
                 esm3: bool = False, proteina: bool = False,
                 placer: bool = False, rfaa: bool = False, rfd3: bool = False) -> int:
    """Prove the result, then say plainly which stages can and cannot run."""
    after = probe(python, repo, timeout=900)
    if after.get("error"):
        raise SetupError(after["error"])

    # DGL's wheels are compiled against numpy 1. On a numpy 2 host the import
    # fails deep in the C extension, which reads as a DGL problem but is not.
    broken = after["modules"].get("dgl", "")
    if broken != "ok" and re.search(r"numpy|_ARRAY_API|multiarray", broken, re.I):
        say("  dgl was built against numpy 1; pinning numpy below 2 and retrying")
        if attempt("numpy", pip, python, "numpy<2"):
            after = probe(python, repo, timeout=900)

    say(f"  python      {after['python']}")
    say(f"  torch       {after.get('torch')} (cuda build {after.get('cuda_build')})")
    say(f"  gpu         {after.get('gpu') or 'none visible'}")
    say(f"  dgl         {after.get('dgl')}")
    for name, state in after["modules"].items():
        say(f"  {'ok  ' if state == 'ok' else 'FAIL'}  {name}"
            + ("" if state == "ok" else f"  — {state}"))
    say(f"  weights     {', '.join(sorted(p.name for p in models.glob('*.pt'))) or 'NONE'}")

    mpnn = ProteinMPNN(getattr(args, "proteinmpnn", None) or DEFAULT_PROTEINMPNN, python)
    folder = EsmFolder(python, getattr(args, "esmfold_model", None) or ESMFOLD_MODEL)
    stage_two = mpnn.problems() + (folder.problems() if folding else [])
    if folding:
        say(f"  sequences   {'ok' if not mpnn.problems() else mpnn.problems()[0]}")
        say(f"  folding     {'ok' if not folder.problems() else folder.problems()[0]}")
        say(f"  transformers {folder.found.get('transformers') or 'not installed'}")

    esm3_key = (getattr(args, "esm3_token", "")
                or os.environ.get("PROTEINCAD_ESM3_TOKEN", "")).strip()
    engine = Esm3Generator(
        python=getattr(args, "esm3_python", "") or python,
        model=getattr(args, "esm3_model", None) or ESM3_MODEL,
        api_url=ESM3_API_URL if esm3_key else "",
        token=esm3_key) if esm3 else None
    esm3_problems = engine.problems() if engine else []
    if engine:
        say(f"  esm         {engine.found.get('esm') or 'not installed'}")
        say(f"  esm3        {'ok' if not esm3_problems else esm3_problems[0]}")
        if esm3_key:
            say(f"  esm3 runs   on {ESM3_API_URL}, not on this machine")

    proteina_engine = ProteinaGenerator(
        python=(getattr(args, "proteina_python", None) or PROTEINA_PYTHON),
        ckpts=(getattr(args, "proteina_ckpts", None) or PROTEINA_CKPT_ROOT),
    ) if proteina else None
    proteina_problems = proteina_engine.problems() if proteina_engine else []
    if proteina_engine:
        say(f"  proteina    {'ok' if not proteina_problems else proteina_problems[0]}")
        # Said whether or not it worked: the licence is NVIDIA's rather than
        # this project's, and whoever runs setup is the person who has to
        # accept it.
        say(f"  licence     {PROTEINA_LICENCE}")
        for name in sorted(PROTEINA_WEIGHTS):
            absent = proteina_engine.missing(
                next(mode["id"] for mode in PROTEINA_MODES
                     if mode["models"][0] == name))
            say(f"  {name:<11} {'ok' if not absent else 'not on this disk'}")

    placer_engine = PlacerGenerator(
        python=(getattr(args, "placer_python", None)
                # Where it was just put, not where it would have gone.
                or (str(Path(args.placer_root).expanduser() / "bin" / "python")
                    if getattr(args, "placer_root", None) else PLACER_PYTHON)),
        home=(str(Path(getattr(args, "placer_home", None) or PLACER_HOME).expanduser())),
        weights=(getattr(args, "placer_weights", None) or ""),
    ) if placer else None
    placer_problems = placer_engine.problems() if placer_engine else []
    if placer_engine:
        say(f"  placer      {'ok' if not placer_problems else placer_problems[0]}")
        # BSD-3-Clause, and it covers the weights as well as the code -- which
        # is the only reason they can be in an image. Said whether or not the
        # install worked, like Proteina's licence above.
        say(f"  licence     {PLACER_LICENCE}")
        where = placer_engine.found
        if where.get("gpu"):
            say(f"  placer runs on {where['gpu']}")
        elif not placer_problems:
            say("  placer runs on the CPU here — about a minute a model rather "
                "than a second or two, which is usable for a small ensemble")

    rfaa_engine = RFdiffusionAaGenerator(
        home=(getattr(args, "rfaa_home", None) or RFAA_HOME),
        python=(getattr(args, "rfaa_python", None) or RFAA_PYTHON),
        weights=(getattr(args, "rfaa_weights", None) or ""),
    ) if rfaa else None
    rfaa_problems = rfaa_engine.problems() if rfaa_engine else []
    if rfaa_engine:
        say(f"  rfdiffusionaa {'ok' if not rfaa_problems else rfaa_problems[0]}")
        # BSD, University of Washington, and its notice covers the weights as
        # well as the code -- which is the only reason the checkpoint can be
        # published to a bucket. Said whether or not the install worked, like
        # Proteina's and PLACER's above.
        say(f"  licence     {RFAA_LICENCE}")
        say(f"  checkpoint  {rfaa_engine.weights}"
            + ("" if rfaa_engine.weights.is_file() else "  — not on this disk"))
        # The sentence that saves the first user a wasted run. Printed here
        # rather than only in the catalogue because somebody installing this
        # engine is about to use it.
        say("  note        the sequence this engine returns is a placeholder; run")
        say("              stage two over the backbone before calling it a protein")

    rfd3_engine = Rfd3Generator(
        python=(getattr(args, "rfd3_python", None)
                or str(Path(getattr(args, "rfd3_root", None) or RFD3_ROOT).expanduser()
                       / "bin" / "python")),
        weights=(getattr(args, "rfd3_weights", None) or ""),
    ) if rfd3 else None
    rfd3_problems = rfd3_engine.problems() if rfd3_engine else []
    if rfd3_engine:
        found = rfd3_engine.report() or {}
        say(f"  rfdiffusion3 {'ok' if not rfd3_problems else rfd3_problems[0]}")
        say(f"  foundry     {found.get('foundry')} on torch {found.get('torch')}")
        say(f"  licence     {RFD3_LICENCE}")
        say(f"  checkpoint  {rfd3_engine.weights}"
            + ("" if rfd3_engine.weights.is_file() else "  — not on this disk"))
        if found.get("mps"):
            say("  runs on     this Mac's GPU (mps)")

    failed = [n for n, s in after["modules"].items() if s != "ok"]
    if troubles:
        say("\nSteps that did not finish:")
        for trouble in troubles:
            say("  ! " + trouble.splitlines()[0])

    # Each stage is reported on its own. They fail for unrelated reasons and one
    # is useful without the other, so a single verdict would hide which of them
    # is actually available.
    if backbone and failed:
        say("\nBackbones are not ready: " + ", ".join(failed) + " cannot be imported. "
            "The reason is printed beside each one.")
    elif backbone:
        say("\nBackbones are ready.")
    if folding and stage_two:
        say("Sequences and folding are not ready:")
        for problem in stage_two:
            say("  ! " + problem)
    elif folding:
        say("Sequences and folding are ready.")
    if esm3 and esm3_problems:
        say("ESM3 is not ready:")
        for problem in esm3_problems:
            say("  ! " + problem)
    elif esm3:
        say("ESM3 is ready.")
    if proteina and proteina_problems:
        say("Proteina-Complexa is not ready:")
        for problem in proteina_problems:
            say("  ! " + problem)
    elif proteina:
        say("Proteina-Complexa is ready.")
    if placer and placer_problems:
        say("PLACER is not ready:")
        for problem in placer_problems:
            say("  ! " + problem)
    elif placer:
        say("PLACER is ready.")
    if rfd3 and rfd3_problems:
        say("RFdiffusion3 is not ready:")
        for problem in rfd3_problems:
            say("  ! " + problem)
    elif rfd3:
        say("RFdiffusion3 is ready.")
        if sys.platform == "darwin":
            # A Mac is a complete deployment of this engine and of nothing else
            # here but PLACER, so the missing card below is not its verdict.
            say("\nStart proteinCAD as usual: the `rfd3` runner is offered when this is "
                "installed.")
    if rfd3 and not (backbone or folding or esm3 or proteina or placer or rfaa) \
            and (sys.platform == "darwin" or rfd3_problems):
        return 1 if rfd3_problems else 0

    # PLACER is the one thing here that a machine with no card can genuinely
    # run, so a PLACER-only setup must not fail on the absence of one. Said
    # either way -- a card is still ten to fifty times faster -- but only
    # fatal for the stages that actually require it.
    if not after.get("cuda") and placer and not (backbone or folding or esm3 or proteina):
        say("\nNo GPU is visible. PLACER does not need one: it runs on the CPU at "
            "roughly a minute a model, and on Apple silicon it uses mps. Keep the "
            "sample count low and it is usable as it is.")
        return 1 if placer_problems else 0
    if not after.get("cuda"):
        say("\nNo GPU is visible. Set Runtime > Change runtime type > GPU, then run "
            "this cell again.")
        return 1
    # dgl and RFdiffusion's imports are checked for every run because the probe
    # is one script, but they are only a verdict on the engine that needs them.
    # An ESM3 install on a machine that has never had RFdiffusion is finished and
    # working, and reporting it as failed because dgl is absent would be wrong
    # about the only thing it was asked to do.
    if ((backbone and failed) or (folding and stage_two)
            or (esm3 and esm3_problems) or (proteina and proteina_problems)
            or (placer and placer_problems)):
        return 1
    say("\nStart the worker with --generator "
        + ("placer." if placer and not (backbone or esm3 or proteina) else
           "proteina." if proteina and not backbone else
           "esm3." if esm3 and not backbone else
           "rfdiffusion,esm3,proteina." if esm3 and proteina else
           "rfdiffusion,esm3." if esm3 else "rfdiffusion."))
    return 0


# ---------------------------------------------------------------- geometry
#
# Small and by hand, because this file has to stay importable on a machine where
# nothing has been installed yet -- the setup code above runs before numpy is
# guaranteed to be there, and the diagnostics have to work when it is not.


def centroid(points: list) -> tuple:
    n = len(points)
    return tuple(sum(p[i] for p in points) / n for i in range(3))


def jacobi(matrix: list, sweeps: int = 60) -> tuple:
    """Eigenvalues and eigenvectors of a small symmetric matrix.

    Cyclic Jacobi rotations: short enough to carry here, and exact enough for
    the 4x4 below. Returns (values, vectors), vectors[k] going with values[k].
    """
    n = len(matrix)
    a = [row[:] for row in matrix]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for _ in range(sweeps):
        if sum(a[i][j] ** 2 for i in range(n) for j in range(i + 1, n)) < 1e-22:
            break
        for p in range(n - 1):
            for q in range(p + 1, n):
                if abs(a[p][q]) < 1e-18:
                    continue
                theta = (a[q][q] - a[p][p]) / (2.0 * a[p][q])
                sign = 1.0 if theta >= 0 else -1.0
                t = sign / (abs(theta) + (theta * theta + 1.0) ** 0.5)
                c = 1.0 / (t * t + 1.0) ** 0.5
                s = t * c
                for k in range(n):                      # columns
                    akp, akq = a[k][p], a[k][q]
                    a[k][p], a[k][q] = c * akp - s * akq, s * akp + c * akq
                for k in range(n):                      # and rows
                    apk, aqk = a[p][k], a[q][k]
                    a[p][k], a[q][k] = c * apk - s * aqk, s * apk + c * aqk
                for k in range(n):
                    vkp, vkq = v[k][p], v[k][q]
                    v[k][p], v[k][q] = c * vkp - s * vkq, s * vkp + c * vkq
    return [a[i][i] for i in range(n)], [[v[i][k] for i in range(n)] for k in range(n)]


def superpose(mobile: list, fixed: list) -> tuple:
    """The rigid motion that best puts `mobile` onto `fixed`, and what is left.

    Returns (rotate, shift, rmsd), where `rotate` is a 3x3 matrix and a mobile
    point maps into the fixed frame as `rotate . point + shift`.

    Horn's quaternion method: the best rotation is the leading eigenvector of a
    4x4 built from the cross-covariance. A quaternion is a rotation by
    construction, so unlike a hand-rolled Kabsch this cannot quietly come back
    as a reflection when the points are nearly coplanar -- which a short binder,
    often a flat sheet or a single helix, very nearly is.
    """
    n = min(len(mobile), len(fixed))
    if n < 3:
        raise ValueError("at least three points are needed to superpose")
    cm, cf = centroid(mobile[:n]), centroid(fixed[:n])
    p = [[point[i] - cm[i] for i in range(3)] for point in mobile[:n]]
    q = [[point[i] - cf[i] for i in range(3)] for point in fixed[:n]]
    s = [[sum(p[k][i] * q[k][j] for k in range(n)) for j in range(3)] for i in range(3)]

    horn = [
        [s[0][0] + s[1][1] + s[2][2], s[1][2] - s[2][1], s[2][0] - s[0][2], s[0][1] - s[1][0]],
        [s[1][2] - s[2][1], s[0][0] - s[1][1] - s[2][2], s[0][1] + s[1][0], s[0][2] + s[2][0]],
        [s[2][0] - s[0][2], s[0][1] + s[1][0], -s[0][0] + s[1][1] - s[2][2], s[1][2] + s[2][1]],
        [s[0][1] - s[1][0], s[0][2] + s[2][0], s[1][2] + s[2][1], -s[0][0] - s[1][1] + s[2][2]],
    ]
    values, vectors = jacobi(horn)
    w, x, y, z = vectors[values.index(max(values))]
    rotate = [
        [w * w + x * x - y * y - z * z, 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), w * w - x * x + y * y - z * z, 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), w * w - x * x - y * y + z * z],
    ]
    shift = tuple(cf[i] - sum(rotate[i][j] * cm[j] for j in range(3)) for i in range(3))

    total = 0.0
    for point, target in zip(mobile[:n], fixed[:n]):
        moved = [sum(rotate[i][j] * point[j] for j in range(3)) + shift[i] for i in range(3)]
        total += sum((moved[i] - target[i]) ** 2 for i in range(3))
    return rotate, shift, (total / n) ** 0.5


def close_contacts(here: list, there: list, cutoff: float = 4.5) -> int:
    """Atom pairs within `cutoff` of each other, one atom from each side.

    Bucketed onto a grid of `cutoff`-sized cells rather than compared pair by
    pair: a crop is thousands of atoms against a binder of hundreds, and the
    naive loop is seconds of the job spent on arithmetic.
    """
    grid: dict = {}
    for point in there:
        grid.setdefault(tuple(int(point[i] // cutoff) for i in range(3)), []).append(point)
    limit, found = cutoff * cutoff, 0
    for point in here:
        bx, by, bz = (int(point[i] // cutoff) for i in range(3))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for other in grid.get((bx + dx, by + dy, bz + dz), ()):
                        if sum((point[i] - other[i]) ** 2 for i in range(3)) <= limit:
                            found += 1
    return found


# ---------------------------------------------------------------------- pdb

# The genetic code's own table, needed to write a designed sequence back onto
# the backbone it was designed for.
THREE_LETTER = {
    "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY",
    "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN",
    "P": "PRO", "Q": "GLN", "R": "ARG", "S": "SER", "T": "THR", "V": "VAL",
    "W": "TRP", "Y": "TYR",
}


def tie_sets(run: dict, chains: list, with_weights: bool = False):
    """Which chains have to agree, as a list of groups.

    `tiedGroups` is the general form -- several independent sets, which is what
    multi-state design produces -- and `tiedChains` is the one-group shorthand
    a ring uses. Both narrowed to the chains actually being designed, because a
    group naming a chain that is being held fixed would tie a designed position
    to one ProteinMPNN is not choosing.

    `with_weights` returns `(groups, weights)`, one weight per chain of each
    group in that group's order, defaulting to 1. A negative weight asks the
    sequence to avoid suiting that chain's conformation, which is what makes a
    multi-state job a switch rather than a compatibility job.
    """
    groups = run.get("tiedGroups")
    if groups:
        rows = run.get("tiedWeights") or []
        out, weights = [], []
        for position, group in enumerate(groups):
            row = rows[position] if position < len(rows) else []
            # Narrowed together, by index, so a chain dropped for not being
            # designed takes its weight with it. Dropping them separately is
            # how a weight ends up on the conformation next to the one it was
            # meant for, which changes the sequence and is invisible in it.
            pairs = [(c, row[i] if i < len(row) else 1.0)
                     for i, c in enumerate(group) if c in chains]
            if len(pairs) > 1:
                out.append([c for c, _ in pairs])
                weights.append([float(w) for _, w in pairs])
        return (out, weights) if with_weights else out
    narrowed = [c for c in (run.get("tiedChains") or []) if c in chains]
    # `tiedChains` is a ring: copies of one subunit, which carry no weights --
    # there is no second conformation among them to prefer.
    return (narrowed, [[1.0] * len(narrowed)] if narrowed else []) if with_weights else narrowed


def atom_lines(pdb_text: str):
    for line in pdb_text.splitlines():
        if line.startswith(("ATOM", "HETATM")) and len(line) >= 54:
            yield line


def coordinates(line: str) -> tuple:
    return float(line[30:38]), float(line[38:46]), float(line[46:54])


def with_coordinates(line: str, point) -> str:
    return f"{line[:30]}{point[0]:8.3f}{point[1]:8.3f}{point[2]:8.3f}{line[54:]}"


def residue_key(line: str) -> tuple:
    """Chain and residue number with its insertion code -- what identifies a
    residue in a file, as opposed to what identifies it in a contig."""
    return line[21], line[22:27].strip()


def heavy_atoms(lines) -> list:
    """Coordinates of everything that is not hydrogen. Contacts counted over
    hydrogens would depend on whether the file happens to have any, and an
    experimental structure usually does not while a prediction usually does."""
    return [coordinates(line) for line in lines
            if line[76:78].strip().upper() not in ("H", "D")
            and not line[12:16].strip().startswith("H")]


def stack_pdb(*groups) -> str:
    """Several sets of atom lines as one file, with the serials rewritten.

    Stage two returns the binder alone -- `place_prediction` hands back the
    chain it predicted, and the target it was designed against is in the job's
    input rather than in the design -- so anything that has to see both puts
    them back together here. The serials are renumbered because a file with two
    atoms numbered 1 is not one every parser will read, and PLACER's is one
    that will not.
    """
    out: list = []
    serial = 0
    for group in groups:
        lines = [line for line in group if line and len(line) >= 54]
        if not lines:
            continue
        for line in lines:
            serial += 1
            out.append(line[:6] + f"{serial:5d}" + line[11:])
        out.append("TER")
    return "\n".join(out) + "\nEND\n"


# HETATM records that are not what anybody means by a ligand. The viewer draws
# the same line (`Kind.LIGAND` excludes these), and it matters on this side
# because a structure's waters would otherwise be what a site score was
# offered to look at.
NOT_A_LIGAND = frozenset({
    "HOH", "DOD", "WAT", "SOL", "NA", "K", "LI", "RB", "CS", "MG", "CA", "SR",
    "BA", "MN", "FE", "FE2", "CO", "NI", "CU", "CU1", "ZN", "CD", "HG", "CL",
    "BR", "IOD", "F", "SO4", "PO4", "NO3", "ACT", "EDO", "GOL", "PEG", "DMS",
})


def ligand_residues(pdb_text: str, solvent: bool = False) -> list:
    """The ligands in a structure, biggest first.

    `solvent` includes the waters, ions and crystallisation additives. Off for
    anything that *offers* a ligand -- a menu of four haems and ninety waters
    is not a menu -- and on for anything that *checks* one, because scoring a
    sulfate's pose is unusual and not wrong, and a refusal that said the file
    has no SO4 when it does would be.

    `chain-name-number` ids, which is the spelling PLACER's ligand parser
    reads -- deliberately not the order its residue parser reads, which is
    upstream's choice and not a mistake here. Biggest first because when a file
    holds one obvious ligand and some buffer, the obvious one is what is being
    asked about.
    """
    found: dict = {}
    for line in atom_lines(pdb_text):
        if not line.startswith("HETATM"):
            continue
        name = line[17:20].strip().upper()
        if not name or (not solvent and name in NOT_A_LIGAND):
            continue
        chain, seq = residue_key(line)
        found[(chain, name, seq)] = found.get((chain, name, seq), 0) + 1
    out = [{"id": f"{chain}-{name}-{seq}", "name": name, "chain": chain,
            "seq": seq, "atoms": atoms}
           for (chain, name, seq), atoms in found.items()]
    out.sort(key=lambda entry: (-entry["atoms"], entry["id"]))
    return out


def ligand_matches(found: list, asked: str) -> list:
    """Which of a structure's ligands a name picks out.

    All three spellings upstream's parser takes: the bare name (`HEM`), a
    chain and number (`B-500`), or all three in their order (`B-HEM-500`).
    """
    parts = [part for part in str(asked or "").strip().upper().split("-") if part]
    out = []
    for entry in found:
        here = (entry["chain"].upper(), entry["name"].upper(), str(entry["seq"]).upper())
        if len(parts) == 1 and parts[0] == here[1]:
            out.append(entry)
        elif len(parts) == 2 and (parts[0], parts[1]) == (here[0], here[2]):
            out.append(entry)
        elif len(parts) == 3 and tuple(parts) == here:
            out.append(entry)
    return out


def site_absences(pdb_text: str, site: dict) -> list:
    """Why this site is not in this structure.

    `placer_site_problems` checks the spelling; this checks the file, and they
    are different questions -- `A-149` is a residue PLACER can read, and a
    structure that stops at residue 76 does not have one. Asked before a job is
    accepted because the alternative is a GPU minute followed by a KeyError
    from inside upstream's parser, which names a dictionary rather than the
    thing that was wrong.
    """
    found: list = []
    lines = list(atom_lines(pdb_text))
    if not lines:
        return found

    residue = str(site.get("targetRes") or "").strip()
    if residue:
        parts = residue.split("-")
        chain = parts[0]
        number = parts[1] if len(parts) > 1 else ""
        present = sorted({line[21] for line in lines})
        if chain not in present:
            found.append(f"this structure has no chain {chain}: it has "
                         f"{', '.join(present)}")
        elif number and not any(line[21] == chain and line[22:27].strip() == number
                                for line in lines):
            numbers = sorted(int(line[22:26]) for line in lines
                             if line[21] == chain and line[22:26].strip().isdigit())
            found.append(f"chain {chain} has no residue {number}"
                         + (f"; it runs {numbers[0]} to {numbers[-1]}" if numbers else ""))

    asked = [str(name).strip() for name in (site.get("predictLigand") or [])
             if str(name).strip()]
    if asked:
        # Everything, solvent included: see `ligand_residues`.
        everything = ligand_residues(pdb_text, solvent=True)
        for name in asked:
            if not ligand_matches(everything, name):
                have = ", ".join(entry["id"] for entry in everything[:8])
                found.append(f"this structure has no ligand {name}; it holds "
                             + (have or "no HETATM records at all, so there is no pose "
                                        "to score -- the `pocket` protocol scores the "
                                        "side chains and needs none"))
        if not found:
            # Present, but not something PLACER can judge. Here rather than only
            # in `placer_prepare` because this is the function the standalone
            # stage, the fold-time score and the worker all call, and the fold
            # job's inline score never reaches the other.
            residues = placer_residues(pdb_text)
            lone: list = []
            for name in asked:
                for entry in ligand_matches(everything, name):
                    key = (entry["chain"], entry["seq"], entry["name"])
                    if key in residues and len(residues[key]["atoms"]) == 1 and key not in lone:
                        lone.append(key)
            if lone:
                found.append(placer_lone_atom(residues, lone))
    return found


def alpha_carbons(lines) -> list:
    """The trace. A calcium ion is also an atom called CA, in the next column
    along, and a design holding one would otherwise be a residue longer than it
    is."""
    return [coordinates(line) for line in lines
            if line[12:16].strip() == "CA"
            and line[17:20].strip().upper() != "CA" and line[76:78].strip().upper() in ("", "C")]


def protein_chains(lines) -> list:
    """The chains that are protein: the ones a sequence can be designed for.

    Not the set of chain letters. A design that holds a ligand has a chain for
    it, and asking ProteinMPNN to design a chain with no residues in it is how a
    ligand design failed stage two with `no usable binder chain`.
    """
    counts: dict = {}
    for line in lines:
        if line.startswith("ATOM") and line[12:16].strip() == "CA":
            counts[line[21]] = counts.get(line[21], 0) + 1
    return sorted(chain for chain, count in counts.items() if count >= 3)


def marked_positions(lines) -> dict:
    """{chain: [residue numbers]} of the residues marked as given -- B of 1 --
    in chains that also have residues that are not."""
    given: dict = {}
    made: set = set()
    for line in lines:
        if not line.startswith("ATOM"):
            continue
        column = line[60:66].strip()
        if column and float(column) >= 0.5:
            given.setdefault(line[21], set()).add(int(line[22:26]))
        else:
            made.add(line[21])
    return {chain: sorted(numbers) for chain, numbers in given.items() if chain in made}


def position_table(lines, numbers: dict) -> dict:
    """Residue numbers as ProteinMPNN positions: one-based from the first
    residue of the chain, gaps counted, which is how its own parser lays a chain
    out."""
    first: dict = {}
    for line in lines:
        if line.startswith("ATOM") and line[12:16].strip() == "CA":
            seq = int(line[22:26])
            first[line[21]] = min(first.get(line[21], seq), seq)
    return {chain: [n - first[chain] + 1 for n in wanted]
            for chain, wanted in numbers.items() if chain in first and wanted}


def split_marked(pdb_text: str) -> tuple:
    """Atoms the model generated, and atoms it was handed.

    RFdiffusion marks its own work in the B-factor column: 1 for the motif it
    was given, 0 for everything it built. Reading that marker is the only
    reliable way to tell the two apart, because the chains cannot: RFdiffusion
    writes one output chain per contig block, keeping the original chain id, so
    a crop of five target fragments comes back as five target chains beside the
    binder. Counting chains and expecting one is how the target gets mistaken
    for more binder.

    A file with nothing marked is taken as generated throughout -- that is what
    a design already stripped of its target looks like.

    The unit is the chain, not the atom. A chain the model built any of is the
    design's own, and the residues in it that were handed over -- the two lobes
    either side of a linker, the motif a scaffold is grown around -- are part of
    that design, not a target set beside it. Only a chain that is marked all the
    way along is the target. Split by atom, a linker job's two lobes were taken
    for target and left behind, and what came back was the linker.
    """
    atoms = list(atom_lines(pdb_text))
    made = {line[21] for line in atoms if not _is_given(line)}
    generated = [line for line in atoms if line[21] in made]
    given = [line for line in atoms if line[21] not in made]
    return (generated, given) if generated else (given, [])


def _is_given(line: str) -> bool:
    column = line[60:66].strip()
    return bool(column) and float(column) >= 0.5


def ranges_of(chain: str, numbers) -> list:
    """`A1-74`, `A87-152`: residue numbers as the ranges a contig is written in."""
    ordered = sorted(set(numbers))
    out, start = [], 0
    while start < len(ordered):
        end = start
        while end + 1 < len(ordered) and ordered[end + 1] == ordered[end] + 1:
            end += 1
        out.append(f"{chain}{ordered[start]}-{ordered[end]}")
        start = end + 1
    return out


def held_ranges(chain: str, pairs) -> list:
    """[{"input": "A101-166", "output": "A87-152"}]: where each stretch of held
    residues came from and where it is in the design, for (output number,
    (input chain, input number)) pairs in order. A new stretch starts wherever
    either side jumps."""
    groups: list = []
    for number, (source, seq) in pairs:
        seq = int(seq)
        last = groups[-1][-1] if groups else None
        if last and last[1] + 1 == number and last[2] == source and last[3] + 1 == seq:
            groups[-1].append((chain, number, source, seq))
        else:
            groups.append([(chain, number, source, seq)])
    return [{"input": f"{g[0][2]}{g[0][3]}-{g[-1][3]}",
             "output": f"{chain}{g[0][1]}-{g[-1][1]}"} for g in groups]


def restyled(line: str, chain: str, number: int, given: bool) -> str:
    """An atom line under the chain and residue number it has in the design, with
    the marker that says whether the model was handed the residue (1) or built
    it (0). Everything else about the line -- atom, coordinates, element -- is
    left as it was."""
    padded = line.ljust(66)
    return (padded[:21] + chain + f"{number:4d}" + " " + padded[27:60]
            + f"{1.0 if given else 0.0:6.2f}" + padded[66:]).rstrip()


def contig_blocks(contigs: str):
    """A contig as RFdiffusion's own `ContigMap` reads it, or None if it is written
    in a form this does not read.

    Blocks are the whitespace-separated pieces; fragments are cut on `/`. A block
    that is fixed fragments and ends in `0` is a *receptor* chain, and so is a
    last block that is fixed all the way through (upstream appends the `0`). Any
    other block is *designed*: its fixed fragments and its generated lengths are
    one chain, in the order written. Upstream lays the designed blocks out first,
    in order, and the receptors after them, and that is the order of the chains
    in the file it writes.

    Fragments: ("fixed", chain, first, last), ("free", low, high), and ("break",)
    for the `0`. A single residue, `A5`, is not a form upstream's own expansion
    reads either, so it is not read here.
    """
    words = str(contigs or "").split()
    if not words:
        return None
    blocks = []
    for word in words:
        fragments = []
        for text in word.split("/"):
            fixed = re.fullmatch(r"([A-Za-z])(\d+)-(\d+)", text)
            free = re.fullmatch(r"(\d+)(?:-(\d+))?", text)
            if fixed:
                first, last = int(fixed.group(2)), int(fixed.group(3))
                if last < first:
                    return None
                fragments.append(("fixed", fixed.group(1), first, last))
            elif free:
                low = int(free.group(1))
                high = int(free.group(2)) if free.group(2) is not None else low
                if high < low:
                    return None
                fragments.append(("break",) if high == 0 else ("free", low, high))
            else:
                return None
        blocks.append(fragments)
    if all(fragment[0] == "fixed" for fragment in blocks[-1]):
        blocks[-1] = blocks[-1] + [("break",)]       # upstream: the receptor may come last
    out = []
    for fragments in blocks:
        receptor = (len(fragments) >= 2 and fragments[-1] == ("break",)
                    and all(fragment[0] == "fixed" for fragment in fragments[:-1]))
        out.append({"kind": "receptor" if receptor else "designed", "fragments": fragments})
    return out


def designed_sources(contigs: str) -> set:
    """The input chains whose residues sit inside a chain the model builds.

    Their residues are in the design already, so a target joined to the design
    for the next stage must not bring them a second time.
    """
    out: set = set()
    for block in contig_blocks(contigs) or []:
        built = any(fragment[0] == "free" for fragment in block["fragments"])
        if block["kind"] == "designed" and built:
            out.update(fragment[1] for fragment in block["fragments"] if fragment[0] == "fixed")
    return out


def chain_runs(pdb_text: str) -> list:
    """The chains of a file RFdiffusion wrote, in order, as lists of residues.

    It writes no TER between chains, so a chain is a run of one letter. Each
    residue is {"number", "name", "given", "lines"}; `given` is the B-factor
    marker, which is on every atom of a residue alike.
    """
    runs: list = []
    for line in atom_lines(pdb_text):
        if not runs or runs[-1]["chain"] != line[21]:
            runs.append({"chain": line[21], "residues": [], "_key": None})
        run = runs[-1]
        key = line[22:27]
        if key != run["_key"]:
            run["_key"] = key
            run["residues"].append({"number": int(line[22:26]), "name": line[17:20].strip(),
                                    "given": _is_given(line), "lines": []})
        run["residues"][-1]["lines"].append(line)
    for run in runs:
        del run["_key"]
    return runs


def designed_map(contigs: str, runs: list):
    """Which input residue each residue of a chain the model built came from.

    RFdiffusion renumbers a chain it builds from 1 and keeps the numbering only
    of a chain that is all fixed (`model_runners.py`: "Renumber this chain from
    1" against "maintain the chain and residue numbering"). So a held residue of
    a built chain is not found by looking its number up in the file that was
    sent: lobe two of `A1-74/12-12/A101-166` is A87 in the output and A101 in
    the input. The contig says where each came from. The held residues of a
    chain are the marked ones, in order, and the contig's fixed fragments in
    order are what they were; the lengths between them are then whatever they
    came out as, and each has to be one the contig allowed.

    Returns ({chain index in `runs`: [source (chain, number) or None per residue]},
    "") or (None, why). Chains with nothing built, or nothing held, are not in it.
    """
    blocks = contig_blocks(contigs)
    if blocks is None:
        return None, "the contig is not written in a form that can be read back"
    order = ([b for b in blocks if b["kind"] == "designed"]
             + [b for b in blocks if b["kind"] == "receptor"])
    if len(order) != len(runs):
        return None, (f"the design has {len(runs)} chain{'s' if len(runs) != 1 else ''} and "
                      f"the contig makes {len(order)}")
    found: dict = {}
    for index, (run, block) in enumerate(zip(runs, order)):
        residues = run["residues"]
        built = [r for r in residues if not r["given"]]
        held = [i for i, r in enumerate(residues) if r["given"]]
        fixed = [fragment for fragment in block["fragments"] if fragment[0] == "fixed"]
        if block["kind"] == "receptor" or not built or not held:
            continue
        if not any(fragment[0] == "free" for fragment in block["fragments"]):
            continue                       # all fixed: numbering was kept, nothing to map
        if run["chain"] != fixed[0][1]:
            # A chain with fixed residues in it takes their chain's letter. A
            # different one means these two are not the same chain, and mapping
            # one onto the other would put residues where they never were.
            return None, (f"chain {run['chain']} of the design is not the chain the contig's "
                          f"{fixed[0][1]} residues would be written as")
        sources = [(f[1], n) for f in fixed for n in range(f[2], f[3] + 1)]
        if len(sources) != len(held):
            return None, (f"chain {run['chain']} holds {len(held)} given residues and the "
                          f"contig names {len(sources)}; a residue whose sequence was masked "
                          "(inpaint_seq) is not marked as given, so it cannot be told from one "
                          "that was built")
        place = 0
        cursor = 0                         # next output position a fragment may start at
        slack = [0, 0]                     # what the free fragments since the last fixed one allow
        for fragment in block["fragments"]:
            if fragment[0] == "free":
                slack = [slack[0] + fragment[1], slack[1] + fragment[2]]
            elif fragment[0] == "fixed":
                size = fragment[3] - fragment[2] + 1
                start = held[place]
                if held[place:place + size] != list(range(start, start + size)):
                    return None, (f"chain {run['chain']}: {fragment[1]}{fragment[2]}-"
                                  f"{fragment[3]} is not one unbroken stretch in the design")
                if not slack[0] <= start - cursor <= slack[1]:
                    return None, (f"chain {run['chain']}: {start - cursor} residues were built "
                                  f"before {fragment[1]}{fragment[2]}, and the contig allows "
                                  f"{slack[0]}-{slack[1]}")
                place += size
                cursor = start + size
                slack = [0, 0]
        if not slack[0] <= len(residues) - cursor <= slack[1]:
            return None, (f"chain {run['chain']}: {len(residues) - cursor} residues were built "
                          f"after the last fixed fragment, and the contig allows "
                          f"{slack[0]}-{slack[1]}")
        mapped: list = [None] * len(residues)
        for position, source in zip(held, sources):
            mapped[position] = source
        found[index] = mapped
    return found, ""


def thread_sequence(lines, sequence: str) -> list:
    """Write a sequence onto a backbone, residue by residue in file order.

    RFdiffusion returns every residue as glycine because it never chose any.
    Putting the designed letters back means the result is a protein a viewer
    can colour by residue type and a person can read, rather than a poly-glycine
    trace with the sequence stranded in a metrics field.
    """
    order, seen = [], {}
    for line in lines:
        key = residue_key(line)
        if key not in seen:
            seen[key] = len(order)
            order.append(key)
    out = []
    for line in lines:
        index = seen[residue_key(line)]
        name = THREE_LETTER.get(sequence[index:index + 1].upper())
        out.append(f"{line[:17]}{name:>3}{line[20:]}" if name else line)
    return out


# --------------------------------------------------------------- generators


class Generator:
    name = "generator"

    def generate(self, spec: dict, job: dict) -> None:
        raise NotImplementedError


class EchoGenerator(Generator):
    """Connection test: hands the input back, one 'design' at a time."""

    name = "echo"

    def generate(self, spec, job):
        kind = (spec.get("kind") or "binder").lower()
        # Echoing a file back is not sequence design. Saying so beats handing
        # back something shaped like a result: a fold job carries its
        # coordinates under `complex`, so the old code read an absent
        # `target.pdb`, echoed an empty string, and the app stored nothing at
        # all as a finished design.
        if kind != "binder":
            job["error"] = (
                f"this worker is running the echo generator, which only proves the "
                f"connection works — it cannot run a {kind!r} job. Restart it with "
                "--generator rfdiffusion; in the notebook that is the "
                "'Restart the worker with the models' cell.")
            return

        count = int(spec.get("run", {}).get("numDesigns", 1) or 1)
        pdb = spec.get("target", {}).get("pdb", "")
        if not any(atom_lines(pdb)):
            job["error"] = "the job carried no coordinates for the echo to hand back"
            return
        for index in range(count):
            if job["cancel"]:
                return
            time.sleep(1.0)
            job["designs"].append({
                "name": f"echo_{index + 1:02d}",
                "pdb": pdb,
                "metrics": {"note": "echo of the target, not a design"},
            })
            job["progress"] = len(job["designs"])


# ------------------------------------------- everything RFdiffusion can do
#
# RFdiffusion is one script with about sixty configuration keys, and every
# protocol in its README -- binder design, motif scaffolding, symmetric
# oligomers, partial diffusion, fold conditioning -- is that same script with
# different keys set. So offering "all of it" means offering the keys, not
# writing five pipelines.
#
# Three places have to agree about every key: the panel that offers it, the
# validator that accepts it, and the command line that passes it on. Those are
# in two languages, so the table is written once here, served to the browser
# over /api/design/options, and read back by the command builder below. Adding a
# capability is one entry, and the panel grows a control for it untouched.
#
#     key     what it is called in spec["run"] -- camelCase, like the rest
#     flags   the Hydra override(s) it becomes; two where one idea is two keys
#     type    how to read the value, and which control the panel draws
#     group   which part of the panel it belongs in
#     modes   the protocols it is offered for; absent means all of them
#
# `model.*` from base.yaml is deliberately absent: those are the network's own
# dimensions and the sampler overwrites them from whichever checkpoint it loads
# (`self._conf[cat][key] = self.ckpt["config_dict"][cat][key]`), so setting them
# changes nothing and reads as if it should. `contig_settings.*` is scratch the
# contig parser fills in. Everything else a person can meaningfully set is here.

def _option(key, flags, type="float", group="sampling", label=None, help="", **extra):
    return {
        "key": key,
        "flags": (flags,) if isinstance(flags, str) else tuple(flags),
        "type": type, "group": group, "label": label or key, "help": help,
        **extra,
    }


# The potentials RFdiffusion actually implements, with the arguments each takes
# from its own constructor. Offered as examples rather than as a form: the
# string form is what the README uses, what every paper's methods section
# quotes, and what a user will paste in.
POTENTIAL_EXAMPLES = (
    "type:monomer_ROG,weight:1,min_dist:15",
    "type:binder_ROG,weight:1,min_dist:15",
    "type:dimer_ROG,weight:1,min_dist:15",
    "type:binder_ncontacts,weight:1,r_0:8,d_0:4",
    "type:interface_ncontacts,weight:1,r_0:8,d_0:6",
    "type:monomer_contacts,weight:1,r_0:8,d_0:2",
    "type:olig_contacts,weight_intra:1,weight_inter:0.1",
    "type:substrate_contacts,weight:1,r_0:8,d_0:2,s:1",
    # Ours, not upstream's: installed into the image by
    # deploy/aws/worker/patches/rfdiffusion-group-potentials.patch, so a
    # deployment on an older image will not have them.
    "type:group_distance,weight:1,group_a:1-75,group_b:76-148,target:30",
    ("type:group_rotation,weight:1,group_a:1-75,group_b:76-148,target:40,"
     "origin_x:0,origin_y:0,origin_z:0,axis_x:0,axis_y:0,axis_z:1"),
)

RFDIFFUSION_GROUPS = (
    {"id": "motif", "label": "Motif and sequence",
     "help": "Which parts of the input are held fixed, and which of them keep "
             "their sequence as well as their shape."},
    {"id": "sampling", "label": "Sampling",
     "help": "How the reverse diffusion is run. Time is almost exactly "
             "proportional to the step count."},
    {"id": "model", "label": "Model",
     "help": "Which checkpoint runs, and how the input is presented to it."},
    {"id": "symmetry", "label": "Symmetry",
     "help": "Sample a symmetric assembly. The contig length must divide by the "
             "number of chains the symmetry has."},
    {"id": "potentials", "label": "Guiding potentials",
     "help": "Extra forces applied during denoising -- compactness, contact "
             "counts, staying on a substrate."},
    {"id": "scaffold", "label": "Fold conditioning",
     "help": "Condition on a secondary-structure and adjacency description "
             "rather than on coordinates. Needs scaffold files made in advance "
             "by RFdiffusion's own helpers/make_secstruc_adj.py."},
)

RFDIFFUSION_OPTIONS = (
    # ---------------------------------------------------- motif and sequence
    _option("inpaintSeq", "contigmap.inpaint_seq", "list", "motif", "inpaint seq",
            "Motif residues to keep the shape of but not the identity of, so "
            "ProteinMPNN is free to choose them: A1-10/A12.",
            placeholder="A1-10/A12"),
    _option("inpaintStr", "contigmap.inpaint_str", "list", "motif", "inpaint str",
            "Motif residues whose sequence is kept but whose structure is "
            "rebuilt.", placeholder="A1-10"),
    _option("provideSeq", "contigmap.provide_seq", "list", "motif", "provide seq",
            "Residue ranges whose sequence is given to the model. Partial "
            "diffusion only -- RFdiffusion asserts on that.",
            placeholder="1-100", modes=("partial",)),
    _option("length", "contigmap.length", "text", "motif", "total length",
            "Pin the total length of the design, when the contig leaves it "
            "free: 80-100.", placeholder="80-100"),

    # -------------------------------------------------------------- sampling
    _option("steps", "diffuser.T", "int", "sampling", "steps",
            "Diffusion steps. The model was trained at 50; fewer is "
            "proportionally faster and proportionally rougher.",
            min=2, max=200, step=5, common=True),
    _option("partialT", "diffuser.partial_T", "int", "sampling", "partial",
            "Partial diffusion: noise the input only this far and denoise back, "
            "giving variations on a structure you already have. Must not exceed "
            "steps, and the contig must have no length ranges in it.",
            min=1, max=200, step=1, modes=("partial",)),
    _option("finalStep", "inference.final_step", "int", "sampling", "final step",
            "Stop the reverse process early. 1 runs it to the end.",
            min=1, max=200, step=1),
    _option("noiseScale", ("denoiser.noise_scale_ca", "denoiser.noise_scale_frame"),
            "float", "sampling", "variety",
            "How much randomness is left in during denoising. 0 is the binder "
            "protocol's recommendation and gives the best hit rate, at the cost "
            "of a batch that looks like one idea; raise it to explore.",
            min=0, max=2, step=0.1, common=True),
    _option("finalNoiseScale",
            ("denoiser.final_noise_scale_ca", "denoiser.final_noise_scale_frame"),
            "float", "sampling", "final variety",
            "Where the noise scale ends up, when the schedule below is not "
            "constant.", min=0, max=2, step=0.1),
    _option("noiseSchedule",
            ("denoiser.ca_noise_schedule_type", "denoiser.frame_noise_schedule_type"),
            "choice", "sampling", "noise schedule",
            "How the noise scale travels from its start to its final value.",
            choices=("constant", "linear")),
    _option("deterministic", "inference.deterministic", "bool", "sampling",
            "reproducible",
            "Seed every design from its own index, so the same job run twice "
            "gives the same backbones. RFdiffusion has no seed key of its own: "
            "this is the whole of what it offers."),
    _option("designStartNum", "inference.design_startnum", "int", "sampling",
            "start number",
            "Number the designs from here. With 'reproducible' on this is the "
            "seed, so it is how you get a different reproducible batch.",
            min=0, step=1),

    # ----------------------------------------------------------------- model
    _option("checkpoint", "inference.ckpt_override_path", "choice", "model",
            "checkpoint",
            "Override the checkpoint RFdiffusion would have chosen. "
            "ActiveSite is the one for small motifs of a few residues; "
            "Complex_beta gives more diverse binder topologies.",
            choices=(), resolve="model"),
    _option("recenter", "inference.recenter", "bool", "model", "recenter",
            "Centre the input on the motif before diffusing."),
    _option("radius", "inference.radius", "float", "model", "radius",
            "Neighbour radius used when only neighbours are modelled.",
            min=1, max=50, step=1),
    _option("modelOnlyNeighbors", "inference.model_only_neighbors", "bool", "model",
            "neighbours only",
            "For a large symmetric assembly, model only the neighbouring "
            "subunits. Much less memory; an approximation."),
    _option("alignMotif", "inference.align_motif", "bool", "model", "align motif",
            "Put the motif back on its input coordinates in the output file. "
            "Off means the design comes back in the model's own frame."),
    _option("writeTrajectory", "inference.write_trajectory", "bool", "model",
            "write trajectory",
            "Write the denoising trajectory to traj/. Only useful on the GPU "
            "machine -- proteinCAD never reads it."),
    _option("emptyCachePerDesign", "inference.empty_cache_per_design", "bool",
            "model", "free VRAM each design",
            "Empty the CUDA cache between designs. Slower, and the thing to "
            "turn on when a long batch runs out of GPU memory partway."),
    _option("sidechainInput", "preprocess.sidechain_input", "bool", "model",
            "sidechain input",
            "Show the model the motif's side chains, not just its backbone."),

    # -------------------------------------------------------------- symmetry
    _option("symmetry", "inference.symmetry", "text", "symmetry", "symmetry",
            "c2..cN for cyclic, d2..dN for dihedral, or tetrahedral, "
            "octahedral, icosahedral. The contig length must divide by the "
            "number of chains.", placeholder="c4", modes=("symmetry",)),
    _option("symmetricSelfCond", "inference.symmetric_self_cond", "bool",
            "symmetry", "symmetric self-conditioning",
            "Symmetrise the self-conditioning input as well as the structure.",
            modes=("symmetry",)),
    _option("cyclic", "inference.cyclic", "bool", "symmetry", "cyclise",
            "Close the chain into a cycle -- a head-to-tail peptide macrocycle.",
            ),
    _option("cycChains", "inference.cyc_chains", "text", "symmetry",
            "cyclic chains",
            "Which chains to cyclise, as lowercase letters run together: abc.",
            placeholder="a"),

    # ------------------------------------------------------------ potentials
    _option("guidingPotentials", "potentials.guiding_potentials", "qlist",
            "potentials", "potentials",
            "One per line. The forms RFdiffusion implements are listed below; "
            "every number in them is optional and falls back to the default in "
            "its constructor.", examples=POTENTIAL_EXAMPLES, multiline=True),
    _option("guideScale", "potentials.guide_scale", "float", "potentials",
            "guide scale", "How hard the potentials pull.",
            min=0, max=50, step=1),
    _option("guideDecay", "potentials.guide_decay", "choice", "potentials",
            "guide decay",
            "How the pull fades as the structure settles.",
            choices=("constant", "linear", "quadratic", "cubic")),
    _option("oligIntraAll", "potentials.olig_intra_all", "bool", "potentials",
            "contacts within chains",
            "Apply the oligomer contact potential inside every chain.",
            modes=("symmetry",)),
    _option("oligInterAll", "potentials.olig_inter_all", "bool", "potentials",
            "contacts between chains",
            "Apply it between every pair of chains.", modes=("symmetry",)),
    _option("oligCustomContact", "potentials.olig_custom_contact", "text",
            "potentials", "custom contacts",
            "Per-chain contact string, attractive or repulsive: A:B,A:r:C.",
            placeholder="A:B,A:r:C", modes=("symmetry",)),
    _option("substrate", "potentials.substrate", "text", "potentials", "substrate",
            "Residue name of a ligand in the input to keep contact with. The "
            "ligand has to be in the file -- tick 'include ligands' above.",
            placeholder="LLK"),

    # ------------------------------------------------------ fold conditioning
    _option("scaffoldGuided", "scaffoldguided.scaffoldguided", "bool", "scaffold",
            "fold conditioned",
            "Condition on secondary structure and adjacency instead of "
            "coordinates.", modes=("scaffold",)),
    _option("targetPdb", "scaffoldguided.target_pdb", "bool", "scaffold",
            "use the target",
            "Fold-condition against the target as well as the scaffold.",
            modes=("scaffold",)),
    _option("scaffoldDir", "scaffoldguided.scaffold_dir", "text", "scaffold",
            "scaffold dir",
            "Directory of _ss.pt and _adj.pt scaffold files, on the GPU "
            "machine.", placeholder="/content/scaffolds", modes=("scaffold",)),
    _option("scaffoldList", "scaffoldguided.scaffold_list", "text", "scaffold",
            "scaffold list",
            "A file naming which scaffolds in that directory to use.",
            modes=("scaffold",)),
    _option("targetSs", "scaffoldguided.target_ss", "text", "scaffold",
            "target ss", "The target's _ss.pt file.", modes=("scaffold",)),
    _option("targetAdj", "scaffoldguided.target_adj", "text", "scaffold",
            "target adj", "The target's _adj.pt file.", modes=("scaffold",)),
    _option("maskLoops", "scaffoldguided.mask_loops", "bool", "scaffold",
            "mask loops",
            "Hide the scaffold's loop lengths so they can change. Off keeps "
            "them exactly.", modes=("scaffold",)),
    _option("systematic", "scaffoldguided.systematic", "bool", "scaffold",
            "systematic",
            "Walk the scaffold list in order instead of sampling from it.",
            modes=("scaffold",)),
    _option("ssMask", "scaffoldguided.ss_mask", "int", "scaffold", "ss mask",
            "Blank this many residues at each end of every secondary-structure "
            "element.", min=0, max=20, step=1, modes=("scaffold",)),
    _option("sampledInsertion", "scaffoldguided.sampled_insertion", "text",
            "scaffold", "insertion", "Residues to insert into loops: 0-5.",
            placeholder="0-5", modes=("scaffold",)),
    _option("sampledN", "scaffoldguided.sampled_N", "text", "scaffold",
            "extra N", "Residues to add at the N terminus: 0-5.",
            placeholder="0-5", modes=("scaffold",)),
    _option("sampledC", "scaffoldguided.sampled_C", "text", "scaffold",
            "extra C", "Residues to add at the C terminus: 0-5.",
            placeholder="0-5", modes=("scaffold",)),
    _option("contigCrop", "scaffoldguided.contig_crop", "text", "scaffold",
            "contig crop", "Crop the target to these residues before "
            "conditioning on it.", placeholder="A1-100", modes=("scaffold",)),
)

OPTIONS_BY_KEY = {option["key"]: option for option in RFDIFFUSION_OPTIONS}

# The protocols, as the README names them. A mode is not a code path -- it is a
# set of defaults, a statement about what the job needs from the scene, and a
# filter on which of the options above are worth showing. The run itself is the
# same script every time.
RFDIFFUSION_MODES = (
    {"id": "binder", "label": "Binder",
     "help": "Build a new chain against the residues you picked. The default, "
             "and the only one that uses hotspots.",
     "target": "required", "hotspots": "required", "contigs": "binder",
     "models": ("rfdiffusion",),
     "groups": ("sampling", "model", "potentials", "motif"),
     "defaults": {"noiseScale": 0}},
    {"id": "motif", "label": "Motif scaffolding",
     "help": "Keep the picked residues exactly as they are and build a new "
             "protein around them. No hotspots: the motif is the point, not a "
             "surface to bind.",
     "target": "required", "hotspots": "ignored", "contigs": "motif",
     "models": ("rfdiffusion",),
     "groups": ("motif", "sampling", "model", "potentials"),
     "defaults": {}},
    {"id": "monomer", "label": "Unconditional",
     "help": "No target at all. Sample a protein of the given length from "
             "nothing, which is the honest way to see what the model does.",
     "target": "none", "hotspots": "ignored", "contigs": "length",
     "models": ("rfdiffusion",),
     "groups": ("sampling", "model", "potentials"),
     "defaults": {"guidingPotentials": ["type:monomer_ROG,weight:1,min_dist:15"],
                  "guideScale": 2, "guideDecay": "quadratic"}},
    {"id": "symmetry", "label": "Symmetric oligomer",
     "help": "Sample a symmetric assembly. The length below is the whole "
             "assembly and has to divide by the number of chains.",
     "target": "none", "hotspots": "ignored", "contigs": "length",
     "models": ("rfdiffusion",),
     "groups": ("symmetry", "potentials", "sampling", "model"),
     "defaults": {"symmetry": "c4",
                  "guidingPotentials": ["type:olig_contacts,weight_intra:1,weight_inter:0.1"],
                  "guideScale": 2, "guideDecay": "quadratic",
                  "oligIntraAll": True, "oligInterAll": True}},
    {"id": "partial", "label": "Partial diffusion",
     "help": "Variations on a structure you already have: load a design back "
             "in, pick it, and it is noised partway and denoised again. The "
             "contig is fixed-length by definition, so the length range is "
             "ignored.",
     "target": "required", "hotspots": "ignored", "contigs": "keep",
     "models": ("rfdiffusion",),
     "groups": ("sampling", "motif", "model", "potentials"),
     "defaults": {"partialT": 20}},
    {"id": "scaffold", "label": "Fold conditioned",
     "help": "Condition on a fold described as secondary structure and "
             "adjacency rather than on coordinates. Needs scaffold files made "
             "in advance on the GPU machine by RFdiffusion's "
             "helper_scripts/make_secstruc_adj.py.",
     "target": "optional", "hotspots": "optional", "contigs": "manual",
     "models": ("rfdiffusion",),
     "groups": ("scaffold", "sampling", "model", "potentials"),
     "defaults": {"scaffoldGuided": True, "targetPdb": True, "maskLoops": False}},
)

MODES_BY_ID = {mode["id"]: mode for mode in RFDIFFUSION_MODES}
DEFAULT_MODE = RFDIFFUSION_MODES[0]["id"]

# Ours, not the user's: every one of these is derived from the job or from where
# the worker keeps its files, and letting a free-form override reach them turns
# a typo into a run against the wrong molecule in the wrong directory.
OWNED_FLAGS = (
    "inference.output_prefix", "inference.input_pdb",
    "inference.model_directory_path", "inference.num_designs",
    "contigmap.contigs", "ppi.hotspot_res", "inference.trb_save_ckpt_path",
    "scaffoldguided.target_path",
    # Ours because it is derived from the job's scratch directory, and because
    # pointing it anywhere else puts Hydra's logs on a read-only filesystem.
    "hydra.run.dir",
    # Same reason, for the schedule cache RFdiffusion writes beside its source.
    "inference.schedule_directory_path",
)


def mode_spec(name) -> dict:
    return MODES_BY_ID.get(str(name or DEFAULT_MODE), MODES_BY_ID[DEFAULT_MODE])


def available_checkpoints(models_dir=None) -> list:
    """Every checkpoint that could be chosen, present or not.

    Offered whether or not it is downloaded: the worker fetches a missing one
    when a job asks for it, and a menu that hid them would make a capability
    look absent when it is thirty seconds away.

    `present` is only reported when there is a models directory to look in. The
    app's own server has none -- the weights are on the GPU machine -- and a
    flag that says False because nobody looked is worse than no flag.
    """
    names = sorted(WEIGHTS)
    if not models_dir:
        return [{"name": name} for name in names]
    path = Path(models_dir)
    here = {p.name for p in path.glob("*.pt")} if path.is_dir() else set()
    return [{"name": name, "present": name in here} for name in names]


def _plain(entry: dict) -> dict:
    """A table row with its tuples as lists, ready for JSON."""
    return {key: (list(value) if isinstance(value, tuple) else value)
            for key, value in entry.items()}


def describe_options(models_dir=None) -> dict:
    """The catalogue, as the browser gets it."""
    options = []
    for option in RFDIFFUSION_OPTIONS:
        copy = {k: (list(v) if isinstance(v, tuple) else v) for k, v in option.items()}
        if copy["key"] == "checkpoint":
            copy["choices"] = [entry["name"] for entry in available_checkpoints(models_dir)]
        options.append(copy)
    return {
        "modes": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in mode.items()}
                  for mode in RFDIFFUSION_MODES],
        # What the panel's download buttons are, and what stage two needs. Here
        # rather than in JavaScript for the same reason as everything else in
        # this table: one definition, read by the panel and by the worker.
        "models": [dict(model) for model in MODELS],
        "fold_models": list(FOLD_MODELS),
        "groups": [dict(group) for group in RFDIFFUSION_GROUPS],
        "options": options,
        "checkpoints": available_checkpoints(models_dir),
        "potentials": list(POTENTIAL_EXAMPLES),
        "owned": list(OWNED_FLAGS),
        # Stage one has two engines, and they share nothing: different
        # protocols, different settings, different idea of what an input is. So
        # each carries its own catalogue here rather than the two being merged
        # into one list the panel would have to filter.
        #
        # RFdiffusion's also stays at the top level, unprefixed, because that is
        # where every copy of the panel written before there was a second engine
        # looks for it -- and the viewer is a folder of files somebody may be
        # serving a cached copy of.
        "default_engine": DEFAULT_ENGINE,
        "engines": [
            dict(_plain(ENGINES_BY_ID["rfdiffusion"]),
                 modes=[_plain(mode) for mode in RFDIFFUSION_MODES],
                 groups=[dict(group) for group in RFDIFFUSION_GROUPS],
                 options=options,
                 potentials=list(POTENTIAL_EXAMPLES),
                 checkpoints=available_checkpoints(models_dir)),
            dict(_plain(ENGINES_BY_ID["esm3"]), **esm3_describe_options(models_dir)),
            dict(_plain(ENGINES_BY_ID["proteina"]),
                 **proteina_describe_options(models_dir)),
            dict(_plain(ENGINES_BY_ID["rfdiffusion_aa"]),
                 **rfaa_describe_options(models_dir)),
            dict(_plain(ENGINES_BY_ID["rfdiffusion3"]),
                 **rfd3_describe_options(models_dir)),
        ],
    }


def _as_list(value) -> list:
    """A list, however it was written. The panel sends one string per line and
    a hand-written spec sends a list; both mean the same thing."""
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = re.split(r"[,\n]", str(value))
    return [str(item).strip() for item in items if str(item).strip()]


def _render_option(option: dict, value, models_dir=None) -> list:
    kind = option["type"]
    if kind == "bool":
        text = "True" if value else "False"
    elif kind == "int":
        text = str(int(value))
    elif kind == "float":
        number = float(value)
        # 1 and 1.0 are the same number and different strings. Hydra takes
        # either; the command line is shown to the user, so prefer the short one.
        text = str(int(number)) if number == int(number) else str(number)
    elif kind in ("list", "qlist"):
        items = _as_list(value)
        if not items:
            return []
        text = "[" + ",".join(f'"{i}"' if kind == "qlist" else i for i in items) + "]"
    else:
        text = str(value).strip()
        if not text:
            return []
        if option.get("resolve") == "model" and models_dir is not None:
            text = str(Path(models_dir) / Path(text).name)
        text = _hydra_quoted(text)
    return [f"{flag}={text}" for flag in option["flags"]]


# Hydra parses its own overrides with a grammar before the value ever reaches
# RFdiffusion, and that grammar reserves a good deal of punctuation. A custom
# contact string is the one setting here that naturally contains it --
# `A!C,B!D` means "keep A away from C" -- and unquoted it does not fail as a
# bad value, it fails in the lexer with `LexerNoViableAltException` and the run
# dies before a model is loaded. The GPU minute is spent either way.
_HYDRA_SPECIAL = set("!,=:[]{}()'\"\\ $&|<>^*?~;")


def _hydra_quoted(text: str) -> str:
    """A text override Hydra's own parser will accept."""
    if not text or not (_HYDRA_SPECIAL & set(text)):
        return text
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text  # already quoted by hand; leave it exactly as written
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def hydra_overrides(run: dict, models_dir=None) -> list:
    """The catalogue settings in this job, as run_inference.py arguments.

    Only keys that are present are passed. Absence means "leave RFdiffusion's
    own default alone", which is the only way a table like this can stay honest
    about a config file it does not own.
    """
    out: list = []
    for option in RFDIFFUSION_OPTIONS:
        if option["key"] not in run:
            continue
        value = run[option["key"]]
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        out += _render_option(option, value, models_dir)
    for extra in _as_list(run.get("extra") or []):
        out.append(extra)
    return out


# What RFdiffusion costs, close enough to decide whether a job can finish.
#
# Measured on the EC2 worker, 2026-10-17: a 720-residue C10 job reached its
# 142nd denoising step 3522 seconds after the model finished loading, which is
# 24.8 s/step, and loading itself took about 100. The dominant term is the
# attention over the full assembly, which is quadratic in total length -- note
# that symmetry does not reduce this, because RFdiffusion denoises every copy
# every step, so a C10 ring of 72-residue subunits costs exactly what a
# 720-residue monomer costs. One calibration point cannot separate the linear
# and constant terms, so a small floor stands in for both; it only matters for
# short designs, where nothing is near the limit anyway.
#
# This is an order-of-magnitude guard, not a promise. A slower machine can blow
# through it -- job 5 of that same campaign ran twelve times slower than this
# predicts -- which is why `wait_for` also reports the rate it actually sees.
LOAD_SECONDS = 100
STEP_FLOOR = 1.0
STEP_QUADRATIC = 23.8 / (720.0 ** 2)
DEFAULT_STEPS = 50

# The same ceiling `validate_spec` enforces, so a suggestion made here is never
# one the very next call refuses.
SENSIBLE_RESIDUES = 1000


def seconds_per_step(residues: int) -> float:
    """How long one denoising step takes on an assembly this big."""
    return STEP_FLOOR + STEP_QUADRATIC * float(max(0, residues)) ** 2


def estimate_seconds(residues: int, designs: int = 1, steps: int = DEFAULT_STEPS) -> int:
    """Roughly how long an RFdiffusion job of this shape will take."""
    designs = max(1, int(designs or 1))
    steps = max(1, int(steps or DEFAULT_STEPS))
    return int(LOAD_SECONDS + designs * steps * seconds_per_step(residues))


def designs_that_fit(residues: int, limit: int, steps: int = DEFAULT_STEPS) -> int:
    """How many designs of this size finish inside `limit` seconds."""
    steps = max(1, int(steps or DEFAULT_STEPS))
    room = float(limit) - LOAD_SECONDS
    each = steps * seconds_per_step(residues)
    return max(0, int(room // each)) if each > 0 else 0


def residues_that_fit(limit: int, designs: int = 1, steps: int = DEFAULT_STEPS,
                      multiple: int = 1) -> int:
    """The largest assembly that finishes inside `limit`, rounded to `multiple`.

    Rounded down to a whole number of copies, because a symmetric contig that
    does not divide by them is refused before it ever reaches a GPU, and capped
    at the length the validator refuses anyway -- a suggestion the next call
    would reject is worse than no suggestion.
    """
    designs, steps = max(1, int(designs or 1)), max(1, int(steps or DEFAULT_STEPS))
    multiple = max(1, int(multiple or 1))
    room = (float(limit) - LOAD_SECONDS) / (designs * steps) - STEP_FLOOR
    if room <= 0:
        return 0
    fits = min(math.sqrt(room / STEP_QUADRATIC), float(SENSIBLE_RESIDUES))
    return int(fits // multiple) * multiple


def minutes(seconds) -> str:
    """Seconds as whole minutes, for a sentence rather than a field."""
    return f"{int(round(float(seconds) / 60.0))} minutes"


def identical_subunits(sequences) -> bool:
    """Does every chain of every design carry the same sequence?

    Which is what tying the chains asks ProteinMPNN for, and what makes one
    fold stand for all of them. Read off the result rather than off the
    request, because the tie is what the designed sequences show, not what the
    settings hoped for.
    """
    for parts, _ in sequences or []:
        if len(parts) < 2 or len(set(parts)) != 1:
            return False
    return bool(sequences)


def _table_problems(run: dict, by_key: dict, lenient=()) -> list:
    """The checks a table of `_option` rows can make on its own.

    Shared by the two Hydra engines -- RFdiffusion and RFdiffusionAA -- because
    their tables are the same shape, and "is this a number, is it in range" is
    not a question that benefits from two answers. What is deliberately NOT
    here is anything about a particular key: those stay with their own engine,
    where the reason for them can be written down beside them.

    `lenient` names the choice settings whose menu is filled in at run time
    rather than in the table, so an empty `choices` there means "anything"
    rather than "nothing".
    """
    problems = []
    for key, value in (run or {}).items():
        option = by_key.get(key)
        if option is None or value is None or value == "":
            continue
        kind = option["type"]
        if kind in ("int", "float"):
            try:
                number = float(value)
            except (TypeError, ValueError):
                problems.append(f"{option['label']}: '{value}' is not a number")
                continue
            low, high = option.get("min"), option.get("max")
            if low is not None and number < low:
                problems.append(f"{option['label']} cannot be below {low}")
            if high is not None and number > high:
                problems.append(f"{option['label']} cannot be above {high}")
        elif kind == "choice" and option.get("choices") and str(value) not in option["choices"]:
            if key not in lenient:
                problems.append(f"{option['label']}: '{value}' is not one of "
                                f"{', '.join(option['choices']) or 'the known values'}")
        elif kind in ("text", "list") and "\n" in str(value):
            # A line break would split one override into two arguments, the
            # second of which is not an override at all. Only the settings read
            # as a list may carry them.
            problems.append(f"{option['label']} cannot contain a line break")
    return problems


# The two potentials this build adds to RFdiffusion, with the arguments each
# one needs. They live in the model image, installed by
# deploy/aws/worker/patches/rfdiffusion-group-potentials.patch, so a deployment
# on an older image rejects them with RFdiffusion's own "not one of the
# implemented potentials" -- see that patch's README.
GROUP_POTENTIALS = {
    "group_distance": ("group_a", "group_b", "target"),
    "group_rotation": ("group_a", "group_b", "target",
                       "origin_x", "origin_y", "origin_z"),
}


def _residues_parse(spec: str) -> bool:
    """Whether `1-75` or `1-75,90` names residues. The patch's own rule."""
    pieces = [piece.strip() for piece in str(spec).split(",")]
    if not any(pieces):
        return False
    for piece in pieces:
        if not piece:
            return False
        try:
            if "-" in piece[1:]:
                low, high = piece.split("-", 1)
                if int(low) > int(high):
                    return False
            else:
                int(piece)
        except ValueError:
            return False
    return True


def _group_potential_problems(given) -> list:
    """Everything wrong with a `group_distance` or `group_rotation` string.

    Refused here because the alternative is a GPU run that loads the model,
    starts sampling and dies in a constructor -- the same reason
    `olig_contacts` is checked for its contact lists. A potential that names a
    residue range the parser cannot read is forty seconds and a card.
    """
    problems = []
    for entry in _as_list(given or []):
        fields = {}
        for part in str(entry).split(","):
            if ":" not in part:
                continue
            key, value = part.split(":", 1)
            fields[key.strip()] = value.strip()
        kind = fields.get("type")
        if kind not in GROUP_POTENTIALS:
            continue
        missing = [key for key in GROUP_POTENTIALS[kind] if key not in fields]
        if missing:
            problems.append(
                f"a {kind} potential needs {', '.join(missing)} and does not have "
                + ("them" if len(missing) > 1 else "it")
                + (". `origin` is the hinge and there is no sensible default: "
                   "the centroid of the two groups lies on the line between them, "
                   "which makes the angle 180 degrees always and the gradient zero "
                   "always. `normal_modes` returns the pivoting residues as `hinges`; "
                   "their centroid is the origin to pass"
                   if kind == "group_rotation" and any(m.startswith("origin") for m in missing)
                   else ""))
        for key in ("group_a", "group_b"):
            if key in fields and not _residues_parse(fields[key]):
                problems.append(
                    f"{kind}'s {key} is {fields[key]!r}, which does not name residues. "
                    "It is one-based and inclusive, like `1-75` or `1-75,90,100-110`")
        for key, value in fields.items():
            if key in ("type", "group_a", "group_b"):
                continue
            try:
                float(value)
            except ValueError:
                problems.append(f"{kind}'s {key} is {value!r}, which is not a number")
        # Only when an axis was actually named: absent, the potential's own
        # default of (0, 0, 1) applies, and complaining about that would refuse
        # the plainest spelling of a perfectly good job.
        if kind == "group_rotation" and any(
                key in fields for key in ("axis_x", "axis_y", "axis_z")):
            axes = []
            for key in ("axis_x", "axis_y", "axis_z"):
                try:
                    axes.append(float(fields.get(key, 0.0)))
                except ValueError:
                    axes = []
                    break
            if axes and not any(axes):
                problems.append(
                    "group_rotation has an axis of zero length, so there is nothing to "
                    "turn about. Give axis_x, axis_y, axis_z -- the soft mode's axis "
                    "from `normal_modes` is the one to use")
        if fields.get("group_a") and fields.get("group_a") == fields.get("group_b"):
            problems.append(
                f"{kind} names the same residues as both groups, so the coordinate it "
                "would bias is the distance from a thing to itself")
    return problems


def option_problems(run: dict) -> list:
    """Whatever would be rejected, said here rather than a minute into a run.

    Hydra's own complaint about a bad override is accurate and arrives after the
    model has loaded; a number out of range is not complained about at all.
    """
    # `checkpoint` is lenient because its menu comes from the models directory
    # and the table carries an empty list: what is actually allowed is anything
    # named in WEIGHTS, which `fetch_checkpoint` says for itself when it cannot
    # find one.
    problems = _table_problems(run, OPTIONS_BY_KEY, lenient=("checkpoint",))

    steps = run.get("steps")
    partial = run.get("partialT")
    if partial and steps and int(partial) > int(steps):
        # RFdiffusion asserts this, five frames deep, after loading the model.
        problems.append(f"partial ({partial}) cannot be above steps ({steps}) — "
                        "partial diffusion starts partway along the same schedule")
    if run.get("provideSeq") and not partial:
        problems.append("provide seq only works with partial diffusion — set a partial "
                        "step count, or clear it")

    # `olig_contacts` is the potential a symmetric ring is designed with, and on
    # its own it crashes. RFdiffusion builds its intra- and inter-chain contact
    # lists from `olig_intra_all` / `olig_inter_all`; without either, the list it
    # stacks holds something that is not a tensor and the run dies forty seconds
    # in with `TypeError: expected Tensor as element 0`, which names nothing a
    # caller could act on. The panel pairs them in its own mode defaults, so
    # only a job built outside the panel can arrive like this -- which is to say
    # every job the agent builds.
    potentials = " ".join(str(p) for p in _as_list(run.get("guidingPotentials") or []))
    if "olig" in potentials and not (run.get("oligIntraAll") or run.get("oligInterAll")):
        problems.append(
            "an olig_contacts potential needs olig intra all or olig inter all set too — "
            "it builds its contact lists from them, and without either RFdiffusion dies "
            "during sampling with 'expected Tensor as element 0'. Add "
            "\"oligIntraAll\": true and \"oligInterAll\": true")
    problems += _group_potential_problems(run.get("guidingPotentials"))
    if potentials and run.get("guideScale") in (None, ""):
        # Not fatal, but the default is 10, which is strong enough to distort a
        # backbone; every protocol in the README that uses a potential sets it.
        problems.append(
            "a guiding potential needs a guide scale — RFdiffusion's default of 10 is "
            "strong enough to pull a backbone apart. Add \"guideScale\": 2 and, for a "
            "symmetric oligomer, \"guideDecay\": \"quadratic\"")

    for extra in _as_list(run.get("extra") or []):
        if "=" not in extra:
            problems.append(f"override '{extra}' is not key=value")
            continue
        flag = extra.split("=", 1)[0].strip()
        if not re.match(r"^[+~]?[A-Za-z_][\w.]*$", flag):
            problems.append(f"override '{extra}' does not start with a config key")
        elif flag.lstrip("+~") in OWNED_FLAGS:
            problems.append(f"override '{flag}' is set from the job itself — "
                            "setting it here would run against something else")
    return problems


def checkpoint_for(run: dict, hotspots) -> str:
    """Which checkpoint RFdiffusion will choose for this job.

    Mirrors the ladder in model_runners.py, in its order -- a different order
    picks a different model -- so the worker can have the file in place before
    the run rather than crashing a minute in on a path that is not there.
    """
    override = str(run.get("checkpoint") or "").strip()
    if override:
        return Path(override).name
    scaffolded = bool(run.get("scaffoldGuided"))
    if run.get("inpaintSeq") or run.get("provideSeq") or run.get("inpaintStr"):
        return "InpaintSeq_Fold_ckpt.pt" if scaffolded else "InpaintSeq_ckpt.pt"
    if hotspots and not scaffolded:
        return "Complex_base_ckpt.pt"
    if scaffolded:
        return "Complex_Fold_base_ckpt.pt"
    return "Base_ckpt.pt"


# ---------------------------------------- everything RFdiffusionAA can do
#
# The same arrangement as RFdiffusion's table above and for the same reason: one
# script, a config file nobody here owns, and three places that have to agree
# about every key. So the keys are a table, served to the browser and read back
# by the command builder.
#
# What is NOT here is the interesting part, and it is three things.
#
# `inference.ligand` is absent because it is ours: it comes from the spec, which
# is where the one copy of the ligand was chosen. A free-form override of it is
# a typo that designs around the wrong molecule, or around two.
#
# Symmetry is absent because the model cannot do it. `aa_model.make_indep`
# asserts `len(Ls) <= 2, 'multi chain inference not implemented yet'` and bonds
# every protein residue to the next one with `get_protein_bond_feats(Ls[0])`, so
# there is no second chain for a symmetry operator to make. RFdiffusion's
# `symmetry` group would have greyed itself out here; leaving it out says why.
#
# And the potentials group has exactly one entry, because upstream implement
# exactly one: `potentials/potentials.py` ends with
# `implemented_potentials = {'ligand_ncontacts': ligand_ncontacts}`, and the
# manager asserts on anything else before a model is loaded. Offering
# RFdiffusion's eight here -- monomer_ROG, binder_ncontacts and the rest -- is a
# menu where seven of the entries are a crash.

RFAA_GROUPS = (
    {"id": "motif", "label": "Motif and length",
     "help": "What is held fixed from the input, and how long the new protein "
             "is. The ligand is never in here: it is the input, not a setting."},
    {"id": "sampling", "label": "Sampling",
     "help": "How the reverse diffusion is run. Time is almost exactly "
             "proportional to the step count."},
    {"id": "model", "label": "Model",
     "help": "How the input is presented to the network, and how much of it "
             "the network is allowed to see."},
    {"id": "potentials", "label": "Guiding potentials",
     "help": "The one extra force this model implements: pull the chain onto "
             "the ligand during denoising."},
)

# The one potential upstream implement, with the arguments its own constructor
# takes (`ligand_ncontacts(weight=1, r_0=8, d_0=4)`). Written in the string form
# the README and every methods section use, because that is what somebody will
# paste in.
RFAA_POTENTIAL_EXAMPLES = (
    "type:ligand_ncontacts,weight:1,r_0:8,d_0:4",
)

RFAA_OPTIONS = (
    # ------------------------------------------------------ motif and length
    _option("length", "contigmap.length", "text", "motif", "total length",
            "Pin the total length of the design when the contig leaves it "
            "free. Upstream pass this alongside a motif contig -- "
            "`contigmap.length=\"150-150\"` with "
            "`contigs=['10-120,A84-87,10-120']` -- so the flexible stretches "
            "are sized to land on it.", placeholder="150-150"),
    _option("inpaintSeq", "contigmap.inpaint_seq", "list", "motif", "inpaint seq",
            "Motif residues to keep the shape of but not the identity of, so "
            "the sequence step is free to choose them: A1-10/A12.",
            placeholder="A1-10/A12"),
    _option("inpaintStr", "contigmap.inpaint_str", "list", "motif", "inpaint str",
            "Motif residues whose sequence is kept but whose structure is "
            "rebuilt.", placeholder="A1-10"),
    _option("contigAtoms", "contigmap.contig_atoms", "text", "motif",
            "motif atoms",
            "Which ATOMS of a motif residue are held, rather than the whole "
            "residue: {'A84':'CA,CB,CG'}. This is the all-atom model's own "
            "instrument -- it is how a metal's coordinating oxygens are kept "
            "while the rest of the side chain is rebuilt. Upstream read it "
            "with `eval()`, so it is a Python dict literal and not JSON.",
            placeholder="{'A84':'CA,CB,CG'}"),
    _option("contigAsGuidepost", "inference.contig_as_guidepost", "bool",
            "motif", "motif may move",
            "Show the motif to the model as a guidepost it should reproduce "
            "rather than as coordinates it must not move. The design then "
            "places the motif itself, which is what you want when the input "
            "geometry is a guess."),
    _option("removeGuidepostsFromOutput", "inference.remove_guideposts_from_output",
            "bool", "motif", "drop guideposts from the file",
            "Leave the guidepost residues out of the design that comes back. "
            "On by default upstream."),

    # -------------------------------------------------------------- sampling
    _option("steps", "diffuser.T", "int", "sampling", "steps",
            "Diffusion steps. Upstream's own examples use 100 for a "
            "ligand-only binder and 200 for a ligand with a protein motif, "
            "which are this build's two defaults; fewer is proportionally "
            "faster and proportionally rougher.",
            min=2, max=200, step=5, common=True),
    # 160 and not 200, which is this table's usual ceiling for a step count.
    # `Denoise.__init__` asserts `max_chi_T >= aa_decode_steps` with max_chi_T a
    # literal 160 and no message on the assert, so a larger value is a bare
    # AssertionError part-way into a run that has already loaded the checkpoint.
    # Refusing it here means the panel will not offer it and the validator will
    # not pass it, which is the same refusal in both places for one bound.
    _option("aaDecodeSteps", "diffuser.aa_decode_steps", "int", "sampling",
            "sequence decode steps",
            "Over how many of the last steps the amino-acid identities are "
            "decoded. Left alone this is 0, not the 40 in upstream's config "
            "file: the checkpoint carries its own diffuser settings and the "
            "sampler applies them over the file, so 40 is never what a run "
            "uses. Upstream's own ceiling is 160. The sequence is replaced in "
            "stage two either way, so this changes the backbone, not the "
            "protein you end up with.",
            min=0, max=160, step=5),
    _option("partialT", "diffuser.partial_T", "int", "sampling", "partial",
            "Partial diffusion: noise the input only this far and denoise "
            "back, for variations on a design you already have. The contig "
            "must then describe the input exactly -- the sampler asserts that "
            "there is a coordinate for every residue the contig implies.",
            min=1, max=200, step=1),
    _option("noiseScale", ("denoiser.noise_scale_ca", "denoiser.noise_scale_frame"),
            "float", "sampling", "variety",
            "How much randomness is left in during denoising. Lower is a "
            "better hit rate and a batch that looks like one idea; raise it to "
            "explore.", min=0, max=2, step=0.1, common=True),
    _option("noiseScaleTorsion", "denoiser.noise_scale_torsion", "float",
            "sampling", "torsion variety",
            "The same dial for the side-chain torsions. This one has no "
            "equivalent in RFdiffusion, which has no side chains to noise.",
            min=0, max=2, step=0.1),
    _option("deterministic", "inference.deterministic", "bool", "sampling",
            "reproducible",
            "Seed every design from its own index, so the same job run twice "
            "gives the same backbones. Upstream set this in both of their "
            "examples. Note that torch does not promise reproducibility across "
            "different cards."),
    _option("designStartNum", "inference.design_startnum", "int", "sampling",
            "start number",
            "Number the designs from here. With 'reproducible' on this is the "
            "seed, so it is how you get a different reproducible batch.",
            min=0, step=1),
    _option("finalStep", "inference.final_step", "int", "sampling", "final step",
            "Stop the reverse process early. 1 runs it to the end.",
            min=1, max=200, step=1),

    # ----------------------------------------------------------------- model
    _option("recenter", "inference.recenter", "bool", "model", "recenter",
            "Centre the input before diffusing. On by default, and proteinCAD "
            "puts the design back on the ligand it was built around either "
            "way."),
    _option("radius", "inference.radius", "float", "model", "radius",
            "Neighbour radius used when only neighbours are modelled.",
            min=1, max=50, step=1),
    _option("numRecycles", "inference.num_recycles", "int", "model", "recycles",
            "How many times each step's prediction is fed back through the "
            "network. One is upstream's default.", min=1, max=10, step=1),
    _option("alignMotif", "inference.align_motif", "bool", "model", "align motif",
            "Put the motif back on its input coordinates in the output file. "
            "The all-atom config turns this OFF where RFdiffusion's leaves it "
            "on, so a design comes back in the model's own frame -- which is "
            "why proteinCAD recovers the offset from the ligand rather than "
            "trusting the file."),
    _option("strSelfCond", "preprocess.str_self_cond", "bool", "model",
            "structure self-conditioning",
            "Condition each step on the previous step's prediction. On in the "
            "all-atom config."),
    _option("motifSidechainInput", "preprocess.motif_sidechain_input", "bool",
            "model", "motif side chains",
            "Show the model the motif's side chains, not just its backbone. On "
            "by default here, unlike RFdiffusion -- side chains are the point "
            "of this model."),

    # ------------------------------------------------------------ potentials
    _option("guidingPotentials", "potentials.guiding_potentials", "qlist",
            "potentials", "potentials",
            "One per line. `ligand_ncontacts` is the only one this model "
            "implements, and the manager asserts on any other name before the "
            "model loads. It pulls the designed chain into contact with the "
            "ligand.", examples=RFAA_POTENTIAL_EXAMPLES, multiline=True),
    _option("guideScale", "potentials.guide_scale", "float", "potentials",
            "guide scale", "How hard the potential pulls.",
            min=0, max=50, step=1),
    _option("guideDecay", "potentials.guide_decay", "choice", "potentials",
            "guide decay",
            "How the pull fades as the structure settles.",
            choices=("constant", "linear", "quadratic", "cubic")),
)

RFAA_OPTIONS_BY_KEY = {option["key"]: option for option in RFAA_OPTIONS}

# The protocols, as upstream's README names them: a ligand binder, and a ligand
# binder that keeps a protein motif. Two rather than six, because this model has
# one job -- there is no unconditional mode, no symmetry, and no fold
# conditioning, and a protocol that cannot run is not a protocol.
#
# `ligand: "required"` is a need the other engines' tables do not have. It is
# read by the spec builder, by `validate_rfaa_spec` and by the panel, so "which
# molecule is this design around" is asked once and answered in one place.
RFAA_MODES = (
    {"id": "ligand", "label": "Ligand binder", "engine": "rfdiffusion_aa",
     "generates": ("structure",),
     "help": "Design a protein around a ligand that is already in the file: a "
             "cofactor, a nucleotide, a metal ion. The ligand is the input and "
             "the protein is built to hold it. Nothing of the original protein "
             "is kept -- pick a site only to say which copy of the ligand, and "
             "to crop what travels with it.",
     "target": "required", "hotspots": "ignored", "contigs": "length",
     # `ligand` and `site` are needs no other engine's table has. `ligand` says
     # the job is about a molecule in the file; `site` is whether residues have
     # to be picked, which `target` cannot express -- both protocols need a
     # file, and only one of them needs a pick. The browser's RFAA_MODE_NEEDS
     # carries the same two, and tools/check_server.py compares them.
     "ligand": "required", "site": "optional",
     "models": ("rfdiffusion_aa",),
     "groups": ("sampling", "model", "potentials", "motif"),
     "defaults": {"steps": RFAA_STEPS_LIGAND, "deterministic": True}},
    {"id": "ligand_motif", "label": "Ligand with a protein motif",
     "engine": "rfdiffusion_aa", "generates": ("structure",),
     "help": "The same, keeping the residues you picked exactly as they are. "
             "This is the protocol for a site you already have -- the "
             "coordinating residues of a real calcium site, say -- rebuilt "
             "into a new protein around the same ion.",
     "target": "required", "hotspots": "ignored", "contigs": "motif",
     "ligand": "required", "site": "required",
     "models": ("rfdiffusion_aa",),
     "groups": ("motif", "sampling", "model", "potentials"),
     "defaults": {"steps": RFAA_STEPS_MOTIF, "deterministic": True}},
)

RFAA_MODES_BY_ID = {mode["id"]: mode for mode in RFAA_MODES}
RFAA_DEFAULT_MODE = RFAA_MODES[0]["id"]

# Ours, not the user's: derived from the job or from where the worker keeps its
# files. `inference.ligand` is in here for the reason given above the table, and
# `inference.ckpt_path` because there is one checkpoint and pointing it
# elsewhere is how a design gets made by a model nobody recorded.
RFAA_OWNED_FLAGS = (
    "inference.output_prefix", "inference.input_pdb", "inference.num_designs",
    "inference.ligand", "inference.ckpt_path", "contigmap.contigs",
    "hydra.run.dir",
)


def rfaa_mode_spec(name) -> dict:
    return RFAA_MODES_BY_ID.get(str(name or RFAA_DEFAULT_MODE),
                                RFAA_MODES_BY_ID[RFAA_DEFAULT_MODE])


def rfaa_describe_options(models_dir=None) -> dict:
    """The RFdiffusionAA catalogue, as the browser and the agent get it.

    `models_dir` is accepted and ignored: there is one checkpoint, so there is
    no menu to fill in from a directory. Accepted anyway so this can be called
    beside the other engines' describers without the caller knowing that.
    """
    return {
        "modes": [_plain(mode) for mode in RFAA_MODES],
        "groups": [dict(group) for group in RFAA_GROUPS],
        "options": [_plain(option) for option in RFAA_OPTIONS],
        "potentials": list(RFAA_POTENTIAL_EXAMPLES),
        "owned": list(RFAA_OWNED_FLAGS),
        "licence": RFAA_LICENCE,
        "commit": RFAA_COMMIT,
        # Said in the catalogue because it is the first question somebody has
        # about this engine and the answer is not the same as RFdiffusion's.
        # The sequence that comes back is not a design: upstream's README says
        # it "has no meaning, apart from the given motif", so stage two is not
        # optional here the way it is for ESM3 or Proteina.
        "needs_sequence_stage": RFAA_SEQUENCE_NOTE,
        "no_symmetry": RFAA_NO_SYMMETRY,
    }


# Why a design from this engine is not yet a protein. Written once, here,
# because the panel, the agent's tool description and the job's own metrics all
# have to say the same thing -- and because the one way to get this wrong is
# expensive: a backbone whose glycine-and-alanine sequence is treated as a
# design is a protein nobody can express.
RFAA_SEQUENCE_NOTE = (
    "the sequence RFdiffusionAA returns is not a design. Upstream say so in the "
    "README -- it has no meaning apart from the given motif -- so a backbone "
    "from this engine has to go through stage two (`fold_design`) before it is "
    "a protein. That step is LigandMPNN where the machine has it, which sees the "
    "ion or cofactor the backbone was built around; ProteinMPNN is not "
    "ligand-aware, and a sequence chosen by it was chosen without that ion. "
    "Which one ran is `source` on every design, and it is worth reporting "
    "beside the result rather than leaving for somebody to find.")

RFAA_NO_SYMMETRY = (
    "this engine has no symmetric protocol. `aa_model.make_indep` asserts "
    "'multi chain inference not implemented yet', so a C-symmetric ring has to "
    "come from RFdiffusion's `symmetry` protocol, which has no ligand.")


def rfaa_option_problems(run: dict) -> list:
    """Whatever would be rejected, said before the model loads.

    The table's own checks, plus the three that are about this engine: a
    partial-diffusion step count above the schedule it starts on, a guiding
    potential upstream do not implement, and the pair of settings that only
    mean something together.
    """
    problems = _table_problems(run, RFAA_OPTIONS_BY_KEY)

    steps = run.get("steps")
    partial = run.get("partialT")
    if partial and steps and int(partial) > int(steps):
        problems.append(f"partial ({partial}) cannot be above steps ({steps}) — "
                        "partial diffusion starts partway along the same schedule")

    # Checked here because the assertion upstream raises names the whole
    # dictionary of implemented potentials and arrives after the config is
    # resolved, and because there is exactly one name to check against.
    for text in _as_list(run.get("guidingPotentials") or []):
        fields = dict(part.split(":", 1) for part in text.split(",") if ":" in part)
        kind = str(fields.get("type") or "").strip()
        if not kind:
            problems.append(f"guiding potential '{text}' does not say which type it is")
        elif kind != "ligand_ncontacts":
            problems.append(
                f"'{kind}' is not a potential this model implements: "
                f"`ligand_ncontacts` is the only one, and the manager asserts on "
                f"anything else before a model is loaded. RFdiffusion's potentials "
                f"are a different list and do not transfer.")
    return problems


def rfaa_ligand_copies(pdb_text: str, ligand: str) -> list:
    """Every residue in the file with this name, solvent included.

    `solvent=True` is the whole point: a calcium is in `NOT_A_LIGAND`, so the
    menu of things to *offer* leaves it out -- a list of ligands to score is
    not ninety waters -- and this is a question about a ligand somebody has
    already named. An ion is the case this engine exists for.
    """
    wanted = str(ligand or "").strip().upper()
    return [row for row in ligand_residues(pdb_text, solvent=True)
            if row["name"] == wanted]


def rfaa_input_problems(pdb_text: str, ligand: str) -> list:
    """Why this file and this ligand name cannot be run together.

    Three refusals, and all three are upstream faults that arrive late and
    unhelpfully -- or, in the middle case, never arrive at all, which is the
    expensive one.

    At module level rather than on the generator because both ends need the
    same answer: `validate_rfaa_spec` runs it on the server before a GPU is
    started, and the generator runs it again on the worker, where a
    hand-written spec that never passed through the validator can still turn
    up. Two copies of this would be two opinions about whether a job is
    runnable.
    """
    problems = []
    copies = rfaa_ligand_copies(pdb_text, ligand)
    if not copies:
        here = ligand_residues(pdb_text, solvent=True)
        names = ", ".join(sorted({row["name"] for row in here})) or "none at all"
        problems.append(
            f"there is no residue called {ligand!r} in the file sent. It has: "
            f"{names}. RFdiffusionAA matches a ligand by residue name, so the name "
            f"has to be the one in the coordinates.")
    elif len(copies) > 1:
        where = ", ".join(row["id"] for row in copies[:4])
        problems.append(
            f"the file sent has {len(copies)} residues called {ligand!r} ({where}"
            f"{', …' if len(copies) > 4 else ''}), and `filter_het` takes every one "
            f"of them as a single molecule -- so this would design around one "
            f"{len(copies)}-part ligand that does not exist, and report success. "
            f"Send a crop holding one of them.")
    # The `max(idx_prot)` trap: with no protein in the file the ligand's own
    # numbering is `arange(max([]), ...)`, which raises inside the sampler.
    if not any(line[12:16].strip() == "CA" for line in atom_lines(pdb_text)
               if line.startswith("ATOM")):
        problems.append(
            "the file sent has no protein in it. RFdiffusionAA numbers the ligand "
            "from the last protein residue (`arange(max(idx_prot), ...)`), so a file "
            "holding only the ligand fails inside the sampler. Send the crop around "
            "the site as well -- the contig decides what is kept, and a ligand-only "
            "contig keeps none of it.")
    return problems


def rfaa_contig_arg(contigs: str) -> str:
    """The contig, as one Hydra list element, quoted.

    The one place this quoting happens, because getting it wrong is silent.
    `contigs.py` reads `self.contigs[0].strip().split()` and then splits each
    block on commas -- so Hydra has to hand it a ONE-element list whose single
    string still contains the commas. Unquoted, `[10-120,A84-87,10-120]` is
    three elements, element zero is `10-120`, and the run designs a hundred
    residues of nothing around the ligand while reporting success.

    Upstream quote it in both of their README examples for exactly this reason:
    `contigmap.contigs=[\'150-150\']`. The backslashes there are bash's; this
    is handed to the process without a shell, so the quotes are literal.
    """
    text = " ".join(str(contigs or "").split())
    return "contigmap.contigs=['" + text.replace("'", "") + "']"


def rfaa_hydra_overrides(run: dict) -> list:
    """The catalogue settings in this job, as run_inference.py arguments.

    Only keys that are present are passed, for the reason `hydra_overrides`
    gives: absence means "leave upstream's own default alone", which is the only
    way a table like this stays honest about a config file it does not own.
    """
    out: list = []
    for option in RFAA_OPTIONS:
        if option["key"] not in run:
            continue
        value = run[option["key"]]
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        out += _render_option(option, value)
    for extra in _as_list(run.get("extra") or []):
        out.append(extra)
    return out


# ---------------------------------------------- everything RFdiffusion3 can do
#
# The same arrangement as the tables above, for a model whose job is a document
# rather than a command line. `flags` says where a setting goes: `spec.<field>`
# is a field of upstream's DesignInputSpecification, anything else is a Hydra
# key on the `rfd3 design` command.
#
# What is deliberately absent:
#
#   `input`, `contig`, `ligand`, `symmetry` as a whole, `dialect`, `extra` --
#        ours, built from the job.
#   `atom_array_input`, `cif_parser_args` -- a pre-loaded object and a set of
#        filesystem paths. Neither is a thing a job should be able to name.
#   `cleanup_virtual_atoms`, `read_sequence_from_sequence_head` -- upstream's
#        own debugging switches. Turned off, the file that comes back is not a
#        protein.
#   `redesign_motif_sidechains` -- does nothing in 1.0.0; see the note beside
#        RFD3_DEPS. The `redesign` protocol is what it was for.

RFD3_GROUPS = (
    {"id": "motif", "label": "What is held",
     "help": "Which atoms of the input keep their coordinates, and which "
             "residues keep their identity. Both are per atom or per residue, "
             "and what you list overrides the protocol's default for those "
             "residues and leaves the rest alone."},
    {"id": "site", "label": "Site conditioning",
     "help": "What the new protein is asked to do to particular atoms: touch "
             "them, bury them, leave them exposed, hydrogen-bond to them."},
    {"id": "placement", "label": "Placement",
     "help": "Where the new protein goes. The design's centre of mass ends up "
             "within about 5 A of the origin point."},
    {"id": "symmetry", "label": "Symmetry",
     "help": "Cyclic and dihedral only. The length is PER SUBUNIT here, which "
             "is the opposite of RFdiffusion's symmetric protocol."},
    {"id": "sampling", "label": "Sampling",
     "help": "Designability against diversity is the main trade: a higher step "
             "scale and a lower gamma give designs that refold more often and "
             "look more alike."},
    {"id": "guidance", "label": "Classifier-free guidance",
     "help": "Pushes harder on the hydrogen-bond and burial conditions. Does "
             "nothing unless one of them is set, and doubles the cost of a "
             "step."},
    {"id": "run", "label": "How it runs",
     "help": "Memory and speed. Nothing here changes what is being asked for."},
)

# How a selection is written, said once because eight settings take one.
RFD3_SELECTION_HELP = (
    "One selection per line: `A56: CG,OH` for atoms, `A56-60` for whole "
    "residues, `NAI: ` for none of a ligand's atoms. ALL, BKBN and TIP are "
    "understood in place of atom names. Chains and numbers are the ones on "
    "screen; a ligand is named by its residue name or as chain and number.")


def _selection(key, flags, group, label, help, **extra):
    return _option(key, flags, "selection", group, label,
                   help + " " + RFD3_SELECTION_HELP, multiline=True, **extra)


RFD3_OPTIONS = (
    # ------------------------------------------------------------ what is held
    _option("motifAtoms", "ours.motif_atoms", "choice", "motif", "motif keeps",
            "How much of each picked residue is held, for the protocols that "
            "scaffold one: `tip` is the functional end of the side chain and "
            "lets the model choose the backbone that presents it, `backbone` "
            "is the four backbone atoms, `all` is everything. Tip is the "
            "enzyme protocol's default and is what makes the model's own "
            "freedom worth having; `all` is the indexed motif's.",
            choices=("tip", "backbone", "all"), common=True,
            modes=("enzyme", "motif")),
    _selection("fixedAtoms", "spec.select_fixed_atoms", "motif", "fixed atoms",
               "Exactly which atoms keep their coordinates.",
               placeholder="A108: ND2,CG\nNAI: "),
    _option("unfixedSequence", "spec.select_unfixed_sequence", "text", "motif",
            "free the sequence of",
            "Input residues whose identity the model may change, as a contig: "
            "`A20-35,A40`. Everything else from the input keeps its residue. "
            "Ligands and nucleic acids always do.", placeholder="A20-35"),
    _option("unindex", "spec.unindex", "text", "motif", "unindexed residues",
            "Residues to build in without saying where in the sequence they "
            "go: the model decides. `A108,A139` are independent; `A108-109` "
            "are tied together as neighbours; `A108,3,A112` ties them three "
            "apart. The enzyme protocol fills this in from the pick.",
            placeholder="A108,A139,A152"),
    _option("length", "spec.length", "text", "motif", "total length",
            "The total number of polymer residues in the design, kept ones "
            "included: `140-150`, or one number. For a symmetric design it is "
            "the length of one subunit.", placeholder="140-150"),
    _option("ligandPose", "ours.ligand_pose", "choice", "motif", "ligand pose",
            "`fixed` holds every atom of the ligand where it is, which is "
            "right for an ion or a bound cofactor and is what puts the design "
            "back on the site you clicked. `free` keeps the molecule and lets "
            "the model choose its conformation, which is how upstream's own "
            "small-molecule examples run.",
            choices=("fixed", "free"), common=True,
            modes=("ligand", "enzyme", "motif", "partial", "redesign")),
    _option("customLigand", "ours.custom_ligand", "bool", "motif",
            "ligand is not the PDB's",
            "The ligand's three letters are looked up in the chemical "
            "component dictionary, and a molecule that merely shares a code "
            "with another -- a transition-state model, most often -- dies with "
            "`could not broadcast input array`. This sends it under a name "
            "that is not a code, so its geometry is taken from your file, and "
            "puts the name back afterwards."),

    # -------------------------------------------------------- site conditioning
    _selection("hotspotAtoms", "spec.select_hotspots", "site", "hotspot atoms",
               "Atoms the design should come within about 4.5 A of. Left "
               "empty, the picked residues are used by the atoms at the ends "
               "of their side chains. Three to six residues is upstream's "
               "range; a whole face is not a hotspot.",
               placeholder="A56: CG,OH\nA115: CG,SD"),
    _selection("buried", "spec.select_buried", "site", "bury",
               "Atoms that should end up buried in the design. The usual "
               "instrument for a ligand pocket: name the part of the ligand "
               "that should be inside.", placeholder="IAI: C22,C23,C25"),
    _selection("partiallyBuried", "spec.select_partially_buried", "site",
               "partly bury", "Atoms that should end up half covered.",
               placeholder="IAI: N9,O8"),
    _selection("exposed", "spec.select_exposed", "site", "leave exposed",
               "Atoms that should stay in solvent: an exit vector, the end a "
               "linker attaches to.", placeholder="IAI: C1,C2"),
    _selection("hbondDonor", "spec.select_hbond_donor", "site",
               "h-bond donors",
               "Atoms of the input that should donate a hydrogen bond to the "
               "design. Atoms must be named; a whole residue is refused.",
               placeholder="D31-32: N6"),
    _selection("hbondAcceptor", "spec.select_hbond_acceptor", "site",
               "h-bond acceptors",
               "Atoms of the input that should accept one. Whether they did is "
               "not reported back: upstream measure it with HBPLUS, which is "
               "not installed here.", placeholder="C16: N7,O6"),

    # ---------------------------------------------------------------- placement
    _option("oriStrategy", "spec.infer_ori_strategy", "choice", "placement",
            "origin from",
            "`hotspots` puts the design 10 A outward from the hotspot patch, "
            "which is the binder protocol's default. `com` puts it at the "
            "centre of the input, which is right for something built around "
            "it.", choices=("hotspots", "com")),
    _option("oriToken", "spec.ori_token", "text", "placement", "origin at",
            "The origin as three coordinates in the scene, `24,20,10`. "
            "Overrides the strategy. This is the one direct handle on which "
            "side of a target the design goes.", placeholder="24,20,10"),

    # ----------------------------------------------------------------- symmetry
    _option("symmetry", "ours.symmetry", "text", "symmetry", "symmetry",
            "C2, C3 … or D2, D3 …. Nothing else: no tetrahedral, octahedral "
            "or icosahedral groups. The chain length is per subunit.",
            placeholder="C4", common=True),
    _option("unsymMotif", "ours.unsym_motif", "text", "symmetry",
            "leave unsymmetric",
            "The part of the input that is NOT copied by the symmetry, as a "
            "contig or a ligand name: `B1-120`, `HEM`. The ring-around-an-axle "
            "protocol fills it in with the axle.", placeholder="B1-120"),
    _option("symmetricMotif", "ours.symmetric_motif", "bool", "symmetry",
            "input is already symmetric",
            "On when the input file holds every copy of a symmetric motif "
            "already arranged about the origin, so the frames are read off it. "
            "Off takes them from the symmetry id about z. An input that is not "
            "itself symmetric is refused with this on."),

    # ----------------------------------------------------------------- sampling
    _option("steps", "inference_sampler.num_timesteps", "int", "sampling",
            "steps", "Denoising steps. 200 is upstream's default and what the "
            "published designs used; time is proportional to it.",
            min=2, max=1000, step=10, common=True),
    _option("nonLoopy", "spec.is_non_loopy", "bool", "sampling", "fewer loops",
            "Biases towards helices and strands and away from loops. Upstream "
            "recommend it for binders; it costs some diversity and favours "
            "helix over sheet. Off asks for the opposite, which is not the "
            "same as leaving it alone."),
    _option("stepScale", "inference_sampler.step_scale", "float", "sampling",
            "step scale",
            "How far each step moves towards the most probable answer. 1.5 is "
            "the default; 3 with gamma 0.2 is upstream's low-temperature "
            "setting for binders and raises the refolding rate a good deal.",
            min=0.1, max=5, step=0.1, common=True),
    _option("gamma0", "inference_sampler.gamma_0", "float", "sampling", "gamma",
            "How much noise is put back at each step. 0.6 by default, 0.2 for "
            "low temperature, 0 for a deterministic path.",
            min=0, max=2, step=0.1, common=True),
    _option("noiseScale", "inference_sampler.noise_scale", "float", "sampling",
            "noise scale", "Scale of the noise that is put back. 1.003 by "
            "default.", min=0, max=2, step=0.001),
    _option("gammaMin", "inference_sampler.gamma_min", "float", "sampling",
            "gamma above", "Noise is only added while the noise level is above "
            "this.", min=0, max=160, step=0.5),
    _option("schedulePower", "inference_sampler.p", "float", "sampling",
            "schedule shape", "Shape of the noise schedule. 7 by default.",
            min=1, max=20, step=0.5),
    _option("recycles", "inference_sampler.n_recycle", "int", "sampling",
            "recycles", "Network recycles per step. The checkpoint's own value "
            "is 2.", min=1, max=10, step=1),
    _option("centerOption", "inference_sampler.center_option", "choice",
            "sampling", "centre on",
            "What the noised structure is centred on at each step: everything, "
            "the held motif, or the part being built.",
            choices=("all", "motif", "diffuse")),
    _option("transNoise", "inference_sampler.s_trans", "float", "sampling",
            "translation noise", "Translational augmentation during sampling. "
            "1 by default.", min=0, max=10, step=0.1),
    _option("jitterOrigin", "inference_sampler.s_jitter_origin", "float",
            "sampling", "jitter origin",
            "Standard deviation, in A, by which the origin is jittered between "
            "designs. The easy way to ask for variety in where a binder sits.",
            min=0, max=20, step=0.5),
    _option("allowRealignment", "inference_sampler.allow_realignment", "bool",
            "sampling", "allow realignment",
            "Let the noised structure be realigned onto the motif. Off "
            "upstream, who report fewer odd interactions that way -- and it "
            "must be off for a design to come back in the frame it was sent "
            "in."),
    _option("plddtEnhanced", "spec.plddt_enhanced", "bool", "sampling",
            "confidence conditioning",
            "Condition on the training set's confident structures. On by "
            "default."),
    _option("partialT", "spec.partial_t", "float", "sampling", "noise, A",
            "For partial diffusion: how far to noise the input, in angstroms "
            "of noise rather than in steps. Start around 2 and go up; 5 to 15 "
            "is upstream's working range and the effect is not linear.",
            min=0.1, max=160, step=0.5, common=True, modes=("partial",)),

    # ----------------------------------------------------------------- guidance
    _option("cfg", "inference_sampler.use_classifier_free_guidance", "bool",
            "guidance", "guidance",
            "Steer towards the hydrogen-bond and burial conditions."),
    _option("cfgScale", "inference_sampler.cfg_scale", "float", "guidance",
            "guidance scale", "How hard. 1.5 by default; 2 is the usual "
            "stronger setting.", min=0, max=10, step=0.1),
    _option("cfgTMax", "inference_sampler.cfg_t_max", "float", "guidance",
            "guide below", "Only guide once the noise level has fallen to "
            "this.", min=0, max=160, step=1),
    _option("cfgFeatures", "inference_sampler.cfg_features", "list", "guidance",
            "guide on", "Which conditions: active_donor, active_acceptor, "
            "ref_atomwise_rasa. All three by default.",
            placeholder="ref_atomwise_rasa"),

    # ---------------------------------------------------------------------- run
    _option("batchSize", "ours.batch_size", "int", "run", "designs at once",
            "How many designs the card denoises together. 1 is slowest, uses "
            "least memory, and shows each design as it finishes.",
            min=1, max=32, step=1),
    _option("lowMemory", "low_memory_mode", "bool", "run", "low memory",
            "Upstream's memory-efficient tokenisation. The first thing to try "
            "when a symmetric or large job runs out of memory; much slower."),
    _option("inferenceMode", "inference_mode", "choice", "run", "kernels",
            "`legacy` is upstream's pre-1.0 arithmetic, for comparing against "
            "older results.", choices=("fast", "legacy")),
    _option("compile", "compile_model", "bool", "run", "compile",
            "Compile the denoiser first. Off here, where upstream have it on: "
            "compiling costs minutes per new shape, and a job is one shape. "
            "Worth turning on for a long batch of one size."),
)

RFD3_OPTIONS_BY_KEY = {option["key"]: option for option in RFD3_OPTIONS}

# The protocols. One model, so a protocol here is a way of filling in the
# document rather than a different network -- which is why there are eleven.
#
# `ligand` and `site` mean what they mean in RFAA_MODES. `subject` is about
# stage two: the file that was sent is where the design came from, not something
# it sits against. `sequence` says whether the length is of the whole design or
# of one subunit, which is the single most expensive thing to get wrong here.
RFD3_MODES = (
    {"id": "binder", "label": "Protein binder", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "Design a protein against a patch of a target, aimed at named "
             "atoms rather than at whole residues. Pick three to six residues; "
             "the ends of their side chains become the hotspots unless you "
             "name atoms yourself.",
     "target": "required", "hotspots": "required", "contigs": "binder",
     "ligand": "optional", "site": "required",
     "models": ("rfdiffusion3",),
     "groups": ("site", "placement", "sampling", "motif", "guidance", "run"),
     # Upstream's own recommendation for this protocol, in their words: it
     # "greatly increases PPI designability".
     "defaults": {"steps": RFD3_STEPS, "nonLoopy": True, "stepScale": 3,
                  "gamma0": 0.2, "oriStrategy": "hotspots"}},
    {"id": "ligand", "label": "Ligand or ion binder", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "Design a protein around a molecule that is in the file: a small "
             "molecule, a cofactor, a metal ion, or several of them. Nothing "
             "of the original protein is kept. Say which of its atoms should "
             "be buried and which left exposed under Site conditioning.",
     "target": "required", "hotspots": "ignored", "contigs": "length",
     "ligand": "required", "site": "optional", "subject": True,
     "models": ("rfdiffusion3",),
     "groups": ("motif", "site", "placement", "sampling", "guidance", "run"),
     "defaults": {"steps": RFD3_STEPS, "ligandPose": "fixed"}},
    {"id": "enzyme", "label": "Active site (unindexed)", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "Build a protein around the functional ends of the residues you "
             "picked, with their place in the sequence left to the model. This "
             "is the theozyme protocol: catalytic residues, usually with a "
             "ligand. `insertion_rmsd` says how well the site was reproduced.",
     "target": "required", "hotspots": "ignored", "contigs": "length",
     "ligand": "optional", "site": "required", "subject": True,
     "models": ("rfdiffusion3",),
     "groups": ("motif", "site", "placement", "sampling", "guidance", "run"),
     "defaults": {"steps": RFD3_STEPS, "motifAtoms": "tip",
                  "ligandPose": "fixed"}},
    {"id": "motif", "label": "Motif scaffolding (indexed)",
     "engine": "rfdiffusion3", "generates": ("sequence", "structure"),
     "help": "Keep the picked residues, in order along one chain, and build "
             "the rest of a protein through them. The order and the spacing "
             "are the contig's; use Active site when you would rather the "
             "model chose.",
     "target": "required", "hotspots": "ignored", "contigs": "motif",
     "ligand": "optional", "site": "required", "subject": True,
     "models": ("rfdiffusion3",),
     "groups": ("motif", "site", "placement", "sampling", "run"),
     "defaults": {"steps": RFD3_STEPS, "motifAtoms": "all"}},
    {"id": "monomer", "label": "Unconditional", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "A new protein of a given length from nothing.",
     "target": "none", "hotspots": "ignored", "contigs": "length",
     "ligand": "none", "site": "none",
     "models": ("rfdiffusion3",), "groups": ("sampling", "run"),
     "defaults": {"steps": RFD3_STEPS}},
    {"id": "symmetric", "label": "Symmetric assembly", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "A cyclic or dihedral assembly from nothing. The length is ONE "
             "SUBUNIT: a C4 of 80 is 320 residues. Every subunit comes back "
             "with the same sequence.",
     "target": "none", "hotspots": "ignored", "contigs": "length",
     "ligand": "none", "site": "none", "per_subunit": True,
     "models": ("rfdiffusion3",), "groups": ("symmetry", "sampling", "run"),
     "defaults": {"steps": RFD3_STEPS, "symmetry": "C3", "nonLoopy": True}},
    {"id": "rotor", "label": "Ring around an axle", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "A symmetric ring designed around a protein that is not part of "
             "the symmetry: pick any residue of each chain that makes up the "
             "axle. The axle is held exactly; its axis is measured from the "
             "structure and the ring is built about it. Length is per subunit "
             "of the ring.",
     "target": "required", "hotspots": "optional", "contigs": "binder",
     "ligand": "none", "site": "optional", "per_subunit": True,
     "models": ("rfdiffusion3",),
     "groups": ("symmetry", "site", "sampling", "run"),
     "defaults": {"steps": RFD3_STEPS, "symmetry": "C3", "nonLoopy": True}},
    {"id": "nucleic", "label": "DNA or RNA binder", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "Design a protein against nucleic acid. The strands are held, "
             "bases and all; hydrogen-bond conditioning on named base atoms is "
             "how to ask for sequence specificity. Pick a residue to say which "
             "side, or give an origin.",
     "target": "required", "hotspots": "optional", "contigs": "nucleic",
     "ligand": "none", "site": "optional",
     "models": ("rfdiffusion3",),
     "groups": ("site", "placement", "sampling", "motif", "guidance", "run"),
     "defaults": {"steps": RFD3_STEPS, "nonLoopy": True}},
    {"id": "macrocycle", "label": "Cyclic peptide", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "A head-to-tail cyclic peptide, on its own or against residues "
             "you picked. The ring is encoded, not enforced: no bond is "
             "written and closure has to be checked, so the distance between "
             "the termini comes back with each design.",
     "target": "optional", "hotspots": "optional", "contigs": "binder",
     "ligand": "none", "site": "optional",
     "models": ("rfdiffusion3",), "groups": ("site", "placement", "sampling", "run"),
     "defaults": {"steps": RFD3_STEPS}},
    {"id": "partial", "label": "Partial diffusion", "engine": "rfdiffusion3",
     "generates": ("sequence", "structure"),
     "help": "Variations on a structure you already have. Noise it by so many "
             "angstroms and denoise it again. The chains you pick a residue of "
             "vary and the rest are held; pick nothing and everything varies.",
     "target": "required", "hotspots": "ignored", "contigs": "none",
     "ligand": "optional", "site": "optional", "subject": True,
     "models": ("rfdiffusion3",),
     "groups": ("sampling", "motif", "run"),
     "defaults": {"steps": RFD3_STEPS, "partialT": 5}},
    {"id": "redesign", "label": "Fixed-backbone redesign",
     "engine": "rfdiffusion3", "generates": ("sequence",),
     "help": "Hold the backbone and let the model choose the residues and "
             "their side chains. Pick the positions to redesign, or pick "
             "nothing to redesign everything. Not a replacement for stage two: "
             "ProteinMPNN is the better sequence designer, and this is the one "
             "that sees a ligand.",
     "target": "required", "hotspots": "ignored", "contigs": "fixed",
     "ligand": "optional", "site": "optional", "subject": True,
     "models": ("rfdiffusion3",),
     "groups": ("motif", "sampling", "run"),
     "defaults": {"steps": RFD3_STEPS}},
)

RFD3_MODES_BY_ID = {mode["id"]: mode for mode in RFD3_MODES}
RFD3_DEFAULT_MODE = RFD3_MODES[0]["id"]

# Ours: derived from the job or from where the worker keeps its files.
RFD3_OWNED = ("input", "contig", "ligand", "dialect", "extra", "cyclic_chains",
              "atom_array_input", "cif_parser_args", "allow_ligand_on_existing_chain",
              "redesign_motif_sidechains", "out_dir", "inputs", "ckpt_path",
              "n_batches", "diffusion_batch_size", "seed", "skip_existing",
              "global_prefix", "prevalidate_inputs", "cleanup_virtual_atoms",
              "read_sequence_from_sequence_head", "inference_sampler.kind")

# Said in the catalogue, the panel and the job's own metrics, because it is the
# first thing anybody asks and the answer is not the same as either of the other
# RFdiffusions'.
RFD3_SEQUENCE_NOTE = (
    "RFdiffusion3 designs side chains, so a design arrives with a sequence that "
    "belongs to its coordinates -- unlike RFdiffusion, whose residues are all "
    "glycine, and RFdiffusionAA, whose sequence is a placeholder. It is not the "
    "last word: upstream's own protocol designs the sequence again with "
    "ProteinMPNN or LigandMPNN and refolds it, and so should anything reported "
    "from here. `fold_design` does that, keeping the held motif residues as they "
    "are. For a design that holds a ligand, ion or nucleic acid it is LigandMPNN "
    "where the machine has it, because ProteinMPNN does not see them.")

RFD3_SUBUNIT_NOTE = (
    "in this engine a symmetric length is ONE SUBUNIT. A C4 with a length of 80 "
    "is 320 residues. RFdiffusion's `symmetry` protocol takes the total instead, "
    "so a number carried over from there is wrong by the number of copies.")

RFD3_LIMITS = (
    "It designs protein. DNA, RNA and ligands can be held and conditioned on "
    "but not generated -- that is RFdiffusion3NA, a different model with a "
    "different checkpoint, which is not here.",
    "Cyclic and dihedral symmetry only.",
    "No secondary-structure or fold conditioning. `fewer loops` is the only "
    "handle on it.",
    "A macrocycle's ring is encoded and not enforced.",
    "Partial diffusion cannot be symmetric or cyclic here.",
    "Hydrogen-bond conditioning is applied but not measured: upstream measure it "
    "with HBPLUS, which has its own licence and is not installed.",
    "It says nothing about binding. A design that touches its hotspots is not "
    "evidence that it binds; `fold_design` says whether the sequence folds, "
    "`score_site` whether a pocket is determined, and nothing here predicts an "
    "affinity or the structure of the complex.",
)

# What the numbers on a design mean, and where the line is. From upstream's
# output reference; the thresholds are theirs where they give one.
RFD3_METRICS = (
    {"key": "chainbreaks", "label": "chain breaks", "good": "0",
     "help": "Places where consecutive CA atoms are not 3.8 A apart."},
    {"key": "ca_deviation", "label": "worst CA deviation", "good": "below 0.1 A",
     "help": "Largest departure of a CA-CA distance from 3.8 A."},
    {"key": "backbone_clashes", "label": "backbone clashes", "good": "0",
     "help": "Backbone atom pairs of non-neighbouring residues under 1.5 A."},
    {"key": "sidechain_clashes", "label": "clashes", "good": "0",
     "help": "The same over every atom."},
    {"key": "ligand_clashes", "label": "ligand clashes", "good": "0",
     "help": "Ligand atoms under 1.5 A from the generated backbone."},
    {"key": "ligand_distance", "label": "ligand to backbone", "good": "2.5-4 A",
     "help": "Closest approach. Much larger means the protein was not built "
             "around the ligand at all."},
    {"key": "insertion_rmsd", "label": "motif placement", "good": "below 0.5 A",
     "help": "How far the unindexed motif's atoms are from where they were "
             "asked to be. Only for Active site."},
    {"key": "join_point_rmsd", "label": "motif join", "good": "low",
     "help": "How well side-chain-only motif residues connect to the backbone "
             "they were given."},
    {"key": "conjoined", "label": "conjoined residues", "good": "0",
     "help": "Motif residues that landed on more than one position."},
    {"key": "helix", "label": "helix", "good": "", "help": "Fraction, outside the motif."},
    {"key": "sheet", "label": "sheet", "good": "", "help": "Fraction, outside the motif."},
    {"key": "loop", "label": "loop", "good": "below about 0.5",
     "help": "Fraction in neither. Turn `fewer loops` on if it is high."},
    {"key": "alanine", "label": "alanine", "good": "below 0.4",
     "help": "Above that upstream read it as the model having had nothing to "
             "say."},
    {"key": "rg", "label": "radius of gyration", "good": "", "help": "Angstroms."},
    {"key": "ca_rmsd_to_input", "label": "moved from input", "good": "",
     "help": "For partial diffusion: how far it moved."},
    {"key": "termini", "label": "termini apart", "good": "about 1.3 A",
     "help": "For a cyclic peptide: the gap between the last C and the first "
             "N. Near 1.33 A is a closed ring; more is not one."},
    {"key": "fit_to_input", "label": "fit to input", "good": "below 0.5 A",
     "help": "How well the held atoms came back to where they were sent, which "
             "is what the design is placed in the scene by."},
)


def rfd3_mode_spec(name) -> dict:
    return RFD3_MODES_BY_ID.get(str(name or RFD3_DEFAULT_MODE),
                                RFD3_MODES_BY_ID[RFD3_DEFAULT_MODE])


def rfd3_describe_options(models_dir=None) -> dict:
    """The RFdiffusion3 catalogue, as the browser and the agent get it."""
    return {
        "modes": [_plain(mode) for mode in RFD3_MODES],
        "groups": [dict(group) for group in RFD3_GROUPS],
        "options": [_plain(option) for option in RFD3_OPTIONS],
        "owned": list(RFD3_OWNED),
        "licence": RFD3_LICENCE,
        "version": RFD3_VERSION,
        "needs_sequence_stage": RFD3_SEQUENCE_NOTE,
        "per_subunit": RFD3_SUBUNIT_NOTE,
        "limits": list(RFD3_LIMITS),
        "metrics": [dict(entry) for entry in RFD3_METRICS],
        "selections": RFD3_SELECTION_HELP,
    }


def rfd3_option_problems(run: dict) -> list:
    """Whatever would be rejected, said before the model loads."""
    problems = _table_problems(run, RFD3_OPTIONS_BY_KEY)
    known = set(RFD3_OPTIONS_BY_KEY) | {"numDesigns", "seed", "extra"}
    # Upstream's document refuses a key it does not know, and so should this: a
    # setting that is silently dropped is a setting somebody believes was
    # applied.
    for key in sorted(set(run or {}) - known):
        if run.get(key) in (None, "", []):
            continue
        problems.append(
            f"'{key}' is not an RFdiffusion3 setting. "
            + ("It is one of RFdiffusion's, and the two engines share no settings. "
               if key in {option["key"] for option in RFDIFFUSION_OPTIONS} else "")
            + "`design_catalogue` lists what there is.")
    if run.get("extra"):
        problems.append("there is no free-form override for RFdiffusion3: the job is a "
                        "document upstream validate field by field, and every field "
                        "that can be set is in the catalogue.")
    if run.get("cfg") and not any(run.get(key) for key in (
            "hbondDonor", "hbondAcceptor", "buried", "partiallyBuried", "exposed")):
        problems.append("guidance is on and there is nothing to guide towards: it steers "
                        "the burial and hydrogen-bond conditions, and none is set.")
    for name in _as_list(run.get("cfgFeatures") or []):
        if name not in ("active_donor", "active_acceptor", "ref_atomwise_rasa"):
            problems.append(f"'{name}' is not something guidance can act on: "
                            "active_donor, active_acceptor, ref_atomwise_rasa")
    return problems


# ------------------------------------------------- reading the file a job sends

_RFD3_WATER = frozenset({"HOH", "DOD", "WAT", "SOL", "TIP", "H2O"})
_RFD3_NUCLEIC = frozenset({"A", "C", "G", "U", "I", "DA", "DC", "DG", "DT", "DU", "DI"})

# Which atoms `TIP` means, from upstream's own table. Resolved here rather than
# left to them for two reasons: they have no entry for proline, alanine or
# glycine and raise on one, and they raise again when a crystal structure is
# missing an atom the table names.
RFD3_TIP = {
    "TRP": "CG CD1 CD2 NE1 CE2 CE3 CZ2 CZ3 CH2", "HIS": "CG ND1 CD2 CE1 NE2",
    "TYR": "CZ OH", "PHE": "CG CD1 CD2 CE1 CE2 CZ", "ASN": "CB CG OD1 ND2",
    "ASP": "CB CG OD1 OD2", "GLN": "CG CD OE1 NE2", "GLU": "CG CD OE1 OE2",
    "CYS": "CB SG", "SER": "CB OG", "THR": "CB OG1", "LEU": "CB CG CD1 CD2",
    "VAL": "CG1 CG2", "ILE": "CB CG2", "MET": "SD CE", "LYS": "CE NZ",
    "ARG": "CD NE CZ NH1 NH2",
}

# One hotspot per residue is two atoms in every one of upstream's examples, and
# a whole aromatic ring is not more of a hotspot than its far end.
RFD3_HOTSPOT = {
    "TRP": "CE3 CH2", "HIS": "CG CE1", "TYR": "CG OH", "PHE": "CG CZ",
    "ASN": "CG ND2", "ASP": "CG OD1", "GLN": "CD NE2", "GLU": "CD OE1",
    "CYS": "CB SG", "SER": "CB OG", "THR": "CB OG1", "LEU": "CG CD1",
    "VAL": "CB CG1", "ILE": "CG1 CD1", "MET": "CG SD", "LYS": "CE NZ",
    "ARG": "CD CZ", "PRO": "CB CG", "ALA": "CB", "GLY": "CA",
}

RFD3_BACKBONE = ("N", "CA", "C", "O")


def rfd3_residues(pdb_text: str) -> list:
    """The file as residues, in order, with what each one is.

    Kind is decided by what atoms are there rather than by the record name: a
    selenomethionine is HETATM and is protein, and a free amino acid in a
    binding site is a ligand whatever its name is -- but the second is rare
    enough, and the first common enough, that backbone atoms win.
    """
    found: dict = {}
    order: list = []
    for line in atom_lines(pdb_text):
        alt = line[16]
        if alt not in (" ", "A", "1"):
            continue
        key = (line[21], line[22:26], line[26], line[17:20])
        row = found.get(key)
        if row is None:
            try:
                seq = int(line[22:26])
            except ValueError:
                continue
            row = {"chain": line[21], "seq": seq, "icode": line[26].strip(),
                   "name": line[17:20].strip(), "atoms": {}, "elements": {},
                   "hetero": line.startswith("HETATM")}
            row["label"] = f"{row['chain']}{row['seq']}"
            found[key] = row
            order.append(row)
        name = line[12:16].strip()
        element = line[76:78].strip().upper()
        if element in ("H", "D") or (not element and name[:1] == "H"):
            continue
        row["atoms"].setdefault(name, coordinates(line))
        row["elements"].setdefault(name, element or name[:1])
    for row in order:
        atoms = row["atoms"]
        if row["name"] in _RFD3_WATER:
            row["kind"] = "water"
        elif "N" in atoms and "CA" in atoms and "C" in atoms:
            row["kind"] = "protein"
        elif row["name"] in THREE_LETTER.values() and not row["hetero"]:
            row["kind"] = "protein"
        elif row["name"] in _RFD3_NUCLEIC or ("C1'" in atoms and "O3'" in atoms):
            row["kind"] = "nucleic"
        else:
            row["kind"] = "ligand"
    return [row for row in order if row["atoms"]]


def _rfd3_runs(numbers) -> list:
    """[[17, 20], [25, 25]] from residue numbers."""
    runs: list = []
    for number in sorted(set(numbers)):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return runs


def _rfd3_span(chain: str, first: int, last: int) -> str:
    return f"{chain}{first}" if first == last else f"{chain}{first}-{last}"


def rfd3_contig_of(labels) -> str:
    """`A17-20,A25,B3-9` from residue labels, in chain then number order."""
    chains: dict = {}
    for label in labels:
        chains.setdefault(label[0], []).append(int(label[1:]))
    return ",".join(_rfd3_span(chain, *run) for chain, numbers in chains.items()
                    for run in _rfd3_runs(numbers))


_RFD3_KEY = re.compile(r"^([A-Za-z0-9]+?)(-?\d+)(?:-(\d+))?$")


def rfd3_selection_rows(value) -> list:
    """A selection setting as (key, atoms) pairs, however it was written.

    A dict, a list of lines, or text with newlines or semicolons between
    entries -- the panel sends lines, an agent sends whichever it likes, and a
    hand-written job sends upstream's own dict. Atoms is None when nothing was
    said about them, which is not the same as an empty string: `NAI` means all
    of it and `NAI:` means none.
    """
    if value is None or value == "" or value == [] or value == {}:
        return []
    if isinstance(value, dict):
        items = list(value.items())
    else:
        lines = value if isinstance(value, (list, tuple)) else re.split(r"[\n;]", str(value))
        items = []
        for line in lines:
            text = str(line).strip()
            if not text:
                continue
            if ":" in text:
                key, atoms = text.split(":", 1)
                # A custom ligand's name may itself hold a colon (`L:G`), and
                # atom names never do -- so a key that is one letter followed by
                # more text with another colon in it is that.
                items.append((key.strip(), atoms.strip()))
            else:
                # `A10-20, A25` with no atoms is several keys.
                for key in text.split(","):
                    if key.strip():
                        items.append((key.strip(), None))
    out = []
    for key, atoms in items:
        if isinstance(atoms, (list, tuple)):
            atoms = ",".join(str(a).strip() for a in atoms)
        if isinstance(atoms, str):
            atoms = ",".join(part.strip() for part in atoms.split(",") if part.strip())
        for one in str(key).split(","):
            if one.strip():
                out.append((one.strip(), atoms))
    return out


class _Rfd3Input:
    """The file a job sends, as this engine needs to see it.

    Holds the residues, says which are polymer and which are the ligands this
    job is about, moves each ligand to a chain of its own, and resolves a
    selection written in the scene's names into the labels the model will see.
    Problems are collected rather than raised, because a person fixing a job
    would rather be told all four things at once.
    """

    def __init__(self, pdb_text: str, chain_map: dict, wanted, mode: dict,
                 custom: bool = False, ligand_map: dict | None = None):
        self.problems: list = []
        self.mode = mode
        # {where it was written: [keys]} for protein residues named in a protocol
        # that keeps none of the protein. Collected, not appended, so a six-donor
        # site is one sentence rather than six of the same one.
        self.unkept: dict = {}
        self.residues = rfd3_residues(pdb_text or "")
        self.chain_map = {str(k): str(v) for k, v in (chain_map or {}).items() if v}
        self.ligand_map = {str(k): str(v) for k, v in (ligand_map or {}).items() if v}
        self.polymer = [r for r in self.residues if r["kind"] in ("protein", "nucleic")]
        self.by_label: dict = {}
        self.ambiguous: set = set()
        for row in self.polymer:
            if row["label"] in self.by_label:
                self.ambiguous.add(row["label"])
            else:
                self.by_label[row["label"]] = row
        # Upstream split a label into one character of chain and a number that
        # may not be negative. Residues outside that are real and are sent, and
        # cannot be named.
        self.nameless = {row["label"] for row in self.polymer
                         if row["seq"] < 0 or not row["chain"].isalpha()}
        self.chains: dict = {}
        for row in self.polymer:
            self.chains.setdefault(row["chain"], []).append(row)
        self.present = [r for r in self.residues if r["kind"] == "ligand"]
        self.ligands: list = []
        self._choose(wanted, mode)
        taken = set(self.chains)
        # From the end of the alphabet: the model names the chains it builds
        # from A upwards, and a ligand on one of those is refused.
        letters = [c for c in "ZYXWVUTSRQPONMLKJIHG" if c not in taken]
        for index, row in enumerate(self.ligands):
            if index >= len(letters):
                self.problems.append(f"{len(self.ligands)} ligands is more than there are "
                                     f"free chain names for ({len(letters)})")
                break
            row["model_chain"] = letters[index]
            row["model_label"] = f"{letters[index]}1"
            row["model_name"] = f"L:{index}" if custom else row["name"]

    def _choose(self, wanted, mode: dict) -> None:
        need = mode.get("ligand", "none")
        tokens = [t.strip() for t in (wanted if isinstance(wanted, (list, tuple))
                                      else re.split(r"[,\s]+", str(wanted or "")))
                  if str(t).strip()]
        if need == "none":
            if tokens:
                self.problems.append(
                    f"{mode['label'].lower()} does not take a ligand, and this job names "
                    f"{', '.join(tokens)}")
            return
        here = ", ".join(sorted({f"{r['name']} {r['label']}" for r in self.present})) or "none"
        if not tokens:
            if need != "required":
                return
            if not self.present:
                self.problems.append(
                    "this protocol designs around a molecule and the file sent has no ligand "
                    "or ion in it. A crop made without ligands has already dropped it.")
            elif len(self.present) == 1:
                self.ligands = list(self.present)
            else:
                self.problems.append(
                    f"which ligand? The file has {here}. Name one by residue name, or as "
                    "chain and number to mean one copy.")
            return
        for token in tokens:
            match = [r for r in self.present if r["name"].upper() == token.upper()]
            if not match:
                match = [r for r in self.present if r["label"].upper() == token.upper()]
            if not match:
                self.problems.append(f"there is no ligand {token} in the file sent. It has: {here}")
                continue
            self.ligands += [r for r in match if r not in self.ligands]

    # -- names ------------------------------------------------------------

    def shown(self, label: str) -> str:
        """A label as whoever wrote the job would write it."""
        for row in self.ligands:
            if row.get("model_label") == label:
                return f"{row['name']} {row['label']}"
        return label

    def chain_of(self, text: str) -> str:
        if text in self.chain_map:
            return self.chain_map[text]
        return text

    def _missing(self, label: str, where: str) -> None:
        chain, number = label[0], label[1:]
        rows = self.chains.get(chain)
        if not rows:
            self.problems.append(f"{where}: there is no chain {chain} in the file sent "
                                 f"(it has {', '.join(sorted(self.chains)) or 'none'})")
            return
        seqs = [r["seq"] for r in rows]
        self.problems.append(f"{where}: residue {label} is not in the file sent; chain {chain} "
                             f"covers {', '.join(_rfd3_span(chain, *run) for run in _rfd3_runs(seqs))}")

    def expand(self, key: str, where: str, raw: bool = False) -> list:
        """The residues a key names: polymer labels, or ligand rows.

        `raw` is for names that are already the file's own -- a contig, or the
        labels the spec builder wrote -- which must not be translated a second
        time: where the scene's `B` became the file's `C`, the file's `B` is
        something else.
        """
        wanted = key if raw else self.ligand_map.get(key, key)
        match = [r for r in self.ligands
                 if r["name"].upper() == key.upper() or r["label"] == wanted]
        if match:
            return match
        found = _RFD3_KEY.match(key)
        if not found:
            names = ", ".join(sorted({r["name"] for r in self.ligands}))
            if any(r["name"].upper() == key.upper() for r in self.present):
                self.problems.append(f"{where}: {key} is in the file but this job is not about "
                                     f"it; name it as the ligand first")
            else:
                self.problems.append(
                    f"{where}: '{key}' is neither a residue (A56, A56-60) nor a ligand of this "
                    f"job ({names or 'it has none'})")
            return []
        if self.mode.get("id") == "ligand":
            # The protocol sends the molecule and nothing else, so a residue
            # here is not "missing from the file": it was never going to be in
            # it. Said as that, because "it has none" reads as a fault in the
            # structure and sends a person to fix a file that is fine.
            other = [r for r in self.present if r["label"] == wanted]
            if other:
                self.problems.append(
                    f"{where}: {key} is in the file but this job is not about it; name it "
                    f"as the ligand first")
            else:
                self.unkept.setdefault(where, []).append(key)
            return []
        chain = found.group(1) if raw else self.chain_of(found.group(1))
        first = int(found.group(2))
        last = int(found.group(3)) if found.group(3) else first
        if len(chain) != 1 or not chain.isalpha():
            self.problems.append(f"{where}: '{key}' names chain '{chain}', and this model reads "
                                 "a chain as a single letter")
            return []
        if last < first:
            self.problems.append(f"{where}: '{key}' runs backwards")
            return []
        rows = []
        for number in range(first, last + 1):
            label = f"{chain}{number}"
            row = self.by_label.get(label)
            if row is None:
                self._missing(label, where)
                break
            if label in self.ambiguous:
                self.problems.append(
                    f"{where}: {label} is more than one residue in this file (insertion codes), "
                    "and this model tells residues apart by number alone. Renumber the chain.")
                break
            rows.append(row)
        return rows

    def atoms(self, row: dict, text, where: str):
        """Atom names for one residue, resolved against the atoms it has."""
        have = row["atoms"]
        if text is None or str(text).upper() == "ALL":
            return "ALL"
        text = str(text).strip()
        if text == "":
            return ""
        upper = text.upper()
        if upper == "BKBN":
            if row["kind"] != "protein":
                self.problems.append(f"{where}: {row['label']} is {row['kind']}, and BKBN means "
                                     "protein backbone")
                return None
            lost = [a for a in RFD3_BACKBONE if a not in have]
            if lost:
                self.problems.append(f"{where}: {row['label']} is missing {', '.join(lost)}, so "
                                     "its backbone cannot be held")
                return None
            return "BKBN"
        if upper == "TIP":
            names = [a for a in RFD3_TIP.get(row["name"], "").split() if a in have]
            # Proline, alanine and glycine have no tip in upstream's table, and
            # a side chain that was never modelled has none in this file.
            return ",".join(names) if names else self.atoms(row, "BKBN", where)
        names = [part for part in text.split(",") if part]
        lost = [a for a in names if a not in have]
        if lost:
            self.problems.append(
                f"{where}: {row['name']} {row['label']} has no atom called {', '.join(lost)}. "
                f"It has: {', '.join(have)}")
            return None
        return ",".join(dict.fromkeys(names))

    def select(self, value, where: str, whole: bool = True) -> dict:
        """A selection setting as {model label: atoms}."""
        out: dict = {}
        for key, text in rfd3_selection_rows(value):
            if text is None and not whole:
                self.problems.append(f"{where}: name the atoms of {key}; a whole residue "
                                     "means nothing here")
                continue
            for row in self.expand(key, where):
                atoms = self.atoms(row, text, where)
                if atoms is not None:
                    out[row.get("model_label") or row["label"]] = atoms
        return out

    def unkept_problems(self) -> list:
        """One sentence per setting that named protein in a protocol with none.

        The way out is named, because it is the same job: an ion held in place
        with the atoms that coordinate it is `enzyme` or `motif` with the ion as
        the ligand, and both take the pose and the conditions written here
        unchanged. `ligand` is for when nothing of the protein is to be kept.
        """
        out = []
        for where, keys in self.unkept.items():
            keys = list(dict.fromkeys(keys))
            shown = ", ".join(keys[:6]) + (f" and {len(keys) - 6} more" if len(keys) > 6 else "")
            out.append(
                f"{where}: {shown} {'is a protein residue' if len(keys) == 1 else 'are protein residues'}"
                ", and the ligand protocol keeps none of the protein, so a condition here "
                "can only name the ligand. To hold atoms of residues beside a molecule or "
                "ion -- the donors that coordinate it, say -- use `enzyme` (where they fall "
                "in the sequence is left to the model) or `motif` (in the order a contig "
                "gives), with the same ligand and `ligandPose`")
        return out

    def residues_of(self, value, where: str, raw: bool = False) -> list:
        """Polymer labels from a contig-like list, in the order written."""
        labels = []
        for part in _as_list(value):
            for row in self.expand(part, where, raw):
                if "model_label" in row:
                    self.problems.append(f"{where}: {part} is a ligand, and this is about "
                                         "polymer residues")
                    break
                labels.append(row["label"])
        return list(dict.fromkeys(labels))


def rfd3_compress(selection: dict) -> dict:
    """{A1: ALL, A2: ALL, A5: CG} as {A1-2: ALL, A5: CG}.

    For the reader as much as for the model: a hundred-residue target written
    out one key at a time is a page of the same word.
    """
    out: dict = {}
    groups: dict = {}
    for label, atoms in selection.items():
        groups.setdefault((label[0], atoms), []).append(int(label[1:]))
    for (chain, atoms), numbers in groups.items():
        if atoms not in ("ALL", "BKBN", ""):
            for number in numbers:
                out[f"{chain}{number}"] = atoms
            continue
        for first, last in _rfd3_runs(numbers):
            out[_rfd3_span(chain, first, last)] = atoms
    return out


def rfd3_contig_problems(contig: str, view: _Rfd3Input) -> tuple:
    """(problems, kept labels in order, free segments) for a contig string."""
    problems: list = []
    kept: list = []
    free: list = []
    text = str(contig or "").strip()
    if re.search(r"[A-Za-z]\d+-\d+/0\s", text + " ") or re.search(r"\d/[A-Za-z\d]", text):
        return ([f"'{text}' is an RFdiffusion contig. This engine separates everything with "
                 "commas and writes a chain break as its own piece: "
                 "`60-100,/0,A17-131`"], [], [])
    for part in text.split(","):
        part = part.strip()
        if part == "/0":
            continue
        if re.match(r"^\d+(-\d+)?[RD]$", part):
            problems.append(f"contig '{part}' asks for RNA or DNA to be generated, which is "
                            "RFdiffusion3NA and not this model. Nucleic acid can be held here, "
                            "not designed.")
            continue
        if re.match(r"^\d+(-\d+)?$", part):
            first, _, last = part.partition("-")
            if last and int(last) < int(first):
                problems.append(f"contig '{part}' runs backwards")
            free.append((int(first), int(last or first)))
            continue
        rows = view.expand(part, "contig", raw=True)
        kept += [row["label"] for row in rows if "model_label" not in row]
    doubled = sorted({label for label in kept if kept.count(label) > 1})
    if doubled:
        problems.append(f"contig keeps {', '.join(doubled[:4])} more than once")
    return problems, kept, free


def rfd3_symmetry(text) -> tuple:
    """(id, copies) for a symmetry setting; copies is 0 when it is not one."""
    found = re.match(r"^\s*([CD])(\d+)\s*$", str(text or ""), re.I)
    if not found:
        return str(text or "").strip(), 0
    order = int(found.group(2))
    group = found.group(1).upper()
    return f"{group}{order}", order if group == "C" else 2 * order


def rfd3_rotation(axis) -> list:
    """The rotation that puts a direction onto z."""
    length = math.sqrt(sum(float(v) ** 2 for v in axis)) or 1.0
    x, y, z = (float(v) / length for v in axis)
    if z > 0.999999:
        return [[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]]
    if z < -0.999999:
        return [[1.0, 0, 0], [0, -1.0, 0], [0, 0, -1.0]]
    # Rodrigues about (axis x z), which is the shortest way round.
    vx, vy = y, -x
    s = math.sqrt(vx * vx + vy * vy)
    kx, ky = vx / s, vy / s
    c, t = z, 1.0 - z
    return [[t * kx * kx + c, t * kx * ky, s * ky],
            [t * kx * ky, t * ky * ky + c, -s * kx],
            [-s * ky, s * kx, c]]


def _rotate(matrix, point) -> tuple:
    return tuple(sum(matrix[i][j] * point[j] for j in range(3)) for i in range(3))


def _unrotate(matrix, point) -> tuple:
    return tuple(sum(matrix[j][i] * point[j] for j in range(3)) for i in range(3))


def pdb_atom(serial: int, record: str, name: str, resname: str, chain: str,
             seq: int, point, bfactor: float = 0.0, element: str = "") -> str:
    """One PDB line. Atom names start in column 14 unless the element is two
    letters long or the name is four, which is the rule every reader that cares
    about columns relies on to tell a calcium from an alpha carbon."""
    element = (element or name[:1]).upper()
    field = name if len(name) >= 4 or (len(element) == 2 and name.upper().startswith(element)) \
        else " " + name
    return (f"{record:<6}{serial % 100000:5d} {field:<4} {resname:>3} {chain[:1]}{seq:4d}    "
            f"{point[0]:8.3f}{point[1]:8.3f}{point[2]:8.3f}{1.0:6.2f}{bfactor:6.2f}"
            f"          {element:>2}")


def rfd3_input_pdb(view: _Rfd3Input, keep=None, rotation=None, centre=(0, 0, 0)) -> str:
    """The file the model reads: polymer first, then each ligand on its own chain.

    Residue numbers ascend within a chain because upstream refuse a file where
    they do not, and everything the job is not about -- waters, buffer, the
    other three copies of the ion -- is left out rather than left to be ignored.
    """
    out: list = []
    serial = 0

    def emit(row, record, chain, seq, name):
        nonlocal serial
        for atom, point in row["atoms"].items():
            if rotation is not None:
                point = _rotate(rotation, [point[i] - centre[i] for i in range(3)])
            serial += 1
            out.append(pdb_atom(serial, record, atom, name, chain, seq, point,
                                0.0, row["elements"].get(atom, "")))

    for chain, rows in view.chains.items():
        wrote = False
        for row in sorted(rows, key=lambda r: r["seq"]):
            if keep is not None and row["label"] not in keep:
                continue
            emit(row, "HETATM" if row["hetero"] else "ATOM", chain, row["seq"], row["name"])
            wrote = True
        if wrote:
            out.append("TER")
    for row in view.ligands:
        if "model_chain" in row:
            emit(row, "HETATM", row["model_chain"], 1, row["model_name"])
            out.append("TER")
    return "\n".join(out) + "\nEND\n"


def rfd3_plan(spec: dict) -> dict:
    """Everything about a job that can be worked out without the model.

    One function, run in two places and that is the point of it. The server
    runs it before a card is started, so a residue that is not there is a
    sentence rather than a GPU minute; the worker runs it again to get the
    document it hands to the model. `problems` empty means both agree.

        document   upstream's InputSpecification, less the path to the file
        overrides  the Hydra keys that go with it
        pdb        the file, as the model reads it ("" when there is none)
        fixed      {model label: atom names held}, which is what a design is
                   placed back in the scene by
        free       labels whose identity the model may change
        origin     {model label: {atom: scene coordinates}}
        rotation   the turn applied to the file, if any (ring around an axle)
        returns    "design" when chains that are wholly input are left out
    """
    spec = spec or {}
    mode = rfd3_mode_spec(spec.get("mode"))
    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    binder = spec.get("binder") if isinstance(spec.get("binder"), dict) else {}
    run = dict(spec.get("run") or {})
    defaults = mode.get("defaults") or {}
    opt = lambda key: run.get(key) if run.get(key) not in (None, "", [], {}) \
        else defaults.get(key)
    pdb_text = str(target.get("pdb") or "") if mode["target"] != "none" else ""

    view = _Rfd3Input(pdb_text, target.get("chainMap"), target.get("ligand"), mode,
                      custom=bool(run.get("customLigand")),
                      ligand_map=target.get("ligandMap"))
    problems = rfd3_option_problems(run)
    notes: list = []
    low, high = int(binder.get("lengthMin", 0) or 0), int(binder.get("lengthMax", 0) or 0)
    span = f"{low}-{high}" if low else ""
    has_input = bool(view.polymer or view.ligands)
    name = mode["id"]

    picks = [] if name in ("ligand", "monomer", "symmetric") else view.residues_of(
        target.get("picked") or target.get("hotspots") or [], "picked residue", raw=True)
    if mode["target"] == "required" and not has_input:
        problems.append("this protocol needs a structure, and the file sent has nothing "
                        "in it the model can use")

    # ---- symmetry
    sym_text = opt("symmetry") if "symmetry" in (mode.get("groups") or ()) or run.get("symmetry") \
        else ""
    symmetry, copies = ("", 0)
    if sym_text:
        symmetry, copies = rfd3_symmetry(sym_text)
        if copies < 2:
            problems.append(f"symmetry '{sym_text}' is not one this model does: C2, C3 … or "
                            "D2, D3 …, and nothing else")
        elif copies > 24:
            problems.append(f"{symmetry} is {copies} subunits, which is more than anything here "
                            "will hold")
    if name in ("symmetric", "rotor") and not symmetry:
        problems.append("say which symmetry, as C3 or D2")
    if symmetry and name in ("partial", "macrocycle", "redesign"):
        problems.append(f"{mode['label'].lower()} cannot be symmetric in this build")

    # ---- contig
    typed = str(binder.get("contigs") or "").strip()
    contig = ""
    if name in ("binder", "macrocycle", "nucleic", "rotor"):
        contig = typed
        if not contig and (has_input or name != "macrocycle"):
            pieces = [_rfd3_span(chain, *part) for chain, rows in view.chains.items()
                      for part in _rfd3_runs(r["seq"] for r in rows
                                             if r["label"] not in view.nameless)]
            fresh = span or "60-100"
            contig = ",/0,".join(pieces + [fresh] if name == "nucleic" else [fresh] + pieces)
    elif name == "motif":
        contig = typed
        if not contig and picks:
            parts = rfd3_contig_of(picks).split(",")
            gaps = len(parts) + 1
            least = max(0, (low - len(picks)) // gaps)
            most = max(least, -(-(high - len(picks)) // gaps))
            pad = f"{least}-{most}"
            contig = ",".join([pad] + [bit for part in parts for bit in (part, pad)])
    elif name == "redesign":
        contig = typed or ",/0,".join(
            ",".join(_rfd3_span(chain, *part) for part in _rfd3_runs(r["seq"] for r in rows))
            for chain, rows in view.chains.items())
    elif typed and not re.match(r"^\d+(-\d+)?$", typed):
        problems.append(f"{mode['label'].lower()} takes a length and no contig; '{typed}' would "
                        "be ignored"
                        + ("; `motif` is the protocol that threads residues of the file with "
                           "a contig" if name == "ligand" else "")
                        + ("; here their order and spacing are `unindex`, where a number is "
                           "a gap: `A1-66,12,B1-66` keeps two domains whole with twelve "
                           "residues built between them. `motif` takes a contig"
                           if name == "enzyme" else ""))
    kept: list = []
    free_segments: list = []
    if contig:
        bad, kept, free_segments = rfd3_contig_problems(contig, view)
        problems += bad
        if name in ("binder", "nucleic", "rotor", "macrocycle") and not free_segments and not bad:
            problems.append(f"contig '{contig}' builds nothing new")

    # ---- unindexed motif
    unindex = ""
    unindexed: list = []
    if name == "enzyme" or run.get("unindex"):
        unindex = str(run.get("unindex") or "").strip()
        if unindex:
            unindexed = view.residues_of([p for p in _as_list(unindex)
                                          if p != "/0" and not p.isdigit()], "unindexed residues")
            # Back in the model's chain names, spacing left as written.
            pieces = []
            for part in _as_list(unindex):
                if part == "/0" or part.isdigit():
                    pieces.append(part)
                    continue
                rows = [r for r in view.expand(part, "unindexed residues") if "model_label" not in r]
                if rows:
                    pieces.append(_rfd3_span(rows[0]["chain"], rows[0]["seq"], rows[-1]["seq"]))
            unindex = ",".join(pieces)
        else:
            unindexed = picks
            unindex = rfd3_contig_of(picks) if picks else ""
        if name == "enzyme" and not unindexed:
            problems.append("pick the residues of the site: their functional ends are what the "
                            "protein is built around")
        both = sorted(set(unindexed) & set(kept))
        if both:
            problems.append(f"{', '.join(both[:4])} cannot be both in the contig and unindexed")

    # ---- what is held
    held: dict = {}
    motif_atoms = {"tip": "TIP", "backbone": "BKBN", "all": "ALL"}.get(
        str(opt("motifAtoms") or "all"), "ALL")
    vary = set()
    if name == "partial":
        chosen = {label[0] for label in picks} or set(view.chains)
        vary = {r["label"] for r in view.polymer if r["chain"] in chosen}
        for row in view.polymer:
            held[row["label"]] = "" if row["label"] in vary else "ALL"
    elif name == "redesign":
        chosen = set(picks) or {r["label"] for r in view.polymer if r["kind"] == "protein"}
        vary = {label for label in chosen if label in kept}
        for label in kept:
            atoms = view.atoms(view.by_label[label], "BKBN" if label in vary else "ALL",
                               "redesign") if label in view.by_label else None
            if atoms is not None:
                held[label] = atoms
    else:
        for label in kept:
            row = view.by_label.get(label)
            style = motif_atoms if name == "motif" and label in set(kept) else "ALL"
            atoms = view.atoms(row, style, "motif") if row else None
            if atoms is not None:
                held[label] = atoms
        for label in unindexed:
            row = view.by_label.get(label)
            atoms = view.atoms(row, motif_atoms, "motif") if row else None
            if atoms is not None:
                held[label] = atoms
    pose = str(opt("ligandPose") or "fixed")
    for row in view.ligands:
        if "model_label" in row:
            held[row["model_label"]] = "" if pose == "free" else "ALL"
    override = view.select(run.get("fixedAtoms"), "fixed atoms")
    for label, atoms in override.items():
        if label not in held:
            problems.append(f"fixed atoms: {view.shown(label)} is not part of this design, so "
                            "there is nothing to hold")
            continue
        held[label] = atoms
    for label in unindexed:
        if held.get(label) == "":
            problems.append(f"{label} is unindexed with none of its atoms held, so nothing of "
                            "it would reach the model")

    # ---- whose identity may change
    freed = set()
    if name in ("partial", "redesign"):
        freed = set(vary)
    if run.get("unfixedSequence") is not None and str(run.get("unfixedSequence")).strip():
        text = str(run["unfixedSequence"]).strip()
        if text.lower() == "none":
            freed = set()
        else:
            freed = set(view.residues_of(text, "free the sequence of"))
            lost = sorted(label for label in freed if label not in held)
            if lost:
                problems.append(f"free the sequence of: {', '.join(lost[:4])} is not part of "
                                "this design")

    # ---- conditions on atoms
    hotspots = view.select(run.get("hotspotAtoms"), "hotspot atoms")
    auto_hotspots = False
    if not hotspots and mode["hotspots"] in ("required", "optional"):
        for label in view.residues_of(target.get("hotspots") or [], "hotspot", raw=True):
            row = view.by_label[label]
            names = [a for a in RFD3_HOTSPOT.get(row["name"], "").split() if a in row["atoms"]]
            if not names:
                names = [a for a in ("CB", "CA") if a in row["atoms"]][:1]
            hotspots[label] = ",".join(names) if names else "ALL"
            auto_hotspots = True
    if mode["hotspots"] == "required" and not hotspots:
        problems.append("pick the residues to aim at: three to six, on one patch")
    if name == "macrocycle" and view.polymer and not hotspots:
        problems.append("a cyclic peptide against a target needs to know where: pick the "
                        "residues to aim at")
    lost = sorted(label for label in hotspots if label not in held)
    if lost:
        problems.append(f"hotspot {', '.join(lost[:4])} is not in the part of the target being "
                        "sent; widen the crop or fix the contig")
    if len(hotspots) > 12:
        notes.append(f"{len(hotspots)} hotspot residues is a face rather than a patch; upstream "
                     "use three to six")

    buried = view.select(run.get("buried"), "bury")
    partly = view.select(run.get("partiallyBuried"), "partly bury")
    exposed = view.select(run.get("exposed"), "leave exposed")
    seen: dict = {}
    for what, chosen_atoms in (("bury", buried), ("partly bury", partly),
                               ("leave exposed", exposed)):
        for label, atoms in chosen_atoms.items():
            for atom in (atoms.split(",") if atoms not in ("ALL", "BKBN") else [atoms]):
                for other, label2, atom2 in seen.get(label, []):
                    if other != what and (atom == atom2 or "ALL" in (atom, atom2)):
                        problems.append(f"{view.shown(label)} {atom} is asked to be both: "
                                        f"{other}, and {what}")
                seen.setdefault(label, []).append((what, label, atom))
    donors = view.select(run.get("hbondDonor"), "h-bond donors", whole=False)
    acceptors = view.select(run.get("hbondAcceptor"), "h-bond acceptors", whole=False)
    for what, rows in (("bury", buried), ("partly bury", partly), ("leave exposed", exposed),
                       ("h-bond donors", donors), ("h-bond acceptors", acceptors)):
        lost = sorted(label for label in rows if label not in held)
        if lost:
            problems.append(f"{what}: {', '.join(view.shown(l) for l in lost[:4])} is not part "
                            "of this design")

    # ---- the document
    document: dict = {"dialect": 2}
    length = str(run.get("length") or "").strip()
    if length and not re.match(r"^\d+(-\d+)?$", length):
        problems.append(f"total length '{length}' is not a number or a range")
    if contig:
        document["contig"] = contig
    if unindex:
        document["unindex"] = unindex
    if length:
        document["length"] = length
    elif name in ("ligand", "enzyme", "monomer", "symmetric", "motif") or (
            name == "macrocycle" and not contig):
        if span and name != "partial":
            document["length"] = span
    if name in ("ligand", "enzyme", "monomer", "symmetric") and not document.get("length"):
        problems.append("say how long the design should be")
    if name == "partial":
        document.pop("length", None)
        if length:
            problems.append("partial diffusion keeps the length it is given; a length is refused")
        noise = opt("partialT")
        document["partial_t"] = float(noise) if noise not in (None, "") else 5.0
    elif run.get("partialT") not in (None, ""):
        problems.append("the noise setting is the partial diffusion protocol's; switch to it")
    if view.ligands:
        document["ligand"] = ",".join(r["model_label"] for r in view.ligands if "model_label" in r)
    if has_input:
        uneven = {label: atoms for label, atoms in held.items() if atoms != "ALL"}
        if name == "partial":
            kept_atoms = {label: atoms for label, atoms in held.items() if atoms != ""}
            document["select_fixed_atoms"] = rfd3_compress(kept_atoms) if kept_atoms else False
        elif uneven:
            document["select_fixed_atoms"] = rfd3_compress(held)
        if freed:
            document["select_unfixed_sequence"] = rfd3_contig_of(
                [r["label"] for r in view.polymer if r["label"] in freed])
    if hotspots:
        document["select_hotspots"] = rfd3_compress(hotspots)
    for field, rows in (("select_buried", buried), ("select_partially_buried", partly),
                        ("select_exposed", exposed), ("select_hbond_donor", donors),
                        ("select_hbond_acceptor", acceptors)):
        if rows:
            document[field] = rfd3_compress(rows)
    strategy = opt("oriStrategy")
    if strategy == "hotspots" and not hotspots:
        if run.get("oriStrategy"):
            problems.append("the origin cannot come from the hotspots when there are none")
        strategy = None
    if strategy is None and hotspots and name in ("macrocycle", "nucleic"):
        strategy = "hotspots"
    token = run.get("oriToken")
    if token not in (None, "", []):
        numbers = token if isinstance(token, (list, tuple)) else _as_list(token)
        try:
            point = [float(v) for v in numbers]
        except (TypeError, ValueError):
            point = []
        if len(point) != 3 or not all(math.isfinite(v) for v in point):
            problems.append(f"origin at: '{token}' is not three coordinates")
        elif not has_input:
            problems.append("an origin means nothing with no input to place it against")
        else:
            document["ori_token"] = point
    elif strategy and has_input:
        document["infer_ori_strategy"] = strategy
    for key, field in (("nonLoopy", "is_non_loopy"), ("plddtEnhanced", "plddt_enhanced")):
        if opt(key) is not None:
            document[field] = bool(opt(key))
    if name == "macrocycle":
        # Chains are lettered in the order the contig writes them, so the ring is
        # A when the new peptide comes first -- which is how it is written above
        # -- and something else in a contig that was typed.
        letter = "A"
        for part in (contig or "").split(","):
            if part.strip() == "/0":
                letter = chr(ord(letter) + 1)
            elif re.match(r"^\d+(-\d+)?$", part.strip()):
                break
        document["cyclic_chains"] = [letter]

    # ---- symmetry, and the axle
    rotation, centre = None, (0.0, 0.0, 0.0)
    if symmetry and copies >= 2:
        block: dict = {"id": symmetry}
        unsym = str(run.get("unsymMotif") or "").strip()
        if name == "rotor":
            axle = [label for label in kept]
            if not any(view.by_label[label]["kind"] == "protein" for label in axle
                       if label in view.by_label):
                problems.append("the axle has no protein in it. Upstream centre a symmetric "
                                "input on its protein, so nucleic acid alone cannot be one")
            block["is_unsym_motif"] = unsym or rfd3_contig_of(axle)
            block["is_symmetric_motif"] = bool(run.get("symmetricMotif")) \
                if run.get("symmetricMotif") is not None else False
            axis = target.get("axis") if isinstance(target.get("axis"), dict) else {}
            direction = axis.get("direction") or [0, 0, 1]
            rotation = rfd3_rotation(direction)
            points = [p for label in axle if label in view.by_label
                      for p in view.by_label[label]["atoms"].values()]
            centre = tuple(axis.get("point") or (centroid(points) if points else (0, 0, 0)))
            # Upstream move a symmetric input so that its protein's centre of
            # mass is at the origin and then centre again on whatever is held.
            # For an axle that is not symmetric about its own axis those two are
            # not on the axis, so the ring would be built about a line the axle
            # does not turn on. The origin is named instead: the point on the
            # axis level with the protein's centre, in the frame their first
            # centring leaves.
            protein = [_rotate(rotation, [p[i] - centre[i] for i in range(3)])
                       for row in view.polymer if row["kind"] == "protein"
                       for p in row["atoms"].values()]
            if protein and not document.get("ori_token"):
                middle = centroid(protein)
                document["ori_token"] = [round(-middle[0], 3), round(-middle[1], 3), 0.0]
            document.pop("infer_ori_strategy", None)
            if not axis:
                notes.append("no axis was measured, so the ring is built about z through the "
                             "axle's centre")
        else:
            if unsym:
                named = []
                for part in _as_list(unsym):
                    for row in view.expand(part, "leave unsymmetric"):
                        named.append(row)
                block["is_unsym_motif"] = ",".join(
                    [r["model_label"] for r in named if "model_label" in r]
                    + ([rfd3_contig_of([r["label"] for r in named if "model_label" not in r])]
                       if any("model_label" not in r for r in named) else []))
            if has_input:
                block["is_symmetric_motif"] = bool(run.get("symmetricMotif")) \
                    if run.get("symmetricMotif") is not None else True
        document["symmetry"] = block
        per = high or low
        if per:
            notes.append(f"{symmetry} of {span if low != high else low} residues a subunit is "
                         f"{copies * per} residues"
                         + (" in the ring" if name == "rotor" else ""))

    # ---- how it runs
    overrides: list = []
    for option in RFD3_OPTIONS:
        flag = option["flags"][0]
        if flag.startswith(("spec.", "ours.")):
            continue
        value = opt(option["key"])
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        overrides += _render_option(option, value)
    if not any(text.startswith("compile_model=") for text in overrides):
        overrides.append("compile_model=False")
    if symmetry:
        overrides.append("inference_sampler.kind=symmetry")

    # A chain of the input that is wholly held is the thing a design sits
    # against; it is in the scene already and a second copy would only fight
    # with it. A chain with anything built or freed in it is the design.
    context = []
    if not mode.get("subject") or name in ("partial", "redesign"):
        for chain, rows in view.chains.items():
            mine = [r["label"] for r in rows if r["label"] in held]
            if mine and all(held[label] == "ALL" and label not in freed for label in mine):
                context.append(chain)
        if name in ("partial", "redesign") and len(context) == len(view.chains):
            context = []

    # Only what the job is about travels: kept, unindexed, or -- for partial
    # diffusion -- everything.
    # And for a symmetric input, where upstream read the symmetry off every
    # protein chain in the file: trimmed to its motif, a C2 enzyme is one
    # residue and "has no possible symmetry".
    whole = name == "partial" or bool((document.get("symmetry") or {}).get("is_symmetric_motif")
                                      and has_input)
    keep = None if whole else set(kept) | set(unindexed)
    origin = {}
    for row in view.polymer:
        if keep is None or row["label"] in keep:
            origin[row["label"]] = row["atoms"]
    for row in view.ligands:
        if "model_label" in row:
            origin[row["model_label"]] = row["atoms"]
    fixed = {}
    for label, atoms in held.items():
        have = origin.get(label) or {}
        if atoms == "ALL":
            fixed[label] = list(have)
        elif atoms == "BKBN":
            fixed[label] = [a for a in RFD3_BACKBONE if a in have]
        else:
            fixed[label] = [a for a in atoms.split(",") if a]

    problems = list(dict.fromkeys(view.problems + view.unkept_problems() + problems))
    return {
        "mode": name, "problems": problems, "notes": notes,
        "document": document, "overrides": overrides,
        "pdb": rfd3_input_pdb(view, keep, rotation, centre) if has_input and not problems else "",
        "has_input": has_input, "fixed": fixed, "freed": sorted(freed),
        "origin": origin, "rotation": rotation, "centre": centre,
        "context": context, "copies": copies, "symmetry": symmetry,
        "hotspots": hotspots, "auto_hotspots": auto_hotspots,
        "ligands": [{"name": r["name"], "label": r["label"],
                     "model_name": r.get("model_name", r["name"]),
                     "model_label": r.get("model_label", ""), "atoms": list(r["atoms"])}
                    for r in view.ligands],
        "kept": kept, "unindexed": unindexed,
    }


# ------------------------------------------- everything ESM3-open can do
#
# The same contract as the table above -- written once, served to the browser,
# read back by the thing that runs the model -- for a model whose inputs are
# nothing like RFdiffusion's. See the note beside ESM3_MODEL for why.
#
# What a track is: one description of the same protein, position by position.
# ESM3 holds five of them at once and any of them may be partly given and partly
# masked. Giving sequence and asking for structure is folding; giving structure
# and asking for sequence is inverse folding; giving neither and asking for both
# is design. One model, and the protocol is which tracks you fill in.

ESM3_TRACKS = (
    {"id": "sequence", "label": "sequence", "prompt": "text", "generates": True,
     "help": "Amino acids, one letter each, with _ for a position the model "
             "should choose. | separates chains."},
    {"id": "structure", "label": "structure", "prompt": "coordinates", "generates": True,
     "help": "Backbone coordinates. Given as a structure from the scene; "
             "produced as the design itself."},
    {"id": "secondary_structure", "label": "secondary structure", "prompt": "text",
     "generates": True,
     "help": "DSSP's eight states (GHITEBSC) per position, _ where it does not "
             "matter. The cheapest way to ask for a fold shape without drawing one."},
    {"id": "sasa", "label": "solvent accessibility", "prompt": "spans", "generates": True,
     "help": "How exposed each position should be, in square angstroms. Low "
             "values bury a position, high values put it on the surface."},
    {"id": "function", "label": "function", "prompt": "spans", "generates": True,
     "help": "InterPro accessions or keywords over residue ranges, as a "
             "statement about what a stretch of the protein is for."},
)

ESM3_TRACK_IDS = tuple(track["id"] for track in ESM3_TRACKS)

# The decode order each protocol starts from, as `track:steps:temperature`
# strings -- the same form the plan box takes, so what a mode brings with it and
# what a user types are the same thing written the same way.
#
# Sequence before structure, in every plan that does both. The order is not a
# preference: ESM3 conditions each pass on everything decoded before it, so
# deciding the residues first and then asking what they fold into is a different
# question from deciding a shape first and fitting residues to it -- and the
# first is the one whose answer can be checked, because a sequence is what the
# folding check in stage two takes.
ESM3_PLANS = {
    "generate": ("sequence:8:0.7", "structure:8:0.0"),
    "motif": ("sequence:8:0.7", "structure:8:0.0"),
    "inverse": ("sequence:8:0.5",),
    "predict": ("structure:8:0.0",),
    "resample": ("sequence:8:0.7", "structure:8:0.0"),
}


def _esm3_option(key, type="float", group="plan", label=None, help="", **extra):
    """One ESM3 setting. No `flags`: nothing here becomes a command line.

    The browser's control builder reads type, group, label, help and the range
    hints and never looks for flags, so the panel draws these with the same code
    it draws RFdiffusion's with.
    """
    return {
        "key": key, "type": type, "group": group,
        "label": label or key, "help": help, **extra,
    }


ESM3_GROUPS = (
    {"id": "plan", "label": "Decode plan",
     "help": "Which masked tracks to fill in, in what order, and how hard to "
             "work at each. This is the setting with no RFdiffusion equivalent."},
    {"id": "prompt", "label": "Track prompts",
     "help": "What to tell the model about the protein before it starts. Every "
             "one of these is optional, and every one of them narrows what comes "
             "back."},
    {"id": "motif", "label": "Motif",
     "help": "What the picked residues keep. Shape, identity, or both."},
    {"id": "sampling", "label": "Sampling",
     "help": "How the iterative decode is sampled. Temperature at zero makes a "
             "run reproducible from its seed."},
    {"id": "model", "label": "Model",
     "help": "Which weights answer. Only the open model runs locally."},
)

ESM3_OPTIONS = (
    # ------------------------------------------------------------------ plan
    _esm3_option("plan", "list", "plan", "plan",
                 "One decode pass per line, as track:steps:temperature. Steps "
                 "is how many iterations the masked positions of that track are "
                 "filled in over -- one step decodes everything at once, which "
                 "is fast and worse. Leave empty to use the protocol's own plan.",
                 multiline=True, placeholder="sequence:8:0.7\nstructure:8:0.0"),
    _esm3_option("numSteps", "int", "plan", "steps",
                 "Decode steps for a plan line that does not name its own. "
                 "Cannot exceed the number of masked positions, and is clamped "
                 "to it rather than failing.",
                 min=1, max=512, common=True),
    # --------------------------------------------------------------- sampling
    _esm3_option("temperature", "float", "sampling", "temp",
                 "How hot to sample a plan line that does not name its own. "
                 "Zero takes the most likely token every time, which is what "
                 "you want for structure and rarely for sequence.",
                 min=0.0, max=2.0, step=0.05, common=True),
    _esm3_option("topP", "float", "sampling", "top p",
                 "Sample only from the most likely tokens that together carry "
                 "this much probability. Unset leaves the whole distribution.",
                 min=0.0, max=1.0, step=0.05),
    _esm3_option("fraction", "float", "sampling", "resample",
                 "What fraction of the input to mask again before decoding. "
                 "Partial resampling only: this is the dial between a copy of "
                 "the input and something unrelated to it.",
                 min=0.01, max=1.0, step=0.05, modes=("resample",)),
    # ---------------------------------------------------------------- prompts
    _esm3_option("sequencePrompt", "text", "prompt", "sequence",
                 "A sequence with _ where the model should choose. Its length "
                 "sets the design's length and overrides the range above. | "
                 "starts another chain -- the open model was trained on single "
                 "chains, so treat a multi-chain prompt as an experiment rather "
                 "than a protocol.",
                 placeholder="___________MKTAYIAKQ___________"),
    _esm3_option("secondaryStructure", "text", "prompt", "ss8",
                 "One DSSP state per position: G H I T E B S C, and _ for "
                 "unconstrained. Must be as long as the design. This is how to "
                 "ask for a fold -- three helices, a four-strand sheet -- "
                 "without drawing one.",
                 placeholder="__HHHHHHHHHHH____EEEEE__"),
    _esm3_option("sasa", "list", "prompt", "sasa",
                 "Exposure targets, one range per line as first-last:value in "
                 "square angstroms. Burying a stretch is how you ask for a core.",
                 multiline=True, placeholder="12-24:5\n40-48:90"),
    _esm3_option("function", "list", "prompt", "function",
                 "What a stretch is for, one per line as first-last:term. The "
                 "term is an InterPro accession (IPR000719) or a keyword the "
                 "function tokeniser knows.",
                 multiline=True, placeholder="30-70:IPR000719"),
    # ------------------------------------------------------------------ motif
    _esm3_option("keepSequence", "bool", "motif", "keep identity",
                 "Hold the picked residues' own amino acids, as well as their "
                 "shape. Off leaves the model free to rechoose them, which is "
                 "the right answer when the motif is a shape rather than a site.",
                 modes=("motif", "resample")),
    _esm3_option("keepStructure", "bool", "motif", "keep shape",
                 "Hold the picked residues' coordinates. Off asks for a protein "
                 "that has those residues somewhere, in an arrangement of its "
                 "own choosing.",
                 modes=("motif", "resample")),
    # ------------------------------------------------------------------ model
    _esm3_option("variant", "text", "model", "weights",
                 "Which ESM3 weights to load. The open model by name, or a path "
                 "to a local copy of it.",
                 placeholder=ESM3_MODEL),
    _esm3_option("conditionOnCoordinatesOnly", "bool", "model", "coords only",
                 "Condition structure on the coordinates themselves rather than "
                 "on the structure tokens they were encoded to. Slower, and "
                 "closer to the input."),
)

ESM3_OPTIONS_BY_KEY = {option["key"]: option for option in ESM3_OPTIONS}

# The protocols, which here are statements about which tracks are given.
#
#     target     what the job needs from the scene
#     hotspots   whether the picked residues mean anything
#     prompt     which tracks the input structure fills in
#     generates  which tracks come back, for the panel to say so
ESM3_MODES = (
    {"id": "generate", "label": "De novo", "engine": "esm3",
     "help": "Nothing given but a length. The model writes a sequence and then "
             "folds it, so what comes back is a protein rather than a shape "
             "waiting for one.",
     "target": "none", "hotspots": "ignored", "models": ("esm3",),
     "prompt": (), "generates": ("sequence", "structure"),
     "groups": ("plan", "prompt", "sampling", "model"),
     "defaults": {}},
    {"id": "motif", "label": "Motif scaffolding", "engine": "esm3",
     "help": "Keep the residues you picked and build a protein around them. "
             "The ESM3 answer to motif scaffolding: the motif is given on the "
             "sequence and structure tracks and everything else is masked.",
     "target": "required", "hotspots": "required", "models": ("esm3",),
     "prompt": ("sequence", "structure"), "generates": ("sequence", "structure"),
     "groups": ("motif", "plan", "prompt", "sampling", "model"),
     "defaults": {"keepSequence": True, "keepStructure": True}},
    {"id": "inverse", "label": "Inverse folding", "engine": "esm3",
     "help": "A sequence for a backbone you already have. Load a backbone -- "
             "one of RFdiffusion's, or anything else -- pick it, and ask what "
             "sequence folds to it.",
     "target": "required", "hotspots": "optional", "models": ("esm3",),
     "prompt": ("structure",), "generates": ("sequence",), "subject": True,
     "groups": ("plan", "sampling", "prompt", "model"),
     "defaults": {}},
    {"id": "predict", "label": "Structure prediction", "engine": "esm3",
     "help": "A structure for a sequence. Type the sequence into the prompt "
             "below, or pick a structure to take its sequence from.",
     "target": "optional", "hotspots": "ignored", "models": ("esm3",),
     "prompt": ("sequence",), "generates": ("structure",), "subject": True,
     "groups": ("prompt", "plan", "sampling", "model"),
     "defaults": {}},
    {"id": "resample", "label": "Partial resample", "engine": "esm3",
     "help": "Variations on a protein you already have: part of it is masked "
             "again and decoded. The ESM3 counterpart of partial diffusion, and "
             "the dial is the fraction masked.",
     "target": "required", "hotspots": "optional", "models": ("esm3",),
     "prompt": ("sequence", "structure"), "generates": ("sequence", "structure"),
     "subject": True,
     "groups": ("sampling", "plan", "motif", "prompt", "model"),
     "defaults": {"fraction": 0.3, "keepSequence": True, "keepStructure": True}},
)


# Proteina-Complexa's protocols. Three, because that is how many checkpoints
# NVIDIA publishes -- a protein-target model, a ligand-target model and a
# motif/active-site one -- and which checkpoint a job loads is the mode.
#
# The shape of a job here is not RFdiffusion's. There is no backbone handed on
# to be sequenced: the model emits the sequence and every atom in one pass, so
# `generates` is both tracks and stage two is a check rather than a step. And
# the search that makes the published numbers -- best-of-n over an AlphaFold2
# reward -- is off by default here, because that reward needs AF2 parameters
# this deployment does not ship. `single-pass` is what it can honestly run.
PROTEINA_MODES = (
    {"id": "binder", "label": "Binder to a protein", "engine": "proteina",
     "help": "Pick the target residues to aim at and the model writes a binder "
             "against them -- sequence and all atoms at once. The protocol the "
             "phage-display benchmark was run with.",
     "target": "required", "hotspots": "required", "models": ("proteina",),
     "arch": 1, "prompt": (), "generates": ("sequence", "structure"),
     "groups": ("binder", "sampling", "model"),
     "defaults": {"search": "single-pass", "lengthMin": 60, "lengthMax": 120}},
    {"id": "ligand", "label": "Binder to a small molecule", "engine": "proteina",
     "help": "The same thing against a ligand rather than a protein: the "
             "target is the molecule's atoms, taken from the structure you "
             "picked. Needs the ligand checkpoint.",
     "target": "required", "hotspots": "optional",
     "models": ("proteina_ligand",), "arch": 2,
     "prompt": (), "generates": ("sequence", "structure"),
     "groups": ("binder", "sampling", "model"),
     "defaults": {"search": "single-pass", "lengthMin": 60, "lengthMax": 120}},
    {"id": "motif", "label": "Active site scaffolding", "engine": "proteina",
     "help": "Keep the residues you picked -- an active site, a binding motif "
             "-- and build an all-atom protein around them. NVIDIA call this "
             "AME; it is motif scaffolding with the side chains kept.",
     "target": "required", "hotspots": "required",
     "models": ("proteina_ame",), "arch": 2,
     "prompt": ("structure",), "generates": ("sequence", "structure"),
     "subject": True,
     "groups": ("motif", "sampling", "model"),
     "defaults": {"search": "single-pass", "lengthMin": 80, "lengthMax": 160}},
)

# `arch` is which of upstream's two denoiser architectures a protocol's
# checkpoint was trained with, and it is not a detail the model can work out
# for itself: proteinfoundation/proteina.py picks the class at *import* time
# off `USE_V2_COMPLEXA_ARCH` --
#
#     _USE_V2 = os.getenv("USE_V2_COMPLEXA_ARCH", "False") == "True"
#
# with v1 the default and upstream's own note saying to set it for the ligand
# and AME models. So the variable has to be right before the process starts,
# which means it is a property of the protocol rather than of the deployment,
# and it belongs in this table next to the checkpoints it goes with. A ligand
# or motif job started without it builds a v1 network and then loads a v2
# checkpoint into it -- a state_dict mismatch, several hundred lines of key
# names, about an architecture nobody chose.

# Each protocol's two checkpoint filenames, read off PROTEINA_WEIGHTS rather
# than written out again here.
#
# Both files, not just the denoiser. The autoencoder is what turns the model's
# per-residue latent back into a sequence and its side chains, and each variant
# has its own -- `complexa_ae.ckpt` for the protein model, `complexa_ligand_ae`
# for the ligand one. Naming one autoencoder for all three protocols loads a
# decoder trained against a different denoiser, which is the kind of mistake
# that produces output rather than an error.
for _mode in PROTEINA_MODES:
    _pair = PROTEINA_WEIGHTS[_mode["models"][0]]
    _mode["checkpoint"] = _pair["checkpoint"]
    _mode["autoencoder"] = _pair["autoencoder"]
del _mode, _pair

PROTEINA_MODES_BY_ID = {mode["id"]: mode for mode in PROTEINA_MODES}
PROTEINA_DEFAULT_MODE = PROTEINA_MODES[0]["id"]

# The search algorithms the upstream config offers. Only the first runs without
# an AlphaFold2 reward model, so the rest are listed with what they need rather
# than hidden -- the same rule the landscape backends follow.
PROTEINA_SEARCH = (
    {"id": "single-pass", "label": "Single pass", "needs": ""},
    {"id": "best-of-n", "label": "Best of n", "needs": "AF2 parameters"},
    {"id": "beam-search", "label": "Beam search", "needs": "AF2 parameters"},
    {"id": "fk-steering", "label": "FK steering", "needs": "AF2 parameters"},
    {"id": "mcts", "label": "MCTS", "needs": "AF2 parameters"},
)

PROTEINA_SEARCH_BY_ID = {entry["id"]: entry for entry in PROTEINA_SEARCH}

# The settings panel, and the same table the agent reads through
# design_catalogue. Three groups rather than ESM3's five: this engine takes a
# target, a length and a sampling choice, and has no decode plan or track
# prompts to offer.
PROTEINA_GROUPS = (
    {"id": "binder", "label": "Binder",
     "help": "What to design against, and how long to make it. The residues "
             "you pick are the hotspots the model aims at -- the same question "
             "as RFdiffusion's binder protocol, asked of a model trained on "
             "interfaces rather than on single proteins."},
    {"id": "motif", "label": "Motif",
     "help": "The residues to keep, side chains and all. Active-site "
             "scaffolding builds a protein around them rather than against "
             "them."},
    {"id": "sampling", "label": "Sampling",
     "help": "How many candidates the model draws and how they are chosen "
             "between. The published hit rates come from a search this "
             "deployment cannot run -- see `search`."},
    {"id": "model", "label": "Model",
     "help": "Which checkpoint answers. One per protocol, and each is a "
             "separate download."},
)


def _proteina_option(key, type="float", group="sampling", label=None, help="", **extra):
    """One Proteina-Complexa setting. Same shape as ESM3's, for the same reason:
    the panel's control builder reads type, group, label, help and the range
    hints, so these draw with the code that draws the other two engines'."""
    return {"key": key, "type": type, "group": group,
            "label": label or key, "help": help, **extra}


# Only what `ProteinaGenerator.generate` actually puts on the command line.
#
# That restraint is the point. Upstream's config has sixty knobs -- reward
# weights, refinement passes, beam widths -- and offering one that is not passed
# through would be a dial that moves nothing, which is worse than its absence
# because it reads as a setting that did not work.
PROTEINA_OPTIONS = (
    _proteina_option("search", "choice", "sampling", "search",
                     "How candidates are chosen between. `single-pass` draws "
                     "each design once and keeps it, and is the only one this "
                     "deployment can run: the others score candidates with an "
                     "AlphaFold2 multimer reward, and no AF2 parameters are "
                     "published here. Asking for one is refused with that "
                     "reason rather than quietly downgraded -- the search is "
                     "what NVIDIA's published hit rates were measured with, so "
                     "running a single pass under its name would report the "
                     "same field with none of the selection behind it. "
                     "Refinement is off for the same reason.",
                     choices=[entry["id"] for entry in PROTEINA_SEARCH],
                     default="single-pass", common=True),
    _proteina_option("batchSize", "int", "sampling", "batch",
                     "How many designs the model holds on the card at once. "
                     "Upstream's default is 16, which was chosen on an A100 "
                     "with 80 GB; a 24 GB card wants less than that for a large "
                     "target. Lower this first if a run dies with CUDA out of "
                     "memory.",
                     min=1, max=64, default=16),
)


def proteina_describe_options(models_dir=None) -> dict:
    """The Proteina-Complexa catalogue, as the browser and the agent get it."""
    return {
        "modes": [_plain(mode) for mode in PROTEINA_MODES],
        "groups": [dict(group) for group in PROTEINA_GROUPS],
        "options": [_plain(option) for option in PROTEINA_OPTIONS],
        "search": [dict(entry) for entry in PROTEINA_SEARCH],
        "models": list(PROTEINA_WEIGHTS),
        "licence": PROTEINA_LICENCE,
        # Said here rather than only in a refusal, so a reader planning a run
        # knows before submitting one that the cheapest card cannot serve it.
        "min_capability": list(PROTEINA_ARCH),
        "needs_gpu": (f"an Ampere GPU or newer (compute capability "
                      f"{PROTEINA_ARCH[0]}.{PROTEINA_ARCH[1]}+). NVIDIA tested "
                      f"on an A100; the cheapest instance type here is a Turing "
                      f"T4 and cannot run it at all."),
    }


def proteina_mode_spec(name) -> dict:
    return PROTEINA_MODES_BY_ID.get(str(name or PROTEINA_DEFAULT_MODE),
                                    PROTEINA_MODES_BY_ID[PROTEINA_DEFAULT_MODE])


def proteina_input_spec(pdb: str) -> str:
    """Which residues of the target the model is shown, in its own notation.

    `A1-115`, or `A12-157,B12-157,C12-157` across chains, or
    `A1-175,A298-343` when one chain arrives in pieces. Read off the file
    rather than asked for, because the file is already a crop -- proteinCAD
    hands the worker the picked neighbourhood, not the whole structure, and a
    range typed by hand would be a second description of it that could disagree.

    Gaps matter. A crop is discontiguous by construction, and collapsing it to
    first-to-last would tell the model there is protein in the hole.
    """
    runs: list = []
    for line in atom_lines(pdb):
        chain = line[21] if len(line) > 21 else " "
        try:
            number = int(line[22:26])
        except ValueError:
            continue
        if runs and runs[-1]["chain"] == chain and number in (runs[-1]["last"],
                                                              runs[-1]["last"] + 1):
            runs[-1]["last"] = number
            continue
        if any(run["chain"] == chain and run["first"] <= number <= run["last"]
               for run in runs):
            continue                      # an out-of-order atom inside a run
        runs.append({"chain": chain, "first": number, "last": number})
    return ",".join(f"{run['chain']}{run['first']}-{run['last']}" for run in runs)


def proteina_target_dict(spec: dict, task: str, pdb_path) -> dict:
    """The one entry of `target_dict_cfg` this job is.

    Upstream ships a dictionary of named targets -- `02_PDL1` and the rest --
    and the pipeline is pointed at one by name. proteinCAD's targets are
    whatever the person picked a minute ago, so the dictionary is written per
    job with a single entry in it and the name is the job's.

    `hotspot_residues` is handed over unchanged: upstream writes a hotspot as
    `"A33"`, chain then number, which is exactly what `spec.target.hotspots`
    already holds. Worth saying out loud, because a translation layer here
    would be a place for an off-by-one between two identical formats to live.
    """
    target = spec.get("target") or {}
    binder = spec.get("binder") or {}
    mode = proteina_mode_spec(spec.get("mode"))
    low = int(binder.get("lengthMin") or mode["defaults"]["lengthMin"])
    high = int(binder.get("lengthMax") or mode["defaults"]["lengthMax"])
    return {"target_dict_cfg": {task: {
        "source": "proteincad",
        "target_filename": Path(str(pdb_path)).stem,
        "target_path": str(pdb_path),
        "target_input": proteina_input_spec(target.get("pdb") or ""),
        "hotspot_residues": [str(spot) for spot in (target.get("hotspots") or []) if spot],
        "binder_length": [min(low, high), max(low, high)],
        # Upstream uses this to pull a reference structure for scoring. There
        # is no PDB entry for something designed in this session, and claiming
        # one would score the job against a different protein.
        "pdb_id": None,
    }}}


def proteina_arch_problem(capability=None) -> str:
    """Why this GPU cannot run Proteina-Complexa, or "" if it can.

    NVIDIA's model card says Ampere, tested on A100. The cheapest machine on
    offer is a g4dn, which is Turing -- so for that one the honest answer is
    that the job cannot run at all, and it is worth saying before a queue slot
    and a container start are spent finding out.

    The comparison itself is engine_arch_problem's, not a second copy of it.
    What this adds is reading the capability off the card when nobody passed
    one, and saying what to do about it -- which is now a choice at the Start
    button rather than a redeploy.
    """
    if capability is None:
        try:
            import torch                                   # noqa: PLC0415
            if not torch.cuda.is_available():
                return ("Proteina-Complexa needs a GPU and this worker has none.")
            capability = torch.cuda.get_device_capability()
        except Exception as error:                          # noqa: BLE001
            return f"could not read the GPU's architecture: {error}"
    problem = engine_arch_problem("proteina", capability)
    if not problem:
        return ""
    newer = ", ".join(gpu["id"] for gpu in GPUS
                      if not engine_arch_problem("proteina", gpu.get("capability")))
    advice = (f"Retire this machine and start a {newer} instead -- the GPU is chosen "
              f"at the Start button, and nothing needs redeploying."
              if newer else
              "No instance type this deployment offers is new enough; the catalogue "
              "is GPUS in colab_worker.py.")
    return (f"{problem} NVIDIA's model card says Ampere. "
            f"{advice} The other engines are unaffected.")


# `subject` above marks the protocols where the structure the job carries *is*
# the thing being redesigned, rather than something the design sits against.
#
# The difference only shows up in stage two, and it shows up as a silent wrong
# answer: a sequence-design job is built by joining the design to the target it
# was run against, which is right for a binder and duplicates the molecule for
# an inverse-folding run -- ProteinMPNN would then design one protein in the
# presence of a second copy of itself, which is a different and much easier
# question than the one being asked.

ESM3_MODES_BY_ID = {mode["id"]: mode for mode in ESM3_MODES}
ESM3_DEFAULT_MODE = ESM3_MODES[0]["id"]

# Which generator draws the backbone. `kind` already says which stage a job is;
# this says which model answers stage one, and stage two does not have or need
# one -- a backbone is a backbone whichever model drew it, which is what lets an
# ESM3 design go through the same sequence design and folding check.
ENGINES = (
    {"id": "rfdiffusion", "label": "RFdiffusion",
     "help": "Denoises coordinates against the residues you picked. The binder "
             "protocol, and five others.",
     "kinds": ("binder",), "models": ("rfdiffusion",)},
    {"id": "esm3", "label": "ESM3-open",
     "help": "A masked generative model over sequence, structure, secondary "
             "structure, exposure and function. Writes sequence and structure "
             "together.",
     "kinds": ("binder",), "models": ("esm3",)},
    {"id": "proteina", "label": "Proteina-Complexa",
     "help": "Flow matching from noise to a finished binder: sequence and "
             "every atom together, against a target you pick. The only engine "
             "here that is trained on interfaces rather than on single "
             "proteins, and the only one that needs an Ampere GPU.",
     "kinds": ("binder",), "models": ("proteina",),
     # The floor, as a compute capability. Read by engine_arch_problem below,
     # which is the one place the comparison happens -- so an engine with a
     # hardware requirement is this key and nothing else, and the panel, the
     # agent and the worker all refuse the same jobs for the same reason.
     "min_capability": PROTEINA_ARCH},
    {"id": "rfdiffusion_aa", "label": "RFdiffusionAA",
     "help": "The all-atom RFdiffusion: denoises a protein around a ligand "
             "that is in the file -- a cofactor, a nucleotide, a metal ion -- "
             "with the ligand's own atoms present at every step. RFdiffusion3 "
             "does this too, with side chains and several ligands, and is the "
             "one to reach for first. Runs on any card the others do; what it "
             "will not do is symmetry.",
     "kinds": ("binder",), "models": ("rfdiffusion_aa",)},
    {"id": "rfdiffusion3", "label": "RFdiffusion3",
     "help": "All-atom diffusion, and the broadest engine here: protein, "
             "ligand, metal, DNA and RNA can all be conditioned on, atom by "
             "atom. Designs side chains as well as backbone. The only one that "
             "builds a symmetric ring around an axle that is not symmetric, "
             "and the only one a Mac can run.",
     "kinds": ("binder",), "models": ("rfdiffusion3",)},
)

ENGINES_BY_ID = {engine["id"]: engine for engine in ENGINES}
DEFAULT_ENGINE = ENGINES[0]["id"]


# ------------------------------------------------------------- the hardware
#
# Which cards a deployment may put a job on. One entry per instance type, and
# the entry is the whole of what the rest of the system knows about it: the
# panel draws this, the agent reads it, the IAM policy in the CDK stack is
# built from the ids, and engine_arch_problem compares against `capability`.
#
# Adding a type is adding an entry here and redeploying. Nothing else has a
# list of instance types in it, deliberately -- a second list is how an option
# appears in a menu that IAM then refuses, which is a button that does nothing
# and a support question an hour later.
#
# `usd_per_hour` is the us-east-1 on-demand rate at the time of writing, and it
# is here to be compared rather than to be believed: AWS changes prices, other
# regions differ, and nothing bills from this number. It exists so that the
# panel can say which of two machines is the expensive one, which is the
# question somebody actually has in front of the button.
GPUS = (
    {"id": "g4dn.xlarge", "label": "g4dn.xlarge", "gpu": "NVIDIA T4",
     "capability": (7, 5), "vram_gb": 16, "ram_gb": 16, "vcpus": 4,
     "nvme_gb": 125, "usd_per_hour": 0.526,
     "help": "Turing, and the cheapest card that runs RFdiffusion at all. "
             "Fine for everything here except Proteina-Complexa, which needs "
             "a newer architecture than this one has."},
    {"id": "g6.xlarge", "label": "g6.xlarge", "gpu": "NVIDIA L4",
     "capability": (8, 9), "vram_gb": 24, "ram_gb": 16, "vcpus": 4,
     "nvme_gb": 250, "usd_per_hour": 0.8048,
     "help": "Ada: about half as much again per hour, 24 GB of card instead "
             "of 16, and new enough to run every engine here including "
             "Proteina-Complexa."},
)

GPUS_BY_ID = {gpu["id"]: gpu for gpu in GPUS}

# The one started when nobody says otherwise: the cheapest, which is also the
# one every deployment of this has had until now. First in the tuple rather
# than named separately, so the list cannot be reordered into a surprise.
DEFAULT_GPU = GPUS[0]["id"]


# --------------------------------------------------------- machines with no card
#
# Stage three does not need a GPU. PLACER chooses cuda, mps or cpu for itself,
# its weights are in its own checkout, and `PlacerGenerator.problems()` reports
# a missing card as a note about speed rather than as a reason to refuse. Until
# these entries existed that was true of the model and untrue of the
# deployment: the hosted side had one shape of machine, so scoring a site meant
# paying for a card to do arithmetic it does not need.
#
# Read `help` before reaching for one. These are cheaper per hour and much
# slower per model, and for PLACER the arithmetic comes out *against* them: a
# fifty-model ensemble is about two minutes on a T4 and about fifty on eight
# cores, so the card costs a few cents where this costs thirty. What a CPU
# machine is actually for is the two cases a cheaper card cannot cover --
# there is no card to be had (every zone out of g4dn, or an account whose G
# quota is already spoken for), or there is one and it is busy designing,
# which is the bottleneck a campaign actually hits.
#
# Same shape as the entries above, minus the three fields that are about a
# card: no `capability`, no `vram_gb`, no `gpu`. `has_gpu` below is the one
# place that difference is read.
CPUS = (
    {"id": "c7i.2xlarge", "label": "c7i.2xlarge",
     "ram_gb": 16, "vcpus": 8, "nvme_gb": 0, "usd_per_hour": 0.357,
     "help": "Eight vCPUs and no card at all, so stage three and nothing "
             "else. About a minute a PLACER model against a second or two on "
             "a card: the machine for when no card is free, not the cheap way "
             "to score a site."},
    {"id": "c7i.4xlarge", "label": "c7i.4xlarge",
     "ram_gb": 32, "vcpus": 16, "nvme_gb": 0, "usd_per_hour": 0.714,
     "help": "Sixteen vCPUs: twice the price of the 2xlarge and roughly "
             "twice as quick through an ensemble. Stage three only, like "
             "every machine with no card in it."},
)

CPUS_BY_ID = {cpu["id"]: cpu for cpu in CPUS}

# The CPU machine started when nobody says otherwise. The cheapest, for the
# same reason as above.
DEFAULT_CPU = CPUS[0]["id"]

# Every machine this build knows how to be, cards and no cards together. The
# IAM policy in the CDK stack is built from these ids and `cloud_api` refuses
# anything outside the same list, so this is still the one list of instance
# types in the project -- it has two halves now because the halves differ in
# what they can run, not in who decides they exist.
MACHINES = GPUS + CPUS

MACHINES_BY_ID = {machine["id"]: machine for machine in MACHINES}


def gpu_spec(instance_type) -> dict:
    """The catalogue entry for a *card*, or {} for anything else.

    Anything else includes a CPU machine, deliberately: this is what the
    capability comparisons read, and a machine with no card has no capability
    rather than a low one.
    """
    return GPUS_BY_ID.get(str(instance_type or "").strip(), {})


def machine_spec(instance_type) -> dict:
    """The catalogue entry for an instance type of either kind, or {}."""
    return MACHINES_BY_ID.get(str(instance_type or "").strip(), {})


def has_gpu(instance_type) -> bool:
    """Is there a card in this machine?

    The one place the two halves of the catalogue are told apart. A type this
    build has never heard of answers False, which is the safe way round: the
    callers use this to decide whether to promise a card, and promising one
    that may not be there is how a job gets four minutes of boot and then a
    failure.
    """
    return str(instance_type or "").strip() in GPUS_BY_ID


def engine_arch_problem(engine_id, capability) -> str:
    """Why this engine cannot run on a card of this compute capability.

    "" when it can, including when the capability is unknown -- an empty
    answer from the metadata service is not evidence that a job will fail, and
    refusing a run on a guess is worse than letting the worker find out.
    """
    engine = ENGINES_BY_ID.get(str(engine_id or ""))
    floor = (engine or {}).get("min_capability")
    if not floor or not capability:
        return ""
    if tuple(capability) >= tuple(floor):
        return ""
    have = ".".join(str(part) for part in capability)
    want = ".".join(str(part) for part in floor)
    return (f"{engine['label']} needs a GPU of compute capability {want} or newer, "
            f"and this one reports {have}.")


# What to do about a card that ran out of room. Two answers, and the second
# one only became an answer when the machine stopped being a fixed shape:
# asking for less, and asking for a bigger card. Built from the catalogue so
# it names a type somebody can actually pick rather than a type this file
# happened to know about when it was written.
_ROOMIEST = max(GPUS, key=lambda gpu: gpu["vram_gb"])
OUT_OF_MEMORY = (
    "The GPU ran out of memory — reduce the crop radius or the binder length, "
    f"or run it on a bigger card. The largest this build offers is "
    f"{_ROOMIEST['id']} ({_ROOMIEST['gpu']}, {_ROOMIEST['vram_gb']} GB); on a hosted "
    "deployment that is the menu beside Start, after retiring this machine."
)


# Why no engine runs on a machine with no card. Every engine here draws a
# backbone with a diffusion or flow model and every one of them wants a GPU --
# so this is a property of the machine rather than of the engine, and it is
# one sentence rather than three paraphrases of it.
NO_CARD_HERE = (
    "this machine has no GPU at all. Every backbone generator here needs one; "
    "a machine with no card runs stage three (PLACER), which is the only stage "
    "that does not."
)


def image_engine_problem(engine_id: str) -> str:
    """Why the model image on a machine cannot run an engine it lists.

    The second half of the question `machine_engine_problems` answers. The
    first half is the card: too old an architecture, or no card at all. This
    half is the image, and it was not being asked at all.

    A machine runs two things built by two different commands. `cdk deploy`
    ships this file to the Lambda and to the machine's host process; only
    `deploy/aws/worker/build.sh image` replaces the container the model runs
    in. So the catalogue the panel draws can list an engine the image has never
    heard of -- and did: RFdiffusionAA was in the menu, the weights were
    published, the panel said ready, and the image was built before the engine
    existed. The job was accepted, a card was started, 1.3 GB was downloaded
    and the container refused it for the absence of a checkpoint belonging to a
    different engine entirely.
    """
    engine = ENGINES_BY_ID.get(str(engine_id or ""))
    label = engine["label"] if engine else str(engine_id)
    return (f"the model image on this machine cannot run {label}. The image is built "
            "by its own command and `cdk deploy` does not replace it, so it can be "
            "older than the catalogue this menu is drawn from -- or built without "
            "this model on purpose, which is what `WITHOUT=` does. Replace it with "
            "`deploy/aws/worker/build.sh image`, then let this machine idle off so "
            "the next one pulls it. Nothing submitted now will run.")


def image_engine_problems(image_engines) -> dict:
    """Which engines a machine's model image does not have, keyed by id.

    Empty or None is no evidence rather than no engines: an image too old to
    answer `--report`, or a probe that could not run, must not grey the whole
    panel. Only a list that came back and leaves an engine out is a reason --
    the same rule `machine_engine_problems` applies to an instance type it has
    never heard of.
    """
    have = {str(name).strip() for name in (image_engines or []) if str(name).strip()}
    if not have:
        return {}
    return {engine["id"]: image_engine_problem(engine["id"])
            for engine in ENGINES if engine["id"] not in have}


def machine_engine_problems(instance_type, image_engines=None) -> dict:
    """Which engines this machine cannot run, and why.

    Keyed by engine id; engines that run are absent rather than empty, so a
    caller can ask `if engine in problems` and the panel can grey exactly the
    rows it has a reason for.

    Four answers, not two. A card too old for an engine refuses that engine; a
    machine with no card refuses all of them, which is the whole of what makes
    a CPU machine safe to offer beside the cards -- the panel greys the
    engines, the agent is told why, and nothing has to know what a c7i is. An
    engine the machine's model image does not have refuses that engine, which
    is the half of this that was missing. And a type this build has never
    heard of answers {}: no catalogue entry is no evidence, and refusing a job
    on a guess is worse than letting the worker find out.

    `image_engines` is what the image said it can run, from `--report`, and the
    same rule applies to it: empty or None is no evidence -- an image too old
    to be asked, or a probe that failed -- and nothing is greyed on it. Only a
    list that came back and does not contain an engine is a reason.
    """
    if instance_type and str(instance_type).strip() in CPUS_BY_ID:
        return {engine["id"]: NO_CARD_HERE for engine in ENGINES}
    spec = gpu_spec(instance_type)
    if not spec:
        return {}
    arch = {}
    for engine in ENGINES:
        why = engine_arch_problem(engine["id"], spec.get("capability"))
        if why:
            arch[engine["id"]] = why
    # The card's reason wins where both apply: a newer image will not make an
    # engine run on an architecture that cannot run it, and sending somebody to
    # rebuild for that would cost them half an hour to arrive back here.
    return {**image_engine_problems(image_engines), **arch}


def engine_of(spec) -> str:
    """Which backbone generator this job is for.

    Absent means RFdiffusion, because every spec written before there was a
    second engine is one of its jobs and has to keep running unchanged.
    """
    name = str((spec or {}).get("engine") or "").strip().lower()
    return name if name in ENGINES_BY_ID else DEFAULT_ENGINE


# The stages that run without a card, by `kind`. Two entries. PLACER will run on
# anything, and RPXDock is a search in C++ that has no use for a card at all.
# Stage one is a diffusion or flow model and stage two is ESMFold, both of which
# want a GPU and neither of which is worth an hour of CPU to find that out again.
#
# Keyed on `kind` rather than on anything finer on purpose. A stage-two job
# can be asked to score the site of every design it makes -- which runs PLACER
# -- and it still needs a card for the folding either side of it, so the
# presence of PLACER in a job is not the question. Which stage it is, is.
CPU_KINDS = ("placer", "dock")


def kind_of(spec) -> str:
    """Which stage this job is. Absent means stage one, which is what every
    spec written before `kind` existed is."""
    return str((spec or {}).get("kind") or "binder").strip().lower()


def needs_gpu(spec) -> bool:
    """Does this job need a card, or will any machine do?

    The one answer to that question, read by the hosted API to pick a queue,
    by the worker to refuse what it cannot run, and by the panel and the agent
    to say which machine a job is waiting for. A spec this build does not
    recognise needs a card: that is the answer that cannot strand a job on a
    machine that will never be able to run it.
    """
    return kind_of(spec) not in CPU_KINDS


def esm3_mode_spec(name) -> dict:
    return ESM3_MODES_BY_ID.get(str(name or ESM3_DEFAULT_MODE),
                                ESM3_MODES_BY_ID[ESM3_DEFAULT_MODE])


def modes_for_engine(name) -> tuple:
    """The protocol table belonging to one engine."""
    if name == "esm3":
        return ESM3_MODES
    if name == "proteina":
        return PROTEINA_MODES
    if name == "rfdiffusion_aa":
        return RFAA_MODES
    if name == "rfdiffusion3":
        return RFD3_MODES
    return RFDIFFUSION_MODES


def mode_spec_for(spec) -> dict:
    """The mode entry for a spec, from whichever engine's table owns it.

    The tables share some ids -- `motif` means motif scaffolding in three of
    them and `ligand` means two different things -- so which table is read is
    decided by the engine and never by the id.
    """
    engine = engine_of(spec)
    if engine == "esm3":
        return esm3_mode_spec((spec or {}).get("mode"))
    if engine == "proteina":
        return proteina_mode_spec((spec or {}).get("mode"))
    if engine == "rfdiffusion_aa":
        return rfaa_mode_spec((spec or {}).get("mode"))
    if engine == "rfdiffusion3":
        return rfd3_mode_spec((spec or {}).get("mode"))
    return mode_spec((spec or {}).get("mode"))


# ---------------------------------------------------- the plan, as a plan

SS8_STATES = "GHITEBSC"


def parse_plan_step(text: str, defaults: dict | None = None) -> dict:
    """One `track:steps:temperature` line, as a dict.

    Steps and temperature may be left off and are filled in from the run's own
    defaults, which is what makes a bare `structure` a usable line.
    """
    defaults = defaults or {}
    parts = [part.strip() for part in str(text).split(":")]
    track = parts[0]
    if track not in ESM3_TRACK_IDS:
        raise ValueError(f"'{track}' is not a track: {', '.join(ESM3_TRACK_IDS)}")
    step = {"track": track}
    if len(parts) > 1 and parts[1]:
        step["num_steps"] = int(float(parts[1]))
    elif defaults.get("numSteps"):
        step["num_steps"] = int(defaults["numSteps"])
    else:
        step["num_steps"] = 8
    if len(parts) > 2 and parts[2]:
        step["temperature"] = float(parts[2])
    elif defaults.get("temperature") is not None:
        step["temperature"] = float(defaults["temperature"])
    if len(parts) > 3:
        raise ValueError(f"'{text}' has more than track:steps:temperature in it")
    if step["num_steps"] < 1:
        raise ValueError(f"'{text}' asks for fewer than one step")
    if step.get("temperature", 0) < 0:
        raise ValueError(f"'{text}' asks for a negative temperature")
    return step


def esm3_plan(spec: dict) -> list:
    """The decode passes this job will actually make, in order.

    Resolved here rather than in the model script so that the panel can show it,
    the validator can reject it, and the job can record what it did -- the same
    reason RFdiffusion's command line is built on this side.
    """
    run = (spec or {}).get("run") or {}
    mode = esm3_mode_spec((spec or {}).get("mode"))
    written = _as_list(run.get("plan") or [])
    lines = written or ESM3_PLANS.get(mode["id"]) or ESM3_PLANS["generate"]
    return [parse_plan_step(line, run) for line in lines]


def _spans(values, what: str, numeric: bool) -> list:
    """`first-last:value` lines, as (first, last, value).

    Shared by the exposure and function prompts because they are the same
    shape: a residue range, and something to say about it.
    """
    out = []
    for entry in _as_list(values):
        head, _, tail = str(entry).partition(":")
        if not tail.strip():
            raise ValueError(f"{what} '{entry}' needs first-last:value")
        first, dash, last = head.partition("-")
        try:
            low = int(first)
            high = int(last) if dash else low
        except ValueError:
            raise ValueError(f"{what} '{entry}' does not start with a residue range") from None
        if low < 1 or high < low:
            raise ValueError(f"{what} '{entry}' is not a usable range")
        value = tail.strip()
        if numeric:
            try:
                value = float(value)
            except ValueError:
                raise ValueError(f"{what} '{entry}' needs a number after the colon") from None
            if value < 0:
                raise ValueError(f"{what} '{entry}' cannot be negative")
        out.append((low, high, value))
    return out


def esm3_option_problems(run: dict) -> list:
    """Whatever would be rejected, said before the weights are loaded.

    Loading ESM3 is most of a minute, and a prompt that is one position too long
    for the design fails after it -- inside the tokeniser, naming a tensor
    shape. Every check here is one of those, moved forward.
    """
    problems = []
    for key, value in (run or {}).items():
        option = ESM3_OPTIONS_BY_KEY.get(key)
        if option is None or value is None or value == "":
            continue
        kind = option["type"]
        if kind in ("int", "float"):
            try:
                number = float(value)
            except (TypeError, ValueError):
                problems.append(f"{option['label']}: '{value}' is not a number")
                continue
            low, high = option.get("min"), option.get("max")
            if low is not None and number < low:
                problems.append(f"{option['label']} cannot be below {low}")
            if high is not None and number > high:
                problems.append(f"{option['label']} cannot be above {high}")

    for line in _as_list((run or {}).get("plan") or []):
        try:
            parse_plan_step(line, run or {})
        except ValueError as error:
            problems.append(f"plan: {error}")

    ss8 = str((run or {}).get("secondaryStructure") or "").strip().upper()
    if ss8:
        bad = sorted({c for c in ss8 if c not in SS8_STATES + "_"})
        if bad:
            problems.append(f"ss8: '{''.join(bad)}' is not one of {SS8_STATES} or _")

    sequence = str((run or {}).get("sequencePrompt") or "").strip().upper()
    if sequence:
        allowed = set(THREE_LETTER) | {"_", "|", "X"}
        bad = sorted({c for c in sequence if c not in allowed})
        if bad:
            problems.append(f"sequence prompt: '{''.join(bad)}' is not an amino acid, _ or |")
        if ss8 and len(ss8) != len(sequence.replace("|", "")):
            problems.append(f"ss8 is {len(ss8)} long and the sequence prompt is "
                            f"{len(sequence.replace('|', ''))} — they describe the same positions")

    for key, what, numeric in (("sasa", "sasa", True), ("function", "function", False)):
        try:
            _spans((run or {}).get(key) or [], what, numeric)
        except ValueError as error:
            problems.append(str(error))

    return problems


def esm3_describe_options(models_dir=None) -> dict:
    """The ESM3 catalogue, as the browser gets it."""
    return {
        "modes": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in mode.items()}
                  for mode in ESM3_MODES],
        "groups": [dict(group) for group in ESM3_GROUPS],
        "options": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in option.items()}
                    for option in ESM3_OPTIONS],
        "tracks": [dict(track) for track in ESM3_TRACKS],
        "plans": {mode: list(plan) for mode, plan in ESM3_PLANS.items()},
        "models": ["esm3"],
        "licence": ESM3_LICENCE,
        "default_model": ESM3_MODEL,
    }


class RFdiffusionGenerator(Generator):
    """Runs RFdiffusion's inference script over the spec.

    The spec already carries everything the CLI needs: a cropped target in the
    scene's coordinates, hotspot residues, and a contig string with the binder
    length range. Check the flag names against the version you installed -- they
    have moved between releases.
    """

    name = "rfdiffusion"

    def __init__(self, repo: str, python: str = sys.executable, extra: list | None = None,
                 binder_defaults: bool = True):
        self.repo = Path(repo)
        self.python = python
        self.extra = extra or []
        self.binder_defaults = binder_defaults
        self._report: dict | None = None
        # Deliberately not fatal. If this process exits, the tunnel is left with
        # nothing behind it and the app sees an opaque gateway error instead of
        # the actual problem. Better to serve, and report it properly.
        if not (self.repo / "scripts" / "run_inference.py").is_file():
            print(f"! no RFdiffusion at {self.repo} — jobs will fail until it is installed",
                  flush=True)

    def report(self) -> dict | None:
        """The last preflight, or None if none has finished yet.

        /health uses this rather than diagnose(): a probe imports torch, dgl and
        RFdiffusion and takes the better part of a minute, and a liveness check
        that hangs for a minute is worse than useless -- it makes a working
        worker look dead.
        """
        return self._report

    def diagnose(self) -> dict:
        """Preflight: the things that make run_inference.py exit 1 immediately.

        Packages are probed in `self.python` with RFdiffusion's own paths in
        place, so this reports on the environment that will really run the model
        rather than on whatever the worker happens to be running under.

        Always fresh. That is what lets a pip install in another Colab cell take
        effect on the next design without restarting the worker -- and so
        without changing the tunnel URL or the token.
        """
        models = self.repo / "models"
        weights = sorted(p.name for p in models.glob("*.pt")) if models.is_dir() else []
        report = {
            "repo": str(self.repo),
            "interpreter": self.python,
            "script": (self.repo / "scripts" / "run_inference.py").is_file(),
            "models_dir": models.is_dir(),
            "weights": weights,
        }
        report.update(probe(self.python, self.repo))

        problems = []
        if report.get("error"):
            problems.append(report["error"])
        if not report["script"]:
            problems.append(f"no RFdiffusion checkout at {self.repo} — "
                            "run: python colab_worker.py setup")
        if not weights:
            problems.append("no .pt weights in models/ — run: python colab_worker.py setup")
        if not report.get("cuda"):
            problems.append("no CUDA device — set Runtime > Change runtime type > GPU")

        # Collapse the import failures. On an unbuilt environment every one of
        # them fails at once, and eleven ModuleNotFoundErrors in the app's error
        # panel bury the single instruction that fixes all of them.
        modules = report.get("modules") or {}
        broken = {name: state for name, state in modules.items() if state != "ok"}
        if broken and len(broken) == len(modules):
            problems.append("none of RFdiffusion's dependencies are importable — "
                            "run: python colab_worker.py setup")
        elif broken:
            for name, state in list(broken.items())[:3]:
                problems.append(f"cannot import {name} ({state})")
            problems.append("run: python colab_worker.py setup — it installs these "
                            "and reports anything it cannot fix")

        report["problems"] = problems
        self._report = report
        return report

    @staticmethod
    def check_against_target(pdb_text: str, contigs: str, hotspots: list,
                             separator: str = "/", engine: str = "RFdiffusion") -> list:
        """Do the contigs and hotspots describe the file being sent with them?

        `separator` is RFdiffusionAA's. The two share a contig parser by
        descent and differ in one character: RFdiffusion splits a block's
        fragments on `/` and the all-atom fork splits them on `,`
        (`con.split(",")` in its own contigs.py). Everything judged below --
        that a fragment starting with a letter is a chain, that every number in
        a range has to exist, that a two-character chain name is read as one --
        is true of both, so the check is one function told which character to
        cut on rather than two that can drift.

        RFdiffusion reads a chain as a single leading character -- `subcon[0]`
        for contigs, `(i[0], int(i[1:]))` for hotspots -- so a two-character
        chain name is not merely wrong, it is a ValueError raised a minute into
        the run, five frames deep in its own contig parser, naming a fragment of
        the chain id. mmCIF chain names like `BL` are ordinary; 7CGO has 219.

        Checked here in milliseconds, against the PDB itself, so the answer is
        about this job rather than about Python's int().
        """
        chains, residues = set(), set()
        for line in pdb_text.splitlines():
            if line.startswith(("ATOM", "HETATM")) and len(line) > 26:
                chains.add(line[21])
                residues.add(line[21] + line[22:26].strip())

        problems = []
        known = ", ".join(sorted(chains)) or "none"
        # A block is a whitespace-separated piece; within it, fragments of one
        # chain separated by `separator`, ending in `0` for the chain break.
        for block in (contigs or "").split():
            for subcon in block.split(separator):
                if not subcon or subcon == "0":
                    continue                    # the chain break between blocks
                # RFdiffusion decides what a fragment *is* with one test --
                # `subcon[0].isalpha()` in contigs.py -- and anything failing it
                # is read as a number of residues to generate, whatever was
                # meant. So a chain whose name is a digit does not fail as a
                # missing chain; it fails as an impossible length.
                if not subcon[0].isalpha():
                    span = re.match(r"^(\d+)-(\d+)$", subcon)
                    if span and int(span.group(1)) > int(span.group(2)):
                        problems.append(
                            f"contig '{subcon}' reads as 'generate between {span.group(1)} and "
                            f"{span.group(2)} residues', which is impossible. {engine} only "
                            f"treats a fragment as a chain when it starts with a letter, so this "
                            f"is what a chain called '{subcon[0]}' becomes")
                    elif not span and not subcon.isdigit():
                        problems.append(
                            f"contig '{subcon}' is neither a length range nor a chain fragment")
                    continue
                match = re.match(r"^([A-Za-z]+)(\d+)-(\d+)$", subcon)
                if not match:
                    continue  # a form not judged here
                chain, first, last = match.group(1), int(match.group(2)), int(match.group(3))
                if len(chain) > 1:
                    problems.append(
                        f"contig '{subcon}' names chain '{chain}', but {engine} reads only "
                        f"the first character as the chain and then fails on "
                        f"'{chain[1:]}{first}'")
                    continue
                if chain not in chains:
                    problems.append(f"contig '{subcon}' names chain '{chain}', which is not in "
                                    f"the target (it has: {known})")
                    continue
                # Every number in the range has to exist. An experimental
                # structure is missing its disordered loops, so a range written
                # end-to-end across one names residues that were never there --
                # and RFdiffusion asserts on the first of them.
                absent = [n for n in range(first, last + 1) if f"{chain}{n}" not in residues]
                if absent:
                    shown = ", ".join(f"{chain}{n}" for n in absent[:3])
                    more = f" (+{len(absent) - 3} more)" if len(absent) > 3 else ""
                    problems.append(
                        f"contig '{subcon}' covers {shown}{more}, which {'are' if len(absent) > 1 else 'is'}"
                        f" not in the target — split the range around the gap")

        for spot in hotspots or []:
            text = str(spot)
            match = re.match(r"^([A-Za-z]+)(\d+)$", text)
            if match and len(match.group(1)) > 1:
                problems.append(f"hotspot '{text}' names a multi-character chain, which "
                                f"{engine} cannot read")
            elif not match:
                # `(i[0], int(i[1:]))` is how RFdiffusion splits these, so the
                # chain is whatever the first character is -- and a digit there
                # cannot be told apart from the residue number behind it.
                problems.append(
                    f"hotspot '{text}' is not a single-letter chain followed by a residue number"
                    + (f"; '{text[0]}' is not a usable chain name" if text[:1].isdigit() else ""))
            elif text not in residues:
                problems.append(f"hotspot '{text}' is not in the target (chains: {known})")
        return problems

    atom_lines = staticmethod(atom_lines)
    centroid = staticmethod(centroid)

    def place_on_target(self, design_pdb: str, target_pdb: str, contigs: str = ""):
        """Put a design back where it was designed to go.

        RFdiffusion centres its input on the kept motif's centre of mass and
        never undoes it -- `xyz = xyz - self.motif_com` in diffusion.py, and
        motif_com appears nowhere else -- so a design comes back rigidly
        displaced, floating near the origin instead of sitting on the residues it
        was built against. Since the motif is held at its input coordinates
        throughout, that displacement is a pure translation, and the two
        centroids recover it exactly.

        Exactly is checked rather than assumed: if the motif does not land back
        on the target, the design is returned untouched and says so.

        Which residue is which is two different questions, because upstream
        answers them two ways. A chain that is all fixed keeps its chain and its
        residue numbers, so the names line the two files up directly. A chain the
        model builds any of is renumbered from 1, so a held residue in it is not
        under its input number and has to be found through the contig
        (`designed_map`). Matching by name alone only ever worked for the first
        kind, and was wrong for the second in two ways: where the numbers differ
        it matched nothing and the design came back unplaced, and where they
        happened to agree -- a lobe held at the start of its chain -- it placed
        the design and then returned only what was built.

        What comes back is the design: every chain the model built any of, whole,
        the residues it was handed included. A chain that is all fixed is the
        target, which is already in the scene -- a second copy of it would only
        fight with the first. The held residues of a built chain are written back
        as the atoms they were sent with, not as the four backbone atoms the model
        returns for them, so a lobe that went in with its side chains comes out
        with them, exactly where it was.
        """
        target_lines: dict = {}
        target_ca = {}
        for line in atom_lines(target_pdb):
            target_lines.setdefault(residue_key(line), []).append(line)
            if line[12:16].strip() == "CA":
                target_ca[residue_key(line)] = coordinates(line)

        runs = chain_runs(design_pdb)
        made = [i for i, run in enumerate(runs)
                if any(not residue["given"] for residue in run["residues"])]
        mixed = [i for i in made if any(r["given"] for r in runs[i]["residues"])]
        mapping, why = ({}, "")
        if mixed:
            # A built chain is renumbered, so its held residues cannot be found by
            # name. Without the contig there is nothing else to find them by, and
            # matching by name anyway would pair residues that only share a number.
            mapping, why = designed_map(contigs, runs) if contigs else (
                None, "the job's contig was not passed, and a built chain is renumbered")
            if mapping is None:
                return design_pdb, {"placed": False, "why": (
                    f"which input residue each held residue is could not be worked out: {why}")}

        def source_of(index, position):
            """The (chain, number) of the file that was sent, for a held residue."""
            if index in mapping:
                return mapping[index][position]
            return (runs[index]["chain"], str(runs[index]["residues"][position]["number"]))

        pairs = []
        for index, run in enumerate(runs):
            for position, residue in enumerate(run["residues"]):
                if not residue["given"]:
                    continue
                key = source_of(index, position)
                key = (key[0], str(key[1])) if key else None
                here = [l for l in residue["lines"] if l[12:16].strip() == "CA"]
                if here and key in target_ca:
                    pairs.append((coordinates(here[0]), target_ca[key]))

        if not made or len(pairs) < 3:
            return design_pdb, {"placed": False, "why": (
                f"only {len(pairs)} of the design's target residues could be matched "
                f"back to the file it was sent")}

        here, there = centroid([b for _, b in pairs]), centroid([a for a, _ in pairs])
        shift = tuple(here[i] - there[i] for i in range(3))
        off = max(sum((a[i] + shift[i] - b[i]) ** 2 for i in range(3)) ** 0.5
                  for a, b in pairs)
        if off > 1.0:
            return design_pdb, {"placed": False, "why": (
                f"the target would land {off:.1f} A from where it was sent, so this is "
                "not the simple offset it should be")}

        out: list = []
        held, built, restored = [], [], 0
        for index in made:
            run = runs[index]
            if out:
                out.append("TER")
            held_in, built_in, span = [], [], None
            for position, residue in enumerate(run["residues"]):
                number = residue["number"]
                key = source_of(index, position) if residue["given"] else None
                key = (key[0], str(key[1])) if key else None
                if key and index in mapping and key in target_lines:
                    # Held, and found: the atoms it was sent with, already in the
                    # scene's frame, which is where the translation puts the rest.
                    lines = [restyled(l, run["chain"], number, True) for l in target_lines[key]]
                    restored += 1
                else:
                    lines = [restyled(with_coordinates(
                        l, [coordinates(l)[i] + shift[i] for i in range(3)]),
                        run["chain"], number, residue["given"]) for l in residue["lines"]]
                out.extend(lines)
                if residue["given"] and key and index in mapping:
                    held_in.append((number, key))
                elif not residue["given"]:
                    built_in.append(number)
            held.extend(held_ranges(run["chain"], held_in))
            built.extend(ranges_of(run["chain"], built_in))

        serial = 0
        text = []
        for line in out:
            if line == "TER":
                text.append(line)
                continue
            serial += 1
            text.append(f"{line[:6]}{serial:5d}{line[11:]}")
        return "\n".join(text) + "\nEND\n", {
            "placed": True,
            "residues": sum(len(runs[i]["residues"]) for i in made),
            "matched": len(pairs),
            "fit_to_target": round(off, 3),
            "chains": [runs[i]["chain"] for i in made],
            "built": built,
            **({"held": held, "held_as_sent": restored} if held else {}),
        }

    def fetch_checkpoint(self, run: dict, hotspots, models_dir: Path, job) -> str:
        """Make sure the checkpoint this job will pick is on disk.

        setup downloads the two a binder run chooses between, because fetching
        all eight is 3.9 GB of first cell for capabilities most jobs never reach.
        The other six are what the other protocols need, and each is 484 MB --
        small enough to fetch when something actually asks for it. Without this
        the whole of motif inpainting and fold conditioning fails a minute into
        a run, on a path.

        Returns a message if it could not be had, or "" if it is there.
        """
        name = checkpoint_for(run, hotspots)
        path = models_dir / name
        if path.is_file():
            return ""
        url = WEIGHTS.get(name)
        if not url:
            return (f"this job needs {name}, which is not a checkpoint this worker knows "
                    f"about. Put it in {models_dir} yourself, or pick another model.")
        job["stage"] = f"fetching {name} (484 MB, once)"
        print(f"[proteincad] {job['stage']}", flush=True)
        try:
            models_dir.mkdir(parents=True, exist_ok=True)
            download(url, path)
        except Exception as error:               # noqa: BLE001 - reported, not raised
            return (f"this job needs {name} and it could not be downloaded: {error}\n"
                    f"Fetch it yourself with: python colab_worker.py setup --weights {name}")
        return ""

    def generate(self, spec, job):
        report = self.diagnose()
        if report["problems"]:
            job["error"] = ("cannot run RFdiffusion here:\n"
                            + "\n".join("  ! " + problem for problem in report["problems"])
                            + f"\nlooked in {self.repo}, running {self.python}")
            return

        target = spec.get("target", {})
        binder = spec.get("binder", {})
        run = dict(spec.get("run", {}) or {})
        mode = mode_spec(spec.get("mode"))

        # Said now rather than a minute into a run. Hydra's own complaint about a
        # rejected override is accurate and arrives after the model has loaded;
        # a number out of range it never complains about at all.
        bad = option_problems(run)
        if bad:
            job["error"] = ("these settings would be rejected:\n"
                            + "\n".join("  ! " + problem for problem in bad))
            return

        work = Path(tempfile.mkdtemp(prefix="proteincad_"))
        try:
            models_dir = self.repo / "models"
            pdb_text = target.get("pdb", "") or ""
            # A job with no target is not a broken job -- an unconditional
            # monomer and a symmetric oligomer are both built from nothing but a
            # length. RFdiffusion falls back to its own bundled example when
            # input_pdb is null, so the flag is dropped rather than pointed at an
            # empty file.
            target_pdb = None
            if pdb_text.strip() and mode["target"] != "none":
                target_pdb = work / "target.pdb"
                target_pdb.write_text(pdb_text)
            out_prefix = work / "out" / "design"
            out_prefix.parent.mkdir(parents=True, exist_ok=True)
            # Made here rather than left to RFdiffusion, which reaches it by
            # `os.mkdir` -- one level only, so a missing parent is an error
            # rather than a directory.
            schedules = work / "schedules"
            schedules.mkdir(parents=True, exist_ok=True)

            contigs = str(binder.get("contigs") or "").strip()
            if not contigs and mode["contigs"] != "manual":
                low = int(binder.get("lengthMin", 60))
                high = int(binder.get("lengthMax", low))
                contigs = f"{low}-{high}"
            # Hotspots are the binder protocol's instrument. Sending them in a
            # mode that is not about an interface would silently select the
            # complex checkpoint, which is a different model answering a
            # different question.
            spots = list(target.get("hotspots", []) or []) if mode["hotspots"] in (
                "required", "optional") else []

            mismatched = self.check_against_target(pdb_text, contigs, spots)
            if mismatched:
                job["error"] = ("the job does not match the target sent with it:\n"
                                + "\n".join("  ! " + problem for problem in mismatched))
                return

            missing = self.fetch_checkpoint(run, spots, models_dir, job)
            if missing:
                job["error"] = missing
                return

            command = [
                self.python, str(self.repo / "scripts" / "run_inference.py"),
                f"inference.output_prefix={out_prefix}",
                f"inference.num_designs={int(run.get('numDesigns', 1) or 1)}",
                # Hydra makes an `outputs/<date>/<time>` directory for its own
                # logs, relative to the working directory -- which is the
                # checkout. That is fine on Colab, where the checkout is
                # writable, and fatal in a container with a read-only
                # filesystem: OSError: [Errno 30] Read-only file system:
                # 'outputs'. Pointing it at this job's scratch costs nothing
                # anywhere and is tidier everywhere -- the logs end up beside
                # the run they belong to instead of accumulating in the repo.
                f"hydra.run.dir={work / 'hydra'}",
                # The second thing RFdiffusion writes next to its own source.
                # It caches the IGSO3 schedules it computes -- minutes of work,
                # worth keeping -- in `<repo>/schedules`, creating the
                # directory if it is not there and writing a pickle per
                # (T, omega, sigma) combination into it. Three writes, all into
                # a checkout that is read-only in the container the hosted
                # deployment runs the model in:
                #
                #   OSError: [Errno 30] Read-only file system:
                #     '.../rfdiffusion/inference/../../schedules'
                #
                # RFdiffusion offers the key rather than making us mount over
                # the path, and reads it before falling back to its own source
                # directory, so this is its own answer to the question.
                f"inference.schedule_directory_path={schedules}",
                # Otherwise resolved relative to the package, which only works
                # when the weights sit inside the checkout we happen to be using.
                f"inference.model_directory_path={models_dir}",
            ]
            if target_pdb is not None:
                command.append(f"inference.input_pdb={target_pdb}")
                if run.get("scaffoldGuided") and run.get("targetPdb"):
                    # Fold conditioning reads the target from its own key, and
                    # the path is ours to fill in: it is the file we just wrote.
                    command.append(f"scaffoldguided.target_path={target_pdb}")
            if contigs:
                command.append(f"contigmap.contigs=[{contigs}]")
            if spots:
                command.append(f"ppi.hotspot_res=[{','.join(spots)}]")

            # Noise scale is the diversity dial, and it is not obvious which way
            # to turn it. Zero is what the binder-design protocol recommends --
            # it raises the in-silico success rate -- but it also makes the
            # reverse process deterministic given its starting point, so a batch
            # comes back looking like variations on one idea. Raise it for range,
            # lower it for hit rate. Only a default: whatever the job says wins.
            if run.get("noiseScale") is None and self.binder_defaults and mode["id"] == "binder":
                run["noiseScale"] = 0
            # Everything else is the catalogue, which is also what the panel drew
            # its controls from -- so a knob that is offered is a knob that is
            # passed, without a line here per knob.
            command += hydra_overrides(run, models_dir)
            command.extend(self.extra)

            job["log"] = " ".join(command)
            print("[proteincad] " + job["log"], flush=True)

            process = subprocess.Popen(
                command, cwd=str(self.repo), env=environment(self.repo),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            seen = set()
            output: list = []

            def collect():
                """Pick up designs as they land, so the viewer fills in as the run
                goes rather than all at once at the end.

                A .pdb is only taken once its .trb sibling exists. run_inference
                writes the trb immediately after the pdb, so that is a free
                signal the pdb is closed -- reading one mid-write would hand the
                viewer a truncated backbone. Trajectories go to a traj/
                subdirectory and so cannot be confused for results.
                """
                for path in sorted(out_prefix.parent.glob("design_*.pdb")):
                    if path.name in seen or not path.with_suffix(".trb").is_file():
                        continue
                    seen.add(path.name)
                    if target_pdb is None:
                        # Nothing to put it back on. A protocol that designs from
                        # nothing has no frame to return to, and the design is
                        # already in the only one it has.
                        pdb, placement = path.read_text(), {"placed": False,
                                                            "why": "designed from nothing"}
                    else:
                        pdb, placement = self.place_on_target(
                            path.read_text(), target_pdb.read_text(), contigs)
                    if not placement["placed"] and target_pdb is not None:
                        print(f"[proteincad] {path.stem} could not be placed: "
                              f"{placement['why']}", flush=True)
                    job["designs"].append({
                        "name": path.stem,
                        "pdb": pdb,
                        "metrics": {"source": "rfdiffusion", **placement},
                    })
                    job["progress"] = len(job["designs"])

            while True:
                if job["cancel"]:
                    process.terminate()
                    return
                line = process.stdout.readline()
                if line:
                    text = line.rstrip()
                    if not any(noise in text for noise in self.NOISE):
                        self.note_progress(text, job, job.get("total", 1))
                        # A Timestep line carries the whole sequence behind the
                        # part worth reading; keep the front of it.
                        print(text[:200], flush=True)
                        output.append(text[:200])
                        del output[:-400]
                elif process.poll() is not None:
                    break
                collect()

            # The loop breaks out as soon as the process has gone, which can be
            # before the last design was ever looked for. Without this sweep the
            # final backbone of a run is silently dropped.
            collect()

            if process.returncode not in (0, None) and not job["designs"]:
                job["error"] = self.explain(process.returncode, output)
        finally:
            shutil.rmtree(work, ignore_errors=True)


    # torch prints this once per CUDA call made through an older API, which for
    # RFdiffusion is twice a diffusion step: hundreds of lines a run, enough to
    # push everything that matters out of both the notebook log and the tail kept
    # for reporting a failure. Nothing in it is ever actionable.
    NOISE = ("lazyInitCUDA is deprecated",)

    # Where a run has got to. Loading the model alone is the best part of a
    # minute, and without this the whole of it looks like nothing happening.
    STAGES = (
        ("Reading checkpoint", "loading the model"),
        ("Calculating IGSO3", "computing the noise schedule"),
        ("Using cached IGSO3", "loading the noise schedule"),
        ("Successful diffuser", "starting to sample"),
    )
    MAKING = re.compile(r"Making design\b.*_(\d+)\s*$")
    STEP = re.compile(r"Timestep (\d+),")

    def note_progress(self, text: str, job: dict, total: int) -> None:
        """Turn RFdiffusion's log into one line saying where the run is.

        Diffusion counts *down* -- `Timestep 50` is the first step, not the
        last -- so it is turned round here rather than shown raw.
        """
        for needle, stage in self.STAGES:
            if needle in text:
                job["stage"] = stage
                return
        making = self.MAKING.search(text)
        if making:
            job["design"] = int(making.group(1)) + 1
            job["first_t"] = None
            job["stage"] = f"design {job['design']} of {total}: starting"
            return
        step = self.STEP.search(text)
        if step:
            t = int(step.group(1))
            if not job.get("first_t"):
                job["first_t"] = t
            first = job["first_t"]
            job["stage"] = (f"design {job.get('design', 1)} of {total}: "
                            f"step {first - t + 1} of {first}")

    # Patterns worth translating, because the raw message buries the fix.
    SETUP = "run `python colab_worker.py setup` in a Colab cell"
    # Two needles can describe one fault, so they share a hint string and the
    # de-duplication below collapses them into a single line.
    PICKLE = ("torch 2.6 and newer refuse to unpickle RFdiffusion's checkpoints, which hold "
              "config objects rather than bare tensors. " + SETUP + ": it pins a torch version "
              "that does not, and sets the escape hatch for the ones that do.")
    NUMPY = "dgl's wheels are built against numpy 1 and numpy 2 is installed: !pip install 'numpy<2'"
    # This one is worth a paragraph because of what it costs to read it wrong.
    # It is RFdiffusion's own numerics giving up partway down a trajectory, and
    # the raw traceback names a function inside the sampler -- so it reads like
    # a broken installation rather than a run that needs trying again. A
    # campaign hit it twice, concluded that real RFdiffusion was unusable on
    # this deployment, and did the rest of its work on the mock runner: every
    # structure it then produced was an ideal poly-glycine bundle, and the final
    # report described a "capsule" that was one.
    SVD = ("this is RFdiffusion's own linear algebra failing partway through a trajectory "
           "(a non-finite value reaching numpy's SVD inside a Kabsch alignment), not a "
           "broken install and not a rejected setting. It is intermittent and depends on "
           "the trajectory, so the first thing to try is the SAME job with a different "
           "`seed`. Things that make it likelier, in order: hotspots covering most of the "
           "target rather than a patch, which saturates the conditioning; a large or "
           "gappy crop; and guiding potentials at a high guide_scale. What it is NOT is a "
           "reason to switch to the `mock` runner -- mock is not a design method, it "
           "returns an ideal poly-glycine bundle, and anything built on one is placeholder "
           "geometry however good the measurements taken on it look.")
    HINTS = (
        ("could not override", "RFdiffusion rejected a config override — this build does not have "
                              "that key. Restart the worker with --no-binder-defaults."),
        ("is not in struct", "RFdiffusion rejected a config override — see --no-binder-defaults."),
        ("no such file or directory: '/", "A path in the command does not exist on this machine."),
        ("weights only load failed", PICKLE),
        ("unpicklingerror", PICKLE),
        ("_array_api not found", NUMPY),
        ("numpy.core.multiarray failed to import", NUMPY),
        ("from 'collections'", "that is an ancient DGL, which pip falls back to when it cannot "
                               "find a real wheel. " + SETUP + " to get one from DGL's own index."),
        ("undefined symbol", "dgl and torch were built against different versions of each other. "
                             + SETUP + ": it pins the exact torch its libraries are named for."),
        ("libtorch", "dgl cannot find the torch build it was compiled against. " + SETUP + "."),
        ("out of memory", OUT_OF_MEMORY),
        ("contig", "The contig string was rejected. It is shown in the command above."),
        ("svd did not converge", SVD),
        ("linalgerror", SVD),
    )

    def explain(self, returncode: int, output: list) -> str:
        """Exit codes are not diagnosable; the last lines of output are."""
        tail = [line for line in output[-25:] if line.strip()]
        joined = "\n".join(tail)
        # Deprecation warnings mention plenty of words that look like causes --
        # a FutureWarning from torch/cuda/__init__.py is not a CUDA problem.
        lowered = "\n".join(l for l in tail if "warning" not in l.lower()).lower()
        hints = [hint for needle, hint in self.HINTS if needle in lowered]

        missing = re.search(r"no module named ['\"]([\w.]+)['\"]", lowered)
        if missing:
            hints.append(f"{missing.group(1)} is not importable — {self.SETUP}, which installs "
                         "every dependency and says what it could not fix")

        parts = [f"run_inference.py exited with {returncode}"]
        if hints:
            parts.append("Likely cause: " + "\n  ".join(dict.fromkeys(hints)))
        # Kept separate from the hints above, which are read off this run's
        # output. These are standing facts about the machine, and they are what
        # the user acts on when the output itself is unrevealing.
        problems = self.diagnose()["problems"]
        if problems:
            parts.append("--- environment ---\n"
                         + "\n".join("  ! " + problem for problem in problems))
        if joined:
            parts.append("--- last output ---\n" + joined)
        return "\n".join(parts)


class RFdiffusionAaGenerator(RFdiffusionGenerator):
    """Runs RFdiffusionAA's inference script over the spec.

    A subclass rather than a sibling, because this really is the same script
    with different keys: upstream is a fork of RFdiffusion sharing its Hydra
    entry point, its contig parser, its denoiser and its log lines. What is
    inherited is exactly the part that is identical -- `note_progress`, which
    reads `Making design` and `Timestep` out of the output and turns a counting
    diffusion into a sentence; `explain`, which translates an exit code through
    a table of needles; and `check_against_target`, which is told to cut
    contigs on a comma here.

    Everything that is about the model is overridden, and there are five such
    things: the checkout, which has no `scripts/` directory and imports through
    a submodule symlink; the single checkpoint, named by `inference.ckpt_path`
    rather than chosen from a directory; the ligand, which is the input; the
    contig, which has to arrive quoted as one list element; and putting the
    design back where it belongs, which is done from the ligand's own atoms
    rather than from a motif's.
    """

    name = "rfdiffusion_aa"

    def __init__(self, home: str = RFAA_HOME, python: str = RFAA_PYTHON,
                 weights: str = "", extra: list | None = None):
        self.repo = Path(home)
        self.home = self.repo
        self.python = python
        self.extra = extra or []
        self.binder_defaults = False
        self._report: dict | None = None
        given = str(weights or "").strip()
        # A directory or the file itself, because the two spellings both turn
        # up: `--rfaa-weights` is a directory in the setup path and the mount
        # in the container, and somebody debugging names the .pt.
        if given and given.endswith(".pt"):
            self.weights = Path(given)
        else:
            self.weights = Path(given or RFAA_WEIGHTS_DIR) / RFAA_WEIGHTS_FILE
        if not (self.repo / RFAA_MARKER).is_file():
            print(f"! no RFdiffusionAA at {self.repo} — ligand jobs will fail until "
                  "it is installed", flush=True)

    def diagnose(self) -> dict:
        """Preflight: the four things that make this exit before it starts.

        Always fresh, for the reason the parent gives: a pip install in another
        cell takes effect on the next design without restarting the worker.

        The submodule is checked by name because its absence is invisible.
        `rf2aa` beside the entry point is a symlink into `lib/rf2aa`, and a
        checkout without the submodule has the symlink and nothing behind it --
        so the directory listing looks complete and the failure is an
        ImportError about a package that appears to be there.
        """
        report = {
            "repo": str(self.repo),
            "interpreter": self.python,
            "script": (self.repo / RFAA_MARKER).is_file(),
            "submodule": (self.repo / RFAA_SUBMODULE_MARKER).is_file(),
            "checkpoint": str(self.weights),
            "weights": [self.weights.name] if self.weights.is_file() else [],
        }
        report.update(rfaa_probe(self.python, self.repo))

        problems = []
        if report.get("error"):
            problems.append(report["error"])
        if not report["script"]:
            problems.append(f"no RFdiffusionAA checkout at {self.repo} — "
                            "run: python colab_worker.py setup --only rfaa")
        elif not report["submodule"]:
            problems.append(
                f"{self.repo / RFAA_SUBMODULE} is empty, so the model is not here: "
                f"`rf2aa` beside {RFAA_MARKER} is a symlink into it. Run: "
                "python colab_worker.py setup --only rfaa")
        if not self.weights.is_file():
            problems.append(f"no checkpoint at {self.weights} — run: "
                            "python colab_worker.py setup --only rfaa, or publish it "
                            "with deploy/aws/worker/build.sh weights rfdiffusion_aa")
        elif self.weights.stat().st_size != RFAA_WEIGHTS_BYTES:
            # Said rather than refused: a republished checkpoint is a real
            # possibility and this is the only place that would notice.
            problems.append(
                f"{self.weights} is {human(self.weights.stat().st_size)} and should be "
                f"{human(RFAA_WEIGHTS_BYTES)}. A truncated checkpoint loads without "
                f"complaining, so this is refused rather than risked")
        if not report.get("cuda"):
            problems.append("no CUDA device — RFdiffusionAA's network is the vendored "
                            "NVIDIA SE3Transformer and needs one")
        # Only once there is a checkout to write into: on a machine that has
        # not installed this engine the missing checkout is the problem, and
        # two problems about the same absence read as two faults.
        #
        # The only caller, deliberately: `generate` runs `diagnose` as its
        # first statement, so preparing the cache here both seeds it and
        # reports it before a job can reach the model, and `problems()` --
        # which the panel and `report_setup` call -- says so without a job at
        # all. A container missing the mounts is broken for every job rather
        # than for one, and that is worth saying at startup rather than after
        # a card has been booked.
        #
        # It writes, which is unusual for a preflight: it creates the two
        # directories and copies the image's precomputed schedules into them.
        # That is the point -- the check and the fix are the same action, and
        # splitting them would mean a run that passed the check and then found
        # the cache empty.
        if report["script"]:
            report["cache"] = [str(self.repo / name) for name in RFAA_CACHE_DIRS]
            problems.extend(rfaa_prepare_cache(self.repo))

        modules = report.get("modules") or {}
        broken = {name: state for name, state in modules.items() if state != "ok"}
        if broken and len(broken) == len(modules):
            problems.append("none of RFdiffusionAA's dependencies are importable — "
                            "run: python colab_worker.py setup --only rfaa")
        elif broken:
            for name, state in list(broken.items())[:3]:
                problems.append(f"cannot import {name} ({state})")
            problems.append("run: python colab_worker.py setup --only rfaa — it "
                            "installs these and says what it could not fix")

        report["problems"] = problems
        self._report = report
        return report

    # Shared with the parent in shape and different in content: these are the
    # needles this model produces. The dgl and torch ones are the same faults
    # for the same reason, reworded to name the setup command that fixes them
    # here.
    SETUP = "run `python colab_worker.py setup --only rfaa`"
    STAGES = (
        ("Reading checkpoint", "loading the model"),
        ("loading ", "loading the model"),
        ("Loading checkpoint", "loading the model"),
        ("Using contig", "reading the contig"),
        ("Calculating IGSO3", "computing the noise schedule"),
        ("Using cached IGSO3", "loading the noise schedule"),
    )
    HINTS = (
        ("ligand", "the ligand named was not found in the file sent, or a CONECT record "
                   "joins it to the protein. RFdiffusionAA matches a ligand by residue "
                   "NAME over every HETATM in the file, and refuses one that is "
                   "covalently bonded to the rest."),
        ("no module named 'rf2aa'", "the submodule did not land: `rf2aa` beside "
                                    "run_inference.py is a symlink into lib/rf2aa. "
                                    "Re-run setup; it clones with --recursive."),
        # Not a missing dependency, and installing it would make things worse.
        ("no module named 'ipdb'",
         "this is NOT a missing dependency. `aa_model.assert_has_coords` caught its "
         "own assertion and tried to open a debugger; the line printed just above it "
         "-- prot_missing_bb or sm_missing_ca -- is the real failure, and it is about "
         "the input. It means residues in the file sent have no backbone atoms (a crop "
         "taken across a disordered loop will do it), or the ligand arrived with no "
         "coordinates. ipdb is deliberately not installed: a debugger on a headless "
         "worker would hold the card until the hour limit."),
        ("multi chain inference", "the input has more than one entity besides the "
                                  "ligand. RFdiffusionAA asserts on that -- it models "
                                  "one protein chain and one ligand."),
        ("weights only load failed", "torch 2.6 and newer refuse to unpickle this "
                                     "checkpoint, which holds a config object as well "
                                     "as tensors. The worker sets "
                                     "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD for exactly "
                                     "this; if you see it, the environment did not "
                                     "reach the process."),
        ("unpicklingerror", "see above: TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD did not reach "
                            "the process."),
        ("undefined symbol", "dgl and torch were built against different versions of "
                             "each other. " + SETUP + ": it pins the exact torch "
                             "dgl's libraries are named for."),
        ("libtorch", "dgl cannot find the torch build it was compiled against. "
                     + SETUP + "."),
        ("_array_api not found", "dgl's wheels are built against numpy 1 and numpy 2 "
                                 "is installed: pip install 'numpy<2'"),
        ("read-only file system",
         "the model tried to write one of its two schedule caches into its own "
         "checkout -- `cached_schedules` (the IGSO3 tables, reached while the "
         "sampler is built) or `schedule_cache` (the chi angle schedule, reached "
         "per design). Both paths are hardcoded against its source directory and "
         "neither is settable, so the worker mounts them writable instead; seeing "
         "this means the container was started without those mounts, by a worker "
         "older than they are."),
        ("out of memory", OUT_OF_MEMORY),
        ("is not one of the implemented potentials",
         "`ligand_ncontacts` is the only guiding potential this model has. "
         "RFdiffusion's are a different list and do not transfer."),
        ("contig", "The contig string was rejected. It is shown in the command above, "
                   "and note that this fork separates a block's fragments with commas "
                   "where RFdiffusion uses slashes."),
        ("svd did not converge", RFdiffusionGenerator.SVD),
        ("linalgerror", RFdiffusionGenerator.SVD),
    )

    def problems(self) -> list:
        """What is wrong, as a list, which is the shape the other engines'
        `problems()` has -- so `report_setup` and the panel read all four
        alike."""
        return self.diagnose()["problems"]

    # The two refusals that are about the input rather than the environment,
    # borrowed from module level rather than written again here: the server
    # runs the same functions in `validate_rfaa_spec` before a card is started.
    # Same idiom as `atom_lines` on the parent.
    ligand_copies = staticmethod(rfaa_ligand_copies)
    input_problems = staticmethod(rfaa_input_problems)

    def place_on_ligand(self, design_pdb: str, input_pdb: str, ligand: str):
        """Put a design back where the ligand it was built around actually is.

        The all-atom config sets `inference.align_motif: False` where
        RFdiffusion's leaves it on, and `make_indep` centres the system on its
        own contents, so a design arrives in the model's frame -- near the
        origin rather than on the site. The parent recovers that offset from
        the motif; there may be no motif here, but there is always the ligand,
        and the ligand is in both files with its atom names copied across by
        upstream's own `rename_ligand_atoms`.

        Matched by atom name where the names are unique, and by file order
        where they are not. Verified rather than assumed: if the ligand does
        not land back on itself the design is returned untouched and says why.

        One honest limit, reported rather than hidden. A single-atom ligand --
        which is to say an ion, the case this engine is most useful for -- has
        a centroid and nothing else, so the offset is exact by construction and
        there is no way to tell from it whether anything was rotated. `exact`
        in the reply is False for that case.
        """
        wanted = str(ligand or "").strip().upper()

        def het(text):
            rows = []
            for line in atom_lines(text):
                if not line.startswith("HETATM"):
                    continue
                if line[17:21].strip().upper() != wanted:
                    continue
                rows.append((line[12:16].strip(), coordinates(line)))
            return rows

        there, here = het(input_pdb), het(design_pdb)
        if not there or not here:
            return design_pdb, {"placed": False, "why": (
                f"{ligand} has {len(there)} atoms in the file sent and {len(here)} in "
                f"the design, so there is nothing to line them up by")}
        by_name = {name: point for name, point in there}
        pairs = []
        if len(by_name) == len(there) and all(name in by_name for name, _ in here):
            pairs = [(point, by_name[name]) for name, point in here]
        elif len(here) == len(there):
            pairs = [(here[i][1], there[i][1]) for i in range(len(here))]
        if not pairs:
            return design_pdb, {"placed": False, "why": (
                f"{ligand}'s {len(here)} atoms in the design do not correspond to the "
                f"{len(there)} in the file sent")}

        design_at, input_at = centroid([a for a, _ in pairs]), centroid([b for _, b in pairs])
        shift = tuple(input_at[i] - design_at[i] for i in range(3))
        off = max(sum((a[i] + shift[i] - b[i]) ** 2 for i in range(3)) ** 0.5
                  for a, b in pairs)
        if off > 1.0:
            return design_pdb, {"placed": False, "why": (
                f"{ligand} would land {off:.1f} A from where it was sent, so this is not "
                f"the pure offset it should be -- the model may have turned the system, "
                f"and translating it would put the design in the wrong place")}

        moved = [with_coordinates(line, [coordinates(line)[i] + shift[i] for i in range(3)])
                 if line.startswith(("ATOM", "HETATM")) else line
                 for line in design_pdb.splitlines()
                 if line.startswith(("ATOM", "HETATM"))]
        return "\n".join(moved) + "\nEND\n", {
            "placed": True,
            "ligand_atoms": len(pairs),
            "fit_to_ligand": round(off, 3),
            "exact": len(pairs) > 1,
        }

    def generate(self, spec, job):
        report = self.diagnose()
        if report["problems"]:
            job["error"] = ("cannot run RFdiffusionAA here:\n"
                            + "\n".join("  ! " + problem for problem in report["problems"])
                            + f"\nlooked in {self.repo}, running {self.python}")
            return

        target = spec.get("target", {}) or {}
        binder = spec.get("binder", {}) or {}
        run = dict(spec.get("run", {}) or {})
        mode = rfaa_mode_spec(spec.get("mode"))
        ligand = str(target.get("ligand") or "").strip().upper()

        if not ligand:
            job["error"] = (
                "this job names no ligand, and every RFdiffusionAA protocol is about "
                "one: `target.ligand` is the residue name of the thing to design "
                "around (CA for a calcium, HEM for a haem). The panel and the agent "
                "both fill it in from what is in the file.")
            return

        bad = rfaa_option_problems(run)
        if bad:
            job["error"] = ("these settings would be rejected:\n"
                            + "\n".join("  ! " + problem for problem in bad))
            return

        pdb_text = target.get("pdb", "") or ""
        wrong = self.input_problems(pdb_text, ligand)
        if wrong:
            job["error"] = ("the job does not match the file sent with it:\n"
                            + "\n".join("  ! " + problem for problem in wrong))
            return

        work = Path(tempfile.mkdtemp(prefix="proteincad_rfaa_"))
        try:
            input_pdb = work / "input.pdb"
            input_pdb.write_text(pdb_text)
            out_prefix = work / "out" / "design"
            out_prefix.parent.mkdir(parents=True, exist_ok=True)

            contigs = str(binder.get("contigs") or "").strip()
            if not contigs:
                low = int(binder.get("lengthMin", 100))
                high = int(binder.get("lengthMax", low))
                contigs = f"{low}-{high}"
            mismatched = self.check_against_target(pdb_text, contigs, [], separator=",",
                                                   engine="RFdiffusionAA")
            if mismatched:
                job["error"] = ("the contig does not match the file sent with it:\n"
                                + "\n".join("  ! " + problem for problem in mismatched))
                return

            # Upstream's two step counts, applied as defaults rather than
            # imposed: whatever the job says wins. Here rather than only in the
            # mode table because a spec written by hand never passed through
            # that table.
            if run.get("steps") is None:
                run["steps"] = (RFAA_STEPS_MOTIF if mode["contigs"] == "motif"
                                else RFAA_STEPS_LIGAND)

            command = [
                self.python, str(self.repo / RFAA_MARKER),
                f"inference.output_prefix={out_prefix}",
                f"inference.input_pdb={input_pdb}",
                f"inference.num_designs={int(run.get('numDesigns', 1) or 1)}",
                f"inference.ligand={ligand}",
                # Absolute, because aa.yaml's own value is a bare filename
                # resolved against the working directory -- which is the
                # checkout, where the checkpoint is deliberately not kept.
                f"inference.ckpt_path={self.weights}",
                # Hydra writes `outputs/<date>/<time>` relative to the working
                # directory for its logs, which is the checkout: fine on Colab
                # and fatal on a read-only container filesystem. Same fix as
                # the parent's.
                f"hydra.run.dir={work / 'hydra'}",
                rfaa_contig_arg(contigs),
            ]
            command += rfaa_hydra_overrides(run)
            command.extend(self.extra)

            job["log"] = " ".join(command)
            print("[proteincad] " + job["log"], flush=True)

            process = subprocess.Popen(
                command, cwd=str(self.repo), env=rfaa_environment(self.repo),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            seen = set()
            output: list = []

            def collect():
                """Pick up designs as they land.

                The `.trb` sibling is the signal the `.pdb` is closed, exactly
                as it is for the parent: `save_outputs` writes the idealised
                pdb and then pickles the trb. The trajectories and the
                un-idealised copy go to `traj/` and `unidealized/`
                subdirectories of their own, so this glob cannot pick one up by
                accident.
                """
                for path in sorted(out_prefix.parent.glob("design_*.pdb")):
                    if path.name in seen or not path.with_suffix(".trb").is_file():
                        continue
                    seen.add(path.name)
                    pdb, placement = self.place_on_ligand(
                        path.read_text(), pdb_text, ligand)
                    if not placement["placed"]:
                        print(f"[proteincad] {path.stem} could not be placed: "
                              f"{placement['why']}", flush=True)
                    job["designs"].append({
                        "name": path.stem,
                        "pdb": pdb,
                        "metrics": {
                            "source": "rfdiffusion_aa",
                            "ligand": ligand,
                            # Short on purpose; the paragraph is in the
                            # catalogue as `needs_sequence_stage`. What it has
                            # to do here is stop a reader treating the file's
                            # sequence as a design.
                            "sequence": "placeholder — not designed; run fold_design",
                            **placement,
                        },
                    })
                    job["progress"] = len(job["designs"])

            while True:
                if job["cancel"]:
                    process.terminate()
                    return
                line = process.stdout.readline()
                if line:
                    body = line.rstrip()
                    if not any(noise in body for noise in self.NOISE):
                        self.note_progress(body, job, job.get("total", 1))
                        print(body[:200], flush=True)
                        output.append(body[:200])
                        del output[:-400]
                elif process.poll() is not None:
                    break
                collect()

            collect()
            if process.returncode not in (0, None) and not job["designs"]:
                job["error"] = self.explain(process.returncode, output)
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------- running RFdiffusion3

_CIF_TOKEN = re.compile(r"""'(?:[^']|'(?=\S))*'|"(?:[^"]|"(?=\S))*"|\S+""")


def rfd3_cif_atoms(text: str) -> list:
    """The `_atom_site` loop of an mmCIF file, as rows of what is needed.

    A tokenizer rather than a split because nucleic acid atom names carry a
    prime and are quoted -- `"O5'"` -- and an unquoted split leaves the quotes
    in the name, which then matches nothing.
    """
    columns: list = []
    rows: list = []
    inside = False
    for line in text.splitlines():
        if line.startswith("_atom_site."):
            columns.append(line.strip().split(".", 1)[1])
            inside = True
            continue
        if not inside or not columns:
            continue
        if not line.startswith(("ATOM", "HETATM")):
            if line.startswith(("#", "loop_", "_", "data_")):
                inside = False
            continue
        values = [t[1:-1] if len(t) > 1 and t[0] in "'\"" and t[-1] == t[0] else t
                  for t in _CIF_TOKEN.findall(line)]
        if len(values) < len(columns):
            continue
        row = dict(zip(columns, values))
        try:
            rows.append({
                "record": row.get("group_PDB", "ATOM"),
                "element": row.get("type_symbol", ""),
                "name": row.get("auth_atom_id") or row.get("label_atom_id", ""),
                "resname": row.get("auth_comp_id") or row.get("label_comp_id", ""),
                "chain": row.get("auth_asym_id") or row.get("label_asym_id", ""),
                "seq": int(row.get("auth_seq_id") or row.get("label_seq_id")),
                "point": (float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return rows


_RFD3_PLACE = re.compile(r"^([A-Za-z]+)(-?\d+)$")


def rfd3_index_map(sidecar: dict, plan: dict, residues: dict) -> dict:
    """{input label: (chain, seq) in the design}.

    Partial diffusion returns no map and does not renumber, so there the labels
    are their own places -- for the residues that really are there.
    """
    out: dict = {}
    for source, place in (sidecar.get("diffused_index_map") or {}).items():
        if isinstance(place, (list, tuple)):
            place = place[0] if place else ""
        found = _RFD3_PLACE.match(str(place))
        if found:
            out[str(source)] = (found.group(1), int(found.group(2)))
    if not out and plan["mode"] == "partial":
        for label in plan["fixed"]:
            place = (label[0], int(label[1:]))
            if place in residues:
                out[label] = place
    return out


def _finite(value):
    """A number that can go in a JSON reply, or None. Upstream write NaN for a
    statistic over nothing -- the secondary structure of a design with no
    generated backbone -- and NaN is not JSON."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


# Upstream's metric names, and what they are called on a design here. Theirs
# carry the class they came from, which is a thing to look up rather than a
# thing to read.
RFD3_METRIC_NAMES = (
    ("n_chainbreaks", "chainbreaks"), ("max_ca_deviation", "ca_deviation"),
    ("n_clashing.interresidue_clashes_w_backbone", "backbone_clashes"),
    ("n_clashing.interresidue_clashes_w_sidechain", "sidechain_clashes"),
    ("n_clashing.ligand_clashes", "ligand_clashes"),
    ("n_clashing.ligand_min_distance", "ligand_distance"),
    ("insertion_rmsd", "insertion_rmsd"), ("insertion.mae", "insertion_mae"),
    ("join_point_rmsd", "join_point_rmsd"), ("n_conjoined_residues", "conjoined"),
    ("helix_fraction", "helix"), ("sheet_fraction", "sheet"),
    ("loop_fraction", "loop"), ("num_ss_elements", "ss_elements"),
    ("radius_of_gyration", "rg"), ("alanine_content", "alanine"),
    ("glycine_content", "glycine"), ("ca_rmsd_to_input", "ca_rmsd_to_input"),
)


def rfd3_flags(metrics: dict) -> list:
    """What upstream's own thresholds say is wrong with a design, in words."""
    flags = []
    value = lambda key: metrics.get(key) if isinstance(metrics.get(key), (int, float)) else None
    if (value("chainbreaks") or 0) > 0:
        flags.append(f"{int(value('chainbreaks'))} chain break(s)")
    if (value("backbone_clashes") or 0) > 0:
        flags.append(f"{int(value('backbone_clashes'))} backbone clash(es)")
    elif (value("sidechain_clashes") or 0) > 0:
        flags.append(f"{int(value('sidechain_clashes'))} side-chain clash(es)")
    if (value("ligand_clashes") or 0) > 0:
        flags.append(f"{int(value('ligand_clashes'))} ligand clash(es)")
    if (value("ligand_distance") or 0) > 6:
        flags.append(f"the ligand is {value('ligand_distance'):.1f} A from the nearest backbone: "
                     "it was not built around")
    if (value("insertion_rmsd") or 0) > 1.0:
        flags.append(f"the motif is {value('insertion_rmsd'):.2f} A from where it was asked to be "
                     "(below 0.5 is good)")
    if (value("conjoined") or 0) > 0:
        flags.append(f"{int(value('conjoined'))} motif residue(s) landed on more than one position")
    if (value("alanine") or 0) > 0.4:
        flags.append(f"{value('alanine'):.0%} alanine, which upstream read as the model having had "
                     "little to say")
    if (value("loop") or 0) > 0.6:
        flags.append(f"{value('loop'):.0%} loop")
    if (value("termini") or 0) > 2.0:
        flags.append(f"the ring is open: the termini are {value('termini'):.1f} A apart")
    if (value("fit_to_input") or 0) > 1.0:
        flags.append(f"the held atoms came back {value('fit_to_input'):.2f} A from where they were")
    return flags


def rfd3_design(plan: dict, atoms: list, sidecar: dict) -> tuple:
    """One finished design, put back in the scene: (pdb, metrics).

    Four things happen to what the model wrote, and all four are about it being
    usable by the rest of this app rather than about the design.

    It is **placed**. The model works about an origin of its own choosing and
    does not undo it, so a design comes back near zero. What was held is the
    same shape in both files, and the system is translated and not turned --
    checked: 0.0 to 0.4 A after a translation alone, and no rotation above a
    quarter of a degree -- so the offset between the held atoms is the answer,
    and `fit_to_input` is how good an answer it is.

    Its **context is left out**: a target or an axle that was held exactly is
    in the scene already.

    Its **motif is marked**. RFdiffusion writes 1 in the B-factor column for
    what it was given and 0 for what it built, and stage two reads it. This
    model writes its sequence entropy there instead, which upstream say usually
    means nothing, so the column is rewritten to say the thing that is needed:
    which residues of this chain are somebody's, and not to be redesigned.

    And a ligand gets its own **name and number** back.
    """
    residues: dict = {}
    for row in atoms:
        residues.setdefault((row["chain"], row["seq"]), []).append(row)
    places = rfd3_index_map(sidecar, plan, residues)
    source_of = {place: label for label, place in places.items()}

    polymer = [key for key, rows in residues.items()
               if any(r["name"] == "CA" for r in rows) and rows[0]["record"] == "ATOM"
               or any(r["name"] in ("C1'", "P") for r in rows) and rows[0]["record"] == "ATOM"]
    inside = set(polymer)
    hetero = [key for key in residues if key not in inside]

    # Which output residue is which ligand: by the name it was sent under, in
    # the order it was sent.
    ligand_at: dict = {}
    spare = list(hetero)
    for ligand in plan["ligands"]:
        for key in spare:
            if residues[key][0]["resname"] == ligand["model_name"]:
                ligand_at[key] = ligand
                spare.remove(key)
                break

    if plan["rotation"] is not None:
        for row in atoms:
            row["point"] = _unrotate(plan["rotation"], row["point"])

    # ---- where it goes
    here, there = [], []
    def pair(key, source, names):
        found = {r["name"]: r["point"] for r in residues.get(key, ())}
        for atom in names:
            if atom in found and atom in source:
                here.append(found[atom])
                there.append(source[atom])
    for label, names in plan["fixed"].items():
        if label in places:
            pair(places[label], plan["origin"].get(label, {}), names)
    loose = ""
    for key, ligand in ligand_at.items():
        pair(key, plan["origin"].get(ligand["model_label"], {}),
             plan["fixed"].get(ligand["model_label"], []))
    if not here and ligand_at:
        # A free ligand has no atom that was held, and it is still the only
        # thing in both files. Good to about its own conformational change.
        loose = "ligand"
        for key, ligand in ligand_at.items():
            pair(key, plan["origin"].get(ligand["model_label"], {}), ligand["atoms"])
    if not here and plan["mode"] == "partial":
        # Everything varied, so nothing was held -- and a variation is read by
        # laying it over what it is a variation of.
        loose = "trace"
        for label, place in places.items():
            pair(place, plan["origin"].get(label, {}), ("CA",))
    metrics: dict = {"source": "rfdiffusion3"}
    if here:
        a, b = centroid(here), centroid(there)
        shift = tuple(b[i] - a[i] for i in range(3))
        rest = (sum(sum((p[i] + shift[i] - q[i]) ** 2 for i in range(3))
                    for p, q in zip(here, there)) / len(here)) ** 0.5
        if loose and len(here) >= 3:
            # Nothing pinned the frame, so unlike every other case it may have
            # been turned as well as moved.
            turn, shift, rest = superpose(here, there)
            for row in atoms:
                row["point"] = _rotate(turn, row["point"])
        for row in atoms:
            row["point"] = tuple(row["point"][i] + shift[i] for i in range(3))
        metrics.update({"placed": True, "matched": len(here)})
        if loose == "ligand":
            metrics["placed_by"] = "the ligand, which was free to move"
            metrics["ligand_moved"] = round(rest, 3)
        elif loose == "trace":
            metrics["placed_by"] = "laying the trace over the input's"
            metrics["ca_rmsd_to_input"] = round(rest, 3)
        else:
            metrics["fit_to_input"] = round(rest, 3)
        if not loose and len(here) < 3:
            metrics["placed_by"] = (f"{len(here)} atom(s): exact in position, and nothing says "
                                    "it was not turned")
    else:
        metrics.update({"placed": False, "why": "designed from nothing"
                        if not plan["has_input"] else
                        "nothing of the input was held, so there is nothing to place it by"})

    # ---- what is returned
    chains: dict = {}
    for key in polymer:
        chains.setdefault(key[0], []).append(key)
    context = set(plan["context"])
    given = {chain for chain, keys in chains.items() if context and all(
        source_of.get(key, " ")[0] in context for key in keys)}
    if given == set(chains):
        given = set()
    freed = set(plan["freed"])
    out: list = []
    serial = 0
    sequence: list = []
    letters = {v: k for k, v in THREE_LETTER.items()}
    held_back = 0
    for chain, keys in chains.items():
        if chain in given:
            continue
        line = ""
        for key in keys:
            label = source_of.get(key)
            mark = 1.0 if label is not None and label not in freed else 0.0
            held_back += 1 if mark else 0
            for row in residues[key]:
                serial += 1
                out.append(pdb_atom(serial, "ATOM", row["name"], row["resname"], chain,
                                    row["seq"], row["point"], mark, row["element"]))
            line += letters.get(residues[key][0]["resname"], "X")
        out.append("TER")
        sequence.append(line)
    used = set(chains) - given
    for key in hetero:
        ligand = ligand_at.get(key)
        chain = key[0]
        if len(chain) != 1 or chain in used:
            chain = next(c for c in "ZYXWVUTSRQPONMLKJIHGFEDCBA" if c not in used)
        used.add(chain)
        name = ligand["name"] if ligand else residues[key][0]["resname"]
        seq = int(re.sub(r"\D", "", ligand["label"][1:]) or 1) if ligand else key[1]
        for row in residues[key]:
            serial += 1
            out.append(pdb_atom(serial, "HETATM", row["name"], name, chain, seq,
                                row["point"], 0.0, row["element"]))
        out.append("TER")

    raw = sidecar.get("metrics") or {}
    for theirs, ours in RFD3_METRIC_NAMES:
        value = _finite(raw.get(theirs))
        if value is not None:
            metrics[ours] = round(value, 3) if isinstance(value, float) else value
    metrics["residues"] = sum(len(keys) for chain, keys in chains.items() if chain not in given)
    metrics["sequence"] = "/".join(sequence)
    if held_back:
        metrics["held_residues"] = held_back
    if plan["symmetry"]:
        metrics["symmetry"] = plan["symmetry"]
    if plan["ligands"]:
        metrics["ligand"] = ", ".join(l["name"] for l in plan["ligands"])
    if plan["document"].get("cyclic_chains"):
        ring = chains.get(plan["document"]["cyclic_chains"][0]) or []
        if ring:
            first = {r["name"]: r["point"] for r in residues[ring[0]]}
            last = {r["name"]: r["point"] for r in residues[ring[-1]]}
            if "N" in first and "C" in last:
                gap = sum((first["N"][i] - last["C"][i]) ** 2 for i in range(3)) ** 0.5
                metrics["termini"] = round(gap, 2)
                # Upstream count any two non-neighbouring residues under 1.5 A
                # as a clash, and the two ends of a closed ring are both of
                # those things. That one is the bond.
                if gap < 1.5:
                    for name in ("backbone_clashes", "sidechain_clashes"):
                        if metrics.get(name):
                            metrics[name] -= 1
    spec = (sidecar.get("specification") or {}).get("extra") or {}
    if spec.get("sampled_contig"):
        metrics["sampled"] = rfd3_short_contig(str(spec["sampled_contig"]))
    if sidecar.get("seed") is not None:
        metrics["seed"] = sidecar["seed"]
    flags = rfd3_flags(metrics)
    metrics["flags"] = flags
    return "\n".join(out) + "\nEND\n", metrics


def rfd3_short_contig(text: str) -> str:
    """`40P,/0,A17,A18,A19` as `40,/0,A17-19`. Upstream write every residue of a
    held chain out one at a time, which for a target is a page."""
    out: list = []
    for part in text.split(","):
        found = re.match(r"^([A-Za-z])(\d+)$", part)
        if found and out:
            last = re.match(r"^([A-Za-z])(\d+)(?:-(\d+))?$", out[-1])
            if last and last.group(1) == found.group(1) \
                    and int(last.group(3) or last.group(2)) + 1 == int(found.group(2)):
                out[-1] = f"{last.group(1)}{last.group(2)}-{found.group(2)}"
                continue
        out.append(part[:-1] if re.match(r"^\d+P$", part) else part)
    return ",".join(out)


class Rfd3Generator(Generator):
    """Runs RFdiffusion3 over the spec.

    `python -m rfd3.cli design` with a JSON document and a handful of Hydra
    keys, all of it worked out by `rfd3_plan` before this file touches a
    process -- so what reaches the model is exactly what the server said it
    would be when the job was accepted.
    """

    name = "rfdiffusion3"
    SETUP = "run `python colab_worker.py setup --only rfd3`"

    def __init__(self, python: str = "", weights: str = ""):
        self.python = str(python or RFD3_PYTHON)
        given = str(weights or "").strip()
        self.weights = (Path(given).expanduser() if given.endswith(".ckpt")
                        else Path(given or RFD3_WEIGHTS_DIR).expanduser() / RFD3_WEIGHTS_FILE)
        self._report: dict | None = None

    def report(self) -> dict | None:
        return self._report

    def installed(self) -> list:
        """What is missing, found by looking rather than by importing.

        Cheap on purpose. The full probe imports torch and AtomWorks, which is
        half a minute the first time, and this is asked at the local server's
        startup to decide whether there is a runner to offer at all.
        """
        found = []
        if not Path(self.python).exists():
            found.append(f"no RFdiffusion3 interpreter at {self.python} — {self.SETUP}")
        elif not any((Path(self.python).parent.parent / "lib").glob(
                "python3*/site-packages/rfd3")):
            found.append(f"{self.python} has no `rfd3` package beside it, so the install did "
                         f"not finish — {self.SETUP}")
        if not self.weights.is_file():
            found.append(f"no RFdiffusion3 checkpoint at {self.weights} — {self.SETUP}, or "
                         "publish it with deploy/aws/worker/build.sh weights rfdiffusion3")
        return found

    def diagnose(self) -> dict:
        report = {"interpreter": self.python, "weights": [self.weights.name]
                  if self.weights.is_file() else [], "checkpoint": str(self.weights)}
        problems = self.installed()
        if not any("interpreter" in p or "package" in p for p in problems):
            report.update(rfd3_probe(self.python))
            if report.get("error"):
                problems.append(report["error"])
            broken = {name: state for name, state in (report.get("modules") or {}).items()
                      if state != "ok"}
            for name, state in list(broken.items())[:3]:
                problems.append(f"cannot import {name} ({state}) — {self.SETUP}")
            if not report.get("error") and rfd3_device() == "cuda" and not report.get("cuda"):
                problems.append("no CUDA device. On a machine with no card this model runs on "
                                "Apple silicon, or on the CPU when PROTEINCAD_RFD3_DEVICE=cpu "
                                "asks for it, which is slow")
        report["problems"] = problems
        self._report = report
        return report

    def problems(self) -> list:
        return self.diagnose()["problems"]

    # Where a run has got to. Upstream say nothing between the model loading
    # and a batch finishing, so a stage line here is a design and not a step.
    STAGES = (
        ("Outputs will be written", "reading the input"),
        ("Prevalidating", "checking the input with the model's own parser"),
        ("Loading checkpoint", "loading the model"),
        ("RFD3 inference:", "sampling"),
    )

    HINTS = (
        ("could not broadcast input array",
         "the ligand's three-letter code belongs to a different molecule in the chemical "
         "component dictionary, so its atoms do not match. Turn on `ligand is not the PDB's` "
         "(customLigand), which sends it under a name that is not a code."),
        ("not in non-decreasing order",
         "residue numbers go down within a chain. Re-number the structure and send it again."),
        ("no possible symmetry",
         "the input was declared symmetric and is not. Turn `input is already symmetric` off, "
         "or send every copy of the motif arranged about the axis."),
        ("asymmetric motif inputs are not supported",
         "with symmetry on, every part of the input that is held has to be either already "
         "symmetric or named under `leave unsymmetric`."),
        ("no valid selections possible",
         "the total length cannot be reached with this contig: the kept residues plus the "
         "shortest free stretches are already over it, or the longest do not get there."),
        ("convert a mps tensor to float64",
         "partial diffusion cannot run on this Mac's GPU. PROTEINCAD_RFD3_DEVICE=cpu runs it."),
        ("supports at most one chain", "one cyclic chain per design."),
        ("must be a complete de novo canonical peptide",
         "a cyclic peptide is all new residues: nothing kept from the input can be in the ring."),
        ("nonfinite coordinates",
         "the trajectory diverged. Try another seed first; then a lower step scale."),
        ("out of memory", OUT_OF_MEMORY + " For this engine `low memory` is the other thing to "
                          "try, and a symmetric design costs every subunit."),
        ("foundry_device", "the device asked for is not here."),
        ("torch not compiled with cuda", "this environment's torch has no CUDA in it."),
    )

    @staticmethod
    def fault(output: list) -> str:
        """The exception's own line, out of a page of traceback."""
        for index in range(len(output) - 1, -1, -1):
            text = output[index].strip(" │|╭╰─\t")
            if re.match(r"^[\w.]*(Error|Exception|Interrupt)\b", text):
                rest = [line.strip(" │|\t") for line in output[index + 1:index + 4]]
                return " ".join([text] + [r for r in rest if r])[:600]
        return ""

    def explain(self, returncode: int, output: list) -> str:
        joined = "\n".join(output[-60:]).lower()
        hints = [hint for needle, hint in self.HINTS if needle in joined]
        missing = re.search(r"no module named ['\"]([\w.]+)['\"]", joined)
        if missing:
            hints.append(f"{missing.group(1)} is not importable — {self.SETUP}")
        parts = [f"RFdiffusion3 exited with {returncode}"]
        fault = self.fault(output)
        if fault:
            parts.append(fault)
        if hints:
            parts.append("Likely cause: " + "\n  ".join(dict.fromkeys(hints)))
        if not fault:
            parts.append("--- last output ---\n" + "\n".join(
                line for line in output[-20:] if line.strip()))
        return "\n".join(parts)

    def generate(self, spec, job):
        plan = rfd3_plan(spec)
        if plan["problems"]:
            job["error"] = ("this job cannot be run:\n"
                            + "\n".join("  ! " + problem for problem in plan["problems"]))
            return
        missing = self.installed()
        if missing:
            job["error"] = ("cannot run RFdiffusion3 here:\n"
                            + "\n".join("  ! " + problem for problem in missing))
            return
        run = spec.get("run") or {}
        count = max(1, int(run.get("numDesigns") or RFD3_DEFAULT_DESIGNS))
        batch = max(1, min(count, int(run.get("batchSize") or 1)))
        batches = -(-count // batch)
        # Zero is "pick one". A fixed default would make the same job twice the
        # same designs twice, which is the one thing nobody who presses Run
        # again wants -- and the seed that was used comes back on every design,
        # so a run can still be repeated exactly.
        seed = int(run.get("seed") or 0) or random.randint(1, 2 ** 31 - 1)

        work = Path(tempfile.mkdtemp(prefix="proteincad_rfd3_"))
        process = None
        try:
            document = dict(plan["document"])
            if plan["has_input"]:
                source = work / "input.pdb"
                source.write_text(plan["pdb"])
                document["input"] = str(source)
            inputs = work / "job.json"
            inputs.write_text(json.dumps({"design": document}, indent=1))
            out = work / "out"
            out.mkdir()
            command = [
                self.python, "-m", RFD3_MODULE, "design",
                f"out_dir={_hydra_quoted(str(out))}",
                f"inputs={_hydra_quoted(str(inputs))}",
                f"ckpt_path={_hydra_quoted(str(self.weights))}",
                f"n_batches={batches}", f"diffusion_batch_size={batch}",
                f"seed={seed}", "skip_existing=False", "global_prefix=",
                # Their own parser, before the checkpoint loads: a fault in the
                # document is then seconds rather than a model load.
                "prevalidate_inputs=True",
                # No worker processes. They share memory through /dev/shm, and
                # docker's default is 64 MB of it.
                "inference_num_workers=0",
            ] + plan["overrides"]
            if "compile_model=False" in plan["overrides"]:
                command.append("inference_kernel_backend=torch")
            job["log"] = " ".join(command) + "\n" + json.dumps({"design": document})
            print("[proteincad] " + " ".join(command), flush=True)
            for note in plan["notes"]:
                print("[proteincad] " + note, flush=True)

            process = subprocess.Popen(
                command, cwd=str(work), env=rfd3_environment(spec, work),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            lines: queue.Queue = queue.Queue()
            reader = threading.Thread(
                target=lambda: [lines.put(line) for line in process.stdout], daemon=True)
            reader.start()
            output: list = []
            seen: set = set()
            job["stage"] = "starting"

            def collect():
                """Pick up designs as they land. The JSON is written after the
                coordinates, so a JSON that parses is a design that is whole."""
                for path in sorted(out.glob("design_*_model_*.json")):
                    if path.name in seen or len(job["designs"]) >= count:
                        continue
                    coordinates_file = path.with_suffix(".cif.gz")
                    try:
                        sidecar = json.loads(path.read_text())
                        atoms = rfd3_cif_atoms(
                            gzip.decompress(coordinates_file.read_bytes()).decode())
                    except (OSError, EOFError, ValueError):
                        continue              # still being written
                    seen.add(path.name)
                    pdb, metrics = rfd3_design(plan, atoms, sidecar)
                    job["designs"].append({
                        "name": f"rfd3_{len(job['designs']) + 1:02d}",
                        "pdb": pdb, "metrics": metrics})
                    job["progress"] = len(job["designs"])
                    job["stage"] = f"designed {len(job['designs'])} of {count}"

            while True:
                if job["cancel"]:
                    process.terminate()
                    return
                try:
                    text = lines.get(timeout=0.5).rstrip()
                except queue.Empty:
                    text = None
                if text is not None:
                    if not any(noise in text for noise in self.NOISE):
                        print(text[:240], flush=True)
                        output.append(text[:400])
                        del output[:-400]
                        for needle, stage in self.STAGES:
                            if needle in text:
                                job["stage"] = (
                                    f"sampling design {len(job['designs']) + 1} of {count}"
                                    if stage == "sampling" else stage)
                elif process.poll() is not None and not reader.is_alive():
                    break
                collect()
            collect()
            if process.returncode not in (0, None) and not job["designs"]:
                job["error"] = self.explain(process.returncode, output)
            elif not job["designs"]:
                job["error"] = ("RFdiffusion3 finished and wrote no designs.\n"
                                + "\n".join(output[-12:]))
            elif len(job["designs"]) < count:
                job["stage"] = (f"{len(job['designs'])} of {count} designs; the run then stopped: "
                                + (self.fault(output) or f"exit {process.returncode}"))
        finally:
            if process is not None and process.poll() is None:
                process.kill()
            shutil.rmtree(work, ignore_errors=True)

    # Said once per run by the libraries, and never about the design.
    NOISE = ("VAR_NAME", "MIRROR_PATH not set", "hydra.searchpath", "MallocStackLogging",
             "atomworks.io repository", "warnings.warn(", "chem_comp_source",
             "always build all assemblies")


# ------------------------------------------------- stage two: sequence, fold


class ProteinMPNN:
    """Chooses the amino acids for a backbone.

    RFdiffusion returns a shape. Every residue in it is glycine, because the
    model was never asked to pick one, so what comes back is not yet a protein
    that could be ordered or expressed. ProteinMPNN is the step that picks --
    given the backbone *and* the target it sits against, so the interface
    residues are chosen for the surface they will actually touch.

    It costs seconds and a few megabytes, which is why it belongs in the loop
    rather than behind a separate opt-in.
    """

    def __init__(self, repo, python: str = sys.executable):
        self.repo = Path(repo)
        self.python = python

    @property
    def script(self) -> Path:
        return self.repo / "protein_mpnn_run.py"

    def problems(self) -> list:
        if not self.script.is_file():
            return [f"no ProteinMPNN at {self.repo} — run: python colab_worker.py setup"]
        return []

    # ProteinMPNN's own alphabet order, which is what `--bias_by_res_jsonl`
    # indexes into. Written out rather than derived: a wrong order here is a
    # silent bias on the wrong amino acid.
    ALPHABET = "ACDEFGHIKLMNPQRSTVWYX"

    # What a bilayer asks of a sequence. Inside the hydrophobic core, lipid
    # tails: the aliphatics and the big aromatics. Buried charge costs tens of
    # kJ/mol to desolvate, so it is pushed down hard rather than merely left
    # unfavoured -- that single term is most of the difference between a bundle
    # that inserts and one that aggregates. The headgroup bands either side get
    # the interfacial anchors real membrane proteins are full of: tryptophan
    # and tyrosine sit in them, and lysine and arginine reach through them to
    # the phosphates, which is why they are favoured at the rim and suppressed
    # in the core.
    MEMBRANE_BIAS = {
        "core": {**{a: 1.0 for a in "AILVFM"}, **{a: -2.0 for a in "DEKRNQH"}},
        "headgroup": {**{a: 0.75 for a in "WY"}, **{a: 0.25 for a in "FKR"}},
        "water": {},
    }

    def design(self, pdb_path: Path, chains: list, count: int, temperature: float,
               seed: int, work: Path, lengths: list | None = None,
               tied: list | None = None, membrane: dict | None = None,
               fixed: dict | None = None, weights: list | None = None) -> list:
        """Sequences for `chains`, everything else held as context. Best first.

        Several chains are as ordinary here as one: ProteinMPNN takes a
        space-separated list and designs all of them together, which is what
        makes it the right tool for a binder whose chain count is decided by the
        crop rather than by the user.

        `tied` names chains that must come back with the *same* sequence. A ring
        is N copies of one subunit, so untying them designs N different proteins
        that merely share a shape -- not a homo-oligomer, and not something that
        can be expressed from one gene.

        `weights` is one number per tied chain, and negative is meaningful: see
        `tie_file`, which writes them. Without them a multi-state job returns a
        sequence compatible with every state, which is not a switch.
        """
        out = work / "mpnn"
        command = [
            self.python, str(self.script),
            "--pdb_path", str(pdb_path),
            # Designs these chains and keeps the rest fixed, which is exactly the
            # binder case: the target keeps its own sequence and is seen, not
            # rewritten.
            "--pdb_path_chains", " ".join(chains),
            "--out_folder", str(out),
            "--num_seq_per_target", str(count),
            "--sampling_temp", str(temperature),
            # ProteinMPNN reads 0 as "choose one for me", so a job left on the
            # default seed varies between runs where a backbone job would not.
            "--seed", str(seed),
            "--batch_size", "1",
        ]
        if tied and (len(tied) > 1 or not isinstance(tied[0], str)):
            path = self.tie_file(pdb_path, tied, lengths, chains, work, weights)
            command += ["--tied_positions_jsonl", str(path)]
        if fixed and any(fixed.values()):
            path = self.fixed_file(pdb_path, fixed, chains, work)
            command += ["--fixed_positions_jsonl", str(path)]
        if membrane:
            path, counts = self.bias_file(pdb_path, membrane, work)
            command += ["--bias_by_res_jsonl", str(path)]
            print(f"[proteincad] membrane bias: {counts['core']} residues in the bilayer "
                  f"core, {counts['headgroup']} in the headgroups, {counts['water']} in "
                  f"water", flush=True)
        done = subprocess.run(command, cwd=str(self.repo), capture_output=True, text=True)
        fasta = out / "seqs" / (pdb_path.stem + ".fa")
        if not fasta.is_file():
            tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-12:]
            raise SetupError("ProteinMPNN wrote no sequences:\n" + "\n".join(tail))
        return self.read_fasta(fasta.read_text(), lengths)

    # ------------------------------------------------ scoring a given sequence
    #
    # Read in ProteinMPNN's own interpreter rather than this one, because that
    # is where numpy is: the worker itself is standard library, and reading the
    # real arrays beats parsing the four-decimal line it prints to stdout.
    SCORE_READER = (
        "import json, sys, numpy as np\n"
        "out = []\n"
        "for path in sys.argv[1:]:\n"
        "    d = np.load(path)\n"
        "    s = np.asarray(d['score'])\n"
        "    out.append({'score': float(s.mean()), 'spread': float(s.std()),\n"
        "                'orders': int(s.size)})\n"
        "print('SCORES ' + json.dumps(out))\n")

    def score_only(self, pdb_path: Path, chains: list, sequences: list, work: Path,
                   seed: int = 0, orders: int = 8) -> list:
        """The mean negative log probability of each sequence, given this backbone.

        ProteinMPNN's `--score_only`, which reads sequences from a fasta and
        writes one `.npz` for each. Lower is better: it is the mean over the
        designed residues of -log p(residue), so it is a likelihood under the
        design model -- NOT a free energy, an affinity, or a fold check.

        The fasta records are the designed chains joined by `/`, in
        ALPHABETICAL order of chain id. That is ProteinMPNN's convention, not a
        choice: `tied_featurize` does `masked_chains.sort()` and the run script
        then fills the sequence in from position zero with
        `S[:,:input_seq_length] = S_input`. A fasta written in the order the
        caller happened to name the chains would score a permuted sequence and
        return a perfectly plausible number for it.

        `orders` is `--num_seq_per_target`, which under `--score_only` is how
        many random decoding orders each sequence is scored in rather than how
        many sequences to make. An autoregressive score depends on the order it
        decodes in, so the mean over several is the number to report and the
        spread says how much the order mattered.
        """
        order = sorted(chains)
        # Its own directory, because a caller scoring several states wants one
        # per state and should not have to make them.
        work.mkdir(parents=True, exist_ok=True)
        fasta = work / "score_in.fa"
        fasta.write_text("".join(
            f">seq_{n}\n" + "/".join(parts[chains.index(c)] for c in order) + "\n"
            for n, parts in enumerate(sequences)))
        out = work / "score_out"
        done = subprocess.run(
            [self.python, str(self.script),
             "--pdb_path", str(pdb_path),
             "--pdb_path_chains", " ".join(order),
             "--out_folder", str(out),
             "--score_only", "1",
             "--path_to_fasta", str(fasta),
             "--num_seq_per_target", str(orders),
             "--seed", str(seed),
             "--batch_size", "1"],
            cwd=str(self.repo), capture_output=True, text=True)
        # One file per fasta record, numbered from 1; `_pdb` is the structure's
        # own sequence, which is not what was asked about.
        made = [out / "score_only" / f"{pdb_path.stem}_fasta_{n + 1}.npz"
                for n in range(len(sequences))]
        missing = [path for path in made if not path.is_file()]
        if missing:
            tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-12:]
            raise SetupError("ProteinMPNN scored no sequences:\n" + "\n".join(tail))
        read = subprocess.run([self.python, "-c", self.SCORE_READER] + [str(p) for p in made],
                              capture_output=True, text=True)
        for line in reversed((read.stdout or "").splitlines()):
            if line.startswith("SCORES "):
                return json.loads(line[7:])
        tail = ((read.stdout or "") + (read.stderr or "")).strip().splitlines()[-8:]
        raise SetupError("could not read the scores back:\n" + "\n".join(tail))

    @staticmethod
    def fixed_file(pdb_path: Path, fixed: dict, chains: list, work: Path) -> Path:
        """ProteinMPNN's fixed-positions file: which residues of a designed
        chain keep their identity.

        An active site is the reason this exists. A protein designed around four
        catalytic residues is not that protein once they have been redesigned,
        and a sequence job with no way to say so would redesign them and report
        a good score.

        One-based positions along the chain, keyed by the pdb's own stem, with
        an entry for every designed chain -- ProteinMPNN indexes the dictionary
        with each of them and raises on one that is missing. Written here rather
        than by `helper_scripts/make_fixed_positions_dict.py` for the reason
        `tie_file` is.
        """
        table = {chain: sorted({int(i) for i in fixed.get(chain) or []}) for chain in chains}
        path = work / "fixed.jsonl"
        path.write_text(json.dumps({pdb_path.stem: table}) + "\n")
        return path

    @classmethod
    def bias_file(cls, pdb_path: Path, membrane: dict, work: Path) -> tuple:
        """ProteinMPNN's per-residue bias file, written from a bilayer slab.

        Nothing in ProteinMPNN knows what a membrane is. It knows backbones,
        and it has one opening through which anything else can be said:
        `--bias_by_res_jsonl`, a number added to the logit of every amino acid
        at every position. So "this residue faces lipid" becomes "here, push
        leucine up and glutamate down", which is a statement it can act on.

        The slab is given as geometry -- a normal, a centre along it, a
        thickness -- rather than as a list of residues, and the zones are worked
        out here from the coordinates in the file being designed. That is the
        whole reason it is geometry: a residue list would have to be indexed
        the same way ProteinMPNN indexes the same PDB, and the two disagreeing
        by one residue is a bias applied to the wrong position with nothing to
        show it happened.

        Returns the path and how many residues landed in each zone, so a run
        can say what it did rather than only that it did something.
        """
        normal = membrane.get("normal") or {}
        direction = [float(v) for v in (normal.get("direction") or [0.0, 0.0, 1.0])]
        point = [float(v) for v in (normal.get("point") or [0.0, 0.0, 0.0])]
        length = math.sqrt(sum(v * v for v in direction))
        if length < 1e-9:
            raise SetupError("the membrane normal has no direction")
        direction = [v / length for v in direction]
        half = float(membrane.get("thickness", 30.0)) / 2.0
        centre = float(membrane.get("centre", 0.0))
        rim = float(membrane.get("headgroup", 5.0))

        # CA atoms in file order, per chain: the same order ProteinMPNN's own
        # parser builds its sequence in.
        per_chain: dict = {}
        for line in atom_lines(pdb_path.read_text()):
            if line[12:16].strip() != "CA":
                continue
            offset = sum((float(line[30 + 8 * k:38 + 8 * k]) - point[k]) * direction[k]
                         for k in range(3))
            away = abs(offset - centre)
            zone = "core" if away <= half else ("headgroup" if away <= half + rim else "water")
            per_chain.setdefault(line[21], []).append(zone)

        if not per_chain:
            raise SetupError("no alpha carbons in the file to place in a bilayer")

        counts = {"core": 0, "headgroup": 0, "water": 0}
        bias: dict = {}
        for chain, zones in per_chain.items():
            rows = []
            for zone in zones:
                counts[zone] += 1
                table = cls.MEMBRANE_BIAS[zone]
                rows.append([table.get(letter, 0.0) for letter in cls.ALPHABET])
            bias[chain] = rows

        path = work / "bias.jsonl"
        path.write_text(json.dumps({pdb_path.stem: bias}) + "\n")
        return path, counts

    @staticmethod
    def tie_file(pdb_path: Path, tied: list, lengths: list | None,
                 chains: list, work: Path, weights: list | None = None) -> Path:
        """ProteinMPNN's tied-positions file: residue i of every tied chain, as one group.

        The format is one JSON object keyed by the pdb's own stem, holding a
        list of groups; each group is `{chain: [residue number]}` for the chains
        that must agree at that position. This is what
        `helper_scripts/make_tied_positions_dict.py --homooligomer 1` writes,
        built here instead so a run needs nothing from the checkout but the
        model.

        `tied` is either one set of chains -- `["B", "C", "D"]`, the ring case --
        or several, `[["B", "E"], ["C", "F"]]`, which is what multi-state design
        needs: the same backbone in two conformations, position i of each tied
        to position i of the other so one sequence is chosen that scores in
        both. Tying all six chains of two three-chain states together instead
        would also tie the three chains *within* each state to each other,
        which is a different and usually wrong claim.

        Tied chains must be the same length -- they are the same subunit, or the
        same subunit in another state -- so the shortest decides, and a mismatch
        ties what overlaps rather than failing a GPU run over an off-by-one at
        the end of a ring.

        `weights` turns compatibility into preference. ProteinMPNN's tied
        decoding reads a second, weighted form of each entry --
        `{chain: [[position], [weight]]}` instead of `{chain: [position]}` --
        and `tied_featurize` copies that weight into `tied_beta`
        (protein_mpnn_utils.py, `tied_beta[start_idx+v[0][v_count]-1] =
        v[1][v_count]`). `tied_sample` then combines the states as
        `logits += tied_beta[t]*(W_out(h_V_t)/temperature)/len(t_list)`, so a
        negative weight SUBTRACTS that state's logits: the residues it prefers
        become less likely, which is negative design. Every entry is written in
        the weighted form once any weight is given, because a file mixing the
        two forms is read inconsistently by that same loop.
        """
        sizes = dict(zip(chains, lengths or []))
        sets = [list(tied)] if tied and isinstance(tied[0], str) else [list(s) for s in tied]
        rows = [list(r) for r in (weights or [])]
        weighted = any(w != 1 for row in rows for w in row)
        groups = []
        for position, members in enumerate(sets):
            if len(members) < 2:
                continue
            shared = min((sizes[c] for c in members if c in sizes), default=0)
            if not shared:
                raise SetupError(f"cannot tie {', '.join(members)}: no residue counts for them")
            if not weighted:
                groups += [{chain: [i] for chain in members} for i in range(1, shared + 1)]
                continue
            row = rows[position] if position < len(rows) else []
            if len(row) != len(members):
                raise SetupError(
                    f"cannot weight the tie of {', '.join(members)}: {len(members)} chains "
                    f"and {len(row)} weights. One weight per chain, in the chains' order")
            beta = dict(zip(members, row))
            groups += [{chain: [[i], [float(beta[chain])]] for chain in members}
                       for i in range(1, shared + 1)]
        if not groups:
            raise SetupError("nothing to tie: every group named fewer than two chains")
        path = work / "tied.jsonl"
        path.write_text(json.dumps({pdb_path.stem: groups}) + "\n")
        return path

    @staticmethod
    def read_fasta(text: str, lengths: list | None = None) -> list:
        """(sequences, score) per design, best first -- one sequence per chain.

        ProteinMPNN writes one record per sample and opens the file with the
        input's own sequence for comparison -- that first record is not a design
        and is dropped. Score is the mean negative log likelihood of the
        sequence it chose, so lower is better.

        Chains within a record are joined by `/`. Current builds write only the
        designed ones, older builds wrote the context alongside, so when the
        count does not match the chains that were asked for, the pieces are
        picked out by length instead. Worth the lines: the failure otherwise is a
        sequence that quietly belongs to the target.
        """
        records, header, parts = [], None, []
        for line in text.splitlines():
            if line.startswith(">"):
                if header is not None:
                    records.append((header, "".join(parts)))
                header, parts = line[1:], []
            elif line.strip():
                parts.append(line.strip())
        if header is not None:
            records.append((header, "".join(parts)))

        designs = []
        for header, sequence in records[1:]:
            pieces = [piece for piece in sequence.split("/") if piece]
            if not pieces:
                continue
            if lengths and len(pieces) != len(lengths):
                wanted, picked = list(lengths), []
                for piece in pieces:
                    if len(piece) in wanted:
                        wanted.remove(len(piece))
                        picked.append(piece)
                if len(picked) == len(lengths):
                    pieces = picked
            score = re.search(r"\bscore=([-\d.]+)", header)
            designs.append((pieces, round(float(score.group(1)), 4) if score else None))
        designs.sort(key=lambda pair: (pair[1] is None, pair[1]))
        return designs


# ---------------------------------------------- stage two: sequence, with LigandMPNN


def chain_residues(pdb_text: str) -> dict:
    """{chain: [(number, insertion code, residue name)]} in file order.

    The same residues `alpha_carbons` counts -- a calcium ion is also an atom
    called CA -- so that a length asked of one is the length of the other.
    """
    out: dict = {}
    for line in atom_lines(pdb_text):
        if line[12:16].strip() != "CA":
            continue
        name = line[17:20].strip().upper()
        if name == "CA" or line[76:78].strip().upper() not in ("", "C"):
            continue
        out.setdefault(line[21], []).append((int(line[22:26]), line[26].strip(), name))
    return out


# ------------------------------------ did the design realize the preference?
#
# A weight is an objective, not a measurement. `tiedWeights` asks the sampler
# to favour one conformation over another, and until now nothing in the reply
# said whether the sequence that came back actually does -- so "designed with
# weight -0.5" was being read as "prefers the closed state". Those are two
# different claims and the second one needs a number.
#
# The number is ProteinMPNN's `--score_only` against each state on its own: the
# mean negative log probability of the sequence given that backbone, averaged
# over random decoding orders. Lower means the sequence suits that backbone
# better, so a design that realized its preference scores LOWER on the state it
# was weighted towards.
#
# Two things it is not. It is not a free energy -- there is no ensemble here and
# no solvent, and the difference between two of these numbers is not a
# delta-delta-G in any units. And it is the same model family that chose the
# sequence, so a model preferring its own output is the weakest evidence there
# is.
#
# Which is why the control is reported beside it. The control is the designed
# sequence shuffled: same residues, same composition, arrangement destroyed. If
# the control shows the same gap then the gap belongs to the two backbones and
# not to the design -- one conformation is simply easier to write any sequence
# for -- and the design has realized nothing. The gap that means something is
# the design's minus the control's, which is what `realized` reports.
NO_PREFERENCE_SCORE = (
    "LigandMPNN cannot score a sequence it was given. It runs here through Foundry's "
    "`MPNNInferenceEngine`, which designs and returns its own confidence but exposes no "
    "score-a-given-sequence entry, so a realized preference for a LigandMPNN design is "
    "measured with ProteinMPNN instead -- which cannot see the ion. For a switch that "
    "turns on a bound ion, read the number as backbone preference only.")


def scrambled(parts: list, seed: int) -> list:
    """The same residues in a shuffled order, chain by chain.

    Within each chain rather than across them, so the chain lengths survive: a
    score is taken against one backbone and a sequence of the wrong length for
    it cannot be scored at all. Composition is held fixed on purpose -- the
    control has to differ from the design in arrangement and nothing else, or
    it is measuring amino-acid content instead of design.
    """
    rng = random.Random(seed)
    out = []
    for part in parts:
        letters = list(part)
        rng.shuffle(letters)
        out.append("".join(letters))
    return out


def realized_preference(mpnn, pdb_text: str, run: dict, sequences: list, chains: list,
                        work: Path, seed: int = 0, designed_by: str = "proteinmpnn",
                        shuffles: int = 3) -> list:
    """One `preference` block per design, or `[]` when there is nothing to compare.

    `run["stateChains"]` is what says this is a multi-state job at all. It
    cannot be inferred from the tie groups: a ring of three subunits and a
    three-state design both arrive as one group three chains wide, and only one
    of them has conformations to score a sequence against separately.

    Each state is scored on its own file, holding only that state's chains. That
    is deliberate -- it is the one measurement in this pipeline that the states
    being in one file cannot distort, because it never reads the joined file.
    """
    states = [[c for c in group if c in chains]
              for group in (run.get("stateChains") or [])
              if isinstance(group, (list, tuple))]
    states = [group for group in states if group]
    if len(states) < 2 or not sequences:
        return []

    lines = list(atom_lines(pdb_text))
    designs = [list(parts) for parts, _ in sequences]
    # Several shuffles per design, not one. Measured on a 40-degree calmodulin
    # hinge, 30 Nov 2026: one shuffle gave control margins scattered between
    # 0.02 and 0.135 with no trend in the weight, which is wider than every
    # margin it was supposed to be the baseline for -- so a single shuffle
    # turned a real signal into noise and `realized` into a coin toss. The mean
    # over `shuffles` is the baseline and the spread over them says whether it
    # is resolved at all.
    shuffles = max(1, int(shuffles))
    controls = [scrambled(parts, seed + 31 * n + k)
                for n, parts in enumerate(designs) for k in range(shuffles)]

    per_state: list = []
    for index, group in enumerate(states):
        path = work / f"preference_state_{index}.pdb"
        path.write_text("\n".join(
            line for line in lines if line[21] in group) + "\nEND\n")
        asked = [[parts[chains.index(c)] for c in group] for parts in designs + controls]
        try:
            scored = mpnn.score_only(path, group, asked, work / f"preference_{index}",
                                     seed=seed)
        except SetupError as error:
            return [{"not_computed": str(error).splitlines()[0][:240]}] * len(designs)
        per_state.append(scored)

    def margin_of(scores: list) -> float:
        """How far the best state is clear of the next best. Lower is better, so
        the preferred state is the lowest-scoring one."""
        ordered = sorted(scores)
        return ordered[1] - ordered[0]

    out = []
    for n in range(len(designs)):
        mine = [{"state": k, "chains": states[k], **per_state[k][n]}
                for k in range(len(states))]
        # Each shuffle of this design, scored against every state.
        shuffled = [[per_state[k][len(designs) + n * shuffles + i]["score"]
                     for k in range(len(states))] for i in range(shuffles)]
        margins = [margin_of(row) for row in shuffled]
        mean = sum(margins) / len(margins)
        spread = (sum((m - mean) ** 2 for m in margins) / len(margins)) ** 0.5
        block = {
            "scorer": "proteinmpnn",
            "states": mine,
            "prefers": min(mine, key=lambda x: x["score"])["state"],
            "margin": round(margin_of([x["score"] for x in mine]), 4),
            "control": {
                "shuffles": shuffles,
                "margin": round(mean, 4),
                "spread": round(spread, 4),
                "prefers": [sorted(range(len(states)), key=lambda k: row[k])[0]
                            for row in shuffled],
            },
            "units": "mean negative log likelihood per residue, lower is better; "
                     "not a free energy",
        }
        # What the design did that shuffling its own residues would not. A
        # margin the control reproduces belongs to the pair of backbones rather
        # than to the design.
        block["realized"] = round(block["margin"] - mean, 4)
        # The honest reading, so a small number is not quoted as a preference.
        # Two spreads to clear: the control's scatter and the decoding order's.
        noise = spread + max(x.get("spread") or 0.0 for x in mine)
        if abs(block["realized"]) <= noise:
            block["verdict"] = (f"within noise: {block['realized']:+.4f} against {noise:.4f} "
                                "of control scatter and decoding-order spread, so this design "
                                "shows no preference that shuffling its own residues would not")
        elif block["realized"] > 0:
            block["verdict"] = (f"prefers state {block['prefers']} by {block['realized']:+.4f} "
                                f"beyond its shuffled control ({noise:.4f} of noise)")
        else:
            block["verdict"] = (f"more even-handed than its own shuffled control by "
                                f"{-block['realized']:.4f}, which is what compatibility "
                                "across the states looks like")
        if designed_by != "proteinmpnn":
            block["caveat"] = NO_PREFERENCE_SCORE
        out.append(block)
    return out


# Word for word the Python's, and the JS's: `NO_LIGANDMPNN_WEIGHTS` in
# agent_tools.py and in web/src/agent/tools.js say the same sentence, because a
# refusal worded twice is a refusal that will eventually disagree with itself.
NO_LIGANDMPNN_WEIGHTS = (
    "LigandMPNN cannot weight a conformation. It runs here through Foundry's sampler, "
    "which ties chains by name and takes no per-chain coefficient, so a weighted job "
    "would quietly return a sequence compatible with every state -- which is not a "
    "switch -- while the reply called it a preference. ProteinMPNN carries weights: its "
    "tied decoding sums the states' logits and a negative weight subtracts one. Name "
    "`proteinmpnn` as the `sequencer` for a weighted multi-state job. But a weight is not "
    "the only way to tell two states apart, and for an ion it is not the best one: "
    "LigandMPNN conditions each residue on the ligand atoms nearest it, and the states go "
    "into the file clear of one another, so an ion placed in one state alone makes that "
    "state holo and the other apo in a single UNWEIGHTED tied job. That asks for one "
    "sequence suiting the closed state with its ion and the open state without it, which "
    "is what a conditional crosslink is -- and it keeps the model that can see the ion.")


def ligandmpnn_plan(residues: dict, chains: list, tied=None, fixed=None, weights=None) -> dict:
    """What a LigandMPNN run is told, and a SetupError for what it cannot be.

    One function for the same reason `rfd3_plan` is one: what is refused and what
    is run cannot disagree. Everything refused here is something LigandMPNN
    would do wrongly without saying so, or something its parser cannot name.

      held   `A12`-style ids of the residues that keep their identity
      tied   groups of chains that share one sequence, as lists of chain ids
      index  {chain: [positions along it that are held]}, for checking the answer
    """
    # First, because it costs nothing and everything below is about a run that
    # is not going to happen.
    if any(w != 1 for row in (weights or []) for w in row):
        raise SetupError(NO_LIGANDMPNN_WEIGHTS)
    for chain in chains:
        if not (len(chain) == 1 and chain.isalpha()):
            raise SetupError(f"LigandMPNN names chains by letter, and `{chain}` is not one. "
                             "Rename the chain, or design this one with ProteinMPNN")
        if chain not in residues:
            raise SetupError(f"chain {chain} has no residues to design: the file has "
                             f"{', '.join(sorted(residues)) or 'none'}")

    # Positions are ProteinMPNN's: one-based from the chain's first residue number,
    # gaps counted, which is what `position_table` writes. Turned back into the
    # residues they name, and refused if the file has no such residue.
    held: list = []
    index: dict = {}
    for chain, positions in (fixed or {}).items():
        if chain not in chains or not positions:
            continue
        numbers = [number for number, _, _ in residues[chain]]
        first = min(numbers)
        for position in sorted({int(p) for p in positions}):
            number = first + position - 1
            if number not in numbers:
                raise SetupError(f"position {position} of chain {chain} is residue {number}, "
                                 "which the file does not have")
            at = numbers.index(number)
            if number < 0:
                raise SetupError(f"residue {chain}{number} is numbered below zero, which "
                                 "LigandMPNN cannot be told to hold")
            held.append(f"{chain}{number}{residues[chain][at][1]}")
            index.setdefault(chain, []).append(at)

    groups: list = []
    given = [tied] if tied and isinstance(tied[0], str) else [list(g) for g in (tied or [])]
    for group in given:
        group = [c for c in group if c in chains]
        if len(group) < 2:
            continue
        sizes = {c: len(residues[c]) for c in group}
        if len(set(sizes.values())) != 1:
            raise SetupError("LigandMPNN ties chains position by position, and these are not the "
                             "same length: " + ", ".join(f"{c} has {n}" for c, n in sizes.items()))
        # The measured fault: a residue held in some of the chains of a tie is
        # redesigned, and no error says so. Held in all of them, it is kept.
        marked = {c: sorted(index.get(c, [])) for c in group}
        if len({tuple(v) for v in marked.values()}) != 1:
            raise SetupError(
                f"chains {', '.join(group)} are tied, and the residues held in them differ "
                f"({'; '.join(f'{c}: {len(v)}' for c, v in marked.items())}). LigandMPNN "
                "redesigns a held residue unless it is held in every chain of the tie, "
                "so this is refused. Hold the same positions in each, or none")
        groups.append(group)
    seen: dict = {}
    for number, group in enumerate(groups):
        for chain in group:
            if chain in seen and seen[chain] != number:
                raise SetupError(f"chain {chain} is in two tie groups")
            seen[chain] = number
    for chain in chains:
        if chain in index and len(index[chain]) >= len(residues[chain]):
            raise SetupError(f"every residue of chain {chain} is held, so there is "
                             "nothing in it to design")
    return {"held": held, "tied": groups, "index": index}


# Run in RFdiffusion3's interpreter, where `mpnn` is, and asked the awkward way:
# a request file in, a result file out, and progress as lines on stdout. The
# sampler is `MPNNInferenceEngine`, which is the public entry of the package and
# not its command line, so a design is one call and its confidences come back as
# numbers rather than as a header to be parsed.
LIGANDMPNN_SCRIPT_NAME = "proteincad_ligandmpnn_run.py"
LIGANDMPNN_SCRIPT = r'''
import json, sys, warnings
warnings.filterwarnings("ignore")

request = json.load(open(sys.argv[1]))


def stage(text):
    print("STAGE " + text, flush=True)


def stop(reason):
    print("FAILED " + reason, flush=True)
    sys.exit(1)


stage("loading LigandMPNN")
try:
    import numpy as np
    import torch
    from collections import Counter
    from importlib.metadata import version
    from atomworks.constants import DICT_THREE_TO_ONE, STANDARD_AA, UNKNOWN_AA
    from atomworks.ml.utils.token import get_token_starts
    from mpnn.inference_engines.mpnn import MPNNInferenceEngine
    from mpnn.utils.inference import MPNNInferenceInput
except BaseException as error:
    stop("could not import LigandMPNN from rc-foundry: %s: %s" % (type(error).__name__, error))

device = request.get("device") or ("cuda" if torch.cuda.is_available() else "cpu")
stage("loading the checkpoint on " + device)
try:
    engine = MPNNInferenceEngine(
        model_type="ligand_mpnn", checkpoint_path=request["checkpoint"],
        is_legacy_weights=True, out_directory=None, write_fasta=False,
        write_structures=False, device=device)
except BaseException as error:
    stop("could not load %s: %s: %s" % (request["checkpoint"], type(error).__name__, error))

chains = list(request["chains"])
count = int(request["count"])
per = max(1, min(count, int(request.get("batch") or 8)))
spec = {"structure_path": request["pdb"], "name": "design", "seed": int(request["seed"]),
        "batch_size": per, "number_of_batches": -(-count // per),
        "temperature": float(request["temperature"]),
        "atomize_side_chains": bool(request.get("side_chains"))}

if request.get("held"):
    # Residue by residue, which is the only way to leave some of a chain alone.
    # The ids come from the structure as it was parsed, not from the request, so
    # a residue the parser dropped cannot be named and then refused.
    stage("reading the structure")
    probe = MPNNInferenceInput.from_atom_array_and_dict(
        input_dict={"structure_path": request["pdb"], "name": "design"})
    tokens = probe.atom_array[get_token_starts(probe.atom_array)]
    aminoacid = np.isin(tokens.res_name, list(STANDARD_AA) + [UNKNOWN_AA])
    held, designed = set(request["held"]), []
    for chain, number, icode in zip(tokens.chain_id[aminoacid], tokens.res_id[aminoacid],
                                    tokens.ins_code[aminoacid]):
        if str(chain) not in chains:
            continue
        if int(number) < 0:
            stop("residue %s%d is numbered below zero, which LigandMPNN cannot be told "
                 "to design" % (chain, number))
        name = "%s%d%s" % (chain, int(number), str(icode or ""))
        if name not in held:
            designed.append(name)
    if not designed:
        stop("every residue of the designed chains is held")
    spec["designed_residues"] = designed
else:
    spec["designed_chains"] = chains
if request.get("tied"):
    spec["homo_oligomer_chains"] = request["tied"]
if request.get("bias"):
    spec["bias_per_residue"] = request["bias"]

stage("designing %d sequence%s" % (count, "" if count == 1 else "s"))
try:
    outputs = engine.run(input_dicts=[spec])[:count]
except BaseException as error:
    stop("%s: %s" % (type(error).__name__, str(error)[:600]))
if not outputs:
    stop("LigandMPNN returned no sequences")


def residues_of(array):
    keep = array[~array.atomize]
    return keep[get_token_starts(keep)]


designs, ids = [], {}
for output in outputs:
    tokens = residues_of(output.atom_array)
    sequences = {}
    for chain in chains:
        pick = tokens[tokens.chain_id == chain]
        sequences[chain] = "".join(
            DICT_THREE_TO_ONE.get(str(name), DICT_THREE_TO_ONE[UNKNOWN_AA]) for name in pick.res_name)
        ids.setdefault(chain, [[int(i), str(c or "")] for i, c in zip(pick.res_id, pick.ins_code)])
    said = output.output_dict
    designs.append({"sequences": sequences, "confidence": float(said["confidence"]),
                    "ligand_confidence": said.get("ligand_interface_confidence")})

seen = outputs[0].atom_array
around = seen[seen.atomize]
bound = {(str(c), int(r), str(n)) for c, r, n in zip(around.chain_id, around.res_id, around.res_name)}
context = Counter(name for _, _, name in bound)
json.dump({"designs": designs, "ids": ids, "context": dict(context),
           "context_atoms": int(seen.atomize.sum()), "device": device,
           "foundry": version("rc-foundry")}, open(request["out"], "w"))
stage("done")
'''


class Designed(tuple):
    """A sequence design as a pair, `(per-chain sequences, score)`, which is what
    ProteinMPNN gives and what every reader of one unpacks -- plus what else the
    designer knew about it, in `extra`.

    A tuple so that nothing that took a pair has to change. The extra is for the
    one place that writes a design's metrics."""

    extra: dict = {}


class LigandMPNN:
    """Chooses the amino acids for a backbone, with the ligands, ions and nucleic
    acid around it in view.

    The same job as `ProteinMPNN` and the same answer -- a sequence for every
    chain asked for, best first, with a score that is the mean negative log
    likelihood of the sequence it chose -- from a model that can condition on
    what is bound. It is not a better ProteinMPNN: with nothing bound it has
    only a smaller neighbourhood to work from (32 neighbours against 48), so
    `sequencer: auto` uses it only where there is something for it to see.
    """

    name = "ligandmpnn"

    def __init__(self, python: str = "", weights: str = ""):
        self.python = str(python or LIGANDMPNN_PYTHON)
        self.weights = Path(str(weights or "") or LIGANDMPNN_WEIGHTS_DIR).expanduser()
        self.found: dict = {}
        self._probed: list | None = None

    SETUP = "run `python colab_worker.py setup --only ligandmpnn`"

    def installed(self, noise=None) -> list:
        """What is missing, by looking. Cheap, so it can be asked at startup."""
        out = []
        if not Path(self.python).exists():
            out.append(f"no interpreter at {self.python}, and LigandMPNN runs in the one "
                       f"RFdiffusion3 was installed into — {self.SETUP}")
        try:
            name = ligandmpnn_checkpoint(noise)
        except SetupError as error:
            return out + [str(error)]
        entry = LIGANDMPNN_WEIGHTS[name]
        path = self.weights / name
        if not path.is_file():
            out.append(f"no {name} at {path} — {self.SETUP}, or publish it with "
                       "deploy/aws/worker/build.sh weights ligandmpnn")
        elif path.stat().st_size != entry["bytes"]:
            out.append(f"{path} is {path.stat().st_size} bytes and should be "
                       f"{entry['bytes']} — fetch it again")
        return out

    def problems(self, noise=None) -> list:
        """What is wrong, including that the package does not import. The probe
        imports torch, so it is asked once; the files are looked at every time."""
        found = self.installed(noise)
        if found:
            return found
        if self._probed is None:
            self.found = ligandmpnn_probe(self.python)
            bad = [self.found["error"]] if self.found.get("error") else []
            bad += [f"cannot import {name} ({state}) — {self.SETUP}"
                    for name, state in (self.found.get("modules") or {}).items()
                    if state != "ok"][:3]
            self._probed = bad
        return list(self._probed)

    def design(self, pdb_path: Path, chains: list, count: int, temperature: float,
               seed: int, work: Path, lengths: list | None = None, tied: list | None = None,
               membrane: dict | None = None, fixed: dict | None = None, noise=None,
               side_chains: bool = False, note=None, stop=None,
               weights: list | None = None) -> list:
        """Sequences for `chains`, everything else held as context. Best first.

        The signature is ProteinMPNN's with three additions, and the answer is
        the same shape, so stage two takes either without knowing which.

        `weights` is accepted and refused rather than ignored -- see
        `ligandmpnn_plan`. Foundry's sampler ties chains by name and takes no
        per-chain coefficient, so a weighted job here would return a
        compatibility sequence while the reply said it was a preference.
        """
        text = Path(pdb_path).read_text()
        residues = chain_residues(text)
        plan = ligandmpnn_plan(residues, chains, tied, fixed, weights)
        if lengths:
            for chain, wanted in zip(chains, lengths):
                if len(residues[chain]) != wanted:
                    raise SetupError(f"chain {chain} has {len(residues[chain])} residues in the "
                                     f"file and the job counted {wanted}")
        checkpoint = self.weights / ligandmpnn_checkpoint(noise)
        used = int(seed) or random.randint(1, 2 ** 31 - 1)

        request = {
            "pdb": str(pdb_path), "checkpoint": str(checkpoint), "chains": list(chains),
            "count": int(count), "temperature": float(temperature), "seed": used,
            "held": plan["held"], "tied": plan["tied"], "side_chains": bool(side_chains),
            "batch": LIGANDMPNN_BATCH,
            "device": os.environ.get("PROTEINCAD_LIGANDMPNN_DEVICE", ""),
            "out": str(work / "ligandmpnn.json"),
        }
        if membrane:
            request["bias"] = self.membrane_bias(Path(pdb_path), membrane, work, residues, chains)
        (work / "ligandmpnn_request.json").write_text(json.dumps(request))
        script = work / LIGANDMPNN_SCRIPT_NAME
        script.write_text(LIGANDMPNN_SCRIPT)
        answer = self.run(script, work / "ligandmpnn_request.json", Path(request["out"]),
                          note, stop)

        # The residues LigandMPNN took as part of the ligand, and any it dropped,
        # are not in what it answered; they keep what the file had.
        out = []
        for position, design in enumerate(answer["designs"]):
            parts, kept = [], 0
            for chain in chains:
                letters = dict(zip(((n, c) for n, c in answer["ids"][chain]),
                                   design["sequences"][chain]))
                mine = {(number, icode) for number, icode, _ in residues[chain]}
                stray = [key for key in letters if key not in mine]
                if stray:
                    raise SetupError(f"LigandMPNN answered for residue {chain}{stray[0][0]}, "
                                     "which the file does not have")
                sequence = []
                for number, icode, name in residues[chain]:
                    if (number, icode) in letters:
                        sequence.append(letters[(number, icode)])
                    else:
                        sequence.append(ONE_LETTER.get(name, "X"))
                        kept += 1
                parts.append("".join(sequence))
            # The check the tie rule above is for: a held residue is the one thing a
            # design must not change, and a result that changed one is not returned.
            for chain, spots in plan["index"].items():
                for at in spots:
                    number, _, name = residues[chain][at]
                    got = parts[chains.index(chain)][at]
                    if ONE_LETTER.get(name) and got != ONE_LETTER[name]:
                        raise SetupError(
                            f"LigandMPNN changed held residue {chain}{number} from "
                            f"{ONE_LETTER[name]} to {got}. That result is not returned")
            confidence = max(float(design["confidence"]), 1e-12)
            context = ", ".join(f"{name} ×{n}" if n > 1 else name
                                for name, n in sorted(answer.get("context", {}).items()))
            extra = {"sequencer": "ligandmpnn", "mpnn_confidence": round(confidence, 4),
                     "mpnn_seed": used, "noise": float(noise or LIGANDMPNN_DEFAULT_NOISE),
                     "ligand_context": context,
                     "ligand_context_atoms": int(answer.get("context_atoms") or 0)}
            if design.get("ligand_confidence") is not None:
                extra["ligand_confidence"] = round(float(design["ligand_confidence"]), 4)
            if kept:
                extra["ligand_bound_residues"] = kept
            if not context:
                extra["sequencer_note"] = (
                    "this file has no ligand, metal or nucleic acid, so LigandMPNN had "
                    "nothing to see and did what ProteinMPNN does with a smaller "
                    "neighbourhood")
            item = Designed((parts, round(-math.log(confidence), 4)))
            item.extra = extra
            out.append(item)
        out.sort(key=lambda pair: pair[1])
        return out

    @staticmethod
    def membrane_bias(pdb_path: Path, membrane: dict, work: Path, residues: dict,
                      chains: list) -> dict:
        """The bilayer's bias, in the form LigandMPNN takes it.

        The zones are worked out by `ProteinMPNN.bias_file`, from the coordinates
        in the file, so a membrane means the same thing to both designers. That
        writes ProteinMPNN's format -- a row of 21 numbers per residue, in its
        alphabet -- and this reads it back as `{"A12": {"LEU": 1.0}}`.
        """
        path, _ = ProteinMPNN.bias_file(pdb_path, membrane, work)
        table = next(iter(json.loads(path.read_text()).values()))
        names = {letter: three for letter, three in THREE_LETTER.items()}
        out: dict = {}
        for chain in chains:
            rows = table.get(chain) or []
            if len(rows) != len(residues[chain]):
                raise SetupError(
                    f"the membrane was placed over {len(rows)} residues of chain {chain} and "
                    f"the chain has {len(residues[chain])}, so it cannot be said which is "
                    "which. A calcium ion in the file is the usual cause")
            for (number, icode, _), row in zip(residues[chain], rows):
                if number < 0:
                    raise SetupError(f"residue {chain}{number} is numbered below zero, which "
                                     "LigandMPNN cannot be given a bias for")
                bias = {names[letter]: value for letter, value in
                        zip(ProteinMPNN.ALPHABET, row) if value and letter in names}
                if bias:
                    out[f"{chain}{number}{icode}"] = bias
        return out

    def run(self, script: Path, request: Path, result: Path, note=None, stop=None) -> dict:
        """The script, with its progress passed on and its failure explained."""
        process = subprocess.Popen([self.python, str(script), str(request)],
                                   env=ligandmpnn_environment(), cwd=str(script.parent),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1, errors="replace")
        tail: list = []
        for line in process.stdout:
            line = line.rstrip()
            if any(text in line for text in LIGANDMPNN_CHATTER):
                continue
            tail.append(line[:300])
            del tail[:-40]
            if line.startswith("STAGE "):
                if note:
                    note(line[6:])
            elif line:
                print("    " + line[:200], flush=True)
            if stop and stop():
                process.terminate()
                raise SetupError("sequence design was cancelled")
        code = process.wait()
        if code == 0 and result.is_file():
            return json.loads(result.read_text())
        said = [line for line in tail if line.startswith("FAILED ")]
        spoken = [line for line in tail if line.strip() and not line.startswith("STAGE ")]
        fault = Rfd3Generator.fault(tail)
        if code in (-9, 137):
            reason = "LigandMPNN was killed, which means the machine ran out of memory"
        elif said:
            reason = said[-1][len("FAILED "):]
        else:
            reason = (fault or (spoken[-1] if spoken else "")
                      or f"LigandMPNN exited with {code} and said nothing")
        raise SetupError(f"LigandMPNN failed: {reason}"
                         + ("\n--- last output ---\n" + "\n".join(spoken[-10:]) if spoken else ""))


class NoFolder:
    """Stands in when no structure predictor is installed. Sequences still come
    back; only the check that they fold is missing, and it says so."""

    name = "none"

    def problems(self) -> list:
        return ["no structure predictor is installed on this worker"]

    def fold(self, sequences, work, note=None, stop=None):  # pragma: no cover - guarded
        raise SetupError("no structure predictor is installed")


# Asked of the interpreter that will fold, and asked the awkward way on purpose.
#
# `from transformers import EsmForProteinFolding` goes through the package's lazy
# loader, which catches whatever actually went wrong and re-raises it as
# "Could not import module 'EsmForProteinFolding'. Are this object's requirements
# defined correctly?" -- a sentence that names our model and discards the cause.
# Importing the module by its real path skips that, and walking __cause__ back
# turns the remaining chain into the answer.
FOLD_PROBE = r'''
import json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3])}


def chain(error):
    links, seen = [], error
    while seen is not None and len(links) < 5:
        links.append("%s: %s" % (type(seen).__name__, seen))
        seen = seen.__cause__ or seen.__context__
    return " <- ".join(links)


try:
    import torch
    out["torch"] = torch.__version__
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
except BaseException as error:
    out["problem"] = "torch is not importable (%s)" % chain(error)
else:
    try:
        import transformers
        out["transformers"] = transformers.__version__
    except BaseException as error:
        out["problem"] = "transformers is not importable (%s)" % chain(error)
    else:
        try:
            from transformers.models.esm.modeling_esmfold import EsmForProteinFolding
            out["esmfold"] = "ok"
        except BaseException as error:
            out["problem"] = "ESMFold is not importable (%s)" % chain(error)
print("FOLD " + json.dumps(out))
'''

# Run in the model's own interpreter, one process for every sequence in the
# batch: loading ESMFold is most of the cost, so folding them one subprocess at
# a time would pay for it over and over.
FOLD_SCRIPT = r'''
import json, os, sys, torch
from transformers import AutoTokenizer
# By its real path, for the reason given beside FOLD_PROBE.
from transformers.models.esm.modeling_esmfold import EsmForProteinFolding

request = json.loads(open(sys.argv[1]).read())
device = "cuda" if torch.cuda.is_available() else "cpu"
# Said out loud because the two ways this step dies -- the card is full, or the
# kernel kills the process for taking the host's memory -- leave nothing behind
# that says which. The numbers before the attempt are the evidence.
where, free, total = "no GPU visible", 0, 0
if device == "cuda":
    free, total = torch.cuda.mem_get_info()
    where = "%.1f of %.1f GB free on the %s" % (
        free / 1e9, total / 1e9, torch.cuda.get_device_name(0))
try:
    where += ", %.1f GB of system memory free" % (
        os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_AVPHYS_PAGES") / 1e9)
except (ValueError, OSError, AttributeError):
    pass
print("STAGE loading the structure predictor (%s)" % where, flush=True)

# Refused here rather than discovered two minutes in. The predictor needs about
# six gigabytes of card, and when it does not have them the failure arrives as
# an OOM on a two-megabyte allocation at the very end of loading -- which names
# the allocation that happened to be last and nothing about what took the rest.
if device == "cuda" and free < 5.5e9:
    holders = ""
    try:
        import subprocess
        holders = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=30).stdout.strip().replace("\n", "; ")
    except Exception:
        pass
    raise SystemExit(
        "the GPU is full before loading starts: %.2f of %.2f GB free, and the predictor "
        "needs about 6. This is the card rather than system memory, so a high-RAM runtime "
        "does not help — something else is holding it: %s. Restarting the Colab runtime "
        "clears it." % (free / 1e9, total / 1e9,
                        holders or "nvidia-smi could not say what"))

tokenizer = AutoTokenizer.from_pretrained(request["model"])

# What must end up where: the ESM-2 stem in half precision, everything else in
# single. forward() copes with a half stem by exactly one line --
# `esm_s = esm_s.to(self.esm_s_combine.dtype)` -- and esm_s_combine is an
# attribute of the model, not of the trunk. Leave that parameter in half and the
# cast becomes a no-op, so half activations reach a single-precision trunk and
# it fails several layers down looking like anything but a precision problem.
#
# How to get there depends on the memory there is. The checkpoint is about
# 8.4 GB and the model built from it is another copy, so the published recipe --
# load single, halve the stem -- needs more than a plain Colab session has and
# the kernel kills it partway. Below that, the model is loaded half and
# everything except the stem is brought back up, which costs the trunk's weights
# a rounding to half and back. That is a real if small loss, so it is only done
# when the alternative is not finishing at all, and it says which it did.
free = 0
try:
    free = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_AVPHYS_PAGES")
except (ValueError, OSError, AttributeError):
    pass
lean = 0 < free < 14e9

if lean:
    print("STAGE loading in half precision; there is not room for the full one", flush=True)
    model = EsmForProteinFolding.from_pretrained(
        request["model"], low_cpu_mem_usage=True, torch_dtype=torch.float16)
    for child_name, child in model.named_children():
        if child_name != "esm":
            child.float()
    # Parameters and buffers held by the model itself rather than by a child --
    # esm_s_combine is one of these, and it is the one that matters.
    for parameter in model.parameters(recurse=False):
        parameter.data = parameter.data.float()
    for buffer in model.buffers(recurse=False):
        if buffer.is_floating_point():
            buffer.data = buffer.data.float()
    if device != "cuda":
        # Half precision on a CPU is slower than single where it works at all.
        model.esm = model.esm.float()
else:
    model = EsmForProteinFolding.from_pretrained(request["model"], low_cpu_mem_usage=True)
    # Before the move, not after: the stem is most of the weights, so halving it
    # here keeps a couple of gigabytes off the card as well as out of the copy.
    model.esm = model.esm.half()

model = model.to(device).eval()
# Chunking trades speed for peak activation memory. Smaller when the card is
# tight, which is the case this keeps running into.
model.trunk.set_chunk_size(int(request.get("chunk") or (64 if free > 9e9 else 16)))
print("STAGE stem %s, trunk %s"
      % (next(model.esm.parameters()).dtype, next(model.trunk.parameters()).dtype), flush=True)

results = []
for index, sequence in enumerate(request["sequences"]):
    print("STAGE folding sequence %d of %d (%d residues)"
          % (index + 1, len(request["sequences"]), len(sequence)), flush=True)
    tokens = tokenizer([sequence], return_tensors="pt", add_special_tokens=False)
    with torch.no_grad():
        output = model(**{k: v.to(device) for k, v in tokens.items()})
    # output_to_pdb writes per-residue confidence into the B-factor column, so
    # the caller can read it off the file rather than depending on the shape of
    # a tensor that has moved between releases.
    results.append(model.output_to_pdb(output)[0])
    del output
    if device == "cuda":
        # One sequence's activations are no use to the next, and the next may be
        # longer.
        torch.cuda.empty_cache()
open(request["out"], "w").write(json.dumps(results))
print("STAGE folded", flush=True)
'''


# Distinctive on purpose: it is what a stray fold is found by.
FOLD_SCRIPT_NAME = "proteincad_fold_run.py"


def clear_strays() -> list:
    """Kill fold processes left behind by a job nobody is waiting for.

    A fold that has been abandoned still holds the card, and the next one then
    fails for want of the two megabytes it was short -- reporting the allocation
    that happened to be last and nothing about what took the rest. Restarting
    the Colab session clears it and costs the tunnel, the worker and the URL the
    app was pointed at; killing the process that is actually holding it costs
    nothing.

    Only this file's own script name is matched, so nothing else on the machine
    is touched.
    """
    try:
        found = subprocess.run(["pgrep", "-f", FOLD_SCRIPT_NAME],
                               capture_output=True, text=True, timeout=20)
    except Exception:
        return []                      # no pgrep here; nothing lost but the sweep
    mine = os.getpid()
    killed = []
    for line in (found.stdout or "").split():
        if not line.isdigit() or int(line) == mine:
            continue
        try:
            os.kill(int(line), signal.SIGTERM)
            killed.append(line)
        except OSError:
            pass                       # already gone, or not ours to signal
    return killed


class EsmFolder:
    """Predicts a structure from a sequence alone.

    No alignment step, which is the point: a de novo binder has no homologues,
    so anything that begins by searching for them begins with nothing. Folding
    the designed sequence and measuring how close it lands to the backbone it
    was designed for is the standard self-consistency check, and the number it
    produces is the first honest answer to "is this a real protein".
    """

    name = "esmfold"

    def __init__(self, python: str = sys.executable, model: str = ESMFOLD_MODEL):
        self.python = python
        self.model = model
        self.found: dict = {}
        self._problems: list | None = None

    def problems(self) -> list:
        """Cached: importing transformers costs a few seconds and the answer
        cannot change without a pip install, which restarts nothing here but is
        rare enough that a stale yes is not worth a probe on every job."""
        if self._problems is None:
            self._problems = self._check()
        return self._problems

    def _check(self) -> list:
        try:
            done = subprocess.run([self.python, "-c", FOLD_PROBE], capture_output=True,
                                  text=True, timeout=600, env=fold_environment())
        except Exception as error:
            return [f"could not check the structure predictor: {error}"]

        for line in reversed((done.stdout or "").splitlines()):
            if line.startswith("FOLD "):
                self.found = json.loads(line[5:])
                break
        else:
            tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-3:]
            return [f"{self.python} could not be asked about ESMFold: " + " / ".join(tail)]

        if self.found.get("problem"):
            note = self.found["problem"][:500]
            # Nothing here uses torchvision. It is Colab's, it was compiled
            # against Colab's torch, and pinning torch for DGL left it unable to
            # register its own operators -- so the error names an image library
            # while the model failing to load is a protein folder.
            if "torchvision" in note or "torchaudio" in note:
                note += (" — that is torch's sibling left behind by the version DGL "
                         "needs, not ESMFold")
            return [note + " — run: python colab_worker.py setup --only fold"]
        if not self.found.get("cuda"):
            return ["no CUDA device — folding on a CPU takes hours"]
        return []

    def fold(self, sequences: list, work: Path, note=None, stop=None) -> list:
        """One PDB per sequence, in the order given."""
        stray = clear_strays()
        if stray:
            say(f"  freed the card: killed {len(stray)} fold process(es) nobody was "
                f"waiting for ({', '.join(stray)})")
            time.sleep(2.0)            # the driver needs a moment to reclaim it
        request = work / "fold.json"
        script = work / FOLD_SCRIPT_NAME
        out = work / "folded.json"
        request.write_text(json.dumps({
            "model": self.model, "sequences": list(sequences), "out": str(out),
        }))
        script.write_text(FOLD_SCRIPT)

        process = subprocess.Popen([self.python, str(script), str(request)],
                                   env=fold_environment(),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1)
        tail: list = []
        for line in process.stdout:
            line = line.rstrip()
            print("    " + line[:200], flush=True)
            tail.append(line[:200])
            del tail[:-40]
            if line.startswith("STAGE ") and note:
                note(line[6:])
            if stop and stop():
                # Left running, it would hold the card for the minutes it takes
                # to finish work nobody wants.
                process.terminate()
                raise SetupError("folding was cancelled")

        code = process.wait()
        if code == 0 and out.is_file():
            return json.loads(out.read_text())

        # The first line has to carry the reason, because it is the line the app
        # shows beside the design. Reporting the header and keeping the cause
        # underneath is how "folding failed:" reached a user with nothing at all
        # after the colon.
        #
        # Progress lines cannot be the reason -- "loading the predictor" is not
        # why it stopped -- but they stay in the output below, because the one
        # this step prints first carries how much memory there was to work with,
        # which is the evidence when the kernel kills it without a word.
        spoken = [line for line in tail if line.strip()]
        said = [line for line in spoken if not line.startswith("STAGE ")]
        if code in (-9, 137):
            reason = ("the predictor was killed, which on Colab means it ran out of system "
                      "memory while loading. A high-RAM runtime is the way past it")
        elif said:
            reason = said[-1]
        else:
            reason = f"the predictor exited with {code} and said nothing"
        raise SetupError(f"folding failed: {reason}"
                         + ("\n--- last output ---\n" + "\n".join(spoken[-10:]) if spoken else ""))


# ------------------------------------------------------- predicting a complex


ONE_LETTER = {three: one for one, three in THREE_LETTER.items()}
# The same residues under the names other programs give them.
ONE_LETTER.update({"MSE": "M", "HSD": "H", "HSE": "H", "HSP": "H", "HID": "H",
                   "HIE": "H", "HIP": "H", "CYX": "C", "CYM": "C", "ASH": "D",
                   "GLH": "E", "LYN": "K"})
DNA_LETTER = {"DA": "A", "DC": "C", "DG": "G", "DT": "T"}
RNA_LETTER = {"A": "A", "C": "C", "G": "G", "U": "U"}


def _distance(a, b) -> float:
    return sum((a[i] - b[i]) ** 2 for i in range(3)) ** 0.5


def boltz_chains(pdb_text: str, wanted=None, smiles: dict | None = None,
                 ligands: bool = True) -> dict:
    """A structure as the list of chains a prediction is made from.

    Returns {"chains": [...], "notes": [...], "problems": [...]}. Each chain
    keeps `from`, the chain and residue numbers it was read off, so a prediction
    can be written back in the numbering of the file somebody is looking at.

    **A chain with a gap in it becomes two.** A crop of a target is several
    stretches of one chain with residues missing between them, and joining their
    sequences end to end would describe a protein in which two residues that are
    thirty angstroms apart are neighbours. Broken where the backbone is broken,
    by distance rather than by numbering, because a designed chain's numbering
    means nothing.
    """
    chains, notes, problems = [], [], []
    only = {str(c).strip()[:1] for c in (wanted or []) if str(c).strip()}
    order: list = []
    residues: dict = {}
    for line in pdb_text.splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith(("ATOM", "HETATM")) or len(line) < 54:
            continue
        if only and line[21] not in only:
            continue
        key = (line[21], line[22:27], line[17:20].strip().upper())
        if key not in residues:
            residues[key] = {}
            order.append(key)
        residues[key].setdefault(line[12:16].strip(), coordinates(line))

    pool = [c for c in BOLTZ_IDS if c not in {key[0] for key in order}]
    used: set = set()

    def fresh(chain: str) -> str:
        if chain.strip() and chain not in used:
            used.add(chain)
            return chain
        found = pool.pop(0) if pool else ""
        used.add(found)
        return found

    open_: dict = {}
    last: dict = {}
    for key in order:
        chain, number, name = key
        atoms = residues[key]
        if "CA" in atoms and "C" in atoms and "N" in atoms:
            kind, letter = "protein", ONE_LETTER.get(name, "X")
        elif name in DNA_LETTER:
            kind, letter = "dna", DNA_LETTER[name]
        elif name in RNA_LETTER and any(a.endswith("'") for a in atoms):
            kind, letter = "rna", RNA_LETTER[name]
        else:
            if not ligands or name in NOT_A_LIGAND:
                continue
            given = str((smiles or {}).get(name) or "").strip()
            entry = {"id": fresh(chain if chain not in open_ else ""), "type": "ligand",
                     **({"smiles": given} if given else {"ccd": name}),
                     "name": name,
                     "from": {"chain": chain, "numbers": [int(number[:4])]}}
            chains.append(entry)
            continue
        here = open_.get(chain)
        broken = False
        if here is not None and here["type"] == kind:
            before = last[chain]
            if kind == "protein":
                broken = _distance(before["C"], atoms["N"]) > 2.2
            elif "O3'" in before and "P" in atoms:
                broken = _distance(before["O3'"], atoms["P"]) > 2.6
        if here is None or here["type"] != kind or broken:
            here = {"id": fresh(chain), "type": kind, "sequence": "",
                    "from": {"chain": chain, "numbers": []}}
            open_[chain] = here
            chains.append(here)
        here["sequence"] += letter
        here["from"]["numbers"].append(int(number[:4]))
        if letter == "X" and name != "UNK":
            # A residue upstream knows by its own code -- a phosphoserine -- and
            # would otherwise lose.
            here.setdefault("modifications", []).append(
                {"position": len(here["sequence"]), "ccd": name})
        last[chain] = atoms

    pieces: dict = {}
    for entry in chains:
        if entry["type"] != "ligand":
            pieces.setdefault(entry["from"]["chain"], []).append(entry["id"])
    for chain, ids in pieces.items():
        if len(ids) > 1:
            notes.append(f"chain {chain} has {len(ids) - 1} break(s) in its backbone, so it "
                         f"is predicted as {len(ids)} separate chains")
    if any(not entry["id"] for entry in chains):
        problems.append(f"this structure comes to more than {len(BOLTZ_IDS)} chains")
    if not chains:
        problems.append("there is no protein, nucleic acid or ligand here to predict"
                        + (f" in chain {', '.join(sorted(only))}" if only else ""))
    for entry in chains:
        sequence = entry.get("sequence") or ""
        if entry["type"] == "protein" and len(sequence) >= 20 \
                and sequence.count("G") >= 0.9 * len(sequence):
            problems.append(
                f"chain {entry['from']['chain']} is {len(sequence)} residues of glycine: a "
                "backbone with no sequence yet. Predicting it would be a prediction of "
                "polyglycine. Give it a sequence first (stage two), then predict it")
    return {"chains": chains, "notes": notes, "problems": problems}


def boltz_residue(text, chains: list):
    """`A45` as (chain id, one-based position), in the numbering the caller sees.

    Numbers are the file's own where a chain came from one, and positions where
    it was typed. None when nothing matches.
    """
    found = re.match(r"^\s*([A-Za-z0-9])[:\-]?(-?\d+)\s*$", str(text))
    if not found:
        return None
    name, number = found.group(1), int(found.group(2))
    for entry in chains:
        if entry.get("type") == "ligand":
            continue
        numbers = (entry.get("from") or {}).get("numbers")
        if numbers:
            if entry["from"]["chain"] == name and number in numbers:
                return entry["id"], numbers.index(number) + 1
        elif entry.get("id") == name and 1 <= number <= len(entry.get("sequence") or ""):
            return entry["id"], number
    return None


def boltz_problems(spec: dict) -> list:
    """Everything that would make upstream drop this job, found before it does.

    Asked on the near side of the queue, where the answer reaches a person, and
    again by the worker, which is handed specs by callers this never saw.
    """
    found: list = []
    chains = spec.get("chains")
    if not isinstance(chains, list) or not chains:
        return ["say what to predict: at least one chain"]
    ids = [str((c or {}).get("id") or "") for c in chains if isinstance(c, dict)]
    if len(ids) != len(chains):
        return ["every chain must be an object"]
    for one in ids:
        if len(one) != 1 or one not in BOLTZ_IDS:
            found.append(f"`{one}` is not a chain id: one letter or digit each")
    if len(set(ids)) != len(ids):
        found.append("two chains have the same id")
    residues = 0
    same: dict = {}
    for entry in chains:
        kind, label = str(entry.get("type") or "").lower(), f"chain {entry.get('id')}"
        if kind == "ligand":
            ccd, smiles = str(entry.get("ccd") or ""), str(entry.get("smiles") or "")
            if bool(ccd) == bool(smiles):
                found.append(f"{label}: a ligand is named by `ccd` or by `smiles`, one of the two")
            elif ccd and not re.fullmatch(r"[A-Za-z0-9]{1,5}", ccd):
                found.append(f"{label}: `{ccd}` is not a chemical component code")
            elif smiles and (len(smiles) > 600 or re.search(r"\s", smiles)):
                found.append(f"{label}: that is not a SMILES string")
            if entry.get("cyclic"):
                found.append(f"{label}: a ligand has no ends to join")
            continue
        if kind not in BOLTZ_ALPHABET:
            found.append(f"{label}: `{kind}` is not a kind of chain: protein, dna, rna or ligand")
            continue
        sequence = str(entry.get("sequence") or "").strip().upper()
        strange = sorted(set(sequence) - BOLTZ_ALPHABET[kind])
        if not sequence:
            found.append(f"{label}: no sequence")
        elif strange:
            found.append(f"{label}: {', '.join(strange)} is not in the {kind} alphabet")
        residues += len(sequence)
        for change in entry.get("modifications") or []:
            at = change.get("position") if isinstance(change, dict) else None
            if not isinstance(at, int) or not 1 <= at <= len(sequence) \
                    or not re.fullmatch(r"[A-Za-z0-9]{1,5}", str(change.get("ccd") or "")):
                found.append(f"{label}: a modification is {{\"position\": 1-{len(sequence)}, "
                             "\"ccd\": \"SEP\"}")
        msa = str(entry.get("msa") or "")
        if msa and kind != "protein":
            found.append(f"{label}: only a protein chain can be given an alignment")
        elif msa:
            first = ""
            for line in msa.splitlines():
                if line.startswith(">"):
                    if first:
                        break
                elif not line.startswith("#"):
                    first += line.strip()
            if len(msa) > BOLTZ_MAX_MSA:
                found.append(f"{label}: that alignment is over {BOLTZ_MAX_MSA // 1_000_000} MB")
            elif re.sub(r"[-.a-z]", "", first).upper() != sequence:
                found.append(f"{label}: the first sequence in an a3m alignment has to be the "
                             "chain's own, and this one's is not")
        # Upstream keys an entity on its sequence and keeps the first chain's
        # everything, so a difference here would be dropped without a word.
        shape = (bool(entry.get("cyclic")), json.dumps(entry.get("modifications") or []), msa)
        if same.setdefault((kind, sequence), shape) != shape:
            found.append(f"{label}: it has the same sequence as another chain and different "
                         "alignment, modifications or cyclic setting. They are one molecule "
                         "to the model, which would use the first one's for both")
    if residues > BOLTZ_MAX_RESIDUES:
        found.append(f"{residues} residues is more than this accepts ({BOLTZ_MAX_RESIDUES})")
    pocket = spec.get("pocket") or {}
    if pocket:
        if pocket.get("binder") not in ids:
            found.append("a pocket names the chain that goes into it as `binder`")
        contacts = pocket.get("contacts") or []
        if not contacts:
            found.append("a pocket needs the residues that line it, as `A45`")
        for one in contacts:
            where = boltz_residue(one, chains)
            if where is None:
                found.append(f"`{one}` is not a residue of these chains")
            elif where[0] == pocket.get("binder"):
                found.append(f"`{one}` is on the chain that goes into the pocket")
    binder = spec.get("binder") or []
    if any(one not in ids for one in binder):
        found.append("`binder` names a chain that is not here")
    run = spec.get("run") or {}
    for key, low, high in (("recycles", 0, 20), ("steps", 10, 1000), ("numDesigns", 1, 64)):
        given = run.get(key)
        if given in (None, ""):
            continue
        try:
            value = int(given)
        except (TypeError, ValueError):
            found.append(f"{key} must be a whole number")
            continue
        if not low <= value <= high:
            found.append(f"{key} must be between {low} and {high}; {value} is not")
    given = run.get("stepScale")
    if given not in (None, ""):
        try:
            if not 0.5 <= float(given) <= 5.0:
                found.append("stepScale must be between 0.5 and 5")
        except (TypeError, ValueError):
            found.append("stepScale must be a number")
    return found


def boltz_document(spec: dict, msa_dir) -> tuple:
    """(the document upstream reads, {file name: alignment text}).

    JSON, which is also YAML -- so nothing in a name or a SMILES string can
    become structure.
    """
    files: dict = {}
    sequences = []
    for entry in spec["chains"]:
        kind = entry["type"]
        if kind == "ligand":
            body = {"id": entry["id"]}
            body.update({"smiles": entry["smiles"]} if entry.get("smiles")
                        else {"ccd": str(entry["ccd"]).upper()})
        else:
            body = {"id": entry["id"], "sequence": str(entry["sequence"]).strip().upper()}
            if kind == "protein":
                body["msa"] = "empty"
                if entry.get("msa"):
                    name = hashlib.sha256(entry["msa"].encode()).hexdigest()[:16] + ".a3m"
                    files[name] = entry["msa"]
                    body["msa"] = str(Path(msa_dir) / name)
            if entry.get("cyclic"):
                body["cyclic"] = True
            if entry.get("modifications"):
                body["modifications"] = [{"position": int(m["position"]),
                                          "ccd": str(m["ccd"]).upper()}
                                         for m in entry["modifications"]]
        sequences.append({kind: body})
    document: dict = {"version": 1, "sequences": sequences}
    pocket = spec.get("pocket") or {}
    if pocket:
        contacts = [list(boltz_residue(one, spec["chains"])) for one in pocket["contacts"]]
        document["constraints"] = [{"pocket": {"binder": pocket["binder"],
                                               "contacts": contacts}}]
    return document, files


def npy_floats(blob: bytes) -> tuple:
    """(shape, values) of a float32 .npy, read without numpy -- which this file
    does not have and one array is not worth having."""
    import array
    import ast

    if blob[:6] != b"\x93NUMPY":
        raise ValueError("not a .npy file")
    size, start = ((int.from_bytes(blob[8:10], "little"), 10) if blob[6] == 1
                   else (int.from_bytes(blob[8:12], "little"), 12))
    header = ast.literal_eval(blob[start:start + size].decode("latin-1").strip())
    if header["descr"] != "<f4" or header["fortran_order"]:
        raise ValueError(f"expected little-endian float32, got {header['descr']}")
    values = array.array("f")
    values.frombytes(blob[start + size:])
    if sys.byteorder == "big":
        values.byteswap()
    return tuple(header["shape"]), values


def boltz_tokens(pdb_text: str) -> list:
    """The chain of each token, in the model's order.

    A standard residue is one token and everything else is one per atom, which
    is what the rows of its error matrices are.
    """
    standard = set(THREE_LETTER.values()) | {"UNK"} | set(DNA_LETTER) | set(RNA_LETTER) \
        | {"DN", "N"}
    tokens, seen = [], set()
    for line in atom_lines(pdb_text):
        if line.startswith("ATOM") and line[17:20].strip() in standard:
            key = (line[21], line[22:27])
            if key in seen:
                continue
            seen.add(key)
        tokens.append(line[21])
    return tokens


def boltz_interface_error(shape, values, tokens: list, side: set):
    """Mean predicted error between `side` and the rest, both directions.

    None when the matrix is not the size the structure says it should be: a
    number read off the wrong rows is worse than no number.
    """
    n = len(tokens)
    if tuple(shape) != (n, n) or not n:
        return None
    here = [i for i, chain in enumerate(tokens) if chain in side]
    there = [i for i, chain in enumerate(tokens) if chain not in side]
    if not here or not there:
        return None
    total = sum(values[i * n + j] + values[j * n + i] for i in here for j in there)
    return round(total / (2 * len(here) * len(there)), 2)


def boltz_restore(pdb_text: str, chains: list) -> list:
    """The prediction in the caller's own chains, numbers and ligand names."""
    table = {entry["id"]: entry for entry in chains}
    out = []
    for line in atom_lines(pdb_text):
        entry = table.get(line[21])
        if entry is None:
            out.append(line)
            continue
        origin = entry.get("from") or {}
        numbers = origin.get("numbers") or []
        place = int(line[22:26])
        number = numbers[place - 1] if 0 < place <= len(numbers) else place
        name = line[17:20]
        if entry["type"] == "ligand":
            name = f"{str(entry.get('name') or entry.get('ccd') or 'LIG')[:3].upper():>3}"
        chain = origin.get("chain") or entry["id"]
        out.append(f"{line[:17]}{name} {chain}{number:4d} {line[27:]}")
    return out


def traces(lines) -> dict:
    """{chain: alpha carbons}, protein only, in file order."""
    out: dict = {}
    for line in lines:
        if line.startswith("ATOM"):
            out.setdefault(line[21], []).append(line)
    return {chain: points for chain, group in out.items()
            if len(points := alpha_carbons(group)) >= 3}


def fit_chains(mobile: dict, fixed: dict, groups: list) -> tuple:
    """The best superposition of one set of chains on another.

    Returns (rotate, shift, rmsd, {mobile chain: fixed chain}). Copies of one
    subunit are interchangeable -- a predicted ring may name its subunits the
    other way round and be the same ring -- so each copy is tried as the one
    that lands on the first, and the rest are assigned to whichever of theirs
    they are nearest. Trying every permutation would be exact and is 40,320 of
    them for eight copies.
    """
    shared = [c for c in fixed if c in mobile and len(mobile[c]) == len(fixed[c])]
    if not shared:
        raise ValueError("no chain of the prediction matches one of the structure's")

    def score(mapping):
        a = [p for c in shared for p in mobile[mapping[c]]]
        b = [p for c in shared for p in fixed[c]]
        return superpose(a, b)

    best = {c: c for c in shared}
    rotate, shift, rmsd = score(best)
    for group in groups:
        members = [c for c in group if c in shared]
        if len(members) < 2:
            continue
        for lead in members:
            turn, move, _ = superpose(mobile[lead], fixed[members[0]])
            middles = {c: tuple(sum(turn[i][j] * m[j] for j in range(3)) + move[i]
                                for i in range(3))
                       for c in members for m in [centroid(mobile[c])]}
            mapping, left = dict(best), [c for c in members if c != lead]
            mapping[members[0]] = lead
            for target in members[1:]:
                middle = centroid(fixed[target])
                pick = min(left, key=lambda c: _distance(middles[c], middle))
                left.remove(pick)
                mapping[target] = pick
            trial = score(mapping)
            if trial[2] < rmsd:
                best, (rotate, shift, rmsd) = mapping, trial
    return rotate, shift, rmsd, {source: target for target, source in best.items()}


def moved_lines(lines, rotate, shift) -> list:
    out = []
    for line in lines:
        point = coordinates(line)
        out.append(with_coordinates(line, [
            sum(rotate[i][j] * point[j] for j in range(3)) + shift[i] for i in range(3)]))
    return out


def rms_after(mobile: list, fixed: list, rotate, shift) -> float:
    """How far apart two sets of points are after a motion found elsewhere."""
    total = 0.0
    for point, target in zip(mobile, fixed):
        here = [sum(rotate[i][j] * point[j] for j in range(3)) + shift[i] for i in range(3)]
        total += sum((here[i] - target[i]) ** 2 for i in range(3))
    return (total / max(1, min(len(mobile), len(fixed)))) ** 0.5


def chain_plddt(lines, chains=None):
    """Mean confidence over the alpha carbons, as a percentage."""
    scores = [float(line[60:66]) for line in lines
              if line.startswith("ATOM") and line[12:16].strip() == "CA"
              and (chains is None or line[21] in chains)]
    if not scores:
        return None
    mean = sum(scores) / len(scores)
    return round(mean * 100 if mean <= 1.5 else mean, 1)


def same_sequence_groups(chains: list) -> list:
    found: dict = {}
    for entry in chains:
        if entry.get("type") == "protein":
            found.setdefault(entry["sequence"], []).append(
                (entry.get("from") or {}).get("chain") or entry["id"])
    return [group for group in found.values() if len(group) > 1]


def boltz_verdict(metrics: dict) -> dict:
    """What the numbers say, in one flag and one sentence, in one place.

    The order is the argument: a target that was not reproduced makes every
    number after it a statement about some other molecule, so it is asked first.
    """
    target = metrics.get("target_rmsd")
    if target is not None and target > BOLTZ_TARGET_RMSD:
        return {"good": False, "reading":
                f"no evidence either way: the target came back {target:.1f} A from the "
                "structure it was read from, so the interface is against a shape it does "
                "not have. " + ("An alignment for it is what usually fixes that."
                                if metrics.get("single_sequence") else "")}
    iptm = metrics.get("binder_iptm", metrics.get("iptm"))
    if metrics.get("chains", 1) > 1 and iptm is not None:
        error = metrics.get("ipae")
        tail = f", ipAE {error:.1f}" if error is not None else ""
        if iptm >= BOLTZ_GOOD_IPTM and (error is None or error <= BOLTZ_GOOD_IPAE):
            return {"good": True, "reading": f"confident interface: ipTM {iptm:.2f}{tail}"}
        if iptm >= BOLTZ_FAIR_IPTM:
            return {"good": False, "reading":
                    f"grey zone: ipTM {iptm:.2f}{tail}. Between {BOLTZ_FAIR_IPTM:g} and "
                    f"{BOLTZ_GOOD_IPTM:g} it is not evidence of an interface or against one"}
        return {"good": False, "reading":
                f"no confident interface: ipTM {iptm:.2f}{tail}, under {BOLTZ_FAIR_IPTM:g}"}
    plddt = metrics.get("plddt")
    if plddt is None:
        return {"good": False, "reading": "the model reported no confidence"}
    rmsd = metrics.get("rmsd_to_reference")
    fits = rmsd is None or rmsd <= BOLTZ_GOOD_RMSD
    return {"good": plddt >= BOLTZ_GOOD_PLDDT and fits, "reading":
            f"pLDDT {plddt:.0f}" + (f", {rmsd:.2f} A from the structure given"
                                    if rmsd is not None else "")}


class BoltzModel:
    """The `boltz` program, run over a directory of inputs.

    A directory rather than a file because loading the network is most of a
    short run, and it is loaded once per invocation.
    """

    SETUP = "run `python colab_worker.py setup --only boltz`"

    def __init__(self, python: str = "", weights: str = ""):
        self.python = str(python or BOLTZ_PYTHON)
        self.weights = Path(str(weights or "") or BOLTZ_WEIGHTS_DIR).expanduser()
        self.found: dict = {}
        self._problems: list | None = None

    def installed(self) -> list:
        """What is missing, by looking. Sizes as well as presence: a checkpoint
        cut short is a different error somewhere less obvious."""
        out = []
        if not Path(self.python).exists():
            out.append(f"no Boltz interpreter at {self.python} — {self.SETUP}")
        for name, entry in BOLTZ_WEIGHTS.items():
            path = self.weights / name
            if not path.is_file():
                out.append(f"no {name} at {path} — publish it with "
                           "deploy/aws/worker/build.sh weights boltz1")
            elif path.stat().st_size != entry["bytes"]:
                out.append(f"{path} is {path.stat().st_size} bytes and should be "
                           f"{entry['bytes']} — publish it again")
        return out

    def problems(self) -> list:
        """Cached: the probe imports torch, and the answer needs an install to
        change."""
        if self._problems is None:
            found = self.installed()
            if not found:
                self.found = boltz_probe(self.python)
                if self.found.get("error"):
                    found.append(self.found["error"])
                found += [f"cannot import {name} ({state}) — {self.SETUP}"
                          for name, state in (self.found.get("modules") or {}).items()
                          if state != "ok"][:3]
                if not found and boltz_accelerator() == "gpu" and not self.found.get("cuda"):
                    found.append("no CUDA device. PROTEINCAD_BOLTZ_DEVICE=cpu runs it "
                                 "without one, slowly")
            self._problems = found
        return self._problems

    def command(self, inputs: Path, out: Path, run: dict, seed: int) -> list:
        def number(key, default):
            value = run.get(key)
            return default if value in (None, "") else value
        command = [
            self.python, "-m", BOLTZ_MODULE, "predict", str(inputs),
            "--model", BOLTZ_MODEL, "--cache", str(self.weights), "--out_dir", str(out),
            "--accelerator", boltz_accelerator(), "--devices", "1",
            "--output_format", "pdb", "--write_full_pae",
            "--recycling_steps", str(int(number("recycles", BOLTZ_RECYCLES))),
            "--sampling_steps", str(int(number("steps", BOLTZ_STEPS))),
            "--diffusion_samples", str(int(number("numDesigns", BOLTZ_SAMPLES))),
            "--step_scale", str(float(number("stepScale", BOLTZ_STEP_SCALE))),
            "--seed", str(seed),
            # No worker processes: they share memory through /dev/shm, which is
            # 64 MB in a container.
            "--num_workers", "0", "--preprocessing-threads", "1",
            "--no_kernels", "--override",
        ]
        if run.get("potentials"):
            command.append("--use_potentials")
        return command

    def predict(self, specs: dict, run: dict, work: Path, note=None, stop=None) -> tuple:
        """({name: [result, best first]}, {name: why there is none}, command, seed).

        A result is {"pdb", "confidence", "pae": (shape, values) or None}.
        """
        inputs, out, msa = work / "inputs", work / "out", work / "msa"
        for folder in (inputs, out, msa):
            folder.mkdir(parents=True, exist_ok=True)
        for name, spec in specs.items():
            document, files = boltz_document(spec, msa)
            for filename, text in files.items():
                (msa / filename).write_text(text)
            (inputs / f"{name}.yaml").write_text(json.dumps(document, indent=1))
        seed = int(run.get("seed") or 0) or random.randint(1, 2 ** 31 - 1)
        command = self.command(inputs, out, run, seed)
        print("[proteincad] " + " ".join(command), flush=True)
        if note:
            note("loading Boltz-1")
        process = subprocess.Popen(command, cwd=str(work), env=boltz_environment(work),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors="replace")
        lines: queue.Queue = queue.Queue()
        reader = threading.Thread(
            target=lambda: [lines.put(line) for line in process.stdout], daemon=True)
        reader.start()
        tail: list = []
        results = out / f"boltz_results_{inputs.name}" / "predictions"
        seen = -1
        try:
            while True:
                if stop and stop():
                    raise SetupError("the prediction was cancelled")
                try:
                    text = lines.get(timeout=0.5).rstrip()
                except queue.Empty:
                    text = None
                if text:
                    print("    " + text[-200:], flush=True)
                    tail.append(text[-400:])
                    del tail[:-200]
                elif process.poll() is not None and not reader.is_alive() and lines.empty():
                    break
                done = len(list(results.glob("*/*_model_0.pdb"))) if results.is_dir() else 0
                if note and done != seen:
                    seen = done
                    note(f"predicting {min(done + 1, len(specs))} of {len(specs)}"
                         if done < len(specs) else "reading the predictions")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
        found, missing = {}, {}
        for name in specs:
            models = self.read(results / name, name)
            if models:
                found[name] = models
            else:
                missing[name] = self.why(name, process.returncode, tail)
        return found, missing, command, seed

    @staticmethod
    def read(folder: Path, name: str) -> list:
        """What upstream left for one input, in its own order: best first."""
        import zipfile

        out = []
        for index in range(64):
            path = folder / f"{name}_model_{index}.pdb"
            if not path.is_file():
                break
            entry = {"pdb": path.read_text(), "confidence": {}, "pae": None}
            try:
                entry["confidence"] = json.loads(
                    (folder / f"confidence_{name}_model_{index}.json").read_text())
            except (OSError, ValueError):
                pass
            try:
                with zipfile.ZipFile(folder / f"pae_{name}_model_{index}.npz") as archive:
                    entry["pae"] = npy_floats(archive.read("pae.npy"))
            except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                pass
            out.append(entry)
        return out

    @staticmethod
    def why(name: str, code, tail: list) -> str:
        """The reason there is no structure, which upstream prints and then
        exits 0 over."""
        joined = "\n".join(tail)
        skipped = re.search(re.escape(name) + r"\.yaml\. Skipping\. Error: (.+)", joined)
        if skipped:
            said = skipped.group(1).strip().rstrip(".")
            return f"Boltz-1 would not take this input: {said}"
        if "out of memory" in joined.lower():
            return (OUT_OF_MEMORY + " For Boltz-1 it is the total size that matters: fewer "
                    "chains, a smaller piece of the target, or fewer samples at once.")
        if code in (-9, 137):
            return "Boltz-1 was killed, which means the machine ran out of system memory"
        fault = Rfd3Generator.fault(tail)
        spoken = [line for line in tail if line.strip()][-8:]
        if code:
            return (f"Boltz-1 exited with {code}" + (f": {fault}" if fault else "")
                    + ("\n--- last output ---\n" + "\n".join(spoken) if spoken else ""))
        return ("Boltz-1 finished and wrote no structure"
                + ("\n--- last output ---\n" + "\n".join(spoken) if spoken else ""))


def boltz_metrics(result: dict, chains: list, binder: list | None = None) -> dict:
    """The model's own numbers, under the caller's chain names."""
    said = result.get("confidence") or {}
    metrics: dict = {"source": BOLTZ_MODEL}
    for key in ("confidence_score", "ptm", "iptm", "ligand_iptm", "protein_iptm",
                "complex_plddt", "complex_iplddt", "complex_pde", "complex_ipde"):
        value = _finite(said.get(key))
        if value is not None:
            metrics[key] = round(value, 4)
    tokens = boltz_tokens(result["pdb"])
    order = list(dict.fromkeys(tokens))
    metrics["chains"] = len(order)
    names = {entry["id"]: entry for entry in chains}

    def label(index) -> str:
        one = order[int(index)] if int(index) < len(order) else ""
        return (names.get(one, {}).get("from") or {}).get("chain") or one

    pairs = said.get("pair_chains_iptm") or {}
    if len(order) > 1 and pairs:
        metrics["pair_iptm"] = {
            f"{label(a)}-{label(b)}": round(float(value), 3)
            for a, row in pairs.items() for b, value in row.items() if int(a) < int(b)}
    if not len(order) > 1:
        # Upstream reports zero for a chain on its own, which reads as a
        # terrible interface rather than as no interface.
        for key in ("iptm", "ligand_iptm", "protein_iptm"):
            metrics.pop(key, None)
    side = set(binder or ())
    if side and side < set(order):
        across = [float(value) for a, row in pairs.items() for b, value in row.items()
                  if (order[int(a)] in side) != (order[int(b)] in side)]
        if across:
            # The best pair: a target in several pieces is touched by one of them.
            metrics["binder_iptm"] = round(max(across), 3)
        if result.get("pae"):
            error = boltz_interface_error(*result["pae"], tokens, side)
            if error is not None:
                metrics["ipae"] = error
    metrics["plddt"] = (chain_plddt(atom_lines(result["pdb"]))
                        if metrics.get("complex_plddt") is None
                        else round(metrics["complex_plddt"] * 100, 1))
    alone = [entry["from"]["chain"] if entry.get("from") else entry["id"]
             for entry in chains if entry["type"] == "protein" and not entry.get("msa")]
    if alone:
        metrics["single_sequence"] = sorted(set(alone))
    return metrics


def boltz_compare(lines: list, reference: list, chains: list, binder: list) -> tuple:
    """(the prediction placed on the reference, how far from it).

    With a binder named the target is what is superposed, so the binder's
    distance is a question about *where it bound* as well as what shape it has.
    """
    ids = {entry["id"]: (entry.get("from") or {}).get("chain") or entry["id"]
           for entry in chains}
    side = {ids[one] for one in binder or [] if one in ids}
    mine, theirs = traces(lines), traces(reference)
    groups = same_sequence_groups(chains)
    out: dict = {}
    try:
        rotate, shift, rmsd, mapping = fit_chains(mine, theirs, groups)
    except ValueError:
        return lines, {"placed": False}
    out["rmsd_to_reference"] = round(rmsd, 2)
    fixed_side = {c: p for c, p in theirs.items() if c not in side}
    moving_side = {c: p for c, p in mine.items() if c not in side}
    inside = {c: p for c, p in theirs.items() if c in side}
    if side and fixed_side and inside:
        try:
            rotate, shift, target, mapping = fit_chains(moving_side, fixed_side, groups)
            out["target_rmsd"] = round(target, 2)
            _, _, alone, inner = fit_chains({c: p for c, p in mine.items() if c in side},
                                            inside, groups)
            out["binder_rmsd"] = round(alone, 2)
            a = [p for m, f in inner.items() for p in mine[m]]
            b = [p for m, f in inner.items() for p in theirs[f]]
            out["pose_rmsd"] = round(rms_after(a, b, rotate, shift), 2)
        except ValueError:
            pass
    return moved_lines(lines, rotate, shift), {**out, "placed": True}


class PredictGenerator(Generator):
    """What does this complex look like, and how sure is the model of it?

    Takes sequences -- typed, or read off a structure -- and returns one
    structure per sample with a confidence on every interface. When it was given
    the structure the sequences came from, it says how far the answer is from
    it, which is the part a person checking a design actually wants.
    """

    name = "predict"

    def __init__(self, model: BoltzModel):
        self.model = model

    def diagnose(self) -> dict:
        problems = self.model.problems()
        report = {"predictor": BOLTZ_MODEL, "version": BOLTZ_VERSION,
                  "interpreter": self.model.python, "versions": dict(self.model.found),
                  "weights": [], "problems": problems}
        if not problems:
            report["weights"] = sorted(BOLTZ_WEIGHTS)
        return report

    def generate(self, spec, job):
        wrong = boltz_problems(spec)
        if wrong:
            job["error"] = ("this job cannot be run:\n"
                            + "\n".join("  ! " + problem for problem in wrong))
            return
        missing = self.model.problems()
        if missing:
            job["error"] = ("cannot run Boltz-1 here:\n"
                            + "\n".join("  ! " + problem for problem in missing))
            return
        chains, binder = spec["chains"], list(spec.get("binder") or [])
        reference = list(atom_lines((spec.get("reference") or {}).get("pdb") or ""))
        work = Path(tempfile.mkdtemp(prefix="proteincad_boltz_"))
        try:
            try:
                found, failed, command, seed = self.model.predict(
                    {"complex": spec}, spec.get("run") or {}, work,
                    note=lambda stage: job.__setitem__("stage", stage),
                    stop=lambda: bool(job.get("cancel")))
            except SetupError as error:
                if not job.get("cancel"):
                    job["error"] = str(error)
                return
            job["log"] = " ".join(command)
            if failed:
                job["error"] = failed["complex"]
                return
            for index, result in enumerate(found["complex"]):
                metrics = boltz_metrics(result, chains, binder)
                metrics["seed"] = seed
                lines = boltz_restore(result["pdb"], chains)
                if reference:
                    lines, extra = boltz_compare(lines, reference, chains, binder)
                    metrics.update(extra)
                metrics.update(boltz_verdict(metrics))
                metrics["rank"] = index + 1
                job["designs"].append({"name": f"boltz_{index + 1:02d}",
                                       "pdb": stack_pdb(lines), "metrics": metrics})
                job["progress"] = len(job["designs"])
            job["stage"] = job["designs"][0]["metrics"]["reading"]
        finally:
            shutil.rmtree(work, ignore_errors=True)


def predict_describe_options(models_dir=None) -> dict:
    """What a prediction can be asked for, and how to read one."""
    return {
        "predictor": BOLTZ_MODEL, "label": "Boltz-1", "version": BOLTZ_VERSION,
        "licence": BOLTZ_LICENCE, "no_msa": BOLTZ_NO_MSA,
        "kinds": ["protein", "dna", "rna", "ligand"],
        "thresholds": {"good_iptm": BOLTZ_GOOD_IPTM, "fair_iptm": BOLTZ_FAIR_IPTM,
                       "good_ipae": BOLTZ_GOOD_IPAE, "good_plddt": BOLTZ_GOOD_PLDDT,
                       "good_rmsd": BOLTZ_GOOD_RMSD, "target_rmsd": BOLTZ_TARGET_RMSD},
        "defaults": {"samples": BOLTZ_SAMPLES, "recycles": BOLTZ_RECYCLES,
                     "steps": BOLTZ_STEPS, "stepScale": BOLTZ_STEP_SCALE,
                     "potentials": False},
        "limits": {"residues": BOLTZ_MAX_RESIDUES, "chains": len(BOLTZ_IDS),
                   "pockets": 1, "pocket_distance": 6.0,
                   "templates": False, "contact_constraints": False, "affinity": False},
        "folders": sorted(FOLDERS),
    }


class BoltzFolder:
    """Boltz-1 as stage two's folding check.

    Predicts every designed chain together, which ESMFold cannot: an oligomer,
    or a binder that came out as several chains, gets an answer rather than a
    note saying why there is none. With `target` it predicts the binder against
    what it was designed for.
    """

    name = BOLTZ_MODEL
    assemblies = True

    def __init__(self, model: BoltzModel):
        self.model = model

    @property
    def found(self) -> dict:
        return self.model.found

    def problems(self) -> list:
        return self.model.problems()

    def fold_assemblies(self, sequences: list, chains: list, numbers: dict, work: Path,
                        target: str = "", run: dict | None = None,
                        note=None, stop=None) -> tuple:
        """([{"spec", "result"} or None, ...], why the missing ones are missing)."""
        context = boltz_chains(target, ligands=False) if target else {"chains": []}
        if context.get("problems"):
            raise SetupError("the target cannot be predicted: "
                             + "; ".join(context["problems"]))
        specs = {}
        for index, parts in enumerate(sequences):
            taken = set(chains)
            pool = [c for c in BOLTZ_IDS if c not in taken]
            entries = [{"id": chain, "type": "protein", "sequence": part,
                        "from": {"chain": chain, "numbers": list(numbers.get(chain) or [])}}
                       for chain, part in zip(chains, parts)]
            for other in context["chains"]:
                one = other["id"] if other["id"] not in taken else pool.pop(0)
                taken.add(one)
                pool = [c for c in pool if c != one]
                entries.append({**other, "id": one})
            specs[f"seq_{index + 1:02d}"] = {"chains": entries, "binder": list(chains)}
        wrong = [p for spec in specs.values() for p in boltz_problems(spec)]
        if wrong:
            raise SetupError("; ".join(dict.fromkeys(wrong)))
        settings = {key: value for key, value in (run or {}).items()
                    if key in ("recycles", "steps", "stepScale", "potentials", "seed")}
        found, failed, _, _ = self.model.predict(specs, {**settings, "numDesigns": 1},
                                                 work / "boltz", note, stop)
        return ([{"spec": specs[name], "result": found[name][0]} if name in found else None
                 for name in specs], next(iter(failed.values()), ""))


def place_assembly(prediction: dict, binder: list, target: list, chains: list) -> tuple:
    """A predicted assembly on the backbone it was designed for.

    Two frames, and which is used is the point. With a target the prediction is
    superposed on the *target*, so the binder lands where the model put it, and
    `pose_rmsd` is how far that is from where it was designed to be. Without one
    -- or with a target the model did not reproduce, whose frame means nothing --
    it is superposed on the backbone itself.
    """
    spec, result = prediction["spec"], prediction["result"]
    lines = boltz_restore(result["pdb"], spec["chains"])
    with_target = len(spec["chains"]) > len(chains)
    metrics = boltz_metrics(result, spec["chains"], chains if with_target else None)
    metrics.pop("source", None)
    mine = [line for line in lines if line[21] in chains]
    out = {"folded": True, "placed": False, "plddt": chain_plddt(mine),
           "single_sequence": True}
    for key in ("ptm", "iptm", "confidence_score", "pair_iptm", "binder_iptm", "ipae"):
        if metrics.get(key) is not None:
            out[key] = metrics[key]
    groups = same_sequence_groups([e for e in spec["chains"] if e["id"] in chains])
    try:
        rotate, shift, rmsd, mapping = fit_chains(traces(mine), traces(binder), groups)
    except ValueError as error:
        out["why"] = str(error)
        return "\n".join(mine) + "\nEND\n", out
    out["placed"] = True
    out["rmsd_to_backbone"] = round(rmsd, 2)
    # Which designed chain each predicted copy turned out to be.
    mine = [line[:21] + mapping.get(line[21], line[21]) + line[22:] for line in mine]
    mine.sort(key=lambda line: chains.index(line[21]))
    if with_target:
        rest = [line for line in lines if line[21] not in chains]
        try:
            turn, move, off, _ = fit_chains(
                traces(rest), traces(target),
                same_sequence_groups([e for e in spec["chains"] if e["id"] not in chains]))
            out["target_rmsd"] = round(off, 2)
            mobile, fixed = traces(mine), traces(binder)
            shared = [c for c in fixed if len(mobile.get(c, ())) == len(fixed[c])]
            out["pose_rmsd"] = round(rms_after(
                [p for c in shared for p in mobile[c]], [p for c in shared for p in fixed[c]],
                turn, move), 2)
            if off <= BOLTZ_TARGET_RMSD:
                rotate, shift = turn, move
        except ValueError:
            pass
        out["reading"] = boltz_verdict({**out, "chains": len(spec["chains"])})["reading"]
    return "\n".join(moved_lines(mine, rotate, shift)) + "\nEND\n", out


class FoldGenerator(Generator):
    """Stage two: turn a backbone into a protein, and check that it is one.

    Given a backbone sitting on its target, this designs a sequence for it and
    then folds that sequence on its own. If the prediction lands back on the
    backbone it was designed for, the design is self-consistent -- the sequence
    really does encode the shape that was drawn against the target. If it does
    not, the backbone was a shape nobody can build, and the number says so
    before anyone spends a month in a lab finding out.

    The two halves fail independently on purpose. Sequence design is cheap and
    almost always available; folding wants a real GPU and eleven gigabytes of
    weights. A worker that can only do the first still returns something useful.
    """

    name = "fold"

    def __init__(self, mpnn: ProteinMPNN | None, folder=None, placer=None, boltz=None,
                 ligandmpnn: LigandMPNN | None = None):
        # Either designer may be absent, and a worker with only one is a worker
        # that runs the jobs which want it: a Mac that has LigandMPNN through
        # RFdiffusion3 has no ProteinMPNN checkout and does not need one.
        self.mpnn = mpnn
        self.ligandmpnn = ligandmpnn
        self.folder = folder or NoFolder()
        # The other way to check a fold, where it is installed. Which one a job
        # uses is the job's own choice -- see `folder_for`.
        self.boltz = boltz
        # Stage three as a step inside stage two, rather than a job after it.
        # Optional, like the folder above and for the same reason: a worker
        # without PLACER still designs sequences. What it will not do is
        # quietly hand back designs with no site number after a job asked for
        # one -- `site_scoring` refuses by name instead.
        self.placer = placer
        self._report: dict | None = None

    def report(self) -> dict | None:
        return self._report

    def diagnose(self) -> dict:
        # Asked first: it is what fills in the version report below.
        folding = self.folder.problems()
        by_protein = (self.mpnn.problems() if self.mpnn is not None
                      else ["ProteinMPNN is not set up on this worker"])
        # `installed`, not `problems`: the second imports torch, and this is asked
        # at every start.
        by_ligand = (self.ligandmpnn.installed() if self.ligandmpnn is not None
                     else ["LigandMPNN is not set up on this worker"])
        self._report = {
            "proteinmpnn": str(self.mpnn.repo) if self.mpnn is not None else "",
            "ligandmpnn": ({"interpreter": self.ligandmpnn.python,
                            "weights": str(self.ligandmpnn.weights), "problems": by_ligand}
                           if self.ligandmpnn is not None else {"problems": by_ligand}),
            "folder": self.folder.name,
            "versions": getattr(self.folder, "found", {}),
            # The stage is load-bearing while either designer works. A missing
            # predictor is reported on each design instead, where it belongs,
            # rather than refusing a job that would still have produced
            # sequences -- and a missing designer is reported by name when a job
            # asks for it, which is when it matters.
            "problems": by_protein if (by_protein and by_ligand) else [],
            "folding": folding,
            # Why a `scoreSite` job would be refused here, and empty when it
            # would not be. Beside the folder's own problems because this stage
            # now has two optional halves, and a diagnosis that named one of
            # them would send somebody to the wrong model.
            "scoring": (self.placer.problems() if self.placer
                        else ["PLACER is not set up on this worker"]),
        }
        return self._report

    def folder_for(self, spec):
        """Which predictor checks this job's folds.

        Named means that one, and if it is not here the designs say so: quietly
        using the other would put two models' numbers in one column. Not named
        means Boltz-1 where it works, and what this stage always used otherwise.
        """
        asked = folder_of(spec)
        if asked == "boltz1":
            return self.boltz or NoFolder()
        if asked == "auto" and self.boltz is not None and not spec.get("score") \
                and not self.boltz.problems():
            return self.boltz
        return self.folder

    def sequencer_for(self, spec: dict, pdb_text: str, job: dict):
        """Which designer sequences this job, as (name, designer, note), or None
        having set `job["error"]`.

        Named means that one, and if it is not here the job says so: quietly using
        the other would put two models' numbers in one column. Not named means
        LigandMPNN where the file has a ligand, an ion or nucleic acid for it to
        see and this machine has it -- and what this stage always used otherwise.
        The note is for the one case that is not a choice: `auto`, a structure
        with something to see, and no LigandMPNN to see it with.
        """
        asked = sequencer_of(spec)
        run = spec.get("run") or {}
        note = ""
        wants = asked == "ligandmpnn" or (
            asked == "auto" and has_ligand_context(pdb_text))
        if wants:
            if self.ligandmpnn is None:
                found = ["LigandMPNN is not set up on this worker"]
            else:
                found = self.ligandmpnn.problems(run.get("noise"))
            if not found:
                return "ligandmpnn", self.ligandmpnn, ""
            if asked == "ligandmpnn":
                job["error"] = ("cannot design sequences with LigandMPNN here:\n"
                                + "\n".join("  ! " + p for p in found))
                return None
            note = ("this structure has a ligand, ion or nucleic acid and ProteinMPNN cannot "
                    "see it; LigandMPNN could not be used (" + found[0].split(" — ")[0] + ")")
        problems = (self.mpnn.problems() if self.mpnn is not None
                    else ["ProteinMPNN is not set up on this worker"])
        if problems:
            job["error"] = "cannot design sequences here:\n" + "\n".join("  ! " + p for p in problems)
            return None
        return "proteinmpnn", self.mpnn, note

    def generate(self, spec, job):
        subject = spec.get("complex", {})
        pdb_text = subject.get("pdb", "")
        chosen = self.sequencer_for(spec, pdb_text, job)
        if chosen is None:
            return
        sequencer, designer, sequencer_note = chosen
        # However many chains the binder turned out to be. Nothing chooses that
        # number: RFdiffusion writes one chain per contig block, and the blocks
        # come from wherever the crop happened to fall. ProteinMPNN designs a
        # list of chains as readily as one, so there is nothing to restrict.
        chains = [c for c in (subject.get("binderChains") or []) if c]
        hotspots = set(spec.get("target", {}).get("hotspots") or [])
        run = spec.get("run", {})
        count = max(1, int(run.get("numDesigns", 8) or 8))
        top = max(1, min(count, int(run.get("foldTop", 2) or 2)))
        temperature = float(run.get("samplingTemp", 0.1) or 0.1)
        seed = int(run.get("seed", 0) or 0)

        wanted = set(chains)
        binder = [line for line in atom_lines(pdb_text) if line[21] in wanted]
        target = [line for line in atom_lines(pdb_text) if line[21] not in wanted]
        # Per chain and in the order asked for, because that is the order
        # ProteinMPNN answers in and the order the sequences are threaded back.
        backbones = {chain: alpha_carbons(l for l in binder if l[21] == chain)
                     for chain in chains}
        lengths = [len(backbones[chain]) for chain in chains]
        if not chains or min(lengths, default=0) < 3:
            present = ", ".join(sorted({l[21] for l in atom_lines(pdb_text)})) or "none"
            job["error"] = (f"the complex has no usable binder chain "
                            f"(asked for {', '.join(chains) or 'nothing'}; it holds {present})")
            return
        # No counterpart is a protocol, not an omission. An unconditional
        # monomer is designed against nothing and a symmetric ring against its
        # own copies -- which are in `binder` already, so MPNN sees every
        # contact that exists. Monomer design is the ordinary use of
        # ProteinMPNN, not an edge case; refusing it here meant neither of the
        # two things this pipeline actually produces from scratch -- a Cn rotor
        # out of symmetry mode, a single chain out of ESM3 -- could be taken on
        # to a sequence at all. Nothing is checked here because there is nothing
        # left to check: the chains exist and they are long enough, which the
        # test above has already established.

        # Only target atoms anywhere near the binder can touch it, and a crop is
        # mostly atoms that cannot.
        backbone = [point for chain in chains for point in backbones[chain]]
        middle = centroid(backbone)
        reach = max(sum((p[i] - middle[i]) ** 2 for i in range(3)) ** 0.5 for p in backbone) + 12.0
        nearby = [line for line in target
                  if sum((c - m) ** 2 for c, m in zip(coordinates(line), middle)) <= reach * reach]
        interface = heavy_atoms(nearby)
        picked = heavy_atoms(line for line in nearby
                             if f"{line[21]}{line[22:26].strip()}" in hotspots)

        # Stage three, resolved before stage two starts: "say which residue"
        # is not a thing to find out after eight sequences have been designed
        # and folded.
        scoring = self.site_scoring(spec, job, pdb_text)
        if scoring is None:
            return

        work = Path(tempfile.mkdtemp(prefix="proteincad_fold_"))
        try:
            job["stage"] = (f"designing {count} sequences for {sum(lengths)} residues"
                            + (f" across {len(chains)} chains" if len(chains) > 1 else ""))
            complex_pdb = work / "complex.pdb"
            complex_pdb.write_text(pdb_text if pdb_text.endswith("\n") else pdb_text + "\n")
            groups, group_weights = tie_sets(run, chains, with_weights=True)
            asked = {"lengths": lengths, "tied": groups, "weights": group_weights,
                     "membrane": run.get("membrane"), "fixed": run.get("fixedPositions")}
            if sequencer == "ligandmpnn":
                asked.update(noise=run.get("noise"), side_chains=bool(run.get("sideChains")),
                             note=lambda stage: job.__setitem__("stage", stage),
                             stop=lambda: bool(job.get("cancel")))
            try:
                sequences = designer.design(complex_pdb, chains, count, temperature, seed,
                                            work, **asked)
            except SetupError as error:
                job["error"] = str(error)
                return
            wrong = [parts for parts, _ in sequences
                     if [len(p) for p in parts] != lengths]
            if not sequences or wrong:
                job["error"] = (f"{'LigandMPNN' if sequencer == 'ligandmpnn' else 'ProteinMPNN'} "
                                f"returned {len(sequences)} sequences, "
                                f"{len(wrong)} of them not {lengths} residues long — "
                                "what it designed is not what was asked for")
                return

            # A weighted multi-state job asked for a preference; this is the
            # measurement of whether it got one. Done before folding because it
            # is seconds of CPU and the fold is minutes of GPU -- a design whose
            # preference went the wrong way is worth seeing early.
            preference: list = []
            if run.get("stateChains"):
                job["stage"] = "scoring each design against each state"
                try:
                    preference = realized_preference(
                        self.mpnn, pdb_text, run, sequences, chains, work,
                        seed=seed, designed_by=sequencer)
                except SetupError as error:
                    print(f"[proteincad] realized preference: {error}", flush=True)

            folded, why = [], ""
            subunit = False
            if job["cancel"]:
                return
            folder = self.folder_for(spec)
            assemblies: list = []
            if folder.problems():
                why = "; ".join(folder.problems())
            elif getattr(folder, "assemblies", False):
                against = (run.get("foldWith") or "binder") == "complex" and bool(target)
                try:
                    assemblies, why = folder.fold_assemblies(
                        [parts for parts, _ in sequences[:top]], chains,
                        {chain: list(dict.fromkeys(
                            int(line[22:26]) for line in binder if line[21] == chain))
                         for chain in chains},
                        work, target=stack_pdb(target) if against else "", run=run,
                        note=lambda stage: job.__setitem__("stage", stage),
                        stop=lambda: bool(job.get("cancel")))
                except SetupError as error:
                    why = str(error).splitlines()[0][:240]
                    print(f"[proteincad] {error}", flush=True)
                if why:
                    why = why.splitlines()[0][:240]
            elif len(chains) > 1 and identical_subunits(sequences):
                # Every chain carries the same sequence, which is what tying
                # them asks for, so there is exactly one fold to check and
                # folding it is the honest question: does the subunit hold its
                # shape? It does not test the interfaces -- ESMFold predicts
                # one chain at a time -- but a ring whose subunit does not fold
                # is already answered, and the alternative was the whole
                # oligomer branch below, which returns no verdict at all. The
                # metrics say `fold: "subunit"` so nothing can read it as the
                # assembly having been predicted.
                subunit = True
                try:
                    folded = folder.fold([parts[0] for parts, _ in sequences[:top]],
                                              work,
                                              note=lambda stage: job.__setitem__("stage", stage),
                                              stop=lambda: bool(job.get("cancel")))
                except SetupError as error:
                    why = str(error).splitlines()[0][:240]
                    print(f"[proteincad] {error}", flush=True)
            elif len(chains) > 1:
                # ESMFold predicts one chain from one sequence. Folding the
                # pieces separately would answer a different question from the
                # one being asked -- whether each chain holds its own shape, not
                # whether they hold it together -- so it is not done quietly.
                why = (f"the binder is {len(chains)} chains with different sequences; "
                       "the folding check predicts one chain at a time")
            else:
                try:
                    folded = folder.fold([parts[0] for parts, _ in sequences[:top]], work,
                                              note=lambda stage: job.__setitem__("stage", stage),
                                              stop=lambda: bool(job.get("cancel")))
                except SetupError as error:
                    # The first line is the reason; the rest is the output it was
                    # read from, which belongs in the log rather than in a field
                    # the panel shows on one line.
                    why = str(error).splitlines()[0][:240]
                    print(f"[proteincad] {error}", flush=True)

            for index, (parts, score) in enumerate(sequences):
                if job["cancel"]:
                    return
                metrics = {
                    "source": sequencer + (
                        f"+{folder.name}" if index < len(folded)
                        or (index < len(assemblies) and assemblies[index]) else ""),
                    "sequence": "/".join(parts),
                    "mpnn_score": score,
                }
                # What the designer knew about this one beyond its score: for
                # LigandMPNN its confidence, how much of that was at the ligand,
                # and what it could see. Nothing for ProteinMPNN, whose designs
                # carry what they always did.
                metrics.update(getattr(sequences[index], "extra", None) or {})
                if index < len(preference):
                    metrics["preference"] = preference[index]
                if sequencer_note:
                    metrics["sequencer_note"] = sequencer_note
                if run.get("fixedPositions"):
                    # Said on every design, because "the active site was kept"
                    # is a claim about this sequence and not about the job.
                    metrics["held_residues"] = sum(
                        len(v) for v in run["fixedPositions"].values())
                if index < len(assemblies) and assemblies[index]:
                    pdb, extra = place_assembly(assemblies[index], binder, target, chains)
                    metrics.update(extra)
                    metrics["fold"] = ("complex" if "target_rmsd" in extra
                                       else "assembly" if len(chains) > 1 else "whole")
                elif index < len(folded) and subunit:
                    # The prediction is one subunit; the structure stays the
                    # whole assembly. Scoring the fit against a single chain
                    # keeps the RMSD meaningful -- it is the subunit's own idea
                    # of its shape against the one that was diffused -- while
                    # the coordinates remain the ring they were designed for.
                    threaded = []
                    for chain, sequence in zip(chains, parts):
                        threaded += thread_sequence(
                            [line for line in binder if line[21] == chain], sequence)
                    pdb = "\n".join(threaded) + "\nEND\n"
                    one = [line for line in binder if line[21] == chains[0]]
                    _, extra = self.place_prediction(folded[index], one)
                    metrics.update(extra)
                    metrics["fold"] = "subunit"
                    metrics["placed"] = False
                    metrics["why"] = (
                        f"one subunit of {len(chains)} was folded, not the assembly: "
                        "every chain carries the same sequence, so this says whether "
                        "the subunit holds its shape, not whether the interfaces do")
                elif index < len(folded):
                    pdb, extra = self.place_prediction(folded[index], binder)
                    metrics.update(extra)
                    metrics["fold"] = "whole"
                else:
                    threaded = []
                    for chain, sequence in zip(chains, parts):
                        threaded += thread_sequence(
                            [line for line in binder if line[21] == chain], sequence)
                    pdb = "\n".join(threaded) + "\nEND\n"
                    metrics["folded"] = False
                    if why:
                        metrics["why"] = why
                # Only when there is something to be in contact with. A monomer
                # and a symmetric ring are designed against no target at all, and
                # a flat `contacts: 0` on those reads as a design that touches
                # nothing rather than as a question that was never asked.
                if interface:
                    metrics["contacts"] = close_contacts(heavy_atoms(atom_lines(pdb)), interface)
                if hotspots:
                    metrics["hotspot_contacts"] = close_contacts(
                        heavy_atoms(atom_lines(pdb)), picked)
                # The site number goes on the same row as the fold number,
                # because the two together are the design's case. As a separate
                # job it would be a separate row in a separate queue slot that
                # somebody has to join back up by name -- which is the step
                # where a good site gets attributed to the wrong design.
                if scoring:
                    job["stage"] = (f"scoring the site of design {index + 1} "
                                    f"of {len(sequences)}")
                    scored = self.score_site(pdb, f"seq_{index + 1:02d}",
                                             target, scoring, work, job)
                    if scored is None:
                        return
                    metrics.update(scored)
                job["designs"].append({
                    "name": f"seq_{index + 1:02d}", "pdb": pdb, "metrics": metrics,
                })
                job["progress"] = len(job["designs"])
                job["stage"] = f"scored {len(job['designs'])} of {len(sequences)}"

            if scoring:
                job["stage"] = fold_site_summary(job["designs"], scoring)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def site_scoring(self, spec: dict, job: dict, pdb_text: str):
        """What an inline site score should look at.

        Three answers, and the third is the point. `False` when none was asked
        for, which is the ordinary case. A dict when there is a site to score.
        `None`, having set `job["error"]`, when a score was asked for and
        cannot be given -- because a fold job that asked for a site number and
        came back without one looks exactly like a design whose site is fine.
        """
        asked = spec.get("score") if isinstance(spec.get("score"), dict) else {}
        if not asked:
            return False
        if self.placer is None:
            job["error"] = (
                "this worker cannot score a site while it designs sequences: PLACER "
                "is not set up here. Run the sequence design without `scoreSite`, or "
                "install it: colab_worker.py setup --only placer")
            return None
        problems = self.placer.problems()
        if problems:
            job["error"] = ("cannot score the site of each design:\n"
                            + "\n".join("  ! " + p for p in problems))
            return None

        mode = placer_mode_spec(asked.get("mode"))
        site = {key: value for key, value in (asked.get("site") or {}).items()
                if value not in (None, "", [], {})}
        if not site:
            # Normally the spec names it: the builders infer on the near side,
            # where the message reaches whoever asked. This is for a spec that
            # arrived from somewhere else -- an older client, a hand-written
            # job -- and it is the same function they call.
            site = infer_site(spec.get("target", {}).get("hotspots") or [], mode, pdb_text)
        wrong = (placer_site_problems(site, mode)
                 or site_absences(pdb_text, site))
        if wrong:
            job["error"] = "cannot score the site of each design: " + "; ".join(wrong)
            return None
        # The apo protocol has to say so, or a structure that happens to carry a
        # ligand would have it predicted too -- a different question from the
        # one asked, answered under the same name. Same line as the standalone
        # stage, for the same reason.
        if mode["ligand"] == "none":
            site["excludeLigand"] = True
        samples = max(1, min(int(asked.get("samples") or PLACER_INLINE_SAMPLES),
                             PLACER_SAMPLES_MAX))
        return {"site": site, "mode": mode, "samples": samples}

    def score_site(self, pdb: str, name: str, target: list, scoring: dict,
                   work, job: dict):
        """One design's site, scored where the design actually sits.

        The design is the binder on its own, so the target goes back first:
        scoring an interface site with one side of it missing would be a number
        about a different structure, honestly arrived at and wrong.

        Returns metrics to merge, or None when the job is over, which is a
        cancel. A score that *fails* is recorded on the design instead of
        failing the job: the sequences cost GPU minutes and are worth having
        either way, and the failure is on the row and in the stage line, which
        is where somebody would look for it.
        """
        joined = stack_pdb(atom_lines(pdb), target) if target else pdb
        before = job.get("error") or ""
        # A directory per design. `sample` writes its request, its script and
        # its output under fixed names, and it reads the output back when the
        # process exits 0 -- so a shared directory is one exit code away from
        # reporting the previous design's ensemble as this one's. That is the
        # exact mistake this whole stage exists to prevent, and a subdirectory
        # is the cost of ruling it out.
        where = Path(work) / f"site_{name}"
        where.mkdir(parents=True, exist_ok=True)
        models = self.placer.sample(joined, name, dict(scoring["site"]),
                                    scoring["samples"], where, job)
        if models is None:
            if job.get("cancel"):
                return None
            reason = str(job.get("error") or "PLACER said nothing").splitlines()[0]
            job["error"] = before
            return {"site": site_name(scoring["site"]),
                    "site_mode": scoring["mode"]["id"],
                    "site_scored": False, "site_error": reason[:240]}

        ranked = rank_placer_models(models, "prmsd")
        ensemble = placer_ensemble(ranked, "prmsd")
        ensemble.update(placer_pose(ranked, joined, scoring["site"]))
        verdict = placer_verdict(ensemble)
        out = {"site": site_name(scoring["site"]),
               "site_mode": scoring["mode"]["id"],
               "site_scored": True,
               "site_models": ensemble.get("scored", len(ranked)),
               "site_good": verdict["good"],
               "site_reading": verdict["reading"]}
        # The median is the headline here, where the standalone stage leads with
        # the best model: this number exists to compare designs, and the best of
        # twenty samples is the tail of a distribution that moves with the
        # sample count, while the median is the ensemble's own answer. The best
        # is kept beside it because upstream's threshold is phrased in it.
        for key, into in (("prmsd_median", "site_prmsd"),
                          ("prmsd_best", "site_prmsd_best"),
                          ("plddt_median", "site_plddt"),
                          ("plddt_pde_median", "site_plddt_pde")):
            if ensemble.get(key) is not None:
                out[into] = ensemble[key]
        if ensemble.get("confident") is not None:
            out["site_confident"] = ensemble["confident"]
        return out

    @staticmethod
    def place_prediction(prediction: str, backbone: list) -> tuple:
        """Put a prediction where the design it was made from sits.

        A predictor answers in its own frame -- it was given a sequence, not a
        position -- so what comes back is the right protein in the wrong place.
        Superposing it on the backbone it was designed for moves it onto the
        residues the user picked, and the RMSD of that fit is the measurement
        worth having: it is how far the sequence's own idea of its shape is from
        the shape that was drawn.
        """
        lines = list(atom_lines(prediction))
        predicted = alpha_carbons(lines)
        fixed = alpha_carbons(backbone)
        if len(predicted) != len(fixed) or len(fixed) < 3:
            return prediction, {"folded": True, "placed": False,
                                "why": f"predicted {len(predicted)} residues against {len(fixed)}"}

        rotate, shift, rmsd = superpose(predicted, fixed)
        moved = []
        for line in lines:
            point = coordinates(line)
            moved.append(with_coordinates(line, [
                sum(rotate[i][j] * point[j] for j in range(3)) + shift[i] for i in range(3)]))

        # output_to_pdb puts per-residue confidence in the B-factor column.
        # Releases have disagreed on whether it is a fraction or a percentage,
        # so it is read rather than assumed: nothing real scores 1.5.
        scores = [float(line[60:66]) for line in lines if line[12:16].strip() == "CA"]
        plddt = sum(scores) / len(scores) if scores else 0.0
        return "\n".join(moved) + "\nEND\n", {
            "folded": True,
            "placed": True,
            "plddt": round(plddt * 100 if plddt <= 1.5 else plddt, 1),
            "rmsd_to_backbone": round(rmsd, 2),
        }


# ------------------------------------------------------------------ pipeline


# ----------------------------------------------------------- running esm3


def esm3_residues(pdb_text: str, wanted=None) -> list:
    """Residues of a structure, in file order, as (chain, seq, lines).

    `wanted` is a set of `A59`-style labels -- what the viewer calls a picked
    residue -- and selects a subset in the file's own order rather than in the
    order they were clicked, because a motif is a stretch of chain and the model
    is going to be told so.
    """
    out: list = []
    index: dict = {}
    for line in atom_lines(pdb_text):
        chain, seq = residue_key(line)
        if wanted is not None and f"{chain}{seq}" not in wanted:
            continue
        key = (chain, seq)
        if key not in index:
            index[key] = len(out)
            out.append((chain, seq, []))
        out[index[key]][2].append(line)
    return out


def esm3_layout(spec: dict) -> dict:
    """Where everything the model is given sits in the chain it is asked for.

    This is the part of an ESM3 job with no RFdiffusion equivalent and the part
    worth testing, so it is worked out here -- on a machine with no GPU and no
    weights -- rather than inside the model script. What comes out is explicit
    enough that the script only has to copy rows into tensors.

        length      how long the designed chain is
        sequence    the sequence track as the model will see it, _ for masked
        motif       design position -> which input residue goes there
        ss8         the secondary structure track, _ for unconstrained
        sasa        exposure targets, as (first, last, value) over 1-based
        function    function terms, the same shape

    A motif is placed rather than described. RFdiffusion says `10-40/A17-29/5-15`
    and lets the contig parser sample the gaps; there is no contig here, so the
    spans are laid down in file order and the spare length is shared out evenly
    between the gaps -- ends included, so a single motif lands in the middle
    rather than at residue 1 with everything built off one side.
    """
    spec = spec or {}
    run = spec.get("run") or {}
    mode = esm3_mode_spec(spec.get("mode"))
    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    binder = spec.get("binder") or {}

    typed = str(run.get("sequencePrompt") or "").strip().upper()
    hotspots = set(target.get("hotspots") or [])
    pdb = target.get("pdb") or ""

    # Which residues of the input are given to the model. A motif is the picked
    # ones; the modes that take a whole structure take all of it.
    if mode["id"] == "motif":
        source = esm3_residues(pdb, hotspots) if pdb else []
    elif mode["prompt"] and pdb:
        source = esm3_residues(pdb)
    else:
        source = []

    # Which tracks this protocol hands over is the table's own statement, and it
    # is the whole difference between the protocols: inverse folding gives the
    # structure and masks the sequence, structure prediction does the opposite.
    # Reading it from the table rather than from the mode id is what stops those
    # two from being the same job -- which is what they were when this filled in
    # every track it could find a value for, leaving the model with nothing to
    # generate and a plan whose passes had no masked positions to fill.
    gives_sequence = "sequence" in tuple(mode["prompt"])
    gives_structure = "structure" in tuple(mode["prompt"])

    flat = typed.replace("|", "") if typed else ""
    if typed:
        # A typed prompt is the whole statement of what the chain is: its length
        # is the design's length and its letters are the given positions.
        length = len(flat)
    elif mode["id"] in ("inverse", "predict", "resample") and source:
        length = len(source)
    else:
        low = int(binder.get("lengthMin", 0) or 0)
        high = int(binder.get("lengthMax", 0) or 0)
        length = max(low, 1) if high <= low else (low + high) // 2

    letters = list(flat if typed else "_" * length)
    motif: list = []

    if source and not typed:
        if mode["id"] in ("inverse", "predict", "resample"):
            places = list(range(len(source)))
        else:
            # Spans, in file order: a run of consecutive residues in one chain.
            spans: list = []
            for position, (chain, seq, _lines) in enumerate(source):
                number = int(re.sub(r"[^0-9-]", "", seq) or 0)
                if (spans and spans[-1]["chain"] == chain
                        and spans[-1]["last"] + 1 == number):
                    spans[-1]["last"] = number
                    spans[-1]["count"] += 1
                else:
                    spans.append({"chain": chain, "last": number, "count": 1,
                                  "at": position})
            kept = sum(span["count"] for span in spans)
            if kept > length:
                raise ValueError(
                    f"the {kept} picked residues do not fit in a {length}-residue design — "
                    "raise the length, or pick fewer")
            gaps = len(spans) + 1
            spare = length - kept
            share, extra = divmod(spare, gaps)
            places, cursor = [], 0
            for index, span in enumerate(spans):
                cursor += share + (1 if index < extra else 0)
                for offset in range(span["count"]):
                    places.append(cursor + offset)
                cursor += span["count"]

        for position, place in enumerate(places):
            chain, seq, lines = source[position]
            motif.append({"at": place, "chain": chain, "seq": seq})
            if gives_sequence and run.get("keepSequence", True):
                name = (lines[0][17:20].strip() if lines else "")
                one = next((k for k, v in THREE_LETTER.items() if v == name), "")
                if one:
                    letters[place] = one

    # Partial resampling: forget a fraction of the protein and write it again.
    # The dial between a copy of the input and something unrelated to it, which
    # is the whole protocol -- and it has to happen here, where the prompt is
    # built, because "masked" is a property of the prompt and not of the plan.
    #
    # The same positions on both tracks, so what comes back is a region
    # rewritten rather than a sequence fitted to coordinates it was not allowed
    # to move. Seeded, because a protocol whose output is a variation is one
    # somebody will want to reproduce.
    resampled: list = []
    if mode["id"] == "resample" and motif:
        fraction = float(run.get("fraction", 0.3) or 0.3)
        wanted = max(1, min(len(motif), int(round(fraction * length))))
        picker = random.Random(int(run.get("seed", 0) or 0))
        resampled = sorted(picker.sample(range(len(motif)), wanted))
        for index in reversed(resampled):
            letters[int(motif[index]["at"])] = "_"
            del motif[index]

    ss8 = str(run.get("secondaryStructure") or "").strip().upper()
    return {
        "length": length,
        "sequence": "".join(letters),
        "chainbreaks": [i for i, c in enumerate(typed) if c == "|"] if typed else [],
        "motif": motif,
        "keep_structure": gives_structure and bool(run.get("keepStructure", True)) and bool(motif),
        "resampled": len(resampled),
        "ss8": ss8,
        "sasa": _spans(run.get("sasa") or [], "sasa", True),
        "function": _spans(run.get("function") or [], "function", False),
    }


ESM3_PROBE = r'''
import json, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3])}


def chain(error):
    links, seen = [], error
    while seen is not None and len(links) < 5:
        links.append("%s: %s" % (type(seen).__name__, seen))
        seen = seen.__cause__ or seen.__context__
    return " <- ".join(links)


try:
    import torch
    out["torch"] = torch.__version__
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
except BaseException as error:
    out["problem"] = "torch is not importable (%s)" % chain(error)
else:
    try:
        import esm
        out["esm"] = getattr(esm, "__version__", "present")
        from esm.models.esm3 import ESM3
        from esm.sdk.api import ESMProtein, GenerationConfig
        out["esm3"] = "ok"
    except BaseException as error:
        out["problem"] = "the esm package is not importable (%s)" % chain(error)
    else:
        # Separately, and never fatal: an esm old enough to lack the hosted
        # client can still run local weights perfectly well. Reported so the
        # API path can refuse for a reason instead of failing at the call.
        try:
            from esm.sdk import client
            out["api"] = True
        except BaseException as error:
            out["api"] = False
            out["api_problem"] = "this esm has no hosted client (%s)" % chain(error)
print("ESM3 " + json.dumps(out))
'''

# One process per job rather than per design: loading the weights is most of the
# cost of a short run, so a subprocess for every design would pay it again each
# time. Same reasoning as the folding script next door.
ESM3_SCRIPT = r'''
import json, os, sys, math
import torch
from esm.sdk.api import ESMProtein, GenerationConfig

request = json.loads(open(sys.argv[1]).read())

# Two ways to get a model, one interface afterwards. The hosted client and the
# local weights both satisfy ESM3InferenceClient, so everything below this
# block -- the prompt, the plan, the per-track generate calls, the metrics --
# cannot tell which it was handed, and does not need to.
api_url = str(request.get("api_url") or "")
if api_url:
    from esm.sdk import client
    # From the environment, never from the request file: that file is written
    # into the job directory and stays there to be read back when a run is
    # being explained. A bearer token does not belong in it.
    token = os.environ.get("ESM_API_KEY", "")
    if not token:
        raise SystemExit(
            "no ESM3 API token in the environment. Write one to "
            "~/.proteincad/esm3-token or set PROTEINCAD_ESM3_TOKEN.")
    device = "cpu"
    print("STAGE asking %s for %s (no GPU needed)" % (api_url, request["model"]),
          flush=True)
    model = client(model=request["model"], url=api_url, token=token)
else:
    from esm.models.esm3 import ESM3
    device = "cuda" if torch.cuda.is_available() else "cpu"
    where = "no GPU visible"
    if device == "cuda":
        free, total = torch.cuda.mem_get_info()
        where = "%.1f of %.1f GB free on the %s" % (
            free / 1e9, total / 1e9, torch.cuda.get_device_name(0))
    print("STAGE loading ESM3 (%s)" % where, flush=True)

    model = ESM3.from_pretrained(request["model"]).to(device).eval()


# An HTTP code on its own says nothing about what to do next, and these are the
# four that an API-backed run actually hits. Local weights never produce them,
# so the mapping costs nothing on that path.
REASONS = {
    401: "the token was rejected -- check the one in ~/.proteincad/esm3-token. ",
    403: "the account is not entitled to this model -- "
         "the open model is esm3-sm-open-v1. ",
    429: "rate limited -- fewer designs at once, or wait and resubmit. ",
    402: "the account is out of credit. ",
}


def explain(code):
    return REASONS.get(code, "")


layout = request["layout"]
length = int(layout["length"])

# The motif's own coordinates, read by the library rather than by us: the
# structure track is a (length, 37, 3) tensor in a fixed atom order, and copying
# whole rows out of a protein the library parsed is how to fill it without this
# script having an opinion about which index is CB.
motif_rows = None
if request.get("motif_pdb") and layout.get("keep_structure"):
    given = ESMProtein.from_pdb(request["motif_pdb"])
    motif_rows = given.coordinates

def fresh():
    """A prompt, built again for each design so a run cannot inherit the last
    one's decoded tracks."""
    coordinates = None
    if motif_rows is not None:
        coordinates = torch.full((length, motif_rows.shape[1], 3), float("nan"))
        for position, entry in enumerate(layout["motif"]):
            if position < motif_rows.shape[0]:
                coordinates[int(entry["at"])] = motif_rows[position]
    protein = ESMProtein(
        sequence=layout["sequence"],
        coordinates=coordinates,
    )
    if layout.get("ss8"):
        protein.secondary_structure = layout["ss8"]
    if layout.get("sasa"):
        values = [None] * length
        for first, last, value in layout["sasa"]:
            for index in range(int(first) - 1, min(int(last), length)):
                values[index] = float(value)
        protein.sasa = values
    if layout.get("function"):
        try:
            from esm.sdk.api import FunctionAnnotation
            protein.function_annotations = [
                FunctionAnnotation(label=str(term), start=int(first), end=int(last))
                for first, last, term in layout["function"]
            ]
        except BaseException as error:
            print("STAGE function prompt ignored: %s" % error, flush=True)
    return protein

results = []
for index in range(int(request["count"])):
    protein = fresh()
    for step in request["plan"]:
        track = step["track"]
        # More steps than there are masked positions is not a finer decode, it
        # is an error from inside the sampler. Clamped, and said out loud,
        # because a plan that asked for 8 and got 3 should not look like a plan
        # that asked for 3.
        masked = length
        if track == "sequence":
            masked = max(1, protein.sequence.count("_") if protein.sequence else length)
        steps = max(1, min(int(step.get("num_steps", 8)), masked))
        if steps != int(step.get("num_steps", 8)):
            print("STAGE %s: %d steps, clamped to the masked positions"
                  % (track, steps), flush=True)
        print("STAGE design %d of %s: %s over %d step(s)"
              % (index + 1, request["count"], track, steps), flush=True)
        # Built through the constructor rather than by assigning to the object
        # afterwards: a config class that is frozen, or that validates in
        # __post_init__, accepts the first and silently or loudly refuses the
        # second. Each optional field is added only if this version of the
        # library has it, so a field that has been renamed costs that setting
        # rather than the run.
        wanted = {"track": track, "num_steps": steps}
        if step.get("temperature") is not None:
            wanted["temperature"] = float(step["temperature"])
        if request.get("top_p") is not None:
            wanted["top_p"] = float(request["top_p"])
        if request.get("condition_on_coordinates_only") is not None:
            wanted["condition_on_coordinates_only"] = bool(
                request["condition_on_coordinates_only"])
        try:
            config = GenerationConfig(**wanted)
        except TypeError as error:
            known = {"track": track, "num_steps": steps}
            dropped = sorted(set(wanted) - set(known))
            print("STAGE this esm build does not take %s (%s); running without"
                  % (", ".join(dropped), error), flush=True)
            config = GenerationConfig(**known)
        # The hosted client reports a refusal two ways -- an ESMProteinError
        # returned, or the same object raised -- and which one depends on where
        # in the stack it happened. Both end here, because to this script they
        # are one event: the pass did not produce a protein.
        try:
            protein = model.generate(protein, config)
        except BaseException as error:
            code = getattr(error, "error_code", None)
            raise SystemExit("ESM3 refused the %s pass: %s%s" % (
                track, explain(code), getattr(error, "error_msg", None) or error))
        if getattr(protein, "error_msg", None):
            raise SystemExit("ESM3 refused the %s pass: %s%s" % (
                track, explain(getattr(protein, "error_code", None)),
                protein.error_msg))

    out_pdb = os.path.join(request["out_dir"], "esm3_%03d.pdb" % index)
    protein.to_pdb(out_pdb)

    def number(value):
        try:
            if value is None:
                return None
            if hasattr(value, "mean"):
                value = value.mean()
            value = float(value)
            return None if math.isnan(value) else round(value, 4)
        except BaseException:
            return None

    results.append({
        "pdb": out_pdb,
        "sequence": protein.sequence or "",
        "ptm": number(getattr(protein, "ptm", None)),
        "plddt": number(getattr(protein, "plddt", None)),
    })
    if device == "cuda":
        torch.cuda.empty_cache()

open(request["out"], "w").write(json.dumps(results))
print("STAGE done", flush=True)
'''

ESM3_SCRIPT_NAME = "proteincad_esm3_run.py"


class Esm3Generator(Generator):
    """Backbones from ESM3, as an alternative to RFdiffusion.

    What comes back is a protein rather than a shape: ESM3 writes the sequence
    and the structure on the same pass, so a design arrives with residues
    already chosen. That does not make stage two redundant -- the folding check
    is a second model's independent opinion of the same sequence, and that is
    the point of it -- but it does mean a design is readable straight away.
    """

    name = "esm3"

    def __init__(self, python: str = sys.executable, model: str = ESM3_MODEL,
                 work: Path | None = None, api_url: str = "", token: str = ""):
        self.python = python
        self.model = model
        self.work = work
        # With an address here the weights are never loaded and no GPU is
        # wanted: the model is reached over HTTP and this process only builds
        # the prompt and reads the answer. The token is held rather than
        # written anywhere, and is handed to the run through its environment.
        self.api_url = str(api_url or "").rstrip("/")
        self.token = str(token or "")
        self.found: dict = {}
        self._problems: list | None = None

    def problems(self) -> list:
        if self._problems is None:
            self._problems = self._check()
        return self._problems

    def _check(self) -> list:
        try:
            done = subprocess.run([self.python, "-c", ESM3_PROBE], capture_output=True,
                                  text=True, timeout=600, env=esm3_environment())
        except Exception as error:
            return [f"could not check ESM3: {error}"]

        for line in reversed((done.stdout or "").splitlines()):
            if line.startswith("ESM3 "):
                self.found = json.loads(line[5:])
                break
        else:
            tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-3:]
            return [f"{self.python} could not be asked about ESM3: " + " / ".join(tail)]

        return self._judge()

    def _judge(self) -> list:
        """What `self.found` means, as problems. Separate from the probe that
        fills it so the two can be reasoned about -- and tested -- apart: one
        does I/O against an interpreter, the other only decides."""
        if self.found.get("problem"):
            return [self.found["problem"][:500]
                    + " — run: python colab_worker.py setup --only esm3"]
        problems = []
        if self.api_url:
            # Nothing runs here, so the GPU question does not arise. What does
            # is whether this esm can speak to the API at all, and whether
            # there is a token to speak with.
            if self.found.get("api") is False:
                problems.append(
                    (self.found.get("api_problem") or "this esm has no hosted client")
                    + " — upgrade it: pip install -U 'esm>=3.1.1'")
            if not self.token:
                problems.append(
                    f"no API token — get one at {ESM3_API_SIGNUP} and write it to "
                    "~/.proteincad/esm3-token")
            return problems
        if not self.found.get("cuda"):
            problems.append("no CUDA device — ESM3 on a CPU is minutes per design")
        return problems

    def diagnose(self) -> dict:
        problems = list(self.problems())
        report = {"problems": problems, "weights": []}
        for key in ("python", "torch", "cuda", "gpu", "esm"):
            if key in self.found:
                report[key] = self.found[key]
        return report

    def generate(self, spec, job) -> None:
        if self.problems():
            job["error"] = "; ".join(self.problems())
            return

        try:
            layout = esm3_layout(spec)
            plan = esm3_plan(spec)
        except ValueError as error:
            job["error"] = str(error)
            return

        run = spec.get("run") or {}
        count = max(1, int(run.get("numDesigns", 1) or 1))
        root = Path(self.work) if self.work else Path(tempfile.mkdtemp(prefix="proteincad-esm3-"))
        work = root / f"job-{job.get('id', uuid.uuid4().hex[:8])}"
        designs_dir = work / "out"
        designs_dir.mkdir(parents=True, exist_ok=True)

        # The motif as its own file, numbered in the order the layout places it,
        # so the script can read coordinates for row n and know it belongs at
        # layout["motif"][n]["at"] without matching residue numbers across two
        # files that number them differently.
        motif_pdb = ""
        target_pdb = (spec.get("target") or {}).get("pdb") or ""
        if layout["motif"] and layout["keep_structure"] and target_pdb:
            wanted = {(entry["chain"], entry["seq"]) for entry in layout["motif"]}
            order = {(entry["chain"], entry["seq"]): index
                     for index, entry in enumerate(layout["motif"])}
            lines, serial = [], 1
            for chain, seq, atoms in esm3_residues(target_pdb):
                if (chain, seq) not in wanted:
                    continue
                number = order[(chain, seq)] + 1
                for line in atoms:
                    lines.append(f"{line[:6]}{serial:5d}{line[11:21]}A{number:4d} {line[27:]}")
                    serial += 1
            motif_pdb = str(work / "motif.pdb")
            Path(motif_pdb).write_text("\n".join(lines) + "\nEND\n")

        request = work / "esm3.json"
        script = work / ESM3_SCRIPT_NAME
        out = work / "esm3-out.json"
        request.write_text(json.dumps({
            "model": str(run.get("variant") or self.model).strip() or self.model,
            # The address only. The token travels in the environment, because
            # this file is kept beside the designs for as long as they are.
            "api_url": self.api_url,
            "layout": layout,
            "plan": plan,
            "count": count,
            "top_p": run.get("topP"),
            "condition_on_coordinates_only": run.get("conditionOnCoordinatesOnly"),
            "out_dir": str(designs_dir),
            "out": str(out),
            "motif_pdb": motif_pdb,
        }))
        script.write_text(ESM3_SCRIPT)

        # Recorded the way RFdiffusion's command line is, and for the same
        # reason: with this much settable, the only way to tell a setting that
        # was applied from one this build never heard of is to show what ran.
        job["log"] = ("esm3 " + str(request.parent) + "\n  plan: "
                      + ", ".join(f"{s['track']}:{s['num_steps']}"
                                  f"{':' + str(s['temperature']) if 'temperature' in s else ''}"
                                  for s in plan)
                      + f"\n  length: {layout['length']}, motif: {len(layout['motif'])} residue(s)"
                      + (f"\n  model: {self.api_url} (hosted, no GPU)"
                         if self.api_url else "\n  model: local weights"))

        # The token reaches the run here and nowhere else. ESM_API_KEY is the
        # name the esm SDK reads, so nothing has to be passed through a command
        # line where `ps` would show it.
        env = esm3_environment()
        if self.api_url:
            env["ESM_API_KEY"] = self.token
            # Weights are not being read, and a hub pointed at an absent cache
            # in offline mode is a confusing error to hit on a path that never
            # wanted one.
            env.pop("HF_HUB_OFFLINE", None)

        process = subprocess.Popen([self.python, str(script), str(request)],
                                   env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1)
        tail: list = []
        for line in process.stdout:
            line = line.rstrip()
            print("    " + line[:200], flush=True)
            tail.append(line[:200])
            del tail[:-40]
            if line.startswith("STAGE "):
                job["stage"] = line[6:]
            if job["cancel"]:
                process.terminate()
                job["stage"] = "cancelled"
                return

        code = process.wait()
        if code != 0 or not out.is_file():
            spoken = [line for line in tail if line.strip()]
            said = [line for line in spoken if not line.startswith("STAGE ")]
            job["error"] = ("ESM3 failed: "
                            + (said[-1] if said else f"it exited with {code} and said nothing")
                            + ("\n--- last output ---\n" + "\n".join(spoken[-10:])
                               if spoken else ""))
            return

        self._collect(json.loads(out.read_text()), spec, layout, job)

    def _collect(self, results: list, spec: dict, layout: dict, job: dict) -> None:
        """Place what came back, and say how well it kept what it was given."""
        target_pdb = (spec.get("target") or {}).get("pdb") or ""
        anchors = {}
        if layout["motif"] and layout["keep_structure"] and target_pdb:
            for chain, seq, atoms in esm3_residues(target_pdb):
                for line in atoms:
                    if line[12:16].strip() == "CA":
                        anchors[(chain, seq)] = coordinates(line)

        for index, result in enumerate(results):
            if job["cancel"]:
                return
            pdb = Path(result["pdb"]).read_text() if Path(result["pdb"]).is_file() else ""
            lines = list(atom_lines(pdb))
            if not lines:
                continue

            metrics = {
                "source": "esm3",
                # Which ESM3 produced this, and where it ran. The same model
                # either way, but "the weights on this box" and "their API"
                # are different provenance and a design should carry its own.
                "ran_on": "hosted api" if self.api_url else "local weights",
                "length": layout["length"],
                "sequence": result.get("sequence") or "",
            }
            if result.get("ptm") is not None:
                metrics["ptm"] = result["ptm"]
            if result.get("plddt") is not None:
                metrics["plddt"] = result["plddt"]

            # Back into the scene. ESM3 answers in a frame of its own, so a
            # design is placed by putting the motif it was given back onto the
            # copy of that motif the user is looking at. How far the two are
            # apart afterwards is the measurement that says whether the model
            # actually honoured the motif, so it is reported rather than hidden
            # by the superposition that uses it.
            if anchors:
                mobile, fixed = [], []
                residues = esm3_residues(pdb)
                for entry in layout["motif"]:
                    place = int(entry["at"])
                    if place >= len(residues):
                        continue
                    _chain, _seq, atoms = residues[place]
                    here = next((coordinates(line) for line in atoms
                                 if line[12:16].strip() == "CA"), None)
                    there = anchors.get((entry["chain"], entry["seq"]))
                    if here and there:
                        mobile.append(here)
                        fixed.append(there)
                if len(mobile) >= 3:
                    rotate, shift, rmsd = superpose(mobile, fixed)
                    lines = [with_coordinates(line, [
                        sum(rotate[i][j] * coordinates(line)[j] for j in range(3)) + shift[i]
                        for i in range(3)]) for line in lines]
                    metrics["motif_rmsd"] = round(rmsd, 2)
                    metrics["placed"] = "superposed on the picked residues"
                else:
                    metrics["placed"] = "the model's own frame: too little motif to place it on"
            else:
                metrics["placed"] = "the model's own frame"

            job["designs"].append({
                "name": f"esm3_{index + 1:02d}",
                # Everything ESM3 returns is the model's own work, motif
                # included: the coordinates for a kept residue come back through
                # its structure track rather than copied across, so marking some
                # of them as given would be a claim about provenance that is not
                # true. Nothing marked is read as generated throughout, which is
                # what stage two then designs a sequence for.
                "pdb": "\n".join(lines) + "\nEND\n",
                "metrics": metrics,
            })
            job["progress"] = len(job["designs"])


class ProteinaGenerator(Generator):
    """Binders from NVIDIA's Proteina-Complexa.

    Unlike the other two engines this one is not a library call. Upstream is a
    Hydra pipeline driven by config files -- `complexa design <pipeline.yaml>`
    with `++` overrides -- and its targets come from a checked-in dictionary of
    named entries. So a job here is: write the crop to a file, write a
    one-entry target dictionary beside it, and point the pipeline at that name.
    See `proteina_target_dict`.

    Two things are deliberately not wired up.

    The search is left at `single-pass`. Upstream's default is `best-of-n`
    scored by an AlphaFold2 multimer reward (`binder_generate.yaml`), and that
    is what the published hit rates were measured with -- but it needs AF2
    parameters this deployment does not ship, so asking for it is refused in
    `validate_spec` with that reason rather than silently downgraded. A search
    that quietly became a single pass would report the same field names with
    none of the selection behind them. The reward itself is switched off on the
    command line -- see the override in `generate`, which is load-bearing
    rather than tidy: upstream builds the reward model whether or not the
    search uses one.

    And the environment is its own: Proteina wants Python 3.12 and torch 2.7
    on CUDA 12.6, against an image built on 11.8 for RFdiffusion. Same
    treatment as ESM3 -- a separate interpreter, named here rather than
    assumed, so neither model can move the other's torch. What that
    interpreter is handed is `proteina_environment`, which is where the
    variables upstream's own `env.sh` would have exported live -- COMPLEXA_INIT
    among them, without which the CLI exits before reading a config.
    """

    name = "proteina"

    def __init__(self, python: str = "", work: Path | None = None,
                 ckpts: Path | None = None):
        self.python = str(python or PROTEINA_PYTHON)
        self.work = work
        # The root the per-protocol directories sit in, not one of them.
        self.ckpts = Path(ckpts) if ckpts else Path(PROTEINA_CKPT_ROOT)
        self._problems: list | None = None

    def problems(self) -> list:
        if self._problems is None:
            self._problems = self._check()
        return self._problems

    def _check(self) -> list:
        """Everything that would stop *any* job, before one is accepted.

        The default protocol's weights, not every protocol's. A deployment that
        published the protein pair and not the ligand one is complete -- the
        engine works, one of its three protocols does not -- and refusing every
        job for that would be refusing the configuration that costs thirteen
        gigabytes less. Which protocol is missing its pair is checked in
        `generate`, where the mode is known.
        """
        found = []
        if not Path(self.python).exists():
            found.append(f"no Proteina interpreter at {self.python}; the image "
                         f"builds one at {PROTEINA_ROOT}")
        elif not (Path(self.python).parent / "complexa").exists():
            # The interpreter without the package: a virtualenv that was created
            # and then had its install fail. Distinguished from the case above
            # because the fix is different -- the environment is there and the
            # editable install of the checkout is not.
            found.append(f"{self.python} exists but has no `complexa` command "
                         "beside it, so the Proteina-Complexa package did not "
                         "install. Re-run `colab_worker.py setup --only proteina`.")
        elif not (Path(PROTEINA_HOME) / PROTEINA_CONFIGS).is_dir():
            found.append(f"no config tree at {Path(PROTEINA_HOME) / PROTEINA_CONFIGS}; "
                         "every job copies it, so the checkout has to be in the image")
        found += self.missing(PROTEINA_DEFAULT_MODE)
        arch = proteina_arch_problem()
        if arch:
            found.append(arch)
        return found

    def missing(self, mode_id) -> list:
        """Which of one protocol's two checkpoints are not on the mount.

        Named with the flag that publishes them, because "complexa_ligand.ckpt
        is not in /models/proteina_ligand" is only half an instruction.
        """
        mode = proteina_mode_spec(mode_id)
        model = mode["models"][0]
        where = proteina_ckpt_dir(model, self.ckpts)
        gone = [name for name in (mode["checkpoint"], mode["autoencoder"])
                if not (where / name).exists()]
        if not gone:
            return []
        return [f"{' and '.join(gone)} {'are' if len(gone) > 1 else 'is'} not in "
                f"{where}, so the {mode['label'].lower()} protocol cannot run. "
                f"Publish it: `deploy/aws/worker/build.sh weights {model}`."]

    def generate(self, spec, job):
        problems = self.problems()
        if problems:
            job["error"] = "; ".join(problems)
            return

        mode = proteina_mode_spec(spec.get("mode"))
        # The mode's own pair, which _check could not look at: it runs before a
        # job exists and the protocols have separate checkpoints.
        absent = self.missing(mode["id"])
        if absent:
            job["error"] = "; ".join(absent)
            return

        run = spec.get("run") or {}
        count = max(1, int(run.get("numDesigns") or 1))
        search = str(run.get("search") or "single-pass").strip().lower()
        task = f"proteincad_{str(job.get('id') or 'job')}"
        ckpts = proteina_ckpt_dir(mode["models"][0], self.ckpts)
        work = Path(tempfile.mkdtemp(prefix="proteina-", dir=str(self.work) if self.work else None))
        try:
            # The target, written where the config will point at it.
            target_pdb = work / "target.pdb"
            target_pdb.write_text((spec.get("target") or {}).get("pdb") or "")

            # A copy of upstream's config tree with one file replaced. See
            # PROTEINA_CONFIGS: the CLI makes the directory of the file it is
            # handed into Hydra's config path, so this is what puts this job's
            # target in front of the repo's dictionary of example targets
            # without writing to the checkout -- which is read-only here.
            configs = work / PROTEINA_CONFIGS
            shutil.copytree(Path(PROTEINA_HOME) / PROTEINA_CONFIGS, configs)
            targets = configs / PROTEINA_TARGETS
            targets.parent.mkdir(parents=True, exist_ok=True)
            # JSON, which is YAML: every value here came from a spec rather than
            # from a person, and json.dumps is the one quoting rule in this file
            # that cannot be got wrong by a chain id called `y` or a path with a
            # colon in it.
            targets.write_text(json.dumps(proteina_target_dict(spec, task, target_pdb)))

            job["stage"] = f"generating {count} binder(s) with Proteina-Complexa"

            # The console script beside the interpreter, not `python -m`: the
            # package is `proteinfoundation` and `complexa` is its entry point,
            # so there is no module of that name to run.
            argv = [
                str(Path(self.python).parent / "complexa"), PROTEINA_STEP,
                str(configs / PROTEINA_PIPELINE[mode["id"]]),
                # Straight to stdout instead of a log file we would then have to
                # find in order to report why a run failed.
                "--verbose",
                f"++run_name={task}",
                f"++generation.task_name={task}",
                f"++ckpt_path={ckpts}",
                f"++ckpt_name={mode['checkpoint']}",
                f"++autoencoder_ckpt_path={ckpts / mode['autoencoder']}",
                f"++generation.search.algorithm={search}",
                f"++generation.dataloader.dataset.nres.nsamples={count}",
                # Upstream's 16 was chosen on an 80 GB A100. The cards here are
                # 24 GB, and this is the first thing to lower when a run dies
                # with CUDA out of memory -- so it is a setting rather than a
                # number buried in their config.
                f"++generation.dataloader.batch_size={int(run.get('batchSize') or 16)}",
                f"++seed={int(run.get('seed') or 0)}",
                f"++hydra.run.dir={work / 'hydra'}",
                "++gen_njobs=1", "++eval_njobs=1",
            ]
            # The reward model, switched off -- which is not a tuning choice,
            # it is the difference between a run and an ImportError.
            #
            # `Proteina.predict_step` builds the reward unconditionally: the
            # `if` in front of it asks whether one has been built yet, not
            # whether the search needs one. So a single pass instantiates
            # whatever `generation.reward_model` names, which for the binder
            # protocol is AF2RewardModel -- a module whose first lines are
            # `import jax` and `from colabdesign import mk_afdesign_model`,
            # neither of which `build_uv_env.sh --minimal` installs. For the
            # ligand protocol it is RF3RewardRunner and an executable nothing
            # here ships. Either way the run dies in hydra.utils.instantiate
            # before the first sample, naming a dependency rather than a
            # decision. (Upstream's motif config already sets this to null for
            # exactly this reason; the other two do not.)
            #
            # Keyed on the search's own `needs` rather than written flat, so it
            # stays true to one fact: a search this deployment can run is one
            # that needs no reward. Publish AF2 parameters, drop the `needs`,
            # and the reward comes back without anything here being remembered.
            # Nulled rather than left out, because `predict_step` skips scoring
            # on None and the sample writer treats rewards as optional, so what
            # comes out is structures with no reward column rather than a
            # column of zeros that would read as scores.
            if not (PROTEINA_SEARCH_BY_ID.get(search) or {}).get("needs"):
                argv.append("++generation.reward_model=null")
            job["log"] = " ".join(argv)
            # cwd is this job's directory, not the checkout. The step writes its
            # structures to `./inference/...` and its logs to `./logs/`, both
            # relative to wherever it was started -- and the checkout is on a
            # read-only mount, so starting it there fails on its own output.
            done = subprocess.run(
                argv, capture_output=True, text=True, cwd=str(work),
                # The architecture this protocol's checkpoint wants, set
                # before the process starts because upstream reads it at
                # import time. See `arch` on PROTEINA_MODES.
                env=proteina_environment(
                    {"USE_V2_COMPLEXA_ARCH": "True"} if mode.get("arch") == 2
                    else {"USE_V2_COMPLEXA_ARCH": "False"}))

            # Globbed rather than read from a known path. The step puts its
            # output under `inference/<config>_<task>_<run>/` with a directory
            # per sample, and that layout is upstream's business; a path built
            # here is a thing that breaks on their next release for no reason a
            # reader could guess. The target is excluded by name -- it is in
            # this directory too, and returning it as a design would be
            # returning the input as the answer.
            made = sorted(path for path in work.rglob("*.pdb")
                          if path != target_pdb and configs not in path.parents)
            if not made:
                tail = (done.stderr or done.stdout or "").strip().splitlines()[-6:]
                job["error"] = ("Proteina-Complexa produced no structures"
                                + (": " + " / ".join(tail) if tail else ""))
                return
            for index, path in enumerate(made[:count]):
                pdb = path.read_text()
                metrics = {"residues": len({line[22:27] for line in atom_lines(pdb)}),
                           "engine": "proteina", "mode": mode["id"],
                           "search": search}
                job["designs"].append({
                    "name": f"complexa_{index + 1:02d}", "pdb": pdb, "metrics": metrics,
                })
                job["progress"] = len(job["designs"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


# -------------------------------------------- everything PLACER can be asked
#
# Two protocols, and the difference between them is which question is being
# asked rather than which weights answer. There is one checkpoint.
#
#   `pocket`  no ligand is predicted. You name a residue and the side chains
#             around it are rebuilt, repeatedly. This is the one that works on
#             a de novo design straight out of stage two, because a design has
#             no ligand in it yet.
#
#   `ligand`  a ligand already in the file is taken out, put back and scored.
#             The pose is the answer. Upstream are explicit that this is the
#             only way in: there is no SMILES input and no docking of a
#             molecule that is not already in the coordinates -- see
#             `PLACER_NO_SMILES` for the refusal that says so.
#
# `site` says what has to be named for the protocol to have somewhere to look,
# and is read by validate_placer_spec -- the same arrangement as `target` and
# `hotspots` on the other engines' tables, so the panel, the agent and the
# worker refuse the same jobs for the same reason.
PLACER_MODES = (
    {"id": "pocket", "label": "Side chains at a site",
     "help": "Rebuild the side chains around a residue you name, fifty times "
             "over, and report how much they agree. A designed pocket whose "
             "rotamers come back fifty different ways is not a pocket -- this "
             "is the number that says so, and it needs no ligand, so it works "
             "on a backbone that has just been given a sequence.",
     "site": "residue", "ligand": "none",
     "answers": "whether the side chains at a site are determined",
     "defaults": {"samples": PLACER_SAMPLES, "rerank": "prmsd"}},
    {"id": "ligand", "label": "A ligand's pose",
     "help": "Take a ligand that is already in the structure, put it back and "
             "score where it lands. The spread over the ensemble says whether "
             "the pose is determined by the pocket or merely drawn in it. "
             "Everything else in the file is held where it is.",
     "site": "ligand", "ligand": "required",
     "answers": "whether a ligand's pose is determined",
     "defaults": {"samples": 100, "rerank": "prmsd"}},
)

PLACER_MODES_BY_ID = {mode["id"]: mode for mode in PLACER_MODES}
PLACER_DEFAULT_MODE = PLACER_MODES[0]["id"]

# The sentence this says is the single most likely thing anybody asks of this
# model that it cannot do, so it is a named constant that the agent tool, the
# API and the panel all quote rather than three paraphrases of upstream's FAQ.
PLACER_NO_SMILES = (
    "PLACER cannot dock a molecule that is not already in the coordinates: "
    "there is no SMILES input and no way to hand it a separate ligand file to "
    "place. The ligand has to be in the structure first, at roughly the right "
    "position -- then this says whether that position is right. For a pocket "
    "with nothing in it yet, use the `pocket` protocol, which scores the side "
    "chains instead and needs no ligand at all.")

PLACER_GROUPS = (
    {"id": "site", "label": "Site",
     "help": "Where to look. Everything beyond about 600 atoms of this point "
             "is not in the calculation at all -- which is why this is fast, "
             "and why it has to be said."},
    {"id": "sampling", "label": "Sampling",
     "help": "How many models make the ensemble, and which score ranks them. "
             "The ensemble's spread is the measurement, so this is not a "
             "quality dial -- it is how many times the question is asked."},
)


def _placer_option(key, type="float", group="sampling", label=None, help="", **extra):
    """One PLACER setting, in the shape the panel's control builder reads --
    the same shape ESM3's and Proteina's use, so these draw with that code."""
    return {"key": key, "type": type, "group": group,
            "label": label or key, "help": help, **extra}


# Only what `PlacerGenerator.generate` actually passes through, for the reason
# given beside PROTEINA_OPTIONS: a dial that moves nothing reads as a setting
# that did not work.
PLACER_OPTIONS = (
    _placer_option("samples", "int", "sampling", "models",
                   "How many models to generate. Upstream's guidance: 50 is "
                   "enough to judge side chains, 50-100 for a ligand pose, and "
                   "more than 200 only when nothing is coming back confident. "
                   "A model is a second or two on a GPU, about a minute on a "
                   "CPU.",
                   min=1, max=PLACER_SAMPLES_MAX, default=PLACER_SAMPLES,
                   common=True),
    _placer_option("keep", "int", "sampling", "keep",
                   "How many of the ranked models come back as structures to "
                   "look at. The statistics are computed over the whole "
                   "ensemble whatever this is; this only decides how many sets "
                   "of coordinates are worth carrying back.",
                   min=1, max=32, default=PLACER_KEEP),
    _placer_option("rerank", "choice", "sampling", "rank by",
                   "Which score orders the models. `prmsd` is the model's own "
                   "predicted deviation and is what upstream recommend for "
                   "pose work; the two plddt variants come from the network's "
                   "1D and 2D tracks respectively.",
                   choices=list(PLACER_RERANK), default="prmsd"),
    _placer_option("excludeSolvent", "bool", "site", "drop solvent",
                   "Leave out the waters, ions and crystallisation additives "
                   "-- upstream's list, taken from the AlphaFold3 supplement. "
                   "Worth it on a structure straight from the databank, where "
                   "a sulfate ion sitting in the pocket is an artefact of how "
                   "the crystal was grown rather than part of the site.",
                   default=False),
    _placer_option("fixedLigandNoise", "float", "site", "fixed noise",
                   "How much the ligands being held fixed are jittered before "
                   "the prediction. Left to the model's own backbone sigma "
                   "when empty, which is what upstream do.",
                   min=0.0, max=5.0),
)


def placer_mode_spec(name) -> dict:
    return PLACER_MODES_BY_ID.get(str(name or PLACER_DEFAULT_MODE),
                                  PLACER_MODES_BY_ID[PLACER_DEFAULT_MODE])


def placer_describe_options(models_dir=None) -> dict:
    """The PLACER catalogue, as the browser and the agent get it.

    `models_dir` is accepted and ignored, so this can be called beside the
    other three engines' describers without the caller knowing that this one
    has no checkpoint to choose.
    """
    return {
        "modes": [_plain(mode) for mode in PLACER_MODES],
        "groups": [dict(group) for group in PLACER_GROUPS],
        "options": [_plain(option) for option in PLACER_OPTIONS],
        "rerank": list(PLACER_RERANK),
        # What stage two uses when it scores each design it makes, so that the
        # panel and the agent quote this number instead of each picking one.
        "inline": {"samples": PLACER_INLINE_SAMPLES, "max": PLACER_SAMPLES_MAX},
        "licence": PLACER_LICENCE,
        "commit": PLACER_COMMIT,
        # The three numbers everything downstream judges an ensemble by, in one
        # place, so the panel's verdict and the agent's reading cannot differ.
        "thresholds": {"good_prmsd": PLACER_GOOD_PRMSD,
                       "fair_prmsd": PLACER_FAIR_PRMSD,
                       "good_plddt": PLACER_GOOD_PLDDT},
        "no_smiles": PLACER_NO_SMILES,
        # Unlike every other model here. Said in the catalogue because it
        # changes what a user with no GPU can do, which is the first thing
        # somebody reading this list wants to know.
        "needs_gpu": "",
        "runs_on_cpu": True,
    }


# The two spellings PLACER accepts, as upstream's own parser reads them -- and
# they are deliberately not in the same order as each other. `target_res` is
# split chain-number-name; a ligand is split chain-name-number. Both are
# compiled once here so the browser's builder, the agent tool and the worker
# all reject the same strings.
PLACER_RESIDUE_SHAPE = re.compile(r"[A-Za-z0-9]-\d+(-[A-Za-z][A-Za-z0-9]{0,2})?")
PLACER_LIGAND_SHAPE = re.compile(r"[A-Za-z0-9]{1,3}"
                          r"|[A-Za-z0-9]-\d+"
                          r"|[A-Za-z0-9]-[A-Za-z0-9]{1,3}-\d+")


def placer_site_problems(site: dict, mode: dict) -> list:
    """Why this site is not somewhere PLACER can look.

    Separated from validate_placer_spec so that the browser's spec builder, the
    agent tool and the worker all get the same answers from the same code --
    and so the worker can ask again on the far side of a queue, where the spec
    arrives from a caller this process never saw.
    """
    found = []
    residue = str(site.get("targetRes") or "").strip()
    predict = [str(name).strip() for name in (site.get("predictLigand") or [])
               if str(name).strip()]

    if mode["site"] == "residue" and not residue:
        found.append("say which residue to look at, as `chain-number` -- "
                     "`A-149`. PLACER crops to about 600 atoms around a point, "
                     "so without one there is nowhere to start.")
    if mode["ligand"] == "required" and not predict:
        found.append("say which ligand to place, as `name` or `chain-name-number` "
                     "-- `HEM` or `B-HEM-500`. It has to be a residue that is "
                     "already in the structure.")
    if mode["ligand"] == "none" and predict:
        found.append(f"the {mode['id']} protocol does not place a ligand, so "
                     f"`predictLigand` has nothing to do here. Use the `ligand` "
                     f"protocol to score a pose.")

    # `A149`, `149` and `A/149` are all things a person or a model reasonably
    # writes, and none of them is what PLACER reads. The shape is checked here
    # rather than discovered as an IndexError inside upstream's parser.
    #
    # Note that the two formats below are not the same order, and that is
    # upstream's, not a typo here: a residue is chain-number-name and a ligand
    # is chain-name-number. See `evaluate_pred_fix_ligand_input` and the
    # `target_res` branch in run_PLACER.py, which is where these are parsed.
    if residue and not PLACER_RESIDUE_SHAPE.fullmatch(residue):
        found.append(f"`{residue}` is not a residue PLACER can read. It wants "
                     f"`chain-number`, or `chain-number-name`, with the "
                     f"hyphens: `A-149` or `A-149-SER`.")
    for name in predict:
        if not PLACER_LIGAND_SHAPE.fullmatch(name):
            found.append(f"`{name}` is not a ligand PLACER can read. It wants "
                         f"the three-letter name -- `HEM` -- or "
                         f"`chain-number` -- `B-500` -- or `chain-name-number` "
                         f"-- `B-HEM-500`.")
    return found


def placer_option_problems(run: dict) -> list:
    """The numbers, checked once, here, for every caller.

    What is given is checked, not what it resolves to. The house idiom in this
    file is `int(x or default)`, which quietly turns a zero into the default --
    harmless for a count nobody writes as zero, and wrong here, because
    "generate 0 models" is a thing an agent writes when it has miscounted and
    silently getting fifty is worse than being told. So an absent value is the
    default and a present one has to make sense.
    """
    found = []
    # `keep` shares the sample ceiling rather than having an invented one of
    # its own: it can never be more than the number of models generated, so
    # anything above that bound is already impossible.
    for key, low, high in (("samples", 1, PLACER_SAMPLES_MAX),
                           ("keep", 1, PLACER_SAMPLES_MAX)):
        given = run.get(key)
        if given is None or given == "":
            continue
        try:
            value = int(given)
        except (TypeError, ValueError):
            found.append(f"{key} must be a whole number; {given!r} is not")
            continue
        if not low <= value <= high:
            found.append(f"{key} must be between {low} and {high}; {value} is not")
    rerank = str(run.get("rerank") or "prmsd")
    if rerank not in PLACER_RERANK:
        found.append(f"rerank must be one of {', '.join(PLACER_RERANK)}; "
                     f"`{rerank}` is not")
    return found


def placer_verdict(ensemble: dict) -> dict:
    """Is this a site, in one sentence and one flag.

    The judgement lives here because three places need it -- the panel's
    verdict line, the agent's reply and the job's own metrics -- and upstream's
    thresholds are a sentence in a FAQ rather than something to re-derive. A
    second opinion about what prmsd 2.1 means is how two halves of one app
    disagree about whether a design worked.
    """
    best = ensemble.get("prmsd_best")
    plddt = ensemble.get("plddt_best")
    if best is None:
        return {"good": False, "reading": "no model came back with a score"}
    moved = ensemble.get("pose_rmsd")
    if ensemble.get("ligand_atoms") == 1:
        # Upstream nudge a lone atom rather than taking it out and putting it back
        # ("corrupted to some degree with small noise"), so it comes back confident
        # wherever it lands: prmsd 0.2 on a calcium 1.6 to 2.5 A from where it
        # started, four models of four. A tick beside that would be a tick for
        # nothing.
        return {"good": False,
                "reading": "not judged — this ligand is one atom, which PLACER nudges "
                           f"rather than places, so prmsd {best:.2f} A is not evidence"
                           + (f". The best model has it {moved:.2f} A from where it "
                              "was drawn" if moved is not None else "")
                           + ". Score the side chains around it instead"}
    if best <= PLACER_GOOD_PRMSD and moved is not None and moved > PLACER_GOOD_PRMSD:
        return {"good": False,
                "reading": f"determined, and somewhere else — best prmsd {best:.2f} A, "
                           f"{moved:.2f} A from the pose that was drawn"}
    if best <= PLACER_GOOD_PRMSD:
        return {"good": True,
                "reading": f"determined — best prmsd {best:.2f} A, under "
                           f"{PLACER_GOOD_PRMSD:g}"}
    if best <= PLACER_FAIR_PRMSD and (plddt or 0) >= PLACER_GOOD_PLDDT:
        return {"good": True,
                "reading": f"acceptable — best prmsd {best:.2f} A with plddt "
                           f"{plddt:.2f}, which upstream call usable when that "
                           f"is as good as it gets"}
    return {"good": False,
            "reading": f"not determined — best prmsd {best:.2f} A"
                       + (f" at plddt {plddt:.2f}" if plddt is not None else "")
                       + (f". Above {PLACER_FAIR_PRMSD:g} A the model is saying "
                          f"it does not know where these atoms go."
                          if best > PLACER_FAIR_PRMSD else
                          f". Between {PLACER_GOOD_PRMSD:g} and {PLACER_FAIR_PRMSD:g} A "
                          f"it wants a plddt of {PLACER_GOOD_PLDDT:g}.")}


# ---------------------------------------------------- stage three: the site
#
# Asked of the interpreter that will run PLACER, and asked before a job is
# accepted. Five things can be wrong -- no interpreter, no torch, no dgl, no
# openbabel, no checkout -- and each has a different fix, so each is named
# separately rather than collapsed into "PLACER is not installed".
PLACER_PROBE = r'''
import json, os, sys
out = {"python": ".".join(str(v) for v in sys.version_info[:3])}


def chain(error):
    links, seen = [], error
    while seen is not None and len(links) < 5:
        links.append("%s: %s" % (type(seen).__name__, seen))
        seen = seen.__cause__ or seen.__context__
    return " <- ".join(links)


try:
    import torch
    out["torch"] = torch.__version__
    out["cuda"] = bool(torch.cuda.is_available())
    if out["cuda"]:
        out["gpu"] = torch.cuda.get_device_name(0)
    elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        # PLACER picks this itself, and it is the difference between a minute a
        # model and two seconds a model on a laptop -- so it is reported as a
        # device rather than left to read as "no GPU".
        out["gpu"], out["mps"] = "Apple GPU (mps)", True
except BaseException as error:
    out["problem"] = "torch is not importable (%s)" % chain(error)
else:
    for module, label in (("dgl", "dgl"), ("openbabel", "openbabel"),
                          ("e3nn", "e3nn"), ("se3_transformer", "SE3Transformer")):
        try:
            __import__(module)
        except BaseException as error:
            out["problem"] = "%s is not importable (%s)" % (label, chain(error))
            break
    else:
        try:
            import dgl
            out["dgl"] = dgl.__version__
        except BaseException:
            pass
        home = sys.argv[1] if len(sys.argv) > 1 else ""
        if home:
            sys.path.insert(0, home)
        # Importing openbabel proves nothing about its file formats: they are
        # plugins loaded on first use, and they need three X libraries its wheel
        # does not carry. Without them every read comes back empty, silently.
        from openbabel import openbabel as ob
        missing = [f for f in ("sdf", "pdb") if not ob.OBConversion().SetInFormat(f)]
        if missing:
            out["problem"] = ("openbabel cannot load its %s format. Its plugins need "
                              "libX11, libXext and libXrender: apt-get install -y "
                              "libx11-6 libxext6 libxrender1" % " and ".join(missing))
        try:
            import PLACER
            out["placer"] = "ok"
            out["weights"] = sys.argv[2] if len(sys.argv) > 2 else ""
        except BaseException as error:
            out["problem"] = "PLACER is not importable from %r (%s)" % (home, chain(error))
print("PLACER " + json.dumps(out))
'''


# One process for the whole ensemble: loading the network is most of the cost
# of a short run, so a subprocess per model would pay for it over and over.
#
# Sampled in batches rather than in one call, which is the only reason this is
# not four lines. `PLACER.run(input, n)` is a single blocking call with no
# callback, so a run asked for a hundred models would be a progress bar that
# sits still for three minutes and a cancel that does nothing. Between batches
# there is somewhere to report from and somewhere to stop. The network stays
# loaded across them -- what is repeated is parsing the input, which is
# milliseconds.
PLACER_SCRIPT = r'''
import json, os, sys

request = json.loads(open(sys.argv[1]).read())
sys.path.insert(0, request["home"])

import PLACER
from openbabel import openbabel

# PLACER builds every residue it reads through openbabel, and openbabel with no
# file formats returns an empty molecule and says nothing: what surfaces is
# `KeyError: 'N'` from a parser that was handed an alanine with no atoms in it.
for wanted in ("sdf", "pdb"):
    if not openbabel.OBConversion().SetInFormat(wanted):
        sys.exit("openbabel has no %s format, so PLACER cannot read a structure. "
                 "Its plugins need libX11, libXext and libXrender" % wanted)

# Before the weights are loaded, because loading them is the slow part and a
# bad site is an immediate answer.
placer = PLACER.PLACER(weights_path=request.get("weights") or None)
placer.verbose(True)

unknown = sorted({line[17:20].strip() for line in request["pdb"].splitlines()
                  if line.startswith("ATOM") and line[17:20].strip() not in placer.mols()})
if unknown:
    sys.exit("PLACER has no template for %s, and it is part of a protein chain here"
             % ", ".join(unknown))

site = request.get("site") or {}


def residue(text):
    """`A-149` or `A-149-SER` -> the tuple upstream's parser builds."""
    parts = str(text).split("-")
    if len(parts) == 2:
        return (parts[0], int(parts[1]))
    return (parts[0], int(parts[1]), parts[2])


def ligand(text):
    """`HEM`, `B-500` or `B-HEM-500`. Note the order: for a ligand the name
    comes before the number, which is the other way round from a residue."""
    parts = str(text).split("-")
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return (parts[0], int(parts[1]))
    return (parts[0], parts[1], int(parts[2]))


def build():
    """A fresh input object per batch.

    Per batch rather than once, because `PLACER.run` mutates what it is given
    -- it rewrites `corruption_centers` and `crop_centers` in place when the
    input is a CIF, and `copy()` exists upstream for exactly this reason. One
    shared object across ten batches is a slow drift nobody would see in the
    output.
    """
    pl = PLACER.PLACERinput()
    pl.pdb(request["pdb"])
    pl.name(request.get("name") or "structure")
    if site.get("excludeSolvent"):
        pl.skip_ligands(PLACER.utils.get_common_ligands())
    if site.get("skipLigands"):
        pl.skip_ligands(list(site["skipLigands"]))
    if site.get("ligandFiles"):
        pl.ligand_reference(dict(site["ligandFiles"]))
    if site.get("ignoreLigandHydrogens"):
        pl.ignore_ligand_hydrogens(True)
    if site.get("excludeLigand"):
        pl.exclude_sm(True)
    if site.get("fixedLigandNoise") is not None:
        pl.fixed_ligand_noise(float(site["fixedLigandNoise"]))
    if site.get("fixedLigand"):
        pl.fixed_ligand([ligand(name) for name in site["fixedLigand"]])
    if site.get("predictLigand"):
        pl.predict_ligand([ligand(name) for name in site["predictLigand"]])
    if site.get("predictMulti"):
        pl.predict_multi(True)
    if site.get("targetRes"):
        pl.target_res(residue(site["targetRes"]))
    if site.get("cropCenters"):
        pl.crop_centers([tuple(point) if isinstance(point, (list, tuple)) else point
                         for point in site["cropCenters"]])
    if site.get("mutate"):
        # {"A-128": "TRP"} -> {("A", 128): "TRP"}. Upstream key the dict by
        # (chain, number) with the number an int, and a string there is a
        # mutation that silently does not happen.
        pl.mutate({(residue(where)[0], residue(where)[1]): str(what)
                   for where, what in dict(site["mutate"]).items()})
    if site.get("customResidues"):
        pl.add_custom_residues(dict(site["customResidues"]))
    return pl


wanted = int(request["samples"])
batch = max(1, int(request.get("batch") or 10))
# Only the fields that are numbers or strings. `item` holds tensors and
# `center` holds parsed atom objects, neither of which is JSON and neither of
# which anything on the other side of this pipe would read.
scores = ("fape", "lddt", "rmsd", "kabsch", "prmsd", "plddt", "plddt_pde")

models = []
while len(models) < wanted:
    now = min(batch, wanted - len(models))
    for output in placer.run(build(), now).values():
        record = {"model": output.get("model") or ""}
        for key in scores:
            value = output.get(key)
            if value is None:
                continue
            try:
                record[key] = float(value)
            except (TypeError, ValueError):
                continue
        models.append(record)
    # The line the worker counts. Printed after every batch, so a hundred-model
    # run reports ten times rather than once at the end.
    print("STAGE sampled %d of %d" % (len(models), wanted), flush=True)

open(request["out"], "w").write(json.dumps({"models": models}))
print("STAGE done", flush=True)
'''

# Distinctive on purpose: it is what a stray run is found by, the same way
# FOLD_SCRIPT_NAME is.
PLACER_SCRIPT_NAME = "proteincad_placer_run.py"


# ----------------------------------------------- what PLACER's PDB reader takes
#
# Upstream read a PDB file in a few hundred lines that assume the file is already
# the shape they want, and an ordinary one is not. Each of these was met by
# running it, and each is a whole job lost to a traceback that names a dictionary:
#
#   a ligand on a protein's chain      an AssertionError, and that is how nearly
#                                      every PDB entry with a ligand is written
#   an insertion code, an altloc       two residues read as one, the last atom of
#                                      each name winning
#   a chain in two pieces              the second piece replaces the first
#   a blank occupancy                  ValueError from float('')
#   DNA, RNA, or a cap, as ATOM        KeyError 'N', because every ATOM record is
#                                      taken for an amino acid
#   `B-500`                            read as (name, number), matches nothing,
#                                      and every ligand is then held fixed
#
# So the file is put into that shape here, and the answer is put back into the
# caller's numbering afterwards.

PLACER_AMINO = frozenset(
    "ALA ARG ASN ASP CYS GLN GLU GLY HIS ILE LEU LYS MET PHE PRO SER THR TRP TYR "
    "VAL".split())

# A protonation state is not a residue upstream have a template for.
PLACER_SYNONYMS = {
    "HID": "HIS", "HIE": "HIS", "HIP": "HIS", "HSD": "HIS", "HSE": "HIS",
    "HSP": "HIS", "CYX": "CYS", "CYM": "CYS", "ASH": "ASP", "GLH": "GLU",
    "LYN": "LYS",
}
PLACER_NUCLEIC = frozenset("A C G U I DA DC DG DT DU DI".split())
PLACER_WATER = frozenset(("HOH", "DOD", "WAT", "SOL", "TIP", "TP3", "H2O"))
PLACER_CHAINS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"

# PLACER looks at about 600 atoms, which is a ball of some 15 A. Whole residues
# further than this from the site cannot be in it, and reading an assembly of
# fifty thousand of them before every batch is most of the run.
PLACER_REACH = 35.0
PLACER_WHOLE = 6000

# DNA or RNA this near is part of the site, and leaving it out would be a
# number about a different structure.
PLACER_NEAR = 12.0


def placer_residues(pdb_text: str) -> dict:
    """{(chain, number, name): {"atoms": {atom name: line}, "het": bool}}, waters left out.

    One copy of each atom -- the first model of an ensemble, the first altloc --
    which is the structure PLACER is shown, and so the one a question about "how
    many atoms is this ligand" has to be asked of. Counting lines instead calls
    a lone ion with two conformers a two-atom ligand.
    """
    residues: dict = {}
    for line in atom_lines(pdb_text):
        name = line[17:20].strip().upper()
        if not name or name in PLACER_WATER:
            continue
        chain, seq = residue_key(line)
        entry = residues.setdefault((chain, seq, name), {"atoms": {}, "het": True})
        entry["het"] = entry["het"] and line.startswith("HETATM")
        entry["atoms"].setdefault(line[12:16].strip(), line.ljust(80))
    return residues


# How near a nitrogen, oxygen or sulfur has to be to count as holding a metal.
# The reach `metal_site` uses for a first shell, so the residues named here are
# the ones that tool would count.
PLACER_COORDINATION = 3.2


def placer_lone_atom(residues: dict, lone: list) -> str:
    """Why a single atom cannot be the thing PLACER predicts, and what to ask instead.

    Upstream nudge a one-atom ligand rather than taking it out and putting it
    back, so the answer is a prmsd of about 0.2 wherever the atom happens to
    be. The reading downstream already says "not judged" -- but a job that has
    cost a machine and a pull of a 22 GB image to produce a number nobody may
    use is the wrong place to say it, so it is refused where the spec is made.

    It also names the residues to ask about, because "score a coordinating
    residue" is a sentence a model cannot act on without first working out which
    ones those are: the polymer residues with a nitrogen, oxygen or sulfur
    within reach of the atom, nearest first, six at most -- a first shell.
    """
    first = lone[0]

    def label_of(key) -> str:
        return f"{key[0]}-{key[2]}-{key[1]}"

    shown = ", ".join(label_of(key) for key in lone[:4])
    point = coordinates(next(iter(residues[first]["atoms"].values())))

    found = []
    for (chain, seq, name), entry in residues.items():
        if (chain, seq, name) == first or not seq.isdigit() or not (
                not entry["het"] or name in PLACER_AMINO or name in PLACER_SYNONYMS):
            continue
        for atom, line in entry["atoms"].items():
            element = (line[76:78].strip() or atom.strip()[:1]).upper()
            if element not in ("N", "O", "S"):
                continue
            x, y, z = coordinates(line)
            far = math.sqrt((x - point[0]) ** 2 + (y - point[1]) ** 2 + (z - point[2]) ** 2)
            if far <= PLACER_COORDINATION:
                found.append((far, f"{chain}-{seq}-{name}", atom))
    # One entry per residue, at its nearest donor.
    nearest: dict = {}
    for far, label, atom in sorted(found):
        nearest.setdefault(label, (far, atom))
    ask = [f"`{label}` ({atom}, {far:.1f} A)"
           for label, (far, atom) in sorted(nearest.items(), key=lambda item: item[1])[:6]]

    holds = f"holds {label_of(first)}" if len(lone) > 1 else "holds it"
    # `pocket` leaves ligands out of what it reads, so it cannot judge the atom
    # either -- what it says is whether the residues around the site are
    # predicted to sit as the design has them with no metal there to hold them.
    # That is a real question (is the site preorganised) and not the one asked,
    # so the refusal says which one it answers.
    instead = (f"Ask about a residue that {holds} instead: protocol `pocket`, `residue` "
               f"one of {', '.join(ask)}. That leaves the ligand out and asks whether the "
               "residues around the site are predicted to sit as designed with nothing "
               "there to hold them -- preorganisation, which is evidence about the site "
               "and not about the atom."
               if ask else
               f"No nitrogen, oxygen or sulfur of the polymer is within {PLACER_COORDINATION} A "
               f"of {label_of(first)}, which is itself worth knowing before a design is built "
               "around it. A residue near it can still be asked about with protocol `pocket`.")
    return (f"{shown}{' and others' if len(lone) > 4 else ''} "
            f"{'is' if len(lone) == 1 else 'are'} a single atom. PLACER moves a lone "
            "atom a little rather than taking it out and putting it back, so it reports a "
            "prmsd of about 0.2 wherever the atom is: a confident number about nothing. "
            + instead)


def placer_prepare(pdb_text: str, site: dict) -> tuple:
    """The file and site as PLACER's reader wants them.

    Returns (pdb, site, restore, notes): `restore` maps a (chain, number) in the
    prepared file to the caller's (chain, number with its insertion code), and
    `notes` says what was left out. Raises ValueError with a sentence when the
    question cannot be asked of this file.
    """
    site = dict(site or {})
    notes: list = []

    residues = placer_residues(pdb_text)

    def near(one, other, reach):
        limit = reach * reach
        return any((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 <= limit
                   for a in one for b in other)

    points = {key: [coordinates(line) for line in entry["atoms"].values()]
              for key, entry in residues.items()}

    # Which ligands were named, as the residues they are.
    def named(asked) -> list:
        out = []
        for text in asked or []:
            found = ligand_matches(
                [{"chain": chain, "name": name, "seq": seq, "key": (chain, seq, name)}
                 for (chain, seq, name), entry in residues.items() if entry["het"]],
                text)
            if not found:
                raise ValueError(f"this structure has no ligand {text}")
            out += [entry["key"] for entry in found]
        return out

    predict = named(site.get("predictLigand"))
    lone = [key for key in predict if len(residues[key]["atoms"]) == 1]
    if lone:
        raise ValueError(placer_lone_atom(residues, lone))
    if len(predict) > 1 and not site.get("predictMulti"):
        raise ValueError(
            f"{', '.join(site['predictLigand'])} names {len(predict)} ligands here and "
            "PLACER would draw one of them at random for each model, which is an "
            "ensemble about nothing. Say which: "
            + ", ".join(f"{c.strip()}-{n}-{s}" for c, s, n in predict[:6]))
    fixed = named(site.get("fixedLigand"))

    # What is protein. The usual twenty, and anything else that carries a peptide
    # backbone and is joined to one: a selenomethionine is written HETATM and is
    # part of the chain, and a free amino acid in a pocket is neither.
    protein, nucleic, other = {}, [], {}
    ends = [(key, coordinates(entry["atoms"][end])) for key, entry in residues.items()
            for end in ("N", "C") if end in entry["atoms"]]

    def joined(key) -> bool:
        atoms = residues[key]["atoms"]
        if not {"N", "CA", "C"} <= set(atoms):
            return False
        mine = [coordinates(atoms[end]) for end in ("N", "C")]
        return any(near(mine, [point], 1.8) for there, point in ends
                   if there != key and there[0] == key[0])

    for key, entry in residues.items():
        chain, seq, name = key
        usual = name in PLACER_AMINO or name in PLACER_SYNONYMS
        if key in predict or key in fixed:
            other[key] = entry
        elif not entry["het"] and usual:
            protein[key] = entry
        elif name in PLACER_NUCLEIC:
            nucleic.append(key)
        elif (not entry["het"] and {"N", "CA", "C"} <= set(entry["atoms"])) or joined(key):
            protein[key] = entry
        else:
            other[key] = entry

    # Where the question is.
    asked = [part for part in str(site.get("targetRes") or "").strip().split("-") if part]
    target = None
    if asked:
        target = next((key for key in residues
                       if (key[0].strip() or " ") == asked[0] and key[1] == asked[1]
                       and (len(asked) < 3 or key[2] == asked[2].upper())), None)
        if target is None:
            raise ValueError(f"this structure has no residue {site['targetRes']}")
        if target not in protein:
            raise ValueError(
                f"{site['targetRes']} is {target[2]}, which is not part of a protein "
                "chain, so it has no side chain for PLACER to rebuild. Name a protein "
                "residue, or use the `ligand` protocol for a ligand's pose.")
    centre = [point for key in ([target] if target else predict) for point in points[key]]

    if nucleic:
        close = [key for key in nucleic if near(points[key], centre, PLACER_NEAR)]
        if close:
            raise ValueError(
                f"there is DNA or RNA at this site ({close[0][0]}-{close[0][1]} "
                f"{close[0][2]} is within {PLACER_NEAR:.0f} A), and PLACER's PDB reader "
                "takes protein and small molecules only. Scoring it with the nucleic "
                "acid missing would be a number about a different structure.")
        notes.append(f"left out {len(nucleic)} nucleotides, none of them near the site")

    if site.get("excludeLigand") and not predict:
        if other:
            notes.append(f"left out {len(other)} ligands and ions")
        other = {}
    skip = {str(name).strip().upper() for name in site.get("skipLigands") or []}
    if skip:
        other = {key: entry for key, entry in other.items()
                 if key[2] not in skip or key in predict}

    if centre and sum(len(entry["atoms"]) for entry in residues.values()) > PLACER_WHOLE:
        before = len(protein) + len(other)
        protein = {key: e for key, e in protein.items()
                   if near(points[key], centre, PLACER_REACH)}
        other = {key: e for key, e in other.items()
                 if near(points[key], centre, PLACER_REACH)}
        notes.append(f"read {len(protein) + len(other)} of {before} residues, "
                     f"the ones within {PLACER_REACH:.0f} A")
    if not protein and not other:
        raise ValueError("there is nothing in this structure for PLACER to read")

    # Chains. A ligand gets a letter no protein has; a blank chain gets a letter.
    letters = {}
    taken = {key[0] for key in protein}
    spare = iter([c for c in PLACER_CHAINS if c not in {key[0] for key in residues}])

    def letter(chain, kind) -> str:
        if (chain, kind) not in letters:
            keep = chain != " " and (kind == "protein" or chain not in taken)
            try:
                letters[(chain, kind)] = chain if keep else next(spare)
            except StopIteration:
                raise ValueError(
                    "this structure has more chains than a PDB file has letters for, "
                    "once its ligands have chains of their own. Crop it to the site "
                    "first.") from None
        return letters[(chain, kind)]

    # No occupancy anywhere is a file that never had any, not one where nothing
    # was observed -- and upstream read a zero as an atom that is not there.
    def occupancy(line):
        try:
            return float(line[54:60])
        except ValueError:
            return 1.0

    empty = not any(occupancy(line) > 0 for group in (protein, other)
                    for entry in group.values() for line in entry["atoms"].values())

    out, restore, new, serial = [], {}, {}, 0
    for kind, group in (("protein", protein), ("ligand", other)):
        chains: dict = {}
        for key in group:
            chains.setdefault(key[0], []).append(key)
        for chain, keys in chains.items():
            to = letter(chain, kind)
            numbers = [seq for _, seq, _ in keys]
            plain = (len(set(numbers)) == len(numbers)
                     and all(re.fullmatch(r"-?\d+", n) for n in numbers))
            previous, count = None, 0
            for key in keys:
                name = key[2]
                if plain:
                    number = int(key[1])
                else:
                    # Renumbered from 1, keeping a break where there was one:
                    # upstream bond any two residues whose numbers are adjacent.
                    count += 1
                    if (previous is not None and kind == "protein" and not near(
                            [coordinates(previous["C"])] if "C" in previous else [],
                            [coordinates(group[key]["atoms"]["N"])]
                            if "N" in group[key]["atoms"] else [], 2.0)):
                        count += 1
                    number = count
                previous = group[key]["atoms"]
                new[key] = (to, number)
                restore[(to, number)] = (chain, key[1])
                for line in group[key]["atoms"].values():
                    serial += 1
                    shown = PLACER_SYNONYMS.get(name, name) if kind == "protein" else name
                    out.append(
                        ("ATOM  " if kind == "protein" else "HETATM")
                        + f"{serial % 100000:5d} " + line[12:16] + " " + f"{shown:>3s} "
                        + to + f"{number:4d}" + "    " + line[30:54]
                        + f"{1.0 if empty else occupancy(line):6.2f}"
                        + (line[60:66] if line[60:66].strip() else "  0.00")
                        + line[66:80])
            if kind == "protein":
                out.append("TER")

    if target:
        site["targetRes"] = f"{new[target][0]}-{new[target][1]}"
    if predict:
        site["predictLigand"] = [f"{new[k][0]}-{k[2]}-{new[k][1]}" for k in predict]
    if fixed:
        site["fixedLigand"] = [f"{new[k][0]}-{k[2]}-{new[k][1]}" for k in fixed if k in new]
    return "\n".join(out) + "\nEND\n", site, restore, notes


def placer_restore(text: str, restore: dict) -> str:
    """A model back in the numbering it was asked about."""
    out = []
    for line in text.splitlines():
        if line.startswith(("ATOM", "HETATM")):
            try:
                found = restore.get((line[21], int(line[22:26])))
            except ValueError:
                found = None
            if found:
                chain, seq = found
                digits = seq.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
                line = (line[:21] + chain + f"{digits:>4s}"
                        + f"{seq[len(digits):] or ' ':1s}" + line[27:])
        out.append(line)
    return "\n".join(out) + "\n"


class PlacerGenerator(Generator):
    """Stage three: is the site a site?

    Given a structure and a place in it, this runs PLACER over that
    neighbourhood many times and reports what the ensemble did. It is the only
    stage here that takes no target, no contig and no length -- the input is
    coordinates and a residue -- which is what lets it be offered on anything
    on screen rather than only on something this app designed.

    It is also the only stage that does not need a GPU. PLACER chooses cuda,
    mps or cpu by itself, and a model is seconds on a card against about a
    minute on eight CPU cores; `problems()` below reports a missing card as a
    note about speed rather than as a reason to refuse, which is the opposite
    of what the folding check does and is right for both of them.
    """

    name = "placer"

    def __init__(self, python: str = "", home: str = "", weights: str = ""):
        self.python = str(python or PLACER_PYTHON)
        self.home = str(home or PLACER_HOME)
        # Empty means the one in the checkout, which is where it always is.
        # Named separately anyway so a deployment can point at a different
        # checkpoint without a second checkout.
        self.weights = str(weights or "")
        self.found: dict = {}
        self._problems: list | None = None

    def weights_path(self) -> Path:
        return Path(self.weights) if self.weights else Path(self.home) / PLACER_WEIGHTS

    def problems(self) -> list:
        """Cached like EsmFolder's, and for the same reason: the probe imports
        torch and costs seconds, and the answer cannot change without an
        install."""
        if self._problems is None:
            self._problems = self._check()
        return self._problems

    def _check(self) -> list:
        if not Path(self.python).exists():
            return [f"no PLACER interpreter at {self.python}. Build one with "
                    f"`python3 colab_worker.py setup --only placer`; it is its own "
                    f"environment because PLACER asks for torch {PLACER_TORCH} on "
                    f"{PLACER_CUDA} and this one is pinned to what DGL built against."]
        if not (Path(self.home) / PLACER_MARKER).is_file():
            return [f"no PLACER checkout at {self.home} ({PLACER_MARKER} is not there). "
                    f"Fetch it with `python3 colab_worker.py setup --only placer`."]
        weights = self.weights_path()
        if not weights.is_file():
            # Distinctive, because for every other model here missing weights
            # mean a download that has not happened. PLACER's are checked into
            # the repository, so this is a checkout that did not complete --
            # a different fault with a different fix.
            return [f"{weights} is not there. Unlike the other models, PLACER's "
                    f"weights are part of its repository rather than a separate "
                    f"download -- so this is an incomplete checkout, not a missing "
                    f"publish. Re-run `setup --only placer`."]

        try:
            done = subprocess.run(
                [self.python, "-c", PLACER_PROBE, self.home, str(weights)],
                capture_output=True, text=True, timeout=600,
                env=placer_environment())
        except Exception as error:
            return [f"could not check PLACER: {error}"]

        for line in reversed((done.stdout or "").splitlines()):
            if line.startswith("PLACER "):
                self.found = json.loads(line[7:])
                break
        else:
            tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-3:]
            return [f"{self.python} could not be asked about PLACER: "
                    + " / ".join(tail)]

        if self.found.get("problem"):
            return [self.found["problem"][:500]
                    + " — run: python3 colab_worker.py setup --only placer"]
        return []

    def diagnose(self) -> dict:
        problems = self.problems()
        report = {
            "placer": self.home,
            "commit": PLACER_COMMIT,
            "weights": [],
            "versions": dict(self.found),
            "problems": problems,
        }
        for key in ("python", "torch", "cuda", "gpu", "dgl"):
            if self.found.get(key) is not None:
                report[key] = self.found[key]
        if not problems:
            report["weights"] = [self.weights_path().name]
            if not self.found.get("cuda") and not self.found.get("mps"):
                # A note, not a problem: this is the one model here that is
                # genuinely usable without a card, and listing it under
                # `problems` would have the panel grey out a button that works.
                report["slow"] = ("no GPU — PLACER runs on a CPU at roughly a "
                                  "minute a model instead of a second or two, so "
                                  "keep the sample count low")
        return report

    def generate(self, spec, job):
        problems = self.problems()
        if problems:
            job["error"] = "cannot run PLACER here:\n" + "\n".join("  ! " + p for p in problems)
            return

        subject = spec.get("subject") or {}
        pdb_text = str(subject.get("pdb") or "")
        if not any(True for _ in atom_lines(pdb_text)):
            job["error"] = "the structure to score has no atoms in it"
            return

        mode = placer_mode_spec(spec.get("mode"))
        site = dict(spec.get("site") or {})
        wrong = placer_site_problems(site, mode)
        if wrong:
            job["error"] = "; ".join(wrong)
            return

        run = spec.get("run") or {}
        wrong = placer_option_problems(run)
        if wrong:
            job["error"] = "; ".join(wrong)
            return
        samples = int(run.get("samples", PLACER_SAMPLES) or PLACER_SAMPLES)
        # Bounded by `numDesigns` as well as by the samples, because the queue
        # that accepted this job caps numDesigns and says nothing about `keep`
        # -- so a job asking to keep fifty on a queue capped at thirty-two
        # would return fifty results against a total of thirty-two, and the
        # progress bar would run past its own end. The two mean the same thing
        # for this stage; `placer_run` sets them equal and this keeps them so
        # after anything downstream has lowered one.
        asked = int(run.get("numDesigns", 0) or 0)
        keep = max(1, min(int(run.get("keep", PLACER_KEEP) or PLACER_KEEP), samples,
                          asked or samples))
        rerank = str(run.get("rerank") or "prmsd")

        # The apo protocol has to say so, or a structure that happens to carry
        # a ligand would have that ligand predicted as well -- a different
        # question from the one asked, answered under the same name.
        if mode["ligand"] == "none":
            site["excludeLigand"] = True

        work = Path(tempfile.mkdtemp(prefix="proteincad_placer_"))
        try:
            job["stage"] = (f"sampling {samples} models around "
                            + (site.get("targetRes") or
                               ", ".join(site.get("predictLigand") or []) or "the site"))
            models = self.sample(pdb_text, subject.get("name") or "structure",
                                 site, samples, work, job)
            if models is None:
                return

            ranked = rank_placer_models(models, rerank)
            ensemble = placer_ensemble(ranked, rerank)
            ensemble["samples"] = len(ranked)
            ensemble["rerank"] = rerank
            ensemble["mode"] = mode["id"]
            ensemble["site"] = (site.get("targetRes")
                                or ", ".join(site.get("predictLigand") or []) or "")
            ensemble.update(placer_pose(ranked, pdb_text, site))
            verdict = placer_verdict(ensemble)

            for index, model in enumerate(ranked[:keep]):
                if job["cancel"]:
                    return
                metrics = {"source": "placer", "rank": index + 1, **ensemble,
                           "good": verdict["good"], "reading": verdict["reading"]}
                for key in ("prmsd", "plddt", "plddt_pde", "fape", "lddt",
                            "rmsd", "kabsch"):
                    if model.get(key) is not None:
                        metrics[key] = round(float(model[key]), 4)
                job["designs"].append({
                    "name": f"placer_{index + 1:02d}",
                    "pdb": placer_pdb(model.get("model") or ""),
                    "metrics": metrics,
                })
                job["progress"] = len(job["designs"])
            job["stage"] = (f"{len(ranked)} models, {verdict['reading']}")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def sample(self, pdb_text: str, name: str, site: dict, samples: int,
               work: Path, job) -> list | None:
        """Run the ensemble. Returns the models, or None having set job["error"]."""
        request = work / "placer.json"
        script = work / PLACER_SCRIPT_NAME
        out = work / "placer-out.json"
        try:
            pdb_text, site, restore, notes = placer_prepare(pdb_text, site)
        except ValueError as error:
            job["error"] = f"PLACER cannot look there: {error}"
            return None
        for note in notes:
            print(f"    {note}", flush=True)
        request.write_text(json.dumps({
            "home": self.home,
            "weights": str(self.weights_path()),
            "pdb": pdb_text if pdb_text.endswith("\n") else pdb_text + "\n",
            "name": name,
            "site": site,
            "samples": samples,
            "batch": PLACER_BATCH,
            "out": str(out),
        }))
        script.write_text(PLACER_SCRIPT)

        process = subprocess.Popen([self.python, str(script), str(request)],
                                   env=placer_environment(),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1)
        tail: list = []
        for line in process.stdout:
            line = line.rstrip()
            print("    " + line[:200], flush=True)
            tail.append(line[:200])
            del tail[:-40]
            if line.startswith("STAGE "):
                job["stage"] = line[6:]
            if job["cancel"]:
                process.terminate()
                job["error"] = "cancelled"
                return None

        code = process.wait()
        if code == 0 and out.is_file():
            models = json.loads(out.read_text()).get("models") or []
            for model in models:
                model["model"] = placer_restore(model.get("model") or "", restore)
            return models

        spoken = [line for line in tail if line.strip()]
        said = [line for line in spoken if not line.startswith(("STAGE ", "model "))]
        if code in (-9, 137):
            reason = ("PLACER was killed, which means it ran out of system memory. "
                      "A smaller crop -- a site with less around it -- is the way past it")
        elif said:
            reason = said[-1]
        else:
            reason = f"PLACER exited with {code} and said nothing"
        job["error"] = ("PLACER failed: " + reason
                        + ("\n--- last output ---\n" + "\n".join(spoken[-10:])
                           if spoken else ""))
        return None


def infer_site(hotspots, mode: dict, pdb_text: str) -> dict:
    """The site nobody named, when the job already says where it is.

    Two cases, and only two, because a wrong guess costs a GPU minute per
    design and comes back looking like a measurement of the thing that was
    asked about. A hotspot is where the design was aimed, so for the side-chain
    protocol that is the site. One ligand in the structure is the only ligand
    the pose protocol could mean; with two it has to be said which, and the
    empty dict this returns then becomes that refusal, in whichever caller
    asked -- the spec builder, where the message reaches a person, or the
    worker, for a spec that was built somewhere else.
    """
    if mode["site"] == "residue":
        for spot in (hotspots or []):
            spot = str(spot).strip()
            # `A30`, which is what the viewer calls a picked residue. PLACER
            # wants `A-30`; the hyphen is not decoration, its parser splits on
            # it. An insertion code (`A30A`) is not something this converts --
            # it falls through to the refusal, which says what the shape is.
            if len(spot) > 1 and spot[1:].isdigit():
                return {"targetRes": f"{spot[0]}-{spot[1:]}"}
        return {}
    found = ligand_residues(pdb_text)
    return {"predictLigand": [found[0]["id"]]} if len(found) == 1 else {}


def site_name(site: dict) -> str:
    """What was scored, as one short string for a metric or a sentence."""
    return (str(site.get("targetRes") or "").strip()
            or ", ".join(str(name) for name in (site.get("predictLigand") or [])))


def fold_site_summary(designs: list, scoring: dict) -> str:
    """The last line of a fold job that scored sites as well.

    One sentence for both numbers, because they are one result. A job where
    nothing could be scored says so here as well as on each design: the stage
    line is what the job list shows, and "8 sequences" on a job that was asked
    for site numbers reads as a job that worked.
    """
    values = [design["metrics"]["site_prmsd"] for design in designs
              if design.get("metrics", {}).get("site_prmsd") is not None]
    where = site_name(scoring["site"]) or "the site"
    if not values:
        why = next((design["metrics"].get("site_error") for design in designs
                    if design.get("metrics", {}).get("site_error")), "")
        return (f"{len(designs)} sequences; no site could be scored"
                + (f" ({why})" if why else ""))
    return (f"{len(designs)} sequences; best prmsd {min(values):.2f} A at {where} "
            f"({len(values)} of {len(designs)} scored)")


def rank_placer_models(models: list, rerank: str = "prmsd") -> list:
    """Best first, by whichever score was asked for.

    prmsd ascends -- it is a deviation -- and the two plddt variants descend.
    Models with no score at all sort last whichever way round it is, rather
    than at whichever end `None` happens to land.
    """
    ascending = rerank == "prmsd"

    def key(model):
        value = model.get(rerank)
        if value is None:
            return (1, 0.0)
        return (0, float(value) if ascending else -float(value))

    return sorted(models, key=key)


def placer_ensemble(models: list, rerank: str = "prmsd") -> dict:
    """What the whole ensemble says, as the numbers everything downstream reads.

    The spread is the measurement, so this is not decoration on top of the best
    model -- it is the answer. `confident` is the share of the ensemble that
    came back under upstream's trustworthy threshold, which is the figure their
    own guidance is phrased in: "looking at 10% highest confidence predictions
    when ranked by prmsd".
    """
    out: dict = {}
    for key in ("prmsd", "plddt", "plddt_pde"):
        values = sorted(float(m[key]) for m in models if m.get(key) is not None)
        if not values:
            continue
        middle = values[len(values) // 2] if len(values) % 2 else (
            (values[len(values) // 2 - 1] + values[len(values) // 2]) / 2.0)
        # "Best" is the good end, which is the low end for a deviation and the
        # high end for a confidence.
        best = values[0] if key == "prmsd" else values[-1]
        out[f"{key}_best"] = round(best, 3)
        out[f"{key}_median"] = round(middle, 3)
    scored = [m for m in models if m.get("prmsd") is not None]
    if scored:
        # Over the models that have a score, not over the ensemble: a model
        # that came back without one is not a model that came back unconfident,
        # and dividing by it understates the answer.
        under = sum(1 for m in scored if float(m["prmsd"]) <= PLACER_GOOD_PRMSD)
        out["confident"] = round(under / len(scored), 3)
        out["scored"] = len(scored)
    return out


def placer_pose(ranked: list, pdb_text: str, site: dict) -> dict:
    """For a pose: how far the best model is from the one that was drawn, and how
    many atoms that is a statement about. Nothing for side chains, where upstream's
    rmsd is zero because no ligand was moved."""
    asked = site.get("predictLigand") or []
    if not asked:
        return {}
    everything = ligand_residues(pdb_text, solvent=True)
    out = {"ligand_atoms": sum(entry["atoms"] for name in asked
                               for entry in ligand_matches(everything, name))}
    if ranked and ranked[0].get("rmsd") is not None:
        out["pose_rmsd"] = round(float(ranked[0]["rmsd"]), 3)
    return out


def placer_pdb(text: str) -> str:
    """One model's coordinates, as a file the viewer will open.

    PLACER writes a MODEL/ENDMDL record around each prediction because its own
    output is a multi-model file. One of them on its own is a PDB with a MODEL
    header and no END, which some parsers take and some do not; this is here so
    that what lands in the job directory is an ordinary single-model file.
    """
    lines = [line for line in text.splitlines()
             if not line.startswith(("MODEL ", "ENDMDL", "END"))]
    return "\n".join(lines) + "\nEND\n"


# --------------------------------------------------------- docking: RPXDock
#
# Rigid bodies into an assembly. Nothing here designs a backbone and nothing here
# predicts a structure: given one, two or three proteins and the architecture
# they should make, RPXDock searches every way of putting them together and
# scores each by whether the residue pairs across the new interface are ones the
# PDB has seen -- without caring what the sequence is. Sheffler, Yang et al.,
# PLOS Comput. Biol. 2023.
#
# No GPU and no PyRosetta. The second is a path upstream have and mostly do not
# use; what it costs is in `dock_describe_options`.

RPXDOCK_COMMIT = "61264c6cbaae882bf52d6547cd2d40b6ed4de0d9"
RPXDOCK_TARBALL = "https://codeload.github.com/willsheffler/rpxdock/tar.gz/" + RPXDOCK_COMMIT
WILLUTIL_COMMIT = "ded19f6ca8048e33383b87a3517527550b9503cc"
WILLUTIL_TARBALL = "https://codeload.github.com/willsheffler/willutil/tar.gz/" + WILLUTIL_COMMIT
RPXDOCK_LICENCE = "https://github.com/willsheffler/rpxdock/blob/main/LICENSE"

_RPXDOCK_LOCAL = Path.home() / ".proteincad" / "rpxdock"
RPXDOCK_ROOT = os.environ.get(
    "PROTEINCAD_RPXDOCK_ROOT",
    str(_RPXDOCK_LOCAL) if sys.platform == "darwin" else "/opt/rpxdock")
RPXDOCK_PYTHON = os.environ.get("PROTEINCAD_RPXDOCK_PYTHON", RPXDOCK_ROOT + "/env/bin/python")
RPXDOCK_TABLES_DIR = os.environ.get(
    "PROTEINCAD_RPXDOCK_TABLES",
    str(_RPXDOCK_LOCAL / "tables") if sys.platform == "darwin" else "/models/rpxdock")
RPXDOCK_PYTHON_VERSION = "3.12"

# What it imports, not what it lists: upstream's own requirements bring Sphinx,
# netCDF and a plotting stack for a package that uses none of them to dock.
# mdtraj is the secondary structure, which the PyRosetta path would otherwise be.
RPXDOCK_DEPS = ("numpy==2.3.5", "pandas==3.0.6", "xarray==2026.9.0", "scipy==1.17.1",
                "cppimport==26.4.17", "pybind11==3.1.0", "Mako==1.4.3", "filelock==4.3.2",
                "cffi==2.1.1", "tabulate==0.10.0", "rmsd==1.7.0", "PyYAML==6.0.4",
                "tqdm==4.70.1", "deferred-import==0.1.0", "icecream==2.3.0",
                "opt_einsum==3.4.0", "biopython==1.88", "mdtraj==1.11.2",
                "setuptools==84.2.1")

# What travels out of each tarball. Both repositories are mostly test data.
RPXDOCK_SKIP = ("/tests/", "/data/testdata/", "/data/body/", "/data/pdb/", ".nc",
                "/data/respairdat", "/data/pdb_res_pair", "/data/hscore/small_ilv_h/old/",
                "/data/pairscore")
WILLUTIL_SKIP = ("/tests/testdata/", "/data/pdb/meta/", "/data/pdb/pisces/",
                 "/data/rosetta_symdef/", "/data/xtal/")

# The score tables. Upstream's archive is 7.1 GB, but it is a zip on a server
# that answers byte ranges, so each table is fetched on its own. The digests are
# of the files as they come out of it; a table without them is checked against
# the archive's own CRC and length and nothing stronger.
#
# `memory` is what a job needs, in bytes, and is refused rather than discovered.
RPXDOCK_ARCHIVE = "https://files.ipd.uw.edu/pub/rpxdock/hscores.zip"
RPXDOCK_ARCHIVE_ROOT = "net/software/rpxdock/hscore/"
RPXDOCK_TABLES = {
    "ilv_h": {
        "label": "ILV, helices", "bytes": 364_883_728, "memory": 4_000_000_000, "ss": "H",
        "scores": "pairs of isoleucine, leucine and valine, helix against helix",
        "help": "Upstream's default and the fastest. Blind to anything that is not a helix.",
        "prefix": "pdb_res_pair_data_si30_rots_H_ILV_SSindep_p0.5_b1_",
        "files": {
            "base.rpx.txz":
                "32c23c511f17da81d94592a1b67a5f41e3021185f2a8dc859693ea029ddd2b79",
            "hier0_Kflat_2_1.xmap.txz":
                "2ef7a96a5afbd49de827f36d1ceddca9aa5ead045b74a8dc65a4275a81da8b4e",
            "hier1_Kflat_1_1.xmap.txz":
                "35e01adb3dcf71f3f63fcec58d4e73e40a03eed447f29e1e620dce3e2cf635c2",
            "hier2_Kflat_1_1.xmap.txz":
                "773385151670ce390d31416a1a01cc081ba068ea4a79319b0377f6cf5673770b",
            "hier3_Kflat_1_0.xmap.txz":
                "f395135c4ac3604dd232d61536cebdf563b9568f214b718c19161ece680245ad",
            "hier4_Kflat_1_0.xmap.txz":
                "9b71ac4ca00e0d665e94ada272f32d072d7051a0ec5166def63cf231b5e25c3a"}},
    "ailv_h": {
        "label": "AILV, helices", "bytes": 475_573_948, "memory": 6_000_000_000, "ss": "H",
        "scores": "pairs of alanine, isoleucine, leucine and valine, helix against helix",
        "help": "With alanine, so tighter helix packing scores too.",
        "prefix": "rpxdockpdb_res_pair_data_si30_H_AILV_SSindep_p0.5_b1_",
        "files": {
            "base.rpx.txz":
                "13c88758a22248be89033883c8dca5320d14c1424c2c980b12d1b04b489c7d5a",
            "hier0_Kflat_2_1.xmap.txz":
                "312909715732490626597bb75d0d721a330e239a72a1c41c5f2bbe6b21832b54",
            "hier1_Kflat_1_1.xmap.txz":
                "7b4cb52181ee0732caf51bbbddd92bde348b24fd49ce16af35597f4df7f5d3b3",
            "hier2_Kflat_1_1.xmap.txz":
                "1fac72d03354209d526b542acac971878aa6ff89f71f7f6caca69dbb9250a875",
            "hier3_Kflat_1_0.xmap.txz":
                "290a12de837f8b2b9171ecb7788568643f5a87f650c097f5007ec285cf82c40b",
            "hier4_Kflat_1_0.xmap.txz":
                "dc92e8307614752fef777086b2f01d0265a037545dcc98207d35a5d540b59f4c"}},
    "afilmv_ehl": {
        "label": "AFILMV, everything", "bytes": 5_699_493_070, "memory": 28_000_000_000,
        "ss": "EHL",
        "scores": "every hydrophobic pair, in helices, strands and loops",
        "help": "The only table that can dock a beta protein. 5.7 GB on disk and about 28 GB "
                "of memory by estimate; it has never been loaded in this build.",
        "prefix": "pdb_res_pair_data_si30_rots_EHL_AFILMV_SSdep_p0.5_b1_",
        "files": {"base.rpx.txz": "", "hier0_Kflat_2_1.xmap.txz": "",
                  "hier1_Kflat_1_1.xmap.txz": "", "hier2_Kflat_1_1.xmap.txz": "",
                  "hier3_Kflat_1_0.xmap.txz": "", "hier4_Kflat_1_0.xmap.txz": ""}},
}
RPXDOCK_DEFAULT_TABLE = "ilv_h"

# One model id per table, so a job fetches the one it uses.
# The big one is not published: no machine the hosted deployment starts has the
# memory for it.
RPXDOCK_MODELS = {name: "rpxdock_" + name for name in ("ilv_h", "ailv_h")}

# How close backbone atoms may come, coarsest stage first. Upstream's shipped
# default runs the other way -- five angstroms at the coarsest stage, where a
# sample stands for everything within nine angstroms of it -- which throws away a
# tight fit before it is looked at. Their help text calls the list "in order of
# decreasing resolution" and the code indexes it by increasing.
DOCK_CLASH = {
    "lenient": (1.0, 1.5, 2.0, 2.5, 3.0, 3.0, 3.0),
    "strict": (1.5, 2.0, 2.75, 3.25, 3.5, 3.5, 3.5),
    "upstream": (5.0, 3.0, 2.0, 1.5, 1.5, 1.5, 1.5),
}
# Measured with these tables. A ring from one protein does better the shipped way
# (371 against 338 for one dimer, 84 against 78 for a trimer, though 143 against 158
# for another); a search along an axis that is already there does better starting
# loose (72 against 60 for a T32, 73 against 61 for a D32, 99 against 47 for a rotor
# threaded on an axle).
DOCK_CLASH_FOR = {"cyclic": "upstream", "pair": "upstream", "stack": "upstream",
                  "plug": "upstream"}

DOCK_KEEP = 10
DOCK_KEEP_MAX = 32
DOCK_BEAM = 100_000
DOCK_BEAM_MAX = 1_000_000
DOCK_CHAINS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
DOCK_ATOMS_MAX = 99_999
DOCK_RESIDUES_MAX = 1500
# How far a set of chains may be from a true ring and still be treated as one.
DOCK_RING_RMSD = 2.5
DOCK_PLACEHOLDER_SHARE = 0.7

DOCK_MODES = (
    {"id": "cyclic", "label": "Ring from one protein", "bodies": 1,
     "architectures": "C2 to C60", "example": "C3",
     "help": "One protein, n copies about an axis. The first step to any ring: searches every "
             "orientation and radius."},
    {"id": "pair", "label": "Two proteins together", "bodies": 2,
     "architectures": "ASYM", "example": "ASYM",
     "help": "Two bodies, no symmetry. The first stays where it is and the second is placed "
             "against it."},
    {"id": "axle", "label": "Ring on an axle", "bodies": 2,
     "architectures": "AXLE_n, or AXLE_1_m_n for two different folds", "example": "AXLE_1_3_8",
     "help": "Two oligomers that share an axis: slides and turns the second along the first. "
             "The first component is the axle and stays where it is. This is the search for "
             "where a rotor should sit."},
    {"id": "plug", "label": "Build a plug in a hole", "bodies": 2,
     "architectures": "PLUG_Cn", "example": "PLUG_C3",
     "help": "n copies of the first body, packed against each other inside the hole of the "
             "second, which is a Cn ring and stays where it is. An axle built to fit."},
    {"id": "dihedral", "label": "Dihedral", "bodies": 1,
     "architectures": "Dn_2 or Dn_n (n = 2, 3, 4, 5, 6, 8) from one oligomer; D22 to D82 from "
                      "two", "example": "D3_3",
     "help": "Two rings face to face. D3_3 makes it from a trimer, D3_2 from a dimer, D32 from "
             "a trimer and a dimer."},
    {"id": "cage", "label": "Cage", "bodies": 2,
     "architectures": "T2 T3 O2 O3 O4 I2 I3 I5; T32 T33 O32 O42 O43 I32 I52 I53; O432 I532",
     "example": "T32",
     "help": "Tetrahedral, octahedral or icosahedral, from one, two or three oligomers. The "
             "digits are the symmetry each component arrives with, in order."},
    {"id": "layer", "label": "Two-dimensional layer", "bodies": 2,
     "architectures": "P6_32 P6_62 P6_63 P4_42 P4_44 P3_33 P6_632", "example": "P6_32",
     "help": "A sheet. What comes back is one patch of it."},
    {"id": "stack", "label": "Two stacked rings", "bodies": 1,
     "architectures": "CnSTACK", "example": "C3STACK",
     "help": "One protein, two rings of n, packed on each other as they form."},
    {"id": "score", "label": "Score as it stands", "bodies": 2,
     "architectures": "SCORE", "example": "SCORE",
     "help": "No search. Scores the interfaces between two or three bodies exactly where they "
             "are, which is what a dock's score can be compared with."},
)
DOCK_MODES_BY_ID = {mode["id"]: mode for mode in DOCK_MODES}

DOCK_CAGES = {1: ("T2", "T3", "O2", "O3", "O4", "I2", "I3", "I5"),
              2: ("T32", "T33", "O32", "O42", "O43", "I32", "I52", "I53"),
              3: ("O432", "I532")}
DOCK_LAYERS = ("P6_32", "P6_62", "P6_63", "P4_42", "P4_44", "P3_33", "P6_632")
DOCK_GROUP_ORDER = {"T": 12, "O": 24, "I": 60}


def _dock_option(key, type="float", group="search", label=None, help="", **extra):
    return {"key": key, "type": type, "group": group, "label": label or key, "help": help, **extra}


DOCK_OPTIONS = (
    _dock_option("keep", "int", "search", "docks", "How many to bring back.",
                 default=DOCK_KEEP, min=1, max=DOCK_KEEP_MAX),
    _dock_option("table", "choice", "score", "score table",
                 "Which residue pairs count, in which secondary structure.",
                 default=RPXDOCK_DEFAULT_TABLE, choices=list(RPXDOCK_TABLES)),
    _dock_option("beam", "int", "search", "beam",
                 "Arrangements carried from each stage to the next. More is slower and finds "
                 "more.", default=DOCK_BEAM, min=1000, max=DOCK_BEAM_MAX),
    _dock_option("redundancy", "float", "search", "apart by",
                 "How different two docks have to be, in angstroms of backbone, to both be "
                 "kept.", default=3.0, min=0, max=30),
    _dock_option("clash", "choice", "search", "clash",
                 "How close backbones may come at each stage. `lenient` starts loose and ends "
                 "at 3.0 Å. `strict` ends at 3.5. `upstream` is what RPXDock ships, which "
                 "starts at 5 and ends at 1.5 and so misses tight fits. `auto` is upstream's "
                 "for a search in every direction and lenient along an axis.",
                 default="auto", choices=["auto", *DOCK_CLASH]),
    _dock_option("keepClashes", "bool", "search", "keep clashes",
                 "Bring back docks with backbone atoms under 3.0 Å apart. Off, they are "
                 "counted and set aside.", default=False),
    _dock_option("radius", "range", "search", "radius",
                 "How far from the origin each component is tried, in angstroms: `30-80`, or "
                 "one per component, `30-60,40-80`. For cages, dihedrals and layers.",
                 default=""),
    _dock_option("axial", "range", "search", "slide",
                 "For an axle: how far along the axis the second component is tried, as an "
                 "offset of its centre from the first's, `-30-30`. Left out, everything that "
                 "can touch.", default=""),
    _dock_option("flat", "bool", "search", "hold upright",
                 "For a ring: turn the protein about the ring axis only, keeping it upright as "
                 "it was given.", default=False),
    _dock_option("flatness", "float", "search", "lie flat",
                 "For a ring: the largest the cosine between the protein's long axis and the "
                 "ring axis may be. 1 is no limit; 0.3 lays it flat.",
                 default=1.0, min=0.0, max=1.0),
    _dock_option("maxDeltaH", "float", "search", "height",
                 "The most two components' distances along their own axes may differ, in "
                 "angstroms. 0 is no limit.", default=0, min=0, max=9999),
    _dock_option("maxTrim", "int", "search", "trim",
                 "For a ring: residues that may be cut from the ends to make a better dock.",
                 default=0, min=0, max=400),
    _dock_option("trimEnds", "choice", "search", "from", "Which ends may be cut.",
                 default="NC", choices=["NC", "N", "C"]),
    _dock_option("terminiDistance", "float", "score", "termini within",
                 "Keep only docks that bring an N and a C terminus of the two sides this "
                 "close, so they can be joined into one chain. 0 is no limit.",
                 default=0, min=0, max=200),
    _dock_option("function", "choice", "score", "score function",
                 "How residue scores become one number.", default="stnd",
                 choices=["stnd", "mean", "median", "lin", "exp", "sasa_priority"]),
    _dock_option("summary", "choice", "score", "several interfaces",
                 "With more than one new interface, which one is the score. `min` ranks a dock "
                 "by its worst.", default="min", choices=["min", "mean", "median", "sum", "max"]),
    _dock_option("weightRpx", "float", "score", "pair weight", "", default=1.0, min=0, max=100),
    _dock_option("weightContacts", "float", "score", "contact weight",
                 "Per pair of centroids in reach, whatever they are.",
                 default=0.01, min=0, max=100),
    _dock_option("scoreSs", "choice", "score", "in", "Which secondary structure may take part.",
                 default="EHL", choices=["EHL", "H", "E", "EH", "HL"]),
    _dock_option("ignoredAas", "text", "score", "leave out",
                 "Residue types that do not take part. A type named here is never in an "
                 "interface that scores.", default="CGP"),
)


def dock_mode_spec(name) -> dict:
    return DOCK_MODES_BY_ID.get(str(name or ""), DOCK_MODES[0])


def dock_architecture(text) -> dict:
    """What an architecture means, or a ValueError that says what would."""
    name = str(text or "").strip().upper().replace(" ", "")

    def out(mode, nfold, copies):
        return {"id": name, "mode": mode, "nfold": list(nfold), "copies": list(copies)}

    found = re.fullmatch(r"C(\d+)(STACK)?", name)
    if found:
        n = int(found.group(1))
        if not 2 <= n <= 60:
            raise ValueError(f"{name}: a ring is C2 to C60")
        return (out("stack", [1], [2 * n]) if found.group(2) else out("cyclic", [1], [n]))
    if name == "ASYM":
        return out("pair", [1, 1], [1, 1])
    if name == "SCORE":
        return out("score", [], [])
    found = re.fullmatch(r"D(\d)_(\d)", name)
    if found:
        n, fold = int(found.group(1)), int(found.group(2))
        if n not in (2, 3, 4, 5, 6, 8) or fold not in (2, n):
            raise ValueError(f"{name}: one-component dihedrals are Dn_2 and Dn_n, with n one of "
                             "2, 3, 4, 5, 6 or 8. The last digit is the symmetry the piece "
                             "arrives with.")
        return out("dihedral", [fold], [2 * n])
    found = re.fullmatch(r"D([2-8])2", name)
    if found:
        n = int(found.group(1))
        return out("dihedral", [n, 2], [2 * n, 2 * n])
    for count, names in DOCK_CAGES.items():
        if name in names:
            order = DOCK_GROUP_ORDER[name[0]]
            return out("cage", [int(d) for d in name[1:]], [order] * count)
    if name in DOCK_LAYERS:
        return out("layer", [int(d) for d in name.split("_")[1]], [])
    found = re.fullmatch(r"AXLE_(\d+)(?:_(\d+)_(\d+))?", name)
    if found:
        first, second, third = found.groups()
        if second and first != "1":
            raise ValueError(f"{name}: two different folds are written AXLE_1_m_n")
        folds = [int(second), int(third)] if second else [int(first)] * 2
        if min(folds) < 1 or max(folds) > 60:
            raise ValueError(f"{name}: each component is C1 to C60")
        return out("axle", folds, folds)
    found = re.fullmatch(r"PLUG_C(\d+)", name)
    if found:
        n = int(found.group(1))
        if not 2 <= n <= 60:
            raise ValueError(f"{name}: the hole is a C2 to C60 ring")
        return out("plug", [1, n], [n, n])
    if re.fullmatch(r"T\d\dD|[OI]\d\dD", name):
        raise ValueError(f"{name}: cages with a dihedral component are not offered here")
    raise ValueError(
        f"'{text}' is not an architecture this build docks. "
        + "; ".join(f"{m['label'].lower()}: {m['architectures']}" for m in DOCK_MODES))


def dock_describe_options(tables_dir=None) -> dict:
    """What docking can be asked for, served rather than duplicated."""
    return {
        "model": "RPXDock", "commit": RPXDOCK_COMMIT[:12], "licence": RPXDOCK_LICENCE,
        "modes": [dict(mode) for mode in DOCK_MODES],
        "cages": {str(k): list(v) for k, v in DOCK_CAGES.items()},
        "layers": list(DOCK_LAYERS),
        "options": [_plain(dict(option)) for option in DOCK_OPTIONS],
        "tables": {name: {key: table[key] for key in
                          ("label", "bytes", "memory", "ss", "scores", "help")}
                   | {"here": dock_table_here(name, tables_dir)}
                   for name, table in RPXDOCK_TABLES.items()},
        "defaults": {option["key"]: option["default"] for option in DOCK_OPTIONS},
        "reading": DOCK_READING,
        "not_here": DOCK_NOT_HERE,
    }


DOCK_READING = (
    "`score` is RPXDock's: it adds up, over the new interface, how often the PDB has residue "
    "pairs in those relative positions. Higher is better, it is not an energy, and it compares "
    "docks within one job and one score table. No value of it means a design will assemble. "
    "`contacts`, `clashes`, `closest` and `interface` are measured here on the assembly that "
    "comes back, not taken from the search. A dock is a shape and not a design: the sequence "
    "at the new interface has not been chosen until stage two chooses it.")

DOCK_NOT_HERE = (
    "termini direction and access (need PyRosetta)", "the helix protocol and crystals",
    "cages with a dihedral component", "nanodiscs (F_..., broken upstream)",
    "filters by secondary-structure count", "grid search")


def dock_table_here(name: str, tables_dir=None) -> bool:
    """Is a table on this disk, complete?"""
    table = RPXDOCK_TABLES.get(name)
    if not table:
        return False
    where = Path(tables_dir or RPXDOCK_TABLES_DIR) / name
    return all((where / (table["prefix"] + part)).is_file() for part in table["files"])


def dock_range(text, what: str) -> list:
    """`30-60` or `30-60,40-80` as pairs. A minus sign may lead a number."""
    out = []
    for part in re.split(r"[,;\s]+", str(text or "").strip()):
        if not part:
            continue
        found = re.fullmatch(r"(-?\d+(?:\.\d+)?)(?:-|:|\.\.)(-?\d+(?:\.\d+)?)", part)
        if not found:
            raise ValueError(f"{what}: '{part}' is not a range; write 30-60")
        low, high = float(found.group(1)), float(found.group(2))
        if high <= low:
            raise ValueError(f"{what}: {part} ends before it starts")
        out.append([low, high])
    return out


def dock_option_problems(run: dict) -> list:
    """Everything wrong with the settings, in one go."""
    problems = _table_problems(run or {}, {o["key"]: o for o in DOCK_OPTIONS},
                               lenient=("numDesigns", "seed", "model"))
    for key, what in (("radius", "radius"), ("axial", "slide")):
        try:
            dock_range((run or {}).get(key), what)
        except ValueError as error:
            problems.append(str(error))
    ignored = str((run or {}).get("ignoredAas") or "")
    if re.sub(r"[A-Za-z]", "", ignored):
        problems.append(f"leave out: '{ignored}' should be one-letter residue types, like CGP")
    return problems


def dock_run(settings: dict) -> dict:
    """The `run` block, filled in. `numDesigns` is what is kept, which is what
    every counter in this app already means by it."""
    run = {}
    for option in DOCK_OPTIONS:
        value = settings.get(option["key"])
        if value in (None, ""):
            value = option["default"]
        if option["type"] == "int":
            value = int(value)
        elif option["type"] == "float":
            value = float(value)
        elif option["type"] == "bool":
            value = bool(value)
        run[option["key"]] = value
    asked = settings.get("keep") or settings.get("numDesigns") or DOCK_KEEP
    run["keep"] = run["numDesigns"] = max(1, min(int(asked), DOCK_KEEP_MAX))
    run["ignoredAas"] = str(run["ignoredAas"]).upper()
    return run


# ---- one component: which chains, on which axis


def _dock_residues(lines) -> list:
    """Residues in file order: {chain, number, name, atoms {name: line}}."""
    out, index = [], {}
    for line in lines:
        if line[16] not in (" ", "A", "1"):
            continue
        key = residue_key(line)
        if key not in index:
            index[key] = len(out)
            out.append({"chain": line[21], "number": line[22:27].strip(),
                        "name": line[17:20].strip().upper(), "atoms": {}})
        out[index[key]]["atoms"].setdefault(line[12:16].strip(), line)
    return out


_ONE = {three: one for one, three in THREE_LETTER.items()} | {"MSE": "M", "SEC": "C",
                                                               "HID": "H", "HIE": "H"}


def _rotation_axis(rotate) -> tuple:
    """(unit axis, angle in degrees) of a rotation matrix."""
    trace = max(-1.0, min(3.0, rotate[0][0] + rotate[1][1] + rotate[2][2]))
    angle = math.degrees(math.acos(max(-1.0, min(1.0, (trace - 1) / 2))))
    axis = (rotate[2][1] - rotate[1][2], rotate[0][2] - rotate[2][0],
            rotate[1][0] - rotate[0][1])
    size = math.sqrt(sum(v * v for v in axis))
    if size < 0.2:
        # Near a half turn the antisymmetric part vanishes and the symmetric one
        # is 2 a a^T - I.
        halves = [[(rotate[i][j] + (1.0 if i == j else 0.0)) / 2 for j in range(3)]
                  for i in range(3)]
        column = max(range(3), key=lambda j: halves[j][j])
        axis = tuple(halves[i][column] for i in range(3))
        size = math.sqrt(sum(v * v for v in axis))
    axis = tuple(v / size for v in axis)
    if max(axis, key=abs) < 0:
        axis, angle = tuple(-v for v in axis), 360.0 - angle
    return axis, angle


def dock_ring(groups: list, n: int) -> dict:
    """The n-fold axis relating n copies of a protein.

    `groups` is a list of lists of n traces, one list for each distinct chain of
    the unit, each trace {residue number: point}. Returns the axis, a point on
    it, and how far from a ring it is. Raises ValueError when it is not one.
    """
    worst, axes, screws = 0.0, [], []
    step = 360.0 / n
    for traces in groups:
        shared = set(traces[0])
        for other in traces[1:]:
            shared &= set(other)
        numbers = sorted(shared)
        if len(numbers) < 8:
            raise ValueError("its copies have too little in common to find an axis by")
        first = [traces[0][k] for k in numbers]
        for other in traces[1:]:
            rotate, shift, rmsd = superpose(first, [other[k] for k in numbers])
            worst = max(worst, rmsd)
            axis, angle = _rotation_axis(rotate)
            axes.append((axis, angle))
            start = centroid(first)
            end = [sum(rotate[i][j] * start[j] for j in range(3)) + shift[i] for i in range(3)]
            screws.append(abs(sum((end[i] - start[i]) * axis[i] for i in range(3))))
    if worst > DOCK_RING_RMSD:
        raise ValueError(f"its copies differ by {worst:.1f} A, so they are not {n} of one thing")
    lead = min(axes, key=lambda found: min(abs(found[1] - step), abs(360 - found[1] - step)))[0]
    for axis, angle in axes:
        if min(angle, 360 - angle) < 8:
            raise ValueError("two of its copies face the same way")
        along = abs(sum(axis[i] * lead[i] for i in range(3)))
        turn = angle / step
        if along < math.cos(math.radians(8)) or abs(turn - round(turn)) * step > 8:
            raise ValueError(f"its {n} copies are not turned {step:.0f} degrees from one another "
                             "about a common axis")
    if max(screws) > 2.0:
        raise ValueError(f"its copies climb {max(screws):.1f} A along the axis: that is a helix "
                         "or a lock-washer rather than a ring")
    middle = centroid([centroid(list(trace.values())) for traces in groups for trace in traces])
    return {"axis": lead, "centre": middle, "rmsd": worst}


def _dock_frame(axis, centre) -> list:
    """The motion that puts an axis on z and a point at the origin, as 3x4."""
    rotate = rfd3_rotation(axis)
    return [[*rotate[i], -sum(rotate[i][j] * centre[j] for j in range(3))] for i in range(3)]


def _apply(x, point) -> tuple:
    return tuple(sum(x[i][j] * point[j] for j in range(3)) + x[i][3] for i in range(3))


def _compose(a, b) -> list:
    """a after b."""
    return [[sum(a[i][k] * b[k][j] for k in range(3)) + (a[i][3] if j == 3 else 0.0)
             for j in range(4)] for i in range(3)]


def _inverse(x) -> list:
    return [[x[j][i] for j in range(3)] + [-sum(x[j][i] * x[j][3] for j in range(3))]
            for i in range(3)]


def dock_prepare(body: dict, n: int, position: int, ignored: str = "CGP",
                 keep_place: bool = False) -> dict:
    """One component, as the search needs it.

    RPXDock wants the asymmetric unit of an oligomer with its axis on z and its
    centre at the origin, and takes whatever it is given as that. So the axis is
    found here, from the copies, and an input that does not have one is refused
    with the reason -- rather than docked about an axis that is not its own.
    """
    name = str(body.get("name") or f"component {position}")
    lines = list(atom_lines(str(body.get("pdb") or "")))
    if not lines:
        raise ValueError(f"{name} has no atoms in it")
    present = protein_chains(lines)
    if not present:
        raise ValueError(f"{name} has no protein in it")
    asked = body.get("chains")
    wanted = ([c.strip()[:1] for c in (re.split(r"[,\s]+", asked) if isinstance(asked, str)
                                       and re.search(r"[,\s]", asked) else list(asked))
               if c.strip()] if asked else list(present))
    unknown = [c for c in wanted if c not in present]
    if unknown:
        raise ValueError(f"{name} has no protein chain {', '.join(unknown)}: it has "
                         f"{', '.join(present)}")

    residues: dict = {}
    for residue in _dock_residues(line for line in lines if line[21] in wanted):
        residues.setdefault(residue["chain"], []).append(residue)
    notes: list = []
    whole: dict = {}
    for chain in wanted:
        kept = [r for r in residues.get(chain, ())
                if all(a in r["atoms"] for a in ("N", "CA", "C", "O"))
                and (r["atoms"]["CA"].startswith("ATOM") or r["name"] in _ONE)]
        short = len([r for r in residues.get(chain, ()) if "CA" in r["atoms"]
                     and r["atoms"]["CA"].startswith("ATOM")]) - len(kept)
        if short > 0:
            notes.append(f"{name}: {short} residues of chain {chain} are missing backbone atoms, "
                         "so the search does not see them and cannot avoid them")
        if len(kept) < 8:
            raise ValueError(f"{name}: chain {chain} has only {len(kept)} whole residues")
        whole[chain] = kept

    unit, ring, frame = list(wanted), None, None
    if n > 1 and not body.get("aligned"):
        if len(wanted) % n:
            raise ValueError(
                f"{name} has {len(wanted)} chain{'s' if len(wanted) != 1 else ''} and this "
                f"architecture needs it to be a C{n} oligomer, which is a multiple of {n}. Give "
                "the whole oligomer -- for a PDB entry that is usually its biological assembly "
                "-- or name the chains that make the ring.")
        alike: dict = {}
        for chain in wanted:
            alike.setdefault("".join(_ONE.get(r["name"], "X") for r in whole[chain]),
                             []).append(chain)
        groups = list(alike.values())
        if any(len(group) != n for group in groups):
            # Not all of one length, or not all resolved alike: by residue count.
            by_size: dict = {}
            for chain in wanted:
                by_size.setdefault(len(whole[chain]) // 12, []).append(chain)
            groups = list(by_size.values())
        if any(len(group) != n for group in groups):
            raise ValueError(
                f"{name}: chains {', '.join(wanted)} do not sort into sets of {n} alike, so "
                f"there is no C{n} in them. Name the {n} chains that make the ring with `chains`.")
        traces = [[{r["number"]: coordinates(r["atoms"]["CA"]) for r in whole[chain]}
                   for chain in group] for group in groups]
        try:
            ring = dock_ring(traces, n)
        except ValueError as error:
            raise ValueError(f"{name} is not a C{n} ring: {error}") from error
        if ring["rmsd"] > 0.5:
            notes.append(f"{name}: its {n} copies differ by {ring['rmsd']:.1f} A, so the ring "
                         f"that comes back is {n} copies of chain"
                         f"{'s' if len(groups) > 1 else ''} {', '.join(g[0] for g in groups)}")
        unit = [group[0] for group in groups]
        frame = _dock_frame(ring["axis"], ring["centre"])
    body_residues = [r for chain in unit for r in whole[chain]]
    if len(body_residues) > DOCK_RESIDUES_MAX:
        raise ValueError(f"{name} is {len(body_residues)} residues in its smallest unit; the "
                         f"search is for {DOCK_RESIDUES_MAX} or fewer. Crop it to the part that "
                         "will be in the interface.")
    if frame is None:
        if keep_place or body.get("aligned"):
            frame = [[1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 0, 1.0, 0]]
        else:
            middle = centroid([coordinates(r["atoms"][a]) for r in body_residues
                               for a in ("N", "CA", "C", "O")])
            frame = [[1.0 if i == j else 0.0 for j in range(3)] + [-middle[i]] for i in range(3)]

    letters = [_ONE.get(r["name"], "A") for r in body_residues]
    placeholder = letters.count("G") >= DOCK_PLACEHOLDER_SHARE * len(letters)
    if placeholder:
        notes.append(f"{name} is a backbone with no sequence on it, so every residue takes part "
                     "in the search, as alanine")
        letters = ["A"] * len(letters)
    out, serial = [], 0
    for number, (residue, letter) in enumerate(zip(body_residues, letters), start=1):
        for atom in ("N", "CA", "C", "O", "CB"):
            line = residue["atoms"].get(atom)
            if line is None or (atom == "CB" and letter == "G"):
                continue
            serial += 1
            out.append(pdb_atom(serial, "ATOM", atom, THREE_LETTER[letter], "A", number,
                                _apply(frame, coordinates(line)), element=atom[0]))

    points = [_apply(frame, coordinates(r["atoms"]["CA"])) for r in body_residues]
    if body.get("aligned") and n > 1:
        angle = 2 * math.pi / n
        turned = [(x * math.cos(angle) - y * math.sin(angle),
                   x * math.sin(angle) + y * math.cos(angle), z) for x, y, z in points]
        if close_contacts(points, turned, 2.5):
            raise ValueError(f"{name} was said to be on the z axis already, and turning it by "
                             f"1/{n} of a circle about z puts it through itself. It is not on "
                             "that axis.")

    # A site may name any copy; what it means is the same residue of the unit.
    chain_of = {}
    for group in ([[c] for c in unit] if n == 1 or ring is None else groups):
        for chain in group:
            chain_of[chain] = group[0]
    place = {(r["chain"], r["number"]): i for i, r in enumerate(body_residues, start=1)}
    allowed = dock_site(body.get("allowed"), place, chain_of, name)
    ss_free = sum(1 for letter in letters if letter not in ignored)
    if not ss_free:
        raise ValueError(f"{name}: every residue is one of {ignored}, which are left out")
    return {
        "name": name, "nfold": n, "unit": unit, "chains": wanted, "frame": frame,
        "pdb": "\n".join(out) + "\nEND\n", "residues": [(r["chain"], r["number"], r["name"])
                                                        for r in body_residues],
        "lines": [line for line in lines if line[21] in unit
                  and line[17:20].strip().upper() not in ("HOH", "DOD", "WAT", "SOL")],
        "allowed": allowed, "flip": body.get("flip") is not False, "placeholder": placeholder,
        "rmsd": round(ring["rmsd"], 2) if ring else None, "notes": notes,
        "reach": max(math.sqrt(sum(v * v for v in p)) for p in points),
        "height": [min(p[2] for p in points), max(p[2] for p in points)],
    }


def dock_site(asked, place: dict, chain_of: dict, name: str) -> list:
    """Residues of the unit, one-based, from `A10-40,A55`."""
    parts = asked if isinstance(asked, (list, tuple)) else re.split(r"[,\s]+", str(asked or ""))
    out: set = set()
    for part in (str(p).strip() for p in parts):
        if not part:
            continue
        found = re.fullmatch(r"([A-Za-z0-9])(-?\d+[A-Za-z]?)(?:-(-?\d+))?", part)
        if not found:
            raise ValueError(f"{name}: '{part}' is not a residue; write A108 or A10-40")
        chain, first, last = found.groups()
        if chain not in chain_of:
            raise ValueError(f"{name}: the site names chain {chain}, and the chains being docked "
                             f"are {', '.join(sorted(chain_of))}")
        if last is None:
            numbers = [first]
        else:
            numbers = [str(v) for v in range(int(re.sub(r"[A-Za-z]", "", first)),
                                             int(last) + 1)]
        here = [place[(chain_of[chain], v)] for v in numbers if (chain_of[chain], v) in place]
        if not here:
            raise ValueError(f"{name} has no residue {part}")
        out.update(here)
    return sorted(out)


def dock_memory() -> int:
    """Bytes this process may use: the machine's, or the container's if less."""
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        total = 8_000_000_000
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            total = min(total, int(Path(path).read_text().strip()))
        except (OSError, ValueError):
            continue
    return total


def dock_plan(spec: dict) -> dict:
    """Everything a job is, worked out once.

    The server runs this to accept a job and the worker runs it to run one, so
    what is refused and what is run cannot disagree. `problems` is everything
    wrong, not the first thing.
    """
    plan: dict = {"problems": [], "notes": [], "bodies": []}
    problems = plan["problems"]
    run = spec.get("run") or {}
    problems += dock_option_problems(run)
    try:
        arch = dock_architecture(spec.get("architecture"))
    except ValueError as error:
        problems.append(str(error))
        return plan
    bodies = [b for b in (spec.get("bodies") or []) if isinstance(b, dict)]
    if arch["mode"] == "score":
        arch["nfold"] = [1] * len(bodies)
        arch["copies"] = [1] * len(bodies)
        if not 2 <= len(bodies) <= 3:
            problems.append("scoring an arrangement takes two or three bodies, and the score is "
                            "of the interfaces between them")
            return plan
    plan["architecture"] = arch
    if len(bodies) != len(arch["nfold"]):
        want = len(arch["nfold"])
        problems.append(f"{arch['id']} takes {want} component{'s' if want != 1 else ''} ("
                        + ", ".join(f"C{n}" if n > 1 else "one protein" for n in arch["nfold"])
                        + f") and {len(bodies)} {'was' if len(bodies) == 1 else 'were'} given")
        return plan
    settings = dock_run(run) if not problems else dock_run({})
    # The bodies that arrive where they are wanted keep that place.
    stays = {"score": range(len(bodies))}.get(arch["mode"], ())
    for index, (body, n) in enumerate(zip(bodies, arch["nfold"])):
        try:
            plan["bodies"].append(dock_prepare(body, n, index + 1, settings["ignoredAas"],
                                               keep_place=index in stays))
        except ValueError as error:
            problems.append(str(error))
    if problems:
        return plan
    for body in plan["bodies"]:
        plan["notes"] += body["notes"]
    if settings["maxTrim"] and arch["mode"] != "cyclic":
        problems.append("trimming is for rings (Cn): upstream's other protocols either crash on "
                        "it or check clashes at nine angstroms when it is on")
    if settings["flat"] and arch["mode"] != "cyclic":
        problems.append("`hold upright` is for rings (Cn)")
    if settings["scoreSs"] == "E" and RPXDOCK_TABLES[settings["table"]]["ss"] == "H":
        problems.append(f"the {settings['table']} table scores helices only, so strands alone "
                        "cannot score")
    table = RPXDOCK_TABLES[settings["table"]]
    memory = dock_memory()
    plan["limit"] = max(400_000, int(0.15 * memory / (128 * max(1, len(bodies)))))
    plan["bounds"] = dock_bounds(arch, plan["bodies"], settings, problems)
    if settings["clash"] == "auto":
        settings["clash"] = DOCK_CLASH_FOR.get(arch["mode"], "lenient")
    plan["table"] = {"name": settings["table"], "memory": table["memory"],
                     "scores": table["scores"]}
    plan["run"] = settings
    return plan


def dock_bounds(arch: dict, bodies: list, run: dict, problems: list) -> list:
    """Where the search looks, in angstroms."""
    mode = arch["mode"]
    radius, axial = dock_range(run["radius"], "radius"), dock_range(run["axial"], "slide")
    if radius and mode not in ("cage", "dihedral", "layer"):
        problems.append("radius is for cages, dihedrals and layers")
    if axial and mode != "axle":
        problems.append("slide is for an axle")
    if mode in ("cage", "dihedral", "layer"):
        if len(radius) not in (0, 1, len(bodies)):
            problems.append(f"radius: give one range, or one for each of {len(bodies)} "
                            "components")
        if any(low < 0 for low, _ in radius):
            problems.append("radius: a distance from the origin is not negative")
        return radius or [[0.0, max(200.0, 2.5 * max(b["reach"] for b in bodies))]]
    if mode == "axle":
        if axial:
            return axial[:1]
        half = [max(abs(b["height"][0]), abs(b["height"][1])) + 4.0 for b in bodies]
        return [[-sum(half), sum(half)]]
    if mode == "pair":
        reach = sum(b["reach"] for b in bodies) + 5.0
        return [[-reach, reach]] * 3
    return []


# ---- what comes back


def dock_assemble(plan: dict, dock: dict) -> tuple:
    """One dock as a PDB file, and what is in it.

    The atoms are the ones that were handed in -- side chains, ligands and all --
    moved, never the five backbone atoms the search used. B-factors carry the one
    thing stage two needs: 1.00 for a residue that keeps its identity, 0.00 for
    one in the new interface.
    """
    arch, bodies = plan["architecture"], plan["bodies"]
    # Put the component that stays put back where it was handed in.
    anchor = {"pair": 1, "axle": 0, "plug": 1, "score": 0}.get(arch["mode"])
    home = None
    if arch["mode"] == "pair":
        # Upstream moves the first body; the first is the one that should stay.
        anchor = 0
    if anchor is not None and arch["mode"] != "score":
        home = _compose(_inverse(bodies[anchor]["frame"]),
                        _inverse(dock["copies"][anchor][0]))
    moves = []
    for body, copies in zip(bodies, dock["copies"]):
        here = [_compose(x, body["frame"]) for x in copies]
        moves.append([_compose(home, x) for x in here] if home else here)

    atoms = [len(body["lines"]) for body in bodies]
    chains = sum(len(body["unit"]) * len(copies) for body, copies in zip(bodies, moves))
    total = sum(count * len(copies) for count, copies in zip(atoms, moves))
    everything = chains <= len(DOCK_CHAINS) and total <= DOCK_ATOMS_MAX
    shown = []
    for index, copies in enumerate(moves):
        own = dock["own"][index]
        shown.append(list(range(len(copies))) if everything else
                     sorted(set(range(own)) | set(dock["touching"][index]) | {0}))
    while not everything and sum(len(b["unit"]) * len(s) for b, s in zip(bodies, shown)) \
            > len(DOCK_CHAINS):
        longest = max(range(len(shown)), key=lambda i: len(shown[i]))
        if len(shown[longest]) <= 1:
            break
        shown[longest].pop()

    out, serial, taken, named, ties = [], 0, iter(DOCK_CHAINS), {}, []
    for index, (body, copies) in enumerate(zip(bodies, moves)):
        design = {body["residues"][r][:2] for r in dock["interface"][index]}
        low, high = dock["trim"][index]
        gone = {body["residues"][r][:2] for r in range(len(body["residues"]))
                if not low <= r <= high}
        free = body["placeholder"]
        sets: dict = {chain: [] for chain in body["unit"]}
        for copy in shown[index]:
            for chain in body["unit"]:
                letter = next(taken, None)
                if letter is None:
                    break
                sets[chain].append(letter)
                named[letter] = {"component": index + 1, "copy": copy + 1, "chain": chain}
                for line in body["lines"]:
                    if line[21] != chain or residue_key(line) in gone:
                        continue
                    serial += 1
                    mark = 0.0 if free or residue_key(line) in design else 1.0
                    point = _apply(copies[copy], coordinates(line))
                    moved = with_coordinates(line, point).ljust(80)
                    out.append(f"{moved[:6]}{serial % 100000:5d}{moved[11:21]}{letter}"
                               f"{moved[22:60]}{mark:6.2f}{moved[66:80]}".rstrip())
                out.append("TER")
        ties += [letters for letters in sets.values() if len(letters) > 1]
    head = [f"REMARK   1 RPXDOCK {arch['id']} SCORE {dock['score']:.2f}"]
    if not everything:
        head += _dock_biomt(moves, [named[c]["component"] - 1 for c in named
                                    if named[c]["copy"] == 1], named)
    return "\n".join(head + out) + "\nEND\n", {
        "chains": named, "tied": ties, "subunits": chains, "written": len(named),
        "whole": everything,
    }


def _dock_biomt(moves, components, named) -> list:
    """REMARK 350 for an assembly too big to write out: the first copy of each
    component, and where the rest of them go."""
    first = [c for c in named if named[c]["copy"] == 1]
    lines = ["REMARK 350", "REMARK 350 THE WHOLE ASSEMBLY IS TOO LARGE FOR A PDB FILE.",
             "REMARK 350 THE FIRST COPY OF EACH COMPONENT GIVES IT, UNDER THESE."]
    for index, copies in enumerate(moves):
        here = [c for c in first if named[c]["component"] == index + 1]
        if not here:
            continue
        lines.append(f"REMARK 350 BIOMOLECULE: {index + 1}")
        lines.append("REMARK 350 APPLY THE FOLLOWING TO CHAINS: " + ", ".join(here))
        back = _inverse(copies[0])
        for number, x in enumerate(copies, start=1):
            step = _compose(x, back)
            for row in range(3):
                r = step[row]
                lines.append(f"REMARK 350   BIOMT{row + 1} {number:3d} {r[0]:9.6f} {r[1]:9.6f} "
                             f"{r[2]:9.6f} {r[3]:14.5f}")
    return lines


def dock_reading(metrics: dict) -> str:
    """One sentence about a dock, and it never says the dock is good."""
    parts = []
    if metrics.get("mode") == "score":
        parts.append(f"scores {metrics['score']:.1f} as it stands")
    else:
        parts.append(f"{metrics['rank']} of {metrics['considered']} distinct docks, "
                     f"score {metrics['score']:.1f}")
        if metrics["rank"] == 1 and metrics.get("next"):
            lead = metrics["score"] / metrics["next"] if metrics["next"] else 0
            if lead < 1.1:
                parts.append("and the next is within 10% of it, so this is not a clear winner")
    parts.append(f"{metrics['interface']} residues in the new interface")
    if metrics.get("clashes"):
        parts.append(f"{metrics['clashes']} backbone atom pairs under 3.0 A — it clashes")
    if metrics.get("rpx") is not None and metrics["rpx"] < 1 and metrics.get("mode") != "score":
        parts.append("almost all of it from contact rather than from residue pairs, which "
                     "means the table has nothing to say about this interface")
    if metrics.get("trimmed"):
        parts.append(f"{metrics['trimmed']} residues trimmed")
    return "; ".join(parts)


RPXDOCK_PROBE = r'''
import os, sys, types, json
shim = types.ModuleType("_testcapi"); shim.set_exc_info = lambda *a: None
sys.modules.setdefault("_testcapi", shim)
os.environ["CPPIMPORT_RELEASE_MODE"] = "1"
out = {"python": sys.version.split()[0]}
try:
    import numpy, mdtraj
    import rpxdock as rp
    rp.BVH, rp.RpxHier, rp.sampling.XformHier_f4, rp.cluster.cookie_cutter
    out["numpy"] = numpy.__version__
except BaseException as error:
    out["problem"] = "%s: %s" % (type(error).__name__, error)
print("RPXDOCK " + json.dumps(out))
'''

RPXDOCK_SCRIPT = r'''
import concurrent.futures, json, os, sys, time, types

# willutil imports CPython's private _testcapi for one traceback tidy-up, and an
# interpreter that is not a distribution's own does not ship it.
shim = types.ModuleType("_testcapi")
shim.set_exc_info = lambda *a: None
sys.modules.setdefault("_testcapi", shim)
# The extensions were built at install time. Without this every import asks
# whether to rebuild them, and writes beside them to say so.
os.environ["CPPIMPORT_RELEASE_MODE"] = "1"


def say(text):
    print("STAGE " + text, flush=True)


def die(text):
    print("PROBLEM " + text, flush=True)
    sys.exit(3)


request = json.load(open(sys.argv[1]))
run = request["run"]

import tqdm
import numpy as np
import rpxdock as rp
import rpxdock.app.dock as dock
import rpxdock.homog as hm
import rpxdock.search.hierarchical as hierarchical
import rpxdock.search.onecomp as onecomp
import rpxdock.search.plug as plugs
import rpxdock.score.rpxhier as rpxhier
from willutil import Bunch

PROTOCOL, ARCH = request["protocol"], request["architecture"]
NFOLD = [int(body["nfold"]) for body in request["bodies"]]

# ---- upstream, where it needs a hand

# Process pools pickle every body to a child that has to re-import all of this,
# and on a Mac the child is spawned from a script with no guard. Same results in
# this process.
concurrent.futures.ProcessPoolExecutor = rp.util.InProcessExecutor

# The one-component evaluator and the plug one never set the clash distance from
# the schedule the other evaluators use. The first then falls back to nine
# angstroms -- at which nothing touches, so every cage and dihedral scores zero
# -- and the second passes None to a compiled function.
_onecomp = onecomp.OneCompEvaluator.__call__
def onecomp_call(self, xforms, iresl=-1, wts={}, **kw):
    self.kw.mindis = self.kw.clash_distances[iresl]
    return _onecomp(self, xforms, iresl, wts, **kw)
onecomp.OneCompEvaluator.__call__ = onecomp_call

_iface = plugs.PlugEvaluator.iface_scores
def iface_scores(self, xforms, iresl=-1, wts={}, **kw):
    self.kw.clashdis = self.kw.clash_distances[iresl]
    return _iface(self, xforms, iresl, wts, **kw)
plugs.PlugEvaluator.iface_scores = iface_scores

# An empty set of positions -- everything clashed -- reaches the compiled code
# as an array with strides it cannot read, and comes back as "bad strides".
_scorepos = rpxhier.RpxHier.scorepos
def scorepos(self, one, two, here, there, iresl=-1, bounds=(), *a, **kw):
    many = here if here.ndim > there.ndim else there
    if many.ndim > 2 and len(many) == 0:
        return np.zeros(0)
    return _scorepos(self, one, two, np.ascontiguousarray(here),
                     np.ascontiguousarray(there), iresl, bounds, *a, **kw)
rpxhier.RpxHier.scorepos = scorepos

# The same for a slice of a larger array, which is not contiguous.
_intersect = rp.Body.intersect
def intersect(self, other, here=None, there=None, mindis=9.0, **kw):
    here = self.pos if here is None else np.ascontiguousarray(here)
    there = other.pos if there is None else np.ascontiguousarray(there)
    if here.ndim > 2 and len(here) == 0:
        return np.zeros(0, dtype=bool)
    return _intersect(self, other, here, there, mindis, **kw)
rp.Body.intersect = intersect

# Searching on several threads hands back a plain dict where one thread hands
# back a Bunch, and one protocol reads it by attribute.
import rpxdock.search.basic as basic
_threads = basic.evaluate_positions_executor
def in_threads(*a, **kw):
    scores, extra = _threads(*a, **kw)
    return scores, Bunch(extra, _strict=False)
basic.evaluate_positions_executor = in_threads

# The frames of the one three-component sheet are written for a single dock and
# asked for with all of them, to say which docks are the same. Compared where they
# are, instead.
_symframes = rp.geom.symframes
def symframes(sym, pos=None, *a, **kw):
    if sym == "P6_632" and pos is not None and pos.ndim == 4:
        return np.eye(4).reshape(1, 4, 4)
    return _symframes(sym, pos, *a, **kw)
rp.geom.symframes = symframes

# Copying a body into its oligomer drops the options it was read with, so the
# residues either side of one that does not take part are left out one at a time
# in a search with no symmetry and four at a time in a search with it -- and the
# same interface scores a quarter less. One rule, the documented one.
_select = rp.Body._select_positions
def select(self, ignored_aas, exclude_residue_neighbors=1, **kw):
    return _select(self, ignored_aas, exclude_residue_neighbors=1, **kw)
rp.Body._select_positions = select

# `get_spec` has no branch for three components, so O432 is taken for a pair.
_get_spec = dock.get_spec
dock.get_spec = lambda arch: (rp.search.DockSpec3CompCage(arch)
                              if arch in ("O432", "I532") else _get_spec(arch))

# The first stage tries every starting position there is, all at once. Three
# components at the default radii is a hundred and twenty million of them.
LEVELS = [0]
_expand = hierarchical.expand_samples
def expand(iresl, sampler, indices=None, scores=None, beam_size=None, **kw):
    if iresl == 0:
        LEVELS[0] += 1
        count = int(sampler.size(0))
        limit = int(request["limit"])
        if count > limit:
            die("this search starts from %s positions and this machine's memory allows about "
                "%s. Narrow it: give each component a smaller range of radii, hold the flips, "
                "or use fewer components." % (format(count, ","), format(limit, ",")))
        say("searching, stage 1 of 5: %s starting positions" % format(count, ","))
    else:
        say("searching, stage %d of 5" % (iresl + 1))
        if scores is not None and not np.any(scores > 0):
            die("nothing survived stage %d of the search: every arrangement either clashes or "
                "puts no scorable residues within reach of each other. The table in use scores "
                "%s only, so a surface with none of those facing out has nothing to dock with."
                % (iresl, request["scores_only"]))
    return _expand(iresl, sampler, indices, scores, beam_size=beam_size, **kw)
hierarchical.expand_samples = expand

# ---- the options, through upstream's own parser

argv = ["--architecture", ARCH, "--hscore_files", run["table"],
        "--hscore_data_dir", request["tables"], "--output_prefix", request["work"] + "/dock_",
        "--loglevel", "WARNING", "--quiet", "--suppress_dump_results", "--ncpu", "1",
        "--beam_size", str(run["beam"]), "--max_bb_redundancy", str(run["redundancy"]),
        "--score_only_ss", run["scoreSs"], "--weight_ncontact", str(run["weightContacts"]),
        "--weight_rpx", str(run["weightRpx"]), "--function", run["function"],
        "--iface_summary", run["summary"], "--max_longaxis_dot_z", str(run["flatness"]),
        "--max_delta_h", str(run["maxDeltaH"]), "--max_trim", str(run["maxTrim"]),
        "--trim_direction", run["trimEnds"], "--ignored_aas", run["ignoredAas"]]
if run["terminiDistance"]:
    argv += ["--termini_max_dist", str(run["terminiDistance"])]
if PROTOCOL == "cyclic" and run["flat"]:
    argv += ["--limit_rotation_to_z"]
for index, body in enumerate(request["bodies"]):
    argv += ["--inputs%d" % (index + 1), body["path"]]
    if body.get("allowed"):
        name = "%s/allowed%d.txt" % (request["work"], index + 1)
        with open(name, "w") as out:
            out.write(" ".join(str(n) for n in body["allowed"]))
        argv += ["--allowed_residues%d" % (index + 1), name]
if PROTOCOL not in ("cyclic", "stack", "pair"):
    argv += ["--flip_components"] + ["1" if b["flip"] else "0" for b in request["bodies"]]
if run.get("clashDistances"):
    argv += ["--clash_distances"] + [str(v) for v in run["clashDistances"]]
if PROTOCOL == "stack":
    # At upstream's ten angstroms and thirty degrees the first stage has one
    # radius to try, every ring at it overlaps, and nothing is left to refine.
    argv += ["--cart_resl", "5", "--ori_resl", "25"]
if request["bounds"]:
    argv += ["--cart_bounds"] + [str(v) for pair in request["bounds"] for v in pair]
kw = rp.options.get_cli_args(argv)
kw.executor = concurrent.futures.ThreadPoolExecutor(max(1, int(request["threads"])))

GRID = {}


def widen(build, steps):
    """The finest starting grid that fits, from the steps allowed. A search that
    starts from more positions than there is memory for is not slow, it is the
    machine in swap."""
    for step in steps:
        count = int(build(step).size(0))
        if count <= int(request["limit"]):
            break
    GRID.update(step=step, positions=count, widened=step != steps[0])
    return step


if PROTOCOL == "pair":
    low = [b[0] for b in request["bounds"]]
    high = [b[1] for b in request["bounds"]]
    kw.cart_resl = widen(lambda step: rp.sampling.XformHier_f4(
        low, high, [max(1, int((h - l) / step)) for l, h in zip(low, high)], kw.ori_resl),
        (10.0, 12.0, 15.0, 18.0))
elif PROTOCOL == "cage" and len(NFOLD) > 1 or PROTOCOL == "layer" or (
        PROTOCOL == "dihedral" and len(NFOLD) > 1):
    here = dock.get_spec(ARCH.upper())
    kw.resl = kw.angresl = widen(lambda step: rp.sampling.hier_multi_axis_sampler(
        here, **kw.sub(resl=step, angresl=step)), (10.0, 12.0, 15.0, 18.0, 20.0))

say("loading the %s score tables" % run["table"])
began = time.time()
hscore = rp.RpxHier(kw.hscore_files, **kw)
loaded = time.time() - began

try:
    bodies = [rp.Body(body["path"], allowed_res=allowed, **kw)
              for body, allowed in zip(request["bodies"],
                                       (kw.allowed_residues1, kw.allowed_residues2,
                                        kw.allowed_residues3))
              for allowed in allowed[:1]]
except AssertionError as error:
    if "all loops" in str(error):
        die("one of these structures has no helix and no strand in it, so there is nothing to "
            "pack against")
    die(str(error) or "no residue of one of these structures can be scored. The table in use "
        "scores %s only, with proline, glycine and cysteine left out." % request["scores_only"])

# ---- the search

arch = ARCH.upper()
began = time.time()
spec = None
if PROTOCOL == "score":
    result = None
elif PROTOCOL == "cyclic":
    result = dock.dock_cyclic(hscore, stack=False, **kw)
elif PROTOCOL == "stack":
    result = dock.dock_cyclic(hscore, stack=True, **kw)
elif PROTOCOL == "pair":
    result = dock.dock_asym(hscore, **kw)
elif PROTOCOL == "plug":
    # Upstream's command line docks a finished oligomer into the hole; its
    # library builds the plug out of copies of a monomer, which is the point.
    hole = rp.Body(request["bodies"][1]["path"], sym="C%d" % NFOLD[1],
                   allowed_res=kw.allowed_residues2[0], **kw)
    result = rp.concat_results([rp.search.make_plugs(
        bodies[0], hole, hscore, rp.hier_search,
        rp.search.plug.plug_get_sample_hierarchy(bodies[0], hole, hscore), **kw)])
elif PROTOCOL == "axle":
    # Upstream's own, with the axial range as a setting: theirs is 0 to 100,
    # which never looks below the starting position.
    spec = dock.get_spec(arch)
    low, high = request["bounds"][0]
    every = NFOLD[0] * NFOLD[1] // int(np.gcd(NFOLD[0], NFOLD[1]))
    turn = rp.sampling.hier_axis_sampler(every, lb=low, ub=high, resl=5, angresl=5,
                                         axis=[0, 0, 1], flipax=[0, 1, 0],
                                         flip_components=[bool(request["bodies"][1]["flip"])])
    hold = rp.sampling.ZeroDHier([np.eye(4), hm.hrot([1, 0, 0], 180)]
                                 if request["bodies"][0]["flip"] else [np.eye(4)])
    result = rp.concat_results([rp.search.make_multicomp(
        bodies, spec, hscore, rp.hier_search, rp.sampling.CompoundHier(hold, turn), **kw)])
elif PROTOCOL == "layer":
    spec = dock.get_spec(arch)
    result = dock.dock_layer(hscore, **kw)
elif len(NFOLD) == 1:
    spec = dock.get_spec(arch)
    result = dock.dock_onecomp(hscore, **kw)
else:
    spec = dock.get_spec(arch)
    result = dock.dock_multicomp(hscore, **kw)
searched = time.time() - began

# ---- where every copy of every body goes

EYE = np.eye(4)
ASU = [np.asarray(b.coord[:b.asym_body.nres, :, :], dtype="f8") for b in bodies]


def turns(n, axis):
    return [np.asarray(hm.hrot(axis, 360.0 * k / n)).reshape(4, 4) for k in range(n)]


def placements(x):
    """For each body: every position it takes, the first being its own, and how
    many of them are the oligomer it came in as."""
    if PROTOCOL == "score":
        return [(turns(NFOLD[i], [0, 0, 1]), NFOLD[i]) for i in range(len(bodies))]
    if PROTOCOL == "cyclic":
        return [([f @ x for f in turns(int(arch[1:]), [0, 0, 1])], 1)]
    if PROTOCOL == "stack":
        frames = turns(int(arch[1:].replace("STACK", "")), [0, 0, 1])
        return [([f @ y for y in x for f in frames], 1)]
    if PROTOCOL == "pair":
        return [([x], 1), ([EYE], 1)]
    if PROTOCOL == "plug":
        frames = turns(NFOLD[1], [0, 0, 1])
        return [([f @ x for f in frames], 1), (frames, NFOLD[1])]
    xs = x if x.ndim == 3 else x[None]
    axes = [np.asarray(a, dtype="f8")[:3] for a in np.atleast_2d(spec.axis)]
    seats = [x1 @ np.asarray(hm.align_vector([0, 0, 1], a)).reshape(4, 4)
             for x1, a in zip(xs, axes)]
    own = [turns(n, a) for n, a in zip(NFOLD, axes)]
    if PROTOCOL == "axle":
        return [([r @ s for r in o], n) for s, o, n in zip(seats, own, NFOLD)]
    if PROTOCOL == "layer":
        # One patch of the sheet: the first component's oligomer, every
        # oligomer around it, and every oligomer around those.
        centre = [np.array([s[0, 3], s[1, 3], 0.0]) for s in seats]
        rings = [[np.asarray(hm.hrot([0, 0, 1], 360.0 * k / n, center=c)).reshape(4, 4)
                  for k in range(n)] for n, c in zip(NFOLD, centre)]
        frames = [a @ b @ c for a in rings[0] for b in rings[1]
                  for c in (rings[0] if len(rings) == 2 else rings[2])]
        out = []
        for i, seat in enumerate(seats):
            first = [r @ seat for r in rings[i]]
            rest = [f @ q for f in frames for q in first]
            out.append((distinct(first + rest, ASU[i]), NFOLD[i]))
        return out
    # Not `symframes(spec.sym)`: for a two-component dihedral that is "D32", which
    # it reads as thirty-two-fold.
    group = arch[:2] if arch[0] == "D" else arch[0]
    frames = [np.asarray(f, dtype="f8").reshape(4, 4) for f in rp.geom.symframes(group)]
    out = []
    for i, seat in enumerate(seats):
        first = [r @ seat for r in own[i]]
        copies = distinct(first + [f @ seat for f in frames], ASU[i])
        if len(copies) != len(frames):
            die("%s should put %d copies of component %d in the assembly and came to %d, so "
                "this build would be drawing the wrong thing" % (arch, len(frames), i + 1,
                                                                 len(copies)))
        out.append((copies, NFOLD[i]))
    return out


def distinct(xforms, coords):
    """Each position once. Told apart by where two atoms land, since a centre of
    mass on a symmetry axis does not move."""
    probe = np.array([coords[0, 1], coords[len(coords) // 2, 1], coords[-1, 1]])
    seen, out = [], []
    for x in xforms:
        here = (x @ probe.T).T[:, :3]
        if any(np.abs(here - other).max() < 0.5 for other in seen):
            continue
        seen.append(here)
        out.append(x)
    return out


# ---- what the interface is, measured here rather than taken from the search

BACKBONE = 4


def measure(sets, trims):
    beta, spine, owner = [], [], []
    for i, (copies, own) in enumerate(sets):
        keep = slice(trims[i][0], trims[i][1] + 1)
        stub = np.asarray(bodies[i].stub[:bodies[i].asym_body.nres][keep], dtype="f8")[:, :, 3]
        back = ASU[i][keep][:, :BACKBONE].reshape(-1, 4)
        for k, x in enumerate(copies):
            beta.append((x @ stub.T).T[:, :3])
            spine.append((x @ back.T).T[:, :3])
            owner.append((i, k, k < own))
    index = {(i, k): n for n, (i, k, _) in enumerate(owner)}
    sizes = [np.linalg.norm(b - b.mean(0), axis=1).max() for b in spine]
    middles = [b.mean(0) for b in spine]
    contacts, clashes, closest = 0, 0, 1e9
    marks = [set() for _ in sets]
    touching = [set() for _ in sets]
    seen_by = [0] * len(sets)
    for i in range(len(sets)):
        n = index[(i, 0)]
        for m, (j, k, mine) in enumerate(owner):
            if m == n or (j == i and mine and sets[i][1] > 1):
                continue
            if np.linalg.norm(middles[n] - middles[m]) > sizes[n] + sizes[m] + 10:
                continue
            gap = np.linalg.norm(spine[n][:, None] - spine[m][None], axis=-1)
            closest = min(closest, float(gap.min()))
            clashes += int((gap < 3.0).sum())
            near = np.linalg.norm(beta[n][:, None] - beta[m][None], axis=-1) < 8.0
            if near.any():
                contacts += int(near.sum())
                marks[i].update(int(r) + trims[i][0] for r in np.nonzero(near.any(1))[0])
                touching[j].add(k)
                if j == i:
                    touching[i].add(0)
    return {"contacts": contacts, "clashes": clashes,
            "closest": round(closest, 2) if closest < 1e8 else None,
            "interface": [sorted(m) for m in marks],
            "touching": [sorted(t) for t in touching]}


def listed(x):
    return [[round(float(v), 6) for v in row] for row in np.asarray(x).reshape(4, 4)[:3]]


out = {"grid": GRID, "seconds": round(searched, 1), "loadSeconds": round(loaded, 1),
       "ss": ["".join(b.ss[:b.asym_body.nres]) for b in bodies],
       "scorable": [int(b.asym_body.which_cen.sum()) for b in bodies], "docks": []}

if PROTOCOL == "score":
    say("scoring the interface as it stands")
    hosts = [rp.Body(b["path"], sym="C%d" % n, **kw) if n > 1 else body
             for b, n, body in zip(request["bodies"], NFOLD, bodies)]
    pairs, seat = [], np.eye(4).reshape(1, 4, 4)
    for i in range(len(hosts)):
        for j in range(i):
            total = [float(hscore.scorepos(hosts[j], hosts[i], seat, seat, -1, wts=w)[0])
                     for w in (kw.wts, kw.wts.sub(rpx=1, ncontact=0),
                               kw.wts.sub(rpx=0, ncontact=1))]
            pairs.append({"pair": [j, i], "score": total[0], "rpx": total[1],
                          "ncontact": total[2]})
    sets = placements(None)
    trims = [(0, len(a) - 1) for a in ASU]
    out["docks"].append({"score": sum(p["score"] for p in pairs),
                         "rpx": sum(p["rpx"] for p in pairs),
                         "ncontact": sum(p["ncontact"] for p in pairs), "pairs": pairs,
                         "copies": [[listed(x) for x in c] for c, _ in sets],
                         "own": [n for _, n in sets], "trim": [list(t) for t in trims],
                         **measure(sets, trims)})
    out["considered"] = 1
    out["scores"] = []
else:
    data = result.data if hasattr(result, "data") else result
    scores = np.asarray(result.scores.data, dtype="f8")
    xforms = np.asarray(result.xforms.data, dtype="f8")
    order = np.argsort(-scores)
    order = [int(i) for i in order if scores[i] > 0]
    out["considered"] = len(order)
    out["scores"] = [round(float(scores[i]), 3) for i in order[:500]]
    say("measuring the best %d of %d" % (min(len(order), int(request["keep"])), len(order)))
    lower = np.asarray(data["reslb"]) if "reslb" in data else None
    upper = np.asarray(data["resub"]) if "resub" in data else None
    dropped, spare, met = 0, [], set()
    for i in order[:20 * int(request["keep"])]:
        if len(out["docks"]) >= int(request["keep"]):
            break
        sets = placements(xforms[i])
        trims = [(0, len(a) - 1) for a in ASU]
        if int(run["maxTrim"]) > 0 and lower is not None:
            low, high = np.atleast_1d(lower[i]), np.atleast_1d(upper[i])
            for c in range(min(len(trims), len(low))):
                trims[c] = (int(low[c]), int(high[c]))
        found = measure(sets, trims)
        # Flipping both components is turning the whole thing over, and comes
        # back as a second dock with the same numbers.
        same = (round(float(scores[i]), 2), found["contacts"], found["closest"])
        if same in met:
            continue
        met.add(same)
        entry = {"score": float(scores[i]),
                 "copies": [[listed(x) for x in c] for c, _ in sets],
                 "own": [n for _, n in sets], "trim": [list(t) for t in trims], **found}
        # A stack's own columns are evaluated on a transform composed twice.
        for key in () if PROTOCOL == "stack" else ("rpx", "ncontact", "tot_plug", "tot_hole"):
            if key in data:
                entry[key] = float(np.asarray(data[key])[i])
        if os.environ.get("PROTEINCAD_RPXDOCK_CHECK"):
            entry["model"] = i
        if found["clashes"] and not run["keepClashes"]:
            dropped += 1
            spare.append(entry)
            continue
        out["docks"].append(entry)
    out["dropped"] = dropped
    # Every one of them clashing is an answer, and an empty list would not be.
    if not out["docks"]:
        out["docks"] = spare[:int(request["keep"])]

json.dump(out, open(request["out"], "w"))
say("done")
'''


class RpxDockGenerator(Generator):
    """Docking. One process, no GPU; the tables are most of the cost of starting."""

    name = "dock"

    def __init__(self, python: str = "", tables: str = ""):
        self.python = str(python or RPXDOCK_PYTHON)
        self.tables = str(tables or RPXDOCK_TABLES_DIR)
        self.found: dict = {}
        self._problems: list | None = None

    def problems(self) -> list:
        """Is the program here. Cached: it is an import of a compiled package."""
        if self._problems is None:
            self._problems = self._check()
        return self._problems

    def installed(self) -> list:
        """The cheap half, for a server's startup: is there anything to probe?"""
        if not Path(self.python).exists():
            return [f"no RPXDock interpreter at {self.python}. Build one with "
                    "`python3 colab_worker.py setup --only rpxdock`."]
        if not any(dock_table_here(name, self.tables) for name in RPXDOCK_TABLES):
            return [f"no score table in {self.tables}. `setup --only rpxdock` fetches "
                    f"{RPXDOCK_DEFAULT_TABLE}, {human(RPXDOCK_TABLES[RPXDOCK_DEFAULT_TABLE]['bytes'])}."]
        return []

    def _check(self) -> list:
        if not Path(self.python).exists():
            return self.installed()
        try:
            done = subprocess.run([self.python, "-c", RPXDOCK_PROBE], capture_output=True,
                                  text=True, timeout=300, env=rpxdock_environment())
        except Exception as error:
            return [f"could not check RPXDock: {error}"]
        for line in reversed((done.stdout or "").splitlines()):
            if line.startswith("RPXDOCK "):
                self.found = json.loads(line[8:])
                break
        else:
            return [f"{self.python} could not be asked about RPXDock: "
                    + (done.stderr or done.stdout or "no output").strip()[-300:]]
        if self.found.get("problem"):
            return [self.found["problem"][:400]
                    + " — run: python3 colab_worker.py setup --only rpxdock"]
        return []

    def diagnose(self) -> dict:
        problems = self.problems()
        return {"rpxdock": RPXDOCK_COMMIT[:12], "versions": dict(self.found),
                "weights": [name for name in RPXDOCK_TABLES if dock_table_here(name, self.tables)],
                "problems": problems}

    def generate(self, spec, job):
        problems = self.problems()
        if problems:
            job["error"] = "cannot run RPXDock here:\n" + "\n".join("  ! " + p for p in problems)
            return
        plan = dock_plan(spec)
        if plan["problems"]:
            job["error"] = "; ".join(plan["problems"])
            return
        run, table = plan["run"], plan["table"]
        if not dock_table_here(table["name"], self.tables):
            have = [n for n in RPXDOCK_TABLES if dock_table_here(n, self.tables)]
            job["error"] = (f"the {table['name']} score table is not in {self.tables}"
                            + (f"; {', '.join(have)} is" if have else "")
                            + ". Fetch it with `python3 colab_worker.py setup --only rpxdock "
                              f"--rpxdock-tables {table['name']}`.")
            return
        memory = dock_memory()
        if memory < table["memory"]:
            job["error"] = (f"the {table['name']} table needs about {human(table['memory'])} of "
                            f"memory and this machine has {human(memory)}.")
            return
        work = Path(tempfile.mkdtemp(prefix="proteincad_dock_"))
        try:
            answer = self.search(plan, work, job)
            if answer is not None:
                self.collect(plan, answer, job)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def search(self, plan: dict, work: Path, job):
        out = work / "out.json"
        bodies = []
        for index, body in enumerate(plan["bodies"], start=1):
            path = work / f"body{index}.pdb"
            path.write_text(body["pdb"])
            bodies.append({"path": str(path), "nfold": body["nfold"], "flip": body["flip"],
                           "allowed": body["allowed"]})
        run = dict(plan["run"], clashDistances=list(DOCK_CLASH[plan["run"]["clash"]]))
        run["maxDeltaH"] = run["maxDeltaH"] or 9999
        run["flatness"] = run["flatness"] if run["flatness"] < 1 else 1.000001
        (work / "request.json").write_text(json.dumps({
            "protocol": plan["architecture"]["mode"], "architecture": plan["architecture"]["id"],
            "bodies": bodies, "run": run, "bounds": plan["bounds"], "tables": self.tables,
            "limit": plan["limit"], "threads": max(1, min(8, os.cpu_count() or 1)),
            "keep": run["keep"], "scores_only": plan["table"]["scores"], "work": str(work),
            "out": str(out)}))
        (work / "dock.py").write_text(RPXDOCK_SCRIPT)
        job["log"] = f"rpxdock --architecture {plan['architecture']['id']} " + " ".join(
            f"--{key} {value}" for key, value in plan["run"].items() if key != "numDesigns")
        process = subprocess.Popen([self.python, str(work / "dock.py"),
                                    str(work / "request.json")], cwd=str(work),
                                   env=rpxdock_environment(work), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, bufsize=1)
        tail: list = []
        trouble = ""
        for line in process.stdout:
            line = line.rstrip()
            if line.startswith("STAGE "):
                job["stage"] = line[6:]
            elif line.startswith("PROBLEM "):
                trouble = line[8:]
            elif line:
                tail.append(line[:200])
                del tail[:-25]
            if job["cancel"]:
                process.terminate()
                process.wait()
                job["error"] = "cancelled"
                return None
        code = process.wait()
        if code == 0 and out.is_file():
            return json.loads(out.read_text())
        if trouble:
            job["error"] = trouble
        elif code in (-9, 137):
            job["error"] = ("RPXDock was killed, which means it ran out of memory. A smaller "
                            "beam, or a narrower search, is the way past it.")
        else:
            job["error"] = (f"RPXDock stopped with {code}: "
                            + (tail[-1] if tail else "it said nothing")
                            + ("\n--- last output ---\n" + "\n".join(tail[-8:]) if tail else ""))
        return None

    def collect(self, plan: dict, answer: dict, job) -> None:
        arch, scores = plan["architecture"], answer.get("scores") or []
        for rank, dock in enumerate(answer["docks"], start=1):
            pdb, info = dock_assemble(plan, dock)
            trimmed = sum(len(b["residues"]) - (high - low + 1)
                          for b, (low, high) in zip(plan["bodies"], dock["trim"]))
            site = [set(b["allowed"]) for b in plan["bodies"]]
            hit = [len({r + 1 for r in marks} & wanted)
                   for marks, wanted in zip(dock["interface"], site)]
            metrics = {
                "source": "rpxdock", "mode": arch["mode"], "architecture": arch["id"],
                "rank": rank, "score": round(dock["score"], 3),
                "considered": answer["considered"], "dropped": answer.get("dropped") or 0,
                "contacts": dock["contacts"], "clashes": dock["clashes"],
                "closest": dock["closest"],
                "interface": sum(len(m) for m in dock["interface"]),
                "interface_by_component": [len(m) for m in dock["interface"]],
                "table": plan["table"]["name"], "subunits": info["subunits"],
                "written": info["written"], "whole": info["whole"], "tied": info["tied"],
                "chains": info["chains"], "seconds": answer["seconds"],
                "helix": [round(ss.count("H") / max(1, len(ss)), 2) for ss in answer["ss"]],
                "scorable": answer["scorable"], "trimmed": trimmed, "notes": plan["notes"],
            }
            for key in ("rpx", "ncontact", "tot_plug", "tot_hole"):
                if dock.get(key) is not None:
                    metrics[key] = round(float(dock[key]), 3)
            if dock.get("pairs"):
                metrics["pairs"] = dock["pairs"]
            if any(site):
                metrics["site_touched"] = [f"{n} of {len(w)}" if w else "" for n, w in
                                           zip(hit, site)]
            if rank == 1 and len(scores) > 1:
                metrics["next"] = scores[1]
            if answer.get("grid", {}).get("widened"):
                metrics["grid"] = answer["grid"]
                metrics["notes"] = plan["notes"] + [
                    f"the search started on a {answer['grid']['step']:.0f} A / "
                    f"{answer['grid']['step']:.0f} degree grid because a finer one would not fit "
                    "in memory, which can miss docks. Narrow `radius` for a finer one."]
            metrics["reading"] = dock_reading(metrics)
            job["designs"].append({"name": f"{arch['id'].lower()}_{rank:02d}", "pdb": pdb,
                                   "metrics": metrics})
            job["progress"] = len(job["designs"])
        job["stage"] = (f"{answer['considered']} distinct docks"
                        + (f", {answer['dropped']} set aside for clashing"
                           if answer.get("dropped") else ""))


def rpxdock_environment(work=None) -> dict:
    """Offline, no user site, and one thread per library: the search brings its
    own."""
    env = dict(os.environ)
    env.update({"PYTHONNOUSERSITE": "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                "CPPIMPORT_RELEASE_MODE": "1", "PYTHONUNBUFFERED": "1",
                "MPLBACKEND": "Agg"})
    env.pop("PYTHONPATH", None)
    if work is not None:
        env["TMPDIR"] = str(work)
    return env


# ---- installing it


class HttpZip:
    """Enough of a file, over byte ranges, for zipfile to read an archive that
    is not on this disk."""

    def __init__(self, url: str, chunk: int = 1 << 20):
        self.url, self.chunk, self.at, self.buffer, self.start = url, chunk, 0, b"", 0
        request = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
        with urllib.request.urlopen(request, timeout=60) as response:
            total = response.headers.get("Content-Range", "").rpartition("/")[2]
        if not total.isdigit():
            raise SetupError(f"{url} does not answer byte ranges, so one table cannot be fetched "
                             "out of it")
        self.size = int(total)

    def seekable(self):
        return True

    def tell(self):
        return self.at

    def seek(self, offset, whence=0):
        self.at = offset + {0: 0, 1: self.at, 2: self.size}[whence]
        return self.at

    def read(self, count=-1):
        if count is None or count < 0:
            count = self.size - self.at
        count = max(0, min(count, self.size - self.at))
        if not self.start <= self.at or self.at + count > self.start + len(self.buffer):
            # A large sequential read is made in large pieces.
            want = max(count, self.chunk if not self.buffer else 8 * self.chunk)
            last = min(self.at + want, self.size) - 1
            if last < self.at:
                return b""
            request = urllib.request.Request(
                self.url, headers={"Range": f"bytes={self.at}-{last}"})
            for attempt in range(4):
                try:
                    with urllib.request.urlopen(request, timeout=120) as response:
                        self.buffer, self.start = response.read(), self.at
                    break
                except Exception:
                    if attempt == 3:
                        raise
                    time.sleep(2 ** attempt)
        begin = self.at - self.start
        out = self.buffer[begin:begin + count]
        self.at += len(out)
        return out


def fetch_rpxdock_table(name: str, into: Path, say) -> None:
    """One score table, out of upstream's archive, checked as it arrives."""
    import zipfile

    table = RPXDOCK_TABLES[name]
    where = Path(into) / name
    where.mkdir(parents=True, exist_ok=True)
    missing = []
    for part, digest in table["files"].items():
        path = where / (table["prefix"] + part)
        if path.is_file() and (not digest or hashlib.sha256(path.read_bytes()).hexdigest()
                               == digest):
            continue
        missing.append((part, digest, path))
    if not missing:
        say(f"  {name} already at {where}")
        return
    free = shutil.disk_usage(str(where)).free
    if free < table["bytes"] + 500_000_000:
        raise SetupError(f"{human(table['bytes'])} of {name} table will not fit: {where} has "
                         f"{human(free)} free, and filling a disk is worse than not having a "
                         "table. Free some space, or point --rpxdock-table-dir at another disk.")
    say(f"  fetching {name} — {human(table['bytes'])}, once")
    with zipfile.ZipFile(HttpZip(RPXDOCK_ARCHIVE)) as archive:
        for part, digest, path in missing:
            entry = f"{RPXDOCK_ARCHIVE_ROOT}{name}/{table['prefix']}{part}"
            partial = path.with_suffix(path.suffix + ".part")
            seen = hashlib.sha256()
            try:
                # zipfile checks the CRC and the length as it reads to the end.
                with archive.open(entry) as source, open(partial, "wb") as out:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        seen.update(block)
                        out.write(block)
            except Exception as error:
                partial.unlink(missing_ok=True)
                raise SetupError(f"{part} of {name}: {error}") from error
            if digest and seen.hexdigest() != digest:
                partial.unlink(missing_ok=True)
                raise SetupError(f"{part} of {name} is not the file this was written against: "
                                 f"{seen.hexdigest()[:16]}, expected {digest[:16]}")
            partial.replace(path)
            say(f"    {part} ({human(path.stat().st_size)})")


def unpack_package(url: str, package: str, into: Path, skip=()) -> None:
    """One package out of a repository's tarball, without its test data."""
    import tarfile

    target = Path(into) / package
    if target.exists():
        shutil.rmtree(target)
    with urllib.request.urlopen(url, timeout=120) as response:
        with tarfile.open(fileobj=response, mode="r|gz") as archive:
            for member in archive:
                inside = member.name.split("/", 1)[-1]
                if not member.isfile() or not inside.startswith(package + "/"):
                    continue
                if ".." in inside.split("/"):
                    continue
                # Data only: willutil imports its own test packages at the top.
                if not inside.endswith(".py") and any(part in "/" + inside for part in skip):
                    continue
                path = Path(into) / inside
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "wb") as out:
                    shutil.copyfileobj(archive.extractfile(member), out, 1 << 20)
    if not (target / "__init__.py").is_file():
        raise SetupError(f"{url} has no {package} in it")


def patch_rpxdock(package: Path, darwin: bool | None = None) -> None:
    """What the sources need to compile. Idempotent.

    Upstream vendors Eigen 3.3.3 and builds it as C++20. libc++ removed three
    things from C++20 that it uses, behind macros that put them back, and one
    line of it is a typo no compiler looked at until clang 17 and GCC 15 did.
    """
    darwin = sys.platform == "darwin" if darwin is None else darwin
    line = package / "extern" / "Eigen" / "src" / "Core" / "Transpositions.h"
    text = line.read_text()
    line.write_text(text.replace("AliasFreeProduct>(matrix.derived(), trt.derived())",
                                 "AliasFreeProduct>(matrix.derived(), trt)"))
    if not darwin:
        return
    flags = ("'-std=c++2a', '-Wno-c++11-narrowing', "
             "'-D_LIBCPP_ENABLE_CXX20_REMOVED_TYPE_TRAITS', "
             "'-D_LIBCPP_ENABLE_CXX20_REMOVED_NEGATORS', "
             "'-D_LIBCPP_ENABLE_CXX17_REMOVED_FEATURES'")
    for source in package.rglob("*.cpp"):
        text = source.read_text()
        if "'-std=c++2a'" in text and "_LIBCPP_ENABLE" not in text:
            source.write_text(text.replace("'-std=c++2a'", flags))


def setup_rpxdock(args) -> int:
    """RPXDock, in an environment of its own.

    Nothing to do with the rest of `setup`: no torch, no card, no checkout. Two
    packages out of two tarballs, a compile of about a minute, and a table.
    """
    root = Path(getattr(args, "rpxdock_root", None) or RPXDOCK_ROOT).expanduser()
    into = Path(getattr(args, "rpxdock_table_dir", None) or RPXDOCK_TABLES_DIR).expanduser()
    python = str(getattr(args, "rpxdock_python", "") or "")
    troubles: list = []

    def attempt(what, function, *arguments):
        try:
            function(*arguments)
            return True
        except SetupError as error:
            say(f"  ! {what}: {error}")
            troubles.append(f"{what}: {error}")
            return False

    say("=== RPXDock")
    if not shutil.which("c++") and not shutil.which("g++"):
        raise SetupError("RPXDock is compiled on this machine and there is no C++ compiler. On a "
                         "Mac: `xcode-select --install`. On Debian or Ubuntu: `apt install g++`.")
    if python:
        say(f"  installing into the interpreter given: {python}")
    elif (root / "env" / "bin" / "python").exists():
        python = str(root / "env" / "bin" / "python")
        say(f"  interpreter already at {python}")
    else:
        root.mkdir(parents=True, exist_ok=True)
        python = make_venv(root / "env", RPXDOCK_PYTHON_VERSION, "rpxdock", attempt, say)
    if not Path(python).exists():
        raise SetupError(f"no interpreter at {python} after making the environment")
    ensure_pip(python, say)
    attempt("rpxdock dependencies", pip, python, *RPXDOCK_DEPS)
    done = subprocess.run([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                          capture_output=True, text=True, timeout=60)
    site = Path(done.stdout.strip())
    if attempt("rpxdock", unpack_package, RPXDOCK_TARBALL, "rpxdock", site, RPXDOCK_SKIP) \
            and attempt("willutil", unpack_package, WILLUTIL_TARBALL, "willutil", site,
                        WILLUTIL_SKIP):
        patch_rpxdock(site / "rpxdock")
        say("  compiling — about a minute")

        def build():
            # Not release mode: this is the one time they are meant to be built.
            env = rpxdock_environment()
            env.pop("CPPIMPORT_RELEASE_MODE")
            script = RPXDOCK_PROBE.replace('os.environ["CPPIMPORT_RELEASE_MODE"] = "1"', "")
            made = subprocess.run([python, "-c", script], capture_output=True, text=True,
                                  timeout=1800, env=env)
            for path in site.joinpath("rpxdock").rglob(".rendered.*"):
                if path.suffix == ".o":
                    path.unlink()
            for line in reversed((made.stdout or "").splitlines()):
                if line.startswith("RPXDOCK "):
                    problem = json.loads(line[8:]).get("problem")
                    if problem:
                        raise SetupError(problem)
                    return
            errors = [l for l in (made.stderr or "").splitlines() if "error:" in l]
            raise SetupError("the build did not finish: " + (errors[0] if errors else
                                                             (made.stderr or "")[-400:]))
        attempt("build", build)
    if getattr(args, "skip_weights", False):
        say("  not fetching score tables; publish them with "
            "`deploy/aws/worker/build.sh weights rpxdock_ilv_h`")
    else:
        for name in re.split(r"[,\s]+", str(getattr(args, "rpxdock_tables", "") or
                                            RPXDOCK_DEFAULT_TABLE).strip()):
            if name not in RPXDOCK_TABLES:
                troubles.append(f"no score table called {name}: there is "
                                + ", ".join(RPXDOCK_TABLES))
                continue
            attempt(f"{name} table", fetch_rpxdock_table, name, into, say)
    engine = RpxDockGenerator(python=python, tables=str(into))
    troubles += engine.problems()
    for trouble in dict.fromkeys(troubles):
        say(f"  ! {trouble}")
    if not troubles:
        say(f"\nready: {python}")
        if sys.platform == "darwin":
            say("Start proteinCAD as usual: the `rpxdock` runner is offered when this is here.")
    return 1 if troubles else 0


class Pipeline(Generator):
    """One worker, several stages; the spec says which one it wants.

    Keeping them in one process matters: they share a GPU, and two workers would
    mean two tunnels, two tokens and two things to keep alive. Each stage checks
    its own environment, so a machine with RFdiffusion but no structure
    predictor runs backbone jobs normally and says precisely what is missing
    when asked for the rest.
    """

    def __init__(self, stages: dict):
        self.stages = stages
        self.name = "+".join(stage.name for stage in stages.values())
        self._report: dict | None = None

    @staticmethod
    def route(spec) -> str:
        """Which stage answers this job.

        Stage one has two engines and stage two has none, so the key is the kind
        except for a backbone, where it is the engine that draws it. Keeping
        RFdiffusion's route named `binder` means every spec written before there
        was a second engine still lands where it always did.
        """
        kind = (spec.get("kind") or "binder").lower()
        if kind != "binder":
            return kind
        engine = engine_of(spec)
        return "binder" if engine == DEFAULT_ENGINE else engine

    def generate(self, spec, job):
        route = self.route(spec)
        stage = self.stages.get(route)
        if stage is None:
            kind = (spec.get("kind") or "binder").lower()
            asked = (f"a backbone from {route}" if kind == "binder"
                     else f"a {kind!r} job")
            job["error"] = (f"this worker cannot run {asked}; it has: "
                            + ", ".join(sorted(self.stages))
                            + ". Restart it with --generator rfdiffusion,esm3 to serve both.")
            return
        stage.generate(spec, job)

    def report(self) -> dict | None:
        """The last full preflight, or None if none has finished. Same shape as
        diagnose(), so /health and the startup check read alike."""
        return self._report

    def diagnose(self) -> dict:
        merged: dict = {"stages": {}, "problems": []}
        for kind, stage in self.stages.items():
            if not hasattr(stage, "diagnose"):
                continue
            report = stage.diagnose()
            merged["stages"][kind] = report
            merged["problems"] += [f"{kind}: {problem}" for problem in report.get("problems", [])]
            # The environment summary the preflight prints belongs to whichever
            # stage actually probed one; the rest only report their own files.
            for key in ("python", "torch", "cuda", "cuda_build", "gpu", "dgl", "weights"):
                if key in report and key not in merged:
                    merged[key] = report[key]
        merged.setdefault("weights", [])
        self._report = merged
        return merged


def wanted_generators(value) -> list:
    """`--generator` as a list. One name, or several separated by commas.

    A list rather than a choice because the engines are not alternatives on the
    machine: a box with both sets of weights can serve both, and which one a
    design uses is the user's decision per job rather than the operator's at
    start-up.
    """
    names = [part.strip().lower() for part in str(value or "").replace(",", " ").split()]
    return [name for name in names if name] or ["echo"]


def build_generator(args) -> Generator:
    names = wanted_generators(args.generator)
    if "echo" in names:
        return EchoGenerator()

    folder = NoFolder() if args.folder == "none" else EsmFolder(
        python=args.python, model=args.esmfold_model)
    stages: dict = {}
    if "rfdiffusion" in names:
        stages["binder"] = RFdiffusionGenerator(
            args.rfdiffusion,
            python=args.python,
            extra=args.extra or [],
            binder_defaults=not args.no_binder_defaults,
        )
    if "esm3" in names:
        stages["esm3"] = Esm3Generator(
            # Its own interpreter, when it has been given one. RFdiffusion's
            # torch version is pinned hard -- DGL's wheels load libraries named
            # for the exact build they were made against -- and ESM3 has
            # requirements of its own that have no reason to agree with it.
            # Making them share an environment makes one engine's install a
            # chance to break the other; defaulting to the same interpreter
            # keeps the simple case simple, where they do happen to coexist.
            # The environment is consulted before falling back to the main
            # interpreter, because the callers are not all argparse: the
            # container builds an Arguments object by hand, and an attribute
            # missing there used to mean ESM3 was looked for in the wrong
            # environment rather than anything saying so.
            python=(getattr(args, "esm3_python", None)
                    or os.environ.get("PROTEINCAD_ESM3_PYTHON", "")
                    or args.python),
            model=getattr(args, "esm3_model", None) or ESM3_MODEL,
            # With a token the weights are never wanted: the worker calls the
            # hosted model instead, which is how a GPU box runs ESM3 without
            # the 5.5 GB cache being published to it first. Read from the
            # environment so the container needs no new argument, and empty
            # by default so an offline deployment behaves exactly as before.
            api_url=(getattr(args, "esm3_api_url", "")
                     or (ESM3_API_URL if os.environ.get("PROTEINCAD_ESM3_TOKEN") else "")),
            token=(getattr(args, "esm3_token", "")
                   or os.environ.get("PROTEINCAD_ESM3_TOKEN", "")),
        )
    if "proteina" in names:
        # Registered even when the environment is not there. The stage's own
        # `problems()` then answers with what is actually wrong -- no
        # interpreter, no checkpoints, a Turing GPU -- which is a sentence
        # somebody can act on. Leaving it unregistered produces "this worker
        # cannot run a backbone from proteina", which is true and tells them
        # nothing about why.
        stages["proteina"] = ProteinaGenerator(
            python=(getattr(args, "proteina_python", None)
                    or os.environ.get("PROTEINCAD_PROTEINA_PYTHON", "")
                    or PROTEINA_PYTHON),
            ckpts=(getattr(args, "proteina_ckpts", None)
                   or os.environ.get("PROTEINCAD_PROTEINA_CKPTS", "")
                   or PROTEINA_CKPT_ROOT),
        )
    if "rfdiffusion_aa" in names:
        # Registered on the same terms as Proteina above: whenever it is named,
        # whether or not its environment is there, because its own `problems()`
        # then says which of the four things is missing -- the checkout, the
        # submodule behind the symlink, the checkpoint, or the card -- and all
        # four are sentences somebody can act on. Leaving it unregistered
        # produces "this worker cannot run a backbone from rfdiffusion_aa",
        # which is true and useless.
        stages["rfdiffusion_aa"] = RFdiffusionAaGenerator(
            home=(getattr(args, "rfaa_home", None)
                  or os.environ.get("PROTEINCAD_RFAA_HOME", "")
                  or RFAA_HOME),
            python=(getattr(args, "rfaa_python", None)
                    or os.environ.get("PROTEINCAD_RFAA_PYTHON", "")
                    or RFAA_PYTHON),
            weights=(getattr(args, "rfaa_weights", None)
                     or os.environ.get("PROTEINCAD_RFAA_WEIGHTS", "")),
            extra=getattr(args, "extra", None) or [],
        )
    if "rfdiffusion3" in names:
        stages["rfdiffusion3"] = Rfd3Generator(
            python=(getattr(args, "rfd3_python", None)
                    or os.environ.get("PROTEINCAD_RFD3_PYTHON", "")
                    or RFD3_PYTHON),
            weights=(getattr(args, "rfd3_weights", None)
                     or os.environ.get("PROTEINCAD_RFD3_WEIGHTS", "")),
        )
    # Stage two serves whichever engine drew the backbone, so it is here as soon
    # as anything is: an ESM3 design gets its sequence checked by the same two
    # models an RFdiffusion one does, which is the only way the numbers from the
    # two engines mean the same thing.
    # Stage three, registered on the same terms and for the same reason: it
    # scores a site, and a site is a site whichever model drew the protein
    # around it. Registered even when its environment is absent, like Proteina
    # above -- its own `problems()` then names what is missing, which is a
    # sentence somebody can act on, where leaving it out produces "this worker
    # cannot run a 'placer' job" and explains nothing.
    #
    # Built before stage two because stage two takes it: a fold job can ask for
    # the site of every design it makes to be scored, and that is this engine,
    # in this process, between one design and the next.
    stages["placer"] = PlacerGenerator(
        python=(getattr(args, "placer_python", None)
                or os.environ.get("PROTEINCAD_PLACER_PYTHON", "")
                or PLACER_PYTHON),
        home=(getattr(args, "placer_home", None)
              or os.environ.get("PROTEINCAD_PLACER_HOME", "")
              or PLACER_HOME),
        weights=(getattr(args, "placer_weights", None)
                 or os.environ.get("PROTEINCAD_PLACER_WEIGHTS", "")))
    # Boltz-1, on the same terms: registered whether or not it is installed, so
    # that a job asking for it is told what is missing. Built once and shared,
    # because the probe behind `problems()` imports torch.
    boltz = BoltzModel(
        python=(getattr(args, "boltz_python", None)
                or os.environ.get("PROTEINCAD_BOLTZ_PYTHON", "") or BOLTZ_PYTHON),
        weights=(getattr(args, "boltz_weights", None)
                 or os.environ.get("PROTEINCAD_BOLTZ_WEIGHTS", "")))
    stages["predict"] = PredictGenerator(boltz)
    stages["dock"] = RpxDockGenerator(
        python=(getattr(args, "rpxdock_python", None)
                or os.environ.get("PROTEINCAD_RPXDOCK_PYTHON", "") or RPXDOCK_PYTHON),
        tables=(getattr(args, "rpxdock_table_dir", None)
                or os.environ.get("PROTEINCAD_RPXDOCK_TABLES", "") or RPXDOCK_TABLES_DIR))
    # LigandMPNN runs in RFdiffusion3's interpreter, so there is nothing to
    # install for it that is not already there for that engine but four small
    # checkpoints -- and like the other models it is registered whether or not
    # they are, so that a job which asks for it is told what is missing.
    ligandmpnn = LigandMPNN(
        python=(getattr(args, "ligandmpnn_python", None)
                or os.environ.get("PROTEINCAD_LIGANDMPNN_PYTHON", "")
                or getattr(args, "rfd3_python", None)
                or os.environ.get("PROTEINCAD_RFD3_PYTHON", "") or LIGANDMPNN_PYTHON),
        weights=(getattr(args, "ligandmpnn_weights", None)
                 or os.environ.get("PROTEINCAD_LIGANDMPNN_WEIGHTS", "")))
    stages["fold"] = FoldGenerator(ProteinMPNN(args.proteinmpnn, python=args.python),
                                   folder, placer=stages["placer"],
                                   boltz=BoltzFolder(boltz), ligandmpnn=ligandmpnn)
    return Pipeline(stages)


# ------------------------------------------------------------------- server


# A GPU is one resource, and the server hands out one job at a time -- but the
# worker answers each POST on its own thread, so a retry, a second browser tab
# or a job the app gave up on while the model kept going all put two things on
# the card at once. They do not run twice as fast; the second runs out of
# memory, and the message blames whatever it was loading rather than the job
# that was already there.
GPU = threading.Lock()


def run_job(generator: Generator, job: dict) -> None:
    if GPU.locked():
        job["stage"] = "waiting for the GPU — another job is using it"
        print(f"[proteincad] {job['stage']}", flush=True)
    with GPU:
        _run_job(generator, job)


def _run_job(generator: Generator, job: dict) -> None:
    job["status"] = "running"
    job["stage"] = "starting"
    job["started"] = time.time()
    # Written before the run rather than after, so a job that fails still says
    # which code failed it. That is the case the field exists for.
    job["worker"] = code_version()
    touch()
    try:
        generator.generate(job["spec"], job)
        # A design with no coordinates is not a design. Sending one anyway turns
        # a generator that did nothing into a job that looks finished, and the
        # first sign of trouble is an empty file failing to load minutes later,
        # named after a generator nobody remembers choosing.
        empty = [d["name"] for d in job["designs"] if not any(atom_lines(d.get("pdb") or ""))]
        job["designs"] = [d for d in job["designs"] if any(atom_lines(d.get("pdb") or ""))]
        job["progress"] = len(job["designs"])
        if empty and not job["error"]:
            job["error"] = (f"{len(empty)} of the results came back with no atoms "
                            f"({', '.join(empty[:3])}) — the generator produced nothing usable")
        if job["cancel"]:
            job["status"] = "cancelled"
        elif job["error"]:
            job["status"] = "failed"
        else:
            job["status"] = "done" if job["designs"] else "failed"
            if not job["designs"]:
                job["error"] = "the generator produced nothing"
    except Exception as error:
        job["status"] = "failed"
        job["error"] = f"{type(error).__name__}: {error}"
        import traceback
        traceback.print_exc()
    finally:
        job["finished"] = time.time()
        touch()


def make_handler(generator: Generator, token: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "proteinCAD-worker"

        def log_message(self, fmt, *args):
            sys.stderr.write("  %s\n" % (fmt % args))

        def _authorised(self) -> bool:
            if not token:
                return True
            header = self.headers.get("Authorization", "")
            return header == f"Bearer {token}"

        def _send(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if self.path == "/health":
                payload = {
                    "status": "ok",
                    "generator": generator.name,
                    # Which copy of this file is answering, so a client can
                    # tell a worker behind its own source from a broken one
                    # without running a job to find out. See code_version().
                    "worker": code_version(),
                    # For whoever is paying for the machine: is there work on
                    # the card, and how long since anyone wanted anything.
                    # Answered before the token check because the process that
                    # reads them runs on the box itself, with no token to hand.
                    "busy": busy(),
                    "idle": round(time.time() - LAST_ACTIVITY, 1),
                }
                if hasattr(generator, "report"):
                    # Whatever the background preflight has finished, possibly
                    # nothing yet. Never probes from inside the handler.
                    payload["preflight"] = generator.report()
                return self._send(payload)
            if not self._authorised():
                return self._send({"error": "unauthorised"}, 401)
            if self.path.startswith("/design/"):
                job_id = self.path.split("/")[2]
                job = JOBS.get(job_id)
                if not job:
                    return self._send({"error": "no such job"}, 404)
                touch()
                return self._send({
                    "job_id": job_id,
                    "status": job["status"],
                    "progress": job["progress"],
                    "total": job["total"],
                    "stage": job.get("stage", ""),
                    # The command the model was actually run with. There is no
                    # other way to tell a setting that was ignored from one that
                    # was applied, and a worker one version behind the panel
                    # silently ignores whatever it has not heard of.
                    "log": job.get("log", ""),
                    "error": job["error"],
                    # Which copy of this file ran it. See code_version().
                    "worker": job.get("worker", ""),
                    "designs": job["designs"],
                })
            return self._send({"error": "not found"}, 404)

        def do_POST(self):
            if not self._authorised():
                return self._send({"error": "unauthorised"}, 401)
            touch()
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"

            if self.path == "/shutdown":
                # Lets a notebook cell replace a running worker without having to
                # hunt for the process that is holding the port.
                self._send({"status": "stopping"})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return None

            if self.path.endswith("/cancel"):
                job_id = self.path.split("/")[2]
                job = JOBS.get(job_id)
                if not job:
                    return self._send({"error": "no such job"}, 404)
                job["cancel"] = True
                return self._send({"status": "cancelled"})

            if self.path != "/design":
                return self._send({"error": "not found"}, 404)

            try:
                spec = json.loads(raw.decode())
            except json.JSONDecodeError as error:
                return self._send({"error": f"bad JSON: {error}"}, 400)

            job_id = uuid.uuid4().hex[:12]
            job = {
                "spec": spec, "status": "queued", "progress": 0, "stage": "queued",
                "total": int(spec.get("run", {}).get("numDesigns", 1) or 1),
                "designs": [], "error": "", "cancel": False, "created": time.time(),
            }
            with JOBS_LOCK:
                JOBS[job_id] = job
            threading.Thread(target=run_job, args=(generator, job), daemon=True).start()
            return self._send({"job_id": job_id, "status": "queued"})

    return Handler


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # `setup` is checked by hand rather than with subparsers so that the plain
    # `--port ... --generator ...` form keeps working unchanged.
    if argv and argv[0] == "setup":
        parser = argparse.ArgumentParser(prog="colab_worker.py setup",
                                         description="install the models and their dependencies")
        parser.add_argument("--rfdiffusion", default=DEFAULT_RFDIFFUSION)
        parser.add_argument("--proteinmpnn", default=DEFAULT_PROTEINMPNN)
        parser.add_argument("--python", default=os.environ.get("RFDIFFUSION_PYTHON",
                                                               sys.executable),
                            help="interpreter to install into and run the models with")
        parser.add_argument("--only",
                            choices=["all", "rfdiffusion", "fold", "esm3", "proteina",
                                     "placer", "rfaa", "rfd3", "boltz", "rpxdock",
                                     "ligandmpnn"],
                            default="all",
                            help="rfdiffusion installs backbone generation; fold installs "
                                 "sequence design and the folding check; esm3 installs the "
                                 "second backbone engine, which `all` leaves out because "
                                 "it is 5.5 GB most runs have no use for; proteina installs "
                                 "the third, in a Python of its own, and needs an Ampere GPU "
                                 "to run what it builds; placer installs stage three, which "
                                 "scores a site rather than designing one and is the only "
                                 "model here that runs without a GPU; rfaa installs "
                                 "RFdiffusionAA, the engine that designs around a ligand "
                                 "or an ion, which is a 1.3 GB checkpoint and a "
                                 "virtualenv of its own; rfd3 installs RFdiffusion3, the "
                                 "broadest engine and the only one that runs on a Mac, "
                                 "which is a 2.7 GB checkpoint and a virtualenv of its own; "
                                 "rpxdock installs docking, which needs no GPU, compiles for "
                                 "a minute and fetches a 365 MB score table; ligandmpnn installs "
                                 "the sequence designer that sees ligands: four 10 MB "
                                 "checkpoints, and RFdiffusion3's package if that is not there "
                                 "already, since it runs inside it")
        parser.add_argument("--proteina-models", default="proteina", metavar="WHICH",
                            help="which Proteina-Complexa checkpoint pairs to fetch: "
                                 + ", ".join(PROTEINA_WEIGHTS)
                                 + ", or `all`. One pair is about 6 GB; all three are 19")
        parser.add_argument("--esmfold-model", default=ESMFOLD_MODEL)
        parser.add_argument("--esm3-model", default=ESM3_MODEL)
        parser.add_argument("--esm3-python",
                            default=os.environ.get("PROTEINCAD_ESM3_PYTHON", ""),
                            help="install ESM3 into this interpreter instead, keeping it "
                                 "out of the environment RFdiffusion's torch pin owns")
        parser.add_argument("--proteina-root", default=PROTEINA_ROOT,
                            help="where Proteina-Complexa's virtualenv is built; its "
                                 "interpreter ends up at <root>/.venv/bin/python")
        parser.add_argument("--proteina-home", default=PROTEINA_HOME,
                            help="where the Proteina-Complexa checkout goes")
        parser.add_argument("--proteina-python", default="",
                            help="check this interpreter instead of the one --proteina-root "
                                 "implies")
        parser.add_argument("--proteina-ckpts", default=PROTEINA_CKPT_ROOT,
                            help="the directory the per-protocol checkpoint directories go "
                                 "in; each pair lands in <dir>/<model id>")
        parser.add_argument("--placer-home", default=PLACER_HOME,
                            help="where the PLACER checkout goes. Its weights are in it: "
                                 "61 MB, in git, BSD-licensed, so there is no separate "
                                 "download and nothing to publish")
        parser.add_argument("--placer-root", default=PLACER_ROOT,
                            help="where PLACER's virtualenv is built; its interpreter ends "
                                 "up at <root>/bin/python")
        parser.add_argument("--rfaa-home", default=RFAA_HOME,
                            help="where the RFdiffusionAA checkout goes. It is cloned "
                                 "with --recursive: the model itself is the lib/rf2aa "
                                 "submodule")
        parser.add_argument("--rfaa-root", default=RFAA_ROOT,
                            help="where RFdiffusionAA's virtualenv is built; its "
                                 "interpreter ends up at <root>/bin/python")
        parser.add_argument("--rfaa-weights", default=RFAA_WEIGHTS_DIR,
                            help="where to put RFDiffusionAA_paper_weights.pt "
                                 f"({human(RFAA_WEIGHTS_BYTES)}), or the .pt itself")
        parser.add_argument("--rfaa-python", default="",
                            help="install RFdiffusionAA into this interpreter instead of "
                                 "making one. It is never --python: its torch is pinned "
                                 "to whatever DGL has a wheel for")
        parser.add_argument("--boltz-root", default=BOLTZ_ROOT,
                            help="where Boltz-1's environment goes")
        parser.add_argument("--boltz-python", default="",
                            help="install Boltz-1 into this interpreter instead of making one")
        parser.add_argument("--boltz-weights", default=BOLTZ_WEIGHTS_DIR,
                            help="where Boltz-1's two files go")
        parser.add_argument("--rpxdock-root", default=RPXDOCK_ROOT,
                            help="where RPXDock's environment goes, under env/")
        parser.add_argument("--rpxdock-python", default="",
                            help="install RPXDock into this interpreter instead of making one")
        parser.add_argument("--rpxdock-tables", default=RPXDOCK_DEFAULT_TABLE, metavar="WHICH",
                            help="which score tables to fetch: " + ", ".join(
                                f"{name} ({human(table['bytes'])})"
                                for name, table in RPXDOCK_TABLES.items()))
        parser.add_argument("--rpxdock-table-dir", default=RPXDOCK_TABLES_DIR,
                            help="where the score tables go")
        parser.add_argument("--rfd3-root", default=RFD3_ROOT,
                            help="where RFdiffusion3's virtualenv is built; its interpreter "
                                 "ends up at <root>/bin/python")
        parser.add_argument("--rfd3-weights", default=RFD3_WEIGHTS_DIR,
                            help=f"where to put {RFD3_WEIGHTS_FILE} "
                                 f"({human(RFD3_WEIGHTS_BYTES)}), or the .ckpt itself")
        parser.add_argument("--ligandmpnn-python", default="",
                            help="interpreter LigandMPNN runs in: RFdiffusion3's, "
                                 f"{LIGANDMPNN_PYTHON} unless this says otherwise")
        parser.add_argument("--ligandmpnn-weights", default=LIGANDMPNN_WEIGHTS_DIR,
                            help="where the four LigandMPNN checkpoints go")
        parser.add_argument("--rfd3-python", default="",
                            help="install RFdiffusion3 into this interpreter instead of making "
                                 "one. It wants Python 3.12 and torch 2.11 or newer")
        parser.add_argument("--placer-python", default="",
                            help="install PLACER into this interpreter instead of making "
                                 "one. It is never --python: PLACER asks for torch "
                                 f"{PLACER_TORCH} on {PLACER_CUDA}, and the torch here is "
                                 "pinned to whatever DGL built against")
        parser.add_argument("--weights", default="core", metavar="WHICH",
                            help="which RFdiffusion checkpoints to fetch now: core (the two "
                                 "a binder run picks between), all (3.9 GB), none, or names "
                                 "from " + ", ".join(sorted(WEIGHTS)) + ". Anything not "
                                 "fetched is downloaded by the first job that needs it")
        parser.add_argument("--skip-weights", action="store_true",
                            help="do not fetch the folding weights now; the first fold job "
                                 "will spend about 8.5 GB of download on them instead")
        try:
            return run_setup(parser.parse_args(argv[1:]))
        except SetupError as error:
            print(f"\nsetup stopped: {error}", flush=True)
            return 1
        except KeyboardInterrupt:
            print("\ninterrupted", flush=True)
            return 1

    parser = argparse.ArgumentParser(description="proteinCAD GPU worker")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    parser.add_argument("--generator", default=os.environ.get("PROTEINCAD_GENERATOR", "echo"),
                        metavar="WHICH",
                        help="which backbone engines to serve: echo (a connection test and "
                             "nothing else), rfdiffusion, esm3, proteina, or several "
                             "separated by commas. Any of them also brings stage two with "
                             "it — the sequence design and folding check that turn a "
                             "backbone into a protein — and stage three, which scores a "
                             "site with PLACER. `placer` on its own serves only those two, "
                             "which is what a machine with no GPU can do")
    parser.add_argument("--rfdiffusion", default=DEFAULT_RFDIFFUSION,
                        help="path to an RFdiffusion checkout")
    parser.add_argument("--proteinmpnn", default=DEFAULT_PROTEINMPNN,
                        help="path to a ProteinMPNN checkout")
    parser.add_argument("--folder", default=os.environ.get("PROTEINCAD_FOLDER", "esmfold"),
                        choices=["esmfold", "none"],
                        help="how to check a designed sequence folds. `none` still returns "
                             "sequences, without the check")
    parser.add_argument("--esmfold-model", default=ESMFOLD_MODEL)
    parser.add_argument("--esm3-model", default=ESM3_MODEL,
                        help="which ESM3 weights to load: the open model by name, or a path "
                             "to a local copy")
    parser.add_argument("--esm3-python",
                        default=os.environ.get("PROTEINCAD_ESM3_PYTHON", ""),
                        help="interpreter to run ESM3 with, if it was installed somewhere "
                             "other than RFdiffusion's. Defaults to --python")
    parser.add_argument("--proteina-python",
                        default=os.environ.get("PROTEINCAD_PROTEINA_PYTHON", ""),
                        help="interpreter to run Proteina-Complexa with. It is never "
                             "--python: upstream wants Python 3.12 and torch 2.7 on CUDA "
                             f"12.6. Defaults to {PROTEINA_PYTHON}")
    parser.add_argument("--proteina-ckpts",
                        default=os.environ.get("PROTEINCAD_PROTEINA_CKPTS", ""),
                        help="the directory holding one subdirectory per Proteina-Complexa "
                             f"protocol. Defaults to {PROTEINA_CKPT_ROOT}")
    parser.add_argument("--placer-python",
                        default=os.environ.get("PROTEINCAD_PLACER_PYTHON", ""),
                        help="interpreter to run PLACER with. Like Proteina's it is never "
                             f"--python: PLACER asks for torch {PLACER_TORCH} on "
                             f"{PLACER_CUDA}. Defaults to {PLACER_PYTHON}")
    parser.add_argument("--placer-home",
                        default=os.environ.get("PROTEINCAD_PLACER_HOME", ""),
                        help="the PLACER checkout, which is also where its weights are. "
                             f"Defaults to {PLACER_HOME}")
    parser.add_argument("--placer-weights",
                        default=os.environ.get("PROTEINCAD_PLACER_WEIGHTS", ""),
                        help="a PLACER checkpoint other than the one in the checkout")
    parser.add_argument("--rfaa-python",
                        default=os.environ.get("PROTEINCAD_RFAA_PYTHON", ""),
                        help="interpreter RFdiffusionAA was installed into")
    parser.add_argument("--rfaa-home",
                        default=os.environ.get("PROTEINCAD_RFAA_HOME", ""),
                        help="the RFdiffusionAA checkout")
    parser.add_argument("--rfaa-weights",
                        default=os.environ.get("PROTEINCAD_RFAA_WEIGHTS", ""),
                        help="where RFDiffusionAA_paper_weights.pt is, as a directory "
                             "or as the file")
    parser.add_argument("--boltz-python",
                        default=os.environ.get("PROTEINCAD_BOLTZ_PYTHON", ""),
                        help=f"interpreter Boltz-1 was installed into. Defaults to {BOLTZ_PYTHON}")
    parser.add_argument("--boltz-weights",
                        default=os.environ.get("PROTEINCAD_BOLTZ_WEIGHTS", ""),
                        help="the directory holding Boltz-1's checkpoint and ccd.pkl")
    parser.add_argument("--rpxdock-python",
                        default=os.environ.get("PROTEINCAD_RPXDOCK_PYTHON", ""),
                        help=f"interpreter RPXDock was installed into. Defaults to "
                             f"{RPXDOCK_PYTHON}")
    parser.add_argument("--rpxdock-table-dir",
                        default=os.environ.get("PROTEINCAD_RPXDOCK_TABLES", ""),
                        help="the directory holding its score tables, one folder each")
    parser.add_argument("--ligandmpnn-python",
                        default=os.environ.get("PROTEINCAD_LIGANDMPNN_PYTHON", ""),
                        help="interpreter LigandMPNN runs in. Defaults to RFdiffusion3's, "
                             f"{LIGANDMPNN_PYTHON}, because it ships in that package")
    parser.add_argument("--ligandmpnn-weights",
                        default=os.environ.get("PROTEINCAD_LIGANDMPNN_WEIGHTS", ""),
                        help="the directory holding the four LigandMPNN checkpoints. "
                             f"Defaults to {LIGANDMPNN_WEIGHTS_DIR}")
    parser.add_argument("--rfd3-python",
                        default=os.environ.get("PROTEINCAD_RFD3_PYTHON", ""),
                        help=f"interpreter RFdiffusion3 was installed into. Defaults to "
                             f"{RFD3_PYTHON}")
    parser.add_argument("--rfd3-weights",
                        default=os.environ.get("PROTEINCAD_RFD3_WEIGHTS", ""),
                        help=f"where {RFD3_WEIGHTS_FILE} is, as a directory or as the file")
    parser.add_argument("--python", default=os.environ.get("RFDIFFUSION_PYTHON", sys.executable),
                        help="interpreter to run the models with. Defaults to this one; point it "
                             "at another environment if they were installed elsewhere. Pass "
                             "the same value to `setup`.")
    parser.add_argument("--token", default=os.environ.get("PROTEINCAD_WORKER_TOKEN", ""))
    parser.add_argument("--extra", nargs="*", help="extra arguments passed straight to run_inference.py")
    parser.add_argument("--no-binder-defaults", action="store_true",
                        help="drop the denoiser.noise_scale_* overrides, if this build rejects them")
    args = parser.parse_args(argv)

    generator = build_generator(args)
    try:
        httpd = ThreadingHTTPServer((args.host, args.port), make_handler(generator, args.token))
    except OSError as error:
        if error.errno in (48, 98):  # EADDRINUSE on macOS / Linux
            print(f"port {args.port} is already in use — an earlier worker is probably still "
                  f"running.\nStop it with:\n"
                  f"  curl -X POST -H 'Authorization: Bearer <token>' "
                  f"http://localhost:{args.port}/shutdown\n"
                  f"or:  fuser -k {args.port}/tcp")
            return 1
        raise
    httpd.daemon_threads = True
    print(f"proteinCAD worker ready on {args.host}:{args.port} using the {generator.name} generator")

    # Say up front what would make the first run fail -- but off the main thread.
    # The probe imports torch, dgl and RFdiffusion, which takes the best part of
    # a minute; doing it before serve_forever() would leave /health unanswered
    # for that long and make a healthy worker look like a dead one.
    def preflight():
        report = generator.diagnose()
        print(f"  python {report.get('python')}, torch {report.get('torch')}, "
              f"dgl {report.get('dgl')}, cuda {report.get('cuda')}"
              f"{', ' + report['gpu'] if report.get('gpu') else ''}")
        print(f"  weights: {', '.join(report['weights']) or 'NONE FOUND'}")
        for problem in report["problems"]:
            print(f"  ! {problem}")
        print("  preflight done", flush=True)

    if hasattr(generator, "diagnose"):
        print("  checking the environment in the background...", flush=True)
        threading.Thread(target=preflight, daemon=True).start()
    if not args.token:
        print("no token set: anyone who can reach this port can queue jobs")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
