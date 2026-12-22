"""test_escalation.py - the [dispatch.escalation] policy: cheap-first starts,
one lane up on a graded miss, the Escalated stamp, and the report's counts.
Pure fixtures throughout - no workspace scan, no git, no real dispatch."""

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import escalation, review_step
from directive_queue_mcp import queue_block as dq_queue_block


def trial(config, resolved=True, usd=0.1, task="t1"):
    """One evals.jsonl-shaped record: refused=0 (fully signaled), so a False
    resolved is "unresolved", never "unknown"."""
    return {"task": task, "config": config, "resolved": resolved,
            "refused": 0, "usd_marginal": usd, "minutes": 5.0, "exit": 0,
            "note": "", "ts": "2026-10-10T09:00:00"}


# --- the named tests the directive asks for -----------------------------------


def test_disabled_is_identity():
    """enabled = false: the row the queue block names is the row the launch
    resolves, and no outcome ever escalates - byte-identical to today."""
    off = escalation.policy(None)
    assert off == escalation.Policy()
    assert off.enabled is False
    floors = {"small-fix": "claude:haiku"}
    assert escalation.first_lane(
        {"file": "Small_Fix_X_Directive.md", "model": "opus",
         "assigned_to": "claude"}, off, floors) == "opus"
    assert escalation.first_lane(
        {"file": "Small_Fix_X_Directive.md", "model": None,
         "assigned_to": "claude"}, off, floors) is None
    for outcome in ("resolved", "unresolved", "infra", "suspect", "unknown"):
        assert escalation.should_escalate(outcome, "r", 0, off) is False


def test_first_lane():
    """The measured floor is the start only for an allowlisted family with a
    floor measured under this agent; everything else keeps its row."""
    pol = escalation.policy({"enabled": True, "families": ["small-fix"]})
    floors = {"small-fix": "claude:haiku"}
    claude = {"file": "Small_Fix_X_Directive.md", "model": None,
              "assigned_to": "claude-laptop"}
    assert escalation.first_lane(claude, pol, floors) == "haiku"
    # a floor measured under another agent is not evidence for this lane
    devin = {**claude, "assigned_to": "devin"}
    assert escalation.first_lane(devin, pol, floors) is None
    # a family outside the allowlist keeps the lane its block names
    pol_other = escalation.policy({"enabled": True, "families": ["other"]})
    assert escalation.first_lane({**claude, "model": "opus"}, pol_other,
                                 floors) == "opus"
    # an allowlisted family with no measured floor, require_floor on: the row
    assert escalation.first_lane(claude, pol, {}) is None
    # require_floor off: the agent order's bottom rung instead
    pol_open = escalation.policy({"enabled": True, "families": ["small-fix"],
                                  "require_floor": False})
    assert escalation.first_lane(claude, pol_open, {}) == "haiku"
    assert escalation.first_lane(devin, pol_open, {}) == "cheap"


def test_first_lane_leaves_settled_rows_alone():
    """Cheap-first applies only to row-less directives: an `Escalated` stamp
    makes the row the bump's own answer (the retry must not relaunch on the
    lane it already missed under), and an unstamped row is the author's pin,
    which the floor never overrides."""
    pol = escalation.policy({"enabled": True, "families": ["small-fix"]})
    floors = {"small-fix": "claude:haiku"}
    base = {"file": "Small_Fix_X_Directive.md", "assigned_to": "claude-laptop"}
    # the stamped bump: model=sonnet beside the stamp returns sonnet, not the
    # haiku floor it escalated away from
    stamped = {**base, "model": "sonnet",
               "escalated": "haiku → sonnet (review NEEDS_CHANGES)"}
    assert escalation.first_lane(stamped, pol, floors) == "sonnet"
    # a stamp beside no row is the devin no-row lane (strong): still the
    # bump's answer, never the floor
    strong = {**base, "model": None, "assigned_to": "devin",
              "escalated": "default → strong (review NEEDS_CHANGES)"}
    assert escalation.first_lane(strong, pol, floors) is None
    # the author pin: an unstamped row always wins, even on an allowlisted
    # family whose floor was measured under this agent
    assert escalation.first_lane({**base, "model": "opus"}, pol,
                                 floors) == "opus"
    assert escalation.author_pin({**base, "model": "opus"}) is True
    assert escalation.author_pin(stamped) is False       # stamped = policy's
    assert escalation.author_pin(base) is False          # row-less = policy's


