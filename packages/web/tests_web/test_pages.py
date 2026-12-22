from agentflow_web import pages

TOKEN = "t0k"
HOME = {"generated_at": "2026-09-21 13:40",
        "focus": {"name": "AgentFlow", "next": "Ship web", "waiting": ["DNS"],
                  "queue": [{"status": "Review", "repo": "AgentFlow", "file": "X.md", "title": "X"}]},
        "attention": [{"sev": "warn", "who": "Alpha", "text": "2 uncommitted files"}],
        "waiting": [{"kind": "proposal", "label": "P2", "text": "park Alpha?", "actions": ["yes P2", "no P2"]},
                    {"kind": "blocked", "label": "3", "text": "Stuck <thing>", "actions": ["retry 3", "drop 3"]},
                    {"kind": "roadmap", "label": "", "text": "roadmap awaiting approval: Beta",
                     "actions": ["approve roadmap Beta"]},
                    {"kind": "todo", "label": "", "text": "DNS record", "actions": []}],
        "tiers": [{"tier": "active", "label": "Active", "count": 4}]}


def test_layout_has_the_nav_and_marks_the_active_page():
    html = pages.layout("T", "<p>x</p>", "/queue", flash="done")
    for href in ("/", "/#focus", "/#attention", "/#waiting", "/#projects", "/#queue",
                 "/#chat", "/#sessions", "/#brief", "/runs", "/budget", "/work",
                 "/collective"):
        assert f'href="{href}"' in html
    assert 'href="/#queue" aria-current="page"' in html and '<p class="flash">done</p>' in html


def test_dashboard_shows_focus_and_action_buttons_with_the_token():
    html = pages.dashboard({"home": HOME}, TOKEN)
    assert "AgentFlow" in html and "Ship web" in html
    assert html.count('name="token" value="t0k"') >= 5           # yes/no P2, retry/drop 3, approve
    assert 'value="yes P2"' in html and 'value="retry 3"' in html
    assert 'value="approve roadmap Beta"' in html and "roadmap awaiting approval: Beta" in html
    assert "Stuck &lt;thing&gt;" in html and "<thing>" not in html  # escaped


def test_dashboard_renders_every_panel_with_its_anchor():
    d = {"home": HOME,
         "projects": {"tiers": [{"tier": "active", "label": "Active", "projects": [
             {"name": "Zeta", "what": "", "next": "", "waiting_count": 0, "days": 1,
              "flags": []}]}]},
         "queue": {"groups": [{"status": "Review", "label": "In review", "items": [
             {"repo": "R", "file": "F.md", "title": "T", "assigned": "devin",
              "branch": "", "number": ""}]}]},
         "chat": {"messages": [{"ts": "13:00", "who": "you", "text": "hi"}], "busy": False},
         "sessions": [{"name": "Claude", "agent": "claude", "kind": "terminal",
                       "url": "http://127.0.0.1:7681", "up": True}],
         "brief": {"lines": ["line one"]}}
    html = pages.dashboard(d, TOKEN)
    for anchor in ("focus", "attention", "waiting", "projects", "queue", "chat",
                   "sessions", "brief"):
        assert f'id="{anchor}"' in html
    assert "<iframe" not in html                        # sessions cards never embed panes
    assert 'action="/act"' in html and 'name="back" value="/#chat"' in html


def test_dashboard_filter_params_reach_the_projects_panel():
    d = {"projects": {"tiers": [{"tier": "active", "label": "Active", "projects": [
        {"name": "Zeta", "what": "", "next": "", "waiting_count": 0, "days": 1, "flags": []},
        {"name": "Beta", "what": "", "next": "", "waiting_count": 0, "days": 2, "flags": []}]}]}}
    html = pages.dashboard(d, TOKEN, q="bet")
    assert "Beta" in html and "Zeta" not in html
    assert 'action="/#projects"' in html and 'value="bet"' in html


