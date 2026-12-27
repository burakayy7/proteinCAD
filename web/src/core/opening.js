// The local unfolding landscape of a single protein chain.
//
// This is a different landscape from the one in landscape.js, and the
// difference is the coordinate rather than the energy function. There, one
// rigid part turns against another and the coordinate is an angle. Here there
// is only one chain, nothing turns, and the coordinate is *which piece of it
// has come apart*. The quantity reported per residue is dG_open: the free
// energy cost of the local structure around that residue opening up while the
// rest of the molecule stays folded.
//
// dG_open is worth naming precisely because it is measurable. It is what
// hydrogen-deuterium exchange reports -- RT ln(protection factor) -- and the
// reason this module exists is that a measured landscape of exactly this kind
// now exists for thousands of domains (Ferrari et al., Nature 2026, by
// multiplexed HDX-MS). So the output here is not an abstract score. It is a
// prediction of a number somebody can look up.
//
// Two models produce it, with very different ambitions:
//
//   ContactModel   dG_open from the number of heavy-atom contacts and backbone
//                  hydrogen bonds at each amide. Two fitted coefficients, O(N),
//                  works on anything from a 20-mer to a ribosome. It says
//                  nothing about cooperativity -- every residue is scored on
//                  its own environment, independently.
//
//   EnsembleModel  A COREX-style partial-unfolding ensemble (Hilser & Freire,
//                  JMB 1996). The chain is cut into folding units, every
//                  combination of folded and unfolded units is enumerated, each
//                  is given a free energy from its solvent accessible surface
//                  area and the conformational entropy it has gained, and
//                  dG_open per residue falls out of the Boltzmann weights as
//                  RT ln(kappa), kappa being the ratio of ensemble weight with
//                  that residue folded to the weight with it open. This one
//                  does have cooperativity in it -- it is the whole point --
//                  and it costs a few hundred surface area evaluations.
//
// On the honesty of the numbers. The ensemble model's energy function is a
// surface-area model: a large favourable term for burying apolar area, a
// smaller unfavourable one for burying polar area, and a conformational entropy
// term. A protein's actual stability is a few kcal/mol left over from the
// cancellation of two terms of forty, which means the absolute free energies
// are far more sensitive to the three coefficients than the ranking is. That is
// a property of every surface-area model and not a defect of this one, but it
// decides how the output should be read: trust "this helix is the floppiest
// thing in the domain" well before "this helix opens at 3.1 kcal/mol".
// ENTROPY_WEIGHT is calibrated against measured global stabilities, and
// tools/calibrate_opening.mjs is the script that does it and prints the error.

import { Kind, SS } from './structure.js';
import { SasaCalculator } from './sasa.js';
import { SpatialGrid } from './grid.js';
import { ELEMENT_H } from './elements.js';

/** Gas constant, kcal/(mol K). */
export const R_KCAL = 0.0019872041;
export const ROOM_T = 298.15;

/**
 * How to read these numbers, in the model's own words.
 *
 * The paragraph above, word for word, so that anything reporting dG_open to
 * somebody else -- the panel, either agent -- cannot say something gentler
 * about the numbers than the file that produces them does. It is exported
 * rather than retyped at the far end for exactly that reason, and
 * `tools/check_agent.mjs` asserts that this string still appears in the
 * comment it was taken from, so the two cannot drift apart.
 */
export const RANKING_CAVEAT = 'The ensemble model\'s energy function is a surface-area model: '
  + 'a large favourable term for burying apolar area, a smaller unfavourable one for burying '
  + 'polar area, and a conformational entropy term. A protein\'s actual stability is a few '
  + 'kcal/mol left over from the cancellation of two terms of forty, which means the absolute '
  + 'free energies are far more sensitive to the three coefficients than the ranking is. That '
  + 'is a property of every surface-area model and not a defect of this one, but it decides '
  + 'how the output should be read: trust "this helix is the floppiest thing in the domain" '
  + 'well before "this helix opens at 3.1 kcal/mol".';

/* ---------------------------------------------------------------- energetics */

// Free energy per square Angstrom of *exposed* surface, cal/mol/A^2. Apolar is
// positive because showing grease to water costs; polar is negative because a
// hydrogen bond to water is better than no hydrogen bond at all. Both are at
// the middle of the range of published surface-tension parameterisations
// (Chothia's 24-25 cal/mol/A^2 for the apolar term being the oldest and still
// the most quoted) and neither is fitted here.
export const SIGMA_APOLAR = 25.0;
export const SIGMA_POLAR = -9.0;

// Conformational entropy a residue gains when its unit unfolds,
// cal/(mol K residue). Backbone plus side chain, from the Freire lab's
// per-residue tables, which run 3.5-5.5 depending on residue type; one number
// for all of them is the approximation.
export const S_CONF = 4.3;

