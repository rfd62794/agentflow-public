"""The shared usage ledger's file and git side (docs/USAGE_LEDGER.md)."""

import json
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_budget import usage_ledger as ul
from agentflow_loop import cli, usage_ledger_io as io

NOW = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)


def _row(**kw):
    base = {"row_id": "r1", "ts": "2026-12-06T19:00:00+00:00", "agent": "a",
            "tokens_in": 10, "tokens_out": 5, "cost_usd": 1.0, "cost_basis": "api"}
    base.update(kw)
    return base


def test_record_appends_new_and_changed_rows_only(tmp_path):
    first = io.record(tmp_path, [_row(), _row(row_id="r2")], install="lap")
    assert first == {"appended": 2, "refused": 0, "failed": 0, "unchanged": 0}
    again = io.record(tmp_path, [_row(), _row(row_id="r2", ts="2026-12-06T19:30:00+00:00",
                                              tokens_in=99), {"no": "id"}])
    assert again == {"appended": 1, "refused": 1, "failed": 0, "unchanged": 1}
    stored = io.read_rows(tmp_path)
    assert len(stored) == 3 and stored[0]["install"] == "lap" and stored[0]["v"] == 1
    assert {r["row_id"]: r["tokens_in"] for r in ul.latest_by_id(stored)} == \
        {"r1": 10, "r2": 99}


def test_record_moments_dedupes_by_moment_id(tmp_path):
    m = {"ts": "2026-12-06T19:00:00+00:00", "kind": "merge", "ref": "PR-1"}
    assert io.record_moments(tmp_path, [m, m])["appended"] == 1
    assert io.record_moments(tmp_path, [m])["unchanged"] == 1


def test_collect_reads_every_local_store(tmp_path):
    state = tmp_path / "state"
    (state / "free").mkdir(parents=True)
    (state / "dispatch_logs").mkdir()
    (state / "budget.json").write_text(json.dumps({"v": 4, "usages": [
        {"msg_id": "m1", "ts": "2026-12-06T19:00:00+00:00", "model": "claude-x",
         "session_id": "S", "kind": "dispatched", "work_id": "Fix_Thing",
         "input_tokens": 5, "output_tokens": 1}]}))
    (state / "ledger.jsonl").write_text(json.dumps(
        {"ts": "2026-12-06T19:00:00", "provider": "anthropic", "model": "claude-x",
         "agent": "reviewer", "task": "PR-1", "tokens_in": 3, "tokens_out": 1,
         "cost_usd": 0.1, "cost_basis": "subscription"}) + "\n")
    (state / "free" / "usage.jsonl").write_text(json.dumps(
        {"ts": "2026-12-06T19:00:00", "provider": "groq", "model": "g", "kind": "ask",
         "tokens_in": 1, "tokens_out": 1, "ok": True}) + "\n")
    (state / "dispatch_logs" / "costs.jsonl").write_text(json.dumps(
        {"repo": "AgentFlow", "file": "Fix_Thing_Directive.md", "agent": "claude",
         "lane": "sonnet", "started": "2026-12-06T18:00:00", "ended":
         "2026-12-06T19:10:00", "wall_minutes": 70}) + "\n")
    settings = SimpleNamespace(state_dir=state, name="lap", secrets_file=None,
                               ledger_file=state / "ledger.jsonl",
                               dispatch_logs=state / "dispatch_logs")
    out = io.collect(settings)
    assert out["errors"] == []
    assert out["sources"] == {"claude": 1, "headless": 1, "free": 1, "dispatch": 1}
    assert out["rows_appended"] == 4 and out["moments_appended"] == 2
    lanes = {r["source"]: r["lane"] for r in io.read_rows(state)}
    assert lanes["claude-transcript"] == "sonnet"       # joined from the dispatch lane
    assert io.collect(settings)["rows_appended"] == 0   # a second collect adds nothing


