"""`agentflow claim-draft`: nobody else starts drafting this directive.

The git-plane mechanisms cover work that exists - `agentflow claim`'s STATUS.md
row, POST /claim's lease server, PR/branch ancestry - but nothing between
"idea" and "file written": two installs drafted
`Scheduled_Task_Priority_Directive.md` on the same day (2026-10-03). This
module closes that gap, mirroring the loop's claim-by-mail rule:

1. **git evidence first.** A filename already on `origin/main`, on an open
   PR's changed-file list, or inside any remote branch's tree is refused -
   no claim supersedes code that exists.
2. **cross-install exclusion by mail.** An unexpired `CLAIMS <file>` mail
   from another actor refuses; this actor's own claim, an expired one, or one
   cancelled by a later `RELEASES <file>` does not. An unreachable mailbox
   warns and the check is skipped - never a silent "all clear".
3. **same-install record.** A live `draft:<file>` lease in
   `<state_dir>/claims.json` (leases.py; `draft` is the one kind allowed past
   MAX_TTL_S, capped at DRAFT_MAX_TTL_S) renews on re-claim; a different
   holder's live lease refuses. Then one CLAIMS mail goes to each
   `[collective] peers` install's `robert-claude-<suffix>` mailbox - the same
   naming `controller_beat.mail_name` gives this install, no hard-coded
   addresses. A failed send warns; the local claim stands.

`--force` skips only the competing-mail refusal (2), recorded on the lease and
in the CLAIMS mail. `--release` drops the lease and mails `RELEASES <file>`.
Claims expire on their own - the lease store drops expired entries on read.

Each claim-draft invocation is its own process, so claims.json exclusion is
the cross-process `leases.file_locked` (an O_EXCL lockfile beside the file),
not the thread lock alone; after the CLAIMS mail lands the claim re-reads the
file under that lock and merges its entry back so a concurrent claim that
saved during the send is never silently overwritten.

Seams (SimpleNamespace, tests inject them):
  git(repo, *args) -> (code, out)        fetch / ls-tree / ls-remote
  gh(repo, *args) -> (code, out)         open-PR evidence; -1 when unavailable
  mail_read(settings) -> list[dict]|None None = unreachable
  mail_send(settings, to, text) -> int   mail id; raises on failure
  now() -> float                         epoch seconds
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import leases
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.draft_claims_advisories import create_advisory, lint_warnings
from agentflow_loop.draft_claims_mail import (
    DEFAULT_HOURS, _actor, _competing_claim, _iso_utc, _mail_read, _mail_send,
    _parse_dt, _stem, _warn_send, live_mail_claims, mail_peers)

DRAFT_KIND = leases.DRAFT_KIND
DIRECTIVES_DIR = "docs/directives"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class DraftClaimError(Exception):
    """A refused claim/release - the CLI prints the message and exits 1."""


def _git(repo, *args) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, timeout=120, stdin=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def _gh(repo, *args) -> tuple[int, str]:
    try:
        r = subprocess.run(["gh", *args], cwd=str(repo), capture_output=True,
                           text=True, timeout=120, stdin=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(git=_git, gh=_gh, mail_read=_mail_read,
                           mail_send=_mail_send, now=time.time)


def norm_filename(name: str) -> str:
    """`Foo` / `Foo_Directive` / `Foo_Directive.md` -> `Foo_Directive.md`;
    DraftClaimError on anything else."""
    base = str(name or "").strip()
    for suffix in ("_Directive.md", ".md", "_directive.md"):
        if base.lower().endswith(suffix.lower()):
            base = base[: -len(suffix)]
            break
    if not _NAME_RE.match(base):
        raise DraftClaimError(f"{name!r} is not a directive filename "
                              "(expected <Name>_Directive.md)")
    return f"{base}_Directive.md"


def _rel_path(filename: str) -> str:
    return f"{DIRECTIVES_DIR}/{filename}"


def _on_main(git, repo: Path, filename: str) -> bool | None:
    """True when origin/main's tree already carries the file; None when git
    couldn't tell (the caller warns and continues, never fails closed on a
    read failure)."""
    try:
        code, out = git(repo, "ls-tree", "--name-only", "origin/main", "--",
                        _rel_path(filename))
    except Exception:                                   # noqa: BLE001
        return None
    return bool(out.strip()) if code == 0 else None


def _on_open_pr(gh, repo: Path, filename: str) -> str | None:
    """'#123' when an open PR changes the file; '' when none does; None when gh
    couldn't answer (unavailable, unauthenticated - the caller warns/skips)."""
    try:
        code, out = gh(repo, "pr", "list", "--state", "open",
                       "--search", _stem(filename),
                       "--json", "number,files", "--limit", "50")
    except Exception:                                   # noqa: BLE001
        return None
    if code != 0:
        return None
    try:
        prs = json.loads(out)
    except ValueError:
        return None
    for pr in prs if isinstance(prs, list) else []:
        paths = [str(f.get("path") or "") for f in pr.get("files") or []]
        if any(p.endswith(filename) for p in paths):
            return f"#{pr.get('number')}"
    return ""


