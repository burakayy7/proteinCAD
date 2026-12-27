"""Skills: playbooks the design agents load on demand.

A skill is a folder under `web/skills/` holding one `SKILL.md`: a short header,
then a procedure -- which tools, in which order, what to read in each answer,
and what to do when a gate fails *without asking the person*. It is the same
shape Claude's Agent Skills and Claude Code's `.claude/skills/` use, so the files
are readable by any of them.

Why a folder of files and not more of `web/agent-instructions.md`:

  * That file was 118 KB, sent on every turn of every campaign: a procedure for
    building a hinge, paid for by a campaign that is scanning a landscape. What
    only some goals need now lives here. The prompt keeps what every goal needs
    and a line a playbook; the body comes in when the goal calls for it -- the
    same trade `rfd3_guide` made for one engine, made general.
  * The files ship with `web/`, so the Python agent and the one in the page read
    the same bytes. Two copies of a playbook would be two agents with different
    habits and no way to see why, which is the reason the instructions are one
    file too.
  * A skill records WHERE it came from (`evidence:`). A lesson that has no
    campaign behind it is an opinion.

Two kinds. A PLAYBOOK is short (a few kilobytes), listed in the prompt, and
preloaded when the goal matches its triggers: the procedure. A REFERENCE
(`listed: false`) is the long form it was distilled from, kept word for word and
never loaded unasked: the playbook names it, and `load_skill` fetches it when
the procedure is not enough. Nothing the prompt used to say was deleted to make
it shorter; it was moved to where it is read when it is needed.

The header keys are `name`, `description` (the two Claude Code reads), then
`triggers`, `uses_tools`, `evidence`, `min_hits` and `listed`, which it ignores.

The file format is deliberately a small subset -- `key: value` and `key: [a, b]`
-- so `web/src/agent/skills.js` can read it with the same twenty lines and the two
cannot disagree about which skill a goal asks for. `tools/check_agent.py` and
`tools/check_agent.mjs` hold them to that.

Matching is by trigger phrases, whole words, case and hyphen blind. It is a
nudge, not a classifier: a wrong match costs one unneeded page of context, and a
missed one costs nothing the model cannot recover with `list_skills`.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent / "web" / "skills"
INDEX_FILE = SKILLS_DIR / "index.json"

# How many playbooks are put in front of the model unasked, and how much of
# each. A third would start to be the whole instructions file again.
PRELOAD_MAX = 2
PRELOAD_CHARS = 14000
DESCRIPTION_MAX = 400
# A playbook is a procedure, and a procedure that needs more than this is two of
# them. A reference is the long form; the tool result it arrives in is cut at
# 24,000 characters, so it has to fit in that.
PLAYBOOK_MAX = 7000
REFERENCE_MAX = 22000

NAME = re.compile(r"^[a-z][a-z0-9-]{1,48}$")


@dataclass
class Skill:
    name: str
    description: str
    triggers: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    min_hits: int = 1
    body: str = ""
    listed: bool = True

    def row(self) -> dict:
        return {"name": self.name, "description": self.description,
                "triggers": list(self.triggers), "tools": list(self.tools),
                "evidence": list(self.evidence),
                "min_hits": self.min_hits, "chars": len(self.body),
                "listed": self.listed}


# ------------------------------------------------------------------- parsing


def _split_list(text: str) -> list:
    """`[a, "b c", d]` -> ["a", "b c", "d"]. Commas inside quotes stay."""
    inner = text.strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1]
    out, current, quote = [], "", ""
    for char in inner:
        if quote:
            if char == quote:
                quote = ""
            else:
                current += char
        elif char in "\"'":
            quote = char
        elif char == ",":
            out.append(current.strip())
            current = ""
        else:
            current += char
    out.append(current.strip())
    return [item for item in out if item]


def parse(text: str) -> tuple[dict, str]:
    """(header, body) of one SKILL.md. A file with no header has an empty one."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text.strip()
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            break
    else:
        return {}, text.strip()
    header: dict = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        header[key] = _split_list(value) if value.startswith("[") else value.strip("\"'")
    return header, "\n".join(lines[end + 1:]).strip()


