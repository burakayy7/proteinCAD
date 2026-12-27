// The Agent panel: say what you want built, watch it get built, download it.
//
// Three things on screen, in this order, because that is the order they
// matter in:
//
//     the transcript   what the agent said, what it called, what came back
//     the gate         the one thing that stops and waits for a person
//     the artifacts    PDB files, with Download and Open beside them
//
// The panel owns no state. Everything it draws comes off `app.agent`, which is
// a view of a campaign directory on the server -- so closing this tab, or the
// browser, does not interrupt anything, and reopening it picks the campaign up
// where it is rather than where it was left.

import { el, clear } from './dom.js';
import * as api from '../api.js';
import * as auth from '../auth.js';

// A tool call is the interesting line in the transcript, so each kind gets a
// mark. Money is the one worth making unmissable.
const COST_MARK = { gpu: '$', long: '⏱', cpu: '◷', none: '·' };

const STATUS_WORD = {
  idle: 'ready',
  thinking: 'thinking',
  running: 'working',
  blocked: 'waiting for you',
  failed: 'stopped',
  cancelled: 'stopped',
};

// The three limits, in the order both agents check them, so the panel names
// the same one the agent stopped on.
const LIMITS = [['turns', 'turns'], ['tool_calls', 'tool calls'],
                ['gpu_jobs', 'GPU jobs']];

// What to offer when one of them is used up: enough to get somewhere, little
// enough that nobody is surprised by it. Only the limit that ran out is
// raised -- handing GPU jobs to a campaign that ran out of turns is spending
// money to answer a question nobody asked.
const MORE = {
  turns: { by: { turns: 20 }, say: '+20 turns' },
  tool_calls: { by: { tool_calls: 100 }, say: '+100 tool calls' },
  gpu_jobs: { by: { gpu_jobs: 2 }, say: '+2 GPU jobs' },
};

/**
 * The limit a blocked campaign ran out of, or null if it stopped for anything
 * else -- an approval, a truncated reply, a provider refusal.
 *
 * Read off the numbers, not off the sentence in `campaign.error`. The two
 * agents word that sentence differently ("used its 40 model turns" on the
 * server, "used its model turns budget (40 of 40)" in the browser) and both
 * clear it the moment anybody says anything to the campaign -- so a control
 * that appears only while a regex matches that prose is a control that
 * disappears exactly when somebody types "carry on".
 *
 * Exported because Bob offers the same button in the viewport, and which
 * limit ran out and what to add to it must not be decided twice.
 */
export function budgetStop(campaign) {
  if (!campaign || campaign.status !== 'blocked' || campaign.pending) return null;
  const spent = campaign.spent || {};
  const budget = campaign.budget || {};
  for (const [key, label] of LIMITS) {
    const limit = Number(budget[key] || 0);
    if (limit && Number(spent[key] || 0) >= limit) {
      return { key, label, limit, ...MORE[key] };
    }
  }
  return null;
}

/**
 * Where a campaign's copies are, for the sentences that say what a delete
 * removes. The in-page agent keeps them in this browser, and with the account
 * as well once somebody is signed in; a local server keeps them on its disk.
 */
export function copiesOf(app) {
  if (app.agent.where !== 'browser') return 'the server';
  const sync = (app.agent.status && app.agent.status.sync) || {};
  return sync.enabled && !sync.unavailable ? 'this browser and your account' : 'this browser';
}

export function createAgent(app, container) {
  container.append(providerSection(app), keySection(app), keptSection(app),
                   handOverSection(app),
                   cloudSection(app), setupSection(app), promptSection(app),
                   campaignSection(app), gateSection(app), transcriptSection(app),
                   artifactSection(app), workspaceSection(app), historySection(app));
  app.loadAgent();
  app.loadCloud();
}

/* --------------------------------------------------------------- the key */

/**
 * Where a visitor gives the agent their own API key.
 *
 * Only shown when the loop is running in this page, which on the hosted site
 * is always. The key is the one thing proteinCAD cannot provide out here: the
 * model costs money per turn, and a site that paid for every visitor's
 * campaigns would be paying for an unbounded number of them.
 *
 * Four things this must be honest about, because all four are the kind of
 * detail that gets glossed over and then surprises somebody:
 *
 *   - where the key is used. Only by this page, to call the provider, as a
 *     header. No proteinCAD server sits between the page and the provider.
 *   - where it rests. This tab by default. This browser if asked. And, when
 *     signed in to a deployment that can, the account: stored on the server,
 *     encrypted, so any laptop that signs in can use it. The first two are not
 *     encrypted, because an origin-scoped store is the boundary and pretending
 *     otherwise would be worse than saying so.
 *   - that the third one is a change. Until 19 December 2026 this site held no
 *     key at all, and the panel said so. It now holds one if asked, so the
 *     panel says that instead, and only when it is true of what was chosen.
 *   - what it will cost. Nobody should find that out from an invoice.
 */
