"""The read side of the mailbox history digest (mailbox_history_ref): the soft
limit lookup, the hub fetch of the stored digest file, and the garnish that
mailbox_read adds - the file itself for mode="digest", a path-plus-counts ref
otherwise, and nothing at or under the soft limit or when no file exists."""

from types import SimpleNamespace

from directive_queue_mcp import mailbox_client as mc
from directive_queue_mcp import mailbox_history_ref as hr

S = SimpleNamespace(hubs=["http://hub"], token_file="t.tok", agent="devin-overseer")
HIST = {"through_seq": 42, "updated_at": "2026-10-08T10:00:00+00:00",
        "needs_action": [{"id": 7}, {"id": 9}], "messages": [{"id": 1}]}
HINT = ("unread over the 3 soft limit - the rolling history digest catches up "
        "in one read: mailbox_read(mode='digest')")


def _msgs(n):
    return [{"id": i} for i in range(1, n + 1)]


def _hub(monkeypatch, answer=None, exc=None, token_exc=None):
    calls = []

    def fake(hubs, tok, method, path, *a, **k):
        calls.append((hubs, tok, method, path))
        if exc is not None:
            raise exc
        return answer, None

    def fake_token(token_file):
        if token_exc is not None:
            raise token_exc
        return "TOK"

    monkeypatch.setattr(mc, "request", fake)
    monkeypatch.setattr(mc, "token", fake_token)
    return calls


def _env(monkeypatch, answer=HIST, soft=3):
    _hub(monkeypatch, answer={"history": answer})
    monkeypatch.setattr(mc, "config_block",
                        lambda env=None: {"manager": {"unread_soft": soft}})


# ---- unread_soft ---------------------------------------------------------------


def test_default_soft_limit_is_the_retention_value():
    assert hr.DEFAULT_UNREAD_SOFT == 30


def test_unread_soft_reads_the_install_value_and_coerces_strings():
    assert hr.unread_soft({"manager": {"unread_soft": 5}}) == 5
    assert hr.unread_soft({"manager": {"unread_soft": "12"}}) == 12


def test_unread_soft_falls_back_to_default_on_missing_or_bad_values():
    assert hr.unread_soft(None) == 30
    assert hr.unread_soft({}) == 30
    assert hr.unread_soft({"manager": None}) == 30
    assert hr.unread_soft({"manager": {"unread_soft": None}}) == 30
    assert hr.unread_soft({"manager": {"unread_soft": "abc"}}) == 30


# ---- fetch ---------------------------------------------------------------------


def test_fetch_without_hub_token_or_agent_asks_nobody(monkeypatch):
    calls = _hub(monkeypatch, answer={"history": HIST})
    assert hr.fetch(SimpleNamespace(hubs=[], token_file="t", agent="a")) is None
    assert hr.fetch(SimpleNamespace(hubs=["h"], token_file="", agent="a")) is None
    assert hr.fetch(SimpleNamespace(hubs=["h"], token_file="t", agent="")) is None
    assert calls == []


def test_fetch_returns_the_stored_history_from_the_agent_path(monkeypatch):
    calls = _hub(monkeypatch, answer={"history": HIST})
    assert hr.fetch(S) == HIST
    assert calls == [(["http://hub"], "TOK", "GET", "/history/devin-overseer")]


def test_fetch_malformed_answers_are_nothing(monkeypatch):
    for answer in ([HIST], {"history": None}, {"history": ["x"]}, {}, "text"):
        _hub(monkeypatch, answer=answer)
        assert hr.fetch(S) is None


def test_fetch_any_failure_is_nothing(monkeypatch):
    _hub(monkeypatch, exc=OSError("hub down"))
    assert hr.fetch(S) is None
    _hub(monkeypatch, exc=RuntimeError("boom"))
    assert hr.fetch(S) is None
    _hub(monkeypatch, answer={"history": HIST}, token_exc=ValueError("no token"))
    assert hr.fetch(S) is None


# ---- garnish -------------------------------------------------------------------


def test_digest_mode_serves_the_stored_file_itself(monkeypatch):
    _env(monkeypatch)
    assert hr.garnish(S, {}, {}, mode="digest", first=False) == {"history": HIST}


def test_no_file_or_no_hub_means_no_garnish(monkeypatch):
    _env(monkeypatch, answer=None)
    assert hr.garnish(S, {"messages": _msgs(5)}, {"remaining": 9},
                      mode="messages", first=True) == {}
    _env(monkeypatch)
    no_hub = SimpleNamespace(hubs=[], token_file="t", agent="devin-overseer")
    assert hr.garnish(no_hub, {}, {}, mode="digest", first=False) == {}


def test_first_read_guard_carries_a_ref_with_zero_unread(monkeypatch):
    _env(monkeypatch, soft=3)
    assert hr.garnish(S, {}, {}, mode="messages", first=True) == {
        "history_digest": {"ref": "/history/devin-overseer", "through_seq": 42,
                           "updated_at": "2026-10-08T10:00:00+00:00",
                           "needs_action": 2, "unread": 0, "hint": HINT}}


def test_plain_read_at_the_soft_limit_is_byte_identical(monkeypatch):
    _env(monkeypatch, soft=3)
    out = {"messages": _msgs(2)}
    assert hr.garnish(S, out, {"remaining": 1}, mode="messages", first=False) == {}


def test_plain_read_over_the_soft_limit_adds_a_ref_with_counts(monkeypatch):
    _env(monkeypatch, soft=3)
    out = {"messages": _msgs(3)}
    assert hr.garnish(S, out, {"remaining": 1}, mode="messages", first=False) == {
        "history_digest": {"ref": "/history/devin-overseer", "through_seq": 42,
                           "updated_at": "2026-10-08T10:00:00+00:00",
                           "needs_action": 2, "unread": 4, "hint": HINT}}


def test_missing_counts_are_treated_as_zero(monkeypatch):
    _env(monkeypatch, soft=3)
    assert hr.garnish(S, {"messages": None}, {}, mode="messages", first=False) == {}
    assert hr.garnish(S, {}, {"remaining": None}, mode="messages", first=False) == {}


def test_other_modes_never_garnish_a_plain_view(monkeypatch):
    _env(monkeypatch, soft=3)
    out = {"messages": _msgs(9)}
    assert hr.garnish(S, out, {"remaining": 9}, mode="stats", first=False) == {}
    assert hr.garnish(S, out, {"remaining": 9}, mode="", first=False) == {}


def test_unreadable_soft_limit_uses_the_default_thirty(monkeypatch):
    _env(monkeypatch, soft="x")
    out = {"messages": _msgs(4)}
    assert hr.garnish(S, out, {"remaining": 0}, mode="messages", first=False) == {}
