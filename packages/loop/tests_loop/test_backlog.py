"""The quality-floor finders: a failing, skipped or below-target suite becomes a
Finding from a cached measurement - a command only runs when the cache is stale.

Every seam is faked: no real subprocess runs here, and the "repos" are tmp_path
folders with canned `.coverage.json` files.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import backlog

NOW = datetime(2026, 9, 22, 10, 0)


def seams(git=(0, ""), run=(0, "")):
    calls = {"git": [], "run": []}

    def _git(root, *args):
        calls["git"].append((root, *args))
        return git

    def _run(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        return run

    return SimpleNamespace(git=_git, run=_run, calls=calls)


def repo(tmp_path, files=None):
    root = tmp_path / "R"
    root.mkdir(parents=True)
    for name, text in (files or {}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def policy(**over):
    table = {"floor": {"failed": 0, "skipped": 0},
             "coverage": {"default": 60, "R": 80},
             "measure_every_days": 7,
             "checks": {"R": {"suite": "fake suite", "coverage": "fake cov"}}}
    table.update(over)
    return backlog.Policy(repos=("R",), quality=table)


def test_load_policy_carries_the_quality_table(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("quality:\n  floor: {failed: 0, skipped: 0}\n"
                    "  coverage: {default: 60, AgentFlow: 80}\n  measure_every_days: 7\n",
                    encoding="utf-8")
    pol = backlog.load_policy(path)
    assert pol.quality["floor"] == {"failed": 0, "skipped": 0}
    assert pol.quality["coverage"]["AgentFlow"] == 80
    assert pol.quality["measure_every_days"] == 7


def test_the_quality_finders_are_registered():
    for finder in (backlog.find_failing_tests, backlog.find_skipped_tests,
                   backlog.find_coverage_gaps):
        assert finder in backlog.FINDERS


def test_a_failing_suite_is_one_failing_test_finding(tmp_path):
    root = repo(tmp_path)
    sm = seams(run=(1, "lots of output\n===== 9 passed, 2 failed in 4s =====\n"))
    found = backlog.find_failing_tests(root, "R", policy=policy(),
                                       state_dir=tmp_path / "state", seams=sm, now=NOW)
    assert len(found) == 1
    finding = found[0]
    assert (finding.kind, finding.repo, finding.key) == ("failing-test", "R", "suite")
    assert finding.title == "R: 2 failing test(s)"
    assert "9 passed, 2 failed" in finding.detail


def test_suite_errors_count_as_failures(tmp_path):
    root = repo(tmp_path)
    sm = seams(run=(2, "===== 9 passed, 1 error in 4s =====\n"))
    found = backlog.find_failing_tests(root, "R", policy=policy(),
                                       state_dir=tmp_path / "state", seams=sm, now=NOW)
    assert len(found) == 1 and found[0].title == "R: 1 failing test(s)"


def test_a_green_suite_finds_nothing(tmp_path):
    root = repo(tmp_path)
    sm = seams(run=(0, "===== 10 passed in 1s =====\n"))
    for finder in (backlog.find_failing_tests, backlog.find_skipped_tests):
        assert finder(root, "R", policy=policy(), state_dir=tmp_path / "state",
                      seams=sm, now=NOW) == []


def test_skips_are_one_skipped_test_finding(tmp_path):
    root = repo(tmp_path)
    sm = seams(run=(0, "===== 10 passed, 3 skipped in 1s =====\n"))
    found = backlog.find_skipped_tests(root, "R", policy=policy(),
                                       state_dir=tmp_path / "state", seams=sm, now=NOW)
    assert len(found) == 1
    assert (found[0].kind, found[0].key) == ("skipped-test", "skips")
    assert found[0].title == "R: 3 skipped test(s)"


def test_a_fresh_cache_means_no_suite_run_and_no_dirty_check(tmp_path):
    root, state_dir = repo(tmp_path), tmp_path / "state"
    state_dir.mkdir()
    at = (NOW - timedelta(hours=2)).isoformat(timespec="seconds")
    (state_dir / "quality.json").write_text(json.dumps(
        {"R": {"suite": {"at": at, "code": 0, "output": "10 passed, 1 skipped"}}}),
        encoding="utf-8")
    sm = seams()
    found = backlog.find_skipped_tests(root, "R", policy=policy(),
                                       state_dir=state_dir, seams=sm, now=NOW)
    assert len(found) == 1 and found[0].title == "R: 1 skipped test(s)"
    assert sm.calls["git"] == [] and sm.calls["run"] == []


def test_a_dirty_checkout_produces_no_findings(tmp_path):
    root = repo(tmp_path)
    sm = seams(git=(0, " M src/x.py\n"), run=(1, "9 failed"))
    for finder in (backlog.find_failing_tests, backlog.find_skipped_tests):
        assert finder(root, "R", policy=policy(), state_dir=tmp_path / "state",
                      seams=sm, now=NOW) == []
    assert sm.calls["run"] == []


def test_no_quality_config_means_no_findings_and_no_runs(tmp_path):
    root, sm = repo(tmp_path), seams()
    for finder in (backlog.find_failing_tests, backlog.find_skipped_tests,
                   backlog.find_coverage_gaps):
        assert finder(root, "R", policy=backlog.Policy(), state_dir=tmp_path / "state",
                      seams=sm, now=NOW) == []
    assert sm.calls["git"] == [] and sm.calls["run"] == []


def coverage_json(total, files):
    return json.dumps({"totals": {"percent_covered": total},
                       "files": {p: {"summary": {"percent_covered": pct}}
                                 for p, pct in files.items()}})


def test_coverage_below_target_names_the_least_covered_module(tmp_path):
    root = repo(tmp_path, {
        ".coverage.json": coverage_json(55.0, {"src/pkg/alpha.py": 30.0,
                                               "src/pkg/beta.py": 90.0}),
        "tests/test_alpha.py": "def test_alpha(): pass\n"})
    sm = seams(run=(0, "coverage written"))
    found = backlog.find_coverage_gaps(root, "R", policy=policy(),
                                       state_dir=tmp_path / "state", seams=sm, now=NOW)
    assert len(found) == 1
    finding = found[0]
    assert finding.kind == "coverage-below-target"
    assert finding.key == "src/pkg/alpha.py"
    assert "alpha" in finding.title and "55" in finding.title
    assert finding.paths == ("tests/test_alpha.py",)


def test_coverage_at_or_above_target_finds_nothing(tmp_path):
    for total in (80.0, 92.5):
        root = repo(tmp_path / str(total), {
            ".coverage.json": coverage_json(total, {"src/a.py": 30.0})})
        sm = seams()
        assert backlog.find_coverage_gaps(root, "R", policy=policy(),
                                          state_dir=tmp_path / "state" / str(total),
                                          seams=sm, now=NOW) == []


def test_coverage_is_measured_at_most_every_measure_every_days(tmp_path):
    root = repo(tmp_path, {".coverage.json": coverage_json(90.0, {"src/a.py": 90.0})})
    state_dir, sm = tmp_path / "state", seams()
    backlog.find_coverage_gaps(root, "R", policy=policy(), state_dir=state_dir,
                               seams=sm, now=NOW)
    backlog.find_coverage_gaps(root, "R", policy=policy(), state_dir=state_dir,
                               seams=sm, now=NOW + timedelta(days=3))
    assert len(sm.calls["run"]) == 1                     # within 7 days: cached
    backlog.find_coverage_gaps(root, "R", policy=policy(), state_dir=state_dir,
                               seams=sm, now=NOW + timedelta(days=8))
    assert len(sm.calls["run"]) == 2                     # stale: remeasured


def test_a_missing_coverage_report_finds_nothing(tmp_path):
    root = repo(tmp_path)                                # no .coverage.json
    sm = seams(run=(0, "the command wrote nothing"))
    assert backlog.find_coverage_gaps(root, "R", policy=policy(),
                                      state_dir=tmp_path / "state", seams=sm,
                                      now=NOW) == []


def test_the_quality_finders_never_raise(tmp_path):
    root = repo(tmp_path, {".coverage.json": "not json"})
    pol = policy()
    for finder in (backlog.find_failing_tests, backlog.find_skipped_tests,
                   backlog.find_coverage_gaps):
        assert finder(root, "R", policy=pol, state_dir=tmp_path / "state",
                      seams=seams(run=(0, "unparseable")), now=NOW) == []


# --- roadmap drafting (merged from main) ---

from pathlib import Path

from agentflow_loop import backlog, directive_text


# --- find_missing_roadmap -------------------------------------------------------


def test_a_repo_without_a_roadmap_yields_one_finding(tmp_path):
    root = tmp_path / "Repo"
    root.mkdir()
    findings = backlog.find_missing_roadmap(root, "Repo")
    assert len(findings) == 1
    f = findings[0]
    assert (f.kind, f.repo, f.key) == ("missing-roadmap", "Repo", "roadmap")
    assert f.title == "Repo has no roadmap"
    # DIRECTION.md is missing too, so the same run is asked to draft both.
    assert f.paths == ("docs/ROADMAP.md", "docs/DIRECTION.md")


def test_direction_is_not_in_paths_when_it_already_exists(tmp_path):
    root = tmp_path / "Repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "DIRECTION.md").write_text("# Direction\n", encoding="utf-8")
    findings = backlog.find_missing_roadmap(root, "Repo")
    assert [f.paths for f in findings] == [("docs/ROADMAP.md",)]


VALID_ROADMAP_MD = """# Roadmap

