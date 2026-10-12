// The landscape plot: a curve, its wells, and a cursor you can drag.
//
// Inline SVG rather than a chart library, for the same reason three.js is
// vendored and there is no build step: a dependency that has to be fetched is a
// dependency the app cannot be served from a folder without.
//
// The cursor is the point of the whole panel. Dragging it is dragging the
// structure -- `onScrub` turns the rotor, or walks along the sequence -- so the
// plot is a control rather than a picture, and a well is something you can look
// at.
//
// Nothing here knows what either axis means. The scan says what it scored and
// in what units and what its x axis is, and the plot is labelled from that,
// because a geometric packing score and a free energy of opening are different
// numbers against different coordinates and the plot must not imply otherwise.
// The two axis kinds differ in more than their labels: an angle wraps, so the
// curve is closed round the back and 358 degrees is two degrees from zero,
// while a sequence does not and a chain's last residue is not next to its
// first.

import { el, clear } from './dom.js';

// Left padding has to clear the rotated axis caption *and* the widest tick a
// clash-dominated curve produces, which runs to five figures.
const PAD = { left: 64, right: 12, top: 10, bottom: 22 };
const SVG = 'http://www.w3.org/2000/svg';

/** The rotational landscape's x axis: degrees, wrapping. */
export const ANGLE_AXIS = {
  kind: 'angle',
  key: 'angle',
  min: 0,
  max: 360,
  wrap: true,
  ticks: [0, 90, 180, 270, 360],
  format: (value) => `${value}°`,
};

/** An axis along a chain: one tick per point, no wrap. */
export function sequenceAxis(points) {
  const last = Math.max(0, points.length - 1);
  const ticks = [];
  const count = Math.min(6, points.length);
  for (let i = 0; i < count; i++) {
    ticks.push(Math.round((i / Math.max(1, count - 1)) * last));
  }
  return {
    kind: 'sequence',
    key: 'index',
    min: 0,
    max: last,
    wrap: false,
    ticks: [...new Set(ticks)],
    format: (value) => {
      const point = points[Math.round(value)];
      return point ? String(point.seq) : '';
    },
  };
}

function node(tag, attrs) {
  const made = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value !== null && value !== undefined) made.setAttribute(key, String(value));
  }
  return made;
}

export class LandscapePlot {
  constructor(container, { onScrub } = {}) {
    this.container = container;
    this.onScrub = onScrub || (() => {});
    this.points = [];
    this.minima = [];
    this.label = 'score';
    this.unit = '';
    this.cursor = 0;
    this.axis = ANGLE_AXIS;
    this.describe = null;
    this.threshold = null;
    this.width = 600;
    this.height = 150;

    this.svg = node('svg', { class: 'plot', width: '100%', height: '100%' });
    this.readout = el('div.plot-readout');
    container.append(this.svg, this.readout);

    // Pointer capture, so a drag that leaves the plot keeps scrubbing instead
    // of stopping wherever the cursor crossed the edge.
    this.svg.addEventListener('pointerdown', (event) => {
      if (!this.points.length) return;
      this.svg.setPointerCapture(event.pointerId);
      this.dragging = true;
      this.#scrubTo(event);
    });
    this.svg.addEventListener('pointermove', (event) => {
      if (this.dragging) this.#scrubTo(event);
    });
    const stop = (event) => {
      if (!this.dragging) return;
      this.dragging = false;
      if (this.svg.hasPointerCapture(event.pointerId)) {
        this.svg.releasePointerCapture(event.pointerId);
      }
    };
    this.svg.addEventListener('pointerup', stop);
    this.svg.addEventListener('pointercancel', stop);

    this.observer = new ResizeObserver(() => this.draw());
    this.observer.observe(container);
  }

  /**
   * @param {{points: Array, minima: Array, label: string, unit: string,
   *          axis?: object, describe?: (point: object) => Array,
   *          threshold?: number|null, empty?: string}} data
   */
  setData(data) {
    this.points = data.points || [];
    this.minima = data.minima || [];
    this.label = data.label || 'score';
    this.unit = data.unit || '';
    this.period = data.period || 0;
    this.total = data.total || this.points.length;
    this.axis = data.axis || ANGLE_AXIS;
    this.describe = data.describe || null;
    this.threshold = data.threshold === undefined ? null : data.threshold;
    this.empty = data.empty || 'No landscape yet.';
    this.draw();
  }

