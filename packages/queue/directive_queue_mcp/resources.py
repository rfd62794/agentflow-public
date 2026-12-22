"""D3 resources, the app-level watch substitute, its poller, and the `beat` prompt
(spec 2026-09-27-mcp-entities §5; MCP_Entities_D3_Resources_Directive.md).

Split out of server.py (2026-09-28) for the 600-line size ratchet
(tests_core/test_architecture.py), the same way directive_lint_dispatch_checks
left directive_lint. Nothing here registers itself: server.py calls
`register(mcp)` once, after its own tools, and `main()` starts the poller.
Every function stays a plain module-level callable, so tests drive
`queue_resource`/`watch_resource`/`_poll_once`/`beat` directly and patch this
module's state (`_WATCHED`, `_LAST_SEEN`, `_WATCH_LOOP`, `_POLLER_STARTED`,
`_start_poller`); the workspace is config.WORKSPACE_ROOT, read at call time.

Push-on-change is app-level, NOT the protocol verb: FastMCP 4.0.5 never passes
the MCP SDK's on_subscribe_resource hooks, so every server it builds advertises
resources.subscribe=false and a client's resources/subscribe gets Method not
found before any code here runs. The substitute is the watch_resource/
unwatch_resource tools plus a daemon poller that pushes
notifications/resources/updated over the live ServerSession when a watched
URI's backing file changes.
"""

import asyncio
import json
import threading
import time
from typing import Any

from fastmcp import Context

from directive_queue_mcp import config, service
from directive_queue_mcp.scanner import scan_workspace


def _to_dict(info):
    # service._to_dict is the one row shaper (server's tools and the `agentflow
    # queue` CLI use it too); it was server._to_dict before Queue_Write_CLI.
    return service._to_dict(info)


def queue_resource(repo: str) -> str:
    """One repo's live directive queue, reshaped as JSON (same rows scan_workspace_directives
    computes), scoped to `repo`. Every directive, not just the actionable ones - a client
    watching its own queue's history wants Done rows too."""
    rows = [_to_dict(d) for d in scan_workspace(config.WORKSPACE_ROOT) if d.repo.lower() == repo.lower()]
    return json.dumps({"repo": repo, "count": len(rows), "directives": rows}, indent=1)


def brief_resource() -> str:
    """The shared session brief (settings.brief_file) - Desktop and a terminal session read the
    same "what's going on" text. A placeholder line, never an error, when the file doesn't exist
    yet (a fresh install before anything has written one)."""
    from agentflow_loop import config as loop_config
    settings = loop_config.load()
    path = settings.brief_file
    if not path.is_file():
        return f"(no session brief yet at {path})"
    return path.read_text(encoding="utf-8", errors="replace")


def mailbox_resource(entity: str) -> str:
    """That entity's inbox, in full - the read-side mirror of mailbox_read, addressed to a
    NAMED entity rather than "whoever is calling." Refused for anyone but that entity or a
    human queue actor - an observer/worker token reads only its own mail, never a peer's."""
    from directive_queue_mcp import queue_block as qb
    actor = service.current_actor()
    if actor != entity and actor not in qb.HUMAN_ACTORS:
        raise PermissionError(f"agentflow://mailbox/{entity} is {entity}'s own inbox; "
                              f"{actor} may not read it")
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()          # real env: AGENTFLOW_CONFIG's [mailbox] table
    # env={}: settings()'s precedence is `env.get("AGENTFLOW_AGENT") or actor` - if this SERVER
    # process ever had AGENTFLOW_AGENT set, a bare actor=entity would silently read the
    # PROCESS's own mail instead of `entity`'s. env={} forces `actor` (=entity) to win always;
    # `block` (read from the real env above) still carries the real hub_url/token_file.
    s = mailbox_client.settings(env={}, block=block, actor=entity)
    # Only the entity's OWN read advances its saved cursor. A human (or any peer the
    # gate above lets through) reads from the same position but with an explicit
    # `since`, which read_new never saves - otherwise Robert peeking at claude-desktop's
    # inbox would make those messages vanish from claude-desktop's next mailbox_read
    # (review of 36080b8f, F1).
    since = None if actor == entity else mailbox_client.load_cursor(s.cursor_name)
    try:
        msgs = mailbox_client.read_new(s, since=since)
    except mailbox_client.MailboxError as exc:
        return json.dumps({"error": str(exc), "as": entity})
    return json.dumps({"as": entity, "messages": msgs}, indent=1)



# --- resource watching: the app-level subscribe substitute (module docstring explains why
# the protocol's resources/subscribe cannot exist on FastMCP 4.0.5) --------------------------

