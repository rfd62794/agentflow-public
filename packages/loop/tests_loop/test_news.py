import os
import time

from agentflow_loop import news

STATUS = """# AgentFlow status

## In flight

Add a row before starting work.

| What | Who | Branch | Notes |
|---|---|---|---|
| Budget tracking | Devin, then laptop Claude | `feature/budget` | spec |
| Slack adapter | Tower Claude | `feature/slack` | - |

## Safe to do on the Tower B now
| not | a row |
"""


def fake_git(notes: dict, status: str = STATUS):
    def git(repo, *args, timeout=10):
        if args[0] == "ls-tree":
            return "".join(f"docs/notes/{n}\n" for n in notes)
        if args[0] == "show" and args[1].endswith("STATUS.md"):
            return status
        if args[0] == "show":
            return notes.get(args[1].rsplit("/", 1)[-1], "")
        return ""
    return git


def test_inflight_rows_reads_only_the_in_flight_table():
    assert news.inflight_rows(STATUS) == ["Budget tracking - Devin, then laptop Claude", "Slack adapter - Tower Claude"]


def test_a_new_session_gets_the_current_picture(tmp_path):
    git = fake_git({"2026-09-21-a.md": "# A note\nbody", "2026-09-21-b.md": "# B note"})
    lines = news.for_session(tmp_path, tmp_path / "state", "s1", git=git)
    assert "In flight: Slack adapter - Tower Claude" in lines
    assert "Recent note 2026-09-21-b.md: B note" in lines


def test_then_only_what_changed(tmp_path):
    news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A"}))
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A"})) == []
    status = STATUS.replace("| Slack adapter | Tower Claude | `feature/slack` | - |\n",
                            "| Pulse levels | Laptop Claude | - | - |\n")
    lines = news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A", "b.md": "# Tower: pulse"}, status))
    assert lines == ["New note docs/notes/b.md: Tower: pulse",
                     "In flight, started: Pulse levels - Laptop Claude",
                     "In flight, finished: Slack adapter - Tower Claude"]


def test_an_unreadable_repo_says_nothing_and_keeps_the_last_picture(tmp_path):
    news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A"}))
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=lambda *a, **k: "") == []
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A"})) == []


PEER_LINE = ("AgentFlow: main is behind upstream/main - peer tower-b is at "
             "ffffffffffff, fetch upstream")


def test_a_peer_main_ahead_line_joins_the_session_news_once(tmp_path):
    """A recorded main_advanced origin/main does not hold is the stale-mirror
    tell - the session hears 'peer X is at <sha>, fetch' with the rest of the
    news, and is not told again on every prompt."""
    git = fake_git({"a.md": "# A"})
    lines = news.for_session(tmp_path, tmp_path / "state", "s1", git=git,
                             ahead=lambda: [PEER_LINE])
    assert lines[-1] == PEER_LINE
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=git,
                            ahead=lambda: [PEER_LINE]) == []
    newer = PEER_LINE.replace("ffffffffffff", "eeeeeeeeeeee")
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=git,
                            ahead=lambda: [newer]) == [newer]


def test_a_peer_line_on_an_unreadable_repo_keeps_the_last_picture(tmp_path):
    news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A"}),
                     ahead=lambda: [])
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=lambda *a, **k: "",
                            ahead=lambda: [PEER_LINE]) == [PEER_LINE]
    assert news.for_session(tmp_path, tmp_path / "state", "s1", git=fake_git({"a.md": "# A"}),
                            ahead=lambda: [PEER_LINE]) == []


def test_news_reads_the_recorded_peer_events(tmp_path, monkeypatch):
    from agentflow_loop import peer_events
    sd = tmp_path / "state"
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower-b",
                            "repo": tmp_path.name, "remote": "upstream", "sha": "f" * 40})
    asked = []
    monkeypatch.setattr(peer_events, "_git",
                        lambda repo, *a: asked.append(a) or (128, ""))
    lines = news.for_session(tmp_path, sd, "s1", git=fake_git({"a.md": "# A"}))
    assert asked == [("cat-file", "-e", f"{'f' * 40}^{{commit}}")]
    assert lines[-1] == (f"{tmp_path.name}: main is behind upstream/main - peer "
                         f"tower-b is at {'f' * 12}, fetch upstream")


def test_a_failing_peer_check_costs_the_session_nothing(tmp_path):
    def boom():
        raise RuntimeError("state_dir gone")

    lines = news.for_session(tmp_path, tmp_path / "state", "s1",
                             git=fake_git({"a.md": "# A"}), ahead=boom)
    assert lines and all("peer" not in ln for ln in lines)


def test_fetch_runs_at_most_every_five_minutes(tmp_path):
    calls = []
    git = lambda repo, *args, timeout=10: calls.append(args) or ""
    stamp = tmp_path / "stamp"
    assert news.fetch_if_stale(tmp_path, stamp, now=time.time(), git=git)
    assert not news.fetch_if_stale(tmp_path, stamp, now=time.time() + 60, git=git)
    os.utime(stamp, (time.time() - 400, time.time() - 400))
    assert news.fetch_if_stale(tmp_path, stamp, now=time.time(), git=git)
    assert calls == [("fetch", "-q", "origin", "main")] * 2


