// The design panel: pick a site, draw a shape, send a job, load what comes
// back. The panel never talks to a model -- it produces a job spec and hands it
// to the server, which owns the queue and the runner.

import { el, clear, fixed } from './dom.js';
import { VOLUME_SHAPES } from '../render/volume.js';
import { LIGANDMPNN_NOISE, dockArchitecture, summariseSpec } from '../design/spec.js';
import { downloadText } from '../io/write.js';
import * as api from '../api.js';
import * as auth from '../auth.js';
import { activitySection } from './activity.js';
import { isBusy } from '../job-watch.js';

const STATUS_MARK = { queued: '○', running: '◐', done: '●', failed: '✕', cancelled: '–' };

// What a finished job's results are called, per stage. Three different things
// come back from the three stages and calling them all "designs" was fine
// while there were two.
const RESULT_WORD = {
  binder: 'designs', fold: 'sequences', placer: 'models', predict: 'predictions', dock: 'docks',
};

/** Why nothing can be docked here, or '' when it can. */
function dockReady(app) {
  if (app.dockAuth) {
    return 'Sign in to dock. RPXDock runs on the hosted machine, which needs an account; '
      + 'anyone can make one.';
  }
  if (!app.dockCatalogue) {
    return 'This server cannot dock. Restart it: python3 -m proteincad';
  }
  return app.dockCatalogue.available === false ? app.dockCatalogue.why : '';
}

/** Why a complex cannot be predicted here, or '' when it can. */
function predictReady(app) {
  if (app.predictAuth) {
    return 'Sign in to predict a complex. Boltz-1 runs on the hosted GPU, which needs an '
      + 'account; anyone can make one.';
  }
  if (!app.predictCatalogue) {
    return 'This server cannot predict a complex. Restart it: python3 -m proteincad';
  }
  return app.predictCatalogue.available === false ? app.predictCatalogue.why : '';
}

/**
 * Why the site cannot be scored yet, or '' when it can.
 *
 * Asked where the cursor is -- in the tooltip and under the row -- rather than
 * by greying the button out. The same choice the fold button makes, for the
 * same reason: the fix is a sentence, and a disabled control cannot say one.
 */
function siteReady(app) {
  // Signed out first, because on the hosted deployment it is the likely one
  // and the other message -- restart your server -- is advice a person reading
  // a website cannot take.
  if (app.placerAuth) {
    return 'Sign in to score a site. PLACER runs on the hosted GPU, which needs an '
      + 'account; anyone can make one.';
  }
  if (!app.placerCatalogue) {
    return 'This server cannot score a site. Restart it: python3 -m proteincad';
  }
  if (app.design.placerMode === 'ligand') {
    return app.design.placerLigand
      ? '' : 'Pick a ligand in "Score a site" above — PLACER needs one that is already '
             + 'in the structure.';
  }
  return app.design.placerResidue
    ? '' : 'Pick the residue at the centre of the site in "Score a site" above.';
}

export function createDesign(app, container) {
  // The Mutate section in the inspector sends predictions and says why not in these words.
  app.predictBlocker = () => predictReady(app);
  const jobs = jobsSection(app);
  // First, because it answers the question somebody opens the tab with while
  // anything is running. The full list stays at the bottom.
  const happening = activitySection(app, {
    onDetails: () => jobs.scrollIntoView({ behavior: 'smooth' }),
  });
  container.append(happening, accountSection(app), machineSection(app), siteSection(app),
                   volumeSection(app), runSection(app), advancedSection(app),
                   dockSection(app),
                   foldSection(app), predictSection(app), placerSection(app),
                   gpuSection(app),
                   computeSection(app), jobs);
  // One fetch, after the sections exist to be filled in. Everything that
  // depends on it redraws off the `catalogue` event.
  app.loadDesignCatalogue();
}

function section(title, ...children) {
  return el('div.section', null, el('h3', null, title), ...children);
}

/* ---------------------------------------------------------------- account */

/**
 * Who you are signed in as, and what is left of your allowance.
 *
 * Present only on a deployment that asks people to sign in. Running proteinCAD
 * yourself, there is nobody to be and nothing to count, so this section is not
 * there at all rather than there and empty.
 */
function accountSection(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  // Two ways in, because they are two different situations and only one of
  // them is obvious. Somebody who has an account knows to press Sign in;
  // somebody who does not would otherwise be looking at a button that, as far
  // as they can tell, is not for them.
  const signIn = el('button.btn.small', {
    title: 'Already have an account? Sign in to send designs to the GPU',
    onclick: () => auth.signIn(),
  }, 'Sign in');
  const signUp = el('button.btn.small.go', {
    title: 'Create an account — an email address and a password, and a code to '
      + 'confirm the address',
    onclick: () => auth.signUp(),
  }, 'Create account');
  const signOut = el('button.btn.small.ghost', {
    title: 'Sign out on this device',
    onclick: () => auth.signOut(),
  }, 'Sign out');

  const node = section('Account',
    el('div.row.tight', null, signUp, signIn, signOut), status, error);
  node.hidden = true;

  // Whether a stranger who makes an account can run designs here. Asked of the
  // one route that needs no sign-in, so the answer is on screen before somebody
  // spends a minute confirming an address to find out. Assumed open until the
  // server says otherwise: an older API says nothing, and that is not "closed".
  let openToPublic = true;
  api.get('health').then((r) => r.json()).then((health) => {
    openToPublic = health.open_to_public !== false;
    signIn.title = openToPublic
      ? 'Already have an account? Sign in to send designs to the GPU'
      : 'Already have an account? Sign in to get your campaigns and settings back';
    signUp.title = openToPublic
      ? 'Create an account — an email address and a password, and a code to confirm '
        + 'the address'
      : 'Create an account to keep your agent campaigns and settings with you. It does '
        + 'not include the GPU: designing on proteinCAD\u2019s GPUs is not open to the public yet';
    draw();
  }).catch(() => {});

  const draw = () => {
    node.hidden = !api.guarded();
    if (node.hidden) return;

    const who = auth.who();
    const inside = auth.signedIn();
    signIn.hidden = inside;
    signUp.hidden = inside;
    signOut.hidden = !inside;
    error.textContent = auth.problem || '';

    if (!inside) {
      status.textContent = openToPublic
        ? 'You can look at structures without an account. Sending a '
          + 'design needs one — anyone can make one, it takes a minute.'
        : 'You can look at structures without an account, and use the agent with your own '
          + 'OpenAI or Anthropic key. An account keeps your campaigns and settings with '
          + 'you on any laptop. Designing on proteinCAD\u2019s own GPUs is not open to the '
          + 'public yet.';
      return;
    }

    const name = (who && (who.email || who.username)) || 'signed in';
    const quota = app.quota;
    if (!quota) {
      status.textContent = name;
      return;
    }
    // The shared pool, when this account is a guest on somebody else's
    // deployment. Said out loud because running out of it is otherwise
    // indistinguishable from running out of your own allowance, and the two
    // have different answers: one waits for midnight, the other does not
    // come back today however long you wait.
    if (quota.closed) {
      // "0 of 0 jobs today, resets in 3 hours" would say it comes back. It does not.
      status.textContent = `${name} — signed in. ${quota.notice}`;
      return;
    }
    if (quota.unlimited) {
      // No number to say "of": there is no daily or at-once limit on this
      // account. What bounds spending is the campaign's own GPU budget and the
      // approval click, and that is what a person reading this needs to know.
      const n = Number(quota.used) || 0;
      status.textContent = `${name} — ${n} job${n === 1 ? '' : 's'} today. No daily or at-once `
        + 'limit on this account: a campaign\u2019s own GPU budget, and your approval, are what '
        + 'bound the spending.';
      return;
    }
    const pool = quota.pool
      ? ` ${quota.pool_used} of ${quota.pool} shared guest jobs used.`
      : '';
    status.textContent = `${name} — ${quota.used} of ${quota.daily} jobs today, `
      + `${quota.concurrent} at a time.${pool} Resets in ${quota.resets_in}.`;
  };

  // Three things move this: finishing a sign-in, a 401 on any call, and the
  // job list coming back with a new count on it.
  auth.onChange(draw);
  api.onSignIn(draw);
  app.on('design', draw);
  api.ready.then(draw);
  draw();
  return node;
}

/* ------------------------------------------------------------------- site */

function siteSection(app) {
  const status = el('div.hint');
  const pickButton = el('button.btn.small', {
    title: 'Click residues on the target to mark where the new structure should bind',
    onclick: () => app.setMode(app.mode === 'hotspot' ? 'select' : 'hotspot'),
  }, 'Pick site');

  const node = section('Design site',
    el('div.row.tight', null,
      pickButton,
      el('button.btn.small', {
        title: 'Use the current selection as the site',
        onclick: () => app.hotspotsFromSelection(),
      }, 'From selection'),
      el('button.btn.small', { onclick: () => app.clearHotspots() }, 'Clear')
    ),
    status
  );

  const update = () => {
    pickButton.classList.toggle('on', app.mode === 'hotspot');
    const view = app.designTarget();
    const count = app.hotspotCount;
    if (!app.views.length) status.textContent = 'Load a structure first.';
    else if (!count) {
      status.textContent = app.mode === 'hotspot'
        ? 'Click residues on the target. Click again to unpick.'
        : 'No site picked yet.';
    } else {
      status.textContent = `${count} residue${count === 1 ? '' : 's'} on ${view ? view.label : '—'}`;
    }
  };

  app.on('design', update);
  app.on('settings', update);
  app.on('structures', update);
  update();
  return node;
}

/* ----------------------------------------------------------------- volume */

function volumeSection(app) {
  const info = el('div.hint');
  const shapeButtons = {};
  const fields = {};

  const commitSize = () => {
    if (!app.volume) return;
    app.volume.setSize(+fields.x.value || 1, +fields.y.value || 1, +fields.z.value || 1);
    app.emit('design');
  };

  for (const key of ['x', 'y', 'z']) {
    fields[key] = el('input.num', {
      type: 'number', min: 2, step: 1, value: 20,
      onchange: commitSize,
      onkeydown: (event) => { if (event.key === 'Enter') commitSize(); event.stopPropagation(); },
    });
  }

  const node = section('Shape and size',
    el('div.row.tight', null,
      ...VOLUME_SHAPES.map((shape) => (shapeButtons[shape.id] = el('button.btn.small', {
        title: `Place a ${shape.label.toLowerCase()} where the new structure should go`,
        onclick: () => app.addVolume(shape.id),
      }, shape.label))),
      el('button.btn.small', { onclick: () => app.removeVolume() }, 'Remove')
    ),
    el('div.row.tight', null, el('span.muted.axis', null, 'size'), fields.x, fields.y, fields.z),
    el('div.row.tight', null,
      el('button.btn.small', {
        title: 'Drag the handle to resize the volume',
        onclick: () => { app.setTransformTarget('volume'); app.attachGizmo('scale'); },
      }, 'Resize'),
      el('button.btn.small', {
        title: 'Drag the handle to move the volume',
        onclick: () => { app.setTransformTarget('volume'); app.attachGizmo('translate'); },
      }, 'Move'),
      el('button.btn.small', {
        title: 'Use the volume estimate as the binder length',
        onclick: () => {
          if (!app.volume) return;
          const n = app.volume.residueEstimate;
          app.updateDesign({ lengthMin: Math.max(20, Math.round(n * 0.85)), lengthMax: Math.round(n * 1.15) });
        },
      }, 'Use as length')
    ),
    info
  );

  const update = () => {
    for (const [id, button] of Object.entries(shapeButtons)) {
      button.classList.toggle('on', !!app.volume && app.volume.shape === id);
    }
    for (const key of Object.keys(fields)) fields[key].disabled = !app.volume;
    if (!app.volume) {
      info.textContent = 'Optional. A volume sets how big the new structure should be.';
      return;
    }
    const [x, y, z] = app.volume.size;
    if (document.activeElement !== fields.x) {
      fields.x.value = Math.round(x); fields.y.value = Math.round(y); fields.z.value = Math.round(z);
    }
    info.textContent = `${Math.round(app.volume.volume).toLocaleString()} Å³ ≈ ${app.volume.residueEstimate} residues`;
  };

  app.on('design', update);
  app.on('transform', update);
  app.on('gizmo-move', update);
  update();
  return node;
}

/* -------------------------------------------------------------------- run */

/**
 * Number inputs bound to app.design.
 *
 * `sync` exists because these settings change from outside the panel too --
 * "Use as length" writes two of them, and so does the console -- and a field
 * showing a stale value is worse than no field at all. The one being typed into
 * is left alone.
 */
function boundNumbers(app) {
  const fields = {};
  const number = (key, attrs) => (fields[key] = el('input.num', {
    type: 'number', value: app.design[key], ...attrs,
    onchange: (event) => app.updateDesign({ [key]: +event.target.value }),
    onkeydown: (event) => event.stopPropagation(),
  }));
  const sync = () => {
    for (const [key, field] of Object.entries(fields)) {
      if (document.activeElement !== field) field.value = app.design[key];
    }
  };
  return { number, sync };
}

