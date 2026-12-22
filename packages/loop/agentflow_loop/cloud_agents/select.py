"""Which lane a role lands in: local or a cloud provider (spec section 3.3).

One pure function: protected repos are never cloud whatever a row's Execute-On
says, a disabled lane is never cloud, and [cloud_agents].roles gates every
cloud answer, explicit Execute-On included whenever the role is known.
Reviewer/research prefer Devin while its quota reads under ceiling, else
Claude; a builder follows the row's model_provider (default devin).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Choice:
    where: str            # "local" | "cloud-devin" | "cloud-claude"
    provider: str         # "" | "devin" | "claude"
    reason: str
    gated: bool = False


def _fan_out(signals: dict) -> int:
    try:
        return int(signals.get("fan_out") or 0)
    except (TypeError, ValueError):
        return 0


def choose_where(role: str, repo: str, signals: dict, cfg, protected) -> Choice:
    signals = signals or {}
    explicit = signals.get("explicit")
    role = str(role or "")
    if repo in protected:
        return Choice("local", "", "protected repo")
    if not cfg.enabled:
        return Choice("local", "", "cloud agents off")
    if explicit:
        if role and role not in cfg.roles:
            return Choice("local", "",
                          f"explicit Execute-On ignored: {role} not in [cloud_agents].roles",
                          gated=True)
        provider = {"cloud-devin": "devin", "cloud-claude": "claude"}.get(explicit, "")
        return Choice(str(explicit), provider, f"explicit Execute-On: {explicit}")
    if role == "verifier":
        return Choice("local", "", "verifier runs local (needs the toolchain)")
    if role == "reviewer" and role in cfg.roles:
        cloudy = bool(signals.get("local_saturated"))
        reason = "local saturated" if cloudy else "local capacity open"
    elif role == "research" and role in cfg.roles:
        cloudy = _fan_out(signals) >= 3
        reason = f"fan_out {_fan_out(signals)}" + (" >= 3" if cloudy else " < 3")
    elif role == "builder":
        if role not in cfg.roles:
            return Choice("local", "", "builder not in [cloud_agents].roles")
        cloudy = bool(signals.get("needs_linux")) or _fan_out(signals) >= 2
        reason = ("needs_linux" if signals.get("needs_linux")
                  else f"fan_out {_fan_out(signals)}" + (" >= 2" if cloudy else " < 2"))
    else:
        return Choice("local", "", f"role {role or '?'} not cloud-eligible")
    if not cloudy:
        return Choice("local", "", f"{role}: {reason}")
    if role == "builder":
        provider = str(signals.get("model_provider") or "devin")
    else:
        provider = "devin" if signals.get("devin_quota_ok") else "claude"
    return Choice(f"cloud-{provider}", provider,
                  f"{role}: {reason}; provider {provider}")
