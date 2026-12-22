"""The queue-MCP stdio launcher, proven entirely against fakes.

No real git, child process or MCP client appears here: git is the same
injectable seam code_drift uses, spawn returns a recording fake, and the client
is a byte sink. The tests drive Launcher methods in the same order its reader
threads would, so timing behavior is explicit through FakeClock.
"""

import io
import json
from pathlib import Path

from directive_queue_mcp import launcher, launcher_state

A = "a" * 40
B = "b" * 40
C = "c" * 40
TOOLS_CAPS = {"tools": {"listChanged": True}, "resources": {"listChanged": True}}
PLAIN_CAPS = {"tools": {}}


def wire(obj) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def messages(data: bytes) -> list[dict]:
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeGit:
    def __init__(self, head=A):
        self.head = head
        self.counts = {}
        self.fail_rev_list = False

    def __call__(self, repo, *args):
        if args[0] == "rev-parse":
            return (0, self.head + "\n") if self.head else (1, "")
        if args[0] == "rev-list":
            if self.fail_rev_list:
                return 1, ""
            pair = tuple(args[2].split("..", 1))
            return 0, str(self.counts.get(pair, 0)) + "\n"
        if args[0] == "diff":
            return 0, ""
        return 1, ""


class FakeChild:
    def __init__(self, pid):
        self.pid = pid
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()
        self.terminated = False
        self.exited = False

    def poll(self):
        return 0 if self.terminated or self.exited else None

    def terminate(self):
        self.terminated = True

    def written(self) -> list[dict]:
        return messages(self.stdin.getvalue())


class SpawnFake:
    def __init__(self):
        self.children = []
        self.argv_seen = []
        self.broken = False

    def __call__(self, argv):
        self.argv_seen.append(list(argv))
        if self.broken:
            raise OSError("spawn refused")
        child = FakeChild(len(self.children) + 1)
        self.children.append(child)
        return child


class Harness:
    def __init__(self, tmp_path, *, refresh=True, caps=TOOLS_CAPS, tools=None,
                 drain_timeout_s=5, quiet_s=0, handshake_timeout_s=15):
        self.clock = FakeClock()
        self.git = FakeGit()
        self.git.counts[(A, B)] = 1
        self.spawn = SpawnFake()
        self.client_bytes = bytearray()
        self.errors = []
        self.state_path = tmp_path / "launcher_state.json"
        self.launcher = launcher.Launcher(
            tmp_path, state_path=self.state_path, self_refresh=refresh,
            drain_timeout_s=drain_timeout_s, quiet_s=quiet_s, stable_s=999,
            fast_exit_s=10, handshake_timeout_s=handshake_timeout_s,
            git=self.git, spawn=self.spawn, clock=self.clock,
            client_write=self.client_bytes.extend,
            error_write=self.errors.append)
        self.launcher.start()
        self.child = self.spawn.children[0]
        self.caps = caps
        self.tools = [{"name": "one"}] if tools is None else tools
        self.handshake(self.child, caps=caps, tools=self.tools)

    @property
    def client(self) -> list[dict]:
        return messages(bytes(self.client_bytes))

    def handshake(self, child, *, caps, tools):
        self.launcher.client_line(wire({"jsonrpc": "2.0", "id": 1,
                                        "method": "initialize", "params": {}}))
        self.launcher.child_line(child, wire({"jsonrpc": "2.0", "id": 1,
                                              "result": {"capabilities": caps}}))
        self.launcher.client_line(wire({"jsonrpc": "2.0",
                                        "method": "notifications/initialized"}))
        if not self.launcher.self_refresh:
            return
        probe = child.written()[-1]
        assert str(probe["id"]).startswith(launcher.PROBE_PREFIX)
        self.launcher.child_line(child, wire({"jsonrpc": "2.0", "id": probe["id"],
                                              "result": {"tools": tools}}))

    def complete_candidate(self, child, *, caps=None, tools=None):
        before = len(self.client)
        first = child.written()[0]
        assert first["method"] == "initialize" and first["id"] == 1
        self.launcher.child_line(child, wire({
            "jsonrpc": "2.0", "id": 1,
            "result": {"capabilities": self.caps if caps is None else caps}}))
        # The replayed initialize response belongs to the launcher, never the client.
        assert len(self.client) == before
        written = child.written()
        assert sum(1 for msg in written if msg.get("method") == "initialize") == 1
        assert sum(1 for msg in written if msg.get("method") == "notifications/initialized") == 1
        probe = written[-1]
        assert str(probe["id"]).startswith(launcher.PROBE_PREFIX)
        self.launcher.child_line(child, wire({
            "jsonrpc": "2.0", "id": probe["id"],
            "result": {"tools": self.tools if tools is None else tools}}))
        return probe

    def drift(self, head=B, count=1):
        self.git.head = head
        if count is not None:
            self.git.counts[(self.launcher.active.sha, head)] = count
        return self.launcher.check_drift()


