"""`agentflow merge-unblock`: put every open PR in exactly one bucket with one
next action and owner, so the owner only reads what truly needs them.

It adds no gate and relaxes none. The verdicts come from the code that already
decides merges: merge_review.review_hold (the review half), then
merge_defer.gather_facts + defer_reason (what `agentflow merge` defers on).
It never merges, approves, records a review or posts on a PR. `apply` does two
cheap, repeatable things: file the missing shared verify request for a reviewed
head (never beside an open or answered one, at most `limit` per run) and write
the review work list under <state_dir>.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

from agentflow_loop import (default_base, merge_builder, merge_defer,
                            merge_hold_clear, merge_hold_rules, merge_identity,
                            merge_peer_evidence, merge_ready,
                            merge_review, review_step, safe_merge, verify_ledger,
                            verify_lane_requests)
from agentflow_board.prs import PR_LIST_LIMIT

# bucket -> (heading, who acts). Table order is the summary order.
BUCKETS = {
    "mergeable": ("mergeable now", "overseer"),
    "verify": ("needs verify", "verify lane"),
    "review": ("needs review", "reviewer subagent"),
    "changes": ("changes requested", "builder"),
    "comment": ("held by a comment at this head", "overseer"),
    "conflicted": ("conflicted", "builder"),
    "draft": ("draft", "builder"),
    "stacked": ("stacked on another branch", "overseer"),
    "gate": ("held by the merge gate", "owner or a rule change"),
    "owner": ("needs the owner", "owner"),
    "unread": ("could not be read", "overseer"),
}
NEXT_ORDER = ("mergeable", "verify", "review", "comment", "changes", "conflicted",
              "stacked", "draft", "unread")
NEXT_N = 5
OWNER_N = 10                 # owner rows on the one-screen summary; --all shows the rest
WORKERS = 8                  # parallel `gh pr view` reads
# GitHub computes `mergeable` lazily: the first read after the base moves says
# UNKNOWN and only starts the computation. Re-read those after these waits.
_UNKNOWN_WAITS_S = (5, 10)
REQUESTER = "agentflow-merge-unblock"
VIEW_FIELDS = ("files,comments,headRefOid,isDraft,baseRefName,mergeable,author,body,"
               "labels,isCrossRepository")
# Stored-report outcomes where the suite never judged the head: verify again.
_NO_VERDICT_RUNS = ("inconclusive", "queue-timeout", "resource-kill", "verify-error",
                    "died")
# A comment that states a rejection. The gate holds on far more than this (any
# comment at the head that mentions a verdict or a merge); this only decides
# whether there is something for the builder to fix.
_ASKS_CHANGES = re.compile(
    r"(?i)changes[-_ ](needed|requested)|needs[-_ ]changes|"
    r"verdict\W+(reject|block|hold|do.not.merge)")


@dataclass
class Item:
    number: int
    title: str
    bucket: str
    action: str
    detail: str = ""
    head: str = ""
    branch: str = ""
    base: str = ""
    fork: bool = False


class _CachedLedger:
    """The shared verify ledger read once per sweep for classification; `read`
    after `refresh` sees the remote again, and `append` passes through."""

    def __init__(self, inner):
        self.inner, self._records = inner, None

    def read(self) -> list:
        if self._records is None:
            self._records = list(self.inner.read())
        return self._records

    def refresh(self) -> list:
        self._records = None
        return self.read()

    def append(self, rec: dict, message: str = "") -> None:
        self.inner.append(rec, message)
        self._records = None


def default_seams(repo_root, settings):
    """safe_merge's seams (gh, git, diff, directive_status) plus the ledger and
    the base branch - everything this command reads or writes goes through one
    fakeable namespace."""
    seams = safe_merge.default_seams(repo_root, settings)
    try:
        inner = verify_lane_requests.default_ledger(settings)
    except Exception:                                                    # noqa: BLE001
        inner = None
    seams.ledger = _CachedLedger(inner) if inner is not None else None
    seams.default_branch = lambda: default_base.resolve_base(repo_root)
    return seams


def checkout_root(path) -> Path:
    """The primary checkout behind `path`: a linked worktree's folder name is
    not the repo name the review, verify and ledger records are keyed by."""
    path = Path(path).resolve()
    try:
        r = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute",
             "--git-common-dir"], capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL, creationflags=merge_ready._NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return path
    common = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    return common.parent if common is not None and common.name == ".git" else path


def protected_names(settings) -> set:
    return set(merge_ready.PROTECTED) | set(getattr(settings, "protected", None) or ())


def _view(seams, slug, number) -> dict | None:
    out = seams.gh("pr", "view", str(number), "--repo", slug, "--json", VIEW_FIELDS)
    try:
        data = json.loads(out) if out else None
    except ValueError:
        return None
    return data if isinstance(data, dict) and "comments" in data else None


def _views(seams, slug, prs) -> list:
    sleep = getattr(seams, "sleep", None) or time.sleep
    with ThreadPoolExecutor(WORKERS) as pool:
        def read(rows):
            return list(pool.map(lambda p: _view(seams, slug, p["number"]), rows))
        views = read(prs)
        for wait in _UNKNOWN_WAITS_S:
            unknown = [n for n, v in enumerate(views)
                       if v and v.get("mergeable") == "UNKNOWN"]
            if not unknown:
                break
            sleep(wait)
            for n, view in zip(unknown, read([prs[n] for n in unknown])):
                views[n] = view or views[n]
    return views


def _needs_robert_text(view, settings=None, builder=None) -> str:
    """The first needs-robert: hold still standing - merge_hold_clear, the
    predicate the merge gate defers through, so a cleared hold reads cleared
    here too and Robert's own hold never does."""
    for body in merge_hold_clear.view_holds(
            view, merge_peer_evidence.trusted_logins(settings), builder=builder):
        return " ".join(body.split())[:120]
    return ""


