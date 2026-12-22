"""The mailbox as every agent's default: [mailbox] config, hub fallback, shared cursor, and
the directive-queue MCP tools. No network - a fake transport stands in for the hub."""

import os

import pytest

from directive_queue_mcp import mailbox_client as mc
from directive_queue_mcp import server


def toml(tmp_path, body):
    p = tmp_path / "agentflow.toml"
    p.write_text(body, encoding="utf-8")
    return {"AGENTFLOW_CONFIG": str(p)}


def token_file(tmp_path, value="s3cret"):
    p = tmp_path / "mailbox.token"
    p.write_text(value, encoding="utf-8")
    os.chmod(p, 0o600)
    return p


class Hub:
    """A fake transport: named hubs that answer, or refuse, and a record of every call."""

    def __init__(self, up=("http://b:8789",), inbox=()):
        self.up, self.inbox, self.calls = set(up), list(inbox), []

    def __call__(self, hub, tok, method, path, body, timeout):
        self.calls.append((hub, method, path, body, tok))
        if hub not in self.up:
            raise mc.MailboxError(f"hub unreachable at {hub}: timed out")
        if method == "POST":
            return {"id": 41}
        params = dict(p.split("=", 1) for p in path.split("?", 1)[-1].split("&"))
        since = int(params.get("since") or 0)
        key = params.get("key")
        if key is None:                                    # no key param: the legacy rule
            return {"messages": [m for m in self.inbox if m["id"] > since]}
        return {"messages": [m for m in self.inbox        # pair mode, like the real hub
                             if (m["mid"] > key if m.get("mid") else m["id"] > since)]}


def test_config_block_names_the_hub_token_and_identity(tmp_path):
    env = toml(tmp_path, '[mailbox]\nhub_url = ["http://a:8789/", "http://b:8789"]\n'
                         'token_file = "~/t.token"\n')
    s = mc.settings(env, actor="devin-overseer")
    assert s.hubs == ("http://a:8789", "http://b:8789")
    assert s.token_file == os.path.expanduser("~/t.token")
    assert s.agent == "devin-overseer" and s.problems == ()


def test_env_overrides_the_config_for_one_shell(tmp_path):
    env = toml(tmp_path, '[mailbox]\nhub_url = "http://a:8789"\ntoken_file = "x"\n')
    env.update(AGENTFLOW_MAILBOX_HUB="http://c:8789, http://d:8789",
               AGENTFLOW_MAILBOX_TOKEN_FILE="y", AGENTFLOW_AGENT="claude-cloud")
    s = mc.settings(env, actor="robert-claude-laptop")
    assert s.hubs == ("http://c:8789", "http://d:8789") and s.token_file == "y"
    assert s.agent == "claude-cloud"


def test_missing_pieces_are_named_not_guessed():
    s = mc.settings({}, actor="unknown")
    assert len(s.problems) == 3
    assert any("[mailbox] hub_url" in p for p in s.problems)
    assert any("DQ_ACTOR" in p for p in s.problems)


def test_a_read_falls_back_to_the_next_hub_and_a_total_outage_names_each():
    hub = Hub(up={"http://b:8789"}, inbox=[{"id": 1}])
    assert mc.read(("http://a:8789", "http://b:8789"), "t", "x", transport=hub) == [{"id": 1}]
    assert [c[0] for c in hub.calls] == ["http://a:8789", "http://b:8789"]
    with pytest.raises(mc.MailboxError) as err:
        mc.send(("http://a:8789", "http://z:8789"), "t", "x", "y", "hi", transport=Hub(up=()))
    assert "http://a:8789" in str(err.value) and "http://z:8789" in str(err.value)


