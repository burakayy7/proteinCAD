# What proteinCAD can do, and what has actually run

Checked on **29 November 2026** against the code, the AWS account and the hosted
job table. Every other document says how a thing works; this one says whether it
has ever worked, so a claim of "unrun" lives in one place and can be corrected in
one place.

To re-check it: `deploy/aws/status.sh` for the deployment,
`AWS_PROFILE=proteincad python3 tools/why_rfaa_failed.py` for the last ligand
job, and the job table itself for everything else. Job records expire after 30
days, so absence from the table is only evidence about the last month.

## Running in the browser, with nothing behind it

| | |
|---|---|
| Structures and EMDB density maps | works, on the website and locally |
| Styles, selection language, measuring, moving, rings, export | works |
| Local unfolding landscape (two models) | works |
| Rotational landscape, geometric score, 1-D and 2-D (`rise ±`) | works |
| Two-state slider | works |
| Known conformational shifts — the other state found, the hinge measured, the shift animated | **built and measured 24 Dec, driven in a browser 26 Dec, live.** Two deposits of one protein are paired by sequence (`core/align.js`), their crystallographic copies collapsed, split into quasi-rigid domains (`core/domains.js`) and carried between along each domain's screw axis with the linker relaxed (`core/transition.js`); `web/data/known-states.json` is 20 verified pairs and `io/partners.js` finds others by sequence from the RCSB. **Seen:** 1312 checks over seven node suites; all 20 curated pairs through the whole pipeline (`check_known_shifts.mjs`); rotations against the literature — glutamine-binding protein 56.4° against DynDom's 55.7° on the same two entries, maltose-binding protein 36.0° against 35°, alcohol dehydrogenase 9.7° against 10°, adenylate kinase's LID 54.5° against ~51.8°, with domain boundaries on the published hinges; the straight line's chord artefact predicted to six figures (cos 20° = 0.939693, measured 0.939692) and removed (maltose-binding protein's worst Cα bond 2.67 Å off on a straight line, 0.33 Å on the screw path; fewer new clashes on every pair); `frameAt` 0.041 ms for 1065 residues. **The honest half:** the only test that can fail against nature — does the path pass nearer a deposit nobody built it from than the nearer endpoint does — passes for maltose-binding protein (13 of 17 deposits) and is **inconclusive** for adenylate kinase, whose 25 other deposits are all at one end or the other. Rigid-domain against straight-line is a wash in that test, because two paths with the same ends differ only in the middle and almost nothing is deposited there. Panel: the Motion tab's two-state landscape rebuilt as "Conformational shift" (find the other state, what moved, animate with Play, colour by domain or by distance moved, the hinge axis drawn through the molecule) plus one offer line in Inspect, checked by `check_shift_ui.mjs` (122, fourteen mutation-tested). Agents: `other_states`, `conformational_shift` and `shift_frame` on both agents, round trip tested through `measure_structure` and `stereochemistry`; the prompt ratchets were re-baselined 36,000/50,000/5,000 -> 37,500/53,000/5,300 after moving four manuals into references (the reason is recorded in `check_agent.py`). **Seen in a browser, 26 Dec:** on the live site and on a local copy — one press on 4AKE's "show the shift to 1ANK" fetched, paired, decomposed, coloured by domain, drew the hinge rod (49.7°, 54.5°) and opened the panel; the slider and Play animate the cartoon in the 3D viewer (0 → 1 → back, ping-pong, ~0.12 per 250 ms) with a clean console; the three agent tools ran through `runTool` in the page and wrote a 281 kB midpoint PDB; a live RCSB sequence search ran at last (1CRN → 1CCM, 1CCN, 1CNR at 97.8%). **Two defects only looking could find, both from one cause and both fixed 26 Dec:** the curated offers name the chains, so the match is restricted up front and no crystallographic copy is ever *listed* — whereupon the panel read 4AKE's chain B as a numbering problem ("more than a quarter did not pair") and the scene left that chain on screen, standing perfectly still beside a lid swinging 25 Å. Both now keyed on which chain entries were compared rather than on a `copies` list that the restricted path never builds. **A frame has been through MolProbity (26 Dec). It failed, and was fixed.** Chain A alone scored a clashscore of 15.6 at t = 0 and 14.4 at t = 1 -- the deposits -- but **134.9 at t = 0.5**: side chains were interpolated as free atoms, so a residue whose rotamer differs between the two deposits collapsed through the middle. 179 of the 2919 bonds that are a bond at both ends were over 20% wrong at the midpoint and A36's guanidinium CZ-NH1 measured 0.17 A against 1.33 in both crystals. The 446 "new clashes" the panel had always printed were this, read for two days as ordinary morph noise. `web/src/core/sidechains.js` now carries every atom that is not N, CA or C on its residue's own frame and turns it about its own chi bonds, the carbonyl oxygen included, so bond lengths and angles are the deposit's exactly at every frame by construction. **After: 1 bond of 2919 over 20% wrong (a proline pucker at 77%), ARG36 at 1.34 A, clashscore 15.6 -> 54.9 -> 14.4, new clashes 422 -> 209** against the straight line's unchanged 544; over all 20 curated pairs 4645 broken bonds of 107871 (4.31%) -> 428 (0.40%). The endpoints did not move, the straight line is bit-identical, the backbone measures are unchanged, and a frame costs 0.18 ms instead of 0.04. 13 checks in `check_transition.mjs`, six of them mutation-tested. **Still open:** N, CA and C are themselves placed by the Cartesian remainder, so a very non-rigid pair can still pull a backbone bond (137 of the remaining 428 are 1SU4->1IWO); and 54.9 is not 15 -- whole side chains still pass through each other mid-swing, which no two-endpoint interpolation avoids without repacking. An intermediate frame is not a structural model. No frame has been through a force field. Pushed to adumbra as `447f058`; the two 26 Dec fixes are **not pushed yet** |
| Torque, step, work, stiffness, axial force and travel | works, in the scorer's units: arbitrary unless PyRosetta scored the scan |
| Normal modes, placement search, switch checks | works, **through the agent only**; there is no panel |
| The agent, on the website | works, in the page, with your own OpenAI or Anthropic key |
| The GPU is closed to everyone but the owner | **deployed 20 Dec (the live `/health` now answers `open_to_public: false`, and the Lambda's code in S3 is from 00:39 that morning); tested on stand-ins first.** Guests (any address not on `proteincad:owners`, an unverified one, or a token with no email) get a 403, before anything is counted, queued or started, on every route that spends: jobs, folds, placements, predictions, docking, machine start (GPU and CPU), retire, and weights download. The page reads `quota.closed` and `quota.notice`, disables Run, and says so; `GET /health` carries `open_to_public` for the signed-out page; the agent plans a campaign with 0 GPU jobs and its prompt treats the 403 as a wall. Seen: `check_cloud.py` (1006, with mutation tests: removing the gate, and one route forgetting the tier, each fail it), including that nothing is queued, stored, charged or launched for a refused guest, that the owner is unaffected, and that unset, empty, negative or unreadable guest numbers fail shut; a source check that every route on the submit function reads the caller's tier; `check_stack.py` (240) on the rendered template (owner list non-empty and equal on both functions, guest allowances 0, mutation-tested with an empty list and an open number); and real Chrome against the real handler: a stranger sees Run disabled with the server's sentence, the owner sees `0 of 20 jobs today` and Run unblocked. **Not seen:** a real Cognito token (the email claim is the stand-in's), or a stranger's request to the deployed API (only `/health` was read). **Not built, on purpose:** "enter your own AWS key": the worker, queues and weights live in this account's stack, and a public page should not hold a stranger's AWS credentials. A guest still costs storage (up to 250 MB) and a few API calls; `openSignUp=false` stops even that |
| Bob chooses how many designs a job holds; a job that cannot beat the hour is refused before it starts | **written and tested on stand-ins 20 Dec; not deployed, and the prompt/playbook change is not pushed.** The count was 8 for everybody (`maxDesigns`, a first-commit guess from when the site was open to anyone; no measurement is recorded). An owner with `ownerQuotas: off` now gets `ownerMaxDesigns` (64), threaded from every spending route through `clean_spec(spec, tier)`, which defaults to the public eight. `design.unfinishable`, the time-wall refusal the local agent had, is now shared and also runs in the hosted `clean_spec`, so the Design panel and the page's agent (which had no such guard at all) get it, and a free `build_spec` finds it. The API reads the worker's `jobTimeout`. Seen: `check_cloud.py` (1065; 7 server mutations, one initially uncaught and then fixed, plus an AST check that every `clean_spec` call names a tier), `check_stack.py` (4 more mutations), `check_agent.py` pinning the prompt's per-design seconds to `estimate_seconds`. **Not seen: a real owner job above 8 designs on the live API; any job on the engines with no estimate above 8 (RFdiffusion3, RFdiffusionAA, ESM3, Proteina), where the worst case is one hour of one card with nothing returned; a real model choosing a count from the new rules.** The 17 Oct calibration is one point on one T4: the estimate is order-of-magnitude. |
| The owner has no personal GPU cap, and the agent is told to be the cap | **written and tested on stand-ins 20 Dec; not deployed, and the page and prompt changes are not pushed.** `proteincad:ownerQuotas: off` (in `cdk.json`) lifts `dailyJobs` (20), `concurrentJobs` (2) and `machineStarts` (5) for a verified owner only, and only when the value is exactly `off` and an owner list exists; any other spelling, an empty list, a guest, an unverified or email-less token keeps the caps. `globalDailyJobs` (100) and `globalDailyLaunches` (20) still bind the owner, and the waker, a loop, keeps its own start cap. `GET /jobs` then says `unlimited: true` with `null` limits; the page reads that and `fitBudget` keeps the campaign's `gpu_jobs` budget instead of planning zero jobs from `Number(null)`. The prompt's "if you are unsure whether to spend a job, spend it" is replaced by `YOU ARE THE CAP` and five playbooks carry spend rules. Seen: `tools/check_cloud.py` (1041, 35 new, over fake DynamoDB and EC2, with seven mutations each caught), `check_agent.mjs`, `check_agent.py`, the rendered template through `tools/check_stack.py`. **Not seen: a real owner request to the deployed API after the deploy; a real model reading the new rules, so whether it spends less, or too little (a placeholder, or asking leave for a justified job), is unmeasured.** |
| A machine on the 15 Dec AMI never said ready | **found 20 Dec by watching a machine boot; boot script fixed and tested, not deployed.** The stack asks for the `latest` Deep Learning AMI at deploy time, so the 19 Dec deploy moved launch template 17 from the 13 Nov image to the 15 Dec one (the boot script was byte-identical). On it a bare `python3` is a 3.11 in `/usr/local/bin`, ahead of the `/usr/bin/python3` (3.10) that `proteincad-sqs.service` runs, so `python3 -m pip install boto3 2>/dev/null` installed boto3 for the wrong interpreter: the worker died on its first AWS call (`No module named 'boto3'`), systemd restarted it every five seconds, the record stayed on "starting the worker" and read as dead, and the job that arrived next launched a second machine beside the first. Two machines ran 18 and 8 minutes, a third launch was refused by the 8-vCPU quota, and nothing said why. **Seen:** the traceback on a third machine's journal; `pip install boto3` for `/usr/bin/python3` by hand, a restart, then `ready` and a Boltz-1 fold job done on the T4. The boot script now installs for the unit's own interpreter, fails the boot with the reason if it still cannot import boto3, and fails it with the journal if the worker restarts three times in its first half minute; `check_stack.py` ties the two interpreters together and runs the logic against a stand-in. **Not seen:** a machine booted from the fixed script; the first of the two machines (its journal went with it, and its console shows one worker start, not a loop) |
| Campaigns and settings, kept with your account | **written, tested on stand-ins, not deployed (19 Dec).** While signed in, `web/src/agent/sync.js` saves each campaign (record, transcript, files, results, conversation) to `accounts/<sub>/campaigns/<id>/` in the bucket on presigned POSTs, with an index row per campaign; another laptop restores it on open. Seen: `check_cloud.py` (970) over fake DynamoDB/KMS/S3 (isolation, quota and guest tier, size ceilings, pagination, delete, 501 when not set up); `check_stack.py` (232) on the rendered template (only `Api` can touch `accounts/`, nothing under it expires, CORS gained `POST` and nothing else); `check_agent.mjs` (707) for upload, restore, failure and retry, over-quota, a 26 MB file, one-device-at-a-time, delete that fails, settings that exclude keys; and a **real Chrome tab against the real handler** with a stand-in S3 that enforces the policy: created a campaign, wiped every local byte, the campaign came back from the account with its file, binary file, result and conversation, another account saw nothing, delete removed the account's copy first. **Not seen:** a real S3 presigned POST from a browser (boto3 is not installed here; the bucket CORS and policy handling are the stand-in's), a real Cognito token, two real devices at once, or a bill. **A page pushed before the deploy** is quiet: a 404 (no such route) or 501 (nowhere to keep anything) from the index turns the mirror off with no error and no retries, and the panel says campaigns stay in this browser; checked with the real client against a real `Response`, not seen against the live API. The live site was in exactly that state on 19 Dec: an earlier build of this code went out at 17:08, and the deployed API answered 401 for `/account/keys` and 404 for `/account/campaigns` and `/account/prefs`. **Known edges:** two devices that both change a campaign while apart do not merge, the later save wins and the panel says so; a campaign that passes 2000 objects stops saving and says so; a theme or model restored from the account takes effect on the next load, not the first |
| Your API key, kept with your account | **written, tested on stand-ins, not deployed (19 Dec).** Three routes (`GET /account/keys`, `POST /account/keys/{provider}`, `.../delete`) on the `api` function, values sealed with a KMS key into their own DynamoDB table. Seen: `tools/check_cloud.py` and `tools/check_agent.mjs` against fake DynamoDB and a fake KMS; the rendered template through `tools/check_stack.py` (only `Api` holds the table and `kms:Decrypt`, and the check fails when `Submit` is given the key); and a real Chrome tab against the real handler over HTTP, signed in as two made-up accounts: saved, survived wiping every local byte, was invisible to the other account, and Forget removed it server-side. **Not seen:** a real KMS call, a real Cognito token, or the deployed API. Nothing is live until `cdk deploy`; a viewer pushed first falls back to keeping the key on the device |

