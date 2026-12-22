"""The cloud session prompt and the secret scan that guards it.

Layout (spec 1.4 step 2): `Run id:` first - an identical retried create is
idempotent on the same prompt - then the fixed preamble (repo URL, base
branch, target branch, the no-PR/no-merge rule, non-interactive, the fenced
json contract), the persona under `## Persona`, the directive under
`## Directive`. No secret value, token or key path is ever in the prompt:
build_prompt refuses to return one that trips find_secret_like.
"""

from __future__ import annotations

import re

#: Token prefixes a finished prompt must never carry, and the PEM block start.
#: Each is matched at a token boundary so "ask-foo" or "risk-" cannot trip it.
SECRET_PREFIXES = ("apk_", "ghp_", "gho_", "github_pat_", "sk-", "AKIA")
_SECRET_BLOCK = "-----BEGIN"
_BOUNDARY = r"(?<![A-Za-z0-9_])"


def find_secret_like(text: str) -> list[str]:
    """The names of the secret patterns `text` trips - the pattern, never the
    matched value, so the list itself is safe to put in an exception."""
    text = text or ""
    hits = [p for p in SECRET_PREFIXES
            if re.search(_BOUNDARY + re.escape(p), text)]
    if _SECRET_BLOCK in text:
        hits.append(_SECRET_BLOCK)
    return hits


def strip_userinfo(url: str) -> str:
    """The repo URL with any `user:token@` part removed - the URL a prompt may
    carry is the canonical GitHub remote, credentials never."""
    return re.sub(r"(https?://)[^/@\s]+@", r"\1", url or "")


def _build_lines(*, directive_text: str, persona_text: str, repo_url: str,
                 base_branch: str, branch: str, run_id: str,
                 setup: tuple = ()) -> list:
    # With a per-repo setup recipe the session may run exactly those
    # commands; without one the wording is the original, byte for byte.
    if setup:
        rule = ("You are non-interactive: ask nothing; a refused command is "
                "an outcome, report it. Setup commands you may run before "
                "testing: " + "; ".join(setup) + "; install nothing else.")
    else:
        rule = ("You are non-interactive: install nothing, ask nothing; a "
                "refused command is an outcome, report it.")
    return [
        f"Run id: {run_id}",
        "",
        f"Repository: {strip_userinfo(repo_url)}",
        f"Base branch: {base_branch}",
        f"Target branch: {branch}",
        "Push only to that branch, open no pull request to main, never merge.",
        rule,
        "Finish with exactly one fenced json result block "
        "{\"summary\", \"verdict\", \"details_md\", \"status_change\"}.",
        "",
        "## Persona",
        "",
        persona_text or "",
        "",
        "## Directive",
        "",
        directive_text or "",
    ]


def _review_lines(*, directive_text: str, persona_text: str, repo_url: str,
                  base_branch: str, branch: str, run_id: str,
                  pr: int | None) -> list:
    """The read-only review preamble (Tower pilot WP3): the session reads the
    named PR's diff and nothing else - no push, no branch, no PR, no comment,
    no merge. `branch` is the PR's head branch; `pr` its number."""
    return [
        f"Run id: {run_id}",
        "",
        f"Repository: {strip_userinfo(repo_url)}",
        f"Base branch: {base_branch}",
        f"Pull request: #{pr}" + (f" (head branch {branch})" if branch else ""),
        "Review only: read the named pull request's diff and nothing else. "
        "Push nothing, create no branch, open no pull request, post no "
        "comment, never merge.",
        "You are non-interactive: install nothing, ask nothing; a refused "
        "command is an outcome, report it.",
        "Finish with exactly one fenced json result block "
        "{\"summary\", \"verdict\", \"details_md\", \"status_change\"}.",
        "",
        "## Persona",
        "",
        persona_text or "",
        "",
        "## Directive",
        "",
        directive_text or "",
    ]


def build_prompt(*, directive_text: str, persona_text: str, repo_url: str,
                 base_branch: str, branch: str, run_id: str,
                 mode: str = "build", pr: int | None = None,
                 setup: tuple = ()) -> str:
    """The session prompt. mode="review" is the Tower pilot's read-only
    preamble (a builder prompt would tell the session to push). Raises
    ValueError naming the pattern (never the value) when the finished prompt
    trips the secret scan."""
    lines = (_review_lines(directive_text=directive_text,
                           persona_text=persona_text, repo_url=repo_url,
                           base_branch=base_branch, branch=branch,
                           run_id=run_id, pr=pr)
             if mode == "review"
             else _build_lines(directive_text=directive_text,
                               persona_text=persona_text, repo_url=repo_url,
                               base_branch=base_branch, branch=branch,
                               run_id=run_id, setup=tuple(setup)))
    prompt = "\n".join(lines)
    hits = find_secret_like(prompt)
    if hits:
        raise ValueError(
            "cloud prompt refused: secret-like pattern(s) in the text: "
            + ", ".join(hits))
    return prompt
