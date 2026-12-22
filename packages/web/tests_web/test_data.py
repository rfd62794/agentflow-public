"""The data loaders build each page's dict from a temporary install: board file,
board-snapshot.json, a scanned workspace, the decisions file, the brief and web-chat.jsonl."""

import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_web import data


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", *args],
                          check=True, capture_output=True, text=True).stdout


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path.parent, "init", "-q", "-b", "main", str(path))
    return path


def directive_md(title: str, status: str, extra_log: str = "") -> str:
    return f"""# {title}

Directive body for {title}.

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | {status} |
| Assigned to | devin |
| Branch | directive/{title.lower().replace(" ", "-")} |
| Base branch | main |

**Status log**
- 2026-09-21 13:00 · robert-claude · none → Queued — queued for the test
- 2026-09-21 13:05 · dispatcher · Queued → In progress — dispatched devin{extra_log}
<!-- queue:end -->
"""


ROADMAP_MD = """# Roadmap: Alpha

```yaml roadmap
status: draft
approved: ""
reviewed: "2020-01-01"
replan_after_days: 14
milestones:
  - id: M1
    title: Wire <the> thing
    status: active
    exit:
      - test: "uv run pytest"
      - file: "agentflow.py"
      - grep: {path: "a.py", pattern: "exit"}
    steps:
      - id: M1.1
        title: Do the step
        kind: fix
        size: S
        value: 3
        needs: []
        status: queued
        directive: "Step_Directive.md"
        detail: Why it matters.
        accept:
          - test: "uv run pytest"
```
"""


def make_install(tmp_path: Path) -> SimpleNamespace:
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    state.mkdir(parents=True)

    alpha = git_repo(ws / "Alpha")
    ddir = alpha / "docs" / "directives"
    ddir.mkdir(parents=True)
    (ddir / "D_Review.md").write_text(directive_md("Review work", "Review"), encoding="utf-8")
    (ddir / "D_Blocked.md").write_text(
        directive_md("Blocked work", "Blocked",
                     "\n- 2026-09-21 14:00 · devin · In progress → Blocked — a tool call was refused"),
        encoding="utf-8")
    git(alpha, "add", ".")
    git(alpha, "commit", "-q", "-m", "init")
    (alpha / "code.py").write_text("x = 1\n", encoding="utf-8")
    git(alpha, "add", ".")
    git(alpha, "commit", "-q", "-m", "second commit")

    pulse = git_repo(ws / "ProtectedLists")
    pdir = pulse / "docs" / "directives"
    pdir.mkdir(parents=True)
    (pdir / "P_Review.md").write_text(directive_md("Protected work", "Review"), encoding="utf-8")
    git(pulse, "add", ".")
    git(pulse, "commit", "-q", "-m", "init")

    (alpha / "docs" / "ROADMAP.md").write_text(ROADMAP_MD, encoding="utf-8")
    git(alpha, "add", ".")
    git(alpha, "commit", "-q", "-m", "draft roadmap")
    bare = git_repo(ws / "Bare")                      # a repo with no ROADMAP.md
    (bare / "b.py").write_text("b = 1\n", encoding="utf-8")
    git(bare, "add", ".")
    git(bare, "commit", "-q", "-m", "init")

    board_repo = tmp_path / "boardrepo"
    board_repo.mkdir()
    git(tmp_path, "init", "-q", "-b", "main", str(board_repo))
    board_file = board_repo / "projects.yaml"
    board_file.write_text(
        "# the board\nfocus: Alpha\nprojects:\n"
        f"  - name: Alpha\n    tier: active\n    path: {alpha.as_posix()}\n"
        "    what: the alpha project\n    next: Ship web\n    waiting: [DNS record]\n",
        encoding="utf-8")
    git(board_repo, "add", ".")
    git(board_repo, "commit", "-q", "-m", "board: add Alpha")
    with board_file.open("a", encoding="utf-8") as fh:
        fh.write(f"  - name: Beta\n    tier: parked\n    repos: [{bare.name}]\n")
    git(board_repo, "add", ".")
    git(board_repo, "commit", "-q", "-m", "board: add Beta")

    (state / "board-snapshot.json").write_text(json.dumps({
        "generated_at": "2026-09-21 13:40",
        "rows": [{"name": "Alpha", "days": 3, "flags": [["warn", "2 uncommitted files"]]},
                  {"name": "Beta", "days": 90, "flags": []}],
        "proposals": [["P1", "park Alpha? no commit for 40 days", "Alpha"],
                       ["P2", "park Beta? no commit for 90 days", "Beta"],
                       ["P5", "new project Gamma: parked or active? (reply tier P<n> parked|active)", "Gamma"]],
        "notes": [["warn", "3 active projects - over the limit"]],
    }), encoding="utf-8")
    (state / "brief.md").write_text(
        "- [2026-09-21 12:00] cli: first thing\n- [2026-09-21 13:00] cli: latest thing\n",
        encoding="utf-8")
    (state / "web-chat.jsonl").write_text(
        '{"ts": "13:00", "who": "you", "text": "hi"}\n'
        "{broken json\n"
        '{"ts": "13:01", "who": "claude", "text": "hello"}\n',
        encoding="utf-8")

    return SimpleNamespace(
        workspace=ws, state_dir=state, board_file=board_file,
        brief_file=state / "brief.md", decisions_file=state / "decisions.json",
        protected=frozenset({"ProtectedLists"}),
        board_remotes=[{"label": "Work", "repo": "Org/Agents", "ref": "board-summary",
                        "path": "board-summary.json", "gh_user": "u"}],
    )


