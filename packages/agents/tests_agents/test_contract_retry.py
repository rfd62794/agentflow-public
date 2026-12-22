"""The output-contract re-ask on the native free lane (opt-in, plain pydantic).

[agents] contract_retry = 0 (the default) is today's behaviour; above 0 a
contract break re-asks the same rung with the validation error, through the
rung's own call_model, so scrub, guard and usage row hold on every attempt.
Fakes only: no network, no model, no API key. The measurement at the end runs
the fixture answers through the engine at 0 and 1 retries (the Instructor
trial measured the same: docs/notes/2026-12-13-instructor-contract-trial.md).
"""

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_agents import contract_models, contract_retry, ladder, registry, runner
from agentflow_agents.ladder import Rung
from agentflow_agents.runner import RunnerError

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "contract_retry" / "answers.json")
                      .read_text(encoding="utf-8"))["cases"]
DEFS = {"verifier_json": "verifier", "markdown_note": "summarizer"}


def _settings(tmp_path=None, providers=("groq",), **agents):
    return SimpleNamespace(agents=agents, free={"providers": list(providers)} if providers else {},
                           state_dir=str(tmp_path) if tmp_path else None,
                           secrets_file=None, name="test-install")


class Scripted:
    """A model that answers from a script: answers[i] on call i, the last repeating."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers[min(len(self.prompts), len(self.answers)) - 1]


def _definition(contract):
    d = registry.load(DEFS[contract])
    assert d.output == contract
    return d


# --- the models accept exactly what runner accepts -----------------------------------


@pytest.mark.parametrize("case", FIXTURES, ids=[c["name"] for c in FIXTURES])
def test_the_models_agree_with_runner_on_every_fixture_answer(case):
    for answer in case["answers"]:
        try:
            expected = runner.run(_definition(case["contract"]), "t", call_model=lambda p: answer)
        except RunnerError:
            expected = None
        try:
            contract_models.parse(case["contract"], answer)
            accepted = True
        except contract_models.ValidationError:
            accepted = False
        assert accepted == (expected is not None), answer
        if accepted:
            assert contract_models.render(case["contract"], answer) == expected


# --- the key: default off, malformed refused -----------------------------------------


def test_the_key_defaults_to_off_and_no_seam_is_built():
    s = _settings()
    assert contract_retry.retries(s) == 0
    assert contract_retry.seam_for(s, _definition("verifier_json"), "free") is None
    assert "off" in contract_retry.status(s)


@pytest.mark.parametrize("raw,count", [("0", 0), ("1", 1), (" 2 ", 2), (3, 3)])
def test_the_key_reads_the_string_config_load_hands_over(raw, count):
    assert contract_retry.retries(_settings(contract_retry=raw)) == count


@pytest.mark.parametrize("raw", ["one", "-1", "4", "1.5"])
def test_a_malformed_key_is_refused_not_guessed(raw):
    with pytest.raises(RunnerError, match="contract_retry"):
        contract_retry.retries(_settings(contract_retry=raw))


def test_paid_lanes_and_claude_p_free_specs_get_no_seam():
    s = _settings(contract_retry="1")
    d = _definition("verifier_json")
    for lane in ("cheap", "strong"):
        assert contract_retry.seam_for(s, d, lane) is None
    no_native = _settings(providers=(), contract_retry="1")   # free lane via `claude -p`
    assert contract_retry.seam_for(no_native, d, "free") is None
    assert contract_retry.seam_for(s, d, "free") is not None
    assert "on for native free-lane rungs" in contract_retry.status(s)


# --- key off: today's behaviour --------------------------------------------------------


def test_with_the_key_off_the_rung_is_asked_once_as_today():
    s = _settings()
    d = dataclasses.replace(_definition("markdown_note"), model_lane="free")
    model = Scripted(["", "a fine note"])
    rungs, skipped = ladder.resolve(s, d, call_model_for=lambda settings, dd: model)
    assert rungs[0].retry_contract is None and skipped == []
    with pytest.raises(RunnerError, match="empty"):
        ladder.run(d, "task", rungs)
    assert len(model.prompts) == 1                 # one ask, no re-ask: today's behaviour


# --- the re-ask seam -------------------------------------------------------------------


def test_a_contract_break_is_reasked_once_with_the_error_and_the_note_is_runners():
    d = _definition("verifier_json")
    good = '{"verdict": "pass", "explanation": "Matches the log.", "issues": ["none"]}'
    model = Scripted(["{verdict: PASS}", good])
    note = runner.run(d, "task", call_model=model,
                      retry_contract=contract_retry.reask_seam(1))
    assert note == runner.run(d, "task", call_model=lambda p: good)
    assert len(model.prompts) == 2
    first, retry = model.prompts
    assert retry.startswith(first)                       # same rung, same request
    assert "{verdict: PASS}" in retry                     # the previous answer
    assert "Invalid JSON" in retry                        # the validation error
    assert "errors.pydantic.dev" not in retry


def test_a_markdown_note_reask_does_not_ask_for_json():
    model = Scripted(["  ", "The run died in lint."])
    note = runner.run(_definition("markdown_note"), "task", call_model=model,
                      retry_contract=contract_retry.reask_seam(1))
    assert note == "The run died in lint."
    assert "empty output" in model.prompts[1] and "JSON" not in model.prompts[1].split("---")[-1]


def test_retries_run_out_with_runners_own_error():
    model = Scripted(["no json here"])
    with pytest.raises(RunnerError, match=r"no JSON object \(after 2 contract retries\)"):
        runner.run(_definition("verifier_json"), "task", call_model=model,
                   retry_contract=contract_retry.reask_seam(2))
    assert len(model.prompts) == 3


@pytest.mark.parametrize("error", ["FreeCallError", "FreeCallRefused"])
def test_a_transport_failure_or_guard_refusal_is_never_retried(error):
    from agentflow_loop import free_persona_call
    exc_type = getattr(free_persona_call, error)
    calls = []

    def call(prompt):
        calls.append(prompt)
        raise exc_type("groq: HTTP 429 - quota exceeded")

    with pytest.raises(exc_type, match="429"):
        runner.run(_definition("verifier_json"), "task", call_model=call,
                   retry_contract=contract_retry.reask_seam(3))
    assert len(calls) == 1


def test_every_attempt_crosses_the_scrub_and_writes_a_usage_row(tmp_path, monkeypatch):
    """The hard constraint, end to end through the real free_persona_call and
    client.ask: the re-ask replays an answer that echoed a token, and the
    request body still carries it masked; one usage row per attempt; the
    only network is the fake opener."""
    from agentflow_free import client
    from agentflow_loop import free_persona_call

    for var in client.KEY_VARS.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")

    token = "sk-" + "aB3xY7zQ" * 4
    replies = iter([f"I used {token} and the log is fine.",
                    '{"verdict": "PASS", "explanation": "Fine.", "issues": []}'])
    bodies = []

    class Reply:
        def __init__(self, text):
            self.text = text

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": self.text},
                                            "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 3, "completion_tokens": 4}}).encode()

    def opener(req, timeout=None):
        bodies.append(req.data.decode("utf-8"))
        return Reply(next(replies))

    monkeypatch.setattr(client.urllib.request, "urlopen", opener)
    settings = SimpleNamespace(free={"providers": ["groq"], "models": {"groq": "gq-model"}},
                               secrets_file=None, state_dir=tmp_path, agents={})
    call = free_persona_call.call_for(settings, kind="verifier")
    note = runner.run(_definition("verifier_json"), "task", call_model=call,
                      retry_contract=contract_retry.reask_seam(1))
    assert note.startswith("PASS")
    assert len(bodies) == 2 and all(token not in body for body in bodies)
    rows = [json.loads(line) for line in
            (tmp_path / "free" / "usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 and all(row["ok"] for row in rows)


def test_the_ladder_sees_only_the_rungs_final_pass():
    d = _definition("verifier_json")
    seen = []
    model = Scripted(['{"verdict": "OK"}', '{"verdict": "FLAG", "explanation": "x"}'])
    rungs = [Rung("free", "free:groq", model, retry_contract=contract_retry.reask_seam(1)),
             Rung("cheap", "haiku", lambda p: pytest.fail("the next rung ran"))]
    note = ladder.run(d, "task", rungs, recorder=seen.append)
    assert note.startswith("FLAG")
    assert [(r["lane"], r["ok"]) for r in seen] == [("free", True)]


def test_resolve_attaches_the_seam_to_the_native_free_rung_only():
    s = _settings(contract_retry="1", ladder={"verifier": ["free", "cheap"]}, cheap="haiku")
    rungs, _ = ladder.resolve(s, _definition("verifier_json"),
                              call_model_for=lambda settings, d: (lambda p: "x"))
    assert [(r.lane, r.retry_contract is not None) for r in rungs] == [("free", True),
                                                                        ("cheap", False)]


# --- measurement on the fixture answers ---------------------------------------------------


def _measure(engine):
    table = {}
    for retries in (0, 1):
        passed, calls = 0, 0
        for case in FIXTURES:
            model = Scripted(case["answers"])
            try:
                runner.run(_definition(case["contract"]), "task", call_model=model,
                           retry_contract=engine(retries))
                ok = True
            except RunnerError:
                ok = False
            assert ok == case["pass_at"][retries], (case["name"], retries)
            passed += ok
            calls += len(model.prompts)
        table[retries] = (passed, calls)
    return table


def test_measure_the_plain_pydantic_reask(capsys):
    table = _measure(contract_retry.reask_seam)
    total = len(FIXTURES)
    assert table == {0: (4, total), 1: (10, total + 9)}
    with capsys.disabled():
        print(f"\nplain re-ask: retries=0 pass {table[0][0]}/{total} calls {table[0][1]}; "
              f"retries=1 pass {table[1][0]}/{total} calls {table[1][1]}")
