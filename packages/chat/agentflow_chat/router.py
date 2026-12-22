"""One router for every channel: classify a message by pattern, then dispatch.

Nothing here reasons. A message is matched against a handful of regexes and otherwise
handed to `services.ask` verbatim; the queue vocabulary ("retry 2") is parsed by the
queue's own parser rather than a copy of it, and the board's ("yes P2") by the board's.
"""

from __future__ import annotations

import re
from typing import Protocol

from agentflow_board.proposals import parse as parse_board
from agentflow_loop import decisions as dec

from agentflow_chat.message import Message, Reply

# `claude: <text>` names the responder explicitly - identical to bare text. Other agent
# names are never stripped: agents do not address each other in-channel, so "tobor: hi"
# stays an ordinary question.
_ADDRESSED_RE = re.compile(r"^claude\s*:\s*", re.IGNORECASE)
# `@tower <command>` / `@laptop <command>` addresses a peer install's router over
# the tailnet fast path (collective-fastpath spec). classify only pattern-matches
# the prefix; services.relay decides whether the name is a configured peer, so an
# unknown one gets a refusal naming the peers instead of a silent ask. A bare
# `@name` with no command stays an ordinary message.
_RELAY_RE = re.compile(r"^@(?P<install>[A-Za-z][A-Za-z0-9_-]*)\s+(?P<command>\S.*)$", re.DOTALL)
_STATUS_RE = re.compile(r"^/?status$", re.IGNORECASE)
_HELP_RE = re.compile(r"^(?:/help|help|\?)$", re.IGNORECASE)
# Slash-only: "new" alone could be part of a sentence, and silently discarding the
# thread would be the worst possible misread of an ordinary message.
_NEW_RE = re.compile(r"^/(?:new|reset)$", re.IGNORECASE)
# /sync forks the live CLI conversation into this thread. Slash-only and opt-in: the
# parent transcript can be megabytes and every turn re-sends it.
_SYNC_RE = re.compile(r"^/sync$", re.IGNORECASE)
# /brief prints the shared session context - the file every channel and the CLI both
# append to. Slash-only for the same reason /new is: "brief me on the swarm" is an
# ordinary question, and answering it with a file dump would be a misread.
_BRIEF_RE = re.compile(r"^/brief$", re.IGNORECASE)
_BUDGET_RE = re.compile(r"^/?budget$", re.IGNORECASE)
# `power`, `power low`, `power low for 90m`: the install's power mode. Bare reports;
# a mode sets it. The rest of the line stays opaque to the router - services parses it.
_POWER_RE = re.compile(r"^/?power(?:\s+(?P<args>\S.*))?$", re.IGNORECASE)
_FOCUS_RE = re.compile(r"^/focus(?:\s+(?P<name>\S.*))?$", re.IGNORECASE)
_DEVIN_RE = re.compile(r"^(?:devin\s*:|/devin\b)\s*(?P<task>\S.*)$", re.IGNORECASE | re.DOTALL)
# `approve roadmap <repo>` is deterministic (a file write plus a commit), so it never
# reaches the model - same reason "retry 2" is parsed, not asked about.
_APPROVE_ROADMAP_RE = re.compile(r"^/?approve\s+roadmap\s+(?P<repo>\S+)\s*$", re.IGNORECASE)
# `approve <repo> <file.md>` approves + dispatches a Queued directive as the channel's
# actor. Deterministic for the same reason, and the .md suffix keeps it from ever
# eating "approve roadmap <repo>". The queue's own rules decide if that actor may
# approve - a refusal is reported, never bypassed.
_APPROVE_RE = re.compile(
    r"^/?approve\s+(?!roadmap\b)(?P<repo>\S+)\s+(?P<file>\S+\.md)\s*$", re.IGNORECASE)
# The rest of the queue's lifecycle verbs, same shape. These exist so Robert can
# drive the queue from chat while the model is down - none of them need one.
_QUEUE_RE = re.compile(r"^/?queue(?:\s+(?P<repo>\S+))?\s*$", re.IGNORECASE)
_REQUEUE_RE = re.compile(r"^/?requeue\s+(?P<repo>\S+)\s+(?P<file>\S+\.md)\s*$", re.IGNORECASE)
_DISPATCH_RE = re.compile(r"^/?dispatch\s+(?P<repo>\S+)\s+(?P<file>\S+\.md)\s*$", re.IGNORECASE)
_DONE_RE = re.compile(r"^/?done\s+(?P<repo>\S+)\s+(?P<file>\S+\.md)\s*$", re.IGNORECASE)
# `kill <repo> <file.md>` aims the smart-kill at one recorded run - the /runs
# Kill button's verb. Not a queue move: agentflow_loop.kill's evidence tiers
# decide, and their refusal is the reply.
_KILL_RE = re.compile(r"^/?kill\s+(?P<repo>\S+)\s+(?P<file>\S+\.md)\s*$", re.IGNORECASE)
# `direction <repo>` asks the repo's next questionnaire question and
# `direction <repo> = <answer>` records it - a deterministic file write through
# agentflow_board.direction under the channel's actor, never a model call. The
# writer itself refuses an actor the queue does not know as human.
_DIRECTION_RE = re.compile(
    r"^/?direction\s+(?P<repo>[^\s=]+?)(?:\s*=\s*(?P<answer>\S.*))?\s*$", re.IGNORECASE)
