"""The tick's refill pass: Draft stubs for repos with intent and an empty queue.

Seam-injection style like test_audit.py - the candidate scan and notifier are
fakes, so no real workspace scan happens and state files only land in tmp_path.
"""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import queue_block as qb
from directive_queue_mcp.scanner import RefillCandidate

from agentflow_loop import refill, tick
from tests_loop.test_tick import OK, Notes, fake_deps
from tests_loop.test_tick import settings as tick_settings

NOW = datetime(2026, 9, 22, 10, 0)

DIRECTION = """\
# Demo — Direction

## Next steps (in priority order)

1. Ship the thing
"""


def settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        digest=sd / "digest.md",
        protected=frozenset(), notifier="agentflow_loop.notify:FileNotifier")


def repo(tmp_path, name):
    root = tmp_path / "ws" / name
    (root / ".git").mkdir(parents=True, exist_ok=True)
    return root


def cand(name, excerpt="Ship the thing", phase="", convention=False):
    return RefillCandidate(repo=name, direction=Path("x"), excerpt=excerpt,
                           phase=phase, phase_convention=convention)


def candidates(*cs):
    return lambda workspace, **kw: list(cs)


def test_a_candidate_gets_a_draft_stub_with_the_phase_row(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    out = refill.run(s, NOW, seams={"candidates": candidates(cand("R", phase="033"))})
    path = r / "docs" / "directives" / "Refill_Phase033_ship-the-thing.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    state = qb.parse(text)
    assert state.status == "Draft" and state.assigned_to == "devin" and state.phase == "033"
    assert "docs/DIRECTION.md" in text and "Ship the thing" in text
    assert out["drafted"] == ["R/Refill_Phase033_ship-the-thing.md"]
    assert out["findings"] == ["refill: drafted Refill_Phase033_ship-the-thing for R"]


def test_no_phase_means_no_phase_row_and_a_plain_refill_name(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    refill.run(s, NOW, seams={"candidates": candidates(cand("R"))})
    path = r / "docs" / "directives" / "Refill_ship-the-thing.md"
    assert path.is_file()
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert state.status == "Draft" and state.phase is None


def test_phase_convention_follows_the_repos_own_naming(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    refill.run(s, NOW, seams={"candidates": candidates(cand("R", phase="041", convention=True))})
    assert (r / "docs" / "directives" / "Phase041_ship-the-thing.md").is_file()


def test_the_per_run_cap_is_three(tmp_path):
    s = settings(tmp_path)
    for name in ("A", "B", "C", "D"):
        repo(tmp_path, name)
    cs = [cand(n, excerpt=f"step {n}") for n in ("A", "B", "C", "D")]
    out = refill.run(s, NOW, seams={"candidates": candidates(*cs)})
    assert len(out["drafted"]) == 3
    assert len(out["findings"]) == 3


def test_the_per_day_debounce_blocks_a_second_draft_until_tomorrow(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    seam = {"candidates": candidates(cand("R"))}
    assert len(refill.run(s, NOW, seams=seam)["drafted"]) == 1
    assert refill.run(s, NOW, seams=seam)["drafted"] == []      # same day: debounced
    seen = json.loads((s.state_dir / "refill-seen.json").read_text(encoding="utf-8"))
    assert seen["R"] == NOW.strftime("%Y-%m-%d")
    out = refill.run(s, NOW.replace(day=23), seams=seam)        # next day: allowed again
    assert out["drafted"] == ["R/Refill_ship-the-thing-2.md"]
    assert (r / "docs" / "directives" / "Refill_ship-the-thing-2.md").is_file()


def test_an_existing_file_is_never_overwritten(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    d = r / "docs" / "directives"
    d.mkdir(parents=True)
    existing = d / "Refill_ship-the-thing.md"
    existing.write_text("keep me\n", encoding="utf-8")
    out = refill.run(s, NOW, seams={"candidates": candidates(cand("R"))})
    assert existing.read_text(encoding="utf-8") == "keep me\n"
    assert out["drafted"] == ["R/Refill_ship-the-thing-2.md"]
    new = qb.parse((d / "Refill_ship-the-thing-2.md").read_text(encoding="utf-8"))
    assert new.status == "Draft"


def test_draft_is_the_ceiling_no_stub_goes_higher(tmp_path):
    s = settings(tmp_path)
    for name in ("A", "B", "C"):
        repo(tmp_path, name)
    refill.run(s, NOW, seams={"candidates": candidates(*(cand(n, excerpt=f"s {n}") for n in "ABC"))})
    for path in (tmp_path / "ws").rglob("*.md"):
        state = qb.parse(path.read_text(encoding="utf-8"))
        assert state is None or state.status == "Draft"


def test_findings_are_notified_once_per_pass(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "R")
    notes = []
    out = refill.run(s, NOW, seams={"candidates": candidates(cand("R")),
                                    "notify": lambda t: notes.append(t) or "sent"})
    assert notes == ["refill: drafted Refill_ship-the-thing for R"]
    assert out["notified"] is True


def test_a_drafted_stub_lints_clean_for_verification(tmp_path):
    """2026-10-08: the five generated `Refill_*` stubs were 5 of the lint's 21
    new `verification-missing` errors; the stub now names the repo's own suite,
    or the lint itself when the policy declares none."""
    from agentflow_loop import directive_lint
    from tests_loop.test_directive_lint_checks import _ctx, _P
    s, r = settings(tmp_path), repo(tmp_path, "R")
    refill.run(s, NOW, seams={"candidates": candidates(cand("R"))})
    text = (r / "docs" / "directives" / "Refill_ship-the-thing.md").read_text(encoding="utf-8")
    assert directive_lint._verification_section(text, _P, _ctx()) == []


def test_the_stub_names_the_policy_suite_when_known(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    refill.run(s, NOW, seams={"candidates": candidates(cand("R")),
                              "suite_for": lambda repo: "uv run pytest -q"})
    text = (r / "docs" / "directives" / "Refill_ship-the-thing.md").read_text(encoding="utf-8")
    assert "`uv run pytest -q` ends with 0 failed, 0 skipped" in text


def test_the_stub_falls_back_to_the_lint_without_a_declared_suite(tmp_path):
    s, r = settings(tmp_path), repo(tmp_path, "R")
    refill.run(s, NOW, seams={"candidates": candidates(cand("R"))})
    text = (r / "docs" / "directives" / "Refill_ship-the-thing.md").read_text(encoding="utf-8")
    assert "uv run agentflow lint --new-only" in text


def test_no_candidates_means_no_files_and_no_notify(tmp_path):
    s = settings(tmp_path)
    notes = []
    out = refill.run(s, NOW, seams={"candidates": candidates(),
                                    "notify": lambda t: notes.append(t) or "sent"})
    assert out["drafted"] == [] and out["findings"] == [] and notes == []
    assert not (s.state_dir / "refill-seen.json").exists()


def test_the_tick_drafts_a_stub_and_reports_the_finding(tmp_path):
    """End to end: the real scanner finds the repo, the tick writes the stub,
    and the tick's report names what was drafted."""
    s = tick_settings(tmp_path)
    r = repo(tmp_path, "R")
    (r / "docs").mkdir()
    (r / "docs" / "DIRECTION.md").write_text(DIRECTION, encoding="utf-8")
    out = tick.run(s, NOW, deps=fake_deps([], []), notifier=Notes(), check_accounts=OK,
                   check_ram=lambda s: (True, ""))
    assert out["refill"] == ["refill: drafted Refill_ship-the-thing for R"]
    stub = r / "docs" / "directives" / "Refill_ship-the-thing.md"
    assert qb.parse(stub.read_text(encoding="utf-8")).status == "Draft"
