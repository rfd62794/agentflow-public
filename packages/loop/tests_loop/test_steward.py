"""The steward pass: flag-gated duties over seams - merge cap, dry-run
contract, conflict tickets, overseer wake, dispatched degradation - all with
fakes; no git, gh, mail or queue touched (Deterministic_Steward_Core).
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import merge_ready, steward, steward_tickets

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def settings(tmp_path, **steward_block):
    return SimpleNamespace(workspace=tmp_path / "ws",
                           state_dir=tmp_path / "state",
                           protected=frozenset(),
                           steward=steward_block)


def seams(**over):
    calls = {"merge_eval": [], "resync": [], "mail": [], "wake": []}
    ns = SimpleNamespace(
        repo_root=lambda repo: f"C:/ws/{repo}",
        merge_eval=lambda root, apply, limit:
            calls["merge_eval"].append((root, apply, limit)) or [],
        slug_of=lambda root: "o/" + str(root).rsplit("/", 1)[-1],
        branch_of=lambda root, slug, n: "directive/x",
        list_conflicted=lambda root, slug: [],
        verified_head=lambda repo, head: True,
        resync=lambda root, branch, apply, remote, base:
            calls["resync"].append((branch, apply, remote, base))
            or {"result": "up-to-date", "detail": "up to date"},
        owner_of=lambda root, branch: "devin-tower",
        mail=lambda to, text: calls["mail"].append((to, text)),
        wake=lambda reasons, now: calls["wake"].append(reasons),
        stall=lambda now: [],
        dispatched=lambda: None,
        remote_for=lambda root: "origin",
    )
    for key, fn in over.items():
        setattr(ns, key, fn)
    return ns, calls


def outcome(n, action, title="b", detail=""):
    return merge_ready.Outcome(n, title, action, detail)


# --- the arm/disarm contract -------------------------------------------------


def test_disabled_steward_is_inert(tmp_path):
    sm, calls = seams()
    out = steward.run(settings(tmp_path, enabled=False), now=NOW, apply=True,
                      seams=sm, log=lambda _l: None)
    assert out["enabled"] is False
    assert calls["merge_eval"] == []
    # the report still lands - the pass's liveness record
    rep = json.loads((tmp_path / "state" / "steward.json").read_text())
    assert rep["enabled"] is False


def test_no_repos_configured_means_no_sweep(tmp_path):
    sm, calls = seams()
    s = settings(tmp_path, enabled=True)
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert calls["merge_eval"] == []
    assert any("no [steward] repos" in line for line in out["skipped"])


# --- on by default (Robert, 2026-12-13: "Don't leave lanes switched off") ----


def test_an_unconfigured_steward_is_on_and_live(tmp_path):
    cfg = steward._cfg(settings(tmp_path))
    assert cfg["enabled"] is True
    assert cfg["merge_dry_run"] is False and cfg["resync_dry_run"] is False


def test_absent_repos_default_to_the_harness_own_checkout(tmp_path):
    own = steward.REPO_ROOT.name
    (tmp_path / "ws" / own / ".git").mkdir(parents=True)
    (tmp_path / "ws" / "Other" / ".git").mkdir(parents=True)
    assert steward._repos(settings(tmp_path), {}) == [own]


def test_absent_repos_without_the_checkout_sweep_nothing(tmp_path):
    assert steward._repos(settings(tmp_path), {}) == []


def test_an_explicit_empty_repos_list_sweeps_nothing(tmp_path):
    own = steward.REPO_ROOT.name
    (tmp_path / "ws" / own / ".git").mkdir(parents=True)
    assert steward._repos(settings(tmp_path), {"repos": []}) == []


def test_the_default_pass_merges_live_on_the_own_repo(tmp_path):
    own = steward.REPO_ROOT.name
    (tmp_path / "ws" / own / ".git").mkdir(parents=True)
    sm, calls = seams()
    steward.run(settings(tmp_path), now=NOW, apply=True, seams=sm,
                log=lambda _l: None)
    assert calls["merge_eval"] == [(f"C:/ws/{own}", True, 1)]


def test_protected_repos_never_enter_the_sweep(tmp_path):
    sm, calls = seams()
    s = settings(tmp_path, enabled=True, repos=["Good", "Service"])
    s.protected = frozenset({"Service"})
    steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert [c[0] for c in calls["merge_eval"]] == ["C:/ws/Good"]


# --- merge-when-green --------------------------------------------------------


def test_dry_run_logs_would_merge_and_never_mails(tmp_path):
    sm, calls = seams(
        merge_eval=lambda root, apply, limit:
        [outcome(12, "mergeable" if apply else "would merge",
                 detail="safe-merge: verified abc")])
    s = settings(tmp_path, enabled=True, repos=["R"])
    out = steward.run(s, now=NOW, apply=False, seams=sm, log=lambda _l: None)
    assert out["would_merge"] and not out["merged"]
    assert calls["mail"] == []


def test_a_merge_mails_the_branch_owner_once(tmp_path):
    sm, calls = seams(
        merge_eval=lambda root, apply, limit:
        [outcome(12, "merged", title="directive/x", detail="verified")])
    s = settings(tmp_path, enabled=True, repos=["R"])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert out["merged"]
    assert calls["mail"] == [
        ("devin-tower", steward.MERGED_MAIL.format(
            n=12, branch="directive/x", base="main", detail="verified"))]


def test_one_merge_per_pass_is_a_hard_cap(tmp_path):
    seen = []

    def merge_eval(root, apply, limit):
        seen.append(root)
        return [outcome(1, "merged", title="b", detail="ok")]

    sm, _calls = seams(merge_eval=merge_eval)
    s = settings(tmp_path, enabled=True, repos=["A", "B"])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert seen == ["C:/ws/A"]           # B never evaluated after the merge
    assert len(out["merged"]) == 1
    assert any("merge cap" in line for line in out["skipped"])


def test_dry_run_flag_downgrades_apply_per_duty(tmp_path):
    seen = []

    def merge_eval(root, apply, limit):
        seen.append(apply)
        return [outcome(1, "would merge", detail="plan")]

    sm, _calls = seams(merge_eval=merge_eval)
    s = settings(tmp_path, enabled=True, repos=["R"], merge_dry_run=True)
    steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert seen == [False]


def test_a_dispatched_run_never_applies(tmp_path):
    sm, calls = seams(
        dispatched=lambda: "dispatched runs never merge",
        merge_eval=lambda root, apply, limit:
        calls["merge_eval"].append((root, apply)) or [])
    s = settings(tmp_path, enabled=True, repos=["R"])
    steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert calls["merge_eval"] == [("C:/ws/R", False)]


# --- conflict-free resync ------------------------------------------------------


def test_a_conflicting_pr_with_real_conflicts_becomes_a_ticket(tmp_path):
    sm, calls = seams(
        list_conflicted=lambda root, slug:
        [{"number": 7, "headRefName": "directive/x",
          "headRefOid": "abc123", "isDraft": False}],
        resync=lambda root, branch, apply, remote, base:
        {"result": "conflicting", "files": ["a.py", "b.py"],
         "detail": "real conflicts: a.py, b.py"})
    s = settings(tmp_path, enabled=True, repos=["R"])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert out["tickets"]
    rec = steward_tickets.open_tickets(tmp_path / "state")[0]
    assert rec["kind"] == "merge_conflict" and rec["route"] == "subagent"
    assert rec["options"][0]["action"]["type"] == "hold"
    # the emit dropped a wake reason on the overseer
    assert calls["wake"] and calls["wake"][0][0]["kind"] == "ticket"


def test_a_clean_conflict_set_resyncs_mechanically(tmp_path):
    applied = []

    def resync(root, branch, apply, remote, base):
        applied.append(apply)
        return {"result": "resynced", "detail": "merged origin/main"}

    sm, _calls = seams(
        list_conflicted=lambda root, slug:
        [{"number": 7, "headRefName": "directive/x",
          "headRefOid": "abc123", "isDraft": False}],
        resync=resync)
    s = settings(tmp_path, enabled=True, repos=["R"], resync_dry_run=False)
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert out["resynced"] and not out["tickets"]
    assert applied == [True]                        # apply reached the resync


def test_an_unverified_head_holds_the_resync(tmp_path):
    sm, calls = seams(
        list_conflicted=lambda root, slug:
        [{"number": 7, "headRefName": "directive/x",
          "headRefOid": "abc123", "isDraft": False}],
        verified_head=lambda repo, head: False)
    s = settings(tmp_path, enabled=True, repos=["R"])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert calls["resync"] == []
    assert any("unverified head" in line for line in out["held"])


def test_a_gh_failure_is_an_error_not_an_empty_list(tmp_path):
    sm, _calls = seams(list_conflicted=lambda root, slug: None)
    s = settings(tmp_path, enabled=True, repos=["R"])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert any("gh pr list failed" in line for line in out["errors"])


# --- stall findings + tickets ---------------------------------------------------


def test_a_stall_finding_files_a_devin_ticket_and_wakes(tmp_path):
    sm, calls = seams(stall=lambda now: ["stall: inbox: 3 triggers unclaimed"])
    s = settings(tmp_path, enabled=True, repos=[])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert out["tickets"]
    rec = steward_tickets.open_tickets(tmp_path / "state")[0]
    assert rec["kind"] == "stall_finding" and rec["route"] == "devin"
    assert calls["wake"]


def test_answered_tickets_apply_at_the_top_of_the_pass(tmp_path):
    s = settings(tmp_path, enabled=True, repos=[])
    sd = tmp_path / "state"
    sd.mkdir(parents=True)
    rec, _ = steward_tickets.emit(
        sd, "stall_finding", "", "x", "why stalled?", now=NOW)
    steward_tickets.answer(sd, rec["id"], 0, "devin", now=NOW)
    sm, _calls = seams()
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert out["tickets_applied"]


def test_tickets_disabled_emits_nothing_and_never_wakes(tmp_path):
    sm, calls = seams(stall=lambda now: ["stall: x"])
    s = settings(tmp_path, enabled=True, tickets_enabled=False)
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert out["tickets"] == [] and calls["wake"] == []


def test_a_stall_with_moving_counters_is_one_ticket_and_one_wake(tmp_path):
    """Three passes of one dispatch stall (streak 3, 4, 5) -> ONE ticket, ONE
    wake reason, one ledger 'emit' line, the latest counters recorded."""
    wakes = []
    s = settings(tmp_path, enabled=True, repos=[])
    for i, n in enumerate((3, 4, 5)):
        sm, calls = seams(stall=lambda now, n=n: [
            f"stall: dispatch: queue step skipped {n} passes in a row "
            "(gate) - dispatch starved"])
        out = steward.run(s, now=NOW + timedelta(minutes=5 * i), apply=True,
                          seams=sm, log=lambda _l: None)
        wakes += calls["wake"]
        assert bool(out["tickets"]) == (i == 0)
    assert len(wakes) == 1
    tickets = steward_tickets.open_tickets(tmp_path / "state")
    assert len(tickets) == 1
    assert tickets[0]["ref"] == "stall:dispatch"
    assert tickets[0]["seen_count"] == 3 and "5 passes" in tickets[0]["question"]
    ledger = (tmp_path / "state" / steward_tickets.LEDGER_NAME).read_text()
    assert ledger.count('"emit"') == 1


# --- protected repos: one central filter ---------------------------------------


PROTECTED = ("ProtectedApp", "ProtectedLists")


def _conflicted():
    return [{"number": 7, "headRefName": "directive/x",
             "headRefOid": "abc123", "isDraft": False}]


def test_explicit_repo_that_is_protected_is_skipped_by_every_duty(
        tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED", PROTECTED)
    listed = []
    sm, calls = seams(list_conflicted=lambda root, slug:
                      listed.append(root) or _conflicted())
    s = settings(tmp_path, enabled=True, resync_dry_run=False,
                 merge_dry_run=False)
    out = steward.run(s, now=NOW, apply=True, repos=["ProtectedLists"],
                      seams=sm, log=lambda _l: None)
    assert listed == [] and calls["resync"] == [] and calls["merge_eval"] == []
    assert not out["resynced"] and not out["merged"]
    assert "protected: skipped" in out["note"]
    assert any("ProtectedLists: protected: skipped" in x for x in out["skipped"])


def test_settings_protected_also_blocks_an_explicit_repo(tmp_path):
    sm, calls = seams(list_conflicted=lambda root, slug: _conflicted())
    s = settings(tmp_path, enabled=True)
    s.protected = frozenset({"Locked"})
    steward.run(s, now=NOW, apply=True, repos=["Locked"], seams=sm,
                log=lambda _l: None)
    assert calls["resync"] == [] and calls["merge_eval"] == []


def test_protected_repos_in_a_mixed_run_are_skipped_the_rest_run(
        tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED", PROTECTED)
    sm, calls = seams()
    s = settings(tmp_path, enabled=True,
                 repos=["Good", "ProtectedApp"])
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    assert [c[0] for c in calls["merge_eval"]] == ["C:/ws/Good"]
    assert any("ProtectedApp: protected: skipped" in x
               for x in out["skipped"])


def test_cli_main_with_a_protected_repo_acts_on_nothing(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(merge_ready, "PROTECTED", PROTECTED)
    s = settings(tmp_path, enabled=True)
    rc = steward.main(SimpleNamespace(apply=True, repo="ProtectedLists",
                                      json=False), s)
    assert rc == 0
    assert "protected: skipped" in capsys.readouterr().out


# --- resync_branch ticket handler: the ticket file is untrusted -----------------


def _apply_pass(tmp_path, monkeypatch, **action):
    monkeypatch.setattr(merge_ready, "PROTECTED", PROTECTED)
    act = {"type": "resync_branch", "repo": "R", "branch": "directive/x"}
    act.update(action)
    sd = tmp_path / "state"
    rec, _ = steward_tickets.emit(
        sd, "resync_decision", "R", "ref", "resync?",
        options=[{"label": "resync it", "action": act}], now=NOW)
    steward_tickets.answer(sd, rec["id"], 1, "devin", now=NOW)
    sm, calls = seams()
    s = settings(tmp_path, enabled=True, repos=["R"], resync_dry_run=False,
                 resync_enabled=False, merge_enabled=False, stall_duty=False)
    out = steward.run(s, now=NOW, apply=True, seams=sm, log=lambda _l: None)
    return out, calls


def test_resync_ticket_handler_accepts_a_valid_action(tmp_path, monkeypatch):
    out, calls = _apply_pass(tmp_path, monkeypatch)
    assert out["tickets_applied"] and not out["errors"]
    assert calls["resync"] == [("directive/x", True, "origin", "main")]


def test_resync_ticket_handler_refuses_protected_repo(tmp_path, monkeypatch):
    out, calls = _apply_pass(tmp_path, monkeypatch, repo="ProtectedLists")
    assert calls["resync"] == []
    assert any("protected: skipped" in e for e in out["errors"])


def test_resync_ticket_handler_refuses_unconfigured_repo(tmp_path, monkeypatch):
    out, calls = _apply_pass(tmp_path, monkeypatch, repo="Elsewhere")
    assert calls["resync"] == []
    assert any("not a configured" in e for e in out["errors"])


def test_resync_ticket_handler_refuses_an_unsafe_branch(tmp_path, monkeypatch):
    for i, bad in enumerate(("--delete", "a..b", "x y", "feat/x.lock", "")):
        out, calls = _apply_pass(tmp_path / str(i), monkeypatch, branch=bad)
        assert calls["resync"] == [], bad
        assert any("unsafe branch" in e for e in out["errors"]), bad


def test_resync_ticket_handler_refuses_a_foreign_remote(tmp_path, monkeypatch):
    out, calls = _apply_pass(tmp_path, monkeypatch, remote="evil")
    assert calls["resync"] == []
    assert any("remote 'evil'" in e for e in out["errors"])


def test_steward_run_skips_while_another_pass_holds_the_lock(tmp_path, monkeypatch, capsys):
    from agentflow_loop import steward_seams
    from agentflow_loop.cli_commands import steward as cmd
    s = settings(tmp_path)
    monkeypatch.setattr(cmd, "load_settings", lambda: s)
    monkeypatch.setattr(steward, "main", lambda args, st: 7)
    held = steward_seams.pass_lock(s)
    assert held.try_acquire()
    try:
        args = SimpleNamespace(steward_cmd="run", apply=True, repo=None, json=False)
        assert cmd.dispatch(args) == 0
        assert "another pass" in capsys.readouterr().out
    finally:
        held.release()
    assert cmd.dispatch(args) == 7
