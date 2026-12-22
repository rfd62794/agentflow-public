import json
import sys
from datetime import datetime
from types import SimpleNamespace
from pathlib import Path

import pytest

from agentflow_loop import act, deps as deps_mod, headless as fallback
from directive_queue_mcp import config as qconfig

NOW = datetime(2026, 9, 19, 10, 0)



class _Ledger:
    """Stands in for a UsageLedger; `reported` collects what record() received."""
    def __init__(self, reported=None):
        self.reported = [] if reported is None else reported

    def record(self, rec):
        self.reported.append(rec)
        return True

def trig(kind, **kw):
    base = {"id": f"20260919-100000-{kind}-abcd1234", "kind": kind, "repo": "R", "file": "Phase_1.md",
            "path": "C:/GitHub/R/docs/directives/Phase_1.md", "branch": "directive/r-phase-1", "sha": "abc123",
            "workdir": "C:/GitHub/R", "question": "What is up?"}
    base.update(kw)
    return base


def test_prompts_single_line_with_contract():
    for kind in ("review", "exited", "triage", "memory", "question"):
        p = fallback.build_prompt(trig(kind))
        assert "\n" not in p and "fenced json" in p and "Do not modify any files" in p
    assert "directive/r-phase-1" in fallback.build_prompt(trig("review"))
    assert "What is up?" in fallback.build_prompt(trig("question"))


def test_question_channel_defaults_to_telegram_and_is_overridable():
    # A Telegram trigger never sets `channel` - this must stay byte-identical to the prompt
    # every existing Telegram trigger has always gotten, or a day of question triggers changes
    # behavior with no trigger-side change at all.
    telegram_prompt = fallback.build_prompt(trig("question"))
    assert "Robert asked, via Tobor on Telegram: What is up?" in telegram_prompt

    slack_prompt = fallback.build_prompt(trig("question", channel="Slack (#agentflow)"))
    assert "Robert asked, via Slack (#agentflow): What is up?" in slack_prompt
    assert "Tobor on Telegram" not in slack_prompt


def test_command_and_mcp_config(tmp_path):
    mcp = fallback.write_mcp_config(tmp_path / "m.json", Path("C:/Q"), Path("C:/GitHub"), "http://127.0.0.1:8007/sse")
    servers = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["directive-queue"]["env"]["DQ_ACTOR"] == "claude-heartbeat"
    assert servers["rfd-memory"] == {"type": "sse", "url": "http://127.0.0.1:8007/sse"}
    cmd = fallback.build_command("claude", "do it", mcp, "sonnet")
    assert cmd[:3] == ["claude", "-p", "do it"] and cmd[cmd.index("--model") + 1] == "sonnet"
    assert "--strict-mcp-config" in cmd and "Bash(git diff *)" in cmd
    assert not any("approve" in t or "mark_done" in t or "forget" in t for t in fallback.ALLOWED_TOOLS)


def test_mcp_config_registers_http_and_sse_entries_when_both_urls_set(tmp_path):
    """MCP_Compat_1: with memory_mcp set, `rfd-memory` is Streamable HTTP and the
    SSE entry survives beside it as `rfd-memory-sse`."""
    mcp = fallback.write_mcp_config(
        tmp_path / "m.json", Path("C:/Q"), Path("C:/GitHub"),
        "http://127.0.0.1:8007/sse", memory_mcp="http://127.0.0.1:8007/mcp")
    servers = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["rfd-memory"] == {"type": "http", "url": "http://127.0.0.1:8007/mcp"}
    assert servers["rfd-memory-sse"] == {"type": "sse", "url": "http://127.0.0.1:8007/sse"}


def test_mcp_config_keeps_single_sse_entry_when_memory_mcp_is_empty(tmp_path):
    """Without memory_mcp the written config is byte-equivalent to before: one
    `rfd-memory` SSE entry, no `rfd-memory-sse`."""
    mcp = fallback.write_mcp_config(
        tmp_path / "m.json", Path("C:/Q"), Path("C:/GitHub"),
        "http://127.0.0.1:8007/sse", memory_mcp="")
    servers = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["rfd-memory"] == {"type": "sse", "url": "http://127.0.0.1:8007/sse"}
    assert "rfd-memory-sse" not in servers


