"""Signed verify-ledger results: a ledger result counts as merge evidence only when the
install it names signed it.

The hole this closes (docs/plans/2026-12-06-cloud-test-harness-design.md section 2.0,
"the existing hole", filed for H1): `merge_defer._ledger_evidence` turned any `safe`
ledger result into merge evidence when its `install` differed from the requester and the
PR author. `install` is self-declared, and every agent that can push the relay branch can
append a record, so an agent could write a result under another install's name and have
its own claim counted as an independent verify.

The fix uses the install identity keys every peer already has (Relay_Message_Signing,
`directive_queue_mcp.identity`): the serving install signs the whole result record with
its Ed25519 key, and the merging install checks that signature against the published key
for that install name in its own checkout's `docs/identity/` - the directory relay mail is
checked against, which only changes through a merge to main. An unsigned result, a bad
signature, a key for another install name, or an unreadable directory never counts (fail
closed): that head falls back to the other evidence sources (stored lane report, local
verify, peer comment).

This adds no acceptance power: a signed result still passes every check
`_ledger_evidence` already made. Signing never raises and never blocks the append - an
install without a signing key appends an unsigned result, which simply does not count.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

SIG_FIELDS = ("sig", "sigkey")


def payload(rec: dict) -> bytes:
    """The signed bytes: the whole record minus its signature fields, as canonical JSON
    (sorted keys, no spaces), so no field the merge gate reads can change unnoticed."""
    body = {k: v for k, v in rec.items() if k not in SIG_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def sign(rec: dict, settings) -> dict:
    """`rec` plus `sig` and `sigkey` when this install holds the signing key of the
    install the record names; otherwise `rec` unchanged. Never raises."""
    try:
        from directive_queue_mcp import identity
        install = str(rec.get("install") or "")
        state_dir = getattr(settings, "state_dir", None)
        if not install or state_dir is None:
            return rec
        key = identity.paths(Path(state_dir), install).sign_key
        if key is None or not Path(key).exists():
            return rec
        body = {k: v for k, v in rec.items() if k not in SIG_FIELDS}
        return {**body, "sig": identity.sign(payload(body), key), "sigkey": install}
    except Exception as exc:                                         # noqa: BLE001
        log.warning("verify ledger: result left unsigned - %s", exc)
        return rec


def identity_root(seams=None) -> Path:
    """The checkout whose docs/identity holds the published keys: a seam override for
    tests, else the harness's own root (the same directory relay mail is checked against)."""
    root = getattr(seams, "identity_root", None) if seams is not None else None
    if root is not None:
        return Path(root)
    from directive_queue_mcp.mailbox_client import HARNESS_ROOT
    return Path(HARNESS_ROOT)


def verified(rec: dict, root: Path) -> bool:
    """True only when `rec` carries a signature by the install it names (`sigkey ==
    install`) that verifies against one of that install's published keys under `root`.
    Every failure, including an unreadable key directory, is False."""
    try:
        from directive_queue_mcp import identity
        install, signer, sig = (str(rec.get(k) or "") for k in ("install", "sigkey", "sig"))
        if not install or not sig or signer != install:
            return False
        keys = identity.signers(Path(root)).get(install) or []
        data = payload(rec)
        return any(identity.verify(data, sig, key) for key in keys)
    except Exception:                                                # noqa: BLE001
        return False
