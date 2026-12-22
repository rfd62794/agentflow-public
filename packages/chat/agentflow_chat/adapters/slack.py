"""Slack transport for the install's own bot. It only receives and sends; the core decides.

Same shape as `adapters/telegram.py`: `conversations.history` stands in for `getUpdates`
(Slack has no long poll, so the adapter paces itself instead of blocking), and replies go
back with `chat.postMessage`, into the message's thread when the incoming message carried a
`thread_ts`. Posts via Slack's Web API over the standard library - `requests` is not a dependency anywhere in this workspace. The token
comes from the environment (or a dotenv file), never from agentflow.toml.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from websockets.exceptions import ConnectionClosed

from agentflow_chat.message import Message

API_URL = "https://slack.com/api/{method}"
POLL_INTERVAL = 5            # seconds between history fetches; paces the serve loop like getUpdates does
REQUEST_TIMEOUT = 30
HISTORY_LIMIT = 200
MAX_CHARS = 3500
_SOCKET_CONNECTIONS: dict[str, object] = {}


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


def app_token(cfg: dict) -> str | None:
    env_name = cfg.get("app_token_env", "")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    if cfg.get("token_file"):
        return read_secret(Path(cfg["token_file"]), cfg.get("app_token_key") or env_name)
    return None


def _call(tok: str, method: str, params: dict, timeout: int) -> dict | None:
    body = json.dumps(params).encode("utf-8")
    request = urllib.request.Request(
        API_URL.format(method=method), data=body, method="POST",
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def messages(cfg: dict, payload) -> list[tuple[str, Message]]:
    """(ts, Message) for real user text messages, oldest first. Bot posts, edits and channel
    events are skipped: the bot must never answer its own replies."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return []
    out = []
    for item in payload.get("messages") or []:
        if not isinstance(item, dict) or item.get("type") != "message" or item.get("bot_id"):
            continue
        if item.get("subtype") not in (None, "thread_broadcast"):
            continue
        text, user, ts = item.get("text"), item.get("user"), item.get("ts")
        if not text or not user or not ts:
            continue
        out.append((ts, Message("slack", str(cfg.get("channel_id", "")), str(user), text,
                                thread=item.get("thread_ts"))))
    return list(reversed(out))          # conversations.history comes back newest-first


def _desugar(data: str) -> str | None:
    verb, sep, target = str(data or "").partition(":")
    if not sep or not target.isdigit():
        return None
    if verb in ("retry", "why", "approve"):
        return f"{verb} {target}"
    if verb == "drop!":
        return f"drop {target}"
    return None


def interaction(frame: dict) -> Message | None:
    if frame.get("type") != "events_api" and frame.get("type") != "interactive":
        return None
    payload = frame.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, dict) or payload.get("type") != "block_actions":
        return None
    action = next(iter(payload.get("actions") or []), {})
    data = action.get("value") or ""
    channel = (payload.get("channel") or {}).get("id")
    user = (payload.get("user") or {}).get("id")
    message = payload.get("message") or {}
    if not data or not channel or not user:
        return None
    meta = {"id": frame.get("envelope_id"), "data": data, "message_ts": message.get("ts"),
            "text": message.get("text") or "", "channel": channel, "user": user}
    return Message("slack", str(channel), str(user), _desugar(data) or data, callback=meta)


def receive(cfg: dict, *, call=_call, connect=None) -> list[Message]:
    app = app_token(cfg)
    if not app:
        return []
    ws = _SOCKET_CONNECTIONS.get(app)
    if ws is None:
        opened = call(app, "apps.connections.open", {}, REQUEST_TIMEOUT)
        url = opened.get("url") if opened and opened.get("ok") else None
        if not url:
            return []
        if connect is None:
            from websockets.sync.client import connect as websocket_connect
            connect = websocket_connect
        ws = connect(url)
        _SOCKET_CONNECTIONS[app] = ws
    try:
        raw = ws.recv(timeout=0.01)
        frame = json.loads(raw)
    except TimeoutError:
        return []
    except (ConnectionClosed, OSError, ValueError):
        _SOCKET_CONNECTIONS.pop(app, None)
        return []
    envelope_id = frame.get("envelope_id")
    if envelope_id:
        ws.send(json.dumps({"envelope_id": envelope_id}))
    msg = interaction(frame)
    return [msg] if msg is not None else []


