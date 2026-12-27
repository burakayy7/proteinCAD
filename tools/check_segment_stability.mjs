// Does `segment_stability` find a lid that somebody else wrote down?
//
//   node tools/check_segment_stability.mjs            every cached row
//   node tools/check_segment_stability.mjs 4AKE 1OMP  only those entries
//
// The tool itself is a wire onto `web/src/core/opening.js`, whose method is
// already tested against an independent answer (`tools/check.mjs`: ubiquitin's
// C-terminal tail is the least protected part of the molecule in every
// hydrogen-exchange study, and both models have to say so). What is NOT tested
// there is the thing a lid designer wants: given the apo state of a protein
// with a known mobile lid, does `soft_segments` land on that lid?
//
// So this runs the agents' own action over the apo member of every curated pair
// in `web/data/known-states.json` and asks exactly that. The mobile region
// comes from one of two places, and which one is printed with every row:
//
//   published  the complement of the row's `hold_still`, which the table
//              carries with the paper it was read from -- adenylate kinase's
//              CORE/NMP/LID from Beckstein et al. 2009 Figure 1, H-Ras's two
//              switch loops. These are the rows where nobody here chose the
//              answer.
//   measured   the pair's own domain decomposition (`findDomains`, the same
//              one `conformational_shift` uses): the domains that move when
//              the two deposited states are superposed on the one that does
//              not. Still not this file's opinion, but it is geometry from the
//              pair rather than a number from a paper.
//
// Each contiguous span of the mobile region is run separately and asserted
// separately, deliberately: a row whose lid is found and whose second mobile
// loop is missed should show both, not an average. Adenylate kinase is exactly
// that case and the miss is expected -- the probe this tool came from found the
// LID and missed NMP.
//
// What a pass means: the span appears in `soft_segments`, which is the run of
// residues both below the chain's lower quartile and a kcal/mol below its most
// protected part. What it does not mean: that the number is right. Read the
// file's own caveat, which the tool returns in `caveat`.
//
// Structures come from data/cache. Download what is missing:
//   for id in 4AKE 1AKE; do curl -o data/cache/${id:l}.cif \
//     https://files.rcsb.org/download/$id.cif; done

import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { ACTIONS, Fault } from '../web/src/agent/core.js';
import { parseStructure } from '../web/src/io/load.js';
import { AlignError, matchChains, representativeChains } from '../web/src/core/align.js';
import { pairStructures } from '../web/src/core/morph.js';
import { findDomains } from '../web/src/core/domains.js';
import { select } from '../web/src/core/selection.js';
import { listKnown, setKnownStates } from '../web/src/core/knownstates.js';
import { Kind } from '../web/src/core/structure.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const only = process.argv.slice(2).map((id) => id.toLowerCase());

/**
 * What this printed on 26 December 2026, over the 117 structures in data/cache:
 * 47 mobile spans over 15 proteins, 23 of them in `soft_segments`, 20 of the 43
 * that belong to a row whose mobile part is a minority of its chain. Twelve of
 * the fifteen rows had at least one mobile span come out soft; calmodulin
 * (1CFD, an NMR dumbbell whose whole chain sits on one plateau, so there are no
 * soft runs at all), lactoferrin and glucokinase did not, and adenylate kinase
 * matched the probe exactly -- LID found at rank 1, NMP missed.
 *
 * This is a floor, not a target. It is here so that a change which loses a lid
 * fails instead of printing a smaller number nobody compares. Raise it when the
 * model gets better; never lower it without saying why in the same commit.
 */
const BASELINE_LID_HITS = 20;

/**
 * The rows that had NO soft mobile span on 26 December 2026, and why as far as
 * it is understood: calmodulin (1CFD is an NMR dumbbell whose whole chain sits
 * on one 4.4 kcal/mol plateau, so `soft_segments` is empty -- there is nothing
 * a kcal/mol below the most protected part to report), lactoferrin and
 * glucokinase (both large two-lobe proteins where the softest runs are
 * elsewhere in the chain than the moving lobe).
 *
 * They are listed rather than hidden: the run prints them as failures, and the
 * exit code is zero only while the failures are exactly these. A new one fails
 * the run. If one of them starts passing, take it off this list in the same
 * commit as whatever fixed it.
 */
