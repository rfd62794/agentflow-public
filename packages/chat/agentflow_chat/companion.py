"""The Companion: what `ask` inside `agentflow watch` is (Companion_Watch_Directive, 2026-09-25).

Robert watches one terminal while the real work runs headless underneath, so the chat's
model call is a Companion - [chat] model ("haiku" by default, `ask+ ` escalates to
escalate_model), a capped live-state snapshot on every turn, and a narrow tool
allow-list instead of `--permission-mode auto`: it reads state, nudges a run, mails an
agent and records follow-ups. Approve, merge, Done, power and queue moves stay verbs a
human types - the Companion may suggest the exact line, never run it.

The same profile backs the spawned path (serve.answer): there is one `ask` and it is
the Companion wherever a channel reaches it.
"""

from __future__ import annotations

from agentflow_chat.conversation import Sessions
from agentflow_chat.message import Message

#: The Companion's tool profile - headless.py's ALLOWED_TOOLS shape, reused: one tuple
#: handed to `--allowedTools`. Reads plus the three steering verbs only. Bash patterns
#: cannot narrow `mailbox send` to the overseer/robert-claude-* agents by name; the
#: system instruction carries that limit instead.
ALLOWED_TOOLS = (
    "Read", "Grep", "Glob",
    "Bash(git log *)", "Bash(git show *)", "Bash(git status *)", "Bash(git diff *)",
    "Bash(uv run agentflow beat-report)", "Bash(uv run agentflow news)",
    "Bash(uv run agentflow nudge *)",
    "Bash(uv run agentflow mailbox send *)",
    "Bash(uv run agentflow followup add *)",
    "mcp__directive-queue__whoami",
    "mcp__directive-queue__get_directive_status",
    "mcp__directive-queue__list_pending_directives",
    "mcp__directive-queue__scan_workspace_directives",
    "mcp__directive-queue__swarm_status",
    "mcp__directive-queue__runs",
    "mcp__directive-queue__decisions",
    "mcp__directive-queue__notes",
    "mcp__directive-queue__doctor",
    "mcp__directive-queue__mailbox_read",
)

#: The standing instruction appended to every Companion turn.
SYSTEM = ("You are the Companion in `agentflow watch`: answer from the live state "
          "below. To change anything, nudge a run (agentflow nudge), mail an agent "
          "(agentflow mailbox send - only an overseer - claude-overseer, devin-overseer or "
          "agy-overseer - or robert-claude-tower or robert-claude-laptop), or record an ask (agentflow followup add); otherwise "
          "suggest the exact verb line for Robert to type - approve, done, requeue, "
          "power and queue moves are his, never yours. For a question needing deeper "
          "judgment, tell him to resend it as `ask+ <question>`. Say plainly when you "
          "don't know.")

#: `ask+ ` at the front of a line escalates that turn to [chat] escalate_model.
ESCALATE = "ask+ "

#: The snapshot's size cap and its feed window (§2.3).
SNAPSHOT_CAP = 2500
FEED_LINES = 10

DEFAULT_MODEL = "haiku"
DEFAULT_ESCALATE_MODEL = "sonnet"


def model_for(chat_cfg: dict | None, text: str) -> tuple[str, str]:
    """(model, question) for one turn: `ask+ ` escalates to [chat] escalate_model,
    anything else takes [chat] model (§2.1)."""
    chat_cfg = chat_cfg or {}
    text = text or ""
    if text.lower().startswith(ESCALATE):
        return (str(chat_cfg.get("escalate_model") or DEFAULT_ESCALATE_MODEL),
                text[len(ESCALATE):].strip())
    return str(chat_cfg.get("model") or DEFAULT_MODEL), text


def _beat(settings) -> str:
    from agentflow_loop import beat_report
    return beat_report.render(settings)


def _collect(settings):
    from agentflow_loop import watch
    return watch.collect(settings)


def _beat_text(fn) -> str:
    try:
        return fn() or "none"
    except Exception as exc:                                            # noqa: BLE001
        return f"unknown ({type(exc).__name__}: {exc})"


def _focus_pack(settings) -> str:
    """The focused family's context pack (hyper-focus spec §2.3): one
    focus_pack.pack_for per family repo, "" when no focus is set. Gated the
    same way the dispatch prompt's pack is (service._focus_pack_for): family
    membership alone until Focus_Levels_Admission's focus_state lands, then
    the `hyper` level check joins it."""
    from agentflow_loop import board as loop_board, focus_pack
    return "\n\n".join(
        pack for pack in (focus_pack.pack_for(repo, settings.workspace)
                          for repo in sorted(loop_board.focus_repos(settings)))
        if pack)


