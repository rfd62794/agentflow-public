import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from agentflow_web import app as web_app


class FakeServices:
    def __init__(self):
        self.calls = []

    def status(self): return "nothing waiting on you"
    def brief(self): return ""
    def new_thread(self, key): pass
    def sync_thread(self, key): return ""
    def devin(self, task, msg): return f"devin: {task}"
    def focus(self, name): return f"focus: {name}"

    def queue_reply(self, text, msg):
        self.calls.append(("reply", text, msg.channel, msg.key))
        return f"done: {text}"

    def queue_action(self, text, msg):
        self.calls.append(("action", text, msg.channel, msg.key))
        return f"action: {text}"

    def queue_move(self, verb, repo, file):
        self.calls.append(("move", verb, repo, file))
        return f"move: {verb} {repo} {file}"

    def kill_run(self, repo, file):
        self.calls.append(("kill", repo, file))
        return f"kill: {repo} {file}"

    def board_reply(self, text, msg):
        self.calls.append(("board", text, msg.channel, msg.key))
        return f"board: {text}"

    def ask(self, msg):
        self.calls.append(("ask", msg.text, msg.channel, msg.key))
        return "Thinking - the answer comes back here."


class FakeData:
    def __init__(self):
        self.work_calls = 0

    def dashboard(self, s): return {"page": "dashboard"}
    def home(self, s): return {"page": "home"}
    def projects(self, s): return {"page": "projects"}
    def project(self, s, name): return {"name": name} if name == "Alpha Beta" else None
    def queue(self, s): return {"page": "queue"}
    def directive(self, s, repo, file): return {"repo": repo, "file": file} if repo == "Alpha" else None
    def runs(self, s): return {"page": "runs"}
    def run(self, s, repo, file): return {"repo": repo, "file": file} if repo == "Alpha" else None
    def brief(self, s): return {"page": "brief"}
    def chat(self, s): return {"page": "chat"}
    def sessions(self, s): return {"page": "sessions"}
    def budget(self, s): return {"page": "budget"}
    def collective(self, s): return {"page": "collective"}

    def work(self, s):
        self.work_calls += 1
        return {"page": "work"}


class FakePages:
    def __getattr__(self, name):
        return lambda *a, **k: json.dumps({"page": name, "args": [x for x in a if isinstance(x, (str, dict))],
                                           "kw": k})


PORT = 8799
OK = {"Origin": f"http://127.0.0.1:{PORT}"}


@pytest.fixture
def app(tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path)
    return web_app.App(settings, PORT, services=FakeServices(), data_mod=FakeData(),
                       pages_mod=FakePages(), refresh=lambda: None)


def page(body):
    return json.loads(body)


def test_routes_render_their_page(app):
    assert page(app.get("/", {})[1])["page"] == "dashboard"
    assert page(app.get("/", {"tier": ["active"], "q": ["al"]})[1])["args"][2:4] == ["active", "al"]
    assert page(app.get("/projects", {"tier": ["active"], "q": ["al"]})[1])["args"][1:] == ["active", "al"]
    assert page(app.get("/project/Alpha%20Beta", {})[1])["args"][0] == {"name": "Alpha Beta"}
    assert page(app.get("/directive/Alpha/X.md", {})[1])["page"] == "directive"
    assert page(app.get("/run/Alpha/X.md", {})[1])["page"] == "run"
    for path in ("/queue", "/brief", "/work", "/chat", "/sessions", "/budget", "/collective", "/runs"):
        status, body = app.get(path, {})
        assert status == 200 and page(body)["page"] == path[1:]


def test_the_runs_routes_pass_the_token_to_the_page(app):
    # the Requeue buttons need it, same as /queue's transition buttons
    assert app.token in page(app.get("/runs", {})[1])["args"]
    assert app.token in page(app.get("/run/Alpha/X.md", {})[1])["args"]