// The two calibrated coefficients: how much of that entropy the model is
// allowed to collect, for a chain that has come apart completely and for a
// segment that is still pinned to a folded molecule. They are different
// numbers because they are different situations -- a loop hanging off a folded
// domain is sterically boxed in by it, and COREX carries an entropy weighting
// factor for the same reason.
//
// Usefully, the two do not interact: the completely unfolded state has no
// pinned ends and the partly open states all have at least one, so each
// coefficient is fixed by its own anchor and neither moves the other.
//
//   ENTROPY_WEIGHT  anchored on ubiquitin's measured free energy of unfolding
//   LOCAL_ENTROPY   anchored on ubiquitin being a folded protein -- 95% of the
//                   population in the native state at room temperature
//
// Both anchors and the held-out test are in tools/calibrate_opening.mjs.
export const ENTROPY_WEIGHT = 0.814;
export const LOCAL_ENTROPY = 0.09;

/* ------------------------------------------------------------- folding units */

const SS_NAME = { [SS.HELIX]: 'helix', [SS.SHEET]: 'strand', [SS.COIL]: 'loop', [SS.TURN]: 'turn' };

/**
 * Cut a run of residues into contiguous folding units.
 *
 * Boundaries are put at secondary structure transitions first, because that is
 * the shape the answer takes: HDX sees whole helices and whole strands opening
 * together, not arbitrary windows. Units are then merged until there are few
 * enough to enumerate, smallest neighbour first, and any unit longer than
 * `maxLength` is split so that one long helix does not become a quarter of the
 * molecule.
 *
 * @param {Array} residues in sequence order, one chain run
 * @param {{maxUnits?: number, maxLength?: number, minLength?: number, offset?: number}} options
 * @returns {Array<{first: number, last: number}>} indices into `residues`
 */
export function foldingUnits(residues, options = {}) {
  const maxUnits = options.maxUnits || 14;
  const maxLength = options.maxLength || 24;
  const minLength = options.minLength || 3;
  const offset = options.offset || 0;

  const n = residues.length;
  if (n === 0) return [];

  // 1. A cut wherever the secondary structure changes, or the chain breaks.
  const cuts = new Set([0, n]);
  for (let i = 1; i < n; i++) {
    if (residues[i].ss !== residues[i - 1].ss) cuts.add(i);
    if (residues[i].chainIndex !== residues[i - 1].chainIndex) cuts.add(i);
  }
  // `offset` slides every interior boundary along the sequence. Running the
  // whole calculation at several offsets and averaging is how a residue gets a
  // stability of its own rather than its unit's -- without it, every residue in
  // a unit has by construction the same answer.
  let bounds = [...cuts].sort((a, b) => a - b);
  if (offset) {
    bounds = bounds.map((b, i) => (i === 0 || i === bounds.length - 1
      ? b : Math.min(n - 1, Math.max(1, b + offset))));
    bounds = [...new Set(bounds)].sort((a, b) => a - b);
  }

  let units = [];
  for (let i = 0; i + 1 < bounds.length; i++) {
    units.push({ first: bounds[i], last: bounds[i + 1] - 1 });
  }

  // 2. Split anything too long, at even intervals.
  const split = [];
  for (const unit of units) {
    const length = unit.last - unit.first + 1;
    if (length <= maxLength) { split.push(unit); continue; }
    const pieces = Math.ceil(length / maxLength);
    const size = Math.ceil(length / pieces);
    for (let start = unit.first; start <= unit.last; start += size) {
      split.push({ first: start, last: Math.min(unit.last, start + size - 1) });
    }
  }
  units = split;

  // 3. Merge until there are few enough to enumerate. Chain breaks are never
  //    merged across: two chains are not one folding unit however short.
  const sameChain = (a, b) => residues[a.last].chainIndex === residues[b.first].chainIndex;
  const mergeOnce = () => {
    let bestAt = -1;
    let bestSize = Infinity;
    for (let i = 0; i + 1 < units.length; i++) {
      if (!sameChain(units[i], units[i + 1])) continue;
      const size = (units[i].last - units[i].first) + (units[i + 1].last - units[i + 1].first);
      if (size < bestSize) { bestSize = size; bestAt = i; }
    }
    if (bestAt < 0) return false;
    units.splice(bestAt, 2, { first: units[bestAt].first, last: units[bestAt + 1].last });
    return true;
  };
  while (units.length > maxUnits && mergeOnce());
  // Tiny fragments get folded into a neighbour even when the count is fine: a
  // two-residue unit's area is noise.
  for (let guard = 0; guard < n && units.length > 1; guard++) {
    const short = units.findIndex((u) => u.last - u.first + 1 < minLength);
    if (short < 0) break;
    const into = short > 0 && sameChain(units[short - 1], units[short]) ? short - 1
      : (short + 1 < units.length && sameChain(units[short], units[short + 1]) ? short : -1);
    if (into < 0) break;
    units.splice(into, 2, { first: units[into].first, last: units[into + 1].last });
  }
  return units;
}

