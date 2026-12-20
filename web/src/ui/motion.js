// The Motion tab: the rotational landscape of a two-component assembly.
//
// Same shape as the Design tab, and for the same reason. The panel's job is to
// say which chains the question is about and hand that to the server; the
// server owns the scan. What comes back is a curve, and the curve is drawn in
// the strip under the viewport rather than in here, because a landscape wants
// the width and because dragging along it has to move the thing next to it.
//
// This panel holds the parts that are *settings* -- which chains, how fine, how
// scored -- plus the numbers read off the finished curve.

import { el, clear, fixed } from './dom.js';
import { LandscapePlot, RiseMap, ANGLE_AXIS, sequenceAxis, format } from './plot.js';
import { AXIS_MODES } from '../core/landscape.js';
import { riseGrid } from '../core/landscape-descriptors.js';
import { SS } from '../core/structure.js';
import * as api from '../api.js';

const STATUS_MARK = { queued: '○', running: '◐', done: '●', failed: '✕', cancelled: '–' };
const STEPS = [45, 30, 20, 15, 10, 5, 2];

// The two landscapes the tab can show. They are listed with what they need
// rather than only what they are, because which one applies is decided by what
// is on screen: a lone protein has no rotor, and an assembly's rotation says
// nothing about whether any one chain breathes.
const KINDS = [
  {
    id: 'opening',
    label: 'Local unfolding',
    needs: 'one protein chain',
    blurb: 'Which parts of a single chain come apart on their own, as a free energy per '
      + 'residue. Works on any protein.',
  },
  {
    id: 'rotation',
    label: 'Rigid-body rotation',
    needs: 'two parts',
    blurb: 'One part turned through a whole revolution against another. Needs an assembly '
      + 'that can be split in two — a rotor and an axle.',
  },
  {
    id: 'twostate',
    label: 'Two states',
    needs: 'two structures',
    blurb: 'Drag between a closed state and an open one and watch what moves. For a switch '
      + 'this is the picture: the latch swings and the core holds still. Needs both states '
      + 'loaded.',
  },
];

export function createMotion(app, container, strip) {
  container.append(
    kindSection(app),
    twoStatePanel(app),
    openingPanel(app),
    rotationPanel(app),
    readoutSection(app),
    openingReadout(app)
  );
  createStrip(app, strip);
  // One fetch for the scoring backends, so Rosetta can be offered greyed out
  // with the reason on it rather than failing when pressed.
  app.loadScanBackends();
}

function section(title, ...children) {
  return el('div.section', null, el('h3', null, title), ...children);
}

/** A section that is only in the document when its landscape is the chosen one. */
function forKind(app, kind, node) {
  const draw = () => { node.hidden = app.landscapeKind !== kind; };
  app.on('motion', draw);
  draw();
  return node;
}

/* ------------------------------------------------------------ which landscape */

function kindSection(app) {
  const blurb = el('div.hint');
  const select = el('select.rep-select.wide', {
    title: 'Which degree of freedom the landscape is along',
    onchange: (event) => app.setLandscapeKind(event.target.value),
  }, KINDS.map((kind) => el('option', { value: kind.id }, kind.label)));

  const node = section('Landscape',
    el('div.row.tight', null, select), blurb);

  const draw = () => {
    select.value = app.landscapeKind;
    const kind = KINDS.find((entry) => entry.id === app.landscapeKind);
    clear(blurb);
    if (kind) blurb.append(el('div', null, kind.blurb));
    // Say when the choice was made for you, and on what grounds. A tab that
    // silently opens on a different landscape depending on what was loaded is
    // a tab that looks inconsistent; one that says "this is C30 on C26, so it
    // is a rotor" is one that has told you something about your structure.
    if (!app.landscapeKindPinned && app.landscapeKindWhy) {
      blurb.append(el('div.muted', null, `Chosen for you — ${app.landscapeKindWhy}. `
        + 'Pick one yourself and it will stop changing.'));
    }
  };
  app.on('motion', draw);
  draw();
  return node;
}

/* ----------------------------------------------------------- two states */

/**
 * Drag between two loaded structures.
 *
 * The rotation landscape turns whole chains with scene-graph transforms, which
 * is all a rotor needs and no use at all here: a latch opening is a change
 * *within* a chain, so this one writes coordinates and rebuilds. Everything it
 * does is non-destructive -- the structure as loaded is snapshotted once and
 * `Reset` puts it back.
 */
function twoStatePanel(app) {
  return forKind(app, 'twostate', el('div', null, pairSection(app), sliderSection(app)));
}