def test_chat_passes_the_sessions_panes_to_the_page(app):
    args = page(app.get("/chat", {})[1])["args"]
    assert args[0] == {"page": "chat"} and args[-1] == {"page": "sessions"}


def test_chat_quick_route_renders_the_framed_conversation(app):
    status, body = app.get("/chat/quick", {})
    assert status == 200 and page(body)["page"] == "chat_quick"
    assert page(body)["args"][0] == {"page": "chat"}
    assert app.get("/chat/nope", {})[0] == 404


def test_unknown_and_missing_things_are_404(app):
    assert app.get("/nope", {})[0] == 404
    assert app.get("/project/Nope", {})[0] == 404
    assert app.get("/directive/ProtectedLists/X.md", {})[0] == 404
    assert app.get("/run/Nope/X.md", {})[0] == 404


def test_the_work_page_is_cached(app):
    app.get("/work", {})
    app.get("/work", {})
    assert app.data.work_calls == 1


def test_a_post_without_the_token_or_from_another_site_is_refused(app):
    services = app.services
    assert app.post("/act", {"text": "retry 3", "token": "wrong"}, OK)[0] == 403
    assert app.post("/act", {"text": "retry 3", "token": app.token}, {"Origin": "http://evil.example"})[0] == 403
    assert services.calls == []


def test_a_refused_post_says_which_check_failed_and_logs_it(app):
    status, body = app.post("/act", {"text": "retry 3", "token": "wrong"}, OK)
    assert status == 403 and "token is stale" in body
    status, body = app.post("/act", {"text": "retry 3", "token": app.token}, {"Origin": "http://evil.example"})
    assert status == 403 and "&#x27;http://evil.example&#x27;" in body     # named, and escaped
    log = (app.settings.state_dir / "web.log").read_text(encoding="utf-8")
    assert "403 POST /act: the page's token is stale" in log
    assert "'http://evil.example'" in log


def test_a_localhost_subdomain_is_this_site():
    from agentflow_web import security
    ok = lambda h: security.allowed_post(h, "t", "t", 8787)          # noqa: E731
    assert ok({"Origin": "http://agents.localhost:8787"})             # Robert's bookmark, 2026-09-23
    assert ok({"Origin": "http://localhost:8787"}) and ok({"Origin": "http://127.0.0.1:8787"})
    assert ok({"Referer": "http://agents.localhost:8787/queue"})
    for bad in ("http://agents.localhost:8788", "http://localhost.evil.example:8787",
                "http://evil.example/?x=.localhost:8787", "https://agents.localhost:8787",
                "http://agents.localhost:8787.evil.example", "null"):
        assert not ok({"Origin": bad}), bad
    assert not ok({"Referer": "http://localhost.evil.example:8787/"})
    assert not ok({})


def test_act_runs_the_command_through_the_router_as_the_web_channel(app):
    status, location = app.post("/act", {"text": "retry 3", "token": app.token, "back": "/queue"}, OK)
    assert status == 303 and location.startswith("/queue?flash=")
    assert "done%3A+retry+3" in location
    assert app.services.calls == [("reply", "retry 3", "web", "web:local:")]


def test_act_runs_a_queue_action_through_the_router(app):
    status, location = app.post(
        "/act", {"text": "requeue F.md", "token": app.token,
                 "back": "/directive/AgentFlow/F.md"}, OK)
    assert status == 303 and location.startswith("/directive/AgentFlow/F.md?flash=")
    assert "action%3A+requeue+F.md" in location
    assert app.services.calls == [("action", "requeue F.md", "web", "web:local:")]


def test_act_runs_a_kill_through_the_router(app):
    # the Kill button's POST: the chat verb, never a direct call into the loop
    status, location = app.post(
        "/act", {"text": "kill Alpha X.md", "token": app.token, "back": "/runs"}, OK)
    assert status == 303 and location.startswith("/runs?flash=")
    assert "kill%3A+Alpha+X.md" in location
    assert app.services.calls == [("kill", "Alpha", "X.md")]


