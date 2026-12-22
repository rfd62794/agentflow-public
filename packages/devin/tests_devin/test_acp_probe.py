"""acp_probe speaks JSON-RPC to a child; a fake ACP server stands in for devin.

The fake is written into tmp_path and launched as [sys.executable, fake.py]
through the injectable command prefix — the real devin binary never runs in
tests. FAKE_ACP_MODE=hang makes the fake never answer so the timeout path is
exercised.
"""

import json
import sys

from devin_cli_mcp import acp_probe, process

FAKE_ACP = '''
import json
import os
import sys
import time


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "version":
        print("devin 3000.11.3-fake")
        return 0
    if os.environ.get("FAKE_ACP_MODE") == "hang":
        time.sleep(300)
        return 0
    session = "fake-session-1"
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        rid = req.get("id")
        method = req.get("method")
        if rid is None:
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": False},
                "authMethods": [{"id": "devin-login",
                                 "_meta": {"sessionToken": "tok-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}}]}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": session}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": session,
                "update": {"sessionUpdate": "usage_update",
                           "_meta": {"cognition.ai/turn_stats": {"inputTokens": 10}}}}})
        elif method == "_cognition.ai/billingInformation":
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"acuUsed": 1.5, "maxAcuLimit": 250}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"stopReason": "end_turn", "usage": {"totalTokens": 42}}})
        else:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32601, "message": "method not found"}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _write_fake(tmp_path):
    path = tmp_path / "fake_acp.py"
    path.write_text(FAKE_ACP, encoding="utf-8")
    return str(path)


def _probe(fake, **kwargs):
    kwargs.setdefault("request_timeout", 5)
    kwargs.setdefault("overall_timeout", 30)
    return acp_probe.probe([sys.executable, fake], **kwargs)


def test_findings_collect_extension_keys_and_prompt_usage(tmp_path):
    doc = _probe(_write_fake(tmp_path), prompt=True)
    keys = doc["findings"]["extension_keys"]
    assert "cognition.ai/turn_stats" in keys
    assert keys["acuUsed"] == 1.5
    assert keys["maxAcuLimit"] == 250
    usage = doc["findings"]["prompt_usage"]
    assert usage["seen"] is True
    assert usage["value"]["totalTokens"] == 42


def test_method_attempts_record_both_errors_and_successes(tmp_path):
    doc = _probe(_write_fake(tmp_path))
    methods = {m["method"]: m for m in doc["findings"]["methods"]}
    failed = methods["_cognition.ai/acu"]
    assert failed["ok"] is False
    assert failed["error"]["code"] == -32601
    answered = methods["_cognition.ai/billingInformation"]
    assert answered["ok"] is True
    assert answered["result"]["acuUsed"] == 1.5


def test_without_prompt_flag_no_session_prompt_is_sent(tmp_path):
    doc = _probe(_write_fake(tmp_path), prompt=False)
    sent = [e["message"].get("method") for e in doc["transcript"]
            if e["dir"] == "send" and isinstance(e.get("message"), dict)]
    assert "session/prompt" not in sent
    assert doc["findings"]["prompt_usage"]["sent"] is False


def test_a_silent_server_times_out_and_the_child_is_terminated(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_MODE", "hang")
    doc = _probe(_write_fake(tmp_path), request_timeout=1, overall_timeout=15)
    methods = {m["method"]: m for m in doc["findings"]["methods"]}
    assert methods["initialize"]["timed_out"] is True
    assert methods["session/new"]["timed_out"] is True
    assert doc["child"]["terminated"] is True
    assert doc["child"]["exit_code"] is not None
    assert not process.pid_alive(doc["child"]["pid"])


def test_a_credential_shaped_value_is_redacted(tmp_path):
    doc = _probe(_write_fake(tmp_path), prompt=True)
    text = json.dumps(doc)
    assert "tok-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" not in text
    assert '"<redacted>"' in text
    # token *counts* are not credentials and survive redaction
    assert doc["findings"]["prompt_usage"]["value"]["totalTokens"] == 42