def test_home_has_the_focus_proposals_with_actions_and_the_blocked_item(tmp_path):
    s = make_install(tmp_path)
    h = data.home(s)
    assert h["generated_at"] == "2026-09-21 13:40"
    assert h["focus"]["name"] == "Alpha" and h["focus"]["next"] == "Ship web"
    assert h["focus"]["waiting"] == ["DNS record"]
    assert {q["file"] for q in h["focus"]["queue"]} == {"D_Review.md", "D_Blocked.md"}
    p1 = next(w for w in h["waiting"] if w["kind"] == "proposal" and w["label"] == "P1")
    assert p1["actions"] == ["yes P1", "no P1"]
    p5 = next(w for w in h["waiting"] if w["label"] == "P5")
    assert p5["actions"] == ["tier P5 parked", "tier P5 active"]
    blocked = next(w for w in h["waiting"] if w["kind"] == "blocked")
    n = blocked["label"]
    assert blocked["actions"] == [f"retry {n}", f"drop {n}"] and "Blocked work" in blocked["text"]
    assert any(w["kind"] == "review" and w["actions"] == [] for w in h["waiting"])
    assert any(w["kind"] == "todo" and w["text"] == "Alpha: DNS record" for w in h["waiting"])
    assert any(a["sev"] == "warn" and a["who"] == "Alpha" for a in h["attention"])
    assert {t["tier"]: t["count"] for t in h["tiers"]} == {"active": 1, "parked": 1}


def test_home_lists_a_draft_roadmap_with_the_approve_action(tmp_path):
    s = make_install(tmp_path)
    waiting = data.home(s)["waiting"]
    rm = next(w for w in waiting if w["kind"] == "roadmap")
    assert rm["text"] == "roadmap awaiting approval: Alpha"
    assert rm["actions"] == ["approve roadmap Alpha"]
    assert len([w for w in waiting if w["kind"] == "roadmap"]) == 1   # Bare has no ROADMAP.md


def test_dashboard_aggregates_the_six_page_dicts(tmp_path):
    s = make_install(tmp_path)
    s.web = SimpleNamespace(panes=[])
    d = data.dashboard(s)
    assert set(d) == {"home", "projects", "queue", "chat", "brief", "sessions"}
    assert d["home"]["focus"]["name"] == "Alpha"
    assert d["projects"]["tiers"] and d["queue"]["groups"]
    assert d["chat"]["messages"] and d["brief"]["lines"][0].endswith("latest thing")
    assert d["sessions"] == []


def test_queue_groups_statuses_and_never_shows_protected(tmp_path):
    s = make_install(tmp_path)
    q = data.queue(s)
    assert [g["status"] for g in q["groups"]] == ["Queued", "Approved", "In progress", "Review", "Blocked"]
    groups = {g["status"]: g for g in q["groups"]}
    review = groups["Review"]["items"]
    assert [i["file"] for i in review] == ["D_Review.md"]
    blocked = groups["Blocked"]["items"][0]
    assert blocked["file"] == "D_Blocked.md" and blocked["number"] == "1"
    assert review[0]["number"] == "2" and review[0]["assigned"] == "devin"
    assert all(i["repo"] != "ProtectedLists" for g in q["groups"] for i in g["items"])


