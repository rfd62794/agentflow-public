import json
import logging
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_free.opencode_usage import fetch_usage, parse_usage, read_usage

KEY_VAR = "OPENCODE_API_KEY"
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

FIXTURE = {
    "usage": {
        "rolling": {"status": "ok", "percent": 0,
                    "resetsAt": "2026-12-02T07:35:24.829Z"},
        "weekly": {"status": "ok", "percent": 0,
                   "resetsAt": "2026-12-07T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 0,
                    "resetsAt": "2027-01-02T02:32:41.000Z"},
    }
}


def fixture_copy():
    return json.loads(json.dumps(FIXTURE))


def st(tmp_path, secrets_file=None):
    return SimpleNamespace(secrets_file=secrets_file, state_dir=tmp_path)


@pytest.fixture(autouse=True)
def no_real_key(monkeypatch):
    monkeypatch.delenv(KEY_VAR, raising=False)


def unknowns(reading):
    return [name for name, window in reading.windows.items() if window.status == "unknown"]


def test_the_pasted_fixture_parses_to_three_known_windows():
    reading = parse_usage(FIXTURE)
    assert list(reading.windows) == ["rolling", "weekly", "monthly"]
    assert [w.status for w in reading.windows.values()] == ["ok", "ok", "ok"]
    assert [w.percent for w in reading.windows.values()] == [0.0, 0.0, 0.0]
    assert reading.windows["rolling"].resets_at == datetime(
        2026, 12, 2, 7, 35, 24, 829000, tzinfo=timezone.utc)
    assert reading.windows["weekly"].resets_at == datetime(
        2026, 12, 7, 0, 0, tzinfo=timezone.utc)
    assert reading.windows["monthly"].resets_at == datetime(
        2027, 1, 2, 2, 32, 41, tzinfo=timezone.utc)
    assert reading.worst_percent() == 0.0
    assert reading.has_headroom(80) is True


def changed_window(field, value):
    payload = fixture_copy()
    payload["usage"]["rolling"][field] = value
    return payload


@pytest.mark.parametrize("payload", [
    changed_window("status", "exhausted"),
    changed_window("percent", "12"),
    changed_window("percent", True),
    changed_window("percent", 101),
    changed_window("resetsAt", "2026-12-02 07:35:24"),
], ids=["bad-status", "string-percent", "bool-percent", "percent-101", "bad-reset"])
def test_a_malformed_window_fails_closed_without_poisoning_the_other_windows(payload):
    reading = parse_usage(payload)
    assert unknowns(reading) == ["rolling"]
    assert reading.windows["rolling"].percent is None
    assert reading.windows["rolling"].resets_at is None
    assert reading.windows["weekly"].status == "ok"
    assert reading.windows["monthly"].status == "ok"
    assert reading.worst_percent() is None
    assert reading.has_headroom(80) is False


def test_a_missing_window_is_unknown_and_blocks_headroom():
    payload = fixture_copy()
    del payload["usage"]["weekly"]
    reading = parse_usage(payload)
    assert unknowns(reading) == ["weekly"]
    assert reading.worst_percent() is None
    assert reading.has_headroom(80) is False


@pytest.mark.parametrize("payload", [[], None, {}, {"usage": []}], ids=["list", "none", "empty", "usage-not-dict"])
def test_a_payload_without_a_usage_dict_is_three_unknown_windows(payload):
    reading = parse_usage(payload)
    assert unknowns(reading) == ["rolling", "weekly", "monthly"]
    assert reading.worst_percent() is None
    assert reading.has_headroom(80) is False