/** A readable name for a unit: "helix 23-34", "strand 1-7". */
export function unitLabel(residues, unit) {
  const counts = new Map();
  for (let i = unit.first; i <= unit.last; i++) {
    const ss = residues[i].ss;
    counts.set(ss, (counts.get(ss) || 0) + 1);
  }
  let dominant = SS.COIL;
  let best = -1;
  for (const [ss, count] of counts) if (count > best) { best = count; dominant = ss; }
  const from = residues[unit.first].seq;
  const to = residues[unit.last].seq;
  return `${SS_NAME[dominant] || 'segment'} ${from}–${to}`;
}

/* ------------------------------------------------------- the ensemble model */

export class EnsembleModel {
  static id = 'ensemble';
  static label = 'Partial unfolding ensemble';
  static unit = 'kcal/mol';
  static where = 'browser';

  /**
   * @param {{temperature?: number, maxUnits?: number, partitions?: number,
   *          entropyWeight?: number, maxOpen?: number}} options
   */
  constructor(options = {}) {
    this.temperature = options.temperature || ROOM_T;
    this.maxUnits = options.maxUnits || 14;
    this.partitions = Math.max(1, options.partitions || 1);
    this.entropyWeight = options.entropyWeight === undefined
      ? ENTROPY_WEIGHT : options.entropyWeight;
    this.localEntropy = options.localEntropy === undefined
      ? LOCAL_ENTROPY : options.localEntropy;
    this.maxOpen = options.maxOpen || 3;
  }

  /**
   * @param {Structure} structure
   * @param {Array<number>} residueIndices which residues are the domain, in order
   * @param {(fraction: number) => void} [onProgress]
   */
  run(structure, residueIndices, onProgress = null) {
    const residues = residueIndices.map((i) => structure.residues[i]);
    if (residues.length < 4) {
      throw new Error('a domain needs at least four residues to have an unfolding landscape');
    }

    const sasa = new SasaCalculator(structure.x, structure.y, structure.z, structure.element);

    // The unfolded reference. A residue in an unfolded unit is taken to be
    // solvated as it would be in a short peptide: its own atoms, plus the
    // backbone of the residues either side as the only occluders. That is the
    // Gly-X-Gly construction, computed on these coordinates with this algorithm
    // rather than taken from a published table, so the folded and unfolded
    // areas cannot disagree because they came from different methods.
    const extended = this.#extendedAreas(structure, residues, sasa);

    const offsets = partitionOffsets(this.partitions);
    const perResidue = residues.map(() => []);
    let globalDG = 0;
    let nativeMinimum = true;
    let nativeFraction = 1;
    let unitReport = [];
    let residual = 0;
    let states = 0;
    let done = 0;

    for (const offset of offsets) {
      const units = foldingUnits(residues, { maxUnits: this.maxUnits, offset });
      const result = this.#ensemble(structure, residues, units, sasa, extended);
      for (let r = 0; r < residues.length; r++) perResidue[r].push(result.opening[r]);
      residual = Math.max(residual, result.residual);
      states += result.states;
      // The reported global stability and unit table come from the unshifted
      // partition, which is the one whose boundaries are the real secondary
      // structure boundaries.
      if (offset === 0 || !unitReport.length) {
        globalDG = result.globalDG;
        nativeMinimum = result.nativeMinimum;
        nativeFraction = result.nativeFraction;
        unitReport = result.units;
      }
      done++;
      if (onProgress) onProgress(done / offsets.length);
    }

    // A segment cannot be more protected than the whole molecule is stable. If
    // opening this helix on its own would cost 25 kcal/mol and unfolding the
    // entire protein costs 7, then the helix does not open on its own -- the
    // protein unfolds, and that is the channel the exchange goes through. So
    // dG_open saturates at the global stability. This is not a clamp bolted on
    // to make the numbers look right: it is why measured protection factors
    // plateau, and the plateau is most of what an HDX profile of a cooperative
    // domain looks like.
    const opening = perResidue.map((values) => {
      const mean = values.reduce((a, b) => a + b, 0) / values.length;
      return Math.min(mean, globalDG);
    });
    return describe({
      structure,
      residues,
      opening,
      globalDG,
      nativeMinimum,
      nativeFraction,
      units: unitReport,
      residual,
      states,
      temperature: this.temperature,
      model: EnsembleModel,
      partitions: offsets.length,
    });
  }

