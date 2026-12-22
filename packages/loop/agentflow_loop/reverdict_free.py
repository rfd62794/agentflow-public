"""The free lane's re-verdict path: did the delta fix finding X?

Owner-approved scope: re-verdicts on trivial deltas - "did finding X get
fixed on the delta?" - ride the free lane instead of a spawned subagent.
An operator or substitute reviewer hands one item,
{pr, branch, base_head, new_head, findings[]}, plus the delta itself
(item["diff"], or item["repo"] for a `git diff base..new` through the
injectable git seam) and gets back a structured
{verdict: fixed|not-fixed|unclear, per_finding: [...]} plus the raw reply.

One client.ask(kind="verify") call, no retry: the client's own provider
fall-through is the only rotation and every failure - no findings, no
delta, a git error, the guard's refuse, a failed ask, an unparsable reply -
folds into the (False, reason, meta) return. Nothing here raises.

Scrub order is the lane's own: the raw diff is egress-scrubbed before the
DIFF_LIMIT cut (a mid-token slice leaves a token prefix a shape no longer
matches), the assembled prompt then crosses free_persona_call.guard -
protected-repo and [free] deny_terms refusals - before client.ask's own
egress hook sees it once more.

The reply is read with prompt_library.extract_block's contract - a fenced
```json block or a bare object anywhere in the text, the last qualifying
object wins. That helper lives on feat/prompt-library today, so the import
below falls back to a vendored scan until the branch merges; both do the
same raw_decode walk runner._json_object and review_step.salvage_result
already keep.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from agentflow_free import client
from agentflow_loop import free_persona_call, free_shadow_scrub

try:                                        # the real helper, once it merges
    from directive_queue_mcp.prompt_library import extract_block as _extract_block
except Exception:                           # noqa: BLE001 - feat/prompt-library only today
    _extract_block = None

VERDICTS = ("fixed", "not-fixed", "unclear")
_DIFF_LIMIT = 12000     # reviewer_shadow's cap - scrub-then-truncate, same rule
# base/new reach `git diff {base}..{new}` unchecked otherwise - a leading
# dash reads as a flag. Heads are shas (cli's --base/--head say so), so a
# sha-ish shape is the whole contract.
_SHA = re.compile(r"[0-9a-f]{4,40}")

_PROMPT = """\
You are re-checking a code review's findings against a newer push. A reviewer listed the
findings below{target}; commits landed since and the delta shown is `git diff {base}..{new}`.
For EACH finding decide only whether this delta resolves it:
  fixed     - the delta removes or resolves what the finding names
  not-fixed - the finding still applies after the delta
  unclear   - the delta shows too little to tell
Judge the delta only: do not re-review the branch and do not look for new problems.

Findings:
{findings}

Delta (git diff {base}..{new}):
{diff}

Keep the reply short - one verdict, then one line per finding.

