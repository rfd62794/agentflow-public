"""`agentflow queue status|set|done` - the CLI twin of the queue MCP's
get_directive_status / set_directive_status / mark_done (Queue_Write_CLI).

The CLI only forwards: tests stub `directive_queue_mcp.service` and check the
arguments arrive unchanged, the actor is whatever current_actor() derives from
DQ_ACTOR, a service {"error": ...} passes through with exit 1, and an unset
DQ_ACTOR refuses with exit 2 before the service is ever called. One real
temp-repo round trip (tests_queue's `repo` fixture) proves a transition the
service refuses stays refused through the CLI.
"""

import json

import pytest

from agentflow_loop import cli
from tests_loop.test_cli import write_config
from tests_queue.conftest import _repo_template, repo, run_git  # noqa: F401  (repo is a fixture)


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A loadable agentflow.toml plus an already-satisfied WORKSPACE_ROOT, so
    _export_for_queue's setdefault cannot leak a real value past monkeypatch."""
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "ws"))
    return tmp_path


def test_queue_help_lists_the_three_subcommands(install, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["queue", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for verb in ("status", "set", "done"):
        assert verb in out


def test_status_forwards_and_prints_json(install, monkeypatch, capsys):
    monkeypatch.setenv("DQ_ACTOR", "devin")
    from directive_queue_mcp import service
    seen = {}
    monkeypatch.setattr(service, "status",
                        lambda repo, filename: seen.update(repo=repo, file=filename)
                        or {"status": "Queued"})
    assert cli.main(["queue", "status", "DemoRepo", "D.md"]) == 0
    assert seen == {"repo": "DemoRepo", "file": "D.md"}
    assert json.loads(capsys.readouterr().out) == {"status": "Queued"}


def test_set_forwards_every_argument_unchanged(install, monkeypatch, capsys):
    monkeypatch.setenv("DQ_ACTOR", "devin")
    from directive_queue_mcp import service
    seen = {}

    def fake(repo, filename, status, expected_status, **kw):
        seen.update(args=(repo, filename, status, expected_status), kw=kw)
        return {"status": status}

    monkeypatch.setattr(service, "set_status", fake)
    rc = cli.main(["queue", "set", "DemoRepo", "D.md", "Review",
                   "--expected", "In progress", "--branch", "directive/x",
                   "--assign", "devin", "--note", "work is up"])
    assert rc == 0
    assert seen["args"] == ("DemoRepo", "D.md", "Review", "In progress")
    # actor=/delegated= are never passed - the service derives them.
    assert seen["kw"] == {"assigned_to": "devin", "branch": "directive/x",
                          "note": "work is up"}
    assert json.loads(capsys.readouterr().out) == {"status": "Review"}


def test_set_expected_none_reaches_the_service_as_none(install, monkeypatch, capsys):
    """A new directive has no queue block: the store reads its status as None
    and names it `none` in the refusal, so `--expected none` must arrive as
    None or the first status write can never land from the CLI."""
    monkeypatch.setenv("DQ_ACTOR", "devin")
    from directive_queue_mcp import service
    seen = []
    monkeypatch.setattr(service, "set_status",
                        lambda repo, f, status, expected, **kw: seen.append(expected) or {})
    for word in ("none", "None", " NONE "):
        assert cli.main(["queue", "set", "R", "D.md", "Queued", "--expected", word]) == 0
    assert seen == [None, None, None]
    assert cli.main(["queue", "set", "R", "D.md", "Queued", "--expected", "Draft"]) == 0
    assert seen[-1] == "Draft"


def test_the_actor_is_current_actor_for_each_identity(install, monkeypatch, capsys):
    """The CLI carries no actor of its own: what the service derives from
    DQ_ACTOR is the whole story - install-scoped robert-claude, and the
    dispatched delegate downgrade to plain devin."""
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "set_status",
                        lambda *a, **kw: {"actor": service.current_actor()})
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    assert cli.main(["queue", "set", "R", "D.md", "Blocked",
                     "--expected", "In progress"]) == 0
    assert json.loads(capsys.readouterr().out)["actor"] == "robert-claude"

    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    assert cli.main(["queue", "set", "R", "D.md", "Blocked",
                     "--expected", "In progress"]) == 0
    assert json.loads(capsys.readouterr().out)["actor"] == "devin"


def test_an_unset_dq_actor_refuses_before_the_service(install, monkeypatch, capsys):
    from directive_queue_mcp import service
    called = []
    monkeypatch.setattr(service, "status", lambda *a, **kw: called.append(1) or {})
    monkeypatch.setattr(service, "set_status", lambda *a, **kw: called.append(1) or {})
    monkeypatch.setattr(service, "mark_done", lambda *a, **kw: called.append(1) or {})
    monkeypatch.delenv("DQ_ACTOR", raising=False)
    rc = cli.main(["queue", "set", "R", "D.md", "Blocked", "--expected", "In progress"])
    assert rc == 2
    assert "set DQ_ACTOR to this session's queue identity" in capsys.readouterr().err
    assert called == []


def test_a_service_error_exits_1_with_the_text_unchanged(install, monkeypatch, capsys):
    monkeypatch.setenv("DQ_ACTOR", "devin")
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "set_status",
                        lambda *a, **kw: {"error": "cannot move Draft -> In progress"})
    rc = cli.main(["queue", "set", "R", "D.md", "In progress", "--expected", "Draft"])
    assert rc == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {"error": "cannot move Draft -> In progress"}
    assert "cannot move Draft -> In progress" in out.err