def test_known_windows_use_the_worst_percent_and_strict_headroom():
    payload = fixture_copy()
    payload["usage"]["rolling"]["percent"] = 12
    payload["usage"]["weekly"]["percent"] = 3
    payload["usage"]["monthly"]["percent"] = 8
    reading = parse_usage(payload)
    assert reading.worst_percent() == 12.0
    assert reading.has_headroom(80) is True
    assert reading.has_headroom(12) is False


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_fetch_usage_sends_the_bearer_key_and_agent_header_once():
    secret = "oc-fetch-test-key"
    seen = {}

    def opener(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["authorization"] = req.get_header("Authorization")
        seen["user_agent"] = req.get_header("User-agent")
        seen["timeout"] = timeout
        return FakeResponse(FIXTURE)

    assert fetch_usage(secret, opener=opener, timeout=3) == FIXTURE
    assert seen == {
        "url": "https://opencode.ai/inference/go/v1/usage",
        "method": "GET",
        "authorization": f"Bearer {secret}",
        "user_agent": "agentflow-opencode/1",
        "timeout": 3,
    }


@pytest.mark.parametrize("response", [
    FakeResponse(FIXTURE, status=429),
    FakeResponse([]),
], ids=["non-200", "not-an-object"])
def test_fetch_usage_refuses_a_bad_response(response):
    assert fetch_usage("oc-fetch-test-key", opener=lambda req, timeout=None: response) is None


def test_fetch_usage_folds_network_and_json_errors_to_none():
    def down(req, timeout=None):
        raise urllib.error.URLError("down")

    assert fetch_usage("oc-fetch-test-key", opener=down) is None

    class BadJson(FakeResponse):
        def read(self):
            return b"not json"

    assert fetch_usage("oc-fetch-test-key", opener=lambda req, timeout=None: BadJson({})) is None


def file_reader(path, names):
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() in names and value.strip():
            return value.strip()
    return None


def counting_fetch(calls, payload=None):
    def fetch(key):
        calls.append(key)
        return fixture_copy() if payload is None else payload
    return fetch


def test_a_key_only_in_the_secrets_file_is_found(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-key\n", encoding="utf-8")
    calls = []
    reading = read_usage(st(tmp_path, secrets), fetch=counting_fetch(calls),
                         now=T0, read_secret=file_reader)
    assert calls == ["file-key"]
    assert reading.worst_percent() == 0.0


def test_the_environment_key_wins_over_the_secrets_file(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-key\n", encoding="utf-8")
    monkeypatch.setenv(KEY_VAR, "env-key")
    calls = []
    read_usage(st(tmp_path, secrets), fetch=counting_fetch(calls),
               now=T0, read_secret=file_reader)
    assert calls == ["env-key"]


def test_no_key_means_no_fetch_and_an_unknown_reading(tmp_path):
    calls = []
    reading = read_usage(st(tmp_path), fetch=counting_fetch(calls), now=T0)
    assert calls == []
    assert unknowns(reading) == ["rolling", "weekly", "monthly"]


def test_a_fresh_cache_is_returned_without_a_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "cache-key")
    calls = []
    fetch = counting_fetch(calls)
    first = read_usage(st(tmp_path), fetch=fetch, now=T0)
    second = read_usage(st(tmp_path), fetch=fetch, now=T0 + timedelta(seconds=59))
    assert calls == ["cache-key"]
    assert second == first


def test_a_stale_cache_triggers_exactly_one_refetch(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "cache-key")
    calls = []
    fetch = counting_fetch(calls)
    read_usage(st(tmp_path), fetch=fetch, now=T0)
    read_usage(st(tmp_path), fetch=fetch, now=T0 + timedelta(seconds=61))
    assert calls == ["cache-key", "cache-key"]


def test_an_unreadable_cache_triggers_one_refetch(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "cache-key")
    folder = tmp_path / "opencode"
    folder.mkdir()
    (folder / "usage.json").write_text("not json", encoding="utf-8")
    calls = []
    read_usage(st(tmp_path), fetch=counting_fetch(calls), now=T0)
    assert calls == ["cache-key"]


def test_a_failed_fetch_returns_unknown_and_keeps_the_good_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "cache-key")
    calls = []
    read_usage(st(tmp_path), fetch=counting_fetch(calls), now=T0)
    cache = tmp_path / "opencode" / "usage.json"
    before = cache.read_text(encoding="utf-8")

    def failed(key):
        calls.append(key)
        return None

    reading = read_usage(st(tmp_path), fetch=failed, now=T0 + timedelta(seconds=61))
    assert unknowns(reading) == ["rolling", "weekly", "monthly"]
    assert calls == ["cache-key", "cache-key"]
    assert cache.read_text(encoding="utf-8") == before


def test_the_key_reaches_no_cache_file_or_log_output(tmp_path, monkeypatch, caplog):
    secret = "oc-never-written-test-key"
    monkeypatch.setenv(KEY_VAR, secret)
    caplog.set_level(logging.INFO)
    read_usage(st(tmp_path), fetch=counting_fetch([]), now=T0)
    cache = tmp_path / "opencode" / "usage.json"
    assert secret not in cache.read_text(encoding="utf-8")
    assert secret not in caplog.text


def test_fetch_usage_key_is_not_copied_onto_a_redirected_request():
    import urllib.request
    secret = "oc-redirect-test-key"
    seen = {}

    def opener(req, timeout=None):
        seen["request"] = req
        return FakeResponse(FIXTURE)

    assert fetch_usage(secret, opener=opener) == FIXTURE
    request = seen["request"]
    # still sent to the intended host...
    assert request.get_header("Authorization") == f"Bearer {secret}"
    # ...but urllib's redirect handler builds the follow-up from .headers only
    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
        request, None, 302, "Found", {}, "http://other.example/steal")
    assert redirected is not None
    assert redirected.get_header("Authorization") is None
    assert secret not in repr(redirected.header_items())


def test_env_key_with_trailing_whitespace_is_stripped(monkeypatch):
    from agentflow_free import opencode_usage

    monkeypatch.setenv(opencode_usage.KEY_VAR, "  oc-key-with-newline\t ")
    assert opencode_usage._key(object()) == "oc-key-with-newline"
