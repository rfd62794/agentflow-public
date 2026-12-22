"""devin_guard: the limit message parse, stall detection on a real log shape, and
the backoff schedule. No process is started."""

from datetime import datetime, timedelta, timezone

from agentflow_loop import devin_guard as g

MSG = ("Reached free model rate limit. Upgrade to Max for higher limits, or switch to a "
       "different model. Your limit will reset in 1 minute (at 15:24 UTC).")
STALL = ("2026-12-02T15:21:23.075569Z ERROR affogato::agent::control_loop: attempts=3 "
         f"error=Inference(ServerError(message={MSG})) Exhausted inference retries; stopping turn\n")
NOISE = "2026-12-02T15:21:23.089Z  INFO run_acp_server: chisel_agent::session_db: close time.busy=1ms\n"
T0 = datetime(2026, 12, 2, 15, 21, 23, tzinfo=timezone.utc)


def test_parses_reset_and_message():
    stall = g.detect(STALL + NOISE, T0 + timedelta(seconds=120))
    assert stall.reset_at == datetime(2026, 12, 2, 15, 24, tzinfo=timezone.utc)
    assert stall.message.startswith("Reached free model rate limit")


def test_not_a_stall_while_fresh_or_after_activity():
    assert g.detect(STALL, T0 + timedelta(seconds=10)) is None
    resumed = STALL + "2026-12-02T15:25:00.1Z  INFO affogato::agent::control_loop: attempt=1\n"
    assert g.detect(resumed, T0 + timedelta(hours=1)) is None
    assert g.detect(NOISE, T0 + timedelta(hours=1)) is None


def test_wait_uses_reset_with_jitter_then_floor_and_cap():
    now = T0 + timedelta(seconds=120)
    stall = g.detect(STALL, now)
    # 15:24:00 is 37 s before... after now (15:23:23): 37 s + jitter 15 s
    assert g.wait_seconds(stall, 0, now) == 37 + g.JITTER_S
    assert g.wait_seconds(stall, 0, stall.reset_at + timedelta(hours=1)) == g.MIN_WAIT_S
    far = g.Stall(T0, MSG, T0 + timedelta(days=2))
    assert g.wait_seconds(far, 0, T0) == g.RESET_CAP_S


def test_backoff_without_reset_is_exponential_and_capped():
    stall = g.Stall(T0, "capacity issues", None)
    waits = [g.wait_seconds(stall, n, T0) for n in range(8)]
    assert waits[:4] == [60, 120, 240, 480] and waits[-1] == g.CAP_S


def test_plan_dry_run_lists_the_schedule():
    out = g.plan(MSG, 3, T0)
    assert "source=absolute" in out[0] and len(out) == 5


# --- real-shape replay, recovered sessions, run() with a fake child ---------

BURST = "".join(f"2026-12-02T15:21:24.{i % 1000:03d}Z  INFO run_acp_server: chisel_agent::session_db: "
                f"Saved {i} message nodes\n" for i in range(900))
LATER = T0 + timedelta(hours=1)


def test_stall_survives_a_90kb_session_db_burst():
    text = STALL + BURST + NOISE
    assert len(BURST) > 80_000
    assert g.detect(text, LATER) is not None


def test_incremental_scan_across_chunks_and_partial_lines(tmp_path):
    log = tmp_path / "devin_x_1.log"
    data = (STALL + BURST).encode()
    log.write_bytes(data[:5000])              # ends mid-line
    scan = g.Scan()
    scan.read(log)
    log.write_bytes(data)
    scan.read(log)
    assert scan.stall(LATER) is not None and scan.offset == len(data)


def test_recovered_session_after_stall_is_not_killed():
    for line in ("GetChatMessage request", "ingest{ id=1 }", "extend{head=abc}", "toolbox::tools exec ls"):
        recovered = STALL + BURST + f"2026-12-02T15:30:00.1Z  INFO affogato::{line}\n"
        assert g.detect(recovered, LATER) is None, line


