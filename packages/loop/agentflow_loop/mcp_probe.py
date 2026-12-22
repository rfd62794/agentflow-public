"""`agentflow mcp-probe <target>` — connect to an MCP server the way a client does
and print what it actually got back.

Every "does client X see server Y" answer used to be a code read plus a mailed
guess: the queue MCP's `:8790` listener was dead for a day before anyone proved
it (PR #365), and the client docs kept saying "confirm on first connect". This
is `tests_queue/test_entity_tokens.py::test_streamable_http_end_to_end` as a
command — a real `fastmcp.Client` handshake, then the seven things a client asks
for, each reported independently so one failure never hides the rest:

1. initialize   — server name/version, protocol, capabilities (incl. whether
                  `resources.subscribe` is advertised — FastMCP 4.0.5 says False)
2. tools/list   — tool names; with `--expect <name>` the missing/extra diff
3. resources/list + resources/templates/list
4. prompts/list
5. whoami       — the actor the server derived for this token (or DQ_ACTOR on stdio)
6. hello        — the presence row, only when a token was given
7. refusal      — with `--expect-refusal`, prove approve_directive refuses this
                  caller (observer/worker pass, an approve-capable actor fails)

`target` is an `http(s)://.../mcp` URL or the literal `stdio`, which spawns this
checkout's queue server with the argv `setup.py::claude_mcp_argv` registers
(<checkout>/.venv/Scripts/python.exe -m directive_queue_mcp.server) under this
install's env. The token comes from --token or AGENTFLOW_MCP_TOKEN and is never
printed, enrolled or rotated — this module is a client, it only reads.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: The repo/filename pair the refusal step calls approve_directive with: a name
#: that can never exist in any workspace, so the call is provably side-effect
#: free no matter which actor makes it (service.approve's _find fails first).
_REFUSAL_REPO = "mcp-probe-nonexistent-repo"
_REFUSAL_FILE = "mcp-probe-nonexistent.md"


@dataclass
class Report:
    """What the probe saw, one field per step plus the failure list.

    A step that never ran (connect failed, or the tool list answered so later
    gates could not be checked) stays None; a step that ran and failed left an
    entry in `errors`. `ok` is what cli() turns into the exit code: every step
    clean and, with --expect, no tool missing (extras are reported, not failed).
    """

    target: str
    expect: str | None = None
    initialize: dict | None = None
    tools: list[str] | None = None
    tools_missing: list[str] = field(default_factory=list)
    tools_extra: list[str] = field(default_factory=list)
    resources: list[str] | None = None
    resource_templates: list[str] | None = None
    prompts: list[str] | None = None
    whoami: dict | None = None
    hello: dict | None = None
    refusal: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and not self.tools_missing

    def as_dict(self) -> dict:
        return {**asdict(self), "ok": self.ok}

    def as_text(self) -> str:
        """One line per step — the shape a 'paste your probe output' reply needs."""
        lines = [f"mcp-probe {self.target}"]
        init = self.initialize
        if init is None:
            lines.append("initialize: failed")
        else:
            caps = init.get("capabilities") or {}
            offered = ", ".join(k for k in ("tools", "resources", "prompts") if caps.get(k))
            lines.append(
                f"initialize: {init.get('server')} {init.get('version')} "
                f"(protocol {init.get('protocol')}; caps: {offered or 'none'}; "
                f"resources.subscribe={caps.get('resources.subscribe')})")
        lines.append(self._tools_line())
        lines.append(
            "resources: " + (", ".join(self.resources) if self.resources is not None else "not reached"))
        lines.append(
            "resource templates: "
            + (", ".join(self.resource_templates) if self.resource_templates is not None else "not reached"))
        lines.append(
            "prompts: " + (", ".join(self.prompts) if self.prompts is not None else "not reached"))
        if self.whoami is None:
            lines.append("whoami: skipped (server has no whoami tool, or tools/list failed)")
        else:
            lines.append("whoami: " + _pairs(self.whoami))
        if self.hello is None:
            lines.append("hello: skipped (no token given, or server has no hello tool)")
        else:
            lines.append("hello: " + _pairs(self.hello))
        lines.append("refusal: " + (self.refusal or "not checked (pass --expect-refusal)"))
        if self.errors:
            lines.append("errors:")
            lines += [f"- {e}" for e in self.errors]
        lines.append("ok: " + str(self.ok).lower())
        return "\n".join(lines)

    def _tools_line(self) -> str:
        if self.tools is None:
            return "tools: not reached"
        line = f"tools: {len(self.tools)} ({', '.join(self.tools)})"
        if self.expect is None:
            return line
        parts = [f"expect={self.expect}"]
        if self.tools_missing:
            parts.append("missing: " + ", ".join(self.tools_missing))
        if self.tools_extra:
            parts.append("extra: " + ", ".join(self.tools_extra))
        if not self.tools_missing and not self.tools_extra:
            parts.append("all present")
        return line + "; " + "; ".join(parts)


def _pairs(payload: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in payload.items())


def _uri(value) -> str:
    """The wire form back to the documented one: AnyUrl percent-encodes the
    braces in `agentflow://queue/{repo}`, so unquote for the report."""
    return urllib.parse.unquote(str(value))


def _payload(out) -> dict:
    """A call_tool result's structured payload as a plain dict."""
    data = getattr(out, "structured_content", None) or getattr(out, "data", None)
    return data if isinstance(data, dict) else {"value": data}


