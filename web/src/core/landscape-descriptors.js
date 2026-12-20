// What the curve says: minima, barriers, period and asymmetry.
//
// Mirrors `descriptors()` in proteincad/landscape.py exactly, including the
// three things it is careful about -- each of which is a way to read a theorem
// as a result:
//
//   * the period is not 360 over the strongest frequency. A curve of period 45
//     degrees has power at orders 8, 16, 24 -- every multiple of 8 -- and which
//     is largest is the shape of one well, not the spacing of them.
//   * a scan too coarse to carry the frequency has not failed the symmetry
//     check, it has not run it.
//   * asymmetry is unavailable, not zero, when there is one minimum per period:
//     the barrier leaving a well forwards and the barrier leaving its neighbour
//     backwards are then the same peak.
//
// Split from landscape.js so the arithmetic that reads a finished curve can be
// tested, and read, without the scan around it.

/**
 * @param {Array<{angle: number, score: number, clashes?: number}>} points
 * @param {number} expected  the period symmetry forces, or 0 if unknown
 */
export function descriptors(points, expected = 0) {
  // The one-dimensional landscape: the best rise at each angle, which with no
  // translation scan is simply each angle.
  const byAngle = new Map();
  for (const row of points) {
    const current = byAngle.get(row.angle);
    if (!current || row.score < current.score) byAngle.set(row.angle, row);
  }
  const ordered = [...byAngle.values()].sort((a, b) => a.angle - b.angle);
  const n = ordered.length;
  if (n < 4) return { minima: [], complete: false };

  const scores = ordered.map((row) => row.score);
  const angles = ordered.map((row) => row.angle);
  const low = Math.min(...scores);
  const high = Math.max(...scores);
  const span = high - low;

  // Minima, circularly. `<=` on one side and `<` on the other, so a
  // flat-bottomed well reports one minimum rather than every sample along it.
  const indices = [];
  for (let i = 0; i < n; i++) {
    const before = scores[(i - 1 + n) % n];
    const after = scores[(i + 1) % n];
    if (scores[i] <= before && scores[i] < after) indices.push(i);
  }

  const minima = indices.map((i, position) => {
    const forward = peakBetween(scores, i, indices[(position + 1) % indices.length], +1);
    const reverse = peakBetween(scores, i, indices[(position - 1 + indices.length) % indices.length], -1);
    return {
      angle: angles[i],
      score: scores[i],
      bsa: ordered[i].bsa,
      clashes: ordered[i].clashes,
      rise: ordered[i].rise ?? 0,
      forward_barrier: round(forward - scores[i], 4),
      reverse_barrier: round(reverse - scores[i], 4),
      prominence: round(Math.min(forward, reverse) - scores[i], 4),
    };
  });

  const threshold = 0.1 * span;
  for (const minimum of minima) minimum.deep = minimum.prominence >= threshold;
  const deep = minima.filter((m) => m.deep);

  // One discrete Fourier coefficient per order, on the mean-removed curve.
  const mean = scores.reduce((a, b) => a + b, 0) / n;
  const centred = scores.map((s) => s - mean);
  const power = [];
  for (let k = 1; k <= n >> 1; k++) {
    let real = 0;
    let imaginary = 0;
    for (let j = 0; j < n; j++) {
      const phase = (-2 * Math.PI * k * j) / n;
      real += centred[j] * Math.cos(phase);
      imaginary += centred[j] * Math.sin(phase);
    }
    power.push([real * real + imaginary * imaginary, k]);
  }
  const total = power.reduce((sum, [p]) => sum + p, 0) || 1;
  let dominant = power[0] ? power[0][1] : 1;
  let bestPower = power[0] ? power[0][0] : 0;
  for (const [p, k] of power) if (p > bestPower) { bestPower = p; dominant = k; }

  // The period is measured by shifting the curve onto itself, not read out of
  // the transform. The strongest order is the shape of one well rather than the
  // spacing of them, and a sharp curve's harmonics alias back down past the
  // Nyquist limit -- a 45-degree period sampled every 10 degrees puts its 32nd
  // order onto the 4th, which looks exactly like a 90-degree period.
  const shift = periodShift(scores, span);
  const order = shift && n % shift === 0 ? Math.max(1, n / shift) : 1;
  const measuredPeriod = (360 * shift) / n;

  const expectedOrder = expected ? Math.round(360 / expected) : 0;
  const expectedEntry = power.find(([, k]) => k === expectedOrder);
  // The period has to land on the sample grid to be compared with itself at
  // all, and has to be under the Nyquist limit to be seen.
  const stepDegrees = 360 / n;
  const onGrid = Boolean(expected)
    && Math.abs(expected / stepDegrees - Math.round(expected / stepDegrees)) < 1e-6;
  const resolvable = onGrid && Boolean(expectedOrder) && 2 * expectedOrder < n;

  const forwards = minima.map((m) => m.forward_barrier);
  const reverses = minima.map((m) => m.reverse_barrier);
  const perPeriod = order ? minima.length / order : 0;
  let asymmetry = null;
  if (minima.length && perPeriod > 1.0001) {
    const pairs = forwards.map((f, i) => [f, reverses[i]]).filter(([f, r]) => f + r > 1e-9);
    if (pairs.length) {
      asymmetry = round(pairs.reduce((sum, [f, r]) => sum + (f - r) / (f + r), 0) / pairs.length, 4);
    }
  }

  // Where the structure as it arrived sits in its own landscape. For anything
  // experimental this needs no reference curve: the deposited orientation is
  // the one nature or the refinement picked, so a scorer worth trusting should
  // put it at or near the bottom.
  const atZero = byAngle.get(0);
  const deposited = atZero ? {
    score: atZero.score,
    rank: scores.filter((s) => s < atZero.score).length + 1,
    of: n,
    is_minimum: minima.some((m) => m.angle === 0),
  } : null;

  const clashFree = ordered.filter((row) => !row.clashes).length;

  return {
    complete: true,
    samples: n,
    step: round(360 / n, 4),
    minima,
    deposited,
    clash_free_fraction: round(clashFree / n, 4),
    deep_count: deep.length,
    lesser_count: minima.length - deep.length,
    prominence_threshold: round(threshold, 4),
    range: round(span, 4),
    best: minima.length ? minima.reduce((a, b) => (a.score <= b.score ? a : b)).angle : null,
    period_order: order,
    period: round(measuredPeriod, 4),
    dominant_order: dominant,
    dominant_power: round(bestPower / total, 4),
    period_power: round(power.filter(([, k]) => order && k % order === 0)
      .reduce((sum, [p]) => sum + p, 0) / total, 4),
    expected_period: expected ? round(expected, 4) : 0,
    expected_period_power: expectedEntry ? round(expectedEntry[0] / total, 4) : null,
    period_resolvable: resolvable,
    period_matches_symmetry: resolvable && Math.abs(measuredPeriod - expected) < 1e-6,
    period_note: !expected || resolvable ? '' : (onGrid
      ? `${n} samples cannot resolve ${expectedOrder} wells a turn — scan at `
        + `${fineEnough(expectedOrder, expected)}° or finer to check the period`
      : `a period of ${trim(expected)}° is not a whole number of ${trim(stepDegrees)}° steps, `
        + 'so this scan never compares the curve with itself a period apart — scan at '
        + `${fineEnough(expectedOrder, expected)}° to check it`),
    barrier_mean: forwards.length ? round(forwards.reduce((a, b) => a + b, 0) / forwards.length, 4) : null,
    barrier_max: forwards.length ? round(Math.max(...forwards), 4) : null,
    minima_per_period: round(perPeriod, 3),
    asymmetry,
    asymmetry_note: asymmetry !== null ? '' : (minima.length
      ? 'one minimum per period: forward and reverse barriers are the same peak, '
        + 'so the measure is zero by construction rather than by measurement'
      : 'no wells to compare'),
  };
}

