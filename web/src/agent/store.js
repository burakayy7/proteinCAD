// Where a campaign lives when there is no server to put it on.
//
// On a laptop a campaign is `data/agents/<id>/` -- a directory, append-only,
// written before each step so a crash loses at most the step in flight. The
// hosted site has no such disk: the page is a static folder and the API is a
// Lambda that must not grow a filesystem. So the record moves into the
// browser, and keeps the same shape:
//
//     IndexedDB "proteincad-agent"
//       campaigns   one record per campaign: goal, budget, spend, status,
//                   the provider's thread id, the notes
//       events      append-only, keyed [owner/id, seq] -- the transcript
//       files       the workspace: structures fetched, crops, rings
//       artifacts   what the person downloads
//
// WHOSE CAMPAIGN IS WHOSE
//
// Everything is keyed by `owner/id`, where owner is the Cognito subject of
// whoever is signed in -- so two accounts sharing a laptop see two separate
// sets of campaigns, and signing out hides them rather than merging them.
// Nothing is encrypted: IndexedDB is already walled off per origin, and a
// person with the browser open is the person whose campaigns these are. What
// this does NOT do is protect a campaign from somebody with the machine; it
// is the same trust boundary as the files in `data/` on a laptop.
//
// AND WHEN THE BROWSER FORGETS
//
// IndexedDB is durable but not guaranteed: a browser under storage pressure
// may evict it, and clearing site data certainly does. Two things answer that.
// `persist()` asks the browser to exempt us, which Firefox and Chrome grant to
// a site the person actually uses. And `mirror` -- set by the panel when it is
// signed in -- gets a snapshot after every step, which is what makes a
// campaign survive a different machine. The mirror is a copy, never the
// source: everything here works with it unset, which is what happens on a
// laptop and in Colab.

const DB_NAME = 'proteincad-agent';
const DB_VERSION = 1;

export const IDLE = 'idle';
export const THINKING = 'thinking';
export const RUNNING = 'running';
export const BLOCKED = 'blocked';
export const FAILED = 'failed';
export const CANCELLED = 'cancelled';
export const LIVE = [THINKING, RUNNING];

/** Same numbers as agent.py, and for the same reasons. */
export const BUDGET = { turns: 40, tool_calls: 240, gpu_jobs: 12 };

/** How much coordinate data the viewer may hand a new campaign. */
export const HANDOVER_BYTES = 8_000_000;

let opening = null;

function open() {
  if (opening) return opening;
  opening = new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('this browser has no IndexedDB, so a campaign has nowhere to live. '
        + 'Private windows in some browsers block it.'));
      return;
    }
    const request = indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains('campaigns')) {
        const store = db.createObjectStore('campaigns', { keyPath: 'key' });
        store.createIndex('owner', 'owner');
      }
      if (!db.objectStoreNames.contains('events')) {
        const store = db.createObjectStore('events', { keyPath: ['key', 'seq'] });
        store.createIndex('key', 'key');
      }
      if (!db.objectStoreNames.contains('files')) {
        db.createObjectStore('files', { keyPath: ['key', 'name'] })
          .createIndex('key', 'key');
      }
      if (!db.objectStoreNames.contains('artifacts')) {
        db.createObjectStore('artifacts', { keyPath: ['key', 'name'] })
          .createIndex('key', 'key');
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(new Error(
      `the campaign store could not be opened: ${request.error && request.error.message}`));
  });
  return opening;
}

/** Ask the browser not to evict us. Best effort; nothing depends on a yes. */
export async function persist() {
  try {
    if (navigator.storage && navigator.storage.persist) {
      return await navigator.storage.persist();
    }
  } catch {
    // Not supported, or refused. The mirror is the real answer anyway.
  }
  return false;
}

