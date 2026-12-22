"""The cheap-first lane ladder: config parsing, rung resolution, contract-driven
step-up, and the lane record it feeds."""

import json
from types import SimpleNamespace

import pytest
from agentflow_agents import ladder, lane_records, registry
from agentflow_agents.ladder import Rung
from agentflow_agents.runner import RunnerError


def _settings(tmp_path=None, **agents):
    return SimpleNamespace(agents=agents, free={}, state_dir=str(tmp_path) if tmp_path else None,
                           secrets_file=None, name="test-install")


# --- configured(): which lanes a specialist climbs ---------------------------------


def test_no_ladder_means_one_rung_on_the_definitions_own_lane():
    d = registry.load("verifier")
    assert ladder.configured(_settings(), d) == ["cheap"]


def test_a_named_row_wins_over_default():
    d = registry.load("verifier")
    s = _settings(ladder={"default": ["cheap"], "verifier": ["free", "cheap", "strong"]})
    assert ladder.configured(s, d) == ["free", "cheap", "strong"]


def test_default_covers_cheap_specialists():
    s = _settings(ladder={"default": ["free", "cheap"]})
    assert ladder.configured(s, registry.load("summarizer")) == ["free", "cheap"]


def test_default_never_reaches_a_strong_specialist():
    d = registry.Definition(name="builder", model_lane="strong", identity="x.md",
                            output="markdown_note", max_minutes=5, defs_dir=registry.DEFS_DIR)
    s = _settings(ladder={"default": ["free", "cheap"]})
    assert ladder.configured(s, d) == ["strong"]


@pytest.mark.parametrize("rows, match", [
    (["cheap", "free"], "cheapest first"),
    (["cheap", "cheap"], "cheapest first"),
    (["deterministic", "cheap"], "not a model lane"),
    (["haiku"], "not a model lane"),
    ([], "empty"),
])
def test_a_malformed_ladder_is_refused_not_guessed(rows, match):
    s = _settings(ladder={"verifier": rows})
    with pytest.raises(RunnerError, match=match):
        ladder.configured(s, registry.load("verifier"))


# --- resolve(): skip what does not resolve, fail closed when nothing does ---------


def test_resolve_skips_an_unconfigured_rung_and_keeps_the_rest():
    s = _settings(ladder={"verifier": ["free", "cheap"]}, cheap="haiku")

    def call_model_for(settings, d):
        if d.model_lane == "free":
            raise RunnerError("lane 'free' is not configured")
        return lambda prompt: "x"

    rungs, skipped = ladder.resolve(s, registry.load("verifier"), call_model_for=call_model_for)
    assert [r.lane for r in rungs] == ["cheap"]
    assert rungs[0].spec == "haiku"
    assert skipped and skipped[0].startswith("free:")


def test_resolve_with_nothing_resolvable_is_one_refusal():
    s = _settings(ladder={"verifier": ["free", "cheap"]})

    def call_model_for(settings, d):
        raise RunnerError(f"lane {d.model_lane!r} is not configured")

    with pytest.raises(RunnerError, match="no ladder rung resolves"):
        ladder.resolve(s, registry.load("verifier"), call_model_for=call_model_for)


# --- run(): contract-driven step-up ----------------------------------------------


GOOD = json.dumps({"verdict": "PASS", "explanation": "the log shows 12 passed", "issues": []})


def test_a_passing_cheap_answer_never_spends_the_next_rung():
    calls = []
    rungs = [Rung("free", "free:groq", lambda p: (calls.append("free"), GOOD)[1]),
             Rung("cheap", "haiku", lambda p: (calls.append("cheap"), GOOD)[1])]
    out = ladder.run(registry.load("verifier"), "report + log", rungs)
    assert out.startswith("PASS")
    assert calls == ["free"]


def test_a_contract_break_steps_up_one_rung():
    calls = []
    rungs = [Rung("free", "free:groq", lambda p: (calls.append("free"), "looks fine to me")[1]),
             Rung("cheap", "haiku", lambda p: (calls.append("cheap"), GOOD)[1])]
    out = ladder.run(registry.load("verifier"), "report + log", rungs)
    assert out.startswith("PASS")
    assert calls == ["free", "cheap"]


def test_a_transport_error_is_a_failed_rung_not_a_crash():
    def boom(prompt):
        raise ConnectionError("provider reset")
    rungs = [Rung("free", "free:groq", boom), Rung("cheap", "haiku", lambda p: GOOD)]
    assert ladder.run(registry.load("verifier"), "t", rungs).startswith("PASS")


def test_every_rung_failing_names_each_rung():
    rungs = [Rung("free", "free:groq", lambda p: ""), Rung("cheap", "haiku", lambda p: "  ")]
    with pytest.raises(RunnerError, match=r"every ladder rung failed.*free.*cheap"):
        ladder.run(registry.load("summarizer"), "t", rungs)


