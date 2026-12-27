// Does the path go the way the protein actually goes?
//
//   node tools/validate_shifts.mjs
//   node tools/validate_shifts.mjs --endpoints 1omp:1anf
//
// Every other check in this feature measures the path against itself: bonds
// stay the right length, domains stay rigid, the ends are the two deposits.
// None of that can fail in an interesting way, because the path was built to
// satisfy it. This one can.
//
// The test. Adenylate kinase has thirty entries in the PDB at 95% identity or
// better, and they are not two states -- they are a scatter of states along the
// way between open and closed, deposited by different groups with different
// ligands over thirty years. So: take the two extremes as the endpoints, build
// the path between them, and ask of every OTHER deposit how close the path
// passes to it. A path that goes the way the protein goes passes near the
// structures the protein was caught in; one that does not, does not.
//
// Three numbers per structure, on exactly the same atoms and the same
// superposition, so they are comparable:
//
//   `screw`  the closest the rigid-domain path comes to it, over t in [0, 1]
//   `line`   the closest the straight-line path comes to it
//   `ends`   the closer of the two endpoints -- THE CONTROL, and the one that
//            matters. A path whose nearest point is no better than simply
//            picking the nearer endpoint has told you nothing about the middle,
//            however good its bond lengths are.
//
// What it cannot say. These are crystal structures of mutants, complexes and
// different space groups: some of the distance is the path being wrong and some
// is a lattice, a ligand or a substitution. It is a comparison between two
// paths over the same scatter, not an absolute accuracy. And a path passing
// near a deposited state is not evidence about free energy, order of events or
// timescale -- nothing here is a trajectory.
//
// Structures come from data/cache; download what is missing with
//   curl -o data/cache/4ake.cif https://files.rcsb.org/download/4AKE.cif

