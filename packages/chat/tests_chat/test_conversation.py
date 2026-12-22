"""The conversational path: one resumed Claude Code session per chat.

Deliberately separate from the review path. A review must read its diff cold every time -
a review that remembered the chat could be talked into a verdict - so only this path
resumes, and it carries no JSON contract because its output is prose for a human.
"""

import json
import os
from types import SimpleNamespace

from agentflow_chat import conversation as converse


def test_first_turn_has_no_resume_flag():
    cmd = converse.build_command("claude", "hello", "sonnet", None)
    assert "--resume" not in cmd
    assert cmd[:3] == ["claude", "-p", "hello"]
    assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json"


def test_later_turns_resume_the_stored_session():
    cmd = converse.build_command("claude", "and then?", "sonnet", "abc-123")
    assert cmd[cmd.index("--resume") + 1] == "abc-123"


def test_parse_returns_the_answer_and_the_session_id():
    envelope = json.dumps({"result": "HALIBUT", "session_id": "b7b6b5e6", "is_error": False})
    assert converse.parse(envelope) == ("HALIBUT", "b7b6b5e6")


def test_parse_survives_log_lines_before_the_json():
    # The CLI prints warnings to stdout on some runs; the envelope is still the last object.
    noisy = 'Ignoring 8 permissions.allow entries\n{"result": "ok", "session_id": "s1"}'
    assert converse.parse(noisy) == ("ok", "s1")


def test_parse_is_none_when_there_is_no_envelope():
    assert converse.parse("total gibberish") is None
    assert converse.parse("") is None


def test_parse_reports_an_error_result_as_text_not_a_crash():
    envelope = json.dumps({"result": "Credit balance is too low", "session_id": "s1", "is_error": True})
    answer, session = converse.parse(envelope)
    assert "Credit balance" in answer and session == "s1"


def test_ask_drops_the_api_key_so_the_max_login_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-zero-credit")
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return SimpleNamespace(stdout=json.dumps({"result": "hi", "session_id": "s9"}),
                               stderr="", returncode=0)

    monkeypatch.setattr(converse.subprocess, "run", fake_run)
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    assert converse.ask("claude", "q", "sonnet", tmp_path, 60, None, env=env) == ("hi", "s9")
    assert seen["env"] == env


def test_ask_reports_a_timeout_as_an_answer_rather_than_raising(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise converse.subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr(converse.subprocess, "run", boom)
    answer, session = converse.ask("claude", "q", "sonnet", tmp_path, 60, "keep-me")
    assert "did not finish" in answer.lower()
    assert session == "keep-me", "a timeout must not lose the thread"


def test_ask_keeps_the_old_session_when_the_reply_is_unparseable(tmp_path, monkeypatch):
    monkeypatch.setattr(converse.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout="nonsense", stderr="", returncode=1))
    answer, session = converse.ask("claude", "q", "sonnet", tmp_path, 60, "keep-me")
    assert answer and session == "keep-me"


# --- forking the live session -----------------------------------------------------
# Proven 2026-09-20: `--resume <id> --fork-session` inherits a conversation completely (a
# fork recalled a string that existed only in the parent transcript) and returns a NEW id,
# so the chat thread can start from today's context and then diverge without contending
# for the parent's transcript. Opt-in only: the parent was 3.8 MB, and every turn re-sends it.


def test_fork_resumes_the_parent_and_asks_for_a_new_id():
    cmd = converse.build_command("claude", "hi", "sonnet", None, fork_from="parent-1")
    assert cmd[cmd.index("--resume") + 1] == "parent-1"
    assert "--fork-session" in cmd


def test_fork_wins_over_an_existing_thread_session():
    # /sync means "start again from the live conversation", so the stored id is discarded.
    cmd = converse.build_command("claude", "hi", "sonnet", "old-thread", fork_from="parent-1")
    assert cmd[cmd.index("--resume") + 1] == "parent-1"
    assert "old-thread" not in cmd


def test_a_normal_turn_never_forks():
    cmd = converse.build_command("claude", "hi", "sonnet", "thread-1")
    assert "--fork-session" not in cmd
    assert cmd[cmd.index("--resume") + 1] == "thread-1"


def test_live_session_is_the_most_recently_written_transcript(tmp_path):
    import os
    import time
    for name, age in (("old.jsonl", 3000), ("newest.jsonl", 10), ("middle.jsonl", 600)):
        f = tmp_path / name
        f.write_text("{}", encoding="utf-8")
        stamp = time.time() - age
        os.utime(f, (stamp, stamp))
    assert converse.live_session(tmp_path) == "newest"


def test_live_session_skips_the_bridges_own_thread(tmp_path):
    # Without this, /sync would fork the chat into itself.
    import os
    import time
    for name, age in (("bridge-thread.jsonl", 5), ("real.jsonl", 60)):
        f = tmp_path / name
        f.write_text("{}", encoding="utf-8")
        stamp = time.time() - age
        os.utime(f, (stamp, stamp))
    assert converse.live_session(tmp_path, exclude="bridge-thread") == "real"


