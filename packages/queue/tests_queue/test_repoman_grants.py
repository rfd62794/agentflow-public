"""The RepoMan grant (Repo_Manager_Overseer_Coordination_Directive, 2026-10-11):
a [[repoman_grant]] table in the install's agentflow.toml is a repo-scoped
subset of the overseer's [delegate] envelope - it only ever refuses, never
widens what the existing rules allow. Modeled on test_delegate_envelope.py.
"""

from directive_queue_mcp import config, repoman_grants, service, store
from tests_queue.conftest import run_git
from tests_queue.test_service import add_directive, ws  # noqa: F401 - fixture


GRANT = ('[[repoman_grant]]\n'
         'actor = "devin-laptop-repoman"\n'
         'repo = "AgentFlow"\n'
         'actions = ["draft", "queue"]\n'
         'granted_at = "2026-10-11"\n'
         'granted_by = "robert-claude-laptop"\n')


def _toml(tmp_path, monkeypatch, section=GRANT):
    """An agentflow.toml carrying the given [[repoman_grant]] text."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(section, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def _second_repo(tmp_path, name="RFDGameStudio"):
    """A second fixture repo beside DemoRepo under the ws fixture's
    WORKSPACE_ROOT (tmp_path/ws) - same shape conftest's `repo` builds: a real
    git repo with a bare origin the claim/stale checks can read."""
    ws_root = tmp_path / "ws"
    root = ws_root / name
    run_git(ws_root, "init", "-q", "-b", "main", name)
    (root / "docs" / "directives").mkdir(parents=True)
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    bare = tmp_path / f"{name}.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(root, "remote", "add", "origin", str(bare))
    run_git(root, "add", ".")
    run_git(root, "commit", "-q", "-m", "init")
    run_git(root, "push", "-q", "-u", "origin", "main")
    return root


def test_a_grant_allows_its_actions_in_its_own_repo(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch)
    assert repoman_grants.refusal("devin-laptop-repoman", "AgentFlow", "draft") is None
    assert repoman_grants.refusal("devin-laptop-repoman", "AgentFlow", "queue") is None


def test_another_repo_is_refused(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch)
    out = repoman_grants.refusal("devin-laptop-repoman", "RFDGameStudio", "draft")
    assert "repoman.scope" in out


def test_an_action_outside_the_grant_is_refused(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch)
    for action in ("approve", "done", "status", "dispatch", "merge", "other"):
        out = repoman_grants.refusal("devin-laptop-repoman", "AgentFlow", action)
        assert "repoman.action" in out, action


def test_protected_repos_can_never_be_granted_or_acted_on(tmp_path, monkeypatch):
    # Protection is opt-in now (2026-10-12): name the set this test needs.
    monkeypatch.setattr(config, "PROTECTED_REPOS",
                        {"ProtectedLists", "ProtectedApp"})
    # A toml granting a protected repo makes the WHOLE file malformed.
    _toml(tmp_path, monkeypatch, GRANT.replace('"AgentFlow"', '"ProtectedLists"'))
    grants, problem = repoman_grants.load()
    assert grants == [] and problem is not None
    # And the actor check runs before any grant lookup: no config at all
    # still refuses a protected repo.
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    out = repoman_grants.refusal("devin-laptop-repoman", "ProtectedApp", "draft")
    assert "repoman.protected" in out


def test_no_grant_and_malformed_fail_closed(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch, "[queue]\ndelegate = false\n")
    assert "repoman.no_grant" in repoman_grants.refusal(
        "devin-laptop-repoman", "AgentFlow", "draft")
    _toml(tmp_path, monkeypatch, GRANT + "oops = 1\n")            # unknown key
    assert "repoman.malformed" in repoman_grants.refusal(
        "devin-laptop-repoman", "AgentFlow", "draft")
    _toml(tmp_path, monkeypatch,                                 # action outside ACTIONS
          GRANT.replace('"draft", "queue"', '"draft", "other"'))  # the old pseudo-action
    assert "repoman.malformed" in repoman_grants.refusal(
        "devin-laptop-repoman", "AgentFlow", "draft")


def test_a_non_repoman_actor_is_untouched(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch)
    assert repoman_grants.refusal("devin-overseer", "RFDGameStudio", "approve") is None


def test_service_refuses_a_repoman_outside_its_repo_and_never_widens_the_overseer(
        ws, tmp_path, monkeypatch):
    """The service wiring: the same draft/queue grant that passes in its own repo
    refuses another repo outright, and approve stays refused even though the
    grant's own vocabulary could list it - a subset of the envelope, never wider."""
    repo, launched = ws
    actor = "devin-laptop-repoman"
    _toml(tmp_path, monkeypatch, GRANT.replace('"AgentFlow"', '"DemoRepo"'))
    # Another repo's row: refused by repoman.scope before any other gate.
    other = _second_repo(tmp_path)
    add_directive(other, "Draft", "devin", name="Other.md")
    out = service.set_status("RFDGameStudio", "Other.md", "Queued", "Draft",
                             actor=actor)
    assert "repoman.scope" in out["error"]
    assert store.read_state(other / "docs" / "directives" / "Other.md").status == "Draft"
    # Its own repo: the granted edges still work exactly as any actor's would.
    path = add_directive(repo, "Draft", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Draft",
                             actor=actor)
    assert out["status"] == "Queued", out
    assert store.read_state(path).status == "Queued"
    # approve is not in the grant: refused, and the refusal is the grant's own
    # clause - the delegate envelope's power never reaches a RepoMan.
    add_directive(repo, "Queued", "claude", name="Approve_Me.md")
    out = service.approve("DemoRepo", "Approve_Me.md", actor=actor)
    assert "repoman.action" in out["error"]
    assert store.read_state(repo / "docs" / "directives" / "Approve_Me.md").status == "Queued"
    assert launched == []


