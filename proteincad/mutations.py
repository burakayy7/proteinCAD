"""Point mutations: what is asked for, and what it does to the sequences a
prediction is made from.

Standard library only. Two functions are the interface, and a third is what a
queue's far side asks again:

    parse_mutations(raw, chains)          what was written -> requests
    apply_mutations(requests, pdb, chains)  requests + the structure -> the changed
                                            sequences, and where each change is
    source_problems(source, chains, ref)  does the provenance still tell the truth?

A predicted structure of a mutant is not a stability change, an affinity or an
effect on function, and a predictor moves little for one substitution. Nothing
here says otherwise: this module only changes a letter and records where.

THE GRAMMAR. A JavaScript twin reads the same forms, so this is the whole list:

    {"A-45": "TRP"}        key = <chain>-<number><insertion code, if any>
    "A-45-TRP"             the same, as one string
    "A:L45W"               chain, the residue it is now, its number, what it becomes
    "A:Leu45Trp"           the same in three letters
    "L45W"                 no chain: only when exactly one protein chain is in play

`to` is one letter or three, in any case, one of the canonical 20. A string may
hold several, separated by commas, semicolons or spaces; a list may hold strings
and objects. Every refusal names its problem and the residue it is about.

POSITIONS. `index` in the provenance is 0-based, into the sequence of the
predicted chain whose id is `id`: `sequence[index]` is the new residue. That is
not always the structure's chain, because a chain with a gap in its backbone is
predicted as several (see `boltz_chains`), and it is not the residue number,
which keeps the file's own numbering and its insertion codes. Boltz's own
`modifications` positions are 1-based; these are not.
"""

from __future__ import annotations

import re

from .colab_worker import DNA_LETTER, NOT_A_LIGAND, ONE_LETTER, RNA_LETTER

MAX_MUTATIONS = 50
"""A point-mutation tool, not a redesign: past this it is a different job. Only
a bound on what a hand-written request can make the provenance."""

GROUP = re.compile(r"[A-Za-z0-9_.\-]{1,64}")

ONE_TO_THREE = {
    "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY",
    "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN",
    "P": "PRO", "Q": "GLN", "R": "ARG", "S": "SER", "T": "THR", "V": "VAL",
    "W": "TRP", "Y": "TYR",
}
THREE_TO_ONE = {three: one for one, three in ONE_TO_THREE.items()}

_STOPS = frozenset({"*", "STOP", "TER", "TERM", "TERMINATION"})
_DELETIONS = frozenset({"-", "DEL", "DELETE", "DELETION", "GAP"})
_UNKNOWN = frozenset({"X", "XAA", "UNK"})
_VARIANTS = (frozenset(ONE_LETTER) - frozenset(THREE_TO_ONE)) | frozenset(
    {"SEC", "PYL", "SEP", "TPO", "PTR", "U", "O"})
_WATER = frozenset({"HOH", "DOD", "WAT", "SOL"})

_CHAIN = r"[A-Za-z0-9]"
_KEY = re.compile(rf"^({_CHAIN})-(-?\d+)([A-Za-z]?)$")
_DASHED = re.compile(rf"^({_CHAIN})-(-?\d+)([A-Za-z]?)-([A-Za-z*]+)$")
_NAMED = re.compile(rf"^(?:({_CHAIN}):)?([A-Za-z]{{3}}|[A-Za-z])(-?\d+)([A-Za-z*]+)$")

FORMS = ("A-45-TRP, A:L45W, A:Leu45Trp, L45W (only when there is one protein chain), "
         "or {\"A-45\": \"TRP\"}")
_RECORD = ("chain", "number", "insertion", "id", "index", "from", "to")


def _label(chain, number, insertion="") -> str:
    return f"{chain}-{number}{insertion}"


# ------------------------------------------------------------------ parsing


