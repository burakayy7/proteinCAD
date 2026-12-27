// The curated table of known conformational pairs: 4AKE -> 1ANK, and so on.
//
// Pure lookup over `web/data/known-states.json`. No network, no three.js, no
// node built-ins: it runs in the browser, in node under `tools/check*.mjs`, and
// in the server agent through `web/src/agent/core.js`. The search that is NOT a
// lookup -- "find me other entries of this sequence" -- is `web/src/io/partners.js`.
//
// HOW THE JSON GETS IN HERE, AND WHY THIS WAY
//
// This repository has no bundler, so a static `import data from '../../data/known-states.json'
// with { type: 'json' }` is not safe: import attributes are not in every browser
// this page has to run in, and a module-level import would also make this file
// reach for the network on load, which is exactly what a pure module must not
// do. Nor can the path be hard-coded and fetched here -- the page is served from
// several roots (the live site, a local server, a file:// checkout) and only the
// caller knows which.
//
// So the data is injected. The caller fetches, this module holds:
//
//   await loadKnownStates(fetchJson)   // fetchJson is the CALLER'S fetcher
//   setKnownStates(parsedJson)         // or hand over data you already have
//
// and then `knownPartners`, `knownEntry` and `listKnown` are plain synchronous
// functions, as the contract in `docs/conformational-shift.md` has them. Each
// also takes the table as an optional last argument, so a test or a second page
// can use them without touching module state at all.
//
// Before anything is loaded the lookups answer empty rather than throwing -- a
// page that has not finished fetching yet is not a bug, it is a page that has
// not finished fetching. `knownStatesLoaded()` tells the two apart.
//
// `proteincad/` (Python) reads the same JSON file, so the shape stays
// language-neutral: plain objects, snake_case keys, no JS-only values.

/** Where the table lives, relative to the page. Callers may override. */
export const KNOWN_STATES_URL = './data/known-states.json';

/** The installed table: `{ note, entries }`, or null until something loads it. */
let TABLE = null;

/** A PDB id as this module compares them: uppercase, trimmed. */
export function normalizeId(value) {
  return String(value === undefined || value === null ? '' : value).trim().toUpperCase();
}

function freeze(value) {
  if (Array.isArray(value)) {
    value.forEach(freeze);
    return Object.freeze(value);
  }
  if (value && typeof value === 'object') {
    Object.values(value).forEach(freeze);
    return Object.freeze(value);
  }
  return value;
}

/**
 * Check and install a parsed table. Returns the entries.
 *
 * The check is deliberately shallow -- enough to turn a truncated or
 * wrong-shaped file into one sentence a person can act on, rather than into an
 * empty panel. `tools/check_knownstates.mjs` is where the table itself is
 * checked properly, entry by entry.
 */
export function setKnownStates(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error('known-states.json should be an object with an "entries" list');
  }
  if (!Array.isArray(data.entries)) {
    throw new Error('known-states.json has no "entries" list');
  }
  for (const entry of data.entries) {
    if (!entry || typeof entry !== 'object' || !Array.isArray(entry.states)) {
      throw new Error(`known-states.json: entry ${JSON.stringify((entry || {}).id)} has no "states" list`);
    }
  }
  TABLE = freeze({ note: String(data.note || ''), entries: data.entries });
  return TABLE.entries;
}

/**
 * Fetch and install the table, using the caller's fetcher.
 *
 * `fetchJson(url)` returns the parsed JSON -- in the browser that is a
 * `fetch(url).then(r => r.json())`, in node a `readFile` and `JSON.parse`, in
 * the agent whatever it already uses. This module never names `fetch` itself,
 * which is the whole point of it living under core/.
 */
export async function loadKnownStates(fetchJson, url = KNOWN_STATES_URL) {
  if (typeof fetchJson !== 'function') {
    throw new Error('loadKnownStates needs a function that fetches and parses JSON');
  }
  return setKnownStates(await fetchJson(url));
}

/** Has a table been installed? */
export function knownStatesLoaded() {
  return TABLE !== null;
}

/** Forget the table. For tests; the page never needs it. */
export function clearKnownStates() {
  TABLE = null;
}

function tableOf(data) {
  if (data === undefined || data === null) return TABLE;
  if (Array.isArray(data)) return { note: '', entries: data };
  if (Array.isArray(data.entries)) return data;
  return null;
}

/** The table's own note: what this collection is and is not. */
export function knownNote(data) {
  const table = tableOf(data);
  return table ? String(table.note || '') : '';
}

/** Every curated entry, largest-first in file order. Empty before loading. */
export function listKnown(data) {
  const table = tableOf(data);
  return table ? table.entries : [];
}

/**
 * One entry by its `id` (`'adenylate-kinase'`), or null.
 *
 * Also accepts a PDB id, because an agent that has just been handed `4AKE` and
 * an agent that has just been handed `adenylate-kinase` ask the same question.
 * A PDB id that appears in two entries returns the first; `knownPartners` is
 * the function that reports all of them.
 */
export function knownEntry(id, data) {
  const wanted = normalizeId(id);
  if (!wanted) return null;
  const entries = listKnown(data);
  for (const entry of entries) {
    if (normalizeId(entry.id) === wanted) return entry;
  }
  for (const entry of entries) {
    for (const state of entry.states) {
      if (normalizeId(state.pdb_id) === wanted) return entry;
    }
  }
  return null;
}

/**
 * The other states of whatever is open: `knownPartners('4ake')` -> the
 * adenylate kinase row, with 1AKE and 1ANK offered.
 *
 * One row per state that matches the id, because a few entries hold two states
 * of one deposited file -- F1-ATPase is three different beta subunits in 1BMF
 * -- and in that case "what else is there" depends on which one you are
 * looking at. `partners` is every other state of the same entry, in file order.
 *
 * An id that is in no entry returns `[]`. So does an id asked for before the
 * table has loaded. Neither throws: not being in a curated table of twenty
 * proteins is the ordinary case, not an error.
 */
export function knownPartners(pdbId, data) {
  const wanted = normalizeId(pdbId);
  if (!wanted) return [];
  const found = [];
  for (const entry of listKnown(data)) {
    for (const state of entry.states) {
      if (normalizeId(state.pdb_id) !== wanted) continue;
      found.push({
        entry,
        state,
        partners: entry.states.filter((other) => other !== state),
      });
    }
  }
  return found;
}

/**
 * Every PDB id the table knows, uppercase, each once.
 *
 * What a caller wants in order to decide whether to offer the curated answer or
 * go to the RCSB, without walking the table itself.
 */
export function knownIds(data) {
  const seen = new Set();
  for (const entry of listKnown(data)) {
    for (const state of entry.states) {
      const id = normalizeId(state.pdb_id);
      if (id) seen.add(id);
    }
  }
  return [...seen];
}

/**
 * One line for a person or a model: what this pair is, and what it is not.
 *
 * Kept here rather than in the UI because both agents and the panel say it, and
 * a caveat that only one of them says is a caveat the other one drops.
 */
export function describeKnown(entry) {
  if (!entry) return '';
  const states = entry.states
    .map((s) => `${normalizeId(s.pdb_id)}${s.chain ? ` chain ${s.chain}` : ''} (${s.label})`)
    .join(' and ');
  const number = entry.published && entry.published.value
    ? ` Published: ${entry.published.what} is ${entry.published.value}.`
    : '';
  return `${entry.protein}, ${entry.organism}: ${states}. ${entry.mechanism}${number}`
    + ' These are two measured structures; anything shown between them is an interpolation,'
    + ' not a trajectory the protein is known to follow.';
}
