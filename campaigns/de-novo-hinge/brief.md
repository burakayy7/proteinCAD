# de-novo-hinge

Goal: A de novo two-lobe hinge in one chain, built by construction, then gated with zinc

Rounds 1-3 ran in the browser (Bob campaign `3e82c1be758f8e5c`, 20 Dec 2026, 10 GPU jobs, no
ion). A later agent ran about eight more rounds to 31 Dec and reported a five-gap diagnosis;
`research/hinge-v2/agent-needs-audit.md` checks it against the tree. No worker hash was
captured here, so none of it is in this ledger.

## What we believe now

- **Design a COMPETITION, not a bridge.** Published de novo switches work by displacement: the
  stimulus competes away something already holding the protein shut. Rounds that added the
  stimulus on top of an intact interface (182 lobe-lobe contacts with no ligand present) bought
  no motion, and every null since has that shape. This brief has said the narrow version since
  16 Dec ("the site must NOT survive in the open state; read `across_split` FIRST") and eight
  rounds re-derived it: **put displacement in the definition of the object at the top of the
  prompt, not in the route.**
- **Excavate the pocket into ONE domain and add the mobile element against it afterwards.** A
  gap between two pre-made lobes is a hole, not a pocket (1AKE: static core 254 contacts,
  mobile 205, the LID gripping through 9 of its 40 residues; ours ran 100/0 then 11/89).
- **Diffuse the second part AGAINST the first** (RFd3 `binder`, hotspots on the closing face).
  Still never run, across every round. It is what both of the above need.
- **Two-state tied sequence design RUNS today** (`fold_design` with `states`, per-state
  weights): the obstacle is that its preference signal sits at the noise floor. On the 40-degree
  calmodulin hinge, weight -0.5 was indistinguishable from its shuffled control and -1 beat the
  control only just while the design's own score went 0.938 to 3.545. DynamicMPNN was trained on
  the question but returns NO score, so the preference would still be ProteinMPNN's.
- **`separate: true` and a real interface are compatible; aim at 21-26 A centre to centre** (bar
  20.3 A for Rg ~11.3 lobes, touching at ~29 A, 180-290 square angstrom patch). Round 2's
  failures sat at 19.6 A, past touching.
- **Select on the arrangement gate, do not test for it afterwards** (0 of 3 on a loosely
  contacting backbone, 2 of 3 on a well-packed one) -- but it is the test for a CLOSED state an
  ion must stabilise, and not a failure for a trigger-free hinge, where a joint free to turn is
  the point.
- **Gates are calibrated both ways.** Calmodulin 1CLL (control, read-only, the OPEN form):
  separation 37.8 vs bar 21.36, `best_mode_overlap` 0.9911 vs typical 0.8216, collectivity
  0.7181. Decoy split inside one lobe: `separate: false`, 0.23-0.31. Collectivity is a LABEL.
- **Fold one chain per job**; a four-chain file returned `folded: false` on every sequence and a
  two-chain two-state file left architecture and hinge unmeasured on the only design that
  mattered.
- **Read the S3 weights manifest, never a status line.** LigandMPNN has been published since
  1 Dec 20:01; two separate reports called it missing from a stale document.

## What failed and why

- Zinc conjunction 0 of 52 (~1 in 2,100); calcium hinge 6 of 6 failed `architecture`; `min_contacts: 80`
  gave 0 clash-free of 2717, which is two lobes folded in isolation having no complementary faces.
- Round 3's two-state job was handed a state already 0.07 A inside the bar (20.08 vs 20.15).
- Three campaigns planned against a misread GPU-job cap. The Bob chat box hardcodes 4 whatever
  the prompt approves (`web/src/ui/bob.js`); fixed on `claude/project-thread-22b37n`, not merged.
  **Start a campaign from the Agent tab, where the budget is a field.**

## Open questions

- What is "Mosaic"? Not in the tree at `f1cd3f3`, and `validate_spec` refuses unknown engine
  names outright. Settle this before anyone debugs its routing.
- DynamicMPNN: a second torch and an unbuilt image layer, plus five checkpoints with no licence.
- Boltz-2 (6.2 GB unpublished, bf16 so an L4 not a T4) and BioEmu-2 (refused under 80 GB VRAM;
  both cards here are under it). BioEmu is the only thing in this stack that would hold a
  population, which is the gap everything else declines to compute.
- Can a latch be displaced by an ion rather than stapled by one? Unrun, and it is the campaign.
