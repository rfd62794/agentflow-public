"""The antigravity lane's wrapper: an antigravity-assigned dispatch runs
`agentflow antigravity-run`, which does for `agy -p` what a Devin run does for
itself - launch in print mode, grade the JSON it prints (soft denials included),
re-check, push, and report Review or Blocked through the queue.

Every seam is faked and runner.launch is monkeypatched: no agy, git or queue
process runs here. The fake launch writes the payload agy would have printed
into the launch log and returns a fake Popen, so the wrapper reads its output
the same way it does for real.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import antigravity_run as ar
from directive_queue_mcp import runner


def _settings(tmp_path, *, protected=(), antigravity=None):
    workspace = tmp_path / "workspace"
    (workspace / "DemoRepo").mkdir(parents=True)
    cfg = {"agy_bin": "agy", "model": None, "timeout_s": 5}
    cfg.update(antigravity or {})
    return SimpleNamespace(
        workspace=workspace,
        state_dir=tmp_path / "state",
        protected=frozenset(protected),
        antigravity=cfg,
    )


def _worktree(tmp_path, directive_text):
    wt = tmp_path / "wt"
    (wt / "docs" / "directives").mkdir(parents=True)
    (wt / "src").mkdir()
    (wt / "tests").mkdir()
    (wt / "src" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    (wt / "tests" / "test_foo.py").write_text("def test_x(): pass\n", encoding="utf-8")
    directive = wt / "docs" / "directives" / "D.md"
    directive.write_text(directive_text, encoding="utf-8")
    return wt, directive


def _directive(*, check=None, scope=True):
    marker = f"<!-- check: {check} -->\n" if check else ""
    scope_block = ("\n## Scope\n\n`src/foo.py`, `tests/test_foo.py`\n") if scope else ""
    return ("# Demo Directive\n\n"
            "| Field | Value |\n"
            "|-------|-------|\n"
            "| Status | Approved |\n"
            "| Assigned to | antigravity |\n"
            f"{marker}{scope_block}\n## Plan\n\nDo the thing.\n")


def _payload(status="SUCCESS", usage=None, denied=(), error=None):
    out = {"status": status}
    if usage is not None:
        out["usage"] = usage
    if denied:
        out["denied_actions"] = list(denied)
    if error is not None:
        out["error"] = error
    return json.dumps(out)


class _Proc:
    """The fake Popen: `alive` until kill() lands, then dead with `code`."""
    def __init__(self, code=0, alive=False):
        self.code = code
        self.alive = alive
        self.killed = False

    def poll(self):
        return None if self.alive else self.code

    def kill(self):
        self.killed = True
        self.alive = False
        self.code = -9

    def wait(self, timeout=None):
        return self.code


def _seams(*, which="/fake/agy", check=(0, "3 passed\n"), git_out=None,
           status_error=None, commits="1"):
    calls = {"git": [], "shell": [], "status": []}

    def git(cwd, *args):
        calls["git"].append(args)
        if args[0] == "branch":
            return 0, "directive/demo-d\n"
        if args[0] == "rev-parse":
            return 0, "base-sha\n"
        if args[0] == "rev-list":
            return 0, f"{commits}\n"
        if git_out is not None and args[0] in git_out:
            return git_out[args[0]]
        return 0, ""

    def shell(command, cwd, timeout):
        calls["shell"].append(command)
        return check

    def set_status(repo, filename, status, expected_status, *, branch=None, note=None):
        calls["status"].append({"repo": repo, "file": filename, "status": status,
                                "expected": expected_status, "branch": branch,
                                "note": note})
        return {"error": status_error} if status_error else {}

    return SimpleNamespace(git=git, shell=shell, set_status=set_status,
                           which=lambda name: which, calls=calls)


def _launch(payload=None, *, raw=None, alive=False, rc=0, fail=None, seen=None):
    """A fake runner.launch: records argv/env, writes agy's stdout payload into
    the launch log, returns the fake process. `raw` writes non-JSON output."""
    def launch(command, cwd, log_path, *, extra_env=None):
        if seen is not None:
            seen.append({"argv": list(command), "env": extra_env, "cwd": cwd})
        if fail is not None:
            raise fail
        text = raw if raw is not None else (payload or _payload())
        Path(log_path).write_text(text, encoding="utf-8")
        return _Proc(code=rc, alive=alive)
    return launch


def _go(tmp_path, *, monkeypatch, directive_kwargs=None, settings_kwargs=None,
        seams_kwargs=None, launch_kwargs=None, launch=None, cli_path=None):
    wt, directive = _worktree(tmp_path, _directive(**(directive_kwargs or {})))
    settings = _settings(tmp_path, **(settings_kwargs or {}))
    sm = _seams(**(seams_kwargs or {}))
    from directive_queue_mcp import config as qconfig
    # The wrapper asks config.antigravity_cli_path() first; pin it so a real
    # install's env/PATH never leaks into a test.
    monkeypatch.setattr(qconfig, "antigravity_cli_path",
                        lambda *a, **kw: cli_path)
    monkeypatch.setattr(runner, "launch", launch or _launch(**(launch_kwargs or {})))
    repo_root = settings.workspace / "DemoRepo"
    return ar.run(repo_root, wt, directive, settings, sm), sm, settings, wt


def _ledger(settings):
    path = Path(settings.state_dir) / "antigravity" / "runs.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] \
        if path.exists() else []


# --- outcome: Review ---------------------------------------------------------

def test_a_clean_success_pushes_and_writes_review(tmp_path, monkeypatch):
    seen = []
    rc, sm, settings, wt = _go(
        tmp_path, monkeypatch=monkeypatch,
        directive_kwargs={"check": "uv run pytest -q"},
        launch_kwargs={"payload": _payload(
            usage={"input_tokens": 1200, "output_tokens": 300, "thinking_tokens": 40}),
            "seen": seen})
    assert rc == 0
    [got] = sm.calls["status"]
    assert got["status"] == "Review" and got["expected"] == "In progress"
    assert got["repo"] == "DemoRepo" and got["file"] == "D.md"
    assert got["branch"] == "directive/demo-d"
    assert "model default; 1 commits" in got["note"]
    assert "tokens in=1200 out=300+40think" in got["note"]
    assert "check:" in got["note"]
    assert ("push", "-u", "origin", "directive/demo-d") in sm.calls["git"]
    assert sm.calls["shell"] == ["uv run pytest -q"]
    # The argv is the agy print-mode contract plus the wrapper's own deadline.
    argv = seen[0]["argv"]
    assert argv[0] == "/fake/agy" and argv[1] == "-p"
    for flag in ar.GEMINI_AGY_ARGS:
        assert flag in argv
    assert argv[argv.index("--print-timeout") + 1] == "5s"
    assert seen[0]["env"]["PYTHONIOENCODING"] == "utf-8"
    # The ledger carries usage verbatim.
    [rec] = _ledger(settings)
    assert rec["status"] == "SUCCESS" and rec["commits"] == 1
    assert rec["usage"] == {"input_tokens": 1200, "output_tokens": 300,
                            "thinking_tokens": 40}
    assert rec["denied_actions"] == []


def test_the_message_is_the_preamble_plus_the_directive(tmp_path, monkeypatch):
    seen = []
    rc, sm, settings, wt = _go(tmp_path, monkeypatch=monkeypatch,
                               launch_kwargs={"seen": seen})
    assert rc == 0
    prompt = seen[0]["argv"][2]
    assert prompt.startswith(ar.PREAMBLE)
    assert "Do the thing." in prompt
    assert "shell" in ar.PREAMBLE  # the no-shell-commands rule is the point
    assert (wt / ".devin-scratch" / "antigravity-run-message.md").exists()


def test_the_dispatchers_composed_preamble_leads_the_agy_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_COMPOSED_PREAMBLE", "## Persona: steady-builder\n\nsteady\n\n---\n\n")
    seen = []
    rc, sm, settings, wt = _go(tmp_path, monkeypatch=monkeypatch,
                               launch_kwargs={"seen": seen})
    assert rc == 0
    prompt = seen[0]["argv"][2]
    assert prompt.startswith("## Persona: steady-builder\n\nsteady\n\n---\n\n" + ar.PREAMBLE)


def test_the_message_is_scrubbed_before_agy_sees_it(tmp_path, monkeypatch):
    """agy is handed the message text and sends it to the model itself -
    client.ask never sees it, so a token in the directive is masked on the
    write (the same exposure class as free_run's aider message file)."""
    seen = []
    token = "sk-" + "aB3xY7" * 4
    wt, directive = _worktree(tmp_path, _directive() + f"\nkey {token}\n")
    settings = _settings(tmp_path)
    sm = _seams()
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "antigravity_cli_path", lambda *a, **kw: None)
    monkeypatch.setattr(runner, "launch", _launch(seen=seen))
    rc = ar.run(settings.workspace / "DemoRepo", wt, directive, settings, sm)
    assert rc == 0
    prompt = seen[0]["argv"][2]
    assert prompt.startswith(ar.PREAMBLE)
    assert token not in prompt and "[redacted]" in prompt
    written = (wt / ".devin-scratch" / "antigravity-run-message.md").read_text(
        encoding="utf-8")
    assert token not in written


