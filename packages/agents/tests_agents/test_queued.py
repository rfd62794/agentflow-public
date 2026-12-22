from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import config, queue_block as qb, store
from directive_queue_mcp.scanner import queue_name as scanner_queue_name
from agentflow_agents import queued, registry
from agentflow_agents.runner import RunnerError
from tests_agents.conftest import run_git


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    return repo, tmp_path


def add_directive(repo, body_extra="", name="Why_Did_It_Die.md", status="Approved"):
    path = repo / "docs" / "directives" / name
    body = "# Why did it die\n" + body_extra + "\n" + qb.render(qb.QueueState(status, "tobor")) + "\n"
    path.write_text(body, encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    return path


def specialist_section(name="summarizer", task="Why did the run die?"):
    return f"\n## Specialist: {name}\n\n{task}\n"


def info(repo, path):
    return SimpleNamespace(repo=repo.name, path=path,
                           queue_name=scanner_queue_name(path))


def seams(**kw):
    base = dict(
        registry=registry.load,
        call_model=lambda d: (lambda prompt: "was editing\nlost credit\n check auth"),
        budget_refused=lambda: None,
        last_runs=lambda: {},
        diagnose=lambda repo, file, log: None,
        read_tail=lambda p: "LOG TAIL",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def det_load(tmp_path, command="echo QUEUE-SNAPSHOT-OK"):
    """A registry seam over a tmp defs dir holding one deterministic def, `qs`."""
    defs = tmp_path / "defs"
    defs.mkdir(exist_ok=True)
    (defs / "qs.md").write_text("# queue snapshot\n", encoding="utf-8")
    (defs / "qs.toml").write_text(
        'name = "qs"\nmodel_lane = "deterministic"\nidentity = "qs.md"\n'
        f'output = "markdown_note"\ncommand = "{command}"\nmax_minutes = 1\n',
        encoding="utf-8")
    return lambda name: registry.load(name, defs_dir=defs)


# --- routing ---------------------------------------------------------------------


def test_no_specialist_section_returns_none(ws):
    repo, _ = ws
    path = add_directive(repo)
    out = queued.dispatch(info(repo, path), store.read_state(path), seams=seams())
    assert out is None
    assert store.read_state(path).status == "Approved"


def test_a_tobor_directive_runs_the_specialist_to_review(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section())
    out = queued.dispatch(info(repo, path), store.read_state(path), seams=seams())
    assert out["status"] == "Review"
    assert out["branch"] == "directive/demorepo-why-did-it-die"

    state = store.read_state(path)
    assert state.status == "Review"
    assert "docs/notes/" in state.log[-1] and "-tobor-" in state.log[-1]

    workdir = tmp_path / "wt" / "DemoRepo--demorepo-why-did-it-die"
    note = workdir / out["note_path"]
    assert note.is_file()
    text = note.read_text(encoding="utf-8")
    assert "summarizer" in text and "was editing" in text
    # the note is committed on the directive branch, never on main
    assert run_git(repo, "rev-parse", "--verify", out["branch"])
    assert run_git(repo, "rev-list", "--count", f"main..{out['branch']}").strip() == "1"
    assert "tobor" in run_git(repo, "log", "-1", "--format=%an", out["branch"])


def test_the_task_reaches_the_model_prompt(ws):
    repo, tmp_path = ws
    seen = {}
    path = add_directive(repo, specialist_section(task="Summarize the dead run."))

    def fake_model(prompt):
        seen["prompt"] = prompt
        return "a note"

    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: fake_model))
    assert out["status"] == "Review"
    assert "Summarize the dead run." in seen["prompt"]


# --- deterministic first: a known cause never spends a model call ---------------------


def test_a_known_cause_writes_the_note_without_a_model(ws):
    repo, tmp_path = ws
    log = tmp_path / "run.log"
    log.write_text("rejected a tool call that requires confirmation\n", encoding="utf-8")
    called = []
    path = add_directive(repo, specialist_section(task=f"Log: {log}"))
    out = queued.dispatch(
        info(repo, path), store.read_state(path),
        seams=seams(call_model=lambda d: lambda p: called.append(p) or "model",
                    diagnose=lambda r, f, l: "blocked by permission policy"))
    assert out["status"] == "Review"
    assert called == []                                            # no model was spent
    note = (tmp_path / "wt" / "DemoRepo--demorepo-why-did-it-die" / out["note_path"])
    assert "known cause" in note.read_text(encoding="utf-8")
    assert "blocked by permission policy" in note.read_text(encoding="utf-8")


