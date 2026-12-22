"""agentflow cloud rejoin: every step hermetic - a temp checkout, a temp
state_dir, a fake `run` for each subprocess (tailscaled, the tailscale CLI),
a fake mail list and real identity key pairs in tmp_path. No test starts a
daemon or touches a network."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cloud_rejoin, tailnet
from directive_queue_mcp import identity

REPO = Path(__file__).resolve().parents[3]
TEMPLATE = REPO / "docs" / "templates" / "cloud.agentflow.toml"
INSTALL = "claude-cloud"
KEY = "tskey-auth-kXYZ-notarealkey"
SOCKET = "/var/run/tailscale/tailscaled.sock"
HUB = "http://100.64.10.1:8789"


class FakeRun:
    """Records every argv the code would hand a subprocess, and answers for
    tailscaled/tailscale from canned state. `background` marks the daemon start."""
    def __init__(self, *, binary=True, up=False, logged_in=False):
        self.binary, self.up, self.logged_in = binary, up, logged_in
        self.calls = []

    def __call__(self, argv, *, background=False):
        argv = [str(a) for a in argv]
        self.calls.append((argv, background))
        if argv == ["tailscaled", "--version"]:
            return (0, "1.86.2") if self.binary else (1, "tailscaled: command not found")
        if argv[0] == "tailscaled":
            self.up = True
            return 0, ""
        if argv[0] == "tailscale" and "status" in argv:
            if not self.up:
                return 1, "failed to connect to local tailscaled"
            state = "Running" if self.logged_in else "NeedsLogin"
            return 0, json.dumps({"BackendState": state})
        if argv[0] == "tailscale" and "up" in argv:
            self.logged_in = True
            return 0, "Success."
        return 1, f"unexpected argv: {argv}"


@pytest.fixture
def fresh(tmp_path):
    """A fresh container: a bare checkout, an empty state_dir, no agentflow.toml."""
    repo = tmp_path / "repo"
    (repo / "docs" / "notes").mkdir(parents=True)
    return SimpleNamespace(repo=repo, state_dir=tmp_path / "state",
                           config_path=repo / "agentflow.toml",
                           workspace=tmp_path / "work")


def go(fresh, run=None, mail=None, **kw):
    return cloud_rejoin.rejoin(repo_root=fresh.repo, config_path=fresh.config_path,
                               install=INSTALL, state_dir=fresh.state_dir,
                               workspace=fresh.workspace, hub_url=HUB, socket=SOCKET,
                               run=run, mail=mail, template=TEMPLATE, **kw)


def key_mail(state_dir, install=INSTALL):
    """One relay message carrying a tailnet key sealed to this install's pub -
    the exact shape tailnet.envelope_text mints."""
    raw, _ = identity.load_public(identity.paths(state_dir, install).pub)
    env = identity.seal(KEY.encode(), raw, to=install, sender="personal-laptop",
                        name="tailnet-key")
    expires = (datetime.now(timezone.utc) + timedelta(minutes=60)) \
        .isoformat(timespec="seconds")
    text = tailnet.PREFIX + json.dumps({"expires": expires, "envelope": env},
                                       sort_keys=True)
    return [{"id": 7, "from": "personal-laptop", "to": install, "text": text}]


def seal_note(fresh, secret, name, *, pub=None, sender="personal-laptop"):
    """A docs/notes/<date>-secret-to-<install>-<name>.enc.md sealed to `pub`
    (this install's own key by default)."""
    raw = pub or identity.load_public(identity.paths(fresh.state_dir, INSTALL).pub)[0]
    env = identity.seal(secret.encode(), raw, to=INSTALL, sender=sender, name=name)
    note = fresh.repo / "docs" / "notes" / f"2026-10-10-secret-to-{INSTALL}-{name}.enc.md"
    note.write_text(identity.note_text(env), encoding="utf-8")
    return env


def test_a_fresh_container_runs_every_step(fresh):
    steps = go(fresh, run=FakeRun(), mail=lambda: ("relay", []))
    got = {s.name: s.status for s in steps}
    assert got["config"] == "done"
    assert got["identity"] == "needs robert: publish the new key"
    assert got["tailscaled"] == "done"
    assert got["join"] == f"needs laptop: agentflow tailnet mint --for {INSTALL}"
    assert got["secrets"] == "already"
    assert got["mail"] == "relay"

    # the written config is a loadable agentflow.toml carrying the template's parts
    from agentflow_loop import config
    s = config.load(fresh.config_path)
    assert s.name == INSTALL and Path(s.state_dir) == fresh.state_dir
    text = fresh.config_path.read_text(encoding="utf-8")
    assert '"claude/mailbox-relay"' in text and "{{" not in text
    assert identity.paths(fresh.state_dir, INSTALL).key.is_file()


def test_a_second_run_says_already_for_everything(fresh):
    fresh.config_path.write_text("[install]\nname = \"x\"\n", encoding="utf-8")
    identity.init(fresh.state_dir, INSTALL)
    seal_note(fresh, "hub-token-bytes", "mailbox-token")
    (fresh.state_dir / "secrets").mkdir(parents=True)
    (fresh.state_dir / "secrets" / "mailbox-token").write_text("hub-token-bytes",
                                                             encoding="utf-8")
    steps = go(fresh, run=FakeRun(up=True, logged_in=True), mail=lambda: ("hub", []))
    got = {s.name: s.status for s in steps}
    assert got["config"] == "already"
    assert got["identity"] == "already"
    assert got["tailscaled"] == "already"
    assert got["join"] == "already"
    assert got["secrets"] == "already"
    assert got["mail"] == "hub"


def test_an_existing_toml_is_never_overwritten(fresh):
    original = '# hand-tuned\n[install]\nname = "claude-cloud"\n'
    fresh.config_path.write_text(original, encoding="utf-8")
    [config_step] = [s for s in go(fresh, run=FakeRun(), mail=lambda: ("relay", []))
                     if s.name == "config"]
    assert config_step.status == "already" and "differs" in config_step.detail
    assert fresh.config_path.read_text(encoding="utf-8") == original


def test_a_note_sealed_to_a_dead_key_reports_reseal_and_is_never_retried(fresh):
    identity.init(fresh.state_dir, INSTALL)
    other = fresh.state_dir / "old-install"
    identity.init(other, "tower-b")          # a different key stands in for the dead one
    old_pub = identity.load_public(identity.paths(other, "tower-b").pub)[0]
    seal_note(fresh, "hub-token-bytes", "mailbox-token", pub=old_pub)
    steps = go(fresh, run=FakeRun(up=True, logged_in=True), mail=lambda: ("relay", []))
    [secrets] = [s for s in steps if s.name == "secrets"]
    assert secrets.status.startswith("needs personal-laptop: re-seal mailbox-token to ")
    assert not (fresh.state_dir / "secrets").exists()   # mismatched fp: open never tried


def test_no_daemon_binary_skips_the_tailnet_steps_but_opens_secrets_and_reads_mail(fresh):
    identity.init(fresh.state_dir, INSTALL)
    seal_note(fresh, "hub-token-bytes", "mailbox-token")
    run = FakeRun(binary=False)
    steps = go(fresh, run=run, mail=lambda: ("relay", []))
    got = {s.name: s.status for s in steps}
    assert got["tailscaled"] == "skipped (no tailscaled binary)"
    assert got["join"].startswith("skipped (tailscaled:")
    assert got["secrets"] == "done"
    assert (fresh.state_dir / "secrets" / "mailbox-token").read_bytes() == \
        b"hub-token-bytes"
    assert got["mail"] == "relay"
    assert not any(argv[0] == "tailscaled" and argv[1:] != ["--version"]
                   for argv, _bg in run.calls)            # the daemon was never started


def test_dry_run_writes_nothing_and_calls_no_subprocess(fresh):
    run = FakeRun()
    steps = go(fresh, run=run, mail=lambda: ("relay", []), dry_run=True)
    assert run.calls == []
    assert not fresh.config_path.exists()
    assert not (fresh.state_dir / "identity").exists()
    assert not (fresh.state_dir / "secrets").exists()
    got = {s.name: s.status for s in steps}
    assert got["config"] == "skipped (dry run)"
    assert got["identity"] == "skipped (dry run)"
    assert got["tailscaled"] == "skipped (dry run)"
    assert got["join"] == "skipped (dry run)"
    assert got["mail"] == "skipped (dry run)"


def test_the_daemon_and_join_argvs_match_the_fixture(fresh):
    """The fake records what steps 3 and 4 would run: the daemon start is the
    userspace-networking argv the directive fixes, and the join argv is exactly
    tailnet.up_command's - cloud_rejoin passes it through and builds none itself."""
    identity.init(fresh.state_dir, INSTALL)
    run = FakeRun()
    steps = go(fresh, run=run, mail=lambda: ("relay", key_mail(fresh.state_dir)))
    [join_step] = [s for s in steps if s.name == "join"]
    assert join_step.status == "done"

    daemon = next(argv for argv, bg in run.calls
                  if argv[0] == "tailscaled" and bg and argv[1:] != ["--version"])
    assert daemon == [
        "tailscaled", "--tun=userspace-networking", "--socks5-server=localhost:1055",
        "--outbound-http-proxy-listen=localhost:1056",
        f"--state={fresh.state_dir.as_posix()}/tailscale/tailscaled.state",
        f"--socket={SOCKET}"]

    # up_command(cfg, <0600 temp file>, install) unchanged: only the temp path differs
    expected = tailnet.up_command({"socket": SOCKET}, Path("<temp>"), INSTALL)
    [up] = [argv for argv, _bg in run.calls if argv[0] == "tailscale" and "up" in argv]
    assert [a if not a.startswith("--auth-key=file:") else "--auth-key=file:<temp>"
            for a in up] == expected
    assert KEY not in " ".join(up)                      # the key rides a file, never argv


def test_join_reports_needs_laptop_when_no_key_is_in_the_mail(fresh):
    identity.init(fresh.state_dir, INSTALL)
    run = FakeRun()
    steps = go(fresh, run=run, mail=lambda: ("relay", [{"id": 1, "text": "hi"}]))
    [join_step] = [s for s in steps if s.name == "join"]
    assert join_step.status == f"needs laptop: agentflow tailnet mint --for {INSTALL}"
    assert "oauth_client" in join_step.detail
    assert not any("up" in argv for argv, _bg in run.calls if argv[0] == "tailscale")


def test_default_workspace_is_the_checkout_parent_not_root_work(fresh, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_WORKSPACE", raising=False)
    cloud_rejoin.rejoin(repo_root=fresh.repo, config_path=fresh.config_path,
                        install=INSTALL, state_dir=fresh.state_dir, hub_url=HUB,
                        socket=SOCKET, run=FakeRun(), mail=lambda: ("relay", []),
                        template=TEMPLATE)
    import tomllib
    got = tomllib.loads(fresh.config_path.read_text(encoding="utf-8"))
    assert got["install"]["workspace"] == str(fresh.repo.parent).replace("\\", "/")
    assert "/root/work" not in fresh.config_path.read_text(encoding="utf-8")


def test_workspace_env_overrides_the_default(fresh, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTFLOW_WORKSPACE", str(tmp_path / "elsewhere"))
    cloud_rejoin.rejoin(repo_root=fresh.repo, config_path=fresh.config_path,
                        install=INSTALL, state_dir=fresh.state_dir, hub_url=HUB,
                        socket=SOCKET, run=FakeRun(), mail=lambda: ("relay", []),
                        template=TEMPLATE)
    assert str(tmp_path / "elsewhere").replace("\\", "/") in \
        fresh.config_path.read_text(encoding="utf-8")


def test_existing_toml_workspace_is_untouched(fresh):
    original = '[install]\nname = "claude-cloud"\nworkspace = "/keep/me"\n'
    fresh.config_path.write_text(original, encoding="utf-8")
    go(fresh, run=FakeRun(), mail=lambda: ("relay", []))
    assert fresh.config_path.read_text(encoding="utf-8") == original


def test_no_mail_never_calls_the_mail_seam(fresh):
    def boom():
        raise AssertionError("mail must not be read")
    steps = go(fresh, run=FakeRun(), mail=boom, no_mail=True)
    got = {s.name: s.status for s in steps}
    assert got["mail"] == "skipped (--no-mail)"
    assert got["join"].startswith("skipped")          # join needs mail; it must not read


def test_no_mail_in_dry_run_shows_the_skip(fresh):
    got = {s.name: s.status for s in go(fresh, dry_run=True, no_mail=True)}
    assert got["mail"] == "skipped (--no-mail)"


def test_cli_accepts_no_mail():
    import argparse
    from agentflow_loop.cli_commands import cloud
    p = argparse.ArgumentParser()
    cloud.add_parser(p.add_subparsers())
    assert p.parse_args(["cloud", "rejoin", "--no-mail"]).no_mail is True
    assert p.parse_args(["cloud", "rejoin"]).no_mail is False


def test_written_toml_gives_the_mailbox_a_default_identity(fresh):
    go(fresh, run=FakeRun(), mail=lambda: ("relay", []))
    from directive_queue_mcp import mailbox_client
    env = {"AGENTFLOW_CONFIG": str(fresh.config_path)}     # no AGENTFLOW_AGENT / DQ_ACTOR
    s = mailbox_client.settings(env)
    assert s.agent == f"{INSTALL}-overseer"
    assert not any("identity" in p for p in s.problems)
    env["AGENTFLOW_AGENT"] = "someone"
    assert mailbox_client.settings(env).agent == "someone"
