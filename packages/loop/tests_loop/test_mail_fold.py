"""mail_fold: the beat's routine-mail fold (Mail_Digest_Fold_Directive).

classify/plan are pure over the peeked record dicts; apply() is the seam
beat._new_mail calls - flag off returns its inputs unchanged, dry-run counts
without writing, and a live run moves each recipient's read cursor across the
contiguous foldable prefix only, remembering the rest in mail-folded.json.
"""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import beat, mail_beat, mail_fold
from directive_queue_mcp import mailbox_client as mc

KNOWN = ["devin-tower", "peer-a"]


def rec(kind="fyi", text="noted", sender="devin-tower", to="devin-tower",
        verified=True, id=1, key="m1"):
    return {"to_name": to, "id": id, "key": key, "from": sender,
            "kind": kind, "text": text, "verified": verified}


def settings(tmp_path, beat_cfg):
    sd = tmp_path / "state"
    return SimpleNamespace(state_dir=sd, log_file=sd / "agentflow.log",
                           source=tmp_path / "agentflow.toml", beat=beat_cfg)


@pytest.fixture
def cursors(monkeypatch):
    """load_cursor/save_cursor over a dict - the high-water mark the fold may move."""
    store = {}
    monkeypatch.setattr(mc, "load_cursor", lambda name: store.get(name, (0, "")))
    monkeypatch.setattr(mc, "save_cursor",
                        lambda name, cursor: store.__setitem__(name, mc.cursor_pair(cursor)))
    return store


@pytest.fixture
def own_names(monkeypatch):
    """The install's own mailbox names - the first half of the allow-list."""
    monkeypatch.setattr(mail_beat, "names", lambda block, env=None: ["devin-tower"])
    monkeypatch.setattr(mail_beat, "_block", lambda s: {})


# --- classify: the allow-list ------------------------------------------------


def test_a_known_sender_fyi_folds():
    assert mail_fold.classify(rec(), KNOWN) == "fold"


def test_an_explicit_ack_kind_folds():
    assert mail_fold.classify(rec(kind="ack", text="ack #12"), KNOWN) == "fold"
    assert mail_fold.classify(rec(kind="ACK", text="  ACK #1073"), KNOWN) == "fold"


def test_a_missing_or_empty_kind_keeps_even_with_ack_text():
    for text in ("ack #12", "deploy finished", ""):
        assert mail_fold.classify(rec(kind="", text=text), KNOWN) == "keep"
        assert mail_fold.classify(rec(kind=None, text=text), KNOWN) == "keep"
    no_kind = rec(text="ack #12")
    del no_kind["kind"]
    assert mail_fold.classify(no_kind, KNOWN) == "keep"
    assert mail_fold.classify(rec(kind="note", text="ack #12"), KNOWN) == "keep"


def test_an_empty_text_fyi_folds():
    assert mail_fold.classify(rec(text=""), KNOWN) == "fold"


@pytest.mark.parametrize("kind", ["request", "hold", "verdict", "handoff"])
def test_the_answer_kinds_never_fold_even_with_ack_text(kind):
    assert mail_fold.classify(rec(kind=kind, text="ack #12"), KNOWN) == "keep"


def test_an_unknown_or_missing_sender_keeps():
    assert mail_fold.classify(rec(sender="stranger"), KNOWN) == "keep"
    assert mail_fold.classify(rec(sender=""), KNOWN) == "keep"
    # ... unless the install listed it under [beat] known_senders
    assert mail_fold.classify(rec(sender="stranger"), KNOWN + ["stranger"]) == "fold"


def test_a_question_keeps():
    assert mail_fold.classify(rec(text="fyi - is this ok?"), KNOWN) == "keep"


def test_a_bad_signature_keeps_whatever_the_kind():
    assert mail_fold.classify(rec(verified=False), KNOWN) == "keep"
    assert mail_fold.classify(rec(kind="ack", text="ack #12", verified=False), KNOWN) == "keep"
    # "unsigned" is not a failure
    assert mail_fold.classify(rec(verified="unsigned"), KNOWN) == "fold"


