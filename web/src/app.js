// Application state and behaviour.
//
// The App owns the document (a list of StructureViews), the selection, and the
// interaction modes. The UI modules under ui/ only read from it and call its
// methods; they never touch three.js directly. Everything the panels need to
// react to is announced through `on(event, handler)`.

import * as THREE from 'three';
import { Viewer } from './render/viewer.js';
import { StructureView } from './render/structureView.js';
import { MapView } from './render/mapView.js';
import { Markers } from './render/markers.js';
import { MutationPreview } from './render/mutatePreview.js';
import { Gizmo } from './render/gizmo.js';
import { parseStructure } from './io/load.js';
import { readCCP4Stream } from './io/ccp4.js';
import { DensityMap } from './core/density.js';
import { emdbId, entryUrl, mapUrl, readEbiEntry } from './io/emdb.js';
import {
  GeometricScorer, angleList, axisForMode, descriptors, detectAxis, expectedPeriod, mechanics,
  guessSplit, riseList, rotationalCase, splitComponents,
} from './core/landscape.js';
import {
  OPENING_MODELS, chooseDomain, modelById, packStructure, packedBuffers,
} from './core/opening.js';
import { writePDB, chainIdsFor, downloadText } from './io/write.js';
import {
  compileSelection, countMask, describeSelection, expandToResidues, maskForChain,
  maskForResidue,
} from './core/selection.js';
import { MorphError, morphInto, pairStructures, strain } from './core/morph.js';
// Two states of one protein out of the PDB: paired by sequence rather than by
// residue number, split into the parts that move as rigid bodies, and carried
// between the two along each part's own screw axis. See
// docs/conformational-shift.md for why each of those three replaced what the
// two-state slider did before.
import { AlignError, matchChains, representativeChains } from './core/align.js';
import { findDomains } from './core/domains.js';
import { buildTransition, compareMethods, frameAt } from './core/transition.js';
import {
  KNOWN_STATES_URL, describeKnown, knownPartners, loadKnownStates, normalizeId,
} from './core/knownstates.js';
import { describePartners, searchPartners } from './io/partners.js';
import { Kind, residueLetter } from './core/structure.js';
import { ELEMENT_H } from './core/elements.js';
import { DesignVolume } from './render/volume.js';
import {
  buildEsm3Spec, buildJobSpec, buildProditSpec, buildProteinaSpec, buildRfaaSpec, buildRfd3Spec,
  ligandsIn,
  ESM3_MODE_NEEDS, MODE_NEEDS, PROTEINA_MODE_NEEDS, dockArchitecture, foldNeeds, parseEntities,
  sequenceModel, sequencerSettings } from './design/spec.js';
import { throttle } from './ui/dom.js';
// Where the server is, and the token to reach it with. Everything under
// core/, io/ and design/ stays free of this: they are pure and node-testable,
// and the address of a deployment is not their business.
import * as api from './api.js';
import { createJobWatch } from './job-watch.js';

const MAX_STRUCTURES = 200;

export class App {
  constructor(elements) {
    this.elements = elements;
    this.viewer = new Viewer(elements.viewport);
    this.markers = new Markers(this.viewer, elements.labels);
    this.gizmo = new Gizmo(this.viewer);

    this.views = [];
    // Density maps, kept beside the structures rather than among them. A map
    // has no atoms, so every loop that walks chains, selects residues or
    // exports coordinates would otherwise have to ask each entry whether it is
    // really a molecule.
    this.maps = [];
    this.slots = new Map();
    this.nextSlot = 1;
    this.selection = new Map();
    this.hovered = null;
    this.mode = 'select';
    this.listeners = new Map();
    this.busyCount = 0;

    // The structure the tools act on. Set by loading, by clicking in the
    // viewport, or by clicking a row in the tree -- never inferred from load
    // order, which is what used to pin the move handle to the first structure.
    this.activeView = null;
    // The map the move handle is on, when it is on one. Separate from
    // activeView because a map is never a selection target.
    this.activeMap = null;
    this.transformTarget = 'structure'; // 'structure' | 'chain' | 'volume'

    // Design state: the residues to build against, the shape to fill, and the
    // jobs that have been sent off.
    this.hotspots = new Map(); // view -> Set of residue indices
    this.volume = null;
    this.jobs = [];
    // Which runners the server has, and what each can do, as the server says. Set
    // by the Design panel when it asks, and read to decide where stage two goes:
    // see `sequenceModel`. Empty and null until something has been heard.
    this.runners = [];
    this.runnerAbilities = null;
    // Asks the server for that list while the page is open: see job-watch.js.
    // `jobsSeen` is when it last answered, `jobsSaid` what it answered.
    this.jobWatch = createJobWatch({
      refresh: () => this.refreshJobs(),
      jobs: () => this.jobs,
      hosted: () => api.hosted(),
      worthAsking: () => !api.guarded() || api.auth.signedIn(),
      hidden: () => typeof document !== 'undefined' && document.hidden === true,
    });
    this.jobsSeen = 0;
    this.jobsSaid = '';
    // What is left of the caller's allowance, on a deployment that has one.
    // Null means nobody is counting.
    this.quota = null;
    this.design = {
      // Which model draws the backbone. The two have nothing in common but the
      // job envelope -- different protocols, different settings, different idea
      // of what an input is -- so each keeps its own protocol and its own
      // settings bag below, and switching engines does not disturb the other's.
      engine: 'rfdiffusion',
      // Which protocol this is, within the engine above. Everything else in
      // this object is the same whichever one it is; the protocol decides what
      // the scene has to provide and which settings are worth showing.
      mode: 'binder',
      // The protocol each engine was last on, so switching away and back is not
      // a reset.
      lastMode: {
        rfdiffusion: 'binder', esm3: 'generate', proteina: 'binder',
        rfdiffusion_aa: 'ligand', rfdiffusion3: 'binder', prodit: 'codesign',
      },
      cropRadius: 12,
      lengthMin: 60,
      lengthMax: 100,
      numDesigns: 4,
      seed: 0,
      // Empty means "use the one built from the picked residues", which is what
      // almost every run wants. Typed in, it wins -- and it is the only way to
      // express a motif, an inpainted span, or a chain break nothing can infer
      // from a click.
      contigs: '',
      // Every RFdiffusion setting, flat, named as the option catalogue names
      // it. Deliberately one bag rather than a field each: the catalogue comes
      // from the server, so a capability added there appears here without this
      // file changing. Only what is in here is sent, and absence means "leave
      // RFdiffusion's own default alone".
      rf: {
        // Diffusion steps. The model was trained at 50; fewer is proportionally
        // faster and proportionally rougher.
        steps: 50,
        // 0 is the binder-design recommendation and gives the best hit rate, at
        // the cost of a batch that looks like one idea four times.
        noiseScale: 0,
      },
      // The same, for ESM3. A bag of its own rather than a shared one: the two
      // catalogues have keys with the same names and different meanings, and
      // merging them would let a setting chosen for one engine be sent to the
      // other. Empty means "the plan the protocol brings with it".
      esm3: {},
      // And for Proteina-Complexa. Empty means its own defaults: a single pass,
      // and upstream's batch size. The server refuses the searches that need
      // AlphaFold2 rather than this file hiding them, so that the reason
      // reaches whoever asked.
      proteina: {},
      // And for RFdiffusionAA. Empty means the protocol's own defaults, which
      // are upstream's two step counts -- 100 for a ligand binder, 200 with a
      // motif -- and they arrive through `setDesignMode` like every other
      // protocol's.
      rfaa: {},
      // And for RFdiffusion3, whose settings are fields of a document rather
      // than flags: the selections in here are text, resolved on the other side
      // against the file that is sent.
      rfd3: {},
      // And for ProDiT, whose settings are keys in the config file the server
      // writes from upstream's own. Empty means the protocol's defaults, which
      // are upstream's numbers for upstream's configs.
      prodit: {},
      // Which molecule an all-atom design is around, as the residue name the
      // model matches on. Empty means "work it out from the file", which is
      // right whenever there is one candidate; the builder refuses to guess
      // between several, so this is what the picker below writes.
      ligand: '',
      // Stage two. A backbone has no sequence; ProteinMPNN picks one, cheaply
      // enough that asking for several costs nothing. Folding them is the
      // expensive part, so only the best few are checked.
      numSeqs: 8,
      // Stage three while stage two runs: the site number lands on the same
      // design as the fold's, which is the only way the two get read together.
      scoreSite: false,
      foldTop: 2,
      // Sampling temperature for the sequence. Low keeps to what the backbone
      // most wants; raise it for a batch that differs from itself.
      samplingTemp: 0.1,
      // What checks the fold: the server's choice, unless somebody makes it.
      folder: 'auto',
      foldWith: 'binder',
      // What chooses the amino acids. `auto` is the server's choice: LigandMPNN
      // where the structure holds a ligand, an ion or nucleic acid and the machine
      // has it, ProteinMPNN otherwise. `noise` and `sideChains` are LigandMPNN's
      // own; empty and false are "not said", and are not sent.
      sequencer: 'auto',
      noise: '',
      sideChains: false,
      // Predicting a complex. Whether the structure on screen is where the
      // chains come from, and what is typed beside it.
      predictScene: true,
      predictChains: '',
      predictBinder: '',
      predictText: '',
      predictPocket: '',
      predictCyclic: '',
      predictSamples: 1,
      predictRecycles: 3,
      predictPotentials: false,
      // Which Boltz checkpoint. `boltz1` is what has run; `boltz2` is the only
      // one that takes a template or answers an affinity, and it has not.
      predictor: 'boltz1',
      // Alignments by chain, read from files. Text, so it can go in a request.
      predictMsa: {},
      // Docking. One entry per component, in the architecture's order: which
      // structure on screen, which of its chains, which residues may take part.
      dockArchitecture: 'C3',
      dockParts: [],
      // Settings somebody changed. The rest are the server's own defaults.
      dockRun: {},
      // Stage three: PLACER over a site. `samples` is the work and `keep` is
      // how many come back as structures to look at -- the statistics are over
      // the whole ensemble either way. Fifty is upstream's own answer for side
      // chains; a pose wants more, and the panel says so where it is set.
      placerSamples: 50,
      placerKeep: 5,
      // Where to look, as PLACER reads it. Filled from the selection when
      // there is one -- see `siteFromSelection` -- because naming a residue by
      // typing `A-149` when you have just clicked it is work the app can do.
      placerResidue: '',
      placerLigand: '',
      placerMode: 'pocket',
      model: 'mock',
      includeLigands: false,
    };

    // The protocols and settings this build can be asked for, fetched once from
    // the server. Nothing here is written into the browser: the table lives
    // beside the command builder that reads it, so the panel and the command
    // line cannot drift apart.
    this.designModes = [];
    this.designEngines = [];
    this.designCatalogue = null;
    // Stage three's own catalogue: its two protocols, its settings, and the
    // prmsd thresholds that decide whether a site is one. Fetched rather than
    // written here for the same reason -- the panel's verdict and the worker's
    // must be the same numbers.
    this.placerCatalogue = null;
    // Set when the catalogue came back 401: the feature is there and the
    // person is not signed in, which is a different sentence from "this
    // server cannot".
    this.placerAuth = false;

    // Rotational landscape state. The rotor and the axle are sets of chain ids
    // per structure, because that is what the question is about -- "these
    // chains turn, those ones do not" -- and it survives the structures being
    // moved, recoloured or re-represented in between.
    this.rotor = new Map();  // view -> Set of chain ids
    this.axle = new Map();
    this.landscape = null;   // the scan last asked for, as the server reports it
    this.scanTimer = null;
    this.scanWorker = null;
    this.scanBackends = null;
    // Set when this deployment has no landscape API at all, with the reason.
    this.scanUnsupported = '';
    this.scanServerless = '';
    // Which landscape the Motion tab is showing. 'rotation' is one rigid part
    // turning against another and needs two of them; 'opening' is a single
    // chain coming apart locally and needs only one, which is why it is the
    // one that works on an arbitrary PDB entry.
    // Which landscape is showing. The default follows what is loaded rather
    // than being fixed -- a ring threaded on an axle opens on the rotational
    // scan, anything else on unfolding -- and stops following the moment the
    // choice is made by hand. See #probeLandscapeKind.
    this.landscapeKind = 'opening';
    this.landscapeKindPinned = false;
    this.landscapeKindWhy = '';
    // One probe per structure: the symmetry measurement behind it costs 60 ms
    // on a 219-chain motor and nothing on anything smaller, but it is the same
    // answer every time for a given structure.
    this.landscapeKindProbe = new WeakMap();
    this.opening = { model: OPENING_MODELS[0].id, chains: null, partitions: 1, maxUnits: 14 };
    this.openingScan = null;
    this.openingWorker = null;
    // Which point along the sequence the plot cursor is on. Display only, like
    // the rotor angle.
    this.openingCursor = 0;

    // `axis` is which rotation to scan. 'auto' measures it from whatever
    // symmetry the two parts have, which is right for a rotor on an axle and
    // meaningless for a complex that has none -- so it can be chosen.
    this.motion = { step: 5, backend: 'geometric', rise: 0, riseStep: 1, axis: 'auto' };
    // Where the rotor has been dragged to, and the matrices it started from.
    // The angle is display only: a scan is always built from zero, so dragging
    // the scrubber cannot change what the next scan measures.
    this.rotorAngle = 0;
    // The two-state morph: null until a pair is chosen. Holds the snapshot the
    // slider works from, so it is also what says a morph is in progress.
    this.morph = null;
    // The animation handle, and the promise that the curated table of known
    // state pairs has been fetched. Both are lazy: a visitor who never opens
    // the Motion tab pays for neither.
    this.morphTimer = null;
    this.knownStatesReady = null;
    this.rotorBase = null;

    // The design agent. Everything here is a view of a campaign: what the
    // agent is, which campaign is open, and a cursor into its event log.
    //
    // There are two agents that can be behind it, and this code does not know
    // which. On a laptop `python3 -m proteincad` has a key in a file, a job
    // queue and a GPU, so the loop runs there and keeps going with this tab
    // shut. On the hosted site there is no server that could hold a key -- and
    // asking visitors to trust one with theirs would be the wrong thing to
    // build -- so the loop runs here, in the page, against a key the person
    // typed, and `agentApi` points at `web/src/agent/route.js` instead of at
    // the network. `#chooseAgent` picks, once, at startup.
    this.agent = {
      // GET agent: whether it is configured, what model, which tools.
      status: null,
      // The campaign being watched, as whichever agent reports it.
      campaign: null,
      log: [],
      // Highest event sequence number seen. The log is append-only, so this is
      // the whole of the synchronisation protocol.
      cursor: 0,
      // Set when neither agent can run here, with the reason.
      unsupported: '',
      busy: false,
      error: '',
      // 'server' or 'browser'. Shown in the panel, because where the loop
      // runs decides whether closing this tab stops it.
      where: '',
    };
    this.agentTimer = null;
    // The open campaign's view of the viewport, kept current. `structures`
    // carries the atoms because loading, closing or moving something changes
    // what the coordinates are; `selection` is a description-only change.
    this.sceneTimer = null;
    this.sceneSent = '';
    this.on('structures', () => this.#pushScene(true));
    this.on('selection', () => this.#pushScene(false));
    // The agent's transport: `api` for the server agent, a local router for
    // the one in this page. Same `get`/`post` surface either way.
    this.agentApi = api;
    this.browserAgent = null;
    // Whether this server is signed in to a hosted deployment, so it can send
    // designs to the GPU that already exists rather than starting another.
    // Null until asked, and on a copy that was never deployed it stays null.
    this.cloud = null;

    this.settings = {
      representation: 'cartoon',
      colorScheme: 'chain',
      showWater: false,
      showHydrogens: false,
      background: 0x0e1116,
      depthCue: true,
      hoverPick: true,
      spin: false,
    };

    this.gizmo.onMove = () => { this.markers.refresh(); this.emit('gizmo-move'); };
    this.gizmo.onDrop = () => this.emit('transform');
    this.markers.onChange = () => this.emit('measure');

    // The overlay a staged point mutation draws, and the colouring of a predicted
    // shift. Nothing is drawn until the Mutate section asks.
    this.mutationPreview = new MutationPreview(this);

    this.#bindPointer();
  }

  // ---------------------------------------------------------------- events

  on(event, handler) {
    if (!this.listeners.has(event)) this.listeners.set(event, []);
    this.listeners.get(event).push(handler);
    return this;
  }

  /**
   * Tell everyone, and let one broken listener break only itself.
   *
   * `structures` has sixteen listeners on it -- every panel, the tree, the
   * inspector, the landscape strip. They were called in a bare loop, so the
   * first one to throw stopped all the ones registered after it, and those
   * panels simply stopped redrawing: options missing, sections stuck hidden,
   * no error anywhere near the thing that looked broken. Registration order
   * then decided who survived a bug in somebody else's draw, which is not a
   * property a UI should have.
   *
   * The failure still goes to the console, where it belongs. It just no
   * longer takes the rest of the interface with it.
   */
  emit(event, payload) {
    for (const handler of this.listeners.get(event) || []) {
      try {
        handler(payload, this);
      } catch (error) {
        console.error(`a '${event}' listener failed`, error);
      }
    }
  }

  #busy(on, text = 'Working…') {
    this.busyCount = Math.max(0, this.busyCount + (on ? 1 : -1));
    this.elements.loading.hidden = this.busyCount === 0;
    if (on) this.#status(text);
  }

  /** Change the busy message without touching the counter. */
  #status(text) {
    this.elements.loadingText.textContent = text;
  }