def test_dashboard_action_buttons_return_to_their_panel_anchor():
    d = {"home": HOME, "queue": {"groups": [{"status": "Review", "label": "In review",
         "items": [{"repo": "R", "file": "F.md", "title": "T", "assigned": "devin",
                    "branch": "", "number": ""}]}]}}
    html = pages.dashboard(d, TOKEN)
    assert 'name="back" value="/#waiting"' in html       # the waiting actions
    assert 'name="back" value="/#queue"' in html         # the Review item's Done button
    assert 'value="done R F.md"' in html


def test_dashboard_renders_an_empty_install():
    html = pages.dashboard({}, TOKEN)
    for anchor in ("attention", "waiting", "projects", "queue", "chat", "sessions", "brief"):
        assert f'id="{anchor}"' in html
    assert "Nothing flagged." in html and "Nothing waiting." in html
    assert "No projects match." in html


def test_projects_filters_by_tier_and_query():
    d = {"tiers": [{"tier": "active", "label": "Active", "projects": [
            {"name": "Alpha", "what": "a", "next": "", "waiting_count": 1, "days": 3, "flags": []},
            {"name": "Beta", "what": "b", "next": "", "waiting_count": 0, "days": None, "flags": [["warn", "x"]]}]},
          {"tier": "parked", "label": "Parked", "projects": [
            {"name": "Gamma", "what": "", "next": "", "waiting_count": 0, "days": 90, "flags": []}]}]}
    assert "Gamma" not in pages.projects(d, tier="active")
    html = pages.projects(d, q="bet")
    assert "Beta" in html and "Alpha" not in html
    assert 'href="/project/Alpha"' in pages.projects(d)


def test_projects_shows_repo_link_remote_only_and_waiting_pill():
    d = {"tiers": [{"tier": "active", "label": "Active", "projects": [
            {"name": "Alpha", "what": "", "next": "", "waiting_count": 2, "days": 3,
             "repo": "me/alpha", "local": True, "flags": []},
            {"name": "Orbit", "what": "", "next": "", "waiting_count": 0, "days": None,
             "repo": "", "local": False, "flags": []}]}]}
    html = pages.projects(d)
    assert 'href="https://github.com/me/alpha"' in html
    assert "remote only" in html and "2 waiting" in html
    assert "Clear" not in html
    assert "Clear" in pages.projects(d, tier="active")


def test_project_page_shows_progress_and_actions():
    d = {"name": "Alpha", "tier": "active", "what": "w", "next": "n", "waiting": ["w1"], "repos": ["Alpha"],
         "focused": False, "days": 2, "flags": [],
         "commits": [{"repo": "Alpha", "sha": "abc1234", "date": "2026-09-21", "subject": "fix it"}],
         "directives": [{"repo": "Alpha", "file": "D.md", "title": "Do", "status": "Review", "branch": "b",
                         "log": ["- 2026-09-21 · devin · In progress → Review"]}],
         "board_history": [{"sha": "def5678", "date": "2026-09-21", "subject": "board: add Alpha"}],
         "proposals": [{"label": "P1", "text": "park Alpha?"}]}
    html = pages.project(d, TOKEN)
    assert "fix it" in html and "abc1234" in html and "board: add Alpha" in html
    assert 'value="/focus Alpha"' in html and 'value="yes P1"' in html
    assert 'href="/directive/Alpha/D.md"' in html


ROADMAPS = [{"repo": "Alpha", "status": "draft", "approved": "", "errors": ["step X: bad kind"],
             "milestones": [{"id": "M1", "title": "Wire <the> thing", "status": "active",
                             "exit": [{"kind": "test", "text": "uv run pytest"},
                                      {"kind": "grep", "text": "exit in a.py"}],
                             "steps": [{"id": "M1.1", "title": "Do <it>", "kind": "fix",
                                        "status": "queued", "directive": "D_1.md",
                                        "detail": "Why."}]}]},
            {"repo": "Bare", "status": None}]


