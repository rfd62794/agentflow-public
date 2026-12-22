"""Turn a Finding into a directive an agent can actually finish headless.

The rules block below is the expensive part. On 2026-09-19 ten dispatched Devin runs
died silently, every one on a refused tool call rather than on the work: a heredoc
commit, a `cat | head` pipe, a `;` chain, a TEMP write, an `rm` cleanup, an interpreter
probe. Devin's permission rules match by command PREFIX with no argument inspection, so
a refusal is not a prompt - it ends the run, and the queue goes on claiming the work is
in progress. Every line in RULES is one of those deaths.

A generated directive is also the one an agent reads with no human in the loop, so it
has to be harder than a hand-written one: the completion criteria must be checkable by
a command, and the escape hatch ("stop and report") has to be more attractive than
guessing.
"""

from __future__ import annotations

from agentflow_board import direction
from agentflow_loop import prompts

RULES = prompts.text("builder-rules")          # prompt_defs/builder-rules.md

_ADDITIVE = """
- **This change is purely additive.** Create the new file and change nothing else. If
  making it pass would require editing existing code, stop and report that instead -
  that is a finding worth more than the file."""


def _header(finding, entry: dict) -> str:
    return f"""# {finding.title}

## 1. Why this exists

This directive was generated from a workspace scan, not written by hand. It matched the
`{finding.kind}` category in the install's `backlog_policy.yaml`, which Robert authorised for
automatic dispatch:

> {" ".join((entry.get("why") or "").split())}

Nobody looked at this specific case before it was dispatched. Treat the finding as a
claim to verify, not as an instruction - §5 says what to do if it is wrong."""


def _scope(finding, entry: dict) -> str:
    paths = "\n".join(finding.paths) or "(see §3)"
    return f"""## 2. Scope

```
{paths}
```

At most {entry.get('max_files', 2)} file(s). A change that needs more than that is a
different task: stop and report it rather than widening this one."""


def _question_sheet() -> str:
    """The six questionnaire prompts verbatim from direction.QUESTIONS, each
    with its allowed answers. Built from the module so the sheet can never drift
    from what the channels actually ask."""
    out = []
    for i, (key, (prompt, options)) in enumerate(direction.QUESTIONS.items(), 1):
        line = f"{i}. **{key}** - {prompt}"
        if options:
            line += "\n   One of: " + ", ".join(f"`{o}`" for o in options)
        elif direction.FIELDS[key]["kind"] == "list":
            line += f"\n   Up to {direction.MAX_LIST_ITEMS} short lines."
        else:
            line += "\n   One line of free text."
        out.append(line)
    return "\n".join(out)


def _direction_answers(d) -> str:
    """The repo's own direction answers for the roadmap-drafting directive - the
    intent the draft must hang from - or the plainly stated absence of them."""
    interviewed = d is not None and not d.errors \
        and len(direction.unanswered(d)) < len(direction.QUESTIONS)
    if not interviewed:
        return ("This repo has not been interviewed; draft from the repo's own "
                "evidence and do not invent intent.")
    left = set(direction.unanswered(d))
    lines = ["This repo has been interviewed - the owner's answers, verbatim, are "
             "the intent this roadmap drafts against:",
             ""]
    for key in direction.QUESTIONS:
        if key in left:
            lines.append(f"{key}: (unanswered)")
            continue
        value = getattr(d, key)
        if isinstance(value, list):
            lines.append(f"{key}:")
            lines += [f"  - {item}" for item in value]
        else:
            lines.append(f"{key}: {value}")
    lines += ["",
              "Milestones come from `done_when` - each line is a milestone candidate. "
              "The `do_not` lines above are copied verbatim into this directive's "
              "never-list and into every directive generated for this repo: the work "
              "below may never do them. The drafter must not contradict `purpose` - "
              "where the code suggests a goal the owner did not state, the owner's "
              "answer wins."]
    return "\n".join(lines)


