"""Minimal JSON-RPC framing for the directive-lint LSP server.

`Content-Length` framed messages on binary streams — the whole wire contract
an LSP client speaks over stdio. Nothing else lives here: no methods, no
dispatch, no lint. No LSP library is a dependency of this repo, so v1
hand-rolls the framing it needs (Directive_Lint_LSP_Server_Directive §1).
"""

from __future__ import annotations

import json


def read_message(stream) -> dict | None:
    """One `Content-Length` framed JSON-RPC message, or None at EOF.

    Header names are case-insensitive; headers other than Content-Length
    (a Content-Type is legal) are ignored. A missing or garbled length and a
    truncated body both end the stream the way EOF does — the serve loop
    treats them as the client hanging up, never as a protocol error worth
    dying on.
    """
    headers = {}
    while True:
        line = stream.readline()
        if not line:
            return None                              # clean EOF between messages
        line = line.strip()
        if not line:
            break                                    # blank line ends the header block
        name, sep, value = line.partition(b":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    try:
        length = int(headers[b"content-length"])
    except (KeyError, ValueError):
        return None
    body = stream.read(length)
    if body is None or len(body) != length:
        return None                                  # truncated mid-message
    try:
        message = json.loads(body)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def write_message(stream, message: dict) -> None:
    """One framed message: `Content-Length: N\\r\\n\\r\\n` + the JSON body."""
    body = json.dumps(message).encode("utf-8")
    stream.write(b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
    stream.flush()
