"""Run `agentflow` under the BASE interpreter, no venv launcher shim.

A scheduled task launches `<base python>\pythonw.exe scripts\af_direct.py <verb args>`.
The venv's pythonw.exe is a launcher that spawns the real interpreter, so every service paid
for two processes. Here the real interpreter starts directly; this file puts the venv's
site-packages (with its editable-install .pth entries) on sys.path and on PYTHONPATH, so the
verb and every child it spawns import the same packages the venv would give them."""

import os
import site
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def venv_site_packages(root: Path = ROOT) -> Path | None:
    venv = root / ".venv"
    for cand in [venv / "Lib" / "site-packages", *sorted(venv.glob("lib/python*/site-packages"))]:
        if cand.is_dir():
            return cand
    return None


def prepare(root: Path = ROOT) -> None:
    sp = venv_site_packages(root)
    if sp is None:
        return
    before = set(sys.path)
    site.addsitedir(str(sp))                    # processes .pth: the editable workspace packages
    added = [p for p in sys.path if p not in before]
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    # children (spawned with sys.executable) must find the same packages
    os.environ["PYTHONPATH"] = os.pathsep.join([*added, *(p for p in inherited if p not in added)])


if __name__ == "__main__":
    prepare()
    os.chdir(ROOT)
    from agentflow_loop.cli import main
    raise SystemExit(main(sys.argv[1:]))
