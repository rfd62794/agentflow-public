"""The free code lane: run one directive through Aider on the install's free models.

A Devin run does its own lifecycle - edit, test, push, report through the queue's
MCP tools. Aider cannot call those tools, so an `aider`-assigned dispatch instead
launches this wrapper (`agentflow free-run <repo> <directive-file>`, cwd = the
directive's worktree) and the wrapper performs that lifecycle for it:

  1. writes the message file (.devin-scratch/free-run-message.md) - the directive
     text plus the fixed preamble below;
  2. runs `aider` once per [free] code_models entry, in order, stopping at the
     first exit 0 that produced a commit;
  3. runs the directive's check (`<!-- check: ... -->`, else `uv run pytest -q`
     on the scope's test files when it names any, else skipped with a note);
  4. pushes the directive branch and writes Review through the queue service
     in-process (actor `aider`), or Blocked with the reason - "no edit",
     "check failed <tail>", "all models failed <classified errors>";
  5. appends one line per attempt to <state_dir>/free/runs.jsonl.

Guard rails: a protected repo is refused outright (the dispatch refuses it too;
this is the second net). Aider always gets --no-suggest-shell-commands: with
--yes-always it would otherwise execute the shell commands it proposes. The
free-tier keys (doctor.KEY_VARS) reach only the child environment - they are
never logged, printed or written, and every captured output that touches a
log, the ledger or a queue note is redacted against them first.

All subprocess calls go through `seams` (hidden-window flags per
test_no_popups.py), so tests never run Aider, git or the network.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import doctor, precheck, procs, repo_env

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: Per-model aider budget, and the post-run check's ceiling.
MODEL_TIMEOUT_S = 20 * 60
CHECK_TIMEOUT_S = 15 * 60

#: --yes-always is only ever safe paired with --no-suggest-shell-commands (the
#: pair is mandatory); --auto-commits makes the edits measurable as commits.
#: --no-detect-urls is defence in depth ONLY: it suppresses URL detection in
#: pasted input (check_for_urls) but does NOT stop the API-error offer path
#: (check_and_open_urls -> io.offer_url -> webbrowser.open). The BROWSER no-op
#: (directive_queue_mcp.runner.NO_BROWSER_ENV, exported by clean_env() and
#: merged into the child env below as well) is the real guard against that
#: path; this flag just narrows the surface.
AIDER_FLAGS = ("--yes-always", "--no-suggest-shell-commands", "--auto-commits",
               "--no-show-model-warnings", "--no-check-update", "--analytics-disable",
               "--no-pretty", "--no-stream", "--no-auto-lint", "--no-detect-urls")

PREAMBLE = ("You are working in a git worktree on this directive's branch. "
            "Edit only the files the directive's Scope names. Do not run shell "
            "commands. Stop when the directive's tests pass.")


# ---- the shared aider invocation ------------------------------------------------------
# The eval harness's aider:<model> launch (eval_run._aider_launch) calls the same two
# functions - the flag list and the message-file write live only here.

def write_message(path: Path, text: str) -> Path:
    """The --message-file aider reads. `text` is the complete prompt - the caller
    composes its own preamble (free_run's PREAMBLE, or the eval harness's)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def aider_argv(aider, model: str, message: Path, *, files=(), test_cmd=None) -> list[str]:
    """One model's aider command line: the safety flags (AIDER_FLAGS is the whole
    point - --yes-always is only ever safe with --no-suggest-shell-commands) and
    --test-cmd/--auto-test only when a check marker exists. Callers bound the run
    themselves: free_run passes MODEL_TIMEOUT_S to its blocking seams.run, the
    eval harness kills the process at its own trial deadline."""
    argv = [str(aider), "--model", model, "--message-file", str(message), *AIDER_FLAGS]
    if test_cmd:
        argv += ["--test-cmd", test_cmd, "--auto-test"]
    return argv + [str(f) for f in files]


# ---- directive text -----------------------------------------------------------------

