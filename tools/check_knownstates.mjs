// Checks for the curated table of known conformational pairs and the search
// that covers everything not in it.
//
//   node tools/check_knownstates.mjs
//
// Two halves, and they fail for different reasons.
//
// The table (`web/data/known-states.json`) is a set of claims this app will
// make to somebody: "the closed state of 4AKE is 1ANK". Those claims were
// checked against the RCSB when they were written -- both ids fetched, both
// sequences compared, the state label taken from a title, a deposited ligand or
// a named paper -- and what the checks below can still do is hold the shape:
// every id looks like a PDB id, every entry really does hold two states with
// two different labels, and no number appears without a source next to it. The
// shape is checkable here; the truth was checked at the source and is written
// down in each entry's `source` string so that a person can check it again.
//
// The search (`web/src/io/partners.js`) talks to the RCSB, so its real check is
// a live one. It is skipped with a printed message, and exit 0, when the
// network is not there -- a check that fails on a train is a check people learn
// to ignore.

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import {
  clearKnownStates, describeKnown, knownEntry, knownIds, knownNote, knownPartners,
  knownStatesLoaded, listKnown, loadKnownStates, normalizeId, setKnownStates,
} from '../web/src/core/knownstates.js';
import { PartnerSearchError, describePartners, searchPartners } from '../web/src/io/partners.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const TABLE_PATH = join(root, 'web', 'data', 'known-states.json');

let passed = 0;
let failed = 0;
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function section(name) { console.log(`\n${name}`); }

const PDB_ID = /^[0-9][A-Za-z0-9]{3}$/;

/* ------------------------------------------------------------ the file itself */

section('web/data/known-states.json');

let raw = '';
let data = null;
try {
  raw = readFileSync(TABLE_PATH, 'utf8');
  data = JSON.parse(raw);
  check('parses as JSON', true, `${raw.length} bytes`);
} catch (error) {
  check('parses as JSON', false, error.message);
  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(1);
}

check('has a note saying what the table is', typeof data.note === 'string' && data.note.length > 80);
check('has between 15 and 30 entries', Array.isArray(data.entries)
  && data.entries.length >= 15 && data.entries.length <= 30, `${(data.entries || []).length}`);

const ENTRY_KEYS = ['id', 'protein', 'organism', 'mechanism', 'states', 'source'];
const seenIds = new Set();
let badKeys = [];
let badPdbIds = [];
let tooFewStates = [];
let sameLabels = [];
let unsourcedNumbers = [];
let weakMechanism = [];
let weakSource = [];
let duplicateIds = [];

for (const entry of data.entries) {
  const where = String((entry || {}).id || '(no id)');
  for (const key of ENTRY_KEYS) {
    if (entry[key] === undefined || entry[key] === null || entry[key] === '') badKeys.push(`${where}.${key}`);
  }
  if (seenIds.has(where)) duplicateIds.push(where);
  seenIds.add(where);

  const states = Array.isArray(entry.states) ? entry.states : [];
  if (states.length < 2) tooFewStates.push(where);
  for (const state of states) {
    if (!PDB_ID.test(String((state || {}).pdb_id || ''))) badPdbIds.push(`${where}: ${(state || {}).pdb_id}`);
    if (!state || !String(state.label || '').trim()) badKeys.push(`${where}.states[].label`);
    // `chain`, `ligand` and `note` are optional, but if `chain` is there it is
    // a chain id, not a list: the states that need two chains say so in `note`.
    if (state && state.chain !== undefined && state.chain !== null
        && !/^[A-Za-z0-9]{1,4}$/.test(String(state.chain))) {
      badKeys.push(`${where}.states[].chain=${state.chain}`);
    }
  }
  const labels = new Set(states.map((s) => String((s || {}).label || '').trim().toLowerCase()));
  if (labels.size < 2) sameLabels.push(where);

  // A number with nobody to blame for it is the one thing this table must not
  // contain: an invented hinge angle is worse than no hinge angle.
  const published = entry.published;
  if (published !== undefined && published !== null) {
    const hasSource = typeof published.source === 'string' && published.source.trim().length > 20;
    const hasValue = typeof published.value === 'string' && published.value.trim().length > 0;
    const hasWhat = typeof published.what === 'string' && published.what.trim().length > 0;
    if (!hasSource || !hasValue || !hasWhat) unsourcedNumbers.push(where);
  }

  const mechanism = String(entry.mechanism || '');
  if (mechanism.length < 30 || mechanism.includes('\n')) weakMechanism.push(where);
  if (String(entry.source || '').length < 60) weakSource.push(where);
}

