# packages/loop/agentflow_loop/review_clone.py, lines 88-135 as proposed for merge
    if protected is None:
        return {"error": "directive_queue_mcp.config unreadable - cannot check "
                         "the protected list, refusing to clone"}
    if repo in protected:
        return {"error": f"{repo} is a protected repo - it is never cloned"}

    gh = ["gh", "auth", "token"] + (["--user", account] if account else [])
    code, out = seams.run(gh)
    token = out.strip()
    if code != 0 or not token:
        return {"error": f"{' '.join(gh)}: {out or f'exit {code}'}"}
    env = dict(os.environ, GH_TOKEN=token)
    auth = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    url = getattr(seams, "remote_url", None) or f"https://github.com/{owner_repo}.git"

    root = Path(settings.state_dir) / "review-clones"
    stamp = now.strftime(STAMP)
    # The final name needs the resolved sha, so fetch into a staging dir first
    # and rename once it is known. A leftover staging dir still ends in the
    # timestamp, so gc collects it like any other clone.
    staging = root / f"{repo}-fetch-{stamp}"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"error": f"mkdir {root}: {exc}"}

    def git(*args: str, remote: bool = False) -> tuple[int, str]:
        argv = ["git", "-C", str(staging)]
        if remote:                               # -c overrides; never written to disk
            argv += auth
        return seams.run(argv + list(args), env=env if remote else None)

    code, out = seams.run(["git", "init", "-q", str(staging)])
    if code != 0:
        return {"error": f"git init {staging}: {out or f'exit {code}'}"}
    code, out = git("remote", "add", "origin", url)
    if code != 0:
        return _fail(staging, "git remote add origin", out or f"exit {code}")
    code, out = git("fetch", "--depth", "1", "origin", ref, remote=True)
    if code != 0:
        return _fail(staging, f"git fetch --depth 1 origin {ref}", out or f"exit {code}")
    code, out = git("rev-parse", "FETCH_HEAD")
    sha = out.strip()
    if code != 0 or not sha:
        return _fail(staging, "git rev-parse FETCH_HEAD", out or f"exit {code}")
    code, out = git("checkout", "-q", sha)       # detached HEAD: for reading, never committing
    if code != 0:
        return _fail(staging, f"git checkout {sha}", out or f"exit {code}")