  /** Area of each residue with only its sequence neighbours' backbone present. */
  #extendedAreas(structure, residues, sasa) {
    const out = [];
    const mask = new Uint8Array(structure.atomCount);
    const backbone = new Set(['N', 'CA', 'C', 'O']);
    for (let r = 0; r < residues.length; r++) {
      mask.fill(0);
      const res = residues[r];
      for (let i = res.start; i <= res.end; i++) mask[i] = 1;
      for (const side of [r - 1, r + 1]) {
        const other = residues[side];
        if (!other || other.chainIndex !== res.chainIndex) continue;
        if (Math.abs(other.index - res.index) !== 1) continue;
        for (let i = other.start; i <= other.end; i++) {
          if (backbone.has(structure.atomName[i])) mask[i] = 1;
        }
      }
      // Only this residue's own atoms count towards the area; the neighbours
      // are there to occlude, which is what makes this a peptide value rather
      // than a free amino acid's.
      const own = new Uint8Array(structure.atomCount);
      for (let i = res.start; i <= res.end; i++) own[i] = 1;
      const per = new Float64Array(structure.atomCount);
      sasa.area(mask, per);
      let apolar = 0;
      let polar = 0;
      for (let i = res.start; i <= res.end; i++) {
        if (!sasa.heavy[i]) continue;
        if (sasa.apolar[i]) apolar += per[i]; else polar += per[i];
      }
      out.push({ apolar, polar });
    }
    return out;
  }

  /**
   * Conformational entropy gained when `open` comes apart, as a free energy in
   * kcal/mol (that is, already multiplied by T).
   *
   * Not simply the residue count times a constant, because of what that gets
   * wrong. A surface loop buries almost nothing, so if its five residues each
   * collect a free chain's entropy then opening it is worth 5 kcal/mol for no
   * cost and the model melts every loop in the protein -- which is exactly what
   * happened here before this term existed: five of ten test proteins came out
   * with negative stability and 92% of ubiquitin's ensemble weight sat in
   * partly open states.
   *
   * A segment whose two ends are still pinned to folded structure is a closed
   * loop and does not have a free chain's entropy. The correction is the
   * Jacobson-Stockmayer loop closure term, (3/2) R ln m for a loop of m
   * residues, which is standard polymer theory and introduces no new fitted
   * coefficient. A segment with a free end -- a terminus -- pays nothing, which
   * is why ubiquitin's C-terminal tail is the first thing to open both here and
   * in the experiment.
   */
  #openingEntropy(open, n, residuesIn, joined) {
    const free = this.entropyWeight * S_CONF * this.temperature / 1000;
    const pinned = this.localEntropy * S_CONF * this.temperature / 1000;
    const closure = 1.5 * R_KCAL * this.temperature;
    let total = 0;
    let a = 0;
    while (a < n) {
      if (!(open & (1 << a))) { a++; continue; }
      // The maximal run of open units joined by backbone.
      let end = a;
      let residueCount = residuesIn[a];
      while (end + 1 < n && (open & (1 << (end + 1))) && joined[end]) {
        end++;
        residueCount += residuesIn[end];
      }
      const leftPinned = a > 0 && joined[a - 1] && !(open & (1 << (a - 1)));
      const rightPinned = end + 1 < n && joined[end] && !(open & (1 << (end + 1)));
      const anchored = leftPinned || rightPinned;
      total += (anchored ? pinned : free) * residueCount;
      if (leftPinned && rightPinned) total -= closure * Math.log(residueCount);
      a = end + 1;
    }
    return total;
  }

  /**
   * Enumerate the microstates, with the surface area of each computed exactly.
   *
   * Exactly, not decomposed. The obvious way to afford 2^N states is to build
   * each one's area out of per-unit and per-pair areas, and it was tried here
   * first: on ubiquitin that approximation is 31% wrong on the states dG_open
   * is actually read off, because in a compact domain three and four units bury
   * the same patch and a pairwise sum subtracts it three and six times. 31% of
   * a surface term of a hundred kcal/mol is not an approximation, it is a
   * different protein.
   *
   * So the ensemble is truncated instead of the geometry. States with up to
   * `maxOpen` units open are enumerated and each gets its own surface
   * calculation; the globally unfolded state is added explicitly because it is
   * what the most protected residues exchange through. That is a few hundred
   * surface calculations rather than tens of thousands, and the states left out
   * are the ones carrying almost none of the Boltzmann weight -- `residual`
   * says how much, measured rather than asserted, so a case where the
   * truncation does not hold says so instead of quietly being wrong.
   */
  #ensemble(structure, residues, units, sasa, extended) {
    const n = units.length;
    const atoms = units.map((unit) => {
      const mask = new Uint8Array(structure.atomCount);
      for (let r = unit.first; r <= unit.last; r++) {
        const res = residues[r];
        for (let i = res.start; i <= res.end; i++) if (structure.element[i] !== ELEMENT_H) mask[i] = 1;
      }
      return mask;
    });

    const residuesIn = units.map((unit) => unit.last - unit.first + 1);
    const RT = R_KCAL * this.temperature;
    const entropyPerResidue = this.entropyWeight * S_CONF * this.temperature / 1000; // kcal/mol
    // Whether unit a and unit a+1 are joined by backbone at all. An open run
    // that stops at a chain break has a free end there, not a tethered one.
    const joined = units.map((unit, a) => {
      const next = units[a + 1];
      if (!next) return false;
      const here = residues[unit.last];
      const there = residues[next.first];
      return here.chainIndex === there.chainIndex && there.index === here.index + 1;
    });
    const unfoldedApolar = units.map((unit) => {
      let sum = 0;
      for (let r = unit.first; r <= unit.last; r++) sum += extended[r].apolar;
      return sum;
    });
    const unfoldedPolar = units.map((unit) => {
      let sum = 0;
      for (let r = unit.first; r <= unit.last; r++) sum += extended[r].polar;
      return sum;
    });

    // Free energy of the state in which `open` (a bitmask over units) has come
    // apart. The folded remainder gets one real surface calculation; the open
    // units get their peptide-state areas.
    const mask = new Uint8Array(structure.atomCount);
    const energyOf = (open) => {
      mask.fill(0);
      let apolar = 0;
      let polar = 0;
      for (let a = 0; a < n; a++) {
        if (open & (1 << a)) {
          apolar += unfoldedApolar[a];
          polar += unfoldedPolar[a];
        } else {
          const bits = atoms[a];
          for (let i = 0; i < structure.atomCount; i++) if (bits[i]) mask[i] = 1;
        }
      }
      const core = sasa.area(mask);
      apolar += core.apolar;
      polar += core.polar;
      const surface = (SIGMA_APOLAR * apolar + SIGMA_POLAR * polar) / 1000;
      return surface - this.#openingEntropy(open, n, residuesIn, joined);
    };

    const everything = (1 << n) - 1;
    const nativeEnergy = energyOf(0);
    const globalEnergy = energyOf(everything);

    const foldedWeight = new Float64Array(n);
    const openWeight = new Float64Array(n);
    const unitAlone = new Float64Array(n);
    let partition = 0;
    let outerShell = 0;
    let lowest = 0;
    let lowestOpen = 0;

    const maxOpen = Math.min(this.maxOpen, n);
    const account = (open, dG, shell) => {
      const weight = Math.exp(-dG / RT);
      partition += weight;
      if (shell === maxOpen) outerShell += weight;
      for (let a = 0; a < n; a++) {
        if (open & (1 << a)) openWeight[a] += weight;
        else foldedWeight[a] += weight;
      }
      if (dG < lowest - 1e-9) { lowest = dG; lowestOpen = open; }
    };

    for (let shell = 0; shell <= maxOpen; shell++) {
      for (const open of combinations(n, shell)) {
        const dG = (shell === 0 ? nativeEnergy : energyOf(open)) - nativeEnergy;
        if (shell === 1) unitAlone[Math.log2(open)] = dG;
        account(open, dG, shell);
      }
    }
    // The globally unfolded state, unless the truncation already reached it.
    if (maxOpen < n) account(everything, globalEnergy - nativeEnergy, -1);

    // dG_open per residue is the free energy to open that residue's own segment
    // and nothing else -- the sub-global opening energy, which is the quantity
    // an HDX experiment reports for a segment.
    //
    // The tempting alternative is the ensemble ratio, RT ln(weight folded /
    // weight open), which is what COREX reports. It was tried and abandoned
    // here, for a reason worth recording: that ratio is dominated by the
    // globally unfolded state for every well-protected residue, so it inherits
    // the global stability -- and this model's global stability is its weakest
    // number, off by 9.5 kcal/mol RMS across proteins it was not fitted to. The
    // ratio took a bad number and spread it over the whole molecule, flattening
    // the landscape onto one value. The single-segment energy involves no
    // global state at all, and it is the one the ubiquitin ranking validates.
    // `kappa` is kept per unit as a diagnostic, not as the headline.
    const opening = new Array(residues.length).fill(0);
    const kappa = new Float64Array(n);
    for (let a = 0; a < n; a++) {
      const ratio = openWeight[a] > 0 ? foldedWeight[a] / openWeight[a] : Infinity;
      kappa[a] = Number.isFinite(ratio) ? RT * Math.log(ratio) : RT * Math.log(partition);
      for (let r = units[a].first; r <= units[a].last; r++) opening[r] = unitAlone[a];
    }

    return {
      opening,
      globalDG: globalEnergy - nativeEnergy,
      nativeMinimum: lowestOpen === 0,
      // The native state's own weight is 1 by construction, so its share of the
      // population is one over the partition function. A folded protein at room
      // temperature is upwards of 95% native, which makes this a check on the
      // model rather than just a number it reports.
      nativeFraction: partition > 0 ? 1 / partition : 0,
      residual: partition > 0 ? outerShell / partition : 0,
      states: countStates(n, maxOpen) + (maxOpen < n ? 1 : 0),
      units: units.map((unit, a) => ({
        first: unit.first,
        last: unit.last,
        from: residues[unit.first].seq,
        to: residues[unit.last].seq,
        chain: structure.chains[residues[unit.first].chainIndex].id,
        label: unitLabel(residues, unit),
        residues: residuesIn[a],
        open_alone: unitAlone[a],
        kappa: kappa[a],
      })),
    };
  }
}

