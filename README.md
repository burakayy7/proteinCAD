# proteinCAD

A 3D viewer and editor for protein structures, with a design pipeline attached:
pick a place on a structure, have a model build a protein there, give it a
sequence, check that it folds and what it binds, and measure how it moves — by
hand, or by asking an agent to.

```
python3 -m proteincad
```

That serves the app at <http://127.0.0.1:8080/> and opens a browser. There is
nothing to install: no npm, no build step, no Python dependencies.

[docs/status.md](docs/status.md) is the short answer to *what can this do today*:
every engine, stage and tool, and whether it has actually run.

Try `?load=7CGO` for the 219-chain *Salmonella* flagellar motor–hook complex,
`?load=4HHB` for haemoglobin with its haems, or `?load=1BNA` for B-DNA.

## What it does

**Loading.** Drop a `.pdb` or `.cif` file anywhere on the window, type an id
into the box, or use `?load=4HHB` in the URL. The box takes either databank: a
four-character token is a PDB id, and `EMD-25575` is a cryo-EM density map from
EMDB — see [Density maps](#density-maps). Everything is cached under
`data/cache/` so the second visit works offline. Several structures can be open
at once; each keeps its own coordinates.

**Representations.** Cartoon, backbone trace, ball & stick, sticks, spacefill
and molecular surface — press `1`–`6`, or set one per structure in the tree.
Colour by chain, **protein/component**, structure, secondary structure, element,
residue type, hydrophobicity, B-factor/pLDDT or molecule type.

**Components.** An assembly is usually a handful of proteins in many copies, so
the inspector lists the distinct molecules rather than the chains — for 7CGO,
`Flagellar hook protein FlgE ×33`, `Flagellar M-ring protein ×57` and so on.
Clicking one selects every copy; colouring by protein/component paints each one
a single colour, which is what makes a 219-chain motor readable. The names come
from mmCIF `_entity` descriptions or PDB `COMPND` records, and fall back to
sequence identity so predicted models and design output group correctly too.

**Selecting.** Click a residue, alt-click a chain, cmd-click a single atom,
shift-click to add. Or write it out:

```
chain A and resi 10-40
protein and not water
byres (within 4.5 of resn HEM)
ss h and b > 70
```

The inspector shows what is selected, the sequence of the chain it belongs to
(coloured by secondary structure, click a letter to jump to a residue), and the
usual actions — focus, isolate, hide, invert.

**Editing.** Whatever you loaded or clicked last is the *active* structure —
marked in the tree — and the tools act on that, so several structures can be
moved independently. Set the target to `Structure` or `Chain`, then press `G` to
move or `T` to rotate (`Shift+G` forces whole-structure). Every tree row has a
✥ handle that grabs that structure or chain directly, and a ⧉ that duplicates
it. Positions and rotations can also be typed in.

A chain takes its ligands and waters with it. `Export` writes a PDB with all
transforms applied, so whatever you assembled on screen is what lands in the
file.

**Assembling.** `Ring of N about <axis>` repeats the active structure evenly
around an axis, keeping the original where it is — place one stator against the
rotor, then array eleven of them. Duplicates share the parsed structure, so
copies cost geometry only.

**Designing.** Pick residues on a target, get a new backbone built against them by
one of five models, then give that backbone a sequence and check it folds back to
the shape. See [Building new structures](#building-new-structures) below.

**Predicting a complex.** Boltz-1, over a design with its target, anything on
screen, or chains you type: protein, DNA, RNA and small molecules, with a
confidence for every interface. The one check here that looks at whether two
things go together. See [docs/boltz.md](docs/boltz.md).

**Docking.** Proteins you already have, fitted into a ring, a cage, a sheet, onto an
axle, or against each other. RPXDock, on this machine, with no GPU; the best one then
goes on to a sequence for the interface it made. See [docs/rpxdock.md](docs/rpxdock.md).

**Sequencing around a ligand.** LigandMPNN chooses the amino acids for a backbone
with the ligands, ions and nucleic acid around it in view, which ProteinMPNN
cannot. It is stage two's other designer: `sequencer` left alone means it where
the structure holds something to see and the machine has it, and it runs on a Mac
with no GPU. See [docs/ligandmpnn.md](docs/ligandmpnn.md).

**Engines that are written and have not run.** Four more were wired on 26 December and
have never run on any hardware: ProDiT (a sixth backbone engine: sequence and shape
together, aimed at a function), DynamicMPNN (a sequence for two conformations at once),
Boltz-2 (templates, and a binding affinity for one small molecule) and BioEmu-2 (an
ensemble from a sequence). Asking for one that is not installed says what is missing
rather than using another. [docs/status.md](docs/status.md) has each one's state;
[prodit](docs/prodit.md), [dynamicmpnn](docs/dynamicmpnn.md), [boltz](docs/boltz.md) and
[bioemu2](docs/bioemu2.md) say what was read and what was never seen.

**Scoring a site.** Whether the pocket is a pocket. PLACER rebuilds the side
chains around a residue you pick — or the pose of a ligand already in the file —
fifty times over, and the spread of that ensemble is the number. It is the only
check here on a side chain, it needs no GPU, and it runs on anything
on screen. See [Stage three](#stage-three-is-the-site-a-site) below.

**Turning.** For an assembly built of a rotor and an axle, the Motion tab turns
one against the other through a whole revolution and plots what the interface
does — and reads the curve's derivatives off it: torque, step size, work per
step, stiffness, and along the axis a force and a travel. See
[Rotational landscapes](#rotational-landscapes) below.

**Bending.** Where a structure hinges, and whether a joint you built is
prismatic, revolute or neither. An elastic network over the Cα atoms, seconds to
run. Reachable through the agent rather than a panel — see
[Where it bends](#where-it-bends) below.

**Switching.** For a latch caged against a core and a key peptide meant to
displace it: whether the latch is caged, whether it can open, and whether the
key competes for the same groove. And for any two-state design, whether one
sequence reaches *both* states. Through the agent — see
[Two binders, one site](#two-binders-one-site) below.

**Watching it move.** Load a closed state and an open one, say which part should
hold still, and drag a slider between them. The Motion tab's third landscape —
see [Dragging between two states](#dragging-between-two-states).

**Known shifts.** Two deposited structures of one protein, paired by sequence rather than
by residue number, give the hinge: the rigid parts, the axis and the angle. A slider with a
Play button animates it. See [docs/conformational-shift.md](docs/conformational-shift.md).

**Mutating a residue.** The Mutate panel puts one side chain on the backbone as it is, free
and at once, and says whether it fits. Whether the backbone gives is a prediction pair on a
GPU. Neither is a change in stability. See [docs/point-mutation.md](docs/point-mutation.md).

**Checking geometry.** `stereochemistry` measures strain, overlaps and buried polar atoms,
and adds the clashscore and the Ramachandran, rotamer and C-beta outliers where the
Richardson lab's programs are installed. Local only, and never a verdict that a design is
clean. See [docs/molprobity.md](docs/molprobity.md).

**Asking for it.** The Agent tab takes the goal instead of the clicks: it
researches, crops, builds a job, runs it, fold-checks what came back, scans the
landscape and hands you a PDB. It drives the same API the panels do, anything
that costs money stops for your approval, and a campaign is a record rather than
a conversation. **Bob**, in the corner of the viewport, is the same agent as
somebody to talk to. It needs an OpenAI or Anthropic key, and it runs both here
and on the website; see [The design agent](#the-design-agent) below.

**Measuring.** Press `M` and click two atoms. Distances follow the geometry when
chains are moved.

Press `?` in the app for the full key list.

## Layout

```
proteincad/          Python: server, API, config, job queue, design runners
  emdb.py            fetch and cache EMDB density maps; the bytes pass through
                     untouched, because the browser owns the only CCP4 reader
  landscape.py       rotational landscapes: symmetry axis, scoring backends,
                     what the curve says. Also the subprocess that runs a scan
  scans.py           where scans are kept: hashed so one is never run twice,
                     resumable so a fine one can be stopped
  colab_worker.py    standalone GPU-side worker (Colab, EC2, anywhere). Every
                     model lives here: the backbone engines (five that have run,
                     ProDiT that has not), ProteinMPNN, LigandMPNN, DynamicMPNN,
                     ESMFold, Boltz-1 and -2, PLACER, RPXDock and BioEmu, each one's
                     option catalogue next to the code that turns it into a run
  ec2.py             starting and stopping an on-demand GPU, from the app
  agent.py           the design agent: a campaign on disk, and a loop that
                     takes one step at a time. Resumable, budgeted, gated
  agent_tools.py     what the agent can do, and the schemas it says it with.
                     Every tool is a wrapper around a door that already
                     existed, so it cannot ask for a job a person could not
  skills.py          the playbooks the agent is handed: matching a goal to them,
                     and the index. web/src/agent/skills.js is the page's copy
  compaction.py      folding a long conversation: one line per old tool call, no
                     model call. web/src/agent/compaction.js is the page's copy
  mcp.py             the agent's tools and playbooks over MCP, for Claude Code and
                     Desktop. Local only (.mcp.json, ./proteincad-mcp)
  mutate.py, mutations.py, shift.py
                     point mutation: a side chain on a fixed backbone, the
                     mutant's sequence, and what moved against sampling noise
  stereo.py, geometry.py
                     the stereochemistry backends: clashscore (reduce, probe) and
                     Ramachandran, rotamer, C-beta, RMSZ (cctbx)
  assay_bridge.py    relax and energy, through the sibling simulations repository
  llm.py             the model provider, over the Responses API. Standard
                     library only; the key never leaves this side
  headless.py        the viewer's own core, run in node (see tools/agent_core.mjs)
  cloud_api.py       the same API as a Lambda, behind Cognito and a queue
  cognito.py         the sign-in a local copy borrows the hosted GPU with
  sqs_worker.py      the GPU side of that: drain the queue, fetch the weights
                     it needs, run a container, then turn the machine off
notebooks/           Colab notebook that runs the worker
docs/status.md       what works, what has run, and what has not
docs/ai-agent.md     the design agent: setting up a key, what it can do,
                     where a campaign lives, and what is deliberately not
                     there yet
docs/placer.md       stage three: scoring a site with PLACER, how to read a
                     prmsd, and the two things it will not do
docs/rfdiffusion3.md the fifth engine: how it is wired, what upstream do not
                     say, and what has and has not been verified
docs/rfdiffusion-aa.md  the fourth: designing around a ligand
docs/boltz.md        predicting a complex, and the other fold check; Boltz-2
docs/boltz2-plan.md  the reasoning behind Boltz-2, and the three places it was wrong
docs/prodit.md       the sixth engine: sequence and shape together, not run
docs/dynamicmpnn.md  a sequence for two conformations at once, not run
docs/bioemu2.md      an ensemble instead of a structure, not run
docs/ligandmpnn.md   choosing amino acids with the ligand in view
docs/conformational-shift.md  two deposited states: the hinge, the axis, the angle
docs/point-mutation.md  one residue: a model that fits, a prediction that moves
docs/molprobity.md   the clashscore and the rest of MolProbity, and where each stops
docs/relax.md        relax and energy, through the simulations repository
docs/guiding-potentials.md  steering a diffusion run toward a geometry
docs/skills-and-mcp.md  the agent's playbooks and its MCP server
docs/whats-possible.md  what the agent can do, where, and what it costs in tokens
docs/prompting-bob.md  eight prompt rules from 26 campaigns
docs/noncommercial.md  every licence block, for a non-commercial use
docs/rpxdock.md      docking, and what RPXDock does not say about itself
docs/boot-modes.md   the two ways the hosted machine boots, and going back
docs/rosetta-backend.md  scoring a landscape in kcal/mol
report/              the October agent campaigns, compiled. A dated record
deploy/aws/          two ways to deploy, and one kept for its reasoning:
  README.md            a GPU box your own copy starts and stops
  SERVERLESS-DEPLOY.md sign-in, quotas, queue — the one to deploy
  go-live.sh           deploy -> config.json -> push, in that order
  status.sh            what is actually deployed, read-only
  boot-mode.sh         which image a machine boots, and back
  PUBLIC-DEPLOY.md     superseded: an always-on box with no auth
  cdk/                 all of it as code
  worker/              the container the model runs in, and the two
                       CodeBuilds that make it and its weights
web/
  index.html         the shell
  skills/            the agent's playbooks: one folder and one SKILL.md each,
                     and index.json, which tools/export_skills.py writes
  config.example.json where the API is, on a hosted copy. Absent by default
  src/
    core/            structure model, density map model, selection language
    core/morph.js         pairing two states, and comparing them
    core/modes.js         the elastic network: where a structure hinges
    core/landscape.js     the geometric scan, in the browser. Mirrors
                     proteincad/landscape.py; a committed fixture holds them
                     to the same curve
    landscape-worker.js   runs it off the main thread
    io/              PDB and mmCIF readers, PDB writer, streaming CCP4 reader
    io/emdb.js       recognising an EMDB id, and reading EBI's entry document
    design/          job specs: cropping, contigs, volume-to-length
    render/          three.js: viewer, representations, picking, volume
    render/isosurface.js  surface nets, shared by the molecular surface and
                     the density map -- they contour the same kind of field
    ui/              panels, tree, inspector, design, motion, agent, Bob
    agent/           the agent as it runs in the page: the loop, the tools,
                     the store, the key. core.js is shared with the server's
    ui/plot.js       the landscape curve and its scrubber, as inline SVG
    api.js           where the server is; the only place a token is attached
    auth.js          Cognito sign-in, when a deployment asks for one
  vendor/            three.js, checked in — no package manager involved
tools/preview_hosted.py  the hosted deployment, on your laptop: the real
                     Lambda code and the real worker against stand-in AWS,
                     so the sign-in buttons, the GPU panel and the model
                     downloads are all clickable with no AWS account
tools/agent_core.mjs the viewer's core as a subprocess: the agent's structure
                     parsing, selections, crops and spec building are the
                     browser's own code, run in node rather than ported
tools/check*.mjs, check*.py   the tests; see [Tests](#tests)
tools/export_agent_tools.py   regenerates web/agent-tools.json
tools/push-adumbra.sh  check web/ is still subpath-portable, then vendor it
                     into the Adumbra website
data/samples/        a small structure to start from
```

Two rules keep this navigable:

1. **`web/src/core/` and `web/src/io/` never import three.js.** They are the
   parts a Python backend will mirror, and they run in plain node — which is why
   `node tools/check.mjs` can test the parsers, secondary-structure assignment,
   bond perception, the selection language and the PDB writer without a browser.
   They never import `api.js` either: where a deployment lives is not their
   business.

2. **The UI never touches three.js.** Panels read from `App` and call its
   methods; `App` owns the scene. Adding a panel means adding a file under
   `ui/`, not threading state through the renderer.

## How the rendering works

Atoms live in flat typed arrays (`Float32Array` for coordinates, `Uint8Array`
for elements); residues and chains are plain objects, since there are far fewer
of them and the code that walks them stays readable.

Each structure becomes a small object graph:

```
group           the structure          (movable)
  unit          one chain id and its ligands and waters   (movable)
    chain       one run of residues    (hideable)
      mesh      geometry
```

Hiding a chain is a flag. Moving a subunit writes a transform. Neither rebuilds
geometry. Colouring does not either: every vertex records which atom it came
from, so recolouring or highlighting a selection is one pass over a buffer.

The cartoon is a single sweep routine — a superellipse cross-section whose
width, thickness and squareness vary along the chain, which yields helices,
strands with arrowheads and loops without any per-type geometry code. Surfaces
are a Gaussian density contoured with surface nets. Picking renders one pixel
with each mesh's identity encoded as colour, so it costs the same whatever is on
screen.

Measured on this machine, on the 335,722-atom, 219-chain flagellar motor–hook
complex (7CGO):

| | |
|---|---|
| parse mmCIF | 0.35 s |
| secondary structure (DSSP) | 0.24 s |
| load, build cartoon, first frame | 1.2 s |
| render | 0.6 ms/frame |
| surface, all 219 chains | 1.2 s, 1.8M triangles |
| pick an atom | 2–5 ms |

## Building new structures

The Design tab turns what is on screen into a job for a protein design model.
The viewer's real contribution is the job spec — which residues to build
against, how much target to send, how big the new chain should be. Doing that by
hand means counting residue ranges and trimming PDB files; doing it by pointing
at the screen is the whole reason to have a 3D editor.

1. **Pick a site.** `Pick site`, then click residues on the target. They mark up
   in orange. These become the model's hotspot residues — the patch the new
   structure has to engage.
2. **Draw the shape.** Place a cylinder, box or sphere where the new structure
   should go. It appears just outside the picked patch, pointing away from the
   target, and the handle moves and resizes it. The panel reads out its volume
   and the chain length that implies (~133 Å³ per residue, from protein
   density). `Use as length` feeds that into the run.
3. **Check the spec.** `Preview spec` shows exactly what would be sent: the
   cropped target, the hotspots, the contig string, the length range. The crop
   is the polymer within a chosen radius of the site, collapsed to one span per
   chain — which is what keeps a 45,000-residue assembly down to something a GPU
   can hold.
4. **Run it.** The job is queued server-side and polled, because these take
   minutes to hours. Finished designs load back into the scene already
   positioned against the target, and are ordinary structures from then on —
   movable, colourable, exportable.
5. **Take one further.** Press `sequence` on a finished design. That runs the
   second stage below and comes back with a protein rather than a shape.

### All six RFdiffusion protocols, not just binder design

RFdiffusion is one script with about sixty configuration keys, and every
protocol in its documentation is that same script with different keys set. So
the panel offers the keys rather than implementing five pipelines. `make` picks
the protocol:

| protocol | what it does | needs |
| --- | --- | --- |
| Binder | a new chain against the residues you picked | a site |
| Motif scaffolding | keeps those residues exactly and builds a protein around them | a site |
| Unconditional | samples a protein of a given length from nothing | nothing |
| Symmetric oligomer | a symmetric assembly, `c4`, `d2`, tetrahedral… | nothing |
| Partial diffusion | variations on a structure you already have | a structure |
| Fold conditioned | conditions on secondary structure and adjacency | scaffold files |

Each one changes what the scene has to provide, which contig gets generated, and
which settings are worth showing. It also carries its own recommended settings —
switching to symmetric oligomer brings the oligomer contact potential with it —
and switching away takes them back, unless you changed them yourself.

**Contigs are editable.** The generated string is shown under the box and is
what almost every run uses, but `Edit auto` copies it in so it can be changed,
and `Auto` puts it back. That is the only way to express a motif, an inpainted
span, or a chain break that nothing can infer from a click.

**Advanced** is generated from a catalogue, not written out by hand: every key
in RFdiffusion's `base.yaml` that a person can meaningfully set, grouped, with
what it does on hover. Empty means *unset* — RFdiffusion's own default — which
is why booleans are `— / on / off` rather than a tickbox: a tickbox cannot tell
"I want recentring off" from "I never touched it", and those send different
commands. `Show all` reveals the settings the current protocol does not normally
use. `overrides` passes anything else straight through, so a key this build has
never heard of is still reachable.

The catalogue lives in one place — `RFDIFFUSION_OPTIONS` in `colab_worker.py`,
next to the code that turns it into a command line — and is served to the
browser over `/api/design/options`. The panel and the command line therefore
cannot disagree about a name, and adding a capability is one table entry rather
than three edits in two languages. `tools/check_server.py` checks the table
against `base.yaml` in both directions, so a key RFdiffusion adds or removes
shows up as a failing test rather than as a run that dies after loading a model.

Each finished job carries a `Command` button with the exact `run_inference.py`
line it ran. With this much settable, that is the only way to tell a setting
that was applied from one an endpoint running older code never heard of.

**Weights follow the protocol.** RFdiffusion picks its own checkpoint from the
job — hotspots select the complex model, inpainting selects `InpaintSeq`, fold
conditioning selects the `Fold` models — and picking one that is not on disk is
a crash a minute into the run. `setup` fetches the two a binder run chooses
between; the worker works out what any other job needs and downloads that one
(484 MB) before starting. `setup --weights all` fetches all eight up front.

### Five engines, and `with` picks between them

RFdiffusion is one way to draw a backbone. **ESM3-open** is another,
**Proteina-Complexa** a third, **RFdiffusionAA** a fourth and **RFdiffusion3** a
fifth; none of them
works like RFdiffusion, which is why each is an *engine* rather than a seventh
protocol. `with` picks the engine; `make` then offers that engine's protocols.

Proteina-Complexa is the only one here trained on interfaces rather than on
single proteins: NVIDIA's flow-matching binder designer, which emits the
sequence and every atom in one pass against a target you pick. It has three
protocols — a protein target, a small-molecule target, and all-atom active-site
scaffolding — each with its own checkpoint pair.

Two honest limits. It needs an **Ampere** GPU or newer, so the cheapest machine
on offer (a Turing `g4dn`) cannot run it at all and says so before a job starts;
the card is chosen at the Start button. And its published hit rates came from a
test-time search scored by an AlphaFold2 reward, which this deployment does not
ship — so the search algorithms are **refused by name** rather than quietly
downgraded to the single pass it can really run. Weights are under the
[NVIDIA Open Model License][nv-licence], which permits commercial use, and
download anonymously from NGC with no account. It has not produced a design on the
hosted machine yet.

[nv-licence]: https://huggingface.co/nvidia/NV-Proteina-Complexa-Protein-Target-160M-v1

**RFdiffusionAA** was the first engine here to condition on something that is
not a protein. It draws a chain around a ligand that is already in the
coordinates — a cofactor, a nucleotide, a metal ion — with that ligand's own
atoms present at every denoising step rather than approximated by the residues
near them. Two protocols: a ligand binder, and a ligand binder that keeps a
protein motif you picked.

It is the engine that closes a real gap. Until it was here a design could be
*aimed* at a pocket but never at the thing in it — `include ligands` decided
whether a cofactor's atoms survived the crop, and then nothing looked at them,
so a calcium site could be described, measured and scored but not designed.

Three limits, all enforced rather than documented. The sequence it returns is a
**placeholder** — upstream say so — so stage two is not optional, and the
sequence step is LigandMPNN where the machine has it, which sees the ligand, and
ProteinMPNN, which does not, where it does not; the design says which ran. It has **no symmetric protocol**, because the
model takes one protein chain and one ligand. And the ligand is matched by
residue *name* across the whole file, with every copy of that name taken as one
molecule — so exactly one copy is chosen, which is recorded, and an ambiguous
file is refused rather than guessed at. Weights are BSD (University of
Washington), 1.3 GB, and the licence covers them as well as the code.
[docs/rfdiffusion-aa.md](docs/rfdiffusion-aa.md) is the full write-up. It has not
produced a design on the hosted machine yet; RFdiffusion3 covers most of the same
ground and has.

**RFdiffusion3** is the broadest engine here. It is all-atom — side chains
included — and takes its conditions **per atom**: touch this hydroxyl, bury this
carbonyl, present the tips of these four residues and choose where in the
sequence they go. Eleven protocols on one checkpoint: protein binder, ligand or
ion binder, active site, indexed motif, unconditional, symmetric, **ring around
an axle**, DNA or RNA binder, cyclic peptide, partial diffusion and
fixed-backbone redesign.

The one worth knowing about is the ring. It builds a Cn or Dn assembly directly
around a protein that is not part of the symmetry, about that protein's own
measured axis — which is a rotor on an axle, and nothing else here can make one
except by designing the two apart and hoping.

It is also the only backbone engine a Mac can run: `python3
proteincad/colab_worker.py setup --only rfd3` and an `rfd3` runner appears, free
and needing no account. Two things to hold onto. **A symmetric length is one
subunit**, the opposite of RFdiffusion's. And residues carried over from the
input are held through the sequence step, so an active site survives it; the
step is LigandMPNN where the structure holds a ligand and the machine has it,
because ProteinMPNN cannot see one.
[docs/rfdiffusion3.md](docs/rfdiffusion3.md) is the write-up and
[web/rfd3-guide.md](web/rfd3-guide.md) the manual. On the hosted T4 its `motif`
protocol has run; the other ten have run only on a Mac so far.

RFdiffusion denoises coordinates out of noise and returns a shape with every
residue set to glycine. ESM3 is a masked generative model over five *tracks* of
the same protein — sequence, structure, secondary structure, solvent
accessibility, function — any of which may be partly given and partly masked.
It fills in what is masked, one track at a time, conditioning each pass on
everything decoded so far. Which tracks you fill in *is* the protocol:

| protocol | given | produced | needs |
| --- | --- | --- | --- |
| De novo | nothing but a length | sequence and structure | nothing |
| Motif scaffolding | the picked residues, shape and identity | the rest of a protein around them | a site |
| Inverse folding | a backbone | a sequence that should fold to it | a structure |
| Structure prediction | a sequence | the structure it folds to | a sequence |
| Partial resample | a protein, partly re-masked | variations on it | a structure |

Because it writes the sequence and the structure on one pass, an ESM3 design
arrives as a protein rather than a shape waiting for one — and it reports its
own pTM and pLDDT with it. That does not make the second stage redundant: the
folding check is an *independent* model's opinion of the same sequence, and that
independence is the whole point of it. An ESM3 backbone goes through
ProteinMPNN and ESMFold by the same route an RFdiffusion one does, which is what
makes the numbers from the two engines comparable at all.

**The decode plan is the setting with no RFdiffusion equivalent.** There is no
contig here. What there is instead is the order the masked tracks are filled in,
with how many iterative steps and how hot to sample each one, written one pass
per line:

```
sequence:8:0.7
structure:8:0.0
```

Sequence before structure, in every plan that does both — deciding the residues
and then asking what they fold into is a different question from fitting
residues to a shape, and the first is the one whose answer the folding check can
take. Each protocol brings its own plan and the box is editable, exactly as the
contig box is. Steps above the number of masked positions is an error from
inside the sampler rather than a finer decode, so it is clamped, and the run
says that it was.

The other tracks are offered as prompts, which is how to ask for a fold without
drawing one: an SS8 string (`__HHHHHHHH__EEEE__`) constrains the secondary
structure per position, exposure targets (`12-24:5`) bury a stretch or put it on
the surface, and function terms (`30-70:IPR000719`) say what a span is for. A
typed sequence prompt with `_` for the positions to choose sets the length
itself.

**One thing to be straight about.** ESM3-open is trained on single chains, so
there is no target-conditioned binder protocol here — `|` in a sequence prompt
reaches multi-chain generation, and the panel calls it an experiment rather than
a protocol, because that is what it is.

The weights themselves are public: 5.5 GB over 22 files from
[the model's repository](https://huggingface.co/biohub/esm3-sm-open-v1),
downloadable anonymously with no token. A `HF_TOKEN` is honoured if one is set,
because the hub rate-limits anonymous downloads per address and a machine
created for a job is a fresh address each time — but it is an optimisation and
never a requirement. EvolutionaryScale's licence is non-commercial, which is a
thing to read before building a business on this and not a thing the download
enforces.

**The organisation was renamed** — `EvolutionaryScale/esm3-sm-open-v1` now
redirects to `biohub/esm3-sm-open-v1`. That is harmless for a download and not
harmless for an offline cache, because `huggingface_hub` names the cache
directory after the id it was *asked* for and follows the rename only when
fetching bytes. Publish under the old id and 5.5 GB lands in
`models--EvolutionaryScale--…` while the loader opens `models--biohub--…`,
which offline is `LocalEntryNotFoundError` on a mount that is full. So the
publisher resolves the id against the installed `esm` first and the hub second,
and the worker refuses a cache under the wrong name by naming both directories
rather than reporting no weights at all.

```bash
python3 proteincad/colab_worker.py setup --only esm3
python3 proteincad/colab_worker.py --generator rfdiffusion,esm3
```

`--only esm3` is deliberately not part of `setup`'s `all`: it is a second engine
rather than a missing piece of the first, and 5.5 GB that a copy using only
RFdiffusion has no use for. One worker serves both engines and both stages;
`--esm3-python` puts ESM3 in an environment of its own, which is what the
container does, because RFdiffusion's torch version is pinned hard by DGL and
ESM3's requirements have no reason to agree with it.

#### The same model, without the weights or the GPU

ESM3 is also served over HTTP by the people who trained it, and `esm.sdk.client()`
returns an object implementing the same interface the local weights do — an
`ESMProtein` and a `GenerationConfig` in, an `ESMProtein` with `ptm` and `plddt`
out. So the run script branches at the line that builds the model and is
identical either side of it.

Get a token from [forge.evolutionaryscale.ai](https://forge.evolutionaryscale.ai)
and write it where nothing can commit it:

```bash
mkdir -p ~/.proteincad && chmod 700 ~/.proteincad
printf '%s' 'your-token' > ~/.proteincad/esm3-token
chmod 600 ~/.proteincad/esm3-token
```

That is the whole setup. A `forge` runner appears, and on a machine with no GPU
it becomes the default — so a laptop designs with a real model instead of
falling back to placeholder geometry. Nothing is downloaded, nothing is
installed beyond the `esm` package itself, and no instance boots.

The same token works on a GPU box: set `PROTEINCAD_ESM3_TOKEN` on the worker and
it calls the hosted model instead of loading the cache, which is 5.5 GB that
never has to be published to S3. The container keeps the local path as well, so
an offline image behaves exactly as it did.

| | local weights | `forge` |
|---|---|---|
| to set up | 5.5 GB, a licence, a GPU | one token in a file |
| where it runs | your card | theirs |
| the sequence | never leaves the box | goes over the wire |
| needs network | no — the offline image works | yes |
| engines | RFdiffusion and ESM3 | ESM3 only |
| stage two | ProteinMPNN + ESMFold | not available |
| what limits it | the 60-minute job wall | the account's rate limit |

The last two rows are the real cost. `forge` is one model, so it designs a
backbone and cannot run the sequence-and-fold stage that puts an independent
number on it — ESM3 returns its own `ptm` and `plddt`, which is the model's
confidence in its own answer rather than a second model's opinion of it, and the
agent is told to say so when it reports them. A job for the wrong engine or the
wrong stage is refused by name before any approval is asked for, rather than
quietly run as something else.

### Five kinds of job, asked for separately

A backbone is not a protein. RFdiffusion returns a fold with every residue set
to glycine, because nothing has chosen the amino acids yet — so it is a picture
of a binder, not one. Turning it into a design anybody could make needs two more
steps, and the app runs them as a second job. Two more kinds ask questions of
what came back, and a fifth puts parts together that were made separately:

| stage | model | produces | cost |
| --- | --- | --- | --- |
| `kind: binder` | one of the five engines | a backbone against the picked residues | minutes |
| `kind: fold` | ProteinMPNN or LigandMPNN, then Boltz-1 or ESMFold | a sequence for that backbone, and a prediction of what it folds into | seconds, then ~a minute per sequence |
| `kind: placer` | PLACER | an ensemble of the side chains, or of a ligand's pose, at one site | a second or two per model |
| `kind: predict` | Boltz-1 | the structure of a complex from its sequences, with a confidence for every interface | a minute or two |
| `kind: dock` | RPXDock | proteins that exist, placed into an architecture, scored by the interface | under a minute, no GPU |

They are separate jobs because the first is worth looking at before paying for
the second, and because the answer the second gives is the one that matters:

- **ProteinMPNN** picks the residues with the *target in place*, so the
  interface is designed for the surface it will actually touch. It takes a list
  of chains, which matters: RFdiffusion writes one output chain per contig block
  and keeps the original chain ids, so a crop that falls across five target
  fragments returns six chains. What separates binder from target is the
  B-factor marker the model writes — 1 for the motif it was given, 0 for
  everything it built — never the chain count.
- **LigandMPNN** is the same step for a backbone built around something that is
  not protein: a ligand, an ion, DNA. It chooses against those atoms, so the
  residues that touch them are chosen for what is there. `auto` uses it where the
  structure holds one and the machine has it; one measured case, haemoglobin's
  alpha chain with its haems in view, recovered 61% of the native sequence
  against 53% blind to them ([docs/ligandmpnn.md](docs/ligandmpnn.md)).
- **A predictor** then folds that sequence knowing nothing about the backbone — no
  alignment step, which is not a shortcut but the only honest option, since a
  protein that has never existed has no homologues to align to. `check with` picks
  it: **ESMFold** folds one chain, **Boltz-1** folds every designed chain together,
  and left alone it is Boltz-1 where the machine has it. `against the target`
  predicts the design with what it was designed for. The two models' numbers are
  not comparable, and `source` in the metrics says which ran.
- The prediction is superposed back onto the backbone it came from. **How far it
  lands is the measurement.** Under 2 Å, with a confidence above 80, is the
  usual bar for a design worth making. Well above that means the backbone was a
  shape nobody can build — cheap to learn here, expensive to learn in a lab.

Because the prediction is superposed onto a backbone that is already sitting on
the picked residues, what loads into the scene is the predicted protein on the
user's own site. `Sequences` and `FASTA` give the designs themselves.

The halves fail independently on purpose. Sequence design needs a few megabytes
and seconds; folding wants a real GPU and 8.5 GB of weights for ESMFold or 3.9 GB
for Boltz-1. A worker with
only the first still returns sequences, threaded onto the backbone, and says why
they were not folded.

### Stage three: is the site a site?

A fold check says the sequence returns to the backbone it was designed for. It
says nothing about the **side chains**, and nothing at all about a ligand — so a
designed pocket could pass stage two with no number on it whatsoever. "The fold
check passed" means the chain is a protein. It does not mean the hole in the
middle of it holds anything.

[PLACER](https://github.com/baker-laboratory/PLACER) answers that. It is a graph
neural network over *atoms* — the nodes are atoms, not residues — from the Baker
lab, and it rebuilds the side chains and any ligand in a small neighbourhood of
a structure. It is stochastic, so the answer is an ensemble rather than a
structure, and **the spread of that ensemble is the measurement**: a designed
pocket whose rotamers come back fifty different ways is not a pocket.

Two protocols, in the `Score a site` section of the Design tab:

- **side chains at a site** — name a residue (`A-149`, or click one and press
  *from selection*) and the side chains around it are rebuilt, fifty times over.
  Needs no ligand, so it works on anything that has a sequence.
- **a ligand's pose** — name a ligand *already in the structure* and its pose is
  re-predicted with everything else held where it is. Says whether the pose is
  determined by the pocket or merely drawn in it.

The number to read is `prmsd`, the model's own predicted deviation in ångströms.
Upstream's guidance, which the panel, the API and the agent all quote from one
place: under 2.0 is trustworthy, up to 4.0 is acceptable when `plddt` and
`plddt_pde` are above 0.8, and above that the model is saying it does not know.
Each returned model carries the per-atom prmsd in its B-factor column, so
colouring by B-factor shows which atoms the ensemble disagreed about.

Three things make this stage unlike the others:

- **Its weights are in its repository.** 61 MB, BSD-3-Clause — a licence whose
  notice says in so many words that it covers the weights as well as the code.
  So there is nothing to publish to S3, nothing in the weights manifest, and
  `models_for` returns an empty list for a placer job. The checkout is the
  deployment.
- **It runs without a GPU.** A model is one to three seconds on a card, about a
  minute on eight CPU cores, and on Apple silicon PLACER picks `mps` itself.
  That makes it the only real model here a laptop can run, which is why there is
  a local `placer` runner that involves no GPU box at all — see
  [docs/placer.md](docs/placer.md).
- **It takes no contig, no hotspots and no length.** The input is a structure
  and a place in it, so it can be pointed at anything on screen rather than only
  at something this app designed.

Two things it will not do, both refused by name rather than guessed at:

- **It cannot dock a molecule that is not already in the coordinates.** There is
  no SMILES input and no way to hand it a separate ligand file to place. For a
  pocket with nothing in it yet, score the side chains, or ask Boltz-1 to predict
  the pair.
- **It will not run on a bare backbone.** That is all glycine; PLACER predicts
  side chains; the number would be confident and about nothing. The refusal says
  so and names stage two as the way past it. This is the same rule the rest of
  the app applies to placeholder input — a real model run over a meaningless
  input produces a result nobody can tell apart from a real one.

#### Stage three inside stage two

A score in its own job is a second row somebody has to join back up by name,
and joining them by hand is where a good site gets attributed to the wrong
design. So the score can run *inside* the sequence job instead: tick **score
the site of each design** in `Sequence and fold`, or pass `score_site` to
`fold_design`, and every design comes back with `site_prmsd` beside its own
`rmsd_to_backbone` and `plddt`. One job, one queue slot, one approval, and the
two numbers that judge a pocket on the same row.

The site is not asked for twice. With nothing picked it is **the hotspots the
design was aimed at** — that is where the pocket is, and nothing else in the
job knows it; with a residue or a ligand picked in `Score a site` it is that.
The resolved site goes into the spec, so what will be scored is in the job
record before the GPU starts, and the panel and the agent both say it back.

Three details worth knowing:

- **The design is scored with its target put back.** Stage two returns the
  binder alone, because the target lives in the job's input rather than in the
  design. A site at an interface scored without the other half of it would be a
  number about a different structure, so the two are reassembled first.
- **The sample count is per design**, so the work is the product of the two.
  It defaults to 20 rather than 50 — comparing eight designs needs each asked
  the same question the same number of times, not each asked precisely — and
  the hosted API divides its own total by the design count, so asking for more
  designs buys each of them fewer models instead of multiplying the bill.
- **PLACER's numbers are prefixed `site_`.** Both stages report a `plddt` and
  they are not the same quantity; one row carrying both under one name is the
  sort of thing that is never noticed and never right.

A score that fails is recorded on the design (`site_error`) rather than failing
the job: the sequences cost GPU minutes and are worth having either way. A job
where *nothing* could be scored says so in its own stage line, because "8
sequences" on a job that was asked for site numbers reads as a job that worked.

On the hosted machine PLACER has failed once, for three missing libraries. That is
fixed and waits on an image build; it runs on a Mac.
[docs/placer.md](docs/placer.md) has the account.

### Does it go together?

`Predict a complex` in the Design tab, the `predict` row under a finished job, or
`predict_structure` from the agent. Boltz-1 takes sequences (the structure on
screen, chains you type, or both) and returns a structure with an ipTM for every
pair of chains. Each result carries one sentence saying what decided it:

1. **The target first.** If the target did not come back within 4 Å of itself the
   answer is *no evidence either way*, usually because a natural protein was
   predicted with no alignment. Nothing about the interface counts.
2. **Then ipTM.** 0.8 and over is a confident interface, under 0.6 probably not
   one, and between them is evidence of neither.
3. **Then where it landed**, as `pose_rmsd` from where it was designed to be.

None of it is an affinity. No alignments are fetched; a designed protein needs
none, and an `a3m` file can be given for a natural one.
[docs/boltz.md](docs/boltz.md) has the rest.

### What actually generates the structure

`mock` ships enabled and needs no GPU. It builds a real helical bundle by NeRF
from ideal backbone torsions — correct bond lengths, continuous peptide bonds,
recognised as helices by the viewer's own DSSP — and places it where the volume
was drawn. **It is not a design method.** It exists so the workflow, transport,
placement and rendering can be exercised offline. Nothing it produces means
anything biologically.

`mock` answers a `fold` job too: real geometry, invented chemistry. The contacts
it reports are measured off the actual coordinates and are true; the sequence is
not a design and says so.

`remote` appears when a compute endpoint is configured, and forwards jobs to a
GPU running [`proteincad/colab_worker.py`](proteincad/colab_worker.py).
[`notebooks/proteincad_colab.ipynb`](notebooks/proteincad_colab.ipynb) sets that
up on Colab: prove the link with the `echo` generator first, then install the
models and restart the worker. One worker serves both stages. Nothing else
changes.

```bash
python3 -m proteincad --compute-url https://something.trycloudflare.com --compute-token <token>
# or PROTEINCAD_COMPUTE_URL / PROTEINCAD_COMPUTE_TOKEN
```

A Colab quick tunnel gets a new address every session, so **Design → Compute
endpoint** sets the same two values from the browser, without restarting
anything. That is on by default only when the server is bound to loopback; on a
shared address it is a way to make somebody else's server talk to yours, and
`PROTEINCAD_ALLOW_REMOTE_CONFIG=1` is then the deliberate choice.

`ec2` is the same worker on a machine the app turns on and off for itself. A
GPU instance bills by the second whether or not it is computing, so it is kept
**stopped**; the first job that needs one starts it, waits for the worker to
answer, and hands the spec over unchanged. When nothing has needed it for
twenty minutes it is stopped again.

```bash
pip install 'proteincad[aws]'
python3 -m proteincad --ec2-instance i-0abc123 --ec2-region us-east-1
# PROTEINCAD_EC2_TOKEN must match the worker's PROTEINCAD_WORKER_TOKEN
```

Two watchdogs, because the failure that costs money is the app not being there
to turn the GPU off: one here, and one *on the box* — a systemd timer that
powers the machine off when the worker has been idle, which still works when
this process has crashed or the laptop has closed. A **GPU** section in the
Design panel shows the state, counts down to the stop, and has a Start button
for warming it up while a design is still being set up.

Everything needed on the AWS side — the AMI, the instance type, the security
group, the IAM policy, the systemd units and the install script — is in
[`deploy/aws/`](deploy/aws/README.md). Colab is unaffected: both can be
configured at once, and the `on` menu beside Run picks between them.

For a copy **other people** use, that shape is wrong: it has no notion of who
is asking, and the process answering the browser is the process holding the
GPU. [`deploy/aws/SERVERLESS-DEPLOY.md`](deploy/aws/SERVERLESS-DEPLOY.md) is
the other shape — Cognito in front, a queue in the middle, the model in a
container with no network and no credentials, and results through links that
expire.

There the GPU goes further than stopped: it **does not exist**. A launch
template rather than an instance, weights in S3 rather than on a disk, and a
machine that terminates itself after twenty idle minutes — a few dollars a
month when nobody is designing, against seventeen and up for a stopped one. Since a
start is then a real wait, it is a thing the user drives and watches: a Start
button, a Download button per model with the megabytes counting up, and a Run
button that stays greyed out until everything a protocol needs is there.

The viewer is the same folder either way: with no `config.json` it calls
relative URLs and expects its own Python server, which is what makes a laptop,
a Colab session and a website the same deployment.

Three more appear when what they need is there: `forge` (ESM3 over its makers'
API, with a token), `rfd3` (RFdiffusion3 on a Mac) and `placer` (site scoring on
this machine). `cloud` is the hosted deployment's GPU, borrowed by a local copy
that has signed in to it.

RFdiffusion is the right fit for "build onto this patch" — binder design takes
hotspot residues and a contig with a length range, which is precisely what the
panel produces. Two things to hold onto:

- **Shape control is indirect** — length, hotspots, symmetry. If literal shape
  matters, Chroma's shape conditioner takes a point cloud, and the volume
  already exports one (`spec.volume.points`); that would be a second generator
  in the worker rather than a change here.
- **The folding check is about the fold.** It answers "does this sequence fold to
  the shape that was drawn", which is the standard self-consistency filter and the
  one that kills most bad designs. Whether it binds is a separate question with a
  separate job, `predict`, which reports ipTM and interface PAE from Boltz-1.

### Adding a model

Write a generator in `colab_worker.py`:

```python
class MyGenerator(Generator):
    name = "mine"

    def generate(self, spec, job):
        for pdb in my_model(spec["target"]["pdb"], spec["target"]["hotspots"]):
            job["designs"].append({"name": "...", "pdb": pdb, "metrics": {...}})
            job["progress"] = len(job["designs"])
```

Nothing in the viewer, the API or the job queue changes. If the model runs on
the same machine as the app, subclass `Runner` in `proteincad/design.py`
instead and register it in `build_runners`.

## Density maps

Type `EMD-25575` where you would type a PDB id. The viewer fetches the map from
EMDB, contours it at the level the depositors recommend, and puts it in the tree
beside the structures — with a level slider, a colour, a style, and the same
move handle a structure has, so a model can be fitted against it by eye.

```
?load=EMD-25575     the D8-C4 designed rotor      (Courbet et al. 2022)
?load=EMD-25576     the D3-C5 designed rotor
```

The level is the control that matters: a map shown at the wrong one is a solid
block or nothing at all. It opens at EMDB's own recommended level, is labelled
in σ as well as in map units, and `EMDB level` puts it back. Where an entry has
a model deposited against it, a button loads that too.

**Maps are read as a stream, not as a file.** EMD-25576 is 400³ float32 — 244 MB
once decompressed, from a 5 MB download — and holding all of that to then throw
98% of it away is how a viewer runs a laptop out of memory on a file that
arrived in two seconds. So the bytes are reduced as they decompress: each source
voxel is added into its block's running total on the way past, and the only
array that ever exists is the one that gets rendered. Reducing by block average
rather than by taking every k-th voxel is what makes that possible with no
buffering at all, and it is also the better answer — a cryo-EM map is noisy, and
subsampling aliases that noise straight into the surface.

Three things in the CCP4 format exist to catch you out, and
`tools/check.mjs` has a case for each:

- **The data is not necessarily in x, y, z order.** MAPC/MAPR/MAPS name which
  crystal axis the fastest, middle and slowest stored axis actually is, and
  EMD-25575 is stored (3, 2, 1). Read as though it were (1, 2, 3) it comes out
  transposed about its diagonal — which, on a symmetric particle, looks almost
  right. All six orders are tested, each with a value per voxel that no
  transpose could satisfy by accident.
- **Byte order is whatever wrote the file**, declared two thirds of the way down
  the header, and some writers leave the field blank.
- **There are two places the origin can live**, and which one is authoritative
  depends on the program. A map placed at the wrong corner lines up with nothing.

Contouring is surface nets, in [`web/src/render/isosurface.js`](web/src/render/isosurface.js)
— the same code the molecular surface uses, because a Gaussian envelope over a
set of atoms and a cryo-EM map are the same kind of field. Only what fills the
field and what each vertex is attributed to differ.

The map is fetched from this server when there is one, because it caches and the
second visit then costs nothing. With no server — a static copy of `web/`, which
is what the website is — the browser goes to the EBI directly: EMDB serves both
the maps and the metadata with `Access-Control-Allow-Origin: *`, so a folder of
files on a CDN can read a map with nothing behind it.

| route | |
|---|---|
| `GET /api/map/{id}` | the map, still gzipped, cached under `data/cache/` |
| `GET /api/map/{id}/meta` | title, recommended contour level, fitted models |

## Energy landscapes

The Motion tab computes two different landscapes, and the difference between
them is the coordinate rather than the energy function. A third entry, **Two
states**, is a slider between two structures rather than a landscape; see
[Dragging between two states](#dragging-between-two-states). Pick one at the top
of the panel.

| | coordinate | needs | what it answers |
|---|---|---|---|
| **Local unfolding** | position along the chain | one protein chain | which parts of this protein come apart on their own |
| **Rigid-body rotation** | an angle | two rigid parts | how one part sits in another as it turns |

**The tab opens on whichever one your structure has.** Load a motor and it
opens on the rotational scan with the rotor and axle already picked; load a
protein and it opens on unfolding. It says which it chose and why, and it stops
choosing the moment you pick one yourself.

The test is the same one a finished scan is held to: a *measured* symmetry axis
with a cyclic fold of three or more. That is what separates a ring on an axle
from a structure that merely has several chains in it — 7CGO is C30 on C26 and
ATP synthase is C3 on C3, while haemoglobin's two copies of two subunits are a
C2 interface and barnase's three crystallographic copies are not a ring at all.
Where no ring is measured a rotational scan is a choice of axis rather than a
property of the structure, which is not something to open a tab on. The probe
costs 61 ms on the 219-chain flagellar motor and under 10 ms on anything
smaller.

## Local unfolding landscapes

Every folded protein spends some of its time partly open, and which parts open
first is not a property you can read off the fold. The quantity is **dG_open**:
the free energy of opening the local structure around one residue while the rest
of the molecule stays folded. It is measurable — it is what hydrogen-deuterium
exchange reports, as RT·ln(protection factor) — so the curve here is a
prediction of a published number rather than a score in arbitrary units. Ferrari
*et al.* measured exactly this for 5,778 domains at once by multiplexed HDX-MS
([Nature 2026](https://www.nature.com/articles/s41586-026-10465-z)).

Load anything with a protein chain, open **Motion**, press **Compute**. The
viewport is recoloured by the result — red opens easily, blue only when the
whole chain does — and dragging the plot cursor sweeps a free energy through the
structure, so everything that opens more readily than the residue under the
cursor goes red. Dragging from left to right melts the molecule in the order it
actually comes apart.

### Two models

| | what it is | cost | what it is good for |
|---|---|---|---|
| **Contacts and hydrogen bonds** *(default)* | ln PF = 0.35·N<sub>c</sub> + 2.0·N<sub>h</sub>, counted at each backbone amide | 2–8 ms, any size | per-residue protection |
| **Partial unfolding ensemble** | COREX-style: cut the chain into folding units, enumerate open/closed combinations, score each from its buried surface | 1–11 s, in a worker | which segment gives way first, and whether the domain is cooperative |

The contact model's two coefficients are from the exchange literature and were
not fitted here. The ensemble model follows Hilser & Freire (*JMB* 1996): the
chain is cut at its secondary structure boundaries, each microstate gets a free
energy from its apolar and polar solvent accessible surface area plus the
conformational entropy it has gained, and each segment's opening energy comes
out of the Boltzmann weights.

### How much to believe it

Measured on ubiquitin, where the answer is known independently from decades of
hydrogen exchange:

| | predicted | known |
|---|---|---|
| least protected | C-terminal tail 73–76, then loops 51–55 and 18–22 | the C-terminal tail, then those loops |
| most protected | the 23–34 helix, strands 1–9 and 64–72 | the long helix and the β-sheet core |
| dG_open range | 0.6 to 9.7 kcal/mol | HDX values run from under 1 to about 10 |

Both models get the ordering right, and `tools/check.mjs` asserts it so a change
that breaks it fails the suite rather than quietly producing a plausible curve.

The ensemble model's **absolute global stability is its weak number**, and the
panel says so. `tools/calibrate_opening.mjs` fits its one free coefficient
against ubiquitin alone and then tests the result on nine proteins that did not
inform the fit; the deviation is about 9 kcal/mol RMS, and several come out
negative. That is not a bug so much as what a surface-area model is: a protein's
stability is a few kcal/mol left over after two terms of ninety cancel, so a ten
percent error in either swamps it. Within one protein those two large terms
cancel the same way for every segment, which is why the ordering survives and
the absolute number does not. **Read the ordering.**

Three further honesties, all surfaced in the panel rather than buried here:

- **dG_open saturates at the global stability.** A segment cannot be more
  protected than the whole molecule is stable, because unfolding the whole
  molecule is always an available route. Most of a cooperative domain therefore
  sits on one plateau — which is what a measured HDX profile of a cooperative
  domain looks like.
- **The ensemble is truncated**, not fully enumerated: states with up to three
  open units plus the globally unfolded one. The share of the Boltzmann weight
  in the outermost shell is measured and reported, and the panel warns above 5%.
- **Prolines have no amide hydrogen**, so they have no dG_open. They are a gap
  in the curve, not a zero.

### Running it

Both models run **in the browser**, like the geometric rotational scan and for
the same reason: the coordinates are already in memory, and a round trip to a
server to be re-parsed would cost more than the arithmetic. Nothing is uploaded
and no account is needed. The ensemble model runs in a worker so the viewport
stays live.

`detail` repeats the whole calculation with the unit boundaries shifted and
averages, which gives a residue an answer of its own rather than its segment's.
Each pass costs as much as the first.

## Rotational landscapes

Take any structure with two parts, turn one against the other through a whole
revolution, and measure the interface at every step. What comes out is a curve,
drawn in a strip under the viewport.

**What this is, and is not.** It is a *rigid-body interface landscape*: one
rotational degree of freedom between two rigid parts, optionally two with
`rise`. It is not a conformational or folding energy landscape — nothing here
samples backbone conformations, and a lone protein has no landscape of this kind
at all, because there is nothing to turn against anything. The panel says so
rather than scanning something meaningless.

The shape it was built for is a Cn ring threaded on a Dn or Cn axle — the
assemblies Courbet *et al.* designed in [Science
2022](https://www.science.org/doi/10.1126/science.abm1183) — where the axis is
forced by symmetry and the curve has a predicted period. It works on any
multi-chain entry; what changes is how much of the answer is measured and how
much is chosen.

The curve is the point. A flat one means the rotor diffuses freely. Wells mean
it has preferred orientations and has to climb out of them. Wells whose two
sides differ in height mean it is easier to leave one way than the other, which
is what a ratchet is.

1. **Say which part is which.** `Guess from molecules` splits the active
   structure two ways, depending on what is in it: two different molecules where
   there are two (haemoglobin → αα against ββ), and otherwise one subunit
   against the rest of its own ring (a homo-tetramer → chain A against B, C, D).
   That second case is most of the PDB and the entity split cannot express it.
   Otherwise select chains and press `From selection`.
2. **Scan.** 5° is the default (72 points); two components of a few thousand
   atoms take well under a minute. The curve draws itself as the angles arrive.
3. **Drag it.** The plot cursor and the assembly are the same control: dragging
   through the landscape turns the rotor in the viewport, `⟨⟨` and `⟩⟩` jump
   between deep wells, and `Reset` goes back to the orientation as loaded.
   Scrubbing is non-destructive — it is always the same rotation applied to the
   pose the scan was computed from, so returning to zero returns the exact
   coordinates.

### Which axis, and how much to believe it

The **axis** control decides what is actually scanned, and it is the setting
that matters most:

| | |
|---|---|
| `Measured` | read off whatever symmetry the two parts have. The default, and the only one that lets symmetry predict a period |
| `Between centres` | the line through both centroids — the turn that keeps an arbitrary pair in contact. What `Measured` falls back to when there is no symmetry |
| `Rotor's long axis`, `X`, `Y`, `Z` | explicit, for when none of the above is the question |

The readout names the axis every scan used and whether it was **measured or
chosen**, and when it was chosen the panel says outright that the curve is a
real measurement of a real degree of freedom but that the degree of freedom was
picked rather than found — and that symmetry therefore forces no period, so
there is nothing to check the curve against.

That distinction is the whole reason the control exists. Turning a complex about
an arbitrary axis swings it off its own interface within a few degrees, and the
resulting curve is a steric wall that looks exactly like a landscape.

### Where symmetry exists, the axis is measured, not assumed

Symmetric assemblies are usually deposited with their axis on z, but a scan
about the wrong axis is a curve that means nothing while looking perfectly
reasonable. So it is recovered from each component's own symmetry: superpose a
chain onto its symmetry mates, and the rotation that does it has the axis in it.

Two components give two independent estimates, and **axis agree** reports the
angle between them — a large one means the parts do not share an axis and the
scan is not measuring what it claims to. A Dn axle is the case that catches a
naive implementation: half its chain pairs are related by perpendicular
two-folds rather than by the main rotation, and averaging every pair's axis
together points somewhere between them. Only the largest cluster of agreeing
axes is used.

### Period is forced by symmetry; depth is not

A Cn rotor turned by 360/n *is* the same rotor, so no energy function can tell
the two orientations apart. The axle's own symmetry says the same from the other
side, so the landscape has period 360/lcm(n, m) degrees whatever scores it —
45° for a C4 rotor on a D8 axle, which is the spacing Courbet *et al.* report
for their D8-C4 system.

That makes the period a **prediction** rather than a reading, which is what
`tools/check_server.py` tests this against: assemblies whose folds are known in
advance, whose curves must come back repeating at the right spacing. With exact
coordinates two symmetry-equivalent orientations score the *same number*, not
nearly the same one — the sample sphere used for buried area turns with the
rotor, because a fixed one gives slightly different answers for the same
configuration rotated and that noise invents minima.

Well depths carry no such guarantee. They are whatever the scorer says.

Three things the readout is careful about, because each is a way to read a
theorem as a result:

- **The period is measured by shifting, not read off the transform.** It is the
  smallest turn that leaves the landscape looking the same. Reading it off the
  strongest frequency is wrong twice over: a well with two dips in it puts more
  power on the second harmonic and would report half the period, and a sharp
  curve's harmonics *alias back down* past the Nyquist limit — a 45° period
  sampled every 10° puts its 32nd order onto the 4th, which looks exactly like a
  90° period and is not one.
- **A scan that could not see the period has not failed the check, it has not
  run it.** Two ways it cannot: the period has to land on the sample grid (45°
  is not a whole number of 10° steps, so no shift ever compares like with like),
  and eight wells cannot be found in twelve samples. The panel says "too coarse
  to check" and names a step that would work, rather than showing a ✕.
- **Asymmetry is unavailable, not zero, when there is one minimum per period.**
  The barrier leaving a well forwards and the barrier leaving its neighbour
  backwards are the same peak, so with a single well per period the two
  directions are equal by construction. A landscape needs structure *within* a
  period for the question to have an answer — the three main plus nine lesser
  minima reported for the C3-C3 system is what that looks like.

### The curve differentiated: torque, step, work, travel

A landscape is a potential, and a potential's derivatives are the mechanics. So
alongside the descriptors the panel now reports:

| | |
| --- | --- |
| **torque** | minus the steepest slope, and the angle it is at. What pushes the rotor back towards a well |
| **step** | degrees from one deep well to the next, and how many a turn. For a stepper this is the step size |
| **work / step** | what it costs to leave a deep well. Whatever drives the mechanism has to deliver at least this much, every step |
| **stiffness** | curvature at the bottom of a well: the torsional spring constant |
| **axial force, travel, axial stiffness** | the same three **along** the axis rather than about it, shown when the scan was given a rise range. This is the piston coordinate, and the vocabulary a linear joint is specified in |

None of it is a new measurement — it is arithmetic on a scan that already ran.
The point is that it is the vocabulary the design brief was written in. "Deep
wells 45° apart, 0.68 to climb out of, three times stiffer than the shallow
ones" is a judgement about a mechanism; a list of minima is a list of minima.

Two honesties are carried in the output rather than left to the reader. **The
unit is the scorer's.** With the geometric backend it is arbitrary, so ratios
within one design are real and the absolute numbers are not — and the `physical`
block, which converts to pN nm and pN at 1 kcal/mol = 6.9477 pN nm, stays empty
unless the scan actually produced kcal/mol. The only thing standing between the
curve and a real torque is the scorer's unit, which is a reason to install
PyRosetta rather than a reason to multiply by something. And **these are
rigid-body derivatives**: nothing repacks as the part turns, so every stiffness
and every barrier is an upper bound.

A travel of zero is reported as "under one Å step, which is as fine as this scan
can say" rather than as zero, and a travel that runs to the end of the heights
scanned is reported as a lower bound with the advice to widen the range. A scan
still missing angles is refused outright — a central difference across a gap is
a smaller number in the same field.

The arithmetic exists in both languages like the rest of the landscape, and
`tools/fixtures/landscape-d8c4.json` now carries the mechanics as well as the
descriptors so neither side can drift. Both suites also check it against closed
forms: the peak torque of a sampled cosine against the analytic central
difference, the well stiffness against its second difference, and the axial
force and stiffness against a parabola, whose central differences are exact.

### What does the scoring, and where

`geometric` ships enabled and needs nothing installed. It measures buried
surface area (Shrake–Rupley, heavy atoms, 1.4 Å probe), atomic overlap and the
median interfacial gap, and combines them into a packing score in **arbitrary
units** — lower is better packed. It is a shape measure that finds the
orientations that pack well, which is most of what sets the shape of a landscape
for the all-α interfaces these assemblies use. It is not a force field, and a
number from it is not a binding energy.

**It runs in the browser.** It needs nothing but arithmetic and the coordinates
are already in memory, so a scan happens in a worker on the page: no upload, no
account, no server. A 72-angle scan of a 9,000-atom assembly is about half a
second, which is faster than the server computes it — 33× faster than the
Python, before the upload and the poll loop. That is what makes the tool work on
a static deployment, where there is no Python at all.

`rosetta` is **interface ddG from PyRosetta**, over ref2015, via Rosetta's own
`InterfaceAnalyzerMover`. That is the backend that answers in physical units:
depths comparable between designs and against a published figure, which the
packing score cannot give you. It runs on the Python server.

```bash
pip install 'proteincad[rosetta]'
python3 -m proteincad.landscape setup-rosetta
```

Two steps because PyRosetta is not on PyPI — pip fetches a 4 kB shim that
downloads the real 1.5 GB wheel from Rosetta's mirrors. No account and no
credentials. The licence is free for academic and non-profit use and is
**non-commercial**, which `setup-rosetta` prints before it downloads anything.

The pose is built once with a single fold-tree jump carrying the rotor, and each
angle spins a clean clone about the measured axis — a clone rather than the
previous pose, because 72 accumulated spins drift and the symmetry check exists
to catch exactly that. The unbound state is Rosetta's own convention and is
chosen once per scan, never per angle: `ROSETTA_PACK_SEPARATED` defaults to off,
which is fast and largely steric, and on is the number comparable with a
published ddG at 10–60 s per angle.

Two things this does not change. A scan still cannot run server-side on a
**static deployment** — the hosted site has no Python, so the Motion tab there
offers the in-browser geometric scan only, and the panel now says so rather than
quietly showing a one-entry menu. And a Rosetta curve **will not reproduce a
published landscape exactly**: ref2015 with a different repack scheme gives a
different curve with the same shape, so the things to check against remain the
symmetry-forced period and the rank of the deposited pose, not the depths.
[`docs/rosetta-backend.md`](docs/rosetta-backend.md) has the reasoning and the
cost table.

So the scan exists twice, in `web/src/core/landscape.js` and in
`proteincad/landscape.py`. Two implementations of one piece of arithmetic drift,
so `tools/fixtures/landscape-d8c4.pdb` is scanned by both suites and checked
against one committed curve in `landscape-d8c4.json`. If either side moves, a
test fails. Rebuild it with `python3 tools/fixtures/make-landscape-fixture.py`.

One validation needs no reference curve at all. **As loaded** reports where the
orientation you opened sits in its own landscape — for an experimental structure
the deposited pose should be at or near the bottom, and a poor rank is a result
about the scorer rather than about the assembly. The two sodium-driven stator
complexes in `data/cache/` (8ZZ0, 9IJM: PomA₅ on PomB₂) both come back rank 1 of
72, and both correctly report that only 4% of the turn is clash-free — they are
interdigitated, not free to rotate.

### How it runs

A scan is minutes of CPU, so it does not run in the server process: that would
hold a request open and pin a whole assembly in the memory of the thing serving
the viewer. It runs as `python3 -m proteincad.landscape <folder>` instead,
appending one line per angle to `points.ndjson`.

Two things follow from a scan being deterministic. It is **named after its own
contents** — a hash over the coordinates and the settings — so an identical
request is a directory listing rather than a job, and pressing Scan twice, or
after a reload, is free. And it is **resumable**: the lines already in the file
are the angles already done, so a cancel, a crash or a restart costs only the
angle in flight. The same lines are what the panel draws while the scan is
still running, which is why a partial curve appears rather than a spinner.

| route | |
|---|---|
| `POST /api/landscape` | scan an assembly; answers from cache when it can |
| `GET /api/landscape/{id}` | progress, the curve (`?points=1`), the descriptors |
| `POST /api/landscape/{id}/cancel` | stop one; what it computed is kept |
| `GET /api/landscape/options` | which scoring backends this build has |
| `GET /api/landscapes` | every scan on disk |

**`rise ±`** adds translation along the axis and makes the output a 2D grid: an
assembly can be free to turn only if it is also at the right height, and a scan
that holds the height fixed misses that. Each step multiplies the work by one
more whole turn, so it starts at zero.

The surface is drawn, not just summarised. A strip under the curve shows every
height at every angle — one row per height, bright where the packing is good —
with the best-height track marked over it, which is the line the curve above
plots. That is the view that answers the question the curve cannot: whether the
rotor is free to turn at any height or only at one, which for a ring on an axle
is the difference between a bearing and a latch. It runs in the browser like the
rest of the geometric scan.

## Where it bends

Both landscapes above hold something rigid. The rotational one turns two rigid
parts against each other; the unfolding one takes a chain apart without moving
what stays folded. Neither can answer *does this bend where I need it to* —
which, for anything built to move, is the question the design is about.

`web/src/core/modes.js` answers it with an anisotropic network model (Atilgan
*et al.*, 2001): one node per residue at its Cα, a Hookean spring of equal
stiffness between every pair within 15 Å, and nothing else. No side chains, no
solvent, no torsions. Its one virtue is that it is the cheapest model that is
**directional** — it says which way a thing bends, not merely how much — and the
lowest few of its modes are the large collective motions proteins actually make.
A 76-residue protein takes 50 ms; a 480-residue rotor takes 130.

**Where it hinges.** Read `collectivity` first: near 1 is a whole-domain motion,
near 0 is one loop or a terminus flapping, which is not a mechanism however soft
it is. For a collective mode, `hinges` are the residues that stay still while
their neighbours move — the pivot — and `moves_most` and `per_chain` say which
parts swing. That is where a joint goes.

**Whether a joint is a joint.** The elastic energy of *any* displacement field
is ½uᵀHu — one pass over the springs, exact, no eigenproblem. So name the chains
that are supposed to move and it costs a rigid slide along the axis against a
rigid turn about it. The ratio is the reading: well under 1 is prismatic (a
piston), well over 1 is revolute (a bearing), and near 1 is neither — a loose
contact rather than one degree of freedom, which is the overclaim worth
catching.

Three things make it tractable on something rotor-sized. The Hessian is never
built — 6,000 nodes would be 2.6 GB of doubles, and every algorithm here needs
only its product with a vector. The six rigid-body motions are projected out
analytically at every product rather than computed and discarded, because a
Krylov method asked for the smallest eigenvalues of a matrix with a null space
spends its whole budget resolving the zeros. And the smallest eigenvalues of H
are the largest of σI − H, which is the end Lanczos converges from; σ comes from
a Gershgorin bound tightened by a power-iteration estimate, never above the
guaranteed one.

What comes back is a Krylov approximation and says so: every mode carries the
residual ‖Aq − θq‖, which bounds its relative error, and `converged` is false
when that is worse than a tenth of a per cent. An unconverged mode is noise and
is labelled rather than rounded.

It is checked rather than trusted. `tools/check.mjs` builds the Hessian column
by column out of the same product the solver uses, diagonalises it densely with
the Jacobi routine the landscape already had, and asserts the Lanczos result is
the lowest six eigenvalues of it — to a relative error of 1e-12. It asserts the
six rigid motions cost nothing, which is what catches a sign error in the
product. And it asserts ubiquitin's softest mode is its C-terminal tail, which
is the known answer and what catches everything else.

Two refusals are the interesting part. A residue with no neighbour inside the
cutoff is a free particle and adds three more zero modes; a network in two
pieces that do not touch adds six. Either way those spurious modes are the
*smallest* eigenvalues — exactly what a search for the softest motions returns —
so a ring whose subunits are too far apart would report a wonderfully soft
lowest mode, that being the two halves of it falling off each other. Both are
refused, with the pieces named, because by the time it is an eigenvalue it looks
like a result.

There is no Python mirror and no need for one: the server-side agent reaches it
through node, the same way it reaches the crop and the contig builder. The Motion
tab does not draw it yet — it is reachable through the agent (`normal_modes`) and
through `web/src/core/modes.js` directly.

## Two binders, one site

A LOCKR-style switch is a rigid helical core with a weakly bound *latch* helix
caged against it, and a short *key* peptide that binds the same groove slightly
harder and throws the latch off. It is the most accessible mini-machine to
design — all-helical, one chain of 100–130 residues plus a peptide, no symmetry
to get right and nothing to thread — and until recently proteinCAD could not be
asked a single question about one.

The reason is small and total: **the latch is a stretch of the same chain as the
core**. Every interface and motion tool here keyed on chain ids, so "how does the
latch pack against the core" was not awkward to express, it was inexpressible.
`measure_interface`, `normal_modes` and `site_competition` now take a selection
on either side — `chain A and resi 100-130` — which is how a latch, a core or a
key gets named.

Two things fell out of allowing it. Two sides cut out of one chain are joined by
a **peptide bond**, and 1.3 Å of backbone would otherwise be the tightest contact
a latch appears to make with its core; residues within `skip_adjacent` of the cut
are excluded and the number excluded is reported. And `contacting_residues` used
to be keyed by chain name, which read nicely for two chains and silently lost
half the answer when both sides came out of one — the two keys collided and the
second overwrote the first. It is keyed `between` and `and` now.

`normal_modes` gained the motion a latch actually has. `slide` and `turn` are
measured about an axis, and a stretch of one chain has no symmetry to measure
one from; **`open`** translates a part straight away from whatever is not
moving, along the line between the two centroids, and needs no axis at all.

### What `site_competition` settles, and what it refuses to

| | |
| --- | --- |
| **Decisive** | `groove_overlap` — how much of the core surface the latch sits on the key also touches. If the key binds a different face there is no competition, and **no amount of affinity tuning will make it switch**. That is knowable before anything is expressed |
| **Suggestive** | which of the two makes more contacts. Buried contact tracks affinity across similar interfaces and does not decide it, so it is reported as a direction and never as an ordering |
| **Not computed** | the ΔΔG the design turns on |

The last row is the honest one and the reply carries it in `not_computed` every
time. There is no energy function in this build unless PyRosetta is installed
locally. And even with one the comparison is **not ΔΔG against ΔΔG**: the latch
is tethered to the core by a loop and the key is free in solution, so the latch
competes at a high effective concentration the key has to beat on top of any
affinity difference. That term is a property of the linker, it is not in the
coordinates, and a tool that quietly compared two interface energies would be
wrong in the direction that flatters the design.

One practical note that is not a caveat but a setting: run it on bare backbones
with `cutoff: 8`. Two helices pack with their axes about 10 Å apart, so with no
side chains on them the closest Cα pair is 5–6 Å and the default 4.5 finds
nothing whatsoever.

The sequence half of a switch was already here: `fold_design` with several
states ties position *i* of each to position *i* of the others, so one sequence
is designed against the closed and open states at once. A sequence designed
against the closed state alone is optimal there and arbitrary in the other,
which is the quiet way a mechanism stops being a mechanism.

## Dragging between two states

The rotational landscape already made one kind of motion visible: the plot
cursor and the assembly are the same control, so dragging through a well turns
the rotor on screen. That works because a rotor is whole chains moving rigidly,
and the viewer can do it with scene-graph transforms.

A latch opening is not that. It is a change *within* a chain, so there is
nothing rigid to transform — which is why the Motion tab now has a third
landscape, **Two states**. Load the closed state and the open one, name the part
that should hold still, press *Pair them*, and the slider drags one into the
other in the viewport.

Three things it does before drawing anything, and the first two are the ones
that decide whether the picture means anything.

**It pairs them**, residue by residue and atom by atom, by chain and number. The
failure here is quiet: two states numbered differently pair almost nothing and
report a tiny motion, which reads as *it barely moves* rather than as *these
were never compared*. So the unpaired count is shown, and more than a quarter
unpaired says so in red.

**It superposes them** on the part you named. Without that, the two states'
rigid-body offset is counted as motion — and since a designed open state comes
back in the model's own frame, that offset is normally much larger than the
conformational change it is hiding. The readout shows the rmsd over the held
part, so you can see whether it really did hold: near zero means the two states
share it, and a large number means everything else is measured against a frame
that does not fit.

**It admits what the in-between frames are.** A straight-line Cartesian
interpolation is not a physical path: atoms that swing around each other are
taken through the chord rather than the arc, and the bonds between them
compress on the way. Every morph does this and most say nothing about it. This
one measures it — consecutive Cα atoms sit 3.8 Å apart in any real protein, so
**path strain** is how far the worst pair departs from that at the midpoint. On
a 90° hinge it is about 1 Å. The two ends are real structures; everything
between them is a cartoon of the difference, and that number says how much of
one.

A pair that is consecutive in numbering but nowhere near each other in space is
not a bond, and is excluded rather than reported as strain in every frame — a
model assembled out of pieces would otherwise look permanently distorted.

Dragging is non-destructive. The coordinates as loaded are snapshotted once and
every frame is computed from that snapshot rather than from the last one, so
fifty drag events do not accumulate into fifty applications of the same
interpolation; *Reset*, or switching to another landscape, puts the structure
back.

The agent gets the same comparison as numbers, since it cannot see a picture:
`compare_states` reports which residues moved, how far, how much of the molecule
stayed under an angstrom, and whether the part held still actually did. It also
says whether the moving part changed shape at all or was only carried, which is
how a second state that somebody made by typing a rotation gives itself away.

Two backbones are geometry. Whether a *sequence* switches is `switch_evidence`:
given predictions of the designed sequence under each condition, it scores the
**worse** of the two states, checks that each condition lands nearer its own, and
asks for a decoy to beat. Without one it says the design has not been screened.

## The design agent

Prompt it, and it does the clicking: research a target, crop it, build a job,
run it, fold-check what came back, scan the landscape, and hand you a PDB file.

There is one agent and two places it runs. **On the website** it runs in the page:
choose OpenAI or Claude under **Provider** in the Agent tab, paste that
provider's key, and talk to it there or to Bob. **On your own machine** it runs in the server, carries on with the tab shut,
can use PyRosetta, and is switched off until it is given a key.
**[docs/ai-agent.md](docs/ai-agent.md) is the thing to follow** — a six-step
checklist to switch it on, what to try first, what each message means when
something is wrong, and what is deliberately not there. In short:

```sh
mkdir -p ~/.proteincad
printf %s "sk-…" > ~/.proteincad/openai-key      # the account needs credit on it
chmod 600 ~/.proteincad/openai-key
PROTEINCAD_OPENAI_KEY_FILE=~/.proteincad/openai-key python3 -m proteincad
```

For Claude, put the key in `~/.proteincad/anthropic-key` and set
`PROTEINCAD_ANTHROPIC_KEY_FILE` instead, or set both.

then open `http://127.0.0.1:8080/?local=1` — `?local=1` because a checkout that
has been deployed has a `web/config.json` in it, and that file points the viewer
at the deployed API, so the browser's agent would drive instead — and press **Test the
connection** in the Agent tab. That asks the provider what this key can actually
use, which is worth knowing before a campaign rather than three tool calls into
one.

The first campaign can cost nothing: ask it to `build_spec`, which runs the real
validator and queues no job. It will not use the `mock` runner to make a protein
unless you ask for a dry run in those words, because a mock backbone is not one.
`python3 tools/check_agent.py` exercises the entire loop with no key
and no network at all.

**For a real GPU, it borrows the deployed one.** Signing in makes a local copy
one of the hosted deployment's users — same queue, same quotas, same on-demand
instance, nothing extra started or billed — and it appears here as a `cloud`
runner. On the website: Agent tab, *Copy token for the local agent*. On your
machine: Agent tab, GPU box, paste, *Use the hosted GPU*. The address and user
pool come from `web/config.json`, so nothing is retyped; the token is checked
before it is kept, written owner-only to `<data>/cloud-token`, never returned to
the browser, and good for about a month.

The parts worth knowing before you start:

**The key stays with you.** Locally the loop runs on the server and reads the key
from a file. On the website it runs in the page and the key is used only to call
the model's provider, so no proteinCAD server sits between the page and the model.
If you ask, a signed-in account can keep the key on the server too — sealed with KMS,
readable only by that account — so it follows you to another laptop; otherwise it stays
in your browser.

**Your work follows you.** A campaign is worked on in the browser, and while you are
signed in it is also saved to your account: its transcript, notes, files, results and
the conversation, in the site's S3 bucket under your account's own prefix, with an index
row in DynamoDB. That is what lets another laptop carry on from where this one stopped,
and it means what you asked and what the agent answered is stored in your proteinCAD
account (never your API key; that is a separate sealed record). Signed out, nothing is
sent anywhere. Settings (theme, last model) travel the same way. The limit is 5 GB per
signed-in owner and 250 MB per guest, and a single file over 25 MB stays on the laptop
that made it. Deleting a campaign removes both copies, the account's first.

**It has no privileged path.** Every tool wraps a door that already existed:
a design goes through `validate_spec`, the same function the Design panel's
POST goes through, and a scan goes through `ScanStore.submit`. It cannot express
a job you could not express by clicking, and a rule added to the validator binds
it without a line of agent code changing.

**It builds specs with the browser's own code.** The crop, the contig and the
selection language are a thousand lines of geometry in `web/src/`, and a Python
copy would be a second set of answers to "which residues are near this site".
So `tools/agent_core.mjs` runs those modules in node — they never import three.js
and never import `api.js`, which is the same property `node tools/check.mjs`
relies on — and `build_spec` returns byte-for-byte what a person pressing Run
would have sent. This is the one thing the agent needs that the rest of the
server does not: no node, no structural tools, and the panel says so.

**Money stops and waits.** Anything that spends GPU time is gated on a human
pressing Approve, keyed on the arguments rather than the tool, so a yes to four
designs is not a yes to forty. What costs nothing is not gated: `build_spec`, and
RFdiffusion3 on this machine's own `rfd3` runner. The budget
(turns, tool calls, GPU jobs) is a hard stop and counts attempts, failures
included.

**It is handed procedures, not only tools.** `web/skills/` holds twenty-two short
playbooks and sixteen longer references, each written from a campaign that cost turns. The
goal picks up to two before the first turn and the rest are listed for `load_skill`. A
conversation past about 90,000 tokens is folded without a model call, and the same call
refused three times in a row is no longer run. The same tools can be driven from Claude Code
or Claude Desktop over MCP, local only, behind the same approval gate. What every turn sends
before the conversation is about 37,400 tokens (`python3 tools/measure_tokens.py`; counted,
not billed) and a test fails above 37,500. None of it has met a real Claude API. See
[docs/skills-and-mcp.md](docs/skills-and-mcp.md) and
[docs/whats-possible.md](docs/whats-possible.md).

**The campaign is the memory, not the conversation.**

```
data/agents/<id>/
    campaign.json    goal, budget, spend, where the provider's thread got to
    events.ndjson    append-only; the browser polls it by sequence number
    notes.md         what it concluded, in its own words
    files/           its workspace
    artifacts/       what you download
```

A campaign outlives the tab, the context window and this process. If the
provider's stored thread expires the log is replayed and it carries on; if
proteinCAD restarts mid-turn the campaign reopens blocked with a note saying so,
rather than looking like it is still running.

That is the local one. **The hosted agent** has the same prompt, the same tools
and the same geometry code, and differs in where things live: campaigns are in the
browser's IndexedDB, keyed by account; the GPU is the hosted one, under your
quota; landscapes are scored geometrically only; and closing the tab stops it
between steps, to be resumed later. The table is in
[docs/ai-agent.md](docs/ai-agent.md#two-agents-one-design).

## The Python side

The server is standard library only and is meant to be built on:

| route | |
|---|---|
| `GET /api/health` | status, what is cached, which runners exist |
| `GET /api/structure/{id}` | fetch a structure (samples → cache → RCSB) |
| `GET /api/structure/{id}/summary` | parse server-side, report contents |
| `POST /api/analyze` | measure posted atoms |
| `POST /api/session` | accept the viewer's scene description |
| `POST /api/design` | queue a design job |
| `GET /api/jobs`, `GET /api/jobs/{id}` | job state and progress |
| `GET /api/jobs/{id}/designs/{n}` | one result, as a PDB |
| `POST /api/jobs/{id}/cancel` | stop one |
| `GET /api/design/options` | every protocol and setting this build offers |
| `POST /api/design/validate` | check a spec and queue nothing |
| `POST /api/fold`, `/api/jobs/{id}/designs/{n}/fold` | stage two, over a file or a design |
| `POST /api/placer`, `/api/jobs/{id}/designs/{n}/placer` | score a site |
| `POST /api/predict`, `/api/jobs/{id}/designs/{n}/predict` | predict a complex |
| `GET /api/jobs/{id}/designs/{n}/complex` | a design with its target, in one frame |
| `GET /api/map/{id}`, `/meta` | an EMDB map, and its metadata |
| `GET /api/gpu` | the on-demand instance: state, endpoint, when it stops |
| `POST /api/gpu/start`, `/stop` | warm it up, or stop paying for it now |
| `POST /api/landscape`, `GET /api/landscape/{id}` | scan a rotation; read the curve |
| `GET /api/agent` | is the agent configured, what can it do, which campaigns |
| `POST /api/agent` | start one |
| `GET /api/agent/{id}?since=n` | the campaign, and everything new since `n` |
| `POST /api/agent/{id}/message` | say something to it |
| `POST /api/agent/{id}/decide` | approve, decline, or raise the budget |
| `POST /api/agent/{id}/cancel` | the kill switch |
| `POST /api/agent/check`, `/model`, `/effort` | test the key; choose a model, an effort |
| `GET /api/cloud`, `POST /api/cloud/token` | borrow the hosted GPU |
| `GET /api/agent/{id}/artifacts/{name}` | a design it saved, as a file |

Adding an endpoint is one function:

```python
# proteincad/api.py
@route("POST", "/api/fold")
def fold(request):
    sequence = request.json["sequence"]
    return {"pdb": my_model.predict(sequence)}
```

and one call from the browser:

```js
const result = await fetch('api/fold', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ sequence }),
}).then((r) => r.json());
await app.loadText(result.pdb, 'designed.pdb');
```

`app.session()` serialises what the user is looking at — structures, chains,
sequences, the current selection, transforms and the camera — which is the
context a design model usually needs. `proteincad/structure.py` reads PDB and
mmCIF server-side without dependencies; swap it for gemmi or biotite when the
real work starts. `proteincad/analysis.py` holds the example computation
(centre of mass, radius of gyration, inter-chain contacts) and marks where a
model call goes.

Add scientific dependencies under `[project.optional-dependencies]` in
`pyproject.toml` rather than to the server itself, so `python3 -m proteincad`
keeps working on a bare machine.

### Configuration

Nothing that varies between a laptop, a Colab session and a web server is
written into the source. Everything below has a default, can be set by
environment variable, and (for the common ones) by a command line flag:

| | |
|---|---|
| `PROTEINCAD_HOST` / `PROTEINCAD_PORT` | where to listen (`127.0.0.1:8080`) |
| `PROTEINCAD_DATA_DIR` | structures, cache and job output |
| `PROTEINCAD_COMPUTE_URL` / `_TOKEN` | the GPU endpoint, if any |
| `PROTEINCAD_MAX_DESIGNS` | cap on designs per job (32) |
| `PROTEINCAD_ALLOW_REMOTE_CONFIG` | let the browser set the endpoint (off) |
| `PROTEINCAD_EC2_INSTANCE` / `_REGION` | a GPU instance to start on demand |
| `PROTEINCAD_EC2_TOKEN` / `_PORT` | how to reach the worker on it (`8000`) |
| `PROTEINCAD_EC2_IDLE` | minutes idle before it is stopped (20) |

The full EC2 list, including addressing and boot timeouts, is in
[`deploy/aws/README.md`](deploy/aws/README.md) and `proteincad/config.py`.

`proteincad/config.py` is the only file that knows these exist. The front end
only ever calls relative URLs (`api/…`), so it does not care what host it is
served from.

One exception, and it is the one that bites: `web/config.json` belongs to a
*deployment*, and a checkout that has deployed one is still holding it. Serve
that folder from `python3 -m proteincad` and the viewer calls the API Gateway
named in it rather than the server in front of you — so every route this server
has that the deployment has not reads as a missing feature. The server says so
at startup and hands you a URL with **`?local=1`** on it, which ignores the file
for that tab. `tools/preview_hosted.py` is the case where you do want it honoured.

Two things to set before putting this on a public site: bind to the interface
you mean with `PROTEINCAD_HOST`, and leave `ALLOW_REMOTE_CONFIG` off so a
visitor cannot point your server at an endpoint of their choosing.

That said — `server.py` has no authentication, by design. It is a single-user
server. Do not put it on the open internet and expect the two settings above to
make it safe; use
[`deploy/aws/SERVERLESS-DEPLOY.md`](deploy/aws/SERVERLESS-DEPLOY.md), which puts
a real one in front.

## Campaign memory

What a fresh agent session should know, without reading a transcript. Each
`campaigns/<id>/` holds `goal.yaml` and three layers:

| file | what it is |
|---|---|
| `journal.jsonl` | append-only record of runs, verdicts, lessons, decisions (schema v1) |
| `ledger.json` | derived from the journal, one row per attempt; queries re-derive it |
| `brief.md` | rewritten, never appended; the one file read at session start |

```sh
./campaign new <name> --goal goal.yaml   # keys: goal, and optionally id, metric, better
./campaign log -c <id> < records.json    # one object, an array, or JSON lines
./campaign query --goal G [--tried | --failed | --best N]
./campaign brief -c <id> [--write]       # --write reads stdin
./campaign dedupe spec.json              # prior rows for this spec, else nothing
```

Two rules are enforced. A run or verdict with no code revision stays out of the
ledger, and a brief over 2000 tokens is neither written nor printed. The token
count is an estimate that leans high, not a tokenizer.

A cloud run without `outputs.worker` is `unrecorded`. A local run is stamped
with the checkout at the time it is logged. `rotary-motor` was seeded from 42
October cloud jobs, none with a code revision, so its ledger is empty.
The agent workflow is in [CLAUDE.md](CLAUDE.md).

## Tests

```
python3 tools/preview_hosted.py # not a test: the hosted app on localhost, with
                                #   stand-in AWS. Ctrl-C tidies up after itself
node tools/check.mjs            # core model, parsers, selection, specs,
                                #   CCP4 maps, EMDB ids, surface area,
                                #   the unfolding landscape against ubiquitin's
                                #   known exchange pattern, and the in-browser
                                #   rotational landscape against the same
                                #   fixture curve the Python is held to
python3 tools/check_server.py   # reader, analysis, API, design jobs,
                                #   the option catalogue, the EC2 lifecycle, the
                                #   EMDB cache, and rotational landscapes against
                                #   assemblies whose symmetry fixes the answer
                                #   in advance
node tools/check_agent.mjs      # the agent as it runs in the page
node tools/check_bob.mjs        # Bob, against a stand-in DOM
python3 tools/check_agent.py    # the agent loop against a scripted
                                #   provider on loopback — the approval gate, the
                                #   budget, replaying a campaign whose stored
                                #   thread expired, the file boundary, and the
                                #   node sidecar against real structures
python3 tools/check_dock.py     # docking: finding a ring, the assembly that comes
                                #   back, the install, both agents. --run docks for
                                #   real where RPXDock is installed
python3 tools/check_boltz.py    # Boltz-1: the spec, the files it reads and the
                                # ways it fails, against a stand-in program
python3 tools/check_cloud.py    # the Lambda API, quotas, ownership,
                                #   the launch lock, zone fallback, on-demand
                                #   weights and the queue worker — against
                                #   stand-in AWS
python3 tools/check_ligandmpnn.py  # LigandMPNN, against a stand-in program
python3 tools/check_prodit.py   # ProDiT: the plan, the config it writes, the
                                #   refusals. It has never run, so this holds the
                                #   code to upstream's source, not to its output
python3 tools/check_dynamicmpnn.py  # DynamicMPNN, the same
python3 tools/check_bioemu2.py  # BioEmu, the same
python3 tools/check_mutate.py   # point mutation (and node tools/check_mutate.mjs)
python3 tools/check_shift.py    # a mutant against its wild type, over sampling noise
python3 tools/check_molprobity.py  # the clashscore: what it counts, refuses, installs
python3 tools/check_geometry.py # the `cctbx` backend row (check_cctbx.py: the validator
                                #   under it)
python3 tools/check_campaign.py # the campaign journal and what it may cite
python3 tools/check_licences.py # every licence block is written down
python3 tools/export_agent_tools.py --check   # web/agent-tools.json is current
python3 tools/export_skills.py --check        # so is web/skills/index.json
python3 tools/check_pins.py     # asks PyPI whether every pinned dependency exists
python3 tools/check_stack.py    # the rendered CloudFormation, once
                                #   `cdk synth` has made one. Skips if it has not

node tools/calibrate_opening.mjs # not a test: fits the unfolding model's one
                                #   free coefficient on ubiquitin and prints
                                #   what it then predicts for nine proteins it
                                #   was not fitted to, with the error
```

No AWS account and no boto3 is needed for any of them. The stand-ins live in
`tools/fake_aws.py`, small enough to read, which is the point: what the code is
asserted to do to DynamoDB, S3, SQS and EC2 is written down in a form you can
hold against an IAM policy.

The first covers real structures: crambin (disulfides, secondary structure both
from records and computed), haemoglobin (four chains, haem ligands, distance
selections, COMPND components and the sequence-identity fallback with those
records stripped), a B-DNA dodecamer (nucleic classification), ubiquitin as
mmCIF, and the 335k-atom motor (mmCIF entities, timing budgets). Files under
`data/cache/` are optional — checks that need them are skipped with a note.

```bash
curl -o data/cache/4hhb.pdb https://files.rcsb.org/download/4HHB.pdb
curl -o data/cache/1bna.pdb https://files.rcsb.org/download/1BNA.pdb
curl -o data/cache/1ubq.cif https://files.rcsb.org/download/1UBQ.cif
curl -o data/cache/7cgo.cif https://files.rcsb.org/download/7CGO.cif
```

## Publishing it

`web/` is the deliverable. There is no build step and no export folder: the app
is plain ES modules with a checked-in three.js and an import map, every path in
it is relative, and what `python3 -m proteincad` serves is byte-for-byte what a
static host serves. Copy the folder anywhere that can serve files.

It is vendored into the Adumbra website at `public/proteincad/`, reachable at
`/proteincad/` — which is why the relative paths matter: an absolute `/src/…`
would resolve against the site root and 404 on every asset.

```bash
tools/push-adumbra.sh            # check, then transfer
tools/push-adumbra.sh --check    # check only, change nothing
```

The checks are a contract test. The site adds a mobile layout and a link home
in files of its own (`adumbra.css`, `adumbra.js`), re-applied after every
transfer and coupled to a handful of names here: the classes `.workspace`,
`.topbar`, `.panel.left`, `.panel.right`, `.panel-head`, `.group.right`,
`.no-left`, `.no-right`, `.btn`, `.dialog`, `.shortcuts`; the ids
`#collapse-left` and `#collapse-right`; and the custom properties `--line`,
`--text`, `--muted`, `--radius`, `--accent-dim`. Renaming one of those breaks
the site's layout silently, so the script refuses to transfer without them.

Without the Python server, fetching by PDB id falls through to the RCSB
directly and an EMDB id falls through to the EBI, so loading structures and
maps, rendering, selection, measurement and export all work from a static host —
and so does the Motion tab, because the geometric scan runs in the browser, and
the agent's own tools. Only the Design tab, and the agent's GPU jobs, need an API
behind them, and say so.

## Known limits

- The first model of an NMR ensemble is shown; alternate locations other than
  the first are dropped.
- A density map over about eight million voxels is block-averaged down to fit,
  so EMD-25576 is shown at 2.1 Å per voxel rather than its deposited 1.05. The
  tree says so. Nothing fits a model into a map here: a map can be moved by
  hand against one, but there is no refinement and no correlation score.
- mmCIF assembly operators (`pdbx_struct_assembly`) are not applied — what you
  see is the asymmetric unit as deposited.
- Export writes PDB only, so structures above 99,999 atoms or with chain ids
  longer than one character are renumbered and remapped on the way out.
- Surfaces are Gaussian, not solvent-excluded, and coarsen automatically on
  large structures.
- The unfolding landscape's absolute free energies are worth less than its
  ordering, and its global stability is worth least of all — about 9 kcal/mol
  RMS against proteins it was not calibrated on. Both models also assume the
  structure as deposited is the folded state and that nothing is holding it
  together but itself: disulfides, bound ligands, metals and membrane
  insertion are all invisible to them, so a disulfide-stapled loop or a
  Zn-clamped finger will read as floppier than it is.
- The ensemble model's folding units are cut at secondary structure boundaries
  and capped in number, so on a chain of more than a few hundred residues each
  unit is large and the per-residue resolution is correspondingly coarse. Its
  global-unfolding reference also stops meaning much on a multi-domain chain,
  which does not unfold as one thing.
- The folding check superposes a prediction onto the backbone. It reports
  self-consistency, so it tells you whether the sequence folds — not whether it
  binds. `predict` reports an interface confidence, which is closer, and is still
  not an affinity.
- A dock's score is RPXDock's and not an energy. It compares docks of the same parts
  with the same table, and the tables that fit in an ordinary machine's memory see
  helices only: a beta protein has nothing to score with.
- Boltz-1 here fetches no alignments and takes no templates, so a natural protein
  is predicted much worse than a designed one, and the published screen for a
  two-state design (predict the sequence against each endpoint as a template)
  cannot be run with it. Boltz-2 takes templates and is wired, and has never run:
  its weights are not published.
- The sequence step sees a ligand only if it is LigandMPNN, which `auto` picks
  where the machine has it. The one on the hosted GPU has not been run yet, and
  ProteinMPNN, the fallback, cannot see one: for a design built around a ligand,
  say which ran, and the residues that touch it are worth holding.
- The mechanics read off a rotational landscape are only as physical as the
  scorer under them. With the geometric backend they are in arbitrary units, so
  ratios within one design mean something and the absolute numbers do not; the
  `physical` conversion to pN nm and pN stays empty unless the scan was scored
  in kcal/mol, which means PyRosetta, which means the local build. They are also
  rigid-body derivatives — nothing repacks as the part turns — so every
  stiffness and barrier is an upper bound.
- The elastic-network modes are Cα-only with uniform springs, capped at 6,000
  residues, and their eigenvalues are ratios rather than energies: there is no
  spring constant fitted to anything, so a frequency from them compares with
  other modes of the same structure and with nothing else. The lowest modes are
  what the model is good for; the higher ones are increasingly an artefact of
  the cutoff. They are not drawn in the Motion tab — the agent reaches them and
  the panel does not.
- `find_placement` searches three parameters in the cylindrical frame of a
  measured axis, not six rigid-body degrees of freedom, and ranks by packing
  rather than by an energy. For a part that belongs on an axis those three are
  the arrangement; for anything else it is the wrong search. It is reachable
  through the agent only.
- The two-state morph is a straight-line interpolation between two structures,
  not a pathway: the intermediate frames are a picture of the difference and
  not conformations the protein passes through. `path strain` quantifies how
  much of a cartoon they are. It also needs both states as real structures —
  there is nothing here that predicts the open state from the closed one.
- `site_competition` settles whether two binders target one site. It does not
  settle which binds tighter: there is no energy function here without
  PyRosetta, and the tethered-latch-against-free-key comparison needs an
  effective-concentration term that is a property of the linker and is not in
  the coordinates. It is reachable through the agent only.
- ESM3-open has no target-conditioned binder protocol, because the open model is
  trained on single chains. It scaffolds a motif, folds, inverse folds and
  resamples; it does not design against a surface the way RFdiffusion's binder
  protocol does. A multi-chain prompt is reachable and is not a protocol.
- Proteina-Complexa runs a single pass. The searches its paper measured —
  best-of-n, beam search, FK steering, MCTS — are scored by an AlphaFold2
  multimer reward, and no AF2 parameters are published here, so asking for one
  is refused with that reason. The engine is installed with upstream's own
  `--minimal`, which is their name for the same line.
- An ESM3 design is placed in the scene by superposing the motif it was given
  back onto the copy you are looking at, so a protocol with no motif — de novo,
  or structure prediction from a typed sequence — comes back in the model's own
  frame. The design says which of the two happened, and reports how far the
  motif landed from where it was asked to be.
- ESM3 runs either from the open weights on a GPU here or over
  EvolutionaryScale's API with a token, and the second needs no GPU at all —
  see *The same model, without the weights or the GPU* above. The API path can
  also reach the larger models by name, which are a per-token bill rather than
  a card you already have; `esm3-sm-open-v1` is the default because it is the
  one that is free and the one whose weights also run locally. Over the API the
  sequence leaves the machine, so the offline container keeps the local path.
- Fold conditioning is offered in full but not made easy: it needs `_ss.pt` and
  `_adj.pt` scaffold files generated in advance on the GPU machine by
  RFdiffusion's own `helper_scripts/make_secstruc_adj.py`. The panel takes the
  paths; it does not make the files.
- A design from a protocol with no target comes back in the model's own frame
  rather than placed in the scene — there is nothing to place it against.
- The first design of a session on EC2 waits a minute or two for the instance to
  boot, and on the hosted deployment about three minutes for one to be created. Pressing **Start** in the GPU section while the design is still being
  set up hides that; nothing else can.
- The EC2 worker is reached over plain HTTP with a bearer token, so its port
  must be restricted to the app's address in the security group. Put the app in
  the same VPC and use `PROTEINCAD_EC2_ADDRESS=private` if that matters.
- One card, one job at a time. The queue already serialises, and the worker
  holds a GPU lock. The hosted deployment can add a machine with no card for site
  scoring, and nothing else.
