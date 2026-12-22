"""reverdict_free: the free lane's re-verdict path on trivial deltas.

The seams are the lane's own: client.ask is faked for the prompt/parse
tests (the free_persona_call pattern) and a fake opener drives the real
client for the wiring test. Never raises: every failure folds into
(False, reason, meta).
"""

import json
from types import SimpleNamespace

from agentflow_loop import reverdict_free

ITEM = {"pr": 12, "branch": "feat/x", "base_head": "aaa111",
        "new_head": "bbb222",
        "findings": [{"file": "src/a.py", "line": 10,
                      "scenario": "removed test not replaced"},
                     "bare finding string"],
        "diff": "diff --git a/src/a.py b/src/a.py\n+    the fix"}


def _settings(tmp_path, **free):
    free.setdefault("providers", ["groq"])
    free.setdefault("models", {"groq": "gq-model"})
    return SimpleNamespace(free=free, secrets_file=None,
                           state_dir=tmp_path / "state")


def _fake_ask(monkeypatch, reply):
    """Replace client.ask with a recording fake; returns the calls list."""
    calls = []

    def fake_ask(lane_cfg, prompt, **kw):
        calls.append({"prompt": prompt, "kind": kw.get("kind")})
        return reply

    monkeypatch.setattr(reverdict_free.client, "ask", fake_ask)
    return calls


def _reply(verdict="fixed", per_finding=None):
    if per_finding is None:
        per_finding = [{"finding": "F1", "verdict": "fixed", "note": "test restored"},
                       {"finding": "F2", "verdict": "fixed", "note": "renamed"}]
    return json.dumps({"verdict": verdict, "per_finding": per_finding})


def test_the_prompt_names_the_findings_and_the_delta(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok and result["verdict"] == "fixed"
    assert len(calls) == 1 and calls[0]["kind"] == "verify"
    prompt = calls[0]["prompt"]
    assert "[F1] src/a.py:10 removed test not replaced" in prompt
    assert "[F2] bare finding string" in prompt
    assert "git diff aaa111..bbb222" in prompt
    assert "+    the fix" in prompt
    assert "branch feat/x" in prompt and "PR 12" in prompt


def test_the_output_contract_is_the_last_paragraph(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    reverdict_free.reverdict(_settings(tmp_path), ITEM)
    prompt = calls[0]["prompt"]
    contract_at = prompt.find("Output contract:")
    assert contract_at > 0
    assert prompt[contract_at:].count("{") >= 1
    assert "fixed" in prompt[contract_at:]
    assert "per_finding" in prompt[contract_at:]
    assert "Keep the reply short" in prompt[:contract_at]
    # nothing follows the contract paragraph
    assert prompt.rstrip().endswith("anywhere in the reply.")


def test_result_carries_the_structured_verdict_and_raw(tmp_path, monkeypatch):
    reply = _reply("not-fixed",
                   [{"finding": "F1", "verdict": "fixed", "note": "restored"},
                    {"finding": "F2", "verdict": "not-fixed", "note": "still gone"}])
    _fake_ask(monkeypatch, (True, reply, {"provider": "groq", "model": "m"}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok and result["verdict"] == "not-fixed"
    assert result["raw"] == reply
    assert result["per_finding"][1]["verdict"] == "not-fixed"
    assert result["pr"] == 12 and result["new_head"] == "bbb222"
    assert meta["provider"] == "groq"


def test_the_delta_comes_from_git_when_no_diff_is_given(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    seen = []

    def git(repo, *args):
        seen.append((repo, args))
        return 0, "diff --git a/b b/b\n+changed"

    item = {k: v for k, v in ITEM.items() if k != "diff"}
    item["repo"] = str(tmp_path)
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), item, git=git)
    assert ok
    assert seen == [(str(tmp_path), ("diff", "aaa111..bbb222"))]
    assert "+changed" in calls[0]["prompt"]


def test_a_git_failure_folds_into_false(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))

    def git(repo, *args):
        return 128, "fatal: bad revision 'aaa111..bbb222'"

    item = {k: v for k, v in ITEM.items() if k != "diff"}
    item["repo"] = str(tmp_path)
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), item, git=git)
    assert not ok and "bad revision" in reason and calls == []