/** Every bitmask over `n` bits with exactly `k` set. */
function* combinations(n, k) {
  if (k === 0) { yield 0; return; }
  const pick = new Array(k).fill(0);
  const walk = function* (start, depth, mask) {
    if (depth === k) { yield mask; return; }
    for (let i = start; i <= n - (k - depth); i++) {
      pick[depth] = i;
      yield* walk(i + 1, depth + 1, mask | (1 << i));
    }
  };
  yield* walk(0, 0, 0);
}

function countStates(n, maxOpen) {
  let total = 0;
  let binomial = 1;
  for (let k = 0; k <= maxOpen; k++) {
    total += binomial;
    binomial = (binomial * (n - k)) / (k + 1);
  }
  return Math.round(total);
}

/** Boundary shifts used for the partition average: 0, +1, -1, +2, -2, ... */
function partitionOffsets(count) {
  const out = [0];
  for (let k = 1; out.length < count; k++) {
    out.push(k);
    if (out.length < count) out.push(-k);
  }
  return out.slice(0, count);
}

/* -------------------------------------------------------- the contact model */

// Protection factor from local packing: ln PF = beta_c * contacts + beta_h *
// hydrogen bonds, the form Vendruscolo and co-workers fitted against measured
// exchange rates and which has been reused widely since. Two coefficients, and
// they are theirs rather than mine.
export const BETA_CONTACT = 0.35;
export const BETA_HBOND = 2.0;
const CONTACT_RADIUS = 6.5;
const CONTACT_SKIP = 2;

