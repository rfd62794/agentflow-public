import json
import logging
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_free.opencode_usage import UsageReading, Window
from agentflow_loop import opencode_doctor

KEY_VAR = "OPENCODE_API_KEY"
RESET = datetime(2026, 12, 2, 7, 35, 24, 829000, tzinfo=timezone.utc)


def st(tmp_path, secrets_file=None):
    return SimpleNamespace(secrets_file=secrets_file, state_dir=tmp_path)


@pytest.fixture(autouse=True)
def no_real_key(monkeypatch):
    monkeypatch.delenv(KEY_VAR, raising=False)


def usage(rolling=12.0, weekly=3.0, monthly=8.0):
    return UsageReading(windows={
        "rolling": Window("ok", rolling, RESET),
        "weekly": Window("ok", weekly, RESET),
        "monthly": Window("ok", monthly, RESET),
    })


def unknown_usage():
    return UsageReading(windows={
        "rolling": Window("unknown", None, None),
        "weekly": Window("ok", 3.0, RESET),
        "monthly": Window("ok", 8.0, RESET),
    })


def test_no_key_configured_is_an_informational_row_and_never_reads(tmp_path):
    calls = []

    def read(settings):
        calls.append(settings)
        return usage()

    assert opencode_doctor.checks(st(tmp_path), read=read) == [
        (True, "opencode go usage: not configured (no OPENCODE_API_KEY)")]
    assert calls == []


def test_a_known_reading_is_one_row_with_the_rolling_reset(tmp_path, monkeypatch, caplog):
    secret = "oc-doctor-row-test-key"
    monkeypatch.setenv(KEY_VAR, secret)
    caplog.set_level(logging.INFO)

    def read(settings):
        return usage()

    rows = opencode_doctor.checks(st(tmp_path), read=read)
    assert rows == [(True, "opencode go usage: rolling 12% "
                          "(resets 2026-12-02T07:35Z), weekly 3%, monthly 8%")]
    assert secret not in rows[0][1]
    assert secret not in caplog.text


def test_any_unknown_window_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "oc-doctor-row-test-key")

    def read(settings):
        return unknown_usage()

    assert opencode_doctor.checks(st(tmp_path), read=read) == [
        (False, "opencode go usage: unknown (fetch failed or unrecognised status) - "
                "treated as no headroom")]


def test_a_secrets_file_key_configures_the_row(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-key\n", encoding="utf-8")

    def read(settings):
        return usage()

    rows = opencode_doctor.checks(st(tmp_path, secrets), read=read)
    assert rows[0][0] is True
    assert rows[0][1].startswith("opencode go usage: rolling 12%")
    assert "file-key" not in rows[0][1]


def test_the_default_read_uses_the_secrets_file_key_through_the_fetch_seam(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secret = "oc-production-wiring-test-key"
    secrets.write_text(f"{KEY_VAR}={secret}\n", encoding="utf-8")
    payload = {"usage": {
        "rolling": {"status": "ok", "percent": 12, "resetsAt": "2026-12-02T07:35:24.829Z"},
        "weekly": {"status": "ok", "percent": 3, "resetsAt": "2026-12-07T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 8, "resetsAt": "2027-01-02T02:32:41.000Z"},
    }}
    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(payload).encode("utf-8")

    def opener(req, timeout=None):
        seen["authorization"] = req.get_header("Authorization")
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", opener)
    rows = opencode_doctor.checks(st(tmp_path, secrets))
    assert rows == [(True, "opencode go usage: rolling 12% "
                          "(resets 2026-12-02T07:35Z), weekly 3%, monthly 8%")]
    assert seen["authorization"] == f"Bearer {secret}"
    assert secret not in rows[0][1]
