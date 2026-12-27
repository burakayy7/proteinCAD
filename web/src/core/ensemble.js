// What a sampled ensemble says, and what it does not.
//
// A generative model (BioEmu-2, BioEmu-1) answers a sequence or a system with
// many structures rather than one. This module is the arithmetic for reading
// that pile: how far each sample sits from the structure the sequence was
// designed for, how far the samples sit from each other, and how many distinct
// shapes are in there at a stated cutoff.
//
// It is deliberately only arithmetic. It does not know which model made the
// samples, it never fetches anything, and it imports nothing but the two core
// modules that already own the geometry (`pairStructures` for the pairing and
// the heavy-atom fit, `kabschRotation` for the Calpha fit). One implementation
// for both agents, as everything else in web/src/core is: the page runs it
// directly, the server runs it through `tools/agent_core.mjs`, so the two
// cannot report different numbers.
//
// THREE THINGS THIS CANNOT TELL YOU, and every reply says so:
//
//   * It is not molecular dynamics. There is no time, no order of events and
//     no rate. A sample is not a frame; upstream say so themselves -- "the
//     returned frames are independent samples, not a time series".
//   * A population is a sampling frequency, not a Boltzmann weight. BioEmu-2's
//     own model card: sampling frequency "must not be interpreted as a
//     calibrated Boltzmann probability or quantitative free energy".
//   * A cluster is a cut at a threshold somebody chose. Move the threshold and
//     the number of states moves with it, which is why the threshold is in
//     every reply and why `clusters_at` reports the count at three cutoffs
//     rather than one.
//
// And one thing it refuses to do without help: call a number good. The spread
// of an ensemble means nothing on its own, because the same model run on a
// scrambled sequence of the same length also produces a spread. `compare`
// takes that control and reports the difference; with no control the verdict
// says, in a sentence, that nothing has been shown.

import { Kind } from './structure.js';
import { kabschRotation } from './landscape.js';
import { MorphError, pairStructures } from './morph.js';

/** The question cannot be asked of what was handed in. The message is for a person. */
export class EnsembleError extends Error {}

/** The cutoffs a reply is reported at. The middle one is the default. */
export const CLUSTER_CUTOFFS = [1.0, 2.0, 3.0];

export const DEFAULTS = {
  cluster_rmsd: 2.0,          // Angstrom, Calpha, after superposition
  near_rmsd: 2.0,             // "within" the reference at this
  max_samples: 200,           // beyond this the pairwise matrix is the cost
  min_residues: 4,
};

export const ENSEMBLE_IS_NOT_MD = (
  'A sampled ensemble is the output of a learned emulator, not a simulation: there is no time, '
  + 'no order of events, no rate, and no barrier between the shapes below. The populations are '
  + 'how often this model drew each shape, which its own authors say must not be read as a '
  + 'Boltzmann probability or a free energy. Nothing here is a measurement of the protein.'
);

export const NO_CONTROL = (
  'NO CONTROL WAS GIVEN, so nothing here is evidence about this design. The same model run on a '
  + 'scrambled sequence of the same length produces an ensemble too, with a spread and with '
  + 'clusters in it. Run one (`control`) and compare, or report these numbers as a description '
  + 'of the output and not as a result.'
);

function round(value, digits) {
  if (value === null || value === undefined || !Number.isFinite(value)) return null;
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}

function centroidOf(points) {
  const c = [0, 0, 0];
  if (!points.length) return c;
  for (const p of points) { c[0] += p[0]; c[1] += p[1]; c[2] += p[2]; }
  return [c[0] / points.length, c[1] / points.length, c[2] / points.length];
}

function median(values) {
  if (!values.length) return null;
  const ordered = [...values].sort((a, b) => a - b);
  const mid = ordered.length >> 1;
  return ordered.length % 2 ? ordered[mid] : (ordered[mid - 1] + ordered[mid]) / 2;
}

function mean(values) {
  if (!values.length) return null;
  return values.reduce((a, b) => a + b, 0) / values.length;
}

/**
 * Split a multi-model PDB into one text per model, MODEL/ENDMDL as written.
 *
 * Text in, text out: the readers in `web/src/io/` keep the FIRST model only
 * (an NMR ensemble would otherwise stack dozens of copies on top of each
 * other), so a file of samples has to be cut up before it is parsed, and this
 * is the cut. Records outside any MODEL block -- the header, CRYST1, REMARK --
 * are repeated into every model so each piece parses as a file in its own
 * right. TER, END and ENDMDL are not.
 *
 * A multi-model mmCIF is refused by name rather than quietly read as its first
 * model: splitting an `_atom_site` loop by `pdbx_PDB_model_num` means rewriting
 * the loop, which this does not do.
 */