def test_project_page_renders_the_roadmap_escaped():
    d = {"name": "Alpha", "tier": "active", "what": "", "next": "", "waiting": [], "repos": ["Alpha"],
         "focused": False, "days": 1, "flags": [], "commits": [], "directives": [],
         "board_history": [], "proposals": [], "roadmaps": ROADMAPS}
    html = pages.project(d, TOKEN)
    assert "Roadmap</h2>" in html and "Wire &lt;the&gt; thing" in html and "<the>" not in html
    assert "Do &lt;it&gt;" in html and "bad kind" in html and "no roadmap" in html
    assert 'href="/directive/Alpha/D_1.md"' in html
    assert 'value="approve roadmap Alpha"' in html          # draft gets the approve button


def test_project_page_shows_step_depth_and_a_stale_badge():
    d = {"name": "Alpha", "tier": "active", "what": "", "next": "", "waiting": [], "repos": ["Alpha"],
         "focused": False, "days": 1, "flags": [], "commits": [], "directives": [],
         "board_history": [], "proposals": [],
         "roadmaps": [{"repo": "Alpha", "status": "approved", "approved": "2026-09-22 robert",
                       "errors": [], "stale": True,
                       "milestones": [{"id": "M1", "title": "m", "status": "active", "exit": [],
                                       "steps": [{"id": "M1.1", "title": "t", "kind": "fix",
                                                  "status": "pending", "directive": "",
                                                  "detail": "d", "size": "S", "value": 4,
                                                  "needs": ["M1.0", "M0.2"]}]}]}]}
    html = pages.project(d, TOKEN)
    assert "stale" in html and "size S" in html and "value 4" in html
    assert "needs M1.0, M0.2" in html


def test_project_page_roadmap_without_depth_keys_still_renders():
    # an old-format roadmap has no size/value/needs/stale - nothing breaks
    d = {"name": "Alpha", "tier": "active", "what": "", "next": "", "waiting": [], "repos": ["Alpha"],
         "focused": False, "days": 1, "flags": [], "commits": [], "directives": [],
         "board_history": [], "proposals": [], "roadmaps": ROADMAPS}
    html = pages.project(d, TOKEN)
    assert "Roadmap</h2>" in html and "Do &lt;it&gt;" in html


def test_project_page_approved_roadmap_has_no_button():
    d = {"name": "Alpha", "tier": "active", "what": "", "next": "", "waiting": [], "repos": ["Alpha"],
         "focused": False, "days": 1, "flags": [], "commits": [], "directives": [],
         "board_history": [], "proposals": [],
         "roadmaps": [{"repo": "Alpha", "status": "approved", "approved": "2026-09-22 robert",
                       "errors": [], "milestones": []}]}
    html = pages.project(d, TOKEN)
    assert "approved" in html and 'value="approve roadmap' not in html


def test_queue_links_directives_and_numbers_get_buttons():
    d = {"groups": [{"status": "Blocked", "label": "Blocked", "items": [
        {"repo": "R", "file": "F.md", "title": "T", "assigned": "devin", "branch": "b", "number": "4"}]}]}
    html = pages.queue(d, TOKEN)
    assert 'href="/directive/R/F.md"' in html and 'value="retry 4"' in html and 'value="drop 4"' in html


RUN_ROWS = [
    {"repo": "Alpha", "file": "D_Live.md", "title": "Live <work>", "status": "In progress",
     "branch": "directive/alpha-d-live", "agent": "devin", "pid": "1111",
     "started": "2026-09-22T11:00:00", "elapsed_s": 2700, "log_age_s": 4.0,
     "log": r"C:\state\dispatch_logs\a.log",
     "worktree": r"C:\Github\.worktrees\Alpha--directive-alpha-d-live",
     "worktree_exists": True, "state": "alive"},
    {"repo": "Alpha", "file": "D_Quiet.md", "title": "Quiet", "status": "In progress",
     "branch": "", "agent": "claude", "pid": "2222",
     "started": "2026-09-22T06:00:00", "elapsed_s": 20000, "log_age_s": 5400,
     "log": "b.log", "worktree": "", "worktree_exists": False, "state": "stale"},
    {"repo": "Alpha", "file": "D_Gone.md", "title": "Gone", "status": "In progress",
     "branch": "", "agent": "devin", "pid": "3333",
     "started": "2026-09-22T08:00:00", "elapsed_s": 14400, "log_age_s": 3600,
     "log": "c.log", "worktree": "", "worktree_exists": False, "state": "exited without status"},
    {"repo": "Alpha", "file": "D_Done.md", "title": "Done", "status": "Review",
     "branch": "", "agent": "devin", "pid": "4444",
     "started": "2026-09-21T08:00:00", "elapsed_s": 80000, "log_age_s": 90000,
     "log": "d.log", "worktree": "", "worktree_exists": False, "state": "exited"},
]


