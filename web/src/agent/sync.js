// Keeping campaigns, and a few settings, with the signed-in account.
//
// The browser is the working copy: IndexedDB is fast, works with no
// connection, and is what every part of the agent already reads and writes.
// The account is the copy that survives the browser. Clearing site data, a new
// laptop, a browser that evicted its storage under pressure -- none of them
// lose a campaign any more, because the next sign-in gets it back.
//
// That is the `mirror` that store.js has been written to accept since the
// beginning: `Campaign.save` calls `mirror.schedule(campaign)` after every
// change. Nothing in the agent, the loop or the tools knows this file exists.
//
// WHAT IS SENT, AND HOW
//
//   state.json                    the campaign record, every time
//   events/<first>-<last>.json    the events since the last time. Immutable, so
//                                 a retry writes the same bytes to the same key
//   files/<name>                  a workspace file, when it changed
//   artifacts/<name>              a result, when it changed
//   thread.json                   the saved conversation, when it changed
//
// Each object goes straight to S3 on a presigned POST that the API signed for
// exactly that name and size; the API never carries the bytes. When they are
// all there, `commit` records the campaign in the account's index.
//
// WHAT IT PROMISES
//
//   * Nothing is lost by a failed upload. The watermark only moves after a
//     commit, so whatever did not arrive is sent again next time, and the
//     panel says it did not arrive.
//   * A campaign is driven from one device at a time. Opening one that another
//     device was running a minute ago is refused, with the reason, rather than
//     forking it.
//   * Which copy is newer is a counter (`state.rev`), never a clock.
//
// WHAT IT DOES NOT DO
//
// It does not merge. If two devices both change a campaign while neither can
// reach the account, the later commit wins. It does not touch an API key: those
// have their own route and their own file, and nothing here can name one.
//
// This file keeps no browser storage of its own. What has to survive a reload --
// the watermarks, the settings -- goes through `memory`, which browser.js
// supplies, so that where the browser keeps things stays in the two files that
// are allowed to know.

import { BUDGET, Campaign, LIVE } from './store.js';

const SETTLE_MS = 2000;
const RETRY_MS = [15_000, 60_000, 300_000];
const INDEX_TTL_MS = 15_000;
// How long a device that last committed a live campaign still counts as running
// it. Commits come at least once a step, so a device that has gone quiet this
// long has crashed or been closed.
const FOREIGN_WINDOW_SECONDS = 180;
const MAX_OBJECT_BYTES = 25 * 1024 * 1024;
const BATCH = 100;
const PARALLEL = 4;

const encode = (text) => new TextEncoder().encode(text);
const decode = (bytes) => new TextDecoder().decode(bytes);
const padded = (number) => String(number).padStart(9, '0');

/* The settings worth carrying to another laptop. The same list as the API's,
   which refuses anything else; a name with `key` in it is never among them. */
const PREF_NAMES = ['proteincad.theme', 'proteincad.bob.open', 'proteincad.agent.model',
                    'proteincad.agent.effort'];
const PREF_PREFIXES = ['proteincad.agent.lastModel.'];
const PREF_PULLED = 'proteincad.sync.prefs.pulled';

export function isPref(name) {
  return PREF_NAMES.includes(name) || PREF_PREFIXES.some((prefix) => name.startsWith(prefix));
}

function chunks(list, size) {
  const out = [];
  for (let at = 0; at < list.length; at += size) out.push(list.slice(at, at + size));
  return out;
}

async function pool(items, width, work) {
  const queue = [...items];
  const runners = Array.from({ length: Math.min(width, queue.length) }, async () => {
    while (queue.length) await work(queue.shift());
  });
  await Promise.all(runners);
}

/**
 * A few facts about a chat for its index row, so chats can be compared without
 * opening their files. Kept small: the database bills by size.
 */
export function outcomeOf(state) {
  const spent = state.spent || {};
  const tools = Object.entries(state.tools_used || {})
    .sort((a, b) => b[1] - a[1]).slice(0, 8);
  return {
    model: String(state.model || state.thread_model || ''),
    effort: String(state.effort || ''),
    prompt_id: String(state.prompt_id || ''),
    skills: (state.skills || []).slice(0, 6),
    turns: spent.turns || 0,
    tool_calls: spent.tool_calls || 0,
    failed_calls: state.failed_calls || 0,
    gpu_jobs: spent.gpu_jobs || 0,
    tokens: (state.usage || {}).total || 0,
    results: (state.artifacts || []).length,
    tools: Object.fromEntries(tools),
    error: String(state.error || '').slice(0, 160),
    last_reply: String(state.last_reply || '').slice(0, 200),
  };
}