export function splitModels(text, options = {}) {
  const { limit = DEFAULTS.max_samples } = options;
  if (typeof text !== 'string' || !text.trim()) {
    throw new EnsembleError('there is no structure text to split into models.');
  }
  const head = text.slice(0, 4096);
  if (head.trimStart().startsWith('data_') || head.includes('_atom_site.')) {
    throw new EnsembleError('this is mmCIF, and a multi-model mmCIF is not split here: only the '
      + 'first model would be read, which would report an ensemble of one. Ask the run for PDB '
      + 'models, or hand the samples in as separate files.');
  }
  const lines = text.split(/\r?\n/);
  const preamble = [];
  const models = [];
  let current = null;
  let serial = 0;
  for (const line of lines) {
    const record = line.slice(0, 6);
    if (record === 'MODEL ') {
      const number = parseInt(line.slice(10, 14), 10);
      serial += 1;
      current = { model: Number.isFinite(number) ? number : serial, lines: [...preamble] };
      continue;
    }
    if (record === 'ENDMDL') {
      if (current) models.push(current);
      current = null;
      continue;
    }
    if (current) { current.lines.push(line); continue; }
    if (record === 'ATOM  ' || record === 'HETATM' || record === 'TER   ' || record.startsWith('END')) continue;
    preamble.push(line);
  }
  if (current) models.push(current);           // a file whose last ENDMDL is missing
  if (!models.length) {
    throw new EnsembleError('there are no MODEL records in this file, so it holds one structure '
      + 'and not an ensemble. An ensemble is a multi-model PDB, or several files.');
  }
  if (models.length > limit) {
    throw new EnsembleError(`this file holds ${models.length} models and the most that will be `
      + `read at once is ${limit}: every pair is compared with every other, so the work grows `
      + 'with the square of the count. Ask for fewer samples.');
  }
  return models.map((entry) => ({
    model: entry.model,
    text: `${entry.lines.join('\n')}\nEND\n`,
  }));
}

/**
 * The Calpha of every protein residue, with the label each is paired by.
 *
 * Calpha rather than every heavy atom, for the clustering: two samples of one
 * sequence differ mostly in their side chains, and a rotamer flip is not a
 * second state. The heavy-atom number is still reported, from
 * `pairStructures`, which is the pairing the rest of the project uses.
 */
export function caTrace(structure) {
  const points = [];
  const labels = [];
  for (const res of structure.residues || []) {
    if (res.kind !== Kind.PROTEIN) continue;
    const chain = structure.chains[res.chainIndex];
    for (let a = res.start; a <= res.end; a++) {
      if (structure.atomName[a] !== 'CA') continue;
      points.push([structure.x[a], structure.y[a], structure.z[a]]);
      labels.push(`${chain ? chain.id : '?'}${res.seq}`);
      break;
    }
  }
  return { points, labels };
}

/** How compact a set of points is, about its own centroid. */
export function radiusOfGyration(points) {
  if (!points.length) return null;
  const c = centroidOf(points);
  let total = 0;
  for (const p of points) {
    total += (p[0] - c[0]) ** 2 + (p[1] - c[1]) ** 2 + (p[2] - c[2]) ** 2;
  }
  return Math.sqrt(total / points.length);
}

/**
 * Calpha RMSD between two traces after the best rigid superposition.
 *
 * The traces must name the same residues in the same order: samples of one
 * system do, and two files that do not are a different question (pair them
 * with `conformational_shift`, which aligns the sequences first).
 */
export function traceRmsd(a, b) {
  if (a.points.length !== b.points.length) {
    throw new EnsembleError(`these two structures have ${a.points.length} and ${b.points.length} `
      + 'protein Calpha atoms. Samples of one system have the same residues; two different '
      + 'systems are not an ensemble and are not compared here.');
  }
  if (a.points.length < DEFAULTS.min_residues) {
    throw new EnsembleError(`${a.points.length} Calpha atoms is too few to superpose; `
      + `${DEFAULTS.min_residues} is the fewest this will fit.`);
  }
  for (let i = 0; i < a.labels.length; i++) {
    if (a.labels[i] !== b.labels[i]) {
      throw new EnsembleError(`residue ${i + 1} is ${a.labels[i]} in one and ${b.labels[i]} in `
        + 'the other, so these are not samples of the same system.');
    }
  }
  const { matrix } = kabschRotation(a.points, b.points);
  const ca = centroidOf(a.points);
  const cb = centroidOf(b.points);
  let total = 0;
  for (let i = 0; i < a.points.length; i++) {
    const p = [a.points[i][0] - ca[0], a.points[i][1] - ca[1], a.points[i][2] - ca[2]];
    const moved = [
      matrix[0][0] * p[0] + matrix[0][1] * p[1] + matrix[0][2] * p[2] + cb[0],
      matrix[1][0] * p[0] + matrix[1][1] * p[1] + matrix[1][2] * p[2] + cb[1],
      matrix[2][0] * p[0] + matrix[2][1] * p[1] + matrix[2][2] * p[2] + cb[2],
    ];
    total += (moved[0] - b.points[i][0]) ** 2 + (moved[1] - b.points[i][1]) ** 2
      + (moved[2] - b.points[i][2]) ** 2;
  }
  return Math.sqrt(total / a.points.length);
}

