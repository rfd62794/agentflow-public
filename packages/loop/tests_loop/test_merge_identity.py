"""merge_identity - the actor of record and the dispatched-run refusal.

resolve_actor borrows directive_queue_mcp.service.cli_actor outright (the same
resolution every queue write uses); the refusal is one environment check
main() takes before resolving a repo, so a dispatched run makes zero gh/git
calls, dry run or apply.
"""

from types import SimpleNamespace

import pytest

from agentflow_loop import merge_identity, merge_ready, safe_merge
from tests_loop import test_safe_merge as tsm


def test_resolve_actor_takes_the_delegate_stamp():
    assert merge_identity.resolve_actor(
        {"DQ_ACTOR": "devin-overseer"}) == "devin-overseer"


def test_resolve_actor_qualifies_robert_claude_by_install(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "personal-laptop"\n', encoding="utf-8")
    actor = merge_identity.resolve_actor(
        {"DQ_ACTOR": "robert-claude", "AGENTFLOW_CONFIG": str(cfg)})
    assert actor == "robert-claude-laptop"


def test_resolve_actor_is_never_the_old_cli_default():
    assert merge_identity.resolve_actor({}) != "cli"


def test_resolve_actor_downgrades_a_delegate_inside_a_dispatch():
    assert merge_identity.resolve_actor(
        {"DQ_ACTOR": "devin-overseer", "AGENTFLOW_DISPATCHED": "1"}) == "devin"


def test_resolve_actor_names_a_dispatch_with_no_actor():
    assert merge_identity.resolve_actor({"AGENTFLOW_DISPATCHED": "1"}) == "dispatched"


def test_refuse_if_dispatched_fires_on_the_variable_alone():
    assert merge_identity.refuse_if_dispatched({"AGENTFLOW_DISPATCHED": "1"})
    assert merge_identity.refuse_if_dispatched(
        {"AGENTFLOW_DISPATCHED": "1", "DQ_ACTOR": "devin-overseer"})
    assert merge_identity.refuse_if_dispatched({"AGENTFLOW_DISPATCHED": ""}) is None
    assert merge_identity.refuse_if_dispatched({}) is None


def _args(repo, *, apply):
    return SimpleNamespace(repo=str(repo), refs=["1"], apply=apply,
                           dry_run=not apply, base="main", limit=3)


@pytest.mark.parametrize("apply", [False, True])
def test_main_refuses_a_dispatched_run_before_any_seam(
        tmp_path, monkeypatch, capsys, apply):
    """AGENTFLOW_DISPATCHED=1 -> exit 3, the one-line refusal printed, and
    merge() itself never entered - zero gh/git calls are possible, and no
    merge_log line is written."""
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    st = tsm.settings(tmp_path)
    sm, calls = tsm.seams(tmp_path, views={1: tsm.view(1)})
    entered = []
    monkeypatch.setattr(
        safe_merge, "merge", lambda *a, **k: entered.append(True) or [])
    rc = safe_merge.main(_args(tmp_path, apply=apply), settings=st)
    assert rc == 3
    assert entered == []                          # merge() was never reached
    assert calls == []                            # no seam could ever fire
    assert "dispatched" in capsys.readouterr().out
    assert tsm.merge_log(st) == []


def test_main_refuses_a_dispatched_run_even_as_the_overseer(
        tmp_path, monkeypatch, capsys):
    """DQ_ACTOR=devin-overseer under AGENTFLOW_DISPATCHED is still a dispatch -
    the downgrade is cli_actor's, the refusal is this check's."""
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    st = tsm.settings(tmp_path)
    rc = safe_merge.main(_args(tmp_path, apply=True), settings=st)
    assert rc == 3
    assert "dispatched" in capsys.readouterr().out
    assert tsm.merge_log(st) == []


# --- the RepoMan merge scope (RepoMan_Full_Dedicated_Repo_Authority_Directive,
# 2026-11-18): a <agent>-<device>-repoman actor merges only the repo its
# [[repoman_grant]] assigns, under the explicit "merge" action ---------------

REPOMAN = "devin-tower-repoman"


def _grant_toml(tmp_path, monkeypatch, *, repo, actions):
    """An agentflow.toml granting REPOMAN `actions` on `repo`."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[[repoman_grant]]\n'
                   f'actor = "{REPOMAN}"\n'
                   f'repo = "{repo}"\n'
                   f'actions = [{actions}]\n'
                   'granted_at = "2026-11-18"\n'
                   'granted_by = "robert-claude-tower"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def test_repoman_refusal_is_none_for_every_non_repoman_actor(tmp_path, monkeypatch):
    _grant_toml(tmp_path, monkeypatch, repo="DemoRepo", actions='"merge"')
    # The overseer, Robert and an unscoped agent are untouched by the check -
    # repoman_grants.refusal only ever adjudicates the -repoman seat.
    for actor in ("devin-overseer", "robert-claude-tower", "devin"):
        assert merge_identity.repoman_refusal(actor, "DemoRepo") is None, actor


def test_repoman_refusal_gates_on_actor_repo_and_action(tmp_path, monkeypatch):
    _grant_toml(tmp_path, monkeypatch, repo="DemoRepo", actions='"merge"')
    assert merge_identity.repoman_refusal(REPOMAN, "DemoRepo") is None
    assert "repoman.scope" in merge_identity.repoman_refusal(REPOMAN, "OtherRepo")
    # A grant that exists but never names "merge" fails closed on the action.
    _grant_toml(tmp_path, monkeypatch, repo="DemoRepo", actions='"draft", "queue"')
    assert "repoman.action" in merge_identity.repoman_refusal(REPOMAN, "DemoRepo")
    # And an exact-repo grant still beats a wildcard fallback for merge too.
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[[repoman_grant]]\n'
                   f'actor = "{REPOMAN}"\nrepo = "*"\n'
                   'actions = ["draft", "queue", "merge"]\n'
                   'granted_at = "2026-11-18"\ngranted_by = "robert-claude-tower"\n'
                   '[[repoman_grant]]\n'
                   f'actor = "{REPOMAN}"\nrepo = "DemoRepo"\n'
                   'actions = ["draft", "queue"]\n'
                   'granted_at = "2026-11-18"\ngranted_by = "robert-claude-tower"\n',
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert "repoman.action" in merge_identity.repoman_refusal(REPOMAN, "DemoRepo")
    assert merge_identity.repoman_refusal(REPOMAN, "OtherRepo") is None


def test_repoman_refusal_fails_closed_without_a_grant(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[queue]\ndelegate = false\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert "repoman.no_grant" in merge_identity.repoman_refusal(REPOMAN, "DemoRepo")
    cfg.write_text('[[repoman_grant]]\noops = 1\n', encoding="utf-8")
    assert "repoman.malformed" in merge_identity.repoman_refusal(REPOMAN, "DemoRepo")


@pytest.mark.parametrize("apply", [False, True])
def test_main_refuses_a_repoman_off_scope_before_any_seam(
        tmp_path, monkeypatch, capsys, apply):
    """Scope is checked after repo resolution, before merge(): a RepoMan whose
    grant never names this repo (or never names "merge") gets exit 3, zero
    gh/git calls and no merge_log line - dry run or apply."""
    _grant_toml(tmp_path, monkeypatch, repo="OtherRepo", actions='"merge"')
    monkeypatch.setenv("DQ_ACTOR", REPOMAN)
    st = tsm.settings(tmp_path)
    entered = []
    monkeypatch.setattr(
        safe_merge, "merge", lambda *a, **k: entered.append(True) or [])
    rc = safe_merge.main(_args(tmp_path, apply=apply), settings=st)
    assert rc == 3
    assert entered == []                          # merge() was never reached
    assert "repoman.scope" in capsys.readouterr().out
    assert tsm.merge_log(st) == []


@pytest.mark.parametrize("apply", [False, True])
def test_main_refuses_a_repoman_without_the_merge_action(
        tmp_path, monkeypatch, capsys, apply):
    """Granted on the repo but never for "merge": the actionable repoman.action
    refusal, still before merge()."""
    _grant_toml(tmp_path, monkeypatch, repo=tmp_path.name,
                actions='"draft", "queue"')
    monkeypatch.setenv("DQ_ACTOR", REPOMAN)
    st = tsm.settings(tmp_path)
    entered = []
    monkeypatch.setattr(
        safe_merge, "merge", lambda *a, **k: entered.append(True) or [])
    rc = safe_merge.main(_args(tmp_path, apply=apply), settings=st)
    assert rc == 3
    assert entered == []
    assert "repoman.action" in capsys.readouterr().out
    assert tsm.merge_log(st) == []


def test_main_lets_a_granted_repoman_reach_merge(tmp_path, monkeypatch):
    """The allowed case: REPOMAN holds "merge" on the resolved repo's name, so
    main() hands off to merge() itself - every gate inside stays in force."""
    _grant_toml(tmp_path, monkeypatch, repo=tmp_path.name, actions='"merge"')
    monkeypatch.setenv("DQ_ACTOR", REPOMAN)
    st = tsm.settings(tmp_path)
    seen = []
    monkeypatch.setattr(
        safe_merge, "merge",
        lambda *a, **k: seen.append(k.get("actor") or (a[6] if len(a) > 6 else None)) or [])
    rc = safe_merge.main(_args(tmp_path, apply=False), settings=st)
    assert rc == 0
    assert seen == [REPOMAN]                      # the seat itself, never a borrow


# --- the same two gates on `agentflow merge-ready` (PR 1114 review rework):
# the public sweep edge went straight to sweep(), so it now takes the
# dispatched refusal and the repo-scoped merge-grant refusal before sweep()
# can reach a seam - internal sweep() callers keep their own gates ---------


def _mr_args(repo, *, apply=False):
    return SimpleNamespace(repo=str(repo), slug="o/R", apply=apply, limit=3)


@pytest.mark.parametrize("apply", [False, True])
def test_merge_ready_main_refuses_a_dispatched_run_before_sweep(
        tmp_path, monkeypatch, capsys, apply):
    """AGENTFLOW_DISPATCHED=1 -> exit 3, the refusal printed, sweep() never
    entered - the sweep's apply tail can merge, so the check runs before slug
    resolution exactly like safe_merge's."""
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    entered = []
    monkeypatch.setattr(
        merge_ready, "sweep", lambda *a, **k: entered.append(True) or [])
    rc = merge_ready.main(_mr_args(tmp_path, apply=apply))
    assert rc == 3
    assert entered == []
    assert "dispatched" in capsys.readouterr().out


@pytest.mark.parametrize("apply", [False, True])
def test_merge_ready_main_refuses_a_repoman_off_scope_before_sweep(
        tmp_path, monkeypatch, capsys, apply):
    """A RepoMan granted "merge" only on another repo gets repoman.scope and
    exit 3 - no gh/git call and no sweep, dry run or apply."""
    _grant_toml(tmp_path, monkeypatch, repo="OtherRepo", actions='"merge"')
    monkeypatch.setenv("DQ_ACTOR", REPOMAN)
    entered = []
    monkeypatch.setattr(
        merge_ready, "sweep", lambda *a, **k: entered.append(True) or [])
    rc = merge_ready.main(_mr_args(tmp_path, apply=apply))
    assert rc == 3
    assert entered == []
    assert "repoman.scope" in capsys.readouterr().out


@pytest.mark.parametrize("apply", [False, True])
def test_merge_ready_main_refuses_a_repoman_without_the_merge_action(
        tmp_path, monkeypatch, capsys, apply):
    """Granted on the resolved repo but never for "merge": the actionable
    repoman.action refusal, still before sweep()."""
    _grant_toml(tmp_path, monkeypatch, repo=tmp_path.name,
                actions='"draft", "queue"')
    monkeypatch.setenv("DQ_ACTOR", REPOMAN)
    entered = []
    monkeypatch.setattr(
        merge_ready, "sweep", lambda *a, **k: entered.append(True) or [])
    rc = merge_ready.main(_mr_args(tmp_path, apply=apply))
    assert rc == 3
    assert entered == []
    assert "repoman.action" in capsys.readouterr().out


def test_merge_ready_main_lets_a_granted_repoman_reach_sweep(
        tmp_path, monkeypatch):
    """The allowed case: REPOMAN holds "merge" on the resolved checkout's name,
    so main() hands off to sweep() itself - its holds, verification and head
    pins all stay in force underneath."""
    _grant_toml(tmp_path, monkeypatch, repo=tmp_path.name, actions='"merge"')
    monkeypatch.setenv("DQ_ACTOR", REPOMAN)
    seen = []
    monkeypatch.setattr(
        merge_ready, "sweep", lambda *a, **k: seen.append(a) or [])
    rc = merge_ready.main(_mr_args(tmp_path))
    assert rc == 0
    assert len(seen) == 1


def test_merge_ready_main_leaves_non_repoman_actors_alone(
        tmp_path, monkeypatch):
    """devin-overseer and Robert sweep exactly as before - the new check only
    ever adjudicates the -repoman seat, so an unscoped actor's path is
    byte-identical (an empty sweep is still a clean exit)."""
    _grant_toml(tmp_path, monkeypatch, repo="OtherRepo", actions='"merge"')
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    seen = []
    monkeypatch.setattr(
        merge_ready, "sweep", lambda *a, **k: seen.append(a) or [])
    rc = merge_ready.main(_mr_args(tmp_path))
    assert rc == 0
    assert len(seen) == 1
