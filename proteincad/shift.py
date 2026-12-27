"""What moved between a wild-type prediction and a mutant prediction, and whether
it is more than the predictor's own sampling noise.

This mirrors `web/src/core/shift.js`: the same algorithm, the same conventions,
the same keys and the same numbers (`tools/check_shift.py` runs both on the same
files and asks for agreement to 1e-3 Angstrom). Read the header of that file for
the argument; the short version is below.

Boltz-1 and ESMFold move very little for one substitution, and two predictions of
the *same* sequence differ from each other too. A mutant prediction set against
the crystal structure therefore measures the predictor's own error, and one mutant
sample against one wild-type sample cannot be told from noise. The honest
comparison is the mutant against a wild-type prediction made the same way,
superposed on what held still (found robustly, so that a loop that moved does not
drag the fit), with the spread between wild-type samples as the floor.

A shift in a prediction is not a change in stability, binding or function, and no
shift is not evidence that the substitution does nothing. The verdict says so
every time.

    from proteincad import shift
    result = shift.compare_mutant(
        {"baseline": [wt_1, wt_2], "mutant": [mut_1], "mutated": [{"chain": "A", "number": 45}]})

Structures may be PDB or mmCIF text, or `structure.Structure` objects. Insertion
codes are read from PDB text only (`structure.parse_pdb` does not keep them), so a
`Structure` built by `structure.parse` has none; use `read_structure` to keep them.
"""

from __future__ import annotations

import math

from .landscape import kabsch_rotation
from .structure import Structure, parse


class ShiftError(ValueError):
    """The comparison cannot be made, or would not mean anything. The message is
    written for a person."""


# Every convention in one place; echoed back in `thresholds`.
DEFAULTS = {
    "shell": 8.0,                       # A from the site's CB to a residue's CA: `local`
    "core_exclusion": 8.0,              # A around the site that is never in the core
    "core_cutoff_floor": 1.0,           # A: a CA this close to the fit is core whatever the rms
    "core_cutoff_k": 2.5,               # x the core's rms: how far out a CA may sit and stay
    "core_max_iterations": 50,
    "min_core": 6,                      # residues needed to fix a rotation at all
    "min_core_fraction": 0.3,           # of the candidates; fewer and there is no rigid core
    "min_paired": 8,
    "min_paired_fraction": 0.5,         # of the smaller structure; fewer and it is not comparable
    "min_run": 3,                       # a run of paired residues shorter than this, next to unpaired ones, is not trusted
    "noise_k": 2.0,                     # floor = k x spread x sqrt(1/n_base + 1/n_mutant)
    "noise_min": 0.5,                   # A: no floor is lower than this
    "uncalibrated_shift": 1.0,          # A: the line used for `moved` when there is no noise estimate
    "uncalibrated_sidechain_shift": 2.0,
    "scale_max": 3.0,                   # A: where the paint scale tops out (absolute, not normalised)
    "identical_shift": 0.05,            # A: under this the two are the same structure
}

LIMITS = ("a predicted shift is not a change in stability, binding or function; "
          "no shift is what most single substitutions give and none is not evidence of no effect; "
          "a shift beyond noise is a prediction to check, not a finding")

_BACKBONE = {"N", "CA", "C", "O", "OXT"}

# Atoms a side chain cannot tell apart by name: a flipped ring or carboxylate is
# the same structure, and scoring it as a 4 A move would be an artefact of the
# labels. Each group is swapped as a whole when that fits better.
_SYMMETRIC = {
    "ASP": [[("OD1", "OD2")]],
    "GLU": [[("OE1", "OE2")]],
    "PHE": [[("CD1", "CD2"), ("CE1", "CE2")]],
    "TYR": [[("CD1", "CD2"), ("CE1", "CE2")]],
    "LEU": [[("CD1", "CD2")]],
    "VAL": [[("CG1", "CG2")]],
    "ARG": [[("NH1", "NH2")]],
}


# ----------------------------------------------------------------- reading


def read_structure(text: str, name: str = "structure") -> Structure:
    """Parse PDB or mmCIF text and keep what `structure.parse` drops: the
    insertion code of each residue, as `.ins_codes` (PDB text only)."""
    structure = parse(text, name)
    codes = _pdb_insertions(text) if _is_pdb(text) else None
    structure.ins_codes = codes if codes is not None and len(codes) == len(structure.residues) else None
    return structure


def _is_pdb(text: str) -> bool:
    head = text[:4096]
    return not (head.lstrip().startswith("data_") or "_atom_site." in head)


def _pdb_insertions(text: str) -> list:
    """The insertion code of each residue, grouped exactly as `structure.parse_pdb` groups them."""
    out: list = []
    key = None
    model = 0
    for line in text.splitlines():
        record = line[:6]
        if record == "MODEL ":
            model += 1
            continue
        if model > 1:
            continue
        if record not in ("ATOM  ", "HETATM") or len(line) < 54:
            continue
        if line[16] not in (" ", "A", "1"):
            continue
        chain = line[20:22].strip() or "A"
        try:
            seq = int(line[22:26])
        except ValueError:
            seq = 0
        this = (chain, seq, line[26], line[17:20].strip())
        if this != key:
            key = this
            out.append(line[26].strip())
    return out