def _remote_branch(git, repo: Path, filename: str) -> str | None:
    """The remote branch name whose tree carries the file; '' when none does;
    None when git couldn't answer. A branch matches the claim when its name
    contains the file's slug (Foo_Bar -> foo-bar or foo_bar)."""
    try:
        code, out = git(repo, "ls-remote", "--heads", "origin")
    except Exception:                                   # noqa: BLE001
        return None
    if code != 0:
        return None
    slug = _stem(filename).replace("_", "-")
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith("refs/heads/"):
            continue
        branch = parts[1][len("refs/heads/"):]
        if slug not in branch.lower().replace("_", "-"):
            continue
        code, listing = git(repo, "ls-tree", "--name-only",
                            f"origin/{branch}", "--", _rel_path(filename))
        if code == 0 and listing.strip():
            return branch
    return ""


def claim(settings, name: str, *, hours: float = DEFAULT_HOURS,
          force: bool = False, repo: Path | None = None,
          seams=None, actor: str | None = None) -> dict:
    """Take `draft:<filename>` + announce CLAIMS mail, or raise DraftClaimError
    naming the evidence (file/PR/branch/mail/lease holder) that refused it."""
    seams = seams or default_seams()
    repo = Path(repo or REPO_ROOT)
    actor = actor or _actor(settings)
    filename = norm_filename(name)
    now = float(seams.now() if callable(seams.now) else time.time())
    warnings: list[str] = []

    try:
        hours = float(hours)
    except (TypeError, ValueError):
        raise DraftClaimError(f"--hours {hours!r} is not a number")
    if hours <= 0:
        raise DraftClaimError("--hours must be positive")
    if hours * 3600 > leases.DRAFT_MAX_TTL_S:
        warnings.append(f"--hours {hours:g} over the draft cap; clamped to "
                        f"{leases.DRAFT_MAX_TTL_S // 3600} h")
        hours = leases.DRAFT_MAX_TTL_S / 3600

    code, out = seams.git(repo, "fetch", "--prune", "origin")
    if code != 0:
        warnings.append(f"git fetch failed ({out or 'no origin'}); the remote "
                        "evidence below may be stale")

    # (a) git evidence - no claim supersedes a file that exists.
    on_main = _on_main(seams.git, repo, filename)
    if on_main is None:
        warnings.append("could not ls-tree origin/main; the main check was skipped")
    elif on_main:
        raise DraftClaimError(f"{filename} already exists on origin/main - "
                              "nobody needs to draft it")
    branch = _remote_branch(seams.git, repo, filename)
    if branch is None:
        warnings.append("git ls-remote failed; the remote-branch check was skipped")
    elif branch:
        raise DraftClaimError(f"{filename} exists on remote branch "
                              f"origin/{branch} - coordinate before re-drafting")
    pr = _on_open_pr(seams.gh, repo, filename)
    if pr is None:
        warnings.append("gh unavailable or failed; the open-PR check was skipped")
    elif pr:
        raise DraftClaimError(f"{filename} changes on open PR {pr} - "
                              "coordinate before re-drafting")

    # (b) the cross-install claim - mail or nothing.
    try:
        messages = seams.mail_read(settings)
    except Exception as exc:                            # noqa: BLE001
        warnings.append(f"mailbox read failed ({exc}); the cross-install "
                        "claim check was skipped")
        messages = None
    if messages is None:
        warnings.append("mailbox unreachable; the cross-install claim check "
                        "was skipped - relying on git evidence and the local file")
        competing = None
    else:
        competing = _competing_claim(messages, filename, actor, now)
    if competing is not None and not force:
        raise DraftClaimError(
            f"{filename} is claimed by {competing['actor']} until "
            f"{_iso_utc(competing['until'])} (mail #{competing['mail_id']}) - "
            "re-run with --force to take it anyway")

    # (c) record, then announce.
    ttl = int(hours * 3600)
    ck = f"{DRAFT_KIND}:{filename}"
    until = now + ttl
    entry = {"kind": DRAFT_KIND, "key": filename, "holder": actor,
             "ttl_s": ttl, "claimed_at": now, "expires_at": until,
             "forced": bool(force)}
    state_dir = Path(settings.state_dir)
    try:
        with leases.locked(state_dir, now=now) as held:
            existing = held.get(ck)
            if existing is not None:
                holder = str(existing.get("holder") or "")
                if holder != actor:
                    raise DraftClaimError(
                        f"{filename} has a live local draft lease held by "
                        f"{holder} until "
                        f"{_iso_utc(float(existing.get('expires_at') or 0))}")
                entry = {**existing, "ttl_s": ttl, "expires_at": until,
                         "forced": bool(force)}
            held[ck] = entry
            if not leases.save(state_dir, held):
                raise DraftClaimError("could not record the draft claim "
                                      f"({leases.claims_path(state_dir)})")
    except TimeoutError as exc:
        raise DraftClaimError(str(exc))
    note = " (forced over a competing claim)" if force and competing else ""
    _warn_send(settings, seams, mail_peers(settings),
               f"CLAIMS {filename} (drafting, {actor}) until {_iso_utc(until)}"
               f" - nobody else start it{note}", warnings)
    # Each claim-draft run is its own process, so the save above is not the
    # last word: a concurrent claim whose load predated our save can land its
    # stale map over ours while the CLAIMS mail was in flight. Re-read under
    # the lock and merge our entry back onto whatever is on disk now - a lost
    # claim is never silent.
    try:
        with leases.locked(state_dir, now=now) as held:
            current = held.get(ck)
            if current is None:
                held[ck] = entry
                if leases.save(state_dir, held):
                    warnings.append("a concurrent claims.json write overwrote "
                                    f"the {filename} claim; recorded again")
                else:
                    warnings.append("a concurrent claims.json write overwrote "
                                    f"the {filename} claim and the re-record "
                                    "failed")
            elif str(current.get("holder")) != actor:
                warnings.append(f"a concurrent claim by {current.get('holder')} "
                                f"overwrote {filename} while the CLAIMS mail "
                                "was in flight; theirs stands")
    except TimeoutError:
        warnings.append("the claims.json lock timed out on the post-send "
                        "re-read; re-run claim-draft to confirm the claim")
    return {"file": filename, "actor": actor, "until": _iso_utc(until),
            "hours": hours, "lease": ck, "forced": bool(force),
            "warnings": warnings,
            "summary": f"claimed {filename} for drafting as {actor} until "
                       f"{_iso_utc(until)} ({hours:g} h)"}


