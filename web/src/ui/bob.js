// Bob: the agent, as someone you talk to rather than a panel you operate.
//
// There is one agent in proteinCAD and there are now two ways to reach it.
// This is the near one -- an avatar in the corner of the viewport, beside the
// structure it is talking about, where a question costs one click. The Agent
// tab on the right is the far one: the key, the model, the budget, the
// workspace, the artifacts, every tool call with its arguments, and the list
// of earlier campaigns.
//
// The split is presentational and nothing else. Bob owns no state and holds no
// conversation of his own: he draws `app.agent`, the same campaign the panel
// draws, and he sends through the same three methods the panel sends through
// (`startCampaign`, `sendAgentMessage`, `decideAgent`). Saying something to
// Bob and saying it in the tab are the same act, the transcripts cannot
// disagree, and there is no second loop and no second bill.
//
// What Bob shows is a strict subset, chosen so he reads as a conversation:
// the prose both sides said, a thin trail of what was done between the
// sentences, and the approval. Arguments, results, budget arithmetic and
// provider settings stay in the tab -- they are what you want when something
// has gone wrong, and noise when it has not.
//
// The one thing Bob is louder about than the panel is being stuck. A campaign
// that stops to ask permission -- or that has used up its turns -- is useless
// until someone answers, so when one is waiting Bob opens himself, unprompted,
// however he was left, and puts the button that unsticks it under the sentence
// that got stuck.

import { el, clear } from './dom.js';
import { budgetStop } from './agent.js';

/**
 * The face: an alpha helix seen from the side, drawn in the current colour so
 * it themes itself and turns amber when Bob is waiting on an answer.
 *
 * A coil rather than the usual double helix on purpose -- this is a protein
 * tool, and a DNA glyph on the protein assistant is the kind of small lie that
 * makes a careful person trust the rest of the interface less.
 */
const FACE = `<svg viewBox="0 0 32 32" aria-hidden="true" focusable="false">
  <path d="M10 28c0-3 12-3 12-6s-12-3-12-6 12-3 12-6s-12-3-12-6" />
</svg>`;

// What the dot on the avatar means. `waiting` is the only one that is also a
// colour change on the whole avatar, because it is the only one that is a
// request directed at the person reading it.
const MOOD = {
  off: 'not set up yet',
  ready: 'ready',
  thinking: 'thinking',
  working: 'working',
  waiting: 'waiting for you',
  stopped: 'stopped',
};

// A campaign status, as Bob says it. Deliberately the same words the panel
// uses -- two names for one state is how a person ends up believing there are
// two agents.
const STATUS_WORD = {
  idle: 'ready',
  thinking: 'thinking',
  running: 'working',
  blocked: 'waiting for you',
  failed: 'stopped',
  cancelled: 'stopped',
};

const OPEN_KEY = 'proteincad.bob.open';

/**
 * Build Bob into `container`, which is the box inside the viewport.
 *
 * `showTab` is how he hands over to the deep end; main.js owns the tab strip
 * and passes its switcher in, so there is still exactly one piece of code that
 * knows which tabs exist.
 */
