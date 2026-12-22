"""Template candidates: pinned under state_dir, run as eval configs
`template:<name>` under the candidate's gated_under binding, gated against
`template:live` on the regression suite - the live file itself is never
written. suggest() ranks the template sections the last 30 days of deaths and
scope-crept verdicts named. The resume key and the paired gate both key on
the pin's digest, so a re-pin can never borrow the old pin's trials.
"""

import dataclasses
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import prompt_contract

from agentflow_loop import cli, eval_run as er, eval_tasks as et
from agentflow_loop import template_candidates as tc
from agentflow_loop import verify
from tests_loop.test_eval_run import Proc, seams
from tests_loop.test_eval_tasks import CMD, make_repo

LIVE_TEMPLATE = Path("docs") / "templates" / "directive.template.md"
NOW = datetime(2026, 10, 11, 12, 0, 0)


def _variant_body(extra: str = "") -> str:
    """Variant text register accepts: every contract invariant verbatim
    (the prompt_contract checks run at register time), plus any
    distinguishing tail the test wants."""
    return " ".join(prompt_contract.INVARIANTS) + extra + "\n"


def _candidate_files(tmp_path, prompt=None, template_text=None):
    template = tmp_path / "my-template.md"
    template.write_text(
        template_text or "# Repo: candidate\n\n## 2. Scope\n\nedited scope text\n",
        encoding="utf-8")
    prompt_path = None
    if prompt is not None:
        prompt_path = tmp_path / "my-prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")
    return template, prompt_path


def test_candidate_config(tmp_path, monkeypatch):
    """A registered candidate resolves as the eval config `template:x`: its
    pinned prompt is the trial's dispatch preamble, its pinned template stands
    in for docs/templates/directive.template.md inside the throwaway checkout,
    and the record names `template:x` over `under: devin:swe-2-high` with the
    pin's digest on it. The live template file stays untouched and stays the
    default for a non-template config."""
    template, prompt = _candidate_files(tmp_path, prompt="CANDIDATE PREAMBLE. ")
    state_dir = tmp_path / "state"
    tc.register(state_dir, tc.Candidate("x", template, prompt, "",
                                        gated_under="devin:swe-2-high"))
    live_before = (Path.cwd() / LIVE_TEMPLATE).read_text(encoding="utf-8")

    cfg = er.Config.parse("template:x")
    assert (cfg.agent, cfg.model) == ("template", "x")
    assert tc.config_for(tc.Candidate("x", template)) == "template:x"

    repo = make_repo(tmp_path)
    h, files = et.harvest(repo, "HEAD", command=CMD, runs=1,
                          seams=SimpleNamespace(git=verify._git, run=verify._run))
    et.write(tmp_path / "tasks", h, files)
    [task] = er.select(tmp_path / "tasks")

    seen = []

    def peek(cfg, text, workdir, log_path):
        seen.append({"text": text,
                     "template": (Path(workdir) / LIVE_TEMPLATE)
                     .read_text(encoding="utf-8")})
        (workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\n"
                                         "def double(x):\n    return x * 2\n",
                                         encoding="utf-8")
        return Proc(0)

    out = er.run([task], cfg, k=1, max_credits=10,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "state" / "evals",
                 seams=seams(peek), say=lambda s: None,
                 state_dir=state_dir)
    [trial] = out
    pin = tc.resolve(state_dir, "x").pin
    assert trial.config == "template:x" and trial.under == "devin:swe-2-high"
    assert trial.pin == pin
    assert seen[0]["text"].startswith("CANDIDATE PREAMBLE. ")
    assert seen[0]["template"] == "# Repo: candidate\n\n## 2. Scope\n\nedited scope text\n"
    rec = json.loads((tmp_path / "state" / "evals" / er.EVALS_FILE)
                     .read_text(encoding="utf-8").splitlines()[0])
    assert rec["config"] == "template:x" and rec["under"] == "devin:swe-2-high"
    assert rec["pin"] == pin

    # The live file is byte-identical before and after, and `template:live`
    # resolves to it - the default a non-template config already reads.
    assert (Path.cwd() / LIVE_TEMPLATE).read_text(encoding="utf-8") == live_before
    resolved_live = tc.resolve(state_dir, "live")
    assert resolved_live.template_text == live_before
    assert resolved_live.gated_under is None and resolved_live.prompt_text is None
    assert er._template_resolved(er.Config.parse("devin:swe-1.5"), state_dir) is None


