"""scan_workspace reuses a directive's parse while its bytes are unchanged."""
import os
from pathlib import Path

from directive_queue_mcp import scanner
from directive_queue_mcp import scanner_parse_cache as cache

ROW = """\
# Demo

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | {status} |
| Assigned to | devin |
<!-- queue:end -->
"""


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "Demo" / ".git").mkdir(parents=True)
    d = tmp_path / "Demo" / "docs" / "directives"
    d.mkdir(parents=True)
    return d / "A.md"


def _count_parses(monkeypatch):
    calls = []
    real = scanner.parse_directive
    monkeypatch.setattr(scanner, "parse_directive",
                        lambda *a, **k: calls.append(a[1]) or real(*a, **k))
    return calls


def test_unchanged_bytes_are_not_parsed_again(tmp_path, monkeypatch):
    path = _repo(tmp_path)
    path.write_text(ROW.format(status="Done"), encoding="utf-8")
    calls = _count_parses(monkeypatch)
    first = scanner.scan_workspace(tmp_path)
    second = scanner.scan_workspace(tmp_path)
    assert first == second and [i.status for i in second] == ["Done"]
    assert calls == [path]


def test_a_same_size_rewrite_with_the_same_mtime_is_parsed_again(tmp_path):
    # Status cells of equal length, and the mtime forced back: only the bytes differ.
    path = _repo(tmp_path)
    path.write_text(ROW.format(status="Queued"), encoding="utf-8")
    st = path.stat()
    assert [i.status for i in scanner.scan_workspace(tmp_path)] == ["Queued"]
    path.write_text(ROW.format(status="Review"), encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert [i.status for i in scanner.scan_workspace(tmp_path)] == ["Review"]


def test_a_touch_refreshes_last_modified_without_a_parse(tmp_path, monkeypatch):
    path = _repo(tmp_path)
    path.write_text(ROW.format(status="Done"), encoding="utf-8")
    scanner.scan_workspace(tmp_path)
    calls = _count_parses(monkeypatch)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    (info,) = scanner.scan_workspace(tmp_path)
    assert info.last_modified == path.stat().st_mtime == 1_700_000_000
    assert calls == []


def test_crlf_parses_as_read_text_does(tmp_path):
    path = _repo(tmp_path)
    path.write_bytes(ROW.format(status="Approved").replace("\n", "\r\n").encode("utf-8"))
    (info,) = scanner.scan_workspace(tmp_path)
    assert info == scanner.parse_directive("Demo", path)
    assert info.status == "Approved"


def test_a_deleted_file_leaves_the_cache(tmp_path):
    path = _repo(tmp_path)
    path.write_text(ROW.format(status="Done"), encoding="utf-8")
    scanner.scan_workspace(tmp_path)
    assert any(k[0] == str(path) for k in cache._PARSED)
    path.unlink()
    assert scanner.scan_workspace(tmp_path) == []
    assert not any(k[0] == str(path) for k in cache._PARSED)


def test_odd_bytes_parse_as_read_text_does(tmp_path):
    path = _repo(tmp_path)
    raw = ("\ufeff" + ROW.format(status="Draft")).encode("utf-8")
    raw = raw.replace(b"\n", b"\r", 1)                  # a lone CR mid-text
    assert b"\r" in raw
    path.write_bytes(raw + b"\xff\xfe bad \xc3\r")
    (info,) = scanner.scan_workspace(tmp_path)
    assert info == scanner.parse_directive("Demo", path)
    assert info.status == "Draft"


def test_concurrent_scans_do_not_trip_over_the_cache(tmp_path):
    import threading
    for i in range(40):
        (tmp_path / f"R{i}" / ".git").mkdir(parents=True)
        d = tmp_path / f"R{i}" / "docs" / "directives"
        d.mkdir(parents=True)
        (d / "A.md").write_text(ROW.format(status="Done"), encoding="utf-8")
    errors = []

    def scan():
        try:
            for _ in range(5):
                cache.clear()
                assert len(scanner.scan_workspace(tmp_path)) == 40
        except Exception as exc:                                    # noqa: BLE001
            errors.append(exc)

    import sys
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)     # preempt inside the prune; without the lock this raises
    try:
        threads = [threading.Thread(target=scan) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old)
    assert errors == []


def test_a_relative_workspace_root_prunes_too(tmp_path, monkeypatch):
    path = _repo(tmp_path)
    path.write_text(ROW.format(status="Done"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    scanner.scan_workspace(Path("."))
    assert any(k[0].endswith("A.md") for k in cache._PARSED)
    path.unlink()
    scanner.scan_workspace(Path("."))
    assert not any(k[0] == str(Path("Demo/docs/directives/A.md")) for k in cache._PARSED)


def test_pruning_holds_the_lock_against_inserts(tmp_path):
    import sys
    import threading
    import time
    keys = [(str(tmp_path / f"f{i}.md"), "R") for i in range(2000)]
    stop, errors = threading.Event(), []

    def insert():                    # new keys, so the dict's size changes under the prune
        n = 0
        while not stop.is_set():
            n += 1
            with cache._PARSED_LOCK:
                cache._PARSED[(str(tmp_path / f"new{n}.md"), "R")] = (b"", None)

    def prune():
        try:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                with cache._PARSED_LOCK:
                    cache._PARSED.update(dict.fromkeys(keys, (b"", None)))
                cache.prune(tmp_path, set())
        except Exception as exc:                                    # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=insert), threading.Thread(target=prune)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old)
        cache.clear()
    assert errors == []
