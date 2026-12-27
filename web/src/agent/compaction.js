// Compacting a campaign's conversation, without asking a model to summarise it.
//
// The same thing, to the letter, as proteincad/compaction.py -- read that file
// for why a compaction is a replay of the record and not a summary written by a
// model, and for what is kept. The two have to fold the same log the same way,
// because the agent in the page and the agent on the laptop are one agent with
// two homes; tools/check_agent.mjs renders one log in both and compares them.

import * as llm from './llm.js';

export const MAX_RESULT_CHARS = 24_000;
export const HARD_TOKENS = 90_000;
export const SOFT_SHARE = 0.45;
export const COLD_SECONDS = 300;
export const KEEP_CALLS = 10;
export const MIN_OLD_CALLS = 6;
export const MIN_SAVING = 0.25;
export const FULL_LINES = 60;
export const LINE_CHARS = 320;
export const TERSE_CHARS = 110;
export const ARGUMENT_CHARS = 140;
export const NOTE_CHARS = 1500;
export const SAID_CHARS = 500;
export const KEPT_PLAYBOOKS = 2;

export const HEADER = '[proteinCAD, not the person] The conversation was compacted to keep every turn '
  + 'cheap and clear. This is what happened before your most recent steps, oldest '
  + 'first: each tool call with the part of its answer that matters, and your own '
  + 'notes in full. Nothing is lost from the campaign -- files are in your workspace '
  + '(`list_library`), results and notes in `read_record`, jobs in `job_status`. '
  + 'Look a thing up again when you need a number that is not here; do not quote one '
  + 'that is not on this page or in a recent answer.';
export const CONTINUED = '[proteinCAD, not the person] Earlier work, compacted (continued):';

const FIRST_KEYS = ['error', 'refused', 'verdict', 'reads_as', 'status', 'job', 'scan',
  'saved', 'file', 'name', 'ok', 'accepted', 'reading', 'summary', 'message'];

function query() {
  return typeof globalThis.location === 'object' && globalThis.location
    ? String(globalThis.location.search || '') : '';
}

/**
 * The limit, in conversation tokens: `?compact_at=N` in the page's address, and
 * `?compact=0` (or `compact_at=0`) for never. Python reads the same from
 * `PROTEINCAD_AGENT_COMPACT_AT`.
 */
export function hardLimit() {
  const where = query();
  if (/[?&]compact=(?:0|off|false|no)(?:&|$)/.test(where)) return 0;
  const found = /[?&]compact_at=([^&]*)/.exec(where);
  if (!found) return HARD_TOKENS;
  const raw = decodeURIComponent(found[1]).trim().toLowerCase();
  if (['0', 'off', 'false', 'no'].includes(raw)) return 0;
  const value = Number.parseInt(raw, 10);
  return Number.isFinite(value) && value > 0 ? value : HARD_TOKENS;
}

export function enabled() {
  return hardLimit() > 0;
}

export function softLimit(hard) {
  return Math.trunc(hard * SOFT_SHARE);
}

export function truncate(text) {
  const value = String(text === undefined ? '' : text);
  if (value.length <= MAX_RESULT_CHARS) return value;
  return `${value.slice(0, MAX_RESULT_CHARS)}\n…truncated at ${MAX_RESULT_CHARS} characters. `
    + 'Ask for a narrower slice of this, or read it with a tool that summarises.';
}

/** Is a conversation of this many tokens, after this many idle seconds, to be compacted? */
export function due(conversation, idle, hard) {
  if (hard <= 0 || conversation < softLimit(hard)) return false;
  return conversation >= hard || idle >= COLD_SECONDS;
}

/* ------------------------------------------------------------- the lines */

/** The arguments with their keys in order, so two spellings of one call agree. */
export function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object') {
    return `{${Object.keys(value).sort()
      .map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`;
  }
  return JSON.stringify(value) ?? 'null';
}

function number(value) {
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (Number.isInteger(value) && Math.abs(value) < 1e15) return String(value);
  if (Math.abs(value) >= 1000) return String(Math.floor(value + 0.5));
  if (Math.abs(value) < 1e-4) return value.toExponential(2);
  return String(Number(value.toPrecision(4)));
}

function clip(text, limit) {
  const flat = String(text).split(/\s+/).filter(Boolean).join(' ');
  return flat.length <= limit ? flat : `${flat.slice(0, limit - 1).trimEnd()}…`;
}

