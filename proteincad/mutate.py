"""Point mutation: swap one residue's side chain for another on a FIXED backbone,
instantly, in plain arithmetic.

This is the Python twin of `web/src/core/mutate.js`. It is a port, not a second
design: the same ideal geometry, the same rotamer sets, the same scoring, the
same thresholds, the same warnings and refusals in the same words, and the same
keys in what comes back, so that the page, the local agent and the MCP server
say one thing. `tools/check_mutate.py` runs both on the same files in node and
asks for the same answer (same rotamer index, atoms within 1e-3 A, same clash
counts, same warning text, same refusals). Standard library only.

WHAT THIS IS. A model. The backbone does not move, nothing folds, nothing is
minimised, and the side chain is the best of a few dozen idealised
conformations (staggered chi angles, Engh & Huber bond lengths and angles)
scored by how little it overlaps its neighbours. It says where a different
residue COULD sit and whether it would fit without clashing. It says nothing
about folding, stability, binding or function: a side chain that fits can still
destabilise a protein, and one that clashes here may be fine once the backbone
relaxes. The real question -- what the protein does with the change -- is for a
structure predictor, and this exists so that the people and agents asking it can
see which substitutions are even worth that GPU time.

WHAT IS HERE (snake_case twins of the JavaScript; the DICT KEYS are the
JavaScript's, `residueIndex` and all, so one payload reads the same on both):

    amino_target(text)                    "W" / "trp" -> "TRP", or a MutateError
    parse_mutations_for(raw, structure)   "A-45-TRP", "A:L45W", {"A-45": "TRP"} -> checked
                                          changes, refusing by name anything that is not
                                          a swap of one of the 20 amino acids for another
    mutate_residue(structure, i, to)      one swap: new atoms, chosen rotamer, clashes,
                                          contacts lost and gained, warnings
    scan_residue(structure, i)            all 19 alternatives at one position, best first
    scan_report(structure, i)             the same with the context a reader needs
    mutate_structure(structure, changes)  a NEW structure with the swaps applied
    mutate_pdb_text(pdb_text, raw)        (new PDB text, results): the tool layer's entry

`structure` is a `PdbStructure` (see `read_structure`), a port of the page's
Structure. `proteincad.structure.Structure` is NOT accepted: it keeps neither
insertion codes, serials, B-factors, occupancies nor alternate-location labels,
which a swap needs to write the file back the way it was.

PARSING THE GRAMMAR. `proteincad.mutations.parse_mutations` (written for the
Boltz job queue) reads the same forms but refuses in its own words and raises a
plain ValueError, and `tools/check_mutate.mjs` pins the page's words
(`HIE is not one of the 20`, a `.code`, ...). The agents must say what the page
says, so the grammar is ported from the JavaScript here, on `mutations.py`'s
`ONE_TO_THREE` / `THREE_TO_ONE` tables, and `tools/check_mutate.py` checks that
the two parsers read every accepted spelling alike so that they cannot drift
apart unseen. Where they differ is the wording of a refusal, and that is listed
in that file.

CONVENTIONS, ALL ECHOED in `thresholds` rather than hidden:
  - heavy atoms only. A residue's own hydrogens are dropped; a neighbour's are
    ignored. Overlaps are measured between heavy atoms, as stereo.js does.
  - two atoms CLASH when they are closer than the sum of their van der Waals
    radii minus 0.4 A (stereo.js's `min_overlap`), or, for a nitrogen/oxygen
    pair, closer than 2.5 A (a hydrogen bond is 2.6-3.2 A, so the sum-of-radii
    rule would call every one a clash).
  - atoms three bonds apart or fewer are a molecule, not a clash. That includes
    the atoms across the peptide bond: the previous residue's C and the next
    residue's N and everything within three bonds of them.
  - metal ions have a radius of 0.6 A, so a coordination bond at 2.0-2.4 A is
    not a clash. A calcium is not an obstacle.
  - waters are not obstacles; they are counted when the new side chain sits on
    one, because a crystallographic water is a position, not a wall.

FLOATING POINT. The page keeps coordinates and radii in Float32 arrays, so this
rounds them to float32 on reading, and sums in the same order, so that a near
tie is decided the same way on both sides.

WHERE IT DIFFERS FROM THE PAGE, on purpose or because it cannot be helped:
  - Serial numbers in `mutate_pdb_text` skip TER records' numbers too (see there).

Two differences this list used to carry are gone, so that nothing reads a number or a name
that only one side makes up: a proline whose ring cannot close (`ring.closes` False) reports
`rotamer.chi[1]` as null on both sides (CB, CG and CD are collinear, so CA-CB-CG-CD is no
angle), and a hand-made change with no `name`, `from` or `number` is named from the structure
on both sides (`1UBQ_PHE45TRP`).
"""

from __future__ import annotations

import itertools
import json
import math
import re
import struct
from array import array
from functools import cmp_to_key

from .mutations import ONE_TO_THREE, THREE_TO_ONE


class MutateError(ValueError):
    """A swap that cannot be made, or would not mean anything. `.code` is the
    page's code (`not_standard`, `stop`, `wild_type_mismatch`, ...); the message
    is written for a person and is the page's own."""

    def __init__(self, message, code="refused"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# JavaScript's numbers, where they leak into words and into rounding.


def _f32(value):
    """The float32 nearest `value`, as a double: what a Float32Array hands back."""
    return struct.unpack("f", struct.pack("f", value))[0]


def _f32_list(values):
    return array("f", values).tolist()


def js_round(value, places=2):
    """The page's `round`: Math.round (half up) at `places` decimals, or None for
    a missing or non-finite number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    scale = 10 ** places
    return math.floor(value * scale + 0.5) / scale


def js_num(value):
    """A number as a JavaScript template literal writes it: `12`, not `12.0`."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        if value == int(value) and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def _js_string(value):
    """JavaScript's String(value), for what a caller may put in a dictionary."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return ",".join("" if v is None else _js_string(v) for v in value)
    if isinstance(value, dict):
        return "[object Object]"
    return js_num(value)


def _js_json(value):
    """JSON.stringify(value) as far as an error message needs it."""
    try:
        return json.dumps(value, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


_RE_INT = re.compile(r"\s*([+-]?[0-9]+)")
_RE_FLOAT = re.compile(r"\s*([+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)")


def _parse_int(text, fallback=0):
    """parseInt(text, 10): the integer a string begins with, else the fallback."""
    found = _RE_INT.match(text)
    return int(found.group(1)) if found else fallback


def _parse_float(text, fallback=0.0):
    """parseFloat(text): the number a string begins with, else the fallback."""
    found = _RE_FLOAT.match(text)
    if not found:
        return fallback
    try:
        value = float(found.group(1))
    except ValueError:
        return fallback
    return value if math.isfinite(value) else fallback


# ---------------------------------------------------------------------------
# The 20.

AA_ROWS = [
    ("A", "ALA", "alanine"), ("C", "CYS", "cysteine"), ("D", "ASP", "aspartate"),
    ("E", "GLU", "glutamate"), ("F", "PHE", "phenylalanine"), ("G", "GLY", "glycine"),
    ("H", "HIS", "histidine"), ("I", "ILE", "isoleucine"), ("K", "LYS", "lysine"),
    ("L", "LEU", "leucine"), ("M", "MET", "methionine"), ("N", "ASN", "asparagine"),
    ("P", "PRO", "proline"), ("Q", "GLN", "glutamine"), ("R", "ARG", "arginine"),
    ("S", "SER", "serine"), ("T", "THR", "threonine"), ("V", "VAL", "valine"),
    ("W", "TRP", "tryptophan"), ("Y", "TYR", "tyrosine"),
]

AMINO = {
    "list": [{"one": one, "three": three, "name": name} for one, three, name in AA_ROWS],
    "names": [row[1] for row in AA_ROWS],
    "three_to_one": dict(THREE_TO_ONE),
    "one_to_three": dict(ONE_TO_THREE),
    "full_name": {three: name for _, three, name in AA_ROWS},
}
"""The 20 standard amino acids. The two lookup tables are `proteincad.mutations`'
own (the same ones the Boltz job queue uses); `tools/check_mutate.py` checks that
they agree with the page's list."""

# Things that are not one of the 20 and that people type anyway, with what to
# say instead of "unknown".
_HIS_STATE = "a histidine protonation state (HID/HIE/HIP are not residue types here: use HIS)"
NOT_STANDARD = {
    "HID": _HIS_STATE, "HIE": _HIS_STATE, "HIP": _HIS_STATE,
    "HSD": "a histidine protonation state (use HIS)",
    "HSE": "a histidine protonation state (use HIS)",
    "HSP": "a histidine protonation state (use HIS)",
    "MSE": "selenomethionine (use MET)",
    "SEC": "selenocysteine",
    "PYL": "pyrrolysine",
    "CYX": "a disulfide-bonded cysteine (use CYS)",
    "CYM": "a deprotonated cysteine (use CYS)",
    "ASH": "a protonated aspartate (use ASP)",
    "GLH": "a protonated glutamate (use GLU)",
    "LYN": "a neutral lysine (use LYS)",
    "UNK": "an unknown residue",
    "ASX": "asparagine-or-aspartate",
    "GLX": "glutamine-or-glutamate",
}

_STOPS = frozenset({"*", "STOP", "TER", "END", "TAG", "TAA", "TGA"})
_DELETIONS = frozenset({"-", "DEL", "DELETION", "DELETE", "GAP"})


def amino_target(text):
    """Turn a typed target ("W", "trp", "TRP") into its three-letter code, or
    refuse by name. `text` is what the person typed, used in the message."""
    raw = _js_string(text) if text is not None else ""
    raw = raw.strip()
    if not raw:
        raise MutateError("no target amino acid was given", "no_target")
    up = raw.upper()
    if up in _STOPS:
        raise MutateError(f"'{raw}' is a stop codon, not an amino acid: a point mutation swaps one "
                          "residue for another, and truncating a chain is a different operation",
                          "stop")
    if up in _DELETIONS:
        raise MutateError(f"'{raw}' is a deletion, not an amino acid: a point mutation swaps one "
                          "residue for another, and removing a residue is a different operation",
                          "deletion")
    if up in ("X", "XAA"):
        raise MutateError(f"'{raw}' means an unknown residue, which is not one of the 20 standard "
                          "amino acids: name the amino acid you want", "unknown")
    if len(up) == 1:
        if up in AMINO["one_to_three"]:
            return AMINO["one_to_three"][up]
        raise MutateError(f"'{raw}' is not one of the 20 standard amino acids (ACDEFGHIKLMNPQRSTVWY)",
                          "not_standard")
    if len(up) == 3:
        if up in AMINO["three_to_one"]:
            return up
        why = NOT_STANDARD.get(up)
        raise MutateError(f"{up} is not one of the 20 standard amino acids"
                          + (f": it is {why}" if why else ""), "not_standard")
    raise MutateError(f"'{raw}' is not one of the 20 standard amino acids: write a one-letter code "
                      "(W) or a three-letter code (TRP)", "not_standard")


# ---------------------------------------------------------------------------
# Elements: the page's table (symbol, van der Waals radius, covalent radius).

_ELEMENT_DATA = [
    ("X", 1.50, 0.80), ("H", 1.10, 0.31), ("He", 1.40, 0.28), ("Li", 1.82, 1.28), ("Be", 1.53, 0.96),
    ("B", 1.92, 0.84), ("C", 1.70, 0.76), ("N", 1.55, 0.71), ("O", 1.52, 0.66), ("F", 1.47, 0.57),
    ("Ne", 1.54, 0.58), ("Na", 2.27, 1.66), ("Mg", 1.73, 1.41), ("Al", 1.84, 1.21), ("Si", 2.10, 1.11),
    ("P", 1.80, 1.07), ("S", 1.80, 1.05), ("Cl", 1.75, 1.02), ("Ar", 1.88, 1.06), ("K", 2.75, 2.03),
    ("Ca", 2.31, 1.76), ("Sc", 2.11, 1.70), ("Ti", 1.87, 1.60), ("V", 1.79, 1.53), ("Cr", 1.89, 1.39),
    ("Mn", 1.97, 1.39), ("Fe", 1.94, 1.32), ("Co", 1.92, 1.26), ("Ni", 1.63, 1.24), ("Cu", 1.40, 1.32),
    ("Zn", 1.39, 1.22), ("Ga", 1.87, 1.22), ("Ge", 2.11, 1.20), ("As", 1.85, 1.19), ("Se", 1.90, 1.20),
    ("Br", 1.85, 1.20), ("Kr", 2.02, 1.16), ("Rb", 3.03, 2.20), ("Sr", 2.49, 1.95), ("Y", 2.32, 1.90),
    ("Zr", 2.23, 1.75), ("Nb", 2.18, 1.64), ("Mo", 2.17, 1.54), ("Tc", 2.16, 1.47), ("Ru", 2.13, 1.46),
    ("Rh", 2.10, 1.42), ("Pd", 2.10, 1.39), ("Ag", 2.11, 1.45), ("Cd", 2.18, 1.44), ("In", 1.93, 1.42),
    ("Sn", 2.17, 1.39), ("Sb", 2.06, 1.39), ("Te", 2.06, 1.38), ("I", 1.98, 1.39), ("Xe", 2.16, 1.40),
    ("Cs", 3.43, 2.44), ("Ba", 2.68, 2.15), ("La", 2.43, 2.07), ("Ce", 2.42, 2.04), ("W", 2.18, 1.62),
    ("Pt", 2.13, 1.36), ("Au", 2.14, 1.36), ("Hg", 2.23, 1.32), ("Pb", 2.02, 1.46), ("U", 1.86, 1.96),
]
SYMBOLS = [row[0] for row in _ELEMENT_DATA]
# Float32 on the page (Float32Array), so float32 here.
VDW_RADII = _f32_list([row[1] for row in _ELEMENT_DATA])
COVALENT_RADII = _f32_list([row[2] for row in _ELEMENT_DATA])
ELEMENT_UNKNOWN = 0
ELEMENT_H = 1

_BY_SYMBOL = {symbol.upper(): index for index, symbol in enumerate(SYMBOLS)}
_BY_SYMBOL["D"] = ELEMENT_H   # deuterium and tritium are hydrogen
_BY_SYMBOL["T"] = ELEMENT_H


def element_index(symbol):
    """Element index for a symbol such as "C", "Fe", "FE". Unknown maps to 0."""
    if not symbol:
        return ELEMENT_UNKNOWN
    return _BY_SYMBOL.get(symbol.strip().upper(), ELEMENT_UNKNOWN)


_RE_NON_ALPHA = re.compile(r"[^A-Za-z]")
_RE_HYDROGEN_NAME = re.compile(r"^[0-9]*H")


def guess_element(atom_name, is_polymer_residue):
    """An element from a PDB atom name when the file omits the element column."""
    raw = (atom_name or "").strip()
    if not raw:
        return ELEMENT_UNKNOWN
    letters = _RE_NON_ALPHA.sub("", raw)
    if not letters:
        return ELEMENT_UNKNOWN
    if is_polymer_residue:
        if _RE_HYDROGEN_NAME.match(raw):
            return ELEMENT_H
        return element_index(letters[0])
    if len(letters) >= 2:
        two = element_index(letters[:2])
        if two != ELEMENT_UNKNOWN:
            return two
    one = element_index(letters[0])
    return one if one != ELEMENT_UNKNOWN else ELEMENT_UNKNOWN


def element_symbol(index):
    return SYMBOLS[index] if 0 <= index < len(SYMBOLS) else "X"


# stereo.js's chi definitions: the four atoms of each chi angle, by residue.
CHI_ATOMS = {
    "ARG": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD"], ["CB", "CG", "CD", "NE"],
            ["CG", "CD", "NE", "CZ"]],
    "ASN": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "OD1"]],
    "ASP": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "OD1"]],
    "CYS": [["N", "CA", "CB", "SG"]],
    "GLN": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD"], ["CB", "CG", "CD", "OE1"]],
    "GLU": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD"], ["CB", "CG", "CD", "OE1"]],
    "HIS": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "ND1"]],
    "ILE": [["N", "CA", "CB", "CG1"], ["CA", "CB", "CG1", "CD1"]],
    "LEU": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD1"]],
    "LYS": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD"], ["CB", "CG", "CD", "CE"],
            ["CG", "CD", "CE", "NZ"]],
    "MET": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "SD"], ["CB", "CG", "SD", "CE"]],
    "PHE": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD1"]],
    "PRO": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD"]],
    "SER": [["N", "CA", "CB", "OG"]],
    "THR": [["N", "CA", "CB", "OG1"]],
    "TRP": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD1"]],
    "TYR": [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD1"]],
    "VAL": [["N", "CA", "CB", "CG1"]],
}


