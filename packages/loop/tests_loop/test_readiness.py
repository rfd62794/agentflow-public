"""Fine-tune readiness gauge: the four §7b checks over the exported
silver.jsonl / evals.jsonl fixtures only - no git, no sessions.db, no network.

READY requires all of: >= 300 session-carrying merged-after-review rows, one
directive kind (first `packages/<name>` sandbox_needs token) with >= 100, a
clean latest stage-A batch, and a > 50% skill share of the classifiable
non-resolved trials - each threshold this directive's own documented default.
"""

import json

import pytest

from agentflow_loop import model_sweep, readiness, silver


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _silver(tmp_path, rows):
    return _write(tmp_path / "evals" / "silver.jsonl", rows)


def _evals(tmp_path, rows):
    return _write(tmp_path / "evals" / "evals.jsonl", rows)


def _row(outcome="review", accepted=True, session_id="s1", cause=None,
         needs=None):
    return {"repo": "R", "directive": "D.md", "outcome": outcome,
            "accepted": accepted, "session_id": session_id, "cause": cause,
            "sandbox_needs": needs or []}


def _trial(config, resolved, ts="2026-10-03T10:00:00", refused=0, exit=0,
           task="t1", note="", minutes=10.0):
    return {"task": task, "config": config, "trial": 1, "resolved": resolved,
            "refused": refused, "exit": exit, "note": note, "minutes": minutes,
            "ts": ts, "log": ""}


STAGE_A = str(model_sweep.STAGES["A"][0]["config"])          # a literal stage-A config


def _ready_fixture(tmp_path):
    """All four checks green: 320 trajectories (kind packages/loop 310),
    a healthy latest stage-A batch whose failures are all skill-shaped."""
    rows = [_row(needs=["Exec(uv run pytest packages/loop)"]) for _ in range(310)]
    rows += [_row(needs=["Exec(uv run pytest packages/queue)"]) for _ in range(10)]
    rows += [_row(outcome="blocked", accepted=None, session_id=None,
                  cause="refused")]
    silver = _silver(tmp_path, rows)
    evals = _evals(tmp_path, [
        _trial(STAGE_A, True),
        _trial(STAGE_A, False, task="t2"),                 # unresolved = skill
        _trial(STAGE_A, False, task="t3"),
        _trial(STAGE_A, False, task="t4"),
    ])
    return silver, evals


def test_trajectory_count_needs_a_session_and_merged_after_review(tmp_path):
    """Merged-after-review without a session, and a session row that was only
    sent back, are both outside the trajectory count."""
    silver = _silver(tmp_path, [
        _row(),                                            # counts
        _row(session_id=None),                             # merged, no session
        _row(accepted=False),                              # sent back, has session
        _row(outcome="blocked", accepted=None, cause="refused",
             session_id=None),
    ])
    evals = _evals(tmp_path, [])
    r = readiness.readiness(silver, evals)
    assert r.trajectories == 1


def test_kind_bucketing_uses_the_first_packages_token(tmp_path):
    """First `packages/<name>` in sandbox_needs wins; a row with none lands in
    unclassified."""
    silver = _silver(tmp_path, [
        _row(needs=["Exec(uv run pytest packages/loop)",
                    "Read(C:/x/packages/queue)"]),
        _row(needs=["Exec(uv run pytest)"]),               # unclassified
        _row(needs=["Exec(uv run pytest packages/devin)"]),
        _row(session_id=None, needs=["Exec(uv run pytest packages/loop)"]),
    ])
    r = readiness.readiness(silver, _evals(tmp_path, []))
    # the session-less merged row is not a trajectory: loop counts once
    assert r.by_kind == {"packages/loop": 1, "packages/devin": 1,
                         readiness.UNCLASSIFIED: 1}


