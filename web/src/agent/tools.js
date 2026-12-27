// What the agent can do, in the browser.
//
// The port of `proteincad/agent_tools.py`, and only the bodies: the names, the
// descriptions and the parameter schemas come out of `web/agent-tools.json`,
// which is generated from the Python by `tools/export_agent_tools.py` and
// checked for staleness by `tools/push-adumbra.sh`. Those descriptions are
// most of what the model knows about what it may do, so a second hand-written
// copy would be a second agent; there is one copy and this file fills it in.
//
// WHAT RUNS WHERE
//
// Three kinds of tool, and the split is the whole design:
//
//   geometry    `core.js`, in this tab. The same module `tools/agent_core.mjs`
//               runs for the Python agent, so a crop is a crop either way.
//   research    fetched straight from the RCSB and the EBI, which both serve
//               `Access-Control-Allow-Origin: *`. Nothing of ours in the path.
//   jobs        the hosted API, with the visitor's Cognito token: the same
//               routes the Design panel posts to, so the quotas, the approval
//               of spend and the ownership checks are the ones already there.
//
// WHAT IS NOT HERE, AND WHY
//
// `mock`. The hosted API decides the runner itself (`spec["model"] = "ec2"` in
// cloud_api.py) and there is no mock runner behind it. That is the right way
// round: a mock run returns an ideal poly-glycine bundle no model chose, and
// the one thing worse than a design that failed is a placeholder that reads
// like one that worked. `build_spec` is the free check instead, and it is a
// real one -- it runs the same `validate_spec` the submit path runs.
//
// `gpu_start` and `gpu_stop`. Deliberately absent from the hosted API: shared,
// a stop button is a way for one signed-in person to kill somebody else's run.
// The tools stay registered and answer with that, because an agent told why it
// cannot do something plans around it, and an agent told nothing retries.
//
// `cpu_start` is the exception, and it is worth being clear about why it is
// not the same thing. The objection above is about ending somebody's work and
// about the single card; starting a machine with no card in it interrupts
// nothing and takes nothing away from a design. It is charged to the
// signed-in person's own daily start quota like every other start.

import { ACTIONS, Fault } from './core.js';
import {
  helicalBundle, isPlaceholder, markPlaceholder, radiusOfGyration, toPDB,
} from './placeholder.js';
import { safeName } from './store.js';
import * as skills from './skills.js';
import { parseStructure } from '../io/load.js';
import { writePDB } from '../io/write.js';
// The known-conformational-shift tools: the curated table of two-state proteins
// and the RCSB sequence search that answers for everything else. `core.js` has
// neither -- it must not fetch -- so both are done here and handed to it.
import {
  KNOWN_STATES_URL, knownStatesLoaded, listKnown, loadKnownStates,
} from '../core/knownstates.js';
import { searchPartners } from '../io/partners.js';
import { Kind } from '../core/structure.js';
import { readCCP4Stream } from '../io/ccp4.js';
import { DensityMap } from '../core/density.js';
import { emdbId, entryUrl, mapUrl } from '../io/emdb.js';
import {
  axisForMode, descriptors, detectAxis, expectedPeriod, scan, splitComponents,
  angleList, riseList,
} from '../core/landscape.js';

export const RCSB_SEARCH = 'https://search.rcsb.org/rcsbsearch/v2/query';
export const RCSB_ENTRY = 'https://data.rcsb.org/rest/v1/core/entry/{id}';
export const RCSB_FILE = 'https://files.rcsb.org/download/{id}.cif';
const HTTP_TIMEOUT = 30_000;

/** A refusal to show the model: a bad argument, a missing file, no atoms. */
export class ToolError extends Error {
  constructor(message) {
    super(message);
    this.name = 'ToolError';
  }
}

/** This tool costs money and nobody has said yes yet. Not an error. */
export class NeedsApproval extends Error {
  constructor(tool, args, why) {
    super(why);
    this.name = 'NeedsApproval';
    this.tool = tool;
    this.arguments = args;
    this.why = why;
  }
}

/* ------------------------------------------------------------- the registry */

export const TOOLS = new Map();
const BODIES = new Map();

/** The RFdiffusion3 manual, by section. Filled once by `loadGuide`. */
const GUIDE = new Map();
/** And the docking one. */
const DOCK_GUIDE = new Map();

function sectionsOf(text) {
  const found = new Map();
  let name = '';
  for (const line of String(text).split('\n')) {
    if (line.startsWith('## ')) {
      name = line.slice(3).trim().toLowerCase();
      found.set(name, []);
    } else if (name) found.get(name).push(line);
  }
  return found;
}

/**
 * Read `web/rfd3-guide.md`, which is the same file the Python agent reads.
 *
 * Not fatal when it is missing: a page that cannot show a manual is still a
 * page that can design, and the tool says so when it is asked.
 */
export async function loadGuide(fetchText) {
  for (const [file, into] of [['./rfd3-guide.md', GUIDE], ['./rpxdock-guide.md', DOCK_GUIDE]]) {
    let found;
    try {
      found = sectionsOf(await fetchText(file));
    } catch (error) {
      // The first is asked for by name; the second is newer than some pages.
      if (into === GUIDE) throw error;
      continue;
    }
    // A read that came back empty is a page that did not have it, and is not a
    // reason to forget a manual that is already here.
    if (found.size) {
      into.clear();
      for (const [key, lines] of found) into.set(key, lines);
    }
  }
  return [...GUIDE.keys()];
}

/** Load the generated table and attach the bodies in this file. */
export async function loadTools(fetchJson) {
  if (TOOLS.size) return TOOLS;
  const table = await fetchJson('./agent-tools.json');
  for (const entry of table.tools || []) {
    const run = BODIES.get(entry.name);
    if (!run) continue; // a tool this build cannot host; see `unavailable` below
    TOOLS.set(entry.name, { ...entry, run });
  }
  const missing = (table.tools || [])
    .map((t) => t.name)
    .filter((name) => !BODIES.has(name));
  if (missing.length) {
    throw new Error(`web/agent-tools.json lists tools this page cannot run: ${missing.join(', ')}. `
      + 'Add a body in web/src/agent/tools.js, or the two have drifted.');
  }
  return TOOLS;
}

function body(name, run) {
  BODIES.set(name, run);
}

/** The tool list, in the Responses API's shape. */
export function schemas() {
  return [...TOOLS.values()].map((entry) => ({
    type: 'function',
    name: entry.name,
    description: entry.description,
    parameters: entry.parameters,
    strict: false,
  }));
}

/** What the panel lists, so a person can see what the agent may do. */
export function catalogue() {
  return [...TOOLS.values()].map((entry) => ({
    name: entry.name,
    cost: entry.cost,
    description: entry.description.trim().split('\n')[0],
  }));
}

/** What this particular call costs, as opposed to what the tool can cost. */
export function costOf(context, name, args) {
  const entry = TOOLS.get(name);
  if (!entry) return 'none';
  // On the hosted API there is no mock runner, so nothing that reaches a model
  // is ever free. `free_when` in the Python exists only to keep a mock dry run
  // from stopping for a click; here a dry run is `build_spec`, which is free
  // because it runs nothing.
  //
  // One exception, and it is the same thing: a dock has its dry run inside it.
  //
  // And the same for `link_lobes`, whose dry run writes the lobes file and measures
  // the gap and runs nothing.
  if ((name === 'dock_structures' || name === 'link_lobes') && args && args.dry_run) return 'none';
  return entry.cost;
}

/** One approval covers one request, not the tool forever. */
export function approvalKey(name, args) {
  return `${name}:${JSON.stringify(args, Object.keys(args || {}).sort())}`;
}

export function whyApproval(name, args) {
  if (name === 'gpu_start') return 'Starting the GPU instance costs money for as long as it runs.';
  if (name === 'cpu_start') {
    return 'Starting a machine with no GPU costs money for as long as it runs -- less '
      + 'per hour than a card, and more per site scored, because it is far slower at it.';
  }
  if (name === 'score_site') {
    // Counted in models of the site, not designs: that is the work, and it is
    // what is being paid for. Out here there is no local PLACER to be free on
    // -- the hosted deployment has one machine and it is the GPU one.
    const samples = Number(args.samples || 50);
    return `This runs PLACER on the hosted GPU: ${samples} models of the site, `
      + 'billed per second of GPU time.';
  }
  if (name === 'predict_structure' && isGiven(args.mutate)) return pairApproval(args);
  if (name === 'predict_structure') {
    const samples = Number(args.samples || 1);
    const which = String(args.predictor || '').trim().toLowerCase() === 'boltz2'
      ? 'Boltz-2' : 'Boltz-1';
    return `This predicts a complex with ${which} on the hosted GPU: ${samples} `
      + `structure${samples === 1 ? '' : 's'}, billed per second of GPU time.`
      + (which === 'Boltz-2' ? ' Boltz-2 has not run on hardware here yet.' : '');
  }
  if (name === 'dock_structures') {
    return `This docks ${args.architecture || 'those parts'} with RPXDock on the hosted `
      + 'machine: a minute or two, billed by the second.';
  }
  const count = Number(args.num_designs || args.numDesigns || 1);
  const what = name === 'fold_design' ? 'fold' : 'design';
  return `This runs the model on the hosted GPU: ${count} ${what}${count === 1 ? '' : 's'}, `
    + 'billed per second of GPU time.';
}

/** Run one tool call, enforcing its cost first. */
export async function runTool(context, name, args) {
  const entry = TOOLS.get(name);
  if (!entry) {
    throw new ToolError(`there is no tool called ${JSON.stringify(name)}. `
      + `Available: ${[...TOOLS.keys()].join(', ')}`);
  }
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    throw new ToolError('arguments must be an object');
  }
  // Before the gate, not after: a call that is going to be refused whatever
  // the answer should not cost the person a decision, and asking them to
  // approve GPU time for something that cannot run reads as though it could.
  // Same hoist as `_refuse_before_asking` in agent_tools.py.
  refuseBeforeAsking(name, args);
  // A wild type and its mutant are asked about as the pair they are, before anybody is asked.
  await refuseMutateBeforeAsking(context, name, args);
  if (costOf(context, name, args) === 'gpu'
      && !context.approved.has(approvalKey(name, args))) {
    throw new NeedsApproval(name, args, whyApproval(name, args));
  }
  try {
    return await entry.run(context, args);
  } catch (error) {
    // A Fault out of the shared core is a refusal written for a person, which
    // is exactly what a ToolError is; anything else is a bug and keeps its
    // name so it is visible as one.
    if (error instanceof Fault) throw new ToolError(error.message);
    throw error;
  }
}

/* ----------------------------------------------------------------- the rules

   Everything below mirrors the refusals in agent_tools.py. They are the part
   that matters most: each one is a mistake a campaign actually made.          */

const DRY_RUN_PHRASES = [
  'mock', 'dry run', 'dry-run', 'placeholder', 'without the gpu', 'no gpu',
  'without a gpu', "don't spend", 'do not spend', 'without spending',
  'free run', 'smoke test', 'pipeline test', 'test the pipeline',
];

/**
 * The refusals that are certain and free, hoisted above the approval gate.
 *
 * Only the ones that depend on nothing but which tool was called. `gpu_start`
 * is declared `cost: "gpu"` by the shared table -- correctly, because on a
 * laptop it does start a machine and does cost money -- so without this the
 * hosted agent would park a campaign on "approve starting the GPU?" for a
 * tool that is going to refuse either way.
 */
// Word for word the Python's `NO_SCORE_WITH_STATES`, because it is the same
// fact about the same file. Said in two places for the same two reasons: above
// the gate, so nobody is asked to approve a job that cannot run, and in the
// body, so the setting cannot be dropped silently by another path.
const NO_SCORE_WITH_STATES =
  'a multi-state design cannot score a site while it runs: the states are tied into '
  + 'one file, so the site would be in it several times over in several conformations '
  + 'at once. Design the sequence first, then `score_site` the design you keep -- that '
  + 'scores one conformation, which is the question.';

function refuseBeforeAsking(name, args = {}) {
  if (name === 'gpu_start' || name === 'gpu_stop') throw new ToolError(NO_CONTROLS);
  if (name === 'fold_design' && args.states
      && (args.score_site || args.score_residue || args.score_ligand)) {
    throw new ToolError(NO_SCORE_WITH_STATES);
  }
  // Certain and free for the same reason: the runner is in the arguments, and
  // nothing the GPU says will change whether it exists here.
  if (name === 'fold_design') refuseRunnerHere(args.runner);
  if (name === 'dock_structures') dockComponents(args);
}

/** Did the person ask for scaffolding rather than a protein? */
export function dryRunAsked(goal) {
  const low = String(goal || '').toLowerCase();
  return DRY_RUN_PHRASES.some((phrase) => low.includes(phrase));
}

function goalOf(context) {
  return String((context.campaign && context.campaign.state.goal) || '');
}

async function looksPlaceholder(context, name) {
  if (!name) return false;
  let text;
  try {
    text = await readText(context, safeName(name));
  } catch {
    return false;
  }
  if (isPlaceholder(text)) return true;
  const stem = safeName(name).replace(/\.[^.]*$/, '').toLowerCase();
  return ['mock', 'placeholder'].some(
    (word) => new RegExp(`(?:^|[^a-z])${word}(?:[^a-z]|$)`).test(stem));
}

/** Keep the placeholder marker on anything built out of placeholder parts. */
async function carry(context, pdb, ...sources) {
  for (const name of sources) {
    if (await looksPlaceholder(context, name)) return markPlaceholder(pdb);
  }
  return pdb;
}

/** Refuse to design a sequence onto geometry no model chose. */
async function refusePlaceholderInput(context, ...names) {
  if (dryRunAsked(goalOf(context))) return;
  for (const name of names) {
    if (!name) continue;
    if (await looksPlaceholder(context, name)) {
      throw new ToolError(`\`${name}\` is placeholder geometry -- a poly-glycine bundle no `
        + 'model chose -- and this campaign asked for a real protein. A real sequence '
        + 'designed onto it is still unbuildable, and its metrics describe the placeholder, '
        + 'so this is refused rather than warned about. Get a backbone from a real design '
        + 'run first. If the real model cannot produce one, say that plainly and say why.');
    }
  }
}

async function placeholderNote(context, ...names) {
  for (const name of names) {
    if (name && await looksPlaceholder(context, name)) {
      return `\`${name}\` is placeholder geometry: no model chose this fold. A sequence `
        + 'designed onto it is a real sequence for a backbone nobody designed, and the '
        + 'metrics describe the placeholder. Do not report it as a motor, a design, or '
        + 'evidence that a construct works.';
    }
  }
  return '';
}

/* --------------------------------------------------------------- the helpers */

function name(value) {
  const asked = String(value || '').trim();
  if (!asked) throw new ToolError('no file was named');
  return safeName(asked);
}

async function readText(context, file) {
  const clean = name(file);
  const mine = await workspaceName(context, clean);
  if (mine !== null) return context.campaign.readFile(mine);
  // Every tool that takes a `file` goes through here, so "the ring from the last
  // run" works wherever it is named -- the same as in agent_tools.py.
  const found = await borrowFrom(context, clean);
  if (found) {
    await context.campaign.writeFile(found.name, found.text);
    return found.text;
  }
  throw new ToolError(await nothingNamed(context, clean));
}

function chainList(value) {
  if (value === null || value === undefined || value === '') return null;
  const items = typeof value === 'string' ? [value] : [...value];
  const out = items.map((c) => String(c).trim().slice(0, 1)).filter(Boolean);
  return out.length ? out : null;
}

/**
 * A list of residue or ligand names, from a string or a list of them.
 *
 * Unlike `chainList` nothing is truncated: these are whole names -- `HEM`,
 * `B-HEM-500`, `A-149` -- and a one-character slice of one is a different
 * residue. The mirror of `_as_names` in agent_tools.py.
 */
function names(value) {
  if (value === null || value === undefined || value === '') return [];
  const items = typeof value === 'string' ? [value] : [...value];
  return items.map((v) => String(v).trim()).filter(Boolean);
}

/**
 * A JSON GET or POST, with the three failures told apart.
 *
 * They used to be one. `response.json()` on an empty body throws a
 * SyntaxError, the catch below wrapped everything it did not recognise as
 * "cannot reach <host>", and so the single most ordinary thing a search can
 * do -- match nothing -- was reported to the model as the service being
 * down. RCSB answers a query with no hits with `204 No Content` and no body,
 * which is a perfectly good answer and is 2xx, so `response.ok` is true.
 *
 * An empty body is therefore not an error: it comes back as `{}` and the
 * caller decides what nothing means. Only a real fetch rejection is a
 * reachability problem, and a body that is present but unparseable is the
 * host misbehaving -- which is worth saying in those words, because the three
 * have three different things to do about them.
 */
async function getJson(url, options = {}) {
  const clock = new AbortController();
  const timer = setTimeout(() => clock.abort(), HTTP_TIMEOUT);
  const host = new URL(url).host;
  let response;
  try {
    response = await fetch(url, { ...options, signal: clock.signal });
  } catch (error) {
    if (error && error.name === 'AbortError') {
      throw new ToolError(`${host} did not answer within ${Math.round(HTTP_TIMEOUT / 1000)}s`);
    }
    throw new ToolError(`cannot reach ${host}: ${error.message}`);
  } finally {
    clearTimeout(timer);
  }

  if (!response.ok) throw new ToolError(`${host} returned ${response.status}`);
  const text = response.status === 204 ? '' : await response.text().catch(() => '');
  if (!text.trim()) return {};
  try {
    return JSON.parse(text);
  } catch {
    throw new ToolError(`${host} answered with something that is not JSON`);
  }
}

/* -------------------------------------------------------------------- research */

body('search_pdb', async (context, args) => {
  const query = String(args.query || '').trim();
  if (!query) throw new ToolError('say what to search for');
  const limit = Math.max(1, Math.min(Number(args.limit) || 5, 10));

  const found = await getJson(RCSB_SEARCH, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      query: { type: 'terminal', service: 'full_text', parameters: { value: query } },
      return_type: 'entry',
      request_options: { paginate: { start: 0, rows: limit }, results_verbosity: 'minimal' },
    }),
  });

  const ids = (found.result_set || [])
    .map((row) => String(row.identifier || ''))
    .filter(Boolean)
    .slice(0, limit);

  const entries = [];
  for (const pdbId of ids) {
    let meta = {};
    try {
      meta = await getJson(RCSB_ENTRY.replace('{id}', pdbId));
    } catch {
      meta = {};
    }
    const info = meta.rcsb_entry_info || {};
    entries.push({
      pdb_id: pdbId,
      title: String((meta.struct || {}).title || '').trim(),
      method: (meta.exptl || []).map((e) => String(e.method || '')).join(', '),
      resolution: (info.resolution_combined || [null])[0],
      polymer_entities: info.polymer_entity_count,
      chains: info.deposited_polymer_entity_instance_count,
      residues: info.deposited_modeled_polymer_monomer_count,
    });
  }
  return {
    query, total: found.total_count || entries.length, entries,
    source: 'RCSB PDB search API (search.rcsb.org)',
    // Said plainly, because the alternative is the model deciding the search
    // is broken and giving up on a line of work that only needed rewording.
    ...(entries.length ? {} : {
      note: `nothing in the PDB matches "${query}". The search worked -- that is `
        + 'the answer. Try fewer words, or the protein\'s name rather than a '
        + 'description of what it does.',
    }),
  };
});

/* ----------------------------------------------------------------- structures */

