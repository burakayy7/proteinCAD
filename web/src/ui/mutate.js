// The Mutate section of the inspector: pick a residue, pick an amino acid, see
// an instant model, ask for a real prediction, see what moved.
//
// Three different things sit in this panel and the wording keeps them apart.
//
//   The INSTANT swap (core/mutate.js) is a side chain placed on the fixed
//   backbone: a model, not a prediction. It says where a different residue could
//   sit and whether it would clash, in a few milliseconds, with no server.
//
//   The PREDICTION is two jobs on the GPU -- the original and the mutant, the
//   same seed and settings -- so that the only difference between them is the
//   substitution. It needs a server that can predict, and an account that may
//   use it; when it cannot be sent the preview is left exactly as it was and the
//   reason is said in plain words.
//
//   The SHIFT (core/shift.js) is how far the mutant prediction sits from the wild
//   type prediction, next to how far two wild-type samples sit from each other.
//   It is not a stability change, an affinity or an effect on function, and
//   "nothing moved" is what most single substitutions give and is not evidence
//   of no effect. Every sentence about it is the module's, passed through.
//
// This file draws and decides; it does not touch three.js. The overlay in the
// scene and the colouring of a predicted structure are `app.mutationPreview`
// (render/mutatePreview.js). The engines are injectable (`deps`) so that
// tools/check_mutate_ui.mjs can count calls and force failures.

import { el, clear, fixed } from './dom.js';
import { Kind } from '../core/structure.js';
import { maskForResidue } from '../core/selection.js';
import * as mutate from '../core/mutate.js';
import * as shiftModule from '../core/shift.js';
import { RESIDUE_PALETTE, SHIFT_STOPS, hexString } from '../render/colors.js';

const { AMINO } = mutate;
const { ShiftError } = shiftModule;

/** What the instant swap is, in the words the module itself uses. */
export const INSTANT = 'A side chain placed on the fixed backbone: a model, not a prediction.';

/** More than a handful of samples is a longer GPU run, not a better question. */
export const SAMPLES = { min: 1, max: 4, fallback: 2 };

const GROUPS = [
  { id: 'hydrophobic', label: 'Hydrophobic', letters: 'AVLIM' },
  { id: 'aromatic', label: 'Aromatic', letters: 'FWY' },
  { id: 'polar', label: 'Polar', letters: 'STNQC' },
  { id: 'basic', label: 'Basic', letters: 'KRH' },
  { id: 'acidic', label: 'Acidic', letters: 'DE' },
  { id: 'special', label: 'Special', letters: 'GP' },
];

const MARK = { queued: '○', running: '◐', done: '●', failed: '✕', cancelled: '–' };
const busy = (job) => job && (job.status === 'queued' || job.status === 'running');

const ENGINE = {
  scanResidue: mutate.scanResidue,
  parseMutations: mutate.parseMutations,
  mutateStructure: mutate.mutateStructure,
  compareMutant: shiftModule.compareMutant,
  // Never 0: the server draws its own seed for 0, and two jobs that each drew
  // one are not a comparison.
  seed: () => 1 + Math.floor(Math.random() * 2147483646),
  group: () => `mut-${Date.now().toString(36)}`,
  // The first scan of a residue is a few milliseconds; the tiles are drawn first.
  defer: (fn) => setTimeout(fn, 0),
};

/* ------------------------------------------------------------ small pieces */

const RESIDUE_ONLY = /^(?:([A-Za-z0-9]+)[-:])?(-?\d+)([A-Za-z]?)$/;

const keyOf = (c) => `${c.chain}-${c.number}${c.insertion || ''}`;
const lettersOf = (name) => AMINO.threeToOne[name] || '?';

function residueLabel(structure, res) {
  const chain = structure.chains[res.chainIndex];
  return `${chain ? chain.id : '?'} ${res.seq}${String(res.insCode || '').trim()} ${res.name}`;
}

function indexOfResidue(structure, res) {
  return structure.residues[res.index] === res ? res.index : structure.residues.indexOf(res);
}

function findResidue(structure, chain, number, insertion = '') {
  for (let i = 0; i < structure.residues.length; i++) {
    const res = structure.residues[i];
    const owner = structure.chains[res.chainIndex];
    if (owner && owner.id === chain && res.seq === number
      && String(res.insCode || '').trim().toUpperCase() === insertion.toUpperCase()) return i;
  }
  return -1;
}

/**
 * `resi` ranges for the residues of a prediction that held still, in the
 * selection language the Motion tab reads ("(chain A and resi 1-44,52-76)").
 */
export function coreSelection(rows) {
  const byChain = new Map();
  for (const row of rows || []) {
    if (!row.core) continue;
    if (!byChain.has(row.chain)) byChain.set(row.chain, new Set());
    byChain.get(row.chain).add(row.number);
  }
  const parts = [];
  for (const [chain, set] of byChain) {
    const numbers = [...set].sort((a, b) => a - b);
    const ranges = [];
    for (let k = 0; k < numbers.length;) {
      let end = k;
      while (end + 1 < numbers.length && numbers[end + 1] === numbers[end] + 1) end++;
      ranges.push(end > k ? `${numbers[k]}-${numbers[end]}` : String(numbers[k]));
      k = end + 1;
    }
    parts.push(`(chain ${chain} and resi ${ranges.join(',')})`);
  }
  return parts.join(' or ');
}

