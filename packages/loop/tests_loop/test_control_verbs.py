"""`agentflow approve` / `agentflow dispatch` - the CLI twins of the MCP
tools approve_directive / dispatch_directive (Cli_Control_Verbs_Directive).

The service is faked: tests check which function is called with which
arguments, that the actor is whatever service.cli_actor() answers, that
every refusal text comes back verbatim with a non-zero exit, and that
--json adds only the `schema` field. No gate lives in the wrapper.
"""

import argparse
import json
import types
from pathlib import Path

import pytest

from agentflow_loop import cli
from agentflow_loop.cli_commands import control_verbs, control_verbs_args
from tests_loop.test_cli import write_config

SCHEMA_PATH = (Path(__file__).resolve().parents[3]
               / "docs" / "schemas" / "cli-control.schema.json")


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A loadable agentflow.toml plus an already-satisfied WORKSPACE_ROOT, so
    _export_for_queue's setdefault cannot leak a real value past monkeypatch."""
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "ws"))
    return tmp_path


def _fake_service(monkeypatch, **impls):
    """directive_queue_mcp.service swapped for a strict stand-in: any service
    attribute the verb touches beyond the named ones (plus cli_actor, the
    CLI's actor resolver) is an AttributeError - so "no other service
    function is called" needs no separate assertion."""
    import directive_queue_mcp
    import directive_queue_mcp.service                              # noqa: F401 - binds the attr
    fake = types.SimpleNamespace(
        cli_actor=lambda env=None: "sentinel-actor", **impls)
    monkeypatch.setattr(directive_queue_mcp, "service", fake)
    return fake


# --- the two verbs call their one service function, and nothing else -------


def test_approve_calls_only_service_approve(install, monkeypatch, capsys):
    seen = {}
    _fake_service(monkeypatch, approve=lambda repo, filename, **kw:
                  seen.update(repo=repo, filename=filename, kw=kw)
                  or {"status": "Approved"})
    assert cli.main(["approve", "DemoRepo", "D.md"]) == 0
    assert seen["repo"] == "DemoRepo" and seen["filename"] == "D.md"
    assert seen["kw"] == {"assigned_to": None, "base_branch": None,
                          "force": None, "lint_override": None,
                          "actor": "sentinel-actor"}       # whatever cli_actor returns
    assert json.loads(capsys.readouterr().out) == {"status": "Approved"}


def test_dispatch_calls_only_service_redispatch(install, monkeypatch, capsys):
    seen = {}
    _fake_service(monkeypatch, redispatch=lambda repo, filename, **kw:
                  seen.update(repo=repo, filename=filename, kw=kw)
                  or {"status": "In progress", "pid": 1234})
    assert cli.main(["dispatch", "DemoRepo", "D.md"]) == 0
    assert seen["repo"] == "DemoRepo" and seen["filename"] == "D.md"
    assert seen["kw"] == {"actor": "sentinel-actor"}       # the MCP tool takes no options
    assert json.loads(capsys.readouterr().out) == {"status": "In progress",
                                                   "pid": 1234}


def test_both_verbs_are_registered():
    assert cli.COMMANDS[control_verbs.NAME] == "control_verbs"
    assert cli.COMMANDS[control_verbs.DISPATCH.NAME] == "control_verbs:DISPATCH"


def test_approve_forwards_the_mcp_options_unchanged(install, monkeypatch, capsys):
    seen = {}
    _fake_service(monkeypatch, approve=lambda repo, filename, **kw:
                  seen.update(kw=kw) or {"status": "Approved"})
    rc = cli.main(["approve", "DemoRepo", "D.md", "--assign", "devin",
                   "--base-branch", "directive/phase-one",
                   "--force", "the Review pile drain is stuck",
                   "--lint-override", "the Status row wording predates the linter"])
    assert rc == 0
    assert seen["kw"] == {"assigned_to": "devin",
                          "base_branch": "directive/phase-one",
                          "force": "the Review pile drain is stuck",
                          "lint_override": "the Status row wording predates the linter",
                          "actor": "sentinel-actor"}
    capsys.readouterr()


