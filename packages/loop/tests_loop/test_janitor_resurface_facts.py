"""janitor_resurface_facts: pure classification facts - no I/O, canned
readings only."""

from datetime import datetime, timedelta, timezone

from agentflow_loop import janitor_resurface_facts as facts

NOW = datetime(2026, 10, 15, 15, 0, 0, tzinfo=timezone.utc)
CFG = {"wip_age_days": 3, "approved_age_hours": 24, "human_age_days": 14}


def test_class_order_matches_the_directive_table():
    assert facts.CLASSES == (
        "protected", "peer_owned", "unpushed_branch", "status_lost",
        "orphan_worktree", "wip_dirty", "approved_never_dispatched",
        "review_no_pr", "needs_human", "unknown")


def test_repo_tail_parses_dispatch_names():
    assert facts.repo_tail("Repo--some-slug") == ("Repo", "some-slug")
    assert facts.repo_tail("plain-dir") is None
    assert facts.repo_tail("") is None


def test_slug_forms_cover_the_truncated_shape():
    forms = facts.slug_forms("AgentFlow", "Very_Long_Name_Directive" * 3)
    assert facts._norm("Very_Long_Name_Directive" * 3) in forms
    assert any(f.startswith("agentflow-") for f in forms)


def test_log_stamp_parsing():
    log = ("2026-10-14 09:00 · robert-claude · Queued → Approved",
           "2026-10-15 10:30 · devin · Approved → In progress")
    assert facts.status_stamp(log, "Approved") == datetime(2026, 10, 14, 9, 0)
    assert facts.newest_stamp(log) == datetime(2026, 10, 15, 10, 30)
    assert facts.status_stamp((), "Approved") is None


def test_last_actor_strips_the_delegated_suffix():
    log = ("2026-10-15 10:00 · devin-ide (delegated) · Queued → Approved",)
    assert facts.last_actor(log) == "devin-ide"
    assert facts.last_actor(()) == ""


def test_peer_actor_names_a_peer_suffix():
    log = ("2026-10-15 10:00 · devin-laptop · Approved → In progress — x",)
    assert facts.peer_actor(log, peer_suffixes=("laptop",),
                            peer_installs=("personal-laptop",)) == "devin-laptop"


def test_peer_actor_names_a_peer_install_in_the_note():
    log = ("2026-10-15 10:00 · dispatcher · Approved → In progress — "
           "dispatched devin on personal-laptop in C:/x",)
    assert facts.peer_actor(log, peer_suffixes=("laptop",),
                            peer_installs=("personal-laptop",)) == "personal-laptop"


def test_peer_actor_none_for_own_install():
    log = ("2026-10-15 10:00 · devin-tower · Approved → In progress — x",)
    assert facts.peer_actor(log, peer_suffixes=("laptop",),
                            peer_installs=("personal-laptop",)) is None


def test_for_each_ref_parsing():
    text = "main\x001760000000\x00mirror-user\nfeature/x\x001759000000\x00Devin\n"
    rows = facts.parse_for_each_ref(text)
    assert rows[0] == {"name": "main", "committed": 1760000000.0,
                       "committer": "mirror-user"}
    assert rows[1]["name"] == "feature/x"


def test_branch_scope_is_exactly_the_two_namespaces():
    assert facts.branch_in_scope("directive/foo")
    assert facts.branch_in_scope("feature/foo")
    assert not facts.branch_in_scope("main")
    assert not facts.branch_in_scope("directive/main")   # never-push name
    assert not facts.branch_in_scope("wip/foo")


def test_age_hours_on_epoch_iso_and_datetime():
    local = NOW.astimezone().replace(tzinfo=None)
    assert facts.age_hours(NOW.timestamp() - 7200, NOW) == 2.0
    assert facts.age_hours((local - timedelta(hours=2)).isoformat(), NOW) == 2.0
    assert facts.age_hours(local - timedelta(hours=2), NOW) == 2.0
    assert facts.age_hours(None, NOW) is None
    assert facts.age_hours("junk", NOW) is None


