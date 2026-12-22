"""Install identity keys: every install holds one key pair, so a secret travels as ciphertext.

docs/notes/2026-09-24-agent-identity-keys.md (Robert: "How do we teach each agent to build
their own reverse cipher?"). The trick used for the mailbox token - encrypt to the receiver's
public key, send only the ciphertext - becomes a primitive every install has.

- **Keys**: two pairs per install, both under `<state_dir>/identity/`, private halves user-only.
  *Sealing* (secrecy): X25519, `<install>.key` / `<install>.pub`, published on main as
  `docs/identity/<install>.pub`. *Signing* (authenticity, Relay_Message_Signing): Ed25519,
  `<install>.sign.key` / `<install>.sign.pub`, published as the sibling
  `docs/identity/<install>.pub.sign` (a separate file, so an old `parse_pub` never sees a second
  line). Actors on an install share its keys (robert-claude-laptop, devin-laptop and a dispatch
  on the laptop all decrypt and sign with the laptop's): `speaks_for` binds agent names to an
  install, so a message signed by one install cannot pass for another install's agent.
- **Seal / open**: a sealed box from standard parts - a fresh ephemeral X25519 key per message,
  HKDF-SHA256 over the shared secret and both public keys, ChaCha20-Poly1305 over the
  plaintext with the envelope header as associated data. Only the receiver's private key
  opens it; a tampered header or body fails authentication; the envelope carries the
  plaintext's sha256 so the receiver can confirm what arrived.
- **Never printed**: nothing here logs a private key or a plaintext. Creating a key is an
  explicit command (`agentflow identity init`), never a side effect of `doctor --fix` - a
  key is a credential, and doctor's repairs never create one.

`cryptography` arrives through fastmcp (authlib, pyjwt); an install without it gets a clear
error naming the package, never a fallback cipher.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# The pure rules (canonical bytes, speaks-for, the verdict) live in core since
# Core_Extract; speaks_for/verdict/known_peer below supply this module's I/O.
from agentflow_core.domain import identity_rules
from agentflow_core.domain.identity_rules import canonical  # noqa: F401  (re-exported)

ALG ="x25519-hkdf-sha256-chacha20poly1305"
VERSION = 1
PUB_PREFIX = "agentflow-x25519"
SIGN_PUB_PREFIX = "agentflow-ed25519"
SIGN_SUFFIX = ".pub.sign"
ROTATION_SUFFIX = ".rotation.json"
_INFO = b"agentflow-secret-v1"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class IdentityError(ValueError):
    pass


def _crypto():
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import (
            X25519PrivateKey, X25519PublicKey)
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:                    # pragma: no cover - present via fastmcp
        raise IdentityError("identity keys need the `cryptography` package "
                            "(normally installed with fastmcp)") from exc
    return hashes, serialization, X25519PrivateKey, X25519PublicKey, ChaCha20Poly1305, HKDF


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (ValueError, UnicodeError) as exc:
        raise IdentityError(f"not base64: {exc}") from exc


# ---- keys -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Paths:
    key: Path
    pub: Path
    sign_key: Path | None = None
    sign_pub: Path | None = None


def paths(state_dir: Path, install: str) -> Paths:
    if not _NAME_RE.match(install or ""):
        raise IdentityError(f"install name {install!r} must be lowercase letters, digits and dashes")
    base = Path(state_dir) / "identity"
    return Paths(base / f"{install}.key", base / f"{install}.pub",
                 base / f"{install}.sign.key", base / f"{install}.sign.pub")


def _write_private(path: Path, data: str) -> None:
    """Create the file user-only from the first byte (no window where it is readable)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(data)


def pub_line(raw_pub: bytes, install: str) -> str:
    """The one-line public key format: `agentflow-x25519 <base64> <install>`."""
    return f"{PUB_PREFIX} {_b64(raw_pub)} {install}\n"