/** The full pairwise Calpha RMSD matrix, as a lower triangle filled both ways. */
export function rmsdMatrix(traces) {
  const n = traces.length;
  const matrix = Array.from({ length: n }, () => new Float64Array(n));
  for (let i = 0; i < n; i++) {
    for (let j = i + 1; j < n; j++) {
      const value = traceRmsd(traces[i], traces[j]);
      matrix[i][j] = value;
      matrix[j][i] = value;
    }
  }
  return matrix;
}

/**
 * Group samples whose Calpha RMSD is under `cutoff`, deterministically.
 *
 * Leader clustering in input order: each sample joins the first group whose
 * leader it is within `cutoff` of, and starts a new group otherwise. No random
 * seeding and no k-means, for the reason `findDomains` gives -- the same
 * samples in the same order must give the same groups every run, or a test
 * cannot depend on it.
 *
 * The leader a group is named by is then replaced by its MEDOID (the member
 * with the smallest mean distance to the rest), because the first sample to
 * arrive is not the middle of anything. Membership is not revised after that:
 * re-assigning to medoids and iterating is k-medoids, which converges
 * somewhere that depends on where it started.
 *
 * This is a cut at a distance, not a free-energy basin, and a group of one is
 * reported rather than dissolved: a lone sample far from everything is
 * something to look at.
 */
export function clusterSamples(matrix, cutoff) {
  const groups = [];
  for (let i = 0; i < matrix.length; i++) {
    let joined = false;
    for (const group of groups) {
      if (matrix[i][group.leader] <= cutoff) { group.members.push(i); joined = true; break; }
    }
    if (!joined) groups.push({ leader: i, members: [i] });
  }
  return groups.map((group, index) => {
    let medoid = group.members[0];
    let best = Infinity;
    for (const member of group.members) {
      let total = 0;
      for (const other of group.members) total += matrix[member][other];
      const average = total / group.members.length;
      if (average < best) { best = average; medoid = member; }
    }
    const spread = [];
    for (const member of group.members) {
      if (member !== medoid) spread.push(matrix[member][medoid]);
    }
    return {
      id: index + 1,
      members: group.members,
      size: group.members.length,
      medoid,
      mean_rmsd_to_medoid: round(mean(spread) || 0, 2),
      max_rmsd_to_medoid: round(spread.length ? Math.max(...spread) : 0, 2),
    };
  }).sort((a, b) => b.size - a.size || a.medoid - b.medoid)
    .map((group, index) => ({ ...group, id: index + 1 }));
}

function referenceBlock(samples, traces, reference, near) {
  const rows = [];
  for (let i = 0; i < samples.length; i++) {
    const row = { name: samples[i].name, ca_rmsd: null, heavy_atom_rmsd: null, moves_most: null };
    try {
      row.ca_rmsd = round(traceRmsd(traces[i], reference.trace), 2);
    } catch (error) {
      if (!(error instanceof EnsembleError)) throw error;
      row.why = error.message;
    }
    try {
      const pairing = pairStructures(samples[i].structure, reference.structure);
      row.heavy_atom_rmsd = pairing.rmsd_all;
      row.moves_most = pairing.max_displacement;
      row.paired_residues = pairing.paired_residues;
    } catch (error) {
      if (!(error instanceof MorphError)) throw error;
      row.pairing_problem = error.message;
    }
    rows.push(row);
  }
  const values = rows.map((row) => row.ca_rmsd).filter((v) => v !== null);
  const within = values.filter((v) => v <= near);
  return {
    name: reference.name,
    what_it_is: reference.what || 'the structure the samples are measured against',
    per_sample: rows,
    ca_rmsd: {
      mean: round(mean(values), 2),
      median: round(median(values), 2),
      min: round(values.length ? Math.min(...values) : null, 2),
      max: round(values.length ? Math.max(...values) : null, 2),
      measured_on: values.length,
    },
    within: {
      threshold_A: near,
      samples: within.length,
      fraction: values.length ? round(within.length / values.length, 3) : null,
      note: `how many of the ${values.length} samples are within ${near} \u00c5 Calpha RMSD of `
        + 'this structure. It is a count at a cutoff, not a folded fraction and not a stability.',
    },
  };
}