# ---------------------------------------------------------------------------
# Ideal geometry.
#
# Bond lengths and angles are Engh & Huber (1991, 2001), as published for
# refinement restraints, entered by hand on the page, then compared there with the
# median of every complete example in the six crystal structures in
# tools/fixtures/rcsb. They are copied here digit for digit; `tools/check_mutate.py`
# builds every side chain on both sides and asks for the same atoms.

def _chi(k, off=0):
    return ("chi", k, off)


def _z(name, element, parent, angle_with, torsion_with, length, angle, torsion):
    return {"kind": "z", "name": name, "element": element, "parent": parent,
            "angle_with": angle_with, "torsion_with": torsion_with, "length": length,
            "angle": angle, "torsion": torsion}


def _tri(name, element, a, r_a, b, r_b, ref):
    """A ring-closing atom: placed in the plane of `ref` at `r_a` from `a` and `r_b`
    from `b`, on the far side of the a-b line from `ref`."""
    return {"kind": "tri", "name": name, "element": element, "a": a, "rA": r_a, "b": b,
            "rB": r_b, "ref": ref}


# [CA-CB length, N-CA-CB angle, C-CA-CB angle], by the residue being built.
CB_GEOMETRY = {
    "ALA": [1.521, 110.4, 110.5], "ARG": [1.535, 110.6, 110.4], "ASN": [1.532, 110.6, 110.4],
    "ASP": [1.532, 110.6, 110.4], "CYS": [1.526, 110.8, 111.5], "GLN": [1.535, 110.6, 110.4],
    "GLU": [1.535, 110.6, 110.4], "HIS": [1.535, 110.6, 110.4], "ILE": [1.540, 110.5, 109.1],
    "LEU": [1.533, 110.4, 110.2], "LYS": [1.535, 110.6, 110.4], "MET": [1.535, 110.6, 110.4],
    "PHE": [1.535, 110.6, 110.4], "PRO": [1.531, 103.0, 110.1], "SER": [1.525, 110.5, 110.1],
    "THR": [1.540, 110.3, 111.6], "TRP": [1.535, 110.6, 110.4], "TYR": [1.535, 110.6, 110.4],
    "VAL": [1.540, 111.5, 109.1],
}

# Which way round the second branch of a branched carbon goes (read off the crystal
# structures on the page: circular mean of the dihedral difference).
BRANCH = {"VAL": 123.4, "ILE": -123.2, "THR": -120.7, "LEU": 123.3}

SIDE = {
    "ALA": [],
    "GLY": [],
    "SER": [_z("OG", "O", "CB", "CA", "N", 1.417, 111.1, _chi(1))],
    "CYS": [_z("SG", "S", "CB", "CA", "N", 1.812, 114.4, _chi(1))],
    "VAL": [
        _z("CG1", "C", "CB", "CA", "N", 1.524, 110.5, _chi(1)),
        _z("CG2", "C", "CB", "CA", "N", 1.524, 110.5, _chi(1, BRANCH["VAL"])),
    ],
    "THR": [
        _z("OG1", "O", "CB", "CA", "N", 1.428, 109.6, _chi(1)),
        _z("CG2", "C", "CB", "CA", "N", 1.519, 110.5, _chi(1, BRANCH["THR"])),
    ],
    "ILE": [
        _z("CG1", "C", "CB", "CA", "N", 1.536, 110.4, _chi(1)),
        _z("CG2", "C", "CB", "CA", "N", 1.524, 110.5, _chi(1, BRANCH["ILE"])),
        _z("CD1", "C", "CG1", "CB", "CA", 1.500, 113.8, _chi(2)),
    ],
    "LEU": [
        _z("CG", "C", "CB", "CA", "N", 1.521, 116.3, _chi(1)),
        _z("CD1", "C", "CG", "CB", "CA", 1.514, 110.7, _chi(2)),
        _z("CD2", "C", "CG", "CB", "CA", 1.514, 110.7, _chi(2, BRANCH["LEU"])),
    ],
    "MET": [
        _z("CG", "C", "CB", "CA", "N", 1.509, 114.1, _chi(1)),
        _z("SD", "S", "CG", "CB", "CA", 1.807, 112.7, _chi(2)),
        _z("CE", "C", "SD", "CG", "CB", 1.774, 100.9, _chi(3)),
    ],
    "LYS": [
        _z("CG", "C", "CB", "CA", "N", 1.521, 114.1, _chi(1)),
        _z("CD", "C", "CG", "CB", "CA", 1.520, 111.3, _chi(2)),
        _z("CE", "C", "CD", "CG", "CB", 1.508, 111.3, _chi(3)),
        _z("NZ", "N", "CE", "CD", "CG", 1.486, 111.9, _chi(4)),
    ],
    "ARG": [
        _z("CG", "C", "CB", "CA", "N", 1.521, 114.1, _chi(1)),
        _z("CD", "C", "CG", "CB", "CA", 1.515, 111.3, _chi(2)),
        _z("NE", "N", "CD", "CG", "CB", 1.460, 112.0, _chi(3)),
        _z("CZ", "C", "NE", "CD", "CG", 1.329, 124.2, _chi(4)),
        _z("NH1", "N", "CZ", "NE", "CD", 1.326, 120.0, 0),
        _z("NH2", "N", "CZ", "NE", "CD", 1.326, 120.0, 180),
    ],
    "ASP": [
        _z("CG", "C", "CB", "CA", "N", 1.512, 113.0, _chi(1)),
        _z("OD1", "O", "CG", "CB", "CA", 1.249, 118.4, _chi(2)),
        _z("OD2", "O", "CG", "CB", "CA", 1.249, 118.4, _chi(2, 180)),
    ],
    "ASN": [
        _z("CG", "C", "CB", "CA", "N", 1.506, 112.6, _chi(1)),
        _z("OD1", "O", "CG", "CB", "CA", 1.235, 120.8, _chi(2)),
        _z("ND2", "N", "CG", "CB", "CA", 1.328, 116.4, _chi(2, 180)),
    ],
    "GLU": [
        _z("CG", "C", "CB", "CA", "N", 1.517, 114.1, _chi(1)),
        _z("CD", "C", "CG", "CB", "CA", 1.515, 113.4, _chi(2)),
        _z("OE1", "O", "CD", "CG", "CB", 1.252, 118.4, _chi(3)),
        _z("OE2", "O", "CD", "CG", "CB", 1.252, 118.4, _chi(3, 180)),
    ],
    "GLN": [
        _z("CG", "C", "CB", "CA", "N", 1.521, 114.1, _chi(1)),
        _z("CD", "C", "CG", "CB", "CA", 1.506, 112.6, _chi(2)),
        _z("OE1", "O", "CD", "CG", "CB", 1.235, 120.8, _chi(3)),
        _z("NE2", "N", "CD", "CG", "CB", 1.324, 116.4, _chi(3, 180)),
    ],
    "HIS": [
        _z("CG", "C", "CB", "CA", "N", 1.492, 113.6, _chi(1)),
        _z("ND1", "N", "CG", "CB", "CA", 1.381, 123.2, _chi(2)),
        _z("CD2", "C", "CG", "CB", "CA", 1.353, 130.8, _chi(2, 180)),
        _z("CE1", "C", "ND1", "CG", "CB", 1.343, 108.0, 180),
        _tri("NE2", "N", "CE1", 1.322, "CD2", 1.380, "CG"),
    ],
    "PHE": [
        _z("CG", "C", "CB", "CA", "N", 1.509, 113.8, _chi(1)),
        _z("CD1", "C", "CG", "CB", "CA", 1.383, 120.7, _chi(2)),
        _z("CD2", "C", "CG", "CB", "CA", 1.383, 120.7, _chi(2, 180)),
        _z("CE1", "C", "CD1", "CG", "CB", 1.388, 120.8, 180),
        _z("CE2", "C", "CD2", "CG", "CB", 1.388, 120.8, 180),
        _tri("CZ", "C", "CE1", 1.369, "CE2", 1.369, "CG"),
    ],
    "TYR": [
        _z("CG", "C", "CB", "CA", "N", 1.512, 113.9, _chi(1)),
        _z("CD1", "C", "CG", "CB", "CA", 1.387, 120.8, _chi(2)),
        _z("CD2", "C", "CG", "CB", "CA", 1.387, 120.8, _chi(2, 180)),
        _z("CE1", "C", "CD1", "CG", "CB", 1.389, 121.2, 180),
        _z("CE2", "C", "CD2", "CG", "CB", 1.389, 121.2, 180),
        _tri("CZ", "C", "CE1", 1.381, "CE2", 1.381, "CG"),
        _z("OH", "O", "CZ", "CE1", "CD1", 1.374, 120.1, 180),
    ],
    "TRP": [
        _z("CG", "C", "CB", "CA", "N", 1.498, 113.6, _chi(1)),
        _z("CD1", "C", "CG", "CB", "CA", 1.365, 127.0, _chi(2)),
        _z("CD2", "C", "CG", "CB", "CA", 1.433, 126.6, _chi(2, 180)),
        _z("NE1", "N", "CD1", "CG", "CB", 1.381, 110.1, 180),
        _tri("CE2", "C", "NE1", 1.370, "CD2", 1.409, "CG"),
        _z("CE3", "C", "CD2", "CG", "CB", 1.398, 133.9, 0),
        _z("CZ2", "C", "CE2", "NE1", "CD1", 1.394, 130.4, 180),
        _z("CZ3", "C", "CE3", "CD2", "CG", 1.382, 118.8, 180),
        _tri("CH2", "C", "CZ2", 1.368, "CZ3", 1.400, "CE2"),
    ],
    # Proline is not a Z-matrix: its ring closes on the backbone nitrogen. See
    # build_proline().
    "PRO": [],
}

# Ideal angles that the construction above does not fix (they come out of it),
# listed so a check can hold the result to them: [a, centre, c, degrees].
EXTRA_ANGLES = {
    "VAL": [["CG1", "CB", "CG2", 110.9]],
    "THR": [["OG1", "CB", "CG2", 109.3]],
    "ILE": [["CG1", "CB", "CG2", 110.7]],
    "LEU": [["CD1", "CG", "CD2", 110.8]],
    "ARG": [["NH1", "CZ", "NH2", 120.0]],
    "ASP": [["OD1", "CG", "OD2", 123.2]],
    "ASN": [["OD1", "CG", "ND2", 122.8]],
    "GLU": [["OE1", "CD", "OE2", 123.2]],
    "GLN": [["OE1", "CD", "NE2", 122.8]],
    "HIS": [["CD2", "CG", "ND1", 106.0], ["ND1", "CE1", "NE2", 110.1], ["CE1", "NE2", "CD2", 108.8],
            ["NE2", "CD2", "CG", 108.4]],
    "PHE": [["CD1", "CG", "CD2", 118.6], ["CD2", "CE2", "CZ", 120.0], ["CE1", "CZ", "CE2", 120.0],
            ["CG", "CD2", "CE2", 120.8]],
    "TYR": [["CD1", "CG", "CD2", 118.4], ["CD2", "CE2", "CZ", 119.6], ["CE1", "CZ", "CE2", 119.8],
            ["CG", "CD2", "CE2", 121.2], ["CD1", "CE1", "CZ", 119.6], ["CE2", "CZ", "OH", 120.1]],
    "TRP": [["CD1", "CG", "CD2", 106.3], ["NE1", "CE2", "CD2", 108.5], ["CE2", "CD2", "CG", 107.4],
            ["CE2", "CD2", "CE3", 118.7], ["NE1", "CE2", "CZ2", 130.4], ["CD2", "CE2", "CZ2", 121.1],
            ["CZ2", "CH2", "CZ3", 121.6], ["CE2", "CZ2", "CH2", 117.4], ["CE3", "CZ3", "CH2", 121.2],
            ["CD2", "CE3", "CZ3", 118.8], ["CZ3", "CH2", "CZ2", 121.6]],
}

# Proline: ideal bond lengths and angles, for the check and for the ring.
PRO = {
    "CA_CB": 1.531, "CB_CG": 1.495, "CG_CD": 1.502, "N_CD": 1.474,
    "C_N_CD": 125.0,   # previous C - N - CD
    "CA_N_CD": 111.7, "CA_CB_CG": 104.5, "CB_CG_CD": 106.1, "CG_CD_N": 103.2,
    "CHI1": 30,
}

# ---------------------------------------------------------------------------
# The rotamer library: staggered chi values, per residue.

P3 = [-60, 60, 180]
SWEEP = [-150, -120, -90, -60, -30, 0, 30, 60, 90, 120, 150, 180]
HALF = [-90, -60, -30, 0, 30, 60]
RING_HALF = [0, 30, 60, 90, 120, 150]

CHI_SETS = {
    "ALA": [], "GLY": [],
    "SER": [P3], "CYS": [P3], "VAL": [P3], "THR": [P3],
    "ILE": [P3, P3], "LEU": [P3, P3],
    "MET": [P3, P3, P3],
    "LYS": [P3, P3, P3, P3],
    "ARG": [P3, P3, P3, [-90, 90, 180]],
    "ASP": [P3, HALF],
    "ASN": [P3, SWEEP],
    "GLU": [P3, P3, HALF],
    "GLN": [P3, P3, SWEEP],
    "HIS": [P3, SWEEP],
    "PHE": [P3, RING_HALF],
    "TYR": [P3, RING_HALF],
    "TRP": [P3, SWEEP],
    "PRO": [],
}

# Chi2 of these is measured modulo 180 because the two ends of the group are the
# same chemical element: a phenyl ring flipped over is the same ring.
CHI_REPEATS = {"PHE": {2: 180}, "TYR": {2: 180}, "ASP": {2: 180}, "GLU": {3: 180}}

# A prior on chi1, as population fractions for gauche+ (+60), trans (180) and
# gauche- (-60): approximate trends recalled from published rotamer libraries, NOT
# fitted to the fixtures and NOT backbone-dependent.
CHI1_PRIOR = {
    "DEFAULT": {"p": 0.20, "t": 0.30, "m": 0.50},
    "VAL": {"p": 0.05, "t": 0.65, "m": 0.30},
    "ILE": {"p": 0.15, "t": 0.25, "m": 0.60},
    "LEU": {"p": 0.10, "t": 0.30, "m": 0.60},
    "THR": {"p": 0.50, "t": 0.10, "m": 0.40},
    "SER": {"p": 0.45, "t": 0.30, "m": 0.25},
    "CYS": {"p": 0.15, "t": 0.30, "m": 0.55},
}

# ---------------------------------------------------------------------------
# Compile each residue type once: atom indices, bonds, bond-separation matrix.

BACKBONE_NAMES = ["N", "CA", "C", "O"]
POLAR_ELEMENTS = frozenset({7, 8})
_NAN = float("nan")

_COMPILED = {}


class _Compiled:
    """One residue type, ready to build and score."""

    __slots__ = ("name", "names", "elements", "entries", "edges", "sep", "side_names", "chi_quads",
                 "library", "radius", "polar", "cb", "first_side", "index", "reach", "own_pairs")


