"""`agentflow publish` - the only path from this install to rfd62794/AgentFlow.

An install can work from a mirror remote (origin) and publish to
rfd62794/AgentFlow only through this one gated, audited, fast-forward-only
tool, instead of pushing `main:main` on every update pass with no drift
check.

Config (agentflow.toml, per install - never required):

    [publish]
    url         = "git@github.com-personal:rfd62794/AgentFlow.git"  # absent = tool off
    remote      = "upstream"     # the fetch-only remote used for drift checks
    gh_user     = "rfd62794"     # optional: push with that account's gh token
    ssh_command = "ssh -i ..."   # optional: GIT_SSH_COMMAND for this tool's push only

The tool fetches `remote` before comparing (the only remote it ever fetches)
and pushes to `url` explicitly - never to the `upstream` remote's own URL,
whose pushurl Robert sets to DISABLED so a plain `git push upstream` always
fails to resolve a transport. A dedicated deploy key or a distinct gh_user
keeps the credential scoped to rfd62794 and inside this tool's invocation.

Every real invocation - pushed, refused, conflicted or errored - appends one
JSON line to <state_dir>/rfd_publish_log.jsonl; `agentflow doctor` prints the
last ten under "rfd62794 publish". `--dry-run` writes nothing and audits
nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import pushing, queue_block_merge, repo_env

LOG_NAME = "rfd_publish_log.jsonl"
DEFAULT_REMOTE = "upstream"
DOCTOR_ENTRIES = 10
# Who a reconcile conflict mails (directive section 4a): the human actor on
# both installs, since the pulse - not an interactive session - owns reconciles.
CONFLICT_MAIL_TO = ("robert-claude-tower", "robert-claude-laptop")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# --- config and the audit log -------------------------------------------------


def publish_cfg(settings) -> dict:
    """The install's [publish] table ({} when unset - the tool is then inert)."""
    return dict(getattr(settings, "publish", None) or {})


def publish_url(settings) -> str:
    return str(publish_cfg(settings).get("url") or "")


def is_rfd_url(url, settings=None) -> bool:
    """A URL that reaches rfd62794's copy - by name, or the configured publish url."""
    text = str(url)
    if "rfd62794" in text.lower():
        return True
    configured = publish_url(settings) if settings is not None else ""
    return bool(configured) and text == configured


def log_path(settings) -> Path:
    return Path(settings.state_dir) / LOG_NAME


def _audit(settings, verb, ref, old_sha, new_sha, result, detail, *, actor,
           now=None) -> dict:
    """One JSONL line per invocation - refusals included. Never fails the caller."""
    rec = {"timestamp": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
           "actor": actor, "verb": verb, "ref": ref,
           "old_sha": old_sha or "", "new_sha": new_sha or "",
           "result": result, "detail": detail}
    try:
        path = log_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    return rec


def recent(settings, n: int = DOCTOR_ENTRIES) -> list[dict]:
    """The audit log's last n entries, oldest first; [] when none exist."""
    try:
        lines = log_path(settings).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def doctor_lines(settings, n: int = DOCTOR_ENTRIES) -> list[str]:
    """The 'rfd62794 publish' section `agentflow doctor` prints."""
    recs = recent(settings, n)
    lines = ["", "rfd62794 publish:"]
    if not recs:
        lines.append("  no publish calls yet")
    for r in recs:
        old = str(r.get("old_sha") or "-")[:10]
        new = str(r.get("new_sha") or "-")[:10]
        lines.append(f"  {r.get('timestamp', '?')}  {r.get('verb', '?')} "
                     f"{r.get('ref', '?')} {old}..{new} {r.get('result', '?')} "
                     f"({r.get('actor', '?')})"
                     + (f" - {r.get('detail')}" if r.get("detail") else ""))
    return lines


# --- the seams ----------------------------------------------------------------