function pairSection(app) {
  const from = el('select.rep-select.wide', { title: 'The state to drag away from' });
  const to = el('select.rep-select.wide', { title: 'The state to drag towards' });
  const hold = el('input.sel-input', {
    type: 'text',
    placeholder: 'chain A and resi 1-95',
    title: 'The part that is supposed not to move. Everything is superposed on it first.',
  });
  const status = el('div.hint');

  const pair = el('button.wide', {
    onclick: () => {
      try {
        app.setMorph(app.views[Number(from.value)], app.views[Number(to.value)], hold.value);
      } catch (error) {
        clear(status);
        status.append(el('div.bad', null, error.message));
      }
    },
  }, 'Pair them');

  const node = section('Two states',
    el('div.row.tight', null, el('span.muted', null, 'from'), from),
    el('div.row.tight', null, el('span.muted', null, 'to'), to),
    el('div.row.tight', null, el('span.muted', null, 'hold still'), hold),
    el('div.row.tight', null, pair),
    status);

  const draw = () => {
    const chosen = { from: from.value, to: to.value };
    clear(from);
    clear(to);
    app.views.forEach((view, index) => {
      from.append(el('option', { value: String(index) }, view.label));
      to.append(el('option', { value: String(index) }, view.label));
    });
    // A previous choice is kept only while it still names a view, and `to` is
    // never allowed to be `from`: "0" is a truthy string, so the obvious
    // `chosen.to || fallback` kept a default picked while only one structure
    // was open and left both pickers on it.
    const valid = (value) => value !== '' && Number(value) >= 0
      && Number(value) < app.views.length;
    from.value = valid(chosen.from) ? chosen.from : '0';
    to.value = valid(chosen.to) && chosen.to !== from.value
      ? chosen.to
      : String(app.views.findIndex((_, index) => String(index) !== from.value));
    pair.disabled = app.views.length < 2;

    clear(status);
    if (app.views.length < 2) {
      status.append(el('div', null, 'Load both states to drag between them. A designed open '
        + 'state and the closed one it came from are two files; open them both.'));
      return;
    }
    const morph = app.morph;
    if (!morph) {
      status.append(el('div', null, 'Name the part that should hold still — the core, for a '
        + 'latch. Without it the two states are superposed on everything, and a designed '
        + 'state that came back in the model’s own frame will look as though all of it '
        + 'moved.'));
      return;
    }
    const { pairing } = morph;
    status.append(el('div', null, `${pairing.paired_residues} residues paired`
      + `${pairing.unpaired.from_count || pairing.unpaired.to_count
        ? `, ${pairing.unpaired.from_count} and ${pairing.unpaired.to_count} unpaired`
        : ''}.`));
    if (pairing.renamed) {
      status.append(el('div.muted', null, `${pairing.renamed} paired residues have different `
        + 'names in the two states, so these are two sequences on one backbone rather than '
        + 'one molecule in two shapes. That is normal for a design and worth knowing.'));
    }
    if (pairing.unpaired.from_count > pairing.paired_residues / 4) {
      status.append(el('div.bad', null, 'More than a quarter of one state did not pair. '
        + 'Check the chain ids and residue numbering before reading anything below: two '
        + 'states numbered differently pair almost nothing and report a tiny motion, which '
        + 'reads as “it barely moves”.'));
    }
  };
  app.on('structures', draw);
  app.on('motion', draw);
  draw();
  return node;
}

function sliderSection(app) {
  const list = el('dl.kv');
  const slider = el('input.plot-slider', {
    type: 'range', min: '0', max: '100', step: '1', value: '0',
    oninput: (event) => app.setMorphFraction(Number(event.target.value) / 100),
  });
  const reset = el('button', {
    onclick: () => { slider.value = '0'; app.clearMorph(); },
  }, 'Reset');
  const note = el('div.hint');

  const node = section('Drag between them',
    el('div.row.tight', null, slider),
    el('div.row.tight', null, reset),
    list, note);

  const draw = () => {
    const morph = app.morph;
    node.hidden = app.landscapeKind !== 'twostate' || !morph;
    if (node.hidden) return;
    const { pairing } = morph;
    // The slider follows the fraction rather than owning it. Anything else can
    // move the morph -- Reset, a fresh pairing, a script -- and a thumb left
    // where it was last dragged would be reporting a position the structure is
    // not in.
    const want = String(Math.round((morph.fraction || 0) * 100));
    if (slider.value !== want) slider.value = want;
    clear(list);
    clear(note);
    const add = (key, value, title) => list.append(
      el('dt', { title: title || '' }, key), el('dd', { title: title || '' }, value));

    add('at', `${Math.round((morph.fraction || 0) * 100)}%`,
      'Drag the slider. 0 is the state on the left, 100 the one on the right.');
    add('held still', pairing.superposed_on,
      'What the two states were superposed on before anything was measured');
    add('rmsd there', `${fixed(pairing.rmsd, 2)} Å`,
      'How well the part you said would hold still actually does. Near zero means the two '
      + 'states really do share it; a large number means they do not, and everything below '
      + 'is measured against a frame that does not fit.');
    add('moves most', `${pairing.max_displacement.label}, `
      + `${fixed(pairing.max_displacement.distance, 1)} Å`,
      'The residue that travels furthest between the two states, after superposition');
    if (morph.strain && morph.strain.bonds_checked) {
      add('path strain', `${fixed(morph.strain.worst_departure, 2)} Å`,
        `Worst departure from a 3.8 Å Cα–Cα bond at the midpoint, at `
        + `${morph.strain.worst_at}. The in-between frames are a picture of what moved, not `
        + 'conformations the protein passes through.');
    }

    note.append(el('div', null, 'A straight-line interpolation, atom by atom. The two ends '
      + 'are real structures; everything between them is a cartoon of the difference, and '
      + '“path strain” says how much of one.'));
  };
  app.on('motion', draw);
  app.on('morph', draw);
  app.on('structures', draw);
  draw();
  return node;
}

/* --------------------------------------------------------- rotor and axle */

function rotationPanel(app) {
  return forKind(app, 'rotation',
    el('div', null, componentSection(app), scanSection(app)));
}

function componentSection(app) {
  const status = el('div.hint');
  const rows = el('div');

  const node = section('Rotor and axle',
    el('div.row.tight', null,
      el('button.btn.small.go', {
        title: 'Split the active structure into two parts: two different molecules where '
          + 'there are two, otherwise one subunit against the rest of its own ring. A guess, '
          + 'and usually the right one — change it with From selection.',
        onclick: () => {
          const guess = app.guessComponents();
          if (!guess) app.emit('error', app.motionSplitProblem()
            || 'That structure cannot be split into two parts automatically — pick the '
               + 'chains yourself with From selection.');
        },
      }, 'Guess from molecules'),
      el('button.btn.small', {
        title: 'Forget both',
        onclick: () => app.clearComponents(),
      }, 'Clear')
    ),
    rows, status
  );

  const draw = () => {
    clear(rows);
    for (const [which, label, hint] of [
      ['rotor', 'Rotor', 'The part that turns'],
      ['axle', 'Axle', 'The part it turns against'],
    ]) {
      const chains = app.componentChains(which);
      rows.append(el('div.row.tight', null,
        el('span.muted.opt', { title: hint }, label),
        el('button.btn.small', {
          title: `Use the selected chains as the ${which}`,
          onclick: () => app.setComponentFromSelection(which),
        }, 'From selection'),
        el('span.mono.muted', {
          title: chains.join(' ') || 'nothing chosen',
        }, chains.length
          ? `${chains.length} chain${chains.length === 1 ? '' : 's'}: ${summarise(chains)}`
          : '—')
      ));
    }

    const problem = app.motionSplitProblem();
    const blockers = app.motionBlockers();
    if (problem) status.textContent = problem;
    else if (blockers.length) {
      status.textContent = 'Press Guess, or alt-click a chain and press From selection — '
        + `${blockers.join('; ')}.`;
    } else {
      status.textContent = 'Both parts chosen. The axis is measured from them where they '
        + 'have the symmetry for it, and chosen above where they do not.';
    }
  };

  app.on('motion', draw);
  app.on('structures', draw);
  app.on('selection', draw);
  draw();
  return node;
}

