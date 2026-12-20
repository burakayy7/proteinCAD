// The loop: one step at a time, written down before the next one starts.
//
// The port of `Agent` in `proteincad/agent.py`, and a close one on purpose.
// The states are the same, the budget means the same thing, the gate behaves
// the same way, and a campaign's record is replayable in the same way -- so
// the agent on the website is the agent on the laptop, and a bug fixed in one
// is a readable patch to the other.
//
//     perceive -> propose -> validate -> run -> measure -> decide -> repeat
//
// One `step()` is one model turn plus the tool calls it asked for. A step ends
// with text (the agent's turn is over), more tool calls (so the loop goes
// again), or a gate: something that costs money, which waits for a human.
//
// WHAT IS DIFFERENT HERE, AND IT IS ONE THING
//
// On a laptop the loop runs in a server thread and keeps going with every tab
// shut. Here it runs in the tab. Closing the tab stops the loop between steps
// -- never mid-write, because the record is saved before each step and the
// step that was in flight is simply not taken.
//
// What that costs is less than it sounds, and the panel says so rather than
// pretending otherwise. GPU jobs are queued server-side and keep running with
// the tab shut; what stops is the agent noticing they finished. Reopening the
// campaign picks it up where it is -- `wait_for` is called again, the job is
// already done, and the campaign carries on. What it genuinely costs is an
// unattended overnight run, which needs the local agent.

import * as llm from './llm.js';
import {
  BLOCKED, CANCELLED, FAILED, IDLE, RUNNING, THINKING,
} from './store.js';
import {
  NeedsApproval, ToolError, approvalKey, costOf, runTool, schemas,
} from './tools.js';

/** A reply big enough to be a structure file is a file, not a tool result. */
const MAX_RESULT_CHARS = 24_000;

// ---------------------------------------------------------------- stop check
//
// A turn that ends in text ends the campaign: the loop cannot tell a goal met
// from a goal given up on, because both are well-written paragraphs. Measured
// 30 Nov over twelve campaigns, the second kind is common -- four failed
// attempts at one method and a report; a refusal that was one wrong field and a
// question ("May I use X instead?") with "if not, I will leave it stopped" for a
// default. Both times the person supplied the next idea, and both times the
// agent already held the tools for it.
//
// So a working exchange does not end on its first piece of prose. It gets a
// STOP CHECK: a short note that is not the person, pointing at the section of
// the instructions that says what to do, on a turn that thinks at full depth.
// If the reply to that is another question asking leave, one more push, harder.
// Then it ends: this is a second look, not a loop, and a person's own message
// starts the count again.
//
// The text is the same, word for word, as in proteincad/agent.py -- a check
// test compares them. The reasoning lives once, in the shared instructions,
// under STOP CHECK.
export const STOP_CHECK_AFTER_CALLS = 6;   // tool calls in this exchange before it applies
export const MAX_PUSHES = 2;               // per exchange; a person's message resets it
export const STOP_CHECK = '[proteinCAD, not the person] Stop check. You have ended your '
  + 'turn. Before that is final, do the STOP CHECK in your instructions, at full depth: '
  + 'name what stopped you, find the route you have not tried, and take it with a tool '
  + 'call. Reply in one line only if the goal is met, or the one thing left is the '
  + "person's alone to decide.";
export const ASKED_AGAIN = '[proteinCAD, not the person] You asked for permission again. '
  + "The person's veto is the approval gate on spending, and nothing in the goal or its "
  + 'gates stops what you proposed. Do it now, and say in your next message what you '
  + 'changed and why. If you believe it changes the goal or a gate, name the sentence of '
  + 'the goal it would change, in one line, and stop.';
export const ASKS_LEAVE = new RegExp(
  "\\b(may i|should i|shall i|can i|could i|would you like|do you want|want me to|"
  + 'would you prefer|is that (ok|okay|acceptable)|are you (ok|happy) with|'
  + "if (you (agree|approve|prefer|want|would like)|not, i)|"
  + "(i'?ll|i will) (leave|hold|stop|wait|pause)|awaiting your|let me know|"
  + 'with your (approval|permission|go-ahead))\\b', 'i');

/** Tool calls and pushes since a person last spoke. */
export function exchangeOf(state) {
  state.exchange = state.exchange || { calls: 0, pushes: 0 };
  return state.exchange;
}