Output contract: the reply ends with a JSON object {{"verdict": "fixed" | "not-fixed" |
"unclear", "per_finding": [{{"finding": "F1", "verdict": "fixed" | "not-fixed" | "unclear",
"note": "<one line>"}}]}}. The top verdict is "fixed" only when every listed finding is fixed,
"not-fixed" when any still applies, otherwise "unclear". The reader accepts a fenced ```json
block or a bare object anywhere in the reply."""


def _finding_text(f) -> str:
    """One finding as the prompt names it: dicts (reviewer_json's
    file/line/severity/cause_class or any scenario/text/concern/reason/
    detail/cause carrier) render as `file:line what`; anything else is
    used verbatim."""
    if isinstance(f, dict):
        where = str(f.get("file") or f.get("path") or "-")
        line = f.get("line")
        desc = str(f.get("scenario") or f.get("text") or f.get("concern")
                   or f.get("reason") or f.get("detail") or f.get("cause")
                   or "")
        tags = [str(f[k]) for k in ("severity", "cause_class") if f.get(k)]
        what = " ".join(tags + ([desc] if desc else []))
        loc = f"{where}:{line}" if line is not None else where
        return f"{loc} {what}".strip()
    return str(f)


def build_prompt(item: dict, diff: str) -> str:
    """The weak-model contract prompt: role and rules, the numbered
    findings, the delta, then keep-it-short and the output contract as the
    LAST paragraph (docs/prompts/CONTRACT.md conventions, the library's
    verify.md shape)."""
    target_bits = [f"branch {item['branch']}"] if item.get("branch") else []
    if item.get("pr"):
        target_bits.append(f"PR {item['pr']}")
    target = f" on {', '.join(target_bits)}" if target_bits else ""
    base, new = item.get("base_head") or "?", item.get("new_head") or "?"
    findings = "\n".join(f"[F{i}] {_finding_text(f)}"
                         for i, f in enumerate(item.get("findings") or [], 1))
    body = diff.strip() or "(the diff is empty - nothing changed between the two heads)"
    return _PROMPT.format(target=target, base=base, new=new,
                          findings=findings, diff=body)


def _vendored_extract(text: str, required: tuple[str, ...]) -> dict | None:
    """prompt_library.extract_block's scan, vendored until that branch
    merges: every "{" gets a raw_decode try, a decodable object carrying
    every required key qualifies, the last qualifying object wins."""
    found = None
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict) and all(k in data for k in required):
            found = data
        start = text.find("{", start + 1)
    return found


def _extract(text: str) -> dict | None:
    """The contract object in the model's reply, wherever it was put.

    Two tiers: the last object carrying BOTH "verdict" and "per_finding"
    wins - a per_finding entry's own "verdict" key must not shadow the
    outer object - and a bare {"verdict": ...} still counts when nothing
    fuller parses (weak models drop keys; a verdict alone is a verdict)."""
    if _extract_block is not None:
        return (_extract_block(text, required=("verdict", "per_finding"))
                or _extract_block(text, required=("verdict",)))
    return (_vendored_extract(text, ("verdict", "per_finding"))
            or _vendored_extract(text, ("verdict",)))


def _per_finding(raw) -> list:
    """per_finding entries normalized to {finding, verdict, note}; a
    verdict outside the contract's three folds to "unclear" - the entry is
    information, not a contract failure."""
    out = []
    for entry in raw if isinstance(raw, list) else []:
        if isinstance(entry, dict):
            verdict = str(entry.get("verdict") or "").strip().lower()
            out.append({"finding": str(entry.get("finding") or ""),
                        "verdict": verdict if verdict in VERDICTS else "unclear",
                        "note": str(entry.get("note") or "")})
        else:
            out.append({"finding": str(entry), "verdict": "unclear", "note": ""})
    return out


def _git(repo, *args):
    """The default delta seam: verify._git's (rc, combined_output)."""
    from agentflow_loop import verify as verify_mod
    return verify_mod._git(repo, *args)


def _delta(item: dict, settings, git) -> tuple[str | None, str | None]:
    """(scrubbed delta text, None) or (None, reason): item["diff"] wins, a
    repo path falls to `git diff base_head..new_head` through the seam. The
    scrub runs before the DIFF_LIMIT cut; a scrub failure fails closed -
    raw never reaches the prompt."""
    raw = item.get("diff")
    if raw is None or not str(raw).strip():
        repo = item.get("repo") or item.get("workdir")
        base = str(item.get("base_head") or "")
        new = str(item.get("new_head") or "")
        if repo is None:
            return None, "reverdict: no delta - item carries neither 'diff' nor 'repo'"
        if not base or not new:
            return None, ("reverdict: 'repo' given without base_head/new_head - "
                          "nothing to diff")
        if not (_SHA.fullmatch(base) and _SHA.fullmatch(new)):
            return None, (f"reverdict: base_head/new_head must be sha-like, "
                          f"got {base!r}..{new!r} - not diffing")
        try:
            rc, out = (git or _git)(repo, "diff", f"{base}..{new}")
        except Exception as exc:                            # noqa: BLE001
            return None, f"reverdict: git diff {base}..{new} raised {exc}"
        if rc != 0:
            return None, (f"reverdict: git diff {base}..{new} failed: "
                          f"{str(out).strip()[-300:]}")
        raw = out
    try:
        return free_shadow_scrub.egress(
            str(raw), secrets_file=getattr(settings, "secrets_file", None),
            limit=_DIFF_LIMIT), None
    except Exception as exc:                                # noqa: BLE001
        return None, f"reverdict: egress scrub raised {exc} - not sent"


def reverdict(settings, item: dict, *, git=None, opener=None,
              read_secret=None) -> tuple[bool, dict | str, dict]:
    """One free-lane re-verdict, (ok, result, meta) like client.ask.

    On ok, result is {"verdict", "per_finding", "raw"} plus the item's
    identifiers; on failure result is the reason and meta carries the raw
    reply when one arrived unparseable. Never raises: every failure path
    is folded into the return."""
    meta = {"provider": None, "model": None}
    item = item if isinstance(item, dict) else {}
    if not item.get("findings"):
        return False, "reverdict: no findings given", meta
    diff, err = _delta(item, settings, git)
    if err:
        return False, err, meta
    prompt = build_prompt(item, diff)
    try:
        prompt = free_persona_call.guard(prompt, settings)
    except free_persona_call.FreeCallRefused as exc:
        return False, f"reverdict refused: {exc}", meta
    except Exception as exc:                                # noqa: BLE001
        return False, f"reverdict guard raised {exc} - not sent", meta
    if read_secret is None:
        try:
            from agentflow_loop import doctor
            read_secret = doctor.read_secret
        except Exception:                                   # noqa: BLE001
            read_secret = None
    ok, text, meta = client.ask(getattr(settings, "free", None) or {}, prompt,
                                kind="verify", settings=settings, opener=opener,
                                read_secret=read_secret)
    if not ok:
        return False, text, meta
    try:
        data = _extract(text)
    except Exception as exc:                                # noqa: BLE001
        return False, f"reverdict: verdict extract raised {exc}", \
            {**meta, "raw": text}
    if data is None:
        return False, "reverdict: no parseable verdict object in the reply", \
            {**meta, "raw": text}
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        return False, f"reverdict: verdict {verdict!r} is not one of {VERDICTS}", \
            {**meta, "raw": text}
    return True, {"verdict": verdict,
                  "per_finding": _per_finding(data.get("per_finding")),
                  "raw": text,
                  "pr": item.get("pr"), "branch": item.get("branch"),
                  "base_head": item.get("base_head"),
                  "new_head": item.get("new_head")}, meta


def _cli_findings(args) -> list | str:
    """The --finding entries plus a --findings JSON file (a bare findings
    list or a stored verdict object carrying one - "findings" or the
    reviewer_json "concerns"); the error string on a bad file or nothing
    given."""
    findings = [str(f) for f in (getattr(args, "finding", None) or [])]
    path = getattr(args, "findings", None)
    if path:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return f"reverdict: cannot read findings from {path}: {exc}"
        if isinstance(data, dict):
            data = data.get("findings") or data.get("concerns")
        if not isinstance(data, list):
            return f"reverdict: {path} holds no findings list"
        findings += list(data)
    if not findings:
        return "reverdict: no findings - pass --finding or --findings <file>"
    return findings


def cli_main(settings, args) -> int:
    """`agentflow free reverdict`: one call, one verdict. Exit 0 = every
    finding fixed; 1 = a verdict landed but something is not-fixed or
    unclear; 2 = no verdict at all (the reason is printed)."""
    findings = _cli_findings(args)
    if isinstance(findings, str):
        print(findings)
        return 2
    item = {"pr": getattr(args, "pr", None), "branch": getattr(args, "branch", None),
            "base_head": getattr(args, "base", None),
            "new_head": getattr(args, "head", None),
            "findings": findings, "repo": getattr(args, "repo", ".")}
    diff_path = getattr(args, "diff", None)
    if diff_path:
        try:
            item["diff"] = Path(diff_path).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"reverdict: cannot read {diff_path}: {exc}")
            return 2
    ok, result, meta = reverdict(settings, item)
    if getattr(args, "json", False):
        print(json.dumps({"ok": ok, "result": result, "meta": meta},
                         indent=1, default=str))
    elif ok:
        print(f"{result['verdict']} - {result['branch'] or ''} "
              f"{str(result['new_head'] or '')[:7]}".strip())
        for entry in result["per_finding"]:
            print(f"  {entry['finding']}: {entry['verdict']}"
                  + (f" - {entry['note']}" if entry["note"] else ""))
    else:
        print(f"reverdict failed: {result}")
    if not ok:
        return 2
    return 0 if result["verdict"] == "fixed" else 1