_WATCH_LOCK = threading.Lock()
_WATCHED: dict[str, dict[str, Context]] = {}   # uri -> {session_id: Context}
_WATCH_LOOP: asyncio.AbstractEventLoop | None = None
_LAST_SEEN: dict[str, float] = {}     # uri -> last-known max mtime
WATCH_POLL_SECONDS = 5.0


def watch_resource(uri: str, ctx: Context) -> dict[str, Any]:
    """Subscribe to push updates for `uri` - NOT the MCP protocol's resources/subscribe
    (FastMCP 4.0.5 has no such verb; see this file's module docstring). A client calls this
    once; afterwards it may get an unsolicited notifications/resources/updated when the
    poller (below) sees `uri` change. Only agentflow://queue/<repo> and
    agentflow://session/brief are pollable - mailbox is read-only (see "What NOT to do")."""
    global _WATCH_LOOP
    if not (uri.startswith("agentflow://queue/") or uri == "agentflow://session/brief"):
        return {"error": f"{uri!r} has no poller; watching it would never notify"}
    with _WATCH_LOCK:
        _WATCH_LOOP = _WATCH_LOOP or asyncio.get_running_loop()
        _WATCHED.setdefault(uri, {})[ctx.session_id] = ctx
        # Baseline the watched file's mtime now: without it the first poll sees "no
        # last-seen value" as a change and pushes one spurious resources/updated.
        if uri not in _LAST_SEEN:
            seen = _mtime_for(uri)
            if seen is not None:
                _LAST_SEEN[uri] = seen
    # main() starts the poller for `python -m directive_queue_mcp.server`, but
    # agentflow_loop.mailbox_mcp._run (the tailnet HTTP listener - the transport watching
    # exists for) calls mcp.run() directly and never reaches main(). The first real watch
    # starts it here too; _start_poller is idempotent, and a watch registered with no poller
    # running would silently never notify.
    _start_poller()
    return {"watching": uri}


def unwatch_resource(uri: str, ctx: Context) -> dict[str, Any]:
    """Undo watch_resource; a no-op if this session was not watching `uri`."""
    with _WATCH_LOCK:
        _WATCHED.get(uri, {}).pop(ctx.session_id, None)
    return {"watching": False, "uri": uri}


_POLLER_STARTED = False


def _queue_mtime(repo: str) -> float | None:
    from directive_queue_mcp.scanner import discover_directive_files, discover_repos
    for repo_path in discover_repos(config.WORKSPACE_ROOT):
        if repo_path.name.lower() == repo.lower():
            return max((p.stat().st_mtime for p in discover_directive_files(repo_path)),
                       default=0.0)
    return None


def _brief_mtime() -> float | None:
    from agentflow_loop import config as loop_config
    path = loop_config.load().brief_file
    return path.stat().st_mtime if path.is_file() else None


def _mtime_for(uri: str) -> float | None:
    """The backing file's newest mtime for a pollable uri (None: nothing to poll yet)."""
    if uri.startswith("agentflow://queue/"):
        return _queue_mtime(uri.removeprefix("agentflow://queue/"))
    return _brief_mtime()


def _poll_once() -> None:
    with _WATCH_LOCK:
        uris = list(_WATCHED.keys())
    for uri in uris:
        mtime = _mtime_for(uri)
        if mtime is None or _LAST_SEEN.get(uri) == mtime:
            continue
        _LAST_SEEN[uri] = mtime
        with _WATCH_LOCK:
            sessions = dict(_WATCHED.get(uri, {}))
        for session_id, ctx in sessions.items():
            fut = asyncio.run_coroutine_threadsafe(ctx.session.send_resource_updated(uri),
                                                   _WATCH_LOOP)
            try:
                fut.result(timeout=5.0)
            except Exception:                                        # noqa: BLE001
                with _WATCH_LOCK:                                    # dead session - drop it
                    _WATCHED.get(uri, {}).pop(session_id, None)


def _poll_forever() -> None:
    while True:
        time.sleep(WATCH_POLL_SECONDS)
        if _WATCH_LOOP is not None:
            _poll_once()


def _start_poller() -> None:
    global _POLLER_STARTED
    if not _POLLER_STARTED:
        _POLLER_STARTED = True
        threading.Thread(target=_poll_forever, daemon=True, name="resource-watcher").start()


