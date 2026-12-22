"""harness_rows: which repos are the harness, what a blocker is, who counts
as a person, and the external-first ordering."""

from types import SimpleNamespace

from agentflow_loop import harness_rows

PEOPLE = frozenset({"robert-claude", "robert-claude-laptop", "devin-overseer"})


def _settings(harness=None):
    return SimpleNamespace(harness=harness)


def test_agentflow_is_the_default_harness_repo():
    s = _settings()
    assert harness_rows.is_harness_repo(s, "AgentFlow")
    assert harness_rows.is_harness_repo(s, "agentflow")     # case-insensitive
    assert not harness_rows.is_harness_repo(s, "Other")
    assert not harness_rows.is_harness_repo(s, None)


def test_harness_repos_is_configurable_and_malformed_safe():
    s = _settings({"harness_repos": ["HarnessRepo", "Second"]})
    assert harness_rows.is_harness_repo(s, "second")
    assert not harness_rows.is_harness_repo(s, "AgentFlow")
    for bad in ("AgentFlow", 42, {"a": 1}):
        s = _settings({"harness_repos": bad})
        assert harness_rows.harness_repos(s) == ("AgentFlow",)


def test_urgent_is_a_blocker():
    assert harness_rows.is_blocker(SimpleNamespace(priority="urgent"))
    assert not harness_rows.is_blocker(SimpleNamespace(priority="high"))
    assert not harness_rows.is_blocker(SimpleNamespace())


def test_rank_and_order_put_external_and_blockers_first():
    s = _settings()
    ext = SimpleNamespace(repo="Other", priority=None)
    blocked_h = SimpleNamespace(repo="AgentFlow", priority="urgent")
    plain_h = SimpleNamespace(repo="AgentFlow", priority=None)
    assert harness_rows.rank(s, ext) == 0
    assert harness_rows.rank(s, blocked_h) == 0
    assert harness_rows.rank(s, plain_h) == 1
    items = [plain_h, ext, blocked_h,
             SimpleNamespace(repo="AgentFlow", priority=None)]
    out = harness_rows.order(items, s, repo_of=lambda d: d.repo,
                             priority_of=lambda d: d.priority)
    assert out[:2] == [ext, blocked_h]                       # rank order, stable
    assert out[2:] == [plain_h, items[3]]


def _log(*entries):
    return entries


def test_approved_by_person_truth_table():
    human = ("2026-11-08 08:36 · robert-claude · Queued → Approved — go",)
    delegate = ("- 2026-11-08 09:00 · devin-overseer · Queued → Approved — ok",)
    # Queued->Approved is human-only, so every overseer/devin-ide approval
    # carries the "(delegated)" stamp queue_block renders - it must still count.
    delegated_in_set = ("2026-11-08 09:00 · devin-overseer (delegated) · "
                        "Queued → Approved — ok",)
    delegated_suffix_actor = ("2026-11-08 09:00 · devin-tower-overseer "
                              "(delegated) · Queued → Approved — ok",)
    for actor in ("agentflow-tick", "backlog-policy", "dispatcher"):
        log = (f"2026-11-08 08:36 · {actor} · Queued → Approved — auto",)
        assert harness_rows.approved_by_person(log, PEOPLE) is False
    retry = ("2026-11-08 08:36 · agentflow-tick · Queued → Approved — "
             "auto-retry 1/1: run pid 1 is gone and the directive never moved",)
    assert harness_rows.approved_by_person((), PEOPLE) is False
    assert harness_rows.approved_by_person(human, PEOPLE) is True
    assert harness_rows.approved_by_person(delegate, PEOPLE) is True
    assert harness_rows.approved_by_person(delegated_in_set, PEOPLE) is True
    assert harness_rows.approved_by_person(delegated_suffix_actor, PEOPLE) is True
    assert harness_rows.approved_by_person(retry, PEOPLE) is False
    # The newest NON-auto Approved entry counts: an auto-retry is skipped.
    mixed = human + retry
    assert harness_rows.approved_by_person(mixed, PEOPLE) is True
    machine = ("2026-11-08 08:40 · backlog-policy · Queued → Approved — p",)
    assert harness_rows.approved_by_person(human + machine, PEOPLE) is False


def test_auto_work_allowed_truth_table():
    s = _settings()
    machine_log = ("2026-11-08 08:36 · backlog-policy · Queued → Approved — p",)
    human_log = ("2026-11-08 08:36 · robert-claude · Queued → Approved — go",)
    assert harness_rows.auto_work_allowed(
        s, SimpleNamespace(repo="Other", queue_log=machine_log), PEOPLE)
    assert harness_rows.auto_work_allowed(
        s, SimpleNamespace(repo="AgentFlow", priority="urgent",
                           queue_log=machine_log), PEOPLE)
    assert harness_rows.auto_work_allowed(
        s, SimpleNamespace(repo="AgentFlow", queue_log=human_log), PEOPLE)
    assert not harness_rows.auto_work_allowed(
        s, SimpleNamespace(repo="AgentFlow", queue_log=machine_log), PEOPLE)
    assert not harness_rows.auto_work_allowed(
        s, SimpleNamespace(repo="AgentFlow", queue_log=()), PEOPLE)


