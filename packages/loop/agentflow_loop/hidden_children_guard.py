"""Keep the hidden-children hook loaded in every venv under the workspace.

A Windows process with no console window (a pythonw-image venv, a scheduled
task, a Devin/Claude IDE agent) that starts a console-subsystem child (git, gh,
uv, gcloud, python.exe) without CREATE_NO_WINDOW makes that child pop a visible
console ("git terminal window spam", "deploy terminal windows").
agentflow_core.hidden_children.install() fixes that per process, but only entry
points that call it are covered; pytest and every other interpreter in a venv
are not. This module closes the gap by planting a self-contained hook in each
venv's site-packages:

    ensure(venv)   copies hidden_children.py into the venv as
                   `_agentflow_hidden_children.py` and writes the one-line
                   `_agentflow_hidden_children.pth` that imports it and calls
                   install() at interpreter start. A self-contained copy (no
                   agentflow imports - other repos' venvs do not have
                   agentflow), and not an `import agentflow_core...` line,
                   because `_agentflow_*.pth` sorts before the
                   `_editable_impl_*.pth` files. Idempotent: current files are
                   not rewritten (size stat first); writes are tmp + os.replace
                   so an interpreter starting mid-write never reads half a file.
    status(venv)   "hooked", "unhooked", or "absent" (not a real venv, a
                   symlink/junction venv, or not Windows).
    venvs(...)     every venv the install knows: the checkout's own, each
                   workspace repo's `.venv`, and the `.worktrees/*` and `.wt/*`
                   venvs under the workspace and under each repo.
    ensure_all()   ensure() over venvs(). The tick runs it each pass.

The hook is a no-op in any process that owns a console window, so a console
venv (interactive use) behaves exactly as before. Symlink and junction venvs
are skipped (writing through them would edit another tree). Windows-only; never
raises.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from agentflow_core import hidden_children

log = logging.getLogger(__name__)

PTH_NAME = hidden_children.MODULE_NAME + ".pth"
MODULE_FILE = hidden_children.MODULE_NAME + ".py"
PTH_LINE = f"import {hidden_children.MODULE_NAME}; {hidden_children.MODULE_NAME}.install()\n"
VENV_NAMES = (".venv", "venv")
#: Per-repo directories holding more checkouts, under the workspace root and
#: under each repo in it (`<ws>/.worktrees/*`, `<ws>/<repo>/.wt/*`, ...).
CHECKOUT_PARENTS = (".worktrees", ".wt")
_REPARSE_POINT = 0x400                      # FILE_ATTRIBUTE_REPARSE_POINT: junction / symlink


def _is_link(path: Path) -> bool:
    """True for a symlink or an NTFS junction (any reparse point) - or when the
    path cannot be examined; such a venv is never written through."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return path.is_symlink() or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _is_pythonw_image(venv: Path) -> bool:
    """True when Scripts/python.exe is byte-identical to Scripts/pythonw.exe."""
    py, pyw = venv / "Scripts" / "python.exe", venv / "Scripts" / "pythonw.exe"
    try:
        if py.stat().st_size != pyw.stat().st_size:
            return False
        return py.read_bytes() == pyw.read_bytes()
    except OSError:
        return False


def _is_venv(venv: Path) -> bool:
    """A real, writable-by-us venv: a plain directory (not a link) with
    pyvenv.cfg and Scripts/python.exe, whose Lib/site-packages is not a link."""
    try:
        if _is_link(venv) or not (venv / "pyvenv.cfg").is_file():
            return False
        if not (venv / "Scripts" / "python.exe").is_file():
            return False
        lib, site = venv / "Lib", _site_packages(venv)
        return not ((lib.exists() and _is_link(lib)) or (site.exists() and _is_link(site)))
    except OSError:
        return False


def _source() -> bytes:
    return Path(hidden_children.__file__).read_bytes()


def _site_packages(venv: Path) -> Path:
    return venv / "Lib" / "site-packages"


def _current(path: Path, want: bytes) -> bool:
    """path holds exactly `want`: a size stat first, so the common already-hooked
    case reads nothing for a mismatch and two tiny files for a match."""
    try:
        if path.stat().st_size != len(want):
            return False
        return path.read_bytes() == want
    except OSError:
        return False


def status(venv) -> str:
    """"hooked" (current .pth + module present), "unhooked" (a real venv missing
    or holding an older copy), or "absent" (not a real venv, a link, or not
    Windows)."""
    venv = Path(venv)
    if os.name != "nt" or not _is_venv(venv):
        return "absent"
    site = _site_packages(venv)
    if (_current(site / PTH_NAME, PTH_LINE.encode("ascii"))
            and _current(site / MODULE_FILE, _source())):
        return "hooked"
    return "unhooked"


def _replace(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def ensure(venv) -> bool:
    """Install the hook files into a venv. True only when it wrote something.
    Idempotent; never raises; a non-venv or link is left alone."""
    venv = Path(venv)
    try:
        if status(venv) != "unhooked":
            return False
        site = _site_packages(venv)
        site.mkdir(parents=True, exist_ok=True)
        # Module first: a .pth that lands without its module would print an
        # ImportError at every interpreter start.
        _replace(site / MODULE_FILE, _source())
        _replace(site / PTH_NAME, PTH_LINE.encode("ascii"))
        return True
    except Exception as exc:                                   # noqa: BLE001
        log.warning("hidden-children hook not installed in %s: %s", venv, exc)
        return False


def _subdirs(path: Path) -> list[Path]:
    """Immediate subdirectories (links excluded); [] when unreadable."""
    try:
        with os.scandir(path) as it:
            return sorted((Path(e.path) for e in it
                           if e.is_dir(follow_symlinks=False)), key=str)
    except OSError:
        return []


def venvs(workspace, repo_root=None) -> list[Path]:
    """Every venv candidate the install knows, de-duplicated and in a stable
    order: the checkout's own, then for the workspace root and each repo in it
    (the superset of the config/backlog-policy repo list) the repo's `.venv`
    plus the venvs of `.worktrees/*` and `.wt/*`. Candidates need not exist;
    status()/ensure() filter them."""
    found: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            found.append(path)

    def add_checkout(checkout: Path) -> None:
        for name in VENV_NAMES:
            add(checkout / name)

    def add_children(root: Path) -> None:
        for parent in CHECKOUT_PARENTS:
            for checkout in _subdirs(root / parent):
                add_checkout(checkout)

    if repo_root is not None:
        add_checkout(Path(repo_root))
    ws = Path(workspace)
    add_children(ws)
    for repo in _subdirs(ws):
        if repo.name in CHECKOUT_PARENTS:
            continue
        add_checkout(repo)
        add_children(repo)
    return found


def ensure_all(workspace, repo_root=None) -> list[Path]:
    """ensure() over venvs(); the venvs that changed. Never raises."""
    if os.name != "nt":
        return []
    try:
        return [v for v in venvs(workspace, repo_root) if ensure(v)]
    except Exception as exc:                                   # noqa: BLE001
        log.warning("hidden-children sweep failed: %s", exc)
        return []