def test_act_never_redirects_off_the_site(app):
    for back in ("https://evil.example/", "//evil.example/", "/\\evil.example/", "/\t/evil.example/", "/%0a/x\n"):
        status, location = app.post("/act", {"text": "retry 3", "token": app.token, "back": back}, OK)
        assert location.startswith("/?flash=")


def test_chat_records_the_question_and_leaves_the_placeholder_out(app, tmp_path):
    assert app.post("/chat", {"text": "how is AgentFlow?", "token": app.token}, OK) == (303, "/chat")
    assert app.services.calls == [("ask", "how is AgentFlow?", "web", "web:local:")]
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("you", "how is AgentFlow?")]


def test_a_chat_command_answers_at_once(app, tmp_path):
    app.post("/chat", {"text": "retry 3", "token": app.token}, OK)
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    # a mechanical answer is agentflow's, not claude's - the room shows who answered
    assert [(x["who"], x["text"]) for x in lines] == [("you", "retry 3"), ("agentflow", "done: retry 3")]


def test_say_posts_to_the_room_under_any_name(app, tmp_path):
    status, location = app.post("/say", {"who": "tobor", "text": "all quiet",
                                         "token": app.token}, OK)
    assert (status, location) == (303, "/chat")
    app.post("/say", {"who": "devin", "text": "  ", "token": app.token}, OK)   # blank posts nothing
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("tobor", "all quiet")]
    assert app.services.calls == []          # a post never reaches the router


def test_say_rejects_a_bad_token_and_cleans_the_who(app, tmp_path):
    assert app.post("/say", {"who": "devin", "text": "x", "token": "wrong"}, OK)[0] == 403
    assert not (tmp_path / "web-chat.jsonl").exists()
    app.post("/say", {"who": "devin bot", "text": "hi", "token": app.token}, OK)
    app.post("/say", {"text": "no name", "token": app.token}, OK)
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("devinbot", "hi"), ("agentflow", "no name")]


def test_say_runs_the_mention_scan_after_the_append(app, tmp_path):
    seen = []
    app.mention_scan = lambda *a, **k: seen.append((a, k)) or "mailed @tobor-laptop (#1)"
    status, location = app.post("/say", {"who": "robert", "text": "@tobor-laptop ping",
                                         "token": app.token}, OK)
    assert (status, location) == (303, "/chat")
    assert seen == [((app.settings, "robert", "@tobor-laptop ping"),
                     {"actor": web_app.WEB_ACTOR, "services": app.services})]
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("robert", "@tobor-laptop ping")]
    assert app.services.calls == []          # the mention still never reaches the router
    assert "/say robert: mailed @tobor-laptop" in (tmp_path / "web.log").read_text(encoding="utf-8")


def test_a_say_devin_mention_dispatches_through_services_without_a_room_reply(app, tmp_path):
    """The real scan on the web path: `@devin <repo>: <task>` becomes services.devin
    (queue work); the room keeps exactly the post - the scan never appends."""
    status, location = app.post("/say", {"who": "robert", "text": "@devin AgentFlow: fix it",
                                         "token": app.token}, OK)
    assert (status, location) == (303, "/chat")
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("robert", "@devin AgentFlow: fix it")]
    assert app.services.calls == []          # a command call would have been recorded
    assert "/say robert: devin: AgentFlow: fix it" in (
        tmp_path / "web.log").read_text(encoding="utf-8")


def test_a_say_plain_post_calls_the_scan_but_lands_nothing_extra(app, tmp_path):
    seen = []
    app.mention_scan = lambda *a, **k: seen.append((a, k)) or ""
    app.post("/say", {"who": "tobor", "text": "all quiet", "token": app.token}, OK)
    assert [a[1:] for a, k in seen] == [("tobor", "all quiet")]
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("tobor", "all quiet")]
    assert not (tmp_path / "web.log").exists()


