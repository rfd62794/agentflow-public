"""merge_hold_clear: the one hold predicate the gate and every sweep share.

Robert's decision of 2026-12-13 (register D-209): trusted agents may clear
merge holds. Realistic data throughout: every PR and every comment comes from
rfd62794, the one login the install's [accounts.*] tables declare, so actors
are told apart only by their own `held-by:` / `cleared-by:` lines.
"""

from types import SimpleNamespace

from agentflow_loop import (
    merge_builder,
    merge_defer,
    merge_hold_clear,
    merge_ready,
    merge_review,
    merge_unblock,
)

H = "a" * 40
H2 = "c" * 40
OWNER = "rfd62794"
TRUSTED = frozenset({OWNER})
BUILDER = "devin"
HOLD = "needs-robert: CHANGES-NEEDED at head 7f73c6d\nheld-by: claude-reviewer"
ROBERT = "needs-robert: hold this one for me"


def clear(by="claude-duet-overseer", pin=H[:12]):
    return f"hold-clear: superseded at {pin}\ncleared-by: {by}"


def live(bodies, *, logins=None, head=H, builder=BUILDER, files=(), trusted=TRUSTED):
    return merge_hold_clear.live_holds(
        bodies, authors=logins or [OWNER] * len(bodies), trusted_logins=trusted,
        head=head, builder=builder, files=files)


def view(bodies, *, head=H, files=()):
    return {"author": {"login": OWNER}, "headRefOid": head,
            "files": [{"path": f} for f in files],
            "comments": [{"body": b, "author": {"login": OWNER}} for b in bodies]}


# --- the rules -----------------------------------------------------------------

def test_a_signed_clear_drops_an_earlier_signed_agent_hold():
    assert live([HOLD, clear()]) == []


def test_an_unsigned_hold_is_roberts_and_no_clear_lifts_it():
    assert live([ROBERT, clear()]) == [0]
    assert live([ROBERT, clear(by="robert")]) == [0]


def test_a_hold_with_two_held_by_lines_is_roberts():
    assert live([HOLD + "\nheld-by: other-agent", clear()]) == [0]


def test_the_holder_cannot_clear_its_own_hold():
    assert live([HOLD, clear(by="Claude-Reviewer")]) == [0]


def test_the_builder_cannot_clear_and_an_unknown_builder_clears_nothing():
    assert live([HOLD, clear(by="DEVIN")]) == [0]
    assert live([HOLD, clear()], builder=None) == [0]


def test_a_bare_builder_name_covers_its_whole_family():
    """Queue logs record `devin` for whichever Devin ran, so a Devin signing
    `devin-tower-overseer` cannot clear a hold on a `devin`-built PR (the
    reviewer's reproduction), nor the other way round."""
    assert live([HOLD, clear(by="devin-tower-overseer")]) == [0]
    assert live([HOLD, clear(by="devin")], builder="devin-tower-overseer") == [0]
    assert live([HOLD, clear(by="robert-devin-laptop")]) == [0]
    assert live([HOLD, clear(by="claude-duet-overseer")]) == []


def test_same_actor_is_alias_aware_and_fails_closed():
    groups = merge_hold_clear.actor_groups()

    def same(a, b):
        return merge_hold_clear.same_actor(a, b, groups)

    assert same("devin", "devin-tower-overseer") and same("devin-tower-overseer", "devin")
    assert same("claude", "claude-duet-overseer")
    assert not same("devin", "subagent-of-devin")    # own subagents are separate (is_self_review)
    assert same("", "claude-duet-overseer") and same("devin", None)
    assert not same("claude-reviewer", "claude-duet-overseer")
    assert not same("devin", "claude-duet-overseer")


def test_the_holder_cannot_clear_under_another_name_of_its_family():
    devin_hold = "needs-robert: look\nheld-by: devin"
    assert live([devin_hold, clear(by="devin-tower-overseer")], builder="claude-tower") == [0]
    assert live([devin_hold, clear()], builder="claude-tower") == []