def _free_state(tmp_path):
    state = tmp_path / "state"
    (state / "free").mkdir(parents=True)
    (state / "free" / "usage.jsonl").write_text(json.dumps(
        {"ts": "2026-12-06T19:00:00+00:00", "provider": "groq",
         "model": "llama-3.3-70b-versatile", "kind": "ask", "tokens_in": 1000,
         "tokens_out": 1000, "ok": True}) + "\n")
    return state


_GROQ_LIST = (1000 * 0.59 + 1000 * 0.79) / 1e6   # pinned v0.3.0 groq llama-3.3-70b


def _free_settings(state, usage):
    return SimpleNamespace(state_dir=state, name="lap", secrets_file=None,
                           ledger_file=state / "ledger.jsonl",
                           dispatch_logs=state / "dispatch_logs", usage=usage)


def test_collect_leaves_free_cost_alone_when_genai_prices_is_false(tmp_path):
    state = _free_state(tmp_path)
    io.collect(_free_settings(state, {"genai_prices": False}))
    [row] = io.read_rows(state)
    assert row["cost_usd"] == 0.0 and "cost_source" not in row
    assert "list_value_usd" not in row


@pytest.mark.parametrize("usage", [None, {}, {"genai_prices": True},
                                   {"genai_prices": "true"}, {"genai_prices": 1}])
def test_collect_prices_free_rows_by_default_as_list_value_not_spend(tmp_path, usage):
    state = _free_state(tmp_path)
    assert io.collect(_free_settings(state, usage))["errors"] == []
    [row] = io.read_rows(state)
    # free tier: nothing was drawn, so spend stays $0 and the price sits in its own column
    assert row["cost_usd"] == 0.0
    assert row["list_value_usd"] == pytest.approx(_GROQ_LIST)
    assert row["cost_source"] == "genai-prices@0.3.0" and row["cost_basis"] == "free"


def _git_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(path), "config", k, v], check=True)
    return path


def test_publish_writes_a_ref_with_only_the_ledger_files_and_load_all_reads_it(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    state = tmp_path / "state"
    io.record(state, [_row(), _row(row_id="old", ts="2026-09-01T00:00:00+00:00")])
    io.record_moments(state, [{"ts": "2026-12-06T19:00:00+00:00", "kind": "merge"}])
    out = io.publish(state, "lap", repo, remote=None, now=NOW)
    assert out["ok"] and out["changed"] and out["rows"] == 1 and not out["pushed"]
    files = subprocess.run(["git", "-C", str(repo), "ls-tree", "--name-only",
                            "refs/heads/usage/lap"], capture_output=True, text=True).stdout
    assert files.split() == ["moments.jsonl", "rows.jsonl"]
    same = io.publish(state, "lap", repo, remote=None, now=NOW)
    assert same["ok"] and not same["changed"] and same["commit"] == out["commit"]
    io.record(state, [_row(row_id="r9")])
    nxt = io.publish(state, "lap", repo, remote=None, now=NOW)
    parent = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{nxt['commit']}^"],
                            capture_output=True, text=True).stdout.strip()
    assert parent == out["commit"]                       # chained on the tip
    other = tmp_path / "other-state"
    io.record(other, [_row(row_id="tower-1", install="tower")])
    rows, moments = io.load_all(other, repo, remote=None)
    assert {r["row_id"] for r in rows} == {"r1", "r9", "tower-1"}
    assert [m["kind"] for m in moments] == ["merge"]


def test_publish_refuses_a_bad_install_name(tmp_path):
    assert not io.publish(tmp_path, "../x", tmp_path, remote=None)["ok"]
    assert not io.publish(tmp_path, "", tmp_path, remote=None)["ok"]