def test_label_mix_sums_to_the_total_row_count(tmp_path):
    """Every row lands in exactly one of accepted / died-skill / died-harness /
    unknown - nothing silently dropped."""
    rows = [
        _row(),                                                  # accepted
        _row(accepted=False, session_id=None),                   # died-skill (sent back)
        _row(outcome="blocked", accepted=None, cause="tests_failed",
             session_id=None),                                   # died-skill
        _row(outcome="killed", accepted=None, cause="other",
             session_id=None),                                   # died-skill
        _row(outcome="blocked", accepted=None, cause="refused",
             session_id=None),                                   # died-harness
        _row(outcome="killed", accepted=None, cause="process_died",
             session_id=None),                                   # died-harness
        _row(outcome="blocked", accepted=None, cause="budget",
             session_id=None),                                   # died-harness
        _row(outcome="requeued", accepted=None, session_id=None),  # unknown
        _row(outcome="review", accepted=None),                   # unknown (pending)
        _row(outcome="blocked", accepted=None, cause="mystery",
             session_id=None),                                   # unknown cause
    ]
    r = readiness.readiness(_silver(tmp_path, rows), _evals(tmp_path, []))
    assert r.label_mix == {"accepted": 1, "died-skill": 3,
                           "died-harness": 3, "unknown": 3}
    assert sum(r.label_mix.values()) == len(rows)


def test_eval_health_ok_when_latest_batch_has_only_skill_failures(tmp_path):
    """The most recent stage-A batch resolves or fails fair; an older
    infra-dead batch does not count against it."""
    silver = _silver(tmp_path, [])
    evals = _evals(tmp_path, [
        _trial(STAGE_A, False, refused=1, ts="2026-10-01T10:00:00"),  # old infra
        _trial(STAGE_A, True, ts="2026-10-03T09:00:00"),
        _trial(STAGE_A, False, ts="2026-10-03T10:00:00", task="t2"),  # unresolved
    ])
    r = readiness.readiness(silver, evals)
    assert r.eval_health is True
    assert "no harness failures" in r.eval_health_reason


def test_eval_health_fails_on_a_harness_shaped_trial(tmp_path):
    """A refused trial in the latest batch makes the run unhealthy even though
    the rest passed."""
    evals = _evals(tmp_path, [
        _trial(STAGE_A, True),
        _trial(STAGE_A, False, refused=1, task="t2",
               note="refused: Exec(git push)"),
    ])
    r = readiness.readiness(_silver(tmp_path, []), evals)
    assert r.eval_health is False
    assert "harness" in r.eval_health_reason


def test_eval_health_fails_closed_on_an_empty_evals_file(tmp_path):
    """No stage-A trials at all is UNHEALTHY with an explicit reason - never a
    vacuous pass."""
    r = readiness.readiness(_silver(tmp_path, []), _evals(tmp_path, []))
    assert r.eval_health is False
    assert r.eval_health_reason == "no stage-A run recorded yet"


def test_missing_exports_fail_their_checks_never_raise(tmp_path):
    r = readiness.readiness(tmp_path / "none.jsonl", tmp_path / "none2.jsonl")
    assert r.trajectories == 0 and r.label_mix["unknown"] == 0
    assert r.eval_health is False and r.ready is False


def test_a_corrupt_export_fails_loudly(tmp_path):
    """Past LEDGER_MALFORMED_MAX bad lines the export is corrupt, not noisy:
    the gauge raises instead of silently under-counting."""
    from agentflow_loop import eval_run
    evals = _evals(tmp_path, [_trial(STAGE_A, True)])
    with evals.open("a", encoding="utf-8") as fh:
        fh.write("not json\n" * (eval_run.LEDGER_MALFORMED_MAX + 1))
    with pytest.raises(eval_run.RunError, match="malformed"):
        readiness.readiness(_silver(tmp_path, []), evals)