function keySection(app) {
  const note = el('div.hint');
  const box = el('input.text-input.wide', {
    type: 'password',
    placeholder: 'sk-…',
    autocomplete: 'off',
    spellcheck: false,
  });
  const keep = el('input', { type: 'checkbox' });
  const keepLabel = el('span.hint', null, 'Keep it in this browser, not just this tab');
  const verdict = el('div.hint');
  const loaded = el('div.hint.mono');
  const accountNote = el('div.hint');

  // Whether the checkbox is currently about the account. Remembered so that a
  // redraw does not undo what the person ticked, and so that the box starts
  // ticked exactly once: when the account first becomes something it can offer.
  let aboutAccount = false;

  const save = el('button.btn.small.go', {
    onclick: async () => {
      const keys = await import('../agent/key.js');
      const provider = providerOf(app);
      const typed = box.value;
      const wrong = keys.looksRight(provider, typed);
      if (wrong) {
        verdict.textContent = wrong;
        verdict.className = 'sel-error';
        return;
      }
      const where = aboutAccount
        ? (keep.checked ? keys.ACCOUNT : keys.SESSION)
        : (keep.checked ? keys.DEVICE : keys.SESSION);
      verdict.textContent = where === keys.ACCOUNT ? 'Keeping it with your account…' : 'Saving…';
      verdict.className = 'hint';
      const kept = await keys.saveKey(provider, typed, where);
      box.value = '';
      verdict.textContent = kept.problem || 'Saved. Testing it…';
      verdict.className = kept.problem ? 'sel-error' : 'hint';
      try {
        const checked = await app.checkAgent();
        const result = checked.ok
          ? 'That key works.'
          : (checked.why || 'the provider did not accept that key');
        // The save problem outranks the test: a working key that was not kept
        // where it was asked to be is the thing that would be found out later.
        verdict.textContent = kept.problem ? `${kept.problem} ${result}` : result;
        verdict.className = kept.problem || !checked.ok ? 'sel-error' : 'hint good';
      } catch (error) {
        verdict.textContent = kept.problem ? `${kept.problem} ${error.message}` : error.message;
        verdict.className = 'sel-error';
      }
      draw();
    },
  }, 'Save key');

  const move = el('button.btn.small', {
    hidden: true,
    onclick: async () => {
      const keys = await import('../agent/key.js');
      verdict.textContent = 'Moving it to your account…';
      verdict.className = 'hint';
      const kept = await keys.promote(providerOf(app));
      verdict.textContent = kept.problem
        || 'Done. It is kept with your account now, and gone from this device.';
      verdict.className = kept.problem ? 'sel-error' : 'hint good';
      await app.loadAgent();
      draw();
    },
  }, 'Move this key to my account');

  const forget = el('button.btn.small', {
    onclick: async () => {
      const keys = await import('../agent/key.js');
      const provider = providerOf(app);
      const held = keys.accountState().saved[provider] !== undefined;
      const done = await keys.forgetKey(provider);
      verdict.textContent = done.problem
        || (held ? 'Removed from your account and from this device.'
          : 'Forgotten on this device.');
      verdict.className = done.problem ? 'sel-error' : 'hint';
      await app.loadAgent();
      draw();
    },
  }, 'Forget it');

  const node = section('Your API key', note,
                       el('div.row.tight', null, box, save, forget),
                       el('label.row.tight', null, keep, keepLabel),
                       accountNote, el('div.row.tight', null, move), loaded, verdict);

  function providerOf(current) {
    const status = current.agent.status;
    return (status && status.provider && status.provider.provider) || 'openai';
  }

  // Whose key the box was last showing, so that one provider's "that key works"
  // is not still on screen under the other's name.
  let shownFor = '';

  const draw = () => {
    const status = app.agent.status;
    // Only the in-page agent needs one. A local server reads its key from a
    // file, and offering a box that did nothing would be worse than nothing.
    node.hidden = !(status && app.agent.where === 'browser');
    if (node.hidden) return;

    const provider = providerOf(app);
    // A list, matching the server's shape. Looked up by `id` rather than
    // indexed, so this reads the same payload either agent sends.
    const providers = (status && status.providers) || [];
    const where = providers.find((entry) => entry.id === provider) || {};
    const key = (status && status.key) || {};
    if (provider !== shownFor) {
      shownFor = provider;
      box.value = '';
      verdict.textContent = '';
    }
    node.querySelector('h3').textContent = where.label
      ? `Your ${where.label} API key` : 'Your API key';

    const account = key.account || { attached: false, loaded: false, problem: '', saved: {} };
    const usable = account.attached && account.loaded;

    clear(note);
    note.append(
      el('span', null, `The agent runs in this page and calls ${where.label || provider} `
        + 'directly with your key, so the model\u2019s provider sees what you ask and proteinCAD '
        + 'does not sit in between. '),
      where.keys
        ? el('a', { href: `https://${where.keys}`, target: '_blank', rel: 'noopener' },
             `Make one at ${where.keys}`)
        : el('span'),
      el('span', null, '. You pay that bill; a campaign is typically cents to a '
        + 'few dollars, and the budget on each one is what bounds it.'),
      provider === 'anthropic'
        ? el('span', null, ' It draws on your Anthropic API credits: a claude.ai '
          + 'subscription on its own does not pay for API calls.')
        : el('span'));

    // The checkbox is about the account when there is one to offer, and about
    // this browser otherwise. Its meaning and its starting state change
    // together, once, when that changes -- never on an ordinary redraw.
    if (usable !== aboutAccount || !keepLabel.dataset.set) {
      aboutAccount = usable;
      keepLabel.dataset.set = '1';
      keep.checked = usable;
      keepLabel.textContent = usable
        ? 'Keep it with my account, so any laptop I sign in on can use it'
        : 'Keep it in this browser, not just this tab';
    }

    clear(accountNote);
    if (usable) {
      accountNote.className = 'hint';
      accountNote.textContent = 'Kept with your account means proteinCAD stores this key, '
        + 'encrypted, and gives it back to you — and only you — when you sign in. It is not '
        + 'in any campaign, job or log. Untick the box to hold it for this tab only instead.';
    } else if (account.attached && account.problem) {
      accountNote.className = 'sel-error';
      accountNote.textContent = `Your account could not be reached for keys: ${account.problem} `
        + 'Until it can, keys stay on this device.';
    } else {
      accountNote.className = 'hint';
      accountNote.textContent = api.guarded()
        ? 'Sign in to keep a key with your account and use it from any laptop.'
        : '';
    }
    accountNote.hidden = !accountNote.textContent;
    move.hidden = !key.account || !key.account.movable;

    const saved = account.saved && account.saved[provider];
    const when = saved
      ? ` since ${new Date(saved * 1000).toLocaleDateString(undefined,
        { day: 'numeric', month: 'short', year: 'numeric' })}` : '';
    loaded.textContent = key.present
      ? `Loaded: ${key.fingerprint} — kept ${key.where === 'account'
        ? `with your account${when}`
        : key.where === 'device' ? 'in this browser' : 'for this tab only'}.`
      : 'No key yet.';
    forget.hidden = !key.present;
    box.placeholder = provider === 'anthropic' ? 'sk-ant-…' : 'sk-…';
  };

  app.on('agent', draw);
  draw();
  return node;
}

/* ------------------------------------------------------- handing the token over */

/**
 * The other half of the paste, on the deployment that has the GPU.
 *
 * Shown only on the hosted copy, where the agent cannot run but a sign-in
 * exists. Without it the instruction is "open the developer console and read
 * sessionStorage", which is a thing nobody should be asked to do to use a
 * feature.
 */
function handOverSection(app) {
  const note = el('div.hint');
  const done = el('div.hint');
  const copy = el('button.btn.small.go', {
    onclick: async () => {
      done.className = 'hint';
      try {
        const token = auth.refreshToken();
        if (!token) throw new Error('Sign in first, then press this again.');
        await navigator.clipboard.writeText(token);
        done.textContent = 'Copied. Paste it into the GPU box in your local proteinCAD.';
        done.className = 'hint good';
      } catch (error) {
        done.textContent = error.message;
        done.className = 'sel-error';
      }
    },
  }, 'Copy token for the local agent');

  const node = section('Run the agent on your own machine', note,
                       el('div.row.tight', null, copy), done);

  const draw = () => {
    // Shown on the hosted copy, where the agent now runs in the page but two
    // things still need a machine: PyRosetta, so a rotational landscape can
    // be an energy rather than a packing score, and a campaign that carries
    // on with the tab shut.
    node.hidden = !api.guarded();
    if (node.hidden) return;
    const inside = auth.signedIn();
    // The token is for borrowing this deployment's GPU. Where the GPU is not this
    // account's, handing it across would only carry the refusal to another machine.
    const shut = Boolean(app.quota && app.quota.closed);
    copy.hidden = !inside || shut;
    if (shut) {
      note.textContent = 'The agent here runs in this tab. Running it on your own machine '
        + 'instead adds PyRosetta scoring, campaigns that continue with the browser closed, '
        + 'and your own GPU for designs, which is how to run them while proteinCAD\u2019s '
        + 'GPUs are not open to the public: it is open source, python3 -m proteincad.';
      return;
    }
    note.textContent = inside
      ? 'The agent here runs in this tab. Running it on your own machine instead adds '
        + 'PyRosetta scoring and campaigns that continue with the browser closed. Copy '
        + 'this sign-in so that copy can use this deployment’s GPU.'
      : 'Running the agent on your own machine adds PyRosetta scoring and campaigns that '
        + 'continue with the browser closed. Sign in here first, then copy the token '
        + 'across so it can use this deployment’s GPU.';
  };

  app.on('agent', draw);
  app.on('design', draw);                // where the quota, and so "closed", arrives
  auth.onChange(draw);
  draw();
  return node;
}

/* -------------------------------------------------------------------- kept */

function megabytes(bytes) {
  // Kilobytes below a megabyte: a campaign that has only just begun is a few KB,
  // and "0.0 MB of 5.0 GB" read as though nothing had been saved at all.
  if (bytes < 1024 * 1024) return `${Math.max(bytes ? 1 : 0, Math.round(bytes / 1024))} KB`;
  const value = bytes / (1024 * 1024);
  return value >= 1000 ? `${(value / 1024).toFixed(1)} GB`
    : value >= 10 ? `${Math.round(value)} MB` : `${value.toFixed(1)} MB`;
}

