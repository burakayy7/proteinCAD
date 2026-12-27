#!/usr/bin/env python3
"""MolProbity-style validation (no clashscore) by shelling out to a cctbx venv.

Standard library only. Driven by proteincad/geometry.py, which is the `cctbx` row of `stereochemistry`'s `backends` (docs/molprobity.md). The heavy lifting is mp_core.py, run by the venv's
Python in isolated mode (-I) with the model path as an argument.

    python3 validate.py model.pdb                # or .cif
    cat model.pdb | python3 validate.py -        # PDB or mmCIF text on stdin
    python3 validate.py model.pdb --clashscore 3.1   # adds the overall MolProbity score

Options passed through to mp_core.py:
    --clashscore X    clashscore from reduce+probe -> molprobity_score.value
    --no-cdl          Engh & Huber targets only (default CDL, matches wwPDB RMSZ)
    --no-geometry     skip bond/angle (Ramachandran/rotamer/C-beta/omega still run)
    --all-residues    list every residue/term, not only outliers
Wrapper options:
    --timeout S       default 300
    --pretty          indent the JSON

Environment:
    PROTEINCAD_CCTBX  venv directory (default ~/.proteincad/cctbx)
    PROTEINCAD_MP_CORE path to mp_core.py (default: next to this file)

Exit codes: 0 analysed, 2 input unreadable, 3 cctbx not installed,
4 validator crashed or timed out. Stdout is always one JSON object.
"""
import json
import os
import subprocess
import sys
import tempfile

INSTALL = [
    "sh tools/cctbx_validate/install.sh   (needs uv, git and python3.11; about 0.8 GB, a minute or two)",
]


def venv_python():
    root = os.environ.get("PROTEINCAD_CCTBX") or os.path.expanduser("~/.proteincad/cctbx")
    py = os.path.join(root, "bin", "python")
    return py if os.path.exists(py) else None


def core_path():
    p = os.environ.get("PROTEINCAD_MP_CORE")
    if p:
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "mp_core.py")


def emit(obj, pretty, code):
    sys.stdout.write(json.dumps(obj, indent=1 if pretty else None) + "\n")
    return code


def sniff_suffix(data):
    head = data[:4096].decode("utf-8", "replace")
    if "_atom_site." in data[:2000000].decode("utf-8", "replace") or head.lstrip().startswith("data_"):
        return ".cif"
    return ".pdb"


def main(argv):
    pretty = False
    timeout = 300.0
    passthrough = []
    src = None
    try:
        i = 0
        while i < len(argv):
            a = argv[i]
            if a == "--pretty":
                pretty = True
            elif a == "--timeout":
                i += 1
                timeout = float(argv[i])
            elif a == "--clashscore":
                i += 1
                float(argv[i])  # validate here: a bad value should not reach the venv
                passthrough += [a, argv[i]]
            elif a in ("--no-cdl", "--cdl", "--no-geometry", "--all-residues"):
                passthrough.append(a)
            elif a in ("-h", "--help"):
                sys.stdout.write(__doc__)
                return 0
            elif src is None:
                src = a
            else:
                return emit({"error": "unexpected argument %r" % a}, pretty, 2)
            i += 1
    except (ValueError, IndexError) as error:
        # The contract is one JSON object on stdout, always: a bad or missing option value
        # is an input error (exit 2), not a traceback.
        return emit({"error": "bad option value: %s" % error}, pretty, 2)
    if src is None:
        return emit({"error": "give a path or - for stdin"}, pretty, 2)

    py = venv_python()
    if py is None:
        return emit({"error": "cctbx venv not found", "install": INSTALL}, pretty, 3)
    core = core_path()
    if not os.path.exists(core):
        return emit({"error": "mp_core.py not found at %s" % core}, pretty, 3)

    with tempfile.TemporaryDirectory(prefix="proteincad-mp-") as tmp:
        if src == "-":
            data = sys.stdin.buffer.read()
            if not data.strip():
                return emit({"error": "empty stdin"}, pretty, 2)
            path = os.path.join(tmp, "model" + sniff_suffix(data))
            with open(path, "wb") as f:
                f.write(data)
        else:
            path = os.path.abspath(src)
            if not os.path.isfile(path):
                return emit({"error": "no such file: %s" % src}, pretty, 2)
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")}
        env["LC_NUMERIC"] = "C"
        try:
            proc = subprocess.run([py, "-I", core, path] + passthrough, cwd=tmp, env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            return emit({"error": "validator timed out after %gs" % timeout}, pretty, 4)
        out = proc.stdout.decode("utf-8", "replace").strip()
        err = proc.stderr.decode("utf-8", "replace")
        try:
            result = json.loads(out.splitlines()[-1]) if out else None
        except ValueError:
            result = None
        if not isinstance(result, dict):
            return emit({"error": "validator produced no JSON (exit %d)" % proc.returncode,
                         "stderr_tail": err[-2000:]}, pretty, 4)
        if src == "-":
            result["input_path"] = "<stdin>"
        return emit(result, pretty, proc.returncode if proc.returncode in (0, 2) else 4)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
