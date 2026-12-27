---
name: drive-proteincad
description: Use when designing proteins with proteinCAD's tools from this session (the proteincad MCP server): which call comes first, how GPU spending is approved, and which playbook to load. Same tools and playbooks the in-app agent Bob uses.
---

# Drive proteinCAD over MCP

`.mcp.json` registers the `proteincad` server (`python3 -m proteincad.mcp`; or `./proteincad-mcp` by absolute path from any client). Its tools are the ones the in-app agent has, run through the same `run_tool`, refusals and approval gate.

1. **Start with `start_campaign(goal)`.** It opens a workspace and a record (the same ones the panel lists) and returns the playbooks matching the goal in full. Follow them; where one says "do not ask", do not.
2. **Free before paid.** `design_catalogue`, `gpu_status`, `build_spec` (quote `model_input` back) before any job. A tool that costs GPU time is refused with an `approval_key`; ask the owner; only after they agree call `approve_spend(key)`. Never use it to get past a refusal on your own.
3. **Every number you report comes from a tool result.** Never present mock geometry or a poly-glycine scaffold as a design. Say what was verified, where, and what was not.
4. **Earlier work is on record:** `list_campaigns`, `read_record` with `campaign`, `open_structure`. Do not repeat a recorded dead end.
5. `list_skills` / `load_skill` list the rest; the same text is the MCP prompts and `proteincad://skills/<name>` resources. `./campaign brief -c <id>` is the project's own memory for THIS repository's work; it is not Bob's.
