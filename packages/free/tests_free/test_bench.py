"""The free-model bench harness: one forced model per ask(), rubric scoring,
cost ceilings, atomic reports and the router's shadow-mode provider rows.

Every provider interaction is a fake: `ask_fn` is a Python callable and the
OpenRouter credits probe is injected. No test reaches the network.
"""

import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_free import bench, usage


NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

FIVE_HIT_ANSWER = """\
Cache key inputs are incomplete.
There is a build order conflict.
Compositor ownership is ambiguous.
The atlas input is unconstrained.
There are missing contracts at the boundary.
"""

HIT5 = ["cache-key-inputs", "build-order-conflict", "compositor-ownership",
        "atlas-input", "missing-contracts"]
MISS5 = ["new-host-profile-file", "licence-conflict", "contact-sheet-prerequisite"]


class FakeClock:
    def __init__(self, step=1.25):
        self.value = 0.0
        self.step = step

    def __call__(self):
        current = self.value
        self.value += self.step
        return current


def fixture_task(tmp_path):
    return bench.load_task(tmp_path, "review_task")


def fixture_rubric(mode=None):
    rubric = bench.load_rubric()
    if mode is not None:
        rubric = copy.deepcopy(rubric)
        rubric["mode"] = mode
    return rubric


def meta(**overrides):
    out = {"finish_reason": "stop", "max_tokens_used": 2000,
           "tokens_out": 120, "cost_usd": 0.01}
    out.update(overrides)
    return out


def run_bench(tmp_path, models, ask_fn, *, lane=None, max_usd=0.25,
              credits_fetch=None, clock=None):
    return bench.run_bench(
        tmp_path, lane or {}, models, fixture_task(tmp_path), fixture_rubric(),
        max_usd=max_usd, ask_fn=ask_fn, credits_fetch=credits_fetch,
        clock=clock or FakeClock(), now=lambda: NOW)


def write_prior_costs(tmp_path, costs):
    folder = tmp_path / "free" / "bench"
    folder.mkdir(parents=True, exist_ok=True)
    rows = [{"model": spec, "finished": True, "usd": usd}
            for spec, usd in costs.items()]
    (folder / "2026-12-01.json").write_text(
        json.dumps({"task": "review_task", "rubric": "review_rubric",
                    "started": "2026-12-01T12:00:00+00:00", "max_usd": 0.25,
                    "total_usd": sum(costs.values()), "rows": rows}),
        encoding="utf-8")


def test_successful_model_is_finished_scored_once_and_reports_cost(tmp_path):
    calls = []
    credits_calls = []

    def ask(provider, model, prompt, kind):
        calls.append((provider, model, prompt, kind))
        return True, FIVE_HIT_ANSWER, meta(cost_usd=0.0125)

    def credits():
        credits_calls.append("fetch")
        return {"balance": "10", "total_used": "1"}

    result = run_bench(tmp_path, ["openrouter:foo/bar:free"], ask,
                       credits_fetch=credits)
    assert result["exit_code"] == 0
    assert len(calls) == 1
    provider, model, prompt, kind = calls[0]
    assert (provider, model, kind) == ("openrouter", "foo/bar:free", "review")
    assert "synthetic design note" in prompt
    assert len(credits_calls) == 2                       # before and after

    [row] = result["report"]["rows"]
    assert set(row) == {"model", "finished", "attempts", "final_max_tokens",
                        "completion_tokens", "seconds", "usd", "score", "hit",
                        "missed", "finish_reason"}
    assert row["model"] == "openrouter:foo/bar:free"
    assert row["finished"] is True
    assert row["attempts"] == 1
    assert row["final_max_tokens"] == 2000
    assert row["completion_tokens"] == 120
    assert row["seconds"] == 1.25
    assert row["usd"] == 0.0125
    assert row["score"] == 0.625
    assert row["hit"] == HIT5 and row["missed"] == MISS5
    assert row["finish_reason"] == "stop"
    assert result["report"]["total_usd"] == 0.0125


def test_truncation_after_retries_is_one_ask_and_never_scored(tmp_path, monkeypatch):
    calls = []

    def forbidden_score(answer, rubric):
        raise AssertionError("an unfinished answer was scored")

    def ask(provider, model, prompt, kind):
        calls.append((provider, model))
        return False, "truncated after retries", {
            "limits_event": "truncated", "finish_reason": "length",
            "max_tokens_used": 6750, "tokens_out": 6750}

    monkeypatch.setattr(bench, "score", forbidden_score)
    result = run_bench(tmp_path, ["openrouter:reasoner/model:free"], ask)
    assert result["exit_code"] == 1
    assert calls == [("openrouter", "reasoner/model:free")]
    [row] = result["report"]["rows"]
    assert row["finished"] is False
    assert row["reason"] == "truncated after retries"
    assert row["score"] == "-" and row["hit"] == [] and row["missed"] == []
    assert row["final_max_tokens"] == 6750