def test_a_configured_model_reaches_agy(tmp_path, monkeypatch):
    seen = []
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     settings_kwargs={"antigravity": {"model": "gemini-3-pro"}},
                     launch_kwargs={"seen": seen})
    argv = seen[0]["argv"]
    assert argv[argv.index("--model") + 1] == "gemini-3-pro"
    assert "model gemini-3-pro" in sm.calls["status"][0]["note"]


def test_no_marker_and_no_test_files_skips_the_check(tmp_path, monkeypatch):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     directive_kwargs={"scope": False})
    assert rc == 0
    assert sm.calls["shell"] == []
    assert "check: skipped" in sm.calls["status"][0]["note"]


def test_agys_uncommitted_edits_are_committed_by_the_wrapper(tmp_path, monkeypatch):
    """agy edits files but cannot run git (every shell command is denied), so the
    wrapper commits what it left - never the .devin-scratch message/log."""
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     seams_kwargs={"git_out": {"status": (0, " M src/foo.py\n")}})
    assert rc == 0
    git = sm.calls["git"]
    assert ("add", "-A", "--", ".", ":(exclude).devin-scratch") in git
    assert ("commit", "-m", "antigravity: edits for D.md") in git
    assert git.index(("commit", "-m", "antigravity: edits for D.md")) < \
        git.index(("push", "-u", "origin", "directive/demo-d"))
    assert sm.calls["status"][0]["status"] == "Review"


