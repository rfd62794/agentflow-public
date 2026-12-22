"""agentflow work-desk: collect with fake seams on a temp workspace, risk flags, the
decisions file, the JSON shape, the HTML fragment and --no-network."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop.work_desk import (collect, decisions, harness, index, queue_facts,
                                      render_html, render_text, repo_facts)
from agentflow_loop.work_desk.model import QueueFacts, RepoEntry
from agentflow_loop.work_desk.seams import Seams

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=-5)))

REPOS_MD = """# Repo Index

## Alpha tools

| Repo | What it is |
|---|---|
| `clean-repo` | A **clean** repo that does one thing. |
| `dirty-repo` | Wraps a
  second line of text. |

## Other tools

| `locked` | The protected one. |
"""


def _status(branch, upstream=None, ab="+0 -0", dirty=0):
    lines = ["# branch.oid abc", f"# branch.head {branch}"]
    if upstream:
        lines += [f"# branch.upstream {upstream}", f"# branch.ab {ab}"]
    lines += [f"1 .M N... 100644 100644 100644 a b f{i}.txt" for i in range(dirty)]
    return "\n".join(lines) + "\n"


class FakeGit:
    def __init__(self, repos):
        self.repos, self.calls = repos, []

    def __call__(self, repo, *args):
        self.calls.append((Path(repo).name, args))
        spec = self.repos.get(Path(repo).name, {})
        a = args[0]
        if a == "status":
            return 0, spec.get("status", _status("main", "origin/main"))
        if a == "log":
            return 0, f"{spec.get('last', '2026-11-30T09:00:00-05:00')}\x1ffix: a thing\n"
        if a == "symbolic-ref":
            return 128, ""
        if a == "show-ref":
            return (0 if args[-1] == "refs/heads/main" else 1), ""
        if a == "rev-list":
            return 0, f"{spec.get('ahead_of_base', 0)}\n"
        if a == "remote" and args[1] == "get-url":
            return 0, f"git@github.com:org/{Path(repo).name}.git\n"
        return 1, ""


def _row(repo, name, label, log=(), base=None):
    return SimpleNamespace(repo=repo, path=Path(f"docs/directives/{name}.md"), title=name,
                           queue_label=label, queue_log=tuple(log), base_branch=base,
                           last_modified=(NOW - timedelta(days=40)).timestamp())


@pytest.fixture
def world(tmp_path):
    ws = tmp_path / "ws"
    names = ["clean-repo", "dirty-repo", "locked", "skipme"]
    for n in names:
        (ws / n).mkdir(parents=True)
    (ws / "Agents").mkdir()
    (ws / "Agents" / "REPOS.md").write_text(REPOS_MD, encoding="utf-8")
    git = FakeGit({"dirty-repo": {"status": _status("feat/x", None, dirty=12),
                                  "last": "2026-09-01T09:00:00-05:00", "ahead_of_base": 6}})
    gh_calls = []

    def gh(*args):
        gh_calls.append(args)
        slug = args[args.index("--repo") + 1]
        prs = [{"number": 1, "title": "t", "updatedAt": "2026-10-01T00:00:00Z", "isDraft": False}]
        return json.dumps(prs if slug.endswith("dirty-repo") else [])

    rows = [_row("dirty-repo", "A", "Blocked"), _row("dirty-repo", "B", "Review"),
            _row("clean-repo", "C", "Done"), _row("locked", "D", "Blocked")]
    seams = Seams(git=git, gh=gh, scan=lambda w: rows,
                  discover=lambda w: [ws / n for n in names],
                  read_text=lambda p: Path(p).read_text(encoding="utf-8") if Path(p).exists() else None,
                  now=lambda: NOW)
    settings = SimpleNamespace(protected=frozenset({"locked"}), exclude_repos=("skipme",),
                               work_desk={"themes": {"clean-repo": "Mapped"}},
                               board_file=None, state_dir=tmp_path / "state")
    dpath = tmp_path / "decisions.toml"
    dpath.write_text('[[decision]]\nid="d1"\ntitle="Pick one"\nurgency="high"\n', encoding="utf-8")
    probes = SimpleNamespace(live_runs=lambda: {"live": 2}, budget_text=lambda: "5h 10%\n7d 3%",
                             autopilot=lambda: "autopilot=off")
    return SimpleNamespace(ws=ws, git=git, gh_calls=gh_calls, seams=seams, settings=settings,
                           dpath=dpath, probes=probes)


def _desk(w, **kw):
    kw.setdefault("network", True)
    return collect.collect(w.settings, workspace=w.ws, seams=w.seams,
                           decisions_path=w.dpath, probes=w.probes, **kw)


def test_collect_three_repos_clean_dirty_protected(world):
    desk = _desk(world)
    by = {r.name: r for r in desk.repos}
    assert set(by) == {"clean-repo", "dirty-repo", "locked"}
    assert [s["name"] for s in desk.skipped] == ["skipme"]
    clean, dirty, locked = by["clean-repo"], by["dirty-repo"], by["locked"]
    assert clean.flags == [] and clean.risk == "ok" and clean.dirty == 0
    assert clean.purpose == "A clean repo that does one thing." and clean.theme == "Mapped"
    assert dirty.theme == "Alpha tools" and "second line" in dirty.purpose
    assert dirty.branch == "feat/x" and dirty.upstream is None and dirty.dirty == 12
    assert dirty.ahead_of_base == 6 and dirty.last_commit_days > 60
    assert [p["number"] for p in dirty.prs] == [1] and dirty.pr_slug == "org/dirty-repo"
    assert dirty.queue.counts == {"Blocked": 1, "Review": 1}
    assert locked.hands_off and locked.queue is None and locked.prs is None
    assert locked.risk == "info"


def test_risk_flags(world):
    dirty = {r.name: r for r in _desk(world).repos}["dirty-repo"]
    codes = {f.code for f in dirty.flags}
    assert codes == {"stale-prs", "no-upstream", "very-dirty", "blocked", "old-review"}
    assert dirty.risk == "warn"
    cfg = dict(repo_facts.DEFAULTS, blocked_crit=1)
    assert any(f.severity == "crit" for f in repo_facts.derive_flags(dirty, cfg))


def test_hands_off_is_never_probed_beyond_local_git(world):
    _desk(world)
    assert all("locked" not in " ".join(c) for c in world.gh_calls)
    locked_git = [args[0] for name, args in world.git.calls if name == "locked"]
    assert set(locked_git) <= {"status", "log", "symbolic-ref", "show-ref", "rev-list"}
    assert "remote" not in locked_git


def test_no_network_skips_gh(world):
    desk = _desk(world, network=False)
    assert world.gh_calls == []
    dirty = {r.name: r for r in desk.repos}["dirty-repo"]
    assert dirty.prs is None and "no-network" in dirty.prs_note
    assert desk.summary()["open_prs"] is None
    assert "stale-prs" not in {f.code for f in dirty.flags}


def test_gh_failure_is_a_finding(world):
    world.seams.gh = lambda *a: None
    desk = _desk(world)
    assert any("gh pr list failed" in f.text for f in desk.findings)


def test_decisions_parse_good_and_malformed():
    good, fnd = decisions.parse('[[decision]]\nid="a"\ntitle="T"\nstatus="decided"\n'
                                'decided_on=2026-12-01\nlinks=["x"]\n')
    assert fnd == [] and good[0].decided_on == "2026-12-01" and good[0].urgency == "normal"
    bad, fnd = decisions.parse("[[decision]\nid=")
    assert bad == [] and fnd[0].severity == "warn" and "malformed" in fnd[0].text
    mixed, fnd = decisions.parse('[[decision]]\nid="a"\ntitle="T"\n[[decision]]\nid="a"\n'
                                 'title="dup"\n[[decision]]\nid="b"\ntitle="x"\nstatus="nope"\n'
                                 '[[decision]]\ntitle="no id"\n')
    assert [d.id for d in mixed] == ["a"] and len(fnd) == 3
    none, fnd = decisions.parse(None)
    assert none == [] and fnd[0].severity == "info"


def test_malformed_decisions_file_never_crashes_collect(world):
    world.dpath.write_text("not [valid toml", encoding="utf-8")
    desk = _desk(world)
    assert desk.decisions == [] and any("malformed" in f.text for f in desk.findings)


def test_shipped_decisions_file_parses():
    path = Path(__file__).resolve().parents[3] / "docs" / "work_desk" / "decisions.toml"
    items, findings = decisions.parse(path.read_text(encoding="utf-8"))
    assert findings == [] and items and items[0].status == "open"


def test_json_shape_round_trips(world):
    data = json.loads(json.dumps(_desk(world).to_dict()))
    assert set(data) == {"schema", "generated_at", "workspace", "network", "summary", "themes",
                         "attention", "repos", "decisions", "harness", "findings", "skipped"}
    assert data["summary"]["repos"] == 3 and data["summary"]["hands_off"] == 1
    assert data["summary"]["blocked_rows"] == 1
    assert [d["id"] for d in data["decisions"]["open"]] == ["d1"]
    assert data["harness"]["live_runs"] == {"live": 2}
    assert data["harness"]["autopilot"] == "autopilot=off"
    assert data["harness"]["budget_lines"] == ["5h 10%", "7d 3%"]
    repo = next(r for r in data["repos"] if r["name"] == "dirty-repo")
    assert repo["open_prs"] == 1 and repo["queue"]["blocked"][0]["row"] == "A"
    assert {t["name"] for t in data["themes"]} == {"Mapped", "Alpha tools", "Other tools"}


def test_html_is_a_self_contained_fragment(world):
    world.dpath.write_text('[[decision]]\nid="x"\ntitle="<script>alert(1)</script>"\n'
                           'detail="see https://example.com/p"\nlinks=["https://evil.test/a"]\n',
                           encoding="utf-8")
    html = render_html.render(_desk(world))
    assert html.startswith("<title>") and "<style>" in html
    for tag in ("<html", "<head", "<body"):
        assert tag not in html
    assert not re.search(r"<script|<link|<img|<iframe|@import|url\(|src=|href=", html, re.I)
    assert "prefers-color-scheme" in html and ':root[data-theme="dark"]' in html
    assert "overflow-x:auto" in html and "<script>alert" not in html
    assert "&lt;script&gt;" in html
    for name in ("clean-repo", "dirty-repo", "locked", "Alpha tools", "Mapped"):
        assert name in html


def test_html_has_no_external_url_for_normal_data(world):
    html = render_html.render(_desk(world))
    assert "http://" not in html and "https://" not in html


def test_text_summary(world):
    out = render_text.render(_desk(world))
    assert "repos 3" in out and "dirty-repo" in out and "d1" in out


def test_repos_md_parser_and_purpose_fallback(tmp_path):
    idx = index.parse_repos_md(REPOS_MD)
    assert idx["locked"] == ("The protected one.", "Other tools")
    assert idx["dirty-repo"][0] == "Wraps a second line of text."
    (tmp_path / "README.md").write_text("# Title\n\nThis project does a useful thing.\n",
                                        encoding="utf-8")
    read = lambda p: Path(p).read_text(encoding="utf-8") if Path(p).exists() else None  # noqa
    assert index.purpose_for("zzz", tmp_path, idx, read) == "This project does a useful thing."


def test_theme_precedence():
    idx = {"r": ("x", "Heading")}
    assert index.theme_for("r", board={"r": "Board"}, config_map={"r": "Cfg"}, index=idx) == "Board"
    assert index.theme_for("r", board={}, config_map={"r": "Cfg"}, index=idx) == "Cfg"
    assert index.theme_for("r", board={}, config_map={}, index=idx) == "Heading"
    assert index.theme_for("q", board={}, config_map={}, index=idx) == "Other"


def test_board_theme_field():
    text = "projects:\n  - name: P\n    path: C:\\Github\\Repo1\n    theme: Ops\n    repos: [Repo2]\n"
    assert index.board_themes(text) == {"Repo1": "Ops", "Repo2": "Ops", "P": "Ops"}
    with pytest.raises(ValueError):
        index.board_themes("a: [unclosed")


def test_queue_facts_ages_and_old_review():
    log = ["2026-11-01 10:00 · bot · Queued → Review — built"]
    rows = [_row("r", "old", "Review", log), _row("r", "new", "Review",
                                                   [f"{NOW:%Y-%m-%d} 08:00 · bot · A → Review"]),
            _row("r", "blk", "Blocked"), _row("r", "legacy", "Unknown (legacy)", base="dev")]
    q = queue_facts.build(rows, now=NOW, review_days=14)
    assert q.old_review == 1 and q.oldest_review[0]["row"] == "old"
    assert q.oldest_review[0]["days"] >= 32 and q.blocked[0]["days"] >= 39
    assert q.code_line() == "R2 B1 L1"


def test_review_pile_reads_stored_triage(tmp_path):
    repo = RepoEntry("a", queue=QueueFacts(counts={"Review": 3},
                                           oldest_review=[{"row": "x", "days": 9}]))
    (tmp_path / harness.TRIAGE_FILE).write_text(
        json.dumps([{"label": "needs-pr"}, {"label": "needs-pr"}, {"label": "merge-ready"}]),
        encoding="utf-8")
    read = lambda p: Path(p).read_text(encoding="utf-8") if Path(p).exists() else None  # noqa
    pile, fnd = harness.review_pile([repo], tmp_path, read)
    assert pile["triage"] == {"merge-ready": 1, "needs-pr": 2} and pile["rows"] == 3 and fnd == []
    pile, fnd = harness.review_pile([repo], tmp_path / "none", read)
    assert pile["triage"] is None and fnd[0].severity == "info"


def test_harness_probe_failure_is_a_finding(world):
    def boom():
        raise RuntimeError("nope")
    world.probes.budget_text = boom
    desk = _desk(world)
    assert any("budget_text unavailable" in f.text for f in desk.findings)
    assert desk.harness.live_runs == {"live": 2}


def test_bad_config_values_are_findings(world):
    world.settings.work_desk = {"stale_days": "x", "exclude": "nope"}
    desk = _desk(world)
    assert sum(f.where == "config" for f in desk.findings) == 2


def test_cli_registered_and_dispatches(world, monkeypatch, capsys):
    from agentflow_loop import cli_registry
    from agentflow_loop.cli_commands import work_desk
    assert "work-desk" in cli_registry.VERBS and cli_registry.load("work-desk") is work_desk
    monkeypatch.setattr(work_desk, "load_settings", lambda: world.settings)
    from agentflow_loop.work_desk import seams as seams_mod
    monkeypatch.setattr(seams_mod, "real", lambda network=True: world.seams)
    out = world.ws.parent / "out" / "desk.html"
    args = SimpleNamespace(json=True, html=str(out), repo_root=str(world.ws), no_network=True,
                           decisions=str(world.dpath))
    assert work_desk.dispatch(args) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["repos"] == 3
    assert out.read_text(encoding="utf-8").startswith("<title>")


def test_decisions_non_string_fields_are_findings_not_crashes():
    text = ('decision = ["not a table", 3]\n') 
    items, fnd = decisions.parse(text)
    assert items == [] and len(fnd) == 2 and all(f.severity == "warn" for f in fnd)
    text = ('[[decision]]\nid="a"\ntitle="T"\nurgency=["high"]\n'
            '[[decision]]\nid="b"\ntitle="T"\nstatus={x=1}\n'
            '[[decision]]\nid="c"\ntitle="T"\nurgency={x=1}\n'
            '[[decision]]\nid=["d"]\ntitle="T"\n'
            '[[decision]]\nid="e"\ntitle=5\n'
            '[[decision]]\nid="f"\ntitle="T"\ndecided_on=[1]\n'
            '[[decision]]\nid="g"\ntitle="T"\nlinks="x"\n'
            '[[decision]]\nid="ok"\ntitle="fine"\n')
    items, fnd = decisions.parse(text)
    assert [d.id for d in items] == ["ok"] and len(fnd) == 7


def test_budget_reads_only_the_cached_picture(tmp_path):
    calls = []

    class FakeSpend:
        def cached(self, settings):
            calls.append("cached")
            return {"rollup": {"remaining": ["claude: 40 left"]}}

        def refresh(self, *a, **k):
            calls.append("refresh")

        def current(self, *a, **k):
            calls.append("current")

        def text(self, *a, **k):
            calls.append("text")

    out = harness.cached_budget_text(SimpleNamespace(), FakeSpend(), render=lambda p: "5h 10%")
    assert out == "5h 10%\nremaining budgets:\nclaude: 40 left" and calls == ["cached"]

    class Empty(FakeSpend):
        def cached(self, settings):
            calls.append("cached")
            return None

    calls.clear()
    assert harness.cached_budget_text(SimpleNamespace(), Empty()) == "budget: no cached reading"
    assert calls == ["cached"]


def test_real_budget_probe_no_network_does_no_refresh_or_writes(tmp_path, monkeypatch):
    from agentflow_loop import spend
    state = tmp_path / "state"
    state.mkdir()
    refreshed = []
    monkeypatch.setattr(spend, "refresh", lambda *a, **k: refreshed.append(1))
    monkeypatch.setattr(spend, "current", lambda *a, **k: refreshed.append(1))
    monkeypatch.setattr(spend, "text", lambda *a, **k: refreshed.append(1))
    settings = SimpleNamespace(state_dir=state)
    monkeypatch.setattr(spend, "status_file", lambda s: state / "budget-status.json")
    before = sorted(p.name for p in tmp_path.rglob("*"))
    probes = harness.default_probes(settings)
    assert probes.budget_text() == "budget: no cached reading"
    assert refreshed == [] and sorted(p.name for p in tmp_path.rglob("*")) == before


def test_hands_off_repo_readme_is_never_read(world):
    (world.ws / "locked" / "README.md").write_text("# T\n\nA readme line that is long enough.\n",
                                                   encoding="utf-8")
    (world.ws / "clean-repo" / "README.md").write_text("# T\n\nA readme line that is long enough.\n",
                                                       encoding="utf-8")
    read_paths = []
    real = world.seams.read_text
    world.seams.read_text = lambda p: (read_paths.append(Path(p)), real(p))[1]
    desk = _desk(world)
    assert not any(p.parent.name == "locked" for p in read_paths)
    assert {r.name: r for r in desk.repos}["locked"].purpose == "The protected one."