/**
 * Whether the campaigns on this screen are also kept with the account.
 *
 * One line, and only a line: it is the answer to "will I lose this if I close
 * the tab", which is the question that sent people looking for it. It is loud
 * only when the answer is "yes, you might" -- a save that failed, or nobody
 * signed in.
 */
function keptSection(app) {
  const line = el('div.hint.muted');
  const trouble = el('div.sel-error');
  const node = section('Your work', line, trouble);

  const draw = () => {
    const status = app.agent.status;
    node.hidden = !(status && app.agent.where === 'browser');
    if (node.hidden) return;
    const sync = status.sync || {};
    clear(trouble);
    if (sync.unavailable) {
      line.textContent = 'This deployment does not keep campaigns with accounts yet, so they '
        + 'stay in this browser only. Download any result you want to keep.';
      return;
    }
    if (!sync.enabled) {
      line.textContent = auth.signedIn()
        ? 'Reaching your account… campaigns stay in this browser until it answers.'
        : 'Signed out: campaigns stay in this browser only, and clearing its data would '
          + 'lose them. Sign in and they are kept with your account, so any laptop can '
          + 'carry on with them.';
      return;
    }
    const used = sync.usage && sync.usage.limit
      ? ` · ${megabytes(sync.usage.bytes)} of ${megabytes(sync.usage.limit)}` : '';
    const busy = sync.saving ? ' · saving…' : sync.waiting ? ' · changes waiting to be saved' : '';
    line.textContent = `Kept with your account${used}${busy}. Sign in on another laptop and `
      + 'they are there. What you ask and what the agent answers is stored in your proteinCAD '
      + 'account; your API key is stored separately, sealed, and never in a campaign.';
    trouble.textContent = sync.problem || '';
  };
  app.on('agent', draw);
  auth.onChange(draw);
  draw();
  return node;
}

function section(title, ...children) {
  return el('div.section', null, el('h3', null, title), ...children);
}

/* ---------------------------------------------------------------- provider */

// The model last used with each provider, so switching to the other and back
// returns to it rather than to the default.
const LAST_MODEL = 'proteincad.agent.lastModel.';

function recallModel(provider) {
  try {
    return window.localStorage.getItem(LAST_MODEL + provider) || '';
  } catch {
    return '';
  }
}

function keepModel(provider, model) {
  try {
    window.localStorage.setItem(LAST_MODEL + provider, model);
  } catch {
    // Not remembering is not worth failing on.
  }
}

/**
 * Which model is driving this, and a button to prove it answers.
 *
 * Always on screen, in every state, which is the point. It used to live inside
 * the setup section, so it disappeared the moment a key was found -- leaving no
 * way to re-test a connection that had started failing, and no way to see which
 * model was being paid for. A status line that is only there while things are
 * broken is not a status line.
 */
