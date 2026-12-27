// The agent, assembled: the thing `app.js` talks to.
//
// Same surface as `AgentStore` in agent.py -- status, check, setModel, list,
// get, start, message, decide, raiseBudget, cancel -- so the panel drives
// either one without knowing which. That is the whole point of matching it:
// `web/src/ui/agent.js` is one panel, not two, and a campaign looks the same
// whether its loop is in a Python thread or in this tab.
//
// WHICH AGENT DRIVES
//
// Decided in app.js, by one rule: if `GET api/agent` answers, the server has
// a key and a queue and it drives; otherwise this does, if the person has
// given a key. So a laptop behaves exactly as it does today -- nothing about
// the local agent changes -- and the hosted site, which has no server-side
// agent and never will, gets this one.

import { BUDGET, Campaign, persist, usage } from './store.js';
import { Driver } from './loop.js';
import { Scans } from './scans.js';
import { Mirror } from './sync.js';
import { accountCampaigns, accountKeys, accountSubject, hostedApi, localApi,
         onAccountChange } from './hosted.js';
import { catalogue, loadGuide, loadTools, schemas } from './tools.js';
import * as skills from './skills.js';
import * as keys from './key.js';
import * as llm from './llm.js';

const MODEL_PREF = 'proteincad.agent.model';
const EFFORT_PREF = 'proteincad.agent.effort';

function remember(name, value) {
  try {
    window.localStorage.setItem(name, value);
  } catch {
    // A preference that cannot be written just will not survive a reload.
  }
}

function recall(name, fallback) {
  try {
    return window.localStorage.getItem(name) || fallback;
  } catch {
    return fallback;
  }
}

/**
 * Where the mirror keeps what has to survive a reload: its watermarks and the
 * settings it carries. Here rather than in sync.js because this file and key.js
 * are the two allowed to know where the browser keeps things.
 */
function localMemory() {
  return {
    get(name) { try { return window.localStorage.getItem(name); } catch { return null; } },
    set(name, value) { try { window.localStorage.setItem(name, value); } catch { /* full */ } },
    remove(name) { try { window.localStorage.removeItem(name); } catch { /* nothing */ } },
    keys() { try { return Object.keys(window.localStorage); } catch { return []; } },
  };
}

/** Which page this is. Per tab and kept across a reload, so a tab knows its own last save. */
function writerId() {
  const name = 'proteincad.sync.writer';
  try {
    const held = window.sessionStorage.getItem(name);
    if (held) return held;
    const made = Array.from(crypto.getRandomValues(new Uint8Array(6)),
                            (byte) => byte.toString(16).padStart(2, '0')).join('');
    window.sessionStorage.setItem(name, made);
    return made;
  } catch {
    return Math.random().toString(16).slice(2, 14);
  }
}

export class BrowserAgent {
  /**
   * @param owner   the signed-in user's subject, or 'local'. Campaigns are
   *                keyed by it, so two accounts on one browser stay apart.
   * @param hosted  true on the deployed site, false against a local server.
   */
  constructor({ owner = 'local', hosted = true, onChange = () => {}, onKeys = () => {} } = {}) {
    this.owner = owner;
    this.hosted = hosted;
    this.api = hosted ? hostedApi() : localApi();
    // Keeps campaigns and settings with the account. Always there on the
    // hosted site and idle until somebody is signed in; null on a local server,
    // where `data/agents/` is the record and there is no account to copy to.
    this.mirror = hosted ? new Mirror({
      client: accountCampaigns(), owner, writer: writerId(), memory: localMemory(),
      onChange: () => { this.onChange(); },
    }) : null;
    this.onChange = onChange;
    // Told when the keys in use changed under the panel: a sign-in or sign-out.
    this.onKeys = onKeys;
    this.driver = new Driver();
    // How long deleting a working campaign waits for its loop to let go, in
    // milliseconds, before deleting it anyway. See `delete`.
    this.patience = 4000;
    this.scans = new Scans();
    this.instructions = '';
    this.models = [];
    // The ones that do not look like agents. Kept rather than dropped so the
    // menu can show them under their own heading -- a model the name-matching
    // guessed wrong about must still be reachable.
    this.otherModels = [];
    this.askedModels = false;
    this.checked = null;
    // What each model has said it does not take. Kept here because `model()`
    // builds afresh every time, and would otherwise ask again each turn.
    this.dropped = {};
    this.loaded = new Map();
    this.ready = this._prepare();
  }