# --- plan: prefix, folded keys, digest ----------------------------------------


def test_plan_stops_the_prefix_at_the_first_kept_message():
    p = mail_fold.plan([rec(id=1, key="m1"),
                        rec(id=2, key="m2", kind="request"),
                        rec(id=3, key="m3")], KNOWN)
    assert p.prefix == {"devin-tower": 1}
    assert p.folded_keys == {"devin-tower": ["m3"]}
    assert [r["id"] for r in p.folded] == [1, 3]
    assert [r["id"] for r in p.kept] == [2]
    assert p.line == "mail: folded 2 fyi/ack (senders: devin-tower x2)"


def test_the_digest_counts_senders_and_caps_the_list():
    recs = [rec(id=i, key=f"m{i}", sender=f"peer-{i}") for i in range(7)]
    p = mail_fold.plan(recs, KNOWN + [f"peer-{i}" for i in range(7)])
    assert p.line.startswith("mail: folded 7 fyi/ack (senders: ")
    assert p.line.count("x1") == 5                     # five senders, no more
    assert mail_fold.plan([], KNOWN).line == ""


# --- apply: the seam ------------------------------------------------------------


def test_flag_off_never_reads_and_writes_nothing(tmp_path, monkeypatch):
    st = settings(tmp_path, {"mail_fold": False})

    def no_read(*a, **k):
        raise AssertionError("the fold ran with the flag off")
    monkeypatch.setattr(mail_fold, "plan", no_read)
    monkeypatch.setattr(mail_beat, "names", no_read)
    monkeypatch.setattr(mc, "load_cursor", no_read)
    recs = [rec(id=1)]
    kept, fresh = mail_fold.apply(st, recs, {"devin-tower": 1})
    assert kept == recs and fresh == {"devin-tower": 1}
    assert not (st.state_dir / mail_fold.FOLDED_FILE).exists()
    # a settings with no [beat] at all is the same - the default is off
    st2 = SimpleNamespace(state_dir=st.state_dir, log_file=st.log_file)
    kept2, fresh2 = mail_fold.apply(st2, recs, {"devin-tower": 1})
    assert kept2 == recs and fresh2 == {"devin-tower": 1}
    assert not (st.state_dir / mail_fold.FOLDED_FILE).exists()


def test_dry_run_counts_and_logs_but_changes_nothing(tmp_path, own_names, cursors):
    st = settings(tmp_path, {"mail_fold": True})        # dry_run defaults true
    recs = [rec(id=1, key="m1"),
            rec(id=2, key="m2", kind="request"),
            rec(id=3, key="m3")]
    kept, fresh = mail_fold.apply(st, recs, {"devin-tower": 3})
    assert [r["id"] for r in kept] == [1, 2, 3]
    assert fresh == {"devin-tower": 3}
    assert cursors == {}                                 # no cursor moved
    assert not (st.state_dir / mail_fold.FOLDED_FILE).exists()
    log = st.log_file.read_text(encoding="utf-8")
    assert "mail fold would hide 2, keep 1" in log
    assert "mail: folded 2 fyi/ack (senders: devin-tower x2)" in log


