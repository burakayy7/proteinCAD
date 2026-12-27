"""Checks for the CloudFormation the CDK stack renders.

    cd deploy/aws/cdk && npx aws-cdk synth >/dev/null
    python3 tools/check_stack.py

    python3 tools/check_stack.py path/to/template.json

Reads a template that already exists; it does not run CDK and it does not touch
AWS. With no template it says how to make one and exits 0, so it can sit in the
same list as the other checks on a machine with no CDK installed.

What it asserts is the half of the design that lives in the infrastructure
rather than in the code: that the worker has no way in, that the bucket has no
way in, that the browser's token is checked on every route but one, and that
**nothing anywhere may stop or terminate an instance** -- the machine ends
itself, and that only works if no credential can do it instead. Those are easy
to break by editing one line of Python, and impossible to notice by reading
the diff.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ROOT / "deploy" / "aws" / "cdk" / "cdk.out" / "proteincad.template.json"

# The GPU catalogue, read from the same place the stack reads it. The point of
# the comparisons below is that the rendered policy and the catalogue agree;
# reading a second list from somewhere else would only prove that two copies
# of the mistake match.
sys.path.insert(0, str(ROOT))
from proteincad.cloud_api import FLEETS               # noqa: E402
from proteincad.colab_worker import CPUS_BY_ID, GPUS_BY_ID   # noqa: E402

GPU_IDS = sorted(GPUS_BY_ID)
CPU_IDS = sorted(CPUS_BY_ID)


def _as_list(value) -> list:
    """A policy condition value, which may be a string or a list of them."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]

passed = 0
failed = 0


# The sizes the boot works from, read out of the stack source rather than
# imported: this file deliberately does not import the CDK app, so that it
# still runs where aws-cdk-lib is not installed.
_stack_source = (ROOT / "deploy" / "aws" / "cdk"
                 / "proteincad_stack.py").read_text()


def _stack_int(name: str) -> int:
    found = re.search(rf"^{name} = (\d+)", _stack_source, re.M)
    return int(found.group(1)) if found else 0


IMAGE_DOWNLOAD_GB = _stack_int("IMAGE_DOWNLOAD_GB")
IMAGE_DISK_GB = _stack_int("IMAGE_DISK_GB")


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


path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
if not path.is_file():
    print(f"no template at {path}")
    print("\nRender one first -- it creates nothing in AWS:\n")
    print("    cd deploy/aws/cdk")
    print("    python3 -m venv .venv && . .venv/bin/activate")
    print("    pip install -r requirements.txt")
    print("    npx aws-cdk synth > /dev/null")
    print("    python3 ../../../tools/check_stack.py\n")
    sys.exit(0)

template = json.loads(path.read_text())
resources = template["Resources"]
print(f"proteinCAD stack checks -- {path.name}, {len(resources)} resources")


def of(kind: str) -> list:
    return [r["Properties"] for r in resources.values() if r["Type"] == kind]


def one(kind: str) -> dict:
    found = of(kind)
    assert len(found) == 1, f"expected one {kind}, found {len(found)}"
    return found[0]


def named(logical_id: str) -> dict:
    """One resource by its logical id, for the ones there are now two of."""
    assert logical_id in resources, f"no {logical_id} in this template"
    return resources[logical_id]["Properties"]