## Design engines

"Hosted" is the deployment behind adumbra.burakayy.com. The RFdiffusion, ESM3 and
ESMFold rows ran on the classic image from 22 October, on both cards. `build-25` replaced it on
28 November, and of what is in that one only PLACER has been tried.

| engine | protocols | hosted | anywhere else |
|---|---|---|---|
| RFdiffusion | 6 | **runs.** `monomer`, `motif`, `symmetry` in the last 30 days | Colab, a worker of your own |
| RFdiffusion3 | 11 | **runs.** Three `motif` jobs on a T4 on 29 Nov, 200 steps at 140 residues: 2, 3 and 6 designs in 86, 156 and 217 s. The other ten protocols have not run on CUDA | all 11 on an Apple M4 |
| ESM3-open | 5 | **runs.** `generate` and `motif`, from local weights, 22 Nov | the `forge` API |
| RFdiffusionAA | 2 | **has never produced a design.** Five attempts, 27–28 Nov. The last got as far as building the sampler and died on a read-only cache directory. That is fixed in the code and the image has been rebuilt since; it has not been tried again | refused on a Mac |
| ProDiT | 2 of 3 | **NOT RUN. Never, on any hardware** — not on a card, not on this Mac, not installed anywhere, and neither checkpoint has been downloaded. Wired 26 Dec 2026 as `engine: prodit`: `codesign` (sequence and shape together, from a length) and `function` (the same, conditioned on GO terms); `multistate` is listed and refused. There is **no inference entry point upstream** — the repository is "for in silico research reproducibility" and `train.py --validate` is the only program — so this engine's job is a config file written from upstream's own (`prodit_plan`, then OmegaConf in their interpreter). **The fact that decides what to do with it: the structure is a C-alpha trace**, one atom a residue, so ProteinMPNN and LigandMPNN cannot read it and `fold_design` on a ProDiT design is refused by the file; what follows is folding the sequence it wrote. **Not in either image, and no weights published** — `collect_prodit` refuses, because the checkpoints have no licence at all (loose objects in a public bucket; the MIT notice covers the code and never says weights). Also read and encoded: upstream's `struct_gen` and `seq_gen` configs cannot be offered (one overrides the `setup` its own sampler reads, the other shells out to a second conda environment), the published checkpoints have no ligand head, `run_inf` gates the sampling and must be **on** while `run_metrics` gates every number upstream report and is **off** here, and `train.py` never calls `seed_everything` so a seed does not promise a repeat. **Seen: `tools/check_prodit.py`, 98 checks against a stand-in interpreter** — the plan, the request sent to the config step, the designs read back and length-checked, every refusal, the C-alpha guard, the catalogue and the install's command list. Every one says *this code does what was read*, not *this works*. See [prodit.md](prodit.md) | nothing |
| Proteina-Complexa | 3 | **has never produced a design.** One attempt, 24 Nov: `Environment not initialized`. Fixed in the code since, not tried again. Needs a `g6.xlarge`. Only `binder` has weights published | – |

## The stages after a backbone

