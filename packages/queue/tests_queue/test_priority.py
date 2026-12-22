"""priority.py - the derivation table (band/unblocks/age/dispatch_key) plus the
order-linked Parent resolver. Directives here are SimpleNamespaces carrying only
the attributes band() reads, exactly the shape scanner.DirectiveInfo hands over.
"""

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import priority
from directive_queue_mcp.order_file import render_order
from agentflow_core.domain.order import Order

NOW = datetime(2026, 9, 28, 12, 0)


def d(**kw):
    base = dict(repo="DemoRepo", path=Path("X.md"), queue_log=(),
                priority=None, policy=None, parent=None, tier=None, family=None,
                depends_on=())
    base.update(kw)
    return SimpleNamespace(**base)


def _write_order(repo_root: Path, slug: str, status: str = "open") -> Path:
    orders_dir = repo_root / "docs" / "orders"
    orders_dir.mkdir(parents=True, exist_ok=True)
    path = orders_dir / f"{slug}.md"
    path.write_text(
        "# order\n\n" + render_order(Order(slug=slug, promise="ship it", status=status)) + "\n",
        encoding="utf-8")
    return path


# --- band(): the derivation table, first match wins -----------------------------


def test_the_override_field_wins_over_everything():
    for band_name in priority.BANDS:
        got, reason = priority.band(d(priority=band_name, tier="archived",
                                      policy="failing-test", repo="AgentFlow"))
        assert got == band_name and reason == f"override: {band_name}"


def test_a_non_band_priority_value_is_not_an_override():
    # A hand-edited "high-priority" or similar still parses (parse never fails)
    # but is no band - check_fields refuses writes on it, and band() derives.
    assert priority.band(d(priority="high-priority")) == ("normal", "default")


def test_tier_floor_beats_kind():
    for tier in ("archived", "cold", "external"):
        assert priority.band(d(tier=tier, policy="failing-test")) == ("low", "tier floor")


def test_fix_kinds_band_high():
    for kind in ("failing-test", "skipped-test"):
        assert priority.band(d(policy=kind)) == ("high", "PRIORITIES #1: the floor")


def test_a_subtask_stamp_is_not_a_fix_kind():
    # `subtask:failing-test` qualifies a subtask stamp, not a backlog finding:
    # the bare category "subtask" matches no kind rule, so it falls through to
    # the policy rules like any other generated directive.
    assert priority.band(d(policy="subtask:failing-test", repo="AgentFlow")) \
        == ("normal", "quality-floor work where it counts")


def test_policy_on_a_priority_repo_is_normal():
    for repo in priority.PRIORITY_REPOS:
        assert priority.band(d(repo=repo, policy="untested-module")) == \
            ("normal", "quality-floor work where it counts")


def test_policy_on_any_other_repo_is_low():
    assert priority.band(d(repo="VoidDrift", policy="todo-marker")) == ("low", "machine file")


def test_parked_tier_is_low():
    # After the policy rules, exactly as the table orders it.
    assert priority.band(d(tier="parked")) == ("low", "parked")
    # A parked repo's generated directive is a machine file, not "parked" -
    # rule 4/5 precedes rule 6 in the merged table.
    assert priority.band(d(tier="parked", repo="Other", policy="untested-module")) == \
        ("low", "machine file")


def test_tests_or_direction_kinds_are_normal_without_a_policy_row():
    # Rule 7 is unreachable through a Policy row today (rules 4/5 answer every
    # policy-carrying directive first - the closed Finding-kind mapping); it
    # still answers when a caller can supply a kind signal with no policy. The
    # closed mapping reads kind off .policy only, so this is the default path.
    assert priority.band(d(policy="missing-roadmap", repo="AgentFlow")) == \
        ("normal", "quality-floor work where it counts")


def test_default_is_normal():
    assert priority.band(d()) == ("normal", "default")
    assert priority.band(d(repo="AgentFlow")) == ("normal", "default")


def test_a_directive_without_the_new_fields_derives_default():
    # A bare scan object with none of the band inputs: no attribute may raise.
    assert priority.band(SimpleNamespace(repo="R")) == ("normal", "default")


# --- band() rule 3.5: order-linked children -------------------------------------


def test_an_open_order_parent_bands_high():
    resolver = lambda parent: "open" if parent == "weekly-order" else None
    got, reason = priority.band(d(parent="weekly-order"), order_status=resolver)
    assert (got, reason) == ("high", "order: weekly-order")