_HEADING = re.compile(r"^#{1,6}\s")
_SCOPE_HEAD = re.compile(r"^#{1,6}\s+.*\bscope\b", re.IGNORECASE)
_FENCE = re.compile(r"^\s*```")
_TICKED = re.compile(r"`([^`\n]+)`")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
#: A token that looks like a repo-relative path: segments with a separator, or a
#: bare name carrying an extension.
_PATHY = re.compile(r"^(?:[\w@.+-]+[/\\])+[\w@.+-]+$|^\w[\w@.+-]*\.[A-Za-z0-9]{1,8}$")


def _add_path(token: str, out: list[str]) -> None:
    token = _BULLET.sub("", token.strip()).strip("`'\".,;:()")
    if _PATHY.match(token):
        out.append(token.replace("\\", "/"))


def scope_files(text: str, worktree: Path) -> list[str]:
    """The repo-relative paths the directive's Scope section names - bare lines in a
    fenced block or backticked spans - filtered to the ones that exist."""
    found: list[str] = []
    in_scope = in_fence = False
    for line in (text or "").splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            if in_scope:
                _add_path(line, found)
            continue
        if _HEADING.match(line):
            if in_scope:
                break
            in_scope = bool(_SCOPE_HEAD.match(line))
            continue
        if not in_scope:
            continue
        for span in _TICKED.findall(line):
            _add_path(span, found)
    return [f for f in dict.fromkeys(found) if (worktree / f).exists()]


def _is_test_file(path: str) -> bool:
    parts = Path(path).parts
    return "test" in Path(path).stem.lower() or any(
        part.lower().startswith("test") for part in parts[:-1])


def _check_for(text: str, files: list[str]) -> str | None:
    """The check the wrapper re-runs after Aider: the directive's own
    <!-- check: ... --> marker, else the repo's own runner scoped to the test
    files the scope named, else None (skipped with a note)."""
    check = precheck.check_command(text)
    if check:
        return check
    tests = [f for f in files if _is_test_file(f)]
    if tests:
        quoted = " ".join(f'"{f}"' if " " in f else f for f in tests)
        return f"uv run pytest -q {quoted}"
    return None


# ---- output hygiene -----------------------------------------------------------------

def _tail(text: str, lines: int = 5) -> str:
    non_empty = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return " | ".join(non_empty[-lines:])


def _redact(text: str, secrets: dict[str, str]) -> str:
    """Nothing a secret value occurs in may reach a log, the ledger or a queue
    note - Aider echoes provider errors verbatim, and some of those carry the
    key. Every non-empty value is rewritten before the text leaves."""
    for value in secrets.values():
        if value:
            text = text.replace(value, "<redacted>")
    return text


def _error_class(rc, out: str) -> str:
    """The failure class a run reports per model - NotFound, RateLimit, auth,
    timeout - so a config fix or a retry decision needs no log archaeology."""
    if rc == "timeout":
        return "timeout"
    low = (out or "").lower()
    if "ratelimit" in low or "rate limit" in low or "429" in low:
        return "RateLimit"
    if "notfound" in low or "not found" in low or "404" in low:
        return "NotFound"
    if "auth" in low or "401" in low or "403" in low or "api key" in low:
        return "auth"
    return f"exit {rc}"


def _key_values(settings, env=None) -> dict[str, str]:
    """The free-tier keys for the child env only: the process environment first,
    the install's secrets_file filling the rest. Never logged or returned
    anywhere else."""
    env = os.environ if env is None else env
    keys = {name: env[name] for name in doctor.KEY_VARS if env.get(name)}
    path = getattr(settings, "secrets_file", None)
    if path:
        for name, value in doctor.secret_values(Path(path), doctor.KEY_VARS).items():
            keys.setdefault(name, value)
    return keys


def _commits_since(seams, worktree: Path, head_before: str) -> int:
    if not head_before:
        return 0
    rc, out = seams.git(worktree, "rev-list", "--count", f"{head_before}..HEAD")
    text = (out or "").strip()
    return int(text) if rc == 0 and text.isdigit() else 0


