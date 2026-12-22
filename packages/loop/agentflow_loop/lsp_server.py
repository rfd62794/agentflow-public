"""The stdio LSP server behind `agentflow lsp`.

v1 is diagnostics-only: `initialize`, lint on `textDocument/didOpen` and
`textDocument/didSave`, `shutdown`, `exit`. `textDocument/didChange` is
accepted and ignored — lint never runs per keystroke. Repeat saves of one URI
inside the debounce window (default 300 ms, the clock is injectable) coalesce
into one run; `didOpen` sits outside that chain so a save right after open
always lints. Framing lives in `lsp_framing`, the lint in `lsp_lint`; this
module is only the read/dispatch/write loop.
"""

from __future__ import annotations

import contextlib
import sys
import time

from agentflow_loop import lsp_framing

CAPABILITIES = {
    # openClose + save notifications; change: 0 is TextDocumentSyncKind.None —
    # the server accepts didChange but asks for no text sync.
    "textDocumentSync": {"openClose": True, "change": 0, "save": True},
}
SERVER_INFO = {"name": "agentflow-lsp", "version": "1"}


def serve(reader, writer, *, lint_runner, clock=time.monotonic,
          debounce_s: float = 0.3) -> int:
    """Read framed messages until `exit` or EOF. Returns the process exit
    code: 0 after a clean shutdown/exit, 1 when the stream just ended — the
    LSP convention."""
    last_lint: dict[str, float] = {}
    shutdown = False

    def run_lint(uri, text, *, force: bool = False) -> None:
        if not uri:
            return
        now = clock()
        if force:
            # didOpen stays out of the debounce chain: a save inside the
            # window after an open is a real change and must lint, not
            # compare against the open's timestamp and get swallowed.
            last_lint.pop(uri, None)
        elif now - last_lint.get(uri, float("-inf")) < debounce_s:
            return
        else:
            last_lint[uri] = now
        try:
            diags = lint_runner(uri, text)
        except Exception as exc:                 # noqa: BLE001 - a lint crash never kills the stdio loop
            print(f"agentflow-lsp: lint failed for {uri}: {exc}",
                  file=sys.stderr)
            diags = [{"range": {"start": {"line": 0, "character": 0},
                                "end": {"line": 0, "character": 0}},
                      "severity": 1, "code": "internal-error",
                      "source": "agentflow-lint",
                      "message": f"lint: internal error: {exc}"}]
        if diags is not None:
            lsp_framing.write_message(writer, {
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {"uri": uri, "diagnostics": diags}})

    while True:
        msg = lsp_framing.read_message(reader)
        if msg is None:
            return 0 if shutdown else 1
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            lsp_framing.write_message(writer, {
                "jsonrpc": "2.0", "id": msg.get("id"),
                "result": {"capabilities": CAPABILITIES,
                           "serverInfo": SERVER_INFO}})
        elif method == "textDocument/didOpen":
            doc = params.get("textDocument") or {}
            run_lint(doc.get("uri"), doc.get("text"), force=True)
        elif method == "textDocument/didSave":
            doc = params.get("textDocument") or {}
            run_lint(doc.get("uri"), params.get("text"))
        elif method == "shutdown":
            shutdown = True
            lsp_framing.write_message(
                writer, {"jsonrpc": "2.0", "id": msg.get("id"), "result": None})
        elif method == "exit":
            return 0 if shutdown else 1
        elif msg.get("id") is not None:
            # A real request for a method v1 does not serve; notifications
            # (didChange included) fall through to silence.
            lsp_framing.write_message(writer, {
                "jsonrpc": "2.0", "id": msg.get("id"),
                "error": {"code": -32601,
                          "message": f"method not found: {method}"}})


def main() -> int:
    from agentflow_loop import lsp_lint
    # Settings load once per server, not per document; None (no config) is
    # passed through so every buffer still gets the single no-config
    # diagnostic without re-reading agentflow.toml on each save.
    try:
        settings = lsp_lint._load_settings()
    except Exception:                            # noqa: BLE001 - same as no config
        settings = None
    # A stray print() anywhere in the lint path would corrupt the framed
    # stdout protocol; for the loop's lifetime sys.stdout means stderr.
    # The protocol writer is bound before the redirect — inside the block
    # sys.stdout.buffer would already be stderr's.
    framed_out = sys.stdout.buffer
    with contextlib.redirect_stdout(sys.stderr):
        return serve(sys.stdin.buffer, framed_out,
                     lint_runner=lambda uri, text: lsp_lint.diagnostics(
                         uri, text, settings=settings))