def _run(argv: list, env: dict | None = None) -> tuple[int, str]:
    """One hidden subprocess; (-1, "") when it cannot even start."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=pushing.TIMEOUT_S, stdin=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def _git(repo, *args, env: dict | None = None) -> tuple[int, str]:
    # clean_env is the base: pushes fire the repo's hooks, and a hook's bare
    # python/pytest must not resolve the caller's .venv under `uv run
    # agentflow` (the 2026-10-12 leak); a caller-supplied env overrides it.
    merged = repo_env.clean_env(repo)
    if env:
        merged.update(env)
    return _run(["git", "-C", str(repo), *map(str, args)], env=merged)


def _push(repo, url, refspec, gh_user=None, env_extra=None) -> tuple[bool, str]:
    return pushing.push(repo, url, refspec, gh_user, env_extra=env_extra)


def _push_env(cfg: dict) -> dict | None:
    """GIT_SSH_COMMAND when [publish] ssh_command names the dedicated key."""
    ssh = str(cfg.get("ssh_command") or "")
    return {"GIT_SSH_COMMAND": ssh} if ssh else None


def _call_push(push, repo, url, refspec, gh_user, env_extra):
    """push(repo, url, refspec, gh_user); env_extra rides only when set, so plain
    four-argument seams (test fakes, pushing.push's old callers) keep working."""
    if env_extra:
        return push(repo, url, refspec, gh_user, env_extra=env_extra)
    return push(repo, url, refspec, gh_user)


def _sha(repo, ref, git) -> str:
    code, out = git(repo, "rev-parse", "--verify", ref)
    return out.split()[0] if code == 0 and out.split() else ""


def _is_ancestor(repo, older, newer, git) -> bool:
    code, _ = git(repo, "merge-base", "--is-ancestor", older, newer)
    return code == 0


def _refuse(settings, verb, ref, old, new, detail, *, actor, now, dry_run=False) -> dict:
    if not dry_run:                                # a dry run audits nothing, ever
        _audit(settings, verb, ref, old, new, "refused", detail, actor=actor, now=now)
    return {"ok": False, "result": "refused" if not dry_run else "dry-run",
            "verb": verb, "ref": ref, "old_sha": old, "new_sha": new,
            "detail": ("would refuse - " + detail) if dry_run else detail}


def _fail(settings, verb, ref, old, new, detail, *, actor, now, dry_run=False) -> dict:
    if not dry_run:
        _audit(settings, verb, ref, old, new, "error", detail, actor=actor, now=now)
    return {"ok": False, "result": "error" if not dry_run else "dry-run",
            "verb": verb, "ref": ref, "old_sha": old, "new_sha": new,
            "detail": ("would fail - " + detail) if dry_run else detail}


# --- publish one ref ------------------------------------------------------------


def _publish_ref(repo, settings, verb, src_ref, name, *, dry_run, actor,
                 git, push, now=None, url=None, remote=None, cfg=None,
                 target=None, diverged_hint=None) -> dict:
    """Fast-forward-only publish of `src_ref` to rfd62794's `name` branch.

    `src_ref` is the org side's truth - `origin/main` for main (never the local
    checkout's unpublished work), `refs/heads/<name>` for a branch. The push is
    refused before git ever sees it when the rfd62794 side has commits the org
    side lacks.

    The keyword overrides serve mirror_to (Canonical_Remote item d), which runs
    this same ff-only machine in the other direction: `url`/`remote` name the
    mirror's own URL and remote instead of [publish]'s, `cfg={}` keeps the
    rfd62794-scoped credentials out of a push to the mirror, and `target`/
    `diverged_hint` change only the wording - "rfd62794 already has it" and the
    --reconcile remedy are publish-direction facts a mirror run must not claim.
    """
    cfg = publish_cfg(settings) if cfg is None else cfg
    if url is None:
        url = publish_url(settings)
    remote = remote or str(cfg.get("remote") or DEFAULT_REMOTE)
    target = target or "rfd62794"
    hint = (" - run `agentflow publish --reconcile` (reconcile covers main)"
            if diverged_hint is None else diverged_hint)
    ref = f"refs/heads/{name}"
    if not url:
        return _fail(settings, verb, ref, "", "", "no [publish] url in agentflow.toml",
                     actor=actor, now=now, dry_run=dry_run)
    if not dry_run:
        code, out = git(repo, "fetch", remote)     # the only remote this tool fetches
        if code != 0:
            return _fail(settings, verb, ref, "", "",
                         f"git fetch {remote}: {out or f'exit {code}'}",
                         actor=actor, now=now, dry_run=dry_run)
    old = _sha(repo, f"{remote}/{name}", git)
    new = _sha(repo, src_ref, git)
    if not new:
        return _refuse(settings, verb, ref, old, new, f"nothing at {src_ref} to publish",
                       actor=actor, now=now, dry_run=dry_run)
    refspec = f"{new}:{ref}"
    if old and not _is_ancestor(repo, old, new, git):
        return _refuse(
            settings, verb, ref, old, new,
            f"{remote}/{name} has commits {src_ref} lacks" + hint,
            actor=actor, now=now, dry_run=dry_run)
    if dry_run:
        verdict = "new branch" if not old else \
            ("already in sync" if old == new else "fast-forward")
        return {"ok": True, "result": "dry-run", "verb": verb, "ref": ref,
                "old_sha": old, "new_sha": new,
                "detail": f"would push {new[:10]} -> {ref} on {url}: "
                          f"{old[:10] or '(none)'}..{new[:10]} ({verdict})"}
    if old == new:
        _audit(settings, verb, ref, old, new, "in-sync", f"{target} already has it",
               actor=actor, now=now)
        return {"ok": True, "result": "in-sync", "verb": verb, "ref": ref,
                "old_sha": old, "new_sha": new, "detail": "already in sync"}
    ok, detail = _call_push(push, repo, url, refspec, cfg.get("gh_user"),
                            _push_env(cfg))
    if not ok:
        return _fail(settings, verb, ref, old, new, f"push: {detail}",
                     actor=actor, now=now)
    _audit(settings, verb, ref, old, new, "published", f"{old[:10]}..{new[:10]} -> {url}",
           actor=actor, now=now)
    return {"ok": True, "result": "published", "verb": verb, "ref": ref,
            "old_sha": old, "new_sha": new, "detail": f"{old[:10]}..{new[:10]} -> {url}"}


def publish_main(repo, settings, *, reconcile=False, dry_run=False, actor="cli",
                 git=None, push=None, now=None, src_ref: str = "origin/main") -> dict:
    """`agentflow publish main`: push the mirror copy's main to rfd62794, ff-only.

    reconcile=True is the `publish main --reconcile` spelling of --reconcile.
    `src_ref` is what gets published - `origin/main` for the CLI; auto-update
    passes the canonical tracking ref, or HEAD when rfd62794 IS this checkout's
    canonical remote (its rebased queue commits go out through this audited,
    ff-only leg instead of a raw push).
    """
    git = git or _git
    push = push or _push
    if reconcile:
        return reconcile_main(repo, settings, dry_run=dry_run, actor=actor,
                              git=git, push=push, now=now)
    return _publish_ref(repo, settings, "publish main", src_ref, "main",
                        dry_run=dry_run, actor=actor, git=git, push=push, now=now)


def publish_branch(repo, settings, name: str, *, dry_run=False, actor="cli",
                   git=None, push=None, now=None) -> dict:
    """`agentflow publish branch <name>`: push that one local branch, ff-only."""
    git = git or _git
    push = push or _push
    name = str(name or "").strip()
    if not name:
        return _refuse(settings, "publish branch", "", "", "",
                       "no branch name", actor=actor, now=now, dry_run=dry_run)
    return _publish_ref(repo, settings, "publish branch", f"refs/heads/{name}", name,
                        dry_run=dry_run, actor=actor, git=git, push=push, now=now)


# --- mirror: canonical -> a named remote, one way, ff only ------------------------


def mirror_to(repo, settings, remote_name: str, *, branches: Iterable[str] = (),
              dry_run=False, actor="cli", git=None, push=None, now=None) -> list[dict]:
    """One-way: push local main's canonical-side truth (the tracking ref of this
    checkout's canonical remote - `origin/main` on an install whose origin is
    canonical, never the [publish] rfd62794 url, which is the OTHER direction)
    to `remote_name` (e.g. "forkcopy"), plus every branch in `branches` that
    exists on canonical, ff-only, never forced, never pushing FROM remote_name.

    Mirrors docs/notes/2026-09-24-overseer-done-sweep-and-forkcopy-sync.md's
    manual fix ("Pushed main to forkcopy: 609763f..6c6d9ca (fast-forward)") as a
    repeatable, audited call instead of a one-off hand push. A remote_name this
    checkout has no URL for, a checkout with no canonical remote at all, and a
    push that would not be a fast-forward each refuse per-ref (same
    _refuse/_publish_ref machinery as the publish direction) - one bad ref
    never blocks the others. Returns one result dict per ref attempted, the
    same shape _publish_ref returns.
    """
    git = git or _git
    push = push or _push
    remote_name = str(remote_name or "").strip()
    verb = f"mirror to {remote_name or '?'}"

    def refused(ref: str, detail: str) -> dict:
        return _refuse(settings, verb, ref, "", "", detail,
                       actor=actor, now=now, dry_run=dry_run)

    names = ["main", *(str(b).strip() for b in branches if str(b).strip())]
    if not remote_name:
        return [refused(f"refs/heads/{name}", "no remote name") for name in names]
    code, out = git(repo, "remote", "get-url", remote_name)
    url = out.splitlines()[0].strip() if code == 0 and out.splitlines() else ""
    if not url:
        return [refused(f"refs/heads/{name}", f"remote {remote_name} has no url")
                for name in names]
    # The copy of record on THIS checkout, resolved by account (never by the
    # local name "origin") - the same concept config.canonical_remote_name
    # gives every other remote-aware call. Lazy import, same as _send_mail's.
    from directive_queue_mcp import config as dq_config
    canon = dq_config.canonical_remote_name(Path(repo), Path(repo).name)
    if not canon:
        return [refused(f"refs/heads/{name}",
                        "no canonical remote on this install - nothing to mirror")
                for name in names]
    if canon == remote_name:
        return [refused(f"refs/heads/{name}",
                        f"{remote_name} IS this checkout's canonical remote - "
                        "publishing to it is publish_main/publish_branch's job, "
                        "not the mirror's")
                for name in names]
    if not dry_run:
        git(repo, "fetch", canon)        # best effort; stale reads fail safe below
    results = []
    for name in names:
        results.append(_publish_ref(
            repo, settings, verb, f"{canon}/{name}", name,
            dry_run=dry_run, actor=actor, git=git, push=push, now=now,
            url=url, remote=remote_name, cfg={}, target=remote_name,
            diverged_hint=" - the mirror is ahead of canonical; reconcile on "
                          "canonical first, never force"))
    return results


# --- --reconcile ------------------------------------------------------------------


def _merge_tree(repo, org, rfd, git, env=None) -> tuple[int, str]:
    """`git merge-tree --write-tree <org> <rfd>`: (0, tree oid) on a clean merge,
    nonzero with the conflict report. Plumbing only - HEAD and the working tree
    are never touched; `env` redirects object writes for a true dry run."""
    if env is None:
        # the pulse's git seam (collective._git) takes no env kwarg
        return git(repo, "merge-tree", "--write-tree", org, rfd)
    return git(repo, "merge-tree", "--write-tree", org, rfd, env=env)


def reconcile_main(repo, settings, *, dry_run=False, actor="cli", git=None, push=None,
                   on_conflict=None, now=None) -> dict:
    """`agentflow publish --reconcile`: merge rfd62794 main into org main.

    The merge commit is built by plumbing (merge-tree + commit-tree) with
    parents (origin/main, upstream/main), so pushing it is a fast-forward for
    BOTH remotes and the live checkout's HEAD is never touched - the checkout
    lands the reconciled main through the ordinary ff-only auto-update path.
    origin is pushed first: if rfd62794 refuses, the mirror copy still moved.
    A conflict refuses outright - nothing pushed, nothing left half-merged.
    """
    git = git or _git
    push = push or _push
    cfg = publish_cfg(settings)
    url = publish_url(settings)
    remote = str(cfg.get("remote") or DEFAULT_REMOTE)
    verb, ref = "publish --reconcile", "refs/heads/main"
    if not url:
        return _fail(settings, verb, ref, "", "", "no [publish] url in agentflow.toml",
                     actor=actor, now=now, dry_run=dry_run)
    if not dry_run:
        code, out = git(repo, "fetch", remote)
        if code != 0:
            return _fail(settings, verb, ref, "", "",
                         f"git fetch {remote}: {out or f'exit {code}'}",
                         actor=actor, now=now, dry_run=dry_run)
    org = _sha(repo, "origin/main", git)
    rfd = _sha(repo, f"{remote}/main", git)
    if not org or not rfd:
        return _fail(settings, verb, ref, org, rfd,
                     f"need both origin/main and {remote}/main "
                     f"(got {org[:10] or '?'}, {rfd[:10] or '?'})",
                     actor=actor, now=now, dry_run=dry_run)
    if _is_ancestor(repo, rfd, org, git):
        # rfd62794 is behind or even with the mirror copy: nothing to merge, the
        # reconcile is a plain publish (or already in sync).
        if org == rfd:
            if dry_run:
                return {"ok": True, "result": "dry-run", "verb": verb, "ref": ref,
                        "old_sha": rfd, "new_sha": org,
                        "detail": "in sync - nothing to do"}
            _audit(settings, verb, ref, rfd, org, "in-sync", "already in sync",
                   actor=actor, now=now)
            return {"ok": True, "result": "in-sync", "verb": verb, "ref": ref,
                    "old_sha": rfd, "new_sha": org, "detail": "already in sync"}
        if dry_run:
            return {"ok": True, "result": "dry-run", "verb": verb, "ref": ref,
                    "old_sha": rfd, "new_sha": org,
                    "detail": f"no merge needed - would publish "
                              f"{rfd[:10]}..{org[:10]} -> {url}"}
        ok, detail = _call_push(push, repo, url, f"{org}:{ref}", cfg.get("gh_user"),
                                _push_env(cfg))
        if not ok:
            return _fail(settings, verb, ref, rfd, org, f"push: {detail}",
                         actor=actor, now=now)
        _audit(settings, verb, ref, rfd, org, "published",
               f"{rfd[:10]}..{org[:10]} -> {url}", actor=actor, now=now)
        return {"ok": True, "result": "published", "verb": verb, "ref": ref,
                "old_sha": rfd, "new_sha": org,
                "detail": f"{rfd[:10]}..{org[:10]} -> {url}"}

    if _is_ancestor(repo, org, rfd, git):
        # The mirror copy is strictly behind rfd62794 (e.g. a PR merged there):
        # reconciling is a plain fast-forward mirror of origin. No merge
        # commit - and nothing pushes back to canonical, which already holds
        # the head being mirrored.
        if dry_run:
            return {"ok": True, "result": "dry-run", "verb": verb, "ref": ref,
                    "old_sha": rfd, "new_sha": rfd,
                    "detail": f"would mirror {org[:10]}..{rfd[:10]} -> origin "
                              f"(fast-forward; rfd62794 untouched)"}
        code, out = git(repo, "push", "origin", f"{rfd}:{ref}")
        if code != 0:
            return _fail(settings, verb, ref, rfd, org,
                         f"mirror push origin: {out or f'exit {code}'}",
                         actor=actor, now=now)
        _audit(settings, verb, ref, org, rfd, "mirrored",
               f"{org[:10]}..{rfd[:10]} -> origin (fast-forward)",
               actor=actor, now=now)
        return {"ok": True, "result": "mirrored", "verb": verb, "ref": ref,
                "old_sha": org, "new_sha": rfd,
                "detail": f"{rfd[:10]} -> origin (fast-forward; "
                          f"rfd62794 untouched)"}

    code, out, auto = queue_block_merge.merge_or_resolve(
        repo, org, rfd, git, _merge_tree, dry_run=dry_run, enabled=cfg.get("auto_resolve_queue_block"))
    if code != 0:
        detail = f"merge conflict: {(out or f'exit {code}')[:300]}"
        if dry_run:
            return {"ok": False, "result": "dry-run", "verb": verb, "ref": ref,
                    "old_sha": rfd, "new_sha": org,
                    "detail": f"would refuse - {detail}"}
        _audit(settings, verb, ref, rfd, org, "conflict", detail, actor=actor, now=now)
        if on_conflict is not None:
            try:
                on_conflict(org, rfd, detail)
            except Exception:                                        # noqa: BLE001
                pass                     # the refusal is already audited; mail is best-effort
        return {"ok": False, "result": "conflict", "verb": verb, "ref": ref,
                "old_sha": rfd, "new_sha": org,
                "detail": detail + " - both remotes untouched"}
    tree = out.splitlines()[0].strip() if out.splitlines() else ""
    if not tree:
        return _fail(settings, verb, ref, rfd, org,
                     f"merge-tree gave no tree: {out}", actor=actor, now=now,
                     dry_run=dry_run)
    if dry_run:
        return {"ok": True, "result": "dry-run", "verb": verb, "ref": ref,
                "old_sha": rfd, "new_sha": org,
                "detail": (f"would auto-resolve {', '.join(auto.files)}; " if auto else "")
                          + f"would merge {org[:10]} + {rfd[:10]} (clean), push to "
                            f"origin and {url}"}
    note = f" - auto-resolved queue block in {', '.join(auto.files)}" if auto else ""
    code, out = git(repo, "commit-tree", tree, "-p", org, "-p", rfd, "-m",
                    f"Merge {remote}/main into main (rfd62794 reconcile)" + note)
    merge_sha = out.split()[0] if code == 0 and out.split() else ""
    if not merge_sha:
        return _fail(settings, verb, ref, rfd, org,
                     f"commit-tree: {out or f'exit {code}'}", actor=actor, now=now)
    code, out = git(repo, "push", "origin", f"{merge_sha}:{ref}")
    if code != 0:
        return _fail(settings, verb, ref, rfd, merge_sha,
                     f"push origin: {out or f'exit {code}'}", actor=actor, now=now)
    ok, detail = _call_push(push, repo, url, f"{merge_sha}:{ref}", cfg.get("gh_user"),
                            _push_env(cfg))
    if not ok:
        return _fail(settings, verb, ref, rfd, merge_sha,
                     f"origin moved; push to rfd62794 failed: {detail}",
                     actor=actor, now=now)
    _audit(settings, verb, ref, rfd, merge_sha, "reconciled",
           f"merge {org[:10]} + {rfd[:10]} -> {merge_sha[:10]}, pushed origin + {url}"
           + note, actor=actor, now=now)
    return {"ok": True, "result": "reconciled", "reconciled": merge_sha,
            "verb": verb, "ref": ref, "old_sha": rfd, "new_sha": merge_sha,
            "detail": f"{merge_sha[:10]} pushed to origin and {url}"}


# --- the pulse step (directive section 4a) ------------------------------------


def _send_mail(settings, to: str, text: str, topic: str = "") -> None:
    """One addressed mailbox message - the hub first, the git relay when it's down."""
    from agentflow_loop import mailbox_relay
    from directive_queue_mcp import mailbox_client
    env = dict(os.environ)
    env.setdefault("AGENTFLOW_AGENT", str(getattr(settings, "name", "") or "agentflow"))
    source = getattr(settings, "source", None)
    block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)} if source else {})
    s = mailbox_client.settings(env, block=block)
    mailbox_relay.send_any(s, block, to, text, topic=topic)


