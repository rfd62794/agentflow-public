"""lsp_lint: finding-to-diagnostic mapping, framing edge cases, and the
no-config case (Directive_Lint_LSP_Server_Directive §4)."""

import io
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import directive_lint, lsp_framing, lsp_lint


def _settings(ws):
    return SimpleNamespace(workspace=str(ws), protected=frozenset())


def _result(findings):
    return SimpleNamespace(findings=findings)


# --- URI and eligibility -----------------------------------------------------


def test_uri_to_path_file_uri(tmp_path):
    path = tmp_path / "docs" / "directives" / "X.md"
    uri = path.as_uri()     # file:///C:/... on Windows, file:///tmp/... on POSIX
    assert lsp_lint.uri_to_path(uri) == Path(str(path))


def test_uri_to_path_rejects_non_file_schemes():
    assert lsp_lint.uri_to_path("untitled:Untitled-1") is None
    assert lsp_lint.uri_to_path("gitlens://repo/x.md") is None
    assert lsp_lint.uri_to_path("") is None


def test_only_directive_uris_are_linted(tmp_path):
    ws = tmp_path / "ws"
    md = "file:///" + str(ws / "R" / "docs" / "directives" / "X.md").replace("\\", "/")
    readme = "file:///" + str(ws / "R" / "README.md").replace("\\", "/")
    nested = ("file:///" + str(ws / "R" / "docs" / "directives"
                                 / "rebuild" / "Y.md").replace("\\", "/"))
    txt = "file:///" + str(ws / "R" / "docs" / "directives" / "X.txt").replace("\\", "/")
    assert lsp_lint.diagnostics(readme, "t", settings=_settings(ws),
                                lint_fn=lambda *a, **k: _result([])) is None
    assert lsp_lint.diagnostics(txt, "t", settings=_settings(ws),
                                lint_fn=lambda *a, **k: _result([])) is None
    assert lsp_lint.diagnostics(md, "t", settings=_settings(ws),
                                lint_fn=lambda *a, **k: _result([])) == []
    assert lsp_lint.diagnostics(nested, "t", settings=_settings(ws),
                                lint_fn=lambda *a, **k: _result([])) == []


# --- the configured checkout -------------------------------------------------


def test_repo_for_workspace_checkout_and_worktree(tmp_path):
    ws = tmp_path / "ws"
    plain = ws / "AgentFlow" / "docs" / "directives" / "X.md"
    wt = ws / ".worktrees" / "AgentFlow--some-branch" / "docs" / "directives" / "X.md"
    other = tmp_path / "elsewhere" / "OtherRepo--b" / "docs" / "directives" / "Y.md"
    assert lsp_lint._repo_for(plain, ws) == "AgentFlow"
    assert lsp_lint._repo_for(wt, ws) == "AgentFlow"
    assert lsp_lint._repo_for(other, ws) == "OtherRepo"


def test_lint_runs_from_the_configured_checkout_not_the_worktree(tmp_path):
    """The buffer text is linted from a temp copy named like the file under a
    docs/directives/ skeleton, with workspace_root and repo taken from the
    install's settings — never from the worktree the file sits in."""
    ws = tmp_path / "ws"
    wt_file = (ws / ".worktrees" / "AgentFlow--branch"
               / "docs" / "directives" / "X_Directive.md")
    uri = "file:///" + str(wt_file).replace("\\", "/")
    seen = {}

    def fake_lint(path, **kwargs):
        seen["path"] = Path(path)
        seen["kwargs"] = kwargs
        seen["text"] = Path(path).read_text(encoding="utf-8")
        return _result([])

    out = lsp_lint.diagnostics(uri, "unsaved buffer text\n",
                               settings=_settings(ws), lint_fn=fake_lint)
    assert out == []
    assert seen["path"].name == "X_Directive.md"
    assert seen["path"].parent.name == "directives"
    assert seen["path"].parent.parent.name == "docs"
    assert seen["path"] != wt_file
    assert not seen["path"].exists()            # the temp copy is gone afterwards
    assert seen["text"] == "unsaved buffer text\n"
    assert seen["kwargs"]["workspace_root"] == ws
    assert seen["kwargs"]["repo"] == "AgentFlow"


def test_lint_is_called_like_approve_with_dispatch(tmp_path):
    """The editor sees the errors the approve gate enforces: lint_fn is
    invoked with dispatch=True, the same call service.approve() makes."""
    ws = tmp_path / "ws"
    path = ws / "R" / "docs" / "directives" / "X.md"
    uri = "file:///" + str(path).replace("\\", "/")
    seen = {}

    def fake_lint(path, **kwargs):
        seen["kwargs"] = kwargs
        return _result([])

    lsp_lint.diagnostics(uri, "t\n", settings=_settings(ws), lint_fn=fake_lint)
    assert seen["kwargs"]["dispatch"] is True
    assert seen["kwargs"]["workspace_root"] == ws
    assert seen["kwargs"]["repo"] == "R"


