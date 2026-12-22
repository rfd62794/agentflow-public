"""spawn_dry_run.run: the cloud-devin dry-run router and request preview.

All offline: the repo/base-branch seams and the pilot preparation seam are
monkeypatched, so these tests exercise the module's own branches without a
checkout, a gh call, a key read or any HTTP client.
"""

import json
from types import SimpleNamespace

from agentflow_loop.cloud_agents import (
    dispatch_launch, lane, repo_url, spawn_dry_run, spawn_live)
from agentflow_loop.cloud_agents.settings import CloudSettings, PilotCaps
from directive_queue_mcp import config as queue_config


def _args(tmp_path, text="the directive body\n", **over):
    body = tmp_path / "body.md"
    body.write_text(text, encoding="utf-8")
    base = dict(repo="R", slug="x", where="cloud-devin", dry_run=True,
                body_file=body)
    base.update(over)
    return SimpleNamespace(**base)


def _settings(tmp_path):
    return SimpleNamespace(name="install", source=None,
                           state_dir=tmp_path / "state")


def _builder_seams(monkeypatch, *, acu_limit=7):
    monkeypatch.setattr(spawn_dry_run.cloud_settings, "load",
                        lambda settings: CloudSettings(max_acu_limit=acu_limit))
    monkeypatch.setattr(spawn_dry_run, "_base_for", lambda repo: "master")
    monkeypatch.setattr(repo_url, "canonical_repo_url",
                        lambda repo: "https://github.com/acct/R")


class _UnreadableBody:
    def read_text(self, *args, **kwargs):
        raise AssertionError("the body file was read")


def test_read_body_file_strips_only_a_leading_bom(tmp_path):
    body = tmp_path / "body.md"
    body.write_bytes(b"\xef\xbb\xbfhello\ninner \xef\xbb\xbf marker\n")
    assert spawn_dry_run.read_body_file(body) == "hello\ninner \ufeff marker\n"


