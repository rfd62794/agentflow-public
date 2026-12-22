"""watchdog_beat: the opt-in external heartbeat on each pulse run.

Pins the emitter contract: off unless `[watchdog_beat] enabled`, token from
env, the install's secrets_file or ~/.heartbeat_token, an ASCII slug from
install.name, a hard cap on the whole POST, scrubbed free text, and never
raises - a watchdog failure must not alter or stall the pulse.
"""

import json
import threading
import urllib.error
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from agentflow_loop import config, levels, watchdog_beat

TOKEN = "tok-123-not-a-real-secret"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No real env token, URL or ~/.heartbeat_token leaks into a test, and
    no test can reach the network."""
    monkeypatch.delenv("ALERT_FEED_TOKEN", raising=False)
    monkeypatch.delenv("WATCHDOG_URL", raising=False)
    monkeypatch.setattr(watchdog_beat, "TOKEN_FILE", tmp_path / "no-token-file")

    def no_network(*a, **k):
        raise AssertionError("unpatched urlopen")

    monkeypatch.setattr(watchdog_beat.urllib.request, "urlopen", no_network)


def _s(tmp_path, beat=None, name="tower-b", secrets_file=None):
    return SimpleNamespace(state_dir=tmp_path, name=name, watchdog_beat=beat or {},
                           secrets_file=secrets_file)


def _resp(status=200):
    return mock.MagicMock(status=status, __enter__=lambda s: s,
                          __exit__=lambda *a: False)


def _capture(monkeypatch):
    sent = []

    def fake_urlopen(req, timeout=None):
        sent.append({"url": req.full_url, "auth": req.headers.get("Authorization"),
                     "body": json.loads(req.data.decode("utf-8")), "timeout": timeout})
        return _resp(200)

    monkeypatch.setattr(watchdog_beat.urllib.request, "urlopen", fake_urlopen)
    return sent


def test_disabled_by_default_never_posts(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    sent = _capture(monkeypatch)
    logs = []
    assert watchdog_beat.emit(_s(tmp_path), log_fn=logs.append) is False
    assert watchdog_beat.emit(_s(tmp_path, {"enabled": False}), log_fn=logs.append) is False
    # the independent watchdog's [watchdog] table never turns the beat on
    st_ = _s(tmp_path)
    st_.watchdog = {"enabled": True}
    assert watchdog_beat.emit(st_, log_fn=logs.append) is False
    assert sent == [] and logs == []


def test_enabled_without_token_logs_once_and_never_posts(tmp_path, monkeypatch):
    sent = _capture(monkeypatch)
    logs = []
    assert watchdog_beat.emit(_s(tmp_path, {"enabled": True}), log_fn=logs.append) is False
    assert sent == []
    assert len(logs) == 1 and logs[0].startswith("watchdog beat skipped: no token")


def test_enabled_posts_contract_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    sent = _capture(monkeypatch)
    ok = watchdog_beat.emit(
        _s(tmp_path, {"enabled": True}),
        status="degraded", detail="pulse ran 3 level(s), 1 hard stop(s)",
        metrics={"levels_ran": 3, "level_errors": 0, "hard_stops": 1},
        log_fn=lambda m: None)
    assert ok is True and len(sent) == 1
    got = sent[0]
    assert got["url"] == f"{watchdog_beat.DEFAULT_URL}/v1/heartbeat"
    assert got["auth"] == f"Bearer {TOKEN}"
    assert got["timeout"] == watchdog_beat.TIMEOUT_S
    body = got["body"]
    assert body["service"] == "agentflow-tower-b"
    assert body["status"] == "degraded"
    assert body["detail"] == "pulse ran 3 level(s), 1 hard stop(s)"
    assert body["metrics"]["levels_ran"] == 3
    assert body["extra"]["install"] == "tower-b"
    assert "T" in body["at"] and body["at"].endswith("+00:00")
    assert TOKEN not in json.dumps(body)            # the token rides the header only


def test_token_from_secrets_file_under_token_key(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("OTHER=x\nALERT_FEED_TOKEN=from-secrets\nWD_ALT=alt-key\n",
                       encoding="utf-8")
    sent = _capture(monkeypatch)
    assert watchdog_beat.emit(_s(tmp_path, {"enabled": True}, secrets_file=secrets),
                              log_fn=lambda m: None) is True
    assert sent[-1]["auth"] == "Bearer from-secrets"
    assert watchdog_beat.emit(
        _s(tmp_path, {"enabled": True, "token_key": "WD_ALT"}, secrets_file=secrets),
        log_fn=lambda m: None) is True
    assert sent[-1]["auth"] == "Bearer alt-key"
    # env wins over the secrets file
    monkeypatch.setenv("ALERT_FEED_TOKEN", "from-env")
    watchdog_beat.emit(_s(tmp_path, {"enabled": True}, secrets_file=secrets),
                       log_fn=lambda m: None)
    assert sent[-1]["auth"] == "Bearer from-env"


def test_token_file_fallback_and_url_override(tmp_path, monkeypatch):
    tok = tmp_path / ".heartbeat_token"
    tok.write_text("file-tok\n", encoding="utf-8")
    monkeypatch.setattr(watchdog_beat, "TOKEN_FILE", tok)
    sent = _capture(monkeypatch)
    cfg = {"enabled": True, "url": "http://127.0.0.1:9/"}
    assert watchdog_beat.emit(_s(tmp_path, cfg), log_fn=lambda m: None) is True
    assert sent[-1]["url"] == "http://127.0.0.1:9/v1/heartbeat"
    assert sent[-1]["auth"] == "Bearer file-tok"


def test_url_env_is_watchdog_url_and_config_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    monkeypatch.setenv("WATCHDOG_URL", "http://env-host:1")
    sent = _capture(monkeypatch)
    watchdog_beat.emit(_s(tmp_path, {"enabled": True}), log_fn=lambda m: None)
    assert sent[-1]["url"] == "http://env-host:1/v1/heartbeat"
    watchdog_beat.emit(_s(tmp_path, {"enabled": True, "url": "http://cfg:2"}),
                       log_fn=lambda m: None)
    assert sent[-1]["url"] == "http://cfg:2/v1/heartbeat"


def test_slug_is_ascii_and_honors_override(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    sent = _capture(monkeypatch)
    for name, want in (("Personal Laptop!", "agentflow-personal-laptop"),
                       ("Büro-Tower", "agentflow-b-ro-tower"),
                       ("ñññ", "agentflow")):
        watchdog_beat.emit(_s(tmp_path, {"enabled": True}, name=name), log_fn=lambda m: None)
        assert sent[-1]["body"]["service"] == want
        assert sent[-1]["body"]["service"].isascii()
    watchdog_beat.emit(_s(tmp_path, {"enabled": True, "service": "agentflow-custom"}, name="x"),
                       log_fn=lambda m: None)
    assert sent[-1]["body"]["service"] == "agentflow-custom"


def test_detail_and_extra_are_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    sent = _capture(monkeypatch)
    leak = "ghp_" + "A" * 36
    watchdog_beat.emit(_s(tmp_path, {"enabled": True}),
                       detail=f"pulse ran 1 level(s) {leak}",
                       extra={"note": f"token={leak}", "n": 3},
                       log_fn=lambda m: None)
    body = json.dumps(sent[-1]["body"])
    assert leak not in body
    assert sent[-1]["body"]["extra"]["n"] == 3
    assert sent[-1]["body"]["detail"].startswith("pulse ran 1 level(s)")


def test_failures_are_swallowed_and_logged_class_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)

    def boom(req, timeout=None):
        raise urllib.error.URLError(f"connection refused {TOKEN}")

    monkeypatch.setattr(watchdog_beat.urllib.request, "urlopen", boom)
    logs = []
    assert watchdog_beat.emit(_s(tmp_path, {"enabled": True}), log_fn=logs.append) is False
    assert logs == ["watchdog beat skipped: URLError"]
    # a non-2xx status is a failed beat, not an exception
    monkeypatch.setattr(watchdog_beat.urllib.request, "urlopen", lambda *a, **k: _resp(503))
    assert watchdog_beat.emit(_s(tmp_path, {"enabled": True}), log_fn=lambda m: None) is False
    # a log_fn that itself raises still never escapes
    monkeypatch.setattr(watchdog_beat.urllib.request, "urlopen", boom)

    def bad_log(m):
        raise RuntimeError("log down")

    assert watchdog_beat.emit(_s(tmp_path, {"enabled": True}), log_fn=bad_log) is False


def test_a_hung_post_is_abandoned_at_the_cap(tmp_path, monkeypatch):
    """The whole POST - DNS included - sits under hard_stop's cap: a worker
    that never finishes is abandoned, the pulse is not held."""
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    release = threading.Event()

    def hang(req, timeout=None):
        release.wait(10)
        return _resp(200)

    monkeypatch.setattr(watchdog_beat.urllib.request, "urlopen", hang)
    waits = []

    class NeverDone:
        def __init__(self, target):
            self._t = threading.Thread(target=target, daemon=True)
            self._t.start()

        def wait(self, timeout_s):
            waits.append(timeout_s)
            return False

    logs = []
    try:
        ok = watchdog_beat.emit(_s(tmp_path, {"enabled": True, "timeout_s": 2}),
                                log_fn=logs.append, spawn=NeverDone)
    finally:
        release.set()
    assert ok is False
    assert waits == [2.0]                                # one wait, no grace wait after
    assert logs == ["watchdog beat skipped: over its 2s cap - abandoned"]


@pytest.mark.parametrize("raw,want", [(None, 5.0), (0, 5.0), (0.01, 0.5),
                                      (3, 3.0), (999, 30.0), ("junk", 5.0)])
def test_timeout_is_clamped(raw, want):
    cfg = {} if raw is None else {"timeout_s": raw}
    assert watchdog_beat._timeout_s(cfg) == want


def _levels_settings(tmp_path, beat):
    sd = tmp_path / "state"
    return SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd,
        log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
        protected=frozenset(), pulse=config.Pulse(levels=()),
        board_file=None, name="tower-b", watchdog_beat=beat)


def _seams():
    return SimpleNamespace(
        task_state=lambda name: "Running", start_task=lambda name: True,
        port_open=lambda port: True, spawn_tick=lambda: None,
        deps=lambda settings: None, notifier=lambda settings: None,
        enough_ram=lambda settings: (True, ""),
        snapshot=lambda settings, now: None,
        watch=lambda settings, notifier: {},
        devin=lambda exe, *a: (0, ""), ps=lambda command: (0, ""),
        last_runs=dict, pid_alive=lambda pid: False)


def test_levels_run_emits_once_after_levels(tmp_path, monkeypatch):
    """The pulse's one emit point: a completed levels.run calls emit exactly
    once with the pulse's facts."""
    calls = []
    monkeypatch.setattr(levels.watchdog_beat, "emit",
                        lambda settings, **kw: calls.append(kw) or True)
    out = levels.run(_levels_settings(tmp_path, {"enabled": True}), datetime.now(),
                     seams=_seams())
    assert out["ran"] == []
    assert len(calls) == 1
    assert calls[0]["status"] == "ok"
    assert calls[0]["metrics"] == {"levels_ran": 0, "level_errors": 0, "hard_stops": 0}