def resolve_residue(token, what: str, stated: bool = False) -> str:
    """One or three letters, any case, as the three-letter name of one of the 20.

    A residue somebody says the structure *has* (`stated`) may be any three
    letters, because whether it is right is the structure's to say; one they
    want it to become may only be one of the 20.
    """
    text = str(token if token is not None else "").strip()
    up = text.upper()
    if up in ONE_TO_THREE:
        return ONE_TO_THREE[up]
    if up in THREE_TO_ONE:
        return up
    if stated and re.fullmatch(r"[A-Za-z0-9]{3}", text):
        return up
    if up in _STOPS:
        raise ValueError(
            f"{what}: `{text}` is a stop, not an amino acid. A stop shortens the protein; this "
            "changes one residue into another of the 20 canonical amino acids")
    if up in _DELETIONS:
        raise ValueError(
            f"{what}: `{text}` is a deletion, not an amino acid. A deletion moves every residue "
            "after it; this changes one residue into another of the 20 canonical amino acids")
    if up in _UNKNOWN:
        raise ValueError(
            f"{what}: `{text}` is an unknown residue, not an amino acid: name one of the 20")
    if up in _VARIANTS:
        raise ValueError(
            f"{what}: `{text}` is not one of the 20 canonical amino acids. HID, HIE and HIP are "
            "protonation states of histidine, which is HIS here; MSE, SEP and the other modified "
            "residues are not point mutations")
    raise ValueError(
        f"{what}: `{text}` is not one of the 20 canonical amino acids: "
        + " ".join(sorted(THREE_TO_ONE)) + " (or the one-letter codes)")


def _split_trail(trail: str) -> tuple:
    """(insertion code, what it becomes) from the letters after a residue number.

    One letter is the new residue; two are an insertion code and a new residue;
    three are a new residue in three letters; four are an insertion code and
    three letters. A stop or a deletion is itself, so it can be refused by name.
    """
    if trail.upper() in _STOPS | _DELETIONS | _UNKNOWN or len(trail) in (1, 3):
        return "", trail
    if len(trail) in (2, 4):
        return trail[0], trail[1:]
    return "", trail


def _one(text: str) -> dict:
    """One string in the grammar, as a request."""
    text = str(text).strip()
    found = _DASHED.match(text)
    if found:
        chain, number, insertion, to = found.groups()
        was = ""
    else:
        found = _NAMED.match(text)
        if not found:
            raise ValueError(f"`{text}` is not a mutation. Write {FORMS}")
        chain, was, number, trail = found.groups()
        insertion, to = _split_trail(trail)
        was = resolve_residue(was, text, stated=True)
    return {"chain": chain or "", "number": int(number), "insertion": insertion,
            "to": resolve_residue(to, text), "was": was, "text": text}


def _pair(key, value) -> dict:
    found = _KEY.match(str(key).strip())
    if not found:
        raise ValueError(f"`{key}` is not a residue: write chain-number, like A-45 "
                         "(and the insertion code after the number, like A-45A, if it has one)")
    chain, number, insertion = found.groups()
    if not isinstance(value, str):
        raise ValueError(f"{_label(chain, int(number), insertion)}: say what it becomes as a "
                         f"residue name, like \"TRP\" or \"W\" -- not {value!r}")
    where = _label(chain, int(number), insertion)
    return {"chain": chain, "number": int(number), "insertion": insertion,
            "to": resolve_residue(value, where), "was": "", "text": f"{key}: {value}"}


def _items(raw) -> list:
    if isinstance(raw, dict):
        return [_pair(key, value) for key, value in raw.items()]
    if isinstance(raw, str):
        return [_one(part) for part in re.split(r"[,;\s]+", raw.strip()) if part]
    if isinstance(raw, (list, tuple)):
        out: list = []
        for entry in raw:
            if isinstance(entry, (dict, str, list, tuple)):
                out += _items(entry)
            else:
                raise ValueError(f"a mutation is a string or an object, not {entry!r}")
        return out
    raise ValueError(f"mutate is a string, a list or an object: {FORMS}")