def release(settings, name: str, *, repo: Path | None = None,
            seams=None, actor: str | None = None) -> dict:
    """Drop this actor's `draft:<filename>` lease and mail `RELEASES <file>`."""
    seams = seams or default_seams()
    actor = actor or _actor(settings)
    filename = norm_filename(name)
    now = float(seams.now() if callable(seams.now) else time.time())
    warnings: list[str] = []
    ck = f"{DRAFT_KIND}:{filename}"
    state_dir = Path(settings.state_dir)
    try:
        with leases.locked(state_dir, now=now) as held:
            existing = held.get(ck)
            if existing is None:
                raise DraftClaimError(f"no live draft claim for {filename} "
                                      f"held by {actor}")
            holder = str(existing.get("holder") or "")
            if holder != actor:
                raise DraftClaimError(f"{filename} is claimed by {holder}, "
                                      f"not {actor} - only the holder releases")
            del held[ck]
            if not leases.save(state_dir, held):
                raise DraftClaimError("could not drop the draft claim")
    except TimeoutError as exc:
        raise DraftClaimError(str(exc))
    _warn_send(settings, seams, mail_peers(settings),
               f"RELEASES {filename} ({actor})", warnings)
    # Symmetric to claim()'s re-read: a concurrent writer's stale map landing
    # during the send could resurrect the released key. Same-actor residue is
    # ours to drop; a different holder's claim landed honestly after ours and
    # stands.
    try:
        with leases.locked(state_dir, now=now) as held:
            leftover = held.get(ck)
            if leftover is not None and str(leftover.get("holder")) == actor:
                del held[ck]
                if leases.save(state_dir, held):
                    warnings.append("a concurrent claims.json write resurrected "
                                    f"the {filename} claim; released again")
                else:
                    warnings.append("a concurrent claims.json write resurrected "
                                    f"the {filename} claim and the re-release "
                                    "failed")
    except TimeoutError:
        warnings.append("the claims.json lock timed out on the post-send "
                        "re-read; re-run claim-draft --release to confirm")
    return {"file": filename, "actor": actor, "released": True,
            "warnings": warnings,
            "summary": f"released the draft claim on {filename}"}


