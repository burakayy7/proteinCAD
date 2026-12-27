# ligandmpnn-usable

Goal: LigandMPNN usable by a person (panel) and by the agent across the design workflow, locally and hosted

## What we believe now

- **Local, it works (20 Dec 2026).** The 30 Nov environment was gone, so `colab_worker.py setup --only ligandmpnn` rebuilt it (py3.12, torch 2.16, rc-foundry 1.0.0, 1.6 GB + 44 MB). `tools/check_ligandmpnn.py --run`: 136 of 136, 13 of them the real model.
- **The agent reaches it** (MCP `fold_design runner=ligandmpnn sequencer=ligandmpnn` on 4HHB chain A): `HEM x4, PO4 x2` seen, `ligand_confidence` 0.70, `folded: false` (this runner never folds; the check is a second GPU job).
- **A person could not, until 20 Dec:** the panel only offered "sequence" on a finished design job. `web/src/ui/design.js` now has "sequence what is loaded" (structure, chains, hold from selection, tie) -> `foldStructure` in `web/src/app.js` -> `POST /fold`, the agent's own route. Run in real Chrome, same context seen. **web/ only, not pushed.**
- **Hosted: weights ARE published** (S3 manifest lists `ligandmpnn` since 1 Dec 20:01; all four .pt files present, sizes match the manifest, read 20 Dec), core image build-6 (2 Dec) is newer than the last `colab_worker.py` edit, Lambdas redeployed 20 Dec, `/fold` exists (401 not 404). **CodeBuild logs of build-5 and build-6 print `LigandMPNN imports and builds`** (CPU build host). **No hosted LigandMPNN job has run since the 1 Dec failures**; CUDA and a real job are the only unknowns. A report that says the weights were never uploaded is stale: check the manifest first.

## What failed and why

- 1 Dec hosted failures (3 jobs, 32 s): weights not yet published; fixed that evening. Docs said otherwise until 20 Dec.
- The four local verification jobs of 20 Dec could not be logged: they ran before `dedupe` and the queue keeps no spec. Write spec.json first next time.
- The app's job builder drops PDB `LINK` records, so the haem-bound His is designed, not held. On 4HHB chain A the model re-chose His 87 in 16 of 16; no other chain measured.

## Open questions

- First hosted job: `fold_design file=4hhb.pdb sequencer=ligandmpnn` on a started T4. Costs GPU; needs owner approval. Read `ligandmpnn_status` first.
- `omit` (e.g. no Cys), per-residue `bias`, and temperature beyond `samplingTemp` are not exposed to the agent or panel. Changes Bob's tool surface: plan to the owner first.
- Does `ligand_confidence` mean anything on a diffusion-drawn pocket, and which noise for it? Never measured.
- A `LINK`-preserving job builder (residues are renumbered in `build_fold_spec_for_text`, so LINK numbers must follow).
