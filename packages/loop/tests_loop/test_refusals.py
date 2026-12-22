"""The refused-call ledger: one durable row per refused call, a post-mortem
line in refusal-terminal dispatch logs, and the refused call named in front of
the classified-death note. The registry/run record are faked everywhere — no
real sessions.db is ever touched."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import refusals


REFUSAL_LOG = "warning: rejected a tool call that requires confirmation\n"


def _record(session_id="sess-1", worktree="C:/wt/r--d", refused_command=None):
    return SimpleNamespace(session_id=session_id, worktree=worktree,
                           refused_command=refused_command)


def _failure(tool_call_id="c1", command="uv pip install x", tool="exec",
             target=None, reason="Rejected"):
    from devin_cli_mcp import registry
    return registry.ToolFailure(tool_call_id=tool_call_id, reason=reason,
                                command=command, tool=tool, target=target)


def _fake_store(monkeypatch, record=None, sessions=None, failures=None):
    """sessions: {session_id: Session-like}; failures: {session_id: [ToolFailure]}."""
    from devin_cli_mcp import registry, runs
    monkeypatch.setattr(runs, "for_directive", lambda repo, file: record)
    monkeypatch.setattr(registry, "sessions_for",
                        lambda wd: sessions or [])
    monkeypatch.setattr(registry, "refusals",
                        lambda sid: (failures or {}).get(sid, []))


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _fake_validate(monkeypatch):
    """The real sandbox.validate() with empty allow/deny/copy_roots/
    download_hosts — the same gates a fresh dispatch applies, decoupled from
    the install's live devin_rules.json."""
    from directive_queue_mcp import sandbox

    real = sandbox.validate
    monkeypatch.setattr(
        sandbox, "validate",
        lambda rules, **kw: real(rules, allow=[], deny=[],
                                 copy_roots=[], download_hosts=[]))


def test_ledger_rows_have_the_full_shape_and_named_described(tmp_path, monkeypatch):
    from directive_queue_mcp import suggest
    _fake_validate(monkeypatch)
    record = _record(session_id="sess-1")
    session = SimpleNamespace(id="sess-2")
    failures = {
        "sess-1": [_failure("c1"), _failure("c2", command="git push")],
        "sess-2": [_failure("c3", command=None, tool="write", target="docs/x.md")],
    }
    _fake_store(monkeypatch, record=record, sessions=[session], failures=failures)
    ledger = tmp_path / refusals.LEDGER

    added = refusals.record("R", "D.md", tmp_path / "missing.log", path=ledger)
    assert added == 3
    rows = _rows(ledger)
    assert {r["session_id"] for r in rows} == {"sess-1", "sess-2"}
    for row in rows:
        assert set(row) == {"at", "repo", "directive", "session_id", "call_index",
                            "tool", "command", "target", "reason", "described",
                            "source", "suggested_grant"}
        assert row["described"]
        assert row["source"] == "sessions.db"
        # uv pip install / git push / a relative write target: none is grantable
        assert row["suggested_grant"] == suggest.NOT_GRANTABLE
    # The refused write is described by tool+target, not an empty command.
    write = next(r for r in rows if r["tool"] == "write")
    assert write["described"] == "write docs/x.md" and write["command"] is None


def test_record_is_idempotent_across_callers(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure()]})
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 1
    # the tick and the classifier can both process the same dead run
    assert refusals.record("R", "D.md", None, path=ledger) == 0
    assert len(_rows(ledger)) == 1


def test_run_record_fallback_names_the_command(tmp_path, monkeypatch):
    record = _record(session_id="sess-9", refused_command="npm run build:x")
    _fake_store(monkeypatch, record=record)
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 1
    (row,) = _rows(ledger)
    assert row["source"] == "run_record" and row["command"] == "npm run build:x"
    assert row["session_id"] == "sess-9" and row["call_index"] == 0


def test_unavailable_row_shows_the_blind_spot_once(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=None)
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", log, path=ledger) == 1
    (row,) = _rows(ledger)
    assert row["source"] == "unavailable" and row["session_id"] is None
    assert row["described"] == "a tool call (arguments not captured)"
    assert refusals.record("R", "D.md", log, path=ledger) == 0