/**
 * The note to push back with, or '' when this turn really is the end. Short
 * exchanges -- a question and an answer -- are not working campaigns.
 */
export function stopCheckFor(state, text) {
  const exchange = exchangeOf(state);
  if (Number(exchange.pushes || 0) >= MAX_PUSHES) return '';
  if (Number(exchange.calls || 0) < STOP_CHECK_AFTER_CALLS) return '';
  if (Number(exchange.pushes || 0) === 0) return STOP_CHECK;
  return ASKS_LEAVE.test(String(text || '').slice(-700)) ? ASKED_AGAIN : '';
}

export class Agent {
  constructor(campaign, context, model, instructions) {
    this.campaign = campaign;
    this.context = context;
    this.model = model;
    this.instructions = instructions;
    this.stopping = new AbortController();
  }

  stop() {
    this.stopping.abort();
  }

  /**
   * Step until the agent has nothing to do without a human.
   *
   * Each iteration is one model turn. The loop exits on text with no tool
   * calls (the person's turn), on a gate, on the budget, or on a failure --
   * and every one of those is recorded before this returns.
   */
  async run() {
    for (;;) {
      if (this.campaign.cancelled || this.stopping.signal.aborted) return;
      const reason = this.campaign.overBudget();
      if (reason) {
        await this.block(reason);
        return;
      }
      try {
        if (!await this.step()) return;
      } catch (error) {
        if (error instanceof llm.LlmError) {
          await this.fail(error.message);
          return;
        }
        // A bug in here, not a refused request. Recorded and rethrown, so the
        // campaign survives it and the console still shows the stack.
        await this.fail(`${error.name}: ${error.message}`);
        throw error;
      }
    }
  }

  /** One model turn. True to keep going, false to stop and wait. */
  async step() {
    const state = this.campaign.state;

    // An open batch is finished first: the API requires an output for every
    // call it asked for, so a batch left half-done by an approval gate
    // resumes here rather than starting over.
    if (state.batch && state.batch.length) {
      if (!await this.finishBatch()) return false;
      return true;
    }

    // A thread belongs to the model that made it. Changing model clears the
    // campaigns in memory; one loaded afterwards is caught here.
    const model = this.model.settings ? this.model.settings.model : '';
    if (state.thread_model && state.thread_model !== model) state.response_id = '';

    const items = await this.inputItems();
    if (!items.length && state.response_id) {
      // Nothing new to say and the thread is where we left it: the turn is
      // over. This is what keeps `run()` from spinning.
      await this.idle();
      return false;
    }

    state.status = THINKING;
    await this.campaign.save();

    // A turn that follows a stop check thinks at full depth, whatever the
    // person set for the rest: that is the turn the check exists for.
    const effort = state.boost ? 'high' : '';
    state.boost = false;
    let reply;
    const previous = state.response_id || '';
    const thread = previous && this.model.clientThread
      ? await this.campaign.loadThread() : null;
    const ask = (input) => this.model.respond({
      instructions: this.instructions,
      items: input,
      tools: schemas(),
      previousId: state.response_id || '',
      thread: state.response_id ? thread : null,
      signal: this.stopping.signal,
      effort,
    });
    try {
      reply = await ask(items);
    } catch (error) {
      if (!(error instanceof llm.LlmThreadGone)) throw error;
      // The thread expired or cannot be continued. The record is the record:
      // replay it and carry on, which is why this is not an error.
      await this.campaign.append({
        type: 'info',
        text: "the model's thread could not be continued; replaying the campaign record",
      });
      state.response_id = '';
      reply = await ask(await this.transcript());
    }

    if (reply.thread) await this.campaign.saveThread(reply.thread);
    state.response_id = reply.stored ? reply.id : '';
    state.thread_model = model;
    state.spent.turns = Number(state.spent.turns || 0) + 1;
    state.spent.searches = Number(state.spent.searches || 0) + reply.searches;
    for (const [key, value] of Object.entries(reply.usage)) {
      state.usage[key] = Number(state.usage[key] || 0) + Number(value);
    }
    await this.campaign.save();

    for (const note of reply.notices || []) {
      await this.campaign.append({ type: 'info', text: note });
    }
    if (reply.text) {
      await this.campaign.append({ type: 'message', role: 'assistant', text: reply.text });
    }
    for (const update of reply.updates || []) {
      await this.campaign.append({ type: 'update', text: update });
    }
    if (reply.searches) {
      await this.campaign.append({ type: 'search', count: reply.searches });
    }

    if (!reply.calls.length) {
      if (reply.truncated) {
        await this.block(`the model stopped mid-answer: ${reply.why_incomplete
          || 'the reply hit a limit'}. Continue the campaign to let it finish.`);
        return false;
      }
      const push = stopCheckFor(state, reply.text);
      if (push) {
        await this.pushBack(push);
        return true;
      }
      await this.idle();
      return false;
    }

    state.batch = reply.calls.map((call) => ({
      call_id: call.call_id, name: call.name, arguments: call.arguments,
    }));
    state.status = RUNNING;
    await this.campaign.save();
    for (const call of reply.calls) {
      const args = readable(call.arguments);
      await this.campaign.append({
        type: 'call',
        call_id: call.call_id,
        name: call.name,
        arguments: args,
        cost: costOf(this.context, call.name, args),
      });
    }
    return this.finishBatch();
  }

