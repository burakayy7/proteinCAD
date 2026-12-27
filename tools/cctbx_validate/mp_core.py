"""MolProbity-style validation (everything except clashscore) using cctbx/mmtbx.

Runs INSIDE the cctbx venv:  ~/.proteincad/cctbx/bin/python -I mp_core.py MODEL [options]
Prints one JSON object on stdout. Exit 0 = analysed (even if nothing could be
measured: every section says why), 2 = input unreadable.

Options:
  --no-cdl            Engh & Huber targets only (default: conformation-dependent
                      library, which is what reproduces the wwPDB report's RMSZ)
  --clashscore X      a clashscore from probe; enables the overall MolProbity score
  --no-geometry       skip bond/angle (no monomer library needed)
  --all-residues      include every residue, not only outliers, in the lists
"""
from __future__ import absolute_import, division, print_function

import io
import json
import math
import os
import sys
import time


def _err(msg):
    sys.stderr.write(msg + "\n")


def _parse_args(argv):
    opts = {"path": None, "cdl": True, "clashscore": None, "geometry": True,
            "all": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--no-cdl":
            opts["cdl"] = False
        elif a == "--cdl":
            opts["cdl"] = True
        elif a == "--clashscore":
            i += 1
            opts["clashscore"] = float(argv[i])
        elif a == "--no-geometry":
            opts["geometry"] = False
        elif a == "--all-residues":
            opts["all"] = True
        elif opts["path"] is None:
            opts["path"] = a
        else:
            raise SystemExit("unexpected argument: %r" % a)
        i += 1
    if opts["path"] is None:
        raise SystemExit(__doc__)
    return opts


def _rid(r):
    """Residue id dict from an mmtbx validation result."""
    d = {"model": (getattr(r, "model_id", "") or "").strip() or "1",
         "chain": (r.chain_id or "").strip(),
         "resseq": r.resseq.strip(),
         "icode": (r.icode or "").strip(),
         "resname": r.resname.strip(),
         "altloc": (r.altloc or "").strip()}
    return d


def _pct(n, d):
    return None if not d else round(100.0 * n / d, 2)


def _quiet():
    """Swallow chatter that mmtbx writes to stdout so our stdout stays JSON."""
    return io.StringIO()


def describe_input(hierarchy):
    from iotbx.pdb import common_residue_names_get_class as rclass
    info = {"n_models": len(hierarchy.models()), "n_chains": 0, "n_atoms": 0,
            "n_protein_residues": 0, "n_na_residues": 0, "n_hetero_residues": 0,
            "hetero_resnames": {}, "n_water": 0, "has_hydrogens": False,
            "protein_backbone_only": None, "all_glycine": None,
            "residues_missing_sidechain_atoms": 0}
    bb = {"N", "CA", "C", "O", "OXT", "CB"}
    m0 = hierarchy.models()[0] if hierarchy.models() else None
    side_atoms = 0
    gly = 0
    if m0 is not None:
        info["n_chains"] = len(m0.chains())
        for rg in m0.residue_groups():
            ag = rg.atom_groups()[0]
            cls = rclass(ag.resname)
            names = set(a.name.strip() for a in ag.atoms())
            if cls in ("common_amino_acid", "modified_amino_acid"):
                info["n_protein_residues"] += 1
                if ag.resname.strip() == "GLY":
                    gly += 1
                heavy = set(n for a, n in ((a, a.name.strip()) for a in ag.atoms())
                            if a.element.strip().upper() not in ("H", "D"))
                extra = heavy - bb
                side_atoms += len(extra)
                if ag.resname.strip() not in ("GLY", "ALA") and not extra:
                    info["residues_missing_sidechain_atoms"] += 1
            elif cls in ("common_rna_dna", "modified_rna_dna", "ccp4_mon_lib_rna_dna"):
                info["n_na_residues"] += 1
            elif cls == "common_water":
                info["n_water"] += 1
            else:
                info["n_hetero_residues"] += 1
                rn = ag.resname.strip()
                info["hetero_resnames"][rn] = info["hetero_resnames"].get(rn, 0) + 1
    atoms = hierarchy.atoms()
    info["n_atoms"] = atoms.size()
    info["has_hydrogens"] = any(a.element.strip().upper() in ("H", "D") for a in atoms)
    if info["n_protein_residues"]:
        info["protein_backbone_only"] = side_atoms == 0
        info["all_glycine"] = gly == info["n_protein_residues"]
    # Peptide C(i)-N(i+1) distances between consecutive protein residues (model 1).
    # A long one with consecutive numbering is broken geometry, not a gap; such
    # residues silently drop out of the Ramachandran denominator.
    broken, gaps = [], []
    if m0 is not None:
        for ch in m0.chains():
            prev = None
            for rg in ch.residue_groups():
                ag = rg.atom_groups()[0]
                if rclass(ag.resname) not in ("common_amino_acid", "modified_amino_acid"):
                    prev = None
                    continue
                n_at = next((a for a in ag.atoms() if a.name.strip() == "N"), None)
                if prev is not None and n_at is not None:
                    d = math.sqrt(sum((p - q) ** 2 for p, q in zip(prev[1].xyz, n_at.xyz)))
                    if d > 2.0:
                        rec = {"chain": ch.id.strip(), "from": prev[0], "to": rg.resseq.strip() +
                               rg.icode.strip(), "C_N_A": round(d, 2)}
                        try:
                            consecutive = rg.resseq_as_int() - prev[2] == 1
                        except Exception:
                            consecutive = False
                        (broken if consecutive else gaps).append(rec)
                c_at = next((a for a in ag.atoms() if a.name.strip() == "C"), None)
                prev = (rg.resseq.strip() + rg.icode.strip(), c_at, rg.resseq_as_int()) if c_at else None
    info["broken_peptides"] = broken
    info["numbering_gaps"] = gaps
    return info


def run_rama(hierarchy, want_all):
    from mmtbx.validation import ramalyze as R
    with_out = _quiet()
    r = R.ramalyze(pdb_hierarchy=hierarchy, outliers_only=False, out=with_out,
                   quiet=True)
    labels = {R.RAMALYZE_OUTLIER: "OUTLIER", R.RAMALYZE_ALLOWED: "Allowed",
              R.RAMALYZE_FAVORED: "Favored"}
    rows = []
    for x in r.results:
        ev = labels.get(x.rama_type, str(x.rama_type))
        if want_all or ev != "Favored":
            d = _rid(x)
            d.update({"eval": ev, "class": R.res_type_labels[x.res_type],
                      "phi": round(x.phi, 1), "psi": round(x.psi, 1),
                      "score_pct": round(x.score, 3)})
            rows.append(d)
    out = {"n_total": r.n_total, "n_favored": r.n_favored, "n_allowed": r.n_allowed,
           "n_outliers": r.n_outliers,
           "percent_favored": _pct(r.n_favored, r.n_total),
           "percent_allowed": _pct(r.n_allowed, r.n_total),
           "percent_outliers": _pct(r.n_outliers, r.n_total),
           "by_model": {k: {"n_total": r.n_total_by_model[k],
                            "n_outliers": r.n_outliers_by_model[k],
                            "n_favored": r.n_favored_by_model[k]}
                        for k in r.n_total_by_model} if len(r.n_total_by_model) > 1 else None,
           "residues": rows,
           "note": "counted once per residue (altloc A or blank); Top8000 contours"}
    if r.n_total == 0:
        out["status"] = "not_measured"
        out["reason"] = "no residue with a complete phi/psi (needs N, CA, C of i and C(i-1), N(i+1))"
    else:
        out["status"] = "ok"
    return out


def run_rota(hierarchy, want_all):
    from mmtbx.validation import rotalyze as T
    r = T.rotalyze(pdb_hierarchy=hierarchy, outliers_only=False, out=_quiet(),
                   quiet=True)
    rows = []
    for x in r.results:
        ev = x.evaluation
        if want_all or ev == "OUTLIER":
            d = _rid(x)
            d.update({"eval": ev, "rotamer": x.rotamer_name,
                      "score_pct": round(x.score, 2),
                      "chi": [None if c is None else round(c, 1)
                              for c in (getattr(x, "chi_angles", None) or [])]})
            rows.append(d)
    # mmtbx counts every alternate conformer; wwPDB counts each residue once.
    # Keep one conformer per residue (blank or A first) for the headline numbers.
    per_res = {}
    for x in r.results:
        k = (x.model_id, x.chain_id, x.resseq, x.icode)
        alt = (x.altloc or "").strip()
        if k not in per_res or alt in ("", "A"):
            per_res[k] = x.evaluation
    n_res = len(per_res)
    n_res_out = sum(1 for v in per_res.values() if v == "OUTLIER")
    n_res_fav = sum(1 for v in per_res.values() if v == "Favored")
    out = {"n_total": n_res, "n_outliers": n_res_out, "n_favored": n_res_fav,
           "percent_outliers": _pct(n_res_out, n_res),
           "percent_favored": _pct(n_res_fav, n_res),
           "all_conformers": {"n_total": r.n_total, "n_outliers": r.n_outliers,
                              "n_allowed": r.n_allowed, "n_favored": r.n_favored,
                              "percent_outliers": _pct(r.n_outliers, r.n_total)},
           "by_model": {k: {"n_total": r.n_total_by_model[k],
                            "n_outliers": r.n_outliers_by_model[k]}
                        for k in r.n_total_by_model} if len(r.n_total_by_model) > 1 else None,
           "residues": rows,
           "note": ("one conformer per residue (blank/A), as the wwPDB report counts; "
                    "residues with complete side chains only; GLY/ALA have no rotamer")}
    if r.n_total == 0:
        out["status"] = "not_measured"
        out["reason"] = ("no side chain with every chi atom present "
                         "(backbone-only, poly-Gly/Ala, or truncated side chains)")
    else:
        out["status"] = "ok"
    return out


def run_cbeta(hierarchy, want_all):
    from mmtbx.validation import cbetadev as C
    r = C.cbetadev(pdb_hierarchy=hierarchy, outliers_only=False, out=_quiet(),
                   quiet=True)
    rows = []
    for x in r.results:
        if want_all or x.is_outlier():
            d = _rid(x)
            d.update({"deviation_A": round(x.deviation, 3), "outlier": bool(x.is_outlier())})
            rows.append(d)
    n_total = r.get_result_count() if hasattr(r, "get_result_count") else len(r.results)
    out = {"n_total": n_total, "n_outliers": r.n_outliers,
           "percent_outliers": _pct(r.n_outliers, n_total),
           "cutoff_A": 0.25, "residues": rows}
    if n_total == 0:
        out["status"] = "not_measured"
        out["reason"] = "no non-Gly residue with N, CA, C and CB"
    else:
        out["status"] = "ok"
    return out


def run_omega(hierarchy, want_all):
    from mmtbx.validation import omegalyze as O
    r = O.omegalyze(pdb_hierarchy=hierarchy, nontrans_only=not want_all,
                    out=_quiet(), quiet=True)
    names = {0: "trans", 1: "cis", 2: "twisted"}
    rows = []
    for x in r.results:
        d = _rid(x)
        d.update({"omega": None if x.omega is None else round(x.omega, 1),
                  "type": names.get(x.omega_type, str(x.omega_type)),
                  "is_pro": x.res_type == 1})
        rows.append(d)
    gen, pro = r.omega_count
    return {"status": "ok" if sum(r.residue_count) else "not_measured",
            "n_peptides": sum(r.residue_count),
            "n_cis_pro": pro[1], "n_cis_general": gen[1],
            "n_twisted": gen[2] + pro[2], "residues": rows}


def run_geometry(pdb_inp, use_cdl, want_all):
    """Bond/angle Z-scores against the monomer library (mon_lib + geostd).

    Same restraint setup as molprobity.mp_validate_bonds (CDL on by default),
    hydrogens ignored, no symmetry-generated restraints. Reports 4-sigma
    (MolProbity) and 5-sigma (wwPDB report) outlier counts and RMSZ over
    polymer heavy atoms. Bonds that cctbx infers between residues that are not
    sequence neighbours (other than SG-SG) are reported separately: they come
    from atoms overlapping, not from chemistry.
    """
    import mmtbx.model
    from cctbx import geometry_restraints
    from iotbx.pdb import common_residue_names_get_class as rclass
    log = _quiet()
    model = mmtbx.model.manager(model_input=pdb_inp, log=log)
    model.set_stop_for_unknowns(False)
    p = mmtbx.model.manager.get_default_pdb_interpretation_params()
    pi = p.pdb_interpretation
    pi.allow_polymer_cross_special_position = True
    pi.flip_symmetric_amino_acids = False
    pi.clash_guard.nonbonded_distance_threshold = None
    pi.restraints_library.cdl = use_cdl
    model.process(make_restraints=True, pdb_interpretation_params=p)
    grm = model.get_restraints_manager().geometry
    hierarchy = model.get_hierarchy()
    atoms = hierarchy.atoms()
    sites = atoms.extract_xyz()
    polymer = ("common_amino_acid", "modified_amino_acid", "common_rna_dna",
               "modified_rna_dna", "ccp4_mon_lib_rna_dna")

    def isH(i):
        return atoms[i].element.strip().upper() in ("H", "D")

    def lab(i):
        a = atoms[i]
        ag = a.parent()
        rg = ag.parent()
        ch = rg.parent()
        md = ch.parent()
        return {"model": (md.id or "").strip() or "1", "chain": ch.id.strip(),
                "resseq": rg.resseq.strip(), "icode": rg.icode.strip(),
                "resname": ag.resname.strip(), "altloc": ag.altloc.strip(),
                "atom": a.name.strip()}

    # residue_group order within each chain, to tell sequence neighbours apart
    order = {}
    for md in hierarchy.models():
        for ch in md.chains():
            for k, rg in enumerate(ch.residue_groups()):
                order[(md.id, ch.id, rg.resseq, rg.icode)] = (ch.id, k)

    def pos(i):
        a = atoms[i]
        rg = a.parent().parent()
        ch = rg.parent()
        return order.get((ch.parent().id, ch.id, rg.resseq, rg.icode))

    nonseq = []

    def collect(kind, proxies, fn):
        z2 = 0.0
        n = 0
        n4 = 0
        n5 = 0
        rows = []
        skipped_h = 0
        skipped_nonpolymer = 0
        for proxy in proxies:
            iseqs = list(proxy.i_seqs)
            if any(isH(i) for i in iseqs):
                skipped_h += 1
                continue
            if not all(rclass(atoms[i].parent().resname) in polymer for i in iseqs):
                skipped_nonpolymer += 1
                continue
            rr = fn(sites, proxy)
            if kind == "bond":
                p0, p1 = pos(iseqs[0]), pos(iseqs[1])
                ssbond = (atoms[iseqs[0]].name.strip() == "SG" and
                          atoms[iseqs[1]].name.strip() == "SG")
                if (p0 is None or p1 is None or p0[0] != p1[0] or abs(p0[1] - p1[1]) > 1) \
                        and not ssbond:
                    l0, l1 = lab(iseqs[0]), lab(iseqs[1])
                    nonseq.append({"atoms_full": ["%s %s%s %s %s" % (l["chain"], l["resseq"], l["icode"],
                                                                  l["resname"], l["atom"])
                                                  for l in (l0, l1)],
                                   "distance_A": round(rr.distance_model, 3)})
                    continue
            sigma = math.sqrt(1.0 / rr.weight) if rr.weight > 0 else None
            if not sigma:
                continue
            z = -rr.delta / sigma  # (model - ideal) / sigma
            n += 1
            z2 += z * z
            if abs(z) >= 4:
                n4 += 1
            if abs(z) >= 5:
                n5 += 1
            if want_all or abs(z) >= 4:
                labs = [lab(i) for i in iseqs]
                centre = labs[1] if len(labs) == 3 else labs[0]
                row = {k: centre[k] for k in ("model", "chain", "resseq", "icode",
                                              "resname", "altloc")}
                row["atoms"] = [l["atom"] if (l["chain"], l["resseq"], l["icode"]) ==
                                (centre["chain"], centre["resseq"], centre["icode"])
                                else "%s(%s%s)" % (l["atom"], l["resseq"], l["icode"])
                                for l in labs]
                row["atoms_full"] = ["%s %s%s %s" % (l["chain"], l["resseq"], l["icode"], l["atom"])
                                     for l in labs]
                row["z"] = round(z, 2)
                row["ideal"] = round(rr.distance_ideal if kind == "bond" else rr.angle_ideal, 3)
                row["model_value"] = round(rr.distance_model if kind == "bond" else rr.angle_model, 3)
                row["sigma"] = round(sigma, 4)
                rows.append(row)
        rows.sort(key=lambda r: -abs(r["z"]))
        return {"n_total": n, "rmsz": round(math.sqrt(z2 / n), 3) if n else None,
                "n_outliers_4sigma": n4, "n_outliers_5sigma": n5,
                "percent_outliers_4sigma": _pct(n4, n),
                "skipped_hydrogen_terms": skipped_h,
                "skipped_nonpolymer_terms": skipped_nonpolymer,
                "outliers": rows}

    bond_proxies = grm.pair_proxies(sites_cart=sites).bond_proxies.simple
    bonds = collect("bond", bond_proxies,
                    lambda s, pr: geometry_restraints.bond(sites_cart=s, proxy=pr))
    angles = collect("angle", grm.angle_proxies,
                     lambda s, pr: geometry_restraints.angle(sites_cart=s, proxy=pr))
    # Chiral volumes, classified by mmtbx's own rules (molprobity.chiral_validation):
    # >4 sigma outlier; >20 sigma (22 for Pro) handedness swap; Val CB / Leu CG
    # swaps are naming errors, not geometry. 'inverted' is the plain sign test
    # (model volume opposite in sign to ideal), which is what wwPDB calls WRONG HAND.
    from mmtbx.validation import restraints as VR
    from mmtbx.validation import get_atoms_info
    chir_rows, n_chir, n_swap, n_tetra, n_pseudo, n_inv = [], 0, 0, 0, 0, 0
    for proxy in grm.chirality_proxies:
        iseqs = list(proxy.i_seqs)
        if any(isH(i) for i in iseqs):
            continue
        if not all(rclass(atoms[i].parent().resname) in polymer for i in iseqs):
            continue
        rr = geometry_restraints.chirality(sites_cart=sites, proxy=proxy)
        res = VR.chirality(atoms_info=get_atoms_info(atoms, proxy.i_seqs), target=rr.volume_ideal,
                           delta=rr.delta, model=rr.volume_model,
                           sigma=geometry_restraints.weight_as_sigma(rr.weight),
                           residual=rr.residual(), outlier=True, xyz=None)
        n_chir += 1
        kind = res.outlier_type()
        inverted = (not proxy.both_signs) and rr.volume_ideal * rr.volume_model < 0
        if inverted:
            n_inv += 1
        if kind is None and not inverted and not want_all:
            continue
        if kind == "Chiral handedness swap":
            n_swap += 1
        elif kind == "Tetrahedral geometry outlier":
            n_tetra += 1
        elif kind == "Pseudochiral naming error":
            n_pseudo += 1
        l0 = lab(iseqs[0])
        chir_rows.append({"model": l0["model"], "chain": l0["chain"], "resseq": l0["resseq"],
                          "icode": l0["icode"], "resname": l0["resname"], "altloc": l0["altloc"],
                          "atom": l0["atom"], "sigmas": round(res.score, 2),
                          "volume_ideal": round(rr.volume_ideal, 3),
                          "volume_model": round(rr.volume_model, 3), "type": kind,
                          "inverted": bool(inverted)})
    chir = {"n_total": n_chir, "n_inverted": n_inv, "n_handedness_swaps": n_swap,
            "n_tetrahedral_outliers": n_tetra, "n_pseudochiral_naming": n_pseudo,
            "outliers": chir_rows}

    # Residues the library had no entry for (left unrestrained): cctbx only
    # says so in its log.
    import re
    unknown = {}
    for m in re.finditer(r"Unknown residues:\s*\{([^}]*)\}", log.getvalue()):
        for kv in m.group(1).split(","):
            if ":" in kv:
                k, v = kv.split(":", 1)
                k = k.strip().strip("'\"")
                try:
                    unknown[k] = unknown.get(k, 0) + int(v)
                except ValueError:
                    unknown[k] = unknown.get(k, 0) + 1
    return {"status": "ok", "use_cdl": use_cdl,
            "nonsequential_links": nonseq,
            "targets": ("conformation-dependent library (backbone) + mon_lib/geostd"
                        if use_cdl else "mon_lib/geostd (Engh & Huber) only"),
            "scope": "polymer heavy atoms only (H and ligands excluded, as wwPDB)",
            "bonds": bonds, "angles": angles, "chirality": chir,
            "unrestrained_residue_names": unknown or None}


def main(argv):
    opts = _parse_args(argv)
    t0 = time.time()
    import iotbx.pdb
    from libtbx.utils import Sorry
    result = {"tool": "cctbx-mmtbx", "schema": "proteincad.molprobity/1",
              "input_path": os.path.abspath(opts["path"]), "warnings": []}
    try:
        import cctbx
        from importlib import metadata
        result["cctbx_version"] = metadata.version("cctbx-base")
    except Exception:
        result["cctbx_version"] = None
    prov = os.path.join(sys.prefix, "PROVENANCE.json")
    if os.path.exists(prov):
        with open(prov) as f:
            result["reference_data"] = json.load(f)
    try:
        pdb_inp = iotbx.pdb.input(file_name=opts["path"])
        hierarchy = pdb_inp.construct_hierarchy()
    except (Sorry, Exception) as e:  # unreadable input
        result["error"] = "could not read model: %s: %s" % (type(e).__name__, e)
        print(json.dumps(result))
        return 2
    if hierarchy.atoms().size() == 0:
        result["error"] = "no atoms in model"
        print(json.dumps(result))
        return 2
    hierarchy.atoms().reset_i_seq()
    result["input"] = describe_input(hierarchy)
    inp = result["input"]
    if inp["n_protein_residues"] == 0:
        result["warnings"].append("no protein residues recognised")
    if inp["protein_backbone_only"]:
        result["warnings"].append(
            "backbone-only model: rotamer and bond/angle numbers cover the "
            "backbone only; no side-chain validation is possible")
    elif inp["residues_missing_sidechain_atoms"]:
        result["warnings"].append(
            "%d non-Gly/Ala residue(s) have no side-chain atoms beyond CB"
            % inp["residues_missing_sidechain_atoms"])

    for key, fn in (("ramachandran", run_rama), ("rotamer", run_rota),
                    ("cbeta", run_cbeta), ("omega", run_omega)):
        try:
            result[key] = fn(hierarchy, opts["all"])
        except (Sorry, Exception) as e:
            result[key] = {"status": "error", "reason": "%s: %s" % (type(e).__name__, e)}

    if opts["geometry"]:
        try:
            result["geometry"] = run_geometry(pdb_inp, opts["cdl"], opts["all"])
        except (Sorry, Exception) as e:
            result["geometry"] = {"status": "error",
                                  "reason": "%s: %s" % (type(e).__name__, str(e).strip()[:2000])}
    else:
        result["geometry"] = {"status": "skipped", "reason": "--no-geometry"}

    # Poly-Gly backbones (what diffusion engines emit) are scored against the
    # permissive Gly table. Also score them as if every residue were non-Gly.
    if inp.get("all_glycine"):
        try:
            h2 = hierarchy.deep_copy()
            for ag in h2.atom_groups():
                if ag.resname.strip() == "GLY":
                    ag.resname = "ALA"
            result["ramachandran_as_general"] = run_rama(h2, opts["all"])
            result["ramachandran_as_general"]["note"] = (
                "every GLY renamed ALA so the general-case contours apply; "
                "the plain 'ramachandran' section uses the Gly table")
        except (Sorry, Exception) as e:
            result["ramachandran_as_general"] = {"status": "error", "reason": str(e)}
        result["warnings"].append(
            "all residues are GLY: the 'ramachandran' section uses the permissive "
            "glycine contours; see 'ramachandran_as_general' for the backbone judged "
            "as a non-Gly sequence")
    if inp["broken_peptides"]:
        result["warnings"].append(
            "%d peptide bond(s) longer than 2.0 A between consecutively numbered "
            "residues: those residues have no phi/psi and drop out of the "
            "Ramachandran and omega denominators" % len(inp["broken_peptides"]))
    g = result["geometry"]
    if g.get("status") == "ok":
        if g.get("nonsequential_links"):
            close = [x for x in g["nonsequential_links"] if x["distance_A"] < 1.2]
            result["warnings"].append(
                "%d bond(s) inferred between residues that are not sequence neighbours "
                "(%d under 1.2 A): atoms overlap; excluded from bond statistics, "
                "listed in geometry.nonsequential_links" % (len(g["nonsequential_links"]), len(close)))
        if g.get("unrestrained_residue_names"):
            result["warnings"].append(
                "no monomer-library entry for %s: those residues have no bond/angle check"
                % ", ".join(sorted(g["unrestrained_residue_names"])))
    if inp["hetero_resnames"]:
        result["warnings"].append(
            "ligands/ions present (%s): not validated here (wwPDB uses Mogul for ligands)"
            % ", ".join(sorted(inp["hetero_resnames"])))

    # Overall MolProbity score (Chen et al. 2010) needs clashscore from probe.
    rama = result.get("ramachandran", {})
    rota = result.get("rotamer", {})
    mp = {"formula": "0.426*ln(1+clashscore) + 0.33*ln(1+max(0,rota_out%-1)) "
                     "+ 0.25*ln(1+max(0,(100-rama_fav%)-2)) + 0.5",
          "rota_out_pct": rota.get("percent_outliers"),
          "rama_fav_pct": rama.get("percent_favored"),
          "clashscore": opts["clashscore"]}
    if mp["rota_out_pct"] is None or mp["rama_fav_pct"] is None:
        mp["value"] = None
        mp["reason"] = "needs both rotamer and Ramachandran percentages"
    elif opts["clashscore"] is None:
        mp["value"] = None
        mp["reason"] = "needs clashscore (reduce + probe); pass --clashscore"
        mp["without_clash_term"] = round(
            0.33 * math.log(1 + max(0, mp["rota_out_pct"] - 1)) +
            0.25 * math.log(1 + max(0, (100 - mp["rama_fav_pct"]) - 2)) + 0.5, 3)
    else:
        from mmtbx.validation.utils import molprobity_score
        mp["value"] = round(molprobity_score(opts["clashscore"], mp["rota_out_pct"],
                                             mp["rama_fav_pct"]), 3)
    result["molprobity_score"] = mp
    result["not_covered"] = ["clashscore (needs reduce+probe)", "Asn/Gln/His flips (reduce)",
                             "ligand geometry (wwPDB uses Mogul)", "density fit",
                             "CaBLAM (data installed, not run here)"]
    result["elapsed_s"] = round(time.time() - t0, 2)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    real_stdout = sys.stdout
    # mmtbx prints progress to stdout in places; keep the JSON channel clean.
    buf = io.StringIO()
    sys.stdout = buf
    try:
        code = main(sys.argv[1:])
    finally:
        sys.stdout = real_stdout
    text = buf.getvalue()
    # The JSON object is the last line we printed; everything else was chatter.
    lines = [l for l in text.splitlines() if l.strip()]
    js = lines[-1] if lines else "{}"
    if len(lines) > 1:
        _err("[mp_core] suppressed %d line(s) of mmtbx output" % (len(lines) - 1))
    sys.stdout.write(js + "\n")
    sys.exit(code)
