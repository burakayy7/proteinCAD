// "Is there another state of this protein in the PDB?" -- asked of the RCSB.
//
// The curated table (`web/src/core/knownstates.js`) answers for twenty famous
// proteins. This answers for everything else: take the sequence of what is
// open, ask the RCSB sequence service for every deposited entry of the same
// sequence, and hand the list back ranked by identity.
//
// WHAT THIS DOES NOT DO, ON PURPOSE
//
// It does not fetch the candidates' coordinates, pair them or superpose them.
// The useful ranking is by Ca rmsd -- the entry that differs MOST from what is
// open is the best candidate for the other state -- and rmsd needs the
// structures, the sequence pairing and a superposition, none of which belongs
// in an io/ module. The caller does that with `matchChains` and
// `pairStructures` and re-ranks. What comes back from here is the candidate
// list and nothing more.
//
// Which means this module cannot tell "the other state" from "the same state
// again"; only the superposition can. The one same-state fact it does know is
// which hit is the entry you are already looking at, and that one is labelled
// (`is_query`) rather than dropped -- "there is no other state deposited" is an
// answer somebody needs, and an answer you cannot give if the search quietly
// hides things.
//
// Failures are said plainly, in the words `search_pdb` uses in
// `web/src/agent/tools.js`: unreachable, timed out, and an HTTP error are three
// different things with three different things to do about them, and a search
// that matched nothing is not a failure at all -- it is the answer.

/** Same two endpoints `web/src/agent/tools.js` uses. Kept local: io/ must not
 *  import the agent, and the agent must not be loaded to run a search. */
export const RCSB_SEARCH = 'https://search.rcsb.org/rcsbsearch/v2/query';
export const RCSB_ENTRY = 'https://data.rcsb.org/rest/v1/core/entry/{id}';

/** Long enough for a slow sequence search; the service is not quick. */
export const HTTP_TIMEOUT = 30_000;

/** The RCSB could not be asked, or would not answer. Show the message as it is. */
export class PartnerSearchError extends Error {
  constructor(message) {
    super(message);
    this.name = 'PartnerSearchError';
  }
}

/**
 * A JSON GET or POST with the three failures told apart, after `getJson` in
 * tools.js -- and for the same reason: RCSB answers a search with no hits with
 * `204 No Content` and no body, which is a perfectly good answer and is 2xx. An
 * empty body therefore comes back as `{}` and the caller decides what nothing
 * means. Only a real rejection is a reachability problem.
 */
async function getJson(url, options = {}, timeout = HTTP_TIMEOUT) {
  const fetcher = options.fetch || (typeof fetch === 'function' ? fetch : null);
  if (!fetcher) {
    throw new PartnerSearchError('no fetch available here; pass options.fetch');
  }
  const host = new URL(url).host;
  const clock = typeof AbortController === 'function' ? new AbortController() : null;
  const timer = clock ? setTimeout(() => clock.abort(), timeout) : null;
  const request = { ...options };
  delete request.fetch;
  if (clock) request.signal = clock.signal;

  let response;
  try {
    response = await fetcher(url, request);
  } catch (error) {
    if (error && error.name === 'AbortError') {
      throw new PartnerSearchError(`${host} did not answer within ${Math.round(timeout / 1000)}s`);
    }
    throw new PartnerSearchError(`cannot reach ${host}: ${error.message}`);
  } finally {
    if (timer) clearTimeout(timer);
  }

  if (!response.ok) throw new PartnerSearchError(`${host} returned ${response.status}`);
  const text = response.status === 204 ? '' : await response.text().catch(() => '');
  if (!text.trim()) return {};
  try {
    return JSON.parse(text);
  } catch {
    throw new PartnerSearchError(`${host} answered with something that is not JSON`);
  }
}

/** `'4AKE_1'` -> `['4AKE', '1']`. */
function splitEntityId(identifier) {
  const text = String(identifier || '').trim().toUpperCase();
  const cut = text.indexOf('_');
  if (cut < 0) return [text, ''];
  return [text.slice(0, cut), text.slice(cut + 1)];
}

