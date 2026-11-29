# Rotational energy landscapes: baseline

30 entries — 20 positives, 10 synthetic controls — each scanned over a whole
turn at 5 degrees (72 angles, rise 0) with proteinCAD's geometric backend, on
2026-11-29. Nothing in `landscape.py` or the scorer was changed, and nothing
was tuned. This is the number to compare later runs against.

    python3 benchmarks/fetch.py      # ~150 MB of assemblies, then builds the controls
    python3 benchmarks/run.py        # ~6 minutes for all 30; resumable
    python3 benchmarks/aggregate.py  # writes results/table.md and results/summary.json

Slowest single scan: **145 s** (`ctrl_coax_hcp_t4needle`). The brief's
10-minute limit was never approached, so nothing was stopped for time.

---

## The three numbers

| | |
| --- | --- |
| **Period-match rate** | **1 / 15 = 6.7%** (5 further positives could not be tested at this step; 0 had unverified folds) |
| **Median deposited rank percentile** | **0.0** — 18 of 20 positives put the as-deposited pose at the global minimum of their own landscape |
| **Separation, `barrier_mean`** | positive median 726.1 vs control median 325.5; **AUC 0.64** |
| **Separation, `clash_free_fraction`** | positive median **0.0** vs control median **0.0**; AUC 0.70 |

Definitions are in `aggregate.py` and repeated in `results/summary.json`.
Rank percentile is `100 × (rank − 1) / (samples − 1)`, so 0 means the deposited
angle scored better than all 71 others. AUC is the Mann-Whitney statistic, ties
counted as a half: 1.0 is perfect separation, 0.5 is none.

**Read the second number as the real result and the first as a finding about
the test, not about the scorer.** Both are explained below.

---

## What the deposited-rank number means

This is the one validation that needs no reference curve: the deposited
orientation is the one nature settled on, and a scorer worth trusting should
put it at or near the bottom. It does, on 18 of 20 positives, across rotary
ATPases, ion-driven stators, a phage puncturing device, a T6SS spike and a
clamp loader — systems that share no fold and were solved by three different
methods. Angle 0 is genuinely the deposited pose: `landscape.scan` turns the
rotor from the coordinates it was handed and the rotation at angle 0 is the
identity, so nothing was superposed, docked or minimised first.

The two that are not at the minimum are worth naming:

- **`t4_puncture_1k28`, rank 2 of 72.** Its landscape has a 120° period and
  three exactly equivalent minima at −88.793, −88.791 and −88.772. The
  deposited pose is one of them and the "better" angle beats it by **0.002**
  in a range of 16660. This is a tie, not a miss.
- **`atpsyn_bovine_6zqm`, rank 31 of 72.** The whole score range over the turn
  is **54.7**, against 1500–16000 for the entries that behave well. The bovine
  c8-ring and the γ stalk barely touch in this structure, so the landscape is
  nearly flat and the rank is noise about a mean. `f1c8_bovine_2xnd` is the
  same interface in a different entry with range 63.7 — also nearly flat, and
  it happens to land at rank 1. **Neither of these two entries carries
  information about the scorer**, and a later comparison should either drop
  them or weight by range.

---

## Why the period-match rate is 1 in 15

Not because the scorer gets the period wrong. Because **a deposited structure
is almost never exactly symmetric, and the test as specified demands that it
be.**

`descriptors()` measures the period by sliding the curve onto itself and
asking for agreement within 2% of the depth range. A Cn rotor turned by 360/n
is the same rotor *only if the ring is exactly Cn*. The last column of the
table is `spread`: how far the rotor's own chains miss being an exact Cn, in
degrees, as measured by superposing each chain onto its mates. Sorting
positives by it:

| entry | ring | spread (°) | power at the forced order | strict verdict |
| --- | --- | --- | --- | --- |
| `t4_puncture_1k28` | gp27 C3 | **0.000** | **0.964** | **match** |
| `vo_human_6wlw` | c9 | 0.672 | 0.000 | mismatch (see caveat) |
| `f1c8_bovine_2xnd` | c8 | 0.790 | 0.710 | mismatch |
| `vo_thermus_8yxz` | K12 | 0.804 | 0.552 | mismatch |
| `va_thermus_6qum` | K12 | 0.831 | 0.508 | mismatch |
| `t6ss_hcp_8gra` | Hcp6 | 1.312 | 0.697 | mismatch |
| `v1_ehirae_3vr4` | A3B3 | 2.495 | 0.100 | mismatch |
| `f1_yeast_8f2k` | α3β3 | 3.309 | 0.000 | mismatch |
| `f1_ps3_7l1r` | α3β3 | 7.788 | 0.007 | mismatch |
| `f1_bovine_2ck3` | α3β3 | 8.266 | 0.016 | mismatch |
| `f1_abaumannii_7yry` | α3β3 | 9.009 | 0.010 | mismatch |
| `f1_human_8h9i` | α3β3 | 9.497 | 0.040 | mismatch |

