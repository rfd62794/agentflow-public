"""The queue-side `spent:` line on Review (agent totals T6): fixture rows under tmp_path."""

import json
from datetime import datetime

from directive_queue_mcp import config, spent, store
from directive_queue_mcp import queue_block as qb
from tests_queue.conftest import run_git
from tests_queue.test_store import NOW, write_directive

LOG = ("- 2026-09-24 09:00 · robert-claude · Queued → Approved\n"
       "- 2026-09-24 09:01 · dispatcher · Approved → In progress — dispatched devin\n")


def child_block(parent):
    return ("<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
            f"| Status | In progress |\n| Assigned to | devin |\n| Parent | {parent} |\n"
            "| Depth | 1 |\n\n**Status log**\n" + LOG + "<!-- queue:end -->\n")


def fixture(repo, tmp_path):
    from agentflow_budget import lineage
    write_directive(repo, "# c\n\n" + child_block("Phase_1_Directive.md"), name="Child_Directive.md")
    slug = lineage.directive_slug(repo.name, "Phase_1_Directive.md")
    child = lineage.directive_slug(repo.name, "Child_Directive.md")
    state = tmp_path / "state" / "budget.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"v": 3, "usages": [
        {"ts": "2026-09-24T10:00:00+00:00", "msg_id": "a", "model": "m", "units": 1200,
         "session_id": "run", "source": "claude", "work_id": slug},
        {"ts": "2026-09-24T10:00:00+00:00", "msg_id": "b", "model": "m", "units": 300,
         "session_id": "run", "parent_id": "run", "source": "claude", "work_id": slug},
        {"ts": "2026-09-24T10:00:00+00:00", "msg_id": "c", "model": "m", "units": 500,
         "session_id": "kid", "source": "claude", "work_id": child},
        {"ts": "2026-09-24T10:00:00+00:00", "msg_id": "d", "model": "m", "units": 77,
         "session_id": "chat", "source": "claude", "work_id": "session:chat"}]}),
        encoding="utf-8")
    runs = tmp_path / "runs.jsonl"
    runs.write_text("".join(json.dumps(r) + "\n" for r in [
        {"repo": repo.name, "file": "Phase_1_Directive.md", "agent": "devin",
         "started": "2026-09-24T09:01:00", "log": "one"},
        {"repo": repo.name, "file": "Phase_1_Directive.md", "agent": "devin",
         "started": "2026-09-24T11:00:00", "log": "two"},                  # the retry
        {"repo": repo.name, "file": "Phase_1_Directive.md", "agent": "claude",
         "started": "2026-09-24T12:00:00", "log": "x"}]), encoding="utf-8")
    ends = {"one": datetime(2026, 9, 24, 9, 21), "two": datetime(2026, 9, 24, 11, 5)}
    return state, runs, lambda log: ends[log].astimezone() if log in ends else None


def test_the_line_covers_retries_subagents_and_child_directives(repo, tmp_path):
    state, runs, mtime = fixture(repo, tmp_path)
    line = spent.line(repo, "Phase_1_Directive.md", state_file=state, runs_file=runs,
                      log_mtime=mtime)
    assert line == "spent: claude 2.0K units est. n/a; devin 25 min est. n/a"


def test_no_budget_state_means_no_line(repo, tmp_path):
    assert spent.line(repo, "Phase_1_Directive.md", state_file=tmp_path / "none.json") is None
    assert spent.line(repo, "Phase_1_Directive.md") is None     # AGENTFLOW_CONFIG is scrubbed


def test_budget_state_file_follows_the_install_config(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "x"\nstate_dir = "~/af-state"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))   # Windows expanduser reads this, not HOME
    assert config.budget_state_file({"AGENTFLOW_CONFIG": str(cfg)}) == \
        tmp_path / "af-state" / "budget.json"
    assert config.budget_state_file({}) is None


def test_the_price_snapshot_name_matches_the_models_inventory():
    from agentflow_models import inventory
    assert inventory.SNAPSHOT_NAME == "models_catalog.json"


def test_review_writes_the_spent_line_into_its_status_log_entry(repo, tmp_path, monkeypatch):
    state, runs, mtime = fixture(repo, tmp_path)
    monkeypatch.setattr(spent, "line", lambda repo_root, name: "spent: claude 9 units est. n/a")
    path = write_directive(repo, "# P\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    st = store.update_status(path, repo, "Review", "In progress", "claude-dispatched",
                             note="done", now=NOW)
    entry = st.log[-1]
    assert "done [origin]" in entry and entry.endswith("spent: claude 9 units est. n/a")


def test_a_failing_rollup_never_blocks_review(repo, tmp_path, monkeypatch):
    import agentflow_budget.rollup as rollup
    state, runs, mtime = fixture(repo, tmp_path)
    monkeypatch.setattr(rollup, "spent_line", lambda *a: 1 / 0)
    assert spent.line(repo, "Phase_1_Directive.md", state_file=state, runs_file=runs,
                      log_mtime=mtime) is None


def test_a_recorded_cost_ledger_entry_overrides_the_log_mtime_heuristic(repo, tmp_path):
    """Per_Directive_Cost_Directive.md (2026-09-26): once a run's ending is recorded in
    costs.jsonl, the `spent:` line must use that same wall_minutes number - never
    recompute a different one from the log's mtime - so the two can't disagree."""
    state, runs, mtime = fixture(repo, tmp_path)
    costs_file = tmp_path / "costs.jsonl"
    # The "two" run (log_mtime heuristic says 5 min) has a recorded ending of 9 min instead.
    costs_file.write_text(json.dumps({
        "repo": repo.name, "file": "Phase_1_Directive.md",
        "started": "2026-09-24T11:00:00", "wall_minutes": 9.0, "outcome": "review"}) + "\n",
        encoding="utf-8")
    line = spent.line(repo, "Phase_1_Directive.md", state_file=state, runs_file=runs,
                      log_mtime=mtime, costs_file=costs_file)
    assert line == "spent: claude 2.0K units est. n/a; devin 29 min est. n/a"   # 20 + 9, not 20 + 5


def test_costs_file_defaults_to_runs_files_own_sibling(repo, tmp_path):
    """A caller that only ever passed runs_file (every caller before this directive) still
    picks up that install's real costs.jsonl automatically - it lives beside runs.jsonl."""
    state, runs, mtime = fixture(repo, tmp_path)
    (tmp_path / "costs.jsonl").write_text(json.dumps({
        "repo": repo.name, "file": "Phase_1_Directive.md",
        "started": "2026-09-24T11:00:00", "wall_minutes": 9.0, "outcome": "review"}) + "\n",
        encoding="utf-8")
    line = spent.line(repo, "Phase_1_Directive.md", state_file=state, runs_file=runs,
                      log_mtime=mtime)                              # no costs_file passed
    assert line == "spent: claude 2.0K units est. n/a; devin 29 min est. n/a"


def test_usage_section_follows_the_install_config_and_defaults_off(tmp_path):
    """[usage] genai_prices (OSS_Genai_Prices_Ledger_Directive): read from the install's
    toml; unconfigured or absent means {} - the genai-prices fill stays off."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "x"\n[usage]\ngenai_prices = true\n', encoding="utf-8")
    assert config.usage_section({"AGENTFLOW_CONFIG": str(cfg)}) == {"genai_prices": True}
    cfg.write_text('[install]\nname = "x"\n', encoding="utf-8")
    assert config.usage_section({"AGENTFLOW_CONFIG": str(cfg)}) == {}
    assert config.usage_section({}) == {}