def test_a_clean_tree_makes_no_commit(tmp_path, monkeypatch):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch)
    assert rc == 0
    assert not any(a[0] in ("add", "commit") for a in sm.calls["git"])


# --- outcome: Blocked --------------------------------------------------------

def test_a_success_with_no_edits_blocks_instead_of_review(tmp_path, monkeypatch):
    """Review C: agy SUCCESS that changed nothing is not work to review - the
    free lane's own commits > 0 rule. No check runs and nothing is pushed."""
    rc, sm, settings, wt = _go(tmp_path, monkeypatch=monkeypatch,
                               directive_kwargs={"check": "uv run pytest -q"},
                               seams_kwargs={"commits": "0"})
    assert rc == 1
    [got] = sm.calls["status"]
    assert got["status"] == "Blocked" and "no edits made" in got["note"]
    assert sm.calls["shell"] == []
    assert not any(a[0] == "push" for a in sm.calls["git"])
    [rec] = _ledger(settings)
    assert rec["commits"] == 0 and rec["check"] == "skipped"


def test_a_failed_commit_of_agys_edits_blocks(tmp_path, monkeypatch):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     seams_kwargs={"git_out": {"status": (0, " M src/foo.py\n"),
                                               "commit": (1, "hook refused\n")}})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "could not commit" in got["note"]
    assert "hook refused" in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])


