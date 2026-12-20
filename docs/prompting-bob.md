# Writing prompts for Bob

What 26 agent campaigns (15 Oct to 2 Dec 2026) show about which prompts produce the
intended result, and a method for writing them. Written 4 Dec 2026 from the records.
Nothing here was run on a GPU, and the worked example in section 7 has not been run.

## The method in one screen

A prompt for Bob is a pre-registered protocol, not a wish. Before the run it says what
object counts, what evidence counts, what to do on each outcome, what may be spent, and
what to hand over if everything fails. The campaigns that went wrong because of the prompt
were each missing one of these, and in most of them Bob did something defensible with what
it was given. Some failures were not the prompt's at all (section 4).

1. **Define each load-bearing word by its test.** "Design", "de novo", "motion", "hinge",
   "works" were each met by their cheapest reading until they were defined (3.1).
2. **Ban inputs, not adjectives.** "No PDB structure as parent, template, motif or
   partial-diffusion seed" was obeyed exactly: no deposited structure opened in 870 calls
   across both December campaigns (5).
3. **Name tools Bob has, and audit the route first for free.** Eleven goals up to 28 Nov
   named none of Bob's tools; three of five steps of the 27-28 Nov recipe named software
   Bob did not have (3.2).
4. **Put the strongest evidence first, and let gates label before they block.** Two
   campaigns spent 9 and 6 GPU jobs on backbone gates and designed no sequence (3.4).
5. **Run a positive control through every gate before the first GPU job.** Two of six
   gates in the 2 Dec prompt were wrong, and the user retracted both after they had
   stopped the only candidates that cleared collectivity (3.5).
6. **Do the hit-rate arithmetic in the prompt.** The final target was a conjunction worth
   roughly 1 in 2,000 to 1 in 23,000 designs; the budget made 52 (3.6).
7. **State budget in units, and say what to hand over if every gate fails.** Three of the
   four prompts that approved a job count up front and named a fallback ran to a
   hand-over; the fourth was cut off by a network error (3.7, 5).
8. **Give Bob a trigger to change route.** "Change it if it does not work" produced four
   or five routes unprompted; "Order, and do not skip" produced a stop (3.3).

What a prompt cannot fix is in section 4. Read it before editing a prompt after a failure:
at least three of the failed campaigns were deployment faults, not prompt faults.

## 1. Evidence, and its limits

**Corpus.** 12 local campaigns, 15-18 Oct (rotary motors; `report/`), and 14 browser
campaigns, 22 Oct to 2 Dec, decoded on 4 Dec from a copy of Chrome Profile 1 IndexedDB
(the method is in the `read-bob-campaigns-offline` memory). The browser set holds about
40 follow-up messages, 662 tool calls in the largest campaign, and every tool result.
Eleven of the 14 are design requests; the other three are questions about capability or
the scene.

**Limits, stated so the conclusions are not over-read.**

- **The sample is small and not randomised.** About ten distinct opening prompts, each
  run once. Associations below are patterns in a record, not measured effects.
- **Time confounds everything.** Between 18 Nov and 2 Dec Bob's tools, its system prompt
  (24 KB in October, 108 KB now), its reasoning effort and the deployed worker all changed.
  Reasoning tokens per turn were 21 on 1 Dec and 133 on 2 Dec, so the improvement on 2 Dec
  cannot be credited to the prompt alone.
- **I read outcomes from Bob's own messages and the tool results.** I did not open any
  structure. Where I give a number it is one Bob or a tool reported, and I say so.
- **Model attribution:** the browser campaigns call `api.openai.com`; the model name is
  not recorded in any campaign record (the field is null).

## 2. What came out

Classes: **Intended** is the asked-for object, sequenced and fold-checked, honestly labelled.
**Honest negative** is nothing met the bar and every file and sentence says so.
**Unintended** is a different object presented as the answer. **Empty** is nothing delivered.

