"""The mailbox janitor: archive-before-prune over a temp hub store only -
never the live one (Mailbox_Janitor_Directive). Every store, archive dir and
repo below is a tmp_path fixture."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentflow_loop import mailbox_janitor, mailbox_janitor_archive

NOW = datetime(2026, 10, 13, 12, 0, 0, tzinfo=timezone.utc)


def _at(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _rec(seq: int, mid: str, days_ago: float, *, frm: str = "alice",
         to: str = "bob", text: str = "hi", kind: str = "fyi") -> dict:
    return {"id": seq, "mid": mid, "at": _at(days_ago), "from": frm,
            "to": to, "text": text, "kind": kind}


def _write_store(path: Path, records: list, torn: tuple = ()) -> Path:
    """A hub store as raw JSONL; `torn` lists indexes written as unparseable lines."""
    lines = ["{torn" if i in torn else json.dumps(rec)
             for i, rec in enumerate(records)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def _knobs(**over) -> dict:
    """Permissive knobs for apply-path tests: dry_run off, the rest defaulted."""
    return {"dry_run": False, **over}


def _mids(path: Path) -> list[str]:
    return [json.loads(line)["mid"] for line in path.read_text(encoding="utf-8").splitlines()]


def _archive_mids(path: Path) -> list[str]:
    return [json.loads(line).get("mid")
            for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def repo(tmp_path) -> Path:
    """A fake repo: docs/identity declares "bob" and aliases "old-bob" onto it."""
    ident = tmp_path / "repo" / "docs" / "identity"
    ident.mkdir(parents=True)
    (ident / "test.actors").write_text("bob\n", encoding="utf-8")
    (ident / "mailbox.aliases").write_text("old-bob -> bob\n", encoding="utf-8")
    return tmp_path / "repo"


def _run(store, archive, knobs=None, *, apply=False, repo=None):
    return mailbox_janitor.run(store, archive, knobs if knobs is not None else _knobs(),
                               NOW, apply=apply, repo=repo)


def test_dry_run_changes_nothing(tmp_path, repo):
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "m1", 40), _rec(2, "m2", 1)])
    before = store.read_bytes()
    report = _run(store, tmp_path / "arch", apply=False, repo=repo)
    assert store.read_bytes() == before
    assert not (tmp_path / "arch").exists()
    assert report["applied"] is False and report["pruned"] == 0 and report["archived"] == 0
    assert report["planned"]["expire"] == 1 and report["planned"]["archive"] == 1


def test_apply_archives_before_removing(tmp_path, repo, monkeypatch):
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "m1", 40), _rec(2, "m2", 1)])
    before = store.read_bytes()

    def boom(path, records):
        raise OSError("archive disk full")

    monkeypatch.setattr(mailbox_janitor_archive, "append_archive", boom)
    with pytest.raises(OSError, match="archive disk full"):
        _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert store.read_bytes() == before           # nothing pruned, nothing rewritten


def test_idempotent_second_apply_is_a_noop(tmp_path, repo):
    archive = tmp_path / "arch"
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "m1", 40, text="one"), _rec(2, "m2", 10, text="two"),
                          _rec(3, "m3", 1, text="three")])
    first = _run(store, archive, apply=True, repo=repo)
    assert first["pruned"] == 1 and first["archived"] == 2      # m1 pruned, m2 archived but kept
    after = store.read_bytes()
    second = _run(store, archive, apply=True, repo=repo)
    assert second["pruned"] == 0 and second["archived"] == 0
    assert second["planned"]["expire"] == 0 and second["planned"]["archive"] == 0
    assert store.read_bytes() == after


def test_old_actionable_survives_retention_and_is_pruned_only_after_actionable_keep_days_with_verified_archive(
        tmp_path, repo, monkeypatch):
    archive = tmp_path / "arch"
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "act-kept", 40, kind="request"),
                          _rec(2, "act-old", 100, kind="request")])
    report = _run(store, archive, apply=True, repo=repo)
    assert _mids(store) == ["act-kept"]           # 40d < actionable_keep_days survives
    assert report["kept_actionable"] == 1
    month = archive / f"{_at(100)[:7]}.jsonl"
    assert "act-old" in _archive_mids(month)      # its archive copy verified on disk

    # an actionable record whose archive write silently produced nothing is
    # NEVER removed: the read-back gate keeps it in the live store.
    store2 = _write_store(tmp_path / "m2.jsonl",
                          [_rec(1, "act-lost", 100, kind="request")])
    monkeypatch.setattr(mailbox_janitor_archive, "append_archive",
                        lambda path, recs: 0)
    report2 = _run(store2, tmp_path / "arch2", apply=True, repo=repo)
    assert report2["pruned"] == 0 and _mids(store2) == ["act-lost"]


def test_recent_actionable_is_never_touched(tmp_path, repo):
    store = _write_store(tmp_path / "m.jsonl", [_rec(1, "act-new", 1, kind="request")])
    report = _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert _mids(store) == ["act-new"]
    assert report["archived"] == 0 and report["pruned"] == 0
    assert not (tmp_path / "arch").exists()


def test_dedupe_keeps_newest_copy_and_archives_older(tmp_path, repo):
    archive = tmp_path / "arch"
    dup = lambda seq, mid, days, kind="fyi": _rec(seq, mid, days, text="same note",
                                                kind=kind)
    store = _write_store(tmp_path / "m.jsonl",
                         [dup(1, "d-old", 20), dup(2, "d-mid", 10), dup(3, "d-new", 5)])
    report = _run(store, archive, apply=True, repo=repo)
    assert _mids(store) == ["d-new"]
    assert report["planned"]["dedupe"] == 2
    assert _archive_mids(archive / f"{_at(20)[:7]}.jsonl") == ["d-old"]
    assert _archive_mids(archive / f"{_at(10)[:7]}.jsonl") == ["d-mid"]

    # actionable duplicates dedupe only when a copy is already old enough to
    # archive - fresh repeats of a request all stay.
    store2 = _write_store(tmp_path / "m2.jsonl",
                          [dup(1, "r1", 3, kind="request"), dup(2, "r2", 1, kind="request")])
    _run(store2, tmp_path / "arch2", apply=True, repo=repo)
    assert _mids(store2) == ["r1", "r2"]

    store3 = _write_store(tmp_path / "m3.jsonl",
                          [dup(1, "r-old", 10, kind="request"),
                           dup(2, "r-new", 1, kind="request")])
    _run(store3, tmp_path / "arch3", apply=True, repo=repo)
    assert _mids(store3) == ["r-new"]             # the newest identical request wins


def test_dead_address_pruned_after_dead_address_days_not_before(tmp_path, repo):
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "dead-old", 20, to="ghost", text="old mail"),
                          _rec(2, "dead-new", 5, to="ghost", text="new mail"),
                          _rec(3, "aliased", 20, to="old-bob", kind="request",
                               text="please act")])
    report = _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert _mids(store) == ["dead-new", "aliased"]
    assert report["planned"]["dead_address"] == 1


def test_max_prune_per_run_caps_and_reports_remaining(tmp_path, repo):
    archive = tmp_path / "arch"
    store = _write_store(
        tmp_path / "m.jsonl",
        [_rec(i + 1, f"old{i}", 40 + (6 - i)) for i in range(6)])   # oldest last id
    report = _run(store, archive, _knobs(max_prune_per_run=2), apply=True, repo=repo)
    assert report["pruned"] == 2 and report["planned"]["remaining"] == 4
    assert _mids(store) == ["old2", "old3", "old4", "old5"]        # the two oldest went
    archived = [mid for f in archive.glob("*.jsonl") for mid in _archive_mids(f)]
    assert len(archived) == 6                                       # all still archived


def test_archive_file_per_month_named_yyyy_mm(tmp_path, repo):
    archive = tmp_path / "arch"
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "aug", 75), _rec(2, "sep", 40)])
    _run(store, archive, apply=True, repo=repo)
    aug = archive / f"{_at(75)[:7]}.jsonl"
    sep = archive / f"{_at(40)[:7]}.jsonl"
    assert _archive_mids(aug) == ["aug"] and _archive_mids(sep) == ["sep"]


def test_compaction_keeps_seq_ids_and_order(tmp_path, repo):
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "k1", 1, text="a"), _rec(2, "k2", 1, text="b"),
                          _rec(3, "gone", 40, text="expired"), _rec(4, "k4", 1, text="d"),
                          _rec(5, "k5", 1, text="e"), _rec(6, "k6", 1, text="f")])
    _run(store, tmp_path / "arch", apply=True, repo=repo)
    ids = [json.loads(line)["id"]
           for line in store.read_text(encoding="utf-8").splitlines()]
    assert ids == [1, 2, 4, 5, 6]                                   # seq ids never renumber


def test_torn_line_in_store_is_preserved_or_reported_not_silently_dropped(tmp_path, repo):
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "old", 40), _rec(2, "new", 1)], torn=(1,))
    report = _run(store, tmp_path / "arch", apply=True, repo=repo)
    text = store.read_text(encoding="utf-8")
    assert "{torn" in text and report["torn"] == 1                  # preserved AND reported


def test_config_table_absent_uses_defaults():
    cfg = mailbox_janitor.knobs(None)
    assert cfg["retention_days"] == 30 and cfg["archive_after_days"] == 7
    assert cfg["dead_address_days"] == 14 and cfg["actionable_keep_days"] == 90
    assert cfg["dry_run"] is True and cfg["max_prune_per_run"] == 500


def test_config_table_loads(tmp_path):
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir()
    toml = tmp_path / "agentflow.toml"
    toml.write_text(
        f"""
