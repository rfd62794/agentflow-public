"""Direct tests for mailbox_retry's persisted per-key refusal counter."""

import json

from agentflow_loop import mailbox_retry


def test_load_returns_empty_for_none_missing_malformed_and_non_dict(tmp_path):
    assert mailbox_retry.load(None) == {}
    assert mailbox_retry.load(tmp_path / "missing.json") == {}

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    assert mailbox_retry.load(malformed) == {}

    non_dict = tmp_path / "non-dict.json"
    non_dict.write_text(json.dumps(["key", 2]), encoding="utf-8")
    assert mailbox_retry.load(non_dict) == {}


def test_load_returns_the_stored_dict(tmp_path):
    path = tmp_path / mailbox_retry.FILE
    counts = {"key-a": 2, "key-b": 1}
    path.write_text(json.dumps(counts), encoding="utf-8")
    assert mailbox_retry.load(path) == counts


def test_save_creates_the_parent_and_replaces_with_sorted_json(tmp_path):
    path = tmp_path / "state" / "nested" / mailbox_retry.FILE
    mailbox_retry.save(path, {"z-key": 3, "a-key": 1})
    assert path.read_text(encoding="utf-8") == '{"a-key": 1, "z-key": 3}'
    assert not (tmp_path / "state" / "nested" / (mailbox_retry.FILE + ".tmp")).exists()

    mailbox_retry.save(path, {"replacement": 2})
    assert mailbox_retry.load(path) == {"replacement": 2}


def test_attempts_bump_counts_each_key_and_save_persists_the_counts(tmp_path):
    path = tmp_path / mailbox_retry.FILE
    attempts = mailbox_retry.Attempts(path)
    assert attempts.bump("key-a") == 1
    assert attempts.bump("key-a") == 2
    assert attempts.bump("key-b") == 1

    attempts.save()
    assert mailbox_retry.load(path) == {"key-a": 2, "key-b": 1}

    reloaded = mailbox_retry.Attempts(path)
    assert reloaded.counts == {"key-a": 2, "key-b": 1}
    assert reloaded.bump("key-a") == 3


def test_attempts_without_a_path_counts_in_memory_and_never_writes(monkeypatch):
    writes = []
    monkeypatch.setattr(mailbox_retry, "save",
                        lambda path, counts: writes.append((path, counts)))
    attempts = mailbox_retry.Attempts(None)
    assert attempts.bump("key") == 1
    attempts.save()
    assert attempts.counts == {"key": 1}
    assert writes == []
