"""Smart-Rotate: a signed hand-over of an install's Ed25519 signing key.

`agentflow identity rotate` - explicit, never a side effect - appends a record to
docs/identity/<install>.rotation.json (an append-only JSON list) whose `sig` the OLD private
key makes over the canonical JSON of the record's other fields. Peers verify the chain from
the directory's original `.pub.sign`, the genesis anchor: a record carries the new key
(`new_pub`) but not the old one, so the first link is only checkable while that file keeps
its original key. The current key is the verified chain tip; a key retired inside
[identity] rotation_overlap_days (default 7) still verifies while peers pull, then fails
with `key retired <date>`. A link that fails verification ends the chain there - every
record from that link on is ignored and verdict_reason() names the broken fingerprint.

`rotate` itself lives here so identity.py stays under the architecture ratchet's 600-line
cap; `identity.rotate` delegates and keeps the public name.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from directive_queue_mcp import identity
from directive_queue_mcp.identity import IdentityError


def _parse_time(text) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _record_key(rec: dict, install: str, prev: bytes) -> bytes | None:
    """The raw key this record introduces, when it is a valid link replacing `prev` -
    its sig verifies against the key it replaces, the fingerprints it claims match the
    keys it carries, and it belongs to `install`. None otherwise."""
    if str(rec.get("install", "")) != install:
        return None
    if str(rec.get("old_fp", "")) != identity.fingerprint(prev):
        return None
    try:
        new_raw, name = identity.parse_sign_pub(str(rec.get("new_pub", "")))
    except IdentityError:
        return None
    if name != install or str(rec.get("new_fp", "")) != identity.fingerprint(new_raw):
        return None
    if _parse_time(rec.get("rotated_at")) is None:
        return None
    if not identity.verify(identity._record_payload(rec), str(rec.get("sig", "")), prev):
        return None
    return new_raw


def _anchor(repo: Path, install: str) -> bytes | None:
    """The genesis signing pub for `install` from its .pub.sign (the chain's anchor)."""
    f = Path(repo) / identity.DIRECTORY / f"{install}{identity.SIGN_SUFFIX}"
    try:
        raw, name = identity.parse_sign_pub(f.read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, IdentityError):
        return None
    return raw if name == install else None


def _chain(repo: Path, install: str, anchor: bytes, *,
           overlap_days: int | None = None,
           now: datetime | None = None) -> tuple[list[bytes], dict[str, tuple[bytes, str]],
                                                 str | None]:
    """Walk the install's rotation chain from `anchor` (its original .pub.sign).

    Returns (live, retired, broken_fp):
    - live[0] is the current key (the verified chain tip, or the anchor when the file
      has no valid records); the rest are keys retired inside the overlap window.
    - retired maps fingerprint -> (raw key, retirement date) for keys past the window.
    - broken_fp is the fingerprint whose record failed verification (the link's
      claimed old_fp), ending the chain there; None when the whole file verified.
      A record whose new_fp is revoked (docs/identity/<install>.revoked) also ends the
      chain, at that revoked fingerprint."""
    from directive_queue_mcp import config, revocation
    if overlap_days is None:
        overlap_days = config.identity_overlap_days()
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=max(1, overlap_days))
    revoked_fps = revocation.revoked(repo, install)
    live = [anchor]
    retired: dict[str, tuple[bytes, str]] = {}
    broken: str | None = None
    prev = anchor
    for rec in identity._read_rotations(repo, install):
        new_raw = _record_key(rec, install, prev)
        if new_raw is None:
            broken = str(rec.get("old_fp") or identity.fingerprint(prev))
            break
        if identity.fingerprint(new_raw) in revoked_fps:
            broken = identity.fingerprint(new_raw)   # a revoked key cannot extend the chain
            break
        at = _parse_time(rec["rotated_at"])
        if at >= cutoff:
            live.append(prev)                                  # inside the overlap window
        else:
            retired[identity.fingerprint(prev)] = (prev, at.date().isoformat())
        prev = new_raw
        live[0] = new_raw
    deduped: list[bytes] = []
    for key in live:
        if key not in deduped:
            deduped.append(key)
    return deduped, retired, broken


def rotate(state_dir: Path, install: str, repo: Path, *, sealing: bool = False,
           now: datetime | None = None) -> dict:
    """Smart-Rotate: an explicit hand-over of this install's signing key, never a side
    effect. The OLD private key signs a record appended to
    docs/identity/<install>.rotation.json attesting its replacement; the new pair goes
    live locally and the retired private key stays as <file>.prev until the overlap
    ends (the next rotate, or a doctor fix, replaces it). Peers accept both keys for
    [identity] rotation_overlap_days (default 7).

    The directory's .pub.sign keeps the ORIGINAL key - the chain's anchor - so the
    record's `new_pub` line is what publishes the new one. The command never commits
    or pushes; it returns the appended record. `sealing=True` also rotates the X25519
    pair; envelopes sealed to the old pub still open while <key>.prev exists.
    `now` only exists so tests can pin rotated_at."""
    _, _, X25519PrivateKey, *_ = identity._crypto()
    Ed25519PrivateKey = identity._ed25519()[0]
    p = identity.paths(state_dir, install)
    if p.sign_key is None or not p.sign_key.exists() \
            or p.sign_pub is None or not p.sign_pub.exists():
        raise IdentityError(f"{install} has no signing key to rotate - "
                            "run `agentflow identity init` first")
    repo = Path(repo)
    anchor_raw = _anchor(repo, install)
    if anchor_raw is None:
        raise IdentityError(f"no {identity.DIRECTORY}/{install}{identity.SIGN_SUFFIX} in this "
                            "repo - run `agentflow identity publish` first so peers can "
                            "anchor the rotation chain")
    old_raw, _ = identity.load_sign_public(p.sign_pub)
    live, _, _ = _chain(repo, install, anchor_raw)
    if live[0] != old_raw:
        raise IdentityError("the local signing key is not the directory's chain tip - "
                            "reconcile docs/identity before rotating again")
    new_priv_raw, new_raw = identity._raw_pair(Ed25519PrivateKey)
    rec = {"install": install, "old_fp": identity.fingerprint(old_raw),
           "new_fp": identity.fingerprint(new_raw),
           "new_pub": identity.sign_line(new_raw, install).strip(),
           "rotated_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
    rec["sig"] = identity.sign(identity._record_payload(rec), p.sign_key)
    rot = identity.rotation_path(repo, install)
    if rot.exists():
        try:
            records = json.loads(rot.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise IdentityError(f"{rot} is not valid JSON - fix it by hand") from exc
        if not isinstance(records, list):
            raise IdentityError(f"{rot} is not a JSON list - fix it by hand")
    else:
        records = []
    records.append(rec)
    rot.write_text(json.dumps(records, indent=1) + "\n", encoding="utf-8")
    os.replace(p.sign_key, Path(str(p.sign_key) + ".prev"))
    identity._write_private(p.sign_key, identity._b64(new_priv_raw) + "\n")
    p.sign_pub.write_text(identity.sign_line(new_raw, install), encoding="ascii")
    if sealing:
        if p.key.exists():
            os.replace(p.key, Path(str(p.key) + ".prev"))
        seal_priv, seal_pub = identity._raw_pair(X25519PrivateKey)
        identity._write_private(p.key, identity._b64(seal_priv) + "\n")
        p.pub.write_text(identity.pub_line(seal_pub, install), encoding="ascii")
    identity.publish(p, repo)
    return rec
