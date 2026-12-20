// Rotational landscape scans, run in this tab.
//
// On a laptop `scan_landscape` goes to `ScanStore` and costs minutes of that
// machine's CPU, with a choice of backends. Here it runs in the browser, which
// is where the Motion tab has always run its own scans -- the same
// `GeometricScorer` and the same `descriptors`, so the curve and its barrier
// are not a second opinion, they are the same computation.
//
// WHAT THIS CANNOT DO, AND SAYS SO
//
// Only the geometric backend. PyRosetta is a Python package on a machine and
// there is no machine here, so an interface energy in REU is not merely
// uninstalled, it is unreachable -- `landscape_backends` says it in those
// words, because an agent told "not installed" will suggest installing it and
// an agent told "not reachable from a browser" will report the gap instead.
//
// Scans live for the life of the tab. They are not written into the campaign:
// the curve is cheap to recompute and bulky to store, and what the campaign
// keeps is the descriptor block the agent read, which lands in the transcript
// like any other tool result.

import { GeometricScorer, descriptors, mechanics, scan } from '../core/landscape.js';

/** Angles to score before handing the page back a frame. */
const SLICE = 12;

export class Scans {
  constructor() {
    this.scans = new Map();
    this.next = 1;
  }

  /**
   * Start one scan and return at once, the way the server's does.
   *
   * `scan` in core/landscape.js is synchronous, so a 72-angle sweep of a large
   * assembly would hold the main thread for seconds. It is run a slice of
   * angles at a time with a yield between, which keeps the tab responsive --
   * including the polling that `wait_for` does, which would otherwise never
   * get a turn to observe its own progress.
   */
  start({ name, rotor, axle, axis, angles, rises, expected, atoms }) {
    const id = `scan-${this.next}`;
    this.next += 1;
    const state = {
      id,
      name,
      status: 'running',
      progress: 0,
      total: angles.length * rises.length,
      atoms,
      backend: 'geometric',
      started: Date.now() / 1000,
      points: [],
      axis: {
        direction: axis.direction,
        point: axis.point,
        measured: Boolean(axis.measured),
        rotor_fold: axis.rotorFold,
        axle_fold: axis.axleFold,
      },
      expected_period: expected,
    };
    this.scans.set(id, state);

    (async () => {
      try {
        for (let at = 0; at < angles.length; at += SLICE) {
          if (state.status === 'cancelled') return;
          scan(rotor, axle, axis, angles.slice(at, at + SLICE), rises, (point) => {
            state.points.push(point);
            state.progress = state.points.length;
          });
          await new Promise((resolve) => { setTimeout(resolve, 0); });
        }
        state.points.sort((a, b) => (a.angle - b.angle) || (a.rise - b.rise));
        state.descriptors = descriptors(state.points, expected);
        // The derivatives of the same curve -- torque, stiffness, step, travel
        // -- in the only unit a browser scan has, which is an arbitrary one.
        // The agent reads them from the same reply as the descriptors so it
        // cannot report a barrier without the slope that goes with it.
        state.mechanics = mechanics(state.points, GeometricScorer.unit);
        state.status = 'done';
      } catch (error) {
        state.status = 'failed';
        state.error = error.message;
      } finally {
        if (!state.finished) state.finished = Date.now() / 1000;
      }
    })();

    return {
      scan: id,
      status: state.status,
      total: state.total,
      atoms,
      note: 'use wait_for with this scan id, then scan_status',
    };
  }

  status(id, points = false) {
    const state = this.scans.get(String(id));
    if (!state) return { exists: false };
    const { points: rows, ...rest } = state;
    return {
      exists: true,
      ...rest,
      elapsed: Number((((state.finished || Date.now() / 1000) - state.started)).toFixed(1)),
      points: points ? rows : rows,
    };
  }

  cancel(id) {
    const state = this.scans.get(String(id));
    if (state && state.status === 'running') {
      state.status = 'cancelled';
      state.finished = Date.now() / 1000;
    }
    return this.status(id);
  }
}
