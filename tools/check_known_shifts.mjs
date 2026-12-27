// Every pair in the curated table, through the whole pipeline:
//
//   node tools/check_known_shifts.mjs
//
// The table (`web/data/known-states.json`) says "4AKE is the open state and
// 1ANK is the closed one". This is the check that the app can actually do
// something with that: fetch both, pair them by sequence, collapse the
// crystallographic copies, find the rigid parts, and get a motion out. A table
// row that names two entries which cannot be paired, or that pair and then
// report no motion, is worse than no row -- it is a promise the interface makes
// and then breaks in front of somebody.
//
// So each row is run and the result printed: residues paired, identity,
// domains, the rotation of each moving part, and the worst-case strain of the
// path. Nothing here knows the right answer; what it asserts is that the
// pipeline produces *an* answer for every row, that the answer is not a
// non-motion, and that the states really are the same protein. The numbers
// themselves are for reading.
//
// The structures are expected in data/cache. Download what is missing:
//   for id in 4AKE 1ANK; do curl -o data/cache/${id:l}.cif \
//     https://files.rcsb.org/download/$id.cif; done

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { matchChains, representativeChains, AlignError } from '../web/src/core/align.js';
import { pairStructures } from '../web/src/core/morph.js';
import { findDomains } from '../web/src/core/domains.js';
import { setKnownStates, listKnown } from '../web/src/core/knownstates.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');

let passed = 0;
let failed = 0;
const skipped = [];
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function note(line) { console.log(`       ${line}`); }

function load(id) {
  const path = join(root, 'data/cache', `${id.toLowerCase()}.cif`);
  if (!existsSync(path)) return null;
  return parseStructure(readFileSync(path, 'utf8'), id.toUpperCase());
}

setKnownStates(JSON.parse(readFileSync(join(root, 'web/data/known-states.json'), 'utf8')));

const entries = listKnown();
console.log(`${entries.length} curated pairs\n`);

let ran = 0;
for (const entry of entries) {
  const [first, second] = entry.states;
  if (!first || !second) continue;
  const a = load(first.pdb_id);
  const b = load(second.pdb_id);
  if (!a || !b) {
    skipped.push(`${entry.id} (${first.pdb_id}/${second.pdb_id} not cached)`);
    continue;
  }
  ran++;
  console.log(`${entry.protein} — ${first.pdb_id} ${first.label} → ${second.pdb_id} ${second.label}`);

  // A row that names a chain means it, and the restriction has to happen BEFORE
  // the matching rather than after: `f1-atpase-beta` compares two chains of ONE
  // deposit, and greedy matching would pair each with itself and report that
  // nothing moves. `groel` would otherwise match seven chains into fourteen
  // identical ones arbitrarily.
  const only = (first.chain || second.chain)
    ? { from: first.chain || null, to: second.chain || null }
    : null;
  let matched = null;
  try {
    const all = matchChains(a, b, only ? { only } : {});
    // Collapsing copies is for two deposits of one molecule; when the row has
    // already named the chains, it has said which copy it means.
    matched = only ? all : representativeChains(a, all);
  } catch (error) {
    check(`${entry.id}: the two states pair`, false,
      error instanceof AlignError ? error.message.split('.')[0] : error.message);
    continue;
  }

  // A row that names a chain means it: `f1-atpase-beta` compares two chains of
  // ONE file and `groel` would otherwise match seven chains into fourteen
  // identical ones arbitrarily.
  const pairs = matched.pairs;

  let pairing;
  try {
    pairing = pairStructures(a, b, { pairs });
  } catch (error) {
    check(`${entry.id}: the paired residues have coordinates`, false, error.message);
    continue;
  }

  let decomposition = null;
  let why = '';
  try {
    decomposition = findDomains(a, b, pairing);
  } catch (error) {
    why = error.message;
  }

  const identity = Math.round(matched.identity * 1000) / 10;
  note(`${pairing.paired_residues} residues paired at ${identity}% identity over `
    + `${matched.chains.length} chain pair${matched.chains.length === 1 ? '' : 's'}`
    + `${matched.copies ? `, ${matched.copies.length} copy pair(s) set aside` : ''}`);
  note(`rmsd over everything paired ${pairing.rmsd_all} A; moves most `
    + `${pairing.max_displacement.label} at ${pairing.max_displacement.distance} A`);
  if (decomposition) {
    for (const domain of decomposition.domains) {
      note(`  ${domain.name}: ${domain.size} res, fit ${domain.fit_rmsd} A — ${domain.ranges}`);
    }
    for (const motion of decomposition.motions) {
      note(`  -> domain ${motion.domain}: ${motion.rotation}\u00b0, screw ${motion.screw} A, `
        + `closure ${motion.closure} A, own fit ${motion.fit_rmsd} A`);
    }
    for (const warning of decomposition.warnings) note(`  ! ${warning}`);
  } else {
    note(`no decomposition: ${why}`);
  }

  check(`${entry.id}: the two states are the same protein`, matched.identity >= 0.9,
    `${identity}%`);
  check(`${entry.id}: enough of it paired to compare`, pairing.paired_residues >= 30,
    `${pairing.paired_residues} residues`);
  // The point of a row in this table is that something moves. A pair whose
  // biggest displacement is under an angstrom is two models of one state, and
  // putting a slider on it would be showing somebody noise.
  check(`${entry.id}: something actually moves`, pairing.max_displacement.distance >= 1,
    `${pairing.max_displacement.distance} A at ${pairing.max_displacement.label}`);
  console.log('');
}

console.log(`${ran} of ${entries.length} pairs run.`);
if (skipped.length) console.log(`skipped: ${skipped.join('; ')}`);
console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
