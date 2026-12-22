"""Dispatch_Permission_Policy: the mode table, the never-inferred dangerous
row, gate-death stamping, and the retry gate."""

from __future__ import annotations

import json

from directive_queue_mcp import permission_policy, runner, sandbox


def _directive(needs: str = "") -> str:
    body = "# Demo\n\n## Goal\nDo work.\n"
    if needs:
        body += f"\n## Sandbox needs\n{needs}\n"
    body += "\n<!-- queue:start -->\n| Status | Approved |\n<!-- queue:end -->\n"
    return body


# --- the policy table ---------------------------------------------------------

def test_no_needs_defaults_to_accept_edits():
    d = permission_policy.permission_mode_for(_directive())
    assert d.mode == "accept-edits"
    assert d.grants == []


def test_no_needs_honours_dispatch_default_permission_mode(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[dispatch]\ndefault_permission_mode = "auto"\n', encoding="utf-8")
    d = permission_policy.permission_mode_for(
        _directive(), env={"AGENTFLOW_CONFIG": str(cfg)})
    assert d.mode == "auto"


def test_repo_scoped_needs_give_smart_no_grants():
    d = permission_policy.permission_mode_for(
        _directive("- Exec(uv run pytest)\n- Exec(git status)\n"))
    assert d.mode == "smart"
    assert d.grants == []                       # repo/worktree work only


def test_external_needs_give_smart_plus_recorded_grants():
    d = permission_policy.permission_mode_for(
        _directive("- Exec(gcloud builds submit)\n"
                   "- mcp__mailbox__mailbox_send\n"
                   "- Exec(uv run pytest)\n"))
    assert d.mode == "smart"
    assert d.grants == ["Exec(gcloud builds submit)", "mcp__mailbox__mailbox_send"]


def test_copy_need_does_not_raise_and_counts_external():
    # _COPY_RE only defines `target`; reading `path` unguarded raised IndexError.
    rule = r"Copy(C:\data\leads.csv)"
    assert permission_policy._external(rule) is True
    d = permission_policy.permission_mode_for(_directive("- " + rule + "\n"))
    assert d.mode == "smart"
    assert d.grants == [rule]


def test_copy_need_inside_the_worktree_is_internal():
    assert permission_policy._external(
        r"Copy(C:\wt\run\notes.txt)", worktree_prefix=r"C:\wt\run") is False


def test_dangerous_never_inferred_from_needs():
    d = permission_policy.permission_mode_for(
        _directive("- Exec(gcloud builds submit)\n"))
    assert d.mode == "smart"                    # never dangerous by inference


def test_dangerous_only_with_reason_on_the_row():
    d = permission_policy.permission_mode_for(
        _directive("- permission_mode: dangerous - deploy needs full shell\n"))
    assert d.mode == "dangerous"
    assert "deploy needs full shell" in d.why


def test_dangerous_bare_or_other_value_is_ignored():
    for decl in ("- permission_mode: dangerous\n",
                 "- permission_mode: smart\n",
                 "- permission_mode: auto\n"):
        d = permission_policy.permission_mode_for(_directive(decl))
        assert d.mode in ("accept-edits", "smart"), decl


def test_kill_switch_forces_accept_edits(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[dispatch]\npermission_mode_kill_switch = true\n', encoding="utf-8")
    d = permission_policy.permission_mode_for(
        _directive("- Exec(gcloud builds submit)\n"),
        env={"AGENTFLOW_CONFIG": str(cfg)})
    assert d.mode == "accept-edits"


def test_mode_bullet_is_not_a_malformed_need():
    needs = sandbox.parse_needs(
        _directive("- permission_mode: dangerous - a reason\n- Exec(uv run pytest)\n"))
    assert needs.malformed == []
    assert needs.rules == ["Exec(uv run pytest)"]


# --- build_command wiring ------------------------------------------------------

def test_devin_command_uses_the_policy_mode():
    cmd = runner.build_command("devin", "C:/devin.exe", "do it", None,
                               permission_mode="smart")
    assert cmd[cmd.index("--permission-mode") + 1] == "smart"


def test_devin_command_falls_back_to_config_mode():
    from directive_queue_mcp import config
    cmd = runner.build_command("devin", "C:/devin.exe", "do it", None)
    assert cmd[cmd.index("--permission-mode") + 1] == config.DEVIN_PERMISSION_MODE


def test_resume_command_keeps_the_records_mode(tmp_path):
    cmd = runner.build_resume_command("C:/devin.exe", "s1", "go",
                                      permission_mode="smart")
    assert cmd[cmd.index("--permission-mode") + 1] == "smart"


def test_specialist_argv_stays_read_only():
    """agentflow_agents.runner's read-only specialist call (runner.py ~L207):
    no --permission-mode and no tool grants, unchanged by the policy."""
    import agentflow_agents.runner as agents_runner
    src = agents_runner.spec_call.__code__.co_consts
    flat = [c for c in src if isinstance(c, str)]
    assert "--permission-mode" not in flat
    assert "--allowedTools" not in flat


# --- gate-death classification --------------------------------------------------

def _refusal_log(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("working\nwarning: rejected a tool call that requires "
                   "confirmation. Running in non-interactive mode.\n",
                   encoding="utf-8")
    return log


def test_gate_rejection_names_terminal_refusal(tmp_path):
    assert runner.gate_rejection(_refusal_log(tmp_path)) == "a tool call"


def test_gate_rejection_none_when_not_terminal(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("warning: rejected a tool call\nkept working for 25 min\n",
                   encoding="utf-8")
    assert runner.gate_rejection(log) is None
    assert runner.gate_rejection(tmp_path / "missing.log") is None


def test_gate_rejection_reads_the_postmortem_name(tmp_path):
    log = _refusal_log(tmp_path)
    with log.open("a", encoding="utf-8") as fh:
        fh.write("postmortem: rejected a tool call was: Exec(gcloud builds submit)\n")
    assert runner.gate_rejection(log) == "Exec(gcloud builds submit)"


def test_mark_gate_rejected_stamps_the_record(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.config, "DISPATCH_LOG_DIR", tmp_path)
    record = {"repo": "R", "file": "D.md", "pid": 1, "log": "x.log"}
    stamped = runner.mark_gate_rejected(record, "mcp__mailbox__mailbox_send")
    assert stamped["gate_rejected"] == "mcp__mailbox__mailbox_send"
    lines = (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[-1])["gate_rejected"] == "mcp__mailbox__mailbox_send"


def test_retry_gate_blocks_same_mode_and_grants():
    record = {"permission_mode": "smart",
              "permission_grants": ["Exec(gcloud builds submit)"]}
    text = _directive("- Exec(gcloud builds submit)\n")
    assert permission_policy.retry_allowed_after_gate(record, text) is False


def test_retry_gate_allows_when_grants_or_mode_changed():
    record = {"permission_mode": "accept-edits", "permission_grants": []}
    text = _directive("- Exec(gcloud builds submit)\n")
    assert permission_policy.retry_allowed_after_gate(record, text) is True
    record2 = {"permission_mode": "smart",
               "permission_grants": ["mcp__mailbox__mailbox_send"]}
    assert permission_policy.retry_allowed_after_gate(record2, text) is True


def test_retry_gate_allows_pre_policy_record_without_mode():
    # A run record stamped before the permission policy carries no
    # permission_mode: the launched mode is unknown, so one retry is allowed
    # even when the grants match (both empty).
    text = _directive("")
    assert permission_policy.retry_allowed_after_gate({}, text) is True
    record = {"permission_grants": []}
    assert permission_policy.retry_allowed_after_gate(record, text) is True
