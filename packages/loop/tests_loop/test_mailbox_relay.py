"""The mailbox over git: real git against a local bare remote, the hub a real Store."""

import subprocess

import pytest

from agentflow_loop import mailbox_relay as mr


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    return origin


def clone(tmp_path, remote, name):
    path = tmp_path / name
    git(tmp_path, "clone", "-q", str(remote), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    (path / "README.md").write_text("checkout\n")
    return path


def store(tmp_path, name="hub", install=""):
    from agentflow_loop import mailbox
    return mailbox.Store(tmp_path / f"{name}.jsonl", install=install)


def test_mail_flows_between_two_hubs_and_nothing_lands_twice(tmp_path, remote):
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    laptop_hub = store(tmp_path, "laptop-hub", install="personal-laptop")
    assert mr.relay_send(cloud, "claude-cloud", "robert-claude-laptop", "is #7 merged?") == 1
    assert mr.relay_send(cloud, "claude-cloud", "all", "back soon") == 2
    laptop_hub.send("robert-claude-laptop", "claude-cloud", "yes")      # hub-side mail
    got = mr.replicate_once(laptop_hub, laptop)
    assert got["ingested"] == 2 and got["published"] == 1
    # the hub copy kept the sender-minted fields verbatim - one message, one mid
    outbox = laptop.lines(mr.outbox_path("claude-cloud"))
    stored = {m["mid"]: m for m in laptop_hub.messages()}
    assert all(r["mid"] in stored for r in outbox if not r.get(mr.REGISTER))
    cursor = tmp_path / "cursor"
    # the sender's own "all" copy plus the hub mail replication carried the other way
    assert [m["text"] for m in mr.relay_read(cloud, "claude-cloud", cursor)] == \
        ["back soon", "yes"]
    assert mr.relay_read(cloud, "claude-cloud", cursor) == []              # the cursor moved
    again = mr.replicate_once(laptop_hub, laptop)
    assert again["ingested"] == 0 and again["published"] == 0


def test_the_checkout_is_never_touched(tmp_path, remote):
    path = clone(tmp_path, remote, "live")
    git(path, "add", "README.md")
    git(path, "commit", "-q", "-m", "work")
    (path / "README.md").write_text("uncommitted edit\n")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True,
                          text=True).stdout
    mr.relay_send(mr.Branch(path), "claude-cloud", "all", "hi")
    assert (path / "README.md").read_text() == "uncommitted edit\n"
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True,
                          text=True).stdout == head
    status = subprocess.run(["git", "status", "--porcelain"], cwd=path, capture_output=True,
                            text=True).stdout
    assert status.strip() == "M README.md"


def test_a_push_that_loses_the_race_retries_on_the_new_tip(tmp_path, remote):
    a = mr.Branch(clone(tmp_path, remote, "a"))
    b = mr.Branch(clone(tmp_path, remote, "b"))
    mr.relay_send(a, "claude-cloud", "x", "one", extra=["x"])
    real_fetch, calls = b.fetch, {"n": 0}

    def stale_first(*args):
        calls["n"] += 1
        tip = real_fetch()
        if calls["n"] == 1:                        # b builds on a tip that is about to move
            mr.relay_send(a, "claude-cloud", "x", "two", extra=["x"])
        return tip

    b.fetch = stale_first
    b.append(mr.outbox_path("claude-cloud"), [{"seq": 9, "to": "x", "text": "three"}], "m")
    texts = [r["text"] for r in a.lines(mr.outbox_path("claude-cloud"))]
    assert texts == ["one", "two", "three"] and calls["n"] >= 2


def test_bad_text_is_refused(tmp_path, remote):
    from agentflow_loop import mailbox_overflow
    cloud = mr.Branch(clone(tmp_path, remote, "c"))
    with pytest.raises(mr.RelayError):
        mr.relay_send(cloud, "claude-cloud", "x", "")
    with pytest.raises(mr.RelayError):
        mr.relay_send(cloud, "claude-cloud", "x",
                      "y" * (mailbox_overflow.MAX_BODY + 1))


def test_relay_send_writes_overflow_file_in_same_commit(tmp_path, remote):
    """A >4000-char relay send: outbox and inbox lines carry the 3500-char head plus
    the unsigned {sha256, length} ref, and the full body lands at
    relay/overflow/<mid>.txt in the SAME commit - a reader of the branch never sees
    a ref without its file."""
    import hashlib
    from agentflow_loop import mailbox_overflow
    path = clone(tmp_path, remote, "cloud")
    cloud = mr.Branch(path)
    full = "y" * 6000
    assert mr.relay_send(cloud, "claude-cloud", "x", full, extra=["x"]) == 1
    tip = cloud.fetch()
    rec = [m for m in cloud.lines(mr.outbox_path("claude-cloud"), tip)
           if not m.get(mr.REGISTER)][0]
    assert rec["text"] == full[:3500]
    assert rec["overflow"] == {"sha256": hashlib.sha256(full.encode()).hexdigest(),
                             "length": 6000}
    inbox = [m for m in cloud.lines(mr.inbox_path("x"), tip)
             if not m.get(mr.REGISTER)]
    assert inbox[0]["text"] == rec["text"] and inbox[0]["overflow"] == rec["overflow"]
    body = cloud.read(mailbox_overflow.relay_path(rec["mid"]), tip)
    assert mailbox_overflow.check(body, rec["overflow"], rec["mid"]) == full

    def last_commit(rel):
        return subprocess.run(
            ["git", "log", "-1", "--format=%H", tip, "--", rel],
            cwd=path, capture_output=True, text=True, check=True).stdout.strip()

    assert last_commit(mr.outbox_path("claude-cloud")) == \
        last_commit(mailbox_overflow.relay_path(rec["mid"]))