function runSection(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  const preview = el('pre.spec', { hidden: true });
  const modelSelect = el('select.rep-select', {
    onchange: (event) => app.updateDesign({ model: event.target.value }),
  }, el('option', { value: 'mock' }, 'mock'));

  const { number, sync } = boundNumbers(app);

  // Which model draws the backbone, and which of its protocols this is. Both
  // filled in from the server's own tables, so an engine or a protocol added
  // there appears here without this file changing.
  const engineSelect = el('select.rep-select.wide', {
    onchange: (event) => app.setDesignEngine(event.target.value),
  }, el('option', { value: 'rfdiffusion' }, 'RFdiffusion'));
  const engineRow = el('div.row.tight', { hidden: true },
    el('span.muted', { title: 'Which model draws the backbone' }, 'with'), engineSelect);
  const engineHelp = el('div.hint');
  const modeSelect = el('select.rep-select.wide', {
    onchange: (event) => app.setDesignMode(event.target.value),
  }, el('option', { value: 'binder' }, 'Binder'));
  const modeHelp = el('div.hint');

  // Which molecule an all-atom design is built around. Only RFdiffusionAA has
  // this row, and it is not a convenience: upstream match a ligand by residue
  // NAME across the whole file and take every copy of that name as one
  // molecule, so a structure with four haems in it has to be narrowed to one
  // before anything is sent. The picker is how that choice gets made, and the
  // hint under it is where the consequence is stated.
  const ligandSelect = el('select.rep-select.wide', {
    title: 'The ligand, cofactor or ion to design around',
    onchange: (event) => app.updateDesign({ ligand: event.target.value }),
  });
  const ligandRow = el('div.row.tight', { hidden: true },
    el('span.muted', { title: 'The molecule this design is built around' }, 'around'),
    ligandSelect);
  const ligandHint = el('div.hint', { hidden: true });

  // RFdiffusion3's version of that row is a box, because the answer is a list:
  // a substrate and a cofactor, or one copy named by chain and number, or every
  // copy of a name. Which of those are there is in the hint underneath.
  const ligandBox = el('input.wide.mono', {
    type: 'text', placeholder: 'HEM   or   NAI,ACT   or   B301   or   ZN*',
    title: 'The molecules this design is about: residue names, or chain and number for '
      + 'one copy, or a name with * for every copy',
    onchange: (event) => app.updateDesign({ ligand: event.target.value.trim() }),
    onkeydown: (event) => event.stopPropagation(),
  });
  const ligandBoxRow = el('div.row.tight', { hidden: true },
    el('span.muted', { title: 'The molecules this design is about' }, 'ligand'), ligandBox);

  // Filling an atom condition from the picture. Eight of RFdiffusion3's
  // settings take atoms by name, and nobody knows that a ligand's carbonyl is
  // O31 -- but everybody can see it, and cmd-click selects exactly that atom.
  const selectionTarget = el('select.rep-select.wide', {
    title: 'Which setting the selected atoms go into',
  });
  const selectionButton = el('button.btn.small', {
    title: 'Add the selected atoms or residues to that setting. Click a residue, or '
      + 'cmd-click single atoms. What was added is under Advanced, and can be edited there.',
    onclick: () => {
      error.textContent = '';
      try {
        const count = app.addSelectionTo(selectionTarget.value);
        selectionHint.textContent = `added ${count} to ${selectionTarget.selectedOptions[0].textContent}`;
      } catch (e) { error.textContent = e.message; }
    },
  }, 'Add selection');
  const selectionRow = el('div.row.tight', { hidden: true },
    el('span.muted', { title: 'Put the selected atoms into a condition' }, 'atoms'),
    selectionTarget, selectionButton);
  const selectionHint = el('div.hint', { hidden: true });

  // The generated contig is right for almost every run and cannot express a
  // motif, an inpainted span or a chain break. Shown so it can be read, editable
  // so it can be overridden, and resettable so an edit is never a one-way door.
  const contigs = el('input.wide.mono', {
    type: 'text', placeholder: 'auto',
    onchange: (event) => app.updateDesign({ contigs: event.target.value }),
    onkeydown: (event) => event.stopPropagation(),
  });
  const contigHint = el('div.hint');
  // The two settings that belong in plain sight rather than under Advanced,
  // marked `common` in the catalogue so the choice is made once, next to the
  // settings themselves, rather than by a list of names here.
  const commonRow = el('div.row.tight');
  const controls = [];

  // What is missing before this could run at all, on a deployment with a
  // shared machine. Empty and hidden on a copy you are running yourself.
  const blocked = el('div.hint.blocked', { hidden: true });
  const runButton = el('button.btn.small.go', {
    title: 'Queue the job',
    onclick: async () => {
      error.textContent = '';
      error.classList.remove('shout');
      // Same reasoning as Start: say something on the press, not when the
      // answer comes back. A design spec is built here before anything is
      // sent, and when that throws -- no site picked, say -- the whole
      // interaction was a button that did not visibly do anything.
      const was = runButton.textContent;
      runButton.disabled = true;
      runButton.textContent = 'Sending…';
      try {
        await app.submitDesign();
        runButton.textContent = 'Sent';
        setTimeout(() => { runButton.textContent = was; }, 1200);
      } catch (e) {
        error.textContent = e.message;
        // The Jobs list is at the bottom of the panel and is where somebody
        // looks after pressing Run. If the reason nothing arrived is up here,
        // it has to come and find them.
        error.classList.add('shout');
        error.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        runButton.textContent = was;
      } finally {
        update();
      }
    },
  }, 'Run design');

  const contigRow = el('div.row.tight', null,
    el('span.muted', {
      title: 'The contig string sent to the model. Leave it empty to use the one '
        + 'built from the picked residues.',
    }, 'contigs'), contigs);
  const contigButtons = el('div.row.tight', null,
    el('button.btn.small', {
      title: 'Put the generated contig back',
      onclick: () => { app.updateDesign({ contigs: '' }); },
    }, 'Auto'),
    el('button.btn.small', {
      title: 'Copy the generated contig into the box so it can be edited',
      onclick: () => {
        try { app.updateDesign({ contigs: app.buildSpec().binder.autoContigs }); }
        catch (e) { error.textContent = e.message; }
      },
    }, 'Edit auto'));

  const node = section('Run',
    engineRow,
    engineHelp,
    el('div.row.tight', null, el('span.muted', null, 'make'), modeSelect),
    modeHelp,
    ligandRow,
    ligandBoxRow,
    ligandHint,
    selectionRow,
    selectionHint,
    el('div.row.tight', null,
      el('span.muted', { title: 'How much target to send around the picked site' }, 'Crop Å'),
      number('cropRadius', { min: 4, max: 30, step: 1 }),
      el('span.muted', { title: 'Length range of the chain to generate' }, 'len'),
      number('lengthMin', { min: 10, max: 400, step: 5 }),
      number('lengthMax', { min: 10, max: 400, step: 5 })
    ),
    el('div.row.tight', null,
      el('span.muted', null, 'designs'), number('numDesigns', { min: 1, max: 64, step: 1 }),
      el('span.muted', null, 'seed'), number('seed', { min: 0, step: 1 }),
      el('span.muted', null, 'on'), modelSelect
    ),
    commonRow,
    contigRow,
    contigButtons,
    contigHint,
    el('div.row.tight', null,
      el('button.btn.small', {
        title: 'Show exactly what would be sent',
        onclick: async () => {
          error.textContent = '';
          try {
            preview.hidden = !preview.hidden;
            if (preview.hidden) return;
            preview.textContent = JSON.stringify(summariseSpec(app.buildSpec()), null, 1);
            if (!['rfdiffusion3', 'prodit'].includes(app.design.engine)) return;
            // These engines' jobs are worked out on the server -- RFdiffusion3's
            // from the file, ProDiT's as a config file written from upstream's
            // own -- so what is above is the question and not yet the answer.
            // Ask for the document the model would read, and for whatever is
            // wrong with it.
            const checked = await app.checkDesign();
            if (checked && !preview.hidden) {
              preview.textContent = `${JSON.stringify(checked, null, 1)}\n\n${preview.textContent}`;
            }
          } catch (e) { preview.hidden = true; error.textContent = e.message; }
        },
      }, 'Preview spec'),
      runButton
    ),
    error, status, blocked, preview
  );

  const mode = () => (app.designModes.find((m) => m.id === app.design.mode) || null);

  const update = () => {
    const view = app.designTarget();
    const current = mode();
    const needs = current ? current.target : 'required';
    const engine = app.enginesById(app.design.engine);
    if (engineSelect.value !== app.design.engine) engineSelect.value = app.design.engine;
    // Whether the machine that is actually running can do this engine at all.
    // Proteina-Complexa needs an Ampere card and the cheapest machine on offer
    // is Turing, so on the wrong one this is not a slow job, it is a job that
    // cannot start -- and it is far cheaper to say so here than four minutes
    // into a boot and a container start.
    const cannot = ((app.machine || {}).gpu_cannot_run || {})[app.design.engine] || '';
    engineHelp.textContent = cannot || engine.help || '';
    engineHelp.classList.toggle('blocked', !!cannot);
    if (modeSelect.value !== app.design.mode) modeSelect.value = app.design.mode;
    modeHelp.textContent = current ? current.help : '';

    // The ligand picker, and the sentence under it. Drawn from the structure
    // rather than from the catalogue: which ligands exist is a property of
    // what is loaded, and it changes when the scene does.
    const allAtom = app.design.engine === 'rfdiffusion_aa';
    const three = app.design.engine === 'rfdiffusion3';
    const wantsLigand = three && current && current.ligand && current.ligand !== 'none';
    ligandRow.hidden = !allAtom;
    ligandBoxRow.hidden = !wantsLigand;
    ligandHint.hidden = !allAtom && !wantsLigand;
    if (wantsLigand) {
      if (document.activeElement !== ligandBox) ligandBox.value = app.design.ligand;
      const found = app.designLigands();
      const names = [...new Set(found.map((row) => row.name))].sort();
      const here = names.map((name) => {
        const copies = found.filter((row) => row.name === name);
        return `${name} (${copies.map((row) => `${row.chain}${row.seq}`).slice(0, 6).join(', ')}`
          + `${copies.length > 6 ? ', …' : ''})`;
      }).join(' · ');
      ligandHint.textContent = !found.length
        ? (current.ligand === 'required'
          ? 'This structure has no ligand or ion in it, and this protocol designs around one.'
          : '')
        : `In this structure: ${here}. A name with several copies means the one nearest `
          + 'your pick; add * for all of them.';
    }
    // The selections this protocol can take, offered as places to put what is
    // selected. Drawn from the catalogue, so a condition added there appears.
    const takes = three
      ? (app.engineCatalogue().options || []).filter((o) => o.type === 'selection'
        && (!current || (current.groups || []).includes(o.group)))
      : [];
    selectionRow.hidden = !takes.length || needs === 'none';
    selectionHint.hidden = selectionRow.hidden;
    const wanted = takes.map((o) => o.key).join(' ');
    if (selectionTarget.dataset.keys !== `${app.design.mode} ${wanted}`) {
      selectionTarget.dataset.keys = `${app.design.mode} ${wanted}`;
      clear(selectionTarget);
      const first = { ligand: 'buried', enzyme: 'fixedAtoms', motif: 'fixedAtoms',
                      nucleic: 'hbondAcceptor' }[app.design.mode] || 'hotspotAtoms';
      for (const option of takes) {
        selectionTarget.append(el('option', {
          value: option.key, title: option.help, selected: option.key === first,
        }, option.label));
      }
      selectionHint.textContent = '';
    }
    if (allAtom) {
      const found = app.designLigands();
      const chosen = app.design.ligand;
      clear(ligandSelect);
      ligandSelect.append(el('option', { value: '' },
        found.length === 1 ? `${found[0].name} — the only one` : 'work it out'));
      // By name, not by instance: the name is what the model matches on, and
      // offering four rows that all send `HEM` would imply a choice the model
      // cannot act on. Which copy is decided by the residues you pick, and the
      // hint says so.
      const names = [...new Set(found.map((row) => row.name))].sort();
      for (const name of names) {
        const copies = found.filter((row) => row.name === name);
        const where = copies.map((row) => `${row.chain}${row.seq}`).join(', ');
        ligandSelect.append(el('option', { value: name },
          `${name} — ${copies.length > 1 ? `${copies.length} copies: ${where}`
            : `${copies[0].atoms} atom${copies[0].atoms === 1 ? '' : 's'} at ${where}`}`));
      }
      if (chosen && !names.includes(chosen)) {
        ligandSelect.append(el('option', { value: chosen }, `${chosen} — not in this structure`));
      }
      ligandSelect.value = chosen;
      if (!view) {
        ligandHint.textContent = 'Open the structure the ligand or ion is in.';
      } else if (!found.length) {
        ligandHint.textContent = 'This structure has no ligand or ion in it, and every '
          + 'protocol here designs around one. A crop made with ligands excluded has '
          + 'already dropped it.';
      } else {
        const picked = names.length === 1 ? names[0] : chosen;
        const copies = picked ? found.filter((row) => row.name === picked) : [];
        ligandHint.textContent = copies.length > 1
          ? `${copies.length} copies of ${picked}: only the one nearest the residues you `
            + 'pick is sent, because upstream take every copy of a name as a single '
            + 'molecule.'
          : 'The sequence this engine returns is a placeholder — run the sequence stage '
            + 'over the backbone before calling it a protein.';
      }
    }

    // There are no contigs in ESM3, which is prompted with tracks, or in
    // Proteina, which takes a length: an empty box labelled `contigs` would be
    // a control that does nothing. Both RFdiffusions have one, and they
    // separate a block's fragments with different characters -- which is what
    // the hint below says, because getting it wrong is silent.
    const hasContigs = app.design.engine === 'rfdiffusion' || allAtom
      || (three && current && ['binder', 'motif', 'nucleic', 'fixed'].includes(current.contigs));
    contigRow.hidden = !hasContigs;
    contigButtons.hidden = !hasContigs;
    contigHint.hidden = !hasContigs;

    status.textContent = needs === 'none'
      ? 'Designed from nothing: no structure is sent, and the length below is the whole of it.'
      : view && app.hotspotCount
        ? `${current && current.subject ? 'Redesigning' : 'Target'} ${view.label}, `
          + `${app.hotspotCount} picked residues`
          + `${current && current.subject ? '' : `, crop ${app.design.cropRadius} Å`}.`
        : needs === 'optional'
          ? (three ? 'On its own: pick residues of a structure to design against them instead.'
            : 'Pick a structure, or prompt with a sequence below.')
          : three && current && current.site !== 'required'
            ? (view ? `From ${view.label}, with nothing picked.` : 'Open the structure to work from.')
            : 'Pick a design site to enable the run.';
    if (three && app.volume && current && ['binder', 'nucleic', 'macrocycle'].includes(current.id)
        && !app.design.rfd3.oriToken) {
      status.textContent += ' The design goes where the shape is drawn.';
    }
    if (three && current && current.per_subunit) {
      const order = String(app.design.rfd3.symmetry || '');
      const found = /^([CD])(\d+)$/i.exec(order);
      const copies = found ? Number(found[2]) * (found[1].toUpperCase() === 'D' ? 2 : 1) : 0;
      status.textContent += copies
        ? ` Length is one subunit: ${copies} × ${app.design.lengthMax} = `
          + `${copies * app.design.lengthMax} residues.`
        : ' Length is one subunit.';
    }

    // What will actually be sent, which for an empty box is the generated one.
    // Showing it is the difference between a contig you can reason about and a
    // string that appears in an error message a minute into a run.
    if (hasContigs) {
      if (document.activeElement !== contigs) contigs.value = app.design.contigs;
      let shown = app.design.contigs.trim();
      if (!shown) {
        try { shown = app.buildSpec().binder.contigs; } catch { shown = ''; }
      }
      contigHint.textContent = shown
        ? `${app.design.contigs.trim() ? 'Typed' : 'Generated'}: ${shown}`
          + (allAtom ? '  (commas, not slashes: this fork splits on commas)' : '')
          + (three ? '  (commas; a chain break is /0 on its own)' : '')
        : 'Pick some residues and the contig appears here.';
    }

    if (modelSelect.value !== app.design.model) modelSelect.value = app.design.model;

    // The machine and its weights, when there is a shared one. A Run button
    // that queues a job nothing can pick up for four minutes is worse than one
    // that says what is missing.
    const why = blockedBecause(app, 'binder');
    blocked.hidden = !why;
    blocked.textContent = why;
    runButton.disabled = Boolean(why);
    runButton.title = why || 'Queue the job';

    for (const control of controls) {
      control.sync();
      // A setting that names its protocols is only in plain sight on those. With
      // eleven of them, a noise level on a symmetric ring is a question nobody
      // asked -- and an answer to it is refused.
      const only = control.option.modes;
      const hidden = !!(three && current && ((only && !only.includes(current.id))
        || (control.option.group && !(current.groups || []).includes(control.option.group))));
      control.node.hidden = hidden;
      if (control.label) control.label.hidden = hidden;
    }
    sync();
  };

  app.on('machine', update);

  // The common settings are drawn from the same table as everything under
  // Advanced, so there is one definition of what `steps` means and one place its
  // range is written down.
  // A different machine can mean a different answer to "can this engine run
  // here", so the engine help is the machine's business as well as the
  // design's.
  app.on('machine', () => update());

  app.on('catalogue', (catalogue) => {
    // Offered only when the server reports more than one. A menu with a single
    // item is a claim that there is a choice to make.
    const engines = app.designEngines || [];
    engineRow.hidden = engines.length < 2;
    if (engines.length > 1) {
      clear(engineSelect);
      for (const entry of engines) {
        engineSelect.appendChild(el('option', {
          value: entry.id, title: entry.help, selected: entry.id === app.design.engine,
        }, entry.label));
      }
    }
    clear(modeSelect);
    for (const entry of catalogue.modes || []) {
      modeSelect.appendChild(el('option', {
        value: entry.id, title: entry.help, selected: entry.id === app.design.mode,
      }, entry.label));
    }
    clear(commonRow);
    controls.length = 0;
    for (const option of (catalogue.options || []).filter((o) => o.common)) {
      const control = optionControl(app, option);
      controls.push(control);
      control.label = el('span.muted', { title: option.help }, option.label);
      commonRow.append(control.label, control.node);
    }
    update();
  });

  // Runner names come from the server so nothing is hardcoded here. A server
  // that does not report any is one started before the design API existed --
  // the web files reload on every request but the Python process does not, so
  // this is easy to hit after an update.
  // Rebuilt rather than filled once: connecting to a new endpoint adds a runner
  // that was not there at load, and a menu that cannot offer it makes the
  // connection look like it did not work.
  const offerRunners = (runners) => {
    if (!Array.isArray(runners) || !runners.length) return;
    app.runners = runners;
    clear(modelSelect);
    for (const runner of runners) {
      modelSelect.appendChild(el('option', { value: runner, selected: runner === app.design.model }, runner));
    }
    if (!runners.includes(app.design.model)) app.updateDesign({ model: runners[0] });
  };
  app.on('runners', offerRunners);

  api.get('health').then((r) => r.json()).then((health) => {
    // The web files are re-read on every request, so a reload picks up changes
    // here at once. The Python process is imported once and never reloads, so a
    // change on that side leaves the old behaviour running behind the new
    // panel — which reads as the fix not working rather than as a stale server.
    if (health.stale) {
      error.textContent = 'This server is running code older than the files on disk. '
        + 'Restart it to pick the changes up: python3 -m proteincad';
    } else if (!Array.isArray(health.runners) || !health.runners.length) {
      error.textContent = 'This server has no design runners. If it was started before '
        + 'the Design tab existed, restart it: python3 -m proteincad';
      return;
    }
    // What each can do. Before the list is offered, so the first redraw it causes
    // already knows; an older server sends none and the panel falls back to names.
    app.runnerAbilities = health.runner_abilities || null;
    offerRunners(health.runners);
  }).catch(() => {
    error.textContent = api.hosted()
      ? 'The proteinCAD API is not answering. If this has just started, try again in a minute.'
      : 'No server answering on api/health — designs need the Python server running.';
  });

  app.on('design', update);
  app.on('structures', update);
  update();
  return node;
}

/* --------------------------------------------------- everything RFdiffusion */

/**
 * One control for one catalogue entry.
 *
 * Empty means *unset*, and unset is not the same as zero or as false: it means
 * "leave RFdiffusion's own default alone". That distinction is the whole reason
 * a panel generated from a table can be honest about a config file it does not
 * own, so booleans get three states rather than a checkbox's two — a tickbox
 * could not tell "I want recentring off" from "I never touched it", and those
 * send different commands.
 */