The one entry that matches is the one whose coordinates are exactly
symmetric — 1K28's assembly is **generated** from a single deposited chain by
crystallographic operators (chains `A`, `A-2`, `A-3`), so its C3 is exact to
machine precision, and 96% of its spectral power sits at the forced order.

At the other end are the F1-ATPases, 3° to 9.5° from exact C3 — and that is
not a defect in the structures. The three catalytic sites of F1 are in
*different* conformations; that asymmetry is the binding-change mechanism, the
thing the enzyme is for. Their landscape really does have period 360°. The
scorer is right and the test's premise is wrong for them.

Between the two extremes the relationship is clean: **rotor spread below about
1.4° puts more than half the curve's power at the forced order; above 3° it
collapses below 5%.** That graded measure, `expected_period_power`, is in every
result and in the summary (median over positives: **0.042**). It comes
straight out of `descriptors()`; no new scoring was written for it.

### Two caveats on the period column specifically

- **`vo_human_6wlw` is the outlier of the outliers** — spread 0.672° but
  essentially no power at the forced order. Its annotated C9 covers only nine
  of the ten subunits; the tenth (chain `0`, the c″ subunit) completes the
  physical ring but is outside the annotation, so the rotor that was scanned
  is a ring with a gap in it. The manifest says so. A later run should either
  scan all ten and call the fold 1, or drop the entry.
- **For the C5 stators the forced period is over-specified.** Their expected
  period is `360/lcm(5,2) = 36°`, which assumes the axle's annotated C2 is
  exact about the same axis. The ring's own 72° is the robust prediction. All
  five are excluded from the statistic anyway, for the reason below.

---

## What the 5-degree step can and cannot test

A period can only be checked if it is a whole number of scan steps. At 5°:

| forced period | from | on the 5° grid? |
| --- | --- | --- |
| 120°, 60°, 45°, 40°, 30° | C3, C6, C8, C9, C12 rings | yes — 15 positives |
| 72° (C5 on C1), 36° (C5 on C2) | the five ion-driven stators | **no** |

`descriptors()` reports these as `period_resolvable: false` with a note, and
`aggregate.py` excludes them rather than scoring them as failures — "the test
was not run" and "the test failed" are different results. So the denominator
is 15, not 20.

This is a consequence of the step the brief fixed, and it was not changed. A
2° scan (180 angles) would put 72° and 36° on the grid and bring all five
stators into the statistic; 360/7 needs finer still.

---

## What the separation numbers are actually measuring

**Weakly, and not what was intended.** Both measures are compromised, in
opposite ways.

`clash_free_fraction` is **degenerate**: 0.0 for 15 of 20 positives and for all
10 controls. The geometric backend counts a clash at 4.5 Å with 0.4 Å
tolerance, and a real interdigitated rotor-stator interface clashes somewhere
at nearly every angle of the turn — including, often, at the deposited angle.
The medians are therefore identical and the AUC of 0.70 rests entirely on five
positives that manage 1 to 6 clash-free angles out of 72. This measure has
almost no dynamic range here and should not be used for comparison without
being redefined.

`barrier_mean` separates in the right direction but only at **AUC 0.64**, and
the controls are the reason. `fetch.py` measures, for each control, the ring's
bore radius against the axle's shaft radius: **9 of the 10 have no clearance at
all** — the axle is simply fatter than the hole. Those controls are steric
walls, not plausible-but-wrong assemblies, and a scorer separating a real
interface from a 25 Å overlap is not being asked a hard question. The one
control that does fit (`ctrl_coax_hemolysin_motb`, bore 11.3 Å vs shaft 8.9 Å)
has `barrier_mean` 91.6 — below every positive except the two near-flat
entries named above (15.7 and 37.2). So the measure does discriminate when the
control is geometrically sensible; with one such control it cannot carry the
statistic.

The clearance was measured at build time and is recorded in each control's
result under `benchmark.fit`. **The control pairs were not re-picked after
seeing it**, because the brief fixed the two construction rules and this run is
the baseline; re-choosing pairs to improve a separation number is exactly the
tuning that was ruled out.

---

## What is in the set, and what is not

20 positives, every accession re-verified against the RCSB APIs on 2026-11-29:
title, method, resolution, `pdbx_struct_assembly`, the `rcsb_struct_symmetry`
annotations quoted verbatim in the manifest, the entity-to-chain map, and the
chain inventory of the assembly file itself.

