"""`agentflow cloud rejoin`: bring a fresh cloud container back into the collective.

docs/directives/Cloud_Rejoin_Bootstrap_Directive.md. Every new claude-cloud container
starts without the parts of the install that live outside git - the gitignored
agentflow.toml, the identity key pair, tailscaled's state, the secrets sealed to it in
docs/notes. The handoff note lists the steps a new session repeats by hand
(docs/notes/2026-10-01-claude-cloud-handoff.md); this command runs them, idempotently:

  1. config      write agentflow.toml from docs/templates/cloud.agentflow.toml
  2. identity    `identity init` when the key pair is missing - never publish
  3. tailscaled  start the userspace-networking daemon when the socket is silent
  4. join        tailnet.join when the node is not logged in
  5. secrets     open each sealed note addressed to this install's current key
  6. mail        one read as <install>-overseer - hub / relay / unreachable
                 (--no-mail skips it and the join's key read: an unattended boot
                 leaves the overseer's unread cursor alone)

Each step reports done, already, skipped (<why>) or needs <who>: <what>; a failed step
never stops the steps after it unless they depend on it. Hermetic by construction:
every external program (tailscaled, the tailscale CLI) is reached only through the
`run` seam (argv -> (code, out)) and mail only through the `mail` seam, so a test
drives the whole command with fakes. Nothing here installs a package, publishes a key,
mints an auth key, prints a secret or contacts a network itself - where a human or
another install must act, the step says `needs <who>: <what>`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

TEMPLATE = Path("docs") / "templates" / "cloud.agentflow.toml"
NOTES = Path("docs") / "notes"
DEFAULT_INSTALL = "claude-cloud"
DEFAULT_HUB = "http://100.64.10.1:8789"
DEFAULT_SOCKET = "/var/run/tailscale/tailscaled.sock"
SOCKS5 = "localhost:1055"
HTTP_PROXY = "localhost:1056"
_SECRET_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class Step:
    """One line of the rejoin report: the step, its verdict, and the why."""
    name: str
    status: str                     # done | already | skipped (<why>) | needs <who>: <what>
    detail: str = ""


def _fwd(path) -> str:
    """Forward-slash paths, the way setup._fwd renders them (Tower bug, 2026-09-21)."""
    return str(path).replace("\\", "/")


def _fill(text: str, values: dict) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def _run(cmd: list[str], *, background: bool = False) -> tuple[int, str]:
    """The real subprocess seam. `background` fires and forgets (the daemon start);
    anything else is request/response, like tailnet._run."""
    if background:
        try:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"),
                             creationflags=_NO_WINDOW)
        except OSError as exc:
            return 1, str(exc)
        return 0, ""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=90,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def status_argv(cfg: dict) -> list[str]:
    """The probe both tailnet steps share: does the daemon answer, and is it logged in."""
    argv = ["tailscale"]
    if cfg.get("socket"):
        argv.append(f"--socket={cfg['socket']}")
    return argv + ["status", "--json"]


def daemon_argv(cfg: dict, state_dir) -> list[str]:
    """The userspace-networking tailscaled the handoff note starts by hand (its C5)."""
    argv = ["tailscaled", "--tun=userspace-networking",
            f"--socks5-server={SOCKS5}",
            f"--outbound-http-proxy-listen={HTTP_PROXY}",
            f"--state={_fwd(Path(state_dir) / 'tailscale' / 'tailscaled.state')}"]
    if cfg.get("socket"):
        argv.append(f"--socket={cfg['socket']}")
    return argv


def _flat(table: dict, prefix: str = "") -> dict:
    """Dotted key -> value, so a config diff names [mailbox] proxy, not 'mailbox'."""
    out = {}
    for key, value in table.items():
        if isinstance(value, dict):
            out.update(_flat(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = value
    return out


def _config_step(config_path: Path, values: dict, template: Path, dry: bool) -> Step:
    if config_path.is_file():
        detail = "exists - never overwritten"
        try:
            current = _flat(tomllib.loads(config_path.read_text(encoding="utf-8")))
            wanted = _flat(tomllib.loads(_fill(template.read_text(encoding="utf-8"), values)))
            diff = sorted(k for k, v in wanted.items() if current.get(k) != v)
            if diff:
                detail += "; differs from the template on " + ", ".join(diff)
        except (OSError, tomllib.TOMLDecodeError):
            detail += "; could not parse it for a diff"
        return Step("config", "already", detail)
    if not template.is_file():
        return Step("config", f"skipped (no template at {template})")
    if dry:
        return Step("config", "skipped (dry run)", f"would write {config_path} from {template}")
    config_path.write_text(_fill(template.read_text(encoding="utf-8"), values),
                           encoding="utf-8")
    return Step("config", "done", f"wrote {config_path} from the committed template")


def _identity_step(install: str, state_dir: Path, dry: bool) -> Step:
    from directive_queue_mcp import identity
    try:
        p = identity.paths(state_dir, install)
    except identity.IdentityError as exc:
        return Step("identity", f"skipped ({exc})")
    if p.key.exists():
        try:
            raw, _ = identity.load_public(p.pub)
            return Step("identity", "already", f"sealing key {identity.fingerprint(raw)}")
        except identity.IdentityError:
            return Step("identity", "already", str(p.key))
    if dry:
        return Step("identity", "skipped (dry run)",
                    f"would `agentflow identity init` under {p.key.parent}")
    try:
        identity.init(state_dir, install)
    except identity.IdentityError as exc:
        return Step("identity", f"skipped (init failed: {exc})")
    return Step("identity", "needs robert: publish the new key",
                "`agentflow identity publish`, then his OK before peers can seal to it")


def _daemon_step(cfg: dict, state_dir: Path, run, dry: bool) -> Step:
    if dry:
        return Step("tailscaled", "skipped (dry run)",
                    "would probe the socket and start the daemon if nothing answers")
    code, _ = run(["tailscaled", "--version"])
    if code != 0:
        return Step("tailscaled", "skipped (no tailscaled binary)",
                    "install it first (the recovery plan's C5); the tailnet steps skip")
    code, _ = run(status_argv(cfg))
    if code == 0:
        return Step("tailscaled", "already", "answers on the socket")
    code, out = run(daemon_argv(cfg, state_dir), background=True)
    if code != 0:
        return Step("tailscaled", f"skipped (start failed: {out.strip()[-150:]})")
    return Step("tailscaled", "done", "started the userspace-networking daemon")


def _join_step(settings, cfg: dict, daemon: Step, run, mail, dry: bool) -> Step:
    if dry:
        return Step("join", "skipped (dry run)",
                    "would check `tailscale status` and call tailnet.join when logged out")
    if daemon.status not in ("done", "already"):
        return Step("join", f"skipped (tailscaled: {daemon.status})")
    code, out = run(status_argv(cfg))
    if code != 0:
        return Step("join", "skipped (daemon not answering yet)",
                    "tailscaled was just started; re-run once it is up")
    state = ""
    try:
        state = str(json.loads(out).get("BackendState") or "")
    except ValueError:
        pass
    if state == "Running":
        return Step("join", "already", "the node is on the tailnet")
    try:
        _via, msgs = mail()
    except Exception as exc:                                    # noqa: BLE001
        return Step("join", "skipped (mail unreadable)", str(exc)[:150])
    from agentflow_loop import tailnet
    try:
        text = tailnet.join(settings, msgs, run=run)
    except tailnet.TailnetError as exc:
        if "no unexpired" in str(exc):
            return Step("join", f"needs laptop: agentflow tailnet mint --for {settings.name}",
                        "needs [tailnet] oauth_client + mint_for on the laptop, "
                        "or a hand-sealed key")
        return Step("join", f"skipped ({exc})")
    return Step("join", "done", text)


def _secrets_steps(repo_root: Path, install: str, state_dir: Path, dry: bool) -> list[Step]:
    """Each *-secret-to-<install>-*.enc.md whose to_fp is this key opens into
    <state_dir>/secrets/<name>; one sealed to a dead key is reported for re-seal,
    never retried (open_envelope would only fail)."""
    from directive_queue_mcp import identity
    notes = sorted((repo_root / NOTES).glob(f"*-secret-to-{install}-*.enc.md"))
    if not notes:
        return [Step("secrets", "already", f"no *-secret-to-{install}-*.enc.md in docs/notes")]
    p = identity.paths(state_dir, install)
    my_fp = None
    if p.pub.exists():
        try:
            my_fp = identity.fingerprint(identity.load_public(p.pub)[0])
        except identity.IdentityError:
            pass
    out = []
    for note in notes:
        try:
            env = identity.read_note(note.read_text(encoding="utf-8"))
        except (OSError, identity.IdentityError) as exc:
            out.append(Step("secrets", f"skipped ({note.name}: {exc})"))
            continue
        name = _SECRET_NAME.sub("-", str(env.get("name") or "secret")).strip("-") or "secret"
        target = state_dir / "secrets" / name
        if my_fp is None:
            out.append(Step("secrets", "skipped (no identity key yet)", note.name))
        elif env.get("to_fp") != my_fp:
            who = str(env.get("from") or "the sender")
            out.append(Step("secrets", f"needs {who}: re-seal {name} to {my_fp}", note.name))
        elif target.exists():
            out.append(Step("secrets", "already", f"{name} is open at {target}"))
        elif dry:
            out.append(Step("secrets", "skipped (dry run)", f"would open {note.name} -> {target}"))
        else:
            try:
                got = identity.open_to_file(env, p.key, target)
            except identity.IdentityError as exc:
                out.append(Step("secrets", f"skipped ({name}: {exc})", note.name))
                continue
            out.append(Step("secrets", "done", f"{name} -> {got}"))
    return out


def _mail_step(install: str, mail, dry: bool, no_mail: bool = False) -> Step:
    if no_mail:
        return Step("mail", "skipped (--no-mail)",
                    "left unread: the overseer's cursor is untouched")
    if dry:
        return Step("mail", "skipped (dry run)", f"would read once as {install}-overseer")
    try:
        via, msgs = mail()
    except Exception as exc:                                    # noqa: BLE001
        return Step("mail", "unreachable", str(exc)[:150])
    return Step("mail", via, f"{len(msgs)} message(s) new")


def _unread_mail(settings):
    """The real mail seam: one read as <install>-overseer through the normal client
    (mailbox_relay.read_any, the same road `agentflow mailbox read` takes)."""
    def read() -> tuple[str, list[dict]]:
        from agentflow_loop import mailbox_relay as mr
        from directive_queue_mcp import mailbox_client
        env = {**os.environ, "AGENTFLOW_AGENT": f"{settings.name}-overseer",
               "AGENTFLOW_CONFIG": str(settings.source)}
        block = mailbox_client.config_block(env)
        s = mailbox_client.settings(env, block=block)
        via, msgs, _notes = mr.read_any(s, block, since=0)
        return via, msgs
    return read


def rejoin(*, repo_root, config_path, install: str = DEFAULT_INSTALL,
           state_dir=None, workspace=None, hub_url: str = DEFAULT_HUB,
           socket: str = DEFAULT_SOCKET, run=None, mail=None, dry_run: bool = False,
           template=None, no_mail: bool = False) -> list[Step]:
    """The six steps, in order. `settings` here is the attribute surface tailnet and
    identity need (name, state_dir, source) - deliberately not config.Settings, so the
    command works on a container whose agentflow.toml does not exist yet."""
    from agentflow_loop import tailnet
    run = run or _run
    repo_root, config_path = Path(repo_root), Path(config_path)
    state_dir = Path(state_dir or f"/root/.agentflow/{install}")
    workspace = Path(workspace or os.environ.get("AGENTFLOW_WORKSPACE")
                     or repo_root.parent)
    settings = SimpleNamespace(name=install, state_dir=state_dir, source=config_path)
    template = Path(template) if template else repo_root / TEMPLATE
    mail = mail or _unread_mail(settings)
    fetched = {}

    def mail_once():
        """Steps 4 and 6 share the one read the directive allows."""
        if no_mail:
            raise RuntimeError("--no-mail")
        if "r" not in fetched:
            fetched["r"] = mail()
        return fetched["r"]

    steps = [
        _config_step(config_path, {"name": install, "state_dir": _fwd(state_dir),
                                   "workspace": _fwd(workspace), "hub_url": hub_url,
                                   "agent": f"{install}-overseer",
                                   "socket": socket}, template, dry_run),
        _identity_step(install, state_dir, dry_run),
    ]
    cfg = tailnet.block(settings)
    daemon = _daemon_step(cfg, state_dir, run, dry_run)
    steps += [daemon, _join_step(settings, cfg, daemon, run, mail_once, dry_run)]
    steps += _secrets_steps(repo_root, install, state_dir, dry_run)
    steps.append(_mail_step(install, mail_once, dry_run, no_mail))
    return steps


def main(args) -> int:
    from agentflow_loop import config
    config_path = Path(os.path.expandvars(
        os.environ.get("AGENTFLOW_CONFIG") or str(config.REPO_ROOT / "agentflow.toml")))
    install, state_dir, workspace = args.install or DEFAULT_INSTALL, None, None
    if config_path.is_file():
        try:
            s = config.load(config_path)
            install, state_dir, workspace = s.name, Path(s.state_dir), Path(s.workspace)
        except config.ConfigError as exc:
            print(f"cloud rejoin: existing {config_path} does not load ({exc}); "
                  "the untouched steps use the defaults")
    steps = rejoin(repo_root=config.REPO_ROOT, config_path=config_path, install=install,
                   state_dir=state_dir, workspace=workspace, dry_run=args.dry_run,
                   no_mail=bool(getattr(args, "no_mail", False)))
    print(f"agentflow cloud rejoin{' (dry run - nothing changed)' if args.dry_run else ''}")
    for step in steps:
        line = f"  {step.name:<12} {step.status}"
        if step.detail:
            line += f"   {step.detail}"
        print(line)
    return 0