export function createBob(app, container, { showTab = () => {} } = {}) {
  const conversation = el('div.bob-log');
  const gate = gateBubble(app);
  const outOf = budgetBubble(app);
  const controls = controlsBubble(app);
  const dot = el('span.bob-dot');
  const mood = el('span.bob-mood');
  const badge = el('span.bob-badge', { hidden: true });

  const avatar = el('button.bob-avatar', {
    title: 'Bob -- ask about what is on screen, or say what to build',
    'aria-label': 'Bob, the design assistant',
  }, el('span.bob-face', { html: FACE }), dot, badge);

  const say = el('textarea.bob-input', {
    rows: 1,
    placeholder: 'Ask Bob…',
    'aria-label': 'Say something to Bob',
  });
  const problem = el('div.bob-problem');
  const send = el('button.bob-send', { title: 'Send (Enter)', 'aria-label': 'Send' }, '↑');

  const openTab = el('button.bob-link', {
    title: 'The full transcript, the model, the budget, the workspace and every '
      + 'earlier campaign',
    onclick: () => showTab('agent'),
  }, 'Agent tab');
  const fresh = el('button.bob-link', {
    title: 'Start a new conversation. Whatever is running keeps running, and the '
      + 'Agent tab can reopen it.',
    onclick: () => app.detachCampaign(),
  }, 'New');

  // The separator earns its place: "New" and "Agent tab" side by side read as
  // the single phrase "New Agent tab", which is not a thing either of them does.
  const sep = el('span.bob-sep', null, '·');
  const head = el('div.bob-head', null,
    el('span.bob-name', null, 'Bob'), mood,
    el('span.bob-head-right', null, fresh, sep, openTab,
       el('button.bob-close', { title: 'Hide Bob', 'aria-label': 'Hide Bob',
                                onclick: () => setOpen(false) }, '×')));

  const sheet = el('div.bob-sheet', { hidden: true }, head, conversation,
                   gate.node, outOf.node, controls.node,
                   el('div.bob-ask', null, say, send), problem);

  container.append(sheet, avatar);

  /* ------------------------------------------------------------ open/shut */

  // Remembered, like the theme, because somebody who shut him meant it. The
  // read is guarded: an origin with storage blocked still gets a working page.
  let open = false;
  try { open = localStorage.getItem(OPEN_KEY) === '1'; } catch { /* no store */ }

  let unread = 0;

  function setOpen(next, { remember = true } = {}) {
    open = Boolean(next);
    sheet.hidden = !open;
    container.classList.toggle('on', open);
    avatar.setAttribute('aria-expanded', String(open));
    if (open) {
      unread = 0;
      drawBadge();
      // Only when a person did it. Opening himself for a gate must not steal
      // the caret from whatever they were typing elsewhere.
      if (remember) say.focus();
      follow();
    }
    if (!remember) return;
    try { localStorage.setItem(OPEN_KEY, open ? '1' : '0'); } catch { /* no store */ }
  }

  avatar.addEventListener('click', () => setOpen(!open));

  /* -------------------------------------------------------------- talking */

  // What went wrong with the last thing this box tried to send, as opposed to
  // what went wrong with the transport -- `app.agent.error` holds that, and
  // `draw` prefers it. Approving is the one click in here that can fail
  // without anything else noticing, so it must not fail quietly.
  let mine = '';

  async function speak() {
    const text = say.value.trim();
    if (!text) return;
    mine = '';
    problem.textContent = '';
    say.value = '';
    sizeInput();
    send.disabled = true;
    try {
      // One box, two meanings, and the difference is whether there is already
      // a campaign to speak into. A first sentence starts one; everything
      // after it is a message to the campaign it started.
      if (app.agent.campaign) await app.sendAgentMessage(text);
      else {
        await app.startCampaign(text, {
          withScene: true,
          // Never here. The gate is the whole point of a conversation you can
          // interrupt, and `startCampaign` is the one place a person could
          // silently sign away the question "shall I spend a GPU job?".
          autoApprove: false,
          budget: { turns: 40, gpu_jobs: 4 },
        });
      }
    } catch (failure) {
      // The words go back in the box. A send that failed and ate the sentence
      // is indistinguishable from a send that worked.
      say.value = text;
      sizeInput();
      mine = failure.message;
      problem.textContent = mine;
    } finally {
      send.disabled = false;
    }
  }

  send.addEventListener('click', () => { speak().catch(() => {}); });
  say.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      speak().catch(() => {});
    }
  });
  // Grow with the text, up to a few lines: most of what gets typed here is one
  // sentence, and a four-row box for one sentence is four rows of the viewport
  // given away for nothing.
  say.addEventListener('input', sizeInput);
  function sizeInput() {
    say.style.height = 'auto';
    say.style.height = `${Math.min(say.scrollHeight, 96)}px`;
  }

  /* ------------------------------------------------------------- the trail */

  // Follow the tail only when the reader is already at it, the same rule the
  // panel's transcript uses: being yanked to the bottom while reading back is
  // the worst thing a live log does.
  let pinned = true;
  conversation.addEventListener('scroll', () => {
    pinned = conversation.scrollTop + conversation.clientHeight
             >= conversation.scrollHeight - 24;
  });
  function follow() {
    if (pinned) conversation.scrollTop = conversation.scrollHeight;
  }

  let drawn = 0;
  let lastCampaign = null;

  function drawBadge() {
    badge.hidden = unread < 1;
    badge.textContent = unread > 9 ? '9+' : String(unread);
  }

  const draw = () => {
    const status = app.agent.status;
    const campaign = app.agent.campaign;
    const configured = Boolean(status && status.configured);
    const pending = campaign && campaign.pending;
    // Out of turns (or tool calls, or GPU jobs). Not an error and not a
    // failure: a campaign waiting for someone to say whether to keep paying.
    const ranOut = budgetStop(campaign);

    // A different campaign -- or none -- means this log is about something
    // else, so it starts again.
    const id = campaign && campaign.id;
    if (id !== lastCampaign) {
      lastCampaign = id;
      clear(conversation);
      drawn = 0;
      pinned = true;
    }

    const events = app.agent.log;
    if (events.length < drawn) {        // the log was reloaded from the start
      clear(conversation);
      drawn = 0;
    }
    for (const event of events.slice(drawn)) {
      const row = bubble(app, event);
      if (row) conversation.append(row);
      // Anything the agent says while Bob is shut is worth a number on his
      // sleeve. Its own tool calls are not -- they are its working, not a
      // thing it said to anybody.
      if (!open && event.type === 'message' && event.role !== 'user') unread += 1;
    }
    if (events.length !== drawn) {
      drawn = events.length;
      follow();
    }

    if (!campaign && !drawn) placeholder(conversation, app, configured, showTab);

    gate.draw();
    outOf.draw();
    controls.draw();

    // Being stuck opens him -- either kind. Everything else leaves him as the
    // person left him.
    if ((pending || ranOut) && !open) setOpen(true, { remember: false });

    const live = campaign && ['thinking', 'running'].includes(campaign.status);
    const where = !configured ? 'off'
      : pending ? 'waiting'
      // A campaign out of turns is blocked with nothing pending. That used to
      // fall through to `ready`, so the avatar sat there looking idle while
      // the work was stopped.
      : campaign && campaign.status === 'blocked' ? 'waiting'
      : campaign && campaign.status === 'thinking' ? 'thinking'
      : campaign && campaign.status === 'running' ? 'working'
      : campaign && ['failed', 'cancelled'].includes(campaign.status) ? 'stopped'
      : 'ready';
    container.dataset.mood = where;
    dot.title = MOOD[where];
    const spentTurns = (campaign && (campaign.spent || {}).turns) || 0;
    const turnBudget = (campaign && (campaign.budget || {}).turns) || 0;
    mood.textContent = campaign
      ? [STATUS_WORD[campaign.status] || campaign.status,
         // Against the limit, not on its own: "38 turns" says nothing about
         // how close this is to stopping, and the stop is the thing somebody
         // watching this line wants to see coming.
         turnBudget ? `${spentTurns}/${turnBudget} turns` : `${spentTurns} turns`].join(' · ')
      : MOOD[where];
    avatar.classList.toggle('live', Boolean(live));
    avatar.title = campaign
      ? `Bob -- ${MOOD[where]}: ${campaign.title || campaign.goal || ''}`.slice(0, 120)
      : 'Bob -- ask about what is on screen, or say what to build';

    fresh.hidden = !campaign;
    sep.hidden = !campaign;        // or it hangs there on its own
    say.disabled = !configured;
    send.disabled = !configured;
    // Short enough to read whole: the box is 240px wide, and a placeholder
    // that ends in an ellipsis because it ran out of room reads as broken
    // rather than as an invitation.
    say.placeholder = !configured ? 'Bob needs a key — see the Agent tab'
      : campaign ? 'Say something to Bob…'
      : app.views.length || app.maps.length ? 'Ask about this, or what to build…'
      : 'Say what to build…';
    problem.textContent = app.agent.error || mine;
    drawBadge();
  };

  app.on('agent', draw);
  // Whether anything is loaded changes what the box invites you to type.
  app.on('structures', draw);
  setOpen(open, { remember: false });
  draw();
  liftOverLandscape(container);
  return { draw, setOpen };
}

