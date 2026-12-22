"""The beat's mail read and the wake probe ride hub AND relay, and never move the cursor.

A laptop hub that is offline must not turn every beat into `mail: unknown`: mail is async
over the git relay. Real git against a local bare remote for the relay; the hub is the
`mailbox_client.read_all` seam, dead or alive.
"""

import subprocess

import pytest

from agentflow_loop import beat_report, mail_beat, waiting
from agentflow_loop import mailbox_relay as mr
from agentflow_loop import mailbox_peer_transports as mpt
from directive_queue_mcp import mailbox_client as mc

AGENT = "claude-cloud"


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("AGENTFLOW_AGENT", AGENT)
    for name in ("DQ_ACTOR", "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_AGENT_ID"):
        monkeypatch.delenv(name, raising=False)
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    block = {"hub_url": "http://100.0.0.1:8789", "token_file": str(tok)}
    monkeypatch.setattr(mc, "config_block", lambda env=None: block)
    return tmp_path / "home"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    path = tmp_path / "cloud"
    git(tmp_path, "clone", "-q", str(origin), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    (path / "README.md").write_text("checkout\n")
    branch = mr.Branch(path)
    monkeypatch.setattr(mr, "open_relay", lambda block, repo=None, env=None: branch)
    return branch


def put(relay, mid, text):
    relay.append(mr.inbox_path(AGENT), [{"mid": mid, "from": "peer", "to": AGENT,
                                         "text": text, "at": "2026-10-23T10:00:00+00:00"}], "m")


def hub_down(monkeypatch):
    monkeypatch.setattr(mc, "read_all", lambda *a, **k: (
        [], ["hub unreachable at http://100.0.0.1:8789: timed out"]))


def tree(home):
    """Every file under HOME with its bytes: a read that touched the cursor changes it."""
    return {str(p): p.read_bytes() for p in home.rglob("*") if p.is_file()}


def test_hub_down_relay_has_mail_is_returned_not_an_error(home, relay, monkeypatch):
    hub_down(monkeypatch)
    put(relay, "01AAA000000000000000000AAA-x", "via the relay")
    assert [m["text"] for m in beat_report._mail_new(None)] == ["via the relay"]


def test_hub_down_and_relay_down_is_the_only_unknown(home, relay, monkeypatch):
    hub_down(monkeypatch)

    def broken(*a, **k):
        raise RuntimeError("relay fetch failed")

    monkeypatch.setattr(mpt.RelayTransport, "inbox", broken)
    with pytest.raises(mc.MailboxError, match="hub unreachable"):
        beat_report._mail_new(None)
    monkeypatch.undo()                                   # relay off, hub still down
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENTFLOW_AGENT", AGENT)
    monkeypatch.setattr(mc, "config_block", lambda env=None: {
        "hub_url": "http://100.0.0.1:8789", "token_file": str(home.parent / "mailbox.token")})
    hub_down(monkeypatch)
    monkeypatch.setattr(mr, "open_relay", lambda *a, **k: None)
    with pytest.raises(mc.MailboxError, match="hub unreachable"):
        beat_report._mail_new(None)


def test_hub_and_relay_merge_deduped(home, relay, monkeypatch):
    both = {"mid": "01AAA000000000000000000AAA-x", "from": "peer", "to": AGENT,
            "text": "both roads", "at": "2026-10-23T10:00:00+00:00", "id": 5}
    only_hub = {"mid": "01BBB000000000000000000BBB-x", "from": "peer", "to": AGENT,
                "text": "hub only", "at": "2026-10-23T10:01:00+00:00", "id": 6}
    monkeypatch.setattr(mc, "read_all", lambda *a, **k: ([both, only_hub], []))
    put(relay, both["mid"], "both roads")
    assert [m["text"] for m in beat_report._mail_new(None)] == ["both roads", "hub only"]


def test_the_report_read_never_touches_the_cursor(home, relay, monkeypatch):
    hub_down(monkeypatch)
    put(relay, "01AAA000000000000000000AAA-x", "unread")
    mc.save_cursor(AGENT, (3, ""))
    before = tree(home)
    assert before                                        # a cursor file really exists
    assert len(beat_report._mail_new(None)) == 1
    assert len(beat_report._mail_new(None)) == 1         # still unread: nothing consumed
    assert tree(home) == before
    assert mc.load_cursor(AGENT) == (3, "")
    # and with no cursor file at all, none is created (no relay-<agent> adoption either)
    for p in list(home.rglob("*cursor*")):
        p.unlink()
    beat_report._mail_new(None)
    assert not list(home.rglob("*cursor*"))


def test_new_since_leaves_the_failure_note_for_the_digest(home, relay, monkeypatch):
    hub_down(monkeypatch)
    s = mc.settings()
    monkeypatch.setattr(mpt.RelayTransport, "inbox", lambda *a, **k: (_ for _ in ()).throw(OSError("git down")))
    with pytest.raises(mc.MailboxError) as err:
        mail_beat.new_since(s, mc.config_block(), (0, ""))
    assert "hub unreachable" in str(err.value) and "git down" in str(err.value)


def test_wake_probe_sees_relay_mail_while_the_hub_is_down(home, relay, monkeypatch):
    hub_down(monkeypatch)
    newest = waiting._mail_probe()
    assert newest((0, "")) == (0, "")                    # nothing yet: no change
    put(relay, "01AAA000000000000000000AAA-x", "wake me")
    mc.save_cursor(AGENT, (2, ""))
    before = tree(home)
    got = newest((0, ""))
    assert got != (0, "") and got[1] == "01AAA000000000000000000AAA-x"
    assert tree(home) == before                          # the probe never writes a cursor


def test_wake_probe_is_quiet_when_every_road_failed(home, relay, monkeypatch):
    hub_down(monkeypatch)
    monkeypatch.setattr(mr, "open_relay", lambda *a, **k: None)
    assert waiting._mail_probe()((0, "")) is None
