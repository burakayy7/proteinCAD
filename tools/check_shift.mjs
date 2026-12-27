// Checks for what moved between a wild-type prediction and a mutant prediction.
//
//   node tools/check_shift.mjs
//
// The ground truth here is made, not found: take a real deposited structure, move
// parts of it by a known amount after a random rigid-body move of the whole, and
// ask whether `compareMutant` gives the amount back. That is the only kind of check
// that can fail for the right reason. A measured shift on a real prediction has no
// known answer, and the three geometric measures that looked right in this repo
// before they were checked against a known structure (a mirrored dihedral, a
// phi that wrapped at 180, a calcium read as a clash) are the reason to distrust
// any number that has not been.
//
// Every check that matters has a control: the same inputs through the wrong method,
// shown to fail, so that a green line means the method held and not that the
// question was easy. The controls that need the code itself broken (no name check,
// no noise floor) were run by editing the module and are described in the report;
// the ones that can be run without breaking it are below.
//
// The Python mirror is proteincad/shift.py and tools/check_shift.py runs both on
// the same files and asks for the same numbers.

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { kabschRotation, rotationAbout } from '../web/src/core/landscape.js';
import {
  compareMutant, robustSuperpose, ShiftError, DEFAULTS, LIMITS,
} from '../web/src/core/shift.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');

let passed = 0;
let failed = 0;
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function section(name) { console.log(`\n${name}`); }

/* ---------------------------------------------------------------- the inputs */

function fixture(...candidates) {
  for (const relative of candidates) {
    const path = join(root, relative);
    if (existsSync(path)) return readFileSync(path, 'utf8');
  }
  throw new Error(`no fixture among ${candidates.join(', ')}`);
}
const UBQ = fixture('tools/fixtures/rcsb/1ubq.pdb', 'tools/fixtures/1ubq.pdb');
const CLL = fixture('tools/fixtures/rcsb/1cll.pdb', 'tools/fixtures/calmodulin-1cll.pdb');

function prng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const BACKBONE_AND_CB = new Set(['N', 'CA', 'C', 'O', 'CB']);
const isAtom = (line) => line.startsWith('ATOM  ') || line.startsWith('HETATM');

function recordOf(line) {
  return {
    name: line.slice(12, 16).trim(), resName: line.slice(17, 20).trim(), chain: line[21],
    seq: parseInt(line.slice(22, 26), 10), ins: line[26],
    x: parseFloat(line.slice(30, 38)), y: parseFloat(line.slice(38, 46)), z: parseFloat(line.slice(46, 54)),
  };
}

function rebuild(line, r) {
  const f = (v) => v.toFixed(3).padStart(8);
  let s = line.padEnd(80);
  s = `${s.slice(0, 17)}${r.resName.padEnd(3)}${s.slice(20, 22)}${String(r.seq).padStart(4)}${r.ins}${s.slice(27, 30)}`
    + `${f(r.x)}${f(r.y)}${f(r.z)}${s.slice(54)}`;
  return s;
}

/** Rewrite the atom lines: `fn(record)` -> undefined (keep), null (drop) or fields to replace. */
function remap(text, fn) {
  const out = [];
  for (const line of text.split('\n')) {
    if (!isAtom(line)) { out.push(line); continue; }
    const r = recordOf(line);
    const change = fn(r);
    if (change === null) continue;
    out.push(change === undefined ? line : rebuild(line, { ...r, ...change }));
  }
  return out.join('\n');
}

function randomRigid(text, seed) {
  const rand = prng(seed);
  const axis = [rand() - 0.5, rand() - 0.5, rand() - 0.5];
  const m = rotationAbout(axis, 30 + 120 * rand());
  const t = [60 * (rand() - 0.5), 60 * (rand() - 0.5), 60 * (rand() - 0.5)];
  return remap(text, (r) => ({
    x: m[0][0] * r.x + m[0][1] * r.y + m[0][2] * r.z + t[0],
    y: m[1][0] * r.x + m[1][1] * r.y + m[1][2] * r.z + t[1],
    z: m[2][0] * r.x + m[2][1] * r.y + m[2][2] * r.z + t[2],
  }));
}

