// What is happening right now, at the top of the Design tab.
//
// On a new machine a job spends its first minutes not running a model at all:
// the machine starts, downloads its software, then fetches weights. The job
// list showed that as "0/3" at the bottom of a long panel, which cannot be told
// from a hang. This says which of those it is and how long it has been, and its
// bar only claims a share when something actually counted one.

import { el, clear } from './dom.js';
import { isBusy } from '../job-watch.js';

const TITLES = {
  binder: 'Designing a structure',
  fold: 'Designing sequences and folding them',
  placer: 'Scoring a site with PLACER',
  predict: 'Predicting a complex with Boltz-1',
  dock: 'Docking with RPXDock',
};

const RESULTS = {
  binder: 'design', fold: 'sequence', placer: 'model', predict: 'prediction', dock: 'dock',
};

// The one stage string that carries a real count. See `note_progress`.
const SAMPLING = /design (\d+) of (\d+): step (\d+) of (\d+)/;

// The list is stale, and should say so, once it has missed a few polls.
const STALE_MS = 30000;

/** "4m12s", or "38s". */
export function clockText(seconds) {
  const s = Math.max(0, Math.round(seconds));
  return s >= 60 ? `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s` : `${s}s`;
}

const shortId = (id) => String(id).slice(0, 8);

const sentence = (text) => {
  const said = String(text).trim();
  if (!said) return '';
  return said[0].toUpperCase() + said.slice(1) + (/[.!?]$/.test(said) ? '' : '.');
};

const gigabytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.round(n / 1e6)} MB`);

export function activityTitle(job) {
  return TITLES[job.kind] || TITLES.binder;
}

function subtitle(job) {
  const source = job.source || {};
  const from = source.job ? `from #${shortId(source.job)}` : source.file || job.target || '';
  return [from, `#${shortId(job.id)}`].filter(Boolean).join(' · ');
}

/** The machines this page knows about: the card, and the one without. */
const fleets = (machine) => (machine ? [machine, machine.cpu].filter(Boolean) : []);

const bootStep = (m) => {
  if (!m.stage) return '';
  const step = m.step && m.steps ? `Step ${m.step} of ${m.steps}: ` : '';
  return `${step}${m.stage}.`;
};

function describeQueued(job, jobs, machine) {
  const found = fleets(machine);
  const ready = found.some((m) => m.state === 'ready');
  const coming = found.find((m) => m.state === 'booting' || m.state === 'launching');
  const ahead = jobs.find((other) => other.status === 'running' && other.id !== job.id);

  if (ahead) {
    return {
      phase: `Waiting its turn. #${shortId(ahead.id)} is running.`,
      fraction: null, count: '', note: '', warn: '',
    };
  }
  if (!ready && coming) {
    const share = coming.step && coming.steps ? coming.step / coming.steps : null;
    return {
      phase: coming.state === 'launching'
        ? 'Waiting for a machine. Asking AWS for one.'
        : `Waiting for the machine to start. ${bootStep(coming)}`.trim(),
      fraction: share,
      count: '',
      note: 'A new machine usually takes a few minutes to start.',
      warn: '',
    };
  }
  if (ready) {
    return {
      phase: 'Waiting for the machine to pick it up.',
      fraction: null, count: '', note: '', warn: '',
    };
  }
  const failed = found.find((m) => m.state === 'failed' && m.error);
  return {
    phase: machine ? 'Waiting for a machine. None is running yet.' : 'Waiting in the queue.',
    fraction: null,
    count: '',
    note: '',
    warn: failed ? `The last attempt to start one failed: ${failed.error}` : '',
  };
}