function optionControl(app, option) {
  const held = () => app.optionBag()[option.key];
  const set = (value) => app.updateOptions({ [option.key]: value });
  let node;

  if (option.type === 'bool') {
    node = el('select.rep-select.tri', {
      onchange: (event) => set(event.target.value === '' ? undefined : event.target.value === 'on'),
    },
    el('option', { value: '', title: "RFdiffusion's own default" }, '—'),
    el('option', { value: 'on' }, 'on'),
    el('option', { value: 'off' }, 'off'));
  } else if (option.type === 'choice') {
    node = el('select.rep-select', {
      onchange: (event) => set(event.target.value || undefined),
    }, el('option', { value: '' }, '—'),
    ...(option.choices || []).map((choice) => el('option', { value: choice }, choice)));
  } else if (option.multiline) {
    node = el('textarea.wide.mono', {
      rows: 3, placeholder: option.placeholder || 'one per line',
      onchange: (event) => set(splitLines(event.target.value)),
      onkeydown: (event) => event.stopPropagation(),
    });
  } else if (option.type === 'int' || option.type === 'float') {
    node = el('input.num', {
      type: 'number', placeholder: '—',
      min: option.min, max: option.max, step: option.step || (option.type === 'int' ? 1 : 0.1),
      onchange: (event) => set(event.target.value === '' ? undefined : +event.target.value),
      onkeydown: (event) => event.stopPropagation(),
    });
  } else {
    node = el('input.wide.mono', {
      type: 'text', placeholder: option.placeholder || '—',
      onchange: (event) => set(event.target.value.trim() || undefined),
      onkeydown: (event) => event.stopPropagation(),
    });
  }

  const sync = () => {
    if (document.activeElement === node) return;   // never fight the typist
    const value = held();
    if (option.type === 'bool') node.value = value === undefined ? '' : (value ? 'on' : 'off');
    else if (Array.isArray(value)) node.value = value.join('\n');
    else node.value = value === undefined || value === null ? '' : String(value);
  };
  sync();
  return { node, sync, option };
}

function splitLines(text) {
  const lines = String(text).split('\n').map((line) => line.trim()).filter(Boolean);
  return lines.length ? lines : undefined;
}

/**
 * Every RFdiffusion setting there is, drawn from the table the server serves.
 *
 * Generated rather than written out: there are forty-odd of them across six
 * groups, and a control written by hand for each is forty chances for the panel
 * and the command line to disagree about a name. What is shown is filtered by
 * protocol — symmetry settings mean nothing to a binder run — with a way to see
 * the rest, because "not relevant here" is a judgement and it should be
 * possible to overrule it.
 */
function advancedSection(app) {
  const body = el('div');
  const status = el('div.hint');
  let showAll = false;
  let controls = [];

  const extra = el('textarea.wide.mono', {
    rows: 2, placeholder: 'inference.cautious=False',
    onchange: (event) => app.updateOptions({ extra: splitLines(event.target.value) }),
    onkeydown: (event) => event.stopPropagation(),
  });

  const extraRow = el('div.row.tight', null, el('span.muted', {
    title: 'Passed to run_inference.py exactly as typed, one per line. This is the '
      + 'escape hatch for anything above that this build has not heard of.',
  }, 'overrides'));
  const allButton = el('button.btn.small', {
    title: 'Show settings the current protocol does not normally use',
    onclick: () => { showAll = !showAll; redraw(); },
  }, 'Show all');

  const node = section('Advanced',
    el('div.row.tight', null,
      allButton,
      el('button.btn.small', {
        title: 'Clear every setting back to RFdiffusion’s own defaults',
        onclick: () => {
          const bag = app.optionBag();
          const options = app.engineCatalogue().options || [];
          for (const key of Object.keys(bag)) {
            if (!options.some((o) => o.key === key && o.common)) delete bag[key];
          }
          app.emit('design');
        },
      }, 'Reset')
    ),
    body,
    extraRow,
    extra,
    status
  );

  const redraw = () => {
    const catalogue = app.engineCatalogue();
    clear(body);
    controls = [];
    if (!catalogue || !Array.isArray(catalogue.options)) {
      status.textContent = 'This server does not serve the settings catalogue. Restart it '
        + 'to get the full set of model options: python3 -m proteincad';
      return;
    }
    status.textContent = '';
    allButton.classList.toggle('on', showAll);
    // RFdiffusion3's job is a document checked field by field, and ProDiT's is
    // a config file whose keys are fixed, so for both there is nothing for a
    // free-form override to be.
    extraRow.hidden = ['rfdiffusion3', 'prodit'].includes(app.design.engine);
    extra.hidden = extraRow.hidden;

    const mode = (catalogue.modes || []).find((m) => m.id === app.design.mode);
    const groups = new Set((mode && mode.groups) || []);
    for (const group of catalogue.groups || []) {
      if (!showAll && groups.size && !groups.has(group.id)) continue;
      const rows = [];
      for (const option of catalogue.options || []) {
        if (option.group !== group.id || option.common) continue;
        // `modes` on an option is the narrower claim: symmetry settings exist
        // only for symmetric runs even inside the symmetry group.
        if (!showAll && option.modes && !option.modes.includes(app.design.mode)) continue;
        const control = optionControl(app, option);
        controls.push(control);
        rows.push(option.multiline
          ? el('div', null, el('div.row.tight', null,
            el('span.muted', { title: option.help }, option.label)), control.node)
          : el('div.row.tight', null,
            el('span.muted.opt', { title: option.help }, option.label), control.node));
      }
      if (!rows.length) continue;
      body.append(el('div.opt-group', null,
        el('div.muted.opt-head', { title: group.help }, group.label), ...rows));
    }

    if (catalogue.potentials && catalogue.potentials.length) {
      body.append(el('div.row.tight', null,
        el('span.muted', null, 'add'),
        el('select.rep-select.wide', {
          title: 'Append one of the potentials RFdiffusion implements',
          onchange: (event) => {
            if (!event.target.value) return;
            const now = app.optionBag().guidingPotentials || [];
            app.updateOptions({ guidingPotentials: [...now, event.target.value] });
            event.target.value = '';
          },
        }, el('option', { value: '' }, 'guiding potential…'),
        ...catalogue.potentials.map((p) => el('option', { value: p }, p)))));
    }
    sync();
  };

  const sync = () => {
    for (const control of controls) control.sync();
    if (document.activeElement !== extra) {
      extra.value = (app.optionBag().extra || []).join('\n');
    }
  };

  app.on('catalogue', redraw);
  app.on('design', () => {
    // The protocol decides which controls exist, and the engine decides which
    // protocols there are, so either changing is a redraw rather than a refresh
    // of values.
    const now = `${app.design.engine}/${app.design.mode}`;
    if (redraw.at !== now) { redraw.at = now; redraw(); }
    else sync();
  });
  redraw.at = `${app.design.engine}/${app.design.mode}`;
  redraw();
  return node;
}

/* ------------------------------------------------------------ the gpu box */

// How long to wait before asking again. A machine part-way through starting or
// stopping is worth watching closely; one that is settled is not, and every
// poll is an AWS call.
const GPU_POLL = { pending: 3000, stopping: 5000, running: 15000, stopped: 20000 };

/**
 * The GPU this server starts and stops for itself.
 *
 * A card bills by the second whether or not it is computing, so it is kept off
 * and the first job that needs one turns it on. That would be invisible except
 * for the two minutes it takes — which is exactly why this is here. Something
 * has to say whether the thing you are about to pay for is running, how long
 * until it stops on its own, and how to stop it sooner.
 *
 * Hidden entirely when the deployment has no instance of its own: Colab and a
 * local GPU have nothing to show here, and an empty section reads as a broken
 * one.
 */
function gpuSection(app) {
  const state = el('span.gpu-state', null, '—');
  const detail = el('div.hint');
  const error = el('div.sel-error');

  let latest = { configured: false };
  let timer = 0;
  let adopted = false;

  const act = (what, button) => async () => {
    error.textContent = '';
    button.disabled = true;
    try {
      draw(await app.gpuAction(what));
    } catch (e) {
      error.textContent = e.message;
    } finally {
      button.disabled = false;
      schedule(2000);
    }
  };

  const startButton = el('button.btn.small', {
    title: 'Bring the GPU up now, so it is ready by the time a design is. It stops itself '
      + 'again if nothing uses it.',
  }, 'Start');
  const stopButton = el('button.btn.small', {
    title: 'Stop paying for it now rather than waiting out the idle timer',
  }, 'Stop now');
  startButton.onclick = act('start', startButton);
  stopButton.onclick = act('stop', stopButton);

  const node = section('GPU',
    el('div.row.tight', null, state, startButton, stopButton),
    detail, error);
  node.hidden = true;

  const minutes = (seconds) => (seconds >= 90
    ? `${Math.round(seconds / 60)} min`
    : `${Math.max(0, Math.round(seconds))} s`);

  const describe = (gpu) => {
    // Before the state itself moves: EC2 reports `stopped` for a second or two
    // after being asked to start, and a label reading "starting" over a hint
    // reading "Off" looks like something went wrong.
    if (gpu.waking && gpu.state !== 'running') return 'Starting it now — a minute or two.';
    if (gpu.state === 'running' && gpu.jobs) {
      return `${gpu.jobs} job${gpu.jobs === 1 ? '' : 's'} on it. It will not stop while they run.`;
    }
    if (gpu.state === 'running' && gpu.stops_in !== undefined) {
      return `Costing money. Stops itself in ${minutes(gpu.stops_in)} unless something uses it.`;
    }
    if (gpu.state === 'running') return 'Costing money. No idle timer set on this server.';
    if (gpu.state === 'stopped') {
      return gpu.controls === false
        ? 'Off. Sending a design starts it, which takes a minute or two; it stops itself again '
          + `after ${gpu.idle_minutes || 20} idle minutes.`
        : 'Off — it costs only its disk like this. Run starts it, which takes a minute or '
          + 'two the first time each session.';
    }
    if (gpu.state === 'pending') return 'Booting. Jobs sent now will wait for it.';
    if (gpu.state === 'stopping') return 'Shutting down. Starting again means another boot.';
    return '';
  };

  const draw = (gpu) => {
    latest = gpu;
    node.hidden = !gpu.configured;
    if (!gpu.configured) return;

    // The one sensible default: a server with a GPU of its own should use it,
    // rather than quietly running mock designs. Done once, and only while the
    // menu is still on the value it loaded with, so it never overrides a
    // choice that was actually made.
    if (!adopted) {
      adopted = true;
      if (app.design.model === 'mock') app.updateDesign({ model: 'ec2' });
    }

    state.textContent = gpu.waking && gpu.state === 'stopped' ? 'starting' : (gpu.state || '—');
    state.dataset.state = gpu.state || 'unknown';
    // A shared deployment answers `controls: false`, and there are no routes
    // behind these buttons at all. They are not merely hidden for tidiness: a
    // Stop button on a box other people are using is a way to end somebody
    // else's run, so the hosted API does not offer one to hide.
    const mine = gpu.controls !== false;
    startButton.hidden = !mine || gpu.state === 'running' || gpu.state === 'pending';
    stopButton.hidden = !mine || gpu.state !== 'running';
    stopButton.disabled = !!gpu.jobs;
    detail.textContent = describe(gpu);
    detail.title = [gpu.instance, gpu.type, gpu.region].filter(Boolean).join(' · ');
    // A `terminate` shutdown behaviour and an unreachable instance are both
    // things you want to know before the first design, not after.
    error.textContent = gpu.warning || gpu.error || '';
  };

  const schedule = (delay) => {
    clearTimeout(timer);
    timer = setTimeout(poll, delay);
  };

  let missed = 0;

  const poll = async () => {
    const gpu = await app.gpuStatus();
    if (gpu.unreachable) {
      // Do not draw: the last thing the GPU said is still the best thing we
      // know, and painting `{configured: false}` over it would hide the panel
      // -- including the countdown on an instance that is still billing.
      if (latest.configured) {
        error.textContent = `Cannot reach the server (${gpu.unreachable}); still trying.`;
      }
      missed = Math.min(missed + 1, 5);
      schedule(Math.min(2000 * (2 ** (missed - 1)), 30000));
      return;
    }
    missed = 0;
    if (latest.configured) error.textContent = '';
    draw(gpu);
    if (!gpu.configured) return;  // nothing here changes; stop asking
    schedule(gpu.waking ? GPU_POLL.pending : (GPU_POLL[gpu.state] || 15000));
  };

  // A job that wakes the box is the most interesting thing that happens here,
  // so follow it rather than waiting out the poll.
  app.on('design', () => {
    if (latest.configured && latest.state !== 'running') schedule(1500);
  });

  poll();
  return node;
}

/* --------------------------------------------------- the shared machine */

// How often to look, by what is happening. A machine that is coming up or a
// model that is arriving changes every few seconds and is being watched; one
// that is sitting there ready does not, and is not.
const MACHINE_POLL = {
  launching: 3000, booting: 3000, downloading: 2000, ready: 20000, gone: 30000,
};
// And no slower than this while a job is running or waiting: how far a model
// download has got is read off the machine, and so is whether it is still there.
const MACHINE_POLL_WORKING = 5000;