/** Every atom of the listed residues moved by the same vector. */
function displace(text, seqs, vector) {
  const set = new Set(seqs);
  return remap(text, (r) => (set.has(r.seq)
    ? { x: r.x + vector[0], y: r.y + vector[1], z: r.z + vector[2] } : undefined));
}

/** A residue turned into alanine: what a side-chain model with nothing else done looks like. */
function toAlanine(text, seq) {
  return remap(text, (r) => {
    if (r.seq !== seq || r.chain !== 'A') return undefined;
    return BACKBONE_AND_CB.has(r.name) ? { resName: 'ALA' } : null;
  });
}

function renumber(text, shift, from = -Infinity) {
  return remap(text, (r) => (r.seq >= from ? { seq: r.seq + shift } : undefined));
}

function unit(rand) {
  const v = [rand() - 0.5, rand() - 0.5, rand() - 0.5];
  const n = Math.hypot(...v);
  return v.map((c) => c / n);
}

const parse = (text, name = 'x.pdb') => parseStructure(text, name);
const residueNumbers = (text) => [...new Set(text.split('\n').filter((l) => l.startsWith('ATOM  '))
  .map((l) => parseInt(l.slice(22, 26), 10)))];
const rowOf = (result, label) => result.residues.find((r) => r.label === label);
const SITE = [{ chain: 'A', number: 45 }];

function throwsShift(call) {
  try { call(); } catch (error) { return error instanceof ShiftError ? error : null; }
  return null;
}

/* ---------------------------------------------------- (a) identical, nothing moved */

section('identical inputs');
for (const [name, text, site] of [['1ubq', UBQ, 45], ['1cll', CLL, 60]]) {
  const same = compareMutant({ baseline: [parse(text)], mutant: [parse(text)], mutated: [{ chain: 'A', number: site }] });
  const worst = Math.max(...same.residues.map((r) => r.ca));
  const worstSide = Math.max(...same.residues.map((r) => r.sidechain || 0));
  check(`${name}: every Cα shift is ~0`, worst < 0.01, `largest ${worst.toFixed(4)} Å over ${same.residues.length}`);
  check(`${name}: every side-chain shift is ~0`, worstSide < 0.01, `largest ${worstSide.toFixed(4)} Å`);
  check(`${name}: the verdict says nothing moved`, /nothing moved/i.test(same.verdict), same.verdict.slice(0, 90));
  check(`${name}: all residues pair, none unpaired`, same.pairing.paired === same.pairing.baseline_residues
    && same.pairing.unpaired.baseline_count === 0, `${same.pairing.paired}/${same.pairing.baseline_residues}`);
  check(`${name}: with one sample each there is no noise, and it says so in words`,
    same.noise === null && /one sample each: a shift here cannot be told from sampling noise/i.test(same.verdict));
  check(`${name}: the limits are always in the verdict`,
    /not a change in stability, binding or function/.test(same.verdict)
    && /none is not evidence of no effect/.test(same.verdict)
    && /prediction to check, not a finding/.test(same.verdict) && LIMITS.length > 100);
}

/* -------------------------- (b) a known displacement, after a rigid-body move */

