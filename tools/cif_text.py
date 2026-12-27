"""A PDB file written as mmCIF the way the RCSB writes one, for tests that need one.

The repository holds PDB fixtures only, and a `.cif` is what the RCSB hands out by
default, so a test of anything that reads one starts here. Same column order and
conventions as an RCSB entry's `_atom_site` loop, including the ones a reader gets
wrong:

  * `label_asym_id` is not the chain people mean: `auth_asym_id` is, and the two
    differ (a hetero group gets a label chain of its own).
  * `label_seq_id` is `.` for a hetero atom; `auth_seq_id` is always there.
  * A name with a quote in it (`O5'`) is written in double quotes.
  * No alternate location and no insertion code are `.` and `?`.
  * `pdbx_PDB_model_num` counts models, and a reader must take the first.
"""

from __future__ import annotations

TAGS = ["group_PDB", "id", "type_symbol", "label_atom_id", "label_alt_id", "label_comp_id",
        "label_asym_id", "label_entity_id", "label_seq_id", "pdbx_PDB_ins_code",
        "Cartn_x", "Cartn_y", "Cartn_z", "occupancy", "B_iso_or_equiv",
        "pdbx_formal_charge", "auth_seq_id", "auth_comp_id", "auth_asym_id",
        "auth_atom_id", "pdbx_PDB_model_num"]


def atom_rows(pdb: str, model: int = 1, shift: float = 0.0, label_of: dict | None = None,
              start: int = 1) -> list:
    """The `_atom_site` rows of one model of `pdb`, as they would be written."""
    rows = []
    label_of = label_of or {}
    serial = start
    for line in pdb.splitlines():
        if not line.startswith(("ATOM", "HETATM")) or len(line) < 54:
            continue
        hetero = line.startswith("HETATM")
        atom = line[12:16].strip()
        quoted = f'"{atom}"' if "'" in atom else atom
        element = line[76:78].strip() or atom[:1]
        alt = line[16].strip() or "."
        insertion = line[26].strip() or "?"
        chain = line[21]
        label = "Z" if hetero else label_of.get(chain, chain)
        seq = line[22:26].strip()
        x, y, z = (float(line[30:38]) + shift, float(line[38:46]), float(line[46:54]))
        occupancy = line[54:60].strip() or "1.00"
        bfactor = line[60:66].strip() or "0.00"
        rows.append(" ".join([
            "HETATM" if hetero else "ATOM", str(serial), element, quoted, alt,
            line[17:20].strip(), label, "3" if hetero else "1", "." if hetero else seq,
            insertion, f"{x:.3f}", f"{y:.3f}", f"{z:.3f}", occupancy, bfactor, "?",
            seq, line[17:20].strip(), chain, quoted, str(model)]))
        serial += 1
    return rows


def pdb_to_cif(pdb: str, entry: str = "TEST", models: int = 1, label_of: dict | None = None,
               rows_after: list | None = None) -> str:
    """`pdb` as an mmCIF file: a header, other categories, and the atom loop.

    `models` repeats the atoms for each, moved one angstrom apart in x. `rows_after`
    are extra raw rows appended to the loop (a second alternate location, say).
    """
    body = []
    for model in range(1, models + 1):
        body += atom_rows(pdb, model=model, shift=float(model - 1), label_of=label_of,
                          start=len(body) + 1)
    body += list(rows_after or [])
    head = [f"data_{entry}", "#", f"_entry.id   {entry}", "#",
            "_struct.title", "'a test structure'", "#", "loop_"]
    head += [f"_atom_site.{tag}" for tag in TAGS]
    return "\n".join(head + body + ["#", ""]) + "\n"