def test_429_and_503_are_recorded_once_and_not_retried(tmp_path):
    calls = []

    def ask(provider, model, prompt, kind):
        calls.append(model)
        if model == "limited:free":
            return False, "openrouter: HTTP 429", {
                "limits_event": "rate_limited", "retry_after": 30,
                "finish_reason": None}
        return False, "openrouter: HTTP 503", {
            "limits_event": "unavailable", "finish_reason": None}

    result = run_bench(tmp_path,
                       ["openrouter:limited:free", "openrouter:down:free"], ask)
    assert result["exit_code"] == 1
    assert calls == ["limited:free", "down:free"]        # one bench call each
    first, second = result["report"]["rows"]
    assert first["reason"] == "rate_limited; retry after 30s"
    assert second["reason"] == "unavailable"


def test_fixture_rubric_scores_five_of_eight_in_both_modes():
    for mode in ("keywords", "regex"):
        scored = bench.score(FIVE_HIT_ANSWER, fixture_rubric(mode))
        assert scored.score == 0.625
        assert scored.hit == HIT5
        assert scored.missed == MISS5
        assert scored.errors == []


def test_invalid_regex_scores_zero_for_the_item_and_reports_once():
    rubric = {"name": "bad", "mode": "regex", "items": [
        {"id": "broken", "label": "broken", "pattern": "[", "words": ["x"]},
        {"id": "fine", "label": "fine", "pattern": "hello", "words": ["hello"]},
    ]}
    scored = bench.score("hello", rubric)
    assert scored.score == 0.5
    assert scored.hit == ["fine"] and scored.missed == ["broken"]
    assert len(scored.errors) == 1
    assert "broken" in scored.errors[0] and "invalid regex" in scored.errors[0]


def test_usage_cost_is_used_when_present_and_null_when_absent(tmp_path):
    def ask(provider, model, prompt, kind):
        if model == "priced:free":
            return True, FIVE_HIT_ANSWER, meta(cost_usd=0.004)
        return True, FIVE_HIT_ANSWER, meta(cost_usd=None)

    result = run_bench(tmp_path,
                       ["openrouter:priced:free", "openrouter:unpriced:free"], ask)
    rows = {row["model"]: row for row in result["report"]["rows"]}
    assert rows["openrouter:priced:free"]["usd"] == 0.004
    assert rows["openrouter:unpriced:free"]["usd"] is None
    assert result["report"]["total_usd"] == 0.004


def test_cost_ceiling_stops_before_the_call_that_would_exceed_it(tmp_path):
    write_prior_costs(tmp_path, {"openrouter:one/paid": 0.20,
                                 "openrouter:two/paid": 0.20})
    calls = []

    def ask(provider, model, prompt, kind):
        calls.append(model)
        return True, FIVE_HIT_ANSWER, meta(cost_usd=0.20)

    lane = {"pool": {"paid_budget_usd": 1.0}}
    result = run_bench(tmp_path,
                       ["openrouter:one/paid", "openrouter:two/paid"], ask,
                       lane=lane, max_usd=0.25)
    assert result["exit_code"] == 4
    assert calls == ["one/paid"]
    assert len(result["report"]["rows"]) == 1
    assert result["report"]["rows"][0]["model"] == "openrouter:one/paid"
    assert result["report"]["total_usd"] == 0.20


def test_paid_model_with_unknown_cost_is_refused_before_ask(tmp_path):
    calls = []

    def ask(provider, model, prompt, kind):
        calls.append(model)
        return True, FIVE_HIT_ANSWER, meta()

    lane = {"pool": {"paid_budget_usd": 1.0}}
    result = run_bench(tmp_path, ["openrouter:paid/model"], ask, lane=lane)
    assert calls == []
    assert result["exit_code"] == 1
    [row] = result["report"]["rows"]
    assert row["finished"] is False
    assert row["reason"] == "paid model: cost unknown"
    assert row["attempts"] == 0


@pytest.mark.parametrize("pool", [{}, {"paid_budget_usd": 0},
                                  {"paid_budget_usd": "not-a-number"}])
def test_paid_model_is_skipped_when_paid_budget_is_zero_absent_or_malformed(tmp_path, pool):
    calls = []
    lane = {"pool": pool}
    result = run_bench(tmp_path, ["openrouter:paid/model"],
                       lambda *args: calls.append(args) or (True, FIVE_HIT_ANSWER, meta()),
                       lane=lane)
    assert calls == []
    [row] = result["report"]["rows"]
    assert row["reason"] == "paid model: [free.pool] paid_budget_usd is 0"


