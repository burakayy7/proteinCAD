"""Talking to the model, over the Responses API.

Standard library only, like the rest of the server, so `python3 -m proteincad`
still needs nothing installed. The whole provider surface is this file: one
request shape, one reply shape, and `Model.respond()` between them.

WHY THE RESPONSES API
---------------------
Three things it has that /v1/chat/completions does not, all of which this agent
wants: hosted `web_search` (the research half of the job, without this server
growing a crawler), reasoning effort as a dial, and a server-side thread --
`previous_response_id` -- so a long campaign does not re-upload its own history
on every turn.

The thread is an optimisation and never the record. The campaign on disk is the
record (see agent.py); if the stored response expires, or the account forbids
storage, `respond()` is handed the transcript instead and the turn proceeds.
That fallback is not an error path, it is the normal path for anyone who turns
storage off.

NOTHING IS HARDCODED
--------------------
Not the key, not the model, not even the endpoint:

    PROTEINCAD_OPENAI_KEY       the API key. Also OPENAI_API_KEY.
    PROTEINCAD_OPENAI_KEY_FILE  a file holding it, one line, instead
    PROTEINCAD_ANTHROPIC_KEY    the Anthropic key. Also ANTHROPIC_API_KEY.
    PROTEINCAD_ANTHROPIC_KEY_FILE   a file holding it, instead
    PROTEINCAD_AGENT_MODEL      model id                  (gpt-5.1, or
                                claude-opus-5-5 with only an Anthropic key)
    PROTEINCAD_AGENT_BASE_URL   API root   (each provider's own)
    PROTEINCAD_AGENT_EFFORT     reasoning effort                     (high)
                                OpenAI: none | minimal | low | medium | high
                                Claude: low | medium | high | xhigh | max
    PROTEINCAD_AGENT_WEB_SEARCH let the model search the web    (on)
    PROTEINCAD_AGENT_WEB_FETCH  let Claude read a page, capped  (off)
    PROTEINCAD_AGENT_STORE      keep a thread between turns     (on)
    PROTEINCAD_AGENT_TIMEOUT    seconds per request             (300)
    PROTEINCAD_AGENT_MAX_TOKENS reply cap, Claude only          (32000;
                                at least 64000 at xhigh or max)

A base URL that is not the provider's is deliberately allowed: any server
speaking one of these APIs answers, and the one thing this file must never do
is assume whose it is. What it will not do is guess a model name -- `check()`
asks the endpoint what it has, so a wrong name is a sentence in the panel
rather than a failure three tool calls into a campaign.

TWO PROVIDERS
-------------
One model is not enough. Choosing a protocol, or reasoning about a mechanism,
is a different kind of work from assembling a spec, and being able to put a
stronger model on the hard half is worth more than any amount of prompting. So
there are two: OpenAI over the Responses API and Anthropic over the Messages
API, and the model *name* picks between them -- `claude-...` is Anthropic's,
anything else is OpenAI's. Nothing above this file knows there are two.

Both keys may be set at once; the one that gets used follows the name. With
only an Anthropic key and no model named, the model is Claude. What differs
between the two is handled in `AnthropicModel`, not papered over: the Messages
API keeps no conversation, so that class hands the exact one back for the
caller to store (`reply["thread"]`), and `agent.py` replays the campaign log
only when it is gone.
"""

from __future__ import annotations

import http.client
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-5.1"
# `high`, not `medium`: measured 30 Nov over twelve campaigns, a model asked for
# `medium` spent 15 to 180 reasoning tokens per turn -- about 30 on the long
# ones, 1,372 across a 45-turn campaign -- and wrote about 200 tokens a turn in
# all. That is a model carrying out instructions rather than working a problem.
# Reasoning is billed at output rates and the input side is 96k a turn, so the
# dial is cheap where the thinking is the product.
DEFAULT_EFFORT = "high"
# OpenAI's dial, and Claude's. Different ends: Claude has no way to say "do not
# reason" that current models accept, and goes further up than OpenAI does.
EFFORTS = ("none", "minimal", "low", "medium", "high")
ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")
ALL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def efforts_for(provider: str) -> tuple:
    return ANTHROPIC_EFFORTS if provider == "anthropic" else EFFORTS


def clamp_effort(effort: str, provider: str) -> str:
    """The nearest setting this provider has. A choice made for one model
    survives switching to the other and back, so it is narrowed where it is
    used rather than where it is kept."""
    allowed = efforts_for(provider)
    if effort in allowed:
        return effort
    if effort not in ALL_EFFORTS:
        return DEFAULT_EFFORT
    below = ALL_EFFORTS.index(effort) < ALL_EFFORTS.index(allowed[0])
    return allowed[0] if below else allowed[-1]


def at_least(effort: str, floor: str) -> str:
    """The higher of two efforts, so a turn that must think can be made to
    without lowering what a person chose for the rest."""
    order = {name: rank for rank, name in enumerate(ALL_EFFORTS)}
    if floor not in order:
        return effort
    return floor if order.get(effort, -1) < order[floor] else effort

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_DEFAULT_MODEL = "claude-opus-5-5"

# Which models take what, by prefix. Anything else is simply not asked, and a
# model that says no anyway is handled by the degradation path.
_FALLBACK_MODELS = ("claude-fable-5", "claude-opus-5", "claude-sonnet-5-5")
_UPDATE_MODELS = ("claude-fable-5", "claude-mythos-5", "claude-opus-5-5",
                  "claude-sonnet-5-5")
# The web tools. The dated variants filter what they fetch before it reaches the
# conversation (so a long page costs the summary, not the page) and need a 4.6 or
# later model; the basic one is what every model takes. A model or account that
# refuses the newer type is moved to the older by `_drop_unsupported`, and one that
# refuses `web_fetch` loses only that.
WEB_SEARCH = "web_search_20260318"
WEB_SEARCH_BASIC = "web_search_20250305"
WEB_FETCH = "web_fetch_20260318"
# A fetched page enters the conversation whole and is read again on every later
# turn, so it is off unless asked for and, when on, capped: at most this many
# fetches in one request, and this many tokens of any one page.
WEB_FETCH_MAX_USES = 3
WEB_FETCH_MAX_TOKENS = 6000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
UPDATES_BETA = "thinking-display-updates-2026-08-18"
# A paused turn is resumed this many times before it is called stuck.
MAX_CONTINUATIONS = 5
# A conversation past this many input tokens is not carried into the next turn.
THREAD_TOKENS = 500_000
_CUT_SHORT = {
    "max_tokens": "the reply hit max_tokens",
    "model_context_window_exceeded": "the conversation filled the model's context window",
    "pause_turn": "a web search was still running after several continuations",
}
# A 400 that is about the conversation sent, not about a parameter.
_THREAD_REFUSED = re.compile(
    r"bound to a different|cannot be modified|without a corresponding|"
    r"tool_result.{0,40}after|ids were found without|invalid .{0,12}signature|"
    r"prompt is too long", re.IGNORECASE)