def test_escalate_only_on_real_miss():
    """unresolved under the budget is the only bump; infra/suspect/unknown are
    refused outright, and the cap plus the top of the order both hold."""
    pol = escalation.policy({"enabled": True, "families": ["small-fix"],
                             "max_tier_ups": 1})
    assert escalation.should_escalate("unresolved", "review NEEDS_CHANGES",
                                      0, pol) is True
    for outcome in ("infra", "suspect", "unknown", "resolved"):
        assert escalation.should_escalate(outcome, "r", 0, pol) is False
    # the tier-up budget: one bump per directive by default
    assert escalation.should_escalate("unresolved", "r", 1, pol) is False
    pol2 = escalation.policy({"enabled": True, "families": ["x"],
                              "max_tier_ups": 2})
    assert escalation.should_escalate("unresolved", "r", 1, pol2) is True
    assert escalation.should_escalate("unresolved", "r", 2, pol2) is False
    # one step up the order, never past the top - a top-lane miss stays
    # Blocked exactly as today
    assert escalation.next_lane("haiku") == "sonnet"
    assert escalation.next_lane("sonnet") == "opus"
    assert escalation.next_lane("opus") == "fable"
    assert escalation.next_lane("fable") is None
    assert escalation.next_lane("cheap") == "default"
    assert escalation.next_lane("default") == "strong"
    assert escalation.next_lane("strong") is None
    assert escalation.next_lane("explicit") is None
    assert escalation.next_lane(None) is None
    # the budget counts the stamps the block already carries
    log = ("2026-10-11 22:30 · agentflow-tick · Escalated haiku → sonnet "
           "(review NEEDS_CHANGES)",)
    assert escalation.tier_ups_used(log) == 1
    assert escalation.tier_ups_used(()) == 0


def test_stamp_and_report():
    """The escalated requeue stamps `| Escalated | <from> → <to> (<reason>) |`
    in the queue block, and the daily report counts it by family with the
    est. cost saved vs frontier-first."""
    text = ("# Small fix\n<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            "| Status | Blocked |\n| Assigned to | claude-laptop |\n"
            "| Model | haiku |\n\n**Status log**\n<!-- queue:end -->\n")
    state = dq_queue_block.parse(text)
    stamp = escalation.stamp_text("haiku", "sonnet", "review NEEDS_CHANGES")
    entry = escalation.log_line("haiku", "sonnet", "review NEEDS_CHANGES",
                                actor="agentflow-tick", now="2026-10-11 22:30")
    new_state = escalation.escalated_state(state, model="sonnet", stamp=stamp,
                                           log_entry=entry)
    written = dq_queue_block.render(new_state)
    assert "| Escalated | haiku → sonnet (review NEEDS_CHANGES) |" in written
    assert "| Model | sonnet |" in written
    parsed = dq_queue_block.parse(written)
    assert parsed.escalated == "haiku → sonnet (review NEEDS_CHANGES)"
    assert parsed.model == "sonnet"
    assert escalation.tier_ups_used(parsed.log) == 1

    # 6/6 resolved on both rungs: haiku is the measured floor at $0.10/resolve,
    # opus the frontier at $1.00 - one cheap-first dispatch saved $0.90.
    records = [trial("claude:haiku", usd=0.1) for _ in range(6)] + \
              [trial("claude:opus", usd=1.0) for _ in range(6)]
    seams = SimpleNamespace(
        eval_records=lambda: records,
        eval_families=lambda: {"t1": "small-fix"},
        escalation_scan=lambda ws: [("AgentFlow", "Small_Fix_X_Directive.md",
                                     parsed.log)])
    live = [{"repo": "AgentFlow", "directive": "Small_Fix_X_Directive.md",
             "agent": "claude-laptop", "lane": "haiku",
             "model": "claude-haiku-4-5-20251001"}]
    lines = escalation.daily_escalations(seams, live, "2026-10-04")
    [line] = lines
    assert line.startswith("small-fix: 1 escalation(s), "
                           "1 floor-first dispatch(es) (7d)")
    assert "est. saved $0.9000 vs frontier-first" in line


# --- the send-back bump ---------------------------------------------------------


