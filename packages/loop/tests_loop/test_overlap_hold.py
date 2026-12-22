"""Dispatch_File_Overlap_Hold: the advisory hot-file hold. All fakes - an
injected seam namespace over hand-written rows, an injected clock; no real
queue, git or tick.
"""

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import overlap_hold

NOW = datetime(2026, 10, 4, 12, 0, 0)
ROOT = Path("C:/ws")

TICK = "packages/loop/agentflow_loop/tick.py"
SVC = "packages/queue/directive_queue_mcp/service.py"
FOO = "packages/loop/agentflow_loop/foo.py"


def _dir(repo, *names):
    """A directive text citing `names` (prose paths only)."""
    cites = "\n".join(f"Touches `{n}`." for n in names)
    return f"# Title\n\nRead first: {cites}\n\n<!-- queue:start -->\n| Status | Queued |\n<!-- queue:end -->\n"


def _row(name, status, in_progress_since=None, **kw):
    log = []
    if in_progress_since is not None:
        log = [f"- {in_progress_since:%Y-%m-%d %H:%M} · dispatcher · "
               f"Approved -> In progress - launched"]
    return SimpleNamespace(status=status, queue_log=log, **kw)


def _seams(tmp_path, rows):
    """rows: [(Path-or-name, state, text)] -> the injected seam namespace."""
    files = [r[0] for r in rows]
    by_path = {r[0]: r for r in rows}
    return SimpleNamespace(
        directive_files=lambda repo_path: files,
        read_state=lambda path: by_path[path][1],
        read_text=lambda path: by_path[path][2])


def _settings(**overlap):
    return SimpleNamespace(dispatch={"overlap": overlap} if overlap else {})


def _hold(tmp_path, rows, own_text, *, now=NOW, **overlap):
    return overlap_hold.hold("AgentFlow", ROOT, "A_Directive.md", own_text,
                             settings=_settings(**overlap), now=now,
                             seams=_seams(tmp_path, rows))


def test_cited_files_from_prose_and_new_tags():
    text = ("# D\n\nTouches `packages/loop/agentflow_loop/tick.py` and\n"
            "`packages/queue/directive_queue_mcp/service.py`.\n\n"
            "```\npackages/loop/agentflow_loop/ignored.py\n```\n\n"
            "<!-- new: packages/loop/agentflow_loop/brand_new.py -->\n\n"
            "<!-- queue:start -->\n| Branch | `x/y.py` |\n<!-- queue:end -->\n")
    out = overlap_hold.cited_files(text)
    assert TICK in out and SVC in out
    assert "packages/loop/agentflow_loop/brand_new.py" in out   # new: tags count
    assert "packages/loop/agentflow_loop/ignored.py" not in out  # fenced: not cited


def test_holds_on_hot_file_overlap(tmp_path):
    other = Path("B_Directive.md")
    rows = [(Path("A_Directive.md"), _row("A", "Queued"), _dir("r", TICK)),
            (other, _row("B", "In progress",
                         in_progress_since=NOW - timedelta(hours=1)),
                    _dir("r", TICK, "docs/x.md"))]
    held = _hold(tmp_path, rows, _dir("r", TICK, FOO))
    assert held == [f"overlaps B_Directive.md on {TICK}"]


def test_modes_hot_any_off(tmp_path):
    rows = [(Path("B_Directive.md"), _row("B", "In progress",
                                         in_progress_since=NOW), _dir("r", FOO))]
    own = _dir("r", FOO)
    assert _hold(tmp_path, rows, own) is None                       # hot: not hot
    assert _hold(tmp_path, rows, own, mode="any") == \
        [f"overlaps B_Directive.md on {FOO}"]
    assert _hold(tmp_path, rows, _dir("r", TICK), mode="off") is None
    assert _hold(tmp_path, rows, own,
                 hot_files=[FOO]) == [f"overlaps B_Directive.md on {FOO}"]


def test_releases_when_other_leaves_in_progress(tmp_path):
    for status in ("Review", "Done", "Blocked"):
        rows = [(Path("B_Directive.md"), _row("B", status), _dir("r", TICK))]
        assert _hold(tmp_path, rows, _dir("r", TICK)) is None


def test_hold_expires_after_max_hours(tmp_path):
    logged = []
    rows = [(Path("B_Directive.md"),
             _row("B", "In progress",
                  in_progress_since=NOW - timedelta(hours=13)),
             _dir("r", TICK))]
    held = overlap_hold.hold(
        "AgentFlow", ROOT, "A_Directive.md", _dir("r", TICK),
        settings=_settings(max_hold_hours=12), now=NOW,
        seams=_seams(tmp_path, rows), log=logged.append)
    assert held is None                            # a stuck row cannot starve us
    assert any("overlap hold expired" in m for m in logged)
    # under the limit it still holds
    assert _hold(tmp_path, rows, _dir("r", TICK),
                 max_hold_hours=24) == \
        [f"overlaps B_Directive.md on {TICK}"]


