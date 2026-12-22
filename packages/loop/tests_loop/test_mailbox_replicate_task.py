"""The per-install replicator task: install-task entry, --once round, and a
non-hub install's local store syncing to the relay with a fake git seam."""

import subprocess
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox_peer_transports as mpt
from agentflow_loop import mailbox_replicate_task as task
from agentflow_loop.mailbox import Store


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def clone(tmp_path, remote, name):
    path = tmp_path / name
    git(tmp_path, "clone", "-q", str(remote), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    return path


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    return origin


def test_the_replicate_task_is_an_install_task():
    from agentflow_loop import install_task
    cmd = install_task.server_command("mailbox-replicate")
    assert "AgentFlow Mailbox Replicate" in cmd \
        and "mailbox replicate --every 60" in cmd


def test_store_for_uses_the_local_store_when_no_hub_is_configured(tmp_path):
    block = {"relay": "mailbox-relay"}
    s = SimpleNamespace(hubs=(), token_file="", install="test")
    store = task.store_for(s, block, state_dir=tmp_path)
    assert store.path == tmp_path / "mailbox-local.jsonl"


def test_once_runs_one_round_and_carries_the_backlog(tmp_path, remote):
    """A send that landed only in the local store is carried by the next
    replicate_once pass - the transport coming up mid-test."""
    from agentflow_loop import mailbox_relay as mr
    store = Store(tmp_path / "local.jsonl")
    mail = {"mid": "01HXYZ-one", "from": "claude-cloud",
            "to": "robert-claude-laptop", "text": "queued while down",
            "at": "2026-10-15T00:00:00+00:00", "kind": "fyi"}
    # every transport down: only the local store carried it
    got = mpt.send_any(mail, transports=[mpt.LocalTransport(store)],
                       state_dir=tmp_path)
    assert got["delivered_via"] == ["local"]
    branch = mr.Branch(clone(tmp_path, remote, "w"))
    out = mr.replicate_once(store, branch)
    assert out["published"] == 1 and out["ingested"] == 0
    # and the pending backlog recorded for the send cleared on the round
    from agentflow_loop import mailbox_sync_health
    mailbox_sync_health.note_round(tmp_path, ok=True, outbox=1)
    import json
    data = json.loads((tmp_path / "mail-sync.json").read_text(encoding="utf-8"))
    assert data["pending"] == []


def test_run_once_needs_a_relay(tmp_path):
    block = {"relay": False}
    s_env = {"AGENTFLOW_AGENT": "claude-test", "AGENTFLOW_CONFIG": str(tmp_path / "nope")}
    with pytest.raises(Exception, match="relay"):
        task.run(block, env=s_env, once=True, state_dir=tmp_path)


def test_mailbox_replication_table_loads_through_config_load(tmp_path):
    """[mailbox.replication] parses inside a tmp_path config copy - machine
    values live in the ignored agentflow.toml, never in the repo."""
    from agentflow_loop import config
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir()
    p = tmp_path / "agentflow.toml"
    p.write_text(f"""
[install]
name = "test"
workspace = "{ws.as_posix()}"
state_dir = "{sd.as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
[mailbox]
relay = "mailbox-relay"
[mailbox.replication]
interval_s = 30
stale_min = 5
spool_dir = "C:/tmp/spool"
""", encoding="utf-8")
    s = config.load(p)                                    # must not raise
    assert s.name == "test"
    import tomllib
    block = tomllib.loads(p.read_text(encoding="utf-8"))["mailbox"]
    assert block["replication"]["stale_min"] == 5
    from agentflow_loop import mailbox_sync_health as health
    assert health.stale_minutes(block) == 5
    assert mpt.spool_dir(block) == "C:/tmp/spool"