def expected_tools(name: str) -> set[str] | None:
    """The named expected-tool set, or None when the name is unknown.

    'queue' is the queue server's own declared set — imported from
    packages/queue/tests_queue/test_server.py, never copied, so a tool added to
    the server is automatically expected here. tests_queue is not an installed
    package, so outside a pytest run its parent dir goes on sys.path first.
    """
    if name != "queue":
        return None
    import importlib
    try:
        return set(importlib.import_module("tests_queue.test_server").EXPECTED_TOOL_NAMES)
    except ImportError:
        from agentflow_loop.config import REPO_ROOT
        pkg = str(REPO_ROOT / "packages" / "queue")
        sys.path.insert(0, pkg)
        try:
            return set(importlib.import_module("tests_queue.test_server").EXPECTED_TOOL_NAMES)
        finally:
            sys.path.remove(pkg)


def _approve_capable() -> frozenset:
    """The queue's approve-capable actors (HUMAN_ACTORS | DELEGATE_ACTORS), lazily
    so a non-queue target never needs directive_queue_mcp importable. Empty means
    the payload check alone decides."""
    try:
        from directive_queue_mcp import queue_block
    except ImportError:
        return frozenset()
    return queue_block.HUMAN_ACTORS | queue_block.DELEGATE_ACTORS


def _proxy_httpx_factory(proxy: str):
    """An httpx2 client factory pinned to `proxy` with trust_env off, so env
    vars - NO_PROXY especially - cannot exempt the hub's tailnet address from
    it (a userspace-tailscale install has no other road to the hub). The
    StreamableHttpTransport calls it with headers/auth/follow_redirects and,
    when a read timeout is set, timeout; the rest mirrors
    mcp.shared._httpx_utils.create_mcp_http_client's defaults."""
    def factory(headers=None, timeout=None, auth=None, follow_redirects=True,
                **_ignored):
        import httpx2
        if timeout is None:
            timeout = httpx2.Timeout(30.0, read=300.0)
        return httpx2.AsyncClient(headers=headers, timeout=timeout, auth=auth,
                                  follow_redirects=follow_redirects,
                                  proxy=proxy, trust_env=False)
    return factory


def _stdio_transport():
    """The `stdio` target's spawn seam: the argv `setup.py` registers for every
    MCP client — this checkout's venv python, `-m directive_queue_mcp.server`,
    under this install's env. Tests patch this to return an in-memory server, so
    no test ever launches a real interpreter."""
    from fastmcp.client.transports import StdioTransport
    from agentflow_loop.config import REPO_ROOT, load
    python = REPO_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        python = Path(sys.executable)
    env = dict(os.environ)
    try:
        settings = load()
    except Exception:                                                    # noqa: BLE001
        settings = None      # a broken config is exactly what a probe diagnoses
    if settings is not None:
        env.setdefault("AGENTFLOW_CONFIG", str(settings.source))
        env.setdefault("WORKSPACE_ROOT", str(settings.workspace))
        env.setdefault("DISPATCH_LOG_DIR", str(settings.state_dir / "dispatch_logs"))
    return StdioTransport(str(python), ["-m", "directive_queue_mcp.server"],
                          env=env, keep_alive=False)


async def _step(report: Report, label: str, call):
    """One probe step: a raised exception is an error entry, never a stop."""
    try:
        return await call()
    except Exception as exc:                                             # noqa: BLE001
        report.errors.append(f"{label}: {exc}")
        return None