def test_code_drift_swaps_the_child_once_and_replays_the_handshake(tmp_path):
    h = Harness(tmp_path)
    assert h.drift() is True
    assert len(h.spawn.children) == 2
    candidate = h.spawn.children[1]
    h.complete_candidate(candidate)

    assert h.child.terminated is True
    assert h.launcher.active.proc is candidate
    assert h.launcher.active.sha == B
    assert any(msg.get("method") == "notifications/resources/list_changed"
               for msg in h.client)                  # watch registrations were lost
    assert len(h.spawn.children) == 2
    assert launcher_state.read(h.state_path)["swaps"] == 1
    assert h.drift() is False
    assert len(h.spawn.children) == 2                     # exactly one swap


def test_a_request_in_flight_delays_the_swap_and_none_is_lost(tmp_path):
    h = Harness(tmp_path)
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 99,
                                 "method": "tools/call", "params": {"name": "one"}}))
    assert h.drift() is True
    assert len(h.spawn.children) == 1                     # in flight: no swap yet
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 100,
                                 "method": "tools/call", "params": {"name": "two"}}))
    assert 100 not in [msg.get("id") for msg in h.child.written()]   # buffered

    h.launcher.child_line(h.child, wire({"jsonrpc": "2.0", "id": 99, "result": {}}))
    assert len(h.spawn.children) == 2                     # the response releases the drain
    candidate = h.spawn.children[1]
    h.complete_candidate(candidate)
    forwarded = [msg.get("id") for msg in candidate.written() if msg.get("method") == "tools/call"]
    assert forwarded == [100]                             # buffered client input, in order


def test_an_unanswered_request_times_out_with_server_restarted(tmp_path):
    h = Harness(tmp_path)
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 77,
                                 "method": "tools/call", "params": {}}))
    assert h.drift() is True
    h.clock.advance(5.1)
    h.launcher.tick()
    errors = [msg for msg in h.client if msg.get("id") == 77 and "error" in msg]
    assert errors[-1]["error"] == {"code": -32603, "message": "server restarted"}


def test_bookkeeping_or_unknown_drift_never_swaps(tmp_path):
    h = Harness(tmp_path)
    assert h.drift(count=0) is False                      # bookkeeping only
    assert len(h.spawn.children) == 1
    h.git.fail_rev_list = True
    assert h.drift(count=None) is False                   # unknown is never a swap
    assert len(h.spawn.children) == 1


def test_a_crash_looping_sha_keeps_the_old_child_and_pins(tmp_path):
    h = Harness(tmp_path)
    assert h.drift() is True
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 55,
                                 "method": "tools/call", "params": {}}))
    for _ in range(3):
        candidate = h.spawn.children[-1]
        h.clock.advance(1)                                # still inside fast_exit_s
        h.launcher.child_eof(candidate)
    assert len(h.spawn.children) == 4                     # initial + three attempts, no fourth
    assert h.launcher.active.proc is h.child
    assert h.child.terminated is False                    # the old child keeps serving
    assert 55 in [msg.get("id") for msg in h.child.written()]
    state = launcher_state.read(h.state_path)
    assert state["pinned"] is True and state["pinned_sha"] == B
    assert state["fast_exits"] == 3 and state["good_sha"] == A

    assert h.drift() is False and len(h.spawn.children) == 4
    h.git.head = C                                        # a different disk sha clears the pin
    h.git.counts[(A, C)] = 0
    assert h.drift(head=C, count=0) is False
    assert launcher_state.read(h.state_path)["pinned"] is False


