"""Tower pilot (Cloud_Agents_Tower_Pilot_Directive WP1-WP5): the review-only
gate, the PR classifier, the spend meter, the read-only prompt, verdict-only
ingest, the review launch and the pilot's doctor/beat surfaces. All offline:
injected seams, a fake HttpClient, tmp install state.
"""

import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, config
from agentflow_loop.cloud_agents import (
    adapter as cloud, dispatch_launch, doctor_rows, ingest,
    lane, pilot, prompt, pulse_line, session_watch)
from agentflow_loop.cloud_agents.meters import Reading
from agentflow_loop.cloud_agents.settings import (
    CloudSettings, DevinCaps, PilotCaps)
from agentflow_loop.cloud_agents.settings import load as cloud_load
from agentflow_loop.cloud_agents.http import Response
from tests_loop.test_cloud_spawn_live import (
    FakeClient, KEY, ON, ORG, _args, _install, _no_real_http, _repo, _rows)
import agentflow_loop.cloud_agents.spawn_live as spawn_live_mod

NOW = datetime.now().astimezone()

PILOT = """
[cloud_agents.pilot]
allowed_repos = ["rfd62794/R"]
allowed_pr_classes = ["docs", "tests"]
max_acu_per_day = 6
max_acu_per_month = 40
max_prs_per_day = 3
"""


def _cfg(**over):
    base = dict(enabled=True, dry_run=False,
                devin=DevinCaps(max_concurrent=1, max_per_day=10,
                                max_quota_pct=60),
                pilot=PilotCaps(allowed_repos=("rfd62794/AgentFlow",),
                                max_acu_per_day=6, max_acu_per_month=40,
                                max_prs_per_day=3, configured=True))
    base.update(over)
    return CloudSettings(**base)


def _seams(**over):
    base = dict(now=lambda: NOW,
                kill_file_exists=lambda: False,
                rows=lambda: [],
                devin_reading=lambda: Reading(
                    True, {"daily_pct": 31, "weekly_pct": 12,
                           "overage_usd": 0}, ""),
                claude_reading=lambda: Reading(
                    True, {"five_hour_pct": 44, "seven_day_pct": 20}, ""))
    base.update(over)
    return SimpleNamespace(**base)


def _settings(tmp_path, toml=""):
    p = tmp_path / "agentflow.toml"
    p.write_text(toml, encoding="utf-8")
    return SimpleNamespace(state_dir=tmp_path / "state",
                           dispatch_logs=tmp_path / "logs",
                           source=p, name="test", protected=frozenset())


# --- WP2: classify_pr -----------------------------------------------------------

@pytest.mark.parametrize("paths,want", [
    (["README.md"], "docs"),
    (["docs/a.md", "docs/sub/x.txt"], "docs"),
    (["a/b.md"], "docs"),
    (["tests_loop/test_x.py"], "tests"),
    (["pkg/test_foo.py"], "tests"),
    (["tests/y/test_z.py"], "tests"),
    (["README.md", "docs/a.txt"], "docs"),        # docs/** covers the .txt
    (["README.md", "notes.txt"], "other"),        # mixed -> other
    (["README.md", "tests_loop/x.py"], "other"),  # mixed -> other
    (["src/main.py"], "other"),
    (["deploy/x.sh"], "other"),
    (["a/deploy/x.sh"], "other"),
    ([".github/workflows/ci.yml"], "other"),
    (["publish/pkg.py"], "other"),
    (["install/run.sh"], "other"),
    ([".env"], "other"),
    (["x.pem"], "other"),
    (["config/credentials.json"], "other"),
    ([], "other"),
    (None, "other"),
])
def test_classify_pr_table(paths, want):
    assert pilot.classify_pr(paths) == want


def test_review_target_forms():
    assert pilot.review_target("body\nReview-PR: 123\n") == 123
    assert pilot.review_target("Review-PR: #7\n") == 7
    assert pilot.review_target(
        "Review-PR: https://github.com/a/b/pull/42\n") == 42
    assert pilot.review_target("no marker\nReview PR 5 inline") is None
    assert pilot.review_target("") is None


