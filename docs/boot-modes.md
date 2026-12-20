# Two ways to boot, and going back

## Going back

```sh
deploy/aws/boot-mode.sh classic      # one image, pulled at boot, as it always was
deploy/aws/boot-mode.sh power off    # no root helper: sudo only, as it always was
deploy/aws/boot-mode.sh              # what it is now
```

Each writes one SSM parameter. Nothing is built, nothing is deployed, and the
next machine to start uses it. That is the whole of the revert: the classic image
is still pinned at `/proteincad/image`, in a repository nothing else pushes to,
and `classic` is what a machine does whenever the switch cannot be read, no core
image is pinned, or the core image will not download.

To undo the code as well, the working tree from before any of this is kept as a
local ref (never pushed by an ordinary `git push`):

```sh
git diff refs/backup/before-boot-split -- proteincad deploy web tools docs   # what changed
git checkout refs/backup/before-boot-split -- deploy proteincad tools web docs README.md
rm deploy/aws/boot-mode.sh deploy/aws/worker/Dockerfile.core \
   docs/boltz.md docs/boot-modes.md tools/check_boltz.py
git restore --staged .
```

The second form overwrites anything edited since, so look at the diff first.

## Why

One image held every model, a machine pulled all of it, and each model added made
every boot slower. Measured on this deployment: the 9.7, 18 and 22.1 GB images
took roughly 5, 7.5 and 9 minutes from launch to ready, about 18 seconds a
gigabyte over a fixed two minutes.

| | classic | split |
|---|---|---|
| pulled at boot | everything, 22.1 GB | `core`: RFdiffusion3, ProteinMPNN, Boltz-1; **4.35 GB compressed, 13.1 GB on disk**. The next build adds RPXDock, 330 MB on disk, not measured compressed |
| power-on to ready | about 9 min | **173 s**, measured once |
| every other engine | there | the classic image, fetched by the first job that needs it |
| fold check | ESMFold | Boltz-1, so ESMFold's 8.4 GB of weights are not fetched |

**The deployment has been in `split` since 29 November 2026.** The one machine
booted that way so far recorded `start=39,disk=42,docker=43,image=163,worker=173`.

What split costs: a job for another engine on a fresh machine waits for the core
image and then the classic one, up to about two minutes more than classic. That
second pull has happened once, for a PLACER job: 452 s for the whole job, most of
it the download.

Core is small because it holds one torch. The classic image holds five.

## Measuring it

A machine writes `boot_mode` and `boot_times` into its record:
`start=39,disk=41,docker=52,image=210,worker=224`, seconds since power-on.
`GET /machine` returns both. The split column above is one boot on a `g4dn.xlarge`
in us-east-1a; a second would show the spread. `CORE_DOWNLOAD_GB` in the stack is
5, against the 4.35 that ECR reports, and it is only the figure the panel prints
while the pull runs.

## Adding a model

1. It runs on torch 2.11 and earns a place in **every** boot: add an environment
   to `Dockerfile.core` and a name to `CORE_ENGINES` or `CORE_PREDICTORS`.
2. Otherwise leave it out of core. The classic Dockerfile still takes one, and
   boots that do not use it no longer pay for it. A third image is an entry in
   `PACKS`, a line in `pack_for`, and a repository and build project beside
   `core`'s.

## The root helper

Measured from CloudWatch, five machines that nobody terminated by hand all lived
about ninety minutes whatever they were doing: the boot's dead-man switch, never
once pushed back. The worker ends a machine with `sudo shutdown`, and its unit
sets `NoNewPrivileges`, under which sudo does not work. The refusal was captured
and dropped, so nothing said so.

The worker now leaves a file and a root service acts on it: `poweroff` ends the
machine, `alive` puts the dead-man switch off another ninety minutes. It can do
nothing else, and no role can terminate an instance, as before.

**Seen once, 29 November 2026.** The first machine with the helper on it finished
its last job at 12:05:01, wrote its last heartbeat at 12:20:03, and EC2 records
the reason it stopped as `Client.InstanceInitiatedShutdown`. That is fifteen
minutes, with the dead-man switch not due for another forty at the earliest. One
machine is one machine: watch the next.
