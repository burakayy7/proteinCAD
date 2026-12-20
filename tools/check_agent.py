#!/usr/bin/env python3
"""Checks for the design agent: the loop, the gates, and the record.

    python3 tools/check_agent.py

No API key and no network. The provider is a scripted stand-in on loopback --
one canned reply per turn -- which is the only honest way to test a loop whose
real version costs money per turn and answers differently every time.

What is actually being checked, in the order it matters:

    the gate      a tool that costs money does not run until somebody says yes,
                  and a dry run on `mock` does not ask
    the record    a campaign survives the process that started it: the event
                  log replays into valid model input, with an answer for every
                  call the model made
    the budget    a hard stop, not a hint
    the boundary  the model names its own files, so nothing it can name escapes
                  its own directory

Run it after touching proteincad/agent.py, agent_tools.py, llm.py or
tools/agent_core.mjs. It is fast; there is no excuse not to.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import types
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# What this machine happens to have installed is not what is being tested: a
# laptop with RPXDock on it offers a runner that one without it does not.
os.environ["PROTEINCAD_RPXDOCK_PYTHON"] = "/nowhere/rpxdock/python"
# The same for LigandMPNN, whose `ligandmpnn` runner appears wherever RFdiffusion3
# and four checkpoints are installed.
os.environ["PROTEINCAD_LIGANDMPNN_PYTHON"] = "/nowhere/ligandmpnn/python"

passed = 0
failed = 0


def check(label: str, condition, detail: str = "") -> bool:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {label}" + (f"  ({detail})" if detail else ""))
        return True
    failed += 1
    print(f"  FAIL {label}" + (f"  ({detail})" if detail else ""))
    return False


def section(title: str) -> None:
    print(f"\n{title}")


def _raises(call):
    """The exception a call raised, or None. Checking the type beats asserting
    that something went wrong, which a typo also satisfies."""
    try:
        call()
    except Exception as error:
        return error
    return None


# --------------------------------------------------------------- the stand-in


class FakeProvider:
    """An OpenAI-shaped endpoint that says what the test tells it to.

    `script` is a list of turns. Each is either {"text": "..."} or
    {"calls": [{"name": ..., "arguments": {...}}]}, and they are handed out in
    order. Everything the real API is asked for that matters to the loop --
    the response id, `previous_response_id`, usage, `output_text` -- is
    answered in the real shape, because the loop reads all of it.
    """

    def __init__(self, script: list[dict], models: list[str] | None = None):
        self.script = list(script)
        self.models = models if models is not None else ["gpt-5.1", "gpt-4.1"]
        self.requests: list[dict] = []
        self.turn = 0
        self.fail_next_thread = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.provider = self
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def next_reply(self, body: dict) -> tuple[int, dict]:
        self.requests.append(body)
        if self.fail_next_thread and body.get("previous_response_id"):
            self.fail_next_thread = False
            return 404, {"error": {"message": "Previous response with id "
                                              f"{body['previous_response_id']} not found",
                                   "type": "invalid_request_error"}}
        if self.turn >= len(self.script):
            turn = {"text": "(the script ran out)"}
        else:
            turn = self.script[self.turn]
        self.turn += 1

        output = []
        if turn.get("calls"):
            for index, call in enumerate(turn["calls"]):
                output.append({
                    "type": "function_call",
                    "id": f"fc_{self.turn}_{index}",
                    "call_id": call.get("call_id") or f"call_{self.turn}_{index}",
                    "name": call["name"],
                    "arguments": json.dumps(call.get("arguments", {})),
                })
        if turn.get("text"):
            output.append({"type": "message", "role": "assistant",
                           "content": [{"type": "output_text", "text": turn["text"]}]})
        return 200, {
            "id": f"resp_{self.turn}",
            "object": "response",
            "status": turn.get("status", "completed"),
            "incomplete_details": turn.get("incomplete_details"),
            "output": output,
            "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                      "input_tokens_details": {"cached_tokens": 10},
                      "output_tokens_details": {"reasoning_tokens": 5}},
        }

    def _handler(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                provider = self.server.provider
                if self.path.endswith("/models"):
                    return self._json(200, {"data": [{"id": name} for name in provider.models]})
                return self._json(404, {"error": {"message": "no"}})

            def do_POST(self):
                provider = self.server.provider
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if not self.headers.get("Authorization", "").startswith("Bearer "):
                    return self._json(401, {"error": {"message": "no key"}})
                if self.path.endswith("/responses"):
                    status, payload = provider.next_reply(body)
                    return self._json(status, payload)
                return self._json(404, {"error": {"message": "no"}})

        return Handler


# ------------------------------------------------------------------- fixtures


class Harness:
    """A server Context on a temporary data directory, pointed at a stand-in."""

    def __init__(self, script: list[dict], **env):
        from proteincad.config import from_env
        from proteincad.server import Context

        self.provider = FakeProvider(script)
        self.dir = Path(tempfile.mkdtemp(prefix="proteincad-agent-"))
        (self.dir / "samples").mkdir(parents=True, exist_ok=True)
        # A structure to work on that needs no network.
        shutil.copy(ROOT / "tools" / "fixtures" / "1ubq.pdb",
                    self.dir / "samples" / "1ubq.pdb")

        self.env = {
            "PROTEINCAD_OPENAI_KEY": "sk-test-not-a-real-key",
            "PROTEINCAD_AGENT_BASE_URL": self.provider.base_url,
            "PROTEINCAD_AGENT_MODEL": "gpt-5.1",
            "PROTEINCAD_AGENT_TIMEOUT": "20",
            "PROTEINCAD_DATA_DIR": str(self.dir),
            **env,
        }
        self.saved = {key: os.environ.get(key) for key in self.env}
        os.environ.update(self.env)
        # Built after the environment is in place: the Context builds an
        # AgentStore, which builds a Model, which reads the key and the base
        # URL from exactly these variables.
        self.context = Context(from_env(data_dir=self.dir))

    @property
    def agents(self):
        return self.context.agents

    def wait(self, campaign, *, until=None, seconds: float = 20.0):
        """Wait for the campaign's worker thread to settle."""
        from proteincad import agent as agent_module
        deadline = time.time() + seconds
        while time.time() < deadline:
            status = campaign.state.get("status")
            if until is not None:
                if until(campaign):
                    return True
            elif status not in agent_module.LIVE:
                thread = self.agents.threads.get(campaign.state["id"])
                if thread is None or not thread.is_alive():
                    return True
            time.sleep(0.05)
        return False

    def close(self):
        self.provider.stop()
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.dir, ignore_errors=True)


# ----------------------------------------------------------------------- tests


def test_transport():
    section("the transport")
    from proteincad import llm

    harness = Harness([{"text": "hello"}])
    try:
        settings = llm.Settings.from_env()
        check("settings come from the environment",
              settings.base_url == harness.provider.base_url and settings.model == "gpt-5.1")
        check("the key is never in what the browser is told",
              "sk-test" not in json.dumps(settings.public()),
              json.dumps(settings.public())[:90])

        model = llm.Model()
        check("a configured model knows it is configured", model.configured)
        check("check() finds the model on the endpoint", model.check().get("ok") is True)

        model.settings.model = "a-model-nobody-has"
        verdict = model.check()
        check("check() refuses a model the key cannot use",
              verdict.get("ok") is False and "cannot use" in verdict.get("why", ""),
              verdict.get("why", "")[:70])

        reply = llm.Model().respond(instructions="be brief", items=[llm.user_message("hi")],
                                    tools=[])
        check("a turn comes back parsed", reply["text"] == "hello" and reply["id"])
        check("usage is counted", reply["usage"]["total"] == 120, str(reply["usage"]))
    finally:
        harness.close()


def test_no_key():
    section("without a key")
    from proteincad import llm

    saved = {k: os.environ.pop(k, None) for k in
             ("PROTEINCAD_OPENAI_KEY", "PROTEINCAD_AGENT_KEY",
              "PROTEINCAD_OPENAI_KEY_FILE", "OPENAI_API_KEY")}
    try:
        model = llm.Model()
        check("an unconfigured model says so", not model.configured)
        check("and says what to do about it",
              "PROTEINCAD_OPENAI_KEY" in model.why_not(), model.why_not()[:60])
        raised = ""
        try:
            model.respond(instructions="", items=[], tools=[])
        except llm.LlmError as error:
            raised = str(error)
        check("and refuses to take a turn", "no API key" in raised, raised[:50])
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value

    # A key in a file is the better of the two, so it had better work.
    with tempfile.NamedTemporaryFile("w", suffix=".key", delete=False) as handle:
        handle.write("  sk-from-a-file\n")
        path = handle.name
    saved_file = os.environ.get("PROTEINCAD_OPENAI_KEY_FILE")
    saved_env = os.environ.pop("PROTEINCAD_OPENAI_KEY", None)
    os.environ["PROTEINCAD_OPENAI_KEY_FILE"] = path
    try:
        check("a key file is read, and trimmed", llm.read_key() == "sk-from-a-file")
    finally:
        os.environ.pop("PROTEINCAD_OPENAI_KEY_FILE", None)
        if saved_file is not None:
            os.environ["PROTEINCAD_OPENAI_KEY_FILE"] = saved_file
        if saved_env is not None:
            os.environ["PROTEINCAD_OPENAI_KEY"] = saved_env
        os.unlink(path)


def test_providers():
    section("choosing a model, and whose it is")
    from proteincad import agent_tools, llm

    for name, want in (("gpt-5.1", "openai"), ("gpt-4.1", "openai"),
                       ("claude-opus-5-5", "anthropic"),
                       ("Claude-Sonnet-5-5", "anthropic"), ("", "openai")):
        check(f"{name or '(unset)'} is {want}'s", llm.provider_of(name) == want,
              llm.provider_of(name))

    # The name is the choice. Making somebody say the provider as well is a way
    # to get it wrong once, so the class and the endpoint follow the id.
    anthropic = llm.build_model(llm.Settings.from_env("claude-opus-5-5"))
    openai = llm.build_model(llm.Settings.from_env("gpt-5.1"))
    check("a claude id is driven over the Messages API",
          isinstance(anthropic, llm.AnthropicModel)
          and anthropic.settings.base_url == llm.ANTHROPIC_BASE_URL,
          anthropic.settings.base_url)
    check("and a gpt id over the Responses API",
          type(openai) is llm.Model and openai.settings.base_url == llm.DEFAULT_BASE_URL,
          openai.settings.base_url)
    check("nothing of a claude conversation is stored with the provider",
          anthropic.settings.public()["stored_thread"] is False
          and openai.settings.public()["stored_thread"] is True)

    # This cost a model switch: `refresh()` runs whenever there is no key yet,
    # and rebuilding settings from the environment alone threw the chosen model
    # away and fell back to the default. Picking a model before setting its key
    # quietly put you back on whichever one the default was.
    kept = llm.build_model(llm.Settings.from_env("gpt-4.1"))
    kept.refresh()
    check("refreshing keeps the model that was chosen",
          kept.settings.model == "gpt-4.1", kept.settings.model)
    kept_claude = llm.build_model(llm.Settings.from_env("claude-haiku-4-5-20251001"))
    kept_claude.refresh()
    check("for either provider", kept_claude.settings.model == "claude-haiku-4-5-20251001",
          kept_claude.settings.model)

    # Each provider's own key, both allowed to be present at once, and the one
    # used follows the model rather than a second setting to keep in step.
    saved = {k: os.environ.pop(k, None) for k in
             ("PROTEINCAD_ANTHROPIC_KEY", "ANTHROPIC_API_KEY",
              "PROTEINCAD_ANTHROPIC_KEY_FILE")}
    try:
        os.environ["PROTEINCAD_ANTHROPIC_KEY"] = "sk-ant-a"
        check("the anthropic key is read from its own variable",
              llm.read_key("anthropic") == "sk-ant-a")
        check("and is not the openai one", llm.read_key("openai") != "sk-ant-a")
        os.environ.pop("PROTEINCAD_ANTHROPIC_KEY")
        model = llm.build_model(llm.Settings.from_env("claude-opus-5-5"))
        check("no anthropic key names the anthropic variable",
              "PROTEINCAD_ANTHROPIC_KEY" in model.why_not(), model.why_not()[:60])
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value

    # ------------------------------------------------- the wire shape
    # Three things the Messages API insists on that the Responses API does not,
    # and each is a 400 rather than a worse answer.
    items = [
        llm.user_message("design a motor"),
        llm.assistant_message("Opening the ring."),
        llm.function_call("c1", "open_structure", '{"file":"ring.pdb"}'),
        llm.function_call("c2", "measure_structure", '{"file":"ring.pdb"}'),
        llm.function_output("c1", '{"chains":4}'),
        llm.function_output("c2", '{"mw":10700}'),
        llm.user_message("go on"),
    ]
    messages = llm.to_messages(items)
    roles = [turn["role"] for turn in messages]
    check("a transcript becomes alternating turns",
          all(a != b for a, b in zip(roles, roles[1:])), str(roles))
    check("starting with the user", roles and roles[0] == "user", str(roles[:1]))
    check("an answer and the calls after it are one assistant turn",
          [block["type"] for block in messages[1]["content"]]
          == ["text", "tool_use", "tool_use"],
          str([b["type"] for b in messages[1]["content"]]))
    check("tool results are a user turn, not a role of their own",
          messages[2]["role"] == "user"
          and messages[2]["content"][0]["type"] == "tool_result",
          messages[2]["content"][0]["type"])
    check("call ids survive the crossing",
          [b["id"] for t in messages for b in t["content"] if b["type"] == "tool_use"]
          == [b["tool_use_id"] for t in messages for b in t["content"]
              if b["type"] == "tool_result"])
    check("and arguments arrive as an object, not a string",
          messages[1]["content"][1]["input"] == {"file": "ring.pdb"},
          str(messages[1]["content"][1]["input"]))
    # A replayed log can open on an assistant event -- a handover note, say --
    # and an assistant turn cannot come first.
    leading = llm.to_messages([llm.assistant_message("picking up where I left off"),
                               llm.user_message("carry on")])
    check("a log that opens on the assistant is not sent that way",
          leading[0]["role"] == "user", str([t["role"] for t in leading]))
    check("and an empty transcript is empty, not malformed",
          llm.to_messages([]) == [] and llm.to_messages(None) == [])
    bad = llm.to_messages([llm.user_message("x"),
                           llm.function_call("c", "t", "not json at all")])
    check("unparseable arguments become an empty object rather than a crash",
          bad[1]["content"][0]["input"] == {}, str(bad[1]["content"][0]["input"]))

    converted = [llm.to_anthropic_tool(tool) for tool in agent_tools.schemas()]
    converted = [tool for tool in converted if tool]
    check("every tool crosses over with a schema",
          len(converted) == len(agent_tools.schemas())
          and all(tool["name"] and "input_schema" in tool for tool in converted),
          f"{len(converted)} tools")