const KNOWN_MISSES = ['calmodulin', 'lactoferrin', 'glucokinase'];

let passed = 0;
let failed = 0;
const skipped = [];
const missed = [];
const rows = [];

function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function note(line) { console.log(`       ${line}`); }

function load(id) {
  for (const ext of ['cif', 'pdb']) {
    const path = join(root, 'data/cache', `${id.toLowerCase()}.${ext}`);
    if (!existsSync(path)) continue;
    const text = readFileSync(path, 'utf8');
    // The text is kept: the action takes a file's text, as both agents hand it
    // one, so this check goes in by the same door they do.
    return { structure: parseStructure(text, `${id.toUpperCase()}.${ext}`), text, name: `${id.toUpperCase()}.${ext}` };
  }
  return null;
}

/**
 * The apo, open, unliganded or ligand-free member of a row.
 *
 * Six of the twenty rows label neither state that way -- "GDP (off)" against
 * "GTP analogue (on)", "T state" against "R state" -- and for those the first
 * state is used and the reply says so, because which of two nucleotide-bound
 * states counts as apo is not something this file should decide quietly.
 */
function apoState(entry) {
  const open = entry.states.find((state) => /open|apo|free|unliganded|semi-?open/i
    .test(`${state.label} ${state.note || ''}`) && !/bound/i.test(state.label));
  if (open) return { state: open, chose: 'labelled apo or open' };
  return { state: entry.states[0], chose: `nothing in the row is labelled apo or open, so this `
    + `is the first state (${entry.states[0].label})` };
}

/** Residue indices of one chain of this structure, protein only. */
function chainResidues(structure, chainId) {
  const out = [];
  structure.residues.forEach((res, index) => {
    if (res.kind !== Kind.PROTEIN) return;
    const chain = structure.chains[res.chainIndex];
    if (chain && chain.id === chainId) out.push(index);
  });
  return out;
}

/** `[{from, to, residues, labels}]` for a run of residue indices. */
function spansOf(structure, indices) {
  const sorted = [...indices].sort((a, b) => a - b);
  const out = [];
  let run = null;
  for (const index of sorted) {
    const res = structure.residues[index];
    if (run && res.index === run.lastIndex + 1) {
      run.to = res.seq;
      run.lastIndex = res.index;
      run.indices.push(index);
      continue;
    }
    if (run) out.push(run);
    run = { from: res.seq, to: res.seq, lastIndex: res.index, indices: [index] };
  }
  if (run) out.push(run);
  return out.map((span) => ({ from: span.from, to: span.to, indices: span.indices }));
}

setKnownStates(JSON.parse(readFileSync(join(root, 'web/data/known-states.json'), 'utf8')));
const entries = listKnown();
console.log(`${entries.length} curated pairs; the apo or open member of each\n`);

