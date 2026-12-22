"""Death_Class_Priority_Escalation_Directive: recurring(), find_fix(),
escalate() and the tick sweep - the policy half pure, the I/O half thin.

The rule set: a signature counts only when it kills at least two distinct
directives inside the window (one row dying twice is a row problem); the fix
directive is found through FIX_HINTS (filename or title, newest creation log
stamp wins) and only Queued/Approved/Blocked rows stamp; never urgent, never
twice, never a protected repo, at most three stamps or one draft a pass.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import priority_maintenance as pm
from agentflow_loop import tick

NOW = datetime(2026, 10, 3, 12, 0)


def ev(sig, directive="A.md", repo="R", hours_ago=1, action="block_human",
       note=None):
    when = NOW - timedelta(hours=hours_ago)
    return {"at": when.isoformat(timespec="seconds"), "repo": repo,
            "directive": directive, "signature": sig, "cause": sig,
            "action": action, "note": note or f"death-classifier: {sig}"}


def d(repo, name, label, *, title=None, priority=None, log=(), mtime=None):
    return SimpleNamespace(
        repo=repo,
        path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
        queue_label=label, explicit_status=label,
        title=title or name, priority=priority,
        queue_log=tuple(log), last_modified=mtime if mtime is not None else 0.0)


class Stamps:
    """A set_priority spy: records calls, returns a clean result dict."""

    def __init__(self):
        self.calls = []

    def __call__(self, repo, file, band, expected_status=None, note=None):
        self.calls.append({"repo": repo, "file": file, "band": band,
                           "expected_status": expected_status, "note": note})
        return {"status": expected_status}


def no_draft(repo, sig, events):
    raise AssertionError("draft should not run")


# --- recurring(): the distinct-directive window rule -------------------------


def test_recurring_needs_two_distinct_directives():
    events = [ev("refused_confirmation", "A.md"),
              ev("refused_confirmation", "B.md")]
    assert pm.recurring(events, NOW) == ["refused_confirmation"]


def test_the_same_directive_twice_is_not_recurring():
    events = [ev("refused_confirmation", "A.md"),
              ev("refused_confirmation", "A.md"),
              ev("refused_confirmation", "A.md")]
    assert pm.recurring(events, NOW) == []


def test_recurring_honours_the_window_cutoff():
    events = [ev("refused_confirmation", "A.md", hours_ago=2),
              ev("refused_confirmation", "B.md", hours_ago=30)]
    assert pm.recurring(events, NOW, window_s=86400) == []


def test_recurring_ignores_untimestamped_and_escalation_rows():
    events = [ev("refused_confirmation", "A.md"),
              {"signature": "refused_confirmation", "directive": "B.md"},
              ev("refused_confirmation", "C.md",
                 action=pm.ESCALATION_ACTION)]
    assert pm.recurring(events, NOW) == []


# --- find_fix(): hints, newest wins, Done excluded ---------------------------


def test_find_fix_matches_a_hint_in_the_filename():
    fix = d("R", "Unattended_Run_Survival.md", "Queued")
    found = pm.find_fix([d("R", "Other.md", "Queued"), fix],
                        "refused_confirmation")
    assert found is fix


def test_find_fix_matches_a_hint_in_the_title():
    fix = d("R", "Phase_2.md", "Queued", title="Refusal-free dispatch runs")
    assert pm.find_fix([fix], "refused_confirmation") is fix


def test_find_fix_prefers_the_newest_candidate_by_queue_log0():
    older = d("R", "Unattended_Old.md", "Queued",
              log=("2026-09-01 09:00 · robert · none → Queued — seed",))
    newer = d("R", "Unattended_New.md", "Queued",
              log=("2026-10-01 09:00 · robert · none → Queued — seed",))
    assert pm.find_fix([older, newer], "refused_confirmation") is newer


def test_find_fix_skips_done_and_superseded():
    done = d("R", "Unattended_Run_Survival.md", "Done",
             log=("2026-09-01 09:00 · robert · none → Queued — seed",))
    gone = d("R", "Unattended_Other.md", "Superseded")
    assert pm.find_fix([done, gone], "refused_confirmation") is None


def test_find_fix_returns_none_for_a_signature_with_no_hints():
    fix = d("R", "Anything.md", "Queued")
    assert pm.find_fix([fix], "brand_new_class") is None


# --- escalate(): the stamp rules ----------------------------------------------


def test_escalate_stamps_the_fix_directive_high():
    fix = d("R", "Unattended_Run_Survival.md", "Queued")
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md")]
    stamps = Stamps()
    out = pm.escalate(events, [fix], now=NOW, set_priority=stamps, draft=no_draft)
    assert [s["file"] for s in out["stamps"]] == ["Unattended_Run_Survival.md"]
    assert out["errors"] == []
    call = stamps.calls[0]
    assert call["band"] == "high"
    assert call["expected_status"] == "Queued"
    assert "refused_confirmation" in call["note"]
    assert "2 directives" in call["note"]


def test_escalate_is_idempotent_on_an_already_high_row():
    fix = d("R", "Unattended_Run_Survival.md", "Queued", priority="high")
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md")]
    stamps = Stamps()
    out = pm.escalate(events, [fix], now=NOW, set_priority=stamps, draft=no_draft)
    assert stamps.calls == []
    assert out["stamps"] == []


def test_escalate_never_touches_an_urgent_row():
    fix = d("R", "Unattended_Run_Survival.md", "Approved", priority="urgent")
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md")]
    stamps = Stamps()
    pm.escalate(events, [fix], now=NOW, set_priority=stamps, draft=no_draft)
    assert stamps.calls == []


def test_escalate_stamps_only_queued_approved_blocked():
    for label in ("Review", "In progress", "Done", "Superseded", "Draft"):
        fix = d("R", "Unattended_Run_Survival.md", label)
        events = [ev("refused_confirmation", "A.md"),
                  ev("refused_confirmation", "B.md")]
        stamps = Stamps()
        pm.escalate(events, [fix], now=NOW, set_priority=stamps, draft=no_draft)
        assert stamps.calls == [], label


def test_escalate_skips_protected_repos():
    fix = d("ProtectedApp", "Unattended_Run_Survival.md", "Queued")
    events = [ev("refused_confirmation", "A.md", repo="R"),
              ev("refused_confirmation", "B.md", repo="R")]
    stamps = Stamps()
    out = pm.escalate(events, [fix], now=NOW, set_priority=stamps, draft=no_draft,
                      protected={"ProtectedApp", "ProtectedLists"})
    assert stamps.calls == []
    assert out["stamps"] == []


def test_escalate_caps_at_three_stamps():
    events = []
    directives = []
    for sig, fix_name in [("refused_confirmation", "Unattended.md"),
                          ("daily_quota", "Quota_Gate.md"),
                          ("prepush_hook_death", "Hook_Gate.md"),
                          ("sandbox_denied_merge", "Sandbox_Grants.md")]:
        events += [ev(sig, f"{sig}-A.md"), ev(sig, f"{sig}-B.md")]
        directives.append(d("R", fix_name, "Queued"))
    stamps = Stamps()
    out = pm.escalate(events, directives, now=NOW, set_priority=stamps,
                      draft=no_draft)
    assert len(stamps.calls) == 3
    assert len(out["stamps"]) == 3


def test_escalate_drafts_a_skeleton_when_no_fix_exists():
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md")]
    drafted = []

    def fake_draft(repo, sig, evs):
        drafted.append((repo, sig))
        return Path(f"C:/ws/{repo}/docs/directives/Auto_death-class-{sig}.md")

    out = pm.escalate(events, [], now=NOW, set_priority=Stamps(),
                      draft=fake_draft)
    assert drafted == [("R", "refused_confirmation")]
    assert out["drafts"][0]["file"] == "Auto_death-class-refused_confirmation.md"


def test_escalate_drafts_only_once_per_call():
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md"),
              ev("daily_quota", "C.md"), ev("daily_quota", "D.md")]
    drafted = []

    def fake_draft(repo, sig, evs):
        drafted.append(sig)
        return Path(f"C:/ws/{repo}/docs/directives/Auto_death-class-{sig}.md")

    pm.escalate(events, [], now=NOW, set_priority=Stamps(), draft=fake_draft)
    assert len(drafted) == 1


def test_escalate_swallows_a_failing_write():
    fix = d("R", "Unattended_Run_Survival.md", "Queued")
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md")]

    def boom(repo, file, band, expected_status=None, note=None):
        return {"error": "protected repo"}

    out = pm.escalate(events, [fix], now=NOW, set_priority=boom, draft=no_draft)
    assert out["stamps"] == []
    assert out["errors"]


# --- the I/O half: read_events, skeletal text, the sweep ----------------------


def test_read_events_skips_bad_lines_and_missing_files(tmp_path):
    log = tmp_path / "death_events.jsonl"
    log.write_text('{"signature": "x"}\nnot json\n{"at": "2026-10-03T10:00:00"}\n',
                   encoding="utf-8")
    assert len(pm.read_events(log)) == 2
    assert pm.read_events(tmp_path / "nope.jsonl") == []


def test_skeletal_directive_carries_the_required_shape():
    events = [ev("refused_confirmation", "A.md", note="first note"),
              ev("refused_confirmation", "B.md", note="second note"),
              ev("refused_confirmation", "C.md", note="third note"),
              ev("refused_confirmation", "D.md", note="fourth note")]
    text = pm.skeletal_directive("refused_confirmation", events, now=NOW)
    assert "## 1. Why this exists" in text
    assert "| Status | Draft |" in text
    assert "| Priority | high |" in text
    assert "| Policy | fix |" in text
    # the last three notes, not the oldest
    assert "second note" in text and "third note" in text and "fourth note" in text
    assert "first note" not in text
    assert "death_classifier.py" in text


def test_draft_fix_writes_the_auto_file_once(tmp_path):
    events = [ev("refused_confirmation", "A.md"), ev("refused_confirmation", "B.md")]
    path = pm.draft_fix(tmp_path, "R", "refused_confirmation", events, now=NOW)
    assert path is not None
    assert path.name == "Auto_death-class-refused_confirmation.md"
    assert pm.draft_fix(tmp_path, "R", "refused_confirmation", events) is None


def test_count_escalations_counts_only_escalation_records():
    events = [ev("refused_confirmation", "A.md"),
              ev("refused_confirmation", "B.md", action=pm.ESCALATION_ACTION),
              ev("refused_confirmation", "C.md", action=pm.ESCALATION_ACTION,
                 hours_ago=30)]
    assert pm.count_escalations(events, NOW) == 1


# --- sweep(): the tick-facing orchestration -----------------------------------


def _write_events(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                    encoding="utf-8")


def test_sweep_stamps_and_records_back_to_the_ledger(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log = log_dir / "death_events.jsonl"
    _write_events(log, [ev("refused_confirmation", "A.md"),
                        ev("refused_confirmation", "B.md")])
    fix = d("R", "Unattended_Run_Survival.md", "Queued")
    stamps = Stamps()
    settings = SimpleNamespace(dispatch_logs=log_dir, workspace=tmp_path,
                             protected=frozenset())
    deps = SimpleNamespace(set_priority=stamps)
    out = pm.sweep(settings, deps, NOW, [fix])
    assert out["stamps"] == ["R/Unattended_Run_Survival.md"]
    assert stamps.calls[0]["band"] == "high"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows[-1]["action"] == pm.ESCALATION_ACTION
    assert rows[-1]["signature"] == "refused_confirmation"


def test_sweep_returns_zeros_without_an_events_file(tmp_path):
    settings = SimpleNamespace(dispatch_logs=tmp_path / "empty",
                               workspace=tmp_path, protected=frozenset())
    out = pm.sweep(settings, SimpleNamespace(set_priority=Stamps()), NOW, [])
    assert out == {"stamps": [], "drafts": [], "errors": []}


def test_sweep_fails_soft_without_a_write_seam(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _write_events(log_dir / "death_events.jsonl",
                  [ev("refused_confirmation", "A.md"),
                   ev("refused_confirmation", "B.md")])
    settings = SimpleNamespace(dispatch_logs=log_dir, workspace=tmp_path,
                             protected=frozenset())
    out = pm.sweep(settings, SimpleNamespace(), NOW, [])
    assert out["stamps"] == []
    assert out["errors"]


# --- the tick wiring -----------------------------------------------------------


def _tick_settings(tmp_path, log_dir):
    return SimpleNamespace(
        name="test", state_dir=tmp_path / "state", log_file=tmp_path / "tick.log",
        workspace=tmp_path, dispatch_logs=log_dir, protected=frozenset(),
        focus=None, claude_cli="claude", agentflow_dir=tmp_path / ".agentflow",
        memory_mcp=False, memory_sse=None, free_models=False, model_alias={},
        auto_gaming=False, budget=None)


def test_queue_maintenance_runs_the_escalation_sweep(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _write_events(log_dir / "death_events.jsonl",
                  [ev("refused_confirmation", "A.md"),
                   ev("refused_confirmation", "B.md")])
    fix = d("R", "Unattended_Run_Survival.md", "Queued",
            mtime=NOW.timestamp() - 86400)
    stamps = Stamps()
    deps = SimpleNamespace(
        directives=lambda: [fix],
        last_runs=lambda: {}, pid_alive=lambda pid: False,
        head=lambda repo, branch: None, set_status=lambda *a, **k: {},
        redispatch=lambda *a, **k: {}, approve=lambda *a, **k: {},
        service=None, unmet=lambda repo, file: [], run_headless=lambda t: (None, ""),
        read_state=lambda repo, file: None, set_priority=stamps,
        branch_has_commits=lambda repo, branch: False,
        commit_time=lambda repo, sha: None, prefer=lambda: None,
        diagnose_run=lambda run: None)
    settings = _tick_settings(tmp_path, log_dir)
    out = tick.queue_maintenance(settings, deps, NOW, 0)
    assert out["priority_escalations"] == ["R/Unattended_Run_Survival.md"]
    assert stamps.calls[0]["band"] == "high"