def test_claim_forwards_to_interactive_claim(install, monkeypatch, capsys):
    """`queue claim` (Interactive_Claim_Edge §5): a thin forwarder over
    interactive_claim.claim - the same unchanged argument pass-through and
    exit codes as the other verbs; every gate stays claim()-side."""
    monkeypatch.setenv("DQ_ACTOR", "robert-claude-cloud")
    from directive_queue_mcp import interactive_claim
    seen = {}
    monkeypatch.setattr(interactive_claim, "claim",
                        lambda repo, filename, branch, note, **kw:
                        seen.update(args=(repo, filename, branch, note))
                        or {"status": "In progress"})
    rc = cli.main(["queue", "claim", "DemoRepo", "D.md", "work/x",
                   "--note", "building it by hand"])
    assert rc == 0
    assert seen["args"] == ("DemoRepo", "D.md", "work/x", "building it by hand")
    assert json.loads(capsys.readouterr().out) == {"status": "In progress"}


def test_restamp_head_forwards_to_the_service(install, monkeypatch, capsys):
    """`queue restamp-head` (Restamp_Head_After_Post_Review_Push): the same thin
    forwarder; the descendant guard stays service/store-side."""
    monkeypatch.setenv("DQ_ACTOR", "devin")
    from directive_queue_mcp import service
    seen = {}
    monkeypatch.setattr(service, "restamp_head",
                        lambda repo_name, filename, expected: seen.update(
                            args=(repo_name, filename, expected)) or {"restamped": True})
    assert cli.main(["queue", "restamp-head", "DemoRepo", "D.md"]) == 0
    assert seen["args"] == ("DemoRepo", "D.md", "Review")
    assert json.loads(capsys.readouterr().out) == {"restamped": True}


def test_done_forwards_the_outcome(install, monkeypatch, capsys):
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    from directive_queue_mcp import service
    seen = {}

    def fake(repo, filename, **kw):
        seen.update(args=(repo, filename), kw=kw)
        return {"status": kw.get("outcome")}

    monkeypatch.setattr(service, "mark_done", fake)
    assert cli.main(["queue", "done", "DemoRepo", "D.md",
                     "--outcome", "Superseded"]) == 0
    assert seen == {"args": ("DemoRepo", "D.md"),
                    "kw": {"outcome": "Superseded", "note": ""}}
    assert json.loads(capsys.readouterr().out) == {"status": "Superseded"}


