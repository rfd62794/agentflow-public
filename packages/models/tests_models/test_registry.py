"""registry: the shipped model catalog loads and validates like the agents
roster does; refusal() is the quarantine feed into lane resolution - shipped
flags, lane lists and probe results, fail closed, and no opinion at all for a
spec the catalog never shipped."""

import json

import pytest

from agentflow_models import compat, registry
from agentflow_models.registry import Model, Registry, RegistryError


def _write(tmp_path, text):
    path = tmp_path / "models.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _reg(*models):
    return Registry(models=tuple(models))


def _results(state_dir, *rows):
    doc = {"run_at": "2026-09-28T12:00:00", "timeout_seconds": 60,
           "results": list(rows)}
    path = compat.results_file(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


# --- the shipped catalog ----------------------------------------------------


def test_the_shipped_registry_loads_and_validates():
    reg = registry.load()
    assert reg.names()
    assert all(m.provider for m in reg.models)
    assert all(lane in registry.LANES for m in reg.models for lane in m.lanes)


def test_the_lane_vocabulary_matches_the_agents_roster():
    """LANES mirrors agentflow_agents.registry.LANES minus 'deterministic' (a
    shell command, no model) - drift between them would validate rows against
    lane names that cannot be resolved."""
    from agentflow_agents import registry as agents_registry
    assert set(registry.LANES) == set(agents_registry.LANES) - {"deterministic"}


def test_find_is_exact_first_then_case_insensitive():
    reg = registry.load()
    model = reg.find(reg.names()[0])
    assert model is not None
    assert reg.find(model.name.upper()) == model
    assert reg.find("no/such-model") is None


# --- load-time validation ----------------------------------------------------


def test_a_row_with_an_unknown_lane_fails_at_load(tmp_path):
    path = _write(tmp_path, '[[model]]\nname = "x"\nprovider = "p"\nlanes = ["turbo"]\n')
    with pytest.raises(RegistryError, match="unknown lanes"):
        registry.load(path)


def test_name_provider_and_lanes_are_required(tmp_path):
    path = _write(tmp_path, '[[model]]\nname = "x"\nprovider = "p"\n')
    with pytest.raises(RegistryError, match="lanes is required"):
        registry.load(path)


def test_duplicate_names_fail_at_load(tmp_path):
    path = _write(tmp_path, '[[model]]\nname = "x"\nprovider = "p"\nlanes = ["cheap"]\n'
                            '[[model]]\nname = "X"\nprovider = "q"\nlanes = ["cheap"]\n')
    with pytest.raises(RegistryError, match="duplicate"):
        registry.load(path)


def test_a_reason_without_quarantine_fails_at_load(tmp_path):
    path = _write(tmp_path, '[[model]]\nname = "x"\nprovider = "p"\nlanes = ["cheap"]\n'
                            'quarantine_reason = "why"\n')
    with pytest.raises(RegistryError, match="quarantine_reason"):
        registry.load(path)


def test_a_quarantined_row_needs_its_reason(tmp_path):
    path = _write(tmp_path, '[[model]]\nname = "x"\nprovider = "p"\nlanes = ["cheap"]\n'
                            'quarantined = true\n')
    with pytest.raises(RegistryError, match="quarantine_reason"):
        registry.load(path)


def test_malformed_toml_fails_at_load(tmp_path):
    with pytest.raises(RegistryError):
        registry.load(_write(tmp_path, "[[[model"))


# --- refusal(): the quarantine feed ------------------------------------------


def test_an_unregistered_spec_gets_no_shipped_opinion(tmp_path):
    """The registry cannot quarantine a spec it never catalogued - refusing
    unknowns would silently disable every install's own [agents] specs."""
    reg = _reg(Model(name="m", provider="p", lanes=("cheap",)))
    assert registry.refusal("other/spec", "cheap", tmp_path, registry=reg) is None
    assert registry.refusal("other/spec", "strong", tmp_path, registry=reg) is None


def test_probe_evidence_gates_an_unregistered_spec(tmp_path):
    """A lane pointed at a spec the catalog never shipped is still gated by
    what the probe recorded - empirical evidence needs no registry row."""
    reg = _reg(Model(name="m", provider="p", lanes=("cheap", "strong")))
    _results(tmp_path, {"model": "openrouter/x:free", "task": "json_contract",
                        "ok": False, "error": "check_failed", "duration_s": 2.0})
    assert "compat probe" in registry.refusal("openrouter/x:free", "strong",
                                              tmp_path, registry=reg)
    assert "never cleared" in registry.refusal("unprobed/y", "cheap",
                                               tmp_path, registry=reg)
    assert registry.refusal("unprobed/y", "strong", tmp_path, registry=reg) is None


def test_a_quarantined_model_is_refused_on_every_lane(tmp_path):
    reg = _reg(Model(name="m", provider="p", lanes=("cheap", "strong"),
                     quarantined=True, quarantine_reason="probe failures"))
    reason = registry.refusal("m", "strong", tmp_path, registry=reg)
    assert "quarantined" in reason and "probe failures" in reason


def test_a_registered_model_carries_only_its_listed_lanes(tmp_path):
    reg = _reg(Model(name="m", provider="p", lanes=("cheap",)))
    assert registry.refusal("m", "cheap", tmp_path, registry=reg) is None
    reason = registry.refusal("m", "strong", tmp_path, registry=reg)
    assert "not registered" in reason and "strong" in reason


def test_a_probe_failure_refuses_the_model(tmp_path):
    reg = _reg(Model(name="m", provider="p", lanes=("cheap", "strong")))
    _results(tmp_path, {"model": "m", "task": "short_reply", "ok": False,
                        "error": "harness_timeout", "duration_s": 9.9})
    reason = registry.refusal("m", "strong", tmp_path, registry=reg)
    assert "compat probe" in reason and "short_reply" in reason


def test_a_clean_probe_passes(tmp_path):
    reg = _reg(Model(name="m", provider="p", lanes=("cheap",)))
    _results(tmp_path, {"model": "m", "task": "short_reply", "ok": True,
                        "duration_s": 1.0})
    assert registry.refusal("m", "cheap", tmp_path, registry=reg) is None


def test_the_cheap_lane_refuses_a_model_absent_from_probe_results(tmp_path):
    """Once an install has probe results, a registered model they do not cover
    is 'unprobed-bad' on the cheap lane - the lane that exists to run weak
    models only carries measured ones."""
    reg = _reg(Model(name="m", provider="p", lanes=("cheap", "strong")))
    _results(tmp_path, {"model": "other", "task": "short_reply", "ok": True,
                        "duration_s": 1.0})
    assert "never cleared" in registry.refusal("m", "cheap", tmp_path, registry=reg)
    assert registry.refusal("m", "strong", tmp_path, registry=reg) is None


def test_no_probe_file_is_no_evidence(tmp_path):
    """An install that never ran the probe keeps its shipped lanes - the
    absence of measurements cannot quarantine anything."""
    reg = _reg(Model(name="m", provider="p", lanes=("cheap",)))
    assert registry.refusal("m", "cheap", tmp_path, registry=reg) is None
    assert registry.refusal("m", "cheap", None, registry=reg) is None
