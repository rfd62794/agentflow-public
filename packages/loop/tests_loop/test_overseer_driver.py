"""The overseer driver holds one `devin acp` session; a fake JSON-RPC peer stands in.

The fake is written into tmp_path and launched as [sys.executable, fake.py]
through the spawn_acp seam - the real devin binary never runs in tests
(the same pattern test_acp_probe.py uses). Every request the driver sends is
recorded to FAKE_ACP_OUT so tests can assert on prompts and session methods.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import overseer_driver

FAKE_ACP = '''
import json
import os
import sys
import time


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()


def main():
    out = os.environ.get("FAKE_ACP_OUT", "")
    if os.environ.get("FAKE_STDERR"):
        sys.stderr.write(os.environ["FAKE_STDERR"] + "\\n")
        sys.stderr.flush()

    def note(rec):
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\\n")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        rid, method = req.get("id"), req.get("method")
        note({"method": method, "params": req.get("params")})
        if rid is None:
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True}}})
        elif method == "session/new":
            if os.environ.get("FAKE_NEW_SILENT"):
                pass        # never answer - the 2026-12-09+ hang shape
            elif os.environ.get("FAKE_NEW_NOID"):
                send({"jsonrpc": "2.0", "id": rid, "result": {"modes": {}}})
            elif os.environ.get("FAKE_NEW_FAIL"):
                send({"jsonrpc": "2.0", "id": rid,
                      "error": {"code": -32000, "message": "backend exploded"}})
            else:
                send({"jsonrpc": "2.0", "id": rid,
                      "result": {"sessionId": "fake-session-new"}})
        elif method == "session/load":
            delay = float(os.environ.get("FAKE_LOAD_DELAY", "0") or 0)
            if delay:
                time.sleep(delay)
            for i in range(int(os.environ.get("FAKE_LOAD_REPLAY") or 0)):
                if i == 250:
                    send({"jsonrpc": "2.0", "method": "session/update", "params": {
                        "sessionId": "s", "update": {"sessionUpdate": "agent_stopped",
                                                    "reason": "quota_exhausted"}}})
                else:
                    send({"jsonrpc": "2.0", "method": "session/update", "params": {
                        "sessionId": "s", "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "old thought %d" % i}}}})
            if os.environ.get("FAKE_LOAD_FAIL"):
                send({"jsonrpc": "2.0", "id": rid,
                      "error": {"code": -32000, "message": "session gone"}})
            elif os.environ.get("FAKE_LOAD_ECHO_ID"):
                send({"jsonrpc": "2.0", "id": rid,
                      "result": {"sessionId": (req.get("params") or {}).get("sessionId")}})
            else:
                # ACP session/load answers {} - no sessionId; returning one
                # here is what hid the resume-counted-as-failure bug.
                send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/prompt":
            if (os.environ.get("FAKE_PROMPT_UNKNOWN_ID")
                    and (req.get("params") or {}).get("sessionId")
                    == os.environ["FAKE_PROMPT_UNKNOWN_ID"]):
                send({"jsonrpc": "2.0", "id": rid,
                      "error": {"code": -32602, "message": "Unknown session"}})
            elif (os.environ.get("FAKE_PROMPT_REFUSE_ID")
                    and (req.get("params") or {}).get("sessionId")
                    == os.environ["FAKE_PROMPT_REFUSE_ID"]):
                send({"jsonrpc": "2.0", "id": rid,
                      "error": {"code": -32603, "message": "internal hiccup"}})
            elif os.environ.get("FAKE_QUOTA"):
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": "s", "update": {"sessionUpdate": "agent_stopped",
                                                "reason": "quota_exhausted"}}})
                send({"jsonrpc": "2.0", "id": rid,
                      "error": {"code": -32011, "message": "quota_exhausted"}})
            else:
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk",
                                                "content": {"type": "text",
                                                            "text": "working..."}}}})
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        elif method == "session/set_mode":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        else:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32601, "message": "method not found"}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

_NOW = datetime(2026, 9, 26, 10, 0, 0).astimezone()


def _write_fake(tmp_path, name="fake_acp.py"):
    path = tmp_path / name
    path.write_text(FAKE_ACP, encoding="utf-8")
    return path


def _settings(tmp_path):
    return SimpleNamespace(
        state_dir=tmp_path / "state",
        name="tower-b",
        workspace=tmp_path / "ws",
        source=tmp_path / "agentflow.toml",
        protected=frozenset(),
        devin_cli="devin",
        log_file=tmp_path / "state" / "agentflow.log",
        pulse=SimpleNamespace(overseer_minutes=(15, 30), overseer_escalate_minutes=5,
                              overseer_quiet_minutes=60, overseer_quiet_threshold=3,
                              overseer_max_beats_per_day=40, overseer_max_beats_per_hour=6))


def _spawn(fake, out, **env):
    def spawn():
        e = dict(os.environ)
        e["FAKE_ACP_OUT"] = str(out)
        e.update(env)
        return subprocess.Popen([sys.executable, str(fake)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", env=e, cwd=str(out.parent),
                                creationflags=(subprocess.CREATE_NO_WINDOW
                                               if os.name == "nt" else 0))
    return spawn


def _seams(fake, out, **overrides):
    base = dict(
        spawn_acp=_spawn(fake, out, **overrides.pop("env", {})),
        signal=lambda: {"reason": "1 decision(s) waiting", "fingerprint": "fp1",
                        "actionable": [], "dead": [], "awaiting": 0, "review": []},
        devin_ok=lambda: True,
        mail_read=lambda since: [],
        last_runs=lambda: {},
        pid_alive=lambda pid, *a: False,
        log_tail=lambda path, n=400: "",
        sleep=lambda s: None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _driver(tmp_path, seams, **kwargs):
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    return overseer_driver.Driver(settings, seams=seams, control_timeout_s=10,
                                  prompt_timeout_s=15)


def _requests(out):
    try:
        return [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return []


def _prompts(out):
    return [r["params"]["prompt"][0]["text"] for r in _requests(out)
            if r.get("method") == "session/prompt"]


def _events(settings):
    path = overseer_driver.events_path(settings)
    try:
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return []


def test_session_starts_and_id_persists(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    driver = overseer_driver.Driver(settings, seams=_seams(fake, out),
                                    control_timeout_s=10, prompt_timeout_s=15)
    try:
        assert driver.step(_NOW) == "beat"
        methods = [r["method"] for r in _requests(out)]
        assert "initialize" in methods and "session/new" in methods
        assert driver.state["session_id"] == "fake-session-new"
        assert _prompts(out), "a beat prompt was sent"
        kinds = {e["kind"] for e in _events(driver.settings)}
        assert "message" in kinds          # the agent's reply text was logged
        assert any(e["worker"] == "devin-overseer" for e in _events(driver.settings))
    finally:
        driver.close()


def test_saved_session_id_resumes_via_session_load(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    overseer_driver.state_path(settings).write_text(
        json.dumps({"session_id": "saved-session-9"}), encoding="utf-8")
    driver = overseer_driver.Driver(settings, seams=_seams(fake, out),
                                    control_timeout_s=10, prompt_timeout_s=15)
    try:
        driver.step(_NOW)
        loads = [r for r in _requests(out) if r["method"] == "session/load"]
        assert loads and loads[0]["params"]["sessionId"] == "saved-session-9"
        assert driver.state["session_id"] == "saved-session-9"
        assert not any(r["method"] == "session/new" for r in _requests(out))
    finally:
        driver.close()


def test_unloadable_saved_session_falls_back_to_new(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    overseer_driver.state_path(settings).write_text(
        json.dumps({"session_id": "lost-session"}), encoding="utf-8")
    seams = _seams(fake, out, env={"FAKE_LOAD_FAIL": "1"})
    driver = overseer_driver.Driver(settings, seams=seams,
                                    control_timeout_s=10, prompt_timeout_s=15)
    try:
        driver.step(_NOW)
        methods = [r["method"] for r in _requests(out)]
        assert "session/load" in methods and "session/new" in methods
        assert driver.state["session_id"] == "fake-session-new"
    finally:
        driver.close()


def test_slow_session_load_within_load_timeout_resumes(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    overseer_driver.state_path(settings).write_text(
        json.dumps({"session_id": "saved-slow"}), encoding="utf-8")
    driver = overseer_driver.Driver(
        # the load outlasts control_timeout_s, which must still cover the fake's own
        # process start: 0.2 s did not on Windows, so the driver never got to load
        settings, seams=_seams(fake, out, env={"FAKE_LOAD_DELAY": "3"}),
        control_timeout_s=2.5, load_timeout_s=15, prompt_timeout_s=15)
    try:
        assert driver.step(_NOW) == "beat"
        methods = [r["method"] for r in _requests(out)]
        assert "session/load" in methods and "session/new" not in methods
        assert driver.state["session_id"] == "saved-slow"
        assert "load_fail_streak" not in driver.state
        log = (settings.state_dir / overseer_driver.LOG_FILE).read_text(encoding="utf-8")
        assert "session/load saved-slow succeeded in" in log
    finally:
        driver.close()


def test_session_load_timeout_increments_failures_and_alerts_with_stderr(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    overseer_driver.state_path(settings).write_text(
        json.dumps({"session_id": "stuck-load"}), encoding="utf-8")
    driver = overseer_driver.Driver(
        settings, seams=_seams(fake, out, env={
            "FAKE_LOAD_DELAY": "0.6",
            "FAKE_STDERR": "INFO session_db_call still streaming"}),
        control_timeout_s=10, load_timeout_s=0.2, prompt_timeout_s=15)
    try:
        assert driver.step(_NOW) == "beat"
        assert driver.state["session_id"] == "fake-session-new"
        load_events = [e for e in _events(settings) if e["kind"] == "load"]
        assert len(load_events) == 1
        assert load_events[0]["load_failures"] == 1
        assert load_events[0]["session_id"] == "stuck-load"
        # the fallback session/new id does not inherit the replaced id's failures
        assert "load_fail_streak" not in driver.state
        assert load_events[0]["level"] == "alert"
        assert "session/load timed out; opening fresh session" in load_events[0]["text"]
        assert "stderr: INFO session_db_call still streaming" in load_events[0]["text"]
        assert not any("could not open a session" in e["text"] for e in load_events)
    finally:
        driver.close()


def test_third_session_load_failure_evicts_the_saved_session_and_opens_new(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    overseer_driver.state_path(settings).write_text(json.dumps({
        "session_id": "stuck-evict", "load_fail_streak": 2}), encoding="utf-8")
    # load and new both fail: the 3rd failure is counted, the id is kept for now
    driver = overseer_driver.Driver(
        settings, seams=_seams(fake, out, env={"FAKE_LOAD_FAIL": "1", "FAKE_NEW_FAIL": "1"}),
        control_timeout_s=10, prompt_timeout_s=15)
    try:
        assert driver.step(_NOW) == "session-down"
        assert driver.state["load_fail_streak"] == 3
        assert driver.state["session_id"] == "stuck-evict"
        load_events = [e for e in _events(settings) if e["kind"] == "load"]
        assert len(load_events) == 1
        assert "session/load failed" in load_events[0]["text"]
        assert "could not open a session" not in load_events[0]["text"]
        assert load_events[0]["load_failures"] == 3
        assert load_events[0]["session_id"] == "stuck-evict"
        # next open: the id is evicted once, logged with the id, and never loaded again
        driver.seams.spawn_acp = _spawn(_write_fake(tmp_path), out)
        driver.state["retry_after"] = ""
        assert driver.step(_NOW + timedelta(hours=1)) == "beat"
        methods = [r["method"] for r in _requests(out)]
        assert methods.count("session/load") == 1
        assert methods.count("session/new") == 2
        assert driver.state["session_id"] == "fake-session-new"
        assert "load_fail_streak" not in driver.state
        states = [e["text"] for e in _events(settings) if e["kind"] == "state"]
        evicted = [t for t in states if "abandoned after 3 consecutive" in t]
        assert len(evicted) == 1 and "stuck-evict" in evicted[0]
        log = (settings.state_dir / overseer_driver.LOG_FILE).read_text(encoding="utf-8")
        assert "stuck-evict abandoned after 3 consecutive" in log
    finally:
        driver.close()


def test_successful_session_load_resets_the_failure_count(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    overseer_driver.state_path(settings).write_text(json.dumps({
        "session_id": "saved-ok", "load_fail_streak": 2}), encoding="utf-8")
    driver = overseer_driver.Driver(settings, seams=_seams(fake, out),
                                    control_timeout_s=10, prompt_timeout_s=15)
    try:
        assert driver.step(_NOW) == "beat"
        assert driver.state["session_id"] == "saved-ok"
        assert "load_fail_streak" not in driver.state
        assert "session/new" not in [r["method"] for r in _requests(out)]
    finally:
        driver.close()


def test_beat_cadence_dedups_the_same_fingerprint(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out))
    try:
        assert driver.step(_NOW) == "beat"
        # Past the first beat's scheduled window, the same fingerprint stays quiet.
        assert driver.step(_NOW + timedelta(minutes=31)) == "quiet"
        assert len(_prompts(out)) == 1
    finally:
        driver.close()


def test_mail_triggers_an_immediate_prompt(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    mail = [{"id": 41, "from": "robert-claude-tower", "at": "t", "text": "check the queue"}]
    driver = _driver(tmp_path, _seams(fake, out, mail_read=lambda since: mail))
    try:
        assert driver.step(_NOW) in ("mail", "beat")
        text = "\n".join(_prompts(out))
        assert "check the queue" in text
        assert driver.state["mail_since"] == 41
    finally:
        driver.close()


def test_quota_stop_backs_off_until_midnight(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out, env={"FAKE_QUOTA": "1"}))
    try:
        assert driver.step(_NOW) in ("beat", "prompt-failed", "mail")
        until = driver.state.get("quota_until")
        assert until and datetime.fromisoformat(until) > _NOW
        alerts = [e for e in _events(driver.settings)
                  if e["kind"] == "quota" and e["level"] == "alert"]
        assert len(alerts) == 1                    # one red line, not a retry storm
        assert driver.step(_NOW + timedelta(minutes=5)) == "quota-pause"
        assert len(_prompts(out)) == 1
    finally:
        driver.close()


def test_children_land_in_the_beat_prompt(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    log = tmp_path / "run.log"
    runs = {("agentflow", "Foo_Directive.md"): {
        "pid": 4242, "agent": "devin", "log": str(log),
        "proc_started": 1.0, "started": "2026-09-26T09:00:00"}}
    seams = _seams(fake, out, last_runs=lambda: runs,
                   pid_alive=lambda pid, *a: pid == 4242,
                   log_tail=lambda p, n=400: "tail line here")
    driver = _driver(tmp_path, seams)
    try:
        assert driver.step(_NOW) == "beat"
        prompt = _prompts(out)[0]
        assert "Foo_Directive.md" in prompt
        assert "alive" in prompt
        assert "tail line here" in prompt
        assert "overseer" in prompt.lower()          # the skill loop is the body
    finally:
        driver.close()


def test_a_dead_child_respawns_with_the_saved_session(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out))
    try:
        driver.step(_NOW)
        assert driver.pipe is not None
        old_pid = driver.pipe.proc.pid
        driver.pipe.proc.terminate()
        driver.pipe.proc.wait(timeout=10)
        driver.pipe.done.set()
        # Mail pending forces the next step's prompt regardless of cadence.
        driver.seams.mail_read = lambda since: [{"id": 7, "from": "x", "at": "t", "text": "hi"}]
        driver.step(_NOW + timedelta(seconds=overseer_driver.POLL_S))
        assert driver.pipe.proc.pid != old_pid
        loads = [r for r in _requests(out) if r["method"] == "session/load"]
        assert any(r["params"]["sessionId"] == "fake-session-new" for r in loads)
    finally:
        driver.close()


def _alerts(driver):
    return [e for e in _events(driver.settings) if e["kind"] == "alert"]


def _pipe_stub(tail):
    return SimpleNamespace(stderr_tail=list(tail), close=lambda: None,
                           settled_stderr_tail=lambda timeout_s: list(tail))


def test_a_session_open_failure_alerts_with_the_stderr_tail(tmp_path):
    """WP3: the alert and overseer-driver.log carry the child's stderr tail -
    the 1688 identical alerts had zero diagnostic signal."""
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(
        fake, out, env={"FAKE_NEW_FAIL": "1", "FAKE_STDERR": "session-open exploded: 502"}))
    try:
        assert driver.step(_NOW) == "session-down"
        alerts = _alerts(driver)
        assert len(alerts) == 1
        assert "could not open a session" in alerts[0]["text"]
        assert "backend exploded" in alerts[0]["text"]       # the rpc error detail
        assert "session-open exploded: 502" in alerts[0]["text"]  # the stderr tail
        assert driver.state["open_fail_streak"] == 1
        log = (driver.settings.state_dir / overseer_driver.LOG_FILE).read_text()
        assert "session-open exploded: 502" in log
    finally:
        driver.close()


def test_mid_streak_failures_stay_quiet(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out))
    try:
        driver.pipe = _pipe_stub(["first error"])
        assert driver._open_failed(_NOW, "devin acp could not open a session") is False
        driver.pipe = _pipe_stub(["second error"])
        assert driver._open_failed(_NOW, "devin acp could not open a session") is False
        alerts = _alerts(driver)
        assert len(alerts) == 1                             # the first failure only
        assert driver.state["open_fail_streak"] == 2
        retry = datetime.fromisoformat(driver.state["retry_after"])
        assert retry <= _NOW + timedelta(seconds=overseer_driver.SPAWN_BACKOFF_S)
    finally:
        driver.close()


def test_the_escalated_alert_fires_once_and_backs_off_longer(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out))
    try:
        driver.state["open_fail_streak"] = overseer_driver.OPEN_FAIL_ESCALATE - 1
        driver.state["open_fail_since"] = _NOW.isoformat()
        driver.pipe = _pipe_stub(["boom"])
        driver._open_failed(_NOW, "devin acp could not open a session")
        alerts = _alerts(driver)
        assert len(alerts) == 1                             # streak's first alert was not sent
        assert f"{overseer_driver.OPEN_FAIL_ESCALATE} consecutive failures" in alerts[0]["text"]
        assert "stderr: boom" in alerts[0]["text"]
        retry = datetime.fromisoformat(driver.state["retry_after"])
        assert retry > _NOW + timedelta(seconds=overseer_driver.SPAWN_BACKOFF_S)
        # a persistent outage keeps the long backoff and stays quiet
        driver.pipe = _pipe_stub(["boom again"])
        driver._open_failed(_NOW, "devin acp could not open a session")
        assert len(_alerts(driver)) == 1
        assert driver.state["open_fail_streak"] == overseer_driver.OPEN_FAIL_ESCALATE + 1
        retry = datetime.fromisoformat(driver.state["retry_after"])
        assert retry == _NOW + timedelta(seconds=overseer_driver.PERSISTENT_BACKOFF_S)
    finally:
        driver.close()


def test_a_session_open_timeout_names_the_dead_request(tmp_path):
    """2026-12-09+: the streak logged an empty detail because `opened` was
    None - a timeout rendered identically to an RPC error. The cause now names
    the request, the wait, and whether the child was still alive."""
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    driver = overseer_driver.Driver(settings, seams=_seams(
        fake, out, env={"FAKE_NEW_SILENT": "1"}),
        control_timeout_s=2, prompt_timeout_s=5)
    try:
        assert driver.step(_NOW) == "session-down"
        alerts = _alerts(driver)
        assert len(alerts) == 1
        assert "could not open a session" in alerts[0]["text"]
        assert "session/new got no response within 2s" in alerts[0]["text"]
        assert "child still running" in alerts[0]["text"]
        log = (settings.state_dir / overseer_driver.LOG_FILE).read_text()
        assert "session/new got no response within 2s" in log
    finally:
        driver.close()


def test_a_session_open_result_without_session_id_is_named(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    driver = overseer_driver.Driver(settings, seams=_seams(
        fake, out, env={"FAKE_NEW_NOID": "1"}),
        control_timeout_s=5, prompt_timeout_s=5)
    try:
        assert driver.step(_NOW) == "session-down"
        text = _alerts(driver)[0]["text"]
        assert "could not open a session" in text
        assert "session/new returned no sessionId" in text
        assert "modes" in text                        # the result shape
    finally:
        driver.close()


def test_session_recovery_clears_the_streak_and_marks_last_good(tmp_path):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out, env={"FAKE_NEW_FAIL": "1"}))
    try:
        assert driver.step(_NOW) == "session-down"
        assert driver.state["open_fail_streak"] == 1
        # the backend heals: the next spawn behaves and the session opens
        driver.seams.spawn_acp = _spawn(fake, out)
        driver.state["retry_after"] = ""
        assert driver.step(_NOW + timedelta(seconds=60)) == "beat"
        assert "open_fail_streak" not in driver.state
        assert "open_fail_since" not in driver.state
        assert driver.state["acp_last_good"]
        states = [e for e in _events(driver.settings) if e["kind"] == "state"]
        assert any("recovered after 1 consecutive open failure" in e["text"]
                   for e in states)
    finally:
        driver.close()


def test_level_spawns_only_when_no_driver_lives(tmp_path):
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    spawned = []
    seams = SimpleNamespace(pid_alive=lambda pid, *a: pid == 111,
                            spawn_driver=lambda: spawned.append(True)
                            or SimpleNamespace(pid=999))
    overseer_driver.lock_path(settings).write_text("111", encoding="utf-8")
    assert overseer_driver.level(settings, {}, _NOW, seams)["driver"] == "running"
    assert not spawned
    overseer_driver.lock_path(settings).write_text("222", encoding="utf-8")
    out = overseer_driver.level(settings, {}, _NOW, seams)
    assert out["driver"] == "spawned" and spawned == [True]


def test_level_spawns_via_merged_default_when_seams_lack_spawn_driver(
        tmp_path, monkeypatch):
    """Regression: the pulse's levels.default_seams() namespace has no
    spawn_driver - level() used to crash on it. The merged default supplies
    spawn_driver; same-named caller keys (pid_alive here) still win."""
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    spawned = []
    monkeypatch.setattr(overseer_driver, "spawn_driver",
                        lambda s: spawned.append(s) or SimpleNamespace(pid=999))
    # Shaped like levels.default_seams(): pid_alive, no spawn_driver.
    seams = SimpleNamespace(pid_alive=lambda pid, *a: False)
    out = overseer_driver.level(settings, {}, _NOW, seams)
    assert out["driver"] == "spawned" and out["pid"] == 999
    assert spawned == [settings]


def _acp_settings(tmp_path):
    from types import SimpleNamespace as NS
    return NS(state_dir=tmp_path, source=tmp_path / "agentflow.toml")


def test_acp_model_argv_passes_model_when_catalog_lists_it(tmp_path, monkeypatch):
    from directive_queue_mcp import config as dq_config
    monkeypatch.setattr(dq_config, "model_slugs",
                        lambda env=None: frozenset({overseer_driver.ACP_MODEL}))
    assert overseer_driver._acp_model_argv(_acp_settings(tmp_path)) ==         ["--model", overseer_driver.ACP_MODEL]


def test_acp_model_argv_omits_model_when_unknown_or_unreadable(tmp_path, monkeypatch):
    from directive_queue_mcp import config as dq_config
    st = _acp_settings(tmp_path)
    monkeypatch.setattr(dq_config, "model_slugs", lambda env=None: frozenset({"other"}))
    assert overseer_driver._acp_model_argv(st) == []
    monkeypatch.setattr(dq_config, "model_slugs", lambda env=None: None)
    assert overseer_driver._acp_model_argv(st) == []

    def boom(env=None):
        raise ValueError("bad catalog")

    monkeypatch.setattr(dq_config, "model_slugs", boom)
    assert overseer_driver._acp_model_argv(st) == []
    log = (tmp_path / overseer_driver.LOG_FILE).read_text(encoding="utf-8")
    assert "model catalog unreadable (ValueError: bad catalog)" in log


def test_mail_read_accepts_mid_only_records_in_mail_new(tmp_path):
    """mail-new.jsonl mixes int seq ids and mid-only records. The mid copy reaches
    the driver as a mid (never a fake integer id) and does not swallow the int mail."""
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    mid = "01M86SS82HFZZTFS747EZ8ZPWZ-towera"
    (settings.state_dir / "mail-new.jsonl").write_text(
        json.dumps({"to_name": overseer_driver.mail_name(settings), "id": mid,
                    "key": mid, "from": "devin", "at": "t", "text": "mid only"}) + "\n" +
        json.dumps({"to_name": overseer_driver.mail_name(settings), "id": 700001,
                    "key": "01M86SS82HFZZTFS747EZ8ZPWZ-claude",
                    "from": "claude", "at": "t", "text": "new"}) + "\n",
        encoding="utf-8")
    got = overseer_driver._mail_read(settings, 0)
    assert [m.get("id") for m in got] == [700001, None]
    assert got[-1]["mid"] == mid and got[-1]["text"] == "mid only"


def test_mail_read_logs_a_bad_hub_id_and_keeps_the_batch(tmp_path, monkeypatch):
    """One malformed hub record is loud but not batch-fatal: the good records in
    the same reply still reach the driver."""
    from directive_queue_mcp import mailbox_client
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda *a, **k: SimpleNamespace(problems=(), token_file="token",
                                                        hubs=("http://hub",)))
    monkeypatch.setattr(mailbox_client, "token", lambda path: "tok")
    monkeypatch.setattr(
        mailbox_client, "read",
        lambda hubs, tok, name, since: [
            {"id": "01M86SS82HFZZTFS747EZ8ZPWZ-towera", "from": "bad",
             "at": "t", "text": "malformed"},
            {"id": 700002, "from": "claude", "at": "t", "text": "new"},
        ])
    got = overseer_driver._mail_read(settings, 0)
    assert [m["id"] for m in got] == [700002]
    errors = [e for e in _events(settings)
              if e["kind"] == "error" and "mail probe failed" in e["text"]]
    assert len(errors) == 1 and errors[0]["level"] == "error"


def test_mail_read_salvages_good_records_from_a_partly_invalid_hub_answer(
        tmp_path, monkeypatch):
    """The real client validates a whole inbox answer before returning it. When one
    record makes that answer invalid, the driver re-reads the raw answer once, drops
    only the bad record and keeps the well-formed batch."""
    from directive_queue_mcp import mailbox_client
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda *a, **k: SimpleNamespace(problems=(), token_file="token",
                                                        hubs=("http://hub",)))
    monkeypatch.setattr(mailbox_client, "token", lambda path: "tok")

    def invalid(hubs, tok, name, since):
        raise mailbox_client.MailboxError(
            "hub answer invalid: messages.0.id: Input should be a valid integer (from http://hub)")

    def raw_request(hubs, tok, method, path, body=None):
        assert method == "GET" and body is None
        return {"messages": [
            {"id": "01M86SS82HFZZTFS747EZ8ZPWZ-towera", "from": "bad",
             "at": "t", "text": "malformed"},
            {"id": 700003, "from": "claude", "at": "t", "text": "new"},
            {"mid": "01M86SS82HFZZTFS747EZ8ZPWZ-relay", "from": "relay",
             "at": "t", "text": "mid only"},
        ]}, "http://hub"

    monkeypatch.setattr(mailbox_client, "read", invalid)
    monkeypatch.setattr(mailbox_client, "request", raw_request)
    got = overseer_driver._mail_read(settings, 0)
    assert [m.get("id") for m in got] == [700003, None]
    assert got[-1]["mid"] == "01M86SS82HFZZTFS747EZ8ZPWZ-relay"
    errors = [e for e in _events(settings)
              if e["kind"] == "error" and "mail probe failed" in e["text"]]
    assert len(errors) == 1


def test_mail_read_dedups_the_hub_and_buffer_on_id_then_mid(tmp_path, monkeypatch):
    """The same mail fetched by the hub and already buffered by mail_beat arrives
    once: int-bearing copies dedup on id, mid-only copies on mid."""
    from directive_queue_mcp import mailbox_client
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda *a, **k: SimpleNamespace(problems=(), token_file="token",
                                                        hubs=("http://hub",)))
    monkeypatch.setattr(mailbox_client, "token", lambda path: "tok")
    mid = "01M86SS82HFZZTFS747EZ8ZPWZ-relay"
    monkeypatch.setattr(
        mailbox_client, "read",
        lambda hubs, tok, name, since: [
            {"id": 700004, "from": "hub", "at": "t", "text": "hub int copy"},
            {"mid": mid, "from": "hub", "at": "t", "text": "hub mid copy"},
        ])
    (settings.state_dir / "mail-new.jsonl").write_text(
        json.dumps({"to_name": overseer_driver.mail_name(settings), "id": 700004,
                    "key": "01M86SS82HFZZTFS747EZ8ZPWZ-claude", "from": "buffer",
                    "at": "t", "text": "buffer int copy"}) + "\n" +
        json.dumps({"to_name": overseer_driver.mail_name(settings), "id": mid,
                    "key": mid, "from": "buffer", "at": "t",
                    "text": "buffer mid copy"}) + "\n",
        encoding="utf-8")
    got = overseer_driver._mail_read(settings, 0)
    assert [m["text"] for m in got] == ["hub int copy", "hub mid copy"]


def test_mail_read_logs_and_rate_limits_hub_probe_errors(tmp_path, monkeypatch):
    """A hub/read failure is visible on overseer_events.jsonl instead of being
    swallowed, but the 30s probe cannot spam the same line every time."""
    from directive_queue_mcp import mailbox_client
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda *a, **k: SimpleNamespace(problems=(), token_file="token",
                                                        hubs=("http://hub",)))
    monkeypatch.setattr(mailbox_client, "token", lambda path: "tok")

    def boom(hubs, tok, name, since):
        raise mailbox_client.MailboxError("hub exploded")

    monkeypatch.setattr(mailbox_client, "read", boom)
    assert overseer_driver._mail_read(settings, 0) == []
    assert overseer_driver._mail_read(settings, 0) == []
    errors = [e for e in _events(settings)
              if e["kind"] == "error" and "mail probe failed: hub exploded" in e["text"]]
    assert len(errors) == 1 and errors[0]["level"] == "error"


def test_mid_mail_does_not_rearrive_once_the_driver_cursor_advances(tmp_path):
    """A mid-only buffered record wakes the driver once; the persisted cursor's
    mid namespace then filters the buffered copy on later probes."""
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    mid = "01M86SS82HFZZTFS747EZ8ZPWZ-towera"
    (settings.state_dir / "mail-new.jsonl").write_text(
        json.dumps({"to_name": overseer_driver.mail_name(settings), "id": mid,
                    "key": mid, "from": "devin", "at": "t", "text": "mid only"}) + "\n",
        encoding="utf-8")
    cursors = []

    def read(since):
        cursors.append(since)
        return overseer_driver._mail_read(settings, since)

    driver = _driver(tmp_path, _seams(fake, out, mail_read=read))
    try:
        assert driver.step(_NOW) in ("mail", "beat")
        assert "mid only" in "\n".join(_prompts(out))
        assert cursors
        assert driver.state["mail_since"]["key"] == mid
        assert overseer_driver._mail_read(settings, driver._mail_cursor()) == []
        driver.save()
        saved = overseer_driver.load_state(settings)
        assert overseer_driver._mail_read(settings, saved.get("mail_since")) == []
    finally:
        driver.close()
