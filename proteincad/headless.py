"""The viewer's core, called from Python.

`tools/agent_core.mjs` runs `web/src/core/`, `web/src/io/` and `web/src/design/`
in node. This is the Python side of that pipe: one function per action, each
returning plain dicts, so the rest of the server never deals with a subprocess.

Why not a Python port? Because the crop, the contig builder and the selection
language are a thousand lines of geometry that the browser already has, tested
by `node tools/check.mjs`. A second implementation would be a second set of
answers to "which residues are near this site", and the two would drift the
first time either was fixed. docs/ai-agent.md calls this out as the gap that
gets underestimated; running the real thing is the cheap way across it.

The cost is a dependency on node for the structural half of the agent, which is
reported rather than assumed -- see `available()`. Everything else (research,
jobs, the GPU, scans) works without it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "agent_core.mjs"

# A structure of any size, a spec with a crop in it, and node's own startup.
# Generous: a 300k-atom assembly takes a few seconds to parse and nobody is
# waiting on it synchronously.
TIMEOUT = 180


class HeadlessError(RuntimeError):
    """The core refused the question, or could not be run at all. The message
    is written for a person; there is nothing broken to debug."""


def node_binary() -> str:
    """Which node to use. Configuration first, then whatever is on PATH."""
    asked = os.environ.get("PROTEINCAD_NODE", "").strip()
    if asked:
        return asked
    return shutil.which("node") or shutil.which("nodejs") or ""


def available() -> tuple[bool, str]:
    """Can the structural tools run here, and if not, what is missing?

    Shaped like `landscape.Scorer.available()` on purpose: a capability this
    build may or may not have is reported with its reason, so the panel can
    say why rather than offering something that fails when pressed.
    """
    if not SCRIPT.is_file():
        return False, f"{SCRIPT.relative_to(ROOT)} is missing from this checkout"
    binary = node_binary()
    if not binary:
        return False, ("node is not installed, so the agent cannot parse structures, crop "
                       "targets or build design specs. Install Node.js (nodejs.org) and "
                       "restart proteinCAD, or set PROTEINCAD_NODE to it.")
    return True, ""


def version() -> str:
    """Node's own version string, or empty if it will not run."""
    binary = node_binary()
    if not binary:
        return ""
    try:
        done = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def call(action: str, **request) -> dict:
    """Run one action and return its reply.

    Raises HeadlessError for a refusal, a crash or a timeout -- all three are
    things to tell somebody about rather than tracebacks.
    """
    ready, why = available()
    if not ready:
        raise HeadlessError(why)

    payload = json.dumps({"action": action, **request})
    try:
        done = subprocess.run(
            [node_binary(), str(SCRIPT)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired as error:
        raise HeadlessError(f"{action} took longer than {TIMEOUT}s and was stopped") from error
    except OSError as error:
        raise HeadlessError(f"could not run node: {error}") from error

    try:
        reply = json.loads(done.stdout or "{}")
    except json.JSONDecodeError as error:
        detail = (done.stderr or done.stdout or "").strip()[:400]
        raise HeadlessError(
            f"the viewer core returned something unreadable{': ' + detail if detail else ''}"
        ) from error

    if isinstance(reply, dict) and reply.get("error"):
        raise HeadlessError(reply["error"])
    if done.returncode != 0:
        raise HeadlessError(f"the viewer core exited {done.returncode}")
    return reply


# -------------------------------------------------------------------- actions


def summary(text: str, name: str = "structure.pdb") -> dict:
    """Chains, ligands, sequences and secondary structure fractions."""
    return call("summary", structure={"text": text, "name": name})


def select(text: str, site, name: str = "structure.pdb") -> dict:
    """Resolve a selection expression or a list of residue labels."""
    return call("select", structure={"text": text, "name": name}, site=site)


def spec(text: str, *, name: str = "structure.pdb", engine: str = "rfdiffusion",
         mode: str = "binder", site=None, label: str = "", settings: dict | None = None) -> dict:
    """Build a design spec exactly as the Design panel would.

    `text` may be empty, for the protocols that design from nothing -- an
    unconditional monomer, or a symmetric assembly sampled from scratch. The
    core refuses the combination that does not make sense (no structure for a
    protocol that needs one) with a message naming the ones that do.
    """
    structure = {"text": text, "name": name} if text else None
    return call("spec", structure=structure, engine=engine, mode=mode,
                site=site, label=label or name, settings=settings or {})


def assembly(text: str, *, name: str = "structure.pdb", rotor=None, axle=None,
             axis=None) -> dict:
    """Which chains turn against which, and about what axis."""
    return call("assembly", structure={"text": text, "name": name},
                rotor=rotor, axle=axle, axis=axis)


def components(text: str, *, rotor, axle, name: str = "structure.pdb") -> dict:
    """The two parts as one PDB file, ready to scan."""
    return call("components", structure={"text": text, "name": name}, rotor=rotor, axle=axle)


def symmetry(text: str, *, name: str = "structure.pdb", chains=None) -> dict:
    """The symmetry axis of one part, measured on its own."""
    return call("symmetry", structure={"text": text, "name": name}, chains=chains)


def pore(text: str, *, name: str = "structure.pdb", chains=None, slab: float = 2.0,
         axis=None) -> dict:
    """The clear radius down the axis, slab by slab."""
    return call("pore", structure={"text": text, "name": name}, chains=chains,
                slab=slab, axis=axis)


def geometry(text: str, *, name: str = "structure.pdb", chains=None, site=None,
             axis=None, axis_chains=None, limit: int = 400) -> dict:
    """Where each residue sits about the axis: out, round and along."""
    return call("geometry", structure={"text": text, "name": name}, chains=chains,
                site=site, axis=axis, axis_chains=axis_chains, limit=limit)


def fit(text: str, *, move, name: str = "structure.pdb", radius=None, turn=None,
        rise=None, axis=None, keep: int = 5, require=None) -> dict:
    """Sweep where a part can sit about the axis, and score every arrangement.

    `require` is the caller's own criteria -- a distance that has to hold, a
    contact that has to be made -- applied to every arrangement in the sweep
    rather than to the shortlist the ranking happens to return.
    """
    return call("fit", structure={"text": text, "name": name}, move=move,
                radius=radius, turn=turn, rise=rise, axis=axis, keep=keep,
                require=require)


def modes(text: str, *, name: str = "structure.pdb", chains=None, count: int = 6,
          moving=None, axis=None, cutoff=None, iterations=None, parts=None,
          hinge=None) -> dict:
    """The cheapest motions, and what a motion you name costs.

    `parts` is a list of selections reported the way `per_chain` is, for the
    parts that are not chains. `hinge` is `{fixed, moving, pivot}` (and
    optionally `axis`, `share`): two lobes of one chain and the place they turn
    about, each a selection on the chain as it is.
    """
    return call("modes", structure={"text": text, "name": name}, chains=chains,
                modes=count, moving=moving, axis=axis, cutoff=cutoff,
                iterations=iterations, parts=parts, hinge=hinge)


def segment_stability(text: str, *, name: str = "structure.pdb", chain=None, segment=None,
                      max_open=None, max_units=None, partitions=None,
                      residual_limit=None) -> dict:
    """dG_open along one chain, and for a segment of it named as a lid.

    Nothing is defaulted, coerced or range-checked here. The core owns every
    refusal -- the residual that says the truncation failed, the segment that
    is too short, the chain that is not there -- because a limit applied on
    this side would be a refusal the Python agent makes and the browser agent
    does not, over the same request.
    """
    request: dict = {}
    for key, value in (("chain", chain), ("segment", segment), ("max_open", max_open),
                       ("max_units", max_units), ("partitions", partitions),
                       ("residual_limit", residual_limit)):
        if value not in (None, ""):
            request[key] = value
    return call("segment_stability", structure={"text": text, "name": name}, **request)


def architecture(text: str, *, split, against=None, name: str = "structure.pdb") -> dict:
    """Are two parts of one structure separate lobes, or one interdigitated body?"""
    return call("measure", structure={"text": text, "name": name}, split=split,
                against=against)["architecture"]


def compare_states(closed_text: str, open_text: str, *, hold_still=None,
                   closed_name: str = "closed.pdb", open_name: str = "open.pdb") -> dict:
    """What moved between two states, superposed on the part that holds still."""
    return call("compare_states",
                closed={"text": closed_text, "name": closed_name},
                open={"text": open_text, "name": open_name},
                hold_still=hold_still)


def metal_site(text: str, *, ion: str, across=None, cutoff=None,
               name: str = "structure.pdb") -> dict:
    """An ion's coordination shell: who donates, how well, and from which side."""
    request = {"ion": ion}
    if across not in (None, ""):
        request["across"] = across
    if cutoff not in (None, ""):
        request["cutoff"] = cutoff
    return call("metal_site", structure={"text": text, "name": name}, **request)


def place_ion(text: str, *, ion: str, at=None, position=None,
              name: str = "structure.pdb") -> dict:
    """Write one ion into a structure, at a centroid or at coordinates.

    `at` is a selection whose centroid the ion goes to and `position` is an
    explicit [x, y, z]; the core refuses both at once and refuses a placement
    that clashes, naming the atoms it is too close to.
    """
    request: dict = {"ion": ion}
    if at not in (None, ""):
        request["at"] = at
    if position not in (None, ""):
        request["position"] = position
    return call("place_ion", structure={"text": text, "name": name}, **request)


def switch_evidence(states: list, predictions: list, *, decoys=None,
                    hold_still=None) -> dict:
    """Does one sequence reach both states, each under the condition meant to select it?

    `states` and `predictions` carry their coordinates already: each is a dict
    with a `structure` of `{text, name}`, because the caller is the one that
    knows how to read a workspace file and this module does not.
    """
    request = {"states": states, "predictions": predictions}
    if decoys:
        request["decoys"] = decoys
    if hold_still:
        request["hold_still"] = hold_still
    return call("switch_evidence", **request)


def stereochemistry(text: str, *, interface=None, backends=None, name: str = "structure.pdb",
                   **thresholds) -> dict:
    """Strain, van der Waals overlaps and buried unsatisfied polars.

    `backends` is filled in on the Python side -- whether `probe` and PyRosetta
    can be asked, and what they answered -- and passed through because the core
    cannot run either of them and must not guess at their state. With nothing
    passed, the core says the backends were not asked here, which is the honest
    answer in the browser.
    """
    request: dict = {}
    if interface not in (None, ""):
        request["interface"] = interface
    if backends:
        request["backends"] = backends
    for key, value in thresholds.items():
        if value not in (None, ""):
            request[key] = value
    return call("stereochemistry", structure={"text": text, "name": name}, **request)


def coupling_plan(states: list, predictions: list, *, ion: str, across=None,
                  hold_still=None, r0=None, reach=None, kd_tolerance_fold=None,
                  label_sites=None, cutoff=None, shell_clearance=None, buried_sasa=None,
                  min_samples=None, limit=None) -> dict:
    """How a designed ion-gated hinge would be tested with binding and motion coupled.

    `states` and `predictions` carry their coordinates already, as
    `switch_evidence` takes them. Nothing here is defaulted or checked: `r0`,
    `reach` and `kd_tolerance_fold` are required with no default and `across`
    and `hold_still` are required too, and the core is what refuses each of
    them by name. Validating any of it here would give the Python agent a
    refusal the browser agent does not make, over the same request.
    """
    request = {"states": states, "predictions": predictions, "ion": ion}
    for key, value in (("across", across), ("hold_still", hold_still), ("r0", r0),
                       ("reach", reach), ("kd_tolerance_fold", kd_tolerance_fold),
                       ("label_sites", label_sites), ("cutoff", cutoff),
                       ("shell_clearance", shell_clearance), ("buried_sasa", buried_sasa),
                       ("min_samples", min_samples), ("limit", limit)):
        if value not in (None, ""):
            request[key] = value
    return call("coupling_plan", **request)


def competition(closed_text: str, *, core, latch, closed_name: str = "closed.pdb",
                open_text: str = "", open_name: str = "open.pdb", key=None,
                cutoff=None, skip_adjacent=None, modes: int = 4) -> dict:
    """Two things competing for one site: does the second displace the first?"""
    request = {
        "closed": {"text": closed_text, "name": closed_name},
        "core": core, "latch": latch, "modes": modes,
    }
    if open_text:
        request["open"] = {"text": open_text, "name": open_name}
        request["key"] = key
    if cutoff is not None:
        request["cutoff"] = cutoff
    if skip_adjacent is not None:
        request["skip_adjacent"] = skip_adjacent
    return call("compete", **request)


def interface(text: str, *, between, and_, name: str = "structure.pdb",
              cutoff: float = 4.5, skip_adjacent=None) -> dict:
    """What two parts do to each other, as numbers."""
    request = {"structure": {"text": text, "name": name},
               "between": between, "and": and_, "cutoff": cutoff}
    if skip_adjacent is not None:
        request["skip_adjacent"] = skip_adjacent
    return call("interface", **request)


def soften_interface(text: str, *, segment, base, name: str = "structure.pdb",
                     ligand=None, truncate=None, truncate_from=None, cutoff=None,
                     skip_adjacent=None, ligand_shell=None,
                     allow_cut_into_ligand_shell=None, min_buried_side_chain=None,
                     limit=None) -> dict:
    """A ranked series for how hard a mobile segment is stuck to its base.

    Nothing is defaulted or validated here. Every default and every refusal
    belongs to the core, because the browser agent calls the same action
    directly: a check made on this side would give the Python agent a refusal
    the page does not make, over the same request. `coupling_plan` above is
    arranged the same way and for the same reason.
    """
    request: dict = {"structure": {"text": text, "name": name},
                     "segment": segment, "base": base}
    for key, value in (("ligand", ligand), ("truncate", truncate),
                       ("truncate_from", truncate_from), ("cutoff", cutoff),
                       ("skip_adjacent", skip_adjacent), ("ligand_shell", ligand_shell),
                       ("allow_cut_into_ligand_shell", allow_cut_into_ligand_shell),
                       ("min_buried_side_chain", min_buried_side_chain), ("limit", limit)):
        # `False` is a value here -- it is what `allow_cut_into_ligand_shell`
        # usually is -- so only absence is dropped.
        if value is not None and value != "":
            request[key] = value
    return call("soften_interface", **request)


def merge(parts: list) -> dict:
    """Several structures into one frame, each placed where it is told."""
    return call("merge", parts=parts)


def link_lobes(lobes: list, *, length=None, insert_after=None,
               allow_cut_in_structure=None) -> dict:
    """Two lobes as one chain with room for a linker, and whether the linker can reach.

    `insert_after` puts the second lobe INTO the first after that residue, with a
    linker at each end, instead of after its C terminus. Absent, nothing changes.
    """
    return call("link_lobes", lobes=lobes, length=length, insert_after=insert_after,
                allow_cut_in_structure=allow_cut_in_structure)


# --------------------------------------------- known conformational shifts
#
# The geometry of these three lives in `web/src/agent/core.js` and is NOT
# ported here. `web/src/core/modes.js` says why in its own header and it holds
# for every module under core/: a second implementation would be a second set
# of answers to "how far did the lid turn", and the two would drift the first
# time either was fixed. So the sequence alignment, the domain finding and the
# screw path run in node, once, for both agents.
#
# What the core cannot do is reach the network, so the curated table and the
# RCSB sequence search arrive already answered -- the same arrangement
# `stereochemistry` uses for the backends it cannot run.


def other_states(*, pdb_id: str = "", known=None, searched=None, search=None) -> dict:
    """What else this protein has been caught in: the curated table, then the PDB.

    `known` is the parsed `web/data/known-states.json`, read off disk by the
    caller; `searched` is the RCSB sequence search's rows, in the shape
    `web/src/io/partners.js` returns them; `search` says what happened to that
    search ('done', 'not asked', or the sentence that explains why not).
    """
    request: dict = {"id": pdb_id}
    if known is not None:
        request["known"] = known
    if searched is not None:
        request["searched"] = searched
    if search:
        request["search"] = search
    return call("other_states", **request)


def conformational_shift(from_text: str, to_text: str, *, from_name: str = "from.pdb",
                         to_name: str = "to.pdb", hold_still=None, chains=None,
                         pair_by=None, domains=None) -> dict:
    """Two states of one protein: how they paired, what moved, and how good the path is."""
    request: dict = {"from": {"text": from_text, "name": from_name},
                     "to": {"text": to_text, "name": to_name}}
    for key, value in (("hold_still", hold_still), ("chains", chains),
                       ("pair_by", pair_by), ("domains", domains)):
        if value not in (None, ""):
            request[key] = value
    return call("conformational_shift", **request)


def shift_frame(from_text: str, to_text: str, *, fraction: float, from_name: str = "from.pdb",
                to_name: str = "to.pdb", hold_still=None, chains=None, pair_by=None,
                method=None, domains=None) -> dict:
    """One intermediate frame of the path, as a structure file's text."""
    request: dict = {"from": {"text": from_text, "name": from_name},
                     "to": {"text": to_text, "name": to_name},
                     "fraction": fraction}
    for key, value in (("hold_still", hold_still), ("chains", chains),
                       ("pair_by", pair_by), ("method", method), ("domains", domains)):
        if value not in (None, ""):
            request[key] = value
    return call("shift_frame", **request)


def ensemble_summary(samples: list, *, reference=None, control=None, control_reference=None,
                     control_is: str = "", cluster_rmsd=None, near_rmsd=None) -> dict:
    """A sampled ensemble: its spread, its clusters, the distance to a reference.

    `samples` is a list of `{"name", "text"}`; a single entry whose text holds
    MODEL records is read as the whole ensemble, which is what one BioEmu run
    comes back as. `control` is the same for the run that should NOT hold a
    shape, and without it the reply says that nothing has been shown. See
    docs/bioemu2.md.
    """
    def structures(given) -> list:
        return [{"name": entry.get("name") or f"sample-{index + 1}",
                 "structure": {"text": entry.get("text") or "",
                               "name": entry.get("name") or f"sample-{index + 1}.pdb"}}
                for index, entry in enumerate(given or []) if isinstance(entry, dict)]

    request: dict = {"samples": structures(samples)}
    if control:
        request["control"] = structures(control)
    for key, value in (("reference", reference), ("control_reference", control_reference)):
        if isinstance(value, dict) and value.get("text"):
            request[key] = {"name": value.get("name") or key,
                            "structure": {"text": value["text"], "name": value.get("name") or key}}
            if value.get("what"):
                request[key]["what"] = value["what"]
    for key, value in (("control_is", control_is), ("cluster_rmsd", cluster_rmsd),
                       ("near_rmsd", near_rmsd)):
        if value not in (None, ""):
            request[key] = value
    return call("ensemble_summary", **request)