/**
 * Read an ensemble: the spread, the clusters, and the distance to a reference.
 *
 * `samples` is `[{ name, structure }]`, already parsed. `options.reference` is
 * `{ name, structure, what }` -- the designed state, or the fold the sequence
 * was predicted into -- and is optional: an ensemble has a spread whether or
 * not anything is being compared with it.
 */
export function summariseEnsemble(samples, options = {}) {
  const {
    reference = null,
    cluster_rmsd: clusterRmsd = DEFAULTS.cluster_rmsd,
    near_rmsd: nearRmsd = DEFAULTS.near_rmsd,
  } = options;
  if (!Array.isArray(samples) || samples.length < 2) {
    throw new EnsembleError('an ensemble is two or more samples; '
      + `${Array.isArray(samples) ? samples.length : 0} was given. One structure is a structure.`);
  }
  if (samples.length > DEFAULTS.max_samples) {
    throw new EnsembleError(`${samples.length} samples is more than the ${DEFAULTS.max_samples} `
      + 'this reads at once; every pair is compared with every other.');
  }
  const traces = samples.map((sample, index) => {
    const trace = caTrace(sample.structure);
    if (trace.points.length < DEFAULTS.min_residues) {
      throw new EnsembleError(`sample ${sample.name || index + 1} has `
        + `${trace.points.length} protein Calpha atoms; there is nothing to compare.`);
    }
    return trace;
  });

  const matrix = rmsdMatrix(traces);
  const pairs = [];
  let worst = { pair: null, rmsd: 0 };
  for (let i = 0; i < matrix.length; i++) {
    for (let j = i + 1; j < matrix.length; j++) {
      pairs.push(matrix[i][j]);
      if (matrix[i][j] > worst.rmsd) {
        worst = { pair: [samples[i].name, samples[j].name], rmsd: round(matrix[i][j], 2) };
      }
    }
  }

  const clusters = clusterSamples(matrix, clusterRmsd);
  const atCutoffs = {};
  for (const cutoff of CLUSTER_CUTOFFS) {
    atCutoffs[cutoff.toFixed(1)] = clusterSamples(matrix, cutoff).length;
  }

  const gyration = traces.map((trace) => radiusOfGyration(trace.points));
  const warnings = [];
  if (samples.length < 10) {
    warnings.push(`${samples.length} samples is few. A population from a handful of draws has a `
      + 'wide interval on it, and a shape that was never drawn is not a shape the model excludes.');
  }
  const counts = new Set(traces.map((trace) => trace.points.length));
  if (counts.size > 1) {
    throw new EnsembleError('the samples do not all have the same residues, so they are not '
      + `samples of one system: ${[...counts].join(', ')} Calpha atoms across the set.`);
  }
  if (atCutoffs['1.0'] === samples.length) {
    warnings.push('at 1.0 \u00c5 every sample is its own cluster, so the cluster count at that '
      + 'cutoff is the sample count and says nothing.');
  }

  const reply = {
    samples: samples.length,
    residues: traces[0].points.length,
    names: samples.map((sample) => sample.name),
    spread: {
      mean_pairwise_ca_rmsd: round(mean(pairs), 2),
      median_pairwise_ca_rmsd: round(median(pairs), 2),
      max_pairwise_ca_rmsd: round(pairs.length ? Math.max(...pairs) : null, 2),
      furthest_pair: worst.pair ? worst : null,
      radius_of_gyration: {
        mean: round(mean(gyration), 2),
        min: round(Math.min(...gyration), 2),
        max: round(Math.max(...gyration), 2),
      },
    },
    clusters: clusters.map((group) => ({
      id: group.id,
      size: group.size,
      fraction: round(group.size / samples.length, 3),
      representative: samples[group.medoid].name,
      mean_rmsd_to_representative: group.mean_rmsd_to_medoid,
      max_rmsd_to_representative: group.max_rmsd_to_medoid,
      members: group.members.map((member) => samples[member].name),
      rmsd_to_largest: group.id === 1 ? 0
        : round(matrix[group.medoid][clusters[0].medoid], 2),
    })),
    states_found: clusters.length,
    clusters_at: atCutoffs,
    thresholds: { cluster_rmsd_A: clusterRmsd, near_rmsd_A: nearRmsd, measured_on: 'protein Calpha' },
    method: 'Calpha RMSD after a Kabsch superposition on every pair; leader clustering in input '
      + 'order with medoid representatives; deterministic.',
    warnings,
    not_md: ENSEMBLE_IS_NOT_MD,
  };
  if (reference) {
    reply.to_reference = referenceBlock(samples, traces, {
      ...reference, trace: caTrace(reference.structure),
    }, nearRmsd);
  }
  return reply;
}

