"""Interactive_Claim_Edge_Directive: interactive_claim.claim - the install
Claude's Queued/Approved -> In progress edge, and every refusal on it.

The fixtures are the same temp-repo+bare-origin pair test_service uses: the
claim check fetches origin, reads remote-tracking refs and writes the queue
block through store.update_status, so a real git workspace is required - but
the claim itself never creates a worktree, spawns a run or writes runs.jsonl.
"""

import pytest

from directive_queue_mcp import (config, interactive_claim,
                                 queue_block as qb, relay, service, store)
from tests_queue.conftest import run_git

FILE = "Phase_1_Directive.md"
ACTOR = "robert-claude-cloud"


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    """The claim's view of the fixture workspace: DemoRepo on a real bare
    origin, nothing protected, status commits off - the same isolation the
    service suite's ws fixture gives. The fast-path seams are stubbed
    unconfigured so a real install's lease or peer can never leak in; the
    refusal tests patch their own answer on top."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(relay, "claim", lambda *a, **kw: {"unconfigured": True})
    monkeypatch.setattr(relay, "peer_views", lambda *a, **kw: ({}, []))
    return repo


def add_directive(repo, status="Queued", assigned="claude", name=FILE,
                  depends=None, base_commit=None):
    path = repo / "docs" / "directives" / name
    path.write_text("# Phase 1\n\n" + qb.render(qb.QueueState(
        status, assigned, depends_on=list(depends or ()),
        base_commit=base_commit)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    # Committed AND pushed: the claim's stale-file check reads origin's copy.
    run_git(repo, "push", "-q", "origin", "main")
    return path


def push_branch(repo, name="work/phase-1-by-hand"):
    """A branch cut from main's tip with one work commit, pushed to origin -
    the claim's proof that work has started on a remote."""
    run_git(repo, "checkout", "-q", "-b", name)
    (repo / "wip.txt").write_text("started\n", encoding="utf-8")
    run_git(repo, "add", "wip.txt")
    run_git(repo, "commit", "-q", "-m", "wip")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "push", "-q", "origin", name)
    return name


def state_of(repo, name=FILE):
    return store.read_state(repo / "docs" / "directives" / name)


def remote_state_of(repo, name=FILE):
    """The canonical remote's copy of the row's queue block. `git show
    <ref>:<blob>` hands back the file's own bytes, so read it through store.git
    (UTF-8) rather than the conftest's run_git - its locale codec (cp1252 on
    Windows) mangles the block's `·`/`→` and the log scan silently misses."""
    show = store.git(repo, "show", f"origin/main:docs/directives/{name}")
    assert show.returncode == 0, show.stderr
    return qb.parse(show.stdout)


def test_a_queued_row_is_claimed_with_the_marked_note_and_a_base_commit(ws):
    path = add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch,
                                  "building it by hand", actor=ACTOR)
    assert out["status"] == "In progress" and out["branch"] == branch
    state = state_of(ws)
    assert state.status == "In progress" and state.branch == branch
    assert "interactive claim: building it by hand; no dispatch" in state.log[-1]
    assert "robert-claude-cloud" in state.log[-1]
    # Base commit is the merge-base of the branch ref and the merge target -
    # here main's own tip, since the branch was cut from it.
    assert state.base_commit == run_git(ws, "rev-parse", "origin/main").strip()
    assert qb.interactive_claimed(state.log)


def test_an_approved_row_is_claimed_the_same_way(ws):
    add_directive(ws, "Approved", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch,
                                  "on it", actor="robert-claude-laptop")
    assert out["status"] == "In progress", out
    assert state_of(ws).status == "In progress"


@pytest.mark.parametrize("actor", ["devin-tower", "devin-laptop-overseer"])
def test_an_install_scoped_devin_claims(ws, actor):
    """devin-<install> and its -overseer persona carry the same claim edge
    an install Claude does (2026-10-06): an interactive Devin session on an
    install working a directive by hand records In progress itself."""
    add_directive(ws, "Queued", "devin")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch,
                                  "building it by hand", actor=actor)
    assert out["status"] == "In progress", out
    state = state_of(ws)
    assert state.status == "In progress" and state.branch == branch
    assert "interactive claim: building it by hand; no dispatch" in state.log[-1]
    assert actor in state.log[-1]