# --- WP2: pilot_gate -------------------------------------------------------------

def test_gate_allows_a_docs_pr_in_an_allowed_repo():
    cfg = _cfg()
    assert pilot.pilot_gate("AgentFlow", {"docs"}, cfg, frozenset()) is None
    # the acct/name form's tail matches the bare local repo name
    assert pilot.pilot_gate("AgentFlow", {"tests"}, cfg, frozenset(),
                            builder_where="local") is None


def test_gate_refusals():
    cfg = _cfg()
    assert "not in pilot.allowed_repos" in pilot.pilot_gate(
        "Other", {"docs"}, cfg, frozenset())
    assert "protected" in pilot.pilot_gate(
        "AgentFlow", {"docs"}, cfg, frozenset({"AgentFlow"}))
    assert "outside allowed_pr_classes" in pilot.pilot_gate(
        "AgentFlow", {"other"}, cfg, frozenset())
    assert "more than one class" in pilot.pilot_gate(
        "AgentFlow", {"docs", "tests"}, cfg, frozenset())
    assert "builder != verifier" in pilot.pilot_gate(
        "AgentFlow", {"docs"}, cfg, frozenset(),
        builder_where="cloud-devin")
    # an empty allowed_repos refuses everything
    assert "not in pilot.allowed_repos" in pilot.pilot_gate(
        "AgentFlow", {"docs"}, _cfg(pilot=PilotCaps(configured=True)),
        frozenset())


# --- WP2: builder_where ----------------------------------------------------------

def test_builder_where():
    from directive_queue_mcp import worktree
    rows = [
        {"repo": "AgentFlow", "file": "P__1_docs_Directive.md",
         "where": "cloud-devin", "branch": "directive/docs"},
        {"repo": "AgentFlow", "file": "X_Directive.md", "where": "local"},
        {"repo": "Other", "file": "P__1_docs_Directive.md",
         "where": "cloud-devin", "branch": "directive/docs"},
    ]
    assert pilot.builder_where("AgentFlow", "directive/docs", rows) == \
        "cloud-devin"
    # a local builder's branch derives from its file name
    assert pilot.builder_where(
        "AgentFlow", worktree.branch_name("AgentFlow", "X_Directive.md"),
        rows) == "local"
    assert pilot.builder_where("AgentFlow", "feature/x", rows) == ""
    assert pilot.builder_where("AgentFlow", "", rows) == ""


# --- WP2: spend -----------------------------------------------------------------

def _session_row(sid, started, acus=None, final=""):
    return {"where": "cloud-devin", "provider_session_id": sid,
            "started": started, "final_status": final, "acus": acus}


def test_spend_sums_day_month_and_prices_unknown_at_cap():
    today = NOW.isoformat()
    last_month = (NOW - timedelta(days=40)).isoformat()
    rows = [
        _session_row("s1", today, acus=1.5),                    # open
        _session_row("s1", today, acus=1.5, final="finished"),  # one session
        _session_row("s2", today),                              # no acus -> cap
        _session_row("s3", last_month, acus=3.0, final="finished"),
        {"where": "local", "started": today, "acus": 9.9},      # not cloud
    ]
    sp = pilot.spend(rows, NOW, session_cap=2)
    assert sp.day_acus == pytest.approx(3.5)    # 1.5 counted once + 2 (cap)
    assert sp.month_acus == pytest.approx(3.5)
    assert sp.sessions_today == 2
    sp = pilot.spend(rows, NOW - timedelta(days=40), session_cap=2)
    assert sp.day_acus == pytest.approx(3.0)    # s3's own day
    assert sp.month_acus == pytest.approx(3.0)
    assert sp.sessions_today == 1
    assert pilot.spend([], NOW, session_cap=2).day_acus == 0


# --- WP3: lane pilot reasons ------------------------------------------------------