def _table(source, role: str) -> dict:
    """The protein residues of a structure with the heavy atoms of each, keyed
    the way they are paired. Hydrogens are left out: predictions mostly have none
    and crystals sometimes do, and a comparison that depends on which was fed in
    is not a comparison."""
    if isinstance(source, str):
        source = read_structure(source, role)
    if not isinstance(source, Structure):
        raise ShiftError(f"{role} is not a structure (give PDB or mmCIF text, or a parsed Structure)")
    codes = getattr(source, "ins_codes", None)
    entries = []
    by_key = {}
    without_ca = 0
    duplicates = 0
    for index, res in enumerate(source.residues):
        if res.kind != "protein":
            continue
        insertion = (codes[index] if codes else "").strip()
        atoms: dict = {}
        for a in range(res.start, res.end + 1):
            if source.elements[a].strip().upper() in ("H", "D", "T"):
                continue
            name = source.atom_names[a]
            if name not in atoms:
                atoms[name] = list(source.coords[a])
        if "CA" not in atoms:
            without_ca += 1
            continue
        key = f"{res.chain}|{res.seq}|{insertion}"
        if key in by_key:
            duplicates += 1
            continue
        entry = {"key": key, "chain": res.chain, "number": res.seq, "insertion": insertion,
                 "name": res.name, "index": index, "atoms": atoms,
                 "label": f"{res.chain}{res.seq}{insertion}"}
        by_key[key] = entry
        entries.append(entry)
    return {"role": role, "entries": entries, "by_key": by_key, "without_ca": without_ca,
            "duplicates": duplicates, "residue_count": len(source.residues),
            "name": getattr(source, "name", "")}


# -------------------------------------------------------------------- maths


def _dist(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _centroid(points) -> list:
    n = max(1, len(points))
    sx = sy = sz = 0.0
    for p in points:
        sx += p[0]
        sy += p[1]
        sz += p[2]
    return [sx / n, sy / n, sz / n]


def _median(values) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) >> 1
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _round(value, digits):
    """Round half up, as `Math.round` does, so both implementations print the same digits."""
    if value is None:
        return None
    scale = 10 ** digits
    return math.floor(value * scale + 0.5) / scale


def _fixed(value: float, digits: int) -> str:
    return f"{_round(value, digits):.{digits}f}"


def _apply(transform, p) -> list:
    matrix, from_centre, to_centre = transform["matrix"], transform["from_centre"], transform["to_centre"]
    px, py, pz = p[0] - from_centre[0], p[1] - from_centre[1], p[2] - from_centre[2]
    return [
        matrix[0][0] * px + matrix[0][1] * py + matrix[0][2] * pz + to_centre[0],
        matrix[1][0] * px + matrix[1][1] * py + matrix[1][2] * pz + to_centre[1],
        matrix[2][0] * px + matrix[2][1] * py + matrix[2][2] * pz + to_centre[2],
    ]


def _fit_on(moving, fixed, indices) -> dict:
    m = [moving[i] for i in indices]
    f = [fixed[i] for i in indices]
    matrix, angle, _ = kabsch_rotation(m, f)
    return {"matrix": matrix, "from_centre": _centroid(m), "to_centre": _centroid(f), "angle": angle}


_SEED_LENGTHS = (4, 8, 16, 32, 64)


def robust_superpose(moving, fixed, candidates, options=None) -> dict:
    """Superpose `moving` on `fixed` using only the points that agree.

    `candidates` are the indices allowed in the core. A first attempt that threw
    out the worse half and trimmed from there was wrong for a third of the
    residues moving together (a domain): the first, compromise fit puts residues
    of both kinds near it, the trimmed set is a mixture, and a cutoff proportional
    to its rms then keeps everything. So this is the search `tmScore` in morph.js
    makes, seeded the same way: fit short windows of consecutive candidates (a
    rigid domain is contiguous, so some window lies wholly inside the part that
    held still), grow each by refitting on what lies within `core_cutoff_floor` of
    it, and keep the seed that ends with the most residues in agreement. The plain
    fit on everything, trimmed to the better half, is the first seed. Only then
    does the cutoff relax, to `max(core_cutoff_floor, core_cutoff_k x rms)` of the
    winning set, until the set stops changing -- so a noisy but genuine core is not
    cut to the floor.
    """
    th = {**DEFAULTS, **(options or {})}
    candidates = list(candidates)

    def residual(transform):
        return [_dist(_apply(transform, moving[i]), fixed[i]) for i in candidates]

    seeds = [(candidates, True)]
    for length in _SEED_LENGTHS:
        if length > len(candidates):
            break
        stride = max(1, length >> 1)
        for at in range(0, len(candidates) - length + 1, stride):
            seeds.append((candidates[at:at + length], False))
    best = None
    for start, trimmed in seeds:
        current = start
        for step in range(10):
            d = residual(_fit_on(moving, fixed, current))
            cut = max(th["core_cutoff_floor"], _median(d)) if step == 0 and trimmed else th["core_cutoff_floor"]
            following = [i for i, value in zip(candidates, d) if value <= cut]
            if len(following) < th["min_core"] or following == current:
                break
            current = following
        if len(current) < th["min_core"]:
            continue
        transform = _fit_on(moving, fixed, current)
        rms = math.sqrt(sum(_dist(_apply(transform, moving[i]), fixed[i]) ** 2 for i in current) / len(current))
        if best is None or len(current) > len(best[0]) or (len(current) == len(best[0]) and rms < best[1]):
            best = (current, rms)
        if len(current) == len(candidates):
            break                           # nothing to beat
    if best is None:
        best = (list(candidates), 0.0)

    inliers = best[0]
    seen = {tuple(inliers)}
    converged = False
    iterations = 0
    cutoff = th["core_cutoff_floor"]
    for step in range(int(th["core_max_iterations"])):
        iterations = step + 1
        transform = _fit_on(moving, fixed, inliers)
        d = residual(transform)
        members = set(inliers)
        total = 0.0
        n = 0
        for i, value in zip(candidates, d):
            if i in members:
                total += value * value
                n += 1
        cutoff = max(th["core_cutoff_floor"], th["core_cutoff_k"] * math.sqrt(total / max(1, n)))
        following = [i for i, value in zip(candidates, d) if value <= cutoff]
        if len(following) < th["min_core"]:
            break
        if following == inliers:
            converged = True
            break
        key = tuple(following)
        if key in seen:
            break                           # a cycle between two sets: stop on the current one
        seen.add(key)
        inliers = following
    transform = _fit_on(moving, fixed, inliers)
    total = sum(_dist(_apply(transform, moving[i]), fixed[i]) ** 2 for i in inliers)
    return {"inliers": inliers, "transform": transform, "cutoff": cutoff, "iterations": iterations,
            "converged": converged, "seeds": len(seeds), "rms": math.sqrt(total / max(1, len(inliers)))}