Prose for people.

```yaml roadmap
status: draft
approved: ""
milestones:
  - id: M1
    title: The one milestone
    status: active
    exit:
      - test: "uv run pytest -q"
    steps:
      - id: M1.1
        title: Do it
        kind: fix
        status: pending
        directive: ""
        detail: ""
```
"""


def test_a_repo_with_a_roadmap_yields_nothing(tmp_path):
    root = tmp_path / "Repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "ROADMAP.md").write_text(VALID_ROADMAP_MD, encoding="utf-8")
    assert backlog.find_missing_roadmap(root, "Repo") == []


def test_a_prose_only_roadmap_still_counts_as_missing(tmp_path):
    # The file exists but has no `yaml roadmap` block: nothing for the swarm to
    # propel against. The finding tells the drafter to keep the prose.
    root = tmp_path / "Repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "ROADMAP.md").write_text("# Roadmap\n\nProse only.\n",
                                             encoding="utf-8")
    findings = backlog.find_missing_roadmap(root, "Repo")
    assert len(findings) == 1
    f = findings[0]
    assert (f.kind, f.repo, f.key) == ("missing-roadmap", "Repo", "roadmap")
    assert f.title == "Repo has a prose roadmap with no roadmap block"
    assert "keep the prose" in f.detail
    assert f.paths == ("docs/ROADMAP.md", "docs/DIRECTION.md")


def test_a_roadmap_with_an_invalid_block_still_counts_as_missing(tmp_path):
    root = tmp_path / "Repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "ROADMAP.md").write_text(
        "# Roadmap\n\n```yaml roadmap\nstatus: bogus\nmilestones: []\n```\n",
        encoding="utf-8")
    findings = backlog.find_missing_roadmap(root, "Repo")
    assert [f.title for f in findings] == ["Repo has a prose roadmap with no roadmap block"]


def test_the_finder_never_raises_on_an_unreadable_folder(tmp_path, monkeypatch):
    # Path.exists() propagates PermissionError; a finder that throws takes the whole
    # heartbeat down, so an unreadable docs dir must come back as "no finding".
    root = tmp_path / "Repo"
    root.mkdir()

    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "exists", denied)
    assert backlog.find_missing_roadmap(root, "Repo") == []


def test_the_finder_is_registered():
    assert backlog.find_missing_roadmap in backlog.FINDERS


# --- the missing-roadmap directive text ------------------------------------------


def _roadmap_directive():
    finding = backlog.Finding("missing-roadmap", "Repo", "roadmap", "Repo has no roadmap",
                              ("docs/ROADMAP.md", "docs/DIRECTION.md"))
    return directive_text.build(finding, {"why": "every repo gets a roadmap", "max_files": 2})


def test_the_directive_pastes_the_roadmap_format_verbatim():
    text = _roadmap_directive()
    assert "```yaml roadmap" in text
    assert "status: draft            # draft | approved" in text
    assert 'approved: ""             # "2026-09-22 Robert" once approved' in text
    assert "kind: refactor   # tests | docs | refactor | fix | feature | design" in text
    # the flow-mapping braces in the spec's grep example survive .format()
    assert 'grep: {path: "data/arcade.json", pattern: "\\"exit\\""}' in text


def test_the_directive_carries_the_four_instructions():
    text = _roadmap_directive()
    # 1. read only the repo's own evidence
    assert "git log --oneline -40" in text and "docs/directives/" in text
    # 2. the DIRECTION.md sections
    for section in ("Purpose", "Current state", "Next steps", "Definition of done",
                    "Do not", "Sources of truth"):
        assert section in text
    # 3. the roadmap shape
    assert "status: draft" in text and "no invented features" in text
    # 4. change nothing else, commit the two files
    assert "Change nothing else" in text


def test_the_directive_carries_the_verification_line():
    text = _roadmap_directive()
    assert "git status --porcelain" in text
    assert "docs/DIRECTION.md" in text and "docs/ROADMAP.md" in text
    assert "yaml roadmap" in text                          # pasted into the report
    assert "<!-- check: git status --porcelain -->" in text


def test_the_directive_says_keep_the_prose_and_shows_the_new_keys():
    text = _roadmap_directive()
    low = text.lower()
    assert "keep" in low and "prose" in low                # an existing ROADMAP.md keeps its prose
    assert "never delete" in low
    # the example block carries the depth keys the drafter must fill in
    for key in ("reviewed:", "replan_after_days:", "stop_if:",
                "size:", "value:", "needs:", "accept:"):
        assert key in text
    assert "one agent run" in low                          # the S/M/L sizing rule


def test_the_directive_names_the_repo_suite_command_for_test_entries():
    finding = backlog.Finding("missing-roadmap", "Repo", "roadmap", "Repo has no roadmap",
                              ("docs/ROADMAP.md",))
    text = directive_text.build(finding, {"why": "w", "max_files": 2},
                                suite="uv run pytest -q")
    assert "uv run pytest -q" in text


# --- backlog sweep ------------------------------------------------------------


def _write_queue_block(path, status, policy="missing-roadmap"):
    from directive_queue_mcp import queue_block as qb
    path.write_text("# Old directive\n\n" + qb.render(
        qb.QueueState(status=status, assigned_to="devin", policy=policy,
                      log=("2026-09-22 10:00 · backlog-policy · none → Queued",))) + "\n",
                    encoding="utf-8")


def _sweep_policy(*repos):
    return backlog.Policy(repos=repos, authorised=(
        {"kind": "missing-roadmap", "repos": list(repos), "max_files": 2,
         "why": "every repo gets a roadmap"},))


def test_sweep_dry_run_lists_findings_and_writes_nothing(tmp_path):
    ws = tmp_path / "ws"
    (ws / "A").mkdir(parents=True)
    (ws / "B" / "docs").mkdir(parents=True)
    (ws / "B" / "docs" / "ROADMAP.md").write_text(VALID_ROADMAP_MD, encoding="utf-8")
    out = backlog.sweep(ws, _sweep_policy("A", "B"), "missing-roadmap", NOW, dry_run=True)
    assert out["found"] == 1
    assert out["written"] == ["A/Auto_missing-roadmap-roadmap.md"]
    assert not (ws / "A" / "docs").exists()                # dry run created nothing


def test_sweep_writes_queued_directives_for_every_finding(tmp_path):
    ws = tmp_path / "ws"
    (ws / "A").mkdir(parents=True)
    (ws / "B").mkdir(parents=True)
    out = backlog.sweep(ws, _sweep_policy("A", "B"), "missing-roadmap", NOW)
    # one per repo, no daily cap, no priority ordering
    assert sorted(out["written"]) == ["A/Auto_missing-roadmap-roadmap.md",
                                      "B/Auto_missing-roadmap-roadmap.md"]
    text = (ws / "A" / "docs" / "directives"
            / "Auto_missing-roadmap-roadmap.md").read_text(encoding="utf-8")
    assert "| Status | Queued |" in text                   # Queued, never Approved
    assert "| Policy | missing-roadmap |" in text
    assert "backlog-policy" in text


def test_sweep_skips_a_repo_with_an_open_directive_of_that_kind(tmp_path):
    ws = tmp_path / "ws"
    (ws / "A" / "docs" / "directives").mkdir(parents=True)
    (ws / "B").mkdir(parents=True)
    existing = ws / "A" / "docs" / "directives" / "Auto_missing-roadmap-roadmap.md"
    _write_queue_block(existing, "Queued")
    out = backlog.sweep(ws, _sweep_policy("A", "B"), "missing-roadmap", NOW)
    assert out["written"] == ["B/Auto_missing-roadmap-roadmap.md"]
    assert any(s.startswith("A") for s in out["skipped"])
    assert existing.read_text(encoding="utf-8").startswith("# Old directive")


def test_sweep_ignores_a_closed_directive_of_that_kind(tmp_path):
    ws = tmp_path / "ws"
    (ws / "A" / "docs" / "directives").mkdir(parents=True)
    done = ws / "A" / "docs" / "directives" / "Auto_missing-roadmap-roadmap.md"
    _write_queue_block(done, "Done")
    out = backlog.sweep(ws, _sweep_policy("A"), "missing-roadmap", NOW)
    # a Done directive is not open, but its file is still the dedup store - the
    # sweep must not rewrite it and must not claim to have written it
    assert out["written"] == [] and out["skipped"]


def test_sweep_rejects_an_unknown_kind(tmp_path):
    out = backlog.sweep(tmp_path, _sweep_policy("A"), "bogus-kind", NOW)
    assert "error" in out


# --- generated directives verify with the repo's own suite command ----------------


def _big_module(name):
    return "".join(f"def {name}_{i}():\n    return {i}\n\n" for i in range(30))


def test_an_untested_module_directive_verifies_with_the_policy_suite(tmp_path):
    """untested-module was the one test-writing kind that never got the policy's
    suite command - it fell back to a bare `python -m pytest` in repos where that
    interpreter does not exist. Every kind that writes tests names the declared
    command now."""
    root = repo(tmp_path, {
        "src/alpha.py": _big_module("alpha"),
        "src/beta.py": _big_module("beta"),
        "tests/test_alpha.py": "def test_alpha():\n    assert True  # alpha\n",
        "docs/ROADMAP.md": "# Roadmap\n",
    })
    pol = backlog.Policy(
        repos=("R",),
        authorised=({"kind": "untested-module", "repos": ("R",), "max_files": 2,
                     "why": "untested modules are cheap wins"},),
        quality={"checks": {"R": {"suite": "uv run pytest -q"}}})
    sm = seams(run=(0, "===== 10 passed in 1s =====\n"))
    out = backlog.generate(tmp_path, pol, backlog.BacklogState(), NOW,
                           approve=lambda repo, name: {},
                           state_dir=tmp_path / "state", seams=sm)
    assert out["dispatched"] == "R/Auto_untested-module-src-beta-py.md"
    text = (root / "docs" / "directives" / "Auto_untested-module-src-beta-py.md").read_text(
        encoding="utf-8")
    assert "<!-- check: uv run pytest -q -->" in text
    assert "uv run pytest -q" in text


def test_sweep_is_scoped_by_the_kinds_own_repo_list(tmp_path):
    """The policy's repo list is wider than a kind's: `missing-roadmap` leaves out
    repos being archived. A sweep over policy.repos wrote directives into two of
    them on 2026-09-22; the kind's `repos` is the authority."""
    ws = tmp_path / "ws"
    for name in ("A", "B"):
        (ws / name).mkdir(parents=True)
    policy = backlog.Policy(repos=("A", "B"), authorised=(
        {"kind": "missing-roadmap", "repos": ["A"], "max_files": 2, "why": "w"},))
    out = backlog.sweep(ws, policy, "missing-roadmap", NOW)
    assert out["written"] == ["A/Auto_missing-roadmap-roadmap.md"]
    assert not (ws / "B" / "docs").exists()