for (const entry of entries) {
  const { state, chose } = apoState(entry);
  if (!state) { skipped.push(`${entry.id} (the row names no state)`); continue; }
  if (only.length && !only.includes(state.pdb_id.toLowerCase())
      && !only.includes(entry.id.toLowerCase())) continue;
  const loaded = load(state.pdb_id);
  if (!loaded) { skipped.push(`${entry.id} (${state.pdb_id} not cached)`); continue; }
  const { structure } = loaded;
  const chainId = state.chain || (structure.chains[0] && structure.chains[0].id);
  console.log(`${entry.protein} — ${state.pdb_id} ${state.label}, chain ${chainId}`);
  if (chose !== 'labelled apo or open') note(chose);

  const inChain = new Set(chainResidues(structure, chainId));
  if (inChain.size < 20) {
    skipped.push(`${entry.id} (chain ${chainId} of ${state.pdb_id} has ${inChain.size} protein residues)`);
    console.log('');
    continue;
  }

  // Where the mobile region comes from: the table's own `hold_still` when the
  // row has one, otherwise the pair's domain decomposition.
  let mobile = null;
  let source = '';
  if (entry.hold_still) {
    try {
      const mask = select(structure, entry.hold_still);
      const still = new Set();
      structure.residues.forEach((res, index) => {
        for (let i = res.start; i <= res.end; i++) if (mask[i]) { still.add(index); return; }
      });
      mobile = [...inChain].filter((index) => !still.has(index));
      source = `published: the complement of the row's hold_still (${entry.hold_still})`;
    } catch (error) {
      note(`hold_still did not select: ${error.message}`);
    }
  }
  if (!mobile || mobile.length < 3) {
    const other = entry.states.find((row) => row.pdb_id !== state.pdb_id);
    const b = other ? load(other.pdb_id) : null;
    if (!b || !b.structure) {
      skipped.push(`${entry.id} (no second state cached to measure the mobile part from)`);
      console.log('');
      continue;
    }
    try {
      const restrict = (state.chain || other.chain)
        ? { only: { from: state.chain || null, to: other.chain || null } } : {};
      const all = matchChains(structure, b.structure, restrict);
      const matched = restrict.only ? all : representativeChains(structure, all);
      const pairing = pairStructures(structure, b.structure, { pairs: matched.pairs });
      const decomposition = findDomains(structure, b.structure, pairing);
      const moving = decomposition.domains
        .filter((domain) => domain.id !== decomposition.reference);
      mobile = moving.flatMap((domain) => domain.residues).filter((index) => inChain.has(index));
      source = `measured: ${moving.map((d) => `${d.name} ${d.ranges}`).join('; ') || 'nothing moves'}`
        + ` (against ${other.pdb_id})`;
    } catch (error) {
      note(`could not measure a mobile part: ${error instanceof AlignError
        ? error.message.split('.')[0] : error.message}`);
      skipped.push(`${entry.id} (no mobile region: neither published nor measurable)`);
      console.log('');
      continue;
    }
  }
  note(source);
  if (!mobile.length) {
    skipped.push(`${entry.id} (the mobile region came out empty)`);
    console.log('');
    continue;
  }

  const spans = spansOf(structure, mobile).filter((span) => span.indices.length >= 3);
  if (!spans.length) {
    skipped.push(`${entry.id} (no mobile span of three residues or more)`);
    console.log('');
    continue;
  }

  // One call per span, which is one ensemble per span: slower than reading the
  // whole-chain reply four times, and the point is that this exercises the
  // tool the agents call rather than arithmetic written again here.
  let anySoft = false;
  let refusedWhy = '';
  for (const span of spans.slice(0, 4)) {
    let reply;
    try {
      reply = ACTIONS.segment_stability({
        structure: { text: loaded.text, name: loaded.name },
        chain: chainId,
        segment: `chain ${chainId} and resi ${span.from}-${span.to}`,
      });
    } catch (error) {
      if (error instanceof Fault) { refusedWhy = error.message; break; }
      throw error;
    }
    const segment = reply.segment;
    const soft = segment.in_soft_segments.length > 0;
    anySoft = anySoft || soft;
    note(`${chainId}${span.from}-${span.to} (${span.indices.length} res): attached `
      + `${segment.attached} of a ${segment.plateau} plateau, ${segment.below_plateau_by} below; `
      + `softest unit ${segment.softest_unit ? segment.softest_unit.label : '-'} at `
      + `${segment.softest_unit ? segment.softest_unit.open_alone : '-'}, rank `
      + `${segment.softest_unit_rank} of ${reply.units.length}; in soft_segments: `
      + `${soft ? segment.in_soft_segments.map((r) => `${r.chain}${r.from}-${r.to}`).join(',') : 'no'}`);
    // Printed, not asserted. One mobile span of two being found is the
    // measured behaviour of this model and not a regression: on adenylate
    // kinase it finds the LID and misses the NMP domain. The gate is the row
    // below and the hit count at the end, which has a floor.
    note(`  -> ${soft ? 'HIT ' : 'MISS'} ${chainId}${span.from}-${span.to}`
      + (soft ? '' : `; the soft runs were ${reply.soft_segments
        .map((r) => `${r.chain}${r.from}-${r.to}@${r.mean}`).join(', ') || 'none'}`));
    rows.push({
      id: entry.id,
      span: `${chainId}${span.from}-${span.to}`,
      source: source.split(':')[0],
      soft,
      lid: mobile.length * 2 < inChain.size,
      rank: segment.softest_unit_rank,
      units: reply.units.length,
      below: segment.below_plateau_by,
    });
  }
  if (refusedWhy) {
    note(`refused: ${refusedWhy.slice(0, 160)}`);
    skipped.push(`${entry.id} (the tool refused this structure)`);
  } else if (mobile.length * 2 >= inChain.size) {
    // More than half the chain moves, so this row is a quaternary or whole-body
    // rearrangement rather than a lid on a body. dG_open is a one-chain local
    // measurement and has nothing to say about it; the numbers are printed and
    // nothing is asserted.
    note(`not asserted: ${Math.round((100 * mobile.length) / inChain.size)}% of chain `
      + `${chainId} moves, which is a rearrangement of the whole thing rather than a lid`);
  } else {
    check(`${entry.id}: at least one published or measured mobile span is soft`, anySoft);
    if (!anySoft) missed.push(entry.id);
  }
  console.log('');
}