/**
 * The design's ensemble against a control's, which is the only part that is
 * evidence about the design.
 *
 * Same discipline as `switch_evidence`'s decoys: a screen that has never been
 * shown to reject anything has not been shown to work. The control is the same
 * model, the same sample count and the same settings on a sequence that should
 * NOT hold a designed shape -- a scrambled sequence of the same length and
 * composition is the usual one.
 *
 * What comes back is a comparison, not a verdict on the protein: if the design
 * and the control have the same spread and the same number of clusters, this
 * run has said nothing about the design, and the verdict says that in those
 * words.
 */
export function compareEnsembles(design, control = null, options = {}) {
  if (!design || typeof design !== 'object' || !Number.isFinite(design.samples)) {
    throw new EnsembleError('`design` must be a summary from summariseEnsemble.');
  }
  if (!control) {
    return {
      has_control: false,
      verdict: NO_CONTROL,
      shown_it_can_fail: false,
    };
  }
  if (!Number.isFinite(control.samples)) {
    throw new EnsembleError('`control` must be a summary from summariseEnsemble.');
  }
  const designSpread = design.spread.mean_pairwise_ca_rmsd;
  const controlSpread = control.spread.mean_pairwise_ca_rmsd;
  const ratio = controlSpread ? round(designSpread / controlSpread, 2) : null;
  const designNear = design.to_reference ? design.to_reference.within.fraction : null;
  const controlNear = control.to_reference ? control.to_reference.within.fraction : null;

  const lines = [];
  const counts = design.samples === control.samples;
  if (!counts) {
    lines.push(`The two were not sampled the same number of times (${design.samples} against `
      + `${control.samples}), so the spreads and the cluster counts are not comparable as they `
      + 'stand: a cluster count grows with the number of draws.');
  }
  if (designSpread !== null && controlSpread !== null) {
    lines.push(`The design's samples sit ${designSpread} \u00c5 from each other on average and `
      + `the control's ${controlSpread} \u00c5 (ratio ${ratio}). `
      + (ratio !== null && ratio > 0.8 && ratio < 1.25
        ? 'Those are the same number: this run has NOT distinguished the design from a sequence '
          + 'that should not fold, and nothing about the design follows from it.'
        : ratio !== null && ratio <= 0.8
          ? 'The design is the tighter of the two, which is the direction a designed sequence '
            + 'should go. It is one comparison on one control.'
          : 'The design is the looser of the two, which is the wrong direction: the control '
            + 'holds its shape better than the design does.'));
  }
  if (designNear !== null && controlNear !== null) {
    lines.push(`${round(designNear * 100, 1)}% of the design's samples are within `
      + `${design.to_reference.within.threshold_A} \u00c5 of its reference, against `
      + `${round(controlNear * 100, 1)}% for the control.`
      + (designNear <= controlNear
        ? ' The control is at least as close to its own reference as the design is, so this '
          + 'measure has not separated them.'
        : ''));
  } else {
    lines.push('Only one of the two was measured against a reference, so the `within` fractions '
      + 'are not compared. Give both a reference to compare them.');
  }
  lines.push(`States at ${design.thresholds.cluster_rmsd_A} \u00c5: ${design.states_found} for `
    + `the design, ${control.states_found} for the control. A control with clusters in it is `
    + 'the normal case and not a fault -- it is the reason a cluster count alone is not a '
    + 'result.');

  return {
    has_control: true,
    shown_it_can_fail: true,
    comparable_sample_counts: counts,
    spread_ratio: ratio,
    design: {
      samples: design.samples,
      mean_pairwise_ca_rmsd: designSpread,
      states_found: design.states_found,
      within_fraction: designNear,
    },
    control: {
      samples: control.samples,
      mean_pairwise_ca_rmsd: controlSpread,
      states_found: control.states_found,
      within_fraction: controlNear,
      what_it_is: options.control_is || 'a control ensemble; what it was is not recorded here',
    },
    verdict: lines.join(' '),
  };
}