[install]
name = "test"
workspace = "{ws.as_posix()}"
state_dir = "{sd.as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"

[mailbox]
store = "m.jsonl"

[mailbox.janitor]
retention_days = 10
dry_run = false
""", encoding="utf-8")
    from agentflow_loop import config
    settings = config.load(toml)
    assert settings.config_warnings == ()        # the table is registered, not merely tolerated
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(toml)})
    cfg = mailbox_janitor.knobs(block["janitor"])
    assert cfg["retention_days"] == 10 and cfg["dry_run"] is False
    assert cfg["actionable_keep_days"] == 90     # the rest still default


def test_cli_janitor_default_is_dry_run(tmp_path, capsys):
    store = _write_store(tmp_path / "m.jsonl", [_rec(1, "m1", 40)])
    before = store.read_bytes()
    from agentflow_loop import cli
    rc = cli.main(["mailbox", "janitor", "--store", str(store),
                   "--archive-dir", str(tmp_path / "arch")])
    assert rc == 0
    out = capsys.readouterr().out
    assert '"applied": false' in out and '"expire": 1' in out
    assert store.read_bytes() == before
    assert not (tmp_path / "arch").exists()


# ---- the hub/janitor write race, the store lock, and liveness sources -----------------

import multiprocessing
import threading
import time

from agentflow_loop import mailbox, mailbox_lock


def _hub_append(path: Path, text: str = "hub write") -> dict:
    return mailbox.Store(path).send("alice", "bob", text)


def test_hub_append_between_plan_and_replace_survives(tmp_path, repo, monkeypatch):
    """The race: a hub append landing after the janitor read the store (here:
    during its archive step) must still be in the store afterwards."""
    store = _write_store(tmp_path / "m.jsonl", [_rec(1, "old", 40), _rec(2, "new", 1)])
    real = mailbox_janitor_archive.append_archive
    landed = []

    def append_then_hub(path, recs):
        out = real(path, recs)
        landed.append(_hub_append(store)["mid"])      # hub write after the plan, before replace
        return out

    monkeypatch.setattr(mailbox_janitor_archive, "append_archive", append_then_hub)
    _run(store, tmp_path / "arch", apply=True, repo=repo)
    mids = _mids(store)
    assert landed and landed[0] in mids and mids[0] == "new"
    assert "old" not in mids


def test_lock_timeout_leaves_store_untouched_and_cli_exits_nonzero(tmp_path, repo, monkeypatch):
    store = _write_store(tmp_path / "m.jsonl", [_rec(1, "old", 40), _rec(2, "new", 1)])
    before = store.read_bytes()
    monkeypatch.setattr(mailbox_lock, "LOCK_WAIT_S", 0.2)
    with mailbox_lock.store_lock(store):
        with pytest.raises(mailbox_lock.LockTimeout):
            _run(store, tmp_path / "arch", apply=True, repo=repo)
    from agentflow_loop import cli
    real = mailbox_janitor.run
    monkeypatch.setattr(mailbox_janitor, "run",      # CLI knobs keep dry_run on; force apply
                        lambda *a, **k: real(a[0], a[1], _knobs(), a[3], apply=True, repo=repo))
    with mailbox_lock.store_lock(store):
        rc = cli.main(["mailbox", "janitor", "--apply", "--store", str(store),
                       "--archive-dir", str(tmp_path / "arch2")])
    assert rc != 0
    assert store.read_bytes() == before


def test_unique_tmp_names_never_collide(tmp_path):
    names = {mailbox_lock.unique_tmp(tmp_path / "m.jsonl") for _ in range(50)}
    assert len(names) == 50
    assert all(n.parent == tmp_path and n.name.endswith(".tmp") for n in names)
    store = tmp_path / "m.jsonl"
    _hub_append(store)
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []   # cleaned by replace


def test_failed_store_replace_leaves_no_tmp(tmp_path, monkeypatch):
    store = tmp_path / "m.jsonl"
    _hub_append(store)
    before = store.read_text(encoding="utf-8")

    def locked(self, target):
        raise PermissionError("store is open elsewhere")

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(PermissionError):
        _hub_append(store, "two")
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []
    assert store.read_text(encoding="utf-8") == before


def test_store_append_works_with_lock_free(tmp_path):
    store = tmp_path / "m.jsonl"
    assert _hub_append(store)["id"] == 1 and _hub_append(store, "two")["id"] == 2


def test_store_append_waits_for_a_thread_holding_the_lock(tmp_path):
    store = tmp_path / "m.jsonl"
    held, release = threading.Event(), threading.Event()

    def hold():
        with mailbox_lock.store_lock(store):
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    threading.Timer(0.3, release.set).start()
    start = time.monotonic()
    msg = _hub_append(store)
    t.join()
    assert msg["id"] == 1 and time.monotonic() - start >= 0.25


def _hold_lock(path: str, ready, seconds: float) -> None:
    with mailbox_lock.store_lock(Path(path)):
        ready.set()
        time.sleep(seconds)


def test_store_append_waits_for_another_process_holding_the_lock(tmp_path):
    store = tmp_path / "m.jsonl"
    ready = multiprocessing.Event()
    proc = multiprocessing.Process(target=_hold_lock, args=(str(store), ready, 0.6))
    proc.start()
    try:
        assert ready.wait(20)
        start = time.monotonic()
        msg = _hub_append(store)
        assert msg["id"] == 1 and time.monotonic() - start >= 0.3
    finally:
        proc.join(10)


def test_roster_only_name_is_not_dead_address(tmp_path, repo):
    """The hub's _addressable also counts roster actors; so must the janitor."""
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "to-rostered", 20, to="rostered-bot", text="a"),
                          _rec(2, "to-ghost", 20, to="ghost", text="b")])
    (tmp_path / "m.agents.json").write_text(
        json.dumps({"run-1": {"actor": "rostered-bot"}}), encoding="utf-8")
    _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert _mids(store) == ["to-rostered"]


