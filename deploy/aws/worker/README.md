# The GPU machine

The worker that drains the queue, and the container it runs the model in.

There is no box here to log into, and nothing here is built on your computer. A
machine is created from a launch template when somebody needs one and destroyed
when they stop needing it; the image and the weights are made by CodeBuild,
inside AWS; and everything else is baked into the image or read from S3 at
boot.

Nothing reaches a machine from the internet. Its security group has no inbound
rules at all — not port 22, not port 8000, nothing. The only way to give it work
is to put a message on the queue, and the only thing that can do that is the
submit Lambda, on behalf of somebody who signed in.

Full instructions are in [../SERVERLESS-DEPLOY.md](../SERVERLESS-DEPLOY.md).
This file is the short version and the caveats.

## The files

| | |
|---|---|
| `Dockerfile` | the classic image: every engine, each in its own environment. **No weights**, except PLACER's, which are in its repository |
| `Dockerfile.core` | the small image — RFdiffusion3, ProteinMPNN, Boltz-1, RPXDock — booted when `../boot-mode.sh` says `split`, which it does on the live deployment. See docs/boot-modes.md |
| `model_runner.py` | what runs inside it. An adapter around `colab_worker.py`, not a second copy. |
| `proteincad-sqs.service` | systemd unit, `Restart=always`, installed by user data |
| `build.sh` | starts a CodeBuild and waits. `build.sh image` / `core` / `weights` |
| `publish-weights.py` | what the weights build runs: fetch from source, hash, upload |

## Building it

```sh
deploy/aws/worker/build.sh image      # ~30 min: docker build, push, pin the digest
deploy/aws/worker/build.sh core       # ~10 min: the same for the core image
deploy/aws/worker/build.sh weights    # ~40 min: 12.5 GB from source into the bucket
deploy/aws/worker/build.sh weights esmfold    # just one model
deploy/aws/worker/build.sh weights esm3       # 5.5 GB; also proteina, rfdiffusion_aa,
                                              # rfdiffusion3, boltz1,
                                              # rpxdock_ilv_h, rpxdock_ailv_h
deploy/aws/worker/build.sh weights ligandmpnn # 42 MB: four checkpoints, no image to build
deploy/aws/worker/build.sh weights boltz2     # 6.2 GB: Boltz-2, its affinity head and
                                              # mols.tar. No image to build either --
                                              # `boltz==2.2.1` in the core image already
                                              # runs both checkpoints. The machine
                                              # unpacks the archive to 1.9 GB more.
```

All of them run in CodeBuild rather than locally, for two different reasons.

**The image, because of the platform.** A `docker build` on an Apple Silicon
laptop produces an `arm64` image, and a `g4dn` cannot run one at all — the
failure is a container that exits instantly with `exec format error`, on a
machine that terminates itself fifteen seconds later. The buildspec passes
`--platform linux/amd64` explicitly, and `tools/check_stack.py` asserts that it
does.

**The weights, because of the size.** Twelve and a half gigabytes or more down and the
same back up is an evening on a domestic connection and forty minutes on a build
host beside the bucket, where the upload never leaves AWS.

All three projects build the context that `cdk deploy` uploaded, so what they build
is the version you deployed. Change the Dockerfile or the publisher, and
`cdk deploy` before rebuilding.

## What a machine does as it boots

The boot script is in the CDK stack (`machine()` in
[`../cdk/proteincad_stack.py`](../cdk/proteincad_stack.py)), because it is part
of the launch template rather than a file anybody installs. In order:

1. Find the instance store — by `lsblk … | grep 'Instance Storage'`, not by
   guessing `/dev/nvme1n1`, because on Nitro the EBS root is NVMe too — format
   it, mount it at `/mnt/fast`.
2. Point Docker's data root at it, and bind-mount `/var/lib/containerd` onto it
   too: under Docker's containerd image store the layers go there whatever
   `data-root` says. It checks there is room before pulling.
3. Make sure the SSM agent is running, so there is a way in if the next step
   fails. Then read the boot mode and the pinned digest from SSM, log in to ECR,
   and pull: the core image in `split`, the classic one otherwise.
4. Sync the worker from `s3://…/code/`, write `worker.env`, install the unit and
   the root power helper: the worker leaves a flag file and the helper ends the
   machine, or puts the dead-man switch off. The sudoers line from before it is
   still there for `power off`.
5. Start the worker.

Measured on the live deployment in split mode: 43 s to a working Docker, 163 s
with the image, **173 s** to a worker that is ready. Classic is about nine minutes.

**No weights.** They arrive because somebody pressed Download, or because a job
needs one and nobody did.

## What the container may do

