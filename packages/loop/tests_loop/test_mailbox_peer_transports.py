"""The transport matrix: fan-out over local/hub/relay/fastpath/spool, canned
fakes and a fake clock - never a real hub, never real network."""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox_peer_transports as mpt
from agentflow_loop.mailbox import Store
from directive_queue_mcp.mailbox_client import MailboxError


def _mail(mid="01HXYZ-test", to="robert-claude-laptop", text="hello"):
    return {"mid": mid, "from": "claude-cloud", "to": to, "text": text,
            "at": "2026-10-15T00:00:00+00:00", "kind": "fyi"}


class FakeTransport:
    """A canned road: `fail` makes it unreachable, `view` is its inbox answer."""

    def __init__(self, name, view=(), fail=None):
        self.name, self._view, self.fail = name, list(view), fail
        self.carried = []

    def carry(self, mail):
        if self.fail:
            raise self.fail
        self.carried.append(dict(mail))
        return f"{self.name}-receipt"

    def inbox(self, agent, since=(0, "")):
        if self.fail:
            raise self.fail
        return [m for m in self._view if str(m.get("to") or "") in (agent, "all")]


# ---- send_any: fan-out, local-first, refusals ---------------------------------

def test_send_with_every_transport_down_still_lands_in_the_local_store(tmp_path):
    store = Store(tmp_path / "local.jsonl")
    mail = _mail()
    got = mpt.send_any(mail, transports=[mpt.LocalTransport(store),
                                         FakeTransport("hub", fail=OSError("down")),
                                         FakeTransport("relay", fail=OSError("down"))])
    assert got["delivered_via"] == ["local"] and got["via"] == "local"
    assert [m["mid"] for m in store.messages()] == [mail["mid"]]
    assert set(got["errors"]) == {"hub", "relay"}


def test_every_live_transport_carries_the_mail(tmp_path):
    store = Store(tmp_path / "local.jsonl")
    hub = FakeTransport("hub")
    relay = FakeTransport("relay")
    fast = FakeTransport("fastpath:tower")
    spool = FakeTransport("spool")
    got = mpt.send_any(_mail(), transports=[mpt.LocalTransport(store),
                                          hub, relay, fast, spool])
    assert got["delivered_via"] == ["local", "hub", "relay", "fastpath:tower", "spool"]
    assert got["via"] == "hub" and got["seq"] == "hub-receipt"
    assert all(t.carried for t in (hub, relay, fast, spool))


def test_a_hub_refusal_still_raises_even_when_other_roads_carry(tmp_path):
    store = Store(tmp_path / "local.jsonl")
    relay = FakeTransport("relay")
    with pytest.raises(MailboxError, match="refused"):
        mpt.send_any(_mail(), transports=[mpt.LocalTransport(store),
                                          FakeTransport("hub", fail=MailboxError(
                                              "refused: bad token")), relay])
    # the refusal aborted the fan-out before relay - the local copy remains
    assert not relay.carried and store.messages()


def test_a_dead_letter_refusal_raises_only_when_nothing_carried(tmp_path):
    from agentflow_loop import mailbox_relay as mr
    branch = mr.Branch(tmp_path)          # a Branch with no remote; send refuses early
    store = Store(tmp_path / "local.jsonl")
    with pytest.raises(MailboxError, match="declares"):
        mpt.send_any(_mail(to="undeclared-name-x"),
                     transports=[mpt.LocalTransport(store), mpt.RelayTransport(branch)])


# ---- read_any: merged views, dedup by global id ---------------------------------

def test_read_merges_relay_and_hub_views_by_global_id_with_no_duplicates(tmp_path):
    store = Store(tmp_path / "local.jsonl")
    mail = _mail()
    store.admit(dict(mail))
    dup = dict(mail)                                   # the same mid carried twice
    hub = FakeTransport("hub", view=[dup])
    relay = FakeTransport("relay", view=[dict(mail), _mail(mid="01HXYZ-two")])
    got = mpt.read_any("robert-claude-laptop",
                       transports=[mpt.LocalTransport(store), hub, relay])
    assert sorted(m["mid"] for m in got["messages"]) == ["01HXYZ-test", "01HXYZ-two"]
    assert set(got["answered"]) == {"local", "hub", "relay"}


def test_a_dead_transport_is_an_error_note_not_a_read_failure(tmp_path):
    got = mpt.read_any("robert-claude-laptop",
                       transports=[FakeTransport("hub", fail=OSError("unreachable")),
                                   FakeTransport("relay", view=[_mail()])])
    assert [m["mid"] for m in got["messages"]] == ["01HXYZ-test"]
    assert "hub" in got["errors"]


