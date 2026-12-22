"""The antigravity lane: run one directive through Google's Antigravity CLI (`agy`).

A Devin run does its own lifecycle - edit, test, push, report through the queue's
MCP tools. `agy -p` cannot: it is a one-shot print-mode process that exits before
anything could call back, and its headless denials are SOFT - confirmed live on
agy 1.2.12 (2026-09-27): a tool call that needs a permission nobody granted is
auto-denied, the process still exits 0, `status` stays `"SUCCESS"`, and the only
signal is the `denied_actions` array in its JSON output. A launcher that checks
only the exit code would report Review for a run that did nothing. So an
`antigravity`-assigned dispatch launches this wrapper
(`agentflow antigravity-run <repo> <directive-file>`, cwd = the directive's
worktree), which performs that lifecycle for it:

  1. writes the message file (.devin-scratch/antigravity-run-message.md) - the
     directive text plus the preamble below;
  2. launches `agy -p` once, in `--mode accept-edits --sandbox` with NO command
     allow-list: file edits are auto-approved by the CLI itself, and every shell
     command agy attempts is auto-denied and lands in `denied_actions`;
  3. enforces the wall-clock timeout itself - `--print-timeout <N>s` is passed to
     agy AND the wrapper kills the process at N + KILL_GRACE_S, because upstream
     issue google-antigravity/antigravity-cli#548 reports `-p` can ignore
     --print-timeout (not reproduced on 1.2.12, but "did not reproduce once" is
     not "fixed");
  4. grades the run's own JSON output: unparseable output, a non-"SUCCESS"
     `status`, or a non-empty `denied_actions` are each a structured Blocked -
     denied actions are never retried automatically;
  5. on a clean success: commits agy's edits itself (agy cannot run git - every
     shell command is denied), Blocks "no edits made" when there is nothing to
     commit, runs the directive's check (`<!-- check: ... -->`, else
     `uv run pytest -q` on the scope's test files, else skipped), pushes the
     directive branch and writes Review through the queue service in-process
     (actor `antigravity`);
  6. appends one line per attempt to <state_dir>/antigravity/runs.jsonl, with the
     `usage` and `denied_actions` objects verbatim - the ledger silver.py reads
     for token metrics and the file doctor's quota check points at.

Guard rails: a protected repo is refused outright (the dispatch refuses it too;
this is the second net). The one auto-approve-everything flag the Antigravity
directive forbids outright is never passed - this file names it nowhere, so a
grep for it over the diff comes back empty. No provider key
is injected: agy authenticates through the OS user's own ~/.gemini OAuth cache
(confirmed 2026-09-27), so there is nothing here to redact.

All child-process output lands in a launch log under .devin-scratch/; the queue
side (push, status) goes through `seams`, so tests never run agy, git or the
network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import free_run

#: agy's own --print-timeout default, and the wrapper's grace window past it.
#: [antigravity] timeout_s in agentflow.toml overrides the default.
PRINT_TIMEOUT_S = 600
KILL_GRACE_S = 30
POLL_S = 0.5

#: The wall clock and the poll sleep, as module attributes so a test can pin the
#: deadline without a real 600s wait - same injection style eval_run's Seams
#: uses for clock/sleep.
_monotonic = time.monotonic
_sleep = time.sleep

#: The one-shot print-mode contract, every flag confirmed against `agy --help`
#: on 1.2.12: JSON on stdout, file edits auto-approved, terminal sandboxed, no
#: slash-command expansion. No command allow-list exists here on purpose - see
#: the module docstring.
GEMINI_AGY_ARGS = ("--output-format", "json", "--mode", "accept-edits", "--sandbox",
                   "--disable-slash-commands")

PREAMBLE = ("You are working in a git worktree on this directive's branch. "
            "Edit only the files the directive's Scope names. Edits inside this "
            "worktree are auto-approved. Do not attempt any shell command - none "
            "is allow-listed and every attempt will be silently denied, not "
            "confirmed. If the task genuinely needs a shell command, stop and say "
            "so in your final answer rather than trying every phrasing.")

#: Substrings that mean the failure was quota, not the task - the honest starting
#: set (none confirmed verbatim on a real status:"ERROR" payload yet; refine the
#: first time one is captured - confirm at install).
_QUOTA_MARKERS = ("quota", "429", "resource_exhausted", "rate limit")

#: The longest command line the wrapper will launch. `agy -p` takes the whole
#: prompt as one argv element, and Windows' CreateProcess caps the full command
#: line at 32,767 chars - 27 of 266 directives were over 30,000 when the cleanroom
#: review measured (2026-09-28). Whether `agy -p` reads the prompt from stdin or a
#: file instead is unconfirmed on 1.2.12 (confirm at install); until then an
#: over-long prompt is a clear Blocked, never a launch that dies on the OS limit.
ARGV_LIMIT = 32_000


def agy_argv(agy, message_text: str, *, model: str | None = None) -> list[str]:
    """One agy print-mode command line: `-p <prompt>` plus the GEMINI_AGY_ARGS
    contract and an optional --model. Callers bound the run themselves: the
    dispatch wrapper adds --print-timeout and kills at its own deadline; the eval
    harness kills the process at its own trial deadline."""
    argv = [str(agy), "-p", message_text, *GEMINI_AGY_ARGS]
    if model:
        argv += ["--model", model]
    return argv


def argv_overflow(argv) -> int | None:
    """The command line's length when it is over ARGV_LIMIT, else None. Measured
    as Windows quotes it (subprocess.list2cmdline) - the platform with the cap -
    on every platform, so a run that passes here passes on the laptop too."""
    length = len(subprocess.list2cmdline([str(a) for a in argv]))
    return length if length > ARGV_LIMIT else None


def too_long_note(length: int) -> str:
    return (f"antigravity: prompt too long for one command line ({length} chars > "
            f"{ARGV_LIMIT}; Windows caps it at 32,767) - agy -p takes the prompt as an "
            "argument; shorten or split the directive")


def _commit_edits(seams, worktree: Path, filename: str) -> str | None:
    """Commit whatever agy left in the worktree - agy edits files but cannot run
    git (every shell command is denied), so the wrapper makes its edits a commit,
    the way aider's --auto-commits does for the free lane. .devin-scratch/ (the
    message file and launch log) is never staged. None on success or a clean
    tree; else the failing git output."""
    rc, out = seams.git(worktree, "status", "--porcelain", "--", ".",
                        ":(exclude).devin-scratch")
    if rc != 0:
        return free_run._tail(out) or "git status failed"
    if not (out or "").strip():
        return None
    rc, out = seams.git(worktree, "add", "-A", "--", ".", ":(exclude).devin-scratch")
    if rc != 0:
        return free_run._tail(out) or "git add failed"
    rc, out = seams.git(worktree, "commit", "-m", f"antigravity: edits for {filename}")
    return None if rc == 0 else (free_run._tail(out) or "git commit failed")


def write_message_for_eval(path: Path, text: str) -> Path:
    """The eval harness's message-file write - free_run.write_message's own
    contract (the caller composes its preamble), kept under this module's name so
    the eval path reads like the dispatch path."""
    return free_run.write_message(path, text)


def parse_result(text: str) -> dict | None:
    """The JSON result object agy prints for --output-format json, or None.

    The launch log merges stderr into stdout (runner.launch), so notice lines
    (agy's own "jetski: ..." stderr channel) can sit beside the payload. Scan
    left to right: raw_decode from each "{" parses the whole object rooted there
    (nested braces ride inside it), so the first parseable object that carries
    `status` wins - scanning right-to-left instead would land on an inner object
    like `usage` and lose the status. A parseable object with no `status` is
    kept only as a fallback: the caller treats it as unparseable either way, so
    returning it costs nothing and keeps the note honest. Any other shape is an
    honest None -> the caller reports unparseable, never a guessed status."""
    text = (text or "").strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    fallback = None
    start = 0
    while True:
        idx = text.find("{", start)
        if idx == -1:
            return fallback
        try:
            data, _ = decoder.raw_decode(text[idx:])
        except ValueError:
            start = idx + 1
            continue
        if isinstance(data, dict):
            if "status" in data:
                return data
            if fallback is None:
                fallback = data
        start = idx + 1


def _report(seams, repo: str, filename: str, status: str, *, branch=None, note=None) -> dict:
    """free_run._report's own contract (set_status with expected "In progress",
    a printed line when the queue write fails) under this lane's log prefix."""
    out = seams.set_status(repo, filename, status, "In progress",
                           branch=branch, note=note) or {}
    if isinstance(out, dict) and out.get("error"):
        print(f"antigravity: queue write {status} failed: {out['error']}")
    return out


