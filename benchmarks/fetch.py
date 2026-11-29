#!/usr/bin/env python3
"""Resolve every structure the manifest names, and build the controls.

    python3 benchmarks/fetch.py                 # fetch and verify everything
    python3 benchmarks/fetch.py --inspect 8ZZ0  # what is in an assembly
    python3 benchmarks/fetch.py --force         # re-download

THE BIOLOGICAL ASSEMBLY, NOT THE ASYMMETRIC UNIT. This is the whole reason the
file exists. Nothing in proteinCAD applies `pdbx_struct_assembly` operators: it
reads the coordinates it is given. So a C3 ring deposited as a single subunit in
the asymmetric unit arrives as one chain, `split` finds it, `detect_axis` finds
no symmetry to measure, the scan runs, and a curve comes out -- of a monomer
being turned against an axle it never touches. No error anywhere.

So every structure is fetched as `<id>-assembly<n>.cif`, which RCSB expands for
us, and the chain inventory of what arrived is checked against the manifest
before anything is scanned. RCSB names the copies it generates by suffixing the
author chain id: a C4 ring from a one-chain asymmetric unit arrives as chains
A, A-2, A-3, A-4. Those suffixed names are what the manifest has to use, which
is what `--inspect` is for.

Controls are built here too, because a control has no accession to download: it
is two real components placed co-axially by a stated rule. Both rules are
mechanical and neither is fitted to anything -- see `_align` and the two
builders below.
"""

from __future__ import annotations

import json
import math
import sys
import urllib.error
import urllib.request
from pathlib import Path

from common import (CACHE, ManifestError, check_entry, load_manifest,
                    structure_path)

from proteincad import landscape as L
from proteincad.structure import parse

ASSEMBLY_URL = "https://files.rcsb.org/download/{id}-assembly{n}.cif"
TIMEOUT = 120
AGENT = "proteinCAD-benchmark/1.0"


def download(pdb_id: str, assembly: str = "1") -> str:
    url = ASSEMBLY_URL.format(id=pdb_id.upper(), n=assembly)
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        raise ManifestError(
            f"{pdb_id} assembly {assembly}: RCSB returned {error.code}. A 404 here "
            "usually means that assembly number does not exist -- check the entry page"
        ) from error


def inventory(text: str) -> dict:
    """Chain id -> (atoms, residues, the first residue name), for a report."""
    parsed = parse(text)
    out: dict = {}
    for residue in parsed.residues:
        atoms, count, first = out.get(residue.chain, (0, 0, residue.name))
        out[residue.chain] = (atoms + residue.end - residue.start + 1, count + 1, first)
    return out


# ------------------------------------------------------------ writing one out


def write_cif(name: str, parts: list[tuple[str, list]], path: Path) -> None:
    """Write selected atoms as a minimal mmCIF.

    mmCIF rather than PDB because an assembly's chain ids do not fit in PDB's
    single column: `A-2` is three characters and would be silently truncated to
    `A`, merging a ring's subunits into one chain.

    `parts` is (chain id, rows), each row (atom name, residue name, residue
    number, element, point).
    """
    lines = [f"data_{name}", "#", "loop_",
             "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol",
             "_atom_site.auth_atom_id", "_atom_site.auth_comp_id",
             "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
             "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
             "_atom_site.pdbx_PDB_model_num"]
    serial = 0
    for chain, rows in parts:
        for atom, residue, seq, element, point in rows:
            serial += 1
            lines.append(
                f"ATOM {serial} {element or 'C'} {atom} {residue} {chain} {seq} "
                f"{point[0]:.3f} {point[1]:.3f} {point[2]:.3f} 1")
    lines.append("#")
    path.write_text("\n".join(lines) + "\n")


def rows_for(parsed, chains: list[str]) -> list[tuple[str, list]]:
    """The atoms of the named chains, in file order, grouped by chain."""
    wanted = set(chains)
    out: dict = {}
    for residue in parsed.residues:
        if residue.chain not in wanted or residue.kind == "water":
            continue
        for index in range(residue.start, residue.end + 1):
            element = (parsed.elements[index] or "C").strip()
            if element.upper() in ("H", "D"):
                continue
            out.setdefault(residue.chain, []).append(
                (parsed.atom_names[index] or "CA", residue.name, residue.seq,
                 element, parsed.coords[index]))
    missing = wanted - set(out)
    if missing:
        raise ManifestError(f"no atoms in chains {', '.join(sorted(missing))}")
    return [(chain, out[chain]) for chain in chains if chain in out]