def test_an_over_long_prompt_blocks_before_launch(tmp_path, monkeypatch):
    """Review B: `agy -p` takes the prompt as one argv element and Windows caps a
    command line at 32,767 chars - an over-long directive is a clear Blocked,
    and agy is never launched."""
    seen = []
    wt, directive = _worktree(tmp_path, _directive() + "x" * (ar.ARGV_LIMIT + 10))
    settings = _settings(tmp_path)
    sm = _seams()
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "antigravity_cli_path", lambda *a, **kw: None)
    monkeypatch.setattr(runner, "launch", _launch(seen=seen))
    rc = ar.run(settings.workspace / "DemoRepo", wt, directive, settings, sm)
    assert rc == 1
    assert seen == []
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "prompt too long" in got["note"]
    assert str(ar.ARGV_LIMIT) in got["note"]


def test_argv_overflow_measures_the_quoted_command_line():
    assert ar.argv_overflow(ar.agy_argv("/bin/agy", "short")) is None
    long_argv = ar.agy_argv("/bin/agy", "y" * ar.ARGV_LIMIT)
    assert ar.argv_overflow(long_argv) > ar.ARGV_LIMIT
    # quoting counts: a prompt just under the limit with spaces is quoted
    near = ar.agy_argv("/bin/agy", "a " * ((ar.ARGV_LIMIT - 200) // 2))
    assert ar.argv_overflow(near) is None


def test_unparseable_output_blocks_with_the_tail(tmp_path, monkeypatch):
    rc, sm, settings, wt = _go(
        tmp_path, monkeypatch=monkeypatch,
        launch_kwargs={"raw": "agy said something that is not json\n"})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "unparseable output" in got["note"]
    assert "not json" in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])
    [rec] = _ledger(settings)
    assert rec["status"] is None


def test_a_non_success_status_blocks_with_the_error(tmp_path, monkeypatch):
    rc, sm, *_ = _go(
        tmp_path, monkeypatch=monkeypatch,
        launch_kwargs={"payload": _payload(
            status="ERROR", error={"type": "ApiError", "message": "boom"})})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked"
    assert "status=ERROR" in got["note"] and "boom" in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])


def test_a_quota_error_names_the_reroute(tmp_path, monkeypatch):
    rc, sm, *_ = _go(
        tmp_path, monkeypatch=monkeypatch,
        launch_kwargs={"payload": _payload(
            status="ERROR",
            error={"type": "ResourceExhausted", "message": "quota exceeded, retry in 4h"})})
    assert rc == 1
    got = sm.calls["status"][0]
    assert "quota" in got["note"] and "reroute" in got["note"]


@pytest.mark.parametrize("error", [
    {"type": "RateLimit", "message": "429 too many requests"},
    {"type": "x", "message": "RESOURCE_EXHAUSTED"},
])
def test_quota_markers_are_case_insensitive(tmp_path, monkeypatch, error):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     launch_kwargs={"payload": _payload(status="ERROR", error=error)})
    assert rc == 1
    assert "quota" in sm.calls["status"][0]["note"].lower()


def test_denied_actions_block_and_are_never_retried(tmp_path, monkeypatch):
    denied = [{"action": "run_command", "display_name": "git status"},
              {"action": "run_command", "display_name": "uv run pytest"}]
    rc, sm, settings, wt = _go(
        tmp_path, monkeypatch=monkeypatch,
        launch_kwargs={"payload": _payload(denied=denied)})
    # A SUCCESS with denials is a Blocked, not a Review - agy exits 0 either way.
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked"
    assert "git status" in got["note"] and "uv run pytest" in got["note"]
    assert "never retried" in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])
    [rec] = _ledger(settings)
    assert rec["denied_actions"] == denied


def test_a_failing_check_blocks_with_the_output_tail(tmp_path, monkeypatch):
    out = "line1\nline2\nline3\nline4\nline5\nsixth FAILED\n"
    rc, sm, *_ = _go(
        tmp_path, monkeypatch=monkeypatch,
        directive_kwargs={"check": "uv run pytest -q"},
        seams_kwargs={"check": (1, out)})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "check failed" in got["note"]
    assert "sixth FAILED" in got["note"] and "line1" not in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])


def test_a_failed_push_blocks_instead_of_claiming_review(tmp_path, monkeypatch):
    rc, sm, *_ = _go(
        tmp_path, monkeypatch=monkeypatch,
        seams_kwargs={"git_out": {"push": (1, "rejected\n")}})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "push failed" in got["note"]
    assert "rejected" in got["note"]