def test_a_capability_change_keeps_the_old_child_serving(tmp_path):
    h = Harness(tmp_path)
    assert h.drift() is True
    candidate = h.spawn.children[1]
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 56,
                                 "method": "tools/call", "params": {}}))
    h.launcher.child_line(candidate, wire({
        "jsonrpc": "2.0", "id": 1, "result": {"capabilities": PLAIN_CAPS}}))
    assert h.launcher.active.proc is h.child
    assert candidate.terminated is True and h.child.terminated is False
    assert 56 in [msg.get("id") for msg in h.child.written()]   # buffered input returned


def test_tools_list_changed_only_on_a_changed_list_when_advertised(tmp_path):
    def run_case(caps, new_tools):
        case_dir = tmp_path / (str(len(new_tools)) + str(bool(caps.get("tools", {}).get("listChanged"))))
        h = Harness(case_dir, caps=caps)
        assert h.drift() is True
        candidate = h.spawn.children[1]
        h.complete_candidate(candidate, caps=caps, tools=new_tools)
        return [msg for msg in h.client
                if msg.get("method") == "notifications/tools/list_changed"]

    changed = [{"name": "one"}, {"name": "two"}]
    assert len(run_case(TOOLS_CAPS, changed)) == 1
    assert run_case(TOOLS_CAPS, [{"name": "one"}]) == []
    assert run_case(PLAIN_CAPS, changed) == []


def test_self_refresh_off_never_swaps(tmp_path):
    h = Harness(tmp_path, refresh=False)
    assert not any(str(msg.get("id", "")).startswith(launcher.PROBE_PREFIX)
                   for msg in h.child.written())       # a transparent proxy adds no traffic
    assert h.drift() is False
    assert len(h.spawn.children) == 1
    assert launcher_state.read(h.state_path)["swaps"] == 0


def test_client_eof_ends_the_child(tmp_path):
    h = Harness(tmp_path)
    h.launcher.client_eof()
    assert h.child.terminated is True


def test_a_dead_child_is_respawned_once_from_the_same_sha(tmp_path):
    h = Harness(tmp_path)
    h.launcher.child_eof(h.child)
    assert len(h.spawn.children) == 2
    replacement = h.spawn.children[1]
    assert replacement is not h.child
    h.complete_candidate(replacement)
    assert h.launcher.active.proc is replacement
    assert h.launcher.active.sha == A                     # same sha: a crash, not a drift swap
    h.launcher.child_eof(h.child)                         # stale EOF from the dead child is ignored
    assert len(h.spawn.children) == 2


def test_a_candidate_that_never_handshakes_times_out_and_keeps_the_old_child(tmp_path):
    h = Harness(tmp_path)
    assert h.drift() is True
    candidate = h.spawn.children[1]
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 61,
                                 "method": "tools/call", "params": {}}))
    assert 61 not in [msg.get("id") for msg in candidate.written()]   # buffered
    h.clock.advance(16)                                 # past handshake_timeout_s
    h.launcher.tick()
    assert candidate.terminated is True                 # the hung candidate is killed
    assert h.launcher.active.proc is h.child and h.child.terminated is False
    assert h.launcher.swapping is False and h.launcher.candidate is None
    assert 61 in [msg.get("id") for msg in h.child.written()]   # buffered input returns
    state = launcher_state.read(h.state_path)
    assert state["fast_exits"] == 1 and "handshake" in state["last_error"]


def test_repeated_handshake_timeouts_pin_the_disk_sha(tmp_path):
    h = Harness(tmp_path)
    for _ in range(3):
        assert h.drift() is True
        h.clock.advance(16)                             # every candidate hangs the same way
        h.launcher.tick()
    assert len(h.spawn.children) == 4                   # initial + three attempts, no fourth
    assert h.launcher.active.proc is h.child
    assert h.child.terminated is False
    state = launcher_state.read(h.state_path)
    assert state["pinned"] is True and state["pinned_sha"] == B
    assert state["fast_exits"] == 3
    assert h.drift() is False
    assert len(h.spawn.children) == 4


