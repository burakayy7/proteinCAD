"""What the agent can do, and the schemas it says it with.

Every tool here is a front door that already existed. `submit_design` goes
through `validate_spec`, the same function the Design panel's POST goes through;
`scan_landscape` goes through `ScanStore.submit`, the same one the Motion tab
uses; the GPU tools are `ec2.Machine`. So the agent cannot express a job a
person could not, and a rule added to the validator binds it without this file
changing. That is the whole safety argument, and it is why the tools are
written as wrappers rather than as a second implementation.

Shape of a tool, from docs/ai-agent.md: few, large and intention-shaped, each
answering with numbers rather than prose. `submit_design` takes a protocol, a
site expression and a length range -- not forty settings -- because the
catalogue carries the settings and the site language already describes 3D state
in text.

Each entry declares what it costs:

    cost "none"   reading, measuring, writing a file in the workspace
    cost "cpu"    minutes of this machine (a landscape scan)
    cost "long"   a run expected to take more than ten minutes of THIS machine
                  (a relax of a big structure). Needs a person's yes for that
                  call, and a campaign told "do not ask me" does not give it:
                  what is being protected is a laptop, not a budget.
    cost "gpu"    money. Needs approval unless the campaign was told otherwise.

The cost is not advisory. agent.py reads it, and a `gpu` or `long` tool does not
run until a human has pressed Approve.
"""

from __future__ import annotations

import copy
import json
import math
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import assay_bridge, emdb, headless, mock_design, rosetta_design, skills
from . import mutate as mutate_module
from . import mutations as point_mutations
from . import shift as shift_module
from . import geometry as geometry_backend
from . import stereo as stereo_backends
from .analysis import analyse_structure
from .colab_worker import (ENGINES, LOAD_SECONDS, describe_options, minutes,
                           seconds_per_step)

# The engines the agent may name, read off the catalogue rather than listed.
#
# These go into a JSON schema an LLM is handed, so a stale list does not fail
# anywhere -- the model simply never asks for the engine, and the feature reads
# as unimplemented. That is how it would have gone for Proteina-Complexa: three
# hardcoded `["rfdiffusion", "esm3"]` enums, all of them valid-looking.
ENGINE_IDS = [engine["id"] for engine in ENGINES]
from .design import (REAL_RUNNERS, build_fold_spec, build_fold_spec_for_text,
                     build_multistate_fold_spec, build_placer_spec,
                     build_placer_spec_for_text, build_predict_spec,
                     build_predict_spec_for_entities, build_predict_spec_for_text,
                     build_dock_spec, dock_runner, gpu_machine, unfinishable, validate_spec)
from .colab_worker import (placer_describe_options, predict_describe_options, site_name, PLACER_SAMPLES,
                           PLACER_INLINE_SAMPLES, DOCK_KEEP, DOCK_OPTIONS, DOCK_READING,
                           RPXDOCK_TABLES, dock_describe_options, BOLTZ_LABELS)
from .ec2 import Ec2Error
from .headless import HeadlessError
from .landscape import LandscapeError, backend_catalogue
from .emdb import EmdbError
from .rcsb import FetchError, fetch
from .structure import parse

RCSB_SEARCH = "https://search.rcsb.org/rcsbsearch/v2/query"
RCSB_ENTRY = "https://data.rcsb.org/rest/v1/core/entry/{id}"
HTTP_TIMEOUT = 30


class ToolError(Exception):
    """A refusal to show the model: a bad argument, a missing file, a structure
    with no atoms. The model reads it and tries something else, which is why
    the message says what was wrong rather than that something was."""


class NeedsApproval(Exception):
    """This tool costs money and nobody has said yes yet.

    Raised out of `run_tool` and caught by the loop, which parks the campaign
    and shows the request. Not an error: the normal path for a first GPU run.
    """

    def __init__(self, tool: str, arguments: dict, why: str):
        super().__init__(why)
        self.tool = tool
        self.arguments = arguments
        self.why = why


@dataclass
class ToolContext:
    """What a tool is allowed to touch.

    The server's Context (config, jobs, scans) plus the campaign, which owns
    the workspace and the record. Deliberately not the whole server: a tool
    cannot reach the router, and nothing here can register a route.
    """

    config: object
    jobs: object
    scans: object
    campaign: object
    approved: set = field(default_factory=set)
    note: Callable[[str, str], None] = lambda kind, text: None


# --------------------------------------------------------------------- registry


TOOLS: dict[str, dict] = {}


def tool(name: str, description: str, parameters: dict, cost: str = "none", free_when=None):
    """Register one tool. The schema here is what the model is handed.

    `free_when(context, arguments)` is for the tools whose cost depends on what
    they are asked to do: a design submitted to `mock` is local arithmetic and a
    design submitted to the GPU is money, and they are the same tool. Without
    this the dry run the agent is told to do first would stop for a click, which
    would teach everyone to click without reading.
    """

    def decorator(function):
        TOOLS[name] = {
            "name": name,
            "description": description,
            "parameters": parameters,
            "cost": cost,
            "free_when": free_when,
            "run": function,
        }
        return function

    return decorator


JOB_ID_NOTE = (
    "The job's id, exactly as `submit_design`, `fold_design` or `list_jobs` returned it. On the "
    "hosted site that is a long id -- 32 characters, like `305b87db358b46c186e58417452b512d` -- "
    "and never a small number: `1` is not a job there. A copy running on a computer numbers its "
    "jobs 1, 2, 3.")


def _job_param(description: str = "") -> dict:
    """The schema for a job id, which is a number in one deployment and a string in the other.

    It said `integer` everywhere, which is true of a copy on somebody's computer and false of
    the hosted site, where ids are 32-character strings. A model follows the schema it is
    given: Bob, handed two jobs with long ids, called `wait_for` with `job: 1`, and the answer
    was "no job 1".
    """
    return {"anyOf": [{"type": "integer"}, {"type": "string"}],
            "description": (description + ". " if description else "") + JOB_ID_NOTE}


def cost_of(context: ToolContext, name: str, arguments: dict) -> str:
    """What this particular call costs, as opposed to what the tool can cost."""
    entry = TOOLS.get(name)
    if entry is None:
        return "none"
    free = entry.get("free_when")
    if free is not None:
        try:
            if free(context, arguments if isinstance(arguments, dict) else {}):
                return "none"
        except Exception:
            # Deciding the cost must never be what fails. Erring towards "this
            # costs money" means the worst case is an approval nobody needed.
            return entry["cost"]
    return entry["cost"]


def schemas() -> list[dict]:
    """The tool list, in the Responses API's shape.

    `strict` is off deliberately. Strict schemas require every property to be
    required, which for tools with a dozen optional settings means spelling
    each one as nullable and makes the schema harder for the model to read than
    the tool is to use. Arguments are checked here instead -- which has to
    happen either way, because a schema cannot know that a file exists.
    """
    return [{
        "type": "function",
        "name": entry["name"],
        "description": entry["description"],
        "parameters": entry["parameters"],
        "strict": False,
    } for entry in TOOLS.values()]


def catalogue() -> list[dict]:
    """What the panel lists, so a person can see what the agent may do."""
    return [{"name": entry["name"], "cost": entry["cost"],
             "description": entry["description"].strip().splitlines()[0]}
            for entry in TOOLS.values()]


def run_tool(context: ToolContext, name: str, arguments: dict) -> dict:
    """Run one tool call, enforcing its cost first."""
    entry = TOOLS.get(name)
    if entry is None:
        raise ToolError(f"there is no tool called {name!r}. Available: {', '.join(TOOLS)}")

    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")

    # Before the gate, not after: a call that is going to be refused whatever
    # the answer should not cost the person a decision, and asking them to
    # approve GPU time for a job that cannot run reads as though it could.
    _refuse_before_asking(context, name, arguments)

    if cost_of(context, name, arguments) in ("gpu", "long"):
        if approval_key(name, arguments) not in context.approved:
            raise NeedsApproval(name, arguments, _why_approval(name, arguments, context))

    return entry["run"](context, arguments)


def _refuse_wrong_runner(context: ToolContext, name: str, runner: str,
                         arguments: dict) -> None:
    """Refuse a job the named runner has no model for.

    Free, certain, and above the approval gate for the same reason the mock
    refusal is: the user should not be asked to approve GPU spend on a job
    whose runner is going to reject it. `forge` is one hosted model, so it can
    design an ESM3 backbone and nothing else.
    """
    chosen = runner or (_fold_runner(context, arguments) if name == "fold_design"
                        else str(getattr(context.config, "runner", "") or ""))
    found = context.jobs.runner(chosen) if chosen else None
    if found is None:
        return
    engines = tuple(getattr(found, "engines", ()) or ())
    if name == "fold_design" and getattr(found, "does_sequence", False):
        _refuse_on_sequence_runner(chosen, arguments)
    elif name == "fold_design" and not getattr(found, "does_fold", True):
        raise ToolError(
            f"`{chosen}` cannot run the folding check: it is one model, not a "
            "machine with ProteinMPNN and ESMFold on it. An ESM3 design already "
            "carries the ptm and plddt ESM3 gave it -- report those as the model's "
            "confidence in its own answer, and say that is what they are. An "
            "RFdiffusion3 design carries a sequence and the model's own geometry "
            "checks, and neither says the sequence folds. For an independent "
            "second opinion, this stage needs a runner with a GPU.")
    if name in ("submit_design", "link_lobes") and engines:
        wanted = str(arguments.get("engine") or "rfdiffusion").strip().lower()
        if wanted not in engines:
            how = ("A linker is built with RFdiffusion, so name a runner that has it. "
                   if name == "link_lobes" else
                   f"Either submit this one with engine={engines[0]!r}, or name a runner "
                   "with a GPU. ")
            raise ToolError(
                f"`{chosen}` runs {' and '.join(engines)}, not {wanted}. {how}"
                f"Available here: {', '.join(sorted(context.jobs.runner_names()))}.")


def _refuse_on_sequence_runner(chosen: str, arguments: dict) -> None:
    """What the `ligandmpnn` runner cannot be asked: ProteinMPNN, or a fold.

    It is stage two's first half and none of the second. So a job that names
    ProteinMPNN is for a different runner, and a job that asks for a fold -- the
    complex prediction, a named folder, a site score -- would come back with the
    sequences and no fold, which is not what was asked for. Refused here, free and
    above the approval gate, with the way out in the sentence.
    """
    # Word for word what it always said when `chosen` is `ligandmpnn` and the job
    # names ProteinMPNN: the labels are a table rather than a `.title()` so that
    # the sentence the page raises stays identical to this one.
    labels = {"proteinmpnn": "ProteinMPNN", "ligandmpnn": "LigandMPNN",
              "dynamicmpnn": "DynamicMPNN"}
    named = str(arguments.get("sequencer") or "").strip().lower()
    if named in labels and named != chosen:
        raise ToolError(
            f"`{chosen}` designs with {labels.get(chosen, chosen)} and this job names "
            f"{labels[named]}. Leave `sequencer` out, or name a runner that has "
            f"{labels[named]}.")
    asked = [key for key in ("fold_with", "folder", "score_site", "score_residue",
                             "score_ligand") if arguments.get(key)
             and str(arguments.get(key)).strip().lower() not in ("binder", "auto")]
    if asked:
        raise ToolError(
            f"`{chosen}` chooses sequences and does not fold them, so it cannot do what "
            f"`{asked[0]}` asks for. Run `fold_design` without it for the sequences, then "
            "check the folds as a second job on a runner with a GPU.")


# Said in two places -- above the approval gate, so nobody is asked to pay for a
# job that cannot run, and in the body, so a caller that reaches it another way
# does not have the setting silently dropped. One constant, because a refusal
# that is worded twice is a refusal that will eventually disagree with itself.
# The invariant half of the refusal below; the measured numbers are put in
# front of it by the caller. Word for word the JS's `RIGID_STATES` in
# web/src/agent/tools.js, for the reason NO_SCORE_WITH_STATES is: one sentence,
# so two copies cannot drift into two different claims.
RIGID_STATES = (
    "A sequence cannot be designed to prefer a rigid-body placement; that is not a "
    "property a sequence has. Tying positions across this pair with all-positive weights "
    "therefore asks for a sequence compatible with two placements of one shape, and every "
    "sequence is -- the job would finish, report good numbers, and mean nothing. Two ways "
    "on. Sample the second conformation instead of building it, so the moving part's own "
    "geometry differs: `partial` diffusion from the first state. Or, if you do mean to "
    "design against this placement, give that state a NEGATIVE `weight` -- penalising a "
    "conformation is something a sequence can do, and a weighted job on this pair is "
    "allowed through for exactly that reason.")

# Said when the shared part is not merely similar but the same atoms. Separate
# because it is a different fact about the pair, and only sometimes true.
# Said when the two states are one conformation twice over. Its own sentence,
# because "they differ only by a rigid-body turn" is wrong about a pair that
# does not differ, and the way out of it is different.
RIGID_STATES_SAME = (
    "These two states are the same conformation: superposed, nothing in either moves as "
    "much as a quarter of an angstrom from the other. There is no second state here to "
    "design for or against, whatever the weights say. Sample one.")

RIGID_STATES_BUILT = (
    "The part that holds still is not merely similar between the two states, it is the "
    "same coordinates: sampling does not reproduce a backbone to that precision, so this "
    "second state was built out of the first by moving a part of it.")


def _weights_asked(arguments: dict) -> bool:
    """Whether this call asks for a weight that is not the default 1.

    Read off the arguments rather than the built spec, because it is consulted
    above the approval gate, before a spec exists.
    """
    for state in (arguments.get("states") or []):
        if isinstance(state, dict) and state.get("weight") is not None:
            try:
                if float(state["weight"]) != 1:
                    return True
            except (TypeError, ValueError):
                return True
    for group in (arguments.get("tie_groups") or []):
        if isinstance(group, dict):
            for value in (group.get("weights") or []):
                try:
                    if float(value) != 1:
                        return True
                except (TypeError, ValueError):
                    return True
    return False


NO_SCORE_WITH_STATES = (
    "a multi-state design cannot score a site while it runs: the states are tied into "
    "one file, so the site would be in it several times over in several conformations "
    "at once. Design the sequence first, then `score_site` the design you keep -- that "
    "scores one conformation, which is the question.")


# Word for word the worker's `NO_LIGANDMPNN_WEIGHTS` in colab_worker.py and the
# JS's in web/src/agent/tools.js, for the same reason as NO_SCORE_WITH_STATES:
# one sentence, so three copies cannot drift into three different claims.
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

# DynamicMPNN's refusals are IMPORTED from the worker rather than written out
# again, which is a deliberate departure from the three sentences above. Two
# copies (Python and the page) can be compared by `check_agent.mjs`; three can
# drift in a direction neither check looks at, which is how `NO_LIGANDMPNN_WEIGHTS`
# came to live in three files. The page's copy is still a copy, because the page
# cannot import Python.
from .colab_worker import (                                          # noqa: E402
    DYNAMICMPNN_MAX_STATES, DYNAMICMPNN_MIN_STATES, NO_DYNAMICMPNN_HOLD,
    NO_DYNAMICMPNN_ONE_STATE, NO_DYNAMICMPNN_SCORE, NO_DYNAMICMPNN_WEIGHTS,
    TOO_MANY_DYNAMICMPNN_STATES,
)


def _refuse_before_asking(context: ToolContext, name: str, arguments: dict) -> None:
    """The refusals that are certain and free, hoisted above the approval gate.

    Only the ones that depend on nothing but the arguments and the campaign's
    own goal. Anything needing the spec built, or a runner consulted, stays
    where it is -- this is for the cases where the answer is already known.
    """
    # Certain, and free: there is no second fleet on a copy somebody runs
    # themselves, so this refuses whatever the arguments are and whatever the
    # answer to an approval prompt would have been.
    if name == "cpu_start":
        raise ToolError(NO_CPU_MACHINE_HERE)
    if name == "predict_structure":
        _refuse_predict(context, _predict_runner(context, arguments))
        _refuse_placeholder_input(context, str(arguments.get("file") or ""))
        _refuse_mutate_before_asking(context, arguments)
        return
    if name == "dock_structures":
        _refuse_dock(context, arguments)
        return
    if name == "link_lobes":
        _refuse_link_before_asking(context, arguments)
        return
    if name == "fastdesign":
        # Certain and free: PyRosetta is installed or it is not, the positions are in
        # the file or they are not, and the estimate is arithmetic that needs none of
        # it. Nobody is asked to accept a quarter of an hour of their own laptop for a
        # run that was going to be refused.
        _refuse_fastdesign_before_asking(context, arguments)
        return
    if name in ASSAY_TOOLS:
        # Certain and free: the repository is there or it is not, the file exists or
        # it does not, and the estimate is arithmetic. Nobody is asked to accept a
        # twenty-minute run that could never have started.
        _refuse_assay_before_asking(context, name, arguments)
        return
    if name not in ("submit_design", "fold_design", "score_site"):
        return
    # First, because it depends on nothing at all -- not the runner, not the
    # files, not the campaign. Everything below asks something of the
    # deployment, and this is already known to be impossible.
    if name == "fold_design" and arguments.get("states") and (
            arguments.get("score_site") or arguments.get("score_residue")
            or arguments.get("score_ligand")):
        raise ToolError(NO_SCORE_WITH_STATES)
    # Also certain and free: whether the named sequencer can weight a state
    # depends on nothing but the arguments. Hoisted so nobody is asked to
    # approve a GPU job whose whole point the runner cannot honour.
    if name == "fold_design" and _weights_asked(arguments) and \
            str(arguments.get("sequencer") or "").strip().lower() == "ligandmpnn":
        raise ToolError(NO_LIGANDMPNN_WEIGHTS)
    # The same, for the designer that takes no weight either, plus the two other
    # things about a DynamicMPNN job that the arguments alone settle: how many
    # conformations there are, and whether any residue is held. All free, all
    # above the approval gate.
    if name == "fold_design" and \
            str(arguments.get("sequencer") or "").strip().lower() == "dynamicmpnn":
        if _weights_asked(arguments):
            raise ToolError(NO_DYNAMICMPNN_WEIGHTS)
        if arguments.get("hold"):
            raise ToolError(NO_DYNAMICMPNN_HOLD)
        given = arguments.get("states")
        count = len(given) if isinstance(given, list) else 0
        if count < DYNAMICMPNN_MIN_STATES:
            raise ToolError(NO_DYNAMICMPNN_ONE_STATE)
        if count > DYNAMICMPNN_MAX_STATES:
            raise ToolError(TOO_MANY_DYNAMICMPNN_STATES.format(n=count))
    runner = str(arguments.get("runner") or "").strip()
    if name == "score_site":
        # Its own refusal, because the way out of it is different: PLACER runs
        # without a GPU, so "install it" is an answer where for the design
        # models it is not.
        _refuse_mock_score(context, _score_runner(context, arguments))
        _refuse_placeholder_input(context, str(arguments.get("file") or ""))
        return
    if runner:
        _refuse_mock(context, runner,
                     "designing a backbone" if name == "submit_design"
                     else "choosing a sequence")
    _refuse_wrong_runner(context, name, runner, arguments)
    if name == "fold_design":
        _refuse_placeholder_input(context, str(arguments.get("file") or ""))
        for state in (arguments.get("states") or []):
            if isinstance(state, dict):
                _refuse_placeholder_input(context, str(state.get("file") or ""))


def _refuse_link_before_asking(context: ToolContext, arguments: dict) -> None:
    """What `link_lobes` is refused for before anybody is asked to pay for it.

    The same three as a design job and for the same reasons -- a mock backbone is
    not a design, a placeholder lobe is geometry no model chose, and a runner
    that does not run RFdiffusion would reject it after the approval. A dry run
    runs nothing, so none of them apply.
    """
    if arguments.get("dry_run"):
        return
    runner = runner_for(context, arguments)
    _refuse_mock(context, runner, "designing a backbone")
    _refuse_wrong_runner(context, "link_lobes", str(arguments.get("runner") or "").strip(),
                         arguments)
    lobes = arguments.get("lobes")
    if isinstance(lobes, list):
        _refuse_placeholder_input(context, *[
            str(lobe.get("file") or "") for lobe in lobes if isinstance(lobe, dict)])


def approval_key(name: str, arguments: dict) -> str:
    """One approval covers one request, not the tool forever.

    Keyed on the arguments as well as the name, so saying yes to a four-design
    run on 7CGO is not a standing yes to every future design run. A campaign
    set to auto-approve pre-seeds this set; see agent.py.
    """
    return name + ":" + json.dumps(arguments, sort_keys=True, default=str)


def _why_approval(name: str, arguments: dict, context: ToolContext | None = None) -> str:
    if name in ASSAY_TOOLS and context is not None:
        return _assay_request_text(context, name, arguments)
    if name == "fastdesign" and context is not None:
        return _fastdesign_request_text(context, arguments)
    if name == "gpu_start":
        return "Starting the GPU instance costs money for as long as it runs."
    if name == "cpu_start":
        return ("Starting a machine with no GPU costs money for as long as it runs "
                "-- less per hour than a card, and more per site scored, because it "
                "is far slower at it.")
    if name == "score_site":
        # Counted in samples, not designs: that is the work, and it is what the
        # person is being asked to pay for.
        samples = int(arguments.get("samples") or PLACER_SAMPLES)
        runner = str(arguments.get("runner") or "the configured runner")
        return (f"This runs PLACER on {runner}: {samples} models of the site, "
                "billed per second of GPU time. (On a deployment with PLACER "
                "installed locally this is free and does not ask.)")
    if name == "predict_structure" and _asked_mutation(arguments):
        return _pair_approval(arguments)
    if name == "predict_structure":
        samples = int(arguments.get("samples") or 1)
        which = BOLTZ_LABELS.get(str(arguments.get("predictor") or "").strip().lower(), "Boltz-1")
        return (f"This predicts a complex with {which} on "
                f"{arguments.get('runner') or 'the configured runner'}: {samples} "
                f"structure{'s' if samples != 1 else ''}, billed per second of GPU time."
                + (" Boltz-2 has not run on hardware here yet." if which == "Boltz-2" else ""))
    if name == "dock_structures":
        return (f"This docks {arguments.get('architecture') or 'those parts'} with RPXDock on "
                f"{arguments.get('runner') or 'the configured runner'}: a minute or two of a "
                "machine, billed by the second. (Where RPXDock is installed on this machine it "
                "is free and does not ask.)")
    count = int(arguments.get("num_designs") or arguments.get("numDesigns") or 1)
    runner = str(arguments.get("runner") or "the configured runner")
    what = "fold" if name == "fold_design" else "design"
    return (f"This runs the model on {runner}: {count} {what}"
            f"{'s' if count != 1 else ''}, billed per second of GPU time.")


def runner_for(context: ToolContext, arguments: dict) -> str:
    """Which runner a design job would go to, before building its spec.

    The same precedence `_spec_for` uses, in one place, because the approval
    gate has to agree with what actually runs -- a gate that read the runner
    differently would ask about one job and start another.
    """
    asked = str(arguments.get("runner") or "").strip()
    if asked:
        return asked
    return str(getattr(context.config, "runner", "") or "mock")


# Runners that spend nobody's money: the stand-in, and RFdiffusion3 and
# LigandMPNN on this machine's own hardware. The approval gate is about cost,
# and a design that costs electricity is not one to stop and ask about.
FREE_RUNNERS = ("mock", "rfd3", "ligandmpnn")


def _fold_runner(context: ToolContext, arguments: dict) -> str:
    """Which runner stage two goes to, when nobody says.

    The job it continues decides, as it always has -- unless that runner cannot
    do this stage. A design drawn by `rfd3` or `forge` was drawn by one model,
    and sending its sequence job back to it would be a refusal for a thing the
    deployment may well be able to do on another.
    """
    asked = str(arguments.get("runner") or "").strip()
    if asked:
        return asked
    job = None
    if arguments.get("job") is not None:
        try:
            job = context.jobs.get(_as_int(arguments.get("job")))
        except (ToolError, TypeError, ValueError):
            job = None
    first = str((job.spec.get("model") if job is not None else "")
                or getattr(context.config, "runner", "") or "mock")
    can = lambda name: (context.jobs.runner(name) is not None
                        and getattr(context.jobs.runner(name), "does_fold", True))
    # The local sequence designer, for a ligand design that nothing here can fold.
    # It is not a stand-in for the folding stage and is never preferred to a
    # runner that has all of it; it is what is left when nothing does, and what a
    # campaign asking for a real protein gets instead of the mock.
    sequencer = str(arguments.get("sequencer") or "auto").strip().lower()
    # Named, never fallen back to. The `dynamicmpnn` runner takes only a job with
    # two conformations in it, so it is no use as "what is left when nothing can
    # fold" -- it would refuse most of what reached it. A job that asks for it
    # by name is a different matter.
    if sequencer == "dynamicmpnn" and getattr(
            context.jobs.runner("dynamicmpnn"), "does_sequence", False):
        return "dynamicmpnn"
    local = (sequencer not in ("proteinmpnn", "dynamicmpnn")
             and getattr(context.jobs.runner("ligandmpnn"), "does_sequence", False))
    if can(first) and not (first == "mock" and local
                           and not dry_run_asked(_goal_of(context))):
        return first
    found = next((name for name in REAL_RUNNERS if can(name)), "")
    if found:
        return found
    return "ligandmpnn" if local else first


def _free_design(context: ToolContext, arguments: dict) -> bool:
    return runner_for(context, arguments) in FREE_RUNNERS


def _free_fold(context: ToolContext, arguments: dict) -> bool:
    """A fold inherits the runner of the job it continues, when none is named."""
    asked = str(arguments.get("runner") or "").strip()
    if asked:
        return asked in ("mock", "ligandmpnn")
    if arguments.get("job") is None:
        # Folding a workspace file continues nothing, so the server's own
        # default runner is what it would go to.
        return (str(context.config.runner or "") == "mock"
                or _fold_runner(context, arguments) == "ligandmpnn")
    job = context.jobs.get(_as_int(arguments.get("job")))
    if job is None:
        return False
    return (str(job.spec.get("model") or "") == "mock"
            or _fold_runner(context, arguments) == "ligandmpnn")


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


# ------------------------------------------------------------------- research


