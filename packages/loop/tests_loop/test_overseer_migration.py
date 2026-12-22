"""Multi-instance IDE overseer D: `agentflow overseer migrate-legacy-scratch`
exposes overseer_entities.copy_legacy_scratch through the CLI - the checkout's
singleton-era .devin-scratch overseer files are copied once into
entities/<install>-resident-driver/scratch/, with a migration.json ledger
(source paths, sha256 checksums, copied_at) that makes reruns a no-op and a
tampered copy a repair.

The checkout half is a tmp_path stand-in: REPO_ROOT is patched so the verb reads
<checkout>/.devin-scratch without touching the real tree.
"""

import argparse
import hashlib
import json
from types import SimpleNamespace

from agentflow_loop import config as loop_config
from agentflow_loop.cli_commands import overseer as ov_cmd
from agentflow_loop.cli_commands import overseer_entities as ov_cli


def _args(*argv):
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ov_cmd.add_parser(sub)
    return ap.parse_args(["overseer", *argv])


def _checkout(tmp_path, monkeypatch):
    """A stand-in checkout: REPO_ROOT redirected so `migrate-legacy-scratch`
    reads <root>/.devin-scratch instead of the real checkout's."""
    root = tmp_path / "checkout"
    (root / ".devin-scratch").mkdir(parents=True)
    monkeypatch.setattr(loop_config, "REPO_ROOT", root)
    return root / ".devin-scratch"


def _settings(tmp_path, name="personal-laptop"):
    return SimpleNamespace(state_dir=tmp_path / "state", name=name)


def _scratch_files(scratch):
    (scratch / "overseer-state.txt").write_text("cursor=17\n", encoding="utf-8")
    (scratch / "overseer-cycles.jsonl").write_text('{"cycle": 1}\n',
                                                 encoding="utf-8")


def test_migrate_copies_files_and_writes_the_ledger(tmp_path, monkeypatch,
                                                    capsys):
    """The CLI copies both legacy files under
    entities/laptop-resident-driver/scratch/, writes the ledger with source
    paths and sha256 checksums, and never moves or mutates the originals."""
    scratch = _checkout(tmp_path, monkeypatch)
    _scratch_files(scratch)
    settings = _settings(tmp_path)

    assert ov_cli.dispatch(_args("migrate-legacy-scratch"), settings) == 0

    out = capsys.readouterr().out
    assert "migrated 2 file(s)" in out
    entity_dir = settings.state_dir / "entities" / "laptop-resident-driver"
    dest = entity_dir / "scratch"
    assert (dest / "overseer-state.txt").read_text(
        encoding="utf-8") == "cursor=17\n"
    assert (dest / "overseer-cycles.jsonl").read_text(
        encoding="utf-8") == '{"cycle": 1}\n'

    ledger = json.loads((entity_dir / "migration.json").read_text(
        encoding="utf-8"))
    assert ledger["entity"] == "laptop-resident-driver"
    assert ledger["install"] == "personal-laptop"
    assert ledger["copied_at"]
    assert len(ledger["files"]) == 2
    row = next(f for f in ledger["files"]
               if f["source"].endswith("overseer-state.txt"))
    source_bytes = (scratch / "overseer-state.txt").read_bytes()
    assert row["sha256"] == hashlib.sha256(source_bytes).hexdigest()
    assert row["bytes"] == len(source_bytes)

    # the checkout's files are copies-only: still there, still identical
    assert (scratch / "overseer-state.txt").read_text(
        encoding="utf-8") == "cursor=17\n"
    assert (scratch / "overseer-cycles.jsonl").read_text(
        encoding="utf-8") == '{"cycle": 1}\n'


def test_migrate_is_a_no_op_when_the_ledger_matches(tmp_path, monkeypatch,
                                                    capsys):
    """An existing ledger whose checksums still match means the migration
    already ran: the verb says so, does not re-copy, and a source file that
    changed afterwards can never silently overwrite the migrated copy."""
    scratch = _checkout(tmp_path, monkeypatch)
    _scratch_files(scratch)
    settings = _settings(tmp_path)
    assert ov_cli.dispatch(_args("migrate-legacy-scratch"), settings) == 0
    capsys.readouterr()

    (scratch / "overseer-state.txt").write_text("cursor=99\n",
                                              encoding="utf-8")
    assert ov_cli.dispatch(_args("migrate-legacy-scratch"), settings) == 0
    assert "already migrated" in capsys.readouterr().out
    copied = settings.state_dir / "entities" / "laptop-resident-driver" \
        / "scratch" / "overseer-state.txt"
    assert copied.read_text(encoding="utf-8") == "cursor=17\n"


def test_migrate_repairs_a_copy_whose_checksum_no_longer_matches(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    """The ledger's checksums are a claim to verify, not trust: a dest that no
    longer matches its recorded sha256 is re-copied from the pristine source."""
    scratch = _checkout(tmp_path, monkeypatch)
    _scratch_files(scratch)
    settings = _settings(tmp_path)
    assert ov_cli.dispatch(_args("migrate-legacy-scratch"), settings) == 0
    capsys.readouterr()

    copied = settings.state_dir / "entities" / "laptop-resident-driver" \
        / "scratch" / "overseer-state.txt"
    copied.write_text("corrupted\n", encoding="utf-8")
    assert ov_cli.dispatch(_args("migrate-legacy-scratch"), settings) == 0
    assert copied.read_text(encoding="utf-8") == "cursor=17\n"


def test_migrate_tolerates_a_checkout_with_no_legacy_scratch(tmp_path,
                                                           monkeypatch,
                                                           capsys):
    """No .devin-scratch legacy files is still a migration that ran: the ledger
    records zero files so the next run stays a no-op."""
    _checkout(tmp_path, monkeypatch)
    settings = _settings(tmp_path)

    assert ov_cli.dispatch(_args("migrate-legacy-scratch"), settings) == 0
    assert "migrated 0 file(s)" in capsys.readouterr().out
    ledger = json.loads((settings.state_dir / "entities"
                         / "laptop-resident-driver" / "migration.json")
                        .read_text(encoding="utf-8"))
    assert ledger["files"] == []