def test_cli_record_credit_rollup_and_reconcile(tmp_path, capsys):
    state = str(tmp_path / "state")
    rows = tmp_path / "rows.jsonl"
    rows.write_text("\n".join(json.dumps(r) for r in [
        _row(row_id="duet:s", measure="cumulative", cost_basis="promo-credit",
             ts="2026-12-06T19:00:00+00:00", cost_usd=10.0, agent="duet"),
        _row(row_id="duet:s", measure="cumulative", cost_basis="promo-credit",
             ts="2026-12-06T19:50:00+00:00", cost_usd=30.0, agent="duet")]) + "\n")
    csv_file = tmp_path / "credit.csv"
    csv_file.write_text("timestamp_et,left_usd\n2026-12-06 14:30,300\n"
                        "2026-12-06 15:30,270\n")
    base = ["usage", "--state-dir", state, "--install", "duet-cloud"]
    assert cli.main([*base[:1], "record", str(rows), *base[1:]]) == 0
    assert cli.main([*base[:1], "credit", str(csv_file), *base[1:]]) == 0
    assert cli.main([*base[:1], "moment", "--kind", "merge", "--ref", "PR-7",
                     "--ts", "2026-12-06T20:00:00+00:00", *base[1:]]) == 0
    capsys.readouterr()
    assert cli.main([*base[:1], "rollup", "--by", "agent,cost_basis", "--json",
                     *base[1:]]) == 0
    [g] = json.loads(capsys.readouterr().out)
    assert g["agent"] == "duet" and g["cost_usd"] == 30.0     # newest running total
    assert cli.main([*base[:1], "reconcile", "--json", *base[1:]]) == 0
    [w] = json.loads(capsys.readouterr().out)
    assert w["used_usd"] == 30.0 and w["ledger_usd"] == 20.0
    assert [m["kind"] for m in w["moments"]] == ["merge"]
    assert cli.main([*base[:1], "rollup", "--by", "nope", *base[1:]]) == 2


def test_redacted_ids_stay_distinct(tmp_path):
    # Session ids look like tokens to the scrubber; two of them must not collapse into
    # one "[redacted]" row_id, and the raw id must not be stored.
    ids = ["duet:session_01Xq9aB7cD3eF5gH1jK2lM4n", "duet:session_01Zr8sT6uV2wY4xA9bC3dE5f"]
    rows = [{"row_id": i, "ts": "2026-12-06T19:00:00Z", "cost_usd": 1.0 + n,
             "measure": "cumulative", "cost_basis": "promo-credit"}
            for n, i in enumerate(ids)]
    first = io.record(tmp_path, rows)
    assert first["appended"] == 2
    stored = io.read_rows(tmp_path)
    assert len({r["row_id"] for r in stored}) == 2
    assert all("[redacted]" not in r["row_id"] for r in stored)
    again = io.record(tmp_path, rows)
    assert again["appended"] == 0


def test_a_shrunk_rebucket_does_not_replace_the_fuller_row(tmp_path):
    io.record(tmp_path, [_row(tokens_in=100, cost_usd=5.0)])
    out = io.record(tmp_path, [_row(tokens_in=40, cost_usd=2.0)])    # same ts, older data dropped
    assert out["appended"] == 0
    (kept,) = ul.latest_by_id(io.read_rows(tmp_path))
    assert kept["tokens_in"] == 100


def test_publish_retries_a_push_that_failed(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    state = tmp_path / "state"
    io.record(state, [_row()])
    first = io.publish(state, "lap", work, remote=None)          # committed, never pushed
    assert first["ok"] and not first["pushed"]
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(origin)], check=True)
    again = io.publish(state, "lap", work, remote="origin")
    assert again["ok"] and again["pushed"] and not again["changed"]
    shown = subprocess.run(["git", "-C", str(origin), "rev-parse", "refs/heads/usage/lap"],
                           capture_output=True, text=True)
    assert shown.stdout.strip() == first["commit"]


def test_publish_refuses_bad_install_names(tmp_path):
    for name in ("x:main", "*", "a b", "../x", ""):
        assert not io.publish(tmp_path, name, tmp_path, remote=None)["ok"]


