"""The `claim-draft` command module is a thin adapter over draft_claims:
settings failure is exit 2, a DraftClaimError is exit 1, and a successful
claim/release prints either the result summary or the whole result as JSON.
"""

import argparse
import json
from types import SimpleNamespace

import pytest

from agentflow_loop import draft_claims
from agentflow_loop.cli_commands import claim_draft


def _args(**overrides):
    values = {
        "file": "Foo_Directive.md",
        "hours": 6.0,
        "release": False,
        "force": False,
        "json_out": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _settings(monkeypatch, tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(claim_draft, "load_settings", lambda: settings)
    return settings


def test_add_parser_builds_the_claim_draft_surface():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    claim_draft.add_parser(sub)

    args = ap.parse_args(["claim-draft", "Foo"])
    assert args.cmd == "claim-draft"
    assert args.file == "Foo"
    assert args.hours == 6
    assert args.release is False
    assert args.force is False
    assert args.json_out is False

    args = ap.parse_args(["claim-draft", "Foo", "--hours", "2.5",
                          "--release", "--force", "--json"])
    assert args.hours == 2.5
    assert args.release is True
    assert args.force is True
    assert args.json_out is True


def test_dispatch_returns_2_before_the_backend_when_settings_do_not_load(monkeypatch):
    monkeypatch.setattr(claim_draft, "load_settings", lambda: None)
    monkeypatch.setattr(draft_claims, "claim",
                        lambda *a, **kw: pytest.fail("claim called"))
    monkeypatch.setattr(draft_claims, "release",
                        lambda *a, **kw: pytest.fail("release called"))

    assert claim_draft.dispatch(_args()) == 2


def test_claim_forwards_arguments_and_prints_summary_then_warnings(
        monkeypatch, tmp_path, capsys):
    settings = _settings(monkeypatch, tmp_path)
    seen = {}

    def fake_claim(got_settings, file, *, hours, force):
        seen.update(settings=got_settings, file=file, hours=hours, force=force)
        return {"summary": "claimed Foo_Directive.md",
                "warnings": ["first warning", "second warning"]}

    monkeypatch.setattr(draft_claims, "claim", fake_claim)
    monkeypatch.setattr(draft_claims, "release",
                        lambda *a, **kw: pytest.fail("release called"))

    rc = claim_draft.dispatch(_args(file="Foo", hours=2.5, force=True))

    assert rc == 0
    assert seen == {"settings": settings, "file": "Foo", "hours": 2.5,
                    "force": True}
    out = capsys.readouterr()
    assert out.out == "claimed Foo_Directive.md\n"
    assert out.err == "warning: first warning\nwarning: second warning\n"


def test_release_calls_release_instead_of_claim(monkeypatch, tmp_path, capsys):
    settings = _settings(monkeypatch, tmp_path)
    seen = {}

    def fake_release(got_settings, file):
        seen.update(settings=got_settings, file=file)
        return {"summary": "released the draft claim on Foo_Directive.md"}

    monkeypatch.setattr(draft_claims, "release", fake_release)
    monkeypatch.setattr(draft_claims, "claim",
                        lambda *a, **kw: pytest.fail("claim called"))

    rc = claim_draft.dispatch(_args(file="Foo", release=True, hours=2.5,
                                    force=True))

    assert rc == 0
    assert seen == {"settings": settings, "file": "Foo"}
    out = capsys.readouterr()
    assert out.out == "released the draft claim on Foo_Directive.md\n"
    assert out.err == ""


def test_a_draft_claim_error_prints_the_error_and_exits_1(
        monkeypatch, tmp_path, capsys):
    _settings(monkeypatch, tmp_path)

    def fake_claim(*args, **kwargs):
        raise draft_claims.DraftClaimError("Foo is already claimed")

    monkeypatch.setattr(draft_claims, "claim", fake_claim)

    assert claim_draft.dispatch(_args()) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "Foo is already claimed\n"


def test_json_output_prints_the_result_instead_of_only_the_summary(
        monkeypatch, tmp_path, capsys):
    _settings(monkeypatch, tmp_path)
    result = {"file": "Foo_Directive.md", "actor": "me",
              "summary": "claimed Foo_Directive.md", "warnings": []}
    monkeypatch.setattr(draft_claims, "claim", lambda *a, **kw: result)

    assert claim_draft.dispatch(_args(json_out=True)) == 0

    out = capsys.readouterr()
    assert out.out == json.dumps(result, indent=1, default=str) + "\n"
    assert json.loads(out.out) == result
    assert out.err == ""