section('a known 2.0 Å displacement of residues 20-30, after a random rigid move of the whole');
for (const [name, text, site, seqs] of [['1ubq', UBQ, 45, Array.from({ length: 11 }, (_, i) => 20 + i)],
  ['1cll', CLL, 100, Array.from({ length: 11 }, (_, i) => 20 + i)]]) {
  const rand = prng(7);
  const direction = unit(rand);
  const vector = direction.map((c) => 2.0 * c);
  const mutantText = randomRigid(displace(toAlanine(text, site), seqs, vector), 11);
  const result = compareMutant({ baseline: [parse(text)], mutant: [parse(mutantText)], mutated: [{ chain: 'A', number: site }] });
  const inside = result.residues.filter((r) => seqs.includes(r.number));
  const outside = result.residues.filter((r) => !seqs.includes(r.number));
  const caErr = Math.max(...inside.map((r) => Math.abs(r.ca - 2.0)));
  const scErr = Math.max(...inside.filter((r) => r.sidechain !== null).map((r) => Math.abs(r.sidechain - 2.0)));
  const restCa = Math.max(...outside.map((r) => r.ca));
  const restSc = Math.max(...outside.map((r) => r.sidechain || 0));
  check(`${name}: the 11 displaced residues report 2.0 ± 0.1 Å (Cα)`, inside.length === 11 && caErr < 0.1,
    `worst error ${caErr.toFixed(3)} Å`);
  check(`${name}: and 2.0 ± 0.1 Å for the side chain`, scErr < 0.1, `worst error ${scErr.toFixed(3)} Å`);
  check(`${name}: the rest of the molecule reports ~0 (the rigid move is removed)`, restCa < 0.02 && restSc < 0.02,
    `Cα ${restCa.toFixed(4)}, side chain ${restSc.toFixed(4)} Å`);
  check(`${name}: the displaced residues were kept out of the core`, inside.every((r) => !r.core),
    `${result.core_residues} core residues, rmsd ${result.core_rmsd} Å`);
  check(`${name}: the core fits to a hundredth of an ångström`, result.core_rmsd < 0.02, `${result.core_rmsd}`);
  const painted = result.values[rowOf(result, `A${seqs[3]}`).index];
  check(`${name}: the paint array is aligned to the baseline's residues and clamped to the scale`,
    result.values.length === parse(text).residues.length && Math.abs(painted - 2.0) < 0.1
    && result.scale.max === DEFAULTS.scale_max && result.scale.absolute === true,
    `${result.values.length} entries, ${painted} at A${seqs[3]}`);
}

/* ------------------- (c) 30% displaced by 5 Å: the unmoved 70% must still say ~0 */

section('30% of the residues displaced by 5 Å: an outlier-robust fit');

function plainKabschError(baseText, mutantText, movedSeqs) {
  // The control: every Cα, plain least squares, then how far the unmoved ones are off.
  const a = parse(baseText);
  const b = parse(mutantText);
  const ca = (s) => new Map(s.residues.filter((r) => r.kind === 1).map((r) =>
    [r.seq, [s.x[r.ca], s.y[r.ca], s.z[r.ca]]]));
  const A = ca(a);
  const B = ca(b);
  const keys = [...A.keys()].filter((k) => B.has(k));
  const moving = keys.map((k) => B.get(k));
  const fixed = keys.map((k) => A.get(k));
  const { matrix } = kabschRotation(moving, fixed);
  const centre = (pts) => pts.reduce((s, p) => [s[0] + p[0], s[1] + p[1], s[2] + p[2]], [0, 0, 0]).map((v) => v / pts.length);
  const mc = centre(moving);
  const fc = centre(fixed);
  let worst = 0;
  keys.forEach((k, i) => {
    if (movedSeqs.has(k)) return;
    const p = moving[i].map((v, j) => v - mc[j]);
    const q = [0, 1, 2].map((r) => matrix[r][0] * p[0] + matrix[r][1] * p[1] + matrix[r][2] * p[2] + fc[r]);
    worst = Math.max(worst, Math.hypot(q[0] - fixed[i][0], q[1] - fixed[i][1], q[2] - fixed[i][2]));
  });
  return worst;
}

