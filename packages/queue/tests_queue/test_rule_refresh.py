"""Pure-function tests for rule_refresh: the stale-snapshot diff and the
narrow refresh gate (class-(d), 2026-09-26 evidence review)."""

from directive_queue_mcp import rule_refresh


def test_stale_reports_rules_added_to_and_removed_from_the_live_set():
    added, removed = rule_refresh.stale(
        ["Exec(a)", "Exec(b)"], ["Exec(deny-old)"],
        ["Exec(a)", "Exec(b)", "Exec(c)"], ["Exec(deny-new)"])
    assert added == ["Exec(c)", "Exec(deny-new)"]
    assert removed == ["Exec(deny-old)"]


def test_stale_an_empty_diff_is_two_empty_lists():
    assert rule_refresh.stale(["Exec(a)"], ["Exec(d)"],
                              ["Exec(a)"], ["Exec(d)"]) == ([], [])


def test_refresh_needed_true_when_live_adds_an_allow_and_drops_no_deny():
    assert rule_refresh.refresh_needed(
        ["Exec(a)"], ["Exec(d)"],
        ["Exec(a)", "Exec(new-allow)"], ["Exec(d)"]) is True


def test_refresh_needed_false_on_identical_sets():
    assert rule_refresh.refresh_needed(
        ["Exec(a)"], ["Exec(d)"],
        ["Exec(a)"], ["Exec(d)"]) is False


def test_an_added_deny_alone_does_not_trigger_a_refresh():
    """A deny added after the run started is applied at the next write for any
    reason - it never waits for this flag, and it is not by itself a reason to
    rewrite the run's config."""
    assert rule_refresh.refresh_needed(
        ["Exec(a)"], ["Exec(d)"],
        ["Exec(a)"], ["Exec(d)", "Exec(new-deny)"]) is False


def test_an_added_deny_does_not_block_a_refresh_an_added_allow_triggered():
    """The same write that carries the new allow carries the new deny too."""
    assert rule_refresh.refresh_needed(
        ["Exec(a)"], ["Exec(d)"],
        ["Exec(a)", "Exec(new-allow)"], ["Exec(d)", "Exec(new-deny)"]) is True


def test_a_dropped_deny_blocks_the_refresh_and_stale_reports_it():
    """A snapshot holding a deny the live set dropped is reported, not
    refreshed - rewriting would silently bless the drop."""
    snap_allow, snap_deny = ["Exec(a)"], ["Exec(d)", "Exec(d-old)"]
    live_allow, live_deny = ["Exec(a)", "Exec(new-allow)"], ["Exec(d)"]
    assert rule_refresh.refresh_needed(snap_allow, snap_deny,
                                       live_allow, live_deny) is False
    _added, removed = rule_refresh.stale(snap_allow, snap_deny,
                                         live_allow, live_deny)
    assert removed == ["Exec(d-old)"]


def test_a_removed_allow_alone_does_not_trigger_a_refresh():
    """A rule leaving the allow set narrows the snapshot by itself; nothing is
    gained by rewriting the file for it."""
    assert rule_refresh.refresh_needed(
        ["Exec(a)", "Exec(gone)"], ["Exec(d)"],
        ["Exec(a)"], ["Exec(d)"]) is False


def test_a_corrupt_empty_or_wrong_type_snapshot_returns_the_snapshot_unraised(
        tmp_path, monkeypatch):
    """The refresh seam must never cost the resume: whatever shape the saved
    .devin.json is in, the original path comes back and nothing raises."""
    from directive_queue_mcp import config, runner
    monkeypatch.setattr(config, "rule_refresh_enabled", lambda env=None: True)
    monkeypatch.setattr(config, "rule_refresh_dry_run", lambda env=None: False)
    for name, content in (("corrupt", "{not json"), ("empty", ""),
                          ("list", "[]"), ("string", '"x"'),
                          ("perms-wrong-type", '{"permissions": []}'),
                          ("lists-wrong-type",
                           '{"permissions": {"allow": "x", "deny": 1}}')):
        snap = tmp_path / f"{name}.devin.json"
        snap.write_text(content, encoding="utf-8")
        assert runner._rule_refreshed_config(
            snap, tmp_path, {}, tmp_path / "n.log") == snap, name
