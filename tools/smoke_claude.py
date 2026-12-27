#!/usr/bin/env python3
"""A real call to the Claude API, to see what the stand-ins cannot.

    PROTEINCAD_ANTHROPIC_KEY_FILE=~/.proteincad/anthropic-key python3 tools/smoke_claude.py

Every Claude test in this repository runs against a stand-in server written from the
documentation. They prove this code does what it means to; they cannot prove the API
accepts what is sent. Until something like this has been run, "Claude is a working
provider" means "Claude would work if the documentation is right". It costs a few
cents (three small requests at low effort) and changes nothing.

What it settles, each as one line:

  1. the key reaches the API and sees the model (GET /models)
  2. a tool-use turn: the model is given `list_skills`, asked to call it, and the
     call comes back well-formed
  3. prompt caching: a second identical-prefix turn reads from the cache
  4. the web tools: whether `web_search_20260318` and `web_fetch_20260318` were accepted
     or the API made the code fall back (the `dropped` list says which, and why)
  5. what the playbook index added to the prompt, in tokens (count_tokens)

Nothing here is retried silently: a refusal is printed with the API's own words.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from proteincad import agent, agent_tools, llm  # noqa: E402


def line(ok, what, detail=""):
    print(f"  {'ok  ' if ok else 'FAIL'} {what}" + (f"  ({detail})" if detail else ""))
    return ok


def main(argv) -> int:
    name = argv[0] if argv else llm.ANTHROPIC_DEFAULT_MODEL
    settings = llm.Settings.from_env(name)
    settings.effort = "low"            # a smoke test, not a campaign
    settings.web_fetch = True          # off by default; this is the one place it is tried
    model = llm.build_model(settings)
    if not isinstance(model, llm.AnthropicModel):
        print(f"{name!r} is not a Claude model")
        return 2
    if not model.configured:
        print(model.why_not())
        return 2
    print(f"model {name}, effort low, base {settings.base_url}")
    good = True

    checked = model.check()
    good &= line(checked.get("ok"), "the key reaches the API and sees this model",
                 str(checked.get("why") or "")[:140])
    if not checked.get("ok"):
        return 1

    skill_tools = [t for t in agent_tools.schemas() if t["name"] in ("list_skills", "load_skill")]
    instructions = agent._instructions()
    try:
        first = model.respond(
            instructions=instructions, tools=skill_tools,
            items=[llm.user_message("Call list_skills now, then wait for the answer. "
                                    "Do nothing else.")])
    except llm.LlmError as error:
        good &= line(False, "a tool-use turn", str(error)[:300])
        return 1
    good &= line(bool(first["calls"]) and first["calls"][0]["name"] == "list_skills",
                 "a tool-use turn comes back with the call well-formed",
                 json.dumps(first["calls"])[:120])
    print(f"      usage {first['usage']}  dropped {model.settings.dropped}")

    items = [llm.user_message("Call list_skills now, then wait for the answer. Do nothing else.")]
    for call in first["calls"]:
        items += [llm.function_call(call["call_id"], call["name"], call["arguments"]),
                  llm.function_output(call["call_id"], json.dumps(agent_tools.skills.listing()))]
    second = model.respond(instructions=instructions, tools=skill_tools, items=items,
                           previous_id=first["id"], thread=first.get("thread"))
    good &= line(second["usage"].get("cached", 0) > 0,
                 "the second turn reads the instructions from the cache",
                 f"cached {second['usage'].get('cached', 0)} of {second['usage'].get('input', 0)}")

    research = model.respond(
        instructions="You answer in one sentence.", tools=[],
        items=[llm.user_message(
            "Fetch https://data.rcsb.org/rest/v1/core/entry/1UBQ and tell me the entry's "
            "title. Use the web_fetch tool.")])
    dropped = list(model.settings.dropped)
    good &= line(research["searches"] > 0, "a web turn used a web tool",
                 f"{research['searches']} server tool use(s)")
    good &= line("web_fetch" not in dropped, "web_fetch_20260318 was accepted",
                 "refused, so the code dropped it" if "web_fetch" in dropped else "")
    good &= line("web_search_dynamic" not in dropped and "web_search" not in dropped,
                 "web_search_20260318 was accepted",
                 f"dropped: {dropped}" if dropped else "")
    print(f"      answer: {research['text'][:160]!r}")
    # The cap is a request parameter; this is where it is seen to hold. One short
    # page, one tool-less instruction: input far past the cap means it did not.
    print(f"      input tokens on the web turn: {research['usage'].get('input', 0)} "
          f"(page cap {llm.WEB_FETCH_MAX_TOKENS}, {llm.WEB_FETCH_MAX_USES} fetches)")

    try:
        body = model._request(instructions, [{"role": "user", "content": "x"}],
                              agent_tools.schemas(), "")
        body = {k: body[k] for k in ("model", "system", "messages", "tools") if k in body}
        counted = model._post("/messages/count_tokens", body)
        with_index = int(counted.get("input_tokens", 0))
        body["system"] = [{"type": "text",
                           "text": instructions.split("\n\nPLAYBOOKS")[0]}]
        without = int(model._post("/messages/count_tokens", body).get("input_tokens", 0))
        line(True, "the playbook index in the prompt costs", f"{with_index - without} tokens "
             f"of {with_index}")
    except llm.LlmError as error:
        line(False, "counting tokens", str(error)[:200])

    print("PASS" if good else "SOMETHING FAILED: read the lines above")
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
