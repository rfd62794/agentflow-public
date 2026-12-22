"""A verdict is never mailed to a literal requester label (no inbox exists).

2026-12-02: the lane mailed verdicts to `agentflow-lane-scan`; other installs' relay
readers refused the entries as an undeclared addressee. Real requesters still get mail.
"""
from __future__ import annotations

from agentflow_loop import verify_lane_requests_cloud as cloud


def _fake_mailer(monkeypatch):
    from directive_queue_mcp import config as dq_config
    from directive_queue_mcp import mailbox_client

    sent = []
    monkeypatch.setattr(mailbox_client, "config_block", lambda env: {})
    monkeypatch.setattr(mailbox_client, "run_name", lambda kind, install: "verify-test")
    monkeypatch.setattr(mailbox_client, "settings", lambda env, block=None, actor=None: object())
    monkeypatch.setattr(dq_config, "install_name", lambda env: "test")
    monkeypatch.setattr(
        cloud.mailbox_relay, "send_any",
        lambda s, block, to, text, kind=None: sent.append((to, kind, text)))
    return cloud._mailer({}), sent


def test_label_requesters_get_no_mail(monkeypatch):
    send, sent = _fake_mailer(monkeypatch)
    for label in ("agentflow-lane-scan", "agentflow-beat"):
        send(label, "verdict", "safe")
    assert sent == []


def test_a_real_requester_still_gets_the_verdict(monkeypatch):
    send, sent = _fake_mailer(monkeypatch)
    send("devin-tower-overseer", "verdict", "safe")
    assert sent == [("devin-tower-overseer", "verdict", "safe")]


def test_label_set_is_exactly_the_two_automatic_scanners():
    from agentflow_loop import beat_known, verify_lane_pr_scan
    assert cloud.LABEL_REQUESTERS == {beat_known.REQUESTER, verify_lane_pr_scan.REQUESTER}