def test_the_recorder_sees_every_attempt_and_its_failure_never_fails_the_run():
    rows = []
    rungs = [Rung("free", "free:groq", lambda p: "no json here"),
             Rung("cheap", "haiku", lambda p: GOOD)]
    ladder.run(registry.load("verifier"), "TASK", rungs, recorder=rows.append,
               context={"repo": "AgentFlow"})
    assert [(r["lane"], r["ok"], r["rung"]) for r in rows] == [("free", False, 0), ("cheap", True, 1)]
    assert "TASK" in rows[0]["prompt"] and rows[0]["answer"] == "no json here"
    assert rows[1]["note"].startswith("PASS") and rows[0]["note"] is None
    assert rows[0]["error"] and rows[1]["context"] == {"repo": "AgentFlow"}

    def broken(row):
        raise OSError("disk full")
    assert ladder.run(registry.load("verifier"), "t", rungs, recorder=broken).startswith("PASS")


# --- the lane record: scrubbed, capped, joinable ---------------------------------


def test_recorded_rows_are_scrubbed_capped_and_summarised(tmp_path):
    s = _settings(tmp_path, record_max_chars="300")
    record = lane_records.recorder_for(s)
    secret = "ghp_" + "a" * 36
    rungs = [Rung("free", "free:groq", lambda p: "not json " + secret),
             Rung("cheap", "haiku", lambda p: GOOD)]
    ladder.run(registry.load("verifier"), "token " + secret + " " + "x" * 1000, rungs,
               recorder=record)
    raw = (tmp_path / "agents" / "lane_records.jsonl").read_text(encoding="utf-8")
    assert secret not in raw
    rows = lane_records.load(tmp_path)
    assert len(rows) == 2 and all(r["v"] == 1 and r["id"] for r in rows)
    assert all(len(r["prompt"]) <= 300 for r in rows)
    assert rows[0]["install"] == "test-install"

    lane_records.record_outcome(tmp_path, rows[1]["id"], "accepted", by="reviewer")
    table = {r["lane"]: r for r in lane_records.summary(tmp_path)}
    assert table["free"]["passed"] == 0 and table["free"]["training_pool"] == 0
    assert table["cheap"]["fallback"] == 1 and table["cheap"]["accepted"] == 1
    assert table["cheap"]["training_pool"] == 1


def test_a_rejected_outcome_leaves_the_training_pool(tmp_path):
    record = lane_records.recorder_for(_settings(tmp_path))
    ladder.run(registry.load("summarizer"), "t", [Rung("cheap", "haiku", lambda p: "a note")],
               recorder=record)
    row = lane_records.load(tmp_path)[0]
    lane_records.record_outcome(tmp_path, row["id"], "rejected", by="overseer")
    assert lane_records.summary(tmp_path)[0]["training_pool"] == 0
    with pytest.raises(ValueError):
        lane_records.record_outcome(tmp_path, row["id"], "great", by="x")


def test_recording_off_or_no_state_dir_means_no_recorder(tmp_path):
    assert lane_records.recorder_for(_settings(tmp_path, record="false")) is None
    assert lane_records.recorder_for(_settings(None)) is None


def test_config_keeps_the_ladder_table():
    from agentflow_loop import config
    raw = {"agents": {"cheap": "haiku", "free_pools": ["a"],
                      "ladder": {"default": ["free", "cheap"]}}}
    agents = config._read_agents(raw)
    assert agents["ladder"] == {"default": ["free", "cheap"]}
    assert agents["cheap"] == "haiku" and agents["free_pools"] == ["a"]


# --- review follow-ups -------------------------------------------------------------


def test_no_ladder_keeps_the_original_refusal_text():
    s = _settings()

    def call_model_for(settings, d):
        raise RunnerError("lane 'cheap' is not configured ([agents] in agentflow.toml)")

    with pytest.raises(RunnerError) as info:
        ladder.resolve(s, registry.load("summarizer"), call_model_for=call_model_for)
    assert str(info.value) == "lane 'cheap' is not configured ([agents] in agentflow.toml)"


def test_a_single_rung_reraises_the_original_error_unchanged():
    d = registry.load("summarizer")
    with pytest.raises(RunnerError) as info:
        ladder.run(d, "t", [Rung("cheap", "haiku", lambda p: "  ")])
    assert str(info.value) == "markdown_note produced empty output"

    def boom(prompt):
        raise ConnectionError("reset")
    with pytest.raises(ConnectionError):
        ladder.run(d, "t", [Rung("cheap", "haiku", boom)])


def test_rungs_on_the_same_model_collapse():
    s = _settings(ladder={"verifier": ["free", "cheap", "strong"]}, free="m", cheap="m",
                  strong="sonnet")
    rungs, skipped = ladder.resolve(s, registry.load("verifier"),
                                    call_model_for=lambda settings, d: (lambda p: GOOD))
    assert [r.lane for r in rungs] == ["free", "strong"]
    assert any("same model" in reason for reason in skipped)
    assert rungs.skipped == skipped