def test_a_refusal_or_a_loopback_never_marks_a_hub_dead(tmp_path, monkeypatch):
    """The dead-hub memory takes connection-level failures only: `hub refused` is a
    mistake to fix, not a down hub, and a loopback hub is always tried
    (mailbox_hub_state.mark_dead's own guard covers the URL forms)."""
    from directive_queue_mcp import mailbox_hub_state as hs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    def refused(*a):
        raise mc.MailboxError("hub refused (401): bad token")

    def down(*a):
        raise mc.HubUnreachable("hub unreachable at http://127.0.0.1:8789: timed out")

    for url, transport in (("http://h:8789", refused),
                           ("http://127.0.0.1:8789", down),
                           ("http://localhost:8789", down)):
        with pytest.raises(mc.MailboxError):
            mc.request(url, "t", "GET", "/x", transport=transport)
    assert not (tmp_path / ".agentflow" / "hub-health.json").exists()
    assert not any(hs.is_dead(u) for u in
                   ("http://h:8789", "http://127.0.0.1:8789", "http://localhost:8789"))


def test_the_cursor_moves_only_when_reading_from_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    s = mc.Settings(("http://b:8789",), str(token_file(tmp_path)), "claude-cloud")
    hub = Hub(inbox=[{"id": 1}, {"id": 2}])
    assert [m["id"] for m in mc.read_new(s, transport=hub)] == [1, 2]
    assert mc.load_cursor("claude-cloud") == (2, "")
    assert mc.read_new(s, transport=hub) == []
    assert [m["id"] for m in mc.read_new(s, since=0, transport=hub)] == [1, 2]
    assert mc.load_cursor("claude-cloud") == (2, "")                   # explicit since: unmoved


def test_read_new_refuses_an_unconfigured_agent():
    with pytest.raises(mc.MailboxError, match="no hub"):
        mc.read_new(mc.settings({}, actor="x"))


def test_read_new_sends_the_install_the_settings_know(tmp_path, monkeypatch):
    """`/inbox?...&install=<install>`: the hub widens the match to every name the
    install declares in docs/identity/<install>.actors - the scoped overseer mail of
    §1 finally reaches its readers. No [install] name -> the query is today's."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    tok = token_file(tmp_path)
    env = toml(tmp_path, '[install]\nname = "tower-b"\n'
                         '[mailbox]\nhub_url = "http://b:8789"\n'
                         f'token_file = "{tok.as_posix()}"\n')
    s = mc.settings(env, actor="devin-overseer")
    assert s.install == "tower-b"
    hub = Hub(inbox=[{"id": 1, "at": "t", "from": "tobor",      # no published key:
                      "to": "devin-tower-overseer", "text": "scoped mail"}])
    assert [m["text"] for m in mc.read_new(s, transport=hub)] == ["scoped mail"]
    assert "install=tower-b" in hub.calls[-1][2]
    env = toml(tmp_path, '[mailbox]\nhub_url = "http://b:8789"\n'
                         f'token_file = "{tok.as_posix()}"\n')
    s = mc.settings(env, actor="devin-overseer")
    assert s.install == ""
    assert [m["id"] for m in mc.read_new(s, since=0, transport=hub)] == [1]
    assert "install" not in hub.calls[-1][2]


def test_a_refused_token_file_is_a_mailbox_error(tmp_path):
    # The permission-bit refusal itself is relay.token_from_file's, tested with the fast path.
    with pytest.raises(mc.MailboxError, match="token file unreadable"):
        mc.token(str(tmp_path / "absent.token"))


# ---- the MCP tools ------------------------------------------------------------------------

@pytest.fixture
def mcp_env(tmp_path, monkeypatch):
    tok = token_file(tmp_path)
    env = toml(tmp_path, f'[mailbox]\nhub_url = "http://b:8789"\ntoken_file = "{tok.as_posix()}"\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", env["AGENTFLOW_CONFIG"])
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for var in ("AGENTFLOW_AGENT", "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    # "tobor" has no published signing key, so its unsigned mail still delivers
    # under the default strict mode (a signing install's would drop).
    hub = Hub(inbox=[{"id": 3, "at": "t", "from": "tobor", "to": "devin-overseer",
                      "text": "PR #107 is yours"}])
    monkeypatch.setattr(mc, "_request", hub)
    return hub


def test_mailbox_send_tool_sends_as_the_queue_actor(mcp_env):
    out = server.mailbox_send("claude-cloud", "taking #107")
    assert {k: out[k] for k in ("sent", "as", "to")} == {
        "sent": 41, "as": "devin-overseer", "to": "claude-cloud"}
    assert set(out) <= {"sent", "as", "to", "format", "format_doc"}   # MAIL_FORMATS notes
    hub, method, path, body, tok = mcp_env.calls[-1]
    assert (method, path, body["from"], tok) == ("POST", "/send", "devin-overseer", "s3cret")


def test_mailbox_read_tool_returns_new_mail_once(mcp_env):
    # a written cursor puts the read past the first-read digest guard
    # (test_mailbox_window covers that); this is the ordinary consume-once path
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read()
    assert out["as"] == "devin-overseer" and out["messages"][0]["text"] == "PR #107 is yours"
    assert server.mailbox_read()["messages"] == []


def test_the_tools_answer_errors_instead_of_raising(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    for var in ("AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    assert "no hub" in server.mailbox_send("x", "y")["error"]
    assert "no hub" in server.mailbox_read()["error"]


def test_the_tools_ride_the_relay_when_the_hub_is_down(mcp_env, monkeypatch):
    from agentflow_loop import mailbox_relay as mr

    def down(*a, **k):
        raise mc.MailboxError("hub unreachable at http://b:8789: timed out")

    class FakeBranch:
        """read_any's relay seam: the branch the inbox lines live on."""
        def lines(self, path):
            return [{"mid": "01M0TEST0000000000000000AA-x", "at": "t",
                     "from": "tobor", "to": "devin-overseer", "text": "via git"}]

    branch = FakeBranch()
    monkeypatch.setattr(mc, "_request", down)
    monkeypatch.setattr(mr, "open_relay", lambda block, repo=None, env=None: branch)
    sent = []
    monkeypatch.setattr(mr, "relay_send",
                        lambda b, agent, to, text, **kw: sent.append((b, agent, to, text)) or 3)
    out = server.mailbox_send("claude-cloud", "hi")
    assert out["queued"] == 3 and out["via"] == "relay" and "unreachable" in out["why"]
    assert sent == [(branch, "devin-overseer", "claude-cloud", "hi")]
    got = server.mailbox_read()
    assert got["via"] == "relay" and got["messages"][0]["text"] == "via git"


