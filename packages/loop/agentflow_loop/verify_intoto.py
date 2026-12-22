"""A stored verify report, also written as a DSSE-signed in-toto test-result Statement.

Trial, opt-in (OSS_InToto_Test_Result_Attestation_Directive): `[verify]
intoto_statements = true` writes `<state_dir>/verify/<repo>/<branch>@<sha>.intoto.json`
beside the report save_report just wrote. Default off: nothing is written and nothing
changes. The statement is evidence about the report, never a verdict: a failure to build,
sign or write it is logged once and never touches the report or the run's outcome, and
merge does not read it in this run.

Format (in-toto/attestation, Apache-2.0): Statement `_type`
`https://in-toto.io/Statement/v1`, `predicateType`
`https://in-toto.io/attestation/test-result/v0.1` (a v0.1 predicate inside a v1
Statement), wrapped in a DSSE v1 envelope - payloadType `application/vnd.in-toto+json`,
the signature over PAE("DSSEv1", payloadType, payload) made with the install's Ed25519
signing key (identity.sign), keyid = identity.fingerprint of that key's public half.
Stdlib json/base64 only. No key (no `agentflow identity init`) means no file and one
note - a key is never created here.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
from pathlib import Path

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://in-toto.io/attestation/test-result/v0.1"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
SUFFIX = ".intoto.json"
CONFIG_KEY = "intoto_statements"

_log = logging.getLogger(__name__)
_noted: set[str] = set()
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")


def _note_once(key: str, line: str) -> None:
    """Log `line` the first time `key` comes up in this process - a statement that
    cannot be written every pass must not flood the log."""
    if key in _noted:
        return
    _noted.add(key)
    _log.warning("verify intoto: %s", line)


# ---- config ------------------------------------------------------------------------------

def settings_of(env: dict | None = None) -> tuple[bool, str]:
    """(on, install name) from AGENTFLOW_CONFIG: on only for a literal `true` under
    [verify] intoto_statements. Any missing or unreadable config reads as off."""
    import tomllib
    try:
        from directive_queue_mcp import config as qconfig
        cfg = qconfig._config_path(env)
        if not cfg:
            return False, ""
        with open(cfg, "rb") as handle:
            raw = tomllib.load(handle)
    except Exception:                                            # noqa: BLE001
        return False, ""
    verify = raw.get("verify") if isinstance(raw.get("verify"), dict) else {}
    install = raw.get("install") if isinstance(raw.get("install"), dict) else {}
    return verify.get(CONFIG_KEY) is True, str(install.get("name") or "")


# ---- build -------------------------------------------------------------------------------

def result_of(payload: dict) -> str | None:
    """PASSED / WARNED / FAILED for a suite verdict; None when the suite gave none
    (conflict, queue-timeout, verify-error, inconclusive, resource-kill,
    already_merged, or anything else)."""
    outcome = payload.get("outcome")
    if outcome == "not_safe":
        return "FAILED"
    if outcome != "safe":
        return None
    counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
    try:
        skipped = int(counts.get("skipped", 0) or 0)
    except (TypeError, ValueError):
        skipped = 0
    return "WARNED" if skipped else "PASSED"


def _content(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def statement(repo: str, branch: str, sha: str, payload: dict) -> dict | None:
    """The in-toto test-result Statement for a stored report; None when the report
    carries no suite verdict, is a stale-head run, or has no usable commit sha."""
    result = result_of(payload)
    if result is None or payload.get("head_mismatch") or not _SHA_RE.fullmatch(str(sha)):
        return None
    tier = str(payload.get("tier") or "")
    annotations = {"counts": dict(payload.get("counts") or {})}
    if payload.get("skip_reason"):
        annotations["skip_reason"] = str(payload["skip_reason"])
    config: list[dict] = []
    base = str(payload.get("base") or "")
    if _SHA_RE.fullmatch(base):
        config.append({"name": "merge-base", "digest": {"gitCommit": base}})
    config.append({"name": "tier", "content": _content(tier), "annotations": annotations})
    for key in ("effective_tier", "declared_class"):
        if payload.get(key):
            config.append({"name": key, "content": _content(str(payload[key]))})
    return {
        "_type": STATEMENT_TYPE,
        "subject": [{"name": f"{repo}@{branch}", "digest": {"gitCommit": str(sha)}}],
        "predicateType": PREDICATE_TYPE,
        "predicate": {
            "result": result,
            "configuration": config,
            # AgentFlow keeps counts, not test names: passed/warned stay empty
            "passedTests": [],
            "warnedTests": [],
            "failedTests": [str(t) for t in payload.get("new_failures") or []],
        },
    }


# ---- DSSE --------------------------------------------------------------------------------

def pae(payload_type: str, body: bytes) -> bytes:
    """DSSE v1 Pre-Authentication Encoding: "DSSEv1" SP LEN(type) SP type SP LEN(body) SP body."""
    t = payload_type.encode("utf-8")
    return b"DSSEv1 %d %s %d %s" % (len(t), t, len(body), body)


def envelope(stmt: dict, sign_key: Path, raw_pub: bytes) -> dict:
    """The DSSE envelope for `stmt`, signed with `sign_key`; raises IdentityError when
    the key cannot sign."""
    from directive_queue_mcp import identity
    body = json.dumps(stmt, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = identity.sign(pae(PAYLOAD_TYPE, body), sign_key)
    return {"payloadType": PAYLOAD_TYPE,
            "payload": base64.b64encode(body).decode("ascii"),
            "signatures": [{"keyid": identity.fingerprint(raw_pub), "sig": sig}]}


def _b64decode(text: str) -> bytes:
    """Standard or URL-safe base64 - DSSE verifiers must accept either."""
    text = str(text)
    pad = "=" * (-len(text) % 4)
    if "-" in text or "_" in text:
        return base64.urlsafe_b64decode(text + pad)
    return base64.b64decode(text + pad, validate=True)


# ---- file --------------------------------------------------------------------------------

def statement_path(state_dir: Path, repo: str, branch: str, sha: str) -> Path:
    from agentflow_loop import verify_reports
    report = verify_reports.report_path(state_dir, repo, branch, sha)
    return report.with_name(report.name[:-len(".json")] + SUFFIX)


def write(state_dir: Path, repo: str, branch: str, sha: str, payload: dict,
          install: str) -> Path | None:
    """Build, sign and write the statement; the path, or None when no statement is
    due (no suite verdict) or the install has no signing key. Raises on a signing or
    write failure - maybe_write is the caller that swallows."""
    from directive_queue_mcp import identity
    stmt = statement(repo, branch, sha, payload)
    if stmt is None:
        # a newer save of this sha with no statement: drop the old one, which no longer matches
        statement_path(state_dir, repo, branch, sha).unlink(missing_ok=True)
        return None
    p = identity.paths(state_dir, install)
    if not (p.sign_key and p.sign_key.is_file() and p.sign_pub and p.sign_pub.is_file()):
        _note_once("no-key", f"[verify] {CONFIG_KEY} is on but install {install!r} has "
                   "no signing key; run `agentflow identity init` - no statement written")
        return None
    raw_pub, _ = identity.load_sign_public(p.sign_pub)
    env = envelope(stmt, p.sign_key, raw_pub)
    path = statement_path(state_dir, repo, branch, sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(env, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return path


def maybe_write(state_dir, repo: str, branch: str, sha: str, payload: dict, *,
                env: dict | None = None) -> Path | None:
    """save_report's one call: off unless [verify] intoto_statements = true. Never
    raises - a failure is logged once and the report stands as written."""
    try:
        on, install = settings_of(env)
        if not on or state_dir is None or not isinstance(payload, dict):
            return None
        if not install:
            _note_once("no-install", "no [install] name; no statement written")
            return None
        return write(Path(state_dir), repo, branch, sha, payload, install)
    except Exception as exc:                                     # noqa: BLE001
        _note_once(f"fail:{type(exc).__name__}",
                   f"could not sign or write the statement for {repo}@{sha}: {exc}")
        return None


# ---- verify ------------------------------------------------------------------------------

def check(path, repo, install: str | None = None) -> bool:
    """True only when the envelope at `path` carries an in-toto test-result Statement
    whose PAE signature verifies against a key identity.signers(repo) currently lists
    (for `install` alone when given). A revoked or retired key, a tampered payload or
    an unreadable file is False. Never raises; report-only - merge does not read it."""
    try:
        from directive_queue_mcp import identity
        env = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(env, dict) or env.get("payloadType") != PAYLOAD_TYPE:
            return False
        body = _b64decode(env.get("payload", ""))
        data = pae(PAYLOAD_TYPE, body)
        sigs = [s for s in env.get("signatures") or [] if isinstance(s, dict)]
        known = identity.signers(Path(repo))
        keys = [k for name, ks in known.items()
                if install is None or name == install for k in ks]
        if not any(identity.verify(data, str(s.get("sig", "")), k)
                   for s in sigs for k in keys):
            return False
        stmt = json.loads(body.decode("utf-8"))
        return (isinstance(stmt, dict) and stmt.get("_type") == STATEMENT_TYPE
                and stmt.get("predicateType") == PREDICATE_TYPE)
    except (OSError, ValueError, TypeError, binascii.Error, UnicodeError):
        return False
    except Exception:                                            # noqa: BLE001
        return False