  /**
   * Pick up the keys kept with this account, if there is one.
   *
   * Never throws and never blocks the agent for long: with no account, or a
   * deployment that cannot keep keys, or a network that will not answer, the
   * page carries on with whatever this device has, and `keys.accountState()`
   * says why for the panel to show.
   *
   * Acts only when the person changes -- signing in, signing out -- and not on
   * every token refresh, which announces itself the same way once an hour.
   * Returns whether it did anything, so the panel is redrawn only then.
   */
  async syncKeys() {
    const who = this.hosted ? accountSubject() : '';
    if (this.keysFor !== undefined && who === this.keysFor) return false;
    this.keysFor = who;
    if (who) {
      keys.attach(accountKeys());
      await keys.sync();
      this.startMirror(who);
    } else {
      keys.detach();
      if (this.mirror) this.mirror.disable();
    }
    return true;
  }

  /**
   * Begin keeping campaigns and settings with the account, in the background.
   *
   * Not awaited by the agent's startup: it is a network round trip, the agent
   * works from this browser's copy meanwhile, and the panel is told when the
   * account's campaigns have arrived.
   */
  startMirror(who) {
    if (!this.mirror || who !== this.owner) return;
    this.mirror.enable()
      .then(() => this.mirror.pullPrefs())
      .then(() => { this.mirror.startPrefs(); this.onKeys(); })
      .catch(() => {});
    if (!this.leaving && typeof window.addEventListener === 'function') {
      // A tab that is closing gets one best-effort attempt to send what it has.
      // The upload may not finish, which is why the watermark only moves after
      // a commit: whatever did not arrive is sent next time.
      this.leaving = () => this.flushLoaded();
      window.addEventListener('pagehide', this.leaving);
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') this.flushLoaded();
      });
    }
  }

  /** Send every open campaign's unsaved changes now. */
  flushLoaded() {
    if (!this.mirror || !this.mirror.enabled) return;
    for (const campaign of this.loaded.values()) {
      if (!this.mirror.inStep(campaign)) this.mirror.flush(campaign).catch(() => {});
    }
    this.mirror.pushPrefs().catch(() => {});
  }

  async _prepare() {
    // A sign-out drops the account's keys from memory at once, so the next
    // person at this tab is not holding the last one's. Registered once, here,
    // because `_prepare` runs once per agent.
    if (this.hosted) {
      onAccountChange(() => {
        this.syncKeys().then((changed) => { if (changed) this.onKeys(); }).catch(() => {});
      });
    }
    await this.syncKeys();
    await loadTools(async (path) => {
      const response = await fetch(path, { cache: 'no-store' });
      if (!response.ok) {
        throw new Error(`${path} is missing from this deployment (${response.status}); `
          + 'the agent cannot be offered tools it does not have.');
      }
      return response.json();
    });
    const response = await fetch('./agent-instructions.md', { cache: 'no-store' });
    if (!response.ok) {
      throw new Error(`./agent-instructions.md is missing (${response.status}). It ships `
        + 'with web/; the agent will not run without it.');
    }
    this.instructions = (await response.text()).trim();
    // The playbooks, if this deployment has them. Not fatal when it does not:
    // `web/` is copied over in pieces, and a page that has this file before it
    // has `skills/` is a page without playbooks, not a page that will not run.
    try {
      const found = await skills.loadSkills(
        async (path) => {
          const r = await fetch(path, { cache: 'no-store' });
          if (!r.ok) throw new Error(String(r.status));
          return r.json();
        },
        async (path) => {
          const r = await fetch(path, { cache: 'no-store' });
          if (!r.ok) throw new Error(String(r.status));
          return r.text();
        });
      if (found.length) this.instructions = skills.instructionsWithSkills(this.instructions).trim();
      else if (skills.legacyText()) {
        this.instructions = skills.instructionsWithSkills(this.instructions,
                                                          skills.legacyText()).trim();
      }
    } catch (error) { /* no playbooks */ }
    await loadGuide(async (path) => {
      const manual = await fetch(path, { cache: 'no-store' });
      return manual.ok ? manual.text() : '';
    }).catch(() => []);
    await persist();
  }

  /** Re-read the key and rebuild the model, which is what a settings change is. */
  model() {
    // With nothing chosen, whichever provider there is a key for -- and OpenAI
    // when there are both or neither, as before.
    const fallback = keys.hasKey('anthropic') && !keys.hasKey('openai')
      ? llm.ANTHROPIC_DEFAULT_MODEL : llm.DEFAULT_MODEL;
    const settings = new llm.Settings({
      model: recall(MODEL_PREF, fallback),
      effort: recall(EFFORT_PREF, llm.DEFAULT_EFFORT),
    });
    this.dropped[settings.model] = this.dropped[settings.model] || [];
    settings.dropped = this.dropped[settings.model];
    return llm.buildModel(settings, keys.keyFor(settings.provider));
  }

  /**
   * The menu: every model worth showing, grouped by whose it is.
   *
   * Port of `AgentStore.offered` in agent.py, and it has to exist for the same
   * reason: the panel's model picker is built from `offered`, so without it the
   * dropdown had exactly nothing in it. Built from the catalogue, the live list
   * when a key has been tested, and whatever is configured now -- so a provider
   * with no key still appears, labelled, rather than vanishing. Not knowing
   * Anthropic is an option is the thing this is for.
   */
  offered() {
    const live = new Set(this.models.map((name) => llm.providerOf(name)));
    const spare = this.otherModels || [];
    const current = this.model().settings.model;
    const out = [];
    for (const [provider, entry] of Object.entries(llm.PROVIDERS)) {
      let names = [...(llm.SUGGESTED[provider] || [])];
      if (live.has(provider)) {
        // What the key itself said wins over the catalogue, which is only ever
        // a guess about what an account can call.
        const mine = this.models.filter((name) => llm.providerOf(name) === provider);
        if (mine.length) names = mine;
      }
      if (llm.providerOf(current) === provider && !names.includes(current)) {
        names = [current, ...names];
      }
      const held = Boolean(keys.keyFor(provider));
      out.push({
        provider,
        label: entry.label,
        note: entry.note,
        models: names,
        // Everything else the key has -- speech, images, embeddings. Shown
        // under its own heading rather than dropped, because the rule that
        // sorts them is a guess about a name.
        other: live.has(provider)
          ? spare.filter((name) => llm.providerOf(name) === provider) : [],
        ready: held,
        // The server says which environment variable to set. In the browser the
        // key is pasted into the box above, so that is what the reason says.
        why: held ? '' : `no ${entry.label} key yet`,
        listed: live.has(provider),
      });
    }
    return out;
  }

  /**
   * Whether the agent is configured, what it is made of, and its campaigns.
   *
   * The key names here are `AgentStore.status`'s in agent.py, not this class's
   * own, because `web/src/ui/agent.js` is one panel driving either agent and it
   * reads the server's names. They diverged once -- this returned `model` and
   * `why_not` where the panel reads `provider` and `why` -- and the visible
   * result was a model dropdown with no options in it, because the panel could
   * find neither the current model nor the menu. `tools/check_agent.mjs` now
   * asserts the shape so a rename cannot quietly empty the panel again.
   */
  async status() {
    await this.ready;
    const model = this.model();
    const room = await usage();
    return {
      configured: model.configured,
      why: model.whyNot(),
      where: 'browser',
      owner: this.owner,
      provider: model.settings.public(),
      models: this.models,
      offered: this.offered(),
      model_pinned: false,
      // Nothing pins these in a browser -- there is no environment to set them
      // in -- but the panel reads the same two fields either way.
      effort_pinned: false,
      efforts: [...llm.effortsFor(model.settings.provider)],
      // A list, like the server's, rather than the keyed object this used to
      // return -- same reason: one panel, one shape.
      providers: Object.values(llm.PROVIDERS),
      // Node is what the server means: the headless geometry tools. In here
      // they are the page's own code, so they are always there.
      structural_tools: { available: true, why: '', node: 'in-page' },
      key: {
        provider: model.settings.provider,
        present: model.configured,
        // Where the key in use really is, which on a second laptop is the
        // account and not whatever was last chosen here. The old name for it
        // is kept for anything still reading it.
        where: keys.whereIs(model.settings.provider) || keys.keptWhere(),
        fingerprint: keys.fingerprint(keys.keyFor(model.settings.provider)),
        // What the panel needs to offer the account, and never a key.
        account: {
          ...keys.accountState(),
          movable: keys.movable(model.settings.provider),
        },
      },
      tools: catalogue(),
      tool_count: schemas().length,
      campaigns: await this.list(),
      storage: room,
      // What is kept with the account, and whether the last save worked.
      sync: this.mirror ? this.mirror.status()
        : { enabled: false, unavailable: false, saving: 0, waiting: 0, campaigns: 0,
            usage: { bytes: 0, limit: 0 },
            last: 0, problem: '', problems: [] },
      checked: this.checked,
    };
  }

  /** Ask the provider whether the key and the model actually work. */
  async check() {
    await this.ready;
    const model = this.model();
    const verdict = await model.check();
    if (verdict.models && verdict.models.length) {
      this.models = verdict.models;
      this.otherModels = verdict.other_models || [];
      this.askedModels = true;
    }
    this.checked = { at: Date.now() / 1000, ok: Boolean(verdict.ok), why: verdict.why || '' };
    // The verdict's own answer last. The status carries a `why` of its own,
    // empty whenever there is a key, which used to replace the provider's
    // reason -- a rejected key or an empty balance was refused with no words.
    return { ...verdict, ...(await this.status()), ...this.checked, model: model.settings.model };
  }

  async setModel(name) {
    const wanted = String(name || '').trim();
    if (!wanted) throw new Error('say which model to use');
    if (wanted.length > 100 || /\s/.test(wanted)) throw new Error(`${wanted} is not a model id`);
    const before = this.model().settings.provider;
    remember(MODEL_PREF, wanted);
    // What this key can use was learned about the other provider. Asking
    // again is one button, and offering a stale menu is worse than none.
    if (llm.providerOf(wanted) !== before) {
      this.models = [];
      this.otherModels = [];
      this.askedModels = false;
      this.checked = null;
    }
    // A stored thread belongs to the model that made it. Carrying one into a
    // different model is the kind of thing that works until it does not, and
    // the record is replayable anyway.
    for (const campaign of this.loaded.values()) {
      if (campaign.state.response_id) {
        campaign.state.response_id = '';
        await campaign.save();
      }
    }
    return this.status();
  }

  setEffort(effort) {
    remember(EFFORT_PREF, String(effort || llm.DEFAULT_EFFORT));
    return this.status();
  }

  /* ---------------------------------------------------------- campaigns */

  /**
   * This browser's campaigns and the account's, newest first.
   *
   * The account's list is cached for a few seconds, because the panel asks for
   * this on every poll. A campaign that exists only on the account is drawn
   * like the rest and is downloaded when it is opened.
   */
  async list(limit = 30) {
    const here = await Campaign.list(this.owner, limit);
    if (!this.mirror || !this.mirror.enabled) return here;
    await this.mirror.refreshIndex();
    return [...here, ...this.mirror.stubs(here.map((row) => row.id))]
      .sort((a, b) => (b.updated || b.created || 0) - (a.updated || a.created || 0))
      .slice(0, limit);
  }

  /** One campaign, the newest copy there is: this browser's, or the account's if that moved on. */
  async open(id) {
    if (this.mirror && this.mirror.enabled) return this.mirror.ensure(id);
    return Campaign.load(this.owner, id, this.mirror);
  }

  async get(id) {
    const held = this.loaded.get(id);
    if (held) {
      // Another device may have carried on. Looked at only when this one is
      // not running it and has nothing unsaved, so it can never take work away.
      if (!(this.mirror && this.mirror.newerRemote(held) && !this.driver.busy(id))) return held;
      this.loaded.delete(id);
    }
    const campaign = await this.open(id);
    if (campaign) this.loaded.set(id, campaign);
    return campaign;
  }

  async start(goal, { budget = null, autoApprove = false, scene = null,
                      structures = null } = {}) {
    await this.ready;
    const model = this.model();
    if (!model.configured) throw new Error(model.whyNot());
    const text = String(goal || '').trim();
    if (!text) throw new Error('say what the agent should do');

    const campaign = await Campaign.create(this.owner, text, {
      budget: await this.fitBudget(budget), autoApprove, scene, mirror: this.mirror,
    });
    this.loaded.set(campaign.id, campaign);
    await campaign.append({ type: 'goal', text });
    await this.preloadSkills(campaign, text, false);
    if (scene) await campaign.append({ type: 'scene', scene });
    if (structures && structures.length) {
      const written = await campaign.takeStructures(structures);
      if (written.length) await campaign.append({ type: 'handover', files: written });
    }
    this.wake(campaign);
    return campaign;
  }

  /**
   * Put the playbooks a piece of text asks for in front of the model, once each.
   * The same as `preload_skills` in proteincad/agent.py: logged as its own event
   * so the person can see which procedure it was handed, and replayed from the
   * log when the provider's thread is lost. `queue` is for a campaign that has
   * been sent something already; at the start the replay carries it.
   */
  async preloadSkills(campaign, text, queue) {
    const seen = campaign.state.skills = campaign.state.skills || [];
    const names = skills.match(text, { exclude: seen });
    const prompt = await skills.preloadPrompt(names);
    if (!prompt) return [];
    seen.push(...names);
    await campaign.append({ type: 'skills', names, text: `playbooks loaded for this: ${names.join(', ')}`,
                            prompt });
    if (queue) {
      campaign.state.unsent = campaign.state.unsent || [];
      campaign.state.unsent.push(llm.userMessage(prompt));
    }
    return names;
  }

  /** The viewer says what is on screen now. */
  async watchScene(campaign, scene, structures) {
    await campaign.watchScene(scene, structures);
    return campaign;
  }

  /** A person says something. Which also un-blocks a blocked campaign. */
  async message(campaign, text) {
    const said = String(text || '').trim();
    if (!said) throw new Error('there is nothing in that message');
    // One device at a time: refused, with the reason, if another is running it.
    if (this.mirror) await this.mirror.assertFree(campaign.id);
    await campaign.append({ type: 'message', role: 'user', text: said });
    campaign.state.exchange = { calls: 0, pushes: 0 };
    campaign.state.refusals = {};
    campaign.state.unsent = campaign.state.unsent || [];
    campaign.state.unsent.push(llm.userMessage(said));
    await this.preloadSkills(campaign, said, true);
    if (['cancelled', 'failed', 'blocked', 'idle'].includes(campaign.state.status)) {
      campaign.state.error = '';
      if (campaign.state.status === 'cancelled') {
        // Saying something to a stopped campaign restarts it.
        campaign.state.status = 'idle';
        campaign.state.cancel_requested = false;
      }
    }
    await campaign.save();
    this.wake(campaign);
    return campaign;
  }

  /** Answer the gate a campaign is parked on. */
  async decide(campaign, approve, why = '') {
    const pending = campaign.state.pending;
    if (!pending) throw new Error('this campaign is not waiting for approval');
    // One device at a time: refused, with the reason, if another is running it.
    if (this.mirror) await this.mirror.assertFree(campaign.id);

    if (approve) {
      campaign.state.approved = campaign.state.approved || [];
      if (!campaign.state.approved.includes(pending.key)) {
        campaign.state.approved.push(pending.key);
      }
      await campaign.append({ type: 'approved', tool: pending.tool,
                              call_id: pending.call_id });
    } else {
      // A decline is an answer, not an error: the tool call gets a result
      // saying so, and the model decides what to do instead.
      const text = why || 'the person declined this';
      for (const call of campaign.state.batch || []) {
        if (call.call_id === pending.call_id) call.output = JSON.stringify({ declined: text });
      }
      await campaign.append({ type: 'declined', tool: pending.tool,
                              call_id: pending.call_id, text });
    }
    campaign.state.pending = null;
    campaign.state.error = '';
    await campaign.save();
    this.wake(campaign);
    return campaign;
  }

  async raiseBudget(campaign, extra) {
    // One device at a time: refused, with the reason, if another is running it.
    if (this.mirror) await this.mirror.assertFree(campaign.id);
    const budget = campaign.state.budget;
    const spent = campaign.state.spent || {};
    for (const key of ['turns', 'tool_calls', 'gpu_jobs']) {
      if (extra[key] === undefined) continue;
      // Added to what has been spent, not to the old limit: "20 more turns"
      // means twenty more from here, which is what the person meant.
      budget[key] = Number(spent[key] || 0) + Math.max(0, Number(extra[key]));
    }
    campaign.state.error = '';
    await campaign.save();
    await campaign.append({ type: 'budget', budget: { ...budget } });
    this.wake(campaign);
    return campaign;
  }

  async cancel(campaign) {
    // One device at a time: refused, with the reason, if another is running it.
    if (this.mirror) await this.mirror.assertFree(campaign.id);
    this.driver.stop(campaign.id);
    await campaign.cancel();
    this.onChange();
    return campaign;
  }

  busy(id) {
    return this.driver.busy(id);
  }

  /**
   * Delete one campaign from this browser: transcript, notes, workspace and
   * results. Not undoable, and the person's to do -- there is no tool for it,
   * so the agent can never delete a record, its own or an earlier one's.
   *
   * At any moment, including while it is working or stalled. It used to be
   * refused while the loop was running, and a stalled loop stays "running" for
   * as long as it stalls, so the campaign somebody most wanted gone could not be
   * deleted. Now it is stopped first -- the model call aborted, every check
   * between steps told -- and given a moment to let go; one that does not is
   * forgotten, and from the mark onward every write it attempts is a no-op, so it
   * cannot put the record back when it does wake. GPU jobs it already started
   * are not part of the campaign and keep going.
   *
   * Answers with what went, counted first, because the campaign is not there
   * afterwards to be described.
   */
  async delete(campaign) {
    campaign.state.cancel_requested = true;
    await this.driver.halt(campaign.id, this.patience);
    const state = campaign.state;
    const gone = {
      deleted: campaign.id,
      title: state.title || campaign.id,
      results: (state.artifacts || []).length,
      files: (state.file_index || []).length,
      notes: Number(state.note_count || 0),
    };
    // Marked before anything below can wait, so a loop that wakes in the middle
    // finds nothing it is allowed to write.
    campaign.deleted = true;
    // The account's copy first. If that cannot be removed the campaign is left
    // whole on both sides and the person is told; deleting this browser's copy
    // alone would bring it back, uninvited, at the next sign-in. It was stopped
    // on the way, so it is left stopped, and says so.
    try {
      if (this.mirror) await this.mirror.remove(campaign.id);
    } catch (error) {
      campaign.deleted = false;
      await campaign.cancel();
      this.onChange();
      throw error;
    }
    this.loaded.delete(campaign.id);
    await Campaign.remove(campaign.owner, campaign.id);
    this.onChange();
    return gone;
  }

  /** Start this campaign's loop if it is not already going. */
  wake(campaign) {
    const model = this.model();
    const context = {
      campaign,
      api: this.api,
      scans: this.scans,
      approved: new Set(campaign.state.approved || []),
      note: (kind, text) => { campaign.addNote(kind, text).catch(() => {}); },
      earlier: () => this.earlier(campaign),
      borrow: (id, file, kind) => this.borrow(id, file, kind),
      lastWords: (id) => this.lastWords(id),
    };
    return this.driver.wake(campaign, context, model, this.instructions, this.onChange);
  }

  /**
   * A campaign budget that the server's daily allowance can actually honour.
   *
   * Two limits exist and they are enforced in different places: the
   * campaign's own `gpu_jobs`, which this agent counts, and the deployment's
   * per-user daily cap, which the API counts. The default campaign budget is
   * twelve GPU jobs; a guest on a shared deployment may have two for the
   * whole day. Left alone, the agent plans for twelve, spends two, and takes
   * a 429 on the third -- a failure that was knowable before it started.
   *
   * So the campaign is given the smaller of the two, and told which. It is a
   * ceiling, not a reservation: the person can still raise it from the panel,
   * and it will still be refused by the API if the day is spent. What it buys
   * is an agent that plans within what it actually has.
   */
  async fitBudget(asked) {
    const budget = { ...(asked || {}) };
    let quota = null;
    try {
      quota = await this.api.quota();
    } catch {
      // Not knowing is not a reason to refuse to start. The 429, if it
      // comes, says the same thing in its own words.
      return asked;
    }
    // No daily limit on this account (the owner's): there is nothing for the
    // campaign to be fitted to, and `Number(null)` is 0, which is finite and would
    // plan a campaign with no GPU jobs at all. The campaign's own budget is the
    // limit, and the person raises it from the panel.
    if (!quota || quota.unlimited || quota.daily === null
        || !Number.isFinite(Number(quota.daily))) return asked;
    const left = Math.max(0, Number(quota.daily) - Number(quota.used || 0));
    // The shared guest pool can be the tighter of the two.
    const pooled = Number.isFinite(Number(quota.pool))
      ? Math.max(0, Number(quota.pool) - Number(quota.pool_used || 0))
      : Infinity;
    const ceiling = Math.min(left, pooled);
    const wanted = Number(budget.gpu_jobs ?? BUDGET.gpu_jobs);
    if (ceiling < wanted) budget.gpu_jobs = ceiling;
    return budget;
  }

  /**
   * The other campaigns this account has here, as their records.
   *
   * On a laptop the library is other campaigns' directories plus the sample
   * and cache folders. In a browser there are no folders, so it is the other
   * campaigns in IndexedDB -- which is the part that carried the weight
   * anyway, because "the ring from last time" is always in one of those. The
   * tools work out what is in them; this only says what there is.
   */
  async earlier(current) {
    const rows = await Campaign.states(this.owner, 100);
    if (this.mirror && this.mirror.enabled) {
      // Work done on another laptop is still earlier work. Only the records are
      // read here; a campaign's files are downloaded when one is borrowed from.
      await this.mirror.refreshIndex();
      const have = new Set(rows.map((row) => row.id));
      const apart = [...this.mirror.rows.keys()].filter((id) => !have.has(id)).slice(0, 30);
      rows.push(...await this.mirror.remoteStates(apart));
    }
    return rows.filter((row) => row.id !== current.id);
  }

  /**
   * One file out of an earlier campaign. `kind` says which of its two shelves:
   * a published result and a working file can share a name and be different
   * files, and the caller has already decided which it means.
   */
  async borrow(id, file, kind = 'result') {
    const other = await this.open(id);
    if (!other) return null;
    const text = kind === 'result' ? await other.readArtifact(file) : await other.readFile(file);
    return text === null ? null : { text, kind };
  }

  /** How an earlier campaign ended, in its own words. */
  async lastWords(id) {
    const other = await this.open(id);
    return other ? other.lastWords() : '';
  }
}
