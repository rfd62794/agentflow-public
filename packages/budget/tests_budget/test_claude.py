import json
import os
from datetime import datetime, timedelta

import pytest

from agentflow_budget import claude


def L(y=2026, mo=9, d=21, h=13, mi=34):
    """An aware datetime in the machine's local zone."""
    return datetime(y, mo, d, h, mi).astimezone()


def _write(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _usage_line(msg_id, ts, model="claude-sonnet-4", usage=None):
    return json.dumps({
        "type": "assistant", "timestamp": ts, "sessionId": "s1",
        "message": {"id": msg_id, "model": model,
                    "usage": usage or {"input_tokens": 10, "output_tokens": 2}},
    })


def _limit_line(ts, text):
    return json.dumps({
        "type": "assistant", "timestamp": ts, "error": "rate_limit",
        "isApiErrorMessage": True, "apiErrorStatus": 429,
        "message": {"content": [{"type": "text", "text": text}]},
    })


# ---- parse_limit -----------------------------------------------------------

def test_parse_limit_session_time():
    lim = claude.parse_limit(
        "You've hit your session limit · resets 2:20pm (America/New_York)", L(h=13, mi=34))
    assert lim.kind == "session"
    assert lim.reset_at == L(h=14, mi=20).replace(second=0, microsecond=0)


def test_parse_limit_hour_only():
    lim = claude.parse_limit(
        "You've hit your session limit · resets 6pm (America/New_York)", L(h=13))
    assert lim.reset_at == L(h=18, mi=0).replace(second=0, microsecond=0)


def test_parse_limit_date_and_time():
    lim = claude.parse_limit(
        "You've hit your weekly limit · resets Sep 25, 3pm (America/New_York)", L(d=21))
    assert lim.kind == "weekly"
    assert (lim.reset_at.month, lim.reset_at.day, lim.reset_at.hour) == (9, 25, 15)


def test_parse_limit_past_time_rolls_to_tomorrow():
    lim = claude.parse_limit("You've hit your session limit · resets 2:20pm", L(h=15, mi=0))
    assert (lim.reset_at.day, lim.reset_at.hour, lim.reset_at.minute) == (22, 14, 20)


def test_parse_limit_past_date_rolls_to_next_year():
    lim = claude.parse_limit("You've hit your weekly limit · resets Sep 10, 3pm", L(d=21))
    assert (lim.reset_at.year, lim.reset_at.month, lim.reset_at.day) == (2027, 9, 10)


def test_parse_limit_monthly_spend_no_reset():
    lim = claude.parse_limit(
        "You've hit your monthly spend limit · raise it at claude.ai/settings/usage", L(d=21))
    assert lim.kind == "monthly spend"
    assert (lim.reset_at.month, lim.reset_at.day, lim.reset_at.hour) == (10, 1, 0)


def test_parse_limit_garbage_and_no_reset():
    assert claude.parse_limit("rate limit hit", L()) is None
    lim = claude.parse_limit("You've hit your session limit", L())
    assert lim is not None and lim.kind == "session" and lim.reset_at is None
    lim2 = claude.parse_limit("You've hit your session limit · resets whenever", L())
    assert lim2 is not None and lim2.reset_at is None


# ---- scan ------------------------------------------------------------------

def test_scan_counts_duplicate_message_ids_once(tmp_path):
    ts = "2026-09-21T13:26:48.083Z"
    _write(tmp_path / "p" / "a.jsonl", [_usage_line("m1", ts), _usage_line("m1", ts)])
    state = {}
    usages, _ = claude.scan([tmp_path / "p"], state, L(d=13))
    assert len(usages) == 1
    assert len(state["usages"]) == 1


def test_scan_second_call_reads_only_appended(tmp_path):
    f = tmp_path / "a.jsonl"
    _write(f, [_usage_line("m1", "2026-09-21T13:00:00Z")])
    state = {}
    first, _ = claude.scan([tmp_path], state, L(d=13))
    assert len(first) == 1
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(_usage_line("m2", "2026-09-21T14:00:00Z") + "\n")
    second, _ = claude.scan([tmp_path], state, L(d=13))
    assert [u.msg_id for u in second] == ["m2"]
    assert len(state["usages"]) == 2


def test_scan_shrunk_file_is_reread(tmp_path):
    f = tmp_path / "a.jsonl"
    _write(f, [_usage_line("m1", "2026-09-21T13:00:00Z"), _usage_line("m2", "2026-09-21T13:01:00Z")])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    _write(f, [_usage_line("m3", "2026-09-21T13:02:00Z")])
    usages, _ = claude.scan([tmp_path], state, L(d=13))
    assert [u.msg_id for u in usages] == ["m3"]
    assert state["files"][str(f)]["offset"] == f.stat().st_size


def test_scan_skips_old_mtime_and_bad_json(tmp_path):
    old = tmp_path / "old.jsonl"
    _write(old, [_usage_line("m-old", "2026-09-21T13:00:00Z")])
    stale = (L(d=13) - timedelta(days=30)).timestamp()
    os.utime(old, (stale, stale))
    _write(tmp_path / "new.jsonl",
           ["not json{", _usage_line("m-new", "2026-09-21T13:00:00Z"), json.dumps({"type": "user"})])
    state = {}
    usages, _ = claude.scan([tmp_path], state, L(d=13))
    assert [u.msg_id for u in usages] == ["m-new"]


def test_scan_reads_limit_lines(tmp_path):
    _write(tmp_path / "a.jsonl", [
        _usage_line("m1", "2026-09-21T13:00:00Z"),
        _limit_line("2026-09-21T17:34:57.547Z",
                    "You've hit your session limit · resets 2:20pm (America/New_York)"),
        _limit_line("2026-09-21T17:35:57.547Z",
                    "You've hit your monthly spend limit · raise it at claude.ai/settings/usage"),
    ])
    state = {}
    usages, limits = claude.scan([tmp_path], state, L(d=13))
    assert [u.msg_id for u in usages] == ["m1"]
    assert [l.kind for l in limits] == ["session", "monthly spend"]
    assert limits[0].reset_at is not None
    assert len(state["limits"]) == 2


def test_scan_prunes_events_older_than_window(tmp_path):
    f = tmp_path / "a.jsonl"
    _write(f, [_usage_line("m1", "2026-09-01T13:00:00Z"), _usage_line("m2", "2026-09-21T13:00:00Z")])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    assert len(state["usages"]) == 1


def test_scan_tags_a_limit_with_the_files_model_family(tmp_path):
    _write(tmp_path / "a.jsonl", [
        _usage_line("m1", "2026-09-21T13:00:00Z", model="claude-fable-5-1"),
        json.dumps({
            "type": "assistant", "timestamp": "2026-09-21T17:34:57.547Z",
            "error": "rate_limit", "isApiErrorMessage": True,
            "message": {"id": "m2", "model": "<synthetic>",
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                        "content": [{"type": "text",
                                     "text": "You've hit your weekly limit · resets Sep 26, 8am"}]},
        }),
    ])
    state = {}
    _, limits = claude.scan([tmp_path], state, L(d=13))
    assert [l.family for l in limits] == ["fable"]
    assert state["limits"][0][4] == "fable"


def test_scan_limit_family_survives_between_scans(tmp_path):
    # A rate-limit line appended to a file whose usage an earlier scan already
    # consumed still carries the family the file's state remembered.
    f = tmp_path / "a.jsonl"
    _write(f, [_usage_line("m1", "2026-09-21T13:00:00Z", model="claude-fable-5-1")])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(_limit_line("2026-09-21T17:34:57.547Z",
                             "You've hit your weekly limit · resets Sep 26, 8am") + "\n")
    _, limits = claude.scan([tmp_path], state, L(d=13))
    assert [l.family for l in limits] == ["fable"]


def test_scan_limit_without_a_prior_model_is_untagged(tmp_path):
    _write(tmp_path / "a.jsonl", [
        _limit_line("2026-09-21T17:34:57.547Z",
                    "You've hit your weekly limit · resets Sep 26, 8am")])
    state = {}
    _, limits = claude.scan([tmp_path], state, L(d=13))
    assert limits[0].family is None
    assert len(state["limits"][0]) == 5 and state["limits"][0][4] is None


def test_scan_family_kind_limit_needs_no_tag(tmp_path):
    _write(tmp_path / "a.jsonl", [
        _usage_line("m1", "2026-09-21T13:00:00Z", model="claude-fable-5-1"),
        _limit_line("2026-09-21T17:34:57.547Z",
                    "You've hit your Opus limit · resets Sep 25, 3pm")])
    state = {}
    _, limits = claude.scan([tmp_path], state, L(d=13))
    assert limits[0].kind == "opus" and limits[0].family is None
    assert state["limits"][0][4] is None


# ---- blocks ----------------------------------------------------------------

def _u(h, mi=0, units=10.0, d=21):
    return claude.Usage(ts=L(d=d, h=h, mi=mi).replace(second=0, microsecond=0),
                        msg_id="", model="", units=units)


def test_blocks_floor_to_hour_five_hour_length():
    b = claude.blocks([_u(13, 20)], [])[0]
    assert b.start == L(h=13, mi=0).replace(second=0, microsecond=0)
    assert b.end == b.start + timedelta(hours=5)
    assert b.units == 10.0


def test_blocks_new_block_after_gap():
    bs = claude.blocks([_u(13), _u(14), _u(20)], [])
    assert len(bs) == 2
    assert bs[0].units == 20.0
    assert bs[1].start == L(h=20, mi=0).replace(second=0, microsecond=0)


def test_blocks_session_limit_sets_limit_and_end():
    lim = claude.Limit(ts=L(h=14, mi=30), kind="session", reset_at=L(h=15), text="t")
    bs = claude.blocks([_u(13), _u(14, mi=20), _u(14, mi=45)], [lim])
    assert len(bs) == 1
    assert bs[0].limit is lim
    assert bs[0].end == L(h=15)
    # units counted only up to the limit's ts
    assert bs[0].units == 20.0


def test_blocks_limit_without_reset_keeps_end():
    lim = claude.Limit(ts=L(h=14), kind="session", reset_at=None, text="t")
    b = claude.blocks([_u(13)], [lim])[0]
    assert b.end == L(h=18, mi=0) and b.limit is lim


# ---- capacity ---------------------------------------------------------------

def test_capacity_default_when_no_samples():
    state = {}
    assert claude.capacity(state, [], 42.0) == 42.0
    assert state["samples"] == {}


def test_capacity_median_and_no_double_count():
    state = {}
    lim1 = claude.Limit(ts=L(h=14), kind="session", reset_at=None, text="t")
    lim2 = claude.Limit(ts=L(d=22, h=14), kind="session", reset_at=None, text="t")
    b1 = claude.Block(start=L(h=13), end=L(h=18), units=100.0, limit=lim1)
    b2 = claude.Block(start=L(d=22, h=13), end=L(d=22, h=18), units=300.0, limit=lim2)
    other = claude.Block(start=L(d=23, h=13), end=L(d=23, h=18), units=999.0, limit=None)
    assert claude.capacity(state, [b1, b2, other], None) == 200.0
    # rescan of the same blocks must not add samples
    assert claude.capacity(state, [b1, b2, other], None) == 200.0
    assert len(state["samples"]) == 2


def test_capacity_keeps_newest_ten():
    state = {}
    blocks = []
    for i in range(12):
        lim = claude.Limit(ts=L(d=21, h=14) + timedelta(days=i), kind="session",
                           reset_at=None, text="t")
        blocks.append(claude.Block(start=lim.ts - timedelta(hours=1),
                                   end=lim.ts + timedelta(hours=1),
                                   units=float(i), limit=lim))
    claude.capacity(state, blocks, None)
    assert len(state["samples"]) == 10


def test_blocks_never_hang_when_a_limit_reset_precedes_the_next_usage():
    # Seen on real transcripts: blocks() looped forever when a session limit's reset time
    # fell before the first usage of the window it was matched to.
    lim = claude.Limit(ts=L(h=13, mi=5), kind="session", reset_at=L(h=13, mi=20), text="x")
    us = [claude.Usage(ts=L(h=13, mi=30), msg_id="a", model="m", units=5.0),
          claude.Usage(ts=L(h=14, mi=0), msg_id="b", model="m", units=5.0)]
    out = claude.blocks(us, [lim])
    assert len(out) == 1 and out[0].units == 10.0 and out[0].limit is None


# ---- kind classification (spec L2) -------------------------------------------

def _usage_obj(msg_id, ts, **extra):
    obj = {"type": "assistant", "timestamp": ts, "sessionId": "s1",
           "message": {"id": msg_id, "model": "claude-sonnet-4",
                       "usage": {"input_tokens": 10, "output_tokens": 2}}}
    obj.update(extra)
    return json.dumps(obj)


def _kind_of(tmp_path, rel="p/s.jsonl", **extra):
    path = tmp_path / rel
    _write(path, [_usage_obj("m1", "2026-09-21T13:00:00Z", **extra)])
    state = {}
    usages, _ = claude.scan([tmp_path], state, L(d=13))
    return usages[0], state["usages"][0]


def test_kind_interactive_by_default(tmp_path):
    u, row = _kind_of(tmp_path)
    assert u.kind == "interactive" and row["kind"] == "interactive"


def test_kind_subagent_by_filename_and_sidechain(tmp_path):
    u, _ = _kind_of(tmp_path, rel="p/agent-abc123.jsonl")
    assert u.kind == "subagent"
    u2, _ = _kind_of(tmp_path / "b", isSidechain=True)
    assert u2.kind == "subagent"


def test_kind_loop_from_cron_and_scheduled_task(tmp_path):
    u, row = _kind_of(tmp_path / "c", cron="job-1")
    assert u.kind == "loop" and row["task"] == "job-1"
    u2, row2 = _kind_of(tmp_path / "d", scheduledTaskId="task-9")
    assert u2.kind == "loop" and row2["task"] == "task-9"


def test_kind_dispatched_in_a_worktree_project(tmp_path):
    u, _ = _kind_of(tmp_path, rel="-c--github--worktrees-agentflow--x/s.jsonl")
    assert u.kind == "dispatched"


def test_kind_overseer_from_entrypoint(tmp_path):
    u, _ = _kind_of(tmp_path, entrypoint="overseer")
    assert u.kind == "overseer"


def test_kind_headless_but_untold_counts_as_dispatched(tmp_path):
    # A non-interactive entrypoint outside a worktree that does not name the
    # overseer cannot be told apart from a dispatch (spec L2).
    u, _ = _kind_of(tmp_path, entrypoint="sdk")
    assert u.kind == "dispatched"


def test_v2_rows_keep_model_session_kind_and_raw_counts(tmp_path):
    u, row = _kind_of(tmp_path)
    assert row["session_id"] == "s1" and row["model"] == "claude-sonnet-4"
    assert row["project"] == "p" and row["msg_id"] == "m1"
    assert row["input_tokens"] == 10 and row["output_tokens"] == 2
    assert row["cache_creation_input_tokens"] == 0 and row["cache_read_input_tokens"] == 0


# ---- family limit parsing ------------------------------------------------------

def test_parse_limit_family_normalised():
    lim = claude.parse_limit(
        "You've hit your Opus limit · resets Sep 25, 3pm (America/New_York)", L(d=21))
    assert lim.kind == "opus"
    assert (lim.reset_at.month, lim.reset_at.day, lim.reset_at.hour) == (9, 25, 15)


# ---- snapshot calibration pairs (spec L4) ---------------------------------------

def _snap(ts, five_hour=None, seven_day=None):
    e = {"ts": ts.isoformat()}
    if five_hour is not None:
        e["five_hour"] = five_hour
    if seven_day is not None:
        e["seven_day"] = seven_day
    return e


def _us(ts, units, model="claude-sonnet-4", **kw):
    return claude.Usage(ts=ts, msg_id="", model=model, units=units, **kw)


def test_update_pairs_snapshot_capacity_and_median():
    now = L(d=23, h=12)
    resets = int((now + timedelta(hours=2)).timestamp())
    start = now + timedelta(hours=2) - timedelta(hours=5)   # resets_at - 5h
    usages = [_us(start + timedelta(minutes=30), 50.0),
              _us(start + timedelta(hours=2), 100.0)]
    snaps = [_snap(now - timedelta(minutes=30), five_hour={"pct": 50, "resets_at": resets}),
             _snap(now, five_hour={"pct": 60, "resets_at": resets})]
    state = {}
    caps = claude.update_pairs(state, snaps, usages, [])
    # 150 units inside the window at each reading -> 300.0 and 250.0
    assert caps["five_hour"] == pytest.approx(275.0)
    assert len(state["pairs"]["five_hour"]) == 2
    # a re-scan never re-pairs a reading
    claude.update_pairs(state, snaps, usages, [])
    assert len(state["pairs"]["five_hour"]) == 2


def test_update_pairs_weekly_limit_is_a_100_percent_sample():
    lim = claude.Limit(ts=L(d=23, h=12), kind="weekly",
                       reset_at=L(d=25, h=15), text="t")
    start = lim.reset_at - timedelta(days=7)
    usages = [_us(start + timedelta(days=1), 700.0), _us(start + timedelta(days=3), 300.0)]
    caps = claude.update_pairs({}, [], usages, [lim])
    assert caps["seven_day"] == pytest.approx(1000.0)


def test_update_pairs_family_limit_counts_only_that_family():
    lim = claude.Limit(ts=L(d=23, h=12), kind="opus", reset_at=L(d=25, h=15), text="t")
    usages = [_us(lim.ts - timedelta(hours=1), 500.0, model="claude-opus-5"),
              _us(lim.ts - timedelta(hours=1), 200.0, model="claude-sonnet-4")]
    caps = claude.update_pairs({}, [], usages, [lim])
    assert caps["opus"] == pytest.approx(500.0)
    assert "seven_day" not in caps


def test_update_pairs_keeps_the_newest_30():
    now = L(d=23, h=12)
    resets = int((now + timedelta(hours=2)).timestamp())
    snaps = [_snap(now - timedelta(minutes=60 - i), five_hour={"pct": 50, "resets_at": resets})
             for i in range(35)]
    state = {}
    claude.update_pairs(state, snaps, [_us(now - timedelta(hours=1), 50.0)], [])
    assert len(state["pairs"]["five_hour"]) == 30


# ---- weekly weight fit (spec L4) -------------------------------------------------

def test_weights_fit_engages_only_at_20_deltas():
    deltas = [({"sonnet": 10.0}, 0.01)] * 19
    assert claude.weights_mod.fit(deltas) is None
    deltas = [({"sonnet": 10.0}, 0.01)] * 21
    assert claude.weights_mod.fit(deltas) is not None


def test_weights_fit_clamps_to_bounds():
    # Opus carries 1 base unit per 5% while sonnet carries 100 per 1%:
    # g_opus/g_sonnet = 500, clamped to 10; unobserved families clamp to 0.2.
    deltas = [({"opus": 1.0}, 0.05), ({"sonnet": 100.0}, 0.01)] * 11
    out = claude.weights_mod.fit(deltas)
    assert out["opus"] == 10.0
    assert out["sonnet"] == 1.0
    assert out["fable"] == 0.2 and out["haiku"] == 0.2


def test_fit_weights_persists_into_state():
    resets = int((L(d=25)).timestamp())
    snaps, usages = [], []
    base = L(d=21, h=0)
    for i in range(22):
        ts = base + timedelta(minutes=10 * i)
        snaps.append(_snap(ts, seven_day={"pct": 10 + i, "resets_at": resets}))
        usages.append(_us(ts, 10.0, input_tokens=10))
    state = {}
    fitted = claude.fit_weights(state, snaps, usages)
    assert fitted is not None and state["weights_fit"] == fitted


def test_fit_weights_ignores_window_boundaries():
    # A resets_at change between snapshots is a window roll, not a delta.
    snaps = [_snap(L(d=21, h=0) + timedelta(minutes=30 * i),
                   seven_day={"pct": 10 + i, "resets_at": 1000 + i})
             for i in range(25)]
    assert claude.fit_weights({}, snaps, []) is None


# ---- live_limits -----------------------------------------------------------------

def test_live_limits_weekly_lifted_by_later_real_usage():
    lim = claude.Limit(ts=L(d=23, h=21), kind="weekly",
                       reset_at=L(d=26, h=8), text="t")
    usage = _us(L(d=23, h=23), 10.0, model="claude-opus-5")
    assert claude.live_limits([lim], [usage]) == []


def test_live_limits_weekly_kept_without_later_usage():
    lim = claude.Limit(ts=L(d=23, h=21), kind="weekly",
                       reset_at=L(d=26, h=8), text="t")
    earlier = _us(L(d=23, h=20), 10.0, model="claude-opus-5")
    assert claude.live_limits([lim], []) == [lim]
    assert claude.live_limits([lim], [earlier]) == [lim]


def test_live_limits_synthetic_and_zero_unit_rows_never_lift():
    lim = claude.Limit(ts=L(d=23, h=21), kind="weekly",
                       reset_at=L(d=26, h=8), text="t")
    synth = _us(L(d=23, h=23), 10.0, model="<synthetic>")
    zero = _us(L(d=23, h=23), 0.0, model="claude-opus-5")
    assert claude.live_limits([lim], [synth]) == [lim]
    assert claude.live_limits([lim], [zero]) == [lim]


def test_live_limits_grace_keeps_usage_within_60s():
    lim = claude.Limit(ts=L(d=23, h=21, mi=0), kind="weekly",
                       reset_at=L(d=26, h=8), text="t")
    inside = _us(L(d=23, h=21, mi=0) + timedelta(seconds=30), 10.0)
    past = _us(L(d=23, h=21, mi=0) + timedelta(seconds=61), 10.0)
    assert claude.live_limits([lim], [inside]) == [lim]
    assert claude.live_limits([lim], [inside, past]) == []


def test_live_limits_family_kind_needs_same_family():
    lim = claude.Limit(ts=L(d=23, h=21), kind="opus",
                       reset_at=L(d=25, h=8), text="t")
    fable = _us(L(d=23, h=23), 10.0, model="claude-fable-5-1")
    opus = _us(L(d=23, h=23), 10.0, model="claude-opus-5")
    assert claude.live_limits([lim], [fable]) == [lim]
    assert claude.live_limits([lim], [fable, opus]) == []
