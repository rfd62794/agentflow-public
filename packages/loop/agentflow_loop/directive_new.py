"""`agentflow directive new`: render a formulaic directive from a template.

Directive_Templates_Directive.md (the determinism note's row 8): resync, salvage,
zero-skip, requeue, small-fix and review directives are boilerplate the queue keeps
rewriting by hand - branch name, repo, date, the Model row are mechanical. This
command renders `templates/<kind>.md` with what it can determine and leaves
`why_this_exists`/`the_work` as `<!-- FILL: ... -->` markers: templates shrink the
boilerplate, the author still writes the judgment content.

Templates are plain markdown substituted with `str.format` - the same style
`headless.py`'s `_TASKS` uses, no templating dependency.
"""

from __future__ import annotations

import re
import string
import sys
from datetime import date
from pathlib import Path

DIR = Path(__file__).resolve().parent / "templates"

KINDS = ("resync", "salvage", "zero-skip", "requeue", "small-fix", "review")

# Fields a caller may never fill from the command line: they are the judgment the
# directive exists to record. render() honours them (tests, other tooling); the CLI
# refuses `--set` on them so a rendered file always shows the author what to write.
JUDGMENT_FIELDS = ("why_this_exists", "the_work")


def _fill(name: str) -> str:
    return f"<!-- FILL: {name} -->"


def _template_text(kind: str) -> str:
    try:
        return (DIR / f"{kind}.md").read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"no template for kind {kind!r} (one of {', '.join(KINDS)})") from exc


def _field_names(template: str) -> set[str]:
    return {name for _lit, name, _spec, _conv in string.Formatter().parse(template) if name}


def _mechanical_defaults(kind: str) -> dict:
    """What `directive new` can determine itself: the Queue row's model, today's
    date, the log's actor, and the unset-reference sentinels (`-` parses to a real
    absent row, never a FILL marker inside the queue block)."""
    return {
        "kind": kind,
        "date": date.today().isoformat(),
        "model": "swe-2-high",
        "assigned_to": "-",
        "actor": "directive-new",
        "repo": "-",
        "from_ref": "-",
    }


def render(kind: str, **fields) -> str:
    """Render `templates/<kind>.md`. An unsupplied `{field}` renders as
    `<!-- FILL: field -->`; a supplied one is substituted verbatim."""
    template = _template_text(kind)
    values = {name: _fill(name) for name in _field_names(template)}
    for name, value in _mechanical_defaults(kind).items():
        if name in values:
            values[name] = value
    for name, value in fields.items():
        if name in values and value is not None:
            values[name] = value
    return template.format(**values)


def _slug(text: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", text or "") if p]
    return "_".join(p[:1].upper() + p[1:] for p in parts)


def filename_for(kind: str, title: str | None = None, from_ref: str | None = None,
                 file_arg: str | None = None) -> str:
    """The file's name under docs/directives/: `--file` verbatim, else a slug of the
    title, else `<Kind>_<from-slug>_Directive.md` (e.g. Salvage_Some_Branch_Directive.md)."""
    if file_arg:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.md", file_arg):
            raise ValueError("--file must be a plain *.md filename, not a path")
        return file_arg
    if title:
        base = _slug(title)
    elif from_ref:
        base = f"{_slug(kind)}_{_slug(from_ref.rsplit('/', 1)[-1])}"
    else:
        base = f"{_slug(kind)}_{date.today().isoformat()}"
    return base if base.endswith("_Directive.md") else f"{base}_Directive.md"


def _resolve_repo(settings, repo: str | None) -> Path | None:
    """`--repo` names a workspace repo or gives a checkout path; absent, this
    checkout (config.REPO_ROOT). None when the name resolves nowhere."""
    if not repo:
        from agentflow_loop import config
        return Path(config.REPO_ROOT)
    candidate = Path(repo)
    if candidate.is_dir():
        return candidate
    workspace = Path(getattr(settings, "workspace", "") or ".")
    candidate = workspace / repo
    return candidate if candidate.is_dir() else None


def _fields_from_args(args) -> dict:
    fields = {
        "from_ref": getattr(args, "from_ref", None) or "-",
        # No --assignee means `devin`, never `-` left unset: an unset row picks
        # up whatever the first approver types, which is how build work lands on
        # `robert`/`claude-cloud` and stalls silently (Default_Assignee_Devin).
        "assigned_to": getattr(args, "assignee", None) or "devin",
    }
    for arg_name, field in (("title", "title"), ("model", "model")):
        value = getattr(args, arg_name, None)
        if value:
            fields[field] = " ".join(str(value).split())
    for item in getattr(args, "sets", None) or []:
        name, sep, value = item.partition("=")
        name = name.strip()
        if not sep or not name:
            raise ValueError(f"--set wants NAME=VALUE, got {item!r}")
        if name in JUDGMENT_FIELDS:
            raise ValueError(f"--set {name}=... refused: {name} is judgment content the "
                             "author writes in the file, not a flag")
        fields[name] = value
    return fields


def main(settings, args, out=None) -> int:
    """`agentflow directive new --kind <kind> --from <ref> [--repo R] [--title T]
    [--file F] [--assignee A] [--model M] [--set field=value ...]` — write a Draft
    directive under <repo>/docs/directives/."""
    out = out or sys.stdout
    if args.directive_cmd != "new":
        print("usage: agentflow directive new --kind <kind> ...", file=sys.stderr)
        return 2
    try:
        repo_root = _resolve_repo(settings, args.repo)
        if repo_root is None:
            print(f"directive new: no repo {args.repo!r} - not a path, and not under "
                  f"{getattr(settings, 'workspace', '?')}", file=sys.stderr)
            return 2
        fields = _fields_from_args(args)
        fields["repo"] = repo_root.name
        if getattr(args, "assignee", None):
            from directive_queue_mcp import queue_block as qb
            if args.assignee not in qb.ASSIGNEES:
                raise ValueError(f"--assignee {args.assignee!r} is not a known assignee "
                                 f"(one of {', '.join(qb.ASSIGNEES)})")
        text = render(args.kind, **fields)
        filename = filename_for(args.kind, title=getattr(args, "title", None),
                                from_ref=getattr(args, "from_ref", None),
                                file_arg=getattr(args, "file", None))
    except ValueError as exc:
        print(f"directive new: {exc}", file=sys.stderr)
        return 2
    target = repo_root / "docs" / "directives" / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    from directive_queue_mcp import service as qservice, store
    actor = qservice.cli_actor()
    try:
        store.create_file(target, repo_root, text, "Draft", actor)
    except store.StoreError as exc:
        print(f"directive new: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {target} (Draft) - fill every <!-- FILL: ... --> block "
          "before asking for Queued", file=out)
    if fields.get("assigned_to") == "devin" and not getattr(args, "assignee", None):
        print("assignee defaulted to devin", file=out)
    return 0