# ---- signed mail (Relay_Message_Signing) -------------------------------------------------

def _signing(tmp_path, name, repo, actors=()):
    """An install with both key pairs published into `repo`, plus its declared-actors file
    (docs/identity/<name>.actors - the names its signing key may vouch for)."""
    from directive_queue_mcp import identity
    state = tmp_path / f"{name}-state"
    identity.publish(identity.init(state, name), repo)
    (repo / "docs" / "identity" / f"{name}.actors").write_text(
        "\n".join([name, *actors]) + "\n", encoding="utf-8")
    cfg = tmp_path / f"{name}.toml"
    cfg.write_text(f'[install]\nname = "{name}"\nstate_dir = "{state.as_posix()}"\n')
    return {"AGENTFLOW_CONFIG": str(cfg)}


def test_a_send_is_signed_when_the_install_has_a_key(tmp_path):
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo)
    got = mc.signature("devin-laptop", "claude-cloud", "hi", env=env)
    assert set(got) == {"at", "sig", "sigkey"} and got["sigkey"] == "personal-laptop"
    assert set(mc.signature("x", "y", "z", env={})) == {"at"}            # no key: unsigned


def test_strict_drops_only_bad_signatures_and_silence_from_known_peers(tmp_path):
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo,
                   actors=["robert-claude-laptop", "devin-laptop"])
    good = {"id": 1, "from": "robert-claude-laptop", "to": "claude-cloud", "text": "ok",
            **mc.signature("robert-claude-laptop", "claude-cloud", "ok", env=env)}
    bad = {**good, "id": 2, "text": "changed"}
    silent_peer = {"id": 3, "from": "devin-laptop", "to": "claude-cloud", "text": "no sig",
                   "at": "t"}                            # the laptop publishes a key: should sign
    stranger = {"id": 4, "from": "tobor", "to": "claude-cloud", "text": "no key", "at": "t"}
    msgs = [good, bad, silent_peer, stranger]
    marked = mc.mark(msgs, repo=repo)
    assert [m["verified"] for m in marked] == [True, False, "unsigned", "unsigned"]
    assert marked[0]["verify_reason"] == "ok"            # the reason rides every message
    assert marked[1]["verify_reason"].startswith("bad signature")
    assert marked[2]["verify_reason"].startswith("unsigned")
    assert marked[3]["verify_reason"].startswith("unsigned")
    assert [m["id"] for m in mc.mark(msgs, strict=True, repo=repo)] == [1, 4]
    assert "[signed personal-laptop]" in mc.render(mc.mark([good], repo=repo)[0])
    assert "[BAD SIGNATURE" in mc.render(mc.mark([bad], repo=repo)[0])