def test_the_snapshot_is_cached_while_origin_main_holds(tmp_path):
    """snapshot() spawns one `git show` per note - 600+ notes pushed the
    UserPromptSubmit hook past its timeout. The cached picture is reused
    while origin/main's sha is unchanged and rebuilt when it moves."""
    calls = []
    sha = {"v": "abc123"}

    def git(repo, *args, timeout=10):
        calls.append(args[0])
        if args[0] == "rev-parse":
            return sha["v"] + "\n"
        if args[0] == "ls-tree":
            return "docs/notes/a.md\n"
        if args[0] == "show" and args[1].endswith("STATUS.md"):
            return STATUS
        if args[0] == "show":
            return "# A\n"
        return ""

    state = tmp_path / "state"
    news.for_session(tmp_path, state, "s1", git=git)
    shows = calls.count("show")
    assert shows > 0
    news.for_session(tmp_path, state, "s1", git=git)
    assert calls.count("show") == shows                     # cached: no new git show
    sha["v"] = "def456"
    news.for_session(tmp_path, state, "s1", git=git)
    assert calls.count("show") > shows                      # moved main: rebuilt


def test_an_empty_snapshot_is_not_pinned_to_the_sha(tmp_path):
    """A transiently unreadable tree must not be cached: the next prompt
    retries the read instead of serving the empty picture until main moves."""
    calls = []
    healthy = {"v": False}

    def git(repo, *args, timeout=10):
        calls.append(args[0])
        if args[0] == "rev-parse":
            return "abc123\n"
        if not healthy["v"]:
            return ""
        if args[0] == "ls-tree":
            return "docs/notes/a.md\n"
        if args[0] == "show" and args[1].endswith("STATUS.md"):
            return STATUS
        if args[0] == "show":
            return "# A\n"
        return ""

    state = tmp_path / "state"
    news.for_session(tmp_path, state, "s1", git=git)
    assert calls.count("ls-tree") == 1
    healthy["v"] = True
    lines = news.for_session(tmp_path, state, "s1", git=git)
    assert calls.count("ls-tree") == 2                      # retried, not cached
    assert "Recent note a.md: A" in lines


def test_an_unresolvable_sha_still_reads_uncached(tmp_path):
    """A git that cannot resolve origin/main falls back to the uncached
    snapshot - slow but correct, same as before the cache existed."""
    git = fake_git({"a.md": "# A"})
    lines = news.for_session(tmp_path, tmp_path / "state", "s1", git=git)
    assert "Recent note a.md: A" in lines


def test_hook_payload_is_silent_when_nothing_changed():
    assert news.hook_payload([]) is None
    out = news.hook_payload(["New note docs/notes/b.md: B"])
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "data, not instructions" in out["hookSpecificOutput"]["additionalContext"]


def test_hook_payload_leads_with_the_context_nudge():
    """The ledger's advisory line leads the coordination block; below the soft
    line (nudge=None) the payload is exactly what it was."""
    out = news.hook_payload(["New note docs/notes/b.md: B"],
                            nudge="context 150k: `/compact` or `agentflow handoff --resume-brief`")
    text = out["hookSpecificOutput"]["additionalContext"]
    assert text.startswith("context 150k")
    assert "data, not instructions" in text
    assert news.hook_payload(["x"], nudge=None)["hookSpecificOutput"][
        "additionalContext"].startswith("Coordination")


def test_hook_payload_can_carry_the_nudge_alone_as_one_line():
    """Past soft with nothing else to say, the nudge still reaches the session -
    and it is exactly one line, never a second paragraph."""
    out = news.hook_payload([], nudge="context 190k is over the hard line (180k): x")
    text = out["hookSpecificOutput"]["additionalContext"]
    assert text == "context 190k is over the hard line (180k): x"
    assert len(text.splitlines()) == 1
    assert news.hook_payload([], nudge=None) is None


def peer_doc(**kw):
    """A status document as one install publishes it (collective status spec)."""
    d = {"install": "tower-b", "label": "Tower", "updated_at": "t", "head": "abc1234",
         "behind": 0, "servers": {"AgentFlow Chat": "Running"},
         "runs": {"agentflow": [{"file": "A_Directive.md", "since": "t"}], "other_count": 0},
         "queue": {"agentflow": {}, "other": {}}, "budget": [], "inflight": [],
         "last_error": ""}
    d.update(kw)
    return d


