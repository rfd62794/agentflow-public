"""`agentflow web`: the local website. GET renders a page; every POST is a chat message.

Every action goes through agentflow_chat.router as channel "web", so the site has no rules of
its own: what Telegram, Slack and Tobor can do, the site can do, and nothing else.
"""

from __future__ import annotations

import html
import re
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agentflow_chat import mentions as chat_mentions
from agentflow_chat import router
from agentflow_chat.adapters import web as web_chat
from agentflow_chat.message import Message
from agentflow_chat.services import AgentFlowServices
from agentflow_web import data, pages, security
from directive_queue_mcp.config import human_actor

HOST = "127.0.0.1"
DEFAULT_PORT = 8787
WORK_CACHE_S = 300
# The site is Robert at this install's keyboard: same install-scoped actor the
# queue derives (robert-claude-tower/-laptop), unscoped when the install is unnamed.
WEB_ACTOR = human_actor("robert-claude")
# A same-site path only: one leading slash, then plain URL characters - a # is allowed
# so dashboard buttons can return to their panel's anchor. Browsers drop tabs and
# newlines and read "\" as "/", so anything looser can be turned into "//elsewhere".
_LOCAL_PATH = re.compile(r"/(?!/)[A-Za-z0-9._~%/?=&+#-]*")


class App:
    """Everything a request needs, built once per server."""

    def __init__(self, settings, port: int, *, services=None, data_mod=data, pages_mod=pages,
                 refresh=None, mention_scan=None):
        self.settings = settings
        self.port = port
        self.token = security.load_token(settings.state_dir)
        self.services = services or AgentFlowServices(settings, actor=WEB_ACTOR)
        self.data = data_mod
        self.pages = pages_mod
        self.mention_scan = mention_scan or chat_mentions.scan
        self._refresh = refresh or self._board_refresh
        self._refreshing = threading.Lock()
        self._work = (0.0, None)

    # --- data with a small cache for the one page that goes to the network --------------
    def work(self):
        stamp, cached = self._work
        if cached is None or time.monotonic() - stamp > WORK_CACHE_S:
            cached = self.data.work(self.settings)
            self._work = (time.monotonic(), cached)
        return cached

    def _board_refresh(self) -> None:
        from agentflow_loop import board, deps as deps_mod
        if not board.enabled(self.settings):
            return
        directives = [d for d in deps_mod.default(self.settings, None).directives()
                      if getattr(d, "repo", None) not in self.settings.protected]
        board.run(self.settings, directives, offline=True)
        try:
            from agentflow_board import model, prs
            b = model.Board.load(Path(self.settings.board_file))
            prs.collect(b, Path(self.settings.state_dir))
        except Exception:
            pass                                    # gh must never break a board refresh

    def refresh(self) -> str:
        if not self._refreshing.acquire(blocking=False):
            return "A refresh is already running."

        def job():
            try:
                self._refresh()
            finally:
                self._refreshing.release()
        threading.Thread(target=job, daemon=True).start()
        return "Refreshing the board - reload in a minute."

    # --- routing -----------------------------------------------------------------------------
    def get(self, path: str, query: dict) -> tuple[int, str]:
        flash = query.get("flash", [""])[0][:300]
        p, d, s = self.pages, self.data, self.settings
        parts = [urllib.parse.unquote(x) for x in path.strip("/").split("/")] if path.strip("/") else []
        if not parts:
            dd = d.dashboard(s)
            return 200, p.dashboard(dd, self.token, query.get("tier", [""])[0],
                                    query.get("q", [""])[0], flash)
        head = parts[0]
        if head == "projects" and len(parts) == 1:
            return 200, p.projects(d.projects(s), query.get("tier", [""])[0], query.get("q", [""])[0])
        if head == "project" and len(parts) == 2:
            proj = d.project(s, parts[1])
            return (200, p.project(proj, self.token, flash)) if proj else (404, p.not_found(path))
        if head == "queue" and len(parts) == 1:
            return 200, p.queue(d.queue(s), self.token, flash)
        if head == "directive" and len(parts) == 3:
            doc = d.directive(s, parts[1], parts[2])
            return (200, p.directive(doc, self.token)) if doc else (404, p.not_found(path))
        if head == "runs" and len(parts) == 1:
            return 200, p.runs(d.runs(s), self.token, flash)
        if head == "run" and len(parts) == 3:
            rec = d.run(s, parts[1], parts[2])
            return (200, p.run(rec, self.token, flash)) if rec else (404, p.not_found(path))
        if head == "brief" and len(parts) == 1:
            return 200, p.brief(d.brief(s))
        if head == "budget" and len(parts) == 1:
            return 200, p.budget(d.budget(s))
        if head == "work" and len(parts) == 1:
            return 200, p.work(self.work())
        if head == "collective" and len(parts) == 1:
            return 200, p.collective(d.collective(s))
        if head == "chat" and len(parts) == 1:
            return 200, p.chat(d.chat(s), self.token, d.sessions(s))
        if head == "chat" and len(parts) == 2 and parts[1] == "quick":
            return 200, p.chat_quick(d.chat(s), self.token)
        if head == "sessions" and len(parts) == 1:
            return 200, p.sessions(d.sessions(s), self.token)
        return 404, p.not_found(path)

    def post(self, path: str, form: dict, headers) -> tuple[int, str]:
        """Returns (303, location) or (status, body)."""
        why = security.refusal(headers, form.get("token", ""), self.token, self.port)
        if why is not None:
            try:
                app_log(self, f"403 POST {path}: {why}")
            except OSError:
                pass
            return 403, html.escape(f"Forbidden: this action must come from the AgentFlow site itself ({why}).")
        text = (form.get("text") or "").strip()
        if path == "/refresh":
            return 303, "/?" + urllib.parse.urlencode({"flash": self.refresh()})
        msg = Message("web", "local", "robert", text)
        if path == "/chat":
            # The Quick commands form posts from inside the /chat/quick frame: send it
            # back there so only the frame reloads and the ttyd terminals stay connected.
            back = "/chat/quick" if form.get("frame") == "quick" else "/chat"
            if not text:
                return 303, back
            store = web_chat.store(self.settings.state_dir)
            web_chat.append(store, "you", text)
            reply = router.handle(msg, self.services)
            # A command answers at once. A question answers later, through the web adapter,
            # so only its "Thinking" placeholder is left out of the conversation.
            if router.classify(text)[0] != "ask" or not reply.text.startswith("Thinking"):
                web_chat.append(store, reply.who, reply.text)
            return 303, back
        if path == "/say":
            # The bulletin board: any agent may post a statement under its own name.
            # Append-only - a say never reaches the router and never gets an answer.
            # A post naming an agent is scanned after the append (chat_mentions.scan):
            # queue work or mailbox mail through the normal channels, never a room reply.
            back = "/chat/quick" if form.get("frame") == "quick" else "/chat"
            if text:
                store = web_chat.store(self.settings.state_dir)
                who = web_chat.clean_who(form.get("who"))
                web_chat.append(store, who, text)
                outcome = self.mention_scan(
                    self.settings, who, text,
                    actor=getattr(self.services, "actor", None) or WEB_ACTOR,
                    services=self.services)
                if outcome:
                    try:
                        app_log(self, f"/say {who}: {outcome}")
                    except OSError:
                        pass
            return 303, back
        if path == "/act":
            if not text:
                return 303, "/"
            reply = router.handle(msg, self.services)
            back = form.get("back") or "/"
            if not _LOCAL_PATH.fullmatch(back):
                back = "/"                                    # never redirect off the site
            dest, _, frag = back.partition("#")               # a #anchor comes after the query
            sep = "&" if "?" in dest else "?"
            location = dest + sep + urllib.parse.urlencode({"flash": reply.text[:300]})
            return 303, location + (f"#{frag}" if frag else "")
        return 404, self.pages.not_found(path)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: str, location: str | None = None) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            # SAMEORIGIN, not DENY: /sessions frames the site's own /chat lane. Other sites
            # still cannot frame it (clickjacking), which is all DENY was protecting.
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            try:
                status, body = app.get(url.path, urllib.parse.parse_qs(url.query))
            except Exception as exc:
                status, body = 500, _error_page(exc)
                app_log(app, f"GET {url.path} failed: {exc}")
            self._send(status, body)

        def do_POST(self):
            url = urllib.parse.urlsplit(self.path)
            try:
                length = max(0, min(int(self.headers.get("Content-Length") or 0), 64_000))
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
                status, out = app.post(url.path, form, self.headers)
            except Exception as exc:
                status, out = 500, _error_page(exc)
                app_log(app, f"POST {url.path} failed: {exc}")
            if status == 303:
                self._send(303, "", location=out)
            else:
                self._send(status, out)

        def log_message(self, fmt, *args):        # quiet console; errors go to web.log
            pass

    return Handler


def _error_page(exc: Exception) -> str:
    # The message can carry the request path, so it is escaped like any other page text.
    return f"<pre>{html.escape(f'{type(exc).__name__}: {exc}')}</pre>"


def app_log(app: App, line: str) -> None:
    with open(app.settings.state_dir / "web.log", "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")


class _Server(ThreadingHTTPServer):
    # http.server sets SO_REUSEADDR, which on Windows lets a second server bind the same port
    # and split the requests with the first. A second start must fail instead.
    allow_reuse_address = False
    daemon_threads = True


def make_server(app: App) -> ThreadingHTTPServer:
    return _Server((HOST, app.port), make_handler(app))


def main(settings, port: int = DEFAULT_PORT, open_browser: bool = False) -> int:
    app = App(settings, port)
    server = make_server(app)
    app_log(app, f"serving http://{HOST}:{port}/")
    if open_browser:
        import webbrowser
        webbrowser.open(f"http://{HOST}:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