def _asked_for_changes(settings, repo: str, branch: str, head: str, view) -> bool:
    """A stored NEEDS_CHANGES verdict, or a comment naming this head that says so."""
    reviews = getattr(settings, "reviews", None)
    stored = review_step.stored_verdict(Path(reviews), repo, branch, head) if reviews else None
    if stored is not None and stored.get("verdict") == "NEEDS_CHANGES":
        return True
    short = head[:7].lower()
    return any(short in body.lower() and _ASKS_CHANGES.search(body)
               for body in ((c.get("body") or "") for c in view.get("comments") or []))


def classify(pr: dict, view: dict | None, *, repo: str, repo_root, settings, seams,
             slug: str, base: str, actor: str) -> Item:
    """The one bucket for one open PR; first match wins, and a doubt is never
    `mergeable`."""
    n = pr["number"]
    branch = pr.get("headRefName") or ""
    view = view or {}
    head = view.get("headRefOid") or pr.get("headRefOid") or ""
    pr_base = view.get("baseRefName") or pr.get("baseRefName") or ""

    def item(bucket, action, detail=""):
        return Item(n, pr.get("title") or "", bucket, action, detail, head=head,
                    branch=branch, base=pr_base,
                    fork=bool(view.get("isCrossRepository")))

    def unread(why):
        return item("unread", "rerun `agentflow merge-unblock`", why)

    def review(why):
        return item("review", "fresh subagent reviews, then `agentflow review-record "
                    f"{repo} {n} --head {head}`", why)

    def verify(why):
        return item("verify", f"`agentflow verify request {repo} {branch}@{head[:12]} "
                    f"--pr {n}` (--apply files it)", why)

    def changes(why):
        return item("changes", "fix the findings and push a new head", why)

    conflicted = f"merge {base} into the branch and push"
    if not view:
        return unread("gh pr view failed")
    try:                                 # the queue row's builder; none: nothing clears
        built = merge_builder.row_builder(merge_review._row_log(repo_root, branch))
    except Exception:                                                # noqa: BLE001
        built = None
    hold = _needs_robert_text(view, settings, built)
    if hold:
        return item("owner", "answer the hold", hold)
    if view.get("isDraft", pr.get("isDraft")):
        return item("draft", "finish and mark ready, or close with proof")
    if pr_base != base:
        return item("stacked", f"merge the parent first, then retarget to {base}",
                    f"based on {pr_base}")
    if view.get("mergeable") == "CONFLICTING":
        return item("conflicted", conflicted)
    why = merge_review.review_hold(settings, repo_root, branch, head, view)
    if why == merge_review.CHANGES_NEEDED:
        if _asked_for_changes(settings, repo, branch, head, view):
            return changes("a review asked for changes")
        return item("comment", "read it; the gate holds this head, so push a new head "
                    "and record the review with `review-record`",
                    "a comment names this head without a countable verdict")
    if why in (merge_review.NO_VERDICT, merge_review.SELF_REVIEW,
               merge_review.NOT_ELIGIBLE):
        return review(why)
    if why:
        return unread(why)
    try:
        builder = merge_builder.builder_of(
            view, merge_review._row_log(repo_root, branch), settings)
        facts = merge_defer.gather_facts(
            view, repo=repo, actor=actor, expected_base=base, n=n, branch=branch,
            head=head, settings=settings, seams=seams, slug=slug,
            repo_root=repo_root, builder=builder, hold_builder=built)
    except Exception as exc:                                             # noqa: BLE001
        return unread(f"gate lookup failed: {type(exc).__name__}")
    if facts.lookup_errors:
        return unread("lookup failed: " + ", ".join(map(str, facts.lookup_errors)))
    if facts.mergeable == "CONFLICTING":
        return item("conflicted", conflicted)
    report = facts.report
    if report is None:
        return verify("no verify evidence on this head")
    if not report.get("safe"):
        outcome = str(report.get("outcome") or "")
        if outcome in _NO_VERDICT_RUNS:
            return verify(f"last run gave no verdict ({outcome})")
        if outcome == "conflict":
            return item("conflicted", conflicted)
        return changes("verify is red on this head")
    # Reviewed and verified: only now does a reserved path reach the owner.
    files = facts.files or []
    reserved = _reserved_reasons(files, branch=branch, diff=facts.diff or "",
                                 directive_status=facts.directive_status)
    owners = _owner_reasons(repo, files, facts.diff or "")
    if owners:
        return item("owner", "merge or refuse it yourself",
                    "; ".join(owners + reserved))
    reason = merge_defer.defer_reason(facts)
    if reason is None:
        return item("mergeable", f"`agentflow merge {repo} {n} --apply`")
    if reason.startswith(("declared class", "verifier is", "no verifier",
                          "builder unknown", "verified sha", "no verified sha")):
        return verify(reason)
    if reason.startswith("gh reports mergeable"):
        return unread(reason)
    return item("gate", "owner merges it, or the rule changes",
                "; ".join(reserved) or reason)