def test_no_rows_and_no_raise_when_nothing_is_recoverable(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=None)
    log = tmp_path / "fine.log"
    log.write_text("work continued happily\ndone\n", encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", log, path=ledger) == 0
    assert not ledger.exists()


def test_missing_registry_package_reads_as_zero_rows(tmp_path, monkeypatch):
    import builtins
    real_import = builtins.__import__

    def boom(name, *args, **kwargs):
        if name.startswith("devin_cli_mcp"):
            raise ImportError("no devin package on this install")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", boom)
    assert refusals.record("R", "D.md", None, path=tmp_path / refusals.LEDGER) == 0
    assert refusals.evidence_note("R", "D.md", "n") == "n"


def test_postmortem_line_appended_once_to_a_refusal_log(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(command="uv run pytest")]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")

    from directive_queue_mcp import runner
    from agentflow_loop import death_classifier

    assert refusals.record("R", "D.md", log, path=tmp_path / refusals.LEDGER) == 1
    text = log.read_text(encoding="utf-8")
    assert text.count(runner._POSTMORTEM_PREFIX) == 1
    assert "uv run pytest" in text
    # the appended line leaves the death class alone on both readers
    assert runner.diagnose_log(log) == runner._REFUSAL_DIAGNOSIS
    tail = text[-2000:]
    sig = death_classifier.classify(tail, {})
    assert sig is not None and sig.name == "refused_confirmation"
    # second processing writes no second line
    refusals.record("R", "D.md", log, path=tmp_path / refusals.LEDGER)
    assert log.read_text(encoding="utf-8").count(runner._POSTMORTEM_PREFIX) == 1


def test_an_sse_line_between_rejection_and_postmortem_stays_a_refusal(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=None)
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG + "sse stream error\n", encoding="utf-8")
    from directive_queue_mcp import runner
    refusals.record("R", "D.md", log, path=tmp_path / refusals.LEDGER)
    assert runner.diagnose_log(log) == runner._REFUSAL_DIAGNOSIS


def test_a_non_refusal_log_is_never_appended_to(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure()]})
    log = tmp_path / "fine.log"
    log.write_text("ran the suite\nall green\n", encoding="utf-8")
    before = log.read_text(encoding="utf-8")
    refusals.record("R", "D.md", log, path=tmp_path / refusals.LEDGER)
    assert log.read_text(encoding="utf-8") == before


def test_classified_death_note_names_the_refused_call(tmp_path, monkeypatch):
    from agentflow_loop import headless_death, death_classifier
    record = _record()
    _fake_store(monkeypatch, record=record,
                failures={"sess-1": [_failure(command="git merge origin/main")]})
    monkeypatch.setattr(headless_death, "_apply_death_action",
                        lambda *a, **k: "blocked")
    monkeypatch.setattr(death_classifier, "record_death", lambda *a, **k: None)
    monkeypatch.setattr(refusals, "record", lambda *a, **k: 0)
    monkeypatch.setattr(death_classifier, "classify",
                        lambda tail, facts: SimpleNamespace(name="refused_confirmation"))
    monkeypatch.setattr(death_classifier, "action_for",
                        lambda sig: SimpleNamespace(
                            action="block_human",
                            note_template="death-classifier: {reason} - a tool call ended it"))

    trigger = {"repo": "R", "file": "D.md", "log": "x.log", "path": ""}
    result, raw = headless_death._classified_death(trigger, "tail", {})
    assert result["summary"].startswith("refused: git merge origin/main; ")


def test_classified_death_note_is_unchanged_when_the_store_names_none(tmp_path, monkeypatch):
    from agentflow_loop import headless_death, death_classifier
    _fake_store(monkeypatch, record=None)
    monkeypatch.setattr(headless_death, "_apply_death_action",
                        lambda *a, **k: "blocked")
    monkeypatch.setattr(death_classifier, "record_death", lambda *a, **k: None)
    monkeypatch.setattr(refusals, "record", lambda *a, **k: 0)
    monkeypatch.setattr(death_classifier, "classify",
                        lambda tail, facts: SimpleNamespace(name="refused_confirmation"))
    monkeypatch.setattr(death_classifier, "action_for",
                        lambda sig: SimpleNamespace(
                            action="block_human",
                            note_template="death-classifier: {reason} - a tool call ended it"))
    trigger = {"repo": "R", "file": "D.md", "log": "x.log", "path": ""}
    result, raw = headless_death._classified_death(trigger, "tail", {})
    assert result["summary"].startswith("death-classifier: refused_confirmation")