function providerSection(app) {
  const line = el('div.hint.mono');
  const verdict = el('div.hint');
  // A menu of what this key can actually use, rather than a box to guess a
  // model name into. It is empty until something has asked the provider, so
  // it starts as just the configured model and fills in after a test.
  const picker = el('select.rep-select.wide', {
    title: 'Which model drives the agent',
    onchange: async () => {
      const wanted = picker.value;
      verdict.textContent = `switching to ${wanted}…`;
      verdict.className = 'hint';
      try {
        await app.setAgentModel(wanted);
        verdict.textContent = `now using ${wanted}.`;
        verdict.className = 'hint good';
      } catch (error) {
        verdict.textContent = error.message;
        verdict.className = 'sel-error';
        draw();
      }
    },
  });
  // Any id, whatever it is called and whenever it shipped. The menu is a
  // convenience and will always be behind: a model released this morning is
  // usable this morning, and having to wait for a list to be updated before
  // you can type its name is the whole problem in a different shape.
  const typed = el('input.wide.mono', {
    type: 'text', placeholder: 'or type a model id',
    title: 'Use any model id, including one too new to be in the list',
    // The panel binds single keys as shortcuts; a text box must keep its own.
    onkeydown: (event) => {
      event.stopPropagation();
      if (event.key === 'Enter') useTyped();
    },
  });
  const useTyped = async () => {
    const wanted = typed.value.trim();
    if (!wanted) return;
    verdict.textContent = `switching to ${wanted}…`;
    verdict.className = 'hint';
    try {
      await app.setAgentModel(wanted);
      typed.value = '';
      verdict.textContent = `now using ${wanted}.`;
      verdict.className = 'hint good';
    } catch (error) {
      verdict.textContent = error.message;
      verdict.className = 'sel-error';
    }
  };
  const useButton = el('button.btn.small.ghost', { onclick: useTyped }, 'Use');
  const effort = el('select.rep-select.wide', {
    title: 'How hard the model thinks per turn. Higher is slower and costs more.',
    onchange: async () => {
      const wanted = effort.value;
      verdict.textContent = `setting effort to ${wanted}…`;
      verdict.className = 'hint';
      try {
        await app.setAgentEffort(wanted);
        verdict.textContent = `effort is ${wanted}.`;
        verdict.className = 'hint good';
      } catch (error) {
        verdict.textContent = error.message;
        verdict.className = 'sel-error';
        draw();
      }
    },
  });

  const pickRow = el('div.row.tight', null, el('span.muted.opt', null, 'Model'), picker);
  const effortRow = el('div.row.tight', null,
    el('span.muted.opt', null, 'Effort'), effort);
  const typeRow = el('div.row.tight', null, typed, useButton);
  const test = el('button.btn.small', {
    title: 'Ask the provider whether this key and this model work',
    onclick: async () => {
      verdict.textContent = 'asking the provider…';
      verdict.className = 'hint';
      test.disabled = true;
      try {
        const result = await app.checkAgent();
        verdict.textContent = result.ok
          ? `${result.model} is available to this key.`
          : result.why;
        verdict.className = result.ok ? 'hint good' : 'sel-error';
      } catch (error) {
        verdict.textContent = error.message;
        verdict.className = 'sel-error';
      } finally {
        test.disabled = false;
      }
    },
  }, 'Test the connection');
  const refresh = el('button.btn.small.ghost', {
    title: 'Ask this server about the agent again',
    onclick: () => app.loadAgent(),
  }, 'Refresh');

  // Which company's model, as a choice of its own. The model menu used to
  // carry it implicitly, with the other provider's models greyed out until its
  // key existed -- and the key box only ever asked for the current provider's,
  // so there was no way from here to reach Claude at all.
  const choices = el('div.row.tight.agent-providers', { role: 'group',
                                                       'aria-label': 'Provider' });
  const about = el('div.hint');
  const choose = async (entry) => {
    const name = entry.choice || entry.label;
    const wanted = recallModel(entry.id) || entry.default_model;
    verdict.textContent = `switching to ${name}…`;
    verdict.className = 'hint';
    try {
      const status = await app.setAgentModel(wanted);
      verdict.textContent = status.configured
        ? `now using ${wanted}.` : `now using ${wanted} — it needs a key, below.`;
      verdict.className = 'hint good';
    } catch (error) {
      verdict.textContent = error.message;
      verdict.className = 'sel-error';
      draw();
    }
  };

  const node = section('Provider', choices, about, pickRow, typeRow, effortRow, line,
                       el('div.row.tight', null, test, refresh), verdict);

  // The provider on screen, and the one whose key has been asked what it has.
  // The menu for a provider that has just become usable is the built-in list
  // until somebody asks, and nobody should have to know to ask.
  let showing = '';
  let askedFor = '';

  const draw = () => {
    const state = app.agent;
    // Nothing is known until the first answer arrives; showing an empty box in
    // the meantime reads as a broken panel.
    node.hidden = !state.status && !state.unsupported;
    if (node.hidden) return;

    if (state.unsupported) {
      line.textContent = 'no agent on this server';
      line.className = 'hint mono';
      // Nothing to test when there is nothing answering. Refresh stays: the
      // usual fix is to restart the server, and then this is the button.
      test.hidden = true;
      choices.hidden = true;
      about.hidden = true;
      pickRow.hidden = true;
      typeRow.hidden = true;
      effortRow.hidden = true;
      verdict.textContent = '';
      return;
    }

    test.hidden = false;
    choices.hidden = false;
    about.hidden = false;
    pickRow.hidden = false;
    typeRow.hidden = false;
    effortRow.hidden = false;
    const status = state.status;
    const provider = status.provider || {};
    const tools = status.structural_tools || {};

    // Grouped by provider, and populated before anything has been asked. It
    // used to hold only the configured model until somebody pressed Test,
    // which reads as a menu with one item in it -- so a campaign ran on
    // whichever model happened to be the default, and there was no way to
    // discover from the panel that another provider existed at all.
    const current = provider.model || '';
    const groups = (status.offered && status.offered.length)
      ? status.offered
      : [{ provider: provider.provider || 'openai',
           label: provider.provider_label || 'Model',
           models: [current].filter(Boolean), ready: status.configured, why: '' }];
    const active = provider.provider || 'openai';
    if (active !== showing) {
      showing = active;
      askedFor = '';
    }
    if (current) keepModel(active, current);

    const providers = status.providers || [];
    // Rebuilt only when something on them changes: this redraws on every poll,
    // and a button replaced under the pointer swallows the click.
    const keyed = providers.map((entry) =>
      Boolean((groups.find((each) => each.provider === entry.id) || {}).ready));
    const drawn = JSON.stringify([active, Boolean(status.model_pinned), keyed,
      providers.map((entry) => entry.id)]);
    if (choices.dataset.signature !== drawn) {
      choices.dataset.signature = drawn;
      clear(choices);
      providers.forEach((entry, index) => {
        const on = entry.id === active;
        choices.append(el(`button.btn.small${on ? '.on' : ''}`, {
          'aria-pressed': String(on),
          disabled: Boolean(status.model_pinned) && !on,
          title: keyed[index] ? `Use ${entry.label}` : `${entry.label}: no key yet`,
          onclick: on ? null : () => choose(entry),
        }, entry.choice || entry.label));
      });
    }
    about.textContent = (providers.find((entry) => entry.id === active) || {}).note || '';

    // Ask the key what it actually has, rather than waiting for somebody to
    // press Test. Until that request lands the menu is the short fallback
    // catalogue in llm.py -- a guess written months ago, so a model released
    // since then is missing from the panel until a button nobody knows to
    // press is pressed. One request, only when there is a key to make it with,
    // and never two at once.
    const mine = groups.filter((group) => group.provider === active);
    const stale = mine.some((group) => group.ready && !group.listed);
    if (stale && askedFor !== active) {
      askedFor = active;
      // A failure is not retried on every redraw: `Test the connection` is the
      // manual path, and it says why.
      app.checkAgent().catch(() => {});
    }

    const signature = JSON.stringify([current, active,
      groups.map((g) => [g.label, g.ready, g.listed, g.why_not_listed, g.models, g.other])]);
    if (picker.dataset.signature !== signature) {
      picker.dataset.signature = signature;
      clear(picker);
      // One provider's models: the buttons above choose whose.
      for (const group of mine.length ? mine : groups) {
        if (!group.models || !group.models.length) continue;
        // Four labels, because a short menu has four different meanings and
        // they are not interchangeable: no key; a key not asked yet; a key
        // that was asked and could not answer; and the real list. The third
        // used to render as the second, so a provider that was refusing the
        // key looked exactly like one that had not been asked -- and both
        // looked like an account with no good models on it.
        const holder = el('optgroup', {
          label: group.ready
            ? (group.listed ? group.label
              : (group.why_not_listed
                ? `${group.label} — built-in list: ${group.why_not_listed}`
                : `${group.label} — built-in list, asking the key…`))
            : `${group.label} — ${group.why || 'no key'}`,
        });
        for (const name of group.models) {
          holder.append(el('option', { value: name, selected: name === current }, name));
        }
        picker.append(holder);

        // Everything else the key has, under its own heading. These are the
        // speech, image and embedding models, sorted there by what their names
        // look like -- and a name is not a specification, so they are shown
        // rather than hidden. A new flagship with "live" or "instruct" in its
        // id used to disappear from this menu on the day it shipped.
        if (group.other && group.other.length) {
          const rest = el('optgroup', {
            label: `${group.label} — probably not agents`,
          });
          for (const name of group.other) {
            rest.append(el('option', { value: name, selected: name === current }, name));
          }
          picker.append(rest);
        }
      }
    }
    picker.value = current;

    // The efforts the provider offers, from the status rather than hardcoded,
    // so the two agents cannot disagree about what the options are.
    const efforts = status.efforts && status.efforts.length
      ? status.efforts : ['none', 'minimal', 'low', 'medium', 'high'];
    const chosen = provider.effort || 'medium';
    if (effort.dataset.signature !== efforts.join(',')) {
      effort.dataset.signature = efforts.join(',');
      clear(effort);
      for (const name of efforts) effort.append(el('option', { value: name }, name));
    }
    effort.value = chosen;
    effort.disabled = Boolean(status.effort_pinned);
    effort.title = status.effort_pinned
      ? 'PROTEINCAD_AGENT_EFFORT is set on this server, so the effort is configuration '
        + 'rather than a preference'
      : 'How hard the model thinks per turn. Higher is slower and costs more.';
    // Configuration wins over a click: a server told which model to use is not
    // offering a choice, and saying so beats a menu that silently reverts.
    picker.disabled = Boolean(status.model_pinned);
    // Typing one has to obey the same pin, or the box offers a change the
    // server will refuse.
    typed.disabled = Boolean(status.model_pinned);
    useButton.disabled = Boolean(status.model_pinned);
    typeRow.hidden = Boolean(status.model_pinned);
    picker.title = status.model_pinned
      ? 'Pinned by PROTEINCAD_AGENT_MODEL on the server'
      : 'Which model drives the agent. Test the connection to replace these '
        + "suggestions with what the key can really use";

    const bits = [];
    if (provider.provider_label) bits.push(provider.provider_label);
    if (provider.endpoint) bits.push(provider.endpoint);
    bits.push(`effort ${provider.effort || '?'}`);
    bits.push(`web search ${provider.web_search ? 'on' : 'off'}`);
    // Worth saying, because it changes what a long campaign costs: without a
    // server-side thread every turn re-sends the transcript.
    // Only of OpenAI, where it is something that was switched off. Claude keeps
    // no thread for anybody; this app keeps it.
    if (active === 'openai' && provider.stored_thread === false) bits.push('no stored thread');
    if (provider.dropped && provider.dropped.length) {
      bits.push(`dropped ${provider.dropped.join(', ').replace(/_/g, ' ')}`);
    }
    if (status.model_pinned) bits.push('pinned by configuration');
    if (!status.configured) bits.push('no key');
    line.textContent = bits.join(' · ');
    line.className = status.configured ? 'hint mono' : 'hint mono muted';

    // Node is the one dependency the rest of the server does not have, and
    // without it every structural tool refuses. Worth saying here rather than
    // letting it surface as the agent's first failed call.
    verdict.textContent = tools.available === false ? tools.why : '';
    verdict.className = tools.available === false ? 'sel-error' : 'hint';
  };

  app.on('agent', draw);
  draw();
  return node;
}