def test_a_refused_transition_passes_through_the_real_service(
        repo, tmp_path, monkeypatch, capsys):
    """The real temp-repo round trip (tests_queue's `repo` fixture): devin's
    Review -> Done is refused by the service's own transition gate, and the
    CLI exits 1 with the refusal dict unchanged - the CLI added no authority
    and no extra gate."""
    # write_config's own ws.mkdir() would collide with the repo fixture's ws;
    # same minimal toml, pointing workspace at the fixture's root.
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{repo.parent.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setenv("WORKSPACE_ROOT", str(repo.parent))
    from directive_queue_mcp import config as qconfig, queue_block as qb
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset())
    monkeypatch.setenv("DQ_ACTOR", "devin")
    path = repo / "docs" / "directives" / "Refused_Directive.md"
    path.write_text("# Refused\n\n" + qb.render(qb.QueueState("Review", "devin")) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")

    rc = cli.main(["queue", "set", "DemoRepo", "Refused_Directive.md", "Done",
                   "--expected", "Review"])

    out = capsys.readouterr()
    assert rc == 1
    error = json.loads(out.out)["error"]
    assert "Robert's call" in error and "'devin'" in error
    assert error in out.err
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Review"


def test_ready_needs_no_actor_and_prints_the_view(install, monkeypatch, capsys):
    """`queue ready` is a report: no DQ_ACTOR needed, exit 0, text or --json."""
    from directive_queue_mcp import ready
    rows = [ready.ReadyRow("A.md", "Approved", "devin", "A", "normal", "why A")]
    held = [ready.HeldRow("B.md", "Queued", "devin", "depends_on", "held for x", "fix")]
    monkeypatch.setattr(ready, "view", lambda repo: ready.View(repo, rows, held, {}))
    assert cli.main(["queue", "ready", "DemoRepo"]) == 0
    out = capsys.readouterr().out
    assert "1. A.md [Approved, devin]" in out and "1 held" in out
    assert cli.main(["queue", "ready", "DemoRepo", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ready"][0]["file"] == "A.md"
    assert doc["held"][0] == {"file": "B.md", "status": "Queued", "assigned_to": "devin",
                              "gate": "depends_on", "reason": "held for x",
                              "fix_hint": "fix"}


def test_ready_on_an_off_limits_repo_prints_nothing(install, monkeypatch, capsys):
    from directive_queue_mcp import ready
    monkeypatch.setattr(ready, "view",
                        lambda repo: ready.View(repo, [], [], {}, off_limits=True))
    assert cli.main(["queue", "ready", "Guarded", "--json"]) == 0
    assert capsys.readouterr().out == ""


def test_claim_next_forwards_to_claim_next(install, monkeypatch, capsys):
    monkeypatch.setenv("DQ_ACTOR", "robert-claude-cloud")
    from directive_queue_mcp import interactive_claim
    seen = {}
    monkeypatch.setattr(interactive_claim, "claim_next",
                        lambda repo, branch, note, **kw:
                        seen.update(args=(repo, branch, note))
                        or {"status": "In progress", "picked": "A.md"})
    monkeypatch.setattr(interactive_claim, "claim",
                        lambda *a, **kw: pytest.fail("plain claim must not run"))
    rc = cli.main(["queue", "claim", "DemoRepo", "--next", "work/x", "--note", "n"])
    assert rc == 0
    assert seen["args"] == ("DemoRepo", "work/x", "n")


def test_claim_next_refusal_names_the_key_through_the_cli(install, monkeypatch, capsys):
    """With [queue] ready_claim unset (the install fixture's toml has none),
    --next exits 1 with the refusal naming the key; plain claim is unchanged."""
    monkeypatch.setenv("DQ_ACTOR", "robert-claude-cloud")
    rc = cli.main(["queue", "claim", "DemoRepo", "--next", "work/x", "--note", "n"])
    out = capsys.readouterr()
    assert rc == 1 and "[queue] ready_claim" in out.err


def test_claim_argument_shapes_are_checked(install, monkeypatch, capsys):
    monkeypatch.setenv("DQ_ACTOR", "robert-claude-cloud")
    assert cli.main(["queue", "claim", "DemoRepo", "D.md", "--next", "b",
                     "--note", "n"]) == 2
    assert cli.main(["queue", "claim", "DemoRepo", "D.md", "--note", "n"]) == 2