def test_lane_pilot_reasons_collected():
    # an unconfigured pilot adds no reasons - the laptop's builder flow
    v = lane.evaluate("devin", _cfg(pilot=PilotCaps()), _seams())
    assert not any("pilot" in r for r in v.reasons)
    # a configured pilot at all-0 caps refuses everything
    v = lane.evaluate("devin",
                      _cfg(pilot=PilotCaps(
                          allowed_repos=("rfd62794/AgentFlow",),
                          configured=True)),
                      _seams())
    assert not v.allow
    for frag in ("pilot acu day", "pilot acu month", "pilot prs today"):
        assert any(frag in r for r in v.reasons), frag


def test_lane_pilot_acu_and_prs_caps(monkeypatch):
    # Pin "now" to mid-month of the real current month so "earlier this month,
    # not today" exists on any date (on the 1st-3rd, NOW - 3 days is last month).
    monkeypatch.setattr(sys.modules[__name__], "NOW", NOW.replace(day=15))
    cfg = _cfg()                                   # 6/day, 40/month, 3 prs
    # today already spent 5 of 6; one more session at cap (5) exceeds
    rows = [_session_row("s1", NOW.isoformat(), acus=5.0, final="finished")]
    v = lane.evaluate("devin", cfg, _seams(rows=lambda: rows))
    assert not v.allow and any("pilot acu day" in r for r in v.reasons)
    assert not any("pilot acu month" in r for r in v.reasons)
    # month cap: 39 spent this month + one more session at cap -> hold
    earlier_this_month = (NOW - timedelta(days=3)).isoformat()   # the 12th
    rows = [_session_row("s1", earlier_this_month, acus=39.0, final="finished")]
    v = lane.evaluate("devin", cfg, _seams(rows=lambda: rows))
    assert any("pilot acu month" in r for r in v.reasons)
    assert not any("pilot acu day" in r for r in v.reasons)
    # max_prs_per_day reached: three sessions started today
    rows = [_session_row(f"s{i}", NOW.isoformat(), final="finished")
            for i in range(3)]
    v = lane.evaluate("devin", cfg, _seams(rows=lambda: rows))
    assert not v.allow and any("pilot prs today 3/3" in r for r in v.reasons)


# --- WP3: the read-only prompt ----------------------------------------------------

def test_review_prompt_is_read_only_and_scanned():
    text = prompt.build_prompt(
        directive_text="Review-PR: 12\n\nCheck the doc change.",
        persona_text="", repo_url="https://github.com/a/R",
        base_branch="main", branch="directive/x", run_id="run-1",
        mode="review", pr=12)
    assert "Pull request: #12" in text
    assert "head branch directive/x" in text
    assert "Push nothing" in text and "create no branch" in text
    assert "open no pull request" in text and "never merge" in text
    assert "Push only to that branch" not in text
    with pytest.raises(ValueError):
        prompt.build_prompt(
            directive_text="apk_" + "x" * 8, persona_text="",
            repo_url="https://github.com/a/R", base_branch="main",
            branch="b", run_id="r", mode="review", pr=1)


# --- WP3: verdict-only ingest -----------------------------------------------------

def _handle(**over):
    fields = dict(where="cloud-devin", session_id="s1",
                  url="https://app.devin.ai/sessions/s1", run_id="r1",
                  slug="x", repo="R", branch="feature/docs",
                  created_at="", mode="review", pr=12)
    fields.update(over)
    return cloud.CloudHandle(**fields)


class _StatusLog:
    def __init__(self):
        self.calls = []

    def __call__(self, repo, file, status, expected, **kw):
        self.calls.append((status, expected, kw))
        return {"status": status}


def test_review_ingest_needs_no_branch_probe():
    log = _StatusLog()
    probes = []
    result = ingest.ingest(
        _handle(),
        cloud.SessionStatus(state="finished",
                            structured_output={"summary": "s", "verdict": "v"}),
        probe=lambda repo, branch: probes.append((repo, branch))
        or (False, False),
        set_status=log, result_parser=ingest.contract_verdict, mode="review")
    assert result == "review" and probes == []
    [(status, expected, kw)] = log.calls
    assert status == "Review" and kw["branch"] == "feature/docs"
    assert "PR #12" in kw["note"]