def parse_pub(text: str) -> tuple[bytes, str]:
    """(raw 32-byte public key, install) from a pub line; IdentityError when malformed."""
    parts = (text or "").strip().split()
    if len(parts) != 3 or parts[0] != PUB_PREFIX:
        raise IdentityError(f"not an {PUB_PREFIX} public key line")
    raw = _unb64(parts[1])
    if len(raw) != 32:
        raise IdentityError("an X25519 public key is 32 bytes")
    return raw, parts[2]


def sign_line(raw_pub: bytes, install: str) -> str:
    """The signing key's one-line format: `agentflow-ed25519 <base64> <install>`."""
    return f"{SIGN_PUB_PREFIX} {_b64(raw_pub)} {install}\n"


def parse_sign_pub(text: str) -> tuple[bytes, str]:
    parts = (text or "").strip().split()
    if len(parts) != 3 or parts[0] != SIGN_PUB_PREFIX:
        raise IdentityError(f"not an {SIGN_PUB_PREFIX} public key line")
    raw = _unb64(parts[1])
    if len(raw) != 32:
        raise IdentityError("an Ed25519 public key is 32 bytes")
    return raw, parts[2]


def _raw_pair(private_cls):
    _, serialization, *_ = _crypto()
    priv = private_cls.generate()
    raw_priv = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                  serialization.NoEncryption())
    raw_pub = priv.public_key().public_bytes(serialization.Encoding.Raw,
                                             serialization.PublicFormat.Raw)
    return raw_priv, raw_pub


def init(state_dir: Path, install: str) -> Paths:
    """Create this install's sealing and signing key pairs. Refuses to overwrite: an existing
    key is identity - replacing it is `rotate`'s job (a later step), never a silent side
    effect. An install from before signing (sealing key only) gets just its signing pair -
    the one upgrade path; a signing key without a sealing key is refused as half an identity."""
    _, _, X25519PrivateKey, *_ = _crypto()
    Ed25519PrivateKey = _ed25519()[0]
    p = paths(state_dir, install)
    if p.sign_key.exists() or p.sign_pub.exists():
        raise IdentityError(f"{p.sign_key} already exists; this install already has a key (both pairs)")
    if p.pub.exists() != p.key.exists():
        raise IdentityError(f"half an identity in {p.key.parent} (a key without its pub); "
                            "fix it by hand before init")
    if not p.key.exists():
        raw_priv, raw_pub = _raw_pair(X25519PrivateKey)
        _write_private(p.key, _b64(raw_priv) + "\n")
        p.pub.write_text(pub_line(raw_pub, install), encoding="ascii")
    raw_priv, raw_pub = _raw_pair(Ed25519PrivateKey)
    _write_private(p.sign_key, _b64(raw_priv) + "\n")
    p.sign_pub.write_text(sign_line(raw_pub, install), encoding="ascii")
    return p


def _ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey, Ed25519PublicKey)
    except ImportError as exc:                    # pragma: no cover - present via fastmcp
        raise IdentityError("signing needs the `cryptography` package") from exc
    return Ed25519PrivateKey, Ed25519PublicKey


def load_public(pub_path: Path) -> tuple[bytes, str]:
    try:
        return parse_pub(Path(pub_path).read_text(encoding="ascii"))
    except OSError as exc:
        raise IdentityError(f"cannot read {pub_path}: {exc}") from exc


def _load_private(key_path: Path):
    _, _, X25519PrivateKey, *_ = _crypto()
    key_path = Path(key_path)
    try:
        if os.name != "nt" and key_path.stat().st_mode & 0o077:
            raise IdentityError(f"{key_path} is readable by others; chmod 600 it first")
        raw = _unb64(key_path.read_text(encoding="ascii").strip())
    except OSError as exc:
        raise IdentityError(f"cannot read {key_path}: {exc}") from exc
    if len(raw) != 32:
        raise IdentityError(f"{key_path} does not hold an X25519 private key")
    return X25519PrivateKey.from_private_bytes(raw)