def test_openrouter_free_placeholder_matches_stage_a(tmp_path):
    """The STAGES['A'] `{free}` entry resolves to aider:openrouter/<slug> at
    plan time - recorded trials match by prefix."""
    evals = _evals(tmp_path, [
        _trial("aider:openrouter/some-free-model", True),
    ])
    r = readiness.readiness(_silver(tmp_path, []), evals)
    assert r.eval_health is True


def test_all_four_checks_pass_means_ready(tmp_path):
    silver, evals = _ready_fixture(tmp_path)
    r = readiness.readiness(silver, evals)
    assert r.trajectories == 320 and r.by_kind["packages/loop"] == 310
    assert r.eval_health is True and r.skill_share == 1.0
    assert r.ready is True


def test_below_trajectory_target_not_ready(tmp_path):
    silver, evals = _ready_fixture(tmp_path)
    # rewrite silver with fewer trajectories than TRAJECTORY_TARGET
    rows = [_row()] * (readiness.TRAJECTORY_TARGET - 1)
    silver = _silver(tmp_path, rows)
    r = readiness.readiness(silver, evals)
    assert r.trajectories == readiness.TRAJECTORY_TARGET - 1
    assert r.ready is False


def test_no_kind_at_target_not_ready(tmp_path):
    """300+ trajectories spread so no kind reaches KIND_TARGET - and
    'unclassified' never fills the quota (a fine-tune targets a real kind)."""
    _s, evals = _ready_fixture(tmp_path)
    per = readiness.TRAJECTORY_TARGET // 4
    rows = [_row(needs=[f"Exec(uv run pytest packages/pkg{i})"])
            for i in range(4) for _ in range(per)]
    r = readiness.readiness(_silver(tmp_path, rows), evals)
    assert r.trajectories == readiness.TRAJECTORY_TARGET
    assert max(r.by_kind.values()) < readiness.KIND_TARGET
    assert r.ready is False
    rows = [_row()] * readiness.TRAJECTORY_TARGET            # all unclassified
    r = readiness.readiness(_silver(tmp_path, rows), evals)
    assert r.by_kind == {readiness.UNCLASSIFIED: readiness.TRAJECTORY_TARGET}
    assert r.ready is False


def test_unhealthy_eval_run_not_ready(tmp_path):
    silver, _e = _ready_fixture(tmp_path)
    evals = _evals(tmp_path, [
        _trial(STAGE_A, True),
        _trial(STAGE_A, False, refused=1, task="t2"),
    ])
    r = readiness.readiness(silver, evals)
    assert r.eval_health is False and r.ready is False


def test_skill_share_at_or_below_half_not_ready(tmp_path):
    """A batch whose failures are half skill / half harness gives 50% - the
    directive's threshold is strictly greater, so not READY."""
    silver, _e = _ready_fixture(tmp_path)
    evals = _evals(tmp_path, [
        _trial(STAGE_A, False, task="t1"),                  # unresolved: skill
        _trial(STAGE_A, False, task="t2", refused=1),       # infra: harness
    ])
    r = readiness.readiness(silver, evals)
    assert r.skill_share == 0.5 and r.ready is False


def test_no_classifiable_failures_means_no_share_not_ready(tmp_path):
    """All-resolved stage-A: nothing to score, skill_share None, READY never
    fires on absent data."""
    silver, _e = _ready_fixture(tmp_path)
    evals = _evals(tmp_path, [_trial(STAGE_A, True)])
    r = readiness.readiness(silver, evals)
    assert r.eval_health is True
    assert r.skill_share is None and r.ready is False


def test_never_calls_silver_rows(tmp_path, monkeypatch):
    """The gauge reads the exports only - a live re-derivation is never
    attempted (same contract lessons.py keeps)."""
    calls = []
    monkeypatch.setattr(silver, "rows", lambda *a, **k: calls.append("rows"))
    monkeypatch.setattr(silver, "_git", lambda *a: calls.append("git") or (1, ""))
    silver_path, evals = _ready_fixture(tmp_path)
    r = readiness.readiness(silver_path, evals)
    assert r.ready is True and calls == []