def test_only_a_queue_row_names_the_builder_a_clear_trusts():
    """builder_of falls back to the PR author's account, and every account
    maps to rfd62794 - so with no row, row_builder says nobody and nothing
    clears, while builder_of's answer for its other callers is unchanged."""
    settings = SimpleNamespace(accounts={"claude": {"github": OWNER},
                                         "devin": {"github": OWNER}})
    pr_view = {"author": {"login": OWNER}}
    assert merge_builder.builder_of(pr_view, [], settings) == "claude"
    assert merge_builder.row_builder([]) is None
    log = ["- 2026-12-13 10:00 · devin (delegated) · In progress → Review — built"]
    assert merge_builder.row_builder(log) == "devin"
    assert merge_builder.builder_of(pr_view, log, settings) == "devin"
    assert live([HOLD, clear()], builder=merge_builder.row_builder([])) == [0]


def test_a_view_without_a_file_list_keeps_every_hold():
    v = view([HOLD, clear()])
    del v["files"]
    assert merge_hold_clear.pr_files(v) is None
    assert merge_hold_clear.view_holds(v, TRUSTED, builder=BUILDER) == [HOLD]


def test_a_hold_on_an_owner_or_rule_file_stays_roberts():
    for path in ("RULES.md", "AGENTS.md", "packages/queue/devin_rules.json",
                 "pyproject.toml", ".github/workflows/ci.yml", "deploy.sh"):
        assert live([HOLD, clear()], files=["src/x.py", path]) == [0], path
    assert live([HOLD, clear()], files=None) == [0]          # unread: fail closed


def test_a_clear_drops_agent_holds_and_keeps_roberts_beside_them():
    bodies = [HOLD, ROBERT, clear()]
    assert live(bodies) == [1]
    assert merge_hold_clear.view_holds(view(bodies), TRUSTED, builder=BUILDER) == [ROBERT]


def test_a_clear_keeps_a_hold_by_its_own_actor_and_drops_the_others():
    other = "needs-robert: flaky\nheld-by: claude-duet-overseer"
    assert live([HOLD, other, clear()]) == [1]


def test_the_clear_must_come_from_a_trusted_login():
    assert live([HOLD, clear()], logins=[OWNER, "stranger"]) == [0]
    assert live([HOLD, clear()], logins=["stranger", OWNER]) == [0]   # untrusted hold


def test_the_pin_must_name_the_current_head_with_seven_or_more_chars():
    assert live([HOLD, clear(pin=H2[:12])]) == [0]
    assert live([HOLD, clear(pin=H[:6])]) == [0]
    assert live([HOLD, clear()], head=None) == [0]


def test_a_clear_without_its_signature_or_with_extra_text_is_a_no_op():
    assert live([HOLD, f"hold-clear: superseded at {H[:12]}"]) == [0]
    assert live([HOLD, "hold-clear:"]) == [0]
    assert live([HOLD, clear() + "\nalso merge it now"]) == [0]


def test_a_later_needs_robert_holds_again():
    assert live([HOLD, clear(), "needs-robert: two\nheld-by: claude-reviewer"]) == [2]


def test_bodies_only_keeps_the_old_answer():
    assert merge_hold_clear.live_holds([HOLD, clear()]) == [0]
    assert merge_defer.hold_comment([HOLD, clear()])


def test_the_tools_own_defer_record_is_no_hold():
    note = "needs-robert: no review\n\nPosted by `agentflow merge` as devin."
    assert merge_hold_clear.live_holds([note], authors=[OWNER]) == []


def test_merge_defer_hold_comment_is_the_shared_predicate():
    kw = {"authors": [OWNER, OWNER], "trusted_logins": TRUSTED, "head": H, "builder": BUILDER}
    assert not merge_defer.hold_comment([HOLD, clear()], **kw)
    assert merge_defer.hold_comment([ROBERT, clear()], **kw)


# --- parity: the sweep, merge-unblock and the gate give one answer ------------

def _seams(**over):
    base = {"trusted_logins": TRUSTED, "builder": lambda branch, v: BUILDER,
            "diff": None, "directive_status": None}
    base.update(over)
    return SimpleNamespace(**base)


PR = {"number": 1, "headRefName": "b1"}


def test_merge_ready_owner_hold_reads_the_same_clear():
    assert merge_ready._owner_hold(_seams(), PR, view([HOLD, clear()])) is None
    assert merge_ready._owner_hold(_seams(), PR, view([ROBERT, clear()])) == \
        "a needs-robert: comment"