  /**
   * Decline to let a working campaign end on its first paragraph.
   *
   * Logged as its own event, so the person reading the campaign can see it
   * happened and why the next turn exists, and replayed from that event if the
   * provider's thread is lost -- a nudge that only lived in the queue would
   * vanish from a replay and leave the agent's next move unexplained.
   */
  async pushBack(note) {
    const state = this.campaign.state;
    const exchange = exchangeOf(state);
    exchange.pushes = Number(exchange.pushes || 0) + 1;
    await this.campaign.append({
      type: 'nudge',
      text: `stop check: asked to keep going (${exchange.pushes} of ${MAX_PUSHES})`,
      prompt: note,
    });
    state.unsent = state.unsent || [];
    state.unsent.push(llm.userMessage(note));
    state.boost = true;
    await this.campaign.save();
  }

  /**
   * Run whatever in the current batch has no answer yet.
   *
   * Returns false when something is waiting on a human. The outputs stay in
   * the batch until the next model turn consumes them, so an approval
   * arriving ten minutes later resumes exactly here.
   */
  async finishBatch() {
    const state = this.campaign.state;
    for (const call of state.batch || []) {
      if (call.output !== undefined) continue;
      if (this.campaign.cancelled || this.stopping.signal.aborted) return false;

      const args = parseArguments(call.arguments);
      if (typeof args === 'string') {       // unparseable: tell the model so
        await this.answer(call, { error: args }, false);
        continue;
      }

      const cost = costOf(this.context, call.name, args);

      // A campaign started with "do not ask me" pre-approves its own requests.
      // The budget is what stops it, not the gate -- which is why raising one
      // is a separate decision from skipping the other.
      if (state.auto_approve && cost === 'gpu') {
        const key = approvalKey(call.name, args);
        state.approved = state.approved || [];
        if (!state.approved.includes(key)) state.approved.push(key);
      }
      this.context.approved = new Set(state.approved || []);

      let result;
      try {
        result = await runTool(this.context, call.name, args);
      } catch (error) {
        if (error instanceof NeedsApproval) {
          state.pending = {
            call_id: call.call_id,
            tool: error.tool,
            arguments: error.arguments,
            why: error.why,
            key: approvalKey(error.tool, error.arguments),
          };
          await this.block(`${error.tool} needs your approval: ${error.why}`);
          return false;
        }
        if (error instanceof ToolError) {
          await this.answer(call, { error: error.message }, false);
          continue;
        }
        // A tool raising something unplanned is this code's bug, but the
        // campaign should not die of it: the model is told, and the type is in
        // the record for whoever reads it later.
        await this.answer(call, { error: `${error.name}: ${error.message}` }, false);
        continue;
      }

      // Only a call that actually ran counts as GPU work. A failed one still
      // counts as a tool call -- see `answer`.
      if (cost === 'gpu') {
        state.spent.gpu_jobs = Number(state.spent.gpu_jobs || 0) + 1;
        // An approval pays for one run. It used to stay in the list for good, so a
        // model that issued the same submission twice in one turn -- Bob did, 8
        // designs each -- was asked once and billed twice, the second time with
        // nobody having been shown it. A call that failed keeps its approval:
        // retrying what never ran is not a new charge.
        const spent = approvalKey(call.name, args);
        state.approved = (state.approved || []).filter((key) => key !== spent);
      }
      this.remember(call.name, result);
      await this.answer(call, result, true);
    }

    // Everything answered. The outputs become the next turn's input, ahead of
    // anything a person said while the tools were running.
    state.unsent = [
      ...(state.batch || []).map((call) => llm.functionOutput(call.call_id, call.output)),
      ...(state.unsent || []),
    ];
    state.batch = [];
    await this.campaign.save();
    return true;
  }