def test_levels_run_survives_a_raising_emit(tmp_path, monkeypatch):
    def boom(settings, **kw):
        raise RuntimeError("beat bug")

    monkeypatch.setattr(levels.watchdog_beat, "emit", boom)
    out = levels.run(_levels_settings(tmp_path, {"enabled": True}), datetime.now(),
                     seams=_seams())
    assert out["ran"] == []


def test_levels_run_default_off_posts_nothing(tmp_path, monkeypatch):
    """Unconfigured: the real emit runs and opens no connection."""
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    sent = _capture(monkeypatch)
    out = levels.run(_levels_settings(tmp_path, {}), datetime.now(), seams=_seams())
    assert out["ran"] == [] and sent == []


def test_levels_run_enabled_posts_one_real_beat(tmp_path, monkeypatch):
    """End to end through levels.run and the real emit: one POST, contract body."""
    monkeypatch.setenv("ALERT_FEED_TOKEN", TOKEN)
    sent = _capture(monkeypatch)
    levels.run(_levels_settings(tmp_path, {"enabled": True}), datetime.now(), seams=_seams())
    assert len(sent) == 1
    assert sent[0]["body"]["service"] == "agentflow-tower-b"
    assert sent[0]["body"]["status"] == "ok"
    assert sent[0]["body"]["detail"] == "pulse ran 0 level(s)"