/* ------------------------------------------------------------- the mechanics */

// 1 kcal/mol is 4184 / 6.02214076e23 = 6.9477e-21 J. Read over an angle that is
// a torque and over a length a force, so these two constants are one number
// twice -- see `mechanics()` in proteincad/landscape.py, which this mirrors.
export const KCAL_IN_PN_NM = 6.9477;
export const KCAL_PER_A_IN_PN = 69.477;

// The share of the whole depth range a part may slide through and still count
// as travel rather than as climbing. The same tenth deep wells are cut at.
export const TRAVEL_SHARE = 0.1;

/**
 * Torque, stiffness, step and travel, differentiated off a finished scan.
 *
 * The curve `descriptors()` reads is a potential, and a potential's derivatives
 * are the mechanics: the slope is a torque, the curvature at the bottom of a
 * well is a torsional spring constant, the spacing of the wells is a step, the
 * depth of one is the work it costs to leave it. Along the rise the same three
 * are an axial force, an axial stiffness and a travel -- which is the
 * vocabulary a piston is specified in rather than a rotor.
 *
 * Nothing here is a new measurement; it is arithmetic on a scan that has
 * already run. Two honesties carried in the reply rather than left to the
 * reader: the unit is whichever scorer ran, and with the geometric one it is
 * arbitrary, so `physical` is null unless the scores were kcal/mol; and these
 * are rigid-body derivatives, so every stiffness and barrier is an upper bound
 * on one that could repack.
 *
 * Mirrors `mechanics()` in proteincad/landscape.py exactly -- same reduction,
 * same differences, same keys. tools/check.mjs asserts this side against
 * tools/fixtures/landscape-d8c4.json and tools/check_server.py asserts that one.
 *
 * @param {Array<{angle: number, score: number, rise?: number}>} points
 * @param {string} unit  the scorer's unit, from the scan's `backend`
 */