def test_allow_overlap_override_requires_reason(tmp_path, monkeypatch):
    from directive_queue_mcp import service
    info = SimpleNamespace(repo="AgentFlow", path=Path("A_Directive.md"),
                           queue_name="A_Directive.md",
                           title="A")
    state = SimpleNamespace(status="Approved", assigned_to="devin",
                            pipeline=None, model=None, parent=None,
                            base_branch=None)
    monkeypatch.setattr(service.store, "read_state", lambda p: state)
    # the checkout guard is not under test: pin queue home == default branch
    monkeypatch.setattr(service.store, "queue_branch", lambda r: "main")
    monkeypatch.setattr(service.store, "default_branch", lambda r: "main")
    monkeypatch.setattr(service.gates, "unmet", lambda *a, **k: [])
    monkeypatch.setattr(service.budget_gate, "hold", lambda *a, **k: [])
    monkeypatch.setattr(service, "_wip_in_progress_hold", lambda *a, **k: None)
    held = ["overlaps B_Directive.md on " + TICK]
    monkeypatch.setattr(service, "_file_overlap_hold", lambda *a, **k: held)
    result = service._dispatch(info, state)            # no override: held
    assert result["held"] == held and result["status"] == "Approved"
    # force="" is no override - an empty reason never bypasses
    result = service._dispatch(info, state, force="")
    assert result["held"] == held
    # the force path carries "overlap override: <reason>" and proceeds past the
    # gate (it then fails on the missing file - what matters is it was not HELD)
    monkeypatch.setattr(service, "_launch_model", lambda *a, **k: (None, "free"))
    result = service._dispatch(info, state,
                               force="overlap override: laptop already shipped it")
    assert result.get("held") is None


def test_unreadable_and_protected_rows_never_hold(tmp_path, monkeypatch):
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", {"ProtectedApp"})

    def boom(path):
        raise OSError("gone")
    rows = [(Path("B_Directive.md"), _row("B", "In progress"), _dir("r", TICK))]
    seams = SimpleNamespace(directive_files=lambda p: [r[0] for r in rows],
                            read_state=boom, read_text=boom)
    held = overlap_hold.hold("AgentFlow", ROOT, "A_Directive.md",
                             _dir("r", TICK), settings=_settings(), now=NOW,
                             seams=seams)
    assert held is None                                # fail open
    # a protected repo's rows are never compared
    held = overlap_hold.hold("ProtectedApp", ROOT, "A.md",
                             _dir("r", TICK), settings=_settings(), now=NOW,
                             seams=_seams(tmp_path, rows))
    assert held is None


def test_hold_releases_as_the_blocker_leaves_in_progress(tmp_path):
    """Wave_Scheduler 3.2's measurement: the same blocker row holds at
    In progress and stops holding at Review and at Done. Passed on unmodified
    main - the status gate already releases."""
    state = _row("B", "In progress", in_progress_since=NOW)
    rows = [(Path("B_Directive.md"), state, _dir("r", TICK))]
    assert _hold(tmp_path, rows, _dir("r", TICK)) == \
        [f"overlaps B_Directive.md on {TICK}"]
    for status in ("Review", "Done"):
        state.status = status
        assert _hold(tmp_path, rows, _dir("r", TICK)) is None


