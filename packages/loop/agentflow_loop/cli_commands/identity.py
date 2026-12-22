"""`agentflow identity`: this install's key pair - init | show | publish |
peers | seal | open | rotate | revoke."""

from pathlib import Path

from ._shared import load_settings

NAME = "identity"


def add_parser(sub) -> None:
    idp = sub.add_parser("identity", help="this install's key pair, for secrets sent as ciphertext: "
                                          "init | show | rotate",
                         description="this install's key pair: init | show | publish | peers | "
                                     "seal | open | rotate. rotate hands the signing key to a "
                                     "new pair and appends a record the old key signed to "
                                     "docs/identity/<name>.rotation.json; mail signed by the "
                                     "retired key still verifies for [identity] "
                                     "rotation_overlap_days (default 7), then fails 'key "
                                     "retired'. revoke writes docs/identity/<install>.revoked "
                                     "- unsigned by design, authoritative only once committed "
                                     "to the canonical remote. Nothing commits or pushes itself.")
    idp.add_argument("identity_cmd",
                     choices=("init", "show", "publish", "peers", "seal", "open", "rotate",
                              "revoke"))
    idp.add_argument("path", nargs="?", default=None,
                     help="seal: the file to seal; open: the sealed note; revoke: the install")
    idp.add_argument("--fp", default=None,
                     help="revoke: the signing fingerprint to revoke (default the directory's "
                          "current chain tip for <install>)")
    idp.add_argument("--reason", default=None,
                     help="revoke: why - required, it becomes part of the verify failure "
                          "('key revoked <date>: <reason>')")
    idp.add_argument("--sealing", action="store_true",
                     help="rotate: also rotate the sealing key; envelopes sealed to the old "
                          "pub still open while its <key>.prev exists")
    idp.add_argument("--to", default=None, help="seal: the install to seal it for")
    idp.add_argument("--name", default=None, help="seal: a short name for the secret")
    idp.add_argument("--out", default=None,
                     help="seal: the note to write (default docs/notes/<date>-secret-to-<to>-"
                          "<name>.enc.md); open: where to put it (default <state_dir>/secrets/<name>)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from directive_queue_mcp import identity
    try:
        if args.identity_cmd == "init":
            had = identity.paths(settings.state_dir, settings.name).key.exists()
            p = identity.init(settings.state_dir, settings.name)
            raw, _ = identity.load_public(p.pub)
            sraw, _ = identity.load_sign_public(p.sign_pub)
            print(("added this install's signing key (its sealing key was already here)"
                   if had else "created this install's sealing and signing key pairs")
                  + f"\n  private: {p.key}, {p.sign_key} (user-only; never share them)"
                  f"\n  public:  {p.pub}, {p.sign_pub}"
                  f"\n  fingerprints: seal {identity.fingerprint(raw)}, "
                  f"sign {identity.fingerprint(sraw)}"
                  "\n  next: `agentflow identity publish` and commit the files")
            return 0
        if args.identity_cmd in ("publish", "peers", "seal", "open", "rotate", "revoke"):
            return _identity_step2(args, settings, identity)
        p = identity.paths(settings.state_dir, settings.name)
        if not p.pub.exists():
            print(f"no key yet for {settings.name} - run `agentflow identity init`")
            return 1
        raw, name = identity.load_public(p.pub)
        print(p.pub.read_text(encoding="ascii").strip())
        print(f"fingerprint {identity.fingerprint(raw)} ({name})")
        return 0
    except identity.IdentityError as exc:
        print(f"identity: {exc}")
        return 1


def _identity_step2(args, settings, identity) -> int:
    """publish | peers | seal | open | rotate | revoke: the public-key directory in this
    checkout (docs/identity) and secrets that travel as sealed notes. Nothing prints a
    secret."""
    import re as _re
    from datetime import date
    from agentflow_loop.config import REPO_ROOT
    if args.identity_cmd == "revoke":
        from directive_queue_mcp import revocation
        if not args.path or not args.reason:
            print("usage: agentflow identity revoke <install> --reason \"why\" [--fp fp]")
            return 2
        path, rec = revocation.revoke(REPO_ROOT, args.path, fp=args.fp,
                                      reason=args.reason)
        print(f"revoked signing key {rec['fp']} for {args.path}\n"
              f"  appended {rec} to {path}\n"
              "  the record is unsigned by design - a compromised key must never sign "
              "its own revocation; trust is the canonical remote's history\n"
              "  commit to main so peers drop the key: git add "
              + path.relative_to(REPO_ROOT).as_posix())
        return 0
    mine = identity.paths(settings.state_dir, settings.name)
    if args.identity_cmd == "publish":
        out = identity.publish(mine, REPO_ROOT)
        files = [out] + [f for f in [out.with_name(out.name + ".sign")] if f.exists()]
        print(f"wrote {', '.join(str(f) for f in files)}\n  commit to main so peers can seal "
              f"secrets to {settings.name} and check its signatures: git add "
              + " ".join(f.relative_to(REPO_ROOT).as_posix() for f in files))
        if len(files) == 1:
            print("  no signing key yet - `agentflow identity init` adds one, then publish again")
        return 0
    if args.identity_cmd == "rotate":
        rec = identity.rotate(settings.state_dir, settings.name, REPO_ROOT,
                              sealing=args.sealing)
        rot = REPO_ROOT / identity.DIRECTORY / f"{settings.name}{identity.ROTATION_SUFFIX}"
        files = [rot]
        if args.sealing:
            files.append(REPO_ROOT / identity.DIRECTORY / f"{settings.name}.pub")
        print(f"rotated {settings.name}'s signing key"
              f"{' and sealing key' if args.sealing else ''}\n"
              f"  {rec['old_fp']} -> {rec['new_fp']} (record signed by the retired key)\n"
              f"  appended to {rot}\n"
              "  the retired key still verifies mail for [identity] rotation_overlap_days "
              "(default 7); the record makes it provably the same install\n"
              "  commit to main so peers see the new key: git add "
              + " ".join(f.relative_to(REPO_ROOT).as_posix() for f in files))
        return 0
    if args.identity_cmd == "peers":
        known = identity.directory(REPO_ROOT)
        signing = identity.signers(REPO_ROOT)
        declared = {f.stem for f in (REPO_ROOT / identity.DIRECTORY).glob("*.actors")}
        for name in sorted(set(known) | declared):
            if name in known:
                sfp = "-"                       # signers()[name][0] is the current key;
                if signing.get(name):           # +N counts keys still inside the overlap
                    sfp = identity.fingerprint(signing[name][0])
                    if len(signing[name]) > 1:
                        sfp += f"+{len(signing[name]) - 1}"
                elif name in signing:           # every key revoked - say so, not "-"
                    sfp = "revoked"
                print(f"{name:<24} seal {identity.fingerprint(known[name])}  sign {sfp}")
            else:
                print(f"{name:<24} (no published key)")
            print(f"{'':<24} actors {', '.join(sorted(identity.actors(REPO_ROOT, name)))}")
        if not known and not declared:
            print("no public keys in docs/identity yet - each install runs "
                  "`agentflow identity publish` and commits the file")
        return 0
    if args.identity_cmd == "seal":
        if not args.to or not args.path:
            print("usage: agentflow identity seal --to <install> <file> [--name n] [--out note]")
            return 2
        known = identity.directory(REPO_ROOT)
        if args.to not in known:
            print(f"no public key for {args.to} in docs/identity (known: "
                  f"{', '.join(known) or 'none'}); pull main, or ask {args.to} to publish")
            return 1
        name = args.name or _re.sub(r"[^a-z0-9-]+", "-", Path(args.path).stem.lower()).strip("-") or "secret"
        env = identity.seal(Path(args.path).read_bytes(), known[args.to], to=args.to,
                            sender=settings.name, name=name)
        out = Path(args.out) if args.out else (
            REPO_ROOT / "docs" / "notes" / f"{date.today().isoformat()}-secret-to-{args.to}-{name}.enc.md")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(identity.note_text(env), encoding="utf-8")
        print(f"sealed {args.path} for {args.to} (key {env['to_fp']}) -> {out}\n"
              "  commit the note; the plaintext never leaves this machine")
        return 0
    if not args.path:
        print("usage: agentflow identity open <sealed note> [--out file]")
        return 2
    env = identity.read_note(Path(args.path).read_text(encoding="utf-8"))
    name = _re.sub(r"[^A-Za-z0-9._-]+", "-", str(env.get("name") or "secret")) or "secret"
    out = identity.open_to_file(env, mine.key,
                                Path(args.out) if args.out else settings.state_dir / "secrets" / name)
    print(f"opened {env.get('name') or 'the secret'} from {env.get('from') or '?'} -> {out} "
          f"(user-only; sha256 matches)")
    return 0