def test_a_chat_post_from_the_quick_frame_redirects_back_into_the_frame(app, tmp_path):
    form = {"text": "retry 3", "token": app.token, "frame": "quick"}
    assert app.post("/chat", form, OK) == (303, "/chat/quick")
    lines = [json.loads(x) for x in (tmp_path / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["who"], x["text"]) for x in lines] == [("you", "retry 3"), ("agentflow", "done: retry 3")]


def test_a_chat_post_without_frame_still_redirects_to_chat(app):
    assert app.post("/chat", {"text": "retry 3", "token": app.token}, OK) == (303, "/chat")
    # an empty send from the frame reloads the frame, not the page
    assert app.post("/chat", {"text": "", "token": app.token, "frame": "quick"}, OK) == (303, "/chat/quick")


def test_a_bad_token_from_the_frame_is_still_403(app):
    assert app.post("/chat", {"text": "retry 3", "token": "wrong", "frame": "quick"}, OK)[0] == 403
    assert app.services.calls == []


def test_refresh_runs_once_at_a_time(tmp_path):
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)

    a = web_app.App(SimpleNamespace(state_dir=tmp_path), PORT, services=FakeServices(),
                    data_mod=FakeData(), pages_mod=FakePages(), refresh=slow)
    first = a.post("/refresh", {"token": a.token}, OK)[1]
    started.wait(5)
    second = a.post("/refresh", {"token": a.token}, OK)[1]
    release.set()
    assert "Refreshing" in urllib.parse.unquote_plus(first)
    assert "already running" in urllib.parse.unquote_plus(second)


def test_the_server_answers_over_http(app):
    app.port = 0
    server = web_app.make_server(app)
    port = server.server_address[1]
    app.port = port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/queue") as r:
            assert r.status == 200 and page(r.read().decode())["page"] == "queue"
            # /sessions frames /chat, so same-origin framing must work; other sites still cannot
            assert r.headers["X-Frame-Options"] == "SAMEORIGIN"
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope")
        assert err.value.code == 404

        body = urllib.parse.urlencode({"text": "retry 3", "token": app.token}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/act", data=body,
                                     headers={"Origin": f"http://127.0.0.1:{port}"})

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.build_opener(NoRedirect).open(req)
        assert err.value.code == 303 and err.value.headers["Location"].startswith("/?flash=")
    finally:
        server.shutdown()
        server.server_close()


def test_an_error_page_escapes_the_message():
    assert "<script>" not in web_app._error_page(KeyError("<script>alert(1)</script>"))


def test_act_returns_to_a_project_page(app):
    location = app.post("/act", {"text": "retry 3", "token": app.token, "back": "/project/Alpha%20Beta"}, OK)[1]
    assert location.startswith("/project/Alpha%20Beta?flash=")


def test_act_returns_to_a_dashboard_anchor_with_the_flash_before_the_fragment(app):
    status, location = app.post("/act", {"text": "retry 3", "token": app.token,
                                         "back": "/#queue"}, OK)
    assert status == 303
    assert location.startswith("/?flash=") and location.endswith("#queue")


def test_a_second_server_on_the_same_port_fails(app):
    app.port = 0
    first = web_app.make_server(app)
    app.port = first.server_address[1]
    try:
        with pytest.raises(OSError):
            web_app.make_server(app)
    finally:
        first.server_close()


def test_web_actor_is_install_scoped(tmp_path, monkeypatch):
    """The site's services stamp the same install-qualified actor the queue's
    current_actor() derives - WEB_ACTOR is computed through config.human_actor."""
    import importlib
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    try:
        importlib.reload(web_app)
        assert web_app.WEB_ACTOR == "robert-claude-tower"
        cfg.write_text('[install]\nname = "personal-laptop"\n', encoding="utf-8")
        importlib.reload(web_app)
        assert web_app.WEB_ACTOR == "robert-claude-laptop"
    finally:
        monkeypatch.undo()          # restore the ambient env, then recompute under it
        importlib.reload(web_app)
