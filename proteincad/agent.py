"""The agent: a campaign on disk, and a loop that takes one step at a time.

A design campaign runs for hours. It outlives a browser tab, a context window
and -- deliberately -- this process: the record is a directory, not a
conversation, and every step is written down before the next one starts. That is
the whole design, and docs/ai-agent.md argues it at length. The short version:

    Context is not memory. If the campaign lives in the conversation, day two
    is a different agent.

So:

    data/agents/<id>/
        campaign.json    the goal, the budget, what has been spent, where the
                         provider's thread got to
        events.ndjson    append-only. Every message, every tool call, every
                         result, in order, with a sequence number the browser
                         polls against
        notes.md         what the agent concluded and why, in its own words
        files/           its workspace: structures fetched, crops, backbones
        artifacts/       what the person downloads

THE LOOP

    perceive -> propose -> validate -> run -> measure -> decide -> repeat

One `step()` is one model turn plus the tool calls it asked for. A step either
ends with text (the agent's turn is over, the person's turn begins), more tool
calls (so the loop goes again), or a gate: something that costs money, which
waits for a human. Each of those is a state in `campaign.json`, so a crash
between any two steps loses at most the step in flight.

WHAT THE AGENT CANNOT DO

Every tool goes through the front door the Design panel uses -- `validate_spec`
for a job, `ScanStore.submit` for a scan -- so there is no privileged path and
no job expressible here that a person could not express by clicking. Anything
that costs money is declared `cost="gpu"` in agent_tools.py and does not run
until somebody presses Approve. The budget is a hard stop, not a hint.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import agent_tools, compaction, headless, llm, skills
from .agent_tools import NeedsApproval, ToolContext, ToolError

# States a campaign can be in. The browser renders each one differently, so
# they are part of the interface rather than internal bookkeeping.
IDLE = "idle"              # the agent has spoken; it is the person's turn
THINKING = "thinking"      # waiting on the model
RUNNING = "running"        # executing tool calls
BLOCKED = "blocked"        # needs a human: an approval, or a budget raise
FAILED = "failed"
CANCELLED = "cancelled"
LIVE = (THINKING, RUNNING)

# How much a campaign may spend before it has to ask. Low on purpose: the cost
# of asking is one click, and the cost of not asking is a GPU running all
# night. Raised per campaign from the panel, or by configuration.
#
# `gpu_jobs` is not the money control -- every real job pauses for approval
# individually, so nothing is spent without a click either way. It is the
# runaway control, and at 4 it was doing a third job nobody wanted: a design
# and its fold check are two jobs, so four is two attempts with no room to
# iterate, and the budget is reported to the model every turn. An agent that
# can see it has one job left spends it on nothing and does its exploring on
# `mock` -- which is the correct play under that constraint, and the reason a
# campaign came back built entirely out of placeholder geometry. Twelve is
# four cycles, which is enough to iterate without being enough to run away.
BUDGET = {"turns": 40, "tool_calls": 240, "gpu_jobs": 12}

# A reply big enough to be a structure file is not a tool result, it is a file.
# Tool results are what the model reads, and reading 46 kB of PDB teaches it
# nothing it cannot get from `measure_structure`.
MAX_RESULT_CHARS = compaction.MAX_RESULT_CHARS

# How much coordinate data the viewer may hand a new campaign. Generous enough
# for a whole screen of motors, bounded so a browser cannot fill the disk.
HANDOVER_BYTES = 8_000_000

SAFE_ID = re.compile(r"^[0-9a-f]{8,32}$")

# ---------------------------------------------------------------- stop check
#
# A turn that ends in text ends the campaign: the loop cannot tell a goal met
# from a goal given up on, because both are well-written paragraphs. Measured
# 30 Nov over twelve campaigns, the second kind is common -- four failed
# attempts at one method and a report; a refusal that was one wrong field and a
# question ("May I use X instead?") with "if not, I will leave it stopped" for a
# default. Both times the person supplied the next idea, and both times the
# agent already held the tools for it.
#
# So a working exchange does not end on its first piece of prose. It gets a
# STOP CHECK: a short note that is not the person, pointing at the section of
# the instructions that says what to do, on a turn that thinks at full depth.
# If the reply to that is another question asking leave, one more push, harder.
# Then it ends: this is a second look, not a loop, and a person's own message
# starts the count again. What it cannot do is make a person unavailable for a
# decision that really is theirs -- the instructions say which those are, and
# the agent can still stop on one.
#
# The text lives here and in web/src/agent/loop.js, word for word, because a
# check test compares them; the reasoning lives once, in the shared
# instructions, under STOP CHECK.
STOP_CHECK_AFTER_CALLS = 6      # tool calls in this exchange before it applies
MAX_PUSHES = 2                  # per exchange; a person's message resets it
STOP_CHECK = (
    "[proteinCAD, not the person] Stop check. You have ended your turn. Before that is "
    "final, do the STOP CHECK in your instructions, at full depth: name what stopped "
    "you, find the route you have not tried, and take it with a tool call. Reply in one "
    "line only if the goal is met, or the one thing left is the person's alone to decide."
)
ASKED_AGAIN = (
    "[proteinCAD, not the person] You asked for permission again. The person's veto is "
    "the approval gate on spending, and nothing in the goal or its gates stops what you "
    "proposed. Do it now, and say in your next message what you changed and why. If you "
    "believe it changes the goal or a gate, name the sentence of the goal it would "
    "change, in one line, and stop."
)
ASKS_LEAVE = re.compile(
    r"\b(may i|should i|shall i|can i|could i|would you like|do you want|want me to|"
    r"would you prefer|is that (ok|okay|acceptable)|are you (ok|happy) with|"
    r"if (you (agree|approve|prefer|want|would like)|not, i)|"
    r"(i'?ll|i will) (leave|hold|stop|wait|pause)|awaiting your|let me know|"
    r"with your (approval|permission|go-ahead))\b", re.I)


# ------------------------------------------------------- repeated refusals
#
# 30 Nov: one campaign sent the same `submit_design` fifteen times, and every
# one was refused with the same sentence, until the turn budget ended it. Each
# repeat cost a whole model turn -- the instructions, the tools and the thread,
# some 60k tokens or more -- to be told again what the first answer already
# said. The budget counts turns, tool calls and GPU jobs, and none of them can
# tell a campaign that is working from one that is going nowhere.
#
# So the loop remembers what it has refused. Identical means the same tool, the
# same arguments and the same refusal: a call whose answer changed is a call
# the world changed under, and starts again. Counted per exchange, so a
# person's message gives it a clean slate, and cleared by a success.
#
#     2nd   run it, and say on the answer that this was the second time
#     3rd   do not run it; the answer is the one it has already got, and says so
#     4th   the model has not read the answer: stop, and hand it to the person
#
# Nothing here judges a call. A refusal that the model changes in any way, or
# that a different answer follows, is never counted against it. The text lives
# here and in web/src/agent/loop.js, word for word, because a check test
# compares them.
REPEAT_NOTE_AT = 2
REPEAT_SKIP_AT = 3
REPEAT_STOP_AT = 4


def repeat_note(count: int) -> str:
    """What the answer says when an identical call is refused again and run."""
    return (f"[proteinCAD] This exact call has now been refused {count} times with this "
            "same answer. Sending it again cannot change it: read the refusal, change "
            "what you send, or use another route.")


def repeat_skipped(count: int) -> str:
    """What the answer says when an identical call is not run again."""
    ending = ("This campaign is stopped for the person to decide."
              if count >= REPEAT_STOP_AT else
              "One more identical call stops this campaign for them.")
    return (f"[proteinCAD] Not run. This exact call was refused {count - 1} times with "
            "the answer above, and a call does not get a different answer by being "
            "sent again. Change the arguments, use another tool, or stop and tell the "
            f"person what is blocking you. {ending}")


def repeat_stopped(name: str, count: int) -> str:
    """Why the campaign stopped, for the person."""
    return (f"the agent sent the same `{name}` call {count} times and it was refused the "
            "same way each time. Read the refusal in the record; say what to change, "
            "or what route to take, and it carries on.")


def refusal_key(name: str, arguments: dict) -> str:
    """The call, whatever order its arguments were written in.

    A digest rather than the arguments: a fold job's are kilobytes, and this is
    kept in the campaign file for as long as the exchange lasts.
    """
    text = json.dumps(arguments, sort_keys=True, default=str, separators=(",", ":"))
    return f"{name}|{len(text)}|{hashlib.sha1(text.encode()).hexdigest()[:16]}"


def _stop_check_for(state: dict, text: str) -> str:
    """The note to push back with, or "" when this turn really is the end.

    Counted in `state["exchange"]`: tool calls since a person last spoke, and
    pushes made since then. Short exchanges (a question and an answer) are not
    working campaigns and are left alone.
    """
    exchange = state.setdefault("exchange", {"calls": 0, "pushes": 0})
    if int(exchange.get("pushes", 0)) >= MAX_PUSHES:
        return ""
    if int(exchange.get("calls", 0)) < STOP_CHECK_AFTER_CALLS:
        return ""
    if int(exchange.get("pushes", 0)) == 0:
        return STOP_CHECK
    return ASKED_AGAIN if ASKS_LEAVE.search(str(text or "")[-700:]) else ""


def _instructions() -> str:
    """The prompt, read from the file both agents share.

    It lives in `web/agent-instructions.md` rather than in this string because
    there are two agents now: this one, and the one in the page that the
    hosted site runs with the visitor's own key. A prompt is the largest part
    of what an agent *is*, so two copies of it would be two agents that behave
    differently and no way to see why. The file ships with `web/`, which is
    what goes to the website, and is read from disk here.

    Read once and kept: it cannot change under a running campaign, and a
    campaign that started on one prompt should finish on it.
    """
    global _INSTRUCTIONS
    if _INSTRUCTIONS is None:
        path = Path(__file__).resolve().parent.parent / "web" / "agent-instructions.md"
        try:
            _INSTRUCTIONS = path.read_text().strip()
        except OSError as error:  # pragma: no cover - a broken checkout
            raise RuntimeError(
                f"the agent's instructions are missing: {path} could not be read "
                f"({error}). It ships with web/; restore it from git.") from error
        # The playbook list goes on the end, once, with the rest: it is part of
        # the prefix a provider caches, so it must not change under a campaign.
        _INSTRUCTIONS = skills.instructions_with_skills(_INSTRUCTIONS).strip()
    return _INSTRUCTIONS


_INSTRUCTIONS: str | None = None


def preload_skills(campaign, text: str, *, queue: bool) -> list:
    """Put the playbooks a piece of text asks for in front of the model, once each.

    Called with the goal when a campaign starts and with each thing the person
    says afterwards, so "now make it hinge on calcium" brings the hinge playbook
    in at the moment the work turns into one. Logged as its own event, for the
    same reason a stop-check nudge is: the person reading the campaign can see
    which procedure it was handed, and a replay from the log hands it again.
    `queue` is for a campaign the provider already holds a thread for, where only
    what is new is sent; at the start there is nothing yet to queue behind.
    """
    seen = campaign.state.setdefault("skills", [])
    names = skills.match(text, exclude=seen)
    prompt = skills.preload_prompt(names)
    if not prompt:
        return []
    seen.extend(names)
    campaign.append({"type": "skills", "names": names,
                     "text": "playbooks loaded for this: " + ", ".join(names),
                     "prompt": prompt})
    if queue:
        campaign.state.setdefault("unsent", []).append(llm.user_message(prompt))
    return names


class Campaign:
    """One goal, its record, and its workspace.

    Every mutating method writes to disk before returning, because the next
    thing to read this may be a different process.
    """

    def __init__(self, directory: Path, state: dict):
        self.dir = Path(directory)
        self.state = state
        self.lock = threading.Lock()
        self._seq = state.get("events", 0)
        # Set by `AgentStore.delete` before the folder goes. A thread that is
        # still stepping this record -- stalled in a model call, say -- finds
        # every write below a no-op rather than rebuilding the folder.
        self.deleted = False

    # ---------------------------------------------------------------- making

    @classmethod
    def create(cls, root: Path, goal: str, *, budget: dict | None = None,
               auto_approve: bool = False, scene: dict | None = None,
               structures: list | None = None) -> "Campaign":
        campaign_id = uuid.uuid4().hex[:16]
        directory = Path(root) / campaign_id
        (directory / "files").mkdir(parents=True, exist_ok=True)
        (directory / "artifacts").mkdir(parents=True, exist_ok=True)

        state = {
            "id": campaign_id,
            "goal": goal,
            "title": _title(goal),
            "status": IDLE,
            "created": time.time(),
            "updated": time.time(),
            "budget": {**BUDGET, **(budget or {})},
            "spent": {"turns": 0, "tool_calls": 0, "gpu_jobs": 0, "searches": 0},
            "usage": {"input": 0, "output": 0, "total": 0, "cached": 0, "reasoning": 0},
            # Where the conversation was folded, once it has been: see compaction.py.
            "compaction": None,
            # The provider's copy of the thread. An optimisation: when it is
            # gone, the transcript below is replayed instead.
            "response_id": "",
            # Tool calls from the last model turn that still owe the model an
            # answer. The API requires an output for every call it asked for,
            # so a batch half-blocked on approval is finished, not abandoned.
            "batch": [],
            # Approvals granted, as agent_tools keys them. One approval is for
            # one request, not for the tool forever.
            "approved": [],
            "auto_approve": bool(auto_approve),
            "pending": None,
            # Input items the model has not been shown yet: tool results, and
            # anything the person has said since its last turn.
            "unsent": [],
            # Tool calls and stop-check pushes since a person last spoke.
            "exchange": {"calls": 0, "pushes": 0},
            "error": "",
            "events": 0,
            "note_count": 0,
            "artifacts": [],
            "jobs": [],
            "scans": [],
            # What the person is looking at RIGHT NOW, kept fresh by the
            # viewer rather than frozen at the moment the campaign started.
            #
            # The handover below is a snapshot, and a snapshot answers "make
            # this turn further" but not "what am I looking at?" -- which is
            # the question an agent sitting in the corner of the viewport gets
            # asked most. Anything loaded after the campaign began was simply
            # invisible, and the agent would say so, correctly and uselessly.
            # `current_scene` reads this; POST agent/{id}/scene refreshes it.
            "scene": None,
            # Whether the viewer may keep doing that. False when the person
            # unticked "hand over what is loaded": not sharing the scene has
            # to mean not sharing it later either, or the tickbox is a lie.
            "watch_scene": bool(scene is not None),
        }
        campaign = cls(directory, state)
        campaign.save()
        campaign.append({"type": "goal", "text": goal})
        preload_skills(campaign, goal, queue=False)
        if scene:
            campaign.append({"type": "scene", "scene": scene})
            campaign.state["scene"] = {"at": time.time(), "scene": scene}
        handed = campaign.take_structures(structures)
        if handed:
            campaign.append({"type": "handover", "files": handed})
        (directory / "notes.md").write_text(f"# {state['title']}\n\n{goal}\n")
        return campaign

    def watch_scene(self, scene: dict | None, structures: list | None = None) -> dict:
        """The viewer says what is on screen now. Replaces what it said before.

        Not an event: an event would put the whole scene in the transcript
        every time somebody rotated the camera, and the model would pay for it
        on every turn thereafter. It is state, and `current_scene` reads it
        when the model actually wants to know.

        Coordinates come with it only when the set of loaded structures has
        changed, which is the only time there is anything new to write -- so
        asking the agent about something loaded five minutes into a campaign
        works the same as asking about something that was there at the start.
        """
        if not self.state.get("watch_scene"):
            return {"watching": False, "why": "this campaign was started without "
                                              "the scene, so the viewer is not shared with it"}
        if isinstance(scene, dict):
            self.state["scene"] = {"at": time.time(), "scene": scene}
        written = self.take_structures(structures)
        if written:
            self.append({"type": "handover", "files": written})
        self.save()
        return {"watching": True, "written": written}

    def take_structures(self, structures: list | None) -> list[str]:
        """Write the viewer's own structures into the workspace.

        What is on the screen is the subject of most goals ("make *this* turn
        further"), and until this existed the campaign got a description of it
        and no way to open it. Named from the scene, so the name the model reads
        in the scene is the name that opens.
        """
        if not isinstance(structures, list):
            return []
        written: list[str] = []
        budget = HANDOVER_BYTES
        for item in structures[:12]:
            if not isinstance(item, dict):
                continue
            text = str(item.get("pdb") or item.get("text") or "")
            raw = str(item.get("name") or "").strip()
            if not text.strip() or not raw:
                continue
            size = len(text.encode("utf-8"))
            if size > budget:
                continue
            # Sanitised to the same shape the tools will accept, so a file put
            # here is a file the model can name: no separators, no `..`.
            stem = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]", "_", raw))
            stem = stem[:64].strip(".") or "scene"
            name = stem if stem.lower().endswith((".pdb", ".cif", ".ent")) else f"{stem}.pdb"
            try:
                self.write_file(name, text)
            except ToolError:
                continue
            budget -= size
            written.append(name)
        return written

    @classmethod
    def load(cls, directory: Path) -> "Campaign | None":
        path = Path(directory) / "campaign.json"
        try:
            state = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        campaign = cls(directory, state)
        # A campaign that was mid-turn when the process died is not mid-turn
        # any more. Nothing is lost -- the step that was in flight was never
        # written -- but leaving it `thinking` would make it look alive.
        if state.get("status") in LIVE:
            state["status"] = BLOCKED
            state["error"] = ("proteinCAD restarted while this campaign was working. "
                              "Continue it to pick up where the record leaves off.")
            campaign.save()
        return campaign

    def save(self) -> None:
        if self.deleted:
            return
        self.state["updated"] = time.time()
        self.state["events"] = self._seq
        path = self.dir / "campaign.json"
        # Written beside and moved, so a reader never sees half a file.
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self.state, indent=2, default=str))
        temporary.replace(path)

    # ---------------------------------------------------------------- thread

    # The conversation as the provider was last shown it, for a provider that
    # keeps none itself. A file of its own, not a key in the state: the state
    # goes to the panel on every poll, and this is the largest thing there is.
    def load_thread(self) -> dict | None:
        try:
            return json.loads((self.dir / "thread.json").read_text())
        except (OSError, json.JSONDecodeError):
            return None

    def save_thread(self, thread: dict) -> None:
        if self.deleted:
            return
        path = self.dir / "thread.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(thread))
        temporary.replace(path)

    # ---------------------------------------------------------------- events

    def append(self, event: dict) -> dict:
        """Add one line to the record. The sequence number is what the browser
        polls against, so it is assigned here and nowhere else."""
        with self.lock:
            self._seq += 1
            event = {"seq": self._seq, "at": time.time(), **event}
            if self.deleted:
                return event
            with (self.dir / "events.ndjson").open("a") as handle:
                handle.write(json.dumps(event, default=str) + "\n")
            self.state["events"] = self._seq
        return event

    def events(self, since: int = 0, limit: int = 500) -> list[dict]:
        path = self.dir / "events.ndjson"
        if not path.is_file():
            return []
        out = []
        with path.open() as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("seq", 0) > since:
                    out.append(event)
        return out[-limit:]

    # ------------------------------------------------------------ the record

    def add_note(self, kind: str, text: str) -> None:
        if self.deleted:
            return
        stamp = time.strftime("%Y-%m-%d %H:%M")
        with (self.dir / "notes.md").open("a") as handle:
            handle.write(f"\n## {kind} · {stamp}\n\n{text}\n")
        self.state["note_count"] = int(self.state.get("note_count", 0)) + 1
        self.save()
        self.append({"type": "note", "kind": kind, "text": text})

    # Enough for a long campaign's reasoning, and not so much that reading the
    # record back is most of a turn's context. The newest notes are the ones
    # that decide the next step, so it is the start that goes.
    MAX_NOTES_CHARS = 12_000

    def notes(self, limit: int = 0) -> str:
        try:
            text = (self.dir / "notes.md").read_text()
        except OSError:
            return ""
        limit = limit or self.MAX_NOTES_CHARS
        if len(text) <= limit:
            return text
        return ("…earlier notes are in notes.md in this campaign's folder…\n\n"
                + text[-limit:])

    def digest(self) -> dict:
        """The campaign as the agent should read it back.

        Not the event log -- that is the browser's view and far too long. This
        is the state of play: the goal, what is left of the budget, the notes,
        and what has been produced.
        """
        spent = self.state.get("spent", {})
        budget = self.state.get("budget", {})
        return {
            "goal": self.state.get("goal"),
            "status": self.state.get("status"),
            "budget_left": {key: max(0, int(budget.get(key, 0)) - int(spent.get(key, 0)))
                            for key in budget},
            "spent": spent,
            "notes": self.notes(),
            "jobs": self.state.get("jobs", []),
            "scans": self.state.get("scans", []),
            "artifacts": self.state.get("artifacts", []),
            "files": sorted(p.name for p in (self.dir / "files").glob("*") if p.is_file()),
        }

    # --------------------------------------------------------------- the disk

    def write_file(self, name: str, text: str) -> Path:
        path = (self.dir / "files" / name).resolve()
        self._inside(path, self.dir / "files")
        self._not_deleted()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def write_binary(self, name: str, data: bytes) -> Path:
        """A workspace file that is not text. Density maps, so far.

        Kept beside `write_file` and guarded identically rather than letting a
        map in through a different door: the path check is the whole of the
        file boundary, and a second way to write would be a second way to
        escape it. Nothing reads one of these into the model's context -- the
        node sidecar is given the path and hands back numbers.
        """
        path = (self.dir / "files" / name).resolve()
        self._inside(path, self.dir / "files")
        self._not_deleted()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def read_file(self, name: str) -> str:
        path = (self.dir / "files" / name).resolve()
        self._inside(path, self.dir / "files")
        if not path.is_file():
            have = sorted(p.name for p in (self.dir / "files").glob("*") if p.is_file())
            raise ToolError(f"there is no file {name!r} in the workspace"
                            + (f". It has: {', '.join(have[:12])}" if have else
                               ". Open a structure first."))
        return path.read_text(errors="replace")

    def add_artifact(self, name: str, text: str, meta: dict) -> dict:
        path = (self.dir / "artifacts" / name).resolve()
        self._inside(path, self.dir / "artifacts")
        self._not_deleted()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        record = {
            "name": path.name,
            "bytes": len(text.encode("utf-8")),
            "at": time.time(),
            # Relative, so it works behind a tunnel, on a laptop and under a
            # path prefix without anybody writing an address down.
            "download": f"agent/{self.state['id']}/artifacts/{path.name}",
            **meta,
        }
        self.state.setdefault("artifacts", [])
        self.state["artifacts"] = [a for a in self.state["artifacts"]
                                   if a.get("name") != path.name] + [record]
        self.save()
        self.append({"type": "artifact", "artifact": record})
        return record

    def list_files(self) -> list[dict]:
        """The workspace, as the panel shows it.

        Working files are not results -- the agent is told to publish what it
        stands behind -- but they must still be *visible*. A campaign whose
        best output sits in a directory nobody can see reads as a campaign that
        did nothing, which is exactly how this came to be written.
        """
        folder = self.dir / "files"
        if not folder.is_dir():
            return []
        out = []
        for path in sorted(folder.glob("*")):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            out.append({
                "name": path.name,
                "bytes": stat.st_size,
                "at": stat.st_mtime,
                "download": f"agent/{self.state['id']}/files/{path.name}",
            })
        return out

    def file_path(self, name: str) -> Path:
        path = (self.dir / "files" / name).resolve()
        self._inside(path, self.dir / "files")
        return path

    def artifact_path(self, name: str) -> Path:
        path = (self.dir / "artifacts" / name).resolve()
        self._inside(path, self.dir / "artifacts")
        return path

    def _not_deleted(self) -> None:
        """A tool still running when its campaign was deleted writes nothing."""
        if self.deleted:
            raise ToolError("this campaign was deleted, so nothing was written")

    def _inside(self, path: Path, root: Path) -> None:
        """The model names these files, so this is the boundary that holds.

        agent_tools._name already refuses separators; this refuses anything
        that resolves outside the campaign even so. Two checks, because the
        cost of being wrong here is the rest of the disk.
        """
        try:
            path.relative_to(Path(root).resolve())
        except ValueError as error:
            raise ToolError(f"{path.name!r} is not inside this campaign") from error

    # --------------------------------------------------------------- control

    @property
    def cancelled(self) -> bool:
        # Three ways to be stopped, because the status word alone is not enough:
        # a thread that was inside a model call when Stop was pressed sets
        # `running` again the moment the reply comes back, and a Stop that the
        # loop can undo is not a Stop. `cancel_requested` is the one it does not
        # touch; `deleted` is a campaign whose folder is gone.
        return (self.deleted or bool(self.state.get("cancel_requested"))
                or self.state.get("status") == CANCELLED)

    def cancel(self) -> None:
        self.state["cancel_requested"] = True
        self.state["status"] = CANCELLED
        self.state["pending"] = None
        self.save()
        self.append({"type": "cancelled"})

    def over_budget(self) -> str:
        spent = self.state.get("spent", {})
        budget = self.state.get("budget", {})
        for key, label in (("turns", "model turns"), ("tool_calls", "tool calls"),
                           ("gpu_jobs", "GPU jobs")):
            limit = int(budget.get(key, 0))
            if limit and int(spent.get(key, 0)) >= limit:
                return (f"this campaign has used its {limit} {label}. Raise the budget to "
                        "let it carry on.")
        return ""

    def to_dict(self) -> dict:
        # `scene` is left out for the same reason as `batch`: the panel polls
        # this every second and a half, and the scene is the largest thing in
        # the state -- a sequence for every chain on screen. The panel already
        # knows what is on screen; it is the one that sent it.
        state = {k: v for k, v in self.state.items()
                 if k not in ("batch", "scene", "refusals")}
        state["waiting_on"] = len([c for c in self.state.get("batch", [])
                                   if "output" not in c])
        # The workspace, so what the agent has built is visible even before it
        # decides to publish any of it.
        state["files"] = self.list_files()
        return state


def _title(goal: str) -> str:
    """A short name for the list. The first sentence, trimmed."""
    first = re.split(r"(?<=[.!?])\s", str(goal).strip())[0]
    return (first[:70] + "…") if len(first) > 70 else first or "campaign"


# ----------------------------------------------------------------- the runner


class Agent:
    """The loop. One instance per campaign in flight."""

    def __init__(self, campaign: Campaign, context, model: llm.Model):
        self.campaign = campaign
        self.context = context
        self.model = model

    # ------------------------------------------------------------- one step

    def run(self) -> None:
        """Step until the agent has nothing to do without a human.

        Each iteration is one model turn. The loop exits on text with no tool
        calls (the person's turn), on a gate, on the budget, or on a failure --
        and every one of those is recorded before this returns.
        """
        while True:
            if self.campaign.cancelled:
                return
            reason = self.campaign.over_budget()
            if reason:
                self._block(reason)
                return
            try:
                if not self.step():
                    return
            except llm.LlmError as error:
                self._fail(str(error))
                return
            except Exception as error:  # a bug in here, not a refused request
                self._fail(f"{type(error).__name__}: {error}")
                raise

    def step(self) -> bool:
        """One model turn. True to keep going, False to stop and wait."""
        state = self.campaign.state

        # An open batch is finished first: the API requires an output for every
        # call it asked for, so a batch left half-done by an approval gate
        # resumes here rather than starting over.
        #
        # Any open batch, not just one with work left in it. A decline fills in
        # the last missing answer from outside this loop, and a batch that is
        # complete but never handed over is a campaign that stops one step from
        # the end -- which is exactly what happened before this read `batch`
        # rather than `batch with something still to run`.
        if state.get("batch"):
            if not self._finish_batch():
                return False
            return True

        # A thread belongs to the model that made it. `set_model` clears the
        # ones in memory; a campaign read off disk afterwards is caught here.
        if state.get("thread_model") not in (None, self.model.settings.model):
            state["response_id"] = ""

        self._maybe_compact()

        # What this turn takes off the queue, kept so that a turn that is stopped
        # before its reply lands can put it back: the next one still owes the
        # model those answers.
        taken = list(state.get("unsent") or [])
        items = self._input_items()
        if not items and state.get("response_id"):
            # Nothing new to say and the thread is where we left it: the turn
            # is over. This is what keeps `run()` from spinning.
            self._idle()
            return False

        state["status"] = THINKING
        self.campaign.save()

        # A turn that follows a stop check thinks at full depth, whatever the
        # person set for the rest: that is the turn the check exists for.
        effort = "high" if state.pop("boost", False) else ""
        previous = state.get("response_id", "")
        continuing = {}
        if previous and getattr(self.model, "client_thread", False):
            continuing["thread"] = self.campaign.load_thread()
        try:
            reply = self.model.respond(
                instructions=_instructions(),
                items=items,
                tools=agent_tools.schemas(),
                previous_id=previous,
                effort=effort,
                **continuing,
            )
        except llm.LlmThreadGone:
            # The thread expired or cannot be continued. The record is the
            # record: replay it and carry on, which is why this is not an error.
            self.campaign.append({"type": "info",
                                  "text": "the model's thread could not be continued; "
                                          "replaying the campaign record"})
            state["response_id"] = ""
            reply = self.model.respond(
                instructions=_instructions(),
                items=self._transcript(),
                tools=agent_tools.schemas(),
                effort=effort,
            )

        if self.campaign.cancelled:
            # Stopped while the model was answering. The reply is dropped -- acting
            # on it is the one thing Stop was pressed to prevent -- and the thread
            # is left where it was, with what this turn took back in the queue.
            # The status goes back to `cancelled` because this turn set it to
            # `thinking` after the stop had already set it.
            state["unsent"] = taken + list(state.get("unsent") or [])
            if not self.campaign.deleted:
                state["status"] = CANCELLED
            self.campaign.save()
            return False

        if reply.get("thread"):
            self.campaign.save_thread(reply["thread"])
        state["response_id"] = reply["id"] if reply.get("stored") else ""
        state["thread_model"] = self.model.settings.model
        state["spent"]["turns"] = int(state["spent"].get("turns", 0)) + 1
        state["spent"]["searches"] = int(state["spent"].get("searches", 0)) + reply["searches"]
        for key, value in reply["usage"].items():
            state["usage"][key] = int(state["usage"].get(key, 0)) + int(value)
        # What this turn read, and when: the two numbers `_maybe_compact` weighs.
        state["last_input"] = int(reply["usage"].get("input", 0))
        state["last_turn_at"] = time.time()
        self.campaign.save()

        for note in reply.get("notices") or []:
            self.campaign.append({"type": "info", "text": note})
        if reply["text"]:
            self.campaign.append({"type": "message", "role": "assistant",
                                  "text": reply["text"]})
        for update in reply.get("updates") or []:
            self.campaign.append({"type": "update", "text": update})
        if reply.get("searches"):
            self.campaign.append({"type": "search", "count": reply["searches"]})

        if not reply["calls"]:
            if reply.get("truncated"):
                self._block("the model stopped mid-answer: "
                            + (reply.get("why_incomplete") or "the reply hit a limit")
                            + ". Continue the campaign to let it finish.")
                return False
            push = _stop_check_for(state, reply["text"])
            if push:
                self._push_back(push)
                return True
            self._idle()
            return False

        state["batch"] = [{"call_id": call["call_id"], "name": call["name"],
                           "arguments": call["arguments"]} for call in reply["calls"]]
        state["status"] = RUNNING
        self.campaign.save()
        context = self._tool_context()
        for call in reply["calls"]:
            arguments = _readable(call["arguments"])
            self.campaign.append({"type": "call", "call_id": call["call_id"],
                                  "name": call["name"],
                                  "arguments": arguments,
                                  # What this call costs, not what the tool can
                                  # cost: a design on `mock` is free and the
                                  # panel should not mark it as spending money.
                                  "cost": agent_tools.cost_of(context, call["name"],
                                                              arguments)})
        return self._finish_batch()

    def _finish_batch(self) -> bool:
        """Run whatever in the current batch has no answer yet.

        Returns False when something is waiting on a human. The outputs stay in
        the batch until the next model turn consumes them, so an approval
        arriving ten minutes later resumes exactly here.
        """
        state = self.campaign.state
        for call in state.get("batch", []):
            if "output" in call:
                continue
            if self.campaign.cancelled:
                return False

            name = call["name"]
            arguments = _arguments(call.get("arguments"))
            if isinstance(arguments, str):      # unparseable: tell the model so
                self._answer(call, {"error": arguments}, ok=False)
                continue

            # An identical call that has been refused twice with the same answer
            # is not run a third time: see REPEATED REFUSALS above.
            key = refusal_key(name, arguments)
            seen = (state.get("refusals") or {}).get(key) or {}
            if int(seen.get("n", 0)) >= REPEAT_SKIP_AT - 1:
                seen["n"] = count = int(seen["n"]) + 1
                self._answer(call, {"error": seen["error"],
                                    "repeated": repeat_skipped(count)}, ok=False)
                if count >= REPEAT_STOP_AT:
                    state["stuck"] = repeat_stopped(name, count)
                continue

            context = self._tool_context()
            cost = agent_tools.cost_of(context, name, arguments)

            # A campaign started with "do not ask me" pre-approves its own
            # requests. The budget is what stops it, not the gate -- which is
            # why raising one is a separate decision from skipping the other.
            if state.get("auto_approve") and cost == "gpu":
                key = agent_tools.approval_key(name, arguments)
                if key not in state.setdefault("approved", []):
                    state["approved"].append(key)
                    context.approved.add(key)

            try:
                result = agent_tools.run_tool(context, name, arguments)
            except NeedsApproval as gate:
                state["pending"] = {"call_id": call["call_id"], "tool": gate.tool,
                                    "arguments": gate.arguments, "why": gate.why,
                                    "key": agent_tools.approval_key(gate.tool,
                                                                    gate.arguments)}
                self._block(f"{gate.tool} needs your approval: {gate.why}")
                return False
            except (ToolError, headless.HeadlessError) as error:
                self._refused(call, key, str(error))
                continue
            except Exception as error:
                # A tool raising something unplanned is this code's bug, but
                # the campaign should not die of it: the model is told, and the
                # type is in the record for whoever reads it later.
                self._refused(call, key, f"{type(error).__name__}: {error}")
                continue

            # Only a call that actually ran counts as GPU work. A failed one
            # still counts as a tool call -- see `_answer`.
            if cost in ("gpu", "long"):
                # "long" is the person's laptop, not money: it is spent the same way, one
                # approval per run, but it is not a GPU job and does not count as one.
                if cost == "gpu":
                    # One job, except a wild type sent with its mutant: two jobs, one click.
                    state["spent"]["gpu_jobs"] = (int(state["spent"].get("gpu_jobs", 0))
                                                  + agent_tools.gpu_jobs_in(name, arguments))
                # An approval pays for one run. It used to stay in the list for good,
                # so a model that issued the same submission twice in one turn was
                # asked once and billed twice, the second time with nobody shown it.
                # A call that failed keeps its approval: retrying what never ran is
                # not a new charge.
                spent = agent_tools.approval_key(name, arguments)
                state["approved"] = [key for key in state.get("approved", []) if key != spent]
            self._remember(name, result)
            (state.get("refusals") or {}).pop(key, None)
            self._answer(call, result, ok=True)

        # Everything answered. The outputs become the next turn's input, ahead
        # of anything a person said while the tools were running.
        state["unsent"] = [llm.function_output(call["call_id"], call["output"])
                           for call in state.get("batch", [])] + list(state.get("unsent") or [])
        state["batch"] = []
        stuck = state.pop("stuck", "")
        if stuck:
            # Every call in the batch has its answer by now, so the person's
            # reply picks up exactly here. The count starts again: whoever
            # carries it on has said it should be tried.
            state["refusals"] = {}
            self.campaign.save()
            self._block(stuck)
            return False
        self.campaign.save()
        return True

    # ------------------------------------------------------------ bookkeeping

    def _tool_context(self) -> ToolContext:
        return ToolContext(
            config=self.context.config,
            jobs=self.context.jobs,
            scans=self.context.scans,
            campaign=self.campaign,
            approved=set(self.campaign.state.get("approved", [])),
            note=self.campaign.add_note,
        )

    def _remember(self, name: str, result: dict) -> None:
        """Keep the handles a person will want to click on.

        Jobs and scans the agent started are listed on the campaign so the
        panel can show them and `read_record` can report them, without either
        having to read the whole event log to find out.
        """
        state = self.campaign.state
        if isinstance(result, dict) and result.get("job") and name in (
                "submit_design", "fold_design"):
            jobs = state.setdefault("jobs", [])
            if result["job"] not in jobs:
                jobs.append(result["job"])
        if isinstance(result, dict) and result.get("scan") and name == "scan_landscape":
            scans = state.setdefault("scans", [])
            if result["scan"] not in scans:
                scans.append(result["scan"])

    def _refused(self, call: dict, key: str, error: str) -> None:
        """Answer a call the tool refused, and count it if it is the same refusal again."""
        table = self.campaign.state.setdefault("refusals", {})
        text = error[:300]
        seen = table.pop(key, None) or {}
        count = int(seen.get("n", 0)) + 1 if seen.get("error") == text else 1
        table[key] = {"n": count, "error": text}
        while len(table) > 24:          # bounded: the oldest is the least likely to come back
            table.pop(next(iter(table)))
        answer = {"error": error}
        if count >= REPEAT_NOTE_AT:
            answer["repeated"] = repeat_note(count)
        self._answer(call, answer, ok=False)

    def _answer(self, call: dict, result: dict, ok: bool) -> None:
        """Give one call its answer, and charge the budget for having made it.

        Every call that reached a tool is charged, successful or not. The
        budget has to bound *attempts*: a model that has found a call it can
        get wrong will make it again, and a counter that only moved on success
        would let that run until the tokens ran out instead of until the budget
        did.
        """
        spent = self.campaign.state.setdefault("spent", {})
        spent["tool_calls"] = int(spent.get("tool_calls", 0)) + 1
        exchange = self.campaign.state.setdefault("exchange", {"calls": 0, "pushes": 0})
        exchange["calls"] = int(exchange.get("calls", 0)) + 1
        call["output"] = _truncate(json.dumps(result, default=str))
        self._record_result(call, result, ok=ok)

    def _record_result(self, call: dict, result: dict, ok: bool) -> None:
        self.campaign.append({
            "type": "result",
            "call_id": call["call_id"],
            "name": call["name"],
            "ok": ok,
            # The event log is what a person reads, so it carries the shape of
            # the answer rather than the whole of it. The full result went to
            # the model; the artifacts and files are on disk either way.
            "result": _summarise(result),
        })

    def _input_items(self) -> list:
        """What is new since the model last spoke, taken rather than read.

        With a stored thread this is only the new items; without one it is the
        whole transcript, replayed from the log. Both come from the same
        record -- the difference is an upload, not a source of truth.

        Taken, because a message can arrive from the browser while the model is
        mid-turn: emptying the queue here and now means the next turn sends it
        once, rather than this turn sending it and the next one clearing it.
        """
        state = self.campaign.state
        if not state.get("response_id"):
            # What was never sent goes in whole: the newest answers are the ones
            # the model has not read yet, and a replay is no moment to shorten them.
            whole = {item["call_id"]: item["output"] for item in state.get("unsent") or []
                     if item.get("type") == "function_call_output"}
            state["unsent"] = []
            self.campaign.save()
            return self._transcript(whole)
        items = list(state.get("unsent") or [])
        if items:
            state["unsent"] = []
            self.campaign.save()
        return items

    def _transcript(self, whole: dict | None = None) -> list:
        """The campaign, as model input, from the event log.

        The log is append-only and ordered, so this is a replay rather than a
        reconstruction. Tool results are included as they were sent, from the
        summaries the log keeps -- except past the compaction line, where the
        older work is folded into a timeline (proteincad/compaction.py), and
        for the answers in `whole`, which are the ones not yet sent.
        """
        through = int((self.campaign.state.get("compaction") or {}).get("through", 0))
        return compaction.render(self.campaign.events(limit=10_000), through, whole)

    def _static_tokens(self) -> int:
        """About what the instructions and the tools cost every turn, wherever the thread is."""
        tools = json.dumps(agent_tools.schemas(), separators=(",", ":"))
        return (len(_instructions()) + len(tools)) // 4

    def _maybe_compact(self) -> None:
        """Fold the older half of a long conversation, before the next turn reads it.

        The conversation is what the last turn read, less the fixed part. A
        long one is compacted at once; a middling one only when more than a few
        minutes have passed, because then the provider's cache has gone and the
        turn pays for all of it again either way. See proteincad/compaction.py
        for what is kept, and why this is a replay and not a summary.
        """
        state = self.campaign.state
        hard = compaction.hard_limit()
        read = int(state.get("last_input", 0))
        if not hard or not read or read < int(state.get("compact_not_before", 0)):
            return
        conversation = max(0, read - self._static_tokens())
        idle = time.time() - float(state.get("last_turn_at", 0) or 0)
        if not compaction.due(conversation, idle, hard):
            return
        events = self.campaign.events(limit=10_000)
        before = state.get("compaction") or {}
        line = compaction.plan(events, int(before.get("through", 0)))
        if not line:
            return
        folded = compaction.render(events, line)
        after = compaction.size(folded)
        if after > conversation * (1 - compaction.MIN_SAVING):
            # Not worth a cache. Say nothing and look again once it has grown.
            state["compact_not_before"] = read + max(10_000, conversation // 4)
            self.campaign.save()
            return
        state["compaction"] = {"through": line, "at": time.time(),
                               "times": int(before.get("times", 0)) + 1}
        state["compact_not_before"] = 0
        state["last_input"] = 0
        # The provider's thread is the long one; the next turn starts a new one
        # from the folded replay. `unsent` is kept: the answers in it go in whole.
        state["response_id"] = ""
        self.campaign.save()
        self.campaign.append({
            "type": "compacted", "through": line, "before": conversation, "after": after,
            "text": f"compacted the conversation: about {conversation // 1000}k tokens "
                    f"-> {max(1, after // 1000)}k (older tool results folded into a "
                    "timeline; the goal, your messages and the notes kept whole)"})

    # ----------------------------------------------------------- end states

    def _push_back(self, note: str) -> None:
        """Decline to let a working campaign end on its first paragraph.

        Logged as its own event, so the person reading the campaign can see it
        happened and why the next turn exists, and replayed from that event if
        the provider's thread is lost -- a nudge that only lived in the queue
        would vanish from a replay and leave the agent's next move unexplained.
        """
        state = self.campaign.state
        exchange = state.setdefault("exchange", {"calls": 0, "pushes": 0})
        exchange["pushes"] = int(exchange.get("pushes", 0)) + 1
        self.campaign.append({"type": "nudge", "text": "stop check: asked to keep going "
                              f"({exchange['pushes']} of {MAX_PUSHES})", "prompt": note})
        state.setdefault("unsent", []).append(llm.user_message(note))
        state["boost"] = True
        self.campaign.save()

    def _idle(self) -> None:
        self.campaign.state["status"] = IDLE
        self.campaign.state["pending"] = None
        self.campaign.save()

    def _block(self, why: str) -> None:
        self.campaign.state["status"] = BLOCKED
        self.campaign.state["error"] = why
        self.campaign.save()
        self.campaign.append({"type": "blocked", "text": why})

    def _fail(self, why: str) -> None:
        state = self.campaign.state
        state["status"] = FAILED
        state["error"] = why
        # Start the next attempt from the log rather than from the provider's
        # thread. A turn that failed may have left items sent-but-unanswered or
        # answered-but-unsent, and the event log is the only copy that is
        # certainly complete and certainly consistent -- replaying it is how a
        # campaign survives its own errors.
        state["response_id"] = ""
        state["unsent"] = []
        self.campaign.save()
        self.campaign.append({"type": "failed", "text": why})


# ------------------------------------------------------------------ the store


class AgentStore:
    """Every campaign this deployment has, and the threads running them.

    Held on the server's Context beside the job queue and the scans. Campaigns
    are read off disk, so one that was started before the last restart is still
    there -- which is the point of writing them down.
    """

    def __init__(self, directory: Path, context=None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.context = context
        self.loaded: dict[str, Campaign] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.model = llm.build_model()
        # What the key can use, as last reported by the provider. Filled by
        # check(), or by the one-shot below the first time the panel asks.
        self.models: list[str] = []
        # The ones that do not look like agents -- speech, images, embeddings.
        # Kept rather than discarded so the menu can show them under their own
        # heading: a model this build guessed wrong about must still be
        # reachable, or the guess becomes a refusal.
        self.other_models: list[str] = []
        self.asked_models = False
        # Why the live list is missing, when it is. Swallowing that failure and
        # showing the built-in catalogue instead is what made a short menu
        # indistinguishable from a broken one: the panel looked like proof the
        # account had nothing newer, when the truth was that asking had failed.
        self.models_why = ""
        self.lock = threading.Lock()
        self._recall_model()

    # ------------------------------------------------------------- readiness

    def ready_model(self) -> llm.Model:
        """The model, with one more look for a key if it has none.

        Setting a key up means writing a file or exporting a variable, and the
        natural next move is to reload the page. Re-reading here is what makes
        that work, instead of "restart the server" being step four of a
        three-step setup.
        """
        if not self.model.configured:
            self.model.refresh()
        return self.model

    def status(self) -> dict:
        """Whether the agent can run at all, and what it is made of.

        Shaped like the landscape backends: a capability is reported with its
        reason, so the panel says what to do rather than offering a button that
        fails. Three things can be missing independently -- the key, the model
        name and node -- and each has a different fix.
        """
        self.ready_model()
        self._fill_models()
        ready, why = headless.available()
        return {
            "configured": self.model.configured,
            "why": self.model.why_not(),
            "provider": self.model.settings.public(),
            # What else this key could be pointed at, and whether choosing is
            # even available here. `models` is what the provider last said it
            # has, which is the truth and is empty until something asked.
            # `offered` is always populated, because a menu that is empty until
            # you press a button reads as a menu with one item in it -- which
            # is how a campaign ends up on whichever model was the default.
            "models": list(self.models),
            "offered": self.offered(),
            "providers": [dict(entry) for entry in llm.PROVIDERS.values()],
            "model_pinned": self.model_pinned(),
            "effort_pinned": self.effort_pinned(),
            "efforts": list(llm.efforts_for(self.model.settings.provider)),
            "structural_tools": {"available": ready, "why": why,
                                 "node": headless.version()},
            "budget": dict(BUDGET),
            "tools": agent_tools.catalogue(),
            "campaigns": self.list(),
        }

    def _fill_models(self) -> None:
        """Ask the provider what it has, once, the first time anyone looks.

        Pressing a button to find out which models exist is a step nobody
        knows to take, and the menu until they took it was the one model
        already configured -- which reads as the only one there is. One GET
        per provider per server start is a cheap way to never show that again.

        A failure here is not fatal -- the panel still has the fallback menu
        and the Test button -- but it is no longer silent. A menu showing four
        models because the catalogue holds four, and a menu showing four
        because the provider refused the key, look identical; the second is a
        thing somebody needs to be told.
        """
        if self.asked_models or not self.model.configured:
            return
        self.asked_models = True
        try:
            verdict = self.model.check()
        except Exception as error:              # noqa: BLE001 - never fatal here
            self.models_why = f"could not ask this key what it has: {error}"
            return
        if verdict.get("models"):
            self.models = list(verdict["models"])
            self.other_models = list(verdict.get("other_models") or [])
            self.models_why = ""
        else:
            self.models_why = (verdict.get("why")
                               or "the provider returned no models for this key")

    def offered(self) -> list:
        """The menu: every model worth showing, grouped by whose it is.

        Built from the suggestion catalogue, the live list when there is one,
        and whatever is configured right now -- so the current model is always
        in it even if it is in neither of the others, and a provider with no
        key still appears with `ready: false` rather than vanishing. Not
        knowing a provider exists is the thing this is for: a menu that only
        lists what is already working cannot be used to start using anything
        else.
        """
        live = {llm.provider_of(name) for name in self.models}
        current = self.model.settings.model
        out = []
        for provider, entry in llm.PROVIDERS.items():
            names = list(llm.SUGGESTED.get(provider, ()))
            if provider in live:
                # The provider's own answer about itself wins over the
                # catalogue, which is only ever a guess about what a key has.
                names = [n for n in self.models if llm.provider_of(n) == provider] or names
            if llm.provider_of(current) == provider and current not in names:
                names = [current, *names]
            others = [n for n in self.other_models
                      if llm.provider_of(n) == provider] if provider in live else []
            out.append({
                "provider": provider,
                "label": entry["label"],
                "note": entry["note"],
                "models": names,
                # Everything else the key has. Shown under its own heading
                # rather than dropped, because the rule that sorts them is a
                # guess about a name.
                "other": others,
                "ready": bool(llm.read_key(provider)),
                "why": "" if llm.read_key(provider)
                       else f"no key: set {entry['key_env']} (or its _FILE form) and reload",
                "listed": provider in live,
                # Why this is the built-in catalogue rather than the key's own
                # answer. Only ever set when there is a key and asking it did
                # not work -- which is exactly the case that used to look like
                # an account with no good models on it.
                "why_not_listed": ("" if provider in live or not llm.read_key(provider)
                                   else self.models_why),
            })
        return out

    def check(self) -> dict:
        """Ask the provider whether this key and this model actually work.

        The model list it comes back with is kept, so the panel can offer a
        menu of what this key can actually use rather than a text box to guess
        a name into.
        """
        verdict = self.ready_model().check()
        if verdict.get("models"):
            self.models = list(verdict["models"])
            self.other_models = list(verdict.get("other_models") or [])
        return verdict

    # The model is a per-person choice, so it is remembered rather than being
    # retyped every session. Configuration still wins: a deployment that names
    # a model in the environment means it, and the panel says so instead of
    # letting a click appear to change something it cannot.
    def model_pinned(self) -> bool:
        return bool(os.environ.get("PROTEINCAD_AGENT_MODEL", "").strip())

    def set_model(self, name: str) -> dict:
        name = str(name or "").strip()
        previous = self.model.settings.model
        if not name:
            raise ToolError("say which model to use")
        if len(name) > 100 or any(c.isspace() for c in name):
            raise ToolError(f"{name!r} is not a model id")
        if self.model_pinned():
            raise ToolError(
                "this server was started with PROTEINCAD_AGENT_MODEL set, so the model is "
                "configuration rather than a preference. Restart it without that variable "
                "to choose from here.")

        # Switching provider is switching class -- a Claude id is driven over
        # the Messages API and a GPT id over the Responses API -- so the model
        # is rebuilt rather than renamed. Rebuilt either way, because that also
        # re-reads the right key: both can be present at once, and which one is
        # used follows the name that was picked.
        settings = llm.Settings.from_env(name)
        settings.effort = self.model.settings.effort
        self.model = llm.build_model(settings)
        # What this key can use was learned about the other provider. Asking
        # again is one button, and offering a stale menu is worse than none.
        if llm.provider_of(name) != llm.provider_of(previous):
            self.models = []
            self.other_models = []
            self.models_why = ""
            self.asked_models = False
        self._remember_setting(model=name)

        # A stored thread belongs to the model that made it. Carrying one into
        # a different model is the kind of thing that works until it does not,
        # and the record is replayable anyway -- so every open campaign starts
        # its next turn from the log instead.
        for campaign in list(self.loaded.values()):
            if campaign.state.get("response_id"):
                campaign.state["response_id"] = ""
                campaign.save()
        return self.status()

    def _settings_path(self) -> Path:
        return self.dir / "settings.json"

    def _remember_setting(self, **changes) -> None:
        """Keep a preference across restarts, without losing the others.

        It used to write `{"model": name}` over the whole file, which was fine
        while the model was the only preference there was and would have
        silently dropped the effort the moment there were two.
        """
        try:
            saved = json.loads(self._settings_path().read_text())
            if not isinstance(saved, dict):
                saved = {}
        except (OSError, json.JSONDecodeError):
            saved = {}
        saved.update(changes)
        try:
            self._settings_path().write_text(json.dumps(saved, indent=2))
        except OSError:
            # A preference that cannot be written is not worth failing a
            # request over; it just will not survive a restart.
            pass

    def _recall_model(self) -> None:
        """Apply the remembered choices, unless configuration names them."""
        try:
            saved = json.loads(self._settings_path().read_text())
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(saved, dict):
            return
        name = str(saved.get("model") or "").strip()
        if name and not self.model_pinned():
            # Rebuilt, not renamed: the name decides the class, the address and
            # the key. Renaming left a remembered Claude model being sent to
            # OpenAI after a restart.
            settings = llm.Settings.from_env(name)
            settings.effort = self.model.settings.effort
            self.model = llm.build_model(settings)
        # Read separately from the model, and pinned separately: a deployment
        # may well name one and leave the other to the person.
        effort = str(saved.get("effort") or "").strip().lower()
        if effort in llm.ALL_EFFORTS and not self.effort_pinned():
            self.model.settings.effort = effort

    def effort_pinned(self) -> bool:
        return bool(os.environ.get("PROTEINCAD_AGENT_EFFORT", "").strip())

    def set_effort(self, effort: str) -> dict:
        """How hard the model thinks per turn, from now on.

        A preference rather than a fact about the deployment, so it is
        remembered -- and it is on the model's settings rather than rebuilt
        like `set_model`, because changing it switches nothing: the same model
        over the same API, asked to spend more or less.
        """
        wanted = str(effort or "").strip().lower()
        allowed = llm.efforts_for(self.model.settings.provider)
        if wanted not in allowed:
            raise ToolError(f"{effort!r} is not a reasoning effort for "
                            f"{self.model.settings.model}. Pick one of {', '.join(allowed)}.")
        if self.effort_pinned():
            raise ToolError(
                "this server was started with PROTEINCAD_AGENT_EFFORT set, so the effort "
                "is configuration rather than a preference. Restart it without that "
                "variable to choose from here.")
        self.model.settings.effort = wanted
        self._remember_setting(effort=wanted)
        return self.status()

    # ------------------------------------------------------------ campaigns

    def list(self, limit: int = 30) -> list[dict]:
        folders = [p for p in self.dir.iterdir()
                   if p.is_dir() and (p / "campaign.json").is_file()]
        folders.sort(key=lambda p: _mtime(p / "campaign.json"), reverse=True)
        out = []
        for folder in folders[:limit]:
            campaign = self.get(folder.name)
            if campaign is None:
                continue
            state = campaign.state
            out.append({
                "id": state["id"], "title": state.get("title"), "goal": state.get("goal"),
                "status": state.get("status"), "created": state.get("created"),
                "updated": state.get("updated"), "spent": state.get("spent"),
                "artifacts": len(state.get("artifacts", [])),
                "events": state.get("events", 0),
            })
        return out

    def get(self, campaign_id: str) -> Campaign | None:
        if not SAFE_ID.match(str(campaign_id or "")):
            return None
        with self.lock:
            if campaign_id in self.loaded:
                return self.loaded[campaign_id]
        campaign = Campaign.load(self.dir / campaign_id)
        if campaign is None:
            return None
        with self.lock:
            self.loaded.setdefault(campaign_id, campaign)
            return self.loaded[campaign_id]

    def start(self, goal: str, *, budget: dict | None = None, auto_approve: bool = False,
              scene: dict | None = None, structures: list | None = None) -> Campaign:
        if not self.ready_model().configured:
            raise ToolError(self.model.why_not())
        goal = str(goal or "").strip()
        if not goal:
            raise ToolError("say what the agent should do")
        campaign = Campaign.create(self.dir, goal, budget=budget,
                                   auto_approve=auto_approve, scene=scene,
                                   structures=structures)
        with self.lock:
            self.loaded[campaign.state["id"]] = campaign
        self.wake(campaign)
        return campaign

    def message(self, campaign: Campaign, text: str) -> Campaign:
        """A person says something. Which also un-blocks a blocked campaign."""
        text = str(text or "").strip()
        if not text:
            raise ToolError("there is nothing in that message")
        campaign.append({"type": "message", "role": "user", "text": text})
        campaign.state["exchange"] = {"calls": 0, "pushes": 0}
        campaign.state["refusals"] = {}
        # Queued as an input item as well as logged. The log is the record, but
        # a campaign whose thread the provider still holds is sent only what is
        # new -- so a message that was merely logged would never be read.
        campaign.state.setdefault("unsent", []).append(llm.user_message(text))
        preload_skills(campaign, text, queue=True)
        if campaign.state.get("status") in (CANCELLED, FAILED, BLOCKED, IDLE):
            campaign.state["error"] = ""
            if campaign.state.get("status") == CANCELLED:
                # Saying something to a stopped campaign restarts it. The
                # alternative is a dead record and a new campaign that has to
                # be told everything again.
                campaign.state["status"] = IDLE
                campaign.state["cancel_requested"] = False
        campaign.save()
        # A message arriving mid-batch is answered after the batch: the model
        # is owed its outputs first, and this is now in the queue behind them.
        self.wake(campaign)
        return campaign

    def decide(self, campaign: Campaign, approve: bool, why: str = "") -> Campaign:
        """Answer the gate a campaign is parked on."""
        pending = campaign.state.get("pending")
        if not pending:
            raise ToolError("this campaign is not waiting for approval")

        if approve:
            approved = campaign.state.setdefault("approved", [])
            if pending["key"] not in approved:
                approved.append(pending["key"])
            campaign.append({"type": "approved", "tool": pending["tool"],
                             "call_id": pending["call_id"]})
        else:
            # A decline is an answer, not an error: the tool call gets a result
            # saying so, and the model decides what to do instead.
            text = why or "the person declined this"
            for call in campaign.state.get("batch", []):
                if call["call_id"] == pending["call_id"]:
                    call["output"] = json.dumps({"declined": text})
            campaign.append({"type": "declined", "tool": pending["tool"],
                             "call_id": pending["call_id"], "text": text})

        campaign.state["pending"] = None
        campaign.state["error"] = ""
        campaign.save()
        self.wake(campaign)
        return campaign

    def raise_budget(self, campaign: Campaign, extra: dict) -> Campaign:
        budget = campaign.state.setdefault("budget", dict(BUDGET))
        spent = campaign.state.get("spent", {})
        for key in ("turns", "tool_calls", "gpu_jobs"):
            if key not in extra:
                continue
            added = max(0, int(extra[key]))
            # Added to what has been spent, not to the old limit: "20 more
            # turns" means twenty more from here, which is what the person
            # pressing the button meant.
            budget[key] = int(spent.get(key, 0)) + added
        campaign.state["error"] = ""
        campaign.save()
        campaign.append({"type": "budget", "budget": dict(budget)})
        self.wake(campaign)
        return campaign

    def cancel(self, campaign: Campaign) -> Campaign:
        campaign.cancel()
        return campaign

    def delete(self, campaign: Campaign) -> dict:
        """Remove one campaign from disk: its record, notes, workspace and results.

        What it was made of is counted first and handed back, so the panel can
        say what went rather than that something did. It cannot be undone, and
        it is the person's to do -- there is no tool for it, so the agent can
        never delete a record, its own or an earlier campaign's.

        At any moment, including while it is working. This used to refuse a
        campaign with a live thread, and a stalled one -- a model call that never
        answers, a `wait_for` on a job that went nowhere -- keeps its thread for
        as long as it stalls, so the one campaign somebody most wanted gone was
        the one that could not be deleted. A Python thread cannot be killed, so
        the campaign is marked deleted instead: that is what its loop checks
        between steps, and from then on every write it attempts is a no-op, so
        nothing it does when it wakes can put the folder back. The thread then
        ends on its own, and a model call still in flight is simply dropped.
        GPU jobs it already started are not part of the campaign and keep going.

        The folder is checked rather than trusted: directly inside this store,
        not a link, and holding a campaign record. The id was already matched
        against `SAFE_ID`, but the cost of being wrong here is somebody's data.
        """
        campaign_id = campaign.state["id"]
        folder = campaign.dir
        with self.lock:
            inside = (folder.parent.resolve() == self.dir.resolve()
                      and folder.name == campaign_id
                      and not folder.is_symlink()
                      and (folder / "campaign.json").is_file())
            if not inside:
                raise ToolError(f"{campaign_id} is not a campaign folder in this store, so "
                                "it was not deleted.")
            gone = {
                "deleted": campaign_id,
                "title": campaign.state.get("title") or campaign_id,
                "results": len(campaign.state.get("artifacts", [])),
                "files": len(campaign.list_files()),
                "notes": int(campaign.state.get("note_count", 0)),
            }
            # Marked first, and under the campaign's own lock, so an event being
            # appended finishes before the folder starts to go.
            with campaign.lock:
                campaign.deleted = True
            self._remove_folder(folder)
            self.loaded.pop(campaign_id, None)
            self.threads.pop(campaign_id, None)
        return gone

    @staticmethod
    def _remove_folder(folder: Path) -> None:
        """`rmtree`, tried again if a thread that was mid-write puts a file in the way.

        The campaign is already marked deleted, so nothing new starts; what can
        still land is a write that began before the mark, and it lands within a
        moment. Only that is waited out -- a folder that will not go after that
        is an error the person should be told about, not one to hide.
        """
        for attempt in range(5):
            try:
                shutil.rmtree(folder)
                return
            except FileNotFoundError:
                return
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    # -------------------------------------------------------------- threads

    def wake(self, campaign: Campaign) -> None:
        """Run this campaign on its own thread, if it is not already running.

        One thread per campaign and never two: `wait_for` blocks for minutes,
        and a second thread stepping the same record would interleave turns.
        """
        campaign_id = campaign.state["id"]
        with self.lock:
            thread = self.threads.get(campaign_id)
            if thread is not None and thread.is_alive():
                return
            if campaign.state.get("status") == CANCELLED:
                return
            thread = threading.Thread(target=self._work, args=(campaign,), daemon=True,
                                      name=f"proteincad-agent-{campaign_id[:8]}")
            self.threads[campaign_id] = thread
            thread.start()

    def _work(self, campaign: Campaign) -> None:
        agent = Agent(campaign, self.context, self.model)
        try:
            agent.run()
        finally:
            with self.lock:
                self.threads.pop(campaign.state["id"], None)
            # A message or an approval that arrived while this thread was
            # finishing would otherwise sit unread until something else poked
            # the campaign.
            if (campaign.state.get("status") == IDLE
                    and campaign.state.get("unsent")):
                self.wake(campaign)


# --------------------------------------------------------------------- helpers


def _arguments(raw) -> dict | str:
    """The model's arguments, parsed. A string back is the error to report."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError) as error:
        return f"those arguments are not valid JSON ({error}); send them again"
    if not isinstance(parsed, dict):
        return "arguments have to be a JSON object"
    return parsed


def _readable(raw) -> dict:
    parsed = _arguments(raw)
    return parsed if isinstance(parsed, dict) else {"unparsed": str(raw)[:400]}


_truncate = compaction.truncate


# Keys whose value *is* the message rather than a payload. A 2 kB `pdb` is
# worth replacing with its length in the event log; a 2 kB `error` is not --
# the whole reason it exists is to be read, and "<601 characters>" is the one
# summary of it that helps nobody. Found by a refusal that listed every tool
# and crossed the limit when the thirty-ninth was added.
MESSAGE_KEYS = frozenset({"error", "why", "verdict", "note", "reads_as", "advice"})


def _summarise(result) -> dict:
    """A result as the event log keeps it: shapes, not payloads."""
    if not isinstance(result, dict):
        return {"value": _truncate(str(result))}
    out = {}
    for key, value in result.items():
        if isinstance(value, str) and len(value) > 600 and key in MESSAGE_KEYS:
            out[key] = value[:600] + f"… ({len(value)} characters in all)"
        elif isinstance(value, str) and len(value) > 600:
            out[key] = f"<{len(value)} characters>"
        elif isinstance(value, list) and len(value) > 24:
            out[key] = value[:24] + [f"…{len(value) - 24} more"]
        else:
            out[key] = value
    return out


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