import { readFileSync, existsSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { matchChains, representativeChains } from '../web/src/core/align.js';
import { pairStructures } from '../web/src/core/morph.js';
import { findDomains } from '../web/src/core/domains.js';
import { buildTransition, frameAt } from '../web/src/core/transition.js';
import { kabschRotation } from '../web/src/core/landscape.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const cache = join(root, 'data/cache');

const args = process.argv.slice(2);
const asked = (flag, fallback) => {
  const at = args.indexOf(flag);
  return at >= 0 && args[at + 1] ? args[at + 1] : fallback;
};
const [OPEN, CLOSED] = asked('--endpoints', '4ake:1ank').split(':');
const STEPS = Number(asked('--steps', '51'));
const MIN_IDENTITY = 0.95;

function load(id) {
  const path = join(cache, `${id}.cif`);
  if (!existsSync(path)) return null;
  return parseStructure(readFileSync(path, 'utf8'), id);
}

/** Every cached structure that is the same protein as `reference`, except the endpoints. */
function ensemble(reference) {
  const out = [];
  for (const file of readdirSync(cache).sort()) {
    if (!file.endsWith('.cif')) continue;
    const id = file.slice(0, -4);
    if (id === OPEN || id === CLOSED) continue;
    let other;
    try {
      other = parseStructure(readFileSync(join(cache, file), 'utf8'), id);
    } catch { continue; }
    let matched;
    try {
      matched = matchChains(reference, other, { minIdentity: MIN_IDENTITY });
    } catch { continue; }
    if (!matched.chains.length) continue;
    // One copy, and enough of it: a 40-residue fragment of the same sequence is
    // the same protein and tells us nothing about a domain motion.
    const one = representativeChains(reference, matched);
    if (one.chains[0].aligned < 0.8 * one.chains[0].length_from) continue;
    out.push({ id, structure: other, matched: one });
  }
  return out;
}

/** Cα atom indices of `from`, keyed by the residue index they belong to. */
function alphaOf(structure, residueIndex) {
  const res = structure.residues[residueIndex];
  if (!res) return -1;
  const ca = res.ca;
  return ca === undefined || ca < 0 ? -1 : ca;
}

/**
 * RMSD of a frame against another structure, over named atom pairs, after the
 * best superposition of the two.
 *
 * Superposed because the third structure is in its own crystal frame and
 * nothing about the path is a claim about where in space the protein sits. The
 * same superposition is done for both paths and for the endpoints, so the
 * comparison is fair.
 */
function rmsdAfterFit(frame, other, pairs) {
  const moving = [];
  const fixed = [];
  for (const [a, b] of pairs) {
    moving.push([frame.x[a], frame.y[a], frame.z[a]]);
    fixed.push([other.x[b], other.y[b], other.z[b]]);
  }
  const { matrix } = kabschRotation(moving, fixed);
  const centre = (points) => {
    const c = [0, 0, 0];
    for (const p of points) { c[0] += p[0]; c[1] += p[1]; c[2] += p[2]; }
    return c.map((v) => v / points.length);
  };
  const mc = centre(moving);
  const fc = centre(fixed);
  let sum = 0;
  for (let i = 0; i < moving.length; i++) {
    const p = [moving[i][0] - mc[0], moving[i][1] - mc[1], moving[i][2] - mc[2]];
    const q = [
      matrix[0][0] * p[0] + matrix[0][1] * p[1] + matrix[0][2] * p[2] + fc[0],
      matrix[1][0] * p[0] + matrix[1][1] * p[1] + matrix[1][2] * p[2] + fc[1],
      matrix[2][0] * p[0] + matrix[2][1] * p[1] + matrix[2][2] * p[2] + fc[2],
    ];
    sum += (q[0] - fixed[i][0]) ** 2 + (q[1] - fixed[i][1]) ** 2 + (q[2] - fixed[i][2]) ** 2;
  }
  return Math.sqrt(sum / moving.length);
}

/**
 * The same comparison, asked about the part that moves.
 *
 * A superposition over every atom is dominated by the largest domain, so two
 * paths that swing a lobe differently through the middle can come out within
 * hundredths of each other -- which is what happened on the first run of this
 * file. The claim being tested is about the lobe, so: superpose the frame on
 * the OTHER structure over the core alone, then measure the moving domains
 * where they land, with no further fitting. That is the number that says
 * whether the lobe went round the right way.
 */
function lobeRmsd(frame, other, corePairs, lobePairs) {
  const moving = corePairs.map(([a]) => [frame.x[a], frame.y[a], frame.z[a]]);
  const fixed = corePairs.map(([, b]) => [other.x[b], other.y[b], other.z[b]]);
  const { matrix } = kabschRotation(moving, fixed);
  const centre = (points) => {
    const c = [0, 0, 0];
    for (const p of points) { c[0] += p[0]; c[1] += p[1]; c[2] += p[2]; }
    return c.map((v) => v / points.length);
  };
  const mc = centre(moving);
  const fc = centre(fixed);
  let sum = 0;
  for (const [a, b] of lobePairs) {
    const p = [frame.x[a] - mc[0], frame.y[a] - mc[1], frame.z[a] - mc[2]];
    const q = [
      matrix[0][0] * p[0] + matrix[0][1] * p[1] + matrix[0][2] * p[2] + fc[0],
      matrix[1][0] * p[0] + matrix[1][1] * p[1] + matrix[1][2] * p[2] + fc[1],
      matrix[2][0] * p[0] + matrix[2][1] * p[1] + matrix[2][2] * p[2] + fc[2],
    ];
    sum += (q[0] - other.x[b]) ** 2 + (q[1] - other.y[b]) ** 2 + (q[2] - other.z[b]) ** 2;
  }
  return Math.sqrt(sum / Math.max(1, lobePairs.length));
}

function nearestLobe(transition, other, corePairs, lobePairs, steps) {
  let best = Infinity;
  let at = 0;
  let frame = null;
  for (let i = 0; i < steps; i++) {
    const t = i / (steps - 1);
    frame = frameAt(transition, t, frame);
    const d = lobeRmsd(frame, other, corePairs, lobePairs);
    if (d < best) { best = d; at = t; }
  }
  return { rmsd: best, at };
}

function nearestOnPath(transition, other, pairs, steps) {
  let best = Infinity;
  let at = 0;
  let frame = null;
  for (let i = 0; i < steps; i++) {
    const t = i / (steps - 1);
    frame = frameAt(transition, t, frame);
    const d = rmsdAfterFit(frame, other, pairs);
    if (d < best) { best = d; at = t; }
  }
  return { rmsd: best, at };
}

/* ------------------------------------------------------------------ run */

const open = load(OPEN);
const closed = load(CLOSED);
if (!open || !closed) {
  console.log(`SKIP: ${OPEN}.cif or ${CLOSED}.cif is not in data/cache`);
  process.exit(0);
}

const matched = representativeChains(open, matchChains(open, closed));
const basePairing = pairStructures(open, closed, { pairs: matched.pairs });
const decomposition = findDomains(open, closed, basePairing);
const reference = decomposition.domains.find((d) => d.id === decomposition.reference);
const pairing = pairStructures(open, closed, {
  pairs: matched.pairs,
  on: reference ? reference.residues : null,
});

console.log(`${OPEN.toUpperCase()} -> ${CLOSED.toUpperCase()}: `
  + `${pairing.paired_residues} residues paired, ${decomposition.domains.length} domains, `
  + `${decomposition.motions.map((m) => `${m.rotation}\u00b0`).join(' and ')}`);

const paths = {};
for (const method of ['screw', 'linear']) {
  paths[method] = buildTransition(open, closed, pairing, decomposition, { method });
}

// Residue indices of `open` that are paired to `closed`, so the third structure
// is only ever measured on atoms the path actually carries.
const carried = new Set(pairing.residues.map((entry) => entry.index));
const coreResidues = new Set(reference ? reference.residues : []);
const lobeResidues = new Set();
for (const domain of decomposition.domains) {
  if (domain.id === decomposition.reference) continue;
  for (const index of domain.residues) lobeResidues.add(index);
}

const others = ensemble(open);
console.log(`${others.length} further deposits of this protein in data/cache, `
  + `at ${Math.round(MIN_IDENTITY * 100)}% identity or better\n`);

console.log('                 whole molecule, best fit        lobes, fitted on the core');
const header = ['entry', 'n', 'screw', 'line', 'ends', 'screw', 'at', 'line', 'at', 'ends'];
console.log(header.map((h, i) => (i ? h.padStart(9) : h.padEnd(8))).join(''));

const rows = [];
for (const entry of others) {
  // Three-way: a residue must be paired open->closed AND open->other.
  const pairs = [];
  for (const [i, j] of entry.matched.pairs) {
    if (!carried.has(i)) continue;
    const a = alphaOf(open, i);
    const b = alphaOf(entry.structure, j);
    if (a < 0 || b < 0) continue;
    pairs.push([a, b, i]);
  }
  if (pairs.length < 30) continue;

  const corePairs = pairs.filter(([, , index]) => coreResidues.has(index));
  const lobePairs = pairs.filter(([, , index]) => lobeResidues.has(index));
  if (corePairs.length < 20 || lobePairs.length < 10) continue;

  const screw = nearestOnPath(paths.screw, entry.structure, pairs, STEPS);
  const line = nearestOnPath(paths.linear, entry.structure, pairs, STEPS);
  const atOpen = rmsdAfterFit(frameAt(paths.screw, 0, null), entry.structure, pairs);
  const atClosed = rmsdAfterFit(frameAt(paths.screw, 1, null), entry.structure, pairs);
  const ends = Math.min(atOpen, atClosed);

  const screwLobe = nearestLobe(paths.screw, entry.structure, corePairs, lobePairs, STEPS);
  const lineLobe = nearestLobe(paths.linear, entry.structure, corePairs, lobePairs, STEPS);
  const endsLobe = Math.min(
    lobeRmsd(frameAt(paths.screw, 0, null), entry.structure, corePairs, lobePairs),
    lobeRmsd(frameAt(paths.screw, 1, null), entry.structure, corePairs, lobePairs)
  );

  const row = {
    id: entry.id, n: pairs.length,
    screw: screw.rmsd, line: line.rmsd, ends,
    screwLobe: screwLobe.rmsd, screwLobeAt: screwLobe.at,
    lineLobe: lineLobe.rmsd, lineLobeAt: lineLobe.at, endsLobe,
  };
  rows.push(row);
  const f = (v, d = 2) => v.toFixed(d).padStart(9);
  console.log(entry.id.toUpperCase().padEnd(8) + String(pairs.length).padStart(9)
    + f(row.screw) + f(row.line) + f(row.ends)
    + f(row.screwLobe) + f(row.screwLobeAt) + f(row.lineLobe) + f(row.lineLobeAt)
    + f(row.endsLobe));
}

if (!rows.length) {
  console.log('\nnothing to compare against.');
  process.exit(0);
}

const median = (values) => {
  const sorted = [...values].sort((a, b) => a - b);
  const middle = sorted.length >> 1;
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
};
const betterThanLine = rows.filter((r) => r.screw < r.line - 1e-6).length;
const sameAsLine = rows.filter((r) => Math.abs(r.screw - r.line) <= 1e-6).length;
const betterThanEnds = rows.filter((r) => r.screw < r.ends - 1e-6).length;
const lobeWins = rows.filter((r) => r.screwLobe < r.lineLobe - 0.01).length;
const lobeLosses = rows.filter((r) => r.screwLobe > r.lineLobe + 0.01).length;
const middling = rows.filter((r) => r.screwLobeAt > 0.1 && r.screwLobeAt < 0.9);

console.log(`\n${rows.length} structures compared.`);
console.log(`The rigid-domain path passes closer than the straight line for `
  + `${betterThanLine}, the same for ${sameAsLine}, further for `
  + `${rows.length - betterThanLine - sameAsLine}. Median closest approach `
  + `${median(rows.map((r) => r.screw)).toFixed(2)} A against `
  + `${median(rows.map((r) => r.line)).toFixed(2)} A.`);
console.log(`Against the control -- the nearer of the two endpoints -- the path is closer for `
  + `${betterThanEnds} of ${rows.length} (median ${median(rows.map((r) => r.ends)).toFixed(2)} A `
  + `at the endpoints). Where it is not, the deposit sits at one end of the path and the middle `
  + `of the path was never the question for it.`);
console.log(`On the lobes, fitted on the core: the rigid-domain path is closer for ${lobeWins}, `
  + `the straight line for ${lobeLosses}, within 0.01 A for `
  + `${rows.length - lobeWins - lobeLosses}. Median `
  + `${median(rows.map((r) => r.screwLobe)).toFixed(2)} A against `
  + `${median(rows.map((r) => r.lineLobe)).toFixed(2)} A.`);
console.log(`${middling.length} of ${rows.length} deposits sit in the MIDDLE of the path `
  + `(closest approach at t between 0.1 and 0.9), which is the only place the two paths differ. `
  + `${middling.length < 3 ? 'With this few, this ensemble cannot tell the two paths apart, and '
    + 'says so rather than claiming a win: the deposits are at the ends.'
    : `Over those: ${median(middling.map((r) => r.screwLobe)).toFixed(2)} A against `
      + `${median(middling.map((r) => r.lineLobe)).toFixed(2)} A.`}`);
console.log('\nA closest approach is not a trajectory: this says the path goes through the '
  + 'region these structures occupy, not that the protein passes through these conformations '
  + 'in this order or at any rate.');
