// Skills: playbooks the design agent loads on demand.
//
// The same thing, to the letter, as proteincad/skills.py -- see that file for
// why a skill is a folder of text and not another section of the instructions.
// The two have to pick the same playbooks for the same goal, because a goal that
// loads a procedure on the server and none in the page is two agents with
// different habits; tools/check_agent.py and check_agent.mjs hold them to it.
//
// Degradable on purpose. `web/` reaches the site by a copy that may carry this
// file before it carries `skills/`: a page with no library is a page with no
// playbooks, not a page that will not start.

export const PRELOAD_MAX = 2;
export const PRELOAD_CHARS = 14000;

/** name -> { name, description, triggers, tools, min_hits, chars } */
const LIBRARY = new Map();
const BODIES = new Map();
let fetchBody = null;
let LEGACY = '';

function splitList(text) {
  let inner = String(text).trim();
  if (inner.startsWith('[') && inner.endsWith(']')) inner = inner.slice(1, -1);
  const out = [];
  let current = '';
  let quote = '';
  for (const char of inner) {
    if (quote) {
      if (char === quote) quote = '';
      else current += char;
    } else if (char === '"' || char === "'") {
      quote = char;
    } else if (char === ',') {
      out.push(current.trim());
      current = '';
    } else {
      current += char;
    }
  }
  out.push(current.trim());
  return out.filter(Boolean);
}