def allowed(cfg: dict, msg: Message) -> bool:
    """Only the owner, and only inside the configured channel."""
    return (str(msg.chat_id) == str(cfg.get("channel_id", ""))
            and str(msg.user) == str(cfg.get("owner_user_id", "")))


def format(message) -> str:
    """The loop's contract message in Slack markup: `*sender*` leads, the rest is
    the same plain three-line shape every channel shares."""
    from agentflow_loop.messages import render
    return render(message, fmt_sender=lambda s: f"*{s}*")


def poll(cfg: dict, offset, *, call=_call, timeout: int = REQUEST_TIMEOUT,
         socket_receive=receive) -> tuple[list[Message], str | int] | None:
    """One conversations.history page. Returns (messages, next ts), or None on a transport
    failure. `oldest` is exclusive on Slack's side (inclusive defaults false), and the
    `ts > offset` check here keeps it that way even if the boundary message ever comes back."""
    tok = token(cfg)
    if not tok:
        return None
    time.sleep(POLL_INTERVAL)      # no long poll to block on; this is the serve loop's cadence
    params = {"channel": cfg.get("channel_id"), "limit": HISTORY_LIMIT}
    if offset:
        params["oldest"] = str(offset)
    payload = call(tok, "conversations.history", params, timeout)
    if payload is None:
        return None
    cutoff = float(offset or 0)
    got = [(ts, m) for ts, m in messages(cfg, payload) if float(ts) > cutoff]
    next_offset = max((ts for ts, _ in got), key=float) if got else offset
    return [m for _, m in got] + socket_receive(cfg, call=call), next_offset


def blocks(actions) -> list[dict]:
    return [{"type": "actions", "elements": [
        {"type": "button", "text": {"type": "plain_text", "text": action.label},
         "action_id": f"agentflow_{action.verb}_{action.target}",
         "value": f"{action.verb}:{action.target}"}
        for action in actions]}]


def _marked(outcome: str) -> str:
    succeeded = ("running again", "dropped", "asking claude")
    return f"{'✓' if any(word in outcome.lower() for word in succeeded) else '✗'} {outcome}"


def tap(cfg: dict, msg: Message, route, *, call=None) -> str | None:
    tok = token(cfg)
    cb = msg.callback or {}
    if not tok or not cb.get("message_ts"):
        return None
    call = call or _call
    data = str(cb.get("data") or "")
    verb, _, target = data.partition(":")
    params = {"channel": msg.chat_id, "ts": cb["message_ts"], "text": cb.get("text") or ""}
    if verb == "drop" and target.isdigit():
        params["blocks"] = [{"type": "actions", "elements": [{
            "type": "button", "text": {"type": "plain_text", "text": f"Confirm drop {target}"},
            "action_id": f"agentflow_drop!_{target}", "value": f"drop!:{target}"}]}]
        call(tok, "chat.update", params, REQUEST_TIMEOUT)
        return f"drop {target}: asked to confirm"
    if _desugar(data) is None:
        params["blocks"] = []
        call(tok, "chat.update", params, REQUEST_TIMEOUT)
        return None
    outcome = route()
    params["text"] = f"{params['text']}\n{_marked(outcome)}".strip()
    params["blocks"] = []
    call(tok, "chat.update", params, REQUEST_TIMEOUT)
    return outcome


def send(cfg: dict, chat_id: str, text: str, thread: str | None = None, *,
         who: str | None = None, actions=None, call=_call) -> bool:
    tok = token(cfg)
    if not tok:
        return False
    # One bot identity is fine; the responder's name rides inside the text instead.
    if who:
        text = f"**{who}** — {text}"
    text = text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"
    params = {"channel": chat_id, "text": text}
    if thread:
        params["thread_ts"] = thread
    if actions:
        params["blocks"] = blocks(actions)
    result = call(tok, "chat.postMessage", params, REQUEST_TIMEOUT)
    return bool(result and result.get("ok"))
