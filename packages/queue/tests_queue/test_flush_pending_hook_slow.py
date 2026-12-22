"""Flow_Budget_Squeeze: the flow lane defers a hook-slow repo's status push to
the full lane - it never skips, shortens or bypasses the hook. Fake push_status
and fake clocks only: no real git push, no sleep."""

import json
from pathlib import Path

import pytest

from directive_queue_mcp import store
from tests_queue.test_commit_status import configure
from tests_queue.test_push_timeout import _committed_pending


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Three real directories as pending repos, a state dir, and a recording
    push_status; `costs` seeds queue-push-cost.json. The pre-flight state
    check is stubbed - these dirs are not git repos, and this file is about
    lanes/costs, not the dirt watch (its own tests live in
    test_flush_pending_defer)."""
    sd = tmp_path / "state"
    sd.mkdir()
    repos = {}
    for name in ("Fast", "Slow", "Declared"):
        (tmp_path / name).mkdir()
        repos[name] = str((tmp_path / name).resolve())
    configure(monkeypatch, tmp_path,
              f'[install]\nstate_dir = "{sd.as_posix()}"\n'
              "[queue.push_timeout_s]\nDeclared = 130\n")
    store._set_pending(list(repos.values()))
    pushed = []
    monkeypatch.setattr(store, "push_status",
                        lambda root: pushed.append(str(root.resolve())) or True)
    monkeypatch.setattr(store, "pending_defer_state", lambda root: None)

    def costs(**by_name):
        (sd / store.PUSH_COST_FILE).write_text(
            json.dumps({repos[k]: v for k, v in by_name.items()}), encoding="utf-8")

    return SimpleWorld(repos, pushed, costs, sd)


class SimpleWorld:
    def __init__(self, repos, pushed, costs, sd):
        self.repos, self.pushed, self.costs, self.sd = repos, pushed, costs, sd


def test_the_flow_lane_defers_a_declared_repo_and_the_full_lane_pushes_it(world):
    world.costs(Fast=3.0)
    out = store.flush_pending(lane="flow")
    assert world.repos["Declared"] not in world.pushed          # never invoked for it
    assert world.repos["Fast"] in world.pushed
    assert {"repo": world.repos["Declared"], "reason": "push deferred: hook"} in out["deferred"]
    assert world.repos["Declared"] in out["pending"]            # stays pending
    out = store.flush_pending(lane="full")
    assert world.repos["Declared"] in world.pushed and out["pending"] == []


def test_a_recorded_20s_cost_defers_and_a_3s_cost_pushes(world):
    world.costs(Slow=20.0, Fast=3.0)
    out = store.flush_pending(lane="flow")
    assert world.repos["Slow"] not in world.pushed
    assert world.repos["Fast"] in world.pushed
    assert [d["repo"] for d in out["deferred"]] == [world.repos["Slow"],
                                                    world.repos["Declared"]] \
        or {d["repo"] for d in out["deferred"]} == {world.repos["Slow"],
                                                    world.repos["Declared"]}


def test_the_flow_lane_result_shape_is_unchanged_when_nothing_defers(world, monkeypatch):
    monkeypatch.setattr(store.config, "push_timeout_s", lambda root, env=None: None)
    out = store.flush_pending(lane="flow")
    assert set(out) == {"pushed", "pending", "dropped"} and out["pending"] == []


def test_an_unreadable_cost_file_reads_as_not_slow(world, monkeypatch):
    monkeypatch.setattr(store.config, "push_timeout_s", lambda root, env=None: None)
    (world.sd / store.PUSH_COST_FILE).write_text("{not json", encoding="utf-8")
    assert store.hook_slow(Path(world.repos["Slow"])) is False
    (world.sd / store.PUSH_COST_FILE).write_text(json.dumps([1, 2]), encoding="utf-8")
    assert store.hook_slow(Path(world.repos["Fast"])) is False
    out = store.flush_pending(lane="flow")
    assert sorted(out["pushed"]) == sorted(world.repos.values())


def test_a_push_wall_time_is_recorded_and_a_fast_failure_does_not_mask_a_slow_hook(
        world, monkeypatch):
    monkeypatch.setattr(store.config, "push_timeout_s", lambda root, env=None: None)
    tick = iter(range(0, 1000, 20))                 # each clock read is 20 s later
    store.flush_pending(lane="flow", clock=lambda: next(tick))
    data = json.loads((world.sd / store.PUSH_COST_FILE).read_text(encoding="utf-8"))
    # _timed_push reads the clock four times inside one attempt (start, the
    # lock-wait clamp, the deadline, the end): 4 reads - 1 = 60 s of tick.
    assert set(data) == set(world.repos.values()) and set(data.values()) == {60.0}
    monkeypatch.setattr(store, "push_status", lambda root: False)
    store._set_pending(list(world.repos.values()))
    store.flush_pending(lane="flow", clock=lambda: 0.0)   # 0 s failure: not recorded
    assert json.loads((world.sd / store.PUSH_COST_FILE).read_text(
        encoding="utf-8")) == data


def test_the_full_lane_goes_cheapest_first_and_rotates_after_a_budget_stop(world,
                                                                          monkeypatch):
    world.costs(Fast=1.0, Slow=9.0, Declared=5.0)
    now = {"t": 0.0}

    def push(root):
        world.pushed.append(str(root.resolve()))
        now["t"] += 10.0                             # every push uses 10 s
        return True

    monkeypatch.setattr(store, "push_status", push)
    out = store.flush_pending(lane="full", budget_s=5.0, clock=lambda: now["t"])
    # the first push always happens; the budget then stops the rest between repos
    assert world.pushed == [world.repos["Fast"]]
    assert set(out["pending"]) == {world.repos["Declared"], world.repos["Slow"]}
    world.pushed.clear()
    store.flush_pending(lane="full", budget_s=5.0, clock=lambda: now["t"])
    assert world.pushed == [world.repos["Declared"]]  # resumes where it stopped


def test_no_lane_ever_passes_no_verify_or_touches_hooks(repo, tmp_path, monkeypatch):
    _committed_pending(repo, tmp_path, monkeypatch,
                       extra_toml=f"[queue.push_timeout_s]\n{repo.name} = 300\n")
    argvs = []
    real_git = store.git

    def spy(repo_root, *args, timeout=None):
        argvs.append(args)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", spy)
    out = store.flush_pending(lane="flow")
    assert out["deferred"] and not any(a[:1] == ("push",) for a in argvs)
    out = store.flush_pending(lane="full")
    assert out["pushed"] == [str(repo.resolve())]
    pushes = [a for a in argvs if a[:1] == ("push",)]
    assert pushes
    for argv in argvs:
        assert "--no-verify" not in argv and "-n" not in argv
        assert not any("hooksPath" in str(tok) for tok in argv)


def test_the_hook_runs_for_a_deferred_repo_when_the_full_lane_pushes_it(
        repo, tmp_path, monkeypatch):
    """The deferred repo's own pre-push hook still fires - on the full lane."""
    _committed_pending(repo, tmp_path, monkeypatch,
                       extra_toml=f"[queue.push_timeout_s]\n{repo.name} = 300\n")
    marker = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text(f'#!/bin/sh\necho ran >> "{marker.as_posix()}"\nexit 0\n',
                    encoding="utf-8")
    hook.chmod(0o755)
    store.flush_pending(lane="flow")
    assert not marker.exists()
    store.flush_pending(lane="full")
    assert marker.exists()