/**
 * The shift of each residue of `structure`, from compareMutant's per-baseline
 * `values`: residues are matched by chain, number and insertion code, so the
 * mutant's residue order need not be the wild type's. Only numbers compareMutant
 * produced are in it.
 */
export function valuesFor(structure, result) {
  const out = new Array(structure.residues.length).fill(null);
  const where = new Map();
  structure.residues.forEach((res, index) => {
    if (res.kind !== Kind.PROTEIN) return;
    const chain = structure.chains[res.chainIndex];
    where.set(`${chain ? chain.id : '?'}|${res.seq}|${String(res.insCode || '').trim()}`, index);
  });
  for (const row of result.residues || []) {
    const index = where.get(`${row.chain}|${row.number}|${row.insertion || ''}`);
    if (index !== undefined && result.values[row.index] !== undefined) out[index] = result.values[row.index];
  }
  return out;
}

/**
 * The prediction pairs in a job list: one entry per mutant job, with the
 * wild-type job it shares a `source.group` with. Rebuilt from the list alone, so
 * a pair sent before a reload is still there after it.
 */
export function pairsIn(jobs) {
  const byGroup = new Map();
  for (const job of jobs || []) {
    if (!job || job.kind !== 'predict' || !job.source || !job.source.group) continue;
    const group = job.source.group;
    if (!byGroup.has(group)) byGroup.set(group, { baseline: null, mutants: [] });
    const entry = byGroup.get(group);
    const mutated = Array.isArray(job.source.mutations) && job.source.mutations.length > 0;
    // The list is newest first, so the first of each kind is the latest.
    if (mutated) entry.mutants.push(job);
    else if (!entry.baseline) entry.baseline = job;
  }
  const out = [];
  for (const [group, { baseline, mutants }] of byGroup) {
    for (const mutant of mutants) {
      out.push({ key: `${group}/${mutant.id}`, group, baseline, mutant });
    }
  }
  return out;
}

const nameOf = (mutations) => (mutations || [])
  .map((m) => `${lettersOf(m.from)}${m.number}${m.insertion || ''}${lettersOf(m.to)}`).join(' ');

/** Words a person can act on, for what a failed send says. */
export function plainFailure(error, app) {
  const said = String((error && error.message) || error || 'it failed');
  if (/server returned (401|403)\b/.test(said)) {
    const why = app && typeof app.predictBlocker === 'function' ? app.predictBlocker() : '';
    return `${why || 'The server would not take it: sign in, or this account may not be allowed to use the GPU.'} (${said})`;
  }
  if (/server returned 404\b|no route/i.test(said)) {
    return `This server has no way to predict a complex (${said}). The instant preview still works.`;
  }
  if (/failed to fetch|networkerror|load failed/i.test(said)) {
    return `Could not reach the server (${said}). Nothing was changed here.`;
  }
  return said;
}

/* ------------------------------------------------------------- the section */