def _resolve_agy(agy_bin: str, seams) -> str | None:
    """config.antigravity_cli_path() first (ANTIGRAVITY_CLI_PATH, then [cli]
    antigravity, then `agy` on PATH - agy is not on PATH even when installed),
    then the seams' which() on the install's [antigravity] agy_bin."""
    try:
        from directive_queue_mcp import config as qconfig
        configured = qconfig.antigravity_cli_path()
    except Exception:                                                    # noqa: BLE001
        configured = None
    return configured or seams.which(agy_bin)


def _error_text(payload: dict) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return ": ".join(str(err.get(k)) for k in ("type", "message") if err.get(k))
    return str(err or "")


def _is_quota(error_text: str) -> bool:
    low = (error_text or "").lower()
    return any(marker in low for marker in _QUOTA_MARKERS)


def _record(settings, repo: str, filename: str, attempt: dict, check: str) -> None:
    """One line per attempt in <state_dir>/antigravity/runs.jsonl - same shape as
    free_run's ledger, plus the usage and denied_actions objects verbatim (they
    carry tool names and token counts, never secrets). Best-effort like
    free_run._record: a write failure never fails the run."""
    try:
        out_dir = Path(settings.state_dir) / "antigravity"
        out_dir.mkdir(parents=True, exist_ok=True)
        with open(out_dir / "runs.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({**attempt, "check": check}) + "\n")
    except OSError:
        pass


def ledger_record(state_dir, repo: str, directive: str, started: str) -> dict | None:
    """The runs.jsonl attempt matching this dispatch attempt: same repo/file, `ts`
    closest to the queue log's `started` stamp within silver.SESSION_WINDOW - the
    same "closest match, never invents" discipline silver._match_session uses for
    Devin's sessions. None when the ledger is absent, unreadable or has no row in
    the window."""
    from agentflow_loop import scorecard
    from agentflow_loop.silver import SESSION_WINDOW
    start = scorecard._when(started or "")
    if start is None:
        return None
    try:
        lines = (Path(state_dir) / "antigravity" / "runs.jsonl").read_text(
            encoding="utf-8").splitlines()
    except OSError:
        return None
    window = SESSION_WINDOW.total_seconds()
    best, best_delta = None, None
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("repo") != repo or rec.get("file") != directive:
            continue
        try:
            at = datetime.fromisoformat(str(rec.get("ts") or ""))
        except ValueError:
            continue
        delta = abs((at.replace(tzinfo=None) - start).total_seconds())
        if delta <= window and (best is None or delta < best_delta):
            best, best_delta = rec, delta
    return best


# ---- the run -----------------------------------------------------------------

def run(repo_root, worktree, directive_path, settings, seams) -> int:
    """Drive one antigravity run to Review or Blocked. 0 = Review was written,
    1 = Blocked, 2 = the run could not start (protected repo, unreadable
    directive, no branch)."""
    repo_root, worktree, directive_path = Path(repo_root), Path(worktree), Path(directive_path)
    repo = repo_root.name
    # Same queue-name rule as free_run: a docs/directives/ subdirectory row is
    # 'rebuild/Foo.md' to the queue; a bare basename is ambiguous when the repo
    # holds a same-named twin.
    try:
        from directive_queue_mcp import scanner as _scanner
        filename = _scanner.queue_name(directive_path)
    except Exception:                                            # noqa: BLE001
        filename = directive_path.name
    if repo in (getattr(settings, "protected", None) or frozenset()):
        print(f"antigravity: {repo} is a protected repo - refusing")
        return 2
    try:
        text = directive_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"antigravity: cannot read {directive_path}: {exc}")
        return 2
    rc, out = seams.git(worktree, "branch", "--show-current")
    branch = (out or "").strip() if rc == 0 else ""
    if not branch:
        print("antigravity: the worktree is not on a branch")
        _report(seams, repo, filename, "Blocked",
                note="antigravity: worktree has no branch")
        return 2

    cfg = getattr(settings, "antigravity", None) or {}
    agy_bin = str(cfg.get("agy_bin") or "agy")
    model = cfg.get("model") or None
    try:
        timeout_s = int(cfg.get("timeout_s") or PRINT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout_s = PRINT_TIMEOUT_S

    agy = _resolve_agy(agy_bin, seams)
    if not agy:
        print(f"antigravity: agy binary not found: {agy_bin!r}")
        _report(
            seams, repo, filename, "Blocked", branch=branch,
            note=f"antigravity: agy not found - checked ANTIGRAVITY_CLI_PATH, "
                 f"[cli] antigravity and [antigravity] agy_bin ({agy_bin!r}), then PATH")
        return 1

    scratch = worktree / ".devin-scratch"
    # agy is handed the message text and sends it to the model itself - this
    # path never crosses client.ask, so the egress secrets scrub runs here
    # (the same exposure class as free_run's aider message file).
    # scope_files/_check_for still read the raw directive text: a masked path
    # or marker would break parsing, and they are what the file names.
    from agentflow_loop import free_egress
    from directive_queue_mcp import agent_types
    composed = os.environ.get(agent_types.COMPOSED_PREAMBLE_ENV, "")
    message = free_run.write_message(
        scratch / "antigravity-run-message.md",
        free_egress.egress_text(composed + PREAMBLE + "\n\n" + text, settings))
    files = free_run.scope_files(text, worktree)
    check = free_run._check_for(text, files)

    # The child environment: runner.launch merges the same clean env every
    # dispatch gets; this lane adds only UTF-8 (the cp1252-console lesson
    # free_run already carries; agy's JSON is UTF-8). No provider key is
    # injected - agy rides the OS user's ~/.gemini OAuth cache.
    from directive_queue_mcp import runner as _runner

    head_before = ""
    code, out = seams.git(worktree, "rev-parse", "HEAD")
    if code == 0:
        head_before = (out or "").strip()

    log_path = scratch / "antigravity-run.log"
    argv = agy_argv(agy, message.read_text(encoding="utf-8"), model=model)
    argv += ["--print-timeout", f"{timeout_s}s"]
    too_long = argv_overflow(argv)
    if too_long:
        note = too_long_note(too_long)
        print(note)
        _report(seams, repo, filename, "Blocked", branch=branch, note=note)
        return 1

    started = _monotonic()
    try:
        process = _runner.launch(argv, worktree, log_path,
                                 extra_env={"PYTHONIOENCODING": "utf-8"})
    except OSError as exc:
        print(f"antigravity: launch failed: {exc}")
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"antigravity: launch failed: {exc}")
        return 1

    # Enforce the wall clock here, not just in the CLI: agy's --print-timeout is
    # documented but suspected unreliable upstream, so the wrapper's own timer is
    # the real deadline. The marker line is what death_classifier's
    # antigravity_print_timeout signature matches - keep it byte-exact.
    deadline = started + timeout_s + KILL_GRACE_S
    killed = False
    while process.poll() is None:
        if _monotonic() >= deadline:
            kill_note = (f"antigravity: killed after {timeout_s}s wall-clock timeout "
                         "(agy's own --print-timeout may not have fired - "
                         "google-antigravity/antigravity-cli#548)")
            print(kill_note)
            try:
                process.kill()
                process.wait(timeout=10)
            except OSError:
                pass
            killed = True
            break
        _sleep(POLL_S)
    seconds = round(_monotonic() - started, 1)

    try:
        out_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        out_text = ""
    payload = parse_result(out_text)
    usage = payload.get("usage") if isinstance(payload, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    denied = payload.get("denied_actions") if isinstance(payload, dict) else None
    denied = denied if isinstance(denied, list) else []
    status = (payload or {}).get("status") if payload else None
    attempt = {"ts": datetime.now().isoformat(timespec="seconds"), "repo": repo,
               "file": filename, "model": model or "", "rc": process.poll(),
               "seconds": seconds, "status": status, "usage": usage,
               "denied_actions": denied}
    print(f"antigravity: rc={process.poll()} status={status} in {seconds}s"
          + (f"\n{free_run._tail(out_text)}" if free_run._tail(out_text) else ""))

    if killed:
        _record(settings, repo, filename, attempt, "skipped")
        _report(seams, repo, filename, "Blocked", branch=branch, note=kill_note)
        return 1

    if payload is None or "status" not in payload:
        _record(settings, repo, filename, attempt, "skipped")
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"antigravity: unparseable output: {free_run._tail(out_text)}")
        return 1
    if status != "SUCCESS":
        error_text = _error_text(payload)
        if _is_quota(error_text):
            note = (f"antigravity: quota — {error_text}; reroute to the sibling "
                    "install or wait for the reset")
        else:
            note = f"antigravity: status={status}; {error_text}"
        _record(settings, repo, filename, attempt, "skipped")
        _report(seams, repo, filename, "Blocked", branch=branch, note=note)
        return 1
    if denied:
        denied_text = "; ".join(
            f"{d.get('action')}/{d.get('display_name')}" if isinstance(d, dict) else str(d)
            for d in denied)
        _record(settings, repo, filename, attempt, "skipped")
        _report(
            seams, repo, filename, "Blocked", branch=branch,
            note=f"antigravity: denied {denied_text}; add an allow rule or drop this "
                 "kind from the antigravity pool - never retried automatically")
        return 1

    commit_error = _commit_edits(seams, worktree, filename)
    commits = free_run._commits_since(seams, worktree, head_before)
    attempt["commits"] = commits
    if commit_error:
        _record(settings, repo, filename, attempt, "skipped")
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"antigravity: could not commit agy's edits: {commit_error}")
        return 1
    if commits == 0:
        # free_run's own rule (a winner needs commits > 0): a SUCCESS that
        # changed nothing is not work to review.
        _record(settings, repo, filename, attempt, "skipped")
        _report(seams, repo, filename, "Blocked", branch=branch,
                note="antigravity: no edits made - agy reported SUCCESS but the "
                     "worktree is unchanged")
        return 1

    check_result = "skipped"
    check_tail = ""
    if check:
        crc, cout = seams.shell(check, worktree, free_run.CHECK_TIMEOUT_S)
        check_tail = free_run._tail(cout)
        check_result = "pass" if crc == 0 else "fail"
        print(f"antigravity: check {check_result} ({check})"
              + (f"\n{check_tail}" if check_tail else ""))
    _record(settings, repo, filename, attempt, check_result)

    if check_result == "fail":
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"antigravity: check failed: {check_tail}")
        return 1
    rc, out = seams.git(worktree, "push", "-u", "origin", branch)
    if rc != 0:
        _report(seams, repo, filename, "Blocked", branch=branch,
                note=f"antigravity: push failed: {free_run._tail(out)}")
        return 1
    _report(
        seams, repo, filename, "Review", branch=branch,
        note=f"antigravity: model {model or 'default'}; {commits} commits; "
             f"tokens in={usage.get('input_tokens', 0)} "
             f"out={usage.get('output_tokens', 0)}+{usage.get('thinking_tokens', 0)}think; "
             f"check: {check_tail or check_result}")
    return 0