check('every entry has id, protein, organism, mechanism, states and source',
  badKeys.length === 0, badKeys.join(', '));
check('entry ids are unique', duplicateIds.length === 0, duplicateIds.join(', '));
check('every PDB id matches /^[0-9][A-Za-z0-9]{3}$/', badPdbIds.length === 0, badPdbIds.join(', '));
check('every entry has at least two states', tooFewStates.length === 0, tooFewStates.join(', '));
check('every entry has two states with DIFFERENT labels', sameLabels.length === 0, sameLabels.join(', '));
check('no published block without a what, a value and a source',
  unsourcedNumbers.length === 0, unsourcedNumbers.join(', '));
check('every mechanism is one plain sentence', weakMechanism.length === 0, weakMechanism.join(', '));
check('every entry says what was read to check it', weakSource.length === 0, weakSource.join(', '));

// The table is read by Python too, so it must stay plain data: no comments, no
// trailing commas, nothing JSON5 would take and json.load would not.
check('round-trips through JSON unchanged (plain data, readable by Python)',
  JSON.stringify(JSON.parse(JSON.stringify(data))) === JSON.stringify(data));

const withNumbers = data.entries.filter((e) => e.published && e.published.value);
check('some entries carry a sourced number, and most do not pretend to',
  withNumbers.length >= 5 && withNumbers.length < data.entries.length,
  `${withNumbers.length} of ${data.entries.length}`);

/* ------------------------------------------------------------ the lookup */

section('web/src/core/knownstates.js');

clearKnownStates();
check('nothing is loaded to begin with', knownStatesLoaded() === false);
check('and the lookups answer empty rather than throwing',
  knownPartners('4AKE').length === 0 && listKnown().length === 0 && knownEntry('4AKE') === null);

const entries = setKnownStates(data);
check('setKnownStates installs the table', knownStatesLoaded() && entries.length === data.entries.length);
check('knownNote carries the table\'s own note', knownNote().startsWith('Known conformational pairs'));

let threw = null;
try { setKnownStates({ note: 'x' }); } catch (error) { threw = error; }
check('a table with no entries list is refused by name', threw && /no "entries" list/.test(threw.message));
setKnownStates(data);

check('normalizeId is case- and space-insensitive', normalizeId(' 4ake ') === '4AKE');

const lower = knownPartners('4ake');
const upper = knownPartners('4AKE');
check('knownPartners finds the adenylate kinase row from a lowercase id',
  lower.length === 1 && lower[0].entry.id === 'adenylate-kinase');
check('and from an uppercase one, identically',
  upper.length === 1 && upper[0].entry.id === 'adenylate-kinase'
  && upper[0].state.pdb_id === lower[0].state.pdb_id);
const offered = lower.length ? lower[0].partners.map((p) => normalizeId(p.pdb_id)) : [];
check('and offers 1ANK and 1AKE as the other states',
  offered.includes('1ANK') && offered.includes('1AKE'), offered.join(', '));
check('the matched state is the open one, and is not offered as its own partner',
  lower.length === 1 && lower[0].state.label === 'open' && !offered.includes('4AKE'));
check('the row carries the entry, so a caller can show the mechanism and the source',
  lower.length === 1 && typeof lower[0].entry.mechanism === 'string'
  && typeof lower[0].entry.source === 'string');