# ------------------------------------------------------------------ pairing


def _pair_against(base: dict, other: dict, mutated_keys: set, min_run: int) -> dict:
    partner = {}
    missing = []
    mismatched = []
    for entry in base["entries"]:
        found = other["by_key"].get(entry["key"])
        if found is None:
            missing.append(entry["label"])
            continue
        if found["name"] != entry["name"] and entry["key"] not in mutated_keys:
            mismatched.append({"label": entry["label"], "baseline": entry["name"], "other": found["name"]})
            continue
        partner[entry["key"]] = found

    # A name can agree by chance. Inside a stretch whose numbering does not match, a
    # residue (or two) whose name happens to agree is paired with the wrong partner
    # and reports a large "motion". So a short run of paired residues that sits next
    # to dropped ones is not trusted either: it is dropped, and named.
    isolated = []
    segment: list = []

    def finish():
        i = 0
        while i < len(segment):
            if segment[i]["key"] not in partner:
                i += 1
                continue
            j = i
            while j + 1 < len(segment) and segment[j + 1]["key"] in partner:
                j += 1
            next_to_dropped = i > 0 or j < len(segment) - 1
            if next_to_dropped and j - i + 1 < min_run:
                isolated.extend(segment[i:j + 1])
            i = j + 1
        segment.clear()

    for entry in base["entries"]:
        if segment:
            last = segment[-1]
            if last["chain"] != entry["chain"] or entry["number"] - last["number"] > 1 \
                    or entry["number"] < last["number"]:
                finish()
        segment.append(entry)
    finish()
    for entry in isolated:
        del partner[entry["key"]]

    extra = [e["label"] for e in other["entries"] if e["key"] not in base["by_key"]]
    return {"partner": partner, "missing": missing, "mismatched": mismatched, "extra": extra,
            "isolated": [e["label"] for e in isolated]}


def _offset_hint(base: dict, other: dict) -> str:
    """Does the second numbering fit the first better with an offset? Said in words."""
    names = {f"{e['chain']}|{e['number']}": e["name"] for e in other["entries"] if not e["insertion"]}
    at_zero = sum(1 for e in base["entries"] if names.get(f"{e['chain']}|{e['number']}") == e["name"])
    best_offset, best_agree = 0, at_zero
    for offset in range(-60, 61):
        if not offset:
            continue
        agree = sum(1 for e in base["entries"]
                    if not e["insertion"] and names.get(f"{e['chain']}|{e['number'] + offset}") == e["name"])
        if agree > best_agree:
            best_offset, best_agree = offset, agree
    if best_offset and best_agree >= max(5, 0.5 * min(len(base["entries"]), len(other["entries"]))) \
            and best_agree > 2 * at_zero:
        sign = "+" if best_offset > 0 else ""
        return (f"the numbering looks shifted: {best_agree} residue names agree if the second "
                f"structure's numbers are taken {sign}{best_offset}, against {at_zero} as numbered")
    return ""


# -------------------------------------------------------------- side chains


def _align_symmetric(ref: dict, other: dict, residue_name: str) -> dict:
    """`other`'s atoms, with any symmetric group swapped that fits `ref` better."""
    groups = _SYMMETRIC.get(residue_name)
    if not groups:
        return other
    out = other
    for group in groups:
        names = [n for pair in group for n in pair]
        if not all(n in ref and n in out for n in names):
            continue
        straight = crossed = 0.0
        for a, b in group:
            straight += _dist(ref[a], out[a]) ** 2 + _dist(ref[b], out[b]) ** 2
            crossed += _dist(ref[a], out[b]) ** 2 + _dist(ref[b], out[a]) ** 2
        if crossed < straight:
            out = dict(out)
            for a, b in group:
                out[a] = other[b]
                out[b] = other[a]
    return out


def _sidechain_rms(atoms_a: dict, atoms_b: dict, residue_name: str) -> tuple:
    """Root-mean-square distance over the side-chain atoms both have: (rms or None, count)."""
    b = _align_symmetric(atoms_a, atoms_b, residue_name)
    names = [n for n in atoms_a if n not in _BACKBONE and n in b]
    if not names:
        return None, 0
    total = sum(_dist(atoms_a[n], b[n]) ** 2 for n in names)
    return math.sqrt(total / len(names)), len(names)


def _mean_atoms(members: list, residue_name: str) -> dict:
    """Per-atom mean of several atom maps, over the atoms every one of them has."""
    ref = members[0]
    if len(members) == 1:
        return ref
    aligned = [ref] + [_align_symmetric(ref, m, residue_name) for m in members[1:]]
    out = {}
    for name in ref:
        if not all(name in m for m in aligned):
            continue
        sx = sy = sz = 0.0
        for m in aligned:
            p = m[name]
            sx += p[0]
            sy += p[1]
            sz += p[2]
        n = len(aligned)
        out[name] = [sx / n, sy / n, sz / n]
    return out


def _spread_of(members: list, residue_name: str) -> tuple:
    """Spread of the baseline samples around their mean at one residue: the 3-D
    standard deviation of CA, and the pooled one over the side-chain atoms all
    samples have. (n - 1) in the denominator."""
    n = len(members)
    ref = members[0]
    aligned = [ref] + [_align_symmetric(ref, m, residue_name) for m in members[1:]]
    ca = [m["CA"] for m in aligned]
    mean = _centroid(ca)
    total = sum(_dist(p, mean) ** 2 for p in ca)
    ca_spread = math.sqrt(total / (n - 1))
    sc_sum = 0.0
    sc_atoms = 0
    for name in ref:
        if name in _BACKBONE or not all(name in m for m in aligned):
            continue
        points = [m[name] for m in aligned]
        centre = _centroid(points)
        for p in points:
            sc_sum += _dist(p, centre) ** 2
        sc_atoms += 1
    return ca_spread, (math.sqrt(sc_sum / (sc_atoms * (n - 1))) if sc_atoms else None)