async function loadStructure(context, args) {
  if (args.job !== undefined && args.job !== null) {
    const jobId = String(args.job);
    const index = Number(args.design || 0);
    const text = await context.api.designText(jobId, index);
    return [`job${jobId}-design-${index}.pdb`, text, null];
  }

  const pdbId = String(args.pdb_id || '').trim();
  if (pdbId) {
    if (!/^[0-9A-Za-z]{4}$/.test(pdbId)) {
      throw new ToolError(`${pdbId} is not a PDB id; they are four characters, like 7CGO`);
    }
    const url = RCSB_FILE.replace('{id}', pdbId.toUpperCase());
    const response = await fetch(url).catch((error) => {
      throw new ToolError(`cannot reach files.rcsb.org: ${error.message}`);
    });
    if (!response.ok) {
      throw new ToolError(response.status === 404
        ? `the RCSB has no entry ${pdbId.toUpperCase()}`
        : `files.rcsb.org returned ${response.status} for ${pdbId.toUpperCase()}`);
    }
    return [`${pdbId.toUpperCase()}.cif`, await response.text(), null];
  }

  const asked = String(args.file || '').trim();
  if (asked) {
    const file = name(asked);
    const only = await resolveCampaign(context, args.campaign);
    if (only && !only.self) {
      // Asked for by campaign: that campaign's file, even when the workspace
      // has one of the same name. A name two campaigns share is two files, and
      // the person who said whose they meant is owed that one.
      const found = await borrowFrom(context, file, only);
      if (!found) throw new ToolError(await nothingIn(context, only, file));
      return settle(context, found);
    }
    const mine = await workspaceName(context, file);
    if (mine !== null) return [mine, await context.campaign.readFile(mine), null];
    const found = await borrowFrom(context, file);
    if (found) return settle(context, found);
    throw new ToolError(await nothingNamed(context, file));
  }
  throw new ToolError('give a pdb_id, a file, or a job and design to open');
}

/* ------------------------------------------------------- earlier campaigns */

// A port of the same block in agent_tools.py, name for name. A campaign is not
// an island: what an earlier one made, and why, is in this browser, and the
// agent can read it, find it and build on it -- with the note its author left
// on each result, which is most of what makes a file safe to build on.

const STRUCTURE_SUFFIX = /\.(pdb|cif|ent|mmcif|pdb1)$/i;
const STRUCTURE_ORDER = ['.pdb', '.cif', '.ent', '.mmcif', '.pdb1'];
const LIBRARY_SHOWN = 60;
const LIBRARY_MAX = 200;
const CAMPAIGNS_SHOWN = 25;
const CAMPAIGNS_MAX = 100;
// Results before working files.
const LIBRARY_ORDER = { result: 0, 'working file': 1 };
const LAST_WORDS_CHARS = 4000;
const NOTE_SHOWN_CHARS = 400;
const NOTES_CHARS = 12000;

function limitOf(value, fallback, ceiling) {
  if (value === null || value === undefined || value === '') return fallback;
  const wanted = Math.trunc(Number(value));
  if (!Number.isFinite(wanted)) return fallback;
  return Math.max(1, Math.min(wanted, ceiling));
}

/** Every word of the query is somewhere in the texts, in any case. */
function mentions(query, ...texts) {
  const words = String(query || '').toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const haystack = texts.map((text) => String(text ?? '')).join(' ').toLowerCase();
  return words.every((word) => haystack.includes(word));
}

function whenOf(stamp) {
  const seconds = Number(stamp);
  if (!Number.isFinite(seconds) || seconds <= 0) return '';
  const iso = new Date(seconds * 1000).toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC`;
}

function stemOf(text) {
  const dot = text.lastIndexOf('.');
  return dot < 0 ? text : text.slice(0, dot);
}

/** The other campaigns this account has here, newest first, each with its record. */
async function earlierCampaigns(context) {
  if (typeof context.earlier !== 'function') return [];
  const found = [];
  for (const state of await context.earlier()) {
    if (!state || !state.id) continue;
    const title = String(state.title || '').trim();
    found.push({
      id: String(state.id), state, title,
      at: Number(state.updated || state.created || 0),
      label: title ? `${state.id} (${title.slice(0, 48)})` : String(state.id),
    });
  }
  return found;
}

function someOf(others) {
  if (!others.length) return '; this browser has no earlier campaigns.';
  return `. Latest: ${others.slice(0, 6).map((entry) => entry.label).join('; ')}.`;
}

/**
 * The earlier campaign a person's words name; null if none was named.
 *
 * An id, the front of one, or a few words of the title. More than one match is
 * an error that names them, because picking one quietly is how the wrong
 * campaign's ring gets built on.
 */
async function resolveCampaign(context, ref) {
  const asked = String(ref ?? '').trim();
  if (!asked) return null;
  const mine = String(context.campaign.state.id || '');
  if (asked === mine) return { id: mine, self: true };
  const wanted = asked.toLowerCase();
  const others = await earlierCampaigns(context);
  const exact = others.filter((entry) => entry.id.toLowerCase() === wanted);
  if (exact.length) return exact[0];
  const byId = wanted.length >= 4
    ? others.filter((entry) => entry.id.toLowerCase().startsWith(wanted)) : [];
  const hits = byId.length ? byId
    : others.filter((entry) => mentions(wanted, entry.title, entry.state.goal));
  if (hits.length === 1) return hits[0];
  if (!hits.length) {
    throw new ToolError(`no earlier campaign matches '${asked}'. list_campaigns shows what `
      + `there is${someOf(others)}`);
  }
  throw new ToolError(`'${asked}' matches ${hits.length} earlier campaigns, so which one is not `
    + `clear: ${hits.slice(0, 8).map((entry) => entry.label).join('; ')}. Say its id.`);
}

function resultsOf(entry) {
  const out = {};
  for (const record of entry.state.artifacts || []) {
    if (record && record.name) out[String(record.name)] = record;
  }
  return out;
}

/** Every structure this campaign may open without being handed it. */
async function libraryOf(context) {
  const out = [];
  for (const entry of await earlierCampaigns(context)) {
    const results = resultsOf(entry);
    for (const [kind, rows] of [['result', Object.values(results)],
                                ['working file', entry.state.file_index || []]]) {
      for (const row of rows) {
        const name = String(row.name || '');
        if (!STRUCTURE_SUFFIX.test(name)) continue;
        const result = kind === 'result' ? row : {};
        out.push({
          name, source: kind, where: entry.label, bytes: row.bytes || 0,
          at: Number(row.at || entry.at), campaign: entry.id, title: entry.title,
          note: String(result.note || ''),
          job: result.job, design: result.design,
          made_from: result.source, atoms: result.atoms,
        });
      }
    }
  }
  return out;
}

/** One line of `list_library`: the name, whose it is, and what it was said to be. */
function libraryRow(entry) {
  const row = { file: entry.name, kind: entry.source, from: entry.where, bytes: entry.bytes,
                when: whenOf(entry.at), campaign: entry.campaign };
  if (entry.note) row.note = entry.note.slice(0, NOTE_SHOWN_CHARS);
  for (const key of ['job', 'design', 'made_from', 'atoms']) {
    if (entry[key] !== undefined && entry[key] !== null && entry[key] !== '') row[key] = entry[key];
  }
  return row;
}

/** A library file by name or by stem, with its text and where it came from. */
async function borrowFrom(context, asked, only = null) {
  const wanted = asked.toLowerCase();
  const stem = stemOf(wanted);
  const library = (await libraryOf(context))
    .filter((entry) => !only || entry.campaign === only.id);
  let hits = library.filter((entry) => entry.name.toLowerCase() === wanted);
  if (!hits.length) hits = library.filter((entry) => stemOf(entry.name.toLowerCase()) === stem);
  if (!hits.length) return null;
  // A published result is the one somebody stood behind, so it beats a working
  // file of the same name even in an older campaign. Stable: newest stays first.
  hits = hits.map((entry, index) => [entry, index])
    .sort((a, b) => ((LIBRARY_ORDER[a[0].source] ?? 2) - (LIBRARY_ORDER[b[0].source] ?? 2))
                    || (a[1] - b[1]))
    .map(([entry]) => entry);

  let hit = null;
  let text = null;
  for (const entry of hits) {
    const got = await context.borrow(entry.campaign, entry.name, entry.source);
    if (got) { hit = entry; text = got.text; break; }
  }
  if (!hit) return null;

  // The same name in another campaign is only a hazard when it is a different
  // file: a result saved from a working file is one structure twice.
  const also = [];
  for (const other of hits) {
    if (other === hit || other.campaign === hit.campaign || also.includes(other.campaign)) continue;
    const got = await context.borrow(other.campaign, other.name, other.source);
    if (got && got.text !== text) also.push(other.campaign);
  }

  const origin = { kind: hit.source, campaign: hit.campaign };
  if (hit.title) origin.title = hit.title;
  if (hit.note) origin.note = hit.note;
  for (const key of ['job', 'design', 'made_from']) {
    if (hit[key] !== undefined && hit[key] !== null && hit[key] !== '') origin[key] = hit[key];
  }
  if (also.length) {
    origin.also_in = also;
    origin.warning = 'other campaigns have a different file of this name; this is the newest. '
      + 'Pass `campaign` to say whose you mean';
  }
  return { name: name(hit.name), text, origin, entry: hit };
}

/**
 * A borrowed file's name here: its own, unless that would overwrite another.
 * A workspace may already hold a different file called the same, and replacing
 * it would silently change what every later call on that name measures.
 */
async function settle(context, found) {
  let { name: file, origin } = found;
  const held = await context.campaign.readFile(file);
  if (held !== null && held !== found.text) {
    const tag = String(found.entry.campaign || 'earlier').slice(0, 6);
    const dot = file.lastIndexOf('.');
    const renamed = dot >= 0 ? `${file.slice(0, dot)}-${tag}${file.slice(dot)}` : `${file}-${tag}`;
    origin = { ...origin, renamed: `the workspace already has a different ${file}` };
    file = renamed;
  }
  return [file, found.text, origin];
}

/**
 * This campaign's own file for a name: exact, or by stem when it has no extension.
 *
 * The viewer names a structure without its extension and a handed-over file is
 * stored with one, so without this the scene's own name missed the workspace,
 * went to the library and found an earlier campaign's file of the same name --
 * which then replaced the one on screen.
 */
async function workspaceName(context, asked) {
  if (await context.campaign.hasFile(asked)) return asked;
  if (STRUCTURE_SUFFIX.test(asked)) return null;
  const wanted = asked.toLowerCase();
  const hits = (await context.campaign.listFiles())
    .map((file) => file.name)
    .filter((file) => STRUCTURE_SUFFIX.test(file) && stemOf(file.toLowerCase()) === wanted);
  hits.sort((a, b) => STRUCTURE_ORDER.indexOf(a.slice(a.lastIndexOf('.')).toLowerCase())
                    - STRUCTURE_ORDER.indexOf(b.slice(b.lastIndexOf('.')).toLowerCase()));
  return hits.length ? hits[0] : null;
}

async function nothingIn(context, only, file) {
  const have = (await libraryOf(context)).filter((entry) => entry.campaign === only.id)
    .map((entry) => entry.name);
  let message = `campaign ${only.id} has no structure called '${file}'.`;
  message += have.length
    ? ` It has: ${have.slice(0, 15).join(', ')}.`
    : ' It left no structure files; read_record with campaign shows its jobs.';
  return message;
}

/** Never a bare refusal: say what there is instead. */
async function nothingNamed(context, file) {
  const have = (await context.campaign.listFiles()).map((f) => f.name).sort();
  const library = await libraryOf(context);
  let message = `there is no structure called '${file}'.`;
  message += have.length
    ? ` This campaign's workspace has: ${have.slice(0, 12).join(', ')}.`
    : " This campaign's workspace is empty.";
  if (library.length) {
    const results = library.filter((entry) => entry.source === 'result');
    const names = [...results, ...library].slice(0, 12)
      .map((entry) => `${entry.name} (${entry.source})`).join(', ');
    message += ` You can also open any of these by name, and list_library shows them all: ${names}. `
      + 'list_campaigns finds an earlier campaign by what it was about.';
  } else {
    message += ' Nothing is in the library either, so open a pdb_id or run a design first.';
  }
  return message;
}

/** What a campaign says about itself, for a `query` to look through. */
function campaignText(entry) {
  const state = entry.state;
  const texts = [entry.id, entry.title, state.goal];
  for (const [file, record] of Object.entries(resultsOf(entry))) texts.push(file, record.note);
  for (const note of state.notes || []) texts.push(note.text);
  return texts;
}

/** A campaign as the overview shows it: enough to tell which one is meant. */
function campaignRow(entry) {
  const state = entry.state;
  const results = Object.keys(resultsOf(entry));
  const row = {
    campaign: entry.id, title: entry.title, goal: String(state.goal || '').slice(0, 240),
    status: state.status || '', when: whenOf(state.updated || entry.at),
    results: results.slice(0, 8), result_count: results.length,
    files: (state.file_index || []).length,
    jobs: (state.jobs || []).slice(0, 12),
    notes: Number(state.note_count || (state.notes || []).length || 0),
  };
  if (results.length > 8) row.results_not_shown = results.length - 8;
  if (state.error) row.error = String(state.error).slice(0, 200);
  return row;
}

/** An earlier campaign, read back: what it was asked, what it knew, what it left. */
async function recallCampaign(context, entry) {
  const state = entry.state;
  let notes = (state.notes || []).map((note) => `[${note.kind}] ${note.text}`).join('\n\n');
  // The newest notes decide the most, so it is the start that goes.
  if (notes.length > NOTES_CHARS) notes = `…earlier notes cut…\n\n${notes.slice(-NOTES_CHARS)}`;
  let words = String((await context.lastWords(entry.id)) || '');
  if (words.length > LAST_WORDS_CHARS) words = `${words.slice(0, LAST_WORDS_CHARS)} …`;
  const results = Object.entries(resultsOf(entry)).map(([file, record]) => {
    const kept = { file };
    for (const [key, value] of Object.entries(record)) {
      if (['name', 'download', 'at', 'bytes'].includes(key)) continue;
      if (value === null || value === undefined || value === '') continue;
      if (typeof value === 'object' && !Array.isArray(value) && !Object.keys(value).length) continue;
      kept[key] = value;
    }
    return kept;
  });
  return {
    campaign: entry.id, title: entry.title, read_only: true,
    goal: String(state.goal || '').slice(0, 1500),
    status: state.status || '', when: whenOf(state.updated || entry.at),
    error: String(state.error || '').slice(0, 300),
    spent: state.spent || {},
    last_words: words,
    notes,
    jobs: state.jobs || [],
    scans: state.scans || [],
    results,
    files: (state.file_index || []).map((file) => file.name).sort(),
    how: 'its files open with open_structure (file, campaign); its jobs with open_structure '
      + '(job, design) or job_status; nothing here has been copied into this campaign',
  };
}

body('open_structure', async (context, args) => {
  const [file, text, origin] = await loadStructure(context, args);
  const written = await context.campaign.writeFile(file, text);
  const summary = ACTIONS.summary({ structure: { text, name: written } });
  const out = { file: written, bytes: text.length, ...summary };
  if (origin) out.from = origin;
  return out;
});

body('list_library', async (context, args) => {
  const mine = (await context.campaign.listFiles()).map((f) => f.name).sort();
  // The library on a laptop is other campaigns' directories plus the sample
  // and cache folders. Here it is the other campaigns this account has in this
  // browser -- which is the part that matters, because "the ring from last
  // time" is almost always in one of them.
  const only = await resolveCampaign(context, args.campaign);
  const query = String(args.query || '').trim();
  const limit = limitOf(args.limit, LIBRARY_SHOWN, LIBRARY_MAX);
  const self = Boolean(only && only.self);
  const entries = self ? [] : (await libraryOf(context)).filter((entry) =>
    (!only || entry.campaign === only.id) && mentions(query, entry.name, entry.note, entry.where));
  // A published result is the thing somebody stood behind, so it leads: a
  // campaign that left sixty working files must not push another campaign's one
  // real design off the end of the list. Stable, so newest stays first.
  const ordered = entries.map((entry, index) => [entry, index])
    .sort((a, b) => ((LIBRARY_ORDER[a[0].source] ?? 2) - (LIBRARY_ORDER[b[0].source] ?? 2))
                    || (a[1] - b[1]))
    .map(([entry]) => entry);
  const shelf = ordered.slice(0, limit).map(libraryRow);
  const out = {
    workspace: mine,
    library: shelf,
    total: ordered.length,
    how: 'open_structure with file set to any of these names copies it into this '
      + "campaign's workspace; the extension is optional. Add campaign when the same "
      + 'name is in more than one',
  };
  if (ordered.length > shelf.length) {
    out.more = `${ordered.length - shelf.length} more not shown; narrow it with campaign or `
      + 'query, or raise limit';
  }
  if (self) out.note = "that is this campaign: its own files are the workspace above";
  else if (!ordered.length && !query && !only) {
    out.note = 'nothing from earlier campaigns is in this browser. A campaign run on another '
      + 'machine is not reachable from here.';
  }
  return out;
});

body('list_campaigns', async (context, args) => {
  const query = String(args.query || '').trim();
  const limit = limitOf(args.limit, CAMPAIGNS_SHOWN, CAMPAIGNS_MAX);
  const rows = (await earlierCampaigns(context))
    .filter((entry) => !query || mentions(query, ...campaignText(entry)))
    .map(campaignRow);
  const out = {
    campaigns: rows.slice(0, limit),
    total: rows.length,
    this_campaign: context.campaign.state.id,
    how: 'read_record with campaign set to an id reads what it concluded; list_library '
      + 'with campaign lists its files; open_structure with file and campaign opens one',
  };
  if (rows.length > limit) out.more = `${rows.length - limit} more not shown; narrow it with query`;
  if (!rows.length) {
    out.note = query ? 'no earlier campaign matches that'
      : 'this browser has no earlier campaigns. A campaign run on another machine is not '
        + 'reachable from here.';
  }
  return out;
});

// What is on the viewer's screen now, as the viewer last said. The schema and
// the description live in proteincad/agent_tools.py, like every other tool's;
// this is the same answer computed against the browser campaign's state.
body('current_scene', async (context) => {
  const held = context.campaign.state.scene;
  if (!held || !held.scene) {
    const shared = context.campaign.state.watch_scene;
    return {
      structures: [], maps: [], selection: [],
      why: shared
        ? 'nothing is loaded in the viewer, or the page is not open'
        : 'the viewer has not said what is on screen. The campaign was started '
          + 'without it',
      how: 'ask the person to load a structure, or open one yourself with '
        + 'open_structure -- do not claim they have nothing open',
    };
  }
  const scene = held.scene;
  const files = (await context.campaign.listFiles()).map((entry) => entry.name);
  const byLower = new Map(files.map((name) => [name.toLowerCase(), name]));
  const workspaceFile = (name) => {
    const stem = String(name || '').trim();
    const safe = stem.replace(/[^A-Za-z0-9._-]/g, '_');
    for (const candidate of [stem, `${stem}.pdb`, `${stem}.cif`, safe, `${safe}.pdb`]) {
      const hit = byLower.get(candidate.toLowerCase());
      if (hit) return hit;
    }
    return null;
  };
  return {
    structures: (scene.structures || []).map((item) => ({
      name: item.name,
      file: workspaceFile(item.name),
      title: item.title || '',
      // Without the per-chain sequences: they are the biggest thing in a
      // scene and almost never what is being asked about.
      chains: (item.chains || []).map((chain) => ({
        id: chain.id, kind: chain.kind, residues: chain.residues,
      })),
      residues: item.residues,
      atoms: item.atoms,
      shown_as: item.representation,
      visible: item.visible !== false,
    })),
    maps: (scene.maps || []).map((map) => ({
      name: map.name, title: map.title || '', open_with: map.open_with,
    })),
    selection: scene.selection || [],
    as_of: held.at,
    note: '`file` is the workspace copy; a null one is on their screen but not '
      + 'in your workspace yet',
  };
});

