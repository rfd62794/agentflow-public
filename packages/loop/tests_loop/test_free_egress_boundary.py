"""The bypass tripwire: agentflow_free.client.ask is the one module allowed
to build a provider chat request - a module that posts to a provider base
URL or assembles its own chat-completions call skips the egress boundary
entirely, so this test walks agentflow_free + agentflow_loop with ast and
fails on one.

Three checks per file:
- the literal "/chat/completions" may appear only in client.py (a chat
  request built anywhere else is a boundary bypass by definition);
- an urllib Request/urlopen call whose source names PROVIDERS or a provider
  host is a provider-bound request - only the allowlisted non-prompt callers
  may have one;
- an urllib call whose URL is built in a variable inside a module that
  touches PROVIDERS or a provider host - the same thing with the string
  moved aside.

The allowlist is the existing legitimate non-prompt callers - anything new
in it needs a reviewer.
"""

import ast
from pathlib import Path

from agentflow_free import client

ROOT = Path(__file__).resolve().parents[3]
PACKAGE_DIRS = (ROOT / "packages" / "free" / "agentflow_free",
                ROOT / "packages" / "loop" / "agentflow_loop")
CLIENT_REL = "packages/free/agentflow_free/client.py"

ALLOWLIST = {
    "packages/free/agentflow_free/budget.py",          # the vercel /credits probe
    "packages/free/agentflow_free/inventory.py",       # the model-list probe
    "packages/free/agentflow_free/bench_credits.py",   # the openrouter GET /credits probe (read-only, key via unredirected header)
    "packages/free/agentflow_free/key_check.py",       # the openrouter GET /key + /credits probes (read-only, key via unredirected header)
    "packages/loop/agentflow_loop/free_fill.py",       # the inventory-refresh opener
    "packages/loop/agentflow_loop/cloud_agents/http.py",  # the cloud-agents http client
}

_HOSTS = tuple(client.PROVIDERS.values()) + tuple(
    base.split("//", 1)[1].split("/", 1)[0] for base in client.PROVIDERS.values())


def _is_urllib_call(node: ast.Call, from_names: set) -> bool:
    """True for urllib.request.Request/urlopen in either spelling -
    `urllib.request.urlopen(...)` or a `from urllib.request import` name."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in ("Request", "urlopen"):
        try:
            return ast.unparse(func.value) == "urllib.request"
        except Exception:                                   # noqa: BLE001
            return False
    return isinstance(func, ast.Name) and func.id in from_names


def _file_violations(path: Path) -> list[str]:
    src = path.read_text(encoding="utf-8")
    try:
        rel = path.relative_to(ROOT).as_posix()
    except ValueError:
        rel = path.name
    if rel == CLIENT_REL:
        return []
    out = []
    if "/chat/completions" in src:
        out.append(f"{rel}: builds its own chat-completions request")
    tree = ast.parse(src)
    from_names = {a.name for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom)
                  and node.module == "urllib.request" for a in node.names}
    module_has_provider_ref = "PROVIDERS" in src or any(h in src for h in _HOSTS)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_urllib_call(node, from_names):
            continue
        seg = ast.get_source_segment(src, node) or ""
        hits_provider = ("PROVIDERS" in seg or "/chat/completions" in seg
                         or any(h in seg for h in _HOSTS))
        if not hits_provider and not module_has_provider_ref:
            continue
        if rel in ALLOWLIST:
            continue
        out.append(f"{rel}:{node.lineno}: an urllib call aimed at a provider "
                   f"base URL outside client.ask - that prompt skips the "
                   f"egress scrub")
    return out


def _violations() -> list[str]:
    out = []
    for pkg_dir in PACKAGE_DIRS:
        for path in sorted(pkg_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            out += _file_violations(path)
    return out


def test_no_module_builds_its_own_provider_request():
    assert _violations() == []


def test_a_new_unscrubbed_provider_caller_fails(tmp_path):
    """The tripwire itself: a module posting prompt text to a provider URL -
    or hiding the URL in a variable - is flagged."""
    bad = tmp_path / "evil_module.py"
    bad.write_text(
        "import urllib.request\n"
        "from agentflow_free import client\n"
        "def post(prompt):\n"
        "    req = urllib.request.Request(\n"
        "        client.PROVIDERS['groq'] + '/chat/completions',\n"
        "        data=prompt)\n"
        "    return urllib.request.urlopen(req)\n",
        encoding="utf-8")
    assert _file_violations(bad)

    sneaky = tmp_path / "sneaky_module.py"
    sneaky.write_text(
        "import urllib.request\n"
        "from agentflow_free import client\n"
        "URL = client.PROVIDERS['openrouter'] + '/v1/chat/completions'\n"
        "def post(prompt):\n"
        "    return urllib.request.urlopen(urllib.request.Request(URL, data=prompt))\n",
        encoding="utf-8")
    assert _file_violations(sneaky)


def test_a_non_provider_urllib_call_is_fine(tmp_path):
    good = tmp_path / "fine_module.py"
    good.write_text(
        "import urllib.request\n"
        "def get(url):\n"
        "    return urllib.request.urlopen(urllib.request.Request(url))\n",
        encoding="utf-8")
    assert _file_violations(good) == []