export function mechanics(points, unit = '') {
  // The same reduction `descriptors()` makes, so both describe one curve.
  const byAngle = new Map();
  for (const row of points) {
    const current = byAngle.get(row.angle);
    if (!current || row.score < current.score) byAngle.set(row.angle, row);
  }
  const ordered = [...byAngle.values()].sort((a, b) => a.angle - b.angle);
  const n = ordered.length;
  if (n < 4) {
    return { complete: false, why: 'fewer than four angles: there is no slope to take yet' };
  }

  // A central difference is only a derivative on an even grid, and a partial
  // scan does not have one -- so it is told so rather than differentiated
  // across its gaps.
  const step = 360 / n;
  const angles = ordered.map((row) => row.angle);
  for (let i = 0; i < n; i++) {
    if (Math.abs(angles[i] - i * step) > 1e-6) {
      return {
        complete: false,
        why: `the ${n} angles scanned are not an even grid, so a slope along them would be `
          + 'taken across gaps -- let the scan finish',
      };
    }
  }

  const scores = ordered.map((row) => row.score);

  // Deep wells are not re-defined here: `descriptors()` owns what counts as
  // one, and asking it is how the two cannot disagree about which wells a
  // stroke is measured between.
  const read = descriptors(points, 0);
  const span = read.range;
  const deep = read.minima.filter((m) => m.deep);

  // Torque is minus the slope: the curve pushes downhill. Circular, because the
  // last angle is adjacent to the first.
  const torque = [];
  for (let i = 0; i < n; i++) {
    torque.push(-(scores[(i + 1) % n] - scores[(i - 1 + n) % n]) / (2 * step));
  }
  let peak = 0;
  for (let i = 0; i < n; i++) if (Math.abs(torque[i]) > Math.abs(torque[peak])) peak = i;

  const indexOf = new Map(angles.map((angle, i) => [angle, i]));
  const wells = [];
  for (const well of deep) {
    const i = indexOf.get(well.angle);
    if (i === undefined) continue;
    wells.push({
      angle: well.angle,
      // d2G/dtheta2 at the bottom: the torsional spring constant of the well.
      stiffness: round((scores[(i + 1) % n] - 2 * scores[i] + scores[(i - 1 + n) % n])
        / (step * step), 6),
      work_to_leave: well.prominence,
    });
  }

  // The step: how far round it is from one deep well to the next. One well a
  // turn is a stroke of the whole turn, which is why a zero gap reads as 360.
  let stroke = null;
  if (deep.length) {
    let sum = 0;
    for (let position = 0; position < deep.length; position++) {
      const ahead = deep[(position + 1) % deep.length];
      const gap = modulo(ahead.angle - deep[position].angle, 360);
      sum += gap || 360;
    }
    stroke = round(sum / deep.length, 3);
  }

  const work = wells.length
    ? round(wells.reduce((sum, w) => sum + w.work_to_leave, 0) / wells.length, 4) : null;
  const stiffnesses = wells.map((w) => w.stiffness);
  const axial = axialOf(points, span);

  return {
    complete: true,
    unit: unit || 'a.u.',
    torque_unit: `${unit || 'a.u.'}/deg`,
    stiffness_unit: `${unit || 'a.u.'}/deg²`,
    peak_torque: round(Math.abs(torque[peak]), 6),
    peak_torque_angle: angles[peak],
    wells,
    mean_stiffness: stiffnesses.length
      ? round(stiffnesses.reduce((a, b) => a + b, 0) / stiffnesses.length, 6) : null,
    stroke,
    steps_per_turn: deep.length,
    work_per_step: work,
    axial,
    physical: physicalOf(unit, Math.abs(torque[peak]), work, axial),
    note: unit === 'kcal/mol'
      ? 'in kcal/mol off a rigid scan: nothing repacked, so every barrier and stiffness '
        + 'here is an upper bound on the real one'
      : `in ${unit || 'arbitrary units'}, so only the shape means anything -- ratios between `
        + 'orientations of one design are real, the absolute numbers are not, and none of it '
        + 'compares with a measured torque. The rosetta backend is what puts kcal/mol on this.',
  };
}