def test_mcp_config_registers_http_alone_without_sse(tmp_path):
    """An install whose config names only the /mcp URL still gets an rfd-memory entry."""
    mcp = fallback.write_mcp_config(
        tmp_path / "m.json", Path("C:/Q"), Path("C:/GitHub"),
        "", memory_mcp="http://127.0.0.1:8007/mcp")
    servers = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["rfd-memory"] == {"type": "http", "url": "http://127.0.0.1:8007/mcp"}
    assert "rfd-memory-sse" not in servers


def test_parse_result_takes_last_json_block():
    text = 'x\n```json\n{"summary": "first"}\n```\nmore\n```json\n{"summary": "last", "verdict": "ok"}\n```\n'
    assert fallback.parse_result(text) == {"summary": "last", "verdict": "ok"}
    assert fallback.parse_result("no json here") is None
    assert fallback.parse_result("```json\n{broken\n```") is None
    assert fallback.parse_result('```json\n{"verdict": "no summary"}\n```') is None
    # Test nested code fences in details_md
    nested = '```json\n{"summary": "ok", "details_md": "code: ```python\\nprint(1)\\n```"}\n```'
    assert fallback.parse_result(nested) == {"summary": "ok", "details_md": "code: ```python\nprint(1)\n```"}


def calls():
    notes, statuses = [], []
    return notes, statuses, (lambda text, urgent=False: notes.append((text, urgent))), \
        (lambda *a, **k: statuses.append((a, k)) or {"status": a[2]})


def test_apply_review_writes_note(tmp_path):
    notes, statuses, n, s = calls()
    res = {"summary": "looks good", "verdict": "looks good", "details_md": "All fine."}
    assert act.apply(trig("review"), res, "", NOW, reviews=tmp_path, notify_fn=n, set_status=s) == "ok"
    note = (tmp_path / "R--Phase_1.md").read_text(encoding="utf-8")
    assert "directive/r-phase-1" in note and "All fine." in note
    assert notes == [("Claude — looks good\nno action needed", False)] and statuses == []
    # Test safe filenames with path traversal characters
    evil_trig = trig("review", repo="../evil", file="test/file.md", id="20260919-100000-review-evil123")
    notes.clear()
    statuses.clear()
    act.apply(evil_trig, res, "", NOW, reviews=tmp_path, notify_fn=n, set_status=s)
    note_path = list(tmp_path.glob("*evil*.md"))[0]
    assert note_path.parent == tmp_path  # File is inside the reviews dir, not escaped


def test_review_verdict_prompt_and_result_round_trip(tmp_path):
    """The review-step's prompt is the structured-verdict contract (§3.1), and
    the `review` object the contract adds round-trips: parse_result keeps
    unknown top-level keys, which is what act.apply's review-verdict branch
    reads."""
    p = fallback.build_prompt(trig("review-verdict", sha="abc123def", base_branch="main",
                                   integrity="removed tests in t.py: test_a"))
    assert "\n" not in p and "fenced json" in p
    assert "MERGE_WITH_NITS" in p and "removed_tests" in p
    assert "abc123def" in p and "removed tests in t.py: test_a" in p
    text = ('reasoning\n```json\n{"summary": "x", "verdict": "NEEDS_CHANGES", '
            '"details_md": "d", "review": {"verdict": "NEEDS_CHANGES", '
            '"findings": [{"file": "f.py", "line": 2, "scenario": "boom"}], '
            '"removed_tests": []}}\n```')
    parsed = fallback.parse_result(text)
    assert parsed["review"]["verdict"] == "NEEDS_CHANGES"
    assert parsed["review"]["findings"][0]["file"] == "f.py"


