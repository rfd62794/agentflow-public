"""prose_deps tests: the prose-named dependency detector every surface shares.

Remote_Spawn_Verb approved and dispatched 2026-10-18 while Remote_Verbs sat
in Review because "Lands SECOND: depends on `Remote_Verbs_Directive.md`" was
prose the Depends-on row gate could not read. These pin the three detected
forms, the exclusions (queue block, fences, `Depends on: none`), uncovered's
row check, and status_of's same-repo/cross-repo/missing answers - no live
queue touched.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from directive_queue_mcp import (config, prose_deps, queue_block as qb, runner,
                                 scanner, service, store)
from tests_queue.conftest import run_git


def _block(status="Queued", depends_on=()):
    return "\n" + qb.render(qb.QueueState(status, "devin",
                                          depends_on=list(depends_on))) + "\n"


# --- prose_deps: the detected forms --------------------------------------------


def test_hold_until_and_after_name_the_file():
    text = "HOLD until `A_Directive.md` merges.\nHOLD after B.md lands.\n"
    assert prose_deps.prose_deps(text) == ["A_Directive.md", "B.md"]


def test_depends_on_names_backticked_and_bare_files():
    text = ("**Depends on:** `Dep_One.md` for the schema.\n"
            "depends on Dep_Two.md and `Dep_Three.md`.\n")
    assert prose_deps.prose_deps(text) == ["Dep_One.md", "Dep_Two.md", "Dep_Three.md"]


def test_lands_first_and_second_name_the_file():
    """The Remote_Spawn_Verb shape: 'Lands SECOND: depends on `X.md`' is
    caught by both triggers; 'Lands FIRST of two: `X.md`' by the lands one."""
    text = ("Lands SECOND: depends on `Remote_Verbs_Directive.md` (the registry).\n"
            "Lands FIRST of two: `Other.md` follows.\n")
    assert prose_deps.prose_deps(text) == ["Remote_Verbs_Directive.md", "Other.md"]


def test_a_name_is_reported_once_in_first_mention_order():
    text = ("depends on `B.md`\n"
            "HOLD until `A.md` merges; B.md shows up again via depends on `B.md`.\n")
    assert prose_deps.prose_deps(text) == ["B.md", "A.md"]


# --- prose_deps: the exclusions ------------------------------------------------


def test_depends_on_none_names_nothing():
    text = "**Assignee:** devin. **Depends on:** none.\nDepends on nothing.\n"
    assert prose_deps.prose_deps(text) == []


def test_the_queue_block_is_not_prose():
    """A `Depends on` row inside the queue block is the gate's input, not a
    prose claim - and a status-log line mentioning one stays excluded too."""
    text = "# D\n" + _block(depends_on=["A.md"]) + "prose mentions nothing\n"
    assert prose_deps.prose_deps(text) == []


def test_fenced_examples_do_not_count():
    text = "Example:\n```\ndepends on `Fenced.md`\n```\nreal prose only\n"
    assert prose_deps.prose_deps(text) == []


def test_a_marker_quoted_in_prose_does_not_hide_following_lines():
    """is_marker_line, not a substring check: quoting `<!-- queue:start -->`
    mid-line must not flip the queue-block tracker and hide real prose."""
    text = ("see `<!-- queue:start -->` quoted mid-line\n"
            "depends on `Still_Seen.md`\n")
    assert prose_deps.prose_deps(text) == ["Still_Seen.md"]


def test_no_dependency_wording_is_quiet():
    text = "# D\n\nBuild the thing. Merge it. Move on.\n"
    assert prose_deps.prose_deps(text) == []


# --- uncovered ------------------------------------------------------------------


def test_uncovered_drops_names_the_row_carries():
    text = "depends on `A.md` and `B.md`\n" + _block(depends_on=["A.md"])
    assert prose_deps.uncovered(text, qb.parse(text)) == ["B.md"]


def test_uncovered_with_no_block_reports_everything():
    assert prose_deps.uncovered("depends on `A.md`", None) == ["A.md"]


def test_uncovered_with_a_full_row_is_empty():
    text = "HOLD until `A.md` merges\n" + _block(depends_on=["A.md"])
    assert prose_deps.uncovered(text, qb.parse(text)) == []


# --- status_of ------------------------------------------------------------------


def _write_dep(tmp_path, repo, name, status="Review"):
    dep = tmp_path / repo / "docs" / "directives" / name
    dep.parent.mkdir(parents=True, exist_ok=True)
    dep.write_text("# Dep\n" + _block(status=status), encoding="utf-8")
    return dep


def test_status_of_reads_the_dep_s_queue_status(tmp_path):
    _write_dep(tmp_path, "DemoRepo", "Dep.md", "Review")
    assert prose_deps.status_of("Dep.md", "DemoRepo", tmp_path) == "Review"


def test_status_of_a_missing_file_is_not_found(tmp_path):
    assert prose_deps.status_of("Gone.md", "DemoRepo", tmp_path) == "not found"


def test_status_of_a_file_with_no_queue_block_is_not_queued(tmp_path):
    dep = tmp_path / "DemoRepo" / "docs" / "directives" / "Old.md"
    dep.parent.mkdir(parents=True)
    dep.write_text("# Old\n\nno queue block\n", encoding="utf-8")
    assert prose_deps.status_of("Old.md", "DemoRepo", tmp_path) == "not queued"


def test_status_of_a_cross_repo_dep(tmp_path):
    _write_dep(tmp_path, "OtherRepo", "Dep.md", "Done")
    assert prose_deps.status_of("OtherRepo:Dep.md", "DemoRepo", tmp_path) == "Done"


# --- the scanner flag shares the detector ---------------------------------------


def test_scanner_holds_without_depends_uses_the_same_detector(tmp_path):
    from directive_queue_mcp import scanner
    path = tmp_path / "DemoRepo" / "docs" / "directives" / "D.md"
    path.parent.mkdir(parents=True)
    path.write_text("# D\nHOLD after `Dep.md` merges\n" + _block(),
                    encoding="utf-8")
    assert scanner.parse_directive("DemoRepo", path).holds_without_depends is True
    # The queue-block row covers the prose - and a row alone flags nothing.
    path.write_text("# D\ndepends on `Dep.md`\n" + _block(depends_on=["Dep.md"]),
                    encoding="utf-8")
    assert scanner.parse_directive("DemoRepo", path).holds_without_depends is False
    path.write_text("# D\nno ordering prose\n" + _block(), encoding="utf-8")
    assert scanner.parse_directive("DemoRepo", path).holds_without_depends is False


# --- _dispatch refuses a prose-only dependency ------------------------------------
#
# The dispatch half of the directive: the held check sits beside gates.unmet so
# every launch path honours it, and force=<reason> is the only override. The ws
# fixture is the same shape test_service.py uses: a real repo + bare origin, and
# runner.resolve_cli/launch faked so nothing real ever launches.


class FakeProc:
    """Stands in for the Popen runner.launch returns."""
    def __init__(self, pid, exit_code=None):
        self.pid = pid
        self._exit_code = exit_code
    def poll(self):
        return self._exit_code


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no_such_devin_config.json")
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    launched = []
    monkeypatch.setattr(runner, "launch",
                        lambda cmd, cwd, log, **kw: launched.append((cmd, cwd)) or FakeProc(999))
    try:
        from devin_cli_mcp import dispatch as devin_dispatch, registry as devin_registry
    except ImportError:
        pass
    else:
        monkeypatch.setattr(devin_registry, "sessions_for", lambda wd: [])
        monkeypatch.setattr(devin_dispatch, "supervise_launched",
                            lambda *a, **k: SimpleNamespace(note=None))
    return repo, launched


def _prose_dep_pair(repo, prose="depends on `Dep.md`"):
    """An Approved directive naming Dep.md only in prose, next to a real
    Review-state Dep.md - committed and pushed so the remote claim check can
    see the queue block."""
    dep = repo / "docs" / "directives" / "Dep.md"
    dep.write_text("# Dep\n\n" + _block(status="Review"), encoding="utf-8")
    path = repo / "docs" / "directives" / "D.md"
    path.write_text("# D\n\n" + prose + "\n\n" + _block(status="Approved"),
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_dispatch_held_on_a_prose_only_dependency(ws):
    repo, launched = ws
    path = _prose_dep_pair(repo)
    info = scanner.parse_directive("DemoRepo", path)
    out = service._dispatch(info, store.read_state(path))
    assert "Dep.md named only in prose (status: Review)" in out["error"]
    assert "add a Depends on row, or pass force=<reason>" in out["error"]
    assert out["held"] == ["Dep.md named only in prose (status: Review)"]
    assert out["status"] == "Approved"          # held keeps Approved, like unmet
    assert launched == []


def test_dispatch_with_force_proceeds_past_the_prose_hold(ws):
    repo, launched = ws
    path = _prose_dep_pair(repo)
    info = scanner.parse_directive("DemoRepo", path)
    out = service._dispatch(info, store.read_state(path), force="robert says go")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_dispatch_with_no_dependency_wording_launches_as_before(ws):
    repo, launched = ws
    path = _prose_dep_pair(repo, prose="Build the thing.")
    info = scanner.parse_directive("DemoRepo", path)
    out = service._dispatch(info, store.read_state(path))
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_uncovered_in_tolerates_a_missing_file(tmp_path):
    """The dispatch gate reads the directive; a missing file is no prose dep,
    not a FileNotFoundError."""
    assert prose_deps.uncovered_in(tmp_path / "Gone_Directive.md", None) == []
    f = tmp_path / "A_Directive.md"
    f.write_text("depends on `B.md`", encoding="utf-8")
    assert prose_deps.uncovered_in(f, None) == ["B.md"]
