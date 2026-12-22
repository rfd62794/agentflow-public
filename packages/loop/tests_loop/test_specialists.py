import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import specialists

NOW = datetime(2026, 9, 21, 10, 0)


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", brief_file=sd / "brief.md",
                protected=frozenset(),
                specialist="some.module:Spec",
                specialists={"enabled": True, "max_per_day": 12})
    base.update(kw)
    return SimpleNamespace(**base)


class Fake:
    """A specialist plug-in double: ask() returns queued (ok, answer) pairs."""

    def __init__(self, *answers):
        self.calls = []
        self._answers = list(answers)

    def ask(self, kind, text):
        self.calls.append((kind, text))
        if self._answers:
            return self._answers.pop(0)
        return True, "PASS"


def directive(repo="R", file="X.md", status="In progress", branch="directive/r-x"):
    return SimpleNamespace(repo=repo, path=Path(file), queue_label=status, branch=branch)


def run_record(pid=42, log="run.log"):
    return {"repo": "R", "file": "X.md", "pid": pid, "proc_started": 1.0,
            "started": NOW.isoformat(), "log": log}


def seams(agent=None, **kw):
    base = dict(
        specialist=lambda settings: agent if agent is not None else Fake(),
        budget_ok=lambda settings: True,
        directives=lambda: [],
        last_runs=lambda: {},
        pid_alive=lambda pid, proc_started=None: False,
        read_tail=lambda path, n=3000: "LOG TAIL",
        notify=lambda text: None,
        brief=lambda text: None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def state_file(st_):
    return st_.state_dir / "specialists.json"


def seed_state(st_, **fields):
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    state = {"done": {}, "day": NOW.date().isoformat(), "count": 0}
    state.update(fields)
    state_file(st_).write_text(json.dumps(state), encoding="utf-8")


def read_state(st_):
    return json.loads(state_file(st_).read_text(encoding="utf-8"))


# --- the gates -----------------------------------------------------------------


def test_skips_when_no_specialist_is_configured(tmp_path):
    built = []
    out = specialists.run(s(tmp_path, specialist=""), NOW,
                          seams=seams(specialist=lambda st: built.append(1) or Fake()))
    assert "skipped" in out and built == []


def test_skips_when_the_budget_says_no(tmp_path):
    built = []
    out = specialists.run(s(tmp_path), NOW,
                          seams=seams(budget_ok=lambda st: False,
                                      specialist=lambda st: built.append(1) or Fake()))
    assert "skipped" in out and built == []


def test_skips_at_the_daily_cap(tmp_path):
    st_ = s(tmp_path)
    seed_state(st_, count=12)
    agent = Fake()
    out = specialists.run(st_, NOW, seams=seams(agent, directives=lambda: [directive()]))
    assert "skipped" in out and agent.calls == []


def test_the_cap_resets_when_the_day_changes(tmp_path):
    st_ = s(tmp_path)
    seed_state(st_, day=(NOW - timedelta(days=1)).date().isoformat(), count=12)
    agent = Fake()
    out = specialists.run(st_, NOW, seams=seams(
        agent, directives=lambda: [directive()],
        last_runs=lambda: {("r", "x.md"): run_record()}))
    assert out["summarized"] == ["R/X.md"] and len(agent.calls) == 1
    assert read_state(st_)["count"] == 1


def test_a_corrupt_state_file_is_treated_as_fresh(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    state_file(st_).write_text("{not json", encoding="utf-8")
    out = specialists.run(st_, NOW, seams=seams())
    assert out == {"summarized": [], "verified": [], "flags": [], "failed": []}


# --- summarize dead runs ---------------------------------------------------------


def test_a_dead_run_is_summarized_once_not_twice(tmp_path):
    st_ = s(tmp_path)
    briefs = []
    agent = Fake((True, "Editing foo.py\nthen the credit ran out"))
    sm = seams(agent, directives=lambda: [directive()],
               last_runs=lambda: {("r", "x.md"): run_record()},
               brief=lambda text: briefs.append(text))
    out = specialists.run(st_, NOW, seams=sm)
    assert out["summarized"] == ["R/X.md"]
    kind, prompt = agent.calls[0]
    assert kind == "summarize" and "run died" in prompt and "LOG TAIL" in prompt
    assert briefs == ["R/X.md died: Editing foo.py"]
    assert read_state(st_)["done"] == {"summarize:R/X.md:42": NOW.isoformat()}

    out = specialists.run(st_, NOW + timedelta(minutes=5), seams=sm)
    assert out["summarized"] == [] and len(agent.calls) == 1     # the key was recorded


def test_a_live_run_is_ignored(tmp_path):
    agent = Fake()
    out = specialists.run(s(tmp_path), NOW, seams=seams(
        agent, directives=lambda: [directive()],
        last_runs=lambda: {("r", "x.md"): run_record()},
        pid_alive=lambda pid, proc_started=None: True))
    assert out["summarized"] == [] and agent.calls == []


def test_a_dead_run_without_a_run_record_is_ignored(tmp_path):
    agent = Fake()
    out = specialists.run(s(tmp_path), NOW,
                          seams=seams(agent, directives=lambda: [directive()]))
    assert out["summarized"] == [] and agent.calls == []


# --- verify reviews ----------------------------------------------------------------


def test_a_review_directive_is_verified_once_per_branch(tmp_path):
    st_ = s(tmp_path)
    notes = []
    agent = Fake((True, "PASS"), (True, "PASS"))
    d = directive(status="Review", branch="b1")
    sm = seams(agent, directives=lambda: [d],
               last_runs=lambda: {("r", "x.md"): run_record()},
               notify=lambda text: notes.append(text))
    out = specialists.run(st_, NOW, seams=sm)
    assert out["verified"] == ["R/X.md"] and out["flags"] == []
    kind, prompt = agent.calls[0]
    assert kind == "verify" and "Answer PASS" in prompt and "LOG TAIL" in prompt
    assert notes == []                                            # PASS never notifies

    out = specialists.run(st_, NOW + timedelta(minutes=5), seams=sm)
    assert out["verified"] == [] and len(agent.calls) == 1

    d.branch = "b2"                                               # a new branch re-verifies
    out = specialists.run(st_, NOW + timedelta(minutes=10), seams=sm)
    assert out["verified"] == ["R/X.md"] and len(agent.calls) == 2
    assert "verify:R/X.md:b2" in read_state(st_)["done"]


def test_a_review_without_a_log_is_skipped(tmp_path):
    agent = Fake()
    run = run_record()
    run["log"] = ""
    out = specialists.run(s(tmp_path), NOW, seams=seams(
        agent, directives=lambda: [directive(status="Review")],
        last_runs=lambda: {("r", "x.md"): run}))
    assert out["verified"] == [] and agent.calls == []


def test_a_flag_notifies_once(tmp_path):
    st_ = s(tmp_path)
    notes = []
    agent = Fake((True, "FLAG claims 40 tests passed; the log shows a collection error"))
    sm = seams(agent, directives=lambda: [directive(status="Review")],
               last_runs=lambda: {("r", "x.md"): run_record()},
               notify=lambda text: notes.append(text))
    out = specialists.run(st_, NOW, seams=sm)
    assert out["flags"] == ["R/X.md"] and out["verified"] == ["R/X.md"]
    assert len(notes) == 1 and "verifier flagged R/X.md" in notes[0] \
        and "FLAG claims 40 tests passed" in notes[0]

    specialists.run(st_, NOW + timedelta(minutes=5), seams=sm)
    assert len(notes) == 1 and len(agent.calls) == 1              # still once


# --- counting and notes ------------------------------------------------------------


def test_a_failed_ask_is_recorded_and_counted(tmp_path):
    st_ = s(tmp_path)
    agent = Fake((False, "model offline"))
    sm = seams(agent, directives=lambda: [directive()],
               last_runs=lambda: {("r", "x.md"): run_record()})
    out = specialists.run(st_, NOW, seams=sm)
    assert out["failed"] == ["R/X.md"] and out["summarized"] == []
    state = read_state(st_)
    assert state["count"] == 1 and "summarize:R/X.md:42" in state["done"]

    out = specialists.run(st_, NOW + timedelta(minutes=5), seams=sm)
    assert len(agent.calls) == 1                                  # no retry storm


def test_the_cap_stops_asks_mid_pass(tmp_path):
    st_ = s(tmp_path, specialists={"enabled": True, "max_per_day": 1})
    agent = Fake((True, "one"), (True, "two"))
    two = [directive(file="A.md"), directive(file="B.md")]
    sm = seams(agent, directives=lambda: two,
               last_runs=lambda: {("r", "a.md"): run_record(), ("r", "b.md"): run_record()})
    out = specialists.run(st_, NOW, seams=sm)
    assert len(agent.calls) == 1 and len(out["summarized"]) == 1


def test_notes_land_in_state_dir_specialists(tmp_path):
    st_ = s(tmp_path)
    agent = Fake((True, "was frobbing the widget\nthen exited"))
    specialists.run(st_, NOW, seams=seams(
        agent, directives=lambda: [directive(repo="Repo", file="Fix_It.md")],
        last_runs=lambda: {("repo", "fix_it.md"): run_record()}))
    note = st_.state_dir / "specialists" / f"{NOW:%Y-%m-%d}-summarize-Repo-Fix_It.md"
    text = note.read_text(encoding="utf-8")
    assert text.startswith(f"# summarize: Repo/Fix_It.md ({NOW.isoformat()}) - advisory, from Tobor")
    assert "was frobbing the widget" in text


def test_a_known_cause_is_summarized_without_asking_a_model(tmp_path):
    from types import SimpleNamespace
    from agentflow_loop import specialists
    asked = []
    s = SimpleNamespace(state_dir=tmp_path, specialist="x:Y", specialists={"enabled": True, "max_per_day": 1},
                        brief_file=tmp_path / "brief.md", log_file=tmp_path / "agentflow.log")
    d = SimpleNamespace(repo="R", path=tmp_path / "X.md", queue_label="In progress",
                        explicit_status="In progress", branch="b")
    seams = SimpleNamespace(
        specialist=lambda st: SimpleNamespace(ask=lambda k, t: asked.append(k) or (True, "model")),
        budget_ok=lambda st: True, directives=lambda: [d], last_runs=lambda: {("r", "x.md"): {"pid": 7, "log": "L"}},
        pid_alive=lambda pid, proc_started=None: False, read_tail=lambda p, n=3000: "tail", notify=lambda t: None,
        brief=lambda t: None, diagnose=lambda repo, file, log: "refused a tool call that needed confirmation")
    out = specialists.run(s, seams=seams)
    assert out["summarized"] == ["R/X.md"] and asked == []


def test_a_known_refusal_names_the_command_without_asking_a_model(tmp_path):
    st_ = s(tmp_path)
    briefs, seen = [], {}
    agent = Fake()
    sm = seams(agent, directives=lambda: [directive()],
               last_runs=lambda: {("r", "x.md"): run_record()},
               brief=lambda t: briefs.append(t),
               diagnose=lambda repo, file, log: seen.update(args=(repo, file, log))
                   or "refused: exec uv pip install x: Rejected")
    out = specialists.run(st_, NOW, seams=sm)
    assert out["summarized"] == ["R/X.md"] and agent.calls == []
    assert seen["args"] == ("R", "X.md", "run.log")     # repo and file reach the diagnose seam
    assert "uv pip install x" in briefs[0]


# --- scheduled jobs ------------------------------------------------------------


def job(**kw):
    base = {"daily_at": "07:30", "command": ["fake", "cmd"], "kind": "research",
            "prompt": "Judge this:\n{output}"}
    base.update(kw)
    return base


def jobbed(tmp_path, *names, **kw):
    """Settings with a [specialists.jobs] table; kw overrides go to every job."""
    return s(tmp_path, specialists={"enabled": True, "max_per_day": 12,
                                    "jobs": {n: job(**kw) for n in names}})


def test_no_jobs_configured_is_a_no_op(tmp_path):
    out = specialists.scheduled(s(tmp_path), NOW, seams=seams())
    assert out == {"ran": [], "skipped": [], "failed": []}


def test_a_job_is_not_due_before_its_daily_at(tmp_path):
    ran = []
    st_ = jobbed(tmp_path, "radar")
    out = specialists.scheduled(st_, NOW.replace(hour=7, minute=0),
                                seams=seams(run_command=lambda c, t: ran.append(c) or (0, "x")))
    assert out == {"ran": [], "skipped": [], "failed": []} and ran == []


def test_a_due_job_runs_once_a_day(tmp_path):
    st_ = jobbed(tmp_path, "radar")
    notes = []
    agent = Fake((True, "two worth a look"), (True, "tomorrow's answer"))
    sm = seams(agent, run_command=lambda c, t: (0, "CANDIDATE LIST"),
               notify=lambda text: notes.append(text))
    out = specialists.scheduled(st_, NOW, seams=sm)
    assert out["ran"] == ["radar"] and "two worth a look" in notes[0]
    kind, prompt = agent.calls[0]
    assert kind == "research" and "CANDIDATE LIST" in prompt
    assert read_state(st_)["jobs"] == {"radar": NOW.date().isoformat()}

    out = specialists.scheduled(st_, NOW + timedelta(hours=2), seams=sm)
    assert out["ran"] == [] and len(agent.calls) == 1 and len(notes) == 1

    out = specialists.scheduled(st_, NOW + timedelta(days=1), seams=sm)
    assert out["ran"] == ["radar"] and len(agent.calls) == 2 and len(notes) == 2


def test_a_skip_if_match_never_asks(tmp_path):
    st_ = jobbed(tmp_path, "radar", skip_if="NO_CANDIDATES")
    agent = Fake()
    out = specialists.scheduled(st_, NOW,
                                seams=seams(agent, run_command=lambda c, t: (0, " NO_CANDIDATES\n")))
    assert out["ran"] == ["radar"] and agent.calls == []
    assert read_state(st_)["jobs"]["radar"] == NOW.date().isoformat()


def test_a_silent_reply_sends_nothing(tmp_path):
    st_ = jobbed(tmp_path, "radar", silent_reply="NO_REPLY")
    notes = []
    agent = Fake((True, "  NO_REPLY "))
    out = specialists.scheduled(st_, NOW, seams=seams(
        agent, run_command=lambda c, t: (0, "OUTPUT"), notify=lambda t: notes.append(t)))
    assert out["ran"] == ["radar"] and len(agent.calls) == 1 and notes == []
    assert read_state(st_)["jobs"]["radar"] == NOW.date().isoformat()


def test_a_real_answer_is_notified_and_noted(tmp_path):
    st_ = jobbed(tmp_path, "radar")
    notes = []
    agent = Fake((True, "apply to these two"))
    out = specialists.scheduled(st_, NOW, seams=seams(
        agent, run_command=lambda c, t: (0, "OUTPUT"), notify=lambda t: notes.append(t)))
    assert out["ran"] == ["radar"] and "apply to these two" in notes[0]
    note = st_.state_dir / "specialists" / f"{NOW:%Y-%m-%d}-job-radar.md"
    assert "apply to these two" in note.read_text(encoding="utf-8")
    assert read_state(st_)["count"] == 1                          # the ask counts toward the cap


def test_a_failed_command_notifies_once_and_marks_the_day(tmp_path):
    st_ = jobbed(tmp_path, "radar")
    notes = []
    agent = Fake()
    sm = seams(agent, run_command=lambda c, t: (2, "boom"), notify=lambda t: notes.append(t))
    out = specialists.scheduled(st_, NOW, seams=sm)
    assert out["failed"] == ["radar"] and "radar" in notes[0] and "exited 2" in notes[0]
    assert agent.calls == []
    assert read_state(st_)["jobs"]["radar"] == NOW.date().isoformat()

    specialists.scheduled(st_, NOW + timedelta(hours=1), seams=sm)
    assert len(notes) == 1                                        # still once


def test_a_failed_ask_notifies_once_and_marks_the_day(tmp_path):
    st_ = jobbed(tmp_path, "radar")
    notes = []
    agent = Fake((False, "model offline"))
    sm = seams(agent, run_command=lambda c, t: (0, "OUTPUT"), notify=lambda t: notes.append(t))
    out = specialists.scheduled(st_, NOW, seams=sm)
    assert out["failed"] == ["radar"] and "radar" in notes[0] and "model offline" in notes[0]
    state = read_state(st_)
    assert state["jobs"]["radar"] == NOW.date().isoformat() and state["count"] == 1

    specialists.scheduled(st_, NOW + timedelta(hours=1), seams=sm)
    assert len(notes) == 1 and len(agent.calls) == 1              # no retry storm


def test_a_budget_refusal_leaves_the_job_due(tmp_path):
    st_ = jobbed(tmp_path, "radar", silent_reply="NO_REPLY")
    seed_state(st_)
    ran = []
    out = specialists.scheduled(st_, NOW, seams=seams(
        budget_ok=lambda st: False, run_command=lambda c, t: ran.append(c) or (0, "x")))
    assert out["skipped"] == ["radar"] and ran == []
    assert read_state(st_).get("jobs", {}) == {}                  # the day was not recorded

    agent = Fake((True, "NO_REPLY"))
    out = specialists.scheduled(st_, NOW + timedelta(hours=1),     # budget back: still runs today
                                seams=seams(agent, run_command=lambda c, t: (0, "x")))
    assert out["ran"] == ["radar"] and len(agent.calls) == 1


def test_the_daily_cap_leaves_the_job_due(tmp_path):
    st_ = s(tmp_path, specialists={"enabled": True, "max_per_day": 1,
                                   "jobs": {"radar": job()}})
    seed_state(st_, count=1)
    ran = []
    out = specialists.scheduled(st_, NOW,
                                seams=seams(run_command=lambda c, t: ran.append(c) or (0, "x")))
    assert out["skipped"] == ["radar"] and ran == []
    assert read_state(st_).get("jobs", {}) == {}


def test_a_weekday_qualified_job_is_due_only_on_that_weekday(tmp_path):
    """daily_at 'sat 07:30' is a weekly job: due the first flow at or after
    that time on that weekday only. A bare 'HH:MM' stays daily."""
    st_ = jobbed(tmp_path, "weekly", daily_at="sat 07:30")
    ran = []
    sm = seams(run_command=lambda c, t: ran.append(c) or (0, "x"))
    assert NOW.weekday() == 0                              # NOW is a Monday
    out = specialists.scheduled(st_, NOW, seams=sm)
    assert out == {"ran": [], "skipped": [], "failed": []} and ran == []
    saturday = NOW + timedelta(days=5)
    assert saturday.weekday() == 5
    out = specialists.scheduled(st_, saturday.replace(hour=7, minute=0), seams=sm)
    assert out["ran"] == [] and ran == []                  # before 07:30: not yet
    agent = Fake((True, "read them"))
    out = specialists.scheduled(st_, saturday,
                                seams=seams(agent, run_command=lambda c, t: (0, "x")))
    assert out["ran"] == ["weekly"] and agent.calls != []


# --- the native [free] backend (F5) ------------------------------------------


def test_default_seams_wires_the_resolver(tmp_path):
    sm = specialists.default_seams(s(tmp_path), NOW)
    assert sm.specialist is specialists._resolve_specialist


def test_resolve_prefers_the_plug_in_when_one_is_set(tmp_path, monkeypatch):
    built = []
    monkeypatch.setattr(specialists.plugins, "build",
                        lambda spec, st: built.append(spec) or Fake())
    specialists._resolve_specialist(s(tmp_path, free={"providers": ["openrouter"]}))
    assert built == ["some.module:Spec"]       # explicit opt-in always wins, even over [free]


def test_resolve_uses_the_native_lane_when_free_is_configured(tmp_path):
    agent = specialists._resolve_specialist(
        s(tmp_path, specialist="", free={"providers": ["openrouter"]}))
    assert isinstance(agent, specialists._NativeSpecialist)


def test_resolve_falls_through_to_the_plug_in_builder_when_neither_is_set(tmp_path, monkeypatch):
    built = []
    monkeypatch.setattr(specialists.plugins, "build",
                        lambda spec, st: built.append(spec) or Fake())
    specialists._resolve_specialist(s(tmp_path, specialist=""))
    assert built == [""]              # unchanged: today's plugins.build("", s) failure mode


def test_resolve_falls_through_when_free_has_only_the_code_agent_lane(tmp_path, monkeypatch):
    """A [free] carrying only the free-code-agent lane's keys (code_models,
    aider_bin, no providers) never opted into the native lane: the resolver
    falls through to plugins.build rather than routing to _NativeSpecialist,
    whose client.ask would report "not configured" on an install that simply
    never meant to configure it."""
    built = []
    monkeypatch.setattr(specialists.plugins, "build",
                        lambda spec, st: built.append(spec) or Fake())
    agent = specialists._resolve_specialist(
        s(tmp_path, specialist="",
          free={"code_models": ["gemini/gemini-3.8-flash"], "aider_bin": "aider"}))
    assert built == [""]
    assert not isinstance(agent, specialists._NativeSpecialist)


def test_native_specialist_adapts_client_ask_to_the_plug_in_shape(tmp_path, monkeypatch):
    from agentflow_free import client
    from agentflow_loop import doctor
    seen = []

    def fake_ask(lane_cfg, prompt, *, kind, **kw):
        seen.append((lane_cfg, prompt, kind, kw))
        return True, "the answer", {"provider": "openrouter"}

    monkeypatch.setattr(client, "ask", fake_ask)
    st_ = s(tmp_path, specialist="", free={"providers": ["openrouter"]})
    ok, answer = specialists._NativeSpecialist(st_).ask("verify", "look at this")
    assert (ok, answer) == (True, "the answer")
    [(lane_cfg, prompt, kind, kw)] = seen
    assert (lane_cfg, prompt, kind) == ({"providers": ["openrouter"]},
                                        "look at this", "verify")
    # The loop-side caller injects the seams agentflow_free must not reach back
    # for itself - the import edge the ratchet grandfathered (Small_Fixes_5 (g)).
    assert kw["settings"] is st_ and kw["read_secret"] is doctor.read_secret


def test_run_uses_the_native_lane_when_only_free_is_configured(tmp_path):
    st_ = s(tmp_path, specialist="", free={"providers": ["openrouter"]})
    agent = Fake((True, "the model answered"))
    out = specialists.run(st_, NOW, seams=seams(
        agent, directives=lambda: [directive()],
        last_runs=lambda: {("r", "x.md"): run_record()}))
    assert "skipped" not in out and out["summarized"] == ["R/X.md"]
    assert agent.calls[0][0] == "summarize"


def test_a_raising_budget_gate_fails_open_and_logs(tmp_path):
    """A crashing budget read must not abort the pass: it logs and does not gate,
    matching tick.budget_gates's "unreadable source never stops the loop" rule."""
    st_ = s(tmp_path)

    def raising(_settings):
        raise RuntimeError("budget store exploded")

    agent = Fake((True, "the run died on a refused command"))
    sm = seams(agent, budget_ok=raising,
               directives=lambda: [directive()],
               last_runs=lambda: {("r", "x.md"): run_record()})
    out = specialists.run(st_, NOW, seams=sm)
    assert "skipped" not in out and out["summarized"] == ["R/X.md"]
    log = st_.log_file.read_text(encoding="utf-8")
    assert "specialist budget gate unreadable" in log and "budget store exploded" in log