def test_cli_rejects_a_bad_since_and_a_bad_balance(tmp_path, capsys):
    base = ["usage", "--state-dir", str(tmp_path), "--install", "lap"]
    assert cli.main([base[0], "rollup", "--since", "yesterday", *base[1:]]) == 2
    assert cli.main([base[0], "credit", "--left", "abc", *base[1:]]) == 2


def test_publish_works_with_autocrlf_and_a_stderr_warning(tmp_path):
    # Windows installs run core.autocrlf=true; git then warns on stderr, which must
    # never be taken for the blob's sha.
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "config", "core.autocrlf", "true"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "core.safecrlf", "warn"], check=True)
    state = tmp_path / "state"
    io.record(state, [_row(), _row(row_id="r2")])
    out = io.publish(state, "lap", work, remote=None)
    assert out["ok"], out
    shown = subprocess.run(["git", "-C", str(work), "show", "refs/heads/usage/lap:rows.jsonl"],
                           capture_output=True, text=True, check=True).stdout
    assert "\r" not in shown and shown.count("\n") == 2


def test_git_output_ignores_stderr_on_success(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    code, out = io._git(tmp_path, "rev-parse", "--git-dir")
    assert code == 0 and out == ".git"


def test_trim_bounds_the_files_and_keeps_them_private(tmp_path):
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=200)).isoformat()
    new = now.isoformat()
    io.record(tmp_path, [_row(row_id="old", ts=old), _row(row_id="new", ts=new)])
    path = io.rows_path(tmp_path)
    # record() trims as it writes: the 200-day-old row is already gone
    assert [r["row_id"] for r in io.read_rows(tmp_path)] == ["new"]
    assert io.trim(tmp_path, now=now) == {}          # nothing more to do
    import os
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600
    # over the byte cap: compacted at once, even when nothing is old
    for i in range(5):
        io.record(tmp_path, [_row(row_id="new", ts=new, tokens_in=100 + i)])
    io.trim(tmp_path, now=now, max_bytes=10)
    assert len(io.read_rows(tmp_path)) == 1


def test_the_registry_carries_trims_own_thresholds():
    from agentflow_loop import ledgers
    for name in (io.ROWS, io.MOMENTS):
        entry = ledgers.ledger(name)
        assert entry.retention_days == io.KEEP_DAYS + io.TRIM_SLACK_DAYS
        assert entry.max_bytes == io.MAX_BYTES
        assert entry.trimmed_by == "agentflow_loop.usage_ledger_io.trim"


def _janitor_pass(state_dir, now):
    from agentflow_loop import janitor
    ws = state_dir.parent / "ws"
    ws.mkdir(exist_ok=True)
    st = SimpleNamespace(state_dir=state_dir, workspace=ws, protected=frozenset(),
                         janitor={"enabled": True, "dry_run": False,
                                  "kinds": {"ledgers": True}})
    seams = SimpleNamespace(temp_root=lambda: state_dir.parent / "temp",
                            pid_alive=lambda pid: False, list_processes=list,
                            git=lambda repo, *a: (1, ""), repos=list,
                            is_protected=lambda r: False)
    return janitor.janitor_pass(st, now, seams=seams)


def test_the_janitor_never_quarantines_a_usage_file_trim_keeps(tmp_path):
    """Review finding: registered at 90 days, the janitor took the whole file once its
    oldest line passed 90 days, while trim() only acts past 90 + 7. Rows 92 and 1 days
    old: trim keeps both, status must not call the file overdue, the janitor leaves it."""
    from datetime import UTC, timedelta

    from agentflow_loop import ledgers
    now = datetime.now(UTC)
    state = tmp_path / "sd"
    io.record(state, [_row(row_id="old", ts=(now - timedelta(days=92)).isoformat()),
                      _row(row_id="new", ts=(now - timedelta(days=1)).isoformat())])
    assert io.trim(state, now=now) == {}
    assert sorted(r["row_id"] for r in io.read_rows(state)) == ["new", "old"]
    row = next(r for r in ledgers.status(state, now) if r["name"] == io.ROWS)
    assert row["exists"] and row["age_overdue"] is False and row["overdue"] is False
    out = _janitor_pass(state, now)
    assert io.rows_path(state).exists()
    assert not any("usage" in line for line in out["reaped"])
    assert sorted(r["row_id"] for r in io.read_rows(state)) == ["new", "old"]


