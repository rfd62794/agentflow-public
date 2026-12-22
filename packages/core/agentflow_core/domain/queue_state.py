"""
The queue block's data shape: QueueState, and parse/render between it and text.

Split out of queue_block.py (2026-10-01) to keep queue_block.py under the
600-line architecture ratchet (Robert: split, do not raise the cap) - the same
move block_anchor.py made on 2026-09-27. Pure text in, text out, with no
transition rules: those (and every write path) stay in queue_block.py, which
re-exports every name here so `qb.QueueState`, `qb.parse`, `qb.render`,
`qb.START`/`qb.END` and `qb.MODEL_RE` keep working for every caller.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from agentflow_core.domain.block_anchor import block_pattern

START = "<!-- queue:start -->"
END = "<!-- queue:end -->"

_BLOCK_RE = block_pattern(START, END)
_ROW_RE = re.compile(
    r"^\|\s*(Status|Assigned to|Parent|Depth|Branch|Base branch|Base commit|Head commit|Head remote|Depends on|Policy|Phase|Model|Escalated|Kind|Agent type|Persona|Pipeline|Priority|Execute-On|Change class)\s*\|\s*(.*?)\s*\|\s*$",
    re.MULTILINE,
)


class TransitionError(ValueError):
    """A status change the queue rules don't allow."""


# The `| Status |` row's legal values, exact strings - an annotation belongs in
# the status log, never the cell: "Review (fix round 1: ...)" is not a member,
# and a row carrying it is a source state no verb's transition table reaches
# (the Mailbox_Manager_Health wedge of 2026-10-14). Defined here rather than
# queue_block.py because render() - the one funnel every block write passes
# through - enforces it, and queue_block imports this module, not the reverse
# (the same direction constraint ESCALATION_ACTOR carries).
STATUSES = ("Draft", "Queued", "Approved", "In progress", "Review", "Done", "Blocked", "Superseded")

#: The `| Execute-On |` row's legal values (cloud-agents spec 3.1): where the
#: dispatcher runs the row. Absent means local; check_fields refuses others.
EXECUTE_ON = ("local", "cloud-devin", "cloud-claude")