def test_an_order_parent_beats_a_machine_file():
    # Rule 3.5 sits ahead of the policy rules: a generated child under an open
    # order is this week's committed work, not a low machine file.
    resolver = lambda parent: "working"
    got, _ = priority.band(d(parent="o", policy="todo-marker", repo="Other"),
                           order_status=resolver)
    assert got == "high"


def test_terminal_order_statuses_fall_through():
    for status in ("shipped", "accepted", "returned"):
        resolver = lambda parent: status
        assert priority.band(d(parent="o"), order_status=resolver) == ("normal", "default")


def test_a_non_order_parent_falls_through():
    # resolver answers None: the Parent names no docs/orders/<slug>.md - a
    # plain sub-task parent is indistinguishable and unordered here.
    assert priority.band(d(parent="Parent_Directive.md"),
                         order_status=lambda parent: None) == ("normal", "default")


def test_no_resolver_means_no_order_lookup():
    # The default caller (tick, decisions) passes no order_status at all: a
    # Parent that IS an order slug simply derives normally this round.
    assert priority.band(d(parent="weekly-order")) == ("normal", "default")


def test_the_tier_floor_still_beats_an_order():
    # Rule 2 precedes 3.5: an archived repo's order-linked child floors to low.
    resolver = lambda parent: "open"
    assert priority.band(d(parent="o", tier="archived"), order_status=resolver) == \
        ("low", "tier floor")


# --- resolve_order_status / order_resolver ---------------------------------------


def test_resolve_order_status_reads_the_orders_dir(tmp_path):
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True)
    _write_order(repo, "weekly-order", status="working")
    assert priority.resolve_order_status(tmp_path, "DemoRepo", "weekly-order") == "working"
    # A Parent given as a filename resolves the same slug.
    assert priority.resolve_order_status(tmp_path, "DemoRepo", "weekly-order.md") == "working"


def test_resolve_order_status_is_none_for_a_plain_parent(tmp_path):
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs").mkdir()
    _write_order(repo, "weekly-order")
    assert priority.resolve_order_status(tmp_path, "DemoRepo", "Parent_Directive.md") is None
    assert priority.resolve_order_status(tmp_path, "DemoRepo", None) is None


def test_resolve_order_status_is_none_without_an_orders_dir(tmp_path):
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True)
    assert priority.resolve_order_status(tmp_path, "DemoRepo", "anything") is None
    assert priority.resolve_order_status(tmp_path, "OtherRepo", "anything") is None


def test_order_resolver_feeds_band(tmp_path):
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True)
    _write_order(repo, "weekly-order")
    resolver = priority.order_resolver(tmp_path, "DemoRepo")
    assert priority.band(d(parent="weekly-order"), order_status=resolver) == \
        ("high", "order: weekly-order")
    assert priority.band(d(parent="plain.md"), order_status=resolver) == ("normal", "default")


# --- unblocks_count --------------------------------------------------------------


def test_unblocks_count_at_zero_one_and_many():
    target = "A.md"
    none = priority.unblocks_count(target, [d(depends_on=()), d(depends_on=("B.md",))])
    one = priority.unblocks_count(target, [d(depends_on=("A.md",))])
    many = priority.unblocks_count(
        target, [d(depends_on=("a.MD",)),          # case-insensitive
                 d(depends_on=("B.md", "A.md")),
                 d(depends_on=("A.md", "A.md"))])  # one directive counts once
    assert (none, one, many) == (0, 1, 3)


def test_unblocks_count_does_not_match_a_repo_qualified_dep():
    # "OtherRepo:A.md" is a different repo's file - not a bare-filename match.
    assert priority.unblocks_count("A.md", [d(depends_on=("OtherRepo:A.md",))]) == 0
    assert priority.unblocks_count("A.md", [d(depends_on=None)]) == 0
    assert priority.unblocks_count(None, [d(depends_on=("A.md",))]) == 0


# --- age_seconds -------------------------------------------------------------------


def test_age_seconds_reads_the_first_log_stamp():
    directive = d(queue_log=("2026-09-27 12:00 · robert-claude · none → Queued",
                             "2026-09-28 11:00 · devin · Queued → Approved"))
    assert priority.age_seconds(directive, NOW) == 86400.0


def test_age_seconds_falls_back_to_mtime(tmp_path):
    path = tmp_path / "Old_Directive.md"
    path.write_text("# x\n", encoding="utf-8")
    directive = d(path=path)
    age = priority.age_seconds(directive, NOW)
    assert age >= 0.0 and isinstance(age, float)


