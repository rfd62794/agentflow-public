"""session/load handling in the overseer driver (fake ACP peer, no real devin).

The real ACP load reply names no session. The driver used to treat that as a
failed open, so it never resumed a saved session; these pin the corrected
behaviour and the bounded fallback for a session that is dead.
"""

import json

from datetime import timedelta

import pytest

from agentflow_loop import overseer_driver
from tests_loop.test_overseer_driver import (
    _NOW, _events, _requests, _seams, _settings, _spawn, _write_fake,
)


def _saved(driver_dir_settings, sid):
    overseer_driver.state_path(driver_dir_settings).write_text(
        json.dumps({"session_id": sid}), encoding="utf-8")


def _make(tmp_path, saved, **env):
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    settings = _settings(tmp_path)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    if saved:
        _saved(settings, saved)
    driver = overseer_driver.Driver(settings, seams=_seams(fake, out, env=env),
                                    control_timeout_s=10, prompt_timeout_s=15)
    return driver, out


def _methods(out):
    return [r["method"] for r in _requests(out)]


def _states(driver):
    return [e["text"] for e in _events(driver.settings) if e["kind"] == "state"]


def test_load_ok_without_session_id_resumes_and_keeps_the_saved_id(tmp_path):
    driver, out = _make(tmp_path, "saved-1")
    try:
        assert driver.step(_NOW) == "beat"
        assert "session/load" in _methods(out) and "session/new" not in _methods(out)
        assert driver.state["session_id"] == "saved-1"
        assert any("saved-1 resumed" in t for t in _states(driver))
        assert not any("saved-1 new" in t for t in _states(driver))
        prompts = [r for r in _requests(out) if r["method"] == "session/prompt"]
        assert prompts and prompts[0]["params"]["sessionId"] == "saved-1"
    finally:
        driver.close()


def test_the_load_reply_shape_is_logged_as_key_names_only(tmp_path):
    driver, out = _make(tmp_path, "saved-1")
    try:
        driver.step(_NOW)
        log = (driver.settings.state_dir / overseer_driver.LOG_FILE).read_text()
        shape = [l for l in log.splitlines() if "session/load reply shape" in l]
        assert len(shape) == 1
        assert "result_keys=[]" in shape[0] and "error=no" in shape[0]
        assert "saved-1" not in shape[0]
    finally:
        driver.close()


def test_load_ok_with_session_id_uses_the_reply_id(tmp_path):
    driver, out = _make(tmp_path, "saved-2", FAKE_LOAD_ECHO_ID="1")
    try:
        assert driver.step(_NOW) == "beat"
        assert driver.state["session_id"] == "saved-2"
        assert any("saved-2 resumed" in t for t in _states(driver))
        assert "session/new" not in _methods(out)
    finally:
        driver.close()


def test_load_error_then_session_new_ok(tmp_path):
    driver, out = _make(tmp_path, "lost-1", FAKE_LOAD_FAIL="1")
    try:
        assert driver.step(_NOW) == "beat"
        methods = _methods(out)
        assert methods.index("session/load") < methods.index("session/new")
        assert driver.state["session_id"] == "fake-session-new"
        assert any("fake-session-new new (previous session lost)" in t
                   for t in _states(driver))
        assert "load_fail_streak" not in driver.state
    finally:
        driver.close()


def test_load_ok_but_first_prompt_unknown_session_opens_one_fresh_new(tmp_path):
    driver, out = _make(tmp_path, "dead-1", FAKE_PROMPT_UNKNOWN_ID="dead-1")
    try:
        assert driver.step(_NOW) == "beat"
        reqs = _requests(out)
        methods = [r["method"] for r in reqs]
        assert methods.count("session/load") == 1
        assert methods.count("session/new") == 1                  # one retry, no loop
        prompts = [r["params"]["sessionId"] for r in reqs if r["method"] == "session/prompt"]
        assert prompts == ["dead-1", "fake-session-new"]
        assert driver.state["session_id"] == "fake-session-new"
        assert any("abandoned" in t and "unknown session" in t for t in _states(driver))
    finally:
        driver.close()


def test_unknown_session_after_a_fresh_new_is_not_retried(tmp_path):
    driver, out = _make(tmp_path, "", FAKE_PROMPT_UNKNOWN_ID="fake-session-new")
    try:
        assert driver.step(_NOW) == "prompt-failed"
        assert _methods(out).count("session/new") == 1
        assert _methods(out).count("session/prompt") == 1
    finally:
        driver.close()


