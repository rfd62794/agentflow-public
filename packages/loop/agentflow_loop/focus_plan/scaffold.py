"""focus --plan phase 2, part 2: the Draft directive set.

Every pending roadmap step with `directive: ''` and no Done/Superseded queue
row of the same title is a candidate - the 108 undirected steps the
RFDGameStudio hand-run left are exactly what this pass exists to clothe. Each
gets one `docs/directives/<Repo>_<Short>_Directive.md` rendered through
`directive_text.build` (the backlog generator's own text, so the sections
match every other generated directive) plus the focus additions:

- `**Depends on:**` / `**Read first:**` header lines - the only ordering
  mechanism today; the queue block carries the same Depends-on row, and the
  chain anchors on a step's pre-existing `directive` field as well as on the
  step generated just before it;
- a `## Verification` section whose fenced commands each get an `Exec(...)`
  grant under `## Sandbox needs`;
- a queue block at Status Draft - never Queued, never Approved - with the
  `focus-plan · none → Draft` log line and the `swe-2-high` Model row.

`generate` is the write path: merge -> candidates -> checks.gate -> chain
repair -> set the kept steps' `directive` fields -> skeleton.render
(validate) -> write.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import directive_text
from agentflow_loop.focus_plan import checks, runway, skeleton

DEFAULT_MODEL = "swe-2-high"
DEFAULT_CHECK = "uv run pytest -q"
DEFAULT_MAX = 12
ASSIGNED = "devin"
ACTOR = "focus-plan"

_DONE = ("Done", "Done (legacy)", "Superseded")


def _norm(text) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split())


def _closed_title(title: str, queue) -> bool:
    norm = _norm(title)
    return any(status in _DONE and _norm(t) == norm for _n, t, status in queue)


def existing(rm) -> list[dict]:
    """A parsed Roadmap's milestones as the plain dict shape additions use."""
    out = []
    for m in (getattr(rm, "milestones", None) or []):
        out.append({"id": m.id, "title": m.title, "status": m.status,
                    "steps": [{"id": s.id, "title": s.title, "status": s.status,
                               "directive": s.directive, "detail": s.detail,
                               "kind": s.kind, "size": s.size} for s in m.steps]})
    return out


def _header_lines(text: str, extra: list[str]) -> str:
    parts = text.split("\n")
    i = next((n for n, line in enumerate(parts) if line.startswith("# ")), 0)
    return "\n".join(parts[:i + 1] + ["", *extra] + parts[i + 1:])


def build_text(repo: str, milestone: dict, step: dict, filename: str,
               prev: str | None, *, check: str = DEFAULT_CHECK, stamp: str = "") -> str:
    """One step's directive text: build() output, header lines, Verification,
    Sandbox needs and the Draft queue block."""
    finding = SimpleNamespace(
        kind="focus-step", repo=repo, key=step["id"], title=f"{repo}: {step['title']}",
        paths=("docs/ROADMAP.md", f"docs/directives/{filename}"),
        detail=step.get("detail") or step["title"])
    entry = {"why": f"focus --plan: step {step['id']} of milestone {milestone['id']} "
                    f"({milestone['title']}) - order is the Depends-on chain only",
             "max_files": 2}
    text = directive_text.build(finding, entry, check=check)
    heads = ["**Read first:** docs/ROADMAP.md"]
    if prev:
        heads.insert(0, f"**Depends on:** {prev}")
    text = _header_lines(text, heads)
    marker = f"<!-- check: {check} -->"
    text = text.replace(marker,
                        f"\n## Verification\n\n```bash\n{check}\n```\n\n"
                        f"## Sandbox needs\n\n- Exec({check})\n\n{marker}")
    from directive_queue_mcp import queue_block as qb
    state = qb.QueueState(status="Draft", assigned_to=ASSIGNED, model=DEFAULT_MODEL,
                          depends_on=[prev] if prev else [],
                          log=(f"{stamp} · {ACTOR} · none → Draft",))
    return text + "\n" + qb.render(state) + "\n"


def candidates(repo: str, milestones: list, queue, *, max_directives: int = DEFAULT_MAX,
               check: str = DEFAULT_CHECK, stamp: str = "") -> list:
    """The in-memory set: one candidate per eligible step, chained in order.

    `prev` is the last `directive` field seen in the milestone - a step that
    already names a directive anchors the next generated one exactly like a
    step this run just clothed."""
    out = []
    for m in milestones:
        prev = None
        for step in m["steps"]:
            if step.get("directive"):
                prev = step["directive"]
                continue
            if step.get("status") != "pending":
                continue
            fname = skeleton.directive_filename(repo, step["title"])
            if _closed_title(f"{repo}: {step['title']}", queue):
                continue
            if len(out) >= max_directives:
                continue                          # stays `directive: ''`; runway counts it
            text = build_text(repo, m, step, fname, prev, check=check, stamp=stamp)
            out.append(SimpleNamespace(filename=fname, text=text, step=step,
                                       milestone=m, prev=prev))
            prev = fname
    return out


def write(repo_root, cand) -> Path:
    path = Path(repo_root) / "docs" / "directives" / cand.filename
    if path.exists():
        raise FileExistsError(cand.filename)     # the gate lists these first
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cand.text, encoding="utf-8")
    return path


def generate(repo_root, repo: str, data: dict, st, *, state_dir=None,
             max_directives: int = DEFAULT_MAX, dry_run: bool = False,
             stamp: str = "", seams=None, out=None) -> int:
    """Phase 2's write path; returns the command's exit code."""
    out = out or sys.stdout
    additions = skeleton.build(repo, data, st.roadmap)
    merged = existing(st.roadmap) + additions
    cands = candidates(repo, merged, st.queue, max_directives=max_directives,
                       stamp=stamp)
    kept, rejected = checks.gate(cands, repo_root, repo=repo,
                                 workspace_root=Path(repo_root).parent, seams=seams)
    generated = {c.filename for c in cands}
    names = {k.filename for k in kept}
    for k in [k for k in kept if k.prev in generated and k.prev not in names]:
        kept.remove(k)                           # a rejected dep orphans the chain
        rejected.append((k, ["its Depends-on was rejected"]))
    directives = {k.step["id"]: k.filename for k in kept}
    for k in kept:
        k.step["directive"] = k.filename
    text, err = skeleton.render(repo_root, repo, st.roadmap, additions,
                                step_directives=directives)
    if err:
        print(f"focus --plan: roadmap validation failed, nothing written: {err}",
              file=sys.stderr)
        return 2
    if not dry_run:
        (Path(repo_root) / "docs" / "ROADMAP.md").write_text(text, encoding="utf-8")
        for k in kept:
            write(repo_root, k)
    for cand, reasons in rejected:
        print(f"rejected: {cand.filename} - {'; '.join(reasons)}", file=out)
    for k in kept:
        for w in k.warnings:
            print(f"warning: {k.filename} - {w}", file=out)
    print(f"generated directives: {len(kept)}, lint errors: 0", file=out)
    print("Approved/Queued directives written: 0", file=out)
    if dry_run:
        print("dry run - nothing written", file=out)
    print(runway.report(len(kept), merged, None, state_dir, repo), file=out)
    return 0