export class ContactModel {
  static id = 'contacts';
  static label = 'Contacts and hydrogen bonds';
  static unit = 'kcal/mol';
  static where = 'browser';

  constructor(options = {}) {
    this.temperature = options.temperature || ROOM_T;
  }

  run(structure, residueIndices, onProgress = null) {
    const residues = residueIndices.map((i) => structure.residues[i]);
    const RT = R_KCAL * this.temperature;

    // Contacts are counted between heavy atoms of residues far enough apart in
    // sequence to be a fold rather than a neighbour.
    const heavy = [];
    for (let i = 0; i < structure.atomCount; i++) {
      if (structure.element[i] !== ELEMENT_H) heavy.push(i);
    }
    const grid = new SpatialGrid(structure.x, structure.y, structure.z,
      Int32Array.from(heavy), CONTACT_RADIUS);

    const opening = new Array(residues.length).fill(0);
    const contacts = new Array(residues.length).fill(0);
    for (let r = 0; r < residues.length; r++) {
      const res = residues[r];
      // Contacts are counted around the backbone amide nitrogen -- the atom
      // whose hydrogen exchanges -- and not around the whole residue. That is
      // what the coefficients below were fitted against, and the difference is
      // not small: a residue has four or five times as many atoms near it as
      // its amide does, which would put every dG_open in the tens of kcal/mol.
      const nitrogen = structure.atomInResidue(res, 'N');
      let count = 0;
      if (nitrogen >= 0) {
        grid.near(structure.x[nitrogen], structure.y[nitrogen], structure.z[nitrogen],
          CONTACT_RADIUS, (j) => {
            const other = structure.residueOfAtom(j);
            if (other.chainIndex === res.chainIndex
                && Math.abs(other.index - res.index) <= CONTACT_SKIP) return;
            const dx = structure.x[nitrogen] - structure.x[j];
            const dy = structure.y[nitrogen] - structure.y[j];
            const dz = structure.z[nitrogen] - structure.z[j];
            if (dx * dx + dy * dy + dz * dz > CONTACT_RADIUS * CONTACT_RADIUS) return;
            count++;
          });
      }
      contacts[r] = count;
      // The hydrogen bond term needs the backbone amide, so a proline has no
      // measurement here at all and is reported as such rather than as zero.
      const hbonds = res.name === 'PRO' ? 0 : backboneHBonds(structure, res, grid);
      opening[r] = res.name === 'PRO' || nitrogen < 0 ? null
        : RT * (BETA_CONTACT * count + BETA_HBOND * hbonds);
      if (onProgress && r % 64 === 0) onProgress(r / residues.length);
    }
    if (onProgress) onProgress(1);

    return describe({
      structure,
      residues,
      opening,
      globalDG: null,
      nativeMinimum: null,
      units: [],
      residual: 0,
      temperature: this.temperature,
      model: ContactModel,
      partitions: 1,
      contacts,
    });
  }
}