body('open_map', async (context, args) => {
  const asked = String(args.emdb_id || '').trim();
  let file = String(args.file || '').trim();
  if (!asked && !file) {
    throw new ToolError('give an emdb_id to fetch, or the file of a map already here');
  }

  let meta = {};
  let grid;
  if (asked) {
    const id = emdbId(asked);
    if (!id) throw new ToolError(`${asked} is not an EMDB id; they look like EMD-25575`);
    try {
      const entry = await getJson(entryUrl(id));
      const admin = entry.admin || {};
      const contour = (((entry.map || {}).contour_list || {}).contour || [])[0];
      meta = {
        title: ((entry.admin || {}).title) || (entry.struct || {}).title || '',
        contour: contour ? Number(contour.level) : null,
        resolution: ((entry.structure_determination_list || {})),
      };
      void admin;
    } catch {
      meta = {};
    }
    const response = await fetch(mapUrl(id)).catch((error) => {
      throw new ToolError(`cannot reach the EBI: ${error.message}`);
    });
    if (!response.ok) throw new ToolError(`the EBI has no map for ${id} (${response.status})`);
    const bytes = new Uint8Array(await (await response.clone()).arrayBuffer());
    file = `${id.toLowerCase().replace(/-/g, '_')}.map`;
    await context.campaign.writeBinary(file, bytes);
    grid = await readCCP4Stream(response, { filename: `${file}.gz` })
      .catch(async () => parseGrid(bytes));
  } else {
    file = name(file);
    const bytes = await context.campaign.readBinary(file);
    if (!bytes) throw new ToolError(`there is no map ${file} in the workspace`);
    grid = await parseGrid(bytes);
  }

  const request = { map: new DensityMap(grid, file), name: file };
  if (args.level !== undefined && args.level !== null) request.level = Number(args.level);
  else if (meta.contour !== null && meta.contour !== undefined) request.recommended = meta.contour;
  if (String(args.structure || '').trim()) {
    const source = name(args.structure);
    request.structure = { text: await readText(context, source), name: source };
  }

  const found = await ACTIONS.density(request);
  const reply = { file, ...found };
  if (meta.title) reply.title = meta.title;
  return reply;
});

async function parseGrid(bytes) {
  const gz = bytes[0] === 0x1f && bytes[1] === 0x8b;
  const response = new Response(gz ? new Blob([bytes]) : new Blob([bytes]));
  return readCCP4Stream(response, { filename: gz ? 'map.gz' : 'map' });
}

body('inspect_site', async (context, args) => {
  const file = name(args.file);
  return ACTIONS.select({
    structure: { text: await readText(context, file), name: file }, site: args.site,
  });
});

body('measure_structure', async (context, args) => {
  const file = name(args.file);
  // `split` and `against` are passed through only when given, and not defaulted:
  // the action answers "against without split" itself, and an empty one sent
  // here would answer it first.
  const request = { structure: { text: await readText(context, file), name: file } };
  if (args.split !== undefined && args.split !== null) request.split = args.split;
  if (args.against !== undefined && args.against !== null) request.against = args.against;
  return ACTIONS.measure(request);
});

body('crop_structure', async (context, args) => {
  const source = name(args.file);
  const text = await readText(context, source);
  const cropped = ACTIONS.crop({
    structure: { text, name: source },
    site: args.site,
    radius: Number(args.radius) || 12,
    includeLigands: Boolean(args.include_ligands),
  });
  const out = name(args.name || `${source.replace(/\.[^.]*$/, '')}-crop.pdb`);
  const written = await context.campaign.writeFile(
    out, await carry(context, cropped.pdb, source));
  return {
    file: written, atoms: cropped.atoms, residues: cropped.residues,
    spans: cropped.spans, site: cropped.site,
  };
});

/** `calmodulin-no-ca.pdb`. The same rule as `_stripped_name` in agent_tools.py. */
function strippedName(source, ligands) {
  const said = ligands.map((value) => value.replace(/[^A-Za-z0-9]+/g, '').toLowerCase())
    .filter(Boolean).slice(0, 3);
  return `${source.replace(/\.[^.]*$/, '')}-no-${said.join('-') || 'ligand'}.pdb`;
}

body('strip_ligand', async (context, args) => {
  const source = name(args.file);
  const ligands = names(args.ligand);
  if (!ligands.length) {
    throw new ToolError('say which ligand to remove, by name -- `CA` -- or as `A-149`. '
      + 'Nothing is removed that was not named.');
  }
  const out = name(args.name || strippedName(source, ligands));
  if (out === source) {
    throw new ToolError(`\`${out}\` is the file this copy is made from, and a copy that `
      + 'replaced its source would leave no holo to compare it with. Give it another name.');
  }
  const { pdb, ...done } = ACTIONS.strip({
    structure: { text: await readText(context, source), name: source }, ligand: ligands,
  });
  const written = await context.campaign.writeFile(out, await carry(context, pdb, source));
  return { file: written, from: source, ...done };
});

/* ------------------------------------------------------------ point mutation

   The mirror of `mutate_residue` in agent_tools.py, and of the pair and the comparison below
   it. Three things, and the wording keeps them apart: `mutate_residue` is a MODEL (a side chain
   placed on a backbone that does not move, in milliseconds), `predict_structure` with `mutate`
   is a PREDICTION (the mutant and its wild type, made the same way), and `compare_mutant` is
   the SHIFT between them against how far two wild-type samples differ. None of them is a
   stability change, an affinity or an effect on function.

   The modules are imported when a tool needs them, not at the top of this file: a page that
   was pushed without `core/mutate.js` or `core/shift.js` must still design, so the two tools
   answer that they are not here instead of taking the whole agent down with them. The
   sentences are word for word the Python's; tools/check_agent.mjs sends one request through
   both.                                                                              */

const MUTATE_READING =
  '`clash_count` and `worst_overlap` are overlaps between heavy atoms in a rigid model: no '
  + 'clash means the side chain fits where this backbone is, not that the protein is stable or '
  + 'that the change does nothing. `contacts` count neighbours, not energy. Only a prediction '
  + '(`predict_structure` with `mutate`, then `compare_mutant`) lets the backbone move, and '
  + 'that is a shift, not a stability change.';

const MUTATE_NO_FIT =
  'no alternative places without a clash in this model. Say so, and do not spend a '
  + 'prediction on this position unless the person asked: a clash in a rigid model can vanish '
  + 'when the backbone moves, which makes it their call and not yours.';

const COMPARE_READING =
  'Read `verdict` with `limits`. A predicted shift is not a change in stability, an affinity '
  + 'or an effect on function. Boltz-1 moves little for one substitution, so no shift is '
  + 'expected and is NOT evidence of no effect. With one wild-type sample there is no noise '
  + 'floor (`noise` is null) and a shift cannot be told from sampling. A shift beyond noise is '
  + 'something to check (another seed, `score_site` on the site), not a finding. The 1.0 A core '
  + 'cutoff and the 0.5 A noise minimum are conventions, not measurements.';

const MUTATE_NEEDS_FILE =
  '`mutate` changes residues of a structure file, so it needs a workspace `file` -- not a '
  + '`job`, and not typed `entities` alone. A design a job made: `save_result` it to the '
  + 'workspace first.';

const MUTATE_STRAY =
  '`baseline` and `baseline_job` say where the wild type of a mutant prediction comes from, '
  + 'so they belong to `mutate`. Leave them out, or say what to mutate.';

const MUTATION_NOT_APPLIED =
  'the server accepted the job but its answer carries no mutations in `source`, so it did '
  + 'not apply the substitution: it predates point mutation, and a wild type sent as a mutant '
  + 'would be compared with itself. No job from this call is left running. Nothing more can be '
  + 'done from here.';

const COMPARE_NO_MUTATIONS =
  'has no mutations in its source: it is a wild type, or it ran on a server that predates '
  + 'point mutation. Send a mutant with `predict_structure` and `mutate`.';

const SHIFT_MOVED_SHOWN = 8;
const MUTANT_SAMPLES = 2;

const isGiven = (value) => value !== undefined && value !== null && value !== ''
  && !(Array.isArray(value) && !value.length)
  && !(typeof value === 'object' && !Array.isArray(value) && !Object.keys(value).length);

/** The swap and shift modules, or a plain refusal when this page was pushed without them. */
const LAZY = new Map();
async function lazyModule(path, what) {
  if (!LAZY.has(path)) {
    LAZY.set(path, (path === 'mutate' ? import('../core/mutate.js') : import('../core/shift.js'))
      .then((found) => found, () => null));
  }
  const found = await LAZY.get(path);
  if (!found) {
    throw new ToolError(`${what} is not on this deployment, so this tool cannot run here. `
      + 'Nothing was sent.');
  }
  return found;
}

const mutateLib = () => lazyModule('mutate', 'the point-mutation module (core/mutate.js)');
const shiftLib = () => lazyModule('shift', 'the shift module (core/shift.js)');

/** A refusal out of the swap module, with its code: the Python says the same words. */
function mutateRefusal(error) {
  if (error instanceof ToolError) return error;
  const code = error && error.code;
  return new ToolError(code ? `${error.message} [${code}]` : String((error && error.message) || error));
}

function plural(count, word) { return `${count} ${word}${count === 1 ? '' : 's'}`; }

/** What was asked, as short words: `A-45 to TRP`, `A:L45W`, a list joined by commas. */
function askWords(raw) {
  if (Array.isArray(raw)) return raw.map(askWords).join(', ');
  if (raw && typeof raw === 'object') {
    return Object.entries(raw).map(([key, value]) => `${key} to ${value}`).join(', ');
  }
  return String(raw);
}

/** Protein chain ids, once each, in file order. */
function proteinChainIds(structure) {
  const seen = [];
  for (const res of structure.residues) {
    if (res.kind !== Kind.PROTEIN) continue;
    const id = structure.chains[res.chainIndex].id;
    if (!seen.includes(id)) seen.push(id);
  }
  return seen;
}

async function mutableStructure(context, source) {
  const text = await readText(context, source);
  try {
    return parseStructure(text, source);
  } catch (error) {
    throw mutateRefusal(error);
  }
}

/** Which residue `scan` means: `A-45`, `A:45`, or `45` where there is one protein chain. */
async function scanIndex(structure, asked) {
  const M = await mutateLib();
  const text = String(asked).trim();
  const found = /^(?:([A-Za-z0-9]+)[-:])?(-?\d+)([A-Za-z]?)$/.exec(text);
  if (!found) {
    throw new ToolError(`cannot read '${text}' as a residue to scan: write it as `
      + '<chain>-<number>, for example A-45 [unreadable]');
  }
  let chain = found[1];
  const number = parseInt(found[2], 10);
  const insertion = found[3].toUpperCase();
  if (chain === undefined) {
    const chains = proteinChainIds(structure);
    if (chains.length !== 1) {
      throw new ToolError(`'${text}' gives no chain and this structure has `
        + (chains.length ? `more than one protein chain (${chains.join(', ')})` : 'no protein chain')
        + `: name the chain, for example ${(chains.length ? chains : ['A'])[0]}-${number}`
        + ' [ambiguous_chain]');
    }
    [chain] = chains;
  }
  for (const probe of ['ALA', 'GLY']) {
    try {
      return M.parseMutations({ [`${chain}-${number}${insertion}`]: probe }, structure)[0].residueIndex;
    } catch (error) {
      if (!(error && error.code === 'same_residue')) throw mutateRefusal(error);
    }
  }
  throw new ToolError(`${chain}-${number}${insertion} cannot be scanned [refused]`);
}

const MUTATE_KEPT = ['label', 'chain', 'number', 'insertion', 'from', 'to', 'rotamer',
  'clash_count', 'worst_overlap', 'clashes', 'contacts', 'warnings', 'flags'];

/** `L18W`, or `A.L18W` where two protein chains could be mixed up; several joined by `_`. */
function mutantTag(M, results, chains) {
  let tags = results.map((r) => `${chains > 1 ? `${r.chain}.` : ''}${M.AMINO.threeToOne[r.from]}`
    + `${r.number}${r.insertion}${M.AMINO.threeToOne[r.to]}`);
  if (tags.length > 4) tags = [...tags.slice(0, 3), `${tags.length - 3}more`];
  return tags.join('_');
}

body('mutate_residue', async (context, args) => {
  const source = name(args.file);
  const asked = args.changes;
  const hasChanges = isGiven(asked);
  const scan = String(args.scan || '').trim();
  if (hasChanges && scan) {
    throw new ToolError('give `changes` to make a swap or `scan` to rank the alternatives at one '
      + 'residue, not both');
  }
  if (!hasChanges && !scan) {
    throw new ToolError('say what to do: `changes` (for example {"A-45": "TRP"}) to swap '
      + 'residues, or `scan` (for example A-45) to rank the alternatives at one');
  }
  await refusePlaceholderInput(context, source);
  const M = await mutateLib();
  const structure = await mutableStructure(context, source);
  if (scan) {
    const index = await scanIndex(structure, scan);
    let report;
    try {
      report = M.scanReport(structure, index);
    } catch (error) {
      throw mutateRefusal(error);
    }
    const rows = report.alternatives;
    const fits = rows.filter((row) => row.clash_count === 0).map((row) => row.to);
    return {
      scan: report.residue, from: source, written: null, alternatives: rows, fits,
      verdict: fits.length
        ? `${fits.length} of ${rows.length} alternatives place without a clash in this model, `
          + 'best first; that is the order of a rigid model\'s fit, not a prediction of anything'
        : MUTATE_NO_FIT,
      thresholds: report.thresholds, caveat: report.caveat, how_to_read: MUTATE_READING,
    };
  }
  let out = args.name ? name(args.name) : '';
  let made;
  try {
    made = M.mutateStructure(structure, asked);
  } catch (error) {
    throw mutateRefusal(error);
  }
  const results = made.results;
  out = out || `${source.replace(/\.[^.]*$/, '')}-${mutantTag(M, results, proteinChainIds(structure).length)}.pdb`;
  if (!out.toLowerCase().endsWith('.pdb')) out += '.pdb';
  if (out === source) {
    throw new ToolError(`\`${out}\` is the file this copy is made from, and a copy that replaced `
      + 'its source would leave no wild type to compare it with. Give it another name.');
  }
  const text = writePDB([{ structure: made.structure }]);
  const written = await context.campaign.writeFile(out, await carry(context, text, source));
  return {
    file: written, from: source,
    mutated: results.map((r) => `${r.label} ${r.from}->${r.to}`),
    changes: results.map((r) => Object.fromEntries(MUTATE_KEPT.map((key) => [key, r[key]]))),
    caveat: results[0].caveat, how_to_read: MUTATE_READING,
    next: `\`predict_structure\` with \`file\` \`${source}\` and \`mutate\` predicts this swap `
      + 'beside its wild type: from the original file, not from this copy, because the '
      + 'wild type is the file\'s own sequence. Scan first, so that a position that '
      + 'clashes is not paid for.',
  };
});

body('sequence_identity', async (context, args) => {
  const one = name(args.file_a);
  const two = name(args.file_b);
  return ACTIONS.identity({
    a: { text: await readText(context, one), name: one },
    b: { text: await readText(context, two), name: two },
    chain_a: String(args.chain_a || '').trim(),
    chain_b: String(args.chain_b || '').trim(),
  });
});

body('make_backbone', async (context, args) => {
  const length = Number(args.length || 0);
  if (length < 8 || length > 600) {
    throw new ToolError('length has to be between 8 and 600 residues');
  }
  const residues = helicalBundle(length, Number(args.seed) || 0);
  const pdb = toPDB(residues, {
    title: `proteinCAD placeholder bundle, ${length} residues`,
  });
  const out = name(args.name || `bundle-${length}.pdb`);
  const written = await context.campaign.writeFile(out, pdb);
  return {
    file: written,
    residues: residues.length,
    radius_of_gyration: Number(radiusOfGyration(residues).toFixed(2)),
    note: 'placeholder geometry, not a design',
  };
});

/* ------------------------------------------------------------------ designing */

body('design_catalogue', async (context, args) => {
  const full = await context.api.designOptions();
  const engines = full.engines || [];
  const askedEngine = String(args.engine || '').trim().toLowerCase();
  const askedMode = String(args.mode || '').trim().toLowerCase();

  const reply = {
    runners: ['cloud'],
    default_runner: 'cloud',
    real_runners: ['cloud'],
    runner_note: 'this is the hosted deployment, so there is one runner and it is a real '
      + 'GPU. There is no `mock` here at all: the API picks the runner itself. A design '
      + 'costs money and pauses for approval, which is normal. To check a spec for free, '
      + 'use `build_spec` -- it runs the same validator the submit path runs.',
    mock_allowed: false,
    default_engine: full.default_engine,
  };

  if (!askedEngine && !askedMode) {
    reply.engines = engines.map((entry) => ({
      id: entry.id,
      label: entry.label,
      help: entry.help,
      protocols: (entry.modes || []).map((mode) => ({
        id: mode.id,
        label: mode.label,
        help: mode.help,
        needs: Object.fromEntries(['target', 'hotspots', 'contigs', 'ligand', 'site']
          .filter((key) => mode[key]).map((key) => [key, mode[key]])),
        ...(mode.per_subunit ? { length_is: 'one subunit' } : {}),
      })),
    }));
    return reply;
  }

  for (const entry of engines) {
    if (askedEngine && entry.id !== askedEngine) continue;
    const modes = (entry.modes || []).filter((mode) => !askedMode || mode.id === askedMode);
    if (!modes.length) continue;
    const groups = new Set(modes.flatMap((mode) => mode.groups || []));
    reply.engine = reply.engine || entry.id;
    reply.protocols = [...(reply.protocols || []), ...modes];
    const options = entry.options || [];
    if (!askedMode && options.length * modes.length > 250) {
      // Eleven protocols and forty settings is more than a reply can hold, and
      // what does not fit is cut off the end -- a setting that silently does
      // not exist. Names now, all of it per protocol.
      reply.settings = [...(reply.settings || []),
        ...options.map(({ key, label, group }) => ({ key, label, group }))];
      reply.settings_note = 'names only: this engine has too many to send at once. Ask again '
        + "with a `mode` for that protocol's settings in full.";
    } else {
      reply.settings = [...(reply.settings || []),
        ...options.filter((o) => !askedMode || groups.has(o.group))];
    }
    reply.groups = [...(reply.groups || []),
      ...(entry.groups || []).filter((g) => !askedMode || groups.has(g.id))];
    for (const extra of ['checkpoints', 'tracks', 'plans', 'licence', 'potentials',
      'limits', 'per_subunit', 'selections']) {
      if (entry[extra]) reply[extra] = entry[extra];
    }
    if (entry.id === 'rfdiffusion3') {
      reply.guide = '`rfd3_guide` is the manual for this engine: how each protocol is filled '
        + 'in, what the metrics mean, worked examples. Read `overview` before your first job '
        + "with it and the protocol's own section before that job.";
    }
  }

  if (!reply.protocols) {
    throw new ToolError(askedMode
      ? `no protocol called ${JSON.stringify(askedMode)}. Ask with no arguments to see what there is.`
      : `no engine called ${JSON.stringify(askedEngine)}. Ask with no arguments to see what there is.`);
  }
  return reply;
});

body('rfd3_guide', async (context, args) => {
  if (!GUIDE.size) {
    throw new ToolError('the RFdiffusion3 manual is not on this deployment (rfd3-guide.md is '
      + 'missing from the page). `design_catalogue` still lists every setting');
  }
  const topic = String(args.topic || 'overview').trim().toLowerCase();
  if (!GUIDE.has(topic)) {
    throw new ToolError(`no section called ${JSON.stringify(topic)}. There are: `
      + [...GUIDE.keys()].join(', '));
  }
  return {
    topic,
    text: GUIDE.get(topic).join('\n').trim(),
    topics: [...GUIDE.keys()].filter((key) => key !== topic),
  };
});

/**
 * Build and validate a spec from the agent's arguments.
 *
 * Built by the browser's own builder -- the same `ACTIONS.spec` the Python
 * agent reaches through node -- and then put through `validate_spec` on the
 * API, which is the same function the submit path runs. Two steps, same order,
 * as a person pressing Run. The builder is what makes it correct; the
 * validator is what makes it safe, and it stays on the server because a rule
 * the client could skip is not a rule.
 */
async function specFor(context, args) {
  const askedFile = String(args.file || '').trim();
  const file = askedFile ? name(askedFile) : '';
  const text = file ? await readText(context, file) : '';
  const engine = String(args.engine || 'rfdiffusion').trim().toLowerCase();

  const settings = {
    lengthMin: Number(args.length_min) || 60,
    lengthMax: Number(args.length_max) || Number(args.length_min) || 100,
    numDesigns: Number(args.num_designs) || 1,
    seed: Number(args.seed) || 0,
    cropRadius: Number(args.crop_radius) || 12,
    contigs: String(args.contigs || ''),
    includeLigands: Boolean(args.include_ligands),
    // Read by the two engines that design around a molecule and ignored by the
    // rest. It was missing here while the Python half sent it, so the hosted
    // agent could name a ligand and have the name dropped on the way.
    ligand: String(args.ligand || ''),
    model: 'ec2',
    options: (args.options && typeof args.options === 'object') ? args.options : {},
  };

  const built = ACTIONS.spec({
    structure: text ? { text, name: file } : null,
    engine,
    mode: String(args.mode || 'binder'),
    site: args.site,
    label: file || `de novo ${args.mode}`,
    settings,
  });

  const verdict = await context.api.validate(built.spec);
  if (!verdict.accepted) {
    throw new ToolError(`the server refused that spec: ${verdict.error}`);
  }
  const summary = { ...built.summary };
  for (const key of ['ligands', 'chose', 'dropped', 'dropped_why', 'axis']) {
    if (built[key]) summary[key] = built[key];
  }
  if (verdict.spec.preview) summary.model_input = verdict.spec.preview;
  return [verdict.spec, summary];
}