def test_apply_review_verdict_writes_the_note_and_ignores_the_models_status_change(tmp_path):
    """§3.3: the verdict goes to <repo>--<file>@<sha7>.md, the normalized
    review object lands on the trigger for review_step to save, and the
    model's free-form status_change is never executed - the send-back is
    review_step's call."""
    notes, statuses, n, s = calls()
    t = trig("review-verdict", sha="abc123def456")
    res = {"summary": "one defect", "verdict": "NEEDS_CHANGES", "details_md": "Guard missing.",
           "review": {"verdict": "NEEDS_CHANGES",
                      "findings": [{"file": "lib.py", "line": 3, "scenario": "flag unchecked"}],
                      "removed_tests": []},
           "status_change": {"status": "Blocked", "note": "the model tried to move the row"}}
    assert act.apply(t, res, "", NOW, reviews=tmp_path, notify_fn=n, set_status=s) == "ok"
    note = (tmp_path / "R--Phase_1@abc123d.md").read_text(encoding="utf-8")
    assert "Verdict: NEEDS_CHANGES" in note and "verify lane" in note
    assert t["_review"]["verdict"] == "NEEDS_CHANGES"
    assert statuses == []                                     # its status_change ran nothing


def test_apply_review_verdict_without_a_review_object_fails_closed(tmp_path):
    """A missing or malformed review object is never a MERGE: the verdict is
    normalized to NEEDS_CHANGES with the structured-verdict finding."""
    notes, statuses, n, s = calls()
    for res in ({"summary": "ok"},
                {"summary": "ok", "review": "MERGE"},
                {"summary": "ok", "review": {"verdict": "YEP"}}):
        t = trig("review-verdict")
        act.apply(t, res, "", NOW, reviews=tmp_path, notify_fn=n, set_status=s)
        assert t["_review"]["verdict"] == "NEEDS_CHANGES"
        assert t["_review"]["findings"][0]["scenario"] == \
            "reviewer returned no structured verdict"
    assert statuses == []


def test_apply_exited_and_triage_set_status(tmp_path):
    notes, statuses, n, s = calls()
    act.apply(trig("exited"), {"summary": "refused cmd", "status_change": {"status": "Blocked", "note": "refused cmd"}},
              "", NOW, reviews=tmp_path, notify_fn=n, set_status=s)
    act.apply(trig("triage"), {"summary": "give to devin",
              "status_change": {"status": "Queued", "assigned_to": "devin", "note": "small code task"}},
              "", NOW, reviews=tmp_path, notify_fn=n, set_status=s)
    assert statuses[0][0] == ("R", "Phase_1.md", "Blocked", "In progress")
    assert statuses[1][0] == ("R", "Phase_1.md", "Queued", None)
    assert statuses[1][1]["assigned_to"] == "devin" and statuses[1][1]["note"].startswith("suggested by heartbeat")


def test_apply_question_is_urgent_and_unparsed_is_saved(tmp_path):
    notes, statuses, n, s = calls()
    act.apply(trig("question"), {"summary": "short", "details_md": "The answer."}, "", NOW,
              reviews=tmp_path, notify_fn=n, set_status=s)
    assert notes[-1] == ("Claude — re: What is up?\nThe answer.", True)
    assert act.apply(trig("review"), None, "garbage", NOW, reviews=tmp_path, notify_fn=n, set_status=s) == "unparsed"
    assert list(tmp_path.glob("unparsed-*.md"))


# --- auth + failure-reason regression tests (2026-09-20) -------------------------
# Every headless run on 2026-09-20 died with "Credit balance is too low": the
# User-scope ANTHROPIC_API_KEY was inherited by `claude -p`, so it authenticated
# against a zero-credit API account instead of Robert's Max login. All 11 failures
# were logged as the single word "unparsed", which is why it went a day unnoticed.

REAL_AUTH_FAILURE = (
    "Credit balance is too low\n"
    "Ignoring 8 permissions.allow entries from .claude/settings.local.json: this workspace has not been trusted.\n"
    "\u26a0 claude.ai connectors are disabled because ANTHROPIC_API_KEY or another auth source is set and takes "
    "precedence over your claude.ai login \u00b7 Unset it to load your organization's connectors\n"
)


