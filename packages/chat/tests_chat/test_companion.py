"""The Companion (Companion_Watch_Directive): the `ask` path inside `agentflow watch` -
configured models, a narrow tool allow-list, and a capped live-state snapshot per turn.
"""

import json
from types import SimpleNamespace

from agentflow_chat import companion, serve, services
from agentflow_chat import conversation as converse
from agentflow_chat.conversation import Sessions
from agentflow_chat.message import Message


def settings(tmp_path, chat=None):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(
        state_dir=tmp_path / "state", workspace=ws, brief_file=tmp_path / "brief.md",
        claude_cli="claude", ledger="agentflow_loop.ledger:LocalLedger",
        ledger_file=tmp_path / "ledger.jsonl", protected=frozenset(),
        claude=SimpleNamespace(auth_method="claude.ai", api_key_env=""),
        chat={} if chat is None else chat)


def fake_snap():
    run = SimpleNamespace(key="Repo/X.md", title="Some directive", agent="devin",
                          elapsed_s=150, state="alive", note="")
    dead = SimpleNamespace(key="Repo/Y.md", title="A dead one", agent="devin",
                           elapsed_s=900, state="dead", note="dead 15m")
    dec = SimpleNamespace(n=3, status="Review", title="Needs a merge", waiting_on=())
    feed = tuple(f"12:{i:02d} Something happened {i:02d}" for i in range(15))
    return SimpleNamespace(runs=(run, dead), decisions=(dec,), feed=feed)


# --- the model comes from [chat] config (§2.1) -----------------------------------------

def test_the_default_model_is_haiku_and_ask_plus_escalates_to_sonnet():
    assert companion.model_for({}, "what is blocked?") == ("haiku", "what is blocked?")
    assert companion.model_for(None, "ask+ think harder") == ("sonnet", "think harder")
    cfg = {"model": "opus", "escalate_model": "fable"}
    assert companion.model_for(cfg, "q") == ("opus", "q")
    assert companion.model_for(cfg, "ASK+ q") == ("fable", "q")


def test_serve_answer_uses_the_configured_models(tmp_path):
    s = settings(tmp_path)
    seen = []

    def fake_ask(cli, prompt, model, cwd, timeout, session_id, fork_from, **kw):
        seen.append((model, prompt))
        return "ok", "sess"

    job = tmp_path / "job.json"
    job.write_text(json.dumps({"channel": "cli", "chat_id": "x", "user": "u",
                               "text": "ask+ is the tower well?"}), encoding="utf-8")
    s.chat = {"model": "haiku-2", "escalate_model": "opus-9"}
    serve.answer(s, job, ask=fake_ask, collect=lambda st: fake_snap(),
                 beat=lambda: "beat-lines")
    model, prompt = seen[0]
    assert model == "opus-9" and "is the tower well?" in prompt


# --- the narrow permission profile (§2.2) ------------------------------------------------

def test_the_companion_command_carries_the_allow_list_and_no_auto_mode():
    cmd = converse.build_command("claude", "q", "haiku", None,
                                 allowed_tools=companion.ALLOWED_TOOLS,
                                 system=companion.SYSTEM)
    assert cmd[cmd.index("--allowedTools") + 1] == "Read"
    for tool in ("Bash(uv run agentflow nudge *)",
                 "Bash(uv run agentflow mailbox send *)",
                 "Bash(uv run agentflow followup add *)",
                 "mcp__directive-queue__get_directive_status"):
        assert tool in cmd
    assert "--permission-mode" not in cmd
    assert cmd[cmd.index("--append-system-prompt") + 1] == companion.SYSTEM


def test_the_allow_list_has_no_queue_writes_or_authority_verbs():
    banned = ("approve", "mark_done", "set_directive_status", "create_directive",
              "dispatch_directive", "power", "collective_relay", "mailbox_send",
              "git push", "git commit", "Write", "Edit")
    for entry in companion.ALLOWED_TOOLS:
        for word in banned:
            assert word not in entry, entry


def test_serve_answer_runs_the_companion_profile(tmp_path):
    s = settings(tmp_path)
    seen = {}

    def fake_ask(cli, prompt, model, cwd, timeout, session_id, fork_from, **kw):
        seen.update(model=model, allowed=kw["allowed_tools"], system=kw["system"],
                    brief=kw["brief"])
        return "ok", "sess"

    job = tmp_path / "job.json"
    job.write_text(json.dumps({"channel": "cli", "chat_id": "x", "user": "u",
                               "text": "hello?"}), encoding="utf-8")
    serve.answer(s, job, ask=fake_ask, collect=lambda st: fake_snap(),
                 beat=lambda: "beat-lines")
    assert seen["model"] == "haiku"
    assert seen["allowed"] == companion.ALLOWED_TOOLS and seen["system"] == companion.SYSTEM
    assert "== beat ==" in seen["brief"]


# --- the live-state snapshot (§2.3) -----------------------------------------------------

def test_every_snapshot_section_is_present(tmp_path):
    s = settings(tmp_path)
    text = companion.snapshot(s, brief_text="BRIEF-BODY", collect=lambda st: fake_snap(),
                              beat=lambda: "beat-report-lines")
    for head in ("== beat ==", "== runs ==", "== needs you ==", "== feed ==", "== brief =="):
        assert head in text
    assert "beat-report-lines" in text and "BRIEF-BODY" in text
    assert "Repo/X.md" in text and "Some directive" in text      # the live run
    assert "A dead one" not in text                             # dead runs are beat-report's job
    assert "Needs a merge" in text
    assert "Something happened 09" in text                      # the feed's first 10 lines
    assert "Something happened 10" not in text                  # ... and no further back