def test_project_has_commits_directives_with_logs_and_board_history(tmp_path):
    s = make_install(tmp_path)
    p = data.project(s, "Alpha")
    assert p["name"] == "Alpha" and p["tier"] == "active" and p["focused"] is True
    assert p["days"] == 3 and p["flags"] == [["warn", "2 uncommitted files"]]
    assert p["repos"] == ["Alpha"] and p["waiting"] == ["DNS record"]
    assert len(p["commits"]) == 3 and p["commits"][0]["subject"] == "draft roadmap"
    assert p["commits"][0]["repo"] == "Alpha" and p["commits"][0]["sha"]
    review = next(d for d in p["directives"] if d["file"] == "D_Review.md")
    assert review["status"] == "Review" and review["branch"].startswith("directive/")
    assert any("Queued → In progress" in line for line in review["log"])
    assert {d["file"] for d in p["directives"]} == {"D_Review.md", "D_Blocked.md"}
    assert [h["subject"] for h in p["board_history"]] == ["board: add Alpha"]
    assert p["proposals"] == [{"label": "P1", "text": "park Alpha? no commit for 40 days"}]
    assert data.project(s, "Nope") is None


def test_project_carries_the_roadmap_and_flags_a_missing_one(tmp_path):
    s = make_install(tmp_path)
    [rm] = data.project(s, "Alpha")["roadmaps"]
    assert rm["repo"] == "Alpha" and rm["status"] == "draft" and rm["errors"] == []
    assert rm["stale"] is True                     # reviewed 2020-01-01, long past 14 days
    [m] = rm["milestones"]
    assert (m["id"], m["status"]) == ("M1", "active") and "the" in m["title"]
    assert [x["kind"] for x in m["exit"]] == ["test", "file", "grep"]
    assert m["exit"][2]["text"] == "exit in a.py"
    [step] = m["steps"]
    assert (step["id"], step["kind"], step["status"], step["directive"]) == \
        ("M1.1", "fix", "queued", "Step_Directive.md")
    assert (step["size"], step["value"], step["needs"]) == ("S", 3, [])
    assert data.project(s, "Beta")["roadmaps"] == [{"repo": "Bare", "status": None}]


def test_projects_groups_tiers_with_snapshot_days_and_flags(tmp_path):
    s = make_install(tmp_path)
    tiers = {t["tier"]: t for t in data.projects(s)["tiers"]}
    alpha = tiers["active"]["projects"][0]
    assert alpha["name"] == "Alpha" and alpha["days"] == 3 and alpha["waiting_count"] == 1
    assert alpha["flags"] == [["warn", "2 uncommitted files"]]
    assert tiers["parked"]["projects"][0] == {
        "name": "Beta", "what": "", "next": "", "waiting_count": 0, "days": 90, "flags": [],
        "repo": "", "local": False, "children": []}


def test_projects_dedupes_a_name_repeated_in_the_board(tmp_path):
    """An auto-added untriaged row left behind when a project was registered by hand
    must not show twice - the first (canonical) entry wins."""
    s = make_install(tmp_path)
    with s.board_file.open("a", encoding="utf-8") as fh:
        fh.write("  - name: Alpha\n    tier: untriaged\n    repo: me/Alpha\n")
    tiers = {t["tier"]: t for t in data.projects(s)["tiers"]}
    names = [p["name"] for t in tiers.values() for p in t["projects"]]
    assert names.count("Alpha") == 1 and "untriaged" not in tiers


def test_projects_sorts_each_tier_attention_first(tmp_path):
    s = make_install(tmp_path)
    with s.board_file.open("a", encoding="utf-8") as fh:
        fh.write(f"  - name: Gamma\n    tier: active\n    path: {(s.workspace / 'Bare').as_posix()}\n")
    actives = data.projects(s)["tiers"][0]["projects"]
    # Alpha carries a warn flag; clean Gamma sorts after it even though Alpha's
    # commit is older.
    assert [p["name"] for p in actives] == ["Alpha", "Gamma"]