def test_protected_unions_the_queue_default_with_settings(tmp_path, monkeypatch):
    """The lint verb lints `_protected_default() | settings.protected`; the
    editor passes the same union, not settings.protected alone."""
    ws = tmp_path / "ws"
    path = ws / "R" / "docs" / "directives" / "X.md"
    uri = "file:///" + str(path).replace("\\", "/")
    settings = SimpleNamespace(workspace=str(ws),
                               protected=frozenset({"FromSettings"}))
    monkeypatch.setattr(directive_lint, "_protected_default",
                        lambda: frozenset({"QueueDefault"}))
    seen = {}

    def fake_lint(path, **kwargs):
        seen["kwargs"] = kwargs
        return _result([])

    lsp_lint.diagnostics(uri, "t\n", settings=settings, lint_fn=fake_lint)
    assert seen["kwargs"]["protected"] == {"QueueDefault", "FromSettings"}


# --- finding to diagnostic ---------------------------------------------------


def test_each_finding_maps_to_a_diagnostic_with_severity_and_line(tmp_path):
    ws = tmp_path / "ws"
    path = ws / "R" / "docs" / "directives" / "X.md"
    uri = "file:///" + str(path).replace("\\", "/")
    text = "first\nsecond line\nthird\n"
    findings = [
        directive_lint.Finding(path, 2, "queue-status", "bad status", "error"),
        directive_lint.Finding(path, None, "queue-block", "no block", "warning"),
    ]
    out = lsp_lint.diagnostics(uri, text, settings=_settings(ws),
                               lint_fn=lambda *a, **k: _result(findings))
    assert len(out) == 2
    err, warn = out
    assert err["severity"] == 1
    assert err["range"]["start"] == {"line": 1, "character": 0}   # 1-based -> 0-based
    assert err["range"]["end"] == {"line": 1, "character": len("second line")}
    assert err["code"] == "queue-status"
    assert err["source"] == "agentflow-lint"
    assert err["message"] == "bad status"
    assert warn["severity"] == 2
    assert warn["range"]["start"] == {"line": 0, "character": 0}  # no line -> line 0


def test_clean_file_publishes_an_empty_list(tmp_path):
    ws = tmp_path / "ws"
    path = ws / "R" / "docs" / "directives" / "X.md"
    uri = "file:///" + str(path).replace("\\", "/")
    out = lsp_lint.diagnostics(uri, "clean\n", settings=_settings(ws),
                               lint_fn=lambda *a, **k: _result([]))
    assert out == []


def test_missing_config_publishes_exactly_one_error(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    path = ws / "R" / "docs" / "directives" / "X.md"
    uri = "file:///" + str(path).replace("\\", "/")
    monkeypatch.setattr(lsp_lint, "_load_settings", lambda: None)
    out = lsp_lint.diagnostics(uri, "text\n")
    assert len(out) == 1                       # never an empty list on no config
    diag = out[0]
    assert diag["severity"] == 1
    assert diag["range"]["start"]["line"] == 0
    assert diag["message"].startswith("lint: cannot run - no agentflow.toml")
    assert "configured checkout" in diag["message"]


def test_lsp_lint_defines_no_lint_rule_of_its_own():
    """The module calls the dispatch verb's lint entry point; importing it
    registers nothing onto directive_lint.CHECKS (reloading proves it)."""
    before = len(directive_lint.CHECKS)
    importlib.reload(lsp_lint)
    assert len(directive_lint.CHECKS) == before


# --- framing edge cases -------------------------------------------------------


def _frame(msg) -> bytes:
    body = json.dumps(msg).encode("utf-8")
    return b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body


def test_framing_reads_headers_case_insensitively_and_ignores_extras():
    payload = (b"content-type: application/vscode-jsonrpc; charset=utf-8\r\n"
               b"CONTENT-LENGTH: 7\r\n\r\n" + b'{"a":1}')
    assert lsp_framing.read_message(io.BytesIO(payload)) == {"a": 1}


def test_framing_reads_back_to_back_messages():
    stream = io.BytesIO(_frame({"n": 1}) + _frame({"n": 2}))
    assert lsp_framing.read_message(stream) == {"n": 1}
    assert lsp_framing.read_message(stream) == {"n": 2}
    assert lsp_framing.read_message(stream) is None


def test_framing_eof_and_garbage_are_clean_ends():
    assert lsp_framing.read_message(io.BytesIO(b"")) is None
    assert lsp_framing.read_message(io.BytesIO(b"Content-Length: zz\r\n\r\n")) is None
    assert lsp_framing.read_message(io.BytesIO(b"Content-Length: 10\r\n\r\nabc")) is None
    assert lsp_framing.read_message(io.BytesIO(b"Content-Length: 5\r\n\r\nnot json")) is None


def test_framing_round_trip():
    stream = io.BytesIO()
    lsp_framing.write_message(stream, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    raw = stream.getvalue()
    assert raw.startswith(b"Content-Length: ")
    stream.seek(0)
    assert lsp_framing.read_message(stream) == {"jsonrpc": "2.0", "id": 1,
                                              "result": {"ok": True}}