| stage | model | hosted |
|---|---|---|
| sequence | ProteinMPNN | **runs** |
| sequence, seeing the ligand | LigandMPNN | **runs locally, by the agent and from the panel (20 Dec); run hosted once (21 Dec), on a bare chain with no ligand for it to see.** The weights have been published since 1 Dec 20:01 (the manifest lists `ligandmpnn`, read 20 Dec) and the core image `build-6` (2 Dec) post-dates the last `colab_worker.py` edit, so the 1 Dec failure below is history, not the current state; the first job to name it on the hosted machine was sent on 21 Dec (below). **20 Dec, this Mac:** the 30 Nov environment had gone, so `setup --only ligandmpnn` was run again (Python 3.12, torch 2.16, rc-foundry 1.0.0, 1.6 GB + 44 MB) and `check_ligandmpnn.py --run` passed 136 of 136. Through the MCP server the agent sequenced 4HHB chain A in 7 s (`HEM ×4, PO4 ×2` seen, `ligand_confidence` 0.70, proximal His 87 His in 16 of 16); in the real panel (Chrome, `?local=1`) the new "sequence what is loaded" control did the same in about 10 s. That control is `web/` only and not pushed. Runs on an Apple M4 (30 Nov), through the app's own job queue: sequences for a haem-bound chain and a tied ring, held residues kept, all four checkpoints, a bilayer bias. **1 Dec, the hosted T4:** three jobs naming it (Bob, campaign "when the gpu is ready, then,") each failed in about 32 s with `the weights manifest has no 'ligandmpnn'`. The code and image were current (`stale_build` and `stale_image` false); the 42 MB checkpoints were not in the bucket, which `build.sh weights ligandmpnn` puts there. No job has reached the container. **Read 20 Dec:** the CodeBuild logs of `build-5` (1 Dec) and `build-6` (2 Dec) both print `LigandMPNN imports and builds` from the image's own interpreter (a CPU build host), and the four checkpoints in the bucket match the manifest byte for byte, so the image can construct the model and the weights are where the worker looks. **21 Dec, the hosted T4, the first job (read from the Jobs table and S3, 17:06 UTC):** the agent's `fold_design` on `4HHB-chain-A.pdb` (1069 atoms, no haem) finished in 101 s with `source: ligandmpnn+boltz1`, one design, pLDDT 72.1, `rmsd_to_backbone` 3.94 A (over the 2 A bar), and `ligand_context_atoms: 0` with the worker's own note that "this file has no ligand, metal or nucleic acid, so LigandMPNN had nothing to see". So the image's `mpnn` runs on CUDA and the weights load. **The ligand path, a haem actually seen, has not run hosted.** The attempt before it, with `4HHB.cif`, failed 45 s after it started (it had waited about 200 s for the machine) with `no usable binder chain (asked for A; it holds A, C, G, H, L, M, P, S, T, V)`: an mmCIF file read as PDB columns, so the "chains" were the first letters of residue names (ALA, CYS, GLY, HIS, LEU, MET, PRO, SER, THR, VAL). The route accepts `.cif` and every line of an mmCIF atom loop begins `ATOM`, so nothing refused it. **Fixed in the tree 21 Dec, not deployed:** `design.as_pdb` converts an mmCIF to PDB atom records the way the page reads one (`auth_*` columns, first model, first alternate, quoted names), and a structure whose atoms are not in PDB columns is refused with the reason, by the fold, multi-state and placer builders and by `validate_fold_spec`. Checked on the real 4HHB atoms from that job: chain A comes out identical, field for field, to the PDB of the job that worked, and now also holds the four haems and two phosphates, which the worker's ligand-context test sees. Suites: `check_server.py`, `check_cloud.py` (a `.cif` through `POST /fold` and the spec stored for the worker), `check_agent.py` (a `.cif` in the agent's workspace); five mutations each caught. **Not seen: a hosted job on the whole converted 4HHB (the first that would show LigandMPNN a haem on the GPU), and anything after a deploy.** **1 Dec, status:** a model with no record on the machine read `absent` both when its weights were unpublished and when nothing had asked for them yet, which is what cost Bob a campaign. The machine now says what the bucket lists (`published` on its record), every model carries `availability` (`published`, `not_published`, `unknown`, or what the record already said), and `ligandmpnn_status` gives one of `ready`, `not_yet_used`, `not_published`, `image_cannot`, `fetching`, `failed`, `unknown`. Tested against the fake AWS, both ways round; not yet seen on a live machine. It runs inside RFdiffusion3's environment, so it adds no image layer. See [ligandmpnn.md](ligandmpnn.md) |
| sequence for two conformations at once | DynamicMPNN | **NOT RUN. Never, on any hardware, and not installed anywhere.** Wired 26 Dec 2026 as `sequencer: dynamicmpnn`, a third designer for stage two beside ProteinMPNN and LigandMPNN, and the only one that is given the protein more than once: `fold_design(states=[...], sequencer="dynamicmpnn")` writes one file per conformation and drives upstream's `dynamicmpnn-evaluate`. No checkpoint has been downloaded, no environment built, and no sequence designed. **Everything encoded was read off upstream's own source on 26 Dec** — `configs/evaluate.yaml`, `eval/{pipeline,inputs,sampling}.py`, `pyproject.toml`, `environment.yml`, the contents API for `checkpoints/` — and none of it has been seen to hold against the real program. **Three findings that shaped the code.** (1) **It takes exactly two conformations, not the five its README implies.** The checkpoint table says the single-chain files "support up to 5 conformational states (k=2,3,5 available)"; `evaluate.yaml` declares only `eval.targets.state1` and `state2`, and `build_request` reads those two keys by name rather than looping, so a third is silently ignored and the answer comes back designed against the first two. Three states are refused by name with that explanation. (2) **Its designs carry no score at all** — `samples.csv` is `sequence_id,sequence,length`, no likelihood of any kind; the paper's decoy-normalised numbers come from an `af3_evaluate` path that shells out to a local AlphaFold 3 this deployment does not have. So `mpnn_score` and `mpnn_confidence` are **absent** on these designs rather than zero, the designs are in sample order and not best first, and the only thing that judges one is the existing `preference` block (ProteinMPNN against each state with the design's own shuffled control) plus a fold of both states — which is `switch_evidence`'s decoy discipline and is the comparable check. (3) **There is no seed anywhere** in the config or the sampler, so `reproducible: false` on every design: the same job run twice gives different sequences. **`auto` is unchanged, including on a multi-state job**, and never picks it: nothing has run, it takes no per-state weight (so a weighted switch job would come back a compatibility sequence called a preference), and its designs have no score to sort by. What `auto` does instead is say in `sequencer_note` that it was installed and was not used. Also refused, each because upstream would do it quietly: a weight, a held residue, more than one designed chain per state, a chain of the joined file that no state claims (which is why `stateContextChains` was added beside `stateChains`), unequal state lengths, a membrane bias, and a `k2` checkpoint asked for three states. Each refusal fires in three places — the agent above the approval gate, the spec builder and `validate_fold_spec`, and `dynamicmpnn_plan` on the machine. **Seen: `tools/check_dynamicmpnn.py`, 159 checks against a stand-in entry point and a stand-in interpreter** (the plan's refusals, the exact Hydra override list, the samples reader's header check, the spec builders, the local runner and a whole job through the real queue, the hosted API's refusal, both agents' sentences word for word, and five mutation tests that break a guard and assert the suite notices); `check_ligandmpnn.py` 123, `check_agent.py` 1,385, `check_agent.mjs` 940, `check_server.py` 1,427, `check_cloud.py` 1,101, `check_stack.py` 264, `check.mjs` 715 all still pass. Every one of those says *this code does what was read*, not *this works*. **One real bug came out of running a job rather than a function:** `realized_preference` is handed `FoldGenerator.mpnn`, and a sequence-only runner has none, so a multi-state job on one died with `'NoneType' has no attribute 'score_only'` AFTER designing and lost the sequences with it. **The `ligandmpnn` runner had the same hole** and nobody had hit it, because no multi-state LigandMPNN job has run locally; it is now a sentence on every design saying no preference was measured and not to report one. A hosted job naming `sequencer: dynamicmpnn` is refused by the API with a 409 up front, without asking the machine, because no image this deployment can build could run it; `checkpoint` is a real setting but deliberately NOT in the agent's schema, since nothing has measured a difference between the five files. **Not hosted, and publishing weights would not change that:** unlike LigandMPNN it does not ship inside RFdiffusion3's package — `environment.yml` is python 3.10 with `numpy<2`, `pyg` and two compiled extensions, against rc-foundry's numpy 2.5.5 on 3.12 — so it is a second torch, a real image layer nobody has built, and `setup --only dynamicmpnn` fetches the 180 MB of weights and *prints* rather than runs the three commands that build the environment. The five checkpoints are committed in the repository with **no published sha256**, so the installer checks the git object id instead and refuses rather than inventing a hash. Code is MIT; **the weights have no licence statement of their own** and that must be settled before they are published to the bucket. Panel: listed in `sequence with` and greyed, because a panel job is one structure. See [dynamicmpnn.md](dynamicmpnn.md) |
| fold check | ESMFold | **runs.** 24 Nov: 0.45 Å / pLDDT 92 and 0.79 Å / pLDDT 95 on two designs |
| fold check | Boltz-1 | **runs.** One job, 29 Nov, over a two-state design: 53 Å from the backbone, pLDDT 71, so the design failed the check |
| predict a complex | Boltz-1 | **runs.** Four jobs, 29 Nov: two 140-residue designs, each with and without calcium, two samples a job, 89 s a job. No protein–protein interface has been predicted on it yet |
| predict a complex, or check a fold, with a template or a ligand affinity | Boltz-2 | **NOT RUN. Never, on any hardware.** Wired 26 Dec 2026 as `predictor: boltz2` and `folder: boltz2`: the same package and the same image layer as Boltz-1 (`boltz==2.2.1` IS Boltz-2's code; `--model` picks the checkpoint), so there is no image to rebuild and nothing to install. **The weights are not published** — `build.sh weights boltz2` is 6.2 GB in the bucket (`boltz2_conf.ckpt` 2.29 GB, `boltz2_aff.ckpt` 2.06 GB, `mols.tar` 1.86 GB, pinned at revision `6fdef46` with the hub's own SHA-256s) and 8.1 GB on a machine, because the archive is unpacked beside itself. Until then every route refuses it by name. **What it adds:** templates (so `switch_evidence` can take `templated_on` per prediction and report `drift_from_template`, with a templated design against an untemplated decoy refused as no control), and an affinity for ONE small-molecule ligand (log10 IC50 in µM, from a second checkpoint; refused for a protein chain, a bare ion, or a second ligand — **it is not an interface affinity and nothing here has become one**). Never chosen by `auto`, and `source` still says which checkpoint ran, because the two are not comparable. **Checked on this Mac only:** `tools/check_boltz.py`, 275 checks, against a stand-in that writes the files boltz 2.2.1 writes; the document's field names (`templates`/`chain_id`/`template_id`/`force`+`threshold`, `properties`/`affinity`/`binder`) were read from its own `parse_boltz_schema`. **Open, from the source and untested:** upstream runs Boltz-2 at `bf16-mixed` and the T4 everything here has run on is compute 7.5, which has no bfloat16; the L4 does. See [boltz.md](boltz.md) |
| score a site | PLACER | **runs; `pocket` only.** One job succeeded 30 Nov on a T4 (worker `eab185ebf93e`): site B-36, 30 samples, 3 kept, best prmsd 0.52 Å, 13 minutes from submit on a new split-boot machine. `pocket` excludes ligands, so it says nothing about a bound ion. `ligand` has not run on CUDA since the 29 Nov job failed with `KeyError: 'N'` (three libraries openbabel needs, plus a second fault that rejected most PDB entries with a ligand; both reproduced and fixed). **The fix is not in the live image:** `build-25` is from 28 Nov and the libraries were added to the Dockerfile on 30 Nov (commit `0e19270`), so `ligand` on any molecule would fail the same way until `deploy/aws/worker/build.sh image` is run; checked by dates, not by running it. **1 Dec: a single-atom ligand is refused by name at submission**, on every route that reaches PLACER, with the residues that hold it listed nearest first and `pocket` named as the protocol to use instead (a lone atom reads prmsd ≈ 0.2 wherever it is). Both protocols run on an Apple M4 over ten inputs. See [placer.md](placer.md) |
| sample an ensemble | BioEmu-2 (and BioEmu-1) | **NOT RUN. Never, on any hardware, by this build — and on no machine this deployment can start.** Wired 26 Dec 2026: a `kind: "ensemble"` stage in the worker, a plan both sides run, the reader in `web/src/core/ensemble.js` and the `ensemble_check` tool in both agents. It is in **neither image**, nothing installs it here (upstream need Linux and an NVIDIA GPU; this is a Mac), and no weights have been downloaded. **The hardware is the blocker and it is honest, not a bug:** the model card says "with an 80 GB A100 being the smallest tested device" while the README lists T4 among the cards it was tested on with no VRAM figure for any of them, so a job is refused on anything under `PROTEINCAD_BIOEMU_MIN_VRAM_GB` (default 80) — which both cards here, a 16 GB T4 and a 24 GB L4, are. The refusal quotes both sources and says the two ways to open the gate. **What HAS been checked, on this Mac, 26 Dec:** `tools/check_bioemu2.py`, 100 checks, no model involved — the plan's refusals, the gate on every machine in the catalogue (and that the setting opens it, and that an unknown instance type is not refused on a guess), the probe against a stand-in interpreter, that a job it cannot run appends **no** design, and the reader against a planted answer (calmodulin's C lobe turned 0/30/60° recovers a 3/4/2 split and three clusters; a whole-molecule rotation reads 0.00 Å; nine files and one multi-model file agree; a control that behaves like the design reads as "NOT distinguished"). **Two unknowns that only a real run settles:** whether `bioemu2` accepts the API call the worker builds, and whether anything in an image can turn its `samples.xtc` into PDB models — the worker tries mdtraj then MDAnalysis and **fails with the list** rather than substituting anything. See [bioemu2.md](bioemu2.md) |

