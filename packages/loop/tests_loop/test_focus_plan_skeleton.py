"""focus --plan's roadmap skeleton (Focus_Command_Directive §3b): titles are
whole sentences, cut only at a word boundary and never above 90 characters -
the RFDGameStudio hand-run sliced at 120 mid-word - and the merged ROADMAP.md
always passes roadmap.validate before it is written."""

from pathlib import Path

from agentflow_board import roadmap
from agentflow_loop.focus_plan import skeleton


def _repo(ws: Path, name: str = "DemoRepo") -> Path:
    path = ws / name
    (path / "docs" / "directives").mkdir(parents=True)
    return path


def test_skeleton_titles_are_whole_sentences_under_90_chars():
    bullet = ("This is a very long done_when bullet whose title would be cut "
              "somewhere in the middle of a word if the cap were enforced by a "
              "naive character slice, which is what the hand-run did.")
    additions = skeleton.build("DemoRepo",
                               {"done_when": [bullet, "Short goal stays whole."]},
                               None)
    titles = [m["title"] for m in additions] \
        + [s["title"] for m in additions for s in m["steps"]]
    assert all(len(t) <= 90 for t in titles)
    long_title = additions[1]["title"]
    assert long_title.endswith("...")
    assert bullet[len(long_title) - 3] == " "          # the cut was at a boundary
    assert additions[2]["title"] == "Short goal stays whole."


def test_skeleton_validates_with_roadmap_validate(tmp_path):
    ws = tmp_path / "ws"
    repo = _repo(ws)
    additions = skeleton.build(
        "DemoRepo",
        {"done_when": ["Build the first feature.", "Fix the long-standing bug."]},
        None)
    assert len(additions) == 3                          # M0 plus one per bullet
    assert additions[0]["status"] == "done"
    assert additions[0]["steps"][0]["status"] == "done"
    assert additions[1]["status"] == "active"
    assert additions[2]["status"] == "pending"
    assert additions[1]["steps"][1]["needs"] == [additions[1]["steps"][0]["id"]]
    new, err = skeleton.render(repo, "DemoRepo", None, additions)
    assert err is None
    assert roadmap.validate(new) == []
    assert "status: draft" in new
    assert additions[1]["steps"][0]["kind"] == "feature"   # "build" keyword
    assert additions[2]["steps"][0]["kind"] == "fix"       # "fix"/"bug" keyword
    assert all(s["size"] in ("S", "M", "L") for m in additions for s in m["steps"])
