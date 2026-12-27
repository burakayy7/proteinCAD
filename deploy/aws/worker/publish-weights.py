#!/usr/bin/env python3
"""Put the model weights in the bucket, once, with a manifest to check them by.

    deploy/aws/worker/build.sh weights

Normally run by CodeBuild rather than by you: twelve and a half gigabytes down
and the same back up is a long evening on a domestic connection and about
forty minutes on a build host in the same region as the bucket. A run that
names one of the per-engine models is that much again -- 5.5 GB for ESM3, 7.0
for Proteina-Complexa's protein-target pair. It works fine from a laptop too,
if you would rather watch it:

    python3 -m venv .venv && . .venv/bin/activate
    pip install boto3 huggingface_hub
    python3 deploy/aws/worker/publish-weights.py --bucket proteincad-data-…

WHY THE WEIGHTS ARE IN S3 AT ALL
--------------------------------
The GPU machine is created for a job and destroyed after it, so it has no disk
that outlives anything. Keeping twelve gigabytes on a stopped instance's volume
cost sixteen dollars a month to avoid a download that takes half a minute over
a same-region link. This is that trade, made the other way round.

WHY THERE IS A MANIFEST
-----------------------
A checkpoint that is the right size and the wrong bytes loads without
complaint and produces designs that mean nothing. That is a far worse failure
than one that stops, so every file is hashed here and hashed again on the
machine before it is used.

WHAT GOES WHERE
---------------
    weights/manifest.json          sizes and SHA-256s, read by the worker
    weights/rfdiffusion/*.pt       the eight checkpoints, from the IPD
    weights/proteinmpnn/*.pt       vanilla_model_weights, from the checkout
    weights/esmfold/*              a flat snapshot of facebook/esmfold_v1
    weights/esm3/hub/*             a hub cache for the open ESM3 model (5.5 GB)
    weights/proteina/*.ckpt        Proteina-Complexa, protein target (7.0 GB)
    weights/proteina_ligand/*.ckpt the same model against a ligand (5.9 GB)
    weights/proteina_ame/*.ckpt    the motif-scaffolding checkpoint (5.9 GB)
    weights/boltz1/*               Boltz-1 and its component dictionary (3.9 GB)
    weights/boltz2/*               Boltz-2, its affinity head and mols.tar (6.2 GB; the
                                   machine unpacks the archive to another 1.9 GB on its
                                   own disk, not in the bucket)
    weights/ligandmpnn/*           LigandMPNN's four checkpoints, one per training noise (42 MB)
    weights/dynamicmpnn/*          DynamicMPNN's five checkpoints (180 MB). NOT ENOUGH ON ITS
                                   OWN: no image here has an environment that can load them,
                                   and the weights carry no licence statement of their own
    weights/prodit/*               ProDiT's two checkpoints (4.8 and 8.6 GB). REFUSED BY
                                   DEFAULT: they have no licence at all, and copying them
                                   here is a redistribution. See collect_prodit
    weights/rpxdock_ilv_h/*        RPXDock's score tables, I L V (0.4 GB)
    weights/rpxdock_ailv_h/*       the same with alanine (0.5 GB)

The three Proteina pairs are separate models here rather than one directory of
six files, and that is the difference between a binder job downloading seven
gigabytes and nineteen. Each protocol loads its own denoiser and its own
autoencoder, and the autoencoders are 4.1 GB each, so there is nothing shared
to be gained by keeping them together. Most deployments want only the first:

    deploy/aws/worker/build.sh weights proteina

The ESMFold copy is flat on purpose -- `local_dir`, not a Hugging Face cache.
transformers takes a directory in place of a repo id, so the machine mounts it
read-only and hands the path over; there is no cache layout to reconstruct, no
symlinks to lose in transit, and nothing that wants to write a lock file.

ESM3 is the one model that cannot be published that way. It resolves its own
files by repo id rather than accepting a path, so what has to arrive on the
machine is the cache it would have downloaded into. A cache is normally a tree
of symlinks into a blob store, which does not survive an upload, so the one
published here is flattened: the snapshot's links are replaced by the files they
point at and the blob store is dropped. What is left is a cache layout made of
real files, which is what the hub reads offline.

Its weights are public -- 5.5 GB over 22 files, downloadable anonymously. A
HF_TOKEN is honoured when set, because anonymous hub downloads are rate-limited
per address, but nothing here requires one.

Idempotent: anything already in the bucket at the right size with the right
hash is left alone, so re-running after a failure resumes rather than restarts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parent.parent.parent.parent
sys.path.insert(0, str(REPO))

from proteincad import colab_worker  # noqa: E402
from proteincad.colab_worker import (  # noqa: E402
    ESM3_LICENCE, ESM3_REPO, ESMFOLD_MODEL, MODELS, PROTEINMPNN_GIT, WEIGHTS,
)

PREFIX = "weights/"
CHUNK = 8 * 1024 * 1024


def say(message: str) -> None:
    print(message, flush=True)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def human(size: int) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.0f} MB"


# --------------------------------------------------------------- collecting


def open_url(url: str):
    """Open a URL, preferring HTTPS where the host offers it.

    The IPD publishes its checkpoint URLs over plain HTTP, and the manifest
    this script writes is computed from whatever was downloaded -- so a
    tampered download would produce a manifest that agrees with it perfectly.
    Hashing protects the S3 copy from corruption on the way to a GPU machine;
    it does not protect this step. Asking for HTTPS first is what does, and
    files.ipd.uw.edu answers on it.
    """
    if url.startswith("http://"):
        secure = "https://" + url[len("http://"):]
        try:
            return urllib.request.urlopen(secure, timeout=120)
        except Exception:
            say(f"      ! {secure} did not answer; falling back to plain HTTP")
    return urllib.request.urlopen(url, timeout=120)


def fetch_url(url: str, path: Path, expect: int = 0) -> None:
    """Download one file, saying how it is going. These are half a gigabyte
    each and a silent five minutes reads as a hang.

    `expect` is what makes --keep safe for the large ones. Without it the test
    for "already here" is a size floor, and a download cut off at 1.9 of 2.9
    gigabytes passes it -- so a re-run after a dropped connection keeps the
    truncated file and publishes it.
    """
    if path.is_file() and (path.stat().st_size == expect if expect
                           else path.stat().st_size > 1_000_000):
        say(f"    already here: {path.name} ({human(path.stat().st_size)})")
        return
    if path.is_file() and expect:
        say(f"    {path.name} is {human(path.stat().st_size)}, expected "
            f"{human(expect)} — fetching again")
    say(f"    fetching {path.name}")
    with open_url(url) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done, last = 0, -1
        with path.open("wb") as out:
            while True:
                block = response.read(CHUNK)
                if not block:
                    break
                out.write(block)
                done += len(block)
                # Every five per cent, on its own line. A carriage-return
                # progress bar is right in a terminal and turns into sixty
                # lines of noise in a CloudWatch log, which is where this
                # usually runs.
                share = (done * 100 // total) if total else 0
                if total and share >= last + 5:
                    last = share - share % 5
                    say(f"      {human(done)} of {human(total)}  {last}%")


def collect_rfdiffusion(into: Path) -> None:
    """The eight checkpoints, from the URLs the worker already knows."""
    into.mkdir(parents=True, exist_ok=True)
    for name, url in sorted(WEIGHTS.items()):
        fetch_url(url, into / name)


def collect_proteinmpnn(into: Path) -> None:
    """The vanilla weights, which live inside the checkout rather than on a
    download page."""
    into.mkdir(parents=True, exist_ok=True)
    if any(into.glob("*.pt")):
        say("    already here")
        return
    if not shutil.which("git"):
        raise SystemExit("git is needed to fetch ProteinMPNN's weights")
    with tempfile.TemporaryDirectory() as staging:
        say(f"    cloning {PROTEINMPNN_GIT}")
        done = subprocess.run(["git", "clone", "--depth", "1", PROTEINMPNN_GIT, staging],
                              capture_output=True, text=True)
        if done.returncode != 0:
            raise SystemExit("git clone failed:\n" + (done.stdout + done.stderr)[-800:])
        source = Path(staging) / "vanilla_model_weights"
        if not source.is_dir():
            raise SystemExit(f"no vanilla_model_weights in {PROTEINMPNN_GIT}")
        for weight in sorted(source.glob("*.pt")):
            shutil.copy2(weight, into / weight.name)
            say(f"    {weight.name} ({human(weight.stat().st_size)})")


def collect_esmfold(into: Path) -> None:
    """A flat snapshot, not a cache. See the note at the top."""
    if list(into.glob("*.safetensors")) or list(into.glob("*.bin")):
        say("    already here")
        return
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise SystemExit(
            "huggingface_hub is needed to fetch the folding weights:\n"
            "  pip install huggingface_hub")
    say(f"    downloading {ESMFOLD_MODEL} — about 8.5 GB, once")
    # `local_dir` gives real files rather than links into a blob store: this
    # directory is about to be uploaded object by object and downloaded again
    # onto a machine that has never heard of a Hugging Face cache.
    snapshot_download(
        repo_id=ESMFOLD_MODEL,
        local_dir=str(into),
        # Other frameworks' copies of the same weights, which nothing here
        # loads and which would double the download.
        ignore_patterns=["*.msgpack", "*.h5", "*.onnx"],
    )


def collect_esm3(into: Path) -> None:
    """A hub cache made of real files. See the note at the top.

    Downloaded into a cache of its own and then flattened, rather than fetched
    with `local_dir` like ESMFold: the loader on the other end looks the model
    up by repo id, and a flat directory is not something it can be pointed at.
    """
    hub = into / "hub"
    if list(hub.glob("models--*/snapshots/*/*")):
        say("    already here")
        return
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise SystemExit(
            "huggingface_hub is needed to fetch the ESM3 weights:\n"
            "  pip install huggingface_hub")
    # The id the loader will ask for, not the one written down here. The cache
    # directory is named after the id passed to snapshot_download -- a rename
    # is followed when fetching bytes but not when naming the folder -- so
    # fetching under a stale id publishes 5.5 GB into a directory the loader
    # will never look in, and the symptom is LocalEntryNotFoundError on a full
    # mount. See the note beside ESM3_REPO.
    repo = colab_worker.esm3_repo_id()
    if repo != ESM3_REPO:
        say(f"    {ESM3_REPO} now resolves to {repo}; fetching under that name")
    say(f"    downloading {repo} — about 5.5 GB, once")
    with tempfile.TemporaryDirectory() as staging:
        try:
            snapshot_download(repo_id=repo, cache_dir=staging)
        except Exception as error:
            note = str(error)
            if any(k in note.lower() for k in ("401", "403", "gated", "awaiting")):
                raise SystemExit(
                    f"the hub refused {repo}: {note[:300]}\n"
                    f"These weights were public when this was written, so that reads as the "
                    f"repo having been gated since. Check {ESM3_LICENCE}, then set HF_TOKEN "
                    f"from an account allowed to read it.") from error
            raise
        # The repo directory, links resolved into real files. `blobs` is the
        # other end of those links, so once they are files it is a second copy
        # of everything and is left behind.
        hub.mkdir(parents=True, exist_ok=True)
        for repo in Path(staging).glob("models--*"):
            shutil.copytree(repo, hub / repo.name, symlinks=False,
                            ignore=shutil.ignore_patterns("blobs", "*.lock", ".locks"))
    landed = sorted(p for p in hub.rglob("*") if p.is_file())
    if not landed:
        raise SystemExit(f"nothing landed in {hub} — the download produced no files")
    say(f"    {len(landed)} file(s), {human(sum(p.stat().st_size for p in landed))}")


def collect_proteina(model: str):
    """One Proteina-Complexa checkpoint pair, straight off NGC.

    No account, no API key and no `complexa` CLI: NGC answers these paths
    anonymously with a 302 to a signed object URL, which is what upstream's own
    env/download_startup.sh fetches with wget. Worth saying plainly, because
    "the weights are on NGC" reads like a credential path and this one is not --
    nothing new has to be configured to publish them.

    The size is checked against the one recorded in colab_worker, which is the
    only thing here that would catch NGC serving an error page as a .ckpt. The
    hash cannot: it is computed from whatever arrived.
    """
    def collect(into: Path) -> None:
        into.mkdir(parents=True, exist_ok=True)
        sizes = colab_worker.PROTEINA_WEIGHTS[model]["sizes"]
        for name, url in colab_worker.proteina_weight_urls(model).items():
            fetch_url(url, into / name, expect=sizes[name])
            landed = (into / name).stat().st_size
            if landed != sizes[name]:
                raise SystemExit(
                    f"{name} came back as {human(landed)}, and "
                    f"PROTEINA_WEIGHTS says {human(sizes[name])}. Either NGC has "
                    f"republished the checkpoint -- in which case update the size in "
                    f"colab_worker.py -- or the download did not finish. Not "
                    f"published either way: a checkpoint that is the wrong bytes "
                    f"loads without complaining.")
    return collect


def collect_rfaa(into: Path) -> None:
    """RFdiffusionAA's one checkpoint, from the IPD's own download page.

    The size is checked against the one recorded in colab_worker for the reason
    `collect_proteina` gives at length: a checkpoint that is the wrong bytes
    loads without complaining, and the hash cannot catch it because the hash is
    computed from whatever arrived.

    The licence is BSD and its notice says in so many words that it "covers
    both the source code and model weights referenced for download in the
    README", which is what makes publishing them to a bucket something this
    may do at all.
    """
    into.mkdir(parents=True, exist_ok=True)
    name = colab_worker.RFAA_WEIGHTS_FILE
    expect = colab_worker.RFAA_WEIGHTS_BYTES
    fetch_url(colab_worker.RFAA_WEIGHTS_URL, into / name, expect=expect)
    landed = (into / name).stat().st_size
    if landed != expect:
        raise SystemExit(
            f"{name} came back as {human(landed)}, and colab_worker says "
            f"{human(expect)}. Either the IPD have republished it -- in which case "
            f"update RFAA_WEIGHTS_BYTES -- or the download did not finish. Not "
            f"published either way.")


def collect_rfd3(into: Path) -> None:
    """RFdiffusion3's one checkpoint, from the address upstream's own installer
    uses, under the name that installer gives it.

    `foundry install rfd3` is the documented way and is not used: it wants the
    whole package installed to fetch one file. Size-checked like the rest. BSD,
    and the notice covers the weights.
    """
    into.mkdir(parents=True, exist_ok=True)
    name = colab_worker.RFD3_WEIGHTS_FILE
    expect = colab_worker.RFD3_WEIGHTS_BYTES
    fetch_url(colab_worker.RFD3_WEIGHTS_URL, into / name, expect=expect)
    landed = (into / name).stat().st_size
    if landed != expect:
        raise SystemExit(
            f"{name} came back as {human(landed)}, and colab_worker says "
            f"{human(expect)}. Either the IPD have republished it -- in which case "
            f"update RFD3_WEIGHTS_BYTES -- or the download did not finish. Not "
            f"published either way.")


def collect_boltz(into: Path) -> None:
    """Boltz-1's checkpoint and its chemical component dictionary.

    The hash is upstream's rather than ours: the hub states one for each file,
    at the revision the address names, so this is the one collector that can
    tell the right bytes from merely consistent ones. MIT, code and weights.
    """
    into.mkdir(parents=True, exist_ok=True)
    for name, entry in colab_worker.BOLTZ_WEIGHTS.items():
        fetch_url(entry["url"], into / name, expect=entry["bytes"])
        landed = (into / name).stat().st_size
        if landed != entry["bytes"] or sha256_of(into / name) != entry["sha256"]:
            raise SystemExit(
                f"{name} is not the file BOLTZ_WEIGHTS describes ({human(landed)}, expected "
                f"{human(entry['bytes'])}). Delete it from the staging directory and run "
                "this again. Not published.")


def collect_boltz2(into: Path) -> None:
    """Boltz-2's two checkpoints and its chemical dictionary, as an archive.

    Three files and not four: `mols.tar` is published, and the `mols/` directory
    it unpacks to is NOT. Unpacking it here would put tens of thousands of tiny
    files in the bucket and the same number of rows in the manifest, for a tree
    the machine can make for itself in a few seconds -- so the worker unpacks it
    after the download, on the writable side of the mount
    (`sqs_worker._unpack_mols`). The archive stays because upstream's downloader
    looks for it before it looks for the directory.

    `boltz2_aff.ckpt` is the affinity head and is NOT optional: `download_boltz2`
    checks for it on every run, whatever the job asked for, and a cache without
    it tries to fetch 2 GB from a container that has no network.

    Hashes are the hub's own at the pinned revision, like Boltz-1's. MIT, code
    and weights.
    """
    into.mkdir(parents=True, exist_ok=True)
    for name, entry in colab_worker.BOLTZ2_WEIGHTS.items():
        fetch_url(entry["url"], into / name, expect=entry["bytes"])
        landed = (into / name).stat().st_size
        if landed != entry["bytes"] or sha256_of(into / name) != entry["sha256"]:
            raise SystemExit(
                f"{name} is not the file BOLTZ2_WEIGHTS describes ({human(landed)}, expected "
                f"{human(entry['bytes'])}, or the hash differs). Delete it from the staging "
                "directory and run this again. Not published.")


def collect_ligandmpnn(into: Path) -> None:
    """LigandMPNN's four checkpoints, which differ in the coordinate noise each
    was trained with.

    The host serves no checksum and no revision, so the hashes are ours:
    `colab_worker.LIGANDMPNN_WEIGHTS` was written from the files as fetched on
    30 November 2026, and a file that changes under the address is noticed here,
    before it is published, rather than on a machine as a design that is
    different for no reason. MIT. It adds 42 MB to the bucket and nothing to
    either image: the model runs inside RFdiffusion3's package.
    """
    into.mkdir(parents=True, exist_ok=True)
    for name, entry in colab_worker.LIGANDMPNN_WEIGHTS.items():
        fetch_url(entry["url"], into / name, expect=entry["bytes"])
        landed = (into / name).stat().st_size
        if landed != entry["bytes"] or sha256_of(into / name) != entry["sha256"]:
            raise SystemExit(
                f"{name} is not the file LIGANDMPNN_WEIGHTS describes ({human(landed)}, "
                f"expected {human(entry['bytes'])}, or the hash differs). Either the IPD have "
                "republished it -- in which case update LIGANDMPNN_WEIGHTS -- or the download "
                "did not finish; delete it from the staging directory and run this again. "
                "Not published.")


def collect_dynamicmpnn(into: Path) -> None:
    """DynamicMPNN's five checkpoints, the multi-state sequence designer's.

    Two things differ from every other collector here, and both are stated on
    the way past rather than buried:

    **There is no sha256 to check against.** The files are committed into
    upstream's repository rather than published to a weights host, so what the
    GitHub contents API gives is the git object id --
    `sha1("blob <length>\\0" + the bytes)` -- and that is what is compared. It is
    weaker than a sha256 and it is a real hash: a file that changed under the
    address fails it. It is also the pin, since the address is a raw file on
    `main` and a branch is not a revision.

    **The weights have no licence of their own.** The repository is MIT and
    nothing upstream says the grant covers model parameters, which this does not
    settle and will not: publishing them to the bucket is a redistribution. See
    the DynamicMPNN rows in docs/noncommercial.md and docs/dynamicmpnn.md.

    Publishing these is also not enough to run anything: the model needs an
    environment that is in neither image (python 3.10, numpy 1, pyg), so a
    machine with these files and no code to read them is not a DynamicMPNN.
    """
    print("  ! DynamicMPNN's weights carry no licence statement of their own: they are "
          "committed into an MIT repository and nothing says MIT covers the parameters. "
          "This is a redistribution. See docs/noncommercial.md.")
    print("  ! and the image has no environment for them, so this alone runs nothing.")
    into.mkdir(parents=True, exist_ok=True)
    for name, entry in colab_worker.DYNAMICMPNN_WEIGHTS.items():
        fetch_url(entry["url"], into / name, expect=entry["bytes"])
        landed = (into / name).stat().st_size
        got = colab_worker.git_blob_sha1(into / name)
        if landed != entry["bytes"] or got != entry["blob"]:
            raise SystemExit(
                f"{name} is not the file DYNAMICMPNN_WEIGHTS describes ({human(landed)}, "
                f"expected {human(entry['bytes'])}; git object id {got}, expected "
                f"{entry['blob']}). The address is a raw file on a branch, so the branch has "
                "probably moved -- in which case read what changed before updating "
                "DYNAMICMPNN_WEIGHTS, because nothing in this project has ever loaded one of "
                "these files -- or the download did not finish; delete it from the staging "
                "directory and run this again. Not published.")


def collect_prodit(into: Path) -> None:
    """ProDiT's checkpoints -- and this one REFUSES, on purpose.

    Every other collector here publishes weights whose licence allows it: a BSD
    or MIT notice that names the weights, or (DynamicMPNN) files committed into
    a licensed repository. ProDiT's are neither. They are two loose objects in a
    public Google Cloud Storage bucket with **no licence file beside them and no
    sentence about them anywhere upstream** -- the repository's MIT notice
    covers "the Software and associated documentation files" and never says
    weights. So what may be done with them is not permitted, not forbidden, and
    not written down. Copying them into this project's own bucket is a
    redistribution, and this project is public.

    That is a decision for the owner and not for a build script, so the refusal
    is the default and the override is an environment variable somebody has to
    type having read the row in docs/noncommercial.md.

    There is also no sha256 to check against -- the bucket serves a CRC32C,
    which is recorded in PRODIT_WEIGHTS and is not verified here -- so the only
    check is the byte count.
    """
    if os.environ.get("PROTEINCAD_PRODIT_WEIGHTS_LICENCE_CHECKED", "").strip().lower() \
            not in ("yes", "1", "true"):
        raise SystemExit(
            "ProDiT's checkpoints have NO LICENCE. They are loose objects in a public bucket; "
            "the repository's MIT notice covers the code and never mentions weights, and "
            "nothing in the README or the paper says what may be done with them. Publishing "
            "them to this project's bucket is a redistribution of files whose terms are "
            "unstated, from a public repository.\n"
            "Read the ProDiT rows in docs/noncommercial.md, get an answer from the authors, "
            "and then, if the answer is yes, re-run with\n"
            "  PROTEINCAD_PRODIT_WEIGHTS_LICENCE_CHECKED=yes\n"
            "Nothing was published. Note that nothing in this project has ever run ProDiT or "
            "downloaded either file, so there is no hurry.")
    print("  ! publishing weights whose licence is unstated, because "
          "PROTEINCAD_PRODIT_WEIGHTS_LICENCE_CHECKED says somebody settled it. "
          "Record the answer in docs/noncommercial.md.")
    print("  ! there is no published sha256 for these: the only check is the byte count.")
    into.mkdir(parents=True, exist_ok=True)
    wanted = colab_worker.prodit_models_wanted(os.environ.get("PROTEINCAD_PRODIT_MODELS"))
    for name in wanted:
        entry = colab_worker.PRODIT_WEIGHTS[name]
        fetch_url(entry["url"], into / name, expect=entry["bytes"])
        landed = (into / name).stat().st_size
        if landed != entry["bytes"]:
            raise SystemExit(
                f"{name} is {human(landed)} and PRODIT_WEIGHTS says {human(entry['bytes'])}. "
                "Either the download did not finish -- delete it from the staging directory "
                "and run this again -- or upstream replaced the file, in which case read what "
                "changed before updating PRODIT_WEIGHTS. Not published.")


def collect_rpxdock(table: str):
    """One of RPXDock's score tables, out of the IPD's archive.

    Fetched by byte range, so this is the size of the table and not the seven
    gigabytes of the zip it is in. Every file is checked against the archive's
    own CRC and, where one is written down, a SHA-256.
    """
    def collect(into: Path) -> None:
        # The table's folder is the model's: what the worker mounts is this one.
        into.mkdir(parents=True, exist_ok=True)
        colab_worker.fetch_rpxdock_table(table, into.parent / "rpxdock-staging", print)
        for path in sorted((into.parent / "rpxdock-staging" / table).iterdir()):
            path.replace(into / path.name)
    return collect


COLLECTORS = {
    "boltz1": collect_boltz,
    "boltz2": collect_boltz2,
    "ligandmpnn": collect_ligandmpnn,
    "dynamicmpnn": collect_dynamicmpnn,
    "rfdiffusion": collect_rfdiffusion,
    "rfdiffusion_aa": collect_rfaa,
    "rfdiffusion3": collect_rfd3,
    "prodit": collect_prodit,
    "proteinmpnn": collect_proteinmpnn,
    "esmfold": collect_esmfold,
    "esm3": collect_esm3,
}

# One per proteina model id, built from the table rather than written out: the
# three differ only in which NGC model they name.
COLLECTORS.update({name: collect_proteina(name)
                   for name in colab_worker.PROTEINA_WEIGHTS})
COLLECTORS.update({model: collect_rpxdock(table)
                   for table, model in colab_worker.RPXDOCK_MODELS.items()})

# Every model the app can ask for has to be publishable. Checked here rather
# than discovered as a KeyError two gigabytes into a run: `publish` walks MODELS
# and looks each one up in this table, so an engine added to the catalogue
# without a collector takes `build.sh weights` down with it -- and it does that
# after the earlier models have already been uploaded, which reads as a broken
# bucket rather than a missing function.
_orphans = [model["id"] for model in MODELS if model["id"] not in COLLECTORS]
if _orphans:
    raise SystemExit(f"no collector for {', '.join(_orphans)} — every id in "
                     "colab_worker.MODELS needs one in COLLECTORS")
del _orphans

# What a run with nothing named publishes: the three every design needs
# whichever engine drew it.
#
# The per-engine weights are named or not fetched. That is what build.sh has
# always said and what the catalogue growing made true the hard way: ESM3 is
# 5.5 GB and the three Proteina pairs are 19 more, so "publish everything"
# became 31 GB and two hours of CodeBuild for a deployment that may be using
# one engine. A deployment is complete without them; it just cannot run that
# engine until they are published, and the engine says so by name.
CORE = ("rfdiffusion", "proteinmpnn", "esmfold")


# ---------------------------------------------------------------- uploading


def already_there(s3, bucket: str, key: str, size: int, digest: str) -> bool:
    """Is this exact file already in the bucket?

    Checked by the hash we stored beside it rather than by ETag: a multipart
    ETag is not an MD5 of the object, and comparing sizes alone is what this
    whole manifest exists to distrust.
    """
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except Exception:
        return False
    if int(head.get("ContentLength") or 0) != size:
        return False
    return (head.get("Metadata") or {}).get("sha256") == digest


def publish(bucket: str, region: str, only=None, keep=None) -> int:
    import boto3
    from boto3.s3.transfer import TransferConfig

    s3 = boto3.client("s3", region_name=region or None)
    transfer = TransferConfig(max_concurrency=16,
                              multipart_chunksize=32 * 1024 * 1024,
                              multipart_threshold=32 * 1024 * 1024)

    staging = Path(keep) if keep else Path(tempfile.mkdtemp(prefix="proteincad-weights-"))
    staging.mkdir(parents=True, exist_ok=True)
    say(f"staging in {staging}")
    if not keep:
        say("  (pass --keep DIR to reuse the downloads next time)")

    wanted = list(only) if only else list(CORE)
    manifest = {"version": 1, "models": {}}
    for model in MODELS:
        name = model["id"]
        if name not in wanted:
            continue
        say(f"\n=== {model['label']}")
        local = staging / name
        local.mkdir(parents=True, exist_ok=True)
        COLLECTORS[name](local)

        files, total = [], 0
        for path in sorted(p for p in local.rglob("*") if p.is_file()):
            if path.name.startswith("."):
                continue
            size = path.stat().st_size
            digest = sha256_of(path)
            # The path under the model's directory, not the bare filename. A
            # basename key flattens whatever the collector built -- which is
            # fine for the three collections that ARE flat, and silently fatal
            # for ESM3, whose collector exists precisely to produce a hub cache
            # tree (hub/models--org--name/snapshots/<rev>/...). Flattened, the
            # loader resolves by repo id, finds no snapshot directory, and
            # fails offline with LocalEntryNotFoundError on a full mount.
            #
            # It also lost files: two entries with the same basename in
            # different directories collapsed onto one key, so the second
            # overwrote the first and the count quietly dropped.
            relative = path.relative_to(local).as_posix()
            key = f"{PREFIX}{name}/{relative}"
            if already_there(s3, bucket, key, size, digest):
                say(f"    {relative}: already in the bucket")
            else:
                say(f"    uploading {relative} ({human(size)})")
                s3.upload_file(str(path), bucket, key, Config=transfer,
                               ExtraArgs={"Metadata": {"sha256": digest}})
            files.append({"key": key, "bytes": size, "sha256": digest})
            total += size

        if not files:
            raise SystemExit(f"nothing collected for {name}")
        manifest["models"][name] = {"label": model["label"], "bytes": total,
                                    "files": files}
        say(f"    {len(files)} file(s), {human(total)}")

    # Merged, always. Every run is a partial run now -- even the default one,
    # which publishes CORE and not the per-engine weights -- and a manifest
    # written from this run alone would tell the worker that whatever it did
    # not fetch is gone. The worker reads the manifest to decide what it can
    # download, so that is an engine disappearing from a working deployment
    # because somebody re-published ESMFold.
    try:
        existing = json.loads(
            s3.get_object(Bucket=bucket, Key=PREFIX + "manifest.json")["Body"].read())
        merged = existing.get("models") or {}
        merged.update(manifest["models"])
        manifest["models"] = merged
    except Exception:
        say("\n! no existing manifest to merge into; this one covers only "
            + ", ".join(wanted))

    s3.put_object(Bucket=bucket, Key=PREFIX + "manifest.json",
                  Body=json.dumps(manifest, indent=1).encode(),
                  ContentType="application/json")

    grand = sum(m["bytes"] for m in manifest["models"].values())
    say(f"\nmanifest written. {len(manifest['models'])} model(s), {human(grand)} "
        f"— about ${grand / 1e9 * 0.023:.2f} a month in S3.")
    if not keep:
        say(f"\nThe staging copy is still at {staging}; delete it when you are happy.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="fetch the model weights and publish them to the bucket")
    parser.add_argument("--bucket", required=True,
                        help="the stack's Bucket output")
    parser.add_argument("--region", default="",
                        help="defaults to your configured region")
    parser.add_argument("--only", nargs="*", choices=sorted(COLLECTORS),
                        help="publish just these instead of " + ", ".join(CORE)
                             + ". Every run merges into the existing manifest, so "
                               "naming one model never un-publishes another")
    parser.add_argument("--keep", metavar="DIR",
                        help="stage the downloads here instead of a temp directory, "
                             "so a second run does not fetch them again")
    args = parser.parse_args(argv)
    try:
        return publish(args.bucket, args.region, args.only, args.keep)
    except KeyboardInterrupt:
        say("\ninterrupted — re-run it; anything already uploaded is skipped")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
