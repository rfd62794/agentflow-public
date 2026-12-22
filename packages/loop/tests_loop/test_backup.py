"""config.backup(): the bounded five-slot ring beside agentflow.toml."""

from agentflow_loop import config


def test_backup_no_ops_when_the_file_is_missing(tmp_path):
    config.backup(tmp_path / "agentflow.toml")
    assert list(tmp_path.iterdir()) == []


def test_backup_rotates_the_five_slot_ring(tmp_path):
    """backup() runs before each overwrite, so the live file's own content
    never lands in the ring - six writes leave #5 in .bak and #1 in .bak.4."""
    p = tmp_path / "agentflow.toml"
    for i in range(1, 7):
        config.backup(p)
        p.write_bytes(f"content-{i}".encode())
    names = ["agentflow.toml.bak"] + [f"agentflow.toml.bak.{i}" for i in range(1, 5)]
    expected = ("content-5", "content-4", "content-3", "content-2", "content-1")
    for name, want in zip(names, expected):
        assert (tmp_path / name).read_bytes() == want.encode()
    assert p.read_bytes() == b"content-6"     # the live file is never a backup


def test_backup_copies_bytes_exactly(tmp_path):
    """read_bytes/write_bytes only: a text round-trip is what put a BOM in
    agentflow.toml and broke its TOML parse on 2026-09-22."""
    p = tmp_path / "agentflow.toml"
    payload = b'\xef\xbb\xbfname = "x"\r\nweird = "\\xff"\r\n'
    p.write_bytes(payload)
    config.backup(p)
    assert p.with_suffix(p.suffix + ".bak").read_bytes() == payload


def test_backups_lists_the_existing_slots_newest_first(tmp_path):
    import os
    p = tmp_path / "agentflow.toml"
    for i in range(3):
        config.backup(p)
        p.write_bytes(f"content-{i}".encode())
    os.utime(tmp_path / "agentflow.toml.bak", (1_000_000, 1_000_000))
    os.utime(tmp_path / "agentflow.toml.bak.1", (2_000_000, 2_000_000))
    found = config.backups(p)
    assert found == [tmp_path / "agentflow.toml.bak.1", tmp_path / "agentflow.toml.bak"]
    assert config.backups(tmp_path / "nope.toml") == []