body('build_spec', async (context, args) => {
  const [, summary] = await specFor(context, args);
  return {
    accepted: true,
    spec: summary,
    note: 'nothing has been run; call submit_design with the same arguments to run it',
  };
});

body('submit_design', async (context, args) => {
  const [spec, summary] = await specFor(context, args);
  const job = await context.api.submit(spec);
  context.note('job', `queued job ${job.id}: ${summary.mode} on `
    + `${(summary.target || {}).name || '?'} on the hosted GPU`);
  return {
    job: job.id, status: job.status, total: job.total, runner: 'cloud', spec: summary,
  };
});

body('assemble_complex', async (context, args) => {
  if (args.job === undefined || args.job === null) throw new ToolError('say which job');
  const index = Number(args.design || 0);
  const built = await context.api.complex(String(args.job), index);
  const out = name(args.name || `job${args.job}-complex-${index}.pdb`);
  const written = await context.campaign.writeFile(out, built.pdb);
  const summary = ACTIONS.summary({ structure: { text: built.pdb, name: out } });
  const designed = built.binderChains || [];
  return {
    file: written,
    atoms: summary.atoms,
    chains: summary.chains.map((c) => c.chain),
    designed_chains: designed,
    target_chains: summary.chains.map((c) => c.chain).filter((c) => !designed.includes(c)),
    note: 'the designed chain and what it was designed against, in one frame',
  };
});

/** Which positions the sequence step was told to leave alone, said back. */
function heldNote(queued) {
  const fixed = queued.fixedPositions || {};
  if (!Object.keys(fixed).length) return {};
  return {
    held: Object.fromEntries(Object.entries(fixed).map(([c, n]) => [c, n.length])),
    held_positions: fixed,
  };
}

/**
 * Said where a weighted multi-state job names LigandMPNN. Word for word the
 * Python's -- `NO_LIGANDMPNN_WEIGHTS` in agent_tools.py and in
 * colab_worker.py -- because a refusal worded three times is a refusal that
 * will eventually make three different claims.
 */
const NO_LIGANDMPNN_WEIGHTS = 'LigandMPNN cannot weight a conformation. It runs here '
  + "through Foundry's sampler, which ties chains by name and takes no per-chain "
  + 'coefficient, so a weighted job would quietly return a sequence compatible with '
  + 'every state -- which is not a switch -- while the reply called it a preference. '
  + "ProteinMPNN carries weights: its tied decoding sums the states' logits and a "
  + 'negative weight subtracts one. Name `proteinmpnn` as the `sequencer` for a '
  + 'weighted multi-state job. But a weight is not the only way to tell two states '
  + 'apart, and for an ion it is not the best one: LigandMPNN conditions each residue '
  + 'on the ligand atoms nearest it, and the states go into the file clear of one '
  + 'another, so an ion placed in one state alone makes that state holo and the other '
  + 'apo in a single UNWEIGHTED tied job. That asks for one sequence suiting the '
  + 'closed state with its ion and the open state without it, which is what a '
  + 'conditional crosslink is -- and it keeps the model that can see the ion.';

/**
 * DynamicMPNN's refusals. Word for word the Python's, which keeps them in
 * colab_worker.py and imports them into agent_tools.py rather than writing them
 * out a third time; the page cannot import Python, so this is the second copy
 * and the last. `check_dynamicmpnn.py` holds the two to each other.
 *
 * Every one of them is something upstream's own evaluation pipeline would do
 * quietly rather than refuse, which is why they are refusals and not warnings.
 */
const NO_DYNAMICMPNN_WEIGHTS = 'DynamicMPNN cannot weight a conformation. Its evaluation config has a `state1` and a `state2` '
  + 'and no coefficient on either, so a weighted job would quietly return a sequence compatible '
  + 'with both states -- which is not a switch -- while the reply called it a preference. '
  + "ProteinMPNN carries weights: its tied decoding sums the states' logits and a negative weight "
  + 'subtracts one. Name `proteinmpnn` as the `sequencer` for a weighted multi-state job. What '
  + 'DynamicMPNN is for is the unweighted question -- one sequence that suits every state it was '
  + "shown -- which it was trained on and ProteinMPNN's tie file only approximates.";

const NO_DYNAMICMPNN_ONE_STATE = 'DynamicMPNN needs at least two conformations: it is an inverse-folding model for a protein '
  + 'shown more than once, and with one structure it has nothing the other two designers do not do '
  + 'better. Pass `states` -- a list of structures of the SAME protein -- instead of `file`, or '
  + 'name `proteinmpnn` (or `ligandmpnn`, which can see a ligand) for a single structure.';

const TOO_MANY_DYNAMICMPNN_STATES = "DynamicMPNN takes two conformations here, and this job has {n}. Upstream's README says the "
  + 'single-chain checkpoints support up to five (k=2,3,5) and the shipped evaluation pipeline does '
  + 'not: its config declares `eval.targets.state1` and `eval.targets.state2`, and `build_request` '
  + 'reads those two keys by name rather than looping, so a third state is SILENTLY IGNORED and the '
  + 'answer comes back designed against the first two with nothing saying so. Refused rather than '
  + 'run, because a quietly two-state answer to a five-state question is the expensive kind of '
  + 'wrong. Send two states, or name `proteinmpnn`, whose tied decoding takes as many as you give '
  + 'it.';

const NO_DYNAMICMPNN_SCORE = 'A DynamicMPNN design has no score of its own. Its sampler writes `samples.csv` with three '
  + 'columns -- id, sequence, length -- and no log likelihood, perplexity or recovery beside a '
  + 'sequence; the numbers in its paper come from a second path that folds every sample with a '
  + 'local AlphaFold 3 and normalises against decoy structures, which is not available here. So '
  + '`mpnn_score` and `mpnn_confidence` are absent on these designs rather than zero, the designs '
  + 'come back in the order they were sampled rather than best first, and what judges them is the '
  + "`preference` block beside each one -- ProteinMPNN scored against each state with the design's "
  + 'own shuffled sequence as the control -- plus a fold check. Do not report a number for one of '
  + 'these designs without saying which model produced the number and what the control was.';

const NO_DYNAMICMPNN_HOLD = 'DynamicMPNN cannot hold a residue. There is no fixed-position key anywhere in its evaluation '
  + 'config, so a hold would be dropped and the design would come back with the residue changed and '
  + 'nothing saying so. For an active site that must survive a two-state design, name '
  + '`proteinmpnn`, which takes held positions in a multi-state job.';

const NO_DYNAMICMPNN_MANY_CHAINS = 'DynamicMPNN designs one chain per conformation. Its config gives each state a `pdb_path` and a '
  + 'single `chain_id`, so a state that designs several chains -- a ring in two conformations, say '
  + '-- has no way of being asked for. Name `proteinmpnn`, which ties as many chains as you give '
  + 'it, or design one subunit and build the ring from the answer.';

/** How many conformations DynamicMPNN takes, which is not what its README says. */
const DYNAMICMPNN_MIN_STATES = 2;
const DYNAMICMPNN_MAX_STATES = 2;

/**
 * The invariant half of the rigid-state refusal; the measured numbers go in
 * front of it. Word for word the Python's `RIGID_STATES` in agent_tools.py.
 */
const RIGID_STATES = 'A sequence cannot be designed to prefer a rigid-body placement; '
  + 'that is not a property a sequence has. Tying positions across this pair with '
  + 'all-positive weights therefore asks for a sequence compatible with two placements '
  + 'of one shape, and every sequence is -- the job would finish, report good numbers, '
  + 'and mean nothing. Two ways on. Sample the second conformation instead of building '
  + "it, so the moving part's own geometry differs: `partial` diffusion from the first "
  + 'state. Or, if you do mean to design against this placement, give that state a '
  + 'NEGATIVE `weight` -- penalising a conformation is something a sequence can do, and '
  + 'a weighted job on this pair is allowed through for exactly that reason.';

/**
 * Word for word the Python's `RIGID_STATES_SAME`. Its own sentence, because
 * "they differ only by a rigid-body turn" is wrong about a pair that does not
 * differ, and the way out of it is different.
 */
const RIGID_STATES_SAME = 'These two states are the same conformation: superposed, '
  + 'nothing in either moves as much as a quarter of an angstrom from the other. There is '
  + 'no second state here to design for or against, whatever the weights say. Sample one.';

/** Word for word the Python's `RIGID_STATES_BUILT`. Only sometimes true. */
const RIGID_STATES_BUILT = 'The part that holds still is not merely similar between the '
  + 'two states, it is the same coordinates: sampling does not reproduce a backbone to '
  + 'that precision, so this second state was built out of the first by moving a part of it.';

/**
 * Refuse a tied job on a pair that differs only by a rigid-body move.
 *
 * Only when every weight is positive: a negative weight makes the request
 * coherent, so Change 1's case goes through and this catches the one that does
 * not. The geometry is `compare_states`' own, so the refusal and the comparison
 * the agent can run by hand cannot disagree about what rigid means.
 */
function refuseRigidStates(prepared) {
  if (prepared.some((state) => state.weight < 0)) return;
  for (let at = 0; at < prepared.length - 1; at++) {
    const first = prepared[at];
    const second = prepared[at + 1];
    let said;
    try {
      said = ACTIONS.compare_states({
        closed: { text: first.pdb, name: first.name },
        open: { text: second.pdb, name: second.name },
      });
    } catch (error) {
      // Unpairable states are a different complaint, and the spec builder makes
      // it with the chain and residue counts in hand.
      if (error instanceof Fault) return;
      throw error;
    }
    const rigid = said.rigid_body || {};
    if (!rigid.rigid_body_only) continue;
    if (rigid.identical) {
      throw new ToolError(`${first.name} and ${second.name}: ${RIGID_STATES_SAME}`);
    }
    throw new ToolError(`${first.name} and ${second.name} differ only by a rigid-body turn `
      + `of one part against the other: ${rigid.held_residues} residues hold still and fit `
      + `to ${rigid.held_fit} A, and the remaining ${rigid.moving_residues} fit THEMSELVES `
      + `to ${rigid.moving_fit} A, so neither part changed shape. `
      + (rigid.same_coordinates ? `${RIGID_STATES_BUILT} ` : '')
      + RIGID_STATES);
  }
}

/**
 * A state's or tie group's weight, as a finite number. Default 1.
 *
 * Validated here rather than left to the server because a weight that is not a
 * number becomes `nan` in the tied logit sum, and every position decoded after
 * it then samples from nans rather than failing -- so the job returns a
 * sequence, and nothing about it says the weighting never happened.
 */
function tieGroups(given) {
  if (!Array.isArray(given)) return given;
  return given.map((group, index) => {
    if (!group || Array.isArray(group) || typeof group !== 'object') return group;
    const chains = chainList(group.chains);
    const asked = group.weights;
    if (asked === undefined || asked === null) return chains;
    if (!Array.isArray(asked) || asked.length !== chains.length) {
      throw new ToolError(`tie group ${index + 1} ties ${chains.length} chains and carries `
        + `${Array.isArray(asked) ? asked.length : 'no'} weights. There is one weight per `
        + "chain, in the same order as the chains, because a weight says how much that "
        + "chain's conformation counts in the tied sum");
    }
    return {
      chains,
      weights: asked.map((value, at) => weightOf(value,
        `the weight on chain ${chains[at]} of tie group ${index + 1}`)),
    };
  });
}

/**
 * The per-state weights, said back in the reply that queued the job.
 *
 * The mirror of `_weights_note` in agent_tools.py. Said because the agent
 * should report what it ASKED for rather than what it meant to ask for: a
 * weight dropped on the way to the model is invisible, and the sequence that
 * comes back looks like an answer either way.
 */
function weightsNote(queued, prepared) {
  const rows = (queued && queued.tiedWeights) || null;
  const asked = (prepared || []).some((s) => s.weight !== 1);
  if (!rows && !asked) return {};
  const out = {};
  if (rows) out.weights = rows;
  if (prepared) {
    out.weights_by_state = Object.fromEntries(prepared.map((s) => [s.name, s.weight]));
  }
  out.weights_note = 'a positive weight asks the sequence to suit that conformation, a '
    + 'negative one asks it to disfavour that conformation, and the magnitude is how '
    + 'much. All weights positive is COMPATIBILITY with every state, which is not a switch.';
  return out;
}

function weightOf(value, what) {
  if (value === undefined || value === null || value === '') return 1;
  const weight = Number(value);
  if (!Number.isFinite(weight)) {
    throw new ToolError(`${what} is a number -- 1 to suit that conformation, negative to `
      + `design against it -- not ${JSON.stringify(value)}`);
  }
  return weight;
}

/**
 * What to say to a hosted call that names a runner. There is one out here, and a
 * name that is not it was being dropped on the floor and the job queued on the
 * GPU anyway, with the reply saying `runner: 'cloud'` as though that were what
 * had been asked for. Bob named `ligandmpnn` -- a runner on a copy somebody runs
 * on their own machine -- and read the reply as that runner having failed.
 */
function refuseRunnerHere(runner) {
  const named = String(runner || '').trim().toLowerCase();
  if (!named || named === 'cloud' || named === 'ec2') return;
  let ligand = ' Leave `runner` out.';
  if (named === 'ligandmpnn') {
    ligand = ' `ligandmpnn` is a runner on a copy of proteinCAD that somebody runs on their '
      + 'own machine, where it chooses sequences and does not fold them. Here LigandMPNN '
      + 'is a `sequencer`, not a runner: name `sequencer: "ligandmpnn"`, leave `runner` '
      + 'out, and it chooses the sequence on the GPU in the same job that checks the fold.';
  } else if (named === 'dynamicmpnn') {
    // The same mistake with the same shape, said separately because the answer
    // ends differently: naming it here does not get you a DynamicMPNN job,
    // because the hosted image has no such environment yet.
    ligand = ' `dynamicmpnn` is a runner on a copy of proteinCAD that somebody runs on their '
      + 'own machine. Here DynamicMPNN would be a `sequencer`, not a runner -- but it is NOT '
      + 'INSTALLED on the hosted machine at all: it needs an environment of its own, which is '
      + 'an image layer nobody has built. A job naming it will be refused by the worker with '
      + 'what is missing. Use `proteinmpnn` for a multi-state job here.';
  }
  throw new ToolError(`\`${named}\` is not a runner on the hosted deployment. There is `
    + `one, \`cloud\`, which is the GPU.${ligand}`);
}

body('fold_design', async (context, args) => {
  refuseRunnerHere(args.runner);
  const settings = {
    numDesigns: Number(args.num_designs) || 8,
    foldTop: Number(args.fold_top) || 2,
    samplingTemp: Number(args.sampling_temp) || 0.1,
    tied: Boolean(args.tie),
  };
  if (args.tie_groups !== undefined && args.tie_groups !== null) {
    settings.tiedGroups = tieGroups(args.tie_groups);
  }
  // Multi-state only. The states are moved apart by default so each one's
  // neighbourhood is its own; this puts them back on top of each other, which
  // is only right for reproducing a design made before they were separated.
  if (args.keep_states_superposed) settings.keepStatesSuperposed = true;
  if (args.membrane && typeof args.membrane === 'object') settings.membrane = args.membrane;
  if (args.hold) settings.hold = args.hold;
  if (args.folder) settings.folder = String(args.folder);
  if (args.fold_with) settings.foldWith = String(args.fold_with);
  // Which model chooses the sequence. Passed through as asked and judged by the
  // server -- `sequencer_check` in design.py -- which also refuses LigandMPNN's
  // own settings on a job that names ProteinMPNN. Spelled as the Python agent
  // spells them, because a key spelled differently on one side is a setting that
  // silently does nothing on that side.
  if (args.sequencer) settings.sequencer = String(args.sequencer).trim().toLowerCase();
  if (args.noise !== undefined && args.noise !== null && args.noise !== '') {
    const noise = Number(args.noise);
    if (!Number.isFinite(noise)) {
      throw new ToolError(`\`noise\` is a number of angstroms, not ${JSON.stringify(args.noise)}`);
    }
    settings.noise = noise;
  }
  if (args.side_chain_context) settings.sideChains = true;
  // DynamicMPNN's own, spelled as the Python agent spells it.
  if (args.checkpoint) settings.checkpoint = String(args.checkpoint).trim().toLowerCase();
  // Everything about a DynamicMPNN job that the arguments alone settle, refused
  // before the job costs a queue slot. The same four the Python agent raises, in
  // the same order, with the same sentences.
  if (settings.sequencer === 'dynamicmpnn') {
    if (args.hold) throw new ToolError(NO_DYNAMICMPNN_HOLD);
    const given = Array.isArray(args.states) ? args.states : [];
    if (given.length < DYNAMICMPNN_MIN_STATES) throw new ToolError(NO_DYNAMICMPNN_ONE_STATE);
    if (given.length > DYNAMICMPNN_MAX_STATES) {
      throw new ToolError(TOO_MANY_DYNAMICMPNN_STATES.replace('{n}', String(given.length)));
    }
  }
  // Stage three as part of stage two. Naming a site asks for it to be scored;
  // the flag is for "score it, and work out where from the hotspots". The
  // resolving and the refusing happen server-side in `fold_scoring`, so these
  // are only translated here -- which is the whole reason the two backends
  // cannot disagree about what a site is.
  if (args.score_site || args.score_residue || args.score_ligand) {
    settings.scoreSite = true;
    if (args.score_residue) settings.siteResidue = String(args.score_residue).trim();
    if (args.score_ligand) settings.siteLigand = args.score_ligand;
    if (args.score_samples !== undefined && args.score_samples !== null) {
      settings.siteSamples = Number(args.score_samples);
    }
  }

  // Several conformations, one sequence: the motor case.
  const states = args.states;
  if (Array.isArray(states) && states.length) {
    if (settings.scoreSite) throw new ToolError(NO_SCORE_WITH_STATES);
    const prepared = [];
    for (const entry of states) {
      if (!entry || typeof entry !== 'object' || !String(entry.file || '').trim()) {
        throw new ToolError('every state needs a `file`');
      }
      const source = name(entry.file);
      await refusePlaceholderInput(context, source);
      prepared.push({
        name: source,
        pdb: await readText(context, source),
        chains: chainList(entry.chains),
        weight: weightOf(entry.weight, `the weight on state \`${source}\``),
      });
    }
    // Refused before queueing, not after: whether the named sequencer can
    // weight a state depends on nothing but the arguments, and a job that
    // cannot honour its own point should not cost a queue slot.
    if (prepared.some((s) => s.weight !== 1) && settings.sequencer === 'ligandmpnn') {
      throw new ToolError(NO_LIGANDMPNN_WEIGHTS);
    }
    if (settings.sequencer === 'dynamicmpnn') {
      if (prepared.some((s) => s.weight !== 1)) throw new ToolError(NO_DYNAMICMPNN_WEIGHTS);
      // One chain per conformation: its config gives each state a single
      // `chain_id`. An empty `chains` means every protein chain of that file,
      // which the server resolves -- so the count it would resolve to is not
      // known here and the server refuses that case instead.
      if (prepared.some((s) => (s.chains || []).length > 1)) {
        throw new ToolError(NO_DYNAMICMPNN_MANY_CHAINS);
      }
    }
    refuseRigidStates(prepared);
    const queued = await context.api.fold({ states: prepared, settings });
    return {
      job: queued.id, status: queued.status, stage: 'fold',
      from: { states: prepared.map((s) => s.name) },
      designing: queued.designing || [],
      tied_across_states: queued.tiedGroups || [],
      ...weightsNote(queued, prepared),
      runner: 'cloud',
      ...sequencerNote(settings, queued),
    };
  }

  // A workspace file: the only way an assembly you built gets a sequence.
  const asked = String(args.file || '').trim();
  if (asked && (args.job === undefined || args.job === null)) {
    const source = name(asked);
    await refusePlaceholderInput(context, source);
    const queued = await context.api.fold({
      pdb: await readText(context, source),
      name: source,
      chains: chainList(args.chains),
      settings,
    });
    const out = {
      job: queued.id, status: queued.status, stage: 'fold',
      from: { file: source },
      designing: queued.designing || [],
      tied: queued.tiedChains || [],
      tied_groups: queued.tiedGroups || [],
      ...weightsNote(queued, null),
      runner: 'cloud',
      ...sequencerNote(settings),
      ...heldNote(queued),
      ...(queued.scoring ? { scoring: scoringNote(queued.scoring) } : {}),
    };
    const note = await placeholderNote(context, source);
    if (note) { out.placeholder_input = true; out.warning = note; }
    return out;
  }

  if (args.job === undefined || args.job === null) {
    throw new ToolError('say what to fold: a workspace `file`, `states`, or a `job` and `design`');
  }
  const index = Number(args.design || 0);
  const queued = await context.api.foldJob(String(args.job), index, settings);
  return {
    job: queued.id, status: queued.status, stage: 'fold',
    from: { job: args.job, design: index },
    tied: queued.tiedChains || [],
    tied_groups: queued.tiedGroups || [],
    ...weightsNote(queued, null),
    runner: 'cloud',
    ...sequencerNote(settings),
    ...heldNote(queued),
    ...(queued.scoring ? { scoring: scoringNote(queued.scoring) } : {}),
  };
});