def _pending(file="Small_Fix_X_Directive.md"):
    cand = review_step.verify_lane.Candidate(
        repo="AgentFlow", file=file, path=Path("docs/directives") / file,
        branch="directive/small-fix-x", base_branch="main", sha="abc1234",
        sha_source="head_commit")
    return review_step.Pending(candidate=cand, report={"safe": True})


def _settings(table=None):
    return SimpleNamespace(dispatch={"escalation": table} if table else {})


def test_send_back_bumps_one_lane(monkeypatch):
    """A NEEDS_CHANGES send-back on an allowlisted family stamps the bump
    while the row sits Blocked - before the marked requeue writes land - and
    the requeue itself is never eaten. The cheap-first run carried no `Model`
    row (a row-less directive is the policy's to move): the run record's lane
    is the bump's from-lane."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "claude:haiku"})
    calls = []
    state = dq_queue_block.QueueState(status="Blocked",
                                      assigned_to="claude-laptop",
                                      log=())
    deps = SimpleNamespace(
        set_status=lambda repo, file, status, expected, note=None:
            calls.append((status, expected)) or {},
        read_state=lambda repo, file: state,
        last_runs=lambda: {("agentflow", "small_fix_x_directive.md"):
                           {"lane": "haiku",
                            "model": "claude-haiku-4-5-20251001"}},
        stamp_escalation=lambda repo, file, **kw:
            calls.append(("stamp", kw)) or {})
    settings = _settings({"enabled": True, "families": ["small-fix"]})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    [stamp] = [c for c in calls if c[0] == "stamp"]
    assert stamp[1]["lane_from"] == "haiku"
    assert stamp[1]["lane_to"] == "sonnet"
    assert stamp[1]["model"] == "sonnet"
    assert stamp[1]["reason"] == "review NEEDS_CHANGES"
    assert ("Queued", "Blocked") in calls and ("Approved", "Queued") in calls


def test_send_back_no_bump_at_cap_or_top(monkeypatch):
    """The budget spent and the top lane both leave the row untouched - the
    send-back still requeues exactly as before. Both states carry the
    `Escalated` stamp beside the row (a bumped row is the policy's to move);
    an unstamped row would be the author's pin and is refused earlier."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "claude:haiku"})
    stamped = []
    spent = ("2026-10-11 22:30 · agentflow-tick · Escalated haiku → sonnet "
             "(review NEEDS_CHANGES)",)
    states = iter((
        dq_queue_block.QueueState(
            status="Blocked", assigned_to="claude-laptop", model="sonnet",
            escalated="haiku → sonnet (review NEEDS_CHANGES)",
            log=spent),                                           # cap spent
        dq_queue_block.QueueState(
            status="Blocked", assigned_to="claude-laptop", model="fable",
            escalated="opus → fable (review NEEDS_CHANGES)",
            log=()),                                              # top lane
    ))
    deps = SimpleNamespace(
        set_status=lambda *a, **kw: {},
        read_state=lambda repo, file: next(states),
        last_runs=lambda: {},
        stamp_escalation=lambda repo, file, **kw: stamped.append(kw) or {})
    settings = _settings({"enabled": True, "families": ["small-fix"]})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    assert stamped == []


def test_send_back_skips_an_author_pin(monkeypatch):
    """An unstamped `Model` row is the author's pin: the policy chose no lane
    for this directive, so a graded miss bumps nothing - a pinned "opus" must
    not ride to "fable" (the requeue itself still lands, unstamped)."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "claude:haiku"})
    stamped = []
    state = dq_queue_block.QueueState(status="Blocked",
                                      assigned_to="claude-laptop",
                                      model="opus", log=())
    deps = SimpleNamespace(
        set_status=lambda *a, **kw: {},
        read_state=lambda repo, file: state,
        last_runs=lambda: {("agentflow", "small_fix_x_directive.md"):
                           {"lane": "opus", "model": "claude-opus-5-5"}},
        stamp_escalation=lambda repo, file, **kw: stamped.append(kw) or {})
    settings = _settings({"enabled": True, "families": ["small-fix"]})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    assert stamped == []


def test_a_hand_typed_escalated_row_is_no_stamp(monkeypatch):
    """A `| Escalated |` row typed into the file is not the verb's stamp:
    parse honors the row only beside the escalation actor's own status-log
    line, so beside a `| Model | opus |` pin it neither flips author_pin
    (no bump to fable) nor spends the tier-up budget."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "claude:haiku"})
    text = ("# Small fix\n<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            "| Status | Blocked |\n| Assigned to | claude-laptop |\n"
            "| Model | opus |\n| Escalated | opus → fable (typed) |\n\n"
            "**Status log**\n"
            "- 2026-10-11 22:30 · some-author · none → Blocked — notes that "
            "mention Escalated opus → fable do not count\n"
            "<!-- queue:end -->\n")
    state = dq_queue_block.parse(text)
    assert state.escalated is None                 # unprovenanced rows drop
    assert state.model == "opus"
    assert escalation.author_pin(state) is True
    assert escalation.tier_ups_used(state.log) == 0
    stamped = []
    deps = SimpleNamespace(
        set_status=lambda *a, **kw: {},
        read_state=lambda repo, file: state,
        last_runs=lambda: {("agentflow", "small_fix_x_directive.md"):
                           {"lane": "opus", "model": "claude-opus-5-5"}},
        stamp_escalation=lambda repo, file, **kw: stamped.append(kw) or {})
    settings = _settings({"enabled": True, "families": ["small-fix"]})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    assert stamped == []


def test_send_back_bumps_a_devin_cheap_run_to_default(monkeypatch):
    """The devin order steps cheap -> default the way claude steps
    haiku -> sonnet: a cheap-lane graded miss stamps the default lane's row
    value (the install's configured default_model slug)."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "devin:swe-1"})
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "cheap_model", lambda env=None: "swe-1")
    monkeypatch.setattr(qconfig, "default_model", lambda env=None: "swe-2-high")
    stamped = []
    state = dq_queue_block.QueueState(status="Blocked", assigned_to="devin",
                                      log=())
    deps = SimpleNamespace(
        set_status=lambda *a, **kw: {},
        read_state=lambda repo, file: state,
        last_runs=lambda: {("agentflow", "small_fix_x_directive.md"):
                           {"lane": "cheap", "model": "swe-1"}},
        stamp_escalation=lambda repo, file, **kw: stamped.append(kw) or {})
    settings = _settings({"enabled": True, "families": ["small-fix"]})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    [stamp] = stamped
    assert stamp["lane_from"] == "cheap"
    assert stamp["lane_to"] == "default"
    assert stamp["model"] == "swe-2-high"


def test_send_back_bumps_a_stamped_row_when_budget_remains(monkeypatch):
    """The bumped row is the policy's to move again while the tier-up budget
    lasts: a stamped sonnet under max_tier_ups=2 rides to opus."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "claude:haiku"})
    stamped = []
    state = dq_queue_block.QueueState(
        status="Blocked", assigned_to="claude-laptop", model="sonnet",
        escalated="haiku → sonnet (review NEEDS_CHANGES)",
        log=("2026-10-11 22:30 · agentflow-tick · Escalated haiku → sonnet "
             "(review NEEDS_CHANGES)",))
    deps = SimpleNamespace(
        set_status=lambda *a, **kw: {},
        read_state=lambda repo, file: state,
        last_runs=lambda: {("agentflow", "small_fix_x_directive.md"):
                           {"lane": "sonnet", "model": "claude-sonnet-5"}},
        stamp_escalation=lambda repo, file, **kw: stamped.append(kw) or {})
    settings = _settings({"enabled": True, "families": ["small-fix"],
                          "max_tier_ups": 2})
    review_step._send_back(settings, deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    [stamp] = stamped
    assert stamp["lane_from"] == "sonnet"
    assert stamp["lane_to"] == "opus"
    assert stamp["model"] == "opus"


def test_send_back_disabled_stamps_nothing(monkeypatch):
    """enabled = false: the send-back is byte-identical to today - no floor
    read, no state read, no stamp."""
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: (_ for _ in ()).throw(AssertionError("read")))
    stamped = []
    deps = SimpleNamespace(
        set_status=lambda *a, **kw: {},
        read_state=lambda repo, file: (_ for _ in ()).throw(AssertionError("read")),
        last_runs=lambda: {},
        stamp_escalation=lambda repo, file, **kw: stamped.append(kw) or {})
    review_step._send_back(_settings(None), deps, _pending(),
                           {"verdict": "NEEDS_CHANGES", "findings": []})
    assert stamped == []