def _owner_reasons(repo: str, files, diff: str) -> list[str]:
    """Every deploy, publish or secrets reason on the diff. The gate names only
    the first hold it meets, so these are checked one by one: a dependency hold
    must not hide a CI change or a secret."""
    def matching(patterns):
        return sorted(f for f in files if any(fnmatch.fnmatch(f, p) for p in patterns))

    ci = dict(merge_ready.HOLD_PATHS)["CI or deploy config"]
    found = [("a blog repo", "blog" in repo.lower()),
             ("touches blog publishing", matching(merge_defer._BLOG_PATHS)),
             ("touches CI or deploy config", matching(ci)),
             ("touches deploy/publish/visual paths", merge_hold_rules.deploy_hits(files)),
             ("changes a secrets file",
              [f for f in files if Path(f).name.lower() in merge_defer._SECRET_FILES]),
             ("secrets-looking added line", merge_defer._secret_diff(diff))]
    return [label for label, hit in found if hit]


def _reserved_reasons(files, *, branch: str, diff: str, directive_status) -> list[str]:
    """merge_ready.hold_reason asked once per label, so every hold is named."""
    found = []
    for _label, patterns in merge_ready.HOLD_PATHS:
        subset = [f for f in files if any(fnmatch.fnmatch(f, p) for p in patterns)]
        why = subset and merge_ready.hold_reason(
            subset, branch=branch, diff=diff, directive_status=directive_status)
        if why and why not in found:
            found.append(why)
    return found


