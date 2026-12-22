"""The deterministic decomposer's loop side (Directive_Decomposer): the
`agentflow decompose` verb, the tick sweep (decompose_pass), the warning-only
lint nudge, and the decompositions.jsonl provenance ledger. Fakes and tmp dirs
only — no live queue scan, no real git."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import decompose as loop_decomp, directive_lint, tick
from directive_queue_mcp import decompose as decomp, subtasks

NOW = datetime(2026, 9, 28, 10, 0)

# The fixture file set every partition resolves against (the verb takes it via
# files_fn, the sweep via a patched loop_decomp.list_files).
FILES = ["packages/queue/a.py", "packages/queue/b.py",
         "packages/loop/c.py", "packages/loop/d.py", "docs/guide.md"]


@pytest.fixture(autouse=True)
def _no_install_config(monkeypatch):
    """[queue] caps and the install config must never leak into a test."""
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    for name in ("DQ_MAX_CHILDREN", "DQ_MAX_DEPTH", "DQ_MAX_SUBTASKS_PER_DAY"):
        monkeypatch.delenv(name, raising=False)


def settings(tmp_path, **kw):
    base = {"state_dir": tmp_path / "state", "workspace": tmp_path / "ws",
            "protected": frozenset()}
    base.update(kw)
    return SimpleNamespace(**base)


MARKED_TEXT = """# P