# --- find_missing_direction -----------------------------------------------------

from agentflow_board import direction

DIRECTION_FULL = """version: 1
answered: "2026-09-22 robert"
purpose: "A studio that ships small playable games."
done_when:
  - "Every published game has a way back to the arcade."
do_not:
  - "Never publish a build Robert has not seen."
audience: players
hours_per_week: "1-3"
stakes: medium
"""

DIRECTION_PARTIAL = """version: 1
answered: "2026-09-22 robert"
purpose: "A studio that ships small playable games."
stakes: low
"""

DIRECTION_ALL_SKIPPED = """version: 1
answered: "2026-09-22 robert"
purpose: ""
done_when: []
do_not: []
audience: ""
hours_per_week: ""
stakes: ""
"""


def _direction_repo(tmp_path, block=None):
    root = tmp_path / "Repo"
    if block is not None:
        (root / "docs").mkdir(parents=True)
        (root / "docs" / "DIRECTION.md").write_text(
            f"# Direction\n\n```yaml direction\n{block}```\n", encoding="utf-8")
    else:
        root.mkdir()
    return root


def test_a_repo_with_no_direction_file_is_one_finding(tmp_path):
    root = _direction_repo(tmp_path)
    findings = backlog.find_missing_direction(root, "Repo")
    assert len(findings) == 1
    f = findings[0]
    assert (f.kind, f.repo, f.key) == ("missing-direction", "Repo", "direction")
    assert f.title == "Repo: 0 of 6 direction questions answered"
    assert f.paths == ("docs/DIRECTION.md",)


