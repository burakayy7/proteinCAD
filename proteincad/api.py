"""HTTP routes.

Add an endpoint by writing a function and decorating it:

    @route("POST", "/api/fold")
    def fold(request):
        sequence = request.json["sequence"]
        return {"pdb": my_model.predict(sequence)}

A handler receives a Request and returns either a JSON-serialisable object or a
Response for full control (text bodies, custom headers). Path parameters are
written as {name} and arrive in `request.params`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__, cognito
from .agent_tools import ToolError
from .analysis import analyse_structure, contacts, geometry
from .design import (build_fold_spec, build_fold_spec_for_text,
                     build_dock_spec, build_multistate_fold_spec, build_placer_spec,
                     build_placer_spec_for_text, build_predict_spec,
                     build_predict_spec_for_entities, build_predict_spec_for_text,
                     build_runners, design_options,
                     dock_options, dock_runner, gpu_machine, placer_options, predict_options, validate_spec)
from .ec2 import Ec2Error
from .emdb import EmdbError, fetch_map, fetch_meta, normalise
from .landscape import LandscapeError, backend_catalogue
from .rcsb import FetchError, fetch
from .structure import parse


@dataclass
class Request:
    method: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    context: Any = None  # the server's Context: .config and .jobs

    @property
    def json(self) -> dict:
        if not self.body:
            return {}
        try:
            return json.loads(self.body.decode("utf-8"))
        except json.JSONDecodeError as error:
            raise ApiError(f"invalid JSON body: {error}", 400) from error


@dataclass
class Response:
    body: bytes
    status: int = 200
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


Handler = Callable[[Request], Any]


class Router:
    """A routing table.

    There is more than one front end now. The local server serves everything
    under /api/ from the table below; the Lambda front end in cloud_api.py
    serves a smaller, authenticated set of its own. Each owns a Router, so
    importing one cannot register routes into the other -- which, with a single
    module-level list, it silently would.
    """

    def __init__(self, name: str = "api"):
        self.name = name
        self.routes: list[tuple[str, re.Pattern, Handler]] = []

    def route(self, method: str, pattern: str):
        """Register a handler. `pattern` may contain {name} path parameters."""
        regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

        def decorator(function: Handler) -> Handler:
            self.routes.append((method.upper(), regex, function))
            return function

        return decorator

    def dispatch(self, request: Request) -> Response:
        """Match a request against this table and run it."""
        matched_path = False
        for method, regex, handler in self.routes:
            match = regex.match(request.path)
            if not match:
                continue
            matched_path = True
            if method != request.method:
                continue
            request.params = match.groupdict()
            result = handler(request)
            if isinstance(result, Response):
                return result
            return Response(json.dumps(result).encode("utf-8"))

        status = 405 if matched_path else 404
        raise ApiError(f"no route for {request.method} {request.path}", status)


# The local server's table. `route` and `dispatch` below are its own methods, so
# every existing @route("GET", "/api/...") keeps working unchanged.
DEFAULT = Router("local")
ROUTES = DEFAULT.routes

# What this process actually loaded, against what is on disk now.
#
# The web files are read from disk on every request, so reloading the browser
# picks up a front-end change at once. Python is imported once and never
# reloads, so a change on this side leaves the old behaviour running behind the
# new interface -- which reads as the fix not working rather than as a process
# that needs restarting. Answering the question in /health is cheaper than
# remembering to ask it.
SOURCE = Path(__file__).resolve().parent


def _newest_source() -> float:
    try:
        return max((p.stat().st_mtime for p in SOURCE.glob("*.py")), default=0.0)
    except OSError:
        return 0.0


LOADED = _newest_source()


def stale() -> bool:
    """Has the code on disk moved on since this process imported it?"""
    # A second of slack: a file written while the process was starting is not a
    # change the process missed.
    return _newest_source() > LOADED + 1.0


route = DEFAULT.route
dispatch = DEFAULT.dispatch


# --------------------------------------------------------------------- routes


@route("GET", "/api/health")
def health(request: Request) -> dict:
    config = request.context.config
    cache = config.cache_dir
    cached = sorted(p.name for p in cache.glob("*.*")) if cache.is_dir() else []
    return {
        "status": "ok",
        "version": __version__,
        # True when the files on disk have moved on since this process started.
        # The front end reloads itself; this does not.
        "stale": stale(),
        "cached_structures": cached[:50],
        "cache_count": len(cached),
        "runners": request.context.jobs.runner_names(),
        # What each can do, so the panel decides where stage two goes from the
        # server's own answer and not from a list of names that would drift.
        # `fold` is the whole of stage two; `sequence` is its first half, which a
        # runner that cannot fold may still do.
        "runner_abilities": {
            name: {"fold": bool(getattr(runner, "does_fold", True)),
                   "sequence": bool(getattr(runner, "does_sequence",
                                            getattr(runner, "does_fold", True)))}
            for name, runner in sorted(request.context.jobs.runners.items())},
        **config.public(),
    }


@route("GET", "/api/structure/{pdb_id}")
def structure(request: Request) -> Response:
    """Serve a structure by id: local copy first, then the RCSB."""
    config = request.context.config
    pdb_id = request.params["pdb_id"]
    try:
        text, filename = fetch(pdb_id, config.cache_dir, *config.structure_dirs)
    except FetchError as error:
        raise ApiError(str(error), 404) from error
    return Response(
        text.encode("utf-8"),
        content_type="chemical/x-pdb" if filename.endswith((".pdb", ".ent")) else "chemical/x-cif",
        headers={"X-Structure-Filename": filename},
    )


@route("GET", "/api/structure/{pdb_id}/summary")
def structure_summary(request: Request) -> dict:
    """Parse a structure on the server and report what is in it."""
    config = request.context.config
    pdb_id = request.params["pdb_id"]
    try:
        text, filename = fetch(pdb_id, config.cache_dir, *config.structure_dirs)
    except FetchError as error:
        raise ApiError(str(error), 404) from error
    return analyse_structure(parse(text, name=filename))


@route("GET", "/api/map/{emdb_id}")
def emdb_map(request: Request) -> Response:
    """Serve an EMDB density map: the local copy first, then the EBI.

    The bytes go out still gzipped, exactly as they arrived. The browser reads
    CCP4 already -- it has to, so a static copy of the viewer can open a map
    with no server behind it -- and a second reader here would be a second place
    for the axis-order handling to be wrong.
    """
    config = request.context.config
    try:
        data, filename = fetch_map(request.params["emdb_id"], config.cache_dir)
    except EmdbError as error:
        raise ApiError(str(error), 404) from error
    return Response(
        data,
        content_type="application/gzip",
        # A map is tens of megabytes and an EMDB entry never changes once it is
        # released, so re-fetching it on every reload is pure waste.
        headers={"X-Map-Filename": filename, "Cache-Control": "public, max-age=86400"},
    )


@route("GET", "/api/map/{emdb_id}/meta")
def emdb_meta(request: Request) -> dict:
    """Title, recommended contour level and any fitted models.

    The contour level is the one worth having: a map shown at the wrong level is
    either a solid block or nothing at all, and this is the level the depositors
    chose to look at it at.
    """
    config = request.context.config
    try:
        identifier = normalise(request.params["emdb_id"])
    except EmdbError as error:
        raise ApiError(str(error), 400) from error
    return fetch_meta(identifier, config.cache_dir)


@route("POST", "/api/analyze")
def analyze(request: Request) -> dict:
    """Measure a set of atoms sent by the viewer.

    Body: {"elements": ["C", "N", ...], "coords": [x, y, z, x, y, z, ...]}
    or    {"pdb": "<file contents>"}

    This is the round trip a model will use: the browser posts a selection,
    the server answers with numbers (or, later, new coordinates).
    """
    payload = request.json
    if "pdb" in payload:
        parsed = parse(payload["pdb"], name=payload.get("name", "posted"))
        return analyse_structure(parsed)

    flat = payload.get("coords") or []
    if len(flat) % 3 != 0:
        raise ApiError("coords must be a flat list of x, y, z triples")
    coords = [(flat[i], flat[i + 1], flat[i + 2]) for i in range(0, len(flat), 3)]
    elements = payload.get("elements") or []
    result = geometry(elements, coords)
    result["name"] = payload.get("name", "selection")

    groups = payload.get("groups")
    if groups and len(groups) == len(coords):
        result["contacts"] = contacts(coords, groups, float(payload.get("cutoff", 4.0)))
    return result


# ---------------------------------------------------------------- design jobs


@route("POST", "/api/design")
def design(request: Request) -> dict:
    """Queue a design job built by the viewer.

    The body is the spec from web/src/design/spec.js: a cropped target, the
    hotspot residues to build against, a length range and how many designs to
    make. The response is the job, which the browser then polls.
    """
    try:
        spec = validate_spec(request.json)
    except ValueError as error:
        raise ApiError(str(error), 400) from error
    try:
        job = request.context.jobs.submit(spec)
    except ValueError as error:
        raise ApiError(str(error), 400) from error
    return job.to_dict()


@route("GET", "/api/design/options")
def design_option_catalogue(request: Request) -> dict:
    """Every protocol and setting RFdiffusion can be asked for.

    The panel builds itself from this rather than hardcoding a control per
    setting, so the table in colab_worker.py -- which is also what the command
    line is built from -- is the only place a capability is written down.
    """
    return design_options()


@route("POST", "/api/compute")
def compute(request: Request) -> dict:
    """Point this server at a different GPU endpoint, without restarting it.

    A Colab quick tunnel gets a new address and a new token every session, and
    until now the only way to follow it was to stop the server and start it
    again -- losing the job list, and retyping a command line for what is one
    line of configuration. Restarting a Colab session to free a GPU should not
    cost the app as well.

    Allowed by default only when the server is bound to loopback: on a shared
    address this is a way to make somebody else's server talk to yours.
    """
    config = request.context.config
    if not config.allow_remote_config:
        raise ApiError(
            "this server will not take a compute endpoint over the API. It is bound to "
            f"{config.host}, not loopback; start it with PROTEINCAD_ALLOW_REMOTE_CONFIG=1 "
            "if that is what you want.", 403)

    payload = request.json
    url = str(payload.get("url", "")).strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise ApiError("the compute url has to start with http:// or https://")
    config.compute_url = url
    config.compute_token = str(payload.get("token", "")).strip()
    # Rebuilt rather than mutated: build_runners is the one place that decides
    # what a configuration can run, and it stays that way.
    request.context.jobs.runners = build_runners(config)
    return {"runners": request.context.jobs.runner_names(), **config.public()}


# ------------------------------------------------------------------- the gpu


@route("GET", "/api/gpu")
def gpu(request: Request) -> dict:
    """Where the on-demand GPU is, and when it turns itself off.

    Answers `{"configured": false}` rather than 404 when this deployment has no
    instance of its own, so the panel can ask once and hide the section without
    having to tell a missing feature apart from a missing server.
    """
    machine = gpu_machine(request.context.jobs.runners)
    if machine is None:
        return {"configured": False}
    return machine.status()


@route("POST", "/api/gpu/start")
def gpu_start(request: Request) -> dict:
    """Warm it up before there is a job for it.

    Waking takes a minute or two, and that minute is better spent while a
    design is still being set up than after Run has been pressed. Returns at
    once and leaves the panel to poll; the start holds the instance up for a
    full idle window, so pressing this buys time to work in rather than a box
    that stops again while you think.
    """
    machine = _machine(request)
    machine.start_soon()
    return machine.status()


@route("POST", "/api/gpu/stop")
def gpu_stop(request: Request) -> dict:
    """Stop paying for it now, rather than at the end of the idle window."""
    machine = _machine(request)
    if machine.leases:
        raise ApiError("a job is using the GPU right now; cancel it first", 409)
    try:
        machine.stop("asked from the panel")
    except Ec2Error as error:
        raise ApiError(str(error), 502) from error
    return machine.status()


def _machine(request: Request):
    machine = gpu_machine(request.context.jobs.runners)
    if machine is None:
        raise ApiError(
            "this server has no GPU instance of its own. Set PROTEINCAD_EC2_INSTANCE to one "
            "and restart it -- see deploy/aws/README.md.", 404)
    return machine


@route("GET", "/api/jobs")
def jobs(request: Request) -> dict:
    return {"jobs": [job.to_dict() for job in request.context.jobs.list()]}


@route("GET", "/api/jobs/{job_id}")
def job_status(request: Request) -> dict:
    job = _job(request)
    return job.to_dict()


@route("POST", "/api/jobs/{job_id}/cancel")
def job_cancel(request: Request) -> dict:
    job = _job(request)
    request.context.jobs.cancel(job.id)
    return job.to_dict()


@route("GET", "/api/jobs/{job_id}/designs/{index}")
def job_design(request: Request) -> Response:
    """One design, as a PDB file ready to load straight into the viewer."""
    job = _job(request)
    try:
        index = int(request.params["index"])
    except ValueError as error:
        raise ApiError("design index must be a number", 400) from error

    path = job.design_path(index)
    if path is None or not path.is_file():
        raise ApiError(f"job {job.id} has no design {index}", 404)
    return Response(
        path.read_bytes(),
        content_type="chemical/x-pdb",
        headers={"X-Design-Name": job.designs[index]["name"]},
    )


@route("POST", "/api/jobs/{job_id}/designs/{index}/fold")
def job_fold(request: Request) -> dict:
    """Take one finished backbone on to the next stage.

    The browser sends only which design it means and how many sequences it
    wants; the spec is built here from the target and the backbone already on
    disk, so the sequence is designed against exactly what the model saw.
    """
    job = _job(request)
    try:
        index = int(request.params["index"])
    except ValueError as error:
        raise ApiError("design index must be a number", 400) from error
    try:
        spec = validate_spec(build_fold_spec(job, index, request.json))
        return request.context.jobs.submit(spec).to_dict()
    except ValueError as error:
        raise ApiError(str(error), 400) from error


@route("GET", "/api/jobs/{job_id}/designs/{index}/complex")
def job_complex(request: Request) -> dict:
    """The target and the chain designed against it, in one file, one frame.

    Free and read-only: it runs the same join `build_fold_spec` does on the
    way into sequence design and hands the structure back instead of queueing
    it. Here so the agent that runs in the browser can `assemble_complex`
    against a local server exactly as it does against the hosted one -- which
    is how that agent gets tested before it is published.
    """
    job = _job(request)
    try:
        index = int(request.params["index"])
    except ValueError as error:
        raise ApiError("design index must be a number", 400) from error
    try:
        spec = build_fold_spec(job, index, {})
    except ValueError as error:
        raise ApiError(str(error), 400) from error
    part = spec.get("complex") or {}
    return {"pdb": part.get("pdb", ""), "binderChains": part.get("binderChains") or [],
            "job": job.id, "design": index}


# ------------------------------------------------------- stage three: placer


@route("POST", "/api/placer")
def placer_text(request: Request) -> dict:
    """Score a site in a structure the caller has: PLACER over a neighbourhood.

    The counterpart of POST /fold, and the same two shapes -- a `pdb` here, or
    a `job` and `design` through the route below. It takes one structure and a
    place in it:

        {"pdb": "...", "name": "design.pdb",
         "site": {"targetRes": "A-149"}, "settings": {"samples": 50}}

    `site` is upstream's own vocabulary, checked here: `targetRes` for the
    pocket protocol, `predictLigand` for a ligand's pose. See
    `placer_site_problems` in colab_worker.py, which is the one place that
    decides whether a site is readable.
    """
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    settings = dict(settings or {})
    settings.setdefault("model", request.context.config.runner)
    site = payload.get("site")
    if site is not None and not isinstance(site, dict):
        raise ApiError("site must be an object", 400)

    try:
        spec = validate_spec(build_placer_spec_for_text(
            str(payload.get("pdb") or ""),
            str(payload.get("name") or "structure.pdb"),
            dict(site or {}), settings))
    except ValueError as error:
        raise ApiError(str(error), 400) from error

    job = request.context.jobs.submit(spec).to_dict()
    # What the caller needs to report without fetching the spec back: where it
    # looked and how hard it looked, which are the two things that make one
    # ensemble comparable with another.
    job["site"] = spec.get("site") or {}
    job["samples"] = (spec.get("run") or {}).get("samples")
    return job


@route("GET", "/api/placer/options")
def placer_option_catalogue(request: Request) -> dict:
    """The protocols, settings and thresholds stage three can be asked for.

    Served for the same reason `design/options` is: the table lives in
    colab_worker.py beside the code that reads it, so the panel's controls and
    the worker's idea of a good ensemble cannot drift apart.
    """
    return placer_options()


@route("POST", "/api/jobs/{job_id}/designs/{index}/placer")
def job_placer(request: Request) -> dict:
    """Score the site in one design this server produced.

    Takes any kind of job, unlike the fold route -- but the useful one is a
    *fold* job, because its output is a backbone wearing a real sequence.
    Pointed at a bare backbone it is refused with that reason: PLACER predicts
    side chains, and a backbone has none. See `sequence_share`.
    """
    job = _job(request)
    try:
        index = int(request.params["index"])
    except ValueError as error:
        raise ApiError("design index must be a number", 400) from error
    try:
        spec = validate_spec(build_placer_spec(job, index, request.json))
        return request.context.jobs.submit(spec).to_dict()
    except ValueError as error:
        raise ApiError(str(error), 400) from error


# ------------------------------------------------- predicting a complex


def _predict_payload(request: Request) -> tuple:
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    settings = dict(settings or {})
    settings.setdefault("model", request.context.config.runner)
    return payload, settings


def _predict_reply(queued: dict, spec: dict) -> dict:
    """What was understood, so nobody has to fetch the spec to find out."""
    queued["chains"] = [{"id": c["id"], "type": c["type"],
                         "from": (c.get("from") or {}).get("chain", ""),
                         "length": len(c.get("sequence") or ""),
                         "msa": bool(c.get("msa"))} for c in spec["chains"]]
    queued["binder"] = spec.get("binder") or []
    queued["notes"] = spec.get("notes") or []
    return queued


@route("POST", "/api/predict")
def predict_text(request: Request) -> dict:
    """Predict a complex: from a structure, from typed chains, or from both.

        {"pdb": "...", "name": "x.pdb", "settings": {"chains": "AB", "binder": "B"}}
        {"entities": [{"type": "protein", "sequence": "..."},
                      {"type": "ligand", "ccd": "ATP"}], "settings": {"samples": 2}}
    """
    payload, settings = _predict_payload(request)
    name = str(payload.get("name") or "complex")
    try:
        if payload.get("pdb"):
            settings.setdefault("add", payload.get("entities"))
            spec = build_predict_spec_for_text(str(payload["pdb"]), name, settings)
        else:
            spec = build_predict_spec_for_entities(payload.get("entities") or [], name, settings)
        spec = validate_spec(spec)
    except (ValueError, TypeError) as error:
        raise ApiError(str(error), 400) from error
    return _predict_reply(request.context.jobs.submit(spec).to_dict(), spec)


@route("GET", "/api/predict/options")
def predict_option_catalogue(request: Request) -> dict:
    """What a prediction can be asked for, and how to read one."""
    return {**predict_options(), "available": True, "why": ""}


@route("POST", "/api/jobs/{job_id}/designs/{index}/predict")
def job_predict(request: Request) -> dict:
    """Predict one design against the target it was made for."""
    job = _job(request)
    try:
        index = int(request.params["index"])
    except ValueError as error:
        raise ApiError("design index must be a number", 400) from error
    try:
        spec = validate_spec(build_predict_spec(job, index, request.json))
        return _predict_reply(request.context.jobs.submit(spec).to_dict(), spec)
    except (ValueError, TypeError) as error:
        raise ApiError(str(error), 400) from error


# -------------------------------------------------------------------- docking


def _dock_spec(request: Request) -> dict:
    """The job a request means, checked. Shared by the run and the dry run."""
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    settings = dict(settings or {})
    settings["model"] = settings.get("model") or dock_runner(request.context.jobs, request.context.config)

    def design(job_id):
        try:
            return request.context.jobs.get(int(job_id))
        except (TypeError, ValueError):
            return None

    try:
        return validate_spec(build_dock_spec(
            payload.get("architecture"), payload.get("bodies"), settings, design,
            str(payload.get("name") or "")))
    except (ValueError, TypeError) as error:
        raise ApiError(str(error), 400) from error


def _dock_reply(queued: dict, spec: dict) -> dict:
    """What was understood: the ring that was found in each component, above all."""
    queued["architecture"] = spec["architecture"]
    queued["components"] = spec.get("components_read") or []
    queued["notes"] = spec.get("notes") or []
    return queued


@route("POST", "/api/dock")
def dock(request: Request) -> dict:
    """Dock one, two or three bodies into an architecture, with RPXDock.

        {"architecture": "T32",
         "bodies": [{"pdb": "...", "name": "trimer.pdb", "allowed": "A10-40"},
                    {"job": 4, "design": 0}],
         "settings": {"keep": 10, "table": "ilv_h"}}
    """
    spec = _dock_spec(request)
    return _dock_reply(request.context.jobs.submit(spec).to_dict(), spec)


@route("POST", "/api/dock/validate")
def dock_validate(request: Request) -> dict:
    """The same check, with nothing queued: what each component was taken for."""
    spec = _dock_spec(request)
    return {"ok": True, "architecture": spec["architecture"], "mode": spec["mode"],
            "components": spec["components_read"], "notes": spec["notes"],
            "runner": spec["model"], "run": spec["run"]}


@route("GET", "/api/dock/options")
def dock_option_catalogue(request: Request) -> dict:
    """What docking can be asked for, and whether anything here can do it."""
    runner = dock_runner(request.context.jobs, request.context.config)
    found = request.context.jobs.runner(runner)
    tables = getattr(getattr(found, "generator", None), "tables", None)
    why = "" if runner != "mock" else (
        "Nothing here can dock. RPXDock runs on this machine without a GPU: "
        "python3 proteincad/colab_worker.py setup --only rpxdock, then restart.")
    return {**dock_options(tables), "available": not why, "why": why, "runner": runner}


@route("POST", "/api/design/validate")
def design_validate(request: Request) -> dict:
    """Check a spec without running it. The free dry run, and a real check.

    A refusal comes back as `accepted: false` with the reason rather than as a
    4xx, because a dry run that fails is a normal answer and should not read
    to the panel like the server being down.
    """
    try:
        return {"accepted": True, "spec": validate_spec(request.json)}
    except ValueError as error:
        return {"accepted": False, "error": str(error)}


@route("POST", "/api/fold")
def fold_text(request: Request) -> dict:
    """Design a sequence for a structure the caller built, not for a job.

    The counterpart of POST /fold on the hosted API, and the same two shapes:
    a `pdb` with `chains`, or `states` for one sequence across several
    conformations. It is how an assembly the agent put together itself -- a
    ring, a merged motor -- gets a sequence at all.
    """
    payload = request.json if isinstance(request.json, dict) else {}
    settings = payload.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ApiError("settings must be an object", 400)
    settings = dict(settings or {})
    settings.setdefault("model", request.context.config.runner)

    states = payload.get("states")
    try:
        if isinstance(states, list) and states:
            prepared = [{"name": str(s.get("name") or "state.pdb"),
                         "pdb": str(s.get("pdb") or ""),
                         "chains": s.get("chains"),
                         # Carried as given, including absent: the builder reads
                         # a missing weight as 1 and refuses one that is not a
                         # number, so there is one place that decides.
                         **({} if s.get("weight") is None
                            else {"weight": s["weight"]})}
                        for s in states if isinstance(s, dict)]
            spec = validate_spec(build_multistate_fold_spec(prepared, settings))
        else:
            spec = validate_spec(build_fold_spec_for_text(
                str(payload.get("pdb") or ""),
                str(payload.get("name") or "structure.pdb"),
                payload.get("chains"), settings))
    except ValueError as error:
        raise ApiError(str(error), 400) from error

    job = request.context.jobs.submit(spec).to_dict()
    run = spec.get("run") or {}
    job["designing"] = (spec.get("complex") or {}).get("binderChains") or []
    job["tiedChains"] = run.get("tiedChains") or []
    job["tiedGroups"] = run.get("tiedGroups") or []
    # Echoed so the caller can report the weighting it asked for. Absent when
    # nobody asked, which is the ordinary job.
    if run.get("tiedWeights"):
        job["tiedWeights"] = run["tiedWeights"]
    return job


def _job(request: Request):
    try:
        job_id = int(request.params["job_id"])
    except ValueError as error:
        raise ApiError("job id must be a number", 400) from error
    job = request.context.jobs.get(job_id)
    if job is None:
        raise ApiError(f"no job {job_id}", 404)
    return job


# ------------------------------------------------------- rotational landscape


@route("POST", "/api/landscape")
def landscape_scan(request: Request) -> dict:
    """Scan a two-component assembly through a turn about its shared axis.

    Body: the assembly as PDB text, which chains are the rotor and which are
    the axle, the step in degrees and the scoring backend. The reply is the
    scan -- which may already be finished, because a scan is named after its
    own contents and an identical request is answered from disk rather than
    computed again.
    """
    try:
        return request.context.scans.submit(request.json)
    except LandscapeError as error:
        raise ApiError(str(error), 400) from error


@route("GET", "/api/landscape/options")
def landscape_options(request: Request) -> dict:
    """What this build can score a landscape with, and why not, where it cannot.

    Asked once, so the panel can show the Rosetta option greyed out with the
    reason on it rather than offering a backend that fails when pressed.
    """
    return {"backends": backend_catalogue()}


@route("GET", "/api/landscape/{scan_id}")
def landscape_status(request: Request) -> dict:
    """One scan: progress while it runs, the curve and the descriptors when done.

    `?points=1` asks for the curve mid-scan, which is what draws a partial
    landscape instead of a progress bar.
    """
    scan_id = _scan_id(request)
    wants_points = request.query.get("points") in ("1", "true", "yes")
    state = request.context.scans.status(scan_id, points=wants_points)
    if not state.get("exists"):
        raise ApiError(f"no scan {scan_id}", 404)
    return state


@route("POST", "/api/landscape/{scan_id}/cancel")
def landscape_cancel(request: Request) -> dict:
    """Stop a scan. The angles already computed stay, and resubmitting resumes."""
    scan_id = _scan_id(request)
    state = request.context.scans.cancel(scan_id)
    if not state.get("exists"):
        raise ApiError(f"no scan {scan_id}", 404)
    return state


@route("GET", "/api/landscapes")
def landscape_list(request: Request) -> dict:
    return {"scans": request.context.scans.list()}


def _scan_id(request: Request) -> str:
    """A scan id is a hex digest, and nothing else gets to name a directory."""
    scan_id = request.params["scan_id"]
    if not re.fullmatch(r"[0-9a-f]{8,32}", scan_id):
        raise ApiError("a scan id is a hex digest", 400)
    return scan_id


# --------------------------------------------------- borrowing the hosted GPU
#
# Signing this copy in to the deployed proteinCAD, so the local agent can send
# jobs to the GPU that already exists rather than starting a second one. The
# token is a credential: it arrives once, is written to the data directory with
# owner-only permissions, and is never sent back.


@route("GET", "/api/cloud")
def cloud_status(request: Request) -> dict:
    """Whether this copy is signed in to a hosted deployment, and as whom."""
    config = request.context.config
    session = request.context.cloud
    return {
        "url": config.cloud_url,
        "runner": "cloud" in request.context.jobs.runner_names(),
        **session.public(),
    }


@route("POST", "/api/cloud/token")
def cloud_sign_in(request: Request) -> dict:
    """Take a refresh token copied from the website, and use it from now on.

    Body: {"token": "<refresh token>"}  -- or {"token": ""} to sign out.

    Loopback only, for the same reason POST /api/compute is: on a shared
    address this would be a way to make somebody else's server act as you.
    """
    config = request.context.config
    if not config.allow_remote_config:
        raise ApiError(
            "this server will not take a sign-in over the API. It is bound to "
            f"{config.host}, not loopback.", 403)

    token = str(request.json.get("token") or "").strip()
    session = request.context.cloud
    if token:
        session.set_refresh(token)
        # Checked before it is kept, so a mistyped paste is an error message
        # rather than a runner that fails on the first job.
        verdict = session.check()
        if not verdict.get("signed_in"):
            session.forget()
            raise ApiError(verdict.get("why") or "that sign-in did not work", 400)
        cognito.save_refresh_token(config, token)
    else:
        session.forget()
        cognito.save_refresh_token(config, "")

    # Rebuilt rather than mutated: build_runners is the one place that decides
    # what a configuration can run, and signing in changes that answer.
    request.context.jobs.runners = build_runners(config, session)
    return {"url": config.cloud_url,
            "runner": "cloud" in request.context.jobs.runner_names(),
            "runners": request.context.jobs.runner_names(),
            **session.public()}


# ------------------------------------------------------------------ the agent
#
# The model lives on this side of the wire and so does its key. Nothing in web/
# ever holds a credential -- see the note at the top of web/src/api.js -- so the
# panel posts a prompt and polls an event log, and the loop runs here.
#
# A handful of routes, which is the whole interface: ask what the agent is, start
# a campaign, say something to it, read what it has done, answer the gate it is
# parked on, download what it produced, and delete a campaign you are done with.


@route("GET", "/api/agent")
def agent_status(request: Request) -> dict:
    """Whether the agent is configured, what it is made of, and its campaigns.

    Answers with `configured: false` and the reason rather than 404ing, so the
    panel can show the setup instructions instead of having to tell a feature
    that is missing apart from a server that is old.
    """
    return request.context.agents.status()


@route("POST", "/api/agent/check")
def agent_check(request: Request) -> dict:
    """Ask the provider whether this key and this model actually work.

    A request of its own because the alternative is finding out three tool
    calls into a campaign, where a wrong model name reads as the agent being
    broken.
    """
    return request.context.agents.check()


@route("POST", "/api/agent/effort")
def agent_effort(request: Request) -> dict:
    """How hard the model thinks per turn: {"effort": "high"}.

    A preference, remembered across restarts, and refused when the deployment
    names one in PROTEINCAD_AGENT_EFFORT -- the same rule the model follows,
    for the same reason.
    """
    try:
        return request.context.agents.set_effort(request.json.get("effort", ""))
    except ToolError as error:
        raise ApiError(str(error), 400) from error


@route("POST", "/api/agent/model")
def agent_model(request: Request) -> dict:
    """Change which model the agent drives: {"model": "gpt-5.1"}.

    Remembered across restarts, because it is a preference rather than a fact
    about the deployment. A server started with PROTEINCAD_AGENT_MODEL set
    refuses, and says why: configuration wins over a click, and a click that
    appears to work and does not is worse than one that is declined.
    """
    try:
        return request.context.agents.set_model(request.json.get("model", ""))
    except ToolError as error:
        raise ApiError(str(error), 400) from error


@route("POST", "/api/agent")
def agent_start(request: Request) -> dict:
    """Start a campaign.

    Body: {"goal": "...", "scene": {...}, "structures": [{"name", "pdb"}],
           "budget": {...}, "auto_approve": false}

    `scene` is what app.session() produces -- what the user is looking at --
    and is optional: an agent given a goal and no scene fetches its own
    structures.

    `structures` is the same scene as coordinates, written straight into the
    campaign workspace. Describing a structure is not the same as handing it
    over: a campaign told "there is a C3 ring called X on the screen" and given
    no way to open X stops and asks the person to go and find it. The text goes
    to disk and never into the model's input -- it reads the names from the
    scene and opens what it needs.
    """
    payload = request.json
    store = request.context.agents
    try:
        campaign = store.start(
            payload.get("goal") or payload.get("prompt") or "",
            budget=payload.get("budget") if isinstance(payload.get("budget"), dict) else None,
            auto_approve=bool(payload.get("auto_approve")),
            scene=payload.get("scene") if isinstance(payload.get("scene"), dict) else None,
            structures=payload.get("structures"),
        )
    except ToolError as error:
        raise ApiError(str(error), 400) from error
    return campaign.to_dict()


@route("GET", "/api/agent/{campaign_id}")
def agent_campaign(request: Request) -> dict:
    """One campaign, plus everything that has happened since `?since=<seq>`.

    The event log is the interface: the panel holds a cursor, asks for what is
    new, and never has to be told what changed. Same shape whether the campaign
    is running, parked on an approval or finished last week.
    """
    campaign = _campaign(request)
    try:
        since = int(request.query.get("since", 0))
    except ValueError as error:
        raise ApiError("since must be a sequence number", 400) from error
    return {**campaign.to_dict(), "log": campaign.events(since=since)}


@route("POST", "/api/agent/{campaign_id}/message")
def agent_message(request: Request) -> dict:
    """Say something to a campaign. Also what restarts a parked one."""
    campaign = _campaign(request)
    try:
        request.context.agents.message(campaign, request.json.get("text", ""))
    except ToolError as error:
        raise ApiError(str(error), 400) from error
    return campaign.to_dict()


@route("POST", "/api/agent/{campaign_id}/decide")
def agent_decide(request: Request) -> dict:
    """Answer the gate: {"approve": true} or {"approve": false, "why": "..."}.

    A decline is an answer rather than an error -- the tool call gets a result
    saying the person said no, and the agent decides what to do instead. Also
    takes {"budget": {"turns": 20}} to let a campaign that ran out carry on.
    """
    campaign = _campaign(request)
    payload = request.json
    store = request.context.agents
    try:
        if isinstance(payload.get("budget"), dict):
            store.raise_budget(campaign, payload["budget"])
        if "approve" in payload:
            store.decide(campaign, bool(payload["approve"]), str(payload.get("why") or ""))
    except ToolError as error:
        raise ApiError(str(error), 400) from error
    return campaign.to_dict()


@route("POST", "/api/agent/{campaign_id}/scene")
def agent_scene(request: Request) -> dict:
    """The viewer says what is on screen now.

    Body: {"scene": {...}, "structures": [{"name", "pdb"}]} -- the same two
    shapes `POST /api/agent` takes at the start, sent again whenever the person
    loads, closes or moves something. It replaces what the campaign knew rather
    than adding to it, and the structures come only when the set has changed,
    so this is small and frequent rather than large and rare.

    Refused by the campaign itself when it was started without the scene: a
    campaign the person chose not to share the viewer with does not get it
    shared later through another door.
    """
    campaign = _campaign(request)
    payload = request.json
    scene = payload.get("scene") if isinstance(payload.get("scene"), dict) else None
    structures = payload.get("structures") if isinstance(payload.get("structures"), list) else None
    campaign.watch_scene(scene, structures)
    return campaign.to_dict()


@route("POST", "/api/agent/{campaign_id}/cancel")
def agent_cancel(request: Request) -> dict:
    """The kill switch. What it has produced stays; saying anything to it
    afterwards starts it again."""
    campaign = _campaign(request)
    return request.context.agents.cancel(campaign).to_dict()


@route("POST", "/api/agent/{campaign_id}/delete")
def agent_delete(request: Request) -> dict:
    """Delete one campaign: its transcript, notes, workspace and results.

    A POST rather than a DELETE because it is one of the routes the panel
    already reaches through every proxy and the browser's own CORS rules, and a
    new verb is a new thing to allow in each. Allowed at any moment, including
    while the campaign is working or stalled: it is stopped and then removed, and
    a loop that has not noticed yet can no longer write to it. Answers with what
    went, not with the campaign, which no longer exists to be described.
    """
    campaign = _campaign(request)
    try:
        return request.context.agents.delete(campaign)
    except ToolError as error:
        raise ApiError(str(error), 400) from error


@route("GET", "/api/agent/{campaign_id}/artifacts/{name}")
def agent_artifact(request: Request) -> Response:
    """A design the agent saved, as a file. The point of the whole thing."""
    campaign = _campaign(request)
    name = request.params["name"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", name) or ".." in name:
        raise ApiError("that is not an artifact name", 400)
    try:
        path = campaign.artifact_path(name)
    except Exception as error:
        raise ApiError("that is not an artifact of this campaign", 400) from error
    if not path.is_file():
        raise ApiError(f"this campaign has no artifact {name}", 404)
    return Response(
        path.read_bytes(),
        content_type="chemical/x-cif" if name.endswith(".cif") else "chemical/x-pdb",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@route("GET", "/api/agent/{campaign_id}/files/{name}")
def agent_file(request: Request) -> Response:
    """A working file from the campaign's workspace.

    Not a result -- the agent publishes those itself -- but downloadable all
    the same, because the alternative is a structure that exists, is correct,
    and that nobody but the agent can reach.
    """
    campaign = _campaign(request)
    name = request.params["name"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", name) or ".." in name:
        raise ApiError("that is not a file name", 400)
    try:
        path = campaign.file_path(name)
    except Exception as error:
        raise ApiError("that is not a file of this campaign", 400) from error
    if not path.is_file():
        raise ApiError(f"this campaign has no file {name}", 404)
    return Response(
        path.read_bytes(),
        content_type="chemical/x-cif" if name.endswith(".cif") else "chemical/x-pdb",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


def _campaign(request: Request):
    campaign = request.context.agents.get(request.params["campaign_id"])
    if campaign is None:
        raise ApiError(f"no campaign {request.params['campaign_id']}", 404)
    return campaign


@route("POST", "/api/session")
def session(request: Request) -> dict:
    """Accept the viewer's scene description.

    Nothing is persisted yet -- this exists so the front end already has a place
    to send "here is what the user is looking at" when a model needs context.
    """
    payload = request.json
    structures = payload.get("structures", [])
    return {
        "received": True,
        "structures": [s.get("name") for s in structures],
        "selection": payload.get("selection", []),
    }