def test_evidence_note_clips_to_the_cap(monkeypatch):
    from devin_cli_mcp import registry, runs
    monkeypatch.setattr(runs, "for_directive",
                        lambda repo, file: _record())
    monkeypatch.setattr(registry, "sessions_for", lambda wd: [])
    monkeypatch.setattr(registry, "refusals",
                        lambda sid: [_failure(command="x" * 400)])
    note = refusals.evidence_note("R", "D.md", "generic note", cap=60)
    assert len(note) == 60 and note.startswith("refused: xxx")


def test_every_classified_death_records_the_ledger(monkeypatch):
    # A run that died another way may still have refused calls earlier.
    from agentflow_loop import headless_death, death_classifier
    calls = []
    _fake_store(monkeypatch, record=None)
    monkeypatch.setattr(headless_death, "_apply_death_action", lambda *a, **k: "blocked")
    monkeypatch.setattr(death_classifier, "record_death", lambda *a, **k: None)
    monkeypatch.setattr(refusals, "record",
                        lambda repo, file, log: calls.append((repo, file, log)) or 0)
    monkeypatch.setattr(death_classifier, "classify",
                        lambda tail, facts: SimpleNamespace(name="pid_gone"))
    monkeypatch.setattr(death_classifier, "action_for",
                        lambda sig: SimpleNamespace(action="block_human", note_template="n {reason}"))
    trigger = {"repo": "R", "file": "D.md", "log": "dead.log", "path": ""}
    headless_death._classified_death(trigger, "tail", {})
    assert calls == [("R", "D.md", "dead.log")]


FAKE_TOKEN = "ghp_FAKEtokenFAKEtokenFAKEtoken12"


def test_safe_masks_every_token_family_and_caps_length():
    assert refusals._safe(None) is None
    out = refusals._safe(
        'curl https://u:p@h -H "Authorization: Bearer ' + FAKE_TOKEN + '" x')
    assert "p@h" not in out and "://[redacted]@" in out
    assert "Bearer [redacted]" in out and FAKE_TOKEN not in out
    for name in ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD"):
        assert refusals._safe(f"cmd {name}=sekret") == f"cmd {name}=[redacted]"
    for leaked in ("gho_abc", "github_pat_xyz", "sk-live-1", "AIzaSyFAKE"):
        assert refusals._safe(f"cmd {leaked}") == "cmd [redacted]"
    # a suffixed env name is masked whole (OPENROUTER_API_KEY=...)
    assert refusals._safe("export OPENROUTER_API_KEY=sk-or-v1-abc") == \
        "export OPENROUTER_API_KEY=[redacted]"
    assert len(refusals._safe("z" * 400)) == 120
    # the cut can never leave a partial token behind
    out = refusals._safe("pad " * 40 + FAKE_TOKEN)
    assert len(out) == 120 and "ghp_" not in out


def test_the_ledger_row_never_carries_the_secret(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(
                    command='curl -H "Authorization: Bearer ' + FAKE_TOKEN + '" '
                            "https://api.example/x " + "pad " * 80)]})
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 1
    blob = ledger.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in blob and "Bearer [redacted]" in blob
    (row,) = _rows(ledger)
    assert len(row["command"]) <= 120 and len(row["described"]) <= 120


def test_the_ledger_row_masks_url_creds_assignments_and_targets(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [
                    _failure("c1", command="git push https://u:" + FAKE_TOKEN + "@x/r"),
                    _failure("c2", command="export MY_API_KEY=" + FAKE_TOKEN),
                    _failure("c3", command=None, tool="write",
                             target="https://h/?key=" + FAKE_TOKEN),
                ]})
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 3
    blob = ledger.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in blob
    assert "://[redacted]@" in blob and "MY_API_KEY=[redacted]" in blob


def test_the_postmortem_line_never_carries_the_secret(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(
                    command="curl -H 'Authorization: Bearer " + FAKE_TOKEN + "' x")]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    refusals.record("R", "D.md", log, path=tmp_path / refusals.LEDGER)
    text = log.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in text and "Bearer [redacted]" in text
    assert text.count("postmortem:") == 1