def test_a_prose_only_direction_file_is_zero_of_six(tmp_path):
    root = tmp_path / "Repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "DIRECTION.md").write_text("# Direction\n\nProse only.\n",
                                              encoding="utf-8")
    findings = backlog.find_missing_direction(root, "Repo")
    assert [f.title for f in findings] == ["Repo: 0 of 6 direction questions answered"]


def test_a_partial_direction_block_names_the_answered_count(tmp_path):
    # purpose + stakes answered; four remain
    root = _direction_repo(tmp_path, DIRECTION_PARTIAL)
    findings = backlog.find_missing_direction(root, "Repo")
    assert [f.title for f in findings] == ["Repo: 2 of 6 direction questions answered"]


def test_a_fully_answered_direction_finds_nothing(tmp_path):
    root = _direction_repo(tmp_path, DIRECTION_FULL)
    assert backlog.find_missing_direction(root, "Repo") == []


def test_a_fully_skipped_interview_finds_nothing(tmp_path):
    """Six skip answers leave every field empty but stamp `answered` - that stamp
    is the only record that the human declined, so the swarm stops asking."""
    root = _direction_repo(tmp_path, DIRECTION_ALL_SKIPPED)
    assert backlog.find_missing_direction(root, "Repo") == []


def test_an_invalid_direction_block_still_reports(tmp_path):
    root = _direction_repo(tmp_path, "version: 2\npurpose: x\n")
    findings = backlog.find_missing_direction(root, "Repo")
    assert [f.title for f in findings] == ["Repo: 0 of 6 direction questions answered"]