def test_live_session_is_none_when_there_is_nothing_to_fork(tmp_path):
    assert converse.live_session(tmp_path) is None
    assert converse.live_session(tmp_path / "missing") is None


def test_a_conversational_turn_is_reported_to_the_ledger(tmp_path, monkeypatch):
    envelope = json.dumps({"result": "hi", "session_id": "s1", "total_cost_usd": 0.03,
                           "usage": {"input_tokens": 7, "output_tokens": 2},
                           "modelUsage": {"claude-sonnet-5": {"costUSD": 0.03}}})
    monkeypatch.setattr(converse.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout=envelope, stderr="", returncode=0))
    reported = []
    ledger = SimpleNamespace(record=lambda rec: reported.append(rec) or True)
    converse.ask("claude", "q", "sonnet", tmp_path, 60, None, task="converse:telegram",
                 ledger=ledger)
    assert reported and reported[0]["task"] == "converse:telegram"
    assert reported[0]["cost_usd"] == 0.03


def test_a_failed_turn_reports_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(converse.subprocess, "run",
                        lambda cmd, **kw: (_ for _ in ()).throw(OSError("no claude")))
    reported = []
    ledger = SimpleNamespace(record=lambda rec: reported.append(rec) or True)
    converse.ask("claude", "q", "sonnet", tmp_path, 60, None, task="converse:telegram",
                 ledger=ledger)
    assert reported == [], "no model call happened, so nothing should be recorded"


# --- acting, and the shared brief ---------------------------------------------------
# 2026-09-20: a chat turn reported "This session is non-interactive, so shell commands
# that need approval are refused" - git, python and pytest all refused - because this path
# passed no permission mode at all. Context and capability are separate holes; a thread
# that knows everything and can run nothing is still stuck. Robert's call, same authority
# as his own CLI session.


def test_a_turn_is_allowed_to_run_things():
    cmd = converse.build_command("claude", "run the tests", "sonnet", None)
    assert cmd[cmd.index("--permission-mode") + 1] == "auto"


def test_a_turn_passes_no_trust_flag_claude_rejects():
    # Claude CLI 2.1.278 fails the whole turn on `--respect-workspace-trust`
    # ("unknown option"); `-p` already skips the trust dialog. The flag is Devin's.
    cmd = converse.build_command("claude", "run the tests", "sonnet", None)
    assert "--respect-workspace-trust" not in cmd


def test_ask_prepends_the_shared_brief_to_the_question(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.setdefault("cmd", cmd)
        return SimpleNamespace(stdout=json.dumps({"result": "ok", "session_id": "s1"}),
                               stderr="", returncode=0)

    monkeypatch.setattr(converse.subprocess, "run", fake_run)
    converse.ask("claude", "so should I merge it?", "sonnet", tmp_path, 60, "t1",
                 brief="CONTEXT-FROM-THE-CLI")
    prompt = seen["cmd"][2]
    assert "CONTEXT-FROM-THE-CLI" in prompt
    assert prompt.index("CONTEXT-FROM-THE-CLI") < prompt.index("so should I merge it?")


def test_ask_sends_the_question_alone_when_there_is_no_brief(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.setdefault("cmd", cmd)
        return SimpleNamespace(stdout=json.dumps({"result": "ok", "session_id": "s1"}),
                               stderr="", returncode=0)

    monkeypatch.setattr(converse.subprocess, "run", fake_run)
    converse.ask("claude", "plain question", "sonnet", tmp_path, 60, "t1")
    assert seen["cmd"][2] == "plain question"


from agentflow_chat.conversation import Sessions


def test_sessions_are_kept_per_key(tmp_path):
    s = Sessions(tmp_path / "chat-sessions.json")
    s.set("telegram:1:", "sess-a")
    s.set("slack:C1:t9", "sess-b")
    again = Sessions(tmp_path / "chat-sessions.json")
    assert again.get("telegram:1:") == "sess-a" and again.get("slack:C1:t9") == "sess-b"
    again.set("telegram:1:", None)
    assert Sessions(tmp_path / "chat-sessions.json").get("telegram:1:") is None


def test_locks_are_per_key_and_go_stale(tmp_path):
    import os, time
    s = Sessions(tmp_path / "chat-sessions.json")
    s.hold("telegram:1:")
    assert s.busy("telegram:1:", 60) and not s.busy("slack:C1:", 60)
    lock = next((tmp_path / "chat-sessions-locks").iterdir())
    old = time.time() - 120
    os.utime(lock, (old, old))
    assert not s.busy("telegram:1:", 60)
    s.release("telegram:1:")
    assert not any((tmp_path / "chat-sessions-locks").iterdir())


def test_default_env_drops_the_api_key_and_venv(monkeypatch):
    # Devin noted the default path was untested: an ambient key once killed 11 of 12 runs.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("VIRTUAL_ENV", "v")
    env = converse._default_env()
    assert "ANTHROPIC_API_KEY" not in env and "VIRTUAL_ENV" not in env and "PATH" in env
