"""The band auto-approve sweep (Band_Auto_Approve_Directive): Queued rows whose
priority.band() is in this install's [queue] auto_approve_bands approve
themselves through service.approve's own gates — bounded per tick, every
answer recorded, and no force/lint_override ever passed."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import auto_approve as aa
from agentflow_loop.config import Limits
from directive_queue_mcp import config as queue_config

NOW = datetime(2026, 10, 3, 10, 0)


def settings(tmp_path, protected=frozenset()):
    return SimpleNamespace(protected=protected, state_dir=tmp_path)


def d(repo, name, label, *, priority=None, policy=None, depends_on=()):
    # The attributes auto_approve reads off scanner.DirectiveInfo.
    return SimpleNamespace(repo=repo,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, priority=priority, policy=policy,
                           parent=None, depends_on=depends_on, queue_log=())


class Service:
    """The approve/current_actor seam: records calls, answers from a queue."""
    def __init__(self, answers=()):
        self.calls = []
        self.answers = list(answers)

    def current_actor(self):
        return "test-actor"

    def approve(self, repo, filename, **kwargs):
        self.calls.append((repo, filename, kwargs))
        return self.answers.pop(0) if self.answers else {"status": "Approved"}


@pytest.fixture
def bands(monkeypatch):
    """Set [queue] auto_approve_bands without a toml on disk."""
    def set_bands(value):
        monkeypatch.setattr(queue_config, "queue_auto_approve_bands",
                            lambda env=None: frozenset(value))
    return set_bands


def _cfg(tmp_path, queue_line):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"[queue]\n{queue_line}\n", encoding="utf-8")
    return cfg


def test_only_high_band_queued_rows_are_attempted(tmp_path, bands):
    bands({"high"})
    rows = [d("R", "High.md", "Queued", priority="high"),
            d("R", "Normal.md", "Queued", priority="normal"),
            d("R", "Low.md", "Queued", priority="low"),
            d("R", "InReview.md", "Review", priority="high"),
            d("R", "Held.md", "Blocked", priority="high"),
            d("R", "Finished.md", "Done", priority="high")]
    svc = Service()
    out = aa.auto_approve(settings(tmp_path), rows, NOW, service=svc)
    assert [c[1] for c in svc.calls] == ["High.md"]
    assert out["approved"] == ["R/High.md"] and out["refused"] == []
    assert out["report"] == "auto-approved 1, refused 0"


def test_urgent_is_not_attempted_under_the_default_band(tmp_path, bands):
    # Default auto_approve_bands is high only - urgent stays a Robert-only stamp.
    bands({"high"})
    svc = Service()
    out = aa.auto_approve(settings(tmp_path),
                          [d("R", "Urgent.md", "Queued", priority="urgent")],
                          NOW, service=svc)
    assert svc.calls == [] and out["report"] is None


def test_dispatch_key_orders_the_candidates(tmp_path, bands):
    bands({"high"})
    # Same band: the row more work depends on goes first (most leveraged).
    rows = [d("R", "Later.md", "Queued", priority="high"),
            d("R", "First.md", "Queued", priority="high"),
            d("R", "Blocked-child.md", "Queued", depends_on=("First.md",))]
    svc = Service()
    aa.auto_approve(settings(tmp_path), rows, NOW, service=svc)
    assert [c[1] for c in svc.calls] == ["First.md", "Later.md"]


def test_at_most_two_approvals_per_tick(tmp_path, bands):
    bands({"high", "urgent"})
    rows = [d("R", f"R{i}.md", "Queued", priority="high") for i in range(4)]
    rows.append(d("R", "Hot.md", "Queued", priority="urgent"))
    svc = Service()
    out = aa.auto_approve(settings(tmp_path), rows, NOW, service=svc)
    assert len(svc.calls) == 2                  # the rest waits for the next tick
    assert svc.calls[0][1] == "Hot.md"          # urgent outranks high
    assert out["report"] == "auto-approved 2, refused 0"


def test_a_service_refusal_is_recorded_never_raised(tmp_path, bands):
    bands({"high"})
    rows = [d("R", "A.md", "Queued", priority="high"),
            d("R", "B.md", "Queued", priority="high")]
    svc = Service(answers=[{"error": "Review pile at cap"}, {"status": "Approved"}])
    out = aa.auto_approve(settings(tmp_path), rows, NOW, service=svc)
    assert out["refused"] == ["R/A.md: Review pile at cap"]
    assert out["approved"] == ["R/B.md"]
    assert out["report"] == "auto-approved 1, refused 1: R/A.md: Review pile at cap"


def test_an_approve_that_raises_is_recorded_not_propagated(tmp_path, bands):
    bands({"high"})
    svc = Service()
    svc.approve = lambda *a, **k: 1 / 0
    out = aa.auto_approve(settings(tmp_path),
                          [d("R", "A.md", "Queued", priority="high")],
                          NOW, service=svc)
    assert out["approved"] == [] and len(out["refused"]) == 1
    assert "ZeroDivisionError" in out["report"]


def test_a_protected_repo_is_skipped_before_the_service_call(tmp_path, bands, monkeypatch):
    bands({"high"})
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset({"Prot"}))
    rows = [d("Prot", "P.md", "Queued", priority="high"),
            d("R", "A.md", "Queued", priority="high")]
    svc = Service()
    out = aa.auto_approve(settings(tmp_path), rows, NOW, service=svc)
    assert [c[0] for c in svc.calls] == ["R"]
    assert out["approved"] == ["R/A.md"] and out["refused"] == []


def test_the_installs_own_protected_list_is_skipped_too(tmp_path, bands):
    bands({"high"})
    svc = Service()
    out = aa.auto_approve(settings(tmp_path, protected={"Mine"}),
                          [d("Mine", "P.md", "Queued", priority="high")],
                          NOW, service=svc)
    assert svc.calls == [] and out["report"] is None


def test_approve_is_called_with_no_force_or_lint_override(tmp_path, bands):
    bands({"high"})
    svc = Service()
    aa.auto_approve(settings(tmp_path), [d("R", "A.md", "Queued", priority="high")],
                    NOW, service=svc)
    _repo, _file, kwargs = svc.calls[0]
    assert "force" not in kwargs and "lint_override" not in kwargs
    assert kwargs["actor"] == "test-actor"      # service.current_actor(), never a literal
    assert kwargs["note"] == "auto-approve: band high (override: high)"


def test_config_high_urgent_lets_urgent_through(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CONFIG",
                       str(_cfg(tmp_path, 'auto_approve_bands = "high,urgent"')))
    svc = Service()
    aa.auto_approve(settings(tmp_path),
                    [d("R", "U.md", "Queued", priority="urgent")],
                    NOW, service=svc)
    assert [c[1] for c in svc.calls] == ["U.md"]


def test_an_empty_value_disables_the_sweep(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CONFIG",
                       str(_cfg(tmp_path, 'auto_approve_bands = ""')))
    svc = Service()
    out = aa.auto_approve(settings(tmp_path),
                          [d("R", "H.md", "Queued", priority="high")],
                          NOW, service=svc)
    assert svc.calls == [] and out["report"] is None


def test_an_absent_key_defaults_to_high_only(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(_cfg(tmp_path, "delegate = true")))
    svc = Service()
    aa.auto_approve(settings(tmp_path),
                    [d("R", "U.md", "Queued", priority="urgent"),
                     d("R", "H.md", "Queued", priority="high")],
                    NOW, service=svc)
    assert [c[1] for c in svc.calls] == ["H.md"]


# --- wiring: queue_maintenance carries the sweep -------------------------------


def _maint_deps(directives, service=None):
    return SimpleNamespace(directives=lambda: directives, last_runs=lambda: {},
                           pid_alive=lambda pid: False,
                           set_status=lambda *a, **k: {},
                           redispatch=lambda repo, file: {},
                           service=service)


def _maint_settings(tmp_path):
    return SimpleNamespace(protected=frozenset(),
                           limits=Limits(max_concurrent_agents=1),
                           state_dir=tmp_path)


def test_queue_maintenance_runs_the_sweep_after_the_candidate_sort(tmp_path, monkeypatch):
    from agentflow_loop import tick
    seen = {}
    monkeypatch.setattr(aa, "auto_approve",
                        lambda s, ds, now, service=None, **kw: seen.update(service=service)
                        or {"approved": ["R/A.md"], "refused": [],
                            "report": "auto-approved 1, refused 0"})
    deps = _maint_deps([], service="SVC")
    out = tick.queue_maintenance(_maint_settings(tmp_path), deps, NOW, 0)
    assert seen["service"] == "SVC"             # deps.service is the tick's own seam
    assert out["auto_approve"]["approved"] == ["R/A.md"]


def test_a_sweep_that_raises_is_an_error_not_a_crash(tmp_path, monkeypatch):
    from agentflow_loop import tick

    def boom(*a, **k):
        raise RuntimeError("sweep blew up")

    monkeypatch.setattr(aa, "auto_approve", boom)
    out = tick.queue_maintenance(_maint_settings(tmp_path), _maint_deps([]), NOW, 0)
    assert any("auto-approve" in e for e in out["errors"])


# --- the named-rule selector (Auto_Approve_Rules_Directive) -------------------

RULED = """# Fix the lint gate

