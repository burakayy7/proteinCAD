"""Design runners.

A runner takes a job spec from the viewer and produces structures. There are two
kinds of job, and the same runners serve both:

    kind: binder   draw a backbone against the residues the user picked
    kind: fold     give that backbone a sequence, and check the sequence folds
                   back to it

The second is built here rather than in the browser (see `build_fold_spec`): it
needs the target exactly as it was sent to the model and the backbone exactly as
the model returned it, and both are already on this side.

Everything about *where* the work happens lives behind the runner interface, so
the browser, the job queue and the API do not change when the model does:

    MockRunner    local, no GPU. Places a real helical bundle where the volume
                  was drawn, so the whole workflow can be tested offline.
    HttpRunner    posts the spec to a GPU endpoint -- a Colab notebook, an EC2
                  box, anything that speaks the contract in notebooks/. The URL
                  comes from configuration, never from the code.
    Ec2Runner     the same, on an instance it starts first and lets stop again
                  when nothing needs it. Only the address differs, and only
                  because a stopped instance gets a new one each time.

Adding RFdiffusion locally means one more subclass whose `run` shells out to it
and reads the output directory. The contract it has to satisfy is small:

    run(spec, job) -> None, calling job.add_design(name, pdb, metrics) per result
                      and checking job.cancelled between designs.

The spec is documented in web/src/design/spec.js; the fields a binder runner
needs are target.pdb (a cropped target in scene coordinates), target.hotspots
(["A59", ...]), binder.contigs, binder.lengthMin/Max and run.numDesigns.
"""

from __future__ import annotations

import json
import math
import random
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

from . import config as configuration, ec2, mock_design, mutations as point_mutations
from .colab_worker import (
    atom_lines, close_contacts, coordinates, describe_options, engine_of, esm3_layout,
    esm3_option_problems, esm3_plan, heavy_atoms, mode_spec, mode_spec_for,
    option_problems, split_marked, thread_sequence, with_coordinates, DEFAULT_MODE,
    ENGINES_BY_ID, ESM3_API_SIGNUP, ESM3_DEFAULT_MODE, ESM3_MODES_BY_ID,
    Esm3Generator, MODES_BY_ID, PROTEINA_DEFAULT_MODE, PROTEINA_MODES_BY_ID,
    PROTEINA_SEARCH_BY_ID, proteina_input_spec, proteina_mode_spec,
    PlacerGenerator, placer_describe_options, placer_mode_spec,
    placer_option_problems, placer_prepare, placer_site_problems, PLACER_DEFAULT_MODE,
    PLACER_KEEP, PLACER_MODES_BY_ID, PLACER_SAMPLES,
    infer_site, ligand_residues, site_absences, site_name,
    bioemu_plan, BIOEMU_SAMPLERS_BY_ID,
    PLACER_INLINE_SAMPLES, PLACER_SAMPLES_MAX,
    DEFAULT_STEPS, designs_that_fit, estimate_seconds, minutes, residues_that_fit,
    RFAA_DEFAULT_MODE, RFAA_MODES_BY_ID, RFAA_SEQUENCE_NOTE, RFAA_STEPS_LIGAND,
    RFAA_STEPS_MOTIF, rfaa_input_problems, rfaa_mode_spec, rfaa_option_problems,
    RFD3_DEFAULT_MODE, RFD3_MODES_BY_ID, Rfd3Generator,
    marked_positions, position_table, protein_chains, rfd3_mode_spec, rfd3_plan,
    designed_sources,
    ca_only_problem, ProditGenerator, PRODIT_DEFAULT_MODE, PRODIT_MAX_LENGTH,
    PRODIT_MODES_BY_ID, prodit_mode_spec, prodit_plan,
    BOLTZ_IDS, BOLTZ_MODEL, BOLTZ_MODELS, BOLTZ_RECYCLES, BOLTZ_SAMPLES, BOLTZ_STEPS,
    BOLTZ_STEP_SCALE, BOLTZ_LABELS, FOLDERS, boltz_chains, boltz_problems, folder_of,
    predict_describe_options, stack_pdb,
    RpxDockGenerator, dock_architecture, dock_describe_options, dock_mode_spec, dock_plan,
    dock_run,
    FoldGenerator, LigandMPNN, NoFolder, LIGANDMPNN_NOISE, SEQUENCERS, sequencer_of,
    DynamicMPNN, DYNAMICMPNN_CHECKPOINTS, DYNAMICMPNN_MAX_STATES, DYNAMICMPNN_MIN_STATES,
    DYNAMICMPNN_WEIGHTS, NO_DYNAMICMPNN_HOLD, NO_DYNAMICMPNN_ONE_STATE,
    NO_DYNAMICMPNN_WEIGHTS, NO_DYNAMICMPNN_MANY_CHAINS, TOO_MANY_DYNAMICMPNN_STATES,
    state_chains_of,
)
from .structure import parse

# Chain ids a PDB file can carry, one column wide. Used to find the binder a
# name that does not collide with the target it is being joined to.
CHAIN_IDS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"


class RunnerError(RuntimeError):
    """A run failed for a reportable reason -- a missing model, a rejected
    config, an unreachable endpoint. Worth showing the user; not worth a
    traceback, because nothing here is broken."""


class Runner:
    name = "runner"
    # Which design engines this runner can actually run. Empty means all of
    # them, which is true of everything that owns a GPU: the worker behind it
    # has every model installed. It is not true of a runner that is one hosted
    # model, and a caller that cannot see the difference finds out by having a
    # job refused -- so it is declared rather than discovered.
    engines: tuple = ()
    # Whether it can run the second stage: a sequence for a backbone, and an
    # independent fold of that sequence. The number at the end of the loop
    # comes from here, so a runner without it designs but does not finish.
    does_fold = True
    # And the third: scoring a site with PLACER. Declared separately because
    # the two stages are independent -- the `placer` runner does this and
    # neither of the others, and `forge` does stage one and neither of these --
    # so one flag could not say which a runner has.
    does_placer = True
    # And predicting a complex with Boltz-1, declared on the same terms.
    does_predict = True
    # And docking with RPXDock.
    does_dock = True

    def run(self, spec: dict, job) -> None:  # pragma: no cover - interface
        raise NotImplementedError


# --------------------------------------------------------------------- mock


class MockRunner(Runner):
    """Generates a placed helical bundle. Useful for everything except biology."""

    name = "mock"

    def __init__(self, delay: float = 0.6):
        self.delay = delay

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind == "fold":
            return self.fold(spec, job)
        if kind == "placer":
            return self.placer(spec, job)
        if kind == "predict":
            return self.predict(spec, job)
        if kind == "dock":
            return self.dock(spec, job)
        if kind == "ensemble":
            # Deliberately NOT mocked. Every other kind here has a placeholder
            # because a placeholder of a backbone is obviously not a design;
            # a placeholder ENSEMBLE is a pile of structures with a spread and
            # clusters in it, which is indistinguishable from a result and
            # would be read as one. So the mock refuses by name.
            raise RunnerError(
                "the mock runner cannot stand in for a sampled ensemble. A made-up pile of "
                "structures has a spread and clusters in it like a real one, so there would be "
                "no way to tell it from a result. Nothing was generated. BioEmu has never run "
                "in this build -- see docs/bioemu2.md.")

        target = spec.get("target", {})
        volume = spec.get("volume")
        binder = spec.get("binder", {})
        count = int(spec.get("run", {}).get("numDesigns", 1) or 1)
        seed = int(spec.get("run", {}).get("seed", 0) or 0)

        # The all-atom engine's placeholder is a different shape from the
        # others', and that is the point of having one. A real design from it
        # comes back holding the ligand it was built around -- that file is what
        # `inspect_site`, `score_site` and the viewer's ion rendering are then
        # pointed at -- so a placeholder without the ligand would exercise a
        # pipeline nobody runs. Still placeholder geometry, labelled as loudly
        # as every other mock: no model chose a single coordinate of it.
        if engine_of(spec) == "rfdiffusion_aa":
            return self.ligand_bundle(spec, job)
        # RFdiffusion3's length is one subunit, where RFdiffusion's is the whole
        # assembly -- so the same number means a different ring, and a stand-in
        # that read it the other way would teach whoever tried it the wrong rule.
        per_subunit = (engine_of(spec) == "rfdiffusion3"
                       and bool(rfd3_mode_spec(spec.get("mode")).get("per_subunit")))

        centre, axis = site_frame(target, volume)
        low = int(binder.get("lengthMin", 60))
        high = max(low, int(binder.get("lengthMax", low)))
        # The one instruction a symmetric protocol is *made of* is the fold, and
        # a length-only bundle throws it away: ask for a C10 ring and you get one
        # long ribbon, which then reads as a ring, a shell or a capsule depending
        # only on what you were hoping for. Honouring the symmetry here costs a
        # rotation per copy and means the geometry tools -- assembly_axis,
        # make_ring, the clash counter -- see the architecture that was asked for
        # even though no model chose the subunit.
        copies = symmetry_copies(spec)

        for index in range(count):
            if job.cancelled:
                return
            if self.delay:
                time.sleep(self.delay)
            rng = random.Random(seed + index)
            length = rng.randint(low, high)
            if per_subunit and copies > 1:
                length *= copies
            shared = {"placeholder": True, "source": "mock",
                      "note": "placeholder geometry, not a design"}
            if copies > 1:
                chains = mock_design.symmetric_assembly(length, copies, seed=seed + index)
                pdb = mock_design.assembly_to_pdb(
                    chains,
                    title=f"mock C{copies} assembly {index + 1} (placeholder geometry)",
                )
                job.add_design(f"mock_{index + 1:02d}", pdb, {
                    **shared,
                    "chains": len(chains),
                    "residues": sum(len(c) for c in chains),
                    "symmetry": f"c{copies}",
                })
                continue
            residues = mock_design.helical_bundle(length, seed=seed + index)
            mock_design.orient_and_place(residues, axis, centre)
            pdb = mock_design.to_pdb(
                residues,
                chain_id="A",
                title=f"mock design {index + 1} against {target.get('name', 'target')}",
            )
            job.add_design(
                f"mock_{index + 1:02d}",
                pdb,
                {
                    **shared,
                    "residues": len(residues),
                    "radius_of_gyration": round(mock_design.radius_of_gyration(residues), 2),
                },
            )


    def ligand_bundle(self, spec: dict, job) -> None:
        """A placeholder bundle wrapped round the ligand, with the ligand in it.

        Centred ON the ligand rather than standing off it, which is the one
        place this differs from `site_frame`'s rule: a ligand binder encloses
        what it binds, where a protein binder approaches a surface from
        outside.
        """
        target = spec.get("target", {}) or {}
        binder = spec.get("binder", {}) or {}
        run = spec.get("run", {}) or {}
        ligand = str(target.get("ligand") or "").strip().upper()
        count = int(run.get("numDesigns", 1) or 1)
        seed = int(run.get("seed", 0) or 0)
        low = int(binder.get("lengthMin", 100))
        high = max(low, int(binder.get("lengthMax", low)))

        held = [line for line in atom_lines(target.get("pdb", "") or "")
                if line.startswith("HETATM") and line[17:21].strip().upper() == ligand]
        centre = mock_design.centroid(
            [(float(line[30:38]), float(line[38:46]), float(line[46:54]))
             for line in held]) if held else (0.0, 0.0, 0.0)

        for index in range(count):
            if job.cancelled:
                return
            if self.delay:
                time.sleep(self.delay)
            rng = random.Random(seed + index)
            residues = mock_design.helical_bundle(rng.randint(low, high), seed=seed + index)
            mock_design.orient_and_place(residues, (0.0, 0.0, 1.0), centre)
            pdb = mock_design.to_pdb(
                residues, chain_id="A",
                title=f"mock ligand design {index + 1} around {ligand or 'nothing'} "
                      "(placeholder geometry)")
            lines = renumber([line for line in atom_lines(pdb)] + ["TER"] + held)
            job.add_design(
                f"mock_{index + 1:02d}",
                "\n".join(lines) + "\nEND\n",
                {
                    "placeholder": True, "source": "mock",
                    "note": "placeholder geometry, not a design",
                    "ligand": ligand,
                    "ligand_atoms": len(held),
                    "residues": len(residues),
                },
            )

    def fold(self, spec: dict, job) -> None:
        """Stage two, without a model: real geometry, invented chemistry.

        The contacts are measured off the actual coordinates, so the numbers
        that describe *where* the binder sits are true. The sequence is not a
        design and says so -- there is no way to fake that part usefully, and
        pretending otherwise is how a placeholder ends up in a slide.
        """
        subject = spec.get("complex", {})
        chains = [c for c in (subject.get("binderChains") or []) if c]
        lines = list(atom_lines(subject.get("pdb", "")))
        wanted = set(chains)
        binder = {chain: [line for line in lines if line[21] == chain] for chain in chains}
        if not chains or not all(binder.values()):
            raise RunnerError(f"the complex has no chains {', '.join(chains) or '(none named)'}")
        target = heavy_atoms(line for line in lines if line[21] not in wanted)

        run = spec.get("run", {})
        seed = int(run.get("seed", 0) or 0)
        for index in range(max(1, int(run.get("numDesigns", 1) or 1))):
            if job.cancelled:
                return
            if self.delay:
                time.sleep(self.delay)
            rng = random.Random(seed + index)
            threaded, parts = [], []
            for chain in chains:
                residues = len({line[22:27] for line in binder[chain]})
                sequence = "".join(rng.choice("AEKLRQVIDNSTFYGP") for _ in range(residues))
                parts.append(sequence)
                threaded += thread_sequence(binder[chain], sequence)
            pdb = "\n".join(threaded) + "\nEND\n"
            metrics = {
                "source": "mock",
                "sequence": "/".join(parts),
                "contacts": close_contacts(heavy_atoms(atom_lines(pdb)), target),
                "note": "placeholder sequence, not a design",
            }
            # A site score is the measurement, and an invented one is
            # indistinguishable from a measured one in every table it reaches.
            # So the mock does not make one up: it says what it cannot do, in
            # the field where the number would have been.
            score = spec.get("score") if isinstance(spec.get("score"), dict) else {}
            if score:
                metrics.update({
                    "site": site_name(score.get("site") or {}),
                    "site_mode": str(score.get("mode") or ""),
                    "site_scored": False,
                    "site_error": "the mock runner cannot score a site -- PLACER is a "
                                  "real model. Run this on a GPU runner, or set PLACER "
                                  "up locally: it needs no GPU",
                })
            job.add_design(f"seq_{index + 1:02d}", pdb, metrics)

    def placer(self, spec: dict, job) -> None:
        """Stage three, without a model: the structure, and no scores at all.

        This one is deliberately barer than the other two mocks. Those invent a
        shape or a sequence, which are plainly placeholders when you look at
        them -- a mock helix is visibly not a design. A prmsd is a number
        between 0 and 10 and there is no way to look at one and tell that it
        was made up, so none is produced. What comes back is the site's own
        coordinates, unchanged, with `placeholder` set and nothing to read.

        Which makes this useful for exactly what a mock is for -- checking that
        a spec is accepted, a job runs, a result lands and the panel draws it --
        and useless for anything else, which is correct.
        """
        subject = spec.get("subject") or {}
        lines = list(atom_lines(subject.get("pdb", "")))
        if not lines:
            raise RunnerError("the structure to score has no atoms in it")
        site = spec.get("site") or {}
        where = (site.get("targetRes")
                 or ", ".join(site.get("predictLigand") or []) or "the site")
        run = spec.get("run") or {}
        for index in range(max(1, int(run.get("keep", 1) or 1))):
            if job.cancelled:
                return
            if self.delay:
                time.sleep(self.delay)
            job.add_design(f"placer_{index + 1:02d}", "\n".join(lines) + "\nEND\n", {
                "placeholder": True,
                "source": "mock",
                "rank": index + 1,
                "mode": spec.get("mode") or "pocket",
                "site": where,
                "samples": int(run.get("samples", 0) or 0),
                # No prmsd, no plddt and no verdict. A made-up confidence is
                # indistinguishable from a measured one, so there is not one.
                "note": "placeholder ensemble, not a prediction — these are the "
                        "input coordinates and there are no scores",
            })


    def predict(self, spec: dict, job) -> None:
        """A prediction, without a model: coordinates, and no confidence at all.

        As bare as the one above and for the same reason. An ipTM is a number
        between nought and one, and nobody can look at one and tell it was made
        up -- so there is not one.
        """
        given = (spec.get("reference") or {}).get("pdb") or ""
        run = spec.get("run") or {}
        residues = sum(len(c.get("sequence") or "") for c in spec.get("chains") or [])
        for index in range(max(1, int(run.get("numDesigns", 1) or 1))):
            if job.cancelled:
                return
            if self.delay:
                time.sleep(self.delay)
            pdb = given or mock_design.to_pdb(
                mock_design.helical_bundle(max(20, residues), seed=index), chain_id="A",
                title="mock prediction (placeholder geometry)")
            job.add_design(f"boltz_{index + 1:02d}", pdb, {
                "placeholder": True, "source": "mock", "rank": index + 1,
                "note": "placeholder, not a prediction -- there are no scores",
            })

    def dock(self, spec: dict, job) -> None:
        """A dock, without a search: what was handed in, where it was.

        Not even a made-up arrangement. Two proteins placed beside each other
        look exactly like two proteins docked, so nothing is placed.
        """
        bodies = spec.get("bodies") or []
        pdb = stack_pdb(*[list(atom_lines(body.get("pdb", ""))) for body in bodies])
        for index in range(max(1, int((spec.get("run") or {}).get("numDesigns", 1) or 1))):
            if job.cancelled:
                return
            if self.delay:
                time.sleep(self.delay)
            job.add_design(f"dock_{index + 1:02d}", pdb, {
                "placeholder": True, "source": "mock", "rank": index + 1,
                "architecture": spec.get("architecture"),
                "note": "placeholder: nothing was docked and there are no scores",
            })


# RFdiffusion's own binder guidance is three to six hotspots, and the feature is
# a one-hot per target residue: it says "come here". Saying it about every
# residue says nothing, and costs more than nothing -- the model is being told
# the whole surface is the interface, which is not a site any binder can aim at.
# `site: "protein"` on a cropped target selects exactly that, so the mistake is
# one word wide and silent, and the result is a chain that lands somewhere
# arbitrary with a plausible-looking contact count.
HOTSPOT_CAP = 30
HOTSPOT_SHARE = 0.75


def check_hotspots_are_a_patch(target: dict) -> None:
    spots = [s for s in (target.get("hotspots") or []) if s]
    if not spots:
        return
    residues = int(target.get("residues") or 0)
    share = len(spots) / residues if residues else 0.0
    if len(spots) <= HOTSPOT_CAP and share < HOTSPOT_SHARE:
        return
    whole = (f" -- that is {share:.0%} of the {residues} residues sent"
             if residues else "")
    raise ValueError(
        f"spec.target.hotspots names {len(spots)} residues{whole}, which is a surface "
        f"rather than a site. A hotspot tells RFdiffusion where the interface should "
        f"be, so naming all of them tells it nothing and the binder lands wherever it "
        f"likes. Pick the patch you actually want contacted -- three to six is "
        f"RFdiffusion's own guidance -- by passing `site` as a list of residue labels "
        f"(e.g. [\"A41\", \"A44\", \"A48\"]) or a selection that resolves to a patch, "
        f"and use build_spec to see what it chose before spending a GPU on it")


# Engines whose time per design is NOT the fit `estimate_seconds` is. Applying
# RFdiffusion's arithmetic to them would refuse jobs that fit and accept jobs that
# do not -- a guess dressed as a limit -- so they have no guard rather than a
# flattering one. RFdiffusionAA is the one that looks as though it should be in:
# same entry point and denoiser, but a 32-block all-atom network that runs 100 or
# 200 steps where RFdiffusion runs 50, so RFdiffusion's rate would underestimate
# it, which is the dangerous direction. RFdiffusion3 has been measured, on a
# laptop's GPU, and that says nothing about a T4. For all of these a job is sized
# from a pilot's measured seconds per design, which is what the agent is told to do.
UNCALIBRATED_ENGINES = ("esm3", "proteina", "rfdiffusion_aa", "rfdiffusion3")


