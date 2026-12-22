"""Death_Classifier_Policy_Directive: the classifier tables and the exited path.

Covers the directive's §3 test list: every seed signature fires on a
representative log tail, the table's first-match ordering holds, action_for()
maps each cause to its policy, a classified death never reaches `claude -p`,
an unclassified one takes today's model path byte-for-byte, and every
classified death leaves a death_events.jsonl record carrying the typed
resume fields.
"""

import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from agentflow_loop import death_classifier as dc
from agentflow_loop import death_facts
from agentflow_loop import headless as fallback
from agentflow_loop import headless_death


def trig(kind, **kw):
    base = {"id": f"20260925-100000-{kind}-abcd1234", "kind": kind, "repo": "R", "file": "Phase_1.md",
            "path": "C:/GitHub/R/docs/directives/Phase_1.md", "branch": "directive/r-phase-1",
            "sha": "abc123", "workdir": "C:/GitHub/R", "log": "-", "pid": "4242"}
    base.update(kw)
    return base


# --- classify(): one representative tail per seed signature ------------------

REFUSAL_TAIL = "...\nrejected a tool call that requires confirmation\n"
QUOTA_TAIL = "agent_stopped: quota_exhausted reached; the session ended\n"
PRECHECK_TAIL = "pre-check timed out; not a failure (uv run pytest packages/loop -q)\n"
MERGE_DENIAL_TAIL = "Refused command: Exec(git merge origin/main) needs a grant\n"
PREPUSH_TAIL = "running hooks...\npre-push hook rejected the push; tests failed\n"
CONFLICT_TAIL = "CONFLICT (content): merge conflict in x.py during rebase\n"


@pytest.mark.parametrize("tail,facts,want", [
    (REFUSAL_TAIL, {}, "refused_confirmation"),
    (QUOTA_TAIL, {}, "daily_quota"),
    (PRECHECK_TAIL, {}, "precheck_timeout"),
    (MERGE_DENIAL_TAIL, {}, "sandbox_denied_merge"),
    (PREPUSH_TAIL, {}, "prepush_hook_death"),
    # the facts-only seeds: the fact alone is the signature, whatever the log says
    ("silence, nothing useful\n", {"tracks_default_branch": True}, "stale_tracking_branch"),
    (CONFLICT_TAIL, {"stale_base": True}, "stale_base_conflict"),
    ("ran a while then stopped\n", {"uncommitted": True}, "uncommitted_at_death"),
])
def test_each_seed_signature_fires(tail, facts, want):
    assert dc.classify(tail, facts).name == want


def test_nothing_recognised_returns_none():
    assert dc.classify("the agent went quiet for no known reason\n", {}) is None
    assert dc.classify("", {}) is None


def test_the_clipped_refusal_variant_is_still_a_refusal_death():
    """2026-09-28 (mail #1073/#1074): smart-mode also prints 'rejected a tool
    call' without the 'requires confirmation' reason - the same death class."""
    tail = "setting up the worktree\nrejected a tool call\n"
    assert dc.classify(tail, {}).name == "refused_confirmation"


def test_a_rejection_the_run_survived_is_not_the_death():
    """mail #1073's cleanroom run: the rejection sat mid-log and the run worked
    ~25 minutes past it. Ending on real output is not a refusal-death - nothing
    recognises it and the model path takes it as before."""
    tail = ("rejected a tool call that requires confirmation\n"
            "uv run pytest -q\n"
            "1742 passed\n")
    assert dc.classify(tail, {}) is None


def test_rejection_and_transport_noise_after_the_refusal_do_not_disprove_it():
    """A refusal-death's real tail is a wall of rejection lines and 'sse stream
    error' noise - only real output after the last rejection disproves it."""
    tail = ("rejected a tool call\n"
            "rejected a tool call that requires confirmation\n"
            "sse stream error: error decoding response body\n\n")
    assert dc.classify(tail, {}).name == "refused_confirmation"


def test_required_facts_gate_their_signature():
    # the log words match stale_base_conflict, but the fact is false: no signature
    assert dc.classify(CONFLICT_TAIL, {}) is None
    assert dc.classify(CONFLICT_TAIL, {"stale_base": False}) is None