/**
 * Which model is choosing the sequence, said back in the reply that queued the
 * job. The mirror of `_sequencer_note` in agent_tools.py, less the half about a
 * runner that does not fold: the only runner out here is the deployment's own
 * GPU, which does both.
 */
function sequencerNote(settings, queued) {
  const out = { sequencer: settings.sequencer || 'auto' };
  if (settings.noise !== undefined) out.noise = settings.noise;
  if (settings.checkpoint !== undefined) out.checkpoint = settings.checkpoint;
  if (out.sequencer === 'dynamicmpnn') {
    out.states_sequenced = ((queued || {}).stateChains || []).length;
    out.no_score = NO_DYNAMICMPNN_SCORE;
  }
  return out;
}

/**
 * Said where a LigandMPNN design is handed over, because the numbers on it are
 * easy to read as more than they are. The same sentence as LIGANDMPNN_READING in
 * agent_tools.py, and a check holds the two to each other.
 */
const LIGANDMPNN_READING = 'the sequence was chosen by LigandMPNN with the ligands, ions and '
  + 'nucleic acid in the file in view. `mpnn_confidence` and `ligand_confidence` (0 to 1, the '
  + "second over the residues at the ligand) are the model's own confidence in the sequence it "
  + 'chose: not a fold check, not an affinity, and not comparable with ProteinMPNN\'s '
  + '`mpnn_score`. `ligand_bound_residues` were bonded to a ligand and kept as they were.';

/**
 * The same, for a design with no numbers on it at all. The same sentence as
 * DYNAMICMPNN_READING in agent_tools.py.
 */
const DYNAMICMPNN_READING = 'the sequence was chosen by DynamicMPNN from the conformations in `state_chains`, which it '
  + 'was shown as separate structures rather than as tied chains of one file. There is no score '
  + 'on it: no `mpnn_score`, no confidence, and the designs are in the order they were sampled '
  + 'and not best first, because its sampler writes sequences and lengths and nothing else. Any '
  + 'number beside this design came from another model -- `preference` is ProteinMPNN\'s, scored '
  + "against each state with the design's own shuffled sequence as the control -- so name the "
  + 'model and the control whenever you quote one. `reproducible` is false: there is no seed '
  + 'argument, so running this job again gives different sequences.';

/**
 * What a fold job will score, for the reply that queued it.
 *
 * The site may have been inferred from the hotspots rather than named, and the
 * sample count may have been lowered to hold the total down -- so both are
 * read back off the server's answer rather than echoed from the request. A
 * number that arrives a minute later about a residue nobody typed is a number
 * nobody can check.
 */
function scoringNote(scoring) {
  const site = scoring.site || {};
  const named = site.targetRes || (site.predictLigand || []).join(', ') || '';
  return {
    site: named,
    protocol: scoring.mode || '',
    samples_per_design: scoring.samples || 20,
    named: Boolean(site.targetRes || (site.predictLigand || []).length),
    reports: 'site_prmsd on each design, beside its fold numbers',
  };
}

/* ------------------------------------------------------ stage three: the site

   Scoring a site with PLACER. The mirror of `score_site` in agent_tools.py,
   and the same two shapes: a workspace file, or a job and a design.          */

body('score_site', async (context, args) => {
  const ligands = names(args.ligand);
  const residue = String(args.residue || '').trim();
  // Inferred from what was named rather than asked for twice, exactly as the
  // Python does it -- the two have to agree about which protocol a call means
  // or the same arguments would run different jobs on the two backends.
  const mode = String(args.mode || '').trim().toLowerCase()
    || (ligands.length && !residue ? 'ligand' : 'pocket');

  const site = {};
  if (residue) site.targetRes = residue;
  if (ligands.length) site.predictLigand = ligands;
  if (names(args.fixed_ligand).length) site.fixedLigand = names(args.fixed_ligand);
  if (args.exclude_solvent) site.excludeSolvent = true;
  if (args.mutate && typeof args.mutate === 'object' && Object.keys(args.mutate).length) {
    site.mutate = Object.fromEntries(
      Object.entries(args.mutate).map(([where, what]) => [String(where), String(what)]));
  }
  // Upstream needs telling that more than one ligand is deliberate, or it
  // predicts one and holds the rest.
  if (ligands.length > 1) site.predictMulti = true;

  const settings = { mode };
  for (const key of ['samples', 'keep']) {
    if (args[key] !== undefined && args[key] !== null) settings[key] = Number(args[key]);
  }
  if (args.rerank) settings.rerank = String(args.rerank);

  const reply = (queued, from) => ({
    job: queued.id,
    status: queued.status,
    stage: 'placer',
    protocol: mode,
    from,
    site: queued.site || site,
    samples: queued.samples ?? settings.samples ?? 50,
    runner: 'cloud',
    // The rule for reading the answer travels with the answer. A model that
    // has to remember a threshold from a tool description it read forty turns
    // ago is a model that will invent one.
    thresholds: { good_prmsd: 2.0, fair_prmsd: 4.0, good_plddt: 0.8 },
    how_to_read: 'prmsd is a predicted deviation in angstroms: under 2.0 is '
      + 'trustworthy, up to 4.0 is acceptable with plddt above 0.8, and above that '
      + 'the model is saying it does not know. `confident` is the share of the '
      + 'ensemble under 2.0.',
  });

  const asked = String(args.file || '').trim();
  if (asked && (args.job === undefined || args.job === null)) {
    const source = name(asked);
    await refusePlaceholderInput(context, source);
    const queued = await context.api.placer({
      pdb: await readText(context, source),
      name: source,
      site,
      settings,
    });
    return reply(queued, { file: source });
  }

  if (args.job === undefined || args.job === null) {
    throw new ToolError('say what to score: a workspace `file`, or a `job` and `design`');
  }
  const index = Number(args.design || 0);
  const queued = await context.api.placerJob(String(args.job), index, { ...settings, site });
  return reply(queued, { job: args.job, design: index });
});

/* ------------------------------------------------------ predicting a complex

   Boltz-1. The mirror of `predict_structure` in agent_tools.py: a job and a
   design, a workspace file, or chains that were typed. The spec is built and
   refused on the server, so this only translates the names.                   */

async function predictSettings(context, args) {
  const given = (value) => value !== undefined && value !== null && value !== ''
    && !(Array.isArray(value) && !value.length);
  const settings = {};
  for (const key of ['chains', 'binder', 'cyclic', 'samples', 'recycles', 'steps', 'seed',
                     'smiles']) {
    if (given(args[key])) settings[key] = args[key];
  }
  if (args.potentials) settings.potentials = true;
  if (args.ligands === false) settings.ligands = false;
  if (args.with_target === false) settings.withTarget = false;
  if (given(args.entities)) settings.add = args.entities;
  if (given(args.pocket)) {
    settings.pocket = { contacts: args.pocket,
                        ...(args.pocket_chain ? { binder: String(args.pocket_chain) } : {}) };
  }
  if (args.msa && typeof args.msa === 'object') {
    settings.msa = {};
    for (const [chain, file] of Object.entries(args.msa)) {
      settings.msa[chain] = await readText(context, name(file));
    }
  }
  // Boltz-2's two, read here as the alignments above are: the tool takes a
  // workspace file and the job carries the coordinates, so it is self-contained
  // by the time it is queued. The server refuses them against Boltz-1 by name --
  // see boltz2_problems in colab_worker.py -- and nothing is inferred here.
  if (given(args.predictor)) settings.predictor = String(args.predictor).trim().toLowerCase();
  if (Array.isArray(args.templates) && args.templates.length) {
    settings.templates = [];
    for (const [index, entry] of args.templates.entries()) {
      if (!entry || typeof entry !== 'object') {
        throw new ToolError('every template is an object: {"file": "open.pdb", "chains": "A"}');
      }
      const source = String(entry.file || entry.name || '').trim();
      if (!source) {
        throw new ToolError(`template ${index + 1} needs a workspace \`file\` to aim at`);
      }
      const from = name(source);
      await refusePlaceholderInput(context, from);
      const body = { pdb: await readText(context, from), name: from };
      if (given(entry.chains)) body.chains = entry.chains;
      if (given(entry.template_chains)) body.templateChains = entry.template_chains;
      if (entry.force) {
        body.force = true;
        body.threshold = entry.threshold;
      }
      settings.templates.push(body);
    }
  }
  if (given(args.affinity_binder)) settings.affinity = String(args.affinity_binder).trim();
  return settings;
}

body('predict_structure', async (context, args) => {
  // A wild type and its mutant: two jobs made the same way (below). Anything else is the
  // call it always was.
  if (isGiven(args.mutate)) return predictPair(context, args);
  const settings = await predictSettings(context, args);

  const reply = (queued, from) => ({
    job: queued.id,
    status: queued.status,
    stage: 'predict',
    from,
    model: settings.predictor === 'boltz2' ? 'Boltz-2' : 'Boltz-1',
    runner: 'cloud',
    chains: queued.chains || [],
    binder: queued.binder || [],
    notes: queued.notes || [],
    samples: queued.total ?? settings.samples ?? 1,
    thresholds: { good_iptm: 0.8, fair_iptm: 0.6, good_ipae: 10, target_rmsd: 4 },
    how_to_read: 'read `reading` on each design first. target_rmsd over 4 means no evidence '
      + 'either way; ipTM 0.8 and over is confident, under 0.6 is not, between is neither; '
      + 'none of it is an affinity.',
    ...((queued.chains || []).some((c) => c.type === 'protein' && !c.msa)
      ? { no_alignment: 'a protein here was predicted from its sequence alone. That is right '
          + 'for a designed protein and much weaker for a natural one.' }
      : {}),
    // The same sentences agent_tools.py puts on the reply, because a number is
    // read with them or misread without them.
    ...(settings.templates
      ? { templates: settings.templates.map((t) => ({ name: t.name,
                                                      chains: t.chains || 'all protein',
                                                      force: Boolean(t.force) })),
          how_to_read_templates: 'the prediction was TOLD to aim at these, so landing on one '
            + 'is partly the template coming back. What is evidence is the comparison: the '
            + 'same sequence templated on the other state, and a decoy sequence templated the '
            + 'same way. `switch_evidence` takes `templated_on` on each prediction and still '
            + 'scores the worse state.' }
      : {}),
    ...(settings.affinity
      ? { affinity_binder: settings.affinity,
          how_to_read_affinity: 'log10 IC50 in uM, lower is tighter, from a second checkpoint '
            + '(boltz2_aff.ckpt). One small molecule against one protein: NOT an interface '
            + 'affinity, not comparable with anything else here, and no experiment behind it.' }
      : {}),
    ...(settings.predictor === 'boltz2'
      ? { unverified: 'Boltz-2 has not run on hardware in this deployment. Report a first '
          + 'result as a first result.' }
      : {}),
  });

  if (args.job !== undefined && args.job !== null) {
    const index = Number(args.design || 0);
    return reply(await context.api.predictJob(String(args.job), index, settings),
                 { job: args.job, design: index });
  }
  const asked = String(args.file || '').trim();
  if (asked) {
    const source = name(asked);
    await refusePlaceholderInput(context, source);
    return reply(await context.api.predict({
      pdb: await readText(context, source), name: source, settings,
    }), { file: source });
  }
  if (!settings.add) {
    throw new ToolError('say what to predict: a `job` and `design`, a workspace `file`, '
      + 'or `entities`');
  }
  const { add, ...rest } = settings;
  return reply(await context.api.predict({ entities: add, name: 'typed', settings: rest }),
               { typed: true });
});

/* ------------------------------------------- a mutant and its wild type, as a pair

   `predict_structure` with `mutate` is two jobs made the same way, so that the only difference
   between them is the substitution: the same file, chains, samples, recycles and a shared
   non-zero `seed` (seed 0 draws one per job, and a pair that each drew its own is not a
   comparison). Mirrors `_plan_pair` and `_predict_pair` in agent_tools.py.        */

/**
 * How many GPU jobs one call to this tool submits, which is what the campaign's budget counts.
 * One, except a wild type and its mutant: two jobs, approved by one click and counted as two.
 */
export function gpuJobsIn(toolName, args) {
  if (toolName === 'predict_structure' && args && isGiven(args.mutate)) {
    return (args.baseline_job !== undefined && args.baseline_job !== null)
      || args.baseline === false ? 1 : 2;
  }
  return 1;
}

function pairApproval(args) {
  const what = askWords(args.mutate);
  let how;
  if (args.baseline_job !== undefined && args.baseline_job !== null) {
    how = `1 job, the mutant, made with the settings of job ${args.baseline_job}, `
      + 'whose finished prediction is reused as the wild type';
  } else if (args.baseline === false) {
    how = '1 job, the mutant alone: no wild type is sent';
  } else {
    how = `2 jobs of ${plural(Number(args.samples || MUTANT_SAMPLES), 'structure')} each, `
      + 'with the same seed';
  }
  return `This predicts the wild type and mutant (${what}) with Boltz-1 on the hosted GPU: `
    + `${how}, billed per second of GPU time.`;
}

/** What a finished prediction says about how it was made: the job's own answer, as in Python. */
function predictionFacts(state) {
  const designs = state.designs || [];
  const source = state.source && typeof state.source === 'object' ? state.source : {};
  const command = String(state.command || '');
  const flag = (pattern) => {
    const found = pattern.exec(command);
    return found ? parseInt(found[1], 10) : null;
  };
  const metricSeed = designs.length ? (designs[0].metrics || {}).seed : undefined;
  return {
    model: state.model || null,
    samples: designs.length,
    seed: metricSeed !== undefined && metricSeed !== null ? Math.trunc(Number(metricSeed))
      : flag(/--seed\s+(\d+)/),
    recycles: flag(/--recycling_steps\s+(\d+)/),
    steps: flag(/--sampling_steps\s+(\d+)/),
    potentials: command ? command.includes('--use_potentials') : null,
    file: source.file || null,
  };
}

function mutationsOf(state) {
  const found = state.source && typeof state.source === 'object' ? state.source.mutations : null;
  return Array.isArray(found) ? found.filter((m) => m && typeof m === 'object') : [];
}

function mutationsWords(found) {
  return found.map((m) => `${m.chain ?? '?'}-${m.number ?? '?'}${m.insertion || ''} `
    + `${m.from ?? '?'}->${m.to ?? '?'}`).join(', ');
}

/** The design indexes of a prediction, best first, the way the Mutate panel loads them. */
function ranked(state) {
  const designs = state.designs || [];
  const rank = (index) => {
    const value = (designs[index].metrics || {}).rank;
    return typeof value === 'number' && Number.isFinite(value) ? value : index + 1;
  };
  return designs.map((_, index) => index)
    .sort((a, b) => (rank(a) - rank(b)) || (a - b));
}

/** Refuse a prediction that is not there to read, saying which one it is. */
function requireFinished(state, job, role) {
  const status = String(state.status || '');
  if (status === 'queued' || status === 'running') {
    throw new ToolError(`the ${role} job ${job} is ${status}: \`wait_for\` it, then ask again`);
  }
  if (status !== 'done') {
    const why = String(state.error || '').trim();
    throw new ToolError(`the ${role} job ${job} ${status || 'has no status'}`
      + `${why ? `: ${why.slice(0, 300)}` : ''}. There is nothing to compare; send it again `
      + 'with `predict_structure`.');
  }
  if (state.kind !== 'predict') {
    throw new ToolError(`the ${role} job ${job} is not a prediction (it is a `
      + `${state.kind || 'job of an unknown kind'}): \`compare_mutant\` reads the jobs `
      + '`predict_structure` made');
  }
  if (!(state.designs || []).length) {
    throw new ToolError(`the ${role} job ${job} finished with no structures to read`);
  }
  if (state.designs.some((d) => (d.metrics || {}).placeholder)) {
    throw new ToolError(`the ${role} job ${job} holds placeholder structures from the stand-in `
      + 'runner (no model ran), so there is nothing to compare');
  }
}

/** [what differs, what could not be checked], between two finished predictions' facts. */
function likeForLike(base, mutant) {
  const differ = [];
  const unchecked = [];
  for (const [key, label] of [['model', 'model'], ['samples', 'samples'], ['seed', 'seed'],
    ['recycles', 'recycles'], ['steps', 'steps'], ['potentials', 'potentials'],
    ['file', 'the structure it was made from']]) {
    const a = base[key];
    const b = mutant[key];
    if (a === null || a === undefined || b === null || b === undefined) unchecked.push(label);
    else if (a !== b) differ.push(`${label} (${a} for the wild type, ${b} for the mutant)`);
  }
  return [differ, unchecked];
}

function proteinChainsOf(text) {
  try {
    return proteinChainIds(parseStructure(text, 'prediction.pdb')).sort();
  } catch {
    return [];
  }
}

function proteinChainsOfFile(structure, asked) {
  const wanted = chainList(asked);
  return proteinChainIds(structure).filter((c) => wanted === null || wanted.includes(c)).sort();
}

const sameList = (a, b) => a.length === b.length && a.every((value, i) => value === b[i]);

/**
 * The settings a mutant must be made with to be compared with this finished wild type. Refused
 * by name when the wild type is not finished, is itself mutated, was made from another file or
 * other chains, or was made with a setting this call asks to change. What is left out is taken
 * from it, so a second mutant needs only `baseline_job`.
 */
function checkBaselineJob(state, job, args, fileName, structure, firstText) {
  requireFinished(state, job, 'wild-type (`baseline_job`)');
  if (mutationsOf(state).length) {
    throw new ToolError(`\`baseline_job\` ${job} itself carries mutations `
      + `(${mutationsWords(mutationsOf(state))}): a wild type is the unmutated sequence. `
      + 'Give a prediction made without `mutate`.');
  }
  const facts = predictionFacts(state);
  if (facts.file !== null && facts.file !== fileName) {
    throw new ToolError(`\`baseline_job\` ${job} was predicted from \`${facts.file}\` and this call `
      + `mutates \`${fileName}\`: not like for like. Give the job made from \`${fileName}\`, `
      + 'or leave `baseline_job` out to send a new wild type.');
  }
  const had = proteinChainsOf(firstText);
  const asks = proteinChainsOfFile(structure, args.chains);
  if (!sameList(had, asks)) {
    throw new ToolError(`\`baseline_job\` ${job} has protein chains ${had.join(', ') || 'none'} `
      + `and this call asks for ${asks.join(', ')}: not like for like. Give the same \`chains\`, `
      + 'or leave `baseline_job` out.');
  }
  for (const [key, why] of [['seed', 'the seed it was made with'], ['recycles', 'its recycles'],
    ['steps', 'its steps'], ['potentials', 'whether it used potentials']]) {
    if (facts[key] === null || facts[key] === undefined) {
      throw new ToolError(`\`baseline_job\` ${job} does not record ${why}, so a mutant cannot be `
        + 'promised the same settings. Leave `baseline_job` out to send a new wild type with '
        + 'the mutant.');
    }
  }
  for (const key of ['samples', 'seed', 'recycles', 'steps']) {
    const theirs = args[key];
    if (theirs === undefined || theirs === null || theirs === ''
        || (key === 'seed' && !Math.trunc(Number(theirs || 0)))) continue;
    if (Math.trunc(Number(theirs)) !== facts[key]) {
      throw new ToolError(`\`baseline_job\` ${job} was made with ${key} ${facts[key]} and this call `
        + `asks for ${Math.trunc(Number(theirs))}: not like for like. Leave \`${key}\` out to use `
        + `${facts[key]}, or leave \`baseline_job\` out to send a new wild type.`);
    }
  }
  if (args.potentials && !facts.potentials) {
    throw new ToolError(`\`baseline_job\` ${job} was made without potentials and this call asks `
      + 'for them: not like for like. Leave `potentials` out, or leave `baseline_job` out to '
      + 'send a new wild type.');
  }
  return facts;
}