def test_strict_default_true(tmp_path):
    """An absent `[mailbox] strict` reads as true now that every install signs:
    a failed verification or silence from a signing peer is dropped at read,
    while unsigned mail from an install with no published key still delivers."""
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo, actors=["devin-laptop"])
    good = {"id": 1, "from": "devin-laptop", "to": "claude-cloud", "text": "ok",
            **mc.signature("devin-laptop", "claude-cloud", "ok", env=env)}
    bad = {**good, "id": 2, "text": "changed"}
    silent_peer = {"id": 3, "from": "devin-laptop", "to": "claude-cloud",
                   "text": "no sig", "at": "t"}    # the laptop publishes a key: should sign
    stranger = {"id": 4, "from": "tobor", "to": "claude-cloud", "text": "no key", "at": "t"}
    s = mc.settings(env, block={})                 # no strict key anywhere
    assert s.strict is True
    assert [m["id"] for m in mc.mark([good, bad, silent_peer, stranger],
                                    strict=s.strict, repo=repo)] == [1, 4]


def test_strict_false_explicit(tmp_path):
    """`strict = false` keeps today's delivery - bad signatures and silence from
    a signing peer are marked, not dropped - and doctor names the opt-out."""
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo, actors=["devin-laptop"])
    good = {"id": 1, "from": "devin-laptop", "to": "claude-cloud", "text": "ok",
            **mc.signature("devin-laptop", "claude-cloud", "ok", env=env)}
    bad = {**good, "id": 2, "text": "changed"}
    silent_peer = {"id": 3, "from": "devin-laptop", "to": "claude-cloud",
                   "text": "no sig", "at": "t"}
    s = mc.settings(env, block={"strict": False})
    assert s.strict is False
    assert [m["verified"] for m in mc.mark([good, bad, silent_peer], strict=s.strict,
                                          repo=repo)] == [True, False, "unsigned"]
    # the doctor warning fires on the explicit opt-out only
    from types import SimpleNamespace
    from agentflow_loop import doctor
    cfg = tmp_path / "strict.toml"
    st = SimpleNamespace(source=cfg, state_dir=None)
    cfg.write_text('[mailbox]\nhub_url = "http://b:8789"\nstrict = false\n',
                   encoding="utf-8")
    rows = doctor.mailbox_checks(st, lambda hub: (True, "answers"))
    assert (False, "mailbox: strict off - unsigned mail from signing peers is "
                   "delivered") in rows
    cfg.write_text('[mailbox]\nhub_url = "http://b:8789"\n', encoding="utf-8")
    rows = doctor.mailbox_checks(st, lambda hub: (True, "answers"))
    assert not any("strict off" in m for _, m in rows)


def test_overseer_mail_verifies_under_the_install_that_signed_it(tmp_path):
    # overseer.py fixes the beat's mailbox name to the un-suffixed "devin-overseer" on
    # every install, and every install's .actors file declares it (mail #108, 2026-09-25).
    # A tampered body or another key's signature still fails verify() - the fix widens
    # who a good signature vouches for, not the check.
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo, actors=["devin-overseer"])
    tower = _signing(tmp_path, "tower-b", repo, actors=["devin-overseer"])
    sent = {"id": 1, "from": "devin-overseer", "to": "all", "text": "laptop overseer",
            **mc.signature("devin-overseer", "all", "laptop overseer", env=env)}
    tampered = {**sent, "id": 2, "text": "edited"}
    forged = {**sent, "id": 3,                    # a tower signature claiming laptop's key
              "sig": mc.signature("devin-overseer", "all", "laptop overseer", env=tower)["sig"]}
    msgs = mc.mark([sent, tampered, forged], repo=repo)
    assert msgs[0]["verified"] is True and msgs[0]["signer"] == "personal-laptop"
    assert [m["verified"] for m in msgs[1:]] == [False, False]