# ------------------------------------------------------------- control building
#
# Two rules, both stated in the manifest per control, both mechanical.
#
#   ring-substitution   keep a real axle exactly where it was deposited and put
#                       a ring of the same annotated fold, from an unrelated
#                       complex, where the real ring was.
#   coaxial-unrelated   a ring from one complex and an axle from another,
#                       placed on a common axis.
#
# Nothing here is optimised. The foreign part is moved by the one rigid
# transform that puts its own axis on the target axis and its centroid on the
# target centroid, and wherever that leaves it is where it is scanned. There is
# no docking step, no clash relief and no search -- a control that lands badly
# is a control that lands badly, and the manifest's selection rule (see
# REPORT.md) is the only place a choice is made.


def _align(source_axis, source_point, target_axis, target_point):
    """The rigid transform taking one axis/centroid onto another.

    Returns (matrix, shift) to be applied as `matrix @ (p - source_point) +
    target_point`. The rotation about the axis itself is unconstrained -- any
    choice is as good as any other, because the scan sweeps exactly that
    freedom -- so the minimal rotation is used.
    """
    source = L._unit(tuple(source_axis))
    target = L._unit(tuple(target_axis))
    dot = max(-1.0, min(1.0, L._dot(source, target)))
    if dot > 1 - 1e-9:
        matrix = [[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]]
    elif dot < -1 + 1e-9:
        # Antiparallel: a half turn about any perpendicular.
        pick = (1.0, 0.0, 0.0) if abs(source[0]) < 0.9 else (0.0, 1.0, 0.0)
        matrix = L.rotation_about(L._unit(L._cross(source, pick)), 180.0)
    else:
        matrix = L.rotation_about(L._unit(L._cross(source, target)),
                                  math.degrees(math.acos(dot)))
    return matrix, tuple(source_point), tuple(target_point)


def _moved(rows, transform):
    matrix, origin, destination = transform
    out = []
    for atom, residue, seq, element, point in rows:
        local = L._sub(point, origin)
        turned = L.apply(matrix, local)
        out.append((atom, residue, seq, element,
                    (turned[0] + destination[0], turned[1] + destination[1],
                     turned[2] + destination[2])))
    return out


def _component(parsed, chains: list[str], name: str) -> L.Component:
    """One component on its own.

    `landscape.split` cannot do this: it builds a rotor and an axle together
    and refuses when either is empty, which is right for a scan and wrong for
    a control, where each part is loaded from a different file. The filtering
    matches `split` -- heavy atoms, no water -- because the component built
    here is measured with the same functions.
    """
    component = L.Component(name, list(chains))
    for chain, rows in rows_for(parsed, chains):
        for atom, residue, seq, element, point in rows:
            component.coords.append(point)
            component.radii.append(L._radius(element))
            component.by_chain.setdefault(chain, {})[(seq, residue, atom)] = point
    if not component.count:
        raise ManifestError(f"the {name} has no heavy atoms in {', '.join(chains)}")
    return component


def _axis_of(component: L.Component, what: str):
    """A component's own axis: its symmetry axis, or its long axis if it has
    none. Used only to place a control's parts, never to decide a fold."""
    found = L.component_axis(component)
    if found:
        return found[0], found[1]
    if len(component.chains) > 1:
        raise ManifestError(
            f"the {what} has {len(component.chains)} chains but no measurable symmetry "
            "axis, so there is no defined way to place it")
    return L.inertia_axis(component)


