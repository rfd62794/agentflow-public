"""The tick and the overseer judge only this install's own In progress claims.

2026-09-24: the laptop tick Blocked the Tower's live Fastpath_Events run twice. The laptop's
runs.jsonl still held its own earlier (failed) run of that directive, and Devin's sessions.db
its old refusals, so a claim made by tower-b was judged dead from stale laptop evidence."""

from agentflow_loop import overseer, tick
from tests_loop.test_tick import NOW, d, fake_deps, settings

LAPTOP_RUN = {"pid": 4242, "started": "2026-09-23T22:39:10", "log": "nope.log"}
TOWER_CLAIM = ("2026-09-24 07:56 · dispatcher · Approved → In progress — dispatched claude on "
               "tower-b in C:\\Github\\.worktrees\\AgentFlow--x; lane=strong")
LAPTOP_CLAIM = ("2026-09-23 22:39 · dispatcher · Approved → In progress — dispatched claude on "
                "personal-laptop in C:\\GitHub\\.worktrees\\AgentFlow--x; lane=strong")
HAND_CLAIM = "2026-09-24 11:30 · robert-claude · Approved → In progress — claude-cloud claims it"
OLD_LOG = ("2026-09-23 20:00 · robert-claude · Queued → Approved",)


def test_a_claim_dispatched_on_another_install_is_foreign():
    assert tick._foreign_claim(OLD_LOG + (LAPTOP_CLAIM, TOWER_CLAIM), LAPTOP_RUN, "personal-laptop")
    assert tick._foreign_claim((TOWER_CLAIM,), None, "personal-laptop")        # no record needed


def test_our_own_dispatch_is_ours_to_judge():
    assert not tick._foreign_claim(OLD_LOG + (LAPTOP_CLAIM,), LAPTOP_RUN, "personal-laptop")


def test_a_hand_claim_after_our_run_is_foreign_and_one_before_it_is_not():
    assert tick._foreign_claim((LAPTOP_CLAIM, HAND_CLAIM), LAPTOP_RUN, "personal-laptop")
    early = "2026-09-23 22:00 · robert-claude · Approved → In progress — by hand"
    assert not tick._foreign_claim((early,), LAPTOP_RUN, "personal-laptop")


def test_no_claim_or_an_unconfigured_install_keeps_the_old_behaviour():
    assert not tick._foreign_claim((), LAPTOP_RUN, "personal-laptop")
    assert not tick._foreign_claim((LAPTOP_CLAIM,), {"started": None}, "personal-laptop")
    assert not tick._foreign_claim((TOWER_CLAIM,), None, "")                   # name unknown


def _maintain(tmp_path, log, name="personal-laptop"):
    s = settings(tmp_path)
    s.name = name
    row = d("AgentFlow", "Fastpath_Events_Directive.md", "In progress", assigned="claude")
    row.queue_log = log
    calls, writes = [], []
    deps = fake_deps([row], calls)
    deps.last_runs = lambda: {("agentflow", "fastpath_events_directive.md"): LAPTOP_RUN}
    deps.set_status = lambda *a, **k: writes.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, running=0)
    return out, writes


def test_the_tick_leaves_a_foreign_claim_alone(tmp_path):
    out, writes = _maintain(tmp_path, OLD_LOG + (LAPTOP_CLAIM, TOWER_CLAIM))
    assert writes == [] and out["blocked"] == []


def test_the_tick_still_blocks_its_own_dead_run(tmp_path):
    out, writes = _maintain(tmp_path, OLD_LOG + (LAPTOP_CLAIM,))
    assert out["blocked"] == ["AgentFlow/Fastpath_Events_Directive.md"]
    assert writes[0][0][2:4] == ("Blocked", "In progress")


def test_the_overseer_does_not_call_a_foreign_claim_dead(tmp_path):
    row = d("AgentFlow", "Fastpath_Events_Directive.md", "In progress", assigned="claude")
    deps = fake_deps([row], [])
    deps.last_runs = lambda: {("agentflow", "fastpath_events_directive.md"): LAPTOP_RUN}
    row.queue_log = OLD_LOG + (LAPTOP_CLAIM, TOWER_CLAIM)
    assert not overseer._run_dead(row, deps, lambda *a: False, NOW, install="personal-laptop")
    row.queue_log = OLD_LOG + (LAPTOP_CLAIM,)
    assert overseer._run_dead(row, deps, lambda *a: False, NOW, install="personal-laptop")