def parse_mutations(raw, chains=None) -> list:
    """What was written, as requests: [{chain, number, insertion, to, was, text}].

    `chains` is the protein chains of the structure that are in play, as the
    letters the file gives them: a mutation with no chain is read against the
    one there is, and refused where there are none or more than one. `to` is a
    three-letter name; `was` is what the writer said the residue is now, or "".
    Nothing is checked against a structure here: that is `apply_mutations`.
    """
    if raw in (None, "", [], {}, ()):
        return []
    out = _items(raw)
    letters = sorted({str(one) for one in (chains or [])})
    for request in out:
        if request["chain"]:
            continue
        if len(letters) == 1:
            request["chain"] = letters[0]
        elif not letters:
            raise ValueError(f"`{request['text']}` names no chain, and there is no protein chain "
                             "to read it against: write A:L45W")
        else:
            raise ValueError(
                f"`{request['text']}` names no chain, and there is more than one protein chain "
                f"({', '.join(letters)}): write the chain, like {letters[0]}:{request['text']}")
    seen: dict = {}
    for request in out:
        key = (request["chain"], request["number"], request["insertion"])
        where = _label(*key)
        if key in seen:
            raise ValueError(f"{where} is given twice ({seen[key]} and {request['to']}): "
                             "one change at a position")
        seen[key] = request["to"]
    if len(out) > MAX_MUTATIONS:
        raise ValueError(f"{len(out)} mutations is more than a point-mutation job takes "
                         f"({MAX_MUTATIONS}); this is for a few residues, not a redesign")
    return out


def group_of(value) -> str:
    """The label a wild-type job and its mutants share, or "" when there is none."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not GROUP.fullmatch(value):
        raise ValueError(f"group is a label of 1 to 64 letters, digits, `_`, `.` or `-`, "
                         f"not {value!r}")
    return value


# ------------------------------------------------------- reading a structure


class Structure:
    """The residues of a structure, in the order and with the classes
    `boltz_chains` gives them -- first model only, one entry for each distinct
    (chain, number and insertion code, name), protein where N, CA and C are there.

    Kept separate from `boltz_chains` because that function throws away the
    insertion codes and the names, which is what a mutation is addressed by.
    """

    def __init__(self, pdb_text: str):
        self.order: list = []
        self.atoms: dict = {}
        for line in str(pdb_text).splitlines():
            if line.startswith("ENDMDL"):
                break
            if not line.startswith(("ATOM", "HETATM")) or len(line) < 54:
                continue
            key = (line[21], line[22:27], line[17:20].strip().upper())
            if key not in self.atoms:
                self.atoms[key] = set()
                self.order.append(key)
            self.atoms[key].add(line[12:16].strip())

    @staticmethod
    def where(key) -> tuple:
        """(chain, number, insertion code), or number None if the file's is unreadable."""
        try:
            number = int(key[1][:4])
        except ValueError:
            number = None
        return key[0], number, key[1][4:5].strip()

    def kind(self, key) -> str:
        atoms, name = self.atoms[key], key[2]
        if {"N", "CA", "C"} <= atoms:
            return "protein"
        if name in DNA_LETTER:
            return "dna"
        if name in RNA_LETTER and any(a.endswith("'") for a in atoms):
            return "rna"
        return "other"

    def find(self, chain, number, insertion) -> list:
        return [key for key in self.order if self.where(key) == (chain, number, insertion)]

    def protein(self) -> dict:
        """{chain letter: [residue keys]} for the protein residues, in file order."""
        out: dict = {}
        for key in self.order:
            if self.kind(key) == "protein":
                out.setdefault(key[0], []).append(key)
        return out


def _predicted(chains) -> dict:
    """{structure chain letter: [positions in `chains` of its protein pieces]}."""
    out: dict = {}
    for at, entry in enumerate(chains or []):
        origin = entry.get("from") if isinstance(entry, dict) else None
        if isinstance(entry, dict) and entry.get("type") == "protein" \
                and isinstance(origin, dict) and origin.get("chain"):
            out.setdefault(origin["chain"], []).append(at)
    return out


