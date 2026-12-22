"""`agentflow free limits` and the `free model limits:` doctor row: they read the
stored per-model limits (numbers only) and are advisory."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_free import model_limits
from agentflow_loop import doctor, free_cli, free_limits_doctor


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", free={})


def _store(settings, rows):
    folder = settings.state_dir / "free"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "model_limits.json").write_text(json.dumps(rows), encoding="utf-8")


def _entry(**over):
    base = {"max_tokens": 3000, "timeout_s": 60, "calls": 14, "truncations": 2,
            "null_content": 0, "errors": 0, "p95_tokens": 1695, "p95_s": 21,
            "backoff_until": None, "last_update": "2026-12-01T12:00:00+00:00"}
    base.update(over)
    return base


def test_the_limits_command_prints_one_line_per_entry_then_updated(tmp_path, capsys):
    settings = _settings(tmp_path)
    _store(settings, {"openrouter|gpt-oss-120b|review": _entry(),
                      "groq|m|ask": _entry(last_update="2026-12-02T01:00:00+00:00")})
    rc = free_cli.main(settings, SimpleNamespace(free_cmd="limits"))
    assert rc == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == ("groq|m|ask  out-cap 3000 tok  timeout 60s  calls 14  trunc 2  "
                      "null 0  err 0  p95 1695 tok / 21 s  backoff -")
    assert out[1].startswith("openrouter|gpt-oss-120b|review  out-cap 3000 tok")
    assert out[-1] == "updated 2026-12-02T01:00:00+00:00"


def test_the_limits_command_shows_a_live_backoff_only(tmp_path):
    settings = _settings(tmp_path)
    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds")
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    _store(settings, {"a|m|k": _entry(backoff_until=future), "b|m|k": _entry(backoff_until=past)})
    rows = free_limits_doctor.lines(settings)
    assert rows[0].endswith(f"backoff {future}")
    assert rows[1].endswith("backoff -")


def test_the_limits_command_with_no_store_says_so_and_exits_1(tmp_path, capsys):
    rc = free_cli.main(_settings(tmp_path), SimpleNamespace(free_cmd="limits"))
    assert rc == 1
    assert capsys.readouterr().out.strip() == "no model limits learned yet"


def test_a_corrupt_store_reads_as_none_learned(tmp_path):
    settings = _settings(tmp_path)
    folder = settings.state_dir / "free"
    folder.mkdir(parents=True)
    (folder / "model_limits.json").write_text("{not json", encoding="utf-8")
    assert free_limits_doctor.doctor_checks(settings) == [
        (True, "free model limits: none learned yet")]


def test_the_doctor_row_counts_models_and_truncating_ones(tmp_path):
    settings = _settings(tmp_path)
    _store(settings, {
        "a|m1|k": _entry(calls=10, truncations=2, null_content=0),     # 20%: truncating
        "a|m2|k": _entry(calls=10, truncations=1, null_content=1),     # 20%: truncating
        "a|m3|k": _entry(calls=10, truncations=1, null_content=0),     # 10%: fine
        "a|m4|k": _entry(calls=4, truncations=4, null_content=0),      # under 5 calls
    })
    assert free_limits_doctor.doctor_checks(settings) == [
        (True, "free model limits: 4 models, 2 truncating")]


def test_the_doctor_row_is_always_ok_and_has_a_remediation_row(tmp_path):
    settings = _settings(tmp_path)
    _store(settings, {"a|m|k": _entry(calls=5, truncations=5)})
    ok, message = free_limits_doctor.doctor_checks(settings)[0]
    assert ok is True and message.startswith("free model limits:")
    check_id, severity, hint = doctor._classify(message, 1)
    assert check_id == "free.model_limits" and severity == "warn"
    assert "agentflow free limits" in hint and "[free.limits.models.<id>]" in hint


def test_the_store_and_lines_carry_no_key_prompt_or_answer(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    model_limits.record(settings.state_dir, "openrouter|m|ask", model_limits.default_entry(),
                        model_limits.Outcome("ok", 10, 1.0), {})
    text = "\n".join(free_limits_doctor.lines(settings))
    assert "sk-" not in text and "Bearer" not in text


def test_the_errors_counter_is_visible_in_the_limits_line(tmp_path):
    settings = _settings(tmp_path)
    _store(settings, {"a|m|k": _entry(errors=7)})
    assert "null 0  err 7  p95" in free_limits_doctor.lines(settings)[0]


# ---- the failing-streak warning ---------------------------------------------------

def _streak_settings(tmp_path, providers=("openrouter",)):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           free={"providers": list(providers)})


def _usage(settings, rows):
    folder = settings.state_dir / "free"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "usage.jsonl"
    with open(path, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _fail(provider, n, *, ts="2026-12-01T12:00:00", error_class="auth", http_status=401):
    return [{"ts": ts, "provider": provider, "model": "m", "kind": "ask",
             "ok": False, "error_class": error_class, "http_status": http_status}
            for _ in range(n)]


def test_a_provider_with_20_failed_calls_in_a_row_warns(tmp_path):
    settings = _streak_settings(tmp_path)
    _usage(settings, _fail("openrouter", 20))
    [(ok, line)] = free_limits_doctor.streak_checks(settings)
    assert not ok and "20 calls" in line and "auth (HTTP 401)" in line
    assert "openrouter" in line


def test_under_the_streak_floor_is_silent(tmp_path):
    settings = _streak_settings(tmp_path)
    _usage(settings, _fail("openrouter", 19))
    assert free_limits_doctor.streak_checks(settings) == []


def test_a_success_ends_the_streak(tmp_path):
    settings = _streak_settings(tmp_path)
    rows = _fail("openrouter", 25) + [
        {"ts": "2026-12-01T13:00:00", "provider": "openrouter", "model": "m",
         "kind": "ask", "ok": True}] + _fail("openrouter", 5)
    _usage(settings, rows)
    assert free_limits_doctor.streak_checks(settings) == []


def test_a_credits_probe_neither_counts_nor_breaks_the_streak(tmp_path):
    settings = _streak_settings(tmp_path)
    rows = _fail("openrouter", 19) + [
        {"ts": "2026-12-01T12:30:00", "provider": "openrouter", "model": "",
         "kind": "credits", "ok": True}] + _fail("openrouter", 1)
    _usage(settings, rows)
    [(ok, line)] = free_limits_doctor.streak_checks(settings)
    assert not ok and "20 calls" in line


def test_another_providers_failures_do_not_count(tmp_path):
    settings = _streak_settings(tmp_path, providers=("openrouter", "groq"))
    _usage(settings, _fail("groq", 30) + _fail("openrouter", 19))
    [(ok, line)] = free_limits_doctor.streak_checks(settings)
    assert not ok and "groq" in line and "openrouter" not in line


def test_no_providers_configured_is_silent(tmp_path):
    settings = _streak_settings(tmp_path, providers=())
    _usage(settings, _fail("openrouter", 40))
    assert free_limits_doctor.streak_checks(settings) == []


def test_a_streak_without_error_detail_says_not_recorded(tmp_path):
    settings = _streak_settings(tmp_path)
    rows = [{"ts": "2026-12-01T12:00:00", "provider": "openrouter", "model": "m",
             "kind": "ask", "ok": False} for _ in range(20)]
    _usage(settings, rows)
    [(ok, line)] = free_limits_doctor.streak_checks(settings)
    assert not ok and "not recorded" in line


def test_a_row_without_an_explicit_false_ok_does_not_count(tmp_path):
    """A legacy/malformed usage row (no `ok`, a null, a non-bool) neither pads
    nor breaks the streak - only ok is False counts as a failed call."""
    settings = _streak_settings(tmp_path)
    malformed = [{"ts": "2026-12-01T12:30:00", "provider": "openrouter",
                  "model": "m", "kind": "ask"}]              # no ok key at all
    _usage(settings, _fail("openrouter", 10) + malformed + _fail("openrouter", 10))
    [(ok, line)] = free_limits_doctor.streak_checks(settings)
    assert not ok and "20 calls" in line


def test_malformed_rows_alone_never_warn(tmp_path):
    settings = _streak_settings(tmp_path)
    rows = [{"ts": "2026-12-01T12:00:00", "provider": "openrouter", "model": "m",
             "kind": "ask", "ok": None} for _ in range(25)]   # null, not False
    _usage(settings, rows)
    assert free_limits_doctor.streak_checks(settings) == []


def test_doctor_checks_folds_the_limits_line_and_the_streak(tmp_path):
    settings = _streak_settings(tmp_path)
    _usage(settings, _fail("openrouter", 21))
    checks = free_limits_doctor.doctor_checks(settings)
    assert checks[0] == (True, "free model limits: none learned yet")
    assert checks[1][0] is False and "21 calls" in checks[1][1]
