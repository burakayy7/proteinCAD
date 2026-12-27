// What moved between a wild-type prediction and a mutant prediction, and whether
// it is more than the predictor's own sampling noise.
//
// Predicting one substitution is a measurement with a large instrument error,
// and almost all of this file is about not mistaking that error for the answer.
//
//   **Do not compare to the crystal.** Boltz-1 and ESMFold move very little for
//   one substitution, and two predictions of the *same* sequence differ from each
//   other too: every sample is different. A mutant prediction set against the
//   crystal structure measures how far the predictor is from the crystal, which
//   is the same number with or without the mutation. The honest control is a
//   wild-type prediction made the same way (same engine, same settings, same
//   seeds), and the honest unit is how far the mutant is from *it*, next to how
//   far two wild-type samples are from each other.
//
//   **Pair them.** Residue by residue, by chain, number and insertion code, and
//   the names must agree everywhere except at the positions that were mutated.
//   The quiet failure is the one `morph.js` warns about: two files numbered
//   differently pair almost nothing and report a tiny motion, which reads as "it
//   barely moves" when it means "these were not compared". Below half paired this
//   refuses, and says what the numbering looks like; above it, what could not be
//   paired is counted and named.
//
//   **Superpose on what held still, found robustly.** The same lesson as
//   `compare_states`: without a superposition the rigid-body offset is counted as
//   motion. But a plain least-squares fit is dragged by the very residues being
//   measured -- a loop that moves 5 Å pulls the whole fit toward it and every
//   residue that did not move then reports some of that motion. So the core is
//   found by a seeded search on Cα: fit short windows of consecutive residues,
//   grow each by refitting on what lies within a cutoff, keep the one that
//   explains the most residues (`robustSuperpose`). A plainer trim-from-the-whole
//   version was tried first and kept a third of a protein moving as one domain in
//   the core. The mutated residue and everything near it are never in the core,
//   because they are what is being asked about.
//
//   **Say how big noise is.** With two or more wild-type samples the spread
//   between them, residue by residue, is the floor. With one sample each there is
//   no floor and the verdict says so in words, and what it lists as moved is an
//   uncalibrated line, not a finding.
//
// A shift in a prediction is not a change in stability, binding or function, and
// the absence of one is not evidence that the substitution does nothing. The
// verdict says that every time, because the number alone never does.
//
// Pure arithmetic, no three.js: it runs in the browser, in node under
// tools/check_shift.mjs, and is mirrored by proteincad/shift.py, which returns the
// same keys and the same numbers.

import { Kind } from './structure.js';
import { kabschRotation } from './landscape.js';

export class ShiftError extends Error {}

/** Every convention in one place; they are echoed back in `thresholds`. */
export const DEFAULTS = Object.freeze({
  shell: 8.0,                       // Å from the site's CB to a residue's Cα: `local`
  core_exclusion: 8.0,              // Å around the site that is never in the core
  core_cutoff_floor: 1.0,           // Å: a Cα this close to the fit is core whatever the rms
  core_cutoff_k: 2.5,               // × the core's rms: how far out a Cα may sit and stay
  core_max_iterations: 50,
  min_core: 6,                      // residues needed to fix a rotation at all
  min_core_fraction: 0.3,           // of the candidates; fewer and there is no rigid core
  min_paired: 8,
  min_paired_fraction: 0.5,         // of the smaller structure; fewer and it is not comparable
  min_run: 3,                       // a run of paired residues shorter than this, next to unpaired ones, is not trusted
  noise_k: 2.0,                     // floor = k × spread × sqrt(1/n_base + 1/n_mutant)
  noise_min: 0.5,                   // Å: no floor is lower than this
  uncalibrated_shift: 1.0,          // Å: the line used for `moved` when there is no noise estimate
  uncalibrated_sidechain_shift: 2.0,
  scale_max: 3.0,                   // Å: where the paint scale tops out (absolute, not normalised)
  identical_shift: 0.05,            // Å: under this the two are the same structure
});

export const LIMITS = 'a predicted shift is not a change in stability, binding or function; '
  + 'no shift is what most single substitutions give and none is not evidence of no effect; '
  + 'a shift beyond noise is a prediction to check, not a finding';

const BACKBONE = new Set(['N', 'CA', 'C', 'O', 'OXT']);

// Atoms a side chain cannot tell apart by name: a flipped ring or carboxylate
// is the same structure, and scoring it as a 4 Å move would be an artefact of
// the labels. Each group is swapped as a whole when that fits better.
const SYMMETRIC = {
  ASP: [[['OD1', 'OD2']]],
  GLU: [[['OE1', 'OE2']]],
  PHE: [[['CD1', 'CD2'], ['CE1', 'CE2']]],
  TYR: [[['CD1', 'CD2'], ['CE1', 'CE2']]],
  LEU: [[['CD1', 'CD2']]],
  VAL: [[['CG1', 'CG2']]],
  ARG: [[['NH1', 'NH2']]],
};

/* ------------------------------------------------------------------ the table */

/**
 * The protein residues of a structure with the heavy atoms of each, keyed the
 * way they are paired. Hydrogens are left out: predictions mostly have none and
 * crystals sometimes do, and a comparison that depends on which was fed in is
 * not a comparison.
 */
function tableOf(structure, role) {
  if (!structure || !Array.isArray(structure.residues) || !structure.x) {
    throw new ShiftError(`${role} is not a structure (parse the file first)`);
  }
  const entries = [];
  const byKey = new Map();
  let withoutCa = 0;
  let duplicates = 0;
  for (let i = 0; i < structure.residues.length; i++) {
    const res = structure.residues[i];
    if (res.kind !== Kind.PROTEIN) continue;
    const chain = structure.chains[res.chainIndex];
    const chainId = chain ? chain.id : '?';
    const insertion = String(res.insCode || '').trim();
    const atoms = new Map();
    for (let a = res.start; a <= res.end; a++) {
      if (structure.element[a] === 1) continue;
      const name = structure.atomName[a];
      if (!atoms.has(name)) atoms.set(name, [structure.x[a], structure.y[a], structure.z[a]]);
    }
    if (!atoms.has('CA')) { withoutCa++; continue; }
    const key = `${chainId}|${res.seq}|${insertion}`;
    if (byKey.has(key)) { duplicates++; continue; }
    const entry = {
      key, chain: chainId, number: res.seq, insertion, name: res.name, index: i, atoms,
      label: `${chainId}${res.seq}${insertion}`,
    };
    byKey.set(key, entry);
    entries.push(entry);
  }
  return { role, entries, byKey, withoutCa, duplicates, residueCount: structure.residues.length };
}