/**
 * Moving bytes to and from S3, which is not the API and takes no bearer token.
 *
 * Replaceable, because the real thing is a cross-origin POST to a bucket and a
 * check in node has neither.
 */
export function defaultTransfer() {
  return {
    async post(post, body) {
      const form = new FormData();
      for (const [name, value] of Object.entries(post.fields)) form.append(name, value);
      // The file field must come last, or S3 ignores everything after it.
      form.append('file', new Blob([body]), 'object');
      const response = await fetch(post.url, { method: 'POST', body: form });
      if (!response.ok) throw new Error(`the upload was refused (${response.status})`);
    },
    async get(url) {
      const response = await fetch(url);
      if (!response.ok) throw new Error(`the download was refused (${response.status})`);
      return new Uint8Array(await response.arrayBuffer());
    },
  };
}

export class Mirror {
  /**
   * @param client    the account's routes: index, tickets, commit, manifest,
   *                  remove, prefs, savePrefs. See `accountCampaigns` in hosted.js.
   * @param owner     whose campaigns these are, as the store keys them.
   * @param writer    which page this is. Kept for the life of the tab, so a reload
   *                  does not make the tab a stranger to its own last commit.
   * @param memory    `{ get, set, remove, keys }` over something that survives a
   *                  reload. Holds watermarks and kept settings.
   */
  constructor({ client, owner, writer, memory, transfer = defaultTransfer(),
                clock = () => Date.now() / 1000, settle = SETTLE_MS, retries = RETRY_MS,
                onChange = () => {} }) {
    this.client = client;
    this.owner = owner;
    this.writer = writer;
    this.memory = memory;
    this.transfer = transfer;
    this.clock = clock;
    this.settle = settle;
    this.retries = retries;
    this.onChange = onChange;

    this.enabled = false;
    // The deployment has no such routes, or has not been given a place to keep
    // anything. Not a fault to report: a page pushed before the backend is, and
    // it then behaves exactly as it did before there was an account to keep to.
    this.unavailable = false;
    this.rows = new Map();          // id -> the account's index row
    this.usage = { bytes: 0, limit: 0 };
    this.indexAt = 0;               // client ms of the last good index
    this.serverNow = 0;             // the server's clock at that moment, in seconds
    this.indexProblem = '';
    this.timers = new Map();        // id -> pending settle timer
    this.retrying = new Map();      // id -> pending retry timer
    this.running = new Map();       // id -> in-flight flush
    this.dirty = new Set();
    this.failed = new Map();        // id -> what went wrong, in words
    this.attempts = new Map();
    this.skipped = new Map();       // id -> names too large to keep
    this.last = 0;
    this.stateCache = new Map();    // id -> { rev, state }, for reading earlier work
    this.prefsTimer = null;
    this.pushedPrefs = '';
  }

  /* ----------------------------------------------------------------- on/off */

  /** Start keeping things. Reads the account's index first; never throws. */
  async enable() {
    this.enabled = true;
    this.unavailable = false;
    await this.refreshIndex({ force: true });
    if (this.enabled) this.reconcile().catch(() => {});
    return this.status();
  }

  /** Stop, and forget what was learned about the account: a sign-out. */
  disable() {
    this.enabled = false;
    for (const timer of [...this.timers.values(), ...this.retrying.values()]) clearTimeout(timer);
    this.timers.clear();
    this.retrying.clear();
    this.dirty.clear();
    this.rows.clear();
    this.failed.clear();
    this.attempts.clear();
    this.indexProblem = '';
    this.stateCache.clear();
    this.stopPrefs();
  }

  /* ------------------------------------------------------------- the index */