function describeRunning(job, machine) {
  const stage = String(job.stage || '');
  const out = {
    phase: sentence(stage) || 'Running.', fraction: null, count: '', note: '', warn: '',
  };
  const found = fleets(machine);
  const sampling = SAMPLING.exec(stage);

  if (/downloading the model software/i.test(stage)) {
    out.note = 'A new machine does this once; later jobs on it skip it. It can take '
      + 'several minutes and reports no percentage while it does.';
  } else if (/fetching the models/i.test(stage)) {
    const arriving = found.flatMap((m) => m.models || [])
      .find((model) => model.state === 'downloading' && model.total > 0);
    if (arriving) {
      out.fraction = (arriving.bytes || 0) / arriving.total;
      out.count = `${arriving.label || arriving.id}: ${gigabytes(arriving.bytes || 0)} of `
        + gigabytes(arriving.total);
    }
  } else if (sampling) {
    const [design, designs, step, steps] = sampling.slice(1, 5).map(Number);
    out.fraction = ((design - 1) * steps + step) / (designs * steps);
  } else if (job.progress > 0 && job.total > 1) {
    out.fraction = job.progress / job.total;
    out.count = `${job.progress} of ${job.total} finished`;
  }
  if (out.fraction !== null) out.fraction = Math.min(1, Math.max(0, out.fraction));

  if (found.length && !found.some((m) => ['ready', 'booting', 'launching'].includes(m.state))) {
    out.warn = 'No machine has reported in the last two minutes, so this job may be stuck.';
  }
  return out;
}

/** Whether anything is still there to do the work, in words. */
function liveness(machine) {
  const ready = fleets(machine).find((m) => m.state === 'ready');
  if (!ready) return '';
  const card = ready.gpu_name || ready.gpu || ready.type || '';
  return `The machine${card ? ` (${card})` : ''} is up and reporting.`;
}

/**
 * Everything one busy job's block says. `machine` is null on a copy you run
 * yourself, and when the machine cannot be seen just now -- an old answer is no
 * grounds for telling somebody their job is stuck.
 */
export function describeActivity(job, { jobs = [], machine = null } = {}) {
  const body = job.status === 'queued'
    ? describeQueued(job, jobs, machine)
    : describeRunning(job, machine);
  return {
    title: activityTitle(job),
    subtitle: subtitle(job),
    live: job.status === 'running' ? liveness(machine) : '',
    ...body,
  };
}

/** What a job that was being watched came to. */
export function describeOutcome(job) {
  const title = activityTitle(job);
  const took = job.elapsed ? ` after ${clockText(job.elapsed)}` : '';
  if (job.status === 'done') {
    const n = (job.designs || []).length;
    const word = RESULTS[job.kind] || 'design';
    return {
      mark: '●', tone: 'done',
      text: `${title}: finished${took}, ${n} ${word}${n === 1 ? '' : 's'}.`,
      error: '',
    };
  }
  if (job.status === 'failed') {
    return {
      mark: '✕', tone: 'failed', text: `${title}: failed${took}.`,
      error: String(job.error || 'No reason was given.'),
    };
  }
  return { mark: '–', tone: 'queued', text: `${title}: ${job.status}${took}.`, error: '' };
}

/* ------------------------------------------------------------- the section */

/** One busy job's nodes, built once so the moving bar does not restart. */
function createBlock() {
  const parts = {
    mark: el('span.job-mark'),
    title: el('span.now-title'),
    clock: el('span.now-clock', { title: 'Since the job was sent' }),
    sub: el('div.hint.mono'),
    phase: el('div.now-phase', { role: 'status' }),
    fill: el('div.bar-fill'),
    count: el('div.hint'),
    note: el('div.hint'),
    live: el('div.hint.good'),
    warn: el('div.hint.blocked'),
  };
  parts.root = el('div.now-job', null,
    el('div.row.tight', null, parts.mark, parts.title, parts.clock),
    parts.sub, parts.phase,
    el('div.bar-wrap', null, el('div.bar', null, parts.fill)),
    parts.count, parts.note, parts.live, parts.warn);
  return parts;
}

const say = (node, text) => {
  if (node.textContent !== text) node.textContent = text;
  node.hidden = !text;
};

function paint(block, job, told) {
  block.mark.className = `job-mark ${job.status}`;
  block.mark.textContent = job.status === 'queued' ? '○' : '◐';
  say(block.title, told.title);
  say(block.sub, told.subtitle);
  say(block.phase, told.phase);
  block.fill.classList.toggle('waiting', told.fraction === null);
  block.fill.style.width = told.fraction === null
    ? '' : `${Math.round(Math.max(0.03, told.fraction) * 100)}%`;
  say(block.count, told.count);
  say(block.note, told.note);
  say(block.live, told.live);
  say(block.warn, told.warn);
}

