// Just enough IndexedDB to run web/src/agent/store.js in node.
//
// Importing this installs `indexedDB` and `IDBKeyRange` on the global object.
// It exists so `tools/check_agent.mjs` exercises the real store -- the keying
// by owner, the append-only sequence, the ranges the event log is read with --
// rather than a stand-in that would agree with whatever the code did.
//
// It is NOT an IndexedDB. There are no versions beyond the first upgrade, no
// durability, no concurrent transactions and no structured clone: values go in
// and come out by reference. Everything store.js uses is here and nothing
// else, and if store.js grows a call this does not have, it will throw rather
// than quietly pass.

/** IndexedDB key order, for the composite [owner/id, seq] keys the store uses. */
function compare(a, b) {
  const aArray = Array.isArray(a);
  const bArray = Array.isArray(b);
  if (aArray && bArray) {
    for (let i = 0; i < Math.max(a.length, b.length); i += 1) {
      if (a[i] === undefined) return -1;
      if (b[i] === undefined) return 1;
      const order = compare(a[i], b[i]);
      if (order) return order;
    }
    return 0;
  }
  if (aArray !== bArray) return aArray ? 1 : -1;      // arrays sort last
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return String(a) < String(b) ? -1 : (String(a) > String(b) ? 1 : 0);
}

class KeyRange {
  constructor(lower, upper, lowerOpen = false, upperOpen = false) {
    this.lower = lower;
    this.upper = upper;
    this.lowerOpen = lowerOpen;
    this.upperOpen = upperOpen;
  }

  static bound(lower, upper, lowerOpen = false, upperOpen = false) {
    return new KeyRange(lower, upper, lowerOpen, upperOpen);
  }

  static only(value) { return new KeyRange(value, value); }

  static lowerBound(value, open = false) { return new KeyRange(value, undefined, open, false); }

  static upperBound(value, open = false) { return new KeyRange(undefined, value, false, open); }

  includes(key) {
    if (this.lower !== undefined) {
      const order = compare(key, this.lower);
      if (order < 0 || (this.lowerOpen && order === 0)) return false;
    }
    if (this.upper !== undefined) {
      const order = compare(key, this.upper);
      if (order > 0 || (this.upperOpen && order === 0)) return false;
    }
    return true;
  }
}

/** A request whose handlers are attached after it is returned, as the real one does. */
function request(work) {
  const req = { onsuccess: null, onerror: null, result: undefined, error: null };
  queueMicrotask(() => {
    try {
      req.result = work();
      if (req.onsuccess) req.onsuccess({ target: req });
    } catch (error) {
      req.error = error;
      if (req.onerror) req.onerror({ target: req });
    }
  });
  return req;
}

function readPath(value, path) {
  if (Array.isArray(path)) return path.map((part) => value[part]);
  return value[path];
}

class Index {
  constructor(store, keyPath) {
    this.store = store;
    this.keyPath = keyPath;
  }

  getAll(query) {
    return request(() => this.store.matching(this.keyPath, query).map(([, value]) => value));
  }

  openKeyCursor(query) {
    const rows = this.store.matching(this.keyPath, query);
    const req = { onsuccess: null, onerror: null };
    let at = 0;
    const step = () => {
      queueMicrotask(() => {
        if (at >= rows.length) {
          if (req.onsuccess) req.onsuccess({ target: { result: null } });
          return;
        }
        const [primaryKey] = rows[at];
        at += 1;
        const cursor = { primaryKey, continue: step };
        if (req.onsuccess) req.onsuccess({ target: { result: cursor } });
      });
    };
    step();
    return req;
  }
}

class ObjectStore {
  constructor(name, keyPath) {
    this.name = name;
    this.keyPath = keyPath;
    this.rows = new Map();          // serialised key -> value
    this.indexes = new Map();
  }

  createIndex(name, keyPath) {
    const index = new Index(this, keyPath);
    this.indexes.set(name, index);
    return index;
  }

  index(name) {
    const found = this.indexes.get(name);
    if (!found) throw new Error(`no index called ${name} on ${this.name}`);
    return found;
  }

  static id(key) { return JSON.stringify(key); }

  put(value) {
    this.rows.set(ObjectStore.id(readPath(value, this.keyPath)), value);
    return request(() => value);
  }

  get(key) {
    return request(() => this.rows.get(ObjectStore.id(key)));
  }

  delete(key) {
    return request(() => this.rows.delete(ObjectStore.id(key)));
  }

  getAll(query) {
    return request(() => this.sorted()
      .filter(([key]) => !query || (query instanceof KeyRange
        ? query.includes(key) : compare(key, query) === 0))
      .map(([, value]) => value));
  }

  sorted() {
    return [...this.rows.values()]
      .map((value) => [readPath(value, this.keyPath), value])
      .sort((a, b) => compare(a[0], b[0]));
  }

  /** Rows whose index key matches, as [primaryKey, value]. */
  matching(indexPath, query) {
    return this.sorted().filter(([, value]) => {
      const key = readPath(value, indexPath);
      if (query === undefined || query === null) return true;
      return query instanceof KeyRange ? query.includes(key) : compare(key, query) === 0;
    });
  }
}

class Transaction {
  constructor(db, names) {
    this.db = db;
    this.names = names;
    this.oncomplete = null;
    this.onerror = null;
    this.onabort = null;
    this.error = null;
    this.done = false;
    // Settled after the microtasks the requests queued have run. Two rounds,
    // because openKeyCursor walks a row at a time.
    queueMicrotask(() => queueMicrotask(() => queueMicrotask(() => {
      if (this.done) return;
      this.done = true;
      if (this.oncomplete) this.oncomplete();
    })));
  }

  objectStore(name) {
    const found = this.db.stores.get(name);
    if (!found) throw new Error(`no object store called ${name}`);
    return found;
  }

  abort() {
    if (this.done) return;
    this.done = true;
    if (this.onabort) this.onabort();
  }
}

class Database {
  constructor() {
    this.stores = new Map();
    this.objectStoreNames = { contains: (name) => this.stores.has(name) };
  }

  createObjectStore(name, { keyPath }) {
    const store = new ObjectStore(name, keyPath);
    this.stores.set(name, store);
    return store;
  }

  transaction(names, mode) {
    void mode;
    return new Transaction(this, Array.isArray(names) ? names : [names]);
  }
}

const databases = new Map();

const factory = {
  open(name) {
    const req = { onsuccess: null, onerror: null, onupgradeneeded: null, result: null };
    queueMicrotask(() => {
      let db = databases.get(name);
      const fresh = !db;
      if (fresh) {
        db = new Database();
        databases.set(name, db);
      }
      req.result = db;
      if (fresh && req.onupgradeneeded) req.onupgradeneeded({ target: req });
      if (req.onsuccess) req.onsuccess({ target: req });
    });
    return req;
  },
  deleteDatabase(name) {
    databases.delete(name);
    return request(() => true);
  },
};

globalThis.indexedDB = factory;
globalThis.IDBKeyRange = KeyRange;

export { factory as indexedDB, KeyRange as IDBKeyRange };