def load_sign_public(path: Path) -> tuple[bytes, str]:
    try:
        return parse_sign_pub(Path(path).read_text(encoding="ascii"))
    except OSError as exc:
        raise IdentityError(f"cannot read {path}: {exc}") from exc


def sign(data: bytes, sign_key: Path) -> str:
    """The base64 Ed25519 signature of `data` with this install's signing key."""
    Ed25519PrivateKey, _ = _ed25519()
    key_path = Path(sign_key)
    try:
        if os.name != "nt" and key_path.stat().st_mode & 0o077:
            raise IdentityError(f"{key_path} is readable by others; chmod 600 it first")
        raw = _unb64(key_path.read_text(encoding="ascii").strip())
    except OSError as exc:
        raise IdentityError(f"cannot read {key_path}: {exc}") from exc
    if len(raw) != 32:
        raise IdentityError(f"{key_path} does not hold an Ed25519 private key")
    return _b64(Ed25519PrivateKey.from_private_bytes(raw).sign(data))


def verify(data: bytes, sig: str, raw_pub: bytes) -> bool:
    """Does `sig` (base64) sign `data` under this Ed25519 public key? Never raises."""
    from cryptography.exceptions import InvalidSignature
    _, Ed25519PublicKey = _ed25519()
    try:
        Ed25519PublicKey.from_public_bytes(raw_pub).verify(_unb64(str(sig)), data)
        return True
    except (IdentityError, InvalidSignature, ValueError, TypeError):
        return False


def fingerprint(raw_pub: bytes) -> str:
    """A short, stable name for a public key (first 16 hex of its sha256)."""
    return hashlib.sha256(raw_pub).hexdigest()[:16]


# ---- seal / open ----------------------------------------------------------------------------

def _key(shared: bytes, epk: bytes, rpk: bytes) -> bytes:
    hashes, _, _, _, _, HKDF = _crypto()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + rpk,
                info=_INFO).derive(shared)


def _header(env: dict) -> bytes:
    """The authenticated part of an envelope: everything but the ciphertext itself."""
    return json.dumps({k: env[k] for k in sorted(env) if k != "ct"},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def seal(plaintext: bytes, to_pub: bytes, *, to: str, sender: str = "", name: str = "") -> dict:
    """An envelope only the holder of `to_pub`'s private key can open."""
    _, serialization, X25519PrivateKey, X25519PublicKey, ChaCha20Poly1305, _ = _crypto()
    eph = X25519PrivateKey.generate()
    epk = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(to_pub))
    nonce = os.urandom(12)
    env = {"v": VERSION, "alg": ALG, "to": to, "from": sender, "name": name,
           "to_fp": fingerprint(to_pub), "epk": _b64(epk), "nonce": _b64(nonce),
           "sha256": hashlib.sha256(plaintext).hexdigest()}
    env["ct"] = _b64(ChaCha20Poly1305(_key(shared, epk, to_pub)).encrypt(
        nonce, plaintext, _header(env)))
    return env


def _raw_pub(priv) -> bytes:
    _, serialization, *_ = _crypto()
    return priv.public_key().public_bytes(serialization.Encoding.Raw,
                                          serialization.PublicFormat.Raw)