def slots(structure: Structure, chains) -> dict:
    """{residue key: (position in `chains`, index in its sequence)} for the
    protein residues of the chains being predicted.

    The pieces of one structure chain, taken in order, are its protein residues
    end to end, because `boltz_chains` cuts a chain where its backbone breaks and
    nowhere else. So the k-th residue is found by counting along the pieces, and
    the numbering of the file never has to be trusted to be tidy. Raises when the
    count does not come out: a structure and a list of chains that were not read
    from one another.
    """
    pieces = _predicted(chains)
    out: dict = {}
    for chain, keys in structure.protein().items():
        if chain not in pieces:
            continue
        places = [(at, i) for at in pieces[chain] for i in range(len(chains[at]["sequence"]))]
        if len(places) != len(keys):
            raise ValueError(
                f"chain {chain} has {len(keys)} protein residues in the structure and "
                f"{len(places)} in the chains it is predicted as: they were not read from one "
                "another")
        for key, place in zip(keys, places):
            out[key] = place
    return out


def _residue_not_found(structure: Structure, chain, number, insertion) -> str:
    where = _label(chain, number, insertion)
    present = sorted({key[0] for key in structure.order})
    if chain not in present:
        return (f"{where} is not in this structure: it has no chain {chain} "
                f"(it has {', '.join(present) or 'no atoms'})")
    numbers = [structure.where(key)[1] for key in structure.protein().get(chain, [])]
    numbers = [n for n in numbers if n is not None]
    span = f" Chain {chain}'s protein runs {min(numbers)} to {max(numbers)}." if numbers else ""
    codes = sorted({structure.where(key)[2] for key in structure.order
                    if structure.where(key)[:2] == (chain, number) and structure.where(key)[2]})
    hint = ""
    if codes and not insertion:
        hint = (f" Residue {number} has an insertion code: write "
                + " or ".join(_label(chain, number, one) for one in codes) + ".")
    elif insertion and structure.find(chain, number, ""):
        hint = f" Residue {number} has no insertion code {insertion}: write {_label(chain, number)}."
    return f"{where} is not in this structure.{span}{hint}"


# ------------------------------------------------------------------ applying


def apply_mutations(requests, pdb_text: str, chains) -> tuple:
    """(the chains with their sequences changed, where each change is).

    `chains` are what `boltz_chains` read off `pdb_text`, and are not modified:
    a chain that changes is a copy. The provenance is
    `[{chain, number, insertion, id, index, from, to}]` in the order asked, with
    `from` and `to` three-letter names. Raises ValueError, naming the residue,
    for everything a mutation can be wrong about.
    """
    requests = list(requests or [])
    if not requests:
        return list(chains), []
    structure = Structure(pdb_text)
    predicted = _predicted(chains)
    places = slots(structure, chains)
    out = list(chains)
    edits: dict = {}
    provenance: list = []
    for request in requests:
        chain, number, insertion = request["chain"], request["number"], request["insertion"]
        where = _label(chain, number, insertion)
        found = structure.find(chain, number, insertion)
        if not found:
            raise ValueError(_residue_not_found(structure, chain, number, insertion))
        if chain not in predicted:
            raise ValueError(
                f"{where} is on chain {chain}, which is not among the chains being predicted "
                f"({', '.join(sorted(predicted)) or 'none'}): choose it with `chains`, or "
                "mutate a residue of one that is")
        protein = [key for key in found if structure.kind(key) == "protein"]
        if not protein:
            key = found[0]
            kind = structure.kind(key)
            what = ("a nucleotide" if kind in ("dna", "rna") else "a water" if key[2] in _WATER
                    else "an ion or a common additive" if key[2] in NOT_A_LIGAND else "a ligand")
            raise ValueError(f"{where} is {key[2]}, {what}, not a protein residue: only the "
                             "protein can be mutated")
        if len(protein) > 1:
            raise ValueError(
                f"{where} is more than one residue in this structure "
                f"({', '.join(key[2] for key in protein)}: alternate residue types at one "
                "position), so it is not clear which to change")
        key = protein[0]
        at, index = places[key]
        name = key[2]
        letter = ONE_LETTER.get(name, "X")
        if letter == "X":
            raise ValueError(
                f"{where} is {name} in this structure, which is not one of the 20 amino acids, "
                "so there is no wild-type residue to change it from")
        if request.get("was"):
            said = request["was"]
            if ONE_LETTER.get(said, said) != letter:
                raise ValueError(f"{where} is {name} in this structure, not {said}: numbering?")
        target = THREE_TO_ONE[request["to"]]
        if target == letter:
            raise ValueError(f"{where}: that is already the wild-type residue ({name} in this "
                             "structure)")
        edits.setdefault(at, list(chains[at]["sequence"]))
        if edits[at][index] != letter:
            raise ValueError(f"{where}: the structure says {name} but the chain's sequence has "
                             f"{edits[at][index]} there: they were not read from one another")
        edits[at][index] = target
        provenance.append({"chain": chain, "number": number, "insertion": insertion,
                           "id": chains[at]["id"], "index": index,
                           "from": ONE_TO_THREE[letter], "to": request["to"]})
    for at, letters in edits.items():
        out[at] = {**chains[at], "sequence": "".join(letters)}
    return out, provenance