def test_first_match_wins_root_cause_before_consequence():
    # a refusal that also left uncommitted work is the refusal, not the WIP
    sig = dc.classify(REFUSAL_TAIL, {"uncommitted": True})
    assert sig.name == "refused_confirmation"
    # a precheck timeout on a stale-tracked branch is still the timeout
    sig = dc.classify(PRECHECK_TAIL, {"tracks_default_branch": True})
    assert sig.name == "precheck_timeout"


def test_seed_table_has_no_duplicate_names():
    names = [s.name for s in dc.SIGNATURES]
    assert len(names) == len(set(names))


# --- action_for(): each cause lands on its named policy ----------------------

@pytest.mark.parametrize("name,action,max_requeues", [
    ("refused_confirmation", "block_human", 0),
    ("daily_quota", "reroute_install", 0),
    ("precheck_timeout", "requeue", 1),
    ("sandbox_denied_merge", "block_human", 0),
    ("prepush_hook_death", "salvage_wip", 0),
    ("setup_hardlink_cap", "requeue", 1),
    ("stale_tracking_branch", "salvage_wip", 0),
    ("stale_base_conflict", "block_human", 0),
    ("uncommitted_at_death", "salvage_wip", 0),
    ("launch_failed_path", "requeue", 2),
    ("worktree_deleted_midrun", "requeue", 1),
    ("silent_exit_zero", "requeue", 1),
    ("silent_exit_norecord", "requeue", 1),
])
def test_each_seed_policy(name, action, max_requeues):
    sig = next(s for s in dc.SIGNATURES if s.name == name)
    policy = dc.action_for(sig)
    assert policy.action == action and policy.max_requeues == max_requeues


def test_only_the_four_named_actions_exist():
    allowed = {"salvage_wip", "requeue", "reroute_install", "block_human"}
    assert {p.action for p in dc.POLICIES.values()} <= allowed


def test_unmapped_signature_defaults_to_block_human():
    policy = dc.action_for(dc.Signature("brand_new_death", dc._ANY_LOG))
    assert policy.action == "block_human"


# --- setup_hardlink_cap (Dispatch_Setup_Hardening_Directive) -----------------

#: The note line the two Tuning rows sat Blocked on for ~2 days (2026-10-06):
#: the cap surfaced as `os error 1142`, which no signature then recognised.
SETUP_HARDLINK_TAIL = ("setup failed before spawn: setup command 'uv sync --frozen' "
                       "exited 1: supports. (os error 1142)\n")


def test_the_1142_blocked_note_line_classifies():
    sig = dc.classify(SETUP_HARDLINK_TAIL, {})
    assert sig.name == "setup_hardlink_cap"


def test_the_cap_classifies_under_all_three_spellings():
    assert dc.classify("[setup-hardlink] setup command 'uv sync' exited 1 (after 1 retry): x\n",
                       {}).name == "setup_hardlink_cap"
    assert dc.classify("error: failed to hardlink file from A to B\n",
                       {}).name == "setup_hardlink_cap"


def test_a_refusal_that_mentions_the_cap_is_still_the_refusal():
    """First hit wins: the signature sits after the refusal signatures, so a
    tail ending in a refusal is not relabelled a transient setup death."""
    tail = "supports. (os error 1142)\nrejected a tool call that requires confirmation\n"
    assert dc.classify(tail, {}).name == "refused_confirmation"


def test_the_hardlink_cap_requeues_once():
    """Once-only, like precheck_timeout: a second occurrence for the same
    directive spends the cap and falls to a human."""
    sig = next(s for s in dc.SIGNATURES if s.name == "setup_hardlink_cap")
    policy = dc.action_for(sig)
    assert policy.action == "requeue" and policy.max_requeues == 1


def test_an_unrelated_tail_is_still_unclassified():
    assert dc.classify("the run wandered off and died quietly\n", {}) is None


# --- silent exits, bad launch paths, deleted worktrees -------------------------
#
# Death_Silent_Exit_And_Sandbox_Needs (2026-10-10): the verbatim tails of the
# day's five unrecoverable deaths (directive §1), plus the ordering case that
# keeps a dirty worktree on its salvage.

#: Case 3's status-log line, verbatim.
LAUNCH_FAILED_TAIL = ("2026-10-10 15:15 \u00b7 dispatcher \u00b7 In progress \u2192 Blocked \u2014 "
                      "launch failed: [WinError 267] The directory name is invalid")