class FakeClaude:
    """A Messages endpoint that streams what the test tells it to.

    `script` is a list of replies. Each is either a dict with `content` (and
    optionally `stop_reason`, `usage`, `stop_details`), or a tuple
    (status, message) for a refused request.
    """

    def __init__(self, script: list):
        self.script = list(script)
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.gets: list[str] = []
        fake = self

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fake.gets.append(self.path)
                if self.path.endswith("/models/claude-alias"):
                    return self._json(200, {"type": "model", "id": "claude-alias-20260101"})
                if "/models/" in self.path:
                    return self._json(404, {"error": {"type": "not_found_error",
                                                      "message": "model: not found"}})
                return self._json(200, {"data": [{"id": "claude-sonnet-5-5"},
                                                 {"id": "claude-opus-5-5"},
                                                 {"id": "claude-haiku-4-5"}]})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                fake.requests.append(json.loads(self.rfile.read(length)))
                fake.headers.append({k.lower(): v for k, v in self.headers.items()})
                turn = fake.script.pop(0) if fake.script else {
                    "content": [{"type": "text", "text": "(the script ran out)"}]}
                if isinstance(turn, tuple):
                    return self._json(turn[0], {"error": {"type": "invalid_request_error",
                                                          "message": turn[1]}})
                body = fake.stream(turn, len(fake.requests)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @staticmethod
    def stream(turn: dict, number: int) -> str:
        """The reply as the server-sent events the real API sends it in."""
        out = []

        def send(kind, **data):
            out.append(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n")

        send("message_start", message={
            "id": turn.get("id") or f"msg_{number}", "role": "assistant", "content": [],
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 900,
                      "output_tokens": 1}})
        send("ping")
        for index, block in enumerate(turn["content"]):
            start, deltas = dict(block), []
            kind = block["type"]
            if kind == "text":
                start["text"] = ""
                half = len(block["text"]) // 2
                deltas = [{"type": "text_delta", "text": block["text"][:half]},
                          {"type": "text_delta", "text": block["text"][half:]}]
            elif kind == "thinking":
                start.update(thinking="", signature="")
                deltas = [{"type": "thinking_delta", "thinking": block["thinking"]},
                          {"type": "signature_delta", "signature": block["signature"]}]
            elif kind in ("tool_use", "server_tool_use"):
                start["input"] = {}
                written = block.get("raw") or json.dumps(block["input"])
                start.pop("raw", None)
                deltas = [{"type": "input_json_delta", "partial_json": written[:5]},
                          {"type": "input_json_delta", "partial_json": written[5:]}]
            send("content_block_start", index=index, content_block=start)
            for delta in deltas:
                send("content_block_delta", index=index, delta=delta)
            send("content_block_stop", index=index)
        if not turn.get("cut"):
            delta = {"stop_reason": turn.get("stop_reason") or "end_turn"}
            if turn.get("stop_details"):
                delta["stop_details"] = turn["stop_details"]
            send("message_delta", delta=delta, usage={"output_tokens": 40})
            send("message_stop")
        return "".join(out)

    def model(self, name: str = "claude-opus-5-5"):
        from proteincad import llm

        settings = llm.Settings.from_env(name)
        settings.base_url = self.base_url
        return llm.AnthropicModel(settings, key="sk-ant-test")

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


_THOUGHT = {"type": "thinking", "thinking": "", "signature": "sig-1"}
_SAID = {"type": "thinking", "thinking": "Measuring the ring.", "signature": "sig-2"}
_CALL = {"type": "tool_use", "id": "tu_1", "name": "measure_structure",
         "input": {"file": "ring.pdb"}}


def test_claude():
    section("claude, over the Messages API")
    from proteincad import agent_tools, llm

    tools = agent_tools.schemas()
    ask = [llm.user_message("design a motor")]

    fake = FakeClaude([
        {"content": [_THOUGHT, {"type": "text", "text": "Starting."}, _SAID, _CALL],
         "stop_reason": "tool_use"},
        {"content": [{"type": "text", "text": "It is a C3 ring."}]},
    ])
    try:
        model = fake.model()
        reply = model.respond(instructions="INSTR", tools=tools, items=ask)
        body, sent = fake.requests[0], fake.headers[0]
        check("the key goes in x-api-key, not a bearer header",
              sent.get("x-api-key") == "sk-ant-test" and "authorization" not in sent)
        check("and the API version is declared",
              sent.get("anthropic-version") == llm.ANTHROPIC_VERSION)
        check("thinking is adaptive, never a token budget",
              body["thinking"] == {"type": "adaptive", "display": "updates"},
              str(body.get("thinking")))
        check("and the effort dial goes where the API reads it",
              body["output_config"] == {"effort": llm.DEFAULT_EFFORT},
              str(body.get("output_config")))
        check("the reply is streamed", body.get("stream") is True)
        check("a declined turn has somewhere to go",
              body.get("fallbacks") == "default"
              and llm.FALLBACK_BETA in sent.get("anthropic-beta", ""),
              sent.get("anthropic-beta", ""))
        check("progress updates are asked for by their beta",
              llm.UPDATES_BETA in sent.get("anthropic-beta", ""))
        check("the instructions are cached for an hour",
              body["system"][0].get("cache_control") == {"type": "ephemeral", "ttl": "1h"},
              str(body["system"][0].get("cache_control")))
        check("so is the tool table",
              any(t.get("cache_control", {}).get("ttl") == "1h" for t in body["tools"]))
        check("and the growing conversation has its own breakpoint",
              body.get("cache_control") == {"type": "ephemeral"})
        check("web search is asked for as a server tool",
              any(str(t.get("type", "")).startswith("web_search") for t in body["tools"]))

        check("a streamed reply is put back together",
              reply["text"] == "Starting."
              and reply["calls"] == [{"call_id": "tu_1", "name": "measure_structure",
                                      "arguments": '{"file": "ring.pdb"}'}],
              json.dumps([reply["text"], reply["calls"]])[:90])
        check("a progress update is separated from the reasoning",
              reply["updates"] == ["Measuring the ring."], str(reply["updates"]))
        check("cache hits are reported as cached tokens",
              reply["usage"]["cached"] == 900 and reply["usage"]["input"] == 910
              and reply["usage"]["output"] == 40, json.dumps(reply["usage"]))
        check("the turn can be continued",
              reply["stored"] is True and reply["thread"]["id"] == "msg_1")

        # The next turn: the whole point of keeping a thread.
        big = "x" * 5000
        second = model.respond(
            instructions="INSTR", tools=tools, previous_id=reply["id"],
            thread=reply["thread"],
            items=[llm.user_message("and be quick"), llm.function_output("tu_1", big)])
        sent = fake.requests[1]["messages"]
        check("the earlier turns are sent exactly as they happened",
              sent[:2] == reply["thread"]["messages"]
              and [b.get("signature") for b in sent[1]["content"] if b["type"] == "thinking"]
              == ["sig-1", "sig-2"],
              json.dumps(sent[1])[:90])
        check("tool results come first, whole, ahead of what a person typed",
              [b["type"] for b in sent[2]["content"]] == ["tool_result", "text"]
              and sent[2]["content"][0]["content"] == big,
              str([b["type"] for b in sent[2]["content"]]))
        check("and the thread grows rather than being rewritten",
              len(second["thread"]["messages"]) == 4
              and len(reply["thread"]["messages"]) == 2,
              f"{len(second['thread']['messages'])} turns")

        for label, thread in (("missing", None), ("someone else's", {"id": "msg_9",
                                                                     "messages": sent})):
            gone = False
            try:
                model.respond(instructions="I", tools=tools, previous_id="msg_1",
                              items=ask, thread=thread)
            except llm.LlmThreadGone:
                gone = True
            check(f"a thread that is {label} sends the caller to the log", gone)
    finally:
        fake.stop()

    # ------------------------------------------------- when it goes wrong
    fake = FakeClaude([(400, "messages.1.content.0: `thinking` or `redacted_thinking` blocks "
                             "in the latest assistant message cannot be modified.")])
    try:
        model = fake.model()
        held = {"id": "msg_1", "messages": llm.to_messages(ask) + [
            {"role": "assistant", "content": [_THOUGHT, _CALL]}]}
        gone = False
        try:
            model.respond(instructions="I", tools=tools, previous_id="msg_1", thread=held,
                          items=[llm.function_output("tu_1", "{}")])
        except llm.LlmThreadGone:
            gone = True
        check("a thread the API will not take is replayed, not failed", gone)
        check("and thinking is not switched off on the way",
              model.settings.dropped == [] and len(fake.requests) == 1,
              str(model.settings.dropped))
    finally:
        fake.stop()

    fake = FakeClaude([
        (400, "adaptive thinking is not supported on this model"),
        (400, "This model does not support the effort parameter."),
        {"content": [{"type": "text", "text": "ok"}]},
    ])
    try:
        model = fake.model("claude-haiku-4-5")
        reply = model.respond(instructions="I", tools=tools, items=ask)
        check("an older model loses the parameters it does not have, and answers",
              reply["text"] == "ok"
              and model.settings.dropped == ["thinking", "effort"],
              str(model.settings.dropped))
        check("and is never sent what only newer models take",
              "fallbacks" not in fake.requests[0]
              and "anthropic-beta" not in fake.headers[0])
    finally:
        fake.stop()

    paused = {"type": "server_tool_use", "id": "st_1", "name": "web_search",
              "input": {"query": "c3 rotor"}}
    fake = FakeClaude([
        {"content": [paused], "stop_reason": "pause_turn"},
        {"content": [{"type": "web_search_tool_result", "tool_use_id": "st_1", "content": []},
                     {"type": "text", "text": "Found "},
                     {"type": "text", "text": "it."}]},
    ])
    try:
        reply = fake.model().respond(instructions="I", tools=tools, items=ask)
        check("a paused search is resumed with what it had",
              len(fake.requests) == 2
              and fake.requests[1]["messages"][-1]["content"][0]["type"] == "server_tool_use",
              f"{len(fake.requests)} requests")
        check("and reads as one turn, counted once, cited text unbroken",
              reply["searches"] == 1 and reply["text"] == "Found it."
              and reply["usage"]["output"] == 80, json.dumps(reply["text"]))
    finally:
        fake.stop()

    fake = FakeClaude([{"content": [], "stop_reason": "refusal",
                        "stop_details": {"type": "refusal", "category": "bio",
                                         "explanation": "Declined."}}])
    try:
        said = ""
        try:
            fake.model().respond(instructions="I", tools=tools, items=ask)
        except llm.LlmError as error:
            said = str(error)
        check("a refusal is said plainly, with its category, not shown as silence",
              "declined" in said and "bio" in said, said[:80])
    finally:
        fake.stop()

    fake = FakeClaude([{"content": [
        _THOUGHT,
        {"type": "fallback", "from": {"model": "claude-opus-5-5"},
         "to": {"model": "claude-opus-4-8"}},
        {"type": "text", "text": "Carrying on."}, _CALL], "stop_reason": "tool_use"}])
    try:
        reply = fake.model().respond(instructions="I", tools=tools, items=ask)
        kept = [b["type"] for b in reply["thread"]["messages"][-1]["content"]]
        check("a turn another model finished says which",
              reply["notices"] and "claude-opus-4-8" in reply["notices"][0],
              str(reply["notices"]))
        check("and the replaced model's reasoning is not sent back",
              kept == ["fallback", "text", "tool_use"], str(kept))
    finally:
        fake.stop()

    fake = FakeClaude([
        {"content": [_CALL], "stop_reason": "max_tokens"},
        {"content": [{"type": "text", "text": "half"}], "cut": True},
        {"content": [{"type": "text", "text": "whole"}]},
        {"content": [{"type": "tool_use", "id": "tu_2", "name": "measure_structure",
                      "input": {}, "raw": '{"file": "ri'}], "stop_reason": "tool_use"},
    ])
    try:
        model = fake.model()
        reply = model.respond(instructions="I", tools=tools, items=ask)
        check("a call cut off half way is not run, and nothing is carried forward",
              reply["calls"] == [] and reply["truncated"] and reply["stored"] is False
              and reply["thread"] is None, json.dumps(reply["calls"]))
        reply = model.respond(instructions="I", tools=tools, items=ask)
        check("a stream that stops early is asked for again",
              reply["text"] == "whole" and len(fake.requests) == 3, reply["text"])
        reply = model.respond(instructions="I", tools=tools, items=ask)
        check("arguments that do not parse reach the loop as written",
              reply["calls"][0]["arguments"] == '{"file": "ri',
              reply["calls"][0]["arguments"])
    finally:
        fake.stop()

    fake = FakeClaude([(400, "Your credit balance is too low to access the Anthropic API.")])
    try:
        said = ""
        try:
            fake.model().respond(instructions="I", tools=tools, items=ask)
        except llm.LlmError as error:
            said = str(error)
        check("an empty balance says where to look",
              "platform.claude.com/settings/billing" in said, said[:80])
    finally:
        fake.stop()

    # ------------------------------------------------- what the key has
    fake = FakeClaude([])
    try:
        verdict = fake.model().check()
        check("check() asks for every model, not the first page of twenty",
              fake.gets[0].endswith("/models?limit=1000"), fake.gets[0])
        check("and keeps the API's newest-first order",
              verdict.get("ok") is True
              and verdict["models"] == ["claude-sonnet-5-5", "claude-opus-5-5",
                                        "claude-haiku-4-5"], str(verdict.get("models")))
        check("an alias that is not in the list still passes",
              fake.model("claude-alias").check().get("ok") is True)
        missing = fake.model("claude-nope").check()
        check("a model the key does not have is still refused, with what it has",
              missing.get("ok") is False and "claude-opus-5-5" in missing.get("why", ""),
              str(missing.get("why"))[:80])
    finally:
        fake.stop()

    # ------------------------------------------------- each provider's dial
    check("claude's dial goes higher than openai's and does not go to none",
          llm.clamp_effort("max", "openai") == "high"
          and llm.clamp_effort("none", "anthropic") == "low"
          and llm.clamp_effort("xhigh", "anthropic") == "xhigh")
    names = ("PROTEINCAD_ANTHROPIC_KEY", "ANTHROPIC_API_KEY", "PROTEINCAD_ANTHROPIC_KEY_FILE",
             "PROTEINCAD_OPENAI_KEY", "OPENAI_API_KEY", "PROTEINCAD_OPENAI_KEY_FILE",
             "PROTEINCAD_AGENT_KEY", "PROTEINCAD_AGENT_KEY_FILE", "PROTEINCAD_AGENT_MODEL")
    saved = {name: os.environ.pop(name, None) for name in names}
    try:
        check("with no keys the default is what it was",
              llm.Settings.from_env().model == llm.DEFAULT_MODEL)
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-x"
        check("with only an anthropic key the default is claude",
              llm.Settings.from_env().model == llm.ANTHROPIC_DEFAULT_MODEL,
              llm.Settings.from_env().model)
        os.environ["OPENAI_API_KEY"] = "sk-x"
        check("with both keys it is unchanged",
              llm.Settings.from_env().model == llm.DEFAULT_MODEL)
    finally:
        for name, value in saved.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


def test_claude_campaign():
    section("a whole campaign on claude")
    from proteincad import llm
    from proteincad.agent import AgentStore

    fake = FakeClaude([
        {"content": [_THOUGHT, _SAID,
                     {"type": "tool_use", "id": "tu_1", "name": "landscape_backends",
                      "input": {}}], "stop_reason": "tool_use"},
        {"content": [{"type": "text", "text": "geometric is available"}]},
        {"content": [{"type": "text", "text": "that one"}]},
    ])
    harness = Harness([], PROTEINCAD_AGENT_MODEL="", PROTEINCAD_AGENT_BASE_URL=fake.base_url,
                      PROTEINCAD_ANTHROPIC_KEY="sk-ant-test")
    try:
        harness.agents.set_model("claude-opus-5-5")
        campaign = harness.agents.start("what can you score with")
        harness.wait(campaign, seconds=30)
        check("the campaign finishes its turn", campaign.state["status"] == "idle",
              f"{campaign.state['status']} {campaign.state.get('error')}")
        result = fake.requests[1]["messages"][-1]["content"][0]
        check("the model is shown the whole result of its own call",
              result["type"] == "tool_result" and "characters>" not in result["content"]
              and len(result["content"]) > 50, result.get("content", "")[:80])
        kinds = [event["type"] for event in campaign.events()]
        check("its progress update is in the record", "update" in kinds, str(kinds))
        check("the conversation is on disk, and not in what the panel polls",
              (campaign.dir / "thread.json").is_file()
              and "sig-1" not in json.dumps(campaign.to_dict()))

        harness.agents.message(campaign, "and which would you use?")
        harness.wait(campaign, seconds=30)
        messages = fake.requests[2]["messages"]
        check("a follow-up continues that conversation",
              len(messages) == 5 and messages[1]["content"][0].get("signature") == "sig-1",
              f"{len(messages)} turns")

        # A restart. The remembered model has to come back as a Claude model,
        # not as a Claude name on the OpenAI class.
        again = AgentStore(harness.agents.dir)
        check("a remembered claude model is still driven as claude after a restart",
              isinstance(again.model, llm.AnthropicModel)
              and again.model.settings.model == "claude-opus-5-5",
              f"{type(again.model).__name__} {again.model.settings.model}")
        check("and offers claude's efforts",
              again.status()["efforts"] == list(llm.ANTHROPIC_EFFORTS),
              str(again.status()["efforts"]))
    finally:
        harness.close()
        fake.stop()


def test_queued_message_survives():
    section("a message sent while a tool runs")
    from proteincad.agent import Agent
    from proteincad import llm

    harness = Harness([{"text": "hello"}])
    try:
        campaign = harness.agents.start("hello")
        harness.wait(campaign, seconds=30)
        campaign.state["batch"] = [{"call_id": "c1", "name": "x", "arguments": "{}",
                                    "output": "{}"}]
        campaign.state["unsent"] = [llm.user_message("also do this")]
        Agent(campaign, harness.context, harness.agents.model)._finish_batch()  # noqa: SLF001
        check("it is sent after the results rather than replaced by them",
              [item["type"] for item in campaign.state["unsent"]]
              == ["function_call_output", "message"],
              str(campaign.state["unsent"])[:80])
    finally:
        harness.close()


def test_model_list_is_whole():
    section("every model the key has, in a useful order")
    from proteincad import llm

    # A real key's list, in the shape and the quantity that caused this: 136
    # models, of which the newest sort last alphabetically.
    every = [
        "babbage-002", "davinci-002", "whisper-1", "tts-1-hd", "sora-2",
        "text-embedding-3-large", "omni-moderation-latest", "gpt-image-2",
        "gpt-realtime", "gpt-4o-mini-transcribe", "gpt-3.5-turbo-instruct",
        "gpt-4.1", "gpt-4o", "o1", "o3", "o4-mini",
        "gpt-5", "gpt-5-pro", "gpt-5.1", "gpt-5.1-codex-mini",
        "gpt-5.2", "gpt-5.2-pro", "gpt-5.2-2025-12-11", "gpt-5.3-codex",
        "gpt-5.4", "gpt-5.4-pro", "gpt-5.5", "gpt-5.5-pro",
        "gpt-5.6-sol", "gpt-5.6-luna", "gpt-5.6-terra",
        "gpt-6-sol", "gpt-6-astra", "gpt-6-luna", "gpt-6.1-sol",
    ]
    kept = sorted((n for n in every if llm.agent_capable(n)), key=llm.model_rank)

    # The bug: `sorted(names)[:60]` on a 136-model key truncated at `gpt-5.2`,
    # so everything newer than 5.1 was invisible and the menu looked like proof
    # the account had nothing better. Alphabetical order is what did it --
    # `gpt-5.2` sorts after `gpt-5.1-codex-mini`, and the cut landed there.
    for name in ("gpt-6.1-sol", "gpt-6-astra", "gpt-6-sol", "gpt-5.6-sol",
                 "gpt-5.5-pro", "gpt-5.4"):
        check(f"{name} is offered", name in kept, "cut off")
    check("the newest model comes first, not the alphabetically first",
          kept[0] == "gpt-6.1-sol", kept[0])
    check("and 5.1 is below everything newer than it",
          kept.index("gpt-5.1") > kept.index("gpt-5.2") > kept.index("gpt-5.4"),
          str(kept[:6]))
    check("an undated alias sorts above its own dated snapshot",
          kept.index("gpt-5.2") < kept.index("gpt-5.2-2025-12-11"))
    check("the o-series stays below the gpt line, despite its small numbers",
          kept.index("o3") > kept.index("gpt-4.1"), str(kept.index("o3")))

    # A key's list is everything the account can call. None of these can hold a
    # tool loop, and offering them as the thing that drives an agent is noise.
    for name in ("whisper-1", "tts-1-hd", "text-embedding-3-large", "sora-2",
                 "gpt-image-2", "gpt-realtime", "omni-moderation-latest",
                 "gpt-4o-mini-transcribe", "babbage-002",
                 "gpt-3.5-turbo-instruct"):
        check(f"{name} is not offered as an agent", name not in kept, "offered")
    # Excluded by what they are, never by an allow-list -- an allow-list is how
    # a model released this morning is invisible this morning.
    check("a model nobody has heard of is still offered",
          llm.agent_capable("gpt-9-brandnew") and llm.agent_capable("aurora-blue-alpha"))

    # A deny-list has the same failure mode as an allow-list, only rarer. These
    # are the three ways it bit, and each has its own fix.

    # One: matched as substrings, so a name that merely contains one of the
    # words was thrown out. "live" is inside "olive".
    check("a word inside another word is not a match",
          llm.agent_capable("aurora-olive") and llm.agent_capable("gpt-6-delivery"),
          "still matched as a substring")

    # Two: a family whose name this file cannot read a version out of used to
    # sort below everything, which on a hundred-model key is the bottom of the
    # menu underneath the models it replaced -- indistinguishable from not
    # being offered.
    _new_family = sorted(["gpt-4.1", "gpt-5.1", "gpt-6-sol", "aurora-1", "o3"],
                         key=llm.model_rank)
    check("a family with no version in its name sorts first, not last",
          _new_family[0] == "aurora-1", str(_new_family))

    # Three, and the one that matters most: nothing is hidden any more. A model
    # the rule above calls a non-agent is still returned, in a second list, so
    # being wrong about a name costs an ordering rather than a model.
    _agents, _others = llm.sorted_models(every + ["gpt-6-live-preview"])
    check("a flagship with a banned word in its id is still reachable",
          "gpt-6-live-preview" in _agents + _others,
          "dropped entirely")
    check("and is sorted out of the way rather than offered first",
          "gpt-6-live-preview" in _others)
    check("while the real non-agents are all still sorted out of the way",
          all(name in _others for name in
              ("whisper-1", "tts-1-hd", "sora-2", "gpt-image-2", "gpt-realtime")),
          str([n for n in ("whisper-1", "sora-2") if n not in _others]))
    check("and every model the key has appears in one list or the other",
          set(_agents) | set(_others) == set(every) | {"gpt-6-live-preview"},
          f"{len(_agents)} + {len(_others)} of {len(set(every)) + 1}")


def test_model_menu():
    section("the model menu")
    from proteincad import llm
    from proteincad.agent import AgentStore

    store = AgentStore(Path(tempfile.mkdtemp(prefix="proteincad-menu-")))
    offered = store.offered()
    names = {group["provider"]: group["models"] for group in offered}
    # The menu used to hold only the configured model until somebody pressed
    # Test the connection, which reads as a menu with one item in it -- so a
    # campaign ran on whichever model was the default and there was no way to
    # discover from the panel that another provider existed.
    check("both providers are offered before anything has been asked",
          set(names) == {"openai", "anthropic"}, str(sorted(names)))
    check("each with models to pick from",
          all(group["models"] for group in offered),
          str({k: len(v) for k, v in names.items()}))
    check("including the strongest claude model",
          "claude-opus-5-5" in names["anthropic"], str(names["anthropic"]))
    check("a provider with no key is still listed, with the reason",
          all(group["ready"] or group["why"] for group in offered),
          str([(g["provider"], g["ready"], bool(g["why"])) for g in offered]))
    check("and the live list is empty until the provider is asked",
          store.models == [], str(store.models))

    # The provider's own answer about itself beats the catalogue, which is only
    # ever a guess about what one key has.
    store.models = ["gpt-4.1", "gpt-5.1", "o3-mini"]
    after = {group["provider"]: group["models"] for group in store.offered()}
    check("once asked, what the key really has wins",
          after["openai"] == ["gpt-4.1", "gpt-5.1", "o3-mini"], str(after["openai"]))

    # And the rest of what the key has comes with it, under its own heading, so
    # a model sorted into the wrong group is still reachable from the menu.
    store.other_models = ["gpt-image-2", "whisper-1"]
    spare = {group["provider"]: group["other"] for group in store.offered()}
    check("the models that do not look like agents are offered too, separately",
          spare["openai"] == ["gpt-image-2", "whisper-1"], str(spare["openai"]))
    check("and are not mixed into the main list",
          not any(name in after["openai"] for name in spare["openai"]))
    # Anthropic has not been asked, so it has nothing to put there -- as
    # against the catalogue, which it does have for the main list.
    check("a provider that has not been asked offers no second list",
          spare["anthropic"] == [], str(spare["anthropic"]))

    # Why the built-in catalogue is showing, when it is. A menu of four because
    # the catalogue holds four and a menu of four because the provider refused
    # the key look identical, and the second is a thing somebody has to be told
    # -- the failure used to be swallowed and the panel said nothing at all.
    store.models = []
    store.models_why = "cannot reach https://api.openai.com/v1: timed out"
    why = {group["provider"]: group.get("why_not_listed") for group in store.offered()}
    check("a provider with no key does not claim its list failed",
          why["openai"] == "" and why["anthropic"] == "", str(why))
    check("and the other provider keeps its suggestions",
          "claude-opus-5-5" in after["anthropic"], str(after["anthropic"]))

    status = store.status()
    check("the panel is told which provider is driving",
          status["provider"]["provider"] in ("openai", "anthropic"),
          str(status["provider"].get("provider")))
    check("and what every provider needs",
          {entry["id"] for entry in status["providers"]} == {"openai", "anthropic"},
          str([e["id"] for e in status["providers"]]))

    # Switching provider is switching class, and it re-reads the right key.
    if not os.environ.get("PROTEINCAD_AGENT_MODEL", "").strip():
        store.set_model("claude-opus-5-5")
        check("picking a claude model switches the provider",
              isinstance(store.model, llm.AnthropicModel)
              and store.model.settings.model == "claude-opus-5-5",
              type(store.model).__name__)
        check("and clears a menu learned about the other one",
              store.models == [], str(store.models))
        current = store.offered()
        check("the chosen model is in the menu even when its key is missing",
              any("claude-opus-5-5" in group["models"] for group in current))
        store.set_model("gpt-4.1")
        check("and switching back comes back",
              type(store.model) is llm.Model and store.model.settings.model == "gpt-4.1",
              f"{type(store.model).__name__} {store.model.settings.model}")




def test_agent_effort():
    section("the reasoning effort is a preference, not a constant")
    from proteincad import llm
    from proteincad.agent import AgentStore, ToolError

    home = Path(tempfile.mkdtemp(prefix="proteincad-effort-"))
    store = AgentStore(home)
    check("it starts at the default", store.model.settings.effort == llm.DEFAULT_EFFORT,
          store.model.settings.effort)
    check("and the panel is told what the choices are",
          store.status()["efforts"] == list(llm.EFFORTS), str(store.status()["efforts"]))

    store.set_effort("high")
    check("setting it changes the model's settings", store.model.settings.effort == "high",
          store.model.settings.effort)

    # The bug this is really about: `refresh()` rebuilt the settings from the
    # environment, which read the effort back out of it -- so a chosen effort
    # survived until the next time the panel asked about the agent, which is
    # every page load. The model had already been fixed this way; the effort
    # had not, and nothing noticed because there was no control to set it with.
    store.model.refresh()
    check("and survives the refresh that happens on every page load",
          store.model.settings.effort == "high", store.model.settings.effort)

    check("it is remembered across a restart",
          AgentStore(home).model.settings.effort == "high",
          AgentStore(home).model.settings.effort)

    # One file, two preferences. It used to be written as `{"model": name}`
    # over the whole file, which would have dropped the effort on the next
    # model change.
    store.set_model("gpt-6-sol")
    after = AgentStore(home)
    check("and a model change does not drop it",
          after.model.settings.effort == "high" and after.model.settings.model == "gpt-6-sol",
          f"{after.model.settings.model} at {after.model.settings.effort}")

    refused = ""
    try:
        store.set_effort("turbo")
    except ToolError as error:
        refused = str(error)
    check("an effort that is not one of the five is refused, with the five",
          "turbo" in refused and "medium" in refused, refused[:60])

    os.environ["PROTEINCAD_AGENT_EFFORT"] = "low"
    try:
        pinned = AgentStore(Path(tempfile.mkdtemp(prefix="proteincad-pinned-")))
        check("a server told an effort says so rather than letting a click appear to work",
              pinned.effort_pinned() and pinned.status()["effort_pinned"])
        held = ""
        try:
            pinned.set_effort("high")
        except ToolError as error:
            held = str(error)
        check("and refuses to change it", "PROTEINCAD_AGENT_EFFORT" in held, held[:50])
    finally:
        del os.environ["PROTEINCAD_AGENT_EFFORT"]
def test_headless():
    section("the viewer core, in node")
    import copy

    from proteincad import headless
    # The browser builds the spec and the server is what accepts it, so the
    # pair is worth testing together: a builder that emits a field the
    # validator refuses is a feature that works in neither half.
    from proteincad.design import validate_spec

    ready, why = headless.available()
    if not check("node is available", ready, why or headless.version()):
        print("       skipping the structural checks")
        return

    text = (ROOT / "tools" / "fixtures" / "1ubq.pdb").read_text()
    summary = headless.summary(text, name="1ubq.pdb")
    check("a structure is summarised", summary["atoms"] == 602 and summary["chain_count"] == 1,
          f"{summary['atoms']} atoms")
    check("with sequence and secondary structure",
          summary["chains"][0]["sequence"].startswith("MQIFVKT")
          and summary["chains"][0]["sheet_fraction"] > 0)

    # `require` across the pipe. The browser agent and the server agent share
    # one implementation of the sweep, but not one path into it -- the server's
    # goes through headless.py and a JSON pipe, which is exactly the shape that
    # silently drops an argument. So this asks whether the filter arrived, not
    # whether it works: tools/check_agent.mjs tests the behaviour.
    _d8c4 = (ROOT / "tools" / "fixtures" / "landscape-d8c4.pdb").read_text()
    _sweep = {"name": "d8c4.pdb", "move": "Q, R, S, T",
              "turn": {"min": 0, "max": 315, "step": 45}}
    _held = headless.fit(_d8c4, require=[{"between": ["Q5"], "and": ["A5"],
                                          "max_distance": 10}], **_sweep)
    # Read with `get` throughout: a pipe that dropped the argument comes back
    # without these keys at all, and that has to read as a failed check rather
    # than as a traceback in the middle of the suite.
    check("a requirement survives the pipe to the viewer core",
          _held.get("meets_requirements") == 2 and _held.get("clash_free") == 5
          and _held.get("clash_free_and_meets") == 2,
          f"{_held.get('meets_requirements')} of {_held['swept']['arrangements']} meet it, "
          f"{_held.get('clash_free')} are clear")
    _won = _held.get("best_clear") or {}
    check("and the winner is one that meets it",
          _won.get("meets") is True
          and _won.get("measured", {}).get("Q5 to A5", {}).get("distance", 99) <= 10,
          str(_won.get("measured")))
    _none = headless.fit(_d8c4, require=[{"between": ["Q5"], "and": ["A5"],
                                          "max_distance": 5}], **_sweep)
    _said = (_none.get("required") or [{}])[0]
    check("one nothing meets claims no winner, and says how close it came",
          _none.get("best_clear") is None
          and _said.get("across_the_sweep", {}).get("closest", 0) > 5
          and "never comes within 5" in _none["verdict"],
          str(_said.get("verdict"))[:60])

    # An ion put into a file, and then the three readers that need one to be in
    # it. The acceptance test for `place_ion` is not that an atom was written:
    # it is that `metal_site`, PLACER's ligand protocol and an RFdiffusion3
    # spec all recognise the file afterwards. So all three run here, on the
    # file it writes, through the real builders and the real validator.
    from proteincad.design import build_placer_spec_for_text

    _cam = (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text()
    # Calmodulin without its calciums: the shape a design comes back in, from a
    # model that cannot see a ligand while it draws.
    _apo = "\n".join(line for line in _cam.split("\n") if not line.startswith("HETATM"))
    _donors = ("(resi 20,22,24 and name OD1) or (resi 26 and name O) "
               "or (resi 31 and name OE1,OE2)")
    _crystal = (1.708, 47.776, 24.197)

    def _far_from_crystal(point) -> float:
        got = list(point or [0.0, 0.0, 0.0])
        if len(got) != 3:
            return 99.0
        return sum((got[i] - _crystal[i]) ** 2 for i in range(3)) ** 0.5

    def _tried(build):
        """Run a builder; a refusal is a failed check rather than a traceback."""
        try:
            return build(), ""
        except Exception as error:
            return {}, f"{type(error).__name__}: {error}"

    _put, _why = _tried(lambda: headless.place_ion(_apo, name="apo.pdb", ion="CA",
                                                   at=_donors))
    _off = _far_from_crystal(_put.get("position"))
    check("an ion goes in through the pipe, at the centroid of the atoms named",
          (_put.get("ion") or {}).get("label") == "A-CA-301" and _off < 0.5,
          _why or f"{_off:.2f} A from where 1CLL puts that calcium")
    # `position` is the other half of the argument and the half a dropped pipe
    # argument hides: with `at` working, nothing else here would notice.
    _typed, _typed_why = _tried(lambda: headless.place_ion(_apo, name="apo.pdb", ion="CA",
                                                           position=list(_crystal)))
    check("and so does `position`, which nothing else would show was dropped",
          _typed.get("position") == list(_crystal)
          and (_typed.get("where") or {}).get("how") == "position",
          _typed_why or str(_typed.get("position")))
    _holo = _put.get("pdb") or ""

    _shell, _shell_why = _tried(lambda: headless.metal_site(_holo, ion="CA", name="holo.pdb"))
    check("reader one: metal_site reads the site on the file it wrote",
          _shell.get("coordination_number") == 6
          and _shell.get("bond_valence_sum") == 2.2
          and (_shell.get("bond_valence_band") or {}).get("verdict") == "acceptable",
          _shell_why or f"CN {_shell.get('coordination_number')}, "
                        f"BVS {_shell.get('bond_valence_sum')}")

    # A fourth reader, asking a different question of the same two files: not
    # whether the site is right, but how a design built on it would be TESTED,
    # with the binding and the motion measured as one event. Real geometry, and
    # ONE state -- these two files are the same backbone with and without the
    # ion -- so the honest answer is that nothing separates, and that is what is
    # asserted. A separable pair is checked against a synthetic hinge in
    # tools/check.mjs, which says in its labels that it is synthetic.
    _states = [{"name": "holo", "structure": {"text": _holo, "name": "holo.pdb"}},
               {"name": "apo", "structure": {"text": _apo, "name": "apo.pdb"}}]
    _samples = [{"condition": "calcium", "expect": "holo", "name": f"ca-{n}",
                 "structure": {"text": _holo, "name": f"h{n}.pdb"}} for n in (1, 2, 3)]
    _samples += [{"condition": "no calcium", "expect": "apo", "name": f"apo-{n}",
                  "structure": {"text": _apo, "name": f"a{n}.pdb"}} for n in (4, 5, 6)]
    _plan, _plan_why = _tried(lambda: headless.coupling_plan(
        _states, _samples, ion="CA", across="resi 1-24", hold_still="resi 1-24",
        r0=54, reach=10, kd_tolerance_fold=3))
    check("reader four: coupling_plan reads the same site, and which lobe holds it",
          _plan.get("shell", {}).get("coordination_number") == 6
          and _plan.get("shell", {}).get("spans") is True
          and _plan.get("states", {}).get("holo") == "holo",
          _plan_why or str(_plan.get("shell", {}).get("donors_inside")))
    check("and it separates nothing, because these two files are one state twice",
          _plan.get("candidates", {}).get("separable_pairs") == 0
          and all(pair.get("separable") is not True for pair in _plan.get("pairs", [])),
          _plan_why or str(_plan.get("candidates")))
    check("the donor mutant names the substitution and what no mutation removes",
          [row["substitution"] for row in _plan.get("mutant", {}).get("donors", [])
           if row["residue_name"] == "ASP"] == ["ASN", "ASN", "ASN"]
          and _plan.get("mutant", {}).get("not_removable") == ["A26"],
          _plan_why or str(_plan.get("mutant", {}).get("not_removable")))
    check("and claims nothing about what the mutant would do",
          "PRE-REGISTERED PREDICTION" in _plan.get("mutant", {}).get("claims_nothing", ""),
          _plan_why)
    check("every bench control comes back required_not_run, with no verdict of its own",
          len(_plan.get("controls", [])) == 7
          and {row["status"] for row in _plan.get("controls", [])} == {"required_not_run"}
          and all(set(row) == {"control", "question", "method", "status"}
                  for row in _plan.get("controls", [])),
          _plan_why or str([row.get("status") for row in _plan.get("controls", [])]))
    check("the decision rule is unevaluated and carries the tolerance it was given",
          _plan.get("decision_rule", {}).get("evaluated") is False
          and any("3-fold" in line
                  for line in _plan.get("decision_rule", {}).get("all_of", [])),
          _plan_why)
    check("and the reply says it is a checklist rather than a validated protocol",
          any("CHECKLIST FOR A BENCH SCIENTIST" in line
              for line in _plan.get("not_computed", []))
          and any("NO POPULATIONS" in line for line in _plan.get("not_computed", [])),
          _plan_why)
    # The three numbers with no default: the PIPE must pass them through
    # untouched, because a default inserted on this side would be a refusal the
    # browser agent does not make.
    for _key, _wanted in (("r0", "NO DEFAULT"), ("reach", "NO DEFAULT"),
                          ("kd_tolerance_fold", "acceptance criterion"),
                          ("across", "ONE SIDE"), ("hold_still", "control pair comes out of")):
        _args = {"ion": "CA", "across": "resi 1-24", "hold_still": "resi 1-24",
                 "r0": 54, "reach": 10, "kd_tolerance_fold": 3}
        _args.pop(_key)
        _gone, _gone_why = _tried(lambda a=_args: headless.coupling_plan(_states, _samples, **a))
        check(f"a missing `{_key}` is refused through the pipe, by name",
              not _gone and _wanted in _gone_why, _gone_why[:100] or "it ran")
    _named, _named_why = _tried(lambda: headless.coupling_plan(
        _states, _samples, ion="CA", across="resi 1-24", hold_still="resi 1-24",
        r0="Cy3/Cy5", reach=10, kd_tolerance_fold=3))
    check("and a dye pair named instead of measured is refused, with the reason",
          not _named and "ships no dye table" in _named_why, _named_why[:100] or "it ran")

    # The strain check, on the same two files. Real geometry with real side
    # chains, and the canonical backends asked on the Python side -- which is
    # the only side that can ask them, since the core runs in node.
    from proteincad import landscape
    from proteincad import stereo as stereo_backends

    _rows = stereo_backends.backends()
    check("both canonical backends are reported absent, each with its own command",
          [row["id"] for row in _rows] == ["probe", "rosetta"]
          and not any(row["available"] for row in _rows)
          and _rows[1]["how_to_install"] == "python3 -m proteincad.landscape setup-rosetta",
          str([(row["id"], row["available"]) for row in _rows]))
    check("and neither has ever run here, which the rows say rather than imply",
          all(row["has_ever_run_here"] is False for row in _rows))
    check("the clashscore backend refuses by name, and substitutes nothing",
          stereo_backends.clashscore("")["available"] is False
          and "clashscore" not in stereo_backends.clashscore(""),
          str(stereo_backends.clashscore("").get("why", ""))[:60])
    check("the Rosetta backend refuses with the same answer the landscape gives",
          stereo_backends.rosetta_report("")["available"] is False
          and landscape.pyrosetta_ready()[0] is False
          and landscape.RosettaScorer().available()[0] is False)

    _strain, _strain_why = _tried(lambda: headless.stereochemistry(
        _cam, name="cam.pdb", backends=_rows,
        interface={"between": "resi 1-75", "and": "resi 82-146"}))
    check("strain, overlaps and buried unsats come back for a real structure",
          _strain.get("torsions", {}).get("counts", {}).get("eclipsed_chi1") == 21
          and _strain.get("overlaps", {}).get("count", 0) > 0
          and _strain.get("buried_unsatisfied_polars", {}).get("counts", {}).get("buried", 0) > 100,
          _strain_why or str(_strain.get("torsions", {}).get("counts")))
    check("the calciums are excluded from the overlaps rather than read as clashes",
          _strain.get("structure", {}).get("ions_excluded_from_overlaps") == 4
          and all("Ca" not in pair["elements"]
                  for pair in _strain.get("overlaps", {}).get("worst", [])),
          _strain_why)
    check("the interface says which polars are buried by the closure itself",
          _strain.get("buried_unsatisfied_polars", {}).get("at_the_interface", {})
          .get("buried_by_the_closure", 0) > 0, _strain_why)
    check("the backends the Python side asked come back in the reply, still absent",
          [row["id"] for row in _strain.get("backends", [])] == ["probe", "rosetta"]
          and not any(row["available"] for row in _strain.get("backends", [])),
          _strain_why)
    # No FIELD is one of those, which is the claim. The words themselves appear
    # in the notes and in `not_computed`, where they are being denied, and a
    # test that banned them there would ban the denial.
    _said = json.dumps(_strain).lower()
    check("no field in it is a clashscore or an outlier count, and the denial is there",
          '"clashscore"' not in _said and '"ramachandran"' not in _said
          and "outlier" not in str(list(_strain.get("torsions", {}).keys()))
          and "NO CLASHSCORE" in (_strain.get("not_computed") or [""])[0],
          _strain_why)

    _placer, _placer_why = _tried(lambda: validate_spec(build_placer_spec_for_text(
        _holo, "holo.pdb", {"predictLigand": ["CA"]},
        {"mode": "ligand", "model": "placer"})))
    # This used to assert the opposite: that the spec for re-placing the ion
    # validates. It did, and the answer it bought was a prmsd of 0.2 wherever the
    # atom was -- upstream nudges a lone atom -- so it is refused now, by name,
    # at the place every route to PLACER passes through.
    check("reader two: PLACER's `ligand` protocol refuses that lone ion, by name",
          not _placer and "A-CA-301 is a single atom" in _placer_why
          and "0.2" in _placer_why, _placer_why[:120])
    check("and points at the residues that hold it, nearest first, with the protocol to use",
          "`pocket`" in _placer_why and "`A-20-ASP`" in _placer_why
          and _placer_why.index("`A-20-ASP`") < _placer_why.index("`A-22-ASP`"),
          _placer_why[120:260])
    _pocket, _pocket_why = _tried(lambda: validate_spec(build_placer_spec_for_text(
        _holo, "holo.pdb", {"targetRes": "A-20"}, {"mode": "pocket", "model": "placer"})))
    check("and the `pocket` spec it points at, on one of those residues, validates",
          _pocket.get("mode") == "pocket"
          and (_pocket.get("site") or {}).get("targetRes") == "A-20", _pocket_why)

    _rfd3, _rfd3_why = _tried(lambda: validate_spec(headless.spec(
        _holo, name="holo.pdb", engine="rfdiffusion3", mode="enzyme",
        site="resi 20,22,24,26,31",
        settings={"lengthMin": 148, "lengthMax": 148, "numDesigns": 1,
                  "ligand": "CA", "model": "mock", "cropRadius": 12,
                  "options": {}})["spec"]))
    check("reader three: an RFdiffusion3 enzyme spec naming that ligand is accepted",
          [one.get("name") for one in (_rfd3.get("target") or {}).get("ligands") or []]
          == ["CA"],
          _rfd3_why or str((_rfd3.get("target") or {}).get("ligands")))
    check("and the model's own document carries it as a ligand chain",
          ((_rfd3.get("preview") or {}).get("document") or {}).get("ligand") == "Z1",
          str(((_rfd3.get("preview") or {}).get("document") or {}).get("ligand")))

    # One output chain from one input chain: refused where the spec is built, in
    # the JS the panel and the browser agent share, and again where it is
    # validated, in Python. Two copies of one sentence is how two agents come to
    # give different advice, so the words are compared rather than trusted.
    from proteincad.design import contig_chain_problems
    for _contig in ("A1-74/12-12/B1-66", "A1-5/B1-5/C1-5/0 20-30", "A1-5/0 B1-5/C1-5/0 20-30"):
        _said, _said_why = _tried(lambda: headless.spec(
            "", engine="rfdiffusion", mode="monomer",
            settings={"lengthMin": 60, "lengthMax": 90, "numDesigns": 1, "model": "mock",
                      "contigs": _contig, "options": {}}))
        check(f"the JS builder refuses `{_contig}` in the Python validator's words",
              not _said and _said_why.endswith("; ".join(contig_chain_problems(_contig))),
              _said_why[:200])
    _fine, _fine_why = _tried(lambda: headless.spec(
        "", engine="rfdiffusion", mode="monomer",
        settings={"lengthMin": 60, "lengthMax": 90, "numDesigns": 1, "model": "mock",
                  "contigs": "A1-74/12-12/A101-166", "options": {}}))
    check("and builds the merged-chain spelling of the same job",
          (_fine.get("spec") or {}).get("binder", {}).get("contigs") == "A1-74/12-12/A101-166",
          _fine_why)

    # The refusal, across the pipe: a placement that cannot be right is a
    # HeadlessError with the atoms in it, not a file.
    _refused = ""
    try:
        headless.place_ion(_apo, name="apo.pdb", ion="CA",
                           at=["A20", "A22", "A24", "A26", "A31"])
    except headless.HeadlessError as error:
        _refused = str(error)
    check("a placement that clashes is refused through the pipe, naming the atom",
          "A20 ASP OD1 at 1.69 A" in _refused and "floor 1.71" in _refused,
          _refused[:70])
    # A typed point that misses says where the room is, and that point works when
    # sent back -- the part a host that drops `position` would hide, since the
    # refusal and the retry both depend on it arriving.
    _missed = ""
    try:
        headless.place_ion(_apo, name="apo.pdb", ion="ZN", position=[-2.4, 37, 30.3])
    except headless.HeadlessError as error:
        _missed = str(error)
    _way = re.search(r"nearest clear point is \[([-\d., ]+)\], ([\d.]+) A from the one you gave",
                     _missed)
    check("a typed position that clashes is refused through the pipe with the nearest clear point",
          "A13 LYS CG at 2.42 A (floor 2.5)" in _missed and _way is not None, _missed[:90])
    _retry, _retry_why = _tried(lambda: headless.place_ion(
        _apo, name="apo.pdb", ion="ZN",
        position=[float(v) for v in _way.group(1).split(",")] if _way else [0, 0, 0]))
    check("and that point is accepted when it is sent back",
          (_retry.get("ion") or {}).get("label") == "A-ZN-301", _retry_why or _missed[:60])
    picked = headless.select(text, "chain A and resi 59-62", name="1ubq.pdb")
    check("a selection expression resolves",
          picked["residues"] == 4 and picked["labels"] == ["A59", "A60", "A61", "A62"])

    labelled = headless.select(text, ["A59", "A60"], name="1ubq.pdb")
    check("so does a list of labels", labelled["residues"] == 2)

    problem = ""
    try:
        headless.select(text, ["A9999"], name="1ubq.pdb")
    except headless.HeadlessError as error:
        problem = str(error)
    check("a residue that is not there is refused", "no residue A9999" in problem,
          problem[:60])

    built = headless.spec(text, name="1ubq.pdb", mode="binder", site="chain A and resi 44-49",
                          settings={"lengthMin": 60, "lengthMax": 80, "numDesigns": 2,
                                    "model": "mock"})
    spec = built["spec"]
    check("a binder spec carries a real contig",
          spec["binder"]["contigs"] == "A1-73/0 60-80", spec["binder"]["contigs"])
    check("and a cropped target, not the whole file",
          0 < spec["target"]["atoms"] < 602, f"{spec['target']['atoms']} of 602 atoms")
    check("and the hotspots it was given",
          spec["target"]["hotspots"] == ["A44", "A45", "A46", "A47", "A48", "A49"])
    check("the summary never carries the coordinates",
          "ATOM" not in json.dumps(built["summary"]))

    cropped = headless.call("crop", structure={"text": text, "name": "1ubq.pdb"},
                            site="chain A and resi 44-49", radius=8.0)
    check("a crop can be taken on its own",
          cropped["atoms"] > 0 and cropped["pdb"].startswith(("ATOM", "TITLE", "REMARK",
                                                              "HEADER", "CRYST")),
          f"{cropped['atoms']} atoms, {cropped['residues']} residues")
    check("and a tighter radius keeps less",
          cropped["atoms"] < spec["target"]["atoms"],
          f"{cropped['atoms']} at 8 A vs {spec['target']['atoms']} at 12 A")

    # Designing from nothing. `symmetry` samples a whole C-symmetric assembly
    # with no input at all, which is how a de novo rotor gets made -- so
    # requiring a structure for it would rule out the one protocol the
    # molecular-motor case most needs.
    ring = headless.spec("", name="", mode="symmetry",
                         settings={"lengthMin": 480, "lengthMax": 480,
                                   "options": {"symmetry": "c8"}})
    check("a symmetric assembly can be specified from nothing",
          ring["spec"]["binder"]["contigs"] == "480-480" and not ring["spec"]["target"]["pdb"],
          ring["spec"]["binder"]["contigs"])
    check("and it is marked as having had no input", ring.get("from_nothing") is True)

    monomer = headless.spec("", name="", mode="monomer",
                            settings={"lengthMin": 90, "lengthMax": 90})
    check("so can an unconditional monomer",
          monomer["spec"]["binder"]["contigs"] == "90-90")

    needs_one = ""
    try:
        headless.spec("", name="", mode="binder",
                      settings={"lengthMin": 60, "lengthMax": 80})
    except headless.HeadlessError as error:
        needs_one = str(error)
    check("but a protocol that designs against something still demands it",
          "needs one" in needs_one and "monomer" in needs_one, needs_one[:90])

    # Designing around an ion, through the same bridge: this is the only engine
    # whose spec carries a field no click can supply, and the only one whose
    # input can be wrong in a way upstream does not report. Built here rather
    # than from a fixture because the whole question is how many copies of one
    # residue name the file holds.
    def _ion_pdb(copies: int = 1) -> str:
        lines, serial = [], 0
        for residue in range(1, 21):
            for atom, element in (("N", "N"), ("CA", "C"), ("C", "C"), ("O", "O")):
                serial += 1
                lines.append(
                    f"ATOM  {serial:5d} {atom:<4} GLY A{residue:4d}    "
                    f"{residue * 3.0:8.3f}{1.0 if atom == 'CA' else 0.0:8.3f}"
                    f"{0.0:8.3f}  1.00  0.00          {element:>2}")
        for index, (x, seq) in enumerate((((6.0, 201)), ((57.0, 202)))[:copies]):
            serial += 1
            lines.append(f"HETATM{serial:5d} CA    CA A{seq:4d}    "
                         f"{x:8.3f}{4.0:8.3f}{0.0:8.3f}  1.00  0.00          CA")
        return "\n".join(lines) + "\nEND\n"

    ligand_job = headless.spec(_ion_pdb(), name="ion.pdb", engine="rfdiffusion_aa",
                               mode="ligand",
                               settings={"lengthMin": 150, "lengthMax": 150,
                                         "numDesigns": 1})
    check("an agent can specify a design around an ion",
          ligand_job["spec"]["engine"] == "rfdiffusion_aa"
          and ligand_job["spec"]["target"]["ligand"] == "CA",
          json.dumps(ligand_job["spec"]["target"]["ligandResidue"]))
    check("and it comes back saying what the file had in it to choose from",
          [row["id"] for row in ligand_job["ligands"]] == ["CA A201"],
          json.dumps(ligand_job.get("ligands")))
    check("the contig is the length to build, with no motif in it",
          ligand_job["spec"]["binder"]["contigs"] == "150-150",
          ligand_job["spec"]["binder"]["contigs"])
    check("and the server accepts what the browser built, unchanged",
          validate_spec(copy.deepcopy(ligand_job["spec"]))["target"]["ligand"] == "CA")

    # The one an agent is most likely to hit, because a real structure usually
    # has several of whatever it binds. Refused with the candidates named
    # rather than resolved by picking one, because upstream would take both.
    ambiguous = ""
    try:
        headless.spec(_ion_pdb(2), name="ions.pdb", engine="rfdiffusion_aa",
                      mode="ligand", settings={"lengthMin": 150, "lengthMax": 150})
    except headless.HeadlessError as error:
        ambiguous = str(error)
    check("two copies of the ion with nothing picked is refused, not guessed",
          "more than one candidate" in ambiguous and "A201" in ambiguous,
          ambiguous[:90])

    narrowed = headless.spec(_ion_pdb(2), name="ions.pdb", engine="rfdiffusion_aa",
                             mode="ligand", site="chain A and resi 1-3",
                             settings={"lengthMin": 150, "lengthMax": 150})
    check("picking a residue beside one of them settles it",
          narrowed["spec"]["target"]["ligandResidue"]["seq"] == 201,
          json.dumps(narrowed["spec"]["target"]["ligandResidue"]))
    check("and the copy that was left out is reported rather than silently dropped",
          narrowed.get("dropped") == ["A202"], json.dumps(narrowed.get("dropped")))

    # The Motion tab's half. A rotor on an axle is what the whole molecular
    # motor case turns on, and naming the two parts by hand is exactly the
    # tedium the viewer exists to remove -- so the agent has to be able to ask.
    assembly_text = _rotor_on_axle()
    guessed = headless.assembly(assembly_text, name="motor.pdb")
    check("an assembly is split into two parts", guessed.get("splittable") is True,
          guessed.get("how", ""))

    # Named explicitly, which is what an agent does once it has seen the chain
    # list: six chains turning on three. The folds have to be *measured* off
    # the coordinates, because the expected period is derived from them and a
    # period nobody measured is a guess with a number on it.
    measured = headless.assembly(assembly_text, name="motor.pdb",
                                 rotor=["A", "B", "C", "D", "E", "F"],
                                 axle=["G", "H", "I"])
    check("with the symmetry of each part measured off the coordinates",
          (measured.get("rotor_fold"), measured.get("axle_fold")) == (6, 3),
          f"C{measured.get('rotor_fold')} on C{measured.get('axle_fold')}")
    check("the axis is measured rather than chosen",
          measured.get("axis_measured") is True,
          str((measured.get("axis") or {}).get("source", "")))
    check("and the period follows from the two folds",
          abs(measured.get("expected_period", 0) - 60.0) < 1e-6,
          f"{measured.get('expected_period')} deg (360/lcm(6,3))")
    check("and it says which landscape this structure has",
          measured.get("landscape") == "rotation", measured.get("verdict", "")[:60])

    parts = headless.components(assembly_text, rotor=measured["rotor"],
                                axle=measured["axle"], name="motor.pdb")
    check("the two parts come back as one file to scan",
          parts["atoms"] > 0 and "ATOM" in parts["pdb"], f"{parts['atoms']} atoms")

    overlap = ""
    try:
        headless.components(assembly_text, rotor=["A"], axle=["A"], name="motor.pdb")
    except headless.HeadlessError as error:
        overlap = str(error)
    check("a chain cannot be in both parts", "both parts" in overlap, overlap[:60])

    # An empty part passes any check that only asks "are there atoms at all",
    # and then costs minutes of CPU before failing in the child process.
    empty = ""
    try:
        headless.components(assembly_text, rotor=["A"], axle=["Z"], name="motor.pdb")
    except headless.HeadlessError as error:
        empty = str(error)
    check("and a part with no atoms is refused before the scan starts",
          "axle has no atoms" in empty and "chain Z" in empty, empty[:80])


def _rotor_on_axle() -> str:
    """A C6 ring around a C3 one: chains A-F turn, G-I do not.

    Built the way check_server.py builds its rings, and for the same reason:
    each chain is an asymmetric lump of atoms, copied around the axis by the
    rotation that defines the fold. A symmetric chain -- or a collinear one,
    which is what a straight run of CA atoms is -- is rank-deficient, and the
    detector reads it as having no symmetry at all, which is correct of the
    fixture and says nothing about the code.
    """
    import math

    def blob(seed, count=12):
        state, points = seed, []
        for _ in range(count):
            values = []
            for _ in range(3):
                state = (state * 1103515245 + 12345) % 2147483648
                values.append(state / 2147483648.0)
            points.append((values[0] * 6 - 3, values[1] * 6 - 3, values[2] * 10 - 5))
        return points

    def ring(local, fold, radius):
        chains = []
        for k in range(fold):
            turn = 2 * math.pi * k / fold
            cos, sin = math.cos(turn), math.sin(turn)
            chains.append([((p[0] + radius) * cos - p[1] * sin,
                            (p[0] + radius) * sin + p[1] * cos,
                            p[2]) for p in local])
        return chains

    groups = ring(blob(7), 6, 18.0) + ring(blob(11), 3, 5.0)
    lines, serial = [], 1
    for chain_id, chain in zip("ABCDEFGHI", groups):
        for index, (x, y, z) in enumerate(chain):
            lines.append(f"ATOM  {serial:5d}  CA  ALA {chain_id}{index + 1:4d}    "
                         f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           C  ")
            serial += 1
        lines.append(f"TER   {serial:5d}")
        serial += 1
    return "\n".join(lines) + "\nEND\n"


def _a_campaign_dict() -> dict:
    """One campaign, as the server hands it to the panel."""
    from proteincad.agent import Campaign

    with tempfile.TemporaryDirectory() as tmp:
        campaign = Campaign.create(Path(tmp), "design a rotor")
        campaign.state["pending"] = {"call_id": "z", "tool": "submit_design",
                                     "arguments": {}, "why": "costs money", "key": "k"}
        return campaign.to_dict()


def test_panel_is_mounted():
    section("the panel")

    index = (ROOT / "web" / "index.html").read_text()
    check("index.html has an Agent tab", 'data-tab="agent"' in index)
    check("and a panel for it to show", 'id="agent"' in index)

    main = (ROOT / "web" / "src" / "main.js").read_text()
    # A panel that exists and is never mounted is the failure that looks like
    # the feature was never written.
    check("main.js imports the panel", "./ui/agent.js" in main)
    check("and mounts it", "createAgent(app" in main)

    panel = (ROOT / "web" / "src" / "ui" / "agent.js").read_text()
    # The provider line and its Test button sit in their own section rather
    # than inside the setup instructions, so they survive being configured.
    check("the panel has a model section of its own", "function providerSection(" in panel)
    check("and it is mounted", "providerSection(app)" in panel)
    # Shape rather than prefix. The panel now shows `sk-…` and `sk-ant-…` as
    # placeholders in the box a visitor pastes their own key into, so "does
    # the file contain sk-" stopped being the question. What must never be
    # here is something a provider would accept.
    secret = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
    check("the panel holds no credential", not secret.search(panel))
    # Every call it makes has to go through api.js, which is the one place
    # that knows the address and the token.
    check("and reaches the server only through api.js",
          "fetch(" not in panel and "from '../api.js'" in panel)

    # The same, over the agent that runs in the browser. It is the half that
    # handles a real key, so it is the half worth asserting about.
    agent_dir = ROOT / "web" / "src" / "agent"
    sources = sorted(agent_dir.glob("*.js"))
    check("the browser agent ships as its own modules", len(sources) >= 10,
          ", ".join(p.name for p in sources))
    for source in sources:
        body = source.read_text()
        check(f"{source.name} carries no credential", not secret.search(body))
    # Only key.js may touch where a key rests, and only llm.js may send one.
    for source in sources:
        body = source.read_text()
        if source.name in ("key.js", "browser.js"):
            continue
        check(f"{source.name} does not reach into key storage",
              "localStorage" not in body and "sessionStorage" not in body)
    llm_js = (agent_dir / "llm.js").read_text()
    check("the key is sent as a header and never in a URL",
          "Authorization" in llm_js and "x-api-key" in llm_js
          and not re.search(r"[?&](api_?key|key)=", llm_js))
    tools_js = (agent_dir / "tools.js").read_text()
    check("and no tool can read it", "key.js" not in tools_js)
    # The one place a key may go to proteinCAD's own API, and the one file that
    # may name the route. If a tool, the loop or the core could reach it, a
    # prompt could ask for the key back.
    for source in sources:
        body = source.read_text()
        named = "account/keys" in body
        check(f"{source.name} " + ("is the one that names the account route"
                                   if source.name == "hosted.js"
                                   else "does not name the account route"),
              named == (source.name == "hosted.js"))
    # By what a file imports and calls, not by what its comments say: llm.js
    # explains where the key rests, and should be free to name key.js to do it.
    for name in ("tools.js", "core.js", "loop.js", "llm.js"):
        body = (agent_dir / name).read_text()
        check(f"{name} cannot reach the account's keys",
              not re.search(r"from\s+['\"]\./key\.js['\"]", body)
              and not re.search(r"\b(accountKeys|saveKey|forgetKey|promote)\s*\(", body))
    # Campaigns kept with the account follow the same rule as keys, for a
    # different reason: a campaign is what the agent works in, so the agent must
    # not be able to write to the account's copy by any route but the person's.
    # Only hosted.js names the routes, and the agent's own code never imports the
    # mirror -- store.js is handed one, and calls it, without knowing what it is.
    for source in sources:
        body = source.read_text()
        named = bool(re.search(r"account/(campaigns|prefs)", body))
        check(f"{source.name} " + ("is the one that names the campaign routes"
                                   if source.name == "hosted.js"
                                   else "does not name the campaign routes"),
              named == (source.name == "hosted.js"))
    for name in ("tools.js", "core.js", "loop.js", "llm.js", "scans.js"):
        body = (agent_dir / name).read_text() if (agent_dir / name).is_file() else ""
        check(f"{name} cannot reach the mirror",
              not re.search(r"from\s+['\"]\./(sync|hosted)\.js['\"]", body)
              and "accountCampaigns" not in body)
    sync_js = (agent_dir / "sync.js").read_text()
    check("sync.js cannot name a key, a sign-in or the store the keys live in",
          not re.search(r"from\s+['\"]\./key\.js['\"]|account/keys|\.key\.|accountKeys",
                        sync_js))
    # The same list is kept in two places, because each side has to refuse on its
    # own what the other might send. They must not drift.
    api_py = (ROOT / "proteincad" / "cloud_api.py").read_text()
    server_names = re.findall(r'"(proteincad\.[a-z.]+)"',
                              re.search(r"PREF_NAMES\s*=\s*\(([^)]*)\)", api_py).group(1))
    server_prefix = re.findall(r'"(proteincad\.[A-Za-z.]+\.)"',
                               re.search(r"PREF_PREFIXES\s*=\s*\(([^)]*)\)", api_py).group(1))
    page_names = re.findall(r"'(proteincad\.[a-z.]+)'",
                            re.search(r"PREF_NAMES\s*=\s*\[([^\]]*)\]", sync_js).group(1))
    page_prefix = re.findall(r"'(proteincad\.[A-Za-z.]+\.)'",
                             re.search(r"PREF_PREFIXES\s*=\s*\[([^\]]*)\]", sync_js).group(1))
    check("the page and the API agree on which settings travel",
          sorted(server_names) == sorted(page_names) and sorted(server_prefix) == sorted(page_prefix),
          f"{server_names} {server_prefix} / {page_names} {page_prefix}")
    check("and none of them is a key or a sign-in",
          not any(re.search(r"key|token|session|secret|password", name)
                  for name in server_names + server_prefix))
    check("the page and the API agree on how large an object may be",
          re.search(r"MAX_OBJECT_BYTES\s*=\s*25\s*\*\s*1024\s*\*\s*1024", sync_js)
          and re.search(r"MAX_OBJECT_BYTES\s*=\s*25\s*\*\s*1024\s*\*\s*1024", api_py))
    schema_text = (ROOT / "web" / "agent-tools.json").read_text()
    check("and no tool is offered that reads or writes a key",
          not re.search(r"account/keys|\bapi_key\b|\bsave_key\b", schema_text))

    # The prompt and the tool table are generated from the Python, so the
    # hosted agent cannot quietly become a different agent.
    check("the hosted agent is offered the same tools as this one",
          (ROOT / "web" / "agent-tools.json").is_file())
    import subprocess
    fresh = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "export_agent_tools.py"), "--check"],
        capture_output=True, text=True)
    check("and agent-tools.json is current with agent_tools.py",
          fresh.returncode == 0, fresh.stdout.strip()[:70])

    # Which engines the agent is allowed to name, against the catalogue the
    # server validates with. A stale enum here fails nowhere: the model simply
    # never asks for the engine, and a shipped feature reads as unimplemented.
    from proteincad.agent_tools import ENGINE_IDS
    from proteincad.colab_worker import ENGINES
    check("the agent may name every engine this build has",
          ENGINE_IDS == [engine["id"] for engine in ENGINES],
          ", ".join(ENGINE_IDS))
    exported = json.loads((ROOT / "web" / "agent-tools.json").read_text())

    def engine_enum(tool):
        schema = tool.get("parameters") or tool.get("input_schema") or {}
        return ((schema.get("properties") or {}).get("engine") or {}).get("enum")

    listed = [tool for tool in exported.get("tools") or [] if engine_enum(tool)]
    check("and the hosted copy offers the same list, in every tool that takes one",
          listed and all(engine_enum(tool) == ENGINE_IDS for tool in listed),
          ", ".join(f"{tool['name']}={engine_enum(tool)}" for tool in listed))

    app_js = (ROOT / "web" / "src" / "app.js").read_text()
    for method in ("loadAgent", "startCampaign", "refreshCampaign", "decideAgent",
                   "cancelCampaign", "downloadArtifact", "detachCampaign"):
        check(f"App.{method} exists", f"{method}(" in app_js)

    # Bob: the same agent, reachable from the viewport instead of the tab.
    bob = (ROOT / "web" / "src" / "ui" / "bob.js").read_text()
    check("index.html has somewhere for Bob to stand", 'id="bob"' in index)
    check("and it is inside the viewport, beside the structure, not in a panel",
          index.index('id="bob"') > index.index('id="viewport"')
          and index.index('id="bob"') < index.index('id="panel-right"'))
    check("main.js imports Bob", "./ui/bob.js" in main)
    check("and mounts him", "createBob(app" in main)
    check("Bob holds no credential", not secret.search(bob))
    check("and reaches the server only through app.js, like the panel",
          "fetch(" not in bob and "from '../api.js'" not in bob)
    # The whole point of two views of one agent is that they are one agent.
    # A second loop, a second campaign store or a second provider call here
    # would be two agents wearing one name, and the transcripts would differ.
    for forbidden in ("new Agent(", "Campaign.create", "llm.", "Driver("):
        check(f"Bob starts no agent of his own ({forbidden})", forbidden not in bob)
    check("he drives the campaign the panel drives",
          all(call in bob for call in ("app.startCampaign(", "app.sendAgentMessage(",
                                       "app.decideAgent(")))
    # The gate is the reason he exists in this shape: it used to be reachable
    # only from a tab nobody had open.
    check("Bob can answer the gate", "decideAgent(true)" in bob
          and "decideAgent(false" in bob)
    check("and shows himself when one is waiting, however he was left",
          "setOpen(true, { remember: false })" in bob)
    check("a campaign started from Bob still stops to ask",
          "autoApprove: false" in bob, "Bob must not be a way around the gate")

    # Sixteen listeners sit on `structures` -- every panel, the tree, the
    # inspector, the landscape. A bare `for ... handler()` loop meant the
    # first one to throw stopped all the ones registered after it, and those
    # panels just stopped redrawing: sections stuck hidden, options missing,
    # and no error anywhere near the thing that looked broken. It cannot be
    # checked from node, because app.js imports `three`; it is checked in a
    # browser, and asserted here so it cannot quietly go back.
    emit = re.search(r"\n  emit\(event, payload\) \{(.+?)\n  \}", app_js, re.S)
    check("emit survives a listener that throws", bool(emit) and "try {" in emit.group(1),
          "one broken panel must not stop the rest redrawing")
    check("and the failure is still reported rather than swallowed",
          bool(emit) and "console.error" in emit.group(1))

    # The viewer keeps the open campaign's idea of the scene current. Without
    # this the handover is a photograph taken when the campaign started, and
    # anything loaded afterwards is invisible -- so "what am I looking at?"
    # got answered, honestly and uselessly, with "I don't have that".
    check("the viewer pushes the scene to the open campaign", "#pushScene(" in app_js)
    check("and does it when structures change, with their coordinates",
          "this.on('structures', () => this.#pushScene(true))" in app_js)
    check("and when the selection changes, without them",
          "this.on('selection', () => this.#pushScene(false))" in app_js)
    check("through a route both agents serve",
          "/scene`" in app_js and "/scene$/, 'scene'" in
          (ROOT / "web" / "src" / "agent" / "route.js").read_text()
          and '"/api/agent/{campaign_id}/scene"' in (ROOT / "proteincad" / "api.py").read_text())

    # Both agents answer the same routes, so the keys the UI reads have to be
    # on both payloads. The browser one shipped without `pending` -- see the
    # matching check in tools/check_agent.mjs -- and this is the other half.
    reads: set[str] = set()
    for source in (panel, bob, app_js):
        reads.update(re.findall(r"\bcampaign\.([a-z_]+)", source))
    reads.discard("state")        # the agent's own innards, never on the wire
    served = _a_campaign_dict()
    for name in sorted(reads):
        check(f"a campaign from the server carries {name}, which the UI reads",
              name in served)

    # A density map is kept out of `views` because it has no atoms, and both
    # of these counted `views` to decide whether there was a scene at all. So
    # somebody who had loaded a map and nothing else got a disabled checkbox
    # saying nothing was loaded, and a campaign with no scene -- the agent was
    # never told the map existed. Loading a map IS loading something.
    check("a map on its own still counts as a scene to hand over",
          "this.views.length || this.maps.length" in app_js,
          "startCampaign tested views alone")
    check("and the panel offers it rather than greying the box out",
          "app.maps.length" in panel, "the checkbox counted views alone")
    check("the scene describes the maps it is not copying",
          "maps: this.maps.map(" in app_js)
    check("and names them so the agent can open them itself",
          "open_map" in app_js, "a map travels as a name, not as 32 MB of voxels")