def test_child_env_drops_anthropic_api_key_but_keeps_the_rest():
    env = fallback.child_env({"ANTHROPIC_API_KEY": "sk-x", "ANTHROPIC_AUTH_TOKEN": "t", "PATH": "/usr/bin"})
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["PATH"] == "/usr/bin"


def test_run_does_not_leak_the_api_key_to_the_claude_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-reach-the-child")
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return SimpleNamespace(stdout='```json\n{"summary": "ok"}\n```', stderr="", returncode=0)

    monkeypatch.setattr(fallback.subprocess, "run", fake_run)
    parsed, _ = fallback.run("claude", "p", tmp_path / "m.json", "sonnet", tmp_path, 60)
    assert parsed == {"summary": "ok"}
    assert "ANTHROPIC_API_KEY" not in seen["env"], "the child env still carries the key"


def test_failure_reason_names_the_cause_instead_of_just_unparsed():
    assert fallback.failure_reason(REAL_AUTH_FAILURE) == "auth"
    assert fallback.failure_reason("timed out after 600s") == "timeout"
    assert fallback.failure_reason("could not start claude: [WinError 2]") == "cli-missing"
    assert fallback.failure_reason("rambling prose with no json block") == "unparsed"
    assert fallback.failure_reason("") == "unparsed"


def test_apply_reports_an_auth_failure_as_auth_not_unparsed(tmp_path):
    notes, _statuses, n, s = calls()
    outcome = act.apply(trig("review"), None, REAL_AUTH_FAILURE, NOW,
                        reviews=tmp_path, notify_fn=n, set_status=s)
    assert outcome == "auth"
    assert "auth" in notes[-1][0]
    assert list(tmp_path.glob("unparsed-*.md")), "the raw output must still be saved for diagnosis"


# --- reporting reviews into the shared ledger (2026-09-20) -----------------------------
# Reviews were invisible to OpenClaw's budget: it counts requests by parsing its own gateway
# log, which never sees a `claude -p`. Switching to --output-format json is what makes the
# cost knowable at all - the envelope carries total_cost_usd and a full token breakdown.


def test_command_asks_for_the_json_envelope():
    cmd = fallback.build_command("claude", "do it", Path("m.json"), "sonnet")
    assert cmd[cmd.index("--output-format") + 1] == "json"


def test_run_finds_the_contract_inside_the_envelope(tmp_path, monkeypatch):
    envelope = json.dumps({
        "result": 'Looks fine.\n```json\n{"summary": "ok", "verdict": "looks good"}\n```',
        "session_id": "s1", "total_cost_usd": 0.02,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "modelUsage": {"claude-sonnet-5": {"costUSD": 0.02}},
    })
    monkeypatch.setattr(fallback.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout=envelope, stderr="", returncode=0))
    reported = []
    parsed, _raw = fallback.run("claude", "p", tmp_path / "m.json", "sonnet", tmp_path, 60,
                                task="review:R/One.md", ledger=_Ledger(reported))
    assert parsed == {"summary": "ok", "verdict": "looks good"}
    assert reported and reported[0]["task"] == "review:R/One.md"
    assert reported[0]["cost_usd"] == 0.02


def test_run_still_reads_a_plain_text_failure(tmp_path, monkeypatch):
    # A hard failure (bad auth, missing CLI) prints plain text, not an envelope. The raw text
    # must still reach failure_reason, or the auth bug of 2026-09-20 becomes invisible again.
    monkeypatch.setattr(fallback.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout="Credit balance is too low",
                                                          stderr="", returncode=1))
    parsed, raw = fallback.run("claude", "p", tmp_path / "m.json", "sonnet", tmp_path, 60, task="t",
                               ledger=_Ledger())
    assert parsed is None
    assert fallback.failure_reason(raw) == "auth"


