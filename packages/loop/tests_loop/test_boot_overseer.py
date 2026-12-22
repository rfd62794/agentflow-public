"""boot_overseer: the at-boot launcher's paused no-op, bounded readiness wait,
driver idempotence and traceback logging. All seams faked - no real process,
socket, sleep or clock."""

from types import SimpleNamespace

from agentflow_loop import boot_overseer


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", name="test-install")


class _Conn:
    def close(self):
        pass


def _seams(**over):
    """Defaults for a happy pass: network up on the first probe, no tailscale
    binary, supervisor already running, nothing on the driver lock. `sleep`
    advances the fake clock, so the 300s budget never sleeps a real second."""
    clock = [0.0]
    base = dict(
        power_mode=lambda: "normal",
        net_connect=lambda: _Conn(),
        which=lambda name: None,
        tailscale_status=lambda: 0,
        monotonic=lambda: clock[0],
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        ensure_running=lambda: SimpleNamespace(status="already_running", pid=111,
                                               detail=""),
        driver_pid=lambda: None,
        pid_alive=lambda pid: False,
        spawn_driver=lambda: SimpleNamespace(pid=4242),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _log_text(st) -> str:
    path = st.state_dir / boot_overseer.LOG_FILE
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_paused_is_a_noop(tmp_path):
    st = _settings(tmp_path)
    calls = []
    seams = _seams(power_mode=lambda: "paused",
                   net_connect=lambda: calls.append("connect") or _Conn(),
                   ensure_running=lambda: calls.append("ensure"),
                   driver_pid=lambda: calls.append("driver_pid") or None,
                   spawn_driver=lambda: calls.append("spawn"))
    assert boot_overseer.run(st, seams) == 0
    assert calls == []                                # nothing else was asked
    assert "power=paused - nothing to do" in _log_text(st)


def test_live_driver_is_not_spawned(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    seams = _seams(driver_pid=lambda: 1234, pid_alive=lambda pid: True,
                   spawn_driver=lambda: spawned.append(1))
    assert boot_overseer.run(st, seams) == 0
    assert spawned == []
    assert "overseer driver already running (pid 1234)" in _log_text(st)


def test_dead_driver_is_spawned_once(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    seams = _seams(driver_pid=lambda: 1234, pid_alive=lambda pid: False,
                   spawn_driver=lambda: spawned.append(1) or SimpleNamespace(pid=5555))
    assert boot_overseer.run(st, seams) == 0
    assert spawned == [1]
    assert "overseer driver spawned (pid 5555)" in _log_text(st)


def test_empty_driver_lock_spawns(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    seams = _seams(spawn_driver=lambda: spawned.append(1) or SimpleNamespace(pid=7))
    assert boot_overseer.run(st, seams) == 0
    assert spawned == [1]


def test_no_network_still_reaches_the_supervisor(tmp_path):
    """The readiness wait is bounded and non-fatal: a network that never comes
    up burns the fake 300s budget and the pass still runs ensure_running."""
    st = _settings(tmp_path)
    ensured = []

    def dead_net():
        raise OSError("unreachable")

    seams = _seams(net_connect=dead_net,
                   ensure_running=lambda: ensured.append(1) or
                   SimpleNamespace(status="started", pid=2, detail=""))
    assert boot_overseer.run(st, seams) == 0
    assert ensured == [1]
    assert "still failing" in _log_text(st)


def test_failed_supervisor_still_runs_the_driver_step(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    seams = _seams(
        ensure_running=lambda: SimpleNamespace(status="failed", pid=None,
                                               detail="no pythonw"),
        spawn_driver=lambda: spawned.append(1) or SimpleNamespace(pid=8))
    assert boot_overseer.run(st, seams) == 0
    assert spawned == [1]
    assert "supervisor: failed - no pythonw" in _log_text(st)


def test_a_second_pass_does_not_spawn_a_second_driver(tmp_path):
    st = _settings(tmp_path)
    state = {"pid": None}
    spawned = []

    def spawn():
        spawned.append(1)
        state["pid"] = 4242
        return SimpleNamespace(pid=4242)

    seams = _seams(driver_pid=lambda: state["pid"],
                   pid_alive=lambda pid: True, spawn_driver=spawn)
    assert boot_overseer.run(st, seams) == 0 and spawned == [1]
    assert boot_overseer.run(st, seams) == 0 and spawned == [1]   # still one


def test_a_seam_exception_returns_1_and_logs_the_traceback(tmp_path):
    st = _settings(tmp_path)

    def boom():
        raise RuntimeError("spawn blew up")

    seams = _seams(ensure_running=boom)
    assert boot_overseer.run(st, seams) == 1
    text = _log_text(st)
    assert "Traceback" in text and "RuntimeError: spawn blew up" in text


def test_tailscale_not_ok_is_not_fatal(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    seams = _seams(which=lambda name: "C:/Tools/tailscale.exe",
                   tailscale_status=lambda: 3,
                   spawn_driver=lambda: spawned.append(1) or SimpleNamespace(pid=3))
    assert boot_overseer.run(st, seams) == 0
    assert spawned == [1]
    assert "tailscale status not ok" in _log_text(st)


def test_spawn_waits_until_driver_confirmed_then_exits_0(tmp_path):
    st = _settings(tmp_path)
    polls = {"n": 0}

    def alive(pid):
        polls["n"] += 1
        return polls["n"] >= 3                     # alive from the third look

    seams = _seams(pid_alive=alive, spawn_driver=lambda: SimpleNamespace(pid=77))
    assert boot_overseer.run(st, seams) == 0
    assert "overseer driver confirmed alive (pid 77)" in _log_text(st)


def test_spawn_wait_is_bounded_and_still_exits_0(tmp_path):
    st = _settings(tmp_path)
    slept = []
    clock = [0.0]

    def sleep(s):
        slept.append(s)
        clock[0] += s

    seams = _seams(monotonic=lambda: clock[0], sleep=sleep,
                   pid_alive=lambda pid: False,
                   spawn_driver=lambda: SimpleNamespace(pid=78))
    assert boot_overseer.run(st, seams) == 0
    assert "not confirmed alive within 60s - exiting anyway" in _log_text(st)
    assert sum(slept) <= boot_overseer.READY_BUDGET_S + boot_overseer.SPAWN_CONFIRM_BUDGET_S + 5


def test_driver_dying_in_the_grace_window_is_logged(tmp_path):
    st = _settings(tmp_path)
    seq = iter([True, False])
    seams = _seams(pid_alive=lambda pid: next(seq, False),
                   spawn_driver=lambda: SimpleNamespace(pid=79))
    assert boot_overseer.run(st, seams) == 0
    assert "died within" in _log_text(st)


def test_probe_close_and_tailscale_errors_are_logged_not_swallowed(tmp_path):
    st = _settings(tmp_path)

    class BadConn:
        def close(self):
            raise OSError("close boom")

    def ts():
        raise RuntimeError("ts boom")

    seams = _seams(net_connect=lambda: BadConn(), which=lambda n: "tailscale",
                   tailscale_status=ts)
    assert boot_overseer.run(st, seams) == 0
    text = _log_text(st)
    assert "close boom" in text and "ts boom" in text


def test_report_off_calls_neither_recover_nor_mail(tmp_path, monkeypatch):
    """[reboot] report defaults off: absent, false and a non-bool all skip the report."""
    from agentflow_loop import recover
    monkeypatch.setattr(recover, "boot_report",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("recover called")))
    for reboot in (None, {}, {"report": False}, {"report": "true"}):
        st = _settings(tmp_path)
        if reboot is not None:
            st.reboot = reboot
        calls = []
        seams = _seams(reboot_report=lambda: calls.append("report"))
        assert boot_overseer.run(st, seams) == 0
        assert calls == []


def test_report_on_sends_one_report_and_a_failure_never_fails_the_boot(tmp_path):
    st = _settings(tmp_path)
    st.reboot = {"report": True}
    calls = []
    assert boot_overseer.run(st, _seams(reboot_report=lambda: calls.append("report"))) == 0
    assert calls == ["report"]
    assert "reboot boot report sent" in _log_text(st)

    def boom():
        raise OSError("hub down")
    assert boot_overseer.run(st, _seams(reboot_report=boom)) == 0
    assert "reboot boot report failed (ignored)" in _log_text(st)