/** The best match_context the service reported for one hit. */
function bestMatch(row) {
  let best = null;
  for (const service of row.services || []) {
    for (const node of service.nodes || []) {
      for (const context of node.match_context || []) {
        const identity = Number(context.sequence_identity);
        if (!Number.isFinite(identity)) continue;
        if (!best || identity > best.identity) {
          best = {
            identity,
            evalue: Number(context.evalue),
            aligned: Number(context.alignment_length) || null,
            mismatches: Number(context.mismatches),
            gaps: Number(context.gaps_opened),
          };
        }
      }
    }
  }
  return best;
}

/** The useful part of an RCSB entry document. */
function readEntry(payload) {
  const info = payload.rcsb_entry_info || {};
  const ligands = (info.nonpolymer_bound_components || []).filter(Boolean);
  return {
    title: String((payload.struct || {}).title || '').trim(),
    method: (payload.exptl || []).map((e) => String(e.method || '')).filter(Boolean).join(', '),
    resolution: (info.resolution_combined || [null])[0],
    ligands,
    chains: info.deposited_polymer_entity_instance_count ?? null,
    released: String((payload.rcsb_accession_info || {}).initial_release_date || '').slice(0, 10) || null,
  };
}

/** Run `work` over `items` a few at a time, in order. */
async function inBatches(items, size, work) {
  const out = [];
  for (let at = 0; at < items.length; at += size) {
    const slice = items.slice(at, at + size);
    out.push(...await Promise.all(slice.map(work)));
  }
  return out;
}

/**
 * Other deposited entries of this sequence, most identical first.
 *
 *   searchPartners(sequence, options?) ->
 *     [{ pdb_id, identity, title, ligands, method, resolution, ... }]
 *
 * `options`:
 *   `of`              the PDB id the sequence came from, so its own entry can
 *                     be labelled `is_query` instead of looking like a partner.
 *   `identityCutoff`  0..1, default 0.9. Below about 0.9 you are comparing two
 *                     proteins, not two states of one.
 *   `evalueCutoff`    default 1.
 *   `limit`           candidates to return, default 10, at most 50. Each one
 *                     costs an entry fetch for its title and ligands.
 *   `metadata`        false to skip those fetches; `title`, `ligands`, `method`
 *                     and `resolution` then come back null, and the ranking by
 *                     identity still works.
 *   `fetch`           a fetch to use instead of the global one (for tests).
 *   `timeout`         milliseconds, default 30000.
 *
 * Each row also carries `entity_ids` (the polymer entities of that entry that
 * matched), `evalue`, `aligned`, `mismatches`, `is_query` and `note`.
 *
 * Throws `PartnerSearchError`, whose message is a plain sentence, when the RCSB
 * cannot be reached or will not answer. Matching nothing is NOT an error: the
 * result is an empty list, which means this sequence has no near-identical
 * relative in the PDB, which is worth telling somebody.
 */
