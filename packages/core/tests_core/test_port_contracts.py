"""Port contract tests (2026-09-24-layered-architecture.md step 2, spec s.5 Liskov).

Each of the 7 ports in `agentflow_core.ports` is checked against BOTH the real
adapter - built exactly the way the matching `default_seams()` builds it - and
its fake in `agentflow_core.testing`: same method names, callable with the
same arguments, same return shape. Where a real call has no side effect it is
made on both adapters (git against a temp repo, `exists`/`pid_alive(0)`
probes, an empty workspace scan, clock reads, `mark_run` appending to a temp
runs.jsonl); where the real call would send mail, notify, spawn a process or
write queue state the shared assertion is the callable surface itself -
`inspect.signature(...).bind` accepts the arguments on both.
"""

from __future__ import annotations

import inspect
import subprocess
import time
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_core import ports
from agentflow_core.ports import (Clock, Dispatcher, Git, MailTransport,
                                  Notifier, ProcessRunner, StateStore)
from agentflow_core.testing import (FakeClock, FakeDispatcher, FakeGit,
                                    FakeMailTransport, FakeNotifier,
                                    FakeProcessRunner, FakeStateStore)

MISSING_EXE = "agentflow-ports-contract-missing-exe"

_DIRECTIVE = """# Probe

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Queued |
<!-- queue:end -->
"""


def _params(member) -> list[str] | None:
    """inspect.signature's parameter names - on a bound fake method `self` is
    already bound out, so real seam functions and fake methods compare equal.
    None when the member is a builtin with no introspectable signature
    (time.monotonic/time.sleep) - it stays surface-checked, not name-checked."""
    try:
        return list(inspect.signature(member).parameters)
    except (TypeError, ValueError):
        return None


def _check_members(adapter, expected: dict) -> None:
    """Every declared method present, callable, and - where the port pins the
    signature - with the same parameter names as the real member."""
    for name, params in expected.items():
        member = getattr(adapter, name, None)
        assert callable(member), f"{name} missing or not callable"
        got = _params(member)
        if params is not None and got is not None:
            assert got == params, name


# --- Git ---------------------------------------------------------------------


@pytest.fixture(params=("real", "fake"))
def git(request, tmp_path):
    if request.param == "real":
        from agentflow_loop import collective
        subprocess.run(["git", "init", "-q", str(tmp_path)],
                       check=True, capture_output=True)
        return SimpleNamespace(run=collective.default_seams().git)
    return FakeGit(results={("rev-parse", "--git-dir"): (0, ".git"),
                            ("rev-parse", "not-a-ref"): (128, "fatal")})


def test_git_surface(git):
    assert isinstance(git, Git)
    _check_members(git, {"run": ["repo", "args", "input_text"]})


def test_git_calls(git, tmp_path):
    code, out = git.run(tmp_path, "rev-parse", "--git-dir")
    assert code == 0
    assert out == ".git"
    code, out = git.run(tmp_path, "rev-parse", "not-a-ref")
    assert code != 0
    assert isinstance(out, str)


# --- ProcessRunner ------------------------------------------------------------

RUNNER_MEMBERS = {
    "run_command": ["command", "timeout_s"],
    "spawn": ["repo", "parent", "item", "kw"],
    "launch": None,               # signatures differ per builder - surface only
    "terminate": ["pid"],
    "stop_pid": ["pid"],
    "pid_alive": ["pid", "proc_started"],
    "ps": ["command"],
    "kill": ["pid"],
    "devin": ["exe", "args"],
    "uv_sync": ["repo"],
    "exists": ["path"],
    "build": ["settings"],
}


