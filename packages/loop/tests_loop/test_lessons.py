"""Lessons in the prompt: ranked, rendered silver rows for a free/SWE-2 dispatch.

Fixture rows are written to a .jsonl the seams point at; candidate directives are
real files under a fake workspace so free_run.scope_files sees their Scope paths.
No git, no sessions.db, no network - the spies in the last tests prove it.
"""

import json
from types import SimpleNamespace

from agentflow_loop import lessons, silver

QUERY = ("# Lessons in the prompt\n\n"
         "## Scope\n\n"
         "- `packages/loop/agentflow_loop/lessons.py`\n"
         "- `packages/loop/tests_loop/test_lessons.py`\n")


def _seams(path):
    return SimpleNamespace(silver_path=path)


def _write_export(tmp_path, rows):
    path = tmp_path / "evals" / "silver.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _row(repo="R", directive="D.md", outcome="review", cause="", accepted=True,
         refused=None):
    return {"repo": repo, "directive": directive, "outcome": outcome,
            "cause": cause, "accepted": accepted, "refused": refused or []}


def _refused(command="rm -rf build", reason="Rejected"):
    return [{"tool": "exec", "command": command, "reason": reason}]


def _directive(root, repo, name, text):
    path = root / repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _workspace(tmp_path):
    """R holds the querying directive's Scope paths; Other holds a directive
    sharing the `loop` package; Third holds one sharing only title words."""
    for rel in ("packages/loop/agentflow_loop/lessons.py",
                "packages/loop/tests_loop/test_lessons.py"):
        path = tmp_path / "R" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    (tmp_path / "Other" / "packages" / "loop").mkdir(parents=True)
    _directive(tmp_path, "Other", "Overlap_Directive.md",
               "# Unrelated bookkeeping work\n\n## Scope\n\n- `packages/loop`\n")
    (tmp_path / "Third" / "docs").mkdir(parents=True)
    (tmp_path / "Third" / "docs" / "notes.md").write_text("n\n", encoding="utf-8")
    _directive(tmp_path, "Third", "Words_Only_Directive.md",
               "# Lessons in the prompt\n\n## Scope\n\n- `docs/notes.md`\n")
    return tmp_path


def _lessons(tmp_path, rows, **kw):
    return lessons.lessons_for("R", QUERY, tmp_path,
                               seams=_seams(_write_export(tmp_path, rows)), **kw)


def test_same_repo_rows_outrank_cross_repo_rows(tmp_path):
    """A clean row in this repo still precedes a failure row in another - the
    repo tier decides before failure priority does."""
    _workspace(tmp_path)
    out = _lessons(tmp_path, [
        _row(repo="Other", directive="Overlap_Directive.md", outcome="blocked",
             cause="refused", accepted=None, refused=_refused()),
        _row(repo="R", directive="Clean_Directive.md"),
    ])
    lines = out.splitlines()
    assert lines[0].startswith("Done (`R/Clean_Directive.md`)")
    assert lines[1].startswith("Refused (`Other/Overlap_Directive.md`)")


def test_a_shared_package_outranks_title_words_only(tmp_path):
    """Other/Overlap_Directive.md names `packages/loop`; Third's row shares only
    title prose with the query - the package tier wins."""
    _workspace(tmp_path)
    out = _lessons(tmp_path, [
        _row(repo="Third", directive="Words_Only_Directive.md"),
        _row(repo="Other", directive="Overlap_Directive.md"),
    ])
    lines = out.splitlines()
    assert lines[0].startswith("Done (`Other/Overlap_Directive.md`)")
    assert lines[1].startswith("Done (`Third/Words_Only_Directive.md`)")


