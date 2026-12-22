"""The deterministic redaction gate for silver rows (spec 2026-09-27-silver-data-security
§3.2, narrowed by Robert 2026-09-27 15:10 to CLIENT data plus credentials). Plain code, no
model. A row either passes with its strings normalised and `redaction` set to RULES_VERSION,
or is quarantined with the reasons; a row is never silently dropped and never silently
edited beyond the three normalisations named here.

Secret VALUES are handled as sha256 fingerprints only: this module never keeps, logs,
prints or returns a secret value, and a fingerprint hit is reported by the variable NAME.
A row whose `data_class` is not one silver._data_class stamps (missing, empty, anything
else) is quarantined too: the gate never exports data whose class it cannot prove.
A candidate shorter than 8 characters is never hashed, so a short secret value cannot be
brute-matched from common substrings.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

RULES_VERSION = "2026-10-01.1"

#: The classes silver._data_class stamps (spec §3.1). Anything else is unproven.
DATA_CLASSES = ("personal", "team")

#: Token shapes. Each pattern is named so the quarantine reason says WHICH kind hit, never
#: the match itself.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github fine-grained token", re.compile(r"\bgithub_pa[t]_[A-Za-z0-9_]{20,}\b")),
    ("openai/anthropic-style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("groq key", re.compile(r"\bgs[k]_[A-Za-z0-9]{20,}\b")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer header", re.compile(r"(?i)\bauthorization:\s*bearer\s+\S{16,}")),
)

_USER_PATH = re.compile(r"(?i)(?:[A-Za-z]:[\\/]|/[a-z]/|/home/|/Users/)Users?[\\/][^\\/\s\"']+")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
#: Tailscale's CGNAT range 100.64.0.0/10.
_TAILNET_IP = re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")


def normalize(text: str) -> str:
    """The three normalisations §3.2 names: user paths -> ~, e-mail addresses ->
    <email>, tailnet IPs -> <tailnet-ip>. Hostnames are per-install and go on the deny-list
    (a hit there quarantines rather than rewrites - the safe direction)."""
    text = _USER_PATH.sub("~", text)
    text = _EMAIL.sub("<email>", text)
    text = _TAILNET_IP.sub("<tailnet-ip>", text)
    return text


def secret_fingerprints(secrets_file) -> dict[str, str]:
    """{NAME: sha256(value)} for every `NAME=value` line in a dotenv-style file. The values
    are hashed on read and discarded; only the hashes live in memory. Missing/unreadable
    file -> {} (the gate then relies on patterns and the deny-list alone, and says so via
    the summary's `fingerprints` count)."""
    out: dict[str, str] = {}
    if not secrets_file:
        return out
    try:
        lines = Path(secrets_file).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip().strip('"').strip("'")
        if sep and name and value and not name.startswith("#"):
            out[name] = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return out


def load_denylist(state_dir) -> tuple[str, ...]:
    """One term per line from <state_dir>/evals/denylist.txt, lower-cased, blank and
    `#` lines skipped. Missing file -> (). The file is per-install and never in git
    (spec §3.2); it holds client names, product names, hostnames, campaign ids."""
    path = Path(state_dir) / "evals" / "denylist.txt"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()
    return tuple(t.strip().lower() for t in lines if t.strip() and not t.lstrip().startswith("#"))


_TOKEN_SPLIT = re.compile(r"[\s\"'=:;,()\[\]{}<>|&]+")


def _strings(value, path: str = "") -> list[tuple[str, str]]:
    """Every string inside a row, with its dotted path, so a reason can name the field."""
    if isinstance(value, str):
        return [(path, value)]
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _strings(v, f"{path}.{k}" if path else str(k))]
    if isinstance(value, (list, tuple)):
        return [p for i, v in enumerate(value) for p in _strings(v, f"{path}[{i}]")]
    return []


def _rewrite(value, fn):
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _rewrite(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_rewrite(v, fn) for v in value]
    if isinstance(value, tuple):
        return tuple(_rewrite(v, fn) for v in value)
    return value


def gate(row: dict, fingerprints: dict[str, str], denylist: tuple[str, ...]
         ) -> tuple[dict | None, list[str]]:
    """(the normalised row with `redaction` set, []) or (None, reasons). Order: the
    data_class stamp, then normalise (so a path or address never masks a token), then
    patterns, then value fingerprints, then the deny-list. Every hit is collected, not
    just the first, so the quarantine record explains the whole row."""
    clean = _rewrite(row, normalize)
    reasons: list[str] = []
    if row.get("data_class") not in DATA_CLASSES:
        reasons.append("unproven data_class")
    by_hash = {h: name for name, h in fingerprints.items()}
    for field, text in _strings(clean):
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                reasons.append(f"secret pattern ({label}) in {field}")
        if by_hash:
            candidates = {text, *_TOKEN_SPLIT.split(text)}
            for cand in candidates:
                if len(cand) >= 8:
                    name = by_hash.get(hashlib.sha256(cand.encode("utf-8")).hexdigest())
                    if name:
                        reasons.append(f"secret value ({name}) in {field}")
        low = text.lower()
        for term in denylist:
            if term in low:
                reasons.append(f"denylist term in {field}")
                break
    if reasons:
        return None, sorted(set(reasons))
    clean["redaction"] = RULES_VERSION
    return clean, []
