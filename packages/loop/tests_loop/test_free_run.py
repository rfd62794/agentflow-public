"""The free lane's wrapper: an aider-assigned dispatch runs `agentflow free-run`,
which does for a model CLI what a Devin run does for itself - drive the model,
re-check, publish the branch, and report Review or Blocked through the queue.

Every seam is faked: no aider, git or queue process runs here, and the "repos",
worktrees and secrets file are tmp_path folders. The fake seams record argv,
env and queue writes so the tests can assert on them.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import free_run

MODELS = ["gemini/gemini-3.8-flash", "groq/qwen/qwen3.8-27b"]
GROQ_KEY = "gsk-fake-groq-key-0123456789abcdef"
GEMINI_KEY = "env-gemini-key-abcdef0123456789"


def _settings(tmp_path, *, models=MODELS, protected=(), aider_bin="aider",
              secrets_file=None):
    workspace = tmp_path / "workspace"
    (workspace / "DemoRepo").mkdir(parents=True)
    return SimpleNamespace(
        workspace=workspace,
        state_dir=tmp_path / "state",
        secrets_file=secrets_file,
        protected=frozenset(protected),
        free={"code_models": list(models), "aider_bin": aider_bin},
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
            "| Assigned to | aider |\n"
            f"{marker}{scope_block}\n## Plan\n\nDo the thing.\n")


def _seams(*, which="/fake/aider", scripts=None, check=(0, "3 passed\n"),
           git_out=None, status_error=None):
    """Canned seams keyed by model. scripts maps a model slug to
    (rc, aider_output, commits_the_attempt_lands); git answers by subcommand."""
    calls = {"git": [], "run": [], "shell": [], "envs": [], "status": []}
    scripts = dict(scripts or {})
    commits = {}

    def git(cwd, *args):
        calls["git"].append(args)
        if args[0] == "branch":
            return 0, "directive/demo-d\n"
        if args[0] == "rev-parse":
            return 0, "base-sha\n"
        if args[0] == "rev-list":
            model = _model_of(calls["run"][-1])
            return 0, f"{commits.get(model, 0)}\n"
        if git_out is not None and args[0] in git_out:
            return git_out[args[0]]
        return 0, ""

    def run(argv, cwd, env=None, timeout=None):
        calls["run"].append(argv)
        calls["envs"].append(env)
        model = _model_of(argv)
        rc, out, landed = scripts.get(model, (0, "", 0))
        commits[model] = landed
        return rc, out

    def shell(command, cwd, timeout):
        calls["shell"].append(command)
        return check

    def set_status(repo, filename, status, expected_status, *, branch=None, note=None):
        calls["status"].append({"repo": repo, "file": filename, "status": status,
                                "expected": expected_status, "branch": branch,
                                "note": note})
        return {"error": status_error} if status_error else {}

    return SimpleNamespace(git=git, run=run, shell=shell, set_status=set_status,
                           which=lambda name: which, calls=calls)


def _model_of(argv):
    return argv[argv.index("--model") + 1]


def _go(tmp_path, *, directive_kwargs=None, settings_kwargs=None, seams_kwargs=None):
    wt, directive = _worktree(tmp_path, _directive(**(directive_kwargs or {})))
    settings = _settings(tmp_path, **(settings_kwargs or {}))
    sm = _seams(**(seams_kwargs or {}))
    repo_root = settings.workspace / "DemoRepo"
    return free_run.run(repo_root, wt, directive, settings, sm), sm, settings, wt


def _ledger(settings):
    path = Path(settings.state_dir) / "free" / "runs.jsonl"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# --- outcome: Review -------------------------------------------------------------------

def test_first_model_succeeds_and_writes_review(tmp_path):
    rc, sm, settings, wt = _go(
        tmp_path,
        directive_kwargs={"check": "uv run pytest -q"},
        seams_kwargs={"scripts": {MODELS[0]: (0, "aider done\n", 2)}})
    assert rc == 0
    assert len(sm.calls["status"]) == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Review" and got["expected"] == "In progress"
    assert got["repo"] == "DemoRepo" and got["file"] == "D.md"
    assert got["branch"] == "directive/demo-d"
    assert MODELS[0] in got["note"] and "2 commits" in got["note"]
    assert ("push", "-u", "origin", "directive/demo-d") in sm.calls["git"]
    # The directive's check marker reached aider as --test-cmd + --auto-test,
    # and the wrapper re-ran it through its own shell after the model finished.
    argv = sm.calls["run"][0]
    assert argv[argv.index("--test-cmd") + 1] == "uv run pytest -q"
    assert "--auto-test" in argv
    assert sm.calls["shell"] == ["uv run pytest -q"]
    assert MODELS[0] in _ledger(settings)


def test_second_model_wins_after_a_not_found(tmp_path):
    scripts = {MODELS[0]: (1, "ModelNotFound: no such model\n", 0),
               MODELS[1]: (0, "ok\n", 1)}
    rc, sm, settings, wt = _go(tmp_path, seams_kwargs={"scripts": scripts})
    assert rc == 0
    assert len(sm.calls["run"]) == 2
    got = sm.calls["status"][0]
    assert got["status"] == "Review" and MODELS[1] in got["note"]
    ledger = [json.loads(l) for l in _ledger(settings).splitlines() if l.strip()]
    assert [l["model"] for l in ledger] == MODELS
    assert [l["rc"] for l in ledger] == [1, 0]


# --- outcome: Blocked ------------------------------------------------------------------

def test_all_models_fail_blocks_with_classified_errors(tmp_path):
    scripts = {MODELS[0]: (1, "ModelNotFound: unknown\n", 0),
               MODELS[1]: ("timeout", "", 0)}
    rc, sm, settings, wt = _go(
        tmp_path, settings_kwargs={"models": MODELS},
        seams_kwargs={"scripts": scripts})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked"
    assert "all models failed" in got["note"]
    assert "NotFound" in got["note"] and "timeout" in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])


def test_aider_exit_zero_without_a_commit_is_no_edit(tmp_path):
    rc, sm, *_ = _go(tmp_path,
                     seams_kwargs={"scripts": {MODELS[0]: (0, "talked, edited nothing\n", 0)}})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "no edit" in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])


def test_a_failing_check_blocks_with_the_output_tail(tmp_path):
    out = "line1\nline2\nline3\nline4\nline5\nsixth FAILED\n"
    rc, sm, *_ = _go(
        tmp_path,
        directive_kwargs={"check": "uv run pytest -q"},
        seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)},
                      "check": (1, out)})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "check failed" in got["note"]
    assert "sixth FAILED" in got["note"] and "line1" not in got["note"]
    assert not any(a[0] == "push" for a in sm.calls["git"])


def test_a_failed_push_blocks_instead_of_claiming_review(tmp_path):
    rc, sm, *_ = _go(
        tmp_path,
        seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)},
                      "git_out": {"push": (1, "rejected\n")}})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "push failed" in got["note"]
    assert "rejected" in got["note"]


def test_a_protected_repo_is_refused_before_anything_runs(tmp_path):
    rc, sm, *_ = _go(tmp_path, settings_kwargs={"protected": ("DemoRepo",)})
    assert rc == 2
    assert sm.calls == {"git": [], "run": [], "shell": [], "envs": [], "status": []}


def test_a_missing_aider_binary_blocks_cleanly(tmp_path):
    rc, sm, *_ = _go(tmp_path, seams_kwargs={"which": None})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "aider_bin" in got["note"]
    assert sm.calls["run"] == []


def test_no_models_configured_blocks(tmp_path):
    rc, sm, *_ = _go(tmp_path, settings_kwargs={"models": []})
    assert rc == 1
    got = sm.calls["status"][0]
    assert got["status"] == "Blocked" and "code_models" in got["note"]


# --- the aider invocation ---------------------------------------------------------------

def test_every_aider_argv_carries_the_safety_flags(tmp_path):
    """--yes-always is only ever safe with --no-suggest-shell-commands: without it
    aider would run the shell commands it proposes, in the run's worktree.
    --no-auto-lint skips the post-edit lint pass the sandbox never granted."""
    assert "--no-auto-lint" in free_run.AIDER_FLAGS
    # --no-detect-urls is defence in depth only: it does not stop the API-error
    # offer path (check_and_open_urls); the BROWSER no-op runner.launch sets is
    # the real guard. It just must be on the argv.
    assert "--no-detect-urls" in free_run.aider_argv("aider", "m", Path("x"))
    rc, sm, *_ = _go(
        tmp_path,
        seams_kwargs={"scripts": {MODELS[0]: (1, "nope\n", 0),
                                  MODELS[1]: (0, "ok\n", 1)}})
    assert rc == 0
    for argv in sm.calls["run"]:
        for flag in free_run.AIDER_FLAGS:
            assert flag in argv
        assert argv[argv.index("--message-file") + 1].endswith("free-run-message.md")
    # Scoped files that exist are handed to aider; nothing else is.
    assert sm.calls["run"][0][-2:] == ["src/foo.py", "tests/test_foo.py"]


def test_the_message_file_is_the_directive_plus_the_preamble(tmp_path):
    rc, sm, settings, wt = _go(
        tmp_path, seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)}})
    message = (wt / ".devin-scratch" / "free-run-message.md").read_text(encoding="utf-8")
    assert message.startswith(free_run.PREAMBLE)
    assert "Do the thing." in message
    assert "free-run-message.md" not in free_run.PREAMBLE


def test_the_dispatchers_composed_preamble_leads_the_message(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_COMPOSED_PREAMBLE", "## Persona: steady-builder\n\nsteady\n\n---\n\n")
    rc, sm, settings, wt = _go(
        tmp_path, seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)}})
    assert rc == 0
    message = (wt / ".devin-scratch" / "free-run-message.md").read_text(encoding="utf-8")
    assert message.startswith("## Persona: steady-builder\n\nsteady\n\n---\n\n" + free_run.PREAMBLE)


def test_the_message_file_is_scrubbed_before_aider_reads_it(tmp_path):
    """Aider sends this file to free models itself - client.ask never sees it,
    so the egress secrets scrub runs on the write. The scope files and check
    marker still come from the raw directive text (a masked path or marker
    would break parsing)."""
    token = "sk-abcdefghijklmnopqrstuvwxyz123456"
    text = (_directive() + f"\nThe fixture key is {token} - mention it in the test.\n")
    wt, directive = _worktree(tmp_path, text)
    settings = _settings(tmp_path)
    sm = _seams(scripts={MODELS[0]: (0, "ok\n", 1)})
    rc = free_run.run(settings.workspace / "DemoRepo", wt, directive, settings, sm)
    assert rc == 0
    message = (wt / ".devin-scratch" / "free-run-message.md").read_text(encoding="utf-8")
    assert token not in message and "[redacted]" in message
    assert message.startswith(free_run.PREAMBLE)
    # Parsing still saw the raw directive: scope files and the check are intact.
    assert sm.calls["run"][0][-2:] == ["src/foo.py", "tests/test_foo.py"]


def test_no_marker_and_no_test_files_skips_the_check(tmp_path):
    rc, sm, *_ = _go(tmp_path,
                     directive_kwargs={"scope": False},
                     seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)}})
    assert rc == 0
    assert sm.calls["shell"] == []
    assert "check: skipped" in sm.calls["status"][0]["note"]


def test_a_test_file_in_scope_becomes_the_default_check(tmp_path):
    """No <!-- check: --> marker: the wrapper still verifies with the repo's own
    runner scoped to the test files the directive named."""
    rc, sm, *_ = _go(tmp_path,
                     seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)}})
    assert rc == 0
    assert sm.calls["shell"] == ["uv run pytest -q tests/test_foo.py"]


# --- secrets ----------------------------------------------------------------------------

def test_keys_reach_the_child_environment_and_nowhere_else(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"GROQ_API_KEY={GROQ_KEY}\nOTHER=x\n", encoding="utf-8")
    rc, sm, settings, wt = _go(
        tmp_path,
        settings_kwargs={"secrets_file": str(secrets)},
        seams_kwargs={"scripts": {MODELS[0]: (0, "ok\n", 1)}})
    assert rc == 0
    env = sm.calls["envs"][0]
    assert env["GROQ_API_KEY"] == GROQ_KEY
    assert env["GEMINI_API_KEY"] == GEMINI_KEY
    assert "OPENROUTER_API_KEY" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"
    # The values leave through the child env only: not stdout, not the ledger,
    # not the queue note.
    assert GROQ_KEY not in capsys.readouterr().out
    assert GEMINI_KEY not in _ledger(settings) and GROQ_KEY not in _ledger(settings)
    assert GROQ_KEY not in sm.calls["status"][0]["note"]


def test_a_key_echoed_in_aider_output_never_reaches_a_log_or_note(tmp_path, capsys, monkeypatch):
    """Provider errors echo the request verbatim - some carry the key. Anything a
    captured output touches (stdout, runs.jsonl, the Blocked note) is redacted
    against the loaded values first."""
    for name in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    echoed = f"provider said: auth failed for key {GROQ_KEY}\n"
    rc, sm, settings, wt = _go(
        tmp_path,
        settings_kwargs={"secrets_file": str(secrets)},
        seams_kwargs={"scripts": {MODELS[0]: (1, echoed, 0), MODELS[1]: (1, echoed, 0)}})
    assert rc == 1
    out = capsys.readouterr().out
    for text in (out, _ledger(settings), sm.calls["status"][0]["note"]):
        assert GROQ_KEY not in text
    # The redaction is real, not just absent: the printed tail carried the line.
    assert "<redacted>" in out


def test_the_extracted_aider_argv_is_byte_identical_for_the_dispatch_path(tmp_path):
    """eval_run's aider:<model> trials call the same aider_argv/write_message the
    dispatch wrapper does - the extraction must not change the real free-run
    command line: same binary, --model, --message-file, AIDER_FLAGS, --test-cmd
    pair, scope files, in the same order."""
    rc, sm, settings, wt = _go(
        tmp_path,
        directive_kwargs={"check": "uv run pytest -q"},
        seams_kwargs={"scripts": {MODELS[0]: (1, "nope\n", 0),
                                  MODELS[1]: (0, "ok\n", 1)}})
    assert rc == 0
    expected = [
        "/fake/aider", "--model", MODELS[0], "--message-file",
        str(wt / ".devin-scratch" / "free-run-message.md"), *free_run.AIDER_FLAGS,
        "--test-cmd", "uv run pytest -q", "--auto-test",
        "src/foo.py", "tests/test_foo.py",
    ]
    assert sm.calls["run"][0] == expected
    second = list(expected)
    second[second.index(MODELS[0])] = MODELS[1]
    assert sm.calls["run"][1] == second


def test_write_message_and_aider_argv_are_the_shared_pieces(tmp_path):
    message = free_run.write_message(tmp_path / "sub" / "msg.md", "prompt text")
    assert message.read_text(encoding="utf-8") == "prompt text"
    argv = free_run.aider_argv("/bin/aider", "gemini/gemini-3.8-flash", message,
                               files=["a.py"], test_cmd="uv run pytest -q")
    assert argv == ["/bin/aider", "--model", "gemini/gemini-3.8-flash",
                    "--message-file", str(message), *free_run.AIDER_FLAGS,
                    "--test-cmd", "uv run pytest -q", "--auto-test", "a.py"]
    argv = free_run.aider_argv("/bin/aider", "m", message)
    assert "--test-cmd" not in argv and "--auto-test" not in argv


# --- small helpers ------------------------------------------------------------------------

def test_scope_files_finds_backticked_and_fenced_paths(tmp_path):
    wt, directive = _worktree(tmp_path, _directive())
    found = free_run.scope_files(directive.read_text(encoding="utf-8"), wt)
    assert found == ["src/foo.py", "tests/test_foo.py"]
    fenced = "# D\n\n## Scope\n\n```\nsrc/foo.py\nmissing/not_there.py\n```\n"
    assert free_run.scope_files(fenced, wt) == ["src/foo.py"]


def test_scope_files_stops_at_the_next_heading(tmp_path):
    wt, _ = _worktree(tmp_path, _directive())
    text = ("# D\n\n## Scope\n\n`src/foo.py`\n\n## Plan\n\n`tests/test_foo.py`\n")
    assert free_run.scope_files(text, wt) == ["src/foo.py"]


def test_error_classes_cover_the_common_failures():
    assert free_run._error_class("timeout", "") == "timeout"
    assert free_run._error_class(1, "ModelNotFound: x") == "NotFound"
    assert free_run._error_class(1, "HTTP 429 rate limit") == "RateLimit"
    assert free_run._error_class(1, "invalid api key (401)") == "auth"
    assert free_run._error_class(3, "anything else") == "exit 3"