@tool(
    "search_pdb",
    """Search the Protein Data Bank by words, and get back entry ids with their
titles, resolution and method. Use this to find real structures to work from --
a motor, a known binder, a scaffold -- before opening any of them.""",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string",
                      "description": "Free text, as you would type into the RCSB search box, "
                                     "e.g. 'bacterial flagellar motor MotA MotB'"},
            "limit": {"type": "integer", "description": "How many entries, 1-10 (default 5)"},
        },
        "required": ["query"],
    },
)
def search_pdb(context: ToolContext, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("say what to search for")
    limit = max(1, min(int(args.get("limit") or 5), 10))

    payload = {
        "query": {"type": "terminal", "service": "full_text",
                  "parameters": {"value": query}},
        "return_type": "entry",
        "request_options": {"paginate": {"start": 0, "rows": limit},
                            "results_verbosity": "minimal"},
    }
    found = _post_json(RCSB_SEARCH, payload)
    ids = [str(row.get("identifier")) for row in (found.get("result_set") or [])
           if row.get("identifier")]

    entries = []
    for pdb_id in ids[:limit]:
        meta = _get_json(RCSB_ENTRY.format(id=pdb_id), quiet=True) or {}
        info = meta.get("rcsb_entry_info") or {}
        entries.append({
            "pdb_id": pdb_id,
            "title": ((meta.get("struct") or {}).get("title") or "").strip(),
            "method": ", ".join(
                str(e.get("method", "")) for e in (meta.get("exptl") or [])) or "",
            "resolution": (info.get("resolution_combined") or [None])[0],
            "polymer_entities": info.get("polymer_entity_count"),
            "chains": info.get("deposited_polymer_entity_instance_count"),
            "residues": info.get("deposited_modeled_polymer_monomer_count"),
        })
    result = {"query": query, "total": found.get("total_count", len(entries)),
              "entries": entries,
              "source": "RCSB PDB search API (search.rcsb.org)"}
    if not entries:
        # Said plainly, because the alternative is the model deciding the
        # search is broken and giving up on a line of work that only needed
        # rewording.
        result["note"] = (f'nothing in the PDB matches "{query}". The search worked '
                          "-- that is the answer. Try fewer words, or the protein's "
                          "name rather than a description of what it does.")
    return result


# -------------------------------------------------------------- the structures


# --------------------------------------------------- the library's limits

# What a listing shows, and the most it will. Past this the list is a wall the
# model skims, and the narrowing arguments are the better tool.
LIBRARY_SHOWN = 60
LIBRARY_MAX = 200
CAMPAIGNS_SHOWN = 25
CAMPAIGNS_MAX = 100
# Results before working files; anything else after both.
LIBRARY_ORDER = {"result": 0, "working file": 1}
# An earlier campaign's last words and notes, bounded like the current one's.
LAST_WORDS_CHARS = 4000
NOTE_SHOWN_CHARS = 400


@tool(
    "open_structure",
    """Load a structure into the campaign workspace and describe what is in it:
chains, how long each one is, its sequence, helix and sheet content, ligands.
Give a PDB id (fetched from the RCSB and cached), a design that a job
produced, or the name of a file: one already in the workspace, or one an
earlier campaign made (`list_library` and `list_campaigns` find them).

A file taken from an earlier campaign comes back with `from`: whose it was,
what kind of file, the note its author left on it and the job that made it.
Read that before building on it -- a result can be published as a diagnostic, an
unsequenced backbone or a failed attempt, and the note says which. Two earlier
campaigns can each have a file of the same name; `campaign` says whose you mean.
Everything else that takes a `file` takes the name this returns.""",
    {
        "type": "object",
        "properties": {
            "pdb_id": {"type": "string", "description": "A PDB id, e.g. 7CGO"},
            "file": {"type": "string",
                     "description": "A file in the workspace, or the name of one an "
                                    "earlier campaign made"},
            "campaign": {"type": "string",
                         "description": "With `file`: the earlier campaign to take it "
                                        "from -- its id (or the start of it), or a few "
                                        "words of its title. Use it when the name alone "
                                        "could be two files, or to be sure whose it is"},
            "job": _job_param("Open a result of this design job"),
            "design": {"type": "integer",
                       "description": "Which design of that job, 0-based (default 0)"},
        },
    },
)
def open_structure(context: ToolContext, args: dict) -> dict:
    name, text, origin = _load(context, args)
    path = context.campaign.write_file(name, text)
    summary = headless.summary(text, name=path.name)
    out = {"file": path.name, "bytes": len(text), **summary}
    if origin:
        out["from"] = origin
    return out


@tool(
    "list_library",
    """Every structure you can open by name without being handed it: what this
campaign already has, the results and working files of earlier campaigns on
this server, and the sample and cache directories. Results come first, newest
first, each with the note its author left on it and the job that made it.
Read it before asking anyone to find a file for you -- if the person says "the
ring from last time" or the scene names a structure, it is almost certainly in
here. `campaign` lists one earlier campaign's files only; `query` keeps the
ones whose name, note or campaign matches every word.""",
    {
        "type": "object",
        "properties": {
            "campaign": {"type": "string",
                         "description": "Only this earlier campaign's files: its id (or "
                                        "the start of it), or a few words of its title"},
            "query": {"type": "string",
                      "description": "Only files whose name, note or campaign title "
                                     "contains every one of these words"},
            "limit": {"type": "integer",
                      "description": f"How many to list, up to {LIBRARY_MAX} "
                                     f"(default {LIBRARY_SHOWN})"},
        },
    },
)
def list_library(context: ToolContext, args: dict) -> dict:
    mine = sorted(entry["name"] for entry in context.campaign.list_files())
    only = _resolve_campaign(context, args.get("campaign"))
    query = str(args.get("query") or "").strip()
    limit = _limit(args.get("limit"), LIBRARY_SHOWN, LIBRARY_MAX)

    entries = [] if only and only.get("self") else [
        entry for entry in _library(context)
        if (not only or entry["campaign"] == only["id"])
        and _mentions(query, entry["name"], entry["note"], entry["where"])]
    # A published result is the thing somebody stood behind, so it leads: a
    # campaign that left sixty working files must not push another campaign's
    # one real design off the end of the list. Stable, so newest stays first.
    entries.sort(key=lambda entry: LIBRARY_ORDER.get(entry["source"], 2))
    shelf = [_library_row(entry) for entry in entries[:limit]]
    out = {"workspace": mine, "library": shelf, "total": len(entries),
           "how": "open_structure with file set to any of these names copies it "
                  "into this campaign's workspace; the extension is optional. Add "
                  "campaign when the same name is in more than one"}
    if len(entries) > len(shelf):
        out["more"] = (f"{len(entries) - len(shelf)} more not shown; narrow it with "
                       "campaign or query, or raise limit")
    if only and only.get("self"):
        out["note"] = "that is this campaign: its own files are the workspace above"
    return out


@tool(
    "list_campaigns",
    """The earlier campaigns on this server: what each was asked, how it ended,
when, and what it left behind (its results, its jobs, how many notes it wrote).
Newest first. Use it when the person refers to earlier work -- "the previous
run", "what we did yesterday", "the rotor from the EMD-25575 attempt", "job 7" --
and you need to find which campaign they mean. Then `read_record` with
`campaign` reads what it concluded and why, `list_library` with `campaign`
lists its files, and `open_structure` with `file` and `campaign` brings one in.
`query` keeps the campaigns whose title, goal, notes or result names contain
every one of its words.""",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string",
                      "description": "Only campaigns that mention every one of these words"},
            "limit": {"type": "integer",
                      "description": f"How many to list, up to {CAMPAIGNS_MAX} "
                                     f"(default {CAMPAIGNS_SHOWN})"},
        },
    },
)
def list_campaigns(context: ToolContext, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    limit = _limit(args.get("limit"), CAMPAIGNS_SHOWN, CAMPAIGNS_MAX)
    rows = [_campaign_row(entry) for entry in _earlier(context)
            if not query or _mentions(query, *_campaign_text(entry))]
    out = {"campaigns": rows[:limit], "total": len(rows),
           "this_campaign": context.campaign.state.get("id"),
           "how": "read_record with campaign set to an id reads what it concluded; "
                  "list_library with campaign lists its files; open_structure with "
                  "file and campaign opens one"}
    if len(rows) > limit:
        out["more"] = f"{len(rows) - limit} more not shown; narrow it with query"
    if not rows:
        out["note"] = ("no earlier campaign matches that" if query
                       else "this server has no earlier campaigns")
    return out


@tool(
    "current_scene",
    """What the person is looking at in the 3D viewer right now: which
structures are loaded, what is selected, and which file in your workspace each
one is.

Call this whenever the question is about "this", "the one on screen", "what I
am looking at", or the structure in front of them -- and before answering that
you do not have it. Your workspace is a copy, not the viewer: it holds what was
handed over and what you opened yourself, and the person can load something new
at any moment without telling you. `list_library` lists YOUR files; this lists
THEIRS.

Each structure comes back with `file`, which is the workspace name to pass to
the other tools, or null when that one was never handed over -- in which case
say so and ask them to tick "hand over what is loaded", rather than guessing
from the name. `as_of` is when the viewer last said; it refreshes on every
change, so a value seconds old is normal and a very old one means the viewer
is not sharing.""",
    {"type": "object", "properties": {}},
)
def current_scene(context: ToolContext, args: dict) -> dict:
    held = context.campaign.state.get("scene") or {}
    scene = held.get("scene") or {}
    if not held:
        shared = context.campaign.state.get("watch_scene")
        return {"structures": [], "maps": [], "selection": [],
                "why": ("the viewer has not said what is on screen. The campaign "
                        "was started without it" if not shared else
                        "nothing is loaded in the viewer, or the page is not open"),
                "how": "ask the person to load a structure, or open one yourself "
                       "with open_structure -- do not claim they have nothing open"}

    mine = {entry["name"].lower() for entry in context.campaign.list_files()}

    def workspace_file(name: str) -> str | None:
        """The workspace copy of an on-screen structure, by the scene's name."""
        stem = str(name or "").strip()
        for candidate in (stem, f"{stem}.pdb", f"{stem}.cif",
                          re.sub(r"[^A-Za-z0-9._-]", "_", stem),
                          f"{re.sub(r'[^A-Za-z0-9._-]', '_', stem)}.pdb"):
            if candidate.lower() in mine:
                return next(entry["name"] for entry in context.campaign.list_files()
                            if entry["name"].lower() == candidate.lower())
        return None

    structures = []
    for item in scene.get("structures") or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or ""
        # Chains compactly: the scene carries a full sequence per chain, which
        # is the single biggest thing in it and almost never what the question
        # is about. `open_structure` on the file gives the sequences.
        chains = [{"id": chain.get("id"), "kind": chain.get("kind"),
                   "residues": chain.get("residues")}
                  for chain in (item.get("chains") or []) if isinstance(chain, dict)]
        structures.append({
            "name": name,
            "file": workspace_file(name),
            "title": item.get("title") or "",
            "chains": chains,
            "residues": item.get("residues"),
            "atoms": item.get("atoms"),
            "shown_as": item.get("representation"),
            "visible": item.get("visible", True),
        })
    return {
        "structures": structures,
        "maps": [{"name": m.get("name"), "title": m.get("title") or "",
                  "open_with": m.get("open_with")}
                 for m in (scene.get("maps") or []) if isinstance(m, dict)],
        "selection": scene.get("selection") or [],
        "as_of": held.get("at"),
        "note": ("`file` is the workspace copy; a null one is on their screen but "
                 "not in your workspace yet"),
    }


@tool(
    "open_map",
    """Open a cryo-EM density map and say what is in it -- including, from the
volume inside its contour, roughly how many residues it holds.

Give an EMDB id (`EMD-25575`, fetched from the EBI and cached) or the name of a
map already in the workspace. A map is not a molecule: it has no chains, no
sequence and nothing to select, so none of the structure tools take one. What
it has is a SIZE, and that is the thing worth having when you are about to
decide how long a chain to diffuse -- a deposited map of the kind of assembly
you are designing tells you what the real one weighs, instead of guessing.

`level` sets the contour, defaulting to the depositors' own recommended level.
`structure` names a workspace file to test against the density: it reports the
fraction of its atoms sitting on density above the contour. That only means
something when the two are in one frame, which is true for a model fitted to
this map and false for a design built elsewhere.""",
    {
        "type": "object",
        "properties": {
            "emdb_id": {"type": "string", "description": "An EMDB id, e.g. EMD-25575"},
            "file": {"type": "string", "description": "A map already in the workspace"},
            "level": {"type": "number",
                      "description": "Contour level in map units (default: the "
                                     "depositors' recommended level)"},
            "structure": {"type": "string",
                          "description": "A workspace structure to test against the map"},
        },
    },
)
def open_map(context: ToolContext, args: dict) -> dict:
    asked = str(args.get("emdb_id") or "").strip()
    name = str(args.get("file") or "").strip()
    if not asked and not name:
        raise ToolError("give an emdb_id to fetch, or the file of a map already here")

    meta: dict = {}
    if asked:
        try:
            data, filename = emdb.fetch_map(asked, Path(context.config.cache_dir))
            meta = emdb.fetch_meta(asked, Path(context.config.cache_dir))
        except EmdbError as error:
            raise ToolError(str(error)) from error
        name = _name(filename)
        context.campaign.write_binary(name, data)
    else:
        name = _name(name)
        if not context.campaign.file_path(name).is_file():
            raise ToolError(f"there is no map {name!r} in the workspace")

    request: dict = {"path": str(context.campaign.file_path(name)), "name": name}
    if args.get("level") is not None:
        request["level"] = float(args["level"])
    elif meta.get("contour") is not None:
        request["recommended"] = float(meta["contour"])
    if str(args.get("structure") or "").strip():
        source = _name(args["structure"])
        request["structure"] = {"text": _text(context, source), "name": source}

    try:
        found = headless.call("density", **request)
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    reply = {"file": name, **found}
    for key in ("title", "resolution", "fitted"):
        if meta.get(key):
            reply[key] = meta[key]
    return reply


@tool(
    "inspect_site",
    """Resolve a site on a structure and say what is there. The site is either a
selection expression in the viewer's own language -- `chain A and resi 59-62`,
`byres (within 4.5 of resn HEM)`, `protein and not water` -- or a list of
residue labels like ["A59","A60"]. Use it to check a site is what you think
before spending a design run on it. For up to two dozen residues it also lists
the atoms each one has, ligands included -- which is what RFdiffusion3's
conditions are written in.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A workspace file from open_structure"},
            "site": {"description": "A selection expression, or a list of residue labels",
                     "anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
        },
        "required": ["file", "site"],
    },
)
def inspect_site(context: ToolContext, args: dict) -> dict:
    text = _text(context, args.get("file"))
    found = headless.select(text, args.get("site"), name=_name(args.get("file")))
    return found


@tool(
    "measure_structure",
    """Centre of mass, radius of gyration, extent, composition and chain
contacts for a structure in the workspace. Numbers, not pictures: use this to
check a design is the size and shape you asked for, and that it actually
touches the target.

**Is it two lobes?** Name a `split` and the reply gains `architecture`: whether
that part and the rest are two separate lobes or one body with a line drawn
through it. Two compact lobes of a hinge have their centres further apart than
the lobes are wide; a single bundle cut in half has them much closer, and it
will still report a latch, an interface and a soft mode, because every tool that
takes a selection takes the one it is given. This is the gate before any of
them -- one free call on one backbone, no second state needed. It returns
`separation` (centre to centre, angstroms), the two radii of gyration
(`held_radius` is the `split` part, `moving_radius` the other), `separate`, and
`reads_as` in words. `split` is chain ids, a selection like `resi 1-74`, or
residue labels. The other lobe is everything else that is polymer; if the
design has a linker, name the second lobe in `against` and the linker is left
out of both, because linker residues drag the centre of whichever lobe they are
counted in. Polymer only, so a ligand does not move a centre.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "split": {"description": "One lobe: chain ids, a selection expression like "
                                     "`resi 1-74`, or residue labels. Adds `architecture`.",
                      "anyOf": [{"type": "string"},
                                {"type": "array", "items": {"type": "string"}}]},
            "against": {"description": "The other lobe, when it is not simply everything "
                                       "else -- a design with a linker between two lobes "
                                       "should name both, so the linker belongs to neither. "
                                       "Needs `split`.",
                        "anyOf": [{"type": "string"},
                                  {"type": "array", "items": {"type": "string"}}]},
        },
        "required": ["file"],
    },
)
def measure_structure(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    parsed = parse(text, name=name)
    if not parsed.coords:
        raise ToolError(f"{name} has no atoms in it")
    reply = analyse_structure(parsed)
    asked = [value for value in (args.get("split"), args.get("against"))
             if value not in (None, "")]
    if asked:
        # The same function the browser agent runs, so the answer and the
        # refusals are one set of words, not a copy of them.
        try:
            reply["architecture"] = headless.architecture(
                text, split=args.get("split"), against=args.get("against"), name=name)
        except HeadlessError as error:
            raise ToolError(str(error)) from error
    return reply


@tool(
    "crop_structure",
    """Write a trimmed copy of a structure around a site: every polymer residue
with an atom within `radius`, as its own file. This is what gets sent to a
model as the target, and it is worth doing on its own when an assembly is too
big to design against whole -- a 300,000-atom motor cropped to the interface
you care about.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "site": {"anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "radius": {"type": "number", "description": "Angstroms, default 12"},
            "name": {"type": "string", "description": "What to call the new file"},
            "include_ligands": {"type": "boolean"},
        },
        "required": ["file", "site"],
    },
)
def crop_structure(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    text = _text(context, source)
    cropped = headless.call(
        "crop",
        structure={"text": text, "name": source},
        site=args.get("site"),
        radius=float(args.get("radius") or 12),
        includeLigands=bool(args.get("include_ligands")),
    )
    out = _name(args.get("name") or f"{source.rsplit('.', 1)[0]}-crop.pdb")
    path = context.campaign.write_file(out, _carry(context, cropped["pdb"], source))
    return {"file": path.name, "atoms": cropped["atoms"], "residues": cropped["residues"],
            "spans": cropped["spans"], "site": cropped["site"]}


def _stripped_name(source: str, ligands: list) -> str:
    """`calmodulin-no-ca.pdb`: what was taken out, where it can be read.

    The same rule as `strippedName` in tools.js, because a name that differs
    between the two agents is a file the other one cannot be told about.
    """
    said = [re.sub(r"[^A-Za-z0-9]+", "", name).lower() for name in ligands]
    said = [name for name in said if name][:3]
    stem = source.rsplit(".", 1)[0]
    return f"{stem}-no-{'-'.join(said) or 'ligand'}.pdb"


@tool(
    "strip_ligand",
    """Write a copy of a structure with the ligands you name taken out, and nothing else
changed: `CA` removes every calcium, `A-149` or `A-CA-149` removes that one. This is how to
make the ion-free half of a holo/apo pair. Every line of the polymer comes back exactly as
it was -- alternate conformers, occupancies and B-factors included -- and the copy is read
back and compared with its source, so a copy whose polymer differs by one atom is refused
instead of written. The reply says what was removed and where it was, and what is still in
the file. Polymer residues, and anything you did not name, are never touched.

`crop_structure` with `include_ligands: false` is not a substitute: it rewrites the file
from the parsed structure and drops alternate conformers (cropping all of 1CLL lost three
polymer atoms), so a pair made that way differs by more than the ion. PDB files only.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A PDB file in the workspace"},
            "ligand": {"description": "What to remove: `CA`, `HEM`, `HOH` (every residue of "
                                      "that name), or one residue as `A-149` or `A-CA-149`.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "name": {"type": "string",
                     "description": "What to call the copy (default `<file>-no-<ligand>.pdb`)"},
        },
        "required": ["file", "ligand"],
    },
)
def strip_ligand(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    ligands = _as_names(args.get("ligand"))
    if not ligands:
        raise ToolError("say which ligand to remove, by name -- `CA` -- or as `A-149`. "
                        "Nothing is removed that was not named.")
    out = _name(args.get("name") or _stripped_name(source, ligands))
    if out == source:
        raise ToolError(f"`{out}` is the file this copy is made from, and a copy that "
                        "replaced its source would leave no holo to compare it with. "
                        "Give it another name.")
    try:
        done = headless.call("strip", structure={"text": _text(context, source), "name": source},
                             ligand=ligands)
    except HeadlessError as error:
        raise ToolError(str(error)) from error
    path = context.campaign.write_file(out, _carry(context, done.pop("pdb"), source))
    return {"file": path.name, "from": source, **done}


# ---------------------------------------------------------------- point mutation
#
# Three things here, and the wording keeps them apart. `mutate_residue` is a MODEL: a side
# chain placed on a backbone that does not move, in milliseconds, free. `predict_structure`
# with `mutate` is a PREDICTION: the mutant and its wild type, two jobs made the same way.
# `compare_mutant` is the SHIFT between those two, set against how far two wild-type samples
# differ from each other. None of them is a stability change, an affinity or an effect on
# function, and "nothing moved" is what most single substitutions give.
#
# The page's agent has the same three in web/src/agent/tools.js. The sentences below are word
# for word the same there, and `tools/check_agent.mjs` sends one request through both and
# compares what comes back.

MUTATE_READING = (
    "`clash_count` and `worst_overlap` are overlaps between heavy atoms in a rigid model: no "
    "clash means the side chain fits where this backbone is, not that the protein is stable or "
    "that the change does nothing. `contacts` count neighbours, not energy. Only a prediction "
    "(`predict_structure` with `mutate`, then `compare_mutant`) lets the backbone move, and "
    "that is a shift, not a stability change.")

MUTATE_NO_FIT = (
    "no alternative places without a clash in this model. Say so, and do not spend a "
    "prediction on this position unless the person asked: a clash in a rigid model can vanish "
    "when the backbone moves, which makes it their call and not yours.")

COMPARE_READING = (
    "Read `verdict` with `limits`. A predicted shift is not a change in stability, an affinity "
    "or an effect on function. Boltz-1 moves little for one substitution, so no shift is "
    "expected and is NOT evidence of no effect. With one wild-type sample there is no noise "
    "floor (`noise` is null) and a shift cannot be told from sampling. A shift beyond noise is "
    "something to check (another seed, `score_site` on the site), not a finding. The 1.0 A core "
    "cutoff and the 0.5 A noise minimum are conventions, not measurements.")

SHIFT_MOVED_SHOWN = 8
MUTANT_SAMPLES = 2


def _mutate_refusal(error) -> ToolError:
    """A refusal out of the swap module, with its code: the page says the same words."""
    code = getattr(error, "code", "")
    return ToolError(f"{error} [{code}]" if code else str(error))


def _mutable_structure(context: ToolContext, source: str):
    """The structure of a workspace file, as the swap module reads it."""
    try:
        return mutate_module.read_structure(_text(context, source), source)
    except mutate_module.MutateError as error:
        raise _mutate_refusal(error) from error
    except ValueError as error:
        raise ToolError(str(error)) from error


def _scan_index(structure, asked) -> int:
    """Which residue `scan` means: `A-45`, `A:45`, or `45` where there is one protein chain."""
    text = str(asked).strip()
    found = re.fullmatch(r"(?:([A-Za-z0-9]+)[-:])?(-?\d+)([A-Za-z]?)", text)
    if not found:
        raise ToolError(f"cannot read '{text}' as a residue to scan: write it as "
                        "<chain>-<number>, for example A-45 [unreadable]")
    chain, number, insertion = found.group(1), int(found.group(2)), found.group(3).upper()
    if chain is None:
        chains = mutate_module.protein_chain_ids(structure)
        if len(chains) != 1:
            raise ToolError(f"'{text}' gives no chain and this structure has "
                            + (f"more than one protein chain ({', '.join(chains)})" if chains
                               else "no protein chain")
                            + f": name the chain, for example {(chains or ['A'])[0]}-{number}"
                            " [ambiguous_chain]")
        chain = chains[0]
    for probe in ("ALA", "GLY"):
        try:
            return mutate_module.parse_mutations_for(
                {f"{chain}-{number}{insertion}": probe}, structure)[0]["residueIndex"]
        except mutate_module.MutateError as error:
            if error.code != "same_residue":
                raise _mutate_refusal(error) from error
    raise ToolError(f"{chain}-{number}{insertion} cannot be scanned [refused]")


def _mutant_tag(results: list, chains: int) -> str:
    """`L18W`, or `A.L18W` where two protein chains could be mixed up; several joined by `_`."""
    return point_mutations.tag_of(results, chains)


def _mutant_name(source: str, results: list, chains: int) -> str:
    return f"{source.rsplit('.', 1)[0]}-{_mutant_tag(results, chains)}.pdb"


MUTATE_KEPT = ("label", "chain", "number", "insertion", "from", "to", "rotamer", "clash_count",
               "worst_overlap", "clashes", "contacts", "warnings", "flags")


@tool(
    "mutate_residue",
    """Swap a residue's side chain for another on the fixed backbone and say whether the new one fits, in milliseconds. Free, no GPU. `changes`: `{"A-45": "TRP"}`, `A:L45W` or a list (one of the 20; refused by name otherwise, the wild type too). Writes a copy `<file>-L45W.pdb` (or `name`) and answers per change: `clash_count`, `worst_overlap`, `clashes`, `contacts` lost and gained, `rotamer`, `warnings`, `flags`. `scan` (a residue, `A-45`) ranks the 19 alternatives by fit and writes NO file: do it before spending a prediction.
A MODEL, not a prediction: one side chain on a backbone that does not move, hydrogens dropped, nothing folded or relaxed; it says nothing about stability, binding or function. Do not spend a prediction on a substitution the scan says clashes unless the person asked; if none fits, say so and stop. PDB or mmCIF in, PDB out.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A structure in the workspace"},
            "changes": {"description": "What to change: `{\"A-45\": \"TRP\"}`, `\"A:L45W\"` or "
                                       "`\"A-45-TRP\"`, or a list of them",
                       "anyOf": [{"type": "object"}, {"type": "string"},
                                 {"type": "array", "items": {"anyOf": [{"type": "object"},
                                                                        {"type": "string"}]}}]},
            "scan": {"type": "string",
                     "description": "Instead: a residue, `A-45`, to rank the 19 alternatives at. "
                                    "Writes nothing."},
            "name": {"type": "string",
                     "description": "What to call the copy (default `<file>-L45W.pdb`)"},
        },
        "required": ["file"],
    },
)
def mutate_residue(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    asked = args.get("changes")
    has_changes = asked not in (None, "", [], {})
    scan = str(args.get("scan") or "").strip()
    if has_changes and scan:
        raise ToolError("give `changes` to make a swap or `scan` to rank the alternatives at one "
                        "residue, not both")
    if not has_changes and not scan:
        raise ToolError("say what to do: `changes` (for example {\"A-45\": \"TRP\"}) to swap "
                        "residues, or `scan` (for example A-45) to rank the alternatives at one")
    _refuse_placeholder_input(context, source)
    structure = _mutable_structure(context, source)
    if scan:
        index = _scan_index(structure, scan)
        try:
            report = mutate_module.scan_report(structure, index)
        except mutate_module.MutateError as error:
            raise _mutate_refusal(error) from error
        rows = report["alternatives"]
        fits = [row["to"] for row in rows if row["clash_count"] == 0]
        return {
            "scan": report["residue"], "from": source, "written": None, "alternatives": rows,
            "fits": fits,
            "verdict": (f"{len(fits)} of {len(rows)} alternatives place without a clash in this "
                        "model, best first; that is the order of a rigid model's fit, not a "
                        "prediction of anything" if fits else MUTATE_NO_FIT),
            "thresholds": report["thresholds"], "caveat": report["caveat"],
            "how_to_read": MUTATE_READING,
        }
    out = _name(args["name"]) if args.get("name") else ""
    try:
        text, results = mutate_module.mutate_pdb_text(_text(context, source), asked)
    except mutate_module.MutateError as error:
        raise _mutate_refusal(error) from error
    except ValueError as error:
        raise ToolError(str(error)) from error
    chains = len(mutate_module.protein_chain_ids(structure))
    out = out or _mutant_name(source, results, chains)
    if not out.lower().endswith(".pdb"):
        out += ".pdb"
    if out == source:
        raise ToolError(f"`{out}` is the file this copy is made from, and a copy that replaced "
                        "its source would leave no wild type to compare it with. Give it "
                        "another name.")
    path = context.campaign.write_file(out, _carry(context, text, source))
    return {
        "file": path.name, "from": source, "mutated": [
            f"{r['label']} {r['from']}->{r['to']}" for r in results],
        "changes": [{key: r.get(key) for key in MUTATE_KEPT} for r in results],
        "caveat": results[0]["caveat"], "how_to_read": MUTATE_READING,
        "next": (f"`predict_structure` with `file` `{source}` and `mutate` predicts this swap "
                 "beside its wild type: from the original file, not from this copy, because the "
                 "wild type is the file's own sequence. Scan first, so that a position that "
                 "clashes is not paid for."),
    }


@tool(
    "sequence_identity",
    """How much of one structure's sequence is the same as another's, position for position:
a design against its parent, or one design against another. Residues are paired by the number
the files give them, so it is exact for anything made from the other by sequence design or
partial diffusion, and it refuses -- rather than aligns -- two chains that are neither
numbered alike nor the same length. Free, and instant. The reply carries the identity, the
positions that differ, and what to make of it; chains are paired by id unless you name them.""",
    {
        "type": "object",
        "properties": {
            "file_a": {"type": "string", "description": "The parent, or the first design"},
            "file_b": {"type": "string", "description": "The design, or the second"},
            "chain_a": {"type": "string", "description": "Only this chain of the first; the "
                                                          "second's chain is the same unless "
                                                          "`chain_b` says otherwise"},
            "chain_b": {"type": "string"},
        },
        "required": ["file_a", "file_b"],
    },
)
def sequence_identity(context: ToolContext, args: dict) -> dict:
    one = _name(args.get("file_a"))
    two = _name(args.get("file_b"))
    try:
        return headless.call(
            "identity",
            a={"text": _text(context, one), "name": one},
            b={"text": _text(context, two), "name": two},
            chain_a=str(args.get("chain_a") or "").strip(),
            chain_b=str(args.get("chain_b") or "").strip())
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "make_backbone",
    """Write a plain helical bundle of a given length into the workspace, as a
starting backbone. Not a design -- real geometry, no biology -- but it is a
legitimate input for the protocols that take one: partial diffusion wants a
backbone to diversify, and motif scaffolding wants something to build around.
Say so in any report: this file's coordinates are placeholder geometry.""",
    {
        "type": "object",
        "properties": {
            "length": {"type": "integer", "description": "Residues, 8-600"},
            "seed": {"type": "integer"},
            "name": {"type": "string"},
        },
        "required": ["length"],
    },
)
def make_backbone(context: ToolContext, args: dict) -> dict:
    length = int(args.get("length") or 0)
    if length < 8 or length > 600:
        raise ToolError("length has to be between 8 and 600 residues")
    seed = int(args.get("seed") or 0)
    residues = mock_design.helical_bundle(length, seed=seed)
    pdb = mock_design.to_pdb(residues, chain_id="A",
                             title=f"proteinCAD placeholder bundle, {length} residues")
    out = _name(args.get("name") or f"bundle-{length}.pdb")
    path = context.campaign.write_file(out, pdb)
    return {"file": path.name, "residues": len(residues),
            "radius_of_gyration": round(mock_design.radius_of_gyration(residues), 2),
            "note": "placeholder geometry, not a design"}


# ------------------------------------------------------------------- designing


@tool(
    "design_catalogue",
    """What this build can actually be asked to design: the engines
(RFdiffusion, ESM3, Proteina-Complexa, RFdiffusionAA, RFdiffusion3, ProDiT), the protocols
each one has, what each protocol needs from the scene, and -- when you name a protocol --
every setting it takes, with its help text and default. Read this before
submitting a design; it is the same table the server validates against and the
same one the Design panel draws itself from, so a setting that is not in here
does not exist.

Engines are not interchangeable, in three ways that matter before you pick one.
Proteina-Complexa needs a newer GPU than the cheapest on offer, and
`gpu_cannot_run` in `gpu_status` says whether the machine that is up can run
it. Only RFdiffusion3 and RFdiffusionAA condition on something that is not a
protein: they design around a ligand, a cofactor or a metal ion with its own
atoms in the denoising, where the others can be aimed at a pocket and cannot see
what is in it. And only RFdiffusion3 takes conditions per atom, works against
DNA and RNA, makes a cyclic peptide, or builds a symmetric ring around an axle
that is not symmetric. It is the broadest engine here and has a manual of its
own: `rfd3_guide`. ProDiT alone takes a GO term rather than a shape, writes its
own sequence, and HAS NEVER BEEN RUN: `load_skill` prodit-reference first.""",
    {
        "type": "object",
        "properties": {
            "engine": {"type": "string", "enum": ENGINE_IDS},
            "mode": {"type": "string",
                     "description": "A protocol id, to get that protocol's settings in full"},
        },
    },
)
def design_catalogue(context: ToolContext, args: dict) -> dict:
    full = describe_options()
    engines = full.get("engines") or []
    asked_engine = str(args.get("engine") or "").strip().lower()
    asked_mode = str(args.get("mode") or "").strip().lower()

    reply: dict = {
        "runners": sorted(context.jobs.runner_names()),
        "default_runner": context.config.runner,
        "real_runners": sorted(n for n in context.jobs.runner_names() if n != "mock"),
        "runner_note": ("the default is the best real runner this deployment has, and a job "
                        "that does not name one goes there -- so designing for real is what "
                        "happens unless you ask for something else. It costs money and needs "
                        "approval, which is normal. `mock` is NOT a cheap model: it returns "
                        "an ideal poly-glycine bundle that no model chose, with no sequence. "
                        "It cannot design anything. To check a spec, use `build_spec`, which "
                        "is free and runs the same validator -- a mock run tells you nothing "
                        "more and leaves behind a structure that looks like a result."),
        "mock_allowed": dry_run_asked(_goal_of(context)),
        "default_engine": full.get("default_engine"),
    }

    # What each runner can take. Most can take everything, and saying so costs
    # a line; the one that cannot is `forge`, which is a single hosted model
    # rather than a machine with every model on it. Stated here because the
    # alternative is submitting a job to find out, and the refusal arrives
    # after the approval the user has already given.
    limits = {}
    for name in sorted(context.jobs.runner_names()):
        runner = context.jobs.runner(name) if hasattr(context.jobs, "runner") else None
        engines_of = tuple(getattr(runner, "engines", ()) or ())
        folds = bool(getattr(runner, "does_fold", True))
        sequences = bool(getattr(runner, "does_sequence", False))
        if engines_of or not folds:
            limits[name] = {
                "engines": list(engines_of) or list(ENGINE_IDS),
                "can_fold": folds,
                # Stage two's first half. A runner that cannot fold can still
                # choose a sequence, and `fold_design` over it says so.
                **({"can_sequence": True} if sequences else {}),
            }
    if limits:
        reply["runner_limits"] = limits
        reply["runner_limits_note"] = (
            "these runners do not run everything. A runner with `can_fold` false "
            "designs a backbone but cannot run `fold_design` over it -- ESM3 returns "
            "its own ptm and plddt with each design, which is the model's confidence "
            "in its own answer rather than a second model's, and worth saying so when "
            "you report it. `ligandmpnn` is LigandMPNN on this machine (`can_sequence`): "
            "`fold_design` over a ligand design goes there when nothing here can fold, free, "
            "and returns sequences with `folded: false` -- the fold check is a second job on "
            "a runner with a GPU. `rfd3` is RFdiffusion3 on this machine: free, so it does not "
            "stop for approval, and `fold_design` over its designs goes to a runner that "
            "has that stage if there is one.")
    if not reply["mock_allowed"]:
        reply["mock_note"] = (
            "this campaign asked for a real protein, so `mock` is refused for designing, "
            "for choosing a sequence, and for publishing a result -- including a real "
            "run over a placeholder backbone. If no real runner can do what was asked, "
            "the answer is to say so and say why, not to return scaffolding.")

    # The whole catalogue is 57 settings across two engines, and most of a
    # protocol's are irrelevant to it. So: everything in brief when nothing is
    # named, and one protocol in full when one is -- which is the same
    # narrowing the panel does by showing only the groups a mode declares.
    if not asked_engine and not asked_mode:
        reply["engines"] = [{
            "id": entry.get("id"),
            "label": entry.get("label"),
            "help": entry.get("help"),
            "protocols": [{
                "id": mode.get("id"),
                "label": mode.get("label"),
                "help": mode.get("help"),
                "needs": {key: mode.get(key) for key in
                          ("target", "hotspots", "contigs", "ligand", "site")
                          if mode.get(key)},
                **({"length_is": "one subunit"} if mode.get("per_subunit") else {}),
            } for mode in entry.get("modes") or []],
        } for entry in engines]
        return reply

    for entry in engines:
        if asked_engine and entry.get("id") != asked_engine:
            continue
        modes = [mode for mode in entry.get("modes") or []
                 if not asked_mode or mode.get("id") == asked_mode]
        if not modes:
            continue
        groups = {g for mode in modes for g in (mode.get("groups") or [])}
        reply.setdefault("engine", entry.get("id"))
        reply.setdefault("protocols", []).extend(modes)
        options = entry.get("options") or []
        if not asked_mode and len(options) * len(modes) > 250:
            # Eleven protocols and forty settings is more than a reply can hold,
            # and what does not fit is cut off the end -- which is a setting
            # that silently does not exist. Names now, all of it per protocol.
            reply.setdefault("settings", []).extend(
                {"key": option["key"], "label": option["label"], "group": option["group"]}
                for option in options)
            reply["settings_note"] = ("names only: this engine has too many to send at once. "
                                      "Ask again with a `mode` for that protocol's settings "
                                      "in full.")
        else:
            reply.setdefault("settings", []).extend(
                option for option in options
                if not asked_mode or option.get("group") in groups)
        reply.setdefault("groups", []).extend(
            group for group in entry.get("groups") or []
            if not asked_mode or group.get("id") in groups)
        # `potentials` belongs with them: the guidingPotentials setting says
        # "the forms RFdiffusion implements are listed below", and "below" is a
        # panel the agent cannot see. Without this it is told it may pass
        # potentials and never told what one looks like.
        for extra in ("checkpoints", "tracks", "plans", "licence", "potentials",
                      "limits", "per_subunit", "selections"):
            if entry.get(extra):
                reply[extra] = entry[extra]
        if entry.get("id") == "rfdiffusion3":
            reply["guide"] = ("`rfd3_guide` is the manual for this engine: how each protocol "
                              "is filled in, what the metrics mean, worked examples. Read "
                              "`overview` before your first job with it and the protocol's own "
                              "section before that job.")
        if entry.get("id") == "prodit":
            # A playbook rather than a tool of its own: the per-turn prompt is
            # already at its budget, and `load_skill` costs nothing until it is
            # called. The same file serves both agents.
            reply["guide"] = ("`load_skill prodit-reference` is the manual for this engine, "
                              "and read it BEFORE the first job with it. THIS ENGINE HAS "
                              "NEVER BEEN RUN -- not on a Mac, not on a card, not on the "
                              "hosted worker -- so any design from it is the first "
                              "measurement and has to be reported as one. Its structure is "
                              "a C-alpha trace, so `fold_design` on a ProDiT design is "
                              "refused: fold or predict the sequence it wrote instead.")

    if not reply.get("protocols"):
        raise ToolError(
            f"no protocol called {asked_mode!r}" if asked_mode else
            f"no engine called {asked_engine!r}"
            + ". Ask with no arguments to see what there is.")
    return reply


GUIDE_FILE = Path(__file__).resolve().parent.parent / "web" / "rfd3-guide.md"


DOCK_GUIDE_FILE = GUIDE_FILE.with_name("rpxdock-guide.md")


def rfd3_sections(file: Path = GUIDE_FILE) -> dict:
    """A manual, by section, read from the file both agents share.

    A file under `web/` for the reason the instructions are: there are two
    agents, the one here and the one in the page, and a manual that existed
    twice would be two opinions about what a setting does.
    """
    out: dict = {}
    name = ""
    for line in file.read_text().splitlines():
        if line.startswith("## "):
            name = line[3:].strip().lower()
            out[name] = []
        elif name:
            out[name].append(line)
    return {key: "\n".join(lines).strip() for key, lines in out.items()}


RFD3_TOPICS = list(rfd3_sections()) if GUIDE_FILE.is_file() else []


@tool(
    "rfd3_guide",
    """The manual for the RFdiffusion3 engine, a section at a time: what it is
for, how each of its eleven protocols is filled in, how atom selections and
contigs are written, which sampling settings trade what for what, what every
metric on a design means and where the line is, what to run afterwards, what
each error is, and worked calls. Free. Read `overview` before your first job on
this engine and the protocol's section before that job -- most of what goes
wrong with it is a setting that meant something else in another engine.""",
    {
        "type": "object",
        "properties": {
            "topic": {"type": "string", "enum": RFD3_TOPICS,
                      "description": "Which section. Leave it out for `overview` and the "
                                     "list."},
        },
    },
)
def rfd3_guide(context: ToolContext, args: dict) -> dict:
    sections = rfd3_sections()
    topic = str(args.get("topic") or "overview").strip().lower()
    if topic not in sections:
        raise ToolError(f"no section called {topic!r}. There are: {', '.join(sections)}")
    return {"topic": topic, "text": sections[topic],
            "topics": [name for name in sections if name != topic]}


DOCK_TOPICS = list(rfd3_sections(DOCK_GUIDE_FILE)) if DOCK_GUIDE_FILE.is_file() else []


# The arguments a design takes, shared by the dry run and the real thing so the
# two cannot describe different jobs.
SPEC_PROPERTIES = {
    "file": {"type": "string",
             "description": "A workspace file from open_structure. Leave it out for the "
                            "protocols that design from nothing -- `monomer`, `symmetry`, "
                            "ESM3's `generate`, RFdiffusion3's `symmetric` and a free "
                            "`macrocycle` -- which take no target at all."},
    "engine": {"type": "string", "enum": ENGINE_IDS},
    "mode": {"type": "string",
             "description": "Protocol id from design_catalogue, e.g. binder, motif, monomer, "
                            "partial, generate, inverse, ligand, enzyme, rotor, nucleic"},
    "site": {"description": "Selection expression or residue labels: the residues to build "
                            "against (binder) or to keep (motif)",
             "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
    "length_min": {"type": "integer",
                   "description": "Residues to build. For RFdiffusion3's `symmetric` and "
                                  "`rotor` it is ONE SUBUNIT; for RFdiffusion's `symmetry` "
                                  "it is the whole assembly."},
    "length_max": {"type": "integer"},
    "num_designs": {"type": "integer", "description": "How many to generate"},
    "seed": {"type": "integer"},
    "crop_radius": {"type": "number", "description": "Angstroms of target to send"},
    "contigs": {"type": "string",
                "description": "Override the generated contig. Leave empty unless the protocol "
                               "needs something no click can express."},
    "include_ligands": {"type": "boolean"},
    "ligand": {"type": "string",
               "description": "RFdiffusionAA and RFdiffusion3: the residue name of the "
                              "molecule to design around, as it appears in the "
                              "coordinates -- CA for a calcium, ZN for a zinc, HEM for "
                              "a haem. `inspect_site` and `open_structure` both list "
                              "what a structure has. Leave it out when there is only "
                              "one candidate and it will be resolved; it is never "
                              "guessed between several. RFdiffusion3 also takes a list "
                              "(`NAI,ACT`), one copy by chain and number (`B301`), or "
                              "every copy (`ZN*`)."},
    "options": {"type": "object",
                "description": "Engine settings from design_catalogue, by their own names, "
                               "e.g. {\"steps\": 50, \"noiseScale\": 0}. No setting means "
                               "the same thing in two engines, and RFdiffusion3 refuses one "
                               "it does not have. Its atom conditions go here too: "
                               "{\"hotspotAtoms\": \"A56: CG,OH\", \"buried\": \"HEM: FE\", "
                               "\"symmetry\": \"C5\"} -- see rfd3_guide."},
}


@tool(
    "build_spec",
    """Build a design job without running it, and get back exactly what would
be sent: the contig string, the cropped target's size, the hotspot labels. Free
and instant. Do this first whenever a protocol or a site is new -- a spec that
is wrong is cheaper to see here than after a GPU has booted for it. For
RFdiffusion3 the reply carries `model_input`: the document the model would read,
every atom condition resolved, with notes. Check it says what you meant.""",
    {
        "type": "object",
        "properties": dict(SPEC_PROPERTIES),
        "required": ["mode"],
    },
)
def build_spec(context: ToolContext, args: dict) -> dict:
    _, summary = _spec_for(context, args)
    return {"accepted": True, "spec": summary,
            "note": "nothing has been run; call submit_design with the same arguments to run it"}


@tool(
    "submit_design",
    """Run a design job. Same arguments as build_spec, plus `runner`. The job is
queued and this returns at once with its id -- use wait_for to follow it. On
`mock` this costs nothing and returns placeholder geometry; on a real runner it
starts the GPU if it is not already up, and that costs money, so it needs
approval.""",
    {
        "type": "object",
        "properties": {**SPEC_PROPERTIES,
                       "runner": {"type": "string",
                                  "description": "Which runner: mock, cloud, ec2, remote, "
                                                 "rfd3 (RFdiffusion3 on this machine, "
                                                 "free). See design_catalogue."}},
        "required": ["mode"],
    },
    cost="gpu",
    free_when=_free_design,
)
def submit_design(context: ToolContext, args: dict) -> dict:
    spec, summary = _spec_for(context, args)
    try:
        job = context.jobs.submit(spec)
    except ValueError as error:
        raise ToolError(str(error)) from error
    context.note("job", f"queued job {job.id}: {summary.get('mode')} on "
                        f"{summary.get('target', {}).get('name', '?')} "
                        f"via {spec.get('model')}")
    out = {"job": job.id, "status": job.status, "total": job.total,
           "runner": spec.get("model"), "spec": summary}
    if str(spec.get("model") or "") == "mock":
        out["placeholder"] = True
        out["warning"] = MOCK_WARNING
    return out


# Asking for a dry run, in the words someone actually uses for one. Everything
# else is taken to be a request for a real protein.
#
# The default is deliberately the strict one. A campaign asked for a de novo
# motor, lost five GPU jobs to RFdiffusion, and finished by running a real
# ProteinMPNN over the placeholder ring in its workspace and presenting the
# result -- which cannot be built, folded or tested, because no model chose its
# coordinates. Mock is scaffolding for the pipeline and nothing else, so it has
# to be asked for rather than fallen back on, and the escape hatch wants words
# that only a dry run uses. Bare "test" is not one of them: "design a channel to
# test my hypothesis" is a request for a protein.
DRY_RUN_PHRASES = (
    "mock", "dry run", "dry-run", "placeholder", "without the gpu", "no gpu",
    "without a gpu", "don't spend", "do not spend", "without spending",
    "free run", "smoke test", "pipeline test", "test the pipeline",
)


def dry_run_asked(goal: str) -> bool:
    """Did the person ask for scaffolding rather than a protein?"""
    low = str(goal or "").lower()
    return any(phrase in low for phrase in DRY_RUN_PHRASES)


def _goal_of(context: ToolContext) -> str:
    state = getattr(getattr(context, "campaign", None), "state", None)
    return str((state or {}).get("goal") or "")


def _refuse_mock(context: ToolContext, runner: str, doing: str) -> None:
    """Refuse placeholder geometry when a real protein was asked for.

    The honest failure is to say the real model could not do it and why. A mock
    standing in for a design reads as a result, survives into the final message,
    and is worth less than nothing -- the person cannot tell it apart from work.
    """
    if str(runner) != "mock" or dry_run_asked(_goal_of(context)):
        return
    real = [name for name in context.jobs.runner_names() if name in REAL_RUNNERS]
    if real:
        raise ToolError(
            f"this campaign asked for a real protein, so {doing} on `mock` is refused: "
            "it returns an ideal poly-glycine bundle that no model chose, which cannot "
            f"be built or tested. Use {' or '.join(f'`{n}`' for n in real)}. "
            "`build_spec` already checks everything a mock run would have, for free. "
            "If the real runner cannot do it -- too slow, too big, out of budget, "
            "failing -- say that plainly and say why; do not substitute placeholder "
            "geometry for the answer.")
    raise ToolError(
        f"this deployment has no real design runner, so {doing} cannot be done here. "
        "Say that plainly as your answer -- what was asked for, which model it needed, "
        "and that this server has none attached. A mock backbone is not a smaller "
        "version of the answer; it is a different thing that cannot be built, and "
        "reporting one as a design is worse than reporting the failure.")


# Said on every mock job rather than once in the instructions, because the
# failure it guards against is a slow one: a real runner breaks, mock is the
# only thing that still answers, and twenty tool calls later the campaign has
# an assembly, a symmetry verdict and a contact count -- every number true, and
# the protein underneath chosen by nothing. The honest description of a mock
# backbone is scaffolding for the pipeline, so it has to travel with the result.
MOCK_WARNING = (
    "this ran on `mock`, which is not a design method: it returns an ideal "
    "poly-glycine helical bundle (and, for a symmetric protocol, that bundle "
    "copied about an axis). The coordinates are real geometry, so measurements "
    "on them are true, but no model chose this fold and there is no sequence. "
    "Do not describe it as a design, do not report it as evidence that a "
    "construct works, and if you save it, say `mock` or `placeholder` in the "
    "name. If a real runner just failed, report the failure rather than "
    "quietly continuing on mock.")


def _looks_placeholder(context: ToolContext, name: str) -> bool:
    """Is this workspace file placeholder geometry, by its header or its name?

    The header is the real signal. The name is a second one because the
    instructions tell the agent to put `mock` or `placeholder` in the name of
    anything it saves from a mock runner, which makes it a declared convention
    rather than a guess -- and because a file written before the marker was
    carried through the geometry tools has only its name left to say so.
    """
    if not name:
        return False
    try:
        if mock_design.is_placeholder(_text(context, _name(name))):
            return True
    except ToolError:
        return False
    stem = _name(name).rsplit(".", 1)[0].lower()
    return any(re.search(rf"(?:^|[^a-z]){word}(?:[^a-z]|$)", stem)
               for word in ("mock", "placeholder"))


def _carry(context: ToolContext, pdb: str, *sources: str) -> str:
    """Keep the placeholder marker on anything built out of placeholder parts.

    The geometry writers compose a fresh header, so without this the ring made
    from a mock bundle, and the motor assembled from that ring, both come out
    looking like ordinary structures.
    """
    for name in sources:
        if _looks_placeholder(context, name):
            return mock_design.mark_placeholder(pdb)
    return pdb


def _refuse_placeholder_input(context: ToolContext, *names: str) -> None:
    """Refuse to design a sequence onto geometry no model chose.

    The runner here is real, so `_refuse_mock` does not fire -- this is the
    case that actually happened, and the one that reads most like success: a
    real ProteinMPNN, real metrics, and a backbone the mock runner invented.
    """
    if dry_run_asked(_goal_of(context)):
        return
    for name in names:
        if _looks_placeholder(context, name):
            raise ToolError(
                f"`{name}` is placeholder geometry -- a poly-glycine bundle no model "
                "chose -- and this campaign asked for a real protein. A real sequence "
                "designed onto it is still unbuildable, and its metrics describe the "
                "placeholder, so this is refused rather than warned about. Get a "
                "backbone from a real design run first. If the real model cannot "
                "produce one, say that plainly and say why.")


def _placeholder_note(context: ToolContext, *names: str) -> str:
    """The warning to attach when an input's coordinates were not designed."""
    for name in names:
        if _looks_placeholder(context, name):
            return (f"`{name}` is placeholder geometry: no model chose this fold. "
                    "A sequence designed onto it is a real sequence for a backbone "
                    "nobody designed, and the metrics describe the placeholder. "
                    "Do not report it as a motor, a design, or evidence that a "
                    "construct works -- run the backbone through a real model "
                    "first, and if the real model keeps failing, say that instead.")
    return ""


def _spec_for(context: ToolContext, args: dict) -> tuple[dict, dict]:
    """Build and validate a spec from the agent's arguments.

    Built by the browser's own builder (headless.spec) and then put through
    `validate_spec` -- the same two steps, in the same order, as a person
    pressing Run. The validator is what makes this safe; the builder is what
    makes it correct.
    """
    # No file is a legitimate job, not a missing argument: `symmetry` samples a
    # whole C-symmetric assembly from nothing, which is how a de novo rotor
    # gets made, and `monomer` is unconditional by definition. The builder
    # decides whether the protocol can do without one; this only declines to
    # insist.
    asked_file = str(args.get("file") or "").strip()
    name = _name(asked_file) if asked_file else ""
    text = _text(context, name) if name else ""
    engine = str(args.get("engine") or "rfdiffusion").strip().lower()
    runner = str(args.get("runner") or context.config.runner or "mock").strip()
    if runner not in context.jobs.runner_names():
        raise ToolError(f"no runner called {runner!r}; this deployment has "
                        f"{', '.join(context.jobs.runner_names())}")
    _refuse_mock(context, runner, "designing a backbone")

    settings = {
        "lengthMin": int(args.get("length_min") or 60),
        "lengthMax": int(args.get("length_max") or args.get("length_min") or 100),
        "numDesigns": int(args.get("num_designs") or 1),
        "seed": int(args.get("seed") or 0),
        "cropRadius": float(args.get("crop_radius") or 12),
        "contigs": str(args.get("contigs") or ""),
        "includeLigands": bool(args.get("include_ligands")),
        # Read by the RFdiffusionAA builder and ignored by the other three, the
        # same way `contigs` is ignored by ESM3. Passed always rather than
        # conditionally, because the builder is the thing that knows which
        # engine it is.
        "ligand": str(args.get("ligand") or ""),
        "model": runner,
        "options": args.get("options") if isinstance(args.get("options"), dict) else {},
    }
    try:
        built = headless.spec(text, name=name or "de-novo.pdb", engine=engine,
                              mode=str(args.get("mode") or "binder"),
                              site=args.get("site"),
                              label=name or f"de novo {args.get('mode')}",
                              settings=settings)
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    try:
        spec = validate_spec(built["spec"])
    except ValueError as error:
        # The validator's messages are written for a person and name the field.
        raise ToolError(f"the server refused that spec: {error}") from error
    _check_it_can_finish(context, spec, runner)
    summary = dict(built["summary"])
    # What the builder chose on the caller's behalf, which is the half of a dry
    # run that is not in the spec: which copy of a ligand, what else was there,
    # which axis the ring was built about.
    for key in ("ligands", "chose", "dropped", "dropped_why", "axis"):
        if built.get(key):
            summary[key] = built[key]
    if spec.get("preview"):
        summary["model_input"] = spec["preview"]
    return spec, summary


def _check_it_can_finish(context: ToolContext, spec: dict, runner: str) -> None:
    """Refuse a job the GPU's own time limit will kill before it finishes.

    The arithmetic and the sentence are `design.unfinishable`, shared with the
    hosted API, so the agent here and the page's agent are refused in the same
    words by the same function. This only decides whether it applies: mock is
    instant, so it is never refused for time.
    """
    if runner not in REAL_RUNNERS:
        return
    limit = int(getattr(context.config, "gpu_job_seconds", 3600) or 3600)
    why = unfinishable(spec, limit)
    if why:
        raise ToolError(why)


@tool(
    "assemble_complex",
    """Write the finished two-part structure of a binder job into the workspace:
the target and the chain that was designed against it, in one file, in one
coordinate frame. A binder is diffused in the target's own frame, so this is an
assembly rather than a guess at one -- it is the same join the server makes on
the way into sequence design. Use it to get something you can measure contacts
on, or scan as a rotor against an axle.""",
    {
        "type": "object",
        "properties": {
            "job": _job_param("A backbone job"),
            "design": {"type": "integer", "description": "0-based index (default 0)"},
            "name": {"type": "string", "description": "What to call the file"},
        },
        "required": ["job"],
    },
)
def assemble_complex(context: ToolContext, args: dict) -> dict:
    job = _job(context, args.get("job"))
    index = int(args.get("design") or 0)
    try:
        # The same function stage two uses. Not a second implementation of the
        # join: the chain renaming, the serial renumbering and the choice
        # between the design's own copy of the target and the crop from the
        # spec are all decisions that have one right answer and one place it is
        # made.
        spec = build_fold_spec(job, index, {})
    except ValueError as error:
        raise ToolError(str(error)) from error

    pdb = spec["complex"]["pdb"]
    designed = spec["complex"]["binderChains"]
    out = _name(args.get("name") or f"job{job.id}-complex-{index}.pdb")
    path = context.campaign.write_file(out, pdb)
    summary = headless.summary(pdb, name=out)
    return {
        "file": path.name,
        "atoms": summary["atoms"],
        "chains": [chain["chain"] for chain in summary["chains"]],
        "designed_chains": designed,
        "target_chains": [chain["chain"] for chain in summary["chains"]
                          if chain["chain"] not in designed],
        "note": "the designed chain and what it was designed against, in one frame",
    }


@tool(
    "fold_design",
    """Stage two: design a sequence for a backbone (ProteinMPNN, or LigandMPNN: `sequencer`) and fold it back to see whether it returns to the shape asked for. `rmsd_to_backbone` and `plddt` are the numbers that say a design worked (usual bar: under 2 A, pLDDT over 80). Costs GPU.

Input: a `job` and `design`, or any `file` in the workspace (including an assembly you built: the only way it gets a sequence). With a file, `chains` is what is designed and everything else is held, fixed and seen. `hold` keeps residues, with one rule for ties: a residue held in only some of the chains of a tie would be redesigned silently, so it is refused: hold the same positions in every chain of the tie, or none. Copies: `tie` = one sequence for every designed chain (a ring is N copies of one subunit: untied they get N sequences and cannot be made from one gene); `tie_groups` = one shared sequence per group of chains, for an assembly of several proteins (a C8 axle in a C4 rotor is two groups). `membrane` takes the `membrane` tool's reply and designs for the bilayer.
`states` designs ONE sequence for several conformations (each `{"file", "chains", "weight"}`, same chain order and length). All-positive weights are COMPATIBILITY; a negative weight asks for a preference; neither is evidence of one: read `preference.realized` and its `verdict`, never the weight or the margin. Weights need `sequencer: proteinmpnn`.
`sequencer`: `auto` (the default) picks LigandMPNN where the structure has a ligand, ion or nucleic acid for it to see, else ProteinMPNN; `source` on each design says which ran. `mpnn_confidence` and `ligand_confidence` are the model's own confidence: not a fold check, not an affinity. The `ligandmpnn` RUNNER is free and does NOT fold (`folded: false`): a sequence and no check.
`score_site: true` runs stage three as each design is made (`site_prmsd`, read like `score_site`: under 2.0 trustworthy): use it whenever the point is a site, because the fold check says nothing whatsoever about side chains. It is part of this job: no second approval, no second queue slot.

Which numbers mean what, the weight measurements, the hosted LigandMPNN states and every setting: playbooks `sequence-and-site-checks` and `two-state-sequence-design`; this tool's whole former manual is `tool-manuals-design-reference`.""",
    {
        "type": "object",
        "properties": {
            "job": _job_param(),
            "design": {"type": "integer", "description": "0-based index (default 0)"},
            "file": {"type": "string",
                     "description": "A workspace file, instead of a job: what to sequence"},
            "chains": {"description": "With `file`: which chains to design. Default all of "
                                      "them.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "tie": {"type": "boolean",
                    "description": "Give every designed chain one shared sequence. Use it "
                                   "for a ring or any other set of identical copies."},
            "tie_groups": {"type": "array",
                           "description": "Independent sets of chains, each sharing one "
                                          "sequence: one group per protein in an assembly. "
                                          "Overrides `tie`. A group may instead be "
                                          "`{\"chains\": [...], \"weights\": [...]}` to "
                                          "weight its members, read exactly as a state's "
                                          "`weight` is.",
                           "items": {"anyOf": [
                               {"type": "array", "items": {"type": "string"}},
                               {"type": "object",
                                "properties": {
                                    "chains": {"type": "array",
                                               "items": {"type": "string"}},
                                    "weights": {"type": "array",
                                                "items": {"type": "number"},
                                                "description":
                                                    "One per chain, in the chains' order. "
                                                    "Negative designs against that copy's "
                                                    "conformation. Needs "
                                                    "`sequencer: proteinmpnn`."}},
                                "required": ["chains"]}]}},
            "hold": {"type": "string",
                     "description": "Residues of the design that keep their identity: "
                                    "`A108,A139-141`, in the design file's own numbering. "
                                    "Residues an RFdiffusion3 design carried over from its "
                                    "input are held already; this adds to them, and `none` "
                                    "frees them all. Use it for an active site, or for the "
                                    "first shell around a ligand, which ProteinMPNN cannot "
                                    "see."},
            "membrane": {"type": "object",
                         "description": "The reply from the `membrane` tool: design this "
                                        "for a lipid bilayer"},
            "states": {"type": "array",
                       "description": "Instead of `file`: the same backbone in several "
                                      "conformations, for one sequence that fits them all",
                       "items": {
                           "type": "object",
                           "properties": {
                               "file": {"type": "string"},
                               "chains": {"description": "Which chains to design, in an "
                                                          "order matching the other states",
                                          "anyOf": [{"type": "string"},
                                                    {"type": "array",
                                                     "items": {"type": "string"}}]},
                               "weight": {
                                   "type": "number",
                                   "description":
                                       "How much this conformation counts, default 1. "
                                       "POSITIVE asks the sequence to suit it; NEGATIVE "
                                       "asks the sequence to disfavour it; the magnitude "
                                       "is how much. All-positive weights give a sequence "
                                       "compatible with every state, which is NOT a "
                                       "switch -- a negative weight on the state the "
                                       "design should avoid is what makes a preference. "
                                       "Needs `sequencer: proteinmpnn`."},
                           },
                           "required": ["file"],
                       }},
            "keep_states_superposed": {
                "type": "boolean",
                "description": "Multi-state only, and almost always wrong. The states go into "
                               "one file as extra chains, and by default they are moved apart "
                               "so that each one's neighbourhood is its own: ProteinMPNN "
                               "builds a single nearest-neighbour graph across every chain in "
                               "the file, so two conformations left on top of each other have "
                               "each residue encoded beside a ghost copy of itself at zero "
                               "distance, and an ion in one state sits the same distance from "
                               "both. Set this only to reproduce a design made before they "
                               "were separated."},
            "num_designs": {"type": "integer", "description": "Sequences to design (default 8)"},
            "fold_top": {"type": "integer", "description": "How many of those to fold (default 2)"},
            "sampling_temp": {"type": "number"},
            "sequencer": {"type": "string",
                          "enum": ["auto", "proteinmpnn", "ligandmpnn", "dynamicmpnn"],
                          "description": "What chooses the amino acids. `ligandmpnn` sees the "
                                         "ligands, ions and nucleic acid around the backbone; "
                                         "`proteinmpnn` does not. `auto` (default) is LigandMPNN "
                                         "where the structure has something for it to see and "
                                         "the machine has it. `dynamicmpnn` takes `states`, "
                                         "EXACTLY TWO, no `weight`/`hold`, NO SCORE on its "
                                         "designs, NOT RUN: playbook "
                                         "`two-state-sequence-design` before using it. Say "
                                         "which ran from `source`."},
            # `checkpoint` is deliberately NOT offered to the model. It is a real
            # setting -- `sequencer_check` takes it, from a spec or the panel --
            # and nothing here has measured a difference between the five files,
            # so a model shown the choice could only guess. Keeping it out of the
            # schema costs nothing and buys back prose budget, which is shared
            # with every other tool and was 99% full.
            "noise": {"type": "number", "enum": [0.05, 0.1, 0.2, 0.3],
                      "description": "LigandMPNN only: the coordinate noise, in angstroms, its "
                                     "checkpoint was trained with. Default 0.1. Lower follows "
                                     "the exact backbone; higher tolerates one that is not "
                                     "exact, as a diffusion model's is."},
            "side_chain_context": {"type": "boolean",
                                   "description": "LigandMPNN only: let it see the side chains of "
                                                  "every held residue, not only their backbone. "
                                                  "Use it when `hold` names an active site."},
            "folder": {"type": "string", "enum": ["auto", "boltz1", "boltz2", "esmfold"],
                       "description": "What checks the fold. `auto` (default) is Boltz-1 where "
                                      "the machine has it. ESMFold folds one chain; Boltz-1 "
                                      "folds an assembly, so it is the one for a ring or a "
                                      "binder of several chains. `boltz2` is the same "
                                      "program's newer checkpoint, never chosen by `auto` and "
                                      "NOT RUN here. No two give comparable numbers: say "
                                      "which, from `source`."},
            "fold_with": {"type": "string", "enum": ["binder", "complex"],
                          "description": "`complex` folds each design against its target, which "
                                         "adds binder_iptm, ipae, pose_rmsd and target_rmsd. "
                                         "Uses Boltz-1. Read them as `predict_structure` says."},
            "score_site": {"type": "boolean",
                           "description": "Score each design's site with PLACER as it is "
                                          "made. The site is the hotspots this design was "
                                          "aimed at unless one of the two below says "
                                          "otherwise."},
            "score_residue": {"type": "string",
                              "description": "The centre of the site, as `chain-number` "
                                             "(`A-149`). Implies `score_site`."},
            "score_ligand": {"description": "Instead of a residue: a ligand ALREADY in the "
                                            "structure whose pose to score -- `HEM` or "
                                            "`B-HEM-500`. Implies `score_site`.",
                             "anyOf": [{"type": "string"},
                                       {"type": "array", "items": {"type": "string"}}]},
            "score_samples": {"type": "integer",
                              "description": "Models per design (default 20). It is "
                                             "multiplied by the number of designs, so the "
                                             "hosted API lowers it to hold the total down."},
            "runner": {"type": "string",
                       "description": "Which runner, on a copy of proteinCAD that someone "
                                      "runs themselves: `design_catalogue` lists them. "
                                      "Leave it out on the hosted site, which has one "
                                      "(`cloud`) and refuses any other name. LigandMPNN is "
                                      "chosen with `sequencer`, not here; the `ligandmpnn` "
                                      "runner is a local one that picks sequences and does "
                                      "not fold them."},
        },
    },
    cost="gpu",
    free_when=_free_fold,
)
def fold_design(context: ToolContext, args: dict) -> dict:
    settings = {
        "numDesigns": int(args.get("num_designs") or 8),
        "foldTop": int(args.get("fold_top") or 2),
        "samplingTemp": float(args.get("sampling_temp") or 0.1),
        "tied": bool(args.get("tie")),
    }
    if args.get("tie_groups") is not None:
        settings["tiedGroups"] = args["tie_groups"]
    if args.get("keep_states_superposed"):
        settings["keepStatesSuperposed"] = True
    if isinstance(args.get("membrane"), dict):
        settings["membrane"] = args["membrane"]
    if args.get("hold"):
        settings["hold"] = args["hold"]
    if args.get("folder"):
        settings["folder"] = str(args["folder"])
    if args.get("fold_with"):
        settings["foldWith"] = str(args["fold_with"])
    # Which model chooses the sequence. Passed through as asked and judged in one
    # place, `sequencer_check` in design.py, which also refuses LigandMPNN's own
    # settings on a job that names ProteinMPNN.
    if args.get("sequencer"):
        settings["sequencer"] = str(args["sequencer"]).strip().lower()
    if args.get("noise") not in (None, ""):
        try:
            settings["noise"] = float(args["noise"])
        except (TypeError, ValueError) as error:
            raise ToolError(f"`noise` is a number of angstroms, not {args['noise']!r}") from error
    if args.get("side_chain_context"):
        settings["sideChains"] = True
    # DynamicMPNN's own, judged in the same one place as the other two.
    if args.get("checkpoint"):
        settings["checkpoint"] = str(args["checkpoint"]).strip().lower()
    # Naming a site asks for it to be scored; the flag is for "score it, work
    # out where from the hotspots". `fold_scoring` in design.py resolves and
    # refuses, so the spelling is translated here and judged in one place.
    if (args.get("score_site") or args.get("score_residue")
            or args.get("score_ligand")):
        settings["scoreSite"] = True
        if args.get("score_residue"):
            settings["siteResidue"] = str(args["score_residue"]).strip()
        if args.get("score_ligand"):
            settings["siteLigand"] = args["score_ligand"]
        if args.get("score_samples") is not None:
            settings["siteSamples"] = int(args["score_samples"])

    states = args.get("states")
    if isinstance(states, list) and states:
        if settings.get("scoreSite"):
            # Not a limitation of PLACER's: the states go to ProteinMPNN as one
            # file with their chains renamed, so a site in it exists several
            # times over in several conformations. An ensemble around that is
            # about a structure that does not exist. Also refused above the
            # approval gate; this is the backstop for a caller that gets here
            # another way, where the alternative is the setting being dropped.
            raise ToolError(NO_SCORE_WITH_STATES)
        prepared = []
        for entry in states:
            if not isinstance(entry, dict) or not str(entry.get("file") or "").strip():
                raise ToolError("every state needs a `file`")
            source = _name(entry["file"])
            prepared.append({"name": source, "pdb": _text(context, source),
                             "chains": _chains(entry.get("chains")),
                             **({} if entry.get("weight") is None
                                else {"weight": entry["weight"]})})
        runner = str(args.get("runner") or context.config.runner)
        _refuse_mock(context, runner, "choosing a sequence")
        _refuse_rigid_states(prepared)
        try:
            spec = validate_spec(build_multistate_fold_spec(
                prepared, {**settings, "model": runner}))
            queued = context.jobs.submit(spec)
        except ValueError as error:
            raise ToolError(str(error)) from error
        out = {"job": queued.id, "status": queued.status, "stage": "fold",
               "from": {"states": [s["name"] for s in prepared]},
               "designing": spec["complex"]["binderChains"],
               "tied_across_states": spec["run"].get("tiedGroups") or [],
               **_weights_note(spec, prepared),
               "how": spec["source"]["states"], "runner": runner,
               **_sequencer_note(context, runner, spec)}
        if runner == "mock":
            out["placeholder"] = True
            out["warning"] = MOCK_WARNING
        return out

    name = str(args.get("file") or "").strip()
    if name and args.get("job") is None:
        source = _name(name)
        text = _text(context, source)
        runner = str(args.get("runner") or context.config.runner)
        _refuse_mock(context, runner, "choosing a sequence")
        _refuse_placeholder_input(context, source)
        chains = _chains(args.get("chains"))
        try:
            spec = validate_spec(build_fold_spec_for_text(
                text, source, chains, {**settings, "model": runner}))
            queued = context.jobs.submit(spec)
        except ValueError as error:
            raise ToolError(str(error)) from error
        out = {"job": queued.id, "status": queued.status, "stage": "fold",
               "from": {"file": source},
               "designing": spec["complex"]["binderChains"],
               "tied": spec["run"].get("tiedChains") or [],
               "tied_groups": spec["run"].get("tiedGroups") or [],
               **_weights_note(spec),
               "runner": runner,
               **_sequencer_note(context, runner, spec),
               **_held_note(spec),
               **({"scoring": _scoring_note(spec)} if spec.get("score") else {})}
        if runner == "mock":
            out["placeholder"] = True
            out["warning"] = MOCK_WARNING
        else:
            # A real ProteinMPNN run on a backbone no model designed. The
            # runner is real, so the mock warning above never fires -- this is
            # the case it misses, and the one that actually happened.
            note = _placeholder_note(context, source)
            if note:
                out["placeholder_input"] = True
                out["warning"] = note
        return out

    job = _job(context, args.get("job"))
    index = int(args.get("design") or 0)
    runner = _fold_runner(context, args)
    _refuse_mock(context, runner, "choosing a sequence")
    try:
        spec = validate_spec(build_fold_spec(job, index, {**settings, "model": runner}))
        queued = context.jobs.submit(spec)
    except ValueError as error:
        raise ToolError(str(error)) from error
    return {"job": queued.id, "status": queued.status, "stage": "fold",
            "from": {"job": job.id, "design": index},
            "tied": spec["run"].get("tiedChains") or [],
            "tied_groups": spec["run"].get("tiedGroups") or [],
            **_weights_note(spec), "runner": runner,
            **_sequencer_note(context, runner, spec),
            **_held_note(spec),
            **({"scoring": _scoring_note(spec)} if spec.get("score") else {})}


def _weights_note(spec: dict, prepared: list | None = None) -> dict:
    """The per-state weights, said back in the reply that queued the job.

    Said because the agent should be able to report what it ASKED for rather
    than what it meant to ask for: a weight dropped on the way to the model is
    otherwise invisible, and the sequence that comes back looks like an answer
    either way. Absent when nobody asked for one, so an ordinary job carries
    nothing extra.
    """
    rows = (spec.get("run") or {}).get("tiedWeights")
    if not rows:
        return {}
    out: dict = {"weights": rows}
    if prepared:
        # Named, for the states path, because `[[1.0, -0.5]]` does not say which
        # conformation is being designed against and the whole point is which.
        out["weights_by_state"] = {state["name"]: state.get("weight", 1.0)
                                   for state in prepared}
    out["weights_note"] = (
        "a positive weight asks the sequence to suit that conformation, a negative one "
        "asks it to disfavour that conformation, and the magnitude is how much. All "
        "weights positive is COMPATIBILITY with every state, which is not a switch.")
    return out


def _refuse_rigid_states(prepared: list) -> None:
    """Refuse a tied job on a pair that differs only by a rigid-body move.

    Only when every weight is positive. A negative weight makes the request
    coherent -- penalising a conformation is something a sequence can do -- so
    Change 1's case is let through, and this catches the one that is not.

    The geometry is the viewer's own, through `compare_states`, so this and the
    comparison the agent can run by hand cannot disagree about what rigid
    means. When node is not installed the check cannot run; the job then goes
    ahead rather than being refused on a question nobody could ask, which is
    reported by `available()` elsewhere and not worth a second warning here.
    """
    if any(float(state.get("weight", 1) or 0) < 0 for state in prepared):
        return
    if not headless.available()[0]:
        return
    for position in range(len(prepared) - 1):
        first, second = prepared[position], prepared[position + 1]
        try:
            said = headless.compare_states(
                first["pdb"], second["pdb"],
                closed_name=first["name"], open_name=second["name"])
        except HeadlessError:
            # Unpairable states are a different complaint, and the spec builder
            # makes it with the chain and residue counts in hand.
            return
        rigid = said.get("rigid_body") or {}
        if not rigid.get("rigid_body_only"):
            continue
        if rigid.get("identical"):
            raise ToolError(f"{first['name']} and {second['name']}: " + RIGID_STATES_SAME)
        raise ToolError(
            f"{first['name']} and {second['name']} differ only by a rigid-body turn of one "
            f"part against the other: {rigid.get('held_residues')} residues hold still and "
            f"fit to {rigid.get('held_fit')} A, and the remaining "
            f"{rigid.get('moving_residues')} fit THEMSELVES to "
            f"{rigid.get('moving_fit')} A, so neither part changed shape. "
            + (RIGID_STATES_BUILT + " " if rigid.get("same_coordinates") else "")
            + RIGID_STATES)


def _sequencer_note(context: ToolContext, runner: str, spec: dict) -> dict:
    """Which model is choosing the sequence, and what this runner will not do.

    Said in the reply that queues the job because the answer can differ from what
    was asked for: `auto` is settled by whoever runs it. And because a runner that
    only chooses sequences returns designs that are not folded, which reads as a
    failed check unless it was said, beforehand, that no check was made.
    """
    run = spec.get("run") or {}
    found = getattr(context.jobs, "runner", lambda name: None)(runner)
    only = bool(getattr(found, "does_sequence", False))
    # A sequence-only runner settles `auto` to the one designer it has, so the
    # name it settles to is the runner's own and not always LigandMPNN.
    settled = getattr(found, "name", "") if only else ""
    out = {"sequencer": run.get("sequencer")
           or (settled if settled in ("ligandmpnn", "dynamicmpnn") else "auto")}
    if run.get("noise") is not None:
        out["noise"] = run["noise"]
    if run.get("checkpoint"):
        out["checkpoint"] = run["checkpoint"]
    if out["sequencer"] == "dynamicmpnn":
        out["states_sequenced"] = len(run.get("stateChains") or [])
        # Said on the reply that queues the job, not only on the designs,
        # because "report the number" is a decision somebody makes before the
        # result arrives.
        out["no_score"] = NO_DYNAMICMPNN_SCORE
    if only:
        label = "DynamicMPNN" if settled == "dynamicmpnn" else "LigandMPNN"
        out["folds"] = False
        out["sequences_only"] = (
            f"this runner chooses the sequence with {label} and does not fold it, so every "
            "design comes back `folded: false` with the reason, and no number says the sequence "
            "returns to its backbone. That check is a second `fold_design` on a runner with a "
            "GPU. Say which of the two you did when you report it.")
    return out


def _held_note(spec: dict) -> dict:
    """Which positions the sequence step was told to leave alone.

    Said back because some of them were not asked for: a design that carried an
    active site over from its input keeps it without anybody saying so, and a
    sequence that kept it is a different claim from one that did not.
    """
    fixed = (spec.get("run") or {}).get("fixedPositions") or {}
    if not fixed:
        return {}
    return {"held": {chain: len(numbers) for chain, numbers in fixed.items()},
            "held_positions": fixed}


def _scoring_note(spec: dict) -> dict:
    """What a fold job will score, for the reply that queued it.

    Said back because the site may have been inferred from the hotspots rather
    than named, and a number that comes back forty seconds later about a
    residue nobody typed is a number nobody can check. The thresholds ride
    along for the same reason they do in `score_site`: the rule for reading
    prmsd should arrive with the thing that produces one.
    """
    score = spec.get("score") if isinstance(spec.get("score"), dict) else {}
    if not score:
        return {}
    site = score.get("site") or {}
    return {"site": site_name(site) or "", "protocol": score.get("mode") or "",
            "samples_per_design": score.get("samples") or PLACER_INLINE_SAMPLES,
            "named": bool(site.get("targetRes") or site.get("predictLigand")),
            "reports": "site_prmsd on each design, beside its fold numbers",
            "thresholds": placer_describe_options()["thresholds"]}


def _score_runner(context: ToolContext, arguments: dict) -> str:
    """Which runner a site score goes to.

    `placer` first when this deployment has it, because it is both free and
    local -- there is no reason to spend GPU time on a model that runs here.
    Named explicitly in the reply so nobody has to guess which happened.

    One function, read by the cost gate as well as by the submission. That is
    not tidiness: a gate that resolved the runner differently from the thing it
    gates would ask about one job and start another, and here it would ask for
    GPU approval and then run the job for free on this machine.
    """
    asked = str(arguments.get("runner") or "").strip()
    if asked:
        return asked
    if "placer" in context.jobs.runner_names():
        return "placer"
    if arguments.get("job") is not None:
        job = context.jobs.get(_as_int(arguments.get("job")))
        if job is not None and str(job.spec.get("model") or ""):
            return str(job.spec["model"])
    return str(getattr(context.config, "runner", "") or "mock")


# The runners a site score costs nothing on. `mock` because it is not a model;
# `placer` because PLACER genuinely is free -- its weights are 61 MB, they come
# with its checkout, and it runs on this machine's CPU or Apple GPU. The one
# real model in this app that costs nothing should not stop the campaign for an
# approval about GPU time nobody will be billed for.
FREE_SCORE_RUNNERS = ("mock", "placer")


def _free_score(context: ToolContext, arguments: dict) -> bool:
    return _score_runner(context, arguments) in FREE_SCORE_RUNNERS


def _refuse_mock_score(context: ToolContext, runner: str) -> None:
    """A placeholder ensemble is not a measurement, and this one cannot pretend.

    Worth its own refusal rather than `_refuse_mock`, because the way out is
    different and much better: PLACER runs on a CPU, so a deployment that
    cannot afford a GPU can still install it and get the real number. The
    message says so.
    """
    if str(runner) != "mock" or dry_run_asked(_goal_of(context)):
        return
    real = [name for name in context.jobs.runner_names()
            if name == "placer" or name in REAL_RUNNERS]
    if real:
        raise ToolError(
            "scoring a site on `mock` is refused: it returns the input coordinates "
            "with no scores at all, which answers nothing. Use "
            f"{' or '.join(f'`{n}`' for n in real)}.")
    raise ToolError(
        "this deployment has no runner that can score a site, so this cannot be "
        "answered here. Say that plainly -- PLACER is not installed and no GPU "
        "runner is attached. Unlike the design models it needs no card and no "
        "account: `python3 -m proteincad.colab_worker setup --only placer` builds "
        "it, and the weights come with the checkout. Do not report the mock's "
        "output as a result; it has no scores in it to report.")


@tool(
    "score_site",
    """Stage three: is the site actually determined? PLACER rebuilds side chains (`residue`: one, rebuilt 50 times) or re-predicts a ligand already in the file (`ligand`) and reports the spread. Use it whenever the point is a site (a pocket, an active site, any claim a residue does something): the fold check says nothing about side chains. Input: a `file`, or a `job` and `design`. `samples`, `keep`, `rerank`, `mutate`, `fixed_ligand`, `exclude_solvent`, `mode`, `runner`. Free where PLACER is installed locally; on the hosted site it runs on a GPU or cardless machine. Neither `residue` nor `ligand` is required: either will do.
Reading `prmsd`: 2.0 is the line for trustworthy; up to 4.0 with plddt over 0.8 is acceptable; above that the model is saying it does not know: a finding, not a failure to retry.
Refused by name: PLACER CANNOT DOCK a molecule that is not in the coordinates (no SMILES; for an empty pocket score the side chains instead); a BARE BACKBONE (no side chains: `fold_design` first); a lone atom such as calcium (the refusal names the residues holding it; score one with `residue`).
Best: `fold_design(job, score_site=True)` scores every design as it is made (`site_prmsd`).

Playbook `sequence-and-site-checks`; the former full manual: `tool-manuals-design-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string",
                     "description": "A workspace file to score: a design, a structure "
                                    "you opened, an assembly you built"},
            "job": _job_param("Instead of `file`: a job whose design to score. A `fold` job, "
                              "normally -- its output has a sequence"),
            "design": {"type": "integer", "description": "0-based index (default 0)"},
            "residue": {"type": "string",
                        "description": "The crop centre for the `pocket` protocol, as "
                                       "`chain-number` (`A-149`) or `chain-number-name` "
                                       "(`A-149-SER`)"},
            "ligand": {"description": "For the `ligand` protocol: which ligand already in "
                                      "the structure to re-place. `HEM`, `B-500` or "
                                      "`B-HEM-500`.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "mode": {"type": "string", "enum": ["pocket", "ligand"],
                     "description": "Which protocol. Inferred from `residue` or `ligand` "
                                    "when not given."},
            "samples": {"type": "integer",
                        "description": "How many models make the ensemble. 50 for side "
                                       "chains, 50-100 for a pose (default 50)"},
            "keep": {"type": "integer",
                     "description": "How many of the best come back as structures "
                                    "(default 5)"},
            "rerank": {"type": "string", "enum": ["prmsd", "plddt", "plddt_pde"],
                       "description": "Which score ranks them (default prmsd)"},
            "mutate": {"type": "object",
                       "description": "Mutate before predicting: {\"A-128\": \"TRP\"}. "
                                      "How to ask what a pocket would do with a different "
                                      "residue in it, without redesigning anything."},
            "fixed_ligand": {"description": "Ligands to hold where they are rather than "
                                            "predict -- a haem under an inhibitor.",
                             "anyOf": [{"type": "string"},
                                       {"type": "array", "items": {"type": "string"}}]},
            "exclude_solvent": {"type": "boolean",
                                "description": "Drop waters, ions and crystallisation "
                                               "additives. Worth it on a databank "
                                               "structure, where a sulfate in the pocket "
                                               "is an artefact of the crystal."},
            "runner": {"type": "string"},
        },
    },
    cost="gpu",
    free_when=_free_score,
)
def score_site(context: ToolContext, args: dict) -> dict:
    ligands = _as_names(args.get("ligand"))
    residue = str(args.get("residue") or "").strip()
    mode = str(args.get("mode") or "").strip().lower()
    if not mode:
        # Inferred from what was named, because asking for both the protocol
        # and the thing it acts on is asking the same question twice.
        mode = "ligand" if ligands and not residue else "pocket"

    site: dict = {}
    if residue:
        site["targetRes"] = residue
    if ligands:
        site["predictLigand"] = ligands
    if _as_names(args.get("fixed_ligand")):
        site["fixedLigand"] = _as_names(args.get("fixed_ligand"))
    if args.get("exclude_solvent"):
        site["excludeSolvent"] = True
    if isinstance(args.get("mutate"), dict) and args["mutate"]:
        site["mutate"] = {str(k): str(v) for k, v in args["mutate"].items()}
    if len(ligands) > 1:
        # Upstream need telling that more than one ligand is deliberate, or it
        # predicts one and fixes the rest.
        site["predictMulti"] = True

    settings: dict = {"mode": mode}
    for key in ("samples", "keep"):
        if args.get(key) is not None:
            settings[key] = int(args[key])
    if args.get("rerank"):
        settings["rerank"] = str(args["rerank"])

    runner = _score_runner(context, args)
    _refuse_mock_score(context, runner)
    settings["model"] = runner

    source = str(args.get("file") or "").strip()
    try:
        if source and args.get("job") is None:
            name = _name(source)
            spec = validate_spec(build_placer_spec_for_text(
                _text(context, name), name, site, settings))
            came_from = {"file": name}
        elif args.get("job") is not None:
            job = _job(context, args.get("job"))
            index = int(args.get("design") or 0)
            spec = validate_spec(build_placer_spec(
                job, index, {**settings, "site": site}))
            came_from = {"job": job.id, "design": index}
        else:
            raise ToolError("say what to score: a workspace `file`, or a `job` and "
                            "`design`")
        queued = context.jobs.submit(spec)
    except ValueError as error:
        raise ToolError(str(error)) from error

    thresholds = placer_describe_options()["thresholds"]
    out = {
        "job": queued.id, "status": queued.status, "stage": "placer",
        "protocol": spec["mode"], "from": came_from,
        "site": spec["site"],
        "samples": spec["run"]["samples"], "keep": spec["run"]["keep"],
        "runner": runner,
        # Carried with the reply rather than left to the description, so the
        # numbers and the rule for reading them arrive together. A model that
        # has to remember a threshold from a tool description it read forty
        # turns ago is a model that will invent one.
        "thresholds": thresholds,
        "how_to_read": (
            f"prmsd is a predicted deviation in angstroms: under "
            f"{thresholds['good_prmsd']:g} is trustworthy, up to "
            f"{thresholds['fair_prmsd']:g} is acceptable with plddt above "
            f"{thresholds['good_plddt']:g}, and above that the model is saying it "
            f"does not know. `confident` is the share of the ensemble under "
            f"{thresholds['good_prmsd']:g}."),
    }
    if runner == "placer":
        out["free"] = True
        out["where"] = "on this machine — PLACER needs no GPU and no account"
    elif runner == "mock":
        out["placeholder"] = True
        out["warning"] = MOCK_WARNING
    return out


def _as_names(value) -> list:
    """A list of residue or ligand names from a string, a list, or nothing."""
    if value is None or value == "":
        return []
    items = [value] if isinstance(value, str) else list(value)
    return [str(v).strip() for v in items if str(v).strip()]


def _chains(value) -> list | None:
    """A chain list from a string, a list, or nothing meaning all of them."""
    if value is None or value == "":
        return None
    items = [value] if isinstance(value, str) else list(value)
    out = [str(c).strip()[:1] for c in items if str(c).strip()]
    return out or None


# ------------------------------------------------------ predicting a complex


def _predict_options(context: ToolContext, args: dict) -> dict:
    """The tool's arguments as the one options object every builder takes."""
    out: dict = {}
    for name, key in (("chains", "chains"), ("binder", "binder"), ("cyclic", "cyclic"),
                      ("samples", "samples"), ("recycles", "recycles"), ("steps", "steps"),
                      ("seed", "seed"), ("smiles", "smiles"), ("mutate", "mutate"),
                      ("group", "group")):
        if args.get(name) not in (None, "", [], {}):
            out[key] = args[name]
    if args.get("recycles") == 0:
        out["recycles"] = 0
    if args.get("potentials"):
        out["potentials"] = True
    if args.get("ligands") is False:
        out["ligands"] = False
    if args.get("with_target") is False:
        out["withTarget"] = False
    if isinstance(args.get("entities"), list) and args["entities"]:
        out["add"] = args["entities"]
    if args.get("pocket") not in (None, "", []):
        out["pocket"] = {"contacts": args["pocket"],
                         **({"binder": str(args["pocket_chain"])}
                            if args.get("pocket_chain") else {})}
    if isinstance(args.get("msa"), dict):
        out["msa"] = {str(chain): _text(context, _name(name))
                      for chain, name in args["msa"].items()}
    # Boltz-2's two. The structures are read here, as the alignments above are:
    # the tool takes a workspace file name and the spec carries the coordinates,
    # so the job is self-contained by the time it is queued.
    if str(args.get("predictor") or "").strip():
        out["predictor"] = str(args["predictor"]).strip().lower()
    if isinstance(args.get("templates"), list) and args["templates"]:
        templates = []
        for index, entry in enumerate(args["templates"]):
            if not isinstance(entry, dict):
                raise ToolError("every template is an object: {\"file\": \"open.pdb\", "
                                "\"chains\": \"A\"}")
            source = str(entry.get("file") or entry.get("name") or "").strip()
            if not source:
                raise ToolError(f"template {index + 1} needs a workspace `file` to aim at")
            name = _name(source)
            _refuse_placeholder_input(context, name)
            body: dict = {"pdb": _text(context, name), "name": name}
            for key, into in (("chains", "chains"), ("template_chains", "templateChains")):
                if entry.get(key) not in (None, "", []):
                    body[into] = entry[key]
            if entry.get("force"):
                body["force"] = True
                body["threshold"] = entry.get("threshold")
            templates.append(body)
        out["templates"] = templates
    if str(args.get("affinity_binder") or "").strip():
        out["affinity"] = str(args["affinity_binder"]).strip()
    return out


def _predict_runner(context: ToolContext, arguments: dict) -> str:
    """One function, read by the approval gate and by the submission both."""
    asked = str(arguments.get("runner") or "").strip()
    if asked:
        return asked
    if arguments.get("job") is not None:
        job = context.jobs.get(_as_int(arguments.get("job")))
        if job is not None and getattr(context.jobs.runner(str(job.spec.get("model") or "")),
                                       "does_predict", False):
            return str(job.spec["model"])
    wanted = str(getattr(context.config, "runner", "") or "mock")
    if getattr(context.jobs.runner(wanted), "does_predict", True):
        return wanted
    return next((name for name in REAL_RUNNERS if name in context.jobs.runner_names()
                 and getattr(context.jobs.runner(name), "does_predict", False)), wanted)


def _refuse_predict(context: ToolContext, runner: str) -> None:
    """A prediction that is not one, refused before anybody is asked to pay."""
    if runner == "mock" and not dry_run_asked(_goal_of(context)):
        real = [name for name in context.jobs.runner_names() if name in REAL_RUNNERS
                and getattr(context.jobs.runner(name), "does_predict", False)]
        raise ToolError(
            "predicting on `mock` is refused: it returns coordinates with no confidence, "
            "which answers nothing. "
            + (f"Use {' or '.join(f'`{n}`' for n in real)}." if real else
               "No runner here has Boltz-1, so say plainly that this cannot be answered "
               "here: it needs a machine with a GPU."))
    found = context.jobs.runner(runner)
    if found is not None and not getattr(found, "does_predict", True):
        raise ToolError(f"`{runner}` is one model and it is not Boltz-1. Name a runner with a "
                        "GPU, or leave `runner` out.")


# ------------------------------------------------- a mutant and its wild type, as a pair
#
# `predict_structure` with `mutate` is two jobs made the same way, so that the only difference
# between them is the substitution: the same file, chains, samples, recycles and a shared
# non-zero `seed` (seed 0 draws one per job, and a pair that each drew its own is not a
# comparison). The same rules, in the same words, are in web/src/agent/tools.js.

MUTATE_NEEDS_FILE = (
    "`mutate` changes residues of a structure file, so it needs a workspace `file` -- not a "
    "`job`, and not typed `entities` alone. A design a job made: `save_result` it to the "
    "workspace first.")

MUTATE_STRAY = (
    "`baseline` and `baseline_job` say where the wild type of a mutant prediction comes from, "
    "so they belong to `mutate`. Leave them out, or say what to mutate.")

MUTATION_NOT_APPLIED = (
    "the server accepted the job but its answer carries no mutations in `source`, so it did "
    "not apply the substitution: it predates point mutation, and a wild type sent as a mutant "
    "would be compared with itself. No job from this call is left running. Nothing more can be "
    "done from here.")

COMPARE_NO_MUTATIONS = (
    "has no mutations in its source: it is a wild type, or it ran on a server that predates "
    "point mutation. Send a mutant with `predict_structure` and `mutate`.")


def _asked_mutation(args: dict) -> bool:
    return args.get("mutate") not in (None, "", [], {})


def _ask_words(raw) -> str:
    """What was asked, as short words: `A-45 to TRP`, `A:L45W`, a list joined by commas."""
    if isinstance(raw, dict):
        return ", ".join(f"{key} to {value}" for key, value in raw.items())
    if isinstance(raw, (list, tuple)):
        return ", ".join(_ask_words(item) for item in raw)
    return str(raw)


def gpu_jobs_in(name: str, arguments: dict) -> int:
    """How many GPU jobs one call to this tool submits, which is what the campaign's budget counts.

    One, except a wild type and its mutant: two jobs, approved by one click and counted as two.
    Read by agent.py where it adds to `spent.gpu_jobs`, and by the approval text.
    """
    if name == "predict_structure" and isinstance(arguments, dict) and _asked_mutation(arguments):
        return 1 if (arguments.get("baseline_job") is not None
                     or arguments.get("baseline") is False) else 2
    return 1


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _pair_approval(arguments: dict) -> str:
    runner = arguments.get("runner") or "the configured runner"
    what = _ask_words(arguments.get("mutate"))
    if arguments.get("baseline_job") is not None:
        how = (f"1 job, the mutant, made with the settings of job {arguments['baseline_job']}, "
               "whose finished prediction is reused as the wild type")
    elif arguments.get("baseline") is False:
        how = "1 job, the mutant alone: no wild type is sent"
    else:
        samples = int(arguments.get("samples") or MUTANT_SAMPLES)
        how = f"2 jobs of {_plural(samples, 'structure')} each, with the same seed"
    return (f"This predicts the wild type and mutant ({what}) with Boltz-1 on {runner}: {how}, "
            "billed per second of GPU time.")


# What a finished prediction says about how it was made. Read off the job's own answer -- the
# same dict both agents can see, hosted or not -- and not off a spec the page cannot reach: the
# worker's own command line (`--recycling_steps 3 ...`) and the seed it recorded on each design.
_COMMAND = (("recycles", r"--recycling_steps\s+(\d+)"), ("steps", r"--sampling_steps\s+(\d+)"))


def _prediction_facts(state: dict) -> dict:
    designs = state.get("designs") or []
    source = state.get("source") if isinstance(state.get("source"), dict) else {}
    command = str(state.get("command") or "")

    def flag(pattern):
        found = re.search(pattern, command)
        return int(found.group(1)) if found else None

    seed = (designs[0].get("metrics") or {}).get("seed") if designs else None
    return {
        "model": state.get("model") or None, "samples": len(designs),
        "seed": int(seed) if seed is not None else flag(r"--seed\s+(\d+)"),
        "recycles": flag(_COMMAND[0][1]), "steps": flag(_COMMAND[1][1]),
        "potentials": ("--use_potentials" in command) if command else None,
        "file": source.get("file") or None,
    }


def _mutations_of(state: dict) -> list:
    source = state.get("source")
    found = source.get("mutations") if isinstance(source, dict) else None
    return [m for m in found if isinstance(m, dict)] if isinstance(found, list) else []


def _mutations_words(found: list) -> str:
    return ", ".join(f"{m.get('chain', '?')}-{m.get('number', '?')}{m.get('insertion') or ''} "
                     f"{m.get('from', '?')}->{m.get('to', '?')}" for m in found)


def _ranked(state: dict) -> list:
    """The design indexes of a prediction, best first, the way the Mutate panel loads them."""
    designs = state.get("designs") or []

    def rank(index):
        value = (designs[index].get("metrics") or {}).get("rank")
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) \
            else index + 1

    return sorted(range(len(designs)), key=lambda index: (rank(index), index))


def _finished(state: dict, job, role: str) -> None:
    """Refuse a prediction that is not there to read, saying which one it is."""
    status = str(state.get("status") or "")
    if status in ("queued", "running"):
        raise ToolError(f"the {role} job {job} is {status}: `wait_for` it, then ask again")
    if status != "done":
        why = str(state.get("error") or "").strip()
        raise ToolError(f"the {role} job {job} {status or 'has no status'}"
                        + (f": {why[:300]}" if why else "")
                        + ". There is nothing to compare; send it again with `predict_structure`.")
    if state.get("kind") != "predict":
        raise ToolError(f"the {role} job {job} is not a prediction (it is a "
                        f"{state.get('kind') or 'job of an unknown kind'}): `compare_mutant` "
                        "reads the jobs `predict_structure` made")
    if not (state.get("designs") or []):
        raise ToolError(f"the {role} job {job} finished with no structures to read")
    if any((d.get("metrics") or {}).get("placeholder") for d in state["designs"]):
        raise ToolError(f"the {role} job {job} holds placeholder structures from the stand-in "
                        "runner (no model ran), so there is nothing to compare")


def _like_for_like(base: dict, mutant: dict) -> tuple:
    """(what differs, what could not be checked), between two finished predictions' facts."""
    differ, unchecked = [], []
    for key, label in (("model", "model"), ("samples", "samples"), ("seed", "seed"),
                       ("recycles", "recycles"), ("steps", "steps"),
                       ("potentials", "potentials"), ("file", "the structure it was made from")):
        a, b = base.get(key), mutant.get(key)
        if a is None or b is None:
            unchecked.append(label)
        elif a != b:
            differ.append(f"{label} ({a} for the wild type, {b} for the mutant)")
    return differ, unchecked


def _protein_chains_of(text: str) -> list:
    try:
        return sorted(mutate_module.protein_chain_ids(mutate_module.read_structure(text)))
    except (mutate_module.MutateError, ValueError):
        return []


def _protein_chains_of_file(structure, asked) -> list:
    wanted = _chains(asked)
    return sorted(c for c in mutate_module.protein_chain_ids(structure)
                  if wanted is None or c in wanted)


def _check_baseline_job(state: dict, job, args: dict, name: str, structure,
                        first_text: str) -> dict:
    """The settings a mutant must be made with to be compared with this finished wild type.

    Refused by name when the wild type is not finished, is itself mutated, was made from
    another file or other chains, or was made with a setting this call asks to change. What
    is left out is taken from it, so a second mutant needs only `baseline_job`.
    """
    _finished(state, job, "wild-type (`baseline_job`)")
    if _mutations_of(state):
        raise ToolError(f"`baseline_job` {job} itself carries mutations "
                        f"({_mutations_words(_mutations_of(state))}): a wild type is the unmutated "
                        "sequence. Give a prediction made without `mutate`.")
    facts = _prediction_facts(state)
    if facts["file"] is not None and facts["file"] != name:
        raise ToolError(f"`baseline_job` {job} was predicted from `{facts['file']}` and this call "
                        f"mutates `{name}`: not like for like. Give the job made from `{name}`, "
                        "or leave `baseline_job` out to send a new wild type.")
    if _protein_chains_of(first_text) != _protein_chains_of_file(structure, args.get("chains")):
        raise ToolError(f"`baseline_job` {job} has protein chains "
                        f"{', '.join(_protein_chains_of(first_text)) or 'none'} and this call asks "
                        f"for {', '.join(_protein_chains_of_file(structure, args.get('chains')))}: "
                        "not like for like. Give the same `chains`, or leave `baseline_job` out.")
    for key, why in (("seed", "the seed it was made with"), ("recycles", "its recycles"),
                     ("steps", "its steps"), ("potentials", "whether it used potentials")):
        if facts[key] is None:
            raise ToolError(f"`baseline_job` {job} does not record {why}, so a mutant cannot be "
                            "promised the same settings. Leave `baseline_job` out to send a new "
                            "wild type with the mutant.")
    asked = {"samples": args.get("samples"), "seed": args.get("seed"),
             "recycles": args.get("recycles"), "steps": args.get("steps")}
    for key, theirs in asked.items():
        if theirs in (None, "") or (key == "seed" and not int(theirs or 0)):
            continue
        if int(theirs) != facts[key]:
            raise ToolError(f"`baseline_job` {job} was made with {key} {facts[key]} and this call "
                            f"asks for {int(theirs)}: not like for like. Leave `{key}` out to use "
                            f"{facts[key]}, or leave `baseline_job` out to send a new wild type.")
    if args.get("potentials") and not facts["potentials"]:
        raise ToolError(f"`baseline_job` {job} was made without potentials and this call asks "
                        "for them: not like for like. Leave `potentials` out, or leave "
                        "`baseline_job` out to send a new wild type.")
    return facts


def _plan_pair(context: ToolContext, args: dict) -> dict:
    """Everything a mutant (and its wild type) will be sent with, or the refusal.

    Free and certain, so it runs above the approval gate and again in the body: nobody is
    asked to approve a pair whose mutant would be refused, or whose wild type is not one.
    """
    if args.get("job") is not None or not str(args.get("file") or "").strip():
        raise ToolError(MUTATE_NEEDS_FILE)
    name = _name(args.get("file"))
    _refuse_placeholder_input(context, name)
    structure = _mutable_structure(context, name)
    try:
        changes = mutate_module.parse_mutations_for(args["mutate"], structure)
    except mutate_module.MutateError as error:
        raise _mutate_refusal(error) from error
    wanted = {f"{c['chain']}-{c['number']}{c['insertion']}": c["to"] for c in changes}
    words = [f"{c['label']} {c['from']}->{c['to']}" for c in changes]
    reuse = args.get("baseline_job")
    send_baseline = reuse is None and args.get("baseline") is not False
    seed = int(args.get("seed") or 0)
    if reuse is None and not send_baseline and not seed:
        raise ToolError(
            "`baseline: false` sends the mutant alone, and a mutant alone is compared with a wild "
            "type made with the same `seed`: give that seed, or give `baseline_job`.")
    plan = {"name": name, "text": _text(context, name), "wanted": wanted, "words": words,
            "changes": changes, "send_baseline": send_baseline, "reuse": None,
            "jobs": 2 if send_baseline else 1, "group": "",
            "samples": int(args.get("samples") or MUTANT_SAMPLES),
            "seed": seed or secrets.randbelow(2147483646) + 1,
            "recycles": args.get("recycles"), "steps": args.get("steps"),
            "potentials": bool(args.get("potentials"))}
    if reuse is not None:
        job = _job(context, reuse)
        state = job.to_dict()
        order = _ranked(state)
        path = job.design_path(order[0]) if order else None
        first = path.read_text() if path is not None and path.is_file() else ""
        facts = _check_baseline_job(state, job.id, args, name, structure, first)
        plan.update(reuse={"job": job.id, "status": state.get("status")},
                    samples=facts["samples"], seed=facts["seed"], recycles=facts["recycles"],
                    steps=facts["steps"], potentials=facts["potentials"],
                    group=str((state.get("source") or {}).get("group") or ""))
    plan["group"] = plan["group"] or f"mut-{secrets.token_hex(4)}"
    return plan


def _refuse_over_budget(context: ToolContext, jobs: int) -> None:
    """A wild type and its mutant are two GPU jobs: refuse before asking when only one is left."""
    state = getattr(getattr(context, "campaign", None), "state", None) or {}
    limit = int((state.get("budget") or {}).get("gpu_jobs") or 0)
    if limit and jobs > 1:
        left = max(0, limit - int((state.get("spent") or {}).get("gpu_jobs") or 0))
        if jobs > left:
            raise ToolError(
                f"this campaign has {_plural(left, 'GPU job')} left in its budget and a wild type "
                f"and mutant pair takes {jobs}. Raise the budget, or give `baseline_job` (a "
                "finished wild-type prediction made the same way) so that only the mutant is sent.")


def _refuse_mutate_before_asking(context: ToolContext, args: dict) -> None:
    """The refusals of a mutant prediction that are certain and free, above the approval gate.

    Nothing here for a call with no `mutate`, `baseline` or `baseline_job`: the call it was is
    the call it is.
    """
    if not _asked_mutation(args):
        if args.get("baseline") is not None or args.get("baseline_job") is not None:
            raise ToolError(MUTATE_STRAY)
        return
    _refuse_over_budget(context, _plan_pair(context, args)["jobs"])


def _predict_pair(context: ToolContext, args: dict, runner: str) -> dict:
    plan = _plan_pair(context, args)
    settings = {key: value for key, value in args.items()
                if key not in ("mutate", "baseline", "baseline_job", "job", "design")}
    settings.update(samples=plan["samples"], seed=plan["seed"], group=plan["group"])
    for key in ("recycles", "steps"):
        if plan[key] is not None:
            settings[key] = plan[key]
    if plan["potentials"]:
        settings["potentials"] = True
    options = {**_predict_options(context, settings), "model": runner}
    try:
        specs = [validate_spec(build_predict_spec_for_text(
            plan["text"], plan["name"], {**options, "mutate": plan["wanted"]}))]
        if plan["send_baseline"]:
            specs.append(validate_spec(build_predict_spec_for_text(
                plan["text"], plan["name"], dict(options))))
    except (ValueError, TypeError) as error:
        raise ToolError(str(error)) from error
    if not (specs[0].get("source") or {}).get("mutations"):
        raise ToolError(MUTATION_NOT_APPLIED)
    queued: list = []
    try:
        # The mutant first: it is the one a server can refuse for what is in it, and a refused
        # mutant must not leave a wild type spending GPU time on its own.
        for spec in specs:
            queued.append(context.jobs.submit(spec))
    except Exception as error:
        for job in queued:
            context.jobs.cancel(job.id)
        raise ToolError(f"the {'wild type' if queued else 'mutant'} was not sent: "
                        f"{str(error).rstrip('. ')}."
                        + (" The mutant that was queued has been cancelled, so it does not run "
                           "alone." if queued else "")) from error
    spec, mutant = specs[0], queued[0]
    base = (queued[1].id if plan["send_baseline"]
            else (plan["reuse"] or {}).get("job"))
    catalogue = predict_describe_options()
    jobs = [base, mutant.id] if base is not None else [mutant.id]
    out = {
        "stage": "predict", "from": {"file": plan["name"]}, "model": "Boltz-1", "runner": runner,
        "mutated": plan["words"], "group": plan["group"], "seed": plan["seed"],
        "samples": spec["run"]["numDesigns"],
        "mutant": {"job": mutant.id, "status": mutant.status},
        "baseline": ({"job": base, "reused": plan["reuse"] is not None,
                      "status": (plan["reuse"] or {}).get("status") or queued[1].status}
                     if base is not None else None),
        "jobs": jobs,
        "chains": [{"id": c["id"], "type": c["type"],
                    "from": (c.get("from") or {}).get("chain", ""),
                    "length": len(c.get("sequence") or ""),
                    "alignment": bool(c.get("msa"))} for c in spec["chains"]],
        "notes": spec.get("notes") or [], "thresholds": catalogue["thresholds"],
        "how_to_read": (
            "this is a pair made the same way (same seed, chains, samples and recycles), so "
            "that the only difference between them is the substitution. `wait_for` each job, "
            "then `compare_mutant` with `baseline` and `mutant` set to these ids: it reads the "
            "shift against how far two wild-type samples differ. A predicted shift is not a "
            "stability change, an affinity or an effect on function; Boltz-1 moves little for "
            "one substitution, so no shift is expected and is not evidence of no effect."),
        "next": (f"another substitution at these settings: `predict_structure` with `mutate` "
                 f"and `baseline_job` {base} -- one job, not two" if base is not None else
                 "the wild type is not sent: a mutant alone has nothing to be compared with "
                 "until a wild type with this seed is."),
    }
    if any(c["type"] == "protein" and not c.get("msa") for c in spec["chains"]):
        out["no_alignment"] = catalogue["no_msa"]
    if runner == "mock":
        out["placeholder"] = True
        out["warning"] = MOCK_WARNING
    return out


@tool(
    "predict_structure",
    """Predict the structure of a complex (Boltz-1): the only check here that looks at an interface. Costs GPU. Give a `job` and `design`, or a `file`; `chains` / `binder` and `with_target` (or `entities`) say what is predicted together; `smiles` / `ligands` add small molecules; `cyclic`; `pocket` and `pocket_chain` bias the pocket; `msa` for a natural target (a designed protein needs none); `samples`, `recycles`, `steps`, `potentials`, `seed`, `runner`.
Read `reading` first. `target_rmsd` over 4 A = the target was not reproduced = NO EVIDENCE, not a failure. ipTM 0.8 and over is confident, under 0.6 is not, between is the grey zone: say that, never round up. Not an affinity; it does not rank by tightness. Boltz-1 has NO TEMPLATES: a miss on both states of a switch proves nothing; use several `samples`. `predictor` `boltz2` takes `templates` and `affinity_binder`, and has NOT RUN here.
`mutate` (`{"A-45": "TRP"}`, `A:L45W`, a list; needs `file`) predicts the mutant AND its wild type: two jobs, same non-zero `seed`, chains, recycles and `samples` (default 2: one wild-type sample cannot show the predictor's own noise), approved and counted as two. `mutate_residue` `scan` first; `wait_for` both; `compare_mutant`. `baseline_job` reuses a finished unmutated prediction of the same file and settings: one job per extra mutant. Never send the same wild type twice.

Playbook `sequence-and-site-checks`; the former full manual: `tool-manuals-design-reference`.""",
    {
        "type": "object",
        "properties": {
            "job": _job_param("A job whose design to predict"),
            "design": {"type": "integer", "description": "0-based index (default 0)"},
            "with_target": {"type": "boolean",
                            "description": "With `job`: predict it with its target (default "
                                           "true)"},
            "file": {"type": "string", "description": "Instead: a workspace structure"},
            "chains": {"description": "With `file`: which chains. Default all of them.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "binder": {"description": "Which chains are the binder. Known already for a job.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "entities": {"type": "array", "description": "Chains to predict, or to add to `file`",
                         "items": {"type": "object", "properties": {
                             "type": {"type": "string",
                                      "enum": ["protein", "dna", "rna", "ligand"]},
                             "sequence": {"type": "string"},
                             "ccd": {"type": "string",
                                     "description": "A ligand's PDB code, as ATP"},
                             "smiles": {"type": "string"},
                             "id": {"type": "string"},
                             "copies": {"type": "integer"},
                             "cyclic": {"type": "boolean"},
                             "modifications": {"type": "array", "items": {
                                 "type": "object", "properties": {
                                     "position": {"type": "integer"},
                                     "ccd": {"type": "string"}}}},
                         }}},
            "smiles": {"type": "object",
                       "description": "A SMILES for a ligand in `file` whose code is not the "
                                      "PDB's: {\"LIG\": \"CCO\"}"},
            "ligands": {"type": "boolean",
                        "description": "Whether the ligands in the file come too (default true)"},
            "cyclic": {"description": "Chains whose ends are joined",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "msa": {"type": "object",
                    "description": "Alignments: {\"A\": \"target.a3m\"}, workspace files"},
            "pocket": {"description": "Residues to sit against: `A45,A48`",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "pocket_chain": {"type": "string",
                             "description": "Which chain goes in the pocket. Needed only when "
                                            "there is more than one it could be."},
            "samples": {"type": "integer",
                        "description": "Structures to draw (default 1). Several that disagree "
                                       "are the model not knowing."},
            "recycles": {"type": "integer", "description": "Default 3"},
            "steps": {"type": "integer", "description": "Diffusion steps (default 200)"},
            "potentials": {"type": "boolean",
                           "description": "Steer away from clashes and broken chemistry. "
                                          "Slower. For ligands, mostly."},
            "seed": {"type": "integer"},
            "runner": {"type": "string"},
            "predictor": {"type": "string", "enum": ["boltz1", "boltz2"],
                          "description": "Which checkpoint. `boltz1` (default) is what has run "
                                         "here; `boltz2` takes `templates` and "
                                         "`affinity_binder` and has NOT RUN here. Never mix "
                                         "their numbers."},
            "templates": {"type": "array",
                          "description": "boltz2 only: structures to aim at, each {`file`, "
                                         "`chains` (of THIS job), `template_chains` (inside "
                                         "that file)}. How a two-state design is screened: "
                                         "against EACH endpoint, then `templated_on` in "
                                         "`switch_evidence`. A prediction sitting on its own "
                                         "template is the predictor holding its input, not "
                                         "evidence.",
                          "items": {"type": "object", "properties": {
                              "file": {"type": "string"},
                              "chains": {"anyOf": [{"type": "string"},
                                                   {"type": "array",
                                                    "items": {"type": "string"}}]},
                              "template_chains": {"anyOf": [{"type": "string"},
                                                            {"type": "array",
                                                             "items": {"type": "string"}}]},
                              "force": {"type": "boolean"},
                              "threshold": {"type": "number"}}}},
            "affinity_binder": {"type": "string",
                                "description": "boltz2 only: ONE small-molecule ligand chain to "
                                               "predict an affinity for (log10 IC50 in uM, "
                                               "lower tighter). NOT an interface affinity. "
                                               "Refused for a protein chain, a bare ion, or a "
                                               "second ligand."},
            "mutate": {"description": "Residues to change, predicted beside the wild type: "
                                      "`{\"A-45\": \"TRP\"}`, `\"A:L45W\"` or a list. Needs `file`.",
                       "anyOf": [{"type": "object"}, {"type": "string"},
                                 {"type": "array", "items": {"anyOf": [{"type": "object"},
                                                                        {"type": "string"}]}}]},
            "baseline": {"type": "boolean",
                         "description": "With `mutate`: also predict the wild type (default "
                                        "true). False sends the mutant alone and needs `seed`."},
            "baseline_job": _job_param("With `mutate`: a finished unmutated prediction of this "
                                       "file, reused as the wild type; its settings are checked"),
        },
    },
    cost="gpu",
)
def predict_structure(context: ToolContext, args: dict) -> dict:
    runner = _predict_runner(context, args)
    _refuse_predict(context, runner)
    if _asked_mutation(args):
        return _predict_pair(context, args, runner)
    options = {**_predict_options(context, args), "model": runner}
    source = str(args.get("file") or "").strip()
    try:
        if args.get("job") is not None:
            job = _job(context, args.get("job"))
            index = int(args.get("design") or 0)
            spec = build_predict_spec(job, index, options)
            came_from = {"job": job.id, "design": index}
        elif source:
            name = _name(source)
            _refuse_placeholder_input(context, name)
            spec = build_predict_spec_for_text(_text(context, name), name, options)
            came_from = {"file": name}
        elif options.get("add"):
            spec = build_predict_spec_for_entities(options.pop("add"), "typed", options)
            came_from = {"typed": True}
        else:
            raise ToolError("say what to predict: a `job` and `design`, a workspace `file`, "
                            "or `entities`")
        spec = validate_spec(spec)
        queued = context.jobs.submit(spec)
    except (ValueError, TypeError) as error:
        raise ToolError(str(error)) from error
    catalogue = predict_describe_options()
    out = {
        "job": queued.id, "status": queued.status, "stage": "predict", "from": came_from,
        "model": BOLTZ_LABELS.get(spec.get("predictor"), "Boltz-1"), "runner": runner,
        "chains": [{"id": c["id"], "type": c["type"],
                    "from": (c.get("from") or {}).get("chain", ""),
                    "length": len(c.get("sequence") or ""),
                    "alignment": bool(c.get("msa"))} for c in spec["chains"]],
        "binder": spec.get("binder") or [], "notes": spec.get("notes") or [],
        "samples": spec["run"]["numDesigns"], "thresholds": catalogue["thresholds"],
        "how_to_read": "read `reading` on each design first. target_rmsd over 4 means no "
                       "evidence either way; ipTM 0.8 and over is confident, under 0.6 is not, "
                       "between is neither; none of it is an affinity.",
    }
    if any(c["type"] == "protein" and not c.get("msa") for c in spec["chains"]):
        out["no_alignment"] = catalogue["no_msa"]
    if spec.get("templates"):
        out["templates"] = [{"name": t.get("name"), "chains": t.get("chains") or "all protein",
                             "force": bool(t.get("force"))} for t in spec["templates"]]
        out["how_to_read_templates"] = (
            "the prediction was TOLD to aim at these, so landing on one is partly the template "
            "coming back. What is evidence is the comparison: the same sequence templated on "
            "the other state, and a decoy sequence templated the same way. `switch_evidence` "
            "takes `templated_on` on each prediction and still scores the worse state.")
    if spec.get("affinity"):
        out["affinity_binder"] = spec["affinity"]["binder"]
        out["how_to_read_affinity"] = (
            "log10 IC50 in uM, lower is tighter, from a second checkpoint (boltz2_aff.ckpt). "
            "One small molecule against one protein: NOT an interface affinity, not comparable "
            "with anything else here, and no experiment behind it.")
    if spec.get("predictor") == "boltz2":
        out["unverified"] = ("Boltz-2 has not run on hardware in this deployment. Report a "
                             "first result as a first result.")
    if runner == "mock":
        out["placeholder"] = True
        out["warning"] = MOCK_WARNING
    return out


# ----------------------------------------------------- reading a mutant against its wild type


def _moved_rows(rows: list) -> list:
    return [{key: row.get(key) for key in ("label", "name", "ca", "sidechain", "floor",
                                           "site_distance")} for row in rows[:SHIFT_MOVED_SHOWN]]


def _shift_reply(result: dict) -> dict:
    """The comparison, cut to what a model can read: no per-residue table, no paint values.

    The rows that moved are capped, with the count of all of them; the limits are always in.
    """
    summary, moved, noise, core = result["summary"], result["moved"], result["noise"], result["core"]
    th = result["thresholds"]
    return {
        "verdict": result["verdict"],
        "mutated": summary["sites"],
        "samples": {"baseline": summary["baseline_samples"], "mutant": summary["mutant_samples"]},
        "basis": summary["basis"],
        "core": {"residues": core["core_residues"], "rmsd": core["core_rmsd"],
                 "candidates": core["candidates"], "fraction": core["fraction"]},
        "noise": ({"wild_type_samples": noise["samples"], "spread_median": noise["spread_median"],
                   "spread_max": noise["spread_max"], "floor_median": summary["floor_median"],
                   "floor_max": summary["floor_max"]} if noise else None),
        "largest": summary["max_ca_shift"],
        "moved": {"local": _moved_rows(moved["local"]), "local_total": len(moved["local"]),
                  "distal": _moved_rows(moved["distal"]), "distal_total": len(moved["distal"]),
                  "shown_each": SHIFT_MOVED_SHOWN, "note": moved["note"]},
        "paired": {"residues": result["pairing"]["paired"],
                   "fraction": result["pairing"]["fraction"]},
        "thresholds": {key: th[key] for key in ("shell", "core_cutoff_floor", "core_cutoff_k",
                                                "min_core", "noise_k", "noise_min",
                                                "uncalibrated_shift",
                                                "uncalibrated_sidechain_shift")},
        "warnings": result["warnings"],
        "limits": shift_module.LIMITS,
        "how_to_read": COMPARE_READING,
    }


@tool(
    "compare_mutant",
    """Read a mutant prediction against its wild type: what moved after superposing on the part that held still, against how far two wild-type samples differ. Free. `baseline` and `mutant` are the finished jobs `predict_structure` with `mutate` returned; all samples of each are used, best first, and the changed residues are read from the mutant job. Refused by name: an unfinished or failed job, a mutant with no mutations in its source, a baseline that has some, a pair that differs in model, samples, seed, recycles, steps, chains or input file.
Read `verdict` with `limits`. A predicted shift is not a change in stability, an affinity or an effect on function. Boltz-1 moves little for one substitution: no shift is expected and is NOT evidence of no effect. One wild-type sample cannot show the noise floor (`noise` null). A shift beyond noise is something to check, not a finding.""",
    {
        "type": "object",
        "properties": {
            "baseline": _job_param("The finished wild-type prediction"),
            "mutant": _job_param("The finished mutant prediction"),
        },
        "required": ["baseline", "mutant"],
    },
)
def compare_mutant(context: ToolContext, args: dict) -> dict:
    if args.get("baseline") is None or args.get("mutant") is None:
        raise ToolError("say which two jobs: `baseline` (the wild type) and `mutant`, both "
                        "finished predictions")
    base_job, mutant_job = _job(context, args["baseline"]), _job(context, args["mutant"])
    if base_job.id == mutant_job.id:
        raise ToolError(f"`baseline` and `mutant` are both job {base_job.id}: a prediction "
                        "cannot be compared with itself")
    base, mutant = base_job.to_dict(), mutant_job.to_dict()
    _finished(base, base_job.id, "wild-type")
    _finished(mutant, mutant_job.id, "mutant")
    sites = _mutations_of(mutant)
    if not sites:
        raise ToolError(f"the mutant job {mutant_job.id} {COMPARE_NO_MUTATIONS}")
    if _mutations_of(base):
        raise ToolError(f"the wild-type job {base_job.id} itself carries mutations "
                        f"({_mutations_words(_mutations_of(base))}): a wild type is the unmutated "
                        "sequence. Give a prediction made without `mutate`.")
    differ, unchecked = _like_for_like(_prediction_facts(base), _prediction_facts(mutant))
    if differ:
        raise ToolError(f"not like for like: the wild type (job {base_job.id}) and the mutant "
                        f"(job {mutant_job.id}) differ in {'; '.join(differ)}. A shift between "
                        "predictions made differently is that difference and not the "
                        "substitution. Send the pair again with `predict_structure` and "
                        "`mutate`, which gives both the same settings.")

    def texts(job, state):
        out = []
        for index in _ranked(state):
            path = job.design_path(index)
            if path is None or not path.is_file():
                raise ToolError(f"job {job.id} has no design {index}")
            out.append(path.read_text())
        return out

    wild, changed = texts(base_job, base), texts(mutant_job, mutant)
    chains = (_protein_chains_of(wild[0]), _protein_chains_of(changed[0]))
    if chains[0] != chains[1]:
        raise ToolError(f"not like for like: the wild type (job {base_job.id}) has protein chains "
                        f"{', '.join(chains[0]) or 'none'} and the mutant (job {mutant_job.id}) "
                        f"{', '.join(chains[1]) or 'none'}. Send the pair again with "
                        "`predict_structure` and `mutate`.")
    try:
        result = shift_module.compare_mutant({
            "baseline": wild, "mutant": changed,
            "mutated": [{"chain": m.get("chain"), "number": m.get("number"),
                         "insertion": m.get("insertion") or ""} for m in sites]})
    except shift_module.ShiftError as error:
        raise ToolError(f"not compared: {error}") from error
    out = _shift_reply(result)
    out.update(jobs={"baseline": {"job": base_job.id, "samples": len(wild)},
                     "mutant": {"job": mutant_job.id, "samples": len(changed)}},
               unchecked=unchecked)
    if unchecked:
        out["unchecked_note"] = (
            f"the jobs do not record {', '.join(unchecked)}, so these were not compared: say so "
            "rather than calling the pair identical in them.")
    return out


# ----------------------------------------------------------------- the queue


# ------------------------------------------------------------------- docking

# The settings a dock takes, and what the runner calls each. One table, read by
# the tool and by the dry run inside it, and checked against the worker's own by
# tools/check_agent.py so a setting cannot be offered that nothing reads.
DOCK_SETTINGS = {
    "num_docks": "keep", "table": "table", "beam": "beam", "apart": "redundancy",
    "clash": "clash", "radius": "radius", "slide": "axial", "flat": "flat",
    "lie_flat": "flatness", "max_height": "maxDeltaH", "max_trim": "maxTrim",
    "trim_ends": "trimEnds", "termini_within": "terminiDistance", "score_ss": "scoreSs",
    "several": "summary", "function": "function", "leave_out": "ignoredAas",
    "keep_clashes": "keepClashes", "contact_weight": "weightContacts",
    "pair_weight": "weightRpx",
}


def _dock_runner(context: ToolContext, arguments: dict) -> str:
    """One function, read by the approval gate and by the submission both."""
    asked = str(arguments.get("runner") or "").strip()
    return asked or dock_runner(context.jobs, context.config)


# RPXDock runs on this machine's own processor, so a dock there costs electricity.
FREE_DOCK_RUNNERS = ("mock", "rpxdock")


def _free_dock(context: ToolContext, arguments: dict) -> bool:
    return bool(arguments.get("dry_run")) or _dock_runner(context, arguments) in FREE_DOCK_RUNNERS


def _dock_components(arguments: dict) -> list:
    rows = arguments.get("components")
    if not isinstance(rows, list) or not rows:
        raise ToolError("`components` is a list of one, two or three parts, each a workspace "
                        "`file` or a `job` and `design`")
    if any(not isinstance(row, dict) for row in rows):
        raise ToolError("every component is an object: {\"file\": \"ring.pdb\"} or "
                        "{\"job\": 8, \"design\": 0}")
    return rows


def _refuse_dock(context: ToolContext, arguments: dict) -> None:
    """A dock that is not one, refused before anybody is asked to pay."""
    for row in _dock_components(arguments):
        if row.get("file"):
            _refuse_placeholder_input(context, str(row["file"]))
    if arguments.get("dry_run"):
        return
    runner = _dock_runner(context, arguments)
    if runner == "mock" and not dry_run_asked(_goal_of(context)):
        raise ToolError(
            "docking on `mock` is refused: it hands the parts back where they were, which is "
            "not a dock. Nothing here has RPXDock, so say plainly that this cannot be answered "
            "here. Unlike the design models it needs no GPU and no account: "
            "`python3 proteincad/colab_worker.py setup --only rpxdock` installs it in a couple "
            "of minutes. `dry_run` still works, and checks the request.")
    found = context.jobs.runner(runner)
    if found is not None and not getattr(found, "does_dock", True):
        raise ToolError(f"`{runner}` is one model and it is not RPXDock. Leave `runner` out.")


# Said where one is published, because that is where it stops being working-out.
DOCK_IS_A_SHAPE = (
    "this is a dock: the parts as they were handed in, placed. No sequence has been chosen for "
    "the surfaces that now face each other, so nothing here says they would. `fold_design` on "
    "the same job and design chooses one. Say which of the two this is.")


@tool(
    "dock_guide",
    """The manual for docking with RPXDock, a section at a time: when to dock
rather than design, how each architecture is written and what it needs, how a
component is given, every setting, which score table can see which proteins, what
each number means and what it does not, what to do with a dock, what each error
is, and worked calls. Free. Read `overview` and `components` before your first
dock.""",
    {
        "type": "object",
        "properties": {
            "topic": {"type": "string", "enum": DOCK_TOPICS,
                      "description": "Which section. Leave it out for `overview` and the "
                                     "list."},
        },
    },
)
def dock_guide(context: ToolContext, args: dict) -> dict:
    sections = rfd3_sections(DOCK_GUIDE_FILE)
    topic = str(args.get("topic") or "overview").strip().lower()
    if topic not in sections:
        raise ToolError(f"no section called {topic!r}. There are: {', '.join(sections)}")
    return {"topic": topic, "text": sections[topic],
            "topics": [name for name in sections if name != topic]}


@tool(
    "dock_structures",
    """Fit proteins you already have together into a symmetric arrangement (RPXDock): a ring from a monomer (`architecture`), a ring onto an axle (`AXLE_1_3_8`), axle copies packed into a ring's hole (`PLUG_C3`), a cage, a sheet, one protein against another. `components` are the files; `dry_run: true` first, always: free, and says which ring it found in each component (an oligomer must be given whole, and a PDB entry often is not). The manual is the `dock_guide` tool: read `overview` and `components` first.
A DOCK IS A SHAPE, NOT A DESIGN: its score is not an energy and compares docks of the same parts only; a runner-up within 10% means several arrangements fit: report that. The tables see helices only: near-zero `helix` on a component means nothing to score, not "cannot assemble". Then `fold_design(job, design)` designs the new interface. No GPU; free where RPXDock is installed. Its settings are the parameters below.

Playbook `sequence-and-site-checks`; the former full manual: `tool-manuals-design-reference`.""",
    {
        "type": "object",
        "properties": {
            "architecture": {"type": "string",
                             "description": "C5, C3STACK, ASYM, AXLE_3, AXLE_1_3_8, PLUG_C3, "
                                            "D3_3, D3_2, D32, T3, T32, O43, I53, O432, P6_32, "
                                            "SCORE ... see dock_guide `architectures`"},
            "components": {
                "type": "array",
                "description": "One, two or three parts, in the architecture's order",
                "items": {"type": "object", "properties": {
                    "file": {"type": "string", "description": "A workspace structure"},
                    "job": _job_param("Or a job ..."),
                    "design": {"type": "integer", "description": "... and which of its designs "
                                                                 "(default 0)"},
                    "chains": {"type": "string",
                               "description": "Which chains, as `ABC`. Default all the protein."},
                    "site": {"description": "Residues that may be in the interface: "
                                            "`A10-40,A55`. Default all of them.",
                             "anyOf": [{"type": "string"},
                                       {"type": "array", "items": {"type": "string"}}]},
                    "flip": {"type": "boolean",
                             "description": "False keeps this end up (default true: try both)"},
                    "aligned": {"type": "boolean",
                                "description": "These chains are one unit of the oligomer and "
                                               "its axis is already z through the origin"},
                }}},
            "dry_run": {"type": "boolean",
                        "description": "Check it and say what was understood; run nothing. "
                                       "Free."},
            "num_docks": {"type": "integer", "description": f"Default {DOCK_KEEP}, at most 32"},
            "table": {"type": "string", "enum": list(RPXDOCK_TABLES),
                      "description": "Which residue pairs score. ilv_h and ailv_h see helices "
                                     "only; afilmv_ehl sees everything and needs about 28 GB."},
            "beam": {"type": "integer", "description": "Default 100000. More finds more."},
            "apart": {"type": "number", "description": "Angstroms two docks must differ by (3)"},
            "clash": {"type": "string", "enum": ["auto", "lenient", "strict", "upstream"]},
            "radius": {"type": "string",
                       "description": "Cages, dihedrals, sheets: `30-80`, or one per component "
                                      "`30-60,40-80`"},
            "slide": {"type": "string",
                      "description": "Axle: centre-to-centre along the axis, `-30-30`"},
            "flat": {"type": "boolean", "description": "Ring: keep the protein upright"},
            "lie_flat": {"type": "number",
                         "description": "Ring: largest cosine of long axis to ring axis"},
            "max_height": {"type": "number"},
            "max_trim": {"type": "integer", "description": "Ring: residues that may be cut"},
            "trim_ends": {"type": "string", "enum": ["NC", "N", "C"]},
            "termini_within": {"type": "number",
                               "description": "Keep docks with an N and a C terminus this close"},
            "score_ss": {"type": "string", "enum": ["EHL", "H", "E", "EH", "HL"]},
            "several": {"type": "string", "enum": ["min", "mean", "median", "sum", "max"],
                        "description": "With several new interfaces, which is the score"},
            "function": {"type": "string",
                         "enum": ["stnd", "mean", "median", "lin", "exp", "sasa_priority"]},
            "leave_out": {"type": "string", "description": "Residue types that take no part (CGP)"},
            "contact_weight": {"type": "number"},
            "pair_weight": {"type": "number"},
            "keep_clashes": {"type": "boolean"},
            "runner": {"type": "string"},
        },
        "required": ["architecture", "components"],
    },
    cost="gpu",
    free_when=_free_dock,
)
def dock_structures(context: ToolContext, args: dict) -> dict:
    _refuse_dock(context, args)
    runner = _dock_runner(context, args)
    settings = {key: args[name] for name, key in DOCK_SETTINGS.items()
                if args.get(name) not in (None, "")}
    bodies, came_from = [], []
    for row in _dock_components(args):
        body = {key: row[key] for key in ("chains", "flip", "aligned") if row.get(key) is not None}
        if row.get("site") not in (None, "", []):
            body["allowed"] = row["site"]
        if row.get("job") is not None:
            job = _job(context, row.get("job"))
            body.update(job=job.id, design=int(row.get("design") or 0))
            came_from.append({"job": job.id, "design": body["design"]})
        elif row.get("file"):
            name = _name(row["file"])
            body.update(pdb=_text(context, name), name=name)
            came_from.append({"file": name})
        else:
            raise ToolError("every component needs a `file`, or a `job` and `design`")
        bodies.append(body)
    try:
        spec = validate_spec(build_dock_spec(
            args.get("architecture"), bodies, {**settings, "model": runner},
            design=context.jobs.get))
        understood = {
            "architecture": spec["architecture"], "protocol": spec["mode"],
            "components": spec["components_read"], "notes": spec["notes"],
            "from": came_from, "runner": runner,
            "settings": {name: spec["run"][key] for name, key in DOCK_SETTINGS.items()},
            "how_to_read": DOCK_READING,
        }
        if args.get("dry_run"):
            return {"dry_run": True, "would_run": True, **understood}
        queued = context.jobs.submit(spec)
    except (ValueError, TypeError) as error:
        raise ToolError(str(error)) from error
    out = {"job": queued.id, "status": queued.status, "stage": "dock", **understood}
    if runner == "mock":
        out["placeholder"] = True
        out["warning"] = MOCK_WARNING
    return out


@tool(
    "job_status",
    """Where a design job has got to: its status, how many designs are done, the
command the runner built, and the metrics on each result. Call it once; use
wait_for rather than calling it in a loop.""",
    {"type": "object", "properties": {"job": _job_param()}, "required": ["job"]},
)
def job_status(context: ToolContext, args: dict) -> dict:
    return _job(context, args.get("job")).to_dict()


@tool(
    "list_jobs",
    """Every design job this server has, newest first, with status and metrics.""",
    {"type": "object", "properties": {"limit": {"type": "integer"}}},
)
def list_jobs(context: ToolContext, args: dict) -> dict:
    limit = max(1, min(int(args.get("limit") or 10), 40))
    return {"jobs": [job.to_dict() for job in context.jobs.list(limit)]}


@tool(
    "cancel_job",
    """Stop a running or queued design job. Does not delete what it already
produced.""",
    {"type": "object", "properties": {"job": _job_param()}, "required": ["job"]},
)
def cancel_job(context: ToolContext, args: dict) -> dict:
    job = _job(context, args.get("job"))
    context.jobs.cancel(job.id)
    return job.to_dict()


_PACE = re.compile(r"design (\d+) of (\d+): step (\d+) of (\d+)")


def _pace(context: ToolContext, state: dict) -> dict:
    """How fast a running job is actually going, and where that lands it.

    An estimate made before submitting assumes a healthy machine. One job in
    the campaign this was written for ran twelve times slower than that and
    nothing said so: it sat at `step 16 of 50` for eighty-one minutes, and the
    only way to know it was never going to finish was to notice that the step
    counter had barely moved. The counter is already in the stage line, so the
    rate is free -- and a rate is the one thing that distinguishes a big job
    from a stuck one.
    """
    found = _PACE.search(str(state.get("stage") or ""))
    elapsed = float(state.get("elapsed") or 0)
    if not found or elapsed <= 0:
        return {}
    design, designs, step, steps = (int(found.group(i)) for i in (1, 2, 3, 4))
    done = (design - 1) * steps + step
    left = max(0, designs * steps - done)
    working = elapsed - LOAD_SECONDS
    if done < 1 or working <= 0:
        return {}

    rate = working / done
    remaining = left * rate
    limit = int(getattr(context.config, "gpu_job_seconds", 3600) or 3600)
    pace = {
        "seconds_per_step": round(rate, 1),
        "steps_done": done,
        "steps_left": left,
        "projected_total": minutes(elapsed + remaining),
        "gpu_limit": minutes(limit),
    }
    # The length is not a field on the job, but the contig in the command it
    # ran is the same number the estimate was made from.
    contig = re.search(r"contigmap\.contigs=\[(\d+)-\d+\]", str(state.get("command") or ""))
    expected = seconds_per_step(int(contig.group(1))) if contig else 0.0
    if elapsed + remaining > limit:
        pace["warning"] = (
            f"at {rate:.0f} s/step this needs about {minutes(elapsed + remaining)} in "
            f"total and the worker stops it at {minutes(limit)}, so it will be killed "
            f"with nothing to show. Cancel it now and resubmit smaller -- waiting "
            "costs the same hour and returns nothing.")
    elif expected and rate > 4 * expected:
        pace["warning"] = (
            f"{rate:.0f} s/step is far slower than the {expected:.0f} s/step this size "
            "should take, which usually means the job landed on a machine without a "
            "working GPU. It may still finish; watch whether the rate improves.")
    return pace


@tool(
    "wait_for",
    """Wait for a job or a scan to finish, up to `seconds`, and return its final
state. This is how to follow work that takes minutes without burning turns
polling: call it, and if it comes back still running, call it again. Cancelling
the campaign interrupts it.""",
    {
        "type": "object",
        "properties": {
            "job": _job_param(),
            "scan": {"type": "string"},
            "seconds": {"type": "integer",
                        "description": "How long to wait, up to 900 (default 300)"},
        },
    },
)
def wait_for(context: ToolContext, args: dict) -> dict:
    seconds = max(5, min(int(args.get("seconds") or 300), 900))
    deadline = time.time() + seconds
    poll = 3.0

    if args.get("job") is not None:
        job = _job(context, args.get("job"))
        while time.time() < deadline:
            if getattr(context.campaign, "cancelled", False):
                return {"waited": True, "interrupted": "the campaign was stopped",
                        **job.to_dict()}
            if job.status in ("done", "failed", "cancelled"):
                return {"finished": True, **job.to_dict()}
            time.sleep(poll)
        state = job.to_dict()
        return {"finished": False, "waited_seconds": seconds,
                "note": "still running -- call wait_for again",
                **_pace(context, state), **state}

    scan_id = str(args.get("scan") or "").strip()
    if not scan_id:
        raise ToolError("say which job or which scan to wait for")
    while time.time() < deadline:
        if getattr(context.campaign, "cancelled", False):
            return {"waited": True, "interrupted": "the campaign was stopped",
                    **context.scans.status(scan_id)}
        state = context.scans.status(scan_id)
        if not state.get("exists"):
            raise ToolError(f"no scan {scan_id}")
        if state["status"] in ("done", "failed", "cancelled"):
            return {"finished": True, **_scan_reply(state)}
        time.sleep(poll)
    return {"finished": False, "waited_seconds": seconds,
            "note": "still running -- call wait_for again",
            **_scan_reply(context.scans.status(scan_id))}


@tool(
    "save_result",
    """Publish something as a result, where the person who asked can download
it. Give either a design out of a job (`job`, `design`) or any file you have
built in the workspace (`file`) -- an assembled complex, a ring, a crop.

Anything you would stand behind belongs here, with a name that says what it is.
A file left in the workspace is working-out: you can see it, the person cannot.
If your answer refers to a structure, save it first and put the download path
in the answer.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string",
                     "description": "A workspace file to publish, e.g. a ring from "
                                    "make_ring"},
            "job": _job_param("Or a design job to take a result from"),
            "design": {"type": "integer", "description": "0-based index (default 0)"},
            "name": {"type": "string", "description": "File name for the download, .pdb"},
            "note": {"type": "string", "description": "One line on what this is and why"},
        },
    },
)
def save_result(context: ToolContext, args: dict) -> dict:
    note = str(args.get("note") or "")

    # A workspace file. The step that was missing: everything the agent builds
    # itself -- a ring, an assembled complex, a crop -- lived only in the
    # workspace, so the one artifact that mattered was the one nobody could
    # download.
    asked_file = str(args.get("file") or "").strip()
    if asked_file:
        source = _name(asked_file)
        text = _text(context, source)
        wanted = _name(args.get("name") or source)
        if not wanted.lower().endswith((".pdb", ".cif")):
            wanted += ".pdb"
        if mock_design.is_placeholder(text) and not dry_run_asked(_goal_of(context)):
            raise ToolError(
                f"`{source}` is placeholder geometry, and this campaign asked for a "
                "real protein, so it is not published as a result. The person cannot "
                "tell a mock backbone from a design by looking at it, which is what "
                "makes publishing one worse than publishing nothing. Say in your "
                "answer what you could not build and why the real model could not "
                "build it.")
        summary = headless.summary(text, name=wanted) if headless.available()[0] else {}
        saved = context.campaign.add_artifact(wanted, text, {
            "source": source, "note": note,
            "atoms": summary.get("atoms"),
            "metrics": {"chains": summary.get("chain_count"),
                        "residues": summary.get("residues")} if summary else {},
        })
        out = {"artifact": saved["name"], "download": saved["download"],
               "atoms": saved.get("atoms"),
               "note": "the person can download this from the Agent panel"}
        if mock_design.is_placeholder(text):
            out["placeholder"] = True
            out["warning"] = (
                "this artifact is placeholder geometry, or was built out of it. "
                "Publishing it is fine as working-out, but the answer that cites it "
                "must say so in its own words -- not as a caveat at the end.")
        return out

    if args.get("job") is None:
        raise ToolError("say what to save: a workspace `file`, or a `job` and `design`")

    job = _job(context, args.get("job"))
    index = int(args.get("design") or 0)
    path = job.design_path(index)
    if path is None or not path.is_file():
        raise ToolError(f"job {job.id} has no design {index}")

    record = job.designs[index]
    if job.spec.get("model") == "mock" and not dry_run_asked(_goal_of(context)):
        raise ToolError(
            f"job {job.id} ran on `mock`, so its designs are placeholder geometry and "
            "this campaign asked for a real protein. Publishing one as a result is "
            "refused. Say what you could not build and why.")
    wanted = _name(args.get("name") or f"job{job.id}-{record['name']}.pdb")
    if not wanted.lower().endswith((".pdb", ".cif")):
        wanted += ".pdb"
    saved = context.campaign.add_artifact(
        wanted, path.read_text(),
        {"job": job.id, "design": index, "metrics": record.get("metrics", {}),
         "atoms": record.get("atoms"), "note": note,
         "runner": job.spec.get("model", ""), "mode": job.spec.get("mode", "")})
    out = {"artifact": saved["name"], "download": saved["download"],
           "metrics": record.get("metrics", {}),
           "note": "the person can download this from the Agent panel"}
    unfolded = record.get("metrics", {}).get("folded") is False
    chose = record.get("metrics", {}).get("sequencer")
    if chose == "ligandmpnn":
        out["how_to_read"] = LIGANDMPNN_READING
    elif chose == "dynamicmpnn":
        out["how_to_read"] = DYNAMICMPNN_READING
    source = (job.spec.get("source") or {}).get("file") or ""
    note_text = _placeholder_note(context, source) if source else ""
    if job.spec.get("model") == "mock":
        out["placeholder"] = True
        out["warning"] = MOCK_WARNING
    elif note_text:
        out["placeholder"] = True
        out["warning"] = note_text
    elif (job.spec.get("kind") or "") == "dock":
        out["warning"] = DOCK_IS_A_SHAPE
    elif unfolded:
        # A sequence threaded onto the input backbone, not a predicted fold:
        # every metric here describes the backbone that went in.
        out["warning"] = (
            "no structure was predicted for this sequence (`folded: false`), so the "
            "coordinates are the input backbone with new residue names on it and the "
            "contact count measures the input, not a fold. It is a candidate "
            "sequence, not a validated design.")
    return out


# Said where a DynamicMPNN design is handed over. Shorter than LigandMPNN's
# below, because most of what there is to say is that there is nothing to read:
# the honest reading of a design with no score is a warning about which numbers
# beside it came from somewhere else. The same sentence as DYNAMICMPNN_READING in
# web/src/agent/tools.js, and `check_dynamicmpnn.py` holds the two to each other.
# It is FIRST for a reason that is not taste: `check_agent.mjs` reads the
# LigandMPNN sentence by slicing from its name to the next blank run, so anything
# inserted after it is read as part of it.
DYNAMICMPNN_READING = (
    "the sequence was chosen by DynamicMPNN from the conformations in `state_chains`, which it "
    "was shown as separate structures rather than as tied chains of one file. There is no score "
    "on it: no `mpnn_score`, no confidence, and the designs are in the order they were sampled "
    "and not best first, because its sampler writes sequences and lengths and nothing else. Any "
    "number beside this design came from another model -- `preference` is ProteinMPNN's, scored "
    "against each state with the design's own shuffled sequence as the control -- so name the "
    "model and the control whenever you quote one. `reproducible` is false: there is no seed "
    "argument, so running this job again gives different sequences.")


# Said where a LigandMPNN design is handed over, because the numbers on it are
# easy to read as more than they are. One constant; the browser agent has the same
# sentence and a check holds the two to each other.
LIGANDMPNN_READING = (
    "the sequence was chosen by LigandMPNN with the ligands, ions and nucleic acid in the "
    "file in view. `mpnn_confidence` and `ligand_confidence` (0 to 1, the second over the "
    "residues at the ligand) are the model's own confidence in the sequence it chose: not a "
    "fold check, not an affinity, and not comparable with ProteinMPNN's `mpnn_score`. "
    "`ligand_bound_residues` were bonded to a ligand and kept as they were.")

# ----------------------------------------------------------------- the machine


@tool(
    "gpu_status",
    """Whether this deployment has a GPU instance of its own, what state it is
in, which card it is, and when it will turn itself off. Read this before
starting anything: if it is already running, a design job needs no approval to
start it.

On the hosted deployment the answer also carries `gpus` -- every instance type
the Start button offers, with its hourly price and, in `cannot_run`, the
engines that card is too old for -- and `gpu_cannot_run`, the same thing for
the machine that is running now. Check it before planning a run: an engine
listed there will not start on this machine however many times it is
submitted, and the fix is a person retiring the machine and starting a
different card, which is not something to retry around.

It also carries `cpu` where the deployment has a second, cardless machine:
its state, the sizes it offers and what is running. That machine runs stage
three and nothing else, and `cpu_start` is the one machine you may start
yourself. Site scores are queued to it automatically when one is up, so
reading this is about knowing where a score will run, not about having to
arrange it.""",
    {"type": "object", "properties": {}},
)
def gpu_status(context: ToolContext, args: dict) -> dict:
    machine = gpu_machine(context.jobs.runners)
    if machine is None:
        return {"configured": False,
                "note": "no GPU instance is configured here. Design jobs can still go to a "
                        "`remote` endpoint if one is set, or to `mock` for free."}
    return machine.status()


@tool(
    "gpu_start",
    """Wake the GPU instance now, rather than waiting for a job to do it. Worth
it when you know a run is coming: booting takes a couple of minutes, and that
minute is better spent while you are still setting the job up. Costs money from
the moment it starts.""",
    {"type": "object", "properties": {}},
    cost="gpu",
)
def gpu_start(context: ToolContext, args: dict) -> dict:
    machine = _machine(context)
    machine.start_soon()
    return machine.status()


# Why there is nothing to start on a copy running on somebody's own computer.
# Hoisted above the approval gate below, for the same reason the mock refusals
# are: being asked to approve spending on a tool that is going to refuse
# whatever the answer teaches people to approve without reading.
NO_CPU_MACHINE_HERE = (
    "this deployment has no cardless machine to start, and does not need one: "
    "PLACER runs here, on this computer, through the `placer` runner. Call "
    "`score_site` directly -- it costs nothing and does not stop for approval. "
    "The CPU machine exists on the hosted deployment, where the only other "
    "machine is a GPU.")


@tool(
    "cpu_start",
    """Start a machine with no GPU in it, for stage three.

PLACER is the one model here that does not need a card: it picks cuda, mps or
cpu for itself and its weights travel in the image. On the hosted deployment
that means there is a second, cardless machine you may start -- and unlike the
GPU machine, you may start this one yourself, because starting it cannot
interrupt anybody's run and it has no card to take away from a design.

Read the arithmetic before using it. A card scores a site in a second or two a
model; eight cores take about a minute a model, so a fifty-model ensemble is
two minutes on a card against about fifty here. The card is therefore quicker
*and* cheaper for the same answer. This machine is for the two cases where
that does not help: no card can be started at all (every zone out of capacity,
or the account's GPU quota already spoken for), or a card is up and busy
designing and the scoring should not wait behind it.

`gpu_status` says whether this deployment has one, what sizes it offers and
what is running now. Site scores are queued to it automatically whenever one
is up; you do not have to start it to use `score_site`.""",
    {"type": "object",
     "properties": {
         "type": {"type": "string",
                  "description": "Which size, from `cpus` in gpu_status. Omit for "
                                 "the cheapest one this deployment offers."},
     }},
    cost="gpu",
)
def cpu_start(context: ToolContext, args: dict) -> dict:
    """Locally there is no such machine, and saying why is the useful answer.

    A copy of proteinCAD running on somebody's own computer scores a site with
    the `placer` runner, in a virtualenv, for nothing -- so there is nothing
    to start and nothing to pay for. The refusal says that rather than
    reporting a missing feature, because the thing the model wants (a site
    score it did not have to buy) is already true here.

    Said here as well as above the approval gate, so a caller that reaches
    this another way gets the same answer rather than a silent no-op.
    """
    raise ToolError(NO_CPU_MACHINE_HERE)


@tool(
    "gpu_stop",
    """Stop the GPU instance now rather than at the end of its idle window.
Refused while a job is using it.""",
    {"type": "object", "properties": {}},
)
def gpu_stop(context: ToolContext, args: dict) -> dict:
    machine = _machine(context)
    if machine.leases:
        raise ToolError("a job is using the GPU right now; cancel it first")
    try:
        machine.stop("asked by the agent")
    except Ec2Error as error:
        raise ToolError(str(error)) from error
    return machine.status()


def _machine(context: ToolContext):
    machine = gpu_machine(context.jobs.runners)
    if machine is None:
        raise ToolError("this deployment has no GPU instance of its own, so there is nothing "
                        "to start or stop. Design jobs go to whichever runner is configured.")
    return machine


# ------------------------------------------------- the motion tab, as a tool


@tool(
    "make_ring",
    """Turn one subunit into a C-symmetric ring: the step that makes a rotary
motor out of a binder. Takes a complex, repeats the chains you name `copies`
times about the axle's own axis, keeps the axle once, and writes the assembly
as one file. A subunit designed against an axle is already at the right radius
and orientation, so turning it is all the placement needed.

This is how a rotor gets built. One chain against another is a binder, however
good its metrics; a rotor is N copies arranged about an axis. The reply says
whether the copies actually fit at that symmetry -- neighbouring subunits
overlapping is the way a ring that looks right in a picture is nothing in a
force field -- so try a few values of `copies` and keep the largest that
fits.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A workspace file, usually from "
                                                      "assemble_complex"},
            "repeat": {"description": "Chain ids to copy round: the rotor subunit",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "keep": {"description": "Chain ids written once: the axle",
                     "anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "copies": {"type": "integer", "description": "The symmetry, 2-60"},
            "rise": {"type": "number",
                     "description": "Angstroms along the axis per copy, for a helical "
                                    "arrangement rather than a flat ring (default 0)"},
            "name": {"type": "string"},
        },
        "required": ["file", "repeat", "copies"],
    },
)
def make_ring(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    text = _text(context, source)
    copies = int(args.get("copies") or 0)
    try:
        built = headless.call(
            "ring",
            structure={"text": text, "name": source},
            repeat=args.get("repeat"),
            keep=args.get("keep"),
            copies=copies,
            rise=float(args.get("rise") or 0),
        )
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    out = _name(args.get("name") or f"{source.rsplit('.', 1)[0]}-c{copies}.pdb")
    path = context.campaign.write_file(out, _carry(context, built["pdb"], source))
    return {"file": path.name, "copies": built["copies"],
            "rotor_chains": built["rotor_chains"], "axle_chains": built["axle_chains"],
            "axis": built["axis"], "fit": built["fit"], "note": built["note"]}


@tool(
    "place",
    """Move whole chains: the arrangement step no design run can do for you.
Every protocol here either builds a chain against something or samples a
symmetric set of them, and neither can answer "put the stator 28 angstroms out
from the axle, at 40 degrees, 8 angstroms up" -- which for a rotary motor is
most of the design.

Said in the frame a motor is described in: a radius from the axis, an angle
about it, a rise along it. The axis defaults to the assembly's measured
symmetry axis, the same one `assembly_axis` reports, so an angle means the same
thing in both. The reply carries the clash count against everything that did
not move -- a placement that interpenetrates is not a placement, and that
number is what says so. Sweep the radius and keep the smallest that clears.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A workspace file"},
            "move": {"description": "Chain ids to move; everything else stays put",
                     "anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "radius": {"type": "number",
                       "description": "Angstroms from the axis to put them at"},
            "turn": {"type": "number", "description": "Degrees about the axis"},
            "rise": {"type": "number", "description": "Angstroms along the axis"},
            "shift": {"type": "array", "items": {"type": "number"},
                      "description": "Explicit translation [x, y, z], applied last"},
            "axis": {"type": "object",
                     "description": "Override the axis: {direction: [x,y,z], point: [x,y,z]}"},
            "name": {"type": "string"},
        },
        "required": ["file", "move"],
    },
)
def place(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    text = _text(context, source)
    request = {"structure": {"text": text, "name": source}, "move": args.get("move")}
    for key in ("radius", "turn", "rise"):
        if args.get(key) is not None:
            request[key] = float(args[key])
    if args.get("shift") is not None:
        request["shift"] = args["shift"]
    if isinstance(args.get("axis"), dict):
        request["axis"] = args["axis"]
    try:
        built = headless.call("place", **request)
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    out = _name(args.get("name") or f"{source.rsplit('.', 1)[0]}-placed.pdb")
    path = context.campaign.write_file(out, _carry(context, built["pdb"], source))
    return {"file": path.name, "moved": built["moved"], "stayed": built["stayed"],
            "applied": built["applied"], "radius_from_axis": built["radius_from_axis"],
            "axis": built["axis"], "fit": built["fit"], "note": built["note"]}


@tool(
    "membrane",
    """Find where the lipid bilayer sits across a structure, and which residues
are in it. Nothing in RFdiffusion or ProteinMPNN knows what a membrane is, and
for a motor driven by an ion gradient that is not a detail: the gradient only
exists because a bilayer separates two compartments, so a rotor designed as a
soluble bundle has no reason to be in one.

The normal defaults to the assembly's measured symmetry axis -- a transmembrane
rotor turns on the axis it crosses the membrane along. If the structure already
has side chains, the slab is *measured*: it is the position and thickness whose
interior is most hydrophobic. If it is a bare backbone, which is what every
protocol here returns until it is threaded, the slab is *assumed* -- a bilayer
where one would have to be for this to span one. The reply says which.

Pass the whole reply back to fold_design as `membrane` to design a sequence
that fits it: residues in the core get pushed toward the aliphatics and hard
away from buried charge, and the headgroup bands toward tryptophan and
tyrosine. That is the only way a membrane protein comes out of this pipeline.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "normal": {"type": "object",
                       "description": "Override the normal: "
                                      "{direction: [x,y,z], point: [x,y,z]}"},
        },
        "required": ["file"],
    },
)
def membrane(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    text = _text(context, source)
    request = {"structure": {"text": text, "name": source}}
    if isinstance(args.get("normal"), dict):
        request["normal"] = args["normal"]
    try:
        return headless.call("membrane", **request)
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "assembly_axis",
    """Measure whether a structure is two parts that turn against each other,
and about what axis: which chains move together, the rotational symmetry of
each part, and the period that implies. This is the measurement the Motion tab
makes when it opens, and it is the one to make before scanning a motor -- it
names the rotor and the axle for you.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "rotor": {"description": "Chain ids, if you want to override the guess",
                      "anyOf": [{"type": "string"},
                                {"type": "array", "items": {"type": "string"}}]},
            "axle": {"anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
        },
        "required": ["file"],
    },
)
def assembly_axis(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    return headless.assembly(text, name=name, rotor=args.get("rotor"), axle=args.get("axle"))


@tool(
    "symmetry_axis",
    """The symmetry axis of ONE part, measured on its own: its fold, where the
axis runs, and where each chain sits about it.

`assembly_axis` asks which half turns against which and needs two halves to do
it. A ring on its own is a different question and this is the tool for it --
"is this C4, and is it really", for a ring nothing is threaded through yet.
Naming the ring to `assembly_axis` instead gets you a refusal about chains
being in both parts, because there is no second part for it to find.

Every de novo ring this build makes should be measured here before it is used
for anything: the reply says whether the symmetry is real (`measured`, and
`axis_spread` -- degrees of disagreement between the subunits, near zero for a
clean ring) or whether the axis is only a long axis with no symmetry behind
it.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "chains": {"description": "Which chains make up the part. Default all of them.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
        },
        "required": ["file"],
    },
)
def symmetry_axis(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.symmetry(text, name=name, chains=args.get("chains"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "place_ion",
    """Put an ion in the coordinates: every reader here reads the ion off the file (`metal_site` refuses a file with none; PLACER `ligand` and RFdiffusionAA need one in it). Free, instant. Writes one atom into a new file: no model chose that point, nothing was docked, no side chain moved: say so.

`at` is read ATOM BY ATOM (unlike other selections): name the atoms meant to coordinate, `"(resi 20,22,24 and name OD1) or (resi 26 and name O)"`; the ion lands at their centroid. `position=[x, y, z]` only for a point a tool gave you in THIS file's frame, never typed from memory. `ion` (`CA`, `ZN`, ...), `name` the output file.
A clashing placement is refused naming the atoms and the floor each broke (O/N/S down to 1.71 A for calcium-oxygen, everything else 2.5 A). A refused `position` returns the nearest clear point and the donors within 3 A: read them ("NO donor atom" = you were not near a site). Clear means POSSIBLE; whether the shell is any good is `metal_site`.

Playbook `ion-site-tools`; the former full manual: `tool-manuals-switch-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "The workspace file to put it in"},
            "ion": {"type": "string",
                    "description": "The ion, by the residue name it will carry in the "
                                   "coordinates: CA for a calcium, ZN, MG. Single-atom "
                                   "ions only, and FE is refused for not saying which "
                                   "iron -- write FE2 or FE3."},
            "at": {"description": "A selection whose centroid the ion goes to, read atom "
                                  "by atom, or residue labels as a list (whole residues). "
                                  "Give this or `position`.",
                   "anyOf": [{"type": "string"},
                             {"type": "array", "items": {"type": "string"}}]},
            "position": {"type": "array", "items": {"type": "number"},
                         "description": "Instead of `at`: an explicit [x, y, z] in "
                                        "angstroms"},
            "name": {"type": "string", "description": "What to call the new file"},
        },
        "required": ["file", "ion"],
    },
)
def place_ion(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    text = _text(context, source)
    ion = str(args.get("ion") or "").strip()
    try:
        built = headless.place_ion(text, name=source, ion=ion, at=args.get("at"),
                                   position=args.get("position"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    stem = source.rsplit(".", 1)[0]
    out = _name(args.get("name") or f"{stem}-{ion.lower()}.pdb")
    path = context.campaign.write_file(out, _carry(context, built["pdb"], source))
    reply = {"file": path.name,
             **{key: value for key, value in built.items() if key != "pdb"}}
    note = _placeholder_note(context, source)
    if note:
        reply["placeholder_input"] = True
        reply["warning"] = note
    return reply
@tool(
    "metal_site",
    """Is this ion actually coordinated, and would it close a hinge? Free, no GPU, no approval: donors with elements and distances, coordination number and a bond-valence sum (Brese & O'Keeffe 1991), read against the CheckMyMetal band for calcium (1.7 to 2.3); every other ion gets the sum with NO band (compare it with the formal charge yourself). An ion with no parameters is refused by name, and so is `FE`.

`across` is the argument to care about: name one side of the hinge and `across_split` says how many PROTEIN donors come from each side. A shell with every donor on one side cannot close a hinge however well it coordinates; that is the first line of the verdict. Waters never count towards spanning. `cutoff` (3.0 A) is the donor radius.
It cannot say whether the ion BINDS (geometry only, no affinity here) nor whether the geometry was an input (`fixedAtoms` live in the job, not the file): it says so every time; go and look. The file must already contain the ion: `place_ion`.

Playbook `ion-site-tools`; the former full manual: `tool-manuals-switch-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "The workspace file to measure"},
            "ion": {"type": "string",
                    "description": "The metal: its residue name (`CA`), or one of several "
                                   "as chain-name-number (`A-CA-301`)"},
            "across": {"type": "string",
                       "description": "One side of the boundary the shell is meant to "
                                      "span, as chains or a selection (`resi 1-75`). "
                                      "`across_split` then says how many protein donors "
                                      "fall either side of it -- the measurement that "
                                      "decides whether an ion can staple a hinge."},
            "cutoff": {"type": "number",
                       "description": "Furthest a donor may be, in angstroms. Default 3.0."},
        },
        "required": ["file", "ion"],
    },
    cost="free",
)
def metal_site(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.metal_site(text, ion=str(args.get("ion") or ""),
                                   across=args.get("across"), cutoff=args.get("cutoff"),
                                   name=name)
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "pore_profile",
    """Is there a hole down the middle, and how wide is it?

A rotary motor is a shaft through a ring, so whether the ring has a channel --
and whether the shaft would fit it -- is the measurement that decides if a
candidate is worth anything. Sliced along the axis: in each slab, how close the
nearest atom surface comes to the axis. The narrowest slab is the constriction.

`open_diameter` is the number to compare against the thing meant to go through.
A de novo four-helix axle is roughly 10-20 angstroms across, so a ring with a
5-angstrom channel is closed however much it looks like a ring in a picture.

On a backbone with no side chains the channel reads several angstroms wider
than the threaded design will be -- the side chains are not there yet to narrow
it. Treat a bare-backbone pore as an upper bound.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "chains": {"description": "Which chains form the wall. Default all of them.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "slab": {"type": "number",
                     "description": "Slice thickness in angstroms, 0.5-20 (default 2)"},
            "axis": {"type": "object",
                     "description": "Override the axis: {direction: [x,y,z], point: [x,y,z]}"},
        },
        "required": ["file"],
    },
)
def pore_profile(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.pore(text, name=name, chains=args.get("chains"),
                             slab=float(args.get("slab") or 2.0), axis=args.get("axis"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "compare_states",
    """What moved between two states of one design, and whether the part
that was supposed to hold still did.

NOT for two deposited states of a real protein: this pairs by residue number and
needs the core named, and two PDB entries of one protein rarely give you either.
Use `conformational_shift` (and `other_states` to find the second entry).

Give the two structures and `hold_still`, a selection for the part that is not
meant to move -- the core, for a switch. That argument is the whole value of
this tool: superposed on everything instead, a designed open state comes back in
the model's own frame and that offset is far larger than the change it hides.
Read `rmsd_over_held` first (more than a couple of angstroms and the frame does
not fit), then `moves_most` and `residues_under_1A`. Check `unpaired` before any
of it: two states numbered differently pair almost nothing and report a tiny
motion, which reads as "it barely moves" rather than as "these were never
compared", and is the quiet failure here.

The viewer's Motion tab puts a slider on the same comparison -- the numbers are
the evidence and the slider is the picture. Full manual
`tool-manuals-switch-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "One state, usually the closed one"},
            "open_file": {"type": "string", "description": "The other state"},
            "hold_still": {"type": "string",
                           "description": "Selection for the part that should not move, "
                                          "e.g. `chain A and resi 1-95`. Leave it out and "
                                          "the two are superposed on everything, which for "
                                          "a switch is the wrong question."},
        },
        "required": ["file", "open_file"],
    },
    cost="cpu",
)
def compare_states(context: ToolContext, args: dict) -> dict:
    closed_name = _name(args.get("file"))
    open_name = _name(args.get("open_file"))
    try:
        return headless.compare_states(
            _text(context, closed_name), _text(context, open_name),
            hold_still=args.get("hold_still"),
            closed_name=closed_name, open_name=open_name)
    except HeadlessError as error:
        raise ToolError(str(error)) from error


# ------------------------------------------- known conformational shifts
#
# Three tools for two DEPOSITED states of one protein, where none of
# `compare_states`' assumptions hold: two PDB entries of one enzyme rarely
# agree on numbering, nobody reading 4AKE knows the core is
# 1-29+68-117+161-214, and a straight line between two crystal structures takes
# every atom through a chord instead of an arc. docs/conformational-shift.md is
# the long form.
#
# The arithmetic is `web/src/agent/core.js` through the node bridge, not a port:
# one implementation, so the agent and the panel cannot report two different
# angles for one pair. What the core cannot do is reach the network, so the
# curated table is read off disk here and the RCSB sequence search runs here,
# and both arrive in the request already answered.

# The same twenty-protein table `web/src/core/knownstates.js` reads in the page,
# located the way `skills.py` locates `web/skills/`: one file, two languages.
KNOWN_STATES_FILE = Path(__file__).resolve().parent.parent / "web" / "data" / "known-states.json"

# A PDB id as the RCSB issues them: four characters, the first a digit.
PDB_ID = re.compile(r"^[0-9][A-Za-z0-9]{3}$")

# Below about 90% identity two entries are two proteins, not two states of one.
PARTNER_IDENTITY = 0.9
PARTNER_EVALUE = 1.0
PARTNER_LIMIT = 10

# The sentences both agents say. `tools/check_agent.mjs` lifts these out of this
# file and out of `web/src/agent/tools.js` and compares them character for
# character: an agent that refuses one way on a laptop and another way on the
# website is two agents.
SHIFT_NEEDS_TWO_STATES = (
    "`from` and `to` are the two states to compare, each either a structure file in the "
    "workspace or a four-character PDB id like 4AKE, which is fetched and cached. Only one "
    "was named. `other_states` finds the second state when you have the first.")

SHIFT_STATE_UNKNOWN = (
    "is neither a file here nor a four-character PDB id. Name a structure in the workspace "
    "(`list_library` lists every name that works), or a PDB id like 4AKE.")

SHIFT_FRACTION_RANGE = (
    "`fraction` is where along the path to write a frame: 0 is the `from` state as deposited, "
    "1 is the `to` state, 0.5 is the midpoint. A number outside 0 to 1 is not a frame of this "
    "path. It is not a time and not a reaction coordinate.")

OTHER_STATES_NEEDS_SUBJECT = (
    "`other_states` needs something to ask about: `pdb_id`, the entry you have (e.g. 4AKE), or "
    "`file`, a structure in the workspace whose sequence is searched. It was given neither.")


def _known_states() -> dict | None:
    """The curated table, or None if this checkout does not have it.

    Not fatal: without the table the RCSB search still answers, and a missing
    file is said in the reply rather than raised. The page degrades the same way.
    """
    try:
        return json.loads(KNOWN_STATES_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _search_partners(sequence: str, *, of: str = "", limit: int = PARTNER_LIMIT,
                     identity_cutoff: float = PARTNER_IDENTITY) -> list[dict]:
    """Other deposited entries of this sequence, most identical first.

    The mirror of `searchPartners` in `web/src/io/partners.js`, written in
    urllib because the page has `fetch` and this does not. Same service, same
    cutoffs, same keys in each row, so `other_states` composes one answer out of
    either. Matching nothing is not an error: it is the answer, and it comes
    back as an empty list for the core to say in words.
    """
    value = re.sub(r"\s+", "", str(sequence or "")).upper()
    if len(value) < 10:
        raise ToolError(f"{len(value)} residues is too short for a sequence search")
    if not re.fullmatch(r"[A-Z]+", value):
        raise ToolError("that is not a one-letter protein sequence; it has characters that are "
                        "not residues")
    rows = min(limit * 3 + 10, 200)
    found = _post_json(RCSB_SEARCH, {
        "query": {"type": "terminal", "service": "sequence",
                  "parameters": {"value": value, "sequence_type": "protein",
                                 "identity_cutoff": identity_cutoff,
                                 "evalue_cutoff": PARTNER_EVALUE}},
        "return_type": "polymer_entity",
        "request_options": {"paginate": {"start": 0, "rows": rows},
                            "results_verbosity": "verbose"},
    })

    by_entry: dict[str, dict] = {}
    for row in found.get("result_set") or []:
        identifier = str(row.get("identifier") or "").upper()
        pdb_id, _, entity = identifier.partition("_")
        if not pdb_id:
            continue
        best = None
        for service in row.get("services") or []:
            for node in service.get("nodes") or []:
                for match in node.get("match_context") or []:
                    try:
                        identity = float(match.get("sequence_identity"))
                    except (TypeError, ValueError):
                        continue
                    if best is None or identity > best["identity"]:
                        best = {"identity": identity,
                                "evalue": match.get("evalue"),
                                "aligned": match.get("alignment_length"),
                                "mismatches": match.get("mismatches")}
        if best is None:
            continue
        have = by_entry.get(pdb_id)
        if have is None:
            by_entry[pdb_id] = {"pdb_id": pdb_id,
                                "entity_ids": [entity] if entity else [], **best}
            continue
        if entity and entity not in have["entity_ids"]:
            have["entity_ids"].append(entity)
        if best["identity"] > have["identity"]:
            have.update(best)

    ranked = sorted(by_entry.values(),
                    key=lambda hit: (-hit["identity"], hit["pdb_id"]))[:limit]
    wanted = str(of or "").strip().upper()
    out = []
    for hit in ranked:
        # One entry document failing is not the search failing: the row stays
        # with its fields left null and the note says which are missing.
        meta = _get_json(RCSB_ENTRY.format(id=hit["pdb_id"]), quiet=True) or {}
        info = meta.get("rcsb_entry_info") or {}
        is_query = bool(wanted) and hit["pdb_id"] == wanted
        notes = []
        if is_query:
            notes.append("this is the entry the sequence came from, not another state")
        if not meta:
            notes.append("the RCSB would not serve this entry document, so its title and "
                         "ligands are missing")
        out.append({
            "pdb_id": hit["pdb_id"],
            "identity": hit["identity"],
            "title": str((meta.get("struct") or {}).get("title") or "").strip() or None,
            "method": ", ".join(str(e.get("method") or "") for e in meta.get("exptl") or [])
                      or None,
            "resolution": (info.get("resolution_combined") or [None])[0],
            "ligands": [c for c in info.get("nonpolymer_bound_components") or [] if c] or None,
            "chains": info.get("deposited_polymer_entity_instance_count"),
            "released": str((meta.get("rcsb_accession_info") or {})
                            .get("initial_release_date") or "")[:10] or None,
            "entity_ids": hit["entity_ids"],
            "evalue": hit.get("evalue"),
            "aligned": hit.get("aligned"),
            "mismatches": hit.get("mismatches"),
            "is_query": is_query,
            "note": "; ".join(notes),
        })
    return out


def _longest_protein_sequence(text: str, name: str) -> str:
    """The one-letter sequence of the longest protein chain, through the core.

    `headless.summary` rather than a parser here: the sequence that is searched
    has to be the sequence the viewer would show, and two parsers is two answers
    about where a chain starts.
    """
    try:
        found = headless.summary(text, name=name)
    except HeadlessError as error:
        raise ToolError(str(error)) from error
    best = ""
    for chain in found.get("chains") or []:
        sequence = str(chain.get("sequence") or "")
        if len(sequence) > len(best):
            best = sequence
    return best


def _shift_state(context: ToolContext, value, role: str) -> tuple[str, str]:
    """(filename, text) for one of the two states: a workspace file, or a PDB id.

    The workspace is tried first, so a file the campaign made wins over an entry
    of the same name; a four-character id that is nowhere here is fetched from
    the RCSB and cached, which is what `open_structure` would have done.
    """
    asked = str(value or "").strip()
    if not asked:
        raise ToolError(SHIFT_NEEDS_TWO_STATES)
    try:
        safe = _name(asked)
    except ToolError:
        safe = ""
    if safe:
        mine = _workspace_name(context, safe)
        if mine is not None:
            return mine, context.campaign.read_file(mine)
        found = _borrow(context, safe)
        if found is not None:
            name, text, _origin = _settle(context, found)
            context.campaign.write_file(name, text)
            return name, text
    if PDB_ID.match(asked):
        try:
            text, filename = fetch(asked, context.config.cache_dir,
                                   *context.config.structure_dirs)
        except FetchError as error:
            raise ToolError(str(error)) from error
        context.campaign.write_file(filename, text)
        return filename, text
    raise ToolError(f"`{role}`: {asked!r} {SHIFT_STATE_UNKNOWN}")


def _shift_arguments(context: ToolContext, args: dict) -> dict:
    """The arguments the two shift tools share, resolved once."""
    if not str(args.get("from") or "").strip() or not str(args.get("to") or "").strip():
        raise ToolError(SHIFT_NEEDS_TWO_STATES)
    from_name, from_text = _shift_state(context, args.get("from"), "from")
    to_name, to_text = _shift_state(context, args.get("to"), "to")
    chains = args.get("chains")
    if chains is not None and not isinstance(chains, dict):
        raise ToolError("`chains` is `{from: \"A\", to: \"A\"}` -- which chain of each state to "
                        "compare, not a list")
    return {"from_text": from_text, "to_text": to_text,
            "from_name": from_name, "to_name": to_name,
            "hold_still": args.get("hold_still"),
            "chains": chains, "pair_by": args.get("pair_by")}


# Kept short on purpose: every turn of every campaign pays for this schema,
# whatever the goal is. The procedure lives in the `known-conformational-shift`
# playbook, which is loaded only when a goal asks for it.
_SHIFT_SHARED_PARAMS = {
    "from": {"type": "string",
             "description": "One state: a workspace file, or a PDB id like 4AKE (fetched "
                            "and cached)"},
    "to": {"type": "string",
           "description": "The other state, the same way. `other_states` finds it"},
    "hold_still": {"type": "string",
                   "description": "Selection to measure against. Left out, the largest "
                                  "rigid part is FOUND and held"},
    "chains": {"type": "object",
               "description": "{from: 'A', to: 'A'} -- needed when the two states are two "
                              "chains of ONE deposit, or a curated row names a chain",
               "properties": {"from": {"type": "string"}, "to": {"type": "string"}}},
    "pair_by": {"type": "string", "enum": ["auto", "sequence", "number"],
                "description": "auto (default) aligns by sequence, falling back to residue "
                               "number; sequence refuses instead; number is the old path"},
}


@tool(
    "other_states",
    """The other deposited state of a protein, if there is one. Free, no GPU.
`pdb_id` (the entry you have, e.g. 4AKE) or `file` (a workspace structure).

`curated` is twenty proteins checked against the deposited titles and the
literature: what moves in a sentence, the chain to compare, a published number
only where a source is named. Absence from it says nothing -- a short list, not
a survey. `same_sequence` is every RCSB entry of this sequence, and identity
says the same protein and NEVER a different conformation: only pairing says
which, and the entry that differs MOST is the best candidate.

"There is no other state deposited" is one of the answers, it is in `answer`,
and saying it is the job. No angle, no domains, no path here -- those are
`conformational_shift`. Playbook `known-conformational-shift`; full manual
`tool-manuals-shift-reference`.""",
    {
        "type": "object",
        "properties": {
            "pdb_id": {"type": "string", "description": "The entry you have, e.g. 4AKE"},
            "file": {"type": "string",
                     "description": "A workspace structure instead of an id; if its name is "
                                    "a PDB id the curated table is checked too"},
            "search": {"type": "boolean",
                       "description": "Ask the RCSB for other entries of this sequence "
                                      "(default true). False reaches no network"},
            "limit": {"type": "integer",
                      "description": f"How many same-sequence entries, 1-50 "
                                     f"(default {PARTNER_LIMIT})"},
        },
    },
)
def other_states(context: ToolContext, args: dict) -> dict:
    asked = str(args.get("pdb_id") or "").strip()
    file_name = str(args.get("file") or "").strip()
    if not asked and not file_name:
        raise ToolError(OTHER_STATES_NEEDS_SUBJECT)

    text = ""
    name = ""
    if file_name:
        name = _name(file_name)
        text = _text(context, name)
        if not asked:
            # `4ake.cif`, `4AKE.pdb`, `4ake` -- the stem is the id when it looks
            # like one, so a file opened by id still finds its curated row.
            stem = re.sub(r"\.(cif|pdb|ent|mmcif|gz)$", "", name, flags=re.I)
            if PDB_ID.match(stem):
                asked = stem

    wants_search = args.get("search") is not False
    searched = None
    search = "not asked"
    if wants_search:
        if not text and asked:
            try:
                text, name = fetch(asked, context.config.cache_dir,
                                   *context.config.structure_dirs)
            except FetchError as error:
                # Not fatal: the curated answer, if there is one, stands alone.
                search = f"{asked} could not be fetched to read its sequence ({error})"
        if not text:
            if search == "not asked":
                search = "nothing to take a sequence from"
        else:
            sequence = _longest_protein_sequence(text, name or "structure.pdb")
            if not sequence:
                search = "this structure has no protein chain to search with"
            else:
                try:
                    searched = _search_partners(
                        sequence, of=asked,
                        limit=_limit(args.get("limit"), PARTNER_LIMIT, 50))
                    search = "done"
                except ToolError as error:
                    search = str(error)

    try:
        return headless.other_states(pdb_id=asked, known=_known_states(),
                                     searched=searched, search=search)
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "conformational_shift",
    """What moved between two DEPOSITED states of one protein: the rigid
parts, the hinge, the axis and the angle. Free, no GPU. `from` and `to` are
workspace files or PDB ids; `other_states` finds the second one.

Use this and NOT `compare_states` for real deposits: that one pairs by residue
number and needs the core named, and two PDB entries of one protein rarely give
you either. Here pairing is by SEQUENCE, crystallographic copies are collapsed
(4AKE against 1ANK is 7.2 A of hinge over one copy, 22.3 A of crystal packing
over both), and the rigid parts are FOUND. Read `paired.residues` first -- a
pairing that caught almost nothing makes every number below meaningless -- then
each domain's `fit_rmsd`, then `warnings`. ONE domain is a legitimate answer,
and so is an empty `hinges`.

WHAT IT DOES NOT PROVE: an interpolation between two measured endpoints. Report
"the LID rotates 54.5 degrees between these two deposits". Do NOT report that
the protein passes through these conformations, that this is how it opens, in
what order anything happens, or how long it takes: no trajectory, no free
energy, no barrier, no timescale, and a real transition may go round another
way. Give a person the viewer's slider (Motion tab). Playbook
`known-conformational-shift`; full manual `tool-manuals-shift-reference`.""",
    {
        "type": "object",
        "properties": copy.deepcopy(_SHIFT_SHARED_PARAMS),
        "required": ["from", "to"],
    },
    cost="cpu",
)
def conformational_shift(context: ToolContext, args: dict) -> dict:
    try:
        return headless.conformational_shift(**_shift_arguments(context, args))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "shift_frame",
    """Write one intermediate frame of the path between two states to the
workspace as a structure file, so a shift is composable rather than a picture:
the file goes to `stereochemistry`, `structure_energy` or `measure_structure`.
Free, no GPU. `conformational_shift`'s arguments plus `fraction`.

AN INTERMEDIATE FRAME IS A GEOMETRIC CONSTRUCTION, SO MEASURING IT TELLS YOU
ABOUT THE CONSTRUCTION AND NOT ABOUT THE PROTEIN. A clash or a strained bond at
fraction 0.5 is a property of the interpolation between two crystal structures:
not a barrier, no claim that any protein has this shape. Only fractions 0 and 1
are measured structures and only those are worth scoring. A copy set aside, a
ligand and the waters ride rigidly with the part that holds still. Playbook
`known-conformational-shift`; full manual `tool-manuals-shift-reference`.""",
    {
        "type": "object",
        "properties": {
            **copy.deepcopy(_SHIFT_SHARED_PARAMS),
            "fraction": {"type": "number",
                         "description": "Where along the path: 0 is `from` as deposited, "
                                        "1 is `to`, 0.5 the midpoint"},
            "method": {"type": "string", "enum": ["screw", "linear"],
                       "description": "screw (default) carries each rigid part along its "
                                      "own axis; linear is the straight line, for comparison"},
            "name": {"type": "string",
                     "description": "What to call the file (default "
                                    "`shift-<from>-<to>-<percent>.pdb`)"},
        },
        "required": ["from", "to", "fraction"],
    },
    cost="cpu",
)
def shift_frame(context: ToolContext, args: dict) -> dict:
    try:
        fraction = float(args.get("fraction"))
    except (TypeError, ValueError):
        raise ToolError(SHIFT_FRACTION_RANGE) from None
    if not 0 <= fraction <= 1:
        raise ToolError(SHIFT_FRACTION_RANGE)
    shared = _shift_arguments(context, args)
    try:
        built = headless.shift_frame(fraction=fraction, method=args.get("method"), **shared)
    except HeadlessError as error:
        raise ToolError(str(error)) from error
    out = _name(args.get("name") or _shift_frame_name(
        shared["from_name"], shared["to_name"], fraction))
    path = context.campaign.write_file(out, built.pop("pdb"))
    return {"file": path.name, **built}


def _shift_frame_name(from_name: str, to_name: str, fraction: float) -> str:
    """`shift-4ake-1ank-050.pdb`: the two endpoints and where between them."""
    def stem(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "", Path(value).stem).lower()[:12] or "state"
    return f"shift-{stem(from_name)}-{stem(to_name)}-{round(fraction * 100):03d}.pdb"


@tool(
    "switch_evidence",
    """Whether one sequence reaches both states: the last gate before reporting a two-state design, and the one that is about YOUR design (`compare_states` compares two files: geometry). Free, no GPU. Inputs: `states` (the two files), `predictions` (each with its `condition` and `expect`: predictions of the sequence under each condition, several samples each, from `predict_structure`), `decoys`, `hold_still`.
Returns `sc_rmsd_switch`, the WORSE state's number (over 5 A is not evidence; never lead with the state that worked), and `selects_expected` (each condition must pick its own state: two predictions that merely differ are not a switch). `decoys` = a screen that has been shown to reject something (the site mutated out, a scrambled sequence of the same composition, or the states swapped): without one the reply says it has not shown it can fail.
`not_computed` carries two limits into the report: how the prediction was conditioned (untemplated, a prediction on neither state may only mean nothing told it what to aim at; with `templated_on` the reply measures drift from each template instead), and reaching both states is compatibility, not a switch (the coupling is a free energy not computed here).

Playbook `reading-switch-evidence`; the former full manual: `tool-manuals-switch-reference`.""",
    {
        "type": "object",
        "properties": {
            "states": {
                "type": "array",
                "description": "The two designed endpoints. Exactly two.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string",
                                 "description": "What this state is called, e.g. `closed`"},
                        "file": {"type": "string",
                                 "description": "A workspace file holding it"},
                    },
                    "required": ["name", "file"],
                },
            },
            "predictions": {
                "type": "array",
                "description": "Structures predicted from the designed sequence, one or "
                               "more per condition.",
                "items": {
                    "type": "object",
                    "properties": {
                        "condition": {"type": "string",
                                      "description": "What this was predicted under, e.g. "
                                                     "`holo` or `apo`"},
                        "expect": {"type": "string",
                                   "description": "The name of the state this condition is "
                                                  "meant to produce"},
                        "file": {"type": "string", "description": "A workspace file"},
                        "name": {"type": "string",
                                 "description": "A label for this sample. Optional."},
                        "templated_on": {
                            "type": "string",
                            "description": "The state this prediction was given as a TEMPLATE "
                                           "(`predictor` `boltz2`). Then the reply measures "
                                           "drift from that template. Leave it out for an "
                                           "untemplated prediction; never claim it for one.",
                        },
                    },
                    "required": ["condition", "expect", "file"],
                },
            },
            "decoys": {
                "type": "array",
                "description": "The same, for a control that should fail.",
                "items": {
                    "type": "object",
                    "properties": {
                        "condition": {"type": "string"},
                        "expect": {"type": "string"},
                        "file": {"type": "string"},
                        "name": {"type": "string"},
                        "templated_on": {"type": "string",
                                         "description": "As above, and it must match the "
                                                        "designs': refused otherwise."},
                    },
                    "required": ["condition", "expect", "file"],
                },
            },
            "hold_still": {
                "type": "string",
                "description": "Selection for the part of the two STATES that should not "
                               "move, e.g. `chain A and resi 1-64`. With it the reply also "
                               "says whether the two states differ only by a rigid-body "
                               "turn, which is what a second state built by rotating part "
                               "of the first looks like.",
            },
        },
        "required": ["states", "predictions"],
    },
    cost="cpu",
)
def switch_evidence(context: ToolContext, args: dict) -> dict:
    def rows(key: str, what: str) -> list:
        given = args.get(key) or []
        if not isinstance(given, list):
            raise ToolError(f"`{key}` is a list of {what}")
        out = []
        for index, entry in enumerate(given):
            if not isinstance(entry, dict):
                raise ToolError(f"every {what} is an object with a `file`")
            name = _name(entry.get("file"))
            row = {key: value for key, value in entry.items() if key != "file"}
            row["structure"] = {"text": _text(context, name), "name": name}
            row.setdefault("name", f"{entry.get('condition') or what}-{index + 1}")
            out.append(row)
        return out

    states = []
    for index, entry in enumerate(args.get("states") or []):
        if not isinstance(entry, dict):
            raise ToolError("every state is an object with a `name` and a `file`")
        name = _name(entry.get("file"))
        states.append({
            "name": str(entry.get("name") or f"state {index + 1}"),
            "structure": {"text": _text(context, name), "name": name},
        })
    try:
        return headless.switch_evidence(
            states, rows("predictions", "prediction"),
            decoys=rows("decoys", "decoy") if args.get("decoys") else None,
            hold_still=args.get("hold_still"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "ensemble_check",
    """Read a sampled ensemble (BioEmu): spread, clusters, how many samples sit near `reference`. Free, no GPU. `samples` is one multi-model file or several files. NOT MD and not free energies. `control` -- the same run on a scrambled sequence of the same length -- is required before any claim; without it the reply says nothing has been shown. Playbook `bioemu-ensemble`.""",
    {
        "type": "object",
        "properties": {
            "samples": {"description": "The ensemble: one workspace file holding MODEL records, "
                                       "or a list of files, one per sample.",
                        "anyOf": [{"type": "string"},
                                  {"type": "array", "items": {"type": "string"}}]},
            "reference": {"type": "string",
                          "description": "The structure the samples are measured against: the "
                                         "designed state, or the fold Boltz-2 predicted."},
            "control": {"description": "The control ensemble, same spelling as `samples`.",
                        "anyOf": [{"type": "string"},
                                  {"type": "array", "items": {"type": "string"}}]},
            "control_is": {"type": "string",
                           "description": "What the control was, in a few words, e.g. `the same "
                                          "sequence scrambled, 32 samples`."},
            "cluster_rmsd": {"type": "number",
                             "description": "Angstroms of Calpha RMSD at which two samples are "
                                            "the same state. Default 2; the reply also reports "
                                            "the count at 1, 2 and 3."},
            "near_rmsd": {"type": "number",
                          "description": "Angstroms within which a sample counts as being at "
                                         "`reference`. Default 2."},
        },
        "required": ["samples"],
    },
    cost="cpu",
)
def ensemble_check(context: ToolContext, args: dict) -> dict:
    def files(key: str) -> list:
        given = args.get(key)
        if given in (None, "", []):
            return []
        names = [given] if isinstance(given, str) else given
        if not isinstance(names, list):
            raise ToolError(f"`{key}` is a workspace file or a list of them")
        return [{"name": _name(entry), "text": _text(context, _name(entry))} for entry in names]

    samples = files("samples")
    if not samples:
        raise ToolError("`samples` is the ensemble to read: one file with MODEL records in it, "
                        "or a list of files. One structure is not an ensemble.")
    reference = None
    if args.get("reference"):
        name = _name(args["reference"])
        reference = {"name": name, "text": _text(context, name),
                     "what": "what the samples are measured against"}
    try:
        return headless.ensemble_summary(
            samples, reference=reference, control=files("control") or None,
            control_is=str(args.get("control_is") or ""),
            cluster_rmsd=args.get("cluster_rmsd"), near_rmsd=args.get("near_rmsd"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "stereochemistry",
    """Is the backbone strained, do atoms overlap, are buried polars unsatisfied? Run it on a design that has a SEQUENCE, on the PREDICTED structure, not the backbone. Free, no GPU. `interface={"between": <one lobe>, "and": <the other>}` splits buried polars into those buried by the closure.

READ `side_chains` FIRST: a bare backbone (every engine here returns poly-glycine) has no side chains to fail a test, and the reply says NOTHING TO CHECK instead of zeros: do not work around it. `torsions` are measured and flagged only where no reference is needed (no Ramachandran or rotamer verdict exists here); `overlaps` is NOT a clashscore (no hydrogens); buried unsatisfied polars under-count (no angles). `backends` says which canonical tools answered. `probe` (after `reduce`) gives the clashscore and `cctbx` gives Ramachandran, rotamer and C-beta outlier percentages and bond/angle RMSZ, with mmtbx's overall MolProbity score when both answer; each runs only where installed (`how_to_install` names the command) and was checked against wwPDB on deposited X-ray structures only, never on a design. PyRosetta has never run here. An absent backend is a row that says so; nothing is substituted for its number. Thresholds are conventions (parameters of the same names) and are echoed back; `limit` caps rows.
A design tripping none of the flags passed this tool and nothing else: never "the stereochemistry is clean".

Playbook `reading-switch-evidence`; the former full manual: `tool-manuals-switch-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "The workspace file to measure"},
            "interface": {
                "type": "object",
                "description": "Two halves, to ask which polars are buried by the closure.",
                "properties": {
                    "between": {"type": "string",
                                "description": "One half, as a selection (`resi 1-75`)"},
                    "and": {"type": "string", "description": "The other half"},
                },
                "required": ["between", "and"],
            },
            "min_overlap": {"type": "number",
                            "description": "How far two van der Waals spheres may overlap "
                                           "before the pair is listed, in angstroms. "
                                           "Default 0.4, a convention."},
            "bond_separation": {"type": "number",
                                "description": "Atoms this many bonds apart or fewer are a "
                                               "molecule, not a clash. Default 3."},
            "buried_atom_sasa": {"type": "number",
                                 "description": "Solvent-accessible area below which an atom "
                                                "is buried, square angstroms. Default 1.0."},
            "hbond_distance": {"type": "number",
                               "description": "Heavy-atom distance inside which a polar pair "
                                              "counts as bonded, angstroms. Default 3.2."},
            "cis_limit": {"type": "number",
                          "description": "How far omega may sit from zero and still be cis, "
                                         "degrees. Default 30."},
            "twist_limit": {"type": "number",
                            "description": "How far omega may sit from planar before the "
                                           "bond is called twisted. Default 30."},
            "eclipsed_limit": {"type": "number",
                               "description": "How far chi1 may sit from a staggered "
                                              "position before it is called eclipsed. "
                                              "Default 30."},
            "limit": {"type": "number",
                      "description": "Rows per list. Default 40; counts are over all of it."},
        },
        "required": ["file"],
    },
    cost="cpu",
)
def stereochemistry(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    thresholds = {key: args.get(key) for key in
                  ("min_overlap", "bond_separation", "buried_atom_sasa", "hbond_distance",
                   "cis_limit", "twist_limit", "eclipsed_limit", "limit")}

    # The canonical backends are asked HERE, because the core runs in node and
    # can reach neither a Python library nor a binary. Each row says whether it
    # could be asked; an available one is run and its numbers go into the row.
    rows = stereo_backends.backends()
    for row in rows:
        if not row["available"]:
            continue
        if row["id"] == "probe":
            row.update(stereo_backends.clashscore(text))
        elif row["id"] == "cctbx":
            # After `probe`, so the overall MolProbity score can use its clashscore.
            probe_row = next((r for r in rows if r["id"] == "probe"), {})
            row.update(geometry_backend.geometry(
                text, clashscore=probe_row.get("clashscore") if probe_row.get("ran") else None,
                worst=10))
        elif row["id"] == "rosetta":
            row.update(stereo_backends.rosetta_report(text))

    try:
        return headless.stereochemistry(text, name=name, interface=args.get("interface"),
                                        backends=rows, **thresholds)
    except HeadlessError as error:
        raise ToolError(str(error)) from error


# ------------------------------------------------------------- relax and energy
#
# OpenMM runs in the sibling `simulations` repository, never here: assay_bridge.py is
# the whole of this side of it. The two tools below are cost "long", not "gpu": the
# thing at stake is the person's laptop (a long run heats it and takes its memory),
# not money, and a campaign told "do not ask me" must not approve one for itself.
# `free_when` makes the common case, a run of seconds, need no click at all.

ASSAY_TOOLS = ("relax_structure", "structure_energy")

ASSAY_READING = (
    "OpenMM, AMBER14 force field, GBn2 implicit water, on this computer's CPU. The energies are "
    "in OpenMM's kJ/mol (kcal/mol beside them), not Rosetta's units and not a binding energy, "
    "and mean something only as a DIFFERENCE between two runs whose `settings` and `engine` "
    "agree (`comparable_when`). The structure is energy-minimised from the file's own "
    "coordinates with hydrogens added, so a large drop from `energy_before` is mostly clashes "
    "and strain being removed, not a better design. Ions, ligands and waters were dropped: "
    "read `findings` for what. Never report a relax as evidence that a design folds or binds.")


def _assay_error(error: Exception) -> ToolError:
    return ToolError(str(error))


def _assay_settings(name: str, arguments: dict) -> tuple[str, int]:
    """(restrain, seed) as asked, or a refusal. Only what has been run is allowed."""
    restrain = arguments.get("restrain", "heavy" if name == "relax_structure" else "none")
    if name == "relax_structure" and restrain not in assay_bridge.RESTRAIN:
        raise ToolError(f"`restrain` is one of {', '.join(assay_bridge.RESTRAIN)}; "
                        f"{restrain!r} is not. (`heavy` holds every heavy atom near where it "
                        "started, `none` lets the structure move wherever the force field "
                        "takes it.)")
    seed = arguments.get("seed", 1)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 1:
        raise ToolError("`seed` is a whole number, 1 or more: it places the hydrogens, and "
                        "the same seed gives the same file. (0, which means random in the "
                        "engine, is not allowed here: a result nobody can repeat.)")
    return str(restrain), seed


def _assay_numbers(context: ToolContext, name: str, arguments: dict):
    """(file, text, estimate, limit in minutes) for a call, or a ToolError saying why not."""
    file = _name(arguments.get("file"))
    text = _text(context, file)
    kind = "relax" if name == "relax_structure" else "energy"
    try:
        found = assay_bridge.estimate(text, kind)
    except assay_bridge.AssayError as error:
        raise _assay_error(error) from error
    given = arguments.get("max_minutes")
    if given is None:
        limit = (assay_bridge.CEILING_MINUTES if assay_bridge.needs_request(found)
                 else assay_bridge.DEFAULT_LIMIT_MINUTES)
        return file, text, found, float(limit)
    if isinstance(given, bool) or not isinstance(given, (int, float)) \
            or not 1 <= given <= assay_bridge.CEILING_MINUTES:
        raise ToolError(f"`max_minutes` is a number of minutes from 1 to "
                        f"{assay_bridge.CEILING_MINUTES}; {given!r} is not.")
    if found["seconds"] > given * 60:
        raise ToolError(
            f"by estimate this takes about {found['minutes']:g} minutes ({found['atoms']:,} "
            f"atoms), which is more than the {given:g} you allowed. Raise `max_minutes` (the "
            f"most is {assay_bridge.CEILING_MINUTES}) or leave it out; or do not run it on "
            "this computer.")
    return file, text, found, float(given)


def _assay_is_long(context: ToolContext, name: str, arguments: dict) -> bool:
    _, _, found, limit = _assay_numbers(context, name, arguments)
    return assay_bridge.needs_request(found) or limit > assay_bridge.DEFAULT_LIMIT_MINUTES


def _refuse_assay_before_asking(context: ToolContext, name: str, arguments: dict) -> None:
    problem = assay_bridge.ready()
    if problem:
        raise ToolError(problem)
    _assay_settings(name, arguments)
    _assay_numbers(context, name, arguments)


def _assay_request_text(context: ToolContext, name: str, arguments: dict) -> str:
    """What the person is shown when they are asked to accept a long run."""
    try:
        _, _, found, limit = _assay_numbers(context, name, arguments)
    except ToolError as error:
        return f"This runs OpenMM on this computer, and cannot be sized: {error}"
    what = "relaxes" if name == "relax_structure" else "scores"
    return (f"This {what} {_name(arguments.get('file'))} with OpenMM on THIS computer, not on "
            f"AWS: an estimated {found['minutes']:g} minutes for {found['atoms']:,} atoms. It "
            f"is stopped if it is still going after {limit:g} minutes, and nothing is returned "
            "for a run that is stopped. A run this long heats a laptop and takes its memory. "
            + ("This size was not measured, so the estimate is a guess that assumes it grows "
               "faster than the atom count." if not found["measured"] else
               "This size has been measured here, and the estimate is on the generous side."))


def _relaxed_name(source: str) -> str:
    return f"{source.rsplit('.', 1)[0]}-relaxed.pdb"


_ASSAY_PARAMETERS = {
    "file": {"type": "string", "description": "A PDB file in the workspace"},
    "seed": {"type": "integer",
             "description": "Places the hydrogens; the same seed gives the same file. Default 1."},
    "max_minutes": {"type": "number",
                    "description": "Time limit, 1 to 60. Left out: 10, or 60 where the estimate "
                                   "is over 10 (which is then a request the person accepts or "
                                   "rejects). A run still going at the limit is stopped, not "
                                   "returned."},
}


@tool(
    "relax_structure",
    """Relax a structure: energy-minimise it with OpenMM (AMBER14, GBn2 implicit water, CPU, in the sibling `simulations` repository) and write the relaxed copy to the workspace as `<file>-relaxed.pdb`. It removes clashes and strain. With `restrain: heavy` (default) every heavy atom stays within a fraction of an angstrom of where it was; `none` lets it move freely (more strain removed, more drift). Seconds to a minute or two for a protein of a hundred residues.

NOT Rosetta and NOT a binding energy. Energies are OpenMM kJ/mol (kcal/mol beside them) and mean something only as a difference between runs with identical `settings` and `engine`; the same input run twice differs by tens of kJ/mol unrestrained (a few kJ/mol with `restrain: heavy`), so two designs close in energy are not distinguishable from one run each. Ions, ligands and waters are always dropped: a metal-site design is relaxed apo, and `findings` names what went. Only deposited crystal structures have been run through it; a poly-glycine backbone runs, with a warning, and tells you little. `judged` is pass, fail or incomplete, and a fail still returns the structure with the failing check.

Runs on THIS computer. If the estimate is over 10 minutes the call stops for the person to accept or reject it; a run still going at `max_minutes` is stopped and returned as an error. Refused by name where the simulations repository is not installed. Use `structure_energy` to score a structure without moving it.

Playbook `relax-and-energy`.""",
    {
        "type": "object",
        "properties": {
            **_ASSAY_PARAMETERS,
            "restrain": {"type": "string", "enum": list(assay_bridge.RESTRAIN),
                         "description": "Which atoms are held near their start: `heavy` "
                                        "(default), `backbone`, `ca`, or `none`."},
            "name": {"type": "string",
                     "description": "What to call the relaxed copy (default `<file>-relaxed.pdb`)"},
        },
        "required": ["file"],
    },
    cost="long",
    free_when=lambda context, args: not _assay_is_long(context, "relax_structure", args),
)
def relax_structure(context: ToolContext, args: dict) -> dict:
    source, text, found, limit = _assay_numbers(context, "relax_structure", args)
    restrain, seed = _assay_settings("relax_structure", args)
    out = _name(args.get("name") or _relaxed_name(source))
    if out == source:
        raise ToolError(f"`{out}` is the file being relaxed, and a copy that replaced its source "
                        "would leave nothing to compare it with. Give it another name.")
    try:
        done = assay_bridge.relax(text, source, restrain=restrain, seed=seed, limit_minutes=limit)
    except assay_bridge.AssayError as error:
        raise _assay_error(error) from error
    path = context.campaign.write_file(out, _carry(context, done.pop("pdb"), source))
    return {"file": path.name, "from": source, **done, "reading": ASSAY_READING}


@tool(
    "structure_energy",
    """The OpenMM energy of a structure as it stands, with hydrogens added and nothing moved: `energy_total` split into van der Waals, Coulomb and solvation terms (AMBER14, GBn2 implicit water, CPU, in the sibling `simulations` repository), plus a clash count. Use it to compare a design before and after an edit, or a relax's input against its output, under identical settings. Seconds.

NOT Rosetta and NOT a binding energy: OpenMM kJ/mol (kcal/mol beside them), meaningful only as a difference between runs whose `settings` and `engine` agree, and noisy by tens of kJ/mol between identical runs, so a small difference is no evidence. Ions, ligands and waters are dropped (read `findings`). Only deposited crystal structures have been run through it. A structure that has not been relaxed scores badly for reasons of coordinates, not design: relax first with `relax_structure` if the question is about the design.

Runs on THIS computer, with the same ten-minute rule and `max_minutes` as `relax_structure`. Refused by name where the simulations repository is not installed.

Playbook `relax-and-energy`.""",
    {
        "type": "object",
        "properties": dict(_ASSAY_PARAMETERS),
        "required": ["file"],
    },
    cost="long",
    free_when=lambda context, args: not _assay_is_long(context, "structure_energy", args),
)
def structure_energy(context: ToolContext, args: dict) -> dict:
    source, text, found, limit = _assay_numbers(context, "structure_energy", args)
    _, seed = _assay_settings("structure_energy", args)
    try:
        done = assay_bridge.energy(text, source, seed=seed, limit_minutes=limit)
    except assay_bridge.AssayError as error:
        raise _assay_error(error) from error
    done.pop("pdb", None)
    return {"file": source, **done, "reading": ASSAY_READING}


# ----------------------------------------------------------- Rosetta FastDesign
#
# PyRosetta, on this computer's CPU, through `proteincad/rosetta_design.py`, which
# owns the estimate, every refusal and the child process that can be killed at a
# limit. Nothing is hosted: there is no worker kind and no route, so this tool is the
# local build's alone and the page refuses it by name (web/src/agent/tools.js).
#
# Cost, and why it is declared the way it is. The work is minutes of THIS laptop and
# never money, exactly like `relax_structure`: so it is the "long" kind, with
# `free_when` making the common case -- a design the estimate puts under the owner's
# fifteen-minute line -- need no click at all. `cost_of` can answer only with the
# declared cost or "none", so a short run reads as free rather than as "cpu"; the
# gate, which is the part that matters, is the same one the relax tools use.
#
# TWO gates, deliberately, and they are different questions. The module refuses a run
# over the line unless `accept_long` is passed -- that is the model being made to show
# the person an estimate -- and the agent's own gate then asks the person to approve
# that particular call. Neither substitutes for the other, and the module's refusal is
# raised above the gate so nobody is asked about a run that was never going to start.

# The designed structure is written beside its source rather than over it: the input is
# what every number in the reply is a difference against.
def _designed_name(source: str) -> str:
    return f"{source.rsplit('.', 1)[0]}-designed.pdb"


# One seed, fixed, and not the model's to choose. PyRosetta's default is a random seed,
# and a design nobody can reproduce is a design nobody can check; measured on 26 Dec
# 2026, the same seed gives the same sequence and the same score to three decimals.
FASTDESIGN_SEED = 7

# Each of the four position sets takes the same two shapes: one spelling, or a list of
# them. Written once, because four copies of a type is four places to disagree.
_POSITION_LIST = {"anyOf": [{"type": "string"},
                            {"type": "array", "items": {"type": "string"}}]}


def _fastdesign_positions(text: str, value, what: str):
    """One of the position sets, as the module wants it, from either language.

    `A:44`, `A44`, `A:40-48`, `A:*` or a list of those is the module's own spelling and
    is passed through untouched -- it is the only one that survives a ligand being
    dropped, because it is the file's numbering and not Rosetta's. A selection
    expression (`chain A and resi 40-48`) is resolved here through the same `select`
    every other tool uses, so the agent does not have to learn a second language for
    this one tool.
    """
    if value is None or value == "" or value == []:
        return None
    try:
        rosetta_design.parse_positions(value)
        return value
    except rosetta_design.DesignError as error:
        if not isinstance(value, str):
            raise ToolError(f"`{what}`: {error}") from error
        why = str(error)
    try:
        found = headless.select(text, value)
    except HeadlessError as error:
        # A value with a space in it was meant as a selection, so the selection
        # language's own complaint ("nothing in this structure matches...") is the
        # useful one. Anything else was meant as a position, and the module's
        # complaint names the forms that work. Showing both would make the model
        # choose which of two sentences was about its mistake.
        raise ToolError(f"`{what}`: {error if ' ' in value.strip() else why}") from None
    labels = list(found.get("labels") or [])
    if found.get("truncated"):
        raise ToolError(
            f"`{what}` selected more than 400 residues, which is where `select` stops "
            "listing them. Name them in the file's own numbering instead (`A:1-120`), "
            "so that what is designed is what you asked for and not the first 400 of it.")
    if not labels:
        raise ToolError(f"`{what}`: nothing in this structure matches {value!r}.")
    return labels


def _fastdesign_numbers(context: ToolContext, args: dict):
    """(file, text, chain, cycles, the sets, the estimate) for a call, or a refusal.

    Everything that can be known without PyRosetta, so that a call which cannot work
    is refused before the person is asked to accept anything.
    """
    file = _name(args.get("file"))
    text = _text(context, file)
    cycles = args.get("cycles", 1)
    if isinstance(cycles, bool) or not isinstance(cycles, int) or not 1 <= cycles <= 10:
        raise ToolError("`cycles` is a whole number from 1 to 10. Each one is four rounds of "
                        f"pack-and-minimise; {cycles!r} is not a count of them. Three cost 5.4x "
                        "one, measured, not 3x.")
    chain = str(args.get("chain") or "")
    # `held` is this tool's word and `fixed` is the module's; both are accepted, because
    # a set named in an argument the tool ignored is a region that was not held at all.
    sets = {
        "designable": _fastdesign_positions(text, args.get("designable"), "designable"),
        "repack_only": _fastdesign_positions(text, args.get("repack_only"), "repack_only"),
        "fixed": _fastdesign_positions(text, args.get("held", args.get("fixed")), "held"),
        "coordinate_constrain": _fastdesign_positions(
            text, args.get("coordinate_constrain"), "coordinate_constrain"),
    }
    try:
        found = rosetta_design.estimate(
            text, designable=sets["designable"], repack_only=sets["repack_only"],
            fixed=sets["fixed"], chain=chain, cycles=cycles)
        # Can the springs be made? Asked here so that a typo in a held region is not
        # found after somebody has approved a quarter of an hour of their laptop.
        rosetta_design.constrained_positions(text, sets["coordinate_constrain"], chain)
    except rosetta_design.DesignError as error:
        raise ToolError(str(error)) from error
    return file, text, chain, cycles, sets, found


def _fastdesign_is_long(context: ToolContext, args: dict) -> bool:
    return rosetta_design.needs_request(_fastdesign_numbers(context, args)[5])


def _refuse_fastdesign_before_asking(context: ToolContext, args: dict) -> None:
    """What is certain and free: no PyRosetta, a bad argument, or a run over the line.

    The last one is the module's own sentence, from `over_the_line`, so the refusal the
    person would have read after approving is the one the model reads instead.
    """
    ok, why = rosetta_design.available()
    if not ok:
        raise ToolError(why)
    _, _, _, cycles, _, found = _fastdesign_numbers(context, args)
    if rosetta_design.needs_request(found) and not args.get("accept_long"):
        raise ToolError(rosetta_design.over_the_line(found, cycles))


def _fastdesign_request_text(context: ToolContext, args: dict) -> str:
    """What the person is shown when they are asked to accept a long design."""
    try:
        _, _, _, cycles, _, found = _fastdesign_numbers(context, args)
    except ToolError as error:
        return f"This runs Rosetta FastDesign on this computer, and cannot be sized: {error}"
    return (f"This redesigns {found['designable_count']} position(s) of "
            f"{_name(args.get('file'))} with Rosetta FastDesign on THIS computer's CPU, not "
            f"on AWS: an estimated {found['minutes']:g} minutes "
            f"({found['buried_count']} of the positions are buried, which is the expensive "
            f"kind, over {cycles} cycle(s)). It is stopped if it is still going after "
            f"{rosetta_design.CEILING_MINUTES} minutes, and nothing is returned for a run "
            "that is stopped. A run this long heats a laptop and takes its memory. "
            + ("This size was not measured, so the estimate is an extrapolation."
               if not found["measured"] else
               "The estimate sits above every run it was fitted to, by 1.0x to 3.9x, so it "
               "is likely to take less."))


@tool(
    "fastdesign",
    """Redesign chosen side chains with Rosetta FastDesign: PyRosetta over ref2015, on THIS computer's CPU. Writes the result as `<file>-designed.pdb`. `held` holds identity and torsions, `coordinate_constrain` holds position -- a pre-organised base kept still while a marginally stable lid is designed against it. Anything unnamed is repacked, not designed. Minutes.

WHAT ITS NUMBERS DO NOT PROVE. The score drop is the relax, not the design: ubiquitin lands between -251 and -301 REU whether 3 positions are designed or all 76, repacking 76 side chains and minimising does that with no design at all. ref2015 is Rosetta Energy Units -- not a free energy, not a Kd, not a ddG -- comparable only as a difference between runs whose settings agree (`comparable_when`). Nothing here predicts switching: only the closed state is designed. A designed sequence is unvalidated until a fold check (`predict_structure`). `findings` says what was dropped (waters always).

Refused by name, with the install command, where PyRosetta is absent. Over 15 estimated minutes it stops for the person and needs `accept_long`. Playbook `fastdesign`, manual `tool-manuals-design-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A PDB file in the workspace"},
            "designable": {
                "description": "Positions that may change amino acid, in the FILE's "
                               "numbering: `A:44`, `A:40-48`, `A:*`, a list of those, or a "
                               "selection (`chain A and resi 40-48`).",
                **_POSITION_LIST},
            "held": {
                "description": "Positions left alone: not designed, not repacked, backbone "
                               "and chi not minimised. Holds identity and torsions, NOT "
                               "coordinates (that is `coordinate_constrain`).",
                **_POSITION_LIST},
            "repack_only": {
                "description": "Side chain re-placed, identity kept. Anything unnamed is "
                               "already this.",
                **_POSITION_LIST},
            "coordinate_constrain": {
                "description": "CA atoms sprung to where they started, so a pre-organised "
                               "region stays put. `rmsd_constrained` says how far it went.",
                **_POSITION_LIST},
            "chain": {"type": "string",
                      "description": "Which chain a bare residue number means."},
            "cycles": {"type": "integer",
                       "description": "FastDesign cycles, 1 to 10. Default 1. Three cost "
                                      "5.4x one, not 3x."},
            "accept_long": {"type": "boolean",
                            "description": "Required over 15 estimated minutes, and only "
                                           "after the person has seen the estimate; they are "
                                           "then asked as well."},
        },
        "required": ["file", "designable"],
    },
    cost="long",
    free_when=lambda context, args: not _fastdesign_is_long(context, args),
)
def fastdesign(context: ToolContext, args: dict) -> dict:
    file, text, chain, cycles, sets, found = _fastdesign_numbers(context, args)
    limit = (rosetta_design.CEILING_MINUTES if rosetta_design.needs_request(found)
             else rosetta_design.DEFAULT_LIMIT_MINUTES)
    out = _designed_name(file)
    try:
        # Always the child process: it is the only version that can be stopped at the
        # limit, and the only one that can use another interpreter when this build's
        # own Python has no PyRosetta wheel (PROTEINCAD_ROSETTA_PYTHON).
        done = rosetta_design.fastdesign_isolated(
            text, max_minutes=limit, designable=sets["designable"],
            repack_only=sets["repack_only"], fixed=sets["fixed"],
            coordinate_constrain=sets["coordinate_constrain"], chain=chain, cycles=cycles,
            accept_long=bool(args.get("accept_long")), seed=FASTDESIGN_SEED)
    except rosetta_design.DesignError as error:
        raise ToolError(str(error)) from error
    pdb = done.pop("pdb", "")
    if not pdb.strip():
        raise ToolError("the design finished but returned no structure, so there is nothing "
                        "to save and nothing to check. Nothing was written.")
    path = context.campaign.write_file(out, _carry(context, pdb, file))
    return {"file": path.name, "from": file, "seed": FASTDESIGN_SEED,
            "limit_minutes": float(limit), **done}


@tool(
    "coupling_plan",
    """The experiment that would show a two-state ion design's binding and motion are ONE event, written down before there is anything to measure. Run it when about to report a two-state ion design, with the same `states` and `predictions` you gave `switch_evidence`, plus `ion`, `across`, `hold_still`. Free.

Required, with no default (each moves every result that depends on it): `r0` (your dye pair's Forster distance in A: a pair NAMED instead of measured is refused), `reach` (how far the dye sits from its residue), `kd_tolerance_fold` (set before the titration, not after).
COMPUTED: which residue pairs across the hinge would report the motion as a distance a dye pair could see; per condition a RANGE of distance and efficiency; `separable` (true only when the two ranges, each widened by `reach`, do not touch); a control pair inside `hold_still` that must NOT separate; the donor-disrupting mutant's sequence. NOT COMPUTED: `controls`, seven bench measurements all `required_not_run`; `decision_rule` says coupling may be claimed only when all hold.
No populations: `separable` means a few widened ranges do not touch and nothing more. It does not say the mutant loses the site (a prediction for the bench).

Playbook `reading-switch-evidence`; the former full manual: `tool-manuals-switch-reference`.""",
    {
        "type": "object",
        "properties": {
            "states": {
                "type": "array",
                "description": "The two designed endpoints, as `switch_evidence` takes "
                               "them. One must hold the ion and the other must not.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string",
                                 "description": "What this state is called, e.g. `closed`"},
                        "file": {"type": "string",
                                 "description": "A workspace file holding it"},
                    },
                    "required": ["name", "file"],
                },
            },
            "predictions": {
                "type": "array",
                "description": "Structures predicted FROM THE DESIGNED SEQUENCE, several "
                               "per condition. Every distance here is measured in these, "
                               "never in the two designed backbones. Exactly two "
                               "conditions, one expecting each state.",
                "items": {
                    "type": "object",
                    "properties": {
                        "condition": {"type": "string",
                                      "description": "What this was predicted under, e.g. "
                                                     "`zinc` or `apo`"},
                        "expect": {"type": "string",
                                   "description": "The name of the state this condition is "
                                                  "meant to produce"},
                        "file": {"type": "string", "description": "A workspace file"},
                        "name": {"type": "string",
                                 "description": "A label for this sample. Optional."},
                    },
                    "required": ["condition", "expect", "file"],
                },
            },
            "ion": {"type": "string",
                    "description": "The metal, as `metal_site` takes it: `ZN`, or one of "
                                   "several as chain-name-number (`A-ZN-301`). It is what "
                                   "says which state is the bound one."},
            "across": {"type": "string",
                       "description": "One side of the hinge, as a selection (`resi 1-75`) "
                                      "-- the same argument `metal_site` takes. A reporter "
                                      "pair is a pair that spans it. Required."},
            "hold_still": {"type": "string",
                           "description": "The lobe that does not move, as a selection. The "
                                          "control pair that must NOT separate comes out of "
                                          "it. Required."},
            "r0": {"type": "number",
                   "description": "Forster distance of your dye pair, in angstroms. "
                                  "REQUIRED, no default; a pair named instead of measured "
                                  "is refused."},
            "reach": {"type": "number",
                      "description": "How far the dye can sit from its residue, in "
                                     "angstroms: linker plus accessible volume. REQUIRED, "
                                     "no default. Each condition's range is widened by it "
                                     "before anything is called separable."},
            "kd_tolerance_fold": {"type": "number",
                                  "description": "Agreement required between the FRET "
                                                 "titration's apparent constant and the "
                                                 "independent binding constant, as a fold "
                                                 "difference. REQUIRED, no default."},
            "label_sites": {"type": "array",
                            "description": "A pair you have already chosen, as two residue "
                                           "labels (`[\"A42\", \"A118\"]`). Checked "
                                           "against the same rejections and refused with "
                                           "the reason if it is a donor, inside the shell, "
                                           "buried, or on one lobe.",
                            "items": {"type": "string"}},
            "cutoff": {"type": "number",
                       "description": "Furthest a donor may be from the ion, in angstroms. "
                                      "Default 3.0, as `metal_site`."},
            "shell_clearance": {"type": "number",
                                "description": "How far from the ion a label must sit, in "
                                               "angstroms. Default 8, an assumption."},
            "buried_sasa": {"type": "number",
                            "description": "Side-chain surface below which a residue is too "
                                           "buried to label, square angstroms. Default 20, "
                                           "an assumption."},
            "min_samples": {"type": "number",
                            "description": "Samples per condition below which no range is "
                                           "read as a range. Default 3."},
            "limit": {"type": "number",
                      "description": "How many reporter pairs to list. Default 12; the "
                                     "ranking is over every candidate either way."},
        },
        "required": ["states", "predictions", "ion", "across", "hold_still", "r0", "reach",
                     "kd_tolerance_fold"],
    },
    cost="cpu",
)
def coupling_plan(context: ToolContext, args: dict) -> dict:
    def rows(key: str, what: str) -> list:
        given = args.get(key) or []
        if not isinstance(given, list):
            raise ToolError(f"`{key}` is a list of {what}")
        out = []
        for index, entry in enumerate(given):
            if not isinstance(entry, dict):
                raise ToolError(f"every {what} is an object with a `file`")
            name = _name(entry.get("file"))
            row = {key: value for key, value in entry.items() if key != "file"}
            row["structure"] = {"text": _text(context, name), "name": name}
            row.setdefault("name", f"{entry.get('condition') or what}-{index + 1}")
            out.append(row)
        return out

    states = []
    for index, entry in enumerate(args.get("states") or []):
        if not isinstance(entry, dict):
            raise ToolError("every state is an object with a `name` and a `file`")
        name = _name(entry.get("file"))
        states.append({
            "name": str(entry.get("name") or f"state {index + 1}"),
            "structure": {"text": _text(context, name), "name": name},
        })
    try:
        # Nothing is defaulted on the way through: `r0`, `reach`,
        # `kd_tolerance_fold`, `across` and `hold_still` are refused by the core,
        # in the core's words, so the two agents refuse the same request the
        # same way.
        return headless.coupling_plan(
            states, rows("predictions", "prediction"),
            ion=str(args.get("ion") or ""), across=args.get("across"),
            hold_still=args.get("hold_still"), r0=args.get("r0"),
            reach=args.get("reach"), kd_tolerance_fold=args.get("kd_tolerance_fold"),
            label_sites=args.get("label_sites"), cutoff=args.get("cutoff"),
            shell_clearance=args.get("shell_clearance"),
            buried_sasa=args.get("buried_sasa"), min_samples=args.get("min_samples"),
            limit=args.get("limit"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "site_competition",
    """Does the key actually throw the latch off? For a LOCKR-style switch: does a key peptide compete for the same groove the latch sits in. Free, no GPU. `core` and `latch` are SELECTIONS (a latch is a stretch of the same chain as its core: `chain A and resi 100-130`), `key` the peptide, `open_file` the opened state, `cutoff`, `skip_adjacent` (the peptide bond latch-to-core is not packing), `modes`.
`groove_overlap` is the decisive number: if the key touches under about a third of the core surface the latch sits on, the two are not competing for one site and no affinity tuning will make it switch. `not_computed` says every time that the free-energy comparison (key tighter than the tethered latch) was not computed: carry it into the report.

Playbook `latch-key-switch`; the former full manual: `tool-manuals-design-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string",
                     "description": "The caged state: the core with the latch on it"},
            "core": {"type": "string",
                     "description": "Selection for the core the latch is caged against, "
                                    "e.g. `chain A and resi 1-95`"},
            "latch": {"type": "string",
                      "description": "Selection for the part that comes off, e.g. "
                                     "`chain A and resi 100-130`"},
            "open_file": {"type": "string",
                          "description": "The key-bound state. Leave it out to check the "
                                         "latch side alone while the key is still being "
                                         "designed."},
            "key": {"type": "string",
                    "description": "Selection for the key within `open_file`"},
            "cutoff": {"type": "number",
                       "description": "Contact cutoff in angstroms (default 4.5). Use 8 for "
                                      "bare backbones, which have no side chains to close "
                                      "the gap."},
            "skip_adjacent": {"type": "integer",
                              "description": "How many residues either side of a cut within "
                                             "one chain to ignore (default 1). The peptide "
                                             "bond joining a latch to its core is not an "
                                             "interface contact."},
            "modes": {"type": "integer",
                      "description": "How many elastic-network modes to read the latch's "
                                     "motion against (default 4)"},
        },
        "required": ["file", "core", "latch"],
    },
    cost="cpu",
)
def site_competition(context: ToolContext, args: dict) -> dict:
    closed_name = _name(args.get("file"))
    closed_text = _text(context, closed_name)
    open_name = args.get("open_file")
    open_text = ""
    if open_name:
        open_name = _name(open_name)
        open_text = _text(context, open_name)
    try:
        return headless.competition(
            closed_text, closed_name=closed_name,
            core=args.get("core"), latch=args.get("latch"),
            open_text=open_text, open_name=open_name or "open.pdb", key=args.get("key"),
            cutoff=args.get("cutoff"), skip_adjacent=args.get("skip_adjacent"),
            modes=_as_int(args.get("modes")) or 4)
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "find_placement",
    """Where does this part go? Sweep the arrangement and score every one, instead of guessing one and checking it: `place`, done properly. Every radius x turn x rise is scored by the packing measure the rotational landscape uses and the best clash-free one is written out, ready for `fold_design`. Free, no GPU. Same frame as `place` and `residue_geometry`: a radius out from the axis, an angle round it, a rise along it.

`move` names the part (chains or a selection); `radius`, `turn`, `rise` set the ranges (a part whose centroid is on the axis, such as a ring, has no radius to sweep; give `rise` for anything that must sit at a height); `axis`; `keep` the rows returned; `name` the output file.
`require` puts YOUR criterion in the sweep, tested on every arrangement before the ranking: a list of `{between, and, max_distance | min_distance | min_contacts, cutoff}`, each side a chain id, a selection, or residue labels as a LIST (["A41"]). Without it the best packing says what fits, not whether your two carboxylates share a calcium: do not read `top` and measure rows by hand.
Read `best_clear` (null: nothing clear; widen the radius or add a rise), `top` and `top_is` (several within a few per cent = the score is not deciding), `clash_free`, and with `require` the `required` block (`across_the_sweep`). It is arrangement, not design: nothing about the interface is chosen until `fold_design`.

Playbook `place-and-assemble-parts`; the former full manual: `tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string",
                     "description": "A workspace file holding the part and what it goes against"},
            "move": {"description": "The chains to place. Ids separated by commas or spaces.",
                     "anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "radius": {"type": "object",
                       "description": "{min, max, step} in angstroms. Distance of the "
                                      "moving part's centroid from the axis."},
            "turn": {"type": "object",
                     "description": "{min, max, step} in degrees about the axis "
                                    "(default a whole turn at 15)"},
            "rise": {"type": "object",
                     "description": "{min, max, step} in angstroms along the axis "
                                    "(default none -- the height is left alone)"},
            "axis": {"type": "object",
                     "description": "Override the axis: {direction: [x,y,z], point: [x,y,z]}. "
                                    "Defaults to the assembly's measured symmetry axis."},
            "require": {
                "type": "array",
                "description": "Conditions every arrangement is tested against before the "
                               "ranking. Each is {between, and} plus at least one of "
                               "max_distance, min_distance, min_contacts.",
                "items": {"type": "object", "properties": {
                    "between": {"description": "One side: chain ids, a selection, or a "
                                               "list of residue labels",
                                "anyOf": [{"type": "string"},
                                          {"type": "array", "items": {"type": "string"}}]},
                    "and": {"description": "The other side, written the same way",
                            "anyOf": [{"type": "string"},
                                      {"type": "array", "items": {"type": "string"}}]},
                    "max_distance": {"type": "number",
                                     "description": "Closest heavy-atom approach must be "
                                                    "no more than this, in angstroms"},
                    "min_distance": {"type": "number",
                                     "description": "... and no less than this"},
                    "min_contacts": {"type": "integer",
                                     "description": "Heavy-atom pairs within `cutoff` "
                                                    "must be at least this many"},
                    "cutoff": {"type": "number",
                               "description": "What counts as a contact, in angstroms "
                                              "(default 4.5)"},
                }, "required": ["between", "and"]},
            },
            "keep": {"type": "integer",
                     "description": "How many of the ranking to return, 1-40 (default 5)"},
            "name": {"type": "string", "description": "What to call the file written"},
        },
        "required": ["file", "move"],
    },
    cost="cpu",
)
def find_placement(context: ToolContext, args: dict) -> dict:
    source = _name(args.get("file"))
    text = _text(context, source)
    try:
        found = headless.fit(text, name=source, move=args.get("move"),
                             radius=args.get("radius"), turn=args.get("turn"),
                             rise=args.get("rise"), axis=args.get("axis"),
                             keep=_as_int(args.get("keep")) or 5,
                             require=args.get("require"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    pdb = found.pop("pdb", "")
    if pdb:
        out = _name(args.get("name") or f"{source.rsplit('.', 1)[0]}-fitted.pdb")
        found["file"] = context.campaign.write_file(
            out, _carry(context, pdb, source)).name
    return found


@tool(
    "normal_modes",
    """Which way a structure bends most easily, where it hinges, and whether the joint you think you built is the joint you built. An elastic network over the Ca atoms (equal springs within `cutoff`, 15 A): seconds, no GPU, no money. Call it before committing a GPU, and on a design that came back (`scan_landscape` holds both parts rigid and cannot see a bend).

Read `collectivity` first (near 0 = a loop flapping, not a mechanism). For a collective mode `hinges` are the pivot; `moves_most`, `per_chain`; `pivot_centroid` and `hinge_axis` (`explained` says whether the mode is a rotation there). `parts` (selections) adds `per_part`. `hinge: {fixed, moving, pivot}` asks whether two lobes of ONE chain hinge about a place you name (never cut the chain): per mode `turn` (`direction`, `point`, `pitch`, `kind`) is the axis for a `group_rotation` potential; read `requested.best_mode_overlap` and `reads_as`, never `requested.overlap`; give `axis` to test a design against its intended hinge. `moving` (chains or a selection) adds `joint`: `slide_over_turn` well under 1 = prismatic, well over 1 = revolute, near 1 = neither.
Check `converged` and `unconverged` first (raise `iterations`, 140 for calmodulin). Not a force field: eigenvalues are ratios (`stiffness_vs_softest`), never energies.

Playbook `bend-and-joint-check`; every field and its caveat: `tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "chains": {"description": "Restrict the network to these chains. Default all "
                                      "of them. Naming a part -- a rotor rather than a "
                                      "whole motor -- is usually the better question, and "
                                      "is how to get under the size limit.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "modes": {"type": "integer",
                      "description": "How many of the lowest modes to return, 1-24 "
                                     "(default 6). The lowest two or three are usually "
                                     "the whole story."},
            "moving": {"description": "The chains whose motion against the rest is the "
                                      "joint in question. Adds the `joint` block.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "parts": {"type": "array",
                      "description": "Selections to report on the way `per_chain` reports "
                                     "chains: each is chain ids, a selection expression "
                                     "like `resi 1-75`, or residue labels. Every mode "
                                     "gains `per_part`, keyed by what each was read as. "
                                     "Up to 12.",
                      "items": {"anyOf": [{"type": "string"},
                                          {"type": "array", "items": {"type": "string"}}]}},
            "hinge": {"type": "object",
                      "description": "A hinge inside one chain: the lobe that holds still, "
                                     "the lobe that swings and the residues it swings "
                                     "about, each a selection on the chain as it is "
                                     "(nothing is cut out). Adds the `hinge` block: per "
                                     "mode, how much each lobe moves and deforms, the "
                                     "overlap with the two lobes counter-rotating about "
                                     "the pivot, and each mode's own axis. Not the same "
                                     "as `moving`, which is the older one-sided question.",
                      "properties": {
                          "fixed": {"description": "The lobe held still: a selection like "
                                                   "`resi 1-75`, chain ids, or residue "
                                                   "labels.",
                                    "anyOf": [{"type": "string"},
                                              {"type": "array", "items": {"type": "string"}}]},
                          "moving": {"description": "The lobe that swings, written the same "
                                                    "way. Must not overlap `fixed`.",
                                     "anyOf": [{"type": "string"},
                                               {"type": "array", "items": {"type": "string"}}]},
                          "pivot": {"description": "The residues of the joint itself. The "
                                                   "turn is about the centroid of their "
                                                   "alpha carbons. May sit between the "
                                                   "lobes or inside one.",
                                    "anyOf": [{"type": "string"},
                                              {"type": "array", "items": {"type": "string"}}]},
                          "axis": {"description": "The axis the lobes turn about, through "
                                                  "the pivot: a direction [x,y,z], or an "
                                                  "object with that as `direction` (a mode's "
                                                  "`turn` or `hinge_axis` can be handed "
                                                  "straight back; its `point` is not used). "
                                                  "Default: fitted from the modes, which "
                                                  "makes the overlap a ceiling -- name the "
                                                  "one the design means to test it.",
                                   "anyOf": [{"type": "array", "items": {"type": "number"}},
                                             {"type": "object"}]},
                          "share": {"type": "number",
                                    "description": "How the turn is divided, 0 to 1. "
                                                   "Default 0.5: the lobes counter-rotate "
                                                   "equally. 1 turns the moving lobe and "
                                                   "holds the fixed one still."},
                      },
                      "required": ["fixed", "moving", "pivot"]},
            "axis": {"type": "object",
                     "description": "Override the axis the slide and turn are measured "
                                    "along: {direction: [x,y,z], point: [x,y,z]}. Defaults "
                                    "to the assembly's measured symmetry axis, the same "
                                    "one assembly_axis reports."},
            "cutoff": {"type": "number",
                       "description": "Spring cutoff in angstroms (default 15). Below "
                                      "about 12 the network starts to come apart on loops "
                                      "and the lowest modes become local flapping."},
            "iterations": {"type": "integer",
                           "description": "Lanczos steps. Leave unset unless a mode came "
                                          "back unconverged; the default is sized for the "
                                          "number of modes asked for."},
        },
        "required": ["file"],
    },
    cost="cpu",
)
def normal_modes(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.modes(
            text, name=name, chains=args.get("chains"),
            count=_as_int(args.get("modes")) or 6,
            moving=args.get("moving"), axis=args.get("axis"),
            cutoff=args.get("cutoff"), iterations=_as_int(args.get("iterations")) or None,
            parts=args.get("parts"), hinge=args.get("hinge"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "segment_stability",
    """Which stretch of a chain gives way first: dG_open per residue in kcal/mol, from a COREX-style partial-unfolding ensemble and a contact model (`web/src/core/opening.js`; dG_open is what hydrogen-deuterium exchange reports). Free, no GPU, seconds (3 s for 214 residues, 12 s for 1000). THE LID TOOL: on adenylate kinase `soft_segments` over the whole chain found the mobile LID unaided, open and closed.

TRUST THE RANKING, NOT THE VALUE -- the reply's `caveat` is the model's own sentence about this and belongs in any report that quotes a number from here. `segment` (a selection -- the lid) adds `attached`: dG_open with the REST OF THE CHAIN PRESENT, and whether it sits below the global plateau (opens locally) or on it (a core element). The segment is never run alone: that gives a meaningless negative number, and a structure whose folded state fails the model's own check is refused.

NOT computed (`not_computed` says it again): no lid stability free energy, open/closed population, Kd, rate, barrier or ligand term, and never evidence that something switches (that is `switch_evidence`). Name every chain packed against the lid in `chain`. A segment that does not come out soft has not been shown rigid: the NMP domain of adenylate kinase is missed. Not for a bare design backbone or for ranking two designs by absolute kcal/mol.

Playbook `segment-stability`; the former full manual: `tool-manuals-shift-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "The workspace file to measure"},
            "chain": {"description": "Which chain or chains to analyse. Default: the largest "
                                     "protein chain. The ensemble's folded state is built "
                                     "only from the residues analysed, so name the partners "
                                     "too (`[\"A\", \"B\"]`) when the lid packs against "
                                     "another chain.",
                      "anyOf": [{"type": "string"},
                                {"type": "array", "items": {"type": "string"}}]},
            "segment": {"description": "The lid: a selection (`chain A and resi 118-167`) or "
                                       "a list of residue labels (`[\"A118\", \"A119\"]`). At "
                                       "least three residues of the chain being analysed. "
                                       "Reported attached to that chain, never on its own.",
                        "anyOf": [{"type": "string"},
                                  {"type": "array", "items": {"type": "string"}}]},
            "max_open": {"type": "integer",
                         "description": "How many folding units may be open at once in the "
                                        "states enumerated, 1 to 5. Default 3; 4 lets a lid "
                                        "of several units come apart together and costs about "
                                        "three times the time. `self_checks.residual` says "
                                        "whether it was enough."},
            "max_units": {"type": "integer",
                          "description": "How many folding units the chain is cut into at "
                                         "secondary-structure boundaries, 6 to 16. Default "
                                         "14. Fewer units is a coarser answer and fewer "
                                         "states; `open_alone` is reported per unit, so this "
                                         "sets the resolution of the ranking."},
            "partitions": {"type": "integer",
                           "description": "How many shifted sets of unit boundaries to average "
                                          "over, 1 to 7. Default 1. Above 1 a residue gets a "
                                          "stability of its own rather than its unit's, at "
                                          "that many times the time."},
            "residual_limit": {"type": "number",
                               "description": "How much of the ensemble may sit in the "
                                              "outermost shell of states enumerated before "
                                              "the run is refused as unconverged. Default "
                                              "0.05, a convention, and echoed back."},
        },
        "required": ["file"],
    },
    cost="cpu",
)
def segment_stability(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.segment_stability(
            text, name=name, chain=args.get("chain"), segment=args.get("segment"),
            max_open=args.get("max_open"), max_units=args.get("max_units"),
            partitions=args.get("partitions"), residual_limit=args.get("residual_limit"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "residue_geometry",
    """Where every residue sits in the frame a motor is described in: distance
from the axis, angle round it, height along it, and the coordinates themselves.

`measure_structure` gives one centre of mass for the whole thing and
`inspect_site` gives you labels. Neither answers "which residues line the pore"
or "how far out does this helix sit", which for a part that turns about an axis
is most of what there is to know. Sort by `radius` and the smallest are the
pore lining -- those are the residues a shaft would rub against, and the ones
whose chemistry decides whether it turns or sticks.

The axis is measured from the WHOLE structure by default, so narrowing `chains`
picks which residues come back without changing what they are measured
against. Angles are counted from the first chain's centre of mass.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "chains": {"description": "Which chains to report. Default all of them.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "site": {"description": "Narrow further to a selection expression or residue labels",
                     "anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "axis_chains": {"description": "Measure the axis from these chains instead of all",
                            "anyOf": [{"type": "string"},
                                      {"type": "array", "items": {"type": "string"}}]},
            "axis": {"type": "object",
                     "description": "Override the axis: {direction: [x,y,z], point: [x,y,z]}"},
            "limit": {"type": "integer",
                      "description": "Rows to return, up to 2000 (default 400). The summary "
                                     "covers every residue either way."},
        },
        "required": ["file"],
    },
)
def residue_geometry(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.geometry(text, name=name, chains=args.get("chains"),
                                 site=args.get("site"), axis=args.get("axis"),
                                 axis_chains=args.get("axis_chains"),
                                 limit=int(args.get("limit") or 400))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "measure_interface",
    """What two sets of chains actually do to each other: the closest approach,
how many atom pairs fall within each distance band, and which residues are
involved.

Use this instead of asking inspect_site for `chain A and within 4.5 of chain
B`. That is a selection, so when nothing is within 4.5 angstroms it answers
"nothing matches" -- which reads like a broken query and is actually a finding
you cannot see. A backbone that has not been sequenced has no side chains, so
neighbouring subunits genuinely sit 4-6 angstroms apart; the thing worth
knowing is how close they come and over how much surface, and that is a
measurement rather than a selection.

The verdict grades both together, because distance alone cannot tell a packed
backbone interface from two parts that merely pass near each other.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "between": {"description": "One side: chain ids, a selection expression "
                                       "like `chain A and resi 100-130`, or a list of "
                                       "residue labels",
                        "anyOf": [{"type": "string"},
                                  {"type": "array", "items": {"type": "string"}}]},
            "and": {"description": "The other side, written the same way",
                    "anyOf": [{"type": "string"},
                              {"type": "array", "items": {"type": "string"}}]},
            "cutoff": {"type": "number",
                       "description": "Contact distance in angstroms (default 4.5). Use 8 "
                                      "on bare backbones: two helices pack about 10 "
                                      "angstroms apart and without side chains the closest "
                                      "Cα pair is 5 to 6, so 4.5 finds nothing."},
            "skip_adjacent": {"type": "integer",
                              "description": "When both sides come out of one chain, how "
                                             "many residues either side of the cut to "
                                             "ignore (default 1). The peptide bond joining "
                                             "a latch to its core is 1.3 angstroms and is "
                                             "not an interface contact; without this it "
                                             "would be the tightest one reported."},
        },
        "required": ["file", "between", "and"],
    },
)
def measure_interface(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.interface(text, name=name, between=args.get("between"),
                                  and_=args.get("and"),
                                  cutoff=float(args.get("cutoff") or 4.5),
                                  skip_adjacent=args.get("skip_adjacent"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "soften_interface",
    """How hard a mobile lid is stuck to the part it rests on, as a SERIES of variants rather than one number. Free, instant. `segment` is the lid, `base` what it sits on (chains, a selection, or residue labels). Per rung -- the segment with 0, 8, 11 or 14 residues off its C-terminus (`truncate`) -- the buried area, contacts and buried hydrophobics left; plus `softening_candidates`, the apolar side chains the base buries, biggest first.
A PROXY FOR INTERFACE STRENGTH AND NOTHING ELSE: an ORDER between variants of one design, never an on-rate, a Kd, a ddG or evidence that anything switches. It reads ONE conformation. Long form: `tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A structure in the workspace"},
            "segment": {"description": "The mobile lid: chain ids, a selection like "
                                       "`chain A and resi 88-120`, or residue labels",
                        "anyOf": [{"type": "string"},
                                  {"type": "array", "items": {"type": "string"}}]},
            "base": {"description": "What it rests on, written the same way",
                     "anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "ligand": {"description": "What the lid closes on, so a truncation stays clear of "
                                      "it. Default: every ligand and ion in the file.",
                       "anyOf": [{"type": "string"},
                                 {"type": "array", "items": {"type": "string"}}]},
            "truncate": {"description": "Residues to take off the segment's end, one rung each. "
                                        "Default [0, 8, 11, 14]; 0 is always measured.",
                         "anyOf": [{"type": "integer"},
                                   {"type": "array", "items": {"type": "integer"}}]},
            "truncate_from": {"type": "string", "enum": ["C", "N"],
                              "description": "Which end they come off (default C)."},
            "cutoff": {"type": "number",
                       "description": "Contact distance, angstroms (default 4.5). Use 8 on a "
                                      "bare backbone."},
            "skip_adjacent": {"type": "integer",
                              "description": "Residues either side of the cut left out of the "
                                             "base (default 1): the peptide bond joining a lid "
                                             "to its base is not an interface contact."},
            "ligand_shell": {"type": "number",
                             "description": "How close to the ligand a cut is refused "
                                            "(default 4.5 A)."},
            "allow_cut_into_ligand_shell": {
                "type": "boolean",
                "description": "Measure such a truncation anyway; it changes the binding site, "
                               "not just the interface."},
            "min_buried_side_chain": {
                "type": "number",
                "description": "Side-chain area the base must bury for a position to count "
                               "(default 20 square angstroms)."},
            "limit": {"type": "number", "description": "Rows per list. Default 20."},
        },
        "required": ["file", "segment", "base"],
    },
)
def soften_interface(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        return headless.soften_interface(
            text, name=name, segment=args.get("segment"), base=args.get("base"),
            ligand=args.get("ligand"), truncate=args.get("truncate"),
            truncate_from=args.get("truncate_from"), cutoff=args.get("cutoff"),
            skip_adjacent=args.get("skip_adjacent"), ligand_shell=args.get("ligand_shell"),
            allow_cut_into_ligand_shell=args.get("allow_cut_into_ligand_shell"),
            min_buried_side_chain=args.get("min_buried_side_chain"), limit=args.get("limit"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error


@tool(
    "merge_structures",
    """Put several workspace files into ONE file, each placed where you say: how a machine is assembled from parts designed separately (an axle from one run, a ring from another). `parts`: each `{file, chains, turn, rise, shift, copies, axis, as_chain}`: `turn` degrees about the axis, `rise` and `shift` translations, `copies` written several times round the axis. The reply gives the chain ids each part ended up with (every later call names them) and the clash count.
`as_chain: "A"` writes parts as ONE chain (two lobes for `link_lobes` or a linker diffusion): renumbered from 1, the next part at the next hundred; `linker_contig_example` gives the contig. Arrangement only: nothing docked, no interface designed until `fold_design`, nothing known about the site until `score_site`.

Playbook `place-and-assemble-parts`; the former full manual: `tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "parts": {
                "type": "array",
                "description": "Two or more structures to combine, in order",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string", "description": "A workspace file"},
                        "chains": {"description": "Which chains to take. Default all.",
                                   "anyOf": [{"type": "string"},
                                             {"type": "array",
                                              "items": {"type": "string"}}]},
                        "as_chain": {"type": "string",
                                     "description": "One letter. Write everything this part "
                                                    "has as that one chain, numbered so it "
                                                    "does not repeat what an earlier part "
                                                    "of the same chain has, with room "
                                                    "between them for a linker. Default: "
                                                    "keep the part's own chains."},
                        "copies": {"type": "integer",
                                   "description": "Write it this many times, arranged "
                                                  "round the axis (default 1)"},
                        "turn": {"type": "number", "description": "Degrees about the axis"},
                        "rise": {"type": "number", "description": "Angstroms along the axis"},
                        "copy_rise": {"type": "number",
                                      "description": "Further angstroms along the axis per "
                                                     "copy, for a helical stack"},
                        "shift": {"type": "array", "items": {"type": "number"},
                                  "description": "Explicit translation [x, y, z], last"},
                        "axis": {"type": "object",
                                 "description": "{direction: [x,y,z], point: [x,y,z]}"},
                    },
                    "required": ["file"],
                },
            },
            "name": {"type": "string", "description": "What to call the new file"},
        },
        "required": ["parts"],
    },
)
def merge_structures(context: ToolContext, args: dict) -> dict:
    given = args.get("parts")
    if not isinstance(given, list) or len(given) < 2:
        raise ToolError("`parts` needs at least two structures to merge")
    parts = []
    sources = []
    for entry in given:
        if not isinstance(entry, dict) or not str(entry.get("file") or "").strip():
            raise ToolError("every part needs a `file`")
        source = _name(entry["file"])
        sources.append(source)
        part = {"structure": {"text": _text(context, source), "name": source}}
        for key in ("chains", "as_chain", "copies", "turn", "rise", "copy_rise", "shift",
                    "axis"):
            if entry.get(key) is not None:
                part[key] = entry[key]
        parts.append(part)

    try:
        built = headless.merge(parts)
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    stem = sources[0].rsplit(".", 1)[0]
    out = _name(args.get("name") or f"{stem}-merged.pdb")
    path = context.campaign.write_file(out, _carry(context, built["pdb"], *sources))
    reply = {"file": path.name, "atoms": built["atoms"], "parts": built["parts"],
             "fit": built["fit"], "note": built["note"]}
    # Present only when a part was written as a chain of its own naming: which
    # numbers each such chain has, and the contig that builds a linker across it.
    for key in ("chains", "linker_contig_example"):
        if built.get(key):
            reply[key] = built[key]
    note = _placeholder_note(context, *sources)
    if note:
        reply["placeholder_input"] = True
        reply["warning"] = note
    return reply