def test_a_swap_candidate_dying_with_the_old_child_dead_retries_with_backoff(tmp_path):
    h = Harness(tmp_path)
    assert h.drift() is True
    candidate = h.spawn.children[-1]
    h.child.exited = True                               # the old child dies mid-swap
    h.launcher.child_eof(h.child)
    h.clock.advance(1)                                  # still inside fast_exit_s
    h.launcher.child_eof(candidate)
    assert h.launcher.swapping is False                 # no tick-rate respawn loop
    assert h.launcher.retry_respawn_after is not None
    assert len(h.spawn.children) == 2
    h.clock.advance(0.5)
    h.launcher.tick()
    assert len(h.spawn.children) == 2                   # backed off, not every tick
    h.clock.advance(2.0)
    h.launcher.tick()
    assert len(h.spawn.children) == 3                   # the disk-sha retry lands
    state = launcher_state.read(h.state_path)
    assert state["fast_exits"] == 1 and "back-off" in state["last_error"]
    retry = h.spawn.children[-1]
    h.launcher.child_eof(retry)                         # still crash-looping: the back-off grows
    h.clock.advance(2.5)
    h.launcher.tick()
    assert len(h.spawn.children) == 3                   # 2.0 ** 2 = 4s delay not yet met


def test_a_malformed_numeric_config_falls_back_to_defaults_and_still_proxies(tmp_path):
    conf_path = tmp_path / "agentflow.toml"
    conf_path.write_text(
        "[mcp]\nself_refresh = true\ncheck_interval_s = \"soon\"\n"
        "drain_timeout_s = \"later\"\n[install]\nstate_dir = \"~/af-state\"\n",
        encoding="utf-8")
    conf = launcher.load_mcp_config(conf_path)
    assert conf["self_refresh"] is True
    assert conf["check_interval_s"] == 60 and conf["drain_timeout_s"] == 30
    assert conf["handshake_timeout_s"] == 15
    assert conf["warnings"]                              # the fallback is on record
    assert conf["state_dir"] == str(Path("~/af-state").expanduser())
    h = Harness(tmp_path / "proxy")                     # and the proxy still serves the client
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 5,
                                 "method": "tools/call", "params": {}}))
    assert 5 in [msg.get("id") for msg in h.child.written()]


def test_a_repeat_eof_while_backing_off_does_not_respawn_early(tmp_path):
    h = Harness(tmp_path)
    h.child.exited = True
    h.launcher.child_eof(h.child)
    respawn = h.spawn.children[-1]
    h.launcher.child_eof(respawn)                         # respawn crashed: back-off armed
    assert h.launcher.retry_respawn_after is not None
    h.launcher.child_eof(h.child)                         # e.g. a broken-pipe client send
    assert len(h.spawn.children) == 2                     # still backing off


def test_a_finished_respawn_settles_the_retry(tmp_path):
    h = Harness(tmp_path)
    h.child.exited = True
    h.launcher.child_eof(h.child)
    respawn = h.spawn.children[-1]
    h.launcher.retry_respawn_after = h.clock() + 30       # a stale armed retry survives the crash path
    h.complete_candidate(respawn)
    assert h.launcher.active.proc is respawn
    assert h.launcher.retry_respawn_after is None
    h.clock.advance(31)
    h.launcher.tick()
    assert len(h.spawn.children) == 2                     # no second respawn fires


def test_a_stale_armed_retry_clears_against_a_live_child(tmp_path):
    h = Harness(tmp_path)
    h.launcher.retry_respawn_after = h.clock() - 1        # armed but the child is healthy
    h.launcher.tick()
    assert h.launcher.retry_respawn_after is None
    assert len(h.spawn.children) == 1                     # no needless respawn