async function planPair(context, args) {
  if ((args.job !== undefined && args.job !== null) || !String(args.file || '').trim()) {
    throw new ToolError(MUTATE_NEEDS_FILE);
  }
  const fileName = name(args.file);
  await refusePlaceholderInput(context, fileName);
  const M = await mutateLib();
  const structure = await mutableStructure(context, fileName);
  let changes;
  try {
    changes = M.parseMutations(args.mutate, structure);
  } catch (error) {
    throw mutateRefusal(error);
  }
  const wanted = {};
  for (const c of changes) wanted[`${c.chain}-${c.number}${c.insertion}`] = c.to;
  const words = changes.map((c) => `${c.label} ${c.from}->${c.to}`);
  const reuse = args.baseline_job;
  const reusing = reuse !== undefined && reuse !== null;
  const sendBaseline = !reusing && args.baseline !== false;
  const seed = Math.trunc(Number(args.seed || 0));
  if (!reusing && !sendBaseline && !seed) {
    throw new ToolError('`baseline: false` sends the mutant alone, and a mutant alone is compared '
      + 'with a wild type made with the same `seed`: give that seed, or give `baseline_job`.');
  }
  const plan = {
    name: fileName, text: await readText(context, fileName), wanted, words, changes,
    sendBaseline, reuse: null, jobs: sendBaseline ? 2 : 1, group: '',
    samples: Math.trunc(Number(args.samples || MUTANT_SAMPLES)),
    seed: seed || 1 + Math.floor(Math.random() * 2147483646),
    recycles: args.recycles ?? null, steps: args.steps ?? null,
    potentials: Boolean(args.potentials),
  };
  if (reusing) {
    const state = await context.api.job(String(reuse));
    const order = ranked(state);
    const first = order.length ? await context.api.designText(String(reuse), order[0]) : '';
    const facts = checkBaselineJob(state, String(reuse), args, fileName, structure, first);
    Object.assign(plan, {
      reuse: { job: String(reuse), status: state.status || null },
      samples: facts.samples, seed: facts.seed, recycles: facts.recycles, steps: facts.steps,
      potentials: facts.potentials,
      group: String((state.source && state.source.group) || ''),
    });
  }
  plan.group = plan.group || `mut-${Math.floor(Math.random() * 0x100000000).toString(16).padStart(8, '0')}`;
  return plan;
}

/** A wild type and its mutant are two GPU jobs: refuse before asking when only one is left. */
function refuseOverBudget(context, jobs) {
  const state = (context.campaign && context.campaign.state) || {};
  const limit = Math.trunc(Number((state.budget || {}).gpu_jobs || 0));
  if (limit && jobs > 1) {
    const left = Math.max(0, limit - Math.trunc(Number((state.spent || {}).gpu_jobs || 0)));
    if (jobs > left) {
      throw new ToolError(`this campaign has ${plural(left, 'GPU job')} left in its budget and a `
        + `wild type and mutant pair takes ${jobs}. Raise the budget, or give \`baseline_job\` (a `
        + 'finished wild-type prediction made the same way) so that only the mutant is sent.');
    }
  }
}

/**
 * The refusals of a mutant prediction that are certain and free, above the approval gate: nobody
 * is asked to approve a pair whose mutant would be refused. Nothing here for a call with no
 * `mutate`, `baseline` or `baseline_job`.
 */
async function refuseMutateBeforeAsking(context, toolName, args) {
  if (toolName !== 'predict_structure') return;
  if (!isGiven(args.mutate)) {
    if ((args.baseline !== undefined && args.baseline !== null)
        || (args.baseline_job !== undefined && args.baseline_job !== null)) {
      throw new ToolError(MUTATE_STRAY);
    }
    return;
  }
  refuseOverBudget(context, (await planPair(context, args)).jobs);
}

async function predictPair(context, args) {
  const plan = await planPair(context, args);
  const asked = { ...args, samples: plan.samples, seed: plan.seed };
  for (const key of ['recycles', 'steps']) {
    if (plan[key] !== null) asked[key] = plan[key];
  }
  if (plan.potentials) asked.potentials = true;
  const settings = await predictSettings(context, asked);
  settings.group = plan.group;
  const send = (extra) => context.api.predict({
    pdb: plan.text, name: plan.name, settings: { ...settings, ...extra },
  });
  // The mutant first: it is the one a server can refuse for what is in it, and a refused
  // mutant must not leave a wild type spending GPU time on its own.
  let mutant;
  try {
    mutant = await send({ mutate: plan.wanted });
  } catch (error) {
    throw new ToolError(`the mutant was not sent: ${String(error.message).replace(/[. ]+$/, '')}.`);
  }
  const mutations = mutant.source && typeof mutant.source === 'object' ? mutant.source.mutations : null;
  if (!Array.isArray(mutations) || !mutations.length) {
    try { await context.api.cancel(String(mutant.id)); } catch { /* said below */ }
    throw new ToolError(MUTATION_NOT_APPLIED);
  }
  let baseline = null;
  if (plan.sendBaseline) {
    try {
      baseline = await send({});
    } catch (error) {
      let cancelled = ' The mutant that was queued has been cancelled, so it does not run alone.';
      try { await context.api.cancel(String(mutant.id)); } catch { cancelled = ''; }
      throw new ToolError(`the wild type was not sent: ${String(error.message).replace(/[. ]+$/, '')}.${cancelled}`);
    }
  }
  const base = baseline ? baseline.id : (plan.reuse ? plan.reuse.job : null);
  const chains = mutant.chains || [];
  const out = {
    stage: 'predict', from: { file: plan.name }, model: 'Boltz-1', runner: 'cloud',
    mutated: plan.words, group: plan.group, seed: plan.seed,
    samples: mutant.total ?? plan.samples,
    mutant: { job: mutant.id, status: mutant.status },
    baseline: base !== null
      ? { job: base, reused: plan.reuse !== null,
        status: plan.reuse ? plan.reuse.status : baseline.status }
      : null,
    jobs: base !== null ? [base, mutant.id] : [mutant.id],
    chains: chains.map((c) => ({ id: c.id, type: c.type, from: c.from || '', length: c.length || 0,
      alignment: Boolean(c.msa ?? c.alignment) })),
    notes: mutant.notes || [],
    thresholds: { good_iptm: 0.8, fair_iptm: 0.6, good_ipae: 10, target_rmsd: 4 },
    how_to_read: 'this is a pair made the same way (same seed, chains, samples and recycles), so '
      + 'that the only difference between them is the substitution. `wait_for` each job, '
      + 'then `compare_mutant` with `baseline` and `mutant` set to these ids: it reads the '
      + 'shift against how far two wild-type samples differ. A predicted shift is not a '
      + 'stability change, an affinity or an effect on function; Boltz-1 moves little for '
      + 'one substitution, so no shift is expected and is not evidence of no effect.',
    next: base !== null
      ? 'another substitution at these settings: `predict_structure` with `mutate` and '
        + `\`baseline_job\` ${base} -- one job, not two`
      : 'the wild type is not sent: a mutant alone has nothing to be compared with '
        + 'until a wild type with this seed is.',
  };
  if (chains.some((c) => c.type === 'protein' && !c.msa)) {
    out.no_alignment = 'a protein here was predicted from its sequence alone. That is right '
      + 'for a designed protein and much weaker for a natural one.';
  }
  return out;
}

/* ----------------------------------------------------- reading a mutant against its wild type */

function movedRows(rows) {
  return rows.slice(0, SHIFT_MOVED_SHOWN).map((row) => Object.fromEntries(
    ['label', 'name', 'ca', 'sidechain', 'floor', 'site_distance'].map((key) => [key, row[key] ?? null])));
}

/** The comparison, cut to what a model can read: no per-residue table, no paint values. */
function shiftReply(S, result) {
  const { summary, moved, noise, core } = result;
  const th = result.thresholds;
  return {
    verdict: result.verdict,
    mutated: summary.sites,
    samples: { baseline: summary.baseline_samples, mutant: summary.mutant_samples },
    basis: summary.basis,
    core: { residues: core.core_residues, rmsd: core.core_rmsd, candidates: core.candidates,
      fraction: core.fraction },
    noise: noise ? {
      wild_type_samples: noise.samples, spread_median: noise.spread_median,
      spread_max: noise.spread_max, floor_median: summary.floor_median,
      floor_max: summary.floor_max,
    } : null,
    largest: summary.max_ca_shift,
    moved: {
      local: movedRows(moved.local), local_total: moved.local.length,
      distal: movedRows(moved.distal), distal_total: moved.distal.length,
      shown_each: SHIFT_MOVED_SHOWN, note: moved.note,
    },
    paired: { residues: result.pairing.paired, fraction: result.pairing.fraction },
    thresholds: Object.fromEntries(['shell', 'core_cutoff_floor', 'core_cutoff_k', 'min_core',
      'noise_k', 'noise_min', 'uncalibrated_shift', 'uncalibrated_sidechain_shift']
      .map((key) => [key, th[key]])),
    warnings: result.warnings,
    limits: S.LIMITS,
    how_to_read: COMPARE_READING,
  };
}

body('compare_mutant', async (context, args) => {
  if (args.baseline === undefined || args.baseline === null
      || args.mutant === undefined || args.mutant === null) {
    throw new ToolError('say which two jobs: `baseline` (the wild type) and `mutant`, both '
      + 'finished predictions');
  }
  const S = await shiftLib();
  const baseId = String(args.baseline);
  const mutantId = String(args.mutant);
  if (baseId === mutantId) {
    throw new ToolError(`\`baseline\` and \`mutant\` are both job ${baseId}: a prediction cannot `
      + 'be compared with itself');
  }
  const base = await context.api.job(baseId);
  const mutant = await context.api.job(mutantId);
  requireFinished(base, baseId, 'wild-type');
  requireFinished(mutant, mutantId, 'mutant');
  const sites = mutationsOf(mutant);
  if (!sites.length) {
    throw new ToolError(`the mutant job ${mutantId} ${COMPARE_NO_MUTATIONS}`);
  }
  if (mutationsOf(base).length) {
    throw new ToolError(`the wild-type job ${baseId} itself carries mutations `
      + `(${mutationsWords(mutationsOf(base))}): a wild type is the unmutated sequence. `
      + 'Give a prediction made without `mutate`.');
  }
  const [differ, unchecked] = likeForLike(predictionFacts(base), predictionFacts(mutant));
  if (differ.length) {
    throw new ToolError(`not like for like: the wild type (job ${baseId}) and the mutant `
      + `(job ${mutantId}) differ in ${differ.join('; ')}. A shift between predictions made `
      + 'differently is that difference and not the substitution. Send the pair again with '
      + '`predict_structure` and `mutate`, which gives both the same settings.');
  }
  const texts = async (id, state) => {
    const out = [];
    for (const index of ranked(state)) out.push(await context.api.designText(id, index));
    return out;
  };
  const wild = await texts(baseId, base);
  const changed = await texts(mutantId, mutant);
  const chains = [proteinChainsOf(wild[0]), proteinChainsOf(changed[0])];
  if (!sameList(chains[0], chains[1])) {
    throw new ToolError(`not like for like: the wild type (job ${baseId}) has protein chains `
      + `${chains[0].join(', ') || 'none'} and the mutant (job ${mutantId}) `
      + `${chains[1].join(', ') || 'none'}. Send the pair again with \`predict_structure\` and `
      + '`mutate`.');
  }
  let result;
  try {
    result = S.compareMutant({
      baseline: wild.map((text, k) => parseStructure(text, `wild-type-${k + 1}.pdb`)),
      mutant: changed.map((text, k) => parseStructure(text, `mutant-${k + 1}.pdb`)),
      mutated: sites.map((m) => ({ chain: m.chain, number: m.number, insertion: m.insertion || '' })),
    });
  } catch (error) {
    if (error instanceof S.ShiftError) throw new ToolError(`not compared: ${error.message}`);
    throw error;
  }
  const out = shiftReply(S, result);
  out.jobs = { baseline: { job: baseId, samples: wild.length },
    mutant: { job: mutantId, samples: changed.length } };
  out.unchecked = unchecked;
  if (unchecked.length) {
    out.unchecked_note = `the jobs do not record ${unchecked.join(', ')}, so these were not `
      + 'compared: say so rather than calling the pair identical in them.';
  }
  return out;
});

/* ------------------------------------------------------------------ docking

   RPXDock. The mirror of `dock_structures` in agent_tools.py. The spec is built
   and refused on the server -- including which ring each component is -- so this
   only translates the names, through the same table the Python has.           */

const DOCK_SETTINGS = {
  num_docks: 'keep', table: 'table', beam: 'beam', apart: 'redundancy', clash: 'clash',
  radius: 'radius', slide: 'axial', flat: 'flat', lie_flat: 'flatness',
  max_height: 'maxDeltaH', max_trim: 'maxTrim', trim_ends: 'trimEnds',
  termini_within: 'terminiDistance', score_ss: 'scoreSs', several: 'summary',
  function: 'function', leave_out: 'ignoredAas', keep_clashes: 'keepClashes',
  contact_weight: 'weightContacts', pair_weight: 'weightRpx',
};

function dockComponents(args) {
  const rows = args.components;
  if (!Array.isArray(rows) || !rows.length) {
    throw new ToolError('`components` is a list of one, two or three parts, each a workspace '
      + '`file` or a `job` and `design`');
  }
  if (rows.some((row) => !row || typeof row !== 'object' || Array.isArray(row))) {
    throw new ToolError('every component is an object: {"file": "ring.pdb"} or '
      + '{"job": 8, "design": 0}');
  }
  return rows;
}

body('dock_guide', async (context, args) => {
  if (!DOCK_GUIDE.size) {
    throw new ToolError('the docking manual is not on this deployment (rpxdock-guide.md is '
      + 'missing from the page). `dock_structures` with `dry_run` still checks a request');
  }
  const topic = String(args.topic || 'overview').trim().toLowerCase();
  if (!DOCK_GUIDE.has(topic)) {
    throw new ToolError(`no section called ${JSON.stringify(topic)}. There are: `
      + [...DOCK_GUIDE.keys()].join(', '));
  }
  return {
    topic,
    text: DOCK_GUIDE.get(topic).join('\n').trim(),
    topics: [...DOCK_GUIDE.keys()].filter((key) => key !== topic),
  };
});

body('dock_structures', async (context, args) => {
  const settings = {};
  for (const [asked, key] of Object.entries(DOCK_SETTINGS)) {
    const value = args[asked];
    if (value !== undefined && value !== null && value !== '') settings[key] = value;
  }
  if (args.runner) settings.model = String(args.runner);
  const bodies = [];
  const from = [];
  for (const row of dockComponents(args)) {
    const entry = {};
    for (const key of ['chains', 'flip', 'aligned']) {
      if (row[key] !== undefined && row[key] !== null) entry[key] = row[key];
    }
    if (row.site && row.site.length) entry.allowed = row.site;
    if (row.job !== undefined && row.job !== null) {
      Object.assign(entry, { job: row.job, design: Number(row.design || 0) });
      from.push({ job: row.job, design: entry.design });
    } else if (row.file) {
      const source = name(row.file);
      await refusePlaceholderInput(context, source);
      Object.assign(entry, { pdb: await readText(context, source), name: source });
      from.push({ file: source });
    } else {
      throw new ToolError('every component needs a `file`, or a `job` and `design`');
    }
    bodies.push(entry);
  }
  const payload = { architecture: String(args.architecture || ''), bodies, settings };
  const reply = (said) => ({
    architecture: said.architecture,
    protocol: said.mode,
    components: said.components || [],
    notes: said.notes || [],
    from,
    runner: said.runner || said.model || 'cloud',
    how_to_read: said.reading
      || '`score` is not an energy and no value of it means a design will assemble. It '
        + 'compares docks of the same parts with the same table. A dock is a shape: the '
        + 'sequence at its new interface has not been chosen until `fold_design` chooses it.',
  });
  if (args.dry_run) {
    const said = await context.api.dockValidate(payload);
    return { dry_run: true, would_run: true, ...reply(said), settings: said.run };
  }
  const queued = await context.api.dock(payload);
  return { job: queued.id, status: queued.status, stage: 'dock', ...reply(queued) };
});

/* ---------------------------------------------------------------- the queue */

body('job_status', async (context, args) => {
  if (args.job === undefined || args.job === null) throw new ToolError('say which job');
  return context.api.job(String(args.job));
});

body('list_jobs', async (context, args) => {
  const limit = Math.max(1, Math.min(Number(args.limit) || 10, 40));
  return { jobs: await context.api.jobs(limit) };
});

body('cancel_job', async (context, args) => {
  if (args.job === undefined || args.job === null) throw new ToolError('say which job');
  return context.api.cancel(String(args.job));
});

const PACE = /design (\d+) of (\d+): step (\d+) of (\d+)/;
const LOAD_SECONDS = 150;

/** How fast a running job is going, and where that lands it. */
function pace(state) {
  const found = PACE.exec(String(state.stage || ''));
  const elapsed = Number(state.elapsed || 0);
  if (!found || elapsed <= 0) return {};
  const [design, designs, step, steps] = found.slice(1, 5).map(Number);
  const done = (design - 1) * steps + step;
  const left = Math.max(0, designs * steps - done);
  const working = elapsed - LOAD_SECONDS;
  if (done < 1 || working <= 0) return {};

  const rate = working / done;
  const remaining = left * rate;
  const limit = 3600;
  const out = {
    seconds_per_step: Number(rate.toFixed(1)),
    steps_done: done,
    steps_left: left,
    projected_total: `${Math.round((elapsed + remaining) / 60)} min`,
    gpu_limit: `${Math.round(limit / 60)} min`,
  };
  if (elapsed + remaining > limit) {
    out.warning = `at ${rate.toFixed(0)} s/step this needs about `
      + `${Math.round((elapsed + remaining) / 60)} min in total and the worker stops it at `
      + `${Math.round(limit / 60)} min, so it will be killed with nothing to show. Cancel it `
      + 'now and resubmit smaller -- waiting costs the same hour and returns nothing.';
  }
  return out;
}

body('wait_for', async (context, args) => {
  const seconds = Math.max(5, Math.min(Number(args.seconds) || 300, 900));
  const deadline = Date.now() + seconds * 1000;
  const poll = 3000;

  if (args.job !== undefined && args.job !== null) {
    const jobId = String(args.job);
    while (Date.now() < deadline) {
      if (context.campaign.cancelled) {
        return { waited: true, interrupted: 'the campaign was stopped',
                 ...(await context.api.job(jobId)) };
      }
      const state = await context.api.job(jobId);
      if (['done', 'failed', 'cancelled'].includes(state.status)) {
        return { finished: true, ...state };
      }
      await sleep(poll);
    }
    const state = await context.api.job(jobId);
    return { finished: false, waited_seconds: seconds,
             note: 'still running -- call wait_for again', ...pace(state), ...state };
  }

  const scanId = String(args.scan || '').trim();
  if (!scanId) throw new ToolError('say which job or which scan to wait for');
  while (Date.now() < deadline) {
    if (context.campaign.cancelled) {
      return { waited: true, interrupted: 'the campaign was stopped',
               ...context.scans.status(scanId) };
    }
    const state = context.scans.status(scanId);
    if (!state.exists) throw new ToolError(`no scan ${scanId}`);
    if (['done', 'failed', 'cancelled'].includes(state.status)) {
      return { finished: true, ...scanReply(state) };
    }
    await sleep(poll);
  }
  return { finished: false, waited_seconds: seconds,
           note: 'still running -- call wait_for again',
           ...scanReply(context.scans.status(scanId)) };
});