def unfinishable(spec: dict, limit: int) -> str:
    """Why this job cannot finish inside `limit` seconds, or "" if it can or we cannot tell.

    The limit is a wall, not a budget: a job stopped at 59 minutes returns nothing
    at all, so the hour buys exactly as much as not starting. The worker stops it
    there and the only advice in that failure is "fewer designs, or a smaller
    target"; running the arithmetic before the job exists turns that hour into an
    instant refusal that names the two numbers that fit.

    The one function both ends call: the hosted API refuses with it, so the Design
    panel, the page's agent and anyone holding a token get the same answer from the
    same place, and the agent on this machine says it before it asks for approval.
    It used to live only in the agent here, which left the page's agent -- the one on
    the live site -- with nothing between it and the wall except a cap on how many
    designs a job could ask for.

    Reads only what RFdiffusion is told: the length off `binder`, the count and
    steps off `run`. A hand-written contig states lengths this cannot read, so it is
    left alone, and so is anything it is not calibrated for (above).
    """
    if str(spec.get("engine") or "") in UNCALIBRATED_ENGINES:
        return ""
    binder = spec.get("binder") or {}
    run = spec.get("run") or {}
    if str(binder.get("contigs") or "").strip():
        return ""
    residues = int(binder.get("lengthMax", 0) or binder.get("lengthMin", 0) or 0)
    if residues < 1:
        return ""
    designs = int(run.get("numDesigns") or 1)
    steps = int(run.get("steps") or DEFAULT_STEPS)
    wanted = estimate_seconds(residues, designs, steps)
    if wanted <= limit:
        return ""

    copies = symmetry_copies(spec)
    fits = designs_that_fit(residues, limit, steps)
    smaller = residues_that_fit(limit, designs, steps, multiple=max(1, copies))
    advice = []
    if fits >= 1:
        advice.append(f"{fits} design{'s' if fits > 1 else ''} at this size "
                      "(submit the rest as separate jobs)")
    if smaller >= 4 * max(1, copies):
        per = f", {smaller // copies} per subunit" if copies > 1 else ""
        advice.append(f"{smaller} residues{per} at {designs} design"
                      f"{'s' if designs > 1 else ''}")
    if steps >= 40:
        advice.append("steps: 25, which halves the cost and still gives a backbone "
                      "worth triaging")
    return (
        f"this job cannot finish: {designs} design{'s' if designs > 1 else ''} of "
        f"{residues} residues at {steps} steps is about {minutes(wanted)} of GPU time, "
        f"and the worker stops a job at {minutes(limit)} and returns nothing. "
        f"RFdiffusion denoises every copy every step, so symmetry does not make this "
        f"cheaper -- cost goes as the square of the TOTAL length. What fits: "
        + "; or ".join(advice) + ".")


def symmetry_copies(spec: dict) -> int:
    """How many copies the job's symmetry asks for, or 1 if it asks for none.

    Reads the same `run.symmetry` string RFdiffusion is given -- `c10`, `d3`,
    `tetrahedral` -- because that is the job's own statement of what it wants,
    and a stand-in that reads it from somewhere else can disagree with the real
    runner about the same spec.
    """
    text = str((spec.get("run") or {}).get("symmetry") or "").strip().lower()
    if not text:
        return 1
    cyclic = re.match(r"^c(\d+)$", text)
    if cyclic:
        return max(1, int(cyclic.group(1)))
    dihedral = re.match(r"^d(\d+)$", text)
    if dihedral:
        return max(1, int(dihedral.group(1)) * 2)
    return {"tetrahedral": 12, "octahedral": 24, "icosahedral": 60}.get(text, 1)


def site_frame(target: dict, volume: dict | None):
    """Where to put the new chain, and which way it should point.

    A drawn volume wins. Otherwise sit just off the picked residues, pointing
    away from the middle of the cropped target -- which is the direction a
    binder would approach from.
    """
    if volume and volume.get("centre"):
        axis = volume.get("axis") or [0.0, 0.0, 1.0]
        return tuple(volume["centre"]), tuple(axis)

    pdb = target.get("pdb", "")
    structure = parse(pdb, name=target.get("name", "target")) if pdb else None
    if not structure or not structure.coords:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 1.0)

    wanted = set(target.get("hotspots", []))
    picked = []
    for residue in structure.residues:
        if f"{residue.chain}{residue.seq}" not in wanted:
            continue
        for i in range(residue.start, residue.end + 1):
            if structure.atom_names[i] == "CA":
                picked.append(structure.coords[i])
    if not picked:
        picked = structure.coords

    site = mock_design.centroid(picked)
    middle = mock_design.centroid(structure.coords)
    outward = mock_design.sub(site, middle)
    if mock_design.norm(outward) < 1e-3:
        outward = (0.0, 0.0, 1.0)
    outward = mock_design.unit(outward)
    # Stand off far enough that the bundle is not inside the target.
    centre = mock_design.add(site, mock_design.scale(outward, 22.0))
    return centre, outward


# --------------------------------------------------------------------- http


class HttpRunner(Runner):
    """Hands the job to a GPU endpoint and waits for it.

    The contract, deliberately tiny so a notebook can implement it:

        POST {url}/design        {spec}  -> {"job_id": "..."}
        GET  {url}/design/{id}           -> {"status": "...", "progress": n,
                                             "designs": [{"name","pdb","metrics"}],
                                             "error": "..."}

    `Authorization: Bearer <token>` is sent when a token is configured.
    """

    name = "remote"

    def __init__(self, url: str, token: str = "", timeout: int = 120, poll: float = 3.0, name: str = "remote"):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.poll = poll
        self.name = name

    # A tunnel in front of the worker answers even when the worker does not, so
    # gateway codes have to be read as "nothing is serving", not "network down".
    GATEWAY_CODES = {502, 503, 504, 521, 522, 523, 530}

    def _request(self, path: str, payload=None):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(f"{self.url}{path}", data=data, headers=headers,
                                         method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            raise RunnerError(self._explain_http(error, path)) from error
        except urllib.error.URLError as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, socket.gaierror):
                # The name is gone from DNS, which for a quick tunnel means the
                # tunnel itself has closed rather than anything being wrong here.
                raise RunnerError(
                    f"{self.url} no longer resolves — the tunnel has closed. Re-open it in "
                    "the notebook (start_tunnel()), then restart proteinCAD with the new URL "
                    "and token."
                ) from error
            raise RunnerError(
                f"cannot reach {self.url} ({reason}). Is the tunnel still open?"
            ) from error

    def _explain_http(self, error, path: str) -> str:
        code = error.code
        if code in self.GATEWAY_CODES:
            return (f"{self.url} answered {code}: the tunnel is up but nothing is serving "
                    "behind it. The worker process is not running — re-run the worker cell "
                    "in the notebook and check its output.")
        if code in (401, 403):
            return (f"{self.url} rejected the request ({code}). The token does not match the "
                    "one the worker was started with.")
        if code == 404:
            return (f"{self.url} has no {path}. Is that URL the proteinCAD worker, and not "
                    "something else?")
        detail = ""
        try:
            detail = error.read().decode()[:400]
        except Exception:
            pass
        return f"{self.url} returned {code}{': ' + detail if detail else ''}"

    def run(self, spec: dict, job) -> None:
        started = self._request("/design", spec)

        remote_id = started.get("job_id") or started.get("id")
        if not remote_id:
            raise RunnerError(f"endpoint did not return a job id: {started}")

        seen = 0
        hiccups = 0
        while True:
            if job.cancelled:
                try:
                    self._request(f"/design/{remote_id}/cancel", {})
                except Exception:
                    pass
                return

            time.sleep(self.poll)
            try:
                state = self._request(f"/design/{remote_id}")
                hiccups = 0
            except RunnerError:
                # Quick tunnels drop the odd request; only give up if it keeps up.
                hiccups += 1
                if hiccups >= 5:
                    raise
                continue

            job.stage = state.get("stage", "") or job.stage
            job.command = state.get("log", "") or job.command
            # A remote endpoint is a copy of colab_worker.py somebody else
            # installed, so it has the same question over it as the cloud
            # image: is it this code? It says, if it is new enough to.
            # getattr, because a runner is handed whatever has the job's
            # shape -- the panel's own object in one place and a stand-in
            # in the checks -- and this field is newer than both.
            job.worker = state.get("worker", "") or getattr(job, "worker", "")

            for design in state.get("designs", [])[seen:]:
                try:
                    job.add_design(
                        design.get("name", f"design_{seen + 1}"),
                        design.get("pdb", ""),
                        design.get("metrics", {}),
                    )
                except ValueError as error:
                    # The endpoint's fault, not ours: worth the message, not a
                    # traceback.
                    raise RunnerError(f"{self.url} returned something unusable: {error}") from error
                seen += 1

            status = state.get("status", "running")
            if status in ("done", "complete", "finished"):
                return
            if status in ("failed", "error"):
                why = state.get("error") or "the endpoint reported a failure"
                mismatch = job.worker_mismatch() if hasattr(job, "worker_mismatch") else ""
                raise RunnerError(f"{why}\n\n{mismatch}" if mismatch else why)


# ---------------------------------------------------------------------- ec2


class Ec2Runner(Runner):
    """The same HTTP contract, on a box this app turns on and off.

    A GPU instance bills by the second whether or not it is computing, so it is
    kept stopped and the job that needs it wakes it. From the job's point of
    view this is HttpRunner with a slow first request: the spec, the polling and
    the results are identical, which is the point -- nothing else in the app
    knows the difference between a design run on Colab and one run here.

    The lifecycle lives in ec2.py; this is only the join between it and the
    queue. See proteincad/ec2.py for what stops the instance again.
    """

    name = "ec2"

    def __init__(self, machine, token: str = "", timeout: int = 120, poll: float = 3.0):
        self.machine = machine
        self.token = token
        self.timeout = timeout
        self.poll = poll

    def run(self, spec: dict, job) -> None:
        try:
            with self.machine.session(job) as url:
                # Built per run rather than held: a stopped instance comes back
                # with a different address every time, and a runner that
                # remembered the old one would spend the job talking to nothing.
                HttpRunner(url, token=self.token, timeout=self.timeout,
                           poll=self.poll, name=self.name).run(spec, job)
        except ec2.Cancelled:
            # The user cancelled while the box was booting. The queue reads a
            # clean return plus job.cancelled as cancelled; an exception here
            # would file it as a failure instead.
            return
        except ec2.Ec2Error as error:
            raise RunnerError(str(error)) from error


# --------------------------------------------------------------------- cloud


class ForgeRunner(Runner):
    """ESM3 over EvolutionaryScale's hosted API, from this machine.

    The only runner here that needs no GPU anywhere. The others all answer the
    question "whose GPU" -- a notebook's, an instance's, the deployment's --
    and this one dissolves it: the model runs on their hardware, so a design is
    an HTTP request and the process making it is this one. No weights to fetch,
    no instance to boot, no idle timer to watch, and no hour-long wall to
    estimate against, because nothing here is diffusing anything.

    It is also the narrowest. ESM3 is a backbone engine and nothing else, so a
    job for RFdiffusion or for the sequence-and-fold stage is refused by name
    rather than quietly redirected -- a runner that silently ran a different
    model than the one asked for would be worse than one that cannot run it.
    """

    name = "forge"
    engines = ("esm3",)
    does_fold = False

    def __init__(self, api_url: str, token: str, model: str = "", python: str = ""):
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.model = model
        self.python = python or sys.executable

    def _generator(self, work=None) -> Esm3Generator:
        kwargs = {"api_url": self.api_url, "token": self.token, "python": self.python}
        if self.model:
            kwargs["model"] = self.model
        return Esm3Generator(work=work, **kwargs)

    def run(self, spec: dict, job) -> None:
        kind = spec.get("kind") or "binder"
        if kind != "binder":
            raise RunnerError(
                f"the `forge` runner is ESM3 only, and ESM3 does not do the {kind} "
                "stage. Send this one to a runner with a GPU, or score the backbone "
                "on the ptm and plddt ESM3 returned with it.")
        if engine_of(spec) != "esm3":
            raise RunnerError(
                f"the `forge` runner is ESM3 only: it cannot run "
                f"{engine_of(spec)}. Either set the engine to esm3, or send this "
                "job to a runner with a GPU.")

        generator = self._generator(work=getattr(job, "dir", None))
        problems = generator.problems()
        if problems:
            raise RunnerError("; ".join(problems))

        # Driven through the shared adapter, which is where the note about
        # the generators speaking the worker's dict lives.
        drive_generator(
            generator, spec, job,
            nothing="ESM3 returned nothing and said nothing. If this is the first "
                    f"run, check the token at {ESM3_API_SIGNUP} is still valid.")


def drive_generator(generator, spec: dict, job, nothing: str = "") -> None:
    """Run one of the worker's generators in this process, against a Job.

    The generators in colab_worker.py predate the Job object and speak the
    worker's dict: they read `cancel` and write `stage`, `error`, `log`,
    `progress` and `designs`. Adapted here rather than changed there, because
    the same generators run inside the GPU worker where that dict is what
    exists -- and adapted in one place rather than per runner, because the
    pumping is fiddly and two copies of it is two things to keep in step.

    The pump matters: a run that takes minutes would otherwise be a blank
    progress bar until the end, and a cancel would not be noticed until the
    model had finished the work nobody wanted.

    `nothing` is what to say when the generator returns no designs and no
    error, which is a different fault from a failure and reads as a hang
    without a sentence of its own.
    """
    shared: dict = {"id": getattr(job, "id", "local"), "cancel": False,
                    "stage": "", "error": "", "log": "", "progress": 0,
                    "designs": []}
    seen = 0
    done = threading.Event()

    def pump():
        nonlocal seen
        while not done.wait(0.4):
            shared["cancel"] = bool(job.cancelled)
            job.stage = shared["stage"]
            while seen < len(shared["designs"]):
                design = shared["designs"][seen]
                seen += 1
                job.add_design(design["name"], design["pdb"], design["metrics"])

    watcher = threading.Thread(target=pump, daemon=True)
    watcher.start()
    try:
        generator.generate(spec, shared)
    finally:
        done.set()
        watcher.join(timeout=5)

    job.command = shared.get("log") or ""
    job.stage = shared.get("stage") or job.stage
    if shared.get("error"):
        raise RunnerError(shared["error"])
    # Anything the pump did not reach before the run ended.
    for design in shared["designs"][seen:]:
        job.add_design(design["name"], design["pdb"], design["metrics"])
    if not job.designs and not job.cancelled and nothing:
        raise RunnerError(nothing)


class PlacerRunner(Runner):
    """PLACER, on this machine.

    The only runner here that runs a real model locally and needs no account,
    no instance and no tunnel -- which is a property of PLACER rather than a
    choice made here. Its weights are 61 MB and come with its checkout, and it
    picks cuda, mps or cpu on its own: a model is a second or two on a card,
    about a minute on eight CPU cores, and on Apple silicon it uses the GPU
    that is already in the laptop. So the usual question this app asks --
    whose GPU, and who is paying for it -- does not arise.

    That makes it the one runner that is offered because an environment exists
    rather than because a credential does, and the narrowest: it is one stage,
    so a backbone or a fold job is refused by name rather than redirected.

    It is deliberately not in REAL_RUNNERS. That list is what `preferred_runner`
    picks a *default* from, and a deployment whose only real runner were this
    one would default every design job to a runner that refuses design jobs.
    It is reached by asking for it -- which the panel and the agent do, for the
    one kind of job it serves.
    """

    name = "placer"
    # No backbone engines at all, which is the honest answer rather than the
    # empty-means-everything default.
    engines = ("none",)
    does_fold = False
    does_placer = True
    does_predict = False
    does_dock = False

    def __init__(self, python: str = "", home: str = "", weights: str = ""):
        self.generator = PlacerGenerator(python=python, home=home, weights=weights)

    def problems(self) -> list:
        return self.generator.problems()

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind != "placer":
            raise RunnerError(
                f"the `placer` runner only scores a site; it cannot run the {kind} "
                "stage. PLACER predicts side chains and ligand poses in a structure "
                "that already exists -- it does not design one. Send this job to a "
                "runner with a GPU.")
        problems = self.generator.problems()
        if problems:
            raise RunnerError("; ".join(problems))
        drive_generator(
            self.generator, spec, job,
            nothing="PLACER returned no models and said nothing. The site may be "
                    "outside the structure, or the crop may have come back empty.")


class Rfd3Runner(Runner):
    """RFdiffusion3, on this machine.

    The only runner here that *designs* with a real model on hardware somebody
    already owns: no account, no instance, no tunnel, and on Apple silicon the
    GPU that is in the laptop. Offered when its environment and its checkpoint
    are there and absent when they are not, like `placer`.

    Unlike `placer` it is in REAL_RUNNERS, because a design job is what it is
    for -- so a laptop with this installed and nothing else designs for real by
    default rather than falling back to placeholder geometry. It is one engine,
    so a job for another is refused by name, and it has no second stage: a
    design from it carries its own sequence, and the independent check that the
    sequence folds still needs a runner with a GPU.
    """

    name = "rfd3"
    engines = ("rfdiffusion3",)
    does_fold = False
    does_placer = False
    does_predict = False
    does_dock = False

    def __init__(self, python: str = "", weights: str = ""):
        self.generator = Rfd3Generator(python=python, weights=weights)

    def problems(self) -> list:
        return self.generator.installed()

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind != "binder":
            raise RunnerError(
                f"the `rfd3` runner draws a design and nothing else; it cannot run the "
                f"{kind} stage. ProteinMPNN, ESMFold and PLACER are separate models -- "
                "send this job to a runner that has them.")
        if engine_of(spec) != "rfdiffusion3":
            raise RunnerError(
                f"the `rfd3` runner is RFdiffusion3 only: it cannot run {engine_of(spec)}. "
                "Either set the engine to rfdiffusion3, or send this job to a runner with "
                "a GPU.")
        problems = self.problems()
        if problems:
            raise RunnerError("; ".join(problems))
        drive_generator(
            self.generator, spec, job,
            nothing="RFdiffusion3 returned no designs and said nothing.")


class ProditRunner(Runner):
    """ProDiT, on this machine.

    `Rfd3Runner`'s terms exactly: offered when its interpreter, its checkout and
    a checkpoint are there, absent when they are not, one engine, and no second
    stage. Unlike RFdiffusion3's it is **not** in `REAL_RUNNERS`, so a
    deployment that happens to have ProDiT installed does not start sending
    every design job to it: the engine has never been run here, and a default
    that quietly changed which model draws a backbone is the one thing a
    default must not do. Ask for it by name.

    A design from it carries its own sequence and a C-alpha trace. There is no
    stage two to send that to -- see `ca_only_problem` -- so what follows a
    ProDiT design is a fold or a prediction from its sequence.
    """

    name = "prodit"
    engines = ("prodit",)
    does_fold = False
    does_placer = False
    does_predict = False
    does_dock = False

    def __init__(self, python: str = "", weights: str = "", home: str = ""):
        self.generator = ProditGenerator(python=python, weights=weights, home=home)

    def problems(self) -> list:
        return self.generator.installed()

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind != "binder":
            raise RunnerError(
                f"the `prodit` runner draws a design and nothing else; it cannot run the "
                f"{kind} stage. ProteinMPNN, ESMFold and PLACER are separate models -- "
                "send this job to a runner that has them.")
        if engine_of(spec) != "prodit":
            raise RunnerError(
                f"the `prodit` runner is ProDiT only: it cannot run {engine_of(spec)}. "
                "Either set the engine to prodit, or send this job to a runner with "
                "a GPU.")
        problems = self.problems()
        if problems:
            raise RunnerError("; ".join(problems))
        drive_generator(
            self.generator, spec, job,
            nothing="ProDiT returned no designs and said nothing.")


class RpxDockRunner(Runner):
    """RPXDock, on this machine.

    The second runner here that is one stage and needs no card, and offered on
    `placer`'s terms: when its environment is there. Not in REAL_RUNNERS, for the
    same reason -- it does not design, so it is not what a design job should
    default to. A dock job asks for it.
    """

    name = "rpxdock"
    engines = ("none",)
    does_fold = False
    does_placer = False
    does_predict = False
    does_dock = True

    def __init__(self, python: str = "", tables: str = ""):
        self.generator = RpxDockGenerator(python=python, tables=tables)

    def problems(self) -> list:
        return self.generator.installed()

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind != "dock":
            raise RunnerError(
                f"the `rpxdock` runner docks and nothing else; it cannot run the {kind} stage. "
                "Send this job to a runner that has that model.")
        drive_generator(
            self.generator, spec, job,
            nothing="RPXDock found no dock and said nothing.")


