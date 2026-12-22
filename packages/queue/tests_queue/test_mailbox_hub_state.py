"""The dead-hub memory: a connection-level failure marks a hub for DEAD_TTL_S;
request/read_all then skip it with no transport call until the window expires,
when one retry earns the hub its answer - and clears the mark. No network: the
transports are fakes, the clock is injected, HOME is tmp_path."""

import time

import pytest

from directive_queue_mcp import mailbox_client as mc
from directive_queue_mcp import mailbox_hub_state as hs

HUB = "http://hub-a:8789"
HUB2 = "http://hub-b:8789"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tmp_path


class Down:
    """A transport that fails every call at the connection level."""

    def __init__(self):
        self.calls = []

    def __call__(self, hub, tok, method, path, body, timeout):
        self.calls.append((hub, method, path, timeout))
        raise mc.HubUnreachable(f"hub unreachable at {hub}: timed out")


def test_a_connection_error_marks_the_hub_and_the_next_call_skips_the_network():
    down = Down()
    with pytest.raises(mc.MailboxError, match="hub unreachable"):
        mc.request(HUB, "tok", "GET", "/inbox?to=x", transport=down)
    assert hs.is_dead(HUB)
    with pytest.raises(mc.MailboxError, match="hub skipped: marked down at"):
        mc.request(HUB, "tok", "GET", "/inbox?to=x", transport=down)
    assert len(down.calls) == 1              # the mark was paid once, not again


def test_the_mark_expires_and_an_answer_clears_it():
    hs.mark_dead(HUB, now=time.time() - hs.DEAD_TTL_S - 1)      # 601 s ago
    calls = []
    ok = lambda hub, tok, m, p, b, t: calls.append(hub) or {"messages": []}
    mc.request(HUB, "tok", "GET", "/x", transport=ok)
    assert calls == [HUB] and not hs.is_dead(HUB)      # retried once, mark cleared


def test_only_the_live_hub_is_called_when_the_first_is_marked_dead():
    hs.mark_dead(HUB)
    calls = []
    t = lambda hub, tok, m, p, b, timeout: calls.append(hub) or {"ok": 1}
    answer, used = mc.request((HUB, HUB2), "tok", "GET", "/x", transport=t)
    assert calls == [HUB2] and used == HUB2 and answer == {"ok": 1}


def test_a_torn_health_file_reads_as_nothing_dead(tmp_path):
    path = tmp_path / ".agentflow" / "hub-health.json"
    path.parent.mkdir()
    for body in ("{not json", '["a", "b"]', '{"hub": "not-a-number"}'):
        path.write_text(body, encoding="utf-8")
        assert not hs.is_dead(HUB)


def test_the_default_timeout_is_three_seconds_and_an_explicit_one_wins():
    seen = []
    t = lambda hub, tok, m, p, b, timeout: seen.append(timeout) or {"messages": []}
    mc.request(HUB, "tok", "GET", "/x", transport=t)
    mc.request(HUB, "tok", "GET", "/x", timeout=15.0, transport=t)
    assert seen == [hs.HUB_TIMEOUT_S, 15.0] and hs.HUB_TIMEOUT_S == 3.0


def test_skip_dead_false_sees_the_real_answer_and_never_touches_the_file(monkeypatch):
    hs.mark_dead(HUB)
    monkeypatch.setattr(hs, "_load", lambda: pytest.fail("memory consulted"))
    out, _ = mc.request(HUB, "tok", "GET", "/x", transport=lambda *a: {"ok": 1},
                        skip_dead=False)
    assert out == {"ok": 1}
    with pytest.raises(mc.MailboxError, match="unreachable"):
        mc.request(HUB, "tok", "GET", "/x", transport=Down(), skip_dead=False)


def test_read_all_reports_the_skipped_hub_in_its_errors():
    hs.mark_dead(HUB)
    calls = []

    def t(hub, tok, m, p, b, timeout):
        calls.append(hub)
        return {"messages": [{"id": 1, "mid": "m1-x", "at": "t"}]}

    msgs, errors = mc.read_all((HUB, HUB2), "tok", "x", transport=t)
    assert calls == [HUB2] and [m["id"] for m in msgs] == [1]
    assert len(errors) == 1 and errors[0].startswith("hub skipped: marked down at")


def test_a_future_dated_mark_does_not_pin_the_hub_dead_forever():
    hs.mark_dead(HUB, now=time.time() + 10 * 86400)    # clock was set back since
    assert not hs.is_dead(HUB)


def test_the_memory_fails_soft_when_home_or_the_marks_are_unusable(tmp_path, monkeypatch):
    path = tmp_path / ".agentflow" / "hub-health.json"
    path.parent.mkdir()
    path.write_text('{"http://hub-a:8789": 1e999, "http://hub-b:8789": 1e30}', "utf-8")
    assert not hs.is_dead(HUB) and not hs.is_dead(HUB2)     # inf / absurd epochs
    path.write_text('{"http://hub-a:8789": ' + "9" * 400 + "}", "utf-8")   # float() overflow
    assert not hs.is_dead(HUB)

    def no_home():
        raise RuntimeError("Could not determine home directory")
    monkeypatch.setattr(hs.Path, "home", staticmethod(no_home))
    assert not hs.is_dead(HUB)
    hs.mark_dead(HUB)                       # the write failure is swallowed too
    hs.mark_alive(HUB)
