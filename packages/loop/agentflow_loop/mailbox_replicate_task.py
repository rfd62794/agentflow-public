"""The per-install replicator entry: mail must move whenever ANY two devices
share a transport, never laptop-dependent (Mailbox_Peer_Replication_Directive).

`mailbox serve` embeds a replicator only on installs that host a hub; the old
`AgentFlow Mailbox Bridge` task ran only on the laptop. This module is the shape
every install can run: `run()` syncs this install's store with the relay branch
- an HttpHub over the configured hub_urls when they exist, else the install's
own local store file - and `install-task mailbox-replicate` registers the
resident form. `--once` (`once=True`) runs a single round for a cron/periodic
task.

Each round does both directions (replicate_once: relay -> store, store -> relay)
and records the round in both health files: mail_beat's bridge record and the
mail-sync.json the `mail-sync:` doctor block reads.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from .mailbox import MailboxError


def _state_dir(state_dir=None) -> Path:
    if state_dir:
        return Path(state_dir)
    try:
        from agentflow_loop import config
        return Path(config.load().state_dir)
    except Exception:                                        # noqa: BLE001
        return Path.home() / ".agentflow"


def store_for(s, block: dict, *, store_path=None, state_dir=None):
    """What this install replicates: an HttpHub over the configured hub_urls
    when they exist (the hub HTTP API is untouched), else a local Store -
    `[mailbox] store`, else `<state_dir>/mailbox-local.jsonl`."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_peer_transports as mpt
    from agentflow_loop import mailbox_replicate
    if getattr(s, "hubs", ()) and getattr(s, "token_file", ""):
        return mailbox_replicate.HttpHub(s.hubs, mailbox_client.token(s.token_file),
                                         install=s.install)
    if store_path:
        store = mpt.local_store({"store": store_path}, install=s.install)
    else:
        store = mpt.local_store(block, state_dir or _state_dir(), install=s.install)
    if store is None:
        raise MailboxError("replicate needs a store: set [mailbox] hub_urls, "
                           "[mailbox] store, or run on an install with a config")
    return store


def _round(hub, branch, state_dir, *, extra, repo, refused_file, sink) -> dict:
    from agentflow_loop import mail_beat, mailbox_replicate, mailbox_sync_health
    try:
        got = mailbox_replicate.replicate_once(hub, branch, extra=extra, repo=repo,
                                               refused_file=refused_file)
    except Exception as exc:                                 # noqa: BLE001
        mail_beat.record_round(state_dir, error=str(exc)[:300])
        mailbox_sync_health.note_round(state_dir, ok=False)
        raise
    mail_beat.record_round(state_dir, refused=int(got.get("skipped") or 0))
    try:
        outbox = len(hub.messages())
    except Exception:                                        # noqa: BLE001
        outbox = 0
    mailbox_sync_health.note_round(state_dir, ok=True, outbox=outbox)
    sink(f"replicate: {got['ingested']} in, {got['published']} out, "
         f"{got['skipped']} skipped, admitted_old={got.get('admitted_old', 0)}")
    return got


def run(block: dict | None = None, *, env=None, once: bool = False, every: float = 60,
        branch=None, store_path=None, state_dir=None, repo=None, sink=None) -> int:
    """One sync round when `once` (the cron shape), else the resident loop every
    `every` seconds - the entry `install-task mailbox-replicate` keeps alive."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_relay as mr, mailbox_replog
    env = dict(os.environ if env is None else env)
    block = mailbox_client.config_block(env) if block is None else block
    s = mailbox_client.settings(env, block=block)
    branch = branch if branch is not None else mr.open_relay(block)
    if branch is None:
        raise MailboxError("replicate needs the relay: [mailbox] relay is off, "
                           "or no canonical remote resolved")
    state_dir = _state_dir(state_dir)
    hub = store_for(s, block, store_path=store_path, state_dir=state_dir)
    extra = mr.relay_agents(block)
    refused_file = Path(state_dir) / "mailbox-relay-refused.json"
    repo = repo or mailbox_client.HARNESS_ROOT
    sink = sink or mailbox_replog.make_sink(state_dir)
    if once:
        got = _round(hub, branch, state_dir, extra=extra, repo=repo,
                     refused_file=refused_file, sink=sink)
        print(f"replicate: {got['ingested']} in from the relay, "
              f"{got['published']} published, {got['skipped']} refused/skipped",
              flush=True)
        return 0
    while True:
        try:
            _round(hub, branch, state_dir, extra=extra, repo=repo,
                   refused_file=refused_file, sink=sink)
        except Exception as exc:                             # noqa: BLE001
            sink(f"replicate: {exc}")          # keep going; the next round retries
        time.sleep(every)