class LigandMpnnRunner(Runner):
    """LigandMPNN, on this machine: a sequence for a backbone, around its ligand.

    The third runner here that is one step and needs no card, and offered on
    `placer`'s terms: when its environment is there, which for this one is
    RFdiffusion3's. It is what completes a ligand design on a laptop -- the
    engine draws the protein around the ligand, and this chooses the amino acids
    with the ligand in view, which ProteinMPNN cannot.

    It chooses a sequence and does not fold it. The check that the sequence
    returns to its backbone wants a card, so every design from here says
    `folded: false` and why, and the check is a second job on a runner that has
    one. Not in REAL_RUNNERS, for `placer`'s reason: a design job asks for a
    backbone, and this does not draw one.
    """

    name = "ligandmpnn"
    engines = ("none",)
    # It runs stage two's sequence half and not its fold half, so it is not what
    # `fold_design` goes to by default -- but it is what a sequencing job for a
    # ligand design asks for by name, and the agent's refusal of a runner that
    # "cannot fold" has to know the difference. See `does_sequence`.
    does_fold = False
    does_sequence = True
    does_placer = False
    does_predict = False
    does_dock = False

    def __init__(self, python: str = "", weights: str = ""):
        self.model = LigandMPNN(python=python, weights=weights)
        self.generator = FoldGenerator(None, NoFolder(), ligandmpnn=self.model)

    def problems(self) -> list:
        return self.model.installed()

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind != "fold":
            raise RunnerError(
                f"the `ligandmpnn` runner chooses a sequence and nothing else; it cannot run "
                f"the {kind} stage. It does not draw a backbone, and it does not fold anything. "
                "Send this job to a runner that has that model.")
        if sequencer_of(spec) == "proteinmpnn":
            raise RunnerError(
                "the `ligandmpnn` runner designs with LigandMPNN, and this job names "
                "ProteinMPNN. Leave `sequencer` out, or send the job to a runner that has "
                "ProteinMPNN.")
        # This runner has one designer, so `auto` is settled here: asking for it
        # is asking for the one it has, whether or not the structure holds a ligand
        # -- and the design says so when it does not.
        spec = {**spec, "run": {**(spec.get("run") or {}), "sequencer": "ligandmpnn"}}
        problems = self.model.problems((spec["run"] or {}).get("noise"))
        if problems:
            raise RunnerError("; ".join(problems))
        drive_generator(
            self.generator, spec, job,
            nothing="LigandMPNN returned no sequences and said nothing.")


class DynamicMpnnRunner(Runner):
    """DynamicMPNN, on this machine: one sequence for a protein shown twice.

    `LigandMpnnRunner`'s terms -- one step, no card needed, offered when its
    environment is there -- for a narrower job: it runs only a `fold` whose spec
    carries two conformations. A single structure is refused by name rather than
    sequenced, because with one set of coordinates this model has nothing the
    other two do not do better.

    It chooses a sequence, does not fold it, and **does not score it**. So a
    design from here comes back `folded: false` with the reason AND without an
    `mpnn_score`, and both of those are facts about the model rather than
    failures of the run. See `NO_DYNAMICMPNN_SCORE`.

    Not in REAL_RUNNERS, for `placer`'s and `ligandmpnn`'s reason: a design job
    asks for a backbone, and this does not draw one.
    """

    name = "dynamicmpnn"
    engines = ("none",)
    does_fold = False
    does_sequence = True
    does_placer = False
    does_predict = False
    does_dock = False

    def __init__(self, python: str = "", weights: str = ""):
        self.model = DynamicMPNN(python=python, weights=weights)
        self.generator = FoldGenerator(None, NoFolder(), dynamicmpnn=self.model)

    def problems(self) -> list:
        return self.model.installed()

    def run(self, spec: dict, job) -> None:
        kind = (spec.get("kind") or "binder").lower()
        if kind != "fold":
            raise RunnerError(
                f"the `dynamicmpnn` runner chooses a sequence and nothing else; it cannot run "
                f"the {kind} stage. It does not draw a backbone, and it does not fold anything. "
                "Send this job to a runner that has that model.")
        named = sequencer_of(spec)
        labels = {"proteinmpnn": "ProteinMPNN", "ligandmpnn": "LigandMPNN"}
        if named in labels:
            raise RunnerError(
                f"the `dynamicmpnn` runner designs with DynamicMPNN, and this job names "
                f"{labels[named]}. Leave `sequencer` out, or send the job to a runner that "
                f"has {labels[named]}.")
        if len(state_chains_of(spec)) < DYNAMICMPNN_MIN_STATES:
            raise RunnerError(NO_DYNAMICMPNN_ONE_STATE)
        # This runner has one designer, so `auto` is settled here: asking for it
        # is asking for the one it has. That is NOT what `auto` means anywhere
        # else -- see `resolve_sequencer` -- and it is safe only because a job
        # reached this runner by naming it.
        spec = {**spec, "run": {**(spec.get("run") or {}), "sequencer": "dynamicmpnn"}}
        problems = self.model.problems(state_chains_of(spec),
                                       (spec["run"] or {}).get("checkpoint"))
        if problems:
            raise RunnerError("; ".join(problems))
        drive_generator(
            self.generator, spec, job,
            nothing="DynamicMPNN returned no sequences and said nothing.")