def test_three_consecutive_load_failures_abandon_the_saved_id(tmp_path):
    # load and new both fail: nothing opens, so the saved id would be kept forever
    driver, out = _make(tmp_path, "stuck-1", FAKE_LOAD_FAIL="1", FAKE_NEW_FAIL="1")
    try:
        now = _NOW
        for attempt in range(1, 4):
            assert driver.step(now) == "session-down"
            assert driver.state["load_fail_streak"] == attempt
            assert driver.state["session_id"] == "stuck-1"
            now += timedelta(hours=1)
            driver.state["retry_after"] = ""
        assert not any("abandoned" in t for t in _states(driver))
        # the backend heals: the next attempt drops the id and opens session/new
        driver.seams.spawn_acp = _spawn(_write_fake(tmp_path), out)
        loads_before = _methods(out).count("session/load")
        assert driver.step(now) == "beat"
        assert _methods(out).count("session/load") == loads_before   # no 4th load
        assert driver.state["session_id"] == "fake-session-new"
        assert "load_fail_streak" not in driver.state
        driver.save()
        persisted = json.loads(overseer_driver.state_path(driver.settings)
                               .read_text(encoding="utf-8"))
        assert persisted["session_id"] == "fake-session-new"
        abandoned = [t for t in _states(driver) if "abandoned" in t]
        assert len(abandoned) == 1 and "3 consecutive" in abandoned[0]
    finally:
        driver.close()


def test_load_replay_is_not_logged_and_cannot_mark_quota(tmp_path):
    driver, out = _make(tmp_path, "saved-1", FAKE_LOAD_REPLAY="500")
    try:
        assert driver.step(_NOW) == "beat"
        events = _events(driver.settings)
        # 499 thought chunks + one replayed quota agent_stopped: none are events
        assert not [e for e in events if e["kind"] in ("event", "stopped", "quota")]
        assert not any("old thought" in e["text"] for e in events)
        assert not driver.state.get("quota_until")
        assert any(t == "load replayed 500 updates" for t in _states(driver))
        assert driver.state["session_id"] == "saved-1"
        assert not driver._loading
        assert any("saved-1 resumed" in t for t in _states(driver))
    finally:
        driver.close()


def test_live_updates_after_the_load_are_still_logged(tmp_path):
    driver, out = _make(tmp_path, "saved-1", FAKE_LOAD_REPLAY="5")
    try:
        driver.step(_NOW)
        assert any(e["kind"] == "message" for e in _events(driver.settings))
    finally:
        driver.close()


def test_load_has_its_own_longer_timeout():
    assert overseer_driver.LOAD_TIMEOUT_S > overseer_driver.CONTROL_TIMEOUT_S


def test_unmatched_first_prompt_failures_after_load_abandon_the_saved_id(tmp_path):
    driver, out = _make(tmp_path, "bad-1", FAKE_PROMPT_REFUSE_ID="bad-1")
    try:
        now = _NOW
        for attempt in range(1, 4):
            assert driver.step(now) == "prompt-failed"
            assert driver.state["load_fail_streak"] == attempt
            assert driver.state["session_id"] == "bad-1"
            now += timedelta(hours=1)
            driver.state["retry_after"] = ""
        assert driver.step(now) == "beat"
        assert _methods(out).count("session/load") == 3         # no 4th load
        assert driver.state["session_id"] == "fake-session-new"
        assert "load_fail_streak" not in driver.state
        assert len([t for t in _states(driver) if "abandoned" in t]) == 1
    finally:
        driver.close()


def test_a_successful_prompt_resets_the_load_fail_streak(tmp_path):
    driver, out = _make(tmp_path, "ok-1")
    try:
        driver.state["load_fail_streak"] = 2
        assert driver.step(_NOW) == "beat"
        assert "load_fail_streak" not in driver.state
        persisted = json.loads(overseer_driver.state_path(driver.settings)
                               .read_text(encoding="utf-8"))
        assert "load_fail_streak" not in persisted
    finally:
        driver.close()


@pytest.mark.parametrize("text", [
    "Session abc123 not found", "Unknown session", "unknown sessionId x",
    "no such session", 'session "abc-1" expired', "Invalid session",
    "session abc does not exist", "session_not_found", "Session not found",
])
def test_unknown_session_text_matches(text):
    assert overseer_driver._unknown_session({"code": -32602, "message": text})


@pytest.mark.parametrize("text", [
    "session cookie set", "internal hiccup", "session started ok",
    "the session was saved; file not found",
])
def test_unrelated_session_text_does_not_match(text):
    assert not overseer_driver._unknown_session({"message": text})
    assert not overseer_driver._unknown_session(None)


def test_abandon_writes_state_now_and_keeps_a_concurrent_writers_fields(tmp_path):
    driver, out = _make(tmp_path, "stuck-1", FAKE_PROMPT_UNKNOWN_ID="stuck-1")
    try:
        path = overseer_driver.state_path(driver.settings)
        # another writer adds a field after the driver loaded its state
        data = json.loads(path.read_text(encoding="utf-8"))
        data["other_writer"] = "kept"
        path.write_text(json.dumps(data), encoding="utf-8")
        assert driver.step(_NOW) == "beat"
        # no driver.save() call: the abandon itself was written immediately
        persisted = json.loads(path.read_text(encoding="utf-8"))
        assert persisted["session_id"] == ""   # the abandon, written at once
        assert persisted["other_writer"] == "kept"
        assert not list(path.parent.glob(".*.tmp"))
    finally:
        driver.close()
