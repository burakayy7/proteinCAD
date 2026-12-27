"""Compacting a campaign's conversation, without asking a model to summarise it.

A campaign is hours long and the conversation grows with every tool call: each
answer joins the thread and is read again, in full, on every later turn. By the
fortieth turn most of what the model is paying to re-read is the result of a
call it made at the tenth, which it has long since used, and the cost of a
turn and the care the model takes over it both go the wrong way.

The record already holds everything. `events.ndjson` is append-only and
complete, the notes are on disk, the files and jobs are named in it, and the
agent is told that context is not memory. So compacting is a *replay*, not a
summary: the same log, rendered more briefly past a line that only moves
forward.

    before the line   the goal and everything the person said, verbatim. Each
                      older tool call as one line: its name, what it was
                      asked, the part of the answer that matters -- and a
                      refusal in enough words to not be sent again. The
                      agent's own notes, whole. Nothing is asked of a model,
                      so nothing in it can be invented.
    after the line    the last few tool calls exactly as they were sent.

Why a replay and not a model-written summary. A summary is one more call to
pay for, it is written by the thing that is already confused when a context is
too long, and its mistakes are silent. A replay is deterministic: the same log
gives the same text, so a provider's cache holds from one turn to the next
until the next compaction, and a thread lost to a restart is rebuilt as the
same prefix instead of a different one.

When. A compaction costs one turn's cache -- the new, shorter thread is
written once. That is worth it when the thread is long, and free when the
cache has gone cold anyway (a GPU job outlasts the few minutes a provider
keeps one), so there are two thresholds: a long conversation is compacted on
any turn, and a middling one only on a turn that would have paid for all of it
again regardless. The model never sees either number.

This file is the one source of the wording and the thresholds; its port,
`web/src/agent/compaction.js`, holds the same ones, and a check test renders
one log in both and compares them.
"""

from __future__ import annotations

import json
import math
import os
import re

# A reply big enough to be a structure file is not a tool result, it is a file.
MAX_RESULT_CHARS = 24_000

# The conversation, in tokens, past which any turn is compacted. The model's
# own figure, taken from the last turn's usage less the fixed part (the
# instructions and the tools). 0 turns compaction off.
HARD_TOKENS = 90_000
# A conversation of this share of the hard limit is compacted when the cache
# is cold anyway.
SOFT_SHARE = 0.45
# Seconds without a model turn after which a provider's cache has gone.
COLD_SECONDS = 300
# The most recent tool calls kept exactly as they were sent.
KEEP_CALLS = 10
# Below this many older calls there is nothing worth folding.
MIN_OLD_CALLS = 6
# How much of the conversation must be saved for it to be worth the cache.
MIN_SAVING = 0.25
# The newest this many older calls get a full line; the rest a terse one, so
# the timeline of a very long campaign cannot grow without bound.
FULL_LINES = 60
LINE_CHARS = 320
TERSE_CHARS = 110
ARGUMENT_CHARS = 140
NOTE_CHARS = 1500
SAID_CHARS = 500
# Older playbooks that are kept whole rather than as a pointer: the newest
# ones are the procedure the agent is working under.
KEPT_PLAYBOOKS = 2

HEADER = (
    "[proteinCAD, not the person] The conversation was compacted to keep every turn "
    "cheap and clear. This is what happened before your most recent steps, oldest "
    "first: each tool call with the part of its answer that matters, and your own "
    "notes in full. Nothing is lost from the campaign -- files are in your workspace "
    "(`list_library`), results and notes in `read_record`, jobs in `job_status`. "
    "Look a thing up again when you need a number that is not here; do not quote one "
    "that is not on this page or in a recent answer.")
CONTINUED = "[proteinCAD, not the person] Earlier work, compacted (continued):"

# What a line says first about a result, whatever order its keys came in.
FIRST_KEYS = ("error", "refused", "verdict", "reads_as", "status", "job", "scan",
              "saved", "file", "name", "ok", "accepted", "reading", "summary", "message")


def enabled() -> bool:
    return hard_limit() > 0


def hard_limit() -> int:
    """`PROTEINCAD_AGENT_COMPACT_AT`, in conversation tokens; 0 or `off` is never."""
    raw = os.environ.get("PROTEINCAD_AGENT_COMPACT_AT", "").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return 0
    try:
        value = int(raw)
    except ValueError:
        return HARD_TOKENS
    return value if value > 0 else HARD_TOKENS


def soft_limit(hard: int) -> int:
    return int(hard * SOFT_SHARE)


