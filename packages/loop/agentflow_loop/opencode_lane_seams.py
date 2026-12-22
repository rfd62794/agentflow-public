"""OpenCode lane live seams: the real git, gh, pytest, CPU, mail and row-gathering
callables the step uses by default. Tests never reach these; they inject fakes.
Every function here is a thin wrapper and never reads or prints a secret.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_LIVE: set = set()               # Popen objects of run_cmd calls in flight (for kill_children)
_LIVE_LOCK = threading.Lock()


def kill_tree(pid: int) -> None:
    """Kill `pid` and its descendants (psutil when present, taskkill /T on Windows)."""
    try:
        import psutil
        try:
            parent = psutil.Process(pid)
            for child in parent.children(recursive=True):
                try:
                    child.kill()
                except psutil.Error:
                    pass
            parent.kill()
        except psutil.Error:
            pass
        return
    except ImportError:
        pass
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                       creationflags=_NO_WINDOW, check=False)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def kill_children() -> None:
    """The wall-clock guard's kill: every command run_cmd has in flight, then (psutil)
    every other descendant of this process, which includes the launcher's process tree.
    Without psutil only the run_cmd commands can be found; the launcher's own deadline
    still bounds the model run."""
    with _LIVE_LOCK:
        procs = list(_LIVE)
    for proc in procs:
        kill_tree(proc.pid)
    try:
        import psutil
        for child in psutil.Process().children(recursive=True):
            try:
                child.kill()
            except psutil.Error:
                pass
    except Exception:                                                    # noqa: BLE001
        pass


def run_cmd(argv, cwd=None, env=None, timeout=120) -> tuple[int, str]:
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd) if cwd else None, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace",
                                stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except OSError as exc:
        return -1, str(exc)
    with _LIVE_LOCK:
        _LIVE.add(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        kill_tree(proc.pid)
        try:
            proc.communicate(timeout=10)
        except Exception:                                                # noqa: BLE001
            pass
        return -1, str(exc)
    except OSError as exc:
        return -1, str(exc)
    finally:
        with _LIVE_LOCK:
            _LIVE.discard(proc)
    return proc.returncode, (out or "") + (err or "")


def git(cwd, *args) -> tuple[int, str]:
    return run_cmd(["git", "-C", str(cwd), *args], timeout=120)


def gh(cwd, *args) -> tuple[int, str]:
    return run_cmd(["gh", *args], cwd=cwd, timeout=60)


def worktree_pythonpath(worktree) -> str:
    dirs = sorted(str(p) for p in Path(worktree, "packages").glob("*") if p.is_dir())
    return os.pathsep.join(dirs)


# Best-effort containment for the model-written test, NOT a sandbox: only these names
# survive from the owner's environment, anything that looks like a credential is dropped
# even if allow-listed, HOME/USERPROFILE/TEMP point at a throwaway dir and every proxy
# points at an unroutable address so an accidental network call fails fast. A determined
# test can still reach the owner's disk; the static scan in opencode_lane_gate and the
# human review are the real barriers.
ENV_ALLOW = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "LANG",
             "LC_ALL", "LC_CTYPE", "TZ", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
             "PYTHONUTF8", "PYTHONIOENCODING")
ENV_DENY = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|GITHUB_|(^|_)GH_|OPENCODE"
                      r"|ANTHROPIC|AWS|GOOGLE|AZURE|CLOUDSDK|AGENTFLOW", re.I)
DEAD_PROXY = "http://127.0.0.1:9"


def scrubbed_env(worktree, home) -> dict:
    """The environment for running generated code: allow-list only, secrets dropped,
    throwaway home, dead proxies, no pytest cache (see the note above)."""
    env = {k: v for k, v in os.environ.items()
           if k.upper() in ENV_ALLOW and not ENV_DENY.search(k)}
    tmp = str(Path(home) / "tmp")
    Path(tmp).mkdir(parents=True, exist_ok=True)
    env.update({"HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home),
                "LOCALAPPDATA": str(home), "TEMP": tmp, "TMP": tmp, "TMPDIR": tmp,
                "PYTHONPATH": worktree_pythonpath(worktree), "PYTHONNOUSERSITE": "1",
                "PYTEST_ADDOPTS": "-p no:cacheprovider",
                "HTTP_PROXY": DEAD_PROXY, "HTTPS_PROXY": DEAD_PROXY, "ALL_PROXY": DEAD_PROXY,
                "http_proxy": DEAD_PROXY, "https_proxy": DEAD_PROXY, "all_proxy": DEAD_PROXY,
                "NO_PROXY": "", "no_proxy": ""})
    return env


def pytest(worktree, args) -> tuple[int, str]:
    """pytest against the WORKTREE code in a scrubbed environment (`scrubbed_env`)."""
    home = tempfile.mkdtemp(prefix="lane-home-")
    try:
        return run_cmd([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
                       cwd=worktree, env=scrubbed_env(worktree, home), timeout=300)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def make_timer(seconds: float, fn):
    """A daemon threading.Timer (start()/cancel()) for the wall-clock guard."""
    timer = threading.Timer(seconds, fn)
    timer.daemon = True
    return timer


def cpu_percent() -> float | None:
    try:
        import psutil
        return float(psutil.cpu_percent(interval=1.0))
    except Exception:                                                    # noqa: BLE001
        return None


def verify_request(repo_root, repo: str, ref: str, pr: int) -> tuple[int, str]:
    return run_cmd([sys.executable, "-m", "agentflow_loop.cli", "verify", "request", repo, ref,
                    "--tier", "targeted", "--pr", str(pr)], cwd=repo_root, timeout=120)


def spawn_run_once() -> None:
    """Detach `lane run-once --unattended` so a long run never blocks the pulse."""
    subprocess.Popen([sys.executable, "-m", "agentflow_loop.cli", "opencode", "lane",
                      "run-once", "--unattended"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=_NO_WINDOW)


def mail(text: str) -> None:
    """Best-effort mail to the overseers (never raises)."""
    try:
        from agentflow_loop import mailbox_relay
        from directive_queue_mcp import config as dq_config
        from directive_queue_mcp import mailbox_client
        block = mailbox_client.config_block(os.environ)
        sender = mailbox_client.run_name("opencode-lane", dq_config.install_name(os.environ))
        s = mailbox_client.settings(os.environ, block=block, actor=sender or "opencode-lane")
        mailbox_relay.send_any(s, block, "all", text, kind="info")
    except Exception:                                                    # noqa: BLE001
        pass


def gather_rows(repo_root, allowed_repos, max_bytes: int = 40000) -> list[dict]:
    """Rows for the planner from the live checkout (read only): every non-test module
    under packages/*/<pkg>/ and the test files that mention its stem or dotted name."""
    root = Path(repo_root)
    if root.name not in allowed_repos:
        return []
    tests = []
    for t in root.glob("packages/*/tests_*/test_*.py"):
        try:
            tests.append((t.relative_to(root).as_posix(), t.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    rows = []
    for p in sorted(root.glob("packages/*/*/*.py")):
        if p.parent.name.startswith("tests") or p.stat().st_size > max_bytes:
            continue
        try:
            source = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        stem = p.stem
        pat = re.compile(rf"\b{re.escape(stem)}\b")
        refs = [name for name, text in tests if pat.search(text)]
        rows.append({"repo": root.name, "path": p.relative_to(root).as_posix(),
                     "source": source, "tests": refs})
    return rows