def _compile(name):
    cached = _COMPILED.get(name)
    if cached is not None:
        return cached
    side = SIDE.get(name)
    if side is None:
        raise MutateError(f"{name} is not one of the 20 standard amino acids", "not_standard")
    names = list(BACKBONE_NAMES)
    elements = [7, 6, 6, 8]
    if name != "GLY":
        names.append("CB")
        elements.append(6)
    edges = [("N", "CA"), ("CA", "C"), ("C", "O")]
    if name != "GLY":
        edges.append(("CA", "CB"))
    if name == "PRO":
        names += ["CG", "CD"]
        elements += [6, 6]
        edges += [("CB", "CG"), ("CG", "CD"), ("CD", "N")]
    for row in side:
        names.append(row["name"])
        elements.append(element_index(row["element"]))
        if row["kind"] == "z":
            edges.append((row["parent"], row["name"]))
        else:
            edges += [(row["a"], row["name"]), (row["b"], row["name"])]
    index = {nm: k for k, nm in enumerate(names)}

    def at(n):
        if n not in index:
            raise RuntimeError(f"mutate.py table error: {name} has no atom {n}")
        return index[n]

    entries = []
    quads = {}
    for row in side:
        if row["kind"] == "z":
            angle = row["angle"] * math.pi / 180
            torsion = row["torsion"]
            is_chi = isinstance(torsion, tuple)
            entries.append({
                "kind": "z", "index": at(row["name"]), "parent": at(row["parent"]),
                "angle_with": at(row["angle_with"]), "torsion_with": at(row["torsion_with"]),
                "length": row["length"], "cos": math.cos(angle), "sin": math.sin(angle),
                "chi": torsion[1] - 1 if is_chi else -1,
                "offset": (torsion[2] if is_chi else torsion) * math.pi / 180,
            })
            if is_chi and torsion[2] == 0:
                quads[torsion[1] - 1] = [row["torsion_with"], row["angle_with"], row["parent"],
                                         row["name"]]
        else:
            entries.append({"kind": "tri", "index": at(row["name"]), "a": at(row["a"]),
                            "rA": row["rA"], "b": at(row["b"]), "rB": row["rB"],
                            "ref": at(row["ref"])})
    chi_quads = [quads[k] for k in sorted(quads)]
    if name == "PRO":
        chi_quads += [["N", "CA", "CB", "CG"], ["CA", "CB", "CG", "CD"]]

    # Bond separation over the residue (and its O): breadth first from each atom.
    n = len(names)
    sep = [[99] * n for _ in range(n)]
    adjacency = [[] for _ in range(n)]
    for a, b in edges:
        adjacency[at(a)].append(at(b))
        adjacency[at(b)].append(at(a))
    for s in range(n):
        sep[s][s] = 0
        queue = [s]
        head = 0
        while head < len(queue):
            u = queue[head]
            head += 1
            for v in adjacency[u]:
                if sep[s][v] == 99:
                    sep[s][v] = sep[s][u] + 1
                    queue.append(v)

    c = _Compiled()
    c.name = name
    c.names = names
    c.elements = elements
    c.entries = entries
    c.edges = edges
    c.sep = sep
    c.side_names = names[len(BACKBONE_NAMES):]
    c.chi_quads = chi_quads
    c.library = _rotamer_library(name)
    c.radius = [VDW_RADII[e] for e in elements]
    c.polar = [1 if e in POLAR_ELEMENTS else 0 for e in elements]
    c.cb = -1 if name == "GLY" else names.index("CB")
    c.first_side = len(BACKBONE_NAMES)
    c.index = index
    c.reach = _reach_bound(c, side)
    c.own_pairs = {}
    _COMPILED[name] = c
    return c


def _rotamer_library(name):
    sets = CHI_SETS.get(name) or []
    if not sets:
        return [[]]
    return [list(combo) for combo in itertools.product(*sets)]


def _reach_bound(c, side):
    """An upper bound, from the bond lengths alone, on how far from CA any atom
    of this residue's side chain can be: the sum of the bond lengths along the
    path from CA. It only lets a scan skip neighbours that no atom can reach, so
    it has to be a bound and never an estimate."""
    length = {"CA": 0.0}
    if c.name != "GLY":
        length["CB"] = CB_GEOMETRY[c.name][0]
    if c.name == "PRO":
        # CD is placed off the backbone nitrogen; CG is a bond from CB.
        length["N"] = 1.47
        length["CD"] = length["N"] + PRO["N_CD"]
        length["CG"] = length["CB"] + PRO["CB_CG"]
    for row in side:
        if row["kind"] == "z":
            length[row["name"]] = length[row["parent"]] + row["length"]
        else:
            length[row["name"]] = min(length[row["a"]] + row["rA"], length[row["b"]] + row["rB"])
    return max(length.values())


def ideal_geometry(name):
    """The ideal bonds and angles of a residue type: what a check measures against."""
    c = _compile(name)
    bonds = []
    angles = []
    if name != "GLY":
        d, a1, a2 = CB_GEOMETRY[name]
        bonds.append(["CA", "CB", d])
        angles += [["N", "CA", "CB", a1], ["C", "CA", "CB", a2]]
    if name == "PRO":
        bonds += [["CB", "CG", PRO["CB_CG"]], ["CG", "CD", PRO["CG_CD"]], ["CD", "N", PRO["N_CD"]]]
        angles += [["CA", "CB", "CG", PRO["CA_CB_CG"]], ["CB", "CG", "CD", PRO["CB_CG_CD"]],
                   ["CG", "CD", "N", PRO["CG_CD_N"]], ["CA", "N", "CD", PRO["CA_N_CD"]]]
    for row in SIDE[name]:
        if row["kind"] == "z":
            bonds.append([row["parent"], row["name"], row["length"]])
            angles.append([row["angle_with"], row["parent"], row["name"], row["angle"]])
        else:
            bonds += [[row["a"], row["name"], row["rA"]], [row["b"], row["name"], row["rB"]]]
    angles += [list(extra) for extra in EXTRA_ANGLES.get(name, [])]
    return {"bonds": bonds, "angles": angles, "atoms": list(c.side_names),
            "chi": [list(q) for q in c.chi_quads]}


def side_chain_names(name):
    """Names of the atoms a residue type has beyond the backbone, in PDB order."""
    return list(_compile(name).side_names)


def chi_definitions(name):
    """The chi angles (as atom quadruples) of a residue type."""
    return [list(q) for q in _compile(name).chi_quads]


# ---------------------------------------------------------------------------
# Small vector arithmetic on flat coordinate lists.

RAD = math.pi / 180


def _nerf(W, d, a, b, c, length, cos_t, sin_t, torsion):
    ax, ay, az = W[3 * a], W[3 * a + 1], W[3 * a + 2]
    bx, by, bz = W[3 * b], W[3 * b + 1], W[3 * b + 2]
    cx, cy, cz = W[3 * c], W[3 * c + 1], W[3 * c + 2]
    ux, uy, uz = cx - bx, cy - by, cz - bz
    ul = math.hypot(ux, uy, uz)
    ux /= ul
    uy /= ul
    uz /= ul
    abx, aby, abz = bx - ax, by - ay, bz - az
    nx = aby * uz - abz * uy
    ny = abz * ux - abx * uz
    nz = abx * uy - aby * ux
    nl = math.hypot(nx, ny, nz)
    nx /= nl
    ny /= nl
    nz /= nl
    mx = ny * uz - nz * uy
    my = nz * ux - nx * uz
    mz = nx * uy - ny * ux
    d1 = -length * cos_t
    d2 = length * sin_t * math.cos(torsion)
    d3 = length * sin_t * math.sin(torsion)
    W[3 * d] = cx + d1 * ux + d2 * mx + d3 * nx
    W[3 * d + 1] = cy + d1 * uy + d2 * my + d3 * ny
    W[3 * d + 2] = cz + d1 * uz + d2 * mz + d3 * nz


def _trilaterate(W, d, a, r_a, b, r_b, ref):
    ax, ay, az = W[3 * a], W[3 * a + 1], W[3 * a + 2]
    ex, ey, ez = W[3 * b] - ax, W[3 * b + 1] - ay, W[3 * b + 2] - az
    D = math.hypot(ex, ey, ez)
    ex /= D
    ey /= D
    ez /= D
    along = (r_a * r_a - r_b * r_b + D * D) / (2 * D)
    h2 = r_a * r_a - along * along
    h = math.sqrt(h2) if h2 > 0 else 0
    vx, vy, vz = W[3 * ref] - ax, W[3 * ref + 1] - ay, W[3 * ref + 2] - az
    dot = vx * ex + vy * ey + vz * ez
    vx -= dot * ex
    vy -= dot * ey
    vz -= dot * ez
    vl = math.hypot(vx, vy, vz) or 1
    vx /= vl
    vy /= vl
    vz /= vl
    W[3 * d] = ax + along * ex - h * vx
    W[3 * d + 1] = ay + along * ey - h * vy
    W[3 * d + 2] = az + along * ez - h * vz


def _cross(u, v):
    return [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]


def _dot(u, v):
    return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]


def dihedral_of(p1, p2, p3, p4):
    """The angle about p2-p3, in degrees, in (-180, 180]; the convention of
    stereo.js. None where the four points do not define one."""
    b1 = [p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]]
    b2 = [p3[0] - p2[0], p3[1] - p2[1], p3[2] - p2[2]]
    b3 = [p4[0] - p3[0], p4[1] - p3[1], p4[2] - p3[2]]
    n1 = _cross(b1, b2)
    n2 = _cross(b2, b3)
    length = math.hypot(b2[0], b2[1], b2[2])
    if not length:
        return None
    x = _dot(n1, n2)
    y = _dot(_cross(n1, n2), b2) / length
    if not x and not y:
        return None
    return math.atan2(y, x) * 180 / math.pi


def _point_at(W, k):
    return [W[3 * k], W[3 * k + 1], W[3 * k + 2]]


def _distance_of(W, a, b):
    return math.hypot(W[3 * a] - W[3 * b], W[3 * a + 1] - W[3 * b + 1], W[3 * a + 2] - W[3 * b + 2])


# Handedness of the beta carbon. L-amino acids have CB on the +(N-CA x C-CA) side;
# D-amino acids on the other. THIS SIGN IS THE ONE THAT IS EASY TO MIRROR, and
# tools/check_mutate.py measures it against every non-glycine crystal CB.
CB_HAND = 1


def _place_cb(W, name, cb):
    """The beta carbon from N, CA and C alone: `length` from CA, at `angle_n` to N
    and `angle_c` to C, on the L side. Writes into W[3*cb..]."""
    length, angle_n, angle_c = CB_GEOMETRY[name]
    ux, uy, uz = W[0] - W[3], W[1] - W[4], W[2] - W[5]
    vx, vy, vz = W[6] - W[3], W[7] - W[4], W[8] - W[5]
    ul = math.hypot(ux, uy, uz)
    vl = math.hypot(vx, vy, vz)
    ux /= ul
    uy /= ul
    uz /= ul
    vx /= vl
    vy /= vl
    vz /= vl
    c = ux * vx + uy * vy + uz * vz
    k1 = math.cos(angle_n * RAD)
    k2 = math.cos(angle_c * RAD)
    det = 1 - c * c
    p = (k1 - k2 * c) / det
    q = (k2 - k1 * c) / det
    in_plane = p * p + q * q + 2 * p * q * c
    r = CB_HAND * math.sqrt(max(0, (1 - in_plane) / det))
    wx = p * ux + q * vx + r * (uy * vz - uz * vy)
    wy = p * uy + q * vy + r * (uz * vx - ux * vz)
    wz = p * uz + q * vz + r * (ux * vy - uy * vx)
    W[3 * cb] = W[3] + length * wx
    W[3 * cb + 1] = W[4] + length * wy
    W[3 * cb + 2] = W[5] + length * wz


def _load_backbone(W, bb):
    for k in range(4):
        p = bb.get(BACKBONE_NAMES[k]) or [_NAN, _NAN, _NAN]
        W[3 * k], W[3 * k + 1], W[3 * k + 2] = p[0], p[1], p[2]


def build_side_chain(name, bb, chis=()):
    """Place the side chain of `name` on a backbone, at the given chi angles
    (degrees). `bb` is `{N, CA, C, O?}`, each an [x, y, z]. Returns
    `{names, W}`: atom names and a flat coordinate list, backbone first. Not for
    proline, whose ring needs the previous residue: see `build_proline`."""
    if name == "PRO":
        raise MutateError("proline has no free chi angles: its ring closes on the backbone nitrogen, "
                          "so it is built by buildProline", "use_buildProline")
    c = _compile(name)
    W = [0.0] * (3 * len(c.names))
    _load_backbone(W, bb)
    _fill_side_chain(c, W, chis)
    return {"names": list(c.names), "W": W}


def _fill_side_chain(c, W, chis):
    if c.cb >= 0:
        _place_cb(W, c.name, c.cb)
    for e in c.entries:
        if e["kind"] == "tri":
            _trilaterate(W, e["index"], e["a"], e["rA"], e["b"], e["rB"], e["ref"])
        else:
            # A chi that was not given is NaN, as on the page: the atoms that depend on
            # it come out NaN, and the ones that do not (CB) are still right.
            k = e["chi"]
            torsion = ((chis[k] if k < len(chis) else _NAN) * RAD if k >= 0 else 0) + e["offset"]
            _nerf(W, e["index"], e["torsion_with"], e["angle_with"], e["parent"], e["length"],
                  e["cos"], e["sin"], torsion)