WILDCARD = GRANT.replace('"AgentFlow"', '"*"')
ACTOR = "devin-laptop-repoman"


def test_wildcard_grant_covers_any_repo(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch, WILDCARD)
    for repo in ("AgentFlow", "RFDGameStudio", "SomethingNew"):
        for action in ("draft", "queue"):
            assert repoman_grants.refusal(ACTOR, repo, action) is None, (repo, action)


def test_wildcard_still_respects_its_actions_list(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch, WILDCARD)
    for action in ("approve", "done", "other"):
        out = repoman_grants.refusal(ACTOR, "RFDGameStudio", action)
        assert "repoman.action" in out and "all repos" in out, action


def test_exact_grant_wins_over_wildcard(tmp_path, monkeypatch):
    narrow = GRANT.replace('["draft", "queue"]', '["draft"]')       # AgentFlow: draft only
    _toml(tmp_path, monkeypatch, WILDCARD + "\n" + narrow)
    # The exact grant's narrower actions apply on its repo, in either file order.
    assert repoman_grants.refusal(ACTOR, "AgentFlow", "draft") is None
    assert "repoman.action" in repoman_grants.refusal(ACTOR, "AgentFlow", "queue")
    # Every other repo falls back to the wildcard.
    assert repoman_grants.refusal(ACTOR, "RFDGameStudio", "queue") is None
    _toml(tmp_path, monkeypatch, narrow + "\n" + WILDCARD)
    assert "repoman.action" in repoman_grants.refusal(ACTOR, "AgentFlow", "queue")
    assert repoman_grants.refusal(ACTOR, "RFDGameStudio", "queue") is None


def test_wildcard_never_covers_a_protected_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROTECTED_REPOS", {"ProtectedApp"})
    _toml(tmp_path, monkeypatch, WILDCARD)
    grants, problem = repoman_grants.load()          # "*" itself is a legal grant
    assert problem is None and [g.repo for g in grants] == ["*"]
    assert "repoman.protected" in repoman_grants.refusal(
        ACTOR, "ProtectedApp", "draft")
    assert repoman_grants.refusal(ACTOR, "AgentFlow", "draft") is None


def test_wildcard_is_per_actor_and_leaves_other_actors_alone(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch, WILDCARD)
    # Another RepoMan seat holds no grant of its own: the wildcard is not shared.
    assert "repoman.no_grant" in repoman_grants.refusal(
        "devin-tower-repoman", "AgentFlow", "draft")
    # Non-repoman actors are untouched whatever the grants say.
    assert repoman_grants.refusal("devin-overseer", "RFDGameStudio", "approve") is None


def test_wildcard_grant_stays_strictly_schema_checked(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch, WILDCARD + "oops = 1\n")
    assert "repoman.malformed" in repoman_grants.refusal(ACTOR, "AgentFlow", "draft")
    _toml(tmp_path, monkeypatch, WILDCARD.replace('"draft", "queue"', '"bogus"'))
    assert "repoman.malformed" in repoman_grants.refusal(ACTOR, "AgentFlow", "draft")


