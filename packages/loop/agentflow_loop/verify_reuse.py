"""Result reuse in front of the suite (Async_Work_Fabric phase 1).

`verify` already keys a green on the merged tree (verify_cache). This module
adds the two missing pieces and records what was reused so a reviewer can
audit it (`Report.reuse`, the evidence `suite.reused` field, the lane result's
`reuse_*` fields, the `reused:` render line):

1. **Ledger first.** With `[verify.cache] trust_peers = true`, a local cache
   miss reads the shared relay ledger and ingests its result records into the
   cache (verify_cache.ingest), so a GREEN a trusted peer filed for the same
   merged tree is reused, not re-run. With trust_peers off the relay is never
   fetched or ingested: an untrusted record must not touch the local cache.
2. **Docs-only fast path.** When the diff between the base and the merged tree
   is docs-shaped by the router's own docs-tier allowlist
   (verify_tier._docs_shaped, narrowed by `[verify.router] docs_globs`) minus
   docs/directives/ and any `.txt`, holds only plain added/modified regular
   files (no delete, rename, mode change, symlink or binary), no merge_ready
   HOLD path and no rule or identity file (PROTECTED), and no code or config
   names any of those files (read_by_code), the base's own GREEN for the same
   suite and tier may stand in for the suite. A recipe repo and --force-full
   never take this path (--force-full skips the relay ingest too, and reuses
   only a GREEN this install ran itself, never a peer's already in the cache).

The docs-only path is gated like the router's docs tier: `[verify.reuse]
docs_only = "shadow"` (the default) never reuses - the full suite runs and the
would-be reuse plus the full verdict go to the agreement log
(<state_dir>/verify-reuse-shadow.json, `agreement()`); `"on"` reuses once a
person has read that log; `"off"` does nothing. A reuse still runs every check
a docs-only change can break (DOCS_CHECK_TESTS plus the directive lint), in
the tree's own env.

Fail closed: any doubt (an unreadable diff, a git error, no base GREEN, a file
a test or the code names, a missing docs check) is a miss and the full suite
runs. Only `full`-tier runs take the docs-only path, and a reuse of either kind
is never re-recorded into the cache (verify() skips record(), ingest skips a
docs-only result): the cache holds only real runs.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import lint_scope, merge_ready, verify_cache, verify_tier

MODES = ("shadow", "on", "off")
# Never docs-only, though DOCS_GLOBS lists it: tests read this folder
# (test_sandbox globs every directive through sandbox.refused_commands,
# tests_agents/test_runner runs queue_snapshot over it).
EXCLUDED_PREFIXES = ("docs/directives/",)
_PLAIN_MODE = "100644"                   # a regular, non-executable file
# Root rule and identity files: never docs-only, whatever a glob says.
PROTECTED_NAMES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
PROTECTED_PREFIXES = ("docs/identity/", "docs/decisions/")
# Notes the code reads by glob, not by name (cloud_rejoin opens each
# docs/notes/*-secret-to-<install>-*.enc.md), so read_by_code cannot see them.
CODE_READ_GLOBS = ("*-secret-to-*.enc.md",)
# Files whose text could name (read) a changed doc.
CODE_GLOBS = ("*.py", "*.toml", "*.json", "*.yaml", "*.yml", "*.cfg", "*.ini",
              "*.sh", "*.ps1")
# The suite checks a docs-only diff can still turn red: tests that sweep every
# real directive, the roadmap, the decisions register, every markdown link and
# the docs the code documents. A reuse runs all of them in the tree; a tree
# missing any of them is a miss.
DOCS_CHECK_TESTS = (
    ("packages/queue/tests_queue/test_sandbox.py::"
     "test_every_directive_in_docs_directives_passes_the_command_gate"),
    "packages/loop/tests_loop/test_agy_pilot.py",
    "packages/loop/tests_loop/test_directive_text.py",
    "packages/loop/tests_loop/test_directive_lint_baseline.py",
    "packages/board/tests_board/test_roadmap.py",
    "packages/loop/tests_loop/test_roadmap_m7.py",
    "packages/loop/tests_loop/test_roadmap_exit.py",
    "packages/loop/tests_loop/test_idle_by_default.py",
    "packages/loop/tests_loop/test_docs_quickstart.py",
    "packages/loop/tests_loop/test_docs_links.py",
)
DOCS_CHECK_CMD = "uv run pytest -q -p no:cacheprovider -rfEs"
SHADOW_FILE = "verify-reuse-shadow.json"
SHADOW_KEEP = 200
LINT_TIMEOUT_S = 900
CHECK_TIMEOUT_S = 900


def _verify_cfg(settings, table: str) -> dict:
    raw = getattr(settings, "verify", None)
    cfg = raw.get(table) if isinstance(raw, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def docs_mode(settings) -> str:
    """`[verify.reuse] docs_only`: shadow (default), on or off; anything
    unrecognized reads `shadow` - doubt never turns a reuse on."""
    mode = _verify_cfg(settings, "reuse").get("docs_only")
    return mode if mode in MODES else "shadow"


def protected(path: str) -> bool:
    """A root rule or identity file (AGENTS.md, CLAUDE.md, RULES*, anything under
    docs/identity/ or the docs/decisions register)."""
    p = str(path).strip().replace("\\", "/")
    name = posixpath.basename(p)
    return name in PROTECTED_NAMES or name.upper().startswith("RULES") \
        or p.startswith(PROTECTED_PREFIXES)


def docs_only_shaped(path: str, globs=None) -> bool:
    """The router's docs-tier allowlist (verify_tier._docs_shaped, `runtime_doc`
    excluded), `.md` only (a `.txt` such as requirements.txt is never prose),
    minus EXCLUDED_PREFIXES (docs/directives/), PROTECTED files and the
    notes the code reads by glob (CODE_READ_GLOBS)."""
    p = str(path).strip().replace("\\", "/")
    name = posixpath.basename(p)
    return p.endswith(".md") and not p.startswith(EXCLUDED_PREFIXES) \
        and not any(fnmatch.fnmatchcase(name, g) for g in CODE_READ_GLOBS) \
        and verify_tier._docs_shaped(p, globs) and not protected(p)


def read_by_code(git, tree, files) -> list[str]:
    """The changed files whose basename any code/config file in `tree` names
    (a test that reads a doc, a loader for it), from ONE `git grep` with an
    `-e` per name. An error other than "no match" counts every file as read:
    doubt resolves to full."""
    names = sorted({posixpath.basename(f) for f in files})
    if not names:
        return []
    pats = [a for n in names for a in ("-e", n)]
    code, out = git(tree, "grep", "-h", "-F", *pats, "--", *CODE_GLOBS)
    if code == 1:
        return []                          # no code names any of them
    if code != 0:
        return names                       # could not tell
    lines = out.splitlines()
    return [n for n in names if any(n in ln for ln in lines)] or names


def _raw_diff(git, repo_root, base_sha: str, merged_tree: str):
    """(files, why_not) from one `git diff --raw --numstat --no-renames`: only
    plain added or modified regular files qualify. A delete or rename (the
    delete + add it is), a mode change, a symlink or submodule, a binary file or
    a path git had to quote is a doubt, and doubt runs the full suite."""
    code, out = git(repo_root, "diff", "--raw", "--numstat", "--no-renames",
                    base_sha, merged_tree)
    if code != 0:
        return None, "diff unreadable"
    files = []
    for ln in out.splitlines():
        if not ln.strip():
            continue
        if ln.startswith(":"):
            meta, _, path = ln.partition("\t")
            parts = meta[1:].split()
            if len(parts) < 5 or not path or path.startswith('"'):
                return None, f"unreadable diff line: {ln[:80]}"
            old, new, status = parts[0], parts[1], parts[4]
            if status not in ("A", "M") or new != _PLAIN_MODE \
                    or (status == "M" and old != new) \
                    or (status == "A" and old != "000000"):
                return None, f"not a plain text edit ({status} {old}->{new}): {path}"
            files.append(path)
        else:
            cols = ln.split("\t")
            if len(cols) < 3 or cols[0] == "-" or cols[1] == "-":
                return None, f"binary or unreadable: {cols[-1]}"
    return files, ""


def docs_only(git, repo_root, tree, base_sha: str, merged_tree: str, globs=None):
    """(files, why_not): `files` is the diff base -> merged tree (renames as
    the delete + add they are) when it is docs-only, else None and why not."""
    files, why = _raw_diff(git, repo_root, base_sha, merged_tree)
    if files is None:
        return None, why
    if not files:
        return None, "diff unreadable or empty"
    other = [f for f in files if not docs_only_shaped(f, globs)]
    if other:
        return None, f"not docs-shaped: {other[0]}"
    if merge_ready.hold_reason(list(files)):
        return None, "touches a held path"
    named = read_by_code(git, tree, files)
    if named:
        return None, f"named by code or tests: {named[0]}"
    return files, ""


def _state_dir(state_dir):
    if state_dir:
        return Path(state_dir)
    try:
        from agentflow_loop import evidence
        return evidence.default_state_dir()
    except Exception:                                                    # noqa: BLE001
        return None


def ingest_relay(git, repo_root, remote: str, sd, settings) -> int:
    """Ledger result records from the relay branch into the cache (the
    cross-host read) - only with the cache on AND trust_peers on. Never
    raises; 0 when off or when the relay is unreadable."""
    cfg = verify_cache._cfg(settings)
    if not (cfg["enabled"] and cfg["trust_peers"]):
        return 0
    try:
        from agentflow_loop import verify_lookup as vl
        git(repo_root, "fetch", "-q", remote, vl.DEFAULT_RELAY)
        code, text = git(repo_root, "show", f"{remote}/{vl.DEFAULT_RELAY}:{vl.REQUESTS_PATH}")
        if code != 0:
            return 0
        return verify_cache.ingest_records(sd, vl.parse(text), settings=settings)
    except Exception:                                                    # noqa: BLE001
        return 0


def _tree_hit(rep, hit) -> None:
    by, at = str(hit.get("by") or "?"), str(hit.get("at") or "?")
    rep.reuse = {"kind": "tree",
                 "reason": f"tree-hit: reused GREEN for merged tree "
                           f"{rep.merged_tree[:7]} ({rep.tier}; by {by} at {at})",
                 "tree": rep.merged_tree}


def missing_checks(tree) -> list[str]:
    """DOCS_CHECK_TESTS files absent from `tree` (another repo's layout)."""
    root = Path(tree)
    return [t.split("::")[0] for t in DOCS_CHECK_TESTS
            if not (root / t.split("::")[0]).is_file()]


def find(rep, seams, repo_root, tree, state_dir, settings, remote, tier, *,
         recipe=None, force_full: bool = False):
    """(cache hit, docs-only reuse) for this run; (None, None) = run the
    suite. A tree hit is stamped on `rep.reuse` here; a docs-only reuse is
    returned for apply() (mode `on` only). A docs-only diff that still runs
    records why on `rep.reuse_miss`, and in shadow mode `rep.reuse_shadow`.
    `force_full` (--force-full, a force-full request) reuses nothing new: no
    peer-ledger ingest, no docs-only path and no peer record already in the
    cache (the verify lane ingests peers on its own), only a GREEN this
    install ran itself (verify_cache.is_local). A `recipe` (a non-AgentFlow repo, whose other languages
    can include docs the grep cannot see) never takes the docs-only path."""
    try:
        sd = _state_dir(state_dir)
        if sd is None or not rep.merged_tree:
            return None, None
        git = seams.git
        key = verify_cache.key_for(rep.merged_tree, rep.cache_cmd, tier, rep.env_hash)
        hit = verify_cache.lookup(sd, key, settings=settings)
        if hit is None and not force_full \
                and ingest_relay(git, repo_root, remote, sd, settings):
            hit = verify_cache.lookup(sd, key, settings=settings)
        if hit is not None and force_full \
                and not verify_cache.is_local(hit, settings):
            hit = None                     # a peer's GREEN: --force-full runs it
        if hit is not None:
            _tree_hit(rep, hit)
            return hit, None
        mode = docs_mode(settings)
        if mode == "off" or force_full or recipe is not None or tier != "full" \
                or not rep.cache_cmd:
            return None, None
        from agentflow_loop import verify_router
        files, _why = docs_only(git, repo_root, tree, rep.base_sha, rep.merged_tree,
                                verify_router.docs_globs(settings))
        if files is None:
            return None, None              # an ordinary code diff: nothing to say
        code, out = git(repo_root, "rev-parse", "--verify", "-q",
                        f"{rep.base_sha}^{{tree}}")
        base_tree = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
        env = verify_cache.env_hash(git, repo_root, base_tree) if base_tree else ""
        base = verify_cache.lookup(
            sd, verify_cache.key_for(base_tree, rep.cache_cmd, tier, env),
            settings=settings) if base_tree else None
        if base is None:
            rep.reuse_miss = (f"docs-only: no base GREEN for {rep.base_sha[:7]} at "
                              f"tier {tier} for this suite; running the full suite")
            return None, None
        gone = missing_checks(tree)
        if gone:
            rep.reuse_miss = (f"docs-only: docs check {gone[0]} is not in this tree; "
                              "running the full suite")
            return None, None
        reuse = {"rec": base, "files": files, "base_tree": base_tree}
        if mode == "shadow":
            rep.reuse_shadow = (f"docs-only would reuse base GREEN {rep.base_sha[:7]} "
                                f"(tree {base_tree[:7]}); shadow mode runs the full suite")
            return None, None
        return None, reuse
    except Exception:                                                    # noqa: BLE001
        return None, None


def _run_check(rep, seams, tree, name, cmd, timeout) -> None:
    t0 = time.monotonic()
    code, out = seams.run(cmd, tree, timeout)
    rep.steps.append({"name": name, "command": cmd, "code": code,
                      "seconds": round(time.monotonic() - t0, 1)})
    if code != 0:
        rep.reasons.append(f"docs check failed ({name}): "
                           + (str(out).strip()[-300:] or f"exit {code}"))


def apply(rep, reuse: dict, seams, tree) -> None:
    """Take the base's GREEN for this run, then run every check a docs-only
    change can still break, in the tree's own env: the directive lint on the
    diff's own directive files and DOCS_CHECK_TESTS (the all-directives
    refused-command sweep, roadmap, decisions register, docs tests)."""
    rec, base_tree = reuse["rec"], reuse["base_tree"]
    rep.cached = {"by": str(rec.get("by") or ""), "at": str(rec.get("at") or ""),
                  "evidence_ref": str(rec.get("evidence_ref") or ""),
                  "tree": base_tree}          # the BASE tree the GREEN came from
    rep.counts = {"passed": int(rec.get("passed", 0) or 0), "failed": 0,
                  "skipped": 0, "error": 0}
    rep.reuse = {"kind": "docs-only", "base": rep.base_sha, "tree": base_tree,
                 "files": len(reuse["files"]),
                 "reason": f"docs-only: reused base GREEN {rep.base_sha[:7]} "
                           f"(base tree {base_tree[:7]}, {rep.counts['passed']} "
                           f"passed; {len(reuse['files'])} docs file(s))"}
    print(f"verify: {rep.reuse['reason']}")
    from agentflow_loop.verify_basetemp import _suite_basetemp
    from agentflow_loop.verify_setup_env import env_prepare
    code, out = env_prepare(seams, tree)
    if code != 0:
        rep.reasons.append("uv sync failed in the verify worktree: "
                           + (str(out).strip()[-300:] or f"exit {code}"))
        return
    own = lint_scope.own_directives(reuse["files"])
    if own:
        _run_check(rep, seams, tree, "directive-lint", verify_tier._cmdline(
            sys.executable, "-m", "agentflow_loop.lint_scope", *own), LINT_TIMEOUT_S)
    basetemp = _suite_basetemp(Path(tree))
    _run_check(rep, seams, tree, "docs-checks",
               f"{DOCS_CHECK_CMD} {verify_tier._cmdline(f'--basetemp={basetemp}', *DOCS_CHECK_TESTS)}",
               CHECK_TIMEOUT_S)


def _covered(failure: str) -> bool:
    """A suite failure DOCS_CHECK_TESTS would have caught on its own."""
    f = str(failure)
    return any((f == t or f.startswith(t + "[")) if "::" in t
               else f.startswith(t + "::") for t in DOCS_CHECK_TESTS)


def log_shadow(state_dir, rep) -> dict | None:
    """In shadow mode, file the would-be reuse against the full verdict: they
    agree when the full run was green, or when every failure is one the docs
    checks would also have failed on. Never raises; None when nothing to log."""
    if not getattr(rep, "reuse_shadow", ""):
        return None
    try:
        fails = list(getattr(rep, "failures", []) or [])
        entry = {"merged_tree": rep.merged_tree, "base": rep.base_sha,
                 "safe": bool(rep.safe),
                 "agree": bool(rep.safe) or (bool(fails) and all(map(_covered, fails))),
                 "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        sd = _state_dir(state_dir)
        path = Path(sd) / SHADOW_FILE
        try:
            runs = json.loads(path.read_text(encoding="utf-8")).get("runs") or []
        except (OSError, ValueError, AttributeError):
            runs = []
        runs = [r for r in runs if isinstance(r, dict)][-(SHADOW_KEEP - 1):] + [entry]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"runs": runs}, indent=1), encoding="utf-8")
        return entry
    except Exception:                                                    # noqa: BLE001
        return None


def agreement(state_dir) -> dict:
    """{runs, agree, disagree} from the shadow log: read it before setting
    `[verify.reuse] docs_only = "on"`. Missing or corrupt log reads as zero."""
    try:
        path = Path(_state_dir(state_dir)) / SHADOW_FILE
        runs = json.loads(path.read_text(encoding="utf-8")).get("runs") or []
    except (OSError, ValueError, AttributeError, TypeError):
        runs = []
    agree = sum(1 for r in runs if isinstance(r, dict) and r.get("agree") is True)
    return {"runs": len(runs), "agree": agree, "disagree": len(runs) - agree}
