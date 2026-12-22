"""tui_feed - the chat feed's non-event sources: directive queue-log lines, the
mailbox reader seam, the intro header line and the shared decisions numbering.
Directives here are SimpleNamespaces carrying the two attributes feed_lines
reads, exactly the shape scanner.DirectiveInfo hands over.
"""

from types import SimpleNamespace

from agentflow_loop import tick, tui_feed
from directive_queue_mcp import mailbox_client


def directive(title, *log):
    return SimpleNamespace(title=title, queue_log=tuple(log))


# --- feed_lines: every directive's queue log, newest first --------------------

def test_entries_sort_newest_first_across_directives():
    a = directive("Alpha",
                  "2026-09-23 09:00 · robert · none → Queued",
                  "2026-09-23 15:46 · dispatcher · Queued → Approved")
    b = directive("Beta", "2026-09-24 08:15 · devin · Approved → In progress")
    assert tui_feed.feed_lines((a, b), 10) == (
        "08:15 Beta: devin · Approved → In progress",
        "15:46 Alpha: dispatcher · Queued → Approved",
        "09:00 Alpha: robert · none → Queued",
    )


def test_a_date_only_entry_shows_the_date():
    d = directive("Old", "2026-09-20 · robert · none → Queued")
    assert tui_feed.feed_lines((d,), 5) == ("2026-09-20 Old: robert · none → Queued",)


def test_an_unparseable_entry_passes_through_and_sorts_below_stamped_rows():
    d = directive("Draft",
                  "2026-09-25 12:00 · dispatcher · Queued → In progress",
                  "free-form note without a stamp")
    assert tui_feed.feed_lines((d,), 5) == (
        "12:00 Draft: dispatcher · Queued → In progress",
        "Draft: free-form note without a stamp",
    )


def test_limit_truncates_after_the_sort():
    d = directive("Busy",
                  "2026-09-23 09:00 · a · none → Queued",
                  "2026-09-23 10:00 · a · Queued → Approved",
                  "2026-09-23 11:00 · a · Approved → In progress")
    assert tui_feed.feed_lines((d,), 2) == (
        "11:00 Busy: a · Approved → In progress",
        "10:00 Busy: a · Queued → Approved",
    )


def test_no_log_entries_is_an_empty_feed():
    assert tui_feed.feed_lines((), 5) == ()
    assert tui_feed.feed_lines((directive("Quiet"),), 5) == ()


# --- mail_reader: None without a [mailbox], else a (since) -> messages call ---

def _install(tmp_path, block=""):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(block, encoding="utf-8")
    return SimpleNamespace(source=cfg)


def test_no_mailbox_block_is_no_reader(tmp_path):
    assert tui_feed.mail_reader(_install(tmp_path)) is None


def test_a_hub_without_a_token_file_is_no_reader(tmp_path):
    s = _install(tmp_path, '[mailbox]\nhub_url = "http://hub-one:8789"\n')
    assert tui_feed.mail_reader(s) is None


def test_a_token_file_without_a_hub_is_no_reader(tmp_path):
    s = _install(tmp_path, f'[mailbox]\ntoken_file = "{tmp_path.as_posix()}/t.token"\n')
    assert tui_feed.mail_reader(s) is None


def test_a_configured_mailbox_returns_a_read_callable(tmp_path, monkeypatch):
    tok = tmp_path / "mailbox.token"
    tok.write_text("secret\n", encoding="utf-8")
    s = _install(tmp_path, '[mailbox]\n'
                           'hub_url = "http://hub-one:8789, http://hub-two:8789"\n'
                           f'token_file = "{tok.as_posix()}"\n')
    calls = []

    def fake_read(hubs, token, name, since, **kw):
        calls.append((hubs, token, name, since))
        return [{"id": 7, "text": "hi"}]

    monkeypatch.setattr(mailbox_client, "read", fake_read)
    read = tui_feed.mail_reader(s)
    assert read(4) == [{"id": 7, "text": "hi"}]
    assert calls == [(("http://hub-one:8789", "http://hub-two:8789"),
                      "secret", "robert-claude", 4)]


# --- intro_line: the B3 header sentence, with a fallback ----------------------

def test_the_intro_line_is_the_installs_intro():
    settings = SimpleNamespace(name="test-install", source="", protected=(),
                               collective={},
                               pulse=SimpleNamespace(levels=("flow",),
                                                     flow_minutes=(3, 5)))
    line = tui_feed.intro_line(settings)
    assert line.startswith("I am test-install, an AgentFlow install on ")
    assert "run the pulse (flow) every 3-5 minutes" in line
    assert "My peers: none configured." in line


def test_a_broken_intro_read_falls_back_to_the_install_name():
    line = tui_feed.intro_line(SimpleNamespace())
    assert line.startswith("AgentFlow (intro unavailable:")
    line = tui_feed.intro_line(SimpleNamespace(name="test-install",
                                               collective="not-a-dict"))
    assert line.startswith("test-install (intro unavailable:")


# --- numbered_decisions: the shared numbering, () when it cannot be read ------

def test_numbered_decisions_returns_the_shared_numbering_as_a_tuple(monkeypatch):
    rows = ["1. Alpha", "2. Beta"]
    monkeypatch.setattr(tick, "numbered_decisions", lambda s: rows)
    assert tui_feed.numbered_decisions(object()) == ("1. Alpha", "2. Beta")


def test_numbered_decisions_is_empty_when_the_numbering_cannot_be_read(monkeypatch):
    def boom(s):
        raise OSError("no queue readable")

    monkeypatch.setattr(tick, "numbered_decisions", boom)
    assert tui_feed.numbered_decisions(object()) == ()
