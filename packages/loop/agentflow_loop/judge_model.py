"""`--judge-model PROVIDER:SLUG`: pin the judge's free lane to one model.

client.ask resolves the slug through inventory.resolve - which silently
swaps a vanished slug for the provider's pick - and routing.order can
reorder providers, so pinning is two parts: pin_lane narrows the lane dict
to one provider+model without mutating settings, and guard() turns any call
whose meta["model"] is not the pinned slug into an error row. A pinned run
therefore either used the pinned model for every row or says it did not.
"""

from __future__ import annotations


def parse(spec: str | None) -> tuple[str, str] | None:
    """`provider:slug` -> (provider, slug), split on the FIRST ':' so a
    slug's own colons survive (`openrouter:nvidia/x:free` keeps `:free`).
    None/'' -> None; an unknown provider (client.PROVIDERS) raises
    ValueError naming the valid ones."""
    spec = (spec or "").strip()
    if not spec:
        return None
    provider, sep, slug = spec.partition(":")
    from agentflow_free import client
    if not sep or provider not in client.PROVIDERS or not slug:
        raise ValueError(
            "--judge-model wants provider:slug with provider one of "
            f"{', '.join(client.PROVIDERS)} (got {spec!r})")
    return provider, slug


def pin_lane(lane, spec) -> dict:
    """A COPY of the lane dict pinned to the parsed spec: providers =
    [provider], models[provider] = slug. `spec` is parse()'s (provider,
    slug) tuple or the raw string. The input lane is never mutated."""
    provider, slug = spec if isinstance(spec, (tuple, list)) else parse(spec)
    out = dict(lane or {})
    models = dict(out.get("models") or {})
    models[provider] = slug
    out["providers"] = [provider]
    out["models"] = models
    return out


def guard(ask, slug: str):
    """Wrap an ask(prompt) -> (ok, text, meta): after every call the served
    model is compared to the pin; a mismatch is
    (False, 'pinned model <slug> not served; got <other>', meta), which
    judge_one scores `error`."""
    def wrapped(prompt):
        ok, text, meta = ask(prompt)
        meta = meta if isinstance(meta, dict) else {}
        if meta.get("model") != slug:
            return False, (f"pinned model {slug} not served; "
                           f"got {meta.get('model')}"), meta
        return ok, text, meta
    return wrapped