def test_runs_page_lists_runs_with_distinct_states_and_its_two_actions():
    html = pages.runs({"runs": RUN_ROWS}, TOKEN)
    assert 'href="/runs" aria-current="page"' in html
    assert 'href="/run/Alpha/D_Live.md"' in html          # the log-tail link
    assert 'href="/directive/Alpha/D_Live.md"' in html    # and one to the directive
    assert "pid 1111" in html and "45m" in html           # pid and elapsed
    assert "Alpha--directive-alpha-d-live" in html        # the worktree path
    for state in ("alive", "stale", "exited without status", "exited"):
        assert f'>{state}</span>' in html                  # each state its own pill
    assert "Live &lt;work&gt;" in html and "<work>" not in html
    assert "directive still In progress" in html          # the dead run's honesty note
    assert "recycled pid" in html                         # the stale run's
    # only the dead-unreported and the stale run are actionable, both through /act
    assert 'value="requeue Alpha D_Gone.md"' in html and ">Requeue</button>" in html
    assert 'value="kill Alpha D_Quiet.md"' in html and ">Kill</button>" in html
    assert html.count('action="/act"') == 2
    assert f'name="token" value="{TOKEN}"' in html and 'name="back" value="/runs"' in html
    for name in ("D_Live.md", "D_Quiet.md", "D_Done.md"):
        assert f'value="requeue Alpha {name}"' not in html
    for name in ("D_Live.md", "D_Gone.md", "D_Done.md"):
        assert f'value="kill Alpha {name}"' not in html


def test_runs_page_renders_the_empty_state():
    html = pages.runs({"runs": []}, TOKEN)
    assert "No runs recorded" in html and 'href="/run/' not in html
    assert 'action="/act"' not in html


def test_runs_pages_show_the_queue_reply_as_a_flash():
    # a refused requeue lands back on the page with the router's own words
    assert '<p class="flash">nope</p>' in pages.runs({"runs": []}, TOKEN, flash="nope")
    assert '<p class="flash">nope</p>' in pages.run(dict(RUN_ROWS[0]), TOKEN, flash="nope")


def test_run_page_shows_the_log_tail_escaped():
    d = dict(RUN_ROWS[2], log_tail="working\n<script>alert(1)</script>\nend")
    html = pages.run(d, TOKEN)
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "pid 3333" in html and 'href="/directive/Alpha/D_Gone.md"' in html
    assert 'href="/runs"' in html


def test_run_page_offers_requeue_only_when_the_run_died_without_status():
    html = pages.run(dict(RUN_ROWS[2]), TOKEN)
    assert 'value="requeue Alpha D_Gone.md"' in html and ">Requeue</button>" in html
    assert f'name="token" value="{TOKEN}"' in html
    assert 'name="back" value="/run/Alpha/D_Gone.md"' in html
    assert 'value="kill' not in html
    for row in (RUN_ROWS[0], RUN_ROWS[1], RUN_ROWS[3]):   # alive, stale, exited-with-status
        quiet = pages.run(dict(row), TOKEN)
        assert 'value="requeue' not in quiet
    for row in (RUN_ROWS[0], RUN_ROWS[3]):                # alive and exited stay read-only
        assert 'method="post"' not in pages.run(dict(row), TOKEN)


def test_run_page_offers_kill_only_when_the_run_is_stale():
    html = pages.run(dict(RUN_ROWS[1]), TOKEN)
    assert 'value="kill Alpha D_Quiet.md"' in html and ">Kill</button>" in html
    assert f'name="token" value="{TOKEN}"' in html
    assert 'name="back" value="/run/Alpha/D_Quiet.md"' in html
    assert 'value="requeue' not in html
    for row in (RUN_ROWS[0], RUN_ROWS[2], RUN_ROWS[3]):   # alive, dead, exited-with-status
        assert 'value="kill' not in pages.run(dict(row), TOKEN)


