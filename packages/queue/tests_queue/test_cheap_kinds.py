"""Routine steps on cheap models (register PC-03).

A claude directive whose `Kind` is a routine step (resync, rebase, docs, lint,
size) defaults to haiku. A devin directive takes the cheap lane only when the
install lists its `Kind` in `[dispatch] cheap_kinds`: the install authorises,
the directive only names the kind."""

import pytest

from directive_queue_mcp import config, queue_block as qb, service, store
from tests_queue.test_service import _lane_install, run_git, ws  # noqa: F401 - fixture


def _install(tmp_path, monkeypatch, kinds=None, cheap_model="swe-1"):
    _lane_install(tmp_path, monkeypatch, "authorised: []\n", cheap_model=cheap_model)
    if kinds is not None:
        cfg = tmp_path / "agentflow.toml"
        text = cfg.read_text(encoding="utf-8")
        line = "cheap_kinds = [" + ", ".join(f'"{k}"' for k in kinds) + "]\n"
        if "[dispatch]" in text:
            text = text.replace("[dispatch]\n", "[dispatch]\n" + line)
        else:
            text += "[dispatch]\n" + line
        cfg.write_text(text, encoding="utf-8")


def _kind_directive(repo, kind, assigned="devin", model=None, name="Routine_Step.md"):
    path = repo / "docs" / "directives" / name
    path.write_text("# Routine\n\n" + qb.render(
        qb.QueueState("Queued", assigned, kind=kind, model=model)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "routine directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


@pytest.mark.parametrize("kind", ["resync", "rebase", "docs", "lint", "size"])
def test_routine_kinds_default_claude_to_haiku(kind):
    assert config.CLAUDE_KIND_LANES[kind] == "haiku"


def test_design_and_build_kinds_keep_no_cheap_default():
    for kind in ("plan", "build", "feature", "feat", "fix", "refactor"):
        assert config.CLAUDE_KIND_LANES.get(kind) != "haiku"


def test_cheap_kinds_reads_the_dispatch_list(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch, kinds=["Docs", " lint ", ""])
    assert config.cheap_kinds() == {"docs", "lint"}


def test_cheap_kinds_unset_or_malformed_is_empty(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch)
    assert config.cheap_kinds() == frozenset()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + 'cheap_kinds = "docs"\n',
                   encoding="utf-8")
    assert config.cheap_kinds() == frozenset()
    assert config.cheap_kinds({}) == frozenset()


def test_a_listed_devin_kind_dispatches_on_the_cheap_model(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _install(tmp_path, monkeypatch, kinds=["docs"])
    path = _kind_directive(repo, "docs")
    out = service.approve("DemoRepo", "Routine_Step.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-1"
    assert any("lane=cheap" in e for e in store.read_state(path).log)


def test_an_unlisted_kind_stays_strong(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _install(tmp_path, monkeypatch, kinds=["docs"])
    path = _kind_directive(repo, "feature")
    service.approve("DemoRepo", "Routine_Step.md", actor="robert-claude")
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


def test_without_cheap_model_the_list_does_nothing(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _install(tmp_path, monkeypatch, kinds=["docs"], cheap_model="")
    _kind_directive(repo, "docs")
    service.approve("DemoRepo", "Routine_Step.md", actor="robert-claude")
    cmd, _ = launched[0]
    assert "--model" not in cmd


def test_an_explicit_model_row_beats_the_kind(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _install(tmp_path, monkeypatch, kinds=["docs"])
    monkeypatch.setattr(config, "model_slugs", lambda env=None: {"swe-1", "swe-2-high"})
    _kind_directive(repo, "docs", model="swe-2-high")
    service.approve("DemoRepo", "Routine_Step.md", actor="robert-claude")
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-2-high"


def test_an_escalated_requeue_of_a_cheap_kind_goes_strong(tmp_path, monkeypatch):
    """The `Escalated` stamp is read before the kinds list, so a requeue the
    escalation policy bumped is never pulled back down to cheap."""
    _install(tmp_path, monkeypatch, kinds=["docs"])
    from pathlib import Path
    from directive_queue_mcp.scanner import DirectiveInfo
    info = DirectiveInfo(repo="DemoRepo", path=Path("docs/directives/Routine_Step.md"),
                         title="Routine", explicit_status="Approved", assigned_to="devin",
                         checked_count=0, unchecked_count=0, last_modified=0.0)
    base = qb.QueueState("Approved", "devin", kind="docs")
    import dataclasses
    assert service._launch_model(info, base, "devin") == ("swe-1", "cheap")
    bumped = dataclasses.replace(base, escalated="cheap → default (review NEEDS_CHANGES)")
    assert service._launch_model(info, bumped, "devin") == ("", "strong")
