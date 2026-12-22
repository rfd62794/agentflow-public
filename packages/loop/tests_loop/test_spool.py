"""Tests for the spool transfer core (Spool_Transfer_Receipts_Directive).

Everything runs in pytest's tmp_path: the local transport is the reference
transport, command transports see only a recording fake runner, and the HMAC
key is a literal throwaway test string.
"""

import json
from datetime import datetime, timezone

import pytest

from agentflow_loop import cli
from agentflow_loop.spool import ops
from agentflow_loop.spool.doctor_rows import spool_rows
from agentflow_loop.spool.manifest import ManifestError, build, from_json, to_json
from agentflow_loop.spool.receipt import ReceiptError, from_mail_text, to_mail_text, verify
from agentflow_loop.spool.transport import CommandTransport, LocalDirTransport

KEY = "throwaway-test-key"


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _payload(root, transfer_id: str, files: dict[str, bytes]) -> None:
    for relative, data in files.items():
        _write(root / transfer_id / "payload" / relative, data)


# --- manifest -----------------------------------------------------------------


def test_manifest_round_trip_is_sorted_and_stable(tmp_path):
    _write(tmp_path / "z.bin", b"z")
    _write(tmp_path / "nested" / "a.bin", b"abc")
    manifest = build(tmp_path, now=datetime(2026, 10, 13, tzinfo=timezone.utc))
    assert [entry.path for entry in manifest.entries] == ["nested/a.bin", "z.bin"]
    assert manifest.bytes == 4
    assert manifest.created_at == "2026-10-13T00:00:00Z"
    text = to_json(manifest)
    assert text == to_json(manifest)
    assert from_json(text) == manifest


@pytest.mark.parametrize("bad", ["/absolute/file", "../escape", "one/../escape"])
def test_manifest_load_rejects_absolute_and_parent_paths(tmp_path, bad):
    _write(tmp_path / "file", b"x")
    data = json.loads(to_json(build(tmp_path)))
    data["files"][0]["path"] = bad
    with pytest.raises(ManifestError):
        from_json(json.dumps(data))


# --- receipts -------------------------------------------------------------------


def test_verify_reports_missing_mismatched_and_extra_separately(tmp_path):
    source = tmp_path / "source"
    _write(source / "good", b"good")
    _write(source / "missing", b"gone")
    _write(source / "wrong", b"right")
    manifest = build(source)

    dest = tmp_path / "dest"
    _write(dest / "good", b"good")
    _write(dest / "wrong", b"wrong")
    _write(dest / "extra", b"extra")
    receipt = verify(manifest, dest, "transfer-1", receiver="tower-a",
                     at=datetime(2026, 10, 13, tzinfo=timezone.utc))
    assert receipt.verified is False
    assert receipt.missing == ["missing"]
    assert receipt.mismatched == ["wrong"]
    assert receipt.extra == ["extra"]
    assert receipt.file_count == 3
    assert receipt.bytes == 13


def test_extra_files_do_not_fail_verification(tmp_path):
    source = tmp_path / "source"
    _write(source / "file", b"payload")
    manifest = build(source)
    dest = tmp_path / "dest"
    _write(dest / "file", b"payload")
    _write(dest / "extra", b"extra")
    receipt = verify(manifest, dest)
    assert receipt.verified is True
    assert receipt.extra == ["extra"]


def test_signed_receipt_round_trips_and_tampering_is_rejected(tmp_path):
    _write(tmp_path / "file", b"payload")
    receipt = verify(build(tmp_path), tmp_path, "transfer-1", receiver="tower")
    text = to_mail_text(receipt, KEY)
    assert text.splitlines()[0] == "SPOOL-RECEIPT v1"
    assert from_mail_text(text, KEY) == receipt

    signed = json.loads(text.splitlines()[1])
    signed["bytes"] += 1
    tampered = "SPOOL-RECEIPT v1\n" + json.dumps(signed, sort_keys=True, separators=(",", ":"))
    with pytest.raises(ReceiptError):
        from_mail_text(tampered, KEY)
    with pytest.raises(ReceiptError):
        from_mail_text(text, "the-wrong-key")


# --- transports -----------------------------------------------------------------


def test_local_transport_resumes_and_leaves_no_part_files(tmp_path):
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _write(source / "a.bin", b"a" * 100)
    _write(source / "nested" / "b.bin", b"b" * 100)
    transport = LocalDirTransport()
    first = transport.push(source, dest)
    assert sorted(first) == ["a.bin", "nested/b.bin"]
    assert not list(dest.rglob("*.part"))
    assert transport.push(source, dest) == []
    assert (dest / "nested" / "b.bin").read_bytes() == b"b" * 100