def test_run_does_not_report_a_call_that_never_happened(tmp_path, monkeypatch):
    # A timeout or a missing CLI produced no model call, so recording usage would inflate the
    # ledger with traffic that was never sent.
    def boom(cmd, **kw):
        raise OSError("no claude here")

    monkeypatch.setattr(fallback.subprocess, "run", boom)
    reported = []
    parsed, raw = fallback.run("claude", "p", tmp_path / "m.json", "sonnet", tmp_path, 60, task="t",
                               ledger=_Ledger(reported))
    assert parsed is None and "could not start" in raw
    assert reported == []


def test_run_resolves_the_cli_through_which_before_launching(tmp_path, monkeypatch):
    # Every Tower B tick failed "cli-missing" (2026-09-21): subprocess.run(["claude", ...])
    # raises WinError 2 for a bare name under a scheduled task's environment, even though the
    # same bare name resolves fine in an interactive shell and shutil.which finds it under the
    # task's actual (persisted, non-profile) PATH. Without resolution first, run() would report
    # every scheduled tick as cli-missing regardless of whether claude is actually installed.
    monkeypatch.setattr(fallback.shutil, "which", lambda name: r"C:\resolved\claude.CMD" if name == "claude" else None)
    seen_cmd = []

    def fake_run(cmd, **kw):
        seen_cmd.append(cmd)
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(fallback.subprocess, "run", fake_run)
    fallback.run("claude", "p", tmp_path / "m.json", "sonnet", tmp_path, 60, task="t", ledger=_Ledger())
    assert seen_cmd[0][0] == r"C:\resolved\claude.CMD"


# --- context caps + session registration (Context_Subagent_Caps_Directive) --------


def test_build_command_devin_uses_the_readonly_permission_mode(tmp_path):
    """Devin_All_Pipeline_Roles: `devin -p` gets --permission-mode auto (read-only
    tools auto-approve; anything write-shaped or unlisted needs a confirmation a
    headless run cannot give). mcp_path carries the run's scoped devin config."""
    cfg = tmp_path / "run.devin.json"
    cmd = fallback.build_command("devin", "do it", cfg, "swe-2-high", harness="devin")
    assert cmd[:3] == ["devin", "-p", "do it"]
    assert cmd[cmd.index("--permission-mode") + 1] == "auto"
    assert cmd[cmd.index("--respect-workspace-trust") + 1] == "false"
    assert cmd[cmd.index("--config") + 1] == str(cfg)
    assert cmd[cmd.index("--model") + 1] == "swe-2-high"
    for flag in ("--output-format", "--allowedTools", "--mcp-config", "--max-turns"):
        assert flag not in cmd
    # even with a cap offered, a devin command takes no claude flag
    cmd = fallback.build_command("devin", "do it", cfg, "swe-2-high",
                                 max_turns=12, harness="devin")
    assert "--max-turns" not in cmd


def test_deps_run_headless_devin_selects_the_readonly_devin_config(tmp_path, monkeypatch):
    """Devin_All_Pipeline_Roles: harness=devin routes run_headless through
    `devin -p` under the read-only role config - never the claude mcp config -
    and the model becomes the install's cheap devin lane, not trig's claude slug."""
    calls = {}
    sd = tmp_path / "sd"
    settings = SimpleNamespace(
        name="t", workspace=tmp_path, state_dir=sd, log_file=sd / "agentflow.log",
        memory_sse="", memory_mcp="", source=tmp_path / "agentflow.toml",
        claude_cli="claude", devin_cli="devinexe", budget=None,
        context=SimpleNamespace(smart_size=False))
    def fake_devin_cfg(path, **kw):
        calls["cfg"] = {"path": path, **kw}
        return path
    monkeypatch.setattr(deps_mod.runner, "write_devin_config", fake_devin_cfg)
    monkeypatch.setattr(
        fallback, "write_mcp_config",
        lambda *a, **kw: pytest.fail("devin harness must not write a claude mcp config"))
    monkeypatch.setattr(deps_mod.queue_config, "cheap_model", lambda env=None: "swe-2-high")
    monkeypatch.setattr(deps_mod.queue_config, "default_model", lambda env=None: "swe-2-high")
    from agentflow_loop import context as loop_context
    monkeypatch.setattr(loop_context, "subagent_turns", lambda *a, **kw: None)
    monkeypatch.setattr(deps_mod.accounts, "child_env", lambda s: {})
    monkeypatch.setattr(deps_mod.ids, "current",
                        lambda env, actor=None, work_id=None: SimpleNamespace(id="p"))
    monkeypatch.setattr(deps_mod.ids, "child_env", lambda *a, **kw: {})

    def fake_run(cli, prompt, conn, model, cwd, timeout, **kw):
        calls["run"] = dict(cli=cli, conn=conn, model=model, cwd=cwd, **kw)
        return {"summary": "verdict"}, "raw"
    monkeypatch.setattr(fallback, "run", fake_run)

    deps = deps_mod.default(settings, _Ledger())
    result, raw = deps.run_headless(trig("review-verdict", harness="devin", model="sonnet"))

    assert result == {"summary": "verdict"}
    cfg_call = calls["cfg"]
    assert cfg_call["path"] == sd / "agentflow-devin-review.json"
    assert cfg_call["rules"] == (qconfig.READONLY_ALLOW_RULES,
                               qconfig.DEVIN_DENY_RULES + qconfig.READONLY_EXTRA_DENY_RULES)
    assert cfg_call.get("worktree") is None and cfg_call.get("branch") is None
    run_call = calls["run"]
    assert run_call["cli"] == "devinexe"
    assert run_call["conn"] == cfg_call["path"]
    assert run_call["model"] == "swe-2-high"
    assert run_call["harness"] == "devin"


