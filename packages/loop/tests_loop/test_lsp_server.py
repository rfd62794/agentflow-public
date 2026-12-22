"""The LSP stdio loop over in-memory byte streams.

A recorded `initialize` + `didOpen` exchange produces the exact framed
`publishDiagnostics` reply with the lint call injected; `didChange` runs no
lint; repeat saves inside the debounce window coalesce into one run;
`shutdown`/`exit` end the loop cleanly (Directive_Lint_LSP_Server_Directive §4).
"""

import io
import json

from agentflow_loop import lsp_framing, lsp_lint, lsp_server

URI = "file:///C:/Github/AgentFlow/docs/directives/X_Directive.md"
OTHER = "file:///C:/Github/AgentFlow/README.md"


def _frame(msg) -> bytes:
    body = json.dumps(msg).encode("utf-8")
    return b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body


def _exchange(payload: bytes, *, lint_runner, clock=lambda: 0.0,
              debounce_s: float = 0.3):
    out = io.BytesIO()
    code = lsp_server.serve(io.BytesIO(payload), out, lint_runner=lint_runner,
                            clock=clock, debounce_s=debounce_s)
    out.seek(0)
    messages = []
    while True:
        msg = lsp_framing.read_message(out)
        if msg is None:
            break
        messages.append(msg)
    return code, messages


def _did_open(uri=URI, text="# D\n"):
    return {"jsonrpc": "2.0", "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "markdown",
                                        "version": 1, "text": text}}}


def _did_save(uri=URI, text=None):
    params = {"textDocument": {"uri": uri}}
    if text is not None:
        params["text"] = text
    return {"jsonrpc": "2.0", "method": "textDocument/didSave", "params": params}


def _did_change(uri=URI):
    return {"jsonrpc": "2.0", "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": uri, "version": 2},
                       "contentChanges": [{"text": "# changed\n"}]}}


def test_recorded_initialize_didopen_publishes_the_lint_reply():
    diags = [{"range": {"start": {"line": 4, "character": 0},
                        "end": {"line": 4, "character": 12}},
              "severity": 1, "code": "queue-status",
              "source": "agentflow-lint", "message": "bad status"}]
    calls = []

    def runner(uri, text):
        calls.append((uri, text))
        return diags

    payload = (_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"capabilities": {}}})
               + _frame(_did_open())
               + _frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"})
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    code, messages = _exchange(payload, lint_runner=runner)
    assert code == 0
    assert calls == [(URI, "# D\n")]
    assert messages[0]["id"] == 1
    assert messages[0]["result"]["capabilities"] == lsp_server.CAPABILITIES
    assert messages[1] == {"jsonrpc": "2.0",
                           "method": "textDocument/publishDiagnostics",
                           "params": {"uri": URI, "diagnostics": diags}}
    assert messages[2] == {"jsonrpc": "2.0", "id": 2, "result": None}
    assert len(messages) == 3