def test_a_usage_file_left_unwritten_past_trims_age_is_still_never_quarantined(tmp_path):
    """No write for weeks lets the oldest line drift past trim's threshold; trim runs on
    the next write, so status reports the age as a fact but never `overdue`, and the
    janitor's whole-file move stays off it."""
    from datetime import UTC, timedelta

    from agentflow_loop import ledgers
    now = datetime.now(UTC)
    state = tmp_path / "sd"
    io.record(state, [_row(row_id="old", ts=(now - timedelta(days=60)).isoformat())])
    later = now + timedelta(days=60)                  # 120 days old by then
    row = next(r for r in ledgers.status(state, later) if r["name"] == io.ROWS)
    assert row["age_overdue"] is True and row["overdue"] is False
    assert row["trimmed_by"] == "agentflow_loop.usage_ledger_io.trim"
    _janitor_pass(state, later)
    assert [r["row_id"] for r in io.read_rows(state)] == ["old"]
    healthy, text = next(c for c in ledgers.doctor_checks(SimpleNamespace(state_dir=state),
                                                         now=later)
                         if "usage/rows" in c[1])
    assert healthy and "trim due" in text


def test_a_headless_run_is_counted_once_not_again_from_its_transcript(tmp_path):
    """Review finding: `claude -p` keeps its transcript, which budget.json reads (kind
    "dispatched"), while ledger.jsonl records the same run - collect added both. The
    ledger line now carries the run's session id and collect drops that session's
    transcript usages; other sessions are kept."""
    from agentflow_loop import ledger
    sid = "3f2a9c1e-7b4d-4e2a-9c1e-7b4d4e2a9c1e"
    envelope = {"session_id": sid, "total_cost_usd": 0.2, "modelUsage": {"claude-x": {}},
                "usage": {"input_tokens": 3, "output_tokens": 1}}
    entry = ledger.usage_from(envelope, task="PR-1", agent="reviewer")
    assert entry["session"] == sid
    assert "session" not in ledger.usage_from({**envelope, "session_id": ""}, task="t")
    state = tmp_path / "state"
    state.mkdir()
    (state / "budget.json").write_text(json.dumps({"v": 4, "usages": [
        {"msg_id": "m1", "ts": "2026-12-06T19:00:00+00:00", "model": "claude-x",
         "session_id": sid, "kind": "dispatched", "input_tokens": 3, "output_tokens": 1},
        {"msg_id": "m2", "ts": "2026-12-06T19:00:00+00:00", "model": "claude-x",
         "session_id": "other", "kind": "interactive", "input_tokens": 7,
         "output_tokens": 2}]}))
    (state / "ledger.jsonl").write_text(json.dumps(
        {"ts": "2026-12-06T19:00:00", **entry}) + "\n")
    settings = SimpleNamespace(state_dir=state, name="lap", secrets_file=None,
                               ledger_file=state / "ledger.jsonl",
                               dispatch_logs=state / "dispatch_logs")
    out = io.collect(settings)
    assert out["errors"] == [] and out["sources"]["claude"] == 1
    assert out["sources"]["headless"] == 1
    rows = io.read_rows(state)
    assert sorted((r["source"], r["session"]) for r in rows) == \
        [("claude-transcript", "other"), ("headless", sid)]
    (g,) = ul.rollup(rows, by=("install",))
    assert g["tokens_in"] == 10 and g["tokens_out"] == 3
