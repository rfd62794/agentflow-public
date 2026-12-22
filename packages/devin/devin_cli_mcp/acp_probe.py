"""Ask `devin acp` what it reports about spend and limits.

AgentFlow cannot see Devin limits today: `devin -p` runs are fire-and-forget and
a sweep of ~5000 logs never produced a genuine quota error. `devin acp` is the
structured channel (JSON-RPC 2.0 over stdio, one object per line) and the binary
carries `cognition.ai/*` extension keys — `acuUsed`, `maxAcuLimit`,
`billingInformation`, `turn_stats`. Whether those are callable methods or
`_meta` keys on responses is unknown; this probe finds out.

It starts `devin acp --agent-type summarizer` in a throwaway directory, runs
`initialize`, `session/new`, then tries each extension name as a request (with
and without the `_` prefix that marks experimental methods), and optionally one
cheap `session/prompt`. Every line the agent emits — responses and
notifications — lands in a timestamped transcript, and `findings` summarizes
which extension keys actually appeared.

The controller runs this against the real binary; the tests run it against a
fake ACP server. Never `--cloud`, never `authenticate`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

from devin_cli_mcp.env import clean_env

_CREATE_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_EXTENSION_METHODS = (
    "cognition.ai/billingInformation",
    "cognition.ai/acuUsed",
    "cognition.ai/acu",
    "cognition.ai/limit",
)

# Keys worth reporting wherever they appear in the transcript — in results, in
# `_meta` blobs, in notifications. Case-insensitive substring match.
_FINDING_SUBSTRINGS = ("cognition.ai/", "usage", "acu", "limit", "credit", "billing", "cost")

_METHOD_NOT_FOUND = -32601


def _sensitive(key: str, value: object) -> bool:
    """Credential-shaped values are replaced before the transcript is stored.

    A long string under a key containing `token` (but not `tokens`/`Tokens`
    counts like `inputTokens`), `secret`, `key` or `auth` is almost certainly a
    credential; the probe has no business keeping it.
    """
    if not isinstance(value, str) or len(value) <= 20:
        return False
    low = key.lower()
    if "token" in low and "tokens" not in low:
        return True
    return any(s in low for s in ("secret", "key", "auth"))


def _redact(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: ("<redacted>" if _sensitive(k, v) else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def _walk_keys(obj: object, found: dict) -> None:
    """Collect every dict key that looks like a usage/billing extension key."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and any(s in key.lower() for s in _FINDING_SUBSTRINGS):
                found.setdefault(key, value)
            _walk_keys(value, found)
    elif isinstance(obj, list):
        for value in obj:
            _walk_keys(value, found)


class _AgentPipe:
    """One ACP child process: a reader thread, a transcript, a write lock.

    The transcript holds both directions (`dir` = send/recv) so the findings can
    be checked against exactly what crossed the pipe. Agent-to-client requests
    (permission prompts and the like) get a -32601 refusal from the reader
    thread the moment they arrive.
    """

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.transcript: list[dict] = []
        self.cond = threading.Condition()
        self.write_lock = threading.Lock()
        self.reader_done = threading.Event()
        self.next_id = 0

    def _append(self, entry: dict) -> None:
        with self.cond:
            self.transcript.append(entry)
            self.cond.notify_all()

    def send(self, obj: dict) -> None:
        entry = {"t": time.time(), "dir": "send", "message": obj}
        try:
            with self.write_lock:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            entry["error"] = f"write failed: {exc}"
        self._append(entry)

    def request(self, method: str, params: dict, deadline: float) -> dict:
        """Send one JSON-RPC request; return {"response", "timed_out"}."""
        self.next_id += 1
        rid = self.next_id
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        with self.cond:
            while True:
                for entry in self.transcript:
                    if entry["dir"] != "recv":
                        continue
                    msg = entry.get("message")
                    if (isinstance(msg, dict) and msg.get("id") == rid
                            and ("result" in msg or "error" in msg)):
                        return {"response": msg, "timed_out": False}
                if self.reader_done.is_set() or self.proc.poll() is not None:
                    return {"response": None, "timed_out": False}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"response": None, "timed_out": True}
                self.cond.wait(min(remaining, 0.05))

    def reader(self) -> None:
        try:
            for line in self.proc.stdout:
                text = line.strip()
                if not text:
                    continue
                entry = {"t": time.time(), "dir": "recv"}
                try:
                    entry["message"] = json.loads(text)
                except json.JSONDecodeError:
                    entry["raw"] = text
                self._append(entry)
                msg = entry.get("message")
                if isinstance(msg, dict) and "method" in msg and msg.get("id") is not None:
                    # A request from the agent to the client (e.g. a permission
                    # request): refuse it so the agent is not left waiting.
                    self.send({
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": _METHOD_NOT_FOUND,
                                  "message": f"client does not implement {msg['method']}"},
                    })
        finally:
            self.reader_done.set()
            with self.cond:
                self.cond.notify_all()