def beat() -> str:
    """The overseer-beat prompt (overseer.md's charter+body, overseer-beat.yaml's steps),
    rendered with this install's name - any client that can invoke a server-side prompt runs
    one beat without a terminal. Never raises: a catalog load failure returns an apology
    string, the same rule oversight.safe() applies to tools."""
    from agentflow_loop import config as loop_config
    from agentflow_loop.config import REPO_ROOT
    install = loop_config.load().name
    try:
        from agentflow_agents import catalog, pipelines
        cat = catalog.scan(catalog.default_roots(project=REPO_ROOT))
        persona = cat.canonical("persona", "overseer")
        pipe = cat.canonical("pipeline", "overseer-beat")
    except Exception as exc:                                          # noqa: BLE001
        return f"beat: could not load the overseer persona/pipeline on {install}: {exc}"
    parts = [f"Overseer beat — install: {install}"]
    if persona is not None:
        if persona.spec.charter:
            parts.append(persona.spec.charter)
        if persona.spec.body:
            parts.append(persona.spec.body)
    if pipe is not None:
        parts.append(pipelines.render(pipe.spec, cat))
    return "\n\n".join(parts)


def overseer_beat() -> str:
    """The overseer-loop skill text (.devin/skills/overseer-loop/SKILL.md with its
    front-matter stripped) - byte-for-byte the same string
    agentflow_loop.overseer_driver._skill_text() reads for the resident driver's
    beat prompt, so an IDE can fetch that exact context as an MCP prompt instead
    of spawning its own `devin acp` session. An apology string, never a raise,
    when the loop package or the file is unavailable - the same rule beat()
    follows."""
    try:
        from agentflow_loop import overseer_driver
        return overseer_driver._skill_text()
    except Exception as exc:                                          # noqa: BLE001
        return f"overseer-beat: could not load the overseer-loop skill text: {exc}"


def overseer_persona_resource() -> str:
    """The overseer persona (charter + resolved body) as markdown for any MCP client."""
    try:
        from agentflow_agents import catalog
        from agentflow_loop.config import REPO_ROOT
        cat = catalog.scan(catalog.default_roots(project=REPO_ROOT))
        entry = cat.canonical("persona", "overseer")
        if entry is None:
            return "overseer-persona: no overseer persona found in the catalog"
        parts = []
        if getattr(entry.spec, "charter", ""):
            parts.append(entry.spec.charter)
        body = catalog.persona_text(entry, cat).strip()
        if body:
            parts.append(body)
        return "\n\n".join(parts)
    except Exception as exc:                                          # noqa: BLE001
        return f"overseer-persona: could not load the overseer persona: {exc}"


def overseer_skill_resource() -> str:
    """The Agy overseer-loop skill (.agents/skills/agy-loop/SKILL.md, frontmatter stripped),
    falling back to overseer_beat() if absent."""
    try:
        from agentflow_loop.config import REPO_ROOT
        skill_path = REPO_ROOT / ".agents" / "skills" / "agy-loop" / "SKILL.md"
        if skill_path.is_file():
            text = skill_path.read_text(encoding="utf-8")
            if text.startswith("---"):
                parts = text.split("---", 2)
                if len(parts) == 3:
                    return parts[2].lstrip("\r\n")
            return text
    except Exception as exc:                                          # noqa: BLE001
        return f"overseer-skill: could not load .agents/skills/agy-loop/SKILL.md: {exc}"
    return overseer_beat()


def overseer_beat_resource() -> str:
    """The full rendered overseer-beat prompt (install, persona, pipeline steps)."""
    return beat()


def register(mcp) -> None:
    """Attach the resources, the two watch tools and the beat prompts to `mcp`.
    watch_resource runs ON the server's event loop (run_in_thread=False): it captures
    that loop for the poller thread's run_coroutine_threadsafe; the default threadpool
    dispatch would leave asyncio.get_running_loop() with no running loop to find."""
    mcp.resource("agentflow://queue/{repo}", mime_type="application/json")(queue_resource)
    mcp.resource("agentflow://session/brief", mime_type="text/markdown")(brief_resource)
    mcp.resource("agentflow://mailbox/{entity}", mime_type="application/json")(mailbox_resource)
    mcp.resource("agentflow://overseer/persona", mime_type="text/markdown")(overseer_persona_resource)
    mcp.resource("agentflow://overseer/skill", mime_type="text/markdown")(overseer_skill_resource)
    mcp.resource("agentflow://overseer/beat", mime_type="text/markdown")(overseer_beat_resource)
    mcp.tool(run_in_thread=False)(watch_resource)
    mcp.tool()(unwatch_resource)
    mcp.prompt()(beat)
    mcp.prompt("overseer-beat")(overseer_beat)