const BYTES = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.round(n / 1e6)} MB`);

/**
 * The GPU machine, on a deployment where one is shared.
 *
 * Deliberately not the same section as `gpuSection` above, which is for an
 * instance your own copy of proteinCAD starts and stops. This one is about a
 * machine that does not exist most of the time, belongs to everybody, and that
 * nobody may kill -- it can be asked to retire, and it goes when the work is
 * done -- and about the weights it has to fetch before it can do anything,
 * which is a wait worth showing rather than hiding.
 *
 * Only one of the two ever appears: this asks /machine, that asks /gpu, and a
 * deployment answers one of them.
 */
function machineSection(app) {
  const state = el('span.gpu-state', null, '—');
  const detail = el('div.hint');
  const warn = el('div.hint.blocked', { hidden: true });
  const error = el('div.sel-error');
  const models = el('div.models');
  const modelsHead = el('div.models-head');
  const footer = el('div.hint.muted');
  const bar = el('div.bar-fill');
  const sinceLabel = el('div.hint.muted.bar-timer');
  const progress = el('div.bar-wrap', { hidden: true },
    el('div.bar', null, bar), sinceLabel);

  let timer = 0;
  // How many presses are waiting on an answer. A poll that started before a
  // press describes the world before it, so it must not be allowed to paint.
  let busy = 0;
  // Why the last look failed, '' when it did not. Kept rather than thrown
  // away: a panel that cannot see the machine has to say so, not go blank.
  let trouble = '';
  let signedOut = false;
  let retries = 0;
  // The GPU is not this account's. Every control that would start, feed or stop
  // the machine is held, as it is when the machine cannot be seen -- but this
  // one never clears, and says so in its own words rather than "cannot reach".
  const shut = () => Boolean(app.quota && app.quota.closed);
  const held = () => Boolean(trouble) || shut();

  // Models somebody pressed Download for before there was a machine to put
  // them on, and what we told them we were doing about it.
  //
  // The machine does not exist most of the time -- that is the whole design --
  // so "no machine yet" is the state the panel is usually in when somebody
  // first wants a model. Refusing the press in that state left a button that
  // looked live, did nothing, and explained itself only in a tooltip. The
  // press is an instruction; the machine arriving is merely when it can be
  // carried out.
  const queued = new Set();
  const sending = new Set();
  const pending = new Map();

  const startButton = el('button.btn.small.go', {
    title: 'Create the GPU machine. About five minutes, and it turns itself '
      + 'off again when nothing has needed it.',
    onclick: () => start(),
  }, 'Start GPU machine');

  // Which card to start. Only ever shown when there is no machine: the
  // machine is shared, so this is a choice about the one being created, never
  // a control that could change somebody else's running job underneath them.
  //
  // The options come from the server rather than from a list here, because
  // the IAM policy is built from the same catalogue -- a menu written in
  // JavaScript would be a choice AWS then refuses at RunInstances.
  const gpuPicker = el('select.gpu-pick', {
    title: 'Which GPU to start. Every design that runs on this machine runs '
      + 'on this card.',
  });
  // Its own labelled row rather than a third control crowded in beside Start
  // and the status word. The column is narrow enough that the three of them
  // wrap, and a wrapped row reads as a mistake; this is the same shape the
  // engine picker above already uses.
  const gpuRow = el('div.row.tight', { hidden: true },
    el('span.muted', { title: 'Which GPU this machine will be' }, 'card'),
    gpuPicker);
  let gpuChoice = '';
  gpuPicker.addEventListener('change', () => {
    gpuChoice = gpuPicker.value;
    // On the press, not on the next poll. A tooltip still describing the card
    // you just moved away from is worse than none.
    describeChoice(app.machine);
  });

  /** What the card currently selected is, and what it cannot do. */
  const describeChoice = (machine) => {
    const chosen = ((machine && machine.gpus) || []).find((gpu) => gpu.id === gpuPicker.value);
    if (!chosen) return;
    const blocked = Object.keys(chosen.cannot_run || {});
    gpuPicker.title = (chosen.help || '')
      + (blocked.length ? ` Cannot run: ${blocked.join(', ')}.` : '');
  };

  const drawGpuChoice = (machine) => {
    const list = (machine && machine.gpus) || [];
    // Nothing to choose between is not a choice: one offered type should look
    // like the panel did before this existed.
    const choosing = list.length > 1
      && (machine.state === 'gone' || machine.state === 'failed');
    gpuRow.hidden = !choosing;
    if (!choosing) return;

    const wanted = gpuChoice || machine.default_gpu || list[0].id;
    const already = [...gpuPicker.options].map((o) => o.value).join(',');
    if (already !== list.map((g) => g.id).join(',')) {
      clear(gpuPicker);
      for (const gpu of list) {
        // The card without its vendor: "T4" rather than "NVIDIA T4". The
        // panel is a narrow column and the three facts that have to fit are
        // the instance type, the card and the price; the full description is
        // the title below.
        const card = gpu.gpu.replace(/^NVIDIA\s+/, '');
        gpuPicker.appendChild(el('option', { value: gpu.id },
          `${gpu.label} · ${card} · $${gpu.usd_per_hour.toFixed(2)}/h`));
      }
    }
    gpuPicker.value = list.some((g) => g.id === wanted) ? wanted : list[0].id;
    gpuChoice = gpuPicker.value;
    describeChoice(machine);
  };

  // Two presses, not a dialog. The machine is shared, so this is worth being
  // sure about -- but a confirm() blocks the page and reads as a browser
  // warning rather than as a decision about a GPU.
  let armed = false;
  const retireButton = el('button.btn.small', {
    title: 'Ask this machine to finish what it is doing and shut itself down. '
      + 'Everyone shares it, so anything already running or queued finishes first.',
    onclick: () => retire(),
  }, 'Retire');

  /* ------------------------------------------- the machine with no card
   *
   * Stage three (PLACER) chooses cuda, mps or cpu for itself and its weights
   * are in the image, so it is the one thing here that runs without a GPU.
   * This is the second machine, and it is deliberately a plain row rather
   * than a second copy of everything above it: there are no weights to show,
   * no engines to grey out and nothing to choose but the size.
   *
   * It is drawn only when the deployment has a CPU fleet -- the server sends
   * no `cpu` key at all when it has not -- so a stack that has never been
   * told to make one looks exactly as this panel did before.
   */
  const cpuState = el('span.gpu-state', null, '—');
  const cpuDetail = el('div.hint');
  const cpuError = el('div.sel-error');
  const cpuStart = el('button.btn.small', {
    title: 'Create a machine with no GPU. It runs site scores and nothing '
      + 'else, and it turns itself off when nothing has needed it.',
    onclick: () => startCpu(),
  }, 'Start CPU machine');
  const cpuRetireButton = el('button.btn.small', {
    title: 'Ask the CPU machine to finish what it is doing and shut itself '
      + 'down. Anything running or queued on it finishes first.',
    onclick: () => retireCpu(),
  }, 'Retire');
  const cpuPicker = el('select.gpu-pick', {
    title: 'How many cores. More is faster through an ensemble and costs '
      + 'proportionally more per hour.',
  });
  const cpuPickRow = el('div.row.tight', { hidden: true },
    el('span.muted', { title: 'How big a CPU machine to start' }, 'size'),
    cpuPicker);
  let cpuChoice = '';
  cpuPicker.addEventListener('change', () => { cpuChoice = cpuPicker.value; });
  const cpuBlock = el('div.cpu-machine', { hidden: true },
    el('div.models-head', null, 'Machine with no GPU · stage three only'),
    el('div.row.tight', null, cpuStart, cpuRetireButton, cpuState),
    cpuPickRow, cpuDetail, cpuError);

  const node = section('GPU machine',
    el('div.row.tight', null, startButton, retireButton, state),
    gpuRow,
    detail, progress, warn, error, modelsHead, models, footer, cpuBlock);
  node.hidden = true;

  /** The card a type is, from the catalogue the server sent with the machine. */
  const gpuLabel = (machine, id) => {
    const found = (machine.gpus || []).find((gpu) => gpu.id === id);
    return found ? `${found.gpu} (${found.id})` : id;
  };

  // "4m12s", or "38s". Tabular so it does not jitter as it counts.
  const elapsed = (since) => {
    if (!since) return '';
    const s = Math.max(0, Math.round(Date.now() / 1000 - since));
    return s >= 60 ? `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s` : `${s}s`;
  };

  const describe = (machine) => {
    switch (machine.state) {
      case 'launching':
        return machine.gpu
          ? `Asking AWS for a ${machine.gpu}.`
          : 'Asking AWS for a machine.';
      case 'booting':
        // The boot script reports which of its four steps it is on. Until the
        // first one lands there is nothing to say but the truth: it is early.
        if (machine.stage) {
          const step = machine.step && machine.steps
            ? `Step ${machine.step} of ${machine.steps}: ` : '';
          return `${step}${machine.stage}.`;
        }
        return 'It exists and is starting up. About five minutes in total.';
      case 'ready': {
        // Which card, named rather than left in a tooltip: every design that
        // runs here runs on it, and it is the thing somebody has to retire the
        // machine to change.
        const card = machine.gpu_name || (machine.gpu ? gpuLabel(machine, machine.gpu) : '');
        const on = card ? ` on ${card}` : '';
        if (machine.retiring) {
          return `Retiring${on}. It finishes anything running or queued first, then `
            + 'shuts itself down; the next design starts a fresh one.';
        }
        // "Just press Run" to somebody waiting on a job reads as the machine
        // not knowing about it.
        if (app.jobs.some((job) => job.status === 'running')) {
          return `Running${on}. A job is running: "Happening now", at the top of this `
            + 'tab, says what it is on.';
        }
        return `Running${on}. Download what you need, or just press Run and it will `
          + 'fetch what the job needs.';
      }
      case 'failed':
        return 'The last attempt did not work.';
      default: {
        const list = (machine.gpus || []);
        const choose = list.length > 1
          ? ' Pick the card first — every design on it runs on that one, and changing '
            + 'it means retiring the machine.'
          : '';
        return 'There is no machine right now, which is why this costs nothing when '
          + `nobody is using it. Starting one takes four or five minutes.${choose}`;
      }
    }
  };

  /* ------------------------------------------------------------ pressing */

  /** Everything a press should change on screen, changed on the press. */
  const showAtOnce = (text, { starting = false } = {}) => {
    if (starting) {
      startButton.disabled = true;
      gpuPicker.disabled = true;
      startButton.textContent = 'Starting…';
      state.textContent = 'starting';
      state.dataset.state = 'pending';
      detail.textContent = 'Asking AWS for a machine…';
      // Indeterminate, because at this point nothing is known except that a
      // request is out. It becomes a real measure once the boot reports in.
      progress.hidden = false;
      bar.classList.add('waiting');
      bar.style.width = '';
      sinceLabel.textContent = '';
    }
    if (text) drawModels(app.machine);
  };

  const disarm = () => {
    armed = false;
    retireButton.textContent = 'Retire';
    retireButton.classList.remove('on');
  };

  /** Ask the machine to stand down. First press arms, second press sends. */
  const retire = async () => {
    error.textContent = '';
    if (!armed) {
      armed = true;
      retireButton.textContent = 'Really retire?';
      retireButton.classList.add('on');
      setTimeout(() => { if (armed) { disarm(); drawControls(app.machine); } }, 5000);
      return;
    }
    disarm();
    busy++;
    retireButton.disabled = true;
    try {
      const machine = await app.retireMachine();
      busy--;
      draw(machine);
    } catch (e) {
      busy--;
      error.textContent = e.message;
    } finally {
      retireButton.disabled = false;
      schedule(1200);
    }
  };

  /** Start the machine. Also the second half of a Download pressed too early. */
  const start = async () => {
    error.textContent = '';
    busy++;
    clearTimeout(timer);          // no in-flight poll to repaint over this
    showAtOnce('', { starting: true });
    try {
      const machine = await app.startMachine(gpuChoice);
      busy--;
      draw(machine);
    } catch (e) {
      busy--;
      error.textContent = e.message;
      // The press failed, so nothing is coming: put the queue back rather than
      // leaving rows saying they are waiting for a machine nobody is making.
      for (const id of queued) pending.delete(id);
      queued.clear();
      draw(app.machine);
    } finally {
      startButton.disabled = false;
      gpuPicker.disabled = false;
      startButton.textContent = 'Start GPU machine';
      bar.classList.remove('waiting');
      schedule(1200);
    }
  };

  /** Start the machine with no card in it. */
  const startCpu = async () => {
    cpuError.textContent = '';
    busy++;
    clearTimeout(timer);
    cpuStart.disabled = true;
    cpuPicker.disabled = true;
    cpuStart.textContent = 'Starting…';
    cpuState.textContent = 'starting';
    cpuState.dataset.state = 'pending';
    cpuDetail.textContent = 'Asking AWS for a machine with no GPU…';
    try {
      const machine = await app.startMachine(cpuChoice || cpuDefault());
      busy--;
      draw(machine);
    } catch (e) {
      busy--;
      cpuError.textContent = e.message;
      draw(app.machine);
    } finally {
      cpuStart.disabled = false;
      cpuPicker.disabled = false;
      cpuStart.textContent = 'Start CPU machine';
      schedule(1200);
    }
  };

  /** Ask it to stand down. Two presses, like the card's. */
  let cpuArmed = false;
  const cpuDisarm = () => {
    cpuArmed = false;
    cpuRetireButton.textContent = 'Retire';
    cpuRetireButton.classList.remove('on');
  };
  const retireCpu = async () => {
    cpuError.textContent = '';
    if (!cpuArmed) {
      cpuArmed = true;
      cpuRetireButton.textContent = 'Really retire?';
      cpuRetireButton.classList.add('on');
      setTimeout(() => { if (cpuArmed) { cpuDisarm(); draw(app.machine); } }, 5000);
      return;
    }
    cpuDisarm();
    busy++;
    cpuRetireButton.disabled = true;
    try {
      const machine = await app.retireMachine('cpu');
      busy--;
      draw(machine);
    } catch (e) {
      busy--;
      cpuError.textContent = e.message;
    } finally {
      cpuRetireButton.disabled = false;
      schedule(1200);
    }
  };

  /**
   * Download a model -- from whatever state the machine happens to be in.
   *
   * Ready: ask for it now. No machine: make one, and remember what it was for.
   * Coming up: remember it; `carryOutQueue` sends it the moment it can. The
   * button is never a no-op, which is the point.
   */
  const press = async (model) => {
    error.textContent = '';
    const machine = app.machine || {};
    const live = machine.state === 'ready';
    pending.set(model.id, live
      ? 'asking the machine for it…'
      : 'queued — starts when the machine is ready');
    queued.add(model.id);
    busy++;
    showAtOnce('pending');
    try {
      if (live) {
        queued.delete(model.id);
        const answer = await app.downloadModel(model.id);
        busy--;
        draw(answer);
      } else if (machine.state === 'booting' || machine.state === 'launching') {
        busy--;
        draw(app.machine);        // already on its way; the queue does the rest
      } else {
        busy--;
        await start();            // makes the machine, then the queue fires
        return;
      }
    } catch (e) {
      busy = Math.max(0, busy - 1);
      pending.delete(model.id);
      queued.delete(model.id);
      error.textContent = e.message;
      draw(app.machine);
    } finally {
      schedule(900);
    }
  };

  /** Anything pressed before the machine could take it, sent once it can. */
  const carryOutQueue = async () => {
    const machine = app.machine;
    if (!machine || machine.state !== 'ready' || !queued.size) return;
    const found = new Map((machine.models || []).map((m) => [m.id, m]));
    for (const id of [...queued]) {
      const model = found.get(id);
      // The machine already has it, or already knows about it.
      if (model && model.state !== 'absent' && model.state !== 'failed') {
        queued.delete(id);
        continue;
      }
      if (sending.has(id)) continue;
      sending.add(id);
      busy++;
      try {
        const answer = await app.downloadModel(id);
        queued.delete(id);
        busy--;
        draw(answer);
      } catch (e) {
        busy = Math.max(0, busy - 1);
        queued.delete(id);
        pending.delete(id);
        error.textContent = e.message;
      } finally {
        sending.delete(id);
      }
    }
  };

  /* ------------------------------------------------------------ drawing */

  const modelRow = (model) => {
    // Its own bar, for the same reason the boot has one: a number that only
    // changes every couple of seconds reads as stuck.
    const fill = el('div.bar-fill');
    const track = el('div.bar.model-bar', { hidden: true }, fill);
    const mark = el('span.model-mark');
    const label = el('span.model-name', { title: model.help }, model.label);
    const status = el('span.model-status');
    const button = el('button.btn.small.model-go', {
      onclick: () => press(model),
    }, 'Download');

    const note = pending.get(model.id);
    const share = model.total ? Math.round((model.bytes / model.total) * 100) : 0;

    if (model.state === 'ready') {
      mark.textContent = '✓';
      status.textContent = `on the machine · ${BYTES(model.total)}`;
      button.hidden = true;
    } else if (model.state === 'downloading') {
      mark.textContent = '●';
      status.textContent = `${BYTES(model.bytes)} of ${BYTES(model.total)} · ${share}%`;
      button.hidden = true;
      fill.style.width = `${Math.max(2, share)}%`;
      track.hidden = false;
    } else if (model.state === 'wanted') {
      mark.textContent = '●';
      status.textContent = 'queued on the machine — starting';
      button.hidden = true;
      fill.classList.add('waiting');
      track.hidden = false;
    } else if (note) {
      // Pressed, and the server has not caught up yet. Shown from the press
      // rather than from the next poll, which may be twenty seconds away.
      mark.textContent = '●';
      mark.dataset.state = 'wanted';
      status.textContent = note;
      button.hidden = true;
      fill.classList.add('waiting');
      track.hidden = false;
      return el('div.model-row', null, mark, label, button, status, track);
    } else if (model.state === 'failed') {
      mark.textContent = '✕';
      status.textContent = 'failed';
      button.textContent = 'Retry';
      button.title = model.error || `Try fetching ${model.label} again`;
    } else {
      mark.textContent = '○';
      status.textContent = `not downloaded · ${BYTES(model.total)}`;
      // Pressable whatever the machine is doing. If there is not one, the
      // press makes one and the model follows it up.
      const ready = app.machine && app.machine.state === 'ready';
      button.title = ready
        ? `Fetch ${model.label} onto the machine now`
        : `Start the GPU machine and fetch ${model.label} onto it`;
    }
    // Nothing can be asked of a machine we cannot see.
    if (held()) {
      button.disabled = true;
      button.title = shut()
        ? 'Not open to the public yet'
        : signedOut
          ? 'Sign in first'
          : 'Not while the machine cannot be reached';
    }
    mark.dataset.state = model.state;
    if (model.state === 'failed' && model.error) {
      return el('div.model-row', null, mark, label, button, status, track,
        el('div.sel-error.model-why', null, model.error));
    }
    return el('div.model-row', null, mark, label, button, status, track);
  };

  const drawControls = (machine) => {
    // Only when there is something to retire, and never while one is already
    // on its way out: a second press would say nothing new.
    const can = machine && (machine.controls || {}).retire
      && !machine.retiring && (machine.state === 'ready' || machine.state === 'booting');
    retireButton.hidden = !can;
    retireButton.disabled = held() || busy > 0;
    if (!can && armed) disarm();
  };

  const drawModels = (machine) => {
    clear(models);
    const list = (machine && machine.models) || [];
    for (const model of list) models.appendChild(modelRow(model));

    const here = list.filter((m) => m.state === 'ready').length;
    const coming = list.filter(
      (m) => m.state === 'downloading' || m.state === 'wanted' || pending.has(m.id)).length;
    const parts = [`${here} of ${list.length} on the machine`];
    if (coming) parts.push(`${coming} on the way`);
    modelsHead.textContent = list.length ? `Model weights · ${parts.join(' · ')}` : '';
    modelsHead.hidden = !list.length;
  };

  /** The default CPU size, for a press that made no choice. */
  const cpuDefault = () => {
    const cpu = (app.machine || {}).cpu || {};
    const list = cpu.types || [];
    return cpu.default_type || (list[0] || {}).id || '';
  };

  /** The CPU machine's row: its state, its controls and what it is for. */
  const drawCpu = (cpu) => {
    cpuBlock.hidden = !cpu || cpu.configured === false;
    if (cpuBlock.hidden) return;

    cpuState.textContent = cpu.state;
    cpuState.dataset.state =
      { ready: 'running', gone: 'stopped', failed: 'unknown' }[cpu.state] || 'pending';

    const absent = cpu.state === 'gone' || cpu.state === 'failed';
    cpuStart.hidden = !absent;
    cpuStart.disabled = busy > 0 || held();
    cpuRetireButton.hidden = !(!cpu.retiring
      && (cpu.state === 'ready' || cpu.state === 'booting'));
    cpuRetireButton.disabled = held() || busy > 0;
    if (cpuRetireButton.hidden && cpuArmed) cpuDisarm();

    // The size, only while there is nothing running: it is a choice about the
    // machine being made, never a control over one somebody else is using.
    const list = cpu.types || [];
    const choosing = absent && list.length > 1;
    cpuPickRow.hidden = !choosing;
    if (choosing) {
      const already = [...cpuPicker.options].map((o) => o.value).join(',');
      if (already !== list.map((c) => c.id).join(',')) {
        clear(cpuPicker);
        for (const one of list) {
          cpuPicker.appendChild(el('option', { value: one.id, title: one.help },
            `${one.label} · ${one.vcpus} vCPU · $${one.usd_per_hour.toFixed(2)}/h`));
        }
      }
      const wanted = cpuChoice || cpu.default_type || list[0].id;
      cpuPicker.value = list.some((c) => c.id === wanted) ? wanted : list[0].id;
      cpuChoice = cpuPicker.value;
      const picked = list.find((c) => c.id === cpuPicker.value);
      cpuPicker.title = (picked && picked.help) || '';
    }
    cpuPicker.disabled = busy > 0 || held();

    const named = list.find((c) => c.id === cpu.type);
    switch (cpu.state) {
      case 'launching':
        cpuDetail.textContent = `Asking AWS for a ${cpu.type || 'machine'}.`;
        break;
      case 'booting':
        cpuDetail.textContent = cpu.stage
          ? `${cpu.step && cpu.steps ? `Step ${cpu.step} of ${cpu.steps}: ` : ''}${cpu.stage}.`
          : 'It exists and is starting up.';
        break;
      case 'ready':
        cpuDetail.textContent = cpu.retiring
          ? `Retiring${cpu.type ? ` (${cpu.type})` : ''}. It finishes anything running `
            + 'or queued first.'
          : `Running on ${cpu.type || 'a machine with no GPU'}`
            + `${named ? ` · ${named.vcpus} vCPU · $${named.usd_per_hour.toFixed(2)}/h` : ''}`
            + '. Site scores go to it; the GPU machine can also take them, and does '
            + 'it faster.';
        break;
      case 'failed':
        cpuDetail.textContent = 'The last attempt did not work.';
        break;
      default:
        // What this machine is honestly for. A card is both quicker and
        // cheaper for an ensemble, and saying otherwise here would be the
        // panel selling somebody a worse machine.
        cpuDetail.textContent = 'No machine with a GPU is needed to score a site — '
          + 'stage three runs on cores. A card is still quicker and cheaper for it, '
          + 'so start one of these when no card can be had, or to leave the card '
          + 'free for designing.';
    }
    // A launch that failed leaves its reason in the record for a few minutes;
    // anything a press reported stays until the next press clears it.
    if (cpu.error && !trouble) cpuError.textContent = cpu.error;
  };

  const draw = (machine, fromPoll = false) => {
    // A poll answered while a press is still in flight is describing the world
    // before the press. Letting it paint puts "There is no machine right now"
    // back over "Asking AWS for a machine…", which is the flicker that made
    // the button look dead.
    if (fromPoll && busy) return;
    node.hidden = !machine;
    if (!machine) return;

    state.textContent = machine.state;
    state.dataset.state = { ready: 'running', gone: 'stopped', failed: 'unknown' }[machine.state]
      || 'pending';
    startButton.hidden = machine.state !== 'gone' && machine.state !== 'failed';
    startButton.disabled = busy > 0 || held();
    drawGpuChoice(machine);
    gpuPicker.disabled = busy > 0 || held();
    drawControls(machine);
    detail.textContent = describe(machine);
    detail.title = [machine.instance, machine.zone].filter(Boolean).join(' · ');

    // Anything the machine now knows about is no longer something we are only
    // claiming on its behalf.
    for (const model of machine.models || []) {
      if (model.state !== 'absent') pending.delete(model.id);
    }

    // A bar while it is coming up. Steps where we have them, and a share of
    // five minutes before the first step reports -- which is honest about
    // being an estimate rather than pretending to measure something.
    const coming = machine.state === 'launching' || machine.state === 'booting';
    progress.hidden = !coming;
    if (coming) {
      const share = machine.step && machine.steps
        ? machine.step / machine.steps
        : Math.min(0.9, (Date.now() / 1000 - (machine.since || 0)) / 600);
      bar.style.width = `${Math.round(Math.max(0.03, share) * 100)}%`;
      const gone = elapsed(machine.since);
      // Pulling the image is most of it, and the image grew from nine
      // gigabytes to fifteen when ESM3 was added. An estimate that is always
      // half the real wait reads as the machine being stuck.
      sinceLabel.textContent = gone ? `${gone} elapsed · usually five to ten minutes` : '';
    }

    // Stale and labelled beats gone. What is on screen is the last thing the
    // machine said, and the line above it says so rather than letting it be
    // read as current.
    //
    // After that, two things the machine itself cannot complain about, in the
    // order that matters: a retire nothing has acted on, and a machine running
    // code older than the deployment answering the page. Both look exactly
    // like a broken feature until they are named.
    let note = '';
    if (shut()) {
      note = app.quota.notice;
    } else if (trouble) {
      note = signedOut
        ? 'Signed out — sign in above to see and use the GPU machine.'
        : `Cannot reach the machine (${trouble}). This is the last it said; still trying.`;
    } else if (machine.retiring && machine.state !== 'ready') {
      // A machine that is still coming up has no worker yet, so of course it
      // has not acted. Saying it is overdue here blamed an old build for a
      // boot that was simply not finished.
      note = 'Retiring once it has finished starting — the part of it that reads '
        + 'the request is not running yet.';
    } else if (machine.retiring && machine.retire_waiting > 150) {
      note = 'Asked to retire ' + Math.round(machine.retire_waiting / 60) + ' min ago and '
        + 'still running. A machine started before this feature was deployed cannot act '
        + 'on it — terminate the instance in the AWS console to clear it.';
    } else if (machine.stale_image) {
      // Said before the build below, and separately from it, because they are
      // different commands and only one of them is `cdk deploy`. This is the
      // one that decides what the model can actually do: the engine menu is
      // drawn from the server's catalogue and the models come from a container
      // image nothing but `build.sh image` replaces. RFdiffusionAA was in the
      // menu, its weights were published and this row said ready, against an
      // image built before the engine existed -- and the job was accepted,
      // given a card, given its 1.3 GB and refused inside the container.
      note = 'This machine\u2019s model image is older than the server '
        + `(${machine.image_build || 'it will not say, which means older still'}). `
        + 'The engine list here comes from the server; the models come from the image, '
        + 'and only `deploy/aws/worker/build.sh image` replaces it. An engine marked '
        + 'unavailable below is unavailable for that reason.';
    } else if (machine.stale_build) {
      note = 'This machine is running an older build than the server '
        + `(${machine.build} against this deployment). It started before the last deploy `
        + 'and keeps the code it booted with — retire it to pick the current one up.';
    }
    warn.hidden = !note;
    warn.textContent = note;
    if (machine.error && !trouble) error.textContent = machine.error;

    drawModels(machine);
    drawCpu(machine.cpu);

    footer.textContent = `Everyone shares this machine. Retire asks it to stand down `
      + `once anything running or queued has finished — it cannot cut a design short. `
      + `It also goes on its own after ${machine.idle_minutes} idle minutes, and `
      + `starting it again re-downloads whatever a job needs.`;
  };

  /* ------------------------------------------------------------ polling */

  const schedule = (delay) => {
    clearTimeout(timer);
    timer = setTimeout(poll, delay);
  };

  const poll = async () => {
    const reach = await app.refreshMachine();

    // No shared machine on this deployment -- a laptop, or a stack without a
    // launch template. Nothing here changes; stop asking. This is the only
    // case that stops the loop, and it is the only one that should: a failure
    // to look is not a discovery that there is nothing to look at.
    if (reach.absent) {
      node.hidden = true;
      return;
    }

    if (reach.ok) {
      trouble = '';
      signedOut = false;
      retries = 0;
      draw(app.machine, true);
      await carryOutQueue();
      const machine = app.machine || {};
      const arriving = (machine.models || []).some(
        (model) => model.state === 'downloading' || model.state === 'wanted');
      // Whichever machine is doing something changes the cadence: a CPU
      // machine coming up is as much worth watching as a card coming up, and
      // judging the delay by the card alone left the other row updating
      // every twenty seconds through its own boot.
      const soonest = Math.min(MACHINE_POLL[machine.state] || 15000,
                               MACHINE_POLL[(machine.cpu || {}).state] || 15000);
      const delay = arriving || queued.size || pending.size
        ? MACHINE_POLL.downloading
        : soonest;
      schedule(app.jobs.some(isBusy) ? Math.min(delay, MACHINE_POLL_WORKING) : delay);
      return;
    }

    // Could not look. Keep the section, keep the last rows, say so -- and come
    // back, backing off but never stopping.
    trouble = reach.message || 'no answer';
    signedOut = !!reach.signedOut;
    draw(app.machine, true);
    retries = Math.min(retries + 1, 5);
    schedule(signedOut ? 5000 : Math.min(2000 * (2 ** (retries - 1)), 30000));
  };

  // A job is the other thing that starts a machine, so follow one rather than
  // waiting out the poll. The first sight of one too, whatever the state: the
  // machine may be part-way through something on its account.
  let working = false;
  app.on('design', () => {
    const was = working;
    working = app.jobs.some(isBusy);
    if ((working && !was) || (app.machine && app.machine.state !== 'ready')) schedule(1500);
  });

  poll();
  return node;
}

/**
 * What is left to do before a run, as a sentence.
 *
 * Returns '' when the answer is nothing. Used by both Run and the sequence
 * button, because they need different models and it would be a lie to tell
 * somebody to download ESMFold before drawing a backbone.
 */
function blockedBecause(app, kind = 'binder') {
  const blockers = app.runBlockers(kind);
  if (!blockers.length) return '';

  // Said first and by itself, in the server's words: nothing below it is a step
  // this account can take.
  const closed = blockers.find((b) => b.kind === 'closed');
  if (closed) return closed.message;

  // Not knowing comes first and on its own: every other sentence here claims
  // to know what the machine has on it, and right now we do not.
  const lost = blockers.find((b) => b.kind === 'unreachable');
  if (lost) {
    return lost.signedOut
      ? 'Sign in to run designs.'
      : `Cannot check the GPU machine — ${lost.message}.`;
  }

  const machine = blockers.find((b) => b.kind === 'machine');
  const missing = blockers.filter((b) => b.kind === 'model');
  const steps = [];
  if (machine) {
    steps.push(machine.state === 'gone' || machine.state === 'failed'
      ? 'start the GPU machine'
      : 'wait for the machine to finish starting');
  }
  if (missing.length) {
    const names = missing.map((b) => b.label);
    const last = names.pop();
    steps.push(`download ${names.length ? `${names.join(', ')} and ${last}` : last}`);
  }
  const sentence = steps.join(', then ');
  return sentence.charAt(0).toUpperCase() + sentence.slice(1) + '.';
}

/* ----------------------------------------------------------- the endpoint */

/**
 * Where the GPU is, changeable without restarting anything.
 *
 * A Colab quick tunnel gets a new address and a new token every session, and a
 * session has to be restarted whenever something has to be cleared off the
 * card. Before this, following it meant stopping the server and retyping a
 * command line — so freeing a GPU cost the job list too. Shown only when the
 * server will accept it, which by default means it is bound to loopback.
 */
function computeSection(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  const url = el('input.wide', { type: 'text', placeholder: 'https://….trycloudflare.com',
    onkeydown: (event) => event.stopPropagation() });
  const token = el('input.num.token', { type: 'text', placeholder: 'token',
    onkeydown: (event) => event.stopPropagation() });

  const node = section('Compute endpoint',
    el('div.row.tight', null, url),
    el('div.row.tight', null,
      token,
      el('button.btn.small', {
        title: 'Point this server at that endpoint now — no restart',
        onclick: async () => {
          error.textContent = '';
          try {
            const result = await app.setCompute(url.value, token.value);
            status.textContent = result.compute_configured
              ? `Connected. Runners: ${(result.runners || []).join(', ')}.`
              : 'Cleared — mock only.';
            if ((result.runners || []).includes('remote')) app.updateDesign({ model: 'remote' });
          } catch (e) { error.textContent = e.message; }
        },
      }, 'Connect')
    ),
    error, status
  );
  node.hidden = true;

  api.get('health').then((r) => r.json()).then((health) => {
    node.hidden = !health.allow_remote_config;
    if (health.compute_url && !url.value) url.value = health.compute_url;
    status.textContent = health.compute_configured
      ? `Pointed at ${health.compute_url}`
      : 'Not set — designs run on the mock runner until it is.';
  }).catch(() => { /* the panel already says the server is not answering */ });

  return node;
}

/* ------------------------------------------------------------- stage two */

/**
 * The step that turns a backbone into a protein.
 *
 * Deliberately its own section rather than more fields in Run: it is a separate
 * decision, made after looking at what the first stage produced, and it is
 * where most of the time goes. The settings live here; the button that starts
 * it lives on each finished design in Jobs, because that is what it acts on.
 */
function foldSection(app) {
  const { number, sync } = boundNumbers(app);
  const status = el('div.hint');
  const scoreWhere = el('span.muted');
  const scoreBox = el('input', {
    type: 'checkbox',
    onchange: (event) => app.updateDesign({ scoreSite: event.target.checked }),
  });

  const folder = el('select.rep-select', {
    title: 'ESMFold folds one chain. Boltz-1 folds an assembly, so it is the one for a ring '
      + 'or a binder of several chains. Boltz-2 is the same program\'s newer checkpoint, and '
      + 'the only one that can be given a structure to aim at; it has not been run here yet. '
      + 'Left to itself, Boltz-1 is used where the machine has it. No two of these give '
      + 'comparable numbers.',
    onchange: (event) => app.updateDesign({ folder: event.target.value }),
  }, el('option', { value: 'auto' }, 'whichever is there'),
     el('option', { value: 'boltz1' }, 'Boltz-1'),
     el('option', { value: 'boltz2' }, 'Boltz-2'),
     el('option', { value: 'esmfold' }, 'ESMFold'));
  const againstBox = el('input', {
    type: 'checkbox',
    onchange: (event) => app.updateDesign({
      foldWith: event.target.checked ? 'complex' : 'binder' }),
  });

  // What chooses the amino acids. ProteinMPNN is given the backbone and nothing
  // else; LigandMPNN also sees what is bound to it.
  const sequencer = el('select.rep-select', {
    title: 'ProteinMPNN is given the backbone and nothing else, so a pocket built around a '
      + 'haem, an ion or a strand of DNA is sequenced as though it were empty. LigandMPNN also '
      + 'sees the ligands, ions and nucleic acid in the structure and chooses the residues '
      + 'around them with them in view. Left to itself, LigandMPNN is used where there is '
      + 'something for it to see and the machine has it. DynamicMPNN is the third, and it '
      + 'needs two conformations of one protein, which this panel has no way to give it: '
      + 'it is reachable from the agent, with `states`.',
    onchange: (event) => app.updateDesign({ sequencer: event.target.value }),
  }, el('option', { value: 'auto' }, 'whichever fits'),
     el('option', { value: 'proteinmpnn' }, 'ProteinMPNN'),
     el('option', { value: 'ligandmpnn' }, 'LigandMPNN'),
     // Listed and not selectable. A panel job is one structure and DynamicMPNN
     // takes two, so choosing it here could only ever produce a refusal -- but
     // leaving it out entirely is how a model nobody knows about stays unused.
     el('option', {
       value: 'dynamicmpnn',
       disabled: true,
       title: 'Two conformations of one protein, one sequence for both. This panel sequences '
         + 'one structure, so DynamicMPNN is asked for from the agent: `fold_design` with '
         + '`states` and `sequencer: "dynamicmpnn"`. NOT RUN on any hardware.',
     }, 'DynamicMPNN — needs two states, from the agent'));
  // The checkpoints are the coordinate noise they were trained with. 0.1 is the
  // default and is sent as nothing at all.
  const noise = el('select.rep-select', {
    title: 'The coordinate noise, in angstroms, the LigandMPNN checkpoint was trained with. '
      + 'A low one follows the exact backbone it is given; a high one tolerates a backbone '
      + 'that is not exact, which is what a diffusion model draws.',
    onchange: (event) => app.updateDesign({
      noise: event.target.value === '' ? '' : Number(event.target.value) }),
  }, el('option', { value: '' }, '0.1 Å'),
     ...LIGANDMPNN_NOISE.filter((n) => n !== 0.1)
       .map((n) => el('option', { value: String(n) }, `${n} Å`)));
  const sideBox = el('input', {
    type: 'checkbox',
    onchange: (event) => app.updateDesign({ sideChains: event.target.checked }),
  });
  const ligandRow = el('div.row.tight', null,
    el('span.muted', { title: noise.title }, 'noise'), noise, sideBox,
    el('span.muted', {
      title: 'Let it see the side chains of every residue that is held, and not only their '
        + 'backbone. Use it when the held residues are an active site. Residues from an '
        + 'RFdiffusion3 design that were carried over from its input are held already.',
    }, 'side chains of held residues'));

  // Sequence a structure that is already on screen, with these same settings.
  // The per-design buttons in Jobs act on a backbone a job drew; this is the way
  // in for everything else -- a protein with a haem or a metal bound, a ring
  // built here, a part of a motor -- which is where LigandMPNN has most to see.
  const onView = el('select.rep-select', {
    title: 'The loaded structure to give a sequence. Chains not designed are held fixed and '
      + 'seen, with every ligand, ion and strand of nucleic acid in the file.',
  });
  const onChains = el('input.num.token', {
    type: 'text', placeholder: 'all protein', style: 'width: 7em',
    title: 'The chains to design, e.g. B,C,D. Empty designs every protein chain. A chain you '
      + 'leave out keeps its sequence and is still seen.',
    onkeydown: (event) => event.stopPropagation(),
  });
  const onHold = el('input.num.token', {
    type: 'text', placeholder: 'none', style: 'width: 9em',
    title: 'Residues that keep their identity, e.g. A58,A87 or A100-104: an active site, or the '
      + 'histidines that bind a metal. They are still context for the rest.',
    onkeydown: (event) => event.stopPropagation(),
  });
  const onSelection = el('button.btn.small', {
    title: 'Hold the protein residues that are selected',
    onclick: () => {
      const view = app.views.find((v) => String(v.slot) === onView.value) || app.views[0];
      const held = app.selectionAsHold(view);
      if (!held) { app.emit('error', 'Select some protein residues on that structure first.'); return; }
      onHold.value = held;
    },
  }, 'From selection');
  const onTie = el('input', { type: 'checkbox' });
  const onNote = el('div.hint');
  const onGo = el('button.btn.small.go', {
    title: 'Design sequences for this structure with the settings above. Free on a runner of '
      + 'this machine\'s own; on the GPU machine it is the same job a finished backbone starts.',
    onclick: async () => {
      const view = app.views.find((v) => String(v.slot) === onView.value) || app.views[0];
      if (!view) { app.emit('error', 'Load a structure first, then choose it here.'); return; }
      const blocked = blockedBecause(app, 'fold');
      if (blocked) { app.emit('error', blocked); return; }
      onNote.textContent = '';
      try {
        const job = await app.foldStructure(view, {
          chains: onChains.value, hold: onHold.value, tie: onTie.checked });
        const mine = (job.designing || []).join(', ');
        onNote.textContent = `Job #${job.id}: designing ${mine ? `chain ${mine}` : 'the protein chains'}`
          + `${(job.tiedChains || []).length ? ', tied' : ''}. Its sequences appear in Jobs.`;
      } catch (e) { app.emit('error', e.message); }
    },
  }, 'Sequence');
  let viewsDrawn = '';
  const drawViews = () => {
    const now = JSON.stringify(app.views.map((view) => [view.slot, view.label]));
    if (now === viewsDrawn) return;
    viewsDrawn = now;
    const keep = onView.value;
    clear(onView);
    if (!app.views.length) onView.append(el('option', { value: '' }, 'load a structure'));
    for (const view of app.views) {
      onView.append(el('option', { value: String(view.slot) }, view.label));
    }
    if (keep && [...onView.options].some((o) => o.value === keep)) onView.value = keep;
  };

  const node = section('Sequence and fold',
    el('div.hint', null,
      'A backbone has no sequence — every residue comes back as glycine. ProteinMPNN '
      + 'chooses the amino acids against the target — or LigandMPNN, which also sees the '
      + 'ligands, ions and nucleic acid — then the sequence is folded on its own to see '
      + 'whether it returns to the shape it was designed for.'),
    el('div.row.tight', null, el('span.muted', {
      title: sequencer.title,
    }, 'sequence with'), sequencer),
    ligandRow,
    el('div.row.tight', null, el('span.muted', null, 'check with'), folder, againstBox,
      el('span.muted', {
        title: 'Predict each design together with the target it was designed for, which says '
          + 'where it lands and how confident the interface is. Uses Boltz-1. The target is '
          + 'predicted too, and if it does not come back the answer is no evidence either way.',
      }, 'against the target')),
    el('div.row.tight', null,
      el('span.muted', {
        title: 'How many sequences to design for the backbone. Seconds each, so several '
          + 'costs almost nothing.',
      }, 'seqs'),
      number('numSeqs', { min: 1, max: 64, step: 1 }),
      el('span.muted', {
        title: 'How many of the best are folded. This is the slow half — about a minute '
          + 'each, plus a first load of the predictor.',
      }, 'fold'),
      number('foldTop', { min: 1, max: 16, step: 1 }),
      el('span.muted', {
        title: 'Sampling temperature. Low keeps to what the backbone most wants; raise it '
          + 'for a set of sequences that differ from each other.',
      }, 'temp'),
      number('samplingTemp', { min: 0, max: 1, step: 0.05 })
    ),
    el('div.row.tight', null, scoreBox, el('span.muted', {
      title: 'Runs PLACER on each design as it is made, so the site number arrives on '
        + 'the same row as the fold number instead of in a second job you have to join '
        + 'back up. The site is the one picked in "Score a site" below; with nothing '
        + 'picked it is the residues this design was aimed at.',
    }, 'score the site of each design'), scoreWhere),
    el('div.row.tight', null, el('span.muted', {
      title: onView.title,
    }, 'sequence what is loaded'), onView, el('span.muted', null, 'chains'), onChains),
    el('div.row.tight', null, el('span.muted', { title: onHold.title }, 'hold'), onHold, onSelection,
      onTie, el('span.muted', {
        title: 'One sequence for every designed chain, which is what copies of one subunit '
          + '(a ring) need. Untied they get one sequence each.',
      }, 'tie'), onGo),
    onNote,
    status
  );

  const update = () => {
    drawViews();
    sync();
    sequencer.value = app.design.sequencer || 'auto';
    // LigandMPNN's own, so drawn only when it is the one named.
    ligandRow.hidden = app.design.sequencer !== 'ligandmpnn';
    noise.value = app.design.noise === '' || app.design.noise === 0.1
      ? '' : String(app.design.noise);
    sideBox.checked = Boolean(app.design.sideChains);
    againstBox.checked = app.design.foldWith === 'complex';
    // Against the target it has to be a Boltz, and the one that was asked for if
    // that was one of them -- otherwise ticking the box would silently undo a
    // Boltz-2 that was chosen on purpose.
    folder.value = againstBox.checked
      ? (app.design.folder === 'boltz2' ? 'boltz2' : 'boltz1')
      : (app.design.folder || 'auto');
    folder.disabled = againstBox.checked;
    scoreBox.checked = Boolean(app.design.scoreSite);
    scoreBox.disabled = Boolean(siteBlocked(app));
    scoreWhere.textContent = scoreBox.disabled ? (siteBlocked(app) || '')
      : (app.design.scoreSite ? scoreTarget(app) : '');
    // `=== 'binder'` rather than `!== 'fold'`: there are three kinds of job
    // now, and a PLACER ensemble is not a backbone to be sequenced. The
    // server refuses that, so counting one here would promise a button that
    // cannot work.
    const ready = app.jobs.filter(
      (job) => job.status === 'done' && job.kind === 'binder' && (job.designs || []).length);
    status.textContent = ready.length
      ? `Press "sequence" on a finished design below. ${ready.length} job${ready.length === 1 ? '' : 's'} ready.`
      : 'Sequence what is loaded above, or run a design — every finished backbone then gets a "sequence" button.';
  };

  app.on('design', update);
  app.on('structures', update);
  update();
  return node;
}