def test_protected_repo_refuses_before_reading_the_body(tmp_path, monkeypatch,
                                                        capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", {"R"})
    args = _args(tmp_path, body_file=_UnreadableBody())
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 2
    captured = capsys.readouterr()
    assert "R is protected; cloud agents never run there" in captured.err
    assert captured.out == ""


def test_cloud_claude_refuses_before_reading_the_body(tmp_path, monkeypatch,
                                                      capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    args = _args(tmp_path, where="cloud-claude", body_file=_UnreadableBody())
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 2
    captured = capsys.readouterr()
    assert "cloud-claude is not built yet (D3)" in captured.err
    assert captured.out == ""


def test_live_route_delegates_without_reading_the_body(tmp_path, monkeypatch):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    calls = []

    def fake_run(args, settings):
        calls.append((args, settings))
        return 7

    monkeypatch.setattr(spawn_live, "run", fake_run)
    args = _args(tmp_path, dry_run=False, body_file=_UnreadableBody())
    settings = _settings(tmp_path)
    assert spawn_dry_run.run(args, settings) == 7
    assert calls == [(args, settings)]


def test_dry_run_requires_a_body_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    args = _args(tmp_path, body_file=None)
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 2
    captured = capsys.readouterr()
    assert "--where cloud-devin --dry-run needs --body-file" in captured.err
    assert captured.out == ""


def test_an_unreadable_body_file_is_a_refusal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    missing = tmp_path / "missing.md"
    args = _args(tmp_path, body_file=missing)
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 2
    captured = capsys.readouterr()
    assert f"spawn: --body-file {missing}:" in captured.err
    assert captured.out == ""


def test_builder_dry_run_prints_the_session_request(tmp_path, monkeypatch,
                                                    capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    _builder_seams(monkeypatch, acu_limit=7)
    args = _args(tmp_path)                       # no .pr attribute: builder flow
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "POST https://api.devin.ai/v3/organizations/<org id>/sessions" in captured.out
    assert "Authorization: Bearer ***" in captured.out
    assert "admission: not evaluated (D2)" in captured.out
    assert "DRY RUN - nothing sent" in captured.out

    out = captured.out
    request = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert request["max_acu_limit"] == 7
    assert request["title"] == "x"
    assert request["secret_ids"] == []
    assert request["structured_output_required"] is True
    assert len(request["tags"]) == 4
    assert request["tags"][0] == "agentflow"
    assert request["tags"][1] == "x"
    assert request["tags"][2].startswith("spawn-dry-")
    assert request["tags"][3] == "install"

    prompt = request["prompt"]
    assert prompt.startswith(f"Run id: {request['tags'][2]}\n")
    assert "Repository: https://github.com/acct/R" in prompt
    assert "Base branch: master" in prompt
    assert "Target branch: directive/x" in prompt
    assert "the directive body" in prompt


def test_missing_canonical_remote_uses_the_flagged_guess(tmp_path, monkeypatch,
                                                         capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(spawn_dry_run.cloud_settings, "load",
                        lambda settings: CloudSettings())
    monkeypatch.setattr(spawn_dry_run, "_base_for", lambda repo: "main")
    monkeypatch.setattr(repo_url, "canonical_repo_url", lambda repo: None)
    monkeypatch.setattr(queue_config, "canonical_account",
                        lambda repo: "canonical-acct")
    assert spawn_dry_run.run(_args(tmp_path), _settings(tmp_path)) == 0
    captured = capsys.readouterr()
    assert "repo url: unverified guess" in captured.err
    out = captured.out
    request = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert "Repository: https://github.com/canonical-acct/R" in request["prompt"]


def test_a_secret_like_body_is_refused_by_the_prompt_scan(tmp_path, monkeypatch,
                                                          capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    _builder_seams(monkeypatch)
    secretish = "apk_" + "x" * 8
    args = _args(tmp_path, text=f"use {secretish} here\n")
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 2
    captured = capsys.readouterr()
    assert "cloud prompt refused: secret-like pattern" in captured.err
    assert "apk_" in captured.err
    assert secretish not in captured.err
    assert captured.out == ""


def test_configured_pilot_without_pr_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    cfg = CloudSettings(pilot=PilotCaps(configured=True))
    monkeypatch.setattr(spawn_dry_run.cloud_settings, "load",
                        lambda settings: cfg)
    assert spawn_dry_run.run(_args(tmp_path), _settings(tmp_path)) == 2
    captured = capsys.readouterr()
    assert "--pr <n> is required" in captured.err
    assert "a pilot cloud row reviews a named PR" in captured.err
    assert captured.out == ""


def _pilot_seams(tmp_path, monkeypatch, prepared):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(queue_config, "WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(spawn_dry_run.cloud_settings, "load",
                        lambda settings: CloudSettings())
    monkeypatch.setattr(spawn_dry_run, "_base_for", lambda repo: "master")
    rows = [{"where": "local"}]
    monkeypatch.setattr(lane, "_read_runs", lambda settings: rows)
    calls = []

    def fake_prepare(**kwargs):
        calls.append(kwargs)
        return prepared

    monkeypatch.setattr(dispatch_launch, "prepare_review", fake_prepare)
    return calls, rows


def test_pr_alone_routes_to_the_review_preview_without_a_key(tmp_path,
                                                             monkeypatch,
                                                             capsys):
    prepared = SimpleNamespace(prompt_text="the review prompt")
    calls, rows = _pilot_seams(tmp_path, monkeypatch, (prepared, None))
    args = _args(tmp_path, pr=12)
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 0
    [call] = calls
    assert call["repo"] == "R" and call["slug"] == "x"
    assert call["repo_root"] == tmp_path / "R"
    assert call["base_branch"] == "master"
    assert call["run_id"].startswith("spawn-dry-")
    assert call["rows"] is rows
    assert call["protected"] == frozenset()
    assert call["need_key"] is False
    assert call["directive_text"] == "the directive body\n\nReview-PR: 12\n"

    captured = capsys.readouterr()
    assert captured.err == ""
    out = captured.out
    request = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert request["prompt"] == "the review prompt"
    assert "DRY RUN - nothing sent" in out


def test_an_existing_review_pr_marker_is_not_duplicated(tmp_path, monkeypatch,
                                                        capsys):
    prepared = SimpleNamespace(prompt_text="review")
    text = "review this\n\nReview-PR: 12\n"
    calls, _rows = _pilot_seams(tmp_path, monkeypatch, (prepared, None))
    args = _args(tmp_path, text=text, pr=12)
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 0
    assert calls[0]["directive_text"] == text
    assert calls[0]["directive_text"].count("Review-PR:") == 1
    capsys.readouterr()


def test_pilot_prepare_refusal_is_reported(tmp_path, monkeypatch, capsys):
    calls, _rows = _pilot_seams(tmp_path, monkeypatch, (None, "gate says no"))
    args = _args(tmp_path, pr=12)
    assert spawn_dry_run.run(args, _settings(tmp_path)) == 2
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert "spawn: pilot refused: gate says no" in captured.err
    assert captured.out == ""