def fit_report(ring: L.Component, axle: L.Component, axis, point) -> dict:
    """Does the axle fit down the ring's bore?

    Reported rather than acted on. A control whose axle is fatter than the
    ring's pore clashes at every angle of the turn, and its landscape is a
    steric wall rather than a set of wells -- which is a true fact about that
    pair but tells you nothing about the scorer. Printing the two radii makes
    that visible at build time instead of leaving it to be inferred from a
    clash-free fraction of zero.
    """
    direction = L._unit(tuple(axis))
    base = tuple(point)

    def radii(component):
        out = []
        for atom in component.coords:
            offset = L._sub(atom, base)
            along = L._dot(offset, direction)
            perpendicular = [offset[i] - along * direction[i] for i in range(3)]
            out.append(L._norm(perpendicular))
        return out

    ring_radii = sorted(radii(ring))
    axle_radii = sorted(radii(axle))
    # The bore is the inner surface of the ring: the smallest few per cent of
    # the radii, not the single smallest atom, which is noise.
    bore = ring_radii[max(0, int(0.02 * len(ring_radii)))]
    shaft = axle_radii[min(len(axle_radii) - 1, int(0.98 * len(axle_radii)))]
    return {"ring_bore_radius": round(bore, 2), "axle_radius": round(shaft, 2),
            "fits": bore - shaft > 0.0,
            "clearance": round(bore - shaft, 2)}


def build_control(entry: dict, cache: dict) -> dict:
    """Make one control's coordinates out of real parts."""
    recipe = entry.get("built_from") or {}
    rule = entry.get("control_rule")
    needed = {"ring-substitution": ("host_pdb", "host_axle_chains", "host_ring_chains",
                                    "ring_pdb", "ring_chains"),
              "coaxial-unrelated": ("ring_pdb", "ring_chains", "axle_pdb", "axle_chains")}
    if rule not in needed:
        raise ManifestError(f"no control rule called {rule!r}")
    for key in needed[rule]:
        if not recipe.get(key):
            raise ManifestError(f"a {rule} control needs built_from.{key}")

    def load(pdb_id, assembly="1"):
        if pdb_id not in cache:
            path = CACHE / f"source-{str(pdb_id).lower()}-{assembly}.cif"
            if not path.is_file():
                path.write_text(download(str(pdb_id), str(assembly)))
            cache[pdb_id] = parse(path.read_text())
        return cache[pdb_id]

    ring_source = load(recipe["ring_pdb"], recipe.get("ring_assembly", "1"))
    ring_chains = list(recipe["ring_chains"])
    ring_rows = rows_for(ring_source, ring_chains)
    ring_component = _component(ring_source, ring_chains, "substituted ring")
    ring_axis, ring_point = _axis_of(ring_component, "substituted ring")

    if rule == "ring-substitution":
        host = load(recipe["host_pdb"], recipe.get("host_assembly", "1"))
        host_ring, host_axle = L.split(host, list(recipe["host_ring_chains"]),
                                       list(recipe["host_axle_chains"]))
        target_axis, _ = _axis_of(host_ring, "host ring")
        transform = _align(ring_axis, ring_component.centre,
                           target_axis, host_ring.centre)
        axle_rows = rows_for(host, list(recipe["host_axle_chains"]))
    else:
        axle_source = load(recipe["axle_pdb"], recipe.get("axle_assembly", "1"))
        axle_chains = list(recipe["axle_chains"])
        axle_component = _component(axle_source, axle_chains, "axle")
        axle_axis, _ = _axis_of(axle_component, "axle")
        # The ring stays put and the axle is brought onto its axis.
        transform = None
        moved = _align(axle_axis, axle_component.centre, ring_axis, ring_component.centre)
        axle_rows = [(chain, _moved(rows, moved))
                     for chain, rows in rows_for(axle_source, axle_chains)]

    if rule == "ring-substitution":
        ring_rows = [(chain, _moved(rows, transform)) for chain, rows in ring_rows]

    # Chain names are rewritten so the two sources cannot collide, and so the
    # manifest's rotor_chains/axle_chains mean something stable.
    parts = []
    for index, (_, rows) in enumerate(ring_rows):
        parts.append((f"R{index + 1}", rows))
    for index, (_, rows) in enumerate(axle_rows):
        parts.append((f"X{index + 1}", rows))
    write_cif(entry["id"], parts, structure_path(entry))

    # The built file, read back and measured, so the number describes what was
    # written rather than what was intended.
    built = parse(structure_path(entry).read_text())
    ring_built = _component(built, [f"R{i + 1}" for i in range(len(ring_rows))], "ring")
    axle_built = _component(built, [f"X{i + 1}" for i in range(len(axle_rows))], "axle")
    measured = L.component_axis(ring_built)
    axis_direction, axis_point = (measured[0], measured[1]) if measured \
        else L.inertia_axis(ring_built)
    return fit_report(ring_built, axle_built, axis_direction, axis_point)


