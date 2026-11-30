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
    PROTEINCAD_AGENT_MODEL      model id                  (gpt-5.1)
    PROTEINCAD_AGENT_BASE_URL   API root   (each provider's own)
    PROTEINCAD_AGENT_EFFORT     reasoning effort: minimal | low | medium |
                                high | none                  (medium)
    PROTEINCAD_AGENT_WEB_SEARCH let the model search the web    (on)
    PROTEINCAD_AGENT_STORE      use the provider's thread       (on)
    PROTEINCAD_AGENT_TIMEOUT    seconds per request             (300)
    PROTEINCAD_AGENT_MAX_TOKENS reply cap, Messages API only  (32000)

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

Both keys may be set at once; the one that gets used follows the name. What
differs between the two is handled in `AnthropicModel`, not papered over: the
Messages API has no server-side thread, so `stored` comes back False and
`agent.py` replays the campaign log -- the path it already had for anyone with
storage turned off.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-5.1"
DEFAULT_EFFORT = "medium"
EFFORTS = ("none", "minimal", "low", "medium", "high")

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"

# A fallback menu for before the endpoint has been asked anything. Deliberately
# short and deliberately not authoritative: new models appear constantly, and a
# list written here is out of date the week after. `check()` asks the key what
# it really has and that answer replaces this entirely -- which is the only way
# a model released after this file was written can ever be offered.
SUGGESTED = {
    "openai": ("gpt-5.1", "gpt-5", "gpt-4.1"),
    "anthropic": ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1",
                  "claude-haiku-4-5-20251001"),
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
    "openai": {"id": "openai", "label": "OpenAI", "base_url": DEFAULT_BASE_URL,
               "key_env": "PROTEINCAD_OPENAI_KEY",
               "note": "Speaks the Responses API, which brings a hosted web search and a "
                       "server-side thread -- so a long campaign does not re-upload its "
                       "own history every turn."},
    "anthropic": {"id": "anthropic", "label": "Anthropic", "base_url": ANTHROPIC_BASE_URL,
                  "key_env": "PROTEINCAD_ANTHROPIC_KEY",
                  "note": "Speaks the Messages API. No server-side thread, so every turn "
                          "sends the transcript -- which the campaign log makes cheap to "
                          "do and prompt caching makes cheap to pay for."},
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

    def __init__(self, message: str, status: int = 0, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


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


@dataclass
class Settings:
    """How to reach the model. Built from the environment; never from source."""

    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    effort: str = DEFAULT_EFFORT
    web_search: bool = True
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
        name = (model or _env("AGENT_MODEL", DEFAULT_MODEL)).strip()
        provider = provider_of(name)
        # A base URL said in the environment is meant, whichever provider is
        # being driven -- that is how a proxy or a compatible endpoint gets
        # used. Without one, each provider's own address.
        asked_url = _env("AGENT_BASE_URL", "").strip().rstrip("/")
        return cls(
            model=name,
            base_url=asked_url or PROVIDERS[provider]["base_url"],
            effort=effort if effort in EFFORTS else DEFAULT_EFFORT,
            web_search=_flag("AGENT_WEB_SEARCH", True),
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
            "effort": self.effort,
            "web_search": self.web_search and "web_search" not in self.dropped,
            "stored_thread": self.store and self.provider == "openai",
            # The provider's own address is not worth saying; anything else is,
            # because then the model is somebody else's and that matters.
            "endpoint": "" if self.base_url == house else self.base_url,
            "dropped": list(self.dropped),
        }


class Model:
    """One configured model, and the turns taken with it."""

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
                previous_id: str = "") -> dict:
        """One model turn.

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
        if self.settings.effort != "none" and "reasoning" not in self.settings.dropped:
            body["reasoning"] = {"effort": self.settings.effort}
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
        for _ in range(3):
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

    def _send(self, request: urllib.request.Request) -> dict:
        last: LlmError | None = None
        for attempt in range(RETRIES):
            try:
                with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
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

            if attempt < RETRIES - 1:
                # Jittered, because a campaign that hits a rate limit will hit
                # it again in lockstep otherwise.
                time.sleep(min(30.0, (2 ** attempt) + random.random()))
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
                            status, retryable=True)
        return LlmError(detail or f"the endpoint returned {status}", status, retryable=retry)


class AnthropicModel(Model):
    """The same agent, driven over Anthropic's Messages API.

    Here because one model is not enough: a protocol choice or a mechanism to
    reason about is a different kind of work from assembling a spec, and being
    able to put a stronger model on the hard half is worth more than any
    prompt. Everything above this file is untouched -- `agent.py` goes on
    building Responses-shaped items and reading one reply shape, and the
    translation both ways happens in here.

    Two real differences, both already handled upstream rather than papered
    over here:

      * No server-side thread. `stored` comes back False, so `agent.py` replays
        the campaign log every turn -- which it calls the normal path for
        anyone with storage off, and which is why that path exists. Prompt
        caching is what makes it affordable, so the system prompt and the tool
        table are marked as cache breakpoints and the hits are reported as
        `cached` tokens like any other provider's.
      * Extended thinking has rules about being handed back its own thinking
        blocks alongside tool calls, and the log does not keep them. Rather
        than guess which turns are safe, it is sent and -- if the endpoint
        objects by name -- dropped by the degradation path that already exists
        for `web_search` and `reasoning`, remembered, and reported.
    """

    # Enough to think with, bounded so a runaway turn is not a runaway bill.
    # `none` turns extended thinking off rather than asking for zero of it.
    THINKING = {"minimal": 1024, "low": 4096, "medium": 8192, "high": 16384}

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
            listed = self._get("/models")
        except LlmError as error:
            return {"ok": False, "why": str(error), "status": error.status}
        every = {str(item.get("id", "")) for item in listed.get("data", []) if item.get("id")}
        names, others = sorted_models(every)
        wanted = self.settings.model
        if wanted and wanted not in every:
            close = [name for name in names if name.startswith("claude")]
            return {"ok": False,
                    "why": f"this key cannot use {wanted!r}. " + (
                        f"Models it does have: {', '.join(close[:8])}."
                        if close else f"It has {len(every)} other models."),
                    "models": names,
                    "other_models": others}
        return {"ok": True, "model": wanted, "models": names,
                "other_models": others}

    # ------------------------------------------------------------------ turn

    def respond(self, *, instructions: str, items: list, tools: list,
                previous_id: str = "") -> dict:
        if not self.configured:
            raise LlmError(self.why_not())

        body: dict = {
            "model": self.settings.model,
            "max_tokens": max(1024, int(self.settings.max_tokens)),
            # A cache breakpoint on the instructions: they are the same every
            # turn of every campaign, and they are not short.
            "system": [{"type": "text", "text": instructions,
                        "cache_control": {"type": "ephemeral"}}],
            "messages": to_messages(items),
        }
        if tools:
            converted = [to_anthropic_tool(tool) for tool in tools]
            converted = [tool for tool in converted if tool]
            if converted:
                # The second breakpoint, after the tool table -- so the cached
                # prefix is instructions plus tools, which is most of what is
                # resent each turn.
                converted[-1] = {**converted[-1],
                                 "cache_control": {"type": "ephemeral"}}
                body["tools"] = converted
            if self.settings.web_search and "web_search" not in self.settings.dropped:
                body.setdefault("tools", []).append(
                    {"type": "web_search_20250305", "name": "web_search"})

        budget = self.THINKING.get(self.settings.effort, 0)
        if budget and "thinking" not in self.settings.dropped:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # The reply has to have room for the thinking and an answer after
            # it, or the turn comes back truncated mid-thought.
            body["max_tokens"] = max(body["max_tokens"], budget + 8192)

        reply = self._post_with_degradation("/messages", body)
        return self._read_message(reply)

    def _drop_unsupported(self, message: str, body: dict) -> str:
        lowered = message.lower()
        if "thinking" in lowered and "thinking" in body:
            body.pop("thinking")
            return "thinking"
        if "web_search" in lowered and "tools" in body:
            kept = [tool for tool in body["tools"]
                    if not str(tool.get("type", "")).startswith("web_search")]
            if len(kept) != len(body["tools"]):
                body["tools"] = kept
                return "web_search"
        if "cache_control" in lowered:
            body["system"] = [{"type": "text",
                               "text": body["system"][0]["text"]}]
            for tool in body.get("tools") or []:
                tool.pop("cache_control", None)
            return "prompt_caching"
        return ""

    def _read_message(self, reply: dict) -> dict:
        """One Messages reply, in the shape the loop already reads."""
        text: list[str] = []
        calls: list[dict] = []
        searches = 0
        for block in reply.get("content") or []:
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                text.append(block["text"])
            elif kind == "tool_use":
                calls.append({
                    "call_id": str(block.get("id") or ""),
                    "name": str(block.get("name") or ""),
                    # The loop wants the arguments as a JSON string, because
                    # that is what the other provider hands it.
                    "arguments": json.dumps(block.get("input") or {}),
                })
            elif kind == "server_tool_use" and block.get("name") == "web_search":
                searches += 1

        stop = str(reply.get("stop_reason") or "")
        return {
            "id": str(reply.get("id") or ""),
            "text": "\n".join(text).strip(),
            "calls": calls,
            "searches": searches,
            "usage": _anthropic_usage(reply.get("usage") or {}),
            # No stored thread to continue, so the log is replayed each turn.
            "stored": False,
            "status": stop,
            "truncated": stop == "max_tokens",
            "why_incomplete": ("the reply hit max_tokens" if stop == "max_tokens" else ""),
        }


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
    return out


def _anthropic_usage(usage: dict) -> dict:
    """Token counts, under the names everything else here uses."""
    read = int(usage.get("cache_read_input_tokens") or 0)
    written = int(usage.get("cache_creation_input_tokens") or 0)
    sent = int(usage.get("input_tokens") or 0) + read + written
    out = int(usage.get("output_tokens") or 0)
    return {"input": sent, "output": out, "total": sent + out, "cached": read,
            "reasoning": 0}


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