/** Does this residue's amide donate to a carbonyl? Counted, not scored. */
function backboneHBonds(structure, res, grid) {
  const n = structure.atomInResidue(res, 'N');
  if (n < 0) return 0;
  let found = 0;
  grid.near(structure.x[n], structure.y[n], structure.z[n], 3.5, (j) => {
    if (structure.atomName[j] !== 'O') return;
    const other = structure.residueOfAtom(j);
    if (other === res) return;
    if (other.chainIndex === res.chainIndex && Math.abs(other.index - res.index) < 2) return;
    const dx = structure.x[n] - structure.x[j];
    const dy = structure.y[n] - structure.y[j];
    const dz = structure.z[n] - structure.z[j];
    if (dx * dx + dy * dy + dz * dz <= 3.5 * 3.5) found++;
  });
  return Math.min(1, found);
}

/* ---------------------------------------------------------- what came out */

/**
 * Turn a per-residue dG_open array into the numbers the panel shows.
 *
 * The descriptors are chosen to answer the questions the HDX literature asks of
 * a landscape: how stable is the whole thing, which piece gives way first, and
 * does it come apart all at once or in stages.
 */
export function describe(data) {
  const { residues, opening, temperature } = data;
  const points = [];
  for (let r = 0; r < residues.length; r++) {
    const res = residues[r];
    points.push({
      index: r,
      residue: res.index,
      seq: res.seq,
      name: res.name,
      chain: data.structure.chains[res.chainIndex].id,
      ss: res.ss,
      score: opening[r],
      contacts: data.contacts ? data.contacts[r] : undefined,
    });
  }

  const measured = points.filter((p) => p.score !== null && Number.isFinite(p.score));
  const values = measured.map((p) => p.score).sort((a, b) => a - b);
  const quantile = (q) => (values.length
    ? values[Math.min(values.length - 1, Math.floor(q * values.length))] : 0);

  // Which segments are the soft ones. Reported as runs of consecutive residues
  // below the lower quartile, because a single low residue is noise and a run
  // of eight is a structural element -- which is the form the measurement takes
  // and therefore the form the prediction should take.
  // Two rules, and the stricter wins. A quartile alone fails on a cooperative
  // domain, where three quarters of the residues sit on the global-unfolding
  // plateau at exactly the same value and the quartile lands on the plateau
  // itself, reporting the whole protein as soft. "A kcal/mol less protected
  // than the most protected part" alone fails on a graded profile, where it
  // catches almost everything.
  const highest = values.length ? values[values.length - 1] : 0;
  const threshold = Math.min(quantile(0.25), highest - 1.0);
  const soft = runsBelow(points, threshold).map((run) => ({
    from: points[run.first].seq,
    to: points[run.last].seq,
    chain: points[run.first].chain,
    residues: run.last - run.first + 1,
    mean: mean(points.slice(run.first, run.last + 1).map((p) => p.score)),
  })).sort((a, b) => a.mean - b.mean);

  const units = (data.units || []).slice().sort((a, b) => a.open_alone - b.open_alone);

  return {
    complete: true,
    label: 'dG open',
    unit: 'kcal/mol',
    model: data.model.id,
    model_label: data.model.label,
    temperature,
    partitions: data.partitions,
    points,
    count: points.length,
    // The global stability the ensemble implies -- the energy of the state with
    // every unit open. Null for the contact model, which has no such state.
    global_dG: data.globalDG,
    native_is_minimum: data.nativeMinimum,
    native_fraction: data.nativeFraction === undefined ? null : data.nativeFraction,
    median: quantile(0.5),
    lowest: values.length ? values[0] : null,
    highest: values.length ? highest : null,
    spread: values.length ? values[values.length - 1] - values[0] : 0,
    // Cooperativity: how much of the molecule shares one stability. One means
    // every residue opens at the same free energy, which is a domain that comes
    // apart all at once; low numbers mean independently breathing pieces, which
    // is what the HDX survey found to vary between domains of the same fold and
    // the same global stability.
    cooperativity: cooperativity(values),
    quartiles: [quantile(0.25), quantile(0.5), quantile(0.75)],
    soft_segments: soft.slice(0, 4),
    units,
    opens_first: units.length ? units[0] : null,
    // What fraction of the ensemble sits in the outermost shell that was
    // enumerated. Small means the states left out cannot matter; large means
    // the truncation is the result and should be said so.
    residual: data.residual || 0,
    states: data.states || 0,
    prolines: points.filter((p) => p.score === null).length,
  };
}

function mean(list) {
  const good = list.filter((v) => v !== null && Number.isFinite(v));
  return good.length ? good.reduce((a, b) => a + b, 0) / good.length : 0;
}