def test_campaign_record():
    section("the record")
    from proteincad.agent import Campaign, Agent, BLOCKED, THINKING
    from proteincad.agent_tools import ToolError

    root = Path(tempfile.mkdtemp(prefix="proteincad-record-"))
    try:
        campaign = Campaign.create(root, "design a motor", budget={"turns": 3})
        check("a campaign is a directory", (campaign.dir / "campaign.json").is_file())
        check("with the goal in its log",
              any(e["type"] == "goal" for e in campaign.events()))

        first = campaign.append({"type": "note", "text": "one"})
        second = campaign.append({"type": "note", "text": "two"})
        check("events are numbered in order", (first["seq"], second["seq"]) == (1 + 1, 2 + 1),
              f"{first['seq']}, {second['seq']}")
        check("and `since` returns only what is new",
              [e["text"] for e in campaign.events(since=first["seq"])] == ["two"])

        campaign.write_file("thing.pdb", "ATOM  \n")
        check("a workspace file round-trips", campaign.read_file("thing.pdb") == "ATOM  \n")

        missing = ""
        try:
            campaign.read_file("nope.pdb")
        except ToolError as error:
            missing = str(error)
        check("a missing file says what there is instead", "thing.pdb" in missing,
              missing[:70])

        escaped = ""
        try:
            campaign.read_file("../../../../etc/passwd")
        except ToolError as error:
            escaped = str(error)
        check("nothing escapes the campaign directory", escaped != "", escaped[:60])

        campaign.add_note("finding", "the barrier is 4.2")
        check("a note lands on disk", "the barrier is 4.2" in campaign.notes())
        check("and in the digest the agent reads back",
              "the barrier is 4.2" in json.dumps(campaign.digest()))

        saved = campaign.add_artifact("design.pdb", "ATOM  \nEND\n", {"job": 1})
        check("an artifact has a download path",
              saved["download"] == f"agent/{campaign.state['id']}/artifacts/design.pdb",
              saved["download"])
        check("and is listed on the campaign",
              campaign.state["artifacts"][0]["name"] == "design.pdb")

        # The one that matters: a process that died mid-turn.
        campaign.state["status"] = THINKING
        campaign.save()
        again = Campaign.load(campaign.dir)
        check("a campaign caught mid-turn reopens blocked, not running",
              again.state["status"] == BLOCKED, again.state["error"][:60])
        check("and keeps its event count", again.state["events"] == campaign.state["events"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_budget():
    section("the budget")
    from proteincad.agent import BLOCKED

    # Three turns of nothing but tool calls, against a budget of two.
    script = [{"calls": [{"name": "landscape_backends", "arguments": {}}]} for _ in range(6)]
    harness = Harness(script)
    try:
        campaign = harness.agents.start("keep going forever", budget={"turns": 2})
        harness.wait(campaign)
        check("a campaign stops at its turn budget",
              campaign.state["status"] == BLOCKED and campaign.state["spent"]["turns"] <= 2,
              f"{campaign.state['spent']['turns']} turns, {campaign.state['status']}")
        check("and says the budget is why", "budget" in campaign.state["error"],
              campaign.state["error"][:70])

        harness.agents.raise_budget(campaign, {"turns": 1})
        harness.wait(campaign)
        check("raising it lets the campaign carry on",
              campaign.state["spent"]["turns"] == 3,
              f"{campaign.state['spent']['turns']} turns")
        check("and the raise is counted from here, not from the old limit",
              campaign.state["budget"]["turns"] == 3,
              str(campaign.state["budget"]["turns"]))
    finally:
        harness.close()


def test_empty_search():
    section("a search that finds nothing is an answer")
    import contextlib
    import io
    import urllib.request
    import proteincad.agent_tools as agent_tools
    from proteincad.agent_tools import ToolError

    class Answer(io.BytesIO):
        def __init__(self, body: bytes, status: int = 200):
            super().__init__(body)
            self.status = status

    def serving(body: bytes, status: int = 200):
        @contextlib.contextmanager
        def opener(request, timeout=None):
            yield Answer(body, status)
        return opener

    real = urllib.request.urlopen
    url = agent_tools.RCSB_SEARCH
    try:
        # RCSB answers a query that matches nothing with 204 and no body.
        # urlopen does not raise for 204 -- it only raises for 4xx and 5xx --
        # so this arrived as an empty string, json.loads failed on it, and the
        # tool said "did not return JSON", which reads as a broken service.
        def sent() -> str | dict:
            """The answer, or the refusal -- so a regression reads as a failed
            check rather than killing the run."""
            try:
                return agent_tools._send(urllib.request.Request(url), url)
            except ToolError as error:
                return str(error)

        urllib.request.urlopen = serving(b"", 204)
        check("a 204 with no body is nothing found, not a failure", sent() == {}, str(sent()))
        urllib.request.urlopen = serving(b"   ", 200)
        check("and an empty 200 body is the same situation", sent() == {}, str(sent()))

        urllib.request.urlopen = serving(b"<html>502 Bad Gateway</html>", 200)
        refused = sent()
        check("a non-JSON body is still an error",
              isinstance(refused, str) and "not JSON" in refused, str(refused))
        check("and it does not blame the network",
              isinstance(refused, str) and "cannot reach" not in refused, str(refused))

        # And the tool on top of it reports zero results usefully.
        urllib.request.urlopen = serving(b"", 204)
        context = agent_tools.ToolContext(config=None, jobs=None, scans=None, campaign=None)
        try:
            found = agent_tools.run_tool(context, "search_pdb", {"query": "nothing at all"})
        except ToolError as error:
            found = {"total": -1, "entries": [], "note": f"raised: {error}"}
        check("search_pdb comes back empty rather than raising",
              found["total"] == 0 and found["entries"] == [], found.get("note", "")[:60])
        check("and tells the model the search worked",
              "nothing in the PDB matches" in found.get("note", ""),
              found.get("note", "")[:60])
    finally:
        urllib.request.urlopen = real


def test_current_scene():
    section("what is on screen now")
    from proteincad.agent import Campaign

    scene = {"structures": [{"name": "7CGO", "title": "flagellar motor", "atoms": 90210,
                             "residues": 11400, "representation": "cartoon", "visible": True,
                             "chains": [{"id": "A", "kind": "protein", "residues": 300,
                                         "sequence": "MKV" * 90}]}],
             "maps": [], "selection": []}

    with tempfile.TemporaryDirectory() as tmp:
        import proteincad.agent_tools as agent_tools

        plain = Campaign.create(Path(tmp) / "a", "design something")
        check("a campaign started without the scene is not watched",
              plain.watch_scene(scene)["watching"] is False)
        context = agent_tools.ToolContext(config=None, jobs=None, scans=None, campaign=plain)
        blind = agent_tools.run_tool(context, "current_scene", {})
        check("and current_scene says so rather than claiming nothing is loaded",
              not blind["structures"] and "without it" in blind["why"], blind["why"][:60])
        check("and tells the model what to do instead of asserting an empty screen",
              "do not claim" in blind["how"])

        watched = Campaign.create(Path(tmp) / "b", "make this turn", scene=scene)
        context = agent_tools.ToolContext(config=None, jobs=None, scans=None, campaign=watched)
        seen = agent_tools.run_tool(context, "current_scene", {})
        check("a campaign given the scene can read it back",
              [s["name"] for s in seen["structures"]] == ["7CGO"],
              str([s["name"] for s in seen["structures"]]))
        check("it says the structure is not in the workspace yet",
              seen["structures"][0]["file"] is None)
        check("and leaves the per-chain sequences out",
              "MKVMKV" not in json.dumps(seen), "a scene carries whole sequences")

        # The case that started this: something loaded after the campaign began.
        watched.watch_scene(
            {"structures": [{"name": "2YVB", "title": "lysozyme", "atoms": 1001,
                             "residues": 129, "chains": []}], "maps": [], "selection": []},
            [{"name": "2YVB.pdb", "pdb": "ATOM      1  N   MET A   1       0.000   0.000"
                                         "   0.000  1.00  0.00           N\nEND\n"}])
        seen = agent_tools.run_tool(context, "current_scene", {})
        check("a structure loaded mid-campaign is visible to the agent",
              [s["name"] for s in seen["structures"]] == ["2YVB"],
              str([s["name"] for s in seen["structures"]]))
        check("and the coordinates that came with it are named",
              seen["structures"][0]["file"] == "2YVB.pdb",
              str(seen["structures"][0]["file"]))
        check("and the scene replaces the old one rather than piling up",
              len(seen["structures"]) == 1)

        # The panel polls to_dict every second and a half. The scene is the
        # biggest thing in the state and the panel is the one that sent it.
        check("the scene does not ride along on every poll",
              "scene" not in watched.to_dict(), "to_dict carries the whole scene")
        check("though whether the viewer is shared does, being one bool",
              watched.to_dict().get("watch_scene") is True)


def test_gate():
    section("the approval gate")
    from proteincad.agent import BLOCKED, IDLE

    design = {
        "name": "submit_design",
        "arguments": {"file": "1ubq.pdb", "mode": "binder", "site": "chain A and resi 44-49",
                      "runner": "mock", "num_designs": 1, "length_min": 60,
                      "length_max": 60},
    }
    script = [
        {"calls": [{"name": "open_structure", "arguments": {"pdb_id": "1ubq"}}]},
        {"calls": [design]},
        {"text": "done, the mock run went through"},
    ]
    harness = Harness(script)
    try:
        campaign = harness.agents.start("try a binder on ubiquitin -- mock dry run")
        harness.wait(campaign, seconds=40)
        results = [e for e in campaign.events() if e["type"] == "result"]
        check("a dry run on `mock` is not gated",
              campaign.state["status"] == IDLE and campaign.state["pending"] is None,
              f"{campaign.state['status']}, pending={campaign.state['pending']}")
        check("and it queued a real job",
              any(e["name"] == "submit_design" and e["ok"] for e in results),
              str([e["name"] for e in results]))
        check("which the campaign remembers",
              len(campaign.state["jobs"]) == 1, str(campaign.state["jobs"]))
        check("and the call was recorded as free",
              all(e.get("cost") == "none" for e in campaign.events()
                  if e["type"] == "call" and e["name"] == "submit_design"))
    finally:
        harness.close()

    # The same design, on a runner that costs money.
    paid = dict(design, arguments=dict(design["arguments"], runner="ec2"))
    harness = Harness([
        {"calls": [{"name": "open_structure", "arguments": {"pdb_id": "1ubq"}}]},
        {"calls": [paid]},
        {"text": "queued on the GPU"},
    ])
    try:
        campaign = harness.agents.start("design against ubiquitin on the GPU")
        harness.wait(campaign, until=lambda c: c.state["status"] == BLOCKED, seconds=40)
        pending = campaign.state.get("pending") or {}
        check("a GPU run waits for a human",
              campaign.state["status"] == BLOCKED and pending.get("tool") == "submit_design",
              f"{campaign.state['status']}, {pending.get('tool')}")
        check("and says what it is about to spend money on",
              "billed per second" in (pending.get("why") or ""), (pending.get("why") or "")[:70])
        check("nothing was queued while it waited",
              not campaign.state["jobs"], str(campaign.state["jobs"]))

        harness.agents.decide(campaign, approve=False, why="not today")
        harness.wait(campaign, seconds=40)
        declined = [e for e in campaign.events() if e["type"] == "declined"]
        check("a decline is recorded", len(declined) == 1, str(declined[:1]))
        check("and the model is told, rather than the campaign failing",
              campaign.state["status"] == IDLE, campaign.state["status"])
        sent = harness.provider.requests[-1]
        check("the decline reaches the model as that call's answer",
              any(item.get("type") == "function_call_output"
                  and "declined" in json.dumps(item.get("output", ""))
                  for item in sent.get("input", [])),
              json.dumps(sent.get("input", []))[:90])
    finally:
        harness.close()


def test_stop_check():
    section("a working campaign does not end on its first paragraph")
    from proteincad import agent as agent_module
    from proteincad import llm

    look = {"name": "list_library", "arguments": {}}

    # Seven free calls, then a report that asks leave -- the shape of the 30 Nov
    # stop. At LOW effort, so that the floor on the checked turn is visible.
    harness = Harness([
        *[{"calls": [look]} for _ in range(7)],
        {"text": "The route is blocked. May I use the other protocol instead?"},
        {"text": "Still blocked. If you agree I will go on. May I?"},
        {"text": "Understood. Should I proceed?"},
        {"text": "(the script ran out)"},
    ], PROTEINCAD_AGENT_EFFORT="low")
    try:
        campaign = harness.agents.start("work a hard problem")
        harness.wait(campaign, seconds=40)
        nudges = [e for e in campaign.events() if e["type"] == "nudge"]
        check("asking leave after real work is pushed back, twice and no more",
              len(nudges) == 2 and campaign.state["status"] == agent_module.IDLE,
              f"{len(nudges)} nudges, {campaign.state['status']}")
        check("the first is the stop check and the second says the gate is the veto",
              nudges[0]["prompt"] == agent_module.STOP_CHECK
              and nudges[1]["prompt"] == agent_module.ASKED_AGAIN)
        check("each is written to the record so the person can see it happened",
              all(e["text"].startswith("stop check") for e in nudges), str(nudges[0]["text"]))
        bodies = harness.provider.requests
        sent = [json.dumps(b.get("input", [])) for b in bodies]
        check("the stop check reaches the model as a user message from the harness",
              any("Stop check." in text and "not the person" in text for text in sent))
        efforts = [(b.get("reasoning") or {}).get("effort") for b in bodies]
        check("the turn after a push thinks at full depth, and the others do not",
              efforts == ["low"] * 8 + ["high"] * 2, str(efforts))
        replay = agent_module.Agent(campaign, None, harness.agents.model)._transcript()
        check("and a replay of the record carries the nudges",
              sum(1 for item in replay
                  if item.get("role") == "user"
                  and "not the person" in json.dumps(item.get("content", ""))) == 2)

        harness.agents.message(campaign, "go on")
        # The message wakes the campaign; let that turn finish before the stand-in
        # is closed under it, or the thread dies on a reset connection and the
        # output fills with a traceback that is the test's, not the product's.
        harness.wait(campaign, seconds=20)
        check("a person's message starts the count again, and one answer ends it",
              campaign.state["exchange"] == {"calls": 0, "pushes": 0}
              and campaign.state["status"] == agent_module.IDLE,
              str(campaign.state["exchange"]))
    finally:
        harness.close()

    # A short exchange is a conversation, not a campaign.
    harness = Harness([{"calls": [look]}, {"calls": [look]},
                       {"text": "That is the answer. Want me to look further?"}])
    try:
        campaign = harness.agents.start("what is in the library?")
        harness.wait(campaign, seconds=20)
        check("two calls and a question is left alone",
              not [e for e in campaign.events() if e["type"] == "nudge"]
              and campaign.state["status"] == agent_module.IDLE)
    finally:
        harness.close()

    # Done is allowed to be done: one check, a one-line answer, finished.
    harness = Harness([*[{"calls": [look]} for _ in range(6)],
                       {"text": "Every gate passed; the files are saved."},
                       {"text": "Stands."}])
    try:
        campaign = harness.agents.start("finish the thing")
        harness.wait(campaign, seconds=30)
        nudges = [e for e in campaign.events() if e["type"] == "nudge"]
        check("a finished campaign costs one extra turn and is then finished",
              len(nudges) == 1 and campaign.state["spent"]["turns"] == 8
              and campaign.state["status"] == agent_module.IDLE,
              f"{len(nudges)} nudges, {campaign.state['spent']['turns']} turns")
    finally:
        harness.close()

    check("the default reasoning effort is high, not medium",
          llm.DEFAULT_EFFORT == "high", llm.DEFAULT_EFFORT)
    check("an effort floor only ever raises",
          llm.at_least("low", "high") == "high" and llm.at_least("high", "low") == "high"
          and llm.at_least("none", "") == "none" and llm.at_least("low", "bogus") == "low")


def test_approval_runs_it():
    section("approving it")
    from proteincad.agent import BLOCKED, IDLE

    # `ec2` is not a runner on this harness, so approval is what gets it as far
    # as the spec builder -- which is the behaviour under test: the gate is
    # checked before the tool, not after.
    paid = {"name": "submit_design",
            "arguments": {"file": "1ubq.pdb", "mode": "binder",
                          "site": "chain A and resi 44-49", "runner": "ec2"}}
    harness = Harness([
        {"calls": [{"name": "open_structure", "arguments": {"pdb_id": "1ubq"}}]},
        {"calls": [paid]},
        {"text": "the runner is not configured here"},
    ])
    try:
        campaign = harness.agents.start("design on the GPU")
        harness.wait(campaign, until=lambda c: c.state["status"] == BLOCKED, seconds=40)
        harness.agents.decide(campaign, approve=True)
        harness.wait(campaign, seconds=40)
        results = [e for e in campaign.events()
                   if e["type"] == "result" and e["name"] == "submit_design"]
        check("approval is remembered", campaign.state["approved"],
              str(len(campaign.state["approved"])))
        check("and the tool actually runs", len(results) == 1, str(len(results)))
        check("a refusal from the tool is an answer, not a crash",
              campaign.state["status"] == IDLE
              and "no runner called" in json.dumps(results[0]["result"]),
              json.dumps(results[0]["result"])[:80])
    finally:
        harness.close()


def test_auto_approve():
    section("auto-approve")
    from proteincad.agent import IDLE

    harness = Harness([
        {"calls": [{"name": "gpu_start", "arguments": {}}]},
        {"text": "there is no machine here"},
    ])
    try:
        campaign = harness.agents.start("warm the GPU", auto_approve=True)
        harness.wait(campaign, seconds=30)
        check("an auto-approved campaign does not stop to ask",
              campaign.state["status"] == IDLE and campaign.state["pending"] is None,
              campaign.state["status"])
        check("and it is still charged for the attempt",
              campaign.state["spent"]["tool_calls"] == 1,
              str(campaign.state["spent"]["tool_calls"]))
        # There is no machine on this harness, so the call failed. GPU spend is
        # counted for work that started, which is the number a person reads as
        # "runs I am paying for".
        check("but not for GPU work that never started",
              campaign.state["spent"]["gpu_jobs"] == 0,
              str(campaign.state["spent"]["gpu_jobs"]))
        check("and the gate was recorded as a money call either way",
              any(e.get("cost") == "gpu" for e in campaign.events()
                  if e["type"] == "call"))
    finally:
        harness.close()


def test_replay():
    section("replaying the record")
    from proteincad.agent import Agent, Campaign
    from proteincad import llm

    harness = Harness([
        {"calls": [{"name": "landscape_backends", "arguments": {}}]},
        {"text": "geometric is available"},
    ])
    try:
        campaign = harness.agents.start("what can you score with")
        harness.wait(campaign, seconds=30)

        agent = Agent(campaign, harness.context, harness.agents.model)
        items = agent._transcript()
        kinds = [item.get("type") for item in items]
        check("the log replays into model input", items and kinds[0] == "message",
              str(kinds))
        calls = [i for i in items if i.get("type") == "function_call"]
        outputs = [i for i in items if i.get("type") == "function_call_output"]
        check("every call in the replay has an answer",
              len(calls) == len(outputs) == 1 and calls[0]["call_id"] == outputs[0]["call_id"],
              f"{len(calls)} calls, {len(outputs)} outputs")
        check("no coordinates are replayed", "ATOM  " not in json.dumps(items))

        # Now the case this exists for: the provider forgets the thread.
        harness.provider.fail_next_thread = True
        harness.agents.message(campaign, "and which would you use?")
        harness.wait(campaign, seconds=30)
        check("an expired thread is replayed rather than failed",
              campaign.state["status"] == "idle", campaign.state["status"])
        check("and the campaign says so in its log",
              any("replaying" in (e.get("text") or "") for e in campaign.events()))
        replayed = harness.provider.requests[-1]
        check("the replay carried the whole conversation",
              len(replayed.get("input", [])) >= 4
              and not replayed.get("previous_response_id"),
              f"{len(replayed.get('input', []))} items")
    finally:
        harness.close()


def test_tool_errors():
    section("when a tool refuses")
    from proteincad.agent import IDLE

    harness = Harness([
        {"calls": [
            {"name": "open_structure", "arguments": {}},
            {"name": "nonexistent_tool", "arguments": {}},
            {"name": "inspect_site", "arguments": {"file": "../../etc/passwd",
                                                   "site": "all"}},
            {"name": "make_backbone", "arguments": {"length": 9999}},
        ]},
        {"text": "all four were refused"},
    ])
    try:
        campaign = harness.agents.start("try some bad calls")
        harness.wait(campaign, seconds=30)
        results = {e["name"]: e for e in campaign.events() if e["type"] == "result"}
        check("every bad call gets an answer", len(results) == 4, str(sorted(results)))
        check("none of them is marked ok", not any(e["ok"] for e in results.values()))
        check("an unknown tool is named as such",
              "no tool called" in json.dumps(results["nonexistent_tool"]["result"]))
        check("a path is refused before it is opened",
              "not a usable file name" in json.dumps(results["inspect_site"]["result"]),
              json.dumps(results["inspect_site"]["result"])[:70])
        check("and the campaign carries on regardless",
              campaign.state["status"] == IDLE, campaign.state["status"])
        # The budget has to bound attempts: a model that has found a call it
        # can get wrong will make it again, and a counter that moved only on
        # success would let it do that until the tokens ran out.
        check("a refused call still costs a tool call against the budget",
              campaign.state["spent"]["tool_calls"] == 4,
              f"{campaign.state['spent']['tool_calls']} counted of 4 calls")
    finally:
        harness.close()


def test_truncated():
    section("a model turn that ran out")
    from proteincad.agent import BLOCKED

    harness = Harness([{"text": "I was about to say", "status": "incomplete",
                        "incomplete_details": {"reason": "max_output_tokens"}}])
    try:
        campaign = harness.agents.start("say something long")
        harness.wait(campaign, seconds=30)
        check("a truncated reply is not treated as the answer",
              campaign.state["status"] == BLOCKED, campaign.state["status"])
        check("and says why", "max_output_tokens" in campaign.state["error"],
              campaign.state["error"][:70])
    finally:
        harness.close()


def test_cancel():
    section("the kill switch")
    from proteincad.agent import CANCELLED

    harness = Harness([
        {"calls": [{"name": "wait_for", "arguments": {"job": 1, "seconds": 60}}]},
        {"text": "stopped"},
    ])
    try:
        campaign = harness.agents.start("wait for a job that does not exist")
        harness.wait(campaign, seconds=30)
        harness.agents.cancel(campaign)
        check("cancelling sets the state", campaign.state["status"] == CANCELLED)
        check("and the agent sees it", campaign.cancelled)
        harness.agents.message(campaign, "carry on")
        check("saying something restarts it",
              campaign.state["status"] != CANCELLED, campaign.state["status"])
    finally:
        harness.close()


def test_delete_campaign():
    """A person can delete a campaign, and nothing but that campaign goes.

    There was no way to: the folder under `data/agents/` was the only copy and
    the only remedy was `rm -r` on an id. The two things worth getting right are
    the ones that lose data -- deleting one that is still being written, which
    puts half of it back, and deleting more than was asked.
    """
    section("a campaign can be deleted")
    import threading
    from proteincad.api import DEFAULT, Request, ApiError
    from proteincad.agent_tools import ToolError

    harness = Harness([{"text": "idle"}] * 4)
    try:
        def call(method, path, body=None):
            request = Request(method=method, path=path, query={},
                              body=json.dumps(body).encode() if body is not None else b"",
                              context=harness.context)
            return DEFAULT.dispatch(request)

        def status_of(method, path, body=None):
            try:
                call(method, path, body)
            except ApiError as error:
                return error.status, str(error)
            return 200, ""

        keep = harness.agents.start("a campaign that stays -- mock dry run")
        harness.wait(keep, seconds=30)
        keep.write_file("stays.pdb", "ATOM\n")
        keep.add_artifact("stays_result.pdb", "ATOM\n", {"note": "kept"})
        gone = harness.agents.start("a campaign that goes -- mock dry run")
        harness.wait(gone, seconds=30)
        gone.write_file("ring.pdb", "ATOM\n")
        gone.write_file("ring2.pdb", "ATOM\n")
        gone.add_artifact("ring_result.pdb", "ATOM\n", {"note": "diagnostic"})
        gone.add_note("lesson", "the pore closes at 8 A")
        folder = harness.agents.dir / gone.state["id"]
        other = harness.agents.dir / keep.state["id"]

        # while a thread is behind it, nothing is removed
        release = threading.Event()
        worker = threading.Thread(target=release.wait, daemon=True)
        worker.start()
        harness.agents.threads[gone.state["id"]] = worker
        code, why = status_of("POST", f"/api/agent/{gone.state['id']}/delete")
        check("a campaign that is working is refused, with a way forward",
              code == 400 and "stop it first" in why.lower(), f"{code} {why}")
        check("and nothing was removed", folder.is_dir() and (folder / "campaign.json").is_file())
        release.set()
        worker.join()
        harness.agents.threads.pop(gone.state["id"], None)

        answer = json.loads(call("POST", f"/api/agent/{gone.state['id']}/delete").body)
        check("deleting says what went", answer["deleted"] == gone.state["id"]
              and answer["results"] == 1 and answer["files"] == 2 and answer["notes"] == 1,
              json.dumps(answer))
        check("the folder is gone", not folder.exists())
        listed = [row["id"] for row in harness.agents.list()]
        check("it is no longer listed, and the other still is",
              gone.state["id"] not in listed and keep.state["id"] in listed, str(listed))
        check("asking for it is a 404, and so is saying something to it",
              status_of("GET", f"/api/agent/{gone.state['id']}")[0] == 404
              and status_of("POST", f"/api/agent/{gone.state['id']}/message",
                            {"text": "hi"})[0] == 404)
        check("deleting it twice is a 404, not a crash",
              status_of("POST", f"/api/agent/{gone.state['id']}/delete")[0] == 404)
        check("the other campaign is untouched",
              (other / "files" / "stays.pdb").is_file()
              and (other / "artifacts" / "stays_result.pdb").is_file())

        # the agent cannot reach it: no tool deletes, and what was deleted is not
        # offered by the earlier-campaign tools afterwards
        from proteincad import agent_tools
        wipers = [name for name in agent_tools.TOOLS
                  if any(word in name for word in ("delete", "forget", "remove_campaign"))]
        check("there is no agent tool that deletes a campaign", not wipers, str(wipers))
        third = harness.agents.start("what did the others do -- mock dry run")
        harness.wait(third, seconds=30)
        context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=third, note=third.add_note)
        offered = [row["campaign"] for row in
                   agent_tools.run_tool(context, "list_campaigns", {})["campaigns"]]
        check("an earlier-campaign listing no longer offers the deleted one",
              gone.state["id"] not in offered and keep.state["id"] in offered, str(offered))
        refusal = _raises(lambda: agent_tools.run_tool(
            context, "read_record", {"campaign": gone.state["id"]}))
        check("and reading it by id says there is no such campaign",
              isinstance(refusal, ToolError), repr(refusal)[:90])

        # an id that is not a campaign folder is not removed, whatever it points at
        trap = harness.dir / "not-a-campaign"
        trap.mkdir()
        (trap / "campaign.json").write_text("{}")
        link = harness.agents.dir / "feedfacefeedface"
        link.symlink_to(trap)
        from proteincad.agent import Campaign
        linked = Campaign(link, {"id": "feedfacefeedface"})
        error = _raises(lambda: harness.agents.delete(linked))
        check("a link in the store is refused, and what it pointed at survives",
              isinstance(error, ToolError) and (trap / "campaign.json").is_file(), repr(error))
        link.unlink()

        # a status left behind by a stopped server is not a reason to keep it for ever
        stale = harness.agents.start("left thinking by a crash -- mock dry run")
        harness.wait(stale, seconds=30)
        stale.state["status"] = "thinking"
        stale.save()
        check("a stale 'thinking' with nobody behind it can be deleted",
              json.loads(call("POST", f"/api/agent/{stale.state['id']}/delete").body)["deleted"]
              == stale.state["id"])
    finally:
        harness.close()


def test_api_routes():
    section("the routes")
    from proteincad.api import DEFAULT, Request, ApiError

    harness = Harness([{"text": "hello"}])
    try:
        def call(method, path, body=None, query=None):
            request = Request(method=method, path=path, query=query or {},
                              body=json.dumps(body).encode() if body is not None else b"",
                              context=harness.context)
            return DEFAULT.dispatch(request)

        status = json.loads(call("GET", "/api/agent").body)
        check("GET /api/agent reports the agent", status["configured"] is True,
              f"model {status['provider']['model']}")
        check("and never leaks the key", "sk-test" not in json.dumps(status))
        check("and lists the tools with their costs",
              any(t["name"] == "submit_design" and t["cost"] == "gpu"
                  for t in status["tools"]))

        checked = json.loads(call("POST", "/api/agent/check").body)
        check("POST /api/agent/check asks the provider", checked.get("ok") is True)

        # The panel shows the model and offers Test the connection in every
        # state, so the status has to carry the provider whether or not a key
        # was found. It used to be that a configured agent hid the whole
        # section, which left no way to re-test a connection that had started
        # failing and no way to see which model was being paid for.
        # The environment as well as the loaded key: asking the agent about
        # itself re-reads the key, so that somebody who has just written one
        # can reload the page instead of restarting the server.
        saved_key = harness.agents.model._key
        saved_env = os.environ.pop("PROTEINCAD_OPENAI_KEY", None)
        try:
            harness.agents.model._key = ""
            bare = json.loads(call("GET", "/api/agent").body)
        finally:
            harness.agents.model._key = saved_key
            if saved_env is not None:
                os.environ["PROTEINCAD_OPENAI_KEY"] = saved_env
        check("the status carries the model even with no key",
              bare["configured"] is False and bare["provider"]["model"] == "gpt-5.1",
              json.dumps(bare["provider"])[:80])
        check("and says what the agent is missing", "PROTEINCAD_OPENAI_KEY" in bare["why"])
        check("and still reports whether the structural tools are there",
              "available" in bare["structural_tools"])

        started = json.loads(call("POST", "/api/agent", {"goal": "a tiny goal"}).body)
        campaign_id = started["id"]
        check("POST /api/agent starts a campaign", len(campaign_id) == 16, campaign_id)

        campaign = harness.agents.get(campaign_id)
        harness.wait(campaign, seconds=30)

        state = json.loads(call("GET", f"/api/agent/{campaign_id}", query={"since": "0"}).body)
        check("GET /api/agent/{id} returns the log", state["log"], str(len(state["log"])))
        tail = json.loads(call("GET", f"/api/agent/{campaign_id}",
                               query={"since": str(state["events"])}).body)
        check("and `since` is a cursor", tail["log"] == [], str(tail["log"]))

        campaign.add_artifact("out.pdb", "ATOM  \nEND\n", {})
        served = call("GET", f"/api/agent/{campaign_id}/artifacts/out.pdb")
        check("an artifact downloads", b"ATOM" in served.body
              and "attachment" in served.headers.get("Content-Disposition", ""))

        for bad in ("../../../etc/passwd", "..", "sub/file.pdb"):
            raised = 0
            try:
                call("GET", f"/api/agent/{campaign_id}/artifacts/{bad}")
            except ApiError as error:
                raised = error.status
            check(f"artifact path {bad!r} is refused", raised in (400, 404), str(raised))

        # Choosing a model. A preference, so it is remembered; configuration
        # still wins, and says so rather than letting a click appear to work.
        before = json.loads(call("GET", "/api/agent").body)
        check("the model menu is empty until the provider has been asked",
              before["models"] == [] or "gpt-5.1" in before["models"],
              str(before["models"]))
        call("POST", "/api/agent/check")
        listed = json.loads(call("GET", "/api/agent").body)
        check("testing the connection fills the menu", "gpt-5.1" in listed["models"],
              str(listed["models"][:4]))

        # The harness pins the model through the environment, which is itself
        # the first thing to check: configuration wins over a click.
        pinned = json.loads(call("GET", "/api/agent").body)
        check("a model named in the environment is reported as pinned",
              pinned["model_pinned"] is True)
        refused = 0
        try:
            call("POST", "/api/agent/model", {"model": "gpt-4.1"})
        except ApiError as error:
            refused = error.status
        check("and cannot be changed from the panel", refused == 400, str(refused))

        # Unpinned, it is an ordinary preference.
        saved_model = os.environ.pop("PROTEINCAD_AGENT_MODEL", None)
        try:
            switched = json.loads(call("POST", "/api/agent/model",
                                       {"model": "gpt-4.1"}).body)
            check("without that variable the model can be changed",
                  switched["provider"]["model"] == "gpt-4.1",
                  switched["provider"]["model"])
            check("and it is written down for next time",
                  json.loads((harness.agents.dir / "settings.json").read_text())["model"]
                  == "gpt-4.1")

            for bad in ("", "   ", "a model with spaces", "x" * 200):
                rejected = 0
                try:
                    call("POST", "/api/agent/model", {"model": bad})
                except ApiError as error:
                    rejected = error.status
                check(f"model {bad[:18]!r} is refused", rejected == 400, str(rejected))

            # A stored thread belongs to the model that made it.
            campaign.state["response_id"] = "resp_from_the_old_model"
            harness.agents.set_model("gpt-5.1")
            check("switching clears a stored thread the old model owned",
                  campaign.state["response_id"] == "",
                  repr(campaign.state["response_id"]))
        finally:
            if saved_model is not None:
                os.environ["PROTEINCAD_AGENT_MODEL"] = saved_model

        missing = 0
        try:
            call("GET", "/api/agent/deadbeefdeadbeef")
        except ApiError as error:
            missing = error.status
        check("an unknown campaign is a 404", missing == 404, str(missing))

        bad_start = 0
        try:
            call("POST", "/api/agent", {"goal": "   "})
        except ApiError as error:
            bad_start = error.status
        check("an empty goal is a 400", bad_start == 400, str(bad_start))
    finally:
        harness.close()


def test_tool_catalogue():
    section("the tool catalogue")
    from proteincad import agent_tools

    schemas = agent_tools.schemas()
    check("every tool has a schema", len(schemas) == len(agent_tools.TOOLS))
    for entry in schemas:
        if not check(f"{entry['name']} declares an object of properties",
                     entry["parameters"].get("type") == "object"
                     and isinstance(entry["parameters"].get("properties"), dict)):
            break
    else:
        pass
    missing = [e["name"] for e in schemas if not e["description"].strip()]
    check("every tool is described to the model", not missing, str(missing))
    long_enough = [e["name"] for e in schemas if len(e["description"]) < 40]
    check("and described in more than a few words", not long_enough, str(long_enough))

    required = {e["name"]: e["parameters"].get("required", []) for e in schemas}
    # A protocol, and nothing else. `symmetry` and `monomer` design from
    # nothing, so insisting on a file here would make the de novo protocols
    # unreachable; whether one is needed is the builder's call, per protocol.
    check("submit_design requires a protocol and nothing else",
          set(required["submit_design"]) == {"mode"}, str(required["submit_design"]))
    check("and its file argument says when it can be left out",
          "design from nothing" in schemas_by_name(schemas)["submit_design"]
          ["parameters"]["properties"]["file"]["description"])

    costs = {name: entry["cost"] for name, entry in agent_tools.TOOLS.items()}
    # `cpu_start` is in this set and does not reach a GPU, which is the point
    # of the set: it starts an instance that bills by the second, and the gate
    # is about spending rather than about hardware. Its approval sentence is
    # the one that has to be honest about the trade -- cheaper an hour than a
    # card, dearer per site scored -- and tools/check_agent.mjs asserts that.
    # The exception that proves the gate: `cpu_start` is marked as spending,
    # and on a copy running on somebody's own computer it refuses *above* the
    # gate -- there is no second fleet here and never will be, so asking
    # somebody to approve it would be teaching them to approve without
    # reading. Hosted, where one may really exist, it is gated like the rest.
    class NoMachines:
        runners = {}

    class NoConfig:
        runner = "mock"

    refused = ""
    try:
        agent_tools.run_tool(
            agent_tools.ToolContext(config=NoConfig(), jobs=NoMachines(), scans=None,
                                    campaign=None, approved=set()),
            "cpu_start", {})
    except agent_tools.ToolError as error:
        refused = str(error)
    except agent_tools.NeedsApproval:
        refused = "asked for approval"
    check("cpu_start refuses here rather than asking to spend on a machine that is absent",
          "PLACER runs here" in refused, refused[:70])

    check("exactly the money-spending tools stop for approval",
          {name for name, cost in costs.items() if cost == "gpu"}
          == {"submit_design", "fold_design", "gpu_start", "cpu_start", "score_site",
              "predict_structure", "dock_structures", "link_lobes"},
          str(sorted(name for name, cost in costs.items() if cost == "gpu")))
    check("a scan is marked as costing this machine's CPU",
          costs["scan_landscape"] == "cpu")

    # The gate has to agree with what actually runs, or it asks about one job
    # and starts another.
    class FakeConfig:
        runner = "ec2"

    class FakeJobs:
        def get(self, job_id):
            return None

    context = agent_tools.ToolContext(config=FakeConfig(), jobs=FakeJobs(), scans=None,
                                      campaign=None)
    check("a design with no runner named follows the server's default",
          agent_tools.cost_of(context, "submit_design", {}) == "gpu")
    check("and `mock` is free whatever the default is",
          agent_tools.cost_of(context, "submit_design", {"runner": "mock"}) == "none")
    check("an approval is for one request, not for the tool",
          agent_tools.approval_key("submit_design", {"num_designs": 1})
          != agent_tools.approval_key("submit_design", {"num_designs": 8}))

    # ---------------------------------------------------------- score_site
    #
    # Stage three is the one tool here whose cost depends on something other
    # than which runner was named: PLACER runs locally and free, so a
    # deployment that has it must not stop the campaign for an approval about
    # GPU time nobody will be billed for. Checked because the gate and the
    # submission read the runner through two different functions, and they
    # have to agree.
    class Jobs:
        def __init__(self, names):
            self.names = list(names)

        def runner_names(self):
            return list(self.names)

        def get(self, job_id):
            return None

    def scoring(names, args=None):
        ctx = agent_tools.ToolContext(config=FakeConfig(), jobs=Jobs(names),
                                      scans=None, campaign=None)
        return agent_tools.cost_of(ctx, "score_site", args or {})

    check("scoring a site on a GPU runner costs money",
          scoring(["ec2", "mock"]) == "gpu", scoring(["ec2", "mock"]))
    check("but it is free when PLACER is installed on this machine",
          scoring(["ec2", "placer", "mock"]) == "none",
          scoring(["ec2", "placer", "mock"]))
    check("and free when `placer` is asked for by name",
          scoring(["ec2", "mock"], {"runner": "placer"}) == "none")
    check("and free on mock, like every other tool",
          scoring(["ec2", "mock"], {"runner": "mock"}) == "none")
    check("the approval sentence counts models, not designs",
          "models of the site" in agent_tools._why_approval(
              "score_site", {"samples": 80}),
          agent_tools._why_approval("score_site", {"samples": 80}))

    _score = schemas_by_name(schemas)["score_site"]
    check("the tool says PLACER cannot dock a new molecule",
          "CANNOT DOCK" in _score["description"])
    check("and says what to do when the pocket is empty instead",
          "score the side chains instead" in _score["description"])
    check("and that a bare backbone is refused, with the way out",
          "BARE BACKBONE" in _score["description"]
          and "fold_design" in _score["description"])
    check("and how to read a prmsd, since that is the whole answer",
          "2.0 is" in _score["description"]
          and "4.0" in _score["description"])
    check("neither residue nor ligand is required, because either will do",
          not _score["parameters"].get("required"),
          str(_score["parameters"].get("required")))

    # ------------------------------------------- stage three inside stage two
    #
    # The same question asked as part of a fold rather than after it. The
    # argument names are what matters: the browser agent hand-writes its own
    # copy of these (web/src/agent/tools.js), and a key spelled differently on
    # one side is a setting that silently does nothing on that side.
    _fold = schemas_by_name(schemas)["fold_design"]
    _props = _fold["parameters"]["properties"]
    check("fold_design can score the site of each design it makes",
          {"score_site", "score_residue", "score_ligand", "score_samples"} <= set(_props),
          ", ".join(sorted(k for k in _props if k.startswith("score"))))
    check("and says why that is not the same question as the fold check",
          "says nothing whatsoever about side chains" in _fold["description"],
          _fold["description"][-200:])
    check("and tells the model how to read what comes back",
          "site_prmsd" in _fold["description"] and "2.0" in _fold["description"])
    check("and that it needs no second approval, so it is not avoided as a cost",
          "no second approval" in _fold["description"])

    # A multi-state design cannot score a site: the states are tied into one
    # file, so the site is in it several times over in several conformations.
    # Refused by name rather than scored as though the file were a structure.
    ctx = agent_tools.ToolContext(config=FakeConfig(), jobs=Jobs(["ec2"]),
                                  scans=None, campaign=None)
    # Through `run_tool`, not through the body: the gate is in front of the
    # body, so a refusal only the body makes is a person being asked to
    # approve GPU time for a job that cannot run. That is what this caught.
    asked = ""
    try:
        agent_tools.run_tool(ctx, "fold_design", {
            "states": [{"file": "a.pdb"}, {"file": "b.pdb"}], "score_site": True})
    except agent_tools.NeedsApproval as stop:
        asked = f"asked for approval instead: {stop}"
    except Exception as error:
        asked = str(error)
    check("a multi-state design refuses to score a site, with the reason",
          "several conformations at once" in asked, asked[:120])
    check("and the refusal comes before the approval, since it cannot run either way",
          "asked for approval" not in asked, asked[:60])


def test_every_tool_runs():
    """Call each tool once, for real, and see that it answers.

    A tool that raises something other than a ToolError is a crash the model
    cannot read and the campaign has to absorb. This is the cheapest guard
    against one: it does not check the answers -- other tests do that -- only
    that asking the question is survivable.
    """
    section("every tool answers")
    from proteincad import agent_tools
    from proteincad.agent_tools import ToolError

    harness = Harness([{"text": "idle"}])
    try:
        campaign = harness.agents.start("exercise the tools -- mock dry run")
        harness.wait(campaign, seconds=30)
        context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=campaign,
            approved=set(), note=campaign.add_note)

        agent_tools.run_tool(context, "open_structure", {"pdb_id": "1ubq"})

        # Arguments that are reasonable for each tool. Ones that reach the
        # network, or that would spend money, are not called here.
        plausible = {
            "open_structure": {"file": "1ubq.pdb"},
            "inspect_site": {"file": "1ubq.pdb", "site": "chain A"},
            "measure_structure": {"file": "1ubq.pdb"},
            "crop_structure": {"file": "1ubq.pdb", "site": "chain A and resi 44-49"},
            # Ubiquitin has no ligand, so this is a refusal that names what it does
            # have -- an answer, which is what this loop asks for.
            "strip_ligand": {"file": "1ubq.pdb", "ligand": "CA"},
            "sequence_identity": {"file_a": "1ubq.pdb", "file_b": "1ubq.pdb"},
            "make_backbone": {"length": 24},
            "design_catalogue": {},
            "rfd3_guide": {"topic": "rotor"},
            "dock_guide": {"topic": "reading"},
            "current_scene": {},
            "build_spec": {"file": "1ubq.pdb", "mode": "binder",
                           "site": "chain A and resi 44-49"},
            "job_status": {"job": 1},
            "list_jobs": {},
            "cancel_job": {"job": 1},
            "wait_for": {"job": 1, "seconds": 5},
            "save_result": {"job": 1},
            "assemble_complex": {"job": 1},
            "gpu_status": {},
            "gpu_stop": {},
            "assembly_axis": {"file": "1ubq.pdb"},
            "scan_status": {"scan": "0123abcd"},
            "landscape_backends": {},
            "record_note": {"text": "a note", "kind": "note"},
            "read_record": {},
            "list_library": {},
            "list_campaigns": {},
            "scan_landscape": {"file": "1ubq.pdb", "rotor": "A", "axle": "B"},
            "make_ring": {"file": "1ubq.pdb", "repeat": "A", "copies": 4},
            "place": {"file": "1ubq.pdb", "move": "A", "turn": 30},
            # Ubiquitin has no ion in it, so metal_site refuses and place_ion
            # puts one in: both are answers, which is what this loop asks for.
            "metal_site": {"file": "1ubq.pdb", "ion": "CA"},
            "place_ion": {"file": "1ubq.pdb", "ion": "CA",
                          "at": "resi 44,48 and name O"},
            "membrane": {"file": "1ubq.pdb"},
            "symmetry_axis": {"file": "1ubq.pdb"},
            "pore_profile": {"file": "1ubq.pdb"},
            "normal_modes": {"file": "1ubq.pdb", "modes": 2},
            "find_placement": {"file": "1ubq.pdb", "move": "A"},
            "site_competition": {"file": "1ubq.pdb", "core": "chain A and resi 1-70",
                                 "latch": "chain A and resi 71-76"},
            "compare_states": {"file": "1ubq.pdb", "open_file": "1ubq.pdb",
                               "hold_still": "chain A and resi 1-70"},
            # One structure standing in for both states and both conditions, so
            # this only asks whether the tool runs and answers; that the reply
            # calls two names for one structure not-two-states, and scores the
            # worse state rather than the better one, is checked against a real
            # hinge in tools/check_agent.mjs.
            "switch_evidence": {
                "states": [{"name": "closed", "file": "1ubq.pdb"},
                           {"name": "open", "file": "1ubq.pdb"}],
                "predictions": [{"condition": "holo", "expect": "closed",
                                 "file": "1ubq.pdb"}],
            },
            # Ubiquitin has no ion in it and no second state, so this is the
            # refusal that says the bound state must hold the metal -- an
            # answer, which is what this loop asks for. The arithmetic runs on
            # a real pair in test_headless and on a synthetic hinge in
            # tools/check.mjs.
            "coupling_plan": {
                "states": [{"name": "closed", "file": "1ubq.pdb"},
                           {"name": "open", "file": "1ubq.pdb"}],
                "predictions": [{"condition": "zinc", "expect": "closed",
                                 "file": "1ubq.pdb"},
                                {"condition": "apo", "expect": "open",
                                 "file": "1ubq.pdb"}],
                "ion": "ZN", "across": "resi 1-40", "hold_still": "resi 1-40",
                "r0": 54, "reach": 10, "kd_tolerance_fold": 3,
            },
            "stereochemistry": {"file": "1ubq.pdb",
                                "interface": {"between": "resi 1-40",
                                              "and": "resi 41-76"}},
            "residue_geometry": {"file": "1ubq.pdb", "limit": 10},
            "measure_interface": {"file": "1ubq.pdb", "between": "A", "and": "A"},
            "merge_structures": {"parts": [{"file": "1ubq.pdb"},
                                           {"file": "1ubq.pdb", "shift": [40, 0, 0]}]},
            # A dry run, so nothing is submitted; ubiquitin stands in for both lobes
            # and is refused for overlapping itself, which is an answer.
            "link_lobes": {"lobes": [{"file": "1ubq.pdb"}, {"file": "1ubq.pdb"}],
                           "dry_run": True},
            # By file rather than by emdb_id: fetching one would reach the EBI,
            # and a readable refusal for a map that is not here is a fine
            # answer to this question. The real map is exercised separately.
            "open_map": {"file": "not_here.map"},
        }

        # `place_ion` through the real tool rather than the pipe: the loop
        # below exercises its refusal, which returns no file, so the half that
        # writes one is checked here. Ubiquitin has no calcium site in it --
        # every pair of donors there is refused -- so this is a point beside
        # the protein, which is a placement and not a site.
        try:
            written = agent_tools.run_tool(context, "place_ion",
                                           {"file": "1ubq.pdb", "ion": "ZN",
                                            "position": [60, 30, 18]})
        except ToolError as error:
            # A refusal here is the failed check: a host that dropped
            # `position` would otherwise end the suite rather than report it.
            written = {"verdict": f"refused: {error}"}
        check("place_ion writes a workspace file, named after the ion",
              written.get("file") == "1ubq-zn.pdb"
              and context.campaign.file_path("1ubq-zn.pdb").is_file(),
              str(written.get("file")))
        check("and says the ion is coordinated by nothing, rather than leaving it to be read",
              written.get("donors_within", {}).get("count") == 0
              and "NOTHING coordinates it" in written.get("verdict", ""),
              written.get("verdict", "")[:70])
        made = (context.campaign.read_file("1ubq-zn.pdb")
                if context.campaign.file_path("1ubq-zn.pdb").is_file() else "")
        check("the file it wrote is the structure plus one HETATM record",
              made.count("HETATM") == 1
              and made.count("ATOM  ")
                  == context.campaign.read_file("1ubq.pdb").count("ATOM  "),
              f"{made.count('HETATM')} HETATM, {made.count('ATOM  ')} ATOM")

        # `strip_ligand` and `sequence_identity` through the real tools. The same
        # file tools/check_agent.mjs uses, because these two exist in both agents
        # and must say the same things: the name a copy gets, the lines it keeps,
        # and what it refuses.
        _cam = (Path(__file__).parent / "fixtures" / "calmodulin-1cll.pdb").read_text()
        context.campaign.write_file("cam.pdb", _cam)

        def _atoms(text, record="ATOM  "):
            return [line for line in text.split("\n") if line.startswith(record)]

        try:
            stripped = agent_tools.run_tool(context, "strip_ligand",
                                            {"file": "cam.pdb", "ligand": "CA"})
        except ToolError as error:
            stripped = {"refused": str(error)}
        holo = (context.campaign.read_file(stripped["file"])
                if stripped.get("file") and context.campaign.file_path(stripped["file"]).is_file()
                else "")
        check("strip_ligand names the copy for what is missing, as the browser agent does",
              stripped.get("file") == "cam-no-ca.pdb" and stripped.get("from") == "cam.pdb",
              str(stripped.get("file") or stripped.get("refused")))
        check("it removed the four calciums and kept every ATOM line, alternate conformers too",
              len(stripped.get("removed", [])) == 4
              and _atoms(holo) == _atoms(_cam) and len(_atoms(holo)) == 1133,
              f"{len(_atoms(holo))} ATOM lines")
        check("and the reply says the polymer was compared, and how many records",
              stripped.get("polymer", {}).get("unchanged") is True
              and stripped.get("polymer", {}).get("atom_records") == 1133,
              str(stripped.get("polymer")))
        check("the ethanol and the waters it was not asked about are untouched",
              [l for l in _atoms(_cam, "HETATM") if l[17:20].strip() != "CA"]
              == _atoms(holo, "HETATM"), str(stripped.get("still_in_it")))
        for label, arguments, wanted in (
                ("a polymer name", {"file": "cam.pdb", "ligand": "ASP"}, "part of the polymer"),
                ("a ligand that is not there", {"file": "cam.pdb", "ligand": "ZN"}, "no ligand `ZN`"),
                ("a spelling it cannot read", {"file": "cam.pdb", "ligand": "A149"}, "A-CA-149"),
                ("no ligand named", {"file": "cam.pdb"}, "Nothing is removed that was not named"),
                ("its own source's name", {"file": "cam.pdb", "ligand": "CA", "name": "cam.pdb"},
                 "file this copy is made from")):
            try:
                agent_tools.run_tool(context, "strip_ligand", arguments)
                said = "(it ran)"
            except ToolError as error:
                said = str(error)
            check(f"strip_ligand refuses {label}", wanted in said, said[:90])
        check("and the source file is as it was", context.campaign.read_file("cam.pdb") == _cam)

        _same = agent_tools.run_tool(context, "sequence_identity",
                                     {"file_a": "cam.pdb", "file_b": "cam-no-ca.pdb"})
        check("a holo and the apo made from it share every position",
              _same.get("identity") == 1 and _same.get("aligned") == 144, str(_same.get("identity")))
        _mutant = "\n".join(
            (line[:17] + "ALA" + line[20:]
             if line.startswith("ATOM  ") and line[22:26].strip() == "18" else line)
            for line in _cam.split("\n"))
        context.campaign.write_file("mutant.pdb", _mutant)
        _point = agent_tools.run_tool(context, "sequence_identity",
                                      {"file_a": "cam.pdb", "file_b": "mutant.pdb"})
        _diff = (_point.get("chains") or [{}])[0].get("differences") or []
        check("one residue changed is 143 of 144, and the reply names where",
              _point.get("identical") == 143 and len(_diff) == 1 and _diff[0].get("at") == "A18",
              str(_diff))

        for name, entry in agent_tools.TOOLS.items():
            if name in ("search_pdb",):            # would reach the RCSB
                continue
            if entry["cost"] == "gpu":             # tested through the gate
                continue
            arguments = plausible.get(name)
            if arguments is None:
                check(f"{name} has arguments to test with", False, "add it to `plausible`")
                continue
            try:
                result = agent_tools.run_tool(context, name, arguments)
                check(f"{name} answers", isinstance(result, dict),
                      type(result).__name__)
            except ToolError as error:
                # A refusal is a fine answer -- there is no job 1 here, and no
                # such scan -- as long as it says something a model can act on.
                check(f"{name} refuses readably", len(str(error)) > 10,
                      str(error)[:60])
            except Exception as error:
                check(f"{name} does not crash", False,
                      f"{type(error).__name__}: {error}")

        # The catalogue is the first thing an agent reads, so look at it.
        brief = agent_tools.run_tool(context, "design_catalogue", {})
        engines = {entry["id"] for entry in brief["engines"]}
        check("the catalogue lists every engine",
              engines == {"rfdiffusion", "esm3", "proteina", "rfdiffusion_aa",
                          "rfdiffusion3"},
              str(sorted(engines)))
        from proteincad import agent as agent_module, colab_worker as cw_module
        full = agent_tools.run_tool(context, "design_catalogue", {"engine": "rfdiffusion3"})
        check("an engine too big to send whole says its settings are names only",
              "names only" in full.get("settings_note", "") and len(full["protocols"]) == 11
              and set(full["settings"][0]) == {"key", "label", "group"})
        for _mode in [m["id"] for m in full["protocols"]]:
            one = agent_tools.run_tool(context, "design_catalogue",
                                       {"engine": "rfdiffusion3", "mode": _mode})
            size = len(json.dumps(one))
            check(f"and {_mode} in full fits in a reply, so nothing is cut off the end",
                  size < agent_module.MAX_RESULT_CHARS and all("help" in o for o in one["settings"]),
                  f"{size} of {agent_module.MAX_RESULT_CHARS}")
        for _topic in agent_tools.RFD3_TOPICS:
            check(f"the manual's {_topic} section is there and fits",
                  200 < len(agent_tools.run_tool(context, "rfd3_guide",
                                                 {"topic": _topic})["text"]) < 8000)
        _guide = (Path(__file__).resolve().parent.parent / "web" / "rfd3-guide.md").read_text()
        _keys = {o["key"] for o in cw_module.RFD3_OPTIONS}
        check("every setting the manual names in code is one this engine has",
              not {w for w in re.findall(r"`([a-z]+[A-Z]\w+)`", _guide)} - _keys,
              str({w for w in re.findall(r"`([a-z]+[A-Z]\w+)`", _guide)} - _keys))
        check("and every protocol it names is one it has",
              {m["id"] for m in cw_module.RFD3_MODES} <= set(agent_tools.RFD3_TOPICS),
              str({m["id"] for m in cw_module.RFD3_MODES} - set(agent_tools.RFD3_TOPICS)))
        _ligand = agent_tools.rfd3_sections()["ligand"].lower()
        check("the manual's ligand section says it keeps no protein, and what to use instead",
              "keeps none of the protein" in _ligand and "`enzyme`" in _ligand
              and "`motif`" in _ligand)
        check("and its recipe for an ion and its donors is a job the validator accepts",
              "an ion and its donors" in _guide and 'mode="enzyme"' in _guide
              and "fixedAtoms" in _guide)
        check("every metric it explains is one a design can carry",
              {m["key"] for m in cw_module.RFD3_METRICS} <= set(re.findall(r"`(\w+)`", _guide)),
              str({m["key"] for m in cw_module.RFD3_METRICS}
                  - set(re.findall(r"`(\w+)`", _guide))))
        try:
            agent_tools.run_tool(context, "rfd3_guide", {"topic": "x"})
            check("a wrong topic lists the right ones", False)
        except ToolError as error:
            check("a wrong topic lists the right ones", "overview" in str(error))
        check("a ring around an axle is free when it runs on this machine",
              agent_tools.cost_of(context, "submit_design",
                                  {"mode": "rotor", "runner": "rfd3"}) == "none")
        check("and is not when it runs on somebody's card",
              agent_tools.cost_of(context, "submit_design",
                                  {"mode": "rotor", "runner": "cloud"}) == "gpu")
        check("with every protocol and what it needs",
              all(mode.get("needs", {}).get("target")
                  for entry in brief["engines"] for mode in entry["protocols"]),
              str(sum(len(e["protocols"]) for e in brief["engines"])) + " protocols")
        # The engine is only usable if its one refusable setting arrives with
        # its choices and the reason attached. A bare enum would have the agent
        # try `best-of-n`, get refused, and try the next one.
        proteina = agent_tools.run_tool(context, "design_catalogue",
                                        {"engine": "proteina", "mode": "binder"})
        _search = next((s for s in proteina["settings"] if s["key"] == "search"), None)
        check("a Proteina protocol comes back with its own settings",
              _search is not None,
              ", ".join(s["key"] for s in proteina["settings"]))
        check("the search choices are listed, with the one that works first",
              _search and _search["choices"][0] == "single-pass",
              str(_search and _search.get("choices")))
        check("and the reason the rest cannot run travels with them",
              _search and "AF2" in _search["help"])
        check("and which runners this deployment has",
              brief["runners"] == ["mock"], str(brief["runners"]))

        # Named, it narrows to that protocol's own settings rather than all 44.
        binder = agent_tools.run_tool(context, "design_catalogue",
                                      {"engine": "rfdiffusion", "mode": "binder"})
        everything = agent_tools.run_tool(context, "design_catalogue",
                                          {"engine": "rfdiffusion"})
        check("naming a protocol narrows the settings to it",
              0 < len(binder["settings"]) < len(everything["settings"]),
              f"{len(binder['settings'])} of {len(everything['settings'])}")
        check("and a protocol that does not exist is refused",
              _refused(lambda: agent_tools.run_tool(context, "design_catalogue",
                                                    {"mode": "nonsense"})))

        _check_measuring_a_ring(agent_tools, context)
    finally:
        harness.close()