function summarise(chains) {
  return chains.length <= 6 ? chains.join(' ') : `${chains.slice(0, 5).join(' ')} +${chains.length - 5}`;
}

/* ------------------------------------------------------------------ the scan */

function scanSection(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  const progress = el('div.scan-bar', null, el('i'));

  const stepSelect = el('select.rep-select', {
    title: 'How finely to sample the turn. Courbet et al. sampled every 45 degrees; 5 is '
      + 'fine enough to resolve lesser minima and still well under a minute for two '
      + 'components of a few thousand atoms.',
    onchange: (event) => app.updateMotion({ step: Number(event.target.value) }),
  }, STEPS.map((step) => el('option', { value: step, selected: step === app.motion.step },
    `${step}°  (${360 / step} points)`)));

  const axisSelect = el('select.rep-select.wide', {
    title: 'Which rotation to scan. Measured reads the axis off whatever symmetry the two '
      + 'parts have, which is right for a rotor on an axle and meaningless for a complex '
      + 'with none — there, the line joining the two centres is the turn that keeps them '
      + 'in contact.',
    onchange: (event) => app.updateMotion({ axis: event.target.value }),
  }, AXIS_MODES.map((mode) => el('option', {
    value: mode.id, selected: mode.id === app.motion.axis,
  }, mode.label)));

  const backendSelect = el('select.rep-select.wide', {
    title: 'What scores the interface at each angle',
    onchange: (event) => app.updateMotion({ backend: event.target.value }),
  });

  const backendNote = el('div.hint', { hidden: true });

  const riseInput = el('input.sel-input', {
    type: 'number', min: 0, max: 20, step: 0.5, value: app.motion.rise, style: { width: '56px' },
    title: 'Also slide the rotor along the axis by up to this many Angstroms either way, '
      + 'making a two-dimensional landscape. Zero means rotation only. Every step multiplies '
      + 'the work, so start at zero.',
    onchange: (event) => app.updateMotion({ rise: Math.max(0, Number(event.target.value) || 0) }),
  });

  const scanButton = el('button.btn.small.go', {
    onclick: async () => {
      error.textContent = '';
      try {
        await app.submitScan();
      } catch (problem) {
        error.textContent = problem.message;
      }
    },
  }, 'Scan');

  const cancelButton = el('button.btn.small', {
    title: 'Stop it. What has been computed is kept, and scanning again resumes from there.',
    onclick: () => app.cancelScan(),
  }, 'Stop');

  const node = section('Scan',
    el('div.row.tight', null, el('span.muted.opt', null, 'axis'), axisSelect),
    el('div.row.tight', null, el('span.muted.opt', null, 'step'), stepSelect),
    el('div.row.tight', null, el('span.muted.opt', null, 'score by'), backendSelect),
    backendNote,
    el('div.row.tight', null, el('span.muted.opt', null, 'rise ±'), riseInput,
      el('span.muted', null, 'Å')),
    el('div.row.tight', null, scanButton, cancelButton),
    progress, status, error
  );

  const draw = () => {
    const scan = app.landscape;
    const blockers = app.motionBlockers();
    const running = scan && ['queued', 'running'].includes(scan.status);
    scanButton.disabled = blockers.length > 0 || running;
    scanButton.title = blockers.length ? `Cannot scan: ${blockers.join('; ')}` : 'Run the scan';
    cancelButton.hidden = !running;

    if (app.scanBackends) {
      clear(backendSelect);
      for (const backend of app.scanBackends) {
        // Where it runs is on the label, because it is the difference between
        // a scan that happens now and one that needs a server and an account.
        const where = backend.where === 'browser' ? ' — here' : ' — server';
        backendSelect.append(el('option', {
          value: backend.id,
          selected: backend.id === app.motion.backend,
          disabled: !backend.available,
          title: backend.why || (backend.where === 'browser'
            ? `${backend.label}, in ${backend.unit}. Computed in this browser — nothing is `
              + 'uploaded and no account is needed.'
            : `${backend.label}, in ${backend.unit}. Runs on the Python server.`),
        }, backend.available ? backend.label + where : `${backend.label} — unavailable`));
      }
      backendSelect.value = app.motion.backend;
      const chosen = app.scanBackends.find((b) => b.id === app.motion.backend);
      if (chosen && !chosen.available) error.textContent = chosen.why;
      else if (chosen && chosen.where === 'server' && app.scanUnsupported) {
        error.textContent = app.scanUnsupported;
      }
      // Said once, under the menu, rather than left to be inferred from a
      // menu with one entry in it.
      backendNote.textContent = app.scanServerless || '';
      backendNote.hidden = !app.scanServerless;
    }
    // Every step of rise multiplies the work by one more whole turn, so say
    // what has actually been asked for rather than leaving it to be discovered.
    axisSelect.value = app.motion.axis;
    const rises = (Math.floor(Number(app.motion.rise) / (Number(app.motion.riseStep) || 1)) * 2) + 1;
    riseInput.title = Number(app.motion.rise) > 0
      ? `A two-dimensional scan: ${rises} heights at every angle, so ${rises}x the work. `
        + 'The curve shows the best height at each angle.'
      : 'Also slide the rotor along the axis by up to this many Angstroms either way, '
        + 'making a two-dimensional landscape. Zero means rotation only.';

    progress.hidden = !scan || !scan.total;
    if (scan && scan.total) {
      const done = Math.min(1, (scan.progress || 0) / scan.total);
      progress.firstChild.style.width = `${(done * 100).toFixed(1)}%`;
      progress.classList.toggle('running', !!running);
    }

    if (!scan) {
      status.textContent = blockers.length ? '' : (app.motion.backend === 'geometric'
        ? 'Ready. The geometric scan runs in this browser — nothing is uploaded, and a '
          + 'whole turn takes about a second.'
        : 'Ready. An identical scan is never run twice — the result is named after what '
          + 'went into it.');
      return;
    }
    const mark = STATUS_MARK[scan.status] || '·';
    const counted = scan.total ? ` ${scan.progress}/${scan.total} angles` : '';
    const ran = scan.where === 'browser' ? ' · in this browser' : '';
    status.textContent = `${mark} ${scan.status}${counted} · ${fixed(scan.elapsed, 1)}s${ran}`;
    error.textContent = scan.error || error.textContent;
  };

  app.on('motion', draw);
  api.ready.then(draw);
  draw();
  return node;
}