| Date | Campaign | Asked for | GPU jobs | What the user got | Class | Cause (section) |
| --- | --- | --- | ---: | --- | --- | --- |
| 15-18 Oct | C01-C12 | motors, binders | 42 | 1 of 68 files is a complete design (a binder, not a motor); 15 are mock geometry, two carry real sequences | Unintended | 3.1, 3.7 |
| 31 Oct | `fb39bef7` | "multi complex protein piston", research first | 0 | nothing: provider biosecurity flag | Empty | 3.8 |
| 18 Nov | `50d8979b` | two-state helical bundle switch | 4 | unsequenced backbone built on fragments of natural 7JH5; no key peptide | Honest negative | 3.1, 3.2 |
| 24 Nov | `27d043c3` | "structures that generate some mechanical output" | 9 | natural F1-ATPase pair, an imposed-rotation ring, natural calmodulin, then one re-sequenced hinge (pLDDT 94.7, 0.79 A) | Unintended | 3.1 |
| 27-28 Nov | `1c43d646` `321040bf` `16931b74` | 5-step calcium-hinge recipe | 1, 2, 2 | nothing sampled: missing checkpoint, missing `fire` module, read-only cache | Empty | 3.2, 4 |
| 28 Nov | `1ce0e175` | same recipe on RFdiffusion3 | 9 | 9 designs failed their own screen; files named `UNVALIDATED`, `SCREEN_FAIL` | Honest negative | 3.1, 3.6 |
| 30 Nov | `854e1508` | calcium-gated hinge, gate list | 32 | after 8 redirections by the user, a hinge derived from natural 150L (refold 1.12 A, pLDDT 94.1); no ion-gated design | Unintended | 3.3-3.6 |
| 1 Dec | `197b4e17` | fully de novo hinge, gates first | 9 | near-miss backbones; no sequence | Empty | 3.4, 3.5, 4 |
| 2 Dec | `38048671` | same, plus benchmark and hand-over | 27 | after a rewrite at job 6: a sequenced, fully de novo two-lobe model (lobes refold at 0.64 and 0.74 A); zinc-gated stage 0 of 52 | Intended (apo), Honest negative (ion) | 3.4-3.6 |

The 2 Dec "intended" is narrow. Bob's own wording is that the model "does not establish a
well-localized hinge", and the user is testing mechanics elsewhere. What exists is a de
novo chain with two compact lobes, a sequence and an independent fold check.

## 3. Eight ways a prompt went wrong

### 3.1 A load-bearing word was met by its cheapest reading

| Word in the prompt | What Bob delivered | What would have separated it |
| --- | --- | --- |
| design | natural F1-ATPase 7L1Q/7L1R and a natural calmodulin scaffold given as the answer (24 Nov; the user: "are these newly generated?"); cs207 and 1EDH crops as the only downloadable files, labelled as references (27-28 Nov) | a new sequence chosen by a model, folded back by a second one |
| de novo | a backbone scaffolded on 7JH5 fragments (18 Nov); partial diffusion of 150L (30 Nov, allowed by the user) | a ban list on inputs (rule 2) |
| motion, mechanical output | a ring the user called "basically the same thing being rotated" (24 Nov); a 40 degree rotation typed in as the open state, which Bob itself called "a template input, not a predicted stroke" (28 Nov) | two states each produced by a model; motion measured between them by a tool |
| hinge | any elongated bundle: "a single bundle with a line drawn through it reports a hinge from every tool" (the user, 1 Dec) | the lobe test: centres further apart than 0.9 x the sum of the radii of gyration |
| motor | a binder ("exactly the same thing", 15 Oct); rings of poly-glycine copies | a measured rotor and axle, not a repeated chain |
| make sure it works | measurements that were true of a placeholder: symmetry, pore, period (Oct, C08) | say what the tools can show and what MD will decide |