def _ring_pdb(fold: int, radius: float, lift: float = 0.0) -> str:
    """A Cn ring of identical subunits, numbered straight through its chains.

    Numbered that way on purpose: it is how RFdiffusion writes a symmetric
    assembly, so it is the shape these tools actually meet.
    """
    import math
    lines, serial, seq = [], 1, 0
    # `radius` is where the subunit's inner face sits, so it is also the pore.
    local = [(0.0, 0.0, -6.0), (0.0, 2.5, -2.0), (1.5, 0.0, 2.0),
             (0.0, -2.5, 6.0), (2.5, 1.0, 0.0)]
    for copy in range(fold):
        angle = math.radians(copy * 360.0 / fold)
        chain = "ABCDEFGHIJKL"[copy]
        for x, y, z in local:
            seq += 1
            px = (radius + x) * math.cos(angle) - y * math.sin(angle)
            py = (radius + x) * math.sin(angle) + y * math.cos(angle)
            lines.append(f"ATOM  {serial:5d}  CA  GLY {chain}{seq:4d}    "
                         f"{px:8.3f}{py:8.3f}{z + lift:8.3f}  1.00  0.00           C  ")
            serial += 1
        lines.append(f"TER   {serial:5d}")
        serial += 1
    return "\n".join(lines) + "\nEND\n"


