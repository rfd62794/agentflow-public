"""Eval contract gating: the harvest-time check that a task's hidden tests only pin
an interface the directive text specifies (Eval_Harvest_Contract_Gating_Directive,
2026-09-29 - a fair trial needs the observable contract in the text the run sees)."""

from types import SimpleNamespace

import pytest

from agentflow_loop import eval_run as er
from agentflow_loop import eval_tasks as et
from agentflow_loop import verify
from directive_queue_mcp import queue_block as qb
from tests_loop.test_eval_run import Proc
from tests_loop.test_eval_tasks import CMD, commit, git, make_repo


def seams():
    return SimpleNamespace(git=verify._git, run=verify._run)


def make_gap_repo(tmp_path):
    """A merged change whose hidden tests pin `report.summary_line` and an exact
    output string - neither named by the directive text."""
    r = tmp_path / "DemoRepo"
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    st = qb.QueueState("Review", "devin", branch="directive/add-report")
    commit(r, {"calc.py": "def add(a, b):\n    return a + b\n",
               "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n",
               "conftest.py": "",
               "docs/directives/Add_Report_Directive.md":
                   "# Add reporting\n\nPrint a summary line of the numbers.\n\n"
                   + qb.render(st) + "\n"},
           "base")
    git(r, "checkout", "-q", "-b", "directive/add-report")
    commit(r, {"report.py": "def summary_line(rows):\n"
                            "    return f\"{len(rows)} rows totalling {sum(rows)} points\"\n",
               "tests/test_report.py": "from report import summary_line\n\n\n"
                                       "def test_summary():\n"
                                       "    assert summary_line([4, 6]) == "
                                       "\"2 rows totalling 10 points\"\n"},
           "report")
    git(r, "checkout", "-q", "main")
    git(r, "merge", "--no-ff", "-q", "-m",
        "Merge pull request #9 from rfd62794/directive/add-report", "directive/add-report")
    return r


@pytest.fixture
def gap_repo(tmp_path):
    return make_gap_repo(tmp_path)


@pytest.fixture
def gap_task(gap_repo, tmp_path):
    h, files = et.harvest(gap_repo, "HEAD", command=CMD, runs=1, seams=seams())
    et.write(tmp_path / "tasks", h, files)
    return tmp_path / "tasks" / h.id


def test_a_merge_whose_tests_pin_unspecified_names_lands_gap(gap_repo):
    h, files = et.harvest(gap_repo, "HEAD", command=CMD, runs=1, seams=seams())
    assert h.contract == "gap"
    assert 'contract = "gap"' in files["task.toml"]
    assert "## Contract" not in files["directive.md"]            # text untouched
    rep = et.contract_gap(files["test.patch"], files["directive.md"], files["reference.patch"])
    assert rep.missing_modules == ["report"]
    assert rep.missing_functions == ["report.summary_line"]
    assert rep.missing_literals == ["2 rows totalling 10 points"]


def test_eval_run_skips_a_gap_task_with_the_reason(gap_task):
    said = []
    assert er.select(gap_task.parent, say=said.append) == []
    assert any("contract gap" in s for s in said)
    # the override flag runs it anyway
    [t] = er.select(gap_task.parent, include_contract_gaps=True, say=lambda s: None)
    assert t["id"] == "add-report" and t["contract"] == "gap"


def test_fill_contracts_writes_the_contract_section_without_quoting_tests(gap_repo, tmp_path):
    h, files = et.harvest(gap_repo, "HEAD", command=CMD, runs=1, seams=seams(),
                          fill_contracts=True)
    assert h.contract == "gap-filled"
    section = files["directive.md"]
    assert "## Contract" in section
    assert "`report`" in section and "`summary_line(rows)`" in section
    assert "N rows totalling N points" in section                 # the masked format
    added = {ln.strip()
             for info in et._patch_files(files["test.patch"]).values()
             for ln in info["lines"]}
    for ln in section.splitlines():
        assert ln.strip() not in added or not ln.strip()          # no line copied verbatim


def test_a_directive_that_pins_the_exercised_names_is_pinned(tmp_path):
    repo = make_repo(tmp_path)
    h, files = et.harvest(repo, "HEAD", command=CMD, runs=1, seams=seams())
    assert h.contract == "pinned"
    assert "## Contract" not in files["directive.md"]
    assert 'contract = "pinned"' in files["task.toml"]


def test_a_gap_filled_task_runs_normally(gap_repo, tmp_path):
    h, files = et.harvest(gap_repo, "HEAD", command=CMD, runs=1, seams=seams(),
                          fill_contracts=True)
    et.write(tmp_path / "tasks", h, files)
    said = []
    [t] = er.select(tmp_path / "tasks", say=said.append)          # no skip
    assert not said

    def solve(cfg, text, workdir, log_path):
        assert "## Contract" in text                              # the run sees the spec
        (workdir / "report.py").write_text(
            "def summary_line(rows):\n"
            "    return f\"{len(rows)} rows totalling {sum(rows)} points\"\n",
            encoding="utf-8")
        return Proc(0)

    from tests_loop.test_eval_run import seams as run_seams
    [t] = er.run([t], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": gap_repo}, out_dir=tmp_path / "out",
                 seams=run_seams(solve), say=lambda s: None)
    assert t.resolved and t.f2p == [1, 1]


def test_recheck_annotates_without_rewriting_and_fill_rewrites(gap_task, capsys):
    task_toml = gap_task / "task.toml"
    task_toml.write_text(task_toml.read_text(encoding="utf-8").replace(
        'contract = "gap"\n', ""), encoding="utf-8")              # an unrated task

    assert et.recheck(gap_task.parent) == 0
    out = capsys.readouterr().out
    assert "add-report" in out and "gap=1" in out
    assert 'contract = "gap"' in task_toml.read_text(encoding="utf-8")
    assert "## Contract" not in (gap_task / "directive.md").read_text(encoding="utf-8")

    assert et.recheck(gap_task.parent, fill=True) == 0
    assert 'contract = "gap-filled"' in task_toml.read_text(encoding="utf-8")
    filled = (gap_task / "directive.md").read_text(encoding="utf-8")
    assert "## Contract" in filled and "summary_line" in filled
    # filling is idempotent: a second recheck keeps one section, same verdict
    assert et.recheck(gap_task.parent, fill=True) == 0
    assert filled.count("## Contract") == 1


def test_select_annotates_an_unrated_task_on_load(gap_task):
    task_toml = gap_task / "task.toml"
    task_toml.write_text(task_toml.read_text(encoding="utf-8").replace(
        'contract = "gap"\n', ""), encoding="utf-8")
    said = []
    assert er.select(gap_task.parent, say=said.append) == []
    assert 'contract = "gap"' in task_toml.read_text(encoding="utf-8")  # annotated once
