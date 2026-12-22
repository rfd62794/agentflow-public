"""The per-repo focus pack (Focus_Pack_Context_Directive, hyper-focus spec §2.3):
pack_for renders a capped block from the repo's own docs - each section present
or absent independently, every source fail-soft, whole sections dropped
lowest-priority first (lessons, recently landed, knowledge, direction, roadmap
last)."""

import os
import sys
from pathlib import Path

from agentflow_loop import focus_pack
from directive_queue_mcp import queue_block as qb

_ROADMAP = """# Roadmap

```yaml roadmap
status: approved
milestones:
  - id: M1
    title: Ship the pack
    status: active
    exit: []
    steps:
      - id: M1.1
        title: Write the module
        kind: feature
        size: M
        status: pending
      - id: M1.2
        title: Wire the prompt
        kind: feature
        size: S
        status: pending
        needs: [M1.1]
```
"""

_DIRECTION_FULL = """# Direction

```yaml direction
version: 1
answered: "2026-09-26 robert-claude"
purpose: Keep dispatches informed
done_when: ["the prompt carries repo context"]
do_not: ["never leak secrets"]
audience: me
hours_per_week: 1-3
stakes: low
```
"""

# Only `purpose` is answered; the other five read as unanswered.
_DIRECTION_PARTIAL = """# Direction

```yaml direction
version: 1
purpose: Keep dispatches informed
```
"""


def _repo(ws: Path, name: str = "DemoRepo") -> Path:
    path = ws / name
    (path / "docs" / "directives").mkdir(parents=True)
    return path