function scalar(value) {
  return ['boolean', 'number', 'string'].includes(typeof value);
}

function show(value) {
  if (value === null || value === undefined) return 'null';
  if (typeof value === 'boolean' || typeof value === 'number') return number(value);
  if (typeof value === 'string') return JSON.stringify(clip(value, 120));
  if (Array.isArray(value)) {
    if (value.length <= 3 && value.every(scalar)) return `[${value.map(show).join(',')}]`;
    return `[${value.length}]`;
  }
  if (typeof value === 'object') {
    const keys = Object.keys(value);
    return `{${keys.slice(0, 6).join(',')}${keys.length > 6 ? '…' : ''}}`;
  }
  return clip(String(value), 60);
}

/**
 * The part of an answer that a later turn needs, in at most `limit` characters.
 * Scalars in full, lists by length, mappings by their keys; the keys that carry a
 * verdict first, and a refusal gets room, because the point of keeping it is that
 * it is read.
 */
export function digest(result, limit = LINE_CHARS) {
  if (!result || typeof result !== 'object' || Array.isArray(result)) {
    return clip(show(result), limit);
  }
  const order = [...FIRST_KEYS.filter((key) => key in result),
    ...Object.keys(result).filter((key) => !FIRST_KEYS.includes(key))];
  const parts = [];
  let used = 0;
  for (const key of order) {
    const value = result[key];
    let part = `${key}=${show(value)}`;
    if ((key === 'error' || key === 'refused') && typeof value === 'string') {
      part = `${key}=${JSON.stringify(clip(value, Math.max(limit - 20, 120)))}`;
    }
    if (used + part.length + 2 > limit && parts.length) {
      parts.push('…');
      break;
    }
    parts.push(part);
    used += part.length + 2;
  }
  return clip(parts.join('; '), limit + 24);
}

function argumentsText(args) {
  return clip(canonical(args || {}), ARGUMENT_CHARS);
}

/* ---------------------------------------------------------- the planning */

/**
 * Where the line would go now: the sequence number before the `keep`-th newest
 * call. 0 when there is not enough older work to be worth folding, or when the
 * line would not move forward.
 */
export function plan(events, through = 0, keep = KEEP_CALLS) {
  const calls = events.filter((event) => event.type === 'call');
  if (calls.length - keep < MIN_OLD_CALLS) return 0;
  const line = Number(calls[calls.length - keep].seq || 0) - 1;
  return line > through ? line : 0;
}

/* ------------------------------------------------------------- the render */

/**
 * The campaign as model input, from the event log. With `through` 0 this is the
 * replay the agent has always done; past it, everything at or before that
 * sequence number is folded, and everything after is as it was. `whole` maps a
 * call id to the answer exactly as it was sent: the newest answers are the ones
 * the model has not read yet, and a replay is no moment to shorten them.
 */