@pytest.fixture(params=("real", "fake"))
def runner(request, tmp_path):
    if request.param == "real":
        from agentflow_loop import collective, handoff, kill, model_probe, \
            pipeline_runner, specialists, update
        from directive_queue_mcp import runner as queue_runner
        return SimpleNamespace(
            run_command=specialists._run_command,
            spawn=pipeline_runner.default_seams().spawn,
            launch=model_probe.Seams().launch,
            terminate=kill._default_terminate,
            stop_pid=handoff._stop_pid,
            pid_alive=queue_runner.pid_alive,
            ps=update.ps,
            kill=kill._default_kill,
            devin=update.devin,
            uv_sync=update.uv_sync,
            exists=update.exists,
            build=lambda settings: collective.build(settings))
    fake = FakeProcessRunner(scripted={"run_command": ("spawn failed: missing", ""),
                                       "devin": (-1, "spawn failed")})
    fake.existing.add(str(tmp_path))
    return fake


def test_process_runner_surface(runner):
    assert isinstance(runner, ProcessRunner)
    _check_members(runner, RUNNER_MEMBERS)


def test_process_runner_calls(runner, tmp_path):
    assert runner.exists(tmp_path) is True
    assert runner.exists(tmp_path / "missing") is False
    assert runner.pid_alive(0) is False
    code, out = runner.run_command([MISSING_EXE, "--version"], 5)
    assert code != 0
    assert isinstance(out, str)
    code, out = runner.devin(MISSING_EXE, "--version")
    assert code != 0
    assert isinstance(out, str)


# --- StateStore ----------------------------------------------------------------

STORE_MEMBERS = {
    "read_state": ["path"],
    "directive_state": ["root", "filename"],
    "scan": ["workspace_root"],
    "last_runs": [],
    "snapshot": ["settings", "now"],
    "set_status": ["repo", "filename", "status", "expected_status",
                   "assigned_to", "branch", "note", "actor", "delegated",
                   "trailing_note"],
    "approve": ["repo", "filename", "assigned_to", "base_branch", "via_chat",
                "actor", "note", "force", "lint_override", "lane_kind",
                "lane_model"],
    "mark_run": ["run", "tier", "evidence", "now"],
    "budget_lines": ["settings"],
}


@pytest.fixture(params=("real", "fake"))
def store(request, tmp_path):
    directive = tmp_path / "D.md"
    directive.write_text(_DIRECTIVE, encoding="utf-8")
    docs = tmp_path / "docs" / "directives"
    docs.mkdir(parents=True)
    (docs / "D.md").write_text(_DIRECTIVE, encoding="utf-8")
    if request.param == "real":
        from agentflow_loop import board, collective, kill, propel
        from directive_queue_mcp import runner as queue_runner, scanner, service, \
            store as queue_store
        adapter = SimpleNamespace(
            read_state=queue_store.read_state,
            directive_state=propel.directive_state,
            scan=scanner.scan_workspace,
            last_runs=queue_runner.last_runs,
            snapshot=board.snapshot,
            set_status=service.set_status,
            approve=service.approve,
            mark_run=partial(kill._mark_run, tmp_path / "runs.jsonl"),
            budget_lines=collective._budget_lines)
    else:
        adapter = FakeStateStore()
        adapter.states[str(directive)] = SimpleNamespace(status="Queued")
        adapter.directive_states[(str(tmp_path), "D.md")] = \
            SimpleNamespace(status="Queued")
    return adapter, tmp_path, directive


def test_state_store_surface(store):
    adapter, _tmp_path, _directive = store
    assert isinstance(adapter, StateStore)
    _check_members(adapter, STORE_MEMBERS)


def test_state_store_calls(store):
    adapter, tmp_path, directive = store
    empty = tmp_path / "empty_ws"
    empty.mkdir()
    assert adapter.scan(empty) == []
    state = adapter.read_state(directive)
    assert state is not None and state.status == "Queued"
    state = adapter.directive_state(tmp_path, "D.md")
    assert state is not None and state.status == "Queued"
    assert adapter.mark_run({"repo": "r", "file": "f"}, "A", "evidence",
                            datetime.now()) is None


# --- Clock ---------------------------------------------------------------------


@pytest.fixture(params=("real", "fake"))
def clock(request):
    if request.param == "real":
        # model_probe's Seams / collective_serve's namespace: time.monotonic,
        # time.sleep; admission's `now` is datetime.now.
        return SimpleNamespace(clock=time.monotonic, now=datetime.now,
                               monotonic=time.monotonic, sleep=time.sleep)
    return FakeClock(t=123.0, now=datetime(2026, 1, 1, 12, 0, 0))