def test_the_blocked_note_never_carries_the_secret(tmp_path, monkeypatch):
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(
                    command="curl -H 'Authorization: Bearer " + FAKE_TOKEN + "' x")]})
    note = refusals.evidence_note("R", "D.md", "a tool call ended it")
    assert FAKE_TOKEN not in note
    assert note.startswith(
        "refused: curl -H 'Authorization: Bearer [redacted]'")


def test_the_refused_command_fallback_is_masked(tmp_path, monkeypatch):
    record = _record(session_id="s", refused_command="export KEY=" + FAKE_TOKEN)
    _fake_store(monkeypatch, record=record)
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 1
    blob = ledger.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in blob and "KEY=[redacted]" in blob


def test_rows_carry_a_vetted_grant_or_the_not_grantable_text(tmp_path, monkeypatch):
    from directive_queue_mcp import suggest
    _fake_validate(monkeypatch)
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [
                    _failure("c1", command="uv run pytest -q"),
                    _failure("c2", command="git push -u origin b"),
                ]})
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 2
    by_cmd = {r["command"]: r for r in _rows(ledger)}
    assert by_cmd["uv run pytest -q"]["suggested_grant"] == "Exec(uv run pytest -q)"
    assert by_cmd["git push -u origin b"]["suggested_grant"] == suggest.NOT_GRANTABLE


def test_a_refused_write_outside_the_worktree_drafts_a_read_rule(tmp_path, monkeypatch):
    _fake_validate(monkeypatch)
    outside = str(tmp_path / "helper.py")
    _fake_store(monkeypatch, record=_record(worktree="C:/wt"),
                failures={"sess-1": [_failure(
                    "c1", command=None, tool="write", target=outside)]})
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 1
    (row,) = _rows(ledger)
    assert row["suggested_grant"] == f"Read({outside})"


def test_the_unavailable_blind_spot_row_keeps_a_null_grant(tmp_path, monkeypatch):
    _fake_validate(monkeypatch)
    _fake_store(monkeypatch, record=None)
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", log, path=ledger) == 1
    (row,) = _rows(ledger)
    assert row["source"] == "unavailable" and row["suggested_grant"] is None


def test_a_suggested_grant_never_carries_the_secret(tmp_path, monkeypatch):
    """The grant is drafted from the _safe()'d call: an Exec() draft holds
    [redacted] where the secret was, never the token itself."""
    _fake_validate(monkeypatch)
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(
                    command="export KEY=" + FAKE_TOKEN)]})
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record("R", "D.md", None, path=ledger) == 1
    (row,) = _rows(ledger)
    assert row["suggested_grant"] == "Exec(export KEY=[redacted])"
    assert FAKE_TOKEN not in row["suggested_grant"]


def test_the_blocked_note_carries_the_grant_bullet_when_it_fits(monkeypatch):
    _fake_validate(monkeypatch)
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(command="uv run pytest -q")]})
    note = refusals.evidence_note("R", "D.md", "a tool call ended it")
    assert note.endswith("; ## Sandbox needs: - Exec(uv run pytest -q)")


def test_the_blocked_note_drops_the_bullet_it_cannot_fit(monkeypatch):
    _fake_validate(monkeypatch)
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(command="uv run pytest -q")]})
    note = refusals.evidence_note("R", "D.md", "n" * 290)
    assert "## Sandbox needs:" not in note
    assert note.startswith("refused: uv run pytest -q; ")
    assert len(note) <= 300


def test_the_blocked_note_names_a_non_grantable_call_without_a_bullet(monkeypatch):
    """The refused call's own name is never dropped: a `git push` refusal shows
    the call, not a draft — there is no paste-able grant for it."""
    _fake_validate(monkeypatch)
    _fake_store(monkeypatch, record=_record(),
                failures={"sess-1": [_failure(command="git push -u origin b")]})
    note = refusals.evidence_note("R", "D.md", "a tool call ended it")
    assert "refused: git push -u origin b" in note
    assert "## Sandbox needs:" not in note


# --- record_spawn: capture for a run that died inside the spawn check -------
# Disposable_Run (2026-10-18): killed on its first refused call, before
# supervise_launched bound a session to a RunRecord — the worktree's fresh
# sessions (this launch's own diff) still name the call.