# A fallback menu for before the endpoint has been asked anything. Deliberately
# short and deliberately not authoritative: new models appear constantly, and a
# list written here is out of date the week after. `check()` asks the key what
# it really has and that answer replaces this entirely -- which is the only way
# a model released after this file was written can ever be offered.
SUGGESTED = {
    "openai": ("gpt-5.1", "gpt-5", "gpt-4.1"),
    "anthropic": ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2",
                  "claude-haiku-5-5"),
}

# What a model has to not be, to be worth offering *first* as the thing that
# drives an agent. A key's model list is everything the account can call --
# speech, images, embeddings, moderation, video -- and none of those can hold a
# tool loop.
#
# Two things about how this is used, both learned the hard way.
#
# It names what a model is rather than listing what is allowed, because an
# allow-list is how a model released this morning is invisible this morning.
#
# And it no longer *hides* anything, it sorts. A deny-list has the same failure
# mode as an allow-list, only rarer and so harder to notice: these are matched
# against a name, and a name is not a specification. A flagship with "live" in
# it vanished from the menu on the day it shipped, and the panel looked like
# proof the account did not have it. So a model that looks like a non-agent is
# now shown last under a label, instead of not being shown.
NOT_AGENTS = (
    "tts", "whisper", "transcribe", "audio", "realtime", "live",
    "embedding", "moderation", "image", "sora", "instruct",
    "babbage", "davinci",
)


def agent_capable(name: str) -> bool:
    """Does this look like a model that could drive the agent?

    Matched on hyphen-separated words rather than as substrings. A substring
    test calls `aurora-olive` an audio model because "live" is inside "olive",
    and the point of a deny-list is that it should be wrong less often than an
    allow-list, not differently often.

    A false answer is no longer a refusal: `sorted_models` puts these last
    rather than dropping them, so being wrong here costs an ordering, not a
    model.
    """
    low = str(name or "").strip().lower()
    if not low:
        return False
    words = set(re.split(r"[-_.\s]+", low))
    return not any(word in words for word in NOT_AGENTS)


def sorted_models(names) -> tuple[list, list]:
    """Every model a key has, split into the likely agents and the rest.

    Both lists come back ordered and neither is thrown away. Returning the
    second one is the whole change: the menu can show everything, with the
    speech and image models under their own heading, and then no model this
    file guessed wrong about can be invisible because of the guess.
    """
    every = sorted({str(name) for name in names if str(name).strip()}, key=model_rank)
    agents = [name for name in every if agent_capable(name)]
    others = [name for name in every if not agent_capable(name)]
    return agents, others


_VERSION = re.compile(r"^(?:gpt|o)-?(\d+(?:\.\d+)?)")
_DATED = re.compile(r"-\d{4}-\d{2}-\d{2}$")

# Where a name this file cannot read a version out of goes: above everything.
# A name in a shape nobody has seen before is far likelier to be a family that
# shipped last week than one that shipped in 2023, and the two mistakes do not
# cost the same. Ranked too low, a new flagship sits at the bottom of a
# hundred-item menu under the models it replaced, which is indistinguishable
# from not being offered. Ranked too high, an oddity sits at the top for one
# release and somebody scrolls past it.
UNVERSIONED = 1e6


def model_rank(name: str) -> tuple:
    """Newest first, aliases before their dated snapshots, then by name.

    Alphabetical order is what hid every model above 5.1: sorted that way,
    `gpt-5.2` sorts after `gpt-5.1-codex-mini`, and a list cut to a fixed
    length lands right in the middle of the interesting ones. So the menu is
    ordered by what the version actually means.
    """
    low = str(name or "").lower()
    found = _VERSION.match(low)
    if found:
        version = float(found.group(1))
        # The o-series numbers restart from 1, so they would otherwise sort
        # above gpt-5. They are older; keep them below the gpt line.
        if low.startswith("o"):
            version -= 100.0
    else:
        version = UNVERSIONED
    return (-version, 1 if _DATED.search(low) else 0, low)

PROVIDERS = {
    "openai": {"id": "openai", "label": "OpenAI", "choice": "OpenAI",
               "base_url": DEFAULT_BASE_URL, "default_model": DEFAULT_MODEL,
               "key_env": "PROTEINCAD_OPENAI_KEY",
               "keys": "platform.openai.com/api-keys",
               "note": "GPT over the Responses API, with a hosted web search. OpenAI "
                       "holds the conversation between turns. Billed to your OpenAI "
                       "API account."},
    "anthropic": {"id": "anthropic", "label": "Anthropic", "choice": "Claude (Anthropic)",
                  "base_url": ANTHROPIC_BASE_URL, "default_model": ANTHROPIC_DEFAULT_MODEL,
                  "key_env": "PROTEINCAD_ANTHROPIC_KEY",
                  "keys": "platform.claude.com/settings/keys",
                  "note": "Claude over the Messages API, with a hosted web search. "
                          "proteinCAD holds the conversation and prompt caching makes "
                          "resending it cheap. Billed to your Anthropic API credits."},
}


def provider_of(model: str) -> str:
    """Whose model this is, from its name.

    By name rather than by configuration because the name is what the person
    picks from a menu: choosing `claude-opus-5-5` is choosing Anthropic, and
    making them say so twice is a way to get it wrong once.
    """
    return "anthropic" if str(model or "").strip().lower().startswith("claude") else "openai"

# Transient by nature: a rate limit, a gateway, a provider hiccup. Anything else
# is an answer, even when the answer is "no".
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
RETRIES = 4


class LlmError(RuntimeError):
    """A reportable failure: no key, a rejected model, a refused request. The
    message is meant to be shown; `retryable` says whether trying the same
    thing later could work."""

    def __init__(self, message: str, status: int = 0, retryable: bool = False,
                 retry_after: float = 0.0):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after


