"""The publish-reconcile conflict mailer's persistent dedup
(Mailbox_History_And_Backlog): one mail per conflict tuple, a resend when the
state changes, one resolved fyi when it clears - replacing the in-memory key
that forgot on every restart (the 12 identical mails of 2026-10-08)."""

import json
from types import SimpleNamespace

from agentflow_loop import conflict_mail_state, rfd_publish


def _settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(name="test-tower", state_dir=sd,
                           log_file=sd / "agentflow.log",
                           publish={"url": "https://m.example/x.git"})


def _seams(sent):
    return SimpleNamespace(mail=lambda to, text, topic="": sent.append((to, topic, text)))


def test_the_recorded_state_round_trips_and_the_detail_hash_counts(tmp_path):
    sd = tmp_path / "state"
    state = conflict_mail_state.state_of("org1", "up1", "conflict: a.py")
    assert not conflict_mail_state.already_mailed(sd, state)
    conflict_mail_state.record(sd, state)
    assert conflict_mail_state.load(sd)["org"] == "org1"
    assert conflict_mail_state.already_mailed(sd, state)
    # a changed detail is a different conflict even with the same two shas
    assert not conflict_mail_state.already_mailed(
        sd, conflict_mail_state.state_of("org1", "up1", "conflict: b.py"))
    assert conflict_mail_state.take(sd) == state
    assert conflict_mail_state.take(sd) is None           # cleared: taken once
    assert conflict_mail_state.load(sd) is None


def test_unchanged_conflict_mails_once_a_changed_one_again_and_resolved_once(
        tmp_path):
    st = _settings(tmp_path)
    sent = []
    mailer = rfd_publish._conflict_mailer(st, _seams(sent))
    mailer("orgsha-one", "rfdsha-one", "conflict detail")
    mailer("orgsha-one", "rfdsha-one", "conflict detail")      # unchanged: quiet
    assert [(to, topic) for to, topic, _ in sent] == \
        [(w, conflict_mail_state.TOPIC) for w in rfd_publish.CONFLICT_MAIL_TO]
    assert all("merge conflict" in text for _, _, text in sent)
    mailer("orgsha-two", "rfdsha-one", "conflict detail")      # new state: mail
    assert len(sent) == 4
    rfd_publish._resolved_notice(st, _seams(sent))             # resolved fyi, once
    assert len(sent) == 6 and "resolved" in sent[-1][2]
    assert sent[-1][1] == conflict_mail_state.TOPIC
    rfd_publish._resolved_notice(st, _seams(sent))             # record cleared
    assert len(sent) == 6


def test_maybe_reconcile_mails_one_resolved_notice_after_a_recorded_conflict(
        tmp_path):
    st = _settings(tmp_path)
    conflict_mail_state.record(
        st.state_dir, conflict_mail_state.state_of("o", "r", "d"))

    def git(repo, *args, **kw):
        cmd = " ".join(map(str, args))
        if cmd.startswith("fetch"):
            return 0, ""
        if cmd.startswith("rev-list"):
            return 0, "0 0"              # the mains agree: the conflict cleared
        raise AssertionError(cmd)

    sent = []
    out = rfd_publish.maybe_reconcile("repo", st, {},
                                      SimpleNamespace(git=git, mail=lambda to, text,
                                                      topic="": sent.append(
                                                          (to, topic, text))))
    assert out["skipped"] == "origin/main and rfd62794 main in sync"
    assert [(to, topic) for to, topic, _ in sent] == \
        [(w, conflict_mail_state.TOPIC) for w in rfd_publish.CONFLICT_MAIL_TO]
    assert "resolved" in sent[0][2]
    assert conflict_mail_state.load(st.state_dir) is None
    # the record is gone: a second in-sync beat mails nothing more
    rfd_publish.maybe_reconcile("repo", st, {},
                                SimpleNamespace(git=git, mail=lambda *a: sent.append(a)))
    assert len(sent) == 2


def test_a_failed_send_never_records_the_state(tmp_path):
    st = _settings(tmp_path)
    state_dir = st.state_dir

    def boom(to, text, topic=""):
        raise RuntimeError("hub down")

    mailer = rfd_publish._conflict_mailer(st, SimpleNamespace(mail=boom))
    mailer("orgsha", "rfdsha", "detail")                        # sends fail
    assert conflict_mail_state.load(state_dir) is None          # nothing recorded
    sent = []
    mailer = rfd_publish._conflict_mailer(st, _seams(sent))
    mailer("orgsha", "rfdsha", "detail")                        # so it tries again
    assert len(sent) == 2
    assert json.loads((state_dir / conflict_mail_state.FILE).read_text())["org"] == "orgsha"