```
--network none          no network. Not a firewall rule; no interface at all.
--read-only             no writes outside the mounts
--cap-drop ALL          no capabilities
--security-opt no-new-privileges
--memory 12g            of the instance's 16 GiB
--pids-limit 512
-v /mnt/fast/work/<job>:rw                            the only writable path
-v /mnt/fast/weights/rfdiffusion:ro                   checkpoints
-v /mnt/fast/weights/proteinmpnn:ro                   sequence weights
-v /mnt/fast/weights/esmfold:ro                       folding weights
-v /mnt/fast/weights/esm3:ro                         ESM3, as a hub cache
-v /mnt/fast/weights/<engine>:ro                     proteina, rfdiffusion_aa,
                                                     rfdiffusion3, boltz1, boltz2
                                                     (boltz2 is a cache of its own:
                                                     it shares no file with boltz1)
-v /mnt/fast/weights/rpxdock_<table>:ro              docking's tables, in a dock's
                                                     container and no other
-v /mnt/fast/weights/ligandmpnn:ro                   four 10 MB checkpoints, in the
                                                     container of a sequence job that
                                                     names LigandMPNN and no other
```

It has no AWS credentials. It cannot reach the metadata service, because it has
no network to reach it over — and the launch template's hop limit of one means
it could not even if it had.

Each set of weights is mounted where its own tool already looks, so nothing has
to be told a new path: RFdiffusion reads `<repo>/models`, ProteinMPNN reads
`<repo>/vanilla_model_weights`, and ESMFold is handed a directory instead of a
Hugging Face repo id. That last one is why there is no HF cache anywhere in
this design: a directory needs no cache layout, no symlinks and no lock files.

PLACER is the one model with no mount in that list, and it is the only one that
needs none. Its weights are 61 MB checked into its own repository under
BSD-3-Clause, which covers them explicitly, so the image build clones them in
along with the code. Nothing is published for it, nothing is downloaded for it,
and `models_for` returns an empty list for a placer job — which also means a
placer job runs on a machine that has fetched no weights at all.

> ProteinMPNN checks its weights into its own git repository, so the image build
> deletes them after cloning. Two copies of a weights file where only one is
> mounted over is exactly how a machine ends up running weights nobody
> published and nobody can name.

## Three things worth knowing

**The worker user is in the `docker` group, which is root-equivalent on the
host.** Anyone who can run `docker` can mount the host filesystem into a
container. The container is locked down; the process that launches it is not.
A deliberate trade for a prototype, and written here so it is a decision rather
than an oversight. It matters less than it did: the host now lives for minutes
and holds an IAM role scoped to two queues, one bucket and one table.

**A failed job is not retried.** A container that exits non-zero or hits the
time limit fails the job and the message is deleted. The only retry is the one
worth having: the worker dying mid-job, the visibility timeout lapsing, and SQS
handing the message back. So the dead letter queue collects exactly one kind of
thing — a message that has killed the worker twice.

**A weight that does not match its hash fails the model.** Loudly, with both
hashes, and the file is deleted rather than kept. A truncated checkpoint loads
without complaint and produces designs that mean nothing, which is a far worse
failure than one that stops.

**The same image runs on a machine with no GPU.** Stage three (PLACER) needs
no card, so the hosted deployment has a second fleet of cardless machines and
this image is what they pull too. `PROTEINCAD_FLEET=cpu` in the boot script is
the whole difference: the container is started without `--gpus all`, which the
nvidia runtime would otherwise refuse outright, no weights are fetched because
PLACER's are in the image, and a job that needs a card is failed with a
sentence saying so rather than dying inside the runtime. A machine *with* a
card drains both lanes, so nothing is ever stranded by starting the bigger
one. See "Two fleets" in ../SERVERLESS-DEPLOY.md.

## Getting a shell

There is no SSH and no key pair — the security group has no inbound rules at
all. The instance role carries `AmazonSSMManagedInstanceCore`, so Session
Manager works instead, and the boot script starts the agent before anything
that might fail:

```sh
aws ec2 describe-instances \
  --filters Name=tag:proteincad:role,Values=worker \
            Name=instance-state-name,Values=pending,running \
  --query 'Reservations[].Instances[].[InstanceId,State.Name,Placement.AvailabilityZone]' \
  --output table

aws ssm start-session --target i-…
```

Once in:

```sh
sudo cat /var/log/proteincad-boot.log     # the boot above
journalctl -u proteincad-sqs -f           # the worker
docker ps                                  # is a job running
ls -la /mnt/fast/weights                   # which models have arrived
df -h /mnt/fast                            # the instance store
nvidia-smi                                 # the card
```

There is usually nothing to connect to. A machine exists only while somebody is
designing, and it will shut itself down under you after the idle timeout —
your session dying is that working, not a fault.

## When something is wrong

| what you see | what it is |
|---|---|
| the worker exits at once, "will not run `latest`" | the SSM parameter holds a tag. Re-run `build.sh image`. |
| a job fails on a missing checkpoint | the weights mount is empty and the download failed — check the machine record |
| the machine goes away mid-session | that is `PROTEINCAD_IDLE_MINUTES`, and it is the only cost control |
| the machine never goes away | the worker is not running, or it cannot read the queue depth. Look now. |
| jobs sit queued and nothing starts | no machine — check the `proteincad-Waker` logs, which try every five minutes |