/**
 * Why the site of each design cannot be scored here, or '' when it can.
 *
 * Only the reasons that hold before anything is picked. A site that is picked
 * but unreadable is the server's refusal to make, by name, in the reply -- it
 * has the structure and this does not.
 */
function siteBlocked(app) {
  if (app.placerAuth) return 'sign in to score a site';
  if (!app.placerCatalogue) return 'this server does not offer site scoring';
  return '';
}

/** What a fold job would score, said before it is run rather than after. */
function scoreTarget(app) {
  if (app.design.placerMode === 'ligand') {
    return app.design.placerLigand
      ? `· the pose of ${app.design.placerLigand}`
      : '· pick a ligand in "Score a site", or the one ligand in the structure is used';
  }
  return app.design.placerResidue
    ? `· the side chains around ${app.design.placerResidue}`
    : '· the side chains at the picked residues this design was aimed at';
}

/**
 * Where a sequence job came from, in the three shapes a fold job has one.
 *
 * It read `sequence of #undefined` for a fold of a workspace file -- which is
 * how the agent sequences everything it assembles itself, so the common case
 * rather than the odd one. A scored job says so here too: in a list, the
 * difference between one stage and two is worth a word.
 */
function foldSource(job) {
  const from = job.source || {};
  const scored = job.scoring ? ' + site' : '';
  if (from.job !== undefined && from.job !== null) return `sequence of #${from.job}${scored}`;
  if (Array.isArray(from.states) && from.states.length) {
    return `sequence of ${from.states.length} states${scored}`;
  }
  return `sequence of ${from.file || 'a structure'}${scored}`;
}