def test_the_bridge_task_repeats_every_minute():
    from agentflow_loop import install_task
    cmd = install_task.server_command("mailbox-bridge")
    assert "AgentFlow Mailbox Bridge" in cmd and "mailbox bridge --every 60" in cmd


# ---- the relay as the standing transport (docs/MAILBOX.md) -----------------------------------

def test_a_first_read_registers_and_sends_deliver_to_the_inbox_directly(tmp_path, remote):
    tower = mr.Branch(clone(tmp_path, remote, "tower"))
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    assert mr.relay_read(tower, "claude-tower", tmp_path / "c1") == []      # registers
    assert mr.register(tower, "claude-tower") is False                       # only once
    mr.relay_send(cloud, "claude-cloud", "claude-tower", "hello tower")
    # direct delivery: the recipient's inbox file was written in the send's own commit,
    # before any replicator ran anywhere
    assert [m["text"] for m in mr.relay_read(tower, "claude-tower", tmp_path / "c1")] == \
        ["hello tower"]
    assert mr.agents(laptop, ["devin-overseer"]) == ["claude-cloud", "claude-tower",
                                                     "devin-overseer"]


def test_the_relay_is_on_with_a_mailbox_block_and_off_without_one():
    assert mr.relay_branch({}, env={}) == ""                     # a bare checkout pushes nothing
    assert mr.relay_branch({"hub_url": "http://h:8789"}, env={}) == mr.DEFAULT_BRANCH
    assert mr.relay_branch({"relay": False}, env={}) == ""
    assert mr.relay_branch({"relay": "mail"}, env={}) == "mail"
    assert mr.relay_branch({}, env={"AGENTFLOW_MAILBOX_RELAY": "x"}) == "x"
    assert mr.relay_branch({"relay": "mail"}, env={"AGENTFLOW_MAILBOX_RELAY": "off"}) == ""