def test_a_whole_free_tier_provider_runs_without_paid_budget(tmp_path):
    calls = []

    def ask(provider, model, prompt, kind):
        calls.append((provider, model))
        return True, FIVE_HIT_ANSWER, meta(cost_usd=None)

    result = run_bench(tmp_path, ["groq:plain-model"], ask)
    assert result["exit_code"] == 0
    assert calls == [("groq", "plain-model")]
    assert result["report"]["rows"][0]["finished"] is True


def test_paid_model_runs_when_budget_exists_and_cost_is_known(tmp_path):
    write_prior_costs(tmp_path, {"openrouter:paid/model": 0.01})
    calls = []

    def ask(provider, model, prompt, kind):
        calls.append(model)
        return True, FIVE_HIT_ANSWER, meta(cost_usd=0.01)

    lane = {"pool": {"paid_budget_usd": 0.25}}
    result = run_bench(tmp_path, ["openrouter:paid/model"], ask, lane=lane)
    assert result["exit_code"] == 0
    assert calls == ["paid/model"]
    assert result["report"]["rows"][0]["finished"] is True


def test_models_split_on_the_first_colon_only(tmp_path):
    seen = []

    def ask(provider, model, prompt, kind):
        seen.append((provider, model))
        return True, FIVE_HIT_ANSWER, meta()

    result = run_bench(tmp_path, ["openrouter:foo/bar:free"], ask)
    assert result["exit_code"] == 0
    assert seen == [("openrouter", "foo/bar:free")]


def test_forced_lane_config_pins_exactly_one_provider_and_model():
    lane = {"providers": ["openrouter", "gemini"],
            "models": {"openrouter": "old", "gemini": "other"},
            "pool": {"paid_budget_usd": 0}}
    forced = bench.forced_lane_cfg(lane, "openrouter", "foo/bar:free")
    assert forced["providers"] == ["openrouter"]
    assert forced["models"] == {"openrouter": "foo/bar:free"}
    assert forced["pool"] == lane["pool"]
    assert lane["providers"] == ["openrouter", "gemini"]  # the base lane is not mutated


def test_report_files_are_atomic_sorted_and_provider_rows_skip_unfinished(tmp_path):
    def ask(provider, model, prompt, kind):
        if model == "unfinished:free":
            return False, "truncated after retries", {
                "limits_event": "truncated", "finish_reason": "length"}
        if model == "same-score-cheaper:free":
            return True, FIVE_HIT_ANSWER, meta(cost_usd=0.001)
        if model == "same-score-dearer:free":
            return True, FIVE_HIT_ANSWER, meta(cost_usd=0.002)
        return True, "Cache key inputs only.", meta(cost_usd=0.0)

    result = run_bench(tmp_path, [
        "openrouter:same-score-dearer:free",
        "openrouter:unfinished:free",
        "openrouter:low-score:free",
        "openrouter:same-score-cheaper:free",
    ], ask)
    assert result["exit_code"] == 0
    order = [row["model"] for row in result["report"]["rows"]]
    assert order == [
        "openrouter:same-score-cheaper:free",
        "openrouter:same-score-dearer:free",
        "openrouter:low-score:free",
        "openrouter:unfinished:free",
    ]

    folder = tmp_path / "free" / "bench"
    json_path = folder / "2026-12-02.json"
    md_path = folder / "2026-12-02.md"
    assert json_path.exists() and md_path.exists()
    assert not list(folder.glob("*.tmp"))
    written = json.loads(json_path.read_text(encoding="utf-8"))
    assert [row["model"] for row in written["rows"]] == order
    markdown = md_path.read_text(encoding="utf-8")
    assert markdown.index("same-score-cheaper") < markdown.index("same-score-dearer")
    assert markdown.index("low-score") < markdown.index("unfinished")

    provider_lines = (folder / "provider_rows.jsonl").read_text(encoding="utf-8").splitlines()
    provider_rows = [json.loads(line) for line in provider_lines]
    assert len(provider_rows) == 3
    assert all(row["source"] == "bench" for row in provider_rows)
    assert all(row["model"] != "unfinished:free" for row in provider_rows)
    first = provider_rows[0]
    assert first["provider"] == "openrouter"
    assert first["model"] == "same-score-cheaper:free"
    assert first["workload_class"] == "review"
    assert first["quality"] == 0.625
    assert first["usd_per_call"] == 0.001
    assert first["seconds_p50"] == 1.25
    assert first["date"] == "2026-12-02"


def test_to_provider_rows_is_pure_and_skips_unfinished_models():
    report = {"started": "2026-12-02T12:00:00+00:00", "workload_class": "review",
              "rows": [
                  {"model": "openrouter:good:free", "finished": True,
                   "score": 0.75, "usd": 0.0, "seconds": 4.2},
                  {"model": "openrouter:bad:free", "finished": False,
                   "score": "-", "usd": None, "seconds": 3.0},
              ]}
    before = copy.deepcopy(report)
    rows = bench.to_provider_rows(report)
    assert report == before
    assert rows == [{"provider": "openrouter", "model": "good:free",
                     "workload_class": "review", "quality": 0.75,
                     "usd_per_call": 0.0, "seconds_p50": 4.2,
                     "source": "bench", "date": "2026-12-02"}]