/* ------------------------------------------------------ the unfolding panel */

const PARTITIONS = [1, 3, 5];

function openingPanel(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  const progress = el('div.scan-bar', null, el('i'));
  const chainRow = el('div.row.tight');

  const modelSelect = el('select.rep-select.wide', {
    title: 'What produces the free energy at each residue',
    onchange: (event) => app.updateOpening({ model: event.target.value }),
  });

  const partitionSelect = el('select.rep-select', {
    title: 'The chain is cut into folding units at its secondary structure boundaries, so '
      + 'every residue in a unit gets that unit\'s answer. Repeating the whole calculation '
      + 'with the boundaries shifted and averaging gives each residue a stability of its '
      + 'own. Each pass costs as much as the first.',
    onchange: (event) => app.updateOpening({ partitions: Number(event.target.value) }),
  }, PARTITIONS.map((count) => el('option', { value: count },
    count === 1 ? 'unit boundaries only' : `${count} shifted passes`)));

  const runButton = el('button.btn.small.go', {
    onclick: async () => {
      error.textContent = '';
      try {
        await app.runOpening();
      } catch (problem) {
        error.textContent = problem.message;
      }
    },
  }, 'Compute');

  const cancelButton = el('button.btn.small', {
    title: 'Stop it',
    onclick: () => app.cancelOpening(),
  }, 'Stop');

  const node = section('Unfolding landscape',
    chainRow,
    el('div.row.tight', null, el('span.muted.opt', null, 'model'), modelSelect),
    el('div.row.tight', null, el('span.muted.opt', null, 'detail'), partitionSelect),
    el('div.row.tight', null, runButton, cancelButton),
    progress, status, error
  );

  const draw = () => {
    const scan = app.openingScan;
    const running = scan && ['queued', 'running'].includes(scan.status);
    const blockers = app.openingBlockers().filter((reason) => !reason.includes('already'));
    runButton.disabled = blockers.length > 0 || running;
    runButton.title = blockers.length ? `Cannot compute: ${blockers.join('; ')}` : 'Run it';
    cancelButton.hidden = !running;

    clear(modelSelect);
    for (const model of app.openingModels()) {
      modelSelect.append(el('option', {
        value: model.id,
        selected: model.id === app.opening.model,
        title: model.id === 'contacts'
          ? 'Protection factor from the packing and hydrogen bonding at each amide, with two '
            + 'coefficients from the hydrogen-exchange literature. Milliseconds, any size of '
            + 'protein, and the model whose output has been checked against a known answer.'
          : 'A partial unfolding ensemble: the chain is cut into units, every combination of '
            + 'open and closed is given a free energy from its buried surface, and each '
            + 'segment\'s opening energy comes out of that. Seconds. It also says which '
            + 'segment gives way first and how cooperative the domain is.',
      }, model.label));
    }
    modelSelect.value = app.opening.model;
    partitionSelect.value = String(app.opening.partitions);
    // Shifting boundaries is an ensemble-model idea; the contact model already
    // answers per residue and has nothing to average.
    partitionSelect.disabled = app.opening.model !== 'ensemble';

    clear(chainRow);
    const domain = app.openingDomain();
    chainRow.append(
      el('span.muted.opt', { title: 'Which chain the landscape is about' }, 'chain'),
      el('button.btn.small', {
        title: 'Use the selected chain',
        onclick: () => app.setOpeningFromSelection(),
      }, 'From selection'),
      el('button.btn.small', {
        title: 'Back to the longest protein chain',
        onclick: () => app.updateOpening({ chains: null }),
        disabled: !app.opening.chains,
      }, 'Longest'),
      el('span.mono.muted', null, domain
        ? `${domain.chains.join(' ')} · ${domain.residues.length} res`
        : '—')
    );

    progress.hidden = !running;
    if (running) {
      progress.firstChild.style.width = `${((scan.progress || 0) * 100).toFixed(0)}%`;
      progress.classList.add('running');
    }

    if (blockers.length) { status.textContent = blockers.join('; '); return; }
    if (!scan) {
      status.textContent = app.opening.model === 'contacts'
        ? 'Ready. Runs in this browser in a few milliseconds — nothing is uploaded.'
        : 'Ready. A few hundred surface-area calculations, so a second or so for a small '
          + 'domain and longer for a long chain.';
      return;
    }
    const mark = STATUS_MARK[scan.status] || '·';
    status.textContent = `${mark} ${scan.status} · ${fixed(scan.elapsed, 2)}s · `
      + `${scan.request.residues} residues, ${scan.model.label.toLowerCase()}`;
    error.textContent = scan.error || error.textContent;
  };

  app.on('motion', draw);
  app.on('structures', draw);
  app.on('selection', draw);
  draw();
  return forKind(app, 'opening', node);
}