## Putting parts together

| | model | hosted | anywhere else |
|---|---|---|---|
| dock into a ring, cage, sheet or onto an axle | RPXDock | **never run.** The routes, both images and the tables are written; none is deployed or published | every protocol on an Apple M4, 30 Nov, with the `ilv_h` table; two with `ailv_h`. `afilmv_ehl`, the only table that sees beta sheet, has never been loaded. See [rpxdock.md](rpxdock.md) |

Two things nothing here computes: an affinity, and whether a design works in a
tube.

### Criteria inside the sweep, 30 November

`find_placement` ranked arrangements by packing and returned a shortlist, which
put the caller's own criterion outside the search: the only way to ask "and the
two donors that share the calcium must end up within 5 Å" was to read the five
rows the ranking returned, measure each with `measure_interface`, and sweep
again. It now takes `require` — conditions tested on every arrangement before
the ranking.

| | state |
|---|---|
| `require` on `find_placement`: `max_distance`, `min_distance`, `min_contacts` between two named sides | in the tree, 17 checks in `tools/check_agent.mjs`. Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code and needs no deploy |

Measured on the C4 rotor fixture (`data/agents/345cad555c8642f3`), one subunit
placed against the other three, a whole turn at 30°: **192 arrangements, 83
clash-free, 60 of those** also keeping A10 at least 25 Å from C10. The
best-packing clear arrangement, score −4.88, does **not** meet that; the best
that does scores −1.85. Those two numbers are the whole point — before this, the
first one was the answer and nothing in the reply said the criterion had been
missed.

Cost: 192 arrangements with two named residues a side is 180 ms, the same as the
sweep without them. A named site against a whole chain over 3231 arrangements is
1.6 s. Two whole chains over the same sweep is 2.2 billion atom pairs and is
refused, with the spelling that is not.

## The agent

65 tools, the same set for the server agent and the browser one (`relax_structure` and `structure_energy` are server-only; the page refuses them). Twelve campaigns
from October are written up in [`report/`](../report/README.md), and their
finding still stands: of 68 structures they produced, **one** was a complete
design. A later one, on 29 November, designed a calcium hinge whose second state
was a rotation the agent had typed in; that is why `switch_evidence` exists.

### Lean prompt, automatic compaction and a stop on repeated refusals, 20 December

What it is and the figures: [whats-possible.md](whats-possible.md); how the playbooks and references are laid out: [skills-and-mcp.md](skills-and-mcp.md). Everything below was run against stand-ins and counted in characters. **No real model has read any of it, and no real Anthropic call has ever been made from this repository.**

| | state |
|---|---|
| What every turn sends before the conversation: the prompt 121 KB to 26 KB, the tool table 131 KB to 100 KB (`python3 tools/measure_tokens.py`: about 63,100 to 31,500 tokens at four characters a token; 37,430 on 26 Dec, after later prompt additions and 65 tools instead of 57: 19% above the 20 Dec figure, 41% below the 19 Dec one) | **counted, not billed.** A test fails above 37,500 tokens, 30 KB of prompt or 53 KB of tool prose. The provider's own `usage` is the figure to trust and has not been read for this change |
| Twenty-two playbooks and sixteen references in `web/skills/` (eighteen of them from this work); the prompt text moved word for word, fifteen tool descriptions moved whole into three `tool-manuals-*-reference` playbooks | a line-by-line check against the old prompt found nothing lost but what was rewritten on purpose; every backticked name, number with a unit and quoted phrase of the old prompt is reachable; the Python and the page build the same index and the same references text |
| A real model working from the lean prompt: loading the right playbook, reading a reference, not missing a rule that used to be in the prompt | **never run.** The risk is a two-state or ion goal that starts with no playbook preloaded; watch for it |
| `PROTEINCAD_AGENT_SKILLS=0` / `?skills=0` puts every reference back into the prompt | pass: the prompt is the lean one plus the references, whole; the Python and the page produce identical text |
| Automatic compaction (`proteincad/compaction.py`, `web/src/agent/compaction.js`, `PROTEINCAD_AGENT_COMPACT_AT`, `?compact=0`): a deterministic fold of the older tool calls, triggered by size or a cold cache | pass on both agents: the Python and the page fold a long log to the same lines, the trigger fires once, the off switch works, a restart rebuilds the same fold. Thresholds (90,000 tokens, 45%, five minutes, ten calls kept) are reasoned defaults, **not tuned**; whether a model does as well from the fold as from the whole thread is **not measured** |
| The same refused call three times: not run on the third, campaign stopped as blocked on the fourth (`REPEAT_*` in `proteincad/agent.py` and `web/src/agent/loop.js`) | pass on both agents, including the counts clearing on a success and on a message from the person. Built from the 30 Nov campaign that sent fifteen identical refused submissions; not seen on a real one |
| On the deployed site | **not pushed**: the page needs `web/` pushed together (prompt, tools, skills, compaction) |

### Playbooks, an MCP server and Claude's web tools, 20 December

How the pieces fit, and how to change them: [skills-and-mcp.md](skills-and-mcp.md). What is possible, where, and what it costs in tokens: [whats-possible.md](whats-possible.md). The first ten playbooks added at most about 3,300 tokens a turn; the lean prompt above more than pays for that, and whether any of it saves a campaign's cost is **not measured**. `PROTEINCAD_AGENT_SKILLS=0` (or `?skills=0`) switches them off for a comparison run.

| | state |
|---|---|
| Ten playbooks in `web/skills/` (preflight, capacity and cost, stalls, tool-gap reports, the real-design contract, goal to protocol, earlier campaigns, ion-gated hinge, build by construction, axle and ring), each carrying the owner turns or document it came from; `list_skills`, `load_skill`; the matching ones put in front of the model at the goal and at each later message, as a logged `skills` event | pass against stand-ins on both agents. The Python and the page pick the same playbooks for the same goal (`tools/check_agent.mjs` runs the Python to compare), the library lints against the real tool list, and `web/skills/index.json` is checked current by the push script |
| A real model reading a playbook and doing what it says | **never run.** Whether the playbooks reduce the owner's interventions is the thing they were written for and has not been measured. Each says so |
| The playbooks' facts (tool and argument names, thresholds, which tools refuse on the hosted site) | read against the code and the instructions; every backticked name exists. **Not** checked: that each procedure *works*, and several steps rest on engines never run hosted (said in the playbook where it applies) |
| `python3 -m proteincad.mcp` (and `./proteincad-mcp`, `.mcp.json`): the agent's tools, `start_campaign`, `approve_spend`, the playbooks as resources and prompts | ran over a real stdio pipe: handshake, tool list, a tool call, a GPU tool refused with an approval key, an unknown method. **Never connected to Claude Code or Claude Desktop**, and no approval was ever granted through it |
| `web_search_20260318` asked for on Claude, older type on a refusal; `web_fetch_20260318` **off by default** and capped (3 fetches, 6,000 tokens a page) when switched on, dropped alone if refused | pass against a stand-in that answers as the documentation says. **No Claude call has ever been made from this repository**; `tools/smoke_claude.py` is the check, and has not been run |
| `record_note` kind `gap`, for the notes the owner used to carry to a coding session by hand | pass |
| On the deployed site | not pushed |

### Building on earlier campaigns, 17 December

| | state |
|---|---|
| `list_campaigns`, `read_record` and `open_structure` of an earlier campaign's record and files; results listed with their notes and jobs | pass against stand-ins on both agents (`tools/check_agent.py`, `tools/check_agent.mjs`) |
| The same tools on a copy of the twelve real campaigns in `data/agents/` | ran: the campaigns, their notes, last words and notes on results come back, and a real name collision (`c10_rotor_ring_tm_seq04.pdb`, two different files) is reported |
| The in-page agent, through the real panel in Chrome: **Build on this**, then a campaign that lists, reads and opens | ran, with the model's replies scripted inside the page. Nothing was sent to a provider |
| A real model choosing to use them unprompted | **never run.** The instructions tell it to; whether it does has not been seen |
| On the deployed site | not pushed |

### Stop and delete at any moment, 20 December

The owner's Bob stalled and could be neither stopped nor deleted. Three causes, each found in the code and then reproduced:

- **Bob had no Stop while working.** The only one in his chat was in the "out of budget" bubble; the Agent tab's was the one to find.
- **Delete was refused while a campaign was live**, by the buttons (hidden) and by both agents. A stalled campaign stays live for as long as it stalls, so it could never be deleted.
- **On the server agent a Stop did not hold.** A thread inside a model call set `running` again when the reply came back and went on with the tool calls it asked for.