def test_a_person_approval_survives_an_auto_retry():
    approved = "2026-11-08 08:00 · robert-claude-laptop · Queued → Approved — go"
    died = "2026-11-08 08:30 · agentflow-tick · In progress → Blocked — run died"
    retry = ("2026-11-08 08:36 · agentflow-tick · Blocked → Approved — "
             "auto-retry 1/1: run pid 1 is gone and the directive never moved")
    assert harness_rows.approved_by_person((approved, died, retry), PEOPLE) is True
    # An auto-retry with no person approval behind it is still not a person.
    assert harness_rows.approved_by_person((died, retry), PEOPLE) is False
    machine = "2026-11-08 08:00 · backlog-policy · Queued → Approved — p"
    assert harness_rows.approved_by_person((machine, retry), PEOPLE) is False


def test_a_person_approval_survives_a_dispatch_rollback():
    """A rollback writes `In progress -> Approved` as the dispatcher; it must
    not shadow the person's approval behind it (13 rows held on 2026-12-01)."""
    approved = "2026-11-20 13:38 · devin-tower-overseer (delegated) · Queued → Approved — go"
    rollback = ("2026-11-20 15:26 · dispatcher · In progress → Approved — "
                "dispatch rolled back: stale dispatch marker (stage provision)")
    assert harness_rows.approved_by_person((approved, rollback), PEOPLE | {"devin-tower-overseer"}) is True
    assert harness_rows.approved_by_person((approved, rollback), harness_rows.people()) is True
    # A rollback with no person approval anywhere is still not a person.
    assert harness_rows.approved_by_person((rollback,), PEOPLE) is False
    machine = "2026-11-20 13:38 · backlog-policy · Queued → Approved — p"
    assert harness_rows.approved_by_person((machine, rollback), PEOPLE) is False
    # A dispatcher approval whose note is NOT a rollback is still not a person.
    plain = "2026-11-20 15:26 · dispatcher · Queued → Approved — auto"
    assert harness_rows.approved_by_person((approved, plain), PEOPLE) is False


def test_the_trim_rollback_log_shape_still_counts_the_person_approval():
    """The live 2026-11-15 Trim_Dead_Code shape: robert-claude-laptop's
    approval sits one entry behind the dispatcher's stale-marker rollback."""
    approved = ("2026-11-15 21:19 · robert-claude-laptop · Queued → Approved — "
                "lint override: allow harness fix")
    dispatched = ("2026-11-15 21:40 · dispatcher · Approved → In progress — "
                  "dispatched devin")
    rollback = ("2026-11-15 21:54 · dispatcher · In progress → Approved — "
                "dispatch rolled back: stale dispatch marker (stage provision)")
    assert harness_rows.approved_by_person((approved, dispatched, rollback), PEOPLE) is True


def test_a_date_only_overseer_approval_counts():
    """Hand-written overseer entries carry no HH:MM; they must still match."""
    people = harness_rows.people()
    dated = "2026-11-24 · devin-tower-overseer · none → Approved — claude-tower fix"
    assert harness_rows.approved_by_person((dated,), people) is True
    assert harness_rows.approved_by_person((dated.replace("devin-tower-overseer", "dispatcher"),), people) is False
    # The timed form keeps working.
    timed = "2026-11-24 09:15 · devin-tower-overseer · none → Approved — go"
    assert harness_rows.approved_by_person((timed,), people) is True


def test_every_real_approver_actor_counts_as_a_person():
    """The actors seen on `-> Approved` entries in this repo's git log and
    queue logs, run through the production people() set."""
    people = harness_rows.people()
    for actor in ("robert-claude", "robert-claude-laptop", "robert-claude-tower",
                  "robert-slack", "claude-laptop", "devin-overseer",
                  "devin-tower-overseer", "devin-home-overseer",
                  "devin-laptop-overseer", "devin-ide", "devin"):
        log = (f"2026-11-08 08:36 · {actor} · Queued → Approved — go",)
        assert harness_rows.approved_by_person(log, people) is True, actor
    for actor in ("dispatcher", "agentflow-tick", "backlog-policy"):
        log = (f"2026-11-08 08:36 · {actor} · Queued → Approved — auto",)
        assert harness_rows.approved_by_person(log, people) is False, actor