def _open_or_answered(records, repo: str, head: str) -> str:
    """"open" / "answered" / "" for this head's requests on the ledger. An
    expired or requeued request with no result is neither."""
    found = ""
    for slot in verify_ledger._fold(records).values():
        req = slot.get("request") or {}
        sha = str(req.get("sha") or "").lower()
        if req.get("repo") != repo or not sha or not head.lower().startswith(sha):
            continue
        if "result" in slot:
            found = found or "answered"
        elif "unclaimed" not in slot and "requeued" not in slot:
            return "open"
    return found


def file_requests(items, *, repo: str, repo_root, settings, seams, apply: bool,
                  limit: int) -> list[str]:
    """One line per `verify` item: filed / would file / why not. At most `limit`
    new requests; the ledger is re-read before each write. Items past the limit
    are still checked, so one already being served says so."""
    todo = sorted((i for i in items if i.bucket == "verify"), key=lambda i: i.number)
    if not todo:
        return []
    ledger = getattr(seams, "ledger", None)
    if ledger is None:
        return ["no verify ledger on this install ([mailbox] relay) - nothing filed"]
    lines, filed = [], 0
    for i in todo:
        try:
            records = ledger.refresh() if filed < limit else ledger.read()
            state = _open_or_answered(records, repo, i.head)
            if state:
                i.detail += f"; a verify request is {state}"
                if state == "answered":
                    i.action = "read the verify result on the PR, then re-request by hand"
                else:
                    i.action = "wait for the verify lane"
                continue
            if filed >= limit:
                continue
            if i.fork or not i.branch or not i.head:
                lines.append(f"#{i.number} not filed: a fork or unnamed branch cannot be pinned")
                continue
            if not apply:
                lines.append(f"#{i.number} would file a verify request")
                filed += 1
                continue
            rec = verify_ledger.request(
                ledger, repo, f"{i.branch}@{i.head}", requester=REQUESTER, pr=i.number,
                base=i.base or "main", settings=settings, repo_root=repo_root,
                git=getattr(seams, "git", None))
        except Exception as exc:                                         # noqa: BLE001
            # a ledger that cannot be read or written files nothing further
            lines.append(f"#{i.number} not filed: {type(exc).__name__}: {exc}"[:200])
            break
        i.detail += f"; filed {rec['id']}"
        i.action = "wait for the verify lane"
        lines.append(f"#{i.number} filed {rec['id']}")
        filed += 1
    return lines


def review_list(items, repo: str) -> str:
    rows = sorted((i for i in items if i.bucket == "review"), key=lambda i: i.number)
    return "".join(f"#{i.number}\t{repo}\t{i.head}\t{i.branch}\t{i.title}\n" for i in rows)


def sweep(repo_root, *, settings, slug: str | None = None, apply: bool = False,
          limit: int = 3, seams=None) -> dict:
    """{"repo", "slug", "error", "items", "requests", "review_list", "truncated"}."""
    repo_root = Path(repo_root)
    repo = repo_root.name
    result = {"repo": repo, "slug": slug or "", "error": "", "items": [], "requests": [],
              "review_list": "", "truncated": False}
    protected = protected_names(settings)
    # refused before any gh call - by folder name first, then by slug
    if repo in protected:
        result["error"] = f"{repo} is protected; not read. The owner handles it."
        return result
    slug = slug or merge_ready.slug_of(repo_root)
    result["slug"] = slug or ""
    if not slug:
        result["error"] = "no github origin to read PRs from"
        return result
    if slug.split("/")[-1] in protected:
        result["error"] = f"{slug} is protected; not read. The owner handles it."
        return result
    seams = seams or default_seams(repo_root, settings)
    prs = merge_ready.list_prs(seams, slug)
    if prs is None:
        result["error"] = "gh pr list failed (is gh installed and logged in?)"
        return result
    result["truncated"] = len(prs) >= PR_LIST_LIMIT
    base = seams.default_branch()
    actor = merge_identity.resolve_actor()
    if actor in merge_defer._NO_MERGE_ACTORS:
        actor = REQUESTER        # classification only: nothing here merges
    views = _views(seams, slug, prs)
    items = [classify(pr, view, repo=repo, repo_root=repo_root, settings=settings,
                      seams=seams, slug=slug, base=base, actor=actor)
             for pr, view in zip(prs, views)]
    items.sort(key=lambda i: i.number)
    result["items"] = items
    result["requests"] = file_requests(
        items, repo=repo, repo_root=repo_root, settings=settings, seams=seams,
        apply=apply, limit=max(0, limit))
    text = review_list(items, repo)
    state_dir = getattr(settings, "state_dir", None)
    if apply and state_dir:
        path = Path(state_dir) / "merge-unblock" / f"{repo}.review.tsv"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            result["review_list"] = str(path)
        except OSError as exc:
            result["error"] = f"could not write the review list: {exc}"
    return result