def _record(settings, repo: str, filename: str, attempts: list[dict], check: str) -> None:
    """One line per attempt in <state_dir>/free/runs.jsonl - the free lane's own
    ledger (provider cost accounting is Free_Lane_Client's, not this file's)."""
    try:
        out_dir = Path(settings.state_dir) / "free"
        out_dir.mkdir(parents=True, exist_ok=True)
        with open(out_dir / "runs.jsonl", "a", encoding="utf-8") as fh:
            for attempt in attempts:
                fh.write(json.dumps({**attempt, "check": check}) + "\n")
    except OSError:
        pass      # the ledger is best-effort; a write failure never fails the run


def _report(seams, repo: str, filename: str, status: str, *, branch=None, note=None) -> dict:
    out = seams.set_status(repo, filename, status, "In progress", branch=branch, note=note) or {}
    if isinstance(out, dict) and out.get("error"):
        print(f"free-run: queue write {status} failed: {out['error']}")
    return out


# ---- the run -------------------------------------------------------------------------

def run(repo_root, worktree, directive_path, settings, seams) -> int:
    """Drive one free-model run to Review or Blocked. 0 = Review was written,
    1 = Blocked, 2 = the run could not start (protected repo, unreadable
    directive, no branch)."""
    repo_root, worktree, directive_path = Path(repo_root), Path(worktree), Path(directive_path)
    repo = repo_root.name
    # The queue names a subdirectory row by its path under docs/directives/
    # ('rebuild/Foo.md'); a bare basename would be refused as ambiguous when
    # the repo holds a same-named twin. Top-level files map to path.name as
    # before.
    try:
        from directive_queue_mcp import scanner as _scanner
        filename = _scanner.queue_name(directive_path)
    except Exception:                                            # noqa: BLE001
        filename = directive_path.name
    if repo in (getattr(settings, "protected", None) or frozenset()):
        print(f"free-run: {repo} is a protected repo - refusing")
        return 2
    try:
        text = directive_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"free-run: cannot read {directive_path}: {exc}")
        return 2
    rc, out = seams.git(worktree, "branch", "--show-current")
    branch = (out or "").strip() if rc == 0 else ""
    if not branch:
        print("free-run: the worktree is not on a branch")
        _report(seams, repo, filename, "Blocked", note="free-run: worktree has no branch")
        return 2

    keys = _key_values(settings)
    free = getattr(settings, "free", None) or {}
    models = [str(m).strip() for m in (free.get("code_models") or []) if str(m).strip()]
    if not models:
        print("free-run: no [free] code_models configured")
        _report(seams, repo, filename, "Blocked", branch=branch,
                note="free-run: no [free] code_models in agentflow.toml")
        return 1
    aider_bin = str(free.get("aider_bin") or "aider")
    aider = seams.which(aider_bin)
    if not aider:
        print(f"free-run: aider binary not found: {aider_bin!r}")
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"free-run: aider_bin {aider_bin!r} not found on PATH "
                     "([free] aider_bin in agentflow.toml)")
        return 1

    try:
        from agentflow_free import budget as free_budget
        credit = free_budget.status_line(settings)
    except Exception:                                        # noqa: BLE001
        credit = None
    if credit:
        print(f"free-run: {credit}")

    scratch = worktree / ".devin-scratch"
    # Aider reads the message file and sends it to free models itself - this
    # path never crosses client.ask, so the egress secrets scrub runs here.
    # scope_files/check still read the raw directive text: a masked path or
    # marker would break parsing, and they are what the file names.
    from agentflow_loop import free_egress
    from directive_queue_mcp import agent_types
    composed = os.environ.get(agent_types.COMPOSED_PREAMBLE_ENV, "")
    message = write_message(
        scratch / "free-run-message.md",
        free_egress.egress_text(composed + PREAMBLE + "\n\n" + text, settings))

    files = scope_files(text, worktree)
    marker = precheck.check_command(text)
    check = _check_for(text, files)

    # The child environment: the same clean env every dispatch gets, plus the
    # three provider keys and UTF-8 (a cp1252 console made groq's
    # gpt-oss-120b crash on its own output, 2026-09-25). NO_BROWSER_ENV is named
    # on top of clean_env even though clean_env already exports it: aider is the
    # process this guard exists for, so the protection is pinned at its own
    # spawn site rather than inherited by accident (Chrome_Watchdog 2026-10-11).
    from directive_queue_mcp import runner as _runner
    child_env = {**_runner.clean_env(), **_runner.NO_BROWSER_ENV,
                 **keys, "PYTHONIOENCODING": "utf-8"}

    attempts: list[dict] = []
    errors: list[str] = []
    winner = None
    for model in models:
        argv = aider_argv(aider, model, message, files=files, test_cmd=marker)
        head_before = ""
        code, out = seams.git(worktree, "rev-parse", "HEAD")
        if code == 0:
            head_before = (out or "").strip()
        started = time.monotonic()
        rc, out = seams.run(argv, worktree, env=child_env, timeout=MODEL_TIMEOUT_S)
        seconds = round(time.monotonic() - started, 1)
        commits = _commits_since(seams, worktree, head_before)
        attempts.append({"ts": datetime.now().isoformat(timespec="seconds"), "repo": repo,
                         "file": filename, "model": model, "rc": rc, "seconds": seconds,
                         "commits": commits})
        tail = _redact(_tail(out), keys)
        print(f"free-run: {model} rc={rc} in {seconds}s, {commits} commit(s)"
              + (f"\n{tail}" if tail else ""))
        if rc == 0 and commits > 0:
            winner = model
            break
        errors.append(f"{model} ({_error_class(rc, out)})")

    check_result = "skipped"
    check_tail = ""
    if winner is not None and check:
        crc, cout = seams.shell(check, worktree, CHECK_TIMEOUT_S)
        check_tail = _redact(_tail(cout), keys)
        check_result = "pass" if crc == 0 else "fail"
        print(f"free-run: check {check_result} ({check})" +
              (f"\n{check_tail}" if check_tail else ""))
    _record(settings, repo, filename, attempts, check_result)

    if winner is None:
        reason = ("no edit" if any(a["rc"] == 0 for a in attempts)
                  else "all models failed: " + "; ".join(errors))
        _report(seams, repo, filename, "Blocked", branch=branch, note=f"free-run: {reason}")
        return 1
    if check_result == "fail":
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"free-run: model {winner}; check failed: {check_tail}")
        return 1
    rc, out = seams.git(worktree, "push", "-u", "origin", branch)
    if rc != 0:
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"free-run: push failed: {_redact(_tail(out), keys)}")
        return 1
    total = sum(a["commits"] for a in attempts)
    _report(seams, repo, filename, "Review", branch=branch,
            note=f"free-run: model {winner}; {total} commits; check: {check_tail or check_result}")
    return 0