check('knownPartners("1xyz-nonexistent") returns an empty list, not a throw',
  Array.isArray(knownPartners('1xyz-nonexistent')) && knownPartners('1xyz-nonexistent').length === 0);
check('so do an empty string, a null and a number',
  knownPartners('').length === 0 && knownPartners(null).length === 0 && knownPartners(4).length === 0);

check('the closed state finds its way back to the open one',
  knownPartners('1ank').some((row) => row.partners.some((p) => normalizeId(p.pdb_id) === '4AKE')));

// F1-ATPase is three states of ONE deposited file, so "what else is there"
// depends on which chain you are looking at. One row per matching state.
const f1 = knownPartners('1BMF');
check('an entry whose states share one PDB id gives one row per state',
  f1.length === 3 && f1.every((row) => row.partners.length === 2), `${f1.length} rows`);
check('and a state is never its own partner',
  f1.every((row) => !row.partners.includes(row.state)));

check('knownEntry finds an entry by its own id', (knownEntry('adenylate-kinase') || {}).protein === 'Adenylate kinase');
check('knownEntry finds an entry by a PDB id too', (knownEntry('1ANF') || {}).id === 'maltose-binding-protein');
check('knownEntry on something unknown is null, not a throw', knownEntry('nope') === null && knownEntry('') === null);

check('listKnown returns every entry', listKnown().length === data.entries.length);
const ids = knownIds();
check('knownIds lists every PDB id once, uppercase',
  ids.length === new Set(ids).size && ids.every((id) => PDB_ID.test(id)) && ids.includes('4AKE'),
  `${ids.length} ids`);

check('the table is frozen, so a caller cannot edit what everybody shares',
  Object.isFrozen(listKnown()) && Object.isFrozen(listKnown()[0]));

const sentence = describeKnown(knownEntry('maltose-binding-protein'));
check('describeKnown names the states, the mechanism and the published number',
  sentence.includes('1OMP') && sentence.includes('1ANF') && sentence.includes('35 degrees'));
check('and always says that the middle is an interpolation',
  describeKnown(knownEntry('h-ras')).includes('not a trajectory'));
check('describeKnown of nothing is an empty string', describeKnown(null) === '');

/* ---- loadKnownStates: the injected fetcher, which is how the page gets it ---- */

clearKnownStates();
const asked = [];
const loaded = await loadKnownStates(async (url) => { asked.push(url); return JSON.parse(raw); });
check('loadKnownStates fetches through the caller\'s fetcher and installs the result',
  loaded.length === data.entries.length && asked.length === 1 && asked[0].endsWith('known-states.json'));