#: Case 4's status-log line, verbatim.
WORKTREE_GONE_TAIL = ("2026-10-10 15:41 \u00b7 devin-ide (delegated) \u00b7 In progress \u2192 "
                      "Blocked \u2014 Worktree ... was deleted mid-run ...; "
                      "branch is intact at 0f879e4ab")
#: Case 1's log end, verbatim: cut mid-sentence, exit code 0.
SILENT_TAIL = "Let me read the remainder of `r"


@pytest.mark.parametrize("tail,want", [
    (LAUNCH_FAILED_TAIL, "launch_failed_path"),
    (WORKTREE_GONE_TAIL, "worktree_deleted_midrun"),
])
def test_the_launch_and_worktree_signatures_fire_on_the_verbatim_lines(tail, want):
    assert dc.classify(tail, {}).name == want


def test_silent_exit_zero_fires_on_exit_0_and_a_cut_log():
    sig = dc.classify(SILENT_TAIL, {"exit_code_zero": True, "log_ended_midline": True})
    assert sig.name == "silent_exit_zero"


def test_silent_exit_norecord_fires_on_a_missing_record_and_a_cut_log():
    sig = dc.classify(SILENT_TAIL, {"exit_record_missing": True, "log_ended_midline": True})
    assert sig.name == "silent_exit_norecord"


def test_silent_exit_needs_its_log_fact():
    """Exit 0 alone is not a silent death - only a log cut mid-line says the
    run had more to say. A clean-ending log stays unclassified as before."""
    assert dc.classify(SILENT_TAIL, {"exit_code_zero": True}) is None
    assert dc.classify(SILENT_TAIL, {"exit_record_missing": True}) is None


def test_a_dirty_worktree_still_wins_over_a_silent_exit():
    """Case 1's real shape: exit 0, log cut mid-line AND uncommitted work.
    uncommitted_at_death precedes the silent pair, so the run's work is
    salvaged rather than requeued away."""
    sig = dc.classify(SILENT_TAIL, {"uncommitted": True, "exit_code_zero": True,
                                    "log_ended_midline": True})
    assert sig.name == "uncommitted_at_death"


def test_the_two_silent_exits_share_one_policy():
    """Signature.facts is AND-only, so the cause occupies two table entries -
    but they must resolve to the same policy object."""
    zero = next(s for s in dc.SIGNATURES if s.name == "silent_exit_zero")
    norecord = next(s for s in dc.SIGNATURES if s.name == "silent_exit_norecord")
    assert dc.action_for(zero) is dc.action_for(norecord)

# --- host_restart (Boot_Reconcile_Stale_Runs) --------------------------------

#: The marker boot_reconcile.run appends to a lost run's dispatch log.
HOST_RESTART_TAIL = ("ran a while then went quiet\n"
                     "[lost-at-boot] host restarted; run s1 pid 4321 gone "
                     "(last activity 2026-10-10T09:09:51)\n")


def test_host_restart_marker_is_classified_requeue_once():
    """A log tail ending in the boot marker is a transient death: requeue once
    (questionnaire item 2 - the Tower may flip this one table entry to
    block_human, which is why it stays a table entry)."""
    assert dc.SIGNATURES[1].name == "host_restart"          # after the refusal only
    sig = dc.classify(HOST_RESTART_TAIL, {})
    assert sig.name == "host_restart"
    policy = dc.action_for(sig)
    assert policy.action == "requeue" and policy.max_requeues == 1


def test_a_refusal_tail_still_wins_over_the_boot_marker():
    """Ordering: a run that refused and was never restarted has no marker; a
    tail ending in the marker is host_restart even with a refusal above it -
    first match on what the tail actually ends with."""
    tail = "rejected a tool call that requires confirmation\n" + HOST_RESTART_TAIL
    assert dc.classify(tail, {}).name == "host_restart"
    assert dc.classify(REFUSAL_TAIL, {}).name == "refused_confirmation"


# --- records ----------------------------------------------------------------

def test_death_record_carries_the_typed_resume_fields(tmp_path):
    path = tmp_path / "death_events.jsonl"
    for sig in dc.SIGNATURES:
        record = dc.record_death(path, repo="R", directive="D.md", signature=sig,
                                 policy=dc.action_for(sig))
        assert record["cause"] == sig.name and record["signature"] == sig.name
        assert record["action"] in {"salvage_wip", "requeue", "reroute_install", "block_human"}
        assert record["resume_hint"] and record["expected_resume"]
        assert sig.name in record["note"]
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(dc.SIGNATURES)
    assert all(json.loads(line)["directive"] == "D.md" for line in lines)