# --- Approved with a dead run record: the same cross-install gap, plus a stale-record one ---
#
# The "In progress" branch above guards with _foreign_claim because a foreign
# install's live claim is visible as a "-> In progress" log entry. The
# "Approved" watchdog (dead pid, no branch commits -> diagnose and Block) had
# no such guard: this install's own stale dead-pid record from an earlier,
# already-Blocked attempt can still be sitting in runs.jsonl when Robert
# re-approves the directive and ANOTHER install picks it up. Until this
# install's next pull shows that install's "-> In progress" claim, its tick
# would Block a directive that is running live elsewhere.


def _maintain_approved(tmp_path, log, run, *, name="personal-laptop", assigned="devin",
                       branch_has_commits=False):
    s = settings(tmp_path)
    s.name = name
    row = d("AgentFlow", "Fastpath_Events_Directive.md", "Approved", assigned=assigned)
    row.queue_log = log
    calls, writes = [], []
    deps = fake_deps([row], calls)
    deps.last_runs = lambda: {("agentflow", "fastpath_events_directive.md"): run}
    deps.pid_alive = lambda pid: False
    deps.branch_has_commits = lambda repo, branch: branch_has_commits
    deps.set_status = lambda *a, **k: writes.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, running=0)
    return out, writes, calls


def test_an_approved_row_claimed_by_another_install_is_left_alone(tmp_path):
    """The scenario itself: a re-approval this install hasn't synced the
    In-progress claim for yet must not be Blocked from a stale local record."""
    out, writes, calls = _maintain_approved(
        tmp_path, OLD_LOG + (LAPTOP_CLAIM, TOWER_CLAIM), LAPTOP_RUN)
    assert writes == [] and out["blocked"] == []
    assert not any(c[0] == "redispatch" for c in calls if isinstance(c, tuple))


def test_an_approved_dead_run_record_older_than_the_latest_approval_still_redispatches(tmp_path):
    """The record predates the row's own re-approval: it describes a finished,
    already-judged attempt, not evidence this Approved row is dead now. It must
    not Block - and it must not swallow the row either: a stale record launched
    nothing under this approval, so the row falls through to the ordinary
    redispatch like any record-less Approved row (Auto_Verify_Merge_2 sat
    Approved and silent for a day on exactly this, 2026-09-29)."""
    stale_run = {"pid": 4242, "started": "2026-09-23T22:39:10", "log": "nope.log"}
    reapproved = ("2026-09-23 20:00 · robert-claude · Blocked → Queued — retry",
                 "2026-09-24 09:00 · robert-claude · Queued → Approved — retry")
    out, writes, calls = _maintain_approved(tmp_path, reapproved, stale_run)
    assert writes == [] and out["blocked"] == []
    assert ("redispatch", "AgentFlow", "Fastpath_Events_Directive.md") in calls


def test_an_approved_dead_run_started_after_the_approval_still_blocks(tmp_path):
    """A record that postdates the latest Approved stamp is a real attempt
    under the current approval: the existing dead-pid diagnose-and-Block
    behaviour is unchanged."""
    fresh_run = {"pid": 4242, "started": "2026-09-24T09:05:00", "log": "nope.log"}
    reapproved = ("2026-09-24 09:00 · robert-claude · Queued → Approved — retry",)
    out, writes, calls = _maintain_approved(tmp_path, reapproved, fresh_run)
    assert out["blocked"] == ["AgentFlow/Fastpath_Events_Directive.md"]
    assert writes[0][0][2:4] == ("Blocked", "Approved")


def test_an_approved_row_host_scoped_to_a_sibling_install_is_left_alone(tmp_path):
    """A row host-scoped to another install (devin-tower) is never this
    install's (personal-laptop) to judge, even with a dead-pid record of our
    own and no queue_log entries at all to read a foreign claim from."""
    stale_run = {"pid": 4242, "started": "2026-09-23T22:39:10", "log": "nope.log"}
    out, writes, calls = _maintain_approved(tmp_path, (), stale_run, assigned="devin-tower")
    assert writes == [] and out["blocked"] == []
    assert not any(c[0] == "redispatch" for c in calls if isinstance(c, tuple))