/* ------------------------------------------------------------------ the maths */

const dist = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);

function centroidOf(points) {
  const out = [0, 0, 0];
  for (const p of points) { out[0] += p[0]; out[1] += p[1]; out[2] += p[2]; }
  const n = Math.max(1, points.length);
  return [out[0] / n, out[1] / n, out[2] / n];
}

function median(values) {
  if (!values.length) return 0;
  const sorted = values.slice().sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function round(value, digits) {
  if (value === null || value === undefined) return null;
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}

/** Rounded half up, then printed: the same digits as proteincad/shift.py prints. */
function fixed(value, digits) {
  return round(value, digits).toFixed(digits);
}

function applyTransform({ matrix, fromCentre, toCentre }, p) {
  const px = p[0] - fromCentre[0];
  const py = p[1] - fromCentre[1];
  const pz = p[2] - fromCentre[2];
  return [
    matrix[0][0] * px + matrix[0][1] * py + matrix[0][2] * pz + toCentre[0],
    matrix[1][0] * px + matrix[1][1] * py + matrix[1][2] * pz + toCentre[1],
    matrix[2][0] * px + matrix[2][1] * py + matrix[2][2] * pz + toCentre[2],
  ];
}

/** Least-squares superposition of `moving` onto `fixed` over the listed indices. */
function fitOn(moving, fixed, indices) {
  const m = indices.map((i) => moving[i]);
  const f = indices.map((i) => fixed[i]);
  const { matrix, angle } = kabschRotation(m, f);
  return { matrix, fromCentre: centroidOf(m), toCentre: centroidOf(f), angle };
}

/** Window lengths for the seeds of the robust fit, in candidate residues. */
const SEED_LENGTHS = [4, 8, 16, 32, 64];

/**
 * Superpose `moving` on `fixed` using only the points that agree. Exported
 * because the check shows plain Kabsch failing where this does not, and that
 * comparison needs the same inputs.
 *
 * `candidates` are the indices allowed in the core. A first attempt that threw out
 * the worse half and trimmed from there was wrong for a third of the residues
 * moving together (a domain): the first, compromise fit puts residues of both
 * kinds near it, the trimmed set is a mixture, and a cutoff proportional to its
 * rms then keeps everything. So this is the search `tmScore` in morph.js makes,
 * seeded the same way: fit short windows of consecutive candidates (a rigid domain
 * is contiguous, so some window lies wholly inside the part that held still), grow
 * each by refitting on what lies within `core_cutoff_floor` of it, and keep the
 * seed that ends with the most residues in agreement. The plain fit on everything,
 * trimmed to the better half, is the first seed. Only then does the cutoff relax,
 * to `max(core_cutoff_floor, core_cutoff_k × rms)` of the winning set, until the
 * set stops changing -- so a noisy but genuine core is not cut to the floor.
 */
export function robustSuperpose(moving, fixed, candidates, options = {}) {
  const th = { ...DEFAULTS, ...options };
  const residual = (transform) => candidates.map((i) => dist(applyTransform(transform, moving[i]), fixed[i]));
  const sameSet = (a, b) => a.length === b.length && a.every((v, k) => v === b[k]);

  // Stage one: seeds, each grown to the residues within the floor of its own fit.
  const seeds = [{ start: candidates, trimmed: true }];
  for (const length of SEED_LENGTHS) {
    if (length > candidates.length) break;
    const stride = Math.max(1, length >> 1);
    for (let at = 0; at + length <= candidates.length; at += stride) {
      seeds.push({ start: candidates.slice(at, at + length), trimmed: false });
    }
  }
  let best = null;
  for (const seed of seeds) {
    let set = seed.start;
    for (let pass = 0; pass < 10; pass++) {
      const d = residual(fitOn(moving, fixed, set));
      const cut = pass === 0 && seed.trimmed ? Math.max(th.core_cutoff_floor, median(d)) : th.core_cutoff_floor;
      const next = candidates.filter((_, j) => d[j] <= cut);
      if (next.length < th.min_core || sameSet(next, set)) break;
      set = next;
    }
    if (set.length < th.min_core) continue;
    const transform = fitOn(moving, fixed, set);
    let sum = 0;
    for (const i of set) sum += dist(applyTransform(transform, moving[i]), fixed[i]) ** 2;
    const rms = Math.sqrt(sum / set.length);
    if (!best || set.length > best.set.length || (set.length === best.set.length && rms < best.rms)) {
      best = { set, rms };
    }
    if (set.length === candidates.length) break;     // nothing to beat
  }
  if (!best) best = { set: candidates.slice(), rms: 0 };

  // Stage two: let the cutoff follow the winner's own scatter.
  let inliers = best.set;
  const seen = new Set([inliers.join(',')]);
  let converged = false;
  let iterations = 0;
  let cutoff = th.core_cutoff_floor;
  for (let pass = 0; pass < th.core_max_iterations; pass++) {
    iterations = pass + 1;
    const transform = fitOn(moving, fixed, inliers);
    const d = residual(transform);
    const inSet = new Set(inliers);
    let sum = 0;
    let n = 0;
    candidates.forEach((i, j) => { if (inSet.has(i)) { sum += d[j] * d[j]; n++; } });
    cutoff = Math.max(th.core_cutoff_floor, th.core_cutoff_k * Math.sqrt(sum / Math.max(1, n)));
    const next = candidates.filter((_, j) => d[j] <= cutoff);
    if (next.length < th.min_core) break;
    if (sameSet(next, inliers)) { converged = true; break; }
    const key = next.join(',');
    if (seen.has(key)) break;          // a cycle between two sets: stop on the current one
    seen.add(key);
    inliers = next;
  }
  const transform = fitOn(moving, fixed, inliers);
  let sum = 0;
  for (const i of inliers) sum += dist(applyTransform(transform, moving[i]), fixed[i]) ** 2;
  return {
    inliers, transform, cutoff, iterations, converged, seeds: seeds.length,
    rms: Math.sqrt(sum / Math.max(1, inliers.length)),
  };
}

/* -------------------------------------------------------------------- pairing */

function pairAgainst(base, other, mutatedKeys, minRun) {
  const partner = new Map();       // base key -> entry of `other`
  const missing = [];
  const mismatched = [];
  for (const entry of base.entries) {
    const found = other.byKey.get(entry.key);
    if (!found) { missing.push(entry.label); continue; }
    if (found.name !== entry.name && !mutatedKeys.has(entry.key)) {
      mismatched.push({ label: entry.label, baseline: entry.name, other: found.name });
      continue;
    }
    partner.set(entry.key, found);
  }
  // A name can agree by chance. Inside a stretch whose numbering does not match, a
  // residue (or two) whose name happens to agree is paired with the wrong partner and
  // reports a large "motion". So a short run of paired residues that sits next to
  // dropped ones is not trusted either: it is dropped, and named.
  const isolated = [];
  let segment = [];
  const finish = () => {
    let i = 0;
    while (i < segment.length) {
      if (!partner.has(segment[i].key)) { i++; continue; }
      let j = i;
      while (j + 1 < segment.length && partner.has(segment[j + 1].key)) j++;
      const nextToDropped = i > 0 || j < segment.length - 1;
      if (nextToDropped && j - i + 1 < minRun) for (let k = i; k <= j; k++) isolated.push(segment[k]);
      i = j + 1;
    }
    segment = [];
  };
  for (const entry of base.entries) {
    const last = segment[segment.length - 1];
    if (last && (last.chain !== entry.chain || entry.number - last.number > 1 || entry.number < last.number)) finish();
    segment.push(entry);
  }
  finish();
  for (const entry of isolated) partner.delete(entry.key);
  const extra = [];
  for (const entry of other.entries) {
    if (!base.byKey.has(entry.key)) extra.push(entry.label);
  }
  return { partner, missing, mismatched, extra, isolated: isolated.map((e) => e.label) };
}

/** Does the second numbering fit the first better with an offset? Said in words. */
function offsetHint(base, other) {
  const names = new Map();
  for (const e of other.entries) if (!e.insertion) names.set(`${e.chain}|${e.number}`, e.name);
  let atZero = 0;
  for (const e of base.entries) if (names.get(`${e.chain}|${e.number}`) === e.name) atZero++;
  let best = { offset: 0, agree: atZero };
  for (let offset = -60; offset <= 60; offset++) {
    if (!offset) continue;
    let agree = 0;
    for (const e of base.entries) {
      if (!e.insertion && names.get(`${e.chain}|${e.number + offset}`) === e.name) agree++;
    }
    if (agree > best.agree) best = { offset, agree };
  }
  if (best.offset && best.agree >= Math.max(5, 0.5 * Math.min(base.entries.length, other.entries.length))
      && best.agree > 2 * atZero) {
    const sign = best.offset > 0 ? '+' : '';
    return `the numbering looks shifted: ${best.agree} residue names agree if the second structure's `
      + `numbers are taken ${sign}${best.offset}, against ${atZero} as numbered`;
  }
  return '';
}

/* ----------------------------------------------------------------- side chains */

/** `atoms` of `other`, with any symmetric group swapped that fits `ref` better. */
function alignSymmetric(ref, other, residueName) {
  const groups = SYMMETRIC[residueName];
  if (!groups) return other;
  let out = other;
  for (const group of groups) {
    const names = group.flat();
    if (!names.every((n) => ref.has(n) && out.has(n))) continue;
    let straight = 0;
    let crossed = 0;
    for (const [a, b] of group) {
      straight += dist(ref.get(a), out.get(a)) ** 2 + dist(ref.get(b), out.get(b)) ** 2;
      crossed += dist(ref.get(a), out.get(b)) ** 2 + dist(ref.get(b), out.get(a)) ** 2;
    }
    if (crossed < straight) {
      out = new Map(out);
      for (const [a, b] of group) { out.set(a, other.get(b)); out.set(b, other.get(a)); }
    }
  }
  return out;
}

function sidechainNames(atomsA, atomsB) {
  const out = [];
  for (const name of atomsA.keys()) {
    if (!BACKBONE.has(name) && atomsB.has(name)) out.push(name);
  }
  return out;
}

/** Root-mean-square distance over the side-chain atoms both have, or null. */
function sidechainRms(atomsA, atomsB, residueName) {
  const b = alignSymmetric(atomsA, atomsB, residueName);
  const names = sidechainNames(atomsA, b);
  if (!names.length) return { rms: null, atoms: 0 };
  let sum = 0;
  for (const n of names) sum += dist(atomsA.get(n), b.get(n)) ** 2;
  return { rms: Math.sqrt(sum / names.length), atoms: names.length };
}

/** Per-atom mean of several atom maps, over the atoms every one of them has. */
function meanAtoms(members, residueName) {
  const ref = members[0];
  if (members.length === 1) return ref;
  const aligned = [ref, ...members.slice(1).map((m) => alignSymmetric(ref, m, residueName))];
  const out = new Map();
  for (const name of ref.keys()) {
    if (!aligned.every((m) => m.has(name))) continue;
    const sum = [0, 0, 0];
    for (const m of aligned) { const p = m.get(name); sum[0] += p[0]; sum[1] += p[1]; sum[2] += p[2]; }
    out.set(name, [sum[0] / aligned.length, sum[1] / aligned.length, sum[2] / aligned.length]);
  }
  return out;
}

/**
 * Spread of the baseline samples around their mean at one residue: the 3-D
 * standard deviation of Cα, and the pooled one over the side-chain atoms all
 * samples have. (n - 1) in the denominator.
 */
function spreadOf(members, residueName) {
  const n = members.length;
  const ref = members[0];
  const aligned = [ref, ...members.slice(1).map((m) => alignSymmetric(ref, m, residueName))];
  const ca = aligned.map((m) => m.get('CA'));
  const mean = centroidOf(ca);
  let sum = 0;
  for (const p of ca) sum += dist(p, mean) ** 2;
  const caSpread = Math.sqrt(sum / (n - 1));

  let scSum = 0;
  let scAtoms = 0;
  for (const name of ref.keys()) {
    if (BACKBONE.has(name) || !aligned.every((m) => m.has(name))) continue;
    const points = aligned.map((m) => m.get(name));
    const centre = centroidOf(points);
    for (const p of points) scSum += dist(p, centre) ** 2;
    scAtoms++;
  }
  return { ca: caSpread, sidechain: scAtoms ? Math.sqrt(scSum / (scAtoms * (n - 1))) : null };
}

/* ------------------------------------------------------------------ the answer */

function resolveOptions(options) {
  const th = { ...DEFAULTS };
  for (const [key, value] of Object.entries(options || {})) {
    if (!(key in DEFAULTS)) throw new ShiftError(`unknown option \`${key}\`; the conventions are ${Object.keys(DEFAULTS).join(', ')}`);
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
      throw new ShiftError(`option \`${key}\` must be a non-negative number, got ${JSON.stringify(value)}`);
    }
    th[key] = value;
  }
  return th;
}