  /* --------------------------------------------------------- bookkeeping */

  /** Keep the handles a person will want to click on. */
  remember(name, result) {
    const state = this.campaign.state;
    if (result && result.job && ['submit_design', 'fold_design'].includes(name)) {
      state.jobs = state.jobs || [];
      if (!state.jobs.includes(result.job)) state.jobs.push(result.job);
    }
    if (result && result.scan && name === 'scan_landscape') {
      state.scans = state.scans || [];
      if (!state.scans.includes(result.scan)) state.scans.push(result.scan);
    }
  }

  /**
   * Give one call its answer, and charge the budget for having made it.
   *
   * Every call that reached a tool is charged, successful or not. The budget
   * has to bound *attempts*: a model that has found a call it can get wrong
   * will make it again, and a counter that only moved on success would let
   * that run until the tokens ran out instead of until the budget did.
   */
  async answer(call, result, ok) {
    const state = this.campaign.state;
    state.spent.tool_calls = Number(state.spent.tool_calls || 0) + 1;
    const exchange = exchangeOf(state);
    exchange.calls = Number(exchange.calls || 0) + 1;
    call.output = truncate(JSON.stringify(result));
    await this.campaign.append({
      type: 'result',
      call_id: call.call_id,
      name: call.name,
      ok,
      // The event log is what a person reads, so it carries the shape of the
      // answer rather than the whole of it. The full result went to the model;
      // the artifacts and files are in the workspace either way.
      result: summarise(result),
    });
  }

  /**
   * What is new since the model last spoke, taken rather than read.
   *
   * With a stored thread this is only the new items; without one it is the
   * whole transcript, replayed from the log. Both come from the same record --
   * the difference is an upload, not a source of truth.
   */
  async inputItems() {
    const state = this.campaign.state;
    if (!state.response_id) {
      state.unsent = [];
      await this.campaign.save();
      return this.transcript();
    }
    const items = [...(state.unsent || [])];
    if (items.length) {
      state.unsent = [];
      await this.campaign.save();
    }
    return items;
  }

  /** The campaign, as model input, replayed from the event log. */
  async transcript() {
    const items = [];
    const pending = new Map();
    for (const event of await this.campaign.events(0, 10_000)) {
      const kind = event.type;
      if (kind === 'goal') {
        items.push(llm.userMessage(event.text));
      } else if (kind === 'scene') {
        items.push(llm.userMessage('What is on screen in the viewer right now:\n'
          + JSON.stringify(event.scene).slice(0, 8000)));
      } else if (kind === 'handover') {
        items.push(llm.userMessage('Every structure on screen has been copied into your '
          + 'workspace, so you can open it by name right now -- nobody needs to send it '
          + `to you: ${(event.files || []).join(', ')}`));
      } else if (kind === 'message' && event.role === 'user') {
        items.push(llm.userMessage(event.text));
      } else if (kind === 'nudge') {
        items.push(llm.userMessage(event.prompt));
      } else if (kind === 'message') {
        items.push(llm.assistantMessage(event.text));
      } else if (kind === 'call') {
        const call = llm.functionCall(event.call_id, event.name,
                                      JSON.stringify(event.arguments || {}));
        pending.set(event.call_id, call);
        items.push(call);
      } else if (kind === 'result') {
        // Replayed from the summary: the full result is in the workspace, and
        // a replay that re-uploaded every PDB would be larger than the
        // campaign. The summary is what the model needs to remember seeing.
        if (pending.has(event.call_id)) {
          items.push(llm.functionOutput(event.call_id,
                                        truncate(JSON.stringify(event.result))));
          pending.delete(event.call_id);
        }
      } else if (kind === 'declined') {
        if (pending.has(event.call_id)) {
          items.push(llm.functionOutput(event.call_id,
                                        JSON.stringify({ declined: event.text })));
          pending.delete(event.call_id);
        }
      }
    }

    // A call with no output would make the next request invalid: the API
    // insists every function_call it is shown has an answer. One can be left
    // over when the tab was closed between running a tool and writing its
    // result -- which is exactly the case this agent has and the server's
    // does not, so it matters more here.
    for (const callId of pending.keys()) {
      items.push(llm.functionOutput(callId, JSON.stringify({
        error: 'this tab was closed before the call finished; its result is lost',
      })));
    }
    return items;
  }

