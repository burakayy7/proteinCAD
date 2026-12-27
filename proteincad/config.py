"""Runtime configuration.

Every setting comes from a default, an environment variable, or a command line
flag -- in that order. Nothing that changes between a laptop, a Colab session
and a web server is written into the source, so the same checkout runs in all
three. In particular the compute endpoint is configuration: this file is the
only place that knows such a thing exists.

    PROTEINCAD_HOST                 interface to bind            (127.0.0.1)
    PROTEINCAD_PORT                 port                         (8080)
    PROTEINCAD_WEB_DIR              the web app                  (<repo>/web)
    PROTEINCAD_DATA_DIR             samples and cache            (<repo>/data)
    PROTEINCAD_RUNNER               default design runner  (the best one
                                    this deployment actually has)
    PROTEINCAD_COMPUTE_URL          remote GPU endpoint          (unset)
    PROTEINCAD_COMPUTE_TOKEN        bearer token for it          (unset)
    PROTEINCAD_COMPUTE_TIMEOUT      seconds per request          (120)
    PROTEINCAD_MAX_DESIGNS          cap on designs per job       (32)
    PROTEINCAD_ALLOW_REMOTE_CONFIG  let the browser set the
                                    compute endpoint    (on for loopback)

An EC2 instance this app starts and stops for itself, so a GPU is only running
while there is work for it. Setting the instance id is what turns the `ec2`
runner on; everything else has a working default.

    PROTEINCAD_EC2_INSTANCE         instance id, i-0abc...        (unset)
    PROTEINCAD_EC2_REGION           the region it lives in  (AWS_DEFAULT_REGION)
    PROTEINCAD_EC2_PROFILE          credentials profile      (default chain)
    PROTEINCAD_EC2_PORT             port the worker serves on    (8000)
    PROTEINCAD_EC2_SCHEME           http or https                (http)
    PROTEINCAD_EC2_ADDRESS          public | private | a host    (public)
    PROTEINCAD_EC2_TOKEN            bearer token for the worker
                                                        (COMPUTE_TOKEN)
    PROTEINCAD_EC2_IDLE             minutes idle before it is
                                    stopped; 0 never             (20)
    PROTEINCAD_EC2_BOOT             seconds to wait for it to
                                    come up                      (600)

The design agent, which is off until it is given a key. It drives this server's
own API and nothing else, so the key is the only thing it needs. Every setting
is read where it is used -- see proteincad/llm.py for the full list, and
docs/ai-agent.md for how to set one up.

    PROTEINCAD_OPENAI_KEY_FILE      a file holding the API key   (unset)
    PROTEINCAD_OPENAI_KEY           or the key itself            (unset)
    PROTEINCAD_AGENT_MODEL          which model to drive     (see llm.py)

The hosted deployment, whose GPU this copy can borrow by signing in to it as
one of its users -- the same queue, quotas and on-demand instance the website
uses, rather than a second GPU of its own. The address and the user pool are
read from web/config.json when they are not set here, because that is where a
deployed checkout already records them.

    PROTEINCAD_CLOUD_URL            its API                (web/config.json)
    PROTEINCAD_CLOUD_AUTH_DOMAIN    its Cognito domain     (web/config.json)
    PROTEINCAD_CLOUD_CLIENT_ID      its user pool client   (web/config.json)
    PROTEINCAD_CLOUD_TOKEN_FILE     a file holding the refresh token
                                                   (<data>/cloud-token)
    PROTEINCAD_CLOUD_TOKEN          or the token itself          (unset)

PLACER, which scores a site: the side chains around a residue you name, or the
pose of a ligand that is already in the structure. The one model here that runs
on this machine -- its weights are 61 MB and arrive with its checkout, and it
uses a CUDA card, Apple's mps or the CPU as it finds them. Install it with
`python3 -m proteincad.colab_worker setup --only placer`; these only need
setting if it went somewhere other than the default.

    PROTEINCAD_PLACER_PYTHON        the interpreter it is
                                    installed in            (/opt/placer/bin/python; ~/.proteincad on a Mac)
    PROTEINCAD_PLACER_HOME          its checkout, weights
                                    included                            (/opt/PLACER)
    PROTEINCAD_PLACER_WEIGHTS       a checkpoint other than the
                                    one in the checkout                      (unset)

RFdiffusion3, the one engine here that designs on a Mac. Install it with
`python3 -m proteincad.colab_worker setup --only rfd3` (4 GB, 2.7 of it the
checkpoint) and an `rfd3` runner appears; these only need setting if it went
somewhere else.

    PROTEINCAD_RFD3_PYTHON          its interpreter     (~/.proteincad/rfd3 on a
                                                         Mac, /opt/rfd3 elsewhere)
    PROTEINCAD_RFD3_WEIGHTS         its checkpoint, as a
                                    directory or the .ckpt          (beside that)
    PROTEINCAD_RFD3_DEVICE          cpu, mps or cuda, to override what is found

RPXDock, which docks proteins into rings, cages, layers and onto axles. No GPU.
Install it with `python3 proteincad/colab_worker.py setup --only rpxdock` (about
700 MB, half of it one score table; it needs a C++ compiler) and an `rpxdock`
runner appears.

    PROTEINCAD_RPXDOCK_PYTHON       its interpreter  (~/.proteincad/rpxdock/env
                                                      on a Mac, /opt/rpxdock else)
    PROTEINCAD_RPXDOCK_TABLES       the folder of score tables     (beside that)

LigandMPNN, the sequence designer that sees the ligands, ions and nucleic acid a
backbone was built around. It runs inside RFdiffusion3's environment, so
`python3 proteincad/colab_worker.py setup --only ligandmpnn` is four 10 MB
checkpoints where that is installed, and a `ligandmpnn` runner appears. It
chooses a sequence and does not fold it: that check needs a GPU runner.

    PROTEINCAD_LIGANDMPNN_PYTHON    its interpreter       (RFdiffusion3's)
    PROTEINCAD_LIGANDMPNN_WEIGHTS   the four checkpoints  (~/.proteincad/ligandmpnn
                                                           on a Mac, /models/ligandmpnn else)
    PROTEINCAD_LIGANDMPNN_DEVICE    cpu or cuda, to override what is found
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default=None):
    value = os.environ.get(f"PROTEINCAD_{name}")
    return default if value is None or value == "" else value


# Where EvolutionaryScale serve the ESM3 models, and which of them to ask for.
# The open model answers to the same name over the API that its weights carry on
# Hugging Face, which is why one string does for both paths.
DEFAULT_ESM3_API_URL = "https://biohub.ai"
DEFAULT_ESM3_API_MODEL = "esm3-sm-open-v1"
# The documented place for the token: outside the repository entirely, like the
# model key next door. `.gitignore` has a `*-token` backstop for the day it is
# somewhere else, because a token committed to a public repo is one to revoke.
DEFAULT_ESM3_TOKEN_FILE = "~/.proteincad/esm3-token"


def esm3_token(config) -> str:
    """The ESM3 API token, from configuration or from a file.

    A file is the better of the two for a token that outlives one shell: the
    process does not carry it in its environment where every child inherits it,
    and nothing has to be retyped after a reboot. Read fresh each time, so
    writing the file does not need the server restarted.

    Order: an explicitly named file, then the environment, then the documented
    default path. Naming a file means it -- a named file that cannot be read is
    an empty token and a runner that is not offered, which is a better failure
    than silently using a different one.
    """
    named = str(getattr(config, "esm3_token_file", "") or "").strip()
    if named:
        try:
            return Path(named).expanduser().read_text().strip()
        except OSError:
            return ""
    asked = str(getattr(config, "esm3_token", "") or "").strip()
    if asked:
        return asked
    try:
        return Path(DEFAULT_ESM3_TOKEN_FILE).expanduser().read_text().strip()
    except OSError:
        return ""


def is_loopback(host: str) -> bool:
    """Is this server reachable only from the machine it runs on?"""
    return str(host or "").strip().lower() in ("127.0.0.1", "localhost", "::1", "")


def _flag(name: str, default: bool = False) -> bool:
    value = _env(name)
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8080
    web_dir: Path = ROOT / "web"
    data_dir: Path = ROOT / "data"
    verbose: bool = False

    # Empty means "whichever real runner this deployment has", resolved once at
    # startup by `preferred_runner` against the runners that actually built.
    # It used to default to "mock", which meant a server with a working GPU
    # still told its own agent that placeholder geometry was the house default
    # -- and an agent that believes that reaches for a real model only
    # deliberately, which is not how it should have to work.
    runner: str = ""
    compute_url: str = ""
    compute_token: str = ""
    compute_timeout: int = 120
    max_designs: int = 32
    allow_remote_config: bool = False

    # How long one GPU job may run before the worker kills it. The worker owns
    # the real limit (`JOB_TIMEOUT` in sqs_worker.py); this is the client's copy
    # of the same number, so a job that cannot finish inside it can be refused
    # here for nothing instead of being discovered an hour in. Keep the two in
    # step when either moves -- a client copy that is too generous only costs a
    # wasted hour, which is the failure it exists to prevent.
    gpu_job_seconds: int = 3600

    # The GPU this deployment may start for itself. Empty means it has none,
    # and the `ec2` runner is simply not offered.
    ec2_instance: str = ""
    ec2_region: str = ""
    ec2_profile: str = ""
    ec2_port: int = 8000
    ec2_scheme: str = "http"
    ec2_address: str = "public"
    ec2_token: str = ""
    ec2_idle_minutes: float = 20.0
    ec2_boot_timeout: int = 600

    # The hosted deployment this copy may borrow a GPU from, by being one of
    # its users. Unset by default, and then discovered from web/config.json --
    # the deployment's own address and user pool are already written down
    # there, once, and they are public values. Only the refresh token is a
    # credential, and it is never in here by default.
    cloud_url: str = ""
    cloud_auth_domain: str = ""
    cloud_client_id: str = ""
    cloud_token: str = ""
    cloud_token_file: str = ""

    # ESM3 over EvolutionaryScale's hosted API rather than local weights.
    #
    # This is the one design engine that needs no GPU at all: the model runs on
    # their machines, so a design is an HTTP request and this laptop can make
    # it. Offered only when a token resolves, because a `forge` runner that 401s
    # on every job would be worse than not having one.
    #
    # The URL is a setting and not a constant because the same client speaks to
    # a self-hosted or enterprise endpoint, and because an address that moves
    # should not need a new release.
    esm3_api_url: str = ""
    esm3_api_model: str = ""
    esm3_token: str = ""
    esm3_token_file: str = ""
    # Which interpreter has the `esm` package. Empty means this one. ESM3's
    # requirements have no reason to agree with the viewer's, and on the API
    # path the package is only a client, so a small environment of its own is
    # the cheap way to keep them apart.
    esm3_python: str = ""

    # PLACER, stage three: the side chains and ligand pose at a site, scored.
    #
    # The only model in this app that runs on this machine without a GPU, an
    # account or an endpoint -- 61 MB of weights that come with its checkout,
    # and it uses cuda, Apple's mps or the CPU as it finds them. So the whole
    # of its configuration is where it was installed, and the `placer` runner
    # is offered when that turns out to be a working environment.
    #
    # Empty means the built-in path, which is where `setup --only placer` puts
    # it. Set these to point at a checkout somewhere else -- a shared one on a
    # cluster, or a clone you keep under your home directory.
    placer_python: str = ""
    placer_home: str = ""
    # A checkpoint other than the one in the checkout. Almost never set:
    # upstream publish a single model and it is in the repository.
    placer_weights: str = ""
    # RPXDock's interpreter and its score tables, for the `rpxdock` runner. Empty
    # means where `setup --only rpxdock` puts them.
    rpxdock_python: str = ""
    rpxdock_tables: str = ""
    # RFdiffusion3 on this machine. Empty means the built-in paths, which is
    # where `setup --only rfd3` puts it.
    rfd3_python: str = ""
    rfd3_weights: str = ""
    # LigandMPNN, for the `ligandmpnn` runner. Empty means RFdiffusion3's own
    # interpreter and where `setup --only ligandmpnn` puts the checkpoints.
    ligandmpnn_python: str = ""
    ligandmpnn_weights: str = ""
    # DynamicMPNN, for the `dynamicmpnn` runner. Unlike the two above there is
    # NO default interpreter: its environment is python 3.10 with numpy 1 and
    # cannot be any of the others, so empty means the runner is not offered.
    dynamicmpnn_python: str = ""
    dynamicmpnn_weights: str = ""
    # ProDiT, for the `prodit` runner. Empty means the built-in paths, which is
    # where `setup --only prodit` puts them. The checkout is the model code --
    # upstream publish no package -- so there are three paths and not two.
    prodit_python: str = ""
    prodit_home: str = ""
    prodit_weights: str = ""

    structure_dirs: list = field(default_factory=list)

    def __post_init__(self):
        self.web_dir = Path(self.web_dir).resolve()
        self.data_dir = Path(self.data_dir).resolve()
        # Always derived, so overriding data_dir moves these with it.
        self.structure_dirs = [self.data_dir / "samples", self.cache_dir]

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def agents_dir(self) -> Path:
        """Agent campaigns, one folder per campaign.

        Beside jobs and scans rather than inside either, because a campaign
        outlives both: it is the thing that decided to run them, and it holds
        the record of why. See proteincad/agent.py.
        """
        return self.data_dir / "agents"

    @property
    def scans_dir(self) -> Path:
        """Rotational scans, one folder per scan, named after its contents.

        Separate from jobs_dir because the two are keyed differently and on
        purpose: a design job is numbered because asking twice is a second
        design, and a scan is hashed because asking twice is the same curve.
        """
        return self.data_dir / "scans"

    def ensure_dirs(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.scans_dir.mkdir(parents=True, exist_ok=True)
        self.agents_dir.mkdir(parents=True, exist_ok=True)

    def public(self) -> dict:
        """What is safe to tell the browser -- never the token."""
        return {
            "runner": self.runner,
            "compute_configured": bool(self.compute_url),
            # The address, so the panel can show what it is pointed at and
            # offer to change it. The token stays here.
            "compute_url": self.compute_url,
            "max_designs": self.max_designs,
            "allow_remote_config": self.allow_remote_config,
        }


def from_env(**overrides) -> Config:
    """Build a Config from the environment, with explicit overrides winning."""
    config = Config(
        host=_env("HOST", "127.0.0.1"),
        port=int(_env("PORT", 8080)),
        web_dir=Path(_env("WEB_DIR", ROOT / "web")),
        data_dir=Path(_env("DATA_DIR", ROOT / "data")),
        verbose=_flag("VERBOSE"),
        runner=str(_env("RUNNER", "")).strip(),
        compute_url=str(_env("COMPUTE_URL", "")).rstrip("/"),
        compute_token=str(_env("COMPUTE_TOKEN", "")),
        compute_timeout=int(_env("COMPUTE_TIMEOUT", 120)),
        max_designs=int(_env("MAX_DESIGNS", 32)),
        gpu_job_seconds=int(_env("GPU_JOB_SECONDS", 3600)),
        ec2_instance=str(_env("EC2_INSTANCE", "")).strip(),
        # AWS's own variables are the fallback so a machine already configured
        # for the CLI needs nothing else said.
        ec2_region=str(_env("EC2_REGION", "") or os.environ.get("AWS_DEFAULT_REGION", "")).strip(),
        ec2_profile=str(_env("EC2_PROFILE", "")).strip(),
        ec2_port=int(_env("EC2_PORT", 8000)),
        ec2_scheme=str(_env("EC2_SCHEME", "http")).strip(),
        ec2_address=str(_env("EC2_ADDRESS", "public")).strip(),
        # One worker, one token: the value the worker was started with. Kept
        # separate only so a deployment can talk to a Colab tunnel and an EC2
        # box at the same time without them sharing a secret.
        ec2_token=str(_env("EC2_TOKEN", "") or _env("COMPUTE_TOKEN", "")),
        ec2_idle_minutes=float(_env("EC2_IDLE", 20)),
        ec2_boot_timeout=int(_env("EC2_BOOT", 600)),
        # The hosted deployment, for borrowing its GPU. Every one of these has
        # a default read from web/config.json when it is left unset, so a
        # checkout that was deployed needs none of them said twice.
        cloud_url=str(_env("CLOUD_URL", "")).rstrip("/"),
        cloud_auth_domain=str(_env("CLOUD_AUTH_DOMAIN", "")).rstrip("/"),
        cloud_client_id=str(_env("CLOUD_CLIENT_ID", "")),
        cloud_token=str(_env("CLOUD_TOKEN", "")),
        cloud_token_file=str(_env("CLOUD_TOKEN_FILE", "")),
        # ESM3 over the hosted API. The URL and the model name are public
        # values with working defaults; only the token is a credential, and it
        # is never in here by default -- see `esm3_token`.
        esm3_api_url=str(_env("ESM3_API_URL", DEFAULT_ESM3_API_URL)).rstrip("/"),
        esm3_api_model=str(_env("ESM3_API_MODEL", DEFAULT_ESM3_API_MODEL)).strip(),
        esm3_token=str(_env("ESM3_TOKEN", "") or os.environ.get("ESM_API_KEY", "")),
        esm3_token_file=str(_env("ESM3_TOKEN_FILE", "")),
        esm3_python=str(_env("ESM3_PYTHON", "")).strip(),
        # PLACER. Paths rather than credentials, so all three have working
        # defaults in colab_worker.py and an empty value here means "wherever
        # setup put it".
        placer_python=str(_env("PLACER_PYTHON", "")).strip(),
        placer_home=str(_env("PLACER_HOME", "")).strip(),
        placer_weights=str(_env("PLACER_WEIGHTS", "")).strip(),
        rpxdock_python=str(_env("RPXDOCK_PYTHON", "")).strip(),
        rpxdock_tables=str(_env("RPXDOCK_TABLES", "")).strip(),
        rfd3_python=str(_env("RFD3_PYTHON", "")).strip(),
        rfd3_weights=str(_env("RFD3_WEIGHTS", "")).strip(),
        ligandmpnn_python=str(_env("LIGANDMPNN_PYTHON", "")).strip(),
        ligandmpnn_weights=str(_env("LIGANDMPNN_WEIGHTS", "")).strip(),
        prodit_python=str(_env("PRODIT_PYTHON", "")).strip(),
        prodit_home=str(_env("PRODIT_HOME", "")).strip(),
        prodit_weights=str(_env("PRODIT_WEIGHTS", "")).strip(),
        # On by default when this is a single-user server on loopback: following
        # a Colab tunnel to its new address is ordinary use there, and the risk
        # it carries -- pointing the server somewhere else -- needs something on
        # your own machine to do it. Off the moment the server is reachable from
        # anywhere else.
        allow_remote_config=_flag("ALLOW_REMOTE_CONFIG",
                                  default=is_loopback(_env("HOST", "127.0.0.1"))),
    )
    for key, value in overrides.items():
        if value is not None and hasattr(config, key):
            setattr(config, key, value)
    # After the overrides, because one of them may be the host. A default that
    # is derived from another setting has to be derived from its final value,
    # or `--host 0.0.0.0` would leave the loopback default in place -- which is
    # the one case it exists to prevent.
    if _env("ALLOW_REMOTE_CONFIG") is None and overrides.get("allow_remote_config") is None:
        config.allow_remote_config = is_loopback(config.host)
    config.__post_init__()
    return config
