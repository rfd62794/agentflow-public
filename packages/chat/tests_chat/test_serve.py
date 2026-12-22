import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_chat import serve, services
from agentflow_chat.adapters import telegram
from agentflow_chat.message import Message

OWNER = "2022758508"


def settings(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(
        state_dir=tmp_path / "state", workspace=ws, brief_file=tmp_path / "brief.md",
        claude_cli="claude", ledger="agentflow_loop.ledger:LocalLedger", ledger_file=tmp_path / "ledger.jsonl",
        protected=frozenset({"ProtectedLists"}), board_file=None,
        claude=SimpleNamespace(auth_method="claude.ai", org_id="o", api_key_env=""),
        chat={"adapters": ["telegram"],
              "telegram": {"token_env": "AF_TEST_TG", "owner_chat_id": OWNER, "actor": "robert-claude"}})


# --- telegram adapter -------------------------------------------------------------------

def test_messages_skip_edits_and_non_text():
    payload = {"ok": True, "result": [
        {"update_id": 5, "message": {"text": "status", "chat": {"id": 1}, "from": {"id": 9}}},
        {"update_id": 6, "edited_message": {"text": "x", "chat": {"id": 1}}},
        {"update_id": 7, "message": {"photo": [], "chat": {"id": 1}}},
    ]}
    [(uid, msg)] = telegram.messages(payload)
    assert uid == 5 and msg == Message("telegram", "1", "9", "status")


def test_poll_advances_the_offset_and_send_uses_the_token(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []

    def call(tok, method, params, timeout):
        calls.append((tok, method, params))
        if method == "getUpdates":
            return {"ok": True, "result": [{"update_id": 41, "message": {"text": "hi", "chat": {"id": 1}}}]}
        return {"ok": True}

    cfg = {"token_env": "AF_TEST_TG"}
    msgs, offset = telegram.poll(cfg, 40, call=call, timeout=1)
    assert [m.text for m in msgs] == ["hi"] and offset == 42
    assert telegram.send(cfg, "1", "answer", call=call)
    assert calls[-1] == ("tok", "sendMessage", {"chat_id": "1", "text": "answer"})


def test_token_can_come_from_a_secrets_file(tmp_path, monkeypatch):
    monkeypatch.delenv("AF_TEST_TG", raising=False)
    secrets = tmp_path / "telegram.env"
    secrets.write_text("OTHER=x\nTELEGRAM_CLAUDE_BOT_TOKEN=abc123\n", encoding="utf-8")
    cfg = {"token_env": "AF_TEST_TG", "token_file": str(secrets), "token_key": "TELEGRAM_CLAUDE_BOT_TOKEN"}
    assert telegram.token(cfg) == "abc123"
    assert telegram.poll({"token_env": "NOPE_NOT_SET"}, 0) is None


def test_only_the_owner_chat_is_allowed():
    cfg = {"owner_chat_id": OWNER}
    assert telegram.allowed(cfg, Message("telegram", OWNER, "u", "x"))
    assert not telegram.allowed(cfg, Message("telegram", "999", "u", "x"))


# --- routing one message ----------------------------------------------------------------

class Svc:
    def __init__(self):
        self.calls = []
    def status(self): return "2 stuck"
    def brief(self): return "b"
    def new_thread(self, key): pass
    def sync_thread(self, key): return "s"
    def devin(self, task, msg): return "d"
    def queue_reply(self, text, msg): return "q"
    def queue_action(self, text, msg): return "qa"
    def board_reply(self, text, msg): return "p"
    def focus(self, name): return "f"
    def ask(self, msg):
        self.calls.append(msg)
        return "Thinking"


def test_handle_one_replies_in_the_same_chat(tmp_path):
    s, sent = settings(tmp_path), []
    out = serve.handle_one(s, s.chat["telegram"], "telegram", Message("telegram", OWNER, "u", "status"),
                           services=Svc(),
                           send=lambda cfg, chat, text, thread, who=None: sent.append((chat, text)))
    assert out == "2 stuck" and sent == [(OWNER, "2 stuck")]
    assert "telegram: status -> sent" in (s.state_dir / "chat.log").read_text(encoding="utf-8")


def test_handle_one_drops_strangers(tmp_path):
    s, sent = settings(tmp_path), []
    assert serve.handle_one(s, s.chat["telegram"], "telegram", Message("telegram", "999", "u", "status"),
                            services=Svc(), send=lambda *a, **k: sent.append(a)) is None
    assert sent == [] and "dropped" in (s.state_dir / "chat.log").read_text(encoding="utf-8")


def test_handle_one_scopes_a_robert_claude_actor_to_the_install(tmp_path, monkeypatch):
    """A channel whose actor is the shared robert-claude literal - whether set
    explicitly or left to the default - is install-qualified like the queue's
    current_actor(); any other configured actor passes through."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    captured = {}

    def fake_services(settings, *, actor):
        captured["actor"] = actor
        return Svc()

    monkeypatch.setattr(serve, "AgentFlowServices", fake_services)
    s = settings(tmp_path)
    send = lambda *a, **k: None
    msg = Message("telegram", OWNER, "u", "status")
    serve.handle_one(s, {"owner_chat_id": OWNER}, "telegram", msg, send=send)
    assert captured["actor"] == "robert-claude-tower"              # the default, scoped
    serve.handle_one(s, {"owner_chat_id": OWNER, "actor": "robert-claude"}, "telegram", msg, send=send)
    assert captured["actor"] == "robert-claude-tower"              # explicit literal, scoped
    serve.handle_one(s, {"owner_chat_id": OWNER, "actor": "robert-slack"}, "telegram", msg, send=send)
    assert captured["actor"] == "robert-slack"                     # every other actor untouched


def test_handle_one_names_the_responder_to_the_adapter(tmp_path):
    s, sent = settings(tmp_path), []
    serve.handle_one(s, s.chat["telegram"], "telegram", Message("telegram", OWNER, "u", "status"),
                     services=Svc(),
                     send=lambda cfg, chat, text, thread, who=None: sent.append((chat, who, text)))
    assert sent == [(OWNER, "agentflow", "2 stuck")]


def test_a_poll_exception_is_logged_and_the_loop_goes_on(tmp_path, monkeypatch):
    # poll -> None is tolerated; an exception inside poll (a malformed Slack ts) used
    # to kill the whole serve loop and wait on the task's 5-minute restart.
    import time
    s = settings(tmp_path)

    def bad_poll(cfg, offset, timeout=None):
        raise ValueError("malformed ts")

    monkeypatch.setattr(serve, "adapter", lambda name: SimpleNamespace(poll=bad_poll))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    assert serve.serve(s, once=True) == 0
    assert "poll failed: malformed ts" in (s.state_dir / "chat.log").read_text(encoding="utf-8")


# --- services: the conversation lock ------------------------------------------------------

def test_ask_spawns_once_and_holds_the_thread(tmp_path):
    s, spawned = settings(tmp_path), []
    svc = services.AgentFlowServices(s, actor="robert-claude", spawn=lambda st, m: spawned.append(m))
    m = Message("telegram", OWNER, "u", "why is X blocked?")
    assert svc.ask(m).startswith("Thinking")
    assert svc.ask(m).startswith("Still working")
    assert len(spawned) == 1


def test_devin_refuses_protected_repos(tmp_path):
    s = settings(tmp_path)
    svc = services.AgentFlowServices(s, actor="robert-claude", queue_service=SimpleNamespace())
    assert "protected" in svc.devin("ProtectedLists: change it", Message("telegram", OWNER, "u", "x"))


# --- approve directive ---------------------------------------------------------------

def test_approve_directive_dispatches_as_the_channel_actor(tmp_path):
    calls = []

    def approve(repo, file, actor=None):
        calls.append((repo, file, actor))
        return {"status": "In progress", "branch": "directive/agentflow-x", "pid": 1}

    svc = services.AgentFlowServices(
        settings(tmp_path), actor="robert-slack", queue_service=SimpleNamespace(approve=approve))
    out = svc.approve_directive("AgentFlow", "Install_Routing_Directive.md")
    assert calls == [("AgentFlow", "Install_Routing_Directive.md", "robert-slack")]
    assert "dispatched" in out and "directive/agentflow-x" in out


def test_approve_directive_reports_the_queues_refusal(tmp_path):
    fake = SimpleNamespace(
        approve=lambda *a, **k: {"error": "Queued -> Approved is Robert's call"})
    svc = services.AgentFlowServices(settings(tmp_path), actor="devin", queue_service=fake)
    out = svc.approve_directive("AgentFlow", "X.md")
    assert out.startswith("Not approved") and "Robert's call" in out


def test_approve_directive_reports_an_undispatched_approval(tmp_path):
    fake = SimpleNamespace(approve=lambda *a, **k: {"status": "Approved", "branch": None})
    svc = services.AgentFlowServices(
        settings(tmp_path), actor="robert-slack", queue_service=fake)
    assert svc.approve_directive("AgentFlow", "X.md") == "Approved: AgentFlow/X.md (status Approved)"


# --- queue list + verbs ---------------------------------------------------------------

def test_queue_list_shows_only_human_actionable(tmp_path, monkeypatch):
    from directive_queue_mcp import scanner
    items = [SimpleNamespace(repo="A", path=Path("d/Queued_One.md"), status="Queued"),
             SimpleNamespace(repo="A", path=Path("d/Done_One.md"), status="Done"),
             SimpleNamespace(repo="B", path=Path("d/Blocked_One.md"), status="Blocked")]
    monkeypatch.setattr(scanner, "scan_workspace", lambda root: items)
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-slack")
    out = svc.queue_list(None)
    assert "Queued_One.md" in out and "Blocked_One.md" in out and "Done_One.md" not in out
    assert svc.queue_list("B") == "1 waiting on you:\nBlocked  B/Blocked_One.md"
    assert svc.queue_list("Nope") == "nothing waiting in Nope"


def test_queue_move_stamps_the_channel_actor(tmp_path):
    calls = []

    def set_status(repo, file, status, expected, **kw):
        calls.append((repo, file, status, expected, kw.get("actor")))
        return {"status": status}

    fake = SimpleNamespace(
        set_status=set_status,
        redispatch=lambda repo, file, actor=None: {"status": "In progress", "branch": "b"},
        mark_done=lambda repo, file, actor=None: {"status": "Done"})
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-slack", queue_service=fake)
    assert "Queued" in svc.queue_move("requeue", "AgentFlow", "X.md")
    assert calls == [("AgentFlow", "X.md", "Queued", "Blocked", "robert-slack")]
    assert "In progress" in svc.queue_move("dispatch", "AgentFlow", "X.md")
    assert "Done" in svc.queue_move("done", "AgentFlow", "X.md")


def test_queue_move_reports_the_queues_refusal(tmp_path):
    fake = SimpleNamespace(mark_done=lambda *a, **k: {"error": "Review -> Done is Robert's call"})
    svc = services.AgentFlowServices(settings(tmp_path), actor="devin", queue_service=fake)
    assert svc.queue_move("done", "AgentFlow", "X.md").startswith("done refused")


# --- kill ---------------------------------------------------------------------------

def test_kill_run_aims_the_smart_kill_and_answers_verbatim(tmp_path, monkeypatch):
    """`kill <repo> <file>` routes to agentflow_loop.kill.kill_one; whatever the
    evidence tiers answer - kill line or refusal - is the reply, unchanged."""
    from agentflow_loop import kill
    seen = {}
    monkeypatch.setattr(
        kill, "kill_one",
        lambda settings, repo, file, now=None, notify_fn=None, seams=None:
        seen.update(repo=repo, file=file)
        or "R/X.md: not killed - healthy: the run still shows life")
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-claude")
    assert svc.kill_run("R", "X.md") == "R/X.md: not killed - healthy: the run still shows life"
    assert seen == {"repo": "R", "file": "X.md"}


def test_kill_run_reports_a_broken_kill_path(tmp_path, monkeypatch):
    """A failure inside the smart-kill path is a refusal line, never a crash
    through the router."""
    from agentflow_loop import kill

    def boom(*a, **k):
        raise RuntimeError("runs.jsonl vanished")
    monkeypatch.setattr(kill, "kill_one", boom)
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-claude")
    out = svc.kill_run("R", "X.md")
    assert out.startswith("R/X.md: not killed") and "runs.jsonl vanished" in out


# --- approve roadmap ---------------------------------------------------------------

ROADMAP_MD = """# Roadmap: Alpha

```yaml roadmap
status: draft
approved: ""
milestones:
  - id: M1
    title: First thing
    status: pending
    exit: []
    steps: []
```
"""


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], check=True,
                       capture_output=True, text=True)
    return r.stdout


def _repo_with_roadmap(tmp_path, block: str = ROADMAP_MD) -> tuple[Path, Path]:
    """A workspace with git repo Alpha on the board; returns (settings-parts, repo)."""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    repo = ws / "Alpha"
    (repo / "docs").mkdir(parents=True)
    subprocess.run(["git", "-C", str(ws), "init", "-q", "-b", "main", "Alpha"], check=True)
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@e")
    (repo / "docs" / "ROADMAP.md").write_text(block, encoding="utf-8")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    board = tmp_path / "projects.yaml"
    board.write_text(f"projects:\n  - name: Alpha\n    tier: active\n    path: {repo.as_posix()}\n",
                     encoding="utf-8")
    return board, repo


def test_approve_roadmap_stamps_and_commits_only_that_file(tmp_path):
    s = settings(tmp_path)
    board, repo = _repo_with_roadmap(tmp_path)
    s.board_file = board
    s.workspace = repo.parent
    (repo / "code.py").write_text("x = 2\n", encoding="utf-8")   # unrelated dirty file
    svc = services.AgentFlowServices(s, actor="robert-claude")
    out = svc.approve_roadmap("Alpha")
    assert "roadmap approved" in out and "committed in Alpha" in out
    text = (repo / "docs" / "ROADMAP.md").read_text(encoding="utf-8")
    assert "status: approved" in text and "approved: 20" in text and "robert-claude" in text
    changed = _git(repo, "show", "--name-only", "--format=", "HEAD").split()
    assert changed == ["docs/ROADMAP.md"]
    assert "Roadmap approved (robert-claude)" in _git(repo, "log", "-1", "--format=%s")
    assert _git(repo, "status", "--porcelain", "--", "code.py").strip()  # still uncommitted


def test_approve_roadmap_refusals(tmp_path):
    s = settings(tmp_path)
    board, repo = _repo_with_roadmap(tmp_path)
    s.board_file = board
    s.workspace = repo.parent
    svc = services.AgentFlowServices(s, actor="robert-claude")
    assert "protected" in svc.approve_roadmap("ProtectedLists")
    assert "no repo called 'Nope'" in svc.approve_roadmap("Nope")
    (repo / "docs" / "ROADMAP.md").unlink()
    assert "no docs/ROADMAP.md" in svc.approve_roadmap("Alpha")


def test_approve_roadmap_refuses_an_invalid_block_and_commits_nothing(tmp_path):
    s = settings(tmp_path)
    bad = ROADMAP_MD.replace("status: pending", "status: bogus")
    board, repo = _repo_with_roadmap(tmp_path, bad)
    s.board_file = board
    s.workspace = repo.parent
    head = _git(repo, "rev-parse", "HEAD").strip()
    out = services.AgentFlowServices(s, actor="robert-claude").approve_roadmap("Alpha")
    assert out.startswith("not approved:") and _git(repo, "rev-parse", "HEAD").strip() == head


# --- services: queue actions (approve / done / requeue) -----------------------------------

class FakeQueue:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {"repo": "R", "file": "F.md", "status": "Queued"}

    def _rec(self, name, *args, **kw):
        self.calls.append((name, *args, *sorted(kw.items())))
        return self.result

    def approve(self, repo, filename, **kw): return self._rec("approve", repo, filename, **kw)
    def mark_done(self, repo, filename, **kw): return self._rec("mark_done", repo, filename, **kw)
    def set_status(self, repo, filename, status, expected, **kw):
        return self._rec("set_status", repo, filename, status, expected, **kw)


def _directive(repo_dir: Path, name: str) -> None:
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)
    folder = repo_dir / "docs" / "directives"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("# X\n", encoding="utf-8")


def test_queue_action_runs_the_queues_own_transitions(tmp_path):
    q = FakeQueue()
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-claude", queue_service=q)
    m = Message("web", "local", "robert", "x")
    assert svc.queue_action("approve AgentFlow F.md", m) == "R / F.md: Queued"
    svc.queue_action("done AgentFlow F.md", m)
    svc.queue_action("requeue AgentFlow F.md", m)
    assert q.calls == [
        ("approve", "AgentFlow", "F.md", ("actor", "robert-claude")),
        ("mark_done", "AgentFlow", "F.md", ("actor", "robert-claude")),
        ("set_status", "AgentFlow", "F.md", "Queued", "Blocked", ("actor", "robert-claude")),
    ]


def test_queue_action_shows_a_refusal_verbatim(tmp_path):
    q = FakeQueue({"error": "not merged yet"})
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-claude", queue_service=q)
    assert svc.queue_action("done AgentFlow F.md", Message("web", "local", "robert", "x")) == "not merged yet"


def test_queue_action_resolves_a_lone_filename_and_never_guesses(tmp_path):
    _directive(tmp_path / "ws" / "RepoA", "F.md")
    _directive(tmp_path / "ws" / "RepoB", "F.md")
    _directive(tmp_path / "ws" / "RepoB", "Only.md")
    q = FakeQueue()
    svc = services.AgentFlowServices(settings(tmp_path), actor="robert-claude", queue_service=q)
    m = Message("web", "local", "robert", "x")
    out = svc.queue_action("approve F.md", m)
    assert "RepoA" in out and "RepoB" in out and q.calls == []
    assert svc.queue_action("done Only.md", m) == "R / F.md: Queued"
    assert q.calls == [("mark_done", "RepoB", "Only.md", ("actor", "robert-claude"))]
    assert "No directive" in svc.queue_action("approve Nope.md", m)


# --- answer: one conversation turn --------------------------------------------------------

def test_answer_resumes_the_thread_logs_the_brief_sends_and_releases(tmp_path):
    s, sent = settings(tmp_path), []
    sess = services.sessions(s)
    key = f"telegram:{OWNER}:"
    sess.set(key, "old-session")
    sess.hold(key)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"channel": "telegram", "chat_id": OWNER, "user": "u", "text": "so merge it?"}),
                   encoding="utf-8")
    seen = {}

    def fake_ask(cli, prompt, model, cwd, timeout, session_id, fork_from, **kw):
        seen.update(session=session_id, fork=fork_from, task=kw["task"])
        return "Yes, merge it.", "new-session"

    out = serve.answer(s, job, ask=fake_ask,
                       send=lambda cfg, chat, text, thread, who=None: sent.append((chat, text)))
    assert out == "Yes, merge it." and seen == {"session": "old-session", "fork": None, "task": "converse:telegram"}
    assert sent == [(OWNER, "Yes, merge it.")]
    assert services.sessions(s).get(key) == "new-session"
    assert not services.sessions(s).busy(key, 900)
    assert 'telegram: asked "so merge it?"' in s.brief_file.read_text(encoding="utf-8")
    assert not job.exists()


def test_a_cli_question_is_answered_in_the_first_adapters_owner_chat(tmp_path):
    s, sent = settings(tmp_path), []
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"channel": "cli", "chat_id": "tobor-chat", "user": "tobor-chat", "text": "q"}),
                   encoding="utf-8")
    serve.answer(s, job, ask=lambda *a, **k: ("a", None),
                 send=lambda cfg, chat, text, thread, who=None: sent.append(chat))
    assert sent == [OWNER]


def test_a_relayed_question_is_answered_in_the_owner_chat_not_a_dead_channel(tmp_path):
    """A peer's `ask` arrives with chat_id "relay" - there is no chat on this
    install to answer into, so the answer goes to the install's owner chat."""
    s, sent = settings(tmp_path), []
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"channel": "slack", "chat_id": "relay",
                               "user": "robert-slack", "text": "how is X?"}),
                   encoding="utf-8")
    serve.answer(s, job, ask=lambda *a, **k: ("X is fine.", None),
                 send=lambda cfg, chat, text, thread, who=None: sent.append(chat))
    assert sent == [OWNER]