def open_envelope(env: dict, key_path: Path) -> bytes:
    """The plaintext, after authentication and the sha256 check; IdentityError otherwise.
    An envelope sealed to the previous key still opens while rotate() keeps it as
    `<key>.prev` (the overlap window)."""
    _, _, _, X25519PublicKey, ChaCha20Poly1305, _ = _crypto()
    from cryptography.exceptions import InvalidTag
    if not isinstance(env, dict) or env.get("v") != VERSION or env.get("alg") != ALG:
        raise IdentityError("not an agentflow secret envelope this version can open")
    key_path = Path(key_path)
    priv = _load_private(key_path)
    my_pub = _raw_pub(priv)
    if env.get("to_fp") != fingerprint(my_pub):
        prev = Path(str(key_path) + ".prev")
        if prev.is_file():
            prev_priv = _load_private(prev)
            if env.get("to_fp") == fingerprint(_raw_pub(prev_priv)):
                priv, my_pub = prev_priv, _raw_pub(prev_priv)
            else:
                raise IdentityError(f"sealed to key {env.get('to_fp')}, not this install's "
                                    f"{fingerprint(my_pub)}")
        else:
            raise IdentityError(f"sealed to key {env.get('to_fp')}, not this install's "
                                f"{fingerprint(my_pub)}")
    try:
        epk, nonce, ct = _unb64(env["epk"]), _unb64(env["nonce"]), _unb64(env["ct"])
        shared = priv.exchange(X25519PublicKey.from_public_bytes(epk))
        plain = ChaCha20Poly1305(_key(shared, epk, my_pub)).decrypt(nonce, ct, _header(env))
    except (KeyError, ValueError, InvalidTag) as exc:
        raise IdentityError("the envelope does not authenticate (tampered, or not for this key)") \
            from exc
    if hashlib.sha256(plain).hexdigest() != env.get("sha256"):
        raise IdentityError("decrypted, but the sha256 does not match the envelope")
    return plain


# ---- the install's own paths ------------------------------------------------------------

def install_paths(env: dict | None = None) -> Paths | None:
    """This install's key paths from AGENTFLOW_CONFIG ([install] name + state_dir); None
    when unconfigured."""
    from directive_queue_mcp import config
    state_dir = config._state_dir(env)
    name = config.install_name(env)
    if state_dir is None or not name:
        return None
    try:
        return paths(state_dir, name)
    except IdentityError:
        return None


# ---- step 2: a directory of public keys, and secrets as notes -------------------------------
#
# docs/identity/<install>.pub on main is the directory: one pub line per install, committed like
# any note, so every peer can seal to every other with nothing but git. A sealed secret travels
# as a note (docs/notes/<date>-secret-to-<install>-<name>.enc.md) whose one fenced json block is
# the envelope; the receiver opens it into a user-only file and is told where - never shown it.

DIRECTORY = Path("docs") / "identity"


def publish(p: Paths, repo: Path) -> Path:
    """Copy this install's pub line into <repo>/docs/identity/<install>.pub (to be committed),
    and its signing key into the sibling <install>.pub.sign when it has one. Once
    <install>.rotation.json holds records the .pub.sign stays frozen as the chain's
    genesis anchor - the current key is the verified chain tip, so publish() never
    rewrites it (see _chain)."""
    raw, install = load_public(p.pub)
    out = Path(repo) / DIRECTORY / f"{install}.pub"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(pub_line(raw, install), encoding="ascii")
    if p.sign_pub is not None and p.sign_pub.exists() \
            and not _read_rotations(repo, install):
        sraw, _ = load_sign_public(p.sign_pub)
        out.with_name(f"{install}{SIGN_SUFFIX}").write_text(sign_line(sraw, install),
                                                             encoding="ascii")
    return out


# ---- rotation: signed hand-overs with an overlap window --------------------------------
#
# A rotation record in docs/identity/<install>.rotation.json (an append-only JSON list)
# is the proof that a new key belongs to the same install: the OLD private key signs the
# record over the canonical JSON of its other fields. The record carries the new public
# key (`new_pub`, the sign_line text) but not the old one, so the chain verifies only
# while each link's replaced key is recoverable: for later records that is the previous
# record's new_pub; for the FIRST it is the original .pub.sign - which is why the
# directory's .pub.sign keeps the genesis key once a rotation file exists. The chain walk
# and the rotate command itself live in directive_queue_mcp.rotation (this file stays
# under the architecture ratchet's line cap); the names below are the public surface.

def rotation_path(repo: Path, install: str) -> Path:
    return Path(repo) / DIRECTORY / f"{install}{ROTATION_SUFFIX}"