  setCursor(value) {
    this.cursor = value;
    this.draw();
  }

  /** @deprecated kept so the rotational panel reads the way it always did. */
  setAngle(angle) { this.setCursor(angle); }

  #value(point) {
    return point[this.axis.key];
  }

  #scrubTo(event) {
    const box = this.svg.getBoundingClientRect();
    const inner = Math.max(1, box.width - PAD.left - PAD.right);
    const fraction = Math.min(1, Math.max(0, (event.clientX - box.left - PAD.left) / inner));
    const { min, max } = this.axis;
    // Snapped to a computed sample rather than free: every position between two
    // samples is one nothing was measured at, and a readout showing a score for
    // one would be showing an interpolation as a measurement.
    const nearest = this.#nearest(min + fraction * (max - min));
    if (nearest && this.#value(nearest) !== this.cursor) this.onScrub(this.#value(nearest));
  }

  #nearest(target) {
    const { wrap, min, max } = this.axis;
    const span = max - min;
    let best = null;
    let distance = Infinity;
    for (const point of this.points) {
      const value = this.#value(point);
      // Circular only where the coordinate is: on a sequence the last residue
      // is not adjacent to the first.
      const gap = wrap
        ? Math.abs(((value - target - min + span * 1.5) % span) - span / 2)
        : Math.abs(value - target);
      if (gap < distance) { distance = gap; best = point; }
    }
    return best;
  }

  draw() {
    const box = this.container.getBoundingClientRect();
    const width = Math.max(240, box.width || this.width);
    const height = Math.max(90, (box.height || this.height) - 18);
    this.svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    clear(this.svg);

    const plotWidth = width - PAD.left - PAD.right;
    const plotHeight = height - PAD.top - PAD.bottom;
    const { min, max } = this.axis;
    const span = (max - min) || 1;
    const x = (value) => PAD.left + ((value - min) / span) * plotWidth;

    if (!this.points.length) {
      this.svg.append(node('text', {
        x: width / 2, y: height / 2, 'text-anchor': 'middle', class: 'plot-empty',
      }));
      this.svg.lastChild.textContent = this.empty;
      this.readout.textContent = '';
      return;
    }

    const scores = this.points.map((p) => p.score).filter((v) => v !== null && Number.isFinite(v));
    let low = scores.length ? Math.min(...scores) : 0;
    let high = scores.length ? Math.max(...scores) : 1;
    if (high - low < 1e-9) { high = low + 1; low -= 1; }
    const pad = (high - low) * 0.08;
    low -= pad;
    high += pad;
    const y = (score) => PAD.top + plotHeight * (1 - (score - low) / (high - low));

    // --- the frame and its ticks ---------------------------------------------
    for (const value of this.axis.ticks) {
      this.svg.append(node('line', {
        x1: x(value), y1: PAD.top, x2: x(value), y2: PAD.top + plotHeight, class: 'plot-grid',
      }));
      const label = node('text', {
        x: x(value), y: height - 7, 'text-anchor': 'middle', class: 'plot-tick',
      });
      label.textContent = this.axis.format(value);
      this.svg.append(label);
    }
    // A faint line at every period, which is what makes "eight wells, 45 apart"
    // something you can see rather than something you have to count.
    if (this.period > 0 && this.period < 180) {
      for (let angle = this.period; angle < 360; angle += this.period) {
        this.svg.append(node('line', {
          x1: x(angle), y1: PAD.top, x2: x(angle), y2: PAD.top + plotHeight,
          class: 'plot-period',
        }));
      }
    }
    for (const [score, where] of [[high - pad, 'top'], [low + pad, 'bottom']]) {
      const label = node('text', {
        x: PAD.left - 8, y: where === 'top' ? PAD.top + 9 : PAD.top + plotHeight,
        'text-anchor': 'end', class: 'plot-tick',
      });
      label.textContent = format(score);
      this.svg.append(label);
    }
    const axisLabel = node('text', {
      x: 10, y: PAD.top + plotHeight / 2, class: 'plot-axis',
      transform: `rotate(-90 10 ${PAD.top + plotHeight / 2})`, 'text-anchor': 'middle',
    });
    axisLabel.textContent = this.unit ? `${this.label} (${this.unit})` : this.label;
    this.svg.append(axisLabel);

    // --- the curve -----------------------------------------------------------
    // Where the coordinate wraps, the last sample is adjacent to the first and
    // the line is drawn through the wrap as well: a well sitting on zero should
    // look like a well and not like the curve falling off both ends.
    const ordered = [...this.points].sort((a, b) => this.#value(a) - this.#value(b));
    const path = [];
    let open = false;
    for (const point of ordered) {
      // A residue with no measurement -- a proline has no amide hydrogen to
      // exchange -- breaks the line rather than being drawn as a zero.
      if (point.score === null || !Number.isFinite(point.score)) { open = false; continue; }
      path.push(`${open ? 'L' : 'M'}${x(this.#value(point)).toFixed(1)},${y(point.score).toFixed(1)}`);
      open = true;
    }
    const partial = ordered.length < this.total;
    if (this.axis.wrap && !partial && ordered.length > 1 && open) {
      path.push(`L${x(max).toFixed(1)},${y(ordered[0].score).toFixed(1)}`);
    }
    this.svg.append(node('path', {
      d: path.join(' '), class: partial ? 'plot-line partial' : 'plot-line',
    }));

    // --- the wells -----------------------------------------------------------
    for (const minimum of this.minima) {
      const value = minimum[this.axis.key] !== undefined ? minimum[this.axis.key] : minimum.angle;
      this.svg.append(node('circle', {
        cx: x(value), cy: y(minimum.score), r: minimum.deep ? 3.5 : 2.2,
        class: minimum.deep ? 'plot-min deep' : 'plot-min',
      }));
    }

    // --- the cursor ----------------------------------------------------------
    const current = this.#nearest(this.cursor);
    if (current) {
      this.svg.append(node('line', {
        x1: x(this.#value(current)), y1: PAD.top,
        x2: x(this.#value(current)), y2: PAD.top + plotHeight, class: 'plot-cursor',
      }));
      // A horizontal line at the cursor's own height, where the panel asked for
      // one. On the unfolding landscape that line is the control: everything
      // below it is a piece of the protein that opens more easily than the one
      // under the cursor, and that is what the viewport is colouring.
      if (this.threshold !== null && Number.isFinite(this.threshold)) {
        this.svg.append(node('line', {
          x1: PAD.left, y1: y(this.threshold), x2: PAD.left + plotWidth, y2: y(this.threshold),
          class: 'plot-threshold',
        }));
      }
      if (current.score !== null && Number.isFinite(current.score)) {
        this.svg.append(node('circle', {
          cx: x(this.#value(current)), cy: y(current.score), r: 4, class: 'plot-dot',
        }));
      }
      this.#showReadout(current);
    }
  }

  #showReadout(point) {
    clear(this.readout);
    const bits = this.describe ? this.describe(point) : [
      ['angle', `${point.angle.toFixed(1)}°`],
      [this.label, `${format(point.score)}${this.unit ? ` ${this.unit}` : ''}`],
    ];
    if (!this.describe) {
      if (point.bsa !== undefined) bits.push(['buried', `${Math.round(point.bsa)} Å²`]);
      if (point.clashes !== undefined) bits.push(['clashes', String(point.clashes)]);
      if (point.gap !== null && point.gap !== undefined) bits.push(['gap', `${point.gap.toFixed(2)} Å`]);
    }
    for (const [key, value] of bits) {
      if (value === null || value === undefined) continue;
      this.readout.append(el('span.plot-stat', null,
        el('span.muted', null, key), el('b', null, value)));
    }
  }

  dispose() {
    this.observer.disconnect();
  }
}

export function format(value) {
  if (value === null || !Number.isFinite(value)) return '-';
  const magnitude = Math.abs(value);
  if (magnitude >= 1000) return value.toFixed(0);
  if (magnitude >= 10) return value.toFixed(1);
  return value.toFixed(2);
}

/**
 * The second dimension of a scan, as a strip under the curve.
 *
 * Angle on x -- the same mapping and the same padding as the plot above, so the
 * columns line up with the curve and a well in one is over a well in the other
 * -- and rise on y, one row per height. Colour is the score.
 *
 * Why it earns its place: `rise ±` already computes a surface and the curve
 * shows the best height at each angle, so the panel was drawing a line through
 * data that is two-dimensional. The question that only the surface answers is
 * whether the rotor is free to turn *at every height* or only at one, which for
 * a ring threaded on an axle is the difference between a bearing and a latch.
 *
 * The colour ramp is the accent at varying strength rather than a hue scale:
 * two tokens already carry meaning in this app -- the accent is the curve and
 * `--warn` marks a deep well -- and inventing a third scale would have said
 * something the rest of the panel does not. Bright is well-packed, fading to
 * the panel behind it as the score climbs. The best-rise track is drawn in
 * `--warn` over the top, because that is the line the curve above is plotting
 * and seeing the two together is the whole point.
 */
export class RiseMap {
  constructor(container) {
    this.container = container;
    this.grid = null;
    this.axis = ANGLE_AXIS;
    this.unit = '';
    this.svg = document.createElementNS(SVG, 'svg');
    this.svg.setAttribute('class', 'risemap');
    container.append(this.svg);
    this.observer = new ResizeObserver(() => this.draw());
    this.observer.observe(container);
  }

  setData({ grid, axis, unit }) {
    this.grid = grid || null;
    this.axis = axis || ANGLE_AXIS;
    this.unit = unit || '';
    this.draw();
  }

  draw() {
    const box = this.container.getBoundingClientRect();
    const width = Math.max(240, box.width || 320);
    const grid = this.grid;
    clear(this.svg);
    if (!grid) { this.svg.setAttribute('viewBox', '0 0 1 1'); return; }

    // One row per height, inside a fixed budget: the rise cap is 41 steps, and
    // 41 rows at a comfortable height would be a strip taller than the viewer
    // it sits under. Rows get thinner instead, down to a floor where they are
    // still a band rather than a hairline.
    const ROWS_BUDGET = 96;
    const rowHeight = Math.max(2, Math.min(14,
      Math.floor(ROWS_BUDGET / grid.rises.length)));
    const height = grid.rises.length * rowHeight + 16;
    this.svg.setAttribute('viewBox', `0 0 ${width} ${height}`);

    const plotWidth = width - PAD.left - PAD.right;
    const { min, max } = this.axis;
    const span = (max - min) || 1;
    const x = (value) => PAD.left + ((value - min) / span) * plotWidth;
    // Cell width from the sample spacing, so a coarse scan draws wide cells
    // rather than hairlines with gaps that read as missing data.
    const step = grid.angles.length > 1
      ? (grid.angles[1] - grid.angles[0]) : span / 12;
    const cellWidth = Math.max(1, (step / span) * plotWidth);
    const range = grid.high - grid.low || 1;

    // Ascending rise upward, which is how a height reads.
    const rows = [...grid.rises].reverse();
    rows.forEach((rise, row) => {
      const y = row * rowHeight;
      for (const angle of grid.angles) {
        const score = grid.cell(angle, rise);
        if (score === null) continue;
        const strength = 1 - (score - grid.low) / range;   // 1 = best packed
        this.svg.append(node('rect', {
          x: (x(angle) - cellWidth / 2).toFixed(2),
          y,
          width: cellWidth.toFixed(2),
          height: rowHeight,
          class: 'risemap-cell',
          'fill-opacity': (0.06 + 0.94 * strength ** 1.6).toFixed(3),
        }));
      }
      const label = node('text', {
        x: PAD.left - 6, y: y + rowHeight - 1, 'text-anchor': 'end', class: 'plot-tick',
      });
      label.textContent = rise > 0 ? `+${format(rise)}` : format(rise);
      this.svg.append(label);
    });

    // The track the curve above is plotting.
    const track = grid.angles
      .filter((angle) => grid.best.has(angle))
      .map((angle) => {
        const row = rows.indexOf(grid.best.get(angle).rise);
        return `${x(angle).toFixed(2)},${(row * rowHeight + rowHeight / 2).toFixed(2)}`;
      });
    if (track.length > 1) {
      this.svg.append(node('polyline', { points: track.join(' '), class: 'risemap-best' }));
    }

    const caption = node('text', {
      x: PAD.left, y: height - 4, class: 'plot-axis',
    });
    caption.textContent = `rise Å — colour is ${this.unit || 'score'}, bright is better packed;`
      + ' the line is the height the curve above plots';
    this.svg.append(caption);
  }
}
