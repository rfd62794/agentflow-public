"""The trigger lifecycle's named states and its stale transition
(Pulse_Tiered_Scheduler).

A trigger file moves pending -> claimed -> done|stale|dead. `stale` is the
terminal the inbox janitor writes for a trigger whose queue row is gone:
outcome stays "ok" on purpose - anything else lands the key in
inbox.failed_keys and the trigger regenerates forever - while the
"stale: <reason>" summary keeps the audit trail a bare delete would lose.
"""

from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import inbox, inbox_janitor, trigger_lifecycle

NOW = datetime(2026, 11, 16, 12, 0)


def _dirs(tmp_path):
    return SimpleNamespace(inbox=tmp_path / "inbox",
                           processing=tmp_path / "processing",
                           done=tmp_path / "done")


def _trigger(dirs_, kind="review", **fields):
    trig = inbox.new_trigger(kind, NOW, fields.pop("key", "k"), False, **fields)
    return inbox.write(trig, dirs_.inbox)


# --- state_of: where a file sits -------------------------------------------------

def test_state_of_reads_the_three_folders(tmp_path):
    dirs_ = _dirs(tmp_path)
    pending = _trigger(dirs_)
    assert trigger_lifecycle.state_of(
        pending, inbox_dir=dirs_.inbox, processing_dir=dirs_.processing,
        done_dir=dirs_.done) == trigger_lifecycle.PENDING

    claimed = inbox.claim(pending, dirs_.processing)
    assert trigger_lifecycle.state_of(
        claimed, inbox_dir=dirs_.inbox, processing_dir=dirs_.processing,
        done_dir=dirs_.done) == trigger_lifecycle.CLAIMED


def test_state_of_done_dead_and_stale_inside_done(tmp_path):
    dirs_ = _dirs(tmp_path)
    ok = inbox.finish(_trigger(dirs_, key="ok"), dirs_.done,
                      {"by": "w", "outcome": "ok", "summary": "done"})
    dead = inbox.finish(_trigger(dirs_, key="dead"), dirs_.done,
                        {"by": "w", "outcome": "refused", "summary": "no"})
    stale = trigger_lifecycle.finish_stale(_trigger(dirs_, key="stale"),
                                           dirs_.done, "directive file missing")
    kw = dict(inbox_dir=dirs_.inbox, processing_dir=dirs_.processing,
              done_dir=dirs_.done)
    assert trigger_lifecycle.state_of(ok, **kw) == trigger_lifecycle.DONE
    assert trigger_lifecycle.state_of(dead, **kw) == trigger_lifecycle.DEAD
    assert trigger_lifecycle.state_of(stale, **kw) == trigger_lifecycle.STALE


def test_state_of_an_unreadable_done_result_is_dead(tmp_path):
    """A done/ file whose result cannot be read is no success - it reads dead,
    so its key can rejoin detection like every other dead outcome."""
    dirs_ = _dirs(tmp_path)
    done_file = _trigger(dirs_)
    dirs_.done.mkdir(parents=True)
    bad = dirs_.done / done_file.name
    bad.write_text("{not json", encoding="utf-8")
    assert trigger_lifecycle.state_of(
        bad, inbox_dir=dirs_.inbox, processing_dir=dirs_.processing,
        done_dir=dirs_.done) == trigger_lifecycle.DEAD


def test_state_of_outside_the_folders_reads_pending(tmp_path):
    """A file nowhere in the lifecycle is work not yet claimed."""
    dirs_ = _dirs(tmp_path)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}", encoding="utf-8")
    assert trigger_lifecycle.state_of(
        elsewhere, inbox_dir=dirs_.inbox, processing_dir=dirs_.processing,
        done_dir=dirs_.done) == trigger_lifecycle.PENDING


# --- finish_stale: the named terminal transition ----------------------------------

def test_finish_stale_moves_the_file_and_records_the_reason(tmp_path):
    dirs_ = _dirs(tmp_path)
    path = _trigger(dirs_, repo="Repo", file="Gone.md")
    moved = trigger_lifecycle.finish_stale(path, dirs_.done,
                                           "directive file missing")
    assert moved.parent == dirs_.done
    assert inbox.pending(dirs_.inbox) == []
    result = inbox.read(moved)["result"]
    assert result == {"by": "janitor", "outcome": "ok",
                      "summary": "stale: directive file missing"}


def test_a_stale_finish_never_lands_in_failed_keys(tmp_path):
    """The whole point of outcome 'ok': failed_keys feeds the next tick's
    handled-set removal - a stale trigger in it would regenerate forever."""
    dirs_ = _dirs(tmp_path)
    trigger_lifecycle.finish_stale(_trigger(dirs_, key="keep-me"), dirs_.done,
                                   "row is Done")
    assert "keep-me" not in inbox.failed_keys(dirs_.done)


# --- the janitor writes through the lifecycle -------------------------------------

def test_the_janitor_finishes_through_the_named_transition(tmp_path):
    """sweep() produces exactly the stale terminal state - same moved file,
    same result shape, same handled-key bookkeeping."""
    dirs_ = _dirs(tmp_path)
    path = _trigger(dirs_, repo="Repo", file="Gone.md", key="repo/gone.md",
                    path=str(tmp_path / "ws" / "Repo" / "Gone.md"))
    settings = SimpleNamespace(inbox=dirs_.inbox, done=dirs_.done)
    state = SimpleNamespace(handled=set())
    finished = inbox_janitor.sweep(settings, [], state, NOW, min_age_min=0)
    assert finished == [f"{path.stem}: directive file missing"]
    done_files = inbox.pending(dirs_.done)
    assert len(done_files) == 1
    result = inbox.read(done_files[0])["result"]
    assert result["outcome"] == "ok"
    assert result["summary"] == "stale: directive file missing"
    assert state.handled == {"repo/gone.md"}
