"""Doctor rows for splitting OpenRouter's account-level free pool and watching the key."""

import logging
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_free import usage
from agentflow_loop import doctor, free_pool_doctor

KEY_VAR = "OPENROUTER_API_KEY"
SECRET = "or-doctor-test-key-that-must-not-leak"


@pytest.fixture(autouse=True)
def no_real_openrouter_key(monkeypatch):
    monkeypatch.delenv(KEY_VAR, raising=False)


def st(tmp_path, free=None, secrets_file=None):
    return SimpleNamespace(free=free if free is not None else {},
                           state_dir=tmp_path / "state", secrets_file=secrets_file)


def measured(**over):
    cfg = {"requests_per_day": 1000, "installs": 2, "headroom_percent": 1}
    cfg.update(over)
    return {"pool": cfg}


def doc(total_usage=0.6, total_credits=10):
    return {
        "key": {"is_free_tier": False, "limit": None, "limit_remaining": None},
        "credits": {"total_credits": total_credits, "total_usage": total_usage},
    }


def probe_returning(calls, document=None):
    def probe(key):
        calls.append(key)
        return doc() if document is None else document
    return probe


def call_row(provider="openrouter"):
    return {"ts": datetime.now().isoformat(timespec="seconds"), "provider": provider,
            "model": "m", "kind": "ask", "tokens_in": 0, "tokens_out": 0, "ok": True}


def test_no_pool_table_and_no_key_has_no_rows(tmp_path):
    def probe(key):
        raise AssertionError("probe ran without a key or pool")

    assert free_pool_doctor.checks(st(tmp_path), probe=probe) == []


def test_the_cap_row_formats_the_measured_two_install_split(tmp_path):
    assert free_pool_doctor.checks(st(tmp_path, measured())) == [
        (True, "free pool: openrouter 495/day for this install "
               "(pool 1000, 2 installs, 1% headroom)")]


def test_the_probe_rows_format_tier_local_use_and_credits(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    settings = st(tmp_path, measured())
    usage.record(settings.state_dir, call_row())
    usage.record(settings.state_dir, call_row())
    rows = free_pool_doctor.checks(settings, probe=probe_returning([]))
    assert rows[1] == (True, "free pool: key is_free_tier=false, free requests used today 2, "
                             "credits $10.00 purchased / $9.40 remaining")
    assert rows[2] == (True, "free pool: WARNING key can pay for non-free models - "
                             "paid budget $0.00 (free only), spent today -, "
                             "credits remaining $9.40")


def test_the_owner_budget_and_spent_today_come_from_pool_config_and_the_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    settings = st(tmp_path, measured(paid_budget_usd=5))
    usage.record_credits(settings.state_dir, "openrouter",
                         {"total_credits": 10, "total_usage": 0.48})
    rows = free_pool_doctor.checks(settings, probe=probe_returning([]))
    assert rows[-1] == (True, "free pool: WARNING key can pay for non-free models - "
                              "paid budget $5.00 (owner-approved), spent today $0.12, "
                              "credits remaining $9.40")


def test_spent_today_reaching_the_budget_appends_the_marker_but_stays_true(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    settings = st(tmp_path, measured(paid_budget_usd=5))
    usage.record_credits(settings.state_dir, "openrouter",
                         {"total_credits": 10, "total_usage": 0})
    rows = free_pool_doctor.checks(settings, probe=probe_returning([], doc(total_usage=5)))
    assert rows[-1][0] is True
    assert "BUDGET REACHED" in rows[-1][1]


def test_a_failed_probe_is_an_informational_unavailable_row(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    rows = free_pool_doctor.checks(st(tmp_path), probe=lambda key: None)
    assert rows == [(True, "free pool: key check unavailable (fetch failed)")]


def test_the_cache_suppresses_a_second_probe_inside_ten_minutes(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    settings = st(tmp_path)
    calls = []
    probe = probe_returning(calls)
    free_pool_doctor.checks(settings, probe=probe)
    free_pool_doctor.checks(settings, probe=probe)
    assert calls == [SECRET]
    credits_rows = [row for row in usage.rows(settings.state_dir)
                    if row.get("provider") == "openrouter" and row.get("kind") == "credits"]
    assert len(credits_rows) == 1


def test_a_key_only_in_the_secrets_file_is_found(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-only-key\n", encoding="utf-8")
    calls = []
    rows = free_pool_doctor.checks(st(tmp_path, secrets_file=secrets),
                                   probe=probe_returning(calls),
                                   read_secret=doctor.read_secret)
    assert calls == ["file-only-key"]
    assert any(row[1].startswith("free pool: key is_free_tier=") for row in rows)


def test_the_fake_key_appears_in_no_row_cache_usage_file_or_log(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(KEY_VAR, SECRET)
    caplog.set_level(logging.INFO)
    settings = st(tmp_path, measured())
    rows = free_pool_doctor.checks(settings, probe=probe_returning([]))
    assert all(SECRET not in row[1] for row in rows)
    assert SECRET not in caplog.text
    files = [path for path in settings.state_dir.rglob("*") if path.is_file()]
    assert files
    for path in files:
        assert SECRET not in path.read_text(encoding="utf-8")


def test_a_probe_payload_echoing_the_key_is_scrubbed_before_cache_and_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    echoed = doc()
    echoed["key"]["label"] = SECRET
    echoed["credits"]["total_usage"] = f"0.6 {SECRET}"
    settings = st(tmp_path)
    rows = free_pool_doctor.checks(settings, probe=probe_returning([], echoed))
    assert all(SECRET not in row[1] for row in rows)
    for path in settings.state_dir.rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8")


def test_the_warning_row_has_the_free_pool_remediation(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, SECRET)
    rows = free_pool_doctor.checks(st(tmp_path), probe=probe_returning([]))
    warning = next(row for _ok, row in rows if row.startswith("free pool: WARNING"))
    check_id, severity, hint = doctor._classify(warning, 1)
    assert check_id == "free.pool"
    assert severity == "warn"
    assert hint == "see docs; set a $0 spend limit on the OpenRouter key"