| | state |
|---|---|
| Bob: a **Stop** and a **Delete chat** under the conversation the whole time one is open; Delete on a working chat asks "Stop Bob and delete…" and stops first. The Agent tab and both Earlier lists offer Delete on a working row too | pass in a fake DOM (`tools/check_bob.mjs`, 55). **Seen in real Chrome** (127.0.0.1, hosted mode, the browser agent): a seeded campaign left at `thinking` with nothing behind it showed Stop and Delete chat inside Bob's 240 px box; Delete removed it and the store held 0 campaigns, 0 events, 0 files; a second one went from "working" to "stopped" on Stop. Seeded data removed afterwards |
| Both agents: delete stops the campaign, waits at most 4 s for its loop (a stalled one is forgotten), marks it deleted, then removes it. Every write the loop attempts afterwards is a no-op, so it cannot put the record back; the account's upload in flight is waited out and its retry timer cleared | pass (`check_agent.mjs` 794, `check_agent.py` 1133): a loop that never lets go does not stop the delete and writes nothing back. Run against the committed code first, the same scenarios fail: the browser agent refused the delete, and the server one raised "still working" |
| A Stop pressed while the model is answering | pass on both agents; against the committed code the late reply ran its tool call and asked the model again (server: ended `idle`; browser: `running`), and an aborted request was recorded as `failed` |
| **Not seen:** a real model that is actually stalled (stood in for by a held reply and by a loop whose promise never settles); the signed-in path (`mirror.remove` waiting out an upload is read and unit-tested, not run against a real account); the server agent in a browser | |
| On the deployed site | **not pushed.** `proteincad/*.py` never reaches the site; only `web/` does, and the same push carries the 20 Dec playbook edits (`web/skills/`, five files and `index.json`) |

### Deleting a chat, 17 December

| | state |
|---|---|
| Delete on both agents: the server route and `AgentStore.delete`, the in-page route and `BrowserAgent.delete`. Refused a working campaign when built (no longer, see above), deletes a stale `thinking` one, removes events, files, results and the saved conversation, leaves other campaigns and other accounts alone, no agent tool for it | pass against stand-ins (`tools/check_agent.py`, `tools/check_agent.mjs`); the working-campaign guard those tests turned off is the one removed on 20 Dec. The panel's list and Bob's list are drawn in a fake DOM by `tools/check_bob.mjs` (asks first, Keep backs out, the question survives a redraw, a refusal is shown, **Show older**) |
| The panel in Chrome: Delete on an earlier row (asks, Keep backs out, Delete removes it and leaves nothing in IndexedDB), on the open campaign (the panel lets go of it), and Bob's × list | ran, on seeded campaigns in a throwaway origin; all of them removed afterwards |
| Deleting a campaign while it is actually mid-turn | superseded 20 Dec: allowed, and seen in Chrome on a campaign left at `thinking` (see above) |
| On the deployed site | not pushed |

### Claude as the provider, 16 December

| | state |
|---|---|
| Server and browser agents on Claude: request shape, streaming, kept conversation, fallbacks, the provider buttons | pass against a stand-in (`tools/check_agent.py`, `tools/check_agent.mjs`) |
| A campaign through the real panel in Chrome | ran, with Anthropic's replies written by a stand-in inside the page |
| A call to the real Anthropic API | **never run.** Nothing here has seen a real reply |
| The same on the deployed site | not pushed |

### Stereochemistry: strain, clashes and buried unsats, 17 December

`stereochemistry`, the tool the agent asked for by name. Measures the geometry a
MolProbity-style check is built on and refuses to call any of it a clashscore or
an outlier. `web/src/core/stereo.js` is the first dihedral code in this build.

| | state |
|---|---|
| Torsions (φ, ψ, ω, χ1–χ4), the strain flags that need no reference data, heavy-atom overlaps, buried unsatisfied polars | in the tree, 34 checks in `tools/check.mjs`, 15 in `tools/check_agent.mjs`, 11 in `tools/check_agent.py` |
| `interface: {between, and}` — polars buried BY THE CLOSURE, by a second SASA pass with each half alone | in the tree; read on calmodulin's two lobes, 10 of them, 2 unsatisfied |
| `backboneHydrogenBonds`, lifted out of the secondary-structure assignment so both read one criterion | in the tree; the assignment's output is unchanged, asserted by the existing suites |
| `landscape.pyrosetta_ready`, lifted out of the landscape scorer | in the tree; `check_server.py` unchanged at 1386 |
| The same request through both agents | compared key by key: every measured number identical, `backends` differing only in why each is absent |
| **A clashscore** | **runs, locally, 20 Dec.** `reduce` v4.7 + `probe` 02.26 built from pinned source (`python3 -m proteincad.stereo setup`, 12 s), driven the way cctbx's mmtbx drives them (read from its source). Against wwPDB's own clashscore on 37 deposited X-ray and neutron entries: 29 exact, 36 within 2%, worst 4.5% (1US0); ten entries chosen after the recipe was final were all exact. An independent review found the first recipe wrong on high-resolution entries (2VB1 read 42% low) and that a `probe` failure read as a clean 0.0; both fixed and pinned by checks. Deposited structures only: nothing predicted or designed was compared. Clashscore alone: no Ramachandran, rotamer or C-beta outliers, no MolProbity score. Not on the hosted site (no binary there). `docs/molprobity.md`, `tools/check_molprobity.py` |
| **Ramachandran, rotamer, C-beta, bond and angle RMSZ** | **runs locally, 20 Dec; the `cctbx` row of `stereochemistry` in the SERVER agent** (`proteincad/geometry.py`; the page agent and the hosted site say "not asked here"). `cctbx-base` + Top8000 tables (`tools/cctbx_validate/install.sh`, 36 s). Against wwPDB on 18 entries: rotamer outliers identical on 18, Ramachandran on 17 (3LZT 0.00 vs 0.79), RMSZ within 2.2% on 16 (3LZT and 1EXR, the two most alternate-conformer-rich, are 34–62% off on angles; cause untested). With the `probe` row also answering it carries mmtbx's MolProbity score (not compared with any published number). Deposited structures only. `tools/check_geometry.py`, `tools/check_cctbx.py`, `docs/molprobity.md` |
| **Rosetta interface dG, `fa_rep`, Rosetta's own buried unsats** | **never computed.** PyRosetta is not installed — the same install `scan_landscape`'s energy backend waits on, and the same non-commercial licence |
| **Run on a design** | **never.** Read on calmodulin 1CLL and on synthetic cases built inside the checks |
| On the hosted site | **not pushed.** `web/` changed, so it needs `tools/push-adumbra.sh` |

**Three wrong numbers were produced and fixed while building it**, each of which
looked right:

- **The dihedral was mirrored.** (n1 × b̂2)·n2 instead of (n1 × n2)·b̂2 — its
  negative. Calmodulin's helices read φ +60 and 132 of 144 residues were flagged
  as strained. Caught by asserting what a helical protein's φ must be.
- **φ +180 and −180 are one angle.** A planar extended backbone was flagged at
  every residue; `positive_phi_margin` (30°, echoed) is the fix, and a synthetic
  two-residue peptide is what found it.
- **A metal is not a clash.** Calcium sits ~2.4 Å from its donors, closer than
  any van der Waals sum, so the first run reported calmodulin's four calcium
  sites as its worst clashes. Ions are excluded now; hydrogen-bonded polar pairs,
  which overlap by construction, are listed beside the count rather than in it.

**What the in-tree numbers are not.** No hydrogens are placed, so every overlap
is a heavy-atom overlap and most real clashes — hydrogen against hydrogen —
cannot appear at all: zero overlaps here is consistent with any clashscore. No
angle criterion is applied to the buried polars, because without hydrogens there
is no donor direction, so that count is a floor. And every threshold is a
convention this build chose: a design that trips none of them has passed this
tool and nothing else.

### Relax and energy through `simulations`, 21 December

`relax_structure` and `structure_energy` in the SERVER agent: OpenMM (AMBER14, GBn2 implicit
water, CPU) run by the sibling `simulations` repository, driven by `proteincad/assay_bridge.py`.
[docs/relax.md](relax.md) is the write-up. OpenMM is not installed in proteinCAD and never will be.