def main(settings, args) -> int:
    """`agentflow free-run <repo> <directive-file>`: the dispatch entry point -
    cwd is the directive's worktree, the repo resolves under the install's
    workspace."""
    worktree = Path.cwd()
    repo_root = Path(settings.workspace) / args.repo
    directive = worktree / "docs" / "directives" / args.directive_file
    if not directive.is_file():
        directive = repo_root / "docs" / "directives" / args.directive_file
    return run(repo_root, worktree, directive, settings, default_seams())


def default_seams() -> SimpleNamespace:
    """The real subprocess seams. `run` takes an argv list (Aider - never a shell);
    `shell` is for the check, whose command comes from the directive's own
    <!-- check: --> marker or the repo's test runner - trusted, same contract as
    precheck's seams. Both always start hidden."""

    def run(argv, cwd, env=None, timeout=None):
        try:
            result = subprocess.run(
                list(argv), cwd=str(cwd), env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return "timeout", f"timed out after {timeout}s"
        except OSError as exc:
            return 127, str(exc)
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def shell(command, cwd, timeout):
        # clean_env: the check resolves the repo's tools - the caller's venv
        # (uv run agentflow free-run) must not shadow them (2026-10-12 leak).
        return procs.run_killing_tree(command, cwd=cwd, timeout=timeout,
                                      env=repo_env.clean_env(cwd))

    def git(cwd, *args):
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
            env=repo_env.clean_env(cwd))
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def set_status(repo, filename, status, expected_status, *, branch=None, note=None):
        from directive_queue_mcp import service
        return service.set_status(repo, filename, status, expected_status,
                                  branch=branch, note=note, actor="aider")

    return SimpleNamespace(run=run, shell=shell, git=git, which=shutil.which,
                           set_status=set_status)