def _check_measuring_a_ring(agent_tools, context):
    """The tools a lone ring is measured with, on a ring whose answers are known.

    Every one of these was asked for by an agent that had hit the wall without
    them: it had a C4 backbone in hand and no way to ask whether the symmetry
    was real, whether anything could pass down the middle, or how close the
    neighbouring subunits came.
    """
    section("measuring a ring that has nothing through it")

    # Radius 5 puts neighbouring subunits within reach of each other and
    # opposite ones well out of it, which is the shape a real ring has.
    context.campaign.write_file("ring4.pdb", _ring_pdb(4, 5.0))
    context.campaign.write_file("rod.pdb", _ring_pdb(1, 0.0))

    found = agent_tools.run_tool(context, "symmetry_axis", {"file": "ring4.pdb"})
    check("a lone ring is measured as the Cn it is",
          found["fold"] == 4 and found["measured"], f"C{found['fold']}")
    check("about an axis its own symmetry chose",
          abs(abs(found["axis"]["direction"][2]) - 1) < 1e-6 and found["axis_spread"] < 0.01,
          str(found["axis"]["direction"]))
    check("and the subunits come back evenly spaced",
          found["angles_between_chains"] == [90, 90, 90],
          str(found["angles_between_chains"]))

    # The call that used to refuse. Naming the whole ring as the rotor left the
    # guess to invent an axle out of the same chains.
    both = agent_tools.run_tool(context, "assembly_axis",
                                {"file": "ring4.pdb", "rotor": ["A", "B", "C", "D"]})
    check("naming the whole ring to assembly_axis measures it instead of refusing",
          both.get("fold") == 4, str(both.get("why", ""))[:60])

    hole = agent_tools.run_tool(context, "pore_profile", {"file": "ring4.pdb"})
    check("the pore down a ring is measured, not guessed",
          hole["open_diameter"] > 0, str(hole["open_diameter"]))
    wide = agent_tools.run_tool(context, "pore_profile",
                                {"file": "ring4.pdb", "chains": ["A", "B", "C", "D"]})
    check("and naming the chains that form the wall gives the same answer",
          wide["open_diameter"] == hole["open_diameter"])
    tight = agent_tools.run_tool(context, "symmetry_axis", {"file": "rod.pdb"})
    check("one chain has no symmetry to measure, and says so rather than claiming one",
          tight["fold"] == 1 and not tight["measured"], str(tight["fold"]))

    near = agent_tools.run_tool(context, "measure_interface",
                                {"file": "ring4.pdb", "between": "A", "and": "B"})
    far = agent_tools.run_tool(context, "measure_interface",
                               {"file": "ring4.pdb", "between": "A", "and": "C"})
    check("neighbouring subunits are measured, not matched against nothing",
          near["closest_approach"] is not None and near["closest_approach"] < 8,
          str(near["closest_approach"]))
    # The question `inspect_site` answered with "nothing matches". Here the
    # absence of contact is reported as the finding it is.
    check("and opposite ones come back as not touching, which is the finding",
          far["closest_approach"] is None and "do not touch" in far["verdict"],
          far["verdict"][:70])
    check("a near miss is graded as one, not promoted to an interface",
          near["verdict"].startswith("barely in contact"), near["verdict"][:70])
    check("a chain cannot be on both sides of an interface",
          _refused(lambda: agent_tools.run_tool(
              context, "measure_interface",
              {"file": "ring4.pdb", "between": "A", "and": "A"})))

    where = agent_tools.run_tool(context, "residue_geometry",
                                 {"file": "ring4.pdb", "chains": ["A"]})
    check("per-residue geometry reports every residue of the chain asked for",
          where["residues"] == 5, str(where["residues"]))
    check("measured about the whole ring's axis, not the one chain's",
          where["axis_from"] == ["A", "B", "C", "D"], str(where["axis_from"]))
    check("and the pore lining is the smallest radius",
          where["radius"]["min"] < where["radius"]["max"],
          f"{where['radius']['min']}..{where['radius']['max']}")

    # `parts` is `per_chain` for a selection, and every mode says which way it
    # turns. Both go through the tool's own schema and out of the shared JS.
    _modes = agent_tools.run_tool(context, "normal_modes", {
        "file": "ring4.pdb", "modes": 2, "parts": ["A", "resi 1-5"]})
    check("normal_modes takes `parts` and reports each, per mode, under what it was read as",
          [p["part"] for p in _modes["parts"]] == ["chain A", "resi 1-5"]
          and all(set(m["per_part"]) == {"chain A", "resi 1-5"} for m in _modes["modes"]),
          str(_modes.get("parts")))
    check("and each mode has where it pivots and about which axis, or null",
          all("pivot_centroid" in m and "hinge_axis" in m for m in _modes["modes"]),
          str([m["hinge_axis"] for m in _modes["modes"]]))
    check("and the tool's schema offers `parts` to the agent",
          "parts" in next(s for s in agent_tools.schemas()
                          if s["name"] == "normal_modes")["parameters"]["properties"])

    # A hinge inside one chain: two lobes and a pivot, named on the chain as it is.
    # The Python tool, the node core and the browser tool must say the same words.
    _hinge_schema = next(s for s in agent_tools.schemas()
                         if s["name"] == "normal_modes")["parameters"]["properties"]["hinge"]
    check("the tool's schema offers `hinge`, with fixed, moving and pivot required",
          _hinge_schema["required"] == ["fixed", "moving", "pivot"]
          and {"fixed", "moving", "pivot", "axis", "share"} <= set(_hinge_schema["properties"]),
          str(_hinge_schema["required"]))
    context.campaign.write_file(
        "calmodulin.pdb", (ROOT / "tools" / "fixtures" / "calmodulin-1cll.pdb").read_text())
    _swing = {"fixed": "resi 1-75", "moving": "resi 82-146", "pivot": "resi 76-81"}
    _hinged = agent_tools.run_tool(context, "normal_modes", {
        "file": "calmodulin.pdb", "modes": 6, "iterations": 140, "hinge": _swing})
    _h = _hinged["hinge"]
    check("a hinge named as three selections comes back with each mode's lobes and axis",
          _hinged["nodes"] == 144 and _hinged["chains"] == ["A"] and _h["converged"]
          and len(_h["modes"]) == 6 and _h["fixed"]["nodes"] == 72 and _h["moving"]["nodes"] == 65
          and all(m["turn"] is None or len(m["turn"]["direction"]) == 3 for m in _h["modes"]),
          f"{_hinged['nodes']} nodes, {len(_h['modes'])} modes")
    check("counter-rotating by default, with the drift taken out before the overlap",
          _h["requested_motion"]["moving"] == 0.5 and _h["requested_motion"]["fixed"] == -0.5
          and 0 < _h["requested"]["rigid_share"] < 1,
          str(_h["requested"]["rigid_share"]))
    check("and the best mode holds the turn, which singles the axis out against the typical one",
          _h["requested"]["best_mode_overlap"] > 0.95
          and _h["requested"]["best_mode_overlap"]
          - _h["requested"]["typical_axis"]["best_mode_overlap"] > 0.1,
          str(_h["requested"]))
    check("the same call without `hinge` has no hinge block",
          "hinge" not in agent_tools.run_tool(context, "normal_modes", {
              "file": "calmodulin.pdb", "modes": 2}))
    _overlapping = ""
    try:
        agent_tools.run_tool(context, "normal_modes", {
            "file": "calmodulin.pdb", "hinge": {**_swing, "moving": "resi 70-146"}})
    except agent_tools.ToolError as error:
        _overlapping = str(error)
    check("overlapping lobes are refused through the Python tool, with how many residues",
          bool(re.search(r"share \d+ residues", _overlapping)), _overlapping[:90])

    joined = agent_tools.run_tool(context, "merge_structures", {
        "parts": [{"file": "ring4.pdb"},
                  {"file": "rod.pdb", "shift": [0, 0, 60]}],
        "name": "merged.pdb"})
    check("two files merge into one, keeping every atom",
          joined["atoms"] == 25, str(joined["atoms"]))
    check("and the second part is renamed off the first's chain ids",
          joined["parts"][1]["became"] == ["E"], str(joined["parts"][1]["became"]))
    check("a merge that does not overlap says it fits",
          joined["fit"]["fits"] and joined["fit"]["clashes"] == 0,
          joined["fit"]["verdict"][:60])
    crashed = agent_tools.run_tool(context, "merge_structures", {
        "parts": [{"file": "ring4.pdb"}, {"file": "ring4.pdb"}],
        "name": "crashed.pdb"})
    check("and one laid on top of itself says it does not",
          not crashed["fit"]["fits"] and crashed["fit"]["clashes"] > 0,
          crashed["fit"]["verdict"][:60])
    check("merging needs two parts to be a merge",
          _refused(lambda: agent_tools.run_tool(
              context, "merge_structures", {"parts": [{"file": "ring4.pdb"}]})))

    # Whether two parts of one design are two lobes, asked of the one backbone.
    # The test is the shared JS, so the answer and the refusals are the same
    # words in both agents; this checks they travel through the Python tool.
    def _blob(z0):
        return [(i * 4 - 6, j * 4 - 6, z0 + k * 4)
                for i in range(4) for j in range(4) for k in range(4)]

    def _pdb(points):
        return "".join(
            f"ATOM  {n + 1:5d}  CA  ALA A{n + 1:4d}    {x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           C  \n"
            for n, (x, y, z) in enumerate(points)) + "END\n"

    _link = [(0.0, 0.0, -34.0 + i * 5) for i in range(6)]
    context.campaign.write_file("two.pdb", _pdb(_blob(-50) + _link + _blob(0)))
    context.campaign.write_file("bundle.pdb", _pdb(_blob(0)))
    _apart = agent_tools.run_tool(context, "measure_structure", {
        "file": "two.pdb", "split": "resi 1-64", "against": "resi 71-134"})
    check("measure_structure with split and against says two lobes, linker left out",
          _apart["architecture"]["separate"] is True
          and _apart["architecture"]["other_residues"] == 64, str(_apart.get("architecture")))
    _cut = agent_tools.run_tool(context, "measure_structure",
                                {"file": "bundle.pdb", "split": "resi 1-32"})
    check("and one body when the two sides are one bundle",
          _cut["architecture"]["separate"] is False
          and "one body" in _cut["architecture"]["reads_as"], _cut["architecture"]["reads_as"][:50])
    check("with no split the reply carries no architecture",
          "architecture" not in agent_tools.run_tool(context, "measure_structure",
                                                     {"file": "two.pdb"}))
    _wrong = ""
    try:
        agent_tools.run_tool(context, "measure_structure", {"file": "two.pdb", "against": "resi 1-5"})
    except Exception as error:  # a ToolError, carrying the shared refusal
        _wrong = str(error)
    check("against without split is refused in the shared words", "needs `split`" in _wrong, _wrong[:70])
    _props = next(s for s in agent_tools.schemas()
                  if s["name"] == "measure_structure")["parameters"]["properties"]
    check("and the schema offers both to the agent", "split" in _props and "against" in _props)

    # Two lobes designed apart are two chains; written as one, a linker can be
    # diffused between them. The tool carries the letter through to the shared JS.
    def _lobe(first, last):
        return "".join(
            f"ATOM  {(i - first) * 4 + k + 1:5d}  {name:<3} ALA A{i:4d}    "
            f"{(i - first) * 3.8 + dx:8.3f}{dy:8.3f}{0.0:8.3f}  1.00  0.00           {name[0]}  \n"
            for i in range(first, last + 1)
            for k, (name, dx, dy) in enumerate([("N", 0.0, 0.0), ("CA", 1.0, 0.3),
                                                ("C", 2.0, 0.0), ("O", 2.2, 1.1)])) + "END\n"
    context.campaign.write_file("lobe1.pdb", _lobe(1, 74))
    context.campaign.write_file("lobe2.pdb", _lobe(1, 66))
    one = agent_tools.run_tool(context, "merge_structures", {
        "parts": [{"file": "lobe1.pdb", "as_chain": "A"},
                  {"file": "lobe2.pdb", "as_chain": "A", "shift": [0, 0, 40]}],
        "name": "one-chain.pdb"})
    check("as_chain writes two files as one chain and says how it numbered them",
          one["chains"]["A"]["ranges"] == ["A1-74", "A101-166"]
          and [p["became"] for p in one["parts"]] == [["A"], ["A"]], str(one.get("chains")))
    check("and gives the contig that diffuses a linker across the room",
          one["linker_contig_example"] == "A1-74/12-12/A101-166", str(one.get("linker_contig_example")))
    written = context.campaign.read_file("one-chain.pdb")
    check("the file has the one chain, in one stretch",
          {line[21] for line in written.splitlines() if line.startswith("ATOM")} == {"A"}
          and written.count("\nTER") == 1, str(written.count("\nTER")))
    two = agent_tools.run_tool(context, "merge_structures", {
        "parts": [{"file": "lobe1.pdb"}, {"file": "lobe2.pdb", "shift": [0, 0, 40]}],
        "name": "two-chains.pdb"})
    check("without as_chain they stay two chains and the reply has no `chains`",
          [p["became"] for p in two["parts"]] == [["A"], ["B"]] and "chains" not in two,
          str([p["became"] for p in two["parts"]]))
    check("a chain name that is not one letter is refused, in the shared words",
          _refused(lambda: agent_tools.run_tool(context, "merge_structures", {
              "parts": [{"file": "lobe1.pdb", "as_chain": "AB"}, {"file": "lobe2.pdb"}]})))