for (const [name, text, site] of [['1ubq', UBQ, 45], ['1cll', CLL, 100]]) {
  const numbers = residueNumbers(text).sort((a, b) => a - b);
  const count = Math.round(0.3 * numbers.length);
  const vector = unit(prng(3)).map((c) => 5 * c);
  // A contiguous block moved together, and a scatter moved together: a domain, and a
  // set of loops. The same vector, because that is what drags a plain fit: random
  // directions cancel and a plain fit would pass without being any good.
  const rand = prng(21);
  const shuffled = numbers.filter((n) => n !== site).sort(() => rand() - 0.5);
  const cases = [
    ['a contiguous block', new Set(numbers.slice(0, count))],
    ['a scatter', new Set(shuffled.slice(0, count))],
  ];
  for (const [kind, moved] of cases) {
    moved.delete(site);
    const mutantText = randomRigid(displace(toAlanine(text, site), [...moved], vector), 5);
    const result = compareMutant({ baseline: [parse(text)], mutant: [parse(mutantText)], mutated: [{ chain: 'A', number: site }] });
    const still = result.residues.filter((r) => !moved.has(r.number));
    const shifted = result.residues.filter((r) => moved.has(r.number));
    const stillWorst = Math.max(...still.map((r) => r.ca));
    const movedErr = Math.max(...shifted.map((r) => Math.abs(r.ca - 5.0)));
    const plain = plainKabschError(text, mutantText, moved);
    check(`${name}, ${kind} (${moved.size} of ${numbers.length}): the unmoved residues still report ~0`,
      stillWorst < 0.05, `worst ${stillWorst.toFixed(4)} Å over ${still.length} residues`);
    check(`${name}, ${kind}: the moved ones report 5.0 Å`, movedErr < 0.1, `worst error ${movedErr.toFixed(3)} Å`);
    check(`${name}, ${kind}: CONTROL, plain Kabsch on the same inputs puts the unmoved residues far off`,
      plain > 0.5, `plain Kabsch: worst ${plain.toFixed(2)} Å, against ${stillWorst.toFixed(4)}`);
  }
}

// A genuine core is noisy: every residue off by a few tenths of an ångström, which is what two
// predictions of one protein look like. The fit must not shave that down to the few residues that
// happen to agree, and must still find the displaced stretch.
{
  const rand = prng(61);
  const wobble = new Map(residueNumbers(UBQ).map((n) => [n, unit(rand).map((c) => 0.4 * c)]));
  let noisy = remap(toAlanine(UBQ, 45), (r) => {
    const v = wobble.get(r.seq);
    return v ? { x: r.x + v[0], y: r.y + v[1], z: r.z + v[2] } : undefined;
  });
  noisy = randomRigid(displace(noisy, [20, 21, 22, 23, 24, 25], [0, 2.0, 0]), 9);
  const result = compareMutant({ baseline: [parse(UBQ)], mutant: [parse(noisy)], mutated: SITE });
  const inside = result.residues.filter((r) => r.number >= 20 && r.number <= 25);
  const outside = result.residues.filter((r) => r.number < 20 || r.number > 25);
  check('ubiquitin with 0.4 Å of noise on every residue: most of the structure is still the core',
    result.core.fraction > 0.8, `${result.core_residues} of ${result.core.candidates}, rmsd ${result.core_rmsd} Å`);
  check('the displaced stretch is still found at ~2 Å (± the noise) and the rest stays under 1 Å',
    inside.every((r) => r.ca > 1.4 && r.ca < 2.6) && Math.max(...outside.map((r) => r.ca)) < 1.0,
    `displaced ${Math.min(...inside.map((r) => r.ca))}-${Math.max(...inside.map((r) => r.ca))}, rest up to ${Math.max(...outside.map((r) => r.ca))}`);
  check('and with no floor to read it against, the noise is not listed as moved: only the 1 Å line is',
    result.moved.calibrated === false && [...result.moved.local, ...result.moved.distal].every((r) => r.ca >= 1.0));
}

// And the robust fit as a function, on a point set it can be reasoned about exactly.
{
  const rand = prng(99);
  const fixedPts = Array.from({ length: 60 }, () => [rand() * 40, rand() * 40, rand() * 40]);
  const movingPts = fixedPts.map((p, i) => (i < 18 ? [p[0] + 4, p[1] + 3, p[2]] : p.slice()));
  const all = fixedPts.map((_, i) => i);
  const fit = robustSuperpose(movingPts, fixedPts, all);
  check('robustSuperpose recovers the 42 undisturbed points of 60 when 18 are displaced 5 Å',
    fit.inliers.length === 42 && fit.inliers.every((i) => i >= 18) && fit.rms < 1e-9 && fit.converged,
    `${fit.inliers.length} kept, rms ${fit.rms.toExponential(1)}, ${fit.iterations} passes`);
}