class LlmThreadGone(LlmError):
    """The provider no longer has the conversation this turn was continuing.

    Raised rather than handled here because the fix lives where the record is:
    agent.py replays the transcript. Stored responses expire, and an agent that
    treated that as a failure would lose a campaign to a clock.
    """


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(f"PROTEINCAD_{name}")
    return default if value is None or value == "" else value


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(f"PROTEINCAD_{name}")
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def read_key(provider: str = "openai") -> str:
    """The API key for one provider, from the environment or from a file.

    A file is the better of the two for a key that outlives one shell: the
    process does not carry it in its environment where every child inherits it,
    and nothing has to be retyped after a reboot. Both are read fresh, so
    adding a key does not need the server restarted -- it needs the page
    reloaded, which is a different kind of patience.

    Per provider, because the whole point of having two is being able to switch
    between them without editing anything: both keys can be present at once and
    the one that gets used follows the model that was picked.
    """
    if provider == "anthropic":
        path = _env("ANTHROPIC_KEY_FILE")
        if path:
            try:
                return Path(path).expanduser().read_text().strip()
            except OSError as error:
                raise LlmError(f"cannot read the key file {path}: {error}") from error
        return (_env("ANTHROPIC_KEY")
                or os.environ.get("ANTHROPIC_API_KEY", "")).strip()

    path = _env("OPENAI_KEY_FILE") or _env("AGENT_KEY_FILE")
    if path:
        try:
            return Path(path).expanduser().read_text().strip()
        except OSError as error:
            raise LlmError(f"cannot read the key file {path}: {error}") from error
    return (_env("OPENAI_KEY") or _env("AGENT_KEY")
            or os.environ.get("OPENAI_API_KEY", "")).strip()


def default_model() -> str:
    """The model when nobody has named one: whichever provider has a key, and
    OpenAI's when both do or neither does."""
    def has(provider: str) -> bool:
        try:
            return bool(read_key(provider))
        except LlmError:
            return False            # reported where the key is actually used

    if has("anthropic") and not has("openai"):
        return ANTHROPIC_DEFAULT_MODEL
    return DEFAULT_MODEL


@dataclass
class Settings:
    """How to reach the model. Built from the environment; never from source."""

    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    effort: str = DEFAULT_EFFORT
    web_search: bool = True
    # Claude only, and off: see WEB_FETCH_MAX_TOKENS.
    web_fetch: bool = False
    store: bool = True
    timeout: int = 300
    # Required by the Messages API and meaningless to the Responses API, which
    # is why it is a setting rather than a constant: a campaign that writes long
    # plans wants room, and the thinking budget has to fit inside it.
    max_tokens: int = 32_000
    # Dropped capabilities, remembered per process: the endpoint told us once
    # that it does not do these, and asking again every turn would spend a
    # request to be told the same thing. Reported in `public()` so the panel can
    # say the model is working without web search rather than silently doing so.
    dropped: list = field(default_factory=list)

    @classmethod
    def from_env(cls, model: str = "") -> "Settings":
        effort = _env("AGENT_EFFORT", DEFAULT_EFFORT).strip().lower()
        name = (model or _env("AGENT_MODEL", "") or default_model()).strip()
        provider = provider_of(name)
        # A base URL said in the environment is meant, whichever provider is
        # being driven -- that is how a proxy or a compatible endpoint gets
        # used. Without one, each provider's own address.
        asked_url = _env("AGENT_BASE_URL", "").strip().rstrip("/")
        return cls(
            model=name,
            base_url=asked_url or PROVIDERS[provider]["base_url"],
            effort=effort if effort in ALL_EFFORTS else DEFAULT_EFFORT,
            web_search=_flag("AGENT_WEB_SEARCH", True),
            web_fetch=_flag("AGENT_WEB_FETCH", False),
            store=_flag("AGENT_STORE", True),
            timeout=int(_env("AGENT_TIMEOUT", "300")),
            max_tokens=int(_env("AGENT_MAX_TOKENS", "32000")),
        )

    @property
    def provider(self) -> str:
        return provider_of(self.model)

    def public(self) -> dict:
        """What the browser may know. The key is not in here and never is."""
        house = PROVIDERS[self.provider]["base_url"]
        return {
            "model": self.model,
            "provider": self.provider,
            "provider_label": PROVIDERS[self.provider]["label"],
            "effort": clamp_effort(self.effort, self.provider),
            "web_search": self.web_search and "web_search" not in self.dropped,
            "web_fetch": self.web_fetch and self.provider == "anthropic"
                         and "web_fetch" not in self.dropped,
            "stored_thread": self.store and self.provider == "openai",
            # The provider's own address is not worth saying; anything else is,
            # because then the model is somebody else's and that matters.
            "endpoint": "" if self.base_url == house else self.base_url,
            "dropped": list(self.dropped),
        }


