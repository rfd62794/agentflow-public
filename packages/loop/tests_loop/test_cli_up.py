"""`agentflow up` composition: detach, the no-model default path, no clients
without an agent flag."""

import socket
from types import SimpleNamespace

from agentflow_loop import shell_overview as so
from agentflow_loop import shell_view
from agentflow_loop.cli_commands import up as up_cmd
from agentflow_loop.shell_liveness import Liveness


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", workspace=tmp_path / "ws",
                           source=tmp_path / "agentflow.toml", name="test-install",
                           free={}, protected=frozenset())


def _args(**over):
    base = dict(detach=False, claude=False, devin=False, agent=[],
                once=True, every=None)
    base.update(over)
    return SimpleNamespace(**base)


def _fake_sources():
    return SimpleNamespace(
        supervisor=lambda: Liveness(pid=1, alive=True, heartbeat_age_s=1.0,
                                    stale=False),
        queue=lambda: {"Review": ["X.md"]},
        runs=lambda: {"live": [], "ghosts": []},
        mail=lambda: 0,
        power=lambda: "normal",
        budget=lambda: ["none"],
        needs_judgment=lambda: [],
        digest=lambda: "nothing new (t)")


def test_detach_returns_without_drawing(tmp_path, capsys):
    drawn = []
    rc = up_cmd.main(_settings(tmp_path), _args(detach=True),
                     ensure=lambda s: SimpleNamespace(status="started", pid=55,
                                                      detail=""),
                     view=lambda s, **kw: drawn.append(1) or 0,
                     reconcile=lambda s, t: {})
    assert rc == 0 and drawn == []
    assert "supervisor: started (pid 55)" in capsys.readouterr().out


def test_failed_supervisor_is_reported_and_stops(tmp_path, capsys):
    drawn, reconciled = [], []
    rc = up_cmd.main(_settings(tmp_path), _args(),
                     ensure=lambda s: SimpleNamespace(status="failed", pid=None,
                                                      detail="spawn exploded"),
                     view=lambda s, **kw: drawn.append(1) or 0,
                     reconcile=lambda s, t: reconciled.append(t))
    assert rc == 1 and drawn == [] and reconciled == []   # never on a failed ensure
    out = capsys.readouterr().out
    assert "failed" in out and "spawn exploded" in out


def test_default_path_launches_no_client(tmp_path):
    """No --claude/--devin/--agent: the agents path is never entered."""
    def _must_not_run(settings, names):
        raise AssertionError("default path launched a client")
    rc = up_cmd.main(_settings(tmp_path), _args(),
                     ensure=lambda s: SimpleNamespace(status="already_running",
                                                      pid=7, detail=""),
                     view=lambda s, **kw: 0,
                     agents=_must_not_run,
                     reconcile=lambda s, t: {})
    assert rc == 0


def test_default_path_makes_no_model_call(tmp_path, monkeypatch):
    """`up`, `up --detach` and the overview are the deterministic path: nothing
    on it may open a network connection (every provider/model call needs one)
    or spawn a real process. All sources and the spawn are fakes."""
    def _no_network(*a, **kw):
        raise AssertionError("default path opened a network connection")
    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)

    def _no_spawn(*a, **kw):
        raise AssertionError("default path spawned a process")
    import agentflow_loop.shell_launcher as launcher
    import agentflow_loop.shell_agents as agents_mod
    monkeypatch.setattr(launcher, "default_spawn", _no_spawn)
    monkeypatch.setattr(agents_mod, "default_spawn", _no_spawn)

    st = _settings(tmp_path)
    printed = []
    view = lambda s, **kw: shell_view.show(   # noqa: E731 - the REAL view over fakes
        s, sources=_fake_sources(), out=printed.append, is_tty=False)
    ensure = lambda s: SimpleNamespace(status="already_running", pid=1, detail="")  # noqa: E731
    reconcile = lambda s, t: {}               # noqa: E731 - no real state in a test

    assert up_cmd.main(st, _args(), ensure=ensure, view=view,
                       reconcile=reconcile) == 0
    assert up_cmd.main(st, _args(detach=True), ensure=ensure, view=view,
                       reconcile=reconcile) == 0
    text = "\n".join(printed)
    assert "supervisor: alive (pid 1)" in text and "queue: 1" in text


def test_reconcile_is_called_once_after_ensure(tmp_path):
    """`up` is the second boot_reconcile trigger (the lock takeover is the
    first): called once right after ensure, and a reconcile that raises never
    breaks the command."""
    calls = []
    rc = up_cmd.main(_settings(tmp_path), _args(detach=True),
                     ensure=lambda s: SimpleNamespace(status="started", pid=55,
                                                      detail=""),
                     reconcile=lambda s, t: calls.append(t) or {})
    assert rc == 0 and calls == ["up"]
    rc = up_cmd.main(_settings(tmp_path), _args(detach=True),
                     ensure=lambda s: SimpleNamespace(status="started", pid=55,
                                                      detail=""),
                     reconcile=lambda s, t: 1 / 0)
    assert rc == 0