def test_the_last_run_record_supplies_the_log(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(task="Summarize the run."))
    seen = {}
    out = queued.dispatch(
        info(repo, path), store.read_state(path),
        seams=seams(last_runs=lambda: {("demorepo", "why_did_it_die.md"): {"log": "L"}},
                    diagnose=lambda r, f, l: seen.update(log=l) or "died at spawn"))
    assert out["status"] == "Review"
    assert seen["log"] == "L"


# --- the verifier: a finished run's report vs its log ------------------------------------


def test_a_verifier_directive_runs_to_review_with_a_verdict_note(ws):
    repo, tmp_path = ws
    path = add_directive(
        repo, specialist_section(name="verifier", task="Does the log support the report?"))
    verdict = ('{"verdict": "FLAG", "explanation": "counts do not match", '
               '"issues": ["claims 42 tests, log shows 9"]}')
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: lambda p: verdict))
    assert out["status"] == "Review"
    note = tmp_path / "wt" / "DemoRepo--demorepo-why-did-it-die" / out["note_path"]
    text = note.read_text(encoding="utf-8")
    assert "verifier" in text and "FLAG" in text
    assert "- claims 42 tests, log shows 9" in text
    # committed on the directive branch, advisory-only
    assert "advisory" in text
    assert run_git(repo, "rev-list", "--count", f"main..{out['branch']}").strip() == "1"


def test_the_verifier_gets_the_finished_runs_log_tail(ws):
    """An explicit log path in the task resolves the same way as summarizer's."""
    repo, tmp_path = ws
    log = tmp_path / "run.log"
    log.write_text("REPORT: all tests pass\n", encoding="utf-8")
    seen = {}
    path = add_directive(
        repo, specialist_section(name="verifier", task=f"Verify the report. Log: {log}"))

    def fake(prompt):
        seen["prompt"] = prompt
        return '{"verdict": "PASS", "explanation": "supported", "issues": []}'

    def tail(p):
        seen["log"] = p
        return "REPORT: all tests pass\n"

    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: fake, read_tail=tail))
    assert out["status"] == "Review"
    assert seen["log"] == str(log)
    assert "REPORT: all tests pass" in seen["prompt"]     # the tail reached the model


def test_the_verifier_falls_back_to_the_last_run_record(ws):
    repo, tmp_path = ws
    seen = {}
    path = add_directive(repo, specialist_section(name="verifier", task="Verify the run."))

    def fake(prompt):
        seen["prompt"] = prompt
        return '{"verdict": "PASS", "explanation": "ok", "issues": []}'

    out = queued.dispatch(
        info(repo, path), store.read_state(path),
        seams=seams(call_model=lambda d: fake,
                    last_runs=lambda: {("demorepo", "why_did_it_die.md"): {"log": "L"}},
                    read_tail=lambda p: f"tail of {p}"))
    assert out["status"] == "Review"
    assert "tail of L" in seen["prompt"]


def test_the_verifier_never_spends_the_deterministic_diagnosis(ws):
    """diagnose_run answers 'why did it die' — a finished run gets the model."""
    repo, tmp_path = ws
    log = tmp_path / "run.log"
    log.write_text("done\n", encoding="utf-8")
    path = add_directive(
        repo, specialist_section(name="verifier", task=f"Verify. Log: {log}"))
    called = []
    out = queued.dispatch(
        info(repo, path), store.read_state(path),
        seams=seams(call_model=lambda d: lambda p: called.append(p) or
                    '{"verdict": "FLAG", "explanation": "x", "issues": ["y"]}',
                    diagnose=lambda r, f, l: "blocked by permission policy"))
    assert out["status"] == "Review"
    assert called != []                                   # the model was asked
    note = tmp_path / "wt" / "DemoRepo--demorepo-why-did-it-die" / out["note_path"]
    assert "known cause" not in note.read_text(encoding="utf-8")


def test_a_verifier_model_failure_blocks_the_directive(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(name="verifier", task="Verify."))
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: lambda p: "not json at all"))
    assert "error" in out
    assert store.read_state(path).status == "Blocked"


# --- the deterministic lane: a command, no model, no budget gate --------------------------