/** How much room the campaigns are using, when the browser will say. */
export async function usage() {
  try {
    if (navigator.storage && navigator.storage.estimate) {
      const { usage: used = 0, quota = 0 } = await navigator.storage.estimate();
      return { used, quota };
    }
  } catch {
    // Chrome in a private window refuses; the number is a nicety.
  }
  return { used: 0, quota: 0 };
}

function run(storeNames, mode, work) {
  return open().then((db) => new Promise((resolve, reject) => {
    const tx = db.transaction(storeNames, mode);
    let result;
    tx.oncomplete = () => resolve(result);
    tx.onerror = () => reject(tx.error || new Error('the campaign store refused a write'));
    tx.onabort = () => reject(tx.error || new Error('the campaign store aborted a write'));
    try {
      result = work(...storeNames.map((name) => tx.objectStore(name)));
    } catch (error) {
      try { tx.abort(); } catch { /* already going down */ }
      reject(error);
    }
  }));
}

function wrap(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

/** A campaign id in the same shape the server makes: 16 hex characters. */
export function newId() {
  return hex(crypto.getRandomValues(new Uint8Array(8)));
}

/** The first line of a goal, as a title. Mirrors _title in agent.py. */
export function titleOf(goal) {
  const line = String(goal || '').trim().split('\n')[0].trim();
  if (line.length <= 60) return line || 'untitled campaign';
  return `${line.slice(0, 57).trimEnd()}…`;
}

/** Names that cannot climb out of the workspace. Mirrors _name in agent_tools. */
export function safeName(name) {
  const bare = String(name || '').trim().replace(/\\/g, '/').split('/').pop();
  const clean = bare.replace(/[^A-Za-z0-9._-]/g, '_').replace(/^\.+/, '');
  if (!clean) throw new Error('that is not a usable file name');
  return clean.slice(0, 120);
}

/**
 * One goal, its record, and its workspace.
 *
 * The same surface as `Campaign` in agent.py, method for method, because
 * `tools.js` is a port of `agent_tools.py` and a different surface here would
 * mean rewriting every tool rather than translating it.
 */
export class Campaign {
  constructor(owner, state, mirror = null) {
    this.owner = owner || 'local';
    this.state = state;
    this.mirror = mirror;
    this._dirty = false;
    // Set by `BrowserAgent.delete` before the rows go. A loop still stepping this
    // campaign -- stalled in a model call, say -- finds every write below a no-op,
    // so nothing it does when it wakes can put the campaign back.
    this.deleted = false;
  }

  get id() { return this.state.id; }

  get key() { return `${this.owner}/${this.state.id}`; }

  get cancelled() { return Boolean(this.state.cancel_requested) || this.deleted; }

  /**
   * A write to this campaign's rows, unless it has been deleted.
   *
   * The check is inside the transaction, not before it: `run` opens the database
   * first, so a write that passed an outer check could still start its
   * transaction after `Campaign.remove` had finished and rebuild what it deleted.
   * Here the flag is read in the same turn the transaction is made, and a
   * transaction made before the delete runs before it.
   */
  _notDeleted() {
    if (this.deleted) throw new Error('this campaign was deleted, so nothing was written');
  }

  _write(stores, work) {
    return run(stores, 'readwrite', (...handles) => {
      if (this.deleted) return undefined;
      return work(...handles);
    });
  }

  static async create(owner, goal, options = {}) {
    const id = newId();
    const now = Date.now() / 1000;
    const state = {
      id,
      goal: String(goal || ''),
      title: titleOf(goal),
      status: IDLE,
      created: now,
      updated: now,
      budget: { ...BUDGET, ...(options.budget || {}) },
      spent: { turns: 0, tool_calls: 0, gpu_jobs: 0 },
      usage: { input: 0, output: 0, total: 0, cached: 0, reasoning: 0 },
      response_id: '',
      // null, like the Python agent's. It was `[]`, which is an empty array
      // and therefore truthy, so "is there a gate?" answered yes on every
      // campaign that had never had one.
      pending: null,
      batch: null,
      approved: [],
      auto_approve: Boolean(options.autoApprove),
      notes: [],
      note_count: 0,
      seq: 0,
      error: '',
      model: String(options.model || ''),
      jobs: [],
      scans: [],
      // What the person is looking at now, kept fresh by the viewer rather
      // than frozen at the start. See Campaign.watchScene below.
      scene: options.scene ? { at: now, scene: options.scene } : null,
      watch_scene: Boolean(options.scene),
    };
    const campaign = new Campaign(owner, state, options.mirror || null);
    await run(['campaigns'], 'readwrite', (store) => {
      store.put({ key: campaign.key, owner: campaign.owner, ...state });
    });
    if (options.structures) await campaign.takeStructures(options.structures);
    return campaign;
  }

  static async load(owner, id, mirror = null) {
    const record = await run(['campaigns'], 'readonly',
                             (store) => wrap(store.get(`${owner}/${id}`)));
    const found = await record;
    if (!found) return null;
    const { key, owner: had, ...state } = found;
    return new Campaign(had || owner, state, mirror);
  }

  static async list(owner, limit = 30) {
    const rows = await run(['campaigns'], 'readonly',
                           (store) => wrap(store.index('owner').getAll(owner)));
    const found = await rows;
    return found
      .sort((a, b) => (b.updated || b.created || 0) - (a.updated || a.created || 0))
      .slice(0, limit)
      .map((row) => summaryOf(row));
  }

  /**
   * Every campaign this account has here, as the records themselves, newest
   * first. `list` is what the panel draws and is kept small on purpose; this is
   * what the agent reads when it looks at earlier work -- notes, results with
   * the notes on them, the file index -- and is only asked for by a tool.
   */
  static async states(owner, limit = 100) {
    const rows = await run(['campaigns'], 'readonly',
                           (store) => wrap(store.index('owner').getAll(owner)));
    const found = await rows;
    return found
      .sort((a, b) => (b.updated || b.created || 0) - (a.updated || a.created || 0))
      .slice(0, limit)
      .map(({ key, owner: had, ...state }) => state);
  }

  /**
   * Delete one campaign and everything filed under it: the record, its events,
   * its workspace files, its results and the saved thread.
   *
   * One transaction, so a tab closed halfway leaves the campaign whole or gone
   * rather than a record with no events. Keyed by owner as well as id: what one
   * account may delete is its own campaigns, whatever id is asked for.
   */
  static async remove(owner, id) {
    const key = `${owner}/${id}`;
    await run(['campaigns', 'events', 'files', 'artifacts'], 'readwrite',
              (campaigns, events, files, artifacts) => {
                campaigns.delete(key);
                files.delete([`${key}#thread`, 'thread']);
                for (const store of [events, files, artifacts]) {
                  store.index('key').openKeyCursor(IDBKeyRange.only(key)).onsuccess = (e) => {
                    const cursor = e.target.result;
                    if (!cursor) return;
                    store.delete(cursor.primaryKey);
                    cursor.continue();
                  };
                }
              });
  }

  /**
   * The scene the viewer handed over, written into the workspace.
   *
   * A campaign started from the Agent tab usually has something on screen
   * already, and the agent being unable to see it is the difference between
   * "make this turn" and "make what turn".
   */
  /**
   * The viewer says what is on screen now. Replaces what it said before.
   *
   * State rather than an event, for the reason the Python one gives: an event
   * would put the whole scene into the transcript every time the camera
   * moved, and the model would pay for it on every turn after that.
   */
  async watchScene(scene, structures) {
    if (!this.state.watch_scene) {
      return { watching: false,
               why: 'this campaign was started without the scene, so the viewer '
                    + 'is not shared with it' };
    }
    if (scene && typeof scene === 'object') {
      this.state.scene = { at: Date.now() / 1000, scene };
    }
    const written = await this.takeStructures(structures);
    await this.save();
    return { watching: true, written };
  }

  async takeStructures(structures) {
    const written = [];
    let budget = HANDOVER_BYTES;
    for (const entry of structures || []) {
      // `pdb` first, because `pdb` is what the viewer actually sends:
      // app.sceneStructures() returns {name, pdb}. Reading only `text` meant
      // every entry was empty, every entry was skipped, and the handover
      // silently wrote nothing -- so on the hosted site "hand over what is
      // loaded" did nothing at all, and an agent asked about the structure on
      // screen could only report that it did not have it. The Python agent
      // takes both names, which is why this never showed up there.
      const text = String((entry && (entry.pdb || entry.text)) || '');
      if (!text.trim()) continue;
      if (text.length > budget) break;
      budget -= text.length;
      const name = safeName((entry && entry.name) || `scene-${written.length + 1}.pdb`);
      await this.writeFile(name, text);
      written.push(name);
    }
    if (written.length) {
      this.state.handover = written;
      await this.save();
    }
    return written;
  }

  async save() {
    this.state.updated = Date.now() / 1000;
    // A counter, not a clock. Two laptops disagree about what time it is, and
    // "which copy is newer" has to be answered the same way on both.
    this.state.rev = (this.state.rev || 0) + 1;
    const snapshot = { key: this.key, owner: this.owner, ...this.state };
    await this._write(['campaigns'], (store) => { store.put(snapshot); });
    if (this.deleted) return;
    this._dirty = true;
    if (this.mirror) this.mirror.schedule(this);
  }

  /** Append one event. Returns it with its sequence number attached. */
  async append(event) {
    this.state.seq = (this.state.seq || 0) + 1;
    const record = {
      key: this.key,
      seq: this.state.seq,
      at: Date.now() / 1000,
      ...event,
    };
    await this._write(['events'], (store) => { store.put(record); });
    await this.save();
    const { key, ...plain } = record;
    return plain;
  }

  async events(since = 0, limit = 500) {
    const rows = await run(['events'], 'readonly', (store) => wrap(
      store.getAll(IDBKeyRange.bound([this.key, Number(since) + 1], [this.key, Infinity]))));
    const found = await rows;
    return found.slice(0, limit).map(({ key, ...plain }) => plain);
  }

  /** How the campaign ended, in its own words: its last message to the person. */
  async lastWords() {
    const rows = await (await run(['events'], 'readonly', (store) => wrap(
      store.getAll(IDBKeyRange.bound([this.key, 0], [this.key, Infinity])))));
    let last = '';
    for (const row of rows) {
      if (row.type === 'message' && row.role === 'assistant') last = String(row.text || '');
    }
    return last;
  }

  async addNote(kind, text) {
    this.state.notes = this.state.notes || [];
    this.state.notes.push({ kind: String(kind || 'note'), text: String(text), at: Date.now() / 1000 });
    this.state.note_count = this.state.notes.length;
    await this.save();
  }

  notes(limit = 0) {
    const all = this.state.notes || [];
    const taken = limit > 0 ? all.slice(-limit) : all;
    return taken.map((note) => `[${note.kind}] ${note.text}`).join('\n\n');
  }

  /** What the agent reads back when it asks what it has already done. */
  digest() {
    const state = this.state;
    return {
      goal: state.goal,
      status: state.status,
      budget: state.budget,
      spent: state.spent,
      notes: (state.notes || []).map((n) => ({ kind: n.kind, text: n.text })),
      jobs: state.jobs || [],
      scans: state.scans || [],
      artifacts: state.artifacts || [],
      files: (state.file_index || []).map((f) => f.name),
    };
  }

  /* --------------------------------------------------------------- the thread */

  // The conversation as the provider was last shown it, for a provider that
  // keeps none itself. Kept out of the campaign record, which is read whole on
  // every poll of the panel and is small for that reason. It sits in the files
  // store under a key of its own, so the workspace does not list it and no
  // database upgrade is needed.
  get threadKey() { return `${this.key}#thread`; }

  async loadThread() {
    const row = await (await run(['files'], 'readonly',
                                 (store) => wrap(store.get([this.threadKey, 'thread']))));
    return row ? row.thread : null;
  }

  async saveThread(thread) {
    await this._write(['files'], (store) => {
      store.put({ key: this.threadKey, name: 'thread', thread, at: Date.now() / 1000 });
    });
    if (this.deleted) return;
    // `save` is what normally tells the mirror something changed, and this does
    // not call it: the thread is deliberately kept out of the campaign record.
    if (this.mirror) this.mirror.schedule(this);
  }

  /* ------------------------------------------------------------ the workspace */

  async writeFile(name, text) {
    const clean = safeName(name);
    this._notDeleted();
    await this._write(['files'], (store) => {
      store.put({ key: this.key, name: clean, text: String(text),
                  bytes: String(text).length, at: Date.now() / 1000 });
    });
    await this._indexFiles();
    return clean;
  }

  async writeBinary(name, data) {
    const clean = safeName(name);
    const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
    this._notDeleted();
    await this._write(['files'], (store) => {
      store.put({ key: this.key, name: clean, binary: bytes,
                  bytes: bytes.length, at: Date.now() / 1000 });
    });
    await this._indexFiles();
    return clean;
  }

  async readFile(name) {
    const clean = safeName(name);
    const row = await (await run(['files'], 'readonly',
                                 (store) => wrap(store.get([this.key, clean]))));
    if (!row) return null;
    if (row.text !== undefined) return row.text;
    return new TextDecoder().decode(row.binary);
  }

  async readBinary(name) {
    const clean = safeName(name);
    const row = await (await run(['files'], 'readonly',
                                 (store) => wrap(store.get([this.key, clean]))));
    if (!row) return null;
    return row.binary instanceof Uint8Array
      ? row.binary : new TextEncoder().encode(row.text || '');
  }

  async hasFile(name) {
    try {
      const row = await (await run(['files'], 'readonly',
                                   (store) => wrap(store.get([this.key, safeName(name)]))));
      return Boolean(row);
    } catch {
      return false;
    }
  }

  async listFiles() {
    const rows = await (await run(['files'], 'readonly',
                                  (store) => wrap(store.index('key').getAll(this.key))));
    return rows
      .map((row) => ({ name: row.name, bytes: row.bytes || 0, at: row.at || 0,
                       binary: row.binary !== undefined,
                       download: `agent/${this.state.id}/files/${row.name}` }))
      .sort((a, b) => a.name.localeCompare(b.name));
  }

  async _indexFiles() {
    this.state.file_index = await this.listFiles();
    await this.save();
  }

  /* -------------------------------------------------------------- artifacts */

  async addArtifact(name, text, meta = {}) {
    const clean = safeName(name);
    const record = {
      name: clean,
      bytes: String(text).length,
      at: Date.now() / 1000,
      // The same path shape the server hands out, so the panel's Open and
      // Download buttons work unchanged -- `route.js` answers it instead of
      // Python. It goes IN the record rather than onto the return value:
      // `state.artifacts` is what the panel draws, and while this field was
      // only on the value handed back to the tool, both buttons were calling
      // `agentApi.get(undefined)` -- which matches no route, 404s, and is
      // swallowed. Pressing Open on a finished design did nothing at all.
      download: `agent/${this.state.id}/artifacts/${clean}`,
      ...meta,
    };
    this._notDeleted();
    await this._write(['artifacts'], (store) => {
      store.put({ key: this.key, text: String(text), ...record });
    });
    this.state.artifacts = (this.state.artifacts || []).filter((a) => a.name !== clean);
    this.state.artifacts.push(record);
    await this.save();
    // The event the Python agent appends too, so Bob says "saved <name>" with
    // an Open beside it whichever agent did the saving. Without it the result
    // appeared only in the panel's Results section, and a campaign watched in
    // the chat read as having produced nothing.
    await this.append({ type: 'artifact', artifact: record });
    return record;
  }

  async readArtifact(name) {
    const row = await (await run(['artifacts'], 'readonly',
                                 (store) => wrap(store.get([this.key, safeName(name)]))));
    return row ? row.text : null;
  }

  async listArtifacts() {
    const rows = await (await run(['artifacts'], 'readonly',
                                  (store) => wrap(store.index('key').getAll(this.key))));
    return rows.map(({ key, text, ...meta }) => meta);
  }

  /* ------------------------------------------------------------ the mirror */

  /**
   * What has changed since a watermark, for keeping a copy somewhere else.
   *
   * `mark` says what the other side already has: the highest event, and a
   * signature (`bytes:at`) for each file and result. Nothing here knows where
   * the copy goes. With `payload: false` it returns only the marks, which is how
   * a campaign just restored from elsewhere learns that it is already in step.
   *
   * Files carry `binary` as bytes and text as a string, because the other side
   * stores bytes and has to be told which was which: the file index in the
   * record says, and `restore` reads it back.
   */
  async exportSince(mark = {}, { payload = true } = {}) {
    const key = this.key;
    const sig = (row) => `${row.bytes || 0}:${row.at || 0}`;
    const read = (store, work) => run([store], 'readonly', work);
    const events = (await read('events', (rows) => wrap(rows.getAll(
      IDBKeyRange.bound([key, 0], [key, Infinity]))))).map(({ key: _, ...plain }) => plain);
    const files = await read('files', (rows) => wrap(rows.index('key').getAll(key)));
    const artifacts = await read('artifacts', (rows) => wrap(rows.index('key').getAll(key)));
    const thread = await read('files', (rows) => wrap(rows.get([this.threadKey, 'thread'])));

    const marks = {
      seq: events.reduce((top, row) => Math.max(top, row.seq), 0),
      files: Object.fromEntries(files.map((row) => [row.name, sig(row)])),
      artifacts: Object.fromEntries(artifacts.map((row) => [row.name, sig(row)])),
      thread: thread ? thread.at || 0 : 0,
    };
    if (!payload) return { marks };

    const known = mark || {};
    return {
      state: JSON.parse(JSON.stringify(this.state)),
      events: events.filter((row) => row.seq > (known.seq || 0)),
      files: files
        .filter((row) => (known.files || {})[row.name] !== sig(row))
        .map((row) => (row.binary !== undefined
          ? { name: row.name, binary: row.binary, bytes: row.bytes || 0, at: row.at || 0 }
          : { name: row.name, text: row.text, bytes: row.bytes || 0, at: row.at || 0 })),
      artifacts: artifacts
        .filter((row) => (known.artifacts || {})[row.name] !== sig(row))
        .map(({ key: _, ...row }) => row),
      // `null` is "nothing to send"; a thread that was never saved is not one.
      thread: thread && (known.thread || 0) !== (thread.at || 0) ? thread.thread : null,
      threadAt: thread ? thread.at || 0 : 0,
      marks,
    };
  }

  /**
   * Put a campaign that was kept elsewhere into this browser.
   *
   * The record goes in last. Listing is by record, so a restore that dies halfway
   * leaves rows nobody can see, rather than a campaign that opens with half its
   * transcript missing. Writing it again is harmless, which is what makes the
   * retry after a dropped connection simple.
   */
  static async restore(owner, id, parts, mirror = null) {
    const key = `${owner}/${id}`;
    const { state } = parts;
    await run(['events', 'files', 'artifacts'], 'readwrite', (events, files, artifacts) => {
      for (const row of parts.events || []) events.put({ key, ...row });
      for (const row of parts.files || []) {
        files.put({ key, name: row.name, bytes: row.bytes, at: row.at,
                    ...(row.binary !== undefined ? { binary: row.binary } : { text: row.text }) });
      }
      for (const row of parts.artifacts || []) artifacts.put({ key, ...row });
      if (parts.thread !== undefined && parts.thread !== null) {
        files.put({ key: `${key}#thread`, name: 'thread', thread: parts.thread,
                    at: parts.threadAt || 0 });
      }
    });
    await run(['campaigns'], 'readwrite', (store) => { store.put({ key, owner, ...state }); });
    return new Campaign(owner, state, mirror);
  }

  /* ----------------------------------------------------------------- budget */

  /** Empty while there is room; otherwise what ran out, in words. */
  overBudget() {
    const { budget, spent } = this.state;
    for (const [what, label] of [['turns', 'model turns'], ['tool_calls', 'tool calls'],
                                 ['gpu_jobs', 'GPU jobs']]) {
      if ((spent[what] || 0) >= (budget[what] || 0)) {
        return `this campaign has used its ${label} budget (${spent[what]} of `
          + `${budget[what]}). Raise it to carry on.`;
      }
    }
    return '';
  }

  async cancel() {
    this.state.cancel_requested = true;
    this.state.status = CANCELLED;
    await this.save();
  }

  toDict() {
    return summaryOf({ key: this.key, owner: this.owner, ...this.state });
  }
}

/**
 * The campaign as the panel draws it. Same keys as Campaign.to_dict in Python.
 *
 * `pending` is the one that matters most and the one that went missing: this
 * function used to export it under the name `gate`, which nothing reads. The
 * loop writes `state.pending`, the panel and Bob draw `campaign.pending`, and
 * for everything in between the approval simply was not in the payload -- so a
 * campaign that stopped to ask for a GPU job showed "waiting for you" with no
 * way to answer it, forever. The Python agent never had the bug because its
 * `to_dict` returns the whole state rather than a hand-written list of keys,
 * which is also why the list below is now checked against what the UI reads;
 * see `tools/check_agent.mjs`.
 */
/**
 * One result or workspace file, with the route that reads it back.
 *
 * Normalised on the way out and not only where it is written, because the
 * records already sitting in somebody's browser were written without a
 * `download` on them: doing it here gives a campaign that saved a design
 * yesterday working Open and Download buttons on the next poll, with no
 * migration and nothing to re-run.
 */
function readable(id, kind, entry) {
  const row = typeof entry === 'string' ? { name: entry } : (entry || {});
  const name = String(row.name || '');
  return { bytes: 0, at: 0, ...row, name,
           download: row.download || `agent/${id}/${kind}/${name}` };
}

/** A real approval: an object naming the tool it is waiting on. */
function isGate(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
         && Boolean(value.tool);
}

function summaryOf(row) {
  return {
    id: row.id,
    title: row.title,
    goal: row.goal,
    status: row.status,
    created: row.created,
    updated: row.updated,
    budget: row.budget,
    spent: row.spent,
    usage: row.usage,
    // How many times the conversation was folded, and where the line is.
    compaction: row.compaction || null,
    notes: (row.notes || []).length,
    seq: row.seq || 0,
    error: row.error || '',
    // A gate, or nothing -- never the empty array that older records hold in
    // this field, which is truthy and would draw an approval box asking the
    // person to approve `undefined`. Records already written cannot be fixed
    // by changing what `create` stores, so the normalising happens here.
    pending: isGate(row.pending) ? row.pending : null,
    artifacts: (row.artifacts || []).map((a) => readable(row.id, 'artifacts', a)),
    // Whole records, like `Campaign.to_dict` in Python -- the Workspace rows
    // draw a name, a size and two buttons off each entry, and a bare list of
    // names gave them a row reading `undefined` with nothing behind either.
    files: (row.file_index || []).map((f) => readable(row.id, 'files', f)),
    jobs: row.jobs || [],
    scans: row.scans || [],
    auto_approve: Boolean(row.auto_approve),
    model: row.model || '',
    where: 'browser',
  };
}