function runsBelow(points, threshold) {
  const runs = [];
  let start = -1;
  for (let i = 0; i <= points.length; i++) {
    const low = i < points.length && points[i].score !== null && points[i].score <= threshold;
    if (low && start < 0) start = i;
    else if (!low && start >= 0) {
      if (i - start >= 3) runs.push({ first: start, last: i - 1 });
      start = -1;
    }
  }
  return runs;
}

/**
 * The fraction of the molecule inside one kcal/mol of the median stability.
 *
 * A two-state domain has almost every residue opening only when the whole thing
 * does, so this is near one. A domain with a floppy subdomain has a population
 * well below the median and this falls.
 */
function cooperativity(sorted) {
  if (sorted.length < 2) return 1;
  const median = sorted[Math.floor(sorted.length / 2)];
  let within = 0;
  for (const value of sorted) if (Math.abs(value - median) <= 1.0) within++;
  return within / sorted.length;
}

// The contact model first, because it is the default. It is the one whose
// coefficients are somebody else's, whose output landed in the measured
// 0.6-9.7 kcal/mol band on the protein where the answer is known, and which
// runs on a 5,000-residue structure as happily as on a 60-residue one. The
// ensemble is the more ambitious model and is offered second: it says which
// segment gives way first and how cooperative the domain is, which the contact
// model cannot, and it pays for that with a global stability that is only good
// to about 9 kcal/mol.
export const OPENING_MODELS = [ContactModel, EnsembleModel];

/** The model classes by id, for the worker. */
export function modelById(id) {
  return OPENING_MODELS.find((model) => model.id === id) || ContactModel;
}

/* --------------------------------------------------- crossing to the worker */

// Backbone atom names are the only ones either model looks up by name, so they
// are the only ones that have to cross. Everything else goes as a typed array.
const BACKBONE_NAMES = new Set(['N', 'CA', 'C', 'O']);

/**
 * The whole structure, flattened into something a worker can be sent.
 *
 * The whole structure and not just the domain: a chain in a complex is
 * protected by the chains packed against it, and that is a real part of the
 * measurement rather than an inconvenience. Scoring a subunit in isolation
 * would predict the exchange of a protein that is not the one on screen.
 */
export function packStructure(structure) {
  const names = new Array(structure.atomCount);
  for (let i = 0; i < structure.atomCount; i++) {
    const name = structure.atomName[i];
    names[i] = BACKBONE_NAMES.has(name) ? name : '';
  }
  return {
    atomCount: structure.atomCount,
    // Copies, because these buffers are then transferred to the worker and
    // transferring the live ones would detach the coordinates the viewport is
    // drawing from. A megabyte of copy against a blank screen.
    x: structure.x.slice(), y: structure.y.slice(), z: structure.z.slice(),
    element: structure.element.slice(),
    residueIndex: structure.residueIndex.slice(),
    atomName: names,
    residues: structure.residues.map((res) => ({
      start: res.start, end: res.end, index: res.index, chainIndex: res.chainIndex,
      name: res.name, seq: res.seq, ss: res.ss, kind: res.kind,
    })),
    chains: structure.chains.map((chain) => ({ id: chain.id })),
  };
}

/** The buffers worth transferring rather than copying. */
export function packedBuffers(packed) {
  return [packed.x.buffer, packed.y.buffer, packed.z.buffer,
    packed.element.buffer, packed.residueIndex.buffer];
}

/** Rebuild enough of a Structure for the models to run against. */
export function unpackStructure(plain) {
  return {
    ...plain,
    residueOfAtom(i) { return this.residues[this.residueIndex[i]]; },
    atomInResidue(res, name) {
      for (let i = res.start; i <= res.end; i++) if (this.atomName[i] === name) return i;
      return -1;
    },
  };
}

/**
 * Pick the domain to analyse: the residues of the given chains, or the largest
 * protein chain when none are named.
 *
 * @returns {{residues: number[], chains: string[]}}
 */
export function chooseDomain(structure, chainIds = null) {
  const wanted = chainIds && chainIds.length ? new Set(chainIds) : null;
  const byChain = new Map();
  for (const res of structure.residues) {
    if (res.kind !== Kind.PROTEIN) continue;
    const chain = structure.chains[res.chainIndex];
    if (wanted && !wanted.has(chain.id)) continue;
    if (!byChain.has(chain.id)) byChain.set(chain.id, []);
    byChain.get(chain.id).push(res.index);
  }
  if (!byChain.size) return { residues: [], chains: [] };
  if (wanted) {
    const residues = [];
    for (const list of byChain.values()) residues.push(...list);
    residues.sort((a, b) => a - b);
    return { residues, chains: [...byChain.keys()] };
  }
  let best = null;
  for (const [id, list] of byChain) {
    if (!best || list.length > best.list.length) best = { id, list };
  }
  return { residues: best.list, chains: [best.id] };
}