/* ------------------------------------------------------------------ the gate */

/**
 * The approval, in the conversation.
 *
 * The same two buttons as the panel's, calling the same method, and the reason
 * for having them twice is that the gate used to be reachable only from a tab
 * nobody was looking at. Here it is under the sentence that caused it.
 */
function gateBubble(app) {
  const why = el('div.bob-gate-why');
  const what = el('code.bob-gate-what');
  const node = el('div.bob-gate', { hidden: true },
    el('div.bob-gate-head', null, 'Needs your approval'), why, what,
    el('div.bob-gate-row', null,
      el('button.bob-ok', {
        onclick: () => app.decideAgent(true).catch(() => {}),
      }, 'Approve'),
      el('button.bob-no', {
        onclick: () => app.decideAgent(false, 'the person declined').catch(() => {}),
      }, 'Not now')));

  const draw = () => {
    const campaign = app.agent.campaign;
    const pending = campaign && campaign.pending;
    node.hidden = !pending;
    if (!pending) return;
    why.textContent = pending.why || 'this costs GPU time';
    // Everything, not the one-word `brief` a log line gets: this is the button
    // that spends the money, and "what exactly am I approving" is the whole
    // question being asked.
    what.textContent = `${pending.tool} ${spell(pending.arguments)}`.trim();
  };

  return { node, draw };
}