def test_death_record_merges_exit_evidence_additively(tmp_path):
    """The .exit.json fields ride the death_events line when the caller passes
    them: additive keys, the record's own fields never overwritten."""
    path = tmp_path / "death_events.jsonl"
    sig = dc.SIGNATURES[0]
    record = dc.record_death(path, repo="R", directive="D.md", signature=sig,
                             policy=dc.action_for(sig),
                             extra={"exit_code": 0xC0000017,
                                    "exited_at": "2026-09-29T02:55:31",
                                    "peak_working_set_mb": 6140,
                                    "free_ram_gb_at_death": 1.9})
    assert record["exit_code"] == 0xC0000017
    assert record["peak_working_set_mb"] == 6140
    assert record["signature"] == sig.name and record["resume_hint"]
    written = json.loads(path.read_text(encoding="utf-8").strip())
    assert written["exited_at"] == "2026-09-29T02:55:31"


def test_death_record_omits_exit_fields_when_none_are_supplied(tmp_path):
    path = tmp_path / "death_events.jsonl"
    sig = dc.SIGNATURES[0]
    record = dc.record_death(path, repo="R", directive="D.md", signature=sig,
                             policy=dc.action_for(sig))
    assert "exit_code" not in record and "exited_at" not in record


def test_classified_death_rides_the_run_exit_record(tmp_path, monkeypatch):
    """End to end: <log>.exit.json beside the dead run's log lands on the
    death_events line the classifier writes."""
    log = tmp_path / "run.log"
    log.write_text(REFUSAL_TAIL, encoding="utf-8")
    Path(f"{log}.exit.json").write_text(
        json.dumps({"pid": 4242, "exit_code": 0xC0000017,
                    "exited_at": "2026-09-29T02:55:31",
                    "peak_working_set_mb": 6140, "free_ram_gb_at_death": 1.9}),
        encoding="utf-8")
    result, raw, statuses, launched = _run_exited(tmp_path, monkeypatch, REFUSAL_TAIL)
    assert launched == []
    record = json.loads((tmp_path / "death_events.jsonl").read_text(encoding="utf-8").strip())
    assert record["signature"] == "refused_confirmation"
    assert record["exit_code"] == 0xC0000017
    assert record["free_ram_gb_at_death"] == 1.9


def test_classified_death_without_an_exit_record_records_no_exit_fields(tmp_path, monkeypatch):
    _run_exited(tmp_path, monkeypatch, REFUSAL_TAIL)
    record = json.loads((tmp_path / "death_events.jsonl").read_text(encoding="utf-8").strip())
    assert "exit_code" not in record and "exited_at" not in record


def test_unknown_record_keeps_the_inputs_for_a_human(tmp_path):
    path = tmp_path / "unknown_signatures.jsonl"
    record = dc.record_unknown(path, repo="R", directive="D.md",
                               diagnosis="wedged on a waffle", log_tail="tail text",
                               facts={"uncommitted": True})
    assert record["diagnosis"] == "wedged on a waffle"
    assert record["log_tail"] == "tail text" and record["facts"] == {"uncommitted": True}
    # an unknown is recorded, never promoted into the table
    assert all(record["diagnosis"] not in s.name for s in dc.SIGNATURES)


# --- the exited call site ----------------------------------------------------

class _StatusLog:
    """Stands in for service.set_status; `calls` collects (status, expected, kw)."""
    def __init__(self):
        self.calls = []

    def __call__(self, repo, file, status, expected, **kw):
        self.calls.append((status, expected, kw))
        return {"status": status}


def _run_exited(tmp_path, monkeypatch, tail, facts=None, model_stdout=None):
    """Run() an exited trigger with every seam patched; returns (result, raw, statuses, launched)."""
    log = tmp_path / "run.log"
    log.write_text(tail, encoding="utf-8")
    monkeypatch.setattr(headless_death, "_worktree_facts", lambda _t: dict(facts or {}))
    monkeypatch.setattr(headless_death, "_death_dir", lambda: tmp_path)
    statuses = _StatusLog()
    monkeypatch.setattr(headless_death, "_set_status", statuses)
    launched = []
    def fake_run(cmd, **kw):
        launched.append(cmd)
        return SimpleNamespace(stdout=model_stdout or "", stderr="", returncode=0)
    monkeypatch.setattr(fallback.subprocess, "run", fake_run)
    prompt = fallback.build_prompt(trig("exited", log=str(log)))
    result, raw = fallback.run("claude", prompt, tmp_path / "m.json", "sonnet", tmp_path, 60)
    return result, raw, statuses, launched