def test_live_fold_moves_the_cursor_across_the_prefix_only(tmp_path, own_names, cursors):
    st = settings(tmp_path, {"mail_fold": True, "mail_fold_dry_run": False})
    recs = [rec(id=1, key="m1"),
            rec(id=2, key="m2", kind="request"),
            rec(id=3, key="m3")]
    kept, fresh = mail_fold.apply(st, recs, {"devin-tower": 3})
    assert [r["id"] for r in kept] == [2]
    assert cursors["devin-tower"] == (0, "m1")           # stopped before the request
    written = json.loads((st.state_dir / mail_fold.FOLDED_FILE).read_text("utf-8"))
    assert written["folded"] == {"devin-tower": ["m3"]}
    assert [r["key"] for r in written["records"]] == ["m1", "m3"]   # every folded one
    assert fresh == {"devin-tower": 3}                   # the kept record still names it

    # Next beat: m3 is still unread but already folded - hidden, not re-judged,
    # and the cursor still cannot move while the request blocks the prefix.
    kept2, _ = mail_fold.apply(st, recs[1:], {"devin-tower": 1})
    assert [r["id"] for r in kept2] == [2]
    assert cursors["devin-tower"] == (0, "m1")

    # Once the reader passes the request, the folded key prunes out of the file.
    cursors["devin-tower"] = (0, "m3")
    mail_fold.apply(st, recs[1:], {"devin-tower": 0})
    written = json.loads((st.state_dir / mail_fold.FOLDED_FILE).read_text("utf-8"))
    assert written["folded"] == {}
    assert [r["key"] for r in written["records"]] == ["m1", "m3"]   # the audit trail stays


def test_a_fully_folded_recipient_drops_its_count_judgment(tmp_path, own_names, cursors):
    st = settings(tmp_path, {"mail_fold": True, "mail_fold_dry_run": False})
    kept, fresh = mail_fold.apply(st, [rec(id=1, key="m1"), rec(id=2, key="m2")],
                                  {"devin-tower": 2, "other": 1})
    assert kept == []
    # devin-tower's records all folded - no judgment; "other" had no records at
    # all, so its count judgment stands exactly as it does today.
    assert fresh == {"other": 1}
    assert cursors["devin-tower"] == (0, "m2")


def test_the_digest_line_is_logged_never_a_judgment(tmp_path, own_names, cursors,
                                                   monkeypatch):
    st = settings(tmp_path, {"mail_fold": True, "mail_fold_dry_run": False})
    recs = [rec(id=1, key="m1"), rec(id=2, key="m2")]
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None: recs)
    out = beat._new_mail(st, {"mail": {"devin-tower": 2}})
    assert out == []                                     # nothing for needs_judgment
    assert "mail: folded 2 fyi/ack" in st.log_file.read_text(encoding="utf-8")


# --- production-shaped records: exactly what mail_beat.peek stores -----------------