const sleep = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

/* -------------------------------------------------------------- the results */

body('save_result', async (context, args) => {
  const note = String(args.note || '');
  const askedFile = String(args.file || '').trim();

  if (askedFile) {
    const source = name(askedFile);
    const text = await readText(context, source);
    let wanted = name(args.name || source);
    if (!/\.(pdb|cif)$/i.test(wanted)) wanted += '.pdb';
    if (isPlaceholder(text) && !dryRunAsked(goalOf(context))) {
      throw new ToolError(`\`${source}\` is placeholder geometry, and this campaign asked `
        + 'for a real protein, so it is not published as a result. The person cannot tell a '
        + 'mock backbone from a design by looking at it, which is what makes publishing one '
        + 'worse than publishing nothing. Say in your answer what you could not build and '
        + 'why the real model could not build it.');
    }
    const summary = ACTIONS.summary({ structure: { text, name: wanted } });
    const saved = await context.campaign.addArtifact(wanted, text, {
      source, note, atoms: summary.atoms,
      metrics: { chains: summary.chains.length, residues: summary.residues },
    });
    return {
      artifact: saved.name, download: saved.download, atoms: saved.atoms,
      note: 'the person can download this from the Agent panel',
    };
  }

  if (args.job === undefined || args.job === null) {
    throw new ToolError('say what to save: a workspace `file`, or a `job` and `design`');
  }
  const jobId = String(args.job);
  const index = Number(args.design || 0);
  const state = await context.api.job(jobId);
  const record = (state.designs || [])[index];
  if (!record) throw new ToolError(`job ${jobId} has no design ${index}`);
  const text = await context.api.designText(jobId, index);

  let wanted = name(args.name || `job${jobId}-${record.name}.pdb`);
  if (!/\.(pdb|cif)$/i.test(wanted)) wanted += '.pdb';
  const saved = await context.campaign.addArtifact(wanted, text, {
    job: jobId, design: index, metrics: record.metrics || {},
    atoms: record.atoms, note, runner: 'cloud', mode: state.mode || '',
  });
  const out = {
    artifact: saved.name, download: saved.download, metrics: record.metrics || {},
    note: 'the person can download this from the Agent panel',
  };
  if ((record.metrics || {}).sequencer === 'ligandmpnn') out.how_to_read = LIGANDMPNN_READING;
  if ((record.metrics || {}).sequencer === 'dynamicmpnn') out.how_to_read = DYNAMICMPNN_READING;
  if ((record.metrics || {}).source === 'rpxdock') {
    out.warning = 'this is a dock: the parts as they were handed in, placed. No sequence has '
      + 'been chosen for the surfaces that now face each other, so nothing here says they '
      + 'would. `fold_design` on the same job and design chooses one. Say which of the two '
      + 'this is.';
  }
  if ((record.metrics || {}).folded === false) {
    out.warning = 'no structure was predicted for this sequence (`folded: false`), so the '
      + 'coordinates are the input backbone with new residue names on it and the contact '
      + 'count measures the input, not a fold. It is a candidate sequence, not a validated '
      + 'design.';
  }
  return out;
});

/* -------------------------------------------------------------- the machine */

body('gpu_status', async (context) => {
  const state = await context.api.gpu();
  const blocked = Object.keys(state.gpu_cannot_run || {});
  const cpu = state.cpu;
  return {
    ...state,
    note: 'this is the shared hosted GPU. It starts itself when a job is queued and stops '
      + 'itself after its idle window, so there is nothing to start or stop by hand. '
      // `absent` on a model meant two opposite things for a long time. Said here, in
      // the reply, because the model reading it will not have read the history.
      + 'A model that reads `absent` in `models` is either not published to the weights '
      + 'bucket (a job that needs it fails) or published and simply not fetched yet '
      + '(fetched on first use; nothing to do): read `models[].availability` for which, '
      + 'and `ligandmpnn_status` for whether LigandMPNN can run now. '
      + 'Which card it starts follows the job: submitting a design for an engine this '
      + 'machine cannot run starts one that can, if the deployment offers one.'
      + (blocked.length
        ? ` The machine running now cannot run: ${blocked.join(', ')}. The reason for `
          + 'each is the matching entry in `gpu_cannot_run` and they do not have the '
          + 'same remedy: a card too old for an engine means picking another engine or '
          + 'asking the person to start a different card, and a model image that does '
          + 'not have an engine means a rebuild, which no card and no retire will fix. '
          + 'Read the sentence and quote it rather than planning around the wrong one '
          + '— neither is something you can do yourself.'
        : '')
      // The second machine, where there is one. Said in the same breath as
      // the card because the question an agent actually has is "where will my
      // next call run", and that is answered by both of them together.
      + (cpu
        ? ` There is also a machine with no GPU in it (${cpu.state}`
          + `${cpu.type ? `, ${cpu.type}` : ''}), which runs stage three and nothing `
          + 'else. Site scores are queued to it whenever one is up, so `score_site` '
          + 'needs no arrangement — and `cpu_start` is the one machine you may start '
          + 'yourself, worth it only when no card can be had or the card is busy '
          + 'designing. A card scores a site faster and cheaper than this does.'
        : ''),
  };
});

export const NO_CONTROLS = 'the hosted deployment does not let a signed-in user start or '
  + 'stop the shared GPU: one person pressing stop would kill somebody else\'s run. The '
  + 'queue starts the machine when a job needs it and an idle timer stops it, and it '
  + 'starts a card that can run the job you submitted. Submit the job and use wait_for; '
  + 'do not plan around starting the machine yourself. Choosing the card by hand is a '
  + 'control in the panel, for a person — gpu_status says which cards exist and what '
  + 'each can run, so you can say which one is needed and why.';

body('gpu_start', async () => { throw new ToolError(NO_CONTROLS); });
body('gpu_stop', async () => { throw new ToolError(NO_CONTROLS); });

/**
 * Start the machine with no card in it.
 *
 * The one machine control the hosted agent does have, and the reason it is
 * allowed where `gpu_start` is not: the objection to those two is about ending
 * somebody else's work and about taking the one card. Neither applies here.
 * Starting a cardless machine interrupts nothing, takes nothing away from a
 * design, and it is charged to the signed-in person's own daily start quota,
 * so it is bounded by the same numbers as everything else.
 *
 * It refuses when the deployment has no CPU fleet rather than starting a card
 * instead. Quietly starting the expensive machine because the cheap one does
 * not exist is the kind of helpfulness that arrives as a bill.
 */
body('cpu_start', async (context, args) => {
  const state = await context.api.gpu();
  const cpu = state.cpu;
  if (!cpu) {
    throw new ToolError('this deployment has no machine without a GPU: the only '
      + 'machine here is the card. Site scores run on it, which is faster anyway '
      + '— submit the score and use wait_for.');
  }
  const offered = (cpu.types || []).map((one) => one.id);
  const wanted = String(args.type || '').trim();
  if (wanted && !offered.includes(wanted)) {
    throw new ToolError(`this deployment does not offer ${wanted}. It offers `
      + `${offered.join(', ') || 'nothing'} — see the cpu.types list in gpu_status.`);
  }
  if (cpu.state === 'ready' || cpu.state === 'booting' || cpu.state === 'launching') {
    return {
      ...cpu,
      note: 'one is already up or on its way, so nothing was started and nothing was '
        + 'charged. It is shared, like the card.',
    };
  }
  const answer = await context.api.startMachine(wanted || cpu.default_type || offered[0]);
  return {
    ...(answer.cpu || {}),
    note: 'it takes a few minutes to boot — most of that is pulling the model image. '
      + 'Site scores queued meanwhile wait for it, or for the card if one comes up '
      + 'first; nothing has to be resubmitted.',
  };
});

/* -------------------------------------------------- the motion tab, as tools */

/** The geometry tools are all the same shape: read, call the core, write. */
function geometryTool(toolName, build) {
  body(toolName, async (context, args) => {
    const source = name(args.file);
    const text = await readText(context, source);
    const { request, action, output } = build(args, { text, name: source });
    const built = await ACTIONS[action]({ structure: { text, name: source }, ...request });
    if (!output) return built;
    const out = name(args.name || output(source));
    const written = await context.campaign.writeFile(
      out, await carry(context, built.pdb, source));
    const { pdb, ...rest } = built;
    return { file: written, ...rest };
  });
}

geometryTool('make_ring', (args) => ({
  action: 'ring',
  request: {
    repeat: args.repeat,
    keep: args.keep,
    copies: Number(args.copies) || 0,
    rise: Number(args.rise) || 0,
  },
  output: (source) => `${source.replace(/\.[^.]*$/, '')}-c${Number(args.copies) || 0}.pdb`,
}));

geometryTool('place', (args) => {
  const request = { move: args.move };
  for (const key of ['radius', 'turn', 'rise']) {
    if (args[key] !== undefined && args[key] !== null) request[key] = Number(args[key]);
  }
  if (args.shift !== undefined && args.shift !== null) request.shift = args.shift;
  if (args.axis && typeof args.axis === 'object') request.axis = args.axis;
  return {
    action: 'place',
    request,
    output: (source) => `${source.replace(/\.[^.]*$/, '')}-placed.pdb`,
  };
});

geometryTool('membrane', (args) => ({
  action: 'membrane',
  request: (args.normal && typeof args.normal === 'object') ? { normal: args.normal } : {},
  output: null,
}));

geometryTool('assembly_axis', (args) => ({
  action: 'assembly',
  request: { rotor: args.rotor, axle: args.axle },
  output: null,
}));

geometryTool('symmetry_axis', (args) => ({
  action: 'symmetry',
  request: { chains: args.chains },
  output: null,
}));

// Not a `geometryTool`: it takes two structures, not one.
body('compare_states', async (context, args) => {
  const closed = name(args.file);
  const opened = name(args.open_file);
  return ACTIONS.compare_states({
    closed: { text: await readText(context, closed), name: closed },
    open: { text: await readText(context, opened), name: opened },
    hold_still: args.hold_still,
  });
});

// Also not a `geometryTool`: it takes two states and every prediction of them.
body('switch_evidence', async (context, args) => {
  const load = async (entry, index, what) => {
    const file = name(entry && entry.file);
    const row = {
      ...(entry || {}),
      structure: { text: await readText(context, file), name: file },
    };
    delete row.file;
    if (what && !row.name) row.name = `${(entry && entry.condition) || what}-${index + 1}`;
    return row;
  };
  const list = async (rows, what) => {
    const out = [];
    const given = Array.isArray(rows) ? rows : [];
    for (let i = 0; i < given.length; i++) out.push(await load(given[i], i, what));
    return out;
  };
  const request = {
    states: await list(args.states, ''),
    predictions: await list(args.predictions, 'prediction'),
  };
  if (args.decoys) request.decoys = await list(args.decoys, 'decoy');
  if (args.hold_still) request.hold_still = args.hold_still;
  return ACTIONS.switch_evidence(request);
});

// Reading a sampled ensemble. Not a `geometryTool` either: the samples are a
// list of files, or one file with MODEL records in it, and both spellings are
// read here and in Python (`proteincad/headless.py`) -- so the refusals below
// are word for word what `agent_tools.ensemble_check` raises, which is what
// `tools/check_agent.mjs` compares.
body('ensemble_check', async (context, args) => {
  const load = async (key) => {
    const given = args[key];
    if (given === undefined || given === null || given === '') return [];
    const list = typeof given === 'string' ? [given] : given;
    if (!Array.isArray(list)) {
      throw new ToolError(`\`${key}\` is a workspace file or a list of them`);
    }
    const out = [];
    for (const entry of list) {
      const file = name(entry);
      out.push({ name: file, structure: { text: await readText(context, file), name: file } });
    }
    return out;
  };
  const samples = await load('samples');
  if (!samples.length) {
    throw new ToolError('`samples` is the ensemble to read: one file with MODEL records in it, '
      + 'or a list of files. One structure is not an ensemble.');
  }
  const request = { samples };
  if (args.reference) {
    const file = name(args.reference);
    request.reference = {
      name: file,
      what: 'what the samples are measured against',
      structure: { text: await readText(context, file), name: file },
    };
  }
  const control = await load('control');
  if (control.length) request.control = control;
  if (args.control_is) request.control_is = String(args.control_is);
  if (args.cluster_rmsd !== undefined) request.cluster_rmsd = args.cluster_rmsd;
  if (args.near_rmsd !== undefined) request.near_rmsd = args.near_rmsd;
  return ACTIONS.ensemble_summary(request);
});

// Also not a `geometryTool`: two states and every prediction of them, like
// `switch_evidence`. The keys are hand-written here and read in Python there,
// so they are the drift to watch: `tools/check_agent.py` sends one request
// through both and compares the replies key by key.
body('coupling_plan', async (context, args) => {
  const load = async (entry, index, what) => {
    const file = name(entry && entry.file);
    const row = {
      ...(entry || {}),
      structure: { text: await readText(context, file), name: file },
    };
    delete row.file;
    if (what && !row.name) row.name = `${(entry && entry.condition) || what}-${index + 1}`;
    return row;
  };
  const list = async (rows, what) => {
    const out = [];
    const given = Array.isArray(rows) ? rows : [];
    for (let i = 0; i < given.length; i++) out.push(await load(given[i], i, what));
    return out;
  };
  const request = {
    states: await list(args.states, ''),
    predictions: await list(args.predictions, 'prediction'),
    ion: args.ion,
  };
  // Passed through only when given, and never coerced or defaulted: `r0`,
  // `reach` and `kd_tolerance_fold` have no defaults and the action refuses
  // each by name, so sending an empty one here would answer for it -- and
  // would answer differently from the Python tool, which sends nothing.
  for (const key of ['across', 'hold_still', 'r0', 'reach', 'kd_tolerance_fold',
    'label_sites', 'cutoff', 'shell_clearance', 'buried_sasa', 'min_samples', 'limit']) {
    if (args[key] !== undefined && args[key] !== null && args[key] !== '') {
      request[key] = args[key];
    }
  }
  return ACTIONS.coupling_plan(request);
});

body('site_competition', async (context, args) => {
  const closed = name(args.file);
  const request = {
    closed: { text: await readText(context, closed), name: closed },
    core: args.core,
    latch: args.latch,
  };
  if (args.open_file) {
    const opened = name(args.open_file);
    request.open = { text: await readText(context, opened), name: opened };
    request.key = args.key;
  }
  for (const key of ['cutoff', 'skip_adjacent', 'modes']) {
    if (args[key] !== undefined && args[key] !== null) request[key] = Number(args[key]);
  }
  return ACTIONS.compete(request);
});

geometryTool('find_placement', (args) => {
  const request = { move: args.move };
  for (const key of ['radius', 'turn', 'rise']) {
    if (args[key] !== undefined && args[key] !== null) request[key] = args[key];
  }
  if (args.axis && typeof args.axis === 'object') request.axis = args.axis;
  if (args.keep !== undefined && args.keep !== null) request.keep = Number(args.keep);
  // Passed through untouched: `require` is validated by the action itself, and
  // a single requirement written as one object rather than a list is accepted
  // there too, so there is nothing to normalise on the way in.
  if (args.require !== undefined && args.require !== null) request.require = args.require;
  return {
    action: 'fit',
    request,
    output: (source) => `${source.replace(/\.[^.]*$/, '')}-fitted.pdb`,
  };
});

geometryTool('normal_modes', (args) => {
  const request = { chains: args.chains };
  if (args.modes !== undefined && args.modes !== null) request.modes = Number(args.modes);
  if (args.moving !== undefined && args.moving !== null) request.moving = args.moving;
  if (args.parts !== undefined && args.parts !== null) request.parts = args.parts;
  // Passed through untouched: the action reads and refuses its own shape, so the
  // Python tool and this one say the same words about a hinge written wrongly.
  if (args.hinge !== undefined && args.hinge !== null) request.hinge = args.hinge;
  if (args.axis && typeof args.axis === 'object') request.axis = args.axis;
  if (args.cutoff !== undefined && args.cutoff !== null) request.cutoff = Number(args.cutoff);
  if (args.iterations !== undefined && args.iterations !== null) {
    request.iterations = Number(args.iterations);
  }
  return { action: 'modes', request, output: null };
});

// dG_open: which stretch of a chain gives way first, and how a lid named with
// `segment` compares. A `geometryTool` because it is one file in and numbers
// out; every refusal in it is raised by the action, so the Python tool says
// the same words over the same request and `tools/check_agent.mjs` compares
// both replies key by key.
geometryTool('segment_stability', (args) => {
  const request = {};
  // Passed through only when given, and never defaulted here: the action owns
  // every range check and every refusal, so a number defaulted on this side
  // would be this agent answering a question the Python one leaves to the core.
  for (const key of ['chain', 'segment', 'max_open', 'max_units', 'partitions',
    'residual_limit']) {
    if (args[key] !== undefined && args[key] !== null && args[key] !== '') {
      request[key] = args[key];
    }
  }
  return { action: 'segment_stability', request, output: null };
});

geometryTool('pore_profile', (args) => ({
  action: 'pore',
  request: {
    chains: args.chains,
    slab: Number(args.slab) || 2.0,
    axis: (args.axis && typeof args.axis === 'object') ? args.axis : undefined,
  },
  output: null,
}));

geometryTool('place_ion', (args) => ({
  action: 'place_ion',
  request: {
    ion: args.ion,
    // `at` and `position` are passed through only when given, and never
    // defaulted or coerced: the action refuses both at once and refuses
    // neither, and sending an empty one here would answer that for it.
    ...(args.at === undefined || args.at === null || args.at === ''
      ? {} : { at: args.at }),
    ...(args.position === undefined || args.position === null || args.position === ''
      ? {} : { position: args.position }),
  },
  output: (source) =>
    `${source.replace(/\.[^.]*$/, '')}-${String(args.ion || 'ion').toLowerCase()}.pdb`,
}));

geometryTool('stereochemistry', (args) => ({
  action: 'stereochemistry',
  request: {
    // `interface` is passed through untouched: the action reads and refuses its
    // own shape, so a half written wrongly is refused in the same words on both
    // sides. The thresholds go through only when given, because every one of
    // them has a default in the core and sending an empty one would answer for
    // it -- and would answer differently from the Python tool, which sends
    // nothing. `backends` is NOT sent: the page cannot run a binary or a Python
    // library, and the action says so itself.
    ...(args.interface === undefined || args.interface === null || args.interface === ''
      ? {} : { interface: args.interface }),
    ...Object.fromEntries(['min_overlap', 'bond_separation', 'buried_atom_sasa',
      'hbond_distance', 'cis_limit', 'twist_limit', 'eclipsed_limit', 'limit']
      .filter((key) => args[key] !== undefined && args[key] !== null && args[key] !== '')
      .map((key) => [key, args[key]])),
  },
  output: null,
}));

geometryTool('metal_site', (args) => ({
  action: 'metal_site',
  request: {
    ion: args.ion,
    across: args.across,
    // Passed through only when given: the action's own default is 3.0, and
    // `Number(args.cutoff) || 3.0` would turn a typo into a silent default.
    ...(args.cutoff === undefined || args.cutoff === null || args.cutoff === ''
      ? {} : { cutoff: args.cutoff }),
  },
  output: null,
}));

geometryTool('residue_geometry', (args) => ({
  action: 'geometry',
  request: {
    chains: args.chains,
    site: args.site,
    axis: (args.axis && typeof args.axis === 'object') ? args.axis : undefined,
    axis_chains: args.axis_chains,
    limit: Number(args.limit) || 400,
  },
  output: null,
}));

geometryTool('measure_interface', (args) => {
  const request = { between: args.between, and: args.and, cutoff: Number(args.cutoff) || 4.5 };
  // Passed through only when given, because zero is a meaningful value for it
  // and `|| 1` would quietly turn "count the peptide bond too" into "do not".
  if (args.skip_adjacent !== undefined && args.skip_adjacent !== null) {
    request.skip_adjacent = Number(args.skip_adjacent);
  }
  return { action: 'interface', request, output: null };
});

