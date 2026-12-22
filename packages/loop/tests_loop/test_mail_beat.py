"""The beat's mail peek, the prompt hook's unread mail, and the bridge's health check."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import mail_beat, news
from directive_queue_mcp import mailbox_client as mc

NOW = datetime(2026, 9, 24, 21, 0, tzinfo=timezone.utc)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for name in ("AGENTFLOW_AGENT", "DQ_ACTOR", "AGENTFLOW_MAILBOX_HUB"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "home"


def install(tmp_path, block='watch = ["robert-claude-laptop"]\n'):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[mailbox]\n" + block, encoding="utf-8")
    return SimpleNamespace(source=cfg, state_dir=tmp_path / "state")


class Mail:
    """read_any's shape over an in-memory inbox; records each `since` it was asked for."""
    def __init__(self, *msgs):
        self.msgs, self.asked = list(msgs), []

    def __call__(self, s, block, since):
        self.asked.append((s.agent, since))
        return "relay", [dict(m) for m in self.msgs
                         if mc.is_new(m, since) and m["to"] == s.agent], ""


def msg(i, text="hello", to="robert-claude-laptop", verified=True):
    return {"id": i, "from": "claude-cloud", "to": to, "at": "2026-09-24T20:00:00+00:00",
            "text": text, "verified": verified}


def test_names_come_from_watch_else_the_agent(home):
    assert mail_beat.names({"watch": "a"}, {}) == ["a"]
    assert mail_beat.names({"watch": ["a", "b"]}, {"AGENTFLOW_AGENT": "c"}) == ["a", "b"]
    assert mail_beat.names({}, {"DQ_ACTOR": "c"}) == ["c"]
    assert mail_beat.names({}, {"DQ_ACTOR": "unknown"}) == []


def test_the_beat_peeks_without_moving_the_shared_cursor(tmp_path, home):
    s = install(tmp_path)
    mc.save_cursor("robert-claude-laptop", 55)                # read up to #55 already
    mail = Mail(msg(55), msg(56, "signing passed"), msg(57, "5 minute check"))
    assert mail_beat.peek(s, env={}, read=mail) == {"robert-claude-laptop": 2}
    assert mail.asked == [("robert-claude-laptop", (55, ""))]
    assert mc.load_cursor("robert-claude-laptop") == (55, "")  # still unread for the reader
    assert [r["id"] for r in mail_beat.unread(s.state_dir)] == [56, 57]

    assert mail_beat.peek(s, env={}, read=mail) == {"robert-claude-laptop": 0}
    assert mail.asked[-1] == ("robert-claude-laptop", (57, ""))  # the beat's own cursor moved
    mc.save_cursor("robert-claude-laptop", 56)                # the reader read #56
    assert [r["id"] for r in mail_beat.unread(s.state_dir)] == [57]


def test_a_read_failure_is_reported_not_raised(tmp_path, home):
    def boom(s, block, since):
        raise mc.MailboxError("no hub configured; relay: git fetch failed")
    out = mail_beat.peek(install(tmp_path), env={}, read=boom)
    assert "git fetch failed" in out["robert-claude-laptop"]["error"]


def test_nothing_without_a_mailbox_block_or_a_name(tmp_path, home):
    assert mail_beat.peek(SimpleNamespace(source=None, state_dir=tmp_path), env={},
                          read=Mail()) == {}
    assert mail_beat.peek(install(tmp_path, block=""), env={}, read=Mail()) == {}


def test_the_prompt_hook_shows_each_unread_message_once_per_session(tmp_path, home):
    s = install(tmp_path)
    mail_beat.peek(s, env={}, read=Mail(msg(56, "x" * 300), msg(57, "unsigned", verified="unsigned")))

    def quiet(*a, **k):                                           # no git: no notes, no rows
        return ""
    lines = news.for_session(tmp_path, s.state_dir, "sess-1", git=quiet, ahead=lambda: [])
    assert [ln.split(" for ")[0] for ln in lines] == ["mail #56", "mail #57"]
    assert "(signed, unread" in lines[0] and lines[0].endswith("...")
    assert "(unsigned, unread" in lines[1]
    assert news.for_session(tmp_path, s.state_dir, "sess-1", git=quiet, ahead=lambda: []) == []
    other = news.for_session(tmp_path, s.state_dir, "sess-2", git=quiet, ahead=lambda: [])
    assert len(other) == 2                                        # a new session is told too
    mc.save_cursor("robert-claude-laptop", 57)
    assert news.for_session(tmp_path, s.state_dir, "sess-3", git=quiet, ahead=lambda: []) == []
    assert "and mail" in news.hook_payload(lines)["hookSpecificOutput"]["additionalContext"]


def test_bridge_health_is_silent_until_a_bridge_runs_then_warns_when_stuck(tmp_path):
    sd = tmp_path / "state"
    assert mail_beat.bridge_check(sd, NOW) == []
    mail_beat.record_round(sd, now=NOW - timedelta(minutes=1))
    [(ok, text)] = mail_beat.bridge_check(sd, NOW)
    assert ok and "last round ok 1 min ago" in text

    for i in range(3):                                            # the 2026-09-24 wedge
        mail_beat.record_round(sd, error="hub refused: 429 already wrote to all",
                               now=NOW + timedelta(minutes=i))
    [(ok, text)] = mail_beat.bridge_check(sd, NOW + timedelta(minutes=3))
    assert not ok and "3 round(s) failing" in text and "429" in text

    mail_beat.record_round(sd, refused=1, now=NOW + timedelta(minutes=4))
    [(ok, text)] = mail_beat.bridge_check(sd, NOW + timedelta(minutes=5))
    assert ok and "1 line(s) refused" in text
    [(ok, text)] = mail_beat.bridge_check(sd, NOW + timedelta(minutes=30))
    assert not ok and "no round for 26 min" in text


def test_clean_round_clears_last_error(tmp_path):
    """The sticky last_error: the 2026-10-10 file still showed an 11:19 DNS failure
    at 15:53 with failing_rounds 0 - a clean round clears it."""
    sd = tmp_path / "state"
    mail_beat.record_round(sd, error="hub unreachable: DNS failed", now=NOW)
    health = mail_beat._load_json(sd / mail_beat.HEALTH_FILE)
    assert health["last_error"] == "hub unreachable: DNS failed"
    health = mail_beat.record_round(sd, now=NOW + timedelta(minutes=1))
    assert health["last_error"] == "" and health["failing_rounds"] == 0
    assert health["last_ok"]


def test_refused_last_round_field(tmp_path):
    """`refused` stays cumulative; `refused_last_round` is this round's count and
    it is the number doctor's tail reports."""
    sd = tmp_path / "state"
    mail_beat.record_round(sd, refused=3, now=NOW - timedelta(minutes=1))
    health = mail_beat.record_round(sd, refused=2, now=NOW)
    assert health["refused"] == 5 and health["refused_last_round"] == 2
    [(ok, text)] = mail_beat.bridge_check(sd, NOW + timedelta(minutes=1))
    assert ok and "2 line(s) refused" in text and "last round" in text


def test_doctor_reports_the_bridge(tmp_path, home):
    from agentflow_loop import doctor
    s = install(tmp_path, block='relay = "claude/mailbox-relay"\n')
    mail_beat.record_round(s.state_dir)
    lines = [text for _ok, text in doctor.mailbox_checks(s, probe=lambda hub: (True, "answers"))]
    assert any(t.startswith("mailbox bridge: last round ok") for t in lines)