function openingReadout(app) {
  const list = el('dl.kv');
  const notes = el('div.hint');
  const node = section('What the curve says', list, notes);

  const draw = () => {
    clear(list);
    clear(notes);
    const result = app.openingResult();
    node.hidden = app.landscapeKind !== 'opening' || !result;
    if (node.hidden) return;

    const add = (key, value, title) => {
      if (value === null || value === undefined || value === '') return;
      list.append(el('dt', { title: title || '' }, key), el('dd', { title: title || '' }, value));
    };

    add('dG open', `${format(result.lowest)} to ${format(result.highest)} kcal/mol`,
      'The free energy of opening the local structure at a residue. This is what hydrogen-'
      + 'deuterium exchange measures, so these are predictions of a measurable number and '
      + 'not scores in arbitrary units. Real values run from under 1 to about 10.');
    add('median', `${format(result.median)} kcal/mol`);
    add('cooperativity', fixed(result.cooperativity, 2),
      'The fraction of the chain within one kcal/mol of the median. Near one is a domain '
      + 'that comes apart all at once; a low number is a domain with pieces that breathe '
      + 'independently of the rest. This is the quantity the HDX survey found to differ '
      + 'between domains sharing a fold and even a global stability.');
    if (result.global_dG !== null && result.global_dG !== undefined) {
      add('global dG', `${format(result.global_dG)} kcal/mol`,
        'What the ensemble makes of unfolding the whole chain. The weakest number here: '
        + 'across ten proteins it was not fitted to, this is out by about 9 kcal/mol RMS, '
        + 'because it is a small difference between two terms of ninety. Read it as an '
        + 'order of magnitude. The ordering above does not depend on it.');
    }
    if (result.native_fraction !== null && result.native_fraction !== undefined) {
      add('native', `${(result.native_fraction * 100).toFixed(0)}%`,
        'How much of the ensemble is the fully folded state. A real folded protein is above '
        + '95%; well below that means the energy function has this one coming apart, and the '
        + 'segment energies should be read as an ordering only.');
    }
    if (result.opens_first) {
      add('opens first', `${result.opens_first.label} (${format(result.opens_first.open_alone)})`,
        'The segment with the lowest opening energy — the first thing to give way, and the '
        + 'place to put a stabilising mutation.');
    }
    if (result.prolines) {
      add('no data', `${result.prolines} proline${result.prolines === 1 ? '' : 's'}`,
        'A proline has no backbone amide hydrogen, so it has nothing to exchange and no '
        + 'dG_open. Left as a gap in the curve rather than drawn as a zero.');
    }

    if (result.soft_segments && result.soft_segments.length) {
      notes.append(el('div', null, 'Least protected: '
        + result.soft_segments.map((seg) => `${seg.from}–${seg.to}`).join(', ')
        + '. These are the runs that open well before the rest of the fold does.'));
    }
    if (result.units && result.units.length) {
      notes.append(el('div', null, `Opening order: `
        + result.units.slice(0, 5).map((unit) => unit.label).join(' → ')
        + (result.units.length > 5 ? ' → …' : '') + '.'));
    }
    if (result.model === 'contacts') {
      notes.append(el('div', null, 'Scored from the packing and hydrogen bonding at each '
        + 'amide. It predicts how protected a residue is; it has no notion of segments '
        + 'opening together, so it cannot tell you whether the domain is cooperative. '
        + 'Switch to the ensemble model for that.'));
    }
    if (result.residual > 0.05) {
      notes.append(el('div', null,
        `${(result.residual * 100).toFixed(0)}% of the ensemble is in the most-open states `
        + 'that were enumerated, which means the states beyond them are not negligible and '
        + 'the truncation is showing. Treat the numbers as an ordering.'));
    }
    if (result.native_is_minimum === false) {
      notes.append(el('div', null, 'The energy function does not make the fully folded '
        + 'structure the most stable state of this chain. That is a result about the model, '
        + 'not about the protein — read the ordering and ignore the absolute values.'));
    }
    notes.append(el('div', null, 'The viewport is coloured by this curve: red opens easily, '
      + 'blue only when the whole chain does. Dragging the cursor sweeps the energy through '
      + 'the structure.'));
  };

  app.on('motion', draw);
  app.on('structures', draw);
  draw();
  return node;
}

/* -------------------------------------------------------------- the numbers */