/* ----------------------------------------------------------------- the gpu */

/**
 * Borrowing the deployed deployment's GPU.
 *
 * The agent runs here, and here has no GPU. The website has one -- on demand,
 * with quotas and an idle timer that all work -- and this is how a local copy
 * becomes one of its users rather than starting a second one.
 *
 * One paste, because the browser flow this deployment uses needs a registered
 * callback URL and a local page does not have one. The refresh token lasts a
 * month, so the paste is roughly monthly rather than daily.
 */
function cloudSection(app) {
  const state = el('div.hint');
  const field = el('input.sel-input', {
    type: 'password',
    placeholder: 'paste the sign-in token from the website',
    title: 'A Cognito refresh token. It stays on this machine.',
  });
  const error = el('div.sel-error');

  const signIn = el('button.btn.small.go', {
    onclick: async () => {
      const token = field.value.trim();
      error.textContent = '';
      if (!token) {
        error.textContent = 'Paste the token first.';
        return;
      }
      signIn.disabled = true;
      try {
        await app.cloudSignIn(token);
        field.value = '';
      } catch (failure) {
        error.textContent = failure.message;
      } finally {
        signIn.disabled = false;
      }
    },
  }, 'Use the hosted GPU');
  const signOut = el('button.btn.small.ghost', {
    onclick: () => app.cloudSignOut().catch((failure) => {
      error.textContent = failure.message;
    }),
  }, 'Sign out');
  const how = el('details.agent-how', null,
    el('summary', null, 'where do I get the token?'),
    el('ol.agent-steps', null,
      el('li', null, 'Open the deployed site and sign in.'),
      el('li', null, 'On that page, open the Agent tab and press ',
        el('b', null, 'Copy token for the local agent'), '.'),
      el('li', null, 'Paste it above. It lasts about a month.')));

  const node = section('GPU', state, el('div.row.tight', null, field),
                       el('div.row.tight', null, signIn, signOut), error, how);

  const draw = () => {
    const cloud = app.cloud;
    // Only where there is a deployment to borrow from. A copy that was never
    // deployed has no API to point at and should not be offered this.
    node.hidden = !cloud || !cloud.configured || !cloud.url;
    if (node.hidden) return;

    const inside = Boolean(cloud.signed_in);
    signIn.hidden = inside;
    field.hidden = inside;
    how.hidden = inside;
    signOut.hidden = !inside;
    error.textContent = cloud.error || '';

    state.textContent = inside
      ? `Signed in${cloud.who ? ` as ${cloud.who}` : ''}. Designs can go to the hosted GPU `
        + '— choose the `cloud` runner, or let the agent use it.'
      : 'The agent has no GPU on this machine. Sign in to the deployed proteinCAD and it '
        + 'can send designs to the same GPU the website uses.';
  };

  app.on('cloud', draw);
  draw();
  return node;
}

/* ------------------------------------------------------------------- setup */

/**
 * What to do when there is no agent yet.
 *
 * The one section that is mostly prose, and it earns it: the whole feature is
 * unreachable until a key exists, and "not configured" on its own sends
 * somebody to search the repository for which variable to set.
 */
function setupSection(app) {
  const problem = el('div.hint');
  const steps = el('div.agent-setup');
  const node = section('Set up the agent', problem, steps);

  const draw = () => {
    const state = app.agent;
    const status = state.status;
    const ready = status && status.configured;
    // Nothing to set up when the loop runs in this page: the key goes in the
    // box above, and telling somebody to write a file and restart a server
    // they are not running is the wrong advice delivered confidently.
    node.hidden = Boolean(ready) || state.where === 'browser';
    if (node.hidden) return;

    clear(steps);
    if (state.unsupported) {
      // No agent API answering. That is a different problem from a missing
      // key, and the instructions below would be the wrong advice -- so this
      // says what happened and stops.
      problem.textContent = state.unsupported;
      return;
    }
    // The steps for whichever provider is chosen above.
    const claude = Boolean(status && status.provider
                           && status.provider.provider === 'anthropic');
    const setup = claude
      ? { who: 'Anthropic', site: 'platform.claude.com/settings/keys', sample: 'sk-ant-…',
          file: 'anthropic-key', variable: 'PROTEINCAD_ANTHROPIC_KEY_FILE' }
      : { who: 'OpenAI', site: 'platform.openai.com/api-keys', sample: 'sk-…',
          file: 'openai-key', variable: 'PROTEINCAD_OPENAI_KEY_FILE' };

    problem.textContent = (status && status.why)
      || `The agent needs an ${setup.who} API key. It is read on this machine and never `
         + 'sent to the browser or written into the page.';

    steps.append(
      el('ol.agent-steps', null,
        el('li', null, 'Make a key at ',
          el('a', { href: `https://${setup.site}`, target: '_blank', rel: 'noopener' },
             setup.site),
          ' — the account needs API credit.'),
        el('li', null, 'Save it to a file that is not in the repository, and lock it down:',
          el('pre.mono', null,
            'mkdir -p ~/.proteincad\n'
            + `printf %s "${setup.sample}" > ~/.proteincad/${setup.file}\n`
            + `chmod 600 ~/.proteincad/${setup.file}`)),
        el('li', null, 'Start proteinCAD with it:',
          el('pre.mono', null,
            `${setup.variable}=~/.proteincad/${setup.file} \\\n`
            + '  python3 -m proteincad')),
        el('li', null, 'Reload this page, then press Test the connection above.')),
      el('div.hint', null, 'Both keys can be set at once; Provider above chooses between '
        + 'them. Full list of settings in docs/ai-agent.md.'));
  };

  app.on('agent', draw);
  draw();
  return node;
}

/* ------------------------------------------------------------------ prompt */

