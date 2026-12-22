"""`agentflow tailnet mint|join`: tailnet keys machine to machine, never by hand.

docs/directives/Tailnet_OAuth_Join_Directive.md (Robert, 2026-09-24: "What key? I'm not doing it.").
The git relay (docs/MAILBOX.md) already carries all mail with no tailnet, so a join is an
optimisation. When it is wanted, no human handles a key value:

- **Once, Robert:** a Tailscale OAuth client with scope `auth_keys` that may create only
  `tag:cloud` keys, its `{"client_id": ..., "client_secret": "tskey-client-..."}` sealed to
  the minting install (`agentflow identity seal --to personal-laptop`), and the sealed note's
  path set as `[tailnet] oauth_client`.
- **`mint --for <install>`** (the minting install): open the sealed client, trade it for an
  API token, create ONE single-use, ephemeral, pre-authorized, tagged key that expires in an
  hour, seal the key to <install>'s public key (docs/identity) and mail the envelope to it,
  over the hub or the relay. The laptop's cloud-watch does this by itself, once per outage.
- **`join`** (the install that wants back on): find the newest key envelope in its mail,
  open it with its own private key, and `tailscale up --auth-key=file:<user-only temp file>`.
  The file is deleted at once and a used key is remembered, never retried.

Nothing here prints, logs or mails a key or a client secret in the clear.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://api.tailscale.com/api/v2"
TAG = "tag:cloud"
EXPIRY_MINUTES = 60
PREFIX = "tailnet-key: "
NAME = "tailnet-key"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class TailnetError(RuntimeError):
    pass


def block(settings) -> dict:
    """The `[tailnet]` table of this install's config, {} when absent."""
    source = getattr(settings, "source", None)
    if not source:
        return {}
    try:
        with open(source, "rb") as handle:
            got = tomllib.load(handle).get("tailnet", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return got if isinstance(got, dict) else {}


def _post(url: str, *, form: dict | None = None, body: dict | None = None,
          bearer: str = "") -> dict:
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        data = json.dumps(body or {}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise TailnetError(f"tailscale API refused {url.rsplit('/', 1)[-1]} ({exc.code})") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise TailnetError(f"tailscale API unreachable: {exc}") from exc


# ---- mint (the install holding the OAuth client) ---------------------------------------------

def oauth_client(settings, cfg: dict) -> dict:
    """{"client_id", "client_secret"} from the sealed note at `[tailnet] oauth_client`."""
    from directive_queue_mcp import identity
    where = cfg.get("oauth_client")
    if not where:
        raise TailnetError("no [tailnet] oauth_client: Robert creates the OAuth client once "
                           "(docs/directives/Tailnet_OAuth_Join_Directive.md step 1)")
    path = Path(os.path.expandvars(os.path.expanduser(str(where))))
    try:
        env = identity.read_note(path.read_text(encoding="utf-8"))
        plain = identity.open_envelope(env, identity.paths(settings.state_dir, settings.name).key)
        got = json.loads(plain)
    except OSError as exc:
        raise TailnetError(f"cannot read {path}: {exc.strerror}") from exc
    except (identity.IdentityError, ValueError) as exc:
        raise TailnetError(f"cannot open the sealed OAuth client: {exc}") from exc
    if not (isinstance(got, dict) and got.get("client_id")
            and str(got.get("client_secret", "")).startswith("tskey-client-")):
        raise TailnetError('the sealed OAuth client must be {"client_id": ..., '
                           '"client_secret": "tskey-client-..."}')
    return got


def mint_key(client: dict, *, install: str, tag: str = TAG, minutes: int = EXPIRY_MINUTES,
             post=_post) -> str:
    """One single-use, ephemeral, pre-authorized, tagged auth key."""
    token = post(f"{API}/oauth/token", form={"client_id": client["client_id"],
                                             "client_secret": client["client_secret"],
                                             "grant_type": "client_credentials"})
    access = token.get("access_token")
    if not access:
        raise TailnetError("the OAuth token answer had no access_token")
    created = post(f"{API}/tailnet/-/keys", bearer=access, body={
        "capabilities": {"devices": {"create": {
            "reusable": False, "ephemeral": True, "preauthorized": True, "tags": [tag]}}},
        "expirySeconds": int(minutes) * 60,
        "description": f"agentflow {install}"[:50]})
    key = str(created.get("key") or "")
    if not key.startswith("tskey-auth-"):
        raise TailnetError("the key answer had no tskey-auth- key")
    return key


def envelope_text(settings, key: str, install: str, repo: Path, minutes: int) -> str:
    """The mail text: PREFIX + the key sealed to <install>'s published public key."""
    from directive_queue_mcp import identity
    known = identity.directory(repo)
    if install not in known:
        raise TailnetError(f"no public key for {install} in docs/identity - it runs "
                           "`agentflow identity publish` once")
    env = identity.seal(key.encode("utf-8"), known[install], to=install, sender=settings.name,
                        name=NAME)
    # `expires` rides beside the envelope, not in it (the envelope's header is authenticated
    # as sealed). It only saves a doomed `tailscale up`; Tailscale enforces the real expiry.
    expires = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(
        timespec="seconds")
    return PREFIX + json.dumps({"expires": expires, "envelope": env}, sort_keys=True,
                               separators=(",", ":"))


def mint_for(settings, install: str, *, repo: Path, send, post=_post) -> str:
    """Mint for <install> and mail it the sealed key; returns how it went, in one line."""
    cfg = block(settings)
    minutes = int(cfg.get("expiry_minutes") or EXPIRY_MINUTES)
    key = mint_key(oauth_client(settings, cfg), install=install, tag=cfg.get("tag") or TAG,
                   minutes=minutes, post=post)
    text = envelope_text(settings, key, install, repo, minutes)
    del key
    return send(install, text)


# ---- join (the install that wants back on) ---------------------------------------------------

def _state(settings) -> Path:
    return Path(settings.state_dir) / "tailnet.json"


def _used(settings) -> set[str]:
    try:
        return set(json.loads(_state(settings).read_text(encoding="utf-8")).get("used", []))
    except (OSError, ValueError, AttributeError):
        return set()


def _mark_used(settings, sha: str) -> None:
    used = sorted(_used(settings) | {sha})[-50:]
    path = _state(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"used": used}), encoding="utf-8")


