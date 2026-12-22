"""The mailbox over git: the store-and-forward transport under every install's hub.

2026-09-24: claude-cloud dropped off the tailnet (an ephemeral node, a single-use key), and
Robert will not hand-mint Tailscale keys: "I need there to be a secure way for Cross-Agent
Communication to start and continue." Every install reaches GitHub, so the collective's
mail rides a branch of the (private) repo - no tailnet, no human, and it survives container
restarts (docs/MAILBOX.md, docs/directives/Async_Mailbox_Hub_Directive.md):

  relay/<agent>.inbox.jsonl    what any road holds for <agent> (or "all"), one JSON
                               message per line, sender-minted `mid` (<ULID>-<install>)
  relay/<agent>.outbox.jsonl   what <agent> sent through the relay: {seq, mid, to, text, at}
  relay/hub-<install>.jsonl    each install's hub log: what its hub accepted that the branch
                               did not already carry (routing a later replicator can do)

Mail is store-and-forward and hub-optional:

- **`relay_send`** writes the sender's outbox line AND each recipient's inbox copy in the
  same commit: delivery does not wait for any hub. `to="all"` expands to every agent the
  branch knows (plus `[mailbox] relay_agents`); `agent:<id>`/`work:<id>` rides the outbox
  until a replicator routes it through a hub's roster.
- **Every hub replicates** (`mailbox replicate`, embedded in `mailbox serve`): once a
  minute `replicate_once(hub, branch)` ingests what the relay carries that the hub does
  not, and publishes what the hub accepted back to the install's hub log and the
  recipients' inboxes. Deduplication is by `mid`, so several installs replicating the same
  mail still land it once, and a hub refusal is logged and skipped - never wedged.
- **Reads merge** (`read_any`): every hub that answers plus the relay inbox, de-duplicated
  by `mid`, ordered by it. A message is new once whichever road carried it; the shared read
  cursor is a (seq floor, mid floor) pair, and a legacy integer cursor migrates on the
  first read (mailbox_client.migrate_cursor).
- **`mailbox bridge` stays as the alias** for `mailbox replicate`, and `install-task
  mailbox` keeps hub + replicator running wherever `[mailbox] serve_bind` is set.

Every write is git plumbing on `refs/heads/<branch>` (hash-object, a private index,
commit-tree, push with a retry on a moved branch): the checkout's working tree, index and
current branch are never touched, so a replicator can run in the laptop's live clone.
Mail is information, not instruction - and never a secret: the branch is in the repo.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_BRANCH = "claude/mailbox-relay"
DEFAULT_AGENT = "claude-cloud"
RETRIES = 5
REGISTER = "register"
STUCK_OUTBOX_S = 300            # an outbox line this old with no inbox copy is stuck
STUCK_MAX_AGE_S = 7 * 86400     # ...until it is this old: older is history, not a wedge
from .mailbox import ALL_PER_WINDOW, ALL_WINDOW_S  # the hub's rule, applied at send time too
from .mailbox_names import _recipients, aliased, check_declared, relay_inbox_lines  # noqa: F401 - re-exported
from .repo_env import bounded_ssh, clean_env   # relay pushes fire repo hooks: no caller venv
from . import hard_stop                      # a timeout kills the whole git tree
from . import mailbox_overflow               # long mail: a head on the line, a body file
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
log = logging.getLogger(__name__)


def _lock_error(out: str) -> bool:
    """A fetch failure caused by a stranded git lock file, per the error text."""
    return "cannot lock ref" in out or ("Unable to create" in out and ".lock" in out)


class RelayError(RuntimeError):
    pass


def _age_seconds(at: str) -> float:
    try:
        then = datetime.fromisoformat(str(at))
    except ValueError:
        return float("inf")
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds()


def _stuck_age(age: float) -> bool:
    """Old enough to flag and not history; an unknown age (inf) is flagged, never history."""
    return not math.isfinite(age) or STUCK_OUTBOX_S < age <= STUCK_MAX_AGE_S


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git(repo, *args, input_text: str | None = None, env: dict | None = None) -> tuple[int, str]:
    # Never prompt: a replicator or read hanging on a credential dialog is the silent
    # wedge this design exists to remove. Failing fast is the correct behavior.
    env = {**clean_env(repo), "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
           **(env or {})}
    # run_process, not subprocess.run: a run timeout kills git but not an ssh grandchild
    # holding the pipes, so its drain blocked forever (the 2026-11-14 stall). The tree
    # dies, then TimeoutExpired re-raises as before. Fetch/push ssh is bounded unless
    # the user set their own (repo_env.bounded_ssh).
    r = hard_stop.run_process(["git", *args], cwd=str(repo), input_data=input_text,
                              text=True, encoding="utf-8", errors="replace",
                              env=bounded_ssh(env, args, repo), creationflags=_NO_WINDOW,
                              timeout_s=120)
    return r.returncode, (r.stdout if r.returncode == 0 else r.stderr)


def inbox_path(agent: str) -> str:
    return f"relay/{agent}.inbox.jsonl"


def outbox_path(agent: str) -> str:
    return f"relay/{agent}.outbox.jsonl"


def hub_log_path(install: str) -> str:
    return f"relay/hub-{_safe_name(install) or 'unknown'}.jsonl"


def _safe_name(value: str) -> str:
    return "".join(c for c in str(value) if c.isalnum() or c in "-_")[:60]


def key_of(rec: dict) -> str:
    """What replication de-duplicates on: the sender-minted `mid`, else - for lines minted
    before mids existed - a hash of the signed content, so the same legacy line gets the
    same key on every install that carries it."""
    mid = str(rec.get("mid") or "")
    if mid:
        return mid
    raw = json.dumps({k: str(rec.get(k) or "") for k in ("at", "from", "to", "text")},
                     sort_keys=True)
    return "legacy-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def with_sender(path: str, rec: dict) -> dict:
    """`rec` with `from` filled from its `<name>.outbox.jsonl` path when it names no sender."""
    base, suffix = path.rsplit("/", 1)[-1], ".outbox.jsonl"
    if base.endswith(suffix) and len(base) > len(suffix) and not rec.get("from"):
        return {**rec, "from": base[: -len(suffix)]}
    return rec


# ---- one branch, without a checkout ---------------------------------------------------------

class Branch:
    def __init__(self, repo, branch: str = DEFAULT_BRANCH, remote: str = "origin", git=_git):
        self.repo, self.branch, self.remote, self.git = Path(repo), branch, remote, git

    @property
    def ref(self) -> str:
        return f"refs/remotes/{self.remote}/{self.branch}"

    def _fetch_once(self) -> tuple[int, str]:
        return self.git(self.repo, "fetch", "-q", self.remote,
                        f"+refs/heads/{self.branch}:{self.ref}")

    def _reap_stranded_lock(self) -> tuple[str, bool]:
        """One shot at the lock a failed fetch blamed: (error suffix, retry?).
        retry=True only after the ref's own lock file was proven ownerless and
        reaped - or was already gone (the owner finished in between, so one retry
        is free). Every other outcome keeps the lock and returns the
        ` (lock <path> is <age>s old, owner may be live)` suffix instead."""
        from agentflow_loop import git_locks, janitor
        common = git_locks._common_dir(self.repo, self.git)
        if common is None:
            return "", False                        # cannot even resolve the lock's dir
        lock = common / f"{self.ref}.lock"
        if not lock.exists():
            return "", True                         # whatever held it already finished
        now = datetime.now(timezone.utc)
        verdict = git_locks.ownerless(lock, now, git_locks.list_processes())
        if verdict is None or verdict in janitor._KEEP_REASONS:
            try:
                age = int(now.timestamp() - lock.stat().st_mtime)
                suffix = f" (lock {lock} is {age}s old, owner may be live)"
            except OSError:
                suffix = f" (lock {lock}, owner may be live)"
            return suffix, False
        try:
            git_locks.reap(lock, verdict, None, dry_run=False)
        except OSError:
            return "", False                        # unlink refused: the block stands
        log.info("mailbox_relay: reaped ownerless lock %s (%s)", lock, verdict)
        return "", True

    def fetch(self) -> str | None:
        """The branch tip after a fetch, or None when the branch does not exist yet.
        A fetch refused by a stranded git lock retries exactly once, and only
        after that lock was proven ownerless and reaped - no loop, no sleep."""
        code, out = self._fetch_once()
        if code != 0:
            if "couldn't find remote ref" in out or "not found" in out.lower():
                return None
            suffix = ""
            if _lock_error(out):
                suffix, retry = self._reap_stranded_lock()
                if retry:
                    code, out = self._fetch_once()
                    suffix = ""
            if code != 0:
                if "couldn't find remote ref" in out or "not found" in out.lower():
                    return None
                raise RelayError(f"git fetch {self.branch} failed: "
                                 f"{out.strip()[:200]}{suffix}")
        code, out = self.git(self.repo, "rev-parse", "--verify", "-q", self.ref)
        return out.strip() if code == 0 and out.strip() else None

    def read(self, path: str, tip: str | None) -> str:
        if tip is None:
            return ""
        code, out = self.git(self.repo, "show", f"{tip}:{path}")
        return out if code == 0 else ""

    def lines(self, path: str, tip: str | None = None) -> list[dict]:
        return parse(self.read(path, tip if tip is not None else self.fetch()))

    def files(self, prefix: str = "relay/", tip: str | None = None) -> list[str]:
        tip = self.fetch() if tip is None else tip
        if tip is None:
            return []
        code, out = self.git(self.repo, "ls-tree", "--name-only", tip, prefix)
        return out.split() if code == 0 else []

    def append(self, path: str, records: list[dict], message: str) -> None:
        """Append JSON lines to `path` on the branch; retried when someone else pushed first."""
        self.append_many({path: records}, message)

    def append_many(self, writes: dict[str, list[dict]], message: str,
                    *, files: dict[str, str] | None = None) -> None:
        """Append lines to several files in ONE commit - a send's outbox line and its
        inbox copies land together or not at all; retried on a moved branch tip.
        `files` are whole new blobs in the same commit (overflow bodies)."""
        writes = {p: list(rs) for p, rs in writes.items() if rs}
        if not writes:
            return
        adds = {p: "".join(json.dumps(r, sort_keys=True) + "\n" for r in rs)
                for p, rs in writes.items()}
        last = ""
        for _ in range(RETRIES):
            tip = self.fetch()
            contents = dict(files or {})
            for path, add in adds.items():
                body = self.read(path, tip)
                if body and not body.endswith("\n"):
                    body += "\n"
                contents[path] = body + add
            sha = self._commit(tip, contents, message)
            code, out = self.git(self.repo, "push", "-q", self.remote,
                                 f"{sha}:refs/heads/{self.branch}")
            if code == 0:
                return
            last = out.strip()[:200]
            time.sleep(1)
        raise RelayError(f"could not push {self.branch} after {RETRIES} tries: {last}")

    def _commit(self, tip: str | None, contents: dict[str, str], message: str) -> str:
        blobs = {}
        for path, content in contents.items():
            code, blob = self.git(self.repo, "hash-object", "-w", "--stdin",
                                  input_text=content)
            if code != 0:
                raise RelayError(f"git hash-object failed: {blob.strip()[:200]}")
            blobs[path] = blob.strip()
        fd, index = tempfile.mkstemp(prefix="agentflow-relay-", suffix=".index")
        os.close(fd)
        os.unlink(index)                         # git wants to create it itself
        env = {**os.environ, "GIT_INDEX_FILE": index,
               "GIT_AUTHOR_NAME": "agentflow-relay", "GIT_AUTHOR_EMAIL": "relay@agentflow.invalid",
               "GIT_COMMITTER_NAME": "agentflow-relay",
               "GIT_COMMITTER_EMAIL": "relay@agentflow.invalid"}
        try:
            if tip:
                self._ok(self.git(self.repo, "read-tree", tip, env=env), "read-tree")
            for path, blob in blobs.items():
                self._ok(self.git(self.repo, "update-index", "--add", "--cacheinfo",
                                  f"100644,{blob},{path}", env=env), "update-index")
            tree = self._ok(self.git(self.repo, "write-tree", env=env), "write-tree").strip()
            args = ["commit-tree", tree, "-m", message] + (["-p", tip] if tip else [])
            return self._ok(self.git(self.repo, *args, env=env), "commit-tree").strip()
        finally:
            try:
                os.unlink(index)
            except OSError:
                pass

    @staticmethod
    def _ok(result, what: str) -> str:
        code, out = result
        if code != 0:
            raise RelayError(f"git {what} failed: {out.strip()[:200]}")
        return out


def parse(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


# ---- who is out there -----------------------------------------------------------------------

def agents(branch: Branch, extra=(), tip: str | None = None) -> list[str]:
    """Every agent with an inbox or outbox file on the branch, plus `extra` (the
    `[mailbox] relay_agents` an install names so their inbox fills before they ever write)."""
    found = set(str(a) for a in extra if a)
    for name in branch.files(tip=tip):
        base = name.rsplit("/", 1)[-1]
        for suffix in (".inbox.jsonl", ".outbox.jsonl"):
            if base.endswith(suffix) and len(base) > len(suffix):
                found.add(base[: -len(suffix)])
    return sorted(found)


def register(branch: Branch, agent: str) -> bool:
    """A first-time agent's register-only outbox line, so replication starts carrying its
    mail before it has sent any. False (and nothing written) when it already has a file."""
    tip = branch.fetch()
    if branch.read(inbox_path(agent), tip) or branch.read(outbox_path(agent), tip):
        return False
    branch.append(outbox_path(agent), [{"seq": 1, REGISTER: True, "at": _now()}],
                  f"relay: register {agent}")
    return True


def relay_agents(block: dict) -> list[str]:
    extra = block.get("relay_agents") or []
    extra = [extra] if isinstance(extra, str) else list(extra)
    return [str(a) for a in extra if str(a).strip()]


# ---- the agent's side -----------------------------------------------------------------------

def relay_send(branch: Branch, agent: str, to: str, text: str, *,
               signed: dict | None = None, kind: str = "", mid: str = "",
               topic: str = "", extra=()) -> int:
    """Append one message to <agent>'s outbox AND each recipient's inbox in the same
    commit - the relay delivers directly, no hub has to be up or even configured. `signed`
    is a ready mailbox_client.signature(), else made here; `kind` is part of the signed
    bytes; `mid` is the caller's minted global id, else minted here; `topic` (unsigned,
    <=80 chars) tags repeat mail for read-time collapse. Returns the outbox seq."""
    from directive_queue_mcp import mailbox_client
    if not text or len(text) > mailbox_overflow.MAX_BODY:
        raise RelayError(f"text must be 1-{mailbox_overflow.MAX_BODY} characters")
    head, overflow_ref = mailbox_overflow.split(text)
    to = check_declared(str(to), mailbox_client.HARNESS_ROOT, extra)
    signed = signed or mailbox_client.signature(agent, to, head, kind=kind)
    tip = branch.fetch()
    sent = parse(branch.read(outbox_path(agent), tip))
    if to == "all":
        # The hub's per-hour rule, applied here where the sender can still hear it: a
        # relay line the hub later refuses with a 429 used to wedge the bridge's cursor
        # (2026-09-24, seq 16: 45 minutes of mail stuck both ways).
        recent = [r.get("at") for r in sent if r.get("to") == "all" and not r.get(REGISTER)
                  and r.get("at") and _age_seconds(r.get("at")) < ALL_WINDOW_S]
        if len(recent) >= ALL_PER_WINDOW:
            raise RelayError(f"{agent} already wrote to all {ALL_PER_WINDOW} times within "
                             f"the hour (last at {recent[-1]}); address the agents that need it")
    seq = max([int(r.get("seq", 0)) for r in sent] or [0]) + 1
    rec = {"seq": seq, "mid": mid or mailbox_client.new_mid(),
           "to": to, "text": head, "at": signed.get("at") or _now()}
    rec.update({k: signed[k] for k in ("sig", "sigkey", "kind") if signed.get(k)})
    rec["from"] = agent
    topic = str(topic or "").strip()[:80]
    if topic:
        rec["topic"] = topic
    rec.update({"overflow": overflow_ref} if overflow_ref else {})   # unsigned ref
    writes = {outbox_path(agent): [rec]}
    for name in _recipients(str(to), set(agents(branch, extra, tip=tip))):
        writes.setdefault(inbox_path(name), []).append(dict(rec))
    files = {mailbox_overflow.relay_path(rec["mid"]): text} if overflow_ref else None
    branch.append_many(writes, f"relay: {agent} -> {to}", files=files)
    return seq


def relay_read(branch: Branch, agent: str, cursor_file: Path, since=None, *,
               strict: bool = False) -> list[dict]:
    """The inbox past the saved (seq, key) cursor (or `since`, which does not move it),
    each message with `verified` (mailbox_client.mark; `strict` drops bad signatures).
    A legacy integer cursor file migrates against the view on the first read."""
    from directive_queue_mcp import mailbox_client
    start = mailbox_client.read_cursor(cursor_file) if since is None \
        else mailbox_client.cursor_pair(since)
    lines = relay_inbox_lines(branch, agent)
    if not lines:
        register(branch, agent)
    view = [m for m in lines if not m.get(REGISTER)]
    start = mailbox_client.migrate_cursor(start, view)
    msgs = [m for m in view if mailbox_client.is_new(m, start)]
    if since is None and msgs:
        mailbox_client.write_cursor(cursor_file, mailbox_client.advance_cursor(start, msgs))
    return mailbox_client.mark(msgs, strict=strict)


def relay_status(branch: Branch) -> dict:
    """What doctor reports on the relay: reachable or not, the keys it carries (with
    each key's `at` under at_by_key), and the outbox lines over STUCK_OUTBOX_S old that
    no inbox file carries (up to STUCK_MAX_AGE_S old; older is history) - a message that
    should deliver itself in one commit."""
    out = {"reachable": False, "keys": set(), "at_by_key": {}, "stuck": [], "agents": []}
    try:
        tip = branch.fetch()
    except RelayError:
        return out
    out["reachable"] = True                            # the repo answers; branch may be new
    if tip is None:
        return out
    inbox_keys: set[str] = set()
    outbox: list[dict] = []
    for path in branch.files(tip=tip):
        base = path.rsplit("/", 1)[-1]
        recs = [with_sender(path, r) for r in branch.lines(path, tip)
                if not r.get(REGISTER)]
        out["keys"] |= {key_of(r) for r in recs}
        out["at_by_key"].update({key_of(r): str(r.get("at") or "") for r in recs})
        if base.endswith(".inbox.jsonl"):
            inbox_keys |= {key_of(r) for r in recs}
        elif base.endswith(".outbox.jsonl"):
            outbox.extend(recs)
    out["agents"] = agents(branch, tip=tip)
    out["stuck"] = [r for r in outbox if key_of(r) not in inbox_keys
                    and _stuck_age(_age_seconds(str(r.get("at") or "")))]
    return out


# ---- the default route: every hub that answers, merged with the relay ------------------------

def relay_branch(block: dict, env: dict | None = None) -> str:
    """The relay branch: env AGENTFLOW_MAILBOX_RELAY, else `[mailbox] relay` (default
    claude/mailbox-relay on any install with a [mailbox] block); false or "" is off. With no
    [mailbox] block and no env it is off, so a bare checkout never pushes mail anywhere."""
    env = os.environ if env is None else env
    value = env.get("AGENTFLOW_MAILBOX_RELAY")
    if value is None:
        value = block.get("relay", DEFAULT_BRANCH if block else "")
    if value is True:
        return DEFAULT_BRANCH
    if value is False or str(value).strip().lower() in ("", "false", "off", "no"):
        return ""
    return str(value).strip()


def open_relay(block: dict, repo=None, env: dict | None = None) -> Branch | None:
    """The relay branch in `[mailbox] relay_repo`, else `repo`, else this checkout.

    The remote it writes through is resolved in order:
      1. env AGENTFLOW_MAILBOX_RELAY_REMOTE
      2. `[mailbox] relay_remote`
      3. directive_queue_mcp.config.canonical_remote_name(where, "AgentFlow")
    If none resolve, the relay is disabled (None) rather than falling back to
    the literal "origin", so installs whose origin points at a fork never
    push mail there.
    """
    name = relay_branch(block, env)
    if not name:
        return None
    where = block.get("relay_repo") or repo
    if not where:
        from agentflow_loop.config import REPO_ROOT
        where = REPO_ROOT
    where = Path(os.path.expandvars(os.path.expanduser(str(where))))

    env = os.environ if env is None else env
    remote = env.get("AGENTFLOW_MAILBOX_RELAY_REMOTE")
    if remote is None:
        remote = block.get("relay_remote")
    if not remote:
        from directive_queue_mcp.config import canonical_remote_name
        remote = canonical_remote_name(where, "AgentFlow", env)
    if not remote:
        return None
    return Branch(where, name, remote=str(remote))


def send_any(s, block: dict, to: str, text: str, *, relay: Branch | None = None,
             hub_send=None, kind: str = "", topic: str = "", state_dir=None,
             env=None) -> tuple[str, int, str]:
    """(via, seq, why): the local store lands the mail first, then every live
    transport carries it - the configured hubs, the relay branch, peers'
    fastpaths, the spool drop (mailbox_peer_transports). `via` is the first
    non-local carrier, else "local"; `kind` types the mail, `topic` tags repeat
    mail for read-time collapse, and `mid` is minted once, so a send keeps the
    same global id whichever roads carried it."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_peer_transports as mpt
    if not s.agent or s.agent == "unknown":
        raise mailbox_client.MailboxError("; ".join(s.problems))

    head = mailbox_overflow.split(text)[0]       # a >4000-char send signs its head
    to = aliased(to, mailbox_client.HARNESS_ROOT, relay_agents(block)) or to
    signed, mid = mailbox_client.signature(s.agent, to, head, kind=kind), \
        mailbox_client.new_mid()
    mail = {"mid": mid, "from": s.agent, "to": to, "text": head,
            "from_agent": s.agent_id, "work_id": s.work_id, "topic": topic}
    mail.update({k: signed[k] for k in ("at", "sig", "sigkey", "kind") if signed.get(k)})
    if head != text:
        mail["full"] = text                      # the >4000 body rides the roads whole
    ts = mpt.transports_for(s, block, relay=relay, hub_send=hub_send,
                            state_dir=state_dir, env=env)
    if not ts:
        raise mailbox_client.MailboxError(
            "no hub configured; and [mailbox] relay is off - no transport can carry mail")
    report = mpt.send_any(mail, transports=ts, state_dir=state_dir, env=env)
    via = report["via"]
    errors = report["errors"]
    why = ""
    if via != "hub":
        parts = [errors.get("hub") or "no hub configured"]
        parts += [f"{n}: {e}" for n, e in errors.items() if n != "hub"]
        why = "; ".join(p for p in parts if p)
    return via, report["seq"], why


def read_any(s, block: dict, since=None, *, relay: Branch | None = None,
             hub_read=None, select=None, state_dir=None, env=None,
             roads=None) -> tuple[str, list[dict], str]:
    """("hub" | "relay", new messages, notes): the configured hubs' answers AND the relay
    inbox, merged, de-duplicated by global id, ordered by (ULID time, id). A message is new
    once whichever road carried it - the shared cursor's key floor covers both.
    `select` (mailbox_window.selector) picks which of the new messages this read actually
    returns - the cursor moves only past what it kept, never past an unshown message.
    `roads`, when a dict, is filled with {"hub": bool, "relay": bool}: which roads answered."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_peer_transports as mpt
    if not s.agent or s.agent == "unknown":
        raise mailbox_client.MailboxError("; ".join(s.problems))
    if since is None:
        adopt_relay_cursor(s)
    cursor_file = mailbox_client.cursor_path(s.cursor_name)
    start = mailbox_client.read_cursor(cursor_file) if since is None \
        else mailbox_client.cursor_pair(since)
    ts = mpt.transports_for(s, block, relay=relay, hub_read=hub_read,
                            state_dir=state_dir, env=env)
    if not ts:
        raise mailbox_client.MailboxError(
            "no hub configured; and [mailbox] relay is off - no transport can read mail")
    # An unmigrated cursor asks for the whole view so migration sees the
    # seq<=floor messages it folds into the key floor.
    got = mpt.read_any(s.agent, transports=ts,
                       since=(start[0] if start[1] else 0, start[1]),
                       state_dir=state_dir, env=env)
    # A bad token is a refusal, not a route - the hub's error text surfaces it.
    for err in got["errors"].values():
        if "refused" in str(err):
            raise mailbox_client.MailboxError(str(err))
    if roads is not None:
        roads.update({t.name: t.name in got["answered"] for t in ts})
    view = got["messages"]
    start = mailbox_client.migrate_cursor(start, view)
    seen, msgs = set(), []
    for m in view:
        if mailbox_client.dedup_key(m) in seen or not mailbox_client.is_new(m, start):
            continue
        seen.add(mailbox_client.dedup_key(m))
        msgs.append(m)
    shown = select(msgs) if select is not None else msgs
    if since is None and (msgs or start != mailbox_client.read_cursor(cursor_file)):
        mailbox_client.write_cursor(cursor_file,
                                    mailbox_client.advance_cursor(start, shown))
    answered = got["answered"]
    via = "hub" if "hub" in answered else ("relay" if "relay" in answered else "local")
    errors = [f"{n}: {e}" for n, e in got["errors"].items()]
    if not (s.hubs and s.token_file) and "hub" not in answered:
        errors.insert(0, "no hub configured")
    return via, mailbox_client.mark(shown, strict=s.strict), \
        "; ".join(e for e in errors if e)


def adopt_relay_cursor(s) -> None:
    """Before one shared cursor, `mailbox relay read` kept its own (relay-<agent>): fold
    it in once - each floor moves to the furthest point either cursor had read."""
    from directive_queue_mcp import mailbox_client
    mailbox_client.adopt_cursor(f"relay-{s.agent}", s.cursor_name)


def __getattr__(name: str):
    """replicate_once/replicate_loop/HttpHub moved to mailbox_replicate when this file
    crossed the architecture ratchet's 600-line cap; the `mr.*` names keep working."""
    if name in ("replicate_once", "replicate_loop", "HttpHub"):
        from agentflow_loop import mailbox_replicate
        return getattr(mailbox_replicate, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