def main(settings, args) -> int:
    """`agentflow antigravity-run <repo> <directive-file>`: the dispatch entry
    point - cwd is the directive's worktree, the repo resolves under the
    install's workspace."""
    worktree = Path.cwd()
    repo_root = Path(settings.workspace) / args.repo
    directive = worktree / "docs" / "directives" / args.directive_file
    if not directive.is_file():
        directive = repo_root / "docs" / "directives" / args.directive_file
    return run(repo_root, worktree, directive, settings, default_seams())


def default_seams() -> SimpleNamespace:
    """The real seams. `shell` is for the check, whose command comes from the
    directive's own <!-- check: --> marker or the repo's test runner - trusted,
    same contract as precheck's and free_run's seams. Always hidden."""

    def run(argv, cwd, env=None, timeout=None):
        try:
            result = subprocess.run(
                list(argv), cwd=str(cwd), env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, stdin=subprocess.DEVNULL,
                creationflags=free_run._NO_WINDOW)
        except subprocess.TimeoutExpired:
            return "timeout", f"timed out after {timeout}s"
        except OSError as exc:
            return 127, str(exc)
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def shell(command, cwd, timeout):
        from agentflow_loop import procs, repo_env
        return procs.run_killing_tree(command, cwd=cwd, timeout=timeout,
                                      env=repo_env.clean_env(cwd))

    def git(cwd, *args):
        from agentflow_loop import repo_env
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=free_run._NO_WINDOW,
            env=repo_env.clean_env(cwd))
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def set_status(repo, filename, status, expected_status, *, branch=None, note=None):
        from directive_queue_mcp import service
        return service.set_status(repo, filename, status, expected_status,
                                  branch=branch, note=note, actor="antigravity")

    return SimpleNamespace(run=run, shell=shell, git=git, which=shutil.which,
                           set_status=set_status)