def newest_envelope(messages: list[dict], install: str, now: datetime, used: set[str]) -> dict | None:
    """The newest unexpired, unused key envelope sealed to <install> in this mail."""
    from directive_queue_mcp import mailbox_client
    for m in sorted(messages, key=mailbox_client.sort_key, reverse=True):
        text = str(m.get("text") or "")
        if not text.startswith(PREFIX):
            continue
        try:
            wrapped = json.loads(text[len(PREFIX):])
            env, expires = wrapped["envelope"], datetime.fromisoformat(wrapped["expires"])
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(env, dict):
            continue
        if env.get("to") != install or env.get("sha256") in used or expires <= now:
            continue
        return env
    return None


def up_command(cfg: dict, key_file: Path, install: str) -> list[str]:
    cmd = ["tailscale"]
    if cfg.get("socket"):
        cmd.append(f"--socket={cfg['socket']}")
    cmd += ["up", f"--auth-key=file:{key_file}", f"--advertise-tags={cfg.get('tag') or TAG}",
            f"--hostname={cfg.get('hostname') or install}"]
    return cmd + [str(a) for a in cfg.get("up_args") or []]


def join(settings, messages: list[dict], *, run=None, now: datetime | None = None) -> str:
    """Open the newest key sealed to this install and bring the node up. Raises TailnetError."""
    from directive_queue_mcp import identity
    cfg = block(settings)
    now = now or datetime.now(timezone.utc)
    env = newest_envelope(messages, settings.name, now, _used(settings))
    if env is None:
        raise TailnetError(f"no unexpired tailnet key for {settings.name} in the mail yet")
    try:
        key = identity.open_envelope(env, identity.paths(settings.state_dir, settings.name).key)
    except identity.IdentityError as exc:
        raise TailnetError(f"cannot open the key: {exc}") from exc
    fd, name = tempfile.mkstemp(prefix="agentflow-tskey-")
    try:
        os.chmod(name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
        del key
        result = (run or _run)(up_command(cfg, Path(name), settings.name))
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
    _mark_used(settings, env["sha256"])            # single-use: never tried twice
    code, out = result
    if code != 0:
        raise TailnetError(f"tailscale up failed ({code}): {out.strip()[-200:]}")
    return f"joined the tailnet as {cfg.get('hostname') or settings.name} (tag {cfg.get('tag') or TAG})"


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=90,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


# ---- the CLI ---------------------------------------------------------------------------------

def main(settings, args) -> int:
    from agentflow_loop import mailbox_relay as mr
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import mailbox_client
    agent = os.environ.get("AGENTFLOW_AGENT") or settings.name
    block_ = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))})
    s = mailbox_client.settings({**os.environ, "AGENTFLOW_AGENT": agent,
                                 "AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))},
                                block=block_)
    try:
        if args.tailnet_cmd == "mint":
            if not args.for_:
                print("usage: agentflow tailnet mint --for <install>")
                return 2

            def send(install, text):
                via, mid, _ = mr.send_any(s, block_, install, text)
                return f"minted a one-hour {TAG} key for {install}, sealed, mailed #{mid} ({via})"

            print(mint_for(settings, args.for_, repo=REPO_ROOT, send=send))
            return 0
        _, msgs, _ = mr.read_any(s, block_, since=0)       # since=0: the cursor never moves
        print(join(settings, msgs))
        return 0
    except (TailnetError, mailbox_client.MailboxError) as exc:
        print(f"tailnet: {exc}")
        return 1
