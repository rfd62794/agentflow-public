"""free_fill._eval_models: the eval sweep's model list never names a paid
model - every candidate eval_run.check_free_model refuses is dropped before
`_eval_sweep` can spawn `eval run --config aider:<model>` for it
(2026-09-29: the sweep respawned aider:gemini/gemini-pro-latest, a paid-only
model, all evening).
"""

from types import SimpleNamespace

from agentflow_loop import free_fill


def _settings(free):
    return SimpleNamespace(state_dir=None, secrets_file=None, free=free)


def test_eval_models_drops_refused_inventory_picks(monkeypatch):
    """Restored after the free-provider-routing change. The original fed the
    paid gemini pick through the inventory; candidates no longer come from
    inventory picks (see test_inventory_pick_never_produces_a_candidate), so
    the refused candidate now arrives as a [free] code_models entry whose
    provider is off the lane. The drop is unchanged: the paid gemini model is
    refused while the openrouter :free one survives."""
    from agentflow_free import inventory
    monkeypatch.setattr(inventory, "load", lambda state_dir: {
        "providers": {"gemini": {"picks": {"review": "gemini-pro-latest"}}}})
    st = _settings({"providers": ["openrouter"],
                    "models": {"gemini": "gemini-3.8-flash"},
                    "code_models": ["gemini/gemini-pro-latest",
                                    "openrouter/x:free"]})
    assert free_fill._eval_candidates(st) ==         ["gemini/gemini-pro-latest", "openrouter/x:free"]
    assert free_fill._eval_models(st) == ["openrouter/x:free"]


def test_candidates_from_configured_models():
    """code_models empty -> candidates are the install's configured
    [free.models] slugs in aider's <provider>/<slug> form, one per
    [free] providers entry; a provider with no configured slug is skipped."""
    st = _settings({"providers": ["openrouter", "gemini", "groq"],
                    "models": {"openrouter": "or/model:free",
                               "gemini": "gemini-3.8-flash"}})
    assert free_fill._eval_candidates(st) == \
        ["openrouter/or/model:free", "gemini/gemini-3.8-flash"]   # groq: no slug
    assert free_fill._eval_models(st) == \
        ["openrouter/or/model:free", "gemini/gemini-3.8-flash"]


def test_inventory_pick_never_produces_a_candidate(monkeypatch):
    """The old fallback read the inventory's review pick - the source that
    respawned paid-only gemini/gemini-pro-latest (2026-09-29). Picks are
    ignored now, so the name can never be produced from one."""
    from agentflow_free import inventory
    doc = {"fetched_at": "2026-09-29T10:00:00",
           "providers": {
               "gemini": {"models": [], "limits": {},
                          "picks": {"review": "gemini-pro-latest"}},
               "openrouter": {"models": [], "limits": {},
                              "picks": {"review": "x:free"}}}}
    monkeypatch.setattr(inventory, "load", lambda state_dir: doc)
    st = _settings({"providers": ["openrouter", "gemini"],
                    "models": {"gemini": "gemini-3.8-flash"}})
    candidates = free_fill._eval_candidates(st)
    assert "gemini/gemini-pro-latest" not in candidates
    assert "openrouter/x:free" not in candidates
    assert candidates == ["gemini/gemini-3.8-flash"]


def test_eval_models_keeps_a_listed_code_model():
    """A model [free] code_models names is on the lane by definition - it is
    never filtered out."""
    st = _settings({"code_models": ["groq/qwen/qwen3.8-27b"],
                    "aider_bin": "aider"})
    assert free_fill._eval_models(st) == ["groq/qwen/qwen3.8-27b"]