def test_the_direction_finder_never_raises(tmp_path, monkeypatch):
    # Path.is_file() propagates PermissionError; a finder that throws takes the
    # whole heartbeat down, so an unreadable root comes back as "no finding".
    root = _direction_repo(tmp_path)

    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "is_file", denied)
    assert backlog.find_missing_direction(root, "Repo") == []


def test_the_direction_finder_is_registered():
    assert backlog.find_missing_direction in backlog.FINDERS


# --- a missing-direction directive is Robert's, never the policy actor's ---------


def test_a_missing_direction_directive_is_queued_for_robert_and_unapprovable(tmp_path):
    """The question sheet asks Robert, so the generated file is Queued with
    `Assigned to: robert` and carries no `| Policy |` row - the one row that lets
    backlog-policy approve a Queued directive without a human."""
    from directive_queue_mcp import queue_block as qb
    ws = tmp_path / "ws"
    (ws / "R").mkdir(parents=True)
    pol = backlog.Policy(repos=("R",), authorised=(
        {"kind": "missing-direction", "repos": ("R",), "max_files": 2,
         "why": "the questionnaire is the default entry point"},))
    out = backlog.generate(ws, pol, backlog.BacklogState(), NOW,
                           approve=lambda repo, name: {
                               "error": "Queued -> Approved is Robert's call"})
    path = ws / "R" / "docs" / "directives" / "Auto_missing-direction-direction.md"
    assert path.is_file()
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert state.status == "Queued" and state.assigned_to == "robert"
    assert state.policy is None                            # no row: no policy approval
    assert out["dispatched"] is None and "approve failed" in out["skipped"]


def test_the_policy_actor_cannot_approve_a_missing_direction_directive(tmp_path):
    """Even if something calls the queue's approve on it, Queued -> Approved by
    backlog-policy is a human-only edge without a `| Policy |` row."""
    import pytest
    from directive_queue_mcp import queue_block as qb
    ws = tmp_path / "ws"
    (ws / "R").mkdir(parents=True)
    finding = backlog.Finding("missing-direction", "R", "direction",
                              "R: 0 of 6 direction questions answered",
                              ("docs/DIRECTION.md",))
    path = backlog.write_directive(ws, finding, {"why": "w"}, NOW)
    text = path.read_text(encoding="utf-8")
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Approved", qb.POLICY_ACTOR, "2026-09-22 12:00")


# --- an open Auto_missing-direction row suppresses the re-file -------------------
#
# Dedupe was by the one generated filename; a row filed under any other
# `Auto_missing-direction*.md` name is the same open interview and must also
# hold the finding. A Done row is history and does not count.


def _direction_finding():
    return backlog.Finding("missing-direction", "R", "direction",
                           "R: 2 of 6 direction questions answered",
                           ("docs/DIRECTION.md",))


def test_an_open_row_under_another_name_suppresses_the_refiling(tmp_path):
    ws = tmp_path / "ws"
    (ws / "R" / "docs" / "directives").mkdir(parents=True)
    _write_queue_block(ws / "R" / "docs" / "directives"
                       / "Auto_missing-direction-extra.md", "Approved", None)
    assert backlog.already_handled(ws, _direction_finding()) is True


def test_a_done_row_under_another_name_does_not_suppress(tmp_path):
    ws = tmp_path / "ws"
    (ws / "R" / "docs" / "directives").mkdir(parents=True)
    _write_queue_block(ws / "R" / "docs" / "directives"
                       / "Auto_missing-direction-extra.md", "Done", None)
    assert backlog.already_handled(ws, _direction_finding()) is False