def test_a_non_sha_head_refuses_before_git_runs(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    seen = []

    def git(repo, *args):
        seen.append(args)
        return 0, "diff --git a/b b/b\n+x"

    item = {k: v for k, v in ITEM.items() if k != "diff"}
    item["repo"] = str(tmp_path)
    item["base_head"] = "--upload-pack=echo hi"
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), item, git=git)
    assert not ok and "sha" in reason and seen == [] and calls == []


def test_no_delta_and_no_repo_folds_into_false(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    item = {k: v for k, v in ITEM.items() if k != "diff"}
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), item)
    assert not ok and "no delta" in reason and calls == []


def test_no_findings_folds_into_false(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), {"diff": "d"})
    assert not ok and "no findings" in reason and calls == []


def test_a_fenced_json_verdict_parses(tmp_path, monkeypatch):
    reply = "All done.\n```json\n" + _reply("fixed") + "\n```\n"
    _fake_ask(monkeypatch, (True, reply, {}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok and result["verdict"] == "fixed"


def test_a_bare_object_verdict_parses(tmp_path, monkeypatch):
    _fake_ask(monkeypatch, (True, _reply("not-fixed", []), {}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok and result["verdict"] == "not-fixed"
    assert result["per_finding"] == []


def test_a_mid_prose_verdict_parses(tmp_path, monkeypatch):
    reply = ("I looked at the delta. Answer: " + _reply("unclear", [])
             + " That is my verdict.")
    _fake_ask(monkeypatch, (True, reply, {}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok and result["verdict"] == "unclear"


def test_the_last_qualifying_object_wins(tmp_path, monkeypatch):
    reply = (_reply("unclear", []) + "\ncorrection:\n" + _reply("fixed", []))
    _fake_ask(monkeypatch, (True, reply, {}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok and result["verdict"] == "fixed"


def test_malformed_output_folds_into_false_not_a_crash(tmp_path, monkeypatch):
    _fake_ask(monkeypatch, (True, "sorry, I cannot tell", {}))
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert not ok and "no parseable verdict" in reason
    assert meta["raw"] == "sorry, I cannot tell"


def test_an_out_of_contract_verdict_is_malformed(tmp_path, monkeypatch):
    _fake_ask(monkeypatch, (True, '{"verdict": "banana", "per_finding": []}', {}))
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert not ok and "banana" in reason


def test_an_extract_crash_folds_into_false(tmp_path, monkeypatch):
    reply = _reply()
    _fake_ask(monkeypatch, (True, reply, {}))

    def boom(text):
        raise RuntimeError("prompt_library drifted")

    monkeypatch.setattr(reverdict_free, "_extract", boom)
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert not ok and "prompt_library drifted" in reason
    assert meta["raw"] == reply


def test_a_failed_ask_folds_into_false(tmp_path, monkeypatch):
    _fake_ask(monkeypatch, (False, "groq: HTTP 429 - quota exceeded",
                            {"provider": "groq"}))
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert not ok and "429" in reason and meta["provider"] == "groq"


def test_a_guard_refusal_folds_into_false(tmp_path, monkeypatch):
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset({"SecretRepo"}))
    item = dict(ITEM, findings=["the diff touches SecretRepo/src/x.py"])
    ok, reason, meta = reverdict_free.reverdict(_settings(tmp_path), item)
    assert not ok and "SecretRepo" in reason and calls == []


def test_per_finding_entries_normalize(tmp_path, monkeypatch):
    reply = json.dumps({"verdict": "not-fixed",
                        "per_finding": [{"finding": "F1", "verdict": "FIXED",
                                         "note": "done"},
                                        {"finding": "F2", "verdict": "weird"},
                                        "loose entry"]})
    _fake_ask(monkeypatch, (True, reply, {}))
    ok, result, meta = reverdict_free.reverdict(_settings(tmp_path), ITEM)
    assert ok
    assert result["per_finding"] == [
        {"finding": "F1", "verdict": "fixed", "note": "done"},
        {"finding": "F2", "verdict": "unclear", "note": ""},
        {"finding": "loose entry", "verdict": "unclear", "note": ""}]


def test_the_real_client_path_with_a_fake_opener(tmp_path, monkeypatch):
    """client.ask itself, opener faked: the prompt reaches the request body,
    kind=verify selects the route, the verdict parses."""
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    settings = SimpleNamespace(free={"providers": ["groq"],
                                   "models": {"groq": "gq-model"}},
                               secrets_file=None, state_dir=tmp_path)
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": _reply()},
                                            "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 5,
                                         "completion_tokens": 7}}).encode()

    def opener(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        return Resp()

    ok, result, meta = reverdict_free.reverdict(settings, ITEM, opener=opener)
    assert ok and result["verdict"] == "fixed"
    assert meta["provider"] == "groq" and meta["model"] == "gq-model"
    assert seen["url"] == "https://api.groq.com/openai/v1/chat/completions"
    sent = seen["body"]["messages"][0]["content"]
    assert "[F1] src/a.py:10 removed test not replaced" in sent
    assert "git diff aaa111..bbb222" in sent


# --- cli_main ---------------------------------------------------------------


def _args(tmp_path, **kw):
    base = {"pr": None, "branch": "feat/x", "base": "aaa111", "head": "bbb222",
            "finding": [], "findings": None, "diff": None, "json": False,
            "repo": str(tmp_path)}
    base.update(kw)
    return SimpleNamespace(**base)


def test_cli_main_with_a_diff_file(tmp_path, monkeypatch, capsys):
    diff_file = tmp_path / "delta.diff"
    diff_file.write_text("diff --git a/b b/b\n+fixed", encoding="utf-8")
    _fake_ask(monkeypatch, (True, _reply("fixed", [{"finding": "F1",
                                                   "verdict": "fixed",
                                                   "note": "done"}]), {}))
    rc = reverdict_free.cli_main(_settings(tmp_path),
                                 _args(tmp_path, finding=["f1 text"],
                                       diff=str(diff_file)))
    out = capsys.readouterr().out
    assert rc == 0 and "fixed" in out and "F1" in out


def test_cli_main_not_fixed_exits_1(tmp_path, monkeypatch, capsys):
    diff_file = tmp_path / "delta.diff"
    diff_file.write_text("+change", encoding="utf-8")
    _fake_ask(monkeypatch, (True, _reply("not-fixed", []), {}))
    rc = reverdict_free.cli_main(_settings(tmp_path),
                                 _args(tmp_path, finding=["f1"],
                                       diff=str(diff_file)))
    assert rc == 1


def test_cli_main_reads_a_stored_verdict_file(tmp_path, monkeypatch):
    diff_file = tmp_path / "delta.diff"
    diff_file.write_text("+change", encoding="utf-8")
    verdict_file = tmp_path / "verdict.json"
    verdict_file.write_text(json.dumps(
        {"verdict": "NEEDS_CHANGES",
         "findings": [{"file": "a.py", "line": 1, "scenario": "bug"}]}),
        encoding="utf-8")
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    rc = reverdict_free.cli_main(_settings(tmp_path),
                                 _args(tmp_path, findings=str(verdict_file),
                                       diff=str(diff_file)))
    assert rc == 0 and "[F1] a.py:1 bug" in calls[0]["prompt"]


def test_cli_main_reads_a_concerns_shaped_verdict_file(tmp_path, monkeypatch):
    diff_file = tmp_path / "delta.diff"
    diff_file.write_text("+change", encoding="utf-8")
    verdict_file = tmp_path / "verdict.json"
    verdict_file.write_text(json.dumps(
        {"verdict": "NEEDS_CHANGES",
         "concerns": [{"file": "b.py", "line": 4, "severity": "low",
                       "cause_class": "builder"}]}),
        encoding="utf-8")
    calls = _fake_ask(monkeypatch, (True, _reply(), {}))
    rc = reverdict_free.cli_main(_settings(tmp_path),
                                 _args(tmp_path, findings=str(verdict_file),
                                       diff=str(diff_file)))
    assert rc == 0 and "[F1] b.py:4 low builder" in calls[0]["prompt"]


def test_cli_main_no_findings_is_a_clean_refusal(tmp_path, capsys):
    diff_file = tmp_path / "delta.diff"
    diff_file.write_text("+x", encoding="utf-8")
    rc = reverdict_free.cli_main(_settings(tmp_path),
                                 _args(tmp_path, diff=str(diff_file)))
    assert rc == 2 and "no findings" in capsys.readouterr().out


def test_cli_main_call_failure_exits_2(tmp_path, monkeypatch, capsys):
    diff_file = tmp_path / "delta.diff"
    diff_file.write_text("+x", encoding="utf-8")
    _fake_ask(monkeypatch, (False, "groq: HTTP 429", {}))
    rc = reverdict_free.cli_main(_settings(tmp_path),
                                 _args(tmp_path, finding=["f"],
                                       diff=str(diff_file)))
    assert rc == 2 and "reverdict failed" in capsys.readouterr().out