// The lid-softening dial. Every default, every threshold and every refusal is
// `ACTIONS.soften_interface`, which the Python tool reaches through node, so
// the two agents cannot answer differently -- including the refusal of a
// truncation that would cut into the ligand's shell, which is word for word the
// same string because there is only one copy of it.
geometryTool('soften_interface', (args) => {
  const request = { segment: args.segment, base: args.base };
  // Nothing is coerced or defaulted here. `truncate: 0` and
  // `allow_cut_into_ligand_shell: false` are both meaningful values and both
  // falsy, so a `||` on either would answer for the core -- and would answer
  // differently from the Python tool, which passes them straight through.
  for (const key of ['ligand', 'truncate', 'truncate_from', 'cutoff', 'skip_adjacent',
    'ligand_shell', 'allow_cut_into_ligand_shell', 'min_buried_side_chain', 'limit']) {
    if (args[key] !== undefined && args[key] !== null && args[key] !== '') {
      request[key] = args[key];
    }
  }
  return { action: 'soften_interface', request, output: null };
});

body('merge_structures', async (context, args) => {
  const given = Array.isArray(args.parts) ? args.parts : [];
  if (!given.length) throw new ToolError('merge_structures needs `parts`');
  const parts = [];
  const sources = [];
  for (const part of given) {
    const source = name(part && part.file);
    sources.push(source);
    parts.push({
      ...part,
      structure: { text: await readText(context, source), name: source },
    });
  }
  const built = ACTIONS.merge({ parts });
  const out = name(args.name || 'merged.pdb');
  const written = await context.campaign.writeFile(
    out, await carry(context, built.pdb, ...sources));
  const { pdb, ...rest } = built;
  return { file: written, ...rest };
});

/**
 * Two lobes, a linker between them, one chain back.
 *
 * The geometry, the numbering and every refusal are `ACTIONS.link_lobes`, which
 * the Python agent reaches through node, so the two cannot disagree. What is
 * here is what only a host can do: read the two files, write the lobes file,
 * and queue the job through the same spec builder `submit_design` uses.
 */
body('link_lobes', async (context, args) => {
  const given = Array.isArray(args.lobes) ? args.lobes : [];
  const parts = [];
  const sources = [];
  for (const entry of given) {
    const source = name(entry && entry.file);
    sources.push(source);
    const { file, ...rest } = entry;
    parts.push({ ...rest, structure: { text: await readText(context, source), name: source } });
  }
  // `insert_after` and `allow_cut_in_structure` are the insertion mode, and the
  // core ignores them when they are absent: the one-junction path is byte for
  // byte the one it was.
  const { pdb, ...plan } = ACTIONS.link_lobes({
    lobes: parts,
    length: args.length,
    insert_after: args.insert_after,
    allow_cut_in_structure: args.allow_cut_in_structure,
  });
  const stems = sources.map((source) => source.replace(/\.[^.]*$/, ''));
  const out = name(args.name || (stems[0] !== stems[1]
    ? `${stems[0]}-${stems[1]}-lobes.pdb` : `${stems[0]}-lobes.pdb`));
  const written = await context.campaign.writeFile(out, await carry(context, pdb, ...sources));
  const reply = { file: written, ...plan };
  const note = await placeholderNote(context, ...sources);
  if (note) { reply.placeholder_input = true; reply.warning = note; }

  if (args.dry_run) {
    return {
      ...reply,
      dry_run: true,
      note: `nothing was run. ${plan.note} Call it again without \`dry_run\` to run the job.`,
    };
  }

  await refusePlaceholderInput(context, ...sources);
  // The same spec the Design panel builds for a motif job over this file. `polymer`
  // is every residue of both lobes, so what is sent is the whole of each, and the
  // contig is the plan's.
  const [spec, summary] = await specFor(context, {
    file: written,
    mode: 'motif',
    site: 'polymer',
    contigs: plan.contigs,
    length_min: plan.residues,
    length_max: plan.residues,
    num_designs: args.num_designs,
    seed: args.seed,
    options: args.options,
  });
  const job = await context.api.submit(spec);
  context.note('job', `queued job ${job.id}: link ${plan.lobes[0].numbered} to `
    + `${plan.lobes[1].numbered} through ${plan.length} residues on the hosted GPU`);
  return {
    ...reply,
    job: job.id,
    status: job.status,
    total: job.total,
    runner: 'cloud',
    spec: summary,
    note: `${plan.note} When it finishes, \`assemble_complex\` on the job writes the whole `
      + 'chain to the workspace.',
  };
});

/* ------------------------------------------------------------- the landscape */

body('scan_landscape', async (context, args) => {
  const source = name(args.file);
  const text = await readText(context, source);
  const rotorChains = chainList(args.rotor);
  const axleChains = chainList(args.axle);
  if (!rotorChains || !axleChains) {
    throw new ToolError('a landscape needs a `rotor` and an `axle`: which chains turn, and '
      + 'which they turn against. assembly_axis names them for you.');
  }

  const measured = ACTIONS.assembly({
    structure: { text, name: source }, rotor: args.rotor, axle: args.axle,
  });

  // Refused rather than scanned, when nothing here turns. Same rule as the
  // Python: a curve about an arbitrary line has minima that mean nothing, and
  // that is exactly the shape of answer that gets believed.
  const fold = Math.max(Number(measured.rotor_fold || 0), Number(measured.axle_fold || 0));
  if (!args.force && (fold < 3 || !measured.axis_measured)) {
    throw new ToolError(`this is C${measured.rotor_fold} on C${measured.axle_fold} and the `
      + 'axis is not measured from any symmetry, so a rotational landscape here would be '
      + `about an arbitrary line and its minima would mean nothing. ${measured.verdict || ''} `
      + 'If the rotor is meant to be a ring, build it with make_ring first and scan that. '
      + 'Pass force=true only if you specifically want the landscape about an arbitrary '
      + 'axis and will say so in your report.');
  }

  const backend = String(args.backend || 'geometric').toLowerCase();
  if (backend !== 'geometric') {
    throw new ToolError(`\`${backend}\` is not available here. The hosted site scores a `
      + 'landscape in this browser, and the only backend that runs in a browser is '
      + '`geometric` -- packing and clash, not an energy. PyRosetta needs a machine with '
      + 'it installed, which means running proteinCAD locally; see landscape_backends. '
      + 'Say which backend produced any number you report: a geometric scan cannot '
      + 'establish rotational dynamics on its own.');
  }
  if (args.repack) {
    throw new ToolError('`repack` rebuilds side chains with PyRosetta, which is not '
      + 'available in a browser. Run the scan without it, or run this campaign locally.');
  }

  const structure = parseStructure(text, source);
  const { rotor, axle } = splitComponents(structure, rotorChains, axleChains, null);
  const axis = detectAxis(rotor, axle, axisForMode('auto', rotor, axle));
  const angles = angleList(Number(args.step) || 5);
  const rises = (args.rise_max !== undefined && args.rise_max !== null)
    || (args.rise_min !== undefined && args.rise_min !== null)
    ? riseList({
      min: Math.min(Number(args.rise_min) || 0, Number(args.rise_max) || 0),
      max: Math.max(Number(args.rise_min) || 0, Number(args.rise_max) || 0),
      step: Number(args.rise_step) || 1,
    })
    : [0];

  const expected = axis.measured ? expectedPeriod(axis.rotorFold, axis.axleFold) : 0;
  return context.scans.start({
    name: source, rotor, axle, axis, angles, rises, expected,
    atoms: structure.atomCount,
  });
});

body('scan_status', async (context, args) => {
  const scanId = String(args.scan || '').trim();
  const state = context.scans.status(scanId, Boolean(args.points));
  if (!state.exists) throw new ToolError(`no scan ${scanId}`);
  return scanReply(state, Boolean(args.points));
});

/** A scan, without the hundreds of rows nobody asked for. */
function scanReply(state, points = false) {
  const { points: rows, ...rest } = state;
  const out = { ...rest };
  if (points) out.points = rows || [];
  else if (rows && rows.length) out.points_available = rows.length;
  return out;
}

body('landscape_backends', async () => ({
  backends: [{
    id: 'geometric',
    label: 'Geometric',
    available: true,
    note: 'Packing and clash, computed in this browser. Always available, costs nothing, '
      + 'and is not an energy: it reads the steric wall, so it can say a rotation is '
      + 'blocked and cannot say which way a gradient drives it.',
  }, {
    id: 'rosetta',
    label: 'PyRosetta (REU)',
    available: false,
    why: 'PyRosetta is a Python package on a machine, and this agent is running in a web '
      + 'browser, so it cannot be reached from here at all -- this is not a matter of it '
      + 'being uninstalled. An interface energy in REU, and `repack`, need proteinCAD '
      + 'running locally: `python3 -m proteincad`, then '
      + '`python3 -m proteincad.landscape setup-rosetta`. Report any landscape you '
      + 'produce here as geometric, and say that energetic validation is outstanding.',
  }],
}));

// OpenMM runs in the sibling `simulations` repository on a computer that has it, and a
// web page cannot reach that. The refusal says so, names the way out, and says nothing was
// computed: a relax or an OpenMM energy never comes from here, and the answer to "could a
// geometric number stand in" is no.
export const NO_RELAX_IN_A_BROWSER = 'this agent is running in a web browser, so it cannot '
  + 'reach OpenMM at all -- this is not a matter of it being uninstalled. A relax and an '
  + 'OpenMM energy are computed by the sibling `simulations` repository on a computer that '
  + 'has it, which means proteinCAD running locally: `python3 -m proteincad`. Nothing was '
  + 'relaxed and no energy was measured here; do not report either, and do not put a '
  + 'geometric or contact number in their place.';

body('relax_structure', async () => { throw new ToolError(NO_RELAX_IN_A_BROWSER); });
body('structure_energy', async () => { throw new ToolError(NO_RELAX_IN_A_BROWSER); });

// Rosetta FastDesign is PyRosetta: a 1.5 GB compiled extension on somebody's machine,
// and not a thing a tab can reach. Same shape as the refusal above -- it says the
// server is where this runs, gives the one install command WORD FOR WORD as
// `proteincad/rosetta_design.py` writes it (tools/check_agent.mjs compares the two
// files), and says nothing was designed. There is no browser stand-in for a design:
// the owner's rule is that a mock is never put in a real design's place, and a
// sequence invented out here would read exactly like one Rosetta chose.
export const NO_ROSETTA_DESIGN_IN_A_BROWSER = 'this agent is running in a web browser, so '
  + 'it cannot reach PyRosetta at all -- this is not a matter of it being uninstalled. '
  + 'FastDesign is a 1.5 GB compiled Python extension running on a CPU, which means '
  + 'proteinCAD running locally: `python3 -m proteincad`, then `python3 -m '
  + 'proteincad.landscape setup-rosetta`. Nothing was designed and no sequence is returned '
  + 'here; do not report a sequence, a score or a REU number from this call, and do not put '
  + 'a geometric or contact number in their place. What this browser can do towards the '
  + 'same end: `soften_interface` and `segment_stability` for the interface and the lid, '
  + '`fold_design` for a sequence on the hosted GPU.';

body('fastdesign', async () => { throw new ToolError(NO_ROSETTA_DESIGN_IN_A_BROWSER); });

/* ----------------------------------------------------------------- the record */

body('record_note', async (context, args) => {
  const text = String(args.text || '').trim();
  if (!text) throw new ToolError('there is nothing in that note');
  const kind = String(args.kind || 'note');
  await context.campaign.addNote(kind, text);
  return { recorded: true, kind, notes: context.campaign.state.note_count };
});

body('read_record', async (context, args) => {
  const earlier = await resolveCampaign(context, args.campaign);
  if (!earlier || earlier.self) return context.campaign.digest();
  return recallCampaign(context, earlier);
});

body('list_skills', async () => skills.listing());

body('load_skill', async (context, args) => {
  const found = await skills.loaded(args.name);
  if (!found) {
    throw new ToolError(`no playbook called ${JSON.stringify(args.name)}. There are: `
      + `${skills.names().join(', ') || 'none'}`);
  }
  const seen = context.campaign.state.skills = context.campaign.state.skills || [];
  if (!seen.includes(found.name)) {
    seen.push(found.name);
    await context.campaign.save();
  }
  return found;
});

/* ------------------------------------------- known conformational shifts

   The browser half of `other_states`, `conformational_shift` and
   `shift_frame`. The arithmetic is `core.js`, shared with the Python agent;
   what is here is the two things `core.js` must not do -- reach the network and
   touch the workspace.

   The sentences below are in `proteincad/agent_tools.py` too, word for word.
   `tools/check_agent.mjs` lifts them out of both files and compares them: an
   agent that refuses one way on a laptop and another way on the website is two
   agents, and nobody can see which one answered.                             */

const SHIFT_NEEDS_TWO_STATES =
  '`from` and `to` are the two states to compare, each either a structure file in the '
  + 'workspace or a four-character PDB id like 4AKE, which is fetched and cached. Only one '
  + 'was named. `other_states` finds the second state when you have the first.';

const SHIFT_STATE_UNKNOWN =
  'is neither a file here nor a four-character PDB id. Name a structure in the workspace '
  + '(`list_library` lists every name that works), or a PDB id like 4AKE.';

const SHIFT_FRACTION_RANGE =
  '`fraction` is where along the path to write a frame: 0 is the `from` state as deposited, '
  + '1 is the `to` state, 0.5 is the midpoint. A number outside 0 to 1 is not a frame of this '
  + 'path. It is not a time and not a reaction coordinate.';

const OTHER_STATES_NEEDS_SUBJECT =
  '`other_states` needs something to ask about: `pdb_id`, the entry you have (e.g. 4AKE), or '
  + '`file`, a structure in the workspace whose sequence is searched. It was given neither.';

/** A PDB id as the RCSB issues them: four characters, the first a digit. */
const PDB_ID = /^[0-9][A-Za-z0-9]{3}$/;

/** How many same-sequence entries come back unasked. Each costs an entry fetch. */
const PARTNER_LIMIT = 10;

/**
 * The curated table, fetched once.
 *
 * `app.js` installs the same table into the same module when the viewer is up,
 * so this usually finds it already there; the agent can also run before the
 * panel has asked for it. A failure is quiet and the reply says the table could
 * not be read -- the RCSB half still answers, which is the degradable half.
 */
async function knownStatesTable() {
  if (!knownStatesLoaded()) {
    try {
      await loadKnownStates(async (url) => {
        const response = await fetch(url);
        if (!response.ok) throw new Error(`${url} returned ${response.status}`);
        return response.json();
      }, KNOWN_STATES_URL);
    } catch {
      return null;
    }
  }
  return listKnown();
}

/**
 * [filename, text] for one of the two states: a workspace file, or a PDB id.
 *
 * The workspace is tried first, so a file the campaign made wins over an entry
 * of the same name; a four-character id that is nowhere here is fetched from the
 * RCSB and written into the workspace, which is what `open_structure` would
 * have done. The mirror of `_shift_state` in agent_tools.py.
 */
async function shiftState(context, value, role) {
  const asked = String(value || '').trim();
  if (!asked) throw new ToolError(SHIFT_NEEDS_TWO_STATES);
  let safe = '';
  try {
    safe = name(asked);
  } catch {
    safe = '';
  }
  if (safe) {
    const mine = await workspaceName(context, safe);
    if (mine !== null) return [mine, await context.campaign.readFile(mine)];
    const found = await borrowFrom(context, safe);
    if (found) {
      const [file, text] = await settle(context, found);
      await context.campaign.writeFile(file, text);
      return [file, text];
    }
  }
  if (PDB_ID.test(asked)) {
    const [file, text] = await loadStructure(context, { pdb_id: asked });
    await context.campaign.writeFile(file, text);
    return [file, text];
  }
  throw new ToolError(`\`${role}\`: '${asked}' ${SHIFT_STATE_UNKNOWN}`);
}

/** The arguments the two shift tools share, resolved once. */
async function shiftArguments(context, args) {
  if (!String(args.from || '').trim() || !String(args.to || '').trim()) {
    throw new ToolError(SHIFT_NEEDS_TWO_STATES);
  }
  const [fromName, fromText] = await shiftState(context, args.from, 'from');
  const [toName, toText] = await shiftState(context, args.to, 'to');
  if (args.chains !== undefined && args.chains !== null && args.chains !== ''
      && (typeof args.chains !== 'object' || Array.isArray(args.chains))) {
    throw new ToolError('`chains` is `{from: "A", to: "A"}` -- which chain of each state to '
      + 'compare, not a list');
  }
  const request = {
    from: { text: fromText, name: fromName },
    to: { text: toText, name: toName },
  };
  if (args.hold_still) request.hold_still = args.hold_still;
  if (args.chains) request.chains = args.chains;
  if (args.pair_by) request.pair_by = args.pair_by;
  return { request, fromName, toName };
}

/** The longest protein chain's sequence, through the core the viewer uses. */
function longestProteinSequence(text, file) {
  const found = ACTIONS.summary({ structure: { text, name: file } });
  let best = '';
  for (const chain of found.chains || []) {
    const sequence = String(chain.sequence || '');
    if (sequence.length > best.length) best = sequence;
  }
  return best;
}

body('other_states', async (context, args) => {
  let asked = String(args.pdb_id || '').trim();
  const wanted = String(args.file || '').trim();
  if (!asked && !wanted) throw new ToolError(OTHER_STATES_NEEDS_SUBJECT);

  let text = '';
  let file = '';
  if (wanted) {
    file = name(wanted);
    text = await readText(context, file);
    // `4ake.cif`, `4AKE.pdb`, `4ake` -- the stem is the id when it looks like
    // one, so a file opened by id still finds its curated row.
    if (!asked) {
      const stem = file.replace(/\.(cif|pdb|ent|mmcif|gz)$/i, '');
      if (PDB_ID.test(stem)) asked = stem;
    }
  }

  let searched = null;
  let search = 'not asked';
  if (args.search !== false) {
    if (!text && asked) {
      try {
        [file, text] = await loadStructure(context, { pdb_id: asked });
      } catch (error) {
        // Not fatal: the curated answer, if there is one, stands on its own.
        search = `${asked} could not be fetched to read its sequence (${error.message})`;
      }
    }
    if (!text) {
      if (search === 'not asked') search = 'nothing to take a sequence from';
    } else {
      const sequence = longestProteinSequence(text, file || 'structure.pdb');
      if (!sequence) {
        search = 'this structure has no protein chain to search with';
      } else {
        try {
          searched = await searchPartners(sequence, {
            of: asked,
            limit: Math.max(1, Math.min(Number(args.limit) || PARTNER_LIMIT, 50)),
          });
          search = 'done';
        } catch (error) {
          search = error.message;
        }
      }
    }
  }

  return ACTIONS.other_states({
    id: asked, known: await knownStatesTable(), searched, search,
  });
});

body('conformational_shift', async (context, args) => {
  const { request } = await shiftArguments(context, args);
  return ACTIONS.conformational_shift(request);
});

body('shift_frame', async (context, args) => {
  const fraction = Number(args.fraction);
  if (!Number.isFinite(fraction) || fraction < 0 || fraction > 1) {
    throw new ToolError(SHIFT_FRACTION_RANGE);
  }
  const { request, fromName, toName } = await shiftArguments(context, args);
  const built = ACTIONS.shift_frame({
    ...request, fraction, ...(args.method ? { method: args.method } : {}),
  });
  const { pdb, ...rest } = built;
  const out = name(args.name || shiftFrameName(fromName, toName, fraction));
  const written = await context.campaign.writeFile(out, await carry(context, pdb, fromName, toName));
  return { file: written, ...rest };
});

/** `shift-4ake-1ank-050.pdb`: the two endpoints and where between them. */
function shiftFrameName(fromName, toName, fraction) {
  const stem = (value) => (stemOf(value).replace(/[^A-Za-z0-9]+/g, '').toLowerCase().slice(0, 12)
    || 'state');
  const percent = String(Math.round(fraction * 100)).padStart(3, '0');
  return `shift-${stem(fromName)}-${stem(toName)}-${percent}.pdb`;
}