def test_a_scoped_overseer_name_verifies_only_when_the_install_declares_it(tmp_path):
    # The live bug (mail #523/#524, 2026-09-26): the Tower's interactive overseer pane
    # sends as devin-tower-overseer, signed by tower-b's key. It verifies only when
    # tower-b.actors declares the name - and never under another install's key.
    repo = tmp_path / "ids"
    tower = _signing(tmp_path, "tower-b", repo, actors=["devin-tower-overseer"])
    laptop = _signing(tmp_path, "personal-laptop", repo)
    sent = {"id": 1, "from": "devin-tower-overseer", "to": "robert-claude-laptop",
            "text": "tower overseer",
            **mc.signature("devin-tower-overseer", "robert-claude-laptop",
                           "tower overseer", env=tower)}
    got = mc.mark([sent], repo=repo)[0]
    assert (got["verified"], got["signer"], got["verify_reason"]) == \
        (True, "tower-b", "ok")
    assert "[signed tower-b]" in mc.render(got)
    # the same good signature, but the install never declared that actor name
    (repo / "docs" / "identity" / "tower-b.actors").write_text("tower-b\n",
                                                                encoding="utf-8")
    got = mc.mark([sent], repo=repo)[0]
    assert got["verified"] is False
    assert got["verify_reason"] == ("actor 'devin-tower-overseer' not declared by "
                                    "'tower-b' (docs/identity/tower-b.actors)")
    assert "BAD SIGNATURE: actor 'devin-tower-overseer' not declared" in mc.render(got)
    # re-signed by the laptop's key while still claiming sigkey="tower-b": the
    # signature check itself fails first, never reaching the actor check
    forged = {**sent, "sig": mc.signature("devin-tower-overseer", "robert-claude-laptop",
                                          "tower overseer", env=laptop)["sig"]}
    got = mc.mark([forged], repo=repo)[0]
    assert got["verified"] is False
    assert got["verify_reason"] == "bad signature: does not authenticate at/from/to/text"


def test_the_read_tool_carries_verified_on_every_message(mcp_env):
    out = server.mailbox_read()
    assert [m["verified"] for m in out["messages"]] == ["unsigned"]      # legacy hub mail


def test_read_raises_a_named_error_on_a_future_message_version():
    """A hub answering on a schema_version this build does not know fails closed and
    loud (boundary 2b) instead of feeding the message to mark() and the cursor."""
    hub = Hub(inbox=[{"id": 1, "at": "x", "from": "a", "to": "b", "text": "t",
                      "schema_version": 7}])
    with pytest.raises(mc.MailboxError, match="schema_version 7"):
        mc.read("http://b:8789", "t", "x", transport=hub)


# ---- the peer-seen cache and the stale-key self-heal (Revoke_Doctor §3.3) ---------------

def test_a_verified_message_records_the_fingerprint_that_signed_it(tmp_path):
    """Every True verdict writes peer-seen.json: {install: {fp, last_verified_at}} -
    the record doctor's 'peer key changed' finding compares the directory against."""
    from directive_queue_mcp import identity, peer_seen
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo)
    msg = {"id": 1, "from": "personal-laptop", "to": "claude-cloud", "text": "ok",
           **mc.signature("personal-laptop", "claude-cloud", "ok", env=env)}
    state_dir = tmp_path / "state"
    assert mc.mark([msg], repo=repo, state_dir=state_dir)[0]["verified"] is True
    seen = peer_seen.load_seen(state_dir)
    raw, _ = identity.load_sign_public(
        tmp_path / "personal-laptop-state" / "identity" / "personal-laptop.sign.pub")
    assert seen["personal-laptop"]["fp"] == identity.fingerprint(raw)
    assert seen["personal-laptop"]["last_verified_at"]