def test_live_presence_actor_is_not_dead_address(tmp_path, repo):
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "to-present", 20, to="present-bot", text="a")])
    (tmp_path / "m.presence.json").write_text(json.dumps(
        {"p1": {"actor": "present-bot",
                "lease_expires_at": (NOW + timedelta(hours=1)).isoformat()}}), encoding="utf-8")
    _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert _mids(store) == ["to-present"]


# OWNER CONFIRMATION NEEDED: the two behaviours below are the owner's call
# (independent review, PR #856). These tests only pin today's behaviour.

def test_pin_topic_is_ignored_by_dedupe_needs_owner_confirmation(tmp_path, repo):
    """Dedupe keys on from/to/kind/text only: a differing `topic` does not
    keep a copy alive. Needs the owner's confirmation before it is relied on."""
    recs = [dict(_rec(1, "t-old", 20, text="same"), topic="a"),
            dict(_rec(2, "t-new", 10, text="same"), topic="b")]
    store = _write_store(tmp_path / "m.jsonl", recs)
    _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert _mids(store) == ["t-new"]


def test_pin_unread_fyi_expires_at_thirty_days_needs_owner_confirmation(tmp_path, repo):
    """The hub holds no read state, so a never-read fyi is archived and pruned
    at retention_days (30). Needs the owner's confirmation."""
    store = _write_store(tmp_path / "m.jsonl",
                         [_rec(1, "fyi-31", 31, to="bob"), _rec(2, "fyi-29", 29, to="bob")])
    _run(store, tmp_path / "arch", apply=True, repo=repo)
    assert _mids(store) == ["fyi-29"]
