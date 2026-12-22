"""Smart-Revoke: revoking a signing key is a commit to the directory, never a signature.

Phase C of the Smart ID-Key system (Smart_ID_Key_Revoke_Doctor_Directive). A compromised
key can sign its own "rotation" to an attacker's key, so rotation cannot be the answer
to compromise: `agentflow identity revoke <install> --reason "..."` writes
docs/identity/<install>.revoked - a JSON list of {"fp", "revoked_at", "reason"} - and
prints the git commands, the same shape publish() prints. The record is unsigned by
design; a compromised key must never be able to sign its own revocation. Trust comes
from the canonical remote's (rfd62794) history: nothing is revoked until Robert's
commit lands there. The command never commits.

Honoured everywhere keys are verified: identity.signers() drops revoked fingerprints,
rotation._chain() treats a revoked `new_fp` as a broken link (the chain ends there), and
a signature a revoked key made fails with `key revoked <date>: <reason>`
(identity.verdict_reason via revoked_reason below).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import identity
from directive_queue_mcp.identity import IdentityError

REVOKED_SUFFIX = ".revoked"
_FP_RE = re.compile(r"^[0-9a-f]{16}$")     # identity.fingerprint's shape


def revocation_path(repo: Path, install: str) -> Path:
    return Path(repo) / identity.DIRECTORY / f"{install}{REVOKED_SUFFIX}"


def revoked(repo: Path, install: str) -> dict[str, dict]:
    """{fp: {"fp", "revoked_at", "reason"}} from docs/identity/<install>.revoked; {} when
    absent or malformed - a reader never raises, and a bad file revokes nothing."""
    try:
        data = json.loads(revocation_path(repo, install).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, list):
        return {}
    return {rec["fp"]: rec for rec in data
            if isinstance(rec, dict) and _FP_RE.match(str(rec.get("fp", "")))}


def current_fp(repo: Path, install: str) -> str | None:
    """The fingerprint of `install`'s chain tip before the revocation filter - the key
    `identity revoke <install>` targets when --fp is not given. None when the directory
    has no signing key for it."""
    from directive_queue_mcp import rotation
    anchor = rotation._anchor(repo, install)
    if anchor is None:
        return None
    live, _, _ = rotation._chain(repo, install, anchor)
    return identity.fingerprint(live[0]) if live else None


def revoke(repo: Path, install: str, fp: str | None = None, reason: str = "",
           now: datetime | None = None) -> tuple[Path, dict]:
    """Append {fp, revoked_at, reason} to docs/identity/<install>.revoked and return
    (path, record). `fp` defaults to the directory's current chain tip; a fingerprint
    that is not current is still recorded (an old key is revoked too - it simply cannot
    be found signing any more). Nothing is signed and nothing commits."""
    if not identity._NAME_RE.match(install or ""):
        raise IdentityError(f"install name {install!r} must be lowercase letters, "
                            "digits and dashes")
    if not str(reason or "").strip():
        raise IdentityError("--reason is required - a revocation without one "
                            "cannot be explained")
    fp = str(fp or "").strip() or (current_fp(repo, install) or "")
    if not fp:
        raise IdentityError(f"no signing key for {install} in {identity.DIRECTORY} - "
                            "name the fingerprint with --fp")
    if not _FP_RE.match(fp):
        raise IdentityError("--fp is the 16-hex fingerprint `agentflow identity peers` prints")
    if fp in revoked(repo, install):
        raise IdentityError(f"{fp} is already revoked for {install}")
    path = revocation_path(repo, install)
    if path.exists():
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise IdentityError(f"{path} is not valid JSON - fix it by hand") from exc
        if not isinstance(records, list):
            raise IdentityError(f"{path} is not a JSON list - fix it by hand")
    else:
        records = []
    rec = {"fp": fp, "reason": str(reason).strip(),
           "revoked_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
    records.append(rec)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, indent=1) + "\n", encoding="utf-8")
    return path, rec


def _known_keys(repo: Path, install: str) -> list[bytes]:
    """Every raw signing pub the directory mentions for `install`: the .pub.sign anchor
    plus each rotation record's new_pub - valid link or not. Revocation cares which key
    made a signature, not whether the link carrying that key was honest."""
    cands: list[bytes] = []
    f = Path(repo) / identity.DIRECTORY / f"{install}{identity.SIGN_SUFFIX}"
    try:
        raw, name = identity.parse_sign_pub(f.read_text(encoding="ascii"))
        if name == install:
            cands.append(raw)
    except (OSError, UnicodeDecodeError, IdentityError):
        pass
    for rec in identity._read_rotations(repo, install):
        try:
            raw, name = identity.parse_sign_pub(str(rec.get("new_pub", "")))
        except IdentityError:
            continue
        if name == install:
            cands.append(raw)
    return cands


def key_for_fp(repo: Path, install: str, fp: str) -> bytes | None:
    """The raw public key whose fingerprint is `fp`, when the directory carries it
    (anchor or any rotation record's new_pub); None otherwise."""
    for raw in _known_keys(repo, install):
        if identity.fingerprint(raw) == fp:
            return raw
    return None


def revoked_reason(repo: Path, install: str, data: bytes, sig: str) -> str | None:
    """`key revoked <date>: <reason>` when `sig` over `data` verifies under one of
    `install`'s revoked keys; None otherwise. signers() has already dropped the revoked
    fingerprints, so this is the verdict_reason() branch that names WHY a revoked key's
    signature fails."""
    for fp, rec in revoked(repo, install).items():
        raw = key_for_fp(repo, install, fp)
        if raw is None or not identity.verify(data, sig, raw):
            continue
        try:
            day = datetime.fromisoformat(str(rec.get("revoked_at"))).date().isoformat()
        except ValueError:
            day = str(rec.get("revoked_at", ""))
        return f"key revoked {day}: {rec.get('reason', '')}"
    return None
