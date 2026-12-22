"""`agentflow focus --plan <repo>`: prefill the questionnaire, then draft a
roadmap skeleton and a Draft directive set with a runway number.

Two phases: with no `--answers` the command prints the repo's state read-only
and writes the pre-filled questionnaire; with `--answers FILE` (a human's
`answered:` stamp required) it generates the skeleton and the Draft set.
`plan` is the orchestrator; the work lives one job per sibling module."""

import sys
from datetime import date, datetime
from pathlib import Path

from agentflow_loop.focus_plan import prefill, runway, scaffold


def _answers_path(root: Path, value) -> Path:
    p = Path(str(value))
    return p if p.is_absolute() else root / p


def plan(repo: str, settings, *, answers=None, dry_run: bool = False,
         max_directives: int = 12, today=None, out=None, seams=None) -> int:
    out = out or sys.stdout
    if repo in set(getattr(settings, "protected", ()) or ()):
        print(f"focus --plan: {repo} is protected - nothing was read", file=sys.stderr)
        return 2
    root = Path(settings.workspace) / repo
    st = prefill.load_state(root, seams=seams)
    print(prefill.summary(repo, st), file=out)
    day = str(today or date.today())
    if answers is None:
        path = prefill.questionnaire_path(root, repo, day)
        if not dry_run:
            prefill.write(root, repo, st, day, path)
        print(f"{'would write' if dry_run else 'wrote'} questionnaire {path}", file=out)
        print(runway.report(0, [], st.roadmap, getattr(settings, "state_dir", None),
                            repo), file=out)
        return 0
    data = prefill.read_answers(_answers_path(root, answers))
    if isinstance(data, str):
        print(f"focus --plan: {data}", file=sys.stderr)
        return 2
    return scaffold.generate(root, repo, data, st,
                             state_dir=getattr(settings, "state_dir", None),
                             max_directives=max_directives, dry_run=dry_run,
                             stamp=datetime.now().strftime("%Y-%m-%d %H:%M"),
                             out=out)