class CloudRunner(Runner):
    """Hands the job to the deployed proteinCAD, as one of its users.

    The other runners own a GPU. This one owns nothing: it is a client of the
    serverless deployment -- the same API the website calls, with the same
    Cognito token, the same quotas and the same on-demand instance. A job sent
    this way is indistinguishable from one sent by a browser, which is the
    point. Nothing new is started, nothing extra is billed, and the queue, the
    launch lock and the idle shutdown that already work keep working.

    The contract differs from HttpRunner's in three ways, all of them because
    the far end is a real deployment rather than a notebook:

        POST /design          -> the job, with a string id
        GET  /jobs/{id}       -> the same shape jobs.Job.to_dict() has
        GET  /jobs/{id}/designs/{n} -> {"url": <presigned>}, not the file

    The coordinates come from S3 over that signed link, so a large design never
    crosses the Lambda's response limit.
    """

    name = "cloud"

    def __init__(self, url: str, session, timeout: int = 120, poll: float = 4.0):
        self.url = url.rstrip("/")
        self.session = session      # cognito.Session
        self.timeout = timeout
        self.poll = poll

    def _request(self, path: str, payload=None, authenticated: bool = True):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            try:
                headers["Authorization"] = f"Bearer {self.session.token()}"
            except Exception as error:
                raise RunnerError(str(error)) from error
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(f"{self.url}{path}", data=data, headers=headers,
                                         method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            raise RunnerError(self._explain(error, path)) from error
        except urllib.error.URLError as error:
            raise RunnerError(
                f"cannot reach the hosted proteinCAD at {self.url} "
                f"({getattr(error, 'reason', error)})") from error

    def _explain(self, error, path: str) -> str:
        detail = ""
        try:
            detail = str(json.loads(error.read().decode()).get("error") or "")
        except Exception:
            pass
        if error.code == 401:
            # The token is this side's business, so say what to do about it
            # rather than repeating the gateway's "Unauthorized".
            return ("the hosted deployment did not accept the sign-in. Sign in on the "
                    "website again and paste a new token for the local agent.")
        if error.code == 403 and "quota" not in detail.lower():
            return detail or "the hosted deployment refused that request"
        if error.code == 429 or "quota" in detail.lower():
            return detail or "that account has used its allowance for today"
        return detail or f"the hosted deployment returned {error.code} for {path}"

    def run(self, spec: dict, job) -> None:
        # `model` names a runner on whichever server is asked, and out there the
        # client does not get to choose one -- cloud_api.py forces its own. Sent
        # as-is would be a spec naming a runner that does not exist there.
        outgoing = {k: v for k, v in spec.items() if k != "model"}
        started = self._request("/design", outgoing)
        remote_id = started.get("id") or started.get("job_id")
        if not remote_id:
            raise RunnerError(f"the hosted deployment returned no job id: {started}")
        job.stage = "queued on the hosted deployment"

        seen = 0
        hiccups = 0
        while True:
            if job.cancelled:
                try:
                    self._request(f"/jobs/{remote_id}/cancel", {})
                except Exception:
                    pass
                return

            time.sleep(self.poll)
            try:
                state = self._request(f"/jobs/{remote_id}")
                hiccups = 0
            except RunnerError:
                # A cold Lambda or a momentary gateway is not a failed job.
                hiccups += 1
                if hiccups >= 5:
                    raise
                continue

            job.stage = state.get("stage", "") or job.stage
            job.command = state.get("command", "") or job.command
            # Which copy of the model code the GPU out there is running. Kept
            # even when the job fails, because that is when it matters: the
            # image is built separately from everything else and a refusal
            # from an old one reads exactly like a refusal from this code.
            # getattr, because a runner is handed whatever has the job's
            # shape -- the panel's own object in one place and a stand-in
            # in the checks -- and this field is newer than both.
            job.worker = state.get("worker", "") or getattr(job, "worker", "")

            for index in range(seen, len(state.get("designs", []))):
                design = state["designs"][index]
                pdb = self._fetch_design(remote_id, index)
                job.add_design(design.get("name", f"design_{index + 1}"), pdb,
                               design.get("metrics", {}))
                seen += 1

            status = state.get("status", "running")
            if status in ("done", "complete", "finished"):
                return
            if status in ("failed", "error"):
                why = state.get("error") or "the hosted deployment reported a failure"
                # Said here rather than left for whoever reads the job later:
                # the error is what gets quoted, and a refusal from an older
                # image is a different fact from a refusal from this code.
                mismatch = job.worker_mismatch() if hasattr(job, "worker_mismatch") else ""
                raise RunnerError(f"{why}\n\n{mismatch}" if mismatch else why)
            if status == "cancelled":
                return

    def _fetch_design(self, remote_id: str, index: int) -> str:
        """The coordinates, through the signed link the API hands out."""
        link = self._request(f"/jobs/{remote_id}/designs/{index}")
        url = link.get("url")
        if not url:
            raise RunnerError(f"design {index} has no download link")
        try:
            # No Authorization header: the signature is the authorisation, and
            # S3 rejects a request carrying both.
            with urllib.request.urlopen(url, timeout=self.timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as error:
            raise RunnerError(f"could not download design {index}: "
                              f"{getattr(error, 'reason', error)}") from error


def gpu_machine(runners: dict):
    """The instance this deployment starts for itself, if it has one."""
    return getattr(runners.get("ec2"), "machine", None)


def build_runners(config, session=None) -> dict:
    """Whatever this deployment can actually run.

    `session` is a cognito.Session when this copy has been signed in to a
    hosted deployment. It is passed rather than built here so that signing in
    from the panel can rebuild the runners without rebuilding the sign-in --
    and so that this function stays a pure function of configuration.
    """
    runners: dict = {"mock": MockRunner()}
    # The hosted deployment's GPU, borrowed. Offered only when there is both an
    # address and a sign-in: a `cloud` runner that 401s on every job would be
    # worse than not having one.
    cloud_url = str(getattr(config, "cloud_url", "") or "")
    if cloud_url and session is not None and session.configured:
        runners["cloud"] = CloudRunner(cloud_url, session, timeout=config.compute_timeout)
    if config.compute_url:
        runners["remote"] = HttpRunner(
            config.compute_url,
            token=config.compute_token,
            timeout=config.compute_timeout,
        )
    # ESM3 on somebody else's hardware. Offered whenever a token resolves,
    # because unlike the three above it needs nothing else to be true: no
    # endpoint running, no instance configured, no sign-in. On a laptop with
    # no GPU this is frequently the only real runner there is.
    esm3_url = str(getattr(config, "esm3_api_url", "") or "")
    esm3_key = configuration.esm3_token(config)
    if esm3_url and esm3_key:
        runners["forge"] = ForgeRunner(
            esm3_url, esm3_key,
            model=str(getattr(config, "esm3_api_model", "") or ""),
            python=str(getattr(config, "esm3_python", "") or ""))
    # PLACER on this machine. Offered whenever its environment is actually
    # there -- no token, no endpoint, no sign-in and no card -- and silently
    # absent when it is not, which is the same rule `forge` follows. The check
    # is a probe of an interpreter, so it is not free; it happens once at
    # startup, where `build_runners` already is.
    #
    # Checked rather than assumed because the alternative is a runner in the
    # menu that refuses every job, and this is the one runner whose
    # prerequisite is a directory somebody may simply not have built.
    placer = PlacerRunner(
        python=str(getattr(config, "placer_python", "") or ""),
        home=str(getattr(config, "placer_home", "") or ""),
        weights=str(getattr(config, "placer_weights", "") or ""))
    if not placer.problems():
        runners["placer"] = placer
    # RFdiffusion3 on this machine, on the same terms. Looked for rather than
    # probed: importing it is half a minute the first time, and this is the
    # server's startup.
    rfd3 = Rfd3Runner(python=str(getattr(config, "rfd3_python", "") or ""),
                      weights=str(getattr(config, "rfd3_weights", "") or ""))
    if not rfd3.problems():
        runners["rfd3"] = rfd3
    # ProDiT, on the same terms and looked for the same way. Offered when it is
    # installed and left out when it is not; never preferred, because no job has
    # ever run on it (see ProditRunner).
    prodit = ProditRunner(python=str(getattr(config, "prodit_python", "") or ""),
                          weights=str(getattr(config, "prodit_weights", "") or ""),
                          home=str(getattr(config, "prodit_home", "") or ""))
    if not prodit.problems():
        runners["prodit"] = prodit
    rpxdock = RpxDockRunner(python=str(getattr(config, "rpxdock_python", "") or ""),
                            tables=str(getattr(config, "rpxdock_tables", "") or ""))
    if not rpxdock.problems():
        runners["rpxdock"] = rpxdock
    # LigandMPNN on this machine, which is RFdiffusion3's interpreter and four
    # small checkpoints. Looked for, not probed, like `rfd3`, whose environment
    # it shares.
    ligandmpnn = LigandMpnnRunner(
        python=str(getattr(config, "ligandmpnn_python", "") or ""),
        weights=str(getattr(config, "ligandmpnn_weights", "") or ""))
    if not ligandmpnn.problems():
        runners["ligandmpnn"] = ligandmpnn
    # DynamicMPNN, which cannot borrow anybody's interpreter, so an unset config
    # means `problems()` is non-empty and it simply does not appear. Looked for
    # the same way, and never registered on a hope.
    dynamicmpnn = DynamicMpnnRunner(
        python=str(getattr(config, "dynamicmpnn_python", "") or ""),
        weights=str(getattr(config, "dynamicmpnn_weights", "") or ""))
    if not dynamicmpnn.problems():
        runners["dynamicmpnn"] = dynamicmpnn
    machine = ec2.from_config(config)
    if machine is not None:
        runners["ec2"] = Ec2Runner(machine, token=config.ec2_token,
                                   timeout=config.compute_timeout)
        # Before any job asks for it: if the instance is already running --
        # left up by a previous run of this app, or started by hand -- nothing
        # else is going to notice and turn it off.
        machine.watch()
    return runners


# Best first. `cloud` borrows the hosted deployment's GPU and starts and stops
# itself, so it is the one that needs least of the user; `remote` is a worker
# they are already running; `ec2` costs a boot wait. `mock` is not in the list
# because it is not a design method -- it is only ever the answer when there is
# no other.
# `forge` is last because it is the narrowest, not because it is the worst: it
# runs one engine and cannot do stage two, so a deployment that has a GPU
# should reach for the GPU first and a deployment that has not should still
# find something real here. It is in the list because it is a real model --
# which is the only thing this list means.
# `rfd3` is one engine too and comes before `forge` because it is the wider of
# the two -- binders, ligands, symmetry -- and runs on this machine rather than
# on somebody's account.
REAL_RUNNERS = ("cloud", "remote", "ec2", "rfd3", "forge")


def preferred_runner(asked: str, available) -> str:
    """Which runner a job goes to when nobody says.

    Asked for one explicitly -- `PROTEINCAD_RUNNER` -- and that is the answer,
    present or not: a deployment that names a runner it does not have should
    say so when a job is refused rather than quietly design with something
    else. Otherwise the best real runner this deployment actually built, and
    `mock` only when it built none.

    This is resolved once, at startup, against the runners that exist, because
    the alternative is what used to happen: a constant default of "mock" that
    was right on a laptop with no GPU and wrong on every deployment with one.
    """
    names = list(available)
    if asked:
        return asked
    for name in REAL_RUNNERS:
        if name in names:
            return name
    return "mock"


# ------------------------------------------------------------------ checks


def count_atoms(pdb: str) -> int:
    """Coordinate lines, counted without splitting a possibly huge string."""
    first = 1 if pdb.startswith(("ATOM", "HETATM")) else 0
    return first + pdb.count("\nATOM") + pdb.count("\nHETATM")


# ------------------------------------------------------------- stage two


def free_chain(taken) -> str:
    """A chain id the target is not already using.

    The binder comes back from RFdiffusion as chain A and the target crop very
    often has a chain A of its own; joining them without checking would merge
    two proteins into one chain and ProteinMPNN would design across the join.
    """
    for candidate in CHAIN_IDS:
        if candidate not in taken:
            return candidate
    raise ValueError("the target already uses every chain id a PDB file has")


def state_span(lines: list) -> tuple:
    """One state's axis-aligned bounding box, and the diagonal of it."""
    points = [coordinates(line) for line in lines]
    low = [min(p[i] for p in points) for i in range(3)]
    high = [max(p[i] for p in points) for i in range(3)]
    return low, high, math.dist(low, high)


def state_offsets(prepared: list) -> list:
    """How far along x to move each state so that no two of them share space.

    The states of a multi-state job are alternatives, not parts of an assembly:
    one protein in two shapes, never both at once. They go into one file
    because that is how ProteinMPNN's tied decoding reads them -- and they used
    to go in at their own coordinates, which for two conformations of one
    protein means superposed. Measured on a 40-degree calmodulin hinge, 30 Nov
    2026: 73 of 144 residues sat at exactly 0.00 A from their own counterpart
    and 76 within 2 A of it, while a mean of 18.9 of each residue's 48 nearest
    neighbours belonged to the other state. ProteinMPNN builds one k-nearest graph across every chain in the
    file, so each state was encoded against a ghost copy of itself at zero
    distance -- a contact the model never saw in training, on two fifths of the
    graph.

    So put them side by side instead. Each state keeps its own geometry exactly,
    because this is a rigid translation: no internal distance changes, and no
    score of a state on its own moves. The gap is chosen so the graph cannot
    reach across it -- every atom of a state is nearer to its own residues than
    any atom of another state is.

    That gap is one angstrom wider than the largest state's own bounding-box
    diagonal. The diagonal bounds how far apart two atoms of one state can be,
    so a gap exceeding it makes every intra-state distance smaller than every
    cross-state distance. The extra angstrom only makes that inequality strict
    rather than borderline: it is slack, not a physical parameter, and nothing
    here is a literature constant.

    It matters for the ion as much as for the graph. LigandMPNN conditions each
    residue on the 25 ligand atoms nearest it, by distance from that residue's
    virtual C-beta (Dauparas et al. 2025, Nature Methods 22, doi
    10.1038/s41592-025-02626-1), so an ion placed in the closed state is
    context for the closed state's residues and, once the states are apart,
    effectively absent for the open state's. Superposed, it sat the same
    distance from both, and the holo/apo difference that a conditional
    crosslink depends on did not exist at all.
    """
    spans = [state_span(state["lines"]) for state in prepared]
    gap = max(diagonal for _, _, diagonal in spans) + 1.0
    offsets, cursor = [], 0.0
    for low, high, _ in spans:
        offsets.append(cursor - low[0])
        cursor += (high[0] - low[0]) + gap
    return offsets


def renumber(lines: list) -> list:
    """Serials counted from 1 across a join. Two files each starting at 1 give
    the complex two atom 1s, which is legal-looking and confuses any reader that
    indexes by serial rather than by residue."""
    out, serial = [], 1
    for line in lines:
        if line == "TER":
            out.append("TER")
            continue
        out.append(f"{line[:6]}{serial:5d}{line[11:]}")
        serial += 1
    return out


# ------------------------------------------- a structure that is not a PDB file

_CIF_TOKEN = re.compile(r"""'(?:[^']|'(?=\S))*'(?=\s|$)|"(?:[^"]|"(?=\S))*"(?=\s|$)|\S+""")


def _cif_values(line: str) -> list:
    """The values on one line of a CIF loop. Split on white space unless the line
    quotes something: a nucleotide's `"O5'"` is one atom name with a quote in it."""
    if '"' not in line and "'" not in line:
        return line.split()
    return [token[1:-1] if len(token) > 1 and token[0] in "'\"" and token[-1] == token[0]
            else token for token in _CIF_TOKEN.findall(line)]


def cif_to_pdb(text: str, name: str = "structure") -> str:
    """The first model of an mmCIF file's `_atom_site` loop, as PDB atom records.

    Stage two and stage three read their structure by PDB column -- chain in 22,
    residue number in 23-26, coordinates in 31-54 -- and a `.cif` file has none of
    those. The file was accepted all the same, because every line of its loop
    begins `ATOM`: a 4HHB.cif sent for LigandMPNN reached the GPU, where the
    "chain" of each atom was the first letter of its residue's name and the one
    asked for (A) had no alpha carbon to design, and the job failed with `no
    usable binder chain (asked for A; it holds A, C, G, H, L, M, P, S, T, V)`.

    Read the way the page reads it, so that `A-87` means one residue in the viewer
    and here: the `auth_*` columns where the file has them, the first model, the
    first alternate location, hetero atoms kept (a haem is what LigandMPNN is for).
    Residue names are cut to the three characters a PDB file holds, as the page's
    own writer cuts them. A chain name of more than one character is refused rather
    than renamed: a rename is a decision about what the caller meant by `A`.
    """
    lines = text.splitlines()
    n = len(lines)
    tags = None
    i = 0
    while i < n:
        if lines[i].strip() != "loop_":
            i += 1
            continue
        j = i + 1
        found = []
        while j < n and lines[j].strip().startswith("_"):
            found.append(lines[j].split()[0])
            j += 1
        i = j
        if found and found[0].startswith("_atom_site."):
            tags = [tag.split(".", 1)[1] for tag in found]
            break
    if tags is None:
        raise ValueError(f"{name} has no `_atom_site` loop in it, so there are no atoms "
                         "to read")

    def at(*candidates):
        return next((tags.index(tag) for tag in candidates if tag in tags), -1)

    c_group, c_symbol, c_alt = at("group_PDB"), at("type_symbol"), at("label_alt_id")
    c_atom = at("auth_atom_id", "label_atom_id")
    c_comp = at("auth_comp_id", "label_comp_id")
    c_asym = at("auth_asym_id", "label_asym_id")
    c_seq = at("auth_seq_id", "label_seq_id")
    c_ins, c_model = at("pdbx_PDB_ins_code"), at("pdbx_PDB_model_num")
    c_x, c_y, c_z = at("Cartn_x"), at("Cartn_y"), at("Cartn_z")
    c_occ, c_b = at("occupancy"), at("B_iso_or_equiv")
    lacking = [what for what, column in (
        ("an atom name", c_atom), ("a residue name", c_comp), ("a chain", c_asym),
        ("a residue number", c_seq), ("x", c_x), ("y", c_y), ("z", c_z)) if column < 0]
    if lacking:
        raise ValueError(f"{name}: its `_atom_site` loop has no column for "
                         + ", ".join(lacking))

    def number(value, fallback):
        try:
            return float(value)
        except ValueError:
            return fallback

    width = len(tags)
    out, first_model, pending = [], None, []
    while i < n:
        raw = lines[i]
        i += 1
        stripped = raw.strip()
        if not pending and (not stripped or stripped.startswith(("#", "_", "loop_", "data_"))):
            if not stripped:
                continue
            break
        pending.extend(_cif_values(raw))
        while len(pending) >= width:
            values, pending = pending[:width], pending[width:]
            model = values[c_model] if c_model >= 0 else "1"
            if first_model is None:
                first_model = model
            if model != first_model:
                continue
            if c_alt >= 0 and values[c_alt] not in (".", "?", "", "A", "1"):
                continue
            chain = values[c_asym]
            if len(chain) != 1:
                raise ValueError(
                    f"{name} has a chain called {chain!r}, and a PDB file holds one "
                    "character per chain, so it cannot be sent as it is. Rename it in "
                    "the viewer and save it as PDB.")
            try:
                x, y, z = float(values[c_x]), float(values[c_y]), float(values[c_z])
                seq = int(values[c_seq]) if values[c_seq] not in (".", "?") else 0
            except ValueError as error:
                raise ValueError(f"{name} has an atom whose coordinates or residue number "
                                 f"are not numbers ({error})") from error
            atom = values[c_atom]
            symbol = (values[c_symbol] if c_symbol >= 0 else "").strip()
            if symbol in ("", ".", "?"):
                symbol = next((ch for ch in atom if ch.isalpha()), "")
            field = (atom[:4] if len(atom) >= 4
                     else (" " + atom.ljust(3)) if len(symbol) == 1 else atom.ljust(4))
            insertion = values[c_ins][:1] if c_ins >= 0 and values[c_ins] not in (".", "?") else " "
            out.append(
                ("HETATM" if c_group >= 0 and values[c_group] == "HETATM" else "ATOM  ")
                + f"{(len(out) + 1) % 100000:5d} {field} {values[c_comp][:3]:>3} {chain}"
                + f"{seq:4d}{insertion}   {x:8.3f}{y:8.3f}{z:8.3f}"
                + f"{number(values[c_occ], 1.0) if c_occ >= 0 else 1.0:6.2f}"
                + f"{number(values[c_b], 0.0) if c_b >= 0 else 0.0:6.2f}"
                + f"          {symbol.upper()[:2]:>2}  ")
    if not out:
        raise ValueError(f"{name}: its `_atom_site` loop holds no atoms")
    return "\n".join(out) + "\nEND\n"


def pdb_columns_problem(text: str) -> str:
    """Why this text's atoms cannot be read as a PDB file's, or "" if they can.

    Looks at where the coordinates are, because that is what every reader here
    needs and what a non-PDB file does not have there: the first fifty atoms and
    the last. A file that is nothing but atoms (the header already cut off an
    mmCIF) is caught as well as one that still has it.
    """
    atoms = list(atom_lines(text))
    for line in atoms[:50] + atoms[-1:]:
        try:
            float(line[30:38]), float(line[38:46]), float(line[46:54])
        except ValueError:
            return ("its ATOM lines do not hold their coordinates where a PDB file does "
                    "(columns 31-54), so no chain or residue can be read from them. If it "
                    "is mmCIF, send the whole file, header included, and it is converted")
    return ""


def as_pdb(text: str, name: str = "structure") -> str:
    """`text` as PDB atom records: converted if it is mmCIF, unchanged if it is
    PDB, refused with a reason if it is neither."""
    if "_atom_site." in text:
        return cif_to_pdb(text, name)
    problem = pdb_columns_problem(text)
    if problem:
        raise ValueError(f"{name}: {problem}")
    return text


def fold_scoring(settings: dict, pdb: str, hotspots: list | None = None) -> dict:
    """The `score` block of a fold job that also scores each design's site.

    Stage three as a step inside stage two, rather than a job after it. The
    number it produces lands on the same design as the fold's own, which is the
    whole point: a fold check says the sequence returns to its backbone and
    says nothing about the side chains in the middle of it, so a designed
    pocket passes stage two with no number on it at all. Asking for both at
    once is how a pocket gets judged as a pocket instead of as a shape.

    The site is taken from the caller when they named one and inferred here
    when they did not -- from the hotspots the design was aimed at, or from the
    one ligand in the structure. Inferred on this side rather than in the
    worker on purpose: the answer goes into the spec, so what will be scored is
    visible before any GPU time is spent on it, and a site that cannot be
    worked out is refused in the reply to whoever asked rather than forty
    seconds into a job.

    Takes the same spellings `score_site` takes, prefixed, so that a site means
    one thing across both stages. Returns {} when no score was asked for.
    """
    asked = settings.pop("scoreSite", None)
    residue = str(settings.pop("siteResidue", "") or "").strip()
    given = settings.pop("siteLigand", None)
    if isinstance(given, str):
        given = [given]
    ligands = [str(name).strip() for name in (given or []) if str(name).strip()]
    wanted = str(settings.pop("siteMode", "") or "").strip().lower()
    samples = settings.pop("siteSamples", None)
    # Naming a site is asking for it to be scored. The flag exists for the
    # other direction -- "score it, you work out where" -- and requiring both
    # would be a setting that only ever gets in the way.
    if not asked and not residue and not ligands:
        return {}

    mode = placer_mode_spec(wanted or ("ligand" if ligands and not residue
                                       else PLACER_DEFAULT_MODE))
    site: dict = {}
    if residue:
        site["targetRes"] = residue
    if ligands:
        site["predictLigand"] = ligands
        if len(ligands) > 1:
            # Upstream need telling that more than one is deliberate, or they
            # predict one and hold the rest where they are.
            site["predictMulti"] = True
    if not site:
        site = infer_site(hotspots or [], mode, pdb)
    if not site:
        found = ligand_residues(pdb)
        raise ValueError(
            "say which residue to score, as `chain-number` (`A-149`): this job has "
            "no picked residues to infer one from. PLACER crops to about 600 atoms "
            "around a point, so there is nowhere to start without one."
            if mode["site"] == "residue" else
            "say which ligand to score, as `HEM` or `B-HEM-500`: this structure holds "
            + (", ".join(entry["id"] for entry in found[:6]) if found
               else "no ligand at all, so there is no pose to score. The `pocket` "
                    "protocol scores the side chains instead and needs none."))
    wrong = placer_site_problems(site, mode) or site_absences(pdb, site)
    if wrong:
        raise ValueError("; ".join(wrong))

    out = {"mode": mode["id"], "site": site}
    if samples not in (None, ""):
        count = int(samples)
        if count < 1 or count > PLACER_SAMPLES_MAX:
            raise ValueError(f"`site_samples` must be between 1 and "
                             f"{PLACER_SAMPLES_MAX}; {count} is not")
        out["samples"] = count
    return out


def fold_check(settings: dict) -> dict:
    """Which model checks the fold, and against what.

    Left out when nobody said, so that whoever runs the job decides from what
    they have -- see `resolve_folder` -- and a spec from before there was a
    choice means what it always did.
    """
    out: dict = {}
    folder = str(settings.get("folder") or "auto").strip().lower()
    if folder not in ("auto", *FOLDERS):
        raise ValueError(f"folder is {', '.join(sorted(FOLDERS))} or auto; `{folder}` is not")
    if folder != "auto":
        out["folder"] = folder
    against = str(settings.get("foldWith") or "binder").strip().lower()
    if against not in ("binder", "complex"):
        raise ValueError("foldWith is `binder` or `complex`")
    if against == "complex":
        if folder == "esmfold":
            raise ValueError("ESMFold predicts one chain, so it cannot fold a design against "
                             "its target. Use folder `boltz1`")
        out["foldWith"] = "complex"
        # Saying it is asking for the model that can do it -- either Boltz, and
        # the one that was named if one was.
        out["folder"] = folder if folder in BOLTZ_MODELS else "boltz1"
    for key in ("recycles", "steps", "stepScale"):
        if settings.get(key) not in (None, ""):
            out[key] = settings[key]
    if settings.get("potentials"):
        out["potentials"] = True
    out.update(sequencer_check(settings))
    return out


def sequencer_check(settings: dict) -> dict:
    """Which model chooses the sequence, and how.

    `sequencer` is left out when nobody said, so that whoever runs the job
    decides from what the structure holds and what they have: LigandMPNN where
    there is a ligand, an ion or nucleic acid for it to see, and ProteinMPNN --
    what this stage always used -- everywhere else. See `resolve_sequencer`.

    `noise` and `sideChains` are LigandMPNN's own, and `checkpoint` is
    DynamicMPNN's; saying one while naming a model it does not belong to is a
    request that cannot mean anything, so it is refused rather than ignored.

    DynamicMPNN is never what `auto` settles on, including on a multi-state job
    -- `resolve_sequencer` says why. It is named or it does not run.
    """
    out: dict = {}
    asked = str(settings.get("sequencer") or "auto").strip().lower()
    if asked not in ("auto", *SEQUENCERS):
        raise ValueError(f"sequencer is {', '.join(SEQUENCERS)} or auto; `{asked}` is not")
    if asked != "auto":
        out["sequencer"] = asked
    noise = settings.get("noise")
    if noise not in (None, ""):
        try:
            value = round(float(noise), 2)
        except (TypeError, ValueError):
            value = None
        if value not in LIGANDMPNN_NOISE:
            raise ValueError("noise is the training noise of the LigandMPNN checkpoint, in "
                             f"angstroms: {', '.join(str(n) for n in LIGANDMPNN_NOISE)}; "
                             f"`{noise}` is not one of them")
        out["noise"] = value
    if settings.get("sideChains"):
        out["sideChains"] = True
    if asked == "proteinmpnn" and ("noise" in out or "sideChains" in out):
        raise ValueError("noise and side-chain context are settings of LigandMPNN, and this "
                         "job names ProteinMPNN. Name `ligandmpnn`, or leave them out")
    # DynamicMPNN's own. The name of a checkpoint file or one of the short keys;
    # which conformations it reads is not a setting, it is the job.
    wanted = str(settings.get("checkpoint") or "").strip()
    if wanted:
        if wanted.lower() not in DYNAMICMPNN_CHECKPOINTS and wanted not in DYNAMICMPNN_WEIGHTS:
            raise ValueError(
                "checkpoint is a DynamicMPNN checkpoint: "
                + ", ".join(DYNAMICMPNN_WEIGHTS) + ", or the short names "
                + ", ".join(DYNAMICMPNN_CHECKPOINTS) + f"; `{wanted}` is not one of them")
        out["checkpoint"] = DYNAMICMPNN_CHECKPOINTS.get(wanted.lower(), wanted)
    if asked == "dynamicmpnn" and ("noise" in out or "sideChains" in out):
        raise ValueError("noise and side-chain context are settings of LigandMPNN, and this "
                         "job names DynamicMPNN, which has neither: its checkpoints are "
                         "named for how many conformations they were trained on, not for "
                         "coordinate noise, and it is given no side chains. Use `checkpoint`")
    if "checkpoint" in out and asked not in ("auto", "dynamicmpnn"):
        raise ValueError(f"checkpoint is a setting of DynamicMPNN, and this job names "
                         f"{asked}. Name `dynamicmpnn`, or leave it out")
    return out


def build_fold_spec_for_text(pdb: str, name: str, chains: list | None = None,
                             run: dict | None = None) -> dict:
    """The stage-two job for a structure nobody's job produced.

    `build_fold_spec` below starts from a design job, which is right for a
    backbone that came straight off the GPU and wrong for everything the agent
    assembles itself. A ring built by `make_ring` is the deliverable, and until
    this existed it could never be given a sequence: the one structure worth
    folding was the one structure stage two would not accept.

    `chains` are the ones to design. Everything else is held fixed and seen --
    which is what makes it right for a rotor on an axle: design the ring, keep
    the axle's own sequence.
    """
    pdb = as_pdb(pdb, name)
    lines = list(atom_lines(pdb))
    if not lines:
        raise ValueError(f"{name} has no atoms in it")
    present = sorted({line[21] for line in lines})
    # A chain that is a ligand is not one to design a sequence for, and saying
    # nothing means every chain that is.
    wanted = [str(c).strip()[:1] for c in (chains or protein_chains(lines) or present)
              if str(c).strip()]
    unknown = [c for c in wanted if c not in present]
    if unknown:
        raise ValueError(f"{name} has no chain {', '.join(unknown)}: it has "
                         f"{', '.join(present)}")
    settings = dict(run or {})
    held = held_positions(lines, settings.pop("hold", None), wanted, name)
    tied = settings.pop("tied", None)
    groups, group_weights = tie_groups_for(settings.pop("tiedGroups", None), wanted, name,
                                           with_weights=True)
    joined = "\n".join(renumber(lines)) + "\nEND\n"
    # No hotspots to infer from: nobody picked residues on a file the agent
    # assembled itself, so a site score here has to say where.
    scoring = fold_scoring(settings, joined, [])
    return {
        "version": 1,
        "kind": "fold",
        "model": settings.pop("model", None) or "mock",
        "complex": {"pdb": joined, "binderChains": sorted(set(wanted))},
        **({"score": scoring} if scoring else {}),
        "target": {"name": name, "hotspots": []},
        "source": {"file": name},
        "run": {
            "numDesigns": int(settings.get("numDesigns", 8) or 8),
            "foldTop": int(settings.get("foldTop", 2) or 2),
            "samplingTemp": float(settings.get("samplingTemp", 0.1) or 0.1),
            "seed": int(settings.get("seed", 0) or 0),
            # Copies of one subunit must end up with one sequence. Untied, a
            # C12 ring comes back as twelve different proteins that happen to
            # have the same shape, which is not a homo-oligomer and cannot be
            # expressed as one.
            **({"tiedGroups": groups} if groups
               else {"tiedChains": sorted(set(wanted))} if tied else {}),
            **({"tiedWeights": group_weights} if groups and any(
                w != 1 for row in group_weights for w in row) else {}),
            **({"fixedPositions": held} if held else {}),
            **({"membrane": settings["membrane"]} if settings.get("membrane") else {}),
            **fold_check(settings),
        },
    }


def held_positions(lines, asked, designed, name: str) -> dict:
    """Residues of the designed chains that keep their identity, as ProteinMPNN
    positions.

    Written the way a person would name them -- `A108,A139-141` -- and checked
    against the file, because a position that is off by one is a catalytic
    residue redesigned with nothing to show it happened.
    """
    parts = asked if isinstance(asked, (list, tuple)) else re.split(r"[,\s]+", str(asked or ""))
    parts = [str(part).strip() for part in parts if str(part).strip()]
    if not parts:
        return {}
    here = {(line[21], int(line[22:26])) for line in lines
            if line.startswith("ATOM") and line[12:16].strip() == "CA"}
    numbers: dict = {}
    for part in parts:
        found = re.match(r"^([A-Za-z])(\d+)(?:-(\d+))?$", part)
        if not found:
            raise ValueError(f"hold: '{part}' is not a residue; write A108 or A139-141")
        chain, first = found.group(1), int(found.group(2))
        if chain not in designed:
            raise ValueError(f"hold: chain {chain} of {name} is not being designed, so all of "
                             f"it is kept already. Designing {', '.join(sorted(set(designed)))}")
        for number in range(first, int(found.group(3) or first) + 1):
            if (chain, number) not in here:
                raise ValueError(f"hold: {name} has no residue {chain}{number}")
            numbers.setdefault(chain, []).append(number)
    return position_table(lines, numbers)


def tie_groups_for(given, designed: list, name: str, with_weights: bool = False):
    """Several independent sets of chains that each share one sequence.

    `tied` is one group covering everything being designed, which is right for
    a ring and wrong for an assembly: a C8 axle inside a C4 rotor is two
    different proteins, each a homo-oligomer in its own right. Tying all twelve
    chains together would demand one sequence for both and tying none of them
    would return twelve, when the answer is two. Only the general form can say
    that, so the general form is what the tool takes.

    A group is a list of chain ids, or `{"chains": [...], "weights": [...]}`.
    A weight is how much that chain counts in the tied logit sum -- 1 by
    default, and negative to ask the sequence to AVOID suiting that copy. One
    parser for both forms, and one set of refusals, because a weight checked in
    two places is a weight that will eventually be checked two ways.

    `with_weights` returns `(groups, weights)` instead of `groups`, with one
    weight row per group in that group's own order. Off by default so that
    every existing caller reads the same thing it always did.
    """
    if given is None:
        return ([], []) if with_weights else []
    if not isinstance(given, (list, tuple)) or not given:
        raise ValueError("`tie_groups` is a list of chain groups, like [[\"A\",\"B\"], "
                         "[\"C\",\"D\"]] -- one group per protein that must come back "
                         "with a single sequence")
    out, rows, seen = [], [], {}
    for position, group in enumerate(given):
        asked = None
        if isinstance(group, dict):
            asked = group.get("weights")
            group = group.get("chains")
        if isinstance(group, str):
            group = list(group)
        if not isinstance(group, (list, tuple)):
            raise ValueError(f"tie group {position + 1} is not a list of chain ids")
        members = [str(c).strip()[:1] for c in group if str(c).strip()]
        unknown = [c for c in members if c not in designed]
        if unknown:
            raise ValueError(
                f"tie group {position + 1} names chain {', '.join(unknown)}, which "
                f"{name} is not designing. A group can only tie chains that are being "
                f"designed; these are {', '.join(sorted(set(designed)))}")
        for chain in members:
            if chain in seen:
                raise ValueError(
                    f"chain {chain} is in tie group {seen[chain]} and group "
                    f"{position + 1}. A chain has one sequence, so it belongs to one "
                    "group")
            seen[chain] = position + 1
        table = _tie_weight_table(asked, members, position + 1)
        if len(set(members)) > 1:
            kept = sorted(set(members))
            out.append(kept)
            rows.append([table[chain] for chain in kept])
    return (out, rows) if with_weights else out


def _tie_weight_table(asked, members: list, which: int) -> dict:
    """`{chain: weight}` for one tie group, refusing what cannot be a weight.

    Refused here rather than on the GPU: a weight that is not a number becomes
    `nan` in the tied logit sum, and every position decoded after it then
    samples from a distribution of nans rather than failing.
    """
    if asked is None:
        return {chain: 1.0 for chain in members}
    if not isinstance(asked, (list, tuple)) or len(asked) != len(members):
        count = len(asked) if isinstance(asked, (list, tuple)) else "no"
        raise ValueError(
            f"tie group {which} ties {len(members)} chains and carries {count} weights. "
            "There is one weight per chain, in the same order as the chains, because a "
            "weight says how much that chain's conformation counts in the tied sum")
    out = {}
    for chain, value in zip(members, asked):
        try:
            weight = float(value)
        except (TypeError, ValueError) as error:
            raise ValueError(f"tie group {which} has a weight of {value!r} for chain "
                             f"{chain}, which is not a number") from error
        if weight != weight or weight in (float("inf"), float("-inf")):
            raise ValueError(f"tie group {which} has a weight of {value!r} for chain "
                             f"{chain}, which is not finite")
        out[chain] = weight
    return out


def _groups_and_weights(given, designed: list, name: str) -> tuple:
    """`tie_groups_for` with the weights, less a row that says nothing.

    All-default weights are left out of the spec entirely: a `tiedWeights` of
    all ones reads as a decision somebody made, and nobody made it.
    """
    groups, rows = tie_groups_for(given, designed, name, with_weights=True)
    if not any(w != 1 for row in rows for w in row):
        return (groups,)
    return (groups, rows)


def build_multistate_fold_spec(states: list, run: dict | None = None) -> dict:
    """One sequence for a backbone in several conformations.

    A motor needs two shapes, not one. An ion-driven rotor has a protonated
    state and a deprotonated one with different preferred angles, and the
    sequence has to be the same in both -- it is one protein. Designing against
    either shape alone gives a sequence optimal for that shape and arbitrary in
    the other, which is the quiet way a mechanism stops being a mechanism.

    ProteinMPNN can do this and it is not obvious that it can: tie position i
    of state one to position i of state two and the logits are combined before
    a residue is chosen, so what comes back scores in both. The mechanism is
    the same tied-positions file a homo-oligomer uses -- the states go in as
    extra chains of one file, with their corresponding positions in one group.

    `states` is a list of `{"pdb": text, "name": ..., "chains": [...]}`. The
    chains named in each state are the ones designed, in order, and state k's
    chain j is tied to state 0's chain j -- so the order within each state is
    what says which position corresponds to which, and they have to match.

    Each state may also carry a `weight`, default 1, and it may be negative.
    The tied decoding sums the per-state logits before it samples a residue, so
    the weight is the coefficient that state gets in that sum -- positive asks
    the sequence to suit the conformation, negative asks it to AVOID it. All
    weights positive gives a sequence compatible with every state, which is not
    a switch: compatibility is what you get when nothing distinguishes the
    states. A negative weight on the state the design should not adopt is what
    turns compatibility into a preference.

    Measured, 30 Nov 2026. Apo calmodulin, 1CFC model 1 (148 residues), against
    the same chain bent 40 degrees about z through residue 76 -- a TYPED second
    state, which is exactly what `switch_evidence` exists to reject; it is used
    here to test whether the weight reaches the model, not as a design. States
    separated, seed 37, T = 0.1, scored with ProteinMPNN `--score_only` over 8
    decoding orders, control the mean of 5 shuffles of each design:

        w2      mpnn   state 0   state 1   margin   control         realized
        +1     0.938    0.9801    0.9862   0.0060   0.0859+-0.0511   -0.0799
         0     0.971    1.0130    1.0276   0.0146   0.0685+-0.0372   -0.0539
        -0.5   1.184    1.1875    1.2477   0.0601   0.0631+-0.0360   -0.0030
        -1     3.545    3.5022    3.5928   0.0906   0.0293+-0.0281   +0.0613

    The margin rises monotonically as the weight falls, so the sign is not
    inverted and the weight does reach the model. But only w2 = -1 produced a
    margin its own shuffled control did not also produce, and only just
    (+0.0613 against 0.0559 of noise) -- while the sequence stopped being
    protein-like, its own design score going from 0.938 to 3.545. At w2 = -0.5,
    the value this docstring used to recommend, the design showed NO preference
    that shuffling its own residues did not show.

    So a negative weight is a real mechanism with a narrow useful range on a
    pair this similar, and `realized_preference` in colab_worker.py is what
    says which side of that range a given job landed on. Do not read a weight
    as a preference without it.
    """
    prepared = []
    for position, state in enumerate(states):
        name = state.get("name") or f"state {position + 1}"
        lines = list(atom_lines(as_pdb(state.get("pdb", ""), name)))
        if not lines:
            raise ValueError(f"{name} has no atoms in it")
        present = sorted({line[21] for line in lines})
        wanted = [str(c).strip()[:1] for c in (state.get("chains") or present)
                  if str(c).strip()]
        unknown = [c for c in wanted if c not in present]
        if unknown:
            raise ValueError(f"{name} has no chain {', '.join(unknown)}: it has "
                             f"{', '.join(present)}")
        # Default 1, negatives meaningful. Refused here rather than on the GPU
        # because a weight that is not a number becomes `nan` in the logit sum
        # and every position after it samples from nothing.
        try:
            weight = float(1 if state.get("weight") is None else state["weight"])
        except (TypeError, ValueError) as error:
            raise ValueError(f"{name} has a weight of {state['weight']!r}, which is not "
                             "a number. A weight is how much this conformation counts in "
                             "the tied logit sum: 1 by default, negative to design "
                             "against it") from error
        if weight != weight or weight in (float("inf"), float("-inf")):
            raise ValueError(f"{name} has a weight of {state['weight']!r}, which is not "
                             "finite")
        prepared.append({"name": name, "lines": lines, "chains": wanted,
                         "weight": weight})

    if (run or {}).get("hold"):
        raise ValueError("residues cannot be held in a multi-state design yet: the states go "
                         "in as chains of one file under new names, so `hold` would name "
                         "residues of a file nobody has seen")
    if len(prepared) < 2:
        raise ValueError("multi-state design needs at least two states; for one "
                         "structure use `file` instead")
    # Named-designer refusals, up here where they cost nothing. The same
    # sentences `dynamicmpnn_plan` raises on the machine: refused twice because
    # the second one is a GPU and a queue slot away, and the first is free.
    if str((run or {}).get("sequencer") or "").strip().lower() == "dynamicmpnn":
        if len(prepared) > DYNAMICMPNN_MAX_STATES:
            raise ValueError(TOO_MANY_DYNAMICMPNN_STATES.format(n=len(prepared)))
        if any(len(state["chains"]) > 1 for state in prepared):
            raise ValueError(NO_DYNAMICMPNN_MANY_CHAINS)
        if any(state["weight"] != 1 for state in prepared):
            raise ValueError(NO_DYNAMICMPNN_WEIGHTS)
    shapes = {len(state["chains"]) for state in prepared}
    if len(shapes) != 1:
        counts = ", ".join(f"{s['name']} has {len(s['chains'])}" for s in prepared)
        raise ValueError(f"every state must design the same number of chains, in the "
                         f"same order, so position i of one can be tied to position i "
                         f"of the next: {counts}")

    # Residue counts have to match per corresponding chain, or the tie is
    # between positions that are not the same position. Caught here because the
    # alternative is a GPU run that quietly ties the overlap and returns a
    # sequence for a protein nobody asked for.
    for index in range(len(prepared[0]["chains"])):
        sizes = []
        for state in prepared:
            chain = state["chains"][index]
            sizes.append((state["name"], chain,
                          len({line[22:27] for line in state["lines"]
                               if line[21] == chain})))
        if len({size for _, _, size in sizes}) != 1:
            detail = ", ".join(f"{n} chain {c} has {s} residues" for n, c, s in sizes)
            raise ValueError(f"corresponding chains must be the same length to tie: {detail}")

    # Every state into one file, with chain ids that cannot collide, keeping a
    # record of which new id each state's chain became so the tie groups and
    # the answer can both be written in terms of them.
    # Apart by default. `keepStatesSuperposed` puts them back on top of one
    # another, which is only useful for reproducing a design from before they
    # were separated -- `state_offsets` says what that cost.
    together = bool((run or {}).get("keepStatesSuperposed"))
    offsets = [0.0] * len(prepared) if together else state_offsets(prepared)

    taken: set = set()
    joined: list = []
    renamed: list = []
    for state, offset in zip(prepared, offsets):
        mapping = {}
        for chain in state["chains"]:
            mapping[chain] = free_chain(taken)
            taken.add(mapping[chain])
        # The chains not being designed come too: they are the context the
        # sequence is chosen against, and a state without them is a different
        # question. They get ids of their own for the same reason.
        for chain in sorted({line[21] for line in state["lines"]}):
            if chain not in mapping:
                mapping[chain] = free_chain(taken)
                taken.add(mapping[chain])
        if joined:
            joined.append("TER")
        for line in state["lines"]:
            line = line[:21] + mapping[line[21]] + line[22:]
            if offset:
                x, y, z = coordinates(line)
                line = with_coordinates(line, (x + offset, y, z))
            joined.append(line)
        renamed.append(mapping)

    designed = [mapping[chain] for state, mapping in zip(prepared, renamed)
                for chain in state["chains"]]
    groups = [[mapping[state["chains"][index]]
               for state, mapping in zip(prepared, renamed)]
              for index in range(len(prepared[0]["chains"]))]
    # One row per group, in the group's own order, so weights[i][k] is the
    # weight of the chain groups[i][k] -- which is state k's. Carried as a
    # parallel list rather than inside the groups so that every existing reader
    # of tiedGroups keeps working.
    weights = [[state["weight"] for state in prepared]
               for _ in range(len(prepared[0]["chains"]))]

    settings = dict(run or {})
    settings.pop("tied", None)
    # The states are one protein several times over in one file. Predicting
    # that file as an assembly would be predicting something that does not
    # exist, so the check is the one that folds a chain at a time.
    if str(settings.get("folder") or "").strip().lower() == "boltz1" \
            or settings.get("foldWith") == "complex":
        raise ValueError("a multi-state design is checked one chain at a time: its states are "
                         "the same protein, not an assembly to predict together")
    settings["folder"] = "esmfold"
    return {
        "version": 1,
        "kind": "fold",
        "model": settings.pop("model", None) or "mock",
        "complex": {"pdb": "\n".join(renumber(joined)) + "\nEND\n",
                    "binderChains": designed},
        "target": {"name": " + ".join(s["name"] for s in prepared), "hotspots": []},
        # `offset` is how far along x this state was moved to get it clear of
        # the others, so a reader of the joined file can put it back.
        "source": {"states": [{"name": s["name"], "chains": s["chains"],
                               "became": [mapping[c] for c in s["chains"]],
                               "offset": round(offset, 3)}
                              for s, mapping, offset in zip(prepared, renamed, offsets)]},
        "run": {
            "numDesigns": int(settings.get("numDesigns", 8) or 8),
            "foldTop": int(settings.get("foldTop", 2) or 2),
            "samplingTemp": float(settings.get("samplingTemp", 0.1) or 0.1),
            "seed": int(settings.get("seed", 0) or 0),
            "tiedGroups": groups,
            "tiedWeights": weights,
            # Recorded either way, so a result says which geometry it was
            # designed against rather than leaving it to be inferred.
            "statesSuperposed": together,
            # Which chains of the joined file are which state's, state by state.
            # Said explicitly because it cannot be inferred: a ring of three
            # subunits and a three-state design both arrive as one tie group
            # three chains wide, and only one of them has conformations to
            # score a sequence against separately.
            "stateChains": [[mapping[c] for c in state["chains"]]
                            for state, mapping in zip(prepared, renamed)],
            # And which of the joined file's OTHER chains are which state's.
            # `stateChains` names only the designed ones, which is all ProteinMPNN
            # needs -- it reads the whole file at once -- and not enough for a
            # designer that is handed one file per conformation. Without this,
            # DynamicMPNN cannot tell whose context an undesignated chain is and
            # refuses the job rather than guessing (`NO_DYNAMICMPNN_CONTEXT`).
            # Written on every multi-state spec, empty lists included, so that
            # "no context" and "not recorded" are different answers.
            "stateContextChains": [
                [mapping[c] for c in sorted(mapping) if c not in state["chains"]]
                for state, mapping in zip(prepared, renamed)],
            **({"membrane": settings["membrane"]} if settings.get("membrane") else {}),
            **fold_check(settings),
        },
    }


def build_fold_spec(job, index: int, run: dict | None = None) -> dict:
    """The stage-two job for one finished backbone.

    Assembled on this side because everything it needs is already here: the
    target exactly as it was sent to the model, and the backbone exactly as the
    model returned it. The browser only has to say which design it means.

    How many chains the binder is, is not anybody's decision. RFdiffusion writes
    one output chain per contig block and keeps the original chain ids, so a
    crop that falls across five target fragments comes back as five target
    chains beside the binder. What separates the two is the B-factor marker the
    model writes, never the chain count.
    """
    if (job.spec.get("kind") or "binder") == "dock":
        return build_dock_fold_spec(job, index, run)
    if (job.spec.get("kind") or "binder") != "binder":
        raise ValueError("only a backbone or a dock can be taken on to sequence design")
    path = job.design_path(index)
    if path is None or not path.is_file():
        raise ValueError(f"job {job.id} has no design {index}")

    stored = path.read_text()
    generated, given = split_marked(stored)
    if not generated:
        raise ValueError("that design has no atoms")
    engine = engine_of(job.spec)
    marked: dict = {}
    counterpart: list | None = None
    if engine == "rfdiffusion3":
        # The same marker means something narrower here. A design from this
        # engine has had its context taken out already, so what is marked is
        # not a target to set aside: it is a residue of the design's own chain
        # that came from somewhere -- a catalytic residue, a scaffolded epitope
        # -- and setting it aside would cut the chain in pieces and redesign a
        # protein around a hole where its active site was.
        generated, given = list(atom_lines(stored)), []
        marked = marked_positions(generated)
        counterpart = rfd3_plan(job.spec)["context"]
    elif engine == "rfdiffusion":
        # A chain the model built any of is the design's own, and what was handed
        # over inside it -- two lobes either side of a linker, a motif a scaffold
        # grew around -- is part of that chain. Those are residues to hold, not a
        # target to set beside it. A binder is built from nothing and has none.
        marked = marked_positions(generated)

    # A protocol whose input is the molecule being redesigned has no counterpart
    # to join, and joining the input anyway would hand the sequence designer a
    # second copy of the same protein. See the note beside `subject` in the mode
    # tables.
    subject = bool(mode_spec_for(job.spec).get("subject"))
    target_lines = ([] if subject
                    else list(atom_lines(job.spec.get("target", {}).get("pdb", ""))))
    if counterpart is not None:
        # Exactly the chains that were held whole, which is a question about the
        # job and not about the protocol: partial diffusion of a binder sits
        # against its target, and partial diffusion of a monomer against nothing.
        target_lines = [line for line in
                        atom_lines(job.spec.get("target", {}).get("pdb", ""))
                        if line[21] in counterpart and line.startswith("ATOM")]
    if marked and counterpart is None:
        # Its held residues are in the design already, so the chains they came
        # from are not joined a second time: a lobe present twice in one complex
        # is not the molecule that was designed.
        inside = designed_sources((job.spec.get("binder") or {}).get("contigs"))
        target_lines = [line for line in target_lines if line[21] not in inside]
    if given:
        # The design could not be placed, so it came back whole. Its own copy of
        # the target is the one that matches its coordinates; the crop sits
        # hundreds of angstroms away, and joining that instead would hand
        # ProteinMPNN a binder nowhere near the surface it was designed against.
        joined = renumber(generated + ["TER"] + given)
        chains = designable(generated)
    elif target_lines:
        taken = {line[21] for line in target_lines}
        renamed = {}
        for chain in sorted({line[21] for line in generated}):
            renamed[chain] = free_chain(taken)
            taken.add(renamed[chain])
        generated = [line[:21] + renamed[line[21]] + line[22:] for line in generated]
        marked = {renamed[chain]: numbers for chain, numbers in marked.items()}
        joined = renumber(target_lines + ["TER"] + generated)
        chains = designable(generated)
    elif not subject and not marked and mode_spec_for(job.spec)["target"] == "required":
        # A design that holds its own residues is not short of its target: it
        # has all of it, in its own chain.
        #
        # Read through the engine, not the mode id: `generate` is not in
        # RFdiffusion's table, so looking it up there falls back to binder --
        # which requires a target -- and an ESM3 design from nothing could not be
        # taken on to stage two at all.
        raise ValueError("that job did not keep the target it was run against")
    else:
        # No counterpart is a protocol, not an omission: an unconditional
        # monomer is designed against nothing at all, and an inverse-folding run
        # is designed against itself. The design is the whole complex, so every
        # chain in it is one to design a sequence for.
        joined = renumber(generated)
        chains = designable(generated)

    target = job.spec.get("target", {})
    settings = dict(run or {})
    # `hold` names residues of the design as it was returned, which is the file
    # somebody is looking at; the chain may have been renamed on the way in.
    asked = settings.pop("hold", None)
    if asked and str(asked).strip().lower() == "none":
        held = {}
    else:
        held = position_table(generated, {chain: numbers for chain, numbers in marked.items()
                                          if chain in chains})
        if asked:
            back = dict(zip(sorted({line[21] for line in atom_lines(stored)}),
                            sorted({line[21] for line in generated})))
            text = asked if isinstance(asked, str) else ",".join(str(v) for v in asked)
            moved = re.sub(r"(^|[,\s])([A-Za-z])(?=\d)",
                           lambda m: m.group(1) + back.get(m.group(2), m.group(2)), text)
            for chain, positions in held_positions(generated, moved, chains,
                                                   "that design").items():
                held[chain] = sorted(set(held.get(chain, [])) | set(positions))
    complex_pdb = "\n".join(joined) + "\nEND\n"
    # The hotspots are where this design was aimed, which is the site a score
    # is about when nobody says otherwise. They are read from the backbone
    # job's own spec, so the inference is the same whether the request came
    # from the panel, the agent or the API.
    scoring = fold_scoring(settings, complex_pdb, target.get("hotspots") or [])
    return {
        "version": 1,
        "kind": "fold",
        "model": settings.pop("model", None) or job.spec.get("model", "mock"),
        "complex": {"pdb": complex_pdb, "binderChains": chains},
        **({"score": scoring} if scoring else {}),
        # Carried so the worker can say how much of the new chain touches the
        # residues that were picked, as opposed to the target in general.
        "target": {"name": target.get("name", ""), "hotspots": target.get("hotspots", [])},
        "source": {"job": job.id, "design": index, "name": job.designs[index]["name"]},
        "run": {
            # numDesigns is the sequence count, so every existing counter --
            # the queue's cap, the progress bar, the worker's total -- means
            # the same thing it meant for a backbone job.
            "numDesigns": int(settings.get("numDesigns", 8) or 8),
            "foldTop": int(settings.get("foldTop", 2) or 2),
            "samplingTemp": float(settings.get("samplingTemp", 0.1) or 0.1),
            "seed": int(settings.get("seed", 0) or 0),
            **(dict(zip(("tiedGroups", "tiedWeights"),
                        _groups_and_weights(settings["tiedGroups"], chains, f"job {job.id}")))
               if settings.get("tiedGroups")
               else {"tiedChains": sorted(chains)} if settings.get("tied") else {}),
            **({"fixedPositions": held} if any(held.values()) else {}),
            **({"membrane": settings["membrane"]} if settings.get("membrane") else {}),
            **fold_check(settings),
        },
    }


def build_dock_fold_spec(job, index: int, run: dict | None = None) -> dict:
    """The stage-two job for a dock: a sequence for the new interface.

    A dock is two surfaces held together, with the sequences they had when they
    were not. What stage two is for here is the residues that now face each
    other, so those are designed and everything else keeps its identity -- unless
    the input was a backbone with no sequence, when there is nothing to keep.

    Copies of one protein share one sequence. The worker says which chains are
    copies of which, and for an assembly too big to write out that is the copies
    that were written.
    """
    path = job.design_path(index)
    if path is None or not path.is_file():
        raise ValueError(f"job {job.id} has no design {index}")
    stored = path.read_text()
    metrics = job.designs[index].get("metrics") or {}
    if metrics.get("placeholder"):
        raise ValueError("that is a placeholder: nothing was docked, so there is no interface to "
                         "design a sequence for")
    lines = list(atom_lines(stored))
    protein = set(protein_chains(lines))
    free = {line[21] for line in lines if line.startswith("ATOM")
            and not (line[60:66].strip() and float(line[60:66]) >= 0.5)}
    settings = dict(run or {})
    asked = settings.pop("hold", None)
    everything = str(asked or "").strip().lower() == "none"
    chains = sorted(protein if everything else protein & free)
    if not chains:
        raise ValueError("no residue of that dock is in the new interface, so there is nothing "
                         "to design. `hold: none` designs every residue instead.")
    held = {} if everything else position_table(
        lines, {chain: numbers for chain, numbers in marked_positions(lines).items()
                if chain in chains})
    if asked and not everything:
        for chain, positions in held_positions(lines, asked, chains, "that dock").items():
            held[chain] = sorted(set(held.get(chain, [])) | set(positions))
    given = settings.pop("tiedGroups", None)
    # Two different proteins have no copies, so there is nothing to tie -- which is
    # not the same as having been handed a list with nothing in it.
    copies = [[c for c in group if c in chains] for group in (metrics.get("tied") or [])]
    copies = [group for group in copies if len(group) > 1]
    groups = tie_groups_for(given or copies, chains, f"job {job.id}") if given or copies else []
    joined = "\n".join(renumber(lines)) + "\nEND\n"
    scoring = fold_scoring(settings, joined, [])
    name = job.designs[index]["name"]
    return {
        "version": 1,
        "kind": "fold",
        "model": settings.pop("model", None) or job.spec.get("model", "mock"),
        "complex": {"pdb": joined, "binderChains": chains},
        **({"score": scoring} if scoring else {}),
        "target": {"name": job.spec.get("name", ""), "hotspots": []},
        "source": {"job": job.id, "design": index, "name": name},
        "run": {
            "numDesigns": int(settings.get("numDesigns", 8) or 8),
            "foldTop": int(settings.get("foldTop", 2) or 2),
            "samplingTemp": float(settings.get("samplingTemp", 0.1) or 0.1),
            "seed": int(settings.get("seed", 0) or 0),
            **({"tiedGroups": groups} if groups else {}),
            **({"fixedPositions": held} if any(held.values()) else {}),
            **({"membrane": settings["membrane"]} if settings.get("membrane") else {}),
            **fold_check(settings),
        },
    }


def designable(lines) -> list:
    """The chains of a design a sequence can be chosen for.

    Not every chain letter in the file: a design that holds a ligand has a chain
    for it, and asking for a sequence for a calcium ion is how a ligand design
    failed this stage with `no usable binder chain`. A chain every residue of
    which is marked as given is not one either -- but that is decided by whoever
    marked it. With no protein in the file at all the answer is what it was, so
    the refusal comes from the place that can explain it.
    """
    return protein_chains(lines) or sorted({line[21] for line in lines})


def validate_fold_spec(spec: dict) -> dict:
    subject = spec.get("complex")
    if not isinstance(subject, dict) or not subject.get("pdb"):
        raise ValueError("spec.complex.pdb is required")
    chains = subject.get("binderChains")
    if not isinstance(chains, list) or not chains:
        raise ValueError("spec.complex.binderChains must name at least one chain")
    if any(not isinstance(c, str) or len(c) != 1 for c in chains):
        raise ValueError("every entry in spec.complex.binderChains must be a single chain id")
    if count_atoms(subject["pdb"]) == 0:
        raise ValueError("the complex contains no atoms")
    problem = pdb_columns_problem(subject["pdb"])
    if problem:
        raise ValueError(f"spec.complex.pdb: {problem}")
    # A C-alpha trace is not a backbone either designer can read, and neither
    # says so: LigandMPNN drops a residue missing N, CA, C or O and reports a
    # confidence for whatever is left. Added with ProDiT, which writes exactly
    # such a trace, but checked on the file rather than on the engine -- any
    # CA-only generator lands here. It fires only when a designed chain has no
    # backbone atom anywhere in it, so a partial model is left alone.
    #
    # NOT for a `mock` job. This project's own placeholder geometry
    # (`mock_design`) is a C-alpha trace by construction, and the mock pipeline
    # has sequenced it with a stand-in since before any of this: refusing it
    # here would turn a placeholder into an error, which is the opposite of what
    # a placeholder is for. A mock sequence was never a claim about a protein.
    if str(spec.get("model") or "").strip().lower() != "mock":
        problem = ca_only_problem(subject["pdb"], chains)
        if problem:
            raise ValueError(f"spec.complex.pdb: {problem}")
    run = spec.setdefault("run", {})
    run["numDesigns"] = max(1, min(int(run.get("numDesigns", 8) or 8), 64))
    run["foldTop"] = max(1, min(int(run.get("foldTop", 2) or 2), run["numDesigns"]))
    tied = run.get("tiedChains")
    if tied is not None:
        if not isinstance(tied, list) or any(c not in chains for c in tied):
            raise ValueError("spec.run.tiedChains must be chains that are also being designed")
        if len(tied) < 2:
            # One chain tied to nothing is a no-op that reads like a guarantee.
            run.pop("tiedChains")
    groups = run.get("tiedGroups")
    if groups is not None:
        if not isinstance(groups, list) or not groups:
            raise ValueError("spec.run.tiedGroups must be a list of chain groups")
        for group in groups:
            if not isinstance(group, list) or any(c not in chains for c in group):
                raise ValueError("every chain in spec.run.tiedGroups must also be "
                                 "a chain being designed")
        run["tiedGroups"] = [group for group in groups if len(group) > 1]
        if not run["tiedGroups"]:
            run.pop("tiedGroups")
    # One weight per chain of each group, in the group's own order. Checked
    # against tiedGroups rather than on its own, because a weight row that does
    # not line up with its group is a weight applied to the wrong conformation
    # -- which changes the answer and cannot be seen in it.
    rows = run.get("tiedWeights")
    if rows is not None:
        kept = run.get("tiedGroups")
        if not kept:
            raise ValueError("spec.run.tiedWeights needs spec.run.tiedGroups: a weight "
                             "says how much one tied chain counts, so there is nothing "
                             "for it to weigh without a tie")
        if not isinstance(rows, list) or len(rows) != len(kept):
            raise ValueError(f"spec.run.tiedWeights has {len(rows) if isinstance(rows, list) else 'no'} "
                             f"rows and spec.run.tiedGroups has {len(kept)}: one row per group")
        for row, group in zip(rows, kept):
            if not isinstance(row, list) or len(row) != len(group):
                raise ValueError(f"spec.run.tiedWeights row for {', '.join(group)} must "
                                 f"have {len(group)} numbers, one per chain in order")
            for value in row:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError("every spec.run.tiedWeights entry must be a number")
                if value != value or value in (float("inf"), float("-inf")):
                    raise ValueError("every spec.run.tiedWeights entry must be finite")
        if not any(value != 1 for row in rows for value in row):
            # All ones is what no weights means, and carrying it would have the
            # worker write a weighted tie file that says nothing.
            run.pop("tiedWeights")
    fixed = run.get("fixedPositions")
    if fixed is not None:
        if not isinstance(fixed, dict) or any(
                chain not in chains or not isinstance(numbers, list)
                or any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in numbers)
                for chain, numbers in fixed.items()):
            raise ValueError("spec.run.fixedPositions must be {chain: [positions, from 1]} over "
                             "chains being designed")
        # Counted against the chain, because ProteinMPNN's own failure on a
        # position past the end is an index error from inside its featuriser.
        lengths: dict = {}
        for line in atom_lines(subject["pdb"]):
            if line.startswith("ATOM") and line[12:16].strip() == "CA":
                lengths[line[21]] = lengths.get(line[21], 0) + 1
        for chain, numbers in fixed.items():
            if numbers and len(set(numbers)) >= lengths.get(chain, 0):
                raise ValueError(f"every residue of chain {chain} is held, so there is nothing "
                                 "in it to design a sequence for")
        run["fixedPositions"] = {chain: sorted(set(numbers)) for chain, numbers in fixed.items()
                                 if numbers}
        if not run["fixedPositions"]:
            run.pop("fixedPositions")
    if run.get("membrane") is not None:
        run["membrane"] = validate_membrane(run["membrane"])
    # A spec that named neither is left naming neither.
    checked = fold_check(run)
    if folder_of(spec) == "auto":
        run.pop("folder", None)
    if sequencer_of(spec) == "auto":
        run.pop("sequencer", None)
    for key in ("noise", "sideChains", "checkpoint"):
        run.pop(key, None)
    run.update(checked)
    # DynamicMPNN, asked here as well as in the builders, because a spec reaches
    # the worker through a queue from a caller this process never saw -- and
    # because every one of these is something upstream's pipeline would drop in
    # silence rather than fail on. `dynamicmpnn_plan` refuses them again on the
    # machine; this is the half that keeps a job off the queue.
    if sequencer_of(spec) == "dynamicmpnn":
        states = state_chains_of(spec)
        if len(states) < DYNAMICMPNN_MIN_STATES:
            raise ValueError(NO_DYNAMICMPNN_ONE_STATE)
        if len(states) > DYNAMICMPNN_MAX_STATES:
            raise ValueError(TOO_MANY_DYNAMICMPNN_STATES.format(n=len(states)))
        if run.get("fixedPositions"):
            raise ValueError(NO_DYNAMICMPNN_HOLD)
        if any(value != 1 for row in (run.get("tiedWeights") or []) for value in row):
            raise ValueError(NO_DYNAMICMPNN_WEIGHTS)
    # Asked again here because a spec reaches the worker through a queue, from
    # a caller this process never saw. The same three checks the builder made:
    # a protocol that exists, a site PLACER can read, a sample count that is a
    # number. `samples` is bounded rather than refused -- it is multiplied by
    # the design count, so it is the one setting where a large value is a
    # mistake about cost and not about meaning.
    score = spec.get("score")
    if score is not None:
        if not isinstance(score, dict) or not score:
            raise ValueError("spec.score must be the site to score, as "
                             "{\"mode\": ..., \"site\": {...}}")
        mode = placer_mode_spec(score.get("mode"))
        site = {key: value for key, value in (score.get("site") or {}).items()
                if value not in (None, "", [], {})}
        if not site:
            site = infer_site(spec.get("target", {}).get("hotspots") or [],
                              mode, subject["pdb"])
        wrong = (placer_site_problems(site, mode)
                 or site_absences(subject["pdb"], site))
        if wrong:
            raise ValueError("; ".join(wrong))
        spec["score"] = {
            "mode": mode["id"], "site": site,
            "samples": max(1, min(int(score.get("samples") or PLACER_INLINE_SAMPLES),
                                  PLACER_SAMPLES_MAX)),
        }
    spec.setdefault("model", "mock")
    return spec


def validate_membrane(given) -> dict:
    """A bilayer slab, checked here so a bad one is not found on a GPU.

    The shape is what the `membrane` measurement returns, so the usual path is
    to pass that result straight back in. Only the parts sequence design needs
    are kept: where the slab is and how thick, in the file's own frame.
    """
    if not isinstance(given, dict):
        raise ValueError("spec.run.membrane must be the object the membrane tool returns")
    # Accept the whole measurement or just its slab: the tool's own output nests
    # the numbers under `slab`, and asking the caller to unpick that is a step
    # that exists only to be got wrong.
    slab = given.get("slab") if isinstance(given.get("slab"), dict) else given
    normal = given.get("normal") if isinstance(given.get("normal"), dict) else {}
    direction = normal.get("direction") or given.get("direction")
    point = normal.get("point") or given.get("point") or [0.0, 0.0, 0.0]
    if not isinstance(direction, list) or len(direction) != 3:
        raise ValueError("spec.run.membrane needs normal.direction as [x, y, z]")
    try:
        direction = [float(v) for v in direction]
        point = [float(v) for v in point]
    except (TypeError, ValueError) as error:
        raise ValueError("spec.run.membrane normal must be numbers") from error
    if math.sqrt(sum(v * v for v in direction)) < 1e-9:
        raise ValueError("spec.run.membrane normal.direction has no length")
    thickness = float(slab.get("thickness", 30.0) or 30.0)
    if not 10.0 <= thickness <= 60.0:
        raise ValueError(f"a bilayer {thickness:g} angstroms thick is not one: "
                         f"the hydrophobic core of a real membrane is about 30")
    return {
        "normal": {"direction": direction, "point": point},
        "centre": float(slab.get("centre", 0.0) or 0.0),
        "thickness": thickness,
        "headgroup": float(slab.get("headgroup_band", slab.get("headgroup", 5.0)) or 5.0),
    }


def validate_proteina_spec(spec: dict) -> dict:
    """The same job, checked against Proteina-Complexa's idea of an input.

    Short, because the model takes very little: a target crop, the residues to
    aim at, and a length range. There is no contig and no prompt. What this is
    really for is the two refusals at the bottom -- the search that needs a
    model we do not ship, and the crop that produced no residue ranges -- both
    of which otherwise surface as a Hydra stack trace from inside a container
    twenty minutes after the job was accepted.
    """
    name = spec.get("mode") or PROTEINA_DEFAULT_MODE
    if name not in PROTEINA_MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not a Proteina-Complexa protocol: "
                         f"{', '.join(PROTEINA_MODES_BY_ID)}")
    mode = proteina_mode_spec(name)
    spec["mode"] = mode["id"]

    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    if not target.get("pdb"):
        raise ValueError(f"spec.target.pdb is required for {mode['label'].lower()}")
    if len(target["pdb"]) > 40_000_000:
        raise ValueError("cropped target is too large; reduce the crop radius")
    if count_atoms(target["pdb"]) == 0:
        raise ValueError("spec.target.pdb carries no atoms")
    if mode["hotspots"] == "required" and not target.get("hotspots"):
        raise ValueError("spec.target.hotspots is required: pick a design site")
    if mode["hotspots"] in ("required", "optional"):
        check_hotspots_are_a_patch(target)

    # The crop is what the model is shown, expressed as residue ranges. An
    # empty spec means the file had no parseable residue numbers, and the run
    # would then be conditioned on nothing while still returning a binder.
    if not proteina_input_spec(target["pdb"]):
        raise ValueError("spec.target.pdb has no readable residue numbers, so there "
                         "is nothing to aim the binder at")

    binder = spec.get("binder") if isinstance(spec.get("binder"), dict) else {}
    low = int(binder.get("lengthMin") or mode["defaults"]["lengthMin"])
    high = int(binder.get("lengthMax") or mode["defaults"]["lengthMax"])
    if low < 20 or high > 400:
        raise ValueError("spec.binder length must be between 20 and 400 residues")
    spec["binder"] = {**binder, "lengthMin": min(low, high), "lengthMax": max(low, high)}

    run = spec.get("run") if isinstance(spec.get("run"), dict) else {}
    search = str(run.get("search") or mode["defaults"]["search"]).strip().lower()
    if search not in PROTEINA_SEARCH_BY_ID:
        raise ValueError(f"spec.run.search '{search}' is not a search this build has: "
                         f"{', '.join(PROTEINA_SEARCH_BY_ID)}")
    # Refused rather than downgraded. Upstream's published hit rates come from
    # best-of-n over an AlphaFold2 multimer reward, and this deployment has no
    # AF2 parameters -- so running a single pass and reporting it under the
    # name of a search would be the same class of mistake as answering a
    # design request with mock geometry.
    needs = PROTEINA_SEARCH_BY_ID[search]["needs"]
    if needs:
        raise ValueError(
            f"spec.run.search '{search}' needs {needs}, which this deployment does "
            "not ship. Use 'single-pass'. The search is what Proteina-Complexa's "
            "published hit rates were measured with, so this is a real difference "
            "and not a setting to work around.")
    spec["run"] = {**run, "search": search}
    return spec