def _read_rotations(repo: Path, install: str) -> list[dict]:
    """The records in docs/identity/<install>.rotation.json; [] when absent, unreadable
    or malformed (a reader never raises - a bad file simply contributes no links)."""
    try:
        data = json.loads(rotation_path(repo, install).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _record_payload(rec: dict) -> bytes:
    """Canonical JSON of a rotation record's signed fields (everything but `sig`)."""
    return json.dumps({k: rec[k] for k in sorted(rec) if k != "sig"},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def rotate(state_dir: Path, install: str, repo: Path, *, sealing: bool = False,
           now: datetime | None = None) -> dict:
    """Smart-Rotate this install's signing key - explicit, never a side effect. Appends a
    record the OLD key signed to docs/identity/<install>.rotation.json, swaps the live key
    files (the retired private key stays as <file>.prev through the overlap), and returns
    the record. `sealing=True` rotates the X25519 pair too. Implementation is
    directive_queue_mcp.rotation.rotate; nothing commits or pushes."""
    from directive_queue_mcp import rotation
    return rotation.rotate(state_dir, install, repo, sealing=sealing, now=now)


def signers(repo: Path, *, overlap_days: int | None = None,
            now: datetime | None = None) -> dict[str, list[bytes]]:
    """{install: [current Ed25519 pub, *retired pubs still inside the overlap window]}
    from <repo>/docs/identity/*.pub.sign and each <install>.rotation.json chain. A
    fingerprint named in <install>.revoked (Smart ID-Key phase C) is dropped wherever it
    would appear, so a revoked key can verify nothing; an install whose every key is
    revoked stays in the map with an empty list - its signed mail fails, never reads as
    unsigned."""
    from directive_queue_mcp import revocation, rotation
    out: dict[str, list[bytes]] = {}
    for f in sorted((Path(repo) / DIRECTORY).glob(f"*{SIGN_SUFFIX}")):
        try:
            raw, install = parse_sign_pub(f.read_text(encoding="ascii"))
        except (OSError, UnicodeDecodeError, IdentityError):
            continue
        if f.name == f"{install}{SIGN_SUFFIX}":
            live, _, _ = rotation._chain(repo, install, raw,
                                         overlap_days=overlap_days, now=now)
            dropped = revocation.revoked(repo, install)
            out[install] = [k for k in live if fingerprint(k) not in dropped]
    return out


def _sign_state(repo: Path, install: str, *, now: datetime | None = None):
    """(live, retired, broken_fp) for one install - None when it has no anchor at all."""
    from directive_queue_mcp import rotation
    anchor = rotation._anchor(repo, install)
    if anchor is None:
        return None
    return rotation._chain(repo, install, anchor, now=now)


# ---- signed messages (relay and hub mail) ----------------------------------------------------

# canonical() lives in agentflow_core.domain.identity_rules (imported above).


def actors(repo: Path, install: str) -> set[str]:
    """The actor names `install` may speak for, from docs/identity/<install>.actors. Missing
    file -> {install} alone (today's `agent == install` floor, never wider than that by
    default - an install that hasn't declared anything grants only its own literal name)."""
    p = Path(repo) / DIRECTORY / f"{install}.actors"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {install} if install else set()
    names = {ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")}
    return names | {install}


def speaks_for(install: str, agent: str, repo: Path | None = None) -> bool:
    """May `install`'s signing key vouch for mail from `agent`? Yes iff `agent` is in the set
    `install` has declared for itself (docs/identity/<install>.actors, always including its own
    literal name) - see actors(). Renaming or adding an actor is a commit to that file, never a
    change here. The rule is identity_rules.speaks_for; this binds where the file is read."""
    def declared(name: str) -> set[str]:
        root = repo
        if root is None:
            from directive_queue_mcp.mailbox_client import HARNESS_ROOT
            root = HARNESS_ROOT
        return actors(root, name)
    return identity_rules.speaks_for(install, agent, declared)


def verdict(msg: dict, known: dict[str, list[bytes]], repo: Path | None = None) -> bool | str:
    """identity_rules.verdict with this module's verify() and speaks_for(repo) - see there
    for the True / False / "unsigned" meanings. Same call shape as before the extraction."""
    return identity_rules.verdict(msg, known, verify,
                                  lambda signer, agent: speaks_for(signer, agent, repo))


def verdict_reason(msg: dict, known: dict[str, list[bytes]],
                   repo: Path | None = None, *, now: datetime | None = None) -> str:
    """A human-readable reason for verdict()'s result - "ok" when True. Never raises; mirrors
    verdict()'s own branches exactly so the two can never disagree. When `repo` is given a
    failing signature is explained further: `key retired <date>` for a key whose overlap
    window ended, `rotation chain broken at <fp>` while the signer's chain has a bad
    link. `now` pins the overlap clock for tests, the same way signers(now=) does."""
    sig, signer = msg.get("sig"), msg.get("sigkey")
    if not sig or not signer:
        return "unsigned: no signature on this message"
    if signer not in known:
        return f"unsigned: no published signing key for {signer!r}"
    data = canonical(msg)
    if not any(verify(data, sig, key) for key in known[signer]):
        if repo is not None:
            from directive_queue_mcp import revocation
            why = revocation.revoked_reason(repo, signer, data, sig)
            if why:
                return why
            state = _sign_state(repo, signer, now=now)
            if state is not None:
                _, retired, broken = state
                for raw, date in retired.values():
                    if verify(data, sig, raw):
                        return f"key retired {date}"
                if broken:
                    return f"rotation chain broken at {broken}"
        return "bad signature: does not authenticate at/from/to/text"
    agent = str(msg.get("from", ""))
    if not speaks_for(signer, agent, repo):
        return f"actor {agent!r} not declared by {signer!r} (docs/identity/{signer}.actors)"
    return "ok"


def known_peer(agent: str, known: dict[str, list[bytes]], repo: Path | None = None) -> bool:
    """Has the install `agent` runs on published a signing key? Then its mail should be signed.
    identity_rules.known_peer with speaks_for(repo) bound."""
    return identity_rules.known_peer(agent, known,
                                     lambda install, name: speaks_for(install, name, repo))


def directory(repo: Path) -> dict[str, bytes]:
    """{install: raw public key} from <repo>/docs/identity/*.pub; unreadable files skipped."""
    out: dict[str, bytes] = {}
    for f in sorted((Path(repo) / DIRECTORY).glob("*.pub")):
        try:
            raw, install = parse_pub(f.read_text(encoding="ascii"))
        except (OSError, UnicodeDecodeError, IdentityError):
            continue
        if install == f.stem:
            out[install] = raw
    return out


def note_text(env: dict) -> str:
    """A sealed envelope as a note: a title, who it is for, the one json block."""
    return (f"# Sealed secret for {env['to']}: {env.get('name') or 'secret'}\n\n"
            f"**For:** {env['to']}. **From:** {env.get('from') or '?'}. Sealed to key "
            f"{env['to_fp']}; only that install's private key opens it:\n"
            f"`agentflow identity open <this file>`.\n\n"
            "```json\n" + json.dumps(env, indent=1, sort_keys=True) + "\n```\n")


def read_note(text: str) -> dict:
    """The envelope from a note (its first ```json block) or from bare json."""
    m = re.search(r"```json\s*\n(.*?)\n```", text or "", re.S)
    try:
        env = json.loads(m.group(1) if m else text)
    except ValueError as exc:
        raise IdentityError("no sealed envelope in that file") from exc
    if not isinstance(env, dict):
        raise IdentityError("no sealed envelope in that file")
    return env


def open_to_file(env: dict, key_path: Path, out: Path) -> Path:
    """Open the envelope into `out`, user-only from the first byte; replaces an older copy."""
    plain = open_envelope(env, key_path)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    try:
        tmp.unlink()
    except OSError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(plain)
    os.replace(tmp, out)
    return out