def test_a_protected_repo_is_refused_before_anything_runs(tmp_path, monkeypatch):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     settings_kwargs={"protected": ("DemoRepo",)})
    assert rc == 2
    assert sm.calls == {"git": [], "shell": [], "status": []}


def test_a_missing_agy_binary_blocks_cleanly(tmp_path, monkeypatch):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     seams_kwargs={"which": None})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "agy not found" in got["note"]
    assert "ANTIGRAVITY_CLI_PATH" in got["note"] and "agy_bin" in got["note"]


def test_the_configured_cli_path_wins_over_the_path_lookup(tmp_path, monkeypatch):
    seen = []
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch, cli_path="C:/cfg/agy.exe",
                     launch_kwargs={"seen": seen})
    assert rc == 0
    assert seen[0]["argv"][0] == "C:/cfg/agy.exe"


def test_a_launch_failure_blocks(tmp_path, monkeypatch):
    rc, sm, *_ = _go(tmp_path, monkeypatch=monkeypatch,
                     launch_kwargs={"fail": OSError("no such binary")})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "launch failed" in got["note"]


# --- the wall-clock deadline --------------------------------------------------

def test_a_process_past_the_deadline_is_killed_and_blocked(tmp_path, monkeypatch):
    """--print-timeout is suspected unreliable upstream, so the wrapper enforces
    its own N + 30s wall clock. The kill note's text is what the death
    classifier's antigravity_print_timeout signature matches - keep it exact."""
    ticks = iter([0.0, 0.0, 100.0, 100.0])
    monkeypatch.setattr(ar, "_monotonic", lambda: next(ticks, 100.0))
    monkeypatch.setattr(ar, "_sleep", lambda s: None)
    proc_seen = []

    real_launch = _launch(alive=True)
    def launch(command, cwd, log_path, *, extra_env=None):
        proc = real_launch(command, cwd, log_path, extra_env=extra_env)
        proc_seen.append(proc)
        return proc

    rc, sm, settings, wt = _go(tmp_path, monkeypatch=monkeypatch, launch=launch,
                               settings_kwargs={"antigravity": {"timeout_s": 60}})
    assert rc == 1
    assert proc_seen[0].killed
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked"
    assert got["note"] == ("antigravity: killed after 60s wall-clock timeout "
                           "(agy's own --print-timeout may not have fired - "
                           "google-antigravity/antigravity-cli#548)")
    assert not any(a[0] == "push" for a in sm.calls["git"])


# --- small helpers ------------------------------------------------------------

def test_agy_argv_is_the_confirmed_contract(tmp_path):
    argv = ar.agy_argv("/bin/agy", "do the thing", model="m1")
    assert argv == ["/bin/agy", "-p", "do the thing",
                    "--output-format", "json", "--mode", "accept-edits",
                    "--sandbox", "--disable-slash-commands", "--model", "m1"]
    argv = ar.agy_argv("/bin/agy", "do the thing")
    assert "--model" not in argv


def test_parse_result_tolerates_noise_around_the_json():
    payload = ar.parse_result('notice line\n{"status": "SUCCESS", "x": 1}\ntrailing')
    assert payload == {"status": "SUCCESS", "x": 1}
    assert ar.parse_result("") is None
    assert ar.parse_result("not json") is None
    assert ar.parse_result('[1, 2]') is None


def test_ledger_record_matches_within_the_session_window(tmp_path):
    state = tmp_path / "state"
    rec = {"ts": "2026-09-27T10:05:00", "repo": "DemoRepo", "file": "D.md",
           "usage": {"input_tokens": 7}}
    ledger = state / "antigravity"
    ledger.mkdir(parents=True)
    (ledger / "runs.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    assert ar.ledger_record(state, "DemoRepo", "D.md", "2026-09-27 10:00") == rec
    assert ar.ledger_record(state, "DemoRepo", "D.md", "2026-09-27 10:30") is None
    assert ar.ledger_record(state, "OtherRepo", "D.md", "2026-09-27 10:00") is None
    assert ar.ledger_record(tmp_path / "nope", "DemoRepo", "D.md", "2026-09-27 10:00") is None