function readoutSection(app) {
  const list = el('dl.kv');
  const notes = el('div.hint');
  // The one number here that validates the scorer rather than describing the
  // assembly, so it leads rather than sitting eighth in a list of eight. For a
  // deposited structure the pose in the file is the one nature picked: a scorer
  // worth anything puts it at or near the bottom of its own landscape, and a
  // poor rank is a result about the scoring function, not about the protein.
  const verdict = el('div.plot-verdict', { hidden: true });
  const node = section('What the curve says', verdict, list, notes);

  const draw = () => {
    clear(list);
    clear(notes);
    verdict.hidden = true;
    const scan = app.landscape;
    const descriptors = scan && scan.descriptors;
    const axis = scan && scan.axis;
    node.hidden = app.landscapeKind !== 'rotation' || !descriptors || !descriptors.complete;
    if (node.hidden) return;

    const add = (key, value, title) => {
      if (value === null || value === undefined || value === '') return;
      list.append(el('dt', { title: title || '' }, key), el('dd', { title: title || '' }, value));
    };

    // The axis first, because every other number is measured about it and a bad
    // one invalidates all of them.
    if (axis) {
      add('axis', axis.source || 'given',
        'Everything below is measured about this. A scan about the wrong axis is a curve '
        + 'that means nothing while looking perfectly reasonable.');
      const folds = [];
      if (axis.rotor_fold > 1) folds.push(`rotor C${axis.rotor_fold}`);
      if (axis.axle_fold > 1) folds.push(`axle C${axis.axle_fold}`);
      if (folds.length) add('symmetry', folds.join(', '), 'Measured from each component by '
        + 'superposing a chain onto its symmetry mates');
      if (axis.agreement !== null && axis.agreement !== undefined) {
        add('axis agree', `${fixed(axis.agreement, 2)}°`,
          'Angle between the axis the rotor implies and the axis the axle implies. A large '
          + 'number means the two parts do not share an axis and the scan is not measuring '
          + 'what it claims to.');
      }
    }

    add('period', `${fixed(descriptors.period, 1)}°`,
      'The spacing the curve actually repeats at, taken as the common divisor of every '
      + 'frequency carrying power — not the strongest frequency, which is the shape of one '
      + 'well rather than the spacing of them.');
    if (descriptors.expected_period) {
      // Three outcomes, not two. A scan too coarse to carry the frequency has
      // not failed the check, it has not run it — and a ✕ there would read as
      // the assembly disagreeing with its own symmetry.
      const verdict = !descriptors.period_resolvable ? ' — too coarse to check'
        : (descriptors.period_matches_symmetry ? ' ✓' : ' ✕');
      add('symmetry says', `${fixed(descriptors.expected_period, 1)}°${verdict}`,
        'What symmetry forces the period to be: 360 over the lowest common multiple of the '
        + 'two folds. This is a prediction the scan has to meet, not something read off it.');
    }
    add('wells', `${descriptors.deep_count} deep`
      + (descriptors.lesser_count ? `, ${descriptors.lesser_count} lesser` : ''),
      `Split at a prominence of ${fixed(descriptors.prominence_threshold, 2)}, a tenth of the `
      + 'range');
    add('barrier', fixed(descriptors.barrier_mean, 2), 'Mean height to climb out of a well, '
      + 'going forwards');
    add('depth range', fixed(descriptors.range, 2), 'Highest point minus lowest');
    add('asymmetry', descriptors.asymmetry === null ? '—' : fixed(descriptors.asymmetry, 3),
      'Forward barrier against reverse, averaged over the wells, from -1 to 1. Zero is a '
      + 'rotor equally happy to turn either way; away from zero is ratchet-like.');
    if (descriptors.deposited) {
      const { rank, of, is_minimum: isMinimum } = descriptors.deposited;
      add('as loaded', `rank ${rank} of ${of}${isMinimum ? ', in a well' : ''}`,
        'Where the orientation you loaded sits in its own landscape. For an experimental '
        + 'structure this is the one check that needs no reference curve: the deposited pose '
        + 'should be at or near the bottom, and a poor rank is a result about the scorer.');

      // Stated as a verdict, not just a rank. The three bands are the honest
      // reading: at the bottom the scorer agrees with the structure, in the
      // top tenth it is at least close, and below that the curve is evidence
      // about the scoring function.
      const share = of > 1 ? (rank - 1) / (of - 1) : 0;
      const tone = rank === 1 ? 'good' : (share <= 0.1 ? 'fair' : 'poor');
      const says = rank === 1
        ? `The orientation you loaded is the best of all ${of} scored`
        : (share <= 0.1
          ? `The orientation you loaded ranks ${rank} of ${of} — within the top tenth`
          : `The orientation you loaded ranks ${rank} of ${of}`);
      const because = rank === 1
        ? `${isMinimum ? ', and sits in a well' : ''}. The scorer agrees with the structure.`
        : (share <= 0.1
          ? '. Close enough to call the scorer consistent with the structure.'
          : '. For a deposited structure that is a result about the scorer rather than '
            + 'about the assembly — read the depths with that in mind.');
      clear(verdict);
      verdict.className = `plot-verdict ${tone}`;
      verdict.append(el('b', null, 'as loaded'), document.createTextNode(` ${says}${because}`));
      verdict.hidden = false;
    }

    // The derivatives, after the shape of the curve and before the caveats
    // about it. A torque and a stiffness are what a mechanism is specified in,
    // and they are the same curve read one and two times differentiated -- so
    // they belong beside it rather than in a tab of their own.
    const moves = scan && scan.mechanics;
    if (moves && moves.complete) {
      // Always spelt out, including when it is `a.u.` -- a bare "176.49/°" is a
      // number with no unit on it, which is the one thing nothing here prints.
      const u = ` ${moves.unit}`;
      add('torque', `${fixed(moves.peak_torque, 4)}${u}/°`,
        `The steepest the curve gets — minus its slope, at ${fixed(moves.peak_torque_angle, 1)}°. `
        + 'This is what pushes the rotor back towards a well, and in a rigid scan it is an '
        + 'upper bound: nothing here can move a side chain out of the way.');
      if (moves.stroke !== null) {
        add('step', `${fixed(moves.stroke, 1)}° × ${moves.steps_per_turn}`,
          'How far round it is from one deep well to the next, and how many of them there are '
          + 'in a turn. For a stepper this is the step size.');
      }
      if (moves.work_per_step !== null) {
        add('work / step', `${fixed(moves.work_per_step, 3)}${u}`,
          'What it costs to leave a deep well — the mean prominence. Whatever drives this '
          + 'mechanism has to deliver at least this much per step.');
      }
      if (moves.mean_stiffness !== null) {
        add('stiffness', `${fixed(moves.mean_stiffness, 5)}${u}/°²`,
          'Curvature at the bottom of a well: the torsional spring constant. A stiff well '
          + 'holds its orientation; a soft one lets it rattle.');
      }
      const axial = moves.axial;
      if (axial && axial.complete) {
        add('axial force', `${fixed(axial.force_peak, 4)}${u}/Å`,
          `Along the axis rather than about it, read at ${fixed(axial.at_angle, 1)}° — the best `
          + 'angle in the scan. This is the piston coordinate: minus the slope of the score '
          + 'against the slide.');
        add('travel', `${fixed(axial.travel, 2)} Å`,
          `How far it slides from the bottom before paying ${fixed(axial.travel_threshold, 3)}, `
          + 'a tenth of the depth range. The stroke of a linear joint, as far as this scan '
          + 'can resolve it.');
        if (axial.stiffness !== null) {
          add('axial stiffness', `${fixed(axial.stiffness, 4)}${u}/Å²`,
            'Curvature along the axis: the spring constant of the slide.');
        }
      }
      if (moves.physical) {
        add('in pN nm', `${fixed(moves.physical.torque_peak_pn_nm, 2)} pN nm/rad`,
          `${moves.physical.note}. Only available because this scan was scored in kcal/mol; `
          + 'the geometric backend has no units to convert.');
        if (moves.physical.axial_force_peak_pn !== null) {
          add('in pN', `${fixed(moves.physical.axial_force_peak_pn, 1)} pN`,
            'The axial force in piconewtons, which is the unit a single-molecule experiment '
            + 'would report it in.');
        }
      }
    }

    if (axis && axis.measured === false) {
      notes.append(el('div', null, 'This assembly has no symmetry to measure an axis from, '
        + `so the scan turned the rotor about ${axis.source}. That is a real degree of `
        + 'freedom and the curve is a real measurement of it, but it is a choice rather '
        + 'than a property of the structure — and symmetry forces no period here, so there '
        + 'is nothing to check the curve against.'));
    }
    if (descriptors.period_note) {
      notes.append(el('div', null, `Period: ${descriptors.period_note}.`));
    }
    if (descriptors.asymmetry === null && descriptors.asymmetry_note) {
      notes.append(el('div', null, `Asymmetry: ${descriptors.asymmetry_note}.`));
    }
    if (descriptors.clash_free_fraction < 0.5) {
      notes.append(el('div', null,
        `Only ${Math.round(descriptors.clash_free_fraction * 100)}% of the turn is clash-free. `
        + 'This assembly is interdigitated rather than free to rotate, so most of the curve is '
        + 'a steric wall and the well depths below are not comparable to a design that turns.'));
    }
    if (moves && moves.complete && !moves.physical) {
      notes.append(el('div', null, `Mechanics: ${moves.note} `
        + 'The step and the travel are lengths and angles, so those are real either way.'));
    }
    if (moves && moves.axial && moves.axial.complete && moves.axial.clipped) {
      notes.append(el('div', null, `Travel: ${moves.axial.note}.`));
    }
    if (scan.backend && scan.backend.id === 'geometric') {
      notes.append(el('div', null, 'Scored on geometry — buried area, overlap and gap, in '
        + 'arbitrary units. It finds the orientations that pack well. It is not a force field '
        + 'and these are not binding energies.'));
    }
  };

  app.on('motion', draw);
  draw();
  return node;
}