@tool(
    "link_lobes",
    """Join two lobes with a linker diffused between them and get ONE chain back (one output chain comes from one input chain). Both lobes come back as they went in, every atom, nothing moved. A GPU job needing approval, unless `dry_run: true` (free: the file, `gap`, the contig, the numbering).

`lobes`: two entries in the order the chain runs (the first's LAST residue joins the second's FIRST), each `{file, chains, attach, turn, rise, shift, axis}`; `attach` is checked, not chosen. `length` (the linker): under the shortest that can span the gap (n residues reach at most (n+1) x 3.8 A) is refused with the numbers; left out it is the shortest spanning at most 80% of its reach: a number from geometry, not a measured optimum.
Numbering is kept; each lobe's `offset` converts a number from its own file. A ligand or ion in a lobe is not carried (`not_carried`). Then `fold_design` designs only the linker (lobes held); what came back is a backbone, not shown to fold or to hold the lobes in place.

`insert_after` (a residue of the FIRST lobe) puts the second INSIDE it rather than after it -- a lid on a surface loop. Two junctions, a linker at each; four more refusals. See the playbook.

Playbook `place-and-assemble-parts`; the former full manual: `tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "lobes": {
                "type": "array",
                "description": "Exactly two, in the order the chain runs",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string", "description": "A workspace file"},
                        "chains": {"description": "The one chain that is the lobe, when the "
                                                  "file has more than one",
                                   "anyOf": [{"type": "string"},
                                             {"type": "array", "items": {"type": "string"}}]},
                        "attach": {"description": "The residue the linker joins: the lobe's "
                                                  "last residue for the first lobe, its first "
                                                  "for the second. Checked, not chosen.",
                                   "anyOf": [{"type": "integer"}, {"type": "string"}]},
                        "turn": {"type": "number", "description": "Degrees about the axis"},
                        "rise": {"type": "number", "description": "Angstroms along the axis"},
                        "shift": {"type": "array", "items": {"type": "number"},
                                  "description": "Explicit translation [x, y, z], last"},
                        "axis": {"type": "object",
                                 "description": "{direction: [x,y,z], point: [x,y,z]}"},
                    },
                    "required": ["file"],
                },
            },
            "length": {"description": "Linker residues; with `insert_after`, `[n1, n2]`. "
                                      "Default: from the gap. Refused below the shortest "
                                      "that reaches.",
                       "anyOf": [{"type": "integer"},
                                 {"type": "array", "items": {"type": "integer"}}]},
            "insert_after": {"description": "A residue of the FIRST lobe; the second goes "
                                            "in after it.",
                             "anyOf": [{"type": "integer"}, {"type": "string"}]},
            "allow_cut_in_structure": {
                "type": "boolean",
                "description": "Insert where the cut is inside a helix or strand"},
            "num_designs": {"type": "integer", "description": "How many to generate"},
            "seed": {"type": "integer"},
            "options": {"type": "object",
                        "description": "RFdiffusion settings from design_catalogue (mode "
                                       "motif), e.g. {\"steps\": 50}"},
            "runner": {"type": "string",
                       "description": "Which runner. See design_catalogue."},
            "name": {"type": "string",
                     "description": "What to call the file the two lobes are written to"},
            "dry_run": {"type": "boolean",
                        "description": "Plan it and write the lobes file; run nothing, "
                                       "cost nothing"},
        },
        "required": ["lobes"],
    },
    cost="gpu",
    free_when=lambda context, arguments: bool(arguments.get("dry_run"))
    or _free_design(context, arguments),
)
def link_lobes(context: ToolContext, args: dict) -> dict:
    # How many lobes there should be is the shared core's to say, in the words the
    # browser agent gets, so it is not checked here.
    given = args.get("lobes") if isinstance(args.get("lobes"), list) else []
    parts, sources = [], []
    for entry in given:
        if not isinstance(entry, dict) or not str(entry.get("file") or "").strip():
            raise ToolError("no file was named")
        source = _name(entry["file"])
        sources.append(source)
        part = {"structure": {"text": _text(context, source), "name": source}}
        for key in ("chains", "attach", "turn", "rise", "shift", "axis"):
            if entry.get(key) is not None:
                part[key] = entry[key]
        parts.append(part)

    try:
        # `insert_after` and `allow_cut_in_structure` are the insertion mode, and
        # the core ignores them when they are absent: the one-junction path is
        # byte for byte the one it was.
        plan = headless.link_lobes(
            parts, length=args.get("length"), insert_after=args.get("insert_after"),
            allow_cut_in_structure=args.get("allow_cut_in_structure"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    stems = [source.rsplit(".", 1)[0] for source in sources]
    out = _name(args.get("name") or (f"{stems[0]}-{stems[1]}-lobes.pdb"
                                     if stems[0] != stems[1] else f"{stems[0]}-lobes.pdb"))
    path = context.campaign.write_file(out, _carry(context, plan.pop("pdb"), *sources))
    reply = {"file": path.name, **plan}
    note = _placeholder_note(context, *sources)
    if note:
        reply["placeholder_input"] = True
        reply["warning"] = note

    if args.get("dry_run"):
        reply["dry_run"] = True
        reply["note"] = ("nothing was run. " + plan["note"] + " Call it again without "
                         "`dry_run` to run the job.")
        return reply

    _refuse_placeholder_input(context, *sources)
    # The same spec the Design panel would build for a motif job over this file,
    # put through the same validator. `polymer` is every residue of both lobes, so
    # the crop that is sent is the whole of each; the contig is the plan's.
    spec, summary = _spec_for(context, {
        "file": path.name, "mode": "motif", "site": "polymer", "contigs": plan["contigs"],
        "length_min": plan["residues"], "length_max": plan["residues"],
        "num_designs": args.get("num_designs"), "seed": args.get("seed"),
        "options": args.get("options"), "runner": args.get("runner"),
    })
    # A contig written out in full is exempt from the time estimate, because the
    # estimate reads its length off the range. This one's length is known exactly,
    # so the estimate is run on it: the job that cannot finish is refused here,
    # not killed an hour in.
    probe = copy.deepcopy(spec)
    probe["binder"]["contigs"] = ""
    _check_it_can_finish(context, probe, str(spec.get("model") or ""))
    try:
        job = context.jobs.submit(spec)
    except ValueError as error:
        raise ToolError(str(error)) from error
    context.note("job", f"queued job {job.id}: link {plan['lobes'][0]['numbered']} to "
                        f"{plan['lobes'][1]['numbered']} through {plan['length']} residues "
                        f"via {spec.get('model')}")
    reply.update({"job": job.id, "status": job.status, "total": job.total,
                  "runner": spec.get("model"), "spec": summary})
    reply["note"] = (plan["note"] + " When it finishes, `assemble_complex` on the job writes "
                     "the whole chain to the workspace.")
    if str(spec.get("model") or "") == "mock":
        reply["placeholder"] = True
        reply["warning"] = MOCK_WARNING
    return reply


@tool(
    "scan_landscape",
    """Turn one part of an assembly against the other through a full
revolution and score every step: the energy landscape of a rotation. Returns a
scan id -- use wait_for, then scan_status for the curve and its descriptors
(barrier, minima, period). This is what says whether a designed motor has a
direction and a stepping pattern, or is just two parts that touch. Minutes of
CPU; no GPU and no money.

It scans the axis as well as the angle: give `rise_min`, `rise_max` and
`rise_step` and every (angle, rise) pair is scored. Do give them for anything
meant to slide rather than only turn -- a piston, a sleeve, a telescoping strut
-- because the slide is the only coordinate those have, and without a rise sweep
the reply has no axial force, no axial stiffness and no travel in it.

`backend` decides what the number means. `geometric` is packing and always
works; `rosetta` is an interface energy in REU and needs PyRosetta
(`landscape_backends` says how). A geometric scan cannot establish rotational
dynamics on its own and should not be described as if it had. Full manual
`tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A workspace file holding both parts"},
            "rotor": {"anyOf": [{"type": "string"},
                                {"type": "array", "items": {"type": "string"}}]},
            "axle": {"anyOf": [{"type": "string"},
                               {"type": "array", "items": {"type": "string"}}]},
            "step": {"type": "number", "description": "Degrees per step; must divide 360 "
                                                      "(default 5)"},
            "backend": {"type": "string",
                        "description": "Scoring backend: `geometric` always works; `rosetta` "
                                       "gives REU if PyRosetta is installed. See "
                                       "landscape_backends."},
            "repack": {"type": "boolean",
                       "description": "Rebuild the side chains at every point (rosetta "
                                      "only). This is what makes the number an energy "
                                      "rather than a reading of the same steric wall the "
                                      "geometric score gives -- and it costs 10-60 s per "
                                      "point instead of under one."},
            "rise_min": {"type": "number", "description": "Also slide along the axis, from here"},
            "rise_max": {"type": "number"},
            "rise_step": {"type": "number"},
            "force": {"type": "boolean",
                      "description": "Scan even when neither part has ring symmetry. The "
                                     "axis is then an arbitrary line and the curve says "
                                     "nothing about a motor; say so if you use it."},
        },
        "required": ["file", "rotor", "axle"],
    },
    cost="cpu",
)
def scan_landscape(context: ToolContext, args: dict) -> dict:
    name = _name(args.get("file"))
    text = _text(context, name)
    try:
        parts = headless.components(text, rotor=args.get("rotor"), axle=args.get("axle"),
                                    name=name)
        measured = headless.assembly(text, name=name, rotor=args.get("rotor"),
                                     axle=args.get("axle"))
    except HeadlessError as error:
        raise ToolError(str(error)) from error

    # Refused rather than scanned, when nothing here turns.
    #
    # A rotational landscape is only about a rotation if there is a rotation to
    # be about. With no ring symmetry in either part the axis is an arbitrary
    # line through two blobs, and what comes back is a curve with minima and
    # barriers that mean nothing -- which is exactly the shape of answer that
    # gets believed. Seen in the wild: a single binder scanned against its
    # target, minima reported at 200 interpenetrating atom pairs, and the
    # design written up as a motor.
    fold = max(int(measured.get("rotor_fold") or 0), int(measured.get("axle_fold") or 0))
    if not args.get("force") and (fold < 3 or not measured.get("axis_measured")):
        raise ToolError(
            f"this is C{measured.get('rotor_fold')} on C{measured.get('axle_fold')} and the "
            "axis is not measured from any symmetry, so a rotational landscape here would "
            "be about an arbitrary line and its minima would mean nothing. "
            + (measured.get("verdict") or "") +
            " If the rotor is meant to be a ring, build it with make_ring first and scan "
            "that. Pass force=true only if you specifically want the landscape about an "
            "arbitrary axis and will say so in your report.")

    request = {
        "name": name,
        "pdb": parts["pdb"],
        "rotor": args.get("rotor"),
        "axle": args.get("axle"),
        "step": float(args.get("step") or 5),
        "backend": str(args.get("backend") or "geometric"),
        "repack": bool(args.get("repack")),
    }
    if args.get("rise_max") is not None or args.get("rise_min") is not None:
        low = float(args.get("rise_min") or 0)
        high = float(args.get("rise_max") or 0)
        request["rise"] = {"min": min(low, high), "max": max(low, high),
                           "step": float(args.get("rise_step") or 1)}
    try:
        state = context.scans.submit(request)
    except LandscapeError as error:
        raise ToolError(str(error)) from error
    return {"scan": state["id"], "status": state["status"], "total": state.get("total"),
            "atoms": parts["atoms"],
            "note": "use wait_for with this scan id, then scan_status"}


@tool(
    "scan_status",
    """A landscape scan: progress while it runs and, when done, the curve plus its two readings (ask for `points` only for the raw curve). `descriptors` = the shape: minima, depth, the barrier out of each, `period` against `expected_period`, `period_matches_symmetry`, `clash_free_fraction`, `asymmetry` (forward against reverse barrier: a ratchet against a bearing). `mechanics` = the same curve differentiated: `peak_torque`, `stroke`, `steps_per_turn`, `work_per_step`, stiffness, and with a swept rise an axial force and a travel. Units are a.u.: compare within one design only, never as pN.
Every stiffness and barrier is a rigid-body upper bound; a geometric scan shows packing wells, not a driven turn, a direction or a torque. Check `placeholder_input` on every reply.

Playbook `rotary-motor-axle-ring`; the former full manual: `tool-manuals-motion-reference`.""",
    {
        "type": "object",
        "properties": {
            "scan": {"type": "string"},
            "points": {"type": "boolean", "description": "Include every scored angle"},
        },
        "required": ["scan"],
    },
)
def scan_status(context: ToolContext, args: dict) -> dict:
    scan_id = str(args.get("scan") or "").strip()
    state = context.scans.status(scan_id, points=bool(args.get("points")))
    if not state.get("exists"):
        raise ToolError(f"no scan {scan_id}")
    return _scan_reply(state, points=bool(args.get("points")))


def _scan_reply(state: dict, points: bool = False) -> dict:
    """A scan, without the hundreds of rows nobody asked for."""
    out = {k: v for k, v in state.items() if k != "points"}
    rows = state.get("points") or []
    if points:
        out["points"] = rows
    elif rows:
        out["points_available"] = len(rows)
    return out


@tool(
    "landscape_backends",
    """What this build can score a rotational landscape with, and why not, where
it cannot. `geometric` is always there and measures clash and contact;
`rosetta` is a real energy function in REU and is only there if PyRosetta is
installed.""",
    {"type": "object", "properties": {}},
)
def landscape_backends(context: ToolContext, args: dict) -> dict:
    return {"backends": backend_catalogue()}


# ------------------------------------------------------------------- the record


@tool(
    "record_note",
    """Write something down in the campaign record, on disk, where it survives
this conversation. Use it for what you concluded and why -- a hypothesis, a
number that decided something, a dead end not to try again. A campaign outlives
any context window: what is not written down is lost, and the record is what
the next turn reads.""",
    {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "kind": {"type": "string",
                     "enum": ["plan", "finding", "decision", "dead-end", "note", "gap"],
                     "description": "`gap` is a tool or argument you needed and did not "
                                    "have, written so the person can hand it on as it "
                                    "stands: see the report-a-tool-gap playbook."},
        },
        "required": ["text"],
    },
)
def record_note(context: ToolContext, args: dict) -> dict:
    text = str(args.get("text") or "").strip()
    if not text:
        raise ToolError("there is nothing in that note")
    kind = str(args.get("kind") or "note")
    context.campaign.add_note(kind, text)
    return {"recorded": True, "kind": kind,
            "notes": context.campaign.state.get("note_count", 0)}


@tool(
    "read_record",
    """Read the campaign record back: the goal, what has been spent, every note
written so far, the jobs run and the artifacts saved. Read it when you are not
sure what has already been tried -- that is cheaper than trying it again.

With `campaign` it reads an EARLIER campaign's record instead: what it was
asked, how it ended and its own last words, every note it wrote (its findings,
decisions and dead ends are why it did what it did), its jobs, and each result
with the note its author left on it. Read that before building on its files or
repeating its work. It is read-only, and nothing of it is copied into this
campaign until you `open_structure` a file from it.""",
    {
        "type": "object",
        "properties": {
            "campaign": {"type": "string",
                         "description": "An earlier campaign: its id (or the start of "
                                        "it), or a few words of its title. "
                                        "`list_campaigns` finds it. Leave out for this "
                                        "campaign's own record"},
        },
    },
)
def read_record(context: ToolContext, args: dict) -> dict:
    earlier = _resolve_campaign(context, args.get("campaign"))
    if earlier is None or earlier.get("self"):
        return context.campaign.digest()
    return _recall(earlier)


@tool(
    "list_skills",
    """The playbooks there are: procedures that worked on earlier campaigns, each
with the goals it is for and the tools it uses. Free. The ones that match the goal
at the start are already loaded for you; this is for when the work turns into
something else half way (a ring that needs a hinge, a design that needs checking).""",
    {"type": "object", "properties": {}},
)
def list_skills(context: ToolContext, args: dict) -> dict:
    return skills.listing()


@tool(
    "load_skill",
    """Load one playbook, by name from `list_skills`: the tools in order, what to read
in each answer, what to do when a gate fails, and which campaign it was learned
from. Free. Load it before the first design call of a kind of work, not after the
first failure -- the failures are why it was written.""",
    {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The playbook's name, as `list_skills` "
                                                      "gives it"},
        },
        "required": ["name"],
    },
)
def load_skill(context: ToolContext, args: dict) -> dict:
    found = skills.loaded(str(args.get("name") or ""))
    if found is None:
        raise ToolError(f"no playbook called {args.get('name')!r}. There are: "
                        f"{', '.join(sorted(skills.load_all())) or 'none'}")
    seen = context.campaign.state.setdefault("skills", [])
    if found["name"] not in seen:
        seen.append(found["name"])
        context.campaign.save()
    return found


# --------------------------------------------------------------------- helpers


def _load(context: ToolContext, args: dict) -> tuple[str, str, dict | None]:
    """(filename, text, where it came from) for whichever way a structure was asked for.

    The third is None unless the file was taken from outside this campaign's own
    workspace, and then it says whose it was and what its author wrote on it.
    """
    if args.get("job") is not None:
        job = _job(context, args.get("job"))
        index = int(args.get("design") or 0)
        path = job.design_path(index)
        if path is None or not path.is_file():
            raise ToolError(f"job {job.id} has no design {index}")
        return f"job{job.id}-{job.designs[index]['name']}.pdb", path.read_text(), None

    pdb_id = str(args.get("pdb_id") or "").strip()
    if pdb_id:
        try:
            text, filename = fetch(pdb_id, context.config.cache_dir,
                                   *context.config.structure_dirs)
        except FetchError as error:
            raise ToolError(str(error)) from error
        return filename, text, None

    name = str(args.get("file") or "").strip()
    if name:
        safe = _name(name)
        only = _resolve_campaign(context, args.get("campaign"))
        if only is not None and not only.get("self"):
            # Asked for by campaign: that campaign's file, even when the
            # workspace has one of the same name. A name two campaigns share is
            # two files, and the person who said whose they meant is owed that
            # one rather than whichever happens to be here.
            found = _borrow(context, safe, only)
            if found is None:
                raise ToolError(_nothing_in(context, only, safe))
            return _settle(context, found)
        mine = _workspace_name(context, safe)
        if mine is not None:
            return mine, context.campaign.read_file(mine), None
        found = _borrow(context, safe)
        if found is not None:
            return _settle(context, found)
        raise ToolError(_nothing_named(context, safe))
    raise ToolError("give a pdb_id, a file, or a job and design to open")


def _settle(context: ToolContext, found: dict) -> tuple[str, str, dict]:
    """A borrowed file's name here: its own, unless that would overwrite another.

    A workspace may already hold a different file called the same. Replacing it
    would silently change what every later call on that name measures, so the
    borrowed one gets the campaign's id on it and the origin says so.
    """
    name, text, origin = found["name"], found["text"], found["origin"]
    path = context.campaign.file_path(name)
    if path.is_file() and path.read_text(errors="replace") != text:
        stem, dot, suffix = name.rpartition(".")
        tag = str(found["entry"]["campaign"] or "earlier")[:6]
        name = f"{stem}-{tag}{dot}{suffix}" if dot else f"{name}-{tag}"
        origin = {**origin, "renamed": f"the workspace already has a different {found['name']}"}
    return name, text, origin


# A campaign is not an island. The ring the person is looking at was built by
# the run before this one, and a new campaign that cannot reach it has to be
# told everything twice -- which is what happened: the model read the right
# name off the scene and the workspace said no such file.
#
# It took two more turns to learn the second half of that: a file with no story
# is not much to build on. A result is published with a note on what it is --
# "diagnostic only, no sequence, not a motor" -- and the job that made it, and
# the campaign that made it wrote down why in its own record. All of that stays
# where it is, so it is handed over with the file instead of being lost to a
# name.

STRUCTURE_SUFFIXES = (".pdb", ".cif", ".ent", ".mmcif", ".pdb1")

def _text(context: ToolContext, name: str) -> str:
    """A structure's text, by workspace name or by library name.

    Every tool that takes a `file` goes through here, so "the ring from the last
    run" works wherever it is named, and a name that matches nothing comes back
    with the list of names that would have worked.
    """
    safe = _name(name)
    mine = _workspace_name(context, safe)
    if mine is not None:
        return context.campaign.read_file(mine)
    found = _borrow(context, safe)
    if found is None:
        raise ToolError(_nothing_named(context, safe))
    context.campaign.write_file(found["name"], found["text"])
    return found["text"]


def _workspace_name(context: ToolContext, safe: str) -> str | None:
    """This campaign's own file for a name: exact, or by stem when it has no extension.

    The viewer names a structure without its extension, and a handed-over file is
    stored with one. Without this the scene's own `motor_ring` missed the
    workspace's `motor_ring.pdb`, went to the library and found an earlier
    campaign's file of the same name -- which then replaced the one on screen.
    What is in front of the person is theirs before anyone's earlier work is.
    """
    if context.campaign.file_path(safe).is_file():
        return safe
    if Path(safe).suffix.lower() in STRUCTURE_SUFFIXES:
        return None
    wanted = safe.lower()
    hits = [entry["name"] for entry in context.campaign.list_files()
            if Path(entry["name"]).suffix.lower() in STRUCTURE_SUFFIXES
            and entry["name"].lower().rsplit(".", 1)[0] == wanted]
    hits.sort(key=lambda name: STRUCTURE_SUFFIXES.index(Path(name).suffix.lower()))
    return hits[0] if hits else None


def _limit(value, default: int, ceiling: int) -> int:
    try:
        wanted = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(wanted, ceiling))


def _mentions(query: str, *texts) -> bool:
    """Every word of the query is somewhere in the texts, in any case."""
    words = str(query or "").lower().split()
    if not words:
        return True
    haystack = " ".join(str(text or "") for text in texts).lower()
    return all(word in haystack for word in words)


def _when(stamp) -> str:
    try:
        if float(stamp) <= 0:
            return ""
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(stamp)))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _earlier(context: ToolContext) -> list[dict]:
    """The other campaigns on this server, newest first, each with its own state.

    A folder with no readable record still counts -- it may hold files -- and is
    known by its id alone.
    """
    here = context.campaign.dir.resolve()
    root = here.parent
    found = []
    if not root.is_dir():
        return found
    for directory in root.iterdir():
        if not directory.is_dir() or directory.resolve() == here:
            continue
        state: dict = {}
        record = directory / "campaign.json"
        try:
            loaded = json.loads(record.read_text())
            state = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            pass
        try:
            at = (record if record.is_file() else directory).stat().st_mtime
        except OSError:
            at = 0.0
        title = str(state.get("title") or "").strip()
        found.append({"id": directory.name, "dir": directory, "state": state,
                      "title": title, "at": at,
                      "label": f"{directory.name} ({title[:48]})" if title
                      else directory.name})
    found.sort(key=lambda entry: entry["at"], reverse=True)
    return found


def _resolve_campaign(context: ToolContext, ref) -> dict | None:
    """The earlier campaign a person's words name; None if none was named.

    An id, the front of one, or a few words of the title. Never a path: the
    answer is always one of the folders `_earlier` found, so nothing a model
    types can reach outside the campaigns directory. More than one match is an
    error that names them, because picking one quietly is how the wrong
    campaign's ring gets built on.
    """
    asked = str(ref or "").strip()
    if not asked:
        return None
    mine = str(context.campaign.state.get("id") or "")
    if asked == mine:
        return {"id": mine, "self": True}
    wanted = asked.lower()
    others = _earlier(context)
    exact = [entry for entry in others if entry["id"].lower() == wanted]
    if exact:
        return exact[0]
    by_id = [entry for entry in others
             if len(wanted) >= 4 and entry["id"].lower().startswith(wanted)]
    hits = by_id or [entry for entry in others
                     if _mentions(wanted, entry["title"], entry["state"].get("goal"))]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ToolError(f"no earlier campaign matches {asked!r}. list_campaigns shows "
                        "what there is" + _some(others))
    raise ToolError(f"{asked!r} matches {len(hits)} earlier campaigns, so which one is not "
                    "clear: " + "; ".join(entry["label"] for entry in hits[:8])
                    + ". Say its id.")


def _some(others: list[dict]) -> str:
    if not others:
        return "; this server has no earlier campaigns."
    return ". Latest: " + "; ".join(entry["label"] for entry in others[:6]) + "."


def _results_of(entry: dict) -> dict[str, dict]:
    """An earlier campaign's published results, by file name."""
    records = entry["state"].get("artifacts") or []
    return {str(a.get("name")): a for a in records if isinstance(a, dict) and a.get("name")}


def _library(context: ToolContext) -> list[dict]:
    """Every structure this campaign may open without being handed it.

    Past campaigns first (their results are what "carry on from last time"
    means), newest first, artifacts before working files; then the server's own
    sample and cache directories.
    """
    out: list[dict] = []
    seen: set[Path] = set()

    def offer(path: Path, source: str, where: str = "", campaign: dict | None = None,
              result: dict | None = None) -> None:
        if not path.is_file() or path.suffix.lower() not in STRUCTURE_SUFFIXES:
            return
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        record = result or {}
        out.append({"name": path.name, "source": source, "where": where,
                    "path": resolved, "bytes": path.stat().st_size,
                    "at": path.stat().st_mtime,
                    "campaign": campaign["id"] if campaign else "",
                    "title": campaign["title"] if campaign else "",
                    "note": str(record.get("note") or ""),
                    "job": record.get("job"), "design": record.get("design"),
                    "made_from": record.get("source"), "atoms": record.get("atoms")})

    for campaign in _earlier(context):
        results = _results_of(campaign)
        for folder, kind in (("artifacts", "result"), ("files", "working file")):
            sub = campaign["dir"] / folder
            if not sub.is_dir():
                continue
            for path in sorted(sub.glob("*")):
                offer(path, kind, campaign["label"], campaign,
                      results.get(path.name) if kind == "result" else None)

    for directory in context.config.structure_dirs:
        directory = Path(directory)
        if directory.is_dir():
            for path in sorted(directory.glob("*")):
                offer(path, f"{directory.name} directory", str(directory))
    return out


def _library_row(entry: dict) -> dict:
    """One line of `list_library`: the name, whose it is, and what it was said to be."""
    row = {"file": entry["name"], "kind": entry["source"], "from": entry["where"],
           "bytes": entry["bytes"], "when": _when(entry["at"])}
    if entry["campaign"]:
        row["campaign"] = entry["campaign"]
    if entry["note"]:
        row["note"] = entry["note"][:NOTE_SHOWN_CHARS]
    for key, label in (("job", "job"), ("design", "design"),
                       ("made_from", "made_from"), ("atoms", "atoms")):
        if entry.get(key) not in (None, ""):
            row[label] = entry[key]
    return row


def _borrow(context: ToolContext, name: str, only: dict | None = None) -> dict | None:
    """A library file by name or by stem, with its text and where it came from.

    Names come off the scene without an extension -- the viewer calls the ring
    `de_novo_C3_motor_ring`, the file is `de_novo_C3_motor_ring.pdb` -- so a
    stem match is the common case, not a convenience. Newest campaign first.
    With `only`, that campaign's files and no others.
    """
    wanted = name.lower()
    stem = wanted.rsplit(".", 1)[0]
    library = [entry for entry in _library(context)
               if only is None or entry["campaign"] == only["id"]]
    hits = [entry for entry in library if entry["name"].lower() == wanted] \
        or [entry for entry in library if entry["name"].lower().rsplit(".", 1)[0] == stem]
    if not hits:
        return None
    # A published result is the one somebody stood behind, so it beats a working
    # file of the same name even in an older campaign. Stable: newest stays first.
    hits.sort(key=lambda entry: LIBRARY_ORDER.get(entry["source"], 2))
    hit = hits[0]
    text = Path(hit["path"]).read_text(errors="replace")

    # The same name in another campaign is only a hazard when it is a different
    # file: a result saved from a working file is one structure twice.
    also: list[str] = []
    for other in hits[1:]:
        if other["campaign"] in (hit["campaign"], "") or other["campaign"] in also:
            continue
        if Path(other["path"]).read_text(errors="replace") != text:
            also.append(other["campaign"])

    origin: dict = {"kind": hit["source"]}
    if hit["campaign"]:
        origin["campaign"] = hit["campaign"]
        if hit["title"]:
            origin["title"] = hit["title"]
    else:
        origin["from"] = hit["where"]
    if hit["note"]:
        origin["note"] = hit["note"]
    for key, label in (("job", "job"), ("design", "design"), ("made_from", "made_from")):
        if hit.get(key) not in (None, ""):
            origin[label] = hit[key]
    if also:
        origin["also_in"] = also
        origin["warning"] = ("other campaigns have a different file of this name; this is "
                             "the newest. Pass `campaign` to say whose you mean")
    return {"name": _name(hit["name"]), "text": text, "origin": origin, "entry": hit}


def _from_library(context: ToolContext, name: str) -> tuple[str, str] | None:
    """Copy a library structure into the workspace, by name or by stem."""
    found = _borrow(context, name)
    return None if found is None else (found["name"], found["text"])


def _campaign_text(entry: dict) -> list:
    """What a campaign says about itself, for a `query` to look through."""
    state = entry["state"]
    texts: list = [entry["id"], entry["title"], state.get("goal")]
    for name, record in _results_of(entry).items():
        texts += [name, record.get("note")]
    try:
        texts.append((entry["dir"] / "notes.md").read_text())
    except OSError:
        pass
    return texts


def _campaign_row(entry: dict) -> dict:
    """A campaign as the overview shows it: enough to tell which one is meant."""
    state = entry["state"]
    results = list(_results_of(entry))
    files = entry["dir"] / "files"
    row = {"campaign": entry["id"], "title": entry["title"],
           "goal": str(state.get("goal") or "")[:240],
           "status": state.get("status") or "", "when": _when(state.get("updated") or entry["at"]),
           "results": results[:8], "result_count": len(results),
           "files": sum(1 for p in files.glob("*") if p.is_file()) if files.is_dir() else 0,
           "jobs": list(state.get("jobs") or [])[:12],
           "notes": int(state.get("note_count") or 0)}
    if len(results) > 8:
        row["results_not_shown"] = len(results) - 8
    if state.get("error"):
        row["error"] = str(state["error"])[:200]
    return row


def _last_words(directory: Path) -> str:
    """How a campaign ended, in its own words: its last message to the person.

    The record's notes say what it learned; this says what it told them, which
    is where "it did not work, because" usually is.
    """
    last = ""
    try:
        with (directory / "events.ndjson").open() as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "message" and event.get("role") == "assistant":
                    last = str(event.get("text") or "")
    except OSError:
        return ""
    if len(last) > LAST_WORDS_CHARS:
        return last[:LAST_WORDS_CHARS] + " …"
    return last


def _recall(entry: dict) -> dict:
    """An earlier campaign, read back: what it was asked, what it knew, what it left."""
    state = entry["state"]
    directory = entry["dir"]
    try:
        notes = (directory / "notes.md").read_text()
    except OSError:
        notes = ""
    # The newest notes decide the most, so it is the start that goes.
    cap = 12_000
    if len(notes) > cap:
        notes = "…earlier notes cut…\n\n" + notes[-cap:]
    results = []
    for name, record in _results_of(entry).items():
        results.append({"file": name}
                       | {key: value for key, value in record.items()
                          if key not in ("name", "download", "at", "bytes")
                          and value not in (None, "", {})})
    files = directory / "files"
    return {
        "campaign": entry["id"], "title": entry["title"], "read_only": True,
        "goal": str(state.get("goal") or "")[:1500],
        "status": state.get("status") or "", "when": _when(state.get("updated") or entry["at"]),
        "error": str(state.get("error") or "")[:300],
        "spent": state.get("spent") or {},
        "last_words": _last_words(directory),
        "notes": notes,
        "jobs": state.get("jobs") or [],
        "scans": state.get("scans") or [],
        "results": results,
        "files": sorted(p.name for p in files.glob("*") if p.is_file()) if files.is_dir() else [],
        "how": "its files open with open_structure (file, campaign); its jobs with "
               "open_structure (job, design) or job_status; nothing here has been copied "
               "into this campaign",
    }


def _nothing_in(context: ToolContext, only: dict, name: str) -> str:
    """The campaign exists, the file is not in it: say what is."""
    have = [e["name"] for e in _library(context) if e["campaign"] == only["id"]]
    message = f"campaign {only['id']} has no structure called {name!r}."
    if have:
        message += " It has: " + ", ".join(have[:15]) + "."
    else:
        message += " It left no structure files; read_record with campaign shows its jobs."
    return message


def _nothing_named(context: ToolContext, name: str) -> str:
    """Never a bare refusal: say what there is instead.

    A model told only "no such file" stops and asks the person to go and find
    it. A model told the twelve names it could have meant opens the right one.
    """
    have = sorted(entry["name"] for entry in context.campaign.list_files())
    library = _library(context)
    message = f"there is no structure called {name!r}."
    if have:
        message += " This campaign's workspace has: " + ", ".join(have[:12]) + "."
    else:
        message += " This campaign's workspace is empty."
    if library:
        results = [e for e in library if e["source"] == "result"]
        names = ", ".join(f"{e['name']} ({e['source']})" for e in (results + library)[:12])
        message += (f" You can also open any of these by name, and list_library "
                    f"shows them all: {names}. list_campaigns finds an earlier "
                    "campaign by what it was about.")
    else:
        message += (" Nothing is in the library either, so open a pdb_id or run a "
                    "design first.")
    return message


def _job(context: ToolContext, value):
    try:
        job_id = int(value)
    except (TypeError, ValueError) as error:
        raise ToolError("the job id has to be a number") from error
    job = context.jobs.get(job_id)
    if job is None:
        raise ToolError(f"there is no job {job_id} on this server")
    return job


SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def _name(value) -> str:
    """A workspace file name, and nothing that could be a path.

    The model chooses these names, so this is the boundary: no separators, no
    `..`, no leading dot. A campaign's files stay in its own directory whatever
    it asks for.
    """
    name = str(value or "").strip()
    if not name or not SAFE_NAME.match(name) or ".." in name:
        raise ToolError(f"{name!r} is not a usable file name: letters, digits, dot, dash and "
                        "underscore only, and no directories")
    return name


def _post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "proteinCAD/0.1"},
        method="POST")
    return _send(request, url)


def _get_json(url: str, quiet: bool = False) -> dict | None:
    request = urllib.request.Request(url, headers={"User-Agent": "proteinCAD/0.1"})
    try:
        return _send(request, url)
    except ToolError:
        if quiet:
            return None
        raise


def _send(request, url: str) -> dict:
    """A JSON request, with an empty answer treated as an answer.

    RCSB replies to a search that matches nothing with `204 No Content` and no
    body. That is a success, so urllib does not raise -- it arrives here as an
    empty string, `json.loads` fails on it, and the tool used to report "did
    not return JSON", which reads as the service being broken rather than as
    the query matching nothing. The 204 branch below used to sit under
    HTTPError, where it could never run: urlopen only raises for 4xx and 5xx.
    """
    host = urllib.parse.urlsplit(url).netloc
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read().decode("utf-8")
            if getattr(response, "status", None) == 204 or not body.strip():
                return {}
            try:
                return json.loads(body)
            except json.JSONDecodeError as error:
                raise ToolError(f"{host} answered with something that is not JSON") from error
    except urllib.error.HTTPError as error:
        raise ToolError(f"{host} returned {error.code}") from error
    except urllib.error.URLError as error:
        raise ToolError(f"cannot reach {host}: {getattr(error, 'reason', error)}") from error


# ------------------------------------------------- the schemas, for the page
#
# There are two agents now and only one of them is Python. The one in the
# browser -- the hosted site, driven by the visitor's own key -- needs this
# same table of names, descriptions and parameters, and a second copy written
# by hand would be a second agent: the descriptions here are not labels, they
# are most of what the model knows about what it may do.
#
# So the table is exported rather than retyped. `web/agent-tools.json` is
# generated from this file, `web/src/agent/tools.js` supplies only the bodies,
# and `tools/push-adumbra.sh` refuses to publish a stale one -- which is the
# same contract-test trick the rest of that script uses.
#
#     python3 tools/export_agent_tools.py

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "web" / "agent-tools.json"


def export_schemas() -> str:
    """Every tool's name, cost and schema, as the JSON the page loads."""
    return json.dumps({
        "note": ("Generated from proteincad/agent_tools.py by "
                 "`python3 tools/export_agent_tools.py`. Do not edit: the bodies live in "
                 "web/src/agent/tools.js and tools/push-adumbra.sh checks this is current."),
        "tools": [{
            "name": entry["name"],
            "description": entry["description"],
            "parameters": entry["parameters"],
            "cost": entry["cost"],
        } for entry in TOOLS.values()],
    }, indent=2, sort_keys=False) + "\n"

