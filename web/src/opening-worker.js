// The unfolding landscape, off the main thread.
//
// The contact model finishes in single-digit milliseconds and does not need to
// be here at all; the app runs that one inline. The ensemble model is the
// reason this file exists: a few hundred surface-area calculations is a second
// on a small domain and eleven on a long chain, which is far too long to hold
// the viewport still for.
//
// Progress is reported per partition rather than per microstate. There is
// nothing to draw until a partition finishes -- every residue's answer moves
// when the boundaries shift -- so a curve that appeared early would be a curve
// that then changed under the cursor.

import { modelById, unpackStructure } from './core/opening.js';

self.onmessage = (event) => {
  const { structure, residues, model, options } = event.data;
  try {
    const Model = modelById(model);
    const revived = unpackStructure(structure);
    const started = performance.now();
    const result = new Model(options).run(revived, residues, (fraction) => {
      self.postMessage({ progress: fraction });
    });
    self.postMessage({
      result,
      done: true,
      computeMs: Math.round(performance.now() - started),
    });
  } catch (error) {
    self.postMessage({ error: error.message || String(error) });
  }
};