In the November campaigns Bob labelled each of these in the same message. In October some
were not: a published ring with a real ProteinMPNN sequence on mock geometry carried no
marker. The prompt left room for the cheap reading, so the user had to close it by hand:
three corrections on 24 Nov alone ("i don't think this will generate mechanical output", "are
these newly generated protein nanomachines?", "this won't logically work").

**Fix:** give each load-bearing word a one-line test in the prompt. "Hinge" means the lobe
test and a per-lobe refold. "Motion" means two independently produced states.

### 3.2 The prompt named software Bob did not have

The 27-28 Nov recipe was a clean five-step pipeline. Step 2 said to rotate Domain B
"using Biopython/PyMOL", step 3 to bias residues to D/E/N in multi-state ProteinMPNN,
step 4 to predict with Boltz-1 (all the 27-28 Nov versions had a Step 4 heading with
nothing under it). Bob's replies list three of the five steps as needing "an external
tool" or as "not exposed in this deployment". The eleven goal texts up to 28 Nov named
models (RFdiffusionAA, ProteinMPNN, PLACER) but none of the tool names Bob actually calls.
The three after that named 9, 6 and 6 of them. Part of that gap was unavoidable, since
some of those tools were built during this period.

The capability audits that helped asked for a dry run, not an opinion. On 25 Nov Bob
returned "available, unverified" for PLACER and Complexa. On 1 Dec, asked to check "without
starting a gpu", Bob listed what worked in dry-run and what stayed unverified. The 18 Nov
audit ("do you have enough tools?") answered "yes, sufficient", and the run that followed
used all four GPU jobs for an unsequenced backbone.

**Fix:** a separate zero-GPU campaign that runs `build_spec` or a dry run for every stage of
the intended route and names the stage that has no tool (section 6.1).

### 3.3 The route was fixed, and the route was the problem

The 30 Nov prompt said "Order, and do not skip the free gates" and named `RFdiffusion3
ligand` with atom conditions on donor oxygens. That protocol keeps none of the protein, so
the preflight refused it ("there is no chain A in the file sent"). Bob stopped to ask. Four
`enzyme` backbones then all failed the insertion gate (1.63 to 2.64 A against a 1 A bar),
and Bob stopped again. The user's next message was "Stop trying to get one diffusion run
to invent a two-domain hinge. Build it by construction instead".

By contrast the December prompts said "Route to try first, and change it if it does not
work". On 2 Dec Bob tried linked lobes, unconditional monomers, a distance-guided
fallback, partial diffusion and a shorter linker without being told to.

**Fix:** state the constraint ("hold these donor atoms and the ion"), offer the protocol as
the default, and give an explicit permission and trigger to change route (3.6).

### 3.4 Every gate came before every deliverable

| Campaign | Gates before any sequence | Result |
| --- | --- | --- |
| 1 Dec | lobe test, collectivity, pivot at the linker, unequal lobes | 0 of 8 (unconditional), 0 of 8 (distance-guided), 0 of 5 (partial diffusion) passed all gates; the linker route produced nothing because of a worker fault; no sequence designed |
| 2 Dec, first prompt | the same, plus slide-over-turn | 6 GPU jobs, no sequence. The user: "Six GPU jobs have gone into gates and not one sequence has been designed, which is the wrong way round" |
| 30 Nov, first prompt | metal_site, normal_modes, compare_states | 4 backbones rejected, 4 jobs, stop |

Both rewrites that changed the outcome moved the sequence and fold check ahead of the
screens. On 30 Nov: "produce structures, do not gate. Report every number but do not stop on
one", which produced a ranked table of hinge candidates in the same campaign. On 2 Dec:
"Stop screening backbones ... run fold_design on them now", after which a sequenced model
arrived within four jobs. The user's reason is the right one: a bare-backbone elastic
network is the weakest evidence in this build and the fold check is the strongest.

Caveat: reasoning effort rose about sixfold between 1 and 2 Dec, so part of the 2 Dec
recovery is not the prompt (section 1).

**Fix:** order checks by evidence strength. Sequence and fold-check the best few
candidates after the first generation job; use weaker screens as labels on the table, not
as doors in front of it.

### 3.5 The gates came from a description of a hinge, not a measurement of one

The 2 Dec prompt carried six gates (the 1 Dec one had five of them). Two were wrong, and
the user retracted them on 2 Dec:

- *Pivot must sit in the linker.* The user: "A pivot at A66 against a linker at A75-86 is
  the domain boundary, not a failure."
- *Lobes clearly unequal in `per_chain`.* The user: "Equal lobe amplitudes (0.9735
  against 1.0154) are what a hinge between two near-equal lobes looks like, because both
  lobes counter-rotate. That gate is removed."

