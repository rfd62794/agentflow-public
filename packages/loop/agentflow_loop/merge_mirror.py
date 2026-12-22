"""Mirror a just-merged base to the checkout's other GitHub forks, ff-only.

The two-fork topology (origin = mirror copy, upstream = canonical) means a PR
merged on one fork leaves the other's base behind - the old "whoever pushes,
pushes to both" chore nobody owned. After a merge lands and the post-merge
base re-verify is green, every OTHER GitHub remote of the repo that has the
same repo name under another owner gets `<merged>/<base>` fast-forwarded
onto its `<base>`: fetch both, `<other>/<base>` an ancestor of
`<merged>/<base>` and different -> push `<merged>/<base>:refs/heads/<base>`
(a plain refspec, no `+`, no --force); equal -> nothing; diverged or other
ahead -> left alone with a needs-robert line. A mirror problem is reported
and logged, never retried with force, and never turns a completed merge
into an error exit.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import merge_remotes


def _tip(git, repo_root, ref) -> str:
    code, out = git(repo_root, "rev-parse", "--verify", "-q", ref)
    return out.split()[0] if code == 0 and out.split() else ""


def mirror(repo_root, *, remote: str, slug: str, base: str,
           git, push, apply: bool) -> list[dict]:
    """One row per other-owner GitHub remote of the same repo name:
    {"other", "result", "detail"} with result mirrored | skipped | failed |
    would. `push` is the seams.mirror seam push(remote, refspec) ->
    (code, out); `git` the git(repo, *args) seam."""
    rows = []
    repo_name = Path(repo_root).name.lower()
    for ref in merge_remotes.github_remotes(repo_root, git):
        if not ref.slug or remote in ref.names:
            continue
        if slug and ref.slug.lower() == slug.lower():
            continue                            # the merged fork itself
        if ref.slug.split("/")[-1].lower() != repo_name:
            continue                            # a different repo entirely
        other = ref.name
        git(repo_root, "fetch", "-q", remote)   # best effort, both sides
        git(repo_root, "fetch", "-q", other)
        merged_tip = _tip(git, repo_root, f"{remote}/{base}")
        other_tip = _tip(git, repo_root, f"{other}/{base}")
        if other_tip == merged_tip:
            continue                            # already equal: nothing
        code, _ = git(repo_root, "merge-base", "--is-ancestor",
                      f"{other}/{base}", f"{remote}/{base}")
        if code != 0 or not merged_tip:
            rows.append({"other": other, "result": "skipped",
                         "detail": f"mirror: {other}/{base} is not a "
                                   f"fast-forward of {remote}/{base} - "
                                   "left alone, needs-robert"})
            continue
        refspec = f"{remote}/{base}:refs/heads/{base}"
        if not apply:
            rows.append({"other": other, "result": "would",
                         "detail": f"would mirror {base} to {other}"})
            continue
        code, out = push(other, refspec)
        if code == 0:
            rows.append({"other": other, "result": "mirrored",
                         "detail": f"mirrored {base} to {other} "
                                   f"({merged_tip[:12]})"})
        else:
            rows.append({"other": other, "result": "failed",
                         "detail": f"mirror push to {other} failed: "
                                   f"{str(out).strip()[:160]}"})
    return rows
