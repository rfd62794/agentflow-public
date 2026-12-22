"""The main_red detector (Main_Red_Fast_Lane directive, item 1): red only
from fresh sha-keyed evidence - a stored lane report or an Evidence record
for the default branch's head. Absent, stale, unreadable or unverdict-shaped
evidence is `unknown`, never red (uncertainty never files a fix)."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import config, evidence, main_red
from agentflow_loop.verify_reports import save_report

NOW = datetime(2026, 10, 17, 12, 0, 0)
SHA = "a" * 40
FRESH = (NOW - timedelta(minutes=5)).isoformat()
STALE = (NOW - timedelta(minutes=240)).isoformat()


def _report(outcome="safe", sha=SHA, when=FRESH, **extra):
    rep = {"repo": "Repo", "branch": "main", "file": "X.md", "sha": sha,
           "sha_source": "remote", "outcome": outcome,
           "safe": outcome == "safe", "line": "",
           "reasons": [] if outcome == "safe" else ["2 failed, 0 errors"],
           "conflicts": [], "counts": {},
           "new_failures": ["t_a"] if outcome == "not_safe" else [],
           "integrity": [], "tier": "full", "files_checked": 1,
           "checked_at": when}
    rep.update(extra)
    return rep


def _evidence(failed=0, skipped=0, when=FRESH, sha=SHA, branch="main",
              **suite_extra):
    return {"repo": "Repo", "branch": branch, "head": sha, "at": when,
            "suite": {"passed": 10, "failed": failed, "skipped": skipped,
                      "error": 0, **suite_extra}}


def test_absent_evidence_is_unknown_never_red():
    out = main_red.assess(None, now=NOW)
    assert out["status"] == "unknown" and out["red"] is False


def test_a_non_dict_record_is_unknown():
    assert main_red.assess("not a dict", now=NOW)["status"] == "unknown"
    assert main_red.assess({"sha": SHA}, now=NOW)["status"] == "unknown"


def test_a_fresh_safe_report_reads_green():
    out = main_red.assess(_report("safe"), now=NOW)
    assert out["status"] == "green" and out["red"] is False
    assert out["sha"] == SHA and out["source"] == "verify_report"


def test_a_fresh_not_safe_report_reads_red_with_the_failing_names():
    out = main_red.assess(_report("not_safe"), now=NOW)
    assert out["status"] == "red" and out["red"] is True
    assert out["failing"] == ["t_a"]


def test_a_not_safe_without_named_failures_keeps_its_reasons():
    out = main_red.assess(_report("not_safe", new_failures=[]), now=NOW)
    assert out["status"] == "red" and out["failing"] == ["2 failed, 0 errors"]


def test_a_died_report_is_unknown_not_red():
    out = main_red.assess(_report("died", reasons=["died: no outcome recorded"]),
                          now=NOW)
    assert out["status"] == "unknown" and out["red"] is False


def test_a_verify_error_report_is_unknown():
    out = main_red.assess(_report("verify-error"), now=NOW)
    assert out["status"] == "unknown" and out["red"] is False


def test_a_stale_report_is_unknown_but_keeps_its_since():
    out = main_red.assess(_report("not_safe", when=STALE), now=NOW)
    assert out["status"] == "unknown" and out["red"] is False
    assert out["since"] == STALE


def test_an_undatable_report_is_unknown():
    out = main_red.assess(_report("not_safe", checked_at="not a date"), now=NOW)
    assert out["status"] == "unknown" and out["red"] is False


def test_evidence_with_failures_reads_red():
    out = main_red.assess(_evidence(failed=2, failures=["t_a", "t_b"]), now=NOW)
    assert out["status"] == "red" and out["red"] is True
    assert out["failing"] == ["t_a", "t_b"] and out["source"] == "evidence"


def test_clean_evidence_reads_green():
    out = main_red.assess(_evidence(), now=NOW)
    assert out["status"] == "green" and out["red"] is False


def test_skipped_only_evidence_is_unknown_not_red():
    out = main_red.assess(_evidence(skipped=3), now=NOW)
    assert out["status"] == "unknown" and out["red"] is False


def test_timed_out_evidence_is_unknown():
    out = main_red.assess(_evidence(failed=2, timed_out=True), now=NOW)
    assert out["status"] == "unknown" and out["red"] is False


def test_record_for_reads_the_sha_keyed_stored_report(tmp_path):
    save_report(tmp_path, "Repo", "main", SHA, _report("not_safe"))
    rec = main_red.record_for(tmp_path, "Repo", "main", head_sha=SHA)
    assert rec is not None and rec["outcome"] == "not_safe"
    out = main_red.detect(tmp_path, "Repo", "main", head_sha=SHA, now=NOW)
    assert out["status"] == "red" and out["red"] is True


def test_record_for_reads_the_sha_keyed_evidence_record(tmp_path):
    ev = evidence.Evidence(repo="Repo", branch="main", head=SHA,
                           base="b" * 40, merged_tree="c" * 40,
                           suite={"passed": 8, "failed": 2, "skipped": 0,
                                  "failures": ["t_a"], "cmd": "x"},
                           lint=None, scope=["x.py"], at=FRESH, by="verify-now")
    evidence.write(tmp_path, ev)
    out = main_red.detect(tmp_path, "Repo", "main", head_sha=SHA, now=NOW)
    assert out["status"] == "red" and out["failing"] == ["t_a"]


def test_record_for_scans_the_newest_record_for_the_branch(tmp_path):
    save_report(tmp_path, "Repo", "main", SHA, _report("safe", when=STALE))
    save_report(tmp_path, "Repo", "main", "b" * 40,
                _report("not_safe", sha="b" * 40, when=FRESH))
    out = main_red.detect(tmp_path, "Repo", "main", now=NOW)
    assert out["status"] == "red" and out["sha"] == "b" * 40


def test_a_scan_picks_up_evidence_for_the_branch_only(tmp_path):
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir(parents=True)
    (ev_dir / f"Repo__{SHA[:12]}.json").write_text(json.dumps(_evidence(failed=1)),
                                                  encoding="utf-8")
    (ev_dir / f"Repo__{'d' * 12}.json").write_text(
        json.dumps(_evidence(failed=9, sha="d" * 40, branch="feature")), encoding="utf-8")
    out = main_red.detect(tmp_path, "Repo", "main", now=NOW)
    assert out["status"] == "red" and out["sha"] == SHA


def test_cfg_defaults_and_overrides_from_the_janitor_table():
    assert main_red.cfg(SimpleNamespace())["apply"] is False
    assert main_red.cfg(SimpleNamespace())["died_retries"] == 2
    s = SimpleNamespace(janitor={"main_red": {"apply": True, "died_retries": 5,
                                             "stale_after_min": 30,
                                             "cooldown_min": 10,
                                             "max_open_fixes": 2,
                                             "mail_cooldown_min": 60}})
    got = main_red.cfg(s)
    assert got == {"apply": True, "died_retries": 5, "stale_after_min": 30,
                   "cooldown_min": 10, "max_open_fixes": 2,
                   "mail_cooldown_min": 60}


def test_cfg_clamps_garbage_to_defaults():
    s = SimpleNamespace(janitor={"main_red": {"died_retries": "x",
                                             "stale_after_min": -1}})
    got = main_red.cfg(s)
    assert got["died_retries"] == 2 and got["stale_after_min"] == 0


def test_janitor_main_red_loads_via_config_load(tmp_path):
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir()
    toml = tmp_path / "agentflow.toml"
    toml.write_text(
        f"""