# --- refusals relay verbatim with a non-zero exit ---------------------------

_REFUSALS = [
    "directive lint: | Status | must be one of Draft, Queued, ...",
    "held: the repo is at its in-progress cap (3)",
    "held: overlap: hot file packages/loop/agentflow_loop/cli.py is "
    "also cited by Other_Directive.md",
    "approving is Robert's call",
]


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_approve_refusals_relay_verbatim(install, monkeypatch, capsys, refusal):
    _fake_service(monkeypatch, approve=lambda *a, **kw: {"error": refusal})
    assert cli.main(["approve", "DemoRepo", "D.md"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {"error": refusal}
    assert refusal in out.err


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_dispatch_refusals_relay_verbatim(install, monkeypatch, capsys, refusal):
    _fake_service(monkeypatch, redispatch=lambda *a, **kw: {"error": refusal})
    assert cli.main(["dispatch", "DemoRepo", "D.md"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {"error": refusal}
    assert refusal in out.err


def test_a_refusal_under_json_still_exits_nonzero(install, monkeypatch, capsys):
    refusal = "re-dispatching is Robert's call"
    _fake_service(monkeypatch, redispatch=lambda *a, **kw: {"error": refusal})
    assert cli.main(["dispatch", "DemoRepo", "D.md", "--json"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {"error": refusal, "schema": "control/1"}
    assert refusal in out.err


# --- the option list mirrors the MCP tools, and no more ---------------------


def _option_strings(add):
    ap = argparse.ArgumentParser(prog="agentflow")
    parser = add(ap.add_subparsers())
    return {opt for action in parser._actions for opt in action.option_strings}


def test_approve_parser_mirrors_approve_directive_and_no_more(install):
    assert _option_strings(control_verbs_args.add_approve_parser) == {
        "-h", "--help", "--json",
        "--assign", "--base-branch", "--force", "--lint-override"}


def test_dispatch_parser_mirrors_dispatch_directive_and_no_more(install):
    assert _option_strings(control_verbs_args.add_dispatch_parser) == {
        "-h", "--help", "--json", "--force"}


def test_dispatch_force_reaches_redispatch(install, monkeypatch, capsys):
    seen = {}
    _fake_service(monkeypatch, redispatch=lambda repo, filename, **kw:
                  seen.update(kw) or {"status": "In progress"})
    assert cli.main(["dispatch", "DemoRepo", "D.md", "--force", "limit lifted"]) == 0
    assert seen == {"actor": "sentinel-actor", "force": "limit lifted"}


@pytest.mark.parametrize("blank", ("", "   "))
def test_dispatch_force_without_a_reason_is_refused(install, monkeypatch, capsys, blank):
    called = []
    _fake_service(monkeypatch, redispatch=lambda *a, **kw: called.append(1) or {})
    assert cli.main(["dispatch", "R", "D.md", "--force", blank]) == 2
    assert called == []
    assert "--force requires a non-empty reason" in capsys.readouterr().err


def test_an_identity_option_is_not_accepted(install, monkeypatch, capsys):
    called = []
    _fake_service(monkeypatch,
                  approve=lambda *a, **kw: called.append("approve") or {},
                  redispatch=lambda *a, **kw: called.append("dispatch") or {})
    for argv in (["approve", "R", "D.md", "--as", "robert-claude"],
                 ["approve", "R", "D.md", "--actor", "devin"],
                 ["dispatch", "R", "D.md", "--as", "robert-claude"],
                 ["dispatch", "R", "D.md", "--via-chat"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2
        capsys.readouterr()
    assert called == []


def test_an_identity_option_is_not_accepted_on_approve_either(install, monkeypatch):
    """--via-chat is approve_directive's Tobor-only flag: the CLI option list
    names it nowhere, so the parser refuses it like every other extra flag."""
    _fake_service(monkeypatch, approve=lambda *a, **kw: {})
    with pytest.raises(SystemExit) as exc:
        cli.main(["approve", "R", "D.md", "--via-chat"])
    assert exc.value.code == 2


# --- --force / --lint-override each require a non-empty reason ---------------


@pytest.mark.parametrize("opt", ("--force", "--lint-override"))
@pytest.mark.parametrize("blank", ("", "   "))
def test_an_override_without_a_reason_is_refused(
        install, monkeypatch, capsys, opt, blank):
    called = []
    _fake_service(monkeypatch,
                  approve=lambda *a, **kw: called.append(1) or {})
    assert cli.main(["approve", "R", "D.md", opt, blank]) == 2
    assert called == []                                   # the service never ran
    assert f"{opt} requires a non-empty reason" in capsys.readouterr().err


# --- --json: the service result plus schema --------------------------------


def _check_type(value, expected) -> bool:
    for kind in expected if isinstance(expected, list) else [expected]:
        if kind == "null" and value is None:
            return True
        if kind == "string" and isinstance(value, str):
            return True
        if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if kind == "number" and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            return True
        if kind == "boolean" and isinstance(value, bool):
            return True
        if kind == "object" and isinstance(value, dict):
            return True
        if kind == "array" and isinstance(value, list):
            return True
    return False


def _validate(value, schema, path="$"):
    """The small slice of JSON Schema cli-control.schema.json uses: type,
    const, required, properties, items, anyOf, additionalProperties."""
    if "const" in schema:
        assert value == schema["const"], \
            f"{path}: {value!r} != const {schema['const']!r}"
    if "type" in schema:
        assert _check_type(value, schema["type"]), \
            f"{path}: {value!r} is not {schema['type']}"
    for branch in schema.get("anyOf", ()):
        try:
            _validate(value, branch, path)
            break
        except AssertionError:
            continue
    else:
        assert not schema.get("anyOf"), f"{path}: no anyOf branch matched {value!r}"
    if isinstance(value, dict):
        for key in schema.get("required", ()):
            assert key in value, f"{path}: missing required {key!r}"
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, val in value.items():
            if key in props:
                _validate(val, props[key], f"{path}.{key}")
            else:
                assert additional, f"{path}: unexpected property {key!r}"
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _validate(item, schema["items"], f"{path}[{index}]")


def test_json_is_the_service_result_plus_schema(install, monkeypatch, capsys):
    result = {"repo": "DemoRepo", "file": "D.md",
              "rel": "docs/directives/D.md", "status": "Approved",
              "assigned_to": "devin-laptop", "branch": None,
              "dispatch": "deferred", "dispatch_on": "laptop"}
    _fake_service(monkeypatch, approve=lambda *a, **kw: dict(result))
    assert cli.main(["approve", "DemoRepo", "D.md", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {**result, "schema": "control/1"}


def test_json_output_validates_against_the_schema(install, monkeypatch, capsys):
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    dispatched = {"repo": "DemoRepo", "file": "D.md",
                  "rel": "docs/directives/D.md", "status": "In progress",
                  "assigned_to": "devin", "branch": "directive/d",
                  "pid": 1234, "workdir": "C:/wt/DemoRepo--directive-d",
                  "log_path": "C:/state/dispatch_logs/x.log",
                  "sandbox_grants": ["Exec(uv run pytest)"]}
    _fake_service(monkeypatch,
                  approve=lambda *a, **kw: dict(dispatched),
                  redispatch=lambda *a, **kw: {"error": "held for unmet dependencies: X.md",
                                               "status": "Approved", "held": ["X.md"]})
    assert cli.main(["approve", "DemoRepo", "D.md", "--json"]) == 0
    _validate(json.loads(capsys.readouterr().out), schema)
    assert cli.main(["dispatch", "DemoRepo", "D.md", "--json"]) == 1
    _validate(json.loads(capsys.readouterr().out), schema)