# ---------------------------------------------------------------- describing


def label_of(record: dict) -> str:
    return _label(record["chain"], record["number"], record["insertion"])


def one_letter(record: dict) -> str:
    return THREE_TO_ONE[record["from"]] + str(record["number"]) + record["insertion"] \
        + THREE_TO_ONE[record["to"]]


def tag_of(provenance: list, protein_chains: int = 1) -> str:
    """`L45W`, or `A.L45W` where there is more than one protein chain to mix up;
    several joined by `_`. Letters, digits, dot and underscore only, because a
    name like this ends up in file names."""
    tags = [(f"{record['chain']}." if protein_chains > 1 else "") + one_letter(record)
            for record in provenance]
    if len(tags) > 4:
        tags = tags[:3] + [f"{len(tags) - 3}more"]
    return "_".join(tags)


def job_name(name: str, provenance: list, protein_chains: int = 1) -> str:
    tail = "-" + tag_of(provenance, protein_chains)
    return (str(name or "complex")[:max(1, 120 - len(tail))] + tail)[:120]


def notes_for(provenance: list, seeded: bool = True) -> list:
    """What a reader of the result must not take it to say.

    `seeded` is whether the job was given a seed. Without one the worker draws
    its own, so a wild-type run and a mutant run differ by sampling as well as by
    the substitution, and the two are not a comparison.
    """
    if not provenance:
        return []
    changes = ", ".join(f"{label_of(r)} {r['from']}->{r['to']}" for r in provenance)
    out = [
        f"{changes}: the model was asked for this sequence; the reference is the unmutated "
        "structure, so the distance from the reference (rmsd_to_reference, and target_rmsd "
        "where a binder is named) measures distance from the original",
        "A predicted structure of a mutant is not a stability change, an affinity or an effect "
        "on function, and a predictor moves little for one substitution: read it against the "
        "same prediction of the wild type, not against the deposited structure alone",
    ]
    if not seeded:
        out.append("No seed was given, so this run draws its own. A wild-type run with another "
                   "seed differs from it by sampling as well as by the mutation: give both the "
                   "same `seed` to compare them")
    return out


# ----------------------------------------------- the far side of the queue