def _row(**kw):
    base = {"item": "row", "repo": "Repo", "file": "F.md", "status": "Queued",
            "assigned_to": "devin", "protected": False, "peer": None,
            "has_run": True, "remote_tip_ahead": False, "branch_pushed": False,
            "has_open_pr": None, "approved_age_h": None, "row_age_h": None}
    base.update(kw)
    return base


def test_classify_protected_wins_first():
    cls, _ = facts.classify(_row(status="Review", remote_tip_ahead=True,
                                 protected=True), CFG)
    assert cls == "protected"


def test_classify_peer_owned_second():
    cls, _ = facts.classify(_row(status="Review", remote_tip_ahead=True,
                                 peer="devin-laptop"), CFG)
    assert cls == "peer_owned"


def test_classify_status_lost_on_a_review_row():
    cls, reason = facts.classify(
        _row(status="Review", remote_tip_ahead=True, branch_pushed=True,
             has_open_pr=False), CFG)
    assert cls == "status_lost" and "ancestor" in reason


def test_status_lost_beats_review_no_pr_on_first_hit_order():
    cls, _ = facts.classify(_row(status="Review", remote_tip_ahead=True,
                                 branch_pushed=True, has_open_pr=False), CFG)
    assert cls == "status_lost"


def test_classify_approved_never_dispatched_needs_age_and_no_run():
    cls, _ = facts.classify(_row(status="Approved", has_run=False,
                                 approved_age_h=30), CFG)
    assert cls == "approved_never_dispatched"
    cls, _ = facts.classify(_row(status="Approved", has_run=False,
                                 approved_age_h=2), CFG)
    assert cls == "unknown"
    cls, _ = facts.classify(_row(status="Approved", has_run=True,
                                 approved_age_h=30), CFG)
    assert cls == "unknown"


def test_classify_review_no_pr_needs_pushed_branch_and_no_pr():
    cls, _ = facts.classify(_row(status="Review", branch_pushed=True,
                                 has_open_pr=False), CFG)
    assert cls == "review_no_pr"
    cls, _ = facts.classify(_row(status="Review", branch_pushed=True,
                                 has_open_pr=True), CFG)
    assert cls == "unknown"
    cls, _ = facts.classify(_row(status="Review", branch_pushed=True,
                                 has_open_pr=None), CFG)   # prs seam unanswered
    assert cls == "unknown"


def test_classify_needs_human_aged_robert_row_and_questionnaire():
    cls, _ = facts.classify(_row(assigned_to="robert", row_age_h=400), CFG)
    assert cls == "needs_human"
    cls, _ = facts.classify(_row(assigned_to="robert", row_age_h=10), CFG)
    assert cls == "unknown"
    cls, _ = facts.classify(
        _row(file="Auto_missing-direction-direction.md", row_age_h=400), CFG)
    assert cls == "needs_human"


def test_classify_branch_and_worktree_shapes():
    cls, _ = facts.classify({"item": "branch", "repo": "R",
                             "name": "directive/x", "remote": "origin",
                             "ahead": 3}, CFG)
    assert cls == "unpushed_branch"
    cls, _ = facts.classify({"item": "branch", "repo": "R",
                             "name": "directive/x", "remote": "origin",
                             "ahead": 0}, CFG)
    assert cls == "unknown"
    cls, _ = facts.classify({"item": "worktree", "repo": "R", "name": "R--x",
                             "row_live": False, "ahead_of_main": True,
                             "dirty": False, "idle_days": 0.1}, CFG)
    assert cls == "orphan_worktree"
    cls, _ = facts.classify({"item": "worktree", "repo": "R", "name": "R--x",
                             "row_live": True, "ahead_of_main": False,
                             "dirty": True, "idle_days": 5.0}, CFG)
    assert cls == "wip_dirty"
    cls, _ = facts.classify({"item": "worktree", "repo": "R", "name": "R--x",
                             "row_live": True, "ahead_of_main": False,
                             "dirty": True, "idle_days": 1.0}, CFG)
    assert cls == "unknown"
