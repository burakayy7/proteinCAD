---
name: add-agent-tool
description: Use when adding or changing a tool the design agent calls, or when the owner pastes a gap report from Bob ("Bob responded with this", "the agent says it needs"). Both agents must get it, with the same refusals, and there are five places that must agree.
---

# Add a tool to both agents

There are two agents on one contract: the server one (`proteincad/agent.py`, tools in `proteincad/agent_tools.py`) and the one in the page (`web/src/agent/`, bodies in `tools.js`). The page cannot import Python, so the schema is exported. About 25 owner turns went on getting this footprint right; each tool Bob asked for (`find_placement require`, `place_ion`, `link_lobes`, `normal_modes hinge`, `strip_ligand`) was built in about one session by this recipe.

## Steps

1. **Anchor first.** `grep` for an existing tool that already does it (`crop_structure` vs `strip_ligand` was the trap). Read Bob's gap note (`record_note` kind `gap`: `grep -h -A14 '^## gap' data/agents/*/notes.md` for server campaigns; browser campaigns live in IndexedDB, so the owner pastes the block from the chat) for the tool, the argument, the evidence and the workaround it tried. Confirm the tool is truly absent: `list_skills`, `design_catalogue`, the tool's own description. The owner once suspected "the agent just can't see it".
2. **Python:** a function with `@tool(name, description, parameters, cost=...)` in `agent_tools.py`. The description is most of what the model knows about the tool: say when NOT to use it and what its answer does not prove. A tool that is free for some arguments gets `free_when`.
3. **Page:** `body('name', async (context, args) => ...)` in `web/src/agent/tools.js`, same arguments, same refusal text WORD FOR WORD (`check_agent.mjs` compares them).
4. **Regenerate:** `python3 tools/export_agent_tools.py` (writes `web/agent-tools.json`; `--check` is what the push script runs).
5. **Tell the model:** a section in `web/agent-instructions.md` only if it needs one; if it is a procedure, write a playbook in `web/skills/<name>/SKILL.md` instead (header `triggers`, `uses_tools`, `evidence`) and run `python3 tools/export_skills.py`. Lint fails on a tool that does not exist or a playbook with no evidence.
6. **Tests:** add the tool to `plausible` in `tools/check_agent.py`; a two-agents-same-numbers check in `tools/check_agent.mjs` for anything that measures. **Check a new geometric measure against a known structure first**: three were wrong and looked right (mirrored dihedral, phi +-180, calcium read as the worst clash). A round-trip acceptance test (e.g. `place_ion` then `metal_site` then `score_site` then `build_spec`) catches a tool that works alone and not in the chain.
7. **Engines** also need: the worker (`colab_worker.py`), weights in the manifest, which image it lives in (core or classic), a read-only-filesystem audit (writes outside `/work/tmp` fail), and a hosted smoke job. Do not call an engine "added" before one real job has finished on the hosted worker.
8. **Record:** `docs/status.md` says what has and has not run, honestly. Branch and commit by hunk; do not push. End with the `ship-proteincad` block.

## Rules

- Nothing is "done" until the mechanism is proven (a fix reverted once should make the test fail).
- A change to Bob's tool surface: show the plan and wait for the owner's OK first.
- Easy to revert. Keep the old path working beside the new one.
