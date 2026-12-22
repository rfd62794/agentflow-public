"""Install the free-lane egress scrub exactly when agentflow_free.client is first imported.

The boundary must hold for every path that can reach a provider: agentflow_free.client fails
closed until free_egress.register() runs. Registering at `import agentflow_loop` made every
verb pay the scrub/silver/precheck import stack, so registration now rides on the client's own
import instead: nothing can use client without it having been imported, and the moment it is,
this hook installs the scrubber. Idempotent."""

from __future__ import annotations

import sys

TARGET = "agentflow_free.client"


def _register() -> None:
    from agentflow_loop import free_egress
    free_egress.register()


class _Finder:
    def find_spec(self, fullname, path=None, target=None):
        if fullname != TARGET:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None:
                inner = spec.loader.exec_module

                def exec_module(module, _inner=inner):
                    _inner(module)
                    _register()

                spec.loader.exec_module = exec_module
                return spec
        return None


def install() -> None:
    if TARGET in sys.modules:
        _register()
    elif not any(isinstance(f, _Finder) for f in sys.meta_path):
        sys.meta_path.insert(0, _Finder())