# --- review fixes: pending marks written during a flush are never lost ---------

def test_a_repo_marked_pending_during_a_long_push_stays_pending(world, monkeypatch):
    """The flush's stale snapshot used to overwrite the file: a repo a status write
    marked while another repo pushed was dropped."""
    late = world.sd.parent / "Late"
    late.mkdir()
    late = str(late.resolve())

    def push(root):
        world.pushed.append(str(root.resolve()))
        if len(world.pushed) == 1:
            store._set_pending(store.pending_repos() + [late])   # set_status mid-push
        return True

    monkeypatch.setattr(store, "push_status", push)
    out = store.flush_pending(lane="full")
    assert late in store.pending_repos() and late in out["pending"]
    assert late not in out["pushed"]


def test_a_pushed_repo_that_gets_a_new_commit_afterwards_stays_pending(world, monkeypatch):
    fast = world.repos["Fast"]

    def push(root):
        world.pushed.append(str(root.resolve()))
        return True

    monkeypatch.setattr(store, "push_status", push)
    monkeypatch.setattr(store.config, "push_timeout_s", lambda root, env=None: None)
    real = store._record_push_cost

    def new_commit_lands(repo, seconds):
        real(repo, seconds)
        if repo == fast:                         # after Fast's push, before the flush ends
            store._set_pending(store.pending_repos() + [fast])

    monkeypatch.setattr(store, "_record_push_cost", new_commit_lands)
    store.flush_pending(lane="flow")
    assert fast in store.pending_repos()


def test_a_declared_repo_without_a_recorded_cost_sorts_last_on_the_full_lane(world):
    world.costs(Fast=2.0, Slow=6.0)               # Declared: no record, override 130
    order = store._full_lane_order(list(world.repos.values()))
    assert order == [world.repos["Fast"], world.repos["Slow"], world.repos["Declared"]]