def _two_remote_clone(tmp_path, name, *, origin_account="mirror-org",
                       upstream_account="rfd62794"):
    """A checkout with two remotes: origin -> team account, upstream -> canonical.
    Bare repos are created on disk so fetch/push actually run."""
    origin_bare = tmp_path / origin_account / "AgentFlow.git"
    upstream_bare = tmp_path / upstream_account / "AgentFlow.git"
    for p in (origin_bare, upstream_bare):
        p.parent.mkdir(parents=True, exist_ok=True)
        git(tmp_path, "init", "-q", "--bare", str(p))
    path = tmp_path / name
    git(tmp_path, "clone", "-q", str(origin_bare), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    (path / "README.md").write_text("checkout\n")
    git(path, "remote", "set-url", "origin", str(origin_bare))
    git(path, "remote", "add", "upstream", str(upstream_bare))
    return path, origin_bare, upstream_bare


def _remote_refs(bare):
    out = subprocess.run(["git", "-C", str(bare), "show-ref"],
                         capture_output=True, text=True, check=False)
    return set(out.stdout.splitlines())


def test_open_relay_pushes_and_fetches_through_canonical_remote(tmp_path):
    """Tower shape: origin is a fork, upstream is rfd62794. The relay must
    fetch/push through upstream and never touch origin."""
    path, origin_bare, upstream_bare = _two_remote_clone(tmp_path, "tower")
    branch = mr.open_relay({"relay": mr.DEFAULT_BRANCH}, repo=path, env={})
    assert branch is not None
    assert branch.remote == "upstream"
    mr.relay_send(branch, "claude-cloud", "robert-claude-laptop", "via upstream")
    upstream_refs = {line for line in _remote_refs(upstream_bare)
                     if mr.DEFAULT_BRANCH in line}
    origin_refs = {line for line in _remote_refs(origin_bare)
                   if mr.DEFAULT_BRANCH in line}
    assert upstream_refs
    assert not origin_refs


def test_open_relay_disables_when_only_company_remote_present(tmp_path):
    """A checkout whose only remote is a fork has no rfd62794 remote;
    the relay is disabled rather than pushing to the team account."""
    origin_bare = tmp_path / "mirror-org" / "AgentFlow.git"
    origin_bare.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "init", "-q", "--bare", str(origin_bare))
    path = tmp_path / "corp"
    git(tmp_path, "clone", "-q", str(origin_bare), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    git(path, "remote", "set-url", "origin", str(origin_bare))
    assert mr.open_relay({"relay": mr.DEFAULT_BRANCH}, repo=path, env={}) is None


def test_explicit_relay_remote_wins_over_canonical_remote(tmp_path):
    """[mailbox] relay_remote overrides canonical_remote_name's choice."""
    path, origin_bare, upstream_bare = _two_remote_clone(tmp_path, "explicit")
    branch = mr.open_relay({"relay": mr.DEFAULT_BRANCH, "relay_remote": "origin"},
                           repo=path, env={})
    assert branch is not None
    assert branch.remote == "origin"
    mr.relay_send(branch, "claude-cloud", "robert-claude-laptop", "via origin")
    origin_refs = {line for line in _remote_refs(origin_bare)
                   if mr.DEFAULT_BRANCH in line}
    upstream_refs = {line for line in _remote_refs(upstream_bare)
                     if mr.DEFAULT_BRANCH in line}
    assert origin_refs
    assert not upstream_refs


def test_env_relay_remote_wins_over_toml_relay_remote(tmp_path, monkeypatch):
    """AGENTFLOW_MAILBOX_RELAY_REMOTE overrides the [mailbox] relay_remote setting."""
    path, origin_bare, upstream_bare = _two_remote_clone(tmp_path, "env")
    monkeypatch.delenv("AGENTFLOW_MAILBOX_RELAY")    # conftest forces the relay off
    monkeypatch.setenv("AGENTFLOW_MAILBOX_RELAY_REMOTE", "origin")
    branch = mr.open_relay({"relay": mr.DEFAULT_BRANCH, "relay_remote": "upstream"},
                           repo=path, env=None)
    assert branch is not None
    assert branch.remote == "origin"
    mr.relay_send(branch, "claude-cloud", "robert-claude-laptop", "via env")
    origin_refs = {line for line in _remote_refs(origin_bare)
                   if mr.DEFAULT_BRANCH in line}
    upstream_refs = {line for line in _remote_refs(upstream_bare)
                     if mr.DEFAULT_BRANCH in line}
    assert origin_refs
    assert not upstream_refs


TOKEN = {}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")                # 0600 under the conftest umask
    TOKEN["path"] = str(tok)
    return tmp_path / "home"


def settings(agent="claude-cloud", hubs=("http://h:8789",)):
    from directive_queue_mcp import mailbox_client as mc
    return mc.Settings(hubs=tuple(hubs), token_file=TOKEN["path"], agent=agent)


def via_hub(hub):
    """A send_any hub_send seam that stores on a real Store, the way POST /send does."""
    def send(hubs, tok, agent, to, text, **kw):
        return hub.send(agent, to, text, kw.get("at") or None,
                        from_agent=kw.get("from_agent") or "",
                        work_id=kw.get("work_id") or "",
                        sig=kw.get("sig") or "", sigkey=kw.get("sigkey") or "",
                        kind=kw.get("kind") or "", mid=kw.get("mid") or "")["id"]
    return send


def read_hub(hub):
    """A read_any hub_read seam: the hub's pair-cursor inbox read."""
    return lambda s, since: hub.inbox(s.agent, since[0], key=since[1])


def test_no_hub_or_a_dead_hub_rides_the_relay_with_one_cursor(tmp_path, remote, home):
    from directive_queue_mcp import mailbox_client as mc
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    via, seq, why = mr.send_any(settings(hubs=()), {}, "robert-claude-laptop", "hi",
                                relay=cloud)
    assert (via, seq, why) == ("relay", 1, "no hub configured")

    def dead(*a, **k):
        raise mc.MailboxError("hub unreachable at http://h:8789: timed out")

    via, seq, why = mr.send_any(settings(), {"relay_agents": ["x"]}, "x", "two",
                                relay=cloud, hub_send=dead)
    assert via == "relay" and seq == 2 and "unreachable" in why
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    laptop.append(mr.inbox_path("claude-cloud"),
                  [{"id": 7, "from": "l", "to": "claude-cloud", "text": "old", "at": "t"},
                   {"id": 9, "from": "l", "to": "claude-cloud", "text": "new", "at": "t"}], "m")
    mc.save_cursor("relay-claude-cloud", 7)             # read before, on the old relay cursor
    via, msgs, _ = mr.read_any(settings(), {}, relay=cloud, hub_read=dead)
    assert via == "relay" and [m["text"] for m in msgs] == ["new"]
    assert mc.load_cursor("claude-cloud") == (9, "")    # the shared cursor: new once, either way
    assert mr.read_any(settings(), {}, relay=cloud, hub_read=dead)[1] == []


def test_a_marked_dead_hub_falls_to_the_relay_without_a_network_call(tmp_path, remote,
                                                                     home):
    """The dead-hub mark makes the relay fallback prompt: send_any never invokes the
    hub transport and `why` carries the skip note - no 15-second stall first."""
    from directive_queue_mcp import mailbox_client as mc
    from directive_queue_mcp import mailbox_hub_state as hs
    hs.mark_dead("http://h:8789")
    calls = []

    def spy(*a):
        calls.append(a)
        raise AssertionError("hub transport called for a marked-dead hub")

    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    send = lambda *a, **k: mc.send(*a, transport=spy, **k)
    via, seq, why = mr.send_any(settings(), {"relay_agents": ["x"]}, "x", "hi",
                                relay=cloud, hub_send=send)
    assert (via, seq) == ("relay", 1) and "hub skipped" in why and calls == []


def test_a_live_hub_wins_and_a_refusal_is_not_a_route(tmp_path, remote, home):
    from directive_queue_mcp import mailbox_client as mc
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    assert mr.send_any(settings(), {}, "x", "y", relay=cloud,
                       hub_send=lambda *a, **k: 41) == ("hub", 41, "")
    assert cloud.lines(mr.outbox_path("claude-cloud")) == []

    def refused(*a, **k):
        raise mc.MailboxError("hub refused (401): bad token")

    with pytest.raises(mc.MailboxError, match="refused"):
        mr.send_any(settings(), {}, "x", "y", relay=cloud, hub_send=refused)
    with pytest.raises(mc.MailboxError, match="relay is off"):
        mr.send_any(settings(hubs=()), {"relay": False}, "x", "y")
    with pytest.raises(mc.MailboxError, match="AGENTFLOW_AGENT"):
        mr.read_any(mc.settings({}, block={}), {}, relay=cloud)


# ---- the directive's verification cases (Async_Mailbox_Hub) ------------------------------------

def test_a_dead_hub_catches_up_from_the_relay_and_each_message_reads_once(tmp_path, remote,
                                                                        home):
    """Laptop hub down, Tower hub up: tower mail reaches tower and laptop agents over the
    relay; when the laptop's hub returns it catches up, and the laptop reads each
    message exactly once whichever road carried it."""
    tower_hub = store(tmp_path, "tower-hub", install="tower-b")
    laptop_hub = store(tmp_path, "laptop-hub", install="personal-laptop")
    tower_rel = mr.Branch(clone(tmp_path, remote, "tower"))
    laptop_rel = mr.Branch(clone(tmp_path, remote, "laptop"))
    mr.register(tower_rel, "devin-tower-2")
    mr.register(laptop_rel, "devin-laptop")
    for to, text in (("devin-tower-2", "tower only"), ("devin-laptop", "for the laptop")):
        via, seq, _ = mr.send_any(settings("tobor"), {}, to, text,   # unsigned, unknown
                                  relay=tower_rel, hub_send=via_hub(tower_hub))
        assert via == "hub"
    got = mr.replicate_once(tower_hub, tower_rel)
    # the peer-transport fan-out carried "for the laptop" at send time (devin-laptop
    # is declared in docs/identity), so only "tower only" still needed the publish hop
    assert got["published"] == 1
    # the laptop install receives without its hub ever being up:
    assert [m["text"] for m in laptop_rel.lines(mr.inbox_path("devin-laptop"))] == \
        ["for the laptop"]
    # and when its hub comes back, one round brings it in step
    got = mr.replicate_once(laptop_hub, laptop_rel)
    assert got["ingested"] == 2 and laptop_hub.inbox("devin-laptop")
    s = settings("devin-laptop")
    via, msgs, _ = mr.read_any(s, {}, relay=laptop_rel, hub_read=read_hub(laptop_hub))
    assert [m["text"] for m in msgs] == ["for the laptop"]
    assert mr.read_any(s, {}, relay=laptop_rel, hub_read=read_hub(laptop_hub))[1] == []


def test_two_replicators_carrying_the_same_message_never_duplicate(tmp_path, remote):
    a_hub = store(tmp_path, "a-hub", install="install-a")
    b_hub = store(tmp_path, "b-hub", install="install-b")
    rel_a = mr.Branch(clone(tmp_path, remote, "a"))
    rel_b = mr.Branch(clone(tmp_path, remote, "b"))
    msg = a_hub.send("x", "devin", "hello both")
    mr.replicate_once(a_hub, rel_a, extra=["devin"])
    for _ in range(2):
        mr.replicate_once(b_hub, rel_b)
        mr.replicate_once(a_hub, rel_a)
    inbox = [r for r in rel_b.lines(mr.inbox_path("devin")) if r.get("mid") == msg["mid"]]
    assert len(inbox) == 1
    assert [r["mid"] for r in rel_b.lines(mr.hub_log_path("install-b"))].count(msg["mid"]) == 0
    assert sum(1 for m in b_hub.messages() if m.get("mid") == msg["mid"]) == 1


def test_an_integer_cursor_migrates_without_skipping_or_repeating(tmp_path, remote, home):
    a = mr.Branch(clone(tmp_path, remote, "a"))
    a.append(mr.inbox_path("devin-laptop"), [
        {"id": 3, "mid": "01AAAA0000000000000000AA-x", "from": "x",
         "to": "devin-laptop", "text": "old", "at": "t"},
        {"id": 4, "mid": "01BBBB0000000000000000BB-x", "from": "x",
         "to": "devin-laptop", "text": "edge", "at": "t"},
        {"id": 5, "mid": "01CCCC0000000000000000CC-x", "from": "x",
         "to": "devin-laptop", "text": "new", "at": "t"},
        {"mid": "01DDDD0000000000000000DD-x", "from": "x",
         "to": "devin-laptop", "text": "no seq", "at": "t"}], "m")
    cursor = tmp_path / "cur"
    cursor.write_text("4", encoding="utf-8")                     # a pre-mid integer cursor
    msgs = mr.relay_read(a, "devin-laptop", cursor)
    assert [m["text"] for m in msgs] == ["new", "no seq"]        # seq<=4 folded into the key
    assert mr.relay_read(a, "devin-laptop", cursor) == []        # nothing repeats
    assert [m["text"] for m in mr.relay_read(a, "devin-laptop", cursor, since=0)] == \
        ["old", "edge", "new", "no seq"]                         # an explicit since re-reads


def test_a_refused_message_never_wedges_replication(tmp_path, remote):
    """2026-09-24: the hub answered 429 to a second 'to all' within the hour; the bridge
    retried that one line every round and neither direction moved for 45 minutes. Now a
    permanent refusal is remembered and skipped, a 429 retries until the window heals,
    and the rest of the round flows either way."""
    from directive_queue_mcp import mailbox_client as mc
    hub = store(tmp_path, "hub", install="h")

    class FlakyHub:
        install = "flaky"

        def __init__(self, inner):
            self.inner, self.limited = inner, set()

        def messages(self):
            return self.inner.messages()

        def members(self):
            return {}

        def admit(self, rec, repo=None):
            if mr.key_of(rec) in self.limited:
                raise mc.MailboxError("hub refused (429): within the hour")
            return self.inner.admit(rec, repo=repo)

    flaky = FlakyHub(hub)
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    rel.append(mr.outbox_path("x"), [
        {"seq": 1, "mid": "01BAD0000000000000000BAD-x", "from": "x", "to": "devin",
         "text": "", "at": "t"},                                   # empty text: never admitted
        {"seq": 2, "mid": "01LMT0000000000000000LMT-x", "from": "x", "to": "devin",
         "text": "rate limited", "at": "t"},
        {"seq": 3, "mid": "01OK00000000000000000OK-x", "from": "x", "to": "devin",
         "text": "fine", "at": "t"}], "m")
    flaky.limited.add("01LMT0000000000000000LMT-x")
    refused_file = tmp_path / "refused.json"
    got = mr.replicate_once(flaky, rel, refused_file=refused_file)
    assert (got["ingested"], got["skipped"]) == (1, 2)
    again = mr.replicate_once(flaky, rel, refused_file=refused_file)
    assert again["skipped"] == 1                     # only the 429 retries; the rest is remembered
    flaky.limited.clear()                            # the window healed
    healed = mr.replicate_once(flaky, rel, refused_file=refused_file)
    assert (healed["ingested"], healed["skipped"]) == (1, 0)
    assert [m["text"] for m in hub.inbox("devin")] == ["fine", "rate limited"]


def test_replicate_stops_retrying_rate_limited_remote_after_three_rounds(tmp_path, remote):
    """A *remote* hub still answers 429 to a relayed `all` - its /send re-applies
    the live-sender cap, the courier flag is a Store.admit path only. It gets
    three rounds, then the key is remembered like a permanent refusal: the end
    of the ~64-refusals-a-round loop the laptop hub logged on 2026-10-10."""
    import json
    from directive_queue_mcp import mailbox_client as mc
    from agentflow_loop import mailbox_replicate as mrep
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    rec = {"seq": 1, "mid": "01LMT0000000000000000LMT-x", "from": "x", "to": "all",
           "text": "over the hour", "at": "2026-10-10T10:00:00+00:00"}
    rel.append(mr.outbox_path("x"), [rec], "m")

    class LimitedRemote(mrep.HttpHub):
        def __init__(self):
            super().__init__((), "", install="remote-hub")
            self.calls = []

        def messages(self):
            return []

        def members(self):
            return {}

        def admit(self, rec, repo=None):
            self.calls.append(mr.key_of(rec))
            raise mc.MailboxError("hub refused (429): within the hour")

    hub = LimitedRemote()
    refused_file = tmp_path / "state" / "mailbox-relay-refused.json"
    for _ in range(3):
        got = mrep.replicate_once(hub, rel, refused_file=refused_file)
        assert got["skipped"] == 1
    assert len(hub.calls) == 3                               # three rounds of retry
    got = mrep.replicate_once(hub, rel, refused_file=refused_file)
    assert got["skipped"] == 0 and len(hub.calls) == 3       # remembered, not retried
    key = mr.key_of(rec)
    assert key in json.loads(refused_file.read_text(encoding="utf-8"))
    counts = json.loads((tmp_path / "state" / "mailbox-relay-ratelimited.json")
                        .read_text(encoding="utf-8"))
    assert counts[key] == 3


def test_replicate_once_admits_old_all_records_once(tmp_path, remote):
    """The loop's first half: a relay file of old `to: all` lines from one sender
    hit the hourly window at admit and 429'd every round (~62 lines, all day
    2026-10-10). Courier admission takes all 12 on the first round. The `at`s
    descend like the live file's did - each admission measured the window
    against a stamp older than what was already stored, and a record dated
    after the stamp used to count forever."""
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    hub = store(tmp_path, "hub", install="h")
    recs = [{"seq": i, "mid": f"01OLD{i:021d}-x", "from": "claude-cloud", "to": "all",
             "text": f"old news {i}", "at": f"2026-09-{22 - i:02d}T10:00:00+00:00"}
            for i in range(1, 13)]
    rel.append(mr.outbox_path("claude-cloud"), recs, "old all mail")
    got = mr.replicate_once(hub, rel)
    assert got["ingested"] == 12 and got["skipped"] == 0
    again = mr.replicate_once(hub, rel)
    assert again["ingested"] == 0 and again["skipped"] == 0
    assert len(hub.messages()) == 12


@pytest.mark.timeout(900)       # git-heavy: real fetch/push per relay_send; see pyproject's timeout note
def test_a_relay_to_all_is_refused_within_the_hour_like_the_hub_would(tmp_path, remote,
                                                                    home):
    """2026-09-24: a second to-all on the relay got the hub's 429 at the bridge, where no
    sender could hear it, and wedged the bridge's cursor for 45 minutes. Refused at SEND
    now - on the hub (429), and on the relay (its own window), whichever road was taken."""
    from directive_queue_mcp import mailbox_client as mc
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    # The window's worth of recent `to: all` lines seeded in ONE append (as
    # test_replicate_once_admits_old_all_records_once does): ten real relay_sends were ten
    # fetch/hash-object/read-tree/commit-tree/push rounds, 1-3 minutes on a loaded box.
    now = mr._now()
    cloud.append(mr.outbox_path("claude-cloud"),
                 [{"seq": i, "mid": f"01NEWS{i:020d}-cloud", "from": "claude-cloud", "to": "all",
                   "text": f"news {i - 1}", "at": now}
                  for i in range(1, mr.ALL_PER_WINDOW + 1)], "seed recent all mail")
    with pytest.raises(mr.RelayError, match="already wrote to all 10 times within the hour"):
        mr.relay_send(cloud, "claude-cloud", "all", "one too many")
    with pytest.raises(mc.MailboxError, match="within the hour"):
        mr.send_any(settings(hubs=()), {}, "all", "one too many", relay=cloud)

    def limited(*a, **k):
        raise mc.MailboxError("hub refused (429): already wrote to all within the hour")

    with pytest.raises(mc.MailboxError, match="refused \\(429\\)"):
        mr.send_any(settings(), {}, "all", "y", relay=cloud, hub_send=limited)
    assert mr.relay_send(cloud, "claude-cloud", "robert-claude-laptop", "addressed") == 11
    old = {"seq": 9, "to": "all", "text": "old", "at": "2020-01-01T00:00:00+00:00"}
    other = mr.Branch(clone(tmp_path, remote, "other"))
    other.append(mr.outbox_path("devin-overseer"), [old], "m")
    assert mr.relay_send(other, "devin-overseer", "all", "fine an hour later") == 10


# ---- signed mail (Relay_Message_Signing) ----------------------------------------------------

def signing_install(tmp_path, name, repo, monkeypatch=None, actors=()):
    """An install with both key pairs, published into `repo` along with its declared-actors
    file (docs/identity/<name>.actors); returns its AGENTFLOW_CONFIG."""
    from directive_queue_mcp import identity
    state = tmp_path / f"{name}-state"
    identity.publish(identity.init(state, name), repo)
    (repo / "docs" / "identity" / f"{name}.actors").write_text(
        "\n".join([name, *actors]) + "\n", encoding="utf-8")
    cfg = tmp_path / f"{name}.toml"
    cfg.write_text(f'[install]\nname = "{name}"\nstate_dir = "{state.as_posix()}"\n',
                   encoding="utf-8")
    return str(cfg)


def test_signed_mail_verifies_after_relay_hub_relay(tmp_path, remote, home, monkeypatch):
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    cloud_cfg = signing_install(tmp_path, "claude-cloud", repo)
    signing_install(tmp_path, "personal-laptop", repo, actors=["robert-claude-laptop"])
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    hub = store(tmp_path, "hub", install="laptop")
    # relay -> hub: the signed line is admitted as sent - at/sig/sigkey verbatim
    monkeypatch.setenv("AGENTFLOW_CONFIG", cloud_cfg)
    mr.relay_send(cloud, "claude-cloud", "robert-claude-laptop", "signed hello")
    rec = laptop.lines(mr.outbox_path("claude-cloud"))[-1]
    assert rec["sigkey"] == "claude-cloud" and rec["sig"]
    mr.replicate_once(hub, laptop)
    stored = hub.inbox("robert-claude-laptop")[0]
    assert (stored["at"], stored["sig"], stored["mid"]) == (rec["at"], rec["sig"], rec["mid"])
    assert mc.mark([stored])[0]["verified"] is True
    # hub -> relay: a laptop-signed message replicates into the cloud's inbox and verifies
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "personal-laptop.toml"))
    signed = mc.signature("robert-claude-laptop", "claude-cloud", "hi cloud")
    hub.send("robert-claude-laptop", "claude-cloud", "hi cloud", signed["at"],
             sig=signed["sig"], sigkey=signed["sigkey"])
    mr.replicate_once(hub, laptop)
    got = mr.relay_read(cloud, "claude-cloud", tmp_path / "cur")
    assert [(m["text"], m["verified"], m["signer"]) for m in got] == [
        ("hi cloud", True, "personal-laptop")]