  /**
   * Yield to the browser so the spinner actually paints before a long build.
   *
   * The timeout is not belt and braces: a hidden or backgrounded tab has its
   * animation frames throttled or stopped altogether, and without a fallback a
   * load started before switching tabs would never finish.
   */
  #yield() {
    return new Promise((resolve) => {
      let settled = false;
      const finish = () => { if (!settled) { settled = true; resolve(); } };
      if (typeof requestAnimationFrame === 'function' && !document.hidden) {
        requestAnimationFrame(() => setTimeout(finish, 0));
      }
      setTimeout(finish, 200);
    });
  }

  // --------------------------------------------------------------- loading

  async loadText(text, filename) {
    if (this.views.length >= MAX_STRUCTURES) throw new Error('Too many structures loaded');
    this.#busy(true, `Parsing ${filename}…`);
    try {
      await this.#yield();
      const structure = parseStructure(text, filename);
      this.#status(`Building ${structure.atomCount.toLocaleString()} atoms…`);
      await this.#yield();

      const view = new StructureView(structure, this.nextSlot, this.views.length);
      this.slots.set(this.nextSlot, view);
      this.nextSlot++;
      view.showWater = this.settings.showWater;
      view.showHydrogens = this.settings.showHydrogens;
      view.colorScheme = this.settings.colorScheme;
      view.representation = this.settings.representation;
      view.refreshColors();
      view.build();

      this.viewer.world.add(view.group);
      this.views.push(view);
      this.viewer.updateBounds();
      if (this.views.length === 1) this.viewer.frame(null, false);
      else this.viewer.requestRender();

      // Whatever you just loaded is what you want to work on.
      this.setActiveView(view);
      this.emit('structures');
      return view;
    } finally {
      this.#busy(false);
    }
  }

  async loadFiles(files) {
    for (const file of files) {
      try {
        const text = await readFile(file);
        await this.loadText(text, file.name);
      } catch (error) {
        this.emit('error', `${file.name}: ${error.message}`);
      }
    }
  }

  /** Fetch from the local server (which caches), falling back to the RCSB. */
  async fetchStructure(id) {
    const code = String(id).trim().toUpperCase();
    if (!/^[A-Z0-9]{4}[A-Z0-9]*$/.test(code)) throw new Error(`"${id}" is not a PDB id`);
    // Where this deployment's API is, before asking whether it has one. A
    // `?load=` in the URL runs this before config.json has been read, and
    // `hosted()` then answers "no" for a deployment that is -- which sends the
    // first fetch of every page load to an API that does not serve structures.
    await api.ready;
    this.#busy(true, `Fetching ${code}…`);
    try {
      let text = null;
      let name = `${code}.cif`;
      // A hosted deployment has no structure route: the RCSB sends
      // Access-Control-Allow-Origin, so the browser fetches it directly rather
      // than paying a Lambda to pass a thirty megabyte file through itself.
      if (!api.hosted()) {
        try {
          const response = await api.get(`structure/${code}`);
          if (response.ok) {
            text = await response.text();
            name = response.headers.get('X-Structure-Filename') || name;
          }
        } catch { /* server not running: fall through to the RCSB */ }
      }
      if (text === null) {
        const response = await fetch(`https://files.rcsb.org/download/${code}.cif`);
        if (!response.ok) throw new Error(`RCSB returned ${response.status}`);
        text = await response.text();
      }
      return await this.loadText(text, name);
    } finally {
      this.#busy(false);
    }
  }

  /**
   * Fetch whatever the id names: a structure from the PDB, a map from EMDB.
   *
   * One entry point, because from the box at the top of the window they are the
   * same action -- "show me this thing" -- and which databank it lives in is a
   * property of the id rather than a mode the user should have to pick.
   */
  async fetchById(id) {
    const emdb = emdbId(id);
    return emdb ? this.fetchMap(emdb) : this.fetchStructure(id);
  }

  /**
   * Fetch an EMDB map: this server first, then the EBI.
   *
   * Exactly the order `fetchStructure` uses, and for the same reasons. The
   * server caches, so the second visit costs nothing and works offline; the EBI
   * sends `Access-Control-Allow-Origin: *`, so a static copy of `web/` with no
   * server behind it can still read a map.
   *
   * The map is read as it arrives rather than buffered and then read. EMD-25576
   * is 244 MB decompressed from a 5 MB download, and the reader reduces it on
   * the way past, so the only array that ever exists is the one that renders.
   */
  async fetchMap(id) {
    const code = emdbId(id);
    if (!code) throw new Error(`"${id}" is not an EMDB id`);
    // See fetchStructure: `hosted()` is only meaningful once config.json is in.
    await api.ready;
    this.#busy(true, `Fetching ${code}…`);
    try {
      // Metadata in parallel: it carries the level the depositors looked at the
      // map at, and a map contoured at the wrong level is a solid block or
      // nothing at all. It is never allowed to hold up the map itself.
      const meta = this.#fetchMapMeta(code);

      let response = null;
      if (!api.hosted()) {
        try {
          const local = await api.get(`map/${code}`);
          if (local.ok) response = local;
        } catch { /* no server: go to the EBI */ }
      }
      if (!response) {
        response = await fetch(mapUrl(code));
        if (!response.ok) {
          throw new Error(response.status === 404
            ? `EMDB has no entry ${code}`
            : `EBI returned ${response.status} for ${code}`);
        }
      }

      const grid = await readCCP4Stream(response, {
        filename: `${code}.map.gz`,
        onProgress: (bytes) => {
          this.#status(`Reading ${code}… ${(bytes / 1048576).toFixed(0)} MB`);
        },
      });
      const map = new DensityMap(grid, code);
      const detail = await meta;
      map.title = detail.title || '';
      map.recommended = detail.contour;
      map.fitted = detail.fitted || [];
      map.resolution = detail.resolution || null;
      return this.addMap(map);
    } finally {
      this.#busy(false);
    }
  }

  async #fetchMapMeta(code) {
    const blank = { title: '', contour: null, fitted: [], resolution: null };
    if (!api.hosted()) {
      try {
        const local = await api.get(`map/${code}/meta`);
        if (local.ok) return { ...blank, ...(await local.json()) };
      } catch { /* fall through */ }
    }
    try {
      const response = await fetch(entryUrl(code), { cache: 'no-store' });
      if (response.ok) return { ...blank, ...readEbiEntry(await response.json()) };
    } catch { /* offline, or EBI is having a day */ }
    return blank;
  }

  /** Put a parsed map into the scene. */
  addMap(map) {
    const existing = this.maps.find((view) => view.map.name === map.name);
    if (existing) this.removeMap(existing);

    const view = new MapView(map, this.maps.length);
    if (!view.mesh) {
      // Nothing enclosed at the level we chose: drop to a few sigma, which
      // always encloses something, rather than adding an invisible object.
      view.setLevel(map.levelForSigma(3));
    }
    this.maps.push(view);
    this.viewer.world.add(view.group);
    this.viewer.updateBounds();
    this.viewer.requestRender();
    this.emit('structures');
    if (this.views.length === 0 && this.maps.length === 1) this.frameAll();
    return view;
  }

  removeMap(view) {
    const index = this.maps.indexOf(view);
    if (index < 0) return;
    this.maps.splice(index, 1);
    this.viewer.world.remove(view.group);
    view.dispose();
    if (this.activeMap === view) this.activeMap = null;
    this.viewer.updateBounds();
    this.viewer.requestRender();
    this.emit('structures');
  }

  /** Re-contour one map. The field and the transform stay as they are. */
  setMapLevel(view, level) {
    view.setLevel(level);
    this.viewer.requestRender();
    this.emit('structures');
  }

  /** Move a map with the gizmo, the same way a structure is moved. */
  moveMap(view, mode = 'translate') {
    this.activeMap = view;
    this.gizmo.attach(view.group, mode);
    this.emit('gizmo');
  }

  remove(view) {
    const index = this.views.indexOf(view);
    if (index < 0) return;
    if (this.gizmo.object && isDescendant(this.gizmo.object, view.group)) this.gizmo.detach();
    // Before anything is disposed. `clearMorph` writes the snapshot back into
    // the structure it was dragging, so a morph left pointing at a view that
    // has gone is a morph that can never be put back -- and if the view going
    // is the one being dragged, there is nothing to put back and the pairing
    // must simply be forgotten. Either way it cannot wait until after
    // `view.dispose()`, which is where this check first sat.
    if (this.morph && (this.morph.from === view || this.morph.to === view)) {
      if (this.morph.from === view) {
        this.playMorph(false);
        this.morph = null;
        this.emit('motion');
      } else {
        this.clearMorph();
      }
    }
    this.markers.removeForView(view);
    this.selection.delete(view);
    this.slots.delete(view.slot);
    this.views.splice(index, 1);
    view.dispose();
    if (this.activeView === view) {
      this.activeView = this.views[Math.min(index, this.views.length - 1)] || null;
    }
    // A landscape belongs to the chain it was computed for. Keeping the curve
    // after that structure has gone would leave the panel reporting dG_open for
    // residues nothing on screen has.
    if (this.openingScan) { this.#resetOpening(); this.emit('motion'); }
    this.#followLandscapeKind();
    this.viewer.updateBounds();
    this.viewer.requestRender();
    this.emit('structures');
    this.emit('selection');
    this.emit('transform');
  }

  removeAll() {
    for (const view of [...this.views]) this.remove(view);
    for (const view of [...this.maps]) this.removeMap(view);
  }

  // -------------------------------------------------------------- settings

  updateSettings(patch) {
    const before = { ...this.settings };
    Object.assign(this.settings, patch);

    if (patch.representation !== undefined) {
      this.setRepresentation(patch.representation);
    }
    if (patch.colorScheme !== undefined) {
      for (const view of this.views) view.setColorScheme(patch.colorScheme);
    }
    if (patch.showWater !== undefined && patch.showWater !== before.showWater) {
      for (const view of this.views) view.setShowWater(patch.showWater);
    }
    if (patch.showHydrogens !== undefined && patch.showHydrogens !== before.showHydrogens) {
      for (const view of this.views) view.setShowHydrogens(patch.showHydrogens);
    }
    if (patch.background !== undefined) {
      this.viewer.setBackground(patch.background);
      // The hover highlight is a wash over whatever is behind it, so it has to
      // be told what that is now.
      this.markers.setContrast(patch.background);
    }
    if (patch.depthCue !== undefined) this.viewer.setDepthCue(patch.depthCue);
    if (patch.spin !== undefined) this.viewer.setAutoRotate(patch.spin);
    if (patch.slab !== undefined) this.viewer.setSlab(patch.slab);

    this.viewer.requestRender();
    this.emit('settings');
  }

  /**
   * Switch representation, for one structure or all of them. Rebuilding a
   * surface over a few hundred thousand atoms takes about a second, so the
   * spinner goes up and the browser gets a frame to paint it first.
   */
  async setRepresentation(id, target = null) {
    const views = target ? [target] : this.views;
    if (!views.length) return;
    const heavy = views.some((view) => view.structure.atomCount > 50000);
    if (heavy) {
      this.#busy(true, `Building ${id}…`);
      await this.#yield();
    }
    try {
      for (const view of views) view.setRepresentation(id);
      if (!target) this.settings.representation = id;
    } finally {
      if (heavy) this.#busy(false);
    }
    this.viewer.requestRender();
    this.emit('structures');
  }

  setMode(mode) {
    this.mode = mode;
    if (mode !== 'measure') this.markers.cancelPending();
    this.emit('settings');
  }

  // ------------------------------------------------------------- selection

  selectionMask(view) {
    return this.selection.get(view) || null;
  }

  get selectionCount() {
    let atoms = 0;
    for (const mask of this.selection.values()) atoms += countMask(mask);
    return atoms;
  }

  /**
   * @param {StructureView} view
   * @param {Uint8Array} mask
   * @param {'replace'|'add'|'toggle'|'subtract'} how
   */
  selectAtoms(view, mask, how = 'replace') {
    if (how === 'replace') {
      for (const other of this.views) if (other !== view) this.#applyMask(other, null);
      this.#applyMask(view, mask);
    } else {
      const current = this.selection.get(view);
      if (!current) {
        this.#applyMask(view, how === 'subtract' ? null : mask);
      } else {
        const next = current.slice();
        let overlap = true;
        if (how === 'toggle') {
          for (let i = 0; i < mask.length; i++) if (mask[i] && !current[i]) { overlap = false; break; }
        }
        for (let i = 0; i < mask.length; i++) {
          if (!mask[i]) continue;
          if (how === 'add') next[i] = 1;
          else if (how === 'subtract') next[i] = 0;
          else next[i] = overlap ? 0 : 1;
        }
        this.#applyMask(view, next);
      }
    }
    this.emit('selection');
  }

  #applyMask(view, mask) {
    if (!mask || countMask(mask) === 0) {
      this.selection.delete(view);
      view.setSelection(null);
    } else {
      this.selection.set(view, mask);
      view.setSelection(mask);
    }
    this.viewer.requestRender();
  }

  clearSelection() {
    for (const view of this.views) this.#applyMask(view, null);
    this.emit('selection');
  }

  invertSelection() {
    for (const view of this.views) {
      const current = this.selection.get(view);
      const next = new Uint8Array(view.structure.atomCount);
      for (let i = 0; i < next.length; i++) next[i] = current && current[i] ? 0 : 1;
      this.#applyMask(view, next);
    }
    this.emit('selection');
  }

  /** Run a selection expression against every loaded structure. */
  selectExpression(expression) {
    const compiled = compileSelection(expression);
    let total = 0;
    for (const view of this.views) {
      const mask = compiled(view.structure);
      total += countMask(mask);
      this.#applyMask(view, mask);
    }
    this.emit('selection');
    return total;
  }

  selectChain(view, chainIndex, how = 'replace') {
    this.selectAtoms(view, maskForChain(view.structure, chainIndex), how);
  }

  /** Select every copy of one molecule -- all 33 hook proteins, say. */
  selectEntity(view, entityIndex, how = 'replace') {
    const structure = view.structure;
    const mask = new Uint8Array(structure.atomCount);
    for (const res of structure.residues) {
      if (res.entityIndex !== entityIndex) continue;
      for (let i = res.start; i <= res.end; i++) mask[i] = 1;
    }
    this.selectAtoms(view, mask, how);
  }

  describeSelection() {
    const parts = [];
    for (const [view, mask] of this.selection) {
      parts.push({ view, ...describeSelection(view.structure, mask) });
    }
    return parts;
  }

  // ------------------------------------------------------------------ view

  frameAll() {
    this.viewer.updateBounds();
    this.viewer.frame(null, true);
  }

  frameSelection() {
    const box = new THREE.Box3();
    let found = false;
    for (const [view, mask] of this.selection) {
      box.union(view.boxOfMask(mask));
      found = true;
    }
    if (!found) return this.frameAll();
    box.expandByScalar(2.5);
    return this.viewer.frame(box, true);
  }

  /** Hide every chain that the selection does not touch. */
  isolateSelection() {
    if (!this.selection.size) return;
    for (const view of this.views) {
      const mask = this.selection.get(view);
      view.setVisible(!!mask);
      for (const chain of view.structure.chains) {
        let hit = false;
        if (mask) {
          for (let i = chain.atomStart; i <= chain.atomEnd; i++) if (mask[i]) { hit = true; break; }
        }
        view.setChainVisible(chain.index, hit);
      }
    }
    this.viewer.requestRender();
    this.emit('structures');
  }

  hideSelection() {
    for (const [view, mask] of this.selection) {
      for (const chain of view.structure.chains) {
        let hit = false;
        for (let i = chain.atomStart; i <= chain.atomEnd; i++) if (mask[i]) { hit = true; break; }
        if (hit) view.setChainVisible(chain.index, false);
      }
    }
    this.viewer.requestRender();
    this.emit('structures');
  }

  showAll() {
    for (const view of this.views) {
      view.setVisible(true);
      for (const chain of view.structure.chains) view.setChainVisible(chain.index, true);
    }
    this.viewer.requestRender();
    this.emit('structures');
  }

  // ------------------------------------------------------------ transforms

  /** Make a structure the one the tools act on. */
  setActiveView(view) {
    const next = view && this.views.includes(view) ? view : null;
    if (this.activeView === next) return;
    this.activeView = next;
    // Re-point the handle rather than leaving it on the previous structure.
    if (this.gizmo.object) this.attachGizmo(this.gizmo.mode);
    this.#followLandscapeKind();
    this.emit('structures');
    this.emit('transform');
  }

  setTransformTarget(target) {
    this.transformTarget = ['chain', 'volume'].includes(target) ? target : 'structure';
    if (this.gizmo.object) this.attachGizmo(this.gizmo.mode);
    this.emit('transform');
  }

  /** The single chain selected within one structure, or null. */
  selectedChainOf(view) {
    const mask = this.selection.get(view);
    if (!mask) return null;
    const summary = describeSelection(view.structure, mask);
    if (summary.chains.length !== 1) return null;
    return view.structure.chains.find((c) => c.id === summary.chains[0]) || null;
  }

  /** What the handle should be attached to right now, or null. */
  gizmoTarget() {
    if (this.transformTarget === 'volume') return this.volume ? this.volume.group : null;
    const view = this.activeView;
    if (!view) return null;
    if (this.transformTarget === 'chain') {
      const chain = this.selectedChainOf(view);
      return chain ? view.unitForChain(chain.index) : null;
    }
    return view.group;
  }

  /** Attach the move/rotate handle to the current target. */
  attachGizmo(mode = 'translate') {
    const object = this.gizmoTarget();
    if (!object) {
      this.gizmo.detach();
      this.emit('transform');
      return null;
    }
    this.gizmo.attach(object, mode);
    this.emit('transform');
    return this.gizmo;
  }

  /** Move a specific structure, whatever was active before. */
  moveStructure(view, mode = 'translate') {
    this.setActiveView(view);
    this.transformTarget = 'structure';
    this.attachGizmo(mode);
  }

  /** Move one chain (and everything under its id), selecting it so it is clear. */
  moveChain(view, chainIndex, mode = 'translate') {
    this.setActiveView(view);
    this.selectChain(view, chainIndex, 'replace');
    this.transformTarget = 'chain';
    this.attachGizmo(mode);
  }

  detachGizmo() {
    this.gizmo.detach();
    this.emit('transform');
  }

  /**
   * Another instance of the same structure. The parsed model is shared -- only
   * geometry is rebuilt -- so copies are cheap even for large assemblies.
   */
  duplicate(view, options = {}) {
    if (this.nextSlot > 255) throw new Error('too many structures for picking (255 max)');
    const copy = new StructureView(view.structure, this.nextSlot, this.views.length);
    this.slots.set(this.nextSlot, copy);
    this.nextSlot++;

    copy.label = nextCopyLabel(this.views, view);
    copy.representation = view.representation;
    copy.colorScheme = view.colorScheme;
    copy.uniformColor = view.uniformColor;
    copy.showWater = view.showWater;
    copy.showHydrogens = view.showHydrogens;
    copy.refreshColors();
    copy.build();

    view.group.updateMatrixWorld(true);
    copy.group.position.copy(view.group.position);
    copy.group.quaternion.copy(view.group.quaternion);
    if (options.offset !== false) {
      const step = Math.max(view.structure.radius * 1.4, 20);
      copy.group.position.x += step;
    }
    copy.group.updateMatrixWorld(true);

    this.viewer.world.add(copy.group);
    this.views.push(copy);
    this.viewer.updateBounds();
    this.viewer.requestRender();
    this.emit('structures');
    return copy;
  }

  /**
   * Ring of copies about an axis: place one subunit where it belongs relative to
   * the assembly, then repeat it around. Symmetric cryo-EM structures are
   * usually deposited with their symmetry axis on z, so that is the default.
   */
  arrayAbout(view, options = {}) {
    const count = Math.max(2, Math.min(120, Math.round(options.count || 2)));
    const axisName = options.axis || 'z';
    const axis = new THREE.Vector3(
      axisName === 'x' ? 1 : 0, axisName === 'y' ? 1 : 0, axisName === 'z' ? 1 : 0
    );
    const centre = options.centre
      ? new THREE.Vector3().fromArray(options.centre)
      : new THREE.Vector3().fromArray((options.about || view).structure.center);

    const made = [];
    const rotation = new THREE.Quaternion();
    const offset = new THREE.Vector3();
    for (let i = 1; i < count; i++) {
      const copy = this.duplicate(view, { offset: false });
      rotation.setFromAxisAngle(axis, (i * 2 * Math.PI) / count);
      offset.copy(copy.group.position).sub(centre).applyQuaternion(rotation).add(centre);
      copy.group.position.copy(offset);
      copy.group.quaternion.premultiply(rotation);
      copy.group.updateMatrixWorld(true);
      copy.label = `${view.label} ${i + 1}/${count}`;
      made.push(copy);
    }
    this.viewer.updateBounds();
    this.viewer.requestRender();
    this.emit('structures');
    return made;
  }

  resetTransforms() {
    for (const view of this.views) view.resetTransforms();
    this.markers.refresh();
    this.viewer.updateBounds();
    this.viewer.requestRender();
    this.emit('transform');
  }

  // ---------------------------------------------------------------- design

  hotspotsOf(view) {
    return this.hotspots.get(view) || null;
  }

  get hotspotCount() {
    let total = 0;
    for (const set of this.hotspots.values()) total += set.size;
    return total;
  }

  /** Add or remove one target residue from the design site. */
  toggleHotspot(view, residueIndex) {
    let set = this.hotspots.get(view);
    if (!set) { set = new Set(); this.hotspots.set(view, set); }
    if (set.has(residueIndex)) set.delete(residueIndex);
    else set.add(residueIndex);
    if (!set.size) this.hotspots.delete(view);
    this.#refreshHotspotMarkers();
    this.emit('design');
  }

  clearHotspots() {
    this.hotspots.clear();
    this.#refreshHotspotMarkers();
    this.emit('design');
  }

  /** Turn the current selection into hotspots, one entry per residue. */
  hotspotsFromSelection() {
    for (const [view, mask] of this.selection) {
      const set = this.hotspots.get(view) || new Set();
      for (const res of view.structure.residues) {
        for (let i = res.start; i <= res.end; i++) {
          if (mask[i]) { set.add(res.index); break; }
        }
      }
      if (set.size) this.hotspots.set(view, set);
    }
    this.#refreshHotspotMarkers();
    this.emit('design');
  }

  #refreshHotspotMarkers() {
    const points = [];
    for (const [view, set] of this.hotspots) {
      for (const index of set) {
        const res = view.structure.residues[index];
        const atom = res.ca >= 0 ? res.ca : res.start;
        points.push(view.atomWorldPosition(atom));
      }
    }
    this.markers.setHotspots(points);
  }

  /** The structure the design is being built against: wherever hotspots are. */
  designTarget() {
    for (const [view, set] of this.hotspots) if (set.size) return view;
    return this.activeView;
  }

  /** Centre of the picked patch, in world space. */
  hotspotCentre(view) {
    const set = this.hotspots.get(view);
    const centre = new THREE.Vector3();
    if (!set || !set.size) return centre;
    const point = new THREE.Vector3();
    for (const index of set) {
      const res = view.structure.residues[index];
      centre.add(view.atomWorldPosition(res.ca >= 0 ? res.ca : res.start, point));
    }
    return centre.divideScalar(set.size);
  }

  addVolume(shape = 'cylinder') {
    if (this.volume) this.volume.setShape(shape);
    else this.volume = new DesignVolume(this.viewer, shape);

    const view = this.designTarget();
    if (view) {
      const centre = this.hotspots.get(view) && this.hotspots.get(view).size
        ? this.hotspotCentre(view)
        : view.box().getCenter(new THREE.Vector3());
      const outward = centre.clone().sub(view.box().getCenter(new THREE.Vector3()));
      this.volume.placeAt(centre, outward);
    }
    this.setTransformTarget('volume');
    this.attachGizmo('translate');
    this.emit('design');
    return this.volume;
  }

  removeVolume() {
    if (!this.volume) return;
    if (this.transformTarget === 'volume') this.detachGizmo();
    this.volume.dispose();
    this.volume = null;
    this.transformTarget = 'structure';
    this.emit('design');
    this.emit('transform');
  }

  updateDesign(patch) {
    Object.assign(this.design, patch);
    this.emit('design');
  }

  /**
   * The settings bag belonging to the engine currently selected.
   *
   * One per engine, looked up by name. The catalogues have keys with the same
   * spelling and different meanings -- every engine has something it calls a
   * temperature -- so a shared bag would let a number chosen for one be sent
   * to another, which is a wrong setting rather than a missing one.
   */
  optionBag(engine = null) {
    const bags = {
      esm3: this.design.esm3,
      proteina: this.design.proteina,
      rfdiffusion_aa: this.design.rfaa,
      rfdiffusion3: this.design.rfd3,
      prodit: this.design.prodit,
    };
    return bags[engine || this.design.engine] || this.design.rf;
  }

  /**
   * The ligands and ions in the structure a design would be built from.
   *
   * Here rather than in the panel because the panel is not the only caller
   * that needs it: the ligand picker draws from this, and so does the check
   * that the engine can run at all on what is loaded.
   */
  designLigands() {
    const view = this.designTarget();
    if (!view) return [];
    try {
      return ligandsIn(view.structure);
    } catch {
      return [];
    }
  }

  /**
   * What is selected, as selection lines an RFdiffusion3 setting reads.
   *
   * A whole residue is `A56` and part of one is `A56: CG,OH`, so cmd-clicking
   * two atoms of a tyrosine says exactly those two. Typing them would mean
   * knowing that a tyrosine's oxygen is OH and a ligand's is O31, which is what
   * the picture is for. Water never: nothing here can be conditioned on it.
   */
  selectionLines() {
    const view = this.designTarget();
    const mask = view && this.selection.get(view);
    if (!mask) return [];
    const structure = view.structure;
    const lines = [];
    for (const res of structure.residues) {
      if (res.kind === Kind.WATER) continue;
      const names = [];
      let heavy = 0;
      for (let i = res.start; i <= res.end; i++) {
        if (structure.element[i] === ELEMENT_H) continue;
        heavy++;
        if (mask[i]) names.push(structure.atomName[i]);
      }
      if (!names.length) continue;
      const label = `${structure.chains[res.chainIndex].id}${res.seq}`;
      lines.push(names.length === heavy ? label : `${label}: ${names.join(',')}`);
    }
    return lines;
  }

  /** Add the selection to one of the settings that take one. Returns how many. */
  addSelectionTo(key) {
    const lines = this.selectionLines();
    if (!lines.length) throw new Error('select some atoms or residues first');
    if (lines.length > 200) {
      throw new Error(`${lines.length} residues is not a site; select the atoms you mean`);
    }
    const held = this.optionBag()[key];
    const before = (Array.isArray(held) ? held : String(held || '').split('\n'))
      .map((line) => line.trim()).filter(Boolean);
    // A residue named twice means the newer one, not both: adding two atoms of
    // a residue that is already there whole is a correction.
    const mine = new Set(lines.map((line) => line.split(':')[0].trim()));
    const kept = before.filter((line) => !mine.has(line.split(':')[0].trim()));
    this.updateOptions({ [key]: [...kept, ...lines] });
    return lines.length;
  }

  /**
   * What the server would hand the model, without running it.
   *
   * For RFdiffusion3 the job is worked out on the other side from the file that
   * is sent, so the spec built here is not yet the thing to read -- the
   * document is.
   */
  async checkDesign() {
    const response = await api.post('design/validate', this.buildSpec());
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const answer = await response.json();
    if (!answer.accepted) throw new Error(answer.error || 'the server refused that job');
    return answer.spec.preview || null;
  }

  /**
   * Set or clear model settings, in the current engine's bag. A value of
   * undefined removes the key, which is not the same as setting it to zero:
   * absent means "whatever the model's own default is", and that is the only way
   * a panel built from a table can stay honest about a config it does not own.
   */
  updateOptions(patch) {
    const bag = this.optionBag();
    for (const [key, value] of Object.entries(patch)) {
      if (value === undefined) delete bag[key];
      else bag[key] = value;
    }
    this.emit('design');
  }

  /**
   * Switch engine, and with it the protocol table, the settings bag and the
   * panel below.
   *
   * The protocol is restored rather than reset: somebody comparing the two
   * engines on the same site switches back and forth, and losing the protocol
   * each time would make that a retyping exercise.
   */
  setDesignEngine(id) {
    if (id === this.design.engine) return;
    this.design.lastMode[this.design.engine] = this.design.mode;
    this.design.engine = id;
    this.designModes = this.enginesById(id).modes || [];
    const wanted = this.design.lastMode[id]
      || (this.designModes[0] && this.designModes[0].id)
      || 'binder';
    // Through setDesignMode so the new protocol's recommended settings arrive
    // with it, exactly as they do when the protocol is changed by hand.
    this.design.mode = '';
    this.setDesignMode(wanted, this.designModes);
    this.emit('catalogue', this.engineCatalogue());
  }

  /** One engine's entry in the catalogue, or an empty stand-in. */
  enginesById(id) {
    const engines = (this.designCatalogue && this.designCatalogue.engines) || [];
    return engines.find((e) => e.id === id) || {};
  }

  /**
   * The catalogue for the engine in use. A server too old to report engines
   * serves RFdiffusion's tables at the top level, which is what this falls back
   * to -- the viewer is a folder of files and somebody may be serving a cached
   * copy of it against a newer or older API than it expects.
   */
  engineCatalogue() {
    const catalogue = this.designCatalogue || {};
    const engine = this.enginesById(this.design.engine);
    return engine.options ? engine : catalogue;
  }

  /**
   * Switch protocol, taking that protocol's recommended settings with it.
   *
   * The defaults come from the server's mode table. Switching to symmetric
   * oligomer should hand you the contact potentials that protocol needs, not
   * quietly undo the step count you chose -- so a setting still holding the old
   * protocol's default is treated as untouched and dropped, and anything you
   * changed is kept. Without the equality test the monomer's radius-of-gyration
   * potential survives into a symmetric run, where it is the wrong force
   * entirely and nothing says so.
   */
  setDesignMode(name, modes = null) {
    const table = modes || this.designModes || [];
    const mode = table.find((m) => m.id === name);
    const old = table.find((m) => m.id === this.design.mode);
    const bag = this.optionBag();
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    for (const [key, value] of Object.entries((old && old.defaults) || {})) {
      if (same(bag[key], value)) delete bag[key];
    }
    for (const [key, value] of Object.entries((mode && mode.defaults) || {})) {
      if (!(key in bag)) bag[key] = value;
    }
    // The generated contig is protocol-specific, so one typed for the old
    // protocol is almost certainly wrong for the new one.
    this.design.mode = name;
    this.design.lastMode[this.design.engine] = name;
    this.design.contigs = '';
    this.emit('design');
  }

  /** Build the job spec from the current scene, without sending it. */
  buildSpec() {
    const view = this.designTarget();
    if (this.design.engine === 'prodit') {
      // Before the structure check, and before RFdiffusion3's: not one of its
      // protocols reads the scene, so requiring a structure would be asking for
      // a file nothing opens.
      return buildProditSpec({
        label: view ? view.label : 'de novo',
        mode: this.design.mode,
        options: this.design.prodit,
        lengthMin: this.design.lengthMin,
        lengthMax: this.design.lengthMax,
        numDesigns: this.design.numDesigns,
        seed: this.design.seed,
        model: this.design.model,
      });
    }
    if (this.design.engine === 'rfdiffusion3') {
      // Before the check below, because three of its protocols need nothing
      // loaded at all, and the builder is what knows which.
      const picked = view ? this.hotspots.get(view) : null;
      return buildRfd3Spec({
        structure: view ? view.structure : null,
        label: view ? view.label : 'de novo',
        chainMatrices: view ? view.chainMatrices() : null,
        hotspots: picked ? [...picked] : [],
        mode: this.design.mode,
        ligand: this.design.ligand,
        contigs: this.design.contigs,
        options: this.design.rfd3,
        cropRadius: this.design.cropRadius,
        lengthMin: this.design.lengthMin,
        lengthMax: this.design.lengthMax,
        numDesigns: this.design.numDesigns,
        seed: this.design.seed,
        model: this.design.model,
        volume: this.volume
          ? { ...this.volume.toJSON(), points: this.volume.pointCloud(5) }
          : null,
      });
    }
    if (!view) throw new Error('load a structure and pick some target residues first');
    const set = this.hotspots.get(view);

    if (this.design.engine === 'esm3') {
      const needs = ESM3_MODE_NEEDS[this.design.mode] || ESM3_MODE_NEEDS.generate;
      if (needs.target !== 'none' && needs.target !== 'optional' && (!set || !set.size)) {
        throw new Error('pick some residues to say which structure, and which part of it');
      }
      return buildEsm3Spec({
        structure: view.structure,
        label: view.label,
        chainMatrices: view.chainMatrices(),
        hotspots: set ? [...set] : [],
        mode: this.design.mode,
        options: this.design.esm3,
        cropRadius: this.design.cropRadius,
        lengthMin: this.design.lengthMin,
        lengthMax: this.design.lengthMax,
        numDesigns: this.design.numDesigns,
        seed: this.design.seed,
        model: this.design.model,
        includeLigands: this.design.includeLigands,
        volume: this.volume
          ? { ...this.volume.toJSON(), points: this.volume.pointCloud(5) }
          : null,
      });
    }

    if (this.design.engine === 'proteina') {
      const needs = PROTEINA_MODE_NEEDS[this.design.mode] || PROTEINA_MODE_NEEDS.binder;
      if (!set || !set.size) {
        throw new Error(needs.subject
          ? 'pick the residues to keep (Pick site, then click)'
          : 'pick the target residues to aim at (Pick site, then click)');
      }
      return buildProteinaSpec({
        structure: view.structure,
        label: view.label,
        chainMatrices: view.chainMatrices(),
        hotspots: [...set],
        mode: this.design.mode,
        options: this.design.proteina,
        cropRadius: this.design.cropRadius,
        lengthMin: this.design.lengthMin,
        lengthMax: this.design.lengthMax,
        numDesigns: this.design.numDesigns,
        seed: this.design.seed,
        model: this.design.model,
        includeLigands: this.design.includeLigands,
        volume: this.volume
          ? { ...this.volume.toJSON(), points: this.volume.pointCloud(5) }
          : null,
      });
    }

    if (this.design.engine === 'rfdiffusion_aa') {
      // No pick is demanded here: the `ligand` protocol needs a file and not a
      // site, and the builder is what knows the difference. What it does need
      // is which molecule, and it refuses rather than guesses when the file
      // holds more than one candidate -- which is the message to let through.
      return buildRfaaSpec({
        structure: view.structure,
        label: view.label,
        chainMatrices: view.chainMatrices(),
        hotspots: set ? [...set] : [],
        mode: this.design.mode,
        ligand: this.design.ligand,
        contigs: this.design.contigs,
        options: this.design.rfaa,
        cropRadius: this.design.cropRadius,
        lengthMin: this.design.lengthMin,
        lengthMax: this.design.lengthMax,
        numDesigns: this.design.numDesigns,
        seed: this.design.seed,
        model: this.design.model,
        volume: this.volume
          ? { ...this.volume.toJSON(), points: this.volume.pointCloud(5) }
          : null,
      });
    }

    const needs = MODE_NEEDS[this.design.mode] || MODE_NEEDS.binder;
    if (needs.target !== 'none' && (!set || !set.size)) {
      throw new Error('pick at least one target residue (Pick site, then click)');
    }

    return buildJobSpec({
      structure: view.structure,
      label: view.label,
      chainMatrices: view.chainMatrices(),
      hotspots: set ? [...set] : [],
      mode: this.design.mode,
      contigs: this.design.contigs,
      options: this.design.rf,
      cropRadius: this.design.cropRadius,
      lengthMin: this.design.lengthMin,
      lengthMax: this.design.lengthMax,
      numDesigns: this.design.numDesigns,
      seed: this.design.seed,
      model: this.design.model,
      includeLigands: this.design.includeLigands,
      volume: this.volume
        ? { ...this.volume.toJSON(), points: this.volume.pointCloud(5) }
        : null,
    });
  }

  /** Send the spec to the server, which queues it for whatever runner is set. */
  async submitDesign() {
    const spec = this.buildSpec();
    const response = await api.post('design', spec);
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404 && /no route/i.test(detail.error || '')) {
        throw new Error('This server does not have the design API. It was probably started '
          + 'before the Design tab existed — restart it: python3 -m proteincad');
      }
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const job = await response.json();
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  /**
   * Take one finished backbone on to the second stage.
   *
   * Only the choice of design and the settings go over the wire. The server
   * already holds the target as it was sent to the model and the backbone as
   * the model returned it, and building the complex from those is the only way
   * to be sure the sequence is designed against what was actually there.
   */
  /** Which model checks the fold, sent only when somebody chose. */
  foldCheck() {
    const out = {};
    if (this.design.folder && this.design.folder !== 'auto') out.folder = this.design.folder;
    if (this.design.foldWith === 'complex') {
      out.foldWith = 'complex';
      out.folder = 'boltz1';
    }
    // Only what was set, so a job that says nothing about the sequence designer
    // is the job it was before there was a choice.
    return { ...out, ...sequencerSettings(this.design) };
  }

  /** What a prediction can be asked for, and whether this server can run one. */
  async loadPredictCatalogue() {
    if (this.predictCatalogue) return this.predictCatalogue;
    try {
      const response = await api.get('predict/options');
      this.predictAuth = response.status === 401 || response.status === 403;
      if (!response.ok) { this.emit('design'); return null; }
      const catalogue = await response.json();
      if (!catalogue.thresholds) return null;
      this.predictCatalogue = catalogue;
      this.emit('design');
      return catalogue;
    } catch {
      return null;
    }
  }

  /** The settings both prediction routes take, from the panel's own state. */
  predictSettings() {
    const d = this.design;
    const out = { model: d.model, samples: Number(d.predictSamples) || 1,
                  recycles: Number(d.predictRecycles), seed: d.seed };
    if (d.predictPotentials) out.potentials = true;
    // Only when it is not the default, so a prediction asked for the way it
    // always was is byte for byte the job it always was -- and an older server
    // that has never heard of a second checkpoint still answers it.
    if (d.predictor && d.predictor !== 'boltz1') out.predictor = String(d.predictor);
    if (String(d.predictCyclic).trim()) out.cyclic = String(d.predictCyclic).trim();
    const pocket = String(d.predictPocket).trim();
    if (pocket) out.pocket = { contacts: pocket };
    if (Object.keys(d.predictMsa || {}).length) out.msa = { ...d.predictMsa };
    return out;
  }

  /** Predict one finished design against the target it was made for. */
  async predictDesign(jobId, index = 0) {
    // The alignment and the pocket are about chains by letter, so they travel;
    // the chain picks are about the structure on screen, so they do not.
    return this.#submitPrediction(`jobs/${jobId}/designs/${index}/predict`,
                                  this.predictSettings());
  }

  /** Predict what is on screen, what was typed, or the first with the second. */
  async predictComplex() {
    const { entities, problems } = parseEntities(this.design.predictText);
    if (problems.length) throw new Error(problems.join('; '));
    const settings = this.predictSettings();
    const payload = { entities, settings };
    if (this.design.predictScene) {
      const view = this.activeView || this.views[0];
      if (!view) throw new Error('nothing is loaded; untick "the structure on screen" to '
        + 'predict only the chains typed below');
      payload.pdb = writePDB([{ structure: view.structure,
                                chainMatrices: view.chainMatrices() }],
                             { title: view.structure.title || view.structure.name });
      payload.name = view.structure.name || 'structure.pdb';
      if (String(this.design.predictChains).trim()) settings.chains = this.design.predictChains;
      if (String(this.design.predictBinder).trim()) settings.binder = this.design.predictBinder;
    } else if (!entities.length) {
      throw new Error('type at least one chain, or tick "the structure on screen"');
    } else if (String(this.design.predictBinder).trim()) {
      settings.binder = this.design.predictBinder;
    }
    return this.#submitPrediction('predict', payload);
  }

  /**
   * Predict the structure of one view with settings the caller chose. The point
   * mutation section sends two of these -- the original and the mutant -- with
   * the same seed, which is why the settings are not read from the panel here.
   */
  async predictStructure(view, settings) {
    return this.#submitPrediction('predict', {
      settings,
      pdb: writePDB([{ structure: view.structure, chainMatrices: view.chainMatrices() }],
                    { title: view.structure.title || view.structure.name }),
      name: view.structure.name || 'structure.pdb',
    });
  }

  async #submitPrediction(path, payload) {
    const response = await api.post(path, payload);
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404 && /no route/i.test(detail.error || '')) {
        throw new Error('This server cannot predict a complex yet — restart it: '
          + 'python3 -m proteincad');
      }
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const job = await response.json();
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  /** What docking can be asked for, and whether anything here can do it. */
  async loadDockCatalogue() {
    if (this.dockCatalogue) return this.dockCatalogue;
    try {
      const response = await api.get('dock/options');
      this.dockAuth = response.status === 401 || response.status === 403;
      if (!response.ok) { this.emit('design'); return null; }
      const catalogue = await response.json();
      if (!Array.isArray(catalogue.modes) || !Array.isArray(catalogue.options)) return null;
      this.dockCatalogue = catalogue;
      this.emit('design');
      return catalogue;
    } catch {
      return null;
    }
  }

  /** The components as the panel has them, one for each the architecture takes. */
  dockRows() {
    const arch = dockArchitecture(this.design.dockArchitecture);
    if (!arch) return [];
    // Scoring an arrangement takes two or three; a third row appears once the
    // second is filled, and is left out of the request while it is empty.
    const count = arch.mode === 'score' ? 3 : arch.nfold.length;
    const out = [];
    for (let i = 0; i < count; i++) {
      const held = this.design.dockParts[i] || {};
      const view = this.views.find((v) => v.slot === held.slot)
        // The first component is what is on screen until somebody says otherwise,
        // and each one after it the next structure along.
        || (held.slot === undefined && i < arch.nfold.length
          ? this.views[Math.min(i, this.views.length - 1)] : null) || null;
      out.push({ chains: '', site: '', flip: true, ...held, view, fold: arch.nfold[i] || 1 });
    }
    return out;
  }

  updateDockPart(index, patch) {
    const parts = [...this.design.dockParts];
    parts[index] = { ...(parts[index] || {}), ...patch };
    this.updateDesign({ dockParts: parts });
  }

  /** Put the selection into one component's site, and the component on its structure. */
  addSelectionToDock(index) {
    const row = this.dockRows()[index];
    const view = [...this.selection.keys()].find((v) => !row || !row.view || v === row.view)
      || [...this.selection.keys()][0];
    const mask = view && this.selection.get(view);
    if (!mask) throw new Error('select some residues first');
    const structure = view.structure;
    const labels = [];
    for (const res of structure.residues) {
      if (res.kind === Kind.WATER) continue;
      for (let i = res.start; i <= res.end; i++) {
        if (mask[i]) { labels.push([structure.chains[res.chainIndex].id, res.seq]); break; }
      }
    }
    if (!labels.length) throw new Error('select some residues first');
    const runs = [];
    for (const [chain, seq] of labels) {
      const last = runs[runs.length - 1];
      if (last && last.chain === chain && seq === last.to + 1) last.to = seq;
      else runs.push({ chain, from: seq, to: seq });
    }
    const site = runs.map((r) => `${r.chain}${r.from}${r.to > r.from ? `-${r.to}` : ''}`).join(',');
    this.updateDockPart(index, { slot: view.slot, site });
    return labels.length;
  }

  #dockPayload() {
    const arch = dockArchitecture(this.design.dockArchitecture);
    if (!arch) {
      throw new Error(`"${this.design.dockArchitecture}" is not an architecture this build docks`);
    }
    const rows = this.dockRows().filter((row, i) => row.view || i < arch.nfold.length);
    const missing = rows.findIndex((row) => !row.view);
    if (missing >= 0) {
      throw new Error(`component ${missing + 1} needs a structure: load one, then choose it`);
    }
    const settings = { ...this.design.dockRun };
    // The runner on this machine when there is one; otherwise whatever is chosen.
    const local = this.dockCatalogue && this.dockCatalogue.runner;
    settings.model = local === 'rpxdock' ? 'rpxdock' : this.design.model;
    return {
      architecture: arch.id,
      settings,
      bodies: rows.map((row) => ({
        pdb: writePDB([{ structure: row.view.structure,
                         chainMatrices: row.view.chainMatrices() }],
                      { title: row.view.structure.title || row.view.structure.name }),
        name: row.view.label || row.view.structure.name,
        ...(String(row.chains).trim() ? { chains: String(row.chains).trim() } : {}),
        ...(String(row.site).trim() ? { allowed: String(row.site).trim() } : {}),
        ...(row.flip === false ? { flip: false } : {}),
      })),
    };
  }

  /** What the server makes of it, with nothing queued. */
  async checkDock() {
    return this.#postDock('dock/validate');
  }

  async dockComplex() {
    const job = await this.#postDock('dock');
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  async #postDock(path) {
    const response = await api.post(path, this.#dockPayload());
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404 && /no route/i.test(detail.error || '')) {
        throw new Error('This server cannot dock yet — restart it: python3 -m proteincad');
      }
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    return response.json();
  }

  async foldDesign(jobId, index = 0) {
    const response = await api.post(`jobs/${jobId}/designs/${index}/fold`, {
      // Not always the model selected above: a design RFdiffusion3 drew on this
      // machine has no runner here that folds it, and LigandMPNN on this machine
      // chooses its sequence. See `sequenceModel`.
      model: sequenceModel(this.design, this.runners, this.runnerAbilities),
      numDesigns: this.design.numSeqs,
      foldTop: this.design.foldTop,
      samplingTemp: this.design.samplingTemp,
      seed: this.design.seed,
      ...this.foldCheck(),
      ...this.foldScoring(),
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404 && /no route/i.test(detail.error || '')) {
        throw new Error('This server cannot design sequences yet — restart it: python3 -m proteincad');
      }
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const job = await response.json();
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  /**
   * The residues selected on one structure, written the way `hold` is read:
   * `A58,A87,A100-104`. Protein residues only -- a haem in the selection is
   * context, not something with an identity to keep.
   */
  selectionAsHold(view) {
    const mask = view && this.selection.get(view);
    if (!mask) return '';
    const structure = view.structure;
    const labels = [];
    for (const res of structure.residues) {
      if (res.kind !== Kind.PROTEIN) continue;
      for (let i = res.start; i <= res.end; i++) {
        if (mask[i]) { labels.push([structure.chains[res.chainIndex].id, res.seq]); break; }
      }
    }
    const runs = [];
    for (const [chain, seq] of labels) {
      const last = runs[runs.length - 1];
      if (last && last.chain === chain && seq === last.to + 1) last.to = seq;
      else runs.push({ chain, from: seq, to: seq });
    }
    return runs.map((r) => `${r.chain}${r.from}${r.to > r.from ? `-${r.to}` : ''}`).join(',');
  }

  /**
   * Give a structure that is on screen a sequence: stage two for something no
   * design job made -- a haem protein, a metal site, a ring built here.
   *
   * It is the page's own use of `POST /fold`, the route the agent's `fold_design
   * file=...` takes, with the settings the Sequence and fold section holds. Until
   * this existed the only way to LigandMPNN from the panel was a button on a
   * finished backbone, so the case it was written for -- a real protein with a
   * ligand bound -- could be reached by the agent and not by a person.
   *
   * `chains` are the ones designed (empty: every protein chain); everything else
   * is held fixed and seen. `hold` is `A58,A87`; `tie` shares one sequence across
   * the designed chains.
   */
  async foldStructure(view, { chains = '', hold = '', tie = false } = {}) {
    if (!view) throw new Error('load a structure first, then choose it');
    const structure = view.structure;
    const designed = String(chains || '').split(/[\s,]+/).filter(Boolean);
    const label = view.label || structure.name || 'structure';
    const response = await api.post('fold', {
      pdb: writePDB([{ structure, chainMatrices: view.chainMatrices() }],
                    { title: structure.title || structure.name }),
      name: /\.(pdb|cif|ent)$/i.test(label) ? label.replace(/\.(cif|ent)$/i, '.pdb') : `${label}.pdb`,
      ...(designed.length ? { chains: designed } : {}),
      settings: {
        model: sequenceModel(this.design, this.runners, this.runnerAbilities),
        numDesigns: this.design.numSeqs,
        foldTop: this.design.foldTop,
        samplingTemp: this.design.samplingTemp,
        seed: this.design.seed,
        ...(String(hold || '').trim() ? { hold: String(hold).trim() } : {}),
        ...(tie ? { tied: true } : {}),
        ...this.foldCheck(),
        ...this.foldScoring(),
      },
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404 && /no route/i.test(detail.error || '')) {
        throw new Error('This server cannot sequence a loaded structure yet — restart it: '
          + 'python3 -m proteincad');
      }
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const job = await response.json();
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  /**
   * Turn a server error into the real one where the real one is "restart me".
   *
   * A server running older code than the files on disk does not fail oddly --
   * it fails in the way it used to, complaining about something that is no
   * longer true. The message is then about the job, and the fix is about the
   * process, and nothing connects the two.
   */
  async #explain(message) {
    try {
      const response = await api.get('health');
      if (response.ok && (await response.json()).stale) {
        return `${message}\n\nThis server is running code older than the files on disk, `
          + 'so that message may be from the version it started with. Restart it: '
          + 'python3 -m proteincad';
      }
    } catch { /* the server is the thing that just failed; say nothing extra */ }
    return message;
  }

  /**
   * Point the server at a different GPU endpoint.
   *
   * A Colab tunnel gets a new address every session, and following it used to
   * mean stopping the server and starting it again with a new command line.
   * This is the same configuration, set from where you notice it is wrong.
   */
  async setCompute(url, token) {
    const response = await api.post('compute', { url: url.trim(), token: token.trim() });
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    // The runner list changed: `remote` appears or disappears with the endpoint.
    this.emit('runners', detail.runners || []);
    this.emit('design');
    return detail;
  }

  /**
   * Where the on-demand GPU is, if this deployment has one.
   *
   * Resolves to `{configured: false}` rather than throwing when the server is
   * too old to have the route, so the panel can treat "no GPU of its own" and
   * "no such feature" as the same thing: nothing to show.
   */
  async gpuStatus() {
    try {
      const response = await api.get('gpu');
      // A server too old to have the route, or one that has no instance of its
      // own, both mean the same thing: nothing to show. Anything else means we
      // failed to ask, which is not a fact about the GPU -- and treating it as
      // one is what used to stop the panel polling for the rest of the session.
      if (response.status === 404) return { configured: false };
      if (!response.ok) return { configured: false, unreachable: `the server answered ${response.status}` };
      return await response.json();
    } catch {
      return { configured: false, unreachable: 'cannot reach the server' };
    }
  }

  /** Start it, or stop it, without waiting for a job to want it. */
  async gpuAction(what) {
    const response = await api.post(`gpu/${what}`);
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    return detail;
  }

  /* ------------------------------------------------- the shared machine */

  /**
   * The GPU machine, on a deployment where one is shared.
   *
   * Different from `gpuStatus` above in the way that matters: that one asks
   * about an instance this app starts and stops for itself, and this one asks
   * about a machine that does not exist most of the time and belongs to
   * everybody. A copy running on a laptop has the first and not the second.
   */
  async refreshMachine() {
    // Three answers, not two, and the third is the one that used to be
    // mistaken for the first:
    //
    //   absent       this deployment has no shared machine. A laptop, where
    //                there is no such route, or a stack deployed without a
    //                launch template. Nothing to show and nothing to wait
    //                for -- the panel hides and stops asking.
    //   signed out   there is a machine; we are not allowed to see it. A
    //                Cognito id token lasts an hour, so this happens to
    //                anybody who leaves the tab open.
    //   unreachable  a blip, a 5xx, a laptop that slept. We do not know
    //                anything new, which is different from knowing there is
    //                nothing there.
    //
    // Collapsing the last two into `null` is what made one dropped request
    // hide the GPU panel for the rest of the session: the poll stopped, the
    // section stayed hidden, and a download in progress vanished off the
    // screen with no way back but a reload.
    let reach;
    try {
      const response = await api.get('machine');
      if (response.status === 401 || response.status === 403) {
        reach = { ok: false, signedOut: true, message: 'Sign in to use the GPU machine.' };
      } else if (response.status === 404) {
        reach = { ok: true, absent: true };
      } else if (!response.ok) {
        reach = { ok: false, message: `the server answered ${response.status}` };
      } else {
        const machine = await response.json();
        reach = machine.configured === false
          ? { ok: true, absent: true }
          : { ok: true, machine };
      }
    } catch {
      reach = { ok: false, message: 'cannot reach the server' };
    }

    if (reach.absent) this.machine = null;
    else if (reach.machine) this.machine = reach.machine;
    // Unreachable: keep the last thing we knew. Stale and labelled beats gone.
    this.machineReach = reach;
    this.emit('machine', this.machine);
    return reach;
  }

  /**
   * Start the shared GPU machine, optionally saying which card.
   *
   * An empty choice means the deployment's default, and is what every caller
   * sent before there was a choice -- including a cached copy of this file,
   * which has to keep working against a server that grew the option.
   */
  async startMachine(instanceType = '') {
    const response = await api.post('machine/start',
      instanceType ? { type: instanceType } : undefined);
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    this.machine = detail;
    this.emit('machine', this.machine);
    return detail;
  }

  /**
   * Ask the shared machine to finish up and shut itself down.
   *
   * Not a stop button, which this deployment deliberately does not have: the
   * machine is shared, and ending one under somebody else's running design is
   * not a thing any user should be able to do. This asks; the machine decides
   * when, and it waits for work already queued.
   *
   * `which` names the machine -- '' or 'gpu' for the card, 'cpu' for the one
   * with none. Empty is what every caller written before there were two
   * sends, including a cached copy of this file.
   */
  async retireMachine(which = '') {
    const response = await api.post('machine/retire',
      which ? { machine: which } : undefined);
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    this.machine = detail;
    this.emit('machine', this.machine);
    return detail;
  }

  async downloadModel(name) {
    const response = await api.post(`machine/models/${name}`);
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    this.machine = detail;
    this.emit('machine', this.machine);
    return detail;
  }

  /**
   * What is standing between here and a run, in order.
   *
   * Empty means go. On a copy you are running yourself it is always empty:
   * there is no machine to wait for and no model to fetch, because whatever
   * the endpoint has is what it has.
   *
   * Which protocol needs which weights is the server's answer, not this
   * file's -- it comes from the same table the worker fetches from, so a
   * protocol that grows a dependency does not need this edited.
   */
  runBlockers(kind = 'binder') {
    // The GPU is not this account's to use. Before everything else, and on its
    // own, because every other sentence this returns is a step the person could
    // take, and there is nothing they can do about this one. The server is what
    // refuses; this is the page being told in advance, in the server's words.
    if (this.quota && this.quota.closed) {
      return [{ kind: 'closed', message: this.quota.notice || 'The GPU is not open to this account.' }];
    }
    // Whether we can currently see the machine comes first, and applies even
    // when there is a stale copy of it to hand: a list of weights read five
    // minutes ago is not a reason to say the run is ready to go. Returning []
    // here is what left Run looking pressable after a single failed poll, on a
    // deployment where it certainly was not.
    const reach = this.machineReach;
    if (reach && !reach.ok) {
      return [{ kind: 'unreachable', signedOut: !!reach.signedOut, message: reach.message }];
    }
    const machine = this.machine;
    if (!machine) return [];
    const blockers = [];
    if (machine.state !== 'ready') blockers.push({ kind: 'machine', state: machine.state });

    // Stage two needs the same two models whichever engine drew the backbone.
    // For stage one the protocol names are per engine and some of them collide,
    // so the engine's own map is asked first and the flat one -- all there was
    // when there was one engine -- is the fallback for an older API.
    const perEngine = (machine.engine_needs || {})[this.design.engine];
    const wanted = kind === 'predict' ? (machine.predict_needs || ['boltz1'])
      : kind === 'dock'
      ? [(machine.dock_needs || {})[this.design.dockRun.table || 'ilv_h'] || 'rpxdock_ilv_h']
      : kind === 'fold'
      ? foldNeeds(this.design, machine)
      : ((perEngine || machine.needs || {})[this.design.mode] || []);
    const found = new Map((machine.models || []).map((model) => [model.id, model]));
    for (const id of wanted) {
      const model = found.get(id);
      if (!model || model.state !== 'ready') {
        blockers.push({
          kind: 'model', id, label: (model && model.label) || id,
          state: (model && model.state) || 'absent',
        });
      }
    }
    return blockers;
  }

  /**
   * Fetch the protocol and settings catalogue, once.
   *
   * A server too old to have the route is not an error worth shouting about --
   * the panel falls back to the settings it can draw without it and says so --
   * so this resolves to null rather than throwing.
   */
  async loadDesignCatalogue() {
    if (this.designCatalogue) return this.designCatalogue;
    try {
      const response = await api.get('design/options');
      if (!response.ok) return null;
      const catalogue = await response.json();
      if (!Array.isArray(catalogue.options)) return null;
      this.designCatalogue = catalogue;
      this.designEngines = catalogue.engines || [];
      // The engine's own table when the server reports engines, and the flat
      // one otherwise: that is where every build before there was a second
      // engine put RFdiffusion's protocols, and this file still has to work
      // against one of those.
      const engine = this.enginesById(this.design.engine);
      this.designModes = engine.modes || catalogue.modes || [];
      // The starting protocol's own recommendations, applied the same way
      // switching to it would apply them.
      this.setDesignMode(this.design.mode, this.designModes);
      this.emit('catalogue', this.engineCatalogue());
      return catalogue;
    } catch {
      return null;
    }
  }

  /**
   * Stage three's catalogue, once, on the same terms as the one above.
   *
   * Resolves to null on a server too old to have the route, so the section can
   * say "this server cannot score a site" rather than drawing controls for
   * something that will 404.
   */
  async loadPlacerCatalogue() {
    if (this.placerCatalogue) return this.placerCatalogue;
    try {
      const response = await api.get('placer/options');
      // 401 is not an old server, it is a signed-out one, and the two want
      // different sentences: one says restart me, the other says sign in.
      // Told apart here because the panel sees only the result -- and reported
      // as a state to come back from, since signing in reloads the page and
      // this runs again with a token.
      if (response.status === 401 || response.status === 403) {
        this.placerAuth = true;
        this.emit('design');
        return null;
      }
      this.placerAuth = false;
      if (!response.ok) return null;
      const catalogue = await response.json();
      if (!Array.isArray(catalogue.modes) || !catalogue.thresholds) return null;
      this.placerCatalogue = catalogue;
      this.emit('design');
      return catalogue;
    } catch {
      return null;
    }
  }

  /**
   * The residue PLACER should crop around, from whatever is selected.
   *
   * `chain-number`, which is the spelling upstream's parser reads. Taken from
   * the selection rather than typed, because clicking a residue and then
   * typing its id is the app asking somebody to do its work -- and because a
   * mistyped id is a job that fails a minute later on a GPU.
   *
   * Empty when nothing useful is selected, which the panel reports as a hint
   * rather than as an error: it is the ordinary state before you have clicked.
   */
  siteFromSelection() {
    const view = this.activeView || this.views[0];
    if (!view) return '';
    const mask = this.selection.get(view);
    if (!mask) return '';
    const structure = view.structure;
    // The first selected residue in atom order. A selection is usually a patch
    // and PLACER takes one centre, so the choice has to be made somewhere --
    // and "the first one" is the only rule somebody can predict without
    // reading this. Water is skipped: picking a surface water as the centre of
    // a site is never what was meant.
    for (let i = 0; i < mask.length; i++) {
      if (!mask[i]) continue;
      const residue = structure.residueOfAtom(i);
      if (!residue || residue.kind === Kind.WATER) continue;
      const chain = structure.chains[residue.chainIndex];
      if (!chain) continue;
      return `${chain.id}-${residue.seq}`;
    }
    return '';
  }

  /**
   * The ligands in the active structure, as names PLACER can be given.
   *
   * What makes the ligand protocol usable at all: it needs the name of
   * something already in the coordinates, and nobody reads a HETATM record to
   * find out what that is. Waters are left out -- they are never the question
   * -- and each distinct residue is listed once with how many copies there are.
   */
  ligandsInScene() {
    const view = this.activeView || this.views[0];
    if (!view) return [];
    const structure = view.structure;
    const found = [];
    // `Kind.LIGAND` rather than the HETATM flag, which is the difference
    // between the ligands and every water and counter-ion in the file. The
    // classification is the parser's own -- see core/structure.js -- so this
    // agrees with what the inspector calls a ligand.
    for (const residue of structure.residues) {
      if (residue.kind !== Kind.LIGAND) continue;
      const chain = structure.chains[residue.chainIndex];
      if (!chain) continue;
      found.push({
        // `chain-name-number`, which is the spelling PLACER's parser reads for
        // a ligand. Note that it is not the same order as a residue id.
        id: `${chain.id}-${residue.name.trim()}-${residue.seq}`,
        name: residue.name.trim(),
        chain: chain.id,
        seq: residue.seq,
        atoms: residue.end - residue.start + 1,
      });
    }
    // Biggest first: an inhibitor is the interesting one, a single-atom group
    // almost never is.
    return found.sort((a, b) => b.atoms - a.atoms);
  }

  /**
   * Score the site in one design this server produced.
   *
   * Only the choice of design and the settings go over the wire, like
   * `foldDesign`: the server already holds the coordinates, and building the
   * job from those is the only way the ensemble describes what was there.
   */
  async scoreDesignSite(jobId, index = 0, site = null) {
    const response = await api.post(`jobs/${jobId}/designs/${index}/placer`, {
      model: this.design.model,
      mode: this.design.placerMode,
      samples: this.design.placerSamples,
      keep: this.design.placerKeep,
      site: site || this.placerSite(),
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404 && /no route/i.test(detail.error || '')) {
        throw new Error('This server cannot score a site yet — restart it: '
          + 'python3 -m proteincad');
      }
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const job = await response.json();
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  /**
   * Score the site in whatever is on screen, rather than in a job's design.
   *
   * The route that makes this usable on a structure from the databank or an
   * assembly built by hand -- which is most of what anybody has to look at.
   */
  async scoreSceneSite(site = null) {
    const view = this.activeView || this.views[0];
    if (!view) throw new Error('nothing is loaded to score');
    const response = await api.post('placer', {
      pdb: writePDB([{ structure: view.structure, chainMatrices: view.chainMatrices() }],
                    { title: view.structure.title || view.structure.name }),
      name: view.structure.name || 'structure.pdb',
      site: site || this.placerSite(),
      settings: {
        model: this.design.model,
        mode: this.design.placerMode,
        samples: this.design.placerSamples,
        keep: this.design.placerKeep,
      },
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
    }
    const job = await response.json();
    this.jobs.unshift(job);
    this.emit('design');
    this.#pollJobs();
    return job;
  }

  /**
   * The scoring half of a fold request, from the same state the site picker
   * holds.
   *
   * One site, chosen in one place. The alternative was a second residue box in
   * the fold section, and two boxes that mean the same thing are two boxes that
   * disagree -- the score would then be about whichever one the person
   * remembered to fill in. Empty when the box is unticked, so an ordinary fold
   * request is byte for byte what it was.
   *
   * The site is not sent when neither box has anything in it: the server works
   * it out from the hotspots the design was aimed at, which is both better
   * (it has the structure) and the only way the agent and the panel infer the
   * same thing.
   */
  foldScoring() {
    if (!this.design.scoreSite) return {};
    const out = { scoreSite: true, siteMode: this.design.placerMode };
    const site = this.placerSite();
    if (site.targetRes) out.siteResidue = site.targetRes;
    if (site.predictLigand) out.siteLigand = site.predictLigand;
    const samples = Number(this.placerCatalogue?.inline?.samples) || 0;
    if (samples) out.siteSamples = samples;
    return out;
  }

  /** The `site` object both routes take, from the panel's own state. */
  placerSite() {
    const site = {};
    const residue = String(this.design.placerResidue || '').trim();
    const ligand = String(this.design.placerLigand || '').trim();
    if (this.design.placerMode === 'ligand') {
      if (ligand) site.predictLigand = [ligand];
      // A crop centre as well as a ligand is allowed and sometimes wanted, but
      // the residue box belongs to the other protocol -- sending it here would
      // be the panel asking a question the user did not.
    } else if (residue) {
      site.targetRes = residue;
    }
    return site;
  }

  /** Fetch the job list. Answers with the HTTP status, or 0 for no answer. */
  async refreshJobs() {
    try {
      const response = await api.get('jobs');
      if (!response.ok) return response.status;
      const payload = await response.json();
      this.jobs = payload.jobs || [];
      // Only a hosted deployment sends this. On a laptop nobody is counting,
      // and the panel shows nothing rather than a limit of infinity.
      if (payload.quota) this.quota = payload.quota;
      this.jobsSeen = Date.now();
      // Redraw only on news. This is asked all the time now, and a redraw
      // closes whatever somebody had opened in the list. `resets_in` counts
      // down by itself, so it is not news.
      const quota = { ...(this.quota || {}), resets_in: undefined };
      const said = JSON.stringify([this.jobs, quota]);
      if (said !== this.jobsSaid) {
        this.jobsSaid = said;
        this.emit('design');
      }
      return response.status;
    } catch {
      return 0;                     // server gone; leave what we have
    }
  }

  /** Follow the job list from now on, whoever it is that sends the jobs. */
  async followJobs() {
    await api.ready;
    // Signing in, and coming back to the tab, are both moments somebody is
    // looking for an answer.
    api.auth.onChange(() => this.jobWatch.soon());
    if (typeof document !== 'undefined' && document.addEventListener) {
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden) this.jobWatch.soon();
      });
    }
    this.jobWatch.soon();
  }

  /** A job was just sent from here: look again shortly, not at the next turn. */
  #pollJobs() {
    this.jobWatch.soon(1500);
  }

  async cancelJob(id) {
    await api.post(`jobs/${id}/cancel`).catch(() => {});
    await this.refreshJobs();
  }

  /** Pull one finished design into the scene, already positioned on target. */
  async loadDesign(jobId, index = 0) {
    const response = await api.get(`jobs/${jobId}/designs/${index}`);
    if (!response.ok) throw new Error(`design ${index} of job ${jobId} is not available`);

    // Two shapes, one call. A local server sends the coordinates straight
    // back. A hosted one sends a short-lived link to them instead, because the
    // file belongs in a private bucket rather than in a Lambda's response --
    // and because a design can be larger than a Lambda may answer with.
    let name = response.headers.get('X-Design-Name') || `design-${jobId}-${index}`;
    let pdb;
    if ((response.headers.get('Content-Type') || '').includes('json')) {
      const link = await response.json();
      name = link.name || name;
      const file = await fetch(link.url);
      if (!file.ok) {
        throw new Error('that download link has expired — refresh the job list and try again');
      }
      pdb = await file.text();
    } else {
      pdb = await response.text();
    }

    const view = await this.loadText(pdb, `${name}.pdb`);
    // A dock is several proteins and the question is which is where; anything
    // else that comes back is one design, told apart from its target.
    const job = this.jobs.find((entry) => String(entry.id) === String(jobId));
    if (job && job.kind === 'dock') view.setColorScheme('entity');
    else view.setColorScheme('uniform', 0x5fd68a);
    return view;
  }

  // ----------------------------------------------- the rotational landscape
  //
  // Two components that share a symmetry axis, one of them turned through a
  // whole revolution. The viewer's job is the same as it is for design: say
  // which parts of what is on screen the question is about, send that and not
  // the whole assembly, and put the answer back where it came from. Here the
  // answer is a curve, and putting it back means being able to drag along it
  // and watch the rotor turn.

  /** Chain ids the current selection touches, per structure. */
  #selectedChains() {
    const found = new Map();
    for (const [view, mask] of this.selection) {
      const ids = new Set();
      for (const chain of view.structure.chains) {
        for (let i = chain.atomStart; i <= chain.atomEnd; i++) {
          if (mask[i]) { ids.add(chain.id); break; }
        }
      }
      if (ids.size) found.set(view, ids);
    }
    return found;
  }

  component(which) {
    return which === 'axle' ? this.axle : this.rotor;
  }

  /** Chain ids assigned to one component, flattened for display. */
  componentChains(which) {
    const names = [];
    for (const [view, ids] of this.component(which)) {
      for (const id of ids) names.push(this.views.length > 1 ? `${view.label}:${id}` : id);
    }
    return names;
  }

  componentCount(which) {
    let total = 0;
    for (const ids of this.component(which).values()) total += ids.size;
    return total;
  }

  /** Make the selected chains the rotor, or the axle. */
  setComponentFromSelection(which) {
    const chosen = this.#selectedChains();
    if (!chosen.size) {
      this.emit('error', `Select the ${which} chains first — alt-click a chain, or click a `
        + 'molecule in the Inspect tab to get every copy of it.');
      return 0;
    }
    return this.#assign(which, chosen);
  }

  /** Make every chain of one molecule the rotor, or the axle. */
  setComponentFromEntity(view, entityIndex, which) {
    const entity = view.structure.entities[entityIndex];
    if (!entity) return 0;
    return this.#assign(which, new Map([[view, new Set(entity.chains)]]));
  }

  #assign(which, chosen) {
    // Back to zero first: the scrubber may have left the rotor turned, and a
    // component assigned while it is would be defined against a pose the next
    // scan is not going to use.
    this.setRotorAngle(0);
    const target = this.component(which);
    const other = this.component(which === 'axle' ? 'rotor' : 'axle');
    target.clear();
    let count = 0;
    for (const [view, ids] of chosen) {
      target.set(view, new Set(ids));
      count += ids.size;
      // Nothing can be both. The assignment just made wins, because it is the
      // one the user is looking at.
      const taken = other.get(view);
      if (taken) {
        for (const id of ids) taken.delete(id);
        if (!taken.size) other.delete(view);
      }
    }
    this.#resetMotion();
    return count;
  }

  clearComponents() {
    this.setRotorAngle(0);
    this.rotor.clear();
    this.axle.clear();
    this.#resetMotion();
  }

  #resetMotion() {
    this.rotorBase = null;
    this.rotorAngle = 0;
    this.landscape = null;
    if (this.scanTimer) { clearInterval(this.scanTimer); this.scanTimer = null; }
    if (this.scanWorker) { this.scanWorker.terminate(); this.scanWorker = null; }
    this.emit('motion');
  }

  /**
   * Guess the two components from the molecules in the scene.
   *
   * A deposited two-component assembly is two distinct entities in many copies,
   * which the structure model already groups -- so the guess is just "the two
   * biggest molecules", and the one with more copies is the rotor, because a
   * ring threaded on an axle is the part with more of itself. It is a guess and
   * says so; the point is that the common case is one button rather than
   * forty alt-clicks.
   */
  guessComponents() {
    const view = this.activeView || this.views[0];
    if (!view) return false;
    const split = guessSplit(view.structure);
    if (!split) return false;
    const { rotor, axle, how } = split;

    this.setRotorAngle(0);
    this.rotor.clear();
    this.axle.clear();
    this.rotor.set(view, new Set(rotor.chains));
    this.axle.set(view, new Set(axle.chains));
    this.#resetMotion();
    return { rotor: rotor.name, axle: axle.name, how };
  }

  /**
   * Why this structure cannot be split into two parts, or '' when it can.
   *
   * A single chain is the case worth naming outright: there is no rigid-body
   * landscape to compute, because there is nothing to move against anything.
   * Saying "pick some chains" to somebody looking at a monomer is advice they
   * cannot take.
   */
  motionSplitProblem() {
    const view = this.activeView || this.views[0];
    if (!view) return 'Nothing is loaded.';
    const molecules = (view.structure.entities || [])
      .filter((entity) => entity.kind === Kind.PROTEIN || entity.kind === Kind.NUCLEIC)
      .filter((entity) => entity.chains.length);
    const chains = molecules.reduce((sum, entity) => sum + entity.chains.length, 0);
    if (chains < 2) {
      return `${view.label} is a single chain. This measures one part turning against `
        + 'another, so it needs at least two — load a complex, or an assembly, instead. '
        + 'A lone protein has no rigid-body landscape to scan.';
    }
    return '';
  }

  updateMotion(patch) {
    Object.assign(this.motion, patch);
    this.emit('motion');
  }

  /** Is there enough on screen to ask for a scan? */
  motionBlockers() {
    const reasons = [];
    const chosen = this.scanBackends
      && this.scanBackends.find((b) => b.id === this.motion.backend);
    if (chosen && chosen.where === 'server' && this.scanUnsupported) {
      reasons.push('that backend needs a server this page cannot reach');
    }
    if (!this.componentCount('rotor')) reasons.push('no rotor chains chosen');
    if (!this.componentCount('axle')) reasons.push('no axle chains chosen');
    if (this.componentCount('rotor') + this.componentCount('axle') > 0
        && !this.#motionViews().length) reasons.push('the chains are no longer loaded');
    return reasons;
  }

  #motionViews() {
    const views = [];
    for (const map of [this.rotor, this.axle]) {
      for (const view of map.keys()) {
        if (this.views.includes(view) && !views.includes(view)) views.push(view);
      }
    }
    return views;
  }

  /**
   * Which atoms of one structure belong to the chosen chains.
   *
   * Water is left out. The server drops it anyway -- an interface measured
   * through the crystallographer's water is not the interface -- but a file
   * splits a chain's waters into a run of their own, and the writer then has to
   * give that run a chain id of its own. Sending them turns "rotor: C D E F G"
   * into "rotor: C D E F G I J", where I and J are one water molecule each.
   */
  #maskForChains(view, ids) {
    const structure = view.structure;
    const mask = new Uint8Array(structure.atomCount);
    for (const residue of structure.residues) {
      if (residue.kind === Kind.WATER) continue;
      const chain = structure.chains[residue.chainIndex];
      if (!chain || !ids.has(chain.id)) continue;
      for (let i = residue.start; i <= residue.end; i++) mask[i] = 1;
    }
    return mask;
  }

  /**
   * The scan request: the two components as a PDB, and which exported chain is
   * which.
   *
   * The chain ids have to be the ones the file will actually carry, not the
   * ones in the scene: PDB gives a chain a single column, so `BL` is renamed on
   * the way out, and the rotor would otherwise be named after chains the server
   * cannot find. `chainIdsFor` is exported from the writer for exactly this.
   *
   * Only the rotor and the axle go. A scan of the 219-chain motor is a question
   * about two of its proteins, and sending the other 217 would be 27 MB of
   * coordinates for the server to parse and then ignore.
   */
  buildScanRequest() {
    const views = this.#motionViews();
    const entries = views.map((view) => {
      const ids = new Set([...(this.rotor.get(view) || []), ...(this.axle.get(view) || [])]);
      return {
        structure: view.structure,
        chainMatrices: view.chainMatrices(),
        mask: this.#maskForChains(view, ids),
      };
    });

    const maps = chainIdsFor(entries);
    const rotor = new Set();
    const axle = new Set();
    views.forEach((view, index) => {
      for (const chain of view.structure.chains) {
        const exported = maps[index].get(chain.index);
        if (!exported) continue;
        if ((this.rotor.get(view) || new Set()).has(chain.id)) rotor.add(exported);
        else if ((this.axle.get(view) || new Set()).has(chain.id)) axle.add(exported);
      }
    });

    const name = views.map((view) => view.label).join(' + ').slice(0, 60);
    const request = {
      name,
      pdb: writePDB(entries, { title: `${name} rotor/axle scan` }),
      rotor: [...rotor],
      axle: [...axle],
      step: this.motion.step,
      backend: this.motion.backend,
    };
    if (this.motion.axis && this.motion.axis !== 'auto') {
      const views = this.#motionViews();
      if (views.length === 1) {
        const parts = splitComponents(
          views[0].structure,
          [...(this.rotor.get(views[0]) || [])],
          [...(this.axle.get(views[0]) || [])],
          views[0].chainMatrices()
        );
        const chosen = axisForMode(this.motion.axis, parts.rotor, parts.axle);
        if (chosen) request.axis = { direction: chosen.direction, point: chosen.point };
      }
    }
    const rise = this.#riseRequest();
    if (rise) request.rise = rise;
    return request;
  }

  /** The rise control as the scanners want it, or null for rotation only. */
  #riseRequest() {
    const reach = Number(this.motion.rise) || 0;
    if (reach <= 0) return null;
    return { min: -reach, max: reach, step: Number(this.motion.riseStep) || 1 };
  }

  /**
   * Ask for the scan, and start polling.
   *
   * A scan is named after its own contents, so this is also how a finished one
   * is recovered: an identical request comes back `done` with the curve on it
   * rather than running again. Pressing Scan twice is free, and so is pressing
   * it after a reload.
   */
  async submitScan() {
    this.setRotorAngle(0);
    if (this.motion.backend === 'geometric') return this.#scanHere();
    return this.#scanOnServer();
  }

  /**
   * Run the scan in this browser, in a worker.
   *
   * The components are built and the axis measured here -- a few milliseconds
   * each -- and only typed arrays cross to the worker, so nothing is serialised
   * and no structure is re-parsed. Points come back in batches and the curve
   * draws itself while the rest is still being computed.
   *
   * The result is shaped exactly like the server's, so the plot, the scrubber
   * and the readout cannot tell which one ran. That is deliberate: where it was
   * computed is not a fact about the landscape.
   */
  async #scanHere() {
    const views = this.#motionViews();
    if (!views.length) throw new Error('the chains chosen are no longer loaded');
    if (views.length > 1) {
      throw new Error('a landscape is measured within one structure. Both components have to '
        + 'be chains of the same one — duplicate it into a single file first.');
    }

    const view = views[0];
    const matrices = view.chainMatrices();
    const { rotor, axle } = splitComponents(
      view.structure,
      [...(this.rotor.get(view) || [])],
      [...(this.axle.get(view) || [])],
      matrices
    );
    const axis = detectAxis(rotor, axle, axisForMode(this.motion.axis, rotor, axle));
    // Symmetry only forces a period when the scan is about the symmetry axis.
    // Turned about anything else, the two orientations symmetry calls the same
    // are not the same orientation at all, and the prediction does not apply.
    const expected = axis.measured ? expectedPeriod(axis.rotorFold, axis.axleFold) : 0;
    const rise = this.#riseRequest();
    const total = angleList(this.motion.step).length * riseList(rise).length;
    const started = performance.now();

    // Same shape the server reports, including the axis under the names the
    // panel reads. One readout, two possible producers.
    this.landscape = {
      id: 'local',
      status: 'running',
      progress: 0,
      total,
      error: '',
      elapsed: 0,
      where: 'browser',
      request: { name: view.label, rotor: [...(this.rotor.get(view) || [])],
                 axle: [...(this.axle.get(view) || [])], step: this.motion.step,
                 rise, axis: this.motion.axis, backend: 'geometric' },
      backend: { id: 'geometric', label: GeometricScorer.label, unit: GeometricScorer.unit },
      axis: {
        direction: axis.direction,
        point: axis.point,
        source: axis.source,
        measured: axis.measured,
        rotor_fold: axis.rotorFold,
        axle_fold: axis.axleFold,
        agreement: axis.agreement,
        spread: axis.spread,
        expected_period: expected,
        rotor_atoms: rotor.count,
        axle_atoms: axle.count,
        total,
      },
      points: [],
      descriptors: { minima: [], complete: false },
      mechanics: { complete: false, why: 'the scan has not finished' },
    };
    this.rotorBase = null;
    this.emit('motion');

    if (this.scanWorker) this.scanWorker.terminate();
    const worker = new Worker(new URL('./landscape-worker.js', import.meta.url), { type: 'module' });
    this.scanWorker = worker;

    // Redrawing is throttled apart from the scan, not driven by it. The curve
    // arrives faster than a panel can be rebuilt, and announcing every batch
    // puts the whole scan behind a queue of redraws: the arithmetic finishes in
    // half a second and the progress bar takes three to admit it. Ten redraws
    // over a scan look continuous and cost nothing.
    const announce = throttle(() => this.emit('motion'), 100);

    return new Promise((resolve, reject) => {
      worker.onmessage = (event) => {
        const { points, done, error } = event.data;
        if (error) {
          worker.terminate();
          this.scanWorker = null;
          this.landscape.status = 'failed';
          this.landscape.error = error;
          this.emit('motion');
          reject(new Error(error));
          return;
        }
        if (points && points.length) {
          this.landscape.points.push(...points);
          this.landscape.progress = this.landscape.points.length;
        }
        this.landscape.elapsed = Math.round((performance.now() - started) / 100) / 10;
        if (done) {
          worker.terminate();
          this.scanWorker = null;
          this.landscape.status = 'done';
          this.landscape.descriptors = descriptors(this.landscape.points, expected);
          this.landscape.mechanics = mechanics(this.landscape.points, GeometricScorer.unit);
          this.emit('motion');
          resolve(this.landscape);
          return;
        }
        announce();
      };
      worker.onerror = (event) => {
        worker.terminate();
        this.scanWorker = null;
        this.landscape.status = 'failed';
        this.landscape.error = event.message || 'the scan worker failed to start';
        this.emit('motion');
        reject(new Error(this.landscape.error));
      };
      worker.postMessage({
        rotor: flatten(rotor),
        axle: flatten(axle),
        axis: { direction: axis.direction, point: axis.point },
        step: this.motion.step,
        rise,
      });
    });
  }

  async #scanOnServer() {
    const request = this.buildScanRequest();
    const response = await api.post('landscape', request);
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      if (response.status === 404) {
        throw new Error('This server does not have the landscape API. It was probably started '
          + 'before this tab existed — restart it: python3 -m proteincad');
      }
      throw new Error(detail.error || `server returned ${response.status}`);
    }
    this.landscape = await response.json();
    this.rotorBase = null;
    this.emit('motion');
    if (this.landscape.status === 'running' || this.landscape.status === 'queued') {
      this.#pollScan();
    } else {
      await this.refreshScan();
    }
    return this.landscape;
  }

  /** Re-read the scan, curve included, and redraw. */
  async refreshScan() {
    const id = this.landscape && this.landscape.id;
    if (!id || id === 'local') return this.landscape;
    try {
      // `points=1` while it runs, so a partial curve is drawn rather than a
      // progress bar: the first wells show up long before the last angle does.
      const response = await api.get(`landscape/${id}?points=1`);
      if (!response.ok) return this.landscape;
      this.landscape = await response.json();
      this.emit('motion');
    } catch { /* server gone; keep the curve we have */ }
    return this.landscape;
  }

  #pollScan() {
    if (this.scanTimer) return;
    this.scanTimer = setInterval(async () => {
      const state = await this.refreshScan();
      if (!state || !['queued', 'running'].includes(state.status)) {
        clearInterval(this.scanTimer);
        this.scanTimer = null;
      }
    }, 1200);
  }

  async cancelScan() {
    if (this.scanWorker) {
      this.scanWorker.terminate();
      this.scanWorker = null;
      if (this.landscape) {
        this.landscape.status = 'cancelled';
        // Whatever it got to is still a curve, and still worth looking at.
        if (this.landscape.points.length >= 4) {
          this.landscape.descriptors = descriptors(
            this.landscape.points, (this.landscape.axis || {}).expected_period || 0);
        }
      }
      this.emit('motion');
      return;
    }
    const id = this.landscape && this.landscape.id;
    if (!id || id === 'local') return;
    await api.post(`landscape/${id}/cancel`, {}).catch(() => {});
    await this.refreshScan();
  }

  /**
   * What this deployment can score a landscape with.
   *
   * A 404 is an answer, not a failure: the hosted front end is a different,
   * smaller API, and a static host has no API at all. Either way the scan
   * cannot run here, and the panel has to say so rather than offer an empty
   * menu and a button that fails when pressed.
   */
  /**
   * What this build can score a landscape with.
   *
   * The geometric backend is always there, because it runs here: it needs
   * nothing but arithmetic, and the coordinates are already in memory. Sending
   * them to a server to be re-parsed and scored would cost an upload, a
   * sign-in and a poll loop to get back a curve this page computes in under a
   * second. PyRosetta is the opposite case -- it cannot run in a browser at all
   * -- so it is offered only when a server answers, which is the line the two
   * halves are split along.
   */
  async loadScanBackends() {
    const local = [{
      id: 'geometric',
      label: GeometricScorer.label,
      unit: GeometricScorer.unit,
      available: true,
      where: 'browser',
      why: '',
    }];
    this.scanBackends = local;
    this.scanUnsupported = '';
    this.emit('motion');

    const server = await this.#serverBackends();
    // Anything the server has that this page cannot do itself. Its geometric
    // backend is the same arithmetic and slower to reach, so it is left out
    // rather than offered as a second, identical choice.
    const extra = (server || []).filter((backend) => backend.id !== 'geometric')
      .map((backend) => ({ ...backend, where: 'server' }));
    // Why the menu is short, when it is. A static copy of web/ has no Python
    // behind it, so every server-side backend is absent rather than merely
    // unimplemented -- and a menu that silently loses half its entries reads as
    // a broken feature instead of a deployment without a server.
    this.scanServerless = server === null
      ? 'Only the in-browser scan is available here: server-side backends need the Python '
        + 'server, and this page is being served as static files.'
      : '';
    this.scanBackends = [...local, ...extra];
    this.emit('motion');
    return this.scanBackends;
  }

  async #serverBackends() {
    await api.ready;
    let payload = null;
    try {
      const response = await api.get('landscape/options');
      if (response.ok) payload = await response.json();
    } catch {
      // A deployment without the route does not answer with a tidy 404. API
      // Gateway rejects an unknown path before any CORS header is attached, so
      // the browser reports it as a failed fetch and never sees the status --
      // which is why anything other than a usable answer is treated the same
      // way below. An empty menu with no explanation is the one outcome that
      // leaves somebody staring at a Scan button wondering what is wrong.
    }
    return payload && payload.backends ? payload.backends : null;
  }

  /**
   * Why this deployment cannot scan, in terms of what to do about it.
   *
   * Three different situations produce the same silence from the API, and the
   * advice for each is different. The one worth separating out is the middle
   * one: a page served from your own machine that is nonetheless pointed at a
   * deployed API, because config.json is sitting in the checkout. Telling
   * somebody in that position to "run the Python server" sends them to start a
   * server they already have running.
   */
  #noScansBecause() {
    if (api.servedLocally() && api.hosted()) {
      return 'This page is served from your own machine, but web/config.json points it at '
        + 'a deployed API that has no landscape routes — so the server you are running is '
        + 'never asked. Add ?local=1 to the address to ignore that file, or move '
        + 'web/config.json aside.';
    }
    if (api.hosted()) {
      return 'The hosted deployment does not run rotational scans — they need the Python '
        + 'server. Run proteinCAD on your own machine (python3 -m proteincad) and open '
        + 'it with ?local=1 to scan a landscape.';
    }
    return 'This server does not have the landscape API. It was probably started before '
      + 'this tab existed — stop it and run python3 -m proteincad again.';
  }

  // --------------------------------------- the local unfolding landscape
  //
  // One chain, and the question of which parts of it come apart on their own.
  // The coordinate is position along the sequence and the value is dG_open, the
  // free energy of opening the local structure at that residue -- which is what
  // hydrogen-deuterium exchange measures, so the curve is a prediction of
  // something that gets published rather than a score in arbitrary units.
  //
  // This is the landscape that works on an arbitrary PDB entry. The rotational
  // one needs two rigid parts that share an axis; this one needs a protein.

  setLandscapeKind(kind) {
    if (kind !== 'rotation' && kind !== 'opening' && kind !== 'twostate') return;
    // Chosen by hand, so stop choosing automatically. Having the tab switch
    // out from under somebody because they loaded a second structure is worse
    // than defaulting wrongly in the first place.
    this.landscapeKindPinned = true;
    this.landscapeKindWhy = '';
    this.landscapeKind = kind;
    // Leaving the unfolding colours on while looking at a rotor would be
    // colouring an assembly by a landscape computed for one of its chains.
    if (kind !== 'opening') this.#clearOpeningColors();
    // A morph rewrites coordinates, so leaving one applied while looking at
    // another landscape would mean scanning a pose nobody chose. Switching
    // away puts the structure back.
    if (kind !== 'twostate') this.clearMorph();
    this.emit('motion');
  }

  /**
   * Point the tab at whichever landscape this structure actually has.
   *
   * Only until somebody chooses for themselves, and only when the answer
   * changes -- so loading a motor opens on the rotational scan with its rotor
   * and axle already picked, loading a protein opens on unfolding, and neither
   * disturbs a choice made by hand.
   */
  #followLandscapeKind() {
    if (this.landscapeKindPinned) return;
    const view = this.activeView || this.views[0];
    if (!view || !view.structure) return;

    // Two states of one protein beat everything else. Somebody who has just
    // opened 4AKE next to 1ANK is looking at a conformational shift, and
    // offering them an unfolding scan of one of the two would be answering a
    // question nobody asked. Checked by sequence rather than by name, so it is
    // also true of two files called `design-closed.pdb` and `design-open.pdb`.
    // A lone structure that the curated table knows is also a conformational
    // shift waiting to happen: somebody who has opened 4AKE wants the closed
    // form offered, not an unfolding scan of the open one. The table is fetched
    // lazily, so this is true only once it has arrived -- which is why the
    // Inspect tab carries the same offer and does not depend on this.
    const pair = this.#twoStatePair() || this.#curatedState(view);
    if (pair) {
      this.landscapeKindWhy = pair.why;
      if (this.landscapeKind !== 'twostate') {
        this.landscapeKind = 'twostate';
        this.#clearOpeningColors();
      }
      this.emit('motion');
      return;
    }

    const probe = this.#probeLandscapeKind(view);
    this.landscapeKindWhy = probe.why;
    if (probe.kind === this.landscapeKind) { this.emit('motion'); return; }
    this.landscapeKind = probe.kind;
    if (probe.kind === 'rotation') {
      // Pick the two parts as well. Being switched to a scan that then says
      // "no rotor chains chosen" would be half an answer.
      this.guessComponents();
    } else {
      this.#clearOpeningColors();
    }
    this.emit('motion');
  }

  /**
   * Does this structure have a rotational landscape worth opening on?
   *
   * The test is the one the panel already holds a scan to: a *measured* axis,
   * from a cyclic symmetry of three or more. That is what separates a ring on
   * an axle from a structure that merely has more than one chain in it.
   * Hemoglobin's two copies of two subunits are a C2 and not a rotor; barnase
   * crystallises three to the asymmetric unit and is a monomeric enzyme. Both
   * come out as unfolding, which is right. Where no ring is measured, a
   * rotational scan is a choice of axis rather than a property of the
   * structure -- the readout says so in those words -- and it is not something
   * to open the tab on by default.
   */
  #probeLandscapeKind(view) {
    if (this.landscapeKindProbe.has(view)) return this.landscapeKindProbe.get(view);
    const answer = this.#measureRotationalCase(view);
    this.landscapeKindProbe.set(view, answer);
    return answer;
  }

  /**
   * Two open structures that are the same protein, or null.
   *
   * The answer is cached per pair of views, because it costs a sequence
   * alignment and the question is asked every time anything is loaded. A pair
   * that is already being morphed counts without being re-measured.
   */
  #twoStatePair() {
    if (this.morph) {
      return { from: this.morph.from, to: this.morph.to, why: 'two states are paired' };
    }
    if (this.views.length < 2) return null;
    const active = this.activeView || this.views[0];
    for (const other of this.views) {
      if (other === active) continue;
      const key = `${Math.min(active.structure.id, other.structure.id)}:`
        + `${Math.max(active.structure.id, other.structure.id)}`;
      if (!this.twoStateProbe) this.twoStateProbe = new Map();
      let answer = this.twoStateProbe.get(key);
      if (answer === undefined) {
        answer = null;
        try {
          const matched = matchChains(active.structure, other.structure);
          if (matched.identity >= 0.9 && matched.pairs.length >= 30) {
            answer = {
              identity: matched.identity,
              why: `${active.label} and ${other.label} are the same protein `
                + `(${Math.round(matched.identity * 100)}% identical over `
                + `${matched.aligned} residues), so they are two states of it`,
            };
          }
        } catch (error) {
          // Not two states of one protein, which is the ordinary case.
          if (!(error instanceof AlignError)) throw error;
        }
        this.twoStateProbe.set(key, answer);
      }
      if (answer) return { from: active, to: other, ...answer };
    }
    return null;
  }

  /**
   * Is the open structure one the curated table has another state for?
   *
   * Cheap and synchronous: a lookup in a table of twenty, or nothing at all
   * until `loadKnownStates` has resolved.
   */
  #curatedState(view) {
    const id = this.pdbIdOf(view);
    if (!id) return null;
    let rows = [];
    try {
      rows = knownPartners(id);
    } catch {
      return null;
    }
    const row = rows.find((entry) => entry.partners && entry.partners.length);
    if (!row) return null;
    const other = row.partners[0];
    return {
      why: `${id} is the ${row.state.label} state of ${row.entry.protein}, and `
        + `${normalizeId(other.pdb_id)} is the ${other.label} one`,
    };
  }

  #measureRotationalCase(view) {
    return rotationalCase(view.structure, view.chainMatrices());
  }

  updateOpening(patch) {
    Object.assign(this.opening, patch);
    // Any of these changes what would be computed, so what is on screen is no
    // longer the answer to the question the panel is now asking.
    if (patch.model !== undefined || patch.chains !== undefined
        || patch.partitions !== undefined) {
      this.#resetOpening();
    }
    this.emit('motion');
  }

  openingModels() {
    return OPENING_MODELS.map((model) => ({
      id: model.id, label: model.label, unit: model.unit, where: model.where,
    }));
  }

  /** The chain the landscape is about, and its residues. */
  openingDomain() {
    const view = this.activeView || this.views[0];
    if (!view || !view.structure) return null;
    const chosen = chooseDomain(view.structure, this.opening.chains);
    if (!chosen.residues.length) return null;
    return { view, residues: chosen.residues, chains: chosen.chains };
  }

  /** Why the unfolding landscape cannot be computed, or an empty list. */
  openingBlockers() {
    const view = this.activeView || this.views[0];
    if (!view || !view.structure) return ['nothing is loaded'];
    const domain = this.openingDomain();
    if (!domain) {
      return [this.opening.chains && this.opening.chains.length
        ? 'the chosen chains have no protein in them'
        : 'this structure has no protein chain — a nucleic acid or a ligand has no '
          + 'unfolding landscape'];
    }
    if (domain.residues.length < 4) return ['that chain is too short to come apart'];
    const running = this.openingScan && ['queued', 'running'].includes(this.openingScan.status);
    return running ? ['a landscape is already being computed'] : [];
  }

  /** Make the selected chains the domain, or clear back to the longest chain. */
  setOpeningFromSelection() {
    const chosen = this.#selectedChains();
    const view = this.activeView || this.views[0];
    const ids = chosen.get(view);
    if (!ids || !ids.size) {
      this.emit('error', 'Select the chain first — alt-click it, or click a molecule in the '
        + 'Inspect tab. Clearing the choice falls back to the longest protein chain.');
      return 0;
    }
    this.updateOpening({ chains: [...ids] });
    return ids.size;
  }

  #resetOpening() {
    this.openingScan = null;
    this.openingCursor = 0;
    if (this.openingWorker) { this.openingWorker.terminate(); this.openingWorker = null; }
    this.#clearOpeningColors();
  }

  /**
   * Compute it.
   *
   * The contact model runs here on the main thread because it takes single-
   * digit milliseconds even on a twelve-hundred residue chain, and a worker for
   * that would cost more in start-up than the work. The ensemble model is a
   * second to eleven seconds and goes to a worker. The result is shaped the
   * same either way so the panel cannot tell which happened.
   */
  async runOpening() {
    const blockers = this.openingBlockers();
    if (blockers.length) throw new Error(blockers.join('; '));
    const domain = this.openingDomain();
    const Model = modelById(this.opening.model);
    const options = {
      partitions: Number(this.opening.partitions) || 1,
      maxUnits: Number(this.opening.maxUnits) || 14,
    };
    const started = performance.now();

    this.openingScan = {
      status: 'running',
      progress: 0,
      total: 1,
      error: '',
      elapsed: 0,
      where: Model.where,
      model: { id: Model.id, label: Model.label, unit: Model.unit },
      request: { name: domain.view.label, chains: domain.chains,
                 residues: domain.residues.length, model: Model.id, ...options },
      // Which structure this is about. A landscape is a statement about one
      // chain, so loading a second structure must not leave the first one's
      // curve on screen underneath it.
      view: domain.view,
      result: null,
    };
    this.openingCursor = 0;
    this.emit('motion');

    if (Model.id === 'contacts') {
      try {
        const result = new Model(options).run(domain.view.structure, domain.residues);
        this.#finishOpening(result, Math.round(performance.now() - started));
      } catch (problem) {
        this.openingScan.status = 'failed';
        this.openingScan.error = problem.message;
        this.emit('motion');
        throw problem;
      }
      return this.openingScan;
    }

    if (this.openingWorker) this.openingWorker.terminate();
    const worker = new Worker(new URL('./opening-worker.js', import.meta.url), { type: 'module' });
    this.openingWorker = worker;

    return new Promise((resolve, reject) => {
      worker.onmessage = (event) => {
        const { result, error, progress, done } = event.data;
        if (error) {
          worker.terminate();
          this.openingWorker = null;
          this.openingScan.status = 'failed';
          this.openingScan.error = error;
          this.emit('motion');
          reject(new Error(error));
          return;
        }
        if (progress !== undefined) {
          this.openingScan.progress = progress;
          this.openingScan.elapsed = Math.round((performance.now() - started) / 100) / 10;
          this.emit('motion');
          return;
        }
        if (done) {
          worker.terminate();
          this.openingWorker = null;
          this.#finishOpening(result, Math.round(performance.now() - started));
          resolve(this.openingScan);
        }
      };
      worker.onerror = (event) => {
        worker.terminate();
        this.openingWorker = null;
        this.openingScan.status = 'failed';
        this.openingScan.error = event.message || 'the unfolding worker failed to start';
        this.emit('motion');
        reject(new Error(this.openingScan.error));
      };
      const packed = packStructure(domain.view.structure);
      worker.postMessage({
        structure: packed,
        residues: domain.residues,
        model: Model.id,
        options,
      }, packedBuffers(packed));
    });
  }

  #finishOpening(result, elapsed) {
    this.openingScan.status = 'done';
    this.openingScan.progress = 1;
    this.openingScan.result = result;
    this.openingScan.elapsed = elapsed / 1000;
    // Put the cursor on the softest part of the molecule rather than at residue
    // one. That is the answer somebody came for -- which bit gives way first --
    // and it means the viewport is already showing it.
    const softest = result.points.reduce((best, point) => (
      point.score !== null && (best === null || point.score < best.score) ? point : best), null);
    this.openingCursor = softest ? softest.index : 0;
    this.#applyOpeningColors();
    this.emit('motion');
    this.emit('opening-cursor');
  }

  async cancelOpening() {
    if (this.openingWorker) {
      this.openingWorker.terminate();
      this.openingWorker = null;
      if (this.openingScan) this.openingScan.status = 'cancelled';
      this.emit('motion');
    }
  }

  /**
   * Move the cursor along the sequence.
   *
   * Same bargain as the rotor angle: the plot cursor and the viewport are one
   * control. Here dragging it sweeps a free energy through the structure, so
   * everything that opens more easily than the residue under the cursor is
   * coloured as already open, and dragging from left to right melts the
   * molecule in the order it actually comes apart.
   */
  setOpeningCursor(index) {
    const result = this.openingResult();
    if (!result) return;
    const clamped = Math.max(0, Math.min(result.points.length - 1, Math.round(index)));
    if (clamped === this.openingCursor) return;
    this.openingCursor = clamped;
    this.#applyOpeningColors();
    this.emit('opening-cursor');
  }

  /**
   * The finished landscape, but only while it is still about what is on
   * screen. Every reader goes through here rather than touching openingScan
   * directly, so there is one place that knows a curve has gone stale.
   */
  openingResult() {
    const scan = this.openingScan;
    if (!scan || !scan.result) return null;
    const active = this.activeView || this.views[0];
    if (scan.view !== active || !this.views.includes(scan.view)) return null;
    return scan.result;
  }

  /** The point the cursor is on, or null. */
  openingPoint() {
    const result = this.openingResult();
    if (!result || !result.points.length) return null;
    return result.points[this.openingCursor] || null;
  }

  #applyOpeningColors() {
    const scan = this.openingScan;
    const result = this.openingResult();
    if (!result || !scan.view) return;
    const values = new Map();
    for (const point of result.points) values.set(point.residue, point.score);
    const here = result.points[this.openingCursor];
    scan.view.setOpening(values, here ? here.score : null);
    // setOpening repaints the colour buffers but nothing in the view knows
    // about the renderer, so without this the structure keeps the colours it
    // had until some other interaction happens to trigger a frame.
    this.viewer.requestRender();
    // Switch the scene to the landscape the first time there is one. The whole
    // request was to be able to see it, and leaving it behind a menu nobody has
    // been told about would be shipping the computation and not the answer.
    if (scan.view.colorScheme !== 'opening') this.updateSettings({ colorScheme: 'opening' });
  }

  #clearOpeningColors() {
    let had = false;
    for (const view of this.views) {
      if (view.openingValues) had = true;
      view.setOpening(null, null);
    }
    if (had) this.viewer.requestRender();
    if (had && this.settings.colorScheme === 'opening') {
      this.updateSettings({ colorScheme: 'chain' });
    }
  }

  /** The axis the rotor turns about, as the scan measured it, or null. */
  motionAxis() {
    const axis = this.landscape && this.landscape.axis;
    return axis && axis.direction ? axis : null;
  }

  #rotorUnits() {
    const units = [];
    for (const [view, ids] of this.rotor) {
      if (!this.views.includes(view)) continue;
      for (const id of ids) {
        const unit = view.units.get(id);
        if (unit) units.push(unit.group);
      }
    }
    return units;
  }

  /* ------------------------------------------------------------- morphing */

  /**
   * Pair two open structures, work out what moved, and give the slider a path.
   *
   * Three decisions are made here, and each of them used to be the user's to
   * get wrong.
   *
   *   **How the residues are paired.** By sequence alignment where the two
   *   states allow it, by chain and residue number otherwise. Two entries of
   *   one protein out of the PDB rarely agree on numbering -- a construct
   *   offset, a missing loop, a tag -- and pairing those by number pairs almost
   *   nothing and reports a tiny motion, which reads as "it barely moves"
   *   rather than as "these were never compared".
   *
   *   **What holds still.** `options.holdStill` is a selection expression for
   *   the part that is not meant to move, and it is still honoured. Without one
   *   the rigid parts are *found* (`findDomains`) and the largest is held,
   *   because asking somebody looking at 4AKE to type `resi 1-29+68-117+161-214`
   *   is asking them for the answer.
   *
   *   **The path.** Each rigid domain moves along its own screw axis, which is
   *   the motion a hinge makes; a straight line takes every atom through a
   *   chord instead of an arc and compresses the bonds in the middle. Both are
   *   built, so the difference is a measured number (`quality`) rather than a
   *   claim, and `setMorphMethod` switches between them.
   *
   * Nothing is drawn here. The pairing and the decomposition are the expensive
   * half and they are done once; dragging is then arithmetic over buffers that
   * are allocated once too.
   */
  setMorph(fromView, toView, options = {}) {
    // The old signature was (from, to, holdStillExpression) and the agent, the
    // tests and anything saved still use it.
    const opts = typeof options === 'string' ? { holdStill: options } : (options || {});
    this.clearMorph();
    // `only` names the chains to compare, as {from: 'F', to: 'E'}. Two states
    // are sometimes two chains of ONE deposit -- the three catalytic subunits
    // of F1-ATPase are chains D, E and F of 1BMF -- and without this the
    // matching pairs each chain with itself and reports that nothing moves.
    if (!fromView || !toView || fromView === toView) {
      throw new MorphError('a morph needs two different structures');
    }
    const fromS = fromView.structure;
    const toS = toView.structure;

    // 1. Which residue goes with which.
    const want = opts.pairBy || 'auto';
    let chains = null;
    let pairs = null;
    let pairingProblem = '';
    if (want !== 'number') {
      try {
        const matched = opts.only
          ? matchChains(fromS, toS, { only: opts.only })
          // Two deposits of one protein usually hold several crystallographic
          // copies. Comparing all of them superposes one whole asymmetric unit
          // on another and reports how two copies sit in two crystals as though
          // it were the hinge: 22.3 A across both copies of the adenylate
          // kinase dimers against 7.2 for one of them.
          : representativeChains(fromS, matchChains(fromS, toS));
        if (matched && matched.pairs && matched.pairs.length) {
          chains = matched;
          pairs = matched.pairs;
        } else {
          pairingProblem = (matched && matched.note) || 'no chain pair could be aligned';
        }
      } catch (error) {
        pairingProblem = error.message;
      }
      // `pairBy: 'sequence'` was asked for explicitly, so a failure is an answer
      // rather than something to work around quietly.
      if (!pairs && want === 'sequence') throw new MorphError(pairingProblem);
    }

    // 2. What holds still: what was named, or the largest rigid part found.
    const named = this.#heldResidues(fromView, opts.holdStill);
    let pairing = pairStructures(fromS, toS, { pairs });
    let decomposition = null;
    let decompositionProblem = '';
    try {
      decomposition = findDomains(fromS, toS, pairing, opts.domains || {});
    } catch (error) {
      decompositionProblem = error.message;
    }
    let on = named;
    let heldAutomatically = false;
    if (!on && decomposition && decomposition.domains.length) {
      const reference = decomposition.domains.find((d) => d.id === decomposition.reference)
        || decomposition.domains[0];
      if (reference && reference.residues.length >= 3) {
        on = reference.residues;
        heldAutomatically = true;
      }
    }
    // Superposed again on what holds still, because every displacement below is
    // measured in that frame. The decomposition itself is not recomputed: it
    // reads internal distances, which no superposition changes.
    if (on) pairing = pairStructures(fromS, toS, { pairs, on });

    // 3. The path.
    const method = opts.method === 'linear' ? 'linear' : 'screw';
    let transition = null;
    let quality = null;
    let pathProblem = '';
    if (decomposition) {
      try {
        transition = buildTransition(fromS, toS, pairing, decomposition, { method });
        quality = compareMethods(fromS, toS, pairing, decomposition);
      } catch (error) {
        transition = null;
        quality = null;
        pathProblem = error.message;
      }
    }

    this.morph = {
      from: fromView,
      to: toView,
      pairing,
      chains,
      decomposition,
      transition,
      quality,
      // 'screw' only when there is one to follow. A failed decomposition leaves
      // the straight line, which is what this panel has always done, rather
      // than nothing at all.
      method: transition ? method : 'linear',
      holdStill: named ? String(opts.holdStill || '').trim() : '',
      heldAutomatically,
      problems: [pairingProblem, decompositionProblem, pathProblem].filter(Boolean),
      fraction: 0,
      playing: false,
      speed: Number(opts.speed) > 0 ? Number(opts.speed) : 1,
      known: opts.known || null,
      // The coordinates as loaded. Snapshotted once and never written over, so
      // dragging is non-destructive and `clearMorph` really does put the
      // structure back -- the same discipline the rotor scrubber follows.
      base: {
        x: Float32Array.from(fromS.x),
        y: Float32Array.from(fromS.y),
        z: Float32Array.from(fromS.z),
      },
      frame: null,
      strain: strain(fromS, toS, pairing, 0.5),
    };
    this.emit('motion');
    return this.morph;
  }

  /**
   * The residues a `holdStill` expression names, or null for "not named".
   *
   * Pulled out of `setMorph` because the automatic answer and the typed one
   * have to arrive at the same kind of thing: a list of residue indices into
   * the from structure.
   */
  #heldResidues(view, expression) {
    const text = String(expression || '').trim();
    if (!text) return null;
    const mask = compileSelection(text)(view.structure);
    const residues = [];
    const whole = expandToResidues(view.structure, mask);
    view.structure.residues.forEach((res, index) => {
      for (let i = res.start; i <= res.end; i++) {
        if (whole[i]) { residues.push(index); return; }
      }
    });
    if (!residues.length) {
      throw new MorphError(`"${text}" matches nothing in ${view.label}, so there is `
        + 'nothing to hold still. Leave it empty and the rigid parts are found instead.');
    }
    return residues;
  }

  /**
   * Drag to one point on the path.
   *
   * Always computed from the snapshot rather than from wherever the last frame
   * left things, so fifty drag events do not accumulate into fifty applications
   * of the same interpolation.
   */
  setMorphFraction(fraction) {
    const morph = this.morph;
    if (!morph) return;
    const structure = morph.from.structure;
    structure.x.set(morph.base.x);
    structure.y.set(morph.base.y);
    structure.z.set(morph.base.z);
    morph.frame = morph.transition && morph.method === 'screw'
      ? frameAt(morph.transition, fraction, morph.frame)
      : morphInto(structure, morph.to.structure, morph.pairing, fraction, morph.frame);
    structure.x.set(morph.frame.x);
    structure.y.set(morph.frame.y);
    structure.z.set(morph.frame.z);
    morph.fraction = morph.frame.fraction;
    morph.from.build();
    this.viewer.requestRender();
    this.emit('morph', morph.fraction);
  }

  /**
   * Follow the screw axes or the straight line.
   *
   * Both are kept because the comparison is the evidence: "the worst Cα bond is
   * 0.3 Å off at the midpoint, and 2.1 Å off on the straight line" is a
   * statement about the picture that a person can check, and switching between
   * them is how they check it.
   */
  setMorphMethod(method) {
    const morph = this.morph;
    if (!morph) return;
    const wanted = method === 'linear' ? 'linear' : 'screw';
    if (wanted === morph.method) return;
    if (wanted === 'screw' && !morph.transition) return;
    morph.method = wanted;
    if (morph.transition) {
      // From the snapshot, never from where the slider left things. `frameAt`
      // writes into the structure, so a path built while the lid was half shut
      // would take that half-shut lid as its own starting state -- and then
      // fraction 0 is no longer the deposited open state, with nothing on
      // screen looking wrong. Found by `tools/check_shift_ui.mjs`: pair, drag
      // to 50%, switch path, and the lid sat 18 A from where it was deposited.
      const structure = morph.from.structure;
      structure.x.set(morph.base.x);
      structure.y.set(morph.base.y);
      structure.z.set(morph.base.z);
      try {
        morph.transition = buildTransition(structure, morph.to.structure,
          morph.pairing, morph.decomposition, { method: wanted });
      } catch { /* keep the one that works */ }
    }
    morph.frame = null;
    this.setMorphFraction(morph.fraction);
    this.emit('motion');
  }

  /**
   * Run the slider back and forth on its own.
   *
   * A shift is easier to read moving than as two poses, and nobody wants to
   * drag a slider to see it. Ping-pong rather than a sawtooth: a jump from the
   * open state back to the closed one reads as a second, instant motion in the
   * other direction, which is exactly the thing this feature exists not to
   * imply. Driven off the clock rather than off a frame count so the speed is
   * the same on a 60 Hz laptop and a 120 Hz one.
   */
  playMorph(on = true, options = {}) {
    const morph = this.morph;
    if (!morph) return;
    if (options.speed) morph.speed = Math.max(0.1, Math.min(4, Number(options.speed) || 1));
    if (!on) {
      morph.playing = false;
      this.#stopTicking();
      this.emit('motion');
      return;
    }
    if (morph.playing) return;
    morph.playing = true;
    this.emit('motion');

    // Two seconds end to end at speed 1.
    const period = 2000;
    let last = performance.now();
    let direction = morph.fraction >= 1 ? -1 : 1;
    const step = () => {
      const current = this.morph;
      if (!current || !current.playing) return;
      const time = performance.now();
      const advance = ((time - last) / period) * current.speed * direction;
      last = time;
      let next = current.fraction + advance;
      if (next >= 1) { next = 1; direction = -1; }
      if (next <= 0) { next = 0; direction = 1; }
      this.setMorphFraction(next);
      this.#tick(step);
    };
    this.#tick(step);
  }

  /**
   * One animation frame, wherever this is running.
   *
   * The headless UI checks build the real App on a fake DOM that has no
   * `requestAnimationFrame`, and a play loop that only exists in a browser is a
   * play loop no test can press. The fallback is a timer at roughly 60 Hz.
   */
  #tick(step) {
    this.morphTimer = typeof requestAnimationFrame === 'function'
      ? { kind: 'frame', id: requestAnimationFrame(step) }
      : { kind: 'timer', id: setTimeout(step, 16) };
  }

  #stopTicking() {
    const handle = this.morphTimer;
    this.morphTimer = null;
    if (!handle) return;
    if (handle.kind === 'frame' && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(handle.id);
    } else if (handle.kind === 'timer') {
      clearTimeout(handle.id);
    }
  }

  /** Put the structure back where it was loaded. */
  clearMorph() {
    const morph = this.morph;
    if (!morph) return;
    this.playMorph(false);
    const structure = morph.from.structure;
    structure.x.set(morph.base.x);
    structure.y.set(morph.base.y);
    structure.z.set(morph.base.z);
    morph.from.build();
    this.morph = null;
    this.viewer.requestRender();
    this.emit('motion');
  }

  /* ------------------------------------------------------- the other state

     Half of this feature is arithmetic and the other half is the question
     "where is the other state?". A person who opens 4AKE knows they are
     looking at adenylate kinase; they do not know that the closed form was
     deposited in 1992 as 1ANK. Two answers, in this order:

       **The curated table** (`web/data/known-states.json`): twenty proteins
       whose two states are textbook, each checked against the deposited titles
       and the primary literature, with what moves said in one sentence. When
       the open structure is one of these, the answer is a fact rather than a
       search result, and it comes with the chain to compare and the published
       number where there is one.

       **The PDB, by sequence**, for everything else. Every entry of the same
       sequence, ranked; the caller fetches and superposes to find which of
       them is in a *different* state. "There is no other state deposited" is
       one of the answers, and it is said rather than left as an empty list. */

  /** Fetch the curated table once. Failure is quiet: the search still works. */
  async loadKnownStates() {
    if (!this.knownStatesReady) {
      this.knownStatesReady = loadKnownStates(async (url) => {
        const response = await fetch(url);
        if (!response.ok) throw new Error(`${url} returned ${response.status}`);
        return response.json();
      }, KNOWN_STATES_URL).catch(() => null);
    }
    return this.knownStatesReady;
  }

  /** The PDB id a view came from, or '' -- `4ake.cif`, `4AKE`, `1ank` all count. */
  pdbIdOf(view) {
    if (!view) return '';
    const stem = String(view.label || view.structure?.name || '')
      .replace(/\.(cif|pdb|ent|mmcif|gz)$/i, '')
      .trim();
    return normalizeId(stem);
  }

  /** The one-letter sequence of a view's longest protein chain. */
  sequenceOf(view) {
    const structure = view && view.structure;
    if (!structure) return '';
    let best = '';
    for (const chain of structure.chains) {
      if (chain.kind !== Kind.PROTEIN) continue;
      let sequence = '';
      for (let r = chain.residueStart; r <= chain.residueEnd; r++) {
        const res = structure.residues[r];
        if (res.kind === Kind.PROTEIN) sequence += residueLetter(res.name);
      }
      if (sequence.length > best.length) best = sequence;
    }
    return best;
  }

  /**
   * What else this protein has been caught in.
   *
   * `curated` is the table's answer and is trustworthy. `search` is the PDB's,
   * and is a list of entries of the same sequence rather than of states: which
   * of them is a different *state* is not known until one is opened and paired,
   * which is why they are offered rather than chosen between. `note` is the
   * sentence to show when either list is empty.
   */
  async otherStates(view = null, options = {}) {
    const target = view || this.activeView || this.views[0];
    if (!target || !target.structure) throw new MorphError('nothing is open to find a state of');
    await this.loadKnownStates();

    const id = this.pdbIdOf(target);
    const curated = [];
    for (const row of (id ? knownPartners(id) : [])) {
      for (const partner of row.partners) {
        curated.push({
          pdb_id: normalizeId(partner.pdb_id),
          label: partner.label,
          chain: partner.chain || '',
          ligand: partner.ligand || '',
          note: partner.note || '',
          from_chain: row.state.chain || '',
          entry: row.entry,
          mechanism: row.entry.mechanism,
          hold_still: row.entry.hold_still || '',
          published: row.entry.published || null,
          description: describeKnown(row.entry),
          source: 'the curated table',
        });
      }
    }

    let search = [];
    let searched = false;
    let why = '';
    if (options.search !== false && (!curated.length || options.search === true)) {
      const sequence = this.sequenceOf(target);
      if (sequence.length >= 20) {
        try {
          search = await searchPartners(sequence, {
            of: id, limit: Number(options.limit) || 10, metadata: options.metadata !== false,
          });
          searched = true;
        } catch (error) {
          why = error.message;
        }
      } else {
        why = 'this structure has no protein chain long enough to search the PDB with';
      }
    }

    return {
      of: id || target.label,
      curated,
      search: search.filter((hit) => !hit.is_query),
      note: curated.length
        ? describeKnown(curated[0].entry)
        : (searched ? describePartners(search, { of: id }) : why),
      searched,
    };
  }

  /**
   * Open a candidate and pair it with what is already on screen.
   *
   * One press: fetch, load, pair by sequence, find the rigid parts, build the
   * path, and point the Motion tab at it. The state already open is the one the
   * slider starts from, so dragging right goes towards whatever was just
   * fetched -- which is what somebody who pressed "show me the closed state"
   * means by the word "towards".
   */
  async openOtherState(candidate, options = {}) {
    const from = options.from || this.activeView || this.views[0];
    if (!from) throw new MorphError('nothing is open to compare against');
    const id = normalizeId(typeof candidate === 'string' ? candidate : candidate.pdb_id);
    if (!id) throw new MorphError('that candidate has no PDB id');

    const already = this.views.find((view) => view !== from && this.pdbIdOf(view) === id);
    const to = already || await this.fetchStructure(id);
    if (!to) throw new MorphError(`${id} could not be opened`);

    const entry = (candidate && candidate.entry) || null;
    const only = candidate && (candidate.from_chain || candidate.chain)
      ? { from: candidate.from_chain || null, to: candidate.chain || null }
      : null;
    return this.setMorph(from, to, {
      holdStill: options.holdStill ?? (candidate && candidate.hold_still) ?? '',
      known: entry,
      only,
      method: options.method || 'screw',
    });
  }

  /**
   * Turn the rotor to one angle on the curve.
   *
   * This is the whole reason the landscape lives in a 3D editor rather than in
   * a notebook: the plot cursor and the assembly are the same control, so a
   * well at 140 degrees is a shape you can look at rather than a number.
   *
   * The rotation is about the measured axis in world space, which is not any
   * node's local frame -- so each movable chain gets its base pose carried
   * through its parent and back. The bases are snapshotted at zero and never
   * written over, so dragging the scrubber is non-destructive: it is always the
   * same rotation applied to the pose the scan was computed from, never one
   * rotation composed onto the last.
   */
  setRotorAngle(degrees) {
    const units = this.#rotorUnits();
    if (!units.length) { this.rotorAngle = 0; return; }

    if (!this.rotorBase) {
      this.rotorBase = units.map((node) => {
        node.updateMatrix();
        return { node, local: node.matrix.clone() };
      });
      // Nothing is applied yet, so the pose on screen already *is* zero.
      if (!degrees) { this.rotorAngle = 0; return; }
    }

    const axis = this.motionAxis();
    if (!axis) { this.rotorAngle = 0; return; }

    const direction = new THREE.Vector3().fromArray(axis.direction).normalize();
    const point = new THREE.Vector3().fromArray(axis.point);
    const turn = new THREE.Matrix4()
      .makeTranslation(point.x, point.y, point.z)
      .multiply(new THREE.Matrix4().makeRotationAxis(direction, (degrees * Math.PI) / 180))
      .multiply(new THREE.Matrix4().makeTranslation(-point.x, -point.y, -point.z));

    const parentWorld = new THREE.Matrix4();
    const inverse = new THREE.Matrix4();
    const next = new THREE.Matrix4();
    for (const { node, local } of this.rotorBase) {
      if (!node.parent) continue;
      node.parent.updateMatrixWorld(true);
      parentWorld.copy(node.parent.matrixWorld);
      inverse.copy(parentWorld).invert();
      next.copy(inverse).multiply(turn).multiply(parentWorld).multiply(local);
      next.decompose(node.position, node.quaternion, node.scale);
      node.updateMatrixWorld(true);
    }

    this.rotorAngle = degrees;
    this.markers.refresh();
    this.viewer.requestRender();
    this.emit('motion-angle', degrees);
  }

  // ----------------------------------------------------------------- agent
  //
  // The panel's whole job is to show a campaign and send it the occasional
  // sentence. The loop runs on the server: it has the key, the job queue and
  // the GPU, and it keeps running with every tab shut.

  /**
   * Whether this copy is signed in to a hosted deployment, and as whom.
   *
   * Separate from the agent's own status because it is a property of the
   * server rather than of the agent: signing in grows a `cloud` runner that
   * the Design panel can use just as well.
   */
  async loadCloud() {
    await api.ready;
    try {
      const response = await api.get('cloud');
      this.cloud = response.ok ? await response.json() : null;
    } catch {
      this.cloud = null;
    }
    this.emit('cloud');
    return this.cloud;
  }

  /** Hand this server a sign-in copied from the hosted deployment. */
  async cloudSignIn(token) {
    const response = await api.post('cloud/token', { token });
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    this.cloud = detail;
    // The runner list changed: `cloud` appears with the sign-in.
    this.emit('runners', detail.runners || []);
    this.emit('cloud');
    this.emit('design');
    return detail;
  }

  async cloudSignOut() {
    return this.cloudSignIn('');
  }

  /** What the agent is, or why there isn't one here. */
  async loadAgent() {
    await api.ready;
    this.agent.unsupported = '';
    await this.#chooseAgent();
    let payload = null;
    try {
      const response = await this.agentApi.get('agent');
      if (response.ok) payload = await response.json();
    } catch (error) {
      // Same silence as a missing landscape route: an unknown path on API
      // Gateway is rejected before any CORS header is attached, so the browser
      // never sees the status. Anything that is not a usable answer is treated
      // as "no agent here", with the reason worked out below. A failure from
      // the in-page agent is different -- that is a broken deployment, and
      // its message is the useful thing.
      if (this.agentApi.browser) this.agent.unsupported = error.message;
    }
    this.agent.status = payload;
    this.agent.where = payload ? (this.agentApi.browser ? 'browser' : 'server') : '';
    if (!payload && !this.agent.unsupported) {
      this.agent.unsupported = this.#noAgentBecause();
    }
    this.emit('agent');
    return payload;
  }

  /**
   * Which agent drives, decided once and by one rule.
   *
   * If this page is talking to a server that answers `GET agent`, that server
   * has the key, the queue and the GPU, and it drives -- so a laptop behaves
   * exactly as it did before any of this existed, including campaigns that
   * keep running with the tab shut. Otherwise the agent runs in this page.
   *
   * Asked of the network directly rather than through `agentApi`, because
   * this is the question of what `agentApi` should be.
   */
  async #chooseAgent() {
    if (this.browserAgent || this.agentApi.browser) return;
    let server = false;
    try {
      const response = await api.get('agent');
      server = response.ok;
    } catch {
      server = false;
    }
    if (server) {
      this.agentApi = api;
      return;
    }
    const [{ BrowserAgent }, { browserRoutes }] = await Promise.all([
      import('./agent/browser.js'),
      import('./agent/route.js'),
    ]);
    this.browserAgent = new BrowserAgent({
      // Campaigns are keyed by who owns them, so two accounts sharing a
      // browser keep separate sets. Signed out, there is one local owner.
      owner: api.auth.subject() || 'local',
      hosted: api.hosted(),
      onChange: () => { this.refreshCampaign().catch(() => {}); },
      // A sign-in or sign-out changed which keys the agent has, so the key
      // box and the model menu have to be asked again.
      onKeys: () => { this.loadAgent().catch(() => {}); },
    });
    this.agentApi = browserRoutes(this.browserAgent);
  }

  /**
   * Why there is no agent here, in terms of what to do about it.
   *
   * The same three situations as the landscape scans, and the same trap in the
   * middle one: a page served from this machine but pointed at the deployed
   * API by a config.json sitting in the checkout.
   */
  #noAgentBecause() {
    if (api.servedLocally() && api.hosted()) {
      return 'This page is served from your own machine, but web/config.json points it at '
        + 'a deployed API — so the server you are running is never asked. Add ?local=1 to '
        + 'the address to ignore that file.';
    }
    return 'The agent could not start in this page. Reload, and if it keeps happening the '
      + 'deployment is missing agent-tools.json or agent-instructions.md, which both ship '
      + 'with web/.';
  }

  /**
   * Ask the provider whether the configured key and model actually work.
   *
   * The reply carries the list of models this key can use, which the server
   * keeps — so this also fills the model menu. Reloading the agent afterwards
   * is what puts it on screen.
   */
  async checkAgent() {
    const response = await this.agentApi.post('agent/check');
    const detail = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(detail.error || `server returned ${response.status}`);
    await this.loadAgent();
    return detail;
  }

  /** Drive the agent with a different model, from now on. */
  async setAgentModel(name) {
    const status = await this.#agentPost('agent/model', { model: name });
    this.agent.status = status;
    this.emit('agent');
    return status;
  }

  /**
   * How hard the model thinks per turn, from now on.
   *
   * Both agents have taken this for a while -- the route and the setter were
   * there on the server and in the browser -- and the panel had no control to
   * send it with, so the only way to change it was an environment variable and
   * a restart. The status line said `effort medium` the whole time, which read
   * as a setting rather than as a fact nobody could touch.
   */
  async setAgentEffort(effort) {
    const status = await this.#agentPost('agent/effort', { effort });
    this.agent.status = status;
    this.emit('agent');
    return status;
  }

  /**
   * Start a campaign.
   *
   * The scene goes with it when there is one: an agent told "make this turn
   * further" needs to know what "this" is, and `session()` is already the
   * answer to that question. A goal with no scene is equally valid -- the
   * agent fetches its own structures.
   */
  async startCampaign(goal, options = {}) {
    const body = { goal };
    if (options.budget) body.budget = options.budget;
    if (options.autoApprove) body.auto_approve = true;
    // Maps count as a scene. They are not in `views` -- a map has no atoms,
    // which is why it is kept apart -- so testing `views` alone meant that
    // somebody who had loaded a density map and nothing else started a
    // campaign with no scene at all, and the agent was never told the map was
    // there. `sceneStructures()` stays empty in that case, which is right:
    // what travels for a map is its name, not 32 MB of voxels.
    if (options.withScene && (this.views.length || this.maps.length)) {
      body.scene = this.session();
      body.structures = this.sceneStructures();
    }
    const campaign = await this.#agentPost('agent', body);
    this.agent.campaign = campaign;
    this.agent.log = [];
    this.agent.cursor = 0;
    // A different campaign has a different idea of the scene, so the
    // "nothing has changed" comparison starts again.
    this.sceneSent = '';
    this.emit('agent');
    this.#pollAgent();
    return campaign;
  }

  /** Watch a campaign: its state, and its log from the beginning. */
  async openCampaign(id) {
    this.agent.campaign = null;
    this.agent.log = [];
    this.agent.cursor = 0;
    this.agent.error = '';
    this.sceneSent = '';
    this.emit('agent');
    await this.refreshCampaign(id);
    this.#pollAgent();
    // A campaign picked up again should know what is on screen now, not what
    // was on screen when it was last looked at.
    this.#pushScene(true);
    return this.agent.campaign;
  }

  /**
   * Stop watching the open campaign, without touching the campaign.
   *
   * What Bob's "new" button does, and the reason it is not `cancelCampaign`:
   * a campaign keeps running when nobody is looking at it -- in a thread on
   * the server, or as a promise in this page -- and `openCampaign` picks it
   * back up from the list exactly where it got to. Nothing here stops, asks
   * or spends anything.
   */
  detachCampaign() {
    clearInterval(this.agentTimer);
    this.agent.campaign = null;
    this.agent.log = [];
    this.agent.cursor = 0;
    this.agent.error = '';
    this.emit('agent');
    // So the thing just let go of appears in the lists that offer to resume it.
    this.loadAgent().catch(() => {});
  }

  /** Everything that has happened since the cursor. */
  async refreshCampaign(id = null) {
    const campaignId = id || (this.agent.campaign && this.agent.campaign.id);
    if (!campaignId) return null;
    const response = await this.agentApi.get(`agent/${campaignId}?since=${this.agent.cursor}`);
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.error || `server returned ${response.status}`);
    }
    const payload = await response.json();
    const { log = [], ...campaign } = payload;
    // Asked for the open campaign, answered after it was let go of -- "New", or
    // a delete -- and writing it back would reopen what the person just closed.
    if (!id && (!this.agent.campaign || this.agent.campaign.id !== campaignId)) return null;
    this.agent.campaign = campaign;
    for (const event of log) {
      this.agent.log.push(event);
      if (event.seq > this.agent.cursor) this.agent.cursor = event.seq;
    }
    this.emit('agent');
    return campaign;
  }

  /**
   * Tell the open campaign what is on screen now.
   *
   * The handover at the start is a photograph, and the question an agent
   * sitting in the corner of the viewport gets asked most is about the
   * present tense: "what am I looking at?", "is that the complex?". Anything
   * loaded after the campaign began was invisible to it, so it would answer
   * honestly that it did not have the structure -- which reads as the agent
   * being broken rather than as the viewer never having told it.
   *
   * Debounced, because `structures` and `selection` fire in bursts: loading
   * one file emits several, and a scene is worth sending once afterwards.
   * Coordinates go only when `withAtoms` says the set of loaded structures
   * changed, which is the only time there is anything new to write.
   */
  #pushScene(withAtoms) {
    const campaign = this.agent.campaign;
    if (!campaign || !this.agentApi) return;
    this.sceneWanted = this.sceneWanted || { atoms: false };
    this.sceneWanted.atoms = this.sceneWanted.atoms || withAtoms;
    clearTimeout(this.sceneTimer);
    this.sceneTimer = setTimeout(async () => {
      const wanted = this.sceneWanted;
      this.sceneWanted = null;
      const open = this.agent.campaign;
      if (!open) return;
      const scene = this.session();
      // A description identical to the last one sent means nothing the agent
      // could see has changed, so there is nothing to send and no PDB worth
      // serialising. The camera is left out of the comparison: where someone
      // is standing is not something the agent is ever asked about, and
      // including it would make every orbit look like a change.
      const signature = JSON.stringify(
        { structures: scene.structures, maps: scene.maps, selection: scene.selection });
      if (signature === this.sceneSent) return;
      this.sceneSent = signature;
      const body = { scene };
      if (wanted.atoms && this.views.length) body.structures = this.sceneStructures();
      try {
        await this.agentApi.post(`agent/${open.id}/scene`, body);
      } catch {
        // A scene that did not arrive is not worth a message: the next change
        // sends the whole thing again, and nothing the person did has failed.
      }
    }, 400);
  }

  async sendAgentMessage(text) {
    const campaign = this.agent.campaign;
    if (!campaign) throw new Error('no campaign is open');
    await this.#agentPost(`agent/${campaign.id}/message`, { text });
    await this.refreshCampaign();
    this.#pollAgent();
  }

  /** Answer the gate a campaign is parked on. */
  async decideAgent(approve, why = '') {
    const campaign = this.agent.campaign;
    if (!campaign) return;
    await this.#agentPost(`agent/${campaign.id}/decide`, { approve, why });
    await this.refreshCampaign();
    this.#pollAgent();
  }

  /** Let a campaign that ran out of budget carry on. */
  async raiseAgentBudget(extra) {
    const campaign = this.agent.campaign;
    if (!campaign) return;
    await this.#agentPost(`agent/${campaign.id}/decide`, { budget: extra });
    await this.refreshCampaign();
    this.#pollAgent();
  }

  async cancelCampaign() {
    const campaign = this.agent.campaign;
    if (!campaign) return;
    await this.#agentPost(`agent/${campaign.id}/cancel`, {});
    await this.refreshCampaign();
  }

  /**
   * Delete one campaign for good: transcript, notes, workspace and results.
   *
   * Any campaign, not only the open one -- the Earlier list and Bob both offer
   * it on rows nobody has opened -- and at any moment. One that is working, or
   * only says it is, is stopped by the agent and then removed; it used to be
   * refused, and a stalled campaign could never be deleted. If it cannot be
   * deleted the refusal surfaces as `agent.error` with the open campaign
   * untouched. When the one deleted is the one on screen, the panel lets go of it
   * the way "New" does, rather than polling a campaign that is no longer there.
   */
  async deleteCampaign(id) {
    const open = Boolean(this.agent.campaign && this.agent.campaign.id === id);
    // Stopping a working campaign takes a moment, and a poll that asked after it
    // in that moment would meet the 404 of its own delete.
    if (open) clearInterval(this.agentTimer);
    let gone;
    try {
      gone = await this.#agentPost(`agent/${id}/delete`, {});
    } catch (error) {
      if (open) this.#pollAgent();
      throw error;
    }
    if (this.agent.campaign && this.agent.campaign.id === id) {
      this.detachCampaign();
    } else {
      await this.loadAgent().catch(() => {});
    }
    return gone;
  }

  /**
   * The text behind a result or a workspace file.
   *
   * Every failure in here is put on `agent.error` on the way out, which is
   * what Bob draws. Both callers are buttons, and both used to swallow the
   * refusal -- so a result that could not be read looked exactly like a
   * button that was never wired up, and a record saved without a `download`
   * path on it was invisible for as long as it took somebody to press Open.
   */
  async #artifactText(artifact) {
    const name = (artifact && artifact.name) || 'that file';
    this.agent.error = '';
    try {
      const where = (artifact && artifact.download) || this.#addressOf(artifact);
      if (!where) throw new Error(`there is no address for ${name} — reload the page so the `
        + 'campaign is read again.');
      const response = await this.agentApi.get(where);
      if (!response.ok) {
        const detail = await response.json().catch(() => ({}));
        throw new Error(detail.error || `could not read ${name} (${response.status})`);
      }
      return await response.text();
    } catch (error) {
      this.agent.error = error.message;
      this.emit('agent');
      throw error;
    }
  }

  /**
   * Where a record with no address on it lives, worked out from the campaign.
   *
   * The panel is handed the path by `summaryOf`, so this is only for a record
   * that predates it -- Bob's log keeps each artifact exactly as it was
   * written, and the ones written before the path existed are still in there.
   * Looked up in the campaign rather than guessed: a result and a workspace
   * file sit behind different routes, and guessing the wrong one turns a
   * button that would have worked into a 404.
   */
  #addressOf(record) {
    const campaign = this.agent.campaign;
    const name = record && record.name;
    if (!campaign || !name) return '';
    for (const [kind, list] of [['artifacts', campaign.artifacts || []],
                                ['files', campaign.files || []]]) {
      const found = list.find((entry) => (entry && entry.name) === name || entry === name);
      if (found) return found.download || `agent/${campaign.id}/${kind}/${name}`;
    }
    return '';
  }

  /** Load something the agent produced straight into the viewer. */
  async loadArtifact(artifact) {
    const text = await this.#artifactText(artifact);
    try {
      await this.loadText(text, artifact.name);
    } catch (error) {
      // The other half of the same silence: `loadText` refuses when the
      // viewport is already full, and that refusal has to be read somewhere.
      this.agent.error = error.message;
      this.emit('agent');
      throw error;
    }
  }

  /** Save it to disk, which is what the whole campaign was for. */
  async downloadArtifact(artifact) {
    downloadText(artifact.name, await this.#artifactText(artifact));
  }

  async #agentPost(path, body) {
    this.agent.busy = true;
    this.agent.error = '';
    this.emit('agent');
    try {
      const response = await this.agentApi.post(path, body);
      const detail = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(await this.#explain(detail.error || `server returned ${response.status}`));
      }
      return detail;
    } catch (error) {
      this.agent.error = error.message;
      throw error;
    } finally {
      this.agent.busy = false;
      this.emit('agent');
    }
  }

  /**
   * Poll while there is something to see.
   *
   * A campaign that is thinking or running produces events; one that is idle,
   * blocked or finished does not, and polling it would be asking the same
   * question forever. A blocked campaign moves only when this tab does
   * something, so it needs no timer.
   */
  #pollAgent() {
    clearInterval(this.agentTimer);
    // The worker thread is started by the request that just returned, and it
    // sets `thinking` a moment later. Stopping the first time the status reads
    // idle would therefore stop before the turn had begun -- so a quiet status
    // has to be quiet twice running, and only after the campaign has had a
    // few seconds to pick the work up.
    let quiet = 0;
    let polls = 0;
    this.agentTimer = setInterval(async () => {
      const campaign = this.agent.campaign;
      if (!campaign) return clearInterval(this.agentTimer);
      polls += 1;
      try {
        await this.refreshCampaign();
      } catch {
        // A poll that fails is not worth a message: the next one usually
        // works, and the panel is already showing the last good state.
        return;
      }
      const status = this.agent.campaign && this.agent.campaign.status;
      const live = status === 'thinking' || status === 'running';
      quiet = live ? 0 : quiet + 1;
      if (quiet >= 2 && polls >= 4) clearInterval(this.agentTimer);
    }, 1500);
  }

  // ---------------------------------------------------------------- output

  exportPDB() {
    if (!this.views.length) return;
    const entries = this.views.map((view) => ({
      structure: view.structure,
      chainMatrices: view.chainMatrices(),
    }));
    const title = this.views.map((v) => v.structure.name).join(' + ').slice(0, 60);
    downloadText('proteincad-scene.pdb', writePDB(entries, { title }));
  }

  snapshot() {
    const data = this.viewer.screenshot(2);
    const a = document.createElement('a');
    a.href = data;
    a.download = 'proteincad.png';
    a.click();
  }

  /**
   * The scene as coordinates: one PDB per loaded structure, named as the scene
   * names it, written where the user left it.
   *
   * `session()` describes the scene; this hands it over. An agent told "there
   * is a C3 ring called X on screen" and given no way to open X can only ask
   * the user to go and find the file, which is not an answer.
   */
  sceneStructures() {
    return this.views.map((view) => ({
      name: view.structure.name,
      pdb: writePDB([{ structure: view.structure, chainMatrices: view.chainMatrices() }],
                    { title: view.structure.title || view.structure.name }),
    }));
  }

  /** Everything a backend would need to know about the current scene. */
  session() {
    return {
      structures: this.views.map((view) => ({
        ...view.structure.summary(),
        representation: view.representation,
        colorScheme: view.colorScheme,
        visible: view.visible,
        transform: Array.from(view.group.matrixWorld.elements),
        chainTransforms: view.chainMatrices(),
      })),
      // Described rather than handed over: a map is 32 MB of binary where a
      // structure is 300 KB of text, so what travels is its name. The agent
      // opens it by that name with `open_map`, which fetches the same file
      // server-side into its own workspace and reports what is in it.
      maps: this.maps.map((view) => ({
        name: view.map.name,
        title: view.map.title || '',
        resolution: view.map.resolution || null,
        contour: view.map.recommended ?? null,
        shown_at: view.level,
        describe: view.map.describe(),
        open_with: /^EMD-\d+$/i.test(view.map.name)
          ? `open_map with emdb_id ${view.map.name}` : 'open_map',
      })),
      selection: [...this.selection].map(([view, mask]) => ({
        structure: view.structure.name,
        ...describeSelection(view.structure, mask),
        firstResidue: undefined,
      })),
      camera: {
        position: this.viewer.camera.position.toArray(),
        target: this.viewer.controls.target.toArray(),
      },
    };
  }

  // ------------------------------------------------------------ interaction

  #bindPointer() {
    const canvas = this.viewer.renderer.domElement;
    let down = null;

    canvas.addEventListener('pointerdown', (event) => {
      down = { x: event.clientX, y: event.clientY, time: performance.now(), button: event.button };
    });

    canvas.addEventListener('pointerup', (event) => {
      if (!down || event.button !== 0 || this.gizmo.dragging) { down = null; return; }
      const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y);
      const elapsed = performance.now() - down.time;
      down = null;
      if (moved > 5 || elapsed > 600) return;
      this.#handleClick(event);
    });

    let hoverPending = false;
    const hover = throttle(async (event) => {
      if (!this.settings.hoverPick || this.gizmo.dragging || down || hoverPending) return;
      // Never pick while the camera is moving: the pick pass fences on the GPU
      // and has to wait for every queued frame, which is what made zooming and
      // orbiting stutter on large structures.
      if (this.viewer.cameraBusy()) { this.markers.setHover(null); return; }
      hoverPending = true;
      try {
        this.#setHover(await this.viewer.pickAsync(event.clientX, event.clientY));
      } finally {
        hoverPending = false;
      }
    }, 70);
    canvas.addEventListener('pointermove', hover);
    canvas.addEventListener('pointerleave', () => this.#setHover(null));

    canvas.addEventListener('dblclick', (event) => {
      const hit = this.viewer.pick(event.clientX, event.clientY);
      if (!hit) return this.frameAll();
      const view = this.slots.get(hit.slot);
      if (!view) return;
      const chainIndex = view.structure.residueOfAtom(hit.atomIndex).chainIndex;
      const box = view.box(chainIndex).expandByScalar(2);
      return this.viewer.frame(box, true);
    });
  }

  #setHover(hit) {
    const view = hit ? this.slots.get(hit.slot) : null;
    if (!view) {
      if (this.hovered) { this.hovered = null; this.markers.setHover(null); this.emit('hover', null); }
      return;
    }
    const same = this.hovered && this.hovered.view === view && this.hovered.atomIndex === hit.atomIndex;
    this.hovered = { view, atomIndex: hit.atomIndex };
    if (!same) {
      const position = view.atomWorldPosition(hit.atomIndex);
      this.markers.setHover(position, Math.max(0.5, view.structure.atomRadius(hit.atomIndex) * 0.75));
      this.emit('hover', this.hovered);
    }
  }

  #handleClick(event) {
    const hit = this.viewer.pick(event.clientX, event.clientY);
    if (!hit) {
      if (!event.shiftKey) this.clearSelection();
      if (this.mode === 'measure') this.markers.cancelPending();
      return;
    }
    const view = this.slots.get(hit.slot);
    if (!view) return;
    this.setActiveView(view);

    if (this.mode === 'measure') {
      this.markers.addPoint(view, hit.atomIndex);
      return;
    }

    if (this.mode === 'hotspot') {
      this.toggleHotspot(view, view.structure.residueOfAtom(hit.atomIndex).index);
      return;
    }

    const structure = view.structure;
    const residue = structure.residueOfAtom(hit.atomIndex);
    let mask;
    if (event.altKey) {
      mask = maskForChain(structure, residue.chainIndex);
    } else if (event.metaKey || event.ctrlKey) {
      mask = new Uint8Array(structure.atomCount);
      mask[hit.atomIndex] = 1;
    } else {
      mask = maskForResidue(structure, residue);
    }
    this.selectAtoms(view, mask, event.shiftKey ? 'toggle' : 'replace');
  }

  /** Text for the status bar. */
  hoverLabel() {
    if (!this.hovered) return '';
    const { view, atomIndex } = this.hovered;
    const s = view.structure;
    const residue = s.residueOfAtom(atomIndex);
    const bits = [
      s.name,
      s.atomLabel(atomIndex),
      `${s.x[atomIndex].toFixed(1)} ${s.y[atomIndex].toFixed(1)} ${s.z[atomIndex].toFixed(1)}`,
    ];
    if (residue.kind === Kind.PROTEIN || residue.kind === Kind.NUCLEIC) {
      bits.push(`B=${s.bFactor[atomIndex].toFixed(1)}`);
    }
    return bits.join('   ·   ');
  }

  counts() {
    let atoms = 0, residues = 0, nucleotides = 0, chains = 0;
    for (const view of this.views) {
      const polymer = view.structure.polymerCounts();
      atoms += view.structure.atomCount;
      residues += polymer.protein;
      nucleotides += polymer.nucleic;
      chains += view.structure.chainCount;
    }
    return { structures: this.views.length, maps: this.maps.length, atoms, residues, nucleotides, chains };
  }
}

function readFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error('could not be read'));
    reader.readAsText(file);
  });
}

/** "9IJM" -> "9IJM (2)", avoiding labels already in use. */
function nextCopyLabel(views, view) {
  const base = view.label.replace(/\s*\(\d+\)$/, '').replace(/\s+\d+\/\d+$/, '');
  const used = new Set(views.map((v) => v.label));
  for (let n = 2; n < 1000; n++) {
    const candidate = `${base} (${n})`;
    if (!used.has(candidate)) return candidate;
  }
  return base;
}

function isDescendant(node, ancestor) {
  let current = node;
  while (current) {
    if (current === ancestor) return true;
    current = current.parent;
  }
  return false;
}

/** A Component as the plain typed arrays a worker can be handed. */
function flatten(component) {
  return {
    name: component.name,
    chains: component.chains,
    x: component.x,
    y: component.y,
    z: component.z,
    radii: component.radii,
  };
}