function asList(value, role) {
  const list = Array.isArray(value) ? value : (value ? [value] : []);
  if (!list.length) throw new ShiftError(`\`${role}\` needs at least one structure`);
  return list;
}

function normaliseSites(mutated, base) {
  const list = Array.isArray(mutated) ? mutated : (mutated ? [mutated] : []);
  if (!list.length) {
    throw new ShiftError('`mutated` names the residue(s) that changed, as {chain, number, insertion}: '
      + 'without it nothing can be measured against the site and the name check has no exception');
  }
  const chains = new Set(base.entries.map((e) => e.chain));
  return list.map((site) => {
    let chain = site && site.chain !== undefined && site.chain !== null ? String(site.chain).trim() : '';
    if (!chain && chains.size === 1) chain = [...chains][0];
    const number = Number(site && site.number);
    if (!chain || !Number.isInteger(number)) {
      throw new ShiftError(`a mutated site needs a chain and an integer number, got ${JSON.stringify(site)}`);
    }
    const insertion = String((site && site.insertion) || '').trim();
    return { chain, number, insertion, key: `${chain}|${number}|${insertion}`, label: `${chain}${number}${insertion}` };
  });
}

/**
 * Compare the mutant prediction(s) to wild-type prediction(s) made the same way.
 *
 * `request` is `{baseline: [structure...], mutant: [structure...], mutated:
 * [{chain, number, insertion}], reference?: structure}`; structures are parsed
 * `Structure`s. The first of each list is taken as the best (top-ranked) sample.
 * Options are the conventions in `DEFAULTS`, by the same names.
 */
