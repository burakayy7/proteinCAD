# The model, and nothing else.
#
# This image carries the code and the dependency stack. It does NOT carry any
# weights: those are twelve gigabytes, they change on their own schedule, and
# keeping them in S3 is what lets a machine exist only while it is working. An
# image with them baked in would be about twenty-five gigabytes and would have
# to be rebuilt to add a checkpoint.
#
#     built:   python, torch, dgl, hydra, e3nn, transformers, the three
#              checkouts, and esm, Proteina-Complexa, PLACER and
#              RFdiffusionAA and RFdiffusion3 in
#              environments of their own; LigandMPNN is in RFdiffusion3's,
#              which ships it, and has no environment or layer of its own
#     mounted: /opt/models/RFdiffusion/models              checkpoints, ro
#              /opt/models/ProteinMPNN/vanilla_model_weights  ro
#              /models/esmfold                             folding weights, ro
#              /models/esm3                                an ESM3 hub cache, ro
#              /models/proteina[_ligand|_ame]              a ckpt pair each, ro
#              /models/rfdiffusion_aa                      one all-atom ckpt, ro
#              /models/rfdiffusion3                        one ckpt, ro
#              /models/ligandmpnn                          four 10 MB ckpts, ro, only
#                                                          for a job that names it
#              /work                                       this job, rw
#
# PLACER is the exception to the sentence at the top. Its weights are 61 MB and
# are checked into its own repository under BSD-3-Clause -- a licence whose
# copyright notice says in so many words that it covers the weights as well as
# the code -- so they come in with the clone and there is no mount for them,
# nothing in the bucket, and nothing to publish before a placer job can run.
# That is why `models_for` returns an empty list for one.
#
# ESM3 gets its own virtualenv rather than sharing this one. The torch here is
# pinned to the exact build DGL's wheels were compiled against -- they load
# libraries named for it -- so a second model's requirements resolving against
# the same environment is a chance to move torch and break RFdiffusion. The
# venv has --system-site-packages, so it costs a few megabytes rather than
# another copy of torch, and the worker is told to use it.
#
# Proteina-Complexa gets one too, and for a harder reason: it needs Python 3.12
# where this image has 3.10, and torch 2.7.0+cu126 where this has 2.x on 11.8.
# So its environment shares nothing -- its own interpreter, fetched by uv, and
# its own torch, about 6 GB of image. That is why WITH_PROTEINA exists below: a
# deployment running only the other engines can build without it and keep the
# image at seven gigabytes.
#
# The CUDA mismatch is only apparent. torch's cu126 wheels bundle the CUDA
# runtime they were built against, so what has to be new enough is the host's
# NVIDIA *driver*, not this base image -- and a 12.x driver runs both stacks.
#
# The build does not need a GPU. The dependency resolution in colab_worker.py
# probes DGL's index at build time rather than pinning a wheel here, because
# that index serves wheels it does not actually allow you to download and the
# right one depends on the torch that got installed -- which is exactly the
# problem that logic exists to solve. Repeating a pin here would go stale and
# fail in a way that names the wrong thing.

