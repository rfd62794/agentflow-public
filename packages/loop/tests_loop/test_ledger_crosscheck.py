"""Report-only ledger cross-checks (OSS_Ledger_Cross_Checks_Directive).

No test runs ccusage, Claude Code or the network: ccusage is a fake runner over output in
its documented `claude daily --json` shape, and the telemetry sample is a recorded
OTLP/HTTP JSON body from Claude Code 2.1.346 run against a local stand-in API (ids and
host fields replaced)."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_free import litellm_context
from agentflow_loop import headless
from agentflow_loop import ledger_crosscheck as lc
from agentflow_loop import ledger_crosscheck_otel as otel
from agentflow_loop.ledger import usage_from

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
DAY = "2026-12-12"


def _settings(tmp_path, **cfg):
    return SimpleNamespace(state_dir=tmp_path, ledger_check=cfg)


def _write_rows(tmp_path, rows):
    path = tmp_path / "usage" / "rows.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _row(rid, ts, source="claude-transcript", provider="anthropic", **kw):
    return {"row_id": rid, "ts": ts, "source": source, "provider": provider,
            "model": "claude-opus-4-8", **kw}


def _ccusage_json(day, inp, out, cread, cwrite, cost=1.25):
    """The documented `ccusage claude daily --json` row shape (docs/guide/json-output.md
    at v20.1.3: focused reports key rows by `date`)."""
    row = {"cacheCreationTokens": cwrite, "cacheReadTokens": cread, "date": day,
           "inputTokens": inp, "outputTokens": out,
           "modelBreakdowns": [{"cacheCreationTokens": cwrite, "cacheReadTokens": cread,
                                "cost": cost, "inputTokens": inp,
                                "modelName": "claude-opus-4-8", "outputTokens": out}],
           "modelsUsed": ["claude-opus-4-8"], "totalCost": cost,
           "totalTokens": inp + out + cread + cwrite}
    return json.dumps({"daily": [row], "totals": {k: v for k, v in row.items()
                                                  if k not in ("date", "modelBreakdowns",
                                                               "modelsUsed")}})


def _runner(text, calls=None):
    def run(argv, timeout):
        if calls is not None:
            calls.append(argv)
        return 0, text, ""
    return run


def _ccusage(tmp_path, text, calls=None, **cfg):
    settings = _settings(tmp_path, enabled=True, ccusage_cli="ccusage", **cfg)
    rows = lc.doctor_checks(settings, now=NOW, runner=_runner(text, calls),
                            which=lambda name: f"/opt/bin/{name}")
    return [r for r in rows if r[1].startswith("ledger check: ccusage")]


# ---- the switch -------------------------------------------------------------------------

def test_key_off_adds_no_row(tmp_path):
    called = []
    assert lc.doctor_checks(_settings(tmp_path), runner=_runner("{}", called)) == []
    assert lc.doctor_checks(SimpleNamespace(state_dir=tmp_path)) == []
    assert lc.doctor_checks(_settings(tmp_path, enabled=False, ccusage_cli="ccusage"),
                            runner=_runner("{}", called)) == []
    assert called == []


def test_enabled_with_every_source_absent_gives_info_rows_only(tmp_path):
    rows = lc.doctor_checks(_settings(tmp_path, enabled=True), now=NOW)
    assert rows and all(ok for ok, _ in rows)
    assert all(text.startswith("ledger check:") for _, text in rows)
    assert {t.split(":")[1].strip() for _, t in rows} == {"ccusage", "otel", "context"}


def test_ccusage_missing_gives_one_info_row(tmp_path):
    rows = [r for r in lc.doctor_checks(_settings(tmp_path, enabled=True), now=NOW)
            if "ccusage" in r[1]]
    assert len(rows) == 1 and rows[0][0] is True and "not installed" in rows[0][1]
    absent = lc.doctor_checks(_settings(tmp_path, enabled=True, ccusage_cli="ccusage"),
                              now=NOW, which=lambda name: None)
    absent = [r for r in absent if "ccusage" in r[1]]
    assert len(absent) == 1 and absent[0][0] is True and "not found" in absent[0][1]


@pytest.mark.parametrize("cli", ["npx", "bunx", "/usr/local/bin/pnpm", "NPX.CMD", "yarn"])
def test_ccusage_refuses_a_package_runner_and_never_runs_it(tmp_path, cli):
    ran = []
    rows = lc.doctor_checks(_settings(tmp_path, enabled=True, ccusage_cli=cli), now=NOW,
                            which=lambda name: f"/opt/bin/{name}",
                            runner=lambda argv, timeout: ran.append(argv) or (0, "{}", ""))
    rows = [r for r in rows if "ccusage" in r[1]]
    assert ran == [] and len(rows) == 1
    assert rows[0][0] is True and "refused" in rows[0][1]
    assert not lc.is_launcher("ccusage") and not lc.is_launcher("/opt/bin/ccusage")


def test_ccusage_is_skipped_on_the_pulse(tmp_path):
    called = []
    rows = lc.doctor_checks(_settings(tmp_path, enabled=True, ccusage_cli="ccusage"),
                            now=NOW, runner=_runner("{}", called), pulse=True)
    assert called == [] and any("skipped on the pulse" in t for _, t in rows)


# ---- ccusage compare ---------------------------------------------------------------------

def test_ccusage_argv_is_offline_utc_and_never_npx(tmp_path):
    calls = []
    _ccusage(tmp_path, _ccusage_json(DAY, 0, 0, 0, 0), calls)
    argv = calls[0]
    assert argv[0] == "/opt/bin/ccusage" and "npx" not in argv
    assert argv[1:5] == ["claude", "daily", "--json", "--offline"]
    assert argv[argv.index("--timezone") + 1] == "UTC"
    assert argv[argv.index("--since") + 1] == "2026-12-06"
    assert argv[argv.index("--until") + 1] == DAY            # today is left out


def test_a_six_percent_day_warns_and_a_four_percent_day_does_not(tmp_path):
    _write_rows(tmp_path, [_row("a", f"{DAY}T10:30:00Z", tokens_in=1000, tokens_out=500,
                                cache_read=20000, cache_write=3000, cost_usd=2.0)])
    four = _ccusage(tmp_path, _ccusage_json(DAY, 1000, 500, 20000 + 800, 3000))   # 3.8%
    assert all(ok for ok, _ in four)
    six = _ccusage(tmp_path, _ccusage_json(DAY, 1000, 500, 21300, 3000))          # 6.1%
    warns = [t for ok, t in six if not ok]
    assert len(warns) == 1
    assert DAY in warns[0] and "cache_read" in warns[0] and "6.1%" in warns[0]
    assert "not compared" in warns[0]


def test_cost_is_shown_but_never_compared(tmp_path):
    _write_rows(tmp_path, [_row("a", f"{DAY}T10:30:00Z", tokens_in=1000, tokens_out=500,
                                cost_usd=0.0)])
    rows = _ccusage(tmp_path, _ccusage_json(DAY, 1000, 500, 0, 0, cost=99.0))
    assert all(ok for ok, _ in rows)


def test_free_row_with_zero_cost_and_list_value_is_never_judged(tmp_path):
    _write_rows(tmp_path, [
        _row("a", f"{DAY}T10:30:00Z", tokens_in=1000, tokens_out=500),
        _row("f", f"{DAY}T11:00:00Z", source="free-lane", provider="openrouter",
             tokens_in=7777, tokens_out=99, cost_usd=0.0, list_value_usd=0.42,
             cost_basis="free"),
    ])
    rows = _ccusage(tmp_path, _ccusage_json(DAY, 1000, 500, 0, 0))
    assert all(ok for ok, _ in rows)


def test_headless_rows_compare_input_and_cache_together(tmp_path):
    _write_rows(tmp_path, [
        _row("t", f"{DAY}T10:00:00Z", tokens_in=100, tokens_out=50, cache_read=900),
        _row("h", f"{DAY}T11:00:00Z", source="headless", tokens_in=6000, tokens_out=42),
    ])
    from agentflow_loop import usage_ledger_io
    res = lc.compare_days(lc.ledger_days(usage_ledger_io.read_rows(tmp_path), [DAY]),
                          lc.parse_ccusage(_ccusage_json(DAY, 1300, 92, 5400, 300)), 5.0)
    assert res[0]["pairs"] == {"input+cache": (7000, 7000), "output": (92, 92)}
    assert res[0]["over"] == []


def test_a_day_only_one_side_has_warns(tmp_path):
    rows = _ccusage(tmp_path, _ccusage_json(DAY, 1000, 500, 0, 0))
    warns = [t for ok, t in rows if not ok]
    assert len(warns) == 1 and "100%" in warns[0]


def test_ccusage_failure_and_bad_json_are_info_rows(tmp_path):
    settings = _settings(tmp_path, enabled=True, ccusage_cli="ccusage")
    for runner in (lambda a, t: (2, "", "boom"), lambda a, t: (0, "not json", "")):
        rows = [r for r in lc.doctor_checks(settings, now=NOW, runner=runner,
                                            which=lambda n: "/x/ccusage") if "ccusage" in r[1]]
        assert len(rows) == 1 and rows[0][0] is True


def test_the_section_is_known_to_the_config_loader_and_defaults_off(tmp_path):
    from agentflow_loop import config
    (tmp_path / "ws").mkdir()
    base = (f'[install]\nname = "t"\nworkspace = "{(tmp_path / "ws").as_posix()}"\n'
            f'state_dir = "{(tmp_path / "sd").as_posix()}"\n[approvers]\nhumans = ["h"]\n'
            '[accounts.claude]\nauth_method = "claude.ai"\norg_id = "o"\n'
            '[accounts.devin]\nteam_id = "t"\n')
    path = tmp_path / "agentflow.toml"
    path.write_text(base, encoding="utf-8")
    assert config.load(path).ledger_check == {}
    path.write_text(base + '[ledger_check]\nenabled = true\nccusage_cli = "ccusage"\n',
                    encoding="utf-8")
    s = config.load(path)
    assert s.ledger_check == {"enabled": True, "ccusage_cli": "ccusage"}
    assert not any("ledger_check" in w for w in s.config_warnings)
    assert lc.config(s)["enabled"] is True


def test_config_falls_back_to_defaults_on_bad_values():
    cfg = lc.config(SimpleNamespace(ledger_check={"enabled": "true", "tolerance_pct": "x",
                                                  "days": -3}))
    assert cfg["enabled"] is True and cfg["tolerance_pct"] == 5.0 and cfg["days"] == 7


# ---- Claude Code telemetry ---------------------------------------------------------------

def _sample_bodies():
    return otel.read_bodies(FIXTURES / "ledger_crosscheck_otel_logs.jsonl")


def test_recorded_otlp_sample_parses_the_api_request_event():
    recs = otel.api_requests(_sample_bodies())
    assert len(recs) == 1                                  # user_prompt is skipped
    r = recs[0]
    assert (r["model"], r["input_tokens"], r["output_tokens"], r["cache_read_tokens"],
            r["cache_creation_tokens"]) == ("claude-haiku-4-5", 1200, 42, 4500, 300)
    assert abs(r["cost_usd"] - 0.002235) < 1e-9
    assert (r["job"], r["lane"]) == ("probe-job", "probe-lane")


def test_telemetry_agrees_with_the_usage_from_line_of_the_same_run(tmp_path):
    # The same run's --output-format json envelope (trimmed) -> what headless.run records.
    envelope = {"session_id": "fb4a4eba-3be5-4aef-9975-136418bbb6b2", "result": "ok",
                "total_cost_usd": 0.0022349999999999996,
                "usage": {"input_tokens": 1200, "cache_creation_input_tokens": 300,
                          "cache_read_input_tokens": 4500, "output_tokens": 42},
                "modelUsage": {"claude-haiku-4-5": {}}}
    line = usage_from(envelope, task="review")
    (tmp_path / "ledger.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    capture = tmp_path / "otel.jsonl"
    capture.write_text("\n".join(_sample_bodies()) + "\n", encoding="utf-8")
    rows = [r for r in lc.doctor_checks(_settings(tmp_path, enabled=True,
                                                  otel_jsonl=str(capture)), now=NOW)
            if "otel" in r[1]]
    assert rows == [(True, "ledger check: otel: 1 session(s), 1 agree with ledger.jsonl "
                           "within 5%, 0 not in ledger.jsonl")]
    line["tokens_out"] = 60
    (tmp_path / "ledger.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    rows = [r for r in lc.doctor_checks(_settings(tmp_path, enabled=True,
                                                  otel_jsonl=str(capture)), now=NOW)
            if "otel" in r[1]]
    assert [ok for ok, _ in rows] == [True, False] and "tokens_out" in rows[1][1]


def test_with_otel_headless_off_child_env_is_unchanged():
    base = {"PATH": "/usr/bin", "HOME": "/home/x"}
    env = headless.child_env(dict(base))
    assert not any(k.startswith(("OTEL_", "CLAUDE_CODE_ENABLE_TELEMETRY")) for k in env)
    assert {k: env[k] for k in base} == base


# ---- LiteLLM context windows -------------------------------------------------------------

def test_extract_sha256_and_tag_load():
    data = litellm_context.load()
    assert data["tag"] == "v1.113.3"
    assert data["commit"] == "a6bac0cd02848d38d8f936271e6a6aa2810706ff"
    assert len(data["upstream_sha256"]) == 64 and data["license"] == "MIT"
    assert "MIT License" in data["license_notice"]
    assert data["models"] and all(set(m) == {"provider", "max_input_tokens", "max_output_tokens"}
                                  for m in data["models"].values())


def test_a_tampered_extract_is_refused(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_bytes(litellm_context.DATA_FILE.read_bytes() + b" ")
    try:
        litellm_context.load(bad, litellm_context.SHA_FILE)
    except litellm_context.ContextDataError as exc:
        assert "does not match" in str(exc)
    else:
        raise AssertionError("a changed extract must not load")


def _inventory():
    return {"providers": {
        "groq": {"models": [
            {"id": "openai/gpt-oss-120b", "context": None, "free": True},
            {"id": "llama-3.3-70b-versatile", "context": 131072, "free": True}]},
        "openrouter": {"models": [
            {"id": "vendor/paid-model", "context": None, "free": False},
            {"id": "vendor/new-model:free", "context": 64000, "free": True}]}}}


def test_context_row_lists_unknown_and_disagreeing_models_by_id(tmp_path):
    data = {"tag": "vT", "models": {
        "groq/openai/gpt-oss-120b": {"provider": "groq", "max_input_tokens": 131072},
        "groq/llama-3.3-70b-versatile": {"provider": "groq", "max_input_tokens": 128000},
        "openrouter/vendor/new-model": {"provider": "openrouter", "max_input_tokens": 128000}}}
    rows = lc.context_rows(dict(lc.DEFAULTS), tmp_path, inventory_doc=_inventory(), data=data)
    assert rows[0] == (True, "ledger check: context: 3 free model(s), 3 in LiteLLM vT, "
                             "1 agree within 10%")
    assert rows[1][0] is False and "groq:openai/gpt-oss-120b" in rows[1][1]
    assert rows[2][0] is False and "openrouter:vendor/new-model:free" in rows[2][1]
    assert "paid-model" not in " ".join(t for _, t in rows)


def test_context_match_is_exact_and_provider_scoped():
    data = {"models": {"groq/m": {"provider": "groq", "max_input_tokens": 8000},
                       "openrouter/m": {"provider": "vercel_ai_gateway", "max_input_tokens": 1}}}
    assert litellm_context.window_for(data, "groq", "m") == 8000
    assert litellm_context.window_for(data, "groq", "m-2") is None
    assert litellm_context.window_for(data, "openrouter", "m") is None
    assert litellm_context.window_for(data, "unknown", "m") is None


def test_no_pyproject_names_litellm():
    for path in ROOT.rglob("pyproject.toml"):
        if ".venv" in path.parts or "node_modules" in path.parts:
            continue
        assert "litellm" not in path.read_text(encoding="utf-8").lower(), path
    lock = ROOT / "uv.lock"
    if lock.exists():
        assert 'name = "litellm"' not in lock.read_text(encoding="utf-8")