def test_tampered_misattributed_and_legacy_lines_are_marked_not_dropped(tmp_path, home,
                                                                       monkeypatch):
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    monkeypatch.setenv("AGENTFLOW_CONFIG", signing_install(tmp_path, "claude-cloud", repo))
    signing_install(tmp_path, "personal-laptop", repo)
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    signed = mc.signature("claude-cloud", "robert-claude-laptop", "real")
    good = {"id": 1, "from": "claude-cloud", "to": "robert-claude-laptop", "text": "real",
            **signed}
    tampered = {**good, "id": 2, "text": "forged"}
    posing = {**good, "id": 3, "from": "robert-claude-laptop"}   # cloud's key, laptop's name
    legacy = {"id": 4, "from": "claude-cloud", "to": "x", "text": "old", "at": "t"}
    stranger = {**good, "id": 5, "sigkey": "tower-b"}         # no published key
    got = {m["id"]: m["verified"] for m in mc.mark([good, tampered, posing, legacy, stranger])}
    assert got == {1: True, 2: False, 3: False, 4: "unsigned", 5: "unsigned"}


# ---- doctor sees it (the last verification case) ----------------------------------------------

def test_doctor_reports_relay_reachability_hub_lag_and_a_stuck_outbox(tmp_path, remote):
    """doctor's mailbox_checks take the relay snapshot and each hub's log as injections,
    so this test sees exactly what a live install's doctor would print."""
    from datetime import datetime, timedelta, timezone
    from agentflow_loop import doctor
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    mr.relay_send(rel, "claude-cloud", "devin-laptop", "delivered")
    rel.append(mr.outbox_path("devin-laptop"),
               [{"seq": 5, "mid": "01STUCK000000000000STUCK-x", "from": "devin-laptop",
                 "to": "nobody-here", "text": "never delivered",
                 "at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}],
               "m")                                             # no inbox copy: stuck
    relay = mr.relay_status(rel)
    assert relay["reachable"] and len(relay["stuck"]) == 1
    hub_a = store(tmp_path, "a-hub")                            # in step: it has every key
    for r in (rel.lines(mr.inbox_path("devin-laptop")) +
              rel.lines(mr.outbox_path("devin-laptop"))):
        hub_a.admit(r)
    checks = doctor._relay_checks({}, ("http://a:8789", "http://b:8789"), "",
                                  relay=relay,
                                  hub_log={"http://a:8789": [m for m in hub_a.messages()],
                                           "http://b:8789": []}.get)
    lines = {detail for ok, detail in checks}
    assert any("http://a:8789" in line and "in step" in line for line in lines)
    assert any("http://b:8789" in line and "2 message(s) behind" in line for line in lines)
    assert any("outbox" in line and not ok for ok, line in checks)


def test_relay_status_patches_a_from_less_outbox_line_before_keying(tmp_path, remote):
    """A pre-mid outbox line carries no `from`; its inbox copy does. Keyed raw, the
    delivered line reads as stuck forever (43 did, 2026-10-09) - with_sender fills the
    sender from the filename first, so outbox key == inbox key."""
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    line = {"seq": 1, "to": "devin", "text": "hi",
            "at": "2000-01-01T00:00:00+00:00"}                       # no `from`, old
    rel.append(mr.outbox_path("claude-cloud"), [line], "m")
    rel.append(mr.inbox_path("devin"), [{**line, "from": "claude-cloud"}], "m")
    status = mr.relay_status(rel)
    assert status["stuck"] == []
    assert len(status["keys"]) == 1            # both files carry the same patched key


def test_relay_status_ignores_history_but_keeps_recent_stuck(tmp_path, remote):
    """Over STUCK_MAX_AGE_S is history (19 pre-mid lines read stuck forever, 2026-12-09),
    a recent line with no inbox copy - even to a name with no inbox - stays stuck."""
    from datetime import datetime, timedelta, timezone
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    def ago(days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    mr.relay_send(rel, "claude-cloud", "devin", "seed an inbox")
    rel.append(mr.outbox_path("alice"), [
        {"seq": 1, "from": "alice", "to": "devin", "text": "pre-mid", "at": ago(30)},
        {"seq": 2, "mid": "01OLD0000000-x", "from": "alice", "to": "devin", "at": ago(8)},
        {"seq": 3, "mid": "01DEAD000000-x", "from": "alice", "to": "agent:ghost", "at": ago(2)},
        {"seq": 4, "mid": "01REAL000000-x", "from": "alice", "to": "devin", "at": ago(2)},
    ], "m")
    assert [r["mid"] for r in mr.relay_status(rel)["stuck"]] == ["01DEAD000000-x", "01REAL000000-x"]


def test_relay_status_flags_a_line_with_an_unknown_age(tmp_path, remote):
    """`at` garbage/None/"" is not history: age is unknown, so it stays stuck."""
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    mr.relay_send(rel, "claude-cloud", "devin", "seed an inbox")
    for n, at in enumerate(("garbage", None, ""), start=1):
        rel.append(mr.outbox_path("alice"), [
            {"seq": n, "mid": f"01UNK{n}0000000-x", "from": "alice", "to": "devin",
             "at": at}], "m")
    rel.append(mr.outbox_path("alice"), [
        {"seq": 9, "mid": "01NOAT0000000-x", "from": "alice", "to": "devin"}], "m")
    stuck = mr.relay_status(rel)["stuck"]
    assert sorted(r["mid"] for r in stuck) == [
        "01NOAT0000000-x", "01UNK10000000-x", "01UNK20000000-x", "01UNK30000000-x"]


def test_doctor_flags_an_unreachable_relay(tmp_path):
    from agentflow_loop import doctor
    checks = doctor._relay_checks({}, (), "", relay={"reachable": False})
    assert checks == [(False, "mailbox relay: unreachable - mail waits in outboxes "
                              "until the branch answers again")]


def _legacy(n, **kw):
    return {"at": f"2026-09-0{n}T10:00:00Z", "from": "claude-cloud",
            "to": "robert-claude-laptop", "text": f"legacy line {n}", **kw}


def test_a_legacy_no_mid_line_admits_exactly_once_across_rounds(tmp_path, remote):
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    hub = store(tmp_path, "laptop-hub", install="personal-laptop")
    cloud.append_many({mr.outbox_path("claude-cloud"): [_legacy(1)]}, "legacy line")
    got = [mr.replicate_once(hub, laptop) for _ in range(6)]
    assert got[0]["ingested"] == 1
    assert all(g["ingested"] == 0 for g in got[1:])
    assert len(hub.messages()) == 1
    assert sum(g["published"] for g in got) == 0     # nothing re-published to the relay


def test_legacy_and_mid_lines_mixed_each_admit_once(tmp_path, remote):
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    hub = store(tmp_path, "laptop-hub", install="personal-laptop")
    cloud.append_many({mr.outbox_path("claude-cloud"): [
        _legacy(1), _legacy(2, mid="m-two"), _legacy(3)]}, "mixed")
    first = mr.replicate_once(hub, laptop)
    assert first["ingested"] == 3
    for _ in range(5):
        assert mr.replicate_once(hub, laptop)["ingested"] == 0
    assert len(hub.messages()) == 3
    assert sorted(m["text"] for m in hub.messages()) == \
        ["legacy line 1", "legacy line 2", "legacy line 3"]


def test_replicate_does_not_republish_deterministic_copy(tmp_path, remote):
    """Round 1 admits the mid-less line under its deterministic -legacy mid; the
    relay still keys it `legacy-<sha1>`. Round 2 must match that pair - publish 0,
    ingest 0 - or the same content lands on the relay under two keys again."""
    cloud = mr.Branch(clone(tmp_path, remote, "cloud"))
    laptop = mr.Branch(clone(tmp_path, remote, "laptop"))
    hub = store(tmp_path, "laptop-hub", install="personal-laptop")
    cloud.append_many({mr.outbox_path("claude-cloud"): [_legacy(1)]}, "legacy line")
    first = mr.replicate_once(hub, laptop)
    assert first["ingested"] == 1 and first["published"] == 0
    stored = hub.messages()
    assert len(stored) == 1 and stored[0]["mid"].endswith("-legacy")
    again = mr.replicate_once(hub, laptop)
    assert again["ingested"] == 0 and again["published"] == 0


# ---- the relay's dead-letter guard (Mailbox_Producer_Hygiene) ------------------------------

def test_relay_send_refuses_an_undeclared_name(tmp_path, remote, monkeypatch):
    """The relay used to accept mail to names nobody declared - a dead letter no hub
    would ever deliver. It now runs the same docs/identity check the hub does."""
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    signing_install(tmp_path, "personal-laptop", repo, actors=["devin-laptop"])
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    with pytest.raises(mr.RelayError, match="no install declares nobody-here"):
        mr.relay_send(rel, "claude-cloud", "nobody-here", "hi")
    assert rel.lines(mr.outbox_path("claude-cloud")) == []     # nothing was written


def test_relay_send_allows_declared_all_and_agent_ids(tmp_path, remote, monkeypatch):
    """The check passes what the hub would route: a declared name, `all`, agent:<id>,
    work:<id>, and the install's [mailbox] relay_agents."""
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    signing_install(tmp_path, "personal-laptop", repo, actors=["devin-laptop"])
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    assert mr.relay_send(rel, "claude-cloud", "devin-laptop", "declared") == 1
    assert mr.relay_send(rel, "claude-cloud", "all", "news") == 2
    assert mr.relay_send(rel, "claude-cloud", "agent:01J0TEST00000000000000AAAA",
                         "one agent") == 3
    assert mr.relay_send(rel, "claude-cloud", "work:w1", "the tree") == 4
    assert mr.relay_send(rel, "claude-cloud", "roster-name", "extra agent",
                         extra=["roster-name"]) == 5


# ---- renamed agents (Mailbox_Alias_Routing) ------------------------------------------------

def test_relay_send_redirects_and_signs_final_to(tmp_path, remote, monkeypatch):
    """A bare `to` that is undeclared but aliased is rewritten before anything is
    signed or written: the outbox line, the recipient inbox copy and the signed
    bytes all carry the CURRENT name."""
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    cloud_cfg = signing_install(tmp_path, "claude-cloud", repo)
    signing_install(tmp_path, "personal-laptop", repo, actors=["devin-new"])
    (repo / "docs" / "identity" / "mailbox.aliases").write_text(
        "old-name -> devin-new\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", cloud_cfg)
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    assert mr.relay_send(rel, "claude-cloud", "old-name", "redirect me") == 1
    outbox = [r for r in rel.lines(mr.outbox_path("claude-cloud"))
              if not r.get(mr.REGISTER)]
    assert outbox[0]["to"] == "devin-new" and outbox[0]["sigkey"] == "claude-cloud"
    inbox = rel.lines(mr.inbox_path("devin-new"))
    assert inbox[0]["to"] == "devin-new"
    assert mc.mark([outbox[0]])[0]["verified"] is True


def test_relay_read_widens_to_the_old_names_inbox(tmp_path, remote, monkeypatch):
    """Mail committed to relay/old-name.inbox.jsonl before the rename still reads
    as the current name - the same widening the hub's inbox() applies."""
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    signing_install(tmp_path, "personal-laptop", repo, actors=["devin-new"])
    (repo / "docs" / "identity" / "mailbox.aliases").write_text(
        "old-name -> devin-new\n", encoding="utf-8")
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    rel = mr.Branch(clone(tmp_path, remote, "rel"))
    rel.append(mr.inbox_path("old-name"),
               [{"mid": "01AOLD000000000000000OLD-x", "from": "x", "to": "old-name",
                 "text": "before the rename", "at": "t"}], "m")
    got = mr.relay_read(rel, "devin-new", tmp_path / "cur")
    assert [m["text"] for m in got] == ["before the rename"]
    rel.append(mr.inbox_path("devin-new"),
               [{"mid": "01ZNEW000000000000000NEW-x", "from": "y", "to": "devin-new",
                 "text": "after it", "at": "t"}], "m")
    got = mr.relay_read(rel, "devin-new", tmp_path / "cur2")
    assert [m["text"] for m in got] == ["before the rename", "after it"]


# --- _git through hard_stop.run_process (PR #1069: orphan-pipe stall) -----------


class _HungGit:
    instances = []

    def __init__(self, argv, **kw):
        self.argv, self.kw = argv, kw
        self.pid, self.started, self.returncode = 7170, 800.0, None
        type(self).instances.append(self)

    def communicate(self, input=None, timeout=None):
        raise subprocess.TimeoutExpired(self.argv, timeout)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = -9
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_a_hung_relay_git_kills_the_whole_tree_and_still_raises(tmp_path, monkeypatch):
    """A bare subprocess.run timeout killed git but not an ssh grandchild holding the
    pipes; now the expiry takes the tree, and the caller still sees TimeoutExpired."""
    from agentflow_loop import hard_stop, repo_env
    monkeypatch.setattr(repo_env, "_config_ssh", lambda repo, env: False)
    _HungGit.instances = []
    kills = []
    monkeypatch.setattr(hard_stop.subprocess, "Popen", _HungGit)
    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 7170 and started == 800.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    with pytest.raises(subprocess.TimeoutExpired):
        mr._git(tmp_path, "fetch", "origin")
    assert kills == [7170]
    proc = _HungGit.instances[0]
    assert proc.argv == ["git", "fetch", "origin"]
    assert proc.kw["cwd"] == str(tmp_path) and proc.kw["text"] is True
    assert proc.kw["stdin"] is subprocess.DEVNULL
    assert proc.kw["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_relay_git_keeps_its_output_and_input_shape(tmp_path, monkeypatch):
    from agentflow_loop import hard_stop
    calls = []

    def fake(argv, **kw):
        calls.append((argv, kw))
        code = 0 if len(calls) == 1 else 1
        return subprocess.CompletedProcess(argv, code, "out\n", "err\n")
    monkeypatch.setattr(hard_stop, "run_process", fake)
    assert mr._git(tmp_path, "hash-object", "-w", "--stdin", input_text="x\n") == (0, "out\n")
    assert mr._git(tmp_path, "show", "nope") == (1, "err\n")
    argv, kw = calls[0]
    assert kw["input_data"] == "x\n" and kw["timeout_s"] == 120
    assert kw["encoding"] == "utf-8" and kw["errors"] == "replace" and kw["text"] is True


def test_relay_fetch_bounds_ssh_but_never_over_the_users_own(tmp_path, monkeypatch):
    from agentflow_loop import hard_stop, repo_env
    seen = []
    monkeypatch.setattr(hard_stop, "run_process",
                        lambda argv, **kw: seen.append(kw["env"])
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(repo_env, "_config_ssh", lambda repo, env: False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    mr._git(tmp_path, "push", "origin", "x")
    assert seen[-1]["GIT_SSH_COMMAND"] == repo_env.BOUNDED_SSH
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/relay")
    mr._git(tmp_path, "fetch", "origin")
    assert seen[-1]["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/relay"
    monkeypatch.delenv("GIT_SSH_COMMAND")
    mr._git(tmp_path, "fetch", "origin", env={"GIT_SSH_COMMAND": "ssh -i caller"})
    assert seen[-1]["GIT_SSH_COMMAND"] == "ssh -i caller"
