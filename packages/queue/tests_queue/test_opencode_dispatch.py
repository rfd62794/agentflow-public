"""The opencode lane at the dispatcher seam: a drain's pick goes through
service._dispatch like every lane, so the worktree, prompt, claim, status-log
line and run record are the queue's own. runner.launch is faked: no live
opencode call."""

from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import config, runner, service, store
from directive_queue_mcp import queue_block as qb
from tests_queue.conftest import run_git
from tests_queue.test_service import _lane_install, ws  # noqa: F401 - fixture

MODEL = "opencode-go/claude-haiku-5-5"
FILE = "Auto_untested-module-thing-py.md"
POLICY = ("authorised:\n"
          "  - kind: untested-module\n"
          "    repos: [DemoRepo]\n"
          "    max_files: 2\n")


def _policy_row(repo, *, needs=(), name=FILE, status="Queued"):
    body = "# Auto: tests for thing.py\n\nAdd tests for `thing.py`.\n"
    if needs:
        body += "\n## Sandbox needs\n\n" + "".join(f"- {rule}\n" for rule in needs)
    path = repo / "docs" / "directives" / name
    path.write_text(body + "\n" + qb.render(qb.QueueState(status, "devin",
                                                          policy="untested-module")) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "policy directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def state_branch(repo):
    return store.read_state(repo / "docs" / "directives" / FILE).branch


def test_a_policy_row_routes_to_an_opencode_run_end_to_end(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, POLICY, cheap_model=None)
    path = _policy_row(repo, needs=["Exec(uv run pytest)"])

    out = service.approve("DemoRepo", FILE, actor=qb.POLICY_ACTOR,
                          lane_kind="opencode", lane_model=MODEL)

    assert out["status"] == "In progress", out
    (cmd, cwd), = launched
    workdir = tmp_path / "wt" / "DemoRepo--demorepo-auto-untested-module-thing-py"
    assert Path(cwd) == workdir
    assert state_branch(repo) == "directive/demorepo-auto-untested-module-thing-py"
    prompt = Path(cmd[cmd.index("--prompt-file") + 1])
    assert prompt.parent == config.DISPATCH_LOG_DIR and prompt.name.endswith(".prompt.md")
    assert cmd == ["C:/bin/opencode.exe", "-m", "agentflow_loop.cli", "opencode", "run",
                   str(workdir), "--prompt-file", str(prompt), "--model", MODEL,
                   "--directive", FILE]
    text = prompt.read_text(encoding="utf-8")
    head, _, body = text.partition("\n\n--- directive ---\n\n")
    assert f"directive at {workdir / 'docs' / 'directives' / FILE} " in head
    assert "Never push" in head and "has no directive-queue tools" in head
    assert "call the directive-queue tool set_directive_status(" not in head
    assert body.startswith("# Auto: tests for thing.py\n\nAdd tests for `thing.py`.")
    state = store.read_state(path)
    assert state.assigned_to == "devin"           # the row keeps its assignee
    line = next(e for e in state.log if "Approved → In progress" in e)
    assert f"dispatched opencode on {config.INSTALL_NAME or 'unconfigured'} in {workdir}" in line
    assert f"; lane=opencode; model={MODEL}; " in line and "; agent_id=" in line


def test_the_drain_launches_through_the_dispatcher(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, POLICY, cheap_model=None)
    _policy_row(repo)
    from agentflow_free import opencode_usage
    from agentflow_loop import opencode_lane
    reads = []
    reading = opencode_usage.UsageReading({n: opencode_usage.Window("ok", 5.0, None)
                                           for n in opencode_usage.WINDOW_NAMES})
    monkeypatch.setattr(opencode_usage, "read_usage", lambda s: reads.append(1) or reading)
    settings = SimpleNamespace(
        opencode={"enabled": True, "allowed_repos": ["DemoRepo"], "models": [MODEL]},
        state_dir=tmp_path / "state", protected=frozenset())
    lines = []
    assert opencode_lane.drain(settings, out=lines.append) == 0
    assert len(launched) == 1 and reads == [1]
    assert lines[0].startswith(f"launched DemoRepo/{FILE} on opencode: model={MODEL} (toml); "
                               "status=In progress")
    assert lines[-1] == "opencode drain: launched 1 of 1 eligible (0 ineligible); weekly 5%"


def test_a_protected_repo_is_never_routed(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, POLICY, cheap_model=None)
    _policy_row(repo)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    out = service.approve("DemoRepo", FILE, actor=qb.POLICY_ACTOR,
                          lane_kind="opencode", lane_model=MODEL)
    assert "error" in out and launched == []


def test_an_out_of_worktree_need_is_refused_at_the_choke_point(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, POLICY, cheap_model=None)
    path = _policy_row(repo, needs=["Read(../Elsewhere/notes.md)"], status="Approved")
    out = service.redispatch("DemoRepo", FILE, actor="agentflow-tick",
                             lane_kind="opencode", lane_model=MODEL)
    assert launched == []
    assert "sandbox needs refused" in out["error"]
    assert "Read(../Elsewhere/notes.md) reaches outside the worktree" in out["error"]
    assert store.read_state(path).status == "Approved"


def test_a_human_row_and_an_unknown_lane_are_refused(ws, tmp_path, monkeypatch):
    repo, launched = ws
    path = repo / "docs" / "directives" / "Hand.md"
    path.write_text("# Hand\n\n" + qb.render(qb.QueueState("Approved", "robert")) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "hand")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.redispatch("DemoRepo", "Hand.md", actor="agentflow-tick",
                             lane_kind="opencode", lane_model=MODEL)
    assert "never rerouted" in out["error"] and launched == []
    out = service.redispatch("DemoRepo", "Hand.md", actor="agentflow-tick", lane_kind="gcp")
    assert "unknown dispatch lane" in out["error"]


def test_build_command_for_the_opencode_lane():
    cmd = runner.build_command("opencode", "uv", "p", None, model=MODEL, filename=FILE,
                               prompt_file=Path("/s/p.prompt.md"), workdir=Path("/w/wt"))
    assert cmd[:2] == ["uv", "run"] and cmd[4:] == [
        "agentflow", "opencode", "run", str(Path("/w/wt")), "--prompt-file",
        str(Path("/s/p.prompt.md")), "--model", MODEL, "--directive", FILE]


# --- Lane-routed dispatch through the gates (reviewer follow-up from #1363) ---
# `_dispatch` swaps the agent for `lane_kind` and passes `agent=agent` to
# dispatch_gates.explain. These drive the real `_dispatch` end to end, so passing
# the row's own assignee to explain (`agent=state.assigned_to`) fails each one.

def _routed(repo, assignee, monkeypatch):
    """An Approved row assigned to `assignee`, plus its info and state, on an
    install named "test" (so a host-scoped assignee is refused as itself)."""
    from directive_queue_mcp.scanner import parse_directive
    from tests_queue.test_service import add_directive
    monkeypatch.setattr(config, "INSTALL_NAME", "test")
    path = add_directive(repo, "Approved", assignee)
    return path, parse_directive("DemoRepo", path), store.read_state(path)


def _launched_on_opencode(out, launched, path, assignee):
    assert out["status"] == "In progress", out
    (cmd, _cwd), = launched
    assert cmd[cmd.index("--model") + 1] == MODEL
    state = store.read_state(path)
    assert state.status == "In progress" and state.assigned_to == assignee
    line = next(e for e in state.log if "Approved → In progress" in e)
    assert "dispatched opencode on test" in line and "; lane=opencode; " in line


def test_a_host_scoped_row_routed_to_opencode_is_not_refused_for_host_scope(
        ws, monkeypatch):
    repo, launched = ws
    assert qb.HOST_SCOPED["claude-laptop"] != "test"
    path, info, state = _routed(repo, "claude-laptop", monkeypatch)
    as_itself = service._dispatch(info, state)
    assert "claude-laptop must be approved from that install" in as_itself["error"]
    assert launched == []
    out = service._dispatch(info, store.read_state(path),
                            lane_kind="opencode", lane_model=MODEL)
    assert "must be approved from that install" not in out.get("error", "")
    _launched_on_opencode(out, launched, path, "claude-laptop")


def test_the_budget_gate_charges_the_lane_not_the_row_assignee(ws, monkeypatch):
    from directive_queue_mcp import budget_gate
    repo, launched = ws
    path, info, state = _routed(repo, "devin", monkeypatch)
    charged = []
    monkeypatch.setattr(budget_gate, "hold",
                        lambda root, queue, who, **k: charged.append(who)
                        or (["devin over its week"] if who == "devin" else []))
    out = service._dispatch(info, state, lane_kind="opencode", lane_model=MODEL)
    assert charged == ["opencode"]
    assert "held for budget" not in out.get("error", "")
    _launched_on_opencode(out, launched, path, "devin")


def test_a_self_claiming_row_routed_to_opencode_is_not_held_as_self_claiming(
        ws, monkeypatch):
    repo, launched = ws
    assert "claude-cloud" in qb.SELF_CLAIMING
    path, info, state = _routed(repo, "claude-cloud", monkeypatch)
    as_itself = service._dispatch(info, state)
    assert as_itself["error"] == "claude-cloud claims its own work; nothing to dispatch"
    assert launched == []
    out = service._dispatch(info, store.read_state(path),
                            lane_kind="opencode", lane_model=MODEL)
    assert "claims its own work" not in out.get("error", "")
    _launched_on_opencode(out, launched, path, "claude-cloud")