def test_a_claim_never_spawns_a_run_or_worktree(ws, tmp_path, monkeypatch):
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    assert interactive_claim.claim("DemoRepo", FILE, branch, "on it",
                                   actor=ACTOR)["status"] == "In progress"
    assert not (tmp_path / "wt").exists()
    assert not (tmp_path / "dispatch_logs").exists()


@pytest.mark.parametrize("actor", ["devin", "devin-any", "devin-overseer",
                                   "claude-cloud", "claude-tower",
                                   "claude-dispatched", "dispatcher", "agentflow-tick",
                                   "robert-claude", "tobor-chat"])
def test_every_actor_but_an_install_scoped_session_is_refused(ws, actor):
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=actor)
    assert "error" in out and "install Claude" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_delegate_is_refused_even_when_the_install_opts_in(ws, monkeypatch):
    """The stamp cannot be vouched for: delegate_actors() members never carry
    the robert-claude-* actor form the claim requires."""
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it",
                                  actor="devin-overseer")
    assert "error" in out and "install Claude" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_dispatched_process_is_refused(ws, monkeypatch):
    """A run's work is recorded by its dispatch; inside AGENTFLOW_DISPATCHED
    even a robert-claude-* actor cannot claim interactively."""
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    monkeypatch.setenv(service.DISPATCHED_ENV, "1")
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "dispatched" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_claim_with_no_note_is_refused(ws):
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "  ", actor=ACTOR)
    assert "error" in out and "note" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_draft_is_refused_because_it_was_never_promoted(ws):
    add_directive(ws, "Draft", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "never promoted" in out["error"]
    assert state_of(ws).status == "Draft"


def test_a_review_or_done_row_cannot_be_claimed(ws):
    add_directive(ws, "Review", "claude", name="Other.md")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", "Other.md", branch, "on it",
                                  actor=ACTOR)
    assert "Queued or Approved" in out["error"]
    assert state_of(ws, "Other.md").status == "Review"


def test_a_protected_repo_is_refused(ws, monkeypatch):
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    monkeypatch.setattr(config, "protected_repos",
                        lambda env=None: frozenset({"DemoRepo"}))
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "protected" in out["error"]
    assert state_of(ws).status == "Queued"


def test_an_unmet_dependency_holds_the_claim(ws):
    add_directive(ws, "Queued", "claude", depends=["Missing_Directive.md"])
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "Missing_Directive.md" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_host_scoped_assignee_for_another_install_is_refused(ws, monkeypatch):
    """devin-laptop names the personal-laptop install; this install is pinned
    to tower-b, so the claim refuses - the launch boundary applies to the
    interactive edge exactly as it does to dispatch."""
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    add_directive(ws, "Queued", "devin-laptop")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "devin-laptop" in out["error"]
    assert state_of(ws).status == "Queued"


def test_another_actors_lease_on_this_install_refuses(ws, monkeypatch):
    """The local fast-path lease answer every mutating queue call honours:
    a 409 with the holder named."""
    monkeypatch.setattr(relay, "claim", lambda *a, **kw:
                        {"status": 409, "body": {"holder": "devin", "age_s": 5}})
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "devin" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_peers_live_run_on_the_same_directive_refuses(ws, monkeypatch):
    """The git vote only sees pushed state; a run still uncommitted on the
    peer shows up only in its /head view - the claim honours that refusal too."""
    doc = {"install": "personal-laptop", "updated_at": "t",
           "runs": {"agentflow": [{"repo": "DemoRepo", "file": FILE, "pid": 4242}],
                    "other_count": 0},
           "recent_events": []}
    monkeypatch.setattr(relay, "peer_views",
                        lambda *a, **kw: ({"personal-laptop": doc}, []))
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "live run" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_branch_on_no_remote_is_refused(ws):
    """A valid local branch nobody pushed proves nothing: the claim's own
    remote check refuses it."""
    add_directive(ws, "Queued", "claude")
    run_git(ws, "checkout", "-q", "-b", "work/never-pushed")
    (ws / "wip.txt").write_text("local only\n", encoding="utf-8")
    run_git(ws, "add", "wip.txt")
    run_git(ws, "commit", "-q", "-m", "wip")
    run_git(ws, "checkout", "-q", "main")
    out = interactive_claim.claim("DemoRepo", FILE, "work/never-pushed",
                                  "on it", actor=ACTOR)
    assert "error" in out and "configured remotes" in out["error"]
    assert state_of(ws).status == "Queued"