/** [header, body] of one SKILL.md. */
export function parse(text) {
  const lines = String(text).replace(/\r\n/g, '\n').split('\n');
  if (!lines.length || lines[0].trim() !== '---') return [{}, String(text).trim()];
  let end = -1;
  for (let i = 1; i < lines.length; i += 1) {
    if (lines[i].trim() === '---') { end = i; break; }
  }
  if (end < 0) return [{}, String(text).trim()];
  const header = {};
  for (const line of lines.slice(1, end)) {
    if (!line.trim() || line.trimStart().startsWith('#') || !line.includes(':')) continue;
    const at = line.indexOf(':');
    const key = line.slice(0, at).trim();
    const value = line.slice(at + 1).trim();
    header[key] = value.startsWith('[') ? splitList(value) : value.replace(/^["']+|["']+$/g, '');
  }
  return [header, lines.slice(end + 1).join('\n').trim()];
}

/**
 * `?skills=0` on the page turns the playbooks off for that visit: nothing listed in the
 * prompt, nothing preloaded. It is how a goal is run with and without them to see what
 * they change, and the way back if one turns out to hurt.
 */
export function enabled() {
  const where = typeof globalThis.location === 'object' && globalThis.location
    ? String(globalThis.location.search || '') : '';
  return !/[?&]skills=0(?:&|$)/.test(where);
}

/**
 * Fill the library from `skills/index.json`. Never throws: a missing index is an
 * empty library. `fetchText(path)` serves the bodies, lazily.
 */
export async function loadSkills(fetchJson, fetchText) {
  fetchBody = fetchText;
  LEGACY = '';
  let table;
  try {
    table = await fetchJson('./skills/index.json');
  } catch (error) {
    LIBRARY.clear();
    BODIES.clear();
    return [];
  }
  const rows = (table && table.skills) || [];
  if (!enabled()) {
    // Off for this run: no playbooks, no list, nothing preloaded -- and the
    // references, whole, in the prompt, so that the run has the same information
    // and the only difference is where it sits and what it costs.
    LIBRARY.clear();
    BODIES.clear();
    LEGACY = await referenceText(rows);
    BODIES.clear();
    return [];
  }
  if (!rows.length) return [];
  LIBRARY.clear();
  BODIES.clear();
  for (const row of rows) {
    if (row && row.name) LIBRARY.set(row.name, row);
  }
  return [...LIBRARY.keys()];
}

/** What stands in for the playbooks when they are switched off: the references, whole. */
export function legacyText() {
  return LEGACY;
}

/** The library as it stands; tests fill it directly. */
export function setLibrary(rows, bodies = {}) {
  LIBRARY.clear();
  BODIES.clear();
  for (const row of rows) LIBRARY.set(row.name, row);
  for (const [name, text] of Object.entries(bodies)) BODIES.set(name, text);
}

export function names() {
  return [...LIBRARY.keys()].sort();
}

function plain(text) {
  return ` ${String(text || '').toLowerCase().replace(/[-_/]+/g, ' ').replace(/\s+/g, ' ').trim()} `;
}

function escape(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function score(skill, text) {
  const haystack = plain(text);
  let hits = 0;
  for (const phrase of skill.triggers || []) {
    const needle = plain(phrase).trim();
    if (needle && new RegExp(`(?:^|[^a-z0-9])${escape(needle)}(?![a-z0-9])`).test(haystack)) hits += 1;
  }
  return hits;
}

/** Names of the skills this text asks for, best first; ties keep name order. */
export function match(text, { exclude = [], limit = PRELOAD_MAX } = {}) {
  const ranked = [];
  for (const [name, skill] of LIBRARY) {
    if (exclude.includes(name) || skill.listed === false) continue;
    const hits = score(skill, text);
    if (hits >= Number(skill.min_hits || 1)) ranked.push([-hits, name]);
  }
  ranked.sort((a, b) => (a[0] - b[0]) || (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
  return ranked.slice(0, limit).map((pair) => pair[1]);
}

/**
 * The block appended to the instructions: one line a playbook, sorted. References
 * are not in it: a playbook names the one it was distilled from.
 */
export function indexText() {
  const shown = names().filter((name) => LIBRARY.get(name).listed !== false);
  if (!shown.length) return '';
  const lines = [
    'PLAYBOOKS',
    '',
    'Procedures that worked, kept out of this prompt until they are needed. When the '
      + 'goal matches one, `load_skill` it BEFORE the first design call: it says which tools '
      + 'in which order, what to read in each answer, and what to do when a gate fails -- '
      + 'without asking. The ones that match the goal at the start are already loaded for '
      + 'you; this list is for the rest, and `list_skills` repeats it. A playbook that is '
      + 'not enough names a longer reference to `load_skill` in the same way.',
    '',
  ];
  for (const name of shown) lines.push(`- \`${name}\` -- ${LIBRARY.get(name).description}`);
  return lines.join('\n');
}

/**
 * Every reference, whole, as one block: what the prompt was before it was divided.
 * Appended when the playbooks are switched off, so that a run without them has the
 * same information and not less of it.
 */
export async function referenceText(library = null) {
  const rows = library || names().map((name) => LIBRARY.get(name));
  const parts = [];
  for (const row of rows.filter((r) => r.listed === false).sort((a, b) => (a.name < b.name ? -1 : 1))) {
    const body = await bodyOf(row.name);
    if (body) parts.push(`=== ${row.name} ===\n${body}`);
  }
  if (!parts.length) return '';
  return 'REFERENCE\n\nThe playbooks are switched off for this run, so what they would '
    + `have loaded is here in full.\n\n${parts.join('\n\n')}`;
}

export function instructionsWithSkills(base, reference = '') {
  const block = reference || indexText();
  return block ? `${String(base).trimEnd()}\n\n${block}\n` : base;
}

async function bodyOf(name) {
  if (BODIES.has(name)) return BODIES.get(name);
  if (!fetchBody) return '';
  let text = '';
  try {
    text = await fetchBody(`./skills/${name}/SKILL.md`);
  } catch (error) {
    return '';
  }
  const body = parse(text)[1];
  BODIES.set(name, body);
  return body;
}

/** The message that puts matched playbooks in front of the model, or ''. */
export async function preloadPrompt(matched) {
  const parts = [];
  let room = PRELOAD_CHARS;
  for (const name of matched) {
    if (!LIBRARY.has(name)) continue;
    let body = await bodyOf(name);
    if (!body) continue;
    let cut = '';
    if (body.length > room) {
      body = body.slice(0, Math.max(room, 0));
      body = body.slice(0, Math.max(body.lastIndexOf('\n'), 0));
      cut = `\n[cut here; \`load_skill\` ${name} for the rest]`;
    }
    parts.push(`=== playbook: ${name} ===\n${body}${cut}`);
    room -= body.length;
  }
  if (!parts.length) return '';
  return '[proteinCAD, not the person] Playbooks that match this goal, loaded for you so '
    + 'you do not have to ask for them. Follow the procedure; where it says to do '
    + 'something without asking, do not ask. `load_skill` loads any other, '
    + '`list_skills` lists them.\n\n' + parts.join('\n\n');
}

export function listing() {
  return {
    skills: names().map((name) => {
      const s = LIBRARY.get(name);
      return {
        name,
        description: s.description,
        use_when: s.triggers || [],
        tools: s.tools || [],
        ...(s.listed === false ? { reference: true } : {}),
      };
    }),
  };
}

/** One playbook, or null. */
export async function loaded(name) {
  const key = String(name || '').trim().toLowerCase();
  const skill = LIBRARY.get(key);
  if (!skill) return null;
  return {
    name: skill.name,
    description: skill.description,
    tools: skill.tools || [],
    evidence: skill.evidence || [],
    playbook: await bodyOf(key),
  };
}
