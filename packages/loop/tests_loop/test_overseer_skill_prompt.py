"""Multi-instance IDE overseer C: the `overseer-beat` MCP prompt and the
`agentflow://session/brief` resource - an IDE's window into the resident
driver's beat context without spawning its own `devin acp` session (spec
docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md;
directive Multi_Instance_IDE_Overseer_Skill_IDE_Integration_Directive.md).

The prompt must return byte-for-byte the string overseer_driver._skill_text()
reads (the overseer-loop skill minus its front-matter). Reads go through
FastMCP's in-process Client so the real prompt/resource routing is exercised -
the same pattern tests_queue/test_resources.py uses.
"""

import asyncio
from types import SimpleNamespace

from fastmcp import Client

from agentflow_loop import overseer_driver
from directive_queue_mcp import resources
from directive_queue_mcp.server import mcp


def _prompt(name: str):
    """One in-process prompts/get round-trip."""
    async def go():
        async with Client(mcp) as client:
            return await client.get_prompt(name)
    return asyncio.run(go())


def _read(uri: str):
    """One in-process resources/read round-trip."""
    async def go():
        async with Client(mcp) as client:
            return await client.read_resource(uri)
    return asyncio.run(go())


def test_overseer_beat_returns_the_drivers_skill_text_byte_for_byte():
    text = resources.overseer_beat()
    assert text == overseer_driver._skill_text()
    assert text.strip()                          # the checkout ships the skill file
    assert not text.startswith("---")            # front-matter was stripped
    assert "/overseer-loop" in text


def test_overseer_beat_prompt_is_registered_and_serves_over_the_wire():
    async def go():
        async with Client(mcp) as client:
            names = [p.name for p in await client.list_prompts()]
            result = await client.get_prompt("overseer-beat")
            return names, result
    names, result = asyncio.run(go())
    assert "overseer-beat" in names
    assert result.messages
    assert result.messages[0].content.text == overseer_driver._skill_text()


def test_overseer_beat_never_raises_when_the_skill_cannot_be_read(monkeypatch):
    """Same rule oversight.safe()/beat() follow: a failure inside the loop
    package degrades the prompt to an apology string, never an error on the
    wire."""
    def boom():
        raise RuntimeError("loop package unavailable")

    monkeypatch.setattr(overseer_driver, "_skill_text", boom)
    assert "could not load" in resources.overseer_beat()


def test_session_brief_resource_returns_the_shared_brief(tmp_path, monkeypatch):
    """agentflow://session/brief (registered since D3) surfaces the same brief
    file the resident driver's install writes - an IDE renders "what is
    happening right now" without touching the event stream."""
    brief = tmp_path / "brief.md"
    brief.write_text("what is happening right now\n", encoding="utf-8")
    from agentflow_loop import config as loop_config
    monkeypatch.setattr(loop_config, "load",
                        lambda *a, **k: SimpleNamespace(brief_file=brief))
    assert _read("agentflow://session/brief")[0].text == \
        "what is happening right now\n"