def peeked(tmp_path, monkeypatch, *msgs, to="devin-tower"):
    """Records as mail_beat.peek writes them (kind included), read back by load_new."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    st = settings(tmp_path, {"mail_fold": True, "mail_fold_dry_run": False})
    st.source.parent.mkdir(parents=True, exist_ok=True)
    st.source.write_text(f'[mailbox]\nwatch = ["{to}"]\n', encoding="utf-8")

    def read(s, block, _since):
        return "relay", [dict(m, to=to) for m in msgs], ""
    mail_beat.peek(st, env={}, read=read)
    return st, mail_beat.load_new(st.state_dir)


def msg(i, kind="fyi", text="noted", sender="devin-tower"):
    return {"id": i, "mid": f"m{i:04d}", "from": sender, "kind": kind, "text": text,
            "at": f"2026-10-07T10:{i % 60:02d}:00+00:00", "verified": True}


def test_peek_carries_the_kind_through(tmp_path, monkeypatch, cursors):
    _st, recs = peeked(tmp_path, monkeypatch, msg(1, "hold"), msg(2, "fyi"),
                       dict(msg(3), kind=None))
    assert [r["kind"] for r in recs] == ["hold", "fyi", ""]


@pytest.mark.parametrize("kind", ["hold", "verdict", "request", "handoff"])
def test_a_production_answer_kind_with_ack_text_is_kept_and_never_advances(
        tmp_path, monkeypatch, cursors, kind):
    st, recs = peeked(tmp_path, monkeypatch, msg(1, kind, "ack #12 hold everything STOP"))
    kept, fresh = mail_fold.apply(st, recs, {"devin-tower": 1})
    assert [r["id"] for r in kept] == [1] and fresh == {"devin-tower": 1}
    assert "devin-tower" not in cursors
    assert not (st.state_dir / mail_fold.FOLDED_FILE).exists()


def test_a_production_record_with_no_kind_is_kept(tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, dict(msg(1, text="ack #12"), kind=None),
                      {k: v for k, v in msg(2, text="ack #13").items() if k != "kind"})
    kept, _fresh = mail_fold.apply(st, recs, {"devin-tower": 2})
    assert [r["id"] for r in kept] == [1, 2]
    assert cursors == {}


def test_a_production_fyi_from_a_known_sender_folds(tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, msg(1), msg(2, "hold", "stop"))
    kept, _fresh = mail_fold.apply(st, recs, {"devin-tower": 2})
    assert [r["id"] for r in kept] == [2]
    assert cursors["devin-tower"] == (0, "m0001")


def test_every_folded_message_is_saved_in_full_and_named_in_the_digest(
        tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, msg(1, text="build ok"),
                      msg(2, "request", "please look"), msg(3, "ack", "ack #9"))
    mail_fold.apply(st, recs, {"devin-tower": 3})
    saved = json.loads((st.state_dir / mail_fold.FOLDED_FILE).read_text("utf-8"))["records"]
    assert [(r["id"], r["key"], r["from"], r["kind"], r["text"], r["ts"]) for r in saved] == [
        (1, "m0001", "devin-tower", "fyi", "build ok", "2026-10-07T10:01:00+00:00"),
        (3, "m0003", "devin-tower", "ack", "ack #9", "2026-10-07T10:03:00+00:00")]
    log = st.log_file.read_text(encoding="utf-8")
    assert "mail: folded 2 fyi/ack" in log
    assert "2 full record(s) saved in" in log and mail_fold.FOLDED_FILE in log


def test_the_saved_records_are_bounded_and_not_duplicated(tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, msg(1), msg(2))
    mail_fold.apply(st, recs, {"devin-tower": 2})
    mail_fold.apply(st, recs, {"devin-tower": 2})        # the cursor save was lost: refold
    path = st.state_dir / mail_fold.FOLDED_FILE
    assert len(json.loads(path.read_text("utf-8"))["records"]) == 2
    monkeypatch.setattr(mail_fold, "MAX_RECORDS", 3)
    more = [dict(r, id=10 + i, key=f"m{10 + i}") for i, r in enumerate(recs * 2)]
    mail_fold.apply(st, more, {"devin-tower": 4})
    assert len(json.loads(path.read_text("utf-8"))["records"]) == 3


def test_a_failed_save_keeps_everything_and_never_moves_the_cursor(
        tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, msg(1), msg(2))

    def boom(path, data):
        raise OSError("disk full")
    monkeypatch.setattr(mail_beat, "_save_json", boom)
    kept, fresh = mail_fold.apply(st, recs, {"devin-tower": 2})
    assert [r["id"] for r in kept] == [1, 2] and fresh == {"devin-tower": 2}
    assert cursors == {}
    assert "mail fold not applied" in st.log_file.read_text(encoding="utf-8")


def test_the_peek_cap_leaves_the_unseen_remainder_visible(tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, msg(1), msg(2))
    # 60 unread but the peek only holds 2: the oldest 58 were never seen.
    kept, fresh = mail_fold.apply(st, recs, {"devin-tower": 60})
    assert [r["id"] for r in kept] == [1, 2] and fresh == {"devin-tower": 60}
    assert cursors == {}
    assert not (st.state_dir / mail_fold.FOLDED_FILE).exists()


def test_an_exception_in_the_fold_falls_back_to_the_unfolded_mail(
        tmp_path, monkeypatch, cursors):
    st, recs = peeked(tmp_path, monkeypatch, msg(1), msg(2, "request", "look"))
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None: recs)

    def boom(*a, **k):
        raise RuntimeError("fold exploded")
    monkeypatch.setattr(mail_fold, "apply", boom)
    out = beat._new_mail(st, {"mail": {"devin-tower": 2}})
    assert [(j.kind, j.ref) for j in out] == [("new_mail", "1"), ("new_mail", "2")]
    assert "mail fold failed" in st.log_file.read_text(encoding="utf-8")
    assert cursors == {}