def _mail_all(settings, seams, text: str, topic: str = "") -> int:
    """`text` to each of CONFLICT_MAIL_TO (the humans on both installs); the
    count that actually sent - the caller records its dedup state only then."""
    send = getattr(seams, "mail", None) or \
        (lambda to, body, topic_="": _send_mail(settings, to, body, topic_))
    sent = 0
    for who in CONFLICT_MAIL_TO:
        try:
            send(who, text, topic)
            sent += 1
        except Exception as exc:                                 # noqa: BLE001
            from agentflow_loop import tick
            tick._log(settings, f"rfd publish: mail to {who} failed: {exc}")
    return sent


def _conflict_mailer(settings, seams):
    from agentflow_loop import conflict_mail_state
    state_dir = getattr(settings, "state_dir", None)

    def mail(org: str, rfd: str, detail: str) -> None:
        state = conflict_mail_state.state_of(org, rfd, detail)
        if state_dir and conflict_mail_state.already_mailed(state_dir, state):
            return                             # this exact conflict already mailed
        text = (f"{getattr(settings, 'name', '?')}: `agentflow publish --reconcile` hit a "
                f"merge conflict - both remotes untouched. org main {org[:10]}, "
                f"rfd62794 main {rfd[:10]}: {detail}")
        if _mail_all(settings, seams, text, conflict_mail_state.TOPIC) and state_dir:
            conflict_mail_state.record(state_dir, state)
    return mail