  async refreshIndex({ force = false } = {}) {
    if (!this.enabled) return this.rows;
    if (!force && Date.now() - this.indexAt < INDEX_TTL_MS) return this.rows;
    try {
      const found = await this.client.index();
      this.rows = new Map((found.campaigns || []).map((row) => [row.id, row]));
      this.usage = found.usage || this.usage;
      this.serverNow = Number(found.now) || this.clock();
      this.indexAt = Date.now();
      this.indexProblem = '';
    } catch (error) {
      if (error.status === 404 || error.status === 501) {
        // 404: the API Gateway has no such route yet. 501: this deployment's
        // function has nowhere to keep campaigns. Either way, say nothing and stop.
        this.disable();
        this.unavailable = true;
        return this.rows;
      }
      this.indexProblem = `your account could not be reached (${error.message}). Campaigns `
        + 'are kept on this device and will be saved when it can.';
    }
    return this.rows;
  }

  /** The account's campaigns this browser does not have, drawn like the rest. */
  stubs(haveIds) {
    const have = new Set(haveIds);
    return [...this.rows.values()].filter((row) => !have.has(row.id)).map((row) => ({
      id: row.id, title: row.title || 'untitled campaign', goal: row.goal || '',
      status: row.status || 'idle', created: row.created || 0, updated: row.updated || 0,
      budget: { ...BUDGET }, spent: { turns: 0, tool_calls: 0, gpu_jobs: 0 },
      usage: { input: 0, output: 0, total: 0, cached: 0, reasoning: 0 },
      notes: 0, seq: 0, error: '', pending: null, artifacts: [], files: [], jobs: [],
      scans: [], auto_approve: false, model: '', where: 'browser', remote: true,
    }));
  }

  /* -------------------------------------------------------------- watermarks */

  markKey(key) { return `proteincad.sync.mark.${key}`; }

  mark(key) {
    try {
      return JSON.parse(this.memory.get(this.markKey(key)) || 'null') || {};
    } catch {
      return {};
    }
  }

  remember(key, mark) {
    try { this.memory.set(this.markKey(key), JSON.stringify(mark)); } catch { /* quota */ }
  }

  /**
   * The revision this device last had the same as the account's: what it sent,
   * or what it downloaded. `undefined` if it has never been in step.
   *
   * Everything below compares against this and not against the account's
   * revision alone. Two devices can each make one change from the same base and
   * arrive at the same revision number with different content; "which number is
   * bigger" cannot see that, "has the account moved since I was last in step,
   * and have I?" can.
   */
  base(campaign) { return this.mark(campaign.key).rev; }

  /** Does this device hold nothing the account does not already have? */
  inStep(campaign) {
    const base = this.base(campaign);
    return base !== undefined && base >= (campaign.state.rev || 0);
  }

  /** Has the account's copy changed since this device was last in step with it? */
  moved(campaign, row) {
    if (!row) return false;
    const base = this.base(campaign);
    return (row.rev || 0) > (base === undefined ? (campaign.state.rev || 0) : base);
  }

  /* ------------------------------------------------------------------ saving */

  /** Called by `Campaign.save`. Settles for a moment, so a burst is one upload. */
  schedule(campaign) {
    if (!this.enabled) return;
    const id = campaign.id;
    this.dirty.add(id);
    if (this.timers.has(id) || this.running.has(id)) return;
    this.timers.set(id, setTimeout(() => {
      this.timers.delete(id);
      this.flush(campaign).catch(() => {});
    }, this.settle));
  }

  /** Send what changed, now. Resolves when it has arrived or has failed. */
  flush(campaign) {
    const id = campaign.id;
    if (!this.enabled) return Promise.resolve();
    if (this.running.has(id)) { this.dirty.add(id); return this.running.get(id); }
    this.dirty.delete(id);
    const timer = this.timers.get(id);
    if (timer) { clearTimeout(timer); this.timers.delete(id); }

    const job = this.send(campaign).then(() => {
      this.failed.delete(id);
      this.attempts.delete(id);
      this.last = this.clock();
    }, (error) => {
      this.failed.set(id, `“${campaign.state.title || id}” could not be saved to your account: `
        + `${error.message}`);
      const tries = this.attempts.get(id) || 0;
      this.attempts.set(id, tries + 1);
      if (this.enabled && !this.retrying.has(id)) {
        const wait = this.retries[Math.min(tries, this.retries.length - 1)];
        this.retrying.set(id, setTimeout(() => {
          this.retrying.delete(id);
          this.flush(campaign).catch(() => {});
        }, wait));
      }
    }).finally(() => {
      this.running.delete(id);
      if (this.dirty.has(id) && this.enabled) this.schedule(campaign);
      this.onChange();
    });
    this.running.set(id, job);
    return job;
  }