# ------------------------------------------------------------- the answer


def _resolve_options(options) -> dict:
    th = dict(DEFAULTS)
    for key, value in (options or {}).items():
        if key not in DEFAULTS:
            raise ShiftError(f"unknown option `{key}`; the conventions are {', '.join(DEFAULTS)}")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ShiftError(f"option `{key}` must be a non-negative number, got {value!r}")
        th[key] = value
    return th


def _as_list(value, role: str) -> list:
    items = list(value) if isinstance(value, (list, tuple)) else ([value] if value else [])
    if not items:
        raise ShiftError(f"`{role}` needs at least one structure")
    return items


def _normalise_sites(mutated, base: dict) -> list:
    items = list(mutated) if isinstance(mutated, (list, tuple)) else ([mutated] if mutated else [])
    if not items:
        raise ShiftError("`mutated` names the residue(s) that changed, as {chain, number, insertion}: "
                         "without it nothing can be measured against the site and the name check has no exception")
    chains = {e["chain"] for e in base["entries"]}
    out = []
    for site in items:
        site = site if isinstance(site, dict) else {}
        chain = str(site.get("chain") if site.get("chain") is not None else "").strip()
        if not chain and len(chains) == 1:
            chain = next(iter(chains))
        number = site.get("number")
        if isinstance(number, str) and number.strip().lstrip("-").isdigit():
            number = int(number)
        if isinstance(number, float) and number.is_integer():
            number = int(number)
        if not chain or not isinstance(number, int) or isinstance(number, bool):
            raise ShiftError(f"a mutated site needs a chain and an integer number, got {site!r}")
        insertion = str(site.get("insertion") or "").strip()
        out.append({"chain": chain, "number": number, "insertion": insertion,
                    "key": f"{chain}|{number}|{insertion}", "label": f"{chain}{number}{insertion}"})
    return out


