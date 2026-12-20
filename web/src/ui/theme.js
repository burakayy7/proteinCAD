// Light or dark, and remembering which.
//
// The two themes themselves live in styles.css, as two sets of custom
// properties. This module does three small things and holds no colours of its
// own: it decides which set is in force, remembers that across reloads, and
// reads the viewport colour back out of the stylesheet for the one consumer
// that needs it as a number -- the WebGL renderer, which cannot use a CSS
// variable for the clear colour, the scene background or the depth-cue fog.
//
// Reading it back rather than keeping a copy here is the point. A second copy
// is a second thing to edit, and the failure it produces is a viewport that
// stays dark inside a light interface -- visible to everyone, and traceable to
// nothing, because both values look correct where they are written.

const KEY = 'proteincad.theme';
const THEMES = ['dark', 'light'];
const FALLBACK = 'dark';

/**
 * The theme to open with: whatever was chosen last, else dark.
 *
 * Dark rather than the operating system's preference, deliberately -- this
 * stays what it has always been until someone asks for otherwise. To follow
 * the system instead, return
 *
 *     matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'
 *
 * in place of FALLBACK below. The stored choice should still win over it, so
 * that a reader who switches to light on a dark-mode machine keeps light.
 */
export function storedTheme() {
  try {
    const saved = localStorage.getItem(KEY);
    if (THEMES.includes(saved)) return saved;
  } catch {
    // A private window, or storage switched off. Not worth reporting: the
    // theme simply does not persist, and everything else still works.
  }
  return FALLBACK;
}

/** Put a theme in force. Returns the theme actually applied. */
export function applyTheme(name) {
  const theme = THEMES.includes(name) ? name : FALLBACK;
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem(KEY, theme);
  } catch { /* as above */ }
  return theme;
}

export function otherTheme(name) {
  return name === 'light' ? 'dark' : 'light';
}

/**
 * The viewport colour of the theme currently in force, as the 0xrrggbb integer
 * three.js wants.
 *
 * Call this after applyTheme: it is the computed value, so it reflects the
 * attribute that was just set.
 */
export function viewportColor() {
  const css = getComputedStyle(document.documentElement).getPropertyValue('--viewport');
  const hex = parseCssColor(css);
  return hex === null ? 0x0e1116 : hex;
}

/**
 * `#abc`, `#aabbcc` or `rgb()`/`rgba()` to an integer; null for anything else.
 *
 * Deliberately narrow. Browsers return custom properties as the author wrote
 * them -- not as a resolved colour -- so this only has to read the forms this
 * stylesheet actually uses, and anything else should fall back visibly rather
 * than be guessed at.
 */
export function parseCssColor(text) {
  const value = (text || '').trim();

  const short = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(value);
  if (short) {
    const [, r, g, b] = short;
    return parseInt(r + r + g + g + b + b, 16);
  }

  const long = /^#([0-9a-f]{6})$/i.exec(value);
  if (long) return parseInt(long[1], 16);

  const rgb = /^rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)/i.exec(value);
  if (rgb) {
    const channel = (n) => Math.max(0, Math.min(255, Math.round(parseFloat(n))));
    return (channel(rgb[1]) << 16) | (channel(rgb[2]) << 8) | channel(rgb[3]);
  }

  return null;
}