def test_an_invalid_branch_name_is_refused(ws):
    add_directive(ws, "Queued", "claude")
    out = interactive_claim.claim("DemoRepo", FILE, "TBD - filled in later",
                                  "on it", actor=ACTOR)
    assert "error" in out and "valid branch" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_stale_local_directive_file_is_refused(ws, tmp_path):
    """A peer pushed a newer copy of the directive file; this checkout's write
    would overwrite it, so the stale-file check refuses before anything else
    is trusted."""
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    bare = run_git(ws, "remote", "get-url", "origin").strip()
    peer = tmp_path / "peer-claim"
    run_git(tmp_path, "clone", "-q", bare, str(peer))
    peer_file = peer / "docs" / "directives" / FILE
    peer_file.write_text(peer_file.read_text(encoding="utf-8")
                         + "\npeer's newer text\n", encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "peer edit")
    run_git(peer, "push", "-q", "origin", "HEAD:main")
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert "error" in out and "behind" in out["error"]
    assert state_of(ws).status == "Queued"


def test_a_recorded_base_commit_is_never_overwritten(ws):
    path = add_directive(ws, "Queued", "claude", base_commit="f" * 40)
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert out["status"] == "In progress", out
    assert store.read_state(path).base_commit == "f" * 40


def test_review_after_a_claim_goes_through_the_existing_gate(ws):
    """Later edges are unchanged: the claimed row reaches Review through the
    ordinary set_status write, gated on a pushed branch with commits."""
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert out["status"] == "In progress", out
    done = service.set_status("DemoRepo", FILE, "Review", "In progress",
                              branch=branch, actor=ACTOR)
    assert done["status"] == "Review", done
    log = state_of(ws).log
    assert "interactive claim:" in log[-2] and "→ Review" in log[-1]


def test_a_missing_directive_is_not_found(ws):
    out = interactive_claim.claim("DemoRepo", "Nope.md", "work/x", "on it",
                                  actor=ACTOR)
    assert "error" in out and "No directive found" in out["error"]


# --- Two claimers on one row (OSS_Queue_Ready_View_And_Atomic_Claim) -------
#
# The invariant the claim must hold: two sessions claiming the same row at the
# same moment leave it In progress exactly once - one claimer wins, the other
# is refused with the winner's name, and the loser's branch is never recorded.

OTHER = "robert-claude-laptop"