/* --------------------------------------------------------------- the strip */

/**
 * The plot, docked under the viewport.
 *
 * It lives inside the viewport rather than in the panel grid so that adding it
 * cannot disturb the three-column layout -- the same reason the labels and the
 * loading spinner are positioned in there. It is not present until there is a
 * curve to draw, because an empty chart taking a fifth of the viewport is worse
 * than no chart.
 */
function createStrip(app, strip) {
  const canvas = el('div.plot-area');
  const title = el('span.plot-title');
  const cursorLabel = el('span.mono.plot-angle');

  // One plot, two landscapes. Which one it is showing decides what a scrub
  // means -- turning the rotor, or moving along the chain -- so every control
  // in here asks `app.landscapeKind` rather than assuming.
  const showing = () => (app.landscapeKind === 'opening'
    ? (app.openingResult() ? 'opening' : null)
    : (app.landscape && app.landscape.points && app.landscape.points.length ? 'rotation' : null));

  const plot = new LandscapePlot(canvas, {
    onScrub: (value) => {
      if (app.landscapeKind === 'opening') app.setOpeningCursor(value);
      else app.setRotorAngle(value);
    },
  });

  // The second dimension, when there is one. Hidden for a rotation-only scan
  // rather than drawn one row tall, and never shown for the opening landscape,
  // which has no height axis to have.
  const riseArea = el('div.risemap-area', { hidden: true });
  const riseMap = new RiseMap(riseArea);

  const slider = el('input.plot-slider', {
    type: 'range', min: 0, max: 359, step: 1, value: 0,
    oninput: (event) => {
      if (app.landscapeKind === 'opening') app.setOpeningCursor(Number(event.target.value));
      else app.setRotorAngle(Number(event.target.value));
    },
  });

  const stepBy = (delta) => {
    if (showing() === 'opening') {
      app.setOpeningCursor(app.openingCursor + delta);
      return;
    }
    const points = (app.landscape && app.landscape.points) || [];
    if (!points.length) return;
    const angles = [...new Set(points.map((p) => p.angle))].sort((a, b) => a - b);
    const here = angles.indexOf(app.rotorAngle);
    const next = angles[((here < 0 ? 0 : here) + delta + angles.length) % angles.length];
    app.setRotorAngle(next);
  };

  /** Next feature of interest: a deep well, or the next soft segment. */
  const jump = (delta) => {
    if (showing() === 'opening') {
      const result = app.openingResult();
      // The segment boundaries are the interesting places on this curve: a
      // step between two stability tiers is where one structural element ends
      // and a less stable one begins.
      const edges = [...new Set(result.points
        .filter((point, index) => index === 0
          || point.score !== result.points[index - 1].score)
        .map((point) => point.index))].sort((a, b) => a - b);
      if (!edges.length) return;
      const ahead = delta > 0
        ? edges.find((i) => i > app.openingCursor)
        : [...edges].reverse().find((i) => i < app.openingCursor);
      app.setOpeningCursor(ahead === undefined ? edges[delta > 0 ? 0 : edges.length - 1] : ahead);
      return;
    }
    const minima = ((app.landscape || {}).descriptors || {}).minima || [];
    const deep = minima.filter((m) => m.deep).map((m) => m.angle).sort((a, b) => a - b);
    if (!deep.length) return;
    const ahead = delta > 0
      ? deep.find((a) => a > app.rotorAngle + 1e-6)
      : [...deep].reverse().find((a) => a < app.rotorAngle - 1e-6);
    app.setRotorAngle(ahead === undefined ? deep[delta > 0 ? 0 : deep.length - 1] : ahead);
  };

  const prevJump = el('button.btn.small.ghost', { onclick: () => jump(-1) }, '\u27e8\u27e8');
  const prevStep = el('button.btn.small.ghost', { onclick: () => stepBy(-1) }, '\u27e8');
  const nextStep = el('button.btn.small.ghost', { onclick: () => stepBy(1) }, '\u27e9');
  const nextJump = el('button.btn.small.ghost', { onclick: () => jump(1) }, '\u27e9\u27e9');
  const resetButton = el('button.btn.small.ghost', {
    onclick: () => {
      if (app.landscapeKind === 'opening') app.setOpeningCursor(0);
      else app.setRotorAngle(0);
    },
  }, 'Reset');

  strip.append(
    el('div.plot-head', null,
      title,
      el('span.group.right', null,
        prevJump, prevStep, cursorLabel, nextStep, nextJump, resetButton,
        el('button.icon', {
          title: 'Hide the landscape', onclick: () => { strip.hidden = true; app.viewer.resize(); },
        }, '\u00d7')
      )),
    canvas,
    riseArea,
    el('div.plot-foot', null, slider)
  );
  strip.hidden = true;

  const draw = () => {
    const kind = showing();
    const had = !strip.hidden;
    strip.hidden = !kind;
    if (had !== !strip.hidden) app.viewer.resize();
    if (strip.hidden) return;

    if (kind === 'opening') {
      const scan = app.openingScan;
      const result = app.openingResult();
      const axis = sequenceAxis(result.points);
      title.textContent = `${scan.request.name} chain ${scan.request.chains.join(' ')} \u2014 `
        + `${result.count} residues, ${scan.model.label.toLowerCase()}`;
      const here = result.points[app.openingCursor];
      plot.setData({
        points: result.points,
        minima: [],
        label: result.label,
        unit: result.unit,
        axis,
        threshold: here ? here.score : null,
        empty: 'No landscape yet \u2014 press Compute.',
        describe: (point) => [
          ['residue', `${point.name} ${point.seq}`],
          ['chain', point.chain],
          [result.label, point.score === null ? 'no amide'
            : `${format(point.score)} ${result.unit}`],
          ['structure', SS_LABEL[point.ss] || ''],
          ['contacts', point.contacts === undefined ? null : String(point.contacts)],
        ],
      });
      riseArea.hidden = true;
      strip.classList.remove('has-rise');
      prevJump.title = 'Previous segment boundary';
      nextJump.title = 'Next segment boundary';
      prevStep.title = 'Previous residue';
      nextStep.title = 'Next residue';
      resetButton.title = 'Back to the start of the chain';
      slider.title = 'Sweep along the chain. Everything that opens more easily than the '
        + 'residue under the cursor is coloured as open in the viewport.';
      slider.max = String(Math.max(0, result.points.length - 1));
      drawCursor();
      return;
    }

    const scan = app.landscape;
    const points = scan.points || [];
    const descriptors = scan.descriptors || {};
    const backend = scan.backend || {};
    title.textContent = `${(scan.request && scan.request.name) || 'Landscape'} \u2014 `
      + `${scan.progress}/${scan.total} angles`
      + (descriptors.period ? `, period ${fixed(descriptors.period, 1)}\u00b0` : '');
    plot.setData({
      points,
      minima: descriptors.minima || [],
      label: backend.label || 'score',
      unit: backend.unit || '',
      period: descriptors.period || 0,
      total: scan.total || points.length,
      axis: ANGLE_AXIS,
      empty: 'No landscape yet \u2014 choose a rotor and an axle, then Scan.',
    });
    // A scan with `rise ±` set scored a surface; the curve above plots the best
    // height at each angle, and this is the rest of it.
    const grid = riseGrid(points);
    const hadRise = !riseArea.hidden;
    riseArea.hidden = !grid;
    // The strip is a fixed height, so without this the map would be drawn in
    // space taken from the curve -- which is the view most scans only have.
    strip.classList.toggle('has-rise', !!grid);
    if (grid) riseMap.setData({ grid, axis: ANGLE_AXIS, unit: backend.unit || '' });
    if (hadRise !== !!grid) app.viewer.resize();
    prevJump.title = 'Previous deep well';
    nextJump.title = 'Next deep well';
    prevStep.title = 'Previous angle';
    nextStep.title = 'Next angle';
    resetButton.title = 'Back to the orientation as loaded';
    slider.title = 'Turn the rotor. The plot cursor and the assembly are the same control.';
    slider.max = '359';
    drawCursor();
  };

  const drawCursor = () => {
    if (showing() === 'opening') {
      const result = app.openingResult();
      const point = result.points[app.openingCursor];
      plot.setCursor(app.openingCursor);
      plot.threshold = point ? point.score : null;
      slider.value = String(app.openingCursor);
      cursorLabel.textContent = point
        ? `${point.name}${point.seq} \u00b7 ${format(point.score)}` : '';
      return;
    }
    plot.setCursor(app.rotorAngle);
    slider.value = String(Math.round(app.rotorAngle));
    cursorLabel.textContent = `${fixed(app.rotorAngle, 1)}\u00b0`;
  };

  app.on('motion', draw);
  app.on('structures', draw);
  app.on('motion-angle', drawCursor);
  app.on('opening-cursor', drawCursor);
  draw();
  return strip;
}

const SS_LABEL = { [SS.HELIX]: 'helix', [SS.SHEET]: 'strand', [SS.COIL]: 'coil', [SS.TURN]: 'turn' };