- **Rotary ATPases (12):** F1 from bovine, human, yeast, *Bacillus* PS3 and
  *A. baumannii*; V1 from *E. hirae* and *Thermus*; the Vo/K rotor rings of
  *Thermus* and human; the bovine F1-c8 sub-complex; whole bovine ATP synthase;
  the *Thermus* V/A-ATPase.
- **Ion-driven stators (5):** MotAB from *C. jejuni* and *C. sporogenes*,
  PomAB in two states, ExbB-ExbD.
- **Three others:** the T4 cell-puncturing device, a T6SS Hcp-VgrG spike, and
  the RFC clamp loader on PCNA.

**The three designed axle-rotors the brief named are absent, and no substitute
was invented.** Courbet et al. 2022 deposited the D8-C4, D3-C5 and C3-C3
systems in EMDB as **maps with no fitted atomic model** — EMD-25575, EMD-25576,
EMD-25578, EMD-25579, EMD-25580, every one of them with an empty
`fitted_pdb_id_list`. A full-text search of the whole PDB for "axle" returns two
entries, neither a designed assembly. There are no coordinates to scan, so
those three systems cannot enter a benchmark of this shape at all; they would
need the maps plus a model built into them.

Also checked and rejected, with reasons, during verification: the flagellar
LP-ring entries (two concentric rings, no rod inside), the C-ring entries (all
components are rings, nothing on the axis), whole flagellar motors and
injectisomes (219 to 454 chains), and the yeast Vo (no cyclic annotation,
because its ring is hetero). `7CG0` was rejected because no cyclic symmetry is
annotated for it at all, which rule 1 cannot be satisfied without.

### Controls

Ten, under two stated rules, recorded per control in the manifest:

- **`ring-substitution` (4):** the real axle stays exactly where it was
  deposited and a ring of the **same annotated fold** from an unrelated complex
  is put where the real ring was — cholera toxin B and lumazine synthase and
  nucleoplasmin pentamers onto real MotB2, PomB2 and ExbD2 axles.
- **`coaxial-unrelated` (6):** a ring from one complex and an axle from
  another, on a common axis — α-hemolysin, Hcp3, FraC, SppA and Hfq rings with
  MotB2, the gp5 needle, γ stalks and the RFC spiral.

Both rules are mechanical. The foreign part is moved by the single rigid
transform that puts its own axis on the target axis and its centroid on the
target centroid; there is no docking, no clash relief and no search. Controls
have no deposited pose, so `deposited_rank` is written **null**, not 0 — and
`run.py` writes null by class, not by whether the number happens to exist.

---

## What should change before the next run

None of this was done here. It is the list a later comparison should start from.

1. **Scan at 2°, not 5°**, so the C5 stators' 72° and 36° land on the grid and
   the period statistic runs on 20 entries instead of 15. Cost is 180 angles
   instead of 72, which at the times measured here is still minutes.
2. **Give the period test a tolerance tied to the measured rotor spread**, or
   report `expected_period_power` as the primary number. As it stands the
   strict test is a symmetry-of-deposition detector, and it answers that
   question well — 1K28 is the proof — but it is not the question the
   benchmark was built to ask.
3. **Add a bore-versus-shaft clearance criterion to control selection**, stated
   in advance, so controls are plausible-but-wrong rather than impossible. The
   numbers are already measured and recorded; only the selection rule needs
   writing down.
4. **Redefine or drop `clash_free_fraction`.** At this clash tolerance it is
   0.0 almost everywhere. A softer measure — total overlap area, or the
   clash count at the best angle — would have range where this has none.
5. **Exclude near-flat landscapes from the rank statistic**, or weight by
   range. `atpsyn_bovine_6zqm` and `f1c8_bovine_2xnd` have ranges of 55 and 64
   against a positive median of 3063.
6. **Fix `vo_human_6wlw`** — scan all ten proteolipid subunits, or drop it.

---

## Files

| | |
| --- | --- |
| `manifest.yaml` | one entry per assembly, with the symmetry annotation each fold came from quoted verbatim |
| `fetch.py` | downloads `<id>-assembly1.cif`, asserts the chain inventory, builds the controls |
| `run.py` | the 5°/72-angle scan, resumable, one result JSON per entry |
| `aggregate.py` | `results/table.md` and `results/summary.json` |
| `common.py` | manifest reader, and `expected_period_of`, which takes the folds from the manifest and never from the axis detector |
| `results/<id>.json` | the full `descriptors()` output, plus the axis, the scan settings and the benchmark bookkeeping |

`cache/` and the per-angle `*.points.ndjson` are not committed: both are
regenerable, and together they are about 150 MB.