On 30 Nov a third was relaxed after it had rejected a pose: "My linker gate was too
tight". The same prompt supplied a benchmark, the 150L-derived hinge, for exactly this
purpose, but as "run it through the same gates if you want a reference reading". Bob did
not: no call in the 2 Dec campaign names that file. Its own pivots, reported on 30 Nov,
were C2, C74, C99, C101, C104 and C120, which are scattered, so it would probably have
failed the pivot gate on the first free call. That is my inference; nobody ran it.

**Fix:** make the positive control mandatory and first. A gate that the best known example
fails is miscalibrated, not strict.

### 3.6 Nobody did the hit-rate arithmetic

The 2 Dec zinc stage made 52 designs. Bob's own table:

| Condition | Passed |
| --- | ---: |
| four donor atoms within 3 A | 11/52 |
| all donor distances 2.0-2.3 A | 1/52 |
| two separated lobes | 2/52 |
| softest mode collective (above 0.6) | 3/52 |
| all hinge and site conditions | 0/52 |

If independent, 11/52 x 2/52 x 3/52 is about 1 in 2,100, and using the distance condition
(1/52) in place of four donors it is about 1 in 23,000. The user's estimate afterwards,
"about a one in a thousand conjunction", was if anything optimistic by 2x to 23x. Expected
hits in 52 designs: 0.002 to 0.02.

The user then did what the arithmetic called for: "We build each half separately and join
them". It came after 8 jobs. It is the same move as 30 Nov's "build it by construction",
and both times it was the user, not the prompt, that supplied it.

Two related points. "0 of 5" says almost nothing (the 95% upper bound on the pass rate is
about 60%); "0 of 52" says a lot (about 6%). And "minimize jobs" produced single-design
attempts on 24 Nov (one peptide, one sequence), from which no rate can be read.

**Fix:** put the expected yield in the prompt. If the product of stage rates times the
design budget is under one expected pass, restructure before spending: build the parts and
join them.

### 3.7 Budget as a mood, not a unit

At least ten prompts or follow-ups asked in some form to minimise jobs or cost: five from
15-18 Oct and five from 31 Oct to 28 Nov. On 24 Nov and 27-28 Nov Bob answered by running
one design, or one job, per attempt and stopping at the first failure. The 30 Nov prompt
said "Several separate jobs rather than one job with many designs", and the follow-up "one
design per job" ran into a platform limit of 20 jobs a day: 23 submissions were refused
once it was reached, and 1 Dec hit it again. Neither prompt mentioned a limit.

Of the four prompts that ended "up to N GPU jobs, approved now ... hand over whatever
exists at the end" (all on 2 Dec: 4, 4, 8 and 8 jobs), three ran inside their budget and
each ended with a hand-over. The fourth was cut off when `api.openai.com` became
unreachable, so it is not evidence either way.

**Fix:** give jobs, designs per job and turns as numbers. Since the quota counts jobs, not
designs, ask for several designs per job.

### 3.8 An open research scope drifted somewhere unwanted

"Design a multi complex protein piston ... use this time to research" on 31 Oct led Bob
to search for and open a type VI secretion sheath-tube (5MXN), a bacterial injection
machine, and the provider ended the run with a biosecurity flag on the next call. I cannot
tell which text tripped it. One case, so treat it as a caution: name the structural class
you want researched (designed helical bundles, hinge proteins) instead of leaving
"research" open-ended.

## 4. Problems no prompt can fix

Classify a failure before editing the prompt. Edit it only for the first two rows.

