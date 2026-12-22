"""The adapter contract: one handle, one status shape, five operations.

Spec section 3.1 (docs/superpowers/specs/2026-10-10-cloud-agents-on-demand.md):
every cloud provider answers the same five calls so the poll/ingest legs never
learn which provider a handle belongs to. The request object create() takes is
provider-defined - for Devin it is devin_adapter.DevinRequest, the wire body
plus the handle context the body alone does not carry (repo, branch).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


class AdapterError(RuntimeError):
    """A cloud call failed. The text is already scrubbed by the HTTP client -
    it names the failure and never carries a key. `status` is the HTTP status
    (0 when no answer arrived), which is how a 402/429 becomes cloud_quota."""

    def __init__(self, message: str, *, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class CloudHandle:
    """What the harness knows about one cloud session - everything needed to
    poll it, mark it dead, and move its row, without the provider client."""
    where: str              # "cloud-devin" today; the runs.jsonl `where` field
    session_id: str
    url: str                # the provider's session URL, for notes and reports
    run_id: str             # the idempotent-create key; one run id = one session
    slug: str               # the directive slug the session works on
    repo: str
    branch: str             # directive/<slug>; in review mode, the PR's head
    created_at: str         # ISO timestamp at create; cloud_timeout measures it
    mode: str = "build"     # "build" | "review" - the pilot's read-only rows
    pr: int | None = None   # the reviewed PR's number in review mode


@dataclass(frozen=True)
class SessionStatus:
    state: str              # "working" | "blocked" | "finished" | "expired" | "unknown"
    structured_output: dict | None = None
    pr_url: str | None = None
    raw: dict = field(default_factory=dict)  # the provider's raw answer
    acus: float | None = None   # ACUs the provider reports; None = not reported


class CloudAdapter(Protocol):
    """The five operations of spec section 3.1 - nothing more exists."""

    def create(self, request) -> CloudHandle: ...
    def status(self, handle: CloudHandle) -> SessionStatus: ...
    def result(self, handle: CloudHandle) -> dict | None: ...
    def cancel(self, handle: CloudHandle) -> bool: ...
    def cost(self, handle: CloudHandle) -> dict | None: ...