def _version(command: list[str]) -> str:
    try:
        done = subprocess.run(
            list(command) + ["version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=20,
            creationflags=_CREATE_FLAGS, env=clean_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"<error: {exc}>"
    out = (done.stdout or "").strip() or (done.stderr or "").strip()
    if done.returncode != 0:
        return f"<exit {done.returncode}: {out}>"
    return out


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
    for stream in (proc.stdin, proc.stdout):
        try:
            if stream:
                stream.close()
        except OSError:
            pass


def probe(
    command: list[str],
    prompt: bool = False,
    request_timeout: float = 30.0,
    overall_timeout: float = 120.0,
) -> dict:
    """Run the probe against `command` + ["acp", "--agent-type", "summarizer"].

    `command` is the argv prefix for the binary (normally just [exe]); tests
    inject [sys.executable, fake_server.py]. Returns the JSON document that
    `--out` would write.
    """
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    version = _version(command)
    workdir = tempfile.mkdtemp(prefix="devin-acp-probe-")
    proc = subprocess.Popen(
        list(command) + ["acp", "--agent-type", "summarizer"],
        cwd=workdir,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_CREATE_FLAGS,
        env=clean_env(),
    )
    pipe = _AgentPipe(proc)
    reader = threading.Thread(target=pipe.reader, daemon=True)
    reader.start()

    overall_deadline = time.monotonic() + overall_timeout
    attempts: list[dict] = []
    session_id = None
    prompt_usage: dict = {"sent": False, "seen": False, "value": None}

    def attempt(method: str, params: dict) -> dict:
        deadline = min(time.monotonic() + request_timeout, overall_deadline)
        outcome = pipe.request(method, params, deadline)
        rec: dict = {"method": method}
        response = outcome["response"]
        if response is None:
            rec["ok"] = False
            if outcome["timed_out"]:
                rec["timed_out"] = True
            else:
                rec["error"] = "child exited before answering"
        elif "error" in response:
            rec["ok"] = False
            rec["error"] = response["error"]
        else:
            rec["ok"] = True
            rec["result"] = response.get("result")
        attempts.append(rec)
        return rec

    try:
        attempt("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
        })
        new = attempt("session/new", {"cwd": workdir, "mcpServers": []})
        result = new.get("result")
        if new.get("ok") and isinstance(result, dict):
            session_id = result.get("sessionId")
        for name in _EXTENSION_METHODS:
            for method in (f"_{name}", name):
                if session_id is None:
                    attempts.append({"method": method, "ok": False,
                                     "skipped": "no session id"})
                else:
                    attempt(method, {"sessionId": session_id})
        if prompt:
            prompt_usage["sent"] = session_id is not None
            if session_id is None:
                attempts.append({"method": "session/prompt", "ok": False,
                                 "skipped": "no session id"})
            else:
                rec = attempt("session/prompt", {
                    "sessionId": session_id,
                    "prompt": [{"type": "text",
                                "text": "Reply with the single word OK."}],
                })
                res = rec.get("result")
                if isinstance(res, dict) and isinstance(res.get("usage"), dict):
                    prompt_usage["seen"] = True
                    prompt_usage["value"] = res["usage"]
    finally:
        _terminate(proc)
        reader.join(timeout=5)
        try:
            stderr_tail = (proc.stderr.read() if proc.stderr else "")[-4000:]
        except (OSError, ValueError):
            stderr_tail = ""

    extension_keys: dict = {}
    notifications = set()
    for entry in pipe.transcript:
        if entry["dir"] != "recv":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        _walk_keys(msg, extension_keys)
        if "method" in msg and "id" not in msg:
            notifications.add(msg["method"])

    doc = {
        "exe": " ".join(command),
        "version": version,
        "started_at": started_at,
        "transcript": pipe.transcript,
        "findings": {
            "extension_keys": extension_keys,
            "methods": attempts,
            "notifications": sorted(notifications),
            "prompt_usage": prompt_usage,
        },
        "stderr_tail": stderr_tail,
        "child": {"pid": proc.pid, "exit_code": proc.poll(),
                  "terminated": proc.poll() is not None},
    }
    return _redact(doc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devin_cli_mcp.acp_probe",
        description="Probe `devin acp` for usage/limit reporting (local only; "
                    "never --cloud, never authenticate).",
    )
    parser.add_argument("--exe", default=None,
                        help="path to the devin binary (default: shutil.which('devin'))")
    parser.add_argument("--prompt", action="store_true",
                        help="also send one cheap session/prompt and record its usage")
    parser.add_argument("--out", default=None,
                        help="write the JSON report here (default: stdout)")
    parser.add_argument("--request-timeout", type=float, default=30.0,
                        help="per-request timeout in seconds (default 30)")
    parser.add_argument("--overall-timeout", type=float, default=120.0,
                        help="overall probe timeout in seconds (default 120)")
    args = parser.parse_args(argv)

    exe = args.exe or shutil.which("devin")
    if not exe:
        print("acp_probe: no devin binary found (use --exe PATH)", file=sys.stderr)
        return 2

    doc = probe([exe], prompt=args.prompt,
                request_timeout=args.request_timeout,
                overall_timeout=args.overall_timeout)
    text = json.dumps(doc, indent=2) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