def test_service_lets_a_wildcard_repoman_draft_in_any_repo(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch, WILDCARD)
    other = _second_repo(tmp_path)
    add_directive(other, "Draft", "devin", name="Other.md")
    out = service.set_status("RFDGameStudio", "Other.md", "Queued", "Draft", actor=ACTOR)
    assert out["status"] == "Queued", out
    add_directive(repo, "Queued", "claude", name="Approve_Me.md")
    out = service.approve("DemoRepo", "Approve_Me.md", actor=ACTOR)
    assert "repoman.action" in out["error"]
    assert launched == []


# --- the 2026-11-18 extension: status / dispatch / merge (full dedicated-repo
# authority, RepoMan_Full_Dedicated_Repo_Authority_Directive) -------------------


def test_the_full_action_vocabulary_is_grantable(tmp_path, monkeypatch):
    """status, dispatch and merge join the original four; a grant listing every
    action parses and admits each on its own repo."""
    full = GRANT.replace(
        '"draft", "queue"',
        '"draft", "queue", "approve", "done", "status", "dispatch", "merge"')
    _toml(tmp_path, monkeypatch, full)
    grants, problem = repoman_grants.load()
    assert problem is None
    assert list(grants[0].actions) == list(repoman_grants.ACTIONS)
    for action in repoman_grants.ACTIONS:
        assert repoman_grants.refusal(ACTOR, "AgentFlow", action) is None, action


def test_status_action_maps_each_target_to_its_verb():
    # The original four verbs keep their own names - a "status" grant can never
    # ride over the approve/done edges the grant did not name.
    assert repoman_grants.status_action("Draft") == "draft"
    assert repoman_grants.status_action("Queued") == "queue"
    assert repoman_grants.status_action("Approved") == "approve"
    assert repoman_grants.status_action("Done") == "done"
    assert repoman_grants.status_action("Superseded") == "done"
    for status in ("In progress", "Review", "Blocked", "nonsense"):
        assert repoman_grants.status_action(status) == "status", status


def test_service_lets_a_repoman_take_legal_intermediate_transitions(
        ws, tmp_path, monkeypatch):
    """The "status" capability: In progress -> Blocked is a write the queue
    already lets any actor make, so a RepoMan granted "status" on the repo
    takes it - while the close verbs keep their own actions underneath."""
    repo, _ = ws
    _toml(tmp_path, monkeypatch,
          GRANT.replace('"AgentFlow"', '"DemoRepo"')
               .replace('"draft", "queue"', '"draft", "queue", "status"'))
    path = add_directive(repo, "In progress", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked",
                             "In progress", actor=ACTOR, note="run died")
    assert out["status"] == "Blocked", out
    assert store.read_state(path).status == "Blocked"
    # The grant that lacks "done" still cannot close - status_action maps the
    # Done target to "done", so the refusal is the grant's own action clause.
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done",
                             "Blocked", actor=ACTOR, note="merged")
    assert "repoman.action" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_service_refuses_intermediate_writes_without_the_status_action(
        ws, tmp_path, monkeypatch):
    """Backward compatibility: a pre-2026-11-18 draft/queue grant - every grant
    written before the new actions existed - still refuses the intermediate
    edges, now naming the missing capability ('status') instead of 'other'."""
    repo, _ = ws
    _toml(tmp_path, monkeypatch, GRANT.replace('"AgentFlow"', '"DemoRepo"'))
    path = add_directive(repo, "In progress", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked",
                             "In progress", actor=ACTOR, note="run died")
    assert "repoman.action" in out["error"]
    assert "'status'" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_service_lets_a_granted_repoman_dispatch_its_own_repo(
        ws, tmp_path, monkeypatch):
    """redispatch - the one public dispatch entry behind dispatch_directive,
    `agentflow dispatch` and the tick - admits a RepoMan whose grant names
    "dispatch" on this repo, through the same _dispatch every other
    dispatcher takes (all of its gates stay in force)."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          GRANT.replace('"AgentFlow"', '"DemoRepo"')
               .replace('"draft", "queue"', '"draft", "queue", "dispatch"'))
    add_directive(repo, "Approved", "devin")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor=ACTOR)
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_service_refuses_a_repoman_dispatch_outside_its_grant(
        ws, tmp_path, monkeypatch):
    """Same fail-closed family as every other edge: no "dispatch" action, the
    wrong repo, no grant at all - each names its own repoman clause, the row
    stays Approved and nothing launches."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "devin")
    _toml(tmp_path, monkeypatch, GRANT.replace('"AgentFlow"', '"DemoRepo"'))
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor=ACTOR)
    assert "repoman.action" in out["error"]
    # A grant carrying "dispatch" but only on a different repo never covers it.
    _toml(tmp_path, monkeypatch, GRANT.replace('"draft", "queue"', '"dispatch"'))
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor=ACTOR)
    assert "repoman.scope" in out["error"]
    # No grant at all: the seat name alone carries nothing.
    _toml(tmp_path, monkeypatch, "[queue]\ndelegate = false\n")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor=ACTOR)
    assert "repoman.no_grant" in out["error"]
    assert launched == []
    assert store.read_state(path).status == "Approved"