def test_directive_returns_its_text_and_hides_protected_repos(tmp_path):
    s = make_install(tmp_path)
    d = data.directive(s, "Alpha", "D_Review.md")
    assert d["status"] == "Review" and d["title"] == "Review work" and "Directive body" in d["text"]
    assert data.directive(s, "ProtectedLists", "P_Review.md") is None
    assert data.directive(s, "Alpha", "Missing.md") is None


def _ago(now: datetime, **kw) -> str:
    """A runs.jsonl `started` stamp `kw` before now - naive local, as record_run writes it."""
    return (now - timedelta(**kw)).replace(tzinfo=None).isoformat(timespec="seconds")


def _run_logs(tmp_path: Path) -> tuple[Path, Path, Path]:
    log_dir = tmp_path / "dlogs"
    log_dir.mkdir()
    fresh = log_dir / "fresh.log"
    fresh.write_text("still working\n", encoding="utf-8")
    quiet = log_dir / "quiet.log"
    quiet.write_text("old output\n", encoding="utf-8")
    old = time.time() - 7200
    os.utime(quiet, (old, old))                              # untouched for two hours
    return log_dir, fresh, quiet


def test_runs_reads_runs_jsonl_and_marks_the_watchdog_states(tmp_path, monkeypatch):
    from directive_queue_mcp import config

    s = make_install(tmp_path)
    ddir = s.workspace / "Alpha" / "docs" / "directives"
    (ddir / "D_Running.md").write_text(directive_md("Running work", "In progress"), encoding="utf-8")
    (ddir / "D_Quiet.md").write_text(directive_md("Quiet work", "In progress"), encoding="utf-8")
    (ddir / "D_Gone.md").write_text(directive_md("Gone work", "In progress"), encoding="utf-8")
    log_dir, fresh, quiet = _run_logs(tmp_path)
    now = datetime.now().astimezone()
    recs = [
        {"repo": "Alpha", "file": "D_Running.md", "agent": "devin", "pid": 11,
         "started": _ago(now, minutes=45), "log": str(fresh)},
        {"repo": "Alpha", "file": "D_Quiet.md", "agent": "claude", "pid": 22,
         "started": _ago(now, hours=3), "log": str(quiet)},
        {"repo": "Alpha", "file": "D_Gone.md", "agent": "devin", "pid": 33,
         "started": _ago(now, hours=4), "log": str(fresh)},
        {"repo": "Alpha", "file": "D_Review.md", "agent": "devin", "pid": 44,
         "started": _ago(now, hours=5), "log": str(quiet)},
        {"repo": "ProtectedLists", "file": "P_Review.md", "agent": "devin", "pid": 55,
         "started": _ago(now, hours=6), "log": str(quiet)},
    ]
    (log_dir / "runs.jsonl").write_text(
        "{broken json\n" + "".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", log_dir)

    out = data.runs(s, now=now, pid_alive=lambda pid: pid in (11, 22))

    by_file = {r["file"]: r for r in out["runs"]}
    assert "P_Review.md" not in by_file                       # protected repos never show
    live = by_file["D_Running.md"]
    assert live["state"] == "alive" and live["elapsed_s"] == 2700
    assert live["pid"] == "11" and live["agent"] == "devin"
    assert live["title"] == "Running work" and live["status"] == "In progress"
    assert live["worktree"].endswith("Alpha--running-work") and live["worktree_exists"] is False
    assert by_file["D_Quiet.md"]["state"] == "stale"          # live pid, log quiet 2 h
    assert by_file["D_Gone.md"]["state"] == "exited without status"
    assert by_file["D_Review.md"]["state"] == "exited"        # pid gone, directive moved
    assert [r["file"] for r in out["runs"]][0] == "D_Running.md"   # newest first


def test_runs_empty_when_runs_jsonl_is_absent_or_malformed(tmp_path, monkeypatch):
    from directive_queue_mcp import config

    s = make_install(tmp_path)
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "nope")
    assert data.runs(s) == {"runs": []}
    bad = tmp_path / "dlogs"
    bad.mkdir()
    (bad / "runs.jsonl").write_text("not json\n[1, 2]\n", encoding="utf-8")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", bad)
    assert data.runs(s) == {"runs": []}