class Model:
    """One configured model, and the turns taken with it."""

    # Whether the caller keeps the conversation and passes it back. OpenAI does
    # its own keeping.
    client_thread = False

    def __init__(self, settings: Settings | None = None, key: str = ""):
        self.settings = settings or Settings.from_env()
        self._key = key or read_key()

    # ------------------------------------------------------------- readiness

    @property
    def configured(self) -> bool:
        return bool(self._key)

    def refresh(self) -> "Model":
        """Re-read the key and the settings.

        Called when the agent is asked about itself and has no key: setting one
        up means writing a file or exporting a variable, and the natural next
        move is to reload the page rather than to restart the server. Dropped
        capabilities are kept -- those were learned from the endpoint, and it
        has not changed its mind because a key did.
        """
        dropped = list(self.settings.dropped)
        # The chosen model is carried through. Rebuilding from the environment
        # alone discarded it and fell back to the default -- and because this
        # runs whenever there is no key yet, picking a model before setting its
        # key quietly put you back on whichever model the default was. A model
        # pinned in the environment is still pinned: it is what `settings.model`
        # already holds, since `set_model` refuses to change it.
        #
        # The effort is carried for exactly the same reason, and was not: it
        # was read back out of the environment here, so choosing one and then
        # reloading the page put it back to the default. Same bug, one field
        # over, and invisible because the panel had no control to change the
        # effort with in the first place.
        effort = self.settings.effort
        self.settings = Settings.from_env(self.settings.model)
        self.settings.effort = effort
        self.settings.dropped = dropped
        self._key = read_key(self.settings.provider)
        return self

    def why_not(self) -> str:
        """Empty when ready; otherwise what to do about it."""
        if self._key:
            return ""
        return ("no API key is set. Put one in a file and point "
                "PROTEINCAD_OPENAI_KEY_FILE at it, or set PROTEINCAD_OPENAI_KEY, "
                "then reload this page. See docs/ai-agent.md.")

    def check(self) -> dict:
        """Ask the endpoint what it is and whether it has the configured model.

        Worth a request of its own: every other failure mode of a wrong model
        name happens after a campaign has started, where it reads as the agent
        being broken.
        """
        if not self.configured:
            return {"ok": False, "why": self.why_not()}
        try:
            listed = self._get("/models")
        except LlmError as error:
            return {"ok": False, "why": str(error), "status": error.status}

        every = {str(item.get("id", "")) for item in listed.get("data", []) if item.get("id")}
        # Not truncated, and not in alphabetical order. It used to be
        # `sorted(...)[:60]`, which on a key with 136 models cut the list off
        # at `gpt-5.2` -- so every model newer than that was invisible in the
        # panel, and the menu looked like proof the account only had old ones.
        names, others = sorted_models(every)
        wanted = self.settings.model
        if wanted and wanted not in every:
            close = [name for name in names if name.startswith(wanted.split("-")[0])]
            return {
                "ok": False,
                "why": f"this key cannot use {wanted!r}. " + (
                    f"Models it does have, that look related: {', '.join(close[:8])}."
                    if close else f"It has {len(every)} other models."),
                "models": names,
                "other_models": others,
            }
        return {"ok": True, "model": wanted, "models": names,
                "other_models": others}

    # ------------------------------------------------------------------ turn

    def respond(self, *, instructions: str, items: list, tools: list,
                previous_id: str = "", effort: str = "") -> dict:
        """One model turn.

        `effort` is a floor for this turn only: the higher of it and the
        setting is used, and the setting itself is not touched.

        `items` is what is new since the last turn when `previous_id` is given,
        and the whole transcript when it is not. Returns

            {"id", "text", "calls": [{"call_id", "name", "arguments"}],
             "searches": n, "usage": {...}, "stored": bool}

        `calls` empty and `text` set is the agent finishing its turn; `calls`
        non-empty is work to do and come back with.
        """
        if not self.configured:
            raise LlmError(self.why_not())

        body: dict = {
            "model": self.settings.model,
            "input": items,
            "instructions": instructions,
            "store": bool(self.settings.store),
        }
        if tools:
            body["tools"] = list(tools)
            if self.settings.web_search and "web_search" not in self.settings.dropped:
                body["tools"].append({"type": "web_search"})
            # Several tools can be useful at once -- fetch three structures,
            # read two jobs -- and the loop runs them in order, so let the model
            # ask for them together rather than spending a turn on each.
            body["parallel_tool_calls"] = True
        use = clamp_effort(at_least(self.settings.effort, effort), "openai")
        if use != "none" and "reasoning" not in self.settings.dropped:
            body["reasoning"] = {"effort": use}
        if previous_id and self.settings.store:
            body["previous_response_id"] = previous_id

        try:
            reply = self._post_with_degradation("/responses", body)
        except LlmError as error:
            # A 404 on a turn that named a previous response is that response
            # being gone, whatever words the provider chose for it. Decided
            # here, where it is known that one was sent, rather than by reading
            # the message -- which differs between providers and between
            # versions of the same one. A wrong base URL cannot be mistaken for
            # this, because the turn that had no previous id would have failed
            # first.
            if (error.status == 404 and body.get("previous_response_id")
                    and not isinstance(error, LlmThreadGone)):
                raise LlmThreadGone(str(error), 404) from error
            raise
        return self._read(reply)

    def _post_with_degradation(self, path: str, body: dict) -> dict:
        """Send, and drop a capability the endpoint says it does not have.

        An agent is not worth losing to a parameter. Models differ in whether
        they take `reasoning`, and `web_search` is not offered for all of them
        or on every provider -- so when the endpoint refuses one by name, it is
        removed and the turn is retried once. The removal is remembered and
        reported; it is not hidden.
        """
        for _ in range(8):
            try:
                return self._post(path, body)
            except LlmError as error:
                dropped = self._drop_unsupported(str(error), body)
                if not dropped:
                    raise
                self.settings.dropped.append(dropped)
        raise LlmError("the endpoint refused every form of this request")

    def _drop_unsupported(self, message: str, body: dict) -> str:
        """Which capability a 400 is complaining about, removed from `body`."""
        lowered = message.lower()
        if "web_search" in lowered and "tools" in body:
            kept = [tool for tool in body["tools"] if tool.get("type") != "web_search"]
            if len(kept) != len(body["tools"]):
                body["tools"] = kept
                return "web_search"
        if "reasoning" in lowered and "reasoning" in body:
            body.pop("reasoning")
            return "reasoning"
        if "parallel_tool_calls" in lowered and "parallel_tool_calls" in body:
            body.pop("parallel_tool_calls")
            return "parallel_tool_calls"
        if "store" in lowered and body.get("store"):
            # Zero-retention accounts. The transcript is on disk anyway, so this
            # costs upload and nothing else.
            body["store"] = False
            body.pop("previous_response_id", None)
            self.settings.store = False
            return "store"
        return ""

    def _read(self, reply: dict) -> dict:
        """Pull the parts the loop acts on out of a response."""
        text: list[str] = []
        calls: list[dict] = []
        searches = 0
        for item in reply.get("output") or []:
            kind = item.get("type")
            if kind == "function_call":
                calls.append({
                    "call_id": item.get("call_id") or item.get("id") or "",
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments") or "{}",
                })
            elif kind == "message":
                for part in item.get("content") or []:
                    if part.get("type") in ("output_text", "text") and part.get("text"):
                        text.append(part["text"])
            elif kind and kind.endswith("_search_call"):
                searches += 1

        # `output_text` is the convenience field; prefer the parts we walked and
        # fall back to it, because a provider that omits one or the other should
        # not cost us the answer.
        joined = "\n".join(text).strip() or str(reply.get("output_text") or "").strip()
        status = str(reply.get("status") or "")
        incomplete = reply.get("incomplete_details") or {}
        return {
            "id": str(reply.get("id") or ""),
            "text": joined,
            "calls": calls,
            "searches": searches,
            "usage": _usage(reply.get("usage") or {}),
            "stored": bool(self.settings.store),
            "status": status,
            # A turn that ran out of output tokens mid-thought is not a finished
            # turn, and the loop needs to know rather than treating a truncated
            # sentence as the agent's conclusion.
            "truncated": status == "incomplete" or bool(incomplete),
            "why_incomplete": str(incomplete.get("reason") or "") if incomplete else "",
        }

    # ----------------------------------------------------------------- http

    def _get(self, path: str) -> dict:
        return self._send(urllib.request.Request(
            f"{self.settings.base_url}{path}", headers=self._headers(), method="GET"))

    def _post(self, path: str, body: dict) -> dict:
        return self._send(urllib.request.Request(
            f"{self.settings.base_url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={**self._headers(), "Content-Type": "application/json"},
            method="POST"))

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._key}", "User-Agent": "proteinCAD"}

    def _receive(self, response) -> dict:
        return json.loads(response.read().decode("utf-8"))

    def _send(self, request: urllib.request.Request) -> dict:
        last: LlmError | None = None
        for attempt in range(RETRIES):
            try:
                with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                    return self._receive(response)
            except urllib.error.HTTPError as error:
                last = self._explain(error)
                if not last.retryable:
                    raise last from error
            except urllib.error.URLError as error:
                reason = getattr(error, "reason", error)
                last = LlmError(f"cannot reach {self.settings.base_url}: {reason}",
                                retryable=True)
            except json.JSONDecodeError as error:
                raise LlmError("the endpoint returned something that is not JSON") from error
            except LlmError as error:       # a stream that failed part way
                if not error.retryable:
                    raise
                last = error
            except (OSError, http.client.HTTPException) as error:
                # A timeout is not retried: the request may well have been
                # served, and asking again would pay for it twice.
                last = LlmError(f"lost the connection to {self.settings.base_url}: {error}",
                                retryable=not isinstance(error, TimeoutError))
                if not last.retryable:
                    raise last from error

            if attempt < RETRIES - 1:
                # Jittered, because a campaign that hits a rate limit will hit
                # it again in lockstep otherwise.
                pause = min(30.0, (2 ** attempt) + random.random())
                time.sleep(max(pause, min(60.0, last.retry_after)))
        raise last or LlmError("the request failed")

    def _explain(self, error: urllib.error.HTTPError) -> LlmError:
        """The provider's own message, which is usually the useful one."""
        detail = ""
        code = ""
        try:
            payload = json.loads(error.read().decode("utf-8"))
            problem = payload.get("error") or {}
            detail = str(problem.get("message") or "")
            code = str(problem.get("code") or problem.get("type") or "")
        except Exception:
            pass

        status = error.code
        retry = status in RETRY_STATUS
        try:
            after = float(error.headers.get("retry-after") or 0)
        except (AttributeError, TypeError, ValueError):
            after = 0.0
        if code == "billing_error" or "credit balance is too low" in detail.lower():
            return LlmError("Anthropic says this account has no API credit left. Add credit "
                            "or claim your plan's credits, then check Billing at "
                            "platform.claude.com/settings/billing. A claude.ai subscription "
                            "on its own does not pay for API calls.", status)
        if status == 401:
            return LlmError("the API key was rejected. Check it, and that it is for this "
                            f"endpoint.{' ' + detail if detail else ''}", status)
        if status == 404 and re.search(r"previous[ _]response", detail, re.IGNORECASE):
            return LlmThreadGone(detail or "that conversation has expired", status)
        if status == 404:
            return LlmError(detail or f"{self.settings.base_url} has no such endpoint; "
                            "check PROTEINCAD_AGENT_BASE_URL", status)
        if code == "insufficient_quota":
            return LlmError("this OpenAI account has no credit left for the API. Top it up at "
                            "platform.openai.com/settings/organization/billing.", status)
        if status == 429:
            return LlmError(f"rate limited by the endpoint{': ' + detail if detail else ''}",
                            status, retryable=True, retry_after=after)
        return LlmError(detail or f"the endpoint returned {status}", status, retryable=retry,
                        retry_after=after)