def compare_mutant(request: dict, options: dict | None = None) -> dict:
    """Compare the mutant prediction(s) to wild-type prediction(s) made the same way.

    `request` is `{"baseline": [structure...], "mutant": [structure...], "mutated":
    [{"chain", "number", "insertion"}], "reference": structure (optional)}`. The
    first of each list is taken as the best (top-ranked) sample. `options` are the
    conventions in `DEFAULTS`, by the same names.
    """
    th = _resolve_options(options)
    request = request or {}
    baseline_samples = _as_list(request.get("baseline"), "baseline")
    mutant_samples = _as_list(request.get("mutant"), "mutant")
    n_b, n_m = len(baseline_samples), len(mutant_samples)

    base_tables = [_table(s, f"baseline {i + 1}") for i, s in enumerate(baseline_samples)]
    mut_tables = [_table(s, f"mutant {i + 1}") for i, s in enumerate(mutant_samples)]
    base0 = base_tables[0]
    if len(base0["entries"]) < th["min_paired"]:
        raise ShiftError(f"baseline 1 has only {len(base0['entries'])} protein residues with a Cα")
    sites = _normalise_sites(request.get("mutated"), base0)
    site_keys = {s["key"] for s in sites}
    warnings: list = []

    # ---- the sites exist, and say what changed
    site_info = []
    for site in sites:
        wt = base0["by_key"].get(site["key"])
        if wt is None:
            raise ShiftError(f"the mutated site {site['label']} is not a protein residue of baseline 1: "
                             "check the chain and numbering (the mutant file is not at fault until this is right)")
        for t in base_tables[1:]:
            other = t["by_key"].get(site["key"])
            if other is None:
                raise ShiftError(f"the mutated site {site['label']} is missing from {t['role']}")
            if other["name"] != wt["name"]:
                raise ShiftError(f"{t['role']} has {other['name']} at {site['label']} but baseline 1 has "
                                 f"{wt['name']}: the wild-type samples must all be the same sequence")
        mutant_name = None
        for t in mut_tables:
            other = t["by_key"].get(site["key"])
            if other is None:
                raise ShiftError(f"the mutated site {site['label']} is missing from {t['role']}: it has "
                                 f"{len(t['entries'])} residues, so it is numbered differently or is not this protein")
            if mutant_name is None:
                mutant_name = other["name"]
            elif other["name"] != mutant_name:
                raise ShiftError(f"{t['role']} has {other['name']} at {site['label']} but mutant 1 has "
                                 f"{mutant_name}: the mutant samples must all be the same sequence")
        if mutant_name == wt["name"]:
            warnings.append(f"{site['label']} is {wt['name']} in both the baseline and the mutant: that is "
                            "not a substitution, so the mutant file may be the wild type")
        site_info.append({**site, "wild_type": wt["name"], "mutant": mutant_name,
                          "changed": mutant_name != wt["name"]})

    # ---- pair every other structure against baseline 1
    others = base_tables[1:] + mut_tables
    pairings = [{"table": t, **_pair_against(base0, t, site_keys, int(th["min_run"]))} for t in others]
    per_structure = []
    for p in pairings:
        paired_n = len(p["partner"])
        per_structure.append({"structure": p["table"]["role"], "residues": len(p["table"]["entries"]),
                              "paired": paired_n, "missing": len(p["missing"]),
                              "mismatched": len(p["mismatched"]), "isolated": len(p["isolated"])})
        smaller = min(len(base0["entries"]), len(p["table"]["entries"]))
        need = max(th["min_paired"], math.ceil(th["min_paired_fraction"] * smaller))
        if paired_n < need:
            hint = _offset_hint(base0, p["table"])
            tail = f" {hint[0].upper()}{hint[1:]}." if hint else ""
            raise ShiftError(f"not comparable: {p['table']['role']} pairs with baseline 1 on only {paired_n} of "
                             f"{len(base0['entries'])} residues by chain, number and name ({len(p['missing'])} are absent "
                             f"from it, {len(p['mismatched'])} have a different name; at least {need} are needed). "
                             f"This is \"not compared\", not \"no motion\".{tail}")

    paired = [e for e in base0["entries"] if all(e["key"] in p["partner"] for p in pairings)]
    paired_keys = {e["key"] for e in paired}
    for site in sites:
        if site["key"] not in paired_keys:
            raise ShiftError(f"the mutated site {site['label']} sits in a run of fewer than {int(th['min_run'])} paired "
                             "residues among ones that did not pair: the numbering around it does not match between "
                             "the structures, so nothing near it can be compared")
    dropped = [e for e in base0["entries"] if e["key"] not in paired_keys]
    mismatched: list = []
    for p in pairings:
        for m in p["mismatched"]:
            if not any(x["label"] == m["label"] for x in mismatched):
                mismatched.append({**m, "structure": p["table"]["role"]})
    isolated: list = []
    for p in pairings:
        for label in p["isolated"]:
            if label not in isolated:
                isolated.append(label)
    mutant0 = mut_tables[0]
    extra_mutant = pairings[len(base_tables) - 1]["extra"]
    if len(mismatched) >= 3:
        hint = _offset_hint(base0, mutant0)
        warnings.append(f"{len(mismatched)} residues have a different name in the mutant at positions that "
                        f"were not declared mutated, and were left out{'; ' + hint if hint else ''}")
    if isolated:
        warnings.append(f"{len(isolated)} residue{'' if len(isolated) == 1 else 's'} ({', '.join(isolated[:6])}) "
                        f"paired by name but in a run shorter than {int(th['min_run'])} among residues that did not, "
                        "which is how a numbering mismatch pairs the wrong partners by chance, and were left out")
    if 0 < len(mismatched) < 3:
        warnings.append(f"{', '.join(m['label'] + ' (' + m['baseline'] + ' -> ' + m['other'] + ')' for m in mismatched)} "
                        "changed name without being declared mutated, and was left out: if that is a second "
                        "substitution, list it")

    # ---- where the site is, and who is near it
    site_refs = []
    for s in sites:
        atoms = base0["by_key"][s["key"]]["atoms"]
        site_refs.append(atoms.get("CB") or atoms["CA"])
    site_distance = [min(_dist(e["atoms"]["CA"], r) for r in site_refs) for e in paired]

    # ---- the core: robust fit of every other structure on baseline 1, intersected
    fixed = [e["atoms"]["CA"] for e in paired]
    candidates = [i for i, e in enumerate(paired)
                  if e["key"] not in site_keys and site_distance[i] >= th["core_exclusion"]]
    if len(candidates) < th["min_core"]:
        raise ShiftError(f"only {len(candidates)} residues are left for a core after leaving out those within "
                         f"{_js_num(th['core_exclusion'])} Å of the site ({len(paired)} paired): the protein is too small for this "
                         "comparison, or too little of it paired")
    partner_of = {id(p["table"]): p["partner"] for p in pairings}

    def moving_of(t):
        partner = partner_of[id(t)]
        return [partner[e["key"]]["atoms"]["CA"] for e in paired]

    moving = {id(t): moving_of(t) for t in others}
    trials = [robust_superpose(moving[id(t)], fixed, candidates, th) for t in others]
    kept = [set(r["inliers"]) for r in trials]
    core = [i for i in candidates if all(i in k for k in kept)]
    if len(core) < th["min_core"] or len(core) < th["min_core_fraction"] * len(candidates):
        raise ShiftError(f"no rigid core: only {len(core)} of {len(candidates)} candidate residues stay within "
                         f"{_js_num(th['core_cutoff_floor'])} Å (or {_js_num(th['core_cutoff_k'])}× their rms) of one superposition in every comparison. "
                         "The structures differ in overall shape, or are not the same protein, so a per-residue shift "
                         "against a common frame would not mean anything")
    core_set = set(core)
    fits = []
    transforms = {}
    for k, t in enumerate(others):
        transform = _fit_on(moving[id(t)], fixed, core)
        transforms[id(t)] = transform
        total = sum(_dist(_apply(transform, moving[id(t)][i]), fixed[i]) ** 2 for i in core)
        fits.append({"structure": t["role"], "core_rmsd": _round(math.sqrt(total / len(core)), 3),
                     "rotation": _round(transform["angle"], 2), "cutoff": _round(trials[k]["cutoff"], 3),
                     "iterations": trials[k]["iterations"], "converged": trials[k]["converged"]})
    mutant_fit = fits[len(base_tables) - 1]
    core_rejected = [paired[i]["label"] for i in candidates if i not in core_set]
    core_fraction = len(core) / len(candidates)
    if core_fraction < 0.6:
        warnings.append(f"only {_fixed(100 * core_fraction, 0)}% of the candidate residues form the rigid core: a "
                        "large part of the protein differs in shape between the structures, and what is called "
                        "moved is relative to the smaller, tighter part")

    # ---- every structure's atoms, in baseline 1's frame
    def framed(t):
        if t is base0:
            return [e["atoms"] for e in paired]
        transform = transforms[id(t)]
        partner = partner_of[id(t)]
        return [{name: _apply(transform, p) for name, p in partner[e["key"]]["atoms"].items()} for e in paired]

    base_frames = [framed(t) for t in base_tables]
    mut_frames = [framed(t) for t in mut_tables]

    # ---- noise: the spread of the baseline samples
    calibrated = n_b >= 2
    spread_ca = spread_sc = None
    pool_ca = pool_sc = None
    if calibrated:
        spread_ca, spread_sc = [], []
        for i, e in enumerate(paired):
            ca, sc = _spread_of([f[i] for f in base_frames], e["name"])
            spread_ca.append(ca)
            spread_sc.append(sc)
        pool_ca = _median(spread_ca)
        scs = [v for v in spread_sc if v is not None]
        pool_sc = _median(scs) if scs else 0.0

    def floor_for(spread, pool, nb, nm, minimum):
        if spread is None:
            return None
        return max(th["noise_k"] * max(spread, pool) * math.sqrt(1 / nb + 1 / nm), minimum)

    # ---- the comparisons
    mean_b = [_mean_atoms([f[i] for f in base_frames], e["name"]) for i, e in enumerate(paired)]
    mean_m = [_mean_atoms([f[i] for f in mut_frames], mut_tables[0]["by_key"][e["key"]]["name"])
              for i, e in enumerate(paired)]
    balanced = n_b >= 2 and n_m >= 2
    have_mean = n_b >= 2 or n_m >= 2
    basis = "mean_vs_mean" if balanced else "best_vs_best"

    def compare(a, b, e, mutated_here):
        ca = _dist(a["CA"], b["CA"])
        rms, count = _sidechain_rms(a, b, e["name"])
        if mutated_here:
            return {"ca": ca, "sidechain": None, "sidechain_shared": rms, "atoms": count}
        return {"ca": ca, "sidechain": rms, "sidechain_shared": None, "atoms": count}

    rows = []
    for i, e in enumerate(paired):
        mutated_here = e["key"] in site_keys
        partner_name = mut_tables[0]["by_key"][e["key"]]["name"]
        differs = mutated_here and partner_name != e["name"]
        best = compare(base_frames[0][i], mut_frames[0][i], e, differs)
        mean = compare(mean_b[i], mean_m[i], e, differs) if have_mean else None
        primary = mean if basis == "mean_vs_mean" else best
        nb = n_b if basis == "mean_vs_mean" else 1
        nm = n_m if basis == "mean_vs_mean" else 1
        floor = floor_for(spread_ca[i], pool_ca, nb, nm, th["noise_min"]) if calibrated else None
        sc_floor = (floor_for(spread_sc[i], pool_sc, nb, nm, th["noise_min"])
                    if calibrated and primary["sidechain"] is not None else None)
        row = {
            "label": e["label"], "chain": e["chain"], "number": e["number"], "insertion": e["insertion"],
            "name": e["name"], "mutant_name": partner_name, "index": e["index"], "mutated": mutated_here,
            "ca": _round(primary["ca"], 3), "sidechain": _round(primary["sidechain"], 3),
            "sidechain_shared": None, "sidechain_atoms": primary["atoms"],
            "ca_best_vs_best": _round(best["ca"], 3),
            "ca_mean_vs_mean": _round(mean["ca"], 3) if mean else None,
            "site_distance": _round(site_distance[i], 2), "local": site_distance[i] <= th["shell"],
            "core": i in core_set,
            "noise": _round(spread_ca[i], 3) if calibrated else None,
            "floor": None if floor is None else _round(floor, 3),
            "beyond_noise": None if floor is None else primary["ca"] > floor,
            "sidechain_floor": None if sc_floor is None else _round(sc_floor, 3),
            "sidechain_beyond_noise": (None if sc_floor is None or primary["sidechain"] is None
                                       else primary["sidechain"] > sc_floor),
        }
        if differs:
            def side_names(atoms):
                return [n for n in atoms if n not in _BACKBONE]
            wt_names = side_names(base_frames[0][i])
            mut_names = side_names(mut_frames[0][i])
            row["sidechain_shared"] = _round(primary["sidechain_shared"], 3)
            row["differing_atoms"] = {
                "baseline": [n for n in wt_names if n not in mut_frames[0][i]],
                "mutant": [n for n in mut_names if n not in base_frames[0][i]],
            }
            shared = (f"{primary['atoms']} atom(s) with the same name in both (`sidechain_shared`) are"
                      if primary["atoms"] else "no atoms are shared, so none is")
            row["sidechain_note"] = (f"{e['name']} -> {partner_name}: the side chains are different groups, so "
                                     f"their shift is not measured; {shared} compared")
        rows.append(row)

    # ---- moved: beyond the floor, local or distal
    def by_ca(row):
        return (row["beyond_noise"] is True) if calibrated else (row["ca"] >= th["uncalibrated_shift"])

    def by_sidechain(row):
        if calibrated:
            return row["sidechain_beyond_noise"] is True
        return row["sidechain"] is not None and row["sidechain"] >= th["uncalibrated_sidechain_shift"]

    def moved_row(row):
        return {"label": row["label"], "name": row["name"], "ca": row["ca"], "sidechain": row["sidechain"],
                "floor": row["floor"], "sidechain_floor": row["sidechain_floor"],
                "site_distance": row["site_distance"], "mutated": row["mutated"],
                "by": (["ca"] if by_ca(row) else []) + (["sidechain"] if by_sidechain(row) else [])}

    moved_all = [r for r in rows if by_ca(r) or by_sidechain(r)]

    def size(r):
        return max(r["ca"], r["sidechain"] or 0)

    moved_local = [moved_row(r) for r in sorted((r for r in moved_all if r["local"]), key=lambda r: -size(r))]
    moved_distal = [moved_row(r) for r in sorted((r for r in moved_all if not r["local"]), key=lambda r: -size(r))]

    # ---- summary
    worst = rows[0]
    for r in rows:
        if r["ca"] > worst["ca"]:
            worst = r

    def part(items):
        return {"residues": len(items),
                "max_ca": _round(max(r["ca"] for r in items), 3) if items else None,
                "median_ca": _round(_median([r["ca"] for r in items]), 3) if items else None}

    local_rows = [r for r in rows if r["local"]]
    distal_rows = [r for r in rows if not r["local"]]
    floors = [r["floor"] for r in rows if r["floor"] is not None]
    by_label = {r["label"]: r for r in rows}
    summary = {
        "basis": basis, "baseline_samples": n_b, "mutant_samples": n_m,
        "residues_compared": len(rows), "core_residues": len(core), "core_rmsd": mutant_fit["core_rmsd"],
        "max_ca_shift": {"label": worst["label"], "value": worst["ca"], "local": worst["local"]},
        "local": {**part(local_rows), "moved": len(moved_local)},
        "distal": {**part(distal_rows), "moved": len(moved_distal)},
        "moved_total": len(moved_all), "calibrated": calibrated,
        "floor_median": _round(_median(floors), 3) if floors else None,
        "floor_max": _round(max(floors), 3) if floors else None,
        "sites": [{"label": s["label"], "wild_type": s["wild_type"], "mutant": s["mutant"],
                   "ca": by_label[s["label"]]["ca"], "sidechain_shared": by_label[s["label"]]["sidechain_shared"]}
                  for s in site_info],
    }

    # ---- what to paint
    values = [None] * base0["residue_count"]
    beyond = [None] * base0["residue_count"]
    clamped = 0
    for row in rows:
        if row["ca"] > th["scale_max"]:
            clamped += 1
        values[row["index"]] = _round(min(row["ca"], th["scale_max"]), 3)
        beyond[row["index"]] = row["beyond_noise"]

    verdict = _make_verdict(th, calibrated, n_b, n_m, basis, summary, worst, moved_local, moved_distal,
                            mutant_fit, len(dropped), len(base0["entries"]), site_info)

    out = {
        "mutated": site_info,
        "pairing": {
            "baseline_residues": len(base0["entries"]),
            "mutant_residues": len(mutant0["entries"]),
            "paired": len(paired),
            "fraction": _round(len(paired) / max(1, min(len(base0["entries"]), len(mutant0["entries"]))), 3),
            "unpaired": {"baseline": [e["label"] for e in dropped][:40], "mutant": extra_mutant[:40],
                         "baseline_count": len(dropped), "mutant_count": len(extra_mutant)},
            "mismatched": mismatched[:40], "mismatched_count": len(mismatched),
            "isolated": isolated[:40], "isolated_count": len(isolated),
            "per_structure": per_structure,
            "without_alpha_carbon": sum(t["without_ca"] for t in base_tables + mut_tables),
            "duplicate_residues": sum(t["duplicates"] for t in base_tables + mut_tables),
        },
        "core": {"core_residues": len(core), "core_rmsd": mutant_fit["core_rmsd"],
                 "candidates": len(candidates), "fraction": _round(core_fraction, 3),
                 "rejected": core_rejected[:40], "rejected_count": len(core_rejected), "fits": fits},
        "core_residues": len(core),
        "core_rmsd": mutant_fit["core_rmsd"],
        "noise": ({
            "source": "baseline", "samples": n_b,
            "spread_median": _round(pool_ca, 3), "spread_max": _round(max(spread_ca), 3),
            "sidechain_spread_median": _round(pool_sc, 3),
            "formula": ("spread_i = sqrt(sum_j |x_ij - mean_i|^2 / (n_base - 1)) over the Cα of the baseline samples "
                        f"(after the same core fit); floor_i = max({_js_num(th['noise_k'])} * max(spread_i, median spread) * "
                        f"sqrt(1/n_base + 1/n_mutant), {_js_num(th['noise_min'])} Å); a residue is beyond noise when its shift exceeds floor_i. "
                        "n_base and n_mutant are the number of samples averaged on each side (1 for best-vs-best). "
                        "Side chains use the same form with the pooled side-chain spread."),
        } if calibrated else None),
        "basis": basis,
        "comparisons": {"best_vs_best": {"baseline": 1, "mutant": 1},
                        "mean_vs_mean": ({"baseline": n_b, "mutant": n_m, "balanced": balanced}
                                         if have_mean else None)},
        "residues": rows,
        "moved": {
            "basis": "floor" if calibrated else "uncalibrated", "calibrated": calibrated,
            "local": moved_local, "distal": moved_distal,
            "note": (f"a residue is listed when its Cα (or side-chain) shift exceeds its own floor from the {n_b} wild-type samples"
                     if calibrated else
                     f"no noise estimate: residues listed are only those at or above {_js_num(th['uncalibrated_shift'])} Å (Cα) or "
                     f"{_js_num(th['uncalibrated_sidechain_shift'])} Å (side chain), a line, not a test"),
        },
        "summary": summary,
        "verdict": verdict,
        "limits": LIMITS.split("; "),
        "warnings": warnings,
        "values": values,
        "beyond_noise": beyond,
        "scale": {"min": 0, "max": th["scale_max"], "unit": "Å", "absolute": True, "clamped": clamped,
                  "note": "absolute ångströms, not normalised to the largest shift, so sampling noise is not painted as a hot spot"},
        "thresholds": {
            **th,
            "site_reference": "CB of the baseline mutated residue (CA for glycine or when CB is absent)",
            "site_distance_from": "the Cα of each residue; the least over the mutated sites",
            "core_selection": "Cα; seeds are short windows of consecutive residues (and the whole, trimmed to its better half), "
                              "each grown to the residues within core_cutoff_floor of its own fit; the seed that ends with the most residues "
                              "wins, then the cutoff relaxes to max(core_cutoff_floor, core_cutoff_k × rms of the current core) until the "
                              "set stops changing; the core is the intersection over all comparisons",
            "sidechain": "rms over heavy side-chain atoms present in both and of the same residue type, with symmetric "
                         "groups (ASP/GLU carboxylate, PHE/TYR ring, LEU/VAL methyls, ARG guanidinium) swapped when that fits better",
            "primary_basis": ("mean_vs_mean" if balanced
                              else "best_vs_best (the first-listed sample of each is taken as the best)"),
        },
        "not_computed": [
            "stability (ΔΔG), binding affinity or activity: a prediction of structure says nothing about them here",
            "whether the wild-type samples are as diverse as the predictor can be (their number and seeds set the floor)",
            "any relaxation or energy of either structure",
        ],
    }
    if request.get("reference") is not None:
        out["reference"] = _against_reference(request["reference"], base_tables, mut_tables, site_keys,
                                              site_refs, th, calibrated, warnings)
    return out