/* ------------------------------------------------------------------ docking */

/**
 * RPXDock: proteins that are already there, into an architecture.
 *
 * Each component is a structure on screen, where it is -- so a ring built with
 * `Ring of N`, a chain that was moved, or a design loaded from Jobs can all go
 * in. Where it stands does not matter except to what stays put: the axle, the
 * hole and the first of a pair come back where they were.
 */
function dockSection(app) {
  const status = el('div.hint');
  const help = el('div.hint');
  const found = el('div.hint');
  const rows = el('div');
  const settings = el('div');
  const more = el('details', null, el('summary', null, 'settings'), settings);
  const protocol = el('select.rep-select.wide', {
    title: 'What to build',
    onchange: (event) => {
      const mode = (app.dockCatalogue ? app.dockCatalogue.modes : [])
        .find((entry) => entry.id === event.target.value);
      if (mode) app.updateDesign({ dockArchitecture: mode.example });
    },
  });
  const architecture = el('input.num.token', {
    type: 'text', title: 'The architecture, as RPXDock writes it', style: 'width: 8em',
    onchange: (event) => app.updateDesign({ dockArchitecture: event.target.value.trim() }),
    onkeydown: (event) => event.stopPropagation(),
  });

  const guard = async (work) => {
    const why = dockReady(app);
    if (why) { app.emit('error', why); return; }
    found.textContent = '';
    try { await work(); } catch (e) { app.emit('error', e.message); }
  };
  const check = el('button.btn.small', {
    title: 'Ask what each component would be taken for. Nothing is run.',
    onclick: () => guard(async () => { found.textContent = understood(await app.checkDock()); }),
  }, 'Check');
  const go = el('button.btn.small.go', {
    onclick: () => guard(async () => {
      const blockers = app.runBlockers('dock').filter((b) => b.kind === 'unreachable');
      if (blockers.length) throw new Error(blockers[0].message);
      const job = await app.dockComplex();
      found.textContent = understood(job);
    }),
  }, 'Dock');

  /** One row for a component. Rebuilt whole: there are never more than three. */
  const drawRows = () => {
    clear(rows);
    const arch = dockArchitecture(app.design.dockArchitecture);
    app.dockRows().forEach((row, index) => {
      const pick = el('select.rep-select', {
        title: 'Which structure on screen',
        onchange: (event) => app.updateDockPart(index, {
          slot: event.target.value === '' ? null : Number(event.target.value), site: '', chains: '',
        }),
      }, el('option', { value: '' }, app.views.length ? '—' : 'load a structure'),
        ...app.views.map((view) => el('option', {
          value: String(view.slot), selected: view === row.view,
        }, view.label)));
      const chains = el('input.num.token', {
        type: 'text', placeholder: 'all', value: row.chains,
        title: 'Which chains, as ABC. All the protein when empty.',
        onchange: (event) => app.updateDockPart(index, { chains: event.target.value.trim() }),
        onkeydown: (event) => event.stopPropagation(),
      });
      const site = el('input.num.token', {
        type: 'text', placeholder: 'any residue', value: row.site, style: 'width: 9em',
        title: 'Residues that may be in the interface: A10-40,A55. Named on any copy of a ring.',
        onchange: (event) => app.updateDockPart(index, { site: event.target.value.trim() }),
        onkeydown: (event) => event.stopPropagation(),
      });
      const flip = el('input', {
        type: 'checkbox', checked: row.flip !== false,
        title: 'Try it both ways up',
        onchange: (event) => app.updateDockPart(index, { flip: event.target.checked }),
      });
      const flips = arch && ['axle', 'cage', 'dihedral', 'layer'].includes(arch.mode);
      rows.append(
        el('div.row.tight', null,
          el('span.muted', {
            title: row.fold > 1
              ? `A whole C${row.fold} oligomer: its axis is found from its copies.`
              : 'One protein',
          }, row.fold > 1 ? `${index + 1} · C${row.fold}` : `${index + 1}`),
          pick, el('span.muted', null, 'chains'), chains),
        el('div.row.tight', null,
          el('span.muted', null, 'site'), site,
          el('button.btn.small', {
            title: 'Use the selected residues',
            onclick: () => {
              try { app.addSelectionToDock(index); } catch (e) { app.emit('error', e.message); }
            },
          }, 'From selection'),
          ...(flips ? [flip, el('span.muted', null, 'flip')] : [])));
    });
  };

  /** Every setting the server lists, drawn from what it says about it. */
  const drawSettings = () => {
    clear(settings);
    const arch = dockArchitecture(app.design.dockArchitecture);
    const only = { radius: ['cage', 'dihedral', 'layer'], axial: ['axle'], flat: ['cyclic'],
                   flatness: ['cyclic'], maxTrim: ['cyclic'], trimEnds: ['cyclic'],
                   maxDeltaH: ['cage', 'dihedral', 'layer'] };
    for (const option of (app.dockCatalogue ? app.dockCatalogue.options : [])) {
      if (only[option.key] && !(arch && only[option.key].includes(arch.mode))) continue;
      const held = app.design.dockRun[option.key];
      const value = held === undefined ? option.default : held;
      const set = (next) => {
        const run = { ...app.design.dockRun };
        if (next === option.default || next === '') delete run[option.key];
        else run[option.key] = next;
        app.updateDesign({ dockRun: run });
      };
      let control;
      if (option.type === 'choice') {
        control = el('select.rep-select', { onchange: (e) => set(e.target.value) },
          ...option.choices.map((choice) => {
            const table = option.key === 'table' && app.dockCatalogue.tables
              ? app.dockCatalogue.tables[choice] : null;
            return el('option', { value: choice, selected: choice === value,
                                  title: table ? table.help : '' },
              table ? `${choice} · ${table.label}` : choice);
          }));
      } else if (option.type === 'bool') {
        control = el('input', { type: 'checkbox', checked: Boolean(value),
                                onchange: (e) => set(e.target.checked) });
      } else if (option.type === 'int' || option.type === 'float') {
        control = el('input.num', {
          type: 'number', value, min: option.min, max: option.max,
          step: option.type === 'int' ? 1 : 'any',
          onchange: (e) => set(e.target.value === '' ? '' : Number(e.target.value)),
          onkeydown: (event) => event.stopPropagation(),
        });
      } else {
        control = el('input.num.token', {
          type: 'text', value, placeholder: option.type === 'range' ? 'all' : '',
          onchange: (e) => set(e.target.value.trim()),
          onkeydown: (event) => event.stopPropagation(),
        });
      }
      settings.append(el('div.row.tight', { title: option.help },
        el('span.muted', null, option.label), control));
    }
  };

  const node = section('Dock',
    el('div.hint', null,
      'RPXDock: proteins you have, fitted into a ring, a cage, a sheet, onto an axle, or against '
      + 'each other. It moves rigid bodies and is blind to sequence, so what comes back is a '
      + 'shape. Give the best one a sequence from Jobs.'),
    el('div.row.tight', null, el('span.muted', null, 'make'), protocol),
    el('div.row.tight', null, el('span.muted', null, 'architecture'), architecture),
    help, rows, more,
    el('div.row.tight', null, check, go),
    found, status);

  let drawn = '';
  const update = () => {
    const modes = app.dockCatalogue ? app.dockCatalogue.modes : [];
    const arch = dockArchitecture(app.design.dockArchitecture);
    if (protocol.options.length !== modes.length) {
      clear(protocol);
      for (const mode of modes) protocol.append(el('option', { value: mode.id }, mode.label));
    }
    if (arch) protocol.value = arch.mode;
    if (document.activeElement !== architecture) architecture.value = app.design.dockArchitecture;
    const mode = modes.find((entry) => arch && entry.id === arch.mode);
    help.textContent = mode ? `${mode.help} ${mode.architectures}.`
      : `"${app.design.dockArchitecture}" is not an architecture this build docks.`;
    // Redrawn only when something in them changed, or typing in one would be
    // taken out from under the cursor by a poll of the job list.
    const now = JSON.stringify([app.design.dockArchitecture, app.design.dockParts,
      app.design.dockRun, app.views.map((view) => [view.slot, view.label]),
      Boolean(app.dockCatalogue)]);
    if (now !== drawn) {
      drawn = now;
      drawRows();
      drawSettings();
    }
    status.textContent = dockReady(app);
  };
  app.on('design', update);
  app.on('structures', update);
  app.loadDockCatalogue();
  update();
  return node;
}

/** What the server took each component for, in one line. */
function understood(said) {
  const parts = (said.components || []).map((part) => {
    const ring = part.fold > 1
      ? `a C${part.fold} ring${part.ring_rmsd > 0.5 ? ` (${fixed(part.ring_rmsd, 1)} Å from one)` : ''}`
      : 'one protein';
    return `${part.name}: ${ring}, ${part.residues} residues`
      + `${part.site ? `, ${part.site} in the site` : ''}`
      + `${part.placeholder ? ', no sequence' : ''}`;
  });
  return [`${said.architecture || ''}${said.runner ? ` on ${said.runner}` : ''} — ${parts.join('; ')}.`,
          ...(said.notes || [])].join(' ');
}

/** What the docks say. Each sentence is the worker's, so nothing here re-reads a score. */
function dockVerdict(designs) {
  const best = designs.map((d) => d.metrics || {}).find((m) => m.reading);
  if (!best) return null;
  const small = best.whole === false
    ? ` · ${best.written} of ${best.subunits} subunits written` : '';
  return el('div.hint', {
    title: 'A score is not an energy and no value of it means a design will assemble. It compares '
      + 'docks of the same parts with the same table. The sequence at the new interface has not '
      + 'been chosen until "sequence" chooses it.',
  }, `${best.reading}${small}${best.dropped ? ` · ${best.dropped} set aside for clashing` : ''}`,
  ...(best.notes || []).map((note) => el('div', null, note)));
}