def validate_rfaa_spec(spec: dict) -> dict:
    """The same job, checked against RFdiffusionAA's idea of an input.

    What this is really for is the ligand, and the three ways a ligand can be
    wrong. Upstream match one by residue NAME across every HETATM in the file:
    a name that is not there raises `ligand X not found in pdb` a minute into
    the run, a name that is there twice does not raise at all -- it designs
    around a molecule made of both copies and reports success -- and a file
    with no protein in it dies inside numpy, because the ligand's residue
    numbering is counted from the last protein residue.

    The first costs a GPU minute. The second costs a design nobody can tell is
    wrong, which is the one worth the checking. All three are refused here,
    before a card is started, by the same function the worker runs again.
    """
    name = spec.get("mode") or RFAA_DEFAULT_MODE
    if name not in RFAA_MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not an RFdiffusionAA protocol: "
                         f"{', '.join(RFAA_MODES_BY_ID)}")
    mode = rfaa_mode_spec(name)
    spec["mode"] = mode["id"]

    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    if not target.get("pdb"):
        raise ValueError(f"spec.target.pdb is required for {mode['label'].lower()}: "
                         "the ligand is in the file, so there is always a file")
    if len(target["pdb"]) > 40_000_000:
        raise ValueError("the structure sent is too large; reduce the crop radius")
    if count_atoms(target["pdb"]) == 0:
        raise ValueError("spec.target.pdb carries no atoms")

    ligand = str(target.get("ligand") or "").strip().upper()
    if not ligand:
        raise ValueError(
            "spec.target.ligand is required: the residue name of the molecule to "
            "design around, as it appears in the coordinates -- CA for a calcium, "
            "HEM for a haem. Every protocol of this engine is about one.")
    # A PDB residue name is three columns. Checked because a longer one does not
    # fail -- `filter_het` compares a four-character slice and simply never
    # matches, so the run reaches `ligand not found` with a name that looks fine.
    if not re.fullmatch(r"[A-Za-z0-9]{1,3}", ligand):
        raise ValueError(f"spec.target.ligand '{ligand}' is not a residue name: a PDB "
                         "residue name is one to three letters or digits")
    spec["target"] = {**target, "ligand": ligand}

    wrong = rfaa_input_problems(spec["target"]["pdb"], ligand)
    if wrong:
        raise ValueError("; ".join(wrong))

    binder = spec.get("binder") if isinstance(spec.get("binder"), dict) else {}
    contigs = str(binder.get("contigs") or "").strip()
    low = int(binder.get("lengthMin", 0) or 0)
    high = int(binder.get("lengthMax", 0) or 0)
    if not contigs:
        if low < 4 or high < low:
            raise ValueError("spec.binder.lengthMin/lengthMax are not usable")
        if high > 1000:
            raise ValueError("a design above 1000 residues is not sensible")
    spec["binder"] = {**binder, "lengthMin": min(low, high) or low,
                      "lengthMax": max(low, high)}
    # A slash is the separator the OTHER fork uses, and a contig written with
    # one is not rejected: `10-40/A163-181/10-40` is read as a single fragment
    # that starts with a digit, which means "generate that many residues", and
    # the run designs a protein around the ligand with no motif in it at all.
    if contigs and "/" in contigs:
        raise ValueError(
            f"spec.binder.contigs '{contigs}' uses RFdiffusion's separator. The "
            "all-atom fork splits a block's fragments on commas, and a "
            "slash-separated contig is not refused by it -- it reads as one "
            "fragment and the motif is silently dropped. Write it as "
            "`10-120,A84-87,10-120`.")

    run = spec.setdefault("run", {})
    run.setdefault("numDesigns", 1)
    # Upstream's own two step counts, so a spec that never saw the mode table
    # still runs the protocol the way its authors ran it.
    run.setdefault("steps", RFAA_STEPS_MOTIF if mode["contigs"] == "motif"
                   else RFAA_STEPS_LIGAND)
    bad = rfaa_option_problems(run)
    if bad:
        raise ValueError("; ".join(bad))

    spec.setdefault("model", "mock")
    return spec


