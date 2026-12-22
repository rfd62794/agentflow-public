"""beat(): levels.flow() wrapped unchanged, plus the death policy, the Review
evidence check, and needs_judgment[] (Beat_State_Machine_Directive.md)."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import accounts, beat, config, context, evidence, headless, mail_beat, mail_fold

NOW = datetime(2026, 9, 28, 10, 0)


@pytest.fixture(autouse=True)
def no_real_account_check(monkeypatch):
    """flow()'s gate refreshes a missing accounts-ok stamp in every power mode
    (accounts_stamp): every beat pass here reaches it, so no real account CLI
    may run. The fixed verdict is a failed check, so the gate skips as before."""
    monkeypatch.setattr(accounts, "check_all", lambda settings: [
        accounts.AccountCheck(True, "claude", "ok"),
        accounts.AccountCheck(False, "devin", "not signed in")])


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                protected=frozenset(), pulse=config.Pulse(), board_file=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Notes:
    def __init__(self):
        self.lines = []
    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def seams(**kw):
    """Every seam a beat pass can touch, defaulted to something harmless."""
    base = dict(
        task_state=lambda name: "Running",
        start_task=lambda name: True,
        port_open=lambda port: True,
        spawn_tick=lambda: None,
        deps=lambda settings: SimpleNamespace(
            directives=lambda: [], last_runs=lambda: {}, pid_alive=lambda pid: False),
        notifier=lambda settings: Notes(),
        enough_ram=lambda settings: (True, ""),
        snapshot=lambda settings, now: None,
        watch=lambda settings, notifier: {"ahead": {}, "behind": {}, "dead": [],
                                          "notified": False},
        scan=lambda ws: _scan(ws),
        last_runs=lambda: {},
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _scan(ws):
    from directive_queue_mcp import scanner
    return scanner.scan_workspace(ws)


def directive(ws, repo, name, status="In progress", branch="directive/x", head=None):
    """One directive file with a real queue block under <ws>/<repo>/docs/directives/."""
    (ws / repo / ".git").mkdir(parents=True, exist_ok=True)
    d = ws / repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    rows = [f"| Status | {status} |", "| Assigned to | devin |"]
    if branch:
        rows.append(f"| Branch | {branch} |")
    if head:
        rows.append(f"| Head commit | {head} |")
    text = (f"# {name}\n\n<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n" + "\n".join(rows) +
            "\n\n**Status log**\n<!-- queue:end -->\n")
    (d / name).write_text(text, encoding="utf-8")
    return d / name


def ev(repo, head, failed=0, merged_tree="abc" * 10):
    return evidence.Evidence(repo=repo, branch="directive/x", head=head,
                             base="0" * 40, merged_tree=merged_tree,
                             suite={"passed": 10, "failed": failed, "skipped": 0,
                                    "cmd": "pytest"},
                             lint={"passed": True, "cmd": "ruff"}, scope=["x.py"],
                             at=NOW.isoformat(), by="test")


def test_beat_runs_flow_and_reports_the_three_keys(tmp_path):
    st_ = s(tmp_path)
    watched = {}
    sm = seams(watch=lambda s_, n: watched.update(yes=True) or
               {"ahead": {}, "behind": {}, "dead": [], "notified": False})
    out = beat.beat(st_, NOW, seams=sm)
    flow = out["flow"]
    # flow()'s own dict, unchanged: watch ran first, autosave ran, the queue
    # gate refreshed the missing accounts-ok stamp, the check failed, and it
    # gave its skip verdict naming what failed - writing no stamp.
    assert watched["yes"] and flow["watch"]["dead"] == []
    assert "autosave" in flow
    assert flow["skipped"] == "no recent account check (account check failed: devin)"
    assert not (st_.state_dir / "accounts-ok").exists()
    assert out["needs_judgment"] == [] and out["actions_taken"] == []


def _dead_setup(tmp_path, monkeypatch, name="Dead.md", log_text="", agent="devin"):
    """A dead run the way the watch reports it: an In progress directive, a
    run record whose log carries log_text, and the seam returning its key."""
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    directive(st_.workspace, "RepoA", name, branch="directive/dead-x")
    log = tmp_path / "dispatch.log"
    log.write_text(log_text, encoding="utf-8")
    rec = {"repo": "RepoA", "file": name, "agent": agent, "pid": 4242,
           "started": NOW.isoformat(), "log": str(log)}
    monkeypatch.setattr(headless, "_death_dir", lambda: tmp_path / "dispatch_logs")
    return st_, seams(
        watch=lambda s_, n: {"ahead": {}, "behind": {},
                             "dead": [f"RepoA/{name}"], "notified": True},
        last_runs=lambda: {("repoa", name.lower()): rec})


def test_a_classified_requeue_lands_without_a_model_call(tmp_path, monkeypatch):
    st_, sm = _dead_setup(tmp_path, monkeypatch,
                          log_text="precheck: pre-check timed out; not a failure\n")
    calls = {"set_status": [], "approve": [], "nudge": []}
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "set_status",
                        lambda *a, **k: calls["set_status"].append((a, k)) or {})
    monkeypatch.setattr(service, "approve",
                        lambda *a, **k: calls["approve"].append((a, k)) or {})
    monkeypatch.setattr(service, "nudge",
                        lambda *a, **k: calls["nudge"].append((a, k)) or {})
    out = beat.beat(st_, NOW, seams=sm)
    assert out["needs_judgment"] == []
    assert calls["approve"] and calls["set_status"]
    assert not calls["nudge"]
    action = out["actions_taken"][0]
    assert action["ref"] == "RepoA/Dead.md" and action["action"] == "requeue"
    assert action["signature"] == "precheck_timeout"
    assert action["outcome"] == "requeued"
    # the death was recorded beside runs.jsonl
    assert (tmp_path / "dispatch_logs" / "death_events.jsonl").exists()


def test_a_salvage_wip_nudges_the_dead_run(tmp_path, monkeypatch):
    st_, sm = _dead_setup(
        tmp_path, monkeypatch,
        log_text="git push failed: pre-push hook rejected the work\n")
    monkeypatch.setattr(headless, "_salvage", lambda trigger: "abc1234")
    calls = {"nudge": [], "set_status": [], "approve": []}
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "nudge",
                        lambda *a, **k: calls["nudge"].append((a, k)) or {"status": "nudged"})
    monkeypatch.setattr(service, "set_status",
                        lambda *a, **k: calls["set_status"].append((a, k)) or {})
    monkeypatch.setattr(service, "approve",
                        lambda *a, **k: calls["approve"].append((a, k)) or {})
    out = beat.beat(st_, NOW, seams=sm)
    assert out["needs_judgment"] == []
    assert calls["nudge"] and not calls["set_status"] and not calls["approve"]
    assert "salvaged WIP abc1234" in calls["nudge"][0][0][2]
    assert out["actions_taken"][0]["signature"] == "prepush_hook_death"


def test_a_block_human_death_is_surfaced_not_acted_on(tmp_path, monkeypatch):
    st_, sm = _dead_setup(
        tmp_path, monkeypatch,
        log_text="run died: rejected a tool call that requires confirmation\n")
    from directive_queue_mcp import service
    called = []
    for name in ("set_status", "approve", "nudge"):
        monkeypatch.setattr(service, name, lambda *a, **k: called.append(name) or {})
    out = beat.beat(st_, NOW, seams=sm)
    kinds = [(j.kind, j.ref) for j in out["needs_judgment"]]
    assert kinds == [("dead_run_blocked", "RepoA/Dead.md")]
    assert "refused_confirmation" in out["needs_judgment"][0].reason
    assert called == [] and out["actions_taken"] == []


def test_an_unclassified_death_is_surfaced_not_acted_on(tmp_path, monkeypatch):
    st_, sm = _dead_setup(tmp_path, monkeypatch,
                          log_text="the run just stopped mid-word\n")
    # A mid-word log with a NON-zero exit record is not a silent exit (the
    # silent_exit_* signatures want exit 0 or no record): the death stays
    # unclassified and goes to a human like before.
    (tmp_path / "dispatch.log.exit.json").write_text(
        json.dumps({"pid": 4242, "exit_code": 1}), encoding="utf-8")
    from directive_queue_mcp import service
    called = []
    for name in ("set_status", "approve", "nudge"):
        monkeypatch.setattr(service, name, lambda *a, **k: called.append(name))
    out = beat.beat(st_, NOW, seams=sm)
    kinds = [(j.kind, j.ref) for j in out["needs_judgment"]]
    assert kinds == [("dead_run_unclassified", "RepoA/Dead.md")]
    assert called == [] and out["actions_taken"] == []
    # the unknown's inputs were recorded for a future seed signature
    assert (tmp_path / "dispatch_logs" / "unknown_signatures.jsonl").exists()


def test_a_review_directive_with_clean_evidence_needs_no_judgment(tmp_path):
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    head = "a" * 40
    directive(st_.workspace, "RepoA", "Clean.md", status="Review", head=head)
    evidence.write(st_.state_dir, ev("RepoA", head))
    out = beat.beat(st_, NOW, seams=seams())
    assert out["needs_judgment"] == []


def test_a_review_directive_with_no_evidence_is_surfaced(tmp_path):
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    directive(st_.workspace, "RepoA", "Never.md", status="Review", head="b" * 40)
    out = beat.beat(st_, NOW, seams=seams())
    [(j)] = out["needs_judgment"]
    assert (j.kind, j.ref) == ("review_no_evidence", "RepoA/Never.md")
    assert "never verified" in j.reason


def test_a_review_directive_with_a_failing_suite_is_surfaced(tmp_path):
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    head = "c" * 40
    directive(st_.workspace, "RepoA", "Red.md", status="Review", head=head)
    evidence.write(st_.state_dir, ev("RepoA", head, failed=2))
    out = beat.beat(st_, NOW, seams=seams())
    [(j)] = out["needs_judgment"]
    assert (j.kind, j.ref) == ("review_failed", "RepoA/Red.md")
    assert "2" in j.reason


def test_a_review_directive_without_a_head_commit_is_surfaced(tmp_path):
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    directive(st_.workspace, "RepoA", "Old.md", status="Review", head=None)
    out = beat.beat(st_, NOW, seams=seams())
    [(j)] = out["needs_judgment"]
    assert (j.kind, j.ref) == ("review_no_evidence", "RepoA/Old.md")
    assert "Head commit" in j.reason


def test_new_mail_from_the_flow_peek_becomes_judgments(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mail_beat, "peek", lambda s_: {"devin-tower": 1})
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None:
                        [{"to_name": "devin-tower", "id": 42, "from": "claude-laptop"}])
    out = beat.beat(st_, NOW, seams=seams())
    [(j)] = out["needs_judgment"]
    assert (j.kind, j.ref) == ("new_mail", "42")


def test_new_mail_is_unchanged_while_the_fold_flag_is_off(tmp_path, monkeypatch):
    """[beat] mail_fold defaults off: no fold reads, no state file, same judgments."""
    rec = {"to_name": "devin-tower", "id": 42, "from": "devin-tower",
           "kind": "fyi", "text": "ok"}
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None: [rec])

    def no_fold(*a, **k):
        raise AssertionError("mail_fold.plan ran with the flag off")
    monkeypatch.setattr(mail_fold, "plan", no_fold)
    for beat_cfg in (None, {"mail_fold": False}):
        st_ = s(tmp_path)
        st_.workspace.mkdir(parents=True, exist_ok=True)
        if beat_cfg is not None:
            st_.beat = beat_cfg
        monkeypatch.setattr(mail_beat, "peek", lambda s_: {"devin-tower": 1})
        out = beat.beat(st_, NOW, seams=seams())
        [(j)] = out["needs_judgment"]
        assert (j.kind, j.ref) == ("new_mail", "42")
        assert not (st_.state_dir / mail_fold.FOLDED_FILE).exists()


def test_known_answers_seam_is_inert_with_flags_off(tmp_path):
    """[beat] known_* flags default off: beat_known.apply returns the list
    untouched - the seam is one call, no logic (Known_Decisions_Directive)."""
    st_ = s(tmp_path)
    st_.workspace.mkdir(parents=True, exist_ok=True)
    directive(st_.workspace, "RepoA", "Never.md", status="Review", head="b" * 40)
    out = beat.beat(st_, NOW, seams=seams())
    [(j)] = out["needs_judgment"]
    assert (j.kind, j.ref) == ("review_no_evidence", "RepoA/Never.md")
    assert "never verified" in j.reason
    assert out["actions_taken"] == []


def test_beat_json_prints_the_full_shape(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    st_ = s(tmp_path, source=tmp_path / "agentflow.toml",
            dispatch_logs=tmp_path / "logs")
    st_.workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "load", lambda: st_)
    result = {"flow": {"watch": {"dead": []}},
              "needs_judgment": [beat.Judgment("review_no_evidence", "R/X.md", "none")],
              "actions_taken": []}
    monkeypatch.setattr(beat, "beat", lambda settings: result)
    assert cli.main(["beat", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert set(printed) == {"flow", "needs_judgment", "actions_taken"}
    assert printed["needs_judgment"] == [
        {"kind": "review_no_evidence", "ref": "R/X.md", "reason": "none"}]


# --- beat_brief: the capped prompt a model beat would get -----------------------


def test_beat_brief_is_empty_when_nothing_needs_judgment(tmp_path):
    st_ = s(tmp_path)
    st_.context = config.Context()
    assert beat.beat_brief(st_, []) == ""
    assert not (st_.state_dir / "budget.json").exists()


def test_beat_brief_stops_at_beat_max_and_drops_untagged_items(tmp_path):
    st_ = s(tmp_path)
    st_.context = config.Context(beat_max=70)      # 280 chars: charter + one item
    js = [beat.Judgment("new_mail", "42", "unread mail for devin-tower"),
          beat.Judgment("dead_run_blocked", "RepoA/Dead.md",
                        "blocked: " + "x" * 200),
          beat.Judgment("mystery_kind", "RepoA/X.md", "unmapped kinds drop")]
    brief = beat.beat_brief(st_, js)
    assert context.estimate_tokens(brief) <= 70
    assert brief.startswith("You are the context beat")
    assert "new_mail" in brief
    assert "mystery_kind" not in brief            # tag "note" is not a beat need


def test_beat_brief_lands_in_the_context_ledger_under_its_session(tmp_path):
    st_ = s(tmp_path)
    st_.context = config.Context()
    st_.dispatch = {"cheap_model": "m-cheap"}
    st_.name = "test-install"
    js = [beat.Judgment("review_failed", "RepoA/Red.md", "2 tests failed")]
    brief = beat.beat_brief(st_, js, now=NOW)
    from agentflow_budget import context as budget_context
    from agentflow_budget import store
    from directive_queue_mcp import ids
    state = store.load(st_.state_dir / "budget.json")
    rec = budget_context.sessions(state)["beat"]
    assert [t["kind"] for t in rec["turns"]] == ["beat"]
    assert rec["turns"][0]["context"] == context.estimate_tokens(brief)
    assert rec["turns"][0]["model"] == "m-cheap"
    # `agentflow budget context`: the row wears step "beat" via agents.jsonl
    rows = budget_context.session_rows(
        state, registry=ids.registry(st_.state_dir))
    [(row)] = [r for r in rows if r["session"] == "beat"]
    assert row["step"] == "beat"
    out = budget_context.render(rows)
    assert "beat" in out and "beats:" in out


def test_beat_brief_smart_size_uses_the_ledger_ceiling(tmp_path):
    from agentflow_budget import store
    st_ = s(tmp_path)
    st_.context = config.Context(beat_max=12000, smart_size=True)
    st_.dispatch = {"cheap_model": "m-cheap"}
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    # Three measured (m-cheap, "beat") turns -> ceiling = p50 x1.5 = 120 tokens.
    store.save(st_.state_dir / "budget.json", {"context": {"beat": {
        "project": "beat", "parent": "", "work": "", "parent_confidence": "",
        "turns": [{"ts": NOW.isoformat(), "model": "m-cheap", "context": 80,
                   "output": 0, "kind": "beat"}] * 3}}})
    js = [beat.Judgment("dead_run_blocked", f"RepoA/D{i}.md", "x" * 120)
          for i in range(8)]
    capped = beat.beat_brief(st_, js)
    assert context.estimate_tokens(capped) <= 120
    # Without smart_size the same judgments fill the configured beat_max.
    st_.context = config.Context(beat_max=12000)
    full = beat.beat_brief(st_, js)
    assert len(capped) < len(full)
