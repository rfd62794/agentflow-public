"""Load the classes an install names as `module:Class`. No plug-in framework - one import."""

from __future__ import annotations

import importlib
import sys

from agentflow_loop.config import ConfigError


def load(spec: str) -> type:
    module, _, name = spec.partition(":")
    if not module or not name:
        raise ConfigError(f"plug-in {spec!r} must look like module:Class")
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as exc:
        raise ConfigError(f"plug-in {spec!r} could not be loaded: {exc}") from exc


def build(spec: str, settings) -> object:
    """Instantiate a plug-in. `settings.plugin_paths` lets an install keep its plug-ins in its
    own repo (e.g. the personal Telegram notifier in Portfolio) without the core importing it."""
    for folder in reversed(getattr(settings, "plugin_paths", ()) or ()):
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
    return load(spec)(settings)


def build_notifier(settings) -> object:
    """`[plugins] notifier`, then the opt-in `[notify.ntfy]` tee. With ntfy off
    (the default) this is exactly `build(settings.notifier, settings)`."""
    from agentflow_loop import notify_ntfy
    return notify_ntfy.wrap(build(settings.notifier, settings), settings)