def read(path: Path) -> Skill | None:
    try:
        header, body = parse(Path(path).read_text())
    except OSError:
        return None
    name = str(header.get("name") or Path(path).parent.name)
    try:
        hits = max(1, int(header.get("min_hits", 1)))
    except (TypeError, ValueError):
        hits = 1
    as_list = lambda value: value if isinstance(value, list) else _split_list(str(value or ""))
    listed = str(header.get("listed", "true")).strip().lower() not in ("false", "no", "0", "off")
    return Skill(name=name, description=str(header.get("description") or ""),
                 triggers=as_list(header.get("triggers")), tools=as_list(header.get("uses_tools")),
                 evidence=as_list(header.get("evidence")), min_hits=hits, body=body,
                 listed=listed)


def enabled() -> bool:
    """PROTEINCAD_AGENT_SKILLS=0 turns the playbooks off for a run: nothing listed in
    the prompt, nothing preloaded, `list_skills` empty. It is how a goal is run with
    and without them to see what they change."""
    return os.environ.get("PROTEINCAD_AGENT_SKILLS", "1").strip().lower() not in (
        "0", "off", "false", "no")


def load_all(directory: Path = SKILLS_DIR, *, force: bool = False) -> dict:
    """Every skill on disk, by name, in name order. Empty when the switch is off,
    unless `force` (the linter and the exporter must see them either way)."""
    found: dict = {}
    if not force and not enabled():
        return found
    if Path(directory).is_dir():
        for path in sorted(Path(directory).glob("*/SKILL.md")):
            skill = read(path)
            if skill:
                found[skill.name] = skill
    return found


# ------------------------------------------------------------------ matching


def _plain(text: str) -> str:
    return " " + re.sub(r"\s+", " ", re.sub(r"[-_/]+", " ", str(text or "").lower())).strip() + " "


def score(skill: Skill, text: str) -> int:
    """How many of the skill's trigger phrases the text contains, whole-word."""
    haystack = _plain(text)
    hits = 0
    for phrase in skill.triggers:
        needle = _plain(phrase).strip()
        if needle and re.search(r"(?:^|[^a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])",
                                haystack):
            hits += 1
    return hits


def match(text: str, *, skills: dict | None = None, exclude=(), limit: int = PRELOAD_MAX) -> list:
    """Names of the skills this text asks for, best first.

    Ties keep name order, so the same goal picks the same playbooks on every
    machine -- the browser agent does the same sum and must get the same answer.
    """
    pool = skills if skills is not None else load_all()
    ranked = []
    for name, skill in pool.items():
        if name in exclude or not skill.listed:
            continue
        hits = score(skill, text)
        if hits >= skill.min_hits:
            ranked.append((-hits, name))
    ranked.sort()
    return [name for _, name in ranked[:limit]]


# --------------------------------------------------------------------- text


def index_text(skills: dict | None = None) -> str:
    """The block appended to the instructions: one line a playbook.

    Kept stable and sorted. The instructions are the prefix a provider caches,
    so a list that reordered between turns would re-bill the whole prompt.
    References are not in it: a playbook names the one it was distilled from.
    """
    pool = skills if skills is not None else load_all()
    shown = {name: skill for name, skill in pool.items() if skill.listed}
    if not shown:
        return ""
    lines = [
        "PLAYBOOKS",
        "",
        "Procedures that worked, kept out of this prompt until they are needed. When the "
        "goal matches one, `load_skill` it BEFORE the first design call: it says which tools "
        "in which order, what to read in each answer, and what to do when a gate fails -- "
        "without asking. The ones that match the goal at the start are already loaded for "
        "you; this list is for the rest, and `list_skills` repeats it. A playbook that is "
        "not enough names a longer reference to `load_skill` in the same way.",
        "",
    ]
    for name in sorted(shown):
        lines.append(f"- `{name}` -- {shown[name].description}")
    return "\n".join(lines)


def reference_text(skills: dict | None = None) -> str:
    """Every reference, whole, as one block: what the prompt was before it was divided.

    Appended to the instructions when the playbooks are switched off, so that a
    run without them has the same information and not less of it -- the only
    difference between the two is where it sits and what it costs.
    """
    pool = skills if skills is not None else load_all(force=True)
    parts = [f"=== {name} ===\n{pool[name].body}" for name in sorted(pool)
             if not pool[name].listed]
    if not parts:
        return ""
    return ("REFERENCE\n\nThe playbooks are switched off for this run, so what they would "
            "have loaded is here in full.\n\n" + "\n\n".join(parts))


def instructions_with_skills(base: str, skills: dict | None = None) -> str:
    if skills is None and not enabled():
        block = reference_text()
    else:
        block = index_text(skills)
    return base if not block else base.rstrip() + "\n\n" + block + "\n"