export async function searchPartners(sequence, options = {}) {
  const value = String(sequence || '').trim().toUpperCase().replace(/\s+/g, '');
  if (!value) {
    throw new PartnerSearchError('give the protein sequence to search with, in one-letter code');
  }
  if (/^[0-9][A-Z0-9]{3}$/.test(value)) {
    throw new PartnerSearchError(`${value} is a PDB id; this needs that entry's one-letter sequence, not its id`);
  }
  if (!/^[A-Z]+$/.test(value)) {
    throw new PartnerSearchError('that is not a one-letter protein sequence; it has characters that are not residues');
  }
  if (value.length < 10) {
    throw new PartnerSearchError(`${value.length} residues is too short for a sequence search`);
  }

  const identityCutoff = Number.isFinite(Number(options.identityCutoff))
    ? Math.max(0, Math.min(Number(options.identityCutoff), 1)) : 0.9;
  const evalueCutoff = Number.isFinite(Number(options.evalueCutoff)) ? Number(options.evalueCutoff) : 1;
  const limit = Math.max(1, Math.min(Number(options.limit) || 10, 50));
  const timeout = Number(options.timeout) || HTTP_TIMEOUT;
  const queryId = String(options.of || '').trim().toUpperCase();
  // Ask for more rows than are returned: several entities of one entry collapse
  // into one row, so a bare `limit` rows can come back short.
  const rows = Math.min(limit * 3 + 10, 200);

  const found = await getJson(RCSB_SEARCH, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    fetch: options.fetch,
    body: JSON.stringify({
      query: {
        type: 'terminal',
        service: 'sequence',
        parameters: {
          value,
          sequence_type: 'protein',
          identity_cutoff: identityCutoff,
          evalue_cutoff: evalueCutoff,
        },
      },
      return_type: 'polymer_entity',
      request_options: { paginate: { start: 0, rows }, results_verbosity: 'verbose' },
    }),
  }, timeout);

  // One row per ENTRY, keeping its best-matching entity.
  const byEntry = new Map();
  for (const row of found.result_set || []) {
    const [pdbId, entityId] = splitEntityId(row.identifier);
    if (!pdbId) continue;
    const match = bestMatch(row);
    if (!match) continue;
    const have = byEntry.get(pdbId);
    if (have) {
      if (entityId && !have.entity_ids.includes(entityId)) have.entity_ids.push(entityId);
      if (match.identity > have.identity) Object.assign(have, match, { entity_ids: have.entity_ids });
      continue;
    }
    byEntry.set(pdbId, { pdb_id: pdbId, entity_ids: entityId ? [entityId] : [], ...match });
  }

  const ranked = [...byEntry.values()].sort((a, b) => (
    b.identity - a.identity
    || (a.evalue || 0) - (b.evalue || 0)
    || a.pdb_id.localeCompare(b.pdb_id)
  )).slice(0, limit);

  const wantMeta = options.metadata !== false;
  const meta = new Map();
  if (wantMeta) {
    const docs = await inBatches(ranked, 4, async (hit) => {
      try {
        return [hit.pdb_id, readEntry(await getJson(
          RCSB_ENTRY.replace('{id}', hit.pdb_id), { fetch: options.fetch }, timeout,
        ))];
      } catch {
        // One entry document failing is not the search failing. The row stays,
        // with the fields it could not fill left null and said so.
        return [hit.pdb_id, null];
      }
    });
    for (const [id, doc] of docs) meta.set(id, doc);
  }

  return ranked.map((hit) => {
    const doc = meta.get(hit.pdb_id) || null;
    const isQuery = Boolean(queryId) && hit.pdb_id === queryId;
    const notes = [];
    if (isQuery) notes.push('this is the entry the sequence came from, not another state');
    if (wantMeta && !doc) notes.push('the RCSB would not serve this entry document, so its title and ligands are missing');
    return {
      pdb_id: hit.pdb_id,
      identity: hit.identity,
      title: doc ? doc.title : null,
      ligands: doc ? doc.ligands : null,
      method: doc ? doc.method : null,
      resolution: doc ? doc.resolution : null,
      chains: doc ? doc.chains : null,
      released: doc ? doc.released : null,
      entity_ids: hit.entity_ids,
      evalue: Number.isFinite(hit.evalue) ? hit.evalue : null,
      aligned: hit.aligned,
      mismatches: Number.isFinite(hit.mismatches) ? hit.mismatches : null,
      is_query: isQuery,
      note: notes.join('; '),
    };
  });
}

/**
 * One sentence about what a search found, including the case where it found
 * nothing but the structure you already have.
 *
 * Said here rather than in the panel because the agent says it too, and because
 * "no other state is deposited" is the one answer a hopeful caller is most
 * likely to turn into silence.
 */
export function describePartners(hits, options = {}) {
  const list = Array.isArray(hits) ? hits : [];
  const queryId = String(options.of || '').trim().toUpperCase();
  const others = list.filter((hit) => !hit.is_query);
  const subject = queryId || 'this sequence';
  if (!list.length) {
    return `the RCSB has no entry whose sequence matches ${subject} at the identity asked for.`
      + ' The search worked -- that is the answer.';
  }
  if (!others.length) {
    return `${subject} is the only entry of this sequence in the PDB:`
      + ' there is no other deposited structure to compare it with.';
  }
  const top = others.slice(0, 3)
    .map((hit) => `${hit.pdb_id} (${Math.round(hit.identity * 1000) / 10}% identical)`)
    .join(', ');
  return `${others.length} other ${others.length === 1 ? 'entry' : 'entries'} of this sequence`
    + ` ${others.length === 1 ? 'is' : 'are'} deposited: ${top}`
    + `${others.length > 3 ? ', and more' : ''}.`
    + ' Which of them is a different CONFORMATION is not known from the sequence alone --'
    + ' each has to be fetched, paired and superposed, and the one that differs most is the'
    + ' best candidate for the other state.';
}