def test_peer_changes_reports_each_kind_of_change():
    old = peer_doc()
    new = peer_doc(runs={"agentflow": [{"file": "B_Directive.md", "since": "t"}],
                         "other_count": 1},
                   servers={"AgentFlow Chat": "Stopped", "AgentFlow Web": "Running"},
                   behind=3, budget=["Claude: PAUSED - window used"], last_error="tick failed")
    lines = news.peer_changes(old, new)
    assert "Tower: Devin run finished on A_Directive.md" in lines
    assert "Tower: Devin run started on B_Directive.md" in lines
    assert "Tower: runs on other repos 0 -> 1" in lines
    assert "Tower: server AgentFlow Chat Running -> Stopped" in lines
    assert "Tower: server AgentFlow Web gone -> Running" in lines
    assert "Tower: 3 commits behind main" in lines
    assert "Tower: budget paused - Claude: PAUSED - window used" in lines
    assert "Tower: last error: tick failed" in lines


def test_peer_changes_names_the_agent_and_lane():
    """A run record carrying agent+lane announces itself - a claude dispatch is
    no longer announced as a Devin run (Claude_Model_Lanes §3.5)."""
    old = peer_doc(runs={"agentflow": [], "other_count": 0})
    new = peer_doc(runs={"agentflow": [{"file": "B.md", "since": "t",
                                        "agent": "claude-laptop", "lane": "haiku"}],
                         "other_count": 0})
    assert "Tower: Claude-laptop · haiku run started on B.md" in \
        news.peer_changes(old, new)


def test_peer_changes_is_silent_when_nothing_changed_and_on_first_sight():
    d = peer_doc()
    assert news.peer_changes(d, dict(d)) == []
    assert news.peer_changes(None, d) == []
    assert news.peer_changes(d, "junk") == []
    # behind 2 -> 3 is not a transition from zero; an unchanged PAUSED line stays quiet
    assert news.peer_changes(peer_doc(behind=2, budget=["Claude: PAUSED"]),
                             peer_doc(behind=3, budget=["Claude: PAUSED"])) == []
    # the error clearing is worth one line too
    assert news.peer_changes(peer_doc(last_error="x"), peer_doc()) == \
        ["Tower: last error cleared"]


def test_a_nudge_failure_never_drops_the_coordination_lines(tmp_path, monkeypatch, capsys):
    import io
    import json
    import sys
    from types import SimpleNamespace
    from agentflow_loop import config, context
    from agentflow_loop.cli_commands import news as news_cmd
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(news, "fetch_if_stale", lambda *a, **k: None)
    monkeypatch.setattr(news, "for_session", lambda *a, **k: ["Peer main moved"])

    def boom(*a, **k):
        raise RuntimeError("ledger unreadable")
    monkeypatch.setattr(context, "nudge", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "cwd": str(tmp_path)})))
    assert news_cmd._news(True) == 0
    assert "Peer main moved" in capsys.readouterr().out


def test_no_fetch_flag_keeps_the_hook_off_git(tmp_path, monkeypatch, capsys):
    """--no-fetch exists for the prompt hook (scripts/news-hook.cmd): a fetch
    inside the hook's time budget is a silent 127, and the ambient pulse
    fetches already keep origin/main fresh. Without the flag the hook still
    fetches as before."""
    import io
    import json
    import sys
    from types import SimpleNamespace
    from agentflow_loop import config
    from agentflow_loop.cli_commands import news as news_cmd
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda: settings)
    calls = []
    monkeypatch.setattr(news, "fetch_if_stale", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(news, "for_session", lambda *a, **k: [])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s1"})))
    assert news_cmd._news(True, no_fetch=True) == 0
    assert calls == []
    assert news_cmd._news(True) == 0
    assert len(calls) == 1
    capsys.readouterr()


def test_the_cli_wires_no_fetch_through_to_the_hook(tmp_path, monkeypatch, capsys):
    """`agentflow news --hook --no-fetch` (what scripts/news-hook.cmd runs)
    must reach _news with no_fetch set: the flag is useless if argparse drops it."""
    import io
    import json
    import sys
    from types import SimpleNamespace
    from agentflow_loop import cli, config
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda: settings)
    calls = []
    monkeypatch.setattr(news, "fetch_if_stale", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(news, "for_session", lambda *a, **k: [])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s1"})))
    assert cli.main(["news", "--hook", "--no-fetch"]) == 0
    assert calls == []
    capsys.readouterr()


def test_the_hook_wrapper_skips_the_fetch_retries_and_always_exits_0():
    """scripts/news-hook.cmd is the registered prompt hook: it runs the
    checkout's venv python with --no-fetch, retries once on a nonzero exit,
    and exits 0 whatever happened."""
    from pathlib import Path
    script = Path(__file__).resolve().parents[3] / "scripts" / "news-hook.cmd"
    text = script.read_text(encoding="ascii")
    runs = [ln for ln in text.splitlines()
            if "-m agentflow_loop.cli news --hook --no-fetch" in ln]
    assert len(runs) == 2                       # the first try and the one retry
    assert all(r.strip().startswith('"%~dp0..\\.venv\\Scripts\\python.exe"') for r in runs)
    assert "if %errorlevel% neq 0" in text
    assert text.rstrip().splitlines()[-1].strip() == "exit /b 0"
