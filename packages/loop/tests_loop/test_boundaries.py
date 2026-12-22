"""The core never imports personal code: Telegram, OpenClaw and Portfolio are install plug-ins."""

import ast
from pathlib import Path

import pytest

LOOP = Path(__file__).resolve().parents[1] / "agentflow_loop"
FORBIDDEN = ("telegram", "openclaw", "trinity", "portfolio")


@pytest.mark.parametrize("path", sorted(LOOP.glob("*.py")), ids=lambda p: p.name)
def test_loop_imports_no_personal_code(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        for name in names:
            assert not any(bad in name.lower() for bad in FORBIDDEN), f"{path.name} imports {name}"