def test_a_fake_key_string_appears_in_no_output_file(tmp_path):
    fake_key = "FAKE-KEY-123456789"

    def ask(provider, model, prompt, kind):
        return False, f"openrouter: HTTP 429 authorization {fake_key}", {
            "limits_event": "rate_limited", "authorization": fake_key,
            "raw_response": {"secret": fake_key}}

    result = run_bench(tmp_path, ["openrouter:limited:free"], ask)
    assert result["exit_code"] == 1
    folder = tmp_path / "free" / "bench"
    for path in (folder / "2026-12-02.json", folder / "2026-12-02.md",
                 folder / "provider_rows.jsonl"):
        assert fake_key not in path.read_text(encoding="utf-8")


def test_state_dir_task_wins_over_the_shipped_fixture(tmp_path):
    task_dir = tmp_path / "free" / "bench" / "tasks"
    task_dir.mkdir(parents=True)
    custom = {"name": "review_task", "kind": "verify", "prompt": "custom prompt",
              "notes": "state override"}
    (task_dir / "review_task.json").write_text(json.dumps(custom), encoding="utf-8")
    assert bench.load_task(tmp_path, "review_task") == custom


def test_openrouter_credits_are_recorded_before_and_after(tmp_path):
    readings = []

    def credits():
        readings.append(len(readings))
        return {"data": {"total_credits": 10.0, "total_usage": 2.5}}

    def ask(provider, model, prompt, kind):
        return True, FIVE_HIT_ANSWER, meta()

    result = run_bench(tmp_path, ["openrouter:foo:free"], ask, credits_fetch=credits)
    assert result["exit_code"] == 0
    assert readings == [0, 1]
    rows = [row for row in usage.rows(tmp_path) if row.get("kind") == usage.CREDITS_KIND]
    assert len(rows) == 2
    assert all(row["provider"] == "openrouter" for row in rows)
    assert rows[0]["balance"] == "7.5" and rows[0]["total_used"] == "2.5"


def test_credits_probe_is_skipped_without_an_openrouter_model(tmp_path):
    readings = []

    def credits():
        readings.append("fetch")
        return {"balance": "1", "total_used": "0"}

    def ask(provider, model, prompt, kind):
        return True, FIVE_HIT_ANSWER, meta()

    run_bench(tmp_path, ["vercel:foo/bar"], ask, credits_fetch=credits)
    assert readings == []
    assert not [row for row in usage.rows(tmp_path)
                if row.get("kind") == usage.CREDITS_KIND]


class _CreditsResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps({"data": {"total_credits": 5, "total_usage": 1}}).encode("utf-8")


def test_credits_fetcher_key_is_not_copied_onto_a_redirected_request(monkeypatch):
    import urllib.request

    secret = "or-redirect" + "-test-key"       # two parts: the secrets scan stays quiet
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    seen = {}

    def opener(req, timeout=None):
        seen["request"] = req
        return _CreditsResponse()

    fetch = bench.credits_fetcher(
        SimpleNamespace(secrets_file="secrets.env"), opener=opener,
        read_secret=lambda path, names: secret)
    assert fetch() == {"data": {"total_credits": 5, "total_usage": 1}}
    request = seen["request"]
    assert request.full_url.endswith("/credits")
    # still sent to the intended host...
    assert request.get_header("Authorization") == f"Bearer {secret}"
    # ...but urllib's redirect handler builds the follow-up from .headers only
    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
        request, None, 302, "Found", {}, "http://other.example/steal")
    assert redirected is not None
    assert redirected.get_header("Authorization") is None
    assert secret not in repr(redirected.header_items())


def test_cli_main_runs_the_fake_model_suite_end_to_end(tmp_path, capsys):
    def ask(provider, model, prompt, kind):
        return True, FIVE_HIT_ANSWER, meta(cost_usd=0.0)

    settings = SimpleNamespace(free={}, state_dir=tmp_path)
    args = SimpleNamespace(models="openrouter:foo/bar:free", task="review_task",
                           rubric=None, max_usd=0.25)
    rc = bench.main(settings, args, ask_fn=ask, credits_fetch=lambda: None,
                    clock=FakeClock(), now=lambda: NOW)
    assert rc == 0
    out = capsys.readouterr().out
    assert "| model | finished |" in out
    assert "openrouter:foo/bar:free" in out and "0.625" in out
    assert (tmp_path / "free" / "bench" / "2026-12-02.json").exists()
    assert (tmp_path / "free" / "bench" / "2026-12-02.md").exists()