def test_queue_rows_offer_the_transition_their_status_allows():
    item = lambda name: {"repo": "R", "file": name, "title": "T", "assigned": "devin",
                         "branch": "", "number": ""}
    d = {"groups": [
        {"status": "Queued", "label": "Queued", "items": [item("Q.md")]},
        {"status": "Approved", "label": "Approved", "items": [item("A.md")]},
        {"status": "In progress", "label": "In progress", "items": [item("P.md")]},
        {"status": "Review", "label": "Review", "items": [item("V.md")]},
        {"status": "Blocked", "label": "Blocked", "items": [item("B.md")]},
    ]}
    html = pages.queue(d, TOKEN)
    assert 'value="approve R Q.md"' in html and ">Approve</button>" in html
    assert 'value="done R V.md"' in html and ">Done</button>" in html
    assert 'value="requeue R B.md"' in html and ">Requeue</button>" in html
    for name in ("A.md", "P.md"):
        assert f'value="approve R {name}"' not in html and f'value="done R {name}"' not in html
        assert f'value="requeue R {name}"' not in html


def test_directive_page_offers_its_status_transition_and_returns_there():
    d = {"repo": "R", "file": "F.md", "title": "T", "status": "Review", "text": "t", "log_tail": None}
    html = pages.directive(d, TOKEN)
    assert 'value="done R F.md"' in html and 'value="/directive/R/F.md"' in html
    assert ">Done</button>" in html and f'value="{TOKEN}"' in html
    quiet = pages.directive(dict(d, status="In progress"), TOKEN)
    assert "action_button" not in quiet and ">Done</button>" not in quiet


def test_directive_brief_work_chat_and_404():
    assert "&lt;b&gt;" in pages.directive({"repo": "R", "file": "F.md", "title": "T", "status": "Review",
                                            "text": "<b>", "log_tail": None}, TOKEN)
    assert "line one" in pages.brief({"lines": ["line one"]})
    assert "Not available: 404" in pages.work({"remotes": [{"label": "Work", "summary": None, "error": "404"}]})
    chat = pages.chat_quick({"messages": [{"ts": "13:00", "who": "you", "text": "hi"},
                                          {"ts": "13:01", "who": "claude", "text": "hello"}],
                             "busy": True}, TOKEN)
    assert "hi" in chat and "hello" in chat and 'action="/chat"' in chat
    assert 'http-equiv="refresh"' in chat               # the busy note reloads the frame
    assert "/nope" in pages.not_found("/nope")


def test_chat_renders_every_actor_and_offers_a_say_box():
    chat = pages.chat_quick({"messages": [{"ts": "1", "who": "robert", "text": "hi"},
                                    {"ts": "2", "who": "claude", "text": "hello"},
                                    {"ts": "3", "who": "devin", "text": "PR up"},
                                    {"ts": "4", "who": "tobor", "text": "noted"}],
                       "busy": False}, TOKEN)
    for who in ("robert", "claude", "devin", "tobor"):
        assert f'class="msg {who}"' in chat and f'class=who>{who}<' in chat
    assert 'action="/say"' in chat and 'name="who"' in chat      # the say-as box
    assert "setInterval" in chat                                  # the room frame repaints itself
    assert 'name="frame" value="quick"' in chat                   # a post returns to the frame


def test_dashboard_has_a_refresh_button_with_the_token():
    html = pages.dashboard({"home": HOME}, TOKEN)
    assert '<form method="post" action="/refresh"' in html and f'value="{TOKEN}"' in html


def test_dashboard_links_an_open_pr_and_still_links_a_review_item():
    d = dict(HOME, waiting=[
        {"kind": "pr", "label": "Alpha#7", "url": "https://github.com/me/Alpha/pull/7",
         "text": "PR Alpha#7: Add thing", "actions": []},
        {"kind": "review", "label": "", "text": "Directive X (Alpha / X.md)", "actions": []}])
    html = pages.dashboard({"home": d}, TOKEN)
    assert 'href="https://github.com/me/Alpha/pull/7"' in html and "open PR" in html
    assert 'href="/queue"' in html and "in review" in html