def schemas_by_name(schemas) -> dict:
    return {entry["name"]: entry for entry in schemas}


def _refused(call) -> bool:
    from proteincad.agent_tools import ToolError
    try:
        call()
    except ToolError:
        return True
    return False


class FakeDeployment:
    """A stand-in for the hosted proteinCAD, and for Cognito beside it.

    Both halves, because the interesting failures are in the join: a token
    that has expired, a spec that names a runner the far end does not have, a
    design that comes back as a signed link rather than as bytes.
    """

    PDB = ("ATOM      1  CA  GLY A   1       0.000   0.000   0.000  1.00  0.00"
           "           C\nEND\n")

    def __init__(self):
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorised(self):
                if self.headers.get("Authorization", "").startswith("Bearer "):
                    return True
                self._json(401, {"error": "Unauthorized"})
                return False

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path.endswith("/oauth2/token"):
                    if b"refresh_token=good" not in raw:
                        return self._json(400, {"error": "invalid_grant",
                                                "error_description": "Refresh Token has expired"})
                    return self._json(200, {"id_token": _id_token(), "expires_in": 3600})
                if not self._authorised():
                    return None
                if self.path.endswith("/design"):
                    provider.submitted = json.loads(raw)
                    return self._json(200, {"id": "abc-123", "status": "running",
                                            "progress": 0, "total": 1, "designs": []})
                return self._json(404, {"error": "no such route"})

            def do_GET(self):
                if self.path == "/signed/blob":
                    body = provider.PDB.encode()
                    # No Authorization expected here: the signature is the
                    # authorisation, and sending a bearer token as well is what
                    # S3 rejects.
                    provider.signed_had_auth = bool(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.send_header("Content-Type", "chemical/x-pdb")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                if not self._authorised():
                    return None
                if self.path.endswith("/designs/0"):
                    return self._json(200, {"url": f"{provider.base}/signed/blob",
                                            "name": "design_1"})
                if "/jobs/" in self.path:
                    return self._json(200, {
                        "id": "abc-123", "status": "done", "progress": 1, "total": 1,
                        "stage": "folding", "designs": [
                            {"name": "design_1", "metrics": {"plddt": 88.2}, "atoms": 1}]})
                return self._json(404, {"error": "no such route"})

        self.submitted = None
        self.signed_had_auth = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _id_token(email: str = "you@example.com") -> str:
    import base64
    body = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).rstrip(b"=")
    return f"header.{body.decode()}.signature"


def test_rotor_not_binder():
    """A binder is not a motor, and the tools have to say so.

    Written against a real failure: a campaign designed one chain against a
    target, called it a rotor, scanned it about an arbitrary axis, and reported
    minima that were two chains interpenetrating at two hundred atom pairs.
    Every number in that report came from a tool. The tools were not wrong --
    `assembly_axis` said "no ring symmetry here" four times -- but nothing
    stopped the scan, and there was no way to build the ring that was missing.
    """
    section("a rotor, not a binder")
    from proteincad import agent_tools, headless, mock_design
    from proteincad.agent_tools import ToolError

    ready, _ = headless.available()
    if not ready:
        print("       skipping: needs node")
        return

    harness = Harness([{"text": "idle"}])
    try:
        campaign = harness.agents.start("rotor test -- mock dry run")
        harness.wait(campaign, seconds=30)
        context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=campaign, note=campaign.add_note)
        run = lambda name, args: agent_tools.run_tool(context, name, args)  # noqa: E731

        # One subunit docked against an axle: a binder complex, the shape a
        # design pipeline actually produces.
        campaign.write_file("pair.pdb", _binder_on_axle())

        refused = ""
        try:
            run("scan_landscape", {"file": "pair.pdb", "rotor": ["B"], "axle": ["A"]})
        except ToolError as error:
            refused = str(error)
        check("scanning a C1-on-C1 pair as a motor is refused",
              "arbitrary line" in refused, refused[:70])
        check("and the refusal says how to fix it", "make_ring" in refused)

        forced = run("scan_landscape", {"file": "pair.pdb", "rotor": ["B"], "axle": ["A"],
                                        "step": 90, "force": True})
        check("but it can still be forced, for somebody who means it",
              bool(forced.get("scan")), str(forced.get("status")))

        ring = run("make_ring", {"file": "pair.pdb", "repeat": ["B"], "keep": ["A"],
                                 "copies": 6, "name": "ring6.pdb"})
        check("a subunit can be turned into a ring",
              ring["copies"] == 6 and len(ring["rotor_chains"]) == 6,
              str(ring["rotor_chains"]))
        check("the axle is kept once", ring["axle_chains"] == ["A"],
              str(ring["axle_chains"]))
        check("and the ring is built about the axle's axis",
              "axle" in ring["axis"]["source"], ring["axis"]["source"])

        measured = run("assembly_axis", {"file": "ring6.pdb",
                                         "rotor": ring["rotor_chains"],
                                         "axle": ring["axle_chains"]})
        check("which makes it a rotor the geometry agrees with",
              measured["rotor_fold"] == 6 and measured["axis_measured"] is True,
              f"C{measured['rotor_fold']}, measured={measured['axis_measured']}")
        check("and the landscape it has is now a rotation",
              measured["landscape"] == "rotation", measured.get("verdict", "")[:60])
        check("with a period the symmetry fixes",
              abs(measured["expected_period"] - 60.0) < 1e-6,
              str(measured["expected_period"]))

        started = run("scan_landscape", {"file": "ring6.pdb",
                                         "rotor": ring["rotor_chains"],
                                         "axle": ring["axle_chains"], "step": 90})
        check("so the scan is accepted without forcing", bool(started.get("scan")))

        # Whether the copies fit is the design decision, and guessing it wrong
        # is how a ring that looks right becomes nothing in a force field.
        crowded = run("make_ring", {"file": "pair.pdb", "repeat": ["B"], "keep": ["A"],
                                    "copies": 40, "name": "ring40.pdb"})
        check("too many copies is reported as not fitting",
              crowded["fit"]["fits"] is False, crowded["fit"]["verdict"][:70])
        check("and a sane symmetry as fitting",
              ring["fit"]["fits"] is True, ring["fit"]["verdict"][:70])

        for bad, why in (({"copies": 1}, "one copy is not a ring"),
                         ({"copies": 999}, "a 999-fold ring is not a thing")):
            rejected = ""
            try:
                run("make_ring", {"file": "pair.pdb", "repeat": ["B"], "keep": ["A"], **bad})
            except ToolError as error:
                rejected = str(error)
            check(f"{why} is refused", "between 2 and 60" in rejected, rejected[:60])

        same = ""
        try:
            run("make_ring", {"file": "pair.pdb", "repeat": ["A"], "keep": ["A"],
                              "copies": 4})
        except ToolError as error:
            same = str(error)
        check("a chain cannot be both repeated and kept", "cannot be both" in same,
              same[:60])

        # The ring has to be publishable, or it is a structure that exists,
        # is correct, and that nobody but the agent can reach. This is the
        # failure that made a working campaign read as having done nothing.
        saved = run("save_result", {"file": "ring6.pdb", "name": "rotor-c6.pdb",
                                    "note": "the C6 rotor"})
        check("a file the agent built can be published",
              saved["artifact"] == "rotor-c6.pdb" and saved["download"].endswith(
                  "/artifacts/rotor-c6.pdb"), saved["download"])
        check("and it lands in the campaign's results",
              any(a["name"] == "rotor-c6.pdb" for a in campaign.state["artifacts"]))
        check("the workspace is listed too, so nothing it builds is invisible",
              {"pair.pdb", "ring6.pdb"} <= {f["name"] for f in campaign.list_files()},
              str(sorted(f["name"] for f in campaign.list_files())))

        nothing = ""
        try:
            run("save_result", {})
        except ToolError as error:
            nothing = str(error)
        # The loop has to close on what the agent built, not only on what a GPU
        # returned. Stage two took a `job` and nothing else, so a ring assembled
        # here could never be given a sequence -- the one structure worth
        # folding was the one structure stage two would not accept.
        folded = run("fold_design", {"file": "ring6.pdb", "chains": ["B", "C", "D"],
                                     "tie": True, "runner": "mock", "num_designs": 2})
        check("a ring the agent assembled can be taken on to a sequence",
              folded.get("designing") == ["B", "C", "D"], str(folded.get("designing")))
        check("and its copies are tied, so they share one sequence",
              folded.get("tied") == ["B", "C", "D"], str(folded.get("tied")))
        kept = context.jobs.get(folded["job"]).spec["complex"]["binderChains"]
        check("the axle is not among the chains being designed",
              "A" not in kept, str(kept))

        # The new arguments, through the tool and a real queue: what the agent
        # says is what is in the spec the worker will read.
        named = run("fold_design", {"file": "ring6.pdb", "chains": ["B", "C", "D"], "tie": True,
                                    "runner": "mock", "num_designs": 2, "sequencer": "ligandmpnn",
                                    "noise": 0.2, "side_chain_context": True})
        said = context.jobs.get(named["job"]).spec["run"]
        check("a sequencer, a noise and side-chain context reach the queued spec",
              said.get("sequencer") == "ligandmpnn" and said.get("noise") == 0.2
              and said.get("sideChains") is True, str({k: said.get(k) for k in
                                                       ("sequencer", "noise", "sideChains")}))
        check("and the reply says which, so nobody has to fetch the spec to find out",
              named.get("sequencer") == "ligandmpnn" and named.get("noise") == 0.2)
        left = context.jobs.get(folded["job"]).spec["run"]
        check("a job that said nothing carries none of them, as before",
              not ({"sequencer", "noise", "sideChains"} & set(left)), str(sorted(left)))
        clash = _raises(lambda: run("fold_design", {
            "file": "ring6.pdb", "chains": ["B"], "runner": "mock", "sequencer": "proteinmpnn",
            "noise": 0.1}))
        check("LigandMPNN's settings beside ProteinMPNN are a sentence the agent can act on",
              isinstance(clash, ToolError) and "settings of LigandMPNN" in str(clash), str(clash)[:90])
        words = _raises(lambda: run("fold_design", {
            "file": "ring6.pdb", "chains": ["B"], "runner": "mock", "noise": "quiet"}))
        check("and a noise that is not a number says so",
              isinstance(words, ToolError) and "angstroms" in str(words), str(words)[:80])

        refused = ""
        try:
            run("fold_design", {"file": "ring6.pdb", "chains": ["Z"], "runner": "mock"})
        except ToolError as error:
            refused = str(error)
        check("folding a chain that is not there says which chains are",
              "has no chain Z" in refused and "A, B" in refused, refused[:80])

        check("saving nothing in particular is refused", "say what to save" in nothing,
              nothing[:60])

        # The exact shape of the failure that ended a real campaign, run
        # through the real tool layer: a campaign asked for a protein, so the
        # placeholder in the workspace is not a backbone it may design onto,
        # and the mock job it came from is not a result it may publish.
        from proteincad.agent_tools import _looks_placeholder
        was = campaign.state["goal"]
        campaign.state["goal"] = "design a brand new de novo protein motor"
        strict = context
        strictly = run

        mock_pdb = mock_design.to_pdb(
            mock_design.helical_bundle(24, seed=3), chain_id="B",
            title="proteinCAD placeholder bundle, 24 residues")
        campaign.write_file("stand_in.pdb", mock_pdb)
        check("the placeholder is recognised through the tool layer",
              _looks_placeholder(strict, "stand_in.pdb"))

        onto = _raises(lambda: strictly("fold_design", {
            "file": "stand_in.pdb", "chains": ["B"], "runner": "cloud"}))
        check("a real sequence onto placeholder geometry is refused",
              isinstance(onto, ToolError) and "placeholder geometry" in str(onto),
              str(onto)[:100])
        check("and the refusal says what to do instead",
              "say that plainly and say why" in str(onto))

        publish = _raises(lambda: strictly("save_result", {
            "file": "stand_in.pdb", "name": "motor.pdb", "note": "the rotor"}))
        check("and publishing it as a result is refused too",
              isinstance(publish, ToolError) and "not published as a result" in str(publish),
              str(publish)[:100])
        check("the refusal says why publishing one is worse than nothing",
              "cannot tell a mock backbone from a design" in str(publish))

        # Unchanged for a campaign that asked for scaffolding.
        campaign.state["goal"] = was
        allowed = run("save_result", {"file": "stand_in.pdb", "name": "stand_in_mock.pdb",
                                      "note": "scaffolding"})
        check("a declared dry run may still save one",
              allowed.get("artifact") == "stand_in_mock.pdb", str(allowed)[:70])
        check("and it is flagged as placeholder when it does",
              allowed.get("placeholder") is True, str(allowed.get("warning"))[:60])

        # ------------------------------------------------- arrangement
        # A binder arrives docked and a ring is the binder turned, so neither
        # answers "put the stator this far out, at this angle". That sentence is
        # most of the design of a motor, and until `place` existed the only way
        # to get it was to hope a design run happened to produce it.
        out = run("place", {"file": "ring6.pdb", "move": ["B"], "radius": 40,
                            "name": "pushed.pdb"})
        check("a chain can be moved to an exact radius from the axis",
              abs(out["radius_from_axis"]["after"] - 40.0) < 1e-6,
              str(out["radius_from_axis"]))
        check("and only the chains named move",
              out["moved"] == ["B"] and "A" in out["stayed"], str(out["stayed"]))
        check("the placement is judged by whether it clears what stayed",
              out["fit"]["fits"] is True and out["fit"]["clashes"] == 0,
              out["fit"]["verdict"][:70])
        check("and it lands in the workspace to carry on from",
              out["file"] == "pushed.pdb"
              and "pushed.pdb" in {f["name"] for f in campaign.list_files()})

        # The axis is the whole content of "at forty degrees", so `place` and
        # `assembly_axis` reading it differently would make the number mean
        # nothing. The long axis of a ring lies *in* the ring, ninety degrees
        # off the axis it turns on, so this is the mistake that puts a stator
        # through the rotor.
        full = run("assembly_axis", {"file": "ring6.pdb"})
        turned = run("place", {"file": "ring6.pdb", "move": ["B"], "turn": 60,
                               "name": "turned.pdb"})
        check("the axis placed about is the measured symmetry axis",
              "measured symmetry axis" in turned["axis"]["source"],
              turned["axis"]["source"])
        check("and it is the same axis assembly_axis reports",
              all(abs(a - b) < 1e-6 for a, b in
                  zip(turned["axis"]["direction"], full["axis"]["direction"])),
              f"{turned['axis']['direction']} vs {full['axis']['direction']}")
        check("turning a subunit by one step of its own symmetry lands on a copy",
              turned["fit"]["clashes"] > 0, str(turned["fit"]["clashes"]))

        for bad, why in (({}, "no movement asked for"),
                         ({"move": ["Z"], "turn": 10}, "a chain that is not there"),
                         ({"move": ["B"], "shift": [1, 2]}, "a two-component shift")):
            rejected = ""
            try:
                run("place", {"file": "ring6.pdb", **bad})
            except ToolError as error:
                rejected = str(error)
            check(f"{why} is refused", bool(rejected), rejected[:70])

        # ------------------------------------------------- the bilayer
        slab = run("membrane", {"file": "ring6.pdb"})
        check("a bilayer can be located across an assembly",
              slab["slab"]["thickness"] > 0 and "direction" in slab["normal"],
              str(slab["slab"]))
        check("a backbone with no sequence gets an assumed slab, and says so",
              slab["how"] == "assumed", slab["how"])
        check("the normal is the axis the assembly turns on",
              "symmetry axis" in slab["normal"]["source"], slab["normal"]["source"])
        check("and every residue is put in one zone or another",
              sum(slab["residues"].values()) == len(slab["labels"]["core"])
              + len(slab["labels"]["headgroup"]) + len(slab["labels"]["water"]),
              str(slab["residues"]))

        # The point of the measurement is that sequence design can be told
        # about it. Without this the slab is a number in a transcript.
        wet = run("fold_design", {"file": "ring6.pdb", "chains": ["B", "C"],
                                  "membrane": slab, "runner": "mock", "num_designs": 2})
        carried = context.jobs.get(wet["job"]).spec["run"].get("membrane")
        check("a measured bilayer reaches the sequence design job",
              isinstance(carried, dict) and "normal" in carried, str(carried)[:70])
        check("and it carries the slab, not just the normal",
              abs(carried["thickness"] - slab["slab"]["thickness"]) < 1e-6,
              str(carried.get("thickness")))

        absurd = ""
        try:
            run("fold_design", {"file": "ring6.pdb", "chains": ["B"], "runner": "mock",
                                "membrane": {"normal": {"direction": [0, 0, 1]},
                                             "slab": {"thickness": 300}}})
        except ToolError as error:
            absurd = str(error)
        check("a 300 angstrom bilayer is refused", "is not one" in absurd, absurd[:70])

        # ------------------------------------------------- two shapes at once
        # A motor is two conformations and one protein. Designing against either
        # shape alone gives a sequence optimal for that one and arbitrary in the
        # other, which is the quiet way a mechanism stops being a mechanism.
        both = run("fold_design", {
            "states": [{"file": "ring6.pdb", "chains": ["B", "C"]},
                       {"file": "turned.pdb", "chains": ["B", "C"]}],
            "runner": "mock", "num_designs": 2})
        groups = both["tied_across_states"]
        check("one sequence can be designed for two conformations",
              len(groups) == 2 and all(len(g) == 2 for g in groups), str(groups))
        check("the tie is across the states, not within one of them",
              all(len(set(g)) == 2 for g in groups)
              and {c for g in groups for c in g} == set(both["designing"]),
              f"{groups} vs {both['designing']}")
        check("and the answer says which chain of which state became what",
              len(both["how"]) == 2 and both["how"][0]["name"] == "ring6.pdb",
              str(both["how"])[:80])

        for states, why in (
            ([{"file": "ring6.pdb", "chains": ["B"]}], "a single state"),
            ([{"file": "ring6.pdb", "chains": ["B"]},
              {"file": "turned.pdb", "chains": ["B", "C"]}], "unequal chain counts"),
            ([{"file": "ring6.pdb", "chains": ["A"]},
              {"file": "turned.pdb", "chains": ["B"]}], "chains of different lengths"),
        ):
            rejected = ""
            try:
                run("fold_design", {"states": states, "runner": "mock"})
            except ToolError as error:
                rejected = str(error)
            check(f"{why} is refused", bool(rejected), rejected[:80])
    finally:
        harness.close()