/* ------------------------------------------------------ predicting a complex */

/**
 * Boltz-1 over whatever somebody has: what is on screen, chains they type, or
 * both. A finished design has its own button, in Jobs.
 */
function predictSection(app) {
  const { number, sync } = boundNumbers(app);
  const status = el('div.hint');
  const text = (key, placeholder, title) => el('input.num.token', {
    type: 'text', placeholder, title,
    onchange: (event) => app.updateDesign({ [key]: event.target.value.trim() }),
    onkeydown: (event) => event.stopPropagation(),
  });
  const chains = text('predictChains', 'all', 'Which chains of the structure: AB');
  const binder = text('predictBinder', 'none',
    'Which chains are the binder. The interface numbers are then about that side, and the '
    + 'prediction is placed on the rest.');
  const pocket = text('predictPocket', 'A45,A48',
    'Residues one chain should sit against, within 6 Å. One pocket for one chain. It is an '
    + 'instruction: a prediction that obeys it is not evidence the pocket is right.');
  const cyclic = text('predictCyclic', 'none', 'Chains whose ends are joined');
  const scene = el('input', {
    type: 'checkbox', onchange: (event) => app.updateDesign({ predictScene: event.target.checked }),
  });
  const potentials = el('input', {
    type: 'checkbox',
    onchange: (event) => app.updateDesign({ predictPotentials: event.target.checked }),
  });
  const typed = el('textarea.wide.mono', {
    rows: 4, spellcheck: false,
    placeholder: '>protein copies=2\nMKV…\n>ligand ccd\nATP',
    onchange: (event) => app.updateDesign({ predictText: event.target.value }),
    onkeydown: (event) => event.stopPropagation(),
  });
  const msaChain = el('input.num.token', {
    type: 'text', placeholder: 'A', title: 'The chain the alignment is for',
    onkeydown: (event) => event.stopPropagation(),
  });
  const msaFile = el('input', {
    type: 'file', accept: '.a3m,.txt',
    onchange: async (event) => {
      const file = event.target.files && event.target.files[0];
      const chain = (msaChain.value || '').trim().slice(0, 1);
      if (!file) return;
      if (!chain) { app.emit('error', 'Say which chain the alignment is for first.'); return; }
      app.updateDesign({ predictMsa: { ...app.design.predictMsa, [chain]: await file.text() } });
      event.target.value = '';
      update();
    },
  });
  const msaList = el('div.row.tight');
  const go = el('button.btn.small', {
    onclick: async () => {
      const why = predictReady(app);
      if (why) return app.emit('error', why);
      const blockers = app.runBlockers('predict').filter((b) => b.kind === 'unreachable');
      if (blockers.length) return app.emit('error', blockers[0].message);
      try { await app.predictComplex(); } catch (e) { app.emit('error', e.message); }
    },
  }, 'Predict');

  // Which checkpoint. Boltz-1 unless somebody chooses otherwise: Boltz-2 has not
  // been run here, and the two give numbers that must not be compared.
  const predictor = el('select.rep-select', {
    title: 'Boltz-1 is what has been run here. Boltz-2 is the same program\'s newer '
      + 'checkpoint: it is the only one that can be given a structure to aim at, and the only '
      + 'one with a small-molecule affinity. It has not been run on a card here, and its '
      + 'numbers are not comparable with Boltz-1\'s.',
    onchange: (event) => app.updateDesign({ predictor: event.target.value }),
  }, el('option', { value: 'boltz1' }, 'Boltz-1'),
     el('option', { value: 'boltz2' }, 'Boltz-2 (not run here)'));

  const node = section('Predict a complex',
    el('div.hint', null,
      'Boltz-1: protein, DNA, RNA and small molecules, from their sequences, with a '
      + 'confidence for every interface. The only check here that looks at whether two '
      + 'things go together. A finished design has its own button in Jobs.'),
    el('div.row.tight', null, el('span.muted', null, 'model'), predictor),
    el('div.row.tight', null, scene, el('span.muted', null, 'the structure on screen')),
    el('div.row.tight', null, el('span.muted', null, 'chains'), chains),
    el('div.row.tight', null, el('span.muted', null, 'binder'), binder),
    typed,
    el('div.row.tight', null,
      el('span.muted', { title: 'How many structures to draw. Several that disagree are the '
        + 'model not knowing.' }, 'samples'), number('predictSamples', { min: 1, max: 16, step: 1 }),
      el('span.muted', null, 'recycles'), number('predictRecycles', { min: 0, max: 20, step: 1 })),
    el('div.row.tight', null, potentials, el('span.muted', {
      title: 'Steer away from clashes and broken chemistry. Slower; for ligands, mostly.',
    }, 'steer away from clashes')),
    el('div.row.tight', null, el('span.muted', null, 'pocket'), pocket),
    el('div.row.tight', null, el('span.muted', null, 'cyclic'), cyclic),
    el('div.row.tight', null, el('span.muted', {
      title: 'An a3m file whose first sequence is the chain\'s own. A designed protein needs '
        + 'none; a natural one is much weaker without.',
    }, 'alignment'), msaChain, msaFile),
    msaList,
    el('div.row.tight', null, go),
    status);

  const update = () => {
    sync();
    scene.checked = Boolean(app.design.predictScene);
    potentials.checked = Boolean(app.design.predictPotentials);
    predictor.value = app.design.predictor || 'boltz1';
    chains.disabled = !scene.checked;
    for (const [node2, key] of [[chains, 'predictChains'], [binder, 'predictBinder'],
                                [pocket, 'predictPocket'], [cyclic, 'predictCyclic'],
                                [typed, 'predictText']]) {
      if (document.activeElement !== node2) node2.value = app.design[key] || '';
    }
    clear(msaList);
    for (const chain of Object.keys(app.design.predictMsa || {})) {
      msaList.appendChild(el('button.btn.small', {
        title: 'Remove this alignment',
        onclick: () => {
          const rest = { ...app.design.predictMsa };
          delete rest[chain];
          app.updateDesign({ predictMsa: rest });
          update();
        },
      }, `alignment for ${chain} ✕`));
    }
    const why = predictReady(app);
    status.textContent = why || (Object.keys(app.design.predictMsa || {}).length ? ''
      : 'With no alignment. That is right for a designed protein and weak for a natural one.');
  };
  app.on('design', update);
  app.loadPredictCatalogue();
  update();
  return node;
}

/**
 * What a prediction says. The sentence is the worker's -- `boltz_verdict` in
 * colab_worker.py -- so the panel, the agent and the job agree about what 0.7
 * means.
 */
function predictVerdict(designs) {
  const best = designs.map((d) => d.metrics || {}).find((m) => m.reading);
  if (!best) return null;
  const extra = [];
  if (Number.isFinite(best.pose_rmsd)) extra.push(`binder ${fixed(best.pose_rmsd, 1)} Å from its design`);
  if (Number.isFinite(best.target_rmsd)) extra.push(`target ${fixed(best.target_rmsd, 1)} Å`);
  return el('div.hint', {
    title: 'ipTM over 0.8 is confident and under 0.6 probably not; between them it is not '
      + 'evidence either way. If the target did not come back, nothing about the interface is. '
      + 'None of this is an affinity.',
  }, `${best.good ? '✓' : '·'} ${best.reading}${extra.length ? ` · ${extra.join(' · ')}` : ''}`);
}

/** The designed sequences as FASTA, with the numbers that judge them. */
function toFasta(job, designs) {
  const lines = [];
  for (const design of designs) {
    const metrics = design.metrics || {};
    if (!metrics.sequence) continue;
    const notes = ['mpnn_score', 'mpnn_confidence', 'ligand_confidence', 'plddt',
                   'rmsd_to_backbone', 'contacts', 'hotspot_contacts',
                   'site', 'site_prmsd', 'site_plddt']
      .filter((key) => metrics[key] !== undefined && metrics[key] !== null)
      .map((key) => `${key}=${metrics[key]}`).join(' ');
    lines.push(`>proteincad_job${job.id}_${design.name}${notes ? ` ${notes}` : ''}`);
    lines.push(metrics.sequence);
  }
  return lines.join('\n') + '\n';
}

/**
 * Did it work? The prediction was made from the sequence alone, knowing nothing
 * about the backbone, so how far it lands from that backbone is the measurement
 * that matters. Under 2 Å with a confidence above 80 is the usual bar.
 */
function foldVerdict(designs) {
  const scored = designs.map((d) => d.metrics || {})
    .filter((m) => Number.isFinite(m.rmsd_to_backbone));
  if (!scored.length) {
    const skipped = designs.map((d) => d.metrics || {}).find((m) => m.why);
    return skipped
      ? el('div.hint', null, `Sequences only — not folded: ${skipped.why}`)
      : null;
  }
  const best = scored.reduce((a, b) => (b.rmsd_to_backbone < a.rmsd_to_backbone ? b : a));
  const good = best.rmsd_to_backbone <= 2 && (best.plddt || 0) >= 80;
  return el('div.hint', {
    title: 'Every result carries a designed sequence. The highlighted ones were also '
      + 'folded: the sequence was predicted on its own, knowing nothing about the '
      + 'backbone, and what loads is that prediction. Coming back within 2 Å of the '
      + 'backbone, with a confidence above 80, is the usual bar for a design worth '
      + 'making. The rest are the backbone wearing their sequence.',
  }, `${good ? '✓' : '·'} ${scored.length} of ${designs.length} folded · best `
     + `${fixed(best.rmsd_to_backbone, 2)} Å from the backbone`
     + (Number.isFinite(best.plddt) ? `, pLDDT ${fixed(best.plddt, 0)}` : ''));
}

/**
 * What chose the sequences, and what it could see.
 *
 * A line of its own because it answers a question the fold line does not: the
 * fold line says whether a sequence returns to its backbone, and this says whether
 * the amino acids around a ligand were chosen with the ligand in view. The numbers
 * are the model's own confidence in what it chose -- not a fold check, and not an
 * affinity. The worker wrote every word of it; this only lays it out.
 */
function sequencerVerdict(designs) {
  const all = designs.map((d) => d.metrics || {});
  // DynamicMPNN first, because what there is to say about one of its designs is
  // which numbers are NOT here. A line with no figures on it, on purpose: a
  // confidence read off a model that reported none is the thing this is for.
  const dynamic = all.filter((m) => m.sequencer === 'dynamicmpnn');
  if (dynamic.length) {
    const first = dynamic[0];
    const states = first.states || (first.state_chains || []).length;
    return el('div.hint', {
      title: 'DynamicMPNN was shown each conformation as its own structure and returned one '
        + 'sequence for all of them. Its sampler reports no likelihood, so there is no score '
        + 'and no confidence on these designs and they are in the order they were sampled, '
        + 'not best first. Every number beside them came from another model: the preference '
        + 'figures are ProteinMPNN against each state, with the shuffled control. There is no '
        + 'seed argument either, so the same job run again gives different sequences.',
    }, `· DynamicMPNN · ${states} conformations, one sequence · no score of its own`
       + (first.checkpoint ? ` · ${first.checkpoint}` : ''));
  }
  const ran = all.filter((m) => m.sequencer === 'ligandmpnn');
  if (!ran.length) {
    // ProteinMPNN ran where LigandMPNN was wanted: said, because the sequence was
    // then chosen without seeing the thing the structure was built around.
    const said = all.find((m) => m.sequencer_note);
    return said ? el('div.hint.blocked', null, said.sequencer_note) : null;
  }
  const best = ran.reduce((a, b) => (b.mpnn_confidence > a.mpnn_confidence ? b : a));
  const seen = best.ligand_context ? `saw ${best.ligand_context}` : 'nothing bound to see';
  const parts = [`confidence ${fixed(best.mpnn_confidence, 2)}`];
  if (Number.isFinite(best.ligand_confidence)) {
    parts.push(`at the ligand ${fixed(best.ligand_confidence, 2)}`);
  }
  if (best.ligand_bound_residues) {
    parts.push(`${best.ligand_bound_residues} bonded to a ligand, kept as they were`);
  }
  return el('div.hint', {
    title: 'The confidence is the model\'s own in the sequence it chose, from 0 to 1, and the '
      + 'second figure is over the residues at the ligand. It is not a fold check and not '
      + 'an affinity, and it does not compare with ProteinMPNN\'s score. Residues bonded to a '
      + 'ligand -- a histidine on a haem iron -- are part of the ligand to this model and '
      + `keep what they had.${best.sequencer_note ? ` ${best.sequencer_note}.` : ''}`,
  }, `${best.ligand_context ? '✓' : '·'} LigandMPNN ${seen} · best ${parts.join(' · ')}`
     + (best.noise !== undefined && best.noise !== 0.1 ? ` · noise ${best.noise} Å` : ''));
}

/**
 * What the model's own numbers say about a batch of RFdiffusion3 designs.
 *
 * Its thresholds and its words: `flags` is written by the worker from upstream's
 * output reference, so there is one place that decides 0.4 alanine is too much.
 * A line here rather than in a tooltip because a design with a chain break in it
 * looks exactly like one without.
 */
function rfd3Verdict(designs) {
  const metrics = designs.map((d) => d.metrics || {}).filter((m) => m.source === 'rfdiffusion3');
  if (!metrics.length) return null;
  const clean = metrics.filter((m) => !(m.flags || []).length).length;
  const counts = new Map();
  for (const m of metrics) for (const flag of m.flags || []) {
    const kind = flag.replace(/[\d.]+%? ?/g, '').replace(/\(s\)|\(es\)/g, '').trim().slice(0, 44);
    counts.set(kind, (counts.get(kind) || 0) + 1);
  }
  const worst = [...counts].sort((a, b) => b[1] - a[1]).slice(0, 2)
    .map(([kind, n]) => `${kind} ×${n}`).join(', ');
  const motif = metrics.map((m) => m.insertion_rmsd).filter(Number.isFinite);
  return el('div.hint', {
    title: metrics.map((m, i) => `${i + 1}: ${(m.flags || []).join('; ') || 'nothing flagged'}`)
      .join('\n'),
  }, `${clean ? '✓' : '·'} ${clean} of ${metrics.length} with nothing flagged`
     + (motif.length ? ` · motif placed to ${fixed(Math.min(...motif), 2)} Å at best` : '')
     + (worst ? ` · ${worst}` : ''));
}

/**
 * The site half of a fold job's verdict, when it was asked for.
 *
 * A second line rather than more words on the first, because it answers a
 * different question: the fold line says the sequence returns to its backbone,
 * and this says whether the hole in the middle of it is a site. Read off
 * `site_reading`, which the worker wrote -- the thresholds are upstream's and
 * there is one place in this app that applies them.
 */
function foldSiteVerdict(job, designs) {
  const asked = job.scoring && job.scoring.site !== undefined;
  const metrics = designs.map((d) => d.metrics || {});
  const scored = metrics.filter((m) => Number.isFinite(m.site_prmsd));
  if (!scored.length) {
    const failed = metrics.find((m) => m.site_error);
    if (failed) {
      return el('div.hint.blocked', null, `Site not scored: ${failed.site_error}`);
    }
    return asked ? el('div.hint', null, 'Site scoring was asked for; no number came back.')
                 : null;
  }
  const best = scored.reduce((a, b) => (b.site_prmsd < a.site_prmsd ? b : a));
  return el('div.hint', {
    title: 'PLACER rebuilt the side chains at this site for every design and these are '
      + 'the ensembles it produced. prmsd is its own predicted deviation in angstroms: '
      + 'under 2 is trustworthy, up to 4 is acceptable when plddt is over 0.8, and above '
      + 'that the model is saying it does not know. The spread is the measurement, so the '
      + 'median is the number to compare designs on.',
  }, `${best.site_good ? '✓' : '·'} site ${best.site || ''} · best prmsd `
     + `${fixed(best.site_prmsd, 2)} Å of ${scored.length} scored`
     + (Number.isFinite(best.site_plddt) ? `, plddt ${fixed(best.site_plddt, 2)}` : ''));
}

/* ------------------------------------------------------- stage three: the site

   The question neither of the other two stages asks. A backbone is a shape and
   a sequence folds back to it -- and nothing so far has looked at a side chain,
   or at a ligand at all. This section is PLACER: pick a place in a structure,
   run it fifty times, and read how much the ensemble agrees with itself.      */