async def _collect(client, report: Report, token: str | None, expect_refusal: bool) -> None:
    async with client:
        # 1. initialize — the handshake already ran inside `async with`; read it back.
        info, caps = client.server_info, client.server_capabilities
        resources_cap = getattr(caps, "resources", None)
        report.initialize = {
            "server": getattr(info, "name", None),
            "version": getattr(info, "version", None),
            "protocol": client.protocol_version,
            "capabilities": {
                "tools": getattr(caps, "tools", None) is not None,
                "resources": resources_cap is not None,
                "prompts": getattr(caps, "prompts", None) is not None,
                "resources.subscribe": bool(getattr(resources_cap, "subscribe", None)),
            },
        }
        if info is None:
            report.errors.append("initialize: server returned no implementation info")
        # 2. tools/list
        tools = await _step(report, "tools/list", client.list_tools)
        if tools is not None:
            report.tools = sorted(t.name for t in tools)
            if report.expect is not None:
                try:
                    want = expected_tools(report.expect)
                except Exception as exc:                                 # noqa: BLE001
                    want = None
                    report.errors.append(
                        f"expect {report.expect}: tool set unreadable ({exc})")
                if want is not None:
                    report.tools_missing = sorted(want - set(report.tools))
                    report.tools_extra = sorted(set(report.tools) - want)
                    if report.tools_missing:
                        report.errors.append(
                            f"expect {report.expect}: missing "
                            + ", ".join(report.tools_missing))
                elif not report.errors or not report.errors[-1].startswith("expect"):
                    report.errors.append(
                        f"expect: no tool set named {report.expect!r}")
        # 3. resources/list + resources/templates/list
        res = await _step(report, "resources/list", client.list_resources)
        if res is not None:
            report.resources = sorted(_uri(r.uri) for r in res)
        tpl = await _step(report, "resources/templates/list", client.list_resource_templates)
        if tpl is not None:
            report.resource_templates = sorted(_uri(t.uri_template) for t in tpl)
        # 4. prompts/list
        prompts = await _step(report, "prompts/list", client.list_prompts)
        if prompts is not None:
            report.prompts = sorted(p.name for p in prompts)
        # 5. whoami — conditional on the server listing it
        if report.tools is not None and "whoami" in report.tools:
            out = await _step(report, "whoami", lambda: client.call_tool("whoami", {}))
            if out is not None:
                report.whoami = _payload(out)
                if "error" in report.whoami:
                    report.errors.append(f"whoami: {report.whoami['error']}")
        # 6. hello — only when a token was given (stdio has no token path)
        if token and report.tools is not None and "hello" in report.tools:
            out = await _step(report, "hello",
                              lambda: client.call_tool("hello", {"kind": "client"}))
            if out is not None:
                report.hello = _payload(out)
                if "error" in report.hello:
                    report.errors.append(f"hello: {report.hello['error']}")
        # 7. the refused write — only when asked
        if expect_refusal:
            await _check_refusal(report, client)


async def _check_refusal(report: Report, client) -> None:
    """The --expect-refusal step: approve_directive must return an "error"
    payload AND the whoami actor must not be approve-capable. The payload alone
    cannot prove refusal — approve() looks the directive up before it gates, so
    a nonexistent repo returns not-found for Robert too; the actor-shape check is
    what makes an approver token fail here."""
    if not report.tools or "approve_directive" not in report.tools:
        report.errors.append("refusal: server lists no approve_directive to refuse")
        return
    out = await _step(report, "refusal", lambda: client.call_tool(
        "approve_directive", {"repo": _REFUSAL_REPO, "filename": _REFUSAL_FILE}))
    if out is None:
        return
    payload = _payload(out)
    error = payload.get("error")
    if out.is_error or not isinstance(error, str):
        report.errors.append("refusal: approve_directive did not return an error payload "
                             f"(is_error={out.is_error})")
        return
    actor = str((report.whoami or {}).get("actor") or "")
    if actor and actor in _approve_capable():
        report.errors.append(
            f"refusal: actor {actor} is approve-capable - this token can approve")
        return
    report.refusal = error


def probe(target: str, *, token: str | None = None, expect: str | None = None,
          expect_refusal: bool = False, timeout: float = 15.0,
          proxy: str = "") -> Report:
    """Connect like a client and collect the seven-step report. Never raises:
    every failure — including a refused token at the handshake — lands in
    report.errors instead. `proxy` (an http:// URL) sends an http(s) target's
    client through that proxy — the queue MCP beside a mailbox hub is hub-side
    traffic. Unset or a non-http(s) target: nothing changes."""
    from fastmcp import Client
    report = Report(target=target, expect=expect)
    try:
        if proxy and target.startswith(("http://", "https://")):
            from fastmcp.client.transports import StreamableHttpTransport
            transport = StreamableHttpTransport(
                target, auth=token or None,
                httpx_client_factory=_proxy_httpx_factory(proxy))
            client = Client(transport, timeout=timeout,
                            init_timeout=max(timeout, 30.0))
        else:
            transport = _stdio_transport() if target == "stdio" else target
            auth = None if target == "stdio" else (token or None)
            client = Client(transport, auth=auth, timeout=timeout,
                            init_timeout=max(timeout, 30.0))
        asyncio.run(_collect(client, report, token, expect_refusal))
    except Exception as exc:                                             # noqa: BLE001
        report.errors.append(f"connect: {exc}")
    return report


def cli(args) -> int:
    """`agentflow mcp-probe <target>`: prints the report either way, exit 0 when
    every step succeeded and expectations held, 1 otherwise."""
    token = args.token or os.environ.get("AGENTFLOW_MCP_TOKEN")
    proxy = getattr(args, "proxy", None)
    if proxy is None:                    # unset flag defaults to [mailbox] proxy
        from directive_queue_mcp import mailbox_client
        proxy = mailbox_client.proxy_url()
    report = probe(args.target, token=token, expect=args.expect,
                   expect_refusal=args.expect_refusal, proxy=proxy)
    print(json.dumps(report.as_dict(), indent=2) if args.json else report.as_text())
    return 0 if report.ok else 1