def test_the_question_directive_carries_verification_and_report():
    """Pins the sections the lint counts: without `## Report` the generated row
    trips [section-missing] the moment it is written."""
    text = directive_text.build(_direction_finding(), {"why": "w"})
    assert "## 3. Verification" in text
    assert "agentflow direction show" in text
    assert "unanswered: none - all six answered" in text
    assert "## Report" in text


# --- dispatch lanes: `lane: cheap` on an authorised entry -----------------------


def test_load_policy_carries_the_lane_field(tmp_path):
    """`lane` is a plain key on the entry - strong (default) or cheap - and the
    authorised list passes through untouched so the dispatcher can read it."""
    path = tmp_path / "policy.yaml"
    path.write_text("authorised:\n"
                    "  - kind: untested-module\n    repos: [R]\n    max_files: 2\n"
                    "    lane: cheap\n"
                    "  - kind: todo-marker\n    repos: [R]\n    max_files: 3\n",
                    encoding="utf-8")
    pol = backlog.load_policy(path)
    assert pol.authorised[0]["lane"] == "cheap"
    assert "lane" not in pol.authorised[1]            # absent means strong


def test_load_policy_warns_on_a_cheap_entry_without_max_files(tmp_path):
    """A cheap entry with no bound authorises an unbounded task on the smallest
    model - warn, don't refuse (the entry still works)."""
    path = tmp_path / "policy.yaml"
    path.write_text("authorised:\n  - kind: untested-module\n    repos: [R]\n    lane: cheap\n",
                    encoding="utf-8")
    pol = backlog.load_policy(path)
    assert len(pol.warnings) == 1
    assert "untested-module" in pol.warnings[0] and "max_files" in pol.warnings[0]