def test_a_template_trial_pins_the_template_into_the_checkout(tmp_path):
    """The trial's checkout carries the candidate's template file at the live
    template's repo-relative path - a run pinned to the candidate, not to
    whatever the live file says that day."""
    template, _ = _candidate_files(tmp_path)
    state_dir = tmp_path / "state"
    tc.register(state_dir, tc.Candidate("x", template, gated_under="devin:swe-2-high"))
    repo = make_repo(tmp_path)
    h, files = et.harvest(repo, "HEAD", command=CMD, runs=1,
                          seams=SimpleNamespace(git=verify._git, run=verify._run))
    et.write(tmp_path / "tasks", h, files)
    [task] = er.select(tmp_path / "tasks")

    seen = []

    def peek(cfg, text, workdir, log_path):
        seen.append((Path(workdir) / LIVE_TEMPLATE).read_text(encoding="utf-8"))
        (workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\n"
                                         "def double(x):\n    return x * 2\n",
                                         encoding="utf-8")
        return Proc(0)

    er.run([task], er.Config.parse("template:x"), k=1, max_credits=10,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "state" / "evals",
           seams=seams(peek), say=lambda s: None, state_dir=state_dir)
    assert seen == ["# Repo: candidate\n\n## 2. Scope\n\nedited scope text\n"]


def test_resume_keys_on_the_pin(tmp_path):
    """Send-back fix 1: resume counts trials per (config, pin), not config
    alone - a re-registered candidate's edited text or a live baseline
    re-pinned under a new gated_under digests differently, so the old pin's
    trials can never stand in for the new measurement."""
    evals = tmp_path / "evals.jsonl"
    lines = [json.dumps({"task": "t1", "config": "template:x", "pin": "oldpin",
                         "resolved": True}),
             json.dumps({"task": "t1", "config": "template:x", "pin": "oldpin",
                         "resolved": True}),
             json.dumps({"task": "t1", "config": "devin:swe-2-high",
                         "resolved": True})]
    evals.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert er.recorded(evals, "template:x", pin="newpin") == {}
    assert er.recorded(evals, "template:x", pin="oldpin") == {"t1": 2}
    # A non-template config ignores pin entirely - the resume shape it always had.
    assert er.recorded(evals, "devin:swe-2-high") == {"t1": 1}


def test_register_refuses_a_promotion_note_without_gated_under(tmp_path):
    template, _ = _candidate_files(tmp_path)
    with pytest.raises(tc.CandidateError, match="gated_under"):
        tc.register(tmp_path, tc.Candidate("x", template,
                                           note="promote to live", gated_under=None))
    tc.register(tmp_path, tc.Candidate("x", template,
                                       note="promote to live",
                                       gated_under="devin:swe-2-high"))


def test_suggest_ranking():
    """Two-strike deaths and scope-crept judge verdicts name the sections;
    a single-strike death and a kept verdict count for nothing."""
    sections = ["Why this exists", "Scope", "Sandbox needs", "Rules",
                "Completion criteria", "Next phase", "Report"]
    deaths = [
        {"at": "2026-10-10T10:00", "directive": "A.md",
         "signature": "refused_confirmation",
         "note": "the directive text or its ## Sandbox needs list must change"},
        {"at": "2026-10-11T09:00", "directive": "A.md",
         "signature": "refused_confirmation",
         "note": "the directive text or its ## Sandbox needs list must change"},
        # one death only - not a strike pair, counts for nothing
        {"at": "2026-10-11T08:00", "directive": "B.md",
         "signature": "sandbox_denied_merge", "note": "the ## Rules list is wrong"},
        # outside the 30-day window even though it is A's third
        {"at": "2026-09-01T00:00", "directive": "A.md", "note": "## Sandbox needs again"},
    ]
    judge_rows = [
        {"ts": "2026-10-10T12:00", "scope": "crept",
         "evidence": "edited files beyond the Scope list"},
        {"ts": "2026-10-11T01:00", "scope": "kept",
         "evidence": "stayed inside the Scope"},
    ]
    human = [{"at": "2026-10-09T00:00",
              "note": "sent back: the Completion criteria were wrong"}]
    rows = tc.suggest(deaths, judge_rows, human, k=3, now=NOW, sections=sections)
    assert [r["section"] for r in rows] == \
        ["Sandbox needs", "Completion criteria", "Scope"]
    assert rows[0] == {"section": "Sandbox needs", "count": 2,
                       "deaths": 2, "judge": 0, "human": 0}
    assert rows[1]["human"] == 1 and rows[2]["judge"] == 1