def source_problems(source, chains, reference) -> list:
    """What is wrong with the provenance a spec carries, as sentences.

    Asked again where the spec arrives, because a spec can be edited by hand on
    its way. Whatever `source.mutations` says must be what the chains and the
    reference structure say: every change listed is in the sequence, and every
    place the sequence differs from the structure is listed. A spec with no
    `mutations` is not examined: there is nothing it claims.
    """
    if not isinstance(source, dict):
        return []
    found: list = []
    if "group" in source:
        try:
            group_of(source["group"])
        except ValueError as error:
            found.append(f"source.{error}")
    if "mutations" not in source:
        return found
    listed = source["mutations"]
    if not isinstance(listed, list):
        return found + ["source.mutations must be a list"]
    if not listed:
        return found
    if len(listed) > MAX_MUTATIONS:
        return found + [f"source.mutations lists {len(listed)} changes; {MAX_MUTATIONS} at most"]
    claimed: dict = {}
    for position, record in enumerate(listed, start=1):
        what = f"source.mutations[{position}]"
        if not isinstance(record, dict) or set(record) != set(_RECORD):
            found.append(f"{what} is {{{', '.join(_RECORD)}}}")
            continue
        okay = (isinstance(record["chain"], str) and len(record["chain"]) == 1
                and isinstance(record["number"], int) and not isinstance(record["number"], bool)
                and isinstance(record["insertion"], str) and len(record["insertion"]) <= 1
                and isinstance(record["id"], str)
                and isinstance(record["index"], int) and not isinstance(record["index"], bool)
                and record["index"] >= 0
                and record["from"] in THREE_TO_ONE and record["to"] in THREE_TO_ONE)
        if not okay:
            found.append(f"{what} has a field that is not what it should be: chain and id are "
                         "one character, number and index whole numbers, and from and to one "
                         "of the 20 residues")
            continue
        if record["from"] == record["to"]:
            found.append(f"{what} ({label_of(record)}) changes {record['from']} to itself")
            continue
        place = (record["id"], record["index"])
        if place in claimed:
            found.append(f"{what} is the same position as another entry")
            continue
        claimed[place] = record
    if found:
        return found
    if not isinstance(chains, list) or not str(reference or "").strip():
        return ["source.mutations is a claim about the structure the chains were read from, "
                "and this spec carries none (no reference)"]
    by_id = {entry.get("id"): at for at, entry in enumerate(chains)
             if isinstance(entry, dict) and entry.get("type") == "protein"}
    try:
        places = slots(Structure(reference), chains)
    except (ValueError, KeyError, TypeError) as error:
        return [f"source.mutations cannot be checked: {error}"]
    differ: dict = {}
    for key, (at, index) in places.items():
        was = ONE_LETTER.get(key[2], "X")
        now = chains[at]["sequence"][index]
        if was != now:
            differ[(chains[at]["id"], index)] = (key, was, now)
    for place, record in claimed.items():
        label = label_of(record)
        at = by_id.get(record["id"])
        if at is None or (chains[at].get("from") or {}).get("chain") != record["chain"]:
            found.append(f"source.mutations says {label} is in chain {record['id']}, which is "
                         f"not a piece of structure chain {record['chain']} here")
            continue
        numbers = (chains[at].get("from") or {}).get("numbers") or []
        if record["index"] >= len(chains[at]["sequence"]) or (
                numbers and numbers[record["index"]] != record["number"]):
            found.append(f"source.mutations says {label} is at index {record['index']}, which "
                         "is not where that residue number is in the chain")
            continue
        if place not in differ:
            found.append(f"source.mutations says {label} {record['from']}->{record['to']}, but "
                         "the chain's sequence there is the structure's own: nothing was changed")
            continue
        key, was, now = differ[place]
        where = Structure.where(key)
        if where != (record["chain"], record["number"], record["insertion"]):
            found.append(f"source.mutations says {label} is at index {record['index']}, but "
                         f"that is residue {_label(*where)} in the structure")
        elif (THREE_TO_ONE[record["from"]], THREE_TO_ONE[record["to"]]) != (was, now):
            found.append(f"source.mutations says {label} {record['from']}->{record['to']}, but "
                         f"the structure has {key[2]} there and the sequence has "
                         f"{ONE_TO_THREE.get(now, now)}")
    for place, (key, was, now) in differ.items():
        if place not in claimed:
            found.append(f"the sequence of chain {place[0]} differs from the structure at "
                         f"{_label(*Structure.where(key))} ({key[2]}->"
                         f"{ONE_TO_THREE.get(now, now)}), and source.mutations does not say so")
    return found