function promptSection(app) {
  const prompt = el('textarea.wide', {
    rows: 4,
    placeholder: 'Design a binder against the exposed face of 1UBQ, check it folds back, '
      + 'and give me the best one as a PDB.',
    title: 'What you want built. Be specific about the goal and how you would judge it.',
  });
  const withScene = el('input', { type: 'checkbox', checked: true });
  const autoApprove = el('input', { type: 'checkbox' });
  const turns = el('input.narrow', { type: 'number', min: 4, max: 400, value: 40 });
  const gpuJobs = el('input.narrow', { type: 'number', min: 0, max: 50, value: 4 });
  const error = el('div.sel-error');

  const start = el('button.btn.go', {
    onclick: async () => {
      const goal = prompt.value.trim();
      error.textContent = '';
      if (!goal) {
        error.textContent = 'Say what you want built.';
        return;
      }
      start.disabled = true;
      try {
        await app.startCampaign(goal, {
          withScene: withScene.checked,
          autoApprove: autoApprove.checked,
          budget: { turns: Number(turns.value) || 40,
                    gpu_jobs: Number(gpuJobs.value) || 0 },
        });
        prompt.value = '';
      } catch (failure) {
        error.textContent = failure.message;
      } finally {
        start.disabled = false;
      }
    },
  }, 'Start');

  const sceneLabel = el('label.check', null, withScene,
    el('span', null, 'Hand over what is loaded'));
  const node = section('What should it build?',
    prompt,
    el('div.row.tight', null, sceneLabel,
      el('label.check', { title: 'Run GPU jobs without stopping to ask. The budget below '
                                 + 'still applies.' },
        autoApprove, el('span', null, 'Do not ask before spending')),
    ),
    el('div.row.tight', null,
      el('label.field', { title: 'Model turns before it has to ask to carry on' },
        el('span', null, 'Turns'), turns),
      el('label.field', { title: 'Jobs that cost GPU time before it has to ask again' },
        el('span', null, 'GPU jobs'), gpuJobs),
      start),
    error,
    el('div.hint', null, 'It can fetch structures, crop them, build and validate a job, run '
      + 'it, fold-check the result and scan a rotational landscape. Anything that costs '
      + 'money stops for your approval first.'));

  // "Build on this" under Earlier campaigns writes the opening of a goal here
  // and leaves the rest to the person. Added to what they were already typing
  // rather than replacing it: a half-written goal is not something to lose to a
  // button on the other side of the panel.
  app.on('agent-prefill', (text) => {
    const held = prompt.value.trim();
    prompt.value = held ? `${held}\n\n${text}` : text;
    node.hidden = false;
    if (typeof node.scrollIntoView === 'function') node.scrollIntoView({ block: 'nearest' });
    prompt.focus();
    prompt.setSelectionRange(prompt.value.length, prompt.value.length);
  });

  const draw = () => {
    const ready = app.agent.status && app.agent.status.configured;
    node.hidden = !ready;
    // Nothing to send when nothing is loaded, and an unchecked box with no
    // explanation reads as a setting rather than as an empty viewport.
    // A density map is a scene too. It lives outside `views` because it has no
    // atoms, and counting only `views` left somebody who had loaded a map and
    // nothing else looking at a disabled box that said nothing was loaded.
    const maps = app.maps.length;
    const hasScene = app.views.length > 0 || maps > 0;
    withScene.disabled = !hasScene;
    if (!hasScene) withScene.checked = false;
    const pieces = [];
    if (app.views.length) {
      pieces.push(app.views.length === 1 ? 'the structure' : `all ${app.views.length} structures`);
    }
    if (maps) pieces.push(maps === 1 ? 'the map' : `${maps} maps`);
    sceneLabel.title = hasScene
      ? `Tell the agent about ${pieces.join(' and ')} on screen. Structures are copied `
        + "into its workspace where you left them, with the selection and the camera; "
        + 'a map is named rather than copied, and it opens that itself with open_map.'
      : 'Nothing is loaded, so there is nothing to hand over. The agent can fetch its own.';
  };

  app.on('agent', draw);
  // Loading or closing a structure changes whether there is a scene to send.
  app.on('structures', draw);
  draw();
  return node;
}

/* ---------------------------------------------------------------- campaign */

function campaignSection(app) {
  const title = el('div.agent-title');
  const state = el('div.hint');
  const spend = el('div.hint');
  const error = el('div.sel-error');
  const stop = el('button.btn.small.ghost', {
    title: 'Stop this campaign. What it has already produced stays.',
    onclick: () => app.cancelCampaign().catch(() => {}),
  }, 'Stop');
  // Whatever ran out is what this adds to, so the label and the amount are
  // set in `draw` rather than written here.
  let raise = MORE.turns.by;
  const more = el('button.btn.small', {
    onclick: () => app.raiseAgentBudget(raise).catch(() => {}),
  }, MORE.turns.say);

  // Deleting is asked twice, in place: one press opens the question and a
  // second, on a different button, does it. A confirm() dialog would do the same
  // job and block the whole page while it did, and a button that deletes on the
  // first press sits one slip away from the Stop beside it. It is offered at any
  // moment, working or not: a stalled campaign has to be deletable, and deleting
  // one that is working stops it first.
  let asked = '';
  const wipe = el('button.btn.small.ghost', {
    title: 'Delete this campaign: its transcript, notes, files and results.',
    onclick: () => { asked = (app.agent.campaign || {}).id || ''; refusal.textContent = ''; draw(); },
  }, 'Delete');
  const sure = el('div', { hidden: true });
  const sureText = el('div.hint');
  const refusal = el('div.sel-error');
  sure.append(sureText, el('div.row.tight', null,
    el('button.btn.small.danger', {
      onclick: async () => {
        const id = asked;
        try {
          await app.deleteCampaign(id);
        } catch (failure) {
          refusal.textContent = failure.message;
        } finally {
          asked = '';
          draw();
        }
      },
    }, 'Delete it'),
    el('button.btn.small.ghost', { onclick: () => { asked = ''; draw(); } }, 'Keep it')));

  const node = section('Campaign', title, state, spend,
                       el('div.row.tight', null, stop, more, wipe), sure, refusal, error);

  const draw = () => {
    const campaign = app.agent.campaign;
    node.hidden = !campaign;
    if (!campaign) { asked = ''; return; }
    if (asked && asked !== campaign.id) asked = '';

    title.textContent = campaign.goal || campaign.title || '';
    const word = STATUS_WORD[campaign.status] || campaign.status;
    const live = campaign.status === 'thinking' || campaign.status === 'running';
    state.innerHTML = '';
    state.append(el('span', { class: `agent-state ${campaign.status}` },
                    live ? el('span.spinner.tiny') : null, ` ${word}`));

    const spent = campaign.spent || {};
    const budget = campaign.budget || {};
    const usage = campaign.usage || {};
    const parts = [
      `${spent.turns || 0}/${budget.turns || 0} turns`,
      `${spent.tool_calls || 0} tool calls`,
      `${spent.gpu_jobs || 0}/${budget.gpu_jobs || 0} GPU jobs`,
    ];
    if (usage.total) {
      // The share read from the prompt cache, which is what a long campaign's
      // bill mostly turns on.
      const cached = usage.input && usage.cached
        ? ` (${Math.round((100 * usage.cached) / usage.input)}% of input cached)` : '';
      parts.push(`${Math.round(usage.total / 1000)}k tokens${cached}`);
    }
    if (spent.searches) parts.push(`${spent.searches} searches`);
    const folded = (campaign.compaction || {}).times;
    if (folded) parts.push(`compacted ${folded}×`);
    spend.textContent = parts.join(' · ');

    stop.hidden = !live && campaign.status !== 'blocked';
    wipe.hidden = asked === campaign.id;
    sure.hidden = asked !== campaign.id;
    sureText.textContent = `${live ? 'Stop it, then delete' : 'Delete'} `
      + `“${campaign.title || campaign.id}” from ${copiesOf(app)}? Its transcript, `
      + 'notes, files and results go with it. This can’t be undone.';
    const ranOut = budgetStop(campaign);
    more.hidden = !ranOut;
    if (ranOut) {
      raise = ranOut.by;
      more.textContent = ranOut.say;
      more.title = `It has used all ${ranOut.limit} of its ${ranOut.label}; `
        + `this adds ${ranOut.say.replace('+', '')}`;
    }
    error.textContent = campaign.status === 'failed' ? (campaign.error || '') : '';
  };

  app.on('agent', draw);
  draw();
  return node;
}

/* -------------------------------------------------------------------- gate */

/**
 * The approval. The only place in this panel where a click costs money, so it
 * says what it is about to spend before it offers the button.
 */
function gateSection(app) {
  const why = el('div.agent-why');
  const detail = el('pre.mono.agent-args');
  const approve = el('button.btn.go', {
    onclick: () => app.decideAgent(true).catch(() => {}),
  }, 'Approve');
  const decline = el('button.btn.small.ghost', {
    onclick: () => app.decideAgent(false, 'the person declined').catch(() => {}),
  }, 'No');

  const node = section('Needs your approval', why, detail,
                       el('div.row.tight', null, approve, decline));
  node.classList.add('agent-gate');

  const draw = () => {
    const campaign = app.agent.campaign;
    const pending = campaign && campaign.pending;
    node.hidden = !pending;
    if (!pending) return;
    why.textContent = pending.why || '';
    detail.textContent = `${pending.tool}\n`
      + JSON.stringify(pending.arguments || {}, null, 2).slice(0, 1200);
  };

  app.on('agent', draw);
  draw();
  return node;
}