# RPXDock is compiled, and is the only thing here that is, so it is made in a stage
# of its own and the compiler stays behind. The same Ubuntu as the image below, and
# an interpreter it brings with it: it wants Python 3.12 and this has 3.10. Nothing
# in it is torch.
#
# Off with --build-arg WITH_RPXDOCK=0, which copies an empty folder.
FROM public.ecr.aws/docker/library/ubuntu:22.04 AS rpxdock
ARG WITH_RPXDOCK=1
ENV UV_PYTHON_INSTALL_DIR=/opt/rpxdock/python PIP_NO_CACHE_DIR=1
COPY proteincad/colab_worker.py /app/colab_worker.py
RUN mkdir -p /opt/rpxdock ; if [ "$WITH_RPXDOCK" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends \
          g++ python3 python3-pip ca-certificates \
      && python3 -m pip install "uv>=0.13.4" \
      ; python3 /app/colab_worker.py setup --only rpxdock --skip-weights \
           --rpxdock-root /opt/rpxdock \
      ; echo "rpxdock setup finished with $?" \
      ; chmod -R a+rX /opt/rpxdock \
      ; else echo "WITH_RPXDOCK=0; skipping RPXDock" ; fi

FROM nvidia/cuda:11.8.0-cudnn8-runtime-ubuntu22.04

# PIP_NO_CACHE_DIR is here for the image's size rather than for pip's manners.
# Every wheel pip downloads would otherwise be stored twice -- once unpacked
# into site-packages and once kept in ~/.cache/pip -- and both copies land in
# the layer that ran the install. On a stack with torch in it that is gigabytes
# of image for a cache nothing will ever read again.
#
# (Set as an ENV rather than a flag on each call so it covers every install in
# the build, including the ones colab_worker.py makes for itself. It is
# inherited at run time too, where it costs nothing: the container installs
# nothing.)
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    RFDIFFUSION_DIR=/opt/models/RFdiffusion \
    PROTEINMPNN_DIR=/opt/models/ProteinMPNN \
    USE_TF=0 \
    USE_JAX=0 \
    USE_TORCH=1 \
    TOKENIZERS_PARALLELISM=false

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-dev python3-venv git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# colab_worker.py is the whole model side of proteinCAD, unmodified: the same
# file the Colab notebook runs. Copied rather than pip-installed so that what
# runs here and what runs in a notebook are demonstrably the same bytes.
COPY proteincad/colab_worker.py /app/colab_worker.py
COPY deploy/aws/worker/model_runner.py /app/model_runner.py

# The checkouts. Small -- tens of megabytes each -- and in the image because
# the code and its dependencies belong together; only the weights are mounted.
RUN python3 -c "\
import sys; sys.path.insert(0, '/app'); \
from pathlib import Path; import colab_worker as cw; \
cw.clone(Path(cw.DEFAULT_RFDIFFUSION)); \
cw.clone(Path(cw.DEFAULT_PROTEINMPNN), cw.PROTEINMPNN_GIT, 'protein_mpnn_run.py')"

# Our additions to RFdiffusion's guiding potentials: `group_distance` and
# `group_rotation`, which let a partial-diffusion run be biased ALONG a named
# coordinate instead of only noised isotropically around its reference. They
# live in RFdiffusion's own potentials module -- a potential is a class in a
# dict there, and there is no plug-in point -- so they arrive as a patch
# applied to the clone above.
#
# `--check` first so a clone whose upstream has moved fails HERE, naming the
# file, rather than at the first job with "not one of the implemented
# potentials". See deploy/aws/worker/patches/README.md.
COPY deploy/aws/worker/patches/rfdiffusion-group-potentials.patch /tmp/
RUN cd "$RFDIFFUSION_DIR" \
    && git apply --check /tmp/rfdiffusion-group-potentials.patch \
    && git apply /tmp/rfdiffusion-group-potentials.patch \
    && python3 -c "import ast, re, sys; \
src = open('rfdiffusion/potentials/potentials.py').read(); ast.parse(src); \
reg = src[src.index('implemented_potentials = {'):]; \
sys.exit(0 if re.search(r\"'group_distance':\\s+group_distance\", reg) \
         and re.search(r\"'group_rotation':\\s+group_rotation\", reg) else 1)" \
    && echo "-- RFdiffusion potentials patched: group_distance, group_rotation"

# ProteinMPNN checks its weights into its own repository, so the clone above
# brings a copy. Removed, because the mount brings another -- and two copies of
# a weights file where only one is mounted over is exactly how a machine ends
# up running weights nobody published and nobody can name.
RUN rm -rf "$PROTEINMPNN_DIR/vanilla_model_weights" \
           "$PROTEINMPNN_DIR/soluble_model_weights" \
           "$PROTEINMPNN_DIR/ca_model_weights" \
    && mkdir -p "$PROTEINMPNN_DIR/vanilla_model_weights"

# torch, dgl and the rest, chosen by the same resolver the notebook uses.
# `setup` reports rather than raises when something is only a warning -- no GPU
# at build time is one -- so its exit code is not the check. The import below
# is: if any of these is missing or built against the wrong torch, the build
# stops here rather than at the first job.
RUN python3 /app/colab_worker.py setup --weights none --skip-weights \
        --rfdiffusion "$RFDIFFUSION_DIR" --proteinmpnn "$PROTEINMPNN_DIR" \
    ; echo "setup finished with $?"

RUN python3 -c "\
import torch, dgl, hydra, e3nn, transformers; \
print('torch', torch.__version__, '| dgl', dgl.__version__, \
      '| transformers', transformers.__version__)"

# The second engine, in its own environment for the reason given at the top.
# --system-site-packages so it reuses this image's torch and CUDA stack unless
# `esm` insists on another, in which case only this venv moves.
#
# Its own step, and allowed to fail the build: `python3 -m venv` needs
# python3-venv installed (ensurepip lives there) and says so clearly when it is
# missing. Folded into the step below -- which ends in `; echo` so that setup
# can report rather than raise -- that message would be swallowed, and the
# failure would surface two layers later as `/opt/esm3/bin/python: not found`,
# naming the symptom and not the cause.
RUN python3 -m venv --system-site-packages /opt/esm3 \
    && /opt/esm3/bin/pip install --no-cache-dir --upgrade pip

RUN python3 /app/colab_worker.py setup --only esm3 --skip-weights \
        --esm3-python /opt/esm3/bin/python \
    ; echo "esm3 setup finished with $?"

# Checked separately, and allowed to fail the build on its own terms: an image
# that cannot import esm cannot serve ESM3 jobs, and finding that out here is
# the point of having a build.
#
# The assertion is the load-bearing part. ESM3 is installed without its
# dependency list precisely so that it inherits this image's torch instead of
# fetching a second one, and `import torch` succeeding does not show that it
# did -- a duplicate inside the venv would import just as happily and cost
# gigabytes. So the provenance is checked, not the import.
RUN /opt/esm3/bin/python -c "\
import torch, esm; from esm.models.esm3 import ESM3; \
assert '/opt/esm3/' not in torch.__file__, \
    'ESM3 has its own copy of torch at ' + torch.__file__ + \
    ' -- it should be inheriting the one in this image'; \
print('esm3 venv: esm', getattr(esm, '__version__', '?'), \
      '| torch', torch.__version__, 'from', torch.__file__)"

# The third engine. Off with --build-arg WITH_PROTEINA=0, which leaves an image
# that runs the other two and fails a Proteina job with a sentence naming this
# flag rather than a stack trace.
ARG WITH_PROTEINA=1

# Where uv keeps the Python it downloads. Not its default, which is under $HOME
# -- that is /root at build time, mode 700, and the container runs as an
# ordinary uid. The venv's bin/python is a symlink into this directory, so with
# the default the interpreter would be in the image and unreadable by the only
# user that ever runs it: ENOENT on a file that is plainly there.
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    PROTEINCAD_PROTEINA_ROOT=/opt/proteina \
    PROTEINCAD_PROTEINA_HOME=/opt/Proteina-Complexa

# Made here rather than by uv, because uv only creates it when it actually
# downloads an interpreter -- and all three engine layers below end with a
# `chmod -R` that names it. With WITH_PROTEINA=0 and a system Python that
# already satisfies the version asked for, uv downloads nothing, the directory
# never appears, and the layer fails on the chmod rather than on anything to do
# with the model.
RUN mkdir -p /opt/uv-python

# Upstream's own build_uv_env.sh --minimal, fifteen minutes of wheels, run by
# `setup --only proteina`. Allowed to report rather than raise, like the ESM3
# step above; the assertion after it is what decides whether the build is good.
#
# Three things happen here that are not obvious, each for its own reason.
#
# **build-essential.** One of upstream's dependencies -- cpdb-protein 0.2.0 --
# publishes no wheel for Python 3.12 at all, so pip builds its C extension from
# source and the whole install dies on
#
#     error: [Errno 2] No such file or directory: 'cc'
#
# attributed to a package nobody asked for by name. Everything else in that
# dependency list has a cp312 wheel; this is the one that makes a compiler a
# requirement. Inside the guard, so an image built without the engine is
# unchanged.
#
# **uv by pip**, so upstream's installer never takes its own fallback path --
# curl piped into sh, which is not a thing to do unattended in a build.
#
# **The cache removal and the chmod are in THIS layer**, and that is not
# tidiness. A layer cannot reclaim space from an earlier one: an `rm -rf` of
# uv's cache in a later RUN leaves every byte of it in the image and merely
# hides it, and a `chmod -R` over six gigabytes of virtualenv rewrites all of it
# into the new layer. Either one done afterwards costs the size twice rather
# than saving it.
RUN if [ "$WITH_PROTEINA" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends build-essential \
      && rm -rf /var/lib/apt/lists/* \
      && python3 -m pip install --no-cache-dir uv \
      && python3 /app/colab_worker.py setup --only proteina --skip-weights \
           --proteina-root /opt/proteina --proteina-home /opt/Proteina-Complexa \
      ; echo "proteina setup finished with $?" \
      ; rm -rf /opt/proteina/.uv-cache /root/.cache/uv /tmp/* \
      ; chmod -R a+rX /opt/proteina /opt/uv-python /opt/Proteina-Complexa \
      ; else echo "WITH_PROTEINA=0; skipping Proteina-Complexa" ; fi

# Checked separately and fatal on its own terms, like esm above. Three things,
# because three different half-finished states all leave an importable Python:
# the interpreter has to be 3.12, the package has to be installed from the
# checkout, and its torch must be a CUDA build -- a silent fall back to the
# CPU wheel would pass an import test and then refuse every job on the GPU it
# was bought for.
#
# The config tree is checked as a file list because every job copies it; an
# image whose checkout did not land runs until the first design.
#
# Assertions only. Nothing is installed, deleted or chmodded here -- see the
# note on the step above about why a later layer is the wrong place for any of
# that. A step that only reads adds nothing to the image.
RUN if [ "$WITH_PROTEINA" = "1" ]; then \
      { /opt/proteina/.venv/bin/python -c "\
import sys, torch, proteinfoundation; \
assert sys.version_info[:2] == (3, 12), 'proteina venv is Python %d.%d' % sys.version_info[:2]; \
assert torch.version.cuda, 'proteina got a CPU-only torch: ' + torch.__version__; \
print('proteina venv:', sys.version.split()[0], '| torch', torch.__version__, \
      '| cuda', torch.version.cuda)" \
        && test -x /opt/proteina/.venv/bin/complexa \
        && test -f /opt/Proteina-Complexa/configs/search_binder_local_pipeline.yaml \
        && test -f /opt/Proteina-Complexa/configs/targets/targets_dict.yaml ; } \
      || { echo "!! Proteina-Complexa's environment is incomplete." ; \
           echo "!! The REASON is further up, in the step that printed" ; \
           echo "!!   'proteina setup finished with 1'" ; \
           echo "!! -- build_uv_env.sh prints the failing package there. This step" ; \
           echo "!! only refuses to ship an image whose third engine cannot run." ; \
           echo "!! To ship without it: docker build --build-arg WITH_PROTEINA=0" ; \
           exit 1 ; } ; \
    fi

# The fourth environment: PLACER, stage three. It scores a site rather than
# designing one -- the side chains around a residue, or the pose of a ligand
# already in the structure -- and the number it produces is the first thing in
# this image that says anything about a *side chain*.
#
# Off with --build-arg WITH_PLACER=0, which leaves an image that fails a placer
# job with a sentence naming this flag.
ARG WITH_PLACER=1

# Three X libraries, for openbabel, which PLACER and RFdiffusionAA both read
# molecules with. Its wheel carries everything its file-format plugins need
# except these -- the manylinux rules say a system has them -- and this one did
# not. The module imports without them. The formats are loaded on first use, 122
# of its 127 plugins fail to, and every read after that returns an empty molecule
# and no error: PLACER's first job on a card ended in `KeyError: 'N'`, from an
# alanine with no atoms in it.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libx11-6 libxext6 libxrender1 \
    && rm -rf /var/lib/apt/lists/*

# Its own virtualenv, for the reason given at the top about ESM3: the torch in
# this image is pinned to the exact build DGL's wheels were compiled against,
# and PLACER asks for a different one (2.3.1 on cu121, which is what upstream
# pin). NOT --system-site-packages, unlike ESM3's: the point here is a second
# torch, so inheriting the first would defeat it.
#
# "Asks for", not "gets". PLACER's pin is a preference that `resolve_dgl` is
# free to leave behind, because DGL serves no wheel at all for torch 2.3 at
# the time of writing -- so this venv may well end up holding the same torch
# as the system one, and then it is a second copy of it rather than a second
# version. Wasteful, and deliberately not optimised away: the two diverge
# again the day DGL serves 2.3.1 once more, and a --system-site-packages venv
# would have to be unpicked under exactly the conditions nobody is watching.
# Which torch it settled on is printed by the assertion below.
#
# uv makes the interpreter, because it is already in this image for Proteina
# and because PLACER's wheels want Python 3.10 -- which is what Ubuntu 22.04
# happens to ship, so this is cheap insurance rather than a requirement today.
# `setup --only placer` resolves the dgl wheel against the preferred torch
# with the same resolver RFdiffusion uses, for the same reason: DGL's index
# lists wheels its bucket will not serve.
#
# Allowed to report rather than raise, like the two engines above; the
# assertion after it is what decides whether the build is good. The cache
# removal and the chmod are in THIS layer for the reason spelled out above the
# Proteina step -- a later layer cannot reclaim space from an earlier one.
RUN if [ "$WITH_PLACER" = "1" ]; then \
      python3 -m pip install --no-cache-dir uv \
      && python3 /app/colab_worker.py setup --only placer \
           --placer-root /opt/placer --placer-home /opt/PLACER \
      ; echo "placer setup finished with $?" \
      ; rm -rf /root/.cache/uv /opt/placer/.uv-cache /tmp/* \
      ; chmod -R a+rX /opt/placer /opt/PLACER /opt/uv-python \
      ; else echo "WITH_PLACER=0; skipping PLACER" ; fi

# Checked separately and fatal on its own terms. Four things, because four
# half-finished states all leave an importable Python: the interpreter has to
# exist, dgl and openbabel have to import (they are the two that come from
# somewhere other than PyPI's ordinary index), PLACER itself has to import from
# the checkout, and the weights have to be in it.
#
# The weights are checked as a file because they are the one thing here that
# arrives by git rather than by pip: a shallow clone that failed halfway leaves
# the code and not the checkpoint, and that is an image that imports cleanly
# and then refuses every job.
RUN if [ "$WITH_PLACER" = "1" ]; then \
      { /opt/placer/bin/python -c "\
import sys; sys.path.insert(0, '/opt/PLACER'); \
import torch, dgl, se3_transformer; from openbabel import openbabel; import PLACER; \
assert sys.version_info[:2] >= (3, 10), 'placer venv is Python %d.%d' % sys.version_info[:2]; \
ob = openbabel.OBConversion(); \
missing = [f for f in ('sdf', 'pdb', 'mol2') if not ob.SetInFormat(f)]; \
assert not missing, 'openbabel cannot load %s: its plugins need libX11, libXext, libXrender' % missing; \
sys.path.insert(0, '/opt/PLACER/modules'); import pdbparser; \
ala = pdbparser.PDBParser().Parser.getRes('ALA')['res']; \
assert 'N' in ala.atoms, 'PLACER read an alanine with no atoms in it'; \
print('placer venv:', sys.version.split()[0], '| torch', torch.__version__, \
      '| dgl', dgl.__version__, '| openbabel reads', len(ala.atoms), 'atoms of ALA')" \
        && test -f /opt/PLACER/weights/PLACER_model_1.pt ; } \
      || { echo "!! PLACER's environment is incomplete." ; \
           echo "!! The REASON is further up, in the step that printed" ; \
           echo "!!   'placer setup finished with 1'" ; \
           echo "!! To ship without it: docker build --build-arg WITH_PLACER=0" ; \
           exit 1 ; } ; \
    fi

# The fifth environment: RFdiffusionAA, the all-atom fork. It is the only
# engine in this image that conditions on something that is not a protein --
# the ligand's own atoms are in the denoising, so this is the one that can
# design a binding site rather than a surface.
#
# Off with --build-arg WITH_RFAA=0, which leaves an image that fails a ligand
# job with a sentence naming this flag.
ARG WITH_RFAA=1

# Its own virtualenv, for the reason PLACER has one: a second torch, pinned to
# whatever DGL has a wheel for, which is not the torch the system environment
# settled on. Not --system-site-packages, for the same reason again.
#
# Two things here that no other engine in this image needs.
#
# The checkout is `--recursive`: upstream is a thin diffusion wrapper and the
# model itself is the `lib/rf2aa` submodule, reached through a `rf2aa` symlink
# beside the entry point. Without the submodule that symlink still exists and
# points at nothing, so the image looks complete and every job dies on
# `import rf2aa.chemical` -- which is why the assertion below imports it by
# name rather than importing the wrapper.
#
# And SE3Transformer comes from the checkout rather than from NVIDIA's
# monorepo, because RoseTTAFold-All-Atom vendors a copy and its own Dockerfile
# installs that one (`pip install -e rf2aa/SE3Transformer --no-deps`). That
# pins it to the submodule pin, which is better than pinning a branch of
# somebody else's repository.
#
# --skip-weights: the checkpoint is 1.3 GB and belongs on the mount with the
# others, not in a layer every deployment pulls whether or not it uses this
# engine. `build.sh weights rfdiffusion_aa` publishes it.
#
# Allowed to report rather than raise, like every engine above; the assertion
# after it decides whether the build is good.
RUN if [ "$WITH_RFAA" = "1" ]; then \
      python3 /app/colab_worker.py setup --only rfaa --skip-weights \
           --rfaa-root /opt/rfaa --rfaa-home /opt/rf_diffusion_all_atom \
      ; echo "rfaa setup finished with $?" \
      ; rm -rf /root/.cache/uv /opt/rfaa/.uv-cache /tmp/* \
      ; chmod -R a+rX /opt/rfaa /opt/rf_diffusion_all_atom /opt/uv-python \
      ; else echo "WITH_RFAA=0; skipping RFdiffusionAA" ; fi

# Checked separately and fatal on its own terms, like PLACER's.
#
# The load-bearing line is `import run_inference`: it is the script a job
# actually executes, so importing it imports everything a run imports -- which
# is the only thing that can honestly be asserted here. The list of named
# packages in front of it is there to make a failure *readable* (a traceback
# naming dgl is a different problem from one naming the submodule), not to be
# the check.
#
# That ordering is not a style choice. This assertion once imported only the
# obvious packages and `rf2aa.chemical`, and it passed on an image whose venv
# had no `fire` in it -- because `fire` is imported by `idealize_backbone`,
# which only the entry point pulls in. The image shipped, a job was accepted, a
# GPU booted, and the run died on its first import. The cost of that is twenty
# minutes of CodeBuild and a GPU-hour; the cost of this line is a second.
#
# `rf2aa.chemical` rather than `rf2aa`: the package directory is a symlink, so
# importing the top level succeeds against an empty submodule and the first
# real import is what fails.
#
# Importing run_inference runs nothing: `main` is `@hydra.main`-decorated and
# called only under `if __name__ == "__main__"`.
RUN if [ "$WITH_RFAA" = "1" ]; then \
      { /opt/rfaa/bin/python -c "\
import sys; sys.path.insert(0, '/opt/rf_diffusion_all_atom'); \
import torch, dgl, se3_transformer, hydra, e3nn, icecream, assertpy, fire, tqdm; \
from openbabel import openbabel; import rf2aa.chemical; \
ob = openbabel.OBConversion(); \
missing = [f for f in ('sdf', 'pdb', 'mol2') if not ob.SetInFormat(f)]; \
assert not missing, 'openbabel cannot load %s: its plugins need libX11, libXext, libXrender' % missing; \
import run_inference; \
print('rfaa venv:', sys.version.split()[0], '| torch', torch.__version__, \
      '| dgl', dgl.__version__, '| entry point imports')" \
        && test -f /opt/rf_diffusion_all_atom/run_inference.py \
        && test -f /opt/rf_diffusion_all_atom/lib/rf2aa/rf2aa/chemical.py ; } \
      || { echo "!! RFdiffusionAA's environment is incomplete." ; \
           echo "!! The REASON is further up, in the step that printed" ; \
           echo "!!   'rfaa setup finished with 1'" ; \
           echo "!! To ship without it: docker build --build-arg WITH_RFAA=0" ; \
           exit 1 ; } ; \
    fi

# RFdiffusionAA's two schedule caches, computed here so that no job has to.
#
# `diffusion.py` keeps them beside its own source -- `cached_schedules` for the
# IGSO3 tables and `schedule_cache` for the chi angle schedule -- and builds
# both paths from `__file__` with no config key to redirect them. At run time
# that directory is read-only, so the worker mounts a writable one over each,
# and a mount starts empty: without a seed every job would rebuild tables that
# are identical from one job to the next, which is a 500x1000 float table per
# sigma schedule plus half a million torch calls in a Python loop, on the clock
# of a GPU instance.
#
# Built by upstream's own code rather than by reimplementing the filenames:
# `Diffuser(**diffuser)` is the call `inference/model_runners.py` makes, and
# `get_chi_betaT(160, 0.001, 1e-3, 'cosine')` is the call `Denoise` makes with
# the constants it hardcodes. Whatever they write is what a run looks for.
#
# One thing here was checked rather than assumed, because it decides whether
# this step is worth anything at all. `Sampler.assemble_config_from_chk` runs
# BEFORE the diffuser is built and overwrites every key in the diffuser block
# with the value stored in the checkpoint, re-applying only the command-line
# overrides on top -- so the parameters that go into the cache filename come
# from the weights, not from this yaml, and a seed built from the yaml could
# have been filed under a name no run ever asks for.
#
# The published checkpoint's `config_dict['diffuser']` was read to settle it
# (the .pt is a zip, `data.pkl` is its first member at about 4.7 MB, and
# `pickletools.genops` lists the constants without unpickling anything -- so
# this cost a range request and not 1.3 GB). It agrees with base.yaml on all
# five values the IGSO3 filename is made of -- min_sigma 0.02, min_b 1.5,
# max_b 2.5, so3_schedule_type linear, and T 200 before our own override is
# re-applied -- and differs on three that are not in it (chi_type interp,
# aa_decode_steps 0, crd_scale 0.25). The chi cache's name has no config in it
# at all: `inference/utils.py` passes four literals.
#
# A future upstream bump could break that agreement, and the cost if it does
# is time: the name would not match, upstream would compute its own into the
# writable mount, and the run would be correct and slower. Nothing here can
# produce a wrong schedule, because every parameter that determines the
# contents is also in the name.
#
# Twice, for the two step counts upstream documents and this build defaults to
# (100 for a ligand, 200 for a ligand with a motif). The filename carries the
# step count, so a job asking for some other number still computes its own --
# once, into the writable mount, and the log says so.
#
# Deliberately NOT fatal, and the only build step here allowed to report and
# carry on without an assertion behind it: a missing seed costs time and
# nothing else, so it must never be the reason an otherwise good image fails to
# ship.
#
# The elapsed seconds are printed by the script rather than by `time`, because
# the shell here is dash, `time` is not one of its builtins and /usr/bin/time
# is not in this image -- so `time` in front of the command would fail the
# subshell under `set -e` and lose the seed to a fallback that still printed a
# cheerful warning. The number matters: it is the answer to "what does a step
# count other than 100 or 200 cost a job?", and it belongs in the build log
# rather than in a comment here that would go stale.
RUN if [ "$WITH_RFAA" = "1" ]; then \
      ( set -e ; cd /opt/rf_diffusion_all_atom ; \
        PYTHONPATH=/opt/rf_diffusion_all_atom /opt/rfaa/bin/python -c "\
import time; start = time.monotonic(); \
from omegaconf import OmegaConf; \
import diffusion; \
conf = OmegaConf.to_container(OmegaConf.load('config/inference/base.yaml').diffuser, resolve=True); \
diffusion.get_chi_betaT(160, 0.001, 1e-3, 'cosine'); \
[diffusion.Diffuser(**{**conf, 'T': t}) for t in (100, 200)]; \
print('seeded schedules for T=100 and T=200 in %.0f s' % (time.monotonic() - start))" ; \
        mkdir -p /opt/rfaa-schedule-cache ; \
        for d in cached_schedules schedule_cache ; do \
          mv "/opt/rf_diffusion_all_atom/$d" "/opt/rfaa-schedule-cache/$d" ; \
        done ; \
        chmod -R a+rX /opt/rfaa-schedule-cache ) \
      || echo "!! could not precompute RFdiffusionAA's schedules; jobs will \
compute them (slower, still correct)" ; \
      echo "-- RFdiffusionAA schedule seed:" ; \
      ls -l /opt/rfaa-schedule-cache/*/ 2>/dev/null || echo "   (none)" ; \
    fi

# The mount points for those two caches, empty on purpose: the worker mounts a
# writable directory over each, and the engine copies the seed above in. They
# exist in the image so that a container run by hand WITHOUT those mounts fails
# in `rfaa_prepare_cache` with a sentence about the mounts, rather than inside
# `diffusion.py` with an OSError a minute into the run.
RUN if [ "$WITH_RFAA" = "1" ]; then \
      mkdir -p /opt/rf_diffusion_all_atom/cached_schedules \
               /opt/rf_diffusion_all_atom/schedule_cache ; \
    fi

# The sixth environment: RFdiffusion3. The plainest of them all -- no checkout,
# no submodule, no DGL, no SE3Transformer. One published package.
#
# Off with --build-arg WITH_RFD3=0, which leaves an image that refuses those
# jobs with a sentence saying so.
ARG WITH_RFD3=1

# uv by pip, named here rather than inherited from Proteina's layer: this engine
# needs Python 3.12, the system's is 3.10, uv is what fetches one, and an image
# built WITH_PROTEINA=0 would otherwise not have it. The floor is upstream's: an
# older uv still trusts a certificate authority that has been withdrawn.
#
# --skip-weights: 2.7 GB belongs on the mount, not in a layer every deployment
# pulls. `build.sh weights rfdiffusion3` publishes it.
RUN if [ "$WITH_RFD3" = "1" ]; then \
      python3 -m pip install "uv>=0.13.4" \
      ; python3 /app/colab_worker.py setup --only rfd3 --skip-weights \
           --rfd3-root /opt/rfd3 \
      ; echo "rfd3 setup finished with $?" \
      ; rm -rf /root/.cache/uv /opt/rfd3/.uv-cache /tmp/* \
      ; chmod -R a+rX /opt/rfd3 /opt/uv-python \
      ; else echo "WITH_RFD3=0; skipping RFdiffusion3" ; fi

# Fatal on its own terms, like the others. `rfd3.run_inference` and `rfd3.cli`
# are what a job executes, and importing them imports everything a job imports;
# the spec parser is named because it is where the chemistry libraries come in.
#
# And one thing more than an import, because it can be had without a card: a job
# is built through upstream's own parser, which is the half of a run that reads
# the chemical component dictionary -- offline, as it will be in here -- and the
# half whose failure is otherwise a GPU boot and a model load away.
#
# LigandMPNN is asked here as well, because it is this environment's: it ships in
# the same package as `mpnn`, and what a job needs of it is that the engine
# imports and that the model builds. Built with no weights -- they are on a mount
# -- which is enough to know the architecture is in the package and constructs.
# It adds nothing to the image, so there is nothing for `WITHOUT` to leave out
# separately: shipping without RFdiffusion3 ships without it.
RUN if [ "$WITH_RFD3" = "1" ]; then \
      { /opt/rfd3/bin/python -c "\
import sys, torch, atomworks, lightning, hydra; \
import rfd3.engine, rfd3.run_inference, rfd3.cli; \
from rfd3.inference.input_parsing import DesignInputSpecification as D; \
from importlib.metadata import version; \
assert sys.version_info[:2] >= (3, 12), 'rfd3 venv is Python %d.%d' % sys.version_info[:2]; \
assert torch.version.cuda, 'this torch has no CUDA in it'; \
spec = D.safe_init(dialect=2, length='40', symmetry={'id': 'C3'}); \
built = spec.build(); \
assert len(set(built.chain_id)) == 3, 'a C3 came back as %s' % set(built.chain_id); \
from mpnn.inference_engines.mpnn import MPNNInferenceEngine; \
from mpnn.model.mpnn import LigandMPNN; \
LigandMPNN(); \
print('rfd3 venv:', sys.version.split()[0], '| torch', torch.__version__, \
      '| foundry', version('rc-foundry'), '| entry point imports and a spec builds', \
      '| LigandMPNN imports and builds')" ; } \
      || { echo "!! RFdiffusion3's environment is incomplete." ; \
           echo "!! The REASON is further up, in the step that printed" ; \
           echo "!!   'rfd3 setup finished with 1'" ; \
           echo "!! To ship without it: WITHOUT=rfd3 deploy/aws/worker/build.sh image" ; \
           exit 1 ; } ; \
    fi

# RPXDock, from the stage at the top. In this image as well as the core one because
# this is the only image the cardless machine pulls.
COPY --from=rpxdock /opt/rpxdock /opt/rpxdock
ARG WITH_RPXDOCK=1

RUN if [ "$WITH_RPXDOCK" = "1" ]; then \
      python3 -c "\
import sys; sys.path.insert(0, '/app'); import colab_worker as cw; \
engine = cw.RpxDockGenerator(python='/opt/rpxdock/env/bin/python'); \
assert not engine.problems(), engine.problems(); \
print('rpxdock:', cw.RPXDOCK_COMMIT[:12], engine.found)" \
      || { echo "!! RPXDock's environment is incomplete. The REASON is further up, in the" ; \
           echo "!! step that printed 'rpxdock setup finished with'" ; \
           echo "!! To ship without it: WITHOUT=rpxdock deploy/aws/worker/build.sh image" ; \
           exit 1 ; } ; \
    fi

# Where the mounts will be, so a missing one is an empty directory rather than
# a container that will not start.
RUN mkdir -p /models/rpxdock/ilv_h /models/rpxdock/ailv_h /opt/models/RFdiffusion/models /models/esmfold /models/esm3 \
             /models/proteina /models/proteina_ligand /models/proteina_ame \
             /models/rfdiffusion_aa /models/rfdiffusion3 /work \
    && useradd --uid 1000 --create-home --shell /usr/sbin/nologin model \
    && chown -R model:model /work

# The filesystem is read-only at run time, so everything that wants to write
# goes to /work. These are defaults; sqs_worker.py sets them again explicitly,
# because a container that is run by hand should behave the same way.
ENV HOME=/work/home \
    TMPDIR=/work/tmp \
    XDG_CACHE_HOME=/work/cache \
    TORCH_HOME=/work/cache/torch \
    MPLCONFIGDIR=/work/cache/mpl \
    PROTEINCAD_ESMFOLD_MODEL=/models/esmfold \
    PROTEINCAD_ESM3_HOME=/models/esm3 \
    PROTEINCAD_ESM3_PYTHON=/opt/esm3/bin/python \
    PROTEINCAD_PROTEINA_PYTHON=/opt/proteina/.venv/bin/python \
    PROTEINCAD_PROTEINA_CKPTS=/models \
    PROTEINCAD_PLACER_PYTHON=/opt/placer/bin/python \
    PROTEINCAD_PLACER_HOME=/opt/PLACER \
    PROTEINCAD_RFAA_PYTHON=/opt/rfaa/bin/python \
    PROTEINCAD_RFAA_HOME=/opt/rf_diffusion_all_atom \
    PROTEINCAD_RFAA_WEIGHTS=/models/rfdiffusion_aa \
    PROTEINCAD_RFAA_CACHE_SEED=/opt/rfaa-schedule-cache \
    PROTEINCAD_RFD3_PYTHON=/opt/rfd3/bin/python \
    PROTEINCAD_RFD3_WEIGHTS=/models/rfdiffusion3 \
    PROTEINCAD_RPXDOCK_PYTHON=/opt/rpxdock/env/bin/python \
    PROTEINCAD_RPXDOCK_TABLES=/models/rpxdock \
    HF_HOME=/work/cache/hf \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    CUDA_CACHE_DISABLE=1

# A sane default for anyone running this image by hand. The worker overrides
# it with --user set to its own uid, because the host account that owns the
# bind-mounted job directory is a system user and will not be 1000.
USER 1000
WORKDIR /work
ENTRYPOINT ["python3", "/app/model_runner.py"]
CMD ["/work/spec.json"]