def test_default_does_not_reach_a_specialist_whose_lane_is_not_on_the_row():
    d = registry.Definition(name="cheapo", model_lane="free", identity="x.md",
                            output="markdown_note", max_minutes=5, defs_dir=registry.DEFS_DIR)
    s = _settings(ladder={"default": ["cheap", "strong"]})
    assert ladder.configured(s, d) == ["free"]


def test_the_budget_is_asked_again_before_each_step_up():
    calls, asked = [], []
    rungs = [Rung("free", "free:groq", lambda p: (calls.append("free"), "nope")[1]),
             Rung("cheap", "haiku", lambda p: (calls.append("cheap"), GOOD)[1])]

    def refused():
        asked.append(1)
        return "daily cap reached"

    with pytest.raises(RunnerError, match="budget refused: daily cap reached"):
        ladder.run(registry.load("verifier"), "t", rungs, budget_refused=refused)
    assert calls == ["free"] and asked == [1]


def test_a_guard_refusal_skips_free_and_climbs_to_cheap():
    class FreeCallRefused(Exception):
        pass

    def guarded(prompt):
        raise FreeCallRefused("protected repo")
    calls, rows, won = [], [], {}
    rungs = [Rung("free", "free:groq", guarded),
             Rung("cheap", "haiku", lambda p: (calls.append("cheap"), GOOD)[1])]
    note = ladder.run(registry.load("verifier"), "t", rungs, recorder=rows.append, result=won)
    assert calls == ["cheap"] and won["lane"] == "cheap"
    assert note and "PASS" in note
    # The refusal stays visible in the lane record.
    assert rows[0]["lane"] == "free" and rows[0]["ok"] is False
    assert "protected repo" in rows[0]["error"]


def test_a_guard_refusal_with_only_free_rungs_still_fails():
    class FreeCallRefused(Exception):
        pass

    calls = []

    def guarded(prompt):
        calls.append("free")
        raise FreeCallRefused("protected repo")
    rungs = [Rung("free", "free:groq", guarded), Rung("free", "free:other", guarded)]
    with pytest.raises(RunnerError, match="protected repo") as info:
        ladder.run(registry.load("verifier"), "t", rungs)
    assert calls == ["free"]
    assert "guard refused this prompt" in str(info.value)


def test_rungs_skipped_is_per_instance():
    a, b = ladder.Rungs(), ladder.Rungs()
    a.skipped.append("free: x")
    assert b.skipped == []


def test_the_winning_attempt_id_matches_its_record(tmp_path):
    rows, won = [], {}
    rungs = [Rung("free", "free:groq", lambda p: "x"), Rung("cheap", "haiku", lambda p: GOOD)]
    ladder.run(registry.load("verifier"), "t", rungs, recorder=rows.append, result=won)
    assert won["lane"] == "cheap" and won["id"] == rows[1]["id"] and won["rung"] == 1
    assert rows[0]["id"] != rows[1]["id"]


def test_an_outcome_note_is_scrubbed(tmp_path):
    secret = "ghp_" + "b" * 36
    lane_records.record_outcome(tmp_path, "abc", "partial", by="overseer",
                                note="leaked " + secret, settings=_settings(tmp_path))
    raw = (tmp_path / "agents" / "lane_outcomes.jsonl").read_text(encoding="utf-8")
    assert secret not in raw and "partial" in raw


def test_a_guard_refusal_also_skips_a_paid_lane_mapped_to_a_free_pool_spec():
    # An install may map `[agents] cheap` to a spec in `[agents] free_pools`:
    # that rung is an outside free provider too, so the refused prompt must
    # not reach it; the climb goes on to the truly paid rung.
    class FreeCallRefused(Exception):
        pass

    calls = []

    def guarded(prompt):
        calls.append("free")
        raise FreeCallRefused("protected repo")
    rungs = [Rung("free", "free:groq", guarded),
             Rung("cheap", "groq/llama", lambda p: (calls.append("cheap"), GOOD)[1], free=True),
             Rung("strong", "sonnet", lambda p: (calls.append("strong"), GOOD)[1])]
    won = {}
    note = ladder.run(registry.load("verifier"), "t", rungs, result=won)
    assert calls == ["free", "strong"] and won["lane"] == "strong"
    assert note and "PASS" in note


def test_resolve_marks_a_rung_whose_spec_is_a_free_pool_provider():
    settings = SimpleNamespace(
        agents={"cheap": "groq/llama", "strong": "sonnet", "free_pools": ["groq/llama"],
                "ladder": {"verifier": ["cheap", "strong"]}},
        free={})
    rungs, _ = ladder.resolve(settings, registry.load("verifier"),
                              call_model_for=lambda s, d: (lambda p: GOOD))
    assert [(r.lane, r.free) for r in rungs] == [("cheap", True), ("strong", False)]
