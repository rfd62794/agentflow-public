"""focus --plan phase 2, part 1: the roadmap skeleton.

M0 records the current shippable state (status done), then one milestone per
`done_when` bullet in order. Each milestone carries a work step - kind and
size keyword-mapped from the bullet text - and a `tests` verify step that
`needs` it, the pair that gives each milestone an internal Depends-on chain.
Titles are whole sentences, truncated only at a word boundary with `...` and
never above 90 characters - the RFDGameStudio hand-run cut at 120 mid-word.

`build` returns plain dicts in `yaml roadmap` shape; `render` merges them into
the file's own block through roadmap's private parse/order helpers and runs
`roadmap.validate` on the result - any error aborts with nothing written.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from agentflow_board import roadmap

MAX_TITLE = 90

# Bullet-text keyword -> step kind/size, first match wins; default docs/S.
_KIND_WORDS = [
    ("tests", ("test", "coverage", "suite")),
    ("fix", ("fix", "bug", "broken", "regress", "repair")),
    ("refactor", ("refactor", "restructure", "simplif", "split", "clean")),
    ("design", ("design", "spec", "plan", "decid", "architect")),
    ("feature", ("add", "build", "create", "implement", "new", "write", "grow")),
]
_SIZE_WORDS = [
    ("L", ("every", "each", "all", "whole", "across", "migrat")),
    ("M", ("pipeline", "system", "integrat", "workflow", "import", "sweep")),
]

_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")


def sentence(text: str, cap: int = MAX_TITLE) -> str:
    """The first sentence, or a word-boundary cut with `...` - never above cap."""
    text = " ".join(str(text).split())
    first = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
    if len(first) <= cap:
        return first
    cut = first[:cap - 3].rfind(" ")
    return first[:cut if cut > 0 else cap - 3].rstrip() + "..."


def _keywords(text: str) -> tuple[str, str]:
    low = str(text).lower()
    kind = next((k for k, words in _KIND_WORDS
                 if any(re.search(rf"\b{w}", low) for w in words)), "docs")
    size = next((s for s, words in _SIZE_WORDS
                 if any(re.search(rf"\b{w}", low) for w in words)), "S")
    return kind, size


def directive_filename(repo: str, title: str) -> str:
    """`<Repo>_<Short_Title>_Directive.md` - the hand-run's naming convention."""
    words = [w for w in _SLUG_RE.sub(" ", title).split() if w][:6]
    short = "_".join(w.capitalize() for w in words)[:48].strip("_") or "Step"
    return f"{repo}_{short}_Directive.md"


def _step(mid: str, n: int, title: str, detail: str, *, repo: str, kind: str,
          size: str, needs=(), status: str = "pending", value: int | None = None,
          accept: list | None = None) -> dict:
    step = {"id": f"{mid}.{n}", "title": title, "kind": kind, "size": size,
            "status": status, "directive": "", "detail": sentence(detail, 240),
            "accept": accept or [{"file": f"docs/directives/{directive_filename(repo, title)}"}]}
    if needs:
        step["needs"] = list(needs)
    if value is not None:
        step["value"] = value
    return step


def _milestone(mid: str, title: str, status: str, steps: list) -> dict:
    exits = [{"file": s["accept"][0]["file"]} for s in steps] or [{"file": "docs/ROADMAP.md"}]
    return {"id": mid, "title": title, "status": status, "exit": exits, "steps": steps}


def _first_free_id(rm) -> int:
    """The number the shippable-state milestone takes: 0 on a fresh roadmap
    (the spec's literal M0), else one past the highest M<n> in use - the
    bullets then take base+1..base+n without ever colliding."""
    used = {m.id for m in getattr(rm, "milestones", [])}
    nums = [int(mid[1:]) for mid in used
            if mid.startswith("M") and mid[1:].isdigit()]
    return max(nums) + 1 if nums else 0


def build(repo: str, data: dict, rm) -> list[dict]:
    """The appended milestones: M0 (done) then one per done_when bullet."""
    base = _first_free_id(rm)
    has_active = any(m.status == "active" for m in getattr(rm, "milestones", []))
    m0 = _milestone(f"M{base}", "The current state stays shippable.", "done",
                    [_step(f"M{base}", 1, "The state this plan was cut from stays green.",
                           "Baseline record for the focus run.", repo=repo, kind="docs",
                           size="S", status="done",
                           accept=[{"file": "docs/ROADMAP.md"}])])
    out = [m0]
    bullets = [str(b).strip() for b in (data.get("done_when") or []) if str(b).strip()]
    for i, bullet in enumerate(bullets, 1):
        mid = f"M{base + i}"
        kind, size = _keywords(bullet)
        work = _step(mid, 1, sentence(bullet), bullet, repo=repo, kind=kind,
                     size=size, value=3)
        verify = _step(mid, 2, sentence(f"Verify {sentence(bullet, 60)} by its own checks."),
                       f"Prove the step's own exit entries hold for: {bullet}", repo=repo,
                       kind="tests", size="S", needs=[work["id"]], value=2)
        status = "active" if i == 1 and not has_active else "pending"
        out.append(_milestone(mid, sentence(bullet), status, [work, verify]))
    return out


def render(repo_root, repo: str, rm, additions: list[dict],
           *, step_directives: dict | None = None) -> tuple[str | None, str | None]:
    """(new ROADMAP.md text, None) or (None, error): merged, then validated.

    An existing `yaml roadmap` block keeps every byte and every key it had -
    the additions append to its `milestones` list and `roadmap._ordered`
    re-renders keys in spec order, same as the module's own writers. A file
    with no block gains one at the end; a missing file is created.
    `step_directives` fills the `directive` field of existing steps by id -
    the swarm does the same when it creates a directive for a roadmap step."""
    path = Path(repo_root) / "docs" / "ROADMAP.md"
    try:
        old = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        old = ""
    blocks = roadmap._blocks(old.replace("\r\n", "\n"))
    if len(blocks) > 1:
        return None, f"ROADMAP.md: expected at most one `yaml roadmap` block, found {len(blocks)}"
    if blocks:
        try:
            data = yaml.safe_load(blocks[0][2])
        except yaml.YAMLError as exc:
            return None, f"ROADMAP.md: bad YAML: {exc}"
        if not isinstance(data, dict):
            return None, "ROADMAP.md: the `yaml roadmap` block is not a mapping"
        for m in data.get("milestones") or []:
            for s in m.get("steps") or []:
                if step_directives and s.get("id") in step_directives \
                        and not s.get("directive"):
                    s["directive"] = step_directives[s["id"]]
        data["milestones"] = (data.get("milestones") or []) + additions
        body = yaml.safe_dump(roadmap._ordered(data), sort_keys=False,
                              allow_unicode=True, width=4096)
        lines = old.replace("\r\n", "\n").split("\n")
        start, end, _ = blocks[0]
        lines[start + 1:end] = body.rstrip("\n").split("\n")
        new = "\n".join(lines)
    else:
        body = yaml.safe_dump(roadmap._ordered({"status": "draft", "approved": "",
                                                "milestones": additions}),
                              sort_keys=False, allow_unicode=True, width=4096).rstrip()
        block = f"```yaml roadmap\n{body}\n```"
        new = (old.rstrip() + "\n\n" + block + "\n") if old.strip() \
            else f"# Roadmap: {repo}\n\n{block}\n"
    errors = roadmap.validate(new)
    if errors:
        return None, "; ".join(errors)
    return new, None
