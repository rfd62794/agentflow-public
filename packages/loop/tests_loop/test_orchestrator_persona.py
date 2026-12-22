"""`agentflow orchestrator-persona` (Orchestrator_Persona_Directive): the
leased Sonnet reader over orchestrator-digest - a [collective]
orchestrator_minutes cadence gate, one `orchestrator-persona:digest` claim on
claims.json, the deterministic digest read, ONE bounded model pass only when
the Attention section is non-empty, and its few lines mailed to Robert.

Every machine-touching half is a fake seam: no processes, no network, no real
mailbox, no peers. The only real writes any test allows are the persona state
file and claims.json under tmp_path.
"""

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import leases, orchestrator_persona as persona

NOW = datetime(2026, 11, 20, 12, 0)
STATE = "orchestrator-persona.json"


def settings(tmp_path, **kw):
    base = dict(name="laptop", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", source=tmp_path / "agentflow.toml",
                log_file=tmp_path / "state" / "log.txt", claude_cli="claude",
                collective={"orchestrator_minutes": 60})
    base.update(kw)
    return SimpleNamespace(**base)


def digest_result(attention=(), lines=None):
    return {"lines": lines or ["Devices:", "  Laptop: ok",
                               "Attention:", "  none"],
            "model": {}, "nothing_new": False,
            "attention": list(attention), "unknown": [], "first_run": False}


def fake_seams(digest=None, **kw):
    """The seam namespace plus a calls dict recording every fake's traffic."""
    calls = {"digest": 0, "model": [], "mail": [], "log": [], "commit": []}
    base = dict(
        clock=lambda: NOW,
        power_mode=lambda: "normal",
        digest=digest or (lambda: digest_result()),
        claude_ok=lambda: True,
        model=lambda text: calls["model"].append(text)
        or ["line one", "line two"],
        mail_to=lambda: "robert-claude-test",
        mail=lambda to, text: calls["mail"].append((to, text)),
        notes_dir=lambda: Path("unused-notes"),
        commit=lambda repo, path, msg: calls["commit"].append((path, msg))
        or "abc123",
        log=lambda line: calls["log"].append(line),
    )
    base.update(kw)
    user_digest = base["digest"]

    def counted():
        calls["digest"] += 1
        return user_digest()

    base["digest"] = counted
    return SimpleNamespace(**base), calls


def read_state(st):
    return json.loads((Path(st.state_dir) / STATE).read_text())


# --- cadence and lease gates --------------------------------------------------

def test_cadence_minutes_defaults_and_parses(tmp_path):
    assert persona.cadence_minutes(settings(tmp_path, collective={})) == 60.0
    assert persona.cadence_minutes(
        settings(tmp_path, collective={"orchestrator_minutes": 30})) == 30.0
    assert persona.cadence_minutes(
        settings(tmp_path, collective={"orchestrator_minutes": "junk"})) == 60.0