def _state_sections(snap, err: Exception | None) -> list[tuple[str, str]]:
    """runs / needs-you / feed bodies. A failed collect reports the same error in all
    three rather than dropping them - the pane says so, the way the HUD does."""
    if err is not None:
        tag = f"unknown ({type(err).__name__}: {err})"
        return [("runs", tag), ("needs you", tag), ("feed", tag)]
    from agentflow_loop import watch
    live = [r for r in snap.runs if r.state in ("alive", "stale")]
    runs = "\n".join(f"{r.key}  {r.title}  ({r.agent}, {watch._age(r.elapsed_s)})"
                     for r in live) or "none"
    needs = "\n".join(watch.decision_label(d) for d in snap.decisions) or "none"
    feed = "\n".join(snap.feed[:FEED_LINES]) or "none"
    return [("runs", runs), ("needs you", needs), ("feed", feed)]


def _pack(sections: list[tuple[str, str]], cap: int) -> str:
    """`== name ==` blocks in order under `cap` chars. Headers always survive: a body's
    room is what is left after reserving the headers still to come."""
    heads = [f"== {name} ==" for name, _ in sections]
    out, used = [], 0
    for i, head in enumerate(heads):
        reserve = sum(len(h) + 1 for h in heads[i + 1:])     # later headers + separators
        sep = 1 if out else 0
        room = cap - used - sep - len(head) - reserve - 1    # -1: the header's own newline
        clipped = (sections[i][1] or "(none)")[: max(0, room)]
        block = f"{head}\n{clipped}" if clipped else head
        out.append(block)
        used += sep + len(block)
    return "\n".join(out)[:cap]


def snapshot(settings, *, brief_text: str = "", collect=None, beat=None,
             pack=None, cap: int = SNAPSHOT_CAP) -> str:
    """The live-state prefix on every Companion prompt (§2.3).

    beat-report, live runs, the Needs-you list and the watch feed's last lines, then
    the shared brief, then the focused family's context pack - every section present
    even when its source errors, the whole capped at `cap` chars.
    """
    try:
        sections = [("beat", _beat_text(beat or (lambda: _beat(settings))))]
        sections += _state_sections((collect or _collect)(settings), None)
    except Exception as exc:                                            # noqa: BLE001
        sections += _state_sections(None, exc)
    sections.append(("brief", brief_text))
    sections.append(("focus pack", _beat_text(pack or (lambda: _focus_pack(settings)))))
    return _pack(sections, cap)


def turn(settings, msg: Message, session_id: str | None, fork: str | None = None, *,
         ask=None, collect=None, beat=None, ledger=None, env=None) -> tuple[str, str | None]:
    """One Companion turn through conversation.ask: configured model, capped snapshot
    prefix, narrow allow-list. serve.answer and the TUI's inline path both use it."""
    from agentflow_chat import conversation
    from agentflow_chat.services import ANSWER_TIMEOUT_S
    from agentflow_loop import brief
    model, question = model_for(getattr(settings, "chat", None), msg.text)
    return (ask or conversation.ask)(
        settings.claude_cli, question, model, settings.workspace, ANSWER_TIMEOUT_S,
        session_id, fork, task=f"converse:{msg.channel}",
        brief=snapshot(settings, brief_text=brief.for_prompt(settings.brief_file),
                       collect=collect, beat=beat),
        allowed_tools=ALLOWED_TOOLS, system=SYSTEM, ledger=ledger, env=env)


def answer(settings, msg: Message, s: Sessions, *, ask=None, collect=None,
           beat=None) -> str:
    """One synchronous Companion turn for the `agentflow watch` command line.

    The TUI has no adapter for a detached answer to land in - there may be no chat
    adapters at all - so the turn runs inline (the command line already submits on a
    worker thread) and its text is the reply. The lock, thread and brief bookkeeping
    are exactly the spawned path's (serve.answer), so the thread persists across watch
    sessions under the same message key.
    """
    from agentflow_loop import accounts, brief, plugins
    s.hold(msg.key)
    try:
        text, new_session = turn(settings, msg, s.get(msg.key), ask=ask,
                                 collect=collect, beat=beat,
                                 ledger=plugins.build(settings.ledger, settings),
                                 env=accounts.child_env(settings))
        s.set(msg.key, new_session)
        brief.append(settings.brief_file, msg.channel, brief.turn_entry(msg.text, text))
        return text
    finally:
        s.release(msg.key)
