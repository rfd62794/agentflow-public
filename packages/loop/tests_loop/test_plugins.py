import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import ledger, notify, plugins
from agentflow_loop.config import ConfigError


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path, digest=tmp_path / "digest.md", ledger_file=tmp_path / "ledger.jsonl")


def test_load_by_module_colon_class():
    assert plugins.load("agentflow_loop.notify:FileNotifier") is notify.FileNotifier


@pytest.mark.parametrize("spec", ["no_colon", "agentflow_loop.notify:Missing", "not_a_module_xyz:Thing"])
def test_bad_specs_raise_config_error(spec):
    with pytest.raises(ConfigError):
        plugins.load(spec)


def test_file_notifier_writes_newest_first(tmp_path):
    n = notify.FileNotifier(settings(tmp_path))
    assert n.notify("first", now=datetime(2026, 9, 21, 9, 0)) == "sent"
    n.notify("second\nline", urgent=True, now=datetime(2026, 9, 21, 9, 5))
    lines = [l for l in (tmp_path / "digest.md").read_text(encoding="utf-8").splitlines() if l.startswith("- ")]
    assert lines[0] == "- 2026-09-21 09:05 URGENT second line"
    assert lines[1] == "- 2026-09-21 09:00 first"


def test_file_notifier_caps_entries(tmp_path):
    n = notify.FileNotifier(settings(tmp_path), max_entries=3)
    for i in range(5):
        n.notify(f"m{i}")
    assert sum(1 for l in (tmp_path / "digest.md").read_text(encoding="utf-8").splitlines() if l.startswith("- ")) == 3


def test_local_ledger_appends_json_lines(tmp_path):
    led = ledger.LocalLedger(settings(tmp_path))
    assert led.record({"task": "review:x", "cost_usd": 0.03}) is True
    assert led.record(None) is False
    rows = [json.loads(l) for l in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["task"] == "review:x" and "ts" in rows[0]


def test_build_passes_settings(tmp_path):
    obj = plugins.build("agentflow_loop.ledger:LocalLedger", settings(tmp_path))
    assert isinstance(obj, ledger.LocalLedger)


def test_plugin_paths_make_outside_modules_importable(tmp_path):
    pkg = tmp_path / "outside_plugins_xyz"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "n.py").write_text("class N:\n    def __init__(self, settings):\n        self.s = settings\n", encoding="utf-8")
    s = SimpleNamespace(plugin_paths=(tmp_path,))
    obj = plugins.build("outside_plugins_xyz.n:N", s)
    assert obj.s is s