class AnthropicModel(Model):
    """The same agent, driven over Anthropic's Messages API.

    Everything above this file is untouched -- `agent.py` goes on building
    Responses-shaped items and reading one reply shape, and the translation
    both ways happens in here.

    THE THREAD
    ----------
    The Messages API keeps no conversation, so this does: the exact `messages`
    array, appended to and never edited, handed back as `reply["thread"]` for
    the caller to store and pass in with the next turn. It has to be exact. A
    thinking block is tied to everything before it, and a tool result rebuilt
    from the log's summary is a structure the model never saw. When the thread
    is missing, or the API will not take it, `LlmThreadGone` sends the caller
    back to the campaign log -- the same path as an expired OpenAI thread.

    WHAT A TURN ASKS FOR
    --------------------
      * adaptive thinking, with `output_config.effort` as the dial
      * progress updates between tool calls, as sentences a person can read
      * server-side fallbacks, so a safety classifier declining a turn about a
        protein hands it to another Claude model instead of ending the run
      * three cache breakpoints: tools, instructions, end of the conversation
      * a stream, because a long turn over a silent connection gets dropped

    Each is dropped, remembered and reported if the model or the endpoint says
    no, by the same path that handles `web_search` for the other provider.
    """

    client_thread = True

    def __init__(self, settings: Settings | None = None, key: str = ""):
        self.settings = settings or Settings.from_env()
        self._key = key or read_key("anthropic")

    def why_not(self) -> str:
        if self._key:
            return ""
        return ("no Anthropic API key is set. Put one in a file and point "
                "PROTEINCAD_ANTHROPIC_KEY_FILE at it, or set "
                "PROTEINCAD_ANTHROPIC_KEY, then reload this page. "
                "See docs/ai-agent.md.")

    def refresh(self) -> "AnthropicModel":
        dropped = list(self.settings.dropped)
        effort = self.settings.effort          # carried, like the model
        self.settings = Settings.from_env(self.settings.model)
        self.settings.effort = effort
        self.settings.dropped = dropped
        self._key = read_key("anthropic")
        return self

    def _headers(self) -> dict:
        return {"x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION,
                "User-Agent": "proteinCAD"}

    def check(self) -> dict:
        if not self.configured:
            return {"ok": False, "why": self.why_not()}
        try:
            # The default page is twenty models. Ask for all of them.
            listed = self._get("/models?limit=1000")
        except LlmError as error:
            return {"ok": False, "why": str(error), "status": error.status}
        # Newest first, as the API lists them. Claude names put the family
        # before the version, so there is nothing here to sort them by.
        every = [str(item.get("id", "")) for item in listed.get("data", []) if item.get("id")]
        names = [name for name in every if agent_capable(name)]
        others = [name for name in every if not agent_capable(name)]
        wanted = self.settings.model
        if wanted and wanted not in every:
            # An alias is not in the list and still resolves on its own.
            try:
                found = self._get("/models/" + urllib.parse.quote(wanted, safe=""))
            except LlmError as error:
                if error.status not in (400, 404):
                    return {"ok": False, "why": str(error), "status": error.status}
                found = {}
            if not found.get("id"):
                return {"ok": False,
                        "why": f"this key cannot use {wanted!r}. " + (
                            f"Models it does have: {', '.join(names[:8])}."
                            if names else f"It has {len(every)} other models."),
                        "models": names,
                        "other_models": others}
        return {"ok": True, "model": wanted, "models": names,
                "other_models": others}

    # ------------------------------------------------------------------ turn

    def respond(self, *, instructions: str, items: list, tools: list,
                previous_id: str = "", effort: str = "",
                thread: dict | None = None) -> dict:
        """One model turn, in the shape `Model.respond` returns.

        Two keys more: `thread`, to be stored and passed back with the next
        turn (None when this one cannot be continued), and `updates` and
        `notices`, sentences for the person watching.
        """
        if not self.configured:
            raise LlmError(self.why_not())

        messages = self._conversation(items, previous_id, thread)
        body = self._request(instructions, messages, tools, effort)
        replies: list[dict] = []
        while True:
            try:
                reply = self._post_with_degradation("/messages", body)
            except LlmError as error:
                if previous_id and error.status == 400 and _THREAD_REFUSED.search(str(error)):
                    raise LlmThreadGone(str(error), 400) from error
                raise
            replies.append(reply)
            turn = _assistant_turn(reply)
            if turn:
                messages = messages + [turn]
            if reply.get("stop_reason") != "pause_turn" or len(replies) > MAX_CONTINUATIONS:
                break
            # A long server-side search pauses the turn. Handing the paused
            # content straight back is how it resumes.
            body["messages"] = messages
        asked_updates = (body.get("thinking") or {}).get("display") == "updates"
        return self._read_turn(replies, messages, asked_updates)

    def _conversation(self, items: list, previous_id: str, thread: dict | None) -> list:
        new = to_messages(items)
        if not previous_id:
            return new
        if not thread or thread.get("id") != previous_id or not thread.get("messages"):
            raise LlmThreadGone("that conversation is no longer held here", 404)
        before = list(thread["messages"])
        # A turn that stopped with a search still running may be answered with
        # tool results and nothing else.
        if _search_pending(before[-1]) and any(
                block.get("type") != "tool_result"
                for turn in new for block in turn["content"]):
            raise LlmThreadGone("a search was still running in that conversation", 400)
        return before + new

    def _request(self, instructions: str, messages: list, tools: list,
                 effort: str) -> dict:
        name = self.settings.model
        dropped = self.settings.dropped
        # An hour for the instructions and the tools: they are most of a turn,
        # and a GPU job or an approval easily outlasts the five-minute default.
        lasting = {"type": "ephemeral", "ttl": "1h"}
        caching = "prompt_caching" not in dropped

        body: dict = {
            "model": name,
            "max_tokens": max(1024, int(self.settings.max_tokens)),
            "system": [{"type": "text", "text": instructions}],
            "messages": messages,
            "stream": True,
        }
        if caching:
            body["system"][0]["cache_control"] = dict(lasting)
            # Moves itself to the end of the conversation, so each turn reads
            # everything before it from the cache.
            body["cache_control"] = {"type": "ephemeral"}
        if tools:
            converted = [to_anthropic_tool(tool) for tool in tools]
            converted = [tool for tool in converted if tool]
            if converted:
                if caching:
                    converted[-1] = {**converted[-1], "cache_control": dict(lasting)}
                body["tools"] = converted
            if self.settings.web_search and "web_search" not in dropped:
                body.setdefault("tools", []).append(
                    {"type": WEB_SEARCH_BASIC if "web_search_dynamic" in dropped
                     else WEB_SEARCH, "name": "web_search"})
            # Reading a page the search found, or one the person named. It can only
            # fetch an address already in the conversation, and it is opt-in
            # (PROTEINCAD_AGENT_WEB_FETCH=1) because a page costs its length in
            # input tokens on this turn and every one after.
            if self.settings.web_fetch and "web_fetch" not in dropped:
                body.setdefault("tools", []).append(
                    {"type": WEB_FETCH, "name": "web_fetch",
                     "max_uses": WEB_FETCH_MAX_USES,
                     "max_content_tokens": WEB_FETCH_MAX_TOKENS})

        if "thinking" not in dropped:
            body["thinking"] = {"type": "adaptive"}
            if name.startswith(_UPDATE_MODELS) and "progress_updates" not in dropped:
                body["thinking"]["display"] = "updates"
        if "effort" not in dropped:
            use = clamp_effort(at_least(self.settings.effort, effort), "anthropic")
            if use in ("xhigh", "max"):
                if "effort_above_high" in dropped:
                    use = "high"
                else:
                    # Room to think in, or the deeper settings only truncate.
                    body["max_tokens"] = max(body["max_tokens"], 64_000)
            body["output_config"] = {"effort": use}
        if name.startswith(_FALLBACK_MODELS) and "fallbacks" not in dropped:
            body["fallbacks"] = "default"
        return body

    def _post(self, path: str, body: dict) -> dict:
        headers = {**self._headers(), "Content-Type": "application/json"}
        betas = []
        if "fallbacks" in body:
            betas.append(FALLBACK_BETA)
        if (body.get("thinking") or {}).get("display") == "updates":
            betas.append(UPDATES_BETA)
        if betas:
            headers["anthropic-beta"] = ",".join(betas)
        return self._send(urllib.request.Request(
            f"{self.settings.base_url}{path}", data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST"))

    def _receive(self, response) -> dict:
        if "text/event-stream" in str(response.headers.get("Content-Type") or ""):
            return _read_stream(response)
        return super()._receive(response)

    def _drop_unsupported(self, message: str, body: dict) -> str:
        lowered = message.lower()
        if _THREAD_REFUSED.search(lowered):
            return ""          # about the history, not about a capability
        thinking = body.get("thinking") or {}
        if "fallback" in lowered and "fallbacks" in body:
            body.pop("fallbacks")
            return "fallbacks"
        if "display" in lowered and "display" in thinking:
            thinking.pop("display")
            return "progress_updates"
        if "effort" in lowered and "output_config" in body and "thinking.type" not in lowered:
            if body["output_config"].get("effort") in ("xhigh", "max"):
                body["output_config"] = {"effort": "high"}
                return "effort_above_high"
            body.pop("output_config")
            return "effort"
        if ("thinking" in lowered or "adaptive" in lowered) and "thinking" in body:
            body.pop("thinking")
            return "thinking"
        if "web_fetch" in lowered and "tools" in body:
            kept = [tool for tool in body["tools"]
                    if not str(tool.get("type", "")).startswith("web_fetch")]
            if len(kept) != len(body["tools"]):
                body["tools"] = kept
                return "web_fetch"
        if "web_search" in lowered and "tools" in body:
            for tool in body["tools"]:
                if tool.get("type") == WEB_SEARCH:      # the older type before none
                    tool["type"] = WEB_SEARCH_BASIC
                    return "web_search_dynamic"
            kept = [tool for tool in body["tools"]
                    if not str(tool.get("type", "")).startswith("web_search")]
            if len(kept) != len(body["tools"]):
                body["tools"] = kept
                return "web_search"
        if "cache_control" in lowered and (
                "cache_control" in body or "cache_control" in body["system"][0]):
            body.pop("cache_control", None)
            body["system"] = [{"type": "text", "text": body["system"][0]["text"]}]
            for tool in body.get("tools") or []:
                tool.pop("cache_control", None)
            return "prompt_caching"
        return ""

    def _read_turn(self, replies: list, messages: list, asked_updates: bool) -> dict:
        """One turn -- however many replies it took -- as the loop reads it."""
        final = replies[-1]
        stop = str(final.get("stop_reason") or "")
        if stop == "refusal":
            raise LlmError(_refusal(final))

        text: list[str] = []
        calls: list[dict] = []
        updates: list[str] = []
        notices: list[str] = []
        searches = 0
        usage: dict = {}
        for reply in replies:
            content = reply.get("content") or []
            served = _served_from(content)
            broken = reply.get("_broken") or {}
            previous = ""
            for index, block in enumerate(content):
                kind = block.get("type")
                if kind == "text" and block.get("text"):
                    # A cited answer arrives as many adjoining blocks which are
                    # one paragraph, not one line each.
                    if previous == "text" and text:
                        text[-1] += block["text"]
                    else:
                        text.append(block["text"])
                elif kind == "thinking" and asked_updates and block.get("thinking"):
                    updates.append(str(block["thinking"]).strip())
                elif kind == "tool_use" and index >= served:
                    call_id = str(block.get("id") or "")
                    calls.append({
                        "call_id": call_id,
                        "name": str(block.get("name") or ""),
                        # The loop wants the arguments as a JSON string, because
                        # that is what the other provider hands it.
                        "arguments": broken.get(call_id)
                                     or json.dumps(block.get("input") or {}),
                    })
                elif kind == "server_tool_use" and block.get("name") in ("web_search",
                                                                          "web_fetch"):
                    searches += 1
                elif kind == "fallback":
                    notices.append(
                        f"{(block.get('from') or {}).get('model') or 'the model'} declined "
                        f"this turn; {(block.get('to') or {}).get('model') or 'another model'} "
                        "answered it instead")
                previous = kind
            for key, value in _anthropic_usage(reply.get("usage") or {}).items():
                usage[key] = usage.get(key, 0) + value

        truncated = stop in _CUT_SHORT
        if truncated:
            calls = []          # a call cut off half way is not a call
        identity = str(final.get("id") or "")
        keep = (bool(self.settings.store) and not truncated and bool(identity)
                and messages[-1]["role"] == "assistant"
                # Past this, starting again from the log's summaries is worth
                # more than the detail: every turn re-reads all of it.
                and _anthropic_usage(final.get("usage") or {})["input"] < THREAD_TOKENS)
        return {
            "id": identity,
            "text": "\n".join(text).strip(),
            "calls": calls,
            "searches": searches,
            "usage": usage,
            "stored": keep,
            "thread": {"id": identity, "messages": messages} if keep else None,
            "updates": updates,
            "notices": notices,
            "status": stop,
            "truncated": truncated,
            "why_incomplete": _CUT_SHORT.get(stop, ""),
        }


def _served_from(content: list) -> int:
    """Where the model that finished the turn began: after the last fallback."""
    for index in range(len(content) - 1, -1, -1):
        if content[index].get("type") == "fallback":
            return index + 1
    return 0


def _assistant_turn(reply: dict) -> dict | None:
    """A reply as the next request has to show it: every block, unchanged.

    Except what the API itself will not take back: an empty text block, and the
    thinking and half-made calls of a model that was replaced part way through.
    """
    content = reply.get("content") or []
    served = _served_from(content)
    kept = [block for index, block in enumerate(content)
            if not (block.get("type") == "text" and not block.get("text"))
            and not (index < served
                     and block.get("type") in ("thinking", "redacted_thinking", "tool_use"))]
    return {"role": "assistant", "content": kept} if kept else None


def _search_pending(turn: dict) -> bool:
    content = turn.get("content") or []
    answered = {block.get("tool_use_id") for block in content}
    return any(block.get("type") == "server_tool_use" and block.get("id") not in answered
               for block in content)


def _refusal(reply: dict) -> str:
    details = reply.get("stop_details") or {}
    category = str(details.get("category") or "")
    why = str(details.get("explanation") or "").strip()
    return " ".join(part for part in (
        "Claude declined this request"
        + (f" ({category} safety check)." if category else "."),
        why,
        "Reword it, or pick another model under Provider, and continue.") if part)


def _read_stream(response) -> dict:
    """A streamed reply, put back together as the one object it describes."""
    message: dict = {}
    blocks: dict = {}
    pieces: dict = {}
    broken: dict = {}
    data: list[str] = []
    finished = False
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
            continue
        if line or not data:
            continue                    # an `event:` name, or a blank between
        event = json.loads("\n".join(data))
        data = []
        kind = event.get("type")
        if kind == "message_start":
            message = dict(event.get("message") or {})
        elif kind == "content_block_start":
            blocks[event.get("index")] = dict(event.get("content_block") or {})
        elif kind == "content_block_delta":
            block = blocks.get(event.get("index"))
            delta = event.get("delta") or {}
            part = delta.get("type")
            if block is None:
                continue
            if part == "text_delta":
                block["text"] = (block.get("text") or "") + str(delta.get("text") or "")
            elif part == "thinking_delta":
                block["thinking"] = ((block.get("thinking") or "")
                                     + str(delta.get("thinking") or ""))
            elif part == "signature_delta":
                block["signature"] = ((block.get("signature") or "")
                                      + str(delta.get("signature") or ""))
            elif part == "input_json_delta":
                pieces.setdefault(event.get("index"), []).append(
                    str(delta.get("partial_json") or ""))
            elif part == "citations_delta":
                block["citations"] = [*(block.get("citations") or []), delta.get("citation")]
        elif kind == "content_block_stop":
            index = event.get("index")
            written = "".join(pieces.pop(index, []))
            if written.strip():
                try:
                    blocks[index]["input"] = json.loads(written)
                except json.JSONDecodeError:
                    # Kept as written, so the model is told its call did not
                    # parse rather than having it run with nothing.
                    broken[str(blocks[index].get("id") or "")] = written
        elif kind == "message_delta":
            message.update(event.get("delta") or {})
            usage = {key: value for key, value in (event.get("usage") or {}).items()
                     if value is not None}
            message["usage"] = {**(message.get("usage") or {}), **usage}
        elif kind == "message_stop":
            finished = True
            break
        elif kind == "error":
            problem = event.get("error") or {}
            raise LlmError(str(problem.get("message") or "the stream reported an error"),
                           retryable=str(problem.get("type") or "") in (
                               "overloaded_error", "api_error", "rate_limit_error"))
    if not finished:
        raise LlmError("the reply was cut off before it finished", retryable=True)
    message["content"] = [blocks[index] for index in sorted(blocks)]
    message["_broken"] = broken
    return message


def to_anthropic_tool(tool: dict) -> dict:
    """One function tool, in Messages form. Hosted tools are not ours to send."""
    if str(tool.get("type") or "function") != "function":
        return {}
    return {
        "name": str(tool.get("name") or ""),
        "description": str(tool.get("description") or ""),
        "input_schema": tool.get("parameters") or {"type": "object", "properties": {}},
    }


def to_messages(items: list) -> list:
    """Responses items as Messages turns.

    Three things the Messages API insists on that the Responses API does not,
    and getting any of them wrong is a 400 rather than a worse answer:

      * tool results are a *user* turn, not a role of their own
      * consecutive blocks of one role are one turn, so a text answer and the
        tool calls that followed it merge, and a batch of results merges
      * the conversation starts with the user

    So this is a fold rather than a map.
    """
    out: list = []

    def put(role: str, block: dict) -> None:
        if out and out[-1]["role"] == role:
            out[-1]["content"].append(block)
        else:
            out.append({"role": role, "content": [block]})

    for item in items or []:
        kind = item.get("type")
        if kind == "message":
            role = "assistant" if item.get("role") == "assistant" else "user"
            for part in item.get("content") or []:
                if part.get("text"):
                    put(role, {"type": "text", "text": part["text"]})
        elif kind == "function_call":
            try:
                arguments = json.loads(item.get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            put("assistant", {"type": "tool_use", "id": item.get("call_id") or "",
                              "name": item.get("name") or "", "input": arguments})
        elif kind == "function_call_output":
            put("user", {"type": "tool_result",
                         "tool_use_id": item.get("call_id") or "",
                         "content": str(item.get("output") or "")})

    # An assistant turn cannot be first and an empty turn cannot be sent at
    # all. Both happen to a replayed log -- a campaign whose first event is a
    # handover note, say -- and both are a 400 rather than a bad answer.
    out = [turn for turn in out if turn["content"]]
    while out and out[0]["role"] == "assistant":
        out.pop(0)
    # Results lead their turn, or the request is refused -- and a person who
    # said something while a tool was running put their words first.
    for turn in out:
        if turn["role"] == "user":
            turn["content"].sort(key=lambda block: block.get("type") != "tool_result")
    return out


def _anthropic_usage(usage: dict) -> dict:
    """Token counts, under the names everything else here uses."""
    read = int(usage.get("cache_read_input_tokens") or 0)
    written = int(usage.get("cache_creation_input_tokens") or 0)
    sent = int(usage.get("input_tokens") or 0) + read + written
    out = int(usage.get("output_tokens") or 0)
    thought = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
    return {"input": sent, "output": out, "total": sent + out, "cached": read,
            "reasoning": int(thought or 0)}


def build_model(settings: Settings | None = None) -> Model:
    """The provider the chosen model belongs to.

    One door, so nothing above has to know there are two providers: the model
    name decides, and both classes answer to the same handful of methods.
    """
    settings = settings or Settings.from_env()
    if settings.provider == "anthropic":
        return AnthropicModel(settings)
    return Model(settings)


def _usage(usage: dict) -> dict:
    """Token counts, under the names everything else here uses."""
    return {
        "input": int(usage.get("input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
        "total": int(usage.get("total_tokens") or 0),
        "cached": int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0),
        "reasoning": int((usage.get("output_tokens_details") or {}).get("reasoning_tokens") or 0),
    }


# ------------------------------------------------------------------ transcript


def user_message(text: str) -> dict:
    return {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": str(text)}]}


def assistant_message(text: str) -> dict:
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": str(text)}]}


def function_call(call_id: str, name: str, arguments: str) -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name,
            "arguments": arguments}


def function_output(call_id: str, output: str) -> dict:
    return {"type": "function_call_output", "call_id": call_id, "output": str(output)}