def _binder_on_axle() -> str:
    """A long axle along z, with one small subunit docked against its side."""
    import math
    lines, serial = [], 1

    def atom(chain, seq, point):
        nonlocal serial
        lines.append(f"ATOM  {serial:5d}  CA  ALA {chain}{seq:4d}    "
                     f"{point[0]:8.3f}{point[1]:8.3f}{point[2]:8.3f}  1.00  0.00           C  ")
        serial += 1

    # The axle: a helix about z, so it has a long axis to find.
    for index in range(40):
        angle = index * 0.6
        atom("A", index + 1, (3.0 * math.cos(angle), 3.0 * math.sin(angle),
                              1.5 * index - 30.0))
    # The subunit: a small lump sitting off to one side, near the middle.
    for index in range(14):
        atom("B", index + 1, (12.0 + (index % 3) * 2.4, (index % 4) * 2.2 - 3.0,
                              (index // 4) * 2.6 - 4.0))
    return "\n".join(lines) + "\nEND\n"


def test_earlier_campaigns():
    """The agent can find an earlier campaign, read what it concluded, and build on it.

    Written against the real record on disk: a campaign was started with "look at
    the previous attempt", and what it could reach was a list of file names. The
    attempt's own notes -- "diagnostic only, no sequence, not a motor" -- and the
    job that made each file were all on disk and none of them was offered. And two
    campaigns each had a `c10_rotor_ring_tm_seq04.pdb`, different files, one of
    them a published result noted as mock; asking for it by name got whichever
    was first, without a word that there were two.
    """
    section("earlier campaigns can be found, read and built on")
    from proteincad import agent_tools
    from proteincad.agent_tools import ToolError

    harness = Harness([{"text": "idle"}] * 4)
    try:
        first = harness.agents.start("design a rotor -- mock dry run")
        harness.wait(first, seconds=30)
        axle = _binder_on_axle()
        other = axle.replace("ALA", "GLY")
        first.write_file("ring_scratch.pdb", axle)
        first.add_artifact("rotor_c4_UNSEQUENCED.pdb", axle, {
            "job": 7, "design": 2, "atoms": 54, "source": "ring_scratch.pdb",
            "note": "Diagnostic backbone only: no sequence, not a motor.",
            "metrics": {"chains": 2}})
        first.add_note("dead-end", "the pore closes up at 8 A, so the ring is too tight")
        first.state["jobs"] = [7]
        first.save()
        first.append({"type": "message", "role": "assistant",
                      "text": "It did not work: the pore is shut."})

        second = harness.agents.start("a second try -- mock dry run")
        harness.wait(second, seconds=30)
        # The same name as the first campaign's result, but a different structure,
        # and only a working file: the published one should still win.
        second.write_file("rotor_c4_UNSEQUENCED.pdb", other)
        second.write_file("only_here.pdb", other)

        third = harness.agents.start("build on the rotor from last time -- mock dry run")
        harness.wait(third, seconds=30)
        context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=third, note=third.add_note)
        run = lambda name, args: agent_tools.run_tool(context, name, args)  # noqa: E731

        def refused(name, args):
            try:
                run(name, args)
            except ToolError as error:
                return str(error)
            return ""

        # -- finding one
        overview = run("list_campaigns", {})
        ids = [row["campaign"] for row in overview["campaigns"]]
        check("the earlier campaigns are listed, and this one is not",
              first.state["id"] in ids and second.state["id"] in ids
              and third.state["id"] not in ids
              and overview["this_campaign"] == third.state["id"], str(ids))
        row = next(r for r in overview["campaigns"] if r["campaign"] == first.state["id"])
        check("each says what it was asked, what it left and which jobs it ran",
              "rotor" in row["goal"] and row["results"] == ["rotor_c4_UNSEQUENCED.pdb"]
              and row["jobs"] == [7] and row["notes"] == 1, str(row)[:160])
        check("a query finds one by what it was about",
              [r["campaign"] for r in run("list_campaigns", {"query": "pore closes"})["campaigns"]]
              == [first.state["id"]])
        check("and by what it left behind",
              [r["campaign"] for r in run("list_campaigns", {"query": "not a motor"})["campaigns"]]
              == [first.state["id"]])
        check("a query that matches nothing says so, not an empty list",
              "no earlier campaign" in run("list_campaigns", {"query": "zebra"}).get("note", ""))

        # -- reading one
        record = run("read_record", {"campaign": first.state["id"][:8]})
        check("an earlier campaign's record can be read by the start of its id",
              record["campaign"] == first.state["id"] and record["read_only"] is True)
        check("with what it was asked, what it wrote down and how it ended",
              "rotor" in record["goal"] and "pore closes up" in record["notes"]
              and "the pore is shut" in record["last_words"], str(record)[:200])
        check("and each result with the note its author left on it, and its job",
              record["results"][0]["note"].startswith("Diagnostic")
              and record["results"][0]["job"] == 7 and record["results"][0]["design"] == 2,
              str(record["results"]))
        check("a few words of the title name it too",
              run("read_record", {"campaign": "design a rotor"})["campaign"] == first.state["id"])
        check("without `campaign` it is this campaign's own record, as before",
              "notes" in run("read_record", {}) and "read_only" not in run("read_record", {}))
        check("naming this campaign gives its own record, not an error",
              "read_only" not in run("read_record", {"campaign": third.state["id"]}))
        said = refused("read_record", {"campaign": "mock dry run"})
        check("words that fit several campaigns are refused, naming them",
              "matches 2 earlier campaigns" in said and first.state["id"] in said
              and second.state["id"] in said, said[:160])
        said = refused("read_record", {"campaign": "zebra"})
        check("one that fits none is refused, with what there is",
              "no earlier campaign" in said and "list_campaigns" in said, said[:120])
        check("a path is not a campaign",
              "no earlier campaign" in refused("read_record", {"campaign": "../../etc"}))

        # -- the library, with the story attached
        shelf = run("list_library", {})
        rows = [r for r in shelf["library"] if r["file"] == "rotor_c4_UNSEQUENCED.pdb"]
        published = next(r for r in rows if r["kind"] == "result")
        check("a result is listed with its note and the job that made it",
              published["note"].startswith("Diagnostic") and published["job"] == 7
              and published["campaign"] == first.state["id"], str(published))
        check("and results come before working files, whatever campaign they are in",
              [r["kind"] for r in shelf["library"]][0] == "result", str([r["kind"] for r in shelf["library"]]))
        only = run("list_library", {"campaign": second.state["id"]})
        check("`campaign` lists that one campaign's files and no others",
              {r["file"] for r in only["library"]} == {"rotor_c4_UNSEQUENCED.pdb", "only_here.pdb"}
              and only["total"] == 2, str(only["library"]))
        check("`query` keeps the files whose name or note matches",
              [r["file"] for r in run("list_library", {"query": "diagnostic"})["library"]]
              == ["rotor_c4_UNSEQUENCED.pdb"])
        small = run("list_library", {"limit": 1})
        check("a short list says how much it left out and how to narrow it",
              len(small["library"]) == 1 and small["total"] >= 3 and "more" in small,
              str(small.get("more")))

        # -- opening one
        opened = run("open_structure", {"file": "rotor_c4_UNSEQUENCED"})
        check("a name two campaigns share opens the published one",
              opened["from"]["campaign"] == first.state["id"] and opened["from"]["kind"] == "result",
              str(opened["from"]))
        check("and says the other is not the same file",
              opened["from"].get("also_in") == [second.state["id"]], str(opened["from"]))
        check("a borrowed file brings its note, its job and what it was made from",
              opened["from"]["note"].startswith("Diagnostic") and opened["from"]["job"] == 7
              and opened["from"]["made_from"] == "ring_scratch.pdb", str(opened["from"]))
        mine = third.read_file("rotor_c4_UNSEQUENCED.pdb")
        check("the file lands in this campaign's workspace, unchanged", mine == axle)

        again = run("open_structure", {"file": "rotor_c4_UNSEQUENCED",
                                       "campaign": second.state["id"]})
        check("naming the campaign gets that campaign's file, even though one is here already",
              again["from"]["campaign"] == second.state["id"], str(again["from"]))
        check("under a different name, so the first is not overwritten",
              again["file"] != "rotor_c4_UNSEQUENCED.pdb"
              and again["file"].startswith("rotor_c4_UNSEQUENCED-")
              and "renamed" in again["from"] and third.read_file("rotor_c4_UNSEQUENCED.pdb") == axle,
              again["file"])
        check("and that file is the other structure",
              third.read_file(again["file"]) == other)
        said = refused("open_structure", {"file": "only_here", "campaign": first.state["id"]})
        check("a file the named campaign does not have is refused with what it does have",
              "ring_scratch.pdb" in said or "rotor_c4_UNSEQUENCED.pdb" in said, said[:140])
        check("a file with no campaign named says there is more than one way to ask",
              "list_campaigns" in refused("open_structure", {"file": "zebra_file"}))
        here = run("open_structure", {"file": "rotor_c4_UNSEQUENCED.pdb",
                                      "campaign": third.state["id"]})
        check("naming this campaign is its own workspace, not a loan",
              "from" not in here and here["file"] == "rotor_c4_UNSEQUENCED.pdb", str(here.get("from")))

        # What is in front of the person is theirs before anyone's earlier work
        # is. The viewer names a structure without its extension and a handed-over
        # file is stored with one; the name missed the workspace, found an earlier
        # campaign's file of the same name, and replaced the one on screen.
        scene = harness.agents.start("improve what is on screen -- mock dry run")
        harness.wait(scene, seconds=30)
        scene.write_file("shared_name.pdb", axle)
        first.write_file("shared_name.pdb", other)
        scene_context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=scene, note=scene.add_note)
        via = agent_tools.run_tool(scene_context, "measure_structure", {"file": "shared_name"})
        check("a scene name with no extension is this campaign's own file, not an earlier one's",
              via.get("atoms", 0) > 0 and scene.read_file("shared_name.pdb") == axle,
              str(via.get("atoms")))
        scene_opened = agent_tools.run_tool(scene_context, "open_structure",
                                            {"file": "shared_name"})
        check("and open_structure does not replace it either",
              "from" not in scene_opened and scene.read_file("shared_name.pdb") == axle)
        measured = run("measure_structure", {"file": "only_here"})
        check("any tool taking a file resolves an earlier campaign's name too",
              measured.get("atoms", 0) > 0 and third.read_file("only_here.pdb") == other)
    finally:
        harness.close()


def test_hosted_gpu():
    """Borrowing the deployed deployment's GPU, rather than starting another."""
    section("the hosted GPU")
    from proteincad import cognito
    from proteincad.design import CloudRunner, build_runners

    fake = FakeDeployment()
    try:
        expired = cognito.Session(fake.base, "client-id", "stale")
        verdict = expired.check()
        check("an expired sign-in is refused, with the fix in the message",
              verdict["signed_in"] is False and "sign in on the website" in
              verdict["why"].lower(), verdict["why"][:70])

        session = cognito.Session(fake.base, "client-id", "good")
        verdict = session.check()
        check("a good one signs in", verdict["signed_in"] is True)
        check("and knows whose it is", verdict.get("who") == "you@example.com",
              str(verdict.get("who")))
        check("the refresh token is never in what the browser is told",
              "good" not in json.dumps(session.public()), json.dumps(session.public())[:80])

        class Settings:
            compute_url = ""
            compute_timeout = 30
            cloud_url = fake.base
            runner = "mock"
            ec2_instance = ec2_region = ec2_profile = ec2_token = ""
            ec2_port, ec2_scheme, ec2_address = 8000, "http", "public"
            ec2_idle_minutes, ec2_boot_timeout = 0, 60

        check("the cloud runner is not offered when signed out",
              "cloud" not in build_runners(Settings(), cognito.Session(fake.base, "c", "")),
              str(sorted(build_runners(Settings(), cognito.Session(fake.base, "c", "")))))
        check("and is offered when signed in",
              "cloud" in build_runners(Settings(), session),
              str(sorted(build_runners(Settings(), session))))

        class Job:
            id, cancelled, stage, command = 1, False, "", ""

            def __init__(self):
                self.designs = []

            def add_design(self, name, pdb, metrics):
                self.designs.append({"name": name, "atoms": pdb.count("ATOM"),
                                     "metrics": metrics})
                return {}

        job = Job()
        CloudRunner(fake.base, session, timeout=20, poll=0.05).run(
            {"version": 1, "kind": "binder", "mode": "binder", "model": "ec2",
             "run": {"numDesigns": 1}}, job)
        check("a job runs on the hosted deployment and comes back",
              len(job.designs) == 1 and job.designs[0]["metrics"]["plddt"] == 88.2,
              str(job.designs))
        # The far end forces its own runner, so a spec naming one is a spec
        # naming something that does not exist there.
        check("the runner name is not sent",
              "model" not in (fake.submitted or {}), str(sorted(fake.submitted or {})))
        check("and the coordinates arrive over the signed link",
              job.designs[0]["atoms"] == 1 and fake.signed_had_auth is False,
              f"auth header on the signed link: {fake.signed_had_auth}")
    finally:
        fake.stop()


def test_carries_work_forward():
    """A campaign is not an island.

    Written against a real failure: the person built a C3 ring in one campaign,
    saved it, loaded it in the viewer, and started a second campaign to improve
    it. The model read the name straight off the scene -- correctly -- and
    `open_structure` said "there is no file", because a workspace was only ever
    its own campaign's. Two turns in, the run stopped and asked the person to go
    and find the file themselves. Nothing was wrong with the model's reasoning;
    the only structure it was told about was the one structure it could not open.
    """
    section("work carries forward between campaigns")
    from proteincad import agent_tools
    from proteincad.agent_tools import ToolError

    harness = Harness([{"text": "idle"}, {"text": "idle"}])
    try:
        first = harness.agents.start("the campaign that built the ring -- mock dry run")
        harness.wait(first, seconds=30)
        first.write_file("motor_ring_c3.pdb", _binder_on_axle())
        first.add_artifact("de_novo_C3_motor_ring.pdb", _binder_on_axle(), {})

        second = harness.agents.start("make the ring from last time turn better -- mock dry run")
        harness.wait(second, seconds=30)
        context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=second, note=second.add_note)
        run = lambda name, args: agent_tools.run_tool(context, name, args)  # noqa: E731

        shelf = run("list_library", {})
        names = [row["file"] for row in shelf["library"]]
        check("an earlier campaign's results are in the library",
              "de_novo_C3_motor_ring.pdb" in names, str(names))
        check("and its working files too", "motor_ring_c3.pdb" in names, str(names))
        check("and this campaign's own workspace is listed apart from them",
              shelf["workspace"] == [], str(shelf["workspace"]))

        # The name as it appears in the scene: no extension. This exact string
        # is what the failing run asked for.
        try:
            opened = run("open_structure", {"file": "de_novo_C3_motor_ring"})
        except ToolError as error:
            opened = {"file": f"refused: {error}"}
        check("a scene name with no extension opens the earlier result",
              opened.get("file") == "de_novo_C3_motor_ring.pdb", str(opened.get("file"))[:90])
        check("and it lands in this campaign's own workspace",
              second.file_path("de_novo_C3_motor_ring.pdb").is_file())

        # Every tool that takes a `file`, not just open_structure: a model that
        # has seen the library should not have to open before it can measure.
        try:
            measured = run("measure_structure", {"file": "motor_ring_c3"})
        except ToolError as error:
            measured = {"error": str(error)}
        check("any tool taking a file resolves a library name too",
              measured.get("atoms", 0) > 0, str(measured.get("atoms")))

        missed = ""
        try:
            run("open_structure", {"file": "nothing_called_this"})
        except ToolError as error:
            missed = str(error)
        check("a name that matches nothing lists the names that would",
              "de_novo_C3_motor_ring.pdb" in missed, missed[:90])
        check("and points at list_library rather than at the person",
              "list_library" in missed, missed[:90])

        # The viewer's half: what is on screen arrives as coordinates, under
        # the name the scene uses, inside the campaign and nowhere else.
        third = harness.agents.start("improve this", structures=[
            {"name": "motor_ring_c3", "pdb": _binder_on_axle()},
            {"name": "../../escape", "pdb": _binder_on_axle()},
            {"name": "huge", "pdb": "A" * 9_000_000},
            {"name": "", "pdb": _binder_on_axle()},
        ])
        harness.wait(third, seconds=30)
        handed = [entry["name"] for entry in third.list_files()]
        check("the scene is handed over as files, named as the scene names them",
              "motor_ring_c3.pdb" in handed, str(handed))
        check("a name that tries to climb out stays inside the campaign",
              all((third.dir / "files" / n).resolve().parent
                  == (third.dir / "files").resolve() for n in handed), str(handed))
        check("nothing handed over keeps a .. in its name",
              not any(".." in n for n in handed), str(handed))
        check("an oversized structure is refused", "huge.pdb" not in handed, str(handed))
        check("and a nameless one is skipped", len(handed) == 2, str(handed))

        replayed = json.dumps(_replay(harness, third))
        check("the replay tells the model the files are already there",
              "motor_ring_c3.pdb" in replayed and "workspace" in replayed,
              replayed[:120])
        check("but never the coordinates themselves",
              "ATOM  " not in replayed, replayed[:120])
    finally:
        harness.close()


def _replay(harness, campaign):
    """The input items a fresh process would send for this campaign."""
    from proteincad.agent import Agent
    agent = Agent(campaign, harness.context, harness.agents.model)
    return agent._transcript()  # noqa: SLF001


def test_instructions():
    section("the instructions")
    from proteincad.agent import _instructions

    INSTRUCTIONS = _instructions()

    # The prompt is a file now, because the agent in the browser needs the same
    # one and cannot import Python. If the two ever stop being the same file,
    # the hosted agent and the local one are different agents.
    shared = Path("web/agent-instructions.md")
    check("the prompt lives in web/, where both agents can read it", shared.is_file(),
          "the page fetches it; agent.py reads it off disk")
    check("and agent.py holds no second copy of it",
          "You are the design agent inside proteinCAD"
          not in Path("proteincad/agent.py").read_text(),
          "two copies of a prompt are two agents")

    for phrase, why in [
        ("record_note", "the record is how a campaign outlives a context window"),
        ("mock", "the free dry run is the habit worth having"),
        ("save_result", "a PDB the person can download is the deliverable"),
        ("plddt", "the fold metrics are the bar"),
        ("scan_landscape", "a motor is judged by its landscape"),
        ("placeholder", "mock geometry has to be reported as mock geometry"),
        ("list_library", "stopping to ask for a file is not an answer"),
        ("list_campaigns", "earlier work is found by what it was about, not by asking"),
        ("dead ends", "an earlier campaign's record is why it stopped where it did"),
        ("also_in", "two campaigns can each have a file of the same name"),
        ("place", "no design run can put a part anywhere"),
        ("membrane", "an ion gradient needs a bilayer to exist across"),
        ("states", "a motor is two shapes and one protein"),
        ("svd did not converge", "the failure that sent a campaign to mock for everything"),
        ("one design per job", "six designs in one job is one deadline for all six"),
        ("seconds_per_step", "a rate is what distinguishes a big job from a stuck one"),
        ("placeholder_input", "a real model on a fake backbone is the trap that caught it"),
        ("square of the total length", "the reason a 720-residue ring never finished"),
        ("forge", "no GPU no longer means no real model to run"),
        ("runner_limits", "which runners are narrow, before a job is built for one"),
        ("confidence in its own answer",
         "ESM3's ptm is not the independent number stage two produces"),
        # An engine the agent is never told about is an engine it never uses.
        # The catalogue lists it, but the catalogue is read when the agent has
        # already decided what to design with.
        ("proteina-complexa",
         "the only engine here trained on interfaces, and so the one to reach "
         "for when the question is whether two things stick"),
        ("single-pass",
         "the other searches need AF2 parameters and are refused by name"),
        ("ampere",
         "the cheapest card cannot run it, and finding out costs a quota slot"),
        ("no de novo mode",
         "every Proteina protocol needs a target, unlike both other engines"),
        ("do not say a design binds",
         "it returns no interface score, so binding is not what was measured"),
        # The four halves of the two-state failure, each of which on its own
        # lets a campaign report a switch it does not have.
        ("switch_evidence",
         "comparing two files is geometry; the screen is whether one sequence "
         "reaches both states under the conditions meant to select them"),
        ("is not a state",
         "a rotation the agent typed into merge_structures came back as a "
         "forty degree stroke, and read like a mechanism"),
        ("worse of the two",
         "the natural way to write up two states is to lead with the one that "
         "worked, and that is the whole of the self-deception"),
        ("decoy",
         "a screen that has never rejected anything has not screened anything"),
        ("measures your input",
         "a coordination shell that was held fixed comes back identical in "
         "every design, and reads as every design having achieved it"),
        # 30 Nov: "RFdiffusion3 ligand ... atom conditions on the donor oxygens"
        # cannot be done in `ligand`, which keeps no protein. The agent tried it
        # three times, found `motif` worked, and stopped to ask permission to
        # use it, on a campaign nobody was watching.
        ("keeps none of the protein",
         "an ion and the donors that coordinate it is enzyme or motif, and the "
         "name in a goal is not the protocol"),
        # 30 Nov, the second time: four seeds of one method, a report, and a
        # question. The person had to supply both pivots by hand.
        ("working a problem, not a recipe",
         "the goal, the gates and the method are different layers, and only the "
         "last is the agent's to change"),
        ("stop check",
         "a turn that ends on a paragraph is asked for the part of the work a "
         "report skips"),
        ("pin less",
         "four failures at a gate by 1.6 to 2.6 A were met with MORE atoms pinned"),
        ("`unindex`",
         "a refusal of a contig was one wrong field, and the answer was in the manual"),
        ("is not watching",
         "a campaign that stops to ask whether to use the protocol that does the "
         "job has not done it"),
    ]:
        check(f"the agent is told about {phrase}", phrase in INSTRUCTIONS.lower(), why)

    # Named in the prose, not merely reachable through the catalogue: each of
    # the three is picked for a different question, and an agent that knows only
    # that they exist defaults to the first one every time.
    for engine in ("rfdiffusion", "esm3", "proteina"):
        check(f"and told when to reach for {engine}", engine in INSTRUCTIONS.lower())
    # The specific wrong conclusion that cost a campaign its results: a real
    # runner failed, mock still answered, and twenty tool calls later everything
    # measured correctly and meant nothing.
    check("and told not to fall back to mock when a real runner fails",
          "not quietly carry on with mock" in INSTRUCTIONS.lower()
          or "do not quietly carry on" in INSTRUCTIONS.lower(),
          "a silent fallback is how placeholder geometry reaches a final report")
    check("and told not to invent numbers",
          "never invent" in INSTRUCTIONS.lower() or "must have come from" in INSTRUCTIONS.lower())

    # The model menu is the one catalogue that cannot be a shared file: the page
    # cannot import llm.py and the schemas it generates are tool schemas, not
    # this. So it is duplicated on purpose, and asserted equal here -- a browser
    # offering a different set of models from the server is two products.
    from proteincad import llm

    js = Path("web/src/agent/llm.js").read_text()
    listed = re.search(r"export const SUGGESTED = \{(.*?)\n\};", js, re.S)
    check("the browser has a model catalogue at all", listed is not None,
          "without it the panel's dropdown has nothing in it")
    if listed:
        found = set(re.findall(r"'([a-z0-9][\w.\-]+)'", listed.group(1)))
        expected = {name for names in llm.SUGGESTED.values() for name in names}
        check("and it offers exactly what llm.py offers", found == expected,
              f"only in js: {sorted(found - expected)}; only in py: {sorted(expected - found)}")
        for provider in llm.PROVIDERS:
            check(f"{provider} is a group in both", f"{provider}:" in listed.group(1))


def test_cannot_finish():
    """A job the GPU's time limit will kill is refused before it starts.

    Written against a campaign that spent 140 minutes of GPU on two jobs that
    could never have returned anything. The first asked for six designs of a
    720-residue C10 ring and was killed at the wall partway through the third;
    the second asked for one, landed on a machine running twelve times slower
    than the first, and sat at `step 16 of 50` for eighty-one minutes before
    the agent gave up and fell back to the mock ring in its workspace.

    Two different failures, so two different guards: arithmetic before the
    job starts, and the rate it is actually going once it has.
    """
    section("a job that cannot finish in the time it has")
    from types import SimpleNamespace
    from proteincad.agent_tools import ToolError, _check_it_can_finish, _pace

    context = SimpleNamespace(config=SimpleNamespace(gpu_job_seconds=3600))

    def spec(residues, designs, steps=None, symmetry="c10"):
        run = {"symmetry": symmetry, "numDesigns": designs}
        if steps:
            run["steps"] = steps
        return {"engine": "rfdiffusion", "run": run,
                "binder": {"lengthMin": residues, "lengthMax": residues, "contigs": ""}}

    refusal = _raises(lambda: _check_it_can_finish(context, spec(720, 6), "cloud"))
    check("the job that burned the hour is refused", isinstance(refusal, ToolError))
    check("the refusal shows its arithmetic",
          "126 minutes" in str(refusal) and "60 minutes" in str(refusal), str(refusal))
    check("and says symmetry does not make it cheaper",
          "symmetry does not make this cheaper" in str(refusal),
          "every copy is denoised every step, so a C10 ring costs what a monomer "
          "of the same total length costs")
    check("and names a number of designs that would fit",
          "2 designs at this size" in str(refusal), str(refusal))
    check("and a smaller length, per subunit",
          "480 residues, 48 per subunit" in str(refusal), str(refusal))

    check("a single design of the same size is allowed",
          _check_it_can_finish(context, spec(720, 1), "cloud") is None,
          "the estimate cannot see a slow machine; the live rate check is for that")
    check("the stepwise shape is allowed",
          _check_it_can_finish(context, spec(480, 1, steps=25), "cloud") is None)
    check("mock is never refused for time",
          _check_it_can_finish(context, spec(720, 6), "mock") is None,
          "placeholder geometry is instant")
    check("a hand-written contig is left alone",
          _check_it_can_finish(
              context,
              {"engine": "rfdiffusion", "run": {"numDesigns": 9},
               "binder": {"lengthMin": 900, "lengthMax": 900, "contigs": "A1-75/0 60-80"}},
              "cloud") is None,
          "this cannot read lengths off a contig, so it does not guess")

    command = "run_inference.py contigmap.contigs=[720-720] inference.symmetry=c10"
    killed = _pace(context, {"stage": "design 3 of 6: step 42 of 50",
                             "elapsed": 3622.4, "command": command})
    check("the live rate matches the measurement it was calibrated on",
          23.0 <= killed["seconds_per_step"] <= 27.0, f"{killed['seconds_per_step']} s/step")
    check("and projects past the limit", "warning" in killed, killed.get("projected_total"))

    stalled = _pace(context, {"stage": "design 1 of 1: step 2 of 50",
                              "elapsed": 710.0, "command": command})
    check("the slow machine is caught in ten minutes, not eighty-one",
          "warning" in stalled and "Cancel it now" in stalled["warning"],
          f"{stalled['seconds_per_step']} s/step projects "
          f"{stalled['projected_total']}")

    healthy = _pace(context, {"stage": "design 1 of 1: step 20 of 50",
                              "elapsed": 330.0,
                              "command": "contigmap.contigs=[480-480]"})
    check("a job that will finish is not warned about", "warning" not in healthy,
          str(healthy.get("projected_total")))
    check("a stage with no step counter reports nothing",
          _pace(context, {"stage": "loading the model", "elapsed": 40.0}) == {})