BUDGET = {"generated_at": "2026-09-21T15:30:00-04:00", "agents": [
    {"agent": "claude", "ok": False, "reason": "session limit hit", "back_at": "2026-09-21T18:20:00-04:00"},
    {"agent": "devin", "ok": True, "reason": "ok", "back_at": None, "runs_today": 6, "minutes_today": 140.2},
    {"agent": "tobor", "ok": True, "reason": "ok", "back_at": None,
     "pools": [{"provider": "openrouter", "pool": "free", "used": 812, "limit": 1088, "resets_at": "2026-09-21T20:00:00-04:00"}]}]}


def test_budget_page_says_who_is_paused_and_when_they_are_back():
    html = pages.budget(BUDGET)
    assert "paused - session limit hit, back at 18:20" in html
    assert "6 runs / 140 min today" in html and "openrouter free: 812 of 1088" in html
    assert 'aria-current="page"' in html and 'href="/budget"' in html


def test_budget_page_shows_devin_credits_and_quota():
    """Spend_Ceiling: the /budget devin row carries the metered spend alongside
    runs/minutes, and leaves them off entirely when unknown."""
    d = {"agents": [{"agent": "devin", "ok": True, "reason": "ok", "back_at": None,
                     "runs_today": 3, "minutes_today": 40.2,
                     "credits_today": 1.5, "credits_week": 8.0,
                     "quota_daily_pct": 30.0, "quota_weekly_pct": 12.0}]}
    html = pages.budget(d)
    assert "3 runs / 40 min today" in html
    assert "credits 1.5 today / 8 wk" in html
    assert "quota 30% d / 12% w" in html
    unknown = pages.budget({"agents": [
        {"agent": "devin", "ok": True, "reason": "ok", "runs_today": 3,
         "minutes_today": 40.2, "credits_today": None, "quota_daily_pct": None,
         "quota_weekly_pct": None}]})
    assert "credits" not in unknown and "quota" not in unknown


def test_budget_text_is_escaped():
    html = pages.budget({"agents": [{"agent": "claude", "ok": False, "reason": "<script>x</script>"}]})
    assert "<script>x" not in html


def test_budget_page_lists_the_plan_ledger_lines():
    d = {"agents": [{"agent": "claude", "ok": True, "reason": "ok",
                     "ledger_lines": ["5h 42% · resets 14:00",
                                      "7d 61% · resets Thu 25 Sep 15:00",
                                      "families: opus 1.0K ~80%",
                                      "top: abcdefgh opus 62%"]}]}
    html = pages.budget(d)
    for line in ("5h 42%", "7d 61%", "families: opus 1.0K ~80%", "top: abcdefgh opus 62%"):
        assert line in html


def test_dashboard_shows_the_budget_strip_only_when_measured():
    has = pages.dashboard({"home": dict(HOME, budget=BUDGET["agents"])}, TOKEN)
    assert "Budget</a></h2>" in has
    assert "Budget</a></h2>" not in pages.dashboard({"home": HOME}, TOKEN)


def test_work_page_shows_the_other_installs_budget():
    d = {"remotes": [{"label": "Work", "error": "", "summary": {
        "install": "tower", "generated_at": "t", "projects": [], "budget": ["Devin: 3 runs / 40 min today"]}}]}
    assert "Devin: 3 runs / 40 min today" in pages.work(d)


