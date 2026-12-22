"""`docs/lint-baseline.json`: the committed, shrink-only ratchet that makes a
lint finding NEW again (Lint_New_Warnings_Only_Directive).

A thousand old warnings drown the one that matters; the baseline records
today's so `--new-only` can print and fail only what is not already recorded,
the same contract docs/architecture/violations-baseline.txt gives the
architecture test: unlisted new findings fail, and a listed finding that no
longer occurs counts as `fixed` so the list only shrinks.

The file is `{"version": 1, "generated": <iso utc>, "warnings":
[<fingerprint>, ...], "error_allowlist": [{"fingerprint": ..., "reason":
...}]}` sorted one entry per line so diffs read. Errors are never written by
the tool: they enter only through a hand-edited `error_allowlist` row with a
reason. An absent file means no baseline (the old summary shape); an
unreadable or corrupt one means everything counts as new - fail loud, never
silently pass.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

VERSION = 1
REL = "docs/lint-baseline.json"            # repo-relative location

_PATH_ANCHORS = ("packages/", "docs/", "scripts/", "src/", "tests_")
_DRIVE_PREFIX = re.compile(r"[A-Za-z]:[\\/]")
_ABS_PREFIX = re.compile(r"(?:[A-Za-z]:)?[\\/]?(?:[\w.\-]+[\\/])+"
                         r"(?=(?:packages|docs|scripts|src|tests_)\b)")
_LINE_REF = re.compile(r":\d{1,5}(?=[:)]|\b)")
_LINE_WORD = re.compile(r"\bline \d+\b", re.I)
_COUNT_LINES = re.compile(r"\b\d+(?= lines\b)")
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_WS = re.compile(r"\s+")


def normalize(message: str) -> str:
    """The fingerprint's message half: strip everything that drifts without
    the finding changing - line numbers, absolute/worktree path prefixes (the
    repo-relative tail stays), shas, re-measured `N lines` counts, and
    whitespace runs."""
    msg = _DRIVE_PREFIX.sub("", message or "")
    msg = _ABS_PREFIX.sub("", msg)
    msg = _LINE_WORD.sub("line <N>", msg)
    msg = _LINE_REF.sub("", msg)
    msg = _COUNT_LINES.sub("<N>", msg)
    msg = _SHA.sub("<sha>", msg)
    return _WS.sub(" ", msg).strip()


def fingerprint(path, code: str, message: str) -> str:
    """`<directive file name>|<rule code>|<normalized message>` — the file
    NAME only, so a baseline made in a worktree matches the live checkout."""
    return f"{Path(path).name}|{code}|{normalize(message)}"


def repo_root_of(path) -> Path | None:
    """The repo root for `<repo>/docs/directives/<file>`-shaped paths; None
    for anything else (a lint result outside the convention has no baseline)."""
    parts = Path(path).parts
    if len(parts) >= 3 and parts[-3:-1] == ("docs", "directives"):
        return Path(*parts[:-3])
    return None


class BaselineError(Exception):
    """A baseline file that exists but cannot be parsed - loud, never quiet."""


def load(repo_root: Path) -> dict | None:
    """The baseline doc for this repo, or None when the file is absent.

    Raises BaselineError on a corrupt/unreadable file: callers treat that as
    'everything is new' — a baseline that cannot be read must never silently
    pass."""
    import json

    path = Path(repo_root) / REL
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        warnings = data.get("warnings")
        allowlist = data.get("error_allowlist", [])
        if not isinstance(warnings, list) or not isinstance(allowlist, list):
            raise ValueError("bad shape")
        for entry in allowlist:
            if not isinstance(entry, dict) or "fingerprint" not in entry:
                raise ValueError("bad error_allowlist entry")
        return {"warnings": [str(w) for w in warnings],
                "error_allowlist": [dict(e) for e in allowlist]}
    except (OSError, ValueError) as exc:
        raise BaselineError(f"{path}: {exc}")


def _repo_baselines(results, load_fn=load) -> dict:
    """{repo_root: baseline|BaselineError} for the repos the results cover."""
    roots = {}
    for r in results:
        root = repo_root_of(getattr(r, "path", ""))
        if root is None or root in roots:
            continue
        try:
            roots[root] = load_fn(root)
        except BaselineError as exc:
            roots[root] = exc
    return roots


def partition(results, load_fn=load) -> SimpleNamespace:
    """Split every result's findings into new vs already-recorded.

    Returns a namespace:
      new        - findings not in the baseline (every error unless its
                   fingerprint sits in error_allowlist WITH a reason), plus a
                   synthetic error per reasonless allowlist entry and per
                   unreadable baseline
      baselined  - findings a warning-fingerprint already records
      fixed      - baseline fingerprints no current finding produces
      allowlisted- errors suppressed by a reasoned error_allowlist entry
      recorded   - total warning-fingerprint entries across baselines (the
                   'baseline: K' in the summary counts file entries, not
                   matched findings - identical findings share one entry)
      baseline_seen - True when at least one repo has a baseline file; False
                      keeps the old 'no baseline anywhere' behaviour
    """
    roots = _repo_baselines(results, load_fn)
    new, baselined, fixed, allowlisted = [], 0, 0, 0
    recorded = sum(len(b["warnings"]) for b in roots.values()
                   if not isinstance(b, BaselineError) and b is not None)
    for r in results:
        root = repo_root_of(getattr(r, "path", ""))
        base = roots.get(root)
        if isinstance(base, BaselineError):
            new.append(_synthetic(r.path, str(base)))
            new += list(r.findings)
            continue
        if base is None:
            new += list(r.findings)
            continue
        wset = set(base["warnings"])
        reasons = {}
        for e in base["error_allowlist"]:
            if not str(e.get("reason") or "").strip():
                new.append(_synthetic(
                    r.path,
                    f"error_allowlist entry for {e.get('fingerprint')!r} has no "
                    "reason - ignored (add one by hand or drop it)"))
                continue
            reasons[str(e["fingerprint"])] = str(e["reason"])
        for f in r.findings:
            fp = fingerprint(f.path, f.code, f.message)
            if f.level == "error":
                if fp in reasons:
                    allowlisted += 1
                else:
                    new.append(f)
            elif fp in wset:
                baselined += 1
            else:
                new.append(f)
    for root, base in roots.items():
        if isinstance(base, BaselineError) or base is None:
            continue
        seen = {fingerprint(f.path, f.code, f.message)
                for r in results
                if repo_root_of(getattr(r, "path", "")) == root
                for f in r.findings}
        fixed += len(set(base["warnings"]) - seen)
    return SimpleNamespace(
        new=new, baselined=baselined, fixed=fixed, allowlisted=allowlisted,
        recorded=recorded,
        baseline_seen=any(not isinstance(b, BaselineError) and b is not None
                          for b in roots.values()))


def _synthetic(path, message: str):
    """A Finding for a baseline problem itself (unreadable file, reasonless
    allowlist entry) — an error, so --new-only fails loud exactly like the
    spec's 'report everything as new'."""
    from agentflow_loop.directive_lint import Finding
    return Finding(Path(path), None, "lint-baseline", message, "error")