/**
 * The same three derivatives along the rise, which is a piston's coordinate.
 *
 * Read down one angle rather than averaged over all of them, because a slide
 * happens at an orientation: a part free to move axially only where it is also
 * turned correctly is the interesting case, and a mean over angles hides
 * exactly that. Null for a scan with no rise in it.
 */
function axialOf(points, span) {
  const rises = [...new Set(points.map((row) => row.rise ?? 0))].sort((a, b) => a - b);
  if (rises.length < 2) return null;

  let best = points[0];
  for (const row of points) if (row.score < best.score) best = row;
  const at = best.angle;
  const column = points.filter((row) => row.angle === at)
    .sort((a, b) => (a.rise ?? 0) - (b.rise ?? 0));
  const heights = column.map((row) => row.rise ?? 0);
  if (heights.length < 2) return null;
  const dz = heights[1] - heights[0];
  for (let i = 0; i < heights.length; i++) {
    if (!(dz > 0) || Math.abs(heights[i] - (heights[0] + i * dz)) > 1e-6) {
      return { at_angle: at, complete: false,
        why: 'the heights scanned at this angle are not an even grid' };
    }
  }

  const values = column.map((row) => row.score);
  const count = values.length;
  let lowest = 0;
  for (let i = 0; i < count; i++) if (values[i] < values[lowest]) lowest = i;

  // Interior central differences only. A one-sided difference at the end of a
  // scanned range is a different quantity with the same name.
  let force = null;
  let forceAt = null;
  for (let i = 1; i < count - 1; i++) {
    const value = -(values[i + 1] - values[i - 1]) / (2 * dz);
    if (force === null || Math.abs(value) > Math.abs(force)) { force = value; forceAt = heights[i]; }
  }

  let stiffness = null;
  if (lowest > 0 && lowest < count - 1) {
    stiffness = round((values[lowest + 1] - 2 * values[lowest] + values[lowest - 1]) / (dz * dz), 6);
  }

  // Travel: how far it slides from the bottom before it has paid a tenth of the
  // whole depth range. The contiguous run around the minimum, so a second well
  // further up the axis is not counted as somewhere this one can reach.
  const threshold = values[lowest] + TRAVEL_SHARE * span;
  let low = lowest;
  let high = lowest;
  while (low > 0 && values[low - 1] <= threshold) low--;
  while (high < count - 1 && values[high + 1] <= threshold) high++;
  const clipped = low === 0 || high === count - 1;

  return {
    complete: true,
    at_angle: at,
    rise_span: [heights[0], heights[heights.length - 1]],
    rise_step: round(dz, 4),
    rise_at_minimum: heights[lowest],
    force_peak: force === null ? null : round(Math.abs(force), 6),
    force_peak_at_rise: forceAt,
    stiffness,
    travel: round(heights[high] - heights[low], 4),
    travel_threshold: round(TRAVEL_SHARE * span, 4),
    clipped,
    note: 'read down the best angle, not averaged over them: a slide happens at an orientation'
      + (clipped
        ? ', and this one runs to the end of the heights scanned, so the travel is a lower '
          + 'bound -- widen the rise range'
        : (high === low
          // A travel of zero is a statement about the scan as much as about the
          // assembly: the neighbouring height already costs more than the
          // threshold, so whatever it can slide is finer than one step.
          ? `. The travel is under one ${trim(dz)} A step, which is as fine as this scan can `
            + 'say -- scan a smaller rise step to resolve it'
          : '')),
  };
}

/**
 * The same numbers in pN nm, when the scorer produced kcal/mol.
 *
 * Null otherwise, and that is the whole reason this is a separate field: a
 * packing score converted into piconewtons would look exactly like a
 * measurement and be nothing of the kind.
 */