export function compareMutant(request, options = {}) {
  const th = resolveOptions(options);
  const baselineSamples = asList(request && request.baseline, 'baseline');
  const mutantSamples = asList(request && request.mutant, 'mutant');
  const nB = baselineSamples.length;
  const nM = mutantSamples.length;

  const baseTables = baselineSamples.map((s, i) => tableOf(s, `baseline ${i + 1}`));
  const mutTables = mutantSamples.map((s, i) => tableOf(s, `mutant ${i + 1}`));
  const base0 = baseTables[0];
  if (base0.entries.length < th.min_paired) {
    throw new ShiftError(`baseline 1 has only ${base0.entries.length} protein residues with a Cα`);
  }
  const sites = normaliseSites(request.mutated, base0);
  const siteKeys = new Set(sites.map((s) => s.key));
  const warnings = [];

  // ---- the sites exist, and say what changed
  const siteInfo = [];
  for (const site of sites) {
    const wt = base0.byKey.get(site.key);
    if (!wt) {
      throw new ShiftError(`the mutated site ${site.label} is not a protein residue of baseline 1: `
        + 'check the chain and numbering (the mutant file is not at fault until this is right)');
    }
    for (const t of baseTables.slice(1)) {
      const other = t.byKey.get(site.key);
      if (!other) throw new ShiftError(`the mutated site ${site.label} is missing from ${t.role}`);
      if (other.name !== wt.name) {
        throw new ShiftError(`${t.role} has ${other.name} at ${site.label} but baseline 1 has ${wt.name}: `
          + 'the wild-type samples must all be the same sequence');
      }
    }
    let mutantName = null;
    for (const t of mutTables) {
      const other = t.byKey.get(site.key);
      if (!other) {
        throw new ShiftError(`the mutated site ${site.label} is missing from ${t.role}: `
          + `it has ${t.entries.length} residues, so it is numbered differently or is not this protein`);
      }
      if (mutantName === null) mutantName = other.name;
      else if (other.name !== mutantName) {
        throw new ShiftError(`${t.role} has ${other.name} at ${site.label} but mutant 1 has ${mutantName}: `
          + 'the mutant samples must all be the same sequence');
      }
    }
    if (mutantName === wt.name) {
      warnings.push(`${site.label} is ${wt.name} in both the baseline and the mutant: that is not a `
        + 'substitution, so the mutant file may be the wild type');
    }
    siteInfo.push({ ...site, wild_type: wt.name, mutant: mutantName, changed: mutantName !== wt.name });
  }

  // ---- pair every other structure against baseline 1
  const others = [...baseTables.slice(1), ...mutTables];
  const pairings = others.map((t) => ({ table: t, ...pairAgainst(base0, t, siteKeys, th.min_run) }));
  const perStructure = [];
  for (const p of pairings) {
    const paired = p.partner.size;
    perStructure.push({
      structure: p.table.role, residues: p.table.entries.length, paired,
      missing: p.missing.length, mismatched: p.mismatched.length, isolated: p.isolated.length,
    });
    const smaller = Math.min(base0.entries.length, p.table.entries.length);
    const need = Math.max(th.min_paired, Math.ceil(th.min_paired_fraction * smaller));
    if (paired < need) {
      const hint = offsetHint(base0, p.table);
      throw new ShiftError(`not comparable: ${p.table.role} pairs with baseline 1 on only ${paired} of `
        + `${base0.entries.length} residues by chain, number and name (${p.missing.length} are absent `
        + `from it, ${p.mismatched.length} have a different name; at least ${need} are needed). `
        + `This is "not compared", not "no motion".${hint ? ` ${hint[0].toUpperCase()}${hint.slice(1)}.` : ''}`);
    }
  }

  const paired = base0.entries.filter((e) => pairings.every((p) => p.partner.has(e.key)));
  const pairedKeys = new Set(paired.map((e) => e.key));
  for (const site of sites) {
    if (!pairedKeys.has(site.key)) {
      throw new ShiftError(`the mutated site ${site.label} sits in a run of fewer than ${th.min_run} paired residues `
        + 'among ones that did not pair: the numbering around it does not match between the structures, '
        + 'so nothing near it can be compared');
    }
  }
  const dropped = base0.entries.filter((e) => !pairedKeys.has(e.key));
  const mismatched = [];
  for (const p of pairings) {
    for (const m of p.mismatched) {
      if (!mismatched.some((x) => x.label === m.label)) mismatched.push({ ...m, structure: p.table.role });
    }
  }
  const isolated = [...new Set(pairings.flatMap((p) => p.isolated))];
  const mutant0 = mutTables[0];
  const extraMutant = pairings[baseTables.length - 1].extra;
  if (mismatched.length >= 3) {
    const hint = offsetHint(base0, mutant0);
    warnings.push(`${mismatched.length} residues have a different name in the mutant at positions that `
      + `were not declared mutated, and were left out${hint ? `; ${hint}` : ''}`);
  }
  if (isolated.length) {
    warnings.push(`${isolated.length} residue${isolated.length === 1 ? '' : 's'} (${isolated.slice(0, 6).join(', ')}) `
      + `paired by name but in a run shorter than ${th.min_run} among residues that did not, which is how a `
      + 'numbering mismatch pairs the wrong partners by chance, and were left out');
  }
  if (mismatched.length && mismatched.length < 3) {
    warnings.push(`${mismatched.map((m) => `${m.label} (${m.baseline} -> ${m.other})`).join(', ')} changed `
      + 'name without being declared mutated, and was left out: if that is a second substitution, list it');
  }

  // ---- where the site is, and who is near it
  const siteRefs = sites.map((s) => {
    const atoms = base0.byKey.get(s.key).atoms;
    return atoms.get('CB') || atoms.get('CA');
  });
  const siteDistance = paired.map((e) => {
    const ca = e.atoms.get('CA');
    return Math.min(...siteRefs.map((r) => dist(ca, r)));
  });

  // ---- the core: robust fit of every other structure on baseline 1, intersected
  const fixed = paired.map((e) => e.atoms.get('CA'));
  const candidates = [];
  paired.forEach((e, i) => { if (!siteKeys.has(e.key) && siteDistance[i] >= th.core_exclusion) candidates.push(i); });
  if (candidates.length < th.min_core) {
    throw new ShiftError(`only ${candidates.length} residues are left for a core after leaving out those within `
      + `${th.core_exclusion} Å of the site (${paired.length} paired): the protein is too small for this `
      + 'comparison, or too little of it paired');
  }
  const movingOf = (t) => paired.map((e) => pairings.find((p) => p.table === t).partner.get(e.key).atoms.get('CA'));
  const trials = others.map((t) => robustSuperpose(movingOf(t), fixed, candidates, th));
  const kept = trials.map((r) => new Set(r.inliers));
  const core = candidates.filter((i) => kept.every((set) => set.has(i)));
  if (core.length < th.min_core || core.length < th.min_core_fraction * candidates.length) {
    throw new ShiftError(`no rigid core: only ${core.length} of ${candidates.length} candidate residues stay within `
      + `${th.core_cutoff_floor} Å (or ${th.core_cutoff_k}× their rms) of one superposition in every comparison. `
      + 'The structures differ in overall shape, or are not the same protein, so a per-residue shift '
      + 'against a common frame would not mean anything');
  }
  const coreSet = new Set(core);
  const fits = [];
  const transforms = new Map();
  others.forEach((t, k) => {
    const transform = fitOn(movingOf(t), fixed, core);
    transforms.set(t, transform);
    let sum = 0;
    const m = movingOf(t);
    for (const i of core) sum += dist(applyTransform(transform, m[i]), fixed[i]) ** 2;
    fits.push({
      structure: t.role, core_rmsd: round(Math.sqrt(sum / core.length), 3),
      rotation: round(transform.angle, 2), cutoff: round(trials[k].cutoff, 3),
      iterations: trials[k].iterations, converged: trials[k].converged,
    });
  });
  const mutantFit = fits[baseTables.length - 1];
  const coreRejected = candidates.filter((i) => !coreSet.has(i)).map((i) => paired[i].label);
  const coreFraction = core.length / candidates.length;
  if (coreFraction < 0.6) {
    warnings.push(`only ${fixed(100 * coreFraction, 0)}% of the candidate residues form the rigid core: a `
      + 'large part of the protein differs in shape between the structures, and what is called moved is '
      + 'relative to the smaller, tighter part');
  }

  // ---- every structure's atoms, in baseline 1's frame
  const framed = (t) => {
    if (t === base0) return paired.map((e) => e.atoms);
    const transform = transforms.get(t);
    const partner = pairings.find((p) => p.table === t).partner;
    return paired.map((e) => {
      const out = new Map();
      for (const [name, p] of partner.get(e.key).atoms) out.set(name, applyTransform(transform, p));
      return out;
    });
  };
  const baseFrames = baseTables.map(framed);
  const mutFrames = mutTables.map(framed);

  // ---- noise: the spread of the baseline samples
  const calibrated = nB >= 2;
  let spreadCa = null;
  let spreadSc = null;
  let poolCa = null;
  let poolSc = null;
  if (calibrated) {
    spreadCa = [];
    spreadSc = [];
    paired.forEach((e, i) => {
      const s = spreadOf(baseFrames.map((f) => f[i]), e.name);
      spreadCa.push(s.ca);
      spreadSc.push(s.sidechain);
    });
    poolCa = median(spreadCa);
    const scs = spreadSc.filter((v) => v !== null);
    poolSc = scs.length ? median(scs) : 0;
  }
  const floorFor = (spread, pool, nb, nm, min) => {
    if (spread === null || spread === undefined) return null;
    const sigma = Math.max(spread, pool);
    return Math.max(th.noise_k * sigma * Math.sqrt(1 / nb + 1 / nm), min);
  };

  // ---- the comparisons
  const meanB = paired.map((e, i) => meanAtoms(baseFrames.map((f) => f[i]), e.name));
  const meanM = paired.map((e, i) => meanAtoms(mutFrames.map((f) => f[i]), mutTables[0].byKey.get(e.key).name));
  const balanced = nB >= 2 && nM >= 2;
  const haveMean = nB >= 2 || nM >= 2;
  const basis = balanced ? 'mean_vs_mean' : 'best_vs_best';
  const compare = (a, b, e, mutatedHere) => {
    const ca = dist(a.get('CA'), b.get('CA'));
    if (mutatedHere) {
      const shared = sidechainRms(a, b, e.name);
      return { ca, sidechain: null, sidechain_shared: shared.rms, atoms: shared.atoms };
    }
    const sc = sidechainRms(a, b, e.name);
    return { ca, sidechain: sc.rms, sidechain_shared: null, atoms: sc.atoms };
  };

  const rows = [];
  paired.forEach((e, i) => {
    const mutatedHere = siteKeys.has(e.key);
    const partnerName = mutTables[0].byKey.get(e.key).name;
    const best = compare(baseFrames[0][i], mutFrames[0][i], e, mutatedHere && partnerName !== e.name);
    const mean = haveMean ? compare(meanB[i], meanM[i], e, mutatedHere && partnerName !== e.name) : null;
    const primary = basis === 'mean_vs_mean' ? mean : best;
    const nb = basis === 'mean_vs_mean' ? nB : 1;
    const nm = basis === 'mean_vs_mean' ? nM : 1;
    const floor = calibrated ? floorFor(spreadCa[i], poolCa, nb, nm, th.noise_min) : null;
    const scFloor = calibrated && primary.sidechain !== null
      ? floorFor(spreadSc[i], poolSc, nb, nm, th.noise_min) : null;
    const row = {
      label: e.label, chain: e.chain, number: e.number, insertion: e.insertion, name: e.name,
      mutant_name: partnerName, index: e.index, mutated: mutatedHere,
      ca: round(primary.ca, 3), sidechain: round(primary.sidechain, 3),
      sidechain_shared: null, sidechain_atoms: primary.atoms,
      ca_best_vs_best: round(best.ca, 3), ca_mean_vs_mean: mean ? round(mean.ca, 3) : null,
      site_distance: round(siteDistance[i], 2), local: siteDistance[i] <= th.shell, core: coreSet.has(i),
      noise: calibrated ? round(spreadCa[i], 3) : null,
      floor: floor === null ? null : round(floor, 3),
      beyond_noise: floor === null ? null : primary.ca > floor,
      sidechain_floor: scFloor === null ? null : round(scFloor, 3),
      sidechain_beyond_noise: scFloor === null || primary.sidechain === null ? null : primary.sidechain > scFloor,
    };
    if (mutatedHere && partnerName !== e.name) {
      const names = (atoms) => [...atoms.keys()].filter((n) => !BACKBONE.has(n));
      const wtNames = names(baseFrames[0][i]);
      const mutNames = names(mutFrames[0][i]);
      row.sidechain_shared = round(primary.sidechain_shared, 3);
      row.differing_atoms = {
        baseline: wtNames.filter((n) => !mutFrames[0][i].has(n)),
        mutant: mutNames.filter((n) => !baseFrames[0][i].has(n)),
      };
      row.sidechain_note = `${e.name} -> ${partnerName}: the side chains are different groups, so their `
        + `shift is not measured; ${primary.atoms ? `${primary.atoms} atom(s) with the same name in both `
        + `(\`sidechain_shared\`) are` : 'no atoms are shared, so none is'} compared`;
    }
    rows.push(row);
  });

  // ---- moved: beyond the floor, local or distal
  const isMoved = (row) => {
    if (calibrated) return row.beyond_noise === true || row.sidechain_beyond_noise === true;
    return row.ca >= th.uncalibrated_shift
      || (row.sidechain !== null && row.sidechain >= th.uncalibrated_sidechain_shift);
  };
  const movedRow = (row) => ({
    label: row.label, name: row.name, ca: row.ca, sidechain: row.sidechain, floor: row.floor,
    sidechain_floor: row.sidechain_floor, site_distance: row.site_distance, mutated: row.mutated,
    by: [
      ...((calibrated ? row.beyond_noise === true : row.ca >= th.uncalibrated_shift) ? ['ca'] : []),
      ...((calibrated ? row.sidechain_beyond_noise === true
        : (row.sidechain !== null && row.sidechain >= th.uncalibrated_sidechain_shift)) ? ['sidechain'] : []),
    ],
  });
  const movedAll = rows.filter(isMoved);
  const byShift = (a, b) => Math.max(b.ca, b.sidechain || 0) - Math.max(a.ca, a.sidechain || 0);
  const movedLocal = movedAll.filter((r) => r.local).sort(byShift).map(movedRow);
  const movedDistal = movedAll.filter((r) => !r.local).sort(byShift).map(movedRow);

  // ---- summary
  const worstRow = rows.reduce((w, r) => (r.ca > w.ca ? r : w), rows[0]);
  const part = (list) => ({
    residues: list.length,
    max_ca: list.length ? round(Math.max(...list.map((r) => r.ca)), 3) : null,
    median_ca: list.length ? round(median(list.map((r) => r.ca)), 3) : null,
  });
  const localRows = rows.filter((r) => r.local);
  const distalRows = rows.filter((r) => !r.local);
  const floors = rows.map((r) => r.floor).filter((v) => v !== null);
  const summary = {
    basis,
    baseline_samples: nB,
    mutant_samples: nM,
    residues_compared: rows.length,
    core_residues: core.length,
    core_rmsd: mutantFit.core_rmsd,
    max_ca_shift: { label: worstRow.label, value: worstRow.ca, local: worstRow.local },
    local: { ...part(localRows), moved: movedLocal.length },
    distal: { ...part(distalRows), moved: movedDistal.length },
    moved_total: movedAll.length,
    calibrated,
    floor_median: floors.length ? round(median(floors), 3) : null,
    floor_max: floors.length ? round(Math.max(...floors), 3) : null,
    sites: siteInfo.map((s) => {
      const row = rows.find((r) => r.label === s.label);
      return { label: s.label, wild_type: s.wild_type, mutant: s.mutant, ca: row.ca, sidechain_shared: row.sidechain_shared };
    }),
  };

  // ---- what to paint
  const values = new Array(base0.residueCount).fill(null);
  const beyond = new Array(base0.residueCount).fill(null);
  let clamped = 0;
  for (const row of rows) {
    if (row.ca > th.scale_max) clamped++;
    values[row.index] = round(Math.min(row.ca, th.scale_max), 3);
    beyond[row.index] = row.beyond_noise;
  }

  // ---- the verdict
  const unpairedCount = dropped.length;
  const verdict = makeVerdict({
    th, calibrated, nB, nM, basis, summary, worstRow, movedLocal, movedDistal, coreFit: mutantFit,
    unpairedCount, total: base0.entries.length, sites: siteInfo,
  });

  const out = {
    mutated: siteInfo,
    pairing: {
      baseline_residues: base0.entries.length,
      mutant_residues: mutant0.entries.length,
      paired: paired.length,
      fraction: round(paired.length / Math.max(1, Math.min(base0.entries.length, mutant0.entries.length)), 3),
      unpaired: {
        baseline: dropped.map((e) => e.label).slice(0, 40),
        mutant: extraMutant.slice(0, 40),
        baseline_count: dropped.length,
        mutant_count: extraMutant.length,
      },
      mismatched: mismatched.slice(0, 40),
      mismatched_count: mismatched.length,
      isolated: isolated.slice(0, 40),
      isolated_count: isolated.length,
      per_structure: perStructure,
      without_alpha_carbon: [...baseTables, ...mutTables].reduce((n, t) => n + t.withoutCa, 0),
      duplicate_residues: [...baseTables, ...mutTables].reduce((n, t) => n + t.duplicates, 0),
    },
    core: {
      core_residues: core.length,
      core_rmsd: mutantFit.core_rmsd,
      candidates: candidates.length,
      fraction: round(coreFraction, 3),
      rejected: coreRejected.slice(0, 40),
      rejected_count: coreRejected.length,
      fits,
    },
    core_residues: core.length,
    core_rmsd: mutantFit.core_rmsd,
    noise: calibrated ? {
      source: 'baseline',
      samples: nB,
      spread_median: round(poolCa, 3),
      spread_max: round(Math.max(...spreadCa), 3),
      sidechain_spread_median: round(poolSc, 3),
      formula: 'spread_i = sqrt(sum_j |x_ij - mean_i|^2 / (n_base - 1)) over the Cα of the baseline samples '
        + `(after the same core fit); floor_i = max(${th.noise_k} * max(spread_i, median spread) * `
        + `sqrt(1/n_base + 1/n_mutant), ${th.noise_min} Å); a residue is beyond noise when its shift exceeds floor_i. `
        + 'n_base and n_mutant are the number of samples averaged on each side (1 for best-vs-best). '
        + 'Side chains use the same form with the pooled side-chain spread.',
    } : null,
    basis,
    comparisons: {
      best_vs_best: { baseline: 1, mutant: 1 },
      mean_vs_mean: haveMean ? { baseline: nB, mutant: nM, balanced } : null,
    },
    residues: rows,
    moved: {
      basis: calibrated ? 'floor' : 'uncalibrated',
      calibrated,
      local: movedLocal,
      distal: movedDistal,
      note: calibrated
        ? `a residue is listed when its Cα (or side-chain) shift exceeds its own floor from the ${nB} wild-type samples`
        : `no noise estimate: residues listed are only those at or above ${th.uncalibrated_shift} Å (Cα) or `
          + `${th.uncalibrated_sidechain_shift} Å (side chain), a line, not a test`,
    },
    summary,
    verdict,
    limits: LIMITS.split('; '),
    warnings,
    values,
    beyond_noise: beyond,
    scale: { min: 0, max: th.scale_max, unit: 'Å', absolute: true, clamped,
      note: 'absolute ångströms, not normalised to the largest shift, so sampling noise is not painted as a hot spot' },
    thresholds: {
      ...th,
      site_reference: 'CB of the baseline mutated residue (CA for glycine or when CB is absent)',
      site_distance_from: 'the Cα of each residue; the least over the mutated sites',
      core_selection: 'Cα; seeds are short windows of consecutive residues (and the whole, trimmed to its better half), '
        + 'each grown to the residues within core_cutoff_floor of its own fit; the seed that ends with the most residues '
        + 'wins, then the cutoff relaxes to max(core_cutoff_floor, core_cutoff_k × rms of the current core) until the '
        + 'set stops changing; the core is the intersection over all comparisons',
      sidechain: 'rms over heavy side-chain atoms present in both and of the same residue type, with symmetric '
        + 'groups (ASP/GLU carboxylate, PHE/TYR ring, LEU/VAL methyls, ARG guanidinium) swapped when that fits better',
      primary_basis: balanced ? 'mean_vs_mean' : 'best_vs_best (the first-listed sample of each is taken as the best)',
    },
    not_computed: [
      'stability (ΔΔG), binding affinity or activity: a prediction of structure says nothing about them here',
      'whether the wild-type samples are as diverse as the predictor can be (their number and seeds set the floor)',
      'any relaxation or energy of either structure',
    ],
  };
  if (request.reference) out.reference = againstReference(request.reference, baseTables, mutTables, siteKeys, siteRefs, th, calibrated, warnings);
  return out;
}

/* ------------------------------------------------------------------- reference */

/**
 * The crystal (or any other reference) as context only: how far each sample sits
 * from it. Reported next to the spread between baseline samples so the number
 * can be read for what it is -- the predictor's own distance from the crystal --
 * and not mistaken for the effect of the substitution.
 */
function againstReference(reference, baseTables, mutTables, siteKeys, siteRefs, th, calibrated, warnings) {
  const ref = tableOf(reference, 'reference');
  const rows = (tables, kind) => tables.map((t) => {
    const entries = ref.entries.filter((r) => {
      const other = t.byKey.get(r.key);
      return other && (other.name === r.name || siteKeys.has(r.key));
    });
    const need = Math.max(th.min_paired, Math.ceil(th.min_paired_fraction * Math.min(ref.entries.length, t.entries.length)));
    if (entries.length < need) {
      return { structure: t.role, paired: entries.length, error: `only ${entries.length} residues pair with the reference by chain, number and name` };
    }
    const fixed = entries.map((r) => r.atoms.get('CA'));
    const moving = entries.map((r) => t.byKey.get(r.key).atoms.get('CA'));
    const candidates = [];
    entries.forEach((r, k) => {
      const far = Math.min(...siteRefs.map((s) => dist(r.atoms.get('CA'), s)));
      if (!siteKeys.has(r.key) && !(far < th.core_exclusion)) candidates.push(k);
    });
    if (candidates.length < th.min_core) {
      return { structure: t.role, paired: entries.length, error: 'too few residues away from the site to fit' };
    }
    const fit = robustSuperpose(moving, fixed, candidates, th);
    let sum = 0;
    entries.forEach((_, k) => { sum += dist(applyTransform(fit.transform, moving[k]), fixed[k]) ** 2; });
    return {
      structure: t.role, kind, paired: entries.length, core_residues: fit.inliers.length,
      core_rmsd: round(fit.rms, 3), ca_rmsd: round(Math.sqrt(sum / entries.length), 3),
    };
  });
  const baseline = rows(baseTables, 'baseline');
  const mutant = rows(mutTables, 'mutant');
  const mean = (list) => {
    const ok = list.filter((r) => !r.error);
    return ok.length ? round(ok.reduce((s, r) => s + r.ca_rmsd, 0) / ok.length, 3) : null;
  };
  const bMean = mean(baseline);
  const mMean = mean(mutant);
  const failed = [...baseline, ...mutant].filter((r) => r.error);
  if (failed.length) warnings.push(`the reference could not be paired for ${failed.map((r) => r.structure).join(', ')}`);
  const spread = baseline.filter((r) => !r.error).map((r) => r.ca_rmsd);
  return {
    name: reference.name || 'reference',
    baseline, mutant,
    baseline_mean_ca_rmsd: bMean,
    mutant_mean_ca_rmsd: mMean,
    difference: bMean !== null && mMean !== null ? round(mMean - bMean, 3) : null,
    baseline_range: spread.length > 1 ? round(Math.max(...spread) - Math.min(...spread), 3) : null,
    note: 'distance to the reference is the predictor\'s own error plus any real difference: it is '
      + 'not the effect of the substitution. Read the baseline and mutant rows only against each other, '
      + 'and the difference between them only against the range between wild-type samples'
      + (calibrated ? '' : ' (there is one wild-type sample, so there is nothing to read it against)'),
  };
}

/* --------------------------------------------------------------------- verdict */

function makeVerdict({ th, calibrated, nB, nM, basis, summary, worstRow, movedLocal, movedDistal, coreFit,
  unpairedCount, total, sites }) {
  const f2 = (v) => fixed(v, 2);
  const where = worstRow.local ? 'near the site' : 'away from the site';
  const frame = `after superposing on ${summary.core_residues} core residues that agree to `
    + `${f2(coreFit.core_rmsd)} Å`;
  const lead = [];
  if (!calibrated) {
    const who = nB === 1 && nM === 1 ? 'one sample each' : 'one wild-type sample';
    lead.push(`${who[0].toUpperCase()}${who.slice(1)}: a shift here cannot be told from sampling noise `
      + '(predict the wild type again, same settings, for a floor)');
  }
  const max = summary.max_ca_shift.value;
  if (max < th.identical_shift) {
    lead.push(`nothing moved: the two are the same structure ${frame} (largest Cα shift ${f2(max)} Å)`);
  } else if (calibrated) {
    const nl = movedLocal.length;
    const nd = movedDistal.length;
    if (!nl && !nd) {
      lead.push(`nothing moved beyond the wild-type sampling spread (largest Cα shift ${f2(max)} Å at `
        + `${worstRow.label}, ${where}; floors ${f2(summary.floor_median)}-${f2(summary.floor_max)} Å from `
        + `${nB} wild-type samples, ${frame}, ${basis.replace(/_/g, ' ')})`);
    } else {
      const names = [...movedLocal, ...movedDistal].slice(0, 6).map((r) => r.label).join(', ');
      lead.push(`${nl} residue${nl === 1 ? '' : 's'} near the site and ${nd} away from it moved beyond the `
        + `wild-type sampling spread (largest Cα shift ${f2(max)} Å at ${worstRow.label}, ${where}; `
        + `${names}${nl + nd > 6 ? ', ...' : ''}; ${frame}, ${basis.replace(/_/g, ' ')})`);
    }
  } else {
    const n = movedLocal.length + movedDistal.length;
    if (!n) {
      lead.push(`nothing moved beyond the ${th.uncalibrated_shift} Å line (largest Cα shift ${f2(max)} Å at `
        + `${worstRow.label}, ${where}; ${frame})`);
    } else {
      lead.push(`${n} residue${n === 1 ? '' : 's'} at or above the ${th.uncalibrated_shift} Å line `
        + `(${movedLocal.length} near the site, ${movedDistal.length} away; largest Cα shift ${f2(max)} Å at `
        + `${worstRow.label}, ${where}; ${frame})`);
    }
  }
  if (unpairedCount) {
    lead.push(`${unpairedCount} of ${total} baseline residues could not be compared (absent from, or named differently in, `
      + 'the other structure)');
  }
  if (sites.some((s) => !s.changed)) {
    lead.push('the mutant has the same residue as the wild type at the site');
  }
  return `${lead.join('; ')}; ${LIMITS}.`.replace(/^./, (c) => c.toUpperCase());
}