def test_seat_management_cluster_after_stall_is_noise():
    cluster = "".join(f"2026-12-02T15:22:{10 + i}.1Z  INFO {x}\n" for i, x in enumerate(
        ("GetUserStatus ok", "GetAccountManagedPlugins ok", "seat_management refresh")))
    assert g.detect(STALL + cluster, LATER) is not None


def test_chat_message_in_grace_counts_only_after_retry_lines():
    retry = "2026-12-02T15:21:24.1Z  INFO affogato::control_loop: retrying turn\n"
    chat = "2026-12-02T15:21:25.1Z  INFO affogato::GetChatMessage request\n"
    assert g.detect(STALL + retry + chat, LATER) is None
    assert g.detect(STALL + chat, LATER) is not None


def test_find_log_ignores_reused_pid_older_than_spawn(tmp_path):
    old = tmp_path / "devin_a_77.log"
    old.write_text("x")
    import os
    os.utime(old, (1000, 1000))
    assert g.find_log(77, tmp_path, since=2000) is None
    assert g.find_log(77, tmp_path, since=0) == old


class FakeChild:
    pid = 4242
    returncode = 0

    def __init__(self, polls=1000):
        self.polls = polls

    def poll(self):
        self.polls -= 1
        return None if self.polls > 0 else 0

    def wait(self):
        pass


def _patched(monkeypatch, tmp_path):
    killed = []
    monkeypatch.setattr(g, "_kill_tree", killed.append)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("DEVIN_LOG_DIR", str(tmp_path))
    return killed


def test_run_kills_only_its_own_tree_on_stall(monkeypatch, tmp_path):
    killed = _patched(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc) - timedelta(seconds=300)
    stall = STALL.replace("2026-12-02T15:21:23.075569Z", now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    (tmp_path / "devin_t_4242.log").write_text(stall.replace(MSG, "capacity issues"))
    sleeps = []
    assert g.run(["devin"], sleep=sleeps.append, popen=lambda a: FakeChild()) == g.EXIT_RECOVERED
    assert set(killed) == {4242}


def test_run_tolerates_oserror_and_cleans_up_on_exception(monkeypatch, tmp_path):
    killed = _patched(monkeypatch, tmp_path)
    (tmp_path / "devin_t_4242.log").write_text(NOISE)

    def boom(self, path):
        raise OSError("locked")
    monkeypatch.setattr(g.Scan, "read", boom)
    assert g.run(["devin"], sleep=lambda s: None, popen=lambda a: FakeChild(5)) == 0
    assert killed == []

    child = FakeChild()

    def bad_sleep(_s):
        raise RuntimeError("x")
    try:
        g.run(["devin"], sleep=bad_sleep, popen=lambda a: child)
    except RuntimeError:
        pass
    assert set(killed) == {4242}


def test_run_gives_up_after_waiting_and_warns_once_without_log(monkeypatch, tmp_path, capsys):
    killed = _patched(monkeypatch, tmp_path)
    monkeypatch.setattr(g, "NO_LOG_S", 0)
    g.run(["devin"], sleep=lambda s: None, popen=lambda a: FakeChild(4))
    assert capsys.readouterr().out.count("no log for pid 4242") == 1
    g._write_count(g.MAX_STALLS)
    stall = STALL.replace("2026-12-02T15:21:23.075569Z", "2020-01-01T00:00:00.0Z")
    (tmp_path / "devin_t_4242.log").write_text(stall)
    sleeps = []
    assert g.run(["devin"], sleep=sleeps.append, popen=lambda a: FakeChild()) == g.EXIT_GAVE_UP
    assert g.CAP_S in sleeps and set(killed) == {4242}


def test_run_re_resolves_log_when_a_newer_file_appears(monkeypatch, tmp_path):
    killed = _patched(monkeypatch, tmp_path)
    old = datetime.now(timezone.utc) - timedelta(seconds=300)
    stall = STALL.replace("2026-12-02T15:21:23.075569Z", old.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    (tmp_path / "devin_a_4242.log").write_text(NOISE)
    (tmp_path / "devin_b_4242.log").write_text(stall.replace(MSG, "capacity issues"))
    assert g.run(["devin"], sleep=lambda s: None, popen=lambda a: FakeChild()) == g.EXIT_RECOVERED
    assert set(killed) == {4242}