/* --------------------------------------------------------------- out of turns */

/**
 * The budget stop, in the conversation.
 *
 * A campaign that has used its turns is as stuck as one parked on a gate, and
 * stuck for the same reason: nothing moves until a person decides to spend
 * something. It did not look that way, though. The gate came to Bob and this
 * did not, so the only way to carry on was to leave the conversation, open the
 * Agent tab, scroll past the key, the model, the cloud and the prompt, and
 * find the one small button in the Campaign section. Bob would meanwhile say
 * "waiting for you" and offer nothing to do about it.
 *
 * So: the same two buttons as the panel's, calling the same two methods, and
 * `budgetStop` decides what ran out and what to add in one place for both.
 */
function budgetBubble(app) {
  const why = el('div.bob-gate-why');
  let raise = { turns: 20 };
  const node = el('div.bob-gate.bob-outof', { hidden: true },
    el('div.bob-gate-head', null, 'Out of budget'), why,
    el('div.bob-gate-row', null,
      el('button.bob-ok', {
        onclick: () => app.raiseAgentBudget(raise).catch(() => {}),
      }, '+20 turns'),
      el('button.bob-no', {
        title: 'Stop here. Everything it has already made stays.',
        onclick: () => app.cancelCampaign().catch(() => {}),
      }, 'Stop')));
  const add = node.querySelector('.bob-ok');

  const draw = () => {
    const ranOut = budgetStop(app.agent.campaign);
    node.hidden = !ranOut;
    if (!ranOut) return;
    raise = ranOut.by;
    add.textContent = ranOut.say;
    add.title = `Carry on with ${ranOut.say.replace('+', '')} more`;
    // First person, like everything else he says: this is Bob telling you he
    // has run out, not the panel reporting a counter.
    why.textContent = `I've used all ${ranOut.limit} ${ranOut.label} on this one. `
      + 'I can carry on from here if you give me more.';
  };

  return { node, draw };
}

/* ---------------------------------------------------------- stop and delete */

/**
 * Stop and delete, in the conversation, at any moment.
 *
 * Both used to be somewhere else. Stop appeared here only once a campaign had
 * run out of turns, and the Agent tab's Stop was the one a person had to find
 * while Bob sat there "thinking" -- so a stalled conversation had nothing to
 * press where it was. Delete was hidden for as long as the campaign claimed to
 * be working, and a stalled one claims it indefinitely. Now both are here the
 * whole time a conversation is open, and neither waits for the other: Delete on
 * a working one stops it first, and says so in the question.
 *
 * Deleting is asked in place, twice, like the Earlier list's: one press opens
 * the question and a different button does it, so it is never one slip away
 * from Stop. The question is held here rather than on the buttons because Bob
 * is drawn again on every poll.
 */
function controlsBubble(app) {
  let asked = '';
  let failure = '';
  const stop = el('button.bob-stop', {
    title: 'Stop Bob here. Everything he has already made stays.',
    onclick: () => { failure = ''; app.cancelCampaign().catch(() => {}); },
  }, '■ Stop');
  const wipe = el('button.bob-link.danger.bob-wipe', {
    title: 'Delete this conversation: its transcript, notes, files and results. '
      + 'If Bob is working he is stopped first.',
    onclick: () => { failure = ''; asked = (app.agent.campaign || {}).id || ''; draw(); },
  }, 'Delete chat');
  const sure = el('span.bob-sure');
  const yes = el('button.bob-link.danger', {
    onclick: async () => {
      const id = asked;
      try {
        await app.deleteCampaign(id);
      } catch (error) {
        failure = error.message;
      } finally {
        asked = '';
        draw();
      }
    },
  }, 'Delete');
  const keep = el('button.bob-link', { onclick: () => { asked = ''; draw(); } }, 'Keep');
  const row = el('div.bob-sure-row', { hidden: true }, sure, yes, keep);
  const trouble = el('div.bob-sure-fail', { hidden: true });
  const node = el('div.bob-controls', { hidden: true }, stop, wipe, row, trouble);

  const draw = () => {
    const campaign = app.agent.campaign;
    node.hidden = !campaign;
    if (!campaign) { asked = ''; failure = ''; return; }
    if (asked && asked !== campaign.id) asked = '';
    const live = campaign.status === 'thinking' || campaign.status === 'running';
    // A campaign waiting at a gate or out of budget is stopped by Stop too: it
    // ends it, where Not now only declines the one request.
    stop.hidden = !(live || campaign.status === 'blocked');
    wipe.hidden = Boolean(asked);
    row.hidden = !asked;
    sure.textContent = `${live ? 'Stop Bob and delete' : 'Delete'} this chat for good? `
      + 'Its transcript, notes, files and results go with it.';
    trouble.hidden = !failure;
    trouble.textContent = failure;
  };

  return { node, draw };
}