def test_approve_held_by_overlap_leaves_the_row_approved(monkeypatch):
    """Wave_Scheduler 3.2's second measurement: approve() writes Queued ->
    Approved BEFORE _dispatch evaluates the launch-time holds, so a Queued
    approval refused by the overlap hold lands Approved with the held reason -
    the tick retries it; it is not left Queued (read on unmodified main, so
    this pins rather than fixes)."""
    from directive_queue_mcp import service
    info = SimpleNamespace(repo="AgentFlow", path=Path("A_Directive.md"),
                           queue_name="A_Directive.md",
                           title="A", assigned_to="devin")
    live = {"state": SimpleNamespace(status="Queued", assigned_to="devin",
                                     model=None, pipeline=None, queue_log=(),
                                     base_branch=None)}
    writes = []

    def fake_update(path, repo_root, new, expected, actor, **kw):
        writes.append((expected, new))
        live["state"] = SimpleNamespace(status=new, assigned_to="devin",
                                        model=None, pipeline=None, queue_log=(),
                                     base_branch=None)
        return live["state"]

    monkeypatch.setattr(service, "_find", lambda repo, name: info)
    monkeypatch.setattr(service.store, "read_state", lambda p: live["state"])
    monkeypatch.setattr(service.store, "update_status", fake_update)
    monkeypatch.setattr(service, "_is_delegated", lambda who: False)
    monkeypatch.setattr(service, "_wip_review_hold", lambda *a, **k: None)
    monkeypatch.setattr(service, "_command_gate_error", lambda *a, **k: None)
    monkeypatch.setattr(service, "_aider_eligibility_error", lambda *a, **k: None)
    monkeypatch.setattr(service, "_lint_error", lambda *a, **k: None)
    monkeypatch.setattr(service, "_stale_directive_error", lambda *a, **k: None)
    monkeypatch.setattr(service, "_peer_claim_conflict", lambda *a, **k: None)
    monkeypatch.setattr(service, "_local_claim_error", lambda *a, **k: None)
    # the checkout guard is not under test: pin queue home == default branch
    monkeypatch.setattr(service.store, "queue_branch", lambda r: "main")
    monkeypatch.setattr(service.store, "default_branch", lambda r: "main")
    monkeypatch.setattr(service.gates, "unmet", lambda *a, **k: [])
    monkeypatch.setattr(service.budget_gate, "hold", lambda *a, **k: [])
    monkeypatch.setattr(service, "_wip_in_progress_hold", lambda *a, **k: None)
    held = ["overlaps B_Directive.md on " + TICK]
    monkeypatch.setattr(service, "_file_overlap_hold", lambda *a, **k: held)
    out = service.approve("AgentFlow", "A_Directive.md", actor="robert-claude")
    assert writes == [("Queued", "Approved")]   # the approval was recorded first
    assert out["status"] == "Approved" and out["held"] == held


def test_reason_reaches_held_reasons(tmp_path, monkeypatch):
    """`hold`'s list lands verbatim in _dispatch's {"held": ...} - the tick copies
    that list into held_reasons[repo/file] unchanged (tick.py)."""
    from directive_queue_mcp import service
    info = SimpleNamespace(repo="AgentFlow", path=Path("A_Directive.md"),
                           queue_name="A_Directive.md",
                           title="A")
    state = SimpleNamespace(status="Approved", assigned_to="devin",
                            pipeline=None, base_branch=None)
    monkeypatch.setattr(service.store, "read_state", lambda p: state)
    # the checkout guard is not under test: pin queue home == default branch
    monkeypatch.setattr(service.store, "queue_branch", lambda r: "main")
    monkeypatch.setattr(service.store, "default_branch", lambda r: "main")
    monkeypatch.setattr(service.gates, "unmet", lambda *a, **k: [])
    monkeypatch.setattr(service.budget_gate, "hold", lambda *a, **k: [])
    monkeypatch.setattr(service, "_wip_in_progress_hold", lambda *a, **k: None)
    reason = f"overlaps B_Directive.md on {TICK}"
    monkeypatch.setattr(service, "_file_overlap_hold", lambda *a, **k: [reason])
    result = service._dispatch(info, state)
    assert result["held"] == [reason]
    assert result["status"] == "Approved"              # held, never blocked


# --- the `## Touches` preference (Touches_And_Size_Lint) ---------------------


def test_cited_files_prefers_a_declared_touches_section():
    """A `## Touches` list wins outright over prose inference — prose mentions
    and `new:` tags are ignored once the section exists."""
    text = ("# D\n\n## Touches\n\n" + TICK + "\n# a comment\n"
            "- packages/queue/**\n\n## Scope\n\n"
            "Touches `packages/other/ignored.py` and `docs/also_ignored.md`.\n"
            "<!-- new: packages/ignored/new_tag.py -->\n")
    out = overlap_hold.cited_files(text)
    assert out == {TICK, "packages/queue/**"}
    assert "packages/other/ignored.py" not in out
    assert "packages/ignored/new_tag.py" not in out


def test_touches_section_drives_the_hold_itself(tmp_path):
    """hold() consults the declaration, not the prose: a directive whose
    Touches names the blocker's hot file holds even though its prose never
    cites it, and one whose Touches misses it never holds."""
    rows = [(Path("B_Directive.md"), _row("B", "In progress",
                                        in_progress_since=NOW), _dir("r", TICK))]
    declared = f"# D\n\n## Touches\n\n{TICK}\n\n## Why\n\nTouches `{FOO}`.\n"
    assert _hold(tmp_path, rows, declared) == \
        [f"overlaps B_Directive.md on {TICK}"]
    unrelated = f"# D\n\n## Touches\n\n{FOO}\n\n## Why\n\nTouches `{TICK}`.\n"
    assert _hold(tmp_path, rows, unrelated) is None   # prose TICK never parsed