def test_collective_page_renders_one_column_per_install_and_escapes():
    now = "2026-09-22T12:00:00+00:00"
    self_doc = {"install": "personal-laptop", "label": "Laptop",
                "updated_at": "2026-09-22T11:58:00+00:00", "head": "a1b2c3d", "behind": 0,
                "servers": {"AgentFlow Web": "Running"},
                "runs": {"agentflow": [], "other_count": 0},
                "queue": {"agentflow": {"Review": ["X_Directive.md"]}, "other": {"In progress": 2}},
                "budget": ["Claude: ~40% of this window used (est.)"],
                "inflight": ["Collective status B - Devin"], "last_error": ""}
    peer_doc = {"install": "tower-b", "label": "Tower <script>",
                "updated_at": "2026-09-22T10:50:00+00:00", "head": "def4567", "behind": 2,
                "servers": {"AgentFlow Chat": "Stopped"},
                "runs": {"agentflow": [{"file": "W_Directive.md", "since": "2026-09-22T10:00"}],
                         "other_count": 1},
                "queue": {"agentflow": {}, "other": {}}, "budget": ["Devin: PAUSED"],
                "inflight": [], "last_error": "pulse failed <x>"}
    d = {"self": self_doc, "now": now, "stale_minutes": 30,
         "peers": [{"install": "tower-b", "doc": peer_doc, "error": "", "fetched_at": now},
                   {"install": "gone", "doc": None, "error": "not reachable", "fetched_at": now}]}
    html = pages.collective(d)
    assert 'href="/collective" aria-current="page"' in html
    assert "Laptop" in html and "X_Directive.md" in html and "2 other" in html
    assert "AgentFlow Web" in html and "Collective status B - Devin" in html
    assert "Tower &lt;script&gt;" in html and "<script>" not in html
    assert "QUIET" in html                       # the peer's pulse is 70 min old
    assert "W_Directive.md" in html and "def4567" in html and "2 behind" in html
    assert "pulse failed &lt;x&gt;" in html and "<x>" not in html
    assert "not reachable" in html and "gone" in html


def test_collective_page_with_nothing_published():
    html = pages.collective({"self": None, "peers": [], "now": "2026-09-22T12:00:00+00:00",
                             "stale_minutes": 30})
    assert "nothing published yet" in html


def test_collective_panel_shows_one_headroom_line_per_install():
    """The capacity block renders as the Headroom section - read off the
    published doc, never a fresh probe."""
    now = "2026-09-22T12:00:00+00:00"
    self_doc = {"install": "personal-laptop", "label": "Laptop",
                "updated_at": "2026-09-22T11:58:00+00:00",
                "capacity": {"free_ram_mb": 18432, "agents_running": 1,
                             "agents_max": 2, "notes": "service <b>9-17</b>"}}
    peer_doc = {"install": "tower-b", "label": "Tower",
                "updated_at": "2026-09-22T11:59:00+00:00",
                "capacity": {"free_ram_mb": 6144, "agents_running": 1,
                             "agents_max": 1,
                             "busy_until": "2026-09-22T17:00:00"}}
    d = {"self": self_doc, "now": now, "stale_minutes": 30,
         "peers": [{"install": "tower-b", "doc": peer_doc, "error": "",
                    "fetched_at": now}]}
    html = pages.collective(d)
    assert html.count("<h3>Headroom</h3>") == 2            # one line per install
    assert "1/2 slots" in html and "18.0 GB free" in html
    assert "busy until 17:00" in html and "1/1 slots" in html
    assert "service &lt;b&gt;9-17&lt;/b&gt;" in html        # notes escape like everything else


def test_budget_page_shows_incl_children_and_remaining_lines():
    d = dict(BUDGET, rollup={"span": "7d", "agents": [
        {"agent": "robert-claude", "self": "nothing recorded",
         "incl": "claude 150 units est. $4.50; devin 30 min est. n/a"}],
        "remaining": ["cloud-claude: remaining $209.50 of $250.00 (accrued est. $40.50)"]})
    html = pages.budget(d)
    assert "<th>incl. children</th>" in html
    assert "claude 150 units est. $4.50; devin 30 min est. n/a" in html
    assert "cloud-claude: remaining $209.50 of $250.00" in html
    assert "Agent totals" not in pages.budget(BUDGET)                  # absent = nothing shown


def test_budget_totals_are_escaped():
    html = pages.budget({"agents": [], "rollup": {"agents": [{"agent": "<b>x</b>"}],
                                                  "remaining": ["<i>y</i>"]}})
    assert "<b>x" not in html and "<i>y" not in html