  async send(campaign) {
    const known = this.mark(campaign.key);
    const out = await campaign.exportSince(known);
    const state = out.state;

    const objects = [{ name: 'state.json', body: encode(JSON.stringify(state)) }];
    if (out.events.length) {
      const first = out.events[0].seq;
      const last = out.events[out.events.length - 1].seq;
      objects.push({ name: `events/${padded(first)}-${padded(last)}.json`,
                     body: encode(JSON.stringify(out.events)) });
    }
    const tooBig = [];
    const addObject = (name, body) => {
      if (body.length > MAX_OBJECT_BYTES) tooBig.push(name);
      else objects.push({ name, body });
    };
    for (const file of out.files) {
      addObject(`files/${file.name}`, file.binary !== undefined ? file.binary : encode(file.text));
    }
    for (const result of out.artifacts) addObject(`artifacts/${result.name}`, encode(result.text));
    if (out.thread !== null) addObject('thread.json', encode(JSON.stringify(out.thread)));

    const bodies = new Map(objects.map((item) => [item.name, item.body]));
    for (const batch of chunks(objects, BATCH)) {
      const { posts, usage } = await this.client.tickets(
        campaign.id, batch.map((item) => ({ name: item.name, bytes: item.body.length })));
      if (usage) this.usage = usage;
      await pool(posts, PARALLEL, (post) => this.transfer.post(post, bodies.get(post.name)));
    }
    const done = await this.client.commit(campaign.id, {
      title: state.title, goal: state.goal, status: state.status, created: state.created,
      updated: state.updated, rev: state.rev || 0, writer: this.writer,
      outcome: outcomeOf(state),
    });
    if (done.usage) this.usage = done.usage;

    // Only now does the watermark move, and not for what was too large to send:
    // that is retried each time, and reported, rather than counted as kept.
    const marks = { ...out.marks, rev: state.rev || 0 };
    for (const name of tooBig) {
      const [shelf, ...rest] = name.split('/');
      if (shelf === 'files' || shelf === 'artifacts') delete marks[shelf][rest.join('/')];
      if (name === 'thread.json') marks.thread = known.thread || 0;
    }
    this.remember(campaign.key, marks);
    if (tooBig.length) this.skipped.set(campaign.id, tooBig); else this.skipped.delete(campaign.id);
    this.rows.set(campaign.id, {
      id: campaign.id, title: state.title, goal: state.goal, status: state.status,
      created: state.created, updated: state.updated, rev: state.rev || 0, bytes: done.bytes,
      writer: this.writer, committed: done.committed,
    });
  }

  /**
   * Send what this device has that the account does not.
   *
   * Run once after sign-in. A campaign with no watermark that the account
   * already holds at least as new is adopted as it is: the account's copy was
   * committed whole, so there is nothing to send, and sending it again would
   * move every file for nothing.
   */
  async reconcile() {
    const mine = await Campaign.list(this.owner, 500);
    for (const summary of mine) {
      if (!this.enabled) return;
      const campaign = await Campaign.load(this.owner, summary.id, this);
      if (!campaign || this.inStep(campaign)) continue;
      const row = this.rows.get(campaign.id);
      if (row && (row.rev || 0) >= (campaign.state.rev || 0) && this.mark(campaign.key).rev === undefined) {
        const { marks } = await campaign.exportSince(null, { payload: false });
        this.remember(campaign.key, { ...marks, rev: campaign.state.rev || 0 });
        continue;
      }
      this.schedule(campaign);
    }
  }

  /* ----------------------------------------------------------------- loading */

  /** The account's copy is ahead and this device has nothing the account lacks. */
  isBehind(campaign, row) { return this.moved(campaign, row) && this.inStep(campaign); }

  /** Has another device moved a campaign on since this one last looked? */
  newerRemote(campaign) {
    return this.enabled && this.isBehind(campaign, this.rows.get(campaign.id));
  }

  /**
   * Make this browser's copy of a campaign the newest there is.
   *
   * Pulls when the browser has none, or when the account's is newer and this
   * device has nothing unsaved. If both changed, this device's copy is kept and
   * will replace the other's at the next save: the one case with no good answer,
   * and the person is told rather than left to find out.
   */
  async ensure(id) {
    if (!this.enabled) return Campaign.load(this.owner, id, this);
    await this.refreshIndex();
    const row = this.rows.get(id);
    const local = await Campaign.load(this.owner, id, this);
    if (!row) return local;
    if (!local) return this.pull(id);
    if (this.isBehind(local, row)) return this.pull(id);
    if (this.moved(local, row)) {                       // and it is not behind: both changed
      this.failed.set(id, `“${local.state.title || id}” changed on another device while this `
        + 'one had changes not yet saved. This device\'s version will replace it.');
    }
    return local;
  }

