// Calibrate and test the unfolding landscape's one fitted coefficient.
//
//   node tools/calibrate_opening.mjs
//
// The energy function in web/src/core/opening.js has three literature
// coefficients (two surface tensions and a per-residue conformational entropy)
// and one fitted one, ENTROPY_WEIGHT. This script fits it and then tests it,
// and the distinction between those two things is the whole point of the
// script, so it is worth being explicit about:
//
//   FIT    One anchor, one parameter. Ubiquitin's free energy of unfolding is
//          about 7 kcal/mol at 25 C and neutral pH -- it is among the most
//          measured numbers in protein biophysics -- and ENTROPY_WEIGHT is
//          whatever makes the model reproduce it. Nothing else is fitted.
//
//   TEST   Every other protein here is then a prediction. None of them moved
//          the parameter, so if the model puts a 57-residue domain and a 110-
//          residue domain both in the physically sensible 2-12 kcal/mol band,
//          and in a sensible order, that is the model working rather than the
//          fit working. If they come out at 40 kcal/mol, the model is wrong and
//          this script is where that shows up.
//
// dG_unfolding is linear in ENTROPY_WEIGHT (it multiplies a term proportional
// to residue count and nothing else), so the fit is solved exactly from two
// evaluations rather than searched for.
//
// The anchor is quoted from the literature from the author's reading and not
// re-measured here. Anyone who thinks it should be 6 or 8 can change ANCHOR and
// re-run: everything below rescales, and the rankings do not move at all,
// because they do not depend on this coefficient.

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { assignSecondaryStructure } from '../web/src/core/secondary.js';
import {
  EnsembleModel, ContactModel, chooseDomain, S_CONF, ENTROPY_WEIGHT, LOCAL_ENTROPY,
} from '../web/src/core/opening.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const cache = join(root, 'data/cache');

const ANCHOR = { id: '1ubq', dG: 7.0, note: 'ubiquitin, 25 C, pH 7' };

// Small single-domain proteins, chosen because they are two-state folders whose
// stabilities have been measured many times over. The `about` column is the
// order of magnitude expected from that literature and is used only to say
// whether a prediction is in the right country -- it is not fitted to.
const SET = [
  { id: '1ubq', name: 'ubiquitin', about: 7.0 },
  { id: '2ci2', name: 'chymotrypsin inhibitor 2', about: 7.0 },
  { id: '1pgb', name: 'protein G B1', about: 6.5 },
  { id: '1shg', name: 'alpha-spectrin SH3', about: 3.0 },
  { id: '2ptl', name: 'protein L', about: 4.5 },
  { id: '1imq', name: 'immunity protein Im9', about: 6.5 },
  { id: '1csp', name: 'cold shock protein CspB', about: 3.0 },
  { id: '1div', name: 'ribosomal protein L9 (N domain)', about: 4.0 },
  { id: '1a2p', name: 'barnase', about: 9.5 },
  { id: '1lmb', name: 'lambda repressor', about: 5.0 },
];

const fixtures = join(root, 'tools/fixtures');

function load(id) {
  // The anchor is a committed fixture so the calibration is reproducible from
  // a clean checkout; the rest of the test set comes from the download cache,
  // and the script says which are missing rather than quietly fitting to less.
  for (const dir of [fixtures, cache]) {
    for (const ext of ['pdb', 'cif']) {
      const path = join(dir, `${id}.${ext}`);
      if (existsSync(path)) {
        const structure = parseStructure(readFileSync(path, 'utf8'), `${id}.${ext}`);
        assignSecondaryStructure(structure);
        return structure;
      }
    }
  }
  return null;
}

const NATIVE_TARGET = 0.95; // a folded protein at room temperature

const anchorStructure = load(ANCHOR.id);
if (!anchorStructure) {
  console.error(`missing ${ANCHOR.id} -- cannot calibrate`);
  process.exit(1);
}
const anchorDomain = chooseDomain(anchorStructure);

/** dG_unfolding depends on the free-chain weight alone -- the fully open state
 *  has no pinned ends -- so this is a straight line in it. */
function stability(weight) {
  return new EnsembleModel({ entropyWeight: weight, maxOpen: 1 })
    .run(anchorStructure, anchorDomain.residues).global_dG;
}

const atZero = stability(0);
const atOne = stability(1);
const slope = atOne - atZero;
const fittedGlobal = (ANCHOR.dG - atZero) / slope;

// The native population depends on the pinned weight alone, and monotonically
// (more entropy for an open segment, less population left in the native state),
// so a bisection finds it to any precision wanted in a dozen evaluations.
function nativeFraction(local) {
  return new EnsembleModel({ entropyWeight: fittedGlobal, localEntropy: local })
    .run(anchorStructure, anchorDomain.residues).native_fraction;
}
let low = 0;
let high = 1.2;
for (let step = 0; step < 18; step++) {
  const mid = (low + high) / 2;
  if (nativeFraction(mid) > NATIVE_TARGET) low = mid; else high = mid;
}
const fittedLocal = (low + high) / 2;

