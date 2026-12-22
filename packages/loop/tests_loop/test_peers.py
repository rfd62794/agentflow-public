"""Peers read the status documents other installs publish (collective status spec, directive B).

No real network, gh or processes: `fetch` is tested against a fake subprocess.run and
`cached`/`stale_check` against an injected `fetch` seam. State lives in tmp_path.
"""

import base64
import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import peers

NOW = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
SPEC = {"install": "tower-b", "repo": "Org/AgentFlow", "ref": "status/tower-b",
        "gh_user": "towerbot"}


def doc(**kw):
    d = {"install": "tower-b", "label": "Tower",
         "updated_at": (NOW - timedelta(minutes=3)).isoformat(),
         "head": "a1b2c3d", "behind": 0, "pulse": {"flow": "t"},
         "servers": {"AgentFlow Chat": "Running"},
         "runs": {"agentflow": [{"file": "Web_Runs_Page_Directive.md", "since": "t"}],
                  "other_count": 0},
         "queue": {"agentflow": {"Review": ["X_Directive.md", "Y_Directive.md"]},
                   "other": {"In progress": 0}},
         "budget": ["Claude: ~40% of this window used (est.)"],
         "inflight": [], "last_error": ""}
    d.update(kw)
    return d


def settings(tmp_path, specs=(SPEC,), stale=30):
    return SimpleNamespace(state_dir=tmp_path,
                           collective={"peers": list(specs), "stale_minutes": stale})


def gh_payload(payload) -> str:
    return json.dumps({"content": base64.b64encode(json.dumps(payload).encode()).decode()})


class FakeRun:
    """subprocess.run seam: answers `gh auth token` then `gh api .../contents/status.json`."""

    def __init__(self, payload=None, returncode=0, token="tok-1"):
        self.payload = payload if payload is not None else doc()
        self.returncode = returncode
        self.token = token
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[:2] == ["gh", "auth"]:
            return SimpleNamespace(stdout=f"{self.token}\n", returncode=0)
        out = gh_payload(self.payload) if self.returncode == 0 else ""
        return SimpleNamespace(stdout=out, stderr="boom", returncode=self.returncode)


def test_fetch_decodes_the_gh_contents_response():
    run = FakeRun(payload=doc())
    out = peers.fetch(SPEC, {"run": run})
    assert out["install"] == "tower-b" and out["label"] == "Tower"
    auth, api = run.calls
    assert auth[0] == ["gh", "auth", "token", "-u", "towerbot"]
    assert api[0] == ["gh", "api", "repos/Org/AgentFlow/contents/status.json?ref=status/tower-b"]
    assert api[1]["env"]["GH_TOKEN"] == "tok-1"
    assert api[1]["stdin"] == subprocess.DEVNULL     # hidden: no console input, no window
    assert "creationflags" in api[1]


def test_fetch_is_none_on_any_failure():
    assert peers.fetch(SPEC, {"run": FakeRun(returncode=1)}) is None
    assert peers.fetch(SPEC, {"run": lambda *a, **k: (_ for _ in ()).throw(OSError("no gh"))}) is None
    bad = lambda *a, **k: SimpleNamespace(stdout="not json", returncode=0)
    assert peers.fetch(SPEC, {"run": bad}) is None
    assert peers.fetch(SPEC, {"run": FakeRun(payload=[1, 2])}) is None   # content must be a dict
    assert peers.fetch({"install": "x"}, {"run": FakeRun()}) is None     # missing keys


def test_cached_fetches_each_peer_at_most_once_per_max_age(tmp_path):
    calls = []

    def fetcher(spec):
        calls.append(spec["install"])
        return doc() if spec["install"] == "tower-b" else None

    specs = [SPEC, dict(SPEC, install="gone")]
    s = settings(tmp_path, specs)
    out = peers.cached(s, NOW, {"fetch": fetcher})
    assert calls == ["tower-b", "gone"]
    assert [e["install"] for e in out] == ["tower-b", "gone"]
    assert out[0]["doc"]["label"] == "Tower" and out[0]["error"] == ""
    assert out[0]["fetched_at"] == NOW.isoformat()
    assert out[1]["doc"] is None and out[1]["error"]

    again = peers.cached(s, NOW + timedelta(seconds=239), {"fetch": fetcher})
    assert calls == ["tower-b", "gone"]                # served from peers.json
    assert again[0]["fetched_at"] == NOW.isoformat()

    peers.cached(s, NOW + timedelta(seconds=241), {"fetch": fetcher})
    assert calls == ["tower-b", "gone"] * 2            # max_age expired: refetch

    on_disk = json.loads((tmp_path / "peers.json").read_text(encoding="utf-8"))
    assert [e["install"] for e in on_disk["entries"]] == ["tower-b", "gone"]


def test_cached_survives_a_raising_fetch_and_missing_file(tmp_path):
    s = settings(tmp_path)
    out = peers.cached(s, NOW, {"fetch": lambda spec: (_ for _ in ()).throw(RuntimeError("x"))})
    assert out[0]["doc"] is None and "x" in out[0]["error"]
    assert peers.cached(settings(tmp_path, specs=[]), NOW, {}) == []