def _directive(repo: Path, name: str, title: str, status: str = "Done",
               mtime: float | None = None) -> Path:
    path = repo / "docs" / "directives" / name
    path.write_text(f"# {title}\n\n" + qb.render(qb.QueueState(status, "devin")) + "\n",
                    encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _full_fixture(ws: Path) -> Path:
    """A repo carrying every section's source."""
    repo = _repo(ws)
    (repo / "docs" / "ROADMAP.md").write_text(_ROADMAP, encoding="utf-8")
    (repo / "docs" / "DIRECTION.md").write_text(_DIRECTION_FULL, encoding="utf-8")
    (repo / "docs" / "KNOWLEDGE.md").write_text(
        "Two code surfaces, one repo; the pre-push hook skips docs-only changes.",
        encoding="utf-8")
    _directive(repo, "Old_Directive.md", "An older landed change", mtime=1000.0)
    _directive(repo, "New_Directive.md", "The newest landed change", mtime=2000.0)
    return repo


def _seams(**overrides):
    seams = focus_pack.default_seams()
    for key, value in overrides.items():
        setattr(seams, key, value)
    return seams


# --- each section independently ------------------------------------------------

def test_an_empty_repo_returns_empty_without_raising(tmp_path):
    ws = tmp_path / "ws"
    _repo(ws)
    assert focus_pack.pack_for("DemoRepo", ws) == ""
    # and a repo dir that does not exist at all is the same nothing
    assert focus_pack.pack_for("NoSuchRepo", ws) == ""


def test_the_roadmap_section_names_the_active_milestone_and_ready_steps(tmp_path):
    ws = tmp_path / "ws"
    (_repo(ws) / "docs" / "ROADMAP.md").write_text(_ROADMAP, encoding="utf-8")
    pack = focus_pack.pack_for("DemoRepo", ws)
    assert "Roadmap (active milestone M1: Ship the pack):" in pack
    assert "- M1.1: Write the module (M)" in pack
    assert "M1.2" not in pack                       # needs M1.1 - not ready
    for label in ("Direction", "Knowledge:", "Recently landed:", "Lessons:"):
        assert label not in pack


def test_the_direction_section_renders_all_six_answers(tmp_path):
    ws = tmp_path / "ws"
    (_repo(ws) / "docs" / "DIRECTION.md").write_text(_DIRECTION_FULL, encoding="utf-8")
    pack = focus_pack.pack_for("DemoRepo", ws)
    assert "Direction:" in pack
    assert "purpose: Keep dispatches informed" in pack
    assert "stakes: low" in pack
    assert "unanswered: none - all six answered" in pack   # render's own summary line


def test_the_direction_section_names_the_next_unanswered_question(tmp_path):
    ws = tmp_path / "ws"
    (_repo(ws) / "docs" / "DIRECTION.md").write_text(_DIRECTION_PARTIAL, encoding="utf-8")
    pack = focus_pack.pack_for("DemoRepo", ws)
    assert "Direction (1/6 answered; next unanswered is 'done_when')" in pack
    assert "What would make it finished" in pack


def test_the_knowledge_file_is_read_verbatim(tmp_path):
    ws = tmp_path / "ws"
    repo = _repo(ws)
    body = "pitfall one\n\n- pitfall two: hooks run on docs-only changes"
    (repo / "docs" / "KNOWLEDGE.md").write_text(body, encoding="utf-8")
    pack = focus_pack.pack_for("DemoRepo", ws)
    assert f"Knowledge:\n{body}" in pack


def test_recently_landed_lists_the_five_newest_done_titles(tmp_path):
    ws = tmp_path / "ws"
    repo = _repo(ws)
    for i in range(6):
        _directive(repo, f"D{i}_Directive.md", f"Landed number {i}", mtime=1000.0 + i)
    _directive(repo, "Live_Directive.md", "Still queued", status="Queued",
               mtime=9999.0)                       # newest of all, but not Done
    pack = focus_pack.pack_for("DemoRepo", ws)
    landed = pack.split("Recently landed:\n", 1)[1]
    assert [line[2:] for line in landed.splitlines()] == [
        "Landed number 5", "Landed number 4", "Landed number 3",
        "Landed number 2", "Landed number 1"]
    assert "Landed number 0" not in pack            # only the newest five
    assert "Still queued" not in pack


def test_lessons_render_through_the_seam(tmp_path):
    ws = tmp_path / "ws"
    _repo(ws)
    seams = _seams(lessons_for=lambda repo, root: "Refused (`DemoRepo/X`): rm scratch - denied")
    pack = focus_pack.pack_for("DemoRepo", ws, seams=seams)
    assert "Lessons:\nRefused (`DemoRepo/X`): rm scratch - denied" in pack


def test_a_base_without_the_lessons_module_still_builds_the_pack(tmp_path, monkeypatch):
    """lessons.py is a sibling directive's deliverable; its absence is an
    ImportError _lessons_for swallows, not a failure."""
    monkeypatch.setitem(sys.modules, "agentflow_loop.lessons", None)
    ws = tmp_path / "ws"
    (_repo(ws) / "docs" / "ROADMAP.md").write_text(_ROADMAP, encoding="utf-8")
    pack = focus_pack.pack_for("DemoRepo", ws)
    assert "Roadmap" in pack and "Lessons:" not in pack


def test_every_section_absent_source_contributes_nothing(tmp_path):
    """A broken source fails soft: the rest of the pack still renders."""
    ws = tmp_path / "ws"
    repo = _repo(ws)
    (repo / "docs" / "DIRECTION.md").write_text(_DIRECTION_FULL, encoding="utf-8")
    seams = _seams(roadmap_load=lambda root: (_ for _ in ()).throw(OSError("gone")),
                   directive_files=lambda root: (_ for _ in ()).throw(OSError("gone")))
    pack = focus_pack.pack_for("DemoRepo", ws, seams=seams)
    assert "Direction:" in pack
    for label in ("Roadmap", "Knowledge:", "Recently landed:"):
        assert label not in pack


# --- the cap drops whole sections, lowest priority first -----------------------

def test_lessons_drops_first_then_recently_landed(tmp_path):
    ws = tmp_path / "ws"
    _full_fixture(ws)
    seams = _seams(lessons_for=lambda repo, root: "past failure lessons " * 10)
    full = focus_pack.pack_for("DemoRepo", ws, max_chars=100000, seams=seams)
    for label in ("Roadmap", "Direction", "Knowledge:", "Recently landed:", "Lessons:"):
        assert label in full

    trimmed = focus_pack.pack_for("DemoRepo", ws, max_chars=len(full) - 5, seams=seams)
    assert "Lessons:" not in trimmed
    for label in ("Roadmap", "Direction", "Knowledge:", "Recently landed:"):
        assert label in trimmed


def test_the_roadmap_is_kept_longest(tmp_path):
    ws = tmp_path / "ws"
    _full_fixture(ws)
    seams = _seams(lessons_for=lambda repo, root: "lessons " * 50)
    pack = focus_pack.pack_for("DemoRepo", ws, max_chars=120, seams=seams)
    assert pack.startswith("Roadmap")
    for label in ("Direction", "Knowledge:", "Recently landed:", "Lessons:"):
        assert label not in pack


def test_the_drop_order_is_never_out_of_sequence(tmp_path):
    """Survivors are always a prefix of the build order: Direction is never
    kept while Knowledge is dropped, and so on."""
    ws = tmp_path / "ws"
    _full_fixture(ws)
    seams = _seams(lessons_for=lambda repo, root: "lessons " * 50)
    order = ("Roadmap", "Direction", "Knowledge:", "Recently landed:", "Lessons:")
    for cap in (60, 200, 400, 700, 1500):
        pack = focus_pack.pack_for("DemoRepo", ws, max_chars=cap, seams=seams)
        present = [i for i, label in enumerate(order) if label in pack]
        assert present == list(range(len(present))), (cap, pack)
        assert len(pack) <= cap


def test_a_lone_oversized_section_clips_on_a_boundary_never_mid_word(tmp_path):
    ws = tmp_path / "ws"
    repo = _repo(ws)
    long_steps = "\n".join(
        f"      - id: M1.{i}\n        title: a reasonably long step title {i}\n"
        f"        kind: feature\n        size: S\n        status: pending"
        for i in range(1, 8))
    (repo / "docs" / "ROADMAP.md").write_text(
        "# Roadmap\n\n```yaml roadmap\nstatus: approved\nmilestones:\n"
        "  - id: M1\n    title: Ship the pack\n    status: active\n    exit: []\n"
        f"    steps:\n{long_steps}\n```\n", encoding="utf-8")
    pack = focus_pack.pack_for("DemoRepo", ws, max_chars=120)
    assert len(pack) <= 120
    full = focus_pack.pack_for("DemoRepo", ws, max_chars=100000)
    assert full.startswith(pack)
    assert full[len(pack)] in "\n "                  # the cut was at a boundary