[install]
name = "test"
workspace = "{ws.as_posix()}"
state_dir = "{sd.as_posix()}"
[approvers]
humans = ["t"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
[janitor]
kinds = {{main_red = true}}
[janitor.main_red]
apply = false
died_retries = 3
stale_after_min = 90
""", encoding="utf-8")
    s = config.load(toml)
    got = main_red.cfg(s)
    assert got["apply"] is False and got["died_retries"] == 3
    assert got["stale_after_min"] == 90
    assert s.janitor["kinds"]["main_red"] is True


def test_detect_uses_the_janitor_tables_stale_after_min(tmp_path):
    save_report(tmp_path, "Repo", "main", SHA,
                _report("not_safe", when=(NOW - timedelta(minutes=190)).isoformat()))
    s = SimpleNamespace(janitor={"main_red": {"stale_after_min": 200}})
    out = main_red.detect(tmp_path, "Repo", "main", head_sha=SHA,
                          settings=s, now=NOW)
    assert out["status"] == "red"
    out = main_red.detect(tmp_path, "Repo", "main", head_sha=SHA, now=NOW)
    assert out["status"] == "unknown"


def test_main_red_never_reads_docs_baseline_red(tmp_path):
    # docs/baseline-red.txt is the repoman-check command-substring baseline,
    # not a main-red record - the detector must not turn it into a verdict.
    rec = main_red.record_for(tmp_path, "Repo", "main")
    assert rec is None
    assert main_red.detect(tmp_path, "Repo", "main", now=NOW)["status"] == "unknown"