def test_line_for_busy_idle_paused_and_quiet_docs():
    assert peers.line(doc(), NOW) == \
        "Tower: 1 run (Web_Runs_Page), 2 in Review, budget ok - pulse 3 min ago"

    busy = doc(runs={"agentflow": [{"file": "A_Directive.md", "since": "t",
                                    "agent": "devin"},
                                   {"file": "B.md", "since": "t",
                                    "agent": "claude-laptop", "lane": "haiku"}],
                     "other_count": 1},
               queue={"agentflow": {"In progress": ["A_Directive.md"],
                                    "Review": ["C_Directive.md"]},
                      "other": {"Review": 2}})
    assert peers.line(busy, NOW) == \
        "Tower: 3 runs (A (devin), B (claude-laptop · haiku)), 1 in progress, " \
        "3 in Review, budget ok - pulse 3 min ago"

    idle = doc(runs={"agentflow": [], "other_count": 0}, queue={"agentflow": {}, "other": {}},
               budget=[])
    assert peers.line(idle, NOW) == "Tower: budget ok - pulse 3 min ago"

    paused = doc(budget=["Devin: 6 runs / 90 min today", "Claude: PAUSED - window used"])
    assert peers.line(paused, NOW) == \
        "Tower: 1 run (Web_Runs_Page), 2 in Review, Claude: PAUSED - window used - pulse 3 min ago"

    adaptive = doc(power={"mode": "adaptive", "effective": "low"})
    assert peers.line(adaptive, NOW).startswith("Tower: adaptive(low) power, ")

    quiet = doc(updated_at=(NOW - timedelta(minutes=45)).isoformat())
    assert peers.line(quiet, NOW, stale_minutes=30) == "Tower: QUIET for 45 min"
    assert "QUIET" not in peers.line(quiet, NOW, stale_minutes=60)


def test_stale_check_notifies_once_each_way(tmp_path):
    s = settings(tmp_path, stale=30)
    sent, current = [], {"doc": doc(updated_at=(NOW - timedelta(minutes=60)).isoformat())}
    seams = {"fetch": lambda spec: current["doc"]}

    msgs = peers.stale_check(s, NOW, seams, sent.append)
    assert len(msgs) == 1 and "quiet" in msgs[0].lower() and sent == msgs
    assert peers.stale_check(s, NOW + timedelta(minutes=1), seams, sent.append) == []

    current["doc"] = doc(updated_at=(NOW + timedelta(minutes=9)).isoformat())
    msgs = peers.stale_check(s, NOW + timedelta(minutes=10), seams, sent.append)
    assert len(msgs) == 1 and "back" in msgs[0].lower()
    assert peers.stale_check(s, NOW + timedelta(minutes=11), seams, sent.append) == []

    current["doc"] = None
    msgs = peers.stale_check(s, NOW + timedelta(minutes=20), seams, sent.append)
    assert len(msgs) == 1 and "read" in msgs[0].lower()
    assert len(sent) == 3                                    # one notification per transition


# capacity_line compares a naive-local busy_until against now: the callers pass
# datetime.now() (naive), so the tests do too - an aware-UTC now would shift the
# reading by the machine's own timezone.
NOW_LOCAL = datetime(2026, 9, 22, 12, 0)


def test_capacity_line_renders_the_headroom_block():
    """The board and `agentflow status` line: slots, free RAM, the busy window -
    straight off the published document."""
    d = doc(capacity={"free_ram_mb": 18432, "agents_running": 1, "agents_max": 2,
                      "busy_until": "2026-09-22T17:00:00"})   # published stamps are naive local
    assert peers.capacity_line(d, NOW_LOCAL) == \
        "Tower: 1/2 slots, 18.0 GB free, busy until 17:00"


def test_capacity_line_handles_the_absent_and_quiet_fields():
    assert peers.capacity_line(doc(), NOW_LOCAL) == ""       # a pre-capacity doc
    assert peers.capacity_line(None, NOW_LOCAL) == ""
    # a busy_until already past says nothing; a note rides along
    d = doc(capacity={"free_ram_mb": 18432, "agents_running": 0, "agents_max": 2,
                      "busy_until": "2026-09-22T11:00:00",
                      "notes": "service live 9-17 local"})
    line = peers.capacity_line(d, NOW_LOCAL)
    assert "busy until" not in line and "service live 9-17 local" in line
    # a block with no usable fields renders nothing rather than a bare label
    assert peers.capacity_line(doc(capacity={}), NOW) == ""


def test_cached_names_a_too_new_document_instead_of_silently_empty(tmp_path):
    """A peer on a newer schema_version is unreadable - and the cache entry's error
    string (what render_line/`agentflow status` already show) says exactly why,
    where before it degraded to a silently empty summary."""
    future = {"schema_version": 9, "install": "x", "label": "x",
              "updated_at": NOW.isoformat()}
    out = peers.cached(settings(tmp_path), NOW, {"fetch": lambda spec: future})
    assert out[0]["doc"] is None
    assert out[0]["error"].startswith("status invalid: schema_version 9")
