"""mailbox_alias: renamed agents keep receiving their mail (docs/identity/mailbox.aliases)."""

import json
import threading
import urllib.request
from datetime import date
from pathlib import Path

import pytest

from agentflow_loop import mailbox, mailbox_alias


def _repo(base, files=(), aliases=None):
    """A tmp checkout: <repo>/docs/identity/<install>.actors per {install: [names]},
    plus mailbox.aliases when `aliases` text is given."""
    repo = Path(base) / "repo"
    directory = repo / "docs" / "identity"
    directory.mkdir(parents=True)
    for install, names in files.items():
        (directory / f"{install}.actors").write_text(
            "\n".join([install, *names]) + "\n", encoding="utf-8")
    if aliases is not None:
        (directory / "mailbox.aliases").write_text(aliases, encoding="utf-8")
    return repo


@pytest.fixture
def store(tmp_path):
    return mailbox.Store(tmp_path / "state" / "mailbox.jsonl")


@pytest.fixture
def hub(store):
    server = mailbox.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_alias_redirects_undeclared_old_name(store, tmp_path):
    """A bare `to` no *.actors file declares but mailbox.aliases maps to a declared
    name is rewritten to the target before the send stores - and the reply says so."""
    repo = _repo(tmp_path, {"tower-b": ["devin-new"]},
                 aliases="old-name -> devin-new\n")
    msg = store.send("claude-cloud", "old-name", "still reachable", repo=repo)
    assert msg["to"] == "devin-new"
    assert msg["redirected"] == "old-name -> devin-new"
    assert "redirected" not in store.messages()[0]        # the stored line stays clean
    assert [m["text"] for m in store.inbox("devin-new")] == ["still reachable"]