BODIES = {
    "missing-direction": """## 2. The question sheet

Six short questions decide what the swarm does with `{repo}`: `hours_per_week`
caps how much of the owner's week it may be offered, `stakes` decides whether a
merge may ever be automatic, and `do_not` is copied verbatim into every
directive generated for it.

To answer: `agentflow direction ask {repo}` asks the next unanswered question
and records the reply. In chat, `direction {repo} = <answer>` answers the
question being asked.

{questions}

Any question may be skipped - answer `-`, `skip`, `none`, `nothing` or `n/a` -
and a skip is recorded, so the question is not asked again.""",

    "untested-module": """## 3. The work

`{path}` has no tests, while other modules in the same folder do. Read it, then write
tests for the behaviour it actually has - not the behaviour its name suggests.

Cover the real branches: the success path, each error or empty case the code explicitly
handles, and any boundary the code itself tests for. Do not write a test that only
asserts the module imports, and do not assert on a value you had to read off the current
implementation without understanding why it is that value.

Follow the existing test file conventions in this repo. Read a neighbouring test first.

Verification: `{check}` ends with 0 failed, 0 skipped. Run exactly this command to
verify; do not run builds, type-checkers, process listings or other commands.""",

    "missing-readme": """## 3. The work

`{path}` has no README while its sibling packages do. Write one.

Read the package's code first - the README must describe what is actually there. Cover:
what this package is for, how it is used (a real call, taken from the code or its
tests), and what it depends on. Match the length and tone of a sibling package's README.

Do not describe intentions, roadmaps, or anything you cannot see in the code.""",

    "todo-marker": """## 3. The work

A marker at `{path}` reads:

> {detail}

Do the thing it names, then remove the marker.

If the marker turns out to describe a decision rather than a task - "should this be
configurable?", "revisit the approach here" - **do not guess**. Leave it in place and
report what it is really asking. A design question answered unilaterally by an agent is
worse than an open TODO.""",

    "failing-test": """## 3. The work

The repo's suite reports failing tests:

```
{detail}
```

Fix the code so they pass - or, if a test itself is wrong, prove it in the report.
**Never delete a failing test and never mark it skipped** to get green.

Verification: `{check}` ends with 0 failed, 0 skipped. Run exactly this command to
verify; do not run builds, type-checkers, process listings or other commands.""",

    "skipped-test": """## 3. The work

The repo's suite reports skipped tests:

```
{detail}
```

Make each skipped test run and pass, or delete it - with the reason in the
report - only when the behaviour it covered is gone. **Never re-skip a test to
get green.** Finish with 0 skipped.

Verification: `{check}` ends with 0 failed, 0 skipped. Run exactly this command to
verify; do not run builds, type-checkers, process listings or other commands.""",

    "coverage-below-target": """## 3. The work

`{path}` is the least-covered module in a repo below its coverage target. Add
tests for that one module only: cover the behaviour it actually has, following a
neighbouring test file's conventions.

Report the module's coverage percentage before and after.

Verification: `{check}` ends with 0 failed, 0 skipped. Run exactly this command to
verify; do not run builds, type-checkers, process listings or other commands.""",
    "missing-roadmap": r"""## 3. The work

This repo has no usable `yaml roadmap` block in `docs/ROADMAP.md`, so the swarm
has nothing to propel against. Draft one - and draft `docs/DIRECTION.md` first,
when that is missing too.

### What the owner has already said

{direction}

1. Read the repo's own evidence and nothing else: the README, `AGENTS.md` /
   `CLAUDE.md`, `docs/` (recent `docs/directives/` especially), and
   `git log --oneline -40`. Nothing outside the repo.
2. If `docs/DIRECTION.md` is missing, write it with the sections Purpose /
   Current state / Next steps / Definition of done / Do not / Sources of truth.
   Every claim comes from the repo's own evidence, with the source named.
3. Write `docs/ROADMAP.md` in the exact format below. **If the file already
   exists, keep ALL of its prose** - add the `yaml roadmap` block (and a short
   "Why these milestones" paragraph if there isn't one), and never delete
   existing text.
   - `status: draft`, `reviewed:` today's date, `stop_if:` one sentence - the
     condition that kills or parks this roadmap.
   - 2 to 4 milestones, the first `active`, each with 1-3 **checkable** exit
     entries. A `test` entry uses the repo's documented test command{suite} and
     runs in the repo root.
   - 2-5 steps per milestone. **Every** step gets `size`, `value`, and at least
     one `accept` entry (the same `test`/`file`/`grep` shape as a milestone
     `exit` - it is how the swarm proves the step finished). Use `needs` to
     name the step ids that must finish first, where order matters. Size steps
     so one agent run finishes one step: S is under 30 minutes, M is about one
     run, and L means split it unless it is a design step.
   - Milestones come from the repo's own stated next steps and unfinished
     work - no invented features.
4. Change nothing else. Commit the files you wrote. Report the milestones in
   one line each.

The format (the `RFDGameStudio` lines are the spec's example - substitute this
repo's name and its own evidence):

````markdown
# Roadmap: RFDGameStudio

Why these milestones, in plain words.

```yaml roadmap
status: draft            # draft | approved
approved: ""             # "2026-09-22 Robert" once approved
reviewed: "2026-09-22"   # last human or model review - the swarm re-plans when stale
replan_after_days: 14    # reviewed older than this -> stale (default 14)
stop_if: "One sentence - the condition that kills or parks this roadmap."
revive_if: ""            # parked repos only: what would revive it
milestones:
  - id: M1
    title: Every published game has a way back to the arcade
    status: active       # pending | active | done | blocked
    exit:                # all must hold for the milestone to be done
      - test: "cd ts && npx vitest run"          # command exits 0 (run in the repo root)
      - file: "ts/src/ui/GameShell.tsx"         # path exists
      - grep: {{path: "data/arcade.json", pattern: "\"exit\""}}   # regex found in file
    steps:
      - id: M1.1
        title: Adopt GameShell in the three remaining games
        kind: refactor   # tests | docs | refactor | fix | feature | design
        size: M          # S < 30 min | M one agent run | L = split it
        value: 4         # 1-5, how much it moves the milestone
        needs: []        # step ids in this roadmap that must be done first
        status: pending  # pending | queued | done
        directive: ""    # filled by the swarm when it creates one
        detail: One paragraph - what, and why it moves the milestone.
        accept:          # at least one - how the swarm proves the step is done
          - test: "cd ts && npx vitest run"
```
````

Rules: ids are stable; at most one milestone `active`; `exit` and `accept`
checks are only `test`, `file`, `grep` (no arbitrary shell beyond `test`, which
runs with a 15-minute timeout in the repo root); and **any value containing a
colon must be quoted, or written as a `>-` folded block** - an unquoted
`title: Phase 2: the thing` breaks the YAML parse (three drafted roadmaps
failed to load for exactly this).

Verify with `git status --porcelain`: it must show only `docs/DIRECTION.md` and
`docs/ROADMAP.md`. Paste the `yaml roadmap` block from your `docs/ROADMAP.md`
into your report.""",
}