def test_age_seconds_survives_a_missing_file_and_a_bad_stamp():
    directive = d(path=Path("definitely/not/here.md"),
                  queue_log=("not a timestamp",))
    assert priority.age_seconds(directive, NOW) == 0.0
    assert priority.age_seconds(d(queue_log=()), NOW) == 0.0


# --- dispatch_key -------------------------------------------------------------------


def test_dispatch_key_is_the_spec_tuple():
    blocker = d(path=Path("A.md"))
    dependent = d(path=Path("B.md"), depends_on=("A.md",))
    urgent = d(path=Path("U.md"), priority="urgent")
    all_d = [blocker, dependent, urgent]
    keys = {id(x): priority.dispatch_key(x, all_d, NOW) for x in all_d}
    assert keys[id(urgent)] == (priority.BAND_RANK["urgent"], 0, 0.0)
    assert keys[id(blocker)][0] == priority.BAND_RANK["normal"]
    assert keys[id(blocker)][1] == -1          # most-unblocking sorts ahead
    assert keys[id(dependent)][1] == 0


def test_dispatch_key_sorts_band_then_unblocks(tmp_path):
    urgent = d(path=tmp_path / "u.md", priority="urgent")
    blocker = d(path=tmp_path / "a.md")
    plain = d(path=tmp_path / "b.md")
    gated = d(path=tmp_path / "c.md", depends_on=("a.md",))
    pool = [plain, gated, urgent, blocker]
    names = [x.path.name for x in sorted(
        pool, key=lambda x: priority.dispatch_key(x, pool, NOW))]
    assert names == ["u.md", "a.md", "b.md", "c.md"]


# --- band(): the Review-pile starve rule (Queue_Generator_Balancing) -------------


def test_an_over_cap_policy_row_starves_to_low():
    # The generated row in an over-cap repo is the one that changes: on a
    # priority repo it would otherwise band normal ("quality-floor work").
    over = lambda repo: repo == "AgentFlow"
    got, reason = priority.band(d(repo="AgentFlow", policy="untested-module"),
                                pile_over_cap=over)
    assert (got, reason) == ("low", "repo Review pile at cap")


def test_an_over_cap_repo_without_a_policy_row_is_unchanged():
    # Hand-written work keeps its band - the rule starves the generator, never
    # the fix list.
    over = lambda repo: True
    assert priority.band(d(repo="AgentFlow"), pile_over_cap=over) == ("normal", "default")


def test_an_under_cap_policy_row_is_unchanged():
    under = lambda repo: False
    assert priority.band(d(repo="AgentFlow", policy="untested-module"),
                         pile_over_cap=under) == ("normal", "quality-floor work where it counts")
    # And a caller that never supplies the predicate keeps today's answer.
    assert priority.band(d(repo="AgentFlow", policy="untested-module")) == \
        ("normal", "quality-floor work where it counts")


def test_the_override_still_wins_over_the_starve_rule():
    over = lambda repo: True
    for band_name in ("urgent", "high"):
        got, reason = priority.band(d(repo="AgentFlow", policy="untested-module",
                                      priority=band_name), pile_over_cap=over)
        assert got == band_name and reason == f"override: {band_name}"


def test_fix_kinds_still_band_high_in_an_over_cap_repo():
    # Rule 3 precedes the starve rule: a generated fix is never starved.
    over = lambda repo: True
    for kind in ("failing-test", "skipped-test"):
        assert priority.band(d(repo="AgentFlow", policy=kind), pile_over_cap=over) == \
            ("high", "PRIORITIES #1: the floor")


def test_an_order_child_still_bands_high_in_an_over_cap_repo():
    # The order-linked rule sits ahead of the starve rule too.
    over = lambda repo: True
    got, reason = priority.band(d(repo="AgentFlow", parent="o", policy="todo-marker"),
                                order_status=lambda parent: "open",
                                pile_over_cap=over)
    assert (got, reason) == ("high", "order: o")


def test_dispatch_key_passes_pile_over_cap_through(tmp_path):
    generated = d(path=tmp_path / "g.md", repo="AgentFlow", policy="untested-module")
    hand = d(path=tmp_path / "h.md", repo="AgentFlow")
    pool = [generated, hand]
    over = lambda repo: True
    names = [x.path.name for x in sorted(
        pool, key=lambda x: priority.dispatch_key(x, pool, NOW, pile_over_cap=over))]
    assert names == ["h.md", "g.md"]
