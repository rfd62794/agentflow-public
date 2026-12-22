"""Telegram transport for Claude's own bot. It only receives and sends; the core decides.

Ported from Portfolio's trinity/bridge.py (get_updates, messages, allowed) and trinity/notify.py
(send_direct, read_secret). Tobor's bot is NOT this one: OpenClaw owns that bot's update stream,
and a second poller would steal Robert's messages from Tobor.

Buttons: ACTION messages may carry `actions`, rendered as an inline keyboard. A tap arrives
as a `callback_query` update and becomes a synthetic Message whose text is the reply Robert
would have typed - the serve loop routes it through the same `apply_reply` a typed "retry 3"
takes, so a button IS the reply and a stale tap gets the same honest refusal a typo does.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agentflow_chat.message import Message

API_URL = "https://api.telegram.org/bot{token}/{method}"
POLL_TIMEOUT = 50          # long poll; returns early when a message lands
REQUEST_TIMEOUT = 70       # must exceed POLL_TIMEOUT or every idle poll looks like a failure
MAX_CHARS = 3500
TOAST_CHARS = 190          # answerCallbackQuery text caps at 200; leave headroom
# getUpdates asks for exactly these - without the list Telegram delivers every update
# type, and with one anything not named is silently dropped, so both must be present.
ALLOWED_UPDATES = json.dumps(["message", "callback_query"])

# The keyboards sent on outgoing ACTION messages, (chat_id, message_id) -> markup.
# The serve process holds them so a drop's Cancel can put the original row back; a
# restart forgets them, which degrades a stale Cancel to removing the dead confirm.
_KEYBOARDS: dict = {}


def read_secret(path: Path, key: str) -> str | None:
    """KEY=value from a dotenv-style file. The token never lives in agentflow.toml."""
    try:
        for line in Path(os.path.expandvars(str(path))).expanduser().read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == key and value.strip():
                return value.strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def token(cfg: dict) -> str | None:
    env_name = cfg.get("token_env", "")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    if cfg.get("token_file"):
        return read_secret(Path(cfg["token_file"]), cfg.get("token_key") or env_name)
    return None


def _call(tok: str, method: str, params: dict, timeout: int) -> dict | None:
    url = API_URL.format(token=tok, method=method)
    data = urllib.parse.urlencode(params).encode("utf-8")
    try:
        with urllib.request.urlopen(url, data=data, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _desugar(data: str) -> str | None:
    """`retry:3` -> `retry 3`: the button payload as the reply Robert would have typed.
    `drop!:n` (the confirmed second tap) desugars to `drop n`; bare `drop:`/`cancel:` and
    anything unrecognised return None - tap() answers those without routing them."""
    verb, sep, target = str(data or "").partition(":")
    if not sep or not target.isdigit():
        return None
    if verb in ("retry", "why", "approve"):      # approve N: a queued item, via queue_action
        return f"{verb} {target}"
    if verb == "drop!":
        return f"drop {target}"
    return None


def _callback(cb: dict) -> Message | None:
    """A button tap as a synthetic Message: `text` is the desugared reply and `callback`
    carries what the ack and the in-place edits need (query id, tapped message id+text)."""
    data = cb.get("data") or ""
    source = cb.get("message") or {}
    chat = (source.get("chat") or {}).get("id")
    if not data or chat is None or not cb.get("id"):
        return None
    user = (cb.get("from") or {}).get("id", chat)
    meta = {"id": cb["id"], "message_id": source.get("message_id"),
            "data": data, "text": source.get("text") or ""}
    return Message("telegram", str(chat), str(user), _desugar(data) or data, callback=meta)


def messages(payload) -> list[tuple[int, Message]]:
    """(update_id, Message) for real incoming text messages and button taps. Edits and
    non-text are skipped: an edited message would re-run a command Robert already ran."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return []
    out = []
    for update in payload.get("result") or []:
        if not isinstance(update, dict):
            continue
        message = update.get("message")
        if isinstance(message, dict):
            text = message.get("text")
            chat = (message.get("chat") or {}).get("id")
            user = (message.get("from") or {}).get("id", chat)
            if not text or chat is None:
                continue
            out.append((update["update_id"], Message("telegram", str(chat), str(user), text)))
            continue
        cb = update.get("callback_query")
        if isinstance(cb, dict):
            msg = _callback(cb)
            if msg is not None:
                out.append((update["update_id"], msg))
    return out


def allowed(cfg: dict, msg: Message) -> bool:
    """Only Robert's chat. The bot's username is public, so every other chat is dropped."""
    return str(msg.chat_id) == str(cfg.get("owner_chat_id", ""))


def format(message) -> str:
    """The loop's contract message as Telegram text: plain mobile lines, sender first.
    `send` still applies the MAX_CHARS truncation to whatever this returns."""
    from agentflow_loop.messages import render
    return render(message)


def keyboard(actions) -> dict:
    """An InlineKeyboardMarkup: one row per decision item, its verbs side by side, the
    callback_data `verb:n` under Telegram's 64-byte payload cap by design (`n` is the
    digest's stable decision number - three digits at most)."""
    rows = {}
    for a in actions:
        rows.setdefault(a.target, []).append(
            {"text": a.label, "callback_data": f"{a.verb}:{a.target}"})
    return {"inline_keyboard": list(rows.values())}


