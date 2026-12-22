"""The outbound-message contract for everything the loop sends Robert.

Every notify path builds a `Message` - who is speaking, what happened, what it
affects, and what Robert can type back. `render` turns it into the plain
three-line shape every channel shares:

    <sender> — <what happened>
    <the one thing it needs or affects>
    <the exact reply syntax, or "no action needed">

Channels that want markup (Slack `*bold*`) render the same fields their own way
via the adapter `format()` functions in agentflow_chat.adapters.
"""

from __future__ import annotations

from dataclasses import dataclass

NO_ACTION = "no action needed"

CATEGORIES = ("action", "alert", "fyi", "answer")

# The only verbs a button may carry - the decisions digest's own verbs, so a tap
# desugars to exactly what Robert would have typed (`retry:3` -> `retry 3`).
BUTTON_VERBS = ("retry", "drop", "why", "approve")   # approve: a Queued item (approve N)


@dataclass(frozen=True)
class Action:
    """One button on an ACTION message: the verb it performs, the label Robert sees,
    and the decision number it targets. Channels render `verb:target` as the tap
    payload - the same resolution path as the typed reply, so a button IS the reply."""

    verb: str              # retry | drop | why | approve
    label: str             # button text, e.g. "retry 3"
    target: int            # the digest's stable decision number

    def __post_init__(self):
        if self.verb not in BUTTON_VERBS:
            raise ValueError(f"no such button verb: {self.verb!r}")


@dataclass(frozen=True)
class Message:
    """One outbound message. `sender` is who is talking: the install's label
    (`settings.name`) or, when the agent itself speaks, its name ("Claude").
    `affects` and `reply` are optional; a fyi with no reply line renders
    "no action needed" so the message always answers "do I reply?".

    `actions` carries the buttons a channel may render - channels that cannot
    (web, plain text) ignore it; the typed reply line is the fallback forever."""

    sender: str
    category: str          # action | alert | fyi | answer
    what: str              # one plain line: what happened
    affects: str = ""      # the one thing it needs or affects (may be lines)
    reply: str = ""        # the exact reply syntax, or ""
    actions: tuple = ()    # Action tuples a channel may render as buttons


def buttons(msg: Message) -> tuple:
    """The actions a channel may attach as buttons: only an ACTION message keeps a
    promise, so anything else renders buttonless even if a caller set `actions`."""
    return tuple(msg.actions) if msg.category == "action" else ()


def render(msg: Message, *, fmt_sender=str) -> str:
    """The mobile-plain text: sender first, no markup, the reply line last.

    `fmt_sender` wraps the sender for channels with markup - Slack passes
    `lambda s: f"*{s}*"` - while the rest of the message stays plain either way.

    A fyi with nothing to reply ends "no action needed" - every message says
    whether a reply is expected, so a wall of notifications never leaves Robert
    guessing."""
    lines = [f"{fmt_sender(msg.sender)} — {msg.what}"]
    lines += [ln for ln in str(msg.affects).splitlines() if ln.strip()]
    reply = str(msg.reply).strip() or (NO_ACTION if msg.category == "fyi" else "")
    if reply:
        lines.append(reply)
    return "\n".join(lines)


def deliver(notify, msg: Message, *, urgent: bool = False) -> str:
    """Send `msg` through a notify callable at whichever level it speaks.

    New-style notifiers take `message=` and render/format it themselves.
    Legacy ones - lambdas and fakes in tests, `notify(text)` seams - get the
    rendered text. Three tries, oldest signature last, so a caller never has
    to know which kind it was handed."""
    text = render(msg)
    try:
        return notify(text, urgent=urgent, message=msg)
    except TypeError:
        pass
    try:
        return notify(text, urgent=urgent)
    except TypeError:
        return notify(text)


def sender_of(settings) -> str:
    """The install's chat name: settings.name, else "agentflow"."""
    return str(getattr(settings, "name", "") or "").strip() or "agentflow"


def clean_stem(stem: str) -> str:
    """`Chat_Readability_Directive` -> `Chat readability`: filename decorations
    stripped, underscores to spaces, first letter capitalised. The last-resort
    title when a directive has neither a `title` field nor an H1."""
    s = stem.strip()
    for noise in ("_Directive", "directive-", "Auto_", "auto_"):
        s = s.replace(noise, "")
    s = s.replace("_", " ").strip() or stem
    return s[:1].upper() + s[1:].lower()