def _spawn_store(monkeypatch, sessions=None, failures=None):
    """sessions: [Session-like]; failures: {session_id: [ToolFailure]}. The run
    record seam is never touched — a spawn-dead run has none."""
    from devin_cli_mcp import registry
    monkeypatch.setattr(registry, "sessions_for", lambda wd: sessions or [])
    monkeypatch.setattr(registry, "refusals",
                        lambda sid: (failures or {}).get(sid, []))


def test_spawn_death_writes_the_refused_call_from_fresh_sessions(tmp_path, monkeypatch):
    old = SimpleNamespace(id="old-sess")
    new = SimpleNamespace(id="new-sess")
    _spawn_store(monkeypatch, sessions=[new, old],
                 failures={"new-sess": [_failure(command="docker compose up")]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER

    tool = refusals.record_spawn("R", "D.md", log, "C:/wt", {"old-sess"},
                                 agent_id="agent-1", path=ledger)
    assert tool == "exec"
    (row,) = _rows(ledger)
    assert row["tool"] == "exec" and row["command"] == "docker compose up"
    assert row["source"] == "spawn" and row["session_id"] == "new-sess"
    assert row["agent_id"] == "agent-1" and row["call_index"] == 0
    # and the dispatch log gets the same post-mortem line as a mid-run death
    assert "docker compose up" in log.read_text(encoding="utf-8")


def test_spawn_death_is_idempotent_but_still_names_the_tool(tmp_path, monkeypatch):
    _spawn_store(monkeypatch, sessions=[SimpleNamespace(id="s")],
                 failures={"s": [_failure(command="uv pip install x")]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record_spawn("R", "D.md", log, "C:/wt", set(), path=ledger) == "exec"
    # a second capture (e.g. the beat later) writes no second row
    assert refusals.record_spawn("R", "D.md", log, "C:/wt", set(), path=ledger) == "exec"
    assert len(_rows(ledger)) == 1


def test_spawn_death_without_a_snapshot_scans_nothing(tmp_path, monkeypatch):
    """before_sessions=None means the pre-launch snapshot failed: no session is
    knowably this run's, so the only row is the blind-spot one."""
    _spawn_store(monkeypatch, sessions=[SimpleNamespace(id="s")],
                 failures={"s": [_failure()]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record_spawn("R", "D.md", log, "C:/wt", None, path=ledger) is None
    (row,) = _rows(ledger)
    assert row["source"] == "unavailable" and row["session_id"] is None


def test_spawn_death_with_no_refusal_writes_nothing(tmp_path, monkeypatch):
    _spawn_store(monkeypatch, sessions=[SimpleNamespace(id="s")])
    log = tmp_path / "fine.log"
    log.write_text("error: unknown option --bogus\n", encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record_spawn("R", "D.md", log, "C:/wt", set(), path=ledger) is None
    assert not ledger.exists()


def test_spawn_death_unavailable_row_when_sessions_say_nothing(tmp_path, monkeypatch):
    _spawn_store(monkeypatch, sessions=[SimpleNamespace(id="s")])
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    assert refusals.record_spawn("R", "D.md", log, "C:/wt", set(), path=ledger) is None
    (row,) = _rows(ledger)
    assert row["source"] == "unavailable"


def test_spawn_death_masks_the_refused_args(tmp_path, monkeypatch):
    _spawn_store(monkeypatch, sessions=[SimpleNamespace(id="s")],
                 failures={"s": [_failure(
                     command="curl -H 'Authorization: Bearer " + FAKE_TOKEN + "' x")]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    refusals.record_spawn("R", "D.md", log, "C:/wt", set(), path=ledger)
    blob = ledger.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in blob and "Bearer [redacted]" in blob


def test_a_real_row_blocks_a_later_blind_spot_row(tmp_path, monkeypatch):
    """The spawn capture wrote real evidence; a later record() pass finding no
    sessions must not add the 'arguments not captured' row beside it."""
    _spawn_store(monkeypatch, sessions=[SimpleNamespace(id="s")],
                 failures={"s": [_failure(command="docker compose up")]})
    log = tmp_path / "dead.log"
    log.write_text(REFUSAL_LOG, encoding="utf-8")
    ledger = tmp_path / refusals.LEDGER
    refusals.record_spawn("R", "D.md", log, "C:/wt", set(), path=ledger)

    _fake_store(monkeypatch, record=None)
    assert refusals.record("R", "D.md", log, path=ledger) == 0
    assert [r["source"] for r in _rows(ledger)] == ["spawn"]
