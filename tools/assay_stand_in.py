"""A stand-in for the sibling `simulations` repository, for the suites that test the bridge.

`make_repo(folder)` writes an `assay` package that answers `python3 -m assay run ... --json -`
in the shape simulations/assay/contract.py documents (FORMAT 1), and fails in each way that
contract allows, chosen by the STANDIN_MODE environment variable:

    ok            a relaxed or scored structure and the full document (the default)
    dirty         the same, with a code revision that says "+dirty"
    exit1         the run could not run: ran false, an error sentence, exit 1
    exit1_silent  exit 1 with nothing on stdout and a stderr that names folders
    exit2         refused before starting: nothing on stdout, exit 2
    exit2doc      exit 2 although a full document was printed: refusal wins, nothing is read
    garbage       exit 0 and not JSON
    empty_exit0   exit 0 and nothing at all
    format2       a contract number this code does not read
    tworuns       two runs where one was asked for
    outside       a structure path outside the run's own folder
    nostructure   a finished run that names no structure
    slow          starts a grandchild, then sleeps a minute (STANDIN_PIDFILE gets its pid)
    overlap       sleeps 0.6 s before answering, for the one-at-a-time check

STANDIN_LOG, when set, is a file each call appends one JSON line to: its argv, its working
folder, which PYTHON* variables it saw, and when it began. No OpenMM, no network.
"""

from __future__ import annotations

import textwrap
from pathlib import Path


STAND_IN = textwrap.dedent('''
    import json, os, subprocess, sys, time
    from pathlib import Path

    mode = os.environ.get("STANDIN_MODE", "ok")
    args = sys.argv[1:]
    here = Path(__file__).resolve().parent.parent
    began = time.time()


    def value(flag):
        return args[args.index(flag) + 1]


    settings = {}
    for i, item in enumerate(args):
        if item == "--set":
            key, _, val = args[i + 1].partition("=")
            settings[key] = val
    protocol, source = value("-p"), Path(value("-s"))
    log = os.environ.get("STANDIN_LOG")
    if log:
        with open(log, "a") as handle:
            handle.write(json.dumps({
                "argv": args, "cwd": os.getcwd(), "began": began,
                "python_env": sorted(k for k in os.environ if k.startswith("PYTHON")),
                "scratch": str(source.parent)}) + "\\n")

    if mode == "exit2":
        print("refused: unknown setting 'x' in " + str(source), file=sys.stderr)
        sys.exit(2)
    if mode == "empty_exit0":
        sys.exit(0)
    if mode == "garbage":
        print("this is not json")
        sys.exit(0)
    if mode == "exit1_silent":
        print("engine died in " + str(here) + " for /Users/someone/secret", file=sys.stderr)
        sys.exit(1)
    if mode == "slow":
        child = subprocess.Popen(["sleep", "60"])
        Path(os.environ["STANDIN_PIDFILE"]).write_text(str(child.pid))
        time.sleep(60)
    if mode == "overlap":
        time.sleep(0.6)

    run_id = "run_0001"
    folder = here / "data" / "runs" / run_id
    out = folder / "out"
    out.mkdir(parents=True, exist_ok=True)
    kind = "minimised.pdb" if protocol == "openmm.minimize" else "prepared.pdb"
    structure = out / kind
    # A fresh file, as the real engine writes one: atoms only, so whatever header the input
    # had (a placeholder mark, say) is NOT carried over by the engine.
    atoms = "".join(line for line in source.read_text().splitlines(True)
                    if line.startswith(("ATOM", "HETATM", "TER")))
    structure.write_text(atoms + "REMARK made by the stand-in\\nEND\\n")
    outside = mode == "outside"
    # The real documents, from simulations' own `show --contract` (tools/fixtures/assay/), with
    # only what belongs to THIS call replaced: where the files are, which run it was, what was
    # asked, and the code revision. Everything else -- findings as {level, text}, the verdict,
    # the energy terms -- is the shape the real engine answers in.
    real = json.loads((Path("__FIXTURES__") / ("relax_1cll.json" if protocol == "openmm.minimize"
                                               else "energy_1cll.json")).read_text())
    run = dict(real)
    run.update({
        "run": run_id, "directory": str(folder), "input": str(source),
        "outputs": [{"file": str(structure), "note": "", "bytes": structure.stat().st_size}],
        "structure": "/etc/hosts" if outside else (None if mode == "nostructure" else str(structure)),
        "settings": {**real["settings"], **settings}, "seed": int(settings.get("seed", 1)),
        "code_rev": "abc1234+dirty" if mode == "dirty" else "abc1234",
        "engine_version": "OpenMM stand-in"})
    run["verdict"] = dict(real["verdict"])
    run["verdict"]["checks"] = [dict(row) for row in real["verdict"]["checks"]]
    # Free text and a path the bridge must not pass on.
    run["verdict"]["checks"][0].update({"path": "/Users/someone/leak", "why": "see /Users/someone/x"})
    if mode == "exit1":
        run.update({"ran": False, "status": "failed", "state": "incomplete", "structure": None,
                    "error": "OpenMM found no usable platform", "verdict": None, "energy": None,
                    "metrics": {}})
    document = {"format": 2 if mode == "format2" else 1, "ran": mode != "exit1",
                "runs": [run, run] if mode == "tworuns" else [run]}
    print(json.dumps(document))
    sys.exit({"exit1": 1, "exit2doc": 2}.get(mode, 0))
''')


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "assay"


def make_repo(root: Path) -> Path:
    (root / "assay").mkdir(parents=True)
    (root / "assay" / "__init__.py").write_text("")
    (root / "assay" / "__main__.py").write_text(STAND_IN.replace("__FIXTURES__", str(FIXTURES)))
    return root


def pdb_with(heavy: int, *, hydrogens: int = 0, extra: str = "") -> str:
    """A polymer of `heavy` backbone-sized atoms, one residue per four."""
    lines = []
    for i in range(heavy):
        name = ("N", "CA", "C", "O")[i % 4]
        residue = i // 4 + 1
        lines.append("ATOM  %5d  %-3s ALA A%4d    %8.3f%8.3f%8.3f  1.00 10.00           %s" % (
            i + 1, name, residue, i * 0.1, 0.0, 0.0, name[0]))
    for j in range(hydrogens):
        lines.append("ATOM  %5d  H   ALA A%4d    %8.3f%8.3f%8.3f  1.00 10.00           H" % (
            heavy + j + 1, 1, 0.0, 1.0, j * 0.1))
    return "\n".join(lines) + "\n" + extra + "END\n"
