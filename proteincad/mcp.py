"""proteinCAD as an MCP server: the design agent's tools and playbooks, for any client.

    python3 -m proteincad.mcp

speaks the Model Context Protocol over stdio (newline-delimited JSON-RPC), so Claude
Code, Claude Desktop, ChatGPT's desktop connectors, or anything else that speaks
MCP can drive the same tools the in-app agent drives -- and read the same playbooks.
That is the point of it: the agent in the page and an agent in somebody's terminal
are two drivers of one design loop, not two products.

What is exposed, and what is not:

  * every tool in `agent_tools.TOOLS`, under its own name. The in-app agent has no
    privileged path to the GPU and neither does this: the same `run_tool`, the same
    refusals, the same approval gate.
  * `start_campaign(goal)`: opens a campaign (a workspace and a record, the same
    directory the panel lists) and returns the playbooks the goal matches, so a
    client that has never heard of them gets them anyway.
  * `approve_spend(key)`: the approval gate. A tool that costs GPU time is refused
    with the reason and a key; the person approves by letting this call through in
    their client's own permission prompt. It is a separate tool precisely so that
    prompt exists: a client that auto-approves every call has decided that for
    itself, not been tricked into it.
  * resources: each playbook, the agent's instructions, the campaign's notes.
  * prompts: each playbook, so it is one slash command away.

Not exposed: anything that is not a tool the agent already has. No file-system
access, no shell, nothing that reaches the router.

Standard library only, like the rest of this repository. Protocol output goes to
the real stdout and nothing else may: a stray `print` inside a tool would corrupt
the stream, so stdout is pointed at stderr for the whole run and the protocol
writes to a saved handle.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from pathlib import Path

from . import agent, agent_tools, headless, skills
from .agent_tools import NeedsApproval, ToolError

SERVER_NAME = "proteincad"
SERVER_VERSION = "1"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
# A result larger than this is saved to the campaign and summarised, as the loop
# does for the model: a megabyte of coordinates in a tool result is a client that
# stops answering.
RESULT_CHARS = 60_000

INSTRUCTIONS = (
    "proteinCAD designs protein machines: rotors, hinges, ion-gated switches. Call "
    "`start_campaign` with the goal first -- it returns the playbooks that match, which "
    "say which tools to call in which order and what to do when a gate fails without "
    "asking. `list_skills` / `load_skill` find the others. Every number you report must "
    "have come from a tool result. A tool that costs GPU time is refused until the person "
    "approves it with `approve_spend`; do not work round that. Never present mock "
    "geometry or a poly-glycine scaffold as a design."
)

EXTRA_TOOLS = [
    {
        "name": "start_campaign",
        "description": (
            "Open a design campaign for this goal: a workspace for the files and a record of "
            "what was tried. Returns the playbooks that match the goal, in full. Call it first. "
            "Free. Calling it again starts another campaign."),
        "inputSchema": {
            "type": "object",
            "properties": {"goal": {"type": "string",
                                    "description": "What to build, in the person's words"}},
            "required": ["goal"],
        },
    },
    {
        "name": "approve_spend",
        "description": (
            "Approve ONE refused request that spends GPU time or money, by the key the "
            "refusal gave, and run it. This is the person's decision: call it only after "
            "they have seen the refusal's reason, never to get past a refusal on your own."),
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string",
                                   "description": "The approval key from the refusal, exactly"}},
            "required": ["key"],
        },
    },
]


class Session:
    """What one run of the server holds: the context, the campaign, and what is waiting."""

    def __init__(self):
        self._context = None
        self._campaign = None
        self._agent = None
        self.pending: dict = {}          # approval key -> (tool, arguments)
        self.calls = 0
        self.lock = threading.Lock()

    # ------------------------------------------------------------ lazily built

    @property
    def context(self):
        if self._context is None:
            from .config import from_env
            from .server import Context
            self._context = Context(from_env())
        return self._context

    def campaign(self, goal: str = ""):
        if self._campaign is None or goal:
            resumed = os.environ.get("PROTEINCAD_MCP_CAMPAIGN", "").strip()
            if resumed and not goal:
                directory = Path(self.context.config.agents_dir) / resumed
                self._campaign = agent.Campaign.load(directory)
            if self._campaign is None or goal:
                self._campaign = agent.Campaign.create(
                    Path(self.context.config.agents_dir),
                    goal or "Driven over MCP, no goal given yet",
                    budget={"turns": 10_000, "tool_calls": 10_000})
            self._agent = agent.Agent(self._campaign, self.context, None)
        return self._campaign

    def tool_context(self):
        self.campaign()
        return self._agent._tool_context()


# ------------------------------------------------------------------ the tools


def _text(value, *, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": value if isinstance(value, str)
                         else json.dumps(value, default=str, indent=1)}],
            "isError": bool(error)}


def _tool_list() -> list:
    out = []
    for name, entry in agent_tools.TOOLS.items():
        description = entry["description"].strip()
        if entry.get("cost") == "gpu":
            description += ("\n\n[Costs GPU time. Refused until the person approves it with "
                            "`approve_spend`, unless the arguments make it free.]")
        if entry.get("cost") == "long":
            # The line is the tool's own: ten minutes for the OpenMM pair (docs/relax.md),
            # fifteen for `fastdesign`, which the owner set apart on 26 Dec 2026 because
            # its estimate runs 1.0x to 3.9x above the real wall time.
            line = "fifteen" if name == "fastdesign" else "ten"
            description += (f"\n\n[A run estimated at over {line} minutes of this computer is "
                            "refused until the person approves it with `approve_spend`; shorter "
                            "runs need no approval.]")
        schema = dict(entry["parameters"] or {"type": "object", "properties": {}})
        schema.setdefault("type", "object")
        out.append({"name": name, "description": description, "inputSchema": schema})
    return out + EXTRA_TOOLS


def _shaped(session: Session, name: str, result) -> dict:
    """A result as a client can hold it: whole when small, filed when large."""
    text = json.dumps(result, default=str, indent=1)
    if len(text) <= RESULT_CHARS:
        return _text(text)
    session.calls += 1
    file = f"mcp-result-{session.calls:04d}-{name}.json"
    session.campaign().write_file(file, text)
    return _text(text[:RESULT_CHARS] + f"\n... [{len(text) - RESULT_CHARS} more characters; "
                 f"the whole result is the workspace file {file}]")


def run(session: Session, name: str, arguments: dict) -> dict:
    if name == "start_campaign":
        goal = str((arguments or {}).get("goal") or "").strip()
        if not goal:
            return _text("say what the goal is", error=True)
        campaign = session.campaign(goal)
        matched = skills.match(goal)
        return _text({
            "campaign": campaign.state["id"],
            "playbooks": [skills.loaded(n, None) for n in matched],
            "also": [n for n in sorted(skills.load_all()) if n not in matched],
        })
    if name == "approve_spend":
        key = str((arguments or {}).get("key") or "")
        asked = session.pending.pop(key, None)
        if not asked:
            return _text("no refused request has that key. Run the tool first; the refusal "
                         "gives the key.", error=True)
        tool, args = asked
        context = session.tool_context()
        context.approved.add(key)
        return run_tool_call(session, tool, args, approved=True)
    return run_tool_call(session, name, arguments or {})


def run_tool_call(session: Session, name: str, arguments: dict, approved: bool = False) -> dict:
    if name not in agent_tools.TOOLS:
        return _text(f"there is no tool called {name!r}", error=True)
    context = session.tool_context()
    key = agent_tools.approval_key(name, arguments)
    if approved:
        context.approved.add(key)
    call = {"call_id": f"mcp-{session.calls}", "name": name, "arguments": arguments}
    session.calls += 1
    campaign = session.campaign()
    campaign.append({"type": "call", "call_id": call["call_id"], "name": name,
                     "arguments": arguments,
                     "cost": agent_tools.cost_of(context, name, arguments)})
    try:
        result = agent_tools.run_tool(context, name, arguments)
    except NeedsApproval as gate:
        session.pending[key] = (name, arguments)
        message = {"error": f"{name} needs approval: {gate.why}",
                   "approval_key": key,
                   "next": "Ask the person. If they agree, call `approve_spend` with "
                           "this `approval_key`."}
        session._agent._answer(call, message, ok=False)
        return _text(message, error=True)
    except (ToolError, headless.HeadlessError) as error:
        session._agent._answer(call, {"error": str(error)}, ok=False)
        return _text({"error": str(error)}, error=True)
    except Exception as error:  # a bug in a tool: the client is told, the record has it
        session._agent._answer(call, {"error": f"{type(error).__name__}: {error}"}, ok=False)
        traceback.print_exc(file=sys.stderr)
        return _text({"error": f"{type(error).__name__}: {error}"}, error=True)
    session._agent._remember(name, result)
    session._agent._answer(call, result, ok=True)
    if agent_tools.cost_of(context, name, arguments) == "gpu":
        spent = campaign.state["spent"]
        spent["gpu_jobs"] = int(spent.get("gpu_jobs", 0)) + 1
        campaign.save()
    return _shaped(session, name, result)


# ----------------------------------------------------------- resources, prompts


def _resources() -> list:
    out = [{"uri": "proteincad://instructions", "name": "The design agent's instructions",
            "mimeType": "text/markdown",
            "description": "What the in-app agent is told on every turn."}]
    for name, skill in skills.load_all().items():
        out.append({"uri": f"proteincad://skills/{name}", "name": f"Playbook: {name}",
                    "mimeType": "text/markdown", "description": skill.description})
    return out


def _read_resource(uri: str) -> list | None:
    if uri == "proteincad://instructions":
        return [{"uri": uri, "mimeType": "text/markdown", "text": agent._instructions()}]
    if uri.startswith("proteincad://skills/"):
        found = skills.loaded(uri.rsplit("/", 1)[1])
        if found:
            return [{"uri": uri, "mimeType": "text/markdown", "text": found["playbook"]}]
    return None


def _prompts() -> list:
    return [{"name": name, "description": skill.description}
            for name, skill in skills.load_all().items()]


def _get_prompt(name: str) -> dict | None:
    found = skills.loaded(name)
    if not found:
        return None
    return {"description": found["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": (
                f"Follow this playbook for the work in hand.\n\n{found['playbook']}")}}]}


# --------------------------------------------------------------------- protocol


def handle(session: Session, message: dict) -> dict | None:
    """One JSON-RPC message in, its reply out (None for a notification)."""
    method = message.get("method")
    ident = message.get("id")
    params = message.get("params") or {}

    def reply(result):
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def fail(code, text):
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": text}}

    if ident is None:                        # a notification: nothing to answer
        return None
    if method == "initialize":
        asked = str(params.get("protocolVersion") or "")
        return reply({
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False},
                             "resources": {"listChanged": False, "subscribe": False},
                             "prompts": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return reply({})
    if method == "tools/list":
        return reply({"tools": _tool_list()})
    if method == "tools/call":
        with session.lock:
            return reply(run(session, str(params.get("name") or ""),
                             params.get("arguments") or {}))
    if method == "resources/list":
        return reply({"resources": _resources()})
    if method == "resources/read":
        contents = _read_resource(str(params.get("uri") or ""))
        return reply({"contents": contents}) if contents else fail(-32002, "no such resource")
    if method == "prompts/list":
        return reply({"prompts": _prompts()})
    if method == "prompts/get":
        got = _get_prompt(str(params.get("name") or ""))
        return reply(got) if got else fail(-32602, "no such prompt")
    return fail(-32601, f"method not found: {method}")


def serve(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    out = stdout or sys.stdout
    session = Session()
    if stdout is None:
        sys.stdout = sys.stderr          # nothing but the protocol may write to the real one
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            out.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": -32700, "message": "parse error"}}) + "\n")
            out.flush()
            continue
        batch = message if isinstance(message, list) else [message]
        replies = []
        for item in batch:
            try:
                answer = handle(session, item) if isinstance(item, dict) else None
            except Exception as error:
                traceback.print_exc(file=sys.stderr)
                answer = {"jsonrpc": "2.0", "id": item.get("id") if isinstance(item, dict) else None,
                          "error": {"code": -32603, "message": f"{type(error).__name__}: {error}"}}
            if answer is not None:
                replies.append(answer)
        if replies:
            out.write(json.dumps(replies if isinstance(message, list) else replies[0],
                                 default=str) + "\n")
            out.flush()
    return 0


def main() -> int:
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