<!-- scope: packages/queue/**; packages/loop/** -->

## Decompose

by: package

<!-- queue:start -->

| Field | Value |
|---|---|
| Status | Approved |
| Assigned to | devin |

<!-- queue:end -->
"""

ORDER_TEXT = """# ship it

<!-- scope: packages/queue/**; packages/loop/** -->

## Decompose

by: package

<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Status | open |

<!-- order:end -->
"""


def repo_file(tmp_path, rel, text, repo="DemoRepo"):
    path = tmp_path / "ws" / repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def directive(tmp_path, name="P_Directive.md", body=None, repo="DemoRepo"):
    return repo_file(tmp_path, f"docs/directives/{name}",
                     MARKED_TEXT if body is None else body, repo)


def d(repo, path, label="Approved"):
    """A directive as the sweep sees it (scanner.DirectiveInfo shape)."""
    return SimpleNamespace(repo=repo, path=path, queue_label=label)


def qstate(**kw):
    base = {"status": "Approved", "depth": 0, "log": (), "policy": None,
            "parent": None}
    base.update(kw)
    return SimpleNamespace(**base)


def deps_for(directives, states=None, writes=None):
    states = states if states is not None else {}
    writes = writes if writes is not None else []
    return SimpleNamespace(
        directives=lambda: directives,
        read_state=lambda repo, file: states.get((repo, file)),
        append_log=lambda repo, file, note:
            writes.append(("log", repo, file, note)) or {"status": "logged"})


def ledger_rows(st):
    path = st.state_dir / decomp.LEDGER
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --- the verb ------------------------------------------------------------------------


def test_verb_dry_run_prints_the_partition_and_writes_nothing(tmp_path):
    path = directive(tmp_path)
    out = loop_decomp.run(settings(tmp_path), "DemoRepo", "P_Directive.md",
                          files_fn=lambda root: FILES)
    assert out["dry_run"] is True
    assert "by package" in out["table"]
    assert "packages/queue" in out["table"] and "2 file(s)" in out["table"]
    assert "## Sub-tasks" not in path.read_text(encoding="utf-8")


def test_verb_apply_writes_the_checklist_and_a_ledger_row(tmp_path):
    path = directive(tmp_path)
    st = settings(tmp_path)
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", apply=True,
                          files_fn=lambda root: FILES)
    assert out["applied"] is True
    parsed = subtasks.parse(path.read_text(encoding="utf-8"))
    assert len(parsed.items) == 2 and parsed.malformed == []
    assert all(not i.checked for i in parsed.items)   # spawnable, unspawned
    rows = ledger_rows(st)
    assert len(rows) == 1
    assert rows[0]["rule"] == "package" and rows[0]["trigger"] == "verb"
    assert rows[0]["partition_hash"] == out["partition_hash"]
    assert rows[0]["children"] == ["packages/loop", "packages/queue"]


def test_verb_an_order_slug_writes_next_steps(tmp_path):
    order = repo_file(tmp_path, "docs/orders/ship-it.md", ORDER_TEXT)
    out = loop_decomp.run(settings(tmp_path), "DemoRepo", "ship-it",
                          apply=True, files_fn=lambda root: FILES)
    assert out["applied"] is True and out["section"] == "## Next steps"
    text = order.read_text(encoding="utf-8")
    assert "## Next steps" in text and "## Sub-tasks" not in text
    assert text.index("## Next steps") < text.index("<!-- order:start -->")
    assert "- [ ] packages/queue" in text


def test_verb_refuses_to_overwrite_spawned_lines_without_force(tmp_path):
    body = MARKED_TEXT.replace("<!-- queue:start -->",
                               "## Sub-tasks\n\n- [x] a → P__1_a_Directive.md\n\n"
                               "<!-- queue:start -->")
    path = directive(tmp_path, body=body)
    st = settings(tmp_path)
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", apply=True,
                          files_fn=lambda root: FILES)
    assert "error" in out and "checked/spawned" in out["error"]
    assert "- [x] a → P__1_a_Directive.md" in path.read_text(encoding="utf-8")
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", apply=True,
                          force=True, files_fn=lambda root: FILES)
    assert out["applied"] is True
    assert "- [ ] packages/queue" in path.read_text(encoding="utf-8")


def test_verb_by_only_fills_a_missing_marker(tmp_path):
    unmarked = MARKED_TEXT.replace("## Decompose\n\nby: package\n\n", "")
    directive(tmp_path, body=unmarked)
    st = settings(tmp_path)
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md",
                          files_fn=lambda root: FILES)
    assert "no ## Decompose" in out["error"]
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", by="package",
                          files_fn=lambda root: FILES)
    assert out["dry_run"] and out["rule"] == "package"


def test_the_marker_wins_over_by(tmp_path):
    directive(tmp_path)
    out = loop_decomp.run(settings(tmp_path), "DemoRepo", "P_Directive.md",
                          by="deliverable", files_fn=lambda root: FILES)
    assert out["rule"] == "package"          # the file's own marker rules


def test_verb_ambiguous_apply_writes_the_all_marked_draft(tmp_path):
    body = MARKED_TEXT.replace("by: package", "by: vibes")
    path = directive(tmp_path, body=body)
    st = settings(tmp_path)
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", apply=True,
                          files_fn=lambda root: FILES)
    assert out["applied"] is True and out["ambiguous"]
    parsed = subtasks.parse(path.read_text(encoding="utf-8"))
    assert parsed.items == []                # nothing is spawnable
    assert all(line.startswith("- [?]") for line in parsed.malformed)


# --- the sweep ------------------------------------------------------------------------


def _pass(st, ds, states=None, writes=None):
    return tick.decompose_pass(st, deps_for(ds, states, writes), NOW)


def test_decompose_pass_an_approved_marker_gains_checklist_log_and_ledger(
        tmp_path, monkeypatch):
    path = directive(tmp_path)
    st = settings(tmp_path)
    monkeypatch.setattr(loop_decomp, "list_files", lambda root: FILES)
    writes = []
    states = {("DemoRepo", "P_Directive.md"): qstate()}
    out = _pass(st, [d("DemoRepo", path)], states, writes)
    assert out["applied"] == ["DemoRepo/P_Directive.md"]
    parsed = subtasks.parse(path.read_text(encoding="utf-8"))
    assert len(parsed.items) == 2 and parsed.malformed == []
    assert len(writes) == 1 and writes[0][3].startswith("decompose: package ")
    rows = ledger_rows(st)
    assert len(rows) == 1 and rows[0]["trigger"] == "tick"
    assert rows[0]["actor"] == "agentflow-tick"


def test_decompose_pass_an_unchanged_doc_writes_nothing(tmp_path, monkeypatch):
    path = directive(tmp_path)
    st = settings(tmp_path)
    monkeypatch.setattr(loop_decomp, "list_files", lambda root: FILES)
    writes = []
    states = {("DemoRepo", "P_Directive.md"): qstate()}
    out = _pass(st, [d("DemoRepo", path)], states, writes)
    assert out["applied"]
    note = writes[0][3]
    # The append landed on the real queue block — mirror it into the fake state.
    states[("DemoRepo", "P_Directive.md")] = qstate(log=(f"t · t · {note}",))
    before = path.read_text(encoding="utf-8")
    writes.clear()
    out = _pass(st, [d("DemoRepo", path)], states, writes)
    assert out["applied"] == [] and writes == []
    assert path.read_text(encoding="utf-8") == before
    assert len(ledger_rows(st)) == 1          # one apply, one line, ever


def test_decompose_pass_an_ambiguous_split_writes_the_draft_and_logs(
        tmp_path, monkeypatch):
    body = MARKED_TEXT.replace("by: package", "by: module")
    path = directive(tmp_path, body=body)      # files span two dirs → ambiguous
    st = settings(tmp_path)
    monkeypatch.setattr(loop_decomp, "list_files", lambda root: FILES)
    writes = []
    states = {("DemoRepo", "P_Directive.md"): qstate()}
    out = _pass(st, [d("DemoRepo", path)], states, writes)
    assert out["applied"] == ["DemoRepo/P_Directive.md"]
    assert writes[0][3].startswith("decompose: ambiguous — ")
    parsed = subtasks.parse(path.read_text(encoding="utf-8"))
    assert parsed.items == []                  # nothing spawnable, by design
    assert all(line.startswith("- [?]") for line in parsed.malformed)
    assert len(ledger_rows(st)) == 1


def test_decompose_pass_protected_repos_are_never_read(tmp_path, monkeypatch):
    path = directive(tmp_path)
    st = settings(tmp_path, protected=frozenset({"DemoRepo"}))
    writes = []
    out = _pass(st, [d("DemoRepo", path)], {}, writes)
    assert out["applied"] == [] and writes == []
    assert "## Sub-tasks" not in path.read_text(encoding="utf-8")


def test_decompose_pass_unmarked_and_non_approved_are_untouched(tmp_path,
                                                              monkeypatch):
    unmarked = directive(tmp_path, name="Q_Directive.md",
                         body=MARKED_TEXT.replace("## Decompose\n\nby: package\n\n", ""))
    queued = directive(tmp_path, name="R_Directive.md")
    st = settings(tmp_path)
    monkeypatch.setattr(loop_decomp, "list_files", lambda root: FILES)
    writes = []
    states = {("DemoRepo", "Q_Directive.md"): qstate(),
              ("DemoRepo", "R_Directive.md"): qstate()}
    out = _pass(st, [d("DemoRepo", unmarked), d("DemoRepo", queued, "Queued")],
                states, writes)
    assert out["applied"] == [] and writes == []
    assert "## Sub-tasks" not in unmarked.read_text(encoding="utf-8")
    assert "## Sub-tasks" not in queued.read_text(encoding="utf-8")
    assert ledger_rows(st) == []


def test_decompose_pass_a_spawned_checklist_is_never_overwritten(
        tmp_path, monkeypatch):
    body = MARKED_TEXT.replace("<!-- queue:start -->",
                               "## Sub-tasks\n\n- [x] a → P__1_a_Directive.md\n\n"
                               "<!-- queue:start -->")
    path = directive(tmp_path, body=body)
    st = settings(tmp_path)
    monkeypatch.setattr(loop_decomp, "list_files", lambda root: FILES)
    writes = []
    out = _pass(st, [d("DemoRepo", path)], {}, writes)
    assert out["applied"] == []
    assert any("checked/spawned" in s for s in out["skipped"])
    assert "- [x] a → P__1_a_Directive.md" in path.read_text(encoding="utf-8")


# --- the ledger -----------------------------------------------------------------------


def test_the_ledger_line_records_rule_hash_and_children(tmp_path):
    directive(tmp_path)
    st = settings(tmp_path)
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", apply=True,
                          files_fn=lambda root: FILES)
    row = ledger_rows(st)[0]
    assert row["repo"] == "DemoRepo" and row["parent"] == "P_Directive.md"
    assert row["rule"] == "package"
    assert row["partition_hash"] == out["partition_hash"]
    assert row["actor"] == "agentflow-decompose"


def test_an_unwritable_state_dir_never_fails_the_apply(tmp_path):
    directive(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.write_text("not a dir", encoding="utf-8")   # a file where the dir should be
    st = settings(tmp_path)
    out = loop_decomp.run(st, "DemoRepo", "P_Directive.md", apply=True,
                          files_fn=lambda root: FILES)
    assert out["applied"] is True and "error" not in out


# --- the lint nudge --------------------------------------------------------------------


def _lint_fixture(tmp_path, n_criteria=9, scope="p1/**; p2/**; p3/**; p4/**",
                  marked=False, checklist=False, repo="DemoRepo"):
    """A lintable directive over/under the split thresholds, inside a repo
    whose tree carries the scope's files (the check resolves by rglob)."""
    root = tmp_path / "ws" / repo
    for i in range(1, 5):
        (root / f"p{i}").mkdir(parents=True, exist_ok=True)
        (root / f"p{i}" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests").mkdir(parents=True, exist_ok=True)
    for i in range(1, 10):
        (root / "tests" / f"test_{i}.py").write_text("x = 1\n", encoding="utf-8")
    criteria = "\n".join(f"- [ ] criterion {i} lands tests/test_{i}.py"
                         for i in range(1, n_criteria + 1))
    marker = "\n## Decompose\n\nby: package\n" if marked else ""
    tasks = "\n## Sub-tasks\n\n- [ ] a | k | d | s\n" if checklist else ""
    text = f"""# D

<!-- scope: {scope} -->

## 1. Why this exists

x

## Scope

x

## Tests

x

## 4. Completion criteria

{criteria}
{marker}{tasks}
## Report

x

## Required from User

x

## Forbidden Actions

x

<!-- queue:start -->

| Field | Value |
|---|---|
| Status | Draft |

<!-- queue:end -->
"""
    return repo_file(tmp_path, "docs/directives/Big_Directive.md", text, repo)


def _lint_findings(path, tmp_path):
    result = directive_lint.lint(path, workspace_root=tmp_path / "ws",
                                 repo="DemoRepo")
    return result, [f for f in result.findings if f.code == "decompose-candidate"]


def test_lint_warns_over_the_thresholds_without_an_error(tmp_path):
    path = _lint_fixture(tmp_path)
    result, findings = _lint_findings(path, tmp_path)
    assert len(findings) == 1
    assert findings[0].level == "warning"
    assert "9 criteria" in findings[0].message and "4 top-level" in findings[0].message
    assert result.errors == []                # a split hint never gates approve


def test_lint_is_silent_under_the_thresholds(tmp_path):
    path = _lint_fixture(tmp_path, n_criteria=3, scope="p1/**")
    result, findings = _lint_findings(path, tmp_path)
    assert findings == []


def test_lint_is_silent_when_the_split_is_already_declared(tmp_path):
    for marked, checklist in ((True, False), (False, True)):
        path = _lint_fixture(tmp_path, marked=marked, checklist=checklist)
        result, findings = _lint_findings(path, tmp_path)
        assert findings == [], (marked, checklist)


def test_lint_decompose_check_silent_without_a_checkout_root(tmp_path, monkeypatch):
    from agentflow_loop import directive_lint_decompose_checks as dc
    from agentflow_loop import directive_lint_scope_files as sf

    monkeypatch.setattr(sf, "checkout_root", lambda path, ctx: None)
    path = _lint_fixture(tmp_path)
    ctx = SimpleNamespace(workspace_root=tmp_path / "ws", repo="")
    assert dc._decompose_candidate(path.read_text(encoding="utf-8"), path, ctx) == []