def test_run_returns_the_row_and_the_log_tail(tmp_path, monkeypatch):
    from directive_queue_mcp import config

    s = make_install(tmp_path)
    ddir = s.workspace / "Alpha" / "docs" / "directives"
    (ddir / "D_Gone.md").write_text(directive_md("Gone work", "In progress"), encoding="utf-8")
    log_dir = tmp_path / "dlogs"
    log_dir.mkdir()
    log = log_dir / "run.log"
    log.write_text("x" * 3100 + "\n<script>tail</script>\n", encoding="utf-8")
    (log_dir / "runs.jsonl").write_text(json.dumps(
        {"repo": "Alpha", "file": "D_Gone.md", "agent": "devin", "pid": 9,
         "started": "2026-09-22T10:00:00", "log": str(log)}) + "\n", encoding="utf-8")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", log_dir)

    row = data.run(s, "Alpha", "D_Gone.md", pid_alive=lambda pid: False)

    assert row["state"] == "exited without status" and row["pid"] == "9"
    assert "<script>tail</script>" in row["log_tail"] and len(row["log_tail"]) <= 3025
    assert data.run(s, "Alpha", "Missing.md") is None
    assert data.run(s, "ProtectedLists", "P_Review.md") is None


def test_chat_reads_messages_and_skips_malformed_lines(tmp_path):
    s = make_install(tmp_path)
    c = data.chat(s)
    assert c["messages"] == [{"ts": "13:00", "who": "you", "text": "hi"},
                              {"ts": "13:01", "who": "claude", "text": "hello"}]
    assert c["busy"] is False


def test_work_uses_the_injected_reader(tmp_path):
    s = make_install(tmp_path)
    out = data.work(s, read_remote=lambda spec: ({"install": "tower", "projects": []}, ""))
    assert out["remotes"] == [{"label": "Work", "summary": {"install": "tower", "projects": []}, "error": ""}]
    err = data.work(s, read_remote=lambda spec: (None, "404"))
    assert err["remotes"][0]["summary"] is None and err["remotes"][0]["error"] == "404"


def test_brief_is_newest_first_and_capped(tmp_path):
    s = make_install(tmp_path)
    lines = data.brief(s)["lines"]
    assert lines[0].endswith("latest thing") and lines[-1].endswith("first thing")
    s.brief_file.write_text("\n".join(f"- line {i}" for i in range(300)), encoding="utf-8")
    assert len(data.brief(s)["lines"]) == 200 and data.brief(s)["lines"][0] == "- line 299"


