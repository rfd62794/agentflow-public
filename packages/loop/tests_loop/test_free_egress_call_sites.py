"""The call-site matrix: every client.ask caller drives its real code path
with a stub urllib opener while the payload carries one fake secret of every
shape - the recorded request body must contain none of them.

agentflow_free cannot import the loop's scrubber (the architecture ratchet
refuses that edge), so agentflow_loop.__init__ registers
free_egress.egress_text as client.ask's hook; importing agentflow_loop is
what makes these tests exercise the real boundary. The fixture re-registers
it anyway - a neighbouring suite's monkeypatching must not be able to leave
the door open.

Fake secrets only: every value is built in the test from fragments, so no
scanner flags a real key.
"""

import io
import json
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_free import call_meta, client, scheduler
from agentflow_loop import (eval_judge, eval_run, free_classify_agreement,
                            free_egress, free_fill, free_ramp_emit,
                            free_shadow_replay, specialists)
from agentflow_loop.cli_commands import ask as ask_cmd

NOW = datetime(2026, 10, 13, 10, 0)

# One fake per shape, one per line, bare - a `name:` prefix would let the
# generic >=16-char separator rule claim a save the named shape should own.
FAKES = (
    "sk-" + "aB3xY7" * 4,
    "sk-proj-" + "Qm2vL8" * 4,
    "eyJhbGci9" + "." + "eyJzdWIx" + "." + "c2lnbmF0dXJl",
    "AKIA" + "0BCD" * 4,
    "ASIA" + "9XYZ" * 4,
    "ghp_" + "zQ9wE7" * 4,
    "gho_" + "rT5yU8" * 4,
    "ghs_" + "iO2pA6" * 4,
    "xoxb-123456-ab12cd34ab12cd34",
    "-----BEGIN PGP PRIVATE KEY BLOCK-----\n" + "qAA1" * 8
    + "\n-----END PGP PRIVATE KEY BLOCK-----",
    "\\\\fs01\\share\\Users\\jdoe9\\docs",
    "C:\\Users\\realperson99\\proj",
    "basic " + "dXNlcjA" * 4,
    "mail ci.bot42@fake-mail.example about it",
    "curl -u fakebot:passw0rd9 https://x.invalid/",
    "curl --user fakebot2:passw0rd8 https://x.invalid/",
    "ab12" * 16,
    "Xq7_Zm9v" * 6,
)

PAYLOAD = "run log tail, planted fakes:\n" + "\n".join(FAKES)

# Every substring a request body must never contain.
PROBES = (
    "sk-" + "aB3xY7" * 4, "sk-proj-" + "Qm2vL8" * 4, "eyJhbGci9",
    "AKIA" + "0BCD" * 4, "ASIA" + "9XYZ" * 4,
    "ghp_" + "zQ9wE7" * 4, "gho_" + "rT5yU8" * 4, "ghs_" + "iO2pA6" * 4,
    "xoxb-123456", "qAA1qAA1", "jdoe9", "realperson99",
    "dXNlcjA" * 4, "ci.bot42", "passw0rd9", "passw0rd8",
    "ab12" * 16, "Xq7_Zm9v" * 6,
)