/* -------------------------------------------------------------- transcript */

function transcriptSection(app) {
  const log = el('div.agent-log');
  const reply = el('textarea.wide', {
    rows: 2,
    placeholder: 'Say something to the agent…',
    onkeydown: (event) => {
      // Enter sends, shift+Enter is a newline. A long instruction is rare
      // here; a quick "yes, that one" is not.
      if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        send.click();
      }
    },
  });
  const problem = el('div.sel-error');
  const send = el('button.btn.small', {
    onclick: async () => {
      const text = reply.value.trim();
      if (!text) return;
      reply.value = '';
      problem.textContent = '';
      send.disabled = true;
      try {
        await app.sendAgentMessage(text);
      } catch (error) {
        // Put the words back *and* say why. Restoring the text silently is
        // indistinguishable from the button not working.
        reply.value = text;
        problem.textContent = error.message;
      } finally {
        send.disabled = false;
      }
    },
  }, 'Send');

  const node = section('Transcript', log,
                       el('div.row.tight', null, reply, send), problem);

  // Only follow the tail when the reader is already at it. Scrolling up to
  // read a tool result and being yanked back down is the single most annoying
  // thing a live log can do.
  let pinned = true;
  log.addEventListener('scroll', () => {
    pinned = log.scrollTop + log.clientHeight >= log.scrollHeight - 24;
  });

  let drawn = 0;
  const draw = () => {
    const campaign = app.agent.campaign;
    node.hidden = !campaign;
    if (!campaign) return;

    const events = app.agent.log;
    if (events.length < drawn) {       // a different campaign was opened
      clear(log);
      drawn = 0;
    }
    for (const event of events.slice(drawn)) {
      const row = renderEvent(app, event);
      if (row) log.append(row);
    }
    drawn = events.length;
    if (pinned) log.scrollTop = log.scrollHeight;
  };

  app.on('agent', draw);
  draw();
  return node;
}

function renderEvent(app, event) {
  switch (event.type) {
    case 'goal':
      return el('div.agent-turn.user', null, el('div.agent-text', null, event.text));
    case 'message':
      return el('div.agent-turn.' + (event.role === 'user' ? 'user' : 'model'), null,
                el('div.agent-text', null, event.text));
    case 'scene':
      return el('div.agent-line.muted', null, 'sent the current scene');
    case 'call':
      return callRow(event);
    case 'result':
      return resultRow(event);
    case 'note':
      return el('div.agent-line.note', null,
                el('b', null, `${event.kind}: `), event.text);
    case 'artifact':
      return el('div.agent-line.saved', null, `saved ${event.artifact.name}`);
    case 'search':
      return el('div.agent-line.muted', null,
                `searched the web (${event.count})`);
    case 'approved':
      return el('div.agent-line.muted', null, `you approved ${event.tool}`);
    case 'declined':
      return el('div.agent-line.muted', null, `you declined ${event.tool}`);
    case 'blocked':
      return el('div.agent-line.blocked', null, event.text);
    case 'failed':
      return el('div.agent-line.failed', null, event.text);
    case 'cancelled':
      return el('div.agent-line.muted', null, 'you stopped the campaign');
    case 'budget':
      return el('div.agent-line.muted', null, 'budget raised');
    case 'info':
      return el('div.agent-line.muted', null, event.text);
    case 'update':
      return el('div.agent-line.update', null, event.text);
    case 'nudge':
      return el('div.agent-line.muted', { title: event.prompt || '' }, event.text);
    case 'skills':
      return el('div.agent-line.muted', { title: event.prompt || '' }, event.text);
    case 'compacted':
      return el('div.agent-line.muted', null, event.text);
    default:
      return null;
  }
}

/**
 * One tool call, collapsed. The arguments are the interesting part when
 * something has gone wrong and noise the rest of the time, so they are one
 * click away rather than on screen.
 */
function callRow(event) {
  const args = JSON.stringify(event.arguments || {}, null, 2);
  const detail = el('pre.mono.agent-args', { hidden: true }, args.slice(0, 2000));
  const head = el('button.agent-call', {
    onclick: () => { detail.hidden = !detail.hidden; },
    title: 'Show what it was called with',
  },
    el('span', { class: `agent-cost ${event.cost || 'none'}` },
       COST_MARK[event.cost] || '·'),
    el('span.agent-name', null, event.name),
    el('span.agent-brief', null, brief(event.arguments)));
  return el('div.agent-callrow', null, head, detail);
}

/** The one argument worth seeing without expanding anything. */
function brief(args) {
  if (!args || typeof args !== 'object') return '';
  for (const key of ['pdb_id', 'file', 'query', 'job', 'scan', 'mode', 'text', 'name']) {
    if (args[key] !== undefined && args[key] !== '') {
      return ` ${String(args[key]).slice(0, 48)}`;
    }
  }
  return '';
}

function resultRow(event) {
  const body = JSON.stringify(event.result || {}, null, 2);
  const detail = el('pre.mono.agent-args', { hidden: true }, body.slice(0, 4000));
  const problem = event.ok ? '' : (event.result && event.result.error) || 'failed';
  const head = el('button.agent-call', {
    onclick: () => { detail.hidden = !detail.hidden; },
    title: 'Show what came back',
  },
    el('span', { class: `agent-cost ${event.ok ? 'ok' : 'bad'}` }, event.ok ? '→' : '✕'),
    el('span.agent-brief', null, event.ok ? summarise(event.result) : problem));
  return el('div.agent-callrow', null, head, detail);
}

/**
 * A result in one line.
 *
 * Reads the few fields that mean something across tools -- a job id, a file, a
 * count -- rather than trying to describe every shape. Everything else is
 * behind the expander.
 */
function summarise(result) {
  if (!result || typeof result !== 'object') return '';
  const bits = [];
  if (result.job !== undefined) bits.push(`job ${result.job}`);
  if (result.scan !== undefined) bits.push(`scan ${String(result.scan).slice(0, 8)}`);
  if (result.status) bits.push(String(result.status));
  if (result.file) bits.push(String(result.file));
  if (result.artifact) bits.push(String(result.artifact));
  if (result.atoms !== undefined) bits.push(`${result.atoms} atoms`);
  if (result.residues !== undefined) bits.push(`${result.residues} residues`);
  if (Array.isArray(result.entries)) bits.push(`${result.entries.length} entries`);
  if (Array.isArray(result.backends)) bits.push(`${result.backends.length} backends`);
  if (result.accepted) bits.push('spec accepted');
  if (result.recorded) bits.push('noted');
  return bits.slice(0, 4).join(' · ') || 'ok';
}

/* --------------------------------------------------------------- artifacts */

/**
 * What a button asked for, and what to say when it does not happen.
 *
 * Reading a file back can fail: a store the browser evicted, a record written
 * by an older build, a viewport that already has the maximum number of
 * structures in it. These handlers used to be `.catch(() => {})`, and a
 * button whose only failure mode is silence cannot be told apart from a
 * button that is not connected to anything.
 */
function report(into, work) {
  into.textContent = '';
  work.catch((error) => { into.textContent = error.message; });
}

/**
 * The deliverable. A campaign is worth nothing until there is a file here.
 */
