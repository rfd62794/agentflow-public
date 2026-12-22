"""egress_boot: the import hook that installs the free-lane egress scrub when
agentflow_free.client is first imported (fails closed until register runs)."""

import sys
from types import SimpleNamespace

from agentflow_loop import egress_boot

TARGET = egress_boot.TARGET


def _isolate(monkeypatch, registered):
    monkeypatch.setattr(sys, "meta_path", [])
    monkeypatch.delitem(sys.modules, TARGET, raising=False)
    monkeypatch.setattr(egress_boot, "_register", lambda: registered.append(1))


def test_install_registers_when_target_already_imported(monkeypatch):
    registered = []
    _isolate(monkeypatch, registered)
    monkeypatch.setitem(sys.modules, TARGET, object())

    egress_boot.install()

    assert registered == [1]
    assert sys.meta_path == []


def test_install_adds_one_finder_and_is_idempotent(monkeypatch):
    registered = []
    _isolate(monkeypatch, registered)

    egress_boot.install()
    egress_boot.install()

    finders = [f for f in sys.meta_path if isinstance(f, egress_boot._Finder)]
    assert len(finders) == 1
    assert len(sys.meta_path) == 1
    assert registered == []


def test_find_spec_ignores_other_names(monkeypatch):
    registered = []
    _isolate(monkeypatch, registered)
    consulted = []

    class Other:
        def find_spec(self, fullname, path=None, target=None):
            consulted.append(fullname)
            return None

    sys.meta_path.append(Other())
    egress_boot.install()
    finder = sys.meta_path[0]

    assert finder.find_spec("os") is None
    assert finder.find_spec("agentflow_free") is None
    assert consulted == []


def test_find_spec_wraps_exec_so_register_runs_after_inner(monkeypatch):
    registered = []
    _isolate(monkeypatch, registered)
    events = []

    def inner_exec(module):
        events.append(("exec", module))

    spec = SimpleNamespace(loader=SimpleNamespace(exec_module=inner_exec))

    class Real:
        def find_spec(self, fullname, path=None, target=None):
            assert fullname == TARGET
            return spec

    sys.meta_path.append(Real())
    monkeypatch.setattr(egress_boot, "_register", lambda: events.append("register"))
    egress_boot.install()
    finder = sys.meta_path[0]

    found = finder.find_spec(TARGET, None, None)

    assert found is spec
    assert spec.loader.exec_module is not inner_exec
    spec.loader.exec_module("module-sentinel")
    assert events == [("exec", "module-sentinel"), "register"]
    assert registered == []


def test_find_spec_returns_none_when_no_inner_finder_claims_target(monkeypatch):
    registered = []
    _isolate(monkeypatch, registered)
    egress_boot.install()
    finder = sys.meta_path[0]

    assert finder.find_spec(TARGET, None, None) is None
    assert registered == []