def _two_claims_in_threads(ws, monkeypatch):
    """Two threads on ONE checkout, released together after every read-only
    check has passed (the barrier sits on the host-scope check, the last check
    before the write), so both have read Queued before either writes."""
    import threading
    add_directive(ws, "Queued", "claude")
    first = push_branch(ws, "work/claimer-one")
    second = push_branch(ws, "work/claimer-two")
    barrier = threading.Barrier(2, timeout=30)
    real_scope = service._host_scope_error

    def lined_up(target):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return real_scope(target)
    monkeypatch.setattr(service, "_host_scope_error", lined_up)
    results: dict[str, dict] = {}

    def run(actor, branch):
        results[actor] = interactive_claim.claim("DemoRepo", FILE, branch,
                                                 "racing", actor=actor)
    threads = [threading.Thread(target=run, args=(ACTOR, first)),
               threading.Thread(target=run, args=(OTHER, second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    return results, {ACTOR: first, OTHER: second}


def _assert_one_winner(results, branches, state):
    winners = [a for a, out in results.items() if out.get("status") == "In progress"
               and "error" not in out]
    losers = [a for a in results if a not in winners]
    assert len(winners) == 1, results
    (winner,), (loser,) = winners, losers
    assert winner in results[loser]["error"], results[loser]
    assert state.status == "In progress"
    assert state.branch == branches[winner]
    claims = [e for e in state.log if "→ In progress" in e]
    assert len(claims) == 1 and winner in claims[0], state.log
    return winner, loser


def test_two_threads_on_one_checkout_leave_exactly_one_claim(ws, monkeypatch):
    results, branches = _two_claims_in_threads(ws, monkeypatch)
    _assert_one_winner(results, branches, state_of(ws))


def test_two_threads_with_status_commits_on_leave_exactly_one_claim(ws, monkeypatch):
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    results, branches = _two_claims_in_threads(ws, monkeypatch)
    _assert_one_winner(results, branches, state_of(ws))
    run_git(ws, "fetch", "-q", "origin")
    remote = remote_state_of(ws)
    assert remote.status == "In progress"
    assert len([e for e in remote.log if "→ In progress" in e]) == 1


def test_two_clones_against_one_bare_remote_leave_exactly_one_claim(ws, tmp_path,
                                                                    monkeypatch):
    """Two installs (two clones of one bare origin) claim the same row: the
    second clone runs its whole claim inside the first's, after the first has
    passed every check and before it writes - the worst interleaving, made
    deterministic. Status commits are on, as on a real install."""
    from directive_queue_mcp import scan_memo
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    add_directive(ws, "Queued", "claude")
    first = push_branch(ws, "work/clone-a")
    second = push_branch(ws, "work/clone-b")
    bare = run_git(ws, "remote", "get-url", "origin").strip()
    other = tmp_path / "ws-b" / "DemoRepo"
    other.parent.mkdir(parents=True)
    run_git(tmp_path, "clone", "-q", bare, str(other))
    results: dict[str, dict] = {}
    real_scope = service._host_scope_error
    nested = {"done": False}

    def interleave(target):
        if not nested["done"]:
            nested["done"] = True
            monkeypatch.setattr(config, "WORKSPACE_ROOT", other.parent)
            scan_memo.invalidate()
            try:
                results[OTHER] = interactive_claim.claim(
                    "DemoRepo", FILE, second, "racing from clone b", actor=OTHER)
            finally:
                monkeypatch.setattr(config, "WORKSPACE_ROOT", ws.parent)
                scan_memo.invalidate()
        return real_scope(target)
    monkeypatch.setattr(service, "_host_scope_error", interleave)
    results[ACTOR] = interactive_claim.claim("DemoRepo", FILE, first,
                                             "racing from clone a", actor=ACTOR)
    run_git(ws, "fetch", "-q", "origin")
    remote = remote_state_of(ws)
    winner, loser = _assert_one_winner(results, {ACTOR: first, OTHER: second}, remote)
    # The loser's own checkout must not keep a phantom claim either.
    loser_root = ws if loser == ACTOR else other
    assert state_of(loser_root).status == "Queued"


def test_a_remote_that_moved_for_another_reason_is_ridden_through(ws, tmp_path,
                                                                   monkeypatch):
    """The canonical tip moving for an unrelated commit (another directive's
    status write) while the row still reads Queued is a race nobody won: the
    claim catches up fast-forward-only and wins on the retry."""
    from directive_queue_mcp import claim_retry
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    bare = run_git(ws, "remote", "get-url", "origin").strip()
    other = tmp_path / "unrelated"
    run_git(tmp_path, "clone", "-q", bare, str(other))
    real_scope = service._host_scope_error
    moved = {"done": False}

    def move_remote(target):
        if not moved["done"]:
            moved["done"] = True
            (other / "notes.txt").write_text("unrelated\n", encoding="utf-8")
            run_git(other, "add", "notes.txt")
            run_git(other, "commit", "-q", "-m", "unrelated")
            run_git(other, "push", "-q", "origin", "HEAD:main")
        return real_scope(target)
    monkeypatch.setattr(service, "_host_scope_error", move_remote)
    sleeps = []
    real_retry = claim_retry.claim_with_retry
    monkeypatch.setattr(claim_retry, "claim_with_retry",
                        lambda c, u, **kw: real_retry(c, u, sleep=sleeps.append, **kw))
    out = interactive_claim.claim("DemoRepo", FILE, branch, "on it", actor=ACTOR)
    assert out.get("status") == "In progress", out
    assert sleeps, "the first push must have lost to the moved tip"
    run_git(ws, "fetch", "-q", "origin")
    remote = remote_state_of(ws)
    assert remote.status == "In progress" and remote.branch == branch


# --- `queue claim --next` ------------------------------------------------------

def test_next_is_refused_while_ready_claim_is_off(ws, monkeypatch):
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    monkeypatch.setattr(interactive_claim.config, "ready_claim_enabled",
                        lambda env=None: False)
    out = interactive_claim.claim_next("DemoRepo", branch, "on it", actor=ACTOR)
    assert "error" in out and "[queue] ready_claim" in out["error"]
    assert state_of(ws).status == "Queued"


def test_ready_claim_reads_the_install_config_and_fails_closed(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.ready_claim_enabled() is False            # no file
    cfg.write_text("[queue]\nready_claim = true\n", encoding="utf-8")
    assert config.ready_claim_enabled() is True
    cfg.write_text('[queue]\nready_claim = "yes"\n', encoding="utf-8")
    assert config.ready_claim_enabled() is False            # only a real true opens it
    cfg.write_text("[queue\n", encoding="utf-8")
    assert config.ready_claim_enabled() is False            # bad TOML


def test_next_claims_the_first_ready_row_through_the_normal_claim(ws, monkeypatch):
    monkeypatch.setattr(config, "ready_claim_enabled", lambda env=None: True)
    monkeypatch.setattr(relay, "claims", lambda *a, **kw: {"claims": []})
    add_directive(ws, "Queued", "claude", name="Blocked_On_Dep.md",
                  depends=["Missing_Directive.md"])
    add_directive(ws, "Approved", "claude", name="Pick_Me.md")
    branch = push_branch(ws)
    seen = []
    real = interactive_claim.claim
    monkeypatch.setattr(interactive_claim, "claim",
                        lambda *a, **kw: seen.append(a) or real(*a, **kw))
    out = interactive_claim.claim_next("DemoRepo", branch, "next one", actor=ACTOR)
    assert out["status"] == "In progress" and out["picked"] == "Pick_Me.md", out
    assert seen and seen[0][1] == "docs/directives/Pick_Me.md"
    assert state_of(ws, "Pick_Me.md").status == "In progress"
    assert state_of(ws, "Blocked_On_Dep.md").status == "Queued"


def test_next_still_runs_every_claim_check(ws, monkeypatch):
    """--next picks the row; claim() still decides - an actor claim() refuses
    is refused here too."""
    monkeypatch.setattr(config, "ready_claim_enabled", lambda env=None: True)
    monkeypatch.setattr(relay, "claims", lambda *a, **kw: {"claims": []})
    add_directive(ws, "Queued", "claude")
    branch = push_branch(ws)
    out = interactive_claim.claim_next("DemoRepo", branch, "on it",
                                       actor="claude-duet-overseer")
    assert "error" in out and "cannot make it" in out["error"]
    assert state_of(ws).status == "Queued"


def test_next_with_nothing_ready_says_so(ws, monkeypatch):
    monkeypatch.setattr(config, "ready_claim_enabled", lambda env=None: True)
    monkeypatch.setattr(relay, "claims", lambda *a, **kw: {"claims": []})
    add_directive(ws, "Queued", "claude", depends=["Missing_Directive.md"])
    out = interactive_claim.claim_next("DemoRepo", "work/x", "on it", actor=ACTOR)
    assert "error" in out and "no ready row" in out["error"]