/**
 * Hidden unless something is running, waiting, or has just finished in front of
 * you. It stays at the top of the tab while the rest scrolls under it.
 */
export function activitySection(app, { now = () => Date.now(), onDetails = null } = {}) {
  const running = el('div');
  const others = el('div.hint');
  const stale = el('div.hint.blocked');
  const outcomes = el('div');
  const node = el('div.section.now', null,
    el('h3', null, 'Happening now'), running, others, stale, outcomes);
  node.hidden = true;

  const blocks = new Map();
  const watched = new Set();
  const finished = new Map();
  let ticker = null;

  const tick = () => {
    for (const [id, block] of blocks) {
      const job = app.jobs.find((entry) => entry.id === id);
      if (job && job.created) say(block.clock, clockText(now() / 1000 - job.created));
    }
    const quiet = app.jobsSeen ? now() - app.jobsSeen : 0;
    say(stale, blocks.size && quiet > STALE_MS
      ? `No fresh word from the server for ${clockText(quiet / 1000)}. This is the last it said.`
      : '');
  };

  const drawOutcomes = () => {
    clear(outcomes);
    for (const [id, job] of finished) {
      const told = describeOutcome(job);
      outcomes.appendChild(el('div.now-job', null,
        el('div.row.tight', null,
          el('span.job-mark', { class: told.tone }, told.mark),
          el('span.now-title', null, told.text)),
        el('div.hint.mono', null, subtitle(job)),
        told.error ? el('pre.job-error', { title: told.error }, told.error) : null,
        el('div.row.tight', null,
          onDetails ? el('button.btn.small', {
            title: 'Go to this job in the list below', onclick: onDetails,
          }, 'See in Jobs') : null,
          el('button.btn.small.ghost', {
            onclick: () => { finished.delete(id); update(); },
          }, 'Dismiss'))));
    }
  };

  const update = () => {
    const busy = app.jobs.filter(isBusy);

    // Anything watched and no longer busy has come to something. Said here
    // rather than letting the block vanish, which looks like it was lost.
    for (const id of watched) {
      const job = app.jobs.find((entry) => entry.id === id);
      if (job && isBusy(job)) continue;
      watched.delete(id);
      if (job) finished.set(id, job);
    }
    for (const job of busy) watched.add(job.id);

    // Every running job gets a block. With none running, the one next in line
    // does: the list comes newest first, so that is the last of the queued.
    const active = busy.filter((job) => job.status === 'running');
    const shown = active.length ? active : busy.slice(-1);
    const reach = app.machineReach;
    const machine = reach && !reach.ok ? null : app.machine;

    for (const [id, block] of blocks) {
      if (shown.some((job) => job.id === id)) continue;
      running.removeChild(block.root);
      blocks.delete(id);
    }
    for (const job of shown) {
      let block = blocks.get(job.id);
      if (!block) {
        block = createBlock();
        blocks.set(job.id, block);
        running.appendChild(block.root);
      }
      paint(block, job, describeActivity(job, { jobs: app.jobs, machine }));
    }

    const rest = busy.length - shown.length;
    say(others, rest ? `${rest} more waiting.` : '');
    drawOutcomes();
    node.hidden = !busy.length && !finished.size;
    markTab(busy.length);
    tick();

    if (busy.length && !ticker) ticker = setInterval(tick, 1000);
    if (!busy.length && ticker) { clearInterval(ticker); ticker = null; }
  };

  app.on('design', update);
  app.on('machine', update);
  update();
  return node;
}

/** A dot on the Design tab, so a run can be seen from any other one. */
function markTab(count) {
  const tab = document.querySelector && document.querySelector('.tab[data-tab="design"]');
  if (!tab) return;
  tab.classList.toggle('busy', count > 0);
  tab.title = count ? `${count} job${count === 1 ? '' : 's'} running or waiting` : '';
}