def render(generated: datetime, warnings, error_allowlist) -> str:
    """The file's JSON text: sorted, one entry per line, a readable diff."""
    import json
    doc = {"version": VERSION,
           "generated": generated.astimezone(timezone.utc).isoformat(
               timespec="seconds"),
           "warnings": sorted(set(warnings)),
           "error_allowlist": sorted(error_allowlist,
                                     key=lambda e: e.get("fingerprint", ""))}
    return json.dumps(doc, indent=2) + "\n"


def update(repo_root: Path, results, *, allow_add: bool, git=None,
           now: datetime | None = None, load_fn=load) -> SimpleNamespace:
    """Rewrite `<repo>/docs/lint-baseline.json` from the repo's current
    warning fingerprints (update-baseline piece of the directive).

    Deliberate and shrink-only: refuses on a dirty baseline file, refuses to
    add entries without allow_add (the one allowed add is the first
    generation, no file yet), and never writes errors - the allowlist passes
    through verbatim for a human with a reason. Returns {written, added,
    removed, error} - `error` set means nothing was written."""
    from agentflow_loop import directive_lint

    git = git or directive_lint._git
    repo_root = Path(repo_root)
    base_path = repo_root / REL
    code, out = git(repo_root, "status", "--porcelain", "--", REL)
    if code == 0 and out.strip():
        return SimpleNamespace(written=False, added=0, removed=0,
                               error=f"{REL} is dirty - commit or revert it first")
    try:
        old = load_fn(repo_root)
    except BaselineError:
        old = None
        # A corrupt baseline must not be silently overwritten by 'nothing':
        # first-generation semantics would hide the corruption - refuse.
        if base_path.is_file():
            return SimpleNamespace(written=False, added=0, removed=0,
                                   error=f"{REL} is unreadable/corrupt - fix or "
                                         "delete it before re-baselining")
    old_warnings = set((old or {}).get("warnings", []))
    allowlist = (old or {}).get("error_allowlist", [])
    current = {fingerprint(f.path, f.code, f.message)
               for r in results if repo_root_of(getattr(r, "path", "")) == repo_root
               for f in r.findings if f.level == "warning"}
    added = sorted(current - old_warnings)
    removed = sorted(old_warnings - current)
    if added and old is not None and not allow_add:
        return SimpleNamespace(
            written=False, added=len(added), removed=len(removed),
            error=f"{len(added)} new warning fingerprint(s) - "
                  "--update-baseline may only shrink the file; "
                  "re-run with --allow-add to record them")
    first_gen = old is None
    if first_gen and not current:
        return SimpleNamespace(written=False, added=0, removed=0,
                               skipped="no warnings and no file - nothing to record",
                               error=None)
    text = render(now or datetime.now(timezone.utc), current, allowlist)
    base_path.parent.mkdir(parents=True, exist_ok=True)
    base_path.write_text(text, encoding="utf-8")
    return SimpleNamespace(written=True, added=len(added),
                           removed=len(removed), first_gen=first_gen,
                           error=None)


