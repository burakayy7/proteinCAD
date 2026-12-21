# Site updates: what proteinCAD changed that the website should follow

The public website (the `adumbra` repository, a sibling folder of this one) describes proteinCAD in a
few places. When proteinCAD changes in a way a visitor of that site would notice, or that makes a line
on the site wrong, the change is written down here, once, so an agent working on the site can make it.

This file is a hand-off, not a changelog. `docs/status.md` stays the record of what has run; an entry
here only says what the site should do about it and points back to that record.

## For the agent working on proteinCAD

**Add an entry only when the owner tells you to.** Do not log changes on your own.

An entry belongs here when one of these is true:

1. **A model, engine or tool changes status in `docs/status.md`.** For example "never run" becomes
   "runs", or something the site lists as working has broken or been removed. The site keeps a model
   under "Ready for testing" until its row in `docs/status.md` starts with "runs", then moves it into its
   group (Backbones, Sequences, Structure, Sites).
2. **A visitor can do something new in the app**, or something the site says they can do no longer works
   (the page's lines are Look, Design, Check, Move, Agent).
3. **A name or a number on the site changes**: a model, a provider, the app or documentation address.
4. **A design is worth a box in the site's gallery.** Say which file and which run saved it, and warn the
   owner that publishing puts its full sequence on the public site.

It does not belong here: refactors, tests, deployment and cost work, bug fixes nobody would see, notes
on how Bob behaves, campaign lessons, documentation-only changes, tweaks to `web/` that leave every
sentence on the site true, and anything that has not actually run (the rule of `docs/status.md`
applies: nothing is logged before it has a record there).

When you add one:

- Put it at the top of the log, newest first, in the format below, with today's date.
- Write what the **site** should do, in plain words and as exactly as you can ("move X from A to B"),
  not what the code did.
- Point to the `docs/status.md` row or section that backs it.
- State the limit of the evidence in `Limit`, if there is one (for example "ran locally, never hosted"),
  so the person applying it does not claim more. Leave it out if there is none.
- This repository is public: no keys, no private names, nothing beyond what `docs/status.md` already says.
- If you are unsure it qualifies, say so to the owner instead of adding it.

## For the agent working on the website

Read the entries marked `pending`. Where things live in the `adumbra` repository:

| What | File |
|---|---|
| The page's lines (Look, Design, Check, Move, Agent) and the models list | `src/pages/platform.astro` (`uses`, `models`) |
| The gallery boxes and their downloads | `scripts/gallery.manifest.json`, then `npm run gallery` |
| The hinge figure on the home page | `scripts/make-hinge.mjs`, `src/components/HingeViewer.astro` |
| The app and documentation addresses | `src/site.config.ts` |

How to apply one:

- Make only the change the entry names. If it is ambiguous, or applying it would make the page say
  something the `Limit` does not support, stop and ask the owner.
- Site copy is kept to a minimum: visuals and a few words, no sentences explaining what is going on, and
  no "not verified" lines on the page. Nothing on the page may be incorrect.
- Check with `npx astro check` and `npx astro build`, and look at the page in a browser. Do not use
  `npm run dev` or `npm run build` there: they copy this repository's working tree into the site.
- Then edit the entry's `Site` line in this file to `applied <date>` and the adumbra commit, or
  `applied <date>, uncommitted`. Use `declined <date>: <reason>` if the owner decides against it.
- Do not commit or push unless the owner asks.

## Log

Format:

```
### YYYY-MM-DD · short title
- **Site change:** what to do, where.
- **Why:** the docs/status.md row or section that backs it.
- **Limit:** what the evidence does not cover. (omit if none)
- **Site:** pending
```

### 2026-12-20 · LigandMPNN is in use, no longer "Ready for testing"
- **Site change:** on the proteinCAD page, in the models list, take LigandMPNN out of "Ready for testing"
  and put it in "Sequences", next to ProteinMPNN. Leave RFdiffusion All-Atom, Proteina-Complexa and
  RPXDock where they are: their rows in `docs/status.md` still say "never run".
- **Why:** its row in `docs/status.md` (sequence, seeing the ligand) now reads "runs locally, by the agent
  and from the panel (20 Dec)". `tools/check_ligandmpnn.py --run` passed 136 of 136, and the agent and the
  panel's "sequence what is loaded" control both sequenced a haem-bound chain. See [ligandmpnn.md](ligandmpnn.md).
- **Limit:** it has run on this Mac only. It has never run on the hosted GPU (the last hosted attempt, 1 Dec,
  failed for want of its weights, which have since been published). The site says the app runs on "our
  GPUs", so the owner decides whether a local run is enough. They have said it is in use.
- **Site:** pending