def test_review_ingest_missing_verdict_blocks_with_url():
    log = _StatusLog()
    result = ingest.ingest(
        _handle(),
        cloud.SessionStatus(state="finished", structured_output=None),
        probe=lambda *a: (True, True), set_status=log,
        result_parser=ingest.contract_verdict, mode="review")
    assert result == "failed"
    [(status, _e, kw)] = log.calls
    assert status == "Blocked" and "app.devin.ai/sessions/s1" in kw["note"]


# --- WP3: the review launch -------------------------------------------------------

def test_review_launch_posts_expected_body(tmp_path, monkeypatch, capsys):
    """A docs-only PR in an allowed repo reaches the fake adapter once; the
    body has secret_ids=[], max_acu_limit, the review-mode prompt and no
    key/org text; the ledger row lands before any poll."""
    settings = _install(tmp_path, monkeypatch, extra=ON + PILOT)
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    monkeypatch.setattr(dispatch_launch, "_gh_pr_facts",
                        lambda *a: {"branch": "directive/docs",
                                    "paths": ["docs/a.md"]})
    client = FakeClient(Response(
        200, {"session_id": "devin-s1",
              "url": "https://app.devin.ai/sessions/s1"}, None))
    assert spawn_live_mod.run(_args(tmp_path, pr=12), settings,
                              client=client) == 0
    [call] = client.calls
    assert call["method"] == "POST"
    body = call["body"]
    assert body["secret_ids"] == [] and body["max_acu_limit"] == 5
    assert "Pull request: #12" in body["prompt"]
    assert "Push only" not in body["prompt"]
    captured = capsys.readouterr()
    out = json.loads(captured.out.strip().splitlines()[-1])
    assert out["mode"] == "review" and out["pr"] == 12
    assert out["branch"] == "directive/docs"
    [row] = _rows(settings.dispatch_logs)
    assert row["mode"] == "review" and row["pr"] == 12
    assert row["branch"] == "directive/docs"
    assert KEY not in captured.out + captured.err + json.dumps(body)
    assert ORG not in captured.out + captured.err + json.dumps(body)


def test_pilot_spawn_without_pr_is_refused(tmp_path, monkeypatch, capsys):
    """On a pilot install every cloud row must name a PR - a builder spawn
    refuses before anything is created."""
    settings = _install(tmp_path, monkeypatch, extra=ON + PILOT)
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient()
    assert spawn_live_mod.run(_args(tmp_path), settings, client=client) == 2
    assert "--pr" in capsys.readouterr().err
    assert client.calls == [] and _rows(settings.dispatch_logs) == []


def test_pilot_refuses_a_non_reviewable_pr(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch, extra=ON + PILOT)
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    monkeypatch.setattr(dispatch_launch, "_gh_pr_facts",
                        lambda *a: {"branch": "feature/x",
                                    "paths": ["src/app.py"]})
    client = FakeClient()
    assert spawn_live_mod.run(_args(tmp_path, pr=9), settings,
                              client=client) == 2
    assert "outside allowed_pr_classes" in capsys.readouterr().err
    assert client.calls == [] and _rows(settings.dispatch_logs) == []


def test_pilot_refuses_a_cloud_built_pr(tmp_path, monkeypatch, capsys):
    """builder != verifier: a PR whose head branch a cloud-devin session
    produced may not be reviewed by cloud-devin."""
    settings = _install(tmp_path, monkeypatch, extra=ON + PILOT)
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    monkeypatch.setattr(dispatch_launch, "_gh_pr_facts",
                        lambda *a: {"branch": "directive/docs",
                                    "paths": ["docs/a.md"]})
    logs = settings.dispatch_logs
    with open(logs / "runs.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps(
            {"repo": "R", "file": "P__1_docs_Directive.md",
             "where": "cloud-devin", "branch": "directive/docs",
             "provider_session_id": "s9", "final_status": "finished",
             "acus": 0.0, "started": NOW.isoformat()}) + "\n")
    client = FakeClient()
    assert spawn_live_mod.run(_args(tmp_path, pr=9), settings,
                              client=client) == 2
    assert "builder != verifier" in capsys.readouterr().err
    assert client.calls == []