def _confirm_markup(n) -> dict:
    """The second tap of a two-tap drop: the keyboard becomes Confirm + Cancel and
    nothing else fires from a single press of a terminal verb."""
    return {"inline_keyboard": [[
        {"text": f"Confirm drop {n}", "callback_data": f"drop!:{n}"},
        {"text": "Cancel", "callback_data": f"cancel:{n}"}]]}


def _ack(call, tok: str, callback_id, text: str) -> None:
    """answerCallbackQuery - the toast Robert sees on tap."""
    call(tok, "answerCallbackQuery",
         {"callback_query_id": callback_id, "text": str(text)[:TOAST_CHARS]}, 10)


def _edit_markup(call, tok: str, chat_id, message_id, markup: dict) -> None:
    """editMessageReplyMarkup - swap or remove a message's keyboard in place."""
    if message_id is None:
        return
    call(tok, "editMessageReplyMarkup",
         {"chat_id": chat_id, "message_id": message_id,
          "reply_markup": json.dumps(markup)}, 10)


def _edit_text(call, tok: str, chat_id, message_id, original: str, outcome: str) -> None:
    """editMessageText - append the outcome line to the message the button lived on."""
    if message_id is None:
        return
    text = f"{original}\n{outcome}".strip()
    text = text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"
    call(tok, "editMessageText",
         {"chat_id": chat_id, "message_id": message_id, "text": text}, 10)


# The outcome lines apply_reply produces when the transition really ran. Anything
# else ("no such item", "in Review", a queue refusal, an error) marks the edit `✗` -
# the same honesty on the message that the toast already showed.
_SUCCEEDED = ("running again", "dropped", "asking claude")


def _marked(outcome: str) -> str:
    ok = any(word in outcome.lower() for word in _SUCCEEDED)
    return f"{'✓' if ok else '✗'} {outcome}"


def tap(cfg: dict, msg: Message, route, *, call=None) -> str | None:
    """Handle one button tap. `route` runs the desugared text through the router exactly
    like a typed reply; apply_reply re-checks live state, so a stale tap answers with the
    refusal line, not an error. Order: the reply resolves (the work), then the ack toasts
    the outcome line, then the keyboard comes off and the outcome is appended in place -
    a tapped button can never be double-fired."""
    tok = token(cfg)
    cb = msg.callback or {}
    if not tok or not cb.get("id"):
        return None
    call = call or _call
    data = str(cb.get("data") or "")
    verb, _, n = data.partition(":")
    key = (str(msg.chat_id), cb.get("message_id"))
    if verb == "drop" and n.isdigit():
        # First tap of the terminal verb: never act, re-render as Confirm + Cancel.
        _ack(call, tok, cb["id"], f"drop {n}? Confirm drop makes it final")
        _edit_markup(call, tok, msg.chat_id, cb.get("message_id"), _confirm_markup(n))
        return f"drop {n}: asked to confirm"
    if verb == "cancel":
        _ack(call, tok, cb["id"], "cancelled")
        _edit_markup(call, tok, msg.chat_id, cb.get("message_id"),
                     _KEYBOARDS.pop(key, {"inline_keyboard": []}))
        return "cancelled"
    if _desugar(data) is None:
        # A payload this build does not know (or a button from a message no longer
        # tracked): say so and take the dead keyboard off.
        _ack(call, tok, cb["id"], f"unknown button: {data[:40]}")
        _edit_markup(call, tok, msg.chat_id, cb.get("message_id"), {"inline_keyboard": []})
        _KEYBOARDS.pop(key, None)
        return None
    outcome = route()
    _ack(call, tok, cb["id"], outcome)
    _edit_markup(call, tok, msg.chat_id, cb.get("message_id"), {"inline_keyboard": []})
    _edit_text(call, tok, msg.chat_id, cb.get("message_id"),
               str(cb.get("text") or ""), _marked(outcome))
    _KEYBOARDS.pop(key, None)
    return outcome


def poll(cfg: dict, offset: int, *, call=_call, timeout: int = POLL_TIMEOUT) -> tuple[list[Message], int] | None:
    """One long poll. Returns (messages, next offset), or None on a transport failure."""
    tok = token(cfg)
    if not tok:
        return None
    payload = call(tok, "getUpdates",
                   {"offset": offset, "timeout": timeout, "allowed_updates": ALLOWED_UPDATES},
                   timeout + 20)
    if payload is None:
        return None
    got = messages(payload)
    # Advance past every update seen, not just parsed ones - an update we cannot
    # turn into a Message (an edited message, a tap with no chat) must not be
    # re-polled forever.
    seen = [u.get("update_id") for u in payload.get("result") or [] if isinstance(u, dict)]
    next_offset = max([offset] + [uid + 1 for uid in seen if isinstance(uid, int)])
    return [m for _, m in got], next_offset


def send(cfg: dict, chat_id: str, text: str, thread: str | None = None, *,
         who: str | None = None, actions=None, call=_call) -> bool:
    # `who` is accepted for the shared adapter signature; Telegram stays single-voice.
    tok = token(cfg)
    if not tok:
        return False
    text = text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"
    params = {"chat_id": chat_id, "text": text}
    markup = keyboard(actions) if actions else None
    if markup:
        params["reply_markup"] = json.dumps(markup)
    result = call(tok, "sendMessage", params, 30)
    if not (result and result.get("ok")):
        return False
    if markup:
        # Remember the keyboard under the message id Telegram assigned, so a later
        # Cancel can restore exactly these buttons.
        message_id = (result.get("result") or {}).get("message_id")
        if message_id is not None:
            _KEYBOARDS[(str(chat_id), message_id)] = markup
    return True