def test_link_lobes():
    """Two lobes, a linker to build between them, and the one chain that comes back.

    Real lobes: calmodulin is two of them and a linker, so the N-lobe (5-64) and
    the C-lobe (93-147) are two independently placed domains whose true linker is
    known -- 28 residues, in the crystal. That is what the reach arithmetic is
    held to: it must never ask for more than the real thing needed.
    """
    section("link_lobes: two lobes, one chain")
    import math
    from types import SimpleNamespace
    from proteincad import agent_tools
    from proteincad.agent_tools import ToolError

    cam = (Path(__file__).parent / "fixtures" / "calmodulin-1cll.pdb").read_text()

    def piece(first, last, drop=()):
        return "\n".join(l for l in cam.splitlines()
                         if l.startswith("ATOM") and first <= int(l[22:26]) <= last
                         and int(l[22:26]) not in drop) + "\nEND\n"

    def alpha(seq):
        line = next(l for l in cam.splitlines() if l.startswith("ATOM")
                    and l[12:16].strip() == "CA" and int(l[22:26]) == seq)
        return (float(line[30:38]), float(line[38:46]), float(line[46:54]))

    apart = math.dist(alpha(64), alpha(93))

    harness = Harness([{"text": "idle"}])
    try:
        campaign = harness.agents.start("link two lobes -- mock dry run")
        harness.wait(campaign, seconds=30)
        context = agent_tools.ToolContext(
            config=harness.context.config, jobs=harness.context.jobs,
            scans=harness.context.scans, campaign=campaign,
            approved=set(), note=campaign.add_note)
        campaign.write_file("lobe-n.pdb", piece(5, 64))
        campaign.write_file("lobe-c.pdb", piece(93, 147))
        two = [{"file": "lobe-n.pdb"}, {"file": "lobe-c.pdb"}]

        # ------------------------------------------------------------ the plan
        plan = agent_tools.run_tool(context, "link_lobes", {"lobes": two, "dry_run": True})
        check("a dry run writes the lobes file and runs nothing",
              plan.get("dry_run") is True and "job" not in plan
              and context.campaign.file_path(plan["file"]).is_file(), str(plan.get("file")))
        check("the gap is measured, alpha carbon to alpha carbon",
              abs(plan["gap"]["distance"] - apart) < 0.01,
              f"{plan['gap']['distance']} A against {apart:.2f} from the fixture")
        check("the shortest linker is the one that just reaches, at 3.8 A a residue",
              plan["gap"]["shortest_length"] == math.ceil(apart / 3.8) - 1
              and plan["gap"]["shortest_length"] <= 28,
              f"{plan['gap']['shortest_length']} residues, and the crystal's own linker is 28")
        check("the contig keeps both lobes and builds the one linker between them",
              plan["contigs"] == f"A1-60/{plan['length']}-{plan['length']}/A{60 + plan['length'] + 1}-"
                                 f"{60 + plan['length'] + 55}", plan["contigs"])
        check("and says the length was chosen from the gap, with room to bend",
              plan["length_was"] == "chosen from the gap"
              and plan["gap"]["share_of_reach"] <= 0.8 and "tight" not in plan["gap"],
              str(plan["gap"]["share_of_reach"]))
        n = plan["length"]
        check("the room between the lobes is exactly the linker, so the numbers do not move",
              plan["numbering"] == {"lobe_1": "A1-60", "linker": f"A61-{60 + n}",
                                    "lobe_2": f"A{61 + n}-{115 + n}"}, str(plan["numbering"]))
        check("each lobe's offset turns its own numbers into these",
              [l["offset"] for l in plan["lobes"]] == [1 - 5, (61 + n) - 93]
              and plan["lobes"][1]["original"] == "A93-147", str([l["offset"] for l in plan["lobes"]]))
        written = context.campaign.read_file(plan["file"])
        seen = sorted({int(l[22:26]) for l in written.splitlines() if l.startswith("ATOM")})
        check("the file has one chain, both lobes whole, and nothing in the linker's room",
              {l[21] for l in written.splitlines() if l.startswith("ATOM")} == {"A"}
              and seen == list(range(1, 61)) + list(range(61 + n, 116 + n)),
              f"{len(seen)} residues, {seen[0]}..{seen[-1]}")
        # The viewer's loader keeps the first alternate conformer, so 1CLL's three
        # altloc-B atoms are not in any file it writes. That is the loader, and
        # older than this; what is held here is that nothing else goes.
        def first_conformer(text):
            return sum(1 for l in text.splitlines()
                       if l.startswith("ATOM") and l[16] in (" ", "A"))
        check("no atom of either lobe was moved or dropped",
              sum(1 for l in written.splitlines() if l.startswith("ATOM"))
              == first_conformer(piece(5, 64)) + first_conformer(piece(93, 147)),
              f"{plan['atoms']} atoms")

        # ------------------------------------------------------------ the reach
        real = agent_tools.run_tool(context, "link_lobes",
                                    {"lobes": two, "dry_run": True, "length": 28})
        check("the linker the crystal has is accepted, at well under its full reach",
              real["length"] == 28 and real["length_was"] == "as asked"
              and real["gap"]["share_of_reach"] < 0.5, str(real["gap"]["share_of_reach"]))
        short = _raises(lambda: agent_tools.run_tool(
            context, "link_lobes", {"lobes": two, "dry_run": True, "length": 8}))
        check("a linker too short to span the gap is refused, with the arithmetic",
              isinstance(short, ToolError) and "3.8" in str(short)
              and f"{plan['gap']['shortest_length']}" in str(short)
              and "A64 to A93" in str(short), str(short)[:130])
        tight = agent_tools.run_tool(context, "link_lobes", {
            "lobes": two, "dry_run": True, "length": plan["gap"]["shortest_length"]})
        check("one that only just reaches is allowed, and called tight",
              "tight" in tight["gap"] and "straight" in tight["gap"]["tight"],
              str(tight["gap"].get("tight"))[:60])

        # ------------------------------------------------------- the attachment
        check("the residue the linker joins is checked, and may be named either way",
              agent_tools.run_tool(context, "link_lobes", {
                  "lobes": [{"file": "lobe-n.pdb", "attach": "A64"},
                            {"file": "lobe-c.pdb", "attach": 93}], "dry_run": True})
              ["contigs"] == plan["contigs"])
        interior = _raises(lambda: agent_tools.run_tool(context, "link_lobes", {
            "lobes": [{"file": "lobe-n.pdb", "attach": 60}, {"file": "lobe-c.pdb"}],
            "dry_run": True}))
        check("an attachment point that is not the end is refused, naming what would go",
              isinstance(interior, ToolError) and "A61-64" in str(interior)
              and "4 residues" in str(interior) and "crop_structure" in str(interior),
              str(interior)[:120])
        # The refusal says how to get what was asked for. That advice is followed here
        # exactly as written, so it cannot go stale without this failing.
        check("and the way out it names is the one that works",
              "chain A and resi 5-60" in str(interior) and "radius` of 0.5" in str(interior))
        cut = agent_tools.run_tool(context, "crop_structure", {
            "file": "lobe-n.pdb", "site": "chain A and resi 5-60", "radius": 0.5,
            "name": "lobe-n-cut.pdb"})
        after = agent_tools.run_tool(context, "link_lobes", {
            "lobes": [{"file": "lobe-n-cut.pdb", "attach": 60}, {"file": "lobe-c.pdb"}],
            "dry_run": True})
        check("cut there, the lobe is 5-60 and is joined at 60",
              cut["residues"] == 56 and after["lobes"][0]["original"] == "A5-60"
              and after["numbering"]["lobe_1"] == "A1-56", str(after["numbering"]))
        wrong_end = _raises(lambda: agent_tools.run_tool(context, "link_lobes", {
            "lobes": [{"file": "lobe-n.pdb"}, {"file": "lobe-c.pdb", "attach": 147}],
            "dry_run": True}))
        check("so is the far end of the second lobe",
              isinstance(wrong_end, ToolError) and "start of a chain" in str(wrong_end),
              str(wrong_end)[:100])

        # ------------------------------------------------------ what is refused
        campaign.write_file("holey.pdb", piece(5, 64, drop=range(30, 34)))
        holey = _raises(lambda: agent_tools.run_tool(context, "link_lobes", {
            "lobes": [{"file": "holey.pdb"}, {"file": "lobe-c.pdb"}], "dry_run": True}))
        check("a lobe with a hole in it is refused, not joined across the hole",
              isinstance(holey, ToolError) and "30-33" in str(holey)
              and "bonded" in str(holey), str(holey)[:110])
        check("one lobe is refused", _refused(lambda: agent_tools.run_tool(
            context, "link_lobes", {"lobes": [{"file": "lobe-n.pdb"}], "dry_run": True})))
        overlap = _raises(lambda: agent_tools.run_tool(context, "link_lobes", {
            "lobes": [{"file": "lobe-n.pdb"}, {"file": "lobe-n.pdb"}], "dry_run": True}))
        check("a lobe laid over itself is refused, as overlapping",
              isinstance(overlap, ToolError) and "overlap" in str(overlap), str(overlap)[:90])

        # ------------------------------------------------- placed in one file
        both = piece(5, 64).replace("ATOM  ", "ATOM  ") + "\n".join(
            l[:21] + "B" + l[22:] for l in piece(93, 147).splitlines()
            if l.startswith("ATOM")) + "\nEND\n"
        campaign.write_file("placed.pdb", both)
        same = agent_tools.run_tool(context, "link_lobes", {
            "lobes": [{"file": "placed.pdb", "chains": "A"},
                      {"file": "placed.pdb", "chains": "B"}], "dry_run": True})
        check("two lobes placed in one file are two chains of it",
              same["contigs"] == plan["contigs"], same["contigs"])
        check("a file of two chains with none named is asked which",
              _refused(lambda: agent_tools.run_tool(context, "link_lobes", {
                  "lobes": [{"file": "placed.pdb"}, {"file": "lobe-c.pdb"}],
                  "dry_run": True})))

        # ----------------------------------------------- what would be submitted
        class Config:
            runner = "ec2"
            gpu_job_seconds = 3600

        class Recorder:
            def __init__(self):
                self.specs = []

            def runner_names(self):
                return ["ec2", "mock"]

            def runner(self, name):
                return None

            def get(self, job_id):
                return None

            def submit(self, spec):
                self.specs.append(spec)
                return SimpleNamespace(id="j1", status="queued", total=1)

        recorder = Recorder()
        real_context = agent_tools.ToolContext(
            config=Config(), jobs=recorder, scans=None, campaign=campaign,
            approved=set(), note=campaign.add_note)
        agent_tools._refuse_before_asking(real_context, "link_lobes", {"lobes": two})
        asked = {"lobes": two, "length": 20, "num_designs": 3, "seed": 5}
        check("a run that spends is stopped for approval until it is given",
              isinstance(_raises(lambda: agent_tools.run_tool(real_context, "link_lobes", asked)),
                         agent_tools.NeedsApproval) and not recorder.specs)
        real_context.approved.add(agent_tools.approval_key("link_lobes", asked))
        sent = agent_tools.run_tool(real_context, "link_lobes", asked)
        spec = recorder.specs[0]
        check("a real run submits one RFdiffusion motif job and says which",
              sent["job"] == "j1" and len(recorder.specs) == 1
              and spec["mode"] == "motif" and spec["model"] == "ec2", str(sent.get("job")))
        check("its contig is the plan's, on the one chain",
              spec["binder"]["contigs"] == "A1-60/20-20/A81-135", spec["binder"]["contigs"])
        sent_pdb = spec["target"]["pdb"]
        sent_seqs = sorted({int(l[22:26]) for l in sent_pdb.splitlines() if l.startswith("ATOM")})
        check("and the target sent is both lobes whole -- no crop took a residue",
              sent_seqs == list(range(1, 61)) + list(range(81, 136)), f"{len(sent_seqs)} residues")
        check("the options the caller gave are the ones that went",
              spec["run"]["numDesigns"] == 3 and spec["run"]["seed"] == 5)
        check("the reply carries the numbering and the job together",
              sent["numbering"]["lobe_2"] == "A81-135" and "assemble_complex" in sent["note"])
        big = {"lobes": two, "length": 600, "num_designs": 6}
        real_context.approved.add(agent_tools.approval_key("link_lobes", big))
        too_big = _raises(lambda: agent_tools.run_tool(real_context, "link_lobes", big))
        check("a job the time limit would kill is refused, though its contig is written out",
              isinstance(too_big, ToolError) and "cannot finish" in str(too_big),
              str(too_big)[:100])
        check("and nothing was submitted for it", len(recorder.specs) == 1)

        # ------------------------------------------------------------ the gate
        check("a dry run costs nothing, on any runner",
              agent_tools.cost_of(real_context, "link_lobes", {"lobes": two, "dry_run": True})
              == "none")
        check("a run on a GPU runner needs approval",
              agent_tools.cost_of(real_context, "link_lobes", {"lobes": two}) == "gpu")
        check("and one on mock does not",
              agent_tools.cost_of(real_context, "link_lobes",
                                  {"lobes": two, "runner": "mock"}) == "none")
        check("it is offered to the model with the same name and a required `lobes`",
              next(s for s in agent_tools.schemas() if s["name"] == "link_lobes")
              ["parameters"]["required"] == ["lobes"])

        # --------------------------------------------- a real protein was asked for
        honest = harness.agents.start("link two lobes into a real protein")
        harness.wait(honest, seconds=30)
        honest_context = agent_tools.ToolContext(
            config=Config(), jobs=Recorder(), scans=None, campaign=honest,
            approved=set(), note=honest.add_note)
        honest.write_file("lobe-n.pdb", piece(5, 64))
        honest.write_file("lobe-c.pdb", piece(93, 147))
        honest.write_file("fake.pdb", agent_tools.mock_design.mark_placeholder(piece(5, 64)))
        refused = _raises(lambda: agent_tools._refuse_before_asking(
            honest_context, "link_lobes", {"lobes": two, "runner": "mock"}))
        check("a mock linker is refused before anyone is asked to approve it",
              isinstance(refused, ToolError) and "real protein" in str(refused),
              str(refused)[:90])
        placeholder = _raises(lambda: agent_tools._refuse_before_asking(
            honest_context, "link_lobes",
            {"lobes": [{"file": "fake.pdb"}, {"file": "lobe-c.pdb"}]}))
        check("and so is a lobe no model chose, for that reason",
              isinstance(placeholder, ToolError) and "placeholder geometry" in str(placeholder),
              str(placeholder)[:80])
        check("a real linker over real lobes is not refused",
              agent_tools._refuse_before_asking(honest_context, "link_lobes", {"lobes": two})
              is None)
        wrong = SimpleNamespace(engines=("rfdiffusion3",))
        runs_only_rfd3 = agent_tools.ToolContext(
            config=Config(), jobs=SimpleNamespace(
                runner_names=lambda: ["rfd3", "ec2"], runner=lambda name: wrong),
            scans=None, campaign=honest, approved=set(), note=honest.add_note)
        engine = _raises(lambda: agent_tools._refuse_before_asking(
            runs_only_rfd3, "link_lobes", {"lobes": two, "runner": "rfd3"}))
        check("a runner that does not run RFdiffusion is refused, free and before asking",
              isinstance(engine, ToolError) and "RFdiffusion" in str(engine)
              and "rfdiffusion3" in str(engine), str(engine)[:90])
    finally:
        harness.close()


def test_density_map():
    """A map is not a molecule, and what it is for is sizing a design.

    The viewer could load EMD-25575 and the agent could not, because the
    handover takes text and a map is 32 MB of binary. It is also the one thing
    in the scene that answers the question the campaign kept getting wrong:
    how long a chain to diffuse. So the map goes to the node sidecar by path
    and comes back as numbers.
    """
    section("a density map")
    from proteincad import agent_tools, config, headless, mock_design
    from proteincad.agent import Campaign
    from proteincad.agent_tools import ToolError

    ready, _ = headless.available()
    if not ready:
        print("       skipping: needs node")
        return
    cached = ROOT / "data" / "cache" / "emd_25575.map.gz"
    if not cached.is_file():
        print("       skipping: no cached map to read")
        return

    home = Path(tempfile.mkdtemp(prefix="proteincad-map-"))
    campaign = Campaign.create(home, "design a rotor against the reference map")
    context = agent_tools.ToolContext(
        config=config.from_env(data_dir=ROOT / "data"), jobs=None, scans=None,
        campaign=campaign)
    campaign.write_binary("ref.map.gz", cached.read_bytes())

    found = agent_tools.run_tool(context, "open_map", {"file": "ref.map.gz"})
    check("a map opens without being parsed as a structure",
          found["grid"] == [200, 200, 200], str(found.get("grid")))
    check("its voxel spacing comes back", abs(found["voxel"] - 2.32) < 0.01,
          str(found.get("voxel")))
    check("the envelope is smaller than the box",
          found["envelope"]["extent"][0] < found["box"]["extent"][0],
          f"{found['envelope']['extent']} inside {found['box']['extent']}")
    check("and it says how many residues the density holds",
          found["holds"]["residues"] > 100, str(found["holds"].get("residues")))

    # The reason the number is worth anything: it moves the right way.
    loose = agent_tools.run_tool(context, "open_map", {"file": "ref.map.gz", "level": 0.8})
    tight = agent_tools.run_tool(context, "open_map", {"file": "ref.map.gz", "level": 3.0})
    check("a lower contour encloses more",
          loose["envelope"]["volume"] > tight["envelope"]["volume"],
          f"{loose['envelope']['volume']} vs {tight['envelope']['volume']}")
    check("and the residue estimate follows the volume",
          loose["holds"]["residues"] > tight["holds"]["residues"])

    empty = agent_tools.run_tool(context, "open_map", {"file": "ref.map.gz", "level": 99})
    check("a contour nothing reaches says so rather than returning an empty box",
          "nothing is above" in empty.get("note", ""), empty.get("note", "")[:60])
    check("and names the maximum it could have used",
          "maximum" in empty.get("note", ""))

    campaign.write_file("elsewhere.pdb", mock_design.to_pdb(
        mock_design.helical_bundle(40, seed=1), chain_id="A", title="a bundle"))
    unplaced = agent_tools.run_tool(context, "open_map", {
        "file": "ref.map.gz", "structure": "elsewhere.pdb"})
    check("a structure can be tested against the density",
          "fit" in unplaced and unplaced["fit"]["atoms"] > 0, str(unplaced.get("fit"))[:60])
    check("and a structure in another frame is called that, not scored as a bad fit",
          "not in the same frame" in unplaced["fit"]["note"],
          unplaced["fit"]["note"][:70])

    missing = _raises(lambda: agent_tools.run_tool(context, "open_map", {"file": "no.map"}))
    check("a map that is not there refuses readably", isinstance(missing, ToolError))
    nothing = _raises(lambda: agent_tools.run_tool(context, "open_map", {}))
    check("and so does asking for no map at all", isinstance(nothing, ToolError),
          str(nothing)[:60])
    shutil.rmtree(home, ignore_errors=True)


def test_mock_is_refused():
    """Asked for a protein, the agent may not hand back scaffolding.

    A campaign asked for a de novo ion-driven motor, lost five GPU jobs to
    RFdiffusion, and finished by running a real ProteinMPNN over the mock ring
    in its workspace and saving it. Every number in the report was true and the
    thing it described cannot be built. The instruction not to do this had been
    in the prompt for a session already, which is why this is a refusal.
    """
    section("mock is refused when a protein was asked for")
    from proteincad.agent_tools import dry_run_asked

    for goal in ("design a brand new de novo protein motor",
                 "make me a C10 rotor that works in an ion gradient",
                 "design a channel to test my hypothesis about selectivity",
                 "build a binder against ubiquitin"):
        check(f"a protein is asked for: {goal[:44]}", not dry_run_asked(goal))
    for goal in ("mock up the pipeline first",
                 "do a dry run of the whole loop",
                 "check the plumbing without the GPU",
                 "smoke test the design path",
                 "build a placeholder ring so I can see the panel"):
        check(f"a dry run is asked for: {goal[:44]}", dry_run_asked(goal))

    from proteincad import agent_tools
    from proteincad.agent_tools import ToolError, _refuse_mock

    class Jobs:
        def __init__(self, names):
            self._names = names

        def runner_names(self):
            return self._names

    def context(goal, runners):
        return agent_tools.ToolContext(
            config=types.SimpleNamespace(runner="mock"), jobs=Jobs(runners),
            scans=None, campaign=types.SimpleNamespace(state={"goal": goal}))

    real = context("design a de novo motor", ["cloud", "mock"])
    refusal = _raises(lambda: _refuse_mock(real, "mock", "designing a backbone"))
    check("mock is refused when a real runner exists", isinstance(refusal, ToolError))
    check("and the refusal names the real runner to use instead",
          "`cloud`" in str(refusal), str(refusal)[:110])
    check("and says a failure is a legitimate answer",
          "say that plainly and say why" in str(refusal))
    check("the real runner itself is never refused",
          _refuse_mock(real, "cloud", "designing a backbone") is None)

    none = context("design a de novo motor", ["mock"])
    bare = _raises(lambda: _refuse_mock(none, "mock", "designing a backbone"))
    check("with no real runner at all it is still refused", isinstance(bare, ToolError))
    check("and the answer it asks for is the honest one",
          "Say that plainly as your answer" in str(bare), str(bare)[:110])
    check("and it says a mock is not a smaller version of the answer",
          "not a smaller version of the answer" in str(bare))

    dry = context("mock dry run of the pipeline", ["cloud", "mock"])
    check("a dry run that was asked for is allowed",
          _refuse_mock(dry, "mock", "designing a backbone") is None)


def test_runner_cannot_run_it():
    """A runner that is one hosted model gets told so before the user pays.

    `forge` is ESM3 over the API: it designs a backbone and cannot run
    RFdiffusion or the folding check. Discovering that from a refused job is
    discovering it after the approval, which is the wrong end -- so the
    refusal sits above the gate with the mock one, for the same reason.
    """
    section("a runner that cannot run the job says so first")
    from proteincad import agent_tools, design
    from proteincad.agent_tools import ToolError, _refuse_wrong_runner, run_tool

    runners = {"mock": design.MockRunner(),
               "forge": design.ForgeRunner("https://biohub.ai", "tok-not-real")}
    jobs = types.SimpleNamespace(runners=runners, runner=runners.get,
                                 runner_names=lambda: sorted(runners))

    def context(default="forge", goal="design a de novo motor"):
        return agent_tools.ToolContext(
            config=types.SimpleNamespace(runner=default), jobs=jobs, scans=None,
            campaign=types.SimpleNamespace(state={"goal": goal}))

    named = _raises(lambda: _refuse_wrong_runner(
        context(), "submit_design", "forge", {"engine": "rfdiffusion"}))
    check("RFdiffusion on an ESM3-only runner is refused",
          isinstance(named, ToolError), str(named)[:90])
    check("and the refusal names the engine that would work",
          "esm3" in str(named), str(named)[:110])
    check("and lists what this deployment actually has",
          "forge" in str(named) and "mock" in str(named), str(named)[-80:])

    implied = _raises(lambda: _refuse_wrong_runner(
        context(), "submit_design", "", {"engine": "rfdiffusion"}))
    check("the default runner is checked too, not only a named one",
          isinstance(implied, ToolError),
          "a job that names no runner still goes somewhere")

    folding = _raises(lambda: _refuse_wrong_runner(
        context(), "fold_design", "forge", {}))
    check("the folding check is refused on a runner that cannot fold",
          isinstance(folding, ToolError), str(folding)[:90])
    check("and it says what ESM3 does return instead of inventing a number",
          "ptm" in str(folding) and "plddt" in str(folding), str(folding)[:120])
    check("while being honest that it is not a second opinion",
          "confidence in its own answer" in str(folding))

    check("ESM3 on the ESM3 runner is allowed",
          _refuse_wrong_runner(context(), "submit_design", "forge",
                               {"engine": "esm3"}) is None)
    check("and a runner with no declared limits takes anything",
          _refuse_wrong_runner(context(), "submit_design", "mock",
                               {"engine": "rfdiffusion"}) is None)

    # The ordering that matters: this has to fire before the approval gate, or
    # the user is asked to pay for a job that is already going to be rejected.
    asked = []

    def gate(*args, **kwargs):
        asked.append(args)
        raise AssertionError("approval was asked for a job that cannot run")

    original = agent_tools.cost_of
    agent_tools.cost_of = lambda *a, **k: "gpu"
    try:
        early = _raises(lambda: run_tool(context(), "submit_design",
                                         {"engine": "rfdiffusion"}))
    finally:
        agent_tools.cost_of = original
    check("the refusal beats the approval gate to it",
          isinstance(early, ToolError) and "rfdiffusion" in str(early),
          f"{type(early).__name__}: {str(early)[:70]}")

    catalogue = agent_tools.run_tool(context(), "design_catalogue", {})
    limits = catalogue.get("runner_limits") or {}
    check("the catalogue tells the agent which runners are narrow",
          "forge" in limits, ", ".join(sorted(limits)))
    check("naming the engines each one has",
          limits.get("forge", {}).get("engines") == ["esm3"],
          str(limits.get("forge")))
    check("and whether it can close the loop with a fold",
          limits.get("forge", {}).get("can_fold") is False)
    check("a runner that can do everything is not listed as a limit",
          "mock" not in limits, "only the exceptions are worth the tokens")


def test_ligandmpnn_stage_two():
    """Choosing the sequence with LigandMPNN: the arguments, the routing, the refusals.

    The runner it adds is the odd one -- stage two's first half and none of its
    second -- so most of what is checked here is that nothing treats it as either
    a runner that folds or one that does nothing: it is chosen when nothing else
    can fold and is never chosen over something that can, it does not stop for
    approval, and it is refused what it cannot do before anybody is asked.
    """
    section("LigandMPNN chooses the sequence")
    from proteincad import agent_tools, design
    from proteincad.agent_tools import ToolError, _refuse_wrong_runner, run_tool

    schemas = agent_tools.schemas()
    fold = schemas_by_name(schemas)["fold_design"]
    props = fold["parameters"]["properties"]
    check("fold_design takes the three arguments",
          {"sequencer", "noise", "side_chain_context"} <= set(props),
          ", ".join(sorted(k for k in props if k in ("sequencer", "noise", "side_chain_context"))))
    check("a sequencer is one of three names, and `auto` is one of them",
          props["sequencer"]["enum"] == ["auto", "proteinmpnn", "ligandmpnn"])
    check("a noise is one of the four checkpoints there are",
          props["noise"]["enum"] == [0.05, 0.1, 0.2, 0.3])
    check("and the description says what auto does and what not to read into the numbers",
          "`auto` (the default)" in fold["description"] and "not a fold check" in fold["description"]
          and "not an affinity" in fold["description"])
    check("and states the one rule for ties, because breaking it fails silently",
          "only some of the chains of a tie" in fold["description"]
          and "hold the same positions in every chain" in fold["description"])
    check("and that the local runner does not fold",
          "does NOT fold" in fold["description"])

    ligand = design.LigandMpnnRunner(python="/nowhere", weights="/nowhere")
    check("the local runner is stage two's first half and not its second",
          ligand.does_sequence and not ligand.does_fold and ligand.name == "ligandmpnn")
    check("and is not what a design job goes to by default",
          "ligandmpnn" not in design.REAL_RUNNERS)

    class Stub:
        """Anything with a name that folds, or does not, the way the real ones declare."""
        def __init__(self, folds=True, engines=()):
            self.does_fold, self.engines = folds, engines

    def world(*extra, model="rfd3", goal="design a de novo motor", default="mock"):
        runners = {"mock": design.MockRunner(), "rfd3": Stub(folds=False, engines=("rfdiffusion3",)),
                   "ligandmpnn": ligand}
        runners.update({name: Stub() for name in extra})
        job = types.SimpleNamespace(spec={"model": model}, id=4)
        jobs = types.SimpleNamespace(runners=runners, runner=runners.get,
                                     runner_names=lambda: sorted(runners),
                                     get=lambda number: job if int(number) == 4 else None)
        return agent_tools.ToolContext(
            config=types.SimpleNamespace(runner=default), jobs=jobs, scans=None,
            campaign=types.SimpleNamespace(state={"goal": goal}))

    pick = lambda context, **arguments: agent_tools._fold_runner(context, {"job": 4, **arguments})
    check("a design drawn here, with nothing that folds, is sequenced by LigandMPNN",
          pick(world()) == "ligandmpnn", pick(world()))
    check("and so when it is asked for by name", pick(world(), sequencer="ligandmpnn") == "ligandmpnn")
    check("but not when ProteinMPNN is, because that runner has no ProteinMPNN",
          pick(world(), sequencer="proteinmpnn") == "rfd3")
    check("a runner that folds is preferred: the check is the point of stage two",
          pick(world("cloud")) == "cloud", pick(world("cloud")))
    check("and one that folds and is the job's own is kept",
          pick(world("ec2", model="ec2")) == "ec2")
    check("the mock is not what a campaign for a real protein is given when this exists",
          pick(world(model="mock"), sequencer="ligandmpnn") == "ligandmpnn"
          and pick(world(model="mock")) == "ligandmpnn")
    check("unless the campaign asked for a dry run, which is what the mock is for",
          pick(world(model="mock", goal="a dry run of the pipeline")) == "mock")
    check("and named runners are taken as named",
          agent_tools._fold_runner(world(), {"runner": "rfd3"}) == "rfd3")

    check("it is refused nothing it can do",
          _refuse_wrong_runner(world(), "fold_design", "ligandmpnn", {"job": 4}) is None)
    named = _raises(lambda: _refuse_wrong_runner(
        world(), "fold_design", "ligandmpnn", {"job": 4, "sequencer": "proteinmpnn"}))
    check("and ProteinMPNN named on it is refused, with the way out",
          isinstance(named, ToolError) and "name a runner that has ProteinMPNN" in str(named),
          str(named)[:100])
    for key, value in (("fold_with", "complex"), ("folder", "boltz1"), ("score_site", True)):
        said = _raises(lambda: _refuse_wrong_runner(
            world(), "fold_design", "ligandmpnn", {"job": 4, key: value}))
        check(f"`{key}` asks for a fold or a PLACER run, which it does not do",
              isinstance(said, ToolError) and "does not fold" in str(said)
              and "second job on a runner with a GPU" in str(said), str(said)[:90])
    check("while the defaults of those arguments are not asking",
          _refuse_wrong_runner(world(), "fold_design", "ligandmpnn",
                               {"job": 4, "fold_with": "binder", "folder": "auto"}) is None)
    check("and a runner that cannot fold and cannot sequence is refused as before",
          isinstance(_raises(lambda: _refuse_wrong_runner(
              world(), "fold_design", "rfd3", {"job": 4})), ToolError))

    check("it costs nothing, so it is free", "ligandmpnn" in agent_tools.FREE_RUNNERS)
    check("a sequence job that goes there does not stop for approval",
          agent_tools._free_fold(world(), {"job": 4}) is True
          and agent_tools._free_fold(world(), {"job": 4, "runner": "ligandmpnn"}) is True)
    check("one that goes to a card does",
          agent_tools._free_fold(world("cloud"), {"job": 4}) is False
          and agent_tools._free_fold(world("cloud"), {"job": 4, "runner": "cloud"}) is False)
    check("and ProteinMPNN named is not made free by this runner's existing",
          agent_tools._free_fold(world(), {"job": 4, "sequencer": "proteinmpnn"}) is False)

    # Through the gate, as the tool runs: the refusal is above the approval.
    asked = _raises(lambda: run_tool(world(), "fold_design",
                                     {"job": 4, "runner": "ligandmpnn", "sequencer": "proteinmpnn"}))
    check("the refusal comes before any approval is asked for",
          isinstance(asked, ToolError), f"{type(asked).__name__}: {str(asked)[:70]}")

    limits = agent_tools.run_tool(world(), "design_catalogue", {}).get("runner_limits", {})
    check("the catalogue says the runner can sequence and cannot fold",
          limits.get("ligandmpnn", {}).get("can_fold") is False
          and limits.get("ligandmpnn", {}).get("can_sequence") is True, str(limits.get("ligandmpnn")))
    check("and says it only of the runners that can",
          "can_sequence" not in limits.get("rfd3", {}))

    # The settings reach the spec, and the spec's own refusals reach the agent.
    note = agent_tools._sequencer_note(world(), "ligandmpnn", {"run": {"noise": 0.2}})
    check("the reply says which designer, at what noise, and that nothing is folded",
          note["sequencer"] == "ligandmpnn" and note["noise"] == 0.2 and note["folds"] is False
          and "second `fold_design` on a runner with a GPU" in note["sequences_only"], str(note)[:90])
    other = agent_tools._sequencer_note(world("cloud"), "cloud", {"run": {}})
    check("and for a runner that folds says `auto`, and nothing about folding",
          other == {"sequencer": "auto"}, str(other))
    check("how to read a LigandMPNN design is one sentence, said where it is handed over",
          "not a fold check" in agent_tools.LIGANDMPNN_READING
          and "ligand_bound_residues" in agent_tools.LIGANDMPNN_READING)

    from proteincad import design as design_module, mock_design
    pdb = mock_design.assembly_to_pdb(mock_design.symmetric_assembly(60, 3, seed=2))
    spec = design_module.build_fold_spec_for_text(
        pdb, "ring.pdb", None, {"sequencer": "ligandmpnn", "noise": 0.2, "sideChains": True})
    check("the settings the agent builds are the ones the worker reads",
          spec["run"].get("sequencer") == "ligandmpnn" and spec["run"].get("noise") == 0.2
          and spec["run"].get("sideChains") is True, str(spec["run"]))
    check("and naming ProteinMPNN with them is a sentence, not a spec",
          "settings of LigandMPNN" in str(_raises(lambda: design_module.build_fold_spec_for_text(
              pdb, "ring.pdb", None, {"sequencer": "proteinmpnn", "noise": 0.2}))))


def test_placeholder_travels():
    """Mock geometry stays recognisable after the tools rebuild the file.

    The campaign that prompted this ran a real ProteinMPNN on the mock ring in
    its workspace and saved the result. Nothing warned, because the warning
    keyed off the runner -- which was `cloud` -- and the marker the mock writer
    puts in the header had already been stripped by `make_ring`, which composes
    a header of its own.
    """
    section("placeholder geometry stays marked")
    from proteincad import mock_design

    born = mock_design.to_pdb(mock_design.helical_bundle(30, seed=1),
                              title="proteinCAD placeholder bundle, 30 residues")
    check("a mock backbone says so in its own header", mock_design.is_placeholder(born))

    rebuilt = ("TITLE     proteinCAD C10 ring: B about A\n"
               "REMARK   1 Written by proteinCAD\n"
               + "\n".join(line for line in born.splitlines()
                           if line.startswith(("ATOM", "TER", "END"))))
    check("a geometry tool's own header loses it",
          not mock_design.is_placeholder(rebuilt),
          "which is exactly how a mock ring reached ProteinMPNN unannounced")
    marked = mock_design.mark_placeholder(rebuilt)
    check("and putting it back is what carries it through",
          mock_design.is_placeholder(marked))
    check("marking twice does not duplicate the remark",
          mock_design.mark_placeholder(marked).count(mock_design.PLACEHOLDER_REMARK) == 1)
    check("the TITLE stays the first line",
          marked.splitlines()[0].startswith("TITLE"),
          "a REMARK before TITLE is not a PDB header")

    # The second signal: the instructions tell the agent to put `mock` or
    # `placeholder` in the name of anything it saves from a mock runner, which
    # makes the name a declared convention rather than a guess -- and a file
    # written before the marker was carried has only its name left.
    import re
    hit = lambda stem: any(  # noqa: E731
        re.search(rf"(?:^|[^a-z]){word}(?:[^a-z]|$)", stem.lower())
        for word in ("mock", "placeholder"))
    for name in ("axle_rotor_ring_c10_mock", "full_motor_with_stator_mock",
                 "ring_placeholder_v2"):
        check(f"the naming convention is read on {name}", hit(name))
    for name in ("mockingbird_ring", "hammock", "smocked", "job1-seq_03"):
        check(f"but {name} is not a placeholder", not hit(name))


def main() -> int:
    print("proteinCAD agent checks")
    test_transport()
    test_no_key()
    test_providers()
    test_claude()
    test_claude_campaign()
    test_queued_message_survives()
    test_model_list_is_whole()
    test_model_menu()
    test_agent_effort()
    test_headless()
    test_panel_is_mounted()
    test_campaign_record()
    test_tool_catalogue()
    test_every_tool_runs()
    test_link_lobes()
    test_rotor_not_binder()
    test_carries_work_forward()
    test_earlier_campaigns()
    test_hosted_gpu()
    test_cannot_finish()
    test_density_map()
    test_mock_is_refused()
    test_runner_cannot_run_it()
    test_ligandmpnn_stage_two()
    test_placeholder_travels()
    test_instructions()
    test_stop_check()
    test_budget()
    test_empty_search()
    test_current_scene()
    test_gate()
    test_approval_runs_it()
    test_auto_approve()
    test_replay()
    test_tool_errors()
    test_truncated()
    test_cancel()
    test_delete_campaign()
    test_api_routes()

    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