def test_a_stale_key_failure_refetches_once_then_verifies(tmp_path):
    """The 2026-09-26 failure mode: the local docs/identity is stale (the peer
    rotated), the signature fails against it - so mark() re-reads the directory
    as the canonical remote has it and the message verifies True there. The
    `refetch` seam stands in for peer_seen.remote_directory's fetch+materialise."""
    from directive_queue_mcp import identity
    repo, remote_repo = tmp_path / "ids", tmp_path / "ids-remote"
    env = _signing(tmp_path, "personal-laptop", repo)              # local dir: k0 only
    state = tmp_path / "personal-laptop-state"
    identity.publish(identity.paths(state, "personal-laptop"), remote_repo)
    identity.rotate(state, "personal-laptop", remote_repo)         # remote knows k0 -> k1
    msg = {"id": 1, "from": "personal-laptop", "to": "claude-cloud", "text": "ok",
           **mc.signature("personal-laptop", "claude-cloud", "ok", env=env)}
    calls = []
    marked = mc.mark([msg], repo=repo, state_dir=tmp_path / "state",
                     refetch=lambda r: calls.append(r) or remote_repo)
    assert calls == [repo]            # exactly one re-read of the directory
    assert marked[0]["verified"] is True and marked[0]["verify_reason"] == "ok"


def test_the_directory_refetch_is_rate_limited_per_signer(tmp_path):
    """One re-fetch per REMOTE per pass (WP1), still rate-limited per signer per
    REFETCH_SECONDS (10 min) and stamped in peer-seen.json so the window
    survives the process; a stamp inside the window suppresses the fetch even
    across calls, an expired one lets it fire again. Every signer shares this
    checkout's canonical remote, so N failing signers cost one fetch per pass."""
    from datetime import datetime, timedelta, timezone
    from directive_queue_mcp import peer_seen
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "personal-laptop", repo)
    other = _signing(tmp_path, "tower-b", repo)

    def bad(env_, sender, mid):
        m = {"id": mid, "from": sender, "to": "x", "text": "ok"}
        return {**m, **mc.signature(sender, "x", "ok", env=env_), "text": "edited"}

    state_dir = tmp_path / "state"
    calls = []
    refetch = lambda r: calls.append(r) or None
    marked = mc.mark([bad(env, "personal-laptop", 1), bad(env, "personal-laptop", 2),
                      bad(other, "tower-b", 3)],
                     repo=repo, state_dir=state_dir, refetch=refetch)
    assert [m["verified"] for m in marked] == [False] * 3
    assert len(calls) == 1            # once per remote per pass, not once per signer
    mc.mark([bad(env, "personal-laptop", 4)],
            repo=repo, state_dir=state_dir, refetch=refetch)
    assert len(calls) == 1            # the persisted stamp holds the window
    seen = peer_seen.load_seen(state_dir)
    seen["personal-laptop"]["last_fetch_at"] = (
        datetime.now(timezone.utc)
        - timedelta(seconds=peer_seen.REFETCH_SECONDS + 1)).isoformat(timespec="seconds")
    peer_seen.save_seen(state_dir, seen)
    mc.mark([bad(env, "personal-laptop", 5)],
            repo=repo, state_dir=state_dir, refetch=refetch)
    assert len(calls) == 2            # the window expired


def test_render_labels_relay_only_mail_by_its_mid():
    # The live bug (2026-10-09): devin-tower-overseer's relay mail carries a mid but no
    # hub seq id, render() raised KeyError 'id', and every later message on the page
    # was already past the cursor - marked read, never shown.
    relay = {"mid": "01M4DRSYENSYZZHH0P3B5K9FB3-tower-b", "at": "2026-10-08T12:46:26+00:00",
             "from": "devin-tower-overseer", "to": "robert-claude-tower", "text": "hi"}
    assert mc.render(relay) == ("mid 01M4DRSYENSYZZHH0P3B5K9FB3-tower-b "
                                "2026-10-08T12:46:26+00:00 devin-tower-overseer -> "
                                "robert-claude-tower: hi")
    assert mc.render({**relay, "id": 7}).startswith("#7 2026-10-08")
    assert mc.render({"text": "bare"}) == "mid ? ? ? -> ?: bare"