def validate_rfd3_spec(spec: dict) -> dict:
    """The same job, checked by working it out.

    There is nothing to restate here: `rfd3_plan` resolves every residue, atom,
    ligand, contig and condition against the file that was sent and returns the
    document the model would be handed, so a job this accepts is a job the
    worker builds identically -- same function, same answer. What upstream would
    refuse a model load later is refused now, in a sentence, for nothing.

    The document comes back on the spec as `preview`. It is for reading: what
    the panel shows and what the agent checks before it spends anything. The
    worker works it out again and never reads this copy, so a job cannot say
    one thing and run another.
    """
    name = spec.get("mode") or RFD3_DEFAULT_MODE
    if name not in RFD3_MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not an RFdiffusion3 protocol: "
                         f"{', '.join(RFD3_MODES_BY_ID)}")
    mode = rfd3_mode_spec(name)
    spec["mode"] = mode["id"]
    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    if len(str(target.get("pdb") or "")) > 40_000_000:
        raise ValueError("the structure sent is too large; reduce the crop radius")
    binder = spec.setdefault("binder", {})
    low = int(binder.get("lengthMin", 0) or 0)
    high = int(binder.get("lengthMax", 0) or 0)
    if mode["contigs"] not in ("none", "fixed") and not str(binder.get("contigs") or "").strip():
        if low < 2 or high < low:
            raise ValueError("spec.binder.lengthMin/lengthMax are not usable")
        copies = symmetry_copies(spec) if mode.get("per_subunit") else 1
        if high * max(1, copies) > 2000:
            raise ValueError(
                f"{high} residues"
                + (f" a subunit is {high * copies} residues in all, which" if copies > 1 else "")
                + " is more than any card here will hold")
    run = spec.setdefault("run", {})
    run.setdefault("numDesigns", 1)
    plan = rfd3_plan(spec)
    if plan["problems"]:
        raise ValueError("; ".join(plan["problems"]))
    spec["preview"] = {"document": plan["document"], "overrides": plan["overrides"],
                       "notes": plan["notes"],
                       "held_chains": plan["context"],
                       # What the model is shown each ligand as: on a chain of
                       # its own, so `Z1` in the document is this.
                       **({"ligands": {row["model_label"]: f"{row['name']} {row['label']}"
                                       for row in plan["ligands"]}} if plan["ligands"] else {}),
                       **({"hotspots_from": "the picked residues"}
                          if plan["auto_hotspots"] else {})}
    spec.setdefault("model", "mock")
    return spec