function artifactSection(app) {
  const list = el('div');
  const trouble = el('div.sel-error');
  const node = section('Results', list, trouble);

  const draw = () => {
    const campaign = app.agent.campaign;
    const artifacts = (campaign && campaign.artifacts) || [];
    node.hidden = !artifacts.length;
    clear(list);
    for (const artifact of artifacts) {
      const metrics = artifact.metrics || {};
      const numbers = Object.entries(metrics)
        .filter(([, value]) => typeof value === 'number')
        .map(([key, value]) => `${key.replace(/_/g, ' ')} ${round(value)}`)
        .slice(0, 4).join(' · ');
      list.append(el('div.job', null,
        el('div.row.tight', null,
          el('b', null, artifact.name),
          el('span.spacer'),
          el('button.btn.small', {
            title: 'Load it into the viewer',
            onclick: () => report(trouble, app.loadArtifact(artifact)),
          }, 'Open'),
          el('button.btn.small.go', {
            title: 'Save it to disk',
            onclick: () => report(trouble, app.downloadArtifact(artifact)),
          }, 'Download')),
        numbers ? el('div.hint.mono', null, numbers) : null,
        artifact.note ? el('div.hint', null, artifact.note) : null,
        el('div.hint.muted', null,
           [artifact.job !== undefined ? `job ${artifact.job}` : '',
            artifact.mode || '', artifact.runner || '',
            `${Math.max(1, Math.round((artifact.bytes || 0) / 1024))} kB`]
             .filter(Boolean).join(' · '))));
    }
  };

  app.on('agent', draw);
  draw();
  return node;
}

function round(value) {
  if (!Number.isFinite(value)) return String(value);
  // A residue count is a count. `residues 72.00` reads as a measurement that
  // happened to land on a round number, which is a different claim.
  if (Number.isInteger(value)) return String(value);
  return Math.abs(value) >= 100 ? value.toFixed(0)
    : Math.abs(value) >= 1 ? value.toFixed(2) : value.toFixed(3);
}

/* --------------------------------------------------------------- workspace */

/**
 * What the agent has built but not published.
 *
 * Results are what it stands behind; this is everything else it made — crops,
 * assemblies, rings. Shown because the alternative has happened: a campaign
 * built a clash-free rotor, left it in the workspace, and read as having done
 * nothing at all, because the only two things on screen were the artifacts it
 * had saved an hour earlier.
 */
function workspaceSection(app) {
  const list = el('div');
  const trouble = el('div.sel-error');
  const node = section('Workspace', list, trouble);

  const draw = () => {
    const campaign = app.agent.campaign;
    const published = new Set(((campaign && campaign.artifacts) || []).map((a) => a.name));
    const files = ((campaign && campaign.files) || [])
      .filter((file) => !published.has(file.name));
    node.hidden = !files.length;
    clear(list);
    for (const file of files) {
      list.append(el('div.row.tight', null,
        el('span.agent-brief', { title: file.name }, file.name),
        el('span.hint.muted', null, `${Math.max(1, Math.round(file.bytes / 1024))} kB`),
        el('button.btn.small', {
          title: 'Load it into the viewer',
          onclick: () => report(trouble, app.loadArtifact(file)),
        }, 'Open'),
        el('button.btn.small.ghost', {
          title: 'Save it to disk',
          onclick: () => report(trouble, app.downloadArtifact(file)),
        }, 'Download')));
    }
  };

  app.on('agent', draw);
  draw();
  return node;
}

/* ----------------------------------------------------------------- history */

/**
 * The opening of a goal that builds on an earlier campaign.
 *
 * By id, which is what `list_campaigns` and `read_record` take, so the agent
 * never has to guess which "previous run" is meant; the title comes along so
 * the sentence still means something to the person who reads it back.
 */
function buildOn(entry) {
  const title = String(entry.title || '').replace(/\s+/g, ' ').trim();
  return `Build on the earlier campaign ${entry.id}${title ? ` ("${title}")` : ''}: read what it `
    + 'concluded first, then ';
}

const SHOWN = 12;

// Exported so `tools/check_bob.mjs` can draw the list on its own: the rest of the
// panel needs a whole status payload, and this needs only the campaigns.
export function historySection(app) {
  const list = el('div');
  const failure = el('div.sel-error');
  const node = section('Earlier campaigns', list, failure);
  // Rows waiting on "Delete it?", and whether the whole list is out. Held here
  // because the list is drawn again on every poll, and a question kept on the
  // row would be wiped by the next one before anybody had read it.
  const asking = new Set();
  let everything = false;

  const remove = async (entry) => {
    failure.textContent = '';
    try {
      await app.deleteCampaign(entry.id);
    } catch (error) {
      failure.textContent = error.message;
    } finally {
      asking.delete(entry.id);
      draw();
    }
  };

  const draw = () => {
    const status = app.agent.status;
    const campaigns = (status && status.campaigns) || [];
    const open = app.agent.campaign && app.agent.campaign.id;
    const others = campaigns.filter((entry) => entry.id !== open);
    node.hidden = !others.length;
    clear(list);
    for (const entry of (everything ? others : others.slice(0, SHOWN))) {
      // The server lists a campaign with a count of its results; the agent in the
      // browser lists the results themselves, and printing that as a count read
      // "[object Object] results" under one campaign and a bare "results" under
      // one that had made nothing.
      const made = Array.isArray(entry.artifacts) ? entry.artifacts.length
        : Number(entry.artifacts) || 0;
      if (asking.has(entry.id)) {
        list.append(el('div.job', null,
          el('div.agent-brief', null, `Delete “${entry.title || entry.id}”?`),
          el('div.hint.muted', null,
             `${entry.status === 'thinking' || entry.status === 'running' ? 'It is stopped first. ' : ''}`
             + `Its transcript, notes, files and ${made ? `${made} result${made === 1 ? '' : 's'}` : 'results'} `
             + `are removed from ${copiesOf(app)}. `
             + 'This can’t be undone.'),
          el('div.row.tight', null,
            el('button.btn.small.danger', { onclick: () => remove(entry) }, 'Delete it'),
            el('button.btn.small.ghost', {
              onclick: () => { asking.delete(entry.id); draw(); },
            }, 'Keep it'))));
        continue;
      }
      const working = entry.status === 'thinking' || entry.status === 'running';
      list.append(el('div.job', null,
        el('div.row.tight', null,
          el('button.btn.small.ghost', {
            title: entry.goal || '',
            onclick: () => app.openCampaign(entry.id).catch(() => {}),
          }, 'Open'),
          el('button.btn.small.ghost', {
            title: 'Start something new that builds on this campaign. The agent can read what '
              + 'it concluded and open its files; nothing in it is changed.',
            onclick: () => app.emit('agent-prefill', buildOn(entry)),
          }, 'Build on this'),
          el('span.agent-brief', null, entry.title || entry.id),
          el('button.btn.small.ghost.danger-text', {
            title: working ? 'It says it is still working. Deleting it stops it first, then '
              + 'removes its transcript, notes, files and results.'
              : 'Delete this campaign: its transcript, notes, files and results.',
            onclick: () => { failure.textContent = ''; asking.add(entry.id); draw(); },
          }, 'Delete')),
        el('div.hint.muted', null,
           // A campaign that is only on the account has not been read here yet, so
           // it has no turn count to show: say where it is rather than "0 turns".
           [STATUS_WORD[entry.status] || entry.status,
            entry.remote ? 'on your account, opens here when you open it'
              : `${(entry.spent || {}).turns || 0} turns`,
            made ? `${made} result${made === 1 ? '' : 's'}` : '']
             .filter(Boolean).join(' · '))));
    }
    if (!everything && others.length > SHOWN) {
      list.append(el('button.btn.small.ghost', {
        onclick: () => { everything = true; draw(); },
      }, `Show ${others.length - SHOWN} older`));
    }
  };

  app.on('agent', draw);
  draw();
  return node;
}