def test_the_snapshot_respects_its_cap(tmp_path):
    s = settings(tmp_path)
    snap = fake_snap()
    snap.feed = tuple("feed line " + "x" * 400 for _ in range(15))
    text = companion.snapshot(s, collect=lambda st: snap,
                              beat=lambda: "beat " + "y" * 900)
    assert len(text) <= companion.SNAPSHOT_CAP
    for head in ("== beat ==", "== runs ==", "== needs you ==", "== feed ==", "== brief =="):
        assert head in text                                     # headers survive the clip


def test_a_section_that_errors_reports_it_instead_of_dropping(tmp_path):
    s = settings(tmp_path)
    text = companion.snapshot(s, collect=lambda st: 1 / 0,
                              beat=lambda: (_ for _ in ()).throw(RuntimeError("no swarm")))
    assert "== beat ==" in text and "no swarm" in text
    assert "unknown" in text.split("== runs ==")[1]
    assert "unknown" in text.split("== feed ==")[1]


# --- the focus pack section (Focus_Pack_Context_Directive §3.5) -----------------

def test_the_snapshot_carries_the_focus_pack_section(tmp_path):
    s = settings(tmp_path)
    text = companion.snapshot(s, brief_text="BRIEF", collect=lambda st: fake_snap(),
                              beat=lambda: "beat", pack=lambda: "PACK BODY")
    assert "== focus pack ==" in text and "PACK BODY" in text


def test_the_focus_pack_section_reads_none_without_a_focus(tmp_path):
    """No board_file on the install's settings -> no family -> "(none)", never
    an exception (the section reports like every other)."""
    s = settings(tmp_path)
    text = companion.snapshot(s, collect=lambda st: fake_snap(), beat=lambda: "b")
    assert "== focus pack ==\nnone" in text


def test_the_focus_pack_builds_a_pack_per_family_repo(tmp_path):
    """Gated the same way the dispatch call site is: family membership. A repo
    in the focused project gets its real pack; the section carries its text."""
    s = settings(tmp_path)
    repo = s.workspace / "DemoRepo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "KNOWLEDGE.md").write_text(
        "two code surfaces, one repo", encoding="utf-8")
    s.board_file = tmp_path / "projects.yaml"
    s.board_file.write_text(
        'focus: Demo\nprojects:\n  - name: Demo\n    tier: active\n'
        f'    path: "{repo.as_posix()}"\n', encoding="utf-8")
    text = companion.snapshot(s, collect=lambda st: fake_snap(), beat=lambda: "b")
    assert "== focus pack ==" in text
    assert "two code surfaces, one repo" in text


def test_the_focus_pack_never_breaks_the_snapshot(tmp_path):
    s = settings(tmp_path)
    text = companion.snapshot(s, collect=lambda st: fake_snap(), beat=lambda: "b",
                              pack=lambda: (_ for _ in ()).throw(OSError("no board")))
    assert "== focus pack ==" in text and "no board" in text


# --- the TUI's inline turn (§2.2: no adapter to send into) -------------------------------

def test_a_tui_question_is_answered_inline_not_spawned(tmp_path, monkeypatch):
    s = settings(tmp_path)
    spawned = []
    monkeypatch.setattr(companion, "answer",
                        lambda settings, msg, sess, **kw: f"inline answer to {msg.text}")
    svc = services.AgentFlowServices(s, actor="robert-claude",
                                     spawn=lambda st, m: spawned.append(m))
    out = svc.ask(Message("tui", "robert-claude-laptop", "u", "why so quiet?"))
    assert out == "inline answer to why so quiet?" and spawned == []


def test_the_inline_turn_holds_resumes_and_releases_the_thread(tmp_path):
    s = settings(tmp_path)
    sess = Sessions(s.state_dir / "chat-sessions.json")
    msg = Message("tui", "robert-claude-laptop", "u", "still blocked?")
    seen = {}

    def fake_ask(cli, prompt, model, cwd, timeout, session_id, fork_from, **kw):
        seen.update(model=model, session=session_id, prompt=prompt, brief=kw["brief"],
                    allowed=kw["allowed_tools"], system=kw["system"])
        return "It is, see run 2.", "sess-2"

    sess.set(msg.key, "sess-1")
    out = companion.answer(s, msg, sess, ask=fake_ask, collect=lambda st: fake_snap(),
                           beat=lambda: "beat-lines")
    assert out == "It is, see run 2."
    assert seen["model"] == "haiku" and seen["session"] == "sess-1"
    assert seen["allowed"] == companion.ALLOWED_TOOLS and seen["system"] == companion.SYSTEM
    assert seen["prompt"] == "still blocked?"
    assert "beat-lines" in seen["brief"] and "== feed ==" in seen["brief"]
    assert Sessions(s.state_dir / "chat-sessions.json").get(msg.key) == "sess-2"
    assert not sess.busy(msg.key, 60)
    assert 'tui: asked "still blocked?"' in s.brief_file.read_text(encoding="utf-8")


def test_a_busy_thread_still_defers_a_second_tui_question(tmp_path):
    s = settings(tmp_path)
    svc = services.AgentFlowServices(s, actor="robert-claude")
    msg = Message("tui", "robert-claude-laptop", "u", "one")
    Sessions(s.state_dir / "chat-sessions.json").hold(msg.key)
    assert svc.ask(msg).startswith("Still working")