def test_command_transport_builds_batch_mode_rsync_and_scp_args():
    calls = []

    def fake_runner(args):
        calls.append(list(args))
        return 0

    transport = CommandTransport(fake_runner, command="rsync")
    assert transport.push("local/out", "tower:/spool/in") == []
    assert calls == [transport.args_for("local/out", "tower:/spool/in")]
    rsync = calls[0]
    assert rsync[0] == "rsync"
    assert "--partial" in rsync
    assert any("BatchMode=yes" in arg for arg in rsync)

    scp = CommandTransport(fake_runner, command="scp")
    scp.pull("tower:/spool/out", "local/in")
    assert calls[-1][0] == "scp"
    assert "BatchMode=yes" in calls[-1]


# --- operations, state and doctor rows ------------------------------------------


def test_ship_fetch_verify_flow_and_verified_ship_is_idempotent(tmp_path):
    sender = tmp_path / "sender"
    receiver = tmp_path / "receiver"
    _payload(sender, "t1", {"file.bin": b"payload"})
    state = ops.ship(sender, "t1", receiver, clock=datetime(2026, 10, 13, tzinfo=timezone.utc))
    assert state["status"] == "awaiting-receipt"
    assert (receiver / "t1" / "manifest.json").is_file()
    assert (receiver / "t1" / "payload" / "file.bin").read_bytes() == b"payload"

    receipt = ops.verify(receiver, "t1", receiver="tower-a",
                         clock=datetime(2026, 10, 13, 0, 1, tzinfo=timezone.utc))
    assert receipt.verified is True
    assert ops.status(receiver)[0]["status"] == "verified"
    assert ops.ship(receiver, "t1", tmp_path / "elsewhere")["noop"] is True

    # The verified-state no-op does not require the payload to still be staged.
    cleaned = tmp_path / "cleaned"
    _write(cleaned / "done-1.transfer.json",
           json.dumps({"transfer_id": "done-1", "status": "verified"}).encode("utf-8"))
    assert ops.ship(cleaned, "done-1", tmp_path / "elsewhere")["noop"] is True

    pulled = tmp_path / "pulled"
    state = ops.fetch(pulled, "t1", sender, clock=datetime(2026, 10, 13, tzinfo=timezone.utc))
    assert state["status"] == "awaiting-receipt"
    assert (pulled / "t1" / "payload" / "file.bin").read_bytes() == b"payload"


def test_status_marks_an_expired_lease_stuck_with_the_injected_clock(tmp_path):
    state = {
        "transfer_id": "stuck-1",
        "status": "awaiting-receipt",
        "lease_until": "2026-10-13T00:00:00Z",
        "file_count": 1,
        "bytes": 10,
    }
    _write(tmp_path / "stuck-1.transfer.json", json.dumps(state).encode("utf-8"))
    clock = lambda: datetime(2026, 10, 13, 0, 0, 1, tzinfo=timezone.utc)
    [row] = ops.status(tmp_path, clock=clock)
    assert row["status"] == "stuck"
    # The derivation is read-only: the file itself still says awaiting-receipt.
    assert json.loads((tmp_path / "stuck-1.transfer.json").read_text())["status"] == "awaiting-receipt"


def test_spool_rows_reports_size_stuck_count_last_time_and_rate(tmp_path):
    _write(tmp_path / "t1" / "payload" / "file.bin", b"x" * 128)
    state = {
        "transfer_id": "t1",
        "status": "awaiting-receipt",
        "lease_until": "2026-10-13T00:00:00Z",
        "finished_at": "2026-10-12T23:59:50Z",
        "rate_bps": 64.0,
    }
    _write(tmp_path / "t1.transfer.json", json.dumps(state).encode("utf-8"))
    clock = lambda: datetime(2026, 10, 13, 0, 0, 1, tzinfo=timezone.utc)
    [(ok, text)] = spool_rows(tmp_path, clock=clock)
    assert ok is False
    assert "stuck 1" in text
    assert " B" in text
    assert "2026-10-12T23:59:50Z" in text
    assert "64 B/s" in text


# --- the argparse command ---------------------------------------------------------


def test_cli_ship_verify_and_status_exit_zero_on_verified(tmp_path, capsys):
    sender = tmp_path / "sender"
    receiver = tmp_path / "receiver"
    _payload(sender, "cli-1", {"file.bin": b"payload"})
    assert cli.main(["spool", "ship", "--root", str(sender), "cli-1", "--to", str(receiver)]) == 0
    assert cli.main(["spool", "verify", "--root", str(receiver), "cli-1", "--json"]) == 0
    output = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert output["verified"] is True
    assert cli.main(["spool", "status", "--root", str(receiver), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert rows[0]["status"] == "verified"


def test_cli_verify_exits_one_on_a_mismatched_file(tmp_path):
    root = tmp_path / "spool"
    _payload(root, "bad-1", {"file.bin": b"payload"})
    ops.ship(root, "bad-1", tmp_path / "receiver")
    (root / "bad-1" / "payload" / "file.bin").write_bytes(b"tampered")
    assert cli.main(["spool", "verify", "--root", str(root), "bad-1"]) == 1


def test_cli_usage_errors_exit_two(tmp_path):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["spool", "verify", "missing-root"])
    assert excinfo.value.code == 2
    assert cli.main(["spool", "verify", "--root", str(tmp_path), "missing"]) == 2