def test_merge_ready_seams_without_logins_or_builder_clear_nothing():
    cleared = view([HOLD, clear()])
    for seams in (_seams(trusted_logins=None), _seams(builder=None)):
        assert merge_ready._owner_hold(seams, PR, cleared) == "a needs-robert: comment"


def test_an_owner_path_hold_stands_against_a_valid_clear():
    reason = merge_ready._owner_hold(_seams(), PR, view([HOLD, clear()], files=["RULES.md"]))
    assert reason == "a needs-robert: comment"
    reason = merge_ready._owner_hold(_seams(), PR, view([], files=["RULES.md"]))
    assert reason and reason.startswith("touches ")


def test_merge_unblock_names_only_a_hold_that_still_stands():
    settings = SimpleNamespace(accounts={"robert": {"github": OWNER}})
    assert merge_unblock._needs_robert_text(view([HOLD, clear()]), settings, BUILDER) == ""
    assert merge_unblock._needs_robert_text(view([ROBERT, clear()]), settings,
                                            BUILDER) == ROBERT
    assert merge_unblock._needs_robert_text(view([HOLD, clear()]), settings) != ""


def test_a_hold_clear_is_neither_a_review_approval_nor_a_rejection():
    """The review gate used to read the clear's "hold" and head sha as a
    rejection at that head, so a cleared PR still never merged."""
    for body in (clear(), f"hold-clear: superseded at {H}"):
        assert merge_hold_clear.is_clear_comment(body)
        changes, approval = merge_review._from_comments(
            [{"body": body, "author": {"login": OWNER}}], H, TRUSTED, None)
        assert not changes and approval is None
    changes, approval = merge_review._from_comments(
        [{"body": clear() + "\nbut changes needed", "author": {"login": OWNER}}],
        H, TRUSTED, None)
    assert changes and approval is None


def test_a_hold_clear_never_hides_a_needs_changes_review():
    comments = [{"body": f"VERDICT: CHANGES-NEEDED @ {H}", "author": {"login": OWNER}},
                {"body": clear(), "author": {"login": OWNER}}]
    changes, approval = merge_review._from_comments(comments, H, TRUSTED, None)
    assert changes and approval is None


# --- one agent, two names: the published docs/identity/*.actors lists ---------

PAIRS = [("devin-ide", "devin-tower-overseer"),            # tower-b.actors
         ("robert-claude-tower", "claude-tower-overseer"),  # tower-b.actors
         ("grokbot", "grok-overseer")]                      # grokbot.actors


def test_the_builder_cannot_clear_under_a_name_its_actors_file_also_lists():
    for built, by in PAIRS:
        for b, c in ((built, by), (by, built)):
            assert live([HOLD, clear(by=c)], builder=b) == [0], (b, c)


def test_the_holder_cannot_clear_under_a_name_its_actors_file_also_lists():
    for held, by in PAIRS:
        for h, c in ((held, by), (by, held)):
            hold = f"needs-robert: look\nheld-by: {h}"
            assert live([hold, clear(by=c)], builder="claude-duet-overseer") == [0], (h, c)


def test_agents_of_different_installs_stay_distinct():
    groups = merge_hold_clear.actor_groups()
    assert groups is not None
    assert not merge_hold_clear.same_actor("claude-duet-overseer",
                                           "claude-cloud-overseer", groups)
    hold = "needs-robert: look\nheld-by: claude-cloud-overseer"
    assert live([hold, clear(by="claude-duet-overseer")], builder="devin-ide") == []


def test_unreadable_identity_files_let_nobody_clear(monkeypatch):
    monkeypatch.setattr(merge_defer, "_install_actors", lambda seams: {})
    assert merge_hold_clear.actor_groups() is None
    assert live([HOLD, clear()]) == [0]
    assert merge_hold_clear.same_actor("claude-duet-overseer", "claude-cloud-overseer")


def test_a_builder_no_actors_file_names_counts_as_unknown():
    """`agentflow-tick` is in no .actors file: its aliases are unknown, so
    no clear counts - as with no builder at all."""
    groups = merge_hold_clear.actor_groups()
    assert not any("agentflow-tick" in g for g in groups)
    assert live([HOLD, clear()], builder="agentflow-tick") == [0]
    assert live([HOLD, clear()], builder="devin") == []         # a published name
