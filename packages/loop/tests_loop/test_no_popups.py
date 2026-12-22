"""Every process AgentFlow starts must start hidden.

The pulse runs every minute from pythonw (no console). On Windows each console program it starts
(git, powershell, cmd) then opens its own window unless created with CREATE_NO_WINDOW, and on
2026-09-21 that became a window flashing up every minute. This test fails for any new call that
forgets.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CALLS = {"run", "Popen", "call", "check_call", "check_output"}


def _calls_without_flags():
    missing = []
    for path in ROOT.glob("packages/*/*/*.py"):
        if any(part.startswith("tests_") for part in path.parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in CALLS and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                    and not any(k.arg == "creationflags" for k in node.keywords)):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return missing


def test_every_subprocess_starts_hidden():
    assert _calls_without_flags() == []