def _row(i: Item, *, action: bool = True) -> str:
    tail = i.action if action else (i.detail or i.action)
    return f"  #{i.number} {i.title[:48]} - {tail}"


def render(result: dict, *, apply: bool, show_all: bool = False) -> str:
    """One screen: counts, the next five, and only what waits on the owner -
    the owner bucket, then what the merge gate holds."""
    mode = "apply" if apply else "dry run"
    head = f"merge-unblock {result['slug'] or result['repo']} ({mode})"
    if result["error"] and not result["items"]:
        return f"{head}\n  {result['error']}"
    items = result["items"]
    lines = [f"{head} - {len(items)} open"]
    if result["truncated"]:
        lines.append(f"  listing stopped at {PR_LIST_LIMIT}; there may be more")
    for key, (label, who) in BUCKETS.items():
        n = sum(i.bucket == key for i in items)
        if n:
            lines.append(f"  {n:>4}  {label} ({who})")
    order = {k: n for n, k in enumerate(NEXT_ORDER)}
    todo = sorted((i for i in items if i.bucket in order and i.action != "wait for the verify lane"),
                  key=lambda i: (order[i.bucket], i.number))
    if todo:
        lines.append("next:")
        lines += [_row(i) for i in todo[:NEXT_N]]
    owner = [i for key in ("owner", "gate") for i in items if i.bucket == key]
    lines.append(f"needs the owner: {len(owner) or 'nothing'}")
    shown = owner if show_all else owner[:OWNER_N]
    lines += [_row(i, action=False) for i in shown]
    if len(owner) > len(shown):
        lines.append(f"  +{len(owner) - len(shown)} more: "
                     + ", ".join(f"#{i.number}" for i in owner[len(shown):]))
    if result["requests"]:
        lines.append("verify requests: " + "; ".join(result["requests"]))
    n_review = sum(i.bucket == "review" for i in items)
    if n_review:
        lines.append(f"review list ({n_review}): "
                     + (result["review_list"] or "--apply writes it to the state dir"))
    if result["error"]:
        lines.append(result["error"])
    if show_all:
        for key, (label, _who) in BUCKETS.items():
            rows = [i for i in items if i.bucket == key]
            if rows:
                lines.append(f"{label}:")
                lines += [_row(i) + (f" [{i.detail}]" if i.detail else "") for i in rows]
    return "\n".join(lines)


def main(args, *, settings) -> int:
    if args.apply:
        refusal = merge_identity.refuse_if_dispatched()
        if refusal:
            print(f"merge-unblock: {refusal}")
            return 3
    targets = args.repo or ["."]
    if args.slug and len(targets) > 1:
        print("merge-unblock: --slug goes with a single --repo")
        return 2
    actor = merge_identity.resolve_actor()
    results, rc = [], 0
    for target in targets:
        found = safe_merge.resolve_repo(target)
        if found is None:
            print(f"merge-unblock: no repo {target!r}")
            rc = 2
            continue
        repo_root = checkout_root(found)
        denied = args.apply and merge_identity.repoman_refusal(actor, repo_root.name)
        if denied:
            print(f"merge-unblock: {denied}")
            rc = 3
            continue
        result = sweep(repo_root, settings=settings, slug=args.slug, apply=args.apply,
                       limit=args.limit)
        results.append(result)
        rc = rc or (1 if result["error"] else 0)
        if not args.json:
            print(render(result, apply=args.apply, show_all=args.all))
    if args.json:
        print(json.dumps([dict(r, items=[asdict(i) for i in r["items"]]) for r in results]))
    return rc