def test_the_send_reply_names_the_redirect_over_http(hub, tmp_path, monkeypatch):
    """POST /send's JSON carries "redirected": "X -> Y" for a rewritten bare name."""
    from directive_queue_mcp import mailbox_client as mc
    repo = _repo(tmp_path, {"tower-b": ["devin-new"]},
                 aliases="old-name -> devin-new\n")
    monkeypatch.setattr(mc, "HARNESS_ROOT", repo)
    body = json.dumps({"from": "claude-cloud", "to": "old-name",
                       "text": "hi"}).encode("utf-8")
    req = urllib.request.Request(hub + "/send", data=body, method="POST",
                                 headers={mailbox.TOKEN_HEADER: "s3cret"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        answer = json.loads(resp.read())
    assert answer["redirected"] == "old-name -> devin-new"
    assert answer["to"] == "devin-new"


def test_chain_resolves_two_hops_and_caps_at_five(tmp_path):
    repo = _repo(tmp_path, {}, aliases="a-one -> b-two\nb-two -> c-three\n")
    aliases = mailbox_alias.load(repo)
    assert mailbox_alias.resolve("a-one", aliases) == ("c-three", "a-one -> b-two -> c-three")
    assert mailbox_alias.resolve("nobody", aliases) == ("nobody", "")
    five = _repo(tmp_path / "deep", {},
                 aliases="".join(f"n-{i} -> n-{i + 1}\n" for i in range(5)))
    end = mailbox_alias.resolve("n-0", mailbox_alias.load(five))[0]
    assert end == "n-5"                                        # five hops is the cap
    six = _repo(tmp_path / "deeper", {},
                aliases="".join(f"m-{i} -> m-{i + 1}\n" for i in range(6)))
    with pytest.raises(mailbox_alias.AliasError, match="5 hops"):
        mailbox_alias.resolve("m-0", mailbox_alias.load(six))


def test_cycle_rejected_and_file_ignored_with_error(tmp_path, store, caplog):
    """A cycle (a -> b -> a) makes load() raise and the whole file unusable: every
    caller falls back to no aliases, with the error logged - never a silent pass."""
    repo = _repo(tmp_path, {"tower-b": ["devin-new"]},
                 aliases="a-x -> b-y\nb-y -> a-x\n")
    with pytest.raises(mailbox_alias.AliasError, match="cycle"):
        mailbox_alias.load(repo)
    assert mailbox_alias.safe_load(repo) == {}
    assert "cycle" in caplog.text
    with pytest.raises(mailbox.MailboxError, match="no install declares a-x"):
        store.send("claude-cloud", "a-x", "hi", repo=repo)


def test_a_self_alias_is_rejected_too(tmp_path):
    repo = _repo(tmp_path, {}, aliases="same-name -> same-name\n")
    with pytest.raises(mailbox_alias.AliasError, match="self alias"):
        mailbox_alias.load(repo)


def test_expired_alias_refuses(tmp_path, store):
    """An alias past its expires date is a refusal, not a fallthrough to the old name."""
    repo = _repo(tmp_path, {"tower-b": ["devin-new"]},
                 aliases="old-name -> devin-new expires 2026-01-01\n")
    aliases = mailbox_alias.load(repo)
    assert mailbox_alias.resolve("old-name", aliases, date(2026, 1, 1)) == \
        ("devin-new", "old-name -> devin-new")                  # the day itself is fine
    with pytest.raises(mailbox_alias.AliasError,
                       match="alias old-name -> devin-new expired 2026-01-01"):
        mailbox_alias.resolve("old-name", aliases, date(2026, 1, 2))
    with pytest.raises(mailbox_alias.AliasError, match="expired 2026-01-01"):
        store.send("claude-cloud", "old-name", "hi", repo=repo)


def test_declared_name_is_never_shadowed(tmp_path, store, caplog):
    """An alias whose old name an *.actors file still declares is ignored, with a
    note - a live name is never shadowed."""
    repo = _repo(tmp_path, {"tower-b": ["old-name", "devin-new"]},
                 aliases="old-name -> devin-new\n")
    assert mailbox_alias.load(repo) == {}
    assert "old-name" in caplog.text
    msg = store.send("claude-cloud", "old-name", "still me", repo=repo)
    assert msg["to"] == "old-name" and "redirected" not in msg
    assert [m["to"] for m in store.inbox("old-name")] == ["old-name"]


def test_malformed_line_is_an_error(tmp_path):
    for text in ("this is not a rule\n", "a b -> c\n",
                 "old-name -> new-name expires not-a-date\n"):
        repo = _repo(tmp_path / text[:4].strip(), {}, aliases=text)
        with pytest.raises(mailbox_alias.AliasError):
            mailbox_alias.load(repo)


def test_routed_kinds_are_reserved_on_either_side(tmp_path):
    """`all`, `agent:<id>` and `work:<id>` route by other means - a rule naming
    one on either side is an AliasError: `ghost -> all` would sign mail to the
    broadcast name and `all -> bob` would leak broadcast mail to a bob read."""
    for i, rule in enumerate(("ghost -> all", "all -> bob", "agent:x -> bob",
                              "bob -> agent:x", "work:x -> bob", "bob -> work:x")):
        repo = _repo(tmp_path / f"case{i}",
                     {"tower-b": ["bob"]}, aliases=rule + "\n")
        with pytest.raises(mailbox_alias.AliasError, match="reserved"):
            mailbox_alias.load(repo)


def test_a_reserved_rule_poisons_the_whole_file(tmp_path):
    """The exploit the reservation blocks: with `ghost -> all` + `all -> bob`
    refused at load, check_declared('ghost') still refuses and aliases_of('bob')
    matches no broadcast mail."""
    repo = _repo(tmp_path, {"tower-b": ["bob"]},
                 aliases="ghost -> all\nall -> bob\n")
    with pytest.raises(mailbox_alias.AliasError, match="reserved"):
        mailbox_alias.load(repo)
    assert mailbox_alias.safe_load(repo) == {}
    from agentflow_loop import mailbox_names
    assert mailbox_names.aliases_of("bob", repo) == set()
    with pytest.raises(mailbox.MailboxError, match="no install declares ghost"):
        mailbox.Store(tmp_path / "mailbox.jsonl").send(
            "claude-cloud", "ghost", "hi", repo=repo)


def test_no_alias_file_changes_nothing(tmp_path, store):
    """No mailbox.aliases: declared names work, undeclared refuse, reads are exact."""
    repo = _repo(tmp_path, {"tower-b": ["devin-tower"]})
    assert mailbox_alias.load(repo) == {}
    store.send("claude-cloud", "devin-tower", "declared", repo=repo)
    with pytest.raises(mailbox.MailboxError, match="no install declares ghost"):
        store.send("claude-cloud", "ghost", "hi", repo=repo)
    assert [m["text"] for m in store.inbox("devin-tower", repo=repo)] == ["declared"]
    assert store.inbox("devin-other", repo=repo) == []


def test_courier_mail_stays_addressed_to_the_old_name(tmp_path):
    """admit() keeps a relay line verbatim - a signature over the old name still
    verifies. The alias makes the line addressable (not refused), and read-side
    widening is what delivers it to the renamed agent."""
    repo = _repo(tmp_path, {"tower-b": ["devin-new"]},
                 aliases="old-name -> devin-new\n")
    store = mailbox.Store(tmp_path / "mailbox.jsonl", install="h")
    rec = {"mid": "01OLD0000000000000000OLD-x", "at": "2026-10-01T10:00:00+00:00",
           "from": "claude-cloud", "to": "old-name", "text": "pre-rename mail"}
    msg, new = store.admit(dict(rec), repo=repo)
    assert new and msg["to"] == "old-name" and "redirected" not in msg
    assert [m["text"] for m in store.inbox("devin-new", repo=repo)] == \
        ["pre-rename mail"]