/* ---------------------------------------------------------------- the bubbles */

/**
 * One event, as Bob shows it -- or null for the ones he does not.
 *
 * Intentionally not the panel's `renderEvent`: that one is a log, this one is
 * a conversation, and the difference is the point of having both. Prose gets a
 * bubble, work gets one thin line, results get nothing unless they failed, and
 * anything with a payload in it belongs in the tab.
 */
function bubble(app, event) {
  switch (event.type) {
    case 'goal':
      return el('div.bob-turn.from-me', null, event.text);
    case 'message':
      return el(`div.bob-turn.${event.role === 'user' ? 'from-me' : 'from-bob'}`, null,
                event.text);
    case 'call':
      return el('div.bob-did', null,
                el('span', { class: `bob-cost ${event.cost || 'none'}` },
                   event.cost === 'gpu' ? '$' : event.cost === 'long' ? '⏱' : '·'),
                `${event.name}${brief(event.arguments)}`);
    case 'result':
      // Only the failures. A result that worked has already been spoken about
      // in the sentence that follows it.
      return event.ok ? null : el('div.bob-did.bad', null,
        `${event.name || 'that'} failed: `
        + String((event.result && event.result.error) || 'no reason given').slice(0, 160));
    case 'note':
      return el('div.bob-did.note', null, `${event.kind}: ${event.text}`);
    case 'artifact':
      return el('div.bob-did.saved', null, `saved ${event.artifact.name}`,
                el('button.bob-link', {
                  title: 'Load it into the viewport',
                  onclick: () => app.loadArtifact(event.artifact).catch(() => {}),
                }, 'Open'));
    case 'scene':
      return el('div.bob-did', null, 'you handed over what was on screen');
    case 'search':
      return el('div.bob-did', null, `searched the web (${event.count})`);
    case 'approved':
      return el('div.bob-did', null, `you approved ${event.tool}`);
    case 'declined':
      return el('div.bob-did', null, `you said no to ${event.tool}`);
    case 'blocked':
      return el('div.bob-did.waiting', null, event.text);
    case 'failed':
      return el('div.bob-did.bad', null, event.text);
    case 'cancelled':
      return el('div.bob-did', null, 'you stopped it');
    case 'budget':
      return el('div.bob-did', null, 'you gave it more budget');
    case 'info':
    case 'update':
      return el('div.bob-did', null, event.text);
    default:
      return null;
  }
}

/**
 * Every argument, short enough to read at a glance.
 *
 * Scalars only, and long strings become their length: a gate is for deciding,
 * and a pasted sequence or a whole PDB in the middle of it hides the two
 * fields the decision actually turns on. The full arguments are one click
 * away in the Agent tab, which is where they belong.
 */
function spell(args) {
  if (!args || typeof args !== 'object') return '';
  return Object.entries(args)
    .map(([key, value]) => {
      if (value === null || value === undefined || value === '') return '';
      if (Array.isArray(value)) return `${key}=[${value.length}]`;
      if (typeof value === 'object') return `${key}={…}`;
      const text = String(value);
      return `${key}=${text.length > 32 ? `<${text.length} chars>` : text}`;
    })
    .filter(Boolean)
    .join('  ');
}

/** The one argument worth seeing without opening anything. */
function brief(args) {
  if (!args || typeof args !== 'object') return '';
  for (const key of ['pdb_id', 'file', 'query', 'job', 'scan', 'mode', 'name', 'text']) {
    if (args[key] !== undefined && args[key] !== '') {
      return ` ${String(args[key]).slice(0, 40)}`;
    }
  }
  return '';
}

