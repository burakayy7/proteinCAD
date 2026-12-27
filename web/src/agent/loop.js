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

import * as compaction from './compaction.js';
import * as llm from './llm.js';
import {
  BLOCKED, CANCELLED, FAILED, IDLE, RUNNING, THINKING,
} from './store.js';
import {
  NeedsApproval, ToolError, approvalKey, costOf, gpuJobsIn, runTool, schemas,
} from './tools.js';

/** A reply big enough to be a structure file is a file, not a tool result. */
const MAX_RESULT_CHARS = compaction.MAX_RESULT_CHARS;
const { truncate } = compaction;
export { truncate };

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

// ------------------------------------------------------- repeated refusals
//
// 30 Nov: one campaign sent the same `submit_design` fifteen times, and every one
// was refused with the same sentence, until the turn budget ended it. Each repeat
// cost a whole model turn -- the instructions, the tools and the thread, some 60k
// tokens or more -- to be told again what the first answer already said. The budget
// counts turns, tool calls and GPU jobs, and none of them can tell a campaign that
// is working from one that is going nowhere.
//
// So the loop remembers what it has refused. Identical means the same tool, the
// same arguments and the same refusal: a call whose answer changed is a call the
// world changed under, and starts again. Counted per exchange, so a person's
// message gives it a clean slate, and cleared by a success.
//
//     2nd   run it, and say on the answer that this was the second time
//     3rd   do not run it; the answer is the one it has already got, and says so
//     4th   the model has not read the answer: stop, and hand it to the person
//
// The words are the same, one for one, as in proteincad/agent.py -- a check test
// compares them.
export const REPEAT_NOTE_AT = 2;
export const REPEAT_SKIP_AT = 3;
export const REPEAT_STOP_AT = 4;

export function repeatNote(count) {
  return `[proteinCAD] This exact call has now been refused ${count} times with this `
    + 'same answer. Sending it again cannot change it: read the refusal, change '
    + 'what you send, or use another route.';
}

export function repeatSkipped(count) {
  const ending = count >= REPEAT_STOP_AT
    ? 'This campaign is stopped for the person to decide.'
    : 'One more identical call stops this campaign for them.';
  return `[proteinCAD] Not run. This exact call was refused ${count - 1} times with `
    + 'the answer above, and a call does not get a different answer by being '
    + 'sent again. Change the arguments, use another tool, or stop and tell the '
    + `person what is blocking you. ${ending}`;
}

export function repeatStopped(name, count) {
  return `the agent sent the same \`${name}\` call ${count} times and it was refused the `
    + 'same way each time. Read the refusal in the record; say what to change, '
    + 'or what route to take, and it carries on.';
}

const { canonical } = compaction;

function fnv(text, seed) {
  let hash = seed;
  for (const byte of new TextEncoder().encode(text)) {
    hash = Math.imul(hash ^ byte, 0x01000193) >>> 0;
  }
  return hash.toString(16).padStart(8, '0');
}

/**
 * The call, whatever order its arguments were written in. A digest rather than
 * the arguments: a fold job's are kilobytes, and this is kept in the campaign
 * for as long as the exchange lasts.
 */