function physicalOf(unit, peakTorque, work, axial) {
  if (unit !== 'kcal/mol') return null;
  const force = axial ? axial.force_peak : null;
  return {
    torque_peak_pn_nm: round(peakTorque * (180 / Math.PI) * KCAL_IN_PN_NM, 4),
    work_per_step_pn_nm: work === null ? null : round(work * KCAL_IN_PN_NM, 4),
    axial_force_peak_pn: force === null || force === undefined
      ? null : round(force * KCAL_PER_A_IN_PN, 4),
    note: '1 kcal/mol is 6.9477 pN nm; over an Angstrom, 69.477 pN',
  };
}

/** Positive remainder, which `%` is not for a negative left-hand side. */
function modulo(value, by) { return ((value % by) + by) % by; }

/** The highest point on the way from one index to another, circularly. */
function peakBetween(scores, start, stop, direction) {
  const n = scores.length;
  let peak = scores[start];
  let i = start;
  for (let step = 0; step < n; step++) {
    i = (i + direction + n) % n;
    if (scores[i] > peak) peak = scores[i];
    if (i === stop) break;
  }
  return peak;
}

const PERIOD_TOLERANCE = 0.02;  // of the depth range, when matching a shifted curve

/**
 * The smallest whole-sample shift that maps the curve onto itself.
 *
 * Returns the sample count when nothing smaller works, which is the honest
 * answer for a landscape with no repeat in it. A flat curve matches at every
 * shift and would otherwise report the finest period the sampling allows.
 */
function periodShift(scores, span) {
  const n = scores.length;
  if (span <= 1e-12) return n;
  const tolerance = PERIOD_TOLERANCE * span;
  for (let shift = 1; shift < n; shift++) {
    if (n % shift) continue;  // a period has to divide the turn a whole number of times
    let matches = true;
    for (let j = 0; j < n; j++) {
      if (Math.abs(scores[j] - scores[(j + shift) % n]) > tolerance) { matches = false; break; }
    }
    if (matches) return shift;
  }
  return n;
}

/** The coarsest step that resolves `order` wells and divides the period. */
function fineEnough(order, period = 0) {
  for (const step of [45, 30, 20, 15, 10, 5, 2, 1]) {
    if (order && 2 * order >= 360 / step) continue;
    if (period && Math.abs(period / step - Math.round(period / step)) > 1e-6) continue;
    return step;
  }
  return 1;
}

function trim(value) { return String(Math.round(value * 1000) / 1000); }

function round(value, digits) {
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}

/**
 * The (angle, rise) grid a two-dimensional scan produces, reduced for drawing.
 *
 * A scan with `rise ±` set scores a surface, not a curve -- every angle at
 * several heights -- and the curve above the plot shows only the best height at
 * each angle. That is the right summary and it throws away the finding that
 * matters most for a rotor: an assembly can be free to turn *only* at one
 * height, and a curve that takes the minimum per angle cannot show you that.
 *
 * Pure, and here rather than in the plot, so it is testable in node like the
 * rest of `core/`. Returns null for a one-dimensional scan, which is the signal
 * to draw nothing rather than a strip one cell tall.
 *
 *   rises        every distinct height, ascending
 *   angles       every distinct angle, ascending
 *   cell(a, r)   the score at that pair, or null where nothing was scored yet
 *   best         the rise with the lowest score at each angle -- the track the
 *                curve above is actually plotting
 *   low, high    the score range over the whole grid, for the colour scale
 */
export function riseGrid(points) {
  const rises = [...new Set((points || []).map((p) => Number(p.rise) || 0))].sort((a, b) => a - b);
  if (rises.length < 2) return null;
  const angles = [...new Set(points.map((p) => Number(p.angle) || 0))].sort((a, b) => a - b);

  const at = new Map();
  let low = Infinity;
  let high = -Infinity;
  for (const point of points) {
    const score = point.score;
    if (score === null || !Number.isFinite(score)) continue;
    at.set(`${Number(point.angle) || 0}|${Number(point.rise) || 0}`, score);
    if (score < low) low = score;
    if (score > high) high = score;
  }
  if (!at.size) return null;

  const best = new Map();
  for (const angle of angles) {
    let pick = null;
    for (const rise of rises) {
      const score = at.get(`${angle}|${rise}`);
      if (score === undefined) continue;
      if (pick === null || score < pick.score) pick = { rise, score };
    }
    if (pick) best.set(angle, pick);
  }

  return {
    rises,
    angles,
    low,
    high: high - low < 1e-9 ? low + 1 : high,
    cell: (angle, rise) => {
      const score = at.get(`${angle}|${rise}`);
      return score === undefined ? null : score;
    },
    best,
  };
}