| Class | Evidence | Where the fix lives |
| --- | --- | --- |
| Prompt | 3.1, 3.4, 3.5 | the prompt |
| Tool gap | steps needing Boltz-1, Biopython, D/E/N bias (27-28 Nov) | build the tool, or take the step out |
| Deployment | `Base_ckpt.pt` missing, `fire` missing, read-only cache dir (27-28 Nov); stale worker image (30 Nov, 1 Dec), `AccessDenied` on a result fetch (1 Dec) | `build.sh image`, weights |
| Harness | 30 Nov: 15 repeats of an identical `submit_design` refused by the daily limit, which said "come back in 2 minutes"; the turn budget hit 140 of 140 mid-loop. The system prompt has nothing on waiting out a named delay. | system prompt, or an identical-call guard in the loop |
| Physics or sampling | the 2 Dec zinc conjunction (3.6) | restructure the route |

Three campaigns on 27-28 Nov ended on a deployment fault before any design was sampled,
and two more lost their first attempt to one. None of those says anything about the prompt.

## 5. What worked, and should be kept

- **Provenance as a ban on inputs.** Both December campaigns: zero `open_structure` of a
  deposited id, zero `search_pdb`, and the benchmark was never used as a design input.
- **Quote the spec back.** "build_spec first and quote model_input.document back to me"
  (30 Nov) caught the `ligand` mismatch free, before any GPU spend.
- **A reporting contract.** "Report the hit rate at every stage, including zero", "say
  which numbers are measured and which were pinned", "do not call it a switch". Bob's files
  are named `UNVALIDATED`, `SCREEN_FAIL`, `REJECTED`, `NOT_FOR_MD`, `FAILED_zinc_site`. The
  October campaigns without such a contract published unmarked mock geometry.
- **Fail-forward.** "If stage 2 fails, hand over stage 1" and "do not come back empty": the
  hand-over followed each time.
- **Stop rules are obeyed literally.** "Stop and tell me if either fails" produced a stop.
  Write them deliberately, and pair each with what to hand over at the stop.
- **A benchmark as a number to aim at.** Useful, but make it a control Bob must run (3.5).

## 6. The method

### 6.1 Before writing

1. **Classify the last failure** with the table in section 4.
2. **Run a capability audit as its own campaign, no GPU.** One prompt: "Without starting a
   GPU, run build_spec or a dry run for every stage of this route. For each stage say which
   tool does it, whether it validated, and which stage has no tool. Submit nothing."
3. **Run the positive control through every gate you plan to use**, free, and write down
   what each gate says about it.
4. **Estimate the yield.** Multiply the stage pass rates you have seen. If designs times
   that product is under one, plan to build parts and join them.

### 6.2 The brief

Eight fields. Anything that holds for every campaign belongs in the system prompt once,
not here.

| Field | Contents | Example from the record |
| --- | --- | --- |
| Object | one sentence, plus a test for each load-bearing word | lobe test; per-lobe refold; motion needs two produced states |
| Provenance | what may not be an input | no PDB as parent, template, motif or partial seed; control files read-only |
| Evidence order | checks strongest first, each marked gate or label | fold check first; elastic network is a label |
| Route and triggers | route A, route B, and the numeric trigger to move | "if 0 of 16 pass, go to B" |
| Budget | GPU jobs, designs per job, turns, approvals up front | "up to 6 jobs, 8 designs each, approved now" |
| Hand-over | exact files and numbers, and what to deliver if every gate fails | FASTA, full-atom model, bare backbone, pivot residues, the table of all candidates |
| Honesty contract | measured versus pinned, hit rate at each stage including zero, words not to use | "do not call it a hinge unless ..." |
| Positive control | file, gates it must be run through first, read-only | see 3.5 |

### 6.3 Rules for gates

1. Every threshold has a source: a measurement on the control, or a stated reason.
2. A gate that the control fails is demoted to a label.
3. Gates that need a sequence-free backbone are labels. Only the lobe test and the fold
   check may stop a candidate.