export function mutateSection(app, deps = {}) {
  const engine = { ...ENGINE, ...deps };

  const state = {
    subject: null,            // the view the staged substitutions are on
    staged: new Map(),        // 'A-45' -> {chain, number, insertion, residueIndex, from, to}
    built: null,              // what mutateStructure made of them
    previewOn: true,
    problem: '',              // something that went wrong staging
    scans: new WeakMap(),     // structure -> Map(residueIndex -> {rows} | {error})
    hover: null,              // the tile the pointer or focus is on
    samples: SAMPLES.fallback,
    chains: '',
    sending: false,
    sent: new Map(),          // what was sent -> its group
    status: { text: '', bad: false },
    mine: new Set(),          // groups sent from this page
    cards: new Map(),         // pair key -> what was loaded and compared
    drawnSite: null,
  };

  /* ---- the skeleton, built once so a text box keeps its focus ---- */

  const siteLine = el('div.mut-site');
  const typed = el('input.sel-input', {
    type: 'text', placeholder: 'A-45, or a change: A-45-TRP', spellcheck: 'false',
    title: 'Type a residue (chain-number) to select it, or a whole change to stage it',
    onkeydown: (event) => {
      if (event.key === 'Enter') { event.preventDefault(); goTo(typed.value); }
      event.stopPropagation();
    },
  });
  const typedError = el('div.sel-error');
  const grid = el('div.mut-grid');
  const detail = el('div.hint.mut-detail');
  const staged = el('div.mut-staged');
  const predict = predictBox();
  const cardsBox = el('div.mut-cards');

  const node = el('div.section.mut', null,
    el('h3', null, 'Mutate'),
    siteLine,
    el('div.row.tight', null, typed),
    typedError,
    grid, detail, staged, predict.node, cardsBox);
  node.hidden = true;

  /* ---- what is selected ---- */

  function currentSite() {
    const parts = app.describeSelection();
    if (parts.length !== 1) return { ok: false, why: parts.length ? 'many' : 'none' };
    const part = parts[0];
    if (part.residues !== 1) return { ok: false, why: 'many' };
    const res = part.firstResidue;
    if (!res || res.kind !== Kind.PROTEIN) return { ok: false, why: 'not-protein' };
    const view = part.view;
    return {
      ok: true, view, residue: res, index: indexOfResidue(view.structure, res),
      label: residueLabel(view.structure, res), native: res.name,
    };
  }

  const scanOf = (structure, index) => {
    const cache = state.scans.get(structure);
    return cache ? cache.get(index) : undefined;
  };

  /** The first look at a residue: tiles first, then the nineteen scores. */
  function ensureScan(site) {
    if (scanOf(site.view.structure, site.index)) return;
    engine.defer(() => {
      let cache = state.scans.get(site.view.structure);
      if (!cache) { cache = new Map(); state.scans.set(site.view.structure, cache); }
      if (cache.has(site.index)) return;
      try {
        const rows = new Map();
        for (const row of engine.scanResidue(site.view.structure, site.index)) rows.set(row.to, row);
        cache.set(site.index, { rows });
      } catch (error) {
        cache.set(site.index, { error: String(error && error.message ? error.message : error) });
      }
      const now = currentSite();
      if (now.ok && now.view === site.view && now.index === site.index) drawGrid(now);
    });
  }

  /* ---- the amino-acid grid ---- */

  function tileText(to, row) {
    const full = AMINO.fullName[to];
    if (!row) return `${to} (${full})`;
    const clashes = row.clash_count === 0
      ? 'no clashes in the model'
      : `${row.clash_count} clash${row.clash_count === 1 ? '' : 'es'}, worst overlap ${fixed(row.worst_overlap, 2)} Å`;
    return `${to} (${full}): ${clashes} · penalty ${fixed(row.score, 2)}`
      + `${row.rotamer && row.rotamer.label ? ` · ${row.rotamer.label}` : ''}`;
  }

  function showDetail(to) {
    state.hover = to;
    const site = currentSite();
    const entry = site.ok ? scanOf(site.view.structure, site.index) : null;
    detail.textContent = to
      ? tileText(to, entry && entry.rows ? entry.rows.get(to) : null)
      : defaultDetail();
  }

  function defaultDetail() {
    return `${INSTANT} Hover a tile for its fit; ✓ means no clash in the model.`;
  }

  function drawGrid(site) {
    clear(grid);
    if (!site.ok) { detail.textContent = ''; return; }
    const entry = scanOf(site.view.structure, site.index);
    const blocked = state.staged.size > 0 && state.subject !== site.view;
    const chain = site.view.structure.chains[site.residue.chainIndex];
    const here = state.staged.get(keyOf({
      chain: chain ? chain.id : '?', number: site.residue.seq,
      insertion: String(site.residue.insCode || '').trim(),
    }));
    for (const group of GROUPS) {
      const row = el('div.mut-group', null, el('span.mut-group-name', null, group.label));
      for (const one of group.letters) {
        const to = AMINO.oneToThree[one];
        const scored = entry && entry.rows ? entry.rows.get(to) : null;
        const wild = to === site.native;
        const tile = el('button.mut-tile', {
          'data-to': to,
          title: wild ? `${to} is what the structure has here` : tileText(to, scored),
          disabled: wild || blocked || Boolean(entry && entry.error),
          onclick: () => stage(to),
          onmouseenter: () => showDetail(to),
          onfocus: () => showDetail(to),
          onmouseleave: () => showDetail(null),
          onblur: () => showDetail(null),
          style: { borderLeftColor: hexString(RESIDUE_PALETTE[to] || 0x9aa5b1) },
        },
        el('span.mut-one', null, one),
        el('span.mut-three', null, to),
        el('span.mut-badge', { class: scored ? (scored.clash_count === 0 ? 'clean' : 'clash') : '' },
          scored ? (scored.clash_count === 0 ? '✓' : String(scored.clash_count)) : ''));
        if (wild) tile.classList.add('wt');
        if (here && here.to === to) tile.classList.add('on');
        row.appendChild(tile);
      }
      grid.appendChild(row);
    }
    if (entry && entry.error) grid.appendChild(el('div.sel-error', null, entry.error));
    else if (blocked) {
      grid.appendChild(el('div.hint.blocked', null,
        `The staged changes are on ${state.subject.label}: Reset first to change something in another structure.`));
    } else if (!entry) {
      grid.appendChild(el('div.hint', null, 'Checking how each fits…'));
    }
    showDetail(state.hover);
  }

  /* ---- the site line and the typed entry ---- */

  function drawSite(site) {
    clear(siteLine);
    if (site.ok) {
      siteLine.append(el('span.mut-residue', null, site.label),
        el('span.muted', null, ` ${AMINO.fullName[site.native] || ''}`));
    } else if (state.staged.size || state.cards.size || pairsIn(app.jobs).length) {
      siteLine.append(el('span.hint', null, 'Select one amino acid in the structure to change it.'));
    }
  }

  function goTo(text) {
    typedError.textContent = '';
    const raw = String(text || '').trim();
    if (!raw) return;
    const view = state.subject && app.views.includes(state.subject)
      ? state.subject : (app.activeView && app.views.includes(app.activeView)
        ? app.activeView : app.views[0]);
    if (!view) { typedError.textContent = 'Load a structure first.'; return; }
    try {
      const m = RESIDUE_ONLY.exec(raw);
      if (m) {
        const structure = view.structure;
        let chain = m[1];
        if (!chain) {
          const ids = [...new Set(structure.residues.filter((r) => r.kind === Kind.PROTEIN)
            .map((r) => structure.chains[r.chainIndex].id))];
          if (ids.length !== 1) {
            throw new Error(`name the chain: this structure has ${ids.length ? `chains ${ids.join(', ')}` : 'no protein chain'} (for example ${ids[0] || 'A'}-${m[2]})`);
          }
          chain = ids[0];
        }
        const index = findResidue(structure, chain, parseInt(m[2], 10), m[3] || '');
        if (index < 0) throw new Error(`residue ${chain}-${m[2]}${m[3] || ''} is not in ${view.label}`);
        if (structure.residues[index].kind !== Kind.PROTEIN) {
          throw new Error(`${chain}-${m[2]}${m[3] || ''} is ${structure.residues[index].name}, not an amino acid`);
        }
        selectResidue(view, index);
      } else {
        const changes = engine.parseMutations(raw, view.structure);
        selectResidue(view, changes[0].residueIndex);
        for (const change of changes) stageChange(view, change);
        rebuild();
      }
      typed.value = '';
    } catch (error) {
      typedError.textContent = String(error && error.message ? error.message : error);
    }
  }

  function selectResidue(view, index) {
    app.selectAtoms(view, maskForResidue(view.structure, view.structure.residues[index]), 'replace');
    if (typeof app.frameSelection === 'function') app.frameSelection();
  }

  /* ---- staging ---- */

  function stageChange(view, change) {
    if (state.staged.size && state.subject !== view) {
      throw new Error(`the staged changes are on ${state.subject.label}: Reset first to change something in ${view.label}`);
    }
    state.subject = view;
    state.staged.set(keyOf(change), {
      chain: change.chain, number: change.number, insertion: change.insertion || '',
      residueIndex: change.residueIndex, from: change.from, to: change.to,
    });
  }

  /** Stage the click, or unstage it when the tile is already the staged one. */
  function stage(to) {
    const site = currentSite();
    if (!site.ok) return;
    const before = new Map(state.staged);
    const beforeSubject = state.subject;
    const chain = site.view.structure.chains[site.residue.chainIndex];
    const change = {
      chain: chain ? chain.id : '?', number: site.residue.seq,
      insertion: String(site.residue.insCode || '').trim(),
      residueIndex: site.index, from: site.native, to,
    };
    state.problem = '';
    try {
      const existing = state.staged.get(keyOf(change));
      if (existing && existing.to === to) state.staged.delete(keyOf(change));
      else stageChange(site.view, change);
      if (!state.staged.size) state.subject = null;
      state.previewOn = true;
      rebuild();
    } catch (error) {
      state.staged = before;
      state.subject = beforeSubject;
      state.problem = String(error && error.message ? error.message : error);
      rebuild();
    }
  }

  function unstage(key) {
    state.staged.delete(key);
    if (!state.staged.size) state.subject = null;
    state.problem = '';
    rebuild();
  }

  /** Build the swapped structure for everything staged, and draw it. */
  function rebuild() {
    const preview = app.mutationPreview || null;
    state.built = null;
    if (!state.staged.size) {
      if (preview) preview.clear();
      drawAll();
      return;
    }
    try {
      const wanted = {};
      for (const [key, change] of state.staged) wanted[key] = change.to;
      const changes = engine.parseMutations(wanted, state.subject.structure);
      state.built = { ...engine.mutateStructure(state.subject.structure, changes), changes };
    } catch (error) {
      // Something staged cannot be built (a swap the module refuses). Say so and
      // drop the last thing staged rather than leave a list the model disagrees with.
      state.problem = String(error && error.message ? error.message : error);
      const last = [...state.staged.keys()].pop();
      state.staged.delete(last);
      if (!state.staged.size) state.subject = null;
      if (state.staged.size) { rebuild(); return; }
      if (preview) preview.clear();
      drawAll();
      return;
    }
    drawPreview();
    drawAll();
  }

  function drawPreview() {
    const preview = app.mutationPreview || null;
    if (!preview) return;
    try {
      if (state.previewOn && state.built) {
        preview.show({
          view: state.subject, structure: state.built.structure,
          changed: state.built.changes.map((c) => c.residueIndex), results: state.built.results,
        });
      } else {
        preview.clear();
      }
    } catch (error) {
      state.problem = `The 3D preview could not be drawn (${error && error.message ? error.message : error}); the list below is unaffected.`;
    }
  }

  function reset() {
    state.staged.clear();
    state.subject = null;
    state.built = null;
    state.problem = '';
    state.previewOn = true;
    state.status = { text: '', bad: false };
    if (app.mutationPreview) app.mutationPreview.clear();
    drawAll();
  }

  function drawStaged() {
    clear(staged);
    staged.hidden = state.staged.size === 0 && !state.problem;
    if (state.problem) staged.appendChild(el('div.sel-error', null, state.problem));
    if (!state.built) return;
    state.built.changes.forEach((change, k) => {
      const result = state.built.results[k];
      const key = keyOf(change);
      staged.appendChild(el('div.mut-row', { 'data-key': key },
        el('span.mut-name', null, `${change.chain} · ${change.name}`),
        el('span.muted', null, `${change.from} → ${change.to}`),
        el('span', { class: result.clash_count ? 'mut-bad' : 'mut-good' },
          result.clash_count === 0 ? 'no clashes in the model'
            : `${result.clash_count} clash${result.clash_count === 1 ? '' : 'es'}, worst ${fixed(result.worst_overlap, 2)} Å`),
        el('button.btn.small.ghost.mut-remove', {
          title: 'Take this change out', onclick: () => unstage(key),
        }, '✕')));
      for (const warning of result.warnings || []) {
        staged.appendChild(el('div.hint.mut-warn', null, warning));
      }
    });
    staged.appendChild(el('div.hint.mut-caveat', null, state.built.caveat));
    staged.appendChild(el('div.row.tight', null,
      el('button.btn.small.mut-toggle', {
        title: 'Take the overlay out of the scene, or put it back. The structure itself is never changed.',
        onclick: () => { state.previewOn = !state.previewOn; drawPreview(); drawStaged(); },
      }, state.previewOn ? 'Remove preview' : 'Show preview'),
      el('button.btn.small.mut-reset', {
        title: 'Forget every staged change', onclick: reset,
      }, 'Reset')));
  }

  /* ---- the prediction ---- */

  function predictBox() {
    const samples = el('input.num', {
      type: 'number', min: SAMPLES.min, max: SAMPLES.max, step: 1, value: SAMPLES.fallback,
      title: 'Structures drawn for each of the two jobs',
      onchange: () => {
        const n = Math.round(Number(samples.value));
        state.samples = Number.isFinite(n) ? Math.min(SAMPLES.max, Math.max(SAMPLES.min, n)) : SAMPLES.fallback;
        samples.value = String(state.samples);
        drawPredict();
      },
      onkeydown: (event) => event.stopPropagation(),
    });
    const chains = el('input.num.token', {
      type: 'text', spellcheck: 'false',
      title: 'Which chains to predict. Blank is the chains with a staged change; add a partner chain to predict a complex.',
      onchange: () => { state.chains = chains.value.trim(); drawPredict(); },
      onkeydown: (event) => event.stopPropagation(),
    });
    const why = el('div.hint');
    const cost = el('div.hint');
    const go = el('button.btn.go.mut-predict', { onclick: () => send() }, 'Predict the change');
    const status = el('div.mut-status');
    const limits = el('div.hint', null,
      'A predicted shift is not a change in stability, binding or function, and no shift is what '
      + 'most single substitutions give: it is not evidence of no effect.');
    const box = el('div.mut-predict-box', null,
      el('div.row.tight', null,
        el('span.muted', null, 'samples each'), samples,
        el('span.muted', null, 'chains'), chains),
      why, cost,
      el('div.row.tight', null, go),
      status, limits);
    return { node: box, samples, chains, why, cost, go, status };
  }

  const defaultChains = () => [...new Set([...state.staged.values()].map((c) => c.chain))].join('');

  function drawPredict() {
    predict.node.hidden = state.staged.size === 0;
    if (!state.staged.size) return;
    if (document.activeElement !== predict.chains) predict.chains.value = state.chains;
    predict.chains.setAttribute('placeholder', defaultChains());
    if (document.activeElement !== predict.samples) predict.samples.value = String(state.samples);
    predict.why.textContent = state.samples >= 2
      ? `${state.samples} samples each, so the wild type's own spread sets a noise floor. `
        + 'One wild-type sample cannot show how much the predictor moves on its own.'
      : 'One sample each: a shift cannot be told from sampling noise, and there is no noise floor.';
    const base = typeof app.predictSettings === 'function' ? app.predictSettings() : {};
    predict.cost.textContent = `Sends 2 jobs to the GPU: the original and the mutant, ${state.samples} `
      + `sample${state.samples === 1 ? '' : 's'} each with the same seed (model ${base.model || '?'}, recycles `
      + `${Number.isFinite(base.recycles) ? base.recycles : '?'}, as in “Predict a complex”). Roughly a minute `
      + 'and a half each on the GPU, plus the machine starting up if it is off.';
    predict.go.disabled = state.sending;
    predict.status.textContent = state.status.text;
    predict.status.className = `mut-status${state.status.bad ? ' bad' : ''}`;
  }

  const say = (text, bad = false) => { state.status = { text, bad }; drawPredict(); };

  async function send() {
    if (state.sending) return;
    if (!state.staged.size || !state.built) { say('Stage a substitution first.', true); return; }
    const view = state.subject;
    state.sending = true;
    say('Checking the server…');
    try {
      try { await app.loadPredictCatalogue(); } catch { /* the blocker below says it */ }
      const blocker = typeof app.predictBlocker === 'function'
        ? app.predictBlocker()
        : (app.predictAuth ? 'Sign in to predict a complex: it runs on the hosted GPU, which needs an account.'
          : !app.predictCatalogue ? 'This server cannot predict a complex.'
            : (app.predictCatalogue.available === false ? app.predictCatalogue.why || '' : ''));
      if (blocker) { say(`${blocker} The instant preview is unchanged.`, true); return; }

      const changes = [...state.staged.values()];
      const base = typeof app.predictSettings === 'function' ? app.predictSettings() : {};
      if (base.model === 'mock') {
        say('The model is set to “mock”, a stand-in that predicts nothing. Choose the real one in '
          + 'the Design tab first. The instant preview is unchanged.', true);
        return;
      }
      const chains = defaultChains();
      let asked = chains;
      if (state.chains) {
        asked = [...new Set(state.chains.replace(/[\s,]+/g, '').split(''))].join('');
        const left = [...chains].filter((c) => !asked.includes(c));
        if (left.length) {
          say(`The chains must include ${left.join(', ')}, which ${left.length === 1 ? 'holds' : 'hold'} a staged change.`, true);
          return;
        }
      }
      const held = Object.keys(base.msa || {}).filter((c) => asked.includes(c));
      if (held.length) {
        say(`Chain ${held.join(', ')} has an alignment set in “Predict a complex”. A mutant cannot use `
          + 'it (its first row is the wild type), so nothing was sent: remove it there first.', true);
        return;
      }
      const cap = app.predictCatalogue && Number(app.predictCatalogue.max_samples);
      const samples = Number.isFinite(cap) && cap > 0 ? Math.min(state.samples, cap) : state.samples;

      const mutate = {};
      for (const change of changes) mutate[keyOf(change)] = change.to;
      const soFar = [view.structure.name, Object.entries(mutate).sort().join(';'), asked, samples,
        base.model, base.recycles].join('|');
      const group = state.sent.get(soFar);
      if (group && (app.jobs || []).some((job) => job.source && job.source.group === group && busy(job))) {
        say(`This pair is already running (${group}). Its progress is below.`, true);
        return;
      }

      const seed = engine.seed();
      const label = engine.group();
      const shared = { ...base, chains: asked, samples, seed, group: label };
      delete shared.mutate;
      let mutantJob = null;
      // The mutant first: it is the one the server can refuse for what is in it,
      // and a refused mutant must not leave a wild-type job spending GPU time.
      try {
        mutantJob = await app.predictStructure(view, { ...shared, mutate });
      } catch (error) {
        say(`The mutant was not sent: ${plainFailure(error, app)} The instant preview is unchanged.`, true);
        return;
      }
      // A server that predates point mutation takes the job and drops `mutate`: what it queued
      // is a wild type, and the original sent beside it would be two identical predictions
      // compared with each other, paid for twice. Bob's version of this send makes the same stop.
      const applied = mutantJob && mutantJob.source && typeof mutantJob.source === 'object'
        && Array.isArray(mutantJob.source.mutations) && mutantJob.source.mutations.length > 0;
      if (!applied) {
        let cancelled = '';
        if (mutantJob && mutantJob.id !== undefined) {
          try {
            await app.cancelJob(mutantJob.id);
            cancelled = ' It was cancelled so it does not run.';
          } catch { cancelled = ` Cancel job #${mutantJob.id} from Jobs.`; }
        }
        say('This server took the job but did not apply the change: it predates point mutation, '
          + 'and a wild type sent as a mutant would be compared with itself. '
          + `Nothing else was sent.${cancelled} The instant preview is unchanged.`, true);
        return;
      }
      try {
        await app.predictStructure(view, { ...shared });
      } catch (error) {
        let cancelled = '';
        try {
          if (mutantJob && mutantJob.id !== undefined) {
            await app.cancelJob(mutantJob.id);
            cancelled = ' The mutant job was cancelled so it does not run on its own.';
          }
        } catch { /* said below */ }
        say(`The original was not sent: ${plainFailure(error, app)}${cancelled || (mutantJob
          ? ` The mutant job (#${mutantJob.id}) was queued: cancel it from Jobs if you do not want it.` : '')}`, true);
        return;
      }
      state.sent.set(soFar, label);
      state.mine.add(label);
      say(`Sent 2 jobs (${label}), seed ${seed}. Progress is below.`);
    } finally {
      state.sending = false;
      drawPredict();
      drawCards();
    }
  }

  /* ---- what moved ---- */

  const cardState = (key) => {
    if (!state.cards.has(key)) state.cards.set(key, { phase: 'idle', loaded: new Map() });
    return state.cards.get(key);
  };

  const rankOf = (job, index) => {
    const design = (job.designs || [])[index] || {};
    const rank = design.metrics && design.metrics.rank;
    return Number.isFinite(rank) ? rank : index + 1;
  };

  async function loadSamples(card, job) {
    const s = cardState(card.key);
    const order = (job.designs || []).map((_, i) => i).sort((a, b) => rankOf(job, a) - rankOf(job, b));
    if (!order.length) throw new Error(`job #${job.id} finished with no structures to load`);
    const loaded = s.loaded.get(job.id) || [];
    s.loaded.set(job.id, loaded);
    for (let k = loaded.length; k < order.length; k++) loaded.push(await app.loadDesign(job.id, order[k]));
    return loaded;
  }

  async function compare(card, started = false) {
    const s = cardState(card.key);
    if (s.phase === 'loading' && !started) return;
    s.phase = 'loading';
    s.error = '';
    drawCards();
    try {
      const placeholder = [card.baseline, card.mutant].find((job) => (job.designs || [])
        .some((d) => d.metrics && d.metrics.placeholder));
      if (placeholder) {
        throw new Error(`job #${placeholder.id} holds placeholder structures from the stand-in runner `
          + '(no model ran), so there is nothing to compare');
      }
      const wild = await loadSamples(card, card.baseline);
      const mutant = await loadSamples(card, card.mutant);
      wild.forEach((view, k) => { view.label = `${card.baseline.name || view.label} · wild type · sample ${k + 1}`; });
      mutant.forEach((view, k) => {
        view.label = `${card.mutant.name || view.label} · ${nameOf(card.mutant.source.mutations)} · sample ${k + 1}`;
      });
      // Only the best of each is drawn at first; the others are loaded, and in the tree.
      [...wild.slice(1), ...mutant.slice(1)].forEach((view) => view.setVisible(false));
      if (typeof app.emit === 'function') app.emit('structures');
      const mutated = card.mutant.source.mutations
        .map((m) => ({ chain: m.chain, number: m.number, insertion: m.insertion || '' }));
      const result = engine.compareMutant({
        baseline: wild.map((v) => v.structure), mutant: mutant.map((v) => v.structure), mutated,
      });
      s.result = result;
      s.views = { wild, mutant };
      paint(s);
      s.phase = 'done';
    } catch (error) {
      s.phase = 'error';
      s.error = error instanceof ShiftError
        ? `Not compared: ${error.message}`
        : String(error && error.message ? error.message : error);
    }
    drawCards();
  }

  function paint(s) {
    if (!app.mutationPreview || !s.views || !s.result) return;
    const view = s.views.mutant[0];
    app.mutationPreview.paint(view, valuesFor(view.structure, s.result), s.result.scale.max);
  }

  function selectMoved(s, label) {
    const row = (s.result.residues || []).find((r) => r.label === label);
    const view = s.views && s.views.mutant[0];
    if (!row || !view) return;
    const index = findResidue(view.structure, row.chain, row.number, row.insertion || '');
    if (index < 0) return;
    selectResidue(view, index);
  }

  function drag(card, s) {
    try {
      app.setLandscapeKind('twostate');
      app.setMorph(s.views.wild[0], s.views.mutant[0], coreSelection(s.result.residues));
      s.dragError = '';
      const tab = typeof document !== 'undefined' && document.querySelector
        ? document.querySelector('.tab[data-tab="motion"]') : null;
      if (tab && typeof tab.click === 'function') tab.click();
    } catch (error) {
      s.dragError = String(error && error.message ? error.message : error);
    }
    drawCards();
  }

  function legend(result) {
    const top = result.scale.max;
    const stops = SHIFT_STOPS.map((hex) => hexString(hex)).join(', ');
    const floor = result.summary.floor_median;
    const bar = el('div.mut-ramp', { style: { background: `linear-gradient(90deg, ${stops})` } });
    if (Number.isFinite(floor) && top > 0) {
      bar.appendChild(el('div.mut-floor', {
        title: `noise floor, median ${fixed(floor, 2)} Å`,
        style: { left: `${Math.min(100, (100 * floor) / top)}%` },
      }));
    }
    return el('div.mut-legend', { title: result.scale.note },
      bar,
      el('div.mut-scale', null,
        el('span', null, `0 ${result.scale.unit}`),
        Number.isFinite(floor) ? el('span.muted', null, `noise floor ${fixed(floor, 2)} ${result.scale.unit}`) : null,
        el('span', null, `${fixed(top, 1)} ${result.scale.unit}`)));
  }

  function movedList(title, rows, s) {
    const box = el('div.mut-moved', null, el('div.hint', null, `${title}: ${rows.length}`));
    for (const row of rows.slice(0, 10)) {
      box.appendChild(el('button.mut-moved-row', {
        'data-label': row.label, title: 'Select this residue in the mutant and zoom to it',
        onclick: () => selectMoved(s, row.label),
      }, `${row.label} ${row.name} · Cα ${fixed(row.ca, 2)} Å`
        + `${row.sidechain !== null && row.sidechain !== undefined ? ` · side chain ${fixed(row.sidechain, 2)} Å` : ''}`));
    }
    if (rows.length > 10) box.appendChild(el('div.hint', null, `+${rows.length - 10} more`));
    return box;
  }

  function resultBlock(card, s) {
    const r = s.result;
    const sum = r.summary;
    const facts = el('dl.kv');
    facts.append(
      el('dt', null, 'Core'),
      el('dd', null, `${fixed(r.core.core_rmsd, 2)} Å over ${r.core.core_residues} residues`),
      el('dt', null, 'Samples'),
      el('dd', null, `wild type ${sum.baseline_samples}, mutant ${sum.mutant_samples}`),
      el('dt', null, 'Noise floor'),
      el('dd', null, r.noise
        ? `${fixed(sum.floor_median, 2)}–${fixed(sum.floor_max, 2)} Å, from ${r.noise.samples} wild-type samples`
        : 'none: one wild-type sample'),
      el('dt', null, 'Largest'),
      el('dd', null, `${fixed(sum.max_ca_shift.value, 2)} Å at ${sum.max_ca_shift.label} `
        + `(${sum.max_ca_shift.local ? 'near' : 'away from'} the site)`));
    const box = el('div.mut-result', null,
      el('div.mut-verdict', null, r.verdict),
      facts,
      legend(r));
    if (r.scale.clamped) {
      box.appendChild(el('div.hint', null,
        `${r.scale.clamped} residue${r.scale.clamped === 1 ? '' : 's'} moved more than the top of the scale and ${r.scale.clamped === 1 ? 'is' : 'are'} drawn at the top.`));
    }
    for (const warning of r.warnings || []) box.appendChild(el('div.hint.mut-warn', null, warning));
    box.append(movedList('Moved near the site', r.moved.local, s),
      movedList('Moved away from it', r.moved.distal, s),
      el('div.hint', null, r.moved.note),
      el('div.row.tight', null,
        el('button.btn.small.mut-colour', {
          title: 'Colour the mutant prediction by how far each residue moved',
          onclick: () => { paint(s); },
        }, 'Colour by shift'),
        el('button.btn.small.go.mut-drag', {
          title: 'Open the Motion tab with the wild type and the mutant paired, holding the core still',
          onclick: () => drag(card, s),
        }, 'Drag between wild type and mutant')));
    if (s.dragError) box.appendChild(el('div.sel-error', null, s.dragError));
    return box;
  }

  function jobLine(label, job) {
    if (!job) return el('div.hint', null, `${label}: not in the job list (yet)`);
    const progress = busy(job)
      ? ` ${job.progress || 0}/${job.total || '?'}${job.stage ? ` · ${job.stage}` : ''}`
      : (job.status === 'done' ? ` ${(job.designs || []).length} structure${(job.designs || []).length === 1 ? '' : 's'}` : '');
    return el('div.row.tight.mut-job', null,
      el('span.job-mark', { class: job.status }, MARK[job.status] || '·'),
      el('span.muted', null, label), el('span.mono', null, `#${job.id}`),
      el('span.muted', null, `${job.status}${progress}`));
  }

  function drawCards() {
    clear(cardsBox);
    const pairs = pairsIn(app.jobs).slice(0, 5);
    cardsBox.hidden = pairs.length === 0;
    const automatic = [];
    for (const card of pairs) {
      const s = cardState(card.key);
      const both = card.baseline && card.mutant;
      const done = both && card.baseline.status === 'done' && card.mutant.status === 'done';
      const dead = [card.baseline, card.mutant].filter((job) => job
        && (job.status === 'failed' || job.status === 'cancelled'));
      const box = el('div.mut-card', { 'data-key': card.key },
        el('div.row.tight', null,
          el('strong', null, nameOf(card.mutant.source.mutations) || 'mutant'),
          el('span.muted', null, card.group)),
        jobLine('wild type', card.baseline), jobLine('mutant', card.mutant));
      for (const job of dead) {
        if (job.error) box.appendChild(el('pre.job-error', { title: job.error }, job.error));
      }
      if (!card.baseline) {
        box.appendChild(el('div.hint', null, 'The wild-type job of this group is not in the job list, so there is nothing to compare against.'));
      } else if (dead.length) {
        box.appendChild(el('div.hint.blocked', null, 'Not compared: a job of this pair did not finish.'));
      } else if (done) {
        if (s.phase === 'idle') {
          if (state.mine.has(card.group)) {
            // A pair sent from this page loads itself when it finishes. One found in
            // the list (after a reload, or sent by somebody else) waits to be asked.
            s.phase = 'loading';
            automatic.push(card);
            box.appendChild(el('div.hint', null, 'Loading the predictions…'));
          } else {
            box.appendChild(el('div.row.tight', null, el('button.btn.small.go.mut-show', {
              onclick: () => compare(card),
              title: 'Load both predictions into the scene and measure what moved',
            }, 'Show what moved')));
          }
        } else if (s.phase === 'loading') {
          box.appendChild(el('div.hint', null, 'Loading the predictions and comparing them…'));
        } else if (s.phase === 'error') {
          box.appendChild(el('div.sel-error', null, s.error));
          box.appendChild(el('div.row.tight', null, el('button.btn.small.mut-retry', {
            onclick: () => { s.phase = 'idle'; compare(card); },
          }, 'Try again')));
        } else if (s.phase === 'done') {
          box.appendChild(resultBlock(card, s));
        }
      }
      cardsBox.appendChild(box);
    }
    // After the list is drawn: loading redraws it.
    for (const card of automatic) Promise.resolve().then(() => compare(card, true));
  }

  /* ---- drawing, and what the section listens to ---- */

  function drawAll() {
    const site = currentSite();
    drawSite(site);
    drawGrid(site);
    drawStaged();
    drawPredict();
    drawCards();
    node.hidden = !(site.ok || state.staged.size > 0 || pairsIn(app.jobs).length > 0);
    return site;
  }

  function refresh() {
    // The structure the changes were staged on was closed: nothing to stage on.
    if (state.subject && !app.views.includes(state.subject)) {
      state.staged.clear();
      state.subject = null;
      state.built = null;
      if (app.mutationPreview) app.mutationPreview.clear();
    }
    const site = drawAll();
    if (site.ok) ensureScan(site);
  }

  app.on('selection', refresh);
  app.on('structures', refresh);
  app.on('design', () => { drawPredict(); drawCards(); node.hidden = !(currentSite().ok || state.staged.size > 0 || pairsIn(app.jobs).length > 0); });
  refresh();
  return node;
}
