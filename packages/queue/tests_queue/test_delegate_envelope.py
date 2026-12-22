"""The [delegate] policy envelope (Delegate_Policy_Envelope_Directive,
2026-10-02): config-side bounds on the existing delegated stamp - who is a
delegate still comes from [queue] delegate/delegates; what a delegate may do
now comes from [delegate], and absent the section no delegated edge fires at
all (the codification of tonight's conversational grant, not a regression).
"""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from directive_queue_mcp import config, delegate_audit, queue_block as qb, service, store
from tests_queue.test_service import _directive_on_branch, add_directive, ws


DEAD_RUN_LOG = (
    "2020-01-01 00:00 · robert-claude · Queued → Approved",
    "2020-01-01 00:01 · dispatcher · Approved → In progress — dispatched devin on tower",
)

FULL_SECTION = ('\n[delegate]\napprove_bands = ["high", "normal", "low"]\n'
                'done_if_merged = true\n')


def _toml(tmp_path, monkeypatch, section=FULL_SECTION, *, delegate=True,
          names=("devin-overseer",)):
    """An agentflow.toml with [queue] delegate wiring plus the given
    [delegate] section text ("" = no section at all)."""
    cfg = tmp_path / "agentflow.toml"
    listed = ", ".join(f'"{n}"' for n in names)
    cfg.write_text(f"[queue]\ndelegate = {'true' if delegate else 'false'}\n"
                   f"delegates = [{listed}]\n" + section, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def _ledger_path() -> Path:
    return config.DISPATCH_LOG_DIR / "delegate_actions.jsonl"


def _ledger_lines() -> list[dict]:
    path = _ledger_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _queued_with_priority(repo, priority, name="Phase_1_Directive.md", log=()):
    path = repo / "docs" / "directives" / name
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Queued", "claude", priority=priority, log=log)) + "\n", encoding="utf-8")
    from tests_queue.conftest import run_git
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


# --- the parser (directive_queue_mcp.config.delegate_envelope) ---------------


def test_envelope_is_none_for_every_absent_or_unreadable_path(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.delegate_envelope({}) is None                              # no env
    assert config.delegate_envelope(
        {"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) is None        # no file
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.delegate_envelope({"AGENTFLOW_CONFIG": str(cfg)}) is None  # bad TOML
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.delegate_envelope({"AGENTFLOW_CONFIG": str(cfg)}) is None  # no [delegate]
    # Absent is not a problem - no diagnosis for a section that was never written.
    assert config.delegate_envelope_problem({"AGENTFLOW_CONFIG": str(cfg)}) is None


def test_envelope_refuses_unknown_keys_and_names_them(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[delegate]\naprove_bands = ["high"]\n', encoding="utf-8")
    env = {"AGENTFLOW_CONFIG": str(cfg)}
    assert config.delegate_envelope(env) is None
    problem = config.delegate_envelope_problem(env)
    assert "aprove_bands" in problem and "unknown" in problem


def test_envelope_refuses_urgent_even_when_named(tmp_path):
    """The one band the file may never name: a typo must not hand a delegate
    urgency, so the whole section reads malformed, not narrowed."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[delegate]\napprove_bands = ["urgent", "high"]\n',
                   encoding="utf-8")
    env = {"AGENTFLOW_CONFIG": str(cfg)}
    assert config.delegate_envelope(env) is None
    assert "urgent" in config.delegate_envelope_problem(env)


def test_envelope_refuses_a_band_that_is_not_one(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[delegate]\napprove_bands = ["high", "moderate"]\n',
                   encoding="utf-8")
    env = {"AGENTFLOW_CONFIG": str(cfg)}
    assert config.delegate_envelope(env) is None
    assert "moderate" in config.delegate_envelope_problem(env)


@pytest.mark.parametrize("body", [
    'approve_bands = "high"',            # not a list
    'approve_bands = ["high", 3]',       # non-string member
    'exclude_repos = "DemoRepo"',        # not a list
    'respect_review_cap = "yes"',        # not a bool
    'self_drafted = "sometimes"',        # not allow/deny
    'approvals_per_hour = 0',            # not positive
    'approvals_per_hour = -2',
    'approvals_per_hour = "3"',          # not an int
    'cap_exempt_rows = "DemoRepo/x.md"', # not a list
    'done_if_merged = "true"',           # not a bool
])
def test_envelope_fails_closed_on_a_wrong_type(tmp_path, body):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[delegate]\n{body}\n', encoding="utf-8")
    env = {"AGENTFLOW_CONFIG": str(cfg)}
    assert config.delegate_envelope(env) is None
    assert config.delegate_envelope_problem(env) is not None


def test_envelope_normalizes_a_full_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[delegate]\n'
                   'approve_bands = ["high", "normal"]\n'
                   'exclude_repos = ["Mine"]\n'
                   'respect_review_cap = false\n'
                   'self_drafted = "deny"\n'
                   'approvals_per_hour = 4\n'
                   'cap_exempt_rows = ["DemoRepo/x.md", "DemoRepo/*"]\n'
                   'done_if_merged = true\n', encoding="utf-8")
    env = {"AGENTFLOW_CONFIG": str(cfg)}
    got = config.delegate_envelope(env)
    # A glob-looking cap_exempt_rows entry is dead config (literal matching can
    # never hit it), not an error that kills the envelope.
    assert got == {"approve_bands": ["high", "normal"], "exclude_repos": ["Mine"],
                   "respect_review_cap": False, "self_drafted": "deny",
                   "approvals_per_hour": 4,
                   "cap_exempt_rows": ["DemoRepo/x.md", "DemoRepo/*"],
                   "done_if_merged": True}
    assert config.delegate_envelope_problem(env) is None


def test_envelope_defaults_when_keys_are_absent(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[delegate]\napprove_bands = ["normal"]\n', encoding="utf-8")
    got = config.delegate_envelope({"AGENTFLOW_CONFIG": str(cfg)})
    assert got["respect_review_cap"] is True
    assert got["self_drafted"] == "allow"
    assert got["approvals_per_hour"] is None
    assert got["done_if_merged"] is False
    assert got["exclude_repos"] == [] and got["cap_exempt_rows"] == []


# --- the seam: absent/malformed section means no delegated power -------------


def test_no_delegate_section_refuses_a_delegated_approve(ws, tmp_path, monkeypatch):
    """[queue] delegate = true alone carries no power: the rollout consequence
    is deliberate - the install's delegated edges are off until Robert writes
    [delegate]."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch, section="")
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.envelope" in out["error"]
    assert "no [delegate] section" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []
    lines = _ledger_lines()
    assert len(lines) == 1
    assert lines[0] == {"at": lines[0]["at"], "actor": "devin-overseer",
                        "action": "refused", "row": "DemoRepo/Phase_1_Directive.md",
                        "rule": "delegate.envelope"}


def test_no_delegate_section_refuses_delegated_done_and_requeue(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _toml(tmp_path, monkeypatch, section="")
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.envelope" in out["error"]
    assert store.read_state(path).status == "Review"
    path = add_directive(repo, "Blocked", "devin", name="Other.md")
    out = service.set_status("DemoRepo", "Other.md", "Queued", "Blocked",
                             actor="devin-overseer", note="stand-in: run pid gone")
    assert "delegate.envelope" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_a_malformed_delegate_section_names_the_problem(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _toml(tmp_path, monkeypatch,
          section='\n[delegate]\napprove_bands = ["urgent"]\n')
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.envelope" in out["error"]
    assert "urgent" in out["error"]
    assert store.read_state(path).status == "Queued"


# --- approve bands ------------------------------------------------------------


def test_delegate_approves_a_normal_band_row_and_the_note_names_the_band(
        ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    log = store.read_state(path).log
    assert any("devin-overseer (delegated)" in e and "under delegate.band-normal" in e
               for e in log)
    rec = _ledger_lines()[-1]
    assert rec["action"] == "approve" and rec["actor"] == "devin-overseer"
    assert rec["row"] == "DemoRepo/Phase_1_Directive.md"
    assert "delegate.band-normal" in rec["rule"]
    assert set(rec) == {"at", "actor", "action", "row", "rule"}


def test_delegate_approves_a_high_band_row(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch)
    path = _queued_with_priority(repo, "high")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert any("under delegate.band-high" in e for e in store.read_state(path).log)


def test_an_urgent_band_row_is_unreachable_for_a_delegate(ws, tmp_path, monkeypatch):
    """Urgency is Robert's: the Priority row is the only way a row is urgent,
    and the envelope refuses the edge naming delegate.approve_bands."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch)
    path = _queued_with_priority(repo, "urgent")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.approve_bands" in out["error"] and "urgent" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_a_band_outside_the_list_is_refused(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section='\n[delegate]\napprove_bands = ["high", "normal"]\n'
                  'done_if_merged = true\n')
    path = _queued_with_priority(repo, "low")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.approve_bands" in out["error"] and "low" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_an_absent_approve_bands_approves_nothing(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch, section='\n[delegate]\ndone_if_merged = true\n')
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.approve_bands" in out["error"]
    assert "not set" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


# --- repos --------------------------------------------------------------------


def test_exclude_repos_keeps_a_repo_roberts(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section=FULL_SECTION + 'exclude_repos = ["DemoRepo"]\n')
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.protected" in out["error"] and "DemoRepo" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_a_protected_repo_is_refused_regardless_of_the_section(ws, tmp_path, monkeypatch):
    """PROTECTED_REPOS' floor cannot be config-shrunk: the delegate gets the
    envelope refusal even with a fully permissive [delegate]."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.protected" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


# --- the Review-pile cap and its named-row valve -------------------------------


def _over_cap(monkeypatch):
    monkeypatch.setattr(service, "_wip_review_hold",
                        lambda info: "Review pile is 9 over the cap of 3")


def test_an_over_cap_delegated_approval_is_refused(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch)
    _over_cap(monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.review_cap" in out["error"]
    assert "Review pile" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_cap_exempt_rows_approves_the_named_row_and_says_so(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section=FULL_SECTION + 'cap_exempt_rows = ["DemoRepo/Phase_1_Directive.md"]\n')
    _over_cap(monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert any("cap-exempt" in e for e in store.read_state(path).log)
    assert "cap-exempt" in _ledger_lines()[-1]["rule"]


@pytest.mark.parametrize("exempt", [
    'cap_exempt_rows = ["DemoRepo/Phase_1.md"]',        # near-miss filename
    'cap_exempt_rows = ["OtherRepo/Phase_1_Directive.md"]',  # different repo
    'cap_exempt_rows = ["DemoRepo/*"]',                 # a glob never matches
    'cap_exempt_rows = ["DemoRepo/Phase_1_Directive.md "]',  # whitespace too
])
def test_cap_exempt_rows_only_exact_matches_exempt(ws, tmp_path, monkeypatch, exempt):
    repo, launched = ws
    _toml(tmp_path, monkeypatch, section=FULL_SECTION + exempt + "\n")
    _over_cap(monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.review_cap" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


# --- the rate limit ------------------------------------------------------------


def test_the_rate_limit_refuses_the_next_approval(ws, tmp_path, monkeypatch):
    """approvals_per_hour bounds the grant, not the name: after N committed
    approvals the N+1th refuses naming delegate.rate_limit, and the refusal
    itself lands in the ledger without consuming quota (only action=approve
    counts)."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section=FULL_SECTION + 'approvals_per_hour = 1\n')
    add_directive(repo, "Queued", "claude", name="First.md")
    out = service.approve("DemoRepo", "First.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    # A refused attempt is recorded as refused - it is not an approval.
    path = _queued_with_priority(repo, "urgent", name="Urgent.md")
    out = service.approve("DemoRepo", "Urgent.md", actor="devin-overseer")
    assert "delegate.approve_bands" in out["error"]
    assert _ledger_lines()[-1]["action"] == "refused"
    assert _ledger_lines()[-1]["rule"] == "delegate.approve_bands"
    # The cap still stands at 1: the next legit approval is the refusal that
    # names delegate.rate_limit.
    path = add_directive(repo, "Queued", "claude", name="Second.md")
    out = service.approve("DemoRepo", "Second.md", actor="devin-overseer")
    assert "delegate.rate_limit" in out["error"] and "1 approvals" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert _ledger_lines()[-1]["action"] == "refused"
    assert _ledger_lines()[-1]["rule"] == "delegate.rate_limit"
    # The one approval that landed dispatched; every attempt after it refused.
    assert len(launched) == 1


def test_the_rate_limit_counts_the_grant_not_the_actor(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch, names=("devin-overseer", "claude-cleanroom-overseer"),
          section=FULL_SECTION + 'approvals_per_hour = 1\n')
    add_directive(repo, "Queued", "claude", name="First.md")
    assert service.approve("DemoRepo", "First.md",
                           actor="claude-cleanroom-overseer")["status"] == "In progress"
    path = add_directive(repo, "Queued", "claude", name="Second.md")
    out = service.approve("DemoRepo", "Second.md", actor="devin-overseer")
    assert "delegate.rate_limit" in out["error"]
    assert store.read_state(path).status == "Queued"


# --- self-drafted -------------------------------------------------------------


def _self_drafted_row(repo, actor="devin-overseer (delegated)"):
    """A Queued row whose creation stamp names the delegate as its author."""
    log = (f"2026-10-02 21:00 · {actor} · none → Queued",)
    return _queued_with_priority(repo, "normal", log=log)


def test_self_drafted_deny_refuses_a_row_the_delegate_wrote(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section=FULL_SECTION + 'self_drafted = "deny"\n')
    path = _self_drafted_row(repo)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.self_drafted" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_self_drafted_allow_approves_and_the_note_says_so(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch)  # allow is the default
    path = _self_drafted_row(repo)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    assert any("self-drafted" in e for e in store.read_state(path).log)
    assert len(launched) == 1


def test_a_row_someone_else_drafted_is_not_self_drafted(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section=FULL_SECTION + 'self_drafted = "deny"\n')
    path = _queued_with_priority(repo, "normal",
                                 log=("2026-10-02 20:00 · robert-claude · none → Queued",))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    assert all("self-drafted" not in e for e in store.read_state(path).log)


# --- done_if_merged -------------------------------------------------------------


def test_done_if_merged_off_refuses_even_merged_work(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _toml(tmp_path, monkeypatch,
          section='\n[delegate]\napprove_bands = ["high", "normal", "low"]\n')
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "delegate.done_if_merged" in out["error"]
    assert store.read_state(path).status == "Review"


def test_done_if_merged_on_plus_a_merged_branch_closes_and_tags(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _toml(tmp_path, monkeypatch)
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    last = store.read_state(path).log[-1]
    assert "devin-overseer (delegated) · Review → Done" in last
    assert "under delegate.done_if_merged" in last
    assert _ledger_lines()[-1]["action"] == "done"


def test_done_if_merged_still_refuses_unmerged_work(ws, tmp_path, monkeypatch):
    """The flag only opens the edge; the existing merged-evidence chain still
    has to prove it."""
    repo, _ = ws
    _toml(tmp_path, monkeypatch)
    path = _directive_on_branch(repo, "Review", merged=False)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "Review"


def test_done_if_merged_still_needs_the_dead_run_beat(ws, tmp_path, monkeypatch):
    """In progress -> Done keeps _delegate_done_error's evidence: a live-run
    log refuses the same way it did before the envelope."""
    repo, _ = ws
    _toml(tmp_path, monkeypatch)
    fresh = datetime.now().strftime("%Y-%m-%d %H:%M")
    path = _directive_on_branch(repo, "In progress", merged=True, log=(
        f"{fresh} · dispatcher · Approved → In progress — dispatched devin on tower",))
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "fresher than one beat" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_done_if_merged_plus_dead_run_evidence_closes(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _toml(tmp_path, monkeypatch)
    path = _directive_on_branch(repo, "In progress", merged=True, log=DEAD_RUN_LOG)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    assert "under delegate.done_if_merged" in store.read_state(path).log[-1]


# --- the requeue edge ----------------------------------------------------------


def test_a_delegated_requeue_needs_the_section_and_tags_the_note(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _toml(tmp_path, monkeypatch)
    path = add_directive(repo, "Blocked", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Blocked",
                             actor="devin-overseer", note="stand-in: run pid gone")
    assert out["status"] == "Queued", out
    last = store.read_state(path).log[-1]
    assert "under delegate.requeue" in last
    assert _ledger_lines()[-1]["action"] == "requeue"


# --- the audit ledger ----------------------------------------------------------


def test_record_action_writes_the_record_shape_and_never_raises(tmp_path):
    path = tmp_path / "deep" / "delegate_actions.jsonl"
    err = delegate_audit.record_action(path, actor="devin-overseer",
                                       action="approve", row="DemoRepo/x.md",
                                       rule="delegate.band-normal")
    assert err is None
    rec = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert set(rec) == {"at", "actor", "action", "row", "rule"}
    assert rec["actor"] == "devin-overseer" and rec["rule"] == "delegate.band-normal"
    # An unwritable target (a directory where the file must be) returns the
    # failure's text, never raises.
    err = delegate_audit.record_action(tmp_path, actor="a", action="approve",
                                       row="R/x.md", rule="r")
    assert isinstance(err, str) and err


def test_count_actions_counts_only_the_window_and_named_action(tmp_path):
    path = tmp_path / "delegate_actions.jsonl"
    now = datetime.now()
    delegate_audit.record_action(path, actor="a", action="approve",
                                 row="R/1.md", rule="delegate.band-normal", at=now)
    delegate_audit.record_action(path, actor="b", action="approve",
                                 row="R/2.md", rule="delegate.band-high",
                                 at=now - timedelta(minutes=30))
    delegate_audit.record_action(path, actor="a", action="approve",
                                 row="R/old.md", rule="delegate.band-normal",
                                 at=now - timedelta(hours=2))
    delegate_audit.record_action(path, actor="a", action="refused",
                                 row="R/3.md", rule="delegate.rate_limit", at=now)
    since = now - timedelta(hours=1)
    assert delegate_audit.count_actions(path, "approve", since) == 2
    assert delegate_audit.count_actions(path, "refused", since) == 1
    assert delegate_audit.count_actions(tmp_path / "missing.jsonl", "approve", since) == 0
    # Unparseable lines count as no records, not an error.
    path.write_text("{not json\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    assert delegate_audit.count_actions(path, "approve", since) == 2


def test_a_non_delegated_write_leaves_no_ledger_line_and_no_tag(ws, tmp_path, monkeypatch):
    """Byte-identical behavior outside the delegated boundary: a human approve
    writes no ledger line and carries no `under delegate.*` tag, even with a
    fully populated [delegate] section."""
    repo, launched = ws
    _toml(tmp_path, monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert all("delegate." not in e for e in store.read_state(path).log)
    assert not _ledger_path().exists()


def test_a_delegated_write_refused_for_quota_records_the_refusal_only(
        ws, tmp_path, monkeypatch):
    repo, launched = ws
    _toml(tmp_path, monkeypatch,
          section=FULL_SECTION + 'approvals_per_hour = 1\n')
    add_directive(repo, "Queued", "claude", name="First.md")
    service.approve("DemoRepo", "First.md", actor="devin-overseer")
    add_directive(repo, "Queued", "claude", name="Second.md")
    service.approve("DemoRepo", "Second.md", actor="devin-overseer")
    lines = _ledger_lines()
    assert [r["action"] for r in lines] == ["approve", "refused"]
    assert lines[1]["rule"] == "delegate.rate_limit"
    assert len(launched) == 1   # only the granted approval dispatched