def test_binding_flags(tmp_path):
    """Send-back fix 2: the compare is (agent, model) through Config.parse,
    over every registered pin - a `:type:persona` tail on gated_under and a
    missing model on the dispatch rows are not drift, a candidate other than
    live is checked too, and only a provable mismatch flags."""
    state_dir = tmp_path / "state"
    template, _ = _candidate_files(tmp_path)
    live_template = tmp_path / "live-template.md"
    live_template.write_text("# live\n", encoding="utf-8")
    # The live pin carries a persona suffix; the candidate binds another agent.
    tc.register(state_dir, tc.Candidate(
        "live", live_template, gated_under="devin:swe-2-high:dispatch:steady-builder"))
    tc.register(state_dir, tc.Candidate("x", template, gated_under="claude:sonnet-4"))
    rows = [{"agent": "devin", "model": "swe-2-high", "started": NOW.isoformat()},
            {"agent": "devin", "model": "swe-2-high", "started": NOW.isoformat()},
            # no model recorded: proves nothing either way, never "devin:default"
            {"agent": "devin", "started": NOW.isoformat()}]
    flags = tc.binding_flags(state_dir, rows, now=NOW)
    # live's persona tail is not a drift; x's claude binding vs a devin week is.
    assert len(flags) == 1 and "candidate 'x'" in flags[0]
    assert "claude:sonnet-4" in flags[0] and "devin:swe-2-high" in flags[0]
    # Every row model-less -> nothing provable -> no flag at all.
    assert tc.binding_flags(state_dir, [{"agent": "devin"}], now=NOW) == []
    # A model-less binding is a wildcard for its agent - 'y' never flags here.
    tc.register(state_dir, tc.Candidate("y", template, gated_under="devin"))
    flags = tc.binding_flags(state_dir, rows, now=NOW)
    assert not any("'y'" in f for f in flags)


