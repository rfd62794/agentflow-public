"""The TUI's command line as a chat adapter (TUI phase B, decisions B1-B3).

docs/superpowers/specs/2026-09-24-tui-command-point-phase-b.md. A line typed at the bottom of
`agentflow watch` is a chat message: `Message(channel="tui", user=<human actor>)` through
`agentflow_chat.router.handle` with the install's own services - so `approve 3`, `done 2`,
`status`, `power low --for 2h`, `@tower-b status` mean exactly what they mean on Telegram,
with the same refusals. The TUI never touches the queue store itself (B1) and adds no
authority: the actor is the install's human, as every other surface on the install writes (B2).

B3 - free text never spends a run by accident: a line the router would send to `ask` (a model
call) is held with a warning; pressing enter on the same line again, or prefixing it with
`ask `, sends it. `ask+ ` is the same door one step up: the marker rides through to the
Companion, which answers that turn with [chat] escalate_model instead of [chat] model
(Companion_Watch_Directive §2.1).

Pure and screen-free: `CommandLine.submit(line)` returns what to show; the app only renders it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

HOLD_TEXT = ("that asks haiku (~1¢) - press enter again to send it, "
             "or prefix it with `ask `")
HISTORY = 200

# `@devin ...` / `@opus ...` in watch's command line go to the hidden workers'
# mailboxes - the driver wakes on mail to devin-<install>-overseer, the
# controller beat on mail to robert-claude-<install>. The chat router only
# knows install relays, so these are intercepted before it.
_WORKER_RE = re.compile(r"^@(devin|opus)\s+(.+)$", re.S)


def _worker_mail(settings, sender: str, target: str, text: str) -> str:
    """Send `text` to the hidden worker's mailbox; the reply line says where it went."""
    from directive_queue_mcp import config as dq_config
    from directive_queue_mcp import mailbox_client

    name = (dq_config.human_actor("devin") + "-overseer" if target == "devin"
            else dq_config.human_actor("robert-claude"))
    env = {"AGENTFLOW_CONFIG": str(getattr(settings, "source", "")), "AGENTFLOW_AGENT": sender}
    mb = mailbox_client.settings(env, block=mailbox_client.config_block(env))
    if mb.problems:
        return f"@{target}: the mailbox is not configured ({'; '.join(mb.problems)})"
    try:
        mid = mailbox_client.send(mb.hubs, mailbox_client.token(mb.token_file),
                                  sender, name, text)
    except mailbox_client.MailboxError as exc:
        return f"@{target}: mail failed ({exc})"
    return f"mailed to {name} (#{mid})"


def hold_text(settings) -> str:
    """B3's warning, naming the configured Companion model and a rough cost (§2.4)."""
    chat = getattr(settings, "chat", None) or {}
    model = str(chat.get("model") or "haiku")
    cost = "~1¢" if "haiku" in model else "~10¢"
    return (f"that asks {model} ({cost}) - press enter again to send it, "
            "or prefix it with `ask `")


@dataclass(frozen=True)
class Outcome:
    line: str                 # what was typed
    sent: bool                # did it reach the router
    reply: str                # the router's reply, or the hold/usage text
    kind: str = ""            # the router's classification


@dataclass
class CommandLine:
    handle: object            # (text) -> reply text; the router behind the install's services
    classify: object          # (text) -> (kind, payload)
    hold_text: str = HOLD_TEXT
    history: list[str] = field(default_factory=list)
    _held: str | None = None

    def submit(self, line: str) -> Outcome:
        text = (line or "").strip()
        if not text:
            return Outcome("", False, "")
        self._remember(text)
        lower = text.lower()
        explicit = lower.startswith("ask ")
        escalated = lower.startswith("ask+ ")
        kind, _ = self.classify(
            text[4:] if explicit else text[5:] if escalated else text)
        if kind == "ask" and not (explicit or escalated) and self._held != text:
            self._held = text
            return Outcome(text, False, self.hold_text, kind)
        self._held = None
        # `ask ` strips its prefix; `ask+ ` keeps it - the marker is what tells the
        # Companion turn to use the escalate model.
        body = text[4:].strip() if explicit else text
        try:
            reply = self.handle(body)
        except Exception as exc:                                         # noqa: BLE001
            reply = f"error: {exc}"
        return Outcome(text, True, reply or "(no reply)", kind)

    def _remember(self, text: str) -> None:
        if not self.history or self.history[-1] != text:
            self.history.append(text)
            del self.history[:-HISTORY]

    def recall(self, index_from_end: int) -> str:
        """History for up/down: 1 = the last line typed; out of range = ''."""
        if 1 <= index_from_end <= len(self.history):
            return self.history[-index_from_end]
        return ""


def actor_for(settings) -> str:
    """The install's human actor (B2): robert-claude-<install short>, the same name the
    queue, chat and mailbox write on this install."""
    from directive_queue_mcp import config as qconfig
    return qconfig.human_actor("robert-claude")


def for_install(settings, services=None) -> CommandLine:
    """The command line wired to the real router and this install's services (lazily: the
    TUI still opens on an install without agentflow_chat, and says so on first use)."""
    actor = actor_for(settings)

    def classify(text: str):
        try:
            from agentflow_chat import router
            return router.classify(text)
        except ImportError:
            return "unavailable", ""

    def handle(text: str) -> str:
        worker = _WORKER_RE.match(text.strip())
        if worker:
            return _worker_mail(settings, actor, worker.group(1).lower(), worker.group(2))
        try:
            from agentflow_chat import router
            from agentflow_chat.message import Message
            from agentflow_chat.serve import AgentFlowServices
        except ImportError:
            return "the chat router is not installed here (agentflow_chat) - nothing sent"
        svc = services or AgentFlowServices(settings, actor=actor)
        return router.handle(Message("tui", actor, actor, text), svc).text

    return CommandLine(handle=handle, classify=classify, hold_text=hold_text(settings))
