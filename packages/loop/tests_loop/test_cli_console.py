"""The CLI never crashes on a character the console cannot encode (Windows cp1252)."""

import io

from agentflow_loop import cli


def test_a_cp1252_console_replaces_the_arrow_instead_of_crashing():
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")   # no \r\n on Windows
    cli._console_safe([stream])
    stream.write("Queued → Approved\n")
    stream.flush()
    assert raw.getvalue() == b"Queued ? Approved\n"


def test_a_utf8_console_is_left_alone():
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", newline="\n")
    cli._console_safe([stream])
    stream.write("Queued → Approved\n")
    stream.flush()
    assert raw.getvalue() == "Queued → Approved\n".encode("utf-8")
    assert stream.errors == "strict"


def test_a_stream_that_cannot_be_reconfigured_is_skipped():
    cli._console_safe([io.StringIO(), object()])       # no reconfigure: no error