  /* ----------------------------------------------------------- end states */

  async idle() {
    this.campaign.state.status = IDLE;
    this.campaign.state.pending = null;
    await this.campaign.save();
  }

  async block(why) {
    this.campaign.state.status = BLOCKED;
    this.campaign.state.error = why;
    await this.campaign.save();
    await this.campaign.append({ type: 'blocked', text: why });
  }

  async fail(why) {
    const state = this.campaign.state;
    state.status = FAILED;
    state.error = why;
    // Start the next attempt from the log rather than from the provider's
    // thread. A turn that failed may have left items sent-but-unanswered or
    // answered-but-unsent, and the event log is the only copy that is
    // certainly complete and certainly consistent.
    state.response_id = '';
    state.unsent = [];
    await this.campaign.save();
    await this.campaign.append({ type: 'failed', text: why });
  }
}

/* ------------------------------------------------------------------ helpers */

/** The model's arguments, parsed. A string back is the error to report. */
export function parseArguments(raw) {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) return raw;
  let parsed;
  try {
    parsed = JSON.parse(raw || '{}');
  } catch (error) {
    return `those arguments are not valid JSON (${error.message}); send them again`;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return 'arguments have to be a JSON object';
  }
  return parsed;
}

function readable(raw) {
  const parsed = parseArguments(raw);
  return typeof parsed === 'string' ? { unparsed: String(raw).slice(0, 400) } : parsed;
}

export function truncate(text) {
  const value = String(text === undefined ? '' : text);
  if (value.length <= MAX_RESULT_CHARS) return value;
  return `${value.slice(0, MAX_RESULT_CHARS)}\n…truncated at ${MAX_RESULT_CHARS} characters. `
    + 'Ask for a narrower slice of this, or read it with a tool that summarises.';
}

/** A result as the event log keeps it: shapes, not payloads. */
export function summarise(result) {
  if (!result || typeof result !== 'object' || Array.isArray(result)) {
    return { value: truncate(String(result)) };
  }
  const out = {};
  for (const [key, value] of Object.entries(result)) {
    if (typeof value === 'string' && value.length > 600) {
      out[key] = `<${value.length} characters>`;
    } else if (Array.isArray(value) && value.length > 24) {
      out[key] = [...value.slice(0, 24), `…${value.length - 24} more`];
    } else {
      out[key] = value;
    }
  }
  return out;
}

/* -------------------------------------------------------------- the driver */

/**
 * One campaign at a time, and never two loops on one record.
 *
 * `wait_for` blocks for minutes, and a second loop stepping the same campaign
 * would interleave turns and corrupt the batch. Same rule as the thread map in
 * AgentStore; simpler here, because a tab has one of everything.
 */
export class Driver {
  constructor() {
    this.running = new Map();
  }

  /** Start this campaign's loop if it is not already going. */
  wake(campaign, context, model, instructions, onChange = () => {}) {
    const id = campaign.id;
    if (this.running.has(id)) return this.running.get(id).promise;
    if (campaign.state.status === CANCELLED) return Promise.resolve();

    const agent = new Agent(campaign, context, model, instructions);
    const tick = setInterval(onChange, 1000);
    const promise = agent.run()
      .catch(() => { /* already recorded by fail() */ })
      .finally(async () => {
        clearInterval(tick);
        this.running.delete(id);
        onChange();
        // A message or an approval that arrived while this was finishing would
        // otherwise sit unread until something else poked the campaign.
        if (campaign.state.status === IDLE && (campaign.state.unsent || []).length) {
          this.wake(campaign, context, model, instructions, onChange);
        }
      });
    this.running.set(id, { agent, promise });
    return promise;
  }

  busy(id) {
    return this.running.has(id);
  }

  stop(id) {
    const entry = this.running.get(id);
    if (entry) entry.agent.stop();
  }
}

export { BLOCKED, CANCELLED, FAILED, IDLE, RUNNING, THINKING };