export function render(events, through = 0, whole = {}) {
  const items = [];
  const pending = new Map();

  // Pair every call with its answer first: a parallel batch writes its calls
  // and then its results, so a result can fall on the other side of the line.
  const answers = new Map();
  for (const event of events) {
    if (event.type === 'result') answers.set(event.call_id, ['result', event]);
    else if (event.type === 'declined' && !answers.has(event.call_id)) {
      answers.set(event.call_id, ['declined', event]);
    }
  }

  const old = events.filter((event) => event.type === 'call' && Number(event.seq || 0) <= through);
  const oldIds = through ? new Set(old.map((event) => event.call_id)) : new Set();
  const skillsSeen = events.filter((event) => event.type === 'skills'
    && Number(event.seq || 0) <= through);
  const keptSkills = new Set(skillsSeen.slice(-KEPT_PLAYBOOKS).map((event) => event.seq));

  const lines = [];
  const progress = { first: true, number: 0 };

  const flush = () => {
    if (!lines.length) return;
    const head = progress.first ? HEADER : CONTINUED;
    progress.first = false;
    items.push(llm.userMessage(`${head}\n${lines.join('\n')}`));
    lines.length = 0;
  };

  const lineFor = (call) => {
    progress.number += 1;
    const full = progress.number > old.length - FULL_LINES;
    const [kind, answer] = answers.get(call.call_id) || [null, null];
    const head = `${progress.number}. ${call.name} ${argumentsText(call.arguments)}`;
    let body;
    if (kind === 'result') {
      const { result } = answer;
      if (answer.ok === false) {
        const error = result && typeof result === 'object' ? result.error : result;
        const again = result && typeof result === 'object' && result.repeated
          ? ' (refused again)' : '';
        body = `REFUSED${again}: ${clip(error, full ? LINE_CHARS - 40 : TERSE_CHARS)}`;
      } else {
        body = `ok: ${full ? digest(result) : digest(result, TERSE_CHARS)}`;
      }
    } else if (kind === 'declined') {
      body = `declined by the person: ${clip(answer.text || '', 200)}`;
    } else {
      body = 'no answer was recorded';
    }
    const line = `${head} -> ${body}`;
    return full ? line : clip(line, TERSE_CHARS + 60);
  };

  for (const event of events) {
    const kind = event.type;
    const seq = Number(event.seq || 0);
    const folded = Boolean(through) && seq <= through;
    if (lines.length && !folded) flush();      // the fold ends where the line does

    if (kind === 'goal') {
      flush();
      items.push(llm.userMessage(event.text));
    } else if (kind === 'message' && event.role === 'user') {
      flush();
      items.push(llm.userMessage(event.text));
    } else if (kind === 'scene') {
      if (folded) {
        const size = JSON.stringify(event.scene).length;
        lines.push(`- the viewer showed a scene (${size} characters left out; `
          + '`current_scene` says what is on screen now)');
      } else {
        flush();
        items.push(llm.userMessage('What is on screen in the viewer right now:\n'
          + JSON.stringify(event.scene).slice(0, 8000)));
      }
    } else if (kind === 'handover') {
      if (folded) {
        lines.push(`- files handed over from the viewer: ${(event.files || []).join(', ')}`);
      } else {
        flush();
        items.push(llm.userMessage('Every structure on screen has been copied into your '
          + 'workspace, so you can open it by name right now -- nobody needs to send it '
          + `to you: ${(event.files || []).join(', ')}`));
      }
    } else if (kind === 'nudge') {
      if (!folded) {
        flush();
        items.push(llm.userMessage(event.prompt));
      }
    } else if (kind === 'skills') {
      if (folded && !keptSkills.has(event.seq)) {
        lines.push(`- playbooks loaded earlier: ${(event.names || []).join(', ')} `
          + '(`load_skill` reads one again)');
      } else {
        flush();
        items.push(llm.userMessage(event.prompt));
      }
    } else if (kind === 'message') {
      if (folded) {
        lines.push(`- you said: ${clip(event.text || '', SAID_CHARS)}`);
      } else {
        flush();
        items.push(llm.assistantMessage(event.text));
      }
    } else if (kind === 'call') {
      if (oldIds.has(event.call_id)) {
        const [kindOf, answer] = answers.get(event.call_id) || [null, null];
        const args = event.arguments || {};
        if (event.name === 'record_note' && kindOf === 'result' && answer.ok) {
          // What the agent wrote down is what it will want back, so it is the one
          // thing kept whole.
          lines.push(`- NOTE (${args.kind || 'note'}): ${clip(args.text || '', NOTE_CHARS)}`);
        } else {
          lines.push(lineFor(event));
        }
      } else {
        flush();
        const call = llm.functionCall(event.call_id, event.name,
                                      JSON.stringify(event.arguments || {}));
        pending.set(event.call_id, call);
        items.push(call);
      }
    } else if (kind === 'result') {
      if (oldIds.has(event.call_id)) continue;
      if (pending.has(event.call_id)) {
        const output = Object.hasOwn(whole, event.call_id)
          ? whole[event.call_id] : truncate(JSON.stringify(event.result));
        items.push(llm.functionOutput(event.call_id, output));
        pending.delete(event.call_id);
      }
    } else if (kind === 'declined') {
      if (oldIds.has(event.call_id)) continue;
      if (pending.has(event.call_id)) {
        items.push(llm.functionOutput(event.call_id, JSON.stringify({ declined: event.text })));
        pending.delete(event.call_id);
      }
    }
  }
  flush();

  // A call with no output would make the next request invalid: the API insists
  // every function_call it is shown has an answer. One can be left over when the
  // tab was closed between running a tool and writing its result -- which is
  // exactly the case this agent has and the server's does not.
  for (const callId of pending.keys()) {
    items.push(llm.functionOutput(callId, JSON.stringify({
      error: 'this tab was closed before the call finished; its result is lost',
    })));
  }
  return items;
}

/** About how many tokens these are, counting four characters to one. */
export function size(items) {
  return Math.ceil(JSON.stringify(items).length / 4);
}