def test_build_command_adds_max_turns_for_a_claude_cli_only(tmp_path):
    mcp = tmp_path / "m.json"
    cmd = fallback.build_command("claude", "do it", mcp, "sonnet", max_turns=12)
    assert cmd[cmd.index("--max-turns") + 1] == "12"
    assert "--max-turns" not in fallback.build_command("claude", "do it", mcp, "sonnet")
    # a non-claude launcher takes no claude flag - the cap is reported, not passed
    assert "--max-turns" not in fallback.build_command("aider", "do it", mcp, "sonnet",
                                                       max_turns=12)


def test_run_reports_the_cap_for_a_non_claude_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(fallback.shutil, "which",
                        lambda name: r"C:\tools\aider.exe" if name == "aider" else None)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(fallback.subprocess, "run", fake_run)
    _parsed, raw = fallback.run("aider", "p", tmp_path / "m.json", "sonnet", tmp_path, 60,
                                max_turns=12)
    assert "--max-turns" not in seen["cmd"]
    assert "context cap 12 turns reported only" in raw


def test_run_hands_the_envelope_to_on_envelope(tmp_path, monkeypatch):
    envelope = json.dumps({"result": 'x\n```json\n{"summary": "ok"}\n```',
                           "session_id": "sess-1", "total_cost_usd": 0})
    monkeypatch.setattr(fallback.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout=envelope, stderr="", returncode=0))
    seen = []
    parsed, _raw = fallback.run("claude", "p", tmp_path / "m.json", "sonnet", tmp_path, 60,
                                on_envelope=seen.append)
    assert parsed == {"summary": "ok"} and seen[0]["session_id"] == "sess-1"


def test_register_session_links_the_transcript_to_its_parent(tmp_path):
    from directive_queue_mcp import ids
    parent = ids.Agent(id="01JAAAAAAAAAAAAAAAAAAAAAAA", work_id="r-phase-1",
                       actor="agentflow-tick")
    fallback.register_session(tmp_path, {"session_id": "sess-1"}, parent=parent,
                              kind="review", model="sonnet", install="laptop")
    rec = ids.registry(tmp_path)["sess-1"]
    assert rec["parent_id"] == parent.id and rec["work_id"] == "r-phase-1"
    assert rec["kind"] == "review" and rec["model"] == "sonnet"
    # no session id, no record - a run without an envelope registers nothing
    fallback.register_session(tmp_path, {"result": "x"}, parent=parent, kind="review")
    assert list(ids.registry(tmp_path)) == ["sess-1"]