# --- the lint CLI surface (kept here so directive_lint.py stays a few lines
#     short of the architecture ratchet - the flag bodies live with the
#     baseline they operate on) ----------------------------------------------


def usage_error(args) -> str | None:
    """The three flags' combination rules; None means legal."""
    update = getattr(args, "update_baseline", False)
    if update and not getattr(args, "all", False):
        return "--update-baseline needs --all"
    if update and getattr(args, "new_only", False):
        return "--update-baseline cannot combine with --new-only"
    if getattr(args, "allow_add", False) and not update:
        return "--allow-add only modifies --update-baseline"
    return None


def summary_line(results, partition_fn=None) -> str | None:
    """The new-vs-recorded summary shape when a baseline is in play; None
    leaves directive_lint.summary's old line alone. partition_fn is the test
    seam (the real default reads each repo's file)."""
    try:
        parts = (partition_fn or partition)(results)
    except Exception:                                                        # noqa: BLE001
        return None
    if not getattr(parts, "baseline_seen", False):
        return None
    new_errors = sum(1 for f in parts.new if getattr(f, "level", "") == "error")
    new_warnings = len(parts.new) - new_errors
    if not new_errors and not new_warnings:
        fixed = f", {parts.fixed} fixed" if parts.fixed else ""
        return f"lint: clean (baseline: {parts.recorded}{fixed})"
    return (f"lint: new: {new_errors} errors, {new_warnings} warnings; "
            f"baseline: {parts.recorded} ({parts.fixed} fixed) across "
            f"{len(results)} directive(s)")


def _json(parts) -> str:
    """The `--new-only --json` shape: counts plus the new findings list."""
    import json
    return json.dumps({
        "new": len(parts.new), "baselined": parts.baselined,
        "fixed": parts.fixed, "allowlisted": parts.allowlisted,
        "findings": [{"path": str(getattr(f, "path", "")), "code": f.code,
                      "message": f.message, "level": f.level,
                      "line": f.line} for f in parts.new]}, indent=2)


def new_only_out(results, as_json: bool, out) -> int:
    """`--new-only` output for one or many results: new findings grouped
    under their directive path, baselined warnings collapsed to a count,
    fixed entries to their own line. Exits 1 on anything not in the
    baseline - the ratchet is strict by design."""
    parts = partition(results)
    if as_json:
        print(_json(parts), file=out)
        return 1 if parts.new else 0
    for r in results:
        new = [f for f in parts.new
               if Path(getattr(f, "path", "")) == r.path]
        if not new:
            continue
        print(f"{r.path}:", file=out)
        for f in new:
            print(f"  {f.level}: [{f.code}] {f.message}"
                  + (f" (line {f.line})" if f.line else ""), file=out)
    if parts.baselined:
        print(f"({parts.baselined} baselined warning(s) hidden)", file=out)
    if parts.fixed:
        print(f"lint baseline: {parts.fixed} fixed - "
              "run --update-baseline to drop them", file=out)
    return 1 if parts.new else 0


def update_all(results, allow_add: bool, out) -> int:
    """`--all --update-baseline`: one rewrite per repo the results cover."""
    groups: dict = {}
    for r in results:
        root = repo_root_of(getattr(r, "path", ""))
        if root is not None:
            groups.setdefault(root, []).append(r)
    rc = 0
    for root in sorted(groups):
        rep = update(root, groups[root], allow_add=allow_add)
        if rep.error:
            print(f"{root}: {rep.error}", file=out)
            rc = 1
        elif getattr(rep, "skipped", None):
            continue
        elif rep.written:
            if rep.first_gen:
                print(f"{root}: first baseline - {rep.added} warning "
                      "fingerprint(s) recorded", file=out)
            else:
                print(f"{root}: baseline +{rep.added} -{rep.removed}", file=out)
    return rc