def test_shutdown_then_exit_ends_cleanly_without_lint():
    calls = []
    payload = (_frame({"jsonrpc": "2.0", "id": 9, "method": "shutdown"})
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    code, messages = _exchange(payload, lint_runner=lambda u, t: calls.append(u))
    assert code == 0
    assert calls == []
    assert messages == [{"jsonrpc": "2.0", "id": 9, "result": None}]


def test_didchange_runs_no_lint():
    calls = []
    payload = (_frame(_did_open()) + _frame(_did_change())
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    code, _messages = _exchange(payload,
                                lint_runner=lambda u, t: calls.append(u) or [])
    assert code == 1                       # exit without shutdown: the LSP convention
    assert calls == [URI]                  # only the didOpen linted


def test_saves_inside_the_debounce_window_coalesce():
    times = iter([0.0, 0.1, 0.2])
    calls = []
    payload = (_frame(_did_open()) + _frame(_did_save()) + _frame(_did_save())
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    _exchange(payload, lint_runner=lambda u, t: calls.append(u) or [],
              clock=lambda: next(times))
    # The save at 0.1 lints (didOpen is outside the debounce chain); the one
    # at 0.2 lands inside 300 ms of it and coalesces.
    assert calls == [URI, URI]


def test_a_save_right_after_open_is_not_swallowed():
    """Regression: didOpen used to set the debounce timestamp, so a save
    inside 300 ms of open was dropped and its text never linted."""
    times = iter([0.0, 0.1])
    calls = []
    payload = (_frame(_did_open()) + _frame(_did_save())
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    _exchange(payload, lint_runner=lambda u, t: calls.append(u) or [],
              clock=lambda: next(times))
    assert calls == [URI, URI]


def test_a_save_after_the_window_lints_again():
    times = iter([0.0, 0.1, 0.5])
    calls = []
    payload = (_frame(_did_open()) + _frame(_did_save()) + _frame(_did_save())
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    _exchange(payload, lint_runner=lambda u, t: calls.append(u) or [],
              clock=lambda: next(times))
    assert calls == [URI, URI, URI]        # the 0.5 save is 400 ms past the 0.1 lint


def test_a_non_directive_uri_publishes_nothing():
    def runner(uri, text):
        return None

    payload = _frame(_did_open(uri=OTHER)) + _frame({"jsonrpc": "2.0",
                                                     "method": "exit"})
    _code, messages = _exchange(payload, lint_runner=runner)
    assert all(m.get("method") != "textDocument/publishDiagnostics"
               for m in messages)


def test_eof_without_shutdown_exits_1():
    code, _messages = _exchange(_frame(_did_open()),
                              lint_runner=lambda u, t: [])
    assert code == 1


def test_a_lint_crash_publishes_an_error_diagnostic_and_the_server_survives(capsys):
    """A raising lint_runner must not kill the stdio loop: one error
    diagnostic goes out, the traceback summary goes to stderr, and the
    shutdown/exit handshake still completes."""

    def runner(uri, text):
        raise RuntimeError("boom")

    payload = (_frame(_did_open())
               + _frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"})
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    code, messages = _exchange(payload, lint_runner=runner)
    assert code == 0                       # the loop outlived the crash
    diag_msgs = [m for m in messages
                 if m.get("method") == "textDocument/publishDiagnostics"]
    assert len(diag_msgs) == 1
    diags = diag_msgs[0]["params"]["diagnostics"]
    assert len(diags) == 1
    assert diags[0]["severity"] == 1
    assert diags[0]["range"]["start"] == {"line": 0, "character": 0}
    assert diags[0]["source"] == "agentflow-lint"
    assert diags[0]["message"].startswith("lint: internal error:")
    assert "boom" in diags[0]["message"]
    assert messages[-1] == {"jsonrpc": "2.0", "id": 2, "result": None}
    err = capsys.readouterr().err
    assert "agentflow-lsp: lint failed" in err
    assert "boom" in err


def test_an_unknown_request_gets_method_not_found():
    payload = _frame({"jsonrpc": "2.0", "id": 7,
                      "method": "textDocument/hover",
                      "params": {}}) + _frame({"jsonrpc": "2.0", "method": "exit"})
    _code, messages = _exchange(payload, lint_runner=lambda u, t: [])
    assert messages[0]["id"] == 7
    assert messages[0]["error"]["code"] == -32601


class _FakeStd:
    """Stand-in for sys.stdin/sys.stdout: main() only touches `.buffer`."""

    def __init__(self, buf):
        self.buffer = buf


def test_main_redirects_stray_lint_prints_to_stderr_not_the_protocol_stream(
        monkeypatch, capsys):
    """main() binds the framed writer to sys.stdout.buffer BEFORE
    redirect_stdout(sys.stderr), so a stray print() anywhere inside the
    lint path lands on stderr while publishDiagnostics bytes still reach
    the original stdout buffer — the protocol stream stays clean."""
    diags = [{"range": {"start": {"line": 0, "character": 0},
                        "end": {"line": 0, "character": 0}},
              "severity": 2, "code": "stray",
              "source": "agentflow-lint", "message": "d"}]

    def noisy_diagnostics(uri, text, *, settings=None):
        print("stray lint print")          # would corrupt framed stdout
        return diags

    monkeypatch.setattr(lsp_lint, "_load_settings", lambda: None)
    monkeypatch.setattr(lsp_lint, "diagnostics", noisy_diagnostics)

    payload = (_frame(_did_open())
               + _frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"})
               + _frame({"jsonrpc": "2.0", "method": "exit"}))
    protocol_out = io.BytesIO()
    monkeypatch.setattr("sys.stdin", _FakeStd(io.BytesIO(payload)))
    monkeypatch.setattr("sys.stdout", _FakeStd(protocol_out))

    code = lsp_server.main()
    assert code == 0

    # Protocol bytes went to the ORIGINAL stdout buffer, framed and clean.
    raw = protocol_out.getvalue()
    assert b"stray lint print" not in raw
    protocol_out.seek(0)
    messages = []
    while True:
        msg = lsp_framing.read_message(protocol_out)
        if msg is None:
            break
        messages.append(msg)
    assert messages[0] == {"jsonrpc": "2.0",
                           "method": "textDocument/publishDiagnostics",
                           "params": {"uri": URI, "diagnostics": diags}}
    assert messages[-1] == {"jsonrpc": "2.0", "id": 2, "result": None}
    assert len(messages) == 2

    # The stray print escaped through the redirect onto stderr instead.
    assert "stray lint print" in capsys.readouterr().err