@dataclass(frozen=True)
class QueueState:
    status: str | None = None
    assigned_to: str | None = None
    branch: str | None = None
    base_branch: str | None = None
    log: tuple[str, ...] = ()
    # Appended deliberately rather than inserted: QueueState is constructed
    # positionally in places, and slotting a field in ahead of `log` silently
    # rebinds every such call.
    policy: str | None = None
    # `Depends on` gates dispatch until the named directives have merged their
    # work (gates.py); `Base commit` is the sha the dispatch worktree was cut
    # from, which mark_done measures "commits of its own" against.
    depends_on: list[str] = field(default_factory=list)
    base_commit: str | None = None
    # `Parent` names the directive that decomposed into this one - a filename in
    # the same repo's docs/directives/, never Repo:file. `Depth` is how far below
    # the root the directive sits (absent means 0). Both are written when the
    # file is created and immutable afterwards: apply carries them forward like
    # `policy` and no MCP tool accepts them as input. A malformed row is stored
    # verbatim (depth may hold the raw string) so it still parses and scans;
    # writes refuse it via check_fields - the same way a malformed Status makes
    # its file un-writable until it is fixed by hand.
    # Overload (work-prioritization spec §3): a `Parent` value may also name an
    # ORDER - a reader resolves it against docs/orders/<Parent>.md first, and
    # only against a sibling directive in docs/directives/ when no such order
    # file exists. An order slug is slash-free like any directive filename, so
    # the row's format and validation need no change.
    parent: str | None = None
    depth: int = 0
    # Board-grouping metadata only (`033`, `2.1`, free-form): ordering stays
    # Depends on's job. Carried forward like policy - readable, never settable.
    phase: str | None = None
    # `Model` pins the dispatch to one model slug (`devin --model <slug>`), ahead
    # of the policy lane. Written by hand in the file, carried forward like
    # phase - no tool sets it - and checked against the models catalog snapshot
    # when the directive leaves Draft and again at launch (service._launch_model).
    model: str | None = None
    # `Escalated` records the [dispatch.escalation] policy's lane bump:
    # "<from> → <to> (<reason>)", stamped by service.stamp_escalation beside
    # the bumped Model row on a graded-miss requeue - written by that one
    # verb, carried forward like Model, never accepted as an input. parse
    # honors it only beside the verb's own status-log line (_stamped): a
    # hand-typed row reads as absent.
    escalated: str | None = None
    # `Agent type` names the catalog AgentSpec that builds this directive (builder,
    # reviewer, ...) and `Persona` the PersonaSpec it acts as - agent_types.compose reads
    # both at launch. Hand-written and carried forward like Model; `Agent type` without
    # `Persona` uses the type's declared persona, a named `Persona` overrides it, and
    # `none` opts the directive out of persona composition.
    agent_type: str | None = None
    persona: str | None = None
    # `Pipeline` names a defs/pipelines manifest this directive runs as a parent: the
    # pipelines pulse level (agentflow_loop.pipeline_runner) spawns one child per agent
    # step. Hand-written, carried forward like Agent type - no tool sets it.
    pipeline: str | None = None
    # `Head commit` is the branch's tip sha as store.py's -> Review write resolved
    # it (remote_review_tip's answer) - carried forward like base_commit, and set
    # nowhere else. mark_done falls back to it when the Branch ref itself is gone:
    # a directive/ branch deleted after its PR merged has no ref left for
    # is_merged to resolve, and the merge-commit-names-the-branch fallback only
    # catches it when that commit message happens to say so (2026-09-25:
    # ExampleMCP ExampleCleanup Phases 1-4 merged and their branches deleted, with
    # nothing left naming them). Absent on every directive written before this,
    # so old ones behave exactly as before.
    head_commit: str | None = None
    # `Kind` names the step's kind of work (inventory|verify|mechanical|review|
    # merge|spec|debug|plan|build; docs/LANES.md). Written by the spawn path
    # (service.create / a `## Sub-tasks` line) or by hand, carried forward like
    # Model, and read only to default a spawned claude child's lane — an unknown
    # kind simply means no default, never a refusal.
    kind: str | None = None
    # `Priority` is the band override (priority.band's rule 1): one of
    # priority.BANDS (urgent|high|normal|low) or absent, in which case the band
    # is derived. Human/delegate write only - set at creation or by hand-editing
    # the row, carried forward by apply() like `policy`, never accepted as a
    # parameter, and refused on write when it names no band (check_fields).
    priority: str | None = None
    # `Head remote` is the Head commit's remote as an account/repo path
    # (`rfd62794/agentflow` - head_resolve.account_path of the URL the -> Review
    # write's answering remote resolves to), never the local remote NAME: the
    # `[origin]` log note means a different remote on every install, while an
    # account path resolves on all of them (2026-10-01: org-copy directive/*
    # refs at main commits while real heads lived only on rfd62794).
    # store.update_status writes it beside head_commit at the Review write;
    # carried forward like head_commit, and absent on every older row.
    head_remote: str | None = None
    # `Execute-On` names the lane the dispatcher launches this row in (one of
    # EXECUTE_ON; absent = local). service.create writes it for a non-local
    # spawn; carried forward by apply() like `kind`, never a write parameter.
    execute_on: str | None = None
    # `Change class` declares the row's verify intent (one of
    # verify_tier.CLASSES - skip/docs/test-only/patch/feature/scaffold/full).
    # Hand-written like Model and carried forward; the verify lane reads it
    # when it classifies the branch's diff (the effective tier is the stricter
    # of the class's floor and the diff). Never validated here - the class
    # list lives in agentflow_loop, and consumption resolves an unknown value
    # to "full" rather than refusing the write.
    change_class: str | None = None


# A model slug as the `Model` row may carry it: the catalog's own id charset.
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")

#: The escalation verb's actor: service.stamp_escalation's one caller
#: (agentflow_loop.deps) stamps under the tick's name - the same name
#: queue_block.AUTO_RETRY_ACTOR carries, restated here because queue_block
#: imports this module and cannot lend it back.
ESCALATION_ACTOR = "agentflow-tick"

#: The one status-log line shape that proves an `Escalated` row:
#: "<ts> · <escalation actor> · Escalated <from> → <to> (<reason>)" with an
#: optional " — <note>" tail - exactly what escalation.log_line composes and
#: stamp_escalation splices in beside the row, in a single write.
ESCALATION_STAMP_RE = re.compile(
    rf"^\d{{4}}-\d{{2}}-\d{{2}} \d{{2}}:\d{{2}} · {re.escape(ESCALATION_ACTOR)}"
    r" · Escalated (.*?)(?: — .*)?$"
)


def _stamped(value: str | None, log: tuple[str, ...]) -> str | None:
    """The `Escalated` row value when the status log carries the stamp line
    that wrote it, else None.

    stamp_escalation writes row and line in one splice, so a row with no
    matching line was typed by hand - and honoring one would flip author_pin
    off a `Model` pin the policy never moved."""
    if value is None:
        return None
    for entry in log:
        match = ESCALATION_STAMP_RE.match(entry)
        if match and match.group(1) == value:
            return value
    return None