def validate_prodit_spec(spec: dict) -> dict:
    """The same job, checked by working it out.

    `validate_rfd3_spec`'s arrangement and for its reason: `prodit_plan` is the
    one function that decides what a job is, the worker runs the same one, and
    so a job this accepts is a job the worker builds identically. There is
    nothing to restate here beyond the envelope.

    `preview` carries the eval block the model's own config will be given and
    the keys set around it, which is the whole of what this job changes about
    the file upstream shipped. The worker works it out again and never reads
    this copy, so a job cannot say one thing and run another.
    """
    name = spec.get("mode") or PRODIT_DEFAULT_MODE
    if name not in PRODIT_MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not a ProDiT protocol: "
                         f"{', '.join(PRODIT_MODES_BY_ID)}")
    mode = prodit_mode_spec(name)
    spec["mode"] = mode["id"]
    # ProDiT conditions on nothing in the scene, so a structure is never
    # required and never read. It is left on the spec rather than stripped:
    # a job built by the panel carries the view it was built from, and
    # dropping it would make the spec unreadable beside its neighbours.
    binder = spec.setdefault("binder", {})
    run = spec.setdefault("run", {})
    run.setdefault("numDesigns", 4)
    if run.get("length") in (None, "") and not (binder.get("lengthMax")
                                                or binder.get("lengthMin")):
        binder.setdefault("lengthMin", (mode.get("defaults") or {}).get("length", 100))
        binder.setdefault("lengthMax", (mode.get("defaults") or {}).get("length", 100))
    plan = prodit_plan(spec)
    if plan["problems"]:
        raise ValueError("; ".join(plan["problems"]))
    spec["preview"] = {
        "eval": plan["document"], "settings": plan["settings"], "notes": plan["notes"],
        "config": plan["config"], "checkpoint": plan["checkpoint"],
        "designs_expected": plan["expected"],
        # Said on every single job, because it is the thing that most easily
        # goes unnoticed: what comes back cannot go into stage two.
        "backbone": "ca_only",
        "backbone_note": "the structure is a C-alpha trace -- one atom a residue. "
                         "ProteinMPNN and LigandMPNN need N, CA, C and O, so a design "
                         "from this engine cannot be sequenced by either. The sequence "
                         "ProDiT writes beside it is the design; fold or predict from "
                         "that.",
    }
    spec.setdefault("model", "mock")
    return spec


def validate_esm3_spec(spec: dict) -> dict:
    """The same job, checked against ESM3's idea of an input.

    Nothing is shared with the RFdiffusion path except the envelope: there is no
    contig to check, the length can come from a typed prompt or from the
    structure instead of from the range, and what would otherwise fail is a
    tensor shape rather than a rejected override. So the layout is built here --
    on the server, before anything is queued -- because building it is the check:
    a motif that does not fit in the length asked for cannot be laid out, and
    finding that out now costs nothing while finding it out on a GPU costs the
    wait for one.
    """
    name = spec.get("mode") or ESM3_DEFAULT_MODE
    if name not in ESM3_MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not an ESM3 protocol: "
                         f"{', '.join(ESM3_MODES_BY_ID)}")
    mode = ESM3_MODES_BY_ID[name]
    spec["mode"] = mode["id"]

    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    has_target = bool(target.get("pdb"))
    run = spec.setdefault("run", {})
    typed = str(run.get("sequencePrompt") or "").strip()

    if mode["target"] == "required" and not has_target:
        raise ValueError(f"spec.target.pdb is required for {mode['label'].lower()}")
    if mode["hotspots"] == "required" and not target.get("hotspots"):
        raise ValueError("spec.target.hotspots is required: pick the residues to keep")
    if mode["id"] == "predict" and not has_target and not typed:
        raise ValueError("structure prediction needs a sequence: type one into the "
                         "sequence prompt, or pick a structure to take it from")

    if has_target:
        if len(target["pdb"]) > 40_000_000:
            raise ValueError("the structure sent is too large; reduce the crop radius")
        if count_atoms(target["pdb"]) == 0:
            raise ValueError("the structure sent contains no atoms")

    # A length range is only load-bearing when nothing else says how long the
    # design is. A typed prompt states it, and the modes that take a whole
    # structure read it off that structure.
    if not typed and mode["id"] not in ("inverse", "predict", "resample"):
        binder = spec.get("binder") or {}
        low = int(binder.get("lengthMin", 0) or 0)
        high = int(binder.get("lengthMax", 0) or 0)
        if low < 4 or high < low:
            raise ValueError("spec.binder.lengthMin/lengthMax are not usable")
        if high > 2048:
            raise ValueError("ESM3 is not useful above about 2048 residues")

    run.setdefault("numDesigns", 1)
    bad = esm3_option_problems(run)
    if bad:
        raise ValueError("; ".join(bad))

    # Both of these raise ValueError with a message meant for a person, which is
    # exactly what this function contracts to do.
    esm3_plan(spec)
    esm3_layout(spec)

    spec.setdefault("model", "mock")
    return spec


def validate_spec(spec) -> dict:
    """Reject anything malformed before it reaches a queue or a GPU.

    What a job must carry depends on which protocol it is. A binder needs a
    target and hotspots; an unconditional monomer needs neither and would be
    wrong to send them, because hotspots are what select RFdiffusion's complex
    checkpoint. The mode says which, and the modes are the same table the panel
    drew itself from.

    Which table, is the engine's decision. The two share some mode ids and mean
    different things by them, so the engine is read first and never inferred
    from the mode.
    """
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    kind = (spec.get("kind") or "binder").lower()
    if kind == "fold":
        return validate_fold_spec(spec)
    if kind == "placer":
        return validate_placer_spec(spec)
    if kind == "predict":
        return validate_predict_spec(spec)
    if kind == "dock":
        return validate_dock_spec(spec)
    if kind == "ensemble":
        return validate_ensemble_spec(spec)

    asked = str(spec.get("engine") or "").strip().lower()
    if asked and asked not in ENGINES_BY_ID:
        raise ValueError(f"spec.engine '{asked}' is not an engine this build has: "
                         f"{', '.join(ENGINES_BY_ID)}")
    spec["engine"] = engine_of(spec)
    if spec["engine"] == "esm3":
        return validate_esm3_spec(spec)
    if spec["engine"] == "proteina":
        return validate_proteina_spec(spec)
    if spec["engine"] == "rfdiffusion_aa":
        return validate_rfaa_spec(spec)
    if spec["engine"] == "rfdiffusion3":
        return validate_rfd3_spec(spec)
    if spec["engine"] == "prodit":
        return validate_prodit_spec(spec)

    name = spec.get("mode") or DEFAULT_MODE
    if name not in MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not a protocol this build knows: "
                         f"{', '.join(MODES_BY_ID)}")
    mode = mode_spec(name)
    spec["mode"] = mode["id"]

    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    has_target = bool(target.get("pdb"))
    if mode["target"] == "required" and not has_target:
        raise ValueError(f"spec.target.pdb is required for {mode['label'].lower()}")
    if mode["hotspots"] == "required" and not target.get("hotspots"):
        raise ValueError("spec.target.hotspots is required: pick a design site")
    if mode["hotspots"] in ("required", "optional"):
        check_hotspots_are_a_patch(target)

    if has_target:
        if len(target["pdb"]) > 40_000_000:
            raise ValueError("cropped target is too large; reduce the crop radius")
        if count_atoms(target["pdb"]) == 0:
            raise ValueError("cropped target contains no atoms")

    binder = spec.get("binder") or {}
    contigs = str(binder.get("contigs") or "").strip()
    low = int(binder.get("lengthMin", 0) or 0)
    high = int(binder.get("lengthMax", 0) or 0)
    # A length range is how the contig gets built when there is not one already.
    # Partial diffusion has no range by definition -- the contig is the input,
    # at its own length -- and fold conditioning takes its shape from scaffold
    # files, so neither is required to have one.
    if mode["contigs"] in ("binder", "motif", "length") or not contigs:
        if low < 4 or high < low:
            raise ValueError("spec.binder.lengthMin/lengthMax are not usable")
        if high > 1000:
            raise ValueError("binder length above 1000 residues is not sensible")

    run = spec.setdefault("run", {})
    run.setdefault("numDesigns", 1)
    bad = option_problems(run)
    if bad:
        raise ValueError("; ".join(bad))
    check_symmetry_divides(spec)
    check_contig_one_chain(spec)

    spec.setdefault("model", "mock")
    return spec


def contig_chain_problems(contigs: str) -> list:
    """Every block of a contig whose one output chain draws from two input chains.

    RFdiffusion builds an output chain from the fixed fragments of one input
    chain. Written across two, as `A1-74/12-12/B1-66` is, the contig parses, the
    spec is accepted, a machine boots and loads the model, and then
    `AssertionError: Error: Multiple chain IDs in chain: {'B', 'A'}` ends it.
    That is minutes and a card for a mistake that is visible in the string.

    A block is a whitespace-separated piece, as `check_against_target` reads it,
    and a `0` fragment is a chain break inside it. The builders write one block
    per chain, so nothing they produce can be refused here; only a contig typed
    by hand can. The chain is the first character, as it is for RFdiffusion.

    Word for word the same as `contigChainProblems` in web/src/design/spec.js,
    which says it first in the panel and in the browser agent. Checked against
    each other in tools/check_agent.py.
    """
    problems = []
    for block in str(contigs or "").split():
        runs = [[]]
        for fragment in block.split("/"):
            if fragment == "0":
                runs.append([])
            elif fragment[:1].isalpha() and fragment[0] not in runs[-1]:
                runs[-1].append(fragment[0])
        mixed = next((run for run in runs if len(run) > 1), None)
        if mixed:
            named = ", ".join(mixed[:-1]) + " and " + mixed[-1]
            problems.append(
                f"contig '{block}' takes residues from chains {named} into one output "
                "chain, and RFdiffusion stops on that once the machine has booted "
                "(Multiple chain IDs in chain). One output chain has to come from one "
                "input chain. To diffuse a linker between parts of different chains, put "
                "the parts in one chain first -- merge_structures with as_chain -- and "
                "write the contig on that chain, like A1-74/12-12/A101-166. To keep "
                "them as two chains, break the chain between them: A1-74/0 B1-66")
    return problems


def check_contig_one_chain(spec: dict) -> None:
    """Refuse in the spec what RFdiffusion would refuse after the machine boots."""
    binder = spec.get("binder") or {}
    problems = contig_chain_problems(binder.get("contigs"))
    if problems:
        raise ValueError("; ".join(problems))