**Assignee:** devin. **Size:** S.

## 1. Why this exists

A small harness repair beside an existing sweep.

## 2. Scope

- `packages/loop/agentflow_loop/foo.py`

## Required from User

- None

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Queued |
| Assigned to | devin |
| Kind | fix |

<!-- queue:end -->
"""


def ruled(tmp_path, name="Fix.md", repo="AgentFlow", label="Queued",
          body=RULED, **attrs):
    """A real directive file under tmp_path, so the rule pass can read it."""
    d = tmp_path / repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text(body, encoding="utf-8")
    base = dict(repo=repo, path=path, queue_label=label, priority=None,
                policy=None, parent=None, depends_on=(), queue_log=(),
                assigned_to="devin", title="Fix the lint gate")
    base.update(attrs)
    return SimpleNamespace(**base)


@pytest.fixture
def rules(monkeypatch):
    """Set [queue] auto_approve_rules without a toml on disk."""
    def set_rules(value):
        monkeypatch.setattr(queue_config, "queue_auto_approve_rules",
                            lambda env=None: tuple(value))
    return set_rules


def test_rules_fire_when_auto_approve_bands_is_empty(tmp_path, rules, bands):
    bands(set())                                  # band selector disabled
    rules(("harness-small",))
    svc = Service()
    out = aa.auto_approve(settings(tmp_path), [ruled(tmp_path)], NOW, service=svc)
    assert [c[1] for c in svc.calls] == ["Fix.md"]
    assert svc.calls[0][2]["note"] == "auto-approve: rule harness-small"
    assert out["report"] == "auto-approved 1 (bands 0, rules 1), refused 0"


def test_absent_rules_leave_the_sweep_byte_identical(tmp_path, rules, bands):
    bands({"high"})
    rules(())                                     # absent = nothing new
    svc = Service()
    out = aa.auto_approve(settings(tmp_path),
                          [d("R", "H.md", "Queued", priority="high")],
                          NOW, service=svc)
    assert out["report"] == "auto-approved 1, refused 0"


def test_an_unknown_rule_name_does_nothing(tmp_path, rules, bands):
    bands(set())
    rules(("no-such-rule",))
    svc = Service()
    out = aa.auto_approve(settings(tmp_path), [ruled(tmp_path)], NOW, service=svc)
    assert svc.calls == [] and out["report"] is None


def test_the_ledger_line_carries_the_rule_name(tmp_path, rules, bands):
    bands(set())
    rules(("harness-small",))
    aa.auto_approve(settings(tmp_path), [ruled(tmp_path)], NOW, service=Service())
    from agentflow_loop import ledgers
    records, bad = ledgers.read(tmp_path, aa.RULE_LEDGER)
    assert bad == 0 and len(records) == 1
    rec = records[0]
    assert rec["rule"] == "harness-small"
    assert rec["repo"] == "AgentFlow" and rec["file"] == "Fix.md"
    assert rec["actor"] == "test-actor" and rec["ts"]


def test_the_per_day_cap_stops_the_fifth_and_resets(tmp_path, rules, bands, monkeypatch):
    bands(set())
    rules(("harness-small",))
    monkeypatch.setattr(queue_config, "queue_auto_approve_per_day",
                        lambda env=None: 4)
    from agentflow_loop import ledgers
    for i in range(4):
        ledgers.append(tmp_path, aa.RULE_LEDGER,
                       {"repo": "AgentFlow", "file": f"Old{i}.md",
                        "rule": "harness-small", "actor": "x"}, now=NOW)
    svc = Service()
    aa.auto_approve(settings(tmp_path), [ruled(tmp_path)], NOW, service=svc)
    assert svc.calls == []                       # four spent: the fifth waits
    # ...and the same row approves the next local day.
    from datetime import timedelta
    svc2 = Service()
    aa.auto_approve(settings(tmp_path), [ruled(tmp_path)],
                    NOW + timedelta(days=1), service=svc2)
    assert [c[1] for c in svc2.calls] == ["Fix.md"]


def test_a_rule_refusal_lands_in_refused(tmp_path, rules, bands):
    bands(set())
    rules(("harness-small",))
    svc = Service(answers=[{"error": "Review pile at cap"}])
    out = aa.auto_approve(settings(tmp_path), [ruled(tmp_path)], NOW, service=svc)
    assert out["refused"] == ["AgentFlow/Fix.md: Review pile at cap"]
    assert out["report"].startswith("auto-approved 0 (bands 0, rules 0), refused 1")


def test_max_per_tick_is_shared_across_selectors(tmp_path, rules, bands):
    bands({"high"})
    rules(("harness-small",))
    rows = [d("AgentFlow", "Hot.md", "Queued", priority="high"),
            ruled(tmp_path, "One.md"), ruled(tmp_path, "Two.md")]
    svc = Service()
    aa.auto_approve(settings(tmp_path), rows, NOW, service=svc)
    assert len(svc.calls) == 2                   # 1 band + 1 rule, the rest waits
    assert svc.calls[0][1] == "Hot.md"


def test_a_row_the_band_path_asked_is_not_re_asked(tmp_path, rules, bands):
    bands({"high"})
    rules(("harness-small",))
    row = ruled(tmp_path, "Fix.md", priority="high")   # band AND rule eligible
    svc = Service()
    aa.auto_approve(settings(tmp_path), [row], NOW, service=svc)
    assert len(svc.calls) == 1
    assert svc.calls[0][2]["note"].startswith("auto-approve: band high")


def test_a_rule_row_with_unmet_depends_on_is_skipped(tmp_path, rules, bands):
    bands(set())
    rules(("harness-small",))
    dep = ruled(tmp_path, "Dep.md", label="Queued", body="# Dep\n\n<!-- queue:start -->\n<!-- queue:end -->\n")
    row = ruled(tmp_path, "Gated.md", depends_on=("Dep.md",))
    svc = Service()
    aa.auto_approve(settings(tmp_path), [dep, row], NOW, service=svc)
    # Dep.md's own body matches no rule (no Size/Kind) and Gated.md's dep is unmet.
    assert svc.calls == []
    dep.queue_label = "Done"
    aa.auto_approve(settings(tmp_path), [dep, row], NOW, service=svc)
    assert [c[1] for c in svc.calls] == ["Gated.md"]


def test_the_parent_status_comes_from_the_scan(tmp_path, rules, bands):
    bands(set())
    rules(("followup-of-approved-parent", "harness-small"))
    parent = ruled(tmp_path, "Parent.md", label="Done",
                   body="# Parent\n\n<!-- queue:start -->\n<!-- queue:end -->\n")
    child = ruled(tmp_path, "Child.md", parent="Parent.md")
    svc = Service()
    aa.auto_approve(settings(tmp_path), [parent, child], NOW, service=svc)
    assert svc.calls[0][2]["note"] == "auto-approve: rule followup-of-approved-parent"