def test_gate_is_readonly(tmp_path, monkeypatch, capsys):
    """`eval template gate` runs the regression suite for template:live and
    template:x under the eval allowance, prints the paired result, and never
    touches the live template file."""
    template, _ = _candidate_files(tmp_path)
    state_dir = tmp_path / "state"
    tc.register(state_dir, tc.Candidate("x", template, gated_under="devin:swe-2-high"))
    live_before = (Path.cwd() / LIVE_TEMPLATE).read_text(encoding="utf-8")

    monkeypatch.setattr(tc, "_state_dir", lambda: state_dir)
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(budget={}))
    monkeypatch.setattr(er, "select",
                        lambda *a, **k: [{"id": "task-one", "repo": ""}])
    monkeypatch.setattr("agentflow_loop.scorecard.workspace", lambda *a: tmp_path)

    ran = []

    def fake_run(tasks, cfg, *, out_dir, **kw):
        ran.append(str(cfg))
        trial = er.Trial(task="task-one", config=str(cfg), trial=1,
                         pin=tc.resolve(state_dir, cfg.model).pin,
                         resolved=True, ts=NOW.isoformat())
        er.append(Path(out_dir) / er.EVALS_FILE, trial)
        return [trial]

    monkeypatch.setattr(er, "run", fake_run)

    assert cli.main(["eval", "template", "gate", "x",
                     "--out", str(tmp_path / "evals"),
                     "--tasks", str(tmp_path / "tasks"),
                     "--workspace", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "template:x vs template:live" in out and "gate: PASS" in out
    assert ran == ["template:live", "template:x"]
    # The baseline was pinned under the candidate's own gated_under, and the
    # live repo file is byte-identical - the gate is read-only on it.
    meta = tc.load_meta(state_dir / "template-candidates" / "live")
    assert meta["gated_under"] == "devin:swe-2-high"
    assert (Path.cwd() / LIVE_TEMPLATE).read_text(encoding="utf-8") == live_before


def test_gate_ignores_trials_from_an_old_pin(tmp_path, monkeypatch, capsys):
    """Send-back fix 1, gate side: a trial recorded under a stale pin (a
    re-registered candidate or a baseline re-pinned under another model) is
    excluded from the paired compare, not mixed into it."""
    template, _ = _candidate_files(tmp_path)
    state_dir = tmp_path / "state"
    tc.register(state_dir, tc.Candidate("x", template, gated_under="devin:swe-2-high"))
    monkeypatch.setattr(tc, "_state_dir", lambda: state_dir)
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(budget={}))
    monkeypatch.setattr(er, "select",
                        lambda *a, **k: [{"id": "task-one", "repo": ""}])
    monkeypatch.setattr("agentflow_loop.scorecard.workspace", lambda *a: tmp_path)

    out_dir = tmp_path / "evals"
    # A trial from an OLD pin of template:x, unresolved - if it counted, the
    # paired compare would read a regression that belongs to another pin.
    er.append(out_dir / er.EVALS_FILE,
              er.Trial(task="task-one", config="template:x", trial=1,
                       pin="stale-pin", resolved=False, ts=NOW.isoformat()))

    def fake_run(tasks, cfg, *, out_dir, **kw):
        trial = er.Trial(task="task-one", config=str(cfg), trial=1,
                         pin=tc.resolve(state_dir, cfg.model).pin,
                         resolved=True, ts=NOW.isoformat())
        er.append(Path(out_dir) / er.EVALS_FILE, trial)
        return [trial]

    monkeypatch.setattr(er, "run", fake_run)
    assert cli.main(["eval", "template", "gate", "x",
                     "--out", str(out_dir), "--tasks", str(tmp_path / "tasks"),
                     "--workspace", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "gate: PASS" in out


def test_cli_suggest_prints_the_ranking(tmp_path, monkeypatch, capsys):
    """The real `agentflow eval template suggest` path over seeded ledgers."""
    state_dir = tmp_path / "state"
    # suggest() windows the last WINDOW_DAYS off the real clock, so the
    # seeded rows must be relative to now - fixed dates rot out of the
    # window (NOW above did, once real time passed it by 30 days).
    recent = (datetime.now() - timedelta(days=1)).isoformat()
    deaths = state_dir / "dispatch_logs" / "death_events.jsonl"
    deaths.parent.mkdir(parents=True)
    deaths.write_text("\n".join(json.dumps(r) for r in [
        {"at": recent, "directive": "A.md",
         "note": "the ## Sandbox needs list must change"},
        {"at": recent, "directive": "A.md",
         "note": "the ## Sandbox needs list must change"},
    ]) + "\n", encoding="utf-8")
    (state_dir / "evals").mkdir(parents=True)
    (state_dir / "evals" / "judge.jsonl").write_text(
        json.dumps({"ts": recent, "scope": "crept",
                    "evidence": "wandered past the Scope"}) + "\n",
        encoding="utf-8")
    monkeypatch.setattr(tc, "_state_dir", lambda: state_dir)
    assert cli.main(["eval", "template", "suggest"]) == 0
    out = capsys.readouterr().out
    assert "## Sandbox needs: 2" in out and "## Scope: 1" in out


def test_variant_lane_binding(tmp_path):
    """A variant pins beside the template only under the lane its gated_under
    encodes: haiku.md binds under claude:haiku (or the slug spelling the same
    lane) and is refused under claude:sonnet or a devin model - a variant
    promoted to a lane it was not gated under is the transfer trap."""
    template, _ = _candidate_files(tmp_path)
    variant = tmp_path / "haiku.md"
    variant.write_text(_variant_body(), encoding="utf-8")
    state_dir = tmp_path / "state"

    dest = tc.register(state_dir, tc.Candidate(
        "x", template, gated_under="claude:haiku", variant_path=variant))
    assert (dest / "variant.md").read_text(encoding="utf-8") == _variant_body()
    meta = tc.load_meta(dest)
    assert meta["gated_under"] == "claude:haiku"
    assert meta["variant_lane"] == "haiku"
    assert tc.resolve(state_dir, "x").variant_text == _variant_body()

    # The slug spelling the same lane binds identically - claude_lane_for
    # normalises it before the filename's lane is compared.
    dest = tc.register(state_dir, tc.Candidate(
        "y", template, gated_under="claude:claude-haiku-4-5-20251001",
        variant_path=variant))
    assert tc.load_meta(dest)["variant_lane"] == "haiku"

    # A different lane - or no binding at all - refuses before anything pins.
    with pytest.raises(tc.CandidateError, match="lane"):
        tc.register(state_dir, tc.Candidate(
            "z", template, gated_under="claude:sonnet", variant_path=variant))
    with pytest.raises(tc.CandidateError, match="lane"):
        tc.register(state_dir, tc.Candidate(
            "z", template, gated_under="devin:swe-2-high",
            variant_path=variant))
    with pytest.raises(tc.CandidateError, match="gated_under"):
        tc.register(state_dir, tc.Candidate(
            "z", template, variant_path=variant))
    assert not (state_dir / "template-candidates" / "z").exists()


def test_register_refuses_a_broken_variant(tmp_path):
    """Send-back fix: register ran only the lane binding, so a variant
    dispatch itself would refuse - empty, non-UTF-8, over the 64 KB cap, or
    missing an invariant - still pinned: a candidate that could never run.
    Register now applies prompt_contract's checks up front and refuses
    before anything is written."""
    template, _ = _candidate_files(tmp_path)
    state_dir = tmp_path / "state"
    variant = tmp_path / "haiku.md"

    def register_variant():
        return tc.register(state_dir, tc.Candidate(
            "x", template, gated_under="claude:haiku", variant_path=variant))

    # A body the lane binds but the contract refuses: no invariant block.
    variant.write_text("the haiku rules body\n", encoding="utf-8")
    with pytest.raises(tc.CandidateError, match="invariant"):
        register_variant()

    # Empty: nothing to splice, nothing to check invariants against.
    variant.write_text("", encoding="utf-8")
    with pytest.raises(tc.CandidateError, match="empty"):
        register_variant()

    # Not UTF-8 at all.
    variant.write_bytes(b"\xff\xfe\x00\x01" + b"x" * 64)
    with pytest.raises(tc.CandidateError, match="UTF-8"):
        register_variant()

    # Over the 64 KB cap: refused before a byte is read in.
    variant.write_text(_variant_body() + "x" * (70 * 1024), encoding="utf-8")
    with pytest.raises(tc.CandidateError, match="byte"):
        register_variant()

    # None of them pinned anything.
    assert not (state_dir / "template-candidates" / "x").exists()

    # A good variant still registers - the checks are a gate, not a wall.
    variant.write_text(_variant_body(), encoding="utf-8")
    assert register_variant().is_dir()


def test_re_registering_only_the_variant_changes_the_pin(tmp_path):
    """Send-back fix: the pin digests variant_text alongside the template,
    prompt and gated_under - a re-register that edits only the variant is a
    different measurement, and resume never counts the trials the old pin
    recorded toward it. Re-registering with no --variant drops the pin's
    variant (and moves the pin again), like --prompt already does."""
    template, _ = _candidate_files(tmp_path)
    variant = tmp_path / "haiku.md"
    variant.write_text(_variant_body(" v1"), encoding="utf-8")
    state_dir = tmp_path / "state"
    tc.register(state_dir, tc.Candidate(
        "x", template, gated_under="claude:haiku", variant_path=variant))
    pin_v1 = tc.resolve(state_dir, "x").pin

    # A trial recorded under v1's pin - the shape evals.jsonl rows carry.
    evals = tmp_path / "evals.jsonl"
    evals.write_text(json.dumps({"task": "t1", "config": "template:x",
                                 "pin": pin_v1, "resolved": True}) + "\n",
                     encoding="utf-8")

    # Same name, same template, same gated_under - only the variant moves.
    variant.write_text(_variant_body(" v2"), encoding="utf-8")
    tc.register(state_dir, tc.Candidate(
        "x", template, gated_under="claude:haiku", variant_path=variant))
    pin_v2 = tc.resolve(state_dir, "x").pin
    assert pin_v2 != pin_v1
    # Resume keys on the pin: v1's trial is invisible to v2's measurement.
    assert er.recorded(evals, "template:x", pin=pin_v2) == {}
    assert er.recorded(evals, "template:x", pin=pin_v1) == {"t1": 1}

    # A re-register without --variant drops the old variant outright - the
    # pin moves again rather than silently keeping v2's rules body.
    tc.register(state_dir, tc.Candidate(
        "x", template, gated_under="claude:haiku"))
    resolved = tc.resolve(state_dir, "x")
    assert resolved.variant_text is None and resolved.pin != pin_v2


def test_no_variant_pin_is_the_legacy_digest():
    """Send-back fix: a resolve that carries no variant must digest to the
    exact pin the pre-variant code produced - the resume/gate key standing
    trials were recorded under. `variant_text or ""` in the payload changed
    every no-variant pin; the field joins only when truthy."""
    resolved = tc.Resolved(name="x", gated_under="devin:swe-2-high",
                           template_text="tmpl text",
                           prompt_text="prompt text",
                           template_relpath=LIVE_TEMPLATE.as_posix(),
                           registered=True)
    # sha256("devin:swe-2-high\x00tmpl text\x00prompt text")[:12] - the value
    # pins produced before the variant slot existed.
    assert resolved.pin == "bf05a2229f29"
    # A variant on the same resolve still moves the pin - and an empty-string
    # variant behaves like no variant at all, not like a fifth field.
    with_variant = dataclasses.replace(resolved,
                                       variant_text="the haiku rules body")
    assert with_variant.pin != resolved.pin
    empty_variant = dataclasses.replace(resolved, variant_text="")
    assert empty_variant.pin == resolved.pin


def test_suggest_tools(tmp_path):
    """--tools ranks the tools the last 30 days of refused calls named:
    rows naming no tool (the run_record fallback) never count, rows older
    than the window never count, and a known name shows its docstring's
    first line - a ranking to edit from, never an edit."""
    rows = [
        {"at": NOW.isoformat(), "tool": "set_directive_status"},
        {"at": "2026-10-01T00:00", "tool": "set_directive_status"},
        {"at": NOW.isoformat(), "tool": "mark_done"},
        # the fallback row shape - a refusal whose call was never captured
        {"at": NOW.isoformat(), "tool": None, "described": "a tool call"},
        # outside the 30-day window - counted for nothing
        {"at": "2026-08-01T00:00", "tool": "mark_done"},
        "not-a-dict",
    ]
    ranked = tc.suggest_tools(
        rows, now=NOW,
        tools={"set_directive_status": "Move a directive's queue status."})
    assert [r["tool"] for r in ranked] == ["set_directive_status", "mark_done"]
    assert ranked[0] == {"tool": "set_directive_status", "count": 2,
                         "doc": "Move a directive's queue status."}
    assert ranked[1]["count"] == 1 and ranked[1]["doc"] == ""
    assert tc.suggest_tools([], now=NOW) == []


def test_cli_suggest_tools(tmp_path, monkeypatch, capsys):
    """The real `agentflow eval template suggest --tools` path over an
    injected refused_calls.jsonl: ranked counts, docstring first lines where
    the server's registry knows the tool."""
    ledger = tmp_path / "refused_calls.jsonl"
    now = datetime.now().isoformat(timespec="seconds")
    ledger.write_text("\n".join(json.dumps(r) for r in [
        {"at": now, "tool": "mark_done"},
        {"at": now, "tool": "mark_done"},
        {"at": now, "tool": "notes"},
        {"at": now, "tool": None},
        {"at": "2000-01-01T00:00", "tool": "whoami"},
    ]) + "\n", encoding="utf-8")
    assert cli.main(["eval", "template", "suggest", "--tools",
                     "--refusals", str(ledger)]) == 0
    out = capsys.readouterr().out
    assert "mark_done: 2" in out and "notes: 1" in out
    assert "whoami" not in out