# ---- carry records feed mail-sync.json -------------------------------------------

def test_send_and_read_write_per_transport_carry_records(tmp_path):
    store = Store(tmp_path / "local.jsonl")
    got = mpt.send_any(_mail(), transports=[mpt.LocalTransport(store),
                                          FakeTransport("relay", fail=OSError("no"))],
                       state_dir=tmp_path)
    data = json.loads((tmp_path / "mail-sync.json").read_text(encoding="utf-8"))
    assert data["transports"]["local"]["last_ok"]
    assert data["transports"]["relay"]["last_error"]
    assert got["delivered_via"] == ["local"] and data["pending"] == ["01HXYZ-test"]


# ---- the spool drop -------------------------------------------------------------

def test_the_spool_drop_writes_out_and_reads_in(tmp_path):
    spool = mpt.SpoolTransport(tmp_path / "spool")
    spool.carry(_mail())
    written = json.loads(next((tmp_path / "spool" / "out").glob("*.json"))
                         .read_text(encoding="utf-8"))
    assert written["mid"] == "01HXYZ-test"
    (tmp_path / "spool" / "in").mkdir()
    (tmp_path / "spool" / "in" / "m1.json").write_text(json.dumps(_mail(mid="01HXYZ-m1")))
    (tmp_path / "spool" / "in" / "m2.json").write_text(json.dumps(_mail(mid="01HXYZ-m2",
                                                                       to="someone-else")))
    assert [m["mid"] for m in spool.inbox("robert-claude-laptop")] == ["01HXYZ-m1"]


# ---- the fastpath transport: a peer's collective-serve /mail -------------------------------

class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return json.dumps(self._body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fastpath_posts_mail_and_serves_the_peers_view():
    calls = []

    def urlopen(req, timeout=None):
        calls.append((req.full_url, req.get_method()))
        if req.data:
            return _Resp(201, {"stored": "ok"})
        return _Resp(200, {"messages": [{"mid": "01HXYZ-m1", "to": "me", "text": "hi"}]})

    t = mpt.FastpathTransport("tower", "http://tower:8788/", "tok", urlopen=urlopen)
    t.carry(_mail())
    assert calls[0] == ("http://tower:8788/mail", "POST")
    assert [m["mid"] for m in t.inbox("me")] == ["01HXYZ-m1"]
    assert calls[1] == ("http://tower:8788/mail?to=me", "GET")


def test_fastpath_unreachable_is_a_transport_error():
    def dead(req, timeout=None):
        raise OSError("timed out")

    t = mpt.FastpathTransport("tower", "http://tower:8788", "tok", urlopen=dead)
    with pytest.raises(mpt.TransportError, match="fastpath:tower"):
        t.carry(_mail())


# ---- transports_for ordering -------------------------------------------------------

def test_transports_for_orders_local_hub_relay_fastpath_spool(tmp_path, monkeypatch):
    monkeypatch.setattr(mpt, "_state_dir", lambda *a, **k: tmp_path)
    s = SimpleNamespace(hubs=("http://h:8789",), token_file=str(tmp_path / "tok"),
                        install="test", agent_id="", work_id="")
    block = {"store": str(tmp_path / "hub.jsonl"),
             "relay": "mailbox-relay",
             "replication": {"spool_dir": str(tmp_path / "spool")}}
    from agentflow_loop import mailbox_relay as mr
    monkeypatch.setattr(mr, "open_relay", lambda b: object())
    ts = mpt.transports_for(s, block, env={})
    assert [t.name for t in ts] == ["local", "hub", "relay", "spool"]


# ---- hello degrades to unreachable, never a refusal --------------------------------

def test_hello_with_zero_transports_live_answers_locally(tmp_path):
    from types import SimpleNamespace as NS
    from agentflow_loop import intro
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nrelay = false\n', encoding="utf-8")
    st = NS(state_dir=tmp_path, source=cfg)
    f = {"name": "test", "os": "Windows", "pulse_levels": [], "pulse_minutes": "5",
         "telegram": False, "slack": False, "fastpath_port": 0, "agents": [],
         "peers": [], "mailbox_as": "robert-claude-laptop", "live_runs": 0,
         "waiting": 0, "power": "normal"}
    out = intro.hello(st, f=f)
    # unreachable is a health line, never a refusal: the mail sat in the local store
    assert "stored locally" in out and "unreachable" in out and "not sent" not in out
    local = tmp_path / "mailbox-local.jsonl"
    assert json.loads(local.read_text().strip().splitlines()[0])["to"] == "all"