#: `Depends on` cells that mean "no prerequisite" (compared lowercased).
_NO_DEPS = frozenset({"", "-", "—", "–", "none", "n/a", "na"})


def _split_depends(cell: str | None) -> list[str]:
    """The comma-separated `Depends on` entries; empty-equivalent cells and
    entries ("none", "N/A", "-", an em dash) are no dependency, never a
    prerequisite named "none"."""
    if not cell:
        return []
    deps = (dep.strip() for dep in cell.split(","))
    return [dep for dep in deps if dep.lower() not in _NO_DEPS]


def parse(text: str) -> QueueState | None:
    match = _BLOCK_RE.search(text)
    if not match:
        return None
    body = match.group(1)
    rows = {key.lower(): (None if value in ("", "-") else value) for key, value in _ROW_RE.findall(body)}
    log = tuple(line[2:].strip() for line in body.splitlines() if line.startswith("- "))
    depends = rows.get("depends on")
    # A Depth that is not a non-negative integer is kept verbatim rather than
    # dropped: parse never fails (a bad row must not break scanning), and
    # check_fields refuses it on the write path, exactly like a malformed Status.
    raw_depth = rows.get("depth")
    try:
        depth = int(raw_depth) if raw_depth is not None else 0
    except ValueError:
        depth = raw_depth
    return QueueState(
        status=rows.get("status"),
        assigned_to=rows.get("assigned to"),
        branch=rows.get("branch"),
        base_branch=rows.get("base branch"),
        policy=rows.get("policy"),
        depends_on=_split_depends(depends),
        base_commit=rows.get("base commit"),
        parent=rows.get("parent"),
        depth=depth,
        phase=rows.get("phase"),
        model=rows.get("model"),
        escalated=_stamped(rows.get("escalated"), log),
        agent_type=rows.get("agent type"),
        persona=rows.get("persona"),
        pipeline=rows.get("pipeline"),
        head_commit=rows.get("head commit"),
        head_remote=rows.get("head remote"),
        kind=rows.get("kind"),
        priority=rows.get("priority"),
        execute_on=rows.get("execute-on"),
        change_class=rows.get("change class"),
        log=log,
    )


def render(state: QueueState) -> str:
    """The queue block for `state`, markers included.

    The one funnel every `| Status |` write passes through - splice's
    block-only rewrites, apply's transitions, create's first block all land
    here - so the Status grammar is enforced here and not only in
    check_transition: a value outside STATUSES is refused with the would-be
    value echoed, never silently stripped (the annotation's place is the
    status log; splice callers keep their note channel). None renders `-`
    (a block may carry no status); reads never come through here - parse
    keeps an already-annotated cell verbatim so scanning still works.
    """
    if state.status is not None and state.status not in STATUSES:
        raise TransitionError(f"unknown status {state.status!r}; use one of {STATUSES}")

    def cell(value: str | None) -> str:
        return value or "-"

    lines = [
        START,
        "## Queue",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Status | {cell(state.status)} |",
        f"| Assigned to | {cell(state.assigned_to)} |",
        *([f"| Parent | {state.parent} |"] if state.parent else []),
        *([f"| Depth | {state.depth} |"] if state.depth else []),
        f"| Branch | {cell(state.branch)} |",
        f"| Base branch | {cell(state.base_branch)} |",
        *([f"| Depends on | {', '.join(state.depends_on)} |"] if state.depends_on else []),
        *([f"| Base commit | {state.base_commit} |"] if state.base_commit else []),
        *([f"| Head commit | {state.head_commit} |"] if state.head_commit else []),
        *([f"| Head remote | {state.head_remote} |"] if state.head_remote else []),
        *([f"| Policy | {state.policy} |"] if state.policy else []),
        *([f"| Priority | {state.priority} |"] if state.priority else []),
        *([f"| Phase | {state.phase} |"] if state.phase else []),
        *([f"| Model | {state.model} |"] if state.model else []),
        *([f"| Escalated | {state.escalated} |"] if state.escalated else []),
        *([f"| Kind | {state.kind} |"] if state.kind else []),
        *([f"| Agent type | {state.agent_type} |"] if state.agent_type else []),
        *([f"| Persona | {state.persona} |"] if state.persona else []),
        *([f"| Pipeline | {state.pipeline} |"] if state.pipeline else []),
        *([f"| Execute-On | {state.execute_on} |"] if state.execute_on else []),
        *([f"| Change class | {state.change_class} |"] if state.change_class else []),
        "",
        "**Status log**",
        *(f"- {entry}" for entry in state.log),
        END,
    ]
    return "\n".join(lines)