def check_symmetry_divides(spec: dict) -> None:
    """A symmetric contig has to be a fixed length divisible by the copies.

    RFdiffusion builds the assembly by replicating one subunit, so the total it
    is given must divide by the number of copies; given a range it takes the
    low end, which usually does not divide, and dies at model load with
    `ValueError: Sequence length must be divisble by 10` -- its own spelling.
    That is a minute of GPU time and an error naming nothing the caller set, so
    it is worth the four lines to refuse it here instead.
    """
    copies = symmetry_copies(spec)
    if copies < 2:
        return
    binder = spec.get("binder") or {}
    if str(binder.get("contigs") or "").strip():
        return  # a hand-written contig states its own lengths
    low = int(binder.get("lengthMin", 0) or 0)
    high = int(binder.get("lengthMax", 0) or 0)
    symmetry = str((spec.get("run") or {}).get("symmetry") or "").strip()
    if low != high:
        near = (low // copies) * copies or copies
        raise ValueError(
            f"{symmetry} needs a fixed length, not the range {low}-{high}: RFdiffusion "
            f"takes the low end and requires it to divide by {copies}. Set lengthMin and "
            f"lengthMax both to {near} ({near // copies} residues per subunit)")
    if low % copies:
        near = max(copies, (low // copies) * copies)
        raise ValueError(
            f"{symmetry} makes {copies} copies, so the total length must divide by "
            f"{copies}; {low} does not. Use {near} ({near // copies} residues per subunit)")


# ---------------------------------------------------------- stage three
#
# Scoring a site rather than building one. Everything below is the join between
# the API and `PlacerGenerator` in colab_worker.py -- the spec it takes, the
# two ways a caller names a structure, and the one refusal that matters.


def residue_names(pdb: str) -> list:
    """The three-letter name of every residue in the file, in order.

    By residue rather than by atom, because the question asked of this below is
    about composition and an all-glycine backbone has seven atoms a residue in
    a cartoon and four in a trace.
    """
    seen, names = set(), []
    for line in atom_lines(pdb):
        key = (line[21], line[22:27])
        if key in seen:
            continue
        seen.add(key)
        names.append(line[17:20].strip().upper())
    return names


def sequence_share(pdb: str) -> float:
    """How much of this structure is something other than glycine.

    The one thing that makes a PLACER run meaningless rather than merely
    uninformative. RFdiffusion, and every other backbone generator here,
    returns a chain of glycines -- a backbone has no sequence, so every residue
    comes back as the one with no side chain. PLACER predicts *side chains*.
    Run on a backbone it will happily produce fifty models and a confident
    prmsd, and the number will be about nothing at all: there were no side
    chains to be uncertain about.

    That is exactly the failure this project refuses elsewhere -- a real model
    run over a placeholder input, which looks like a result and is not -- so it
    is a refusal rather than a warning. The way past it is stage two: give the
    backbone a sequence first, then score the site.
    """
    names = residue_names(pdb)
    if not names:
        return 0.0
    # Waters and ions are neither glycine nor a side chain, so they are not
    # evidence either way and are left out of both halves of the fraction.
    considered = [n for n in names if n not in ("HOH", "WAT", "DOD")]
    if not considered:
        return 0.0
    return sum(1 for n in considered if n != "GLY") / len(considered)


# Below this, a structure is a backbone wearing no sequence. Not zero: a real
# protein has glycines in it, and a designed one is typically 5-10% glycine, so
# the line has to be somewhere above that and far below "a few residues happen
# to be glycine". A tenth is comfortably between the two.
PLACER_SEQUENCE_FLOOR = 0.1


def build_placer_spec_for_text(pdb: str, name: str, site: dict | None = None,
                               run: dict | None = None) -> dict:
    """The stage-three job for any structure, from anywhere.

    Deliberately the general form, with `build_placer_spec` below as the
    convenience: unlike stage two, stage three has nothing to say about where
    the structure came from. A design this app made, a PDB entry straight from
    the databank, an assembly the agent merged -- the question is the same one,
    and so is the answer.
    """
    pdb = as_pdb(pdb, name)
    lines = list(atom_lines(pdb))
    if not lines:
        raise ValueError(f"{name} has no atoms in it")
    settings = dict(run or {})
    mode = placer_mode_spec(settings.pop("mode", None) or PLACER_DEFAULT_MODE)
    asked = dict(site or {})

    wrong = placer_site_problems(asked, mode)
    if wrong:
        raise ValueError("; ".join(wrong))
    # Is it in this structure? A residue number past the end of the chain and a
    # ligand that is not in the file are both things that read as a spelling
    # mistake and cost a GPU minute to discover. Same function stage two uses.
    wrong = site_absences(pdb, asked)
    if wrong:
        raise ValueError(f"{name}: " + "; ".join(wrong))
    wrong = placer_option_problems(settings)
    if wrong:
        raise ValueError("; ".join(wrong))

    return {
        "version": 1,
        "kind": "placer",
        "mode": mode["id"],
        "model": settings.pop("model", None) or "mock",
        # `subject` rather than `complex`: stage two joins a binder to a target
        # and has two halves to name, and this has one structure and a place in
        # it. Reusing the other stage's key would imply a binder chain that
        # means nothing here.
        "subject": {"pdb": "\n".join(renumber(lines)) + "\nEND\n", "name": name},
        "site": {key: value for key, value in asked.items() if value not in (None, "", [], {})},
        "source": {"file": name},
        "run": placer_run(settings),
    }


def placer_run(settings: dict) -> dict:
    """The `run` block, from whatever the caller sent.

    `numDesigns` is set to `keep` and not to `samples`, which is the one
    non-obvious thing here and worth saying why: every counter in this app --
    the queue's cap, the progress bar, the worker's total, the job list's "3 of
    5" -- is numDesigns, and they all mean "results you will get back". For
    this stage that is the kept models. The sample count is the work, not the
    output, and a progress bar that counted it would fill up and then sit at
    full while fifty models were ranked.
    """
    samples = int(settings.get("samples") or PLACER_SAMPLES)
    keep = max(1, min(int(settings.get("keep") or PLACER_KEEP), samples))
    return {
        "samples": samples,
        "keep": keep,
        "numDesigns": keep,
        "rerank": str(settings.get("rerank") or "prmsd"),
        "seed": int(settings.get("seed", 0) or 0),
    }


def build_placer_spec(job, index: int, run: dict | None = None) -> dict:
    """The stage-three job for one design this deployment produced.

    Takes any kind of job, unlike `build_fold_spec`, and the natural one is a
    *fold* job: its output is a backbone wearing a real sequence, which is the
    only thing stage three can say anything about. A backbone job's design is
    refused by the sequence check in `validate_placer_spec`, with the reason.
    """
    path = job.design_path(index)
    if path is None or not path.is_file():
        raise ValueError(f"job {job.id} has no design {index}")

    stored = path.read_text()
    if not list(atom_lines(stored)):
        raise ValueError("that design has no atoms")

    settings = dict(run or {})
    name = job.designs[index]["name"]
    spec = build_placer_spec_for_text(
        stored, name, settings.pop("site", None) or {},
        {**settings, "model": settings.pop("model", None) or job.spec.get("model", "mock")})
    spec["source"] = {"job": job.id, "design": index, "name": name}
    return spec


def validate_placer_spec(spec: dict) -> dict:
    """Reject a stage-three job before it reaches a queue.

    The same three questions the other validators ask -- is there a structure,
    is there somewhere to look, do the numbers make sense -- and one more that
    is specific to this stage: is there a sequence to score. See
    `sequence_share`.
    """
    subject = spec.get("subject")
    if not isinstance(subject, dict) or not subject.get("pdb"):
        raise ValueError("spec.subject.pdb is required")
    if count_atoms(subject["pdb"]) == 0:
        raise ValueError("the structure to score contains no atoms")
    if len(subject["pdb"]) > 40_000_000:
        raise ValueError("that structure is too large; crop it to the site first")

    name = spec.get("mode") or PLACER_DEFAULT_MODE
    if name not in PLACER_MODES_BY_ID:
        raise ValueError(f"spec.mode '{name}' is not a PLACER protocol: "
                         f"{', '.join(PLACER_MODES_BY_ID)}")
    mode = placer_mode_spec(name)
    spec["mode"] = mode["id"]

    site = spec.get("site") if isinstance(spec.get("site"), dict) else {}
    wrong = placer_site_problems(site, mode)
    if wrong:
        raise ValueError("; ".join(wrong))
    spec["site"] = site

    share = sequence_share(subject["pdb"])
    if share < PLACER_SEQUENCE_FLOOR:
        raise ValueError(
            f"{round(share * 100)}% of this structure is anything other than "
            "glycine, so it is a backbone with no sequence on it. PLACER "
            "predicts side chains, and a backbone has none -- it would return "
            "a confident number about nothing. Give it a sequence first (stage "
            "two: ProteinMPNN and the fold check), then score the site.")

    # What the worker would refuse, refused before there is a machine to pay for.
    placer_prepare(subject["pdb"], {**site, "excludeLigand": mode["ligand"] == "none"})

    run = spec.setdefault("run", {})
    wrong = placer_option_problems(run)
    if wrong:
        raise ValueError("; ".join(wrong))
    spec["run"] = placer_run(run)
    spec.setdefault("model", "mock")
    return spec


def placer_options() -> dict:
    """What stage three can be asked for, served rather than duplicated in the
    browser -- the same arrangement as `design_options`."""
    return placer_describe_options()


# ------------------------------------------------------ predicting a complex
#
# Three ways in -- sequences somebody typed, a structure, a design -- and one
# spec out of all of them, so there is one thing to validate and one to run.


def predict_run(settings: dict) -> dict:
    """The `run` block. `numDesigns` is the samples, which is what every counter
    in this app already counts."""
    return {
        "numDesigns": int(settings.get("samples") or settings.get("numDesigns")
                          or BOLTZ_SAMPLES),
        "recycles": int(BOLTZ_RECYCLES if settings.get("recycles") in (None, "")
                        else settings["recycles"]),
        "steps": int(settings.get("steps") or BOLTZ_STEPS),
        "stepScale": float(settings.get("stepScale") or BOLTZ_STEP_SCALE),
        "potentials": bool(settings.get("potentials")),
        "seed": int(settings.get("seed", 0) or 0),
    }


def predict_predictor(settings: dict) -> str:
    """Which checkpoint a prediction asks for.

    `boltz1` unless somebody said otherwise. Never inferred from the other
    settings -- a job that sends a template and forgets to name Boltz-2 is
    refused by name rather than silently upgraded, because the two models'
    numbers are not comparable and a quiet upgrade would put them in one column.
    """
    asked = str(settings.get("predictor") or settings.get("model_name")
                or BOLTZ_MODEL).strip().lower()
    if asked not in BOLTZ_MODELS:
        raise ValueError(f"predictor is {', '.join(BOLTZ_MODELS)}; `{asked}` is not")
    return asked


def predict_templates(settings: dict, by_name: dict | None = None) -> dict:
    """The `templates` and `affinity` blocks, or nothing at all.

    Only what was asked for: a prediction that mentions neither is byte for byte
    the job it was before either existed, which is what lets an older worker keep
    meaning what it meant. `chains` on a template names chains of THIS job, in
    the ids of the file they came from, and is translated the way everything else
    here is; `templateChains` names chains inside the template file and is not.
    """
    out: dict = {}
    given = settings.get("templates")
    if given in (None, "", []):
        given = []
    if not isinstance(given, list):
        raise ValueError("`templates` is a list of {pdb, chains, templateChains}")
    templates = []
    for index, entry in enumerate(given):
        if not isinstance(entry, dict):
            raise ValueError("every template is an object with the structure as `pdb`")
        text = str(entry.get("pdb") or "")
        if not text.strip():
            raise ValueError(f"template {index + 1} has no structure in it, as `pdb`")
        body: dict = {"pdb": text, "name": str(entry.get("name") or f"template_{index + 1}")}
        mine = _letters(entry.get("chains"))
        if mine:
            found = []
            for one in mine:
                if by_name is not None and one not in by_name:
                    raise ValueError(f"template {index + 1} names chain {one}, and the chains "
                                     "here are " + ", ".join(sorted(by_name)))
                found += ([c["id"] for c in by_name[one]] if by_name is not None else [one])
            body["chains"] = found
        if _letters(entry.get("templateChains")):
            body["templateChains"] = _letters(entry.get("templateChains"))
        if entry.get("force"):
            if entry.get("threshold") in (None, ""):
                raise ValueError(f"template {index + 1}: `force` steers the prediction towards "
                                 "the template, and upstream requires a `threshold` with it")
            body["force"] = True
            body["threshold"] = float(entry["threshold"])
        templates.append(body)
    if templates:
        out["templates"] = templates
    binder = settings.get("affinity") or settings.get("affinity_binder")
    if isinstance(binder, dict):
        binder = binder.get("binder")
    if str(binder or "").strip():
        one = str(binder).strip()[:1]
        if by_name is not None and one not in by_name:
            raise ValueError(f"`affinity` names chain {one}, and the chains here are "
                             + ", ".join(sorted(by_name)))
        out["affinity"] = {"binder": (by_name[one][0]["id"] if by_name is not None else one)}
    return out


def _letters(value) -> list:
    items = re.split(r"[,\s]+", value) if isinstance(value, str) else list(value or [])
    return [str(item).strip()[:1] for item in items if str(item).strip()]


def predict_entities(entities, taken=()) -> list:
    """Chains somebody typed, with ids given to the ones that have none."""
    out, used = [], set(taken)
    if not isinstance(entities, list):
        raise ValueError("entities must be a list of chains")
    for entry in entities:
        if not isinstance(entry, dict):
            raise ValueError("every entity must be an object")
        kind = str(entry.get("type") or ("ligand" if entry.get("ccd") or entry.get("smiles")
                                         else "protein")).strip().lower()
        copies = int(entry.get("copies") or 1)
        if not 1 <= copies <= len(BOLTZ_IDS):
            raise ValueError(f"copies must be between 1 and {len(BOLTZ_IDS)}")
        asked = _letters(entry.get("id"))
        for index in range(max(copies, len(asked))):
            one = (asked[index] if index < len(asked)
                   else next((c for c in BOLTZ_IDS if c not in used), ""))
            if not one:
                raise ValueError(f"more than {len(BOLTZ_IDS)} chains")
            used.add(one)
            chain = {"id": one, "type": kind}
            if kind == "ligand":
                for key in ("ccd", "smiles"):
                    if str(entry.get(key) or "").strip():
                        chain[key] = str(entry[key]).strip()
            else:
                chain["sequence"] = re.sub(r"\s+", "", str(entry.get("sequence") or "")).upper()
                if entry.get("cyclic"):
                    chain["cyclic"] = True
                if entry.get("modifications"):
                    chain["modifications"] = list(entry["modifications"])
                if str(entry.get("msa") or "").strip():
                    chain["msa"] = str(entry["msa"])
            out.append(chain)
    return out


def build_predict_spec_for_entities(entities, name: str = "complex", options: dict | None = None,
                                    reference: str = "", chains: list | None = None,
                                    binder: list | None = None, notes: list | None = None,
                                    source: dict | None = None) -> dict:
    """The job, from chains. Every other builder ends here."""
    settings = dict(options or {})
    if settings.get("mutate") not in (None, "", [], {}):
        raise ValueError(
            "mutate changes a residue of a structure, and there is no structure here: typed "
            "chains have no residue numbers to read it against. Send the structure as `pdb`, "
            "or change the sequence you typed")
    group = point_mutations.group_of(settings.get("group"))
    here = list(chains or [])
    here += predict_entities(entities or [], taken={c["id"] for c in here})
    by_name: dict = {}
    for entry in here:
        by_name.setdefault((entry.get("from") or {}).get("chain") or entry["id"], []).append(entry)

    def named(value, what) -> list:
        out = []
        for one in _letters(value):
            if one not in by_name:
                raise ValueError(f"{what} names chain {one}, and the chains here are "
                                 + ", ".join(sorted(by_name)))
            out += by_name[one]
        return out

    for entry in named(settings.get("cyclic"), "cyclic"):
        entry["cyclic"] = True
    for chain, text in (settings.get("msa") or {}).items():
        for entry in named(chain, "msa"):
            entry["msa"] = str(text)
    sides = ([entry["id"] for entry in named(settings.get("binder"), "binder")]
             if settings.get("binder") else list(binder or []))
    pocket = settings.get("pocket") or {}
    if pocket:
        contacts = pocket.get("contacts") or []
        if isinstance(contacts, str):
            contacts = [c for c in re.split(r"[,\s]+", contacts) if c]
        goes_in = named(pocket.get("binder"), "pocket") if pocket.get("binder") else []
        # Nothing named, and one thing it could be.
        goes_in = goes_in or [c for c in here if c["id"] in sides] \
            or [c for c in here if c["type"] == "ligand"]
        if len(goes_in) != 1:
            raise ValueError("say which chain goes into the pocket, as `binder`: the model "
                             "takes one pocket for one chain")
        pocket = {"binder": goes_in[0]["id"], "contacts": [str(c) for c in contacts]}
    spec = {
        "version": 1, "kind": "predict", "predictor": predict_predictor(settings),
        "mode": "structure",
        "model": settings.get("model") or "mock",
        "name": str(name or "complex")[:120],
        "chains": here,
        "binder": sides,
        **predict_templates(settings, by_name),
        **({"pocket": pocket} if pocket else {}),
        **({"reference": {"pdb": reference}} if reference else {}),
        **({"notes": list(notes)} if notes else {}),
        "source": ({**(source or {"file": str(name or "complex")[:120]}), "group": group}
                   if group else source or {"file": str(name or "complex")[:120]}),
        "run": predict_run(settings),
    }
    wrong = boltz_problems(spec)
    if wrong:
        raise ValueError("; ".join(wrong))
    return spec


def build_predict_spec_for_text(pdb: str, name: str, options: dict | None = None,
                                binder: list | None = None,
                                source: dict | None = None) -> dict:
    """The same, with the sequences read off a structure.

    The structure is also what the answer is compared with, so a prediction
    comes back placed on it and with its distance from it.
    """
    settings = dict(options or {})
    lines = list(atom_lines(pdb))
    if not lines:
        raise ValueError(f"{name} has no atoms in it")
    present = sorted({line[21] for line in lines})
    wanted = _letters(settings.get("chains"))
    unknown = [c for c in wanted if c not in present]
    if unknown:
        raise ValueError(f"{name} has no chain {', '.join(unknown)}: it has "
                         f"{', '.join(present)}")
    read = boltz_chains(pdb, wanted=wanted, smiles=settings.get("smiles"),
                        ligands=settings.get("ligands", True))
    if read["problems"]:
        raise ValueError(f"{name}: " + "; ".join(read["problems"]))
    keep = {c["from"]["chain"] for c in read["chains"]}
    reference = "\n".join(renumber([line for line in lines if line[21] in keep])) + "\nEND\n"
    sides = [c["id"] for c in read["chains"] if c["from"]["chain"] in set(binder or [])
             and c["type"] != "ligand"]
    chains, notes, made, label = read["chains"], read["notes"], source or {"file": name}, name
    asked = settings.pop("mutate", None)
    if asked not in (None, "", [], {}):
        # The sequences are changed and the reference is not: the prediction is of
        # the mutant, and what it is compared with is the structure it came from.
        proteins = sorted({c["from"]["chain"] for c in chains if c["type"] == "protein"})
        try:
            chains, provenance = point_mutations.apply_mutations(
                point_mutations.parse_mutations(asked, proteins), pdb, chains)
        except ValueError as error:
            raise ValueError(f"mutate: {error}") from error
        held = {str(key) for key in (settings.get("msa") or {})}
        for change in provenance:
            if held & {change["chain"], change["id"]}:
                raise ValueError(
                    f"mutate: chain {change['chain']} has an alignment, whose first sequence is "
                    "the wild type's, and the model is refused an alignment that is not its "
                    "chain's own sequence. Leave the alignment out, or give one whose first "
                    "row has the substitution")
        made = {**made, "mutations": provenance}
        notes = list(notes) + point_mutations.notes_for(
            provenance, seeded=bool(int(settings.get("seed") or 0)))
        label = point_mutations.job_name(name, provenance, len(proteins))
    return build_predict_spec_for_entities(
        settings.get("add"), label, settings, reference=reference, chains=chains,
        binder=sides, notes=notes, source=made)


def build_predict_spec(job, index: int, options: dict | None = None) -> dict:
    """The same, for one design this deployment made, against its target.

    A sequenced design comes back as the designed chains alone, so the target it
    was designed against is put back beside it -- which is the question: not
    whether it folds, but whether the two of them go together.
    """
    path = job.design_path(index)
    if path is None or not path.is_file():
        raise ValueError(f"job {job.id} has no design {index}")
    settings = dict(options or {})
    settings.setdefault("model", job.spec.get("model", "mock"))
    name = job.designs[index]["name"]
    stored = path.read_text()
    kind = (job.spec.get("kind") or "binder").lower()
    binder: list = []
    text = stored
    if kind == "fold":
        subject = job.spec.get("complex") or {}
        binder = list(subject.get("binderChains") or [])
        target = [line for line in atom_lines(subject.get("pdb", ""))
                  if line[21] not in binder]
        if target and settings.get("withTarget", True):
            text = stack_pdb(list(atom_lines(stored)), target)
        elif not target:
            binder = []
    elif kind == "binder":
        joined = build_fold_spec(job, index, {})["complex"]
        binder = list(joined["binderChains"])
        text = joined["pdb"]
        if not settings.get("withTarget", True):
            text = "\n".join(line for line in atom_lines(text) if line[21] in binder) + "\nEND\n"
        if {line[21] for line in atom_lines(text)} <= set(binder):
            binder = []
    return build_predict_spec_for_text(
        text, name, settings, binder=binder,
        source={"job": job.id, "design": index, "name": name})


def validate_predict_spec(spec: dict) -> dict:
    """Asked again on the far side of a queue, like every other validator."""
    predictor = str(spec.get("predictor") or BOLTZ_MODEL).lower()
    if predictor not in BOLTZ_MODELS:
        raise ValueError(f"spec.predictor '{predictor}' is not a model this build has: "
                         + ", ".join(BOLTZ_MODELS))
    spec["predictor"] = predictor
    spec["mode"] = "structure"
    for entry in spec.get("chains") or []:
        if isinstance(entry, dict) and entry.get("sequence"):
            entry["sequence"] = re.sub(r"\s+", "", str(entry["sequence"])).upper()
    wrong = boltz_problems(spec)
    if wrong:
        raise ValueError("; ".join(wrong))
    reference = (spec.get("reference") or {}).get("pdb") or ""
    if len(reference) > 40_000_000:
        raise ValueError("that structure is too large; choose the chains to predict")
    # A template is a whole structure each and travels with the job, so the same
    # bound applies to it. Checked here rather than on the way in, because this
    # is the validator a spec from anywhere goes through.
    for index, template in enumerate(spec.get("templates") or []):
        if len(str((template or {}).get("pdb") or "")) > 40_000_000:
            raise ValueError(f"template {index + 1} is too large; send the chains it is a "
                             "template for")
    # A spec that says it is a mutant has to be one, and a hand-edited one must not
    # carry provenance that lies.
    wrong = point_mutations.source_problems(spec.get("source"), spec.get("chains"), reference)
    if wrong:
        raise ValueError("; ".join(wrong))
    spec["run"] = predict_run(spec.get("run") or {})
    spec.setdefault("binder", [])
    spec.setdefault("model", "mock")
    return spec


def predict_options() -> dict:
    """What a prediction can be asked for, served rather than duplicated."""
    return predict_describe_options()


# ------------------------------------------------------------------ docking

DOCK_BODY_KEYS = ("name", "pdb", "chains", "allowed", "flip", "aligned")


def build_dock_spec(architecture, bodies, options: dict | None = None, design=None,
                    name: str = "") -> dict:
    """The docking job. `bodies` are structures, or designs this deployment made.

    `design` is how a job and an index become a design: `job_id -> job`. A design
    that is an RFdiffusion backbone beside its target is taken without the
    target, since what is being docked is the thing that was designed.
    """
    settings = dict(options or {})
    if not isinstance(bodies, list) or not bodies:
        raise ValueError("bodies must be a list of one, two or three structures")
    out, source = [], []
    for position, entry in enumerate(bodies, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"component {position} must be an object with a pdb, or a job and a "
                             "design")
        body = {key: entry[key] for key in DOCK_BODY_KEYS if entry.get(key) not in (None, "")}
        if entry.get("job") is not None:
            job = design(entry["job"]) if design else None
            index = int(entry.get("design") or 0)
            path = job.design_path(index) if job is not None else None
            if path is None or not path.is_file():
                raise ValueError(f"component {position}: job {entry['job']} has no design {index}")
            record = job.designs[index]
            if (record.get("metrics") or {}).get("placeholder"):
                raise ValueError(f"component {position}: {record['name']} of job {job.id} is "
                                 "placeholder geometry, and a dock of it would be a dock of "
                                 "nothing")
            text = path.read_text()
            if (job.spec.get("kind") or "binder") == "binder" \
                    and engine_of(job.spec) != "rfdiffusion3":
                made, given = split_marked(text)
                if made and given:
                    text = "\n".join(made) + "\nEND\n"
            body.update(pdb=text, name=body.get("name") or record["name"])
            source.append({"job": job.id, "design": index})
        elif not body.get("pdb"):
            raise ValueError(f"component {position} has no structure: give a `pdb`, or a `job` "
                             "and a `design`")
        else:
            source.append({"file": str(body.get("name") or f"component {position}")})
        body.setdefault("name", f"component {position}")
        out.append(body)
    arch = dock_architecture(architecture)
    return {
        "version": 1, "kind": "dock", "mode": arch["mode"], "architecture": arch["id"],
        "model": settings.pop("model", None) or "mock",
        "name": str(name or " + ".join(b["name"] for b in out))[:120],
        "bodies": out,
        "source": source[0] if len(source) == 1 else {
            **source[0], "file": " + ".join(b["name"] for b in out)[:120]},
        "components": source,
        "run": settings,
    }


def validate_ensemble_spec(spec: dict) -> dict:
    """A BioEmu job, checked by working it out.

    Nothing to restate: `bioemu_plan` in `colab_worker.py` is the function the
    worker itself runs, so a job this accepts is a job the worker plans
    identically. The resolved plan is left on the spec as `preview`, for
    reading -- the worker works it out again and never reads this copy.

    The machine is NOT checked here. Which card a job will land on is not known
    at submission (one may not even be running), so the VRAM gate belongs where
    the machine is known: the hosted API passes `instance_type`, and the worker
    asks again with `here=True`. See docs/bioemu2.md.
    """
    plan = bioemu_plan(spec)
    if plan["problems"]:
        raise ValueError("; ".join(plan["problems"]))
    run = spec.setdefault("run", {})
    run["sampler"] = plan["sampler"]
    run["numSamples"] = plan["samples"]
    run["steps"] = plan["steps"]
    spec["preview"] = {key: plan[key] for key in
                       ("sampler", "label", "samples", "steps", "batch_size", "seed",
                        "sequences", "ligands", "has_structure", "mode", "never_run")}
    spec.setdefault("model", "cloud")
    return spec


def validate_dock_spec(spec: dict) -> dict:
    """Asked again on the far side of a queue, and by the function the worker
    itself runs: what is accepted here is what can be run there."""
    bodies = spec.get("bodies")
    if not isinstance(bodies, list) or not bodies:
        raise ValueError("spec.bodies is required: one, two or three structures")
    if sum(len(str(b.get("pdb") or "")) for b in bodies if isinstance(b, dict)) > 40_000_000:
        raise ValueError("those structures are too large; crop them to the parts that will be in "
                         "the interface")
    plan = dock_plan(spec)
    if plan["problems"]:
        raise ValueError("; ".join(plan["problems"]))
    spec["architecture"] = plan["architecture"]["id"]
    spec["mode"] = plan["architecture"]["mode"]
    # `auto` is settled by the plan and stays `auto` in the record: the plan is
    # made again where it runs.
    spec["run"] = dock_run(spec.get("run") or {})
    spec["notes"] = plan["notes"]
    spec["components_read"] = [
        {"name": b["name"], "fold": b["nfold"], "unit": b["unit"], "residues": len(b["residues"]),
         "ring_rmsd": b["rmsd"], "site": len(b["allowed"]), "placeholder": b["placeholder"]}
        for b in plan["bodies"]]
    spec.setdefault("model", "mock")
    return spec


def dock_runner(jobs, config) -> str:
    """Which runner a dock goes to when nobody says.

    The one on this machine when it is here: it costs nothing, needs no card and
    starts now. Otherwise the configured runner, if it docks, and then any real
    one that does.
    """
    names = jobs.runner_names()
    if "rpxdock" in names:
        return "rpxdock"
    wanted = str(getattr(config, "runner", "") or "mock")
    if wanted in names and getattr(jobs.runner(wanted), "does_dock", True):
        return wanted
    return next((name for name in REAL_RUNNERS if name in names
                 and getattr(jobs.runner(name), "does_dock", False)), "mock")


def dock_options(tables=None) -> dict:
    """What docking can be asked for, served rather than duplicated."""
    return dock_describe_options(tables)


def design_options() -> dict:
    """What this build can be asked for -- protocols, settings, checkpoints.

    Served rather than duplicated in the browser: the table lives in
    colab_worker.py beside the command builder that reads it, so the panel and
    the command line cannot drift apart.
    """
    return describe_options()


def estimate_residues(volume_cubic_angstrom: float) -> int:
    """Same conversion the viewer uses, kept here so a runner can check it."""
    return max(4, int(math.ceil(volume_cubic_angstrom / 133.0)))