export function refusalKey(name, args) {
  const text = canonical(args);
  return `${name}|${text.length}|${fnv(text, 0x811c9dc5)}${fnv(text, 0x9e3779b1)}`;
}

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
          // The person pressed Stop (or Delete) while the model was answering: the
          // request was aborted on purpose, and recording it as a failure would
          // overwrite "stopped" with an error they did not cause.
          if (this.stopping.signal.aborted || this.campaign.cancelled) {
            await this.stoppedMidTurn();
            return;
          }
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

    await this.maybeCompact();

    // What this turn takes off the queue, kept so that a turn that is stopped
    // before its reply lands can put it back: the next one still owes the model
    // those answers.
    this.taken = [...(state.unsent || [])];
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

    if (this.campaign.cancelled || this.stopping.signal.aborted) {
      await this.stoppedMidTurn();
      return false;
    }

    if (reply.thread) await this.campaign.saveThread(reply.thread);
    state.response_id = reply.stored ? reply.id : '';
    state.thread_model = model;
    // What produced this turn, so that chats can be compared later.
    state.effort = effort || (this.model.settings || {}).effort || '';
    state.prompt_id = fingerprint(this.instructions + JSON.stringify(schemas()));
    if (reply.text) state.last_reply = reply.text.slice(0, 300);
    state.spent.turns = Number(state.spent.turns || 0) + 1;
    state.spent.searches = Number(state.spent.searches || 0) + reply.searches;
    for (const [key, value] of Object.entries(reply.usage)) {
      state.usage[key] = Number(state.usage[key] || 0) + Number(value);
    }
    // What this turn read, and when: the two numbers `maybeCompact` weighs.
    state.last_input = Number(reply.usage.input || 0);
    state.last_turn_at = Date.now() / 1000;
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

      // An identical call that has been refused twice with the same answer is
      // not run a third time: see "repeated refusals" above.
      const key = refusalKey(call.name, args);
      const seen = (state.refusals || {})[key] || {};
      if (Number(seen.n || 0) >= REPEAT_SKIP_AT - 1) {
        seen.n = Number(seen.n) + 1;
        await this.answer(call, { error: seen.error, repeated: repeatSkipped(seen.n) },
                          false);
        if (seen.n >= REPEAT_STOP_AT) state.stuck = repeatStopped(call.name, seen.n);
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
          await this.refused(call, key, error.message);
          continue;
        }
        // A tool raising something unplanned is this code's bug, but the
        // campaign should not die of it: the model is told, and the type is in
        // the record for whoever reads it later.
        await this.refused(call, key, `${error.name}: ${error.message}`);
        continue;
      }

      // Only a call that actually ran counts as GPU work. A failed one still
      // counts as a tool call -- see `answer`.
      if (cost === 'gpu') {
        // One job, except a wild type sent with its mutant: two jobs, one click.
        state.spent.gpu_jobs = Number(state.spent.gpu_jobs || 0) + gpuJobsIn(call.name, args);
        // An approval pays for one run. It used to stay in the list for good, so a
        // model that issued the same submission twice in one turn -- Bob did, 8
        // designs each -- was asked once and billed twice, the second time with
        // nobody having been shown it. A call that failed keeps its approval:
        // retrying what never ran is not a new charge.
        const spent = approvalKey(call.name, args);
        state.approved = (state.approved || []).filter((key) => key !== spent);
      }
      this.remember(call.name, result);
      if (state.refusals) delete state.refusals[key];
      await this.answer(call, result, true);
    }

    // Everything answered. The outputs become the next turn's input, ahead of
    // anything a person said while the tools were running.
    state.unsent = [
      ...(state.batch || []).map((call) => llm.functionOutput(call.call_id, call.output)),
      ...(state.unsent || []),
    ];
    state.batch = [];
    const stuck = state.stuck || '';
    delete state.stuck;
    if (stuck) {
      // Every call in the batch has its answer by now, so the person's reply
      // picks up exactly here. The count starts again: whoever carries it on
      // has said it should be tried.
      state.refusals = {};
      await this.campaign.save();
      await this.block(stuck);
      return false;
    }
    await this.campaign.save();
    return true;
  }

  /** Answer a call the tool refused, and count it if it is the same refusal again. */
  async refused(call, key, error) {
    const state = this.campaign.state;
    state.refusals = state.refusals || {};
    const text = String(error).slice(0, 300);
    const seen = state.refusals[key] || {};
    delete state.refusals[key];
    const count = seen.error === text ? Number(seen.n || 0) + 1 : 1;
    state.refusals[key] = { n: count, error: text };
    const keys = Object.keys(state.refusals);
    // Bounded: the oldest is the least likely to come back.
    for (const old of keys.slice(0, Math.max(0, keys.length - 24))) delete state.refusals[old];
    const answer = { error };
    if (count >= REPEAT_NOTE_AT) answer.repeated = repeatNote(count);
    await this.answer(call, answer, false);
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
    const tally = state.tools_used = state.tools_used || {};
    tally[call.name] = Number(tally[call.name] || 0) + 1;
    if (!ok) state.failed_calls = Number(state.failed_calls || 0) + 1;
    const short = summarise(result);
    await this.campaign.append({
      type: 'result',
      call_id: call.call_id,
      name: call.name,
      ok,
      // `result` is what a person reads: the shape of the answer. `full` is what
      // the model was sent, kept for later study, and only when the two differ.
      result: short,
      ...(JSON.stringify(short) === JSON.stringify(result) ? {} : { full: call.output }),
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
      // What was never sent goes in whole: the newest answers are the ones the
      // model has not read yet, and a replay is no moment to shorten them.
      const whole = {};
      for (const item of state.unsent || []) {
        if (item.type === 'function_call_output') whole[item.call_id] = item.output;
      }
      state.unsent = [];
      await this.campaign.save();
      return this.transcript(whole);
    }
    const items = [...(state.unsent || [])];
    if (items.length) {
      state.unsent = [];
      await this.campaign.save();
    }
    return items;
  }

  /**
   * The campaign, as model input, replayed from the event log -- except past the
   * compaction line, where the older work is folded into a timeline
   * (compaction.js), and for the answers in `whole`, which are not yet sent.
   */
  async transcript(whole = {}) {
    const through = Number((this.campaign.state.compaction || {}).through || 0);
    return compaction.render(await this.campaign.events(0, 10_000), through, whole);
  }

  /** About what the instructions and the tools cost every turn, wherever the thread is. */
  staticTokens() {
    return Math.floor((String(this.instructions || '').length
      + JSON.stringify(schemas()).length) / 4);
  }

  /**
   * Fold the older half of a long conversation, before the next turn reads it.
   *
   * The conversation is what the last turn read, less the fixed part. A long one
   * is compacted at once; a middling one only when more than a few minutes have
   * passed, because then the provider's cache has gone and the turn pays for all
   * of it again either way. See compaction.js for what is kept, and why this is a
   * replay and not a summary.
   */
  async maybeCompact() {
    const state = this.campaign.state;
    const hard = compaction.hardLimit();
    const read = Number(state.last_input || 0);
    if (!hard || !read || read < Number(state.compact_not_before || 0)) return;
    const conversation = Math.max(0, read - this.staticTokens());
    const idle = Date.now() / 1000 - Number(state.last_turn_at || 0);
    if (!compaction.due(conversation, idle, hard)) return;
    const events = await this.campaign.events(0, 10_000);
    const before = state.compaction || {};
    const line = compaction.plan(events, Number(before.through || 0));
    if (!line) return;
    const after = compaction.size(compaction.render(events, line));
    if (after > conversation * (1 - compaction.MIN_SAVING)) {
      // Not worth a cache. Say nothing and look again once it has grown.
      state.compact_not_before = read + Math.max(10_000, Math.floor(conversation / 4));
      await this.campaign.save();
      return;
    }
    state.compaction = {
      through: line, at: Date.now() / 1000, times: Number(before.times || 0) + 1,
    };
    state.compact_not_before = 0;
    state.last_input = 0;
    // The provider's thread is the long one; the next turn starts a new one from
    // the folded replay. `unsent` is kept: the answers in it go in whole.
    state.response_id = '';
    await this.campaign.save();
    await this.campaign.append({
      type: 'compacted',
      through: line,
      before: conversation,
      after,
      text: `compacted the conversation: about ${Math.floor(conversation / 1000)}k tokens `
        + `-> ${Math.max(1, Math.floor(after / 1000))}k (older tool results folded into a `
        + 'timeline; the goal, your messages and the notes kept whole)',
    });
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

  /**
   * Stop was pressed while the model was answering.
   *
   * The reply is dropped -- acting on it is the one thing Stop was pressed to
   * prevent -- and what the turn took off the queue goes back on it. The status
   * goes back to `cancelled` because this turn had set it to `thinking` after
   * the stop set it. A deleted campaign is left alone: its writes are no-ops.
   */
  async stoppedMidTurn() {
    const state = this.campaign.state;
    state.unsent = [...(this.taken || []), ...(state.unsent || [])];
    this.taken = [];
    if (!this.campaign.deleted) state.status = CANCELLED;
    await this.campaign.save();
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

/** A short id (FNV-1a) that changes when the instructions or tools do. */
function fingerprint(text) {
  let hash = 0x811c9dc5;
  for (let at = 0; at < text.length; at += 1) {
    hash = Math.imul(hash ^ text.charCodeAt(at), 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, '0');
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

  /**
   * Stop this campaign's loop and give it a moment to let go.
   *
   * True when it has finished, false when it had not by `patience`
   * milliseconds -- a loop stalled somewhere that does not look at the abort
   * signal. That one is forgotten here and left to find, whenever it does wake,
   * that the campaign is stopped or gone. Deleting waits only this long: a
   * campaign nobody can wait for is the one that most needs deleting.
   */
  async halt(id, patience = 4000) {
    const entry = this.running.get(id);
    if (!entry) return true;
    entry.agent.stop();
    let timer = null;
    const gaveUp = new Promise((resolve) => { timer = setTimeout(() => resolve(false), patience); });
    const settled = await Promise.race([entry.promise.then(() => true), gaveUp]);
    clearTimeout(timer);
    if (!settled) this.running.delete(id);
    return settled;
  }
}

export { BLOCKED, CANCELLED, FAILED, IDLE, RUNNING, THINKING };