def build_proline(bb, prev=None):
    """Proline: CB off the backbone like any residue, CD off the previous carbonyl
    (or, with no previous residue, off an assumed phi of -65), and CG where the
    five-membered ring closes -- 1.495 A from CB and 1.502 A from CD. There are two
    such places, the two puckers; chi1 is about +30 for one and -30 for the other.
    If the ring cannot close at all, `open` says by how much."""
    c = _compile("PRO")
    W = [0.0] * (3 * len(c.names))
    _load_backbone(W, bb)
    CB, CG, CD = c.index["CB"], c.index["CG"], c.index["CD"]
    _place_cb(W, "PRO", CB)
    cos_cn = math.cos(PRO["C_N_CD"] * RAD)
    sin_cn = math.sin(PRO["C_N_CD"] * RAD)
    if prev:
        V = [0.0] * 12
        V[0:3] = prev["CA"]
        V[3:6] = prev["C"]
        V[6:9] = bb["N"]
        _nerf(V, 3, 0, 1, 2, PRO["N_CD"], cos_cn, sin_cn, 0)
        W[3 * CD], W[3 * CD + 1], W[3 * CD + 2] = V[9], V[10], V[11]
    else:
        cos_a = math.cos(PRO["CA_N_CD"] * RAD)
        sin_a = math.sin(PRO["CA_N_CD"] * RAD)
        _nerf(W, CD, 2, 1, 0, PRO["N_CD"], cos_a, sin_a, (-65 + 180) * RAD)
    # CG on the circle of points CB_CG from CB and CG_CD from CD.
    D = _distance_of(W, CB, CD)
    ex = (W[3 * CD] - W[3 * CB]) / D
    ey = (W[3 * CD + 1] - W[3 * CB + 1]) / D
    ez = (W[3 * CD + 2] - W[3 * CB + 2]) / D
    along = (PRO["CB_CG"] ** 2 - PRO["CG_CD"] ** 2 + D * D) / (2 * D)
    h2 = PRO["CB_CG"] ** 2 - along * along
    opened = math.sqrt(-h2) if h2 < 0 else 0
    h = math.sqrt(h2) if h2 > 0 else 0
    # Reference direction: away from CA.
    vx, vy, vz = W[3 * CB] - W[3], W[3 * CB + 1] - W[4], W[3 * CB + 2] - W[5]
    dot = vx * ex + vy * ey + vz * ez
    vx -= dot * ex
    vy -= dot * ey
    vz -= dot * ez
    vl = math.hypot(vx, vy, vz) or 1
    vx /= vl
    vy /= vl
    vz /= vl
    wx, wy, wz = ey * vz - ez * vy, ez * vx - ex * vz, ex * vy - ey * vx

    def at(t):
        ct = math.cos(t * RAD)
        st = math.sin(t * RAD)
        return [
            W[3 * CB] + along * ex + h * (ct * vx + st * wx),
            W[3 * CB + 1] + along * ey + h * (ct * vy + st * wy),
            W[3 * CB + 2] + along * ez + h * (ct * vz + st * wz),
        ]

    def ring_angles_at(g):
        def P(k):
            return g if k == "CG" else _point_at(W, c.index[k])

        def ang(u, v, w):
            a, b, cc = P(u), P(v), P(w)
            x = [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
            y = [cc[0] - b[0], cc[1] - b[1], cc[2] - b[2]]
            cosv = (x[0] * y[0] + x[1] * y[1] + x[2] * y[2]) / (math.hypot(*x) * math.hypot(*y))
            return math.acos(max(-1, min(1, cosv))) / RAD

        return {"CA_CB_CG": ang("CA", "CB", "CG"), "CB_CG_CD": ang("CB", "CG", "CD"),
                "CG_CD_N": ang("CG", "CD", "N"), "CA_N_CD": ang("CA", "N", "CD")}

    def strain_of(angles):
        return max(abs(angles["CA_CB_CG"] - PRO["CA_CB_CG"]), abs(angles["CB_CG_CD"] - PRO["CB_CG_CD"]),
                   abs(angles["CG_CD_N"] - PRO["CG_CD_N"]), abs(angles["CA_N_CD"] - PRO["CA_N_CD"]))

    # Two puckers: the least-strained place for CG on each side of the ring plane.
    puckers = []
    for lo, hi in ((0.5, 90), (-90, -0.5)):
        best_t, best_strain = lo, math.inf
        t = lo
        while t <= hi:
            angles = ring_angles_at(at(t))
            strain = strain_of(angles) + 0.01 * (angles["CA_CB_CG"] - PRO["CA_CB_CG"]) ** 2
            if strain < best_strain:
                best_strain, best_t = strain, t
            t += 0.5
        g = at(best_t)
        P_ = list(W)
        P_[3 * CG], P_[3 * CG + 1], P_[3 * CG + 2] = g
        angles = ring_angles_at(g)
        puckers.append({"W": P_, "strain": strain_of(angles), "angles": angles})
    angle_at_cg = math.acos(max(-1, min(1, (PRO["CB_CG"] ** 2 + PRO["CG_CD"] ** 2 - D * D)
                                        / (2 * PRO["CB_CG"] * PRO["CG_CD"])))) / RAD
    return {"names": list(c.names), "puckers": puckers, "open": opened, "ringAngle": angle_at_cg,
            "cbToCd": D}


# ---------------------------------------------------------------------------
# Thresholds.

MUTATE_DEFAULTS = {
    # Atoms within this distance of CA are the neighbours a new side chain can meet.
    "shell": 12.0,
    # Two heavy atoms clash when closer than the sum of their radii minus this.
    "slack": 0.4,
    # ... except a nitrogen/oxygen pair, which clashes only inside this.
    "polar_contact": 2.5,
    # Metal ions are this big, so that coordination is not a clash.
    "ion_radius": 0.6,
    # Atoms this many bonds apart or fewer are not a clash.
    "bond_separation": 3,
    # Score: each square angstrom of intrusion costs this much ...
    "repulsion": 10,
    # ... each neighbour atom in contact earns this much (never counted in `score`) ...
    "attraction": 0.04,
    # ... flat out to this far beyond contact distance, fading to zero at `contact_cut`.
    "attraction_flat": 0.8,
    "contact_cut": 5.0,
    # ... and the rotamer prior, per unit of -ln(population).
    "prior": 0.3,
    # A clash this deep (van der Waals overlap, A) is worth a warning.
    "severe_overlap": 1.0,
    # Residues with atoms this close to the side chain count as in contact.
    "contact_distance": 4.0,
    # Proline allows phi in this range (deg).
    "pro_phi_min": -100,
    "pro_phi_max": -40,
    # A positive phi this far from +-180 is the left-handed region (stereo.js).
    "positive_phi_margin": 30,
    # A ligand atom this close is a ligand contact; a metal this close is coordinated.
    "ligand_contact": 4.0,
    "metal_distance": 3.2,
    # Proline ring: how far the angle at CG may sit from its ideal before it is strained.
    "pro_ring_strain": 12,
    # After the best staggered rotamer is chosen, each chi may move this far (deg) to
    # relieve overlap. 0 turns the polish off and leaves exactly the staggered library.
    "refine_range": 20,
    # Rows returned per list.
    "limit": 40,
}


def _thresholds_from(options):
    given = []
    t = dict(MUTATE_DEFAULTS)
    for key in MUTATE_DEFAULTS:
        if options and options.get(key) is not None:
            t[key] = options[key]
            given.append(key)
    return t, given


def _echo_thresholds(t, given):
    out = {key: t[key] for key in MUTATE_DEFAULTS}
    out["given"] = list(given)
    out["note"] = ("CONVENTIONS, not measurements: the overlap rule, the radii, the rotamer set, the "
                   "weights and the proline range are choices made here and stated. The only "
                   "evidence behind them is the crystal-structure comparison in "
                   "tools/check_mutate.mjs.")
    return out


MODEL_CAVEAT = ("A side chain placed on a fixed backbone: a MODEL, not a prediction. "
                "The backbone did not move and nothing was minimised, so this says nothing about "
                "folding, stability, binding or function. A side chain that fits here can still "
                "destabilise the protein, and one that clashes here may be fine once the backbone "
                "relaxes.")


# ---------------------------------------------------------------------------
# The structure model: a port of web/src/core/structure.js and io/pdb.js, as far
# as a swap needs them (atoms, residues, chains, kinds, links; no secondary
# structure, entities or CONECT).

UNKNOWN, PROTEIN, NUCLEIC, WATER, ION, LIGAND = 0, 1, 2, 3, 4, 5
KIND_NAMES = ["unknown", "protein", "nucleic", "water", "ion", "ligand"]

_AMINO_NAMES = frozenset(
    ("ALA ARG ASN ASP CYS GLN GLU GLY HIS ILE LEU LYS MET PHE PRO SER THR TRP TYR VAL "
     "MSE SEC PYL ASX GLX UNK HYP CSO PTR SEP TPO KCX LLP MLY CME CSD OCS SAC ACE NME").split(" "))
_NUCLEIC_NAMES = frozenset(
    ("A C G U I DA DC DG DT DU DI +A +C +G +U RA RC RG RU 1MA 5MC OMC 5MU 7MG G7M PSU 2MG H2U")
    .split(" "))
_WATER_NAMES = frozenset(["HOH", "DOD", "WAT", "H2O", "TIP", "TIP3", "SOL"])
_ION_NAMES = frozenset(
    ("NA K MG CA ZN FE FE2 FE3 MN CU CU1 CO NI CD HG CL BR IOD F IO3 SO4 PO4 CS RB SR BA AU AG PT LI AL")
    .split(" "))

_NEXT_ID = [1]


class Residue:
    """One residue: its atoms are `start..end` inclusive in the structure's arrays."""

    __slots__ = ("name", "seq", "ins_code", "chain_index", "chain_id", "start", "end", "kind",
                 "hetero", "link_next", "ca", "c", "n", "o", "cb", "p", "c3", "c1", "o3", "base",
                 "index")

    def __init__(self, name, seq, ins_code, chain_id, start, hetero, index):
        self.name = name
        self.seq = seq
        self.ins_code = ins_code
        self.chain_index = 0
        self.chain_id = chain_id
        self.start = start
        self.end = start
        self.kind = UNKNOWN
        self.hetero = hetero
        self.link_next = False
        self.ca = self.c = self.n = self.o = self.cb = self.p = self.c3 = self.c1 = self.o3 = -1
        self.base = -1
        self.index = index


class Chain:
    __slots__ = ("id", "index", "residue_start", "residue_end", "kind")

    def __init__(self, id_, index, residue_start):
        self.id = id_
        self.index = index
        self.residue_start = residue_start
        self.residue_end = residue_start
        self.kind = UNKNOWN


class PdbStructure:
    """Atoms in flat lists (coordinates rounded to float32, as the page keeps them),
    residues and chains as objects."""

    def __init__(self, name="structure"):
        self.id = _NEXT_ID[0]
        _NEXT_ID[0] += 1
        self.name = name
        self.title = ""
        self.format = "pdb"
        self.atom_count = 0
        self.x = []
        self.y = []
        self.z = []
        self.element = []
        self.b_factor = []
        self.occupancy = []
        self.serial = []
        self.atom_name = []
        self.alt_loc = []
        self.residue_index = []
        self.residues = []
        self.chains = []
        # Where each atom came from, when the structure was read from text: the line
        # number in the text. Used by `mutate_pdb_text`; None for a built structure.
        self.source_line = None

    def residue_of_atom(self, i):
        return self.residues[self.residue_index[i]]

    def atom_in_residue(self, res, name):
        """Index of the first atom named `name` in a residue, or -1."""
        names = self.atom_name
        for i in range(res.start, res.end + 1):
            if names[i] == name:
                return i
        return -1


class _Builder:
    """Atoms arrive grouped by residue, which is true for every real file."""

    def __init__(self, name="structure"):
        self.structure = PdbStructure(name)
        self.x, self.y, self.z = [], [], []
        self.element, self.b_factor, self.occupancy = [], [], []
        self.serial, self.atom_name, self.alt_loc = [], [], []
        self.residue_index = []
        self.residues = []
        self.source_line = []
        self._prev_key = None

    def add_atom(self, a):
        chain_id = a["chainId"].strip() if a.get("chainId") and a["chainId"].strip() else "A"
        raw_name = a.get("resName")
        res_name = (raw_name if raw_name else "UNK").strip().upper()
        ins_code = a.get("insCode") or " "
        key = (chain_id, a["resSeq"], ins_code, res_name)
        if key != self._prev_key:
            self._prev_key = key
            self.residues.append(Residue(res_name, _to_int32(a["resSeq"]), ins_code, chain_id,
                                         len(self.x), bool(a.get("hetero")), len(self.residues)))
        res = self.residues[-1]
        i = len(self.x)
        res.end = i
        name = (a.get("name") or "").strip()
        polymerish = res_name in _AMINO_NAMES or res_name in _NUCLEIC_NAMES
        symbol = a.get("element")
        if symbol and symbol.strip():
            elem = element_index(symbol)
        else:
            elem = guess_element(name, polymerish)
        if elem == 0:
            elem = guess_element(name, polymerish)
        self.x.append(a["x"])
        self.y.append(a["y"])
        self.z.append(a["z"])
        self.element.append(elem)
        self.b_factor.append(0 if a.get("bFactor") is None else a["bFactor"])
        self.occupancy.append(1 if a.get("occupancy") is None else a["occupancy"])
        self.serial.append(i + 1 if a.get("serial") is None else a["serial"])
        self.atom_name.append(name)
        alt = a.get("altLoc")
        self.alt_loc.append(alt.strip() if alt and alt.strip() else "")
        self.residue_index.append(len(self.residues) - 1)
        self.source_line.append(a.get("line"))

    def finish(self):
        s = self.structure
        s.atom_count = len(self.x)
        s.x = _f32_list(self.x)
        s.y = _f32_list(self.y)
        s.z = _f32_list(self.z)
        s.element = self.element
        s.b_factor = _f32_list(self.b_factor)
        s.occupancy = _f32_list(self.occupancy)
        s.serial = self.serial
        s.atom_name = self.atom_name
        s.alt_loc = self.alt_loc
        s.residue_index = self.residue_index
        s.residues = self.residues
        s.source_line = self.source_line if any(v is not None for v in self.source_line) else None
        _build_chains(s)
        _classify_residues(s)
        _link_polymer(s)
        _classify_chains(s)
        return s


def _to_int32(value):
    value = int(value) & 0xFFFFFFFF
    return value - 0x100000000 if value >= 0x80000000 else value


def _build_chains(s):
    s.chains = []
    current = None
    for r, res in enumerate(s.residues):
        if current is None or current.id != res.chain_id:
            current = Chain(res.chain_id, len(s.chains), r)
            s.chains.append(current)
        current.residue_end = r
        res.chain_index = current.index


def _classify_residues(s):
    for res in s.residues:
        for i in range(res.start, res.end + 1):
            nm = s.atom_name[i]
            if nm == "CA":
                res.ca = i
            elif nm == "C":
                res.c = i
            elif nm == "N":
                res.n = i
            elif nm in ("O", "OXT"):
                if res.o < 0:
                    res.o = i
            elif nm == "CB":
                res.cb = i
            elif nm == "P":
                res.p = i
            elif nm in ("C3'", "C3*"):
                res.c3 = i
            elif nm in ("C1'", "C1*"):
                res.c1 = i
            elif nm in ("O3'", "O3*"):
                res.o3 = i
            elif nm == "N1":
                if res.base < 0:
                    res.base = i
            elif nm == "N9":
                res.base = i
        if res.name in _WATER_NAMES:
            res.kind = WATER
        elif res.ca >= 0 and res.c >= 0 and res.n >= 0:
            res.kind = PROTEIN
        elif res.c3 >= 0 or (res.p >= 0 and res.c1 >= 0):
            res.kind = NUCLEIC
        elif res.name in _AMINO_NAMES:
            res.kind = PROTEIN
        elif res.name in _NUCLEIC_NAMES:
            res.kind = NUCLEIC
        elif res.end == res.start and res.name in _ION_NAMES:
            res.kind = ION
        else:
            res.kind = LIGAND


def _classify_chains(s):
    for c in s.chains:
        counts = [0] * 6
        for r in range(c.residue_start, c.residue_end + 1):
            counts[s.residues[r].kind] += 1
        best = UNKNOWN
        if counts[PROTEIN] > 0 or counts[NUCLEIC] > 0:
            best = PROTEIN if counts[PROTEIN] >= counts[NUCLEIC] else NUCLEIC
        else:
            best_count = -1
            for k in range(1, len(counts)):
                if counts[k] > best_count:
                    best_count, best = counts[k], k
        c.kind = best


def _dist2(s, i, j):
    dx, dy, dz = s.x[i] - s.x[j], s.y[i] - s.y[j], s.z[i] - s.z[j]
    return dx * dx + dy * dy + dz * dz


def _link_polymer(s):
    """Mark residues that are covalently continuous with the next one."""
    for r in range(len(s.residues) - 1):
        a, b = s.residues[r], s.residues[r + 1]
        if a.chain_index != b.chain_index or a.kind != b.kind:
            continue
        if a.kind == PROTEIN and a.c >= 0 and b.n >= 0:
            a.link_next = _dist2(s, a.c, b.n) < 2.6 * 2.6
        elif a.kind == PROTEIN and a.ca >= 0 and b.ca >= 0:
            a.link_next = _dist2(s, a.ca, b.ca) < 4.5 * 4.5
        elif a.kind == NUCLEIC and a.o3 >= 0 and b.p >= 0:
            a.link_next = _dist2(s, a.o3, b.p) < 2.6 * 2.6
        elif a.kind == NUCLEIC and a.c3 >= 0 and b.c3 >= 0:
            a.link_next = _dist2(s, a.c3, b.c3) < 8.0 * 8.0


# --- reading PDB text, the way io/pdb.js does ------------------------------


def _is_cif(text):
    head = text[:4096]
    return head.lstrip().startswith("data_") or "_atom_site." in head


def pdb_atom_lines(text):
    """`(lines, atoms)`: the text split on newlines, and for each line that
    `parsePDB` would read as an atom, `(line_number, record)`. A line is read when
    it is ATOM or HETATM, at least 54 characters, in the first model, and its
    alternate location is blank, A or 1. The same walk drives the reader and
    `mutate_pdb_text`, so what one reads is what the other rewrites."""
    lines = text.split("\n")
    atoms = []
    model = 0
    for number, raw in enumerate(lines):
        line = raw[:-1] if raw.endswith("\r") else raw
        if len(line) < 6:
            continue
        record = line[:6]
        if record in ("ATOM  ", "HETATM"):
            if model > 1 or len(line) < 54:
                continue
            alt = line[16]
            if alt not in (" ", "A", "1"):
                continue
            atoms.append(number)
        elif record == "MODEL ":
            model = _parse_int(line[10:14], model + 1)
    return lines, atoms


def read_structure(source, name="structure"):
    """A `PdbStructure` from PDB text, mmCIF text (converted to PDB atom records by
    `proteincad.design.as_pdb`, the route the design tools use) or a structure
    already read. A `proteincad.structure.Structure` is refused: see the module
    header."""
    if isinstance(source, PdbStructure):
        return source
    if not isinstance(source, str):
        raise MutateError(
            "a structure here is PDB or mmCIF text, or what `read_structure` made of it: "
            "`proteincad.structure.Structure` does not keep the insertion codes, serials, B-factors "
            "and alternate locations that writing a swap back needs", "bad_input")
    text = _as_pdb_text(source, name)
    lines, atoms = pdb_atom_lines(text)
    builder = _Builder(name)
    s = builder.structure
    atom_index = 0
    titles = []
    for number, raw in enumerate(lines):
        line = raw[:-1] if raw.endswith("\r") else raw
        if len(line) < 6:
            continue
        record = line[:6]
        if record == "TITLE ":
            part = line[10:].strip()
            if part:
                titles.append(part)
        elif record == "HEADER":
            code = line[62:66].strip()
            if code:
                s.name = code
    for number in atoms:
        line = lines[number]
        if line.endswith("\r"):
            line = line[:-1]
        builder.add_atom({
            "serial": _parse_int(line[6:11], atom_index + 1),
            "name": line[12:16],
            "altLoc": line[16],
            "resName": line[17:20],
            "chainId": line[20:22].strip() or "A",
            "resSeq": _parse_int(line[22:26], 0),
            "insCode": line[26] if len(line) > 26 and line[26] else " ",
            "x": _parse_float(line[30:38]),
            "y": _parse_float(line[38:46]),
            "z": _parse_float(line[46:54]),
            "occupancy": _parse_float(line[54:60], 1) if len(line) >= 60 else 1,
            "bFactor": _parse_float(line[60:66], 0) if len(line) >= 66 else 0,
            "element": line[76:78] if len(line) >= 78 else "",
            "hetero": line[:6] == "HETATM",
            "line": number,
        })
        atom_index += 1
    out = builder.finish()
    out.title = re.sub(r"\s+", " ", " ".join(titles)).strip()
    return out


def _as_pdb_text(text, name):
    """PDB text as it is; mmCIF converted by `design.as_pdb`. The conversion only
    exists in `design`, imported late: that module is large and most callers have PDB."""
    if _is_cif(text):
        try:
            from . import design
            return design.as_pdb(text, name)
        except ValueError as error:
            raise MutateError(str(error), "bad_input") from error
    return text


# ---------------------------------------------------------------------------
# Reading a site out of a structure.

NONMETAL = frozenset({1, 5, 6, 7, 8, 9, 14, 15, 16, 17, 33, 34, 35, 53})
# Residue names that are a position without a chemistry: "unknown atom or ion",
# "unknown ligand". 5PTI has one 2.3 A from a tyrosine ring; it is an unassigned
# density, not an obstacle, so it is treated like a water.
PLACEHOLDER = frozenset({"UNX", "UNL", "UNK_"})
MODIFIED = frozenset(["MSE", "SEC", "PYL", "HYP", "CSO", "PTR", "SEP", "TPO", "KCX", "LLP",
                      "MLY", "CME", "CSD", "OCS", "SAC", "ACE", "NME"])
_BACKBONE5 = ("N", "CA", "C", "O", "OXT")


def _label_of(s, res):
    chain = s.chains[res.chain_index] if res.chain_index < len(s.chains) else None
    return f"{chain.id if chain else '?'}-{res.seq}{res.ins_code.strip()}"


def _who_is(s, res, atom):
    chain = s.chains[res.chain_index] if res.chain_index < len(s.chains) else None
    return {"chain": chain.id if chain else "?", "number": res.seq,
            "insertion": res.ins_code.strip(), "name": res.name, "atom": atom}


def _atom_in(s, res, name):
    names = s.atom_name
    for i in range(res.start, res.end + 1):
        if names[i] == name:
            return i
    return -1


def _dihedral(s, a, b, c, d):
    """stereo.js's `dihedral`: the angle about b-c in degrees, or None."""
    b1 = [s.x[b] - s.x[a], s.y[b] - s.y[a], s.z[b] - s.z[a]]
    b2 = [s.x[c] - s.x[b], s.y[c] - s.y[b], s.z[c] - s.z[b]]
    b3 = [s.x[d] - s.x[c], s.y[d] - s.y[c], s.z[d] - s.z[c]]
    n1 = _cross(b1, b2)
    n2 = _cross(b2, b3)
    length = math.hypot(b2[0], b2[1], b2[2])
    if not length:
        return None
    b2hat = [v / length for v in b2]
    x = _dot(n1, n2)
    y = _dot(_cross(n1, n2), b2hat)
    if not x and not y:
        return None
    return (math.atan2(y, x) * 180) / math.pi


def _separation_from(s, res, link_atom):
    """Bond separation inside a neighbouring residue, from the atom that joins the
    peptide bond. Bonds are perceived the way bonds.js does: covalent radii plus 0.45 A."""
    atoms = [i for i in range(res.start, res.end + 1) if s.element[i] != ELEMENT_H]
    out = {link_atom: 0}
    queue = [link_atom]
    head = 0
    x, y, z, element = s.x, s.y, s.z, s.element
    while head < len(queue):
        u = queue[head]
        head += 1
        for v in atoms:
            if v in out:
                continue
            cut = COVALENT_RADII[element[u]] + COVALENT_RADII[element[v]] + 0.45
            dx, dy, dz = x[u] - x[v], y[u] - y[v], z[u] - z[v]
            d2 = dx * dx + dy * dy + dz * dz
            if d2 > cut * cut or d2 < 0.16:
                continue
            out[v] = out[u] + 1
            queue.append(v)
    return out


class _Neighbours:
    """Every heavy atom within the shell of CA, ions and ligands included, waters
    kept apart, as parallel lists (and as tuples, which is what scoring walks)."""

    def __init__(self):
        self.x, self.y, self.z, self.radius = [], [], [], []
        self.polar, self.residue, self.atom, self.link, self.sep = [], [], [], [], []
        self.tuples = []

    @property
    def count(self):
        return len(self.x)


class Site:
    """Everything about the surroundings of one residue that a swap needs, read
    once so that scanning nineteen alternatives does not read it nineteen times."""

    def __init__(self):
        self._pruned = {}

    def neighbour_tuples(self, c):
        """The neighbours a side chain of type `c` can meet: all of them, less the
        ones farther from CA than the longest side chain could reach plus the
        distance at which a contact stops counting. Only atoms that `score` would
        have skipped anyway, in the same order."""
        t = self.thresholds
        limit = c.reach + t["contact_cut"] + 1.0
        if not _PRUNE or limit >= t["shell"]:
            return self.neighbours.tuples
        cached = self._pruned.get((c.name, limit))
        if cached is None:
            cx, cy, cz = self.ca_point
            limit2 = limit * limit
            cached = [row for row in self.neighbours.tuples
                      if (row[0] - cx) ** 2 + (row[1] - cy) ** 2 + (row[2] - cz) ** 2 <= limit2]
            self._pruned[(c.name, limit)] = cached
        return cached


# Whether `Site.neighbour_tuples` may skip neighbours that no atom can reach.
# tools/check_mutate.py turns it off to show that it changes nothing.
_PRUNE = True


def prepare_site(structure, residue_index, **options):
    s = read_structure(structure)
    t, given = _thresholds_from(options)
    if isinstance(residue_index, bool) or not isinstance(residue_index, int) \
            or not 0 <= residue_index < len(s.residues):
        raise MutateError(f"there is no residue with index {_js_string(residue_index)}", "not_found")
    res = s.residues[residue_index]
    label = _label_of(s, res)
    if res.kind != PROTEIN:
        raise MutateError(f"{label} is {res.name}, which is not a protein residue", "not_protein")
    native = res.name.upper()
    if native not in AMINO["three_to_one"]:
        why = NOT_STANDARD.get(native) or ("a modified residue" if native in MODIFIED else None)
        raise MutateError(f"{label} is {native}{', ' + why if why else ''}, which is not one of the 20 "
                          "standard amino acids: side-chain swaps are only built for the standard "
                          "residues", "not_standard")
    iN, iCA, iC = _atom_in(s, res, "N"), _atom_in(s, res, "CA"), _atom_in(s, res, "C")
    missing = [nm for nm, i in (("N", iN), ("CA", iCA), ("C", iC)) if i < 0]
    if missing:
        raise MutateError(f"{label} {native} is missing backbone atom{'s' if len(missing) > 1 else ''} "
                          f"{', '.join(missing)}: a side chain cannot be placed without them",
                          "missing_backbone")
    iO = _atom_in(s, res, "O")
    iOXT = _atom_in(s, res, "OXT")

    def point(i):
        return [s.x[i], s.y[i], s.z[i]]

    bb = {"N": point(iN), "CA": point(iCA), "C": point(iC), "O": point(iO) if iO >= 0 else None}

    chain = s.chains[res.chain_index] if res.chain_index < len(s.chains) else None
    prev_res = s.residues[residue_index - 1] if residue_index > 0 else None
    next_res = s.residues[residue_index + 1] if residue_index + 1 < len(s.residues) else None
    prev = prev_res if (prev_res is not None and prev_res.chain_index == res.chain_index
                        and prev_res.kind == PROTEIN and prev_res.link_next and prev_res.c >= 0) else None
    nxt = next_res if (next_res is not None and res.link_next and next_res.chain_index == res.chain_index
                       and next_res.kind == PROTEIN and next_res.n >= 0) else None
    prev_sep = _separation_from(s, prev, prev.c) if prev else None
    next_sep = _separation_from(s, nxt, nxt.n) if nxt else None
    prev_ca = _atom_in(s, prev, "CA") if prev else -1

    phi = _dihedral(s, prev.c, iN, iCA, iC) if prev else None
    psi = _dihedral(s, iN, iCA, iC, nxt.n) if nxt else None

    # Neighbours: every heavy atom within the shell, ions and ligands included,
    # waters kept apart.
    shell2 = t["shell"] * t["shell"]
    cx, cy, cz = s.x[iCA], s.y[iCA], s.z[iCA]
    nb = _Neighbours()
    waters = []
    sx, sy, sz, selement = s.x, s.y, s.z, s.element
    for i in range(s.atom_count):
        if res.start <= i <= res.end:
            continue
        element = selement[i]
        if element == ELEMENT_H:
            continue
        dx, dy, dz = sx[i] - cx, sy[i] - cy, sz[i] - cz
        if dx * dx + dy * dy + dz * dz > shell2:
            continue
        r = s.residues[s.residue_index[i]]
        if r.kind == WATER or r.name in PLACEHOLDER:
            waters.append(i)
            continue
        radius = VDW_RADII[element]
        if r.kind == ION and element not in NONMETAL:
            radius = t["ion_radius"]
        link = 0
        separation = 0
        if prev and r is prev_res:
            link = 1
            separation = prev_sep.get(i, 99)
        elif nxt and r is next_res:
            link = 2
            separation = next_sep.get(i, 99)
        polar = 1 if (element in POLAR_ELEMENTS and r.kind != ION) else 0
        nb.x.append(sx[i])
        nb.y.append(sy[i])
        nb.z.append(sz[i])
        nb.radius.append(radius)
        nb.polar.append(polar)
        nb.residue.append(r.index)
        nb.atom.append(i)
        nb.link.append(link)
        nb.sep.append(separation)
        nb.tuples.append((sx[i], sy[i], sz[i], radius, polar, link, separation, len(nb.x) - 1))

    # The native side chain, as deposited.
    native_atoms = []
    hydrogens = []
    for i in range(res.start, res.end + 1):
        if selement[i] == ELEMENT_H:
            hydrogens.append(i)
            continue
        nm = s.atom_name[i]
        if nm in _BACKBONE5:
            continue
        native_atoms.append({"index": i, "name": nm, "x": sx[i], "y": sy[i], "z": sz[i],
                             "element": selement[i]})
    expected = _compile(native).side_names
    present = {a["name"] for a in native_atoms}
    absent = [nm for nm in expected if nm not in present]
    native_chi = []
    for quad in CHI_ATOMS.get(native, []):
        idx = [_atom_in(s, res, nm) for nm in quad]
        if any(v < 0 for v in idx):
            break
        native_chi.append(_dihedral(s, idx[0], idx[1], idx[2], idx[3]))

    # What the native side chain is bonded to or coordinated by, other than the
    # peptide bond.
    links = []
    ligands = {}
    modified_neighbours = {}
    for a in native_atoms:
        for j in range(nb.count):
            r = s.residues[nb.residue[j]]
            dx, dy, dz = a["x"] - nb.x[j], a["y"] - nb.y[j], a["z"] - nb.z[j]
            d = math.sqrt(dx * dx + dy * dy + dz * dz)
            cov = COVALENT_RADII[a["element"]] + COVALENT_RADII[selement[nb.atom[j]]] + 0.45
            if d < cov and d > 0.4:
                partner = s.atom_name[nb.atom[j]]
                if r.kind == ION or selement[nb.atom[j]] not in NONMETAL:
                    kind = "metal"
                else:
                    kind = "disulfide" if (a["name"] == "SG" and partner == "SG") else "covalent"
                links.append({"atom": a["name"], "other": _who_is(s, r, partner),
                              "distance": js_round(d), "type": kind, "neighbour": j})
            elif d <= t["metal_distance"] and r.kind == ION and a["element"] in (7, 8, 16):
                links.append({"atom": a["name"], "other": _who_is(s, r, s.atom_name[nb.atom[j]]),
                              "distance": js_round(d), "type": "metal", "neighbour": j})
            if d <= t["ligand_contact"] and r.kind == LIGAND:
                ligands[f"{r.name} {_label_of(s, r)}"] = True
            if d <= t["contact_distance"] and r.kind == PROTEIN and r.name in MODIFIED:
                modified_neighbours[f"{r.name} {_label_of(s, r)}"] = True

    # For each link, the bond separation from the partner atom to every neighbour in
    # the partner's residue: a disulfide makes SG' one bond from SG, and CB' two.
    neighbour_of = {nb.atom[j]: j for j in range(nb.count)}
    for link in links:
        link["reach"] = {}
        partner_residue = s.residues[nb.residue[link["neighbour"]]]
        for atom, sep in _separation_from(s, partner_residue, nb.atom[link["neighbour"]]).items():
            j = neighbour_of.get(atom)
            if j is not None:
                link["reach"][j] = sep

    # Hydrogen bonds the backbone amide makes, for the proline warning.
    amide = []
    for j in range(nb.count):
        if nb.link[j] or not nb.polar[j]:
            continue
        r = s.residues[nb.residue[j]]
        if r.kind != PROTEIN and r.kind != LIGAND:
            continue
        if selement[nb.atom[j]] != 8:
            continue
        d = math.hypot(bb["N"][0] - nb.x[j], bb["N"][1] - nb.y[j], bb["N"][2] - nb.z[j])
        if d <= 3.3:
            amide.append({"other": _who_is(s, r, s.atom_name[nb.atom[j]]), "distance": js_round(d)})

    site = Site()
    site.structure = s
    site.residue_index = residue_index
    site.residue = res
    site.label = label
    site.native = native
    site.bb = bb
    site.atoms = {"N": iN, "CA": iCA, "C": iC, "O": iO, "OXT": iOXT}
    site.chain = chain.id if chain else "?"
    site.prev = ({"residue": prev, "c": prev.c, "ca": prev_ca,
                  "CA": point(prev_ca) if prev_ca >= 0 else None, "C": point(prev.c)}
                 if prev else None)
    site.next = {"residue": nxt} if nxt else None
    site.phi = phi
    site.psi = psi
    site.neighbours = nb
    site.ca_point = (cx, cy, cz)
    site.waters = waters
    site.native_atoms = native_atoms
    site.native_chi = native_chi
    site.absent = absent
    site.hydrogens = hydrogens
    site.links = links
    site.ligands = list(ligands)
    site.modified_neighbours = list(modified_neighbours)
    site.amide = amide
    site.thresholds = t
    site.given = given
    return site


# ---------------------------------------------------------------------------
# Scoring.


def _own_pairs(c, bond_separation):
    """For each atom of a residue type, the atoms of the same residue it is scored
    against: not itself, not an earlier side-chain atom (that pair is counted from
    the other end), and more than `bond_separation` bonds away."""
    cached = c.own_pairs.get(bond_separation)
    if cached is None:
        n = len(c.names)
        cached = []
        for a in range(n):
            cached.append([b for b in range(n)
                           if not (b == a or (b >= c.first_side and b < a))
                           and not c.sep[a][b] <= bond_separation])
        c.own_pairs[bond_separation] = cached
    return cached


def _score_placement(site, c, W, to, collect, neighbours=None):
    """Score a placed residue against its surroundings. `W` is the working
    coordinate list of `c` (backbone first). Returns `(overlap, packing)`, and with
    `collect` (a list) the clashing pairs."""
    t = site.thresholds
    rows = site.neighbours.tuples if neighbours is None else neighbours
    sep_to_n = c.sep[c.index["N"]]
    sep_to_c = c.sep[c.index["C"]]
    attract_flat = t["attraction_flat"]
    cut = t["contact_cut"]
    cut2 = cut * cut
    n = len(c.names)
    same_as_native = to == site.native
    check_links = same_as_native and bool(site.links)
    polar_contact = t["polar_contact"]
    slack = t["slack"]
    repulsion = t["repulsion"]
    attraction = t["attraction"]
    bond_separation = t["bond_separation"]
    radius = c.radius
    polar = c.polar
    own = _own_pairs(c, bond_separation)
    sqrt = math.sqrt
    overlap = 0
    packing = 0
    for a in range(c.first_side, n):
        ax = W[3 * a]
        if ax != ax:
            continue    # an atom the deposited residue does not have
        ay = W[3 * a + 1]
        az = W[3 * a + 2]
        ar = radius[a]
        apolar = polar[a]
        sn = sep_to_n[a]
        sc = sep_to_c[a]
        for bx, by, bz, br, bp, bl, bs, j in rows:
            dx = ax - bx
            dy = ay - by
            dz = az - bz
            d2 = dx * dx + dy * dy + dz * dz
            if d2 > cut2:
                continue
            if bl:
                if (sn if bl == 1 else sc) + 1 + bs <= bond_separation:
                    continue
            d = sqrt(d2)
            d0 = polar_contact if (apolar and bp) else ar + br - slack
            if d < d0:
                if check_links and _link_excluded(site, c, a, j):
                    continue
                e = d0 - d
                overlap += repulsion * e * e
                if collect is not None:
                    collect.append({"a": a, "other": j, "distance": d, "overlap": ar + br - d,
                                    "own": False})
            else:
                room = d0 + attract_flat
                packing -= attraction * (1 if d <= room else (cut - d) / (cut - room))
        # The residue's own backbone and the rest of its own side chain, more than
        # three bonds away.
        for b in own[a]:
            bx = W[3 * b]
            if bx != bx:
                continue    # no O, or an atom the deposited residue lacks
            dx = ax - bx
            dy = ay - W[3 * b + 1]
            dz = az - W[3 * b + 2]
            d2 = dx * dx + dy * dy + dz * dz
            if d2 > 36:
                continue
            d = sqrt(d2)
            d0 = polar_contact if (apolar and polar[b]) else ar + radius[b] - slack
            if d < d0:
                e = d0 - d
                overlap += repulsion * e * e
                if collect is not None:
                    collect.append({"a": a, "other": b, "distance": d, "overlap": ar + radius[b] - d,
                                    "own": True})
    return overlap, packing


def _link_excluded(site, c, a, j):
    """When the residue being re-placed is the one that is bonded to something else
    (a disulfide partner, a sugar, a metal), atoms within `bond_separation` bonds of
    the partner through that bond are a molecule, not a clash."""
    for link in site.links:
        sep = link["reach"].get(j)
        if sep is None:
            continue
        at = c.index.get(link["atom"])
        if at is not None and c.sep[a][at] + 1 + sep <= site.thresholds["bond_separation"]:
            return True
    return False


def _prior_of(name, chis, t):
    if not chis or name == "PRO":
        return 0
    table = CHI1_PRIOR.get(name) or CHI1_PRIOR["DEFAULT"]
    v = ((math.fmod(chis[0], 360)) + 360) % 360

    def gap(x):
        return min(abs(v - x), 360 - abs(v - x))

    if gap(60) <= gap(180) and gap(60) <= gap(300):
        key = "p"
    else:
        key = "t" if gap(180) <= gap(300) else "m"
    return -math.log(table[key]) * t["prior"]


_PLANAR = {"PHE": 2, "TYR": 2, "TRP": 2, "HIS": 2, "ASP": 2, "ASN": 2, "GLU": 3, "GLN": 3}


def _rotamer_label(name, chis):
    if name == "PRO":
        return "p" if chis and chis[0] > 0 else "m"
    if not chis:
        return "none"

    def letter(v):
        w = (math.fmod(v, 360) + 360) % 360
        if 30 <= w < 120:
            return "p"
        if 120 <= w < 240:
            return "t"
        if 240 <= w < 330:
            return "m"
        return "p"

    planar = _PLANAR.get(name, 0)
    out = ""
    for k, v in enumerate(chis):
        if planar and k + 1 == planar:
            out += str(math.floor(v + 0.5))
        elif name == "ARG" and k == 3:
            out += str(math.floor(v + 0.5))
        else:
            out += letter(v)
    return out


# ---------------------------------------------------------------------------
# One swap.


def _measure_chis(c, W):
    out = []
    for quad in c.chi_quads:
        p = [_point_at(W, c.index[nm]) for nm in quad]
        out.append(dihedral_of(p[0], p[1], p[2], p[3]))
    return out


def _chi_gap(a, b, repeat=360):
    gap = math.fmod(abs(a - b), repeat)
    if gap > repeat / 2:
        gap = repeat - gap
    return gap


def _clash_rows(site, c, collected):
    s = site.structure
    nb = site.neighbours
    rows = []
    for p in collected:
        if p["own"]:
            other = _who_is(s, site.residue, c.names[p["other"]])
            other["name"] = site.residue.name
        else:
            r = s.residues[nb.residue[p["other"]]]
            other = _who_is(s, r, s.atom_name[nb.atom[p["other"]]])
        rows.append({"atom": c.names[p["a"]], "other": other, "distance": js_round(p["distance"]),
                     "overlap": js_round(p["overlap"])})
    rows.sort(key=lambda row: -row["overlap"])   # stable, like Array.prototype.sort
    return rows


def score_deposited(structure, residue_index, **options):
    """Score the side chain AS DEPOSITED with the same scorer that places new ones,
    so that the two can be compared on equal terms: what a swap's clash score means
    is "how this compares with what a real structure does".

    Returns `{score, packing, clash_count, worst_overlap, clashes, atoms_scored}`."""
    s = read_structure(structure)
    site = options.pop("site", None) or prepare_site(s, residue_index, **options)
    c = _compile(site.native)
    W = [_NAN] * (3 * len(c.names))
    scored = 0
    for k, nm in enumerate(c.names):
        i = _atom_in(s, site.residue, nm)
        if i < 0:
            continue
        W[3 * k], W[3 * k + 1], W[3 * k + 2] = s.x[i], s.y[i], s.z[i]
        if k >= c.first_side:
            scored += 1
    collected = []
    overlap, packing = _score_placement(site, c, W, site.native, collected)
    clashes = _clash_rows(site, c, collected)
    return {"score": js_round(overlap, 3), "packing": js_round(packing, 3),
            "clash_count": len(clashes), "worst_overlap": clashes[0]["overlap"] if clashes else 0,
            "clashes": clashes, "atoms_scored": scored}


def _solve_site(site, to, options):
    """Build the best side chain of residue type `to` at a prepared site."""
    t = site.thresholds
    s = site.structure
    c = _compile(to)
    same_as_native = to == site.native
    bb = site.bb
    prev_backbone = ({"CA": site.prev["CA"], "C": site.prev["C"]}
                     if site.prev and site.prev["CA"] else None)
    rows = site.neighbour_tuples(c)
    chi_option = options.get("chi")

    best = {}

    def consider(W, chis, index, extra):
        overlap, packing = _score_placement(site, c, W, to, None, rows)
        prior = _prior_of(to, chis, t)
        select = overlap + packing + prior + extra["penalty"]
        if not best or select < best["select"]:
            best.clear()
            best.update({"W": list(W), "chis": list(chis), "index": index, "overlap": overlap,
                         "packing": packing, "prior": prior, "select": select, **extra})

    work = [0.0] * (3 * len(c.names))
    flags = []
    ring = None
    if to == "PRO" and chi_option is not None:
        raise MutateError("proline has no free chi angles to set: its ring closes on the backbone "
                          "nitrogen and has two puckers", "bad_chi")
    if to == "PRO":
        ring = build_proline(bb, prev_backbone)

        # An open ring is a failure and a strained one a cost; both are part of `score`.
        def cost(pucker):
            if ring["open"] > 0:
                return 20 + 100 * ring["open"] * ring["open"]
            excess = max(0, pucker["strain"] - t["pro_ring_strain"])
            return 0.01 * pucker["strain"] * pucker["strain"] + 0.05 * excess * excess

        for k, pucker in enumerate(ring["puckers"]):
            work[:] = pucker["W"]
            chis = _measure_chis(c, work)
            pucker["penalty"] = cost(pucker)
            consider(work, chis, k, {"penalty": pucker["penalty"], "pucker": pucker})
    elif chi_option is not None:
        chis = [float(v) if not isinstance(v, bool) else float(v) for v in chi_option]
        want = len(CHI_SETS.get(to) or [])
        if len(chis) != want:
            raise MutateError(f"{to} has {want} chi angle(s); {len(chis)} given", "bad_chi")
        work[:] = build_side_chain(to, bb, chis)["W"]
        consider(work, chis, -1, {"penalty": 0})
    else:
        for k, chis in enumerate(c.library):
            _load_backbone(work, bb)
            _fill_side_chain(c, work, chis)
            consider(work, chis, k, {"penalty": 0})

    # Polish: slide each chi a few degrees, keeping what lowers the selection score,
    # never further than `refine_range` from the staggered value it started at. There
    # is no torsional term, so the cap is what keeps these near-staggered.
    refined = False
    if to != "PRO" and chi_option is None and t["refine_range"] > 0 and best["chis"]:
        start = list(best["chis"])
        cur = list(best["chis"])
        cur_e = best["select"]
        for step in (10, 5, 2.5):
            for _ in range(3):
                moved = False
                for k in range(len(cur)):
                    for d in (-step, step):
                        trial = list(cur)
                        trial[k] += d
                        if abs(trial[k] - start[k]) > t["refine_range"] + 1e-9:
                            continue
                        _load_backbone(work, bb)
                        _fill_side_chain(c, work, trial)
                        overlap, packing = _score_placement(site, c, work, to, None, rows)
                        e = overlap + packing + _prior_of(to, trial, t)
                        if e < cur_e - 1e-9:
                            cur, cur_e, moved = trial, e, True
                            best.update({"W": list(work), "chis": list(trial), "select": e,
                                         "overlap": overlap, "packing": packing})
                            refined = True
                if not moved:
                    break

    W = best["W"]
    collected = []
    final_overlap, final_packing = _score_placement(site, c, W, to, collected, rows)

    nb = site.neighbours
    clashes = _clash_rows(site, c, collected)
    worst = clashes[0]["overlap"] if clashes else 0

    # Contacts, native against new. Each side chain's bond separation to the
    # peptide-bond atoms is read from its OWN residue graph.
    def contacts_of(atoms, graph):
        found = {}
        cut2 = t["contact_distance"] * t["contact_distance"]
        sep_n = graph.sep[graph.index["N"]]
        sep_c = graph.sep[graph.index["C"]]
        for a in atoms:
            k = graph.index.get(a["name"])
            for j in range(nb.count):
                dx, dy, dz = a["x"] - nb.x[j], a["y"] - nb.y[j], a["z"] - nb.z[j]
                d2 = dx * dx + dy * dy + dz * dz
                if d2 > cut2:
                    continue
                if nb.link[j] and k is not None \
                        and (sep_n[k] if nb.link[j] == 1 else sep_c[k]) + 1 + nb.sep[j] <= t["bond_separation"]:
                    continue
                key = nb.residue[j]
                d = math.sqrt(d2)
                known = found.get(key)
                if known is None or d < known["distance"]:
                    found[key] = {"atom": a["name"], "other": s.atom_name[nb.atom[j]], "distance": d,
                                  "polar": a["element"] in POLAR_ELEMENTS and nb.polar[j] == 1}
            for w in site.waters:
                d = math.hypot(a["x"] - s.x[w], a["y"] - s.y[w], a["z"] - s.z[w])
                if d > t["contact_distance"]:
                    continue
                key = s.residue_index[w]
                known = found.get(key)
                if known is None or d < known["distance"]:
                    found[key] = {"atom": a["name"], "other": s.atom_name[w], "distance": d,
                                  "polar": a["element"] in POLAR_ELEMENTS}
        return found

    new_atoms = []
    for k in range(c.first_side, len(c.names)):
        new_atoms.append({"name": c.names[k], "x": W[3 * k], "y": W[3 * k + 1], "z": W[3 * k + 2],
                          "element": c.elements[k]})
    before = contacts_of(site.native_atoms, _compile(site.native))
    after = contacts_of(new_atoms, c)

    def describe(found, keys):
        rows_out = []
        for key in keys[:t["limit"]]:
            r = s.residues[key]
            v = found[key]
            rows_out.append({"residue": _who_is(s, r, v["other"]), "kind": KIND_NAMES[r.kind],
                             "self_atom": v["atom"], "distance": js_round(v["distance"]),
                             "polar": v["polar"]})
        rows_out.sort(key=lambda row: row["distance"])
        return rows_out

    lost_keys = [k for k in before if k not in after]
    gained_keys = [k for k in after if k not in before]
    contacts = {
        "lost": describe(before, lost_keys),
        "gained": describe(after, gained_keys),
        "kept": len([k for k in after if k in before]),
        "distance": t["contact_distance"],
    }

    # Waters the new side chain sits on.
    displaced = []
    for w in site.waters:
        for a in new_atoms:
            reach = 2.6 if a["element"] in (6, 16) else 2.2
            if math.hypot(a["x"] - s.x[w], a["y"] - s.y[w], a["z"] - s.z[w]) < reach:
                displaced.append(_label_of(s, s.residue_of_atom(w)))
                break

    # Warnings: things that make the model less trustworthy, not reasons to refuse.
    warnings = []

    def flag(code, message):
        warnings.append(message)
        flags.append(code)

    phi_text = None if site.phi is None else js_num(js_round(site.phi, 0))
    label = site.label
    if same_as_native:
        flag("same_as_native", f"{label} is already {to}: this re-places the native side chain "
             "from the library, which is how the library is measured, not a mutation.")
    if to == "PRO":
        if site.phi is None:
            flag("pro_no_phi", f"{label}: there is no previous residue to measure phi against, so "
                 "whether proline fits this backbone cannot be checked.")
        elif site.phi < t["pro_phi_min"] or site.phi > t["pro_phi_max"]:
            flag("pro_phi", f"{label} has phi {phi_text} deg; proline's ring holds phi between "
                 f"{js_num(t['pro_phi_min'])} and {js_num(t['pro_phi_max'])}, so this backbone would "
                 "have to change for a proline to fit.")
        if ring and ring["open"] > 0:
            flag("pro_ring_open", "the proline ring cannot close on this backbone: CB and CD are "
                 f"{js_num(js_round(ring['cbToCd']))} A apart and the two bonds between them reach at "
                 f"most {js_num(js_round(PRO['CB_CG'] + PRO['CG_CD']))} A. The side chain shown is the "
                 "nearest it gets, with a broken ring.")
        elif best.get("pucker") and best["pucker"]["strain"] > t["pro_ring_strain"]:
            flag("pro_ring_strained", "the proline ring closes only with a ring angle "
                 f"{js_num(js_round(best['pucker']['strain'], 0))} deg from ideal (limit "
                 f"{js_num(t['pro_ring_strain'])}): this backbone does not suit a proline.")
        if site.amide:
            who = site.amide[0]
            o = who["other"]
            flag("pro_loses_nh", f"the backbone N-H of {label} may donate a hydrogen bond to "
                 f"{o['name']} {o['chain']}-{o['number']} {o['atom']} "
                 f"({js_num(who['distance'])} A); proline has no N-H, so that bond is lost.")
    if site.native == "PRO" and to != "PRO":
        flag("native_pro", f"{label} is a proline: its ring fixed phi near -65 and removed the "
             "backbone N-H. The backbone is kept as it is, so the new residue inherits that phi and "
             "has no amide hydrogen modelled.")
    if (site.native == "GLY" and to != "GLY" and site.phi is not None and site.phi > 0
            and site.phi < 180 - t["positive_phi_margin"]):
        flag("gly_positive_phi", f"{label} is a glycine at phi {phi_text} deg, a left-handed "
             "conformation that glycine takes easily and the other 19 rarely do. The backbone is "
             "kept, so this side chain sits in a region it is seldom found in.")
    elif (to != "GLY" and to != "PRO" and site.native != "GLY" and site.phi is not None
          and site.phi > 0 and site.phi < 180 - t["positive_phi_margin"]):
        flag("positive_phi", f"{label} has phi {phi_text} deg (left-handed), unusual for any residue "
             "but glycine; the native residue already sits there, so this is a property of the "
             "backbone.")
    if to == "GLY" and site.native != "GLY":
        flag("to_gly", f"{label} becomes glycine: the side chain is removed entirely and the "
             "backbone, which was shaped around it, is not allowed to relax into the freedom "
             "glycine gives.")
    for link in site.links:
        if link["type"] == "disulfide":
            if not (same_as_native and to == "CYS"):
                o = link["other"]
                flag("disulfide", f"{label} {site.native} is disulfide-bonded to "
                     f"{o['chain']}-{o['number']} ({js_num(link['distance'])} A); the swap breaks "
                     "that bond and leaves its partner with a free thiol.")
            break
    covalent = [lk for lk in site.links if lk["type"] == "covalent"]
    if covalent and not same_as_native:
        lk = covalent[0]
        o = lk["other"]
        flag("covalent_link", f"{label} {lk['atom']} is covalently bonded to {o['name']} "
             f"{o['chain']}-{o['number']} {o['atom']} ({js_num(lk['distance'])} A), a modification "
             "this swap removes.")
    metals = [lk for lk in site.links if lk["type"] == "metal"]
    if metals and not same_as_native:
        lk = metals[0]
        o = lk["other"]
        flag("metal_site", f"{label} {lk['atom']} is {js_num(lk['distance'])} A from {o['name']} "
             f"{o['chain']}-{o['number']}; the swap changes or removes that coordination, and this "
             "model does not know whether the new residue can bind the metal.")
    if site.ligands and not same_as_native:
        more = f" and {len(site.ligands) - 3} more" if len(site.ligands) > 3 else ""
        flag("ligand_contact", f"{label}'s side chain touches {', '.join(site.ligands[:3])}{more} "
             f"(within {js_num(t['ligand_contact'])} A); the swap changes those contacts and the "
             "model cannot say what that does to binding.")
    if site.modified_neighbours and not same_as_native:
        flag("modified_neighbour", f"{label} sits against a modified residue "
             f"({', '.join(site.modified_neighbours[:3])}); the contact the swap changes is not one "
             "a standard-residue model describes well.")
    if worst > t["severe_overlap"]:
        top = clashes[0]
        o = top["other"]
        flag("residual_overlap", f"the best side chain found still overlaps {o['name']} "
             f"{o['chain']}-{o['number']} {o['atom']} by {js_num(top['overlap'])} A (over "
             f"{js_num(t['severe_overlap'])} A): it does not fit this backbone without something "
             "moving.")
    if site.absent and site.native != to:
        flag("incomplete_native", f"the deposited {site.native} at {label} is missing "
             f"{len(site.absent)} side-chain atom(s) ({', '.join(site.absent[:4])}), so the "
             "contacts it makes, and the ones the swap loses, are under-counted.")
    if site.hydrogens:
        flag("hydrogens_dropped", f"{label}'s {len(site.hydrogens)} hydrogen atoms were dropped: "
             "this model places heavy atoms only.")
    if displaced:
        flag("displaces_water", f"the new side chain sits on {len(displaced)} crystallographic "
             f"water{'s' if len(displaced) > 1 else ''} ({', '.join(displaced[:4])}); waters are "
             "not obstacles here, and whether they would move is not modelled.")

    # Atoms: the backbone as it was, then the new side chain, in PDB order.
    atoms = []

    def add(name, element, x, y, z):
        atoms.append({"name": name, "element": element, "x": js_round(x, 3), "y": js_round(y, 3),
                      "z": js_round(z, 3)})

    add("N", "N", bb["N"][0], bb["N"][1], bb["N"][2])
    add("CA", "C", bb["CA"][0], bb["CA"][1], bb["CA"][2])
    add("C", "C", bb["C"][0], bb["C"][1], bb["C"][2])
    if bb["O"]:
        add("O", "O", bb["O"][0], bb["O"][1], bb["O"][2])
    for k in range(c.first_side, len(c.names)):
        add(c.names[k], element_symbol(c.elements[k]), W[3 * k], W[3 * k + 1], W[3 * k + 2])
    if site.atoms["OXT"] >= 0:
        o = site.atoms["OXT"]
        add("OXT", "O", s.x[o], s.y[o], s.z[o])

    chi_values = [js_round(v, 1) for v in best["chis"]]
    # A proline ring that cannot close puts CG on the line from CB to CD, so CA-CB-CG-CD is a torsion
    # of three collinear points: rounding noise, and a different noise in every maths library. No
    # number is better than a made-up one, and the same null on both sides.
    if ring and ring["open"] > 0 and len(chi_values) > 1:
        chi_values[1] = None
    score = js_round(final_overlap + (best.get("penalty") or 0), 3)
    result = {
        "label": label,
        "chain": site.chain,
        "number": site.residue.seq,
        "insertion": site.residue.ins_code.strip(),
        "residueIndex": site.residue_index,
        "from": site.native,
        "to": to,
        "atoms": atoms,
        "rotamer": {"chi": chi_values, "index": best["index"],
                    "label": _rotamer_label(to, best["chis"]), "refined": refined},
        "score": score,
        "packing": js_round(final_packing, 3),
        "clash_count": len(clashes),
        "worst_overlap": worst,
        "clashes": clashes[:t["limit"]],
        "contacts": contacts,
        "warnings": warnings,
        "flags": flags,
        "native": {"name": site.native, "chi": [js_round(v, 1) for v in site.native_chi],
                   "complete": not site.absent, "missing_atoms": site.absent,
                   "phi": js_round(site.phi, 1), "psi": js_round(site.psi, 1)},
    }
    if ring:
        pucker = best.get("pucker")
        result["ring"] = {"closes": ring["open"] == 0,
                          "strain": js_round(pucker["strain"], 1) if pucker else None,
                          "cb_to_cd": js_round(ring["cbToCd"], 2)}
    result["thresholds"] = _echo_thresholds(t, site.given)
    result["caveat"] = MODEL_CAVEAT
    return result


def _options_for_site(options):
    """The threshold options a site is read with: everything but `site` and `chi`."""
    return {k: v for k, v in options.items() if k not in ("site", "chi", "name", "default_chain",
                                                          "defaultChain")}


def mutate_residue(structure, residue_index, to, **options):
    """Swap residue `residue_index` for amino acid `to` (one or three letters) and
    return the best side chain found on the fixed backbone.

    `options`: any threshold in `MUTATE_DEFAULTS`; `chi` (degrees, one per chi angle)
    to build a specific rotamer instead of searching; `site` (from `prepare_site`) to
    reuse a site read earlier.

    Returns `{label, chain, number, insertion, residueIndex, from, to, atoms: [{name,
    element, x, y, z}], rotamer: {chi, index, label, refined}, score, packing,
    clash_count, worst_overlap, clashes: [{atom, other: {chain, number, insertion,
    name, atom}, distance, overlap}], contacts: {lost, gained, kept, distance},
    warnings, flags, native, ring?, thresholds, caveat}`."""
    target = amino_target(to)
    site = options.get("site") or prepare_site(structure, residue_index, **_options_for_site(options))
    return _solve_site(site, target, options)


def scan_residue(structure, residue_index, **options):
    """Every one of the 19 alternatives at one position, best first. Cheap: this is
    what lets a person or an agent see which substitutions fit before asking for a
    prediction. `score` is the clash penalty (0 is a clean fit; proline adds its ring
    strain); ties break toward more packing contacts.

    Returns `[{to, score, clash_count, worst_overlap, rotamer, packing, flags}]`."""
    site = options.get("site") or prepare_site(structure, residue_index, **_options_for_site(options))
    rows = []
    for to in AMINO["names"]:
        if to == site.native:
            continue
        r = _solve_site(site, to, options)
        rows.append({"to": to, "score": r["score"], "clash_count": r["clash_count"],
                     "worst_overlap": r["worst_overlap"], "rotamer": r["rotamer"],
                     "packing": r["packing"], "flags": r["flags"]})

    def order(a, b):
        d = a["score"] - b["score"]
        if d:
            return d
        d = a["packing"] - b["packing"]
        if d:
            return d
        return -1 if a["to"] < b["to"] else 1

    rows.sort(key=cmp_to_key(order))
    return rows


def scan_report(structure, residue_index, **options):
    """`scan_residue` with the context an agent or a panel needs to read it."""
    site = options.get("site") or prepare_site(structure, residue_index, **_options_for_site(options))
    options = {**options, "site": site}
    return {
        "residue": {"label": site.label, "chain": site.chain, "number": site.residue.seq,
                    "insertion": site.residue.ins_code.strip(), "name": site.native,
                    "residueIndex": residue_index, "phi": js_round(site.phi, 1),
                    "psi": js_round(site.psi, 1),
                    "chi": [js_round(v, 1) for v in site.native_chi]},
        "alternatives": scan_residue(structure, residue_index, **options),
        "thresholds": _echo_thresholds(site.thresholds, site.given),
        "caveat": MODEL_CAVEAT,
    }


# ---------------------------------------------------------------------------
# Reading what somebody typed.

_RE_DASH = re.compile(r"([A-Za-z0-9]+)-(-?[0-9]+)([A-Za-z]?)-(\S{1,5})")
_RE_KEY = re.compile(r"([A-Za-z0-9]+)-(-?[0-9]+)([A-Za-z]?)")
_RE_NOTATION = re.compile(r"(?:([A-Za-z0-9]+):)?([A-Za-z]{1,3})(-?[0-9]+)(\S*)")
_RE_SPLIT = re.compile(r"[\s,;]+")


def _wild_type_token(text, where):
    up = text.upper()
    if len(up) == 1 and up in AMINO["one_to_three"]:
        return AMINO["one_to_three"][up]
    if len(up) == 3 and up in AMINO["three_to_one"]:
        return up
    why = NOT_STANDARD.get(up)
    raise MutateError(f"{where}: '{text}' is not one of the 20 standard amino acids"
                      + (f" (it is {why})" if why else ""), "not_standard")


def _split_insertion(rest, text):
    """Split "AW" or "W" or "TRP" or "ATRP" after a residue number into (insertion, target)."""
    if not rest:
        raise MutateError(f"'{text}' names no target amino acid", "no_target")
    if len(rest) in (1, 3) or re.fullmatch(r"[*-]", rest):
        return "", rest
    if len(rest) in (2, 4):
        if not re.match(r"[A-Za-z]", rest):
            raise MutateError(f"cannot read '{text}': expected a target amino acid after the number",
                              "unreadable")
        return rest[0], rest[1:]
    raise MutateError(f"cannot read '{text}': expected a one- or three-letter target amino acid "
                      "after the residue number", "unreadable")


def _read_one(token):
    m = _RE_DASH.fullmatch(token)
    if m:
        return {"chain": m.group(1), "number": int(m.group(2)), "insertion": m.group(3).upper(),
                "wild": None, "to": m.group(4), "text": token}
    m = _RE_NOTATION.fullmatch(token)
    if m:
        insertion, to = _split_insertion(m.group(4), token)
        return {"chain": m.group(1) or None, "number": int(m.group(3)),
                "insertion": insertion.upper(), "wild": m.group(2), "to": to, "text": token}
    raise MutateError(f"cannot read '{token}' as a mutation: use A-45-TRP, A:L45W, A:Leu45Trp, "
                      "or L45W when the structure has one protein chain", "unreadable")


def _entries_of(raw):
    out = []

    def push(item):
        if isinstance(item, str):
            for token in (x.strip() for x in _RE_SPLIT.split(item)):
                if token:
                    out.append(_read_one(token))
        elif isinstance(item, dict):
            for key, value in item.items():
                m = _RE_KEY.fullmatch(str(key).strip())
                if not m:
                    raise MutateError(f"cannot read the key '{key}': write it as <chain>-<number>, "
                                      "for example 'A-45'", "unreadable")
                out.append({"chain": m.group(1), "number": int(m.group(2)),
                            "insertion": m.group(3).upper(), "wild": None, "to": _js_string(value),
                            "text": f"{key}: {_js_string(value)}"})
        elif isinstance(item, (list, tuple)):
            for sub in item:
                push(sub)
        else:
            raise MutateError(f"cannot read a mutation from {_js_json(item)}", "unreadable")

    push(raw)
    return out


def protein_chain_ids(s):
    """Protein chain ids, once each, in file order."""
    seen = []
    for res in s.residues:
        if res.kind != PROTEIN:
            continue
        ident = s.chains[res.chain_index].id
        if ident not in seen:
            seen.append(ident)
    return seen


def parse_mutations_for(raw, structure, **options):
    """Read mutations typed by a person or an agent and check them against a
    structure. Accepts `{"A-45": "TRP"}`, `"A-45-TRP"`, `"A:L45W"`, `"A:Leu45Trp"`
    and `"L45W"` (no chain: only when the structure has exactly one protein chain), a
    list of any of these, or a comma/space-separated string of them. The target is one
    letter or three, any case, one of the canonical 20.

    Refuses, by name, in a `MutateError` (with a `.code`): a target that is not one of
    the 20 (HID, HIE, HIP, MSE...), a stop or a deletion or `X`; the wild-type residue
    as the target; a stated wild type that is not what the structure has there; a
    residue that is not found or not a protein residue; one position named twice; no
    chain given with more than one protein chain.

    `default_chain` (option) is the chain a change with none is read against.

    Returns `[{chain, number, insertion, residueIndex, from, to, label, name, fromOne,
    toOne}]`. Same grammar as `proteincad.mutations.parse_mutations`; see the module
    header for why it is not that function."""
    s = read_structure(structure)
    entries = _entries_of(raw)
    if not entries:
        raise MutateError("no mutation was given", "empty")
    chain_ids = protein_chain_ids(s)
    default_chain = options.get("default_chain") or options.get("defaultChain")
    out = []
    seen = {}
    for entry in entries:
        chain_id = entry["chain"]
        if chain_id is None:
            chain_id = default_chain or None
        if chain_id is None:
            if not chain_ids:
                raise MutateError(f"'{entry['text']}': this structure has no protein chain", "no_chain")
            if len(chain_ids) > 1:
                raise MutateError(
                    f"'{entry['text']}' gives no chain and this structure has more than one protein "
                    f"chain ({', '.join(chain_ids)}): name the chain, for example "
                    f"{chain_ids[0]}-{entry['number']}{entry['insertion']}-{entry['to'].upper()}",
                    "ambiguous_chain")
            chain_id = chain_ids[0]
        to = amino_target(entry["to"])
        wild = None if entry["wild"] is None else _wild_type_token(entry["wild"], entry["text"])

        found = None
        other = None
        for r, res in enumerate(s.residues):
            if (s.chains[res.chain_index].id != chain_id or res.seq != entry["number"]
                    or (res.ins_code or "").strip().upper() != entry["insertion"]):
                continue
            if res.kind == PROTEIN:
                found = (res, r)
                break
            if other is None:
                other = res
        where = f"{chain_id}-{entry['number']}{entry['insertion']}"
        if found is None:
            if other is not None:
                kind = ["unknown", "protein", "nucleic acid", "water", "ion", "ligand"][other.kind]
                raise MutateError(f"{where} is {other.name}, which is not a protein residue ({kind})",
                                  "not_protein")
            if not any(c.id == chain_id for c in s.chains):
                ids = []
                for c in s.chains:
                    if c.id not in ids:
                        ids.append(c.id)
                raise MutateError(f"residue {where} not found: this structure has no chain {chain_id} "
                                  f"(chains: {', '.join(ids)})", "not_found")
            numbers = [r.seq for r in s.residues
                       if s.chains[r.chain_index].id == chain_id and r.kind == PROTEIN]
            span = f" (protein residues {min(numbers)}-{max(numbers)})" if numbers else ""
            raise MutateError(f"residue {where} not found in chain {chain_id}{span}", "not_found")
        res, index = found
        from_ = res.name.upper()
        if from_ not in AMINO["three_to_one"]:
            why = NOT_STANDARD.get(from_) or ("a modified residue" if from_ in MODIFIED else None)
            raise MutateError(f"{where} is {from_}{', ' + why if why else ''}, which is not one of the "
                              "20 standard amino acids: point mutation is only built for the "
                              "standard residues", "not_standard")
        if wild and wild != from_:
            raise MutateError(f"{where} is {from_} in this structure, not {wild}: numbering?",
                              "wild_type_mismatch")
        if to == from_:
            raise MutateError(f"{where} is {from_} in this structure and you asked for {to}: that is "
                              "already the wild-type residue, so there is nothing to change",
                              "same_residue")
        if index in seen:
            raise MutateError(f"{where} is named twice ({seen[index]} and {entry['text']}): one "
                              "position takes one change", "duplicate")
        seen[index] = entry["text"]
        one_from, one_to = AMINO["three_to_one"][from_], AMINO["three_to_one"][to]
        out.append({
            "chain": chain_id, "number": entry["number"], "insertion": entry["insertion"],
            "residueIndex": index, "from": from_, "to": to, "label": where,
            "name": f"{one_from}{entry['number']}{entry['insertion']}{one_to}",
            "fromOne": one_from, "toOne": one_to,
        })
    return out


# ---------------------------------------------------------------------------
# A new structure.


def _rebuild(source, changes, name):
    builder = _Builder(name)
    by_index = {c["residueIndex"]: c for c in changes}
    next_serial = 0
    for v in source.serial:
        if v > next_serial:
            next_serial = v
    for r, res in enumerate(source.residues):
        chain = source.chains[res.chain_index]
        change = by_index.get(r)
        chain_id = res.chain_id or chain.id
        if change is None:
            for i in range(res.start, res.end + 1):
                builder.add_atom({
                    "serial": source.serial[i], "name": source.atom_name[i],
                    "altLoc": source.alt_loc[i], "resName": res.name, "chainId": chain_id,
                    "resSeq": res.seq, "insCode": res.ins_code, "x": source.x[i], "y": source.y[i],
                    "z": source.z[i], "occupancy": source.occupancy[i], "bFactor": source.b_factor[i],
                    "element": element_symbol(source.element[i]), "hetero": res.hetero})
            continue
        # The residue being swapped: the backbone keeps its serials, B-factors and
        # occupancies; new atoms take the mean B of the backbone they sit on.
        keep = {}
        b = 0
        nb = 0
        for i in range(res.start, res.end + 1):
            nm = source.atom_name[i]
            if nm in _BACKBONE5:
                keep[nm] = i
                b += source.b_factor[i]
                nb += 1
        mean_b = b / nb if nb else 0
        for atom in change["atoms"]:
            old = keep.get(atom["name"])
            if old is not None:
                builder.add_atom({
                    "serial": source.serial[old], "name": atom["name"], "altLoc": source.alt_loc[old],
                    "resName": change["to"], "chainId": chain_id, "resSeq": res.seq,
                    "insCode": res.ins_code, "x": atom["x"], "y": atom["y"], "z": atom["z"],
                    "occupancy": source.occupancy[old], "bFactor": source.b_factor[old],
                    "element": atom["element"], "hetero": res.hetero})
            else:
                next_serial += 1
                builder.add_atom({
                    "serial": next_serial, "name": atom["name"], "altLoc": "",
                    "resName": change["to"], "chainId": chain_id, "resSeq": res.seq,
                    "insCode": res.ins_code, "x": atom["x"], "y": atom["y"], "z": atom["z"],
                    "occupancy": 1, "bFactor": mean_b, "element": atom["element"],
                    "hetero": res.hetero})
    out = builder.finish()
    out.title = source.title
    out.format = source.format
    return out


def _change_name(source, change):
    """A short name for a change that arrived without one (parse_mutations_for always
    supplies `name`). The page's fallback prints `undefined` for a missing `from` or
    `number`; this fills them in from the structure instead (a deliberate difference,
    for an input only a hand-made change dict can produce)."""
    if change.get("name"):
        return change["name"]
    res = source.residues[change["residueIndex"]]
    number = change.get("number")
    return f"{change.get('from') or res.name}{res.seq if number is None else number}{change['to']}"


def mutate_structure(structure, changes, **options):
    """Apply point mutations and return a NEW structure; the input is not touched.

    `changes` is the output of `parse_mutations_for` (or anything it reads, which is
    then parsed). Changes are applied one after another, in the order given, each
    placed against the structure the earlier ones produced, so two neighbouring swaps
    see each other's side chains; they are not optimised together.

    Returns `{structure, results, mapping: {atomOldToNew, atomNewToOld, changed:
    [{residueIndex, label, from, to, removed, added}]}, caveat}`."""
    source = read_structure(structure)
    ready = (isinstance(changes, (list, tuple)) and len(changes) > 0
             and all(isinstance(c, dict) and isinstance(c.get("residueIndex"), int)
                     and not isinstance(c.get("residueIndex"), bool) and isinstance(c.get("to"), str)
                     for c in changes))
    parsed = list(changes) if ready else parse_mutations_for(changes, source, **options)
    listing = [{**c, "to": amino_target(c["to"])} for c in parsed]
    seen = set()
    for change in listing:
        if change["residueIndex"] in seen:
            what = change.get("label") or f"residue {change['residueIndex']}"
            raise MutateError(f"{what} is named twice: one position takes one change", "duplicate")
        seen.add(change["residueIndex"])
    current = source
    results = []
    solve_options = _options_for_site(options)
    chi = options.get("chi")
    if chi is not None:
        solve_options["chi"] = chi
    for change in listing:
        result = mutate_residue(current, change["residueIndex"], change["to"], **solve_options)
        results.append(result)
        current = _rebuild(current, [{"residueIndex": change["residueIndex"], "to": change["to"],
                                      "atoms": result["atoms"]}], current.name)
    current.name = options.get("name") or (
        f"{source.name}_" + "_".join(_change_name(source, c) for c in listing))
    current.mutations = [{**c, "rotamer": results[k]["rotamer"], "score": results[k]["score"],
                          "clash_count": results[k]["clash_count"]} for k, c in enumerate(listing)]
    current.parent_id = source.id

    # Where every atom went: unchanged residues atom for atom, changed ones by name.
    old_to_new = [-1] * source.atom_count
    new_to_old = [-1] * current.atom_count
    changed = []
    by_index = {c["residueIndex"]: c for c in listing}
    for r, a in enumerate(source.residues):
        b = current.residues[r]
        change = by_index.get(r)
        if change is None:
            for k in range(a.end - a.start + 1):
                old_to_new[a.start + k] = b.start + k
                new_to_old[b.start + k] = a.start + k
            continue
        old_by_name = {}
        for i in range(a.start, a.end + 1):
            old_by_name[source.atom_name[i]] = i
        added = []
        kept = set()
        for j in range(b.start, b.end + 1):
            old = old_by_name.get(current.atom_name[j])
            if old is not None and old not in kept:
                old_to_new[old] = j
                new_to_old[j] = old
                kept.add(old)
            else:
                added.append(j)
        removed = [i for i in range(a.start, a.end + 1) if i not in kept]
        changed.append({"residueIndex": r, "label": change.get("label") or _label_of(source, a),
                        "from": a.name, "to": change["to"], "removed": removed, "added": added})
    return {"structure": current, "results": results,
            "mapping": {"atomOldToNew": old_to_new, "atomNewToOld": new_to_old, "changed": changed},
            "caveat": MODEL_CAVEAT}


def sequence_of(structure, chain=None):
    """One-letter sequence of the protein residues of a chain (by id), or of the only one."""
    s = read_structure(structure)
    ids = protein_chain_ids(s)
    ident = chain
    if isinstance(ident, Chain):
        ident = ident.id
    if ident is None:
        if len(ids) != 1:
            raise MutateError(f"this structure has {len(ids)} protein chains ({', '.join(ids)}): "
                              "name one", "ambiguous_chain")
        ident = ids[0]
    return "".join(AMINO["three_to_one"].get(res.name.upper(), "X") for res in s.residues
                   if res.kind == PROTEIN and s.chains[res.chain_index].id == ident)


def measure_chi(structure, residue_index):
    """Chi angles of a deposited residue, in degrees (what the library is measured against)."""
    s = read_structure(structure)
    res = s.residues[residue_index]
    out = []
    for quad in CHI_ATOMS.get(res.name.upper(), []):
        idx = [_atom_in(s, res, nm) for nm in quad]
        if any(v < 0 for v in idx):
            break
        out.append(_dihedral(s, idx[0], idx[1], idx[2], idx[3]))
    return out


def chi_difference(name, k, a, b):
    """Chi comparison that knows which angles repeat (a phenyl ring flipped is the same ring)."""
    repeat = (CHI_REPEATS.get(name) or {}).get(k + 1) or 360
    return _chi_gap(a, b, repeat)


# ---------------------------------------------------------------------------
# Text in, text out: what the tool layer calls.

_EXTRA_RECORDS = ("ANISOU", "SIGATM", "SIGUIJ")
_SERIAL_RECORDS = ("ATOM  ", "HETATM", "TER   ", "ANISOU", "SIGATM", "SIGUIJ")


def _pdb_key(line):
    """The key `parsePDB` groups residues by, for an ATOM/HETATM line."""
    return ((line[20:22].strip() or "A"), _to_int32(_parse_int(line[22:26], 0)),
            line[26] if len(line) > 26 and line[26] else " ", (line[17:20] or "UNK").strip().upper())


def _renamed(line, to):
    """`line` with its residue name replaced, nothing else touched."""
    return line[:17] + f"{to:>3}" + line[20:]


def _new_atom_line(template, serial, atom, to, b_factor):
    """A new ATOM/HETATM record in the file's own conventions, copied from a record
    of the same residue: record name, chain, residue number and insertion code, and
    its width (an element column only where the file has one)."""
    t = template.ljust(80)
    element = atom["element"].upper()
    name = atom["name"]
    name_field = (" " + name.ljust(3)) if len(element) == 1 and len(name) < 4 else name.ljust(4)[:4]
    x, y, z = (atom["x"] + 0.0, atom["y"] + 0.0, atom["z"] + 0.0)    # + 0.0: no "-0.000"
    full = (f"{t[:6]}{serial % 100000:5d} {name_field} {to:>3}{t[20:30]}"
            f"{x:8.3f}{y:8.3f}{z:8.3f}{1.0:6.2f}{b_factor:6.2f}          {element:>2}  ")
    width = max(len(template), 66)
    return full.ljust(width)[:width]


def mutate_pdb_text(pdb_text, raw_changes, **options):
    """Apply point mutations to PDB (or mmCIF) text and return `(new_text, results)`.

    The input is read the way the page reads it (first model, first alternate
    location), the swaps are made by `mutate_structure`, and the text is then
    edited, not regenerated: every record outside a mutated residue is copied
    byte for byte, ligands, ions, waters, TER, SEQRES, SSBOND and the rest included.
    For a mutated residue, the backbone records (N, CA, C, O, OXT) are kept with
    their serials, occupancies, B-factors and alternate-location labels, the
    residue name changed in columns 18-20 and nothing else, and the new side chain
    follows in PDB order: serials continue from the largest in the file, occupancy
    1.00, B-factor the mean of the backbone's, record name, chain, number and
    insertion code as the residue already had them. Records of the old side chain are
    dropped, hydrogens and alternate conformers included (the page does not read
    them either), with their ANISOU lines.

    NOT edited: SEQRES, SSBOND, LINK, CONECT, MODRES and the like are copied as they
    were and may now disagree with the mutated residue. mmCIF comes back as PDB:
    `design.as_pdb` is the repo's conversion and PDB is what it produces.

    `raw_changes` is anything `parse_mutations_for` reads. `results` is the list
    `mutate_structure` gives (one per change, in order); their `caveat` is
    `MODEL_CAVEAT`: a model, not a prediction."""
    text = _as_pdb_text(pdb_text, "structure")
    structure = read_structure(text)
    out = mutate_structure(structure, raw_changes, **options)
    results = out["results"]
    mutations = out["structure"].mutations
    lines = text.split("\n")
    line_of = structure.source_line or []

    # Which lines belong to which mutated residue.
    plan = {}          # residue index -> {first, keep: {name: line}, key}
    owner = {}         # line number -> residue index
    for change in mutations:
        r = change["residueIndex"]
        res = structure.residues[r]
        keep = {}
        numbers = []
        for i in range(res.start, res.end + 1):
            ln = line_of[i]
            numbers.append(ln)
            owner[ln] = r
            if structure.atom_name[i] in _BACKBONE5:
                keep[structure.atom_name[i]] = ln
        plan[r] = {"first": min(numbers), "keep": keep,
                   "key": (res.chain_id, res.seq, res.ins_code, res.name)}
    by_key = {p["key"]: r for r, p in plan.items()}

    # The same residue's records that the page does not read (other alternate
    # locations), and the records that hang off an atom record.
    model = 0
    last_atom = None
    attached = {}
    max_serial = 0
    for ln, raw in enumerate(lines):
        line = raw[:-1] if raw.endswith("\r") else raw
        record = line[:6]
        if record in _SERIAL_RECORDS:
            max_serial = max(max_serial, _parse_int(line[6:11], 0))
        if record == "MODEL ":
            model = _parse_int(line[10:14], model + 1)
        if record in ("ATOM  ", "HETATM"):
            last_atom = ln
            if ln not in owner and model <= 1 and len(line) >= 54:
                r = by_key.get(_pdb_key(line))
                if r is not None:
                    owner[ln] = r
        elif record in _EXTRA_RECORDS and last_atom is not None:
            attached.setdefault(last_atom, []).append(ln)
        else:
            last_atom = None
    for ln, extras in attached.items():
        if ln in owner:
            for extra in extras:
                owner[extra] = owner[ln]

    next_serial = max_serial
    block_of = {}
    for change, result in zip(mutations, results):
        r = change["residueIndex"]
        res = structure.residues[r]
        p = plan[r]
        to = result["to"]
        backbone_b = [structure.b_factor[i] for i in range(res.start, res.end + 1)
                      if structure.atom_name[i] in _BACKBONE5]
        mean_b = sum(backbone_b) / len(backbone_b) if backbone_b else 0.0
        template_ln = p["keep"].get("CA", next(iter(p["keep"].values())))
        template = lines[template_ln][:-1] if lines[template_ln].endswith("\r") else lines[template_ln]
        suffix = "\r" if lines[template_ln].endswith("\r") else ""
        block = []
        for atom in result["atoms"]:
            ln = p["keep"].get(atom["name"])
            if ln is not None and atom["name"] in _BACKBONE5:
                for number in [ln] + attached.get(ln, []):
                    raw = lines[number]
                    body = raw[:-1] if raw.endswith("\r") else raw
                    block.append(_renamed(body, to) + ("\r" if raw.endswith("\r") else ""))
            else:
                next_serial += 1
                block.append(_new_atom_line(template, next_serial, atom, to, mean_b) + suffix)
        block_of[p["first"]] = block

    new_lines = []
    for ln, raw in enumerate(lines):
        if ln in owner:
            block = block_of.get(ln)
            if block is not None:
                new_lines.extend(block)
            continue
        new_lines.append(raw)
    return "\n".join(new_lines), results