def test_a_failed_retry_spawn_rearms_the_back_off(tmp_path):
    h = Harness(tmp_path)
    h.child.exited = True
    h.launcher.child_eof(h.child)
    h.launcher.child_eof(h.spawn.children[-1])            # respawn crashed: back-off armed
    assert h.launcher.retry_respawn_after is not None
    h.clock.advance(3)
    h.spawn.broken = True
    h.launcher.tick()                                     # the retry fires but spawn fails
    assert len(h.spawn.children) == 2
    assert h.launcher.retry_respawn_after is not None     # re-armed, not silently stuck
    h.spawn.broken = False
    h.clock.advance(30)
    h.launcher.tick()
    assert len(h.spawn.children) == 3                     # the re-armed retry lands


def test_a_slow_crashing_swap_sha_eventually_pins(tmp_path):
    h = Harness(tmp_path)
    for _ in range(3):
        assert h.drift() is True
        candidate = h.spawn.children[-1]
        h.clock.advance(11)                               # past fast_exit_s, inside the timeout
        h.launcher.child_eof(candidate)                   # slow exit: aborts, but it counts
    assert len(h.spawn.children) == 4                     # initial + three attempts, no fourth
    state = launcher_state.read(h.state_path)
    assert state["pinned"] is True and state["pinned_sha"] == B
    assert h.drift() is False
    assert len(h.spawn.children) == 4


def test_turning_self_refresh_off_stops_swaps_on_the_next_check(tmp_path, monkeypatch):
    conf = tmp_path / "agentflow.toml"
    conf.write_text("[mcp]\nself_refresh = true\n", encoding="utf-8")
    h = Harness(tmp_path / "proxy")
    h.launcher.reread_refresh = launcher.refresh_reader(conf)
    conf.write_text("[mcp]\nself_refresh = false\n", encoding="utf-8")
    assert h.drift() is False                           # off: the very next check stops
    assert len(h.spawn.children) == 1
    conf.write_text("[mcp]\nself_refresh = true\n", encoding="utf-8")
    assert h.drift() is True                            # back on: the drift swaps again
    assert len(h.spawn.children) == 2

    seen = {}

    class Recorder:
        def __init__(self, repo, **kwargs):
            seen.update(kwargs)

        def _report(self, text):
            pass

        def run(self):
            pass

    monkeypatch.setenv("AGENTFLOW_CONFIG", str(conf))
    monkeypatch.setattr(launcher, "Launcher", Recorder)
    launcher.main()                                     # main wires the re-read in
    conf.write_text("[mcp]\nself_refresh = false\n", encoding="utf-8")
    assert seen["self_refresh"] is True and seen["reread_refresh"]() is False


def test_a_crash_streak_resets_when_the_swap_target_changes(tmp_path):
    h = Harness(tmp_path)
    for _ in range(2):                                  # two failures on B
        assert h.drift(head=B) is True
        h.clock.advance(11)                             # slow exit: aborts, counts for B
        h.launcher.child_eof(h.spawn.children[-1])
    assert h.launcher.fast_exits == 2 and h.launcher.streak_sha == B
    assert h.drift(head=C) is True                      # the disk moved on to C
    h.clock.advance(1)
    h.launcher.child_eof(h.spawn.children[-1])          # one fast crash on C
    assert h.launcher.pinned is False and h.launcher.pinned_sha is None
    assert h.launcher.fast_exits == 1 and h.launcher.streak_sha == C
    assert len(h.spawn.children) == 5                     # C is simply retried, not pinned
    assert h.launcher.active.proc is h.child


def test_a_child_request_reusing_a_client_id_keeps_the_client_request_in_flight(tmp_path):
    h = Harness(tmp_path)
    h.launcher.client_line(wire({"jsonrpc": "2.0", "id": 7,
                                 "method": "tools/call", "params": {}}))
    h.launcher.child_line(h.child, wire({"jsonrpc": "2.0", "id": 7,
                                         "method": "roots/list", "params": {}}))
    assert h.drift() is True
    assert len(h.spawn.children) == 1                     # id 7 is still in flight
    h.launcher.child_line(h.child, wire({"jsonrpc": "2.0", "id": 7, "result": {}}))
    assert len(h.spawn.children) == 2                     # its real response releases it