def _js_num(value) -> str:
    """A number as JavaScript prints it (2 not 2.0), so the two implementations echo the same words."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# --------------------------------------------------------------- reference


def _against_reference(reference, base_tables, mut_tables, site_keys, site_refs, th, calibrated, warnings) -> dict:
    """The crystal (or any other reference) as context only: how far each sample
    sits from it, next to the spread between baseline samples, so the number can
    be read for what it is -- the predictor's own distance from the crystal --
    and not mistaken for the effect of the substitution."""
    ref = _table(reference, "reference")

    def rows(tables, kind):
        out = []
        for t in tables:
            entries = []
            for r in ref["entries"]:
                other = t["by_key"].get(r["key"])
                if other is not None and (other["name"] == r["name"] or r["key"] in site_keys):
                    entries.append(r)
            need = max(th["min_paired"],
                       math.ceil(th["min_paired_fraction"] * min(len(ref["entries"]), len(t["entries"]))))
            if len(entries) < need:
                out.append({"structure": t["role"], "paired": len(entries),
                            "error": f"only {len(entries)} residues pair with the reference by chain, number and name"})
                continue
            fixed = [r["atoms"]["CA"] for r in entries]
            moving = [t["by_key"][r["key"]]["atoms"]["CA"] for r in entries]
            candidates = []
            for k, r in enumerate(entries):
                far = min(_dist(r["atoms"]["CA"], s) for s in site_refs)
                if r["key"] not in site_keys and not (far < th["core_exclusion"]):
                    candidates.append(k)
            if len(candidates) < th["min_core"]:
                out.append({"structure": t["role"], "paired": len(entries),
                            "error": "too few residues away from the site to fit"})
                continue
            fit = robust_superpose(moving, fixed, candidates, th)
            total = sum(_dist(_apply(fit["transform"], moving[k]), fixed[k]) ** 2 for k in range(len(entries)))
            out.append({"structure": t["role"], "kind": kind, "paired": len(entries),
                        "core_residues": len(fit["inliers"]), "core_rmsd": _round(fit["rms"], 3),
                        "ca_rmsd": _round(math.sqrt(total / len(entries)), 3)})
        return out

    baseline = rows(base_tables, "baseline")
    mutant = rows(mut_tables, "mutant")

    def mean(items):
        ok = [r for r in items if "error" not in r]
        return _round(sum(r["ca_rmsd"] for r in ok) / len(ok), 3) if ok else None

    b_mean, m_mean = mean(baseline), mean(mutant)
    failed = [r for r in baseline + mutant if "error" in r]
    if failed:
        warnings.append(f"the reference could not be paired for {', '.join(r['structure'] for r in failed)}")
    spread = [r["ca_rmsd"] for r in baseline if "error" not in r]
    return {
        "name": ref["name"] or "reference",
        "baseline": baseline, "mutant": mutant,
        "baseline_mean_ca_rmsd": b_mean, "mutant_mean_ca_rmsd": m_mean,
        "difference": _round(m_mean - b_mean, 3) if b_mean is not None and m_mean is not None else None,
        "baseline_range": _round(max(spread) - min(spread), 3) if len(spread) > 1 else None,
        "note": ("distance to the reference is the predictor's own error plus any real difference: it is "
                 "not the effect of the substitution. Read the baseline and mutant rows only against each other, "
                 "and the difference between them only against the range between wild-type samples"
                 + ("" if calibrated else " (there is one wild-type sample, so there is nothing to read it against)")),
    }


# ----------------------------------------------------------------- verdict


def _make_verdict(th, calibrated, n_b, n_m, basis, summary, worst, moved_local, moved_distal, core_fit,
                  unpaired_count, total, sites) -> str:
    def f2(value):
        return _fixed(value, 2)

    where = "near the site" if worst["local"] else "away from the site"
    frame = (f"after superposing on {summary['core_residues']} core residues that agree to "
             f"{f2(core_fit['core_rmsd'])} Å")
    lead = []
    if not calibrated:
        who = "one sample each" if n_b == 1 and n_m == 1 else "one wild-type sample"
        lead.append(f"{who[0].upper()}{who[1:]}: a shift here cannot be told from sampling noise "
                    "(predict the wild type again, same settings, for a floor)")
    peak = summary["max_ca_shift"]["value"]
    basis_words = basis.replace("_", " ")
    if peak < th["identical_shift"]:
        lead.append(f"nothing moved: the two are the same structure {frame} (largest Cα shift {f2(peak)} Å)")
    elif calibrated:
        nl, nd = len(moved_local), len(moved_distal)
        if not nl and not nd:
            lead.append(f"nothing moved beyond the wild-type sampling spread (largest Cα shift {f2(peak)} Å at "
                        f"{worst['label']}, {where}; floors {f2(summary['floor_median'])}-{f2(summary['floor_max'])} Å from "
                        f"{n_b} wild-type samples, {frame}, {basis_words})")
        else:
            names = ", ".join(r["label"] for r in (moved_local + moved_distal)[:6])
            more = ", ..." if nl + nd > 6 else ""
            lead.append(f"{nl} residue{'' if nl == 1 else 's'} near the site and {nd} away from it moved beyond the "
                        f"wild-type sampling spread (largest Cα shift {f2(peak)} Å at {worst['label']}, {where}; "
                        f"{names}{more}; {frame}, {basis_words})")
    else:
        n = len(moved_local) + len(moved_distal)
        line = _js_num(th["uncalibrated_shift"])
        if not n:
            lead.append(f"nothing moved beyond the {line} Å line (largest Cα shift {f2(peak)} Å at "
                        f"{worst['label']}, {where}; {frame})")
        else:
            lead.append(f"{n} residue{'' if n == 1 else 's'} at or above the {line} Å line "
                        f"({len(moved_local)} near the site, {len(moved_distal)} away; largest Cα shift {f2(peak)} Å at "
                        f"{worst['label']}, {where}; {frame})")
    if unpaired_count:
        lead.append(f"{unpaired_count} of {total} baseline residues could not be compared (absent from, or named "
                    "differently in, the other structure)")
    if any(not s["changed"] for s in sites):
        lead.append("the mutant has the same residue as the wild type at the site")
    text = "; ".join(lead) + f"; {LIMITS}."
    return text[0].upper() + text[1:]