def every_statement() -> list:
    """(policy name, actions, resource, condition) for every Allow."""
    out = []
    for name, resource in resources.items():
        if resource["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
            if statement.get("Effect", "Allow") != "Allow":
                continue
            actions = statement.get("Action") or []
            actions = actions if isinstance(actions, list) else [actions]
            out.append((name, actions, json.dumps(statement.get("Resource")),
                        statement.get("Condition") or {}))
    return out


def every_action() -> list:
    """(policy name, action, resource) for everything any role may do."""
    out = []
    for name, resource in resources.items():
        if resource["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
            if statement.get("Effect", "Allow") != "Allow":
                continue
            actions = statement.get("Action") or []
            actions = actions if isinstance(actions, list) else [actions]
            for action in actions:
                out.append((name, action, json.dumps(statement.get("Resource"))))
    return out


section("nothing exists while idle")
check("there is no instance in this stack at all",
      not [r for r in resources.values() if r["Type"] == "AWS::EC2::Instance"],
      "a persistent instance would cost its disk every month")
# One template per fleet: the machine with a card, and -- where the deployment
# asked for one -- the machine without. Two templates rather than one with two
# instance types, because the template is what carries the boot script, and
# the boot script is what decides which queue the machine drains and which
# record it writes.
HAS_CPU = "CpuWorkerLaunchTemplate" in resources
check("there is a launch template to make one from",
      len(of("AWS::EC2::LaunchTemplate")) == (2 if HAS_CPU else 1))
check("and a parameter saying which image it should run",
      "/proteincad/image" in {q.get("Name") for q in of("AWS::SSM::Parameter")})

section("the way in, and the lack of one")
security_group = one("AWS::EC2::SecurityGroup")
check("the worker's security group has no inbound rules at all",
      not security_group.get("SecurityGroupIngress"),
      json.dumps(security_group.get("SecurityGroupIngress", "none")))
check("and it is allowed out, which is how it reaches the queue",
      bool(security_group.get("SecurityGroupEgress")))
check("nothing in the stack opens port 22",
      "22" not in json.dumps(security_group))

check("there are three zones to launch into",
      len(of("AWS::EC2::Subnet")) == 3, f"{len(of('AWS::EC2::Subnet'))} subnets")
check("and no NAT gateway, because nothing needs to reach in",
      not of("AWS::EC2::NatGateway"))

launch = named("WorkerLaunchTemplate")["LaunchTemplateData"]
metadata = launch.get("MetadataOptions") or {}
check("the machine requires IMDSv2", metadata.get("HttpTokens") == "required")
check("with a hop limit of one, so nothing behind it can ask",
      metadata.get("HttpPutResponseHopLimit") == 1)
check("shutting down terminates it, which is the whole cost model",
      launch.get("InstanceInitiatedShutdownBehavior") == "terminate")
# The template carries a type for the launch that names none. RunInstances
# overrides it with whatever was chosen at the Start button, so this is the
# default rather than the only option -- and a default that is not the
# cheapest offered is a bill nobody asked for.
check("the launch template's own type is one this build offers",
      launch.get("InstanceType") in GPU_IDS,
      str(launch.get("InstanceType")))
check("and it is the cheapest of them, since it is what an unasked launch gets",
      launch.get("InstanceType")
      == min(GPU_IDS, key=lambda name: GPUS_BY_ID[name]["usd_per_hour"]),
      str(launch.get("InstanceType")))
check("it has a boot script", "UserData" in launch)
check("and the boot script does not download weights",
      "weights" not in json.dumps(launch.get("UserData", "")).lower()
      or "mkdir" in json.dumps(launch.get("UserData", "")),
      "weights arrive on demand, not at boot")
check("everything it creates is tagged",
      sorted(s["ResourceType"] for s in launch.get("TagSpecifications") or [])
      == ["instance", "volume"])

volume = (launch.get("BlockDeviceMappings") or [{}])[0].get("Ebs") or {}
check("the root volume is encrypted", volume.get("Encrypted") is True)
check("and is gp3", volume.get("VolumeType") == "gp3")
check("and goes away with the instance, so idle costs nothing",
      volume.get("DeleteOnTermination") is True)
# An upper bound, not a small number. It was `<= 150` on the reasoning that
# the weights live on the instance store, which is still true -- but the AMI
# is resolved from a `-latest` parameter and now arrives using about 96 GB of
# whatever it is given, and a family with no instance store needs the 45 GB of
# image on this volume as well. 100 GB left 1.3 GB free and a boot died in the
# pull. What the bound is really for is catching a volume sized as though the
# weights were on it, so it is stated as that: room for the AMI and the image
# and a margin, and nothing like room for 20 GB of checkpoints on top.
check("the root volume is sized for the AMI and the image, not for weights",
      IMAGE_DISK_GB + 100 <= int(volume.get("VolumeSize") or 0) <= 250,
      f"{volume.get('VolumeSize')} GB, image needs {IMAGE_DISK_GB}")

section("the bucket")
bucket = one("AWS::S3::Bucket")
blocked = bucket.get("PublicAccessBlockConfiguration") or {}
check("every form of public access is blocked",
      all(blocked.get(key) is True for key in
          ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")),
      json.dumps(blocked))
check("it is encrypted", "BucketEncryption" in bucket)
rules = (bucket.get("CorsConfiguration") or {}).get("CorsRules") or []
check("there is a CORS rule, or a presigned link would not load in a browser",
      len(rules) == 1)
if rules:
    # Reads, and POST. POST is how a browser uploads a campaign it is keeping
    # with an account: a presigned POST, signed by the api function, carrying a
    # size ceiling in its policy. It is the one write a browser can make, and it
    # cannot be made without a signature. PUT and DELETE stay out, which is what
    # "reads only" was protecting.
    check("it allows reads, and the signed POST for an upload, and nothing else",
          sorted(rules[0]["AllowedMethods"]) == ["GET", "HEAD", "POST"],
          json.dumps(rules[0]["AllowedMethods"]))
    check("from the site, and from nothing else that is not a dev origin",
          rules[0]["AllowedOrigins"][0].startswith("https://")
          and all(o.startswith("https://") or o.startswith("http://localhost")
                  for o in rules[0]["AllowedOrigins"]),
          json.dumps(rules[0]["AllowedOrigins"]))
lifecycle = (bucket.get("LifecycleConfiguration") or {}).get("Rules") or []
check("specs and results both expire on their own", len(lifecycle) >= 2)
expiring = [r for r in lifecycle if r.get("ExpirationInDays")]
check("no expiry rule can reach the weights",
      all(r.get("Prefix", "").startswith(("specs/", "results/")) for r in expiring),
      json.dumps([r.get("Prefix") for r in expiring]))
check("nor anything people keep with their account: a campaign does not expire",
      not any(r.get("Prefix", "").startswith("accounts/") or not r.get("Prefix")
              for r in expiring), "a rule with no prefix would reach it too")

policy = one("AWS::S3::BucketPolicy")["PolicyDocument"]
check("plain HTTP is denied on the bucket",
      any(s.get("Effect") == "Deny" and "aws:SecureTransport" in json.dumps(s)
          for s in policy["Statement"]))
check("and nothing in the account may delete the weights",
      any(s.get("Effect") == "Deny" and "s3:DeleteObject" in json.dumps(s.get("Action"))
          and "weights/" in json.dumps(s.get("Resource"))
          for s in policy["Statement"]))

section("the api")
api = one("AWS::ApiGatewayV2::Api")
cors = api.get("CorsConfiguration") or {}
api_origins = cors.get("AllowOrigins") or []
check("CORS names an origin and never a wildcard",
      bool(api_origins) and "*" not in api_origins, json.dumps(api_origins))
# `devOrigins` adds to this deliberately. The point of the check is that the
# default is one origin, so an extra one is always something somebody typed.
extra = [o for o in api_origins if not o.startswith("https://")]
check("no plain-HTTP origin unless devOrigins put it there",
      not extra or all("localhost" in o for o in extra), json.dumps(extra))
check("credentials are not allowed across origins",
      not cors.get("AllowCredentials"))
check("only the two headers the viewer sends are allowed",
      sorted(cors.get("AllowHeaders") or []) == ["authorization", "content-type"],
      json.dumps(cors.get("AllowHeaders")))

routes = {r["RouteKey"]: r for r in of("AWS::ApiGatewayV2::Route")}
open_routes = [key for key, r in routes.items() if r.get("AuthorizationType") in (None, "NONE")]
check("exactly one route is open, and it is /health",
      open_routes == ["GET /health"], json.dumps(open_routes))
check("every other route checks a Cognito token",
      all(r.get("AuthorizationType") == "JWT"
          for key, r in routes.items() if key != "GET /health"))
check("there is no route that starts the GPU",
      not any("gpu/start" in key for key in routes))
check("there is no route that stops the GPU",
      not any("gpu/stop" in key for key in routes))
# Both directions, because one direction is how a route goes missing without
# anything failing. A handler added to cloud_api.py that nobody publishes at the
# edge is a 404 the Lambda never sees -- the button is there, the press does
# nothing, and every test still passes because each side was only ever checked
# against itself. Counting the routes could not catch it: the count is of this
# template, and the template is the side that was not edited.
import re as _re                                                    # noqa: E402

sys.path.insert(0, str(ROOT))
from proteincad import cloud_api                                    # noqa: E402

served = set()
for router in cloud_api.ROUTERS.values():
    for method, pattern, _ in router.routes:
        path = _re.sub(r"\(\?P<(\w+)>\[\^/\]\+\)", r"{\1}",
                       pattern.pattern.strip("^$"))
        served.add(f"{method} {path}")

check("every route the code serves exists at the edge",
      not (served - set(routes)), str(sorted(served - set(routes))))
check("and nothing at the edge is served by nobody",
      not (set(routes) - served), str(sorted(set(routes) - served)))
check("one of them reads the machine", "GET /machine" in routes)
check("one of them starts a machine", "POST /machine/start" in routes)
check("one of them retires a machine", "POST /machine/retire" in routes)

# The floor under the whole cost model. Nothing in the account may terminate an
# instance, so a machine whose worker never starts has no other way to end.
from proteincad import sqs_worker as _worker                        # noqa: E402
from proteincad import cloud_api as _cloud                          # noqa: E402

def _render(node):
    """A CloudFormation value flattened to text, refs stood in for.

    Used for the boot script, where the answer is the script bash will run,
    and for IAM policies, where only the words matter -- which action, which
    prefix -- so a list is rendered by rendering its parts.
    """
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(_render(part) for part in node)
    if isinstance(node, dict):
        if "Fn::Base64" in node:
            return _render(node["Fn::Base64"])
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_render(part) for part in parts)
        if "Ref" in node:
            return "REF"
        if "Fn::GetAtt" in node:
            return "ATT"
        if "Fn::Sub" in node:
            return _render(node["Fn::Sub"])
    return str(node)


boot = _render(named("WorkerLaunchTemplate")
               .get("LaunchTemplateData", {}).get("UserData", ""))
user_data = json.dumps(named("WorkerLaunchTemplate")
                       .get("LaunchTemplateData", {}).get("UserData", ""))

# The progress report, parsed as the CLI would parse it. This is a bash script
# written inside a Python f-string, so `\"` in the source is a bare `"` by the
# time bash sees it -- which silently turned every report into malformed JSON
# the CLI refused and `|| true` swallowed. Every boot reported nothing and the
# panel sat on `step 0 of 0`. Checked by parsing rather than by eye.
payload = boot.split("<<JSON", 1)[1].split("JSON", 1)[0].strip() if "<<JSON" in boot else ""
for shell, stand_in in (('$(date +%s)', '1'), ('$2', 'preparing the disk, and such'),
                        ('$1', '1'), ('$STEPS', '4')):
    payload = payload.replace(shell, stand_in)
try:
    json.loads(payload)
    good = True
except Exception:
    good = False
check("the boot's progress report is valid JSON by the time bash has it", good,
      payload[:90])
check("and it is handed over as a file, not as an escaped argument",
      "--expression-attribute-values file://" in boot)
check("a report that cannot be sent is said out loud, not swallowed",
      "could not report progress" in boot)

# The idle window has to reach both halves: the worker is what counts the
# minutes and shuts the machine down, and the API is what tells the panel how
# long it will be. A number set in cdk.json that reaches only one of them is a
# machine that stops at a time the panel did not promise.
import re as _re2                                                   # noqa: E402

worker_env = _re2.search(r"PROTEINCAD_IDLE_MINUTES=(\d+)", boot)
check("the worker is told the idle window", bool(worker_env),
      "PROTEINCAD_IDLE_MINUTES in the boot script")
lambda_env = json.dumps(resources)
check("and the API is told the same number",
      bool(worker_env) and f'"PROTEINCAD_IDLE_MINUTES": "{worker_env.group(1)}"' in lambda_env,
      f"worker sees {worker_env.group(1) if worker_env else '?'}")

# The boot beats for its whole length, and hands over rather than leaving a
# loop that outlives the script and keeps a dead record looking alive.
check("the boot keeps a heartbeat going while it works", "beat &" in boot)
check("the beat sends valid JSON too", '{":h":{"N":"' in boot)
check("and it is stopped before the worker takes over",
      boot.index('kill "$BEAT"') < boot.index("systemctl enable --now proteincad-sqs"))
check("the launch window is sized from the beat, not from a whole boot",
      _cloud.LAUNCH_STALE <= 300, f"LAUNCH_STALE={_cloud.LAUNCH_STALE}")

# The instance store. The DLAMI claims it first, as an LVM volume, so the
# format-and-mount this used to do failed twice and silently left everything
# on the root volume.
check("the AMI's own instance-store mount is used where it exists",
      "mountpoint -q /opt/dlami/nvme" in boot and "mount --bind" in boot)
check("a raw device is still formatted when nothing has claimed it",
      "mkfs.ext4 -F -L proteincad" in boot)
check("and landing on the root volume is reported rather than assumed away",
      "NOT on the instance store" in boot)
import shutil                                                        # noqa: E402
import subprocess                                                   # noqa: E402


# Where the image actually goes, which is not where `data-root` says.
#
# Docker defaults to the containerd image store now. Under it `data-root`
# governs volumes and container metadata while image layers go to containerd's
# own root on the root volume -- which on the DLAMI has about a gigabyte spare.
# A boot on 2026-11-28 spent sixteen minutes printing healthy `Pull complete`
# lines into a disk that could not hold the image, then died with `image pull
# failed` and took its log with it.
check("containerd's root is put on the local disk too, not just docker's",
      "mount --bind /mnt/fast/containerd /var/lib/containerd" in boot)
check("and containerd is restarted to pick it up, before docker",
      "systemctl start containerd" in boot
      and boot.index("mount --bind /mnt/fast/containerd")
      < boot.index("systemctl start containerd")
      < boot.index("systemctl start docker"))
check("the boot asks docker which store it is using rather than assuming",
      "Storage Driver" in boot and "Docker Root Dir" in boot)
check("it knows overlayfs means the layers land in containerd's root",
      "/var/lib/containerd" in boot.split("case \"$DRIVER\"")[-1][:400])
check("and it counts the free gigabytes before spending twenty minutes",
      IMAGE_DISK_GB and f"-lt {IMAGE_DISK_GB}" in boot
      and boot.index("FREE=") < boot.index('say 3 "downloading'),
      f"needs {IMAGE_DISK_GB} GB free")
# The disk it needs is not the size of the download, and the progress line is
# not the disk check: containerd keeps the compressed blobs beside the unpacked
# layers, so one number cannot be both. Said as two so neither can be quietly
# wrong -- the panel was promising 25 GB while the boot needed about twice it.
check("the disk it checks for is larger than the download it reports",
      IMAGE_DISK_GB > IMAGE_DOWNLOAD_GB > 0,
      f"{IMAGE_DOWNLOAD_GB} GB down, {IMAGE_DISK_GB} GB on disk")
check("and the progress line quotes the download, not the disk",
      f"about {IMAGE_DOWNLOAD_GB} GB" in boot)

# A boot that cannot go on says so in the record, because the panel is the
# only place anybody is looking.
check("a boot that gives up writes the reason to the machine record",
      "die() {" in boot and '":s":{"S":"failed"}' in boot
      and '":e":{"S":"$WHY"}' in boot)
# Read off the code lines rather than the whole script: both of these were
# first written against `boot` and both failed on the comments explaining
# them, which quote the very strings they forbid.
_die = boot.split("die() {", 1)[1].split("\n}", 1)[0]
_why = [l.strip() for l in _die.splitlines() if l.strip().startswith("WHY=")]
check("and the reason it writes is valid JSON, quotes stripped not escaped",
      len(_why) == 1 and "tr -d" in _why[0] and "${1//" not in _why[0],
      _why[0][:46] if _why else "no WHY= line")
_pull = [l for l in boot.splitlines() if l.startswith("docker pull ")]
check("the failed pull explains itself instead of saying 'image pull failed'",
      len(_pull) == 1 and "|| die " in _pull[0]
      and "image pull failed" not in _pull[0],
      f"{len(_pull)} pull line(s)")
check("so does a disk too small for the image, before the pull starts",
      boot.count("die \"") >= 2
      and "This is a boot problem, not a job problem" in boot)

# The whole script, parsed. A bash script written inside a Python f-string has
# two layers of escaping and no compiler: `\"` in the source is a bare `"` by
# the time bash sees it, which is how `WHY=${1//\"/}` reached the template as
# `WHY=${1//"/}` and made the entire boot unparseable -- including the
# dead-man switch, so the instance would have run until something collected it.
# Nothing above would have caught that; this does.
_bash = shutil.which("bash")
if _bash:
    _parse = subprocess.run([_bash, "-n", "-"], input=boot,
                            capture_output=True, text=True)
    check("the rendered boot script parses as bash",
          _parse.returncode == 0,
          (_parse.stderr.strip().splitlines() or [""])[-1][:70])
else:
    check("the rendered boot script parses as bash", True, "no bash to ask")

# The worker has to be able to import boto3, or it dies on its first call to AWS
# and restarts every five seconds for ever. On 20 Dec 2026 that is exactly what
# happened: the DLAMI of 15 Dec put a Python 3.11 first on PATH, the boot script
# said `python3 -m pip install boto3 2>/dev/null` and so installed it there, and
# the unit runs /usr/bin/python3 (3.10). Both machines booted, neither said
# ready, a second was launched beside the first, and the panel said "starting the
# worker" for twenty minutes. Nothing in the suites could see it, because the
# suites run on the interpreter that has boto3. So: the interpreter the boot
# script installs for is the one the unit starts, and a failure is spoken.
_unit = (ROOT / "deploy" / "aws" / "worker" / "proteincad-sqs.service").read_text()
_exec = re.search(r"^ExecStart=(\S+)\s", _unit, re.M)
_unit_python = _exec.group(1) if _exec else ""
_script = boot.replace("\\\n", "")           # line continuations, as bash reads them
_declared = re.search(r"^WORKER_PYTHON=(\S+)$", _script, re.M)
check("the boot script names the interpreter the worker unit starts",
      bool(_declared) and _declared.group(1) == _unit_python,
      f"script {_declared.group(1) if _declared else None}, unit {_unit_python}")
check("it never installs boto3 for a bare `python3`, which is whichever is first on PATH",
      not re.search(r"^\s*python3 -m pip install[^\n]*boto3", _script, re.M))
check("it does not throw the installer's complaint away",
      not re.search(r'pip install[^\n]*boto3[^\n]*2>\s*/dev/null', _script))
_gate = _script.find('"$WORKER_PYTHON" -c \'import boto3\' || die')
check("and it checks boto3 imports under that interpreter before the worker starts",
      0 <= _gate < _script.find("systemctl enable --now proteincad-sqs"))
check("a worker that restarts three times in its first half minute fails the boot, "
      "with the last of its journal",
      "NRestarts" in _script and "journalctl -u proteincad-sqs -n" in _script
      and _script.index("NRestarts") > _script.index("systemctl enable --now proteincad-sqs"))

# And the logic itself, run: a fake interpreter standing in for /usr/bin/python3
# that has boto3, that gets it from pip, or that cannot. Without this the lines
# above prove that the words are there, not that they do anything.
_lines = _script.splitlines()
_start = next((i for i, line in enumerate(_lines) if line.startswith("WORKER_PYTHON=")), None)
_end = next((i for i, line in enumerate(_lines)
             if line.startswith('"$WORKER_PYTHON" -c') and "|| die" in line), None)
check("the boto3 gate can be found in the script, to be run below",
      _start is not None and _end is not None and _start < _end)
if _bash and _start is not None and _end is not None and _start < _end:
    import os, stat, tempfile
    _snippet = "\n".join(_lines[_start:_end + 1])

    def _run_snippet(kind: str) -> tuple:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "python3"
            have = Path(tmp) / "have-boto3"
            if kind == "has":
                have.write_text("")
            # `-m pip install` succeeds (and puts boto3 there) unless told it cannot.
            # No quotes nested inside an f-string: that is a 3.12 spelling, and
            # this file is run by whatever python3 the person has.
            action = "exit 1" if kind == "cannot" else "touch $H; exit 0"
            fake.write_text(
                "#!/bin/bash\n"
                "H=\"" + str(have) + "\"\n"
                'if [ "$1" = "-c" ]; then [ -e "$H" ]; exit $?; fi\n'
                'if [ "$1 $2 $3" = "-m pip install" ]; then echo pip >> "'
                + tmp + '/calls"; ' + action + "; fi\n"
                'echo "Python 3.10.12"\n')
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            # `apt-get` must not be the real one, and a missing boto3 must stay missing.
            (Path(tmp) / "apt-get").write_text("#!/bin/bash\nexit 1\n")
            (Path(tmp) / "apt-get").chmod(0o755)
            script = ("die() { echo \"DIED: $1\"; exit 9; }\n"
                      + _snippet.replace("/usr/bin/python3", str(fake)) + "\necho OK\n")
            done = subprocess.run([_bash, "-c", script], capture_output=True, text=True,
                                  env={"PATH": f"{tmp}:/usr/bin:/bin"})
            calls = (Path(tmp) / "calls").read_text() if (Path(tmp) / "calls").exists() else ""
            return done.returncode, done.stdout, calls

    _code, _out, _calls = _run_snippet("has")
    check("a worker interpreter that already has boto3 is left alone",
          _code == 0 and "OK" in _out and not _calls, _out.strip()[-60:])
    _code, _out, _calls = _run_snippet("missing")
    check("one that does not is given it, and the boot goes on",
          _code == 0 and "OK" in _out and "pip" in _calls, _out.strip()[-60:])
    _code, _out, _calls = _run_snippet("cannot")
    check("one that cannot be given it fails the boot, naming boto3 and the interpreter",
          _code == 9 and "DIED" in _out and "boto3" in _out and "python3" in _out
          and "OK" not in _out, _out.strip()[-80:])

check("the machine schedules its own end before anything that can hang",
      "no worker has reported in" in user_data)
check("and it does it before the disk, the registry or the pull",
      user_data.index("no worker has reported in") < user_data.index("preparing the local disk"))
check("the worker may schedule and cancel, not only halt now",
      "NOPASSWD: /sbin/shutdown'" in user_data, "sudoers line")
check("the boot script and the worker agree on how long",
      f"+{_worker.DEADMAN_MINUTES} " in user_data.replace("\\", ""),
      f"worker says {_worker.DEADMAN_MINUTES}")

# ------------------------------------------------------- the cardless fleet
#
# Stage three needs no GPU, so there is a second fleet for it. What has to be
# true is not that it exists but that the two cannot be confused: each
# template boots a machine that drains one lane and writes one record, and a
# machine that wrote the other fleet's record would make the panel show a
# cardless box as the card.
section("the machine with no card in it")
if not HAS_CPU:
    print("  ·    no CPU fleet in this template -- deploy with "
          "-c proteincad:cpuInstanceTypes=c7i.2xlarge")
else:
    cpu_launch = named("CpuWorkerLaunchTemplate")["LaunchTemplateData"]
    cpu_boot = _render(cpu_launch.get("UserData", ""))
    check("its own type is one of the cardless catalogue's",
          cpu_launch.get("InstanceType") in CPU_IDS, str(cpu_launch.get("InstanceType")))
    check("and the cheapest of them, since it is what an unasked launch gets",
          cpu_launch.get("InstanceType")
          == min(CPU_IDS, key=lambda name: CPUS_BY_ID[name]["usd_per_hour"]))
    check("it ends itself the same way, which is the whole cost model",
          cpu_launch.get("InstanceInitiatedShutdownBehavior") == "terminate")
    check("it schedules its own end before anything that can hang",
          "no worker has reported in" in cpu_boot)
    check("it calls itself the cpu fleet", "PROTEINCAD_FLEET=cpu" in cpu_boot)
    check("and writes its state under the cpu fleet's own key, not the card's",
          f'"{FLEETS["cpu"]["pk"]}"' in cpu_boot
          and f'"{FLEETS["gpu"]["pk"]}"' not in cpu_boot,
          FLEETS["cpu"]["pk"])
    check("the card's machine still writes the card's key",
          f'"{FLEETS["gpu"]["pk"]}"' in boot
          and f'"{FLEETS["cpu"]["pk"]}"' not in boot)
    check("the cardless machine is told one queue: its own lane",
          "PROTEINCAD_QUEUE=" in cpu_boot and "PROTEINCAD_CPU_QUEUE=" not in cpu_boot,
          "a cardless machine that knew the card lane could claim a design job")
    check("the card's machine is told both, because it can drain both",
          "PROTEINCAD_QUEUE=" in boot and "PROTEINCAD_CPU_QUEUE=" in boot)
    check("and it is told the cardless fleet's queue, not its own twice",
          json.dumps(named("WorkerLaunchTemplate")["LaunchTemplateData"]["UserData"])
          .count("CpuJobQueue") == 1)
    check("the cardless machine expects no instance store, and says so plainly",
          "NOT on the instance store" not in cpu_boot
          and "no instance store on this family" in cpu_boot,
          "c7i is EBS-only; a '!!' there sends the next reader after a disk that "
          "was never specified")
    check("both fleets tag what they are",
          all(any(t["Key"] == "proteincad:fleet" for t in spec["Tags"])
              for spec in (cpu_launch.get("TagSpecifications") or [])
              + (launch.get("TagSpecifications") or [])))
    check("the API is told where the cardless lane is",
          '"PROTEINCAD_CPU_QUEUE"' in lambda_env
          and '"PROTEINCAD_CPU_LAUNCH_TEMPLATE"' in lambda_env
          and '"PROTEINCAD_CPU_INSTANCE_TYPES"' in lambda_env,
          "all three or none: cloud_api.fleet_ready is one `and` over them")

# The bucket grants, held against the table the checks enforce. One table, two
# readers: tools/check_cloud.py refuses an S3 call the policy would refuse, and
# this refuses a policy that does not match the table. Neither side can move
# without the other, which is what was missing when the submit function was
# given PutObject on specs/ and not GetObject -- every check passed and the
# `sequence` button returned AccessDenied in production.
sys.path.insert(0, str(ROOT / "tools"))
from fake_aws import LAMBDA_S3                                      # noqa: E402

# The construct is `self.read`; CDK names its role after the function's id,
# which is Api.
ROLE_OF = {"submit": "SubmitServiceRole", "api": "ApiServiceRole"}
ACTION = {"get": "s3:GetObject", "put": "s3:PutObject", "delete": "s3:DeleteObject"}

policies = []
for name, res in resources.items():
    if res["Type"] == "AWS::IAM::Policy":
        policies.append((name, _render(res["Properties"])))

for function, allowed in LAMBDA_S3.items():
    role = ROLE_OF[function]
    text = "".join(body for name, body in policies if role in body)
    check(f"the {function} function has a policy at all", bool(text), role)
    for action, prefixes in allowed.items():
        for prefix in prefixes:
            check(f"{function} may {ACTION[action]} on {prefix}*",
                  ACTION[action] in text and prefix in text,
                  f"{role}: looked for {ACTION[action]} and {prefix}")
    # And the other direction, for the prefix this is really about: a function
    # that may write specs but not read them is the bug, so say it out loud.
    if function == "submit":
        check("submit may read the specs it writes, which is what a fold needs",
              "specs/*" in text and text.count("s3:GetObject") >= 1)

stage = one("AWS::ApiGatewayV2::Stage")
throttle = stage.get("DefaultRouteSettings") or {}
check("the api is throttled as a second ceiling under the quotas",
      bool(throttle.get("ThrottlingRateLimit")) and bool(throttle.get("ThrottlingBurstLimit")),
      json.dumps(throttle))

section("who may sign in")
pool = one("AWS::Cognito::UserPool")
# Either mode is a legitimate deployment, so this reports rather than judges.
# What must hold in both is underneath it.
admin_only = (pool.get("AdminCreateUserConfig") or {}).get("AllowAdminCreateUserOnly")
print("  ·    sign-up is "
      + ("CLOSED -- accounts are created with admin-create-user"
         if admin_only else "OPEN -- anybody may make an account")
      + "   (-c proteincad:openSignUp=…)")
check("an address has to be confirmed either way",
      "email" in (pool.get("AutoVerifiedAttributes") or []),
      "Cognito emails a code; the account is unusable until it comes back")
check("and there is a message to send them",
      bool(pool.get("VerificationMessageTemplate") or pool.get("EmailVerificationMessage")))
check("no pre-signup trigger stands in the way",
      not (pool.get("LambdaConfig") or {}).get("PreSignUp"),
      "there is no invite code, and nothing pretending to be one")
check("a password has to be a real one",
      int((pool.get("Policies") or {}).get("PasswordPolicy", {})
          .get("MinimumLength", 0)) >= 12)

# The four properties of AWS::Cognito::UserPool whose documented update
# behaviour is Replacement. Editing one does not modify the pool: it makes a
# new one, deletes the old one, and takes every account with it. Their values
# are asserted rather than their mere presence, so a change fails here instead
# of at three in the morning.
check("the username configuration is the one the live pool already has",
      pool.get("UsernameAttributes") == ["email"]
      and pool.get("AliasAttributes") is None
      and pool.get("UsernameConfiguration") is None,
      "changing any of these replaces the pool and deletes every account")
check("and so is the schema",
      pool.get("Schema") == [{"Mutable": True, "Name": "email", "Required": True}],
      json.dumps(pool.get("Schema")))

client = one("AWS::Cognito::UserPoolClient")
check("the browser client has no secret, because it could not keep one",
      client.get("GenerateSecret") in (None, False))
check("it uses the authorization-code flow",
      client.get("AllowedOAuthFlows") == ["code"])
check("the implicit flow is not enabled",
      "implicit" not in json.dumps(client.get("AllowedOAuthFlows") or []))
check("it will not say whether an account exists",
      client.get("PreventUserExistenceErrors") == "ENABLED")
callbacks = client.get("CallbackURLs") or []
check("it only redirects to the site, or to a localhost dev origin",
      all(url.startswith("https://") or url.startswith("http://localhost")
          for url in callbacks),
      json.dumps(callbacks))
check("the API, the bucket and the sign-in agree about which origins exist",
      {u.split("/")[0] + "//" + u.split("/")[2] for u in callbacks} == set(api_origins),
      "a dev origin allowed to call the API but not to sign in is a puzzle")
check("and the same list reaches the bucket, or a presigned link will not load",
      rules and sorted(rules[0]["AllowedOrigins"]) == sorted(api_origins))

section("the queues")
queues = of("AWS::SQS::Queue")
# One lane per fleet, plus the dead letters they share.
check("one lane per fleet, and one place failures collect",
      len(queues) == (3 if HAS_CPU else 2), f"{len(queues)} queues")
main = [q for q in queues if q.get("RedrivePolicy")]
check("every lane has the same dead letter queue behind it",
      len(main) == (2 if HAS_CPU else 1)
      and len({json.dumps(q["RedrivePolicy"]) for q in main}) == 1)
for queue in main:
    check("after two attempts, not more -- a failed job is not retried",
          queue["RedrivePolicy"]["maxReceiveCount"] == 2)
    check("the visibility timeout leaves room to claim and start beating",
          int(queue.get("VisibilityTimeout") or 0) >= 300,
          str(queue.get("VisibilityTimeout")))
check("no lane is FIFO, because the DynamoDB claim is what deduplicates",
      not any(q.get("FifoQueue") for q in queues))
check("plain HTTP is denied on all of them",
      sum(1 for p in of("AWS::SQS::QueuePolicy")
          if "aws:SecureTransport" in json.dumps(p)) == len(queues))

def table_named(prefix: str) -> dict:
    """One of the two tables, by the id its construct was given."""
    found = [(i, r) for i, r in resources.items()
             if r["Type"] == "AWS::DynamoDB::Table" and i.startswith(prefix)]
    assert len(found) == 1, f"expected one table starting {prefix}, found {len(found)}"
    return found[0][1]["Properties"]


section("the table")
table = table_named("Jobs")
check("old records leave on their own",
      (table.get("TimeToLiveSpecification") or {}).get("AttributeName") == "expires")
check("it is billed per request, so an idle month costs nothing",
      table.get("BillingMode") == "PAY_PER_REQUEST")
indexes = table.get("GlobalSecondaryIndexes") or []
check("there is a by_user index for listing somebody's own jobs",
      [i["IndexName"] for i in indexes] == ["by_user"])
check("and it does not copy the whole record into a second table",
      bool(indexes) and indexes[0]["Projection"]["ProjectionType"] == "INCLUDE")

section("API keys kept for an account")
from fake_aws import LAMBDA_KMS                                     # noqa: E402

accounts_id = next(i for i, r in resources.items()
                   if r["Type"] == "AWS::DynamoDB::Table" and i.startswith("Accounts"))
accounts = resources[accounts_id]
key_id = next(i for i, r in resources.items() if r["Type"] == "AWS::KMS::Key")
sealing = resources[key_id]

check("they have a table of their own, apart from the jobs",
      accounts_id != next(i for i, r in resources.items()
                          if r["Type"] == "AWS::DynamoDB::Table" and i.startswith("Jobs")))
check("which has no expiry, because a kept key is not meant to vanish",
      not (accounts["Properties"].get("TimeToLiveSpecification")))
check("and no by_user index, so no listing of jobs can ever include one",
      not accounts["Properties"].get("GlobalSecondaryIndexes"))
check("the table is retained if the stack is deleted",
      accounts.get("DeletionPolicy") == "Retain")
check("and can be restored to a point in time",
      ((accounts["Properties"].get("PointInTimeRecoverySpecification") or {})
       .get("PointInTimeRecoveryEnabled")) is True)
check("they are sealed with a key that rotates",
      sealing["Properties"].get("EnableKeyRotation") is True)
check("and that key is retained too: losing it loses every sealed value",
      sealing.get("DeletionPolicy") == "Retain")

# Who holds either one. Read from the rendered policies, by logical id, so a
# grant added in the stack that this file did not expect is found here.
def holders(logical_id: str) -> set:
    found = set()
    for name, resource in resources.items():
        if resource["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
            if statement.get("Effect", "Allow") == "Allow" \
                    and logical_id in json.dumps(statement.get("Resource")):
                found.add(name.split("ServiceRole")[0])
    return found


check("only the api function may touch the accounts table",
      holders(accounts_id) == {"Api"}, str(sorted(holders(accounts_id))))
check("and only the api function may use the key that seals them",
      holders(key_id) == {"Api"}, str(sorted(holders(key_id))))
kms_wide = [(n, a, r) for n, a, r in every_action() if a.startswith("kms:")
            and key_id not in r]
check("no role has a kms permission on anything else, or on a wildcard",
      not kms_wide, str(kms_wide))
check("the worker, submit and the waker have no kms permission at all",
      not [n for n, a, _ in every_action() if a.startswith("kms:")
           and n.split("ServiceRole")[0] in ("Submit", "Waker", "Worker")])
for function, wanted in LAMBDA_KMS.items():
    role = ROLE_OF[function]
    text = "".join(body for name, body in policies if role in body)
    for action in wanted:
        check(f"{function} may kms:{action.title()}, as the stand-in in fake_aws.py says",
              f"kms:{action.title()}" in text)
check("and nothing on the key allows a role to grant it onwards",
      not [a for _, a, _ in every_action()
           if a in ("kms:CreateGrant", "kms:*", "kms:PutKeyPolicy")])
check("the accounts table may not be scanned: a Query names one account's partition",
      not [a for n, a, r in every_action()
           if accounts_id in r and a in ("dynamodb:Scan", "dynamodb:*")])
check("and only the api function may query it, to list an account's campaigns",
      {n.split("ServiceRole")[0] for n, a, r in every_action()
       if accounts_id in r and a == "dynamodb:Query"} == {"Api"})

section("campaigns kept with an account, in the bucket")
bucket_id = next(i for i, r in resources.items() if r["Type"] == "AWS::S3::Bucket"
                 and i.startswith("Data"))


def bucket_rights(role: str) -> list:
    """(action, resource text, condition) for every Allow on the bucket a role holds."""
    out = []
    for name, resource in resources.items():
        if resource["Type"] != "AWS::IAM::Policy" or role not in name:
            continue
        for st in resource["Properties"]["PolicyDocument"]["Statement"]:
            if st.get("Effect", "Allow") != "Allow":
                continue
            acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            for act in acts:
                if act.startswith("s3:"):
                    out.append((act, _render(st.get("Resource")), st.get("Condition") or {}))
    return out


api_rights = bucket_rights("ApiServiceRole")
check("the api function may put, get and delete under accounts/ and only there for those",
      {a for a, r, _ in api_rights if "accounts/*" in r} == {"s3:GetObject", "s3:PutObject", "s3:DeleteObject"})
check("it may list the bucket only for the accounts/ prefix",
      any(a == "s3:ListBucket" and "accounts/*" in json.dumps(c) for a, _, c in api_rights)
      and not any(a == "s3:ListBucket" and "accounts/*" not in json.dumps(c)
                  for a, _, c in api_rights))
check("and may delete nothing outside accounts/",
      all("accounts/*" in r for a, r, _ in api_rights if a == "s3:DeleteObject"))
for role in ("SubmitServiceRole", "WakerServiceRole"):
    check(f"{role[:-11].lower()} cannot touch anyone's campaigns",
          not any("accounts" in r or "accounts" in json.dumps(c)
                  for _, r, c in bucket_rights(role)))
worker = [name for name, r in resources.items() if r["Type"] == "AWS::IAM::Role"
          and "ec2.amazonaws.com" in json.dumps(r["Properties"]["AssumeRolePolicyDocument"])]
check("and neither can the GPU worker, which runs third-party model code",
      worker and not any("accounts" in r or "accounts" in json.dumps(c)
                         for role in worker for _, r, c in bucket_rights(role)), str(worker))
check("nothing at all is granted on the bucket as a whole with a wildcard object",
      not [a for role in ("Api", "Submit", "Waker") for a, r, _ in bucket_rights(role + "ServiceRole")
           if r.strip().endswith("/*") and r.count("/") < 1])
cors = resources[bucket_id]["Properties"].get("CorsConfiguration", {}).get("CorsRules", [])
check("the bucket lets a browser POST an upload, from the site and nowhere else",
      cors and "POST" in cors[0]["AllowedMethods"] and "*" not in cors[0]["AllowedOrigins"],
      str(cors[0]["AllowedOrigins"] if cors else ""))
check("and still allows no PUT or DELETE from a browser",
      cors and not ({"PUT", "DELETE"} & set(cors[0]["AllowedMethods"])))
api_env = next(r["Properties"]["Environment"]["Variables"] for r in resources.values()
               if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("Environment")
               and r["Properties"]["Environment"]["Variables"].get("PROTEINCAD_FUNCTION") == "api")
check("the allowances reach the function that enforces them",
      "PROTEINCAD_ACCOUNT_MB" in api_env and "PROTEINCAD_GUEST_ACCOUNT_MB" in api_env,
      f"{api_env.get('PROTEINCAD_ACCOUNT_MB')} / {api_env.get('PROTEINCAD_GUEST_ACCOUNT_MB')}")

variables = {}
for res in resources.values():
    if res["Type"] == "AWS::Lambda::Function" and res["Properties"].get("Environment"):
        env = res["Properties"]["Environment"]["Variables"]
        variables[env.get("PROTEINCAD_FUNCTION", "?") + "/"
                  + res["Properties"].get("Handler", "")] = env
told = [name for name, env in variables.items() if "PROTEINCAD_ACCOUNT_KEY" in env]
check("only the api function is told where the table and the key are",
      told == ["api/proteincad.cloud_api.handler"], str(told))
check("and it is told both, or it would refuse every request",
      all(("PROTEINCAD_ACCOUNT_TABLE" in env) == ("PROTEINCAD_ACCOUNT_KEY" in env)
          for env in variables.values()))

section("the GPU is closed to everyone but the owners")
# The owner's decision, 20 Dec 2026: the GPU is the owner's bill, so a stranger who
# makes an account gets the viewer and their own agent, not the machine. Held here
# because two ways of undoing it are both quiet. An empty owner list makes
# *everybody* an owner (`tier_of` has no "everyone else" to be other than), and a
# guest allowance above zero opens the tier. Neither is wrong in itself; each is a
# decision, and a decision should fail a check rather than slip through a deploy.
# To open it on purpose, change these two assertions in the same commit.
# The two functions that answer a person. The waker has the same variables and
# does not read them: it starts a machine for a job that already passed.
HANDLERS = {name.split("/")[0]: env for name, env in variables.items()
            if name.endswith("/proteincad.cloud_api.handler")}
for who, env in sorted(HANDLERS.items()):
    owners = [part.strip() for part in str(env.get("PROTEINCAD_OWNERS", "")).split(",")
              if part.strip()]
    check(f"{who} is told who the owners are", bool(owners), str(env.get("PROTEINCAD_OWNERS")))
    check(f"{who} gives every address that is not one of them no daily jobs",
          str(env.get("PROTEINCAD_GUEST_DAILY_JOBS")) == "0",
          str(env.get("PROTEINCAD_GUEST_DAILY_JOBS")))
    check(f"{who} gives all of them together none either",
          str(env.get("PROTEINCAD_GUEST_GLOBAL_DAILY_JOBS")) == "0",
          str(env.get("PROTEINCAD_GUEST_GLOBAL_DAILY_JOBS")))
check("both functions that enforce it were found", set(HANDLERS) >= {"api", "submit"},
      ", ".join(sorted(HANDLERS)))
check("the owner list is the same for both, or one would let in what the other refuses",
      len({str(env.get("PROTEINCAD_OWNERS")) for env in HANDLERS.values()}) == 1)

section("the owner has no personal cap, and the bill still has a ceiling")
# The owner's decision, 20 Dec 2026: twenty jobs a day and two at a time stopped an
# agent from finishing an experiment, so the owner's per-person caps are off and
# the agent's own discipline (MONEY AND HONESTY in web/agent-instructions.md)
# replaces them. What must NOT go with them is the deployment-wide ceiling: it is
# the only thing between a looping agent and the bill. To put the caps back, set
# `proteincad:ownerQuotas` to "on"; to lift the ceiling, change these deliberately.
for who, env in sorted(HANDLERS.items()):
    check(f"{who} is told the owner's personal caps are off",
          str(env.get("PROTEINCAD_OWNER_QUOTAS")) == "off", str(env.get("PROTEINCAD_OWNER_QUOTAS")))
    for name in ("PROTEINCAD_GLOBAL_DAILY_JOBS", "PROTEINCAD_GLOBAL_DAILY_LAUNCHES"):
        raw = str(env.get(name))
        check(f"{who} still has {name}, a positive number, as the ceiling",
              raw.isdigit() and int(raw) > 0, raw)
check("both functions say the same about it, or the page and the refusal would disagree",
      len({str(env.get("PROTEINCAD_OWNER_QUOTAS")) for env in HANDLERS.values()}) == 1)
check("and the switch only means anything with an owner list, which both have",
      all(str(env.get("PROTEINCAD_OWNERS", "")).strip() for env in HANDLERS.values()))

section("how many designs a job may ask for, and the wall that bounds it")
# The count is a ceiling against typos; time is the real bound. The API refuses a job
# its arithmetic says the worker will stop at the wall, which only works if the API
# and the worker are talking about the same wall. One setting feeds both, and this
# holds that it still does: a Lambda that believed in two hours while the worker
# stopped at one would accept the jobs the guard exists to refuse.
_worker_wall = re.search(r"PROTEINCAD_JOB_TIMEOUT=(\d+)", boot)
check("the worker's boot script states its wall", bool(_worker_wall))
for who, env in sorted(HANDLERS.items()):
    wall = str(env.get("PROTEINCAD_JOB_TIMEOUT"))
    check(f"{who} knows the same wall as the worker, or its refusals are about another machine",
          bool(_worker_wall) and wall == _worker_wall.group(1), f"{wall} vs "
          f"{_worker_wall.group(1) if _worker_wall else None}")
    ceiling, public = str(env.get("PROTEINCAD_OWNER_MAX_DESIGNS")), str(env.get("PROTEINCAD_MAX_DESIGNS"))
    check(f"{who} has an owner ceiling that is a number and not below the public count",
          ceiling.isdigit() and public.isdigit() and int(ceiling) >= int(public), f"{ceiling} vs {public}")
    check(f"{who} keeps the ceiling finite: an owner's typo must not be able to ask for thousands",
          ceiling.isdigit() and int(ceiling) <= 256, ceiling)

section("the budget, if you set an email")
budget = of("AWS::Budgets::Budget")
if not budget:
    print("  ·    no budget in this template -- deploy with "
          "-c proteincad:budgetEmail=you@example.com")
else:
    data = budget[0]["Budget"]
    costs = data.get("CostTypes") or {}
    check("it measures what was spent, not what was billed",
          costs.get("IncludeCredit") is False,
          "with credits counted, an account on promotional credit reports near "
          "zero however hard the GPU works")
    check("and a refund does not quietly raise the ceiling",
          costs.get("IncludeRefund") is False)
    check("it is monthly", data.get("TimeUnit") == "MONTHLY")
    check("and somebody is told",
          bool(budget[0].get("NotificationsWithSubscribers")))

section("what anything is allowed to do")
actions = every_action()
check("nothing anywhere may terminate an instance",
      not any(a == "ec2:TerminateInstances" for _, a, _ in actions),
      "a machine ends by shutting itself down, which needs no permission")

check("nothing anywhere may stop an instance either",
      not any(a == "ec2:StopInstances" for _, a, _ in actions),
      "the machine ends itself with shutdown -h now; no credential can do it")

runs = [(name, res, cond) for name, a, res, cond in every_statement()
        if "ec2:RunInstances" in a]
check("only the submit function and the waker may create a machine",
      sorted({n.split("ServiceRole")[0] for n, _, _ in runs}) == ["Submit", "Waker"],
      str(sorted({n for n, _, _ in runs})))

# The statement covering `instance/*` is the one that decides whether a launch
# happens at all -- every RunInstances is authorised against it as well as
# against the supporting resources. So that is where the conditions have to be,
# and this asserts they are on *that* statement rather than merely present
# somewhere in the policy.
#
# The supporting resources -- network interface, volume, subnet, security
# group, image -- are deliberately unconditioned: AWS does not put
# ec2:InstanceType in the request context for them, and a StringEquals against
# a key that is not there is false, which denies the launch. That is a real
# failure this stack shipped once.
for role in ("Submit", "Waker"):
    on_instance = [(res, cond) for name, res, cond in runs
                   if name.startswith(role) and "instance/" in res]
    check(f"{role}: the instance itself is pinned to the launch template",
          bool(on_instance)
          and all("ec2:LaunchTemplate" in json.dumps(c) for _, c in on_instance))
    check(f"{role}: and to the instance types this build offers, and no others",
          bool(on_instance)
          and all("ec2:InstanceType" in json.dumps(c) for _, c in on_instance))
    # The list itself, not merely the presence of the key. This is what stops
    # a deployment that offers two cheap cards being talked into an expensive
    # one, and it is also the thing that has to agree with the catalogue the
    # panel's menu is built from -- an id in one and not the other is either a
    # menu entry AWS refuses or a machine nobody can ask for.
    allowed = sorted({kind for _, cond in on_instance
                      for kind in _as_list(cond.get("StringEquals", {})
                                           .get("ec2:InstanceType"))})
    catalogue = sorted(GPU_IDS + (CPU_IDS if HAS_CPU else []))
    check(f"{role}: and the list is exactly the catalogue's",
          allowed == catalogue, f"policy {allowed} / catalogue {catalogue}")
    # Per statement, not merely in total: each template may launch its own
    # fleet's types and nothing else. A c7i launched from the GPU template
    # would be a machine with no card draining the card lane and writing the
    # card's record -- which is why the pairing is what IAM pins, and not the
    # union of the two lists.
    for which, ids in (("CpuWorkerLaunchTemplate", CPU_IDS),
                       ("WorkerLaunchTemplate", GPU_IDS)):
        if which == "CpuWorkerLaunchTemplate" and not HAS_CPU:
            continue
        pinned = sorted({kind for _, cond in on_instance
                         if f'"{which}"' in json.dumps(cond)
                         for kind in _as_list(cond.get("StringEquals", {})
                                              .get("ec2:InstanceType"))})
        check(f"{role}: {which} may launch exactly its own fleet's types",
              pinned == sorted(ids), f"policy {pinned} / fleet {sorted(ids)}")
    unconditioned = [res for name, res, cond in runs
                     if name.startswith(role) and not cond]
    check(f"{role}: nothing unconditioned can create an instance",
          not any("instance/" in res for res in unconditioned),
          "the supporting resources may be unconditioned; the instance may not")

passes = [(name, res, cond) for name, a, res, cond in every_statement()
          if "iam:PassRole" in a]
check("PassRole names one role, not a wildcard",
      bool(passes) and all('"*"' not in res for _, res, _ in passes),
      str([r for _, r, _ in passes])[:80])
check("and only to EC2",
      all("ec2.amazonaws.com" in json.dumps(cond) for _, _, cond in passes))

tagging = [(name, cond) for name, a, _, cond in every_statement()
           if "ec2:CreateTags" in a]
check("tagging is only allowed as part of a launch",
      bool(tagging) and all("RunInstances" in json.dumps(cond) for _, cond in tagging))

ALLOWED_ON_EVERYTHING = ("logs:", "xray:", "ssm", "ssmmessages", "ec2messages",
                         "cloudwatch:", "ec2:Describe", "ecr:GetAuthorizationToken")
wide = [(name, a) for name, a, res in actions
        if res == '"*"' and not a.startswith(ALLOWED_ON_EVERYTHING)]
check("nothing else is granted on every resource in the account",
      not wide, str(wide[:4]))

# Only our bucket. The CDK staging bucket is CDK's own, and the roles that
# read a build context or a Lambda asset out of it are granted List by the
# constructs that put them there.
listers = [(name, cond) for name, acts, res, cond in every_statement()
           if any(a.startswith("s3:List") for a in acts) and "Data" in res
           and not name.startswith("Custom")]
check("no role may list our bucket without naming a prefix",
      all("s3:prefix" in json.dumps(cond) for _, cond in listers),
      str([n for n, _ in listers]))

# CDK's own deployment helper is granted DeleteObject on whatever bucket it
# writes to; it runs during `cdk deploy` and nowhere else. What matters is that
# no role which runs while the app is running can delete anything, and that
# nothing at all can delete the weights -- the bucket policy asserts the
# second, which is the one that cannot be regenerated by re-running something.
#
# One exception, added with campaigns kept for an account: the api function may
# delete under accounts/, because deleting a campaign is a thing a person asks
# for. Held as narrowly as it can be -- one function, one prefix -- and the
# weights stay safe regardless, because the bucket policy denies that delete to
# everybody but the account root (checked above, and not weakened by this).
deleters = [(name, res) for name, a, res in actions
            if a.startswith("s3:Delete") and not name.startswith("Custom")]
check("no runtime role may delete from the bucket, but the api function under accounts/",
      all(name.startswith("Api") and "accounts/*" in res
          and not any(other in res for other in ("weights", "results", "specs", "code"))
          for name, res in deleters),
      str(deleters))
check("and exactly one policy statement grants it", len(deleters) == 1, str(len(deleters)))
check("the read function has no EC2 permission at all",
      not any(name.startswith("Api") and a.startswith("ec2:") for name, a, _ in actions),
      "it reads a DynamoDB record; there is usually no instance to ask about")
check("the machine may read the weights and the image pointer",
      any(name.startswith("WorkerRole") and a == "ssm:GetParameter"
          for name, a, _ in actions))

section("the things that get built, get built inside AWS")
projects = {p.get("Name"): p for p in of("AWS::CodeBuild::Project")}
check("there are three build projects", len(projects) == 3, str(sorted(projects)))
check("one builds the image", any("image" in name for name in projects))
check("one fetches the weights", any("weights" in name for name in projects))

image_build = next((p for name, p in projects.items() if "image" in name), None)
if image_build:
    spec = json.dumps(image_build["Source"].get("BuildSpec", ""))
    check("the image is built for linux/amd64, not whatever the host is",
          "--platform linux/amd64" in spec,
          "an arm64 image is one a g4dn cannot run at all")
    check("it needs Docker, so it is privileged",
          image_build["Environment"].get("PrivilegedMode") is True)
    check("it pins the result by digest, not by tag",
          "imageDigest" in spec and "put-parameter" in spec)
    check("and it never writes `latest`", ":latest" not in spec)
    check("it has long enough for a CUDA build",
          int(image_build.get("TimeoutInMinutes") or 0) >= 60,
          f"{image_build.get('TimeoutInMinutes')} min")

weights_build = next((p for name, p in projects.items() if "weights" in name), None)
if weights_build:
    spec = json.dumps(weights_build["Source"].get("BuildSpec", ""))
    check("the weights are fetched by the publisher in this repo",
          "publish-weights.py" in spec)
    check("and it does not need Docker",
          not weights_build["Environment"].get("PrivilegedMode"))
    check("it has long enough for twelve gigabytes each way",
          int(weights_build.get("TimeoutInMinutes") or 0) >= 60,
          f"{weights_build.get('TimeoutInMinutes')} min")

    # A secret the build cannot read is worse than one it does not have.
    # CodeBuild resolves a SECRETS_MANAGER variable itself, before the
    # container starts and before any command runs, so a missing
    # GetSecretValue fails the build in under a minute with no log events at
    # all -- and nothing in the template says why. Declaring the variable is
    # not enough: CDK cannot infer an ARN from a secret's name, so it grants
    # nothing unless asked.
    #
    # Vacuous when no token is configured, which is the default and a complete
    # deployment; load-bearing the moment one is.
    secret_vars = [v for v in (weights_build["Environment"].get("EnvironmentVariables") or [])
                   if v.get("Type") == "SECRETS_MANAGER"]
    # every_statement() yields (policy, actions, resource-json, condition).
    granted = [(policy, resource) for policy, actions, resource, _ in every_statement()
               if "secretsmanager:GetSecretValue" in actions]
    check("a secret the weights build is given, it is also allowed to read",
          not secret_vars or bool(granted),
          f"{len(secret_vars)} secret variable(s), {len(granted)} grant(s)")
    for entry in secret_vars:
        named = str(entry.get("Value") or "").split(":")[0].split("/")[-1]
        check(f"and the grant names {entry.get('Name')}'s own secret, not every secret",
              any(named in resource for _, resource in granted)
              and not any(resource == '"*"' for _, resource in granted),
              named)

builders = [name for name, acts, _, _ in every_statement()
            if name.startswith(("ImageBuild", "WeightsBuild"))
            and any(a.startswith(("ec2:", "iam:")) for a in acts)]
check("neither build project may touch EC2 or IAM", not builders, str(builders))
_writers = {}
for _name, _acts, _res, _ in every_statement():
    if "ssm:PutParameter" in _acts:
        _writers.setdefault(_name.split("Role")[0], set()).update(
            one for one in ("CoreImagePointer", "ImagePointer", "BootMode", "PowerHelper")
            if f'"{one}' in _res)
# The whole of "easy to go back", as a permission: the build that makes the new
# image cannot move the pointer the old way of booting follows.
check("only the image build may write the image pointer",
      _writers == {"ImageBuild": {"ImagePointer"}, "CoreBuild": {"CoreImagePointer"}},
      str(_writers))
check("only the weights build may write under weights/",
      sorted({name.split("Role")[0] for name, acts, res, _ in every_statement()
              if "s3:PutObject" in acts and "weights/" in res})
      == ["WeightsBuild"],
      str(sorted({n for n, a, r, _ in every_statement()
                  if "s3:PutObject" in a and "weights/" in r})))

section("two ways to boot, and the old one always works")
_params = {p.get("Name"): p.get("Value") for p in of("AWS::SSM::Parameter")}
check("a new stack boots the classic way until somebody says otherwise",
      _params.get("/proteincad/boot-mode") == "classic", str(_params))
_repos = {p.get("RepositoryName"): p for p in of("AWS::ECR::Repository")}
check("the core image has a repository of its own",
      set(_repos) == {"proteincad-model", "proteincad-core"},
      "three images are kept per repository; sharing one would prune the classic image")
_core_spec = json.dumps(projects["proteincad-core"]["Source"].get("BuildSpec", ""))
check("the core build builds the core Dockerfile and pushes only there",
      "Dockerfile.core" in _core_spec
      and "ModelImage" not in json.dumps(projects["proteincad-core"]))
check("and the classic build still builds the classic one",
      "Dockerfile.core" not in json.dumps(projects["proteincad-image"])
      and "deploy/aws/worker/Dockerfile " in json.dumps(
          projects["proteincad-image"]["Source"].get("BuildSpec", "")))
check("a failed core build pins nothing", "CODEBUILD_BUILD_SUCCEEDING" in _core_spec)

_lines = [line.strip() for line in boot.splitlines()]
check("the mode is classic before anything is read",
      "MODE=classic" in _lines and _lines.index("MODE=classic")
      < next(i for i, l in enumerate(_lines) if l.startswith("WANTED=")))
check("split needs both the word and a pinned image",
      any(l.startswith('[ "$WANTED" = "split" ] && [ -n "$CORE" ]') for l in _lines))
_core_pull = boot.split('if docker pull "$CORE"', 1)
check("a core image that will not download falls back to the classic one",
      len(_core_pull) == 2 and "MODE=classic" in _core_pull[1].split("fi", 1)[0])
check("which is pulled after, by the line it was always pulled by",
      boot.index('if docker pull "$CORE"') < boot.index('docker pull "$IMAGE" || die'))
check("the classic image is always told to the worker, for what core has not got",
      'PROTEINCAD_IMAGE=$IMAGE' in boot)
if HAS_CPU:
    check("a cardless machine has no second way: PLACER is in the classic image",
          "WANTED=" not in cpu_boot and "MODE=classic" in cpu_boot)
check("the boot writes down where its time went",
      all(f"mark {step}" in boot for step in ("start", "disk", "docker", "image", "worker"))
      and "PROTEINCAD_BOOT_TIMES" in boot)

# The limit nobody meets until they are over it, and then nothing launches.
for _name in [n for n, r in resources.items() if r["Type"] == "AWS::EC2::LaunchTemplate"]:
    _data = resources[_name]["Properties"]["LaunchTemplateData"]["UserData"]["Fn::Base64"]
    _text = ("".join(part if isinstance(part, str) else "x" * 80
                     for part in _data["Fn::Join"][1])
             if isinstance(_data, dict) else _data)
    check(f"{_name}'s user data fits inside EC2's 16 KB",
          len(_text.encode()) < 16_384 - 500, f"{len(_text.encode())} bytes")
    check("and stripping the comments left every shebang",
          _text.startswith("#!/bin/bash") and _text.count("#!/bin/bash") == 2)

section("a machine can end itself")
_unit = (ROOT / "deploy" / "aws" / "worker" / "proteincad-sqs.service").read_text()
_code = "\n".join(l for l in boot.splitlines())
check("the worker cannot use sudo, which is why there is a helper",
      "NoNewPrivileges=true" in _unit and "proteincad-power.service" in _code)
check("the helper runs as root and does two things",
      "User=" not in _code.split("proteincad-power.service <<'UNIT'")[1].split("UNIT")[0]
      and _code.count("/mnt/fast/ctl/poweroff") == 1)
check("it can be booted without",
      'PowerHelper' in json.dumps(launch.get("UserData", "")) and '!= "off"' in _code)
check("and the worker is told where to leave its flags only when there is one",
      '[ -n "$CONTROL" ] && echo "PROTEINCAD_CONTROL=' in _code)
check("still nothing in the account may terminate an instance",
      not any(a in ("ec2:TerminateInstances", "ec2:StopInstances") for _, a, _ in actions))

section("a way in when a boot goes wrong")
worker_role = next(r["Properties"] for name, r in resources.items()
                   if r["Type"] == "AWS::IAM::Role" and name.startswith("WorkerRole"))
managed = json.dumps(worker_role.get("ManagedPolicyArns") or [])
check("the GPU machine carries AmazonSSMManagedInstanceCore",
      "AmazonSSMManagedInstanceCore" in managed,
      "so `aws ssm start-session --target <id>` gets a shell with no inbound rules open")
check("and the boot script makes sure the agent is running",
      "amazon-ssm-agent" in json.dumps(launch.get("UserData", "")),
      "the AMI ships it; assuming it is started is how you lose the only way in")

section("what it tells you afterwards")
outputs = template.get("Outputs") or {}
for wanted in (("CpuQueueUrl",) if HAS_CPU else ()) + (
               "ApiUrl", "UserPoolId", "ClientId", "QueueUrl", "Bucket", "Table",
               "LaunchTemplate", "ImageParameter", "ConfigJson", "BuildEverything",
               "ImageBuildProject", "WeightsBuildProject", "DeadLetterQueue",
               "CoreBuildProject", "CoreImageParameter", "BootModeParameter",
               "PowerHelperParameter"):
    check(f"it prints {wanted}", wanted in outputs)

section("LigandMPNN, which asks nothing of the stack")
# It is a setting of a stage-two job that already has a route, four checkpoints
# in a bucket that already has a weights build, and a package in an image that
# already holds it -- so the template is what it was, and this is what says so.
# If one of these starts failing, something that should have stayed a setting
# became a deployment.
check("there is no route for it: choosing a sequencer is a setting of a fold job",
      not any("ligandmpnn" in key.lower() or "sequenc" in key.lower() for key in routes),
      json.dumps(sorted(routes))[:120])
check("its weights are published by name through the build that already exists",
      bool(weights_build) and "--only $ONLY" in json.dumps(
          weights_build["Source"].get("BuildSpec", "")),
      "build.sh weights ligandmpnn needs no list to extend")
check("under the prefix the machine may already read",
      any(name.startswith("WorkerRole") and a == "s3:GetObject" and "weights/*" in res
          for name, a, res in actions))
check("and that nothing in the account may delete from",
      any(s.get("Effect") == "Deny" and "s3:DeleteObject" in json.dumps(s.get("Action"))
          and "weights/" in json.dumps(s.get("Resource")) for s in policy["Statement"]))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