/**
 * What Bob says before there is anything to say.
 *
 * Two states worth separating: he cannot work yet, or he can and nobody has
 * asked. The first is a door to the tab that fixes it, and the second is an
 * offer to resume -- which matters most right after a reload, when a campaign
 * that stopped to ask a question is sitting in the list with the question
 * still unanswered.
 */
function placeholder(into, app, configured, showTab) {
  clear(into);
  if (!configured) {
    const why = (app.agent.status && app.agent.status.why) || app.agent.unsupported
      || 'no model is set up yet';
    into.append(
      el('div.bob-turn.from-bob', null, `I can't answer yet: ${why}`),
      el('div.bob-empty', null,
         el('button.bob-link', { onclick: () => showTab('agent') }, 'Set me up'),
         ' in the Agent tab — it needs a key of your own.'));
    return;
  }

  into.append(el('div.bob-turn.from-bob', null,
    "I'm Bob. I can read what's on screen, fetch structures, design and "
    + 'check things, and tell you what the numbers mean. Ask me anything, or '
    + 'say what you want built.'));

  const earlier = ((app.agent.status && app.agent.status.campaigns) || [])
    .filter((entry) => !['cancelled'].includes(entry.status))
    .slice(0, 3);
  if (!earlier.length) return;

  const rows = earlier.map((entry) => {
    const name = entry.title || entry.id;
    if (asking.has(entry.id)) {
      // Asked where the row is, and nothing else on the row to press by mistake.
      return el('div.bob-resume', null,
        // The permanent part first: the row is narrow and clips on the right, so
        // it is the name that should be cut, not the warning.
        el('span', { title: `Delete “${name}” for good: its transcript, notes, files and `
          + 'results. This can’t be undone.' },
          `${entry.status === 'thinking' || entry.status === 'running' ? 'Stop and delete' : 'Delete for good'}: ${name}`),
        el('button.bob-link.danger', {
          onclick: () => remove(app, entry, into, configured, showTab),
        }, 'Delete'),
        el('button.bob-link', {
          onclick: () => { asking.delete(entry.id); placeholder(into, app, configured, showTab); },
        }, 'Keep'));
    }
    const working = entry.status === 'thinking' || entry.status === 'running';
    return el('div.bob-resume', null,
      el('button.bob-link', {
        title: entry.goal || '',
        onclick: () => app.openCampaign(entry.id).catch(() => {}),
      }, entry.pending ? 'Answer' : 'Resume'),
      el('span', null, name),
      entry.pending
        ? el('span.bob-flag', null, 'waiting for you')
        : el('span.bob-when', null, STATUS_WORD[entry.status] || entry.status),
      // Working or not: one that says it is working may be stalled, and deleting
      // it stops it first.
      el('button.bob-link.bob-delete', {
        title: working
          ? 'It says it is still working. Deleting it stops it, then removes its '
            + 'transcript, notes, files and results.'
          : 'Delete this conversation: its transcript, notes, files and results.',
        'aria-label': `Delete ${name}`,
        onclick: () => { asking.add(entry.id); placeholder(into, app, configured, showTab); },
      }, '×'));
  });
  into.append(el('div.bob-empty', null, 'Earlier:'), ...rows);
}

// Conversations waiting on "Delete it?". Module-level because `placeholder` is
// drawn again on every poll and would otherwise forget the question.
const asking = new Set();

async function remove(app, entry, into, configured, showTab) {
  try {
    await app.deleteCampaign(entry.id);
  } catch {
    // Whatever went wrong is on `app.agent.error`, which the box under the
    // conversation already shows.
  } finally {
    asking.delete(entry.id);
    placeholder(into, app, configured, showTab);
  }
}

/**
 * Keep Bob off the rotational landscape.
 *
 * The strip is docked over the bottom of the viewport and its height changes
 * -- three sizes, and a fourth on a phone -- so this measures it rather than
 * repeating the numbers. A `hidden` strip is `display:none` and measures zero,
 * which is the answer we want anyway; the attribute is watched as well as the
 * box, because not every engine reports a resize for an element that stopped
 * being rendered.
 */
function liftOverLandscape(container) {
  const strip = container.parentElement
    && container.parentElement.querySelector('.strip');
  if (!strip) return;
  const measure = () => {
    container.style.setProperty('--bob-lift', `${strip.offsetHeight || 0}px`);
  };
  if (typeof ResizeObserver === 'function') new ResizeObserver(measure).observe(strip);
  new MutationObserver(measure).observe(strip, { attributes: true,
                                                 attributeFilter: ['hidden', 'class'] });
  measure();
}