  /** Download one campaign and put it in this browser. */
  async pull(id) {
    const manifest = await this.client.manifest(id);
    const names = new Map(manifest.objects.map((object) => [object.name, object]));
    if (!names.has('state.json')) throw new Error('the account has no record for that campaign');

    const fetched = new Map();
    await pool([...names.keys()], PARALLEL, async (name) => {
      fetched.set(name, await this.transfer.get(names.get(name).url));
    });

    const state = JSON.parse(decode(fetched.get('state.json')));
    const events = new Map();
    for (const name of [...names.keys()].filter((n) => /^events\//.test(n)).sort()) {
      for (const row of JSON.parse(decode(fetched.get(name)))) events.set(row.seq, row);
    }
    const index = new Map((state.file_index || []).map((entry) => [entry.name, entry]));
    const files = [];
    for (const name of [...names.keys()].filter((n) => n.startsWith('files/'))) {
      const bare = name.slice('files/'.length);
      const bytes = fetched.get(name);
      const meta = index.get(bare) || {};
      files.push(meta.binary
        ? { name: bare, binary: bytes, bytes: bytes.length, at: meta.at || 0 }
        : { name: bare, text: decode(bytes), bytes: decode(bytes).length, at: meta.at || 0 });
    }
    const results = new Map((state.artifacts || []).map((entry) => [entry.name, entry]));
    const artifacts = [];
    for (const name of [...names.keys()].filter((n) => n.startsWith('artifacts/'))) {
      const bare = name.slice('artifacts/'.length);
      const text = decode(fetched.get(name));
      artifacts.push({ ...(results.get(bare) || { at: 0 }), name: bare, text,
                       bytes: text.length });
    }
    // What the record lists but the account never received -- a file too large
    // to keep -- must not be offered as if it were there.
    const present = new Set(files.map((file) => file.name));
    state.file_index = (state.file_index || []).filter((entry) => present.has(entry.name));
    const kept = new Set(artifacts.map((result) => result.name));
    state.artifacts = (state.artifacts || []).filter((entry) => kept.has(entry.name));

    const thread = names.has('thread.json') ? JSON.parse(decode(fetched.get('thread.json'))) : null;
    const campaign = await Campaign.restore(this.owner, id, {
      state, events: [...events.values()].sort((a, b) => a.seq - b.seq),
      files, artifacts, thread, threadAt: 0,
    }, this);
    // Already in step: everything here came from the account.
    const { marks } = await campaign.exportSince(null, { payload: false });
    this.remember(campaign.key, { ...marks, rev: state.rev || 0 });
    this.onChange();
    return campaign;
  }

  /** The campaigns' own records, for the agent reading its earlier work. */
  async remoteStates(ids) {
    const out = [];
    await pool(ids, PARALLEL, async (id) => {
      const rev = (this.rows.get(id) || {}).rev || 0;
      const cached = this.stateCache.get(id);
      if (cached && cached.rev === rev) { out.push(cached.state); return; }
      try {
        const manifest = await this.client.manifest(id);
        const found = manifest.objects.find((object) => object.name === 'state.json');
        if (!found) return;
        const state = JSON.parse(decode(await this.transfer.get(found.url)));
        this.stateCache.set(id, { rev, state });
        out.push(state);
      } catch { /* one that cannot be read is left out, not fatal */ }
    });
    return out;
  }

  /* --------------------------------------------------------- one device at a time */

  /**
   * Refuse to drive a campaign another device is driving.
   *
   * "Driving" is a live status, committed by somebody else, a moment ago. The
   * page that runs a campaign is the tab that holds it, so this is the only way
   * two laptops can end up both running one, and both writing its transcript.
   */
  async assertFree(id) {
    if (!this.enabled) return;
    await this.refreshIndex({ force: Date.now() - this.indexAt > 5000 });
    const row = this.rows.get(id);
    if (!row || !LIVE.includes(row.status) || row.writer === this.writer) return;
    const age = (this.serverNow - Number(row.committed || 0))
      + (Date.now() - this.indexAt) / 1000;
    if (age < FOREIGN_WINDOW_SECONDS) {
      throw new Error('this campaign was running on another device or tab a moment ago, '
        + 'and is probably still going. Wait for it to stop, or stop it there. '
        + `(It last saved ${Math.max(1, Math.round(age))} s ago.)`);
    }
  }

  /** Remove a campaign from the account. Throws if it cannot, and then nothing is deleted. */
  async remove(id) {
    if (!this.enabled) return;
    // A campaign that was working was being uploaded as it went. An upload
    // still in flight would land after the delete and put it back, and a retry
    // waiting on a timer would send what is left of it once the local copy is
    // gone, so both are dealt with before the account is asked to forget it.
    const sending = this.running.get(id);
    if (sending) await sending.catch(() => {});
    const retry = this.retrying.get(id);
    if (retry) { clearTimeout(retry); this.retrying.delete(id); }
    this.attempts.delete(id);
    // The settle timer too, which that upload may just have set: it would fire
    // while the delete is on its way and send the campaign once more.
    const settling = this.timers.get(id);
    if (settling) { clearTimeout(settling); this.timers.delete(id); }
    this.dirty.delete(id);
    await this.client.remove(id);
    this.rows.delete(id);
    this.failed.delete(id);
    this.skipped.delete(id);
    try { this.memory.remove(this.markKey(`${this.owner}/${id}`)); } catch { /* nothing */ }
    const timer = this.timers.get(id);
    if (timer) { clearTimeout(timer); this.timers.delete(id); }
    this.dirty.delete(id);
  }

  /* --------------------------------------------------------------- settings */

  snapshotPrefs() {
    const values = {};
    for (const name of this.memory.keys()) {
      if (!isPref(name)) continue;
      const value = this.memory.get(name);
      if (typeof value === 'string' && value.length <= 200) values[name] = value;
    }
    return values;
  }

  /**
   * Take the account's settings, once per version of them.
   *
   * The account wins the first time it is seen on this device and whenever it
   * has changed since, and never overwrites a setting changed here in between:
   * this device's edits are pushed by `pushPrefs` shortly after they are made.
   */
  async pullPrefs() {
    if (!this.enabled) return false;
    let found;
    try { found = await this.client.prefs(); } catch { return false; }
    const seen = Number(this.memory.get(PREF_PULLED) || 0);
    if (!found || !found.updated || found.updated <= seen) return false;
    for (const [name, value] of Object.entries(found.values || {})) {
      if (isPref(name)) this.memory.set(name, value);
    }
    this.memory.set(PREF_PULLED, String(found.updated));
    this.pushedPrefs = JSON.stringify(this.snapshotPrefs());
    return true;
  }

  async pushPrefs() {
    if (!this.enabled) return false;
    const values = this.snapshotPrefs();
    const text = JSON.stringify(values);
    if (text === this.pushedPrefs) return false;
    try {
      const saved = await this.client.savePrefs(values);
      this.pushedPrefs = text;
      if (saved && saved.updated) this.memory.set(PREF_PULLED, String(saved.updated));
      return true;
    } catch {
      return false;                  // tried again at the next tick
    }
  }

  startPrefs(everyMs = 20_000) {
    this.stopPrefs();
    this.prefsTimer = setInterval(() => { this.pushPrefs().catch(() => {}); }, everyMs);
  }

  stopPrefs() {
    if (this.prefsTimer) clearInterval(this.prefsTimer);
    this.prefsTimer = null;
  }

  /* ------------------------------------------------------------------ status */

  status() {
    const problems = [this.indexProblem, ...this.failed.values()].filter(Boolean);
    const skipped = [...this.skipped.entries()].flatMap(([id, names]) => names.map((name) => `${id}/${name}`));
    if (skipped.length) {
      problems.push(`${skipped.length} file(s) are over ${MAX_OBJECT_BYTES / 1024 / 1024} MB and `
        + 'stay on this device only.');
    }
    return {
      enabled: this.enabled,
      unavailable: this.unavailable,
      saving: this.running.size,
      waiting: this.timers.size + this.retrying.size,
      campaigns: this.rows.size,
      usage: this.usage,
      last: this.last,
      problem: problems[0] || '',
      problems,
    };
  }
}

export { FOREIGN_WINDOW_SECONDS, MAX_OBJECT_BYTES };
