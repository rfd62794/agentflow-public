"""free_persona_call: the native free lane as a specialist transport.

PRIVACY - a token-shaped string reaches the client masked, and a prompt
naming a protected repo or a deny_terms entry is refused before the client
is ever called. QUOTA - one failing reply ends the run: no retry loop.
"""

from types import SimpleNamespace

import pytest

from agentflow_loop import free_persona_call
from agentflow_loop.free_persona_call import FreeCallError, FreeCallRefused


def _settings(tmp_path, **free):
    free.setdefault("providers", ["groq"])
    return SimpleNamespace(free=free, secrets_file=None,
                           state_dir=tmp_path / "state")


def _fake_client(monkeypatch, reply):
    """Replace client.ask with a recording fake; returns the calls list."""
    calls = []

    def fake_ask(lane_cfg, prompt, **kw):
        calls.append(prompt)
        return reply

    monkeypatch.setattr(free_persona_call.client, "ask", fake_ask)
    return calls


def test_a_token_in_the_prompt_reaches_the_client_masked(tmp_path, monkeypatch):
    calls = _fake_client(monkeypatch, (True, "the verdict", {"provider": "groq"}))
    token = "sk-" + "aB3xY7zQ" * 4
    call = free_persona_call.call_for(_settings(tmp_path), kind="reviewer")
    assert call(f"diff text with {token} inside") == "the verdict"
    assert len(calls) == 1 and token not in calls[0]


def test_a_prompt_naming_a_protected_repo_is_refused(tmp_path, monkeypatch):
    calls = _fake_client(monkeypatch, (True, "ok", {}))
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset({"SecretRepo"}))
    call = free_persona_call.call_for(_settings(tmp_path), kind="reviewer")
    with pytest.raises(FreeCallRefused, match="SecretRepo"):
        call("the diff touches SecretRepo/packages/x.py")
    assert calls == []


def test_a_prompt_naming_a_deny_term_is_refused(tmp_path, monkeypatch):
    calls = _fake_client(monkeypatch, (True, "ok", {}))
    settings = _settings(tmp_path, deny_terms=["AcmeInternal"])
    call = free_persona_call.call_for(settings, kind="reviewer")
    with pytest.raises(FreeCallRefused, match="deny_terms"):
        call("review the AcmeInternal change")
    assert calls == []


@pytest.mark.parametrize("reason", ["groq: HTTP 429 - quota exceeded",
                                    "groq: HTTP 402 - credits exhausted"])
def test_one_failing_reply_raises_after_exactly_one_ask(tmp_path, monkeypatch, reason):
    calls = _fake_client(monkeypatch, (False, reason, {"provider": "groq"}))
    call = free_persona_call.call_for(_settings(tmp_path), kind="reviewer")
    with pytest.raises(FreeCallError, match="402|429"):
        call("the diff")
    assert len(calls) == 1


def test_a_limits_refusal_is_surfaced_not_retried(tmp_path, monkeypatch):
    reason = "limits: daily cap reached for groq"
    calls = _fake_client(monkeypatch, (False, reason, {"provider": "groq"}))
    call = free_persona_call.call_for(_settings(tmp_path), kind="reviewer")
    with pytest.raises(FreeCallError, match="daily cap reached"):
        call("the diff")
    assert len(calls) == 1