@pytest.fixture(autouse=True)
def _real_egress_hook():
    """Pin the real scrub on the hook for every matrix case - any earlier
    test that replaced it cannot leak that state into here."""
    client.set_egress(free_egress.egress_text)
    yield
    client.set_egress(free_egress.egress_text)


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def _wire_network(monkeypatch):
    """Point every client.ask at a recording stub opener and give the lane a
    fake key - the recorded request bodies are the assertion surface. The
    canned reply ('daily_quota ok') parses as the classifier's label so the
    classify/verify paths record a real verdict."""
    seen = []

    def open_(req, timeout=None):
        seen.append(json.loads(req.data.decode("utf-8")))
        return _Resp({"choices": [{"message": {"content": "daily_quota ok"},
                                   "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key-not-real")
    monkeypatch.setattr(urllib.request, "urlopen", open_)
    return seen


def _settings(tmp_path, **kw):
    base = dict(
        free={"providers": ["groq"], "models": {"groq": "fake/free-model-9"},
              "limits": {}},
        secrets_file=None,
        state_dir=tmp_path / "state",
        workspace=tmp_path / "ws",
        brief_file=tmp_path / "state" / "brief.md",
        log_file=tmp_path / "state" / "agentflow.log",
        protected=frozenset(),
        specialist="",
        specialists={"enabled": True, "max_per_day": 12},
        notifier=None,
        plugin_paths=(),
        inbox=tmp_path / "state" / "inbox")
    base.update(kw)
    return SimpleNamespace(**base)


def _assert_no_leaks(seen):
    assert seen, "no provider call was recorded - the site never asked"
    blob = json.dumps(seen)
    for probe in PROBES:
        assert probe not in blob, probe


def _specialist_seams(st, *, directives, runs, tail=PAYLOAD, notify=None):
    return SimpleNamespace(
        specialist=lambda s: specialists._NativeSpecialist(s),
        budget_ok=lambda s: True,
        directives=lambda: directives,
        last_runs=lambda: runs,
        pid_alive=lambda pid, proc_started=None: False,
        read_tail=lambda p, n=3000: tail,
        notify=notify or (lambda *a, **k: None),
        brief=lambda text: None,
        diagnose=lambda *a: None)


def test_specialists_summarize_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    st = _settings(tmp_path)
    d = SimpleNamespace(repo="R", path=Path("X.md"),
                        queue_label="In progress", branch="b1")
    run = {"pid": 4321, "proc_started": 1.0, "log": "L"}
    out = specialists.run(st, NOW, seams=_specialist_seams(
        st, directives=[d], runs={("r", "x.md"): run}))
    assert out["summarized"] == ["R/X.md"]
    _assert_no_leaks(seen)


def test_specialists_verify_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    st = _settings(tmp_path)
    d = SimpleNamespace(repo="R", path=Path("X.md"), queue_label="Review",
                        branch="b1")
    run = {"pid": 4321, "proc_started": 1.0, "log": "L"}
    out = specialists.run(st, NOW, seams=_specialist_seams(
        st, directives=[d], runs={("r", "x.md"): run}))
    assert out["verified"] == ["R/X.md"]
    _assert_no_leaks(seen)


def test_scheduled_specialist_job_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    st = _settings(tmp_path, specialists={
        "enabled": True, "max_per_day": 12,
        "jobs": {"radar": {"daily_at": "07:30", "command": ["x", "y"],
                           "kind": "research",
                           "prompt": "Judge this stdout:\n{output}"}}})
    seams = SimpleNamespace(
        specialist=lambda s: specialists._NativeSpecialist(s),
        budget_ok=lambda s: True,
        run_command=lambda cmd, t: (0, PAYLOAD),
        notify=lambda *a, **k: None)
    out = specialists.scheduled(st, NOW, seams=seams)
    assert out["ran"] == ["radar"]
    _assert_no_leaks(seen)


def test_native_specialist_adapter_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    ok, answer = specialists._NativeSpecialist(_settings(tmp_path)).ask(
        "summarize", PAYLOAD)
    assert ok
    _assert_no_leaks(seen)


def test_a_configured_plugin_specialist_ask_is_scrubbed(tmp_path, monkeypatch):
    """The one door client.ask does not cover: a configured plug-in's own
    transport. _resolve_specialist wraps its ask with the same egress
    function, so the plug-in only ever sees scrubbed text."""

    class _Fake:
        def __init__(self):
            self.calls = []

        def ask(self, kind, text):
            self.calls.append((kind, text))
            return True, "ok"

    fake = _Fake()
    monkeypatch.setattr(specialists.plugins, "build", lambda spec, s: fake)
    agent = specialists._resolve_specialist(
        _settings(tmp_path, specialist="fake.mod:Fake"))
    ok, answer = agent.ask("verify", PAYLOAD)
    assert ok and answer == "ok"
    [(kind, text)] = fake.calls
    assert kind == "verify" and text != PAYLOAD
    for probe in PROBES:
        assert probe not in text, probe


def test_free_fill_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    st = _settings(tmp_path)
    items = {"reviews": [{"key": "r1", "kind": "review", "prompt": PAYLOAD}]}
    monkeypatch.setattr(free_fill, "items_for",
                        lambda s, n, stage: list(items.get(stage) or []))
    monkeypatch.setattr(free_fill, "_refresh_due", lambda s, n: False)
    out = free_fill.run(st, NOW)
    assert out["served"]["reviews"] == 1
    _assert_no_leaks(seen)


def test_ramp_mail_draft_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    body = "\n".join([f"line {i} of the note" for i in range(24)]
                     + [PAYLOAD])
    info = free_ramp_emit.mail_draft(_settings(tmp_path), body, now=NOW)
    assert info is not None
    _assert_no_leaks(seen)


def test_classify_agreement_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    from agentflow_loop import config as af_config
    from directive_queue_mcp import config as queue_config
    st = _settings(tmp_path)
    death_dir = tmp_path / "deaths"
    death_dir.mkdir()
    (death_dir / free_classify_agreement.DEATH_EVENTS).write_text("", encoding="utf-8")
    (death_dir / free_classify_agreement.RUNS_FILE).write_text("", encoding="utf-8")
    (death_dir / free_classify_agreement.UNKNOWN_SIGNATURES).write_text(
        json.dumps({"at": NOW.isoformat(), "repo": "R", "directive": "D",
                    "log_tail": PAYLOAD}) + "\n", encoding="utf-8")
    monkeypatch.setattr(af_config, "load", lambda: st)
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", str(death_dir))
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(free_classify_agreement, "REPORT_PATH",
                        tmp_path / "out.md")
    assert free_classify_agreement.main(["--limit", "5"]) == 0
    _assert_no_leaks(seen)


def test_eval_free_trial_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    monkeypatch.setattr(eval_run, "_settings", lambda: _settings(tmp_path))
    log_path = tmp_path / "trial.log"
    proc = eval_run._default_launch(eval_run.Config.parse("free:groq"),
                                    PAYLOAD, tmp_path / "wd", log_path)
    assert proc.poll() == 0
    sidecar = json.loads((tmp_path / "trial.free.json").read_text(encoding="utf-8"))
    assert sidecar["scrubbed"] is True and sidecar["ok"] is True
    _assert_no_leaks(seen)


def test_eval_judge_ask_is_scrubbed(tmp_path, monkeypatch):
    """Regression: the already-scrubbed judge path still works - scrubbing
    twice (judge_redact's inputs, then the boundary's prompt) must stay
    idempotent and must still reach the provider."""
    seen = _wire_network(monkeypatch)
    ask = eval_judge._ask_with(_settings(tmp_path))
    ok, text, meta = ask(PAYLOAD)
    assert ok
    _assert_no_leaks(seen)


def test_shadow_replay_ask_is_scrubbed(tmp_path, monkeypatch):
    """Regression: the one already-scrubbed site (PR #813) still works -
    candidates egress at read AND the boundary scrubs the formatted prompt."""
    seen = _wire_network(monkeypatch)
    st = _settings(tmp_path)
    deaths = [{"at": datetime.now().isoformat(), "repo": "R",
               "directive": "D.md", "truth": "daily_quota",
               "log_tail": PAYLOAD, "skip": None}]
    out = free_shadow_replay.replay(
        st, "death-class", days=7, limit=3,
        ask=free_shadow_replay._ask_seam(st, "death-class"),
        sources={"deaths": deaths})
    assert out["replayed"] == 1
    _assert_no_leaks(seen)


def test_ask_cli_free_lane_is_scrubbed(tmp_path, monkeypatch, capsys):
    seen = _wire_network(monkeypatch)
    monkeypatch.setattr(ask_cmd, "load_settings", lambda: _settings(tmp_path))
    args = SimpleNamespace(lane="free", text=PAYLOAD, queue_only=False)
    assert ask_cmd.dispatch(args) == 0
    _assert_no_leaks(seen)


def test_a_429s_persisted_detail_carries_no_token(tmp_path, monkeypatch):
    """The persisted-text half of the boundary: register() also wires
    token_scrub into call_meta.redact_ids, so a provider's 429 body echoing a
    secret lands in limits.json masked - not just account ids."""
    free_egress.register()
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key-not-real")
    token = "ghp_" + "zQ9wE7" * 4

    def open_(req, timeout=None):
        body = json.dumps({"error": {"message":
            f"quota exceeded for credential {token}"}}).encode("utf-8")
        raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", open_)
    st = _settings(tmp_path)
    ok, _, _ = client.ask(st.free, "p", kind="ask", settings=st)
    assert not ok
    limits_file = tmp_path / "state" / "free" / "limits.json"
    text = limits_file.read_text(encoding="utf-8")
    assert token not in text and "[redacted]" in text
    # the wiring itself: register() installed the real scrubber on call_meta
    assert call_meta.redact_ids(f"echo {token}") == "echo [redacted]"


def test_scheduler_default_ask_is_scrubbed(tmp_path, monkeypatch):
    seen = _wire_network(monkeypatch)
    seams = SimpleNamespace(
        specialists=None,
        items=lambda stage: ([{"key": "r1", "kind": "review",
                               "prompt": PAYLOAD}] if stage == "reviews" else []),
        ask=None,                       # the default branch: client.ask itself
        store=lambda *a: None,
        eval_trial=None, eval_sweep=None,
        all_gated=lambda: False,
        reference_grade=None)
    out = scheduler.daily_fill(_settings(tmp_path), NOW, seams=seams)
    assert out["served"]["reviews"] == 1
    _assert_no_leaks(seen)
