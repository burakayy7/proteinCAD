"""Stand-ins for the point-mutation checks: finished predictions, a queue, a workspace.

No model runs here. A "prediction" is a real structure (a fixture, or the fixture with a
substitution made by `proteincad.mutate`) with coordinate noise added, which is exactly what
`compare_mutant` has to read: samples of a wild type that differ a little from one another, and
samples of a mutant that differ from them by the substitution plus the same noise. The numbers
that come out say what the comparison does with such input. They say nothing about what
Boltz-1 does, because it has never been run on this.

Used by tools/check_agent.py (in process) and tools/check_agent.mjs (the page builds the same
jobs and sends them down a pipe to a Python tool, so that the two agents are asked the same
thing).
"""

from __future__ import annotations

import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def jitter(text: str, seed: int, sigma: float = 0.25) -> str:
    """The same PDB with every atom moved a little, the same way for the same seed."""
    rnd = random.Random(seed)
    out = []
    for line in text.split("\n"):
        if line.startswith(("ATOM  ", "HETATM")):
            dx, dy, dz = (rnd.gauss(0, sigma) for _ in range(3))
            line = (f"{line[:30]}{float(line[30:38]) + dx:8.3f}{float(line[38:46]) + dy:8.3f}"
                    f"{float(line[46:54]) + dz:8.3f}{line[54:]}")
        out.append(line)
    return "\n".join(out)


def command(seed, recycles=3, steps=200, samples=2, potentials=False) -> str:
    """The Boltz command a finished job reports, in the shape the runner writes it."""
    return (f"python -m boltz.main predict /w/inputs --model boltz1 --recycling_steps {recycles} "
            f"--sampling_steps {steps} --diffusion_samples {samples} --step_scale 1.638 "
            f"--seed {seed}{' --use_potentials' if potentials else ''} --num_workers 0")


class Text:
    """What `Job.design_path(i)` returns: only `is_file` and `read_text` are used."""

    def __init__(self, text: str):
        self.text = text

    def is_file(self) -> bool:
        return True

    def read_text(self) -> str:
        return self.text


class Done:
    """A job in the shape of `Job.to_dict()` and `.design_path()`, with the designs given."""

    def __init__(self, state: dict, texts: list):
        self.state, self.texts = state, list(texts)
        self.id = state["id"]
        self.status = state.get("status")

    def to_dict(self) -> dict:
        return self.state

    def design_path(self, index: int):
        return Text(self.texts[index]) if 0 <= index < len(self.texts) else None


def finished(job_id, texts, source, *, seed=11, recycles=3, steps=200, status="done",
             kind="predict", model="ec2", error="", with_command=True, placeholder=False,
             potentials=False) -> Done:
    """A finished prediction: `texts` are its designs, best first."""
    designs = [{"name": f"boltz_{i + 1:02d}", "atoms": 1,
                "metrics": {"seed": seed, "rank": i + 1, **({"placeholder": True} if placeholder else {})}}
               for i in range(len(texts))] if status == "done" else []
    return Done({
        "id": job_id, "status": status, "model": model, "kind": kind, "mode": "structure",
        "source": source, "progress": len(texts), "stage": "", "total": len(texts),
        "command": (command(seed, recycles, steps, len(texts), potentials)
                    if with_command and status == "done" else ""),
        "error": error, "designs": designs,
    }, texts if status == "done" else [])


def provenance(results) -> list:
    """`spec.source.mutations`, as the spec builder writes it, from `mutate_pdb_text` results."""
    return [{"chain": r["chain"], "number": r["number"], "insertion": r["insertion"],
             "id": r["chain"], "index": 0, "from": r["from"], "to": r["to"]} for r in results]


def pair(text: str, spec="A-45-TRP", name="1ubq.pdb", group="g1", seed=11, samples=2,
         sigma=0.25, mutant_sigma=None, **extra):
    """(wild type, mutant): finished jobs 2 and 1, samples of `text` and of `text` mutated."""
    from proteincad import mutate

    mutated, results = mutate.mutate_pdb_text(text, spec)
    wild = [jitter(text, 100 + k, sigma) for k in range(samples)]
    mut = [jitter(mutated, 200 + k, sigma if mutant_sigma is None else mutant_sigma)
           for k in range(samples)]
    return (finished("2", wild, {"file": name, "group": group}, seed=seed, **extra),
            finished("1", mut, {"file": name, "mutations": provenance(results), "group": group},
                     seed=seed, **extra))


class Queue:
    """`context.jobs` for a prediction: remembers what was sent, answers `get` for what it holds."""

    class Runner:
        does_predict = True

    def __init__(self, holding=(), fail_on=None):
        self.sent, self.cancelled = [], []
        self.holding = {str(j.id): j for j in holding}
        self.fail_on = fail_on          # the 1-based submission that raises, or None
        self.count = 0

    def runner(self, name):
        return self.Runner()

    def runner_names(self):
        return ["ec2", "mock"]

    def submit(self, spec):
        self.count += 1
        if self.fail_on == self.count:
            raise RuntimeError("the queue is closed")
        job = Done({"id": str(100 + self.count), "status": "queued", "kind": "predict",
                    "model": spec.get("model"), "source": spec.get("source"), "designs": [],
                    "total": spec["run"]["numDesigns"]}, [])
        job.spec = spec
        self.sent.append(job)
        self.holding[str(job.id)] = job
        return job

    def get(self, job_id):
        return self.holding.get(str(job_id))

    def cancel(self, job_id):
        self.cancelled.append(str(job_id))


class Config:
    runner = "ec2"


class Workspace:
    """The two things a tool asks of a campaign's files, plus its state."""

    class _Named:
        def __init__(self, there):
            self.there = there

        def is_file(self):
            return self.there

    def __init__(self, files=None, state=None):
        self.files = dict(files or {})
        self.state = state if state is not None else {"goal": "x"}

    def file_path(self, name):
        return self._Named(name in self.files)

    def read_file(self, name):
        return self.files[name]

    def write_file(self, name, text):
        self.files[name] = text

        class Written:
            pass
        written = Written()
        written.name = name
        return written

    def list_files(self):
        return [{"name": name} for name in self.files]