def _deps_settings(tmp_path, **kw):
    from agentflow_loop.config import Context
    sd, ws = tmp_path / "state", tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    base = dict(state_dir=sd, workspace=ws, source=tmp_path / "agentflow.toml",
                memory_sse="", memory_mcp="", claude_cli="claude", name="test-install",
                context=Context(), log_file=sd / "agentflow.log", budget=None,
                claude=SimpleNamespace(auth_method="subscription", api_key_env=""))
    base.update(kw)
    return SimpleNamespace(**base)


def test_run_headless_caps_turns_and_registers_the_child_session(tmp_path, monkeypatch):
    """deps.run_headless: --max-turns from [context] subagent_max reaches headless.run,
    the child env carries the tick's identity, and the transcript's session id lands
    in agents.jsonl against that parent with the directive slug as its work_id."""
    from agentflow_loop import deps as deps_mod
    from agentflow_loop.config import Context
    from directive_queue_mcp import ids
    for var in (ids.ENV_ID, ids.ENV_PARENT, ids.ENV_WORK, ids.ENV_ACTOR):
        monkeypatch.delenv(var, raising=False)
    st = _deps_settings(tmp_path, context=Context(subagent_max=60000))
    seen = {}

    def fake_run(cli, prompt, mcp, model, cwd, timeout, task=None, *, ledger=None,
                 env=None, max_turns=None, on_envelope=None, harness="claude"):
        seen.update(env=env, max_turns=max_turns)
        if on_envelope:
            on_envelope({"session_id": "sess-1",
                         "result": '```json\n{"summary": "ok"}\n```'})
        return {"summary": "ok"}, "raw"

    monkeypatch.setattr(fallback, "run", fake_run)
    result, _raw = deps_mod.default(st, _Ledger()).run_headless(trig("review"))
    assert result == {"summary": "ok"}
    assert seen["max_turns"] == 12                               # 60000 // 5000
    env = seen["env"]
    assert env[ids.ENV_ID] and env[ids.ENV_ID] != env[ids.ENV_PARENT]
    rec = ids.registry(st.state_dir)["sess-1"]
    assert rec["parent_id"] == env[ids.ENV_PARENT]
    assert rec["work_id"] == "r-phase-1"                         # R/Phase_1.md's slug
    assert rec["kind"] == "review" and rec["model"] == "sonnet"


def test_run_headless_smart_size_tightens_the_cap_and_reports_it(tmp_path, monkeypatch):
    """[context] smart_size: the ledger's p50 x1.5 for (model, step kind) - here
    (claude-sonnet-4, review) via spawn records - tightens the configured cap,
    and the decision lands in the tick's log before the run launches."""
    from agentflow_loop import deps as deps_mod
    from agentflow_loop.config import Context
    from directive_queue_mcp import ids
    for var in (ids.ENV_ID, ids.ENV_PARENT, ids.ENV_WORK, ids.ENV_ACTOR):
        monkeypatch.delenv(var, raising=False)
    st = _deps_settings(tmp_path, context=Context(subagent_max=60000, smart_size=True))
    sd = st.state_dir
    sd.mkdir(parents=True, exist_ok=True)
    # three measured (claude-sonnet-4, review) turns -> p50 32000 x1.5 = 48000 -> 9 turns
    (sd / "budget.json").write_text(json.dumps({"v": 4, "context": {
        "s1": {"project": "p", "turns": [
            {"ts": "t", "model": "claude-sonnet-4", "context": c, "output": 0,
             "kind": "dispatched"} for c in (30000, 32000, 34000)]}}}), encoding="utf-8")
    ids.record_spawn(sd, ids.Agent(id="s1"), kind="review", model="claude-sonnet-4")
    seen = {}
    monkeypatch.setattr(
        fallback, "run",
        lambda *a, **kw: seen.update(kw) or ({"summary": "ok"}, "raw"))
    deps_mod.default(st, _Ledger()).run_headless(trig("review"))
    assert seen["max_turns"] == 9                                # 48000 // 5000
    assert "smart size: (sonnet, review) ledger ceiling 48000" in \
        st.log_file.read_text(encoding="utf-8")