def test_a_failure_row_outranks_a_clean_row_at_the_same_tier(tmp_path):
    """Same repo, same directive (identical similarity): the refused row leads
    even though the file lists the clean row first."""
    _workspace(tmp_path)
    out = _lessons(tmp_path, [
        _row(directive="Dup.md"),
        _row(directive="Dup.md", outcome="blocked", cause="refused",
             accepted=None, refused=_refused("git merge origin/main",
                                           "command not in allowlist")),
    ])
    lines = out.splitlines()
    assert lines[0] == ("Refused (`R/Dup.md`): `git merge origin/main`"
                        " - command not in allowlist")
    assert lines[1] == "Done (`R/Dup.md`): reached Review, accepted"


def test_render_is_verbatim_from_the_rows_own_fields(tmp_path):
    """Refused lines quote the command and the refused[].reason; a blocked row
    with no refused list renders its scorecard cause; an accepted row is the
    bare fact."""
    _workspace(tmp_path)
    out = _lessons(tmp_path, [
        _row(directive="A.md", outcome="blocked", cause="refused", accepted=None,
             refused=_refused("rm -rf build", "Rejected")),
        _row(directive="B.md", outcome="blocked", cause="tests_failed",
             accepted=None),
        _row(directive="C.md"),
    ])
    assert out.splitlines() == [
        "Refused (`R/A.md`): `rm -rf build` - Rejected",
        "Blocked (`R/B.md`): tests_failed",
        "Done (`R/C.md`): reached Review, accepted",
    ]


def test_render_stops_at_limit(tmp_path):
    """Seven renderable rows plus an unrenderable open one, limit=3: exactly
    three lines, and the open row - nothing to teach - never spends a slot."""
    _workspace(tmp_path)
    rows = [_row(directive=f"D{i}.md") for i in range(7)]
    rows.insert(2, _row(directive="Open.md", outcome="open", accepted=None))
    out = _lessons(tmp_path, rows, limit=3)
    lines = out.splitlines()
    assert len(lines) == 3
    assert all(line.startswith("Done (`R/D") for line in lines)
    assert "Open.md" not in out


def test_render_stops_at_max_chars_without_a_half_line(tmp_path):
    """The cap drops the overflowing lesson entirely - the block ends on the
    last line that fit, never mid-word."""
    _workspace(tmp_path)
    first = "Refused (`R/F0.md`): `rm -rf build` - Rejected"
    out = _lessons(tmp_path, [
        _row(directive="F0.md", outcome="blocked", cause="refused", accepted=None,
             refused=_refused()),
        _row(directive="F1.md", outcome="blocked", cause="refused", accepted=None,
             refused=_refused()),
    ], max_chars=len(first) + 10)
    assert out == first


def test_a_missing_export_returns_empty_and_never_rederives(tmp_path, monkeypatch):
    """The hot path reads only the exported file: no silver.rows(), no git, no
    sessions.db - a dispatch never pays a re-derivation."""
    calls = []
    monkeypatch.setattr(silver, "rows",
                        lambda *a, **k: calls.append("rows") or [])
    monkeypatch.setattr(silver, "_git", lambda *a: calls.append("git") or (1, ""))
    monkeypatch.setattr(silver, "_sessions_db", lambda: calls.append("sessions"))
    out = lessons.lessons_for("R", QUERY, tmp_path,
                              seams=_seams(tmp_path / "none.jsonl"))
    assert out == "" and calls == []


def test_an_empty_export_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(silver, "rows",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    path = _write_export(tmp_path, [])
    assert lessons.lessons_for("R", QUERY, tmp_path,
                               seams=_seams(path)) == ""


def test_malformed_lines_are_skipped(tmp_path):
    """A half-written export is no lessons for that line, never an error."""
    _workspace(tmp_path)
    path = _write_export(tmp_path, [_row(directive="Good.md")])
    path.write_text("not json\n" + path.read_text(encoding="utf-8"),
                    encoding="utf-8")
    out = lessons.lessons_for("R", QUERY, tmp_path, seams=_seams(path))
    assert out == "Done (`R/Good.md`): reached Review, accepted"