def test_load_policy_does_not_warn_on_bounded_or_strong_entries(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("authorised:\n"
                    "  - kind: untested-module\n    repos: [R]\n    max_files: 2\n"
                    "    lane: cheap\n"
                    "  - kind: todo-marker\n    repos: [R]\n    lane: cheap\n    max_files: 3\n"
                    "  - kind: missing-readme\n    repos: [R]\n",
                    encoding="utf-8")
    assert backlog.load_policy(path).warnings == ()


# --- fail closed, but loud: Policy.load_error (Boundary_Schemas_1) -------------


def test_load_policy_fails_closed_but_loud_on_a_missing_file(tmp_path):
    """The 2026-09-27 incident shape: an unreadable file still yields the empty
    authorises-nothing Policy - but the reason is no longer silent."""
    pol = backlog.load_policy(tmp_path / "nope.yaml")
    assert pol.authorised == () and pol.repos == () and pol.subtask == ()
    assert pol.load_error is not None and "unreadable" in pol.load_error


def test_load_policy_fails_closed_but_loud_on_malformed_yaml(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("subtask: [unclosed\n", encoding="utf-8")
    pol = backlog.load_policy(path)
    assert pol.authorised == ()
    assert pol.load_error is not None and "unreadable" in pol.load_error


def test_load_policy_fails_closed_but_loud_on_a_schema_error(tmp_path):
    """A file that parses but does not fit the model names the offending field -
    the empty Policy it returns is the same safe one as before."""
    path = tmp_path / "policy.yaml"
    path.write_text("budget:\n  max_auto_dispatch_per_day: many\n", encoding="utf-8")
    pol = backlog.load_policy(path)
    assert pol.authorised == ()
    assert pol.load_error is not None
    assert "budget.max_auto_dispatch_per_day" in pol.load_error


def test_a_valid_policy_carries_no_load_error(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("repos: [R]\nauthorised: []\n", encoding="utf-8")
    assert backlog.load_policy(path).load_error is None


def test_doctor_surfaces_a_policy_load_error(tmp_path):
    """policy_checks is the loud half of fail-closed: the same load_policy
    result, rendered for `agentflow doctor` like config_warnings is."""
    from agentflow_loop import doctor
    st = SimpleNamespace(backlog_policy=tmp_path / "policy.yaml")
    out = doctor.policy_checks(st)
    assert out[0][0] is False and out[0][1].startswith("policy: policy unreadable:")
    st.backlog_policy.write_text("repos: [R]\nauthorised: []\n", encoding="utf-8")
    assert doctor.policy_checks(st) == [(True, "policy: valid")]


def test_doctor_surfaces_policy_warnings(tmp_path):
    """A cheap entry with no bound is a policy warning row in doctor, not a
    silent line only the tick's log ever saw."""
    from agentflow_loop import doctor
    path = tmp_path / "policy.yaml"
    path.write_text("authorised:\n  - kind: x\n    repos: [R]\n    lane: cheap\n",
                    encoding="utf-8")
    st = SimpleNamespace(backlog_policy=path)
    out = doctor.policy_checks(st)
    assert out[0] == (True, "policy: valid")
    assert out[1][0] is True and "lane: cheap" in out[1][1] and "max_files" in out[1][1]


def test_generate_surfaces_policy_warnings_to_the_log(tmp_path):
    logs = []
    pol = backlog.Policy(
        repos=("R",), warnings=("authorised entry for 'x' is lane: cheap but has no max_files",))
    backlog.generate(tmp_path, pol, backlog.BacklogState(), NOW,
                     approve=lambda repo, name: {}, log=logs.append)
    assert logs == ["backlog: policy: authorised entry for 'x' is lane: cheap but has no max_files"]


def test_a_cheap_entry_stamps_the_lane_in_the_queue_log(tmp_path):
    """The directive text itself names the lane: the queue block's generation
    line records `lane=cheap`, so the audit trail shows it before dispatch."""
    from directive_queue_mcp import queue_block as qb
    ws = tmp_path / "ws"
    (ws / "R").mkdir(parents=True)
    finding = backlog.Finding("untested-module", "R", "src/x.py",
                              "src/x.py has no tests while its neighbours do", ("src/x.py",))
    entry = {"kind": "untested-module", "repos": ("R",), "max_files": 2,
             "lane": "cheap", "why": "cheap mechanical work"}
    path = backlog.write_directive(ws, finding, entry, NOW)
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert state.policy == "untested-module"
    assert "lane=cheap" in state.log[0]


def test_a_strong_entry_marks_no_lane_in_the_queue_log(tmp_path):
    from directive_queue_mcp import queue_block as qb
    ws = tmp_path / "ws"
    (ws / "R").mkdir(parents=True)
    finding = backlog.Finding("untested-module", "R", "src/x.py",
                              "src/x.py has no tests while its neighbours do", ("src/x.py",))
    path = backlog.write_directive(ws, finding,
                                   {"kind": "untested-module", "repos": ("R",), "max_files": 2,
                                    "why": "w"}, NOW)
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert "lane=" not in state.log[0]


@pytest.mark.parametrize("ancestor", [".worktrees", "tmp", "test", "components"])
def test_a_repo_under_a_skip_named_folder_is_still_walked(tmp_path, ancestor):
    """Skip-dir, test-folder and component-folder checks read the parts below the
    repo root, never its ancestors. Dispatch worktrees live under .worktrees\\, so
    matching the absolute path made every finder see an empty repo there (and every
    repo under /tmp on Linux)."""
    root = repo(tmp_path / ancestor, {
        "src/alpha.py": _big_module("alpha"),
        "src/beta.py": _big_module("beta"),
        "tests/test_alpha.py": "def test_alpha():\n    assert True  # alpha\n",
    })
    found = backlog.find_untested_modules(root, "R")
    assert [f.key for f in found] == ["src/beta.py"]


# ---------------------------------------------------------------------- children
#
# A path inside a child's `path` or `docs_path` (docs/children.json, spec C2) is
# attributed to `Repo/child-id`: the finding carries `child`, the slug reads
# <kind>-<child>-<key>, the directive file names it, and the policy must name
# the child to authorise it - a repo-level approval never widens to children.


def _kid(cid, path, docs_path=None):
    return SimpleNamespace(id=cid, path=path, label=cid, docs_path=docs_path)


def test_a_child_finding_slug_reads_kind_child_key():
    finding = backlog.Finding("todo-marker", "R", "src/x.py:3",
                              "TODO in src/x.py:3", ("src/x.py",), child="shoal")
    assert finding.slug() == "todo-marker-shoal-src-x-py-3"
    plain = backlog.Finding("todo-marker", "R", "src/x.py:3",
                            "TODO in src/x.py:3", ("src/x.py",))
    assert plain.slug() == "todo-marker-src-x-py-3"


def test_a_child_directive_name_carries_the_child_id(tmp_path):
    """`Auto_<kind>-<child>-<key>.md` in the PARENT repo's docs/directives - the
    parent stays the git unit (C5), the child id lives in the name (C1)."""
    finding = backlog.Finding("todo-marker", "R", "games/shoal/main.py:1",
                              "TODO in games/shoal/main.py:1", ("games/shoal/main.py",),
                              child="shoal")
    path = backlog.directive_path(tmp_path, finding)
    assert path.name == "Auto_todo-marker-shoal-games-shoal-main-py-1.md"
    assert path.parent == tmp_path / "R" / "docs" / "directives"


def test_a_children_scoped_entry_matches_only_its_children():
    entry = {"kind": "todo-marker", "repos": ("R",), "children": ("shoal",)}
    pol = backlog.Policy(repos=("R",), authorised=(entry,))
    shoal = backlog.Finding("todo-marker", "R", "k", "t", child="shoal")
    coral = backlog.Finding("todo-marker", "R", "k", "t", child="coral")
    repo_level = backlog.Finding("todo-marker", "R", "k", "t")
    assert pol.entry_for(shoal) is entry
    assert pol.entry_for(coral) is None
    assert pol.entry_for(repo_level) is None


def test_a_repo_level_entry_never_authorises_a_child_finding():
    entry = {"kind": "todo-marker", "repos": ("R",)}
    pol = backlog.Policy(repos=("R",), authorised=(entry,))
    assert pol.entry_for(backlog.Finding("todo-marker", "R", "k", "t")) is entry
    assert pol.entry_for(backlog.Finding("todo-marker", "R", "k", "t",
                                         child="shoal")) is None


def test_load_policy_keeps_an_entrys_children_list(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("authorised:\n  - kind: todo-marker\n    repos: [R]\n"
                    "    children: [shoal, coral]\n", encoding="utf-8")
    pol = backlog.load_policy(path)
    assert pol.load_error is None
    assert pol.authorised[0]["children"] == ("shoal", "coral")


def test_a_path_inside_a_childs_path_is_attributed(tmp_path):
    root = repo(tmp_path, {
        "games/shoal/main.py": "x = 1  # TODO: finish the shoal demo\n",
        "src/core.py": "x = 1  # TODO: a repo-level note\n",
    })
    found = backlog.find_todo_markers(root, "R",
                                      children=(_kid("shoal", "games/shoal"),))
    by_key = {f.key: f for f in found}
    assert by_key["games/shoal/main.py:1"].child == "shoal"
    assert by_key["src/core.py:1"].child is None


def test_a_path_inside_a_childs_docs_path_is_attributed(tmp_path):
    """docs_path is where the child's docs live - work found there is the
    child's even when it sits outside its code path (C2)."""
    root = repo(tmp_path, {
        "docs/demos/shoal/plan.py": "x = 1  # TODO: tighten the plan\n",
    })
    kid = _kid("shoal", "games/shoal", docs_path="docs/demos/shoal")
    found = backlog.find_todo_markers(root, "R", children=(kid,))
    assert found and found[0].child == "shoal"


def test_a_path_inside_two_children_is_logged_and_unattributed(tmp_path):
    """Overlapping child paths are an index error: the finding stays repo-level
    and the overlap is reported, never silently guessed (C2)."""
    root = repo(tmp_path, {
        "games/shared/x.py": "x = 1  # TODO: who owns this\n",
    })
    logs = []
    kids = (_kid("shoal", "games/shared"), _kid("coral", "games"))
    found = backlog.find_todo_markers(root, "R", children=kids, log=logs.append)
    assert found and found[0].child is None
    assert any("multiple children" in line for line in logs)


def test_untested_modules_in_a_child_are_attributed(tmp_path):
    root = repo(tmp_path, {
        "games/shoal/engine.py": _big_module("engine"),
        "games/shoal/test_engine.py": "def test_it():\n    assert True  # engine\n",
        "games/shoal/hud.py": _big_module("hud"),
        "src/alpha.py": _big_module("alpha"),
        "src/core.py": _big_module("core"),
        "tests/test_alpha.py": "def test_it():\n    assert True  # alpha\n",
    })
    found = backlog.find_untested_modules(root, "R",
                                          children=(_kid("shoal", "games/shoal"),))
    by_key = {f.key: f for f in found}
    assert by_key["games/shoal/hud.py"].child == "shoal"
    assert by_key["src/core.py"].child is None


def test_find_all_loads_a_repos_children_once_and_attributes(tmp_path):
    """End to end through the real children.json file: one repo, one declared
    child, one todo inside it."""
    repo(tmp_path, {
        "docs/children.json": '[{"id": "shoal", "path": "games/shoal",'
                              ' "label": "Shoal demo"}]',
        "games/shoal/main.py": "x = 1  # TODO: finish the shoal demo\n",
        "src/core.py": "x = 1  # TODO: a repo-level note\n",
    })

    found = backlog.find_all(tmp_path, backlog.Policy(repos=("R",)))
    by_key = {f.key: f for f in found}
    assert by_key["games/shoal/main.py:1"].child == "shoal"
    assert by_key["src/core.py:1"].child is None


def test_an_xdist_absent_record_is_one_normal_pr_finding(tmp_path,
                                                       monkeypatch):
    """The decided 'pytest-xdist not declared' record surfaces exactly one
    backlog item recommending a normal PR - AgentFlow never edits the target
    repo's dependencies itself."""
    from agentflow_loop import config as loop_config, xdist_calibration
    state = tmp_path / "state"
    xdist_calibration.save(state, "R", {
        "enabled": False, "reason": "pytest-xdist not declared",
        "pending": False,
        "recommendation": "add pytest-xdist to R's dev dependency group "
                          "through a normal PR"})
    monkeypatch.setattr(loop_config, "load",
                        lambda: SimpleNamespace(state_dir=state))
    root = repo(tmp_path)
    found = backlog.find_xdist_absent(root, "R")
    assert backlog.find_xdist_absent in backlog.FINDERS
    assert len(found) == 1
    finding = found[0]
    assert (finding.kind, finding.repo, finding.key) == \
        ("xdist-absent", "R", "pyproject")
    assert finding.paths == ("pyproject.toml",)
    assert "dev group" in finding.title and "parallel" in finding.title
    assert "calibration cannot run without it" in finding.detail
    assert "-p xdist explicit" in finding.detail

    # Anything but a decided xdist-absent record finds nothing.
    xdist_calibration.save(state, "R",
                           {"enabled": True, "n": 4, "pending": False})
    assert backlog.find_xdist_absent(root, "R") == []
    xdist_calibration.save(state, "R", {"pending": True})
    assert backlog.find_xdist_absent(root, "R") == []
    xdist_calibration.save(state, "R",
                           {"enabled": False, "reason": "not faster"})
    assert backlog.find_xdist_absent(root, "R") == []


def test_xdist_absent_finds_nothing_once_the_repo_declares_xdist(tmp_path,
                                                                monkeypatch):
    """The recommended PR landed: the record is outgrown (the next verify
    re-queues calibration), so the finder must stop proposing it."""
    from agentflow_loop import config as loop_config
    from agentflow_loop import xdist_calibration
    state = tmp_path / "state"
    xdist_calibration.save(state, "R", {
        "enabled": False, "reason": "pytest-xdist not declared",
        "pending": False, "recommendation": "add pytest-xdist"})
    monkeypatch.setattr(loop_config, "load",
                        lambda: SimpleNamespace(state_dir=state))
    root = repo(tmp_path, {"pyproject.toml": '[project]\nname = "R"\n'
                           'dependencies = ["pytest-xdist"]\n'})
    assert backlog.find_xdist_absent(root, "R") == []