/* --------------------------------------------- (d) two wild-type samples: a floor */

section('two wild-type samples: the noise floor');
{
  const wt = UBQ;
  const rand = prng(41);
  const NOISY = Array.from({ length: 11 }, (_, i) => 10 + i);
  const jitterVectors = new Map();
  for (const n of residueNumbers(wt)) {
    const length = NOISY.includes(n) ? 1.2 : 0.1;
    jitterVectors.set(n, unit(rand).map((c) => length * c));
  }
  const second = remap(wt, (r) => {
    const v = jitterVectors.get(r.seq);
    return v ? { x: r.x + v[0], y: r.y + v[1], z: r.z + v[2] } : undefined;
  });
  // The mutant: 45 -> Ala, and three single-residue displacements of known size.
  let mutant = toAlanine(wt, 45);
  const nudges = [[15, 1.0], [50, 1.0], [60, 0.3], [35, 3.0]];
  for (const [n, size] of nudges) mutant = displace(mutant, [n], unit(rand).map((c) => size * c));
  mutant = randomRigid(mutant, 17);
  const request = { baseline: [parse(wt), parse(second)], mutant: [parse(mutant)], mutated: SITE };
  const result = compareMutant(request);
  const movedLabels = [...result.moved.local, ...result.moved.distal].map((r) => r.label);

  check('a noise estimate exists and names its source and formula',
    result.noise && result.noise.source === 'baseline' && result.noise.samples === 2
    && /max\(2 \* max\(spread_i/.test(result.noise.formula), JSON.stringify(result.noise.spread_median));
  check('the floor in the noisy stretch reflects the jitter (k × the sample-to-sample distance)',
    Math.abs(rowOf(result, 'A15').floor - 2 * 1.2) < 0.15, `floor ${rowOf(result, 'A15').floor} Å at A15, jitter 1.2 Å`);
  check('the floor in the quiet stretch is the minimum', rowOf(result, 'A50').floor === DEFAULTS.noise_min
    && rowOf(result, 'A60').floor === DEFAULTS.noise_min, `${rowOf(result, 'A50').floor} Å`);
  check('a 1.0 Å displacement inside the noisy stretch is NOT in `moved`',
    !movedLabels.includes('A15') && rowOf(result, 'A15').beyond_noise === false,
    `shift ${rowOf(result, 'A15').ca}, floor ${rowOf(result, 'A15').floor}`);
  check('the same 1.0 Å in the quiet stretch IS', movedLabels.includes('A50') && rowOf(result, 'A50').beyond_noise === true);
  check('0.3 Å is under the minimum and is not', !movedLabels.includes('A60'));
  check('3.0 Å is beyond even the noisy floor, and distal moves are separate from local ones',
    movedLabels.includes('A35'), `A35 at ${rowOf(result, 'A35').site_distance} Å from the site`);
  check('the verdict reports a calibrated result, not the one-sample disclaimer',
    !/cannot be told from sampling noise/.test(result.verdict) && /wild-type sampling spread/.test(result.verdict),
    result.verdict.slice(0, 110));

  // CONTROL: with no floor at all, the sub-noise displacement is flagged. The floor is
  // what kept it out, not the size of the shift.
  const flat = compareMutant(request, { noise_k: 0, noise_min: 0 });
  const flatLabels = [...flat.moved.local, ...flat.moved.distal].map((r) => r.label);
  check('CONTROL: with the floor removed (k=0, minimum=0) the noisy-stretch displacement is flagged',
    flatLabels.includes('A15') && flatLabels.includes('A60') && flatLabels.length > movedLabels.length,
    `${flatLabels.length} flagged, against ${movedLabels.length} with the floor`);

  // Two and two: the mean is compared with the mean, and the floor tightens by sqrt(1/2 + 1/2).
  const mutant2 = remap(mutant, (r) => {
    const v = jitterVectors.get(r.seq);
    return v ? { x: r.x - 0.5 * v[0], y: r.y - 0.5 * v[1], z: r.z - 0.5 * v[2] } : undefined;
  });
  const four = compareMutant({ baseline: [parse(wt), parse(second)], mutant: [parse(mutant), parse(mutant2)], mutated: SITE });
  check('with two samples on each side the basis is mean-vs-mean, and best-vs-best is still reported',
    four.basis === 'mean_vs_mean' && rowOf(four, 'A50').ca_best_vs_best !== null && rowOf(four, 'A50').ca_mean_vs_mean !== null
    && four.comparisons.mean_vs_mean.balanced === true);
  check('and the floor is k × spread × sqrt(1/2 + 1/2) there',
    Math.abs(rowOf(four, 'A15').floor - (2 * 1.2) / Math.SQRT2) < 0.15, `${rowOf(four, 'A15').floor}`);
  const lop = compareMutant({ baseline: [parse(wt)], mutant: [parse(mutant), parse(mutant2)], mutated: SITE });
  check('one wild-type sample and two mutant samples: mean-vs-mean is reported but unbalanced, with no floor',
    lop.basis === 'best_vs_best' && lop.comparisons.mean_vs_mean.balanced === false && lop.noise === null
    && /one wild-type sample/i.test(lop.verdict));
}

/* ----------------------------------------------------- (e) the mutated residue */

section('the mutated site');
{
  const mutantText = randomRigid(toAlanine(UBQ, 45), 23);
  const result = compareMutant({ baseline: [parse(UBQ)], mutant: [parse(mutantText)], mutated: SITE });
  const site = rowOf(result, 'A45');
  check('a site that changes type pairs (the name check lets it through)', site && site.name === 'PHE' && site.mutant_name === 'ALA'
    && result.pairing.paired === 76, `${result.pairing.paired} paired`);
  check('its side-chain shift is null, and the row says why', site.sidechain === null && /PHE -> ALA/.test(site.sidechain_note)
    && /not measured/.test(site.sidechain_note), site.sidechain_note.slice(0, 80));
  check('the differing atoms are named', ['CG', 'CD1', 'CD2', 'CE1', 'CE2', 'CZ'].every((n) => site.differing_atoms.baseline.includes(n))
    && site.differing_atoms.mutant.length === 0, site.differing_atoms.baseline.join(' '));
  check('the atoms it keeps (CB) are compared and reported separately', site.sidechain_atoms === 1 && site.sidechain_shared < 0.01,
    `${site.sidechain_shared} Å over ${site.sidechain_atoms}`);
  check('the site is not in the core and its neighbours are not either',
    site.core === false && result.residues.filter((r) => r.site_distance < DEFAULTS.core_exclusion).every((r) => !r.core));
  check('the site is local, its distance is the CA-CB bond', site.local && site.site_distance > 1.3 && site.site_distance < 1.7,
    `${site.site_distance} Å`);
  check('neighbours inside the shell are local and those outside are not',
    result.residues.every((r) => r.local === (r.site_distance <= DEFAULTS.shell)));
  check('the summary names what changed', result.summary.sites[0].wild_type === 'PHE' && result.summary.sites[0].mutant === 'ALA');

  // Declared at the wrong place: 45 changed, 46 was named. The name check has to catch it.
  const wrong = compareMutant({ baseline: [parse(UBQ)], mutant: [parse(mutantText)], mutated: [{ chain: 'A', number: 46 }] });
  check('a residue that changed without being declared is left out, named, and warned about',
    wrong.pairing.mismatched.some((m) => m.label === 'A45' && m.baseline === 'PHE' && m.other === 'ALA')
    && !wrong.residues.some((r) => r.label === 'A45') && wrong.pairing.paired === 75
    && wrong.warnings.some((w) => /A45/.test(w) && /without being declared/.test(w)));
  check('and the verdict says some residues could not be compared', /1 of 76 baseline residues could not be compared/.test(wrong.verdict));
  check('a wild-type file passed as the mutant is flagged', /same residue as the wild type/.test(compareMutant({
    baseline: [parse(UBQ)], mutant: [parse(UBQ)], mutated: SITE }).verdict));
}

// A flipped ring is not a motion.
section('symmetric side chains');
{
  const wt = parse(UBQ);
  const tyr = wt.residues.find((r) => r.name === 'TYR' && r.kind === 1);
  const seq = tyr.seq;
  const at = new Map();
  for (const line of UBQ.split('\n')) if (isAtom(line)) { const r = recordOf(line); if (r.seq === seq) at.set(r.name, r); }
  const swap = { CD1: 'CD2', CD2: 'CD1', CE1: 'CE2', CE2: 'CE1' };
  const flipped = remap(UBQ, (r) => {
    if (r.seq !== seq || !swap[r.name]) return undefined;
    const o = at.get(swap[r.name]);
    return { x: o.x, y: o.y, z: o.z };
  });
  const raw = Math.sqrt(['CD1', 'CD2', 'CE1', 'CE2'].reduce((s, n) => {
    const a = at.get(n); const b = at.get(swap[n]);
    return s + (a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2;
  }, 0) / 4);
  const far = Math.max(...[...wt.residues].filter((r) => r.kind === 1 && r.seq !== seq).map((r) => r.seq));
  const result = compareMutant({ baseline: [wt], mutant: [parse(flipped)], mutated: [{ chain: 'A', number: far }] });
  const row = rowOf(result, `A${seq}`);
  check(`TYR ${seq} with its ring labels swapped is not a side-chain shift`, row.sidechain < 0.01,
    `${row.sidechain} Å; the labels alone differ by ${raw.toFixed(2)} Å rms on the four atoms`);
  check('CONTROL: the swap is a large shift when taken by atom name', raw > 1.0, `${raw.toFixed(2)} Å`);
}

/* ------------------------------------------------------ (f) numbering offsets */

section('numbering that does not match');
{
  const everything = throwsShift(() => compareMutant({
    baseline: [parse(UBQ)], mutant: [parse(renumber(toAlanine(UBQ, 45), 3))], mutated: SITE }));
  check('every residue renumbered by +3: refuses instead of reporting a tiny motion',
    everything && /not comparable/.test(everything.message), everything ? everything.message.slice(0, 100) : 'it returned a result');
  check('it says "not compared", counts what paired, and names the offset', everything
    && /"not compared", not "no motion"/.test(everything.message) && /\+3/.test(everything.message)
    && /of 76 residues by chain, number and name/.test(everything.message), everything ? everything.message.slice(150, 380) : '');
  const missingSite = throwsShift(() => compareMutant({
    baseline: [parse(UBQ)], mutant: [parse(renumber(UBQ, 100))], mutated: SITE }));
  check('a mutant that does not contain the mutated site names it', missingSite && /A45 is missing from mutant 1/.test(missingSite.message));

  const tail = compareMutant({ baseline: [parse(UBQ)], mutant: [parse(renumber(toAlanine(UBQ, 45), 2, 60))], mutated: SITE });
  check('the tail renumbered by +2: the rest is compared, and what was not is counted and named',
    tail.pairing.unpaired.baseline_count >= 17 && tail.pairing.paired < 60 && tail.pairing.paired > 40
    && tail.pairing.unpaired.mutant_count >= 2 && tail.pairing.unpaired.baseline.includes('A61'),
    `${tail.pairing.paired} of 76 paired, ${tail.pairing.unpaired.baseline_count} baseline residues unpaired`);
  check('and the verdict says how many could not be compared',
    /\d+ of 76 baseline residues could not be compared/.test(tail.verdict), tail.verdict.match(/\d+ of 76[^;]*/)?.[0]);
  check('and what is compared still reports ~0 motion, because the paired ones did not move',
    Math.max(...tail.residues.map((r) => r.ca)) < 0.05);

  // Insertion codes are part of the identity of a residue.
  const withCode = (text) => remap(text, (r) => (r.seq === 30 ? { ins: 'A' } : undefined));
  const coded = compareMutant({ baseline: [parse(withCode(UBQ))], mutant: [parse(withCode(toAlanine(UBQ, 45)))], mutated: [{ chain: 'A', number: 30, insertion: 'A' }] });
  check('an insertion code is part of the key, and the label carries it', coded.mutated[0].label === 'A30A'
    && rowOf(coded, 'A30A') && rowOf(coded, 'A30A').insertion === 'A');
  const lost = compareMutant({ baseline: [parse(withCode(UBQ))], mutant: [parse(toAlanine(UBQ, 45))], mutated: SITE });
  check('a residue with the code in one file and not the other does not pair', lost.pairing.unpaired.baseline.includes('A30A')
    && lost.pairing.unpaired.mutant.includes('A30'));
}

/* ----------------------------------------------------------- the reference */

section('a reference structure');
{
  const rand = prng(8);
  const second = remap(UBQ, (r) => {
    const v = unit(rand);
    return { x: r.x + 0.3 * v[0], y: r.y + 0.3 * v[1], z: r.z + 0.3 * v[2] };
  });
  const mutant = randomRigid(displace(toAlanine(UBQ, 45), [20, 21, 22, 23, 24], [2.5, 0, 0]), 4);
  const result = compareMutant({ baseline: [parse(UBQ), parse(second)], mutant: [parse(mutant)], mutated: SITE, reference: parse(UBQ, 'crystal.pdb') });
  const ref = result.reference;
  check('the reference reports each sample\'s distance to it', ref.baseline.length === 2 && ref.mutant.length === 1
    && ref.baseline[0].ca_rmsd < 0.01 && ref.baseline[1].ca_rmsd > 0.1 && ref.mutant[0].ca_rmsd > 0.1,
    `baseline ${ref.baseline.map((r) => r.ca_rmsd).join(', ')}; mutant ${ref.mutant[0].ca_rmsd}`);
  check('and says that this is the predictor\'s own error, not the effect of the substitution',
    /not the effect of the substitution/.test(ref.note) && ref.difference !== null);
  check('a reference changes none of the shifts', result.residues.every((r, i) => {
    const plain = compareMutant({ baseline: [parse(UBQ), parse(second)], mutant: [parse(mutant)], mutated: SITE });
    return r.ca === plain.residues[i].ca;
  }));
  const odd = compareMutant({ baseline: [parse(UBQ)], mutant: [parse(mutant)], mutated: SITE, reference: parse(renumber(UBQ, 7)) });
  check('a reference that does not pair is reported in place, and does not stop the comparison',
    odd.reference.baseline[0].error && odd.warnings.some((w) => /reference could not be paired/.test(w)));
}

/* --------------------------------------------------------------- refusals */

section('refusals');
check('no mutated site is refused by name', /mutated/.test(throwsShift(() => compareMutant({ baseline: [parse(UBQ)], mutant: [parse(UBQ)] }))?.message || ''));
check('a site that is not in the baseline is refused', /A999 is not a protein residue of baseline 1/.test(throwsShift(() => compareMutant({
  baseline: [parse(UBQ)], mutant: [parse(UBQ)], mutated: [{ chain: 'A', number: 999 }] }))?.message || ''));
check('an unknown option is refused rather than ignored', /unknown option `noise_kay`/.test(throwsShift(() => compareMutant({
  baseline: [parse(UBQ)], mutant: [parse(UBQ)], mutated: SITE }, { noise_kay: 3 }))?.message || ''));
check('something that is not a structure is refused', throwsShift(() => compareMutant({ baseline: ['text'], mutant: [parse(UBQ)], mutated: SITE })) !== null);
check('wild-type samples that disagree about the site are refused', /wild-type samples must all be the same sequence/.test(throwsShift(() => compareMutant({
  baseline: [parse(UBQ), parse(toAlanine(UBQ, 45))], mutant: [parse(UBQ)], mutated: SITE }))?.message || ''));
check('two different proteins have no rigid core, and it says so',
  /no rigid core|not comparable/.test(throwsShift(() => compareMutant({ baseline: [parse(UBQ)], mutant: [parse(CLL)], mutated: [{ chain: 'A', number: 45 }] }))?.message || ''));

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