def test_approval_triggered_dispatch_keeps_the_approve_semantics(
        ws, tmp_path, monkeypatch):
    """approve() is the gated edge it always was: a RepoMan granted "approve"
    (and NOT "dispatch") whose name the install also lists as a delegate
    approves a Queued row and the launch rides that approval through the same
    _dispatch - the redispatch-only "dispatch" gate never reaches it."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          '[queue]\ndelegate = true\ndelegates = ["devin-laptop-repoman"]\n'
          '[delegate]\napprove_bands = ["high", "normal", "low"]\n'
          'done_if_merged = true\n'
          + GRANT.replace('"AgentFlow"', '"DemoRepo"')
                  .replace('"draft", "queue"', '"draft", "queue", "approve"'))
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor=ACTOR)
    assert out["status"] == "In progress", out
    assert len(launched) == 1


# --- create(): the spawn verb's grant scope (PR 1114 review rework) -------
# create resolved a repository and wrote Draft/Queued children without ever
# asking the grant; the draft/queue actions bind it exactly like the
# matching set_status targets, checked on the resolved repo before any write.


def test_service_lets_a_granted_repoman_spawn_in_its_own_repo(
        ws, tmp_path, monkeypatch):
    """A RepoMan granted "queue" on the resolved repo takes the spawn verb
    through the same gates every other actor takes: the child is written and
    its first log line names the seat that spawned it."""
    repo, _ = ws
    _toml(tmp_path, monkeypatch, GRANT.replace('"AgentFlow"', '"DemoRepo"'))
    add_directive(repo, "In progress", "devin", name="Parent_Directive.md")
    out = service.create("DemoRepo", "piece", parent="Parent_Directive.md",
                         status="Queued", title="the piece", body="do it",
                         assigned_to="devin", actor=ACTOR)
    assert out["file"] == "Parent__1_piece_Directive.md", out
    state = store.read_state(repo / "docs" / "directives" / out["file"])
    assert state.status == "Queued" and ACTOR in state.log[-1]


def test_service_refuses_a_repoman_spawn_on_a_foreign_repo(
        ws, tmp_path, monkeypatch):
    """The grant is repo-scoped on the RESOLVED repo, not the call: a RepoMan
    granted only DemoRepo spawning under a RFDGameStudio parent gets
    repoman.scope and no child file is ever written."""
    _repo, _launched = ws
    other = _second_repo(tmp_path)
    add_directive(other, "In progress", "devin", name="Parent_Directive.md")
    _toml(tmp_path, monkeypatch, GRANT.replace('"AgentFlow"', '"DemoRepo"'))
    out = service.create("RFDGameStudio", "piece", parent="Parent_Directive.md",
                         status="Queued", title="t", body="b",
                         assigned_to="devin", actor=ACTOR)
    assert "repoman.scope" in out["error"]
    assert not (other / "docs" / "directives"
                / "Parent__1_piece_Directive.md").exists()


def test_service_refuses_a_repoman_spawn_without_the_action(
        ws, tmp_path, monkeypatch):
    """The action maps per spawn target like set_status's: Queued wants
    "queue" and Draft wants "draft", so a grant missing the verb refuses
    with repoman.action naming it - before the parent scan or any write."""
    repo, _ = ws
    add_directive(repo, "In progress", "devin", name="Parent_Directive.md")
    _toml(tmp_path, monkeypatch,
          GRANT.replace('"AgentFlow"', '"DemoRepo"')
               .replace('"draft", "queue"', '"draft"'))
    out = service.create("DemoRepo", "piece", parent="Parent_Directive.md",
                         status="Queued", title="t", body="b",
                         assigned_to="devin", actor=ACTOR)
    assert "repoman.action" in out["error"] and "'queue'" in out["error"]
    _toml(tmp_path, monkeypatch,
          GRANT.replace('"AgentFlow"', '"DemoRepo"')
               .replace('"draft", "queue"', '"queue"'))
    out = service.create("DemoRepo", "piece", parent="Parent_Directive.md",
                         status="Draft", title="t", body="b",
                         assigned_to="devin", actor=ACTOR)
    assert "repoman.action" in out["error"] and "'draft'" in out["error"]
    assert not (repo / "docs" / "directives"
                / "Parent__1_piece_Directive.md").exists()


# --- the dispatched-run downgrade covers configured delegates (PR 1114
# review rework): _scoped_actor consulted only the built-in delegate and
# interactive-claim sets, so a [queue] delegates name - RepoMan seats among
# them - kept its elevated identity inside a dispatch -----------------------


def test_a_configured_delegate_downgrades_inside_a_dispatch(
        tmp_path, monkeypatch):
    """[queue] delegates names leak into dispatched runs exactly like the
    built-in devin-overseer does: _scoped_actor now consults the configured
    set, so a configured overseer AND a configured RepoMan seat resolve to
    plain devin under AGENTFLOW_DISPATCHED - interactively, unchanged."""
    _toml(tmp_path, monkeypatch,
          '[queue]\ndelegate = true\n'
          'delegates = ["claude-cleanroom-overseer", "devin-laptop-repoman"]\n')
    env = {"AGENTFLOW_CONFIG": str(tmp_path / "agentflow.toml"),
           "AGENTFLOW_DISPATCHED": "1"}
    for actor in ("devin-overseer", "claude-cleanroom-overseer",
                  "devin-laptop-repoman"):
        assert service.cli_actor({**env, "DQ_ACTOR": actor}) == "devin", actor
        monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
        monkeypatch.setenv("DQ_ACTOR", actor)
        assert service.current_actor() == actor       # interactive: unchanged
        monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
        assert service.current_actor() == "devin"     # dispatched: downgraded


def test_a_repoman_seat_downgrades_under_dispatch_grant_or_not(
        tmp_path, monkeypatch):
    """The -repoman suffix IS the elevated seat: its power is adjudicated by
    name against the grant file on every edge, so no RepoMan name survives a
    dispatch even when the install never lists it as a delegate."""
    _toml(tmp_path, monkeypatch, "[queue]\ndelegate = false\n")
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    monkeypatch.setenv("DQ_ACTOR", "devin-tower-repoman")
    assert service.current_actor() == "devin"


def test_malformed_delegate_config_still_downgrades_in_a_dispatch(
        tmp_path, monkeypatch):
    """delegate_actors() refuses to answer when [queue] delegates names a
    human; the downgrade must not silently skip - the built-in elevated sets
    (delegates, humans, the tick, interactive-claim devin) still fall to
    plain devin and a -repoman name with them."""
    _toml(tmp_path, monkeypatch,
          '[queue]\ndelegate = true\ndelegates = ["robert-claude"]\n')
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    for actor in ("devin-overseer", "devin-tower", "devin-tower-repoman",
                  "robert-claude", "agentflow-tick"):
        monkeypatch.setenv("DQ_ACTOR", actor)
        assert service.current_actor() == "devin", actor


def test_no_delegate_authority_leaks_into_a_dispatch(
        ws, tmp_path, monkeypatch):
    """The integration half: a dispatched run carrying a configured
    delegate's env resolves to plain devin, so approve, redispatch and
    mark_done each refuse it by their own actor rules - nothing the
    configured identity could do interactively survives the dispatch."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          '[queue]\ndelegate = true\n'
          'delegates = ["claude-cleanroom-overseer", "devin-laptop-repoman"]\n'
          '[delegate]\napprove_bands = ["high", "normal", "low"]\n'
          'done_if_merged = true\n')
    add_directive(repo, "Queued", "devin")
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    monkeypatch.setenv("DQ_ACTOR", "claude-cleanroom-overseer")
    out = service.approve("DemoRepo", "Phase_1_Directive.md")
    assert "error" in out and launched == []
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md")
    assert "re-dispatching is Robert's call" in out["error"]
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md")
    assert "Robert's call" in out["error"]
    assert launched == []