def test_classified_death_never_launches_the_model(tmp_path, monkeypatch):
    result, raw, statuses, launched = _run_exited(tmp_path, monkeypatch, REFUSAL_TAIL)
    assert launched == []                                    # zero `claude -p` calls
    assert "refused_confirmation" in result["summary"] and "blocked" in result["summary"]
    assert [c[0] for c in statuses.calls] == ["Blocked"]     # In progress -> Blocked, once
    record = json.loads((tmp_path / "death_events.jsonl").read_text(encoding="utf-8").strip())
    assert record["signature"] == "refused_confirmation" and record["action"] == "block_human"
    assert record["resume_hint"] and record["expected_resume"]
    assert not (tmp_path / "unknown_signatures.jsonl").exists()


def test_unclassified_death_runs_the_model_and_logs_the_unknown(tmp_path, monkeypatch):
    stdout = "some output\n```json\n{\"summary\": \"wedged on a waffle\"}\n```"
    result, raw, statuses, launched = _run_exited(
        tmp_path, monkeypatch, "a death nobody recognises\n", model_stdout=stdout)
    assert len(launched) == 1                                 # the model path ran
    assert result == {"summary": "wedged on a waffle"}
    assert statuses.calls == []                               # the model's own answer writes status
    record = json.loads((tmp_path / "unknown_signatures.jsonl").read_text(encoding="utf-8").strip())
    assert record["diagnosis"] == "wedged on a waffle"
    assert record["log_tail"] == "a death nobody recognises\n"
    assert not (tmp_path / "death_events.jsonl").exists()


def test_a_survived_rejection_tail_still_reaches_the_model(tmp_path, monkeypatch):
    """The false-positive guard end to end: rejection text mid-tail with real
    output after it is not a refusal-death, so the run goes to the model path
    like any unrecognised death instead of Blocked-as-refusal."""
    stdout = "wrote work\n```json\n{\"summary\": \"vanished mid-pytest\"}\n```"
    result, raw, statuses, launched = _run_exited(
        tmp_path, monkeypatch,
        "rejected a tool call that requires confirmation\n"
        "uv run pytest -q\n1742 passed\n",
        model_stdout=stdout)
    assert len(launched) == 1
    assert result == {"summary": "vanished mid-pytest"}
    assert statuses.calls == []
    assert not (tmp_path / "death_events.jsonl").exists()


def test_unclassified_prompt_is_byte_identical_to_todays(tmp_path, monkeypatch):
    _run_exited(tmp_path, monkeypatch, "unknown\n")
    task = ("The agent run for directive C:/GitHub/R/docs/directives/Phase_1.md "
            "(repo R, pid 4242) exited without reporting. Read its log "
            f"{tmp_path / 'run.log'} and the worktree state and diagnose in one line why it "
            "stopped. Set status_change to Blocked with that line.")
    prompt = fallback.build_prompt(trig("exited", log=str(tmp_path / "run.log")))
    assert str(prompt) == " ".join(f"{task} {fallback._CONTRACT}".split())


def test_requeue_lands_blocked_queued_approved_once(tmp_path, monkeypatch):
    monkeypatch.setattr(headless_death, "_requeues_used", lambda _r, _f: 0)
    result, raw, statuses, launched = _run_exited(tmp_path, monkeypatch, PRECHECK_TAIL)
    assert launched == []
    statuses_only = [c[0] for c in statuses.calls]
    assert statuses_only == ["Blocked", "Queued", "Approved"]
    assert statuses.calls[1][2]["note"].startswith("auto-retry 1/1:")
    assert statuses.calls[2][2]["note"].startswith("auto-retry 1/1:")


def test_requeue_cap_spent_blocks_instead(tmp_path, monkeypatch):
    monkeypatch.setattr(headless_death, "_requeues_used", lambda _r, _f: 1)
    result, raw, statuses, launched = _run_exited(tmp_path, monkeypatch, PRECHECK_TAIL)
    assert launched == []
    assert [c[0] for c in statuses.calls] == ["Blocked"]
    assert "cap" in statuses.calls[0][2]["note"]