# Fallback after the explicit verbs above: `approve|done|requeue <file.md>` with a
# lone filename - resolved by scanning the workspace, never guessed. The .md anchor
# keeps prose like "done for today" on the ask path, same as the verbs without args.
_QUEUE_ACTION_RE = re.compile(r"^/?(?P<verb>approve|done|requeue)\s+(?P<args>\S+\.md|\d{1,3})\s*$",
                              re.IGNORECASE)   # a file, or a decisions number (approve 3)

HELP = (
    "This chat is your AgentFlow.\n"
    "  status                     what is stuck and what is waiting on your merge\n"
    "  retry 2 / drop 3 / ? 1     answer the queue's decisions\n"
    "  approve/done/requeue <repo> <file>   move a queued directive\n"
    "  yes P2 / no P2 / tier P2 parked   answer the board's proposals\n"
    "  /focus <project> [level hard|hyper] [for 90m]   the project the agents serve first\n"
    "  budget                     what each agent has left, and when it comes back\n"
    "  power [mode]               this install's power mode (full|normal|low|paused)\n"
    "  devin: <repo>: <task>      queue and dispatch a small coding task\n"
    "  queue                      directives waiting on you (queued / review / blocked)\n"
    "  approve <repo> <file.md>   approve + dispatch a queued directive\n"
    "  requeue|dispatch|done <repo> <file.md>   the rest of the queue verbs\n"
    "  kill <repo> <file.md>      end a stale run - the smart-kill decides, never a guess\n"
    "  approve roadmap <repo>     stamp a repo's roadmap approved\n"
    "  direction <repo> [= answer]  the repo's six direction questions, one at a time\n"
    "  @<install> <command>       run it on a peer install over the fast path\n"
    "  anything else              a question for me; the answer comes back here\n"
    "  /new                       forget this conversation and start clean\n"
    "  /sync                      pick up the live CLI conversation (costly)\n"
    "  /brief                     the shared context every channel and the CLI write to\n"
    "This thread remembers: follow-ups like \"so should I merge it?\" work."
)


class Services(Protocol):
    """What an install wires up so the router can answer. The router never sees how."""

    def status(self) -> str: ...
    def brief(self) -> str: ...
    def new_thread(self, key: str) -> None: ...
    def sync_thread(self, key: str) -> str: ...
    def devin(self, task: str, msg: Message) -> str: ...
    def approve_roadmap(self, repo: str) -> str: ...
    def direction(self, repo: str, answer: str | None) -> str: ...
    def approve_directive(self, repo: str, file: str) -> str: ...
    def queue_list(self, repo: str | None) -> str: ...
    def queue_move(self, verb: str, repo: str, file: str) -> str: ...
    def kill_run(self, repo: str, file: str) -> str: ...
    def queue_reply(self, text: str, msg: Message) -> str: ...
    def queue_action(self, text: str, msg: Message) -> str: ...
    def board_reply(self, text: str, msg: Message) -> str: ...
    def focus(self, args: str | None) -> str: ...
    def budget(self) -> str: ...
    def power(self, mode: str | None = None, for_: str | None = None) -> str: ...
    def power_gate(self, kind: str) -> str | None: ...
    def relay(self, install: str, command: str, msg: Message) -> str: ...
    def ask(self, msg: Message) -> str: ...