function placerSection(app) {
  const { number, sync } = boundNumbers(app);
  const status = el('div.hint');
  const site = el('div.row.tight');
  const verdictNote = el('div.hint');
  const run = el('div.row.tight');

  const protocol = el('select.rep-select.wide', {
    onchange: (event) => { app.updateDesign({ placerMode: event.target.value }); update(); },
  }, el('option', { value: 'pocket' }, 'side chains at a site'),
     el('option', { value: 'ligand' }, "a ligand's pose"));

  const residue = el('input.num.token', {
    type: 'text', placeholder: 'A-149',
    onchange: (event) => app.updateDesign({ placerResidue: event.target.value.trim() }),
    onkeydown: (event) => event.stopPropagation(),
  });

  // A menu rather than a box, because the ligand has to be one that is already
  // in the coordinates and nobody reads a HETATM record to find out which.
  const ligand = el('select.rep-select.wide', {
    onchange: (event) => app.updateDesign({ placerLigand: event.target.value }),
  });

  const fromSelection = el('button.btn.small', {
    title: 'Use the residue you have selected as the centre of the site',
    onclick: () => {
      const found = app.siteFromSelection();
      if (!found) {
        app.emit('error', 'Select a residue first — click one in the viewport, or write '
          + 'its id as chain-number.');
        return;
      }
      app.updateDesign({ placerResidue: found });
      update();
    },
  }, 'from selection');

  const scoreScene = el('button.btn.small', {
    title: 'Run PLACER on the active structure as it is on screen',
    onclick: async () => {
      try { await app.scoreSceneSite(); } catch (e) { app.emit('error', e.message); }
    },
  }, 'Score the site');

  const node = section('Score a site',
    el('div.hint', null,
      'A backbone that folds is a shape. Whether the hole in it holds anything is a '
      + 'different question, and this is the one that answers it: PLACER rebuilds the '
      + 'side chains around a place you pick — or the pose of a ligand already in the '
      + 'file — many times over, and the spread of that ensemble is the measurement.'),
    el('div.row.tight', null, el('span.muted', null, 'protocol'), protocol),
    site,
    el('div.row.tight', null,
      el('span.muted', {
        title: 'How many models make the ensemble. Fifty is enough to judge side chains; '
          + 'a ligand pose wants fifty to a hundred. A model is a second or two on a GPU.',
      }, 'models'),
      number('placerSamples', { min: 1, max: 400, step: 10 }),
      el('span.muted', {
        title: 'How many of the best come back as structures to look at. The statistics '
          + 'are over the whole ensemble whatever this is.',
      }, 'keep'),
      number('placerKeep', { min: 1, max: 32, step: 1 })
    ),
    run,
    status,
    verdictNote
  );

  function update() {
    sync();
    const mode = app.design.placerMode;

    clear(site);
    if (mode === 'ligand') {
      const found = app.ligandsInScene();
      clear(ligand);
      if (!found.length) {
        ligand.appendChild(el('option', { value: '' }, 'no ligand in this structure'));
        ligand.disabled = true;
      } else {
        ligand.disabled = false;
        for (const entry of found) {
          ligand.appendChild(el('option', { value: entry.id },
                                `${entry.name} ${entry.chain}${entry.seq} · ${entry.atoms} atoms`));
        }
        // Keep a choice that is still in the scene; otherwise take the biggest,
        // which is what the list is sorted by.
        const keep = found.some((e) => e.id === app.design.placerLigand)
          ? app.design.placerLigand : found[0].id;
        if (keep !== app.design.placerLigand) app.updateDesign({ placerLigand: keep });
        ligand.value = keep;
      }
      site.append(el('span.muted', null, 'ligand'), ligand);
    } else {
      residue.value = app.design.placerResidue || '';
      site.append(el('span.muted', {
        title: 'The residue to crop around, as chain-number. PLACER sees about 600 atoms '
          + 'of its surroundings and nothing beyond that, which is why it is fast and why '
          + 'this has to be said.',
      }, 'residue'), residue, fromSelection);
    }

    clear(run);
    run.append(scoreScene);

    // What this says depends on three things that are all ordinary states, so
    // each gets its own sentence rather than one message covering all of them.
    if (app.placerAuth || !app.placerCatalogue) {
      status.textContent = app.placerAuth
        ? 'Sign in to score a site — PLACER runs on the hosted GPU, and an account is '
          + 'what the GPU time is counted against. Anyone can make one.'
        : 'This server does not offer site scoring. Restart it: python3 -m proteincad';
      scoreScene.disabled = true;
      verdictNote.textContent = '';
      return;
    }
    scoreScene.disabled = false;
    const thresholds = app.placerCatalogue.thresholds || {};
    if (mode === 'ligand') {
      status.textContent = app.ligandsInScene().length
        ? 'The ligand is taken out, put back and scored, with everything else held where '
          + 'it is.'
        : 'PLACER cannot dock a molecule that is not already in the coordinates — there is '
          + 'no SMILES input. For an empty pocket, score the side chains instead.';
    } else {
      status.textContent = app.design.placerResidue
        ? `The side chains around ${app.design.placerResidue} are rebuilt `
          + `${app.design.placerSamples} times.`
        : 'Pick a residue at the centre of the site — click one and press "from '
          + 'selection".';
    }
    verdictNote.textContent = 'prmsd is the model’s own predicted deviation, in '
      + `angstroms: under ${thresholds.good_prmsd ?? 2} is trustworthy, up to `
      + `${thresholds.fair_prmsd ?? 4} is acceptable when plddt is above `
      + `${thresholds.good_plddt ?? 0.8}, and above that it is saying it does not know.`;
  }

  app.on('design', update);
  app.on('selection', update);
  app.on('structures', update);
  app.loadPlacerCatalogue();
  update();
  return node;
}

/**
 * Is it a site? The ensemble, read the way upstream say to read it.
 *
 * The same shape as `foldVerdict` above and deliberately so: these are the two
 * numbers a design is judged on, and they should look like siblings. The
 * reading itself comes from the worker -- `placer_verdict` in colab_worker.py
 * -- rather than being computed again here, because a second opinion about what
 * prmsd 2.1 means is how two halves of one app disagree about whether a design
 * worked.
 */
function placerVerdict(designs) {
  const scored = designs.map((d) => d.metrics || {})
    .filter((m) => Number.isFinite(m.prmsd));
  if (!scored.length) {
    const placeholder = designs.map((d) => d.metrics || {}).find((m) => m.placeholder);
    return placeholder
      ? el('div.hint', null, `No scores: ${placeholder.note || 'placeholder run'}`)
      : null;
  }
  const best = scored.reduce((a, b) => (b.prmsd < a.prmsd ? b : a));
  // `reading` and `good` are the worker's own verdict, carried on every model
  // of the ensemble. Fall back to the number alone on a result from an older
  // worker that did not send one.
  const reading = best.reading || `best prmsd ${fixed(best.prmsd, 2)} Å`;
  const share = Number.isFinite(best.confident)
    ? ` · ${Math.round(best.confident * 100)}% of the ensemble under 2 Å` : '';
  return el('div.hint', {
    title: 'Every model here is one prediction of the same site. The spread across them '
      + 'is the measurement: a site whose side chains come back the same way every time '
      + 'is determined, and one whose rotamers scatter is not, however good the fold '
      + 'check was. prmsd is in the B-factor column of each model, per atom.',
  }, `${best.good ? '✓' : '·'} ${best.site ? `${best.site}: ` : ''}${reading}`
     + `${share}`);
}

/* ------------------------------------------------------------------- jobs */

function jobsSection(app) {
  /**
   * Pressed before stage two could run. Say what is missing -- where the
   * cursor is, not only under the row -- and start fetching it.
   *
   * It does not then run the fold. Eight gigabytes takes a minute or two and a
   * job that started itself after an unattended wait is not something anybody
   * asked for; the button is still there when the weights are.
   */
  const fetchWhatFoldNeeds = async (blockers) => {
    const missing = blockers.filter((b) => b.kind === 'model');
    const ready = app.machine && app.machine.state === 'ready';
    if (!missing.length || !ready) {
      app.emit('error', blockedBecause(app, 'fold'));
      return;
    }
    const names = missing.map((b) => b.label).join(' and ');
    app.emit('error', `Stage two needs ${names}. Fetching now — the GPU machine `
      + 'section shows it arriving, then press this again.');
    for (const model of missing) {
      try { await app.downloadModel(model.id); } catch (e) { app.emit('error', e.message); }
    }
  };

  const list = el('div.measure-list');
  const node = section('Jobs', list);

  const update = () => {
    clear(list);
    // Asked once per redraw rather than once per design: it is the same answer
    // for every button on the page.
    const foldBlocked = blockedBecause(app, 'fold');
    if (!app.jobs.length) {
      list.appendChild(el('div.hint', null, 'No jobs yet.'));
      return;
    }
    for (const job of app.jobs) {
      const done = job.status === 'done';
      const running = job.status === 'running' || job.status === 'queued';
      const designs = job.designs || [];
      const sequences = el('pre.spec.wrap', { hidden: true });
      const command = el('pre.spec.wrap', { hidden: true });
      list.appendChild(el('div.job', null,
        el('div.row.tight', null,
          el('span.job-mark', { class: job.status }, STATUS_MARK[job.status] || '·'),
          el('span.mono', null, `#${job.id}`),
          el('span.muted', null, job.model || ''),
          job.mode && job.mode !== 'binder' && job.kind !== 'fold' && job.kind !== 'predict'
            ? el('span.muted', null, job.mode) : null,
          // Where a sequence job came from, so a pair of jobs reads as one
          // design taken through two stages rather than as two unrelated runs.
          job.kind === 'fold'
            ? el('span.muted', null, foldSource(job))
            : null,
          // Same reason as the line above: a score and the design it scores
          // are one piece of work across two jobs, and without this they read
          // as two unrelated runs.
          job.kind === 'placer'
            ? el('span.muted', null, job.source && job.source.job
              ? `site of #${job.source.job}`
              : `site of ${(job.source && job.source.file) || 'the scene'}`)
            : null,
          job.kind === 'predict'
            ? el('span.muted', null, job.source && job.source.job
              ? `complex of #${job.source.job}`
              : `complex of ${(job.source && job.source.file) || 'the scene'}`)
            : null,
          el('span.chain-meta', null,
            running ? `${job.progress || 0}/${job.total || '?'}`
              : done ? `${designs.length} ${RESULT_WORD[job.kind] || 'designs'}` : job.status)
        ),
        // What the model is doing right now. A run spends its first minute
        // loading weights and several more on each design, so "0/4" on its own
        // is indistinguishable from a hang.
        running && job.stage ? el('div.hint', null, job.stage) : null,
        // Runner failures carry the model's own output; keep the line breaks.
        job.error ? el('pre.job-error', { title: job.error }, job.error) : null,
        done && designs.length
          ? el('div.row.tight', null,
            el('span.muted', { title: 'Load into the scene, already on the target' }, 'show'),
            ...designs.slice(0, 12).map((design, index) => el('button.btn.small', {
              // A folded result is a prediction of what the sequence does; an
              // unfolded one is the same backbone wearing a different sequence.
              // They are the same button and not the same thing, so say which.
              class: (design.metrics || {}).folded ? 'go' : null,
              title: `${design.name}${design.metrics ? ` · ${describeMetrics(design.metrics)}` : ''}`,
              onclick: async () => {
                try { await app.loadDesign(job.id, index); } catch (e) { app.emit('error', e.message); }
              },
            }, `${index + 1}`)),
            el('button.btn.small', {
              title: 'Load every design from this job',
              onclick: async () => {
                for (let i = 0; i < designs.length; i++) {
                  try { await app.loadDesign(job.id, i); } catch { /* keep going */ }
                }
              },
            }, 'all')
          )
          : null,
        // Stage two, on whichever backbone is worth taking further. Offered per
        // design rather than per job because they are not equally good, and the
        // folding is slow enough that choosing matters.
        done && designs.length && (job.kind === 'binder' || job.kind === 'dock')
          ? el('div.row.tight', null,
            el('span.muted', {
              title: job.kind === 'dock'
                ? 'Design the residues in the new interface, hold the rest, and give every copy '
                  + 'of a protein the same sequence. Settings are in "Sequence and fold".'
                : 'Design a sequence for this backbone and fold it to see whether it '
                + 'holds the shape. Settings are in "Sequence and fold" above.',
            }, 'sequence'),
            // Stage two needs different weights from stage one -- ProteinMPNN
            // and ESMFold rather than RFdiffusion -- so it asks the question
            // separately. Telling somebody to download ESMFold before they
            // have drawn a backbone would be asking for eight gigabytes they
            // might never use.
            // Never disabled. Stage two needs weights stage one did not, and a
            // backbone is usually finished before anybody has fetched eight and
            // a half gigabytes of folding model -- so the first press of this
            // button lands, by far most often, on a missing download. Greying
            // it out answers that with nothing at all: the reason is in a hint
            // below the row and in a tooltip, and neither is where the cursor
            // is. Pressing it now either runs stage two or says what is missing
            // and goes and gets it.
            ...designs.slice(0, 12).map((design, index) => el('button.btn.small', {
              title: foldBlocked || (`Design ${app.design.numSeqs} sequences for `
                + `${design.name}, folding the best ${app.design.foldTop}`),
              onclick: async () => {
                const blockers = app.runBlockers('fold');
                if (blockers.length) return fetchWhatFoldNeeds(blockers);
                try { await app.foldDesign(job.id, index); } catch (e) { app.emit('error', e.message); }
              },
            }, `${index + 1}`))
          )
          : null,
        done && designs.length && (job.kind === 'binder' || job.kind === 'dock') && foldBlocked
          ? el('div.hint.blocked', null, foldBlocked)
          : null,
        done && job.kind === 'binder' ? rfd3Verdict(designs) : null,
        done && job.kind === 'fold' ? foldVerdict(designs) : null,
        done && job.kind === 'fold' ? sequencerVerdict(designs) : null,
        // Beside it rather than inside it: two stages ran, so two readings.
        done && job.kind === 'fold' ? foldSiteVerdict(job, designs) : null,
        // Stage three, offered on a sequenced design and on nothing else.
        //
        // Not on a backbone job, and that is the whole point of the condition:
        // a backbone is poly-glycine, PLACER predicts side chains, and the
        // server refuses the job with that reason. A button that is always
        // refused is worse than no button -- so it appears exactly where it
        // can work, which is on the output of stage two.
        done && designs.length && job.kind === 'fold'
          ? el('div.row.tight', null,
            el('span.muted', {
              title: 'Rebuild the side chains around the site in this design, many times '
                + 'over, and report whether they agree. Pick the site in "Score a site" '
                + 'above.',
            }, 'score site'),
            ...designs.slice(0, 12).map((design, index) => el('button.btn.small', {
              title: siteReady(app)
                || `Run PLACER ${app.design.placerSamples} times on ${design.name}`,
              onclick: async () => {
                const why = siteReady(app);
                if (why) return app.emit('error', why);
                try {
                  await app.scoreDesignSite(job.id, index);
                } catch (e) { app.emit('error', e.message); }
              },
            }, `${index + 1}`))
          )
          : null,
        done && designs.length && job.kind === 'fold' && siteReady(app)
          ? el('div.hint.blocked', null, siteReady(app))
          : null,
        done && job.kind === 'placer' ? placerVerdict(designs) : null,
        // Whether the two go together, offered where there is a sequence to
        // predict: on stage two's output, and on a design from an engine that
        // writes one. A bare backbone is refused by the server with that reason.
        done && designs.length && (job.kind === 'fold'
          || (job.kind === 'binder' && designs.some((d) => (d.metrics || {}).sequence)))
          ? el('div.row.tight', null,
            el('span.muted', {
              title: 'Predict this design together with the target it was made for, with '
                + 'Boltz-1. Settings are in "Predict a complex" above.',
            }, 'predict'),
            ...designs.slice(0, 12).map((design, index) => el('button.btn.small', {
              title: predictReady(app) || `Predict ${design.name} with its target`,
              onclick: async () => {
                const why = predictReady(app);
                if (why) return app.emit('error', why);
                try { await app.predictDesign(job.id, index); } catch (e) { app.emit('error', e.message); }
              },
            }, `${index + 1}`)))
          : null,
        done && job.kind === 'predict' ? predictVerdict(designs) : null,
        done && job.kind === 'dock' ? dockVerdict(designs) : null,
        done && job.kind === 'fold' && designs.some((d) => (d.metrics || {}).sequence)
          ? el('div.row.tight', null,
            el('button.btn.small', {
              title: 'The designed sequences, ready to paste',
              onclick: () => {
                sequences.hidden = !sequences.hidden;
                if (!sequences.hidden) sequences.textContent = toFasta(job, designs);
              },
            }, 'Sequences'),
            el('button.btn.small', {
              title: 'Save them as a FASTA file',
              onclick: () => downloadText(`proteincad-job-${job.id}.fasta`, toFasta(job, designs)),
            }, 'FASTA')
          )
          : null,
        sequences,
        // The command the model was run with. With the whole of RFdiffusion's
        // configuration settable, this is the only way to tell a setting that
        // was applied from one an endpoint running older code never heard of —
        // and it is the thing to paste when asking anyone else what went wrong.
        job.command
          ? el('div.row.tight', null, el('button.btn.small', {
            title: 'The exact run_inference.py command this job ran',
            onclick: () => {
              command.hidden = !command.hidden;
              if (!command.hidden) command.textContent = job.command;
            },
          }, 'Command'))
          : null,
        command,
        running
          ? el('div.row.tight', null,
            el('button.btn.small', { onclick: () => app.cancelJob(job.id) }, 'Cancel'))
          : null
      ));
    }
  };

  app.on('design', update);
  app.on('machine', update);
  app.followJobs();
  update();
  return node;
}

function describeMetrics(metrics) {
  return Object.entries(metrics)
    // The sequence is a hundred characters and has its own view; in a tooltip
    // it would push everything else off the end.
    .filter(([key]) => key !== 'sequence')
    .map(([key, value]) => `${key} ${typeof value === 'number' ? fixed(value, 2) : value}`)
    .join(' · ');
}
