"""Directive lint as LSP diagnostics.

The bridge between the stdio server (`lsp_server.py`) and the same
`directive_lint.lint` the `agentflow lint` verb runs. Two rules keep it honest
(Directive_Lint_LSP_Server_Directive §2):

- Settings are the configured install's, never the file's own worktree's — a
  directive opened out of `.worktrees/<Repo>--<branch>` is linted as that repo
  under `[install] workspace`, so an editor pane on a dispatch worktree sees
  the same findings `approve()` will.
- The buffer text (saved or unsaved) is linted from a temp copy named like the
  file under a `docs/directives/` skeleton, so every path a check touches —
  cited paths, base refs, the live tree — resolves against the configured
  checkout instead of whichever worktree happened to hold the buffer.

Missing or unloadable config publishes exactly ONE error diagnostic at line 0
(`NO_CONFIG_MESSAGE`), never an empty list — the silent "lint ran nothing in a
worktree" trap this server exists to kill.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

NO_CONFIG_MESSAGE = (
    "lint: cannot run - no agentflow.toml; start the lsp server from the "
    "configured checkout (the one whose agentflow.toml names this workspace) "
    "so directive lint can load its settings"
)

#: LSP DiagnosticSeverity: Error = 1, Warning = 2.
_SEVERITY = {"error": 1, "warning": 2}


def _load_settings():
    """The verb modules' shared settings loader (cli_commands._shared), kept
    behind a seam so tests never touch a real agentflow.toml. None means the
    config was missing or unloadable — the single-diagnostic case."""
    from agentflow_loop.cli_commands._shared import load_settings
    return load_settings()


def uri_to_path(uri: str) -> Path | None:
    """A `file:` URI to a local path; None for any other scheme or a garbled
    URI (a client can send `untitled:` buffers — nothing to lint there)."""
    try:
        parts = urlparse(uri or "")
    except ValueError:
        return None
    if parts.scheme.lower() != "file":
        return None
    return Path(url2pathname(parts.path))


def _is_directive(path: Path) -> bool:
    """Under `docs/directives/` and `.md` — the set
    `scanner.discover_directive_files` walks, subdirectories included."""
    if path.suffix.lower() != ".md":
        return False
    parts = [p.lower() for p in path.parts]
    return any(parts[i - 1] == "docs" and parts[i] == "directives"
               for i in range(1, len(parts)))


def _repo_for(path: Path, workspace: Path) -> str:
    """The repo a directive file belongs to, by the configured layout:

    `<workspace>/<Repo>/docs/directives/x.md`            -> `<Repo>`
    `<workspace>/.worktrees/<Repo>--<branch>/docs/...`   -> `<Repo>`
    anywhere else (a checkout outside the workspace)     -> the name over
        `docs/`, minus any `--branch` worktree suffix.
    """
    try:
        rel = path.resolve().relative_to(workspace.resolve())
    except (OSError, ValueError):
        rel = None
    if rel is not None and rel.parts:
        head = rel.parts[0]
        if head.lower() == ".worktrees":
            return rel.parts[1].split("--", 1)[0] if len(rel.parts) > 1 else ""
        return head
    lowered = [p.lower() for p in path.parts]
    for i in range(len(lowered) - 1, 1, -1):
        if lowered[i - 1] == "docs" and lowered[i] == "directives" and i >= 2:
            return path.parts[i - 2].split("--", 1)[0]
    return ""


def _diagnostic(severity: int, line: int, end_char: int, code: str,
                message: str) -> dict:
    return {"range": {"start": {"line": line, "character": 0},
                      "end": {"line": line, "character": end_char}},
            "severity": severity, "code": code,
            "source": "agentflow-lint", "message": message}


def _finding_diagnostic(finding, text: str) -> dict:
    """A Finding to an LSP diagnostic: level to severity, the finding's
    1-based line to LSP's 0-based (0 when it carries none), the span covering
    that line of the buffer text."""
    line = max(0, (finding.line or 1) - 1)
    lines = text.splitlines()
    end_char = len(lines[line]) if line < len(lines) else 0
    return _diagnostic(_SEVERITY.get(finding.level, 1), line, end_char,
                       finding.code, finding.message)


def _config_diagnostic() -> dict:
    return _diagnostic(1, 0, 0, "no-config", NO_CONFIG_MESSAGE)


#: `diagnostics(settings=...)` default: load this install's settings now.
#: The server loads once per process and passes the result through — None
#: included — so a missing config is not re-read on every save.
_LOAD_SETTINGS = object()


def diagnostics(uri: str, text: str | None, *, settings=_LOAD_SETTINGS,
                lint_fn=None) -> list[dict] | None:
    """The publishDiagnostics payload for one document.

    None when the URI is not a `docs/directives/*.md` file — the server
    publishes nothing for those. Otherwise the list of LSP diagnostics: the
    lint findings mapped over, the single no-config error when settings cannot
    load, or the empty list for a clean file.
    """
    path = uri_to_path(uri)
    if path is None or not _is_directive(path):
        return None
    if settings is _LOAD_SETTINGS:
        settings = _load_settings()
    if settings is None:
        return [_config_diagnostic()]
    if text is None:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return [_diagnostic(1, 0, 0, "read",
                                f"lint: could not read {path.name}: {exc}")]
    from agentflow_loop import directive_lint
    if lint_fn is None:
        lint_fn = directive_lint.lint
    workspace = Path(getattr(settings, "workspace", "."))
    repo = _repo_for(path, workspace)
    # The same union `agentflow lint` builds in directive_lint.main(): the
    # configured queue default plus this install's settings.
    protected = (directive_lint._protected_default()
                 | frozenset(getattr(settings, "protected", None) or ()))
    with tempfile.TemporaryDirectory(prefix="agentflow-lsp-") as tmp:
        copy = Path(tmp) / "docs" / "directives" / path.name
        copy.parent.mkdir(parents=True)
        copy.write_text(text, encoding="utf-8", errors="replace")
        # dispatch=True mirrors service.approve()'s call so the editor sees
        # the errors the approve gate enforces; run_check stays the shared
        # `[dispatch] lint_run_check` default (off), exactly as in approve().
        result = lint_fn(copy, workspace_root=workspace, repo=repo,
                         protected=protected, dispatch=True)
    return [_finding_diagnostic(f, text) for f in result.findings]