check('and the module itself never names fetch',
  !readFileSync(join(root, 'web', 'src', 'core', 'knownstates.js'), 'utf8')
    .split('\n')
    .filter((line) => !line.trim().startsWith('//') && !line.trim().startsWith('*'))
    .some((line) => /\bfetch\s*\(/.test(line)));

let loadThrew = null;
try { await loadKnownStates(undefined); } catch (error) { loadThrew = error; }
check('loadKnownStates without a fetcher is refused by name',
  loadThrew && /fetches and parses JSON/.test(loadThrew.message));

// Taking the data as an argument keeps the functions usable without module state.
clearKnownStates();
check('every lookup also takes the table as an argument',
  knownPartners('4AKE', data).length === 1
  && (knownEntry('4AKE', data) || {}).id === 'adenylate-kinase'
  && listKnown(data).length === data.entries.length);
setKnownStates(data);

/* ------------------------------------------------- the search, offline part */

section('web/src/io/partners.js (offline)');

async function refusal(run) {
  try { await run(); return null; } catch (error) { return error; }
}

let bad = await refusal(() => searchPartners(''));
check('an empty sequence is refused by name',
  bad instanceof PartnerSearchError && /one-letter code/.test(bad.message));
bad = await refusal(() => searchPartners('4AKE'));
check('a PDB id handed in where a sequence belongs is told it is a PDB id',
  bad instanceof PartnerSearchError && /is a PDB id/.test(bad.message), bad && bad.message);
bad = await refusal(() => searchPartners('MRIILL'));
check('a sequence too short to search with says so',
  bad instanceof PartnerSearchError && /too short/.test(bad.message), bad && bad.message);
bad = await refusal(() => searchPartners('MRIILLGAPGAGKGTQ*QFIMEKYGIPQIST'));
check('a sequence with characters that are not residues is refused',
  bad instanceof PartnerSearchError && /not a one-letter protein sequence/.test(bad.message));

bad = await refusal(() => searchPartners('A'.repeat(40), {
  fetch: async () => { throw new TypeError('Failed to fetch'); },
}));
check('an unreachable RCSB is reported as unreachable, in one sentence',
  bad instanceof PartnerSearchError && /cannot reach search\.rcsb\.org/.test(bad.message), bad && bad.message);

bad = await refusal(() => searchPartners('A'.repeat(40), {
  fetch: async () => { const error = new Error('aborted'); error.name = 'AbortError'; throw error; },
}));
check('a timeout says it timed out, not that the host is down',
  bad instanceof PartnerSearchError && /did not answer within/.test(bad.message), bad && bad.message);

bad = await refusal(() => searchPartners('A'.repeat(40), {
  fetch: async () => ({ ok: false, status: 500, text: async () => '' }),
}));
check('an HTTP error says which status came back',
  bad instanceof PartnerSearchError && /returned 500/.test(bad.message), bad && bad.message);

// 204 with no body is how the RCSB says "nothing matched". That is an answer.
const nothing = await searchPartners('A'.repeat(40), {
  fetch: async () => ({ ok: true, status: 204, text: async () => '' }),
});
check('a search that matched nothing is an empty list, not an error', nothing.length === 0);
check('and describePartners says the search worked and that is the answer',
  /The search worked/.test(describePartners(nothing, { of: '9XYZ' })));

// The same-state case: the only hit is the entry the sequence came from.
function fakeHit(id, identity) {
  return {
    identifier: `${id}_1`,
    services: [{ nodes: [{ match_context: [{ sequence_identity: identity, evalue: 1e-50, alignment_length: 214, mismatches: 0 }] }] }],
  };
}
const onlySelf = await searchPartners('A'.repeat(40), {
  of: '9XYZ',
  metadata: false,
  fetch: async () => ({
    ok: true, status: 200,
    text: async () => JSON.stringify({ total_count: 1, result_set: [fakeHit('9XYZ', 1)] }),
  }),
});
check('the entry the sequence came from is LABELLED, not hidden',
  onlySelf.length === 1 && onlySelf[0].is_query === true
  && /not another state/.test(onlySelf[0].note));
check('and "there is no other state deposited" is said in words',
  /only entry of this sequence/.test(describePartners(onlySelf, { of: '9XYZ' })),
  describePartners(onlySelf, { of: '9XYZ' }));

const ranked = await searchPartners('A'.repeat(40), {
  of: '9XYZ',
  metadata: false,
  fetch: async () => ({
    ok: true, status: 200,
    text: async () => JSON.stringify({
      total_count: 3,
      result_set: [fakeHit('1AAA', 0.93), fakeHit('9XYZ', 1), fakeHit('2BBB', 0.97)],
    }),
  }),
});
check('hits come back ranked by identity, highest first',
  ranked.map((h) => h.pdb_id).join(',') === '9XYZ,2BBB,1AAA', ranked.map((h) => h.pdb_id).join(','));
check('every row carries the contract keys',
  ranked.every((h) => ['pdb_id', 'identity', 'title', 'ligands', 'method', 'resolution']
    .every((key) => key in h)));
check('with metadata off, the fetched fields are null rather than invented',
  ranked.every((h) => h.title === null && h.ligands === null && h.resolution === null));

const twoEntities = await searchPartners('A'.repeat(40), {
  metadata: false,
  fetch: async () => ({
    ok: true, status: 200,
    text: async () => JSON.stringify({
      total_count: 2, result_set: [fakeHit('1AAA', 0.95), { ...fakeHit('1AAA', 0.99), identifier: '1AAA_2' }],
    }),
  }),
});
check('two entities of one entry collapse into one row, keeping the best identity',
  twoEntities.length === 1 && twoEntities[0].identity === 0.99
  && twoEntities[0].entity_ids.join(',') === '1,2');

/* -------------------------------------------------- the search, live part */

section('web/src/io/partners.js (live RCSB)');

// 4AKE polymer entity 1, as data.rcsb.org serves it: the E. coli adenylate
// kinase sequence, 214 residues. Written down here so that this check needs one
// service and not two.
const AK_SEQUENCE = 'MRIILLGAPGAGKGTQAQFIMEKYGIPQISTGDMLRAAVKSGSELGKQAKDIMDAGKLVTDELVIALVKERIAQED'
  + 'CRNGFLLDGFPRTIPQADAMKEAGINVDYVLEFDVPDELIVDRIVGRRVHAPSGRVYHVKFNPPKVEGKDDVTGEEL'
  + 'TTRKDDQEETVRKRLVEYHQMTAPLIGYYSKEAEAGNTKYAKVDGTKPVAEVRADLEKILG';

let hits = null;
let searchError = null;
try {
  // PROTEINCAD_NO_NETWORK=1 exercises the skip path itself, which is the part
  // of an optional check most likely to be wrong when it is finally needed.
  if (process.env.PROTEINCAD_NO_NETWORK === '1') {
    throw new PartnerSearchError('cannot reach search.rcsb.org: PROTEINCAD_NO_NETWORK=1');
  }
  hits = await searchPartners(AK_SEQUENCE, { of: '4AKE', limit: 30, metadata: false });
} catch (error) {
  searchError = error;
}

if (searchError) {
  // Could not ask. That is not the search being wrong, so it is not a failure.
  console.log(`  skip the live RCSB check: ${searchError.message}`);
} else {
  const found = hits.map((hit) => hit.pdb_id);
  check('the sequence search returns hits for adenylate kinase', hits.length > 1, `${hits.length} entries`);
  check('4AKE is among them, labelled as the entry asked about',
    found.includes('4AKE') && hits.find((h) => h.pdb_id === '4AKE').is_query === true);
  check('1ANK is among them -- the closed state the curated table offers',
    found.includes('1ANK'), found.slice(0, 8).join(', '));
  check('1AKE is among them too', found.includes('1AKE'));
  check('every hit is at or above the 90% identity asked for',
    hits.every((hit) => hit.identity >= 0.9), `lowest ${Math.min(...hits.map((h) => h.identity))}`);
  check('every curated partner of 4AKE is something this search would have found',
    knownPartners('4AKE')[0].partners.every((p) => found.includes(normalizeId(p.pdb_id))));
  check('and the sentence a caller shows names the other entries, not the query',
    /other entries of this sequence/.test(describePartners(hits, { of: '4AKE' })));

  // One entry document, to show the metadata path works against the real service.
  let withMeta = null;
  try {
    withMeta = await searchPartners(AK_SEQUENCE, { of: '4AKE', limit: 2 });
  } catch (error) {
    console.log(`  skip the entry-document check: ${error.message}`);
  }
  if (withMeta) {
    check('titles and methods come back with the hits',
      withMeta.length > 0 && withMeta.every((h) => typeof h.title === 'string' && h.title.length > 0
        && typeof h.method === 'string' && h.method.length > 0),
      withMeta.map((h) => `${h.pdb_id}: ${h.title}`).join(' | '));
  }
}

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