def test_clock_surface(clock):
    assert isinstance(clock, Clock)
    _check_members(clock, {"clock": [], "now": None, "monotonic": [],
                           "sleep": None})


def test_clock_calls(clock):
    assert isinstance(clock.clock(), float)
    assert isinstance(clock.monotonic(), float)
    assert isinstance(clock.now(), datetime)
    assert clock.sleep(0) is None


# --- Notifier --------------------------------------------------------------------


@pytest.fixture(params=("real", "fake"))
def notifier(request):
    if request.param == "real":
        from agentflow_loop import collective, specialists
        return SimpleNamespace(
            notify=specialists.default_seams(SimpleNamespace(), datetime.now()).notify,
            notifier=collective.default_seams().notifier)
    return FakeNotifier()


def test_notifier_surface(notifier):
    assert isinstance(notifier, Notifier)
    _check_members(notifier, {"notify": ["text", "urgent", "message"],
                              "notifier": ["settings"]})


def test_notifier_call_shape(notifier):
    # A real notify sends; the contract is that both adapters take these calls.
    inspect.signature(notifier.notify).bind("hello", urgent=False, message=None)
    inspect.signature(notifier.notifier).bind(SimpleNamespace())


# --- MailTransport -----------------------------------------------------------------


@pytest.fixture(params=("real", "fake"))
def mail(request, tmp_path):
    if request.param == "real":
        from agentflow_loop import cloud_watch
        # cloud_watch.default_seams' own members: mailbox_client behind the
        # (name, since) and (to, text) closures.
        cw = cloud_watch.default_seams(SimpleNamespace(), tmp_path)
        return SimpleNamespace(read_mail=cw.read_mail, send_mail=cw.send_mail)
    return FakeMailTransport()


def test_mail_transport_surface(mail):
    assert isinstance(mail, MailTransport)
    _check_members(mail, {"read_mail": ["name", "since"],
                          "send_mail": ["to", "text", "topic"]})


def test_mail_transport_call_shape(mail):
    inspect.signature(mail.read_mail).bind("laptop", (0, ""))
    inspect.signature(mail.send_mail).bind("cloud", "a line")


# --- Dispatcher --------------------------------------------------------------------


@pytest.fixture(params=("real", "fake"))
def dispatcher(request):
    if request.param == "real":
        from agentflow_loop import levels, overseer
        seams = levels.default_seams()
        return SimpleNamespace(
            spawn_tick=seams.spawn_tick,
            spawn_cloud_watch=seams.spawn_cloud_watch,
            spawn_overseer=overseer.spawn_overseer,
            spawn_pipelines=seams.spawn_pipelines)
    return FakeDispatcher()


def test_dispatcher_surface(dispatcher):
    assert isinstance(dispatcher, Dispatcher)
    _check_members(dispatcher, {"spawn_tick": None, "spawn_cloud_watch": [],
                              "spawn_overseer": ["settings", "prompt_path",
                                                 "reason"],
                              "spawn_pipelines": []})


def test_dispatcher_call_shape(dispatcher):
    # A real spawn_* launches a detached beat; the contract is the call shape.
    inspect.signature(dispatcher.spawn_tick).bind()
    inspect.signature(dispatcher.spawn_cloud_watch).bind()
    inspect.signature(dispatcher.spawn_pipelines).bind()
    inspect.signature(dispatcher.spawn_overseer).bind(SimpleNamespace(),
                                                      Path("prompt.md"), reason="")


# --- the set itself ---------------------------------------------------------------


def test_the_seven_ports_exist():
    for name in ("Git", "ProcessRunner", "StateStore", "Clock", "Notifier",
                 "MailTransport", "Dispatcher"):
        assert isinstance(getattr(ports, name), type)


def test_model_client_is_not_a_port():
    # Excluded on purpose, not forgotten: nothing calls a model API through a
    # seam (Ports_Formalize_Directive.md section 1).
    assert not hasattr(ports, "ModelClient")
