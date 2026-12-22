"""The /sessions page: configured panes get a liveness probe (http urls) or a lane
badge (portal-internal paths), and render as one card each."""

import urllib.error
from types import SimpleNamespace

import pytest

from agentflow_web import data, pages


def pane(name="Claude", agent="claude", kind="terminal", url="http://127.0.0.1:7681"):
    return SimpleNamespace(name=name, agent=agent, kind=kind, url=url)


def install(*panes):
    return SimpleNamespace(web=SimpleNamespace(panes=list(panes)))


class Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_sessions_probes_http_panes_and_marks_internal_urls_as_lanes(monkeypatch):
    def fake_urlopen(url, timeout):
        assert timeout == 1.5
        if url == "http://down:1":
            raise OSError("refused")
        if url == "http://moved:1":
            raise urllib.error.HTTPError(url, 302, "Found", {}, None)
        if url == "http://broken:1":
            raise urllib.error.HTTPError(url, 500, "Boom", {}, None)
        return Resp(200)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    rows = data.sessions(install(
        pane(url="http://up:1"),
        pane(name="Tobor", agent="tobor", kind="chat", url="/chat?lane=tobor"),
        pane(name="Moved", url="http://moved:1"),
        pane(name="Broken", url="http://broken:1"),
        pane(name="Down", url="http://down:1")))
    assert [r["up"] for r in rows] == [True, None, True, False, False]
    assert rows[1] == {"name": "Tobor", "agent": "tobor", "kind": "chat",
                       "url": "/chat?lane=tobor", "up": None}


def test_sessions_with_no_panes_is_an_empty_list():
    assert data.sessions(install()) == []


PANES = [
    {"name": "Claude <x>", "agent": "claude", "kind": "terminal",
     "url": "http://127.0.0.1:7681", "up": True},
    {"name": "Tobor", "agent": "tobor", "kind": "chat",
     "url": "/chat?lane=tobor", "up": None},
    {"name": "Status", "agent": "status", "kind": "link",
     "url": "https://status.example.com", "up": False},
]


def test_sessions_page_renders_each_kind_with_its_badge():
    html = pages.sessions(PANES, "t0k")
    assert 'href="/#sessions" aria-current="page"' in html
    assert 'iframe class="pane" src="http://127.0.0.1:7681"' in html
    assert 'iframe class="pane" src="/chat?lane=tobor"' in html
    assert 'allow="clipboard-read; clipboard-write"' in html
    assert ">up</span>" in html and ">down</span>" in html and ">lane</span>" in html
    assert '>Open Status</a>' in html and 'href="https://status.example.com"' in html
    assert "open in tab" in html


def test_sessions_page_escapes_config_strings():
    html = pages.sessions(PANES, "t0k")
    assert "Claude &lt;x&gt;" in html and "<x>" not in html


def test_sessions_page_empty_state_points_at_the_config():
    html = pages.sessions([], "t0k")
    assert "[[web.pane]]" in html and "agentflow.toml" in html and "<iframe" not in html