def classify(text: str) -> tuple[str, str]:
    """What a message is, decided by pattern and never by a model.

    Order matters. The board's and the queue's own parsers are consulted before
    anything reaches the model, because "yes P2" and "retry 2" have deterministic
    meanings and sending them to an LLM would be a downgrade.
    """
    text = (text or "").strip()
    text = _ADDRESSED_RE.sub("", text, count=1)
    relay = _RELAY_RE.match(text)
    if relay:
        return "relay", f"{relay.group('install')} {relay.group('command').strip()}"
    if _STATUS_RE.match(text):
        return "status", ""
    if _HELP_RE.match(text):
        return "help", ""
    if _NEW_RE.match(text):
        return "new", ""
    if _SYNC_RE.match(text):
        return "sync", ""
    if _BRIEF_RE.match(text):
        return "brief", ""
    if _BUDGET_RE.match(text):
        return "budget", ""
    power = _POWER_RE.match(text)
    if power:
        return "power", (power.group("args") or "").strip()
    focus = _FOCUS_RE.match(text)
    if focus:
        return "focus", (focus.group("name") or "").strip()
    devin = _DEVIN_RE.match(text)
    if devin:
        return "devin", devin.group("task").strip()
    direction = _DIRECTION_RE.match(text)
    if direction:
        repo, answer = direction.group("repo"), direction.group("answer")
        return "direction", repo if answer is None else f"{repo}={answer}"
    approve_rm = _APPROVE_ROADMAP_RE.match(text)
    if approve_rm:
        return "roadmap", approve_rm.group("repo")
    approve = _APPROVE_RE.match(text)
    if approve:
        return "approve", f"{approve.group('repo')} {approve.group('file')}"
    queue = _QUEUE_RE.match(text)
    if queue:
        return "queue", (queue.group("repo") or "").strip()
    for kind, pattern in (("requeue", _REQUEUE_RE), ("dispatch", _DISPATCH_RE),
                          ("done", _DONE_RE), ("kill", _KILL_RE)):
        move = pattern.match(text)
        if move:
            return kind, f"{move.group('repo')} {move.group('file')}"
    action = _QUEUE_ACTION_RE.match(text)
    if action:
        return "queue_action", f"{action.group('verb').lower()} {action.group('args').strip()}"
    if parse_board(text) is not None:
        return "board", text
    if dec.parse_reply(text) is not None:
        return "reply", text
    return "ask", text


def _power_args(payload: str) -> tuple[str | None, str | None]:
    """`low for 90m` -> ("low", "90m"); "" -> (None, None); a bare "low 90m" is taken kindly."""
    mode, _, rest = (payload or "").partition(" ")
    rest = rest.strip()
    if rest.lower().startswith("for "):
        rest = rest[4:].strip()
    return mode or None, rest or None


def handle(msg: Message, services: Services) -> Reply:
    """The reply to send now. An answer from `ask` may arrive later, in the same chat."""
    kind, payload = classify(msg.text)
    # A dimmed install refuses verbs its power mode blocks: `paused` answers
    # everything but status/power/help with the paused line, `low` refuses the
    # verbs that would create or advance work. A services without a power gate
    # behaves like an install on `normal`.
    gate = getattr(services, "power_gate", None)
    if gate is not None:
        refused = gate(kind)
        if refused is not None:
            return Reply(refused)
    if kind == "help":
        return Reply(HELP)
    if kind == "new":
        services.new_thread(msg.key)
        return Reply("Fresh thread - I have forgotten the conversation above.")
    if kind == "sync":
        return Reply(services.sync_thread(msg.key))
    if kind == "brief":
        # An empty brief is answered in words: a blank reply from a bot reads as a fault.
        return Reply(services.brief() or "The shared brief is empty - nothing recorded yet.")
    if kind == "budget":
        return Reply(services.budget())
    if kind == "power":
        mode, for_ = _power_args(payload)
        return Reply(services.power(mode, for_))
    if kind == "status":
        return Reply(services.status() or "nothing waiting on you")
    if kind == "focus":
        return Reply(services.focus(payload or None))
    if kind == "devin":
        return Reply(services.devin(payload, msg), who="devin")
    if kind == "roadmap":
        return Reply(services.approve_roadmap(payload))
    if kind == "direction":
        repo, found, answer = payload.partition("=")
        return Reply(services.direction(repo, answer if found else None))
    if kind == "approve":
        repo, _, file = payload.partition(" ")
        return Reply(services.approve_directive(repo, file))
    if kind == "queue":
        return Reply(services.queue_list(payload or None))
    if kind in ("requeue", "dispatch", "done"):
        repo, _, file = payload.partition(" ")
        return Reply(services.queue_move(kind, repo, file))
    if kind == "kill":
        repo, _, file = payload.partition(" ")
        return Reply(services.kill_run(repo, file))
    if kind == "queue_action":
        return Reply(services.queue_action(payload, msg))
    if kind == "board":
        return Reply(services.board_reply(payload, msg))
    if kind == "reply":
        return Reply(services.queue_reply(payload, msg))
    if kind == "relay":
        install, _, command = payload.partition(" ")
        return Reply(services.relay(install, command, msg))
    # payload is the classified text - a `claude:` address is already stripped from it,
    # so the model sees exactly what a bare message would have carried.
    return Reply(services.ask(Message(msg.channel, msg.chat_id, msg.user, payload, msg.thread)),
                 who="claude")