def truncate(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return (text[:MAX_RESULT_CHARS]
            + f"\n…truncated at {MAX_RESULT_CHARS} characters. Ask for a narrower slice "
              "of this, or read it with a tool that summarises.")


def due(conversation: int, idle: float, hard: int) -> bool:
    """Is a conversation of this many tokens, after this many idle seconds, to be compacted?"""
    if hard <= 0 or conversation < soft_limit(hard):
        return False
    return conversation >= hard or idle >= COLD_SECONDS


# ----------------------------------------------------------------- the lines


def _number(value) -> str:
    """A number as short as it can be, the same in Python and in the page.

    Plain digits wherever there is room for them: `repr` and `toString` agree
    there and disagree about exponents, so the exponent is spelled out here.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    if abs(value) >= 1000:
        return str(math.floor(value + 0.5))
    if abs(value) < 1e-4:
        return re.sub(r"e([+-])0*(\d)", r"e\1\2", f"{value:.2e}")
    return f"{value:.4g}"


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _value(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, (bool, int, float)):
        return _number(value)
    if isinstance(value, str):
        return json.dumps(_clip(value, 120), ensure_ascii=False)
    if isinstance(value, list):
        if len(value) <= 3 and all(isinstance(v, (bool, int, float, str)) for v in value):
            return "[" + ",".join(_value(v) for v in value) + "]"
        return f"[{len(value)}]"
    if isinstance(value, dict):
        keys = list(value)
        return "{" + ",".join(str(k) for k in keys[:6]) + ("…" if len(keys) > 6 else "") + "}"
    return _clip(str(value), 60)


def digest(result, limit: int = LINE_CHARS) -> str:
    """The part of an answer that a later turn needs, in at most `limit` characters.

    Scalars in full, lists by length, mappings by their keys: the headline and
    where to look for the rest. The keys that carry a verdict come first, and
    a refusal gets room, because the point of keeping it is that it is read.
    """
    if not isinstance(result, dict):
        return _clip(_value(result), limit)
    order = [k for k in FIRST_KEYS if k in result] + [k for k in result if k not in FIRST_KEYS]
    parts: list[str] = []
    used = 0
    for key in order:
        value = result[key]
        part = f"{key}={_value(value)}"
        if key in ("error", "refused") and isinstance(value, str):
            part = f"{key}={json.dumps(_clip(value, max(limit - 20, 120)), ensure_ascii=False)}"
        if used + len(part) + 2 > limit and parts:
            parts.append("…")
            break
        parts.append(part)
        used += len(part) + 2
    return _clip("; ".join(parts), limit + 24)


def _arguments(arguments) -> str:
    try:
        text = json.dumps(arguments or {}, separators=(",", ":"), ensure_ascii=False,
                          sort_keys=True)
    except (TypeError, ValueError):
        text = str(arguments)
    return _clip(text, ARGUMENT_CHARS)


# --------------------------------------------------------------- the planning


def plan(events: list, through: int = 0, keep: int = KEEP_CALLS) -> int:
    """Where the line would go now: the sequence number before the `keep`-th newest call.

    0 when there is not enough older work to be worth folding, or when the
    line would not move forward.
    """
    calls = [e for e in events if e.get("type") == "call"]
    if len(calls) - keep < MIN_OLD_CALLS:
        return 0
    line = int(calls[len(calls) - keep].get("seq", 0)) - 1
    return line if line > through else 0


# ---------------------------------------------------------------- the render


def render(events: list, through: int = 0, full_outputs: dict | None = None) -> list:
    """The campaign as model input, from the event log.

    With `through` 0 this is the replay the agent has always done. Past it,
    everything at or before that sequence number is folded as described at the
    top of this file, and everything after is as it was. `full_outputs` maps a
    call id to the answer exactly as it was sent: the newest answers are the
    ones the model has not read yet, and a replay is no moment to shorten them.
    """
    from . import llm

    full_outputs = full_outputs or {}
    items: list = []
    pending: dict[str, dict] = {}

    # Pair every call with its answer first: a parallel batch writes its calls
    # and then its results, so the line that follows `through` can be a result
    # whose call is on the other side of it.
    answers: dict[str, tuple] = {}
    for event in events:
        kind = event.get("type")
        if kind == "result":
            answers[event["call_id"]] = ("result", event)
        elif kind == "declined":
            answers.setdefault(event["call_id"], ("declined", event))

    old = [e for e in events if e.get("type") == "call" and int(e.get("seq", 0)) <= through]
    old_ids = {e["call_id"] for e in old} if through else set()
    skills_seen = [e for e in events if e.get("type") == "skills"
                   and int(e.get("seq", 0)) <= through]
    kept_skills = {e["seq"] for e in skills_seen[-KEPT_PLAYBOOKS:]}

    lines: list[str] = []
    state = {"first": True, "number": 0}

    def flush() -> None:
        if not lines:
            return
        head = HEADER if state["first"] else CONTINUED
        state["first"] = False
        items.append(llm.user_message(head + "\n" + "\n".join(lines)))
        lines.clear()

    def line_for(call: dict) -> str:
        state["number"] += 1
        number = state["number"]
        full = number > len(old) - FULL_LINES
        kind, answer = answers.get(call["call_id"], (None, None))
        head = f"{number}. {call['name']} {_arguments(call.get('arguments'))}"
        if kind == "result":
            result = answer.get("result")
            if answer.get("ok") is False:
                error = result.get("error") if isinstance(result, dict) else result
                repeated = " (refused again)" if isinstance(result, dict) and result.get(
                    "repeated") else ""
                body = "REFUSED" + repeated + ": " + _clip(
                    error, LINE_CHARS - 40 if full else TERSE_CHARS)
            else:
                body = "ok: " + (digest(result) if full else digest(result, TERSE_CHARS))
        elif kind == "declined":
            body = "declined by the person: " + _clip(answer.get("text", ""), 200)
        else:
            body = "no answer was recorded"
        line = f"{head} -> {body}"
        return line if full else _clip(line, TERSE_CHARS + 60)

    for event in events:
        kind = event.get("type")
        seq = int(event.get("seq", 0))
        folded = bool(through) and seq <= through
        if lines and not folded:
            flush()             # the fold ends where the line does

        if kind == "goal":
            flush()
            items.append(llm.user_message(event["text"]))
        elif kind == "message" and event.get("role") == "user":
            flush()
            items.append(llm.user_message(event["text"]))
        elif kind == "scene":
            if folded:
                size = len(json.dumps(event.get("scene"), default=str))
                lines.append(f"- the viewer showed a scene ({size} characters left out; "
                             "`current_scene` says what is on screen now)")
            else:
                flush()
                items.append(llm.user_message(
                    "What is on screen in the viewer right now:\n"
                    + json.dumps(event["scene"], default=str)[:8000]))
        elif kind == "handover":
            if folded:
                lines.append("- files handed over from the viewer: "
                             + ", ".join(event.get("files") or []))
            else:
                flush()
                items.append(llm.user_message(
                    "Every structure on screen has been copied into your workspace, "
                    "so you can open it by name right now -- nobody needs to send it "
                    "to you: " + ", ".join(event.get("files") or [])))
        elif kind == "nudge":
            if not folded:
                flush()
                items.append(llm.user_message(event["prompt"]))
        elif kind == "skills":
            if folded and seq not in kept_skills:
                lines.append("- playbooks loaded earlier: "
                             + ", ".join(event.get("names") or [])
                             + " (`load_skill` reads one again)")
            else:
                flush()
                items.append(llm.user_message(event["prompt"]))
        elif kind == "message":
            if folded:
                lines.append("- you said: " + _clip(event.get("text", ""), SAID_CHARS))
            else:
                flush()
                items.append(llm.assistant_message(event["text"]))
        elif kind == "call":
            if event["call_id"] in old_ids:
                kind_, answer_ = answers.get(event["call_id"], (None, None))
                arguments = event.get("arguments") or {}
                if event["name"] == "record_note" and kind_ == "result" and answer_.get("ok"):
                    # What the agent wrote down is what it will want back, so it
                    # is the one thing kept whole. Read from the call, not from
                    # the log's own `note` events: the page's record has none.
                    lines.append(f"- NOTE ({arguments.get('kind') or 'note'}): "
                                 + _clip(arguments.get("text", ""), NOTE_CHARS))
                    continue
                lines.append(line_for(event))
            else:
                flush()
                call = llm.function_call(event["call_id"], event["name"],
                                         json.dumps(event.get("arguments") or {},
                                                    default=str))
                pending[event["call_id"]] = call
                items.append(call)
        elif kind == "result":
            if event["call_id"] in old_ids:
                continue
            if event["call_id"] in pending:
                output = full_outputs.get(event["call_id"])
                if output is None:
                    output = truncate(json.dumps(event.get("result"), default=str))
                items.append(llm.function_output(event["call_id"], output))
                pending.pop(event["call_id"], None)
        elif kind == "declined":
            if event["call_id"] in old_ids:
                continue
            if event["call_id"] in pending:
                items.append(llm.function_output(event["call_id"],
                                                 json.dumps({"declined": event["text"]})))
                pending.pop(event["call_id"], None)
    flush()

    # A call with no output would make the next request invalid: the API
    # insists every function_call it is shown has an answer. One can be
    # left over when the process died between running a tool and writing
    # its result.
    for call_id in pending:
        items.append(llm.function_output(
            call_id, json.dumps({"error": "proteinCAD restarted before this call "
                                          "finished; its result is lost"})))
    return items


def size(items: list) -> int:
    """About how many tokens these are, counting four characters to one."""
    return -(-len(json.dumps(items, default=str)) // 4)