def _resolved_notice(settings, seams) -> None:
    """A recorded conflict that no longer stands gets one fyi on the same topic -
    the reader learns it resolved without twelve more identical mails, and
    take() clears the record so a fresh conflict mails fresh."""
    from agentflow_loop import conflict_mail_state
    state_dir = getattr(settings, "state_dir", None)
    prev = conflict_mail_state.take(state_dir) if state_dir else None
    if prev is None:
        return
    text = (f"{getattr(settings, 'name', '?')}: the publish --reconcile conflict is "
            f"resolved - the mains agree again (was org "
            f"{str(prev.get('org') or '?')[:10]}, rfd62794 "
            f"{str(prev.get('upstream') or '?')[:10]})")
    _mail_all(settings, seams, text, conflict_mail_state.TOPIC)


def maybe_reconcile(repo, settings, state: dict, seams, *, now=None,
                    canonical: str | None = None) -> dict | None:
    """The liveness-level reconcile step, called from update.run before the ff.

    None when [publish] url is unset (the tool is off on this install) or the
    fetch/compare fails - neither is an invocation, so neither writes an audit
    line. When origin/main and the rfd62794 remote's main are ahead/behind by
    anything other than 0/0 it runs the reconcile through the tool, which does
    write the line; update.run then fast-forwards this checkout to the
    reconciled main through its ordinary ff-only merge. With `canonical` naming
    the publish remote the reconcile is only ever the mirror catching UP: origin
    ahead of (or diverged from) canonical returns {"mirror_ahead": n} and
    touches neither remote. Conflict mail is
    deduplicated on disk (conflict_mail_state): one mail per conflict tuple,
    one resolved fyi when it clears - the in-memory key that used to forget
    on every restart is gone.
    """
    cfg = publish_cfg(settings)
    if not cfg.get("url"):
        return None
    remote = str(cfg.get("remote") or DEFAULT_REMOTE)
    git = seams.git
    push = getattr(seams, "push", None) or _push
    code, out = git(repo, "fetch", remote)
    if code != 0:
        return {"skipped": f"fetch {remote} failed: {out or code}"}
    code, counts = git(repo, "rev-list", "--left-right", "--count",
                       f"origin/main...{remote}/main")
    if code != 0:
        return {"skipped": f"rev-list failed: {counts or code}"}
    parts = counts.split()
    try:
        ahead, behind = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return {"skipped": f"unreadable ahead/behind: {counts}"}
    if ahead == 0 and behind == 0:
        _resolved_notice(settings, seams)
        return {"skipped": "origin/main and rfd62794 main in sync"}
    if canonical and canonical == remote and ahead > 0:
        # `remote` (rfd62794) is this checkout's CANONICAL copy and origin/main
        # carries commits it lacks: a mirror is never merged into canonical, nor
        # published into it (2026-12-03: origin diverged 32 commits). Only the
        # mirror catching UP (ahead == 0, below) is automatic; this needs a PR
        # on canonical. The caller reports it once.
        return {"skipped": f"origin/main has {ahead} commit(s) {remote}/main lacks and "
                           f"{remote} is canonical - a mirror is never merged or published "
                           "into canonical", "mirror_ahead": ahead, "behind": behind}
    result = reconcile_main(repo, settings,
                            actor=f"{getattr(settings, 'name', 'pulse')}-pulse",
                            git=git, push=push,
                            on_conflict=_conflict_mailer(settings, seams), now=now)
    if result.get("ok"):
        _resolved_notice(settings, seams)
    return result