def test_a_deterministic_specialist_runs_its_command(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(name="qs", task="count the queue"))
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(registry=det_load(tmp_path)))
    assert out["status"] == "Review"
    note = tmp_path / "wt" / "DemoRepo--demorepo-why-did-it-die" / out["note_path"]
    assert "QUEUE-SNAPSHOT-OK" in note.read_text(encoding="utf-8")


def test_a_deterministic_specialist_skips_model_and_budget(ws):
    """Spec D3: nothing to meter. No call_model is resolved and the budget gate
    is never asked - a refused budget and a raising seam change nothing."""
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(name="qs"))

    def no_model(d):
        raise AssertionError("no model client may be resolved on the deterministic lane")

    def no_budget():
        raise AssertionError("deterministic work is budget-exempt")

    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(registry=det_load(tmp_path),
                                      call_model=no_model,
                                      budget_refused=no_budget))
    assert out["status"] == "Review"


def test_a_deterministic_command_failure_blocks_the_directive(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(name="qs"))
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(registry=det_load(tmp_path, command="exit 7")))
    assert "error" in out and "exited 7" in out["error"]
    assert store.read_state(path).status == "Blocked"


# --- refusals before launch leave the directive Approved --------------------------------


def test_an_unknown_specialist_stays_approved(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(name="nosuch"))
    out = queued.dispatch(info(repo, path), store.read_state(path), seams=seams())
    assert "error" in out and "unknown specialist" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert not (tmp_path / "wt").exists()


def test_an_unconfigured_lane_fails_closed(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section())

    def disabled(d):
        raise RunnerError("lane 'cheap' is not configured; specialists are disabled")

    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=disabled))
    assert "error" in out and "disabled" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert not (tmp_path / "wt").exists()


def test_a_budget_refusal_stays_approved_with_the_reason(ws):
    repo, tmp_path = ws
    called = []
    path = add_directive(repo, specialist_section())
    out = queued.dispatch(
        info(repo, path), store.read_state(path),
        seams=seams(budget_refused=lambda: "groq token pool exhausted",
                    call_model=lambda d: lambda p: called.append(p) or "x"))
    assert "error" in out and "budget refused" in out["error"] and "groq" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert called == []
    assert not (tmp_path / "wt").exists()


# --- failures after launch go Blocked -----------------------------------------------


def test_an_empty_model_answer_blocks_the_directive(ws):
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section())
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: lambda p: "  "))
    assert "error" in out
    assert store.read_state(path).status == "Blocked"
    assert "empty" in store.read_state(path).log[-1]
    # the worktree stays for inspection; the branch was not removed
    assert run_git(repo, "rev-parse", "--verify", "directive/demorepo-why-did-it-die")


# --- the cheap-first ladder on the tobor lane -------------------------------------


def test_a_ladder_steps_up_on_a_contract_break_and_records_both_rungs(ws):
    from agentflow_agents.ladder import Rung
    repo, tmp_path = ws
    path = add_directive(
        repo, specialist_section(name="verifier", task="Does the log support the report?"))
    verdict = '{"verdict": "PASS", "explanation": "log shows 9 passed", "issues": []}'
    rungs = [Rung("free", "free:groq", lambda p: "it looks fine"),
             Rung("cheap", "haiku", lambda p: verdict)]
    rows = []
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: rungs,
                                      recorder=lambda: rows.append))
    assert out["status"] == "Review"
    assert [(r["lane"], r["ok"]) for r in rows] == [("free", False), ("cheap", True)]
    assert rows[1]["context"]["repo"] == repo.name
    note = tmp_path / "wt" / "DemoRepo--demorepo-why-did-it-die" / out["note_path"]
    assert f"lane record {rows[1]['id']}" in note.read_text(encoding="utf-8")


def test_a_ladder_with_every_rung_failing_blocks_the_directive(ws):
    from agentflow_agents.ladder import Rung
    repo, tmp_path = ws
    path = add_directive(repo, specialist_section(name="verifier"))
    rungs = [Rung("free", "free:groq", lambda p: "nope"), Rung("cheap", "haiku", lambda p: "no")]
    out = queued.dispatch(info(repo, path), store.read_state(path),
                          seams=seams(call_model=lambda d: rungs))
    assert out["status"] == "Blocked"
    assert "every ladder rung failed" in out["error"]