def preload_prompt(names: list, skills: dict | None = None) -> str:
    """The message that puts matched playbooks in front of the model."""
    pool = skills if skills is not None else load_all()
    parts = []
    room = PRELOAD_CHARS
    for name in names:
        skill = pool.get(name)
        if not skill:
            continue
        body = skill.body
        cut = ""
        if len(body) > room:
            body = body[:max(room, 0)].rsplit("\n", 1)[0]
            cut = f"\n[cut here; `load_skill` {name} for the rest]"
        parts.append(f"=== playbook: {name} ===\n{body}{cut}")
        room -= len(body)
    if not parts:
        return ""
    return ("[proteinCAD, not the person] Playbooks that match this goal, loaded for you so "
            "you do not have to ask for them. Follow the procedure; where it says to do "
            "something without asking, do not ask. `load_skill` loads any other, "
            "`list_skills` lists them.\n\n" + "\n\n".join(parts))


# --------------------------------------------------------------- the tools


def listing(skills: dict | None = None) -> dict:
    pool = skills if skills is not None else load_all()
    return {"skills": [{"name": s.name, "description": s.description,
                        "use_when": s.triggers, "tools": s.tools,
                        **({} if s.listed else {"reference": True})}
                       for s in (pool[n] for n in sorted(pool))]}


def loaded(name: str, skills: dict | None = None) -> dict | None:
    pool = skills if skills is not None else load_all()
    skill = pool.get(str(name or "").strip().lower())
    if skill is None:
        return None
    return {"name": skill.name, "description": skill.description, "tools": skill.tools,
            "evidence": skill.evidence, "playbook": skill.body}


# ------------------------------------------------------------------ the index


def export_index(skills: dict | None = None) -> str:
    """`web/skills/index.json`: what the page reads to match and to list.

    The page does not parse headers; it reads this. So it is generated, and
    `check_agent.py` fails when it is not current.
    """
    pool = skills if skills is not None else load_all(force=True)
    return json.dumps({
        "note": ("Generated from web/skills/*/SKILL.md by `python3 tools/export_skills.py`. "
                 "Do not edit."),
        "skills": [pool[name].row() for name in sorted(pool)],
    }, indent=2) + "\n"


def lint(skills: dict | None = None, tool_names=None) -> list:
    """What is wrong with the library, as sentences. Empty when it is sound."""
    pool = skills if skills is not None else load_all()
    problems = []
    for name, skill in pool.items():
        where = f"skill {name!r}"
        if not NAME.match(name):
            problems.append(f"{where}: the name must be lower-case words joined by hyphens")
        folder = SKILLS_DIR / name
        if SKILLS_DIR.is_dir() and not (folder / "SKILL.md").is_file():
            problems.append(f"{where}: its folder is named differently from `name:`")
        if not skill.description or len(skill.description) > DESCRIPTION_MAX:
            problems.append(f"{where}: the description must be 1-{DESCRIPTION_MAX} characters "
                            "(it is the line in the prompt)")
        if skill.listed and not skill.triggers:
            problems.append(f"{where}: no triggers, so nothing would ever load it unasked")
        if not skill.listed and skill.triggers:
            problems.append(f"{where}: a reference is loaded by name, never unasked, so it "
                            "has no triggers")
        limit = PLAYBOOK_MAX if skill.listed else REFERENCE_MAX
        if len(skill.body) > limit:
            problems.append(f"{where}: {len(skill.body):,} characters is over the "
                            f"{limit:,} a {'playbook' if skill.listed else 'reference'} may "
                            "have" + (" -- split it, or move the long form to a reference"
                                      if skill.listed else ""))
        if not skill.evidence:
            problems.append(f"{where}: no evidence -- say which campaign, document or "
                            "session this was learned from")
        if len(skill.body) < 200:
            problems.append(f"{where}: the playbook is empty")
        if tool_names is not None:
            for tool in skill.tools:
                if tool not in tool_names:
                    problems.append(f"{where}: lists tool {tool!r}, which does not exist")
            # A playbook that names a tool the header does not list is a
            # playbook whose `uses_tools:` is lying to whoever reads it.
            # A reference is text moved word for word, so it need not list them all.
            for tool in sorted(set(re.findall(r"`([a-z][a-z0-9_]+)`", skill.body))):
                if skill.listed and tool in tool_names and tool not in skill.tools:
                    problems.append(f"{where}: the text uses `{tool}` but `uses_tools:` omits it")
    return problems
