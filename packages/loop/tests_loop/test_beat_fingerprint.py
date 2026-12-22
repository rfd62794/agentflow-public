"""`beat-digest --needs-model` / `--ack` (Beat_Digest_Escalate_On_Change): a
stable fingerprint per change set and a pending store that remembers change
the digest's own baseline already consumed, so a quiet beat after an unacked
change still exits 1 until `beat-digest --ack` records the acting beat.

All seams are fakes: no gh, no git, no mailbox, no model. The only real writes
are beat-digest.json / beat-fingerprint.json under tmp_path.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_digest, beat_fingerprint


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


def args(**kw):
    """The argparse namespace dispatch hands beat_fingerprint.main."""
    base = dict(needs_model=True, ack=False, since=None, json=False)
    base.update(kw)
    return SimpleNamespace(**base)


def mail(id_, sender="peer", at="2026-10-04T11:00:00", text="hello"):
    return {"id": id_, "from": sender, "at": at, "text": text}


def fp_state(st):
    return json.loads(
        (Path(st.state_dir) / "beat-fingerprint.json").read_text())


def test_fingerprint_is_stable_and_order_independent():
    a = beat_fingerprint.fingerprint(
        {"mail": ["b line", "a line"], "prs": ["x"]}, ["m2", "m1"])
    b = beat_fingerprint.fingerprint(
        {"prs": ["x"], "mail": ["a line", "b line"]}, ["m1", "m2"])
    assert a == b
    assert len(a) == 16 and int(a, 16) >= 0            # 16 hex chars


def test_same_changes_same_fingerprint_different_changes_differ():
    base = beat_fingerprint.fingerprint({"mail": ["mail #1 x: hi"]}, [])
    same = beat_fingerprint.fingerprint({"mail": ["mail #1 x: hi"]}, [])
    diff = beat_fingerprint.fingerprint({"mail": ["mail #2 x: hi"]}, [])
    assert base == same and base != diff
    # unknown names are part of the identity too
    assert beat_fingerprint.fingerprint({}, ["mail"]) \
        != beat_fingerprint.fingerprint({}, [])


def test_quiet_beat_after_ack_exits_zero(tmp_path, capsys):
    st = settings(tmp_path)
    sm = seams()
    assert beat_fingerprint.main(st, args(), seams=sm) == 1   # first run
    assert beat_fingerprint.main(st, args(ack=True), seams=sm) == 0
    capsys.readouterr()
    assert beat_fingerprint.main(st, args(), seams=sm) == 0
    out = capsys.readouterr().out
    assert "NOTHING NEW" in out and "fingerprint:" not in out


def test_a_change_exits_one_and_stays_one_until_acked_even_though_the_digest_consumed_its_baseline(tmp_path, capsys):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())                       # baseline exists
    beat_fingerprint.main(st, args(ack=True), seams=seams())
    capsys.readouterr()
    sm = seams(mail_new=lambda: [mail(5)])
    assert beat_fingerprint.main(st, args(), seams=sm) == 1
    first = capsys.readouterr().out
    assert "mail #5" in first and "fingerprint:" in first
    # the digest consumed its baseline - prints NOTHING NEW - yet the
    # unacked pending change keeps the exit at 1
    assert beat_fingerprint.main(st, args(), seams=sm) == 1
    second = capsys.readouterr().out
    assert "NOTHING NEW" in second and "fingerprint:" in second
    assert beat_fingerprint.main(st, args(), seams=sm) == 1


def test_ack_clears_pending_and_next_quiet_beat_exits_zero(tmp_path, capsys):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())
    sm = seams(mail_new=lambda: [mail(3)])
    assert beat_fingerprint.main(st, args(), seams=sm) == 1
    capsys.readouterr()
    assert beat_fingerprint.main(st, args(ack=True), seams=sm) == 0
    out = capsys.readouterr().out
    assert out.startswith("acked ")
    store = fp_state(st)
    assert store["pending"] == {"sources": {}, "unknown": []}
    assert store["acked"] == out.split()[1]
    assert beat_fingerprint.main(st, args(), seams=seams()) == 0


def test_unknown_source_and_first_run_and_corrupt_file_exit_one(tmp_path, capsys):
    # a first run must never skip the model
    assert beat_fingerprint.main(settings(tmp_path / "a"), args(),
                                 seams=seams()) == 1
    # a failed source counts as changed - a skip must never hide it
    st = settings(tmp_path / "b")
    beat_digest.digest(st, seams())
    beat_fingerprint.main(st, args(ack=True), seams=seams())
    broken = seams(mail_new=lambda: (_ for _ in ()).throw(
        RuntimeError("hub down")))
    assert beat_fingerprint.main(st, args(), seams=broken) == 1
    # a corrupt fingerprint file fails open
    st2 = settings(tmp_path / "c")
    beat_digest.digest(st2, seams())
    (Path(st2.state_dir) / "beat-fingerprint.json").write_text("{corrupt")
    assert beat_fingerprint.main(st2, args(), seams=seams()) == 1
    capsys.readouterr()


def test_since_peek_does_not_touch_the_pending_store(tmp_path, capsys):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())
    sm = seams(mail_new=lambda: [mail(9)])
    assert beat_fingerprint.main(st, args(), seams=sm) == 1
    capsys.readouterr()
    before = fp_state(st)                    # pending holds the mail #9 line
    assert before["pending"]["sources"]["mail"]
    # a peek runs the digest but merges into and clears nothing; the exit
    # code follows the (quiet) digest alone even though pending is non-empty
    code = beat_fingerprint.main(st, args(since="2026-10-01T00:00:00"),
                                 seams=seams())
    out = capsys.readouterr().out
    assert code == 0 and "NOTHING NEW" in out
    assert fp_state(st) == before


def test_without_the_flags_output_and_exit_are_unchanged(tmp_path, capsys):
    st = settings(tmp_path)
    sm = seams(mail_new=lambda: [mail(7, "robert-claude-tower")])
    assert beat_digest.main(st, seams=sm) == 0
    golden = ("mail #7 robert-claude-tower: hello\n"
              "(first run - baseline recorded)\n")
    assert capsys.readouterr().out == golden
    assert beat_digest.main(st, seams=sm) == 0
    assert capsys.readouterr().out == "NOTHING NEW\n"


def test_ten_beat_gate(tmp_path, capsys):
    """The measurable gate: 4 changes, 5 quiet beats, 1 unknown source; exit 1
    from every unacked change onward until --ack, 0 only for quiet after ack."""
    st = settings(tmp_path)

    def beat(sm) -> int:
        code = beat_fingerprint.main(st, args(), seams=sm)
        capsys.readouterr()
        return code

    def ack() -> None:
        assert beat_fingerprint.main(st, args(ack=True), seams=seams()) == 0
        capsys.readouterr()

    broken = seams(mail_new=lambda: (_ for _ in ()).throw(
        RuntimeError("hub down")))

    exits = []
    exits.append(beat(seams(mail_new=lambda: [mail(1)])))   # 1: change
    exits.append(beat(seams()))                             # 2: quiet, unacked
    ack()
    exits.append(beat(seams()))                             # 3: quiet after ack
    exits.append(beat(seams(mail_new=lambda: [mail(2)])))   # 4: change
    exits.append(beat(seams()))                             # 5: quiet, unacked
    ack()
    exits.append(beat(seams(mail_new=lambda: [mail(3)])))   # 6: change
    exits.append(beat(seams()))                             # 7: quiet, unacked
    exits.append(beat(broken))                              # 8: unknown source
    ack()
    exits.append(beat(seams()))                             # 9: quiet after ack
    exits.append(beat(seams(mail_new=lambda: [mail(4)])))   # 10: never acked
    assert exits == [1, 1, 0, 1, 1, 1, 1, 1, 0, 1]