def test_spawn_dry_run_pr_prints_the_review_request(tmp_path, monkeypatch,
                                                    capsys):
    _install(tmp_path, monkeypatch, extra=ON + PILOT)
    _repo(tmp_path / "ws")
    monkeypatch.setattr(dispatch_launch, "_gh_pr_facts",
                        lambda *a: {"branch": "directive/docs",
                                    "paths": ["docs/a.md"]})
    body = tmp_path / "body.md"
    body.write_text("review body\n", encoding="utf-8")
    rc = cli.main(["spawn", "R", "x", "--parent", "P.md",
                   "--where", "cloud-devin", "--dry-run",
                   "--body-file", str(body), "--pr", "12"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Pull request: #12" in out and "Push only" not in out
    assert "DRY RUN - nothing sent" in out
    assert KEY not in out


# --- WP3: route() is the dispatcher's single review-row place ----------------------

def test_route_pilot_prepares_review_and_refuses_plain_rows(tmp_path,
                                                          monkeypatch):
    """route() (service._dispatch's one Execute-On place) picks
    prepare_review when the pilot table is configured; a row naming no
    Review-PR refuses, the row staying as is."""
    settings = _install(tmp_path, monkeypatch, extra=ON + PILOT)
    repo_root = _repo(tmp_path / "ws")
    monkeypatch.setattr(dispatch_launch, "_load_settings", lambda: settings)
    monkeypatch.setattr(dispatch_launch, "_gh_pr_facts",
                        lambda *a: {"branch": "directive/docs",
                                    "paths": ["docs/a.md"]})
    directives = repo_root / "docs" / "directives"

    def info(text, name="X_Directive.md"):
        path = directives / name
        path.write_text(text, encoding="utf-8")
        return SimpleNamespace(repo="R", queue_name=name, path=path)

    state = SimpleNamespace(execute_on="cloud-devin", status="Approved",
                            log=(), branch=None, base_branch=None,
                            agent_type=None)
    out = dispatch_launch.route(info("# X\n\nReview-PR: 12\n"), state,
                                role="reviewer", local_hold=lambda: None)
    assert out.result is None and out.prepared is not None
    assert out.prepared.mode == "review" and out.prepared.pr == 12
    assert out.prepared.branch == "directive/docs"
    assert "Pull request: #12" in out.prepared.prompt_text

    refused = dispatch_launch.route(info("# X\n\nbuild something\n"),
                                    state, role="reviewer",
                                    local_hold=lambda: None)
    assert refused.prepared is None
    assert refused.result["status"] == "Approved"
    assert "Review-PR" in refused.result["error"]


def _explicit_builder_row(repo_root, name="X_Directive.md"):
    path = repo_root / "docs" / "directives" / name
    path.write_text("# X\n\nbuild something\n", encoding="utf-8")
    info = SimpleNamespace(repo="R", queue_name=name, path=path)
    state = SimpleNamespace(execute_on="cloud-devin", status="Approved",
                            log=(), branch=None, base_branch=None,
                            agent_type=None)
    return info, state


def test_route_explicit_roles_gate_holds_approved(tmp_path, monkeypatch):
    settings = _install(tmp_path, monkeypatch, extra=ON)
    repo_root = _repo(tmp_path / "ws")
    monkeypatch.setattr(dispatch_launch, "_load_settings", lambda: settings)
    info, state = _explicit_builder_row(repo_root)
    calls = []
    out = dispatch_launch.route(info, state, role="builder",
                                local_hold=lambda: calls.append("called"))
    why = "Execute-On cloud-devin: builder not in [cloud_agents].roles"
    assert out.result == {"error": f"held: {why}", "status": "Approved",
                          "held": [why]}
    assert out.prepared is None and calls == []


def test_route_explicit_roles_gate_allows_listed_builder(tmp_path, monkeypatch):
    extra = ON.replace("dry_run = false",
                       'dry_run = false\nroles = ["builder"]')
    settings = _install(tmp_path, monkeypatch, extra=extra)
    repo_root = _repo(tmp_path / "ws")
    monkeypatch.setattr(dispatch_launch, "_load_settings", lambda: settings)
    info, state = _explicit_builder_row(repo_root)
    out = dispatch_launch.route(info, state, role="builder",
                                local_hold=lambda: None)
    assert out.result is None
    assert out.prepared is not None


def test_route_explicit_protected_repo_keeps_old_local_answer(tmp_path, monkeypatch):
    settings = _install(tmp_path, monkeypatch, extra=ON)
    repo_root = _repo(tmp_path / "ws")
    monkeypatch.setattr(dispatch_launch, "_load_settings", lambda: settings)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset({"R"}))
    info, state = _explicit_builder_row(repo_root)
    out = dispatch_launch.route(info, state, role="builder",
                                local_hold=lambda: None)
    assert out.result is None and out.prepared is None
    assert out.note == "; where=local (protected repo)"


# --- WP3: session_watch - verdict is completion, archive follows -------------------

def test_review_row_ingests_on_verdict_without_exit(tmp_path, monkeypatch):
    """The #1063 completion rule: a still-'working' review session carrying a
    valid structured_output ingests and the session is archived so it stops
    spending."""
    settings = _install(tmp_path, monkeypatch, extra=ON + PILOT)
    log = _StatusLog()
    logs = settings.dispatch_logs
    rev_log = tmp_path / "rev.log"
    rev_log.write_text("run\n", encoding="utf-8")
    row = {"repo": "R", "file": "P__1_rev_Directive.md",
           "where": "cloud-devin", "mode": "review", "pr": 12,
           "branch": "directive/docs",
           "provider_session_id": "s1",
           "provider_url": "https://app.devin.ai/sessions/s1",
           "started": NOW.isoformat(), "log": str(rev_log)}
    with open(logs / "runs.jsonl", "w", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")
    client = FakeClient(
        Response(200, {"status": "running", "status_detail": "working",
                       "structured_output": {"summary": "s",
                                             "verdict": "v"}}, None),
        Response(200, {}, None))                     # the archive answer
    assert session_watch.run(settings, client=client, set_status=log) == 0
    [(status, expected, kw)] = log.calls
    assert status == "Review" and kw["branch"] == "directive/docs"
    assert [c["method"] for c in client.calls] == ["GET", "POST"]
    assert client.calls[1]["url"].endswith("/archive")
    rows = _rows(logs)
    assert rows[-1]["final_status"] == "finished"


# --- WP5: pilot surfaces -----------------------------------------------------------

def test_acu_line_shape_and_off_states(tmp_path):
    seams = _seams()
    # no [cloud_agents] at all: no line
    assert pulse_line.acu_line(_settings(tmp_path), seams=seams) is None
    toml = """
[cloud_agents]
enabled = true
dry_run = true
[cloud_agents.devin]
max_concurrent = 1
max_per_day = 10
max_acu_per_session = 2
[cloud_agents.pilot]
allowed_repos = ["rfd62794/R"]
max_acu_per_day = 6
max_acu_per_month = 40
max_prs_per_day = 3
"""
    line = pulse_line.acu_line(_settings(tmp_path, toml), seams=seams)
    assert line == "cloud: devin 0/1 live, 0 today, acu 0/6 day 0/40 month "\
                   "[dry-run]"
    rows = [_session_row("s1", NOW.isoformat(), acus=3.0)]
    line = pulse_line.acu_line(
        _settings(tmp_path, toml),
        seams=_seams(rows=lambda: rows, kill_file_exists=lambda: True))
    assert line == ("cloud: devin 1/1 live, 1 today, acu 3/6 day 3/40 month "
                    "[dry-run] [KILLED]")
    # enabled but no pilot table: still no line
    assert pulse_line.acu_line(_settings(tmp_path, ON), seams=seams) is None


def test_beat_report_cloud_line(tmp_path):
    """The spend line rides the optional-seam pattern: only when enabled and
    configured, never a crash on a missing seam."""
    from agentflow_loop import beat_report
    from tests_loop.test_beat_report import seams as br_seams
    from tests_loop.test_beat_report import settings as br_settings
    sm = br_seams(git=lambda repo, *a: (0, "origin\nupstream")
                  if a == ("remote",) else (0, "0\t0"),
                  cloud=lambda: "cloud: devin 0/1 live, 0 today, "
                                "acu 0/6 day 0/40 month [dry-run]")
    out = beat_report.render(br_settings(tmp_path), sm)
    assert "cloud: devin 0/1 live" in out
    # an absent seam or a None answer adds nothing
    sm = br_seams(git=lambda repo, *a: (0, "origin\nupstream")
                  if a == ("remote",) else (0, "0\t0"),
                  cloud=lambda: None)
    assert not any(line.startswith("cloud:") for line in
                   beat_report.render(br_settings(tmp_path), sm).splitlines())
    # and a seam that raises never blocks the report
    sm = br_seams(git=lambda repo, *a: (0, "origin\nupstream")
                  if a == ("remote",) else (0, "0\t0"),
                  cloud=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    out = beat_report.render(br_settings(tmp_path), sm)
    assert not any(line.startswith("cloud:") for line in out.splitlines())
    assert len(out.splitlines()) >= 6


def test_doctor_rows_pilot_findings(tmp_path):
    toml = """
[cloud_agents]
enabled = true
dry_run = true
[cloud_agents.pilot]
"""
    out = doctor_rows.rows(_settings(tmp_path, toml), seams=_seams())
    assert (False, "cloud agents: pilot allowed_repos is empty "
                   "while enabled") in out
    for key in ("max_acu_per_day", "max_acu_per_month", "max_prs_per_day"):
        assert (False, f"cloud agents: pilot {key} is 0 while enabled") in out
    # a healthy pilot makes no findings
    healthy = toml + """
allowed_repos = ["rfd62794/R"]
max_acu_per_day = 6
max_acu_per_month = 40
max_prs_per_day = 3
"""
    out = doctor_rows.rows(_settings(tmp_path, healthy), seams=_seams())
    assert not any("pilot" in msg for _ok, msg in out)


# --- WP1: settings -----------------------------------------------------------------

def test_pilot_settings_defaults_types_and_strict(tmp_path):
    from tests_loop.test_cloud_settings import _write
    # absent table: all-off defaults, not configured
    cfg = cloud_load(SimpleNamespace(source=None))
    assert cfg.pilot.configured is False and cfg.pilot.allowed_repos == ()
    assert cfg.pilot.max_acu_per_day == 0 and cfg.pilot.max_prs_per_day == 0
    # a present table parses; wrong types fall back with warnings, never raise
    cfg = cloud_load(SimpleNamespace(source=_write(tmp_path, """
[cloud_agents.pilot]
allowed_repos = "nope"
allowed_pr_classes = 5
max_acu_per_day = "x"
max_acu_per_month = -1
max_prs_per_day = 1.5
""")))
    p = cfg.pilot
    assert p.configured is True
    assert p.allowed_repos == () and p.allowed_pr_classes == ("docs", "tests")
    assert p.max_acu_per_day == 0 and p.max_acu_per_month == 0
    assert p.max_prs_per_day == 0
    assert len([w for w in cfg.warnings if "pilot" in w]) == 5
    # the strict validator takes the section and its keys
    s = config.load(_write(tmp_path, """
[cloud_agents.pilot]
allowed_repos = ["rfd62794/AgentFlow"]
allowed_pr_classes = ["docs", "tests"]
max_acu_per_day = 6
max_acu_per_month = 40
max_prs_per_day = 3
"""))
    assert not any("pilot" in w for w in s.config_warnings)