console.log(`${rows.length} mobile spans over ${new Set(rows.map((r) => r.id)).size} proteins`);
const soft = rows.filter((row) => row.soft);
console.log(`${soft.length} of ${rows.length} land in soft_segments`);
const lids = rows.filter((row) => row.lid);
const lidHits = lids.filter((row) => row.soft);
console.log(`${lidHits.length} of ${lids.length} do, counting only the rows where the mobile `
  + 'part is a minority of the chain');
const top = rows.filter((row) => row.rank !== null && row.rank <= 3);
console.log(`${top.length} of ${rows.length} cover one of the three cheapest folding units`);
// The floor, not a target. BASELINE is what this printed when it was first run
// over the cached rows, and it is here so that a change which loses a lid fails
// rather than printing a smaller number nobody compares. Raise it when the
// model gets better; never lower it without saying why in the same commit.
check(`at least ${BASELINE_LID_HITS} of the minority mobile spans are soft, as when this was `
  + 'written', lidHits.length >= BASELINE_LID_HITS, `${lidHits.length} now`);
if (skipped.length) console.log(`\nskipped:\n  ${skipped.join('\n  ')}`);

// A row that fails is a protein whose mobile part this model does not find.
// Three of them are known and recorded above; anything else is new.
const news = missed.filter((id) => !KNOWN_MISSES.includes(id));
const fixed = KNOWN_MISSES.filter((id) => !missed.includes(id)
  && rows.some((row) => row.id === id));
if (missed.length) console.log(`\nno soft mobile span: ${missed.join(', ')}`);
if (news.length) console.log(`NEW, and not recorded in KNOWN_MISSES: ${news.join(', ')}`);
if (fixed.length) {
  console.log(`these were in KNOWN_MISSES and now pass -- take them off the list: `
    + `${fixed.join(', ')}`);
}
console.log(`\n${passed} passed, ${failed} failed`);
console.log(news.length || failed > missed.length
  ? 'exiting 1: something failed that is not one of the recorded misses'
  : 'exiting 0: the only failures are the misses recorded in KNOWN_MISSES, which are this '
    + "model's measured state and not a regression");
// Zero while the only failures are the recorded ones: this is a measurement of
// a model, and the three rows it misses are its state rather than a regression.
process.exit(news.length || failed > missed.length ? 1 : 0);