# ------------------------------------------------------------------- the run


def verify(entry: dict, text: str) -> list[str]:
    """Is what arrived what the manifest says it is?"""
    problems = []
    present = inventory(text)
    rotor = list(entry.get("rotor_chains") or [])
    axle = list(entry.get("axle_chains") or [])
    for side, chains in (("rotor", rotor), ("axle", axle)):
        missing = [c for c in chains if c not in present]
        if missing:
            problems.append(
                f"the {side} names chains that are not in the assembly: "
                f"{', '.join(missing)}. It has: {', '.join(sorted(present))}")
    # The count the manifest expects, asserted rather than trusted -- this is
    # the check that catches an asymmetric unit arriving in place of a ring.
    expected = entry.get("expect_chains")
    if expected and len(present) != int(expected):
        problems.append(f"the assembly has {len(present)} chains, not the "
                        f"{expected} the manifest expects")
    if entry.get("class") == "positive" and len(rotor) < 2:
        problems.append(f"a positive's rotor has {len(rotor)} chain(s); a ring that "
                        "arrived as one subunit is the failure this check is for")
    return problems


def main(argv: list[str]) -> int:
    if "--inspect" in argv:
        pdb_id = argv[argv.index("--inspect") + 1]
        assembly = argv[argv.index("--assembly") + 1] if "--assembly" in argv else "1"
        text = download(pdb_id, assembly)
        print(f"{pdb_id.upper()} assembly {assembly}: "
              f"{len(text.encode()) / 1e6:.1f} MB")
        total = 0
        for chain, (atoms, residues, first) in sorted(inventory(text).items()):
            print(f"  {chain:>6}  {atoms:>7} atoms  {residues:>5} residues  first {first}")
            total += atoms
        print(f"  {'total':>6}  {total:>7} atoms")
        return 0

    force = "--force" in argv
    entries = load_manifest()
    print(f"{len(entries)} entries in the manifest\n")
    failed = 0
    cache: dict = {}
    for entry in entries:
        name = entry.get("id", "(no id)")
        problems = check_entry(entry)
        if problems:
            print(f"  ✗ {name}: {'; '.join(problems)}")
            failed += 1
            continue
        path = structure_path(entry)
        try:
            if entry["class"] == "control":
                fit_file = CACHE / f"{entry['id']}.fit.json"
                if force or not path.is_file():
                    fit = build_control(entry, cache)
                    # Kept beside the coordinates so the number travels with
                    # the benchmark instead of living only in this console.
                    fit_file.write_text(json.dumps(fit, indent=2))
                else:
                    fit = json.loads(fit_file.read_text()) if fit_file.is_file() else None
                note = "built" if fit is None else (
                    f"built, bore {fit['ring_bore_radius']} vs shaft {fit['axle_radius']} A"
                    + ("" if fit["fits"] else " — NO CLEARANCE"))
            else:
                if force or not path.is_file():
                    path.write_text(download(entry["pdb_id"],
                                             str(entry.get("assembly_id", "1"))))
                note = f"{entry['pdb_id']} assembly {entry.get('assembly_id', 1)}"
            trouble = verify(entry, path.read_text())
        except (ManifestError, L.LandscapeError, ValueError) as error:
            print(f"  ✗ {name}: {error}")
            failed += 1
            continue
        if trouble:
            print(f"  ✗ {name}: {'; '.join(trouble)}")
            failed += 1
            continue
        chains = len(inventory(path.read_text()))
        print(f"  ✓ {name:<28} {note:<26} {chains:>3} chains, "
              f"{path.stat().st_size / 1e6:.1f} MB")
    print(f"\n{len(entries) - failed} ready, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