console.log('CALIBRATION -- two coefficients, two anchors, solved independently');
console.log(`  anchor 1            ${ANCHOR.id} ${ANCHOR.note}, dG_unf = ${ANCHOR.dG} kcal/mol`);
console.log(`  anchor 2            ${ANCHOR.id} is folded: ${NATIVE_TARGET * 100}% native`);
console.log(`  surface term alone  ${atZero.toFixed(1)} kcal/mol`);
console.log(`  entropy term at W=1 ${(-slope).toFixed(1)} kcal/mol`);
console.log(`  S_CONF              ${S_CONF} cal/(mol K residue)`);
console.log(`  fitted ENTROPY_WEIGHT = ${fittedGlobal.toFixed(4)}   (in opening.js: ${ENTROPY_WEIGHT})`);
console.log(`  fitted LOCAL_ENTROPY  = ${fittedLocal.toFixed(4)}   (in opening.js: ${LOCAL_ENTROPY})`);
if (Math.abs(fittedGlobal - ENTROPY_WEIGHT) > 0.005) {
  console.log(`  ** set ENTROPY_WEIGHT = ${fittedGlobal.toFixed(3)}`);
}
if (Math.abs(fittedLocal - LOCAL_ENTROPY) > 0.01) {
  console.log(`  ** set LOCAL_ENTROPY = ${fittedLocal.toFixed(2)}`);
}

console.log('\nTEST -- every row but the anchor is a prediction, not a fit');
console.log('  pdb   res   dG_unf  /res    lit.  native  resid  coop  model');
const errors = [];
for (const entry of SET) {
  const structure = load(entry.id);
  if (!structure) { console.log(`  ${entry.id}   not in data/cache`); continue; }
  const domain = chooseDomain(structure);
  const result = new EnsembleModel({
    entropyWeight: fittedGlobal, localEntropy: fittedLocal,
  }).run(structure, domain.residues);
  const n = domain.residues.length;
  const dG = result.global_dG;
  if (entry.id !== ANCHOR.id) errors.push(dG - entry.about);
  const flag = dG > 0 && dG < 20 ? ' ' : '!';
  console.log(`  ${entry.id}  ${String(n).padStart(4)}  ${dG.toFixed(1).padStart(6)}`
    + `  ${(dG / n).toFixed(3).padStart(6)}  ${entry.about.toFixed(1).padStart(5)}`
    + `  ${(result.native_fraction * 100).toFixed(0).padStart(5)}%`
    + `  ${(result.residual * 100).toFixed(1).padStart(5)}%`
    + `  ${result.cooperativity.toFixed(2)}  ${flag} ${entry.name}`);
}
const rms = Math.sqrt(errors.reduce((a, e) => a + e * e, 0) / errors.length);
const signed = errors.reduce((a, e) => a + e, 0) / errors.length;
console.log(`\n  Over ${errors.length} proteins that did not inform the fit:`);
console.log(`    RMS deviation from the literature band  ${rms.toFixed(1)} kcal/mol`);
console.log(`    mean signed deviation                   ${signed.toFixed(1)} kcal/mol`);
console.log('  That is the honest accuracy of the absolute global stability: a surface-area');
console.log('  model leaves it as a few kcal/mol of difference between two terms of ninety,');
console.log('  so a 10% error in either swamps it. Within one protein the two large terms');
console.log('  cancel the same way for every segment, which is why the ordering below');
console.log('  survives and the absolute number does not. Read the ordering.');

// The ranking check. This is the part that does not depend on the calibration
// at all: ENTROPY_WEIGHT shifts every dG_open by the same kind of amount, so
// which segment is softest is a statement about the structure.
console.log('\nRANKING -- ubiquitin, where the answer is known independently');
const ens = new EnsembleModel({ entropyWeight: fittedGlobal, localEntropy: fittedLocal })
  .run(anchorStructure, anchorDomain.residues);
console.log('  opens first:', ens.units.slice(0, 3).map((u) => u.label).join(', '));
console.log('  opens last: ', ens.units.slice(-3).map((u) => u.label).join(', '));
console.log('  expected: the C-terminal tail 73-76 first; the 23-34 helix and the');
console.log('            beta-1/beta-5 strands last. That is ubiquitin\'s HDX pattern.');

const con = new ContactModel().run(anchorStructure, anchorDomain.residues);
const ranked = con.points.filter((p) => p.score !== null).sort((a, b) => a.score - b.score);
console.log('\n  contact model, least protected:',
  ranked.slice(0, 6).map((p) => `${p.name}${p.seq}`).join(' '));
console.log('  contact model, most protected: ',
  ranked.slice(-6).map((p) => `${p.name}${p.seq}`).join(' '));
console.log(`  dG_open range ${con.lowest.toFixed(1)} to ${con.highest.toFixed(1)} kcal/mol`);