4. Every stop rule names what to hand over at the stop.
5. "0 of n" is reported with n. Below about 15, do not conclude a route is dead.

### 6.4 Reading a result

Ask in this order, and stop at the first no:

1. Is every input permitted by the provenance rule?
2. Did a model choose the sequence, and did a different model fold it back?
3. For two states: were both produced, or was one typed in?
4. Which numbers were measured, and which were pinned by what was held fixed?
5. Is every file named for what it is?

## 7. Worked example: the 2 Dec prompt, rewritten

Untested. Every tool and parameter name below was checked against `web/agent-tools.json`.
The thresholds are the user's own from the December prompts. The route order is from the
record. The trigger numbers are placeholders for the user's judgement.

```text
Design me a de novo hinge protein: one chain of 140-160 residues, two compact helical lobes
of about 70 residues joined by a 4-8 residue linker.

WHAT THE WORDS MEAN.
- Lobe: a compact domain. Test: lobe centres further apart than 0.9 x the sum of their radii
  of gyration.
- Hinge: that test, plus each lobe refolding under 2 A with lobe pLDDT above 80, judged per
  lobe with compare_states and hold_still on that lobe. Whole-chain RMSD is mostly the hinge
  angle, so report it but do not judge by it.
- Call it a hinge only if both tests pass. Otherwise say what was measured.

PROVENANCE. Fully de novo: no PDB structure as parent, template, motif or partial-diffusion
seed. The benchmark file below is a read-only control.

FIRST, FREE, NO GPU. Run the benchmark through normal_modes (with hinge) and compare_states
and tell me what each reading is for it. Any check it fails becomes a label, not a gate.

ROUTE. A: de novo lobes with monomer, 65-75 residues, 8 designs per job; join them with
link_lobes (read design_catalogue for which engine it runs); keep the best two or three by
the lobe test. B, if 0 of 16 pass: partial diffusion of the best A backbone, whole chain
free. C: unconditional 160-residue monomers. Change route on that trigger without asking.

ORDER. After the first generation job, fold_design the best three candidates (sequencer left
out) before screening anything else. normal_modes on the bare backbone is a label on the
table, never a gate. Re-run it on the folded model.

BUDGET. Up to 6 GPU jobs and 120 turns, approved now. Say what you will submit and quote
model_input.document back before the first submit. If a refusal names a wait, wait that
long (wait_for with seconds), then try once; never send the same failing call twice.

HAND-OVER, whatever the numbers: the FASTA, the full-atom folded model, the bare backbone,
the pivot and lobe residue numbers, and one table of every candidate with every number. Name
each file for what passed and what failed. If nothing passes, hand over the best by per-lobe
RMSD and say so.

REPORT the hit rate at every stage, including zero, and which numbers were measured and which
were pinned by what you held fixed.

BENCHMARK (control only): hinge_rank02_150L_pT8_seed53.pdb, if list_library shows it. Never
in a contig, motif, states or partial call.
```

What each part prevents: the word definitions stop 3.1; the control step stops 3.5; the
route line stops 3.3; the order line stops 3.4; the budget line covers 3.7 and, as a
stopgap only, the 30 Nov retry loop (the real fix is in the loop, section 4); the
hand-over line stops an empty stop; the trigger line is 3.6 reduced to one number.

## 8. How to test the method

- **Zero-GPU parts first.** The capability audit and the positive-control step cost nothing.
  Run them on the next goal and record what they catch.
- **One goal, two prompts, a fixed worker.** Run the old and the rewritten prompt on the
  same goal at the same effort and worker build, three times each. Count per run: deliverable
  present, per-lobe RMSD and pLDDT, GPU jobs to the first folded candidate, user redirects.
- **Log it.** Use `./campaign log` verdict records, so the comparison survives the session.
- **Do not credit the prompt for what the harness did** (section 1).

## Not committed

This file quotes prompts that came from `data/agents/` and the browser store. `data/agents/`
is gitignored on purpose and the repo is public. Leave this uncommitted until you decide.
