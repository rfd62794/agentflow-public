"""RepoMan's mail contract (Repo_Manager_Overseer_Coordination_Directive,
2026-10-11): the repo-scoped manager seat mails the install's scoped overseer
under a declared `<agent>-<device>-repoman` name, on `repoman:<repo>` topics -
fyi statuses collapse, pending questions never do.

Modeled on tests_loop/test_mailbox.py (the `store` fixture and the
_repo_with_actors helper) and tests_loop/test_beat_digest.py (the
settings/seams/mail fakes); helpers are copied, not imported across modules.
"""

import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import beat_digest, mailbox
from directive_queue_mcp import identity, mailbox_window


@pytest.fixture
def store(tmp_path):
    return mailbox.Store(tmp_path / "state" / "mailbox.jsonl")


def _repo_with_actors(tmp_path, files):
    """A tmp checkout: <repo>/docs/identity/<install>.actors per {install: [names]}."""
    repo = tmp_path / "repo"
    directory = repo / "docs" / "identity"
    directory.mkdir(parents=True)
    for install, names in files.items():
        (directory / f"{install}.actors").write_text(
            "\n".join([install, *names]) + "\n", encoding="utf-8")
    return repo


def settings(tmp_path, **kw):
    base = dict(name="cleanroom", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset())
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    base = dict(
        mail_new=lambda: [],
        prs=lambda: {},
        heads=lambda: {},
        queue_rows=lambda: {"review": set(), "blocked": set(), "held": set()},
        runs=lambda: {"dead": [], "stalled": [], "live": []},
        evidence=lambda repo, head: None,
        clock=lambda: datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def mail(id_, sender="peer", at="2026-10-04T11:00:00", text="hello"):
    return {"id": id_, "from": sender, "at": at, "text": text}


def test_a_repoman_handoff_round_trips_and_the_overseer_replies(store):
    sent = store.send("claude-laptop-repoman", "devin-laptop-overseer",
                      "[repoman:RFDGameStudio] queued Shoal_Polish_Directive.md as Draft",
                      kind="handoff", topic="repoman:RFDGameStudio:shoal-polish")
    got = store.inbox("devin-laptop-overseer")
    assert [m["id"] for m in got] == [sent["id"]]
    msg = got[0]
    assert msg["from"] == "claude-laptop-repoman"
    assert msg["kind"] == "handoff"
    assert msg["topic"] == "repoman:RFDGameStudio:shoal-polish"
    assert msg["text"].startswith("[repoman:RFDGameStudio] ")
    # The overseer's reply on the same topic reaches the RepoMan inbox...
    store.send("devin-laptop-overseer", "claude-laptop-repoman",
               "approved; dispatching", kind="fyi",
               topic="repoman:RFDGameStudio:shoal-polish")
    reply = store.inbox("claude-laptop-repoman")
    assert [m["text"] for m in reply] == ["approved; dispatching"]
    assert reply[0]["kind"] == "fyi"
    # ...and nobody else's inbox sees either message.
    assert store.inbox("devin-tower-repoman") == []


def test_the_overseer_filters_repoman_mail_by_topic_prefix(store):
    store.send("claude-laptop-repoman", "devin-laptop-overseer",
               "[repoman:RFDGameStudio] status", kind="fyi", topic="repoman:RFDGameStudio")
    store.send("devin-tower", "devin-laptop-overseer", "unrelated", topic="other:thing")
    store.send("devin-tower", "devin-laptop-overseer", "untopiced mail")
    inbox = store.inbox("devin-laptop-overseer")
    repoman = [m for m in inbox if str(m.get("topic") or "").startswith("repoman:")]
    assert [m["text"] for m in repoman] == ["[repoman:RFDGameStudio] status"]


def test_status_collapses_but_a_pending_question_is_never_hidden(store):
    store.send("claude-laptop-repoman", "devin-laptop-overseer",
               "[repoman:R] first status", kind="fyi", topic="repoman:R")
    store.send("claude-laptop-repoman", "devin-laptop-overseer",
               "[repoman:R] question: widen the grant?", kind="request",
               topic="repoman:R:q1")
    store.send("claude-laptop-repoman", "devin-laptop-overseer",
               "[repoman:R] second status", kind="fyi", topic="repoman:R")
    view = mailbox_window.collapse_topics(store.inbox("devin-laptop-overseer"))
    assert [(m["kind"], m["topic"]) for m in view] == [
        ("request", "repoman:R:q1"), ("fyi", "repoman:R")]
    assert view[-1]["collapsed"] == 1


def test_kinds_decide_whether_the_overseer_must_act(store):
    for kind in ("handoff", "request", "hold", "fyi"):
        store.send("claude-laptop-repoman", "devin-laptop-overseer",
                   f"[repoman:R] a {kind}", kind=kind, topic=f"repoman:R:{kind}")
    view = mailbox_window.digest(store.inbox("devin-laptop-overseer"))
    assert view["total"] == 4
    assert view["actionable"] == 3                       # fyi needs no answer
    assert view["by_kind"] == {"handoff": 1, "request": 1, "hold": 1, "fyi": 1}
    with pytest.raises(mailbox.MailboxError):
        store.send("claude-laptop-repoman", "devin-laptop-overseer",
                   "[repoman:R] a plan", kind="plan")


def test_the_beat_digest_shows_a_repoman_note_by_its_text_prefix(tmp_path):
    st = settings(tmp_path)
    sm = seams(mail_new=lambda: [
        mail(4, "claude-laptop-repoman",
             text="[repoman:RFDGameStudio] queued shoal polish")])
    out = beat_digest.digest(st, sm)
    assert any(line.startswith("mail #4 claude-laptop-repoman: [repoman:RFDGameStudio]")
               for line in out["lines"])
    assert out["nothing_new"] is False


def test_the_repoman_names_are_addressable_and_an_undeclared_one_is_refused(
        store, tmp_path):
    repo = _repo_with_actors(tmp_path, {"personal-laptop": [
        "devin-laptop-repoman", "claude-laptop-repoman"]})
    msg = store.send("devin-laptop-overseer", "claude-laptop-repoman", "reply",
                     repo=repo)
    assert msg["to"] == "claude-laptop-repoman"
    for name in ("claude-laptop-repoman-x", "repoman"):
        with pytest.raises(mailbox.MailboxError, match="no install declares"):
            store.send("devin-laptop-overseer", name, "hi", repo=repo)
    assert [m["text"] for m in store.inbox("claude-laptop-repoman")] == ["reply"]


def test_every_install_declares_its_repoman_names_in_the_committed_identity_files():
    """The four committed .actors files each carry both RepoMan seats - the one
    test that reads the real checkout (docs/identity/<install>.actors only)."""
    root = Path(__file__).resolve().parents[3]
    name_re = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
    for install, device in (("personal-laptop", "laptop"), ("tower-b", "tower"),
                            ("towera", "towera"), ("cleanroom", "cleanroom")):
        declared = identity.actors(root, install)
        for agent in ("devin", "claude"):
            name = f"{agent}-{device}-repoman"
            assert name in declared, f"{install}.actors does not declare {name}"
            assert name_re.match(name)
