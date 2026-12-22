"""The `superseded_by:` proof a non-human Superseded write needs.

Blocked/Review -> Superseded is human-only like every other queue close —
except for the one carve-out the Supersede_With_Evidence directive adds
(2026-10-02): an install Claude (`robert-claude-*`) or an enabled delegate may
carry it when the note names evidence that checks out against git. The need
came from claude-cloud on 2026-10-01, which could not close two rows whose
work had already landed another way (a redo merged on a different branch; a
replacement directive that went Done).

queue_block's evidenced_supersede stamp is a shape check only — actor, edge,
note prefix, never git. This module is the evidence half, and it fails closed:
an unknown form, an empty value, a file the merge target does not carry Done,
a sha that does not resolve or is not an ancestor, and any git error all
refuse. The working-tree copy of a named directive NEVER counts — the proof is
what the fetched merge target shows, so a local edit cannot forge it.
"""

from __future__ import annotations

import re
from pathlib import Path

from directive_queue_mcp import config, queue_block as qb, store
from directive_queue_mcp.scanner import DirectiveInfo

#: The note prefix service's gate looks for before it runs the check (the
#: stamp in queue_block requires the trailing space, i.e. a value must follow).
PREFIX = "superseded_by:"

_QUEUE_DIR = "docs/directives"

#: A commit:<sha> token: git's own hex (short or full), nothing else - a value
#: that is not hex can never name a commit the target carries, and keeping
#: rev-parse's argument to hex also keeps it from reading as an option.
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")


def _targets(repo_root: Path, into: str, canonical: str | None) -> list[str]:
    """The refs `into` is measured by - canonical's tracking ref when named,
    else every remote's tracking ref, the bare local name as last fallback. The
    same shape is_commit_merged resolves, so the two proofs never disagree
    about what "on main" means."""
    if canonical:
        ref = store.canonical_ref(repo_root, canonical, into)
        return [ref] if ref else [into]
    return store.remote_tracking_refs(repo_root, into) or [into]


def target_ref(repo_root: Path, into: str, canonical: str | None) -> str:
    """The one ref a verified proof is reported against - the log's `on <ref>`."""
    return _targets(repo_root, into, canonical)[0]


def verified_form(repo_root: Path, evidence: str, into: str,
                  canonical: str | None) -> str:
    """The '<sha or file> on <ref>' a proof that held reports, for the status
    log: what was checked plus the ref it was checked against."""
    token = evidence.split(":", 1)[1].strip() if ":" in evidence else evidence.strip()
    return f"{token} on {target_ref(repo_root, into, canonical)}"


def gate(repo_root: Path, info: DirectiveInfo, note: str) -> tuple[str | None, str]:
    """The service-side half of the stamp: fetch the merge target the way
    mark_done does (canonical's ref alone when one exists, every configured
    remote otherwise), run check_evidence on the note's `superseded_by:`
    value, and return (None, note) with the verified form appended when the
    proof holds - or (refusal, note untouched) on any doubt."""
    try:
        state = store.read_state(info.path)
    except store.StoreError as exc:
        return str(exc), note
    canon = config.canonical_remote_name(repo_root, info.repo)
    into = store.done_target(repo_root, state.base_branch)
    if canon:
        store.canonical_main_ref(repo_root, canon, into)
    else:
        store.newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
    evidence = note.split(":", 1)[1].strip() if ":" in note else ""
    err = check_evidence(repo_root, info, state, evidence, into, canon)
    if err:
        return err, note
    return None, f"{note} (verified: {verified_form(repo_root, evidence, into, canon)})"


def _directive_done_on(repo_root: Path, name: str, into: str,
                       canonical: str | None) -> str | None:
    """The first measured target whose copy of docs/directives/<name> reads
    Done, else None - `git show <target>:...` only, never the working tree."""
    for target in _targets(repo_root, into, canonical):
        blob = store.git(repo_root, "show", f"{target}:{_QUEUE_DIR}/{name}")
        if blob.returncode != 0:
            continue
        state = qb.parse(blob.stdout)
        if state is not None and state.status == "Done":
            return target
    return None


def check_evidence(repo_root: Path, info: DirectiveInfo, state: qb.QueueState,
                   evidence: str, into: str, canonical: str | None) -> str | None:
    """None when the superseded_by proof holds; the refusal text otherwise.

    `evidence` is the text after `superseded_by:`, in one of two forms:

      - `directive:<File>.md`: docs/directives/<File> on the fetched merge
        target reads Done. The working-tree copy does not count, and the row
        cannot name itself.
      - `commit:<sha>`: <sha> resolves to a commit that is an ancestor of
        `into` (store.is_commit_merged, unchanged).

    `state` is the row's own queue block, passed so the gate stays one call:
    the edge check is queue_block's, so nothing here reads it - it is context
    for the caller, not a second status gate.

    Anything else, an empty value, or a git error refuses. Never raises: a
    check that cannot decide is a check that refuses.
    """
    try:
        evidence = (evidence or "").strip()
        if not evidence:
            return "superseded_by: needs directive:<File>.md or commit:<sha>"
        if evidence.startswith("directive:"):
            name = evidence[len("directive:"):].strip()
            if not name or name != Path(name).name:
                return f"superseded_by: {name or evidence!r} is not a directive filename"
            if name.lower() == info.queue_name.lower():
                return "superseded_by: a directive cannot supersede itself"
            if _directive_done_on(repo_root, name, into, canonical) is None:
                return (f"superseded_by: {name} does not read Done on the merge "
                        f"target ({into}); the working-tree copy does not count")
            return None
        if evidence.startswith("commit:"):
            sha = evidence[len("commit:"):].strip()
            if not _SHA_RE.match(sha) or store.git(
                    repo_root, "rev-parse", "--verify", "--quiet",
                    f"{sha}^{{commit}}").returncode != 0:
                return f"superseded_by: {sha or evidence!r} does not resolve to a commit"
            if not store.is_commit_merged(repo_root, sha, into, canonical=canonical):
                return f"superseded_by: commit {sha} is not an ancestor of {into}"
            return None
        return (f"superseded_by: unknown evidence {evidence!r}; use "
                "directive:<File>.md or commit:<sha>")
    except Exception as exc:                                    # noqa: BLE001
        return f"superseded_by: the evidence check itself failed ({exc})"