# --- the CLI ------------------------------------------------------------------


def _render(result: dict) -> str:
    mark = {"published": "ok", "reconciled": "ok", "mirrored": "ok",
            "in-sync": "ok", "dry-run": "dry-run"}.get(
                result.get("result"), "refused")
    return f"{mark}: {result.get('detail', '')}".rstrip()


def cli(settings, args, *, repo=None, git=None, push=None) -> int:
    """`agentflow publish main | branch <name> | --reconcile [--dry-run]`."""
    from agentflow_loop.config import REPO_ROOT
    repo = repo or REPO_ROOT
    ref = getattr(args, "ref", None)
    name = getattr(args, "name", None)
    reconcile = bool(getattr(args, "reconcile", False))
    dry_run = bool(getattr(args, "dry_run", False))
    actor = "cli"
    try:
        from directive_queue_mcp.service import cli_actor
        actor = cli_actor() or "cli"
    except Exception:                                                # noqa: BLE001
        pass
    if name and ref != "branch":
        print("usage: agentflow publish [main | branch <name> | --reconcile] [--dry-run]",
              file=sys.stderr)
        return 2
    if ref == "branch":
        if not name:
            print("usage: agentflow publish branch <name>", file=sys.stderr)
            return 2
        if reconcile:
            print("publish: --reconcile covers main only", file=sys.stderr)
            return 2
        result = publish_branch(repo, settings, name, dry_run=dry_run, actor=actor,
                                git=git, push=push)
    elif reconcile:
        if ref not in (None, "main"):
            print("publish: --reconcile covers main only", file=sys.stderr)
            return 2
        result = reconcile_main(repo, settings, dry_run=dry_run, actor=actor,
                                git=git, push=push)
    elif ref in (None, "main"):
        result = publish_main(repo, settings, dry_run=dry_run, actor=actor,
                              git=git, push=push)
    else:
        print(f"publish: unknown ref {ref!r} - want main, branch <name>, or --reconcile",
              file=sys.stderr)
        return 2
    print(_render(result))
    return 0 if result.get("ok") else 1
