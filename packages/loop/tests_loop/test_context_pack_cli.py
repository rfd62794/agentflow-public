"""CLI surface (spec 10): the `context` verb is registered, `pack --json`
prints the canonical pack, `--write` writes the same bytes, and `seed` is a
dry-run unless --apply, idempotent by stable key, and the shipped seed file
parses with no secret-shaped string."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cli
from agentflow_loop.cli_commands import context as context_cmd
from agentflow_loop.context_pack.types import Item

from .test_context_pack_builder import Clock, _Handoff, _Memory, _Source

NOW_ISO = "2026-10-03T19:00:00+00:00"
SEED_FILE = (Path(__file__).resolve().parents[3]
             / "docs" / "context-pack" / "seed-lessons.json")


def _settings(tmp_path, memory=None):
    return SimpleNamespace(name="test-install", state_dir=tmp_path,
                           memory=memory or {})


def _fake_sources(clock, items=()):
    return SimpleNamespace(
        rules=_Source([Item(id="rules:a", kind="rule", text="behave",
                            source="t", written_at=NOW_ISO, scope="shared")]),
        snapshot=_Source([]),
        memory=_Memory(list(items)),
        handoff=_Handoff(None),
        clock=clock)


def _args(**kw):
    base = dict(context_cmd="pack", agent="tester", task="", install=None,
                budget=0, cursor=None, json=False, write=None, scope=None,
                text=None, source="cli", supersedes=None, pack_hash=None,
                file=None, apply=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_verb_registered():
    assert "context" in cli.COMMANDS


def test_pack_json_and_write_file_fallback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(context_cmd, "load_settings",
                        lambda: _settings(tmp_path))
    clock = Clock()
    monkeypatch.setattr(context_cmd, "_Clock", lambda: clock)
    monkeypatch.setattr(context_cmd, "_sources",
                        lambda settings, c: _fake_sources(c))
    out_file = tmp_path / "pack.json"
    rc = context_cmd.dispatch(_args(json=True, write=str(out_file)))
    assert rc == 0
    printed = capsys.readouterr().out
    pack = json.loads(printed)
    assert pack["version"] == 1 and len(pack["hash"]) == 64
    assert [s["name"] for s in pack["sections"]] == [
        "rules", "snapshot", "memory", "handoff"]
    written = out_file.read_text(encoding="utf-8")
    # --write writes the same bytes the verb printed (plus a newline)
    assert json.loads(written) == pack


def test_seed_dry_run_idempotent_and_clean(tmp_path, monkeypatch, capsys):
    # the shipped seed file parses and carries no secret-shaped string
    from agentflow_loop.context_pack import redact
    entries = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    assert len(entries) == 5
    for e in entries:
        assert e["key"] and e["layer"] == "lessons" and e["scope"] == "shared"
        assert redact.scan(e["text"]) == []

    monkeypatch.setattr(context_cmd, "load_settings",
                        lambda: _settings(tmp_path))

    stored = {}

    class FakeStoreModule:
        async def store_memory(self, key, content, layer, source, db_path,
                               *, scope=None, hold=None):
            stored[key] = dict(content=content, layer=layer, scope=scope)

        def get_memory(self, key, db_path):
            return stored.get(key) and {"key": key, "content": "x"}

    fake_store = FakeStoreModule()

    import agentflow_memory.config_loader as cfg_loader
    import agentflow_memory.store as real_store
    import agentflow_loop.context_pack.memory_adapter as mem_adapter
    monkeypatch.setattr(cfg_loader, "service_config",
                        lambda config_path=None: {
                            "db_path": str(tmp_path / "m.db"),
                            "scopes": {"hold": ["personal", "shared"]}})
    monkeypatch.setattr(real_store, "store_memory", fake_store.store_memory)
    monkeypatch.setattr(
        mem_adapter, "StoreMemoryPort",
        lambda db_path, **kw: SimpleNamespace(
            get=lambda key: stored.get(key), recall=lambda *a: []))

    # dry-run: prints the plan, writes nothing
    rc = context_cmd.dispatch(_args(context_cmd="seed", file=str(SEED_FILE)))
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and stored == {}

    # --apply writes each entry through agentflow_memory with scope set
    rc = context_cmd.dispatch(
        _args(context_cmd="seed", file=str(SEED_FILE), apply=True))
    assert rc == 0
    assert len(stored) == 5 and all(v["scope"] == "shared"
                                    for v in stored.values())

    # idempotent by stable key: a second apply stores the same keys, no dupes
    rc = context_cmd.dispatch(
        _args(context_cmd="seed", file=str(SEED_FILE), apply=True))
    assert rc == 0 and len(stored) == 5


def test_seed_refuses_a_secret_shaped_entry(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "seed.json"
    bad.write_text(json.dumps([
        {"key": "k1", "layer": "lessons", "scope": "shared",
         "text": "token is ghp_" + "z" * 30}]), encoding="utf-8")
    monkeypatch.setattr(context_cmd, "load_settings",
                        lambda: _settings(tmp_path))
    rc = context_cmd.dispatch(
        _args(context_cmd="seed", file=str(bad), apply=True))
    assert rc == 2 and "secret" in capsys.readouterr().out
