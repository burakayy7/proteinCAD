# Putting proteinCAD on the web

The path that ends with `https://adumbra.burakayy.com/proteincad/` working for
people who are not you: a signed-in API in front, a queue in the middle, and a
GPU machine that **does not exist** unless somebody is designing something.

**A few dollars a month** when nobody is using it, nearly all of it stored
container images. What has actually been run on this deployment is in
[docs/status.md](../../docs/status.md).

---

## What you get

Sign-up is **open**: anybody who can confirm an email address can make an
account. **Designing is not**: since 20 December 2026 the GPU belongs to the
addresses on `proteincad:owners` and nobody else. A stranger's account can look
at structures, keep its campaigns, and run the agent with its own OpenAI or
Anthropic key, and is refused (a 403, not a quota) the moment it asks for a job,
a fold or a machine. The refusal costs nothing, because it is made before
anything is counted, queued or started. See
[Who can use the GPU](#who-can-use-the-gpu).

```
browser (static page on Cloudflare Pages)
  │  Authorization: Bearer <Cognito id token>
  ▼
API Gateway ── JWT authorizer ──► two Lambdas
  │                                ├ validates the job against the same
  │                                │ catalogue the local server uses
  │                                ├ counts it against the limits
  │                                └ spec → S3, record → DynamoDB, pointer → SQS
  │
  ├── a conditional write on one DynamoDB record: the launch lock, so two
  │   people pressing Start at the same second get one machine, not two
  ▼
RunInstances from a launch template — zone a, then b, then c if AWS is full
  │  one template per fleet: the card's, and the cardless one's
  ▼
g4dn.xlarge or g6.xlarge — whichever was picked — tagged, no inbound
rules, IMDSv2 hop limit 1
  │  boot: mount the NVMe, point Docker at it, pull an image (the small core
  │  one, or the whole classic one), start the worker. No weights.
  │
  ├── weights arrive on demand from s3://…/weights/, checked against a
  │   SHA-256 manifest, and shown to the user as they arrive
  ▼
docker run --network=none --read-only --cap-drop=ALL
  no credentials, no network, nothing to reach
  │
  ▼
results → private S3 → presigned link, five minutes → browser
  │
15 idle minutes ──► `shutdown -h now` ──► terminate ──► nothing exists again
```

**Nothing in the account may stop or terminate an instance.** The machine ends
itself, and the launch template's `InstanceInitiatedShutdownBehavior=terminate`
does the rest. There is no permission to misuse and no button to press by
mistake.

### Two fleets, because one stage needs no card

PLACER — stage three, scoring a site — chooses cuda, mps or cpu for itself and
its weights travel in the image. So there is a second shape of machine, set by
`proteincad:cpuInstanceTypes` (default `c7i.2xlarge,c7i.4xlarge`; set it empty
and the deployment is exactly the one-machine deployment it was before).

A fleet is its own SQS queue, its own launch template and its own machine
record, and the asymmetry between the two is the whole design:

| | drains | runs | per hour |
| --- | --- | --- | --- |
| GPU machine | both lanes | everything | $0.54 (T4) or $0.82 (L4) |
| CPU machine | the CPU lane only | stage three | $0.36 (8 vCPU) or $0.71 (16) |

The queues cannot be shared. A cardless machine that could claim a design job
would boot, claim, fail and delete the message — the most expensive possible
way to find out it has no card. So each fleet reads its own lane, and because
a card can run anything, it reads both.

**It is not the cheap way to score a site**, and the panel says so where
somebody is choosing. A PLACER model is one to three seconds on a card and
about a minute on eight cores, so a fifty-model ensemble is two minutes at
$0.54/h against fifty at $0.36/h — pennies against thirty cents. Submitting a
score with nothing running therefore starts a *card*. The cardless machine is
for the two cases a cheaper card cannot cover:

- **no card can be started at all** — three zones out of g4dn, or the account's
  "Running On-Demand G and VT instances" quota already spoken for. The launch
  falls back to a cardless machine and the job runs instead of waiting.
- **the card is busy designing** — start one from the panel, or let the agent
  call `cpu_start`, and site scoring stops queueing behind stage one.

Each fleet has its own start counters, so a day of scoring cannot use up
somebody's right to start a card. Starting is the one machine control a
signed-in user or an agent has; there is still no stop and no terminate
anywhere.

## What it costs

| | |
|---|---|
| model weights in S3: 12.5 GB for the basics, 32.8 GB with everything this deployment has published | **$0.29 / month**, or **$0.75** |
| ECR: the classic image is 22.1 GB and the core image 4.35 GB, compressed | **$2.65 / month** for those two; up to about $6.30 with the last three classic builds kept, less whatever layers they share |
| S3 specs and results, DynamoDB, SQS, Lambda, Cognito, API Gateway | pennies; mostly inside the free tiers |
| **standing total** | **roughly $3 to $7 / month** |
| `g4dn.xlarge` (T4) + its root volume, while a machine exists | **$0.54 / hour** |
| `g6.xlarge` (L4) instead, if that is the card chosen | **$0.82 / hour** |
| `c7i.2xlarge`, the machine with no card, while one exists | **$0.36 / hour** |
| the three CodeBuilds, when you run them | about **$1 each** |

Twenty designs a day at ten minutes each, with the machine idling twenty
minutes between sittings, is roughly four hours of GPU — about **$2.20**.

That is you using it. With sign-up open, the ceiling is set by
`globalDailyJobs`, and at its default of 100 the ceiling is about **$390 a
month** — see [The limits](#the-limits-and-where-to-change-them), which is the
section to read before you tell anybody the address.

The previous design kept a stopped instance with a 200 GB disk so that starting
it was a boot rather than a download. That was $16 a month, every month, to
avoid a wait of well under a minute. This is that trade made the other way
round.

**A cold start is about three minutes** in split mode, which is how this
deployment boots: 173 seconds from power-on to a worker that is ready, measured
once, then fifteen to forty-five seconds for whichever weights the job needs. The
image pull is most of it. In classic mode the image is 22 GB and the same wait is
about nine minutes; a job for an engine outside the core image pays for that pull
when it arrives instead. A second design in the same sitting is immediate. That wait is why the panel has buttons — so it happens while you are
still setting a design up, and so you can watch it rather than wonder.

### Who can use the GPU

The GPU bill is the owner's, so as shipped only the owner may run on it.

| | owner (`proteincad:owners`) | anybody else who signs up |
|---|---|---|
| view, measure, move, export, landscape, Motion | yes | yes |
| the agent, on their own OpenAI or Anthropic key | yes | yes |
| campaigns and settings kept with the account | yes, up to `accountMb` | yes, up to `guestAccountMb` |
| a design, fold, placement, prediction or docking job | **no personal cap** (`ownerQuotas: off`; otherwise `dailyJobs` a day, `concurrentJobs` at once) | **no, 403** |
| starting or retiring a machine, downloading weights onto it | yes, and no personal start cap either | **no, 403** |

What the stranger sees: Run is disabled and the Design panel says why, in the
words the API sends (`quota.notice` on `GET /jobs`; `open_to_public` on
`GET /health`, so even the signed-out page can say it before somebody makes an
account to find out). The agent's campaign is planned with no GPU jobs, its
prompt tells it a "not open to the public yet" refusal is a wall and not a
puzzle, and "Copy token for the local agent" is hidden, because a copied token
is the same account and gets the same 403 on another machine.

**The owner has no personal cap.** Twenty jobs a day and two at a time stopped
an agent from finishing an experiment (a campaign of one design per job was
refused 23 times in a day; docs/prompting-bob.md 3.7), so as shipped
`proteincad:ownerQuotas` is `off`: no daily job limit, no at-once limit and no
machine-start limit for an owner. The page says so ("no daily or at-once limit on
this account"), and the agent is told that it is now the cap (MONEY AND HONESTY in
`web/agent-instructions.md`, and the playbooks `capacity-and-cost`,
`stall-recovery-and-unattended`, `preflight-and-triage`, `real-design-contract`,
`goal-to-protocol-brief`): one question per job, free tools and `read_record`
first, a small probe before a batch, no fan-out, stop at the answer.

What does *not* lift, because each is what stands between a looping agent and the
bill: `globalDailyJobs` (100) and `globalDailyLaunches` (20), which count
everybody together and so still bind the owner; the campaign's own `gpu_jobs`
budget (12) and the per-job approval click; the 20-minute idle timer; and the
waker's own start cap, because the waker is a loop and not a person. At 100 jobs
a day the ceiling is the one costed at the top of this file, about $390 a month;
raise `globalDailyJobs` only on purpose.

**Designs per job.** The count was 8 for everybody, and the only reason on record is
`PUBLIC-DEPLOY.md`'s "bounds the damage": a guess made while the site was open to
anyone who signed up, with no measurement behind it. At 80 residues eight designs is
about eleven minutes of the worker's one-hour wall, so it cut every job to a fifth of
what fits, and a campaign wanting forty paid RFdiffusion's ~100 s model load five times
instead of once. An owner with no personal caps now gets `ownerMaxDesigns` (64) and
**Bob chooses the count**. What bounds a job is time: the worker stops a job at
`jobTimeout` (3600 s) and returns *nothing*, so `clean_spec` refuses, before a card is
started, an RFdiffusion job whose estimated time (`estimate_seconds`, calibrated on a
T4 on 17 Oct) exceeds the wall, and names what fits. It is the same function the local
agent has always used (`design.unfinishable`), now shared, so the Design panel, the
page's agent and `build_spec`'s free dry run all get that answer; before, only the
local agent did. An hour holds about 60 designs at 60 residues, 47 at 100, 24 at 200.
The engines with no calibration (ESM3, Proteina, RFdiffusionAA, RFdiffusion3) have no
refusal, and the agent is told to pilot one or two designs and size from the measured
seconds. The worst a wrong guess costs is one hour of one card, about $0.54.
The API reads the same `jobTimeout` as the worker (`tools/check_stack.py` holds that).

It only applies when the value is exactly `off` (any case), when there is an owner
list, and to a caller whose verified email is on it. Unset, `on`, a typo, an empty
owner list: the old caps. To put them back, `-c proteincad:ownerQuotas=on`, a
Lambda environment change with no image or weights.

**Why not "bring your own AWS key".** Considered and not built. The worker, the
queues, the weights and the machine image all live in this account's CDK stack;
running a stranger's design in *their* account would mean deploying that stack
there, which a pasted key is neither enough for nor a safe thing to ask a public
site to hold. What exists instead, and costs this deployment nothing, is the
whole project being open source: `python3 -m proteincad` against a GPU the person
pays for, or the Colab worker.

**To open it again,** to friends or to a paid tier later, raise the number:
`-c proteincad:guestDailyJobs=2 -c proteincad:guestGlobalDailyJobs=10`. The quota
code behind it is the code that was already there and tested. `tools/check_stack.py`
asserts the shipped values are 0 and that the owner list is not empty, because
those are the two quiet ways to undo this (an empty list makes *everybody* an
owner), so a deliberate opening has to change that check in the same commit.

What a stranger can still cost is storage and requests: at most `guestAccountMb`
(250 MB, a fortieth of a cent per month) each, and the same few API calls as
anybody. To stop even that, close sign-up (`-c proteincad:openSignUp=false`).

### What keeping people's work costs

Campaigns, saved conversations and settings are kept per account in the data
bucket under `accounts/<sub>/`, with an index row each in the `Accounts` table
(see [docs/ai-agent.md](../../docs/ai-agent.md)). There is no GPU in this and no
machine to leave running, so it is the cheapest part of the bill, and the part
that grows slowly rather than the part that surprises.

Prices are us-east-1 list prices as of 19 December 2026. The S3 figures were
cross-checked against a search of current pricing pages; DynamoDB, KMS and API
Gateway are from memory and were **not** re-read from AWS's pages, so check
them in the calculator before relying on the second decimal.

| what | price | what in this stack uses it |
|---|---|---|
| S3 Standard storage | $0.023 / GB-month | the bytes of every campaign |
| S3 `POST`, and `LIST` | $0.005 / 1,000 | each object uploaded; one `LIST` per save, to record the true size |
| S3 `GET` | $0.0004 / 1,000 | each object downloaded when a campaign is opened on a laptop that lacks it |
| S3 data in | free | |
| S3 data out | $0.09 / GB after 100 GB a month, shared across the whole account | opening a 5 GB account on a new laptop is inside the free 100 GB |
| DynamoDB on demand | about $0.625 / million writes, $0.125 / million reads, $0.25 / GB-month past 25 GB | one index row per campaign; a few hundred bytes each |
| HTTP API | $1.00 / million requests | two calls per save |
| Lambda | first million requests a month free | the same calls, ~50 ms each |
| KMS key | $1 / month, and up to $2 more once it has been rotated twice | the one key that seals API keys. Campaigns do not use it: the bucket's own encryption is free |

Measured on this repository's own campaigns (13 of them, 63 MB, median 1.3 MB,
largest 21.6 MB, mostly fetched structures), assuming an ordinary save sends
two or three objects and that a long campaign saves as often as 300 times (the
largest on disk has 276 events, and saves batch events, so that is an upper
figure):

| | per month | where it goes |
|---|---|---|
| one person, 10 campaigns a month | **about $1.10** | $1.00 of it is the KMS key. The rest: $0.06 of S3 requests, $0.01 of DynamoDB, under $0.01 of API Gateway, and storage that grows by about 50 MB (1 cent a year) |
| one person, 100 campaigns a month | **about $2** | $1.00 KMS, about $0.75 of requests (S3 $0.60, the rest DynamoDB and API Gateway), and storage reaches the 5 GB cap in about ten months |
| an owner at the 5 GB cap | $0.115 of storage | the most the owner's account can cost to *hold* |
| one guest at the 250 MB cap | $0.006 of storage | a thousand guests all at the cap: $5.75 |

Two things worth knowing about that table. **Requests, not storage, are what
cost money here**, because every save is a handful of small uploads; and the
KMS key is the largest single line even so, at a dollar whether or not anybody
saves anything. For scale, one GPU hour is $0.54. And **nothing in `accounts/`
expires**: the 30-day expiry in this document is for job results and specs, and
`tools/check_stack.py` fails if a lifecycle rule could reach `accounts/`. If you
want unused campaigns to go, that is a rule to add on purpose, with the
conversation about whose data it is first.

The numbers are estimates from the arithmetic above, not from a bill: this has
not been deployed, so no real month of it has been seen.

### Spending less

In rough order of how much they save, and none of them needs a code change.
The first one is worth more than all the others together: storage is a few
dollars a month however careless you are with it, and the GPU is $0.54 an hour
on a T4, or $0.82 on an L4.

**The job caps are the ceiling on GPU spend.** They are settings, not AWS
limits — every one is listed in
[The limits](#the-limits-and-where-to-change-them). As shipped the owner's
personal caps are off (`ownerQuotas`, see [Who can use the GPU](#who-can-use-the-gpu)),
so the ceiling is `globalDailyJobs`, and the figures in this paragraph are for
a deployment that has put the owner's caps back. `dailyJobs` is the one
to reach for then (it is the *owner's* number; guests have their own, smaller one). At
roughly ten minutes a job, `dailyJobs: 20` is about $1.80 of
GPU a day and `dailyJobs: 100` about $9, so it is the dial to turn down when
you are not using it and the first thing to check if a month looks expensive.
Raise or lower it in `cdk.json`, or for one deployment without editing
anything:

```sh
npx aws-cdk@2 deploy -c proteincad:dailyJobs=100
```

It is a Lambda environment variable, so the deploy is quick: no image, no
weights. Lowering it again is the same command with a smaller number.

**`machineStarts` is the one that stops you next.** It defaults to 5 a day per
person and bounds boots rather than jobs, so it is not the same budget: a
morning and an afternoon sitting with the machine idling out between designs
can reach it while `dailyJobs` is barely touched. Raise the pair together:

```sh
npx aws-cdk@2 deploy \
  -c proteincad:dailyJobs=100 \
  -c proteincad:machineStarts=20
```

Past 20 the global `globalDailyLaunches` becomes the binding one. Each start
costs the cold start and then at least `idleMinutes` of instance
time before it can shut down again — about $0.19 at 20 minutes — so a low
number here is a real saving if the way you work is many short sittings.

Three things that surprise people, all worth knowing before you raise either:

- **A failed job still spends a slot.** The quota is taken when the job is
  accepted and refunded only if it cannot be queued at all. A design that
  fails on the GPU, or dies in a model loader, does not come back. A debugging
  session can therefore burn a day's allowance without producing anything,
  which is usually why the cap is hit.
- **The day is a UTC day**, so west of Greenwich the reset lands mid-evening
  rather than overnight. The message says how long is left.
- **A start is refunded only if the launch itself fails.** A machine that
  boots and then has nothing useful to do has still spent one.

All four counters, live — jobs and starts, yours and everyone's:

```sh
TABLE=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='Table'].OutputValue" --output text)

aws dynamodb scan --table-name "$TABLE" --region "$REGION" \
  --filter-expression "begins_with(sk, :q) OR begins_with(sk, :s) OR begins_with(sk, :l)" \
  --expression-attribute-values \
    '{":q":{"S":"QUOTA#"},":s":{"S":"STARTS#"},":l":{"S":"LAUNCHES#"}}' \
  --query 'Items[].{key:sk.S,n:jobs.N,who:pk.S}' --output table
```

`QUOTA#` is jobs and `STARTS#` is boots, both per person per day; the `GLOBAL`
and `MACHINE` rows are the shared ones. The two fleets are counted apart:
`STARTS#cpu#` is a person's cardless boots, and `MACHINE#CPU` is everybody's. Raising a cap takes effect at once and
does not clear what today already spent — 5 used against a new ceiling of 20
simply leaves 15.

And whether a machine is up right now, which decides whether a start is even
needed:

```sh
aws ec2 describe-instances --region "$REGION" \
  --filters Name=instance-state-name,Values=running,pending \
  --query 'Reservations[].Instances[].{Id:InstanceId,Type:InstanceType,Up:LaunchTime}' \
  --output table
```

**Nothing is running when nothing is running.** Past the caps, the standing
bill is storage. If a machine is up right now it is because a job asked for
one, and it will stop itself after `idleMinutes`. The command above says
whether one is — and note it filters on state rather than on a tag, because
the instances are tagged `proteincad-gpu` or `proteincad-cpu` and a filter
guessing `proteincad` matches nothing and reports all-clear whatever is
actually running. Two rows is not a fault: a card and a cardless machine can
be up at once, and `Type` says which is which.

**Weights you do not use.** Each model is independent and re-publishing one is
a single command, so deleting one you have stopped using is reversible. ESMFold
is 8.4 GB, ESM3 is 5.5 GB, and each of Proteina-Complexa's three protocols is
about 6 GB on its own; the figures are in `weights/manifest.json`. Deleting a
Proteina protocol you do not use is the easiest 6 GB here — the other two keep
working, and the one you removed is refused by name rather than failing oddly.

**Orphaned files under `weights/`.** The fetcher reads the manifest and nothing
else, so anything under that prefix the manifest does not list is dead weight
you are paying for. It happens after a publisher change moves where files land.
To find them — read-only, deletes nothing:

```sh
BUCKET=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='Bucket'].OutputValue" --output text)

aws s3 cp "s3://$BUCKET/weights/manifest.json" - \
  | python3 -c 'import json,sys; [print(f["key"]) for m in json.load(sys.stdin)["models"].values() for f in m["files"]]' \
  | sort > /tmp/live.txt
aws s3 ls "s3://$BUCKET/weights/" --recursive | awk '{print $4}' \
  | grep -v '^weights/manifest\.json$' | sort > /tmp/there.txt

comm -13 /tmp/live.txt /tmp/there.txt          # in the bucket, in no manifest
```

The `grep -v` is not optional: the manifest does not list itself, so without it
the index that makes every other file findable shows up as the first thing to
delete.

Delete what that prints only once you have read it, and only after a real job
has run against the current weights — `s3 rm` has no undo and this bucket is
not versioned. The specific case that produced 5.5 GB of orphans was the
October 2026 ESM3 re-publish, which moved that model from a flat directory into
the Hugging Face cache layout its loader actually needs; the old flat copies
were left behind. Removing them, after verifying the exclude pattern touches
nothing live:

```sh
aws s3 rm "s3://$BUCKET/weights/esm3/" --recursive --exclude "hub/*" --dryrun
# read the list, confirm no line contains /hub/, then run it again without --dryrun
```

**Old container images in ECR.** Each repository keeps its last three builds and
prunes the rest itself. A classic image is 22 GB, about $2.20 a month, and only
the two pinned in SSM are ever pulled. Keep the previous classic one if you want
something to go back to.

**A budget, which saves nothing but tells you.** Not deployed by default:

```sh
npx aws-cdk@2 deploy -c proteincad:budgetEmail=you@example.com
```

Worth more than any of the above. The GPU is the only thing here that can spend
real money quickly, and `globalDailyJobs` is a ceiling you set rather than one
you are told you have reached.

---

## Before you start

- An AWS account you are willing to spend money in.
- The AWS CLI, signed in: `aws sts get-caller-identity` should answer.
- Node (for `npx aws-cdk`) and Python 3.9+.
- The Cloudflare Pages project for adumbra, and the checkout it deploys from.

**You do not need Docker, and nothing large is uploaded from your machine.**
The model image and the model weights are both built inside AWS by CodeBuild —
the image because building it on an Apple Silicon laptop produces an arm64
image a `g4dn` cannot run at all, and the weights because twelve and a half
gigabytes each way is an evening on a domestic connection and forty minutes on
a build host beside the bucket.

Check the GPU quota first. New accounts often have a limit of **0** vCPUs for
on-demand G instances, and the failure shows up much later as every launch
failing:

```sh
aws service-quotas get-service-quota \
  --service-code ec2 --quota-code L-DB2E81BA --region us-east-1 \
  --query 'Quota.Value'
```

A `g4dn.xlarge` needs 4, and so does a `g6.xlarge` — the same quota covers
both, counted in vCPUs, so offering a choice of card does not need more of it.
If it says `0.0`, request an increase in the Service Quotas console — it
usually takes a few hours — before going further. At 4 the account runs
exactly one machine at a time, which means a replacement cannot start until
the one before it has finished terminating; 8 removes that wait.

---

## 0. Where am I?

```sh
deploy/aws/status.sh
```

Read-only, creates nothing. It walks the five steps below — stack, image,
weights, `config.json`, the site — and tells you which are done. Also whether a
GPU machine is running right now, which is the only line that costs anything.
Worth running when you come back to this after a few days.

## 1. Render the stack and read it

Nothing here creates anything.

```sh
cd deploy/aws/cdk
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

npx aws-cdk synth > /dev/null
python3 ../../../tools/check_stack.py
```

That last command asserts the parts that are easy to break and hard to notice:
no instance in the stack at all, no inbound rules on the machine, shutdown means
terminate, no public access on the bucket, no expiry rule that can reach the
weights, the image built for `linux/amd64`, one unauthenticated route, and
**nothing anywhere that may stop or terminate an instance**. It should end with
`0 failed`.

## 2. Deploy it

```sh
npx aws-cdk bootstrap          # once per account+region; makes a CDKToolkit stack
npx aws-cdk diff               # the full list of what would be created
npx aws-cdk deploy -c proteincad:budgetEmail=you@example.com
```

### When cdk says `Subprocess exited with error 1`

The CLI could not run `app.py` and swallowed the reason. **To see it, run the
app directly** — the traceback the CLI hides:

```sh
cd deploy/aws/cdk
python3 app.py > /dev/null
```

Two causes account for almost all of these, and `app.py` now handles both
itself. They are worth knowing anyway, because the message names neither.

**The virtualenv.** `cdk.json` runs `python3 app.py`, and `python3` is whatever
your shell resolves — usually *not* `.venv`, because the CLI is not started
from inside it. `app.py` re-runs itself with `.venv/bin/python3` when
`aws_cdk` is not importable, so no activation is needed. If there is no venv at
all it says so, with the three commands to make one.

**No credentials.** If CDK cannot work out which account to deploy into, it
says `Unable to resolve AWS account to use` and stops. That means it resolved
no credentials at all — it fills the account in from whatever the CLI can see.
`app.py` now catches this and prints what to check; the short version is

```sh
aws sts get-caller-identity
```

and then `aws configure`, `aws configure sso`, or `aws sso login` depending on
what that says. If the CLI prints an account and CDK still cannot, the two are
reading different profiles — `export AWS_PROFILE=` the one that worked.

**TMPDIR.** CDK's Python bindings drive a Node process (jsii) that inherits
`TMPDIR` and immediately `mkdtemp`s in it. On macOS that variable is sometimes
left pointing at `/var/folders/zz/zyxvpxvq6csfxvn_n0000000000000/T`, the
fallback temp directory, which is owned by **root** with mode `700` — so a
normal user gets

```
EACCES: permission denied, mkdtemp '.../jsii-kernel-XXXXXX'
```

before a line of this stack is evaluated. `app.py` checks the variable and
substitutes `/tmp` when it is unwritable, printing a note when it does.

Worth fixing in your shell too, since anything else that spawns a tool
expecting a usable temp directory will hit it:

```sh
echo "$TMPDIR"                       # if this is under /var/folders/zz/...
ls -ld "$TMPDIR"                     # ...and owned by root, that is the fault
grep -rn TMPDIR ~/.zshrc ~/.zprofile ~/.profile 2>/dev/null
unset TMPDIR                         # for this shell
```

Note that `python3 -c 'import tempfile; print(tempfile.gettempdir())'` will
**not** show the problem: Python silently skips a temp directory it cannot
write to and reports `/tmp`. Node takes `$TMPDIR` at its word.

The `NOTICES` block about `npm ci` and invalid lock files is unrelated advice
from the CLI, printed on every run. It is not an error, and nothing here uses
`npm ci`. Silence it with `npx aws-cdk acknowledge 37949`.

**Check the Cognito domain prefix before your first deploy.** It is globally
unique *per region*, not per account, and a collision fails the deploy on
`AWS::Cognito::UserPoolDomain` with "Domain already associated with another
user pool".

There is a trap in the check: once **your** stack exists, the name resolves
because you own it, which looks identical to somebody else owning it. And
changing this value on a live stack does not rename anything — it replaces the
domain, moving the hosted UI to a new URL and invalidating every `config.json`
pointing at the old one. Pick it once, before the first deploy.

```sh
host "$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
          --query "Stacks[0].Outputs[?OutputKey=='LoginDomain'].OutputValue" \
          --output text 2>/dev/null | sed 's|https://||')" 2>/dev/null \
  || host adumbra-proteincad.auth."$REGION".amazoncognito.com
```

`NXDOMAIN` means free. An answer means taken — pick another:

```sh
npx aws-cdk deploy -c proteincad:domainPrefix=something-else-entirely
```

**Set the budget email.** Without it no alarm is created at all. The budget is
deliberately configured to **exclude credits and refunds**, so it measures what
was spent rather than what was billed — an account sitting on promotional
credit otherwise reports near zero however hard the GPU is working, and the
alert arrives the month the credit runs out, describing a month you can no
longer change.

```sh
aws budgets describe-budgets --account-id "$(aws sts get-caller-identity \
  --query Account --output text)" \
  --query "Budgets[?BudgetName=='proteincad-monthly'].[BudgetLimit.Amount,CostTypes]"
```

About ten minutes, most of it the Cognito domain.

### Put the outputs in your shell

Everything below uses these. Run it once per terminal and the rest of this
document is copy-and-paste.

```sh
export STACK=proteincad
export REGION=us-east-1

out() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

export API_URL=$(out ApiUrl)
export APP_URL=$(out AppUrl)
export CLIENT_ID=$(out ClientId)
export LOGIN_DOMAIN=$(out LoginDomain)
export USER_POOL=$(out UserPoolId)
export BUCKET=$(out Bucket)
export QUEUE=$(out QueueUrl)
export DLQ=$(out DeadLetterQueue)
export TABLE=$(out Table)
export IMAGE_PARAM=$(out ImageParameter)
export IMAGE_PROJECT=$(out ImageBuildProject)
export WEIGHTS_PROJECT=$(out WeightsBuildProject)

printf 'api      %s\napp      %s\nclient   %s\nlogin    %s\npool     %s\nbucket   %s\nimage    %s\nweights  %s\n' \
  "$API_URL" "$APP_URL" "$CLIENT_ID" "$LOGIN_DOMAIN" "$USER_POOL" "$BUCKET" \
  "$IMAGE_PROJECT" "$WEIGHTS_PROJECT"
```

Or just read the lot:

```sh
aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query 'Stacks[0].Outputs' --output table
```

**No instance is created.** There is a launch template, a bucket, a queue, a
table and two CodeBuild projects, and together they cost about a dollar a
month. Nothing is running.

`cdk deploy` also uploads the build context — this repository minus the viewer,
the sample structures and the notebooks — so the two builds below build the
version you just deployed rather than whatever is on a branch somewhere. If you
change the Dockerfile or the weights publisher later, `cdk deploy` again before
rebuilding.

## 3. Accounts

**Anyone who visits the site can make one.** The Account panel has a
**Create account** button beside Sign in; it goes to Cognito's registration
form, which emails a code, and the account does not work until that code is
typed back in. There is no invite code, no allow-list, and nothing for you to
do here at all — not even for your own account. Open the site and press
**Create account**.

Which means the quotas are the whole of the cost control. [Their values and
where to change them](#the-limits-and-where-to-change-them) is the section to
read before you put this in front of anybody.

To see who has signed up:

```sh
aws cognito-idp list-users --region "$REGION" --user-pool-id "$USER_POOL" \
  --query 'Users[].[Username,UserStatus,UserCreateDate]' --output table
```

`UNCONFIRMED` means they started and never typed the code in; those accounts
cannot sign in and cannot queue anything.

To throw somebody out:

```sh
aws cognito-idp admin-delete-user --region "$REGION" \
  --user-pool-id "$USER_POOL" --username someone@example.com
```

That stops them signing in — and stops nothing else. Jobs they already queued
still run: the worker does not know who submitted what, and stopping one
mid-flight would leave a half-written result in the bucket. It also does not
stop them signing up again with the same address, because that is what open
sign-up means. If you need somebody kept out, close sign-up (below) and go back
to creating accounts yourself.

You can still make an account for somebody directly, which skips the
verification email:

```sh
aws cognito-idp admin-create-user \
  --region "$REGION" --user-pool-id "$USER_POOL" \
  --username someone@example.com \
  --user-attributes Name=email,Value=someone@example.com Name=email_verified,Value=true \
  --desired-delivery-mediums EMAIL
```

### Closing it again

One context value and a deploy. It is an in-place update: the pool keeps its
identity and every existing account survives.

```sh
cd deploy/aws/cdk
npx aws-cdk deploy -c proteincad:openSignUp=false
```

## 4. Build the model image

```sh
deploy/aws/worker/build.sh image
```

About thirty minutes, almost all of it installing torch and DGL — several times
over, because most of the models here want a torch of their own.
It starts a CodeBuild, prints the phase every minute, and finishes by telling
you what it pinned. Nothing runs on your machine but `start-build`.

A build argument per optional engine turns it off, for a deployment that does not
want it. All default to on, and `WITHOUT` is the way to ask:

```sh
WITHOUT=proteina deploy/aws/worker/build.sh image   # about fifteen GB less
WITHOUT=placer   deploy/aws/worker/build.sh image   # about four GB less
```

An image built without one fails that engine's jobs with a sentence naming the
flag, rather than with a stack trace.

It builds with `--platform linux/amd64` and pushes to ECR, then writes the
**digest** to the SSM parameter every machine reads at boot. There is no file to
edit and nothing to restart: the next machine created picks it up.

A digest rather than a tag, on purpose. A machine created on demand must not be
able to pull whatever happened to be pushed since somebody chose; the worker
refuses to start on `:latest`.

### Changing the model code later

**This step is not optional on day two.** `proteincad/colab_worker.py` is the
whole model side, and it reaches a GPU only by being baked into this image.
`cdk deploy` uploads the build context and stops there, so after editing the
worker:

```sh
cd deploy/aws/cdk && npx aws-cdk@2 deploy   # uploads the new context
deploy/aws/worker/build.sh image            # ~30 min: builds it, repins SSM
deploy/aws/worker/build.sh core             # ~10 min: the same, for the core image
```

Deploying without the second command leaves a stack that is completely up to
date running model code from whenever the image was last built. That has
happened and it is expensive to diagnose from the outside: a standalone
oligomer was refused because "the complex holds only the binder, so there is
no target to design against" — a sentence the worker had already stopped
containing — and the submitting side could not tell an old refusal from a real
one. Two things now make it visible:

- `deploy/aws/status.sh` compares the pinned image against the worker on disk
  and says how many days apart they are. Free, read-only, instant.
- Every job records which build of the model code ran it, and a job whose
  build is not the one here comes back with `worker_mismatch` saying so.

**A machine already running keeps the image it booted with.** The repin
applies to the next machine created, so let a running one idle off (or
`gpu_stop`) before trusting a result.

To watch it properly, or to drive CodeBuild directly:

```sh
aws logs tail "/aws/codebuild/$IMAGE_PROJECT" --follow

# what build.sh does, without build.sh
aws codebuild start-build --region "$REGION" --project-name "$IMAGE_PROJECT"

# what it pinned
aws ssm get-parameter --region "$REGION" --name "$IMAGE_PARAM" \
  --query Parameter.Value --output text
```

### The core image, and the switch

Optional, and off until you turn it on. **On this deployment it is on.** `core` holds RFdiffusion3, ProteinMPNN
and Boltz-1 over one torch, so a machine boots without pulling all 22 GB; the
image above is fetched when a job needs it.

```sh
deploy/aws/worker/build.sh core             # after cdk deploy
deploy/aws/worker/build.sh weights boltz1   # 3.9 GB
deploy/aws/boot-mode.sh split               # the next machine boots this way
deploy/aws/boot-mode.sh classic             # and back, with nothing to build or deploy
```

[docs/boot-modes.md](../../docs/boot-modes.md) has the numbers and the whole
revert; [docs/boltz.md](../../docs/boltz.md) is the model.

## 5. Fetch the weights

```sh
deploy/aws/worker/build.sh weights
```

About forty minutes. The same shape: a CodeBuild starts, and this one runs
[`publish-weights.py`](worker/publish-weights.py) beside the bucket. It fetches
the eight RFdiffusion checkpoints from the IPD, ProteinMPNN's
`vanilla_model_weights` from its repository and `facebook/esmfold_v1` from
Hugging Face; hashes everything; uploads it to `weights/`; and writes
`weights/manifest.json`. About 12.5 GB in and 12.5 GB out, over a link that is
not yours.

**PLACER has no step here at all, and that is not an omission.** Stage three's
weights are 61 MB checked into its own repository under BSD-3-Clause — a licence
whose notice says in so many words that it covers the weights as well as the
code — so they arrive with the checkout in step 4 and live in the image beside
it. There is nothing in the bucket, nothing in `manifest.json`, no mount, and
`models_for` returns an empty list for a placer job. Building the image is the
whole of deploying that model.

**The per-engine weights are not in that run, and a deployment is complete
without them.** ESM3 is the second backbone engine, Proteina-Complexa the third,
RFdiffusionAA the fourth and RFdiffusion3 the fifth; with all three of Proteina's
protocols they are 28 GB
that a deployment
using only RFdiffusion has no use for, so they are asked for by name:

```sh
deploy/aws/worker/build.sh weights esm3            # 5.5 GB
deploy/aws/worker/build.sh weights proteina        # 7.0 GB
deploy/aws/worker/build.sh weights rfdiffusion_aa  # 1.3 GB
deploy/aws/worker/build.sh weights rfdiffusion3    # 2.7 GB
deploy/aws/worker/build.sh weights boltz1          # 3.9 GB, the predictor
deploy/aws/worker/build.sh weights rpxdock_ilv_h   # 0.4 GB, docking
deploy/aws/worker/build.sh weights ligandmpnn      # 42 MB, the sequence designer that sees ligands
```

**If you publish one, publish RFdiffusion3's.** One checkpoint covers protein
binders, ligands and ions, active sites, DNA and RNA, symmetric assemblies and a
ring around an axle. It runs on the cheaper card: three `motif` jobs on a T4 on 29
November 2026, and the other ten protocols are still to be tried there — see
[docs/rfdiffusion3.md](../../docs/rfdiffusion3.md). It also needs its layer in
the image: `cdk deploy`, then `build.sh image`, and a machine started after that.
`WITHOUT=rfd3 deploy/aws/worker/build.sh image` ships without it.

RFdiffusionAA is one file and the cheapest to publish. It designs around a ligand
or a metal ion, which RFdiffusion3 also does, and it has not yet produced a design
here; publish RFdiffusion3's first. The checkpoint is
BSD and the licence covers the weights as well as the code, which is why it can
be in the bucket at all; it is size-checked on the way in and again before a
job runs, because a truncated torch pickle loads without complaining.

Proteina-Complexa's three protocols are three separate downloads, because each
loads its own denoiser *and* its own autoencoder and only one pair is read per
job. `proteina` is the protein-target model — the protocol the published binder
numbers came from — and the other two are the same again:

```sh
deploy/aws/worker/build.sh weights proteina_ligand  # 5.9 GB, small molecules
deploy/aws/worker/build.sh weights proteina_ame     # 5.9 GB, active sites
```

All six files are 19 GB, which is why they are not one download. A protocol
whose pair is not published is refused when it is submitted, by name, with the
command above in the message — the engine and its other protocols keep working.

None of them needs an account. NVIDIA serve them anonymously from NGC, over
the same URLs upstream's own download script uses, so there is no credential to
configure here.

**RFdiffusionAA needs no newer card, and no new credential.** It runs wherever
RFdiffusion does. What it will not do is symmetry — the model takes one protein
chain and one ligand — and the sequence it returns is a placeholder, so a job
on this engine is only finished after stage two. See
[docs/rfdiffusion-aa.md](../../docs/rfdiffusion-aa.md).

**Proteina-Complexa needs a GPU newer than the default.** The model card says
Ampere; a `g4dn` is Turing. The card is chosen at the Start button, so this is
not a redeploy — but `g6.xlarge` is about 1.5× the hourly rate, and a Proteina
job submitted while a `g4dn` happens to be up is refused rather than run. See
`gpu_cannot_run` in the machine status.

They are public and need no token. If the hub ever rate-limits the anonymous
download — which it does per address, and a machine created for a job has a new
one each time — a token helps, and it goes in Secrets Manager rather than on a
command line:

```sh
aws secretsmanager create-secret --region "$REGION" \
  --name proteincad/hf-token --secret-string 'hf_...'

cdk deploy -c proteincad:hfTokenSecret=proteincad/hf-token
```

That is optional and off by default. Note that naming a secret and not creating
it fails the build before it runs a command and before it writes a log line,
because CodeBuild resolves the value itself — so set one or the other, not the
name alone.

Idempotent: anything already in the bucket at the right size with the right hash
is skipped, so a run that fails halfway resumes. One model at a time, if you
only need to replace one:

```sh
deploy/aws/worker/build.sh weights esmfold
deploy/aws/worker/build.sh weights esm3        # the second engine, 5.5 GB
deploy/aws/worker/build.sh weights proteina    # the third, 7.0 GB

# the same, directly
aws codebuild start-build --region "$REGION" --project-name "$WEIGHTS_PROJECT" \
  --environment-variables-override name=ONLY,value=esmfold,type=PLAINTEXT

aws logs tail "/aws/codebuild/$WEIGHTS_PROJECT" --follow
```

When it finishes, there should be about 12.5 GB under `weights/` (32.8 GB on this
deployment, with the engines above) and a manifest beside it:

```sh
aws s3 ls --region "$REGION" --recursive --human-readable --summarize \
  "s3://$BUCKET/weights/" | tail -5

aws s3 cp --region "$REGION" "s3://$BUCKET/weights/manifest.json" - \
  | python3 -c "import json,sys; m=json.load(sys.stdin)['models']; \
      [print(f\"{k:<14}{v['bytes']/1e9:6.1f} GB  {len(v['files'])} file(s)\") for k,v in m.items()]"
```

**Nothing in the account can delete these.** There is a `Deny` on
`s3:DeleteObject` for `weights/*` in the bucket policy, because they came from
four different places and publishing them again is an afternoon. Re-publishing
still works — that is a `PutObject`.

> Both builds read the context `cdk deploy` uploaded. If you would rather run
> either on your own machine, both still work there — see the header comments
> in [`build.sh`](worker/build.sh) and
> [`publish-weights.py`](worker/publish-weights.py).

## 6. Point the website at it

Written straight from the outputs, so there is nothing to mistype:

```sh
cat > web/config.json <<EOF
{
  "api": "$API_URL",
  "auth": {
    "domain": "$LOGIN_DOMAIN",
    "clientId": "$CLIENT_ID",
    "redirect": "$APP_URL"
  }
}
EOF

python3 -m json.tool web/config.json      # and read it back
```

The stack also prints the same thing as one line, if you would rather copy it:

```sh
aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='ConfigJson'].OutputValue" --output text
```

None of those is a secret. A Cognito user pool client id is a public
identifier; the client is created without a secret precisely because a static
page cannot keep one. `tools/push-adumbra.sh` checks this file for anything
that looks like a credential and refuses to transfer if it finds one.

> `web/config.json` is gitignored **in this repository** — it belongs to one
> deployment rather than to the code. It is not gitignored in the adumbra
> repository, and it should not be: the site needs it.

```sh
tools/push-adumbra.sh
cd ../adumbra
npm run dev                  # look at it at /proteincad/
git add -A public/proteincad && git commit -m "proteinCAD: hosted API" && git push
```

### Or all of step 6 at once

```sh
deploy/aws/go-live.sh
```

Reads the stack, warns if the image or the weights are missing, writes
`web/config.json` from the outputs, runs the transfer checks and copies the
folder across. It refuses to run at all if the stack is not deployed, because
the order is the thing that goes wrong: **`config.json` has to be written
before the folder is copied.** A folder pushed without it gives a live page
with no Account section, no GPU panel and a Design tab reporting an outage —
which looks like a broken deployment and is really a missing file.

It stops short of the commit. Publishing is yours to do.

## 6b. Testing from localhost, if you want to

There are two different things you might mean by this, and only one of them
needs a deploy.

### Seeing it work, without AWS at all

```sh
python3 tools/preview_hosted.py
```

The real Lambda code and the real worker, against the stand-in AWS services in
`tools/fake_aws.py`. It writes a throwaway `web/config.json`, starts the viewer,
and puts your own config back on Ctrl-C. Everything is clickable: the Account
buttons, the GPU machine booting, models downloading with the megabytes
counting up, Run greying out until they are there.

It is worth knowing why you need it. `python3 -m proteincad` on its own shows
**no Account section at all** — not a broken one, none. Locally there are no
accounts and no API elsewhere, so a Sign in button would be offering something
that does not exist. The section appears only when `config.json` carries an
`auth` block.

What it cannot do is complete a sign-up: that needs a real user pool. Pressing
**Create account** goes to Cognito's `/signup` page and bounces off its error
page, because the client id in the throwaway config is invented.

### Signing up for real, from a local viewer

This is the narrower case: pointing a **local** viewer at the **deployed** API,
signing in for real, queueing a real job, watching a real machine start.

It is off by default, because an origin on this list can make authenticated
cross-origin requests with a token it obtained.

```sh
cd deploy/aws/cdk
npx aws-cdk deploy -c proteincad:devOrigins=http://localhost:8321
```

That one value is added in three places at once — the API's CORS, the bucket's
CORS (or a presigned result link will not load) and Cognito's callback and
logout URLs. Several are comma-separated:

```sh
npx aws-cdk deploy -c proteincad:devOrigins=http://localhost:8321,http://localhost:5173
```

Then point a local `config.json` at the deployed API, with the **local** URL as
the redirect:

```sh
cat > web/config.json <<EOF
{
  "api": "$API_URL",
  "auth": {
    "domain": "$LOGIN_DOMAIN",
    "clientId": "$CLIENT_ID",
    "redirect": "http://localhost:8321/"
  }
}
EOF

PROTEINCAD_PORT=8321 python3 -m proteincad
```

Then open **`http://localhost:8321/`** — not `127.0.0.1`. Cognito permits a
plain-HTTP callback for the hostname `localhost` and for nothing else; the two
are the same machine and different strings. The stack refuses a `127.0.0.1` dev
origin at synth time rather than letting you find out twelve minutes into a
deploy.

Take it out again when you are done:

```sh
npx aws-cdk deploy -c proteincad:devOrigins=
rm web/config.json     # or put the production one back
```

## 7. Check it from a clean browser

Open a private window and go to `https://adumbra.burakayy.com/proteincad/`.

| | what should happen |
|---|---|
| the page loads | structures, styles, selection, export all work **signed out** |
| Account | two buttons: **Create account** and **Sign in** |
| press **Create account** | Cognito's registration form, a code by email, and back where you were with your structures still loaded |
| press **Sign in** afterwards | straight back in |
| GPU machine | state `gone`, **Start GPU machine** offered. No stop and no terminate anywhere; once one is running, **Retire** asks it to stand down after the work in hand |
| Run design | **disabled**, saying "Start the GPU machine, then download RFdiffusion." |
| press Start | `launching` → `booting` (with the stage it is on) → `ready`, about three minutes in split mode and nine in classic |
| press Download on RFdiffusion | a byte counter that moves, then `✓ ready` |
| Run design | now enabled |
| pick a site, Run | queued, then running |
| the job finishes | Load puts the design in the scene, on target |
| the sequence button | never disabled. Pressed before ProteinMPNN and Boltz-1 (ESMFold in classic mode) are there, it says what is missing and starts the download; press it again once they are |

Then two things that matter more than any of that.

**Submitting without pressing anything.** The panel holds Run until the machine
and the weights are ready; the API does not, and the agent submits through the
API. With no machine up, ask the agent for a design and approve it. The job should
be accepted, a machine should start for it, and the job's stage should read
`fetching the models this job needs`.

**The machine going away.** Note the time, walk away for twenty minutes,
and then:

```sh
aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:proteincad:role,Values=worker \
            Name=instance-state-name,Values=pending,running,stopping \
  --query 'Reservations[].Instances[].InstanceId' --output text
```

It should print nothing. **Do not leave this step until you have seen that
once.** It is the difference between a few dollars a month and four hundred.

## 8. Tear down the old app box

Skip this if you never built [PUBLIC-DEPLOY.md](PUBLIC-DEPLOY.md). If you did,
do all five: that box runs `server.py`, which has no authentication and allows
every origin, and leaving it up keeps an open door behind the locked one.

1. **Delete the Pages Function** `functions/proteincad/api/[[path]].js` from the
   adumbra checkout, commit and push. The viewer now calls API Gateway directly.
2. **Remove the Pages variables** `PROTEINCAD_ORIGIN` and `PROTEINCAD_EDGE_KEY`,
   in Production and Preview both.
3. **Terminate the `t4g.small`.** Check the id twice.
4. **Release the Elastic IP** — an unattached one bills about $3.60/month for
   doing nothing. `aws ec2 release-address --allocation-id eipalloc-…`
5. **Delete the DNS record** for `proteincad-api.…`, and the old
   `proteincad-web` and `proteincad-gpu` security groups.

If you also built the older stopped-instance GPU box from
[README.md](README.md), terminate that too and delete its 200 GB volume. It is
$16 a month of nothing.

---

## When something is wrong

| what you see | where to look |
|---|---|
| "AWS has no g4dn.xlarge to spare…" | real, and usually clears in minutes. Press Start again, or pick the other card — a different type is a different capacity pool. If it never clears, check the GPU quota above. |
| "this deployment will not start a …" | the type is not in `proteincad:instanceTypes` or `proteincad:cpuInstanceTypes`, or not in `GPUS`/`CPUS` in `proteincad/colab_worker.py`. The message lists what it does offer. |
| "… is a machine with no GPU in it, and this deployment has no CPU fleet" | a cardless type was asked for on a stack deployed with `cpuInstanceTypes` empty. Deploy with it set; nothing else has to change. |
| "this job needs a GPU and it was picked up by a machine that has none" | a job needing a card reached the cardless lane. Submit it again — the lane is chosen at submission, and a machine running older code than the Lambda is the way the two can disagree. |
| "AWS refused to start a … : UnauthorizedOperation" | the IAM policy does not allow that type yet, which means the catalogue grew since the last deploy. Deploy the stack. |
| the machine sits on `booting` forever | the boot script failed — get a shell (below) and read `/var/log/proteincad-boot.log` |
| a build fails | `aws logs tail "/aws/codebuild/$IMAGE_PROJECT" --since 2h`, or `$WEIGHTS_PROJECT` |
| the machine will not start, "no pinned image in SSM" | step 4 has not run, or it failed. `deploy/aws/worker/build.sh image` |
| the image build ends `FAILED in phase COMPLETED`, with `ModuleNotFoundError: No module named 'dgl'` at the import check | the setup step could not fetch a DGL wheel, and the line that says why is above it in the log: `aws logs tail /aws/codebuild/proteincad-image --since 2h`. It names which of the three causes it was — nothing answered, nothing built for this Python, or listed-and-refused. For the first, DGL's host has moved: see `DGL_HOSTS` in `colab_worker.py`. `data.dgl.ai` lapsed onto parking nameservers in November 2026 and now SERVFAILs everywhere, which took every build down until the bucket it was a CNAME for was named directly |
| the image build ends `FAILED in phase COMPLETED` on the step that checks PLACER, with `placer setup finished with 1` above it and `no DGL wheel for cp310 ... that the server will serve` above that | DGL has no servable wheel for the torch PLACER's upstream pins. That pin is a preference, not a pin: `setup_placer` asks `resolve_dgl` for `PLACER_TORCH`+`PLACER_CUDA` first and moves to the newest stack whose wheels the bucket will actually part with, saying so in the log when it does. If even that finds nothing, the whole bucket is refusing and the sentence says which of the three causes it was. To ship the other three models meanwhile, build with `--build-arg WITH_PLACER=0` — PLACER is the only step whose failure is fatal to models that have nothing to do with it |
| the image build ends `FAILED in phase COMPLETED` on the step that checks PLACER or RFdiffusionAA, with `No module named pip` repeated once per install above it and `ModuleNotFoundError: No module named 'torch'` in the gate | one cause, not six: the virtualenv has no pip. `uv venv` makes an environment without one, and every install in `colab_worker.py` goes through `python -m pip`. PLACER and RFdiffusionAA are the only two engines whose virtualenv that file builds itself -- ESM3 gets a plain `venv` and Proteina is built by upstream's `uv pip` -- so they are the only two that could show it, and only on the image, since uv is not on a Mac or a fresh Colab runtime. Fixed by `uv venv --seed` in `venv_command`, with `ensure_pip` refusing once and by name if it ever recurs. This took down every build from 25 to 27 November 2026 and is why neither engine had run |
| the image build ends `FAILED in phase COMPLETED` on the PLACER or RFdiffusionAA gate with `ModuleNotFoundError: No module named 'openbabel'` | almost certainly not openbabel. pip installs a group or none of it, and the gate reports whichever package of the group it imports first, so the cause is the `ERROR: ` line in pip's own output well above it. `e3nn==0.5.4` did this twice: PyPI has never published it, and it took openbabel-wheel, opt_einsum, networkx, pandas and scipy with it. `python3 tools/check_pins.py` asks the index about every pin in `colab_worker.py` in three seconds, and `build.sh image` now runs it before starting. The step summary also names the refused requirement now, rather than repeating the command |
| the panel sits on **`booting` — downloading the model software** for fifteen minutes and then the machine disappears, with the job still queued | the image pull ran out of disk. Docker defaults to the *containerd image store*, under which `data-root` governs volumes and container metadata while image layers go to containerd's own root at `/var/lib/containerd` — on the DLAMI's 100 GB root volume, which it already fills to about 96 GB. `docker info` names the store in one word: `overlayfs` is the containerd snapshotter and ignores `data-root`, `overlay2` is the classic driver and obeys it. The boot now bind-mounts `/var/lib/containerd` onto the instance store beside `/mnt/fast/docker`, checks the free gigabytes against `IMAGE_UNPACKED_GB` before pulling, and writes the reason into the machine record as `state=failed` instead of echoing `image pull failed` into a log on a machine that is about to stop existing. Worth knowing: the four-engine image is 18 GB compressed against October's 9.7, so a boot that used to fit no longer did |
| **no machine ever starts by itself** for a queued job, and a machine that is up **never turns itself off** | both are the same typo. `ApproximateNumberOfMessagesVisible` is not an SQS attribute — the depth of a queue is `ApproximateNumberOfMessages` — and one invalid name rejects the whole `GetQueueAttributes` call. The waker treats an unreadable queue as nothing waiting, so it never launched; the worker treats one as *cannot prove it is empty*, so it never stopped. Both are silent by design, and `tools/fake_aws.py` answered to the invented name, so every check passed. The fake now refuses names SQS does not have. To see the real answer: `aws sqs get-queue-attributes --queue-url <url> --attribute-names ApproximateNumberOfMessages` |
| a job is refused for a checkpoint belonging to a **different engine** — an RFdiffusionAA job told it needs `Base_ckpt.pt`, `Present: nothing` | the image predates the engine. `engine_of` resolves a name it does not recognise to RFdiffusion, which is right for a spec with no `engine` key and wrong for one naming an engine added after the image was built, so the job is checked and billed as the wrong engine on a mount holding exactly the weights it asked for. `cdk deploy` does not replace the image: `deploy/aws/worker/build.sh image` does and nothing else does. The panel's `stale_image` banner and the sentence under the engine picker say this before a job is submitted; `gpu_status` hands the agent the same sentence |
| an engine is in the menu and the machine will not run it | `gpu_cannot_run` carries the reason per engine and there are two: the card is too old for it (retire the machine and start a different one) or the model image does not have it (rebuild — a different card changes nothing). An image built with `WITHOUT=rfaa` or `WITHOUT=placer` reports the engines it actually has, so the one left out is greyed rather than offered |
| a job fails for a reason the worker on disk no longer has | the image is older than the code. `deploy/aws/status.sh` says by how long; a job that came back with `worker_mismatch` already said so. `cdk deploy` then `build.sh image`, and let any running machine idle off |
| every launch fails immediately | the vCPU quota, or `RunInstances` being refused — check the submit Lambda's logs |
| a PLACER job ends in `KeyError: 'N'`, or a build in `openbabel cannot load` | the image has no `libX11`, `libXext` or `libXrender`, and openbabel's plugins need all three. It imports without them and reads nothing. Images up to `build-25` are like this: `cdk deploy`, then `build.sh image`, then a new machine |
| a model fails its checksum | the copy in the bucket is damaged; re-run `publish-weights.py`, which will skip the good ones |
| "The proteinCAD API is not answering" | `aws logs tail /aws/lambda/proteincad-Api… --follow` |
| every call is 401 | signed out, or the token expired. The panel says so. |
| sign-in loops back signed out | `redirect` in config.json must match a Cognito callback URL **exactly**, trailing slash and all |
| CORS errors in the console | `proteincad:origin` in cdk.json is not the origin the page is served from |
| jobs queue and nothing runs | is there a machine? Is the worker up? `journalctl -u proteincad-sqs` |
| "that download link has expired" | presigned links last five minutes. Refresh the job list. |
| jobs vanish | the dead letter queue — a message that killed the worker twice |
| **a machine that never goes away** | the worker is not running, or it cannot read the queue depth. This is the only thing that stops it, so look now. |

## Getting a shell on a running machine

The GPU machine has no inbound rules — no port 22, no key pair, nothing. Session
Manager gets you in anyway: the instance role carries
`AmazonSSMManagedInstanceCore`, and the boot script makes sure the agent is
running before it does anything that might fail.

```sh
BOX=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:proteincad:role,Values=worker \
            Name=instance-state-name,Values=pending,running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)

aws ssm start-session --target "$BOX"
```

This works because the instance role carries the AWS-managed policy
`AmazonSSMManagedInstanceCore`, and for no other reason — there is no key pair,
no bastion and no inbound rule anywhere in the stack. To satisfy yourself:

```sh
aws iam list-attached-role-policies \
  --role-name "$(aws cloudformation describe-stack-resource --region "$REGION" \
      --stack-name "$STACK" --logical-resource-id WorkerRole \
      --query 'StackResourceDetail.PhysicalResourceId' --output text)" \
  --query 'AttachedPolicies[].PolicyName' --output text
```

(If that fails with "not connected", give the agent a minute after boot. If it
keeps failing, install the Session Manager plugin for the AWS CLI.)

Once you are in:

```sh
sudo cat /var/log/proteincad-boot.log     # the first ninety seconds
journalctl -u proteincad-sqs -f           # the worker
docker ps                                  # is a job running
ls -la /mnt/fast/weights                    # which models have arrived
df -h /mnt/fast                             # the instance store
nvidia-smi                                  # the card
```

Remember it is a machine that does not exist most of the time: there is nothing
to get a shell on unless somebody has started one, and it will shut itself down
under you after twenty idle minutes. Your session going dead is that working.

Useful things to have to hand:

```sh
# is there a machine, and what does it think it is doing?
aws dynamodb query --region "$REGION" --table-name "$TABLE" \
  --key-condition-expression 'pk = :p' \
  --expression-attribute-values '{":p":{"S":"MACHINE"}}' --output json

# how deep is the queue
aws sqs get-queue-attributes --region "$REGION" --queue-url "$QUEUE" \
  --attribute-names ApproximateNumberOfMessages \
                    ApproximateNumberOfMessagesNotVisible

# anything that killed the worker twice
aws sqs receive-message --region "$REGION" --queue-url "$DLQ" --max-number-of-messages 10

# what the machines are pinned to
aws ssm get-parameter --region "$REGION" --name "$IMAGE_PARAM" \
  --query Parameter.Value --output text

# the Lambdas, by their CloudFormation-generated names
for fn in Api Submit Waker; do
  name=$(aws cloudformation describe-stack-resource --region "$REGION" \
    --stack-name "$STACK" --logical-resource-id "$fn" \
    --query 'StackResourceDetail.PhysicalResourceId' --output text)
  echo "$fn -> /aws/lambda/$name"
done
```

## Changing the limits

Context values, so changing one is a re-deploy and nothing else:

```sh
cd deploy/aws/cdk
npx aws-cdk deploy \
  -c proteincad:machineStarts=3 \
  -c proteincad:globalDailyLaunches=10 \
  -c proteincad:idleMinutes=30
```

The five that bound the bill. The first, second and fourth are *personal*: an owner is
exempt from them while `ownerQuotas` is `off`, which is how this ships. The third and
fifth count everybody together and always apply:

| | default | |
|---|---|---|
| `dailyJobs` | 20 | jobs per user per UTC day |
| `concurrentJobs` | 2 | queued or running, per user |
| `globalDailyJobs` | 100 | jobs by everyone together |
| `machineStarts` | 5 | machine starts per user per day |
| `globalDailyLaunches` | 20 | launches by everyone together |

And two that apply to everybody who is not on `proteincad:owners`. Both are
**0 as shipped, which closes the GPU to them** (see
[Who can use the GPU](#who-can-use-the-gpu)):

| | now | |
|---|---|---|
| `guestDailyJobs` | 0 | jobs per guest per UTC day. Zero means none at all, and not "a small number" |
| `guestGlobalDailyJobs` | 0 | jobs by all guests together |

Plus `idleMinutes`, which is the one that matters most. It is 20: cheap if people
mostly send one job and walk away. If they work in long sittings, thirty or
forty-five wastes less of their time.

## The limits, and where to change them

With sign-up open, these are the only thing standing between a public form and
a bill. Every one is a context value in
[`deploy/aws/cdk/cdk.json`](cdk/cdk.json), overridable per deploy with `-c`.

| context value | now | what it bounds |
|---|---|---|
| `proteincad:owners` | *your address* | who gets the owner's allowance; everybody else is a guest. Empty means there are no guests and one allowance for all |
| `proteincad:ownerQuotas` | **off** | `off` lifts `dailyJobs`, `concurrentJobs` and `machineStarts` for an owner and only an owner. Anything else keeps them, and so does an empty `owners`. The two `global` caps below still apply to everyone |
| `proteincad:dailyJobs` | **20** | jobs one owner may run per UTC day, while `ownerQuotas` is not `off` |
| `proteincad:guestDailyJobs` | **0** | jobs one guest may run per UTC day. **0 closes the GPU to guests** |
| `proteincad:guestGlobalDailyJobs` | **0** | jobs by all guests together, per day |
| `proteincad:concurrentJobs` | **2** | jobs one person may have queued or running at once |
| `proteincad:machineStarts` | **5** | times one person may start a machine per day, counted per fleet |
| `proteincad:globalDailyJobs` | **100** | jobs by everyone together, per day |
| `proteincad:globalDailyLaunches` | **20** | machine starts by everyone together, per day, counted per fleet |
| `proteincad:instanceTypes` | **g4dn.xlarge,g6.xlarge** | the cards Start offers; the first is the default |
| `proteincad:cpuInstanceTypes` | **c7i.2xlarge,c7i.4xlarge** | the machines with no card. *Empty* means there is no second fleet at all |
| `proteincad:idleMinutes` | **20** | idle minutes before the machine shuts itself down |
| `proteincad:maxDesigns` | **8** | designs in a single job, for everybody who still has personal caps |
| `proteincad:ownerMaxDesigns` | **64** | the same, for an owner while `ownerQuotas` is `off`; never below `maxDesigns`. A ceiling against typos, not a budget: the one-hour wall is what really bounds a job |
| `proteincad:accountMb` | **5120** | megabytes of campaigns and settings one owner may keep with their account |
| `proteincad:guestAccountMb` | **250** | the same, for a guest. Each object is also capped at 25 MB and a campaign at 2000 objects, in `cloud_api.py` |
| `proteincad:budgetUsd` | **120** | the monthly figure the alert fires against |
| `proteincad:budgetEmail` | *empty* | **who gets told.** No email, no alert |

Change one and deploy; nothing else moves.

```sh
cd deploy/aws/cdk
npx aws-cdk deploy \
  -c proteincad:globalDailyJobs=30 \
  -c proteincad:budgetEmail=you@example.com
```

Or edit `cdk.json` if you would rather they were written down.

### The number worth doing arithmetic on

**With the guest tier on, strangers are bounded at ten jobs a day**, which at
fifteen minutes each is two and a half GPU hours: about $1.35 a day, $41 a month.
Read the rest of this section as what happens if you raise `guestGlobalDailyJobs`,
clear `proteincad:owners`, or add many owners. Each owner has `dailyJobs`.

**Without it, `globalDailyJobs` is the one that binds, and at 100 it does not bind at all.**

A design job occupies the GPU for roughly fifteen minutes. A hundred of them is
twenty-five hours of work, which is more than a day has — so at the default the
queue would never empty, the idle timer would never fire, and the machine would
simply stay up:

```
24 h/day × $0.54/h  ≈  $13/day  ≈  $390/month
```

That is the worst case with sign-up open, and it is reached by a dozen
enthusiastic strangers rather than by anything going wrong. To make the cap
actually cap something, pick the daily spend you are willing to see and divide:

| `globalDailyJobs` | GPU hours/day | roughly |
|---|---|---|
| 100 *(now)* | capped only by the clock | **$390 / month** |
| 40 | 10 | $160 / month |
| **30** | 7.5 | **$120 / month** |
| 15 | 3.75 | $60 / month |

Thirty is the value that matches the $120 budget alert, which is otherwise
telling you about a month you can no longer change. A per-user cap alone is not
the protection — the whole point of open sign-up is that the number of users is
not something you control — which is why the guest pool exists.

## What has and has not been tried

The Lambda code, the launch lock, the zone fallback, the quota arithmetic, the
weight download and its checksum, the retry policy and the idle shutdown are all
exercised by `python3 tools/check_cloud.py` against stand-in AWS services. The
whole hosted path — sign in, start a machine, watch it boot, download two models
in parallel, submit, fetch the result, and the capacity-failure message — has
been driven in a browser against those same stand-ins.

Beyond the stand-ins, this is a live deployment: the stack, all three CodeBuilds,
machine launches, on-demand weights, split boot, the on-demand classic pull and
real model runs on a T4 have all happened. Which engines have produced something
and which have not is kept in one place, [docs/status.md](../../docs/status.md).
`python3 tools/check_stack.py` asserts the template's security properties —
including that the image is built for `linux/amd64` and that the machine can be
reached with Session Manager.

Not seen: the five-minute waker launching anything. Every `RunInstances` CloudTrail
has kept since 1 October came from the submit Lambda, and until its SQS fix the
waker could not read the queue at all. And no budget alarm is set.

**The cardless fleet, specifically.** Its lane choice, its launch, its separate
records and counters, the refusal of a design job on a machine with no card,
and a card draining both lanes are all exercised in `tools/check_cloud.py`;
`tools/check_stack.py` asserts that the second launch template boots a machine
that writes the other record and reads only its own queue, and that IAM pins
each template to its own fleet's instance types.

What is **not** proven here is the one thing no stand-in can prove: that the
model image's PLACER environment runs a model on a machine with no NVIDIA
driver and no `--gpus` flag. There is real evidence short of that — the image
build runs `import torch, dgl, se3_transformer, PLACER` inside that
environment, in CodeBuild, on a CPU-only machine, and fails the build if it
does not work — and PLACER selects its own device, which is upstream's design
and how it runs on a laptop. But an import is not a run. The first cardless
machine should be given a 10-sample `pocket` score and watched; if the
container dies on a CUDA library it cannot find, that is a build-arg fix in
the image, not a change to any of the above.

On a fresh account the likeliest place to stumble is the **image build**, where
`colab_worker.py setup` resolves torch and DGL against an index that has been
unreliable before. The build fails on an explicit import check rather than at the
first job, which is the point of that check.