DEFAULT_BODY = """## 3. The work

{title}

Read the surrounding code before changing anything, and keep the change inside §2."""


CHECKS = {
    "untested-module": "python -m pytest -q",
    "missing-readme": "git diff --stat",
    "todo-marker": "python -m pytest -q",
    # The quality-floor kinds verify with the repo's own suite command; the caller
    # passes it in from the policy's checks table. These are only fallbacks.
    "failing-test": "python -m pytest -q",
    "skipped-test": "python -m pytest -q",
    "coverage-below-target": "python -m pytest -q",
    "missing-roadmap": "git status --porcelain",
}


def _question_directive(finding, entry: dict) -> str:
    """A missing-direction directive is a question sheet for the repo's owner,
    not a work order: assigned to `robert` and never dispatched, so it carries
    no rules block, no completion criteria and no check marker. It still names
    the command that proves the interview done - the lint counts every
    directive, question sheets included (2026-10-08)."""
    body = BODIES["missing-direction"].format(repo=finding.repo,
                                              questions=_question_sheet())
    why = " ".join((entry.get("why") or "").split())
    if why:
        why = f"\n> {why}\n"
    return f"""# {finding.title}

## 1. Why this exists

A workspace scan found `{finding.repo}` without a finished direction interview -
the questionnaire is the default entry point for every repo, so the swarm files
the questions itself. This directive is assigned to `robert` and stays Queued:
it is never auto-approved and never dispatched.
{why}
{body}

## 3. Verification

`uv run agentflow direction show {finding.repo}` ends with `unanswered: none - all six answered` - every question carries a recorded answer (a skip counts).

## Report

Run the command above and paste its last lines.
"""


def build(finding, entry: dict, *, check: str | None = None, suite: str | None = None,
          direction=None) -> str:
    """Render the full directive markdown, without the queue block.

    The queue block is appended by the writer, because that is the part the queue owns
    and this module must not be able to forge a Policy row.

    `suite` is the repo's own test command (the policy's `quality.checks.<repo>.suite`
    when it has one); bodies that ask for `test` checks name it. `direction` is the
    repo's loaded Direction (or None); the missing-roadmap body inlines the answers.
    """
    if finding.kind == "missing-direction":
        return _question_directive(finding, entry)
    check = check or CHECKS.get(finding.kind, "python -m pytest -q")
    body = BODIES.get(finding.kind, DEFAULT_BODY).format(
        path=finding.paths[0] if finding.paths else finding.key,
        detail=finding.detail or finding.title,
        title=finding.title,
        check=check,
        suite=f" (`{suite}`)" if suite else "",
        direction=_direction_answers(direction),
    )
    rules = RULES + (_ADDITIVE if finding.kind in ("untested-module", "missing-readme",
                                                 "missing-roadmap") else "")

    return f"""{_header(finding, entry)}

{_scope(finding, entry)}

{body}

{rules}

## Verification

```
{check}
```

## 5. If the finding is wrong

The scan that produced this can be wrong: a module may be tested somewhere the scan did
not look, a README may live one level up, a marker may already be resolved. If so, stop,
report Blocked, and state what the scan missed. That report is how the finder gets
fixed, and it is worth more than the work would have been.

## 6. Completion criteria

- [ ] `{check}` passes.
- [ ] Nothing outside §2 was modified.
- [ ] Nothing was deleted.
- [ ] If anything was refused or the finding was wrong, it is reported rather than worked around.

## 7. Report

What you changed and why. The real output of the check command, pasted. Anything about
the finding that was inaccurate. And any refused command, verbatim.

<!-- check: {check} -->
"""