def _age_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours = minutes // 60
    days = hours // 24
    if days:
        return f"{days}d" + (f"{hours % 24}h" if hours % 24 else "")
    if hours:
        return f"{hours}h" + (f"{minutes % 60}m" if minutes % 60 else "")
    return f"{minutes}m"


def doctor_checks(settings, seams=None) -> list[tuple[bool, str]]:
    """`agentflow doctor`'s draft-claim row: the live count + oldest age, and
    one warning per live claim whose file still isn't on any remote (it drafted
    nothing visible within its TTL so far)."""
    seams = seams or default_seams()
    try:
        now = float(seams.now() if callable(seams.now) else time.time())
        held = leases.load(Path(settings.state_dir), now=now)
    except Exception:                                   # noqa: BLE001
        return [(True, "draft claims: claims file unreadable - skipped")]
    drafts = [(float(e.get("claimed_at") or now), str(e.get("key") or ""))
              for e in held.values()
              if str(e.get("kind") or "") == DRAFT_KIND]
    if not drafts:
        return [(True, "draft claims: 0 live")]
    oldest = min(at for at, _ in drafts)
    out = [(True, f"draft claims: {len(drafts)} live "
                  f"(oldest {_age_text(now - oldest)})")]
    try:
        code, remotes = seams.git(REPO_ROOT, "ls-remote", "--heads", "origin")
    except Exception:                                   # noqa: BLE001
        code, remotes = -1, ""
    branches = [line.split()[-1][len("refs/heads/"):]
                for line in remotes.splitlines()
                if len(line.split()) == 2] if code == 0 else None
    if branches is None:
        out.append((True, "draft claims: could not reach origin; the "
                          "remote-visibility check was skipped"))
        return out
    for _at, filename in drafts:
        slug = _stem(filename).replace("_", "-")
        candidates = [b for b in branches if slug in b.lower().replace("_", "-")]
        for branch in candidates:
            code, listing = seams.git(REPO_ROOT, "ls-tree", "--name-only",
                                      f"origin/{branch}", "--",
                                      _rel_path(filename))
            if code == 0 and listing.strip():
                break
        else:
            out.append((False, f"draft claim {filename}: no remote branch "
                               "carries it yet"))
    return out
