// Just enough DOM to build a panel in node.
//
// Nothing in here is a browser and it should not grow into one: no layout, no
// CSS, no real selectors. It exists so a check can build a piece of the UI,
// look at what is on screen and press a button, which is the part of the UI
// that has actual logic in it. Sibling of tools/fake_indexeddb.mjs.
//
// `onScreen` is the one non-DOM addition, and it is the whole point: these
// panels show and hide with the `hidden` property, so "can the person see
// this" means "is this hidden, or inside anything hidden".

class Txt {
  constructor(text) { this.nodeValue = String(text); this.childNodes = []; }
  get textContent() { return this.nodeValue; }
}

class Node {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.childNodes = [];
    this.parentElement = null;
    this.attrs = {};
    this.listeners = {};
    this.className = '';
    this.dataset = {};
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.innerHTML = '';
    this.scrollTop = 0; this.clientHeight = 0; this.scrollHeight = 0;
    this.offsetHeight = 0;
    this.style = { setProperty() {}, };
    const self = this;
    this.classList = {
      add: (c) => { if (!self.has(c)) self.className = `${self.className} ${c}`.trim(); },
      remove: (c) => { self.className = self.classes().filter((x) => x !== c).join(' '); },
      contains: (c) => self.has(c),
      toggle: (c, on) => (on === undefined ? (self.has(c) ? self.classList.remove(c)
                                                          : self.classList.add(c))
                          : (on ? self.classList.add(c) : self.classList.remove(c))),
    };
  }
  classes() { return this.className.split(/\s+/).filter(Boolean); }
  has(c) { return this.classes().includes(c); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'title') this.title = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(child) { child.parentElement = this; this.childNodes.push(child); return child; }
  removeChild(child) {
    this.childNodes = this.childNodes.filter((c) => c !== child);
    child.parentElement = null;
    return child;
  }
  append(...kids) { for (const k of kids) this.appendChild(k); }
  get firstChild() { return this.childNodes[0] || null; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(''); }
  set textContent(text) {
    this.childNodes = [];
    if (text !== '' && text !== null && text !== undefined) this.appendChild(new Txt(text));
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  focus() {}
  fire(type, event = {}) {
    for (const fn of this.listeners[type] || []) fn({ preventDefault() {}, ...event });
  }
  *walk() { yield this; for (const c of this.childNodes) if (c.walk) yield* c.walk(); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const want = sel.replace(/^\./, '');
    return [...this.walk()].filter((n) => n !== this && n.has(want));
  }
  // Hidden here or hidden by any ancestor: what the person can actually see.
  get onScreen() {
    for (let n = this; n; n = n.parentElement) if (n.hidden) return false;
    return true;
  }
}

export function install() {
  globalThis.document = {
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => new Txt(text),
  };
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
  };
  globalThis.ResizeObserver = class { observe() {} };
  globalThis.MutationObserver = class { observe() {} };
  return new Node('div');
}