def test_missing_board_and_snapshot_give_empty_pages(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    s = SimpleNamespace(workspace=ws, state_dir=tmp_path, board_file=tmp_path / "missing.yaml",
                        brief_file=tmp_path / "none.md", decisions_file=tmp_path / "decisions.json",
                        protected=frozenset(), board_remotes=[])
    h = data.home(s)
    assert h["focus"] is None and h["generated_at"] == "" and h["waiting"] == []
    assert data.projects(s) == {"tiers": []}
    assert data.project(s, "Alpha") is None
    assert data.brief(s) == {"lines": []}
    assert data.chat(s) == {"messages": [], "busy": False}


def test_collective_reads_own_doc_and_caches_peers(tmp_path):
    s = make_install(tmp_path)
    s.collective = {"peers": [{"install": "tower-b", "repo": "Org/AgentFlow",
                             "ref": "status/tower-b", "gh_user": "u"},
                            {"install": "gone", "repo": "Org/AgentFlow",
                             "ref": "status/gone", "gh_user": "u"}],
                    "stale_minutes": 30}
    (s.state_dir / "collective.json").write_text(
        json.dumps({"fingerprint": "x", "doc": {"install": "personal-laptop", "label": "Laptop"}}),
        encoding="utf-8")
    now = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
    peer_doc = {"install": "tower-b", "label": "Tower", "updated_at": now.isoformat()}
    d = data.collective(s, now=now, seams={"fetch": lambda spec: peer_doc if spec["install"] == "tower-b" else None})
    assert d["self"]["label"] == "Laptop"
    assert d["peers"] == [
        {"install": "tower-b", "doc": peer_doc, "error": "", "fetched_at": now.isoformat()},
        {"install": "gone", "doc": None, "error": "not reachable", "fetched_at": now.isoformat()}]
    assert d["now"] == now.isoformat() and d["stale_minutes"] == 30

    no_self = data.collective(s, now=now, seams={"fetch": lambda spec: None})
    (s.state_dir / "collective.json").unlink()
    assert data.collective(s, now=now, seams={"fetch": lambda spec: None})["self"] is None
    assert no_self["peers"][1]["doc"] is None


def test_budget_reads_what_the_tick_wrote_and_home_carries_it(tmp_path):
    import json
    s = make_install(tmp_path)
    assert data.budget(s) == {"generated_at": "", "agents": []}
    (s.state_dir / "budget-status.json").write_text(json.dumps(
        {"generated_at": "2026-09-21T15:30:00-04:00", "agents": [{"agent": "devin", "ok": True}]}), encoding="utf-8")
    assert data.budget(s)["agents"] == [{"agent": "devin", "ok": True}]
    assert data.home(s)["budget"] == [{"agent": "devin", "ok": True}]


def test_home_lists_open_prs_from_the_refresh_cache(tmp_path):
    s = make_install(tmp_path)
    assert not any(w["kind"] == "pr" for w in data.home(s)["waiting"])     # no cache yet
    (s.state_dir / "open-prs.json").write_text(json.dumps({
        "generated_at": "2026-09-23T12:00:00+00:00",
        "prs": [{"project": "Alpha", "repo": "me/Alpha", "number": 7, "title": "Add thing",
                 "url": "https://github.com/me/Alpha/pull/7", "branch": "feat/thing",
                 "author": "devin", "draft": True},
                {"project": "", "repo": "me/Beta", "number": 2, "title": "no url", "url": ""},
                "not a dict"],
    }), encoding="utf-8")
    prs = [w for w in data.home(s)["waiting"] if w["kind"] == "pr"]
    assert len(prs) == 1                                  # the url-less and non-dict rows drop out
    pr = prs[0]
    assert pr["label"] == "Alpha#7" and pr["url"] == "https://github.com/me/Alpha/pull/7"
    assert pr["text"] == "PR Alpha#7: Add thing (draft)" and pr["actions"] == []


def test_a_mass_deletion_pr_lands_under_needs_attention(tmp_path):
    s = make_install(tmp_path)
    (s.state_dir / "open-prs.json").write_text(json.dumps({
        "generated_at": "2026-09-23T12:00:00+00:00",
        "prs": [{"project": "Alpha", "repo": "me/Alpha", "number": 9, "title": "first",
                 "url": "https://github.com/me/Alpha/pull/9", "branch": "wip",
                 "author": "devin", "draft": False, "deleted_files": 3812,
                 "deletion_note": "mass deletion: 3812 of 3823 files (99.7%)"},
                {"project": "Beta", "repo": "me/Beta", "number": 2, "title": "fine",
                 "url": "https://github.com/me/Beta/pull/2", "branch": "b",
                 "author": "devin", "draft": False, "deleted_files": 3}],
    }), encoding="utf-8")
    h = data.home(s)
    hit = h["attention"][0]                        # crit sorts ahead of the warns
    assert hit["sev"] == "crit" and hit["who"] == "Alpha"
    assert hit["text"] == "PR Alpha#9: mass deletion: 3812 of 3823 files (99.7%)"
    assert not any("Beta#2" in a["text"] for a in h["attention"])
    assert any(w["kind"] == "pr" and w["label"] == "Alpha#9" for w in h["waiting"])


def test_open_prs_degrades_to_empty_on_bad_json(tmp_path):
    s = make_install(tmp_path)
    (s.state_dir / "open-prs.json").write_text("{broken", encoding="utf-8")
    assert not any(w["kind"] == "pr" for w in data.home(s)["waiting"])


def test_budget_carries_the_rollup_when_the_tick_wrote_one(tmp_path):
    import json
    s = make_install(tmp_path)
    (s.state_dir / "budget-status.json").write_text(json.dumps(
        {"generated_at": "t", "agents": [], "rollup": {"remaining": ["x: remaining $1.00"]}}),
        encoding="utf-8")
    assert data.budget(s)["rollup"] == {"remaining": ["x: remaining $1.00"]}