| | state |
|---|---|
| The bridge (`proteincad/assay_bridge.py`), the two tools, the `long` cost class (a run estimated over 10 minutes is a request the person accepts or rejects; "do not ask me" campaigns do not approve it), the browser agent's refusal, the `relax-and-energy` playbook | in the tree, uncommitted |
| The bridge against a stand-in `assay` that fails in every way its contract allows | `tools/check_assay_bridge.py`, 96 checks, against a stand-in that serves two REAL contract documents (`tools/fixtures/assay/`); `check_agent.py` 1251 and `check_agent.mjs` 812 pass with the tools, the gate and the loop in them |
| Mutations: the bridge, the gate, the loop and the page's refusal broken on purpose | 39 mutations, all caught: the ten-minute line, the estimate, the atom count, the stop at the limit (and the engine the child started), the one-at-a-time lock, the contract number, the folder the structure is read from, the pinned settings, the scrubbing of paths, the gate, the hoisted refusals, auto-approve, the spending of an approval, the GPU-job count, the page's refusal. Four checks were too weak and are fixed (one compared the bridge's settings with its own constants; one passed only because a second layer refused after the question was asked) |
| **Real OpenMM through the bridge** | **ran, 21 Dec: `check_assay_bridge.py --run`, 143 checks, 0 failed**, by an agent working in `simulations` (OpenMM is theirs). Six deposited structures relaxed with `restrain: heavy` and scored: all judged pass, energy down, heavy atoms moved 0.12 to 0.23 Å, every wall time under the estimate (4 to 88 s against 54 to 195 s: the estimate runs 2 to 14 times high for a heavy-restrained relax). The same ubiquitin relax twice: **1.8 kJ/mol apart heavy-restrained, 34.4 unrestrained**. proteinCAD's clashscore on the relaxed ubiquitin 0.0. **The first real run crashed** on a shape the stand-in had invented (findings are `{level, text}` dicts): fixed, and the stand-in now serves two real documents. Another session's OpenMM job was on the same CPU the whole time, so those wall times are inflated; the bridge's one-at-a-time lock cannot see it. Three small edits to the check after that run (the calcium line shows the matching finding, the clashscore comparison is protein atoms only, the noise wording) have not been run against real OpenMM |
| Real OpenMM in `simulations` itself (20 Dec, that repository's own agent, not re-run here) | `openmm.minimize` with a restraint and the new `openmm.energy`, on six deposited structures of 642 to 2,201 atoms: 3 to 100 s each on this MacBook Air's CPU, clashscore 0.00 on the relaxed ubiquitin and calmodulin, heavy atoms within 0.12 to 0.23 Å when restrained. Its own report: energies are noisy (tens of kJ/mol between identical unrestrained runs, measured on ubiquitin only); `simulations` is uncommitted, so those runs say `+dirty` |
| **A design** | **never.** Only deposited crystal structures have been relaxed or scored |
| **Ions and ligands** | **always dropped** in implicit water: a calcium-site design is relaxed apo. A relax of calmodulin moved the calcium-loop Asp residues from favoured to allowed |
| **The estimate** | measured up to 2,201 atoms; **beyond that an extrapolation** (the request says so). About 4,000 atoms is the ten-minute line for a relax |
| **Rosetta, `FastRelax`, ref2015** | **never.** PyRosetta is not installed (non-commercial licence, [docs/noncommercial.md](noncommercial.md)) |
| **A hosted or AWS route** | **none.** The EC2 route in `simulations` is not configured and has never run; the browser agent refuses both tools |
| On the hosted site | **not pushed.** `web/` changed (`agent-tools.json`, the playbook index, `tools.js`, the panels), so it needs `tools/push-adumbra.sh` |

### Point mutation: choose a residue, see what moves, 22 December

Write-up and figures: [point-mutation.md](point-mutation.md). A person (the Mutate section of the inspector) or an agent (`mutate_residue`, `predict_structure` with `mutate`, `compare_mutant`) picks one residue and an amino acid. Two things come back, kept apart on purpose: an instant **model** (a side chain placed on a backbone that does not move) and a **prediction** (Boltz-1 of the mutant and of its wild type, one shared seed, compared). Neither is a stability, affinity or function change, and every reply says so. **No real prediction has ever gone through any of it.**

| | state |
|---|---|
| The instant model (`web/src/core/mutate.js`, `proteincad/mutate.py`, twins) | measured on six deposited structures, 112 well-ordered side chains put back: chi1 within 40° for 65 of 75 buried and 36 of 37 exposed; chi1 and chi2 both, among the side chains that have a chi2, 31 of 50 buried and 14 of 20 exposed; 96 of 112 clash-free once rebuilt against 103 of 112 deposited. The weights were tuned on three of the six; on the other three chi1 held at 38 of 43 buried and 18 of 19 exposed. Proline: the model's pucker has the crystal's chi1 sign for 12 of 20 prolines. The page and the server place the same side chain for all 2,480 swaps tried (atoms within 1e-3 Å, same refusals in the same words). `check_mutate.mjs` 179, `check_mutate.py` 189 |
| The shift measure (`shift.js`, `shift.py`, twins): superpose on the part that held still, call a residue moved only past the wild type's own sample-to-sample spread | `check_shift.mjs` 83, `check_shift.py` 80, including 20 cases where the page and the server must agree. Run **only on fixtures**: a structure with coordinate noise added, and the same with a substitution made by `mutate_residue`. **The 1.0 Å core cutoff and the 0.5 Å noise minimum are conventions, not measurements.** Boltz-1's own sample-to-sample noise has never been measured |
| The pair through the server (`proteincad/mutations.py`, `design.py`): `settings.mutate` and `settings.group`, `spec.source.mutations` returned in job lists, at most 50 mutations a job | `check_server.py` 1427, `check_cloud.py` 1099, `check_boltz.py` 248 (against stand-ins). Seed 0 draws a random seed per job in the worker (`colab_worker.py`), so both jobs of a pair carry one non-zero seed. The worker is untouched: it pairs a prediction with its reference by chain letter and Cα count, never by sequence. **Never run through the deployed Lambda, DynamoDB or a GPU worker.** The Lambda deployed today predates it and would ignore `mutate` |
| The Mutate section (`web/src/ui/mutate.js`, `web/src/render/mutatePreview.js`) | `check_mutate_ui.mjs` 163 against a fake page. **Seen once in a real browser** (`?local=1` against the local server): ubiquitin loaded, residue A45 selected, tiles with clash badges, Trp staged, the rebuilt ring in 3D with the clash marked, and the Predict button refused on the local `mock` model with zero jobs sent. **Never seen with a real prediction, and never on the hosted site.** One real defect found by reading: an older Lambda ignores `mutate`, so the panel would have sent two identical wild-type jobs and shown no card; it now stops after the first reply carries no mutations and cancels it (a check fails without that guard). The samples-and-chains row in the Predict block looks cramped |
| The agent tools (`proteincad/agent_tools.py`, `web/src/agent/tools.js`, playbook `point-mutation`) | `check_agent.py` 1339, `check_agent.mjs` 897: the page and the server answer the same request key for key and refuse in the same words (66 same-question checks); a pair counts as two GPU jobs in the budget and is refused above the approval gate when fewer than two are left; `baseline_job` reuses a finished wild type for one job per further mutant. Prompt and tool prose +1,215 tokens a turn (34,109 to 35,324 of 36,000; counted, not billed). 13 of 18 rewordings of a mutation goal load the playbook; "turn lysine 48 into arginine" does not and relies on Bob finding it in the index. The playbook index is at 4,993 of its 5,000 characters, so the next playbook needs that cap raised |
| Mutation testing | each agent broke its own code on purpose and a check went red: the shift measure 3 breaks, the server 22, the model 7 or more, the panel 36, the Python model 5, the agent tools 40; three more were added afterwards for the old-server guard and the pair checks |
| **Boltz-1 on a mutant pair** | **never.** Everything above that reads a prediction has read a stand-in. Expect most single substitutions to show no shift: a predictor moves little for one, and "no shift" is not evidence of no effect |
| A real model using the tools or the playbook | **never run** |
| Known rough edges | the two parsers word refusals differently (`mutate_residue` uses `proteincad/mutate.py`'s words, `predict_structure mutate` uses `proteincad/mutations.py`'s); `mutate_pdb_text` does not edit SEQRES, SSBOND, LINK, CONECT or MODRES, returns mmCIF as PDB, refuses multi-character chains and wraps serials above 99999. The test driver `tools/mutation_driver.py` stalled on its stdin pipe three times (once for me, twice for the agent that wrote it; Node asleep inside `execFileSync`, Python waiting for an end of input that never came) and in none of eleven later full runs (726 calls). **Not root-caused.** `check_agent.mjs` now times each call out at 30 s, tries once more, and fails by name on a second stall, so it cannot freeze `tools/push-adumbra.sh` |
| On the hosted site | **not deployed, not pushed.** Order: the Lambda first (it must run the current `design.py`), then `tools/push-adumbra.sh`. The page checks and refuses if it is the other way round |

### How a coupled hinge would be tested, 16 December

`coupling_plan`, the tool after `metal_site` and `switch_evidence`: both of
those can pass on a design that binds zinc and, separately, hinges, which is two
findings and not the one the design is sold on. It returns the experiment that
would test them together — reporter pairs for a distance readout, a
donor-disrupting mutant, a control pair inside the rigid lobe, seven bench
controls and the rule that decides whether coupling may be claimed.

| | state |
|---|---|
| The action, in `web/src/agent/core.js`; both agents run it | in the tree, 62 checks in `tools/check.mjs`, 19 in `tools/check_agent.mjs`, 15 in `tools/check_agent.py` |
| `donorShell`, lifted out of `ACTIONS.metal_site` so both read one shell | in the tree. `metal_site`'s replies and refusals are **byte-identical** across the extraction, asserted against `tools/fixtures/metal-site-replies.json`, which was generated from the code as it stood before it |
| The same request through the Python tool and the browser tool | compared key by key, replies and refusals; identical |
| **Run on a design** | **never.** No zinc hinge design exists in this repository to run it on |
| A separable reporter pair | only on a **synthetic** two-lobe hinge built inside the checks: two straight runs of residues and a zinc between two aspartates. It proves the arithmetic and says nothing about a real design |
| Real geometry | calmodulin 1CLL, and the apo/holo pair `place_ion` writes. Both have ONE state, so neither can produce a separable pair; they are what the shell, the burial, the donor rejections and the mutant are read on |
| On the hosted site | **not pushed.** `web/` changed, so it needs `tools/push-adumbra.sh` |

**What is computed and what is not.** The distances are a C-beta proxy: a dye
sits at the end of a linker whose length is not in the coordinates, which is why
`reach` is required with no default and every range is widened by it before
anything is called separable. The efficiencies are 1/(1 + (r/r0)^6) per sample,
reported as ranges; `r0` is required with no default and **a dye pair named
instead of measured is refused**, because this build ships no dye table and
nothing has read one into it. `kd_tolerance_fold` is required for the same
reason: it is the acceptance criterion of the result.

**There are no populations in it.** The measurement it plans reports a distance
distribution over many molecules; what the tool has is a handful of predicted
structures, so `separable` means those widened ranges do not touch and nothing
more. No affinity, no free energy, nothing about whether the metal binds, and no
claim that the mutant loses the site — that is the pre-registered prediction.
Every row of `controls` reads `required_not_run`, which is the literal state of
each of them.

### Joining two lobes with a linker, 2 December

| | state |
|---|---|
| `link_lobes`: two lobes in, one chain out with exactly the linker's room, the gap measured, the contig written, a motif job queued | in the tree, both agents. `dry_run` plans it and writes the lobes file for free. **Reaches the browser agent with `tools/push-adumbra.sh`** |
| Worker: `place_on_target` reads which input residue each held residue is from the contig, returns every chain the model built any of whole, restores held residues as sent | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| Stage two: a design that holds its own lobes is taken on as one chain, lobes fixed, target not joined a second time | in the tree; **needs `cdk deploy`**, since it is `design.py` and so runs in the Lambda |

**No linker has been diffused.** No job was submitted, on any card or on this Mac:
there was no RFdiffusion to run. What was checked, and against what:

- *The numbering.* RFdiffusion's own `ContigMap` and the numbering loop in
  `model_runners.sample_init` (copied verbatim) were run from an upstream checkout
  over 12 contigs at 40 seeds each. `designed_map` recovered which input residue
  each held residue is for **480 of 480** layouts. Seven of those layouts are in
  `tools/check_server.py` as tables, so the suite does not need the checkout.
- *The bug.* The same layouts through the previous `place_on_target`: the three
  tried came back **unplaced** (`the target would land 13.3 Å from where it was
  sent`, `29.3 Å`, and `only 0 of the design's target residues could be matched`),
  because it matched held residues by chain and number, which is right only for a
  chain held all the way along. RFdiffusion renumbers a chain it builds from 1:
  lobe two of `A1-74/8-16/A101-166` is A86–151 in the file. Where the numbers
  happened to agree -- `A1-74/21-21`, a lobe held at the start of its chain -- the
  design was placed and then returned as only what was built: **21 of 95 residues**,
  which is the "only the diffused fragment" in the report. The same file now returns
  all 95. Stage two had the same
  fault the other way round: given a design that held its lobes, it joined the
  target to it as well and produced two chains with each lobe in twice
  (291 residues for a 151-residue design, checked against `design.py` at HEAD).
- *The geometry.* On calmodulin (PDB 1CLL), N-lobe 5–64 and C-lobe 93–147 are
  **43.0 Å** apart, alpha carbon to alpha carbon. The shortest linker that can
  span that is 11 residues, the default is 14, and the crystal's own is 28. A
  length below 11 is refused with the arithmetic. The default is the shortest that
  spans at most 80% of its reach: a number from the geometry, **not** a measured
  optimum, and nothing here says an 11- or 14-residue linker closes.

What this does not establish: that RFdiffusion, given `A1-60/14-14/A75-129`,
produces a linker that closes, folds, or leaves the lobes where they were placed;
that the restored lobes survive a real run byte for byte (they do in the tests,
which write the file the way upstream's `writepdb` does); or anything about the
sequence designed over the result.

Left alone, and why: RFdiffusionAA places on its ligand (`place_on_ligand`) and
does not go through any of this. A ligand or ion in a lobe is not carried, because
RFdiffusion holds protein only; `not_carried` lists it. A held residue whose
sequence was masked (`inpaint_seq`) is not marked as held in the file, so it cannot
be told from a built one and the job is declined, with that reason, not placed by
guesswork. A lobe is one chain with no gaps in its numbering, and the tool does not
cut a lobe: `attach` must be the end, and says what would have to go if it is not.
A chain that was held all the way along, beside the design, is not returned — it
is in the scene already — and that is unchanged.

### Asking whether two lobes of one chain hinge, 2 December

| | state |
|---|---|
| `normal_modes` with `hinge: {fixed, moving, pivot}`: three selections on the chain as it is, per mode each lobe's `moves` and `deforms`, the overlap with the lobes counter-rotating about the pivot, and each mode's own screw axis (`turn`) | in the tree, both agents. **Reaches the browser agent with `tools/push-adumbra.sh`**; the Python tool is local and needs nothing deployed |

**No agent has used it.** What ran is the suites and four structures, none of them
a design:

- *The mechanism of the old disagreement* (`slide_over_turn` 5.2 beside
  `turn_overlap` 0.043), on a two-blob test structure: 87% of a one-sided turn's
  squared size is rigid motion, which costs nothing and which no mode can hold.
  Counter-rotating, the requested default, brings that to 76%, so on its own it
  moves the overlap only from 0.32 to 0.45. The old `turn_overlap` equals the
  rigid-free overlap times √(1 − `rigid_share`) to four places (0.9717 × √0.521 =
  0.7014, against 0.7013), which `tools/check.mjs` asserts.
- *Calmodulin 1CLL*, lobes 1–75 and 82–146, helix 76–81 as the pivot, 140
  iterations: the three lowest modes are rigid-lobe rotations (each lobe deforms
  under 0.01; screw axis within about 2 Å of the helix), one twist and two
  bends. The fitted bend holds the requested turn at 0.99 in one mode.
- *The total is not the number to read.* Over six modes a made-up axis scored
  0.991 and the median of 64 axes 0.992, because two rigid lobes turn against each
  other about almost any axis. The reply carries that median and says an axis is
  singled out only when its best single mode beats it by 0.1 (the fitted bend 0.99
  against 0.82; the made-up axis 0.73 and "does not single this axis out").
- *Two controls that should say no, and do.* Ubiquitin cut 33/38 and an arbitrary
  split inside calmodulin's N-lobe: best mode 0.13 and 0.28, screw axes 11–21 Å from
  the invented pivot, "no single mode is this turn".
- *The screw-axis maths* recovers a chosen axis, turn, pitch and pivot offset to
  1e-5 whether one lobe carries the motion, two share it evenly or unequally, or
  the whole structure drifts as well. Three deliberate breakages of the code (no
  projection, no lobe centroids in the relative translation, raw field instead of
  rigid-free) were each caught by several tests.

What this does not establish: that a *design* hinges. The thresholds behind `kind`
(twist above 0.8 against the line between the lobes, bend below 0.5) and the 0.7
and 0.1 in `reads_as` are rules of thumb set after looking at these structures. With
no `axis` the axis is fitted from the modes, so its overlap is a ceiling, and the
reply says so.

**A problem found on the way, not fixed:** at the default step count calmodulin's
modes do not converge and its third-softest (eigenvalue 0.0098) is missing: asked for
six, the list runs 0.0017, 0.0046, 0.032, 0.053. `iterations` 140 resolves it. The
`hinge` block says NOT READ YET while any mode is unconverged; the default itself,
and what `normal_modes` reports without `hinge`, is unchanged.

### A refused ion position says where the room is, 2 December

| | state |
|---|---|
| `place_ion` with a typed `position` that clashes: the refusal names the nearest clear point, how far it is from the one given, and how many donors it has within 3 A | in the working tree, uncommitted: 14 more checks in `tools/check_agent.mjs` (520 pass) and 2 in `tools/check_agent.py` (826 pass). Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code. `at` refusals are unchanged |

**Bob has not used it, and I have not read what Bob did.** The report that started
this was a zinc refused 2.42 A from a lysine CG (floor 2.5), which `place_ion` is
right to refuse. Why Bob chose those coordinates is not known: his runs are stored
only in the browser, and reading that profile was not asked for. What ran is the
tool, on one structure:

- *Reproduced.* With 1CLL's calciums, ethanol and waters taken out, a zinc at
  [-2.4, 37, 30.3] is refused as `A13 LYS CG at 2.42 A (floor 2.5)`. The new
  message gives [-2.36, 37.03, 30.39], 0.1 A away, with NO donor atom within 3 A,
  and says an ion there would be in empty space. Sent back, it is accepted, and
  `metal_site` on the file reads coordination 0 and "There is no site here."
- *How narrow a site is for a typed point,* 240 points a row, calcium put a fixed
  distance from each of the four real sites: refused 0% at 0.25 A, 18% at 0.5 A,
  52% at 0.75 A, 73% at 1 A, 82% at 1.5 A, 89% at 2 A.
- *Where the suggestion lands,* 120 points a row, up to 1, 1.5, 2 and 3 A from a
  real site. Every suggested point was accepted when sent back (235 of 235). Up to
  1 A, 19 were refused and 18 of them came back within 1 A of the real site, after
  a median move of 0.2 A. Farther out it stops meaning that: of the 87 refused up
  to 3 A away, 18 came back within 1 A of the site and 63 had four or more donors
  anyway, because calmodulin has four acid-lined pockets and plenty of acid
  surface. The donor count therefore does not show the site is the intended one,
  and the reply says so.
- *The nearest claim,* checked by a 0.2 A grid scan of everything closer than the
  suggestion less 0.15 A (925 points, none clear). Three deliberate faults were
  each caught: a floor admitted 0.3 A inside (3 checks), a search that ignores
  every clear point nearer than 1.5 A (4), and a centroid moved as well (1).
  A fourth, taking the clear point with the least room at that radius instead of
  the most, is not caught: nothing tests the tie-break, which only keeps the
  point about 0.02 A off the edge of a floor.

**What this does not establish:** that Bob fails less. Only calcium was measured,
on a crystal structure and on four EF hands; no zinc site and no design. The 0.2 A
median move and the 18-in-19 are for points within 1 A of a site, which says nothing
about where Bob's coordinates came from. If they were copied from another
structure's frame the suggestion will not help and the message says so only by
the size of the move. `at` is not changed, since a centroid is not a point anyone
chose.

### The intra-chain ion-gated hinge, 30 November

| | state |
|---|---|
| Per-state `weight` on `fold_design`, negatives meaningful | in the tree, measured against a real model |
| `fold_design` refuses a rigid-body-only state pair unless a weight is negative | in the tree |
| `metal_site` — donors, coordination number, bond-valence sum, `across_split` | in the tree |
| `place_ion` — one HETATM at a centroid or at coordinates, clash refused | in the tree, 52 checks in `tools/check_agent.mjs` and 12 in `tools/check_agent.py`. Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code and needs no deploy |
| States translated apart in the joined file, `keep_states_superposed` to undo | in the tree; **needs `cdk deploy`** to reach the hosted API, since it is `design.py` and so runs in the Lambda |
| `preference` on every multi-state design — realized preference against a shuffled control | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| `group_distance` / `group_rotation` guiding potentials | implemented and gradient-tested; **needs an image rebuild** |
| Boltz-2 | **in the tree (26 Dec), NOT RUN on any hardware** — not on a card, not on this Mac. `predictor: boltz2` and `folder: boltz2`, templates through to `switch_evidence` (`templated_on`, `drift_from_template`), and the affinity head for one small-molecule ligand (refused for a protein chain, a bare ion, or a second ligand). No image rebuild: `boltz==2.2.1` in the core image is Boltz-2's own code. **Needs `deploy/aws/worker/build.sh weights boltz2`** (6.2 GB: two checkpoints and a 1.9 GB dictionary archive the machine unpacks to another 1.9 GB), plus `cdk deploy` for the Lambda and a core rebuild for the worker. 275 checks in `tools/check_boltz.py` against a stand-in that writes the files boltz 2.2.1 writes; the document's field names were read from its `parse_boltz_schema`. Open: upstream runs it at `bf16-mixed` and a T4 has no bfloat16. [`boltz.md`](boltz.md), [`boltz2-plan.md`](boltz2-plan.md) |

**Nothing in this section has run on the hosted deployment.** `cdk deploy` and
`deploy/aws/worker/build.sh image` were both prepared and reviewed on 30 Nov —
the CDK diff is asset-hash churn only, no resource or permission changes — but
the deploy was not run, so the live site is still on the previous Lambda and the
`build-25` image.

#### An ion can be put into a design, 30 November

Nothing here could put an ion in a file, which is why the record holds a
measurement of E-cadherin's calcium and none of a design's: `metal_site`
refuses a file with no ion in it, PLACER's `ligand` protocol cannot dock a new
molecule, and a backbone from any engine but RFdiffusionAA or RFdiffusion3 comes
back without the metal it was meant to hold. `place_ion` writes one.

Measured against a crystal, on the fixture the `metal_site` checks already use
(`tools/fixtures/calmodulin-1cll.pdb`, PDB 1CLL, four EF-hand calciums). The
four calciums, the ethanol and the waters were stripped, leaving the apo
protein, and a calcium was placed back at the centroid of the six oxygens that
coordinate the first site — A20 OD1, A22 OD1, A24 OD1, A26 O, A31 OE1 and OE2:

| | |
|---|---|
| placed at | 0.38 Å from where 1CLL puts that calcium |
| `metal_site` on the result | coordination number 6, bond-valence sum **2.20**, inside CheckMyMetal's acceptable band (1.7–2.3) |
| `across: resi 1-25` | 3 donors either side, `spans: true` — the hinge question, asked of a design rather than of a crystal |
| the same five residues taken WHOLE | 1.69 Å from A20 OD1 against a floor of 1.71, refused |

The round trip, not the record, is what says the tool works, so the readers run
on the file it writes: `metal_site` as above, the PLACER `ligand` protocol, and an
RFdiffusion3 `enzyme` spec naming `CA`, which resolves to A301 and comes back
with the ion as `Z1` in the document the model would read. The PLACER reader
used to accept that spec; since 1 Dec it refuses it, by name, because the answer
it bought was a prmsd of 0.2 wherever the calcium was — see "A lone ion is
refused" in [placer.md](placer.md). What it asks for instead, `pocket` on a
residue that holds the ion, validates. None of this has run on a GPU: the design
that would use it has not been submitted.

#### Taking the ion out again, and measuring identity, 1 December

`strip_ligand` makes the other half of a holo/apo pair. It works on the lines of
the file, then reads the copy back and compares the polymer with the source's;
a copy that differs by an atom is not written. It exists because the obvious
route does not do this: `crop_structure` with ligands off and a radius covering
all of 1CLL **loses three polymer atoms** (the B position of Asp118), because it
rewrites the file from the parsed structure and the parser keeps one position of
an alternate conformer. On 1CLL, `strip_ligand CA` keeps all 1,133 ATOM lines
byte for byte and removes the four calciums; the ethanol and waters it was not
asked about are untouched. CONECT, LINK, ANISOU and TER records that point at a
removed atom go with it, tested on a synthetic file because 1CLL has none.
`sequence_identity` is matched-position identity, by residue number, refusing
rather than aligning. Both run in node and Python on the fixture; neither is a
GPU matter.

#### What the weight actually does

The measurement that matters, because it is the one that stops `weight: -0.5`
being read as "prefers closed". ProteinMPNN installed locally (CPU, throwaway
venv — the code it exercises is the tree's own `colab_worker.ProteinMPNN`, which
runs anywhere). Apo calmodulin 1CFC model 1, 148 residues, against the same
chain bent 40° about z through residue 76 — a **typed** second state, used here
to test the weight mechanism and not as a design. States separated, seed 37,
T = 0.1, scored with ProteinMPNN `--score_only` over 8 decoding orders, control
the mean of 5 shuffles of each design:

| weight on state 2 | design's own score | state 0 | state 1 | margin | control ± spread | realized |
|---|---|---|---|---|---|---|
| `+1` | 0.938 | 0.9801 | 0.9862 | 0.0060 | 0.0859 ± 0.0511 | −0.0799 |
| `0` | 0.971 | 1.0130 | 1.0276 | 0.0146 | 0.0685 ± 0.0372 | −0.0539 |
| `−0.5` | 1.184 | 1.1875 | 1.2477 | 0.0601 | 0.0631 ± 0.0360 | −0.0030 |
| `−1` | 3.545 | 3.5022 | 3.5928 | 0.0906 | 0.0293 ± 0.0281 | **+0.0613** |

The margin rises monotonically as the weight falls, so the weight reaches the
model and its sign is not inverted. But only `−1` beat its own shuffled control,
and only just — +0.0613 against 0.0559 of noise — while the sequence stopped
being protein-like. **At `−0.5` the design showed no preference that shuffling
its own residues did not show.** So a negative weight is a real mechanism with a
narrow useful range on a pair this similar, and the honest reading of a weighted
job is `preference`, not the weight.

Sequences from the two-state job at `[1, 1]` and `[1, -1]`, both **real
ProteinMPNN** through `colab_worker.ProteinMPNN` (seed 37, T = 0.1, 148 tied
positions, states separated):

| weights | mpnn_score | sequence |
|---|---|---|
| `[1, 1]` | 0.9378 | `PNELTPEEKEKIYKAFKKYDKDGDGTITFEDLKKILESLGINLSDEEIEKIKKELNKDGKGTINFEELLKIYQRYFGENSPRKKLLEEFKKYDKDKDGFITVEELKKAIKDMGLPVTDEEIEEILKKLNVEKDGKVPAEPVVELLVGP` |
| `[1, -1]` | 3.4800 | `WYRVLSCHAYELYPIAPYFLVMINKGRAIWKDLRAQLDMTPSWWIMYIDNDHEVSHELDNWEGGDWIDQRMFTMMYAPEGRPDDAVTWCASCMAFRMEQRCIHPASVCHVPAYGKYMEMWITQYKCDYSGFENKHPHCGRMCHCTICQ` |

The first is a recognisable EF-hand (`FKKYDKDGDGTITFEDL`). The second is not a
protein — cysteine- and tryptophan-rich, no helical pattern — which is what a
design score of 3.48 looks like written out.

#### The states were superposed, and now are not

Found while checking whether an ion could make one state holo and the other apo.
`fold_design` merged the states by rewriting the chain id and nothing else, so
two conformations of one protein went in at their deposited coordinates — on top
of each other. Measured on the 40° hinge above: **73 of 144 residues at exactly
0.00 Å from their own counterpart**, 76 within 2 Å, and a mean of **18.9 of each
residue's 48 nearest neighbours belonging to the other state**. ProteinMPNN
builds one k-nearest graph across every chain in a file, so two fifths of the
graph was a contact the model never saw in training.

They are now translated apart by one ångström more than the largest state's own
bounding-box diagonal, which is what makes every intra-state distance smaller
than every cross-state one. After: zero foreign neighbours, and the move is
rigid to 1e-14 Å, so no state's own score changes. Every multi-state design
before 30 Nov ran on the superposed geometry, including the 29 Nov calcium
hinge; `keep_states_superposed` reproduces it.

## The hosted deployment

| | on 29 Nov 2026 |
|---|---|
| stack | `proteincad`, us-east-1, updated 29 Nov 12:58 EST |
| boot mode | **split**: `core` at boot, the classic image when a job needs it |
| core image | 4.35 GB compressed; RFdiffusion3, ProteinMPNN, Boltz-1 |
| classic image | `build-25`, 22.1 GB compressed; all five engines, ESMFold, PLACER |
| power-on to ready | **173 s**, measured once, split. About 9 minutes classic |
| classic image fetched on demand | seen on a machine booted split: the PLACER jobs of 29 and 30 Nov. On 30 Nov the pull took about 7 minutes (still pulling 396 s into the job, past it by 455 s) |
| weights published | RFdiffusion, ProteinMPNN, ESMFold, ESM3, Proteina (`binder`), RFdiffusionAA, RFdiffusion3, Boltz-1: 32.8 GB. **Boltz-2 is not among them** (`build.sh weights boltz2` would add 6.2 GB to the bucket and 8.1 GB to a machine's weights volume), and **neither is ProDiT**, whose publisher refuses outright: those checkpoints have no licence at all |
| cards | `g4dn.xlarge` (T4), `g6.xlarge` (L4); both have run jobs. The core image has only run on the T4 |
| cardless fleet | configured (`c7i.2xlarge`, `c7i.4xlarge`); CloudTrail shows none ever started |
| the waker | reads the queue since its SQS fix; has never launched a machine. Every launch since 1 October came from a submit or a Start |
| sign-up | open, email confirmed |
| limits | owner 20 jobs a day; 2 at once; 100 across everyone; 5 machine starts each, 20 across everyone. Guest **0** and 0 since the 20 Dec deploy, which closes the GPU to everyone but the owner list (see "The GPU is closed to everyone but the owner" in the first table); before it, 2 a day and 10 across all guests |
| idle shutdown | **seen once.** 29 Nov: last job ended 12:05:01, last heartbeat 12:20:03, then `Client.InstanceInitiatedShutdown`. Every unattended machine before it had lived to the 90-minute dead-man switch |
| machine shown as gone mid-job | fixed and deployed 29 Nov; **no machine has booted since**, so not yet seen |
| budget alarm | not set. `proteincad:budgetEmail` is empty |

## Tests

All twelve suites pass on 30 November. Each prints its own count; the numbers are not
repeated in prose because they were wrong in four files when this was written.

```sh
node tools/check.mjs && node tools/check_agent.mjs && node tools/check_bob.mjs
for s in server agent boltz dock cloud stack ligandmpnn; do python3 tools/check_$s.py; done
python3 tools/check_dock.py --run  # and dock for real, where RPXDock is installed
python3 tools/check_ligandmpnn.py --run  # and design for real, where LigandMPNN is installed
node tools/check_mutate.mjs && node tools/check_shift.mjs && node tools/check_mutate_ui.mjs   # point mutation, page side
python3 tools/check_mutate.py && python3 tools/check_shift.py                                  # and server side
python3 tools/check_potentials.py  # the two added guiding potentials, needs torch
python3 tools/check_pins.py        # asks PyPI about every pinned dependency
```

None of them can show that a model runs. That is what the tables above are for.