def test_a_second_call_inside_the_cadence_is_not_due(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams()
    persona.run_once(st, sm)
    out = persona.run_once(st, sm)
    assert "not due" in out["skipped"] and out["ran"] is False
    assert calls["digest"] == 1          # the second call never reached the digest


def test_force_bypasses_the_cadence_gate(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams()
    persona.run_once(st, sm)
    out = persona.run_once(st, sm, force=True)
    assert out["skipped"] is None and calls["digest"] == 2


def test_lease_contention_runs_exactly_once(tmp_path):
    """A second overseer whose lease read hits the live claim yields: a run
    nested inside the holder's own digest sees the lease held - one runner."""
    st = settings(tmp_path)
    inner_sm, inner_calls = fake_seams()
    nested = []

    def digest_then_contender():
        nested.append(persona.run_once(st, inner_sm))   # 'second overseer' mid-run
        return digest_result()

    sm, calls = fake_seams(digest=digest_then_contender)
    out = persona.run_once(st, sm)
    assert out["digest"] == "quiet"                        # holder ran to completion
    assert "lease" in nested[0]["skipped"]
    assert inner_calls["digest"] == 0                      # the contender never read


def test_a_contender_that_was_due_before_the_lease_rechecks_after(tmp_path,
                                                                   monkeypatch):
    """A contender reads the (empty) state, then another overseer runs a full
    read and releases before the contender claims: under the lease the
    contender must see the fresh last_read and yield - one read per cadence."""
    st = settings(tmp_path)
    holder_sm, holder_calls = fake_seams()
    real_claim = persona._claim
    raced = []

    def claim_after_a_rival_read(state_dir, holder, ttl_s):
        if not raced:
            raced.append(None)                    # the rival's own claim is plain
            raced[0] = persona.run_once(st, holder_sm)  # rival wins the race
        return real_claim(state_dir, holder, ttl_s)

    monkeypatch.setattr(persona, "_claim", claim_after_a_rival_read)
    sm, calls = fake_seams()
    out = persona.run_once(st, sm)
    assert raced[0]["ran"] is True and holder_calls["digest"] == 1
    assert "not due" in out["skipped"] and out["ran"] is False
    assert calls["digest"] == 0                     # the contender never read
    assert persona.CLAIM not in leases.load(st.state_dir)   # and still released


def test_a_preheld_lease_yields_the_run(tmp_path):
    st = settings(tmp_path)
    now = time.time()
    assert leases.save(st.state_dir, {persona.CLAIM: {
        "kind": persona.CLAIM_KIND, "key": persona.CLAIM_KEY,
        "holder": "other-overseer", "ttl_s": 300,
        "claimed_at": now, "expires_at": now + 300}})
    sm, calls = fake_seams()
    out = persona.run_once(st, sm)
    assert "other-overseer" in out["skipped"]
    assert calls["digest"] == 0 and calls["model"] == []


def test_the_lease_is_released_and_an_expired_one_reclaims(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams()
    persona.run_once(st, sm)
    held = leases.load(st.state_dir)
    assert persona.CLAIM not in held               # released at the run's end
    expired = time.time() - 10
    assert leases.save(st.state_dir, {persona.CLAIM: {
        "kind": persona.CLAIM_KIND, "key": persona.CLAIM_KEY,
        "holder": "dead-overseer", "ttl_s": 1,
        "claimed_at": expired, "expires_at": expired + 1}})
    out = persona.run_once(st, sm, force=True)     # expired claims never block
    assert "lease" not in (out["skipped"] or "")


def test_paused_power_mode_stops_the_read(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams(power_mode=lambda: "paused")
    out = persona.run_once(st, sm)
    assert "paused" in out["skipped"] and calls["digest"] == 0
    assert not (Path(st.state_dir) / STATE).exists()


# --- the digest read ------------------------------------------------------------

def test_quiet_read_records_and_spends_no_model(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams()
    out = persona.run_once(st, sm)
    assert out["ran"] and out["digest"] == "quiet" and out["skipped"] is None
    assert calls["digest"] == 1 and calls["model"] == [] and calls["mail"] == []
    state = read_state(st)
    assert state["last_outcome"] == "quiet" and state["last_read"]


def test_attention_mails_the_model_lines_to_robert(tmp_path):
    st = settings(tmp_path)
    items = ["tower: NO STATUS (last seen never)",
             "Blocked AgentFlow/Old.md - tests red on main"]
    sm, calls = fake_seams(digest=lambda: digest_result(attention=items))
    out = persona.run_once(st, sm)
    assert out["mailed"] and out["model"] and out["attention"] == 2
    assert calls["model"] == ["\n".join(items)]     # the Attention text is the whole input
    assert calls["mail"] == [("robert-claude-test", "line one\nline two")]
    assert out["lines"] == ["line one", "line two"] and out["to"] == "robert-claude-test"
    assert read_state(st)["last_outcome"] == "attention"
    assert persona.main(st, seams=sm, force=True) == 0


def test_a_failing_digest_is_logged_and_never_reaches_the_model(tmp_path):
    st = settings(tmp_path)

    def boom():
        raise RuntimeError("peers unreachable")

    sm, calls = fake_seams(digest=boom)
    out = persona.run_once(st, sm)
    assert out["digest"] == "failed" and "digest failed" in out["skipped"]
    assert calls["model"] == [] and calls["mail"] == []
    assert any("digest failed" in line for line in calls["log"])
    assert read_state(st)["last_outcome"].startswith("error")
    assert persona.main(st, seams=sm, force=True) == 2


def test_a_failing_model_call_is_logged_and_mails_nothing(tmp_path):
    st = settings(tmp_path)

    def boom(_text):
        raise RuntimeError("claude died")

    sm, calls = fake_seams(digest=lambda: digest_result(attention=["x"]),
                           model=boom)
    out = persona.run_once(st, sm)
    assert out["model"] is False and "model failed" in out["skipped"]
    assert calls["mail"] == []
    assert any("model call failed" in line for line in calls["log"])


def test_an_empty_model_answer_sends_no_mail(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams(digest=lambda: digest_result(attention=["x"]),
                           model=lambda text: [])
    out = persona.run_once(st, sm)
    assert "no lines" in out["skipped"] and calls["mail"] == []


def test_a_failing_mail_send_is_logged(tmp_path):
    st = settings(tmp_path)

    def boom(to, text):
        raise RuntimeError("no route")

    sm, calls = fake_seams(digest=lambda: digest_result(attention=["x"]),
                           mail=boom)
    out = persona.run_once(st, sm)
    assert out["model"] is True and "mail failed" in out["skipped"]
    assert out["lines"] == ["line one", "line two"]
    assert any("mail failed" in line for line in calls["log"])


def test_the_claude_budget_gate_vetoes_the_model_not_the_read(tmp_path):
    st = settings(tmp_path)
    sm, calls = fake_seams(digest=lambda: digest_result(attention=["x"]),
                           claude_ok=lambda: False)
    out = persona.run_once(st, sm)
    assert out["attention"] == 1 and out["model"] is False
    assert "budget" in out["skipped"] and calls["model"] == [] \
        and calls["mail"] == []
    assert read_state(st)["last_outcome"] == "attention"


def test_no_claude_cli_skips_the_model(tmp_path):
    st = settings(tmp_path, claude_cli="")
    sm, calls = fake_seams(digest=lambda: digest_result(attention=["x"]))
    out = persona.run_once(st, sm)
    assert "no claude cli" in out["skipped"]
    assert calls["model"] == [] and calls["mail"] == []


# --- read + report boundary and the opt-in daily note ----------------------------

def test_the_run_writes_only_persona_state_and_claims(tmp_path):
    """The digest's own boundary: no queue row, no directive write - the run
    leaves only its state file and claims.json under the state dir."""
    st = settings(tmp_path)
    (tmp_path / "ws").mkdir()
    sm, calls = fake_seams(digest=lambda: digest_result(attention=["x"]))
    persona.run_once(st, sm)
    names = {p.name for p in Path(st.state_dir).iterdir()}
    assert names <= {STATE, leases.CLAIMS_FILE, leases.LOCK_FILE}
    assert list((tmp_path / "ws").iterdir()) == []          # the workspace is untouched
    assert calls["commit"] == []                            # no publish without the flag


def test_the_daily_note_is_off_by_default(tmp_path):
    st = settings(tmp_path)
    notes = tmp_path / "notes"
    sm, calls = fake_seams(notes_dir=lambda: notes)
    persona.run_once(st, sm)
    assert not notes.exists() and calls["commit"] == []


def test_the_daily_note_writes_once_a_day_when_enabled(tmp_path):
    st = settings(tmp_path, collective={
        "orchestrator_minutes": 60, "orchestrator_daily_note": True})
    notes = tmp_path / "notes"
    sm, calls = fake_seams(notes_dir=lambda: notes)
    out = persona.run_once(st, sm)
    written = list(notes.glob("2026-11-20-orchestrator-laptop.md"))
    assert len(written) == 1 and out["note"]
    assert "Devices" in written[0].read_text(encoding="utf-8")
    assert calls["commit"] and calls["commit"][0][1].startswith("orchestrator note")
    persona.run_once(st, sm, force=True)
    assert len(list(notes.glob("*.md"))) == 1              # not a second note today


def test_the_lease_outlives_one_read_even_at_a_zero_cadence(tmp_path,
                                                            monkeypatch):
    """orchestrator_minutes = 0 ("every call") must not lease for 1 s: the claim
    has to cover the model pass, or a second caller takes it mid-read."""
    seen = []
    real_claim = persona._claim

    def spy(state_dir, holder, ttl_s):
        seen.append(ttl_s)
        return real_claim(state_dir, holder, ttl_s)

    monkeypatch.setattr(persona, "_claim", spy)
    st = settings(tmp_path, collective={"orchestrator_minutes": 0})
    sm, _calls = fake_seams()
    persona.run_once(st, sm)
    assert seen and seen[0] >= persona.MODEL_TIMEOUT_S + persona.LEASE_MARGIN_S
    assert persona.lease_ttl_s(120) == 120 * 60      # long cadences keep theirs


def test_a_claims_lock_timeout_exits_2_like_a_save_failure(tmp_path,
                                                           monkeypatch, capsys):
    """Both ways the lease cannot be proven held are failures, not quiet skips."""
    st = settings(tmp_path)
    for detail in ("claims lock timeout", "claims save failed"):
        monkeypatch.setattr(persona, "_claim",
                            lambda *a, d=detail: (False, d))
        sm, _calls = fake_seams()
        assert persona.main(st, seams=sm) == 2, detail
    monkeypatch.setattr(persona, "_claim",
                        lambda *a: (False, "other-overseer"))
    sm, _calls = fake_seams()
    assert persona.main(st, seams=sm) == 0          # a live holder is no failure


def test_force_runs_through_paused_power_mode(tmp_path):
    """The docstring's contract: paused stops the scheduled read, --force runs."""
    st = settings(tmp_path)
    sm, calls = fake_seams(power_mode=lambda: "paused")
    out = persona.run_once(st, sm, force=True)
    assert out["skipped"] is None and calls["digest"] == 1