def test_cli_message_goes_through_the_router(tmp_path, monkeypatch):
    s = settings(tmp_path)
    assert "AgentFlow" in serve.cli_message(s, "help", "tobor-chat")


# --- say: the bulletin board ----------------------------------------------------------

def test_say_appends_to_the_room_without_the_router(tmp_path, monkeypatch):
    s = settings(tmp_path)
    monkeypatch.setattr(serve.router, "handle",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("router touched")))
    assert serve.say(s, "devin", "run finished: PR up") == "posted as devin"
    lines = [json.loads(x) for x in
             (s.state_dir / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("devin", "run finished: PR up")]


def test_say_cleans_the_actor_name(tmp_path):
    s = settings(tmp_path)
    assert serve.say(s, "devin bot", "hi") == "posted as devinbot"
    assert serve.say(s, "", "hi") == "posted as agentflow"


def test_a_web_question_is_answered_into_the_web_chat_store(tmp_path):
    s = settings(tmp_path)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"channel": "web", "chat_id": "local", "user": "robert", "text": "how is X?"}),
                   encoding="utf-8")
    serve.answer(s, job, ask=lambda *a, **k: ("X is fine.", "sess"))
    lines = [json.loads(l) for l in (s.state_dir / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["who"] == "claude" and lines[-1]["text"] == "X is fine."