def test_reroute_requeues_onto_the_sibling_install(tmp_path, monkeypatch):
    monkeypatch.setattr(headless_death, "_sibling_assignee", lambda _t: "devin-laptop")
    result, raw, statuses, launched = _run_exited(tmp_path, monkeypatch, QUOTA_TAIL)
    assert launched == []
    assert [c[0] for c in statuses.calls] == ["Blocked", "Queued", "Approved"]
    assert statuses.calls[1][2]["assigned_to"] == "devin-laptop"


def test_reroute_without_a_sibling_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(headless_death, "_sibling_assignee", lambda _t: None)
    result, raw, statuses, launched = _run_exited(tmp_path, monkeypatch, QUOTA_TAIL)
    assert launched == []
    assert [c[0] for c in statuses.calls] == ["Blocked"]


def test_salvage_wip_commits_then_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(headless_death, "_salvage", lambda _t: "deadbeef")
    result, raw, statuses, launched = _run_exited(
        tmp_path, monkeypatch, PREPUSH_TAIL)
    assert launched == []
    assert [c[0] for c in statuses.calls] == ["Blocked"]
    assert "deadbeef" in statuses.calls[0][2]["note"]
    record = json.loads((tmp_path / "death_events.jsonl").read_text(encoding="utf-8").strip())
    assert record["signature"] == "prepush_hook_death" and record["action"] == "salvage_wip"


def test_non_exited_prompts_still_go_straight_to_the_model(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(fallback.subprocess, "run",
                        lambda cmd, **kw: launched.append(cmd) or SimpleNamespace(
                            stdout="```json\n{\"summary\": \"ok\"}\n```", stderr="", returncode=0))
    result, _raw = fallback.run("claude", fallback.build_prompt(trig("review")),
                                tmp_path / "m.json", "sonnet", tmp_path, 60)
    assert launched and result == {"summary": "ok"}
    assert not (tmp_path / "death_events.jsonl").exists()
    assert not (tmp_path / "unknown_signatures.jsonl").exists()


def test_plain_str_prompts_behave_exactly_as_before(tmp_path, monkeypatch):
    # deps/audit callers that built a bare string never see the classifier seam
    monkeypatch.setattr(headless_death, "_worktree_facts",
                        lambda _t: pytest.fail("facts derived for a plain prompt"))
    launched = []
    monkeypatch.setattr(fallback.subprocess, "run",
                        lambda cmd, **kw: launched.append(cmd) or SimpleNamespace(
                            stdout="```json\n{\"summary\": \"ok\"}\n```", stderr="", returncode=0))
    result, _raw = fallback.run("claude", "a plain string prompt", tmp_path / "m.json",
                                "sonnet", tmp_path, 60)
    assert launched and result == {"summary": "ok"}


# --- the cause table's coverage gate ------------------------------------------
#
# Dead_Run_Cause_Classifier (2026-10-11): the measurable gate - the four real
# tails of section 1, the dependency's three causes, one 143 exit record, one
# 143 log line and one unmatched tail: 10/10 through from_exit + classify.

@pytest.mark.parametrize("tail,exit_record,want", [
    (REFUSAL_TAIL, None, "refused_confirmation"),
    ("setting up the worktree\nrejected a tool call\n", None, "refused_confirmation"),
    # a rejection the run worked past is not the death: real output follows it
    ("rejected a tool call that requires confirmation\n"
     "uv run pytest -q\n1742 passed\n", None, None),
    ("rejected a tool call\n"
     "rejected a tool call that requires confirmation\n"
     "sse stream error: error decoding response body\n\n", None, "refused_confirmation"),
    (LAUNCH_FAILED_TAIL, None, "launch_failed_path"),
    (WORKTREE_GONE_TAIL, None, "worktree_deleted_midrun"),
    (SILENT_TAIL, {"exit_code": 0}, "silent_exit_zero"),
    ("ran a while then stopped\n", {"exit_code": 143}, "sigterm_killed_exit"),
    ("the wrapper reported: exit code: 143 (SIGTERM).\n",
     {"exit_code": 143}, "sigterm_killed_log"),
    ("the run wandered off and died quietly.\n", {"exit_code": 1}, None),
])
def test_the_ten_row_cause_table(tail, exit_record, want):
    facts = death_facts.from_exit(exit_record, tail)
    sig = dc.classify(tail, facts)
    assert (sig.name if sig else None) == want
