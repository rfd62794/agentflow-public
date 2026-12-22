"""Blind A/B grading harness for free-lane drafts and summaries.

The free lane's advisory notes (PR drafts, eval digests, mail drafts) land
under `<state_dir>/free/served/` named `<date>-<stage>-<key>.md`. This module
turns a folder of such notes plus Sonnet-quality references into a blind
grading sheet - the grader sees only neutral A/B items, never which side is
the free draft - and turns the grader's verdicts back into an
acceptable-rate.

Three steps, one CLI subcommand each:

    collect   served notes -> <id>.candidate.txt files (+ candidates.json
              carrying the model names, kept out of the grader's reach)
    sheet     candidate/reference pair folder -> sheet.md, key.json,
              verdicts.template.jsonl
    score     key.json + the filled verdicts.jsonl -> the markdown report

Stdlib only, no model or network calls; nothing here imports agentflow_loop -
the same package boundary client._settings documents. Read-only over
served/; the only writes are into the caller's out dirs. Advisory through
and through: this measures free output, it never gives a free model
authority.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from datetime import datetime
from pathlib import Path

#: Served-note stages that are draft/summary kinds. The fill's `drafts` stage
#: covers PR drafts, eval digests (key `digest:<day>`) and skeletal fix
#: drafts; `mail-draft` is the ramp's outbound-drafter note. `reviews`,
#: `classify`, `specialists` and `evals` notes are verdicts and labels, not
#: prose to blind-grade.
DRAFT_STAGES = frozenset(
    {"drafts", "mail-draft", "digest", "summarize", "summary"})

#: Note-key fragments that keep a served note out of the sheet entirely: the
#: protected repos and anything outward-facing. Substring match on the
#: lowercased key/filename - an over-skip only shrinks the candidate pool.
SCOPE_MARKERS = (
    "protectedapp", "protectedlists",     # protected repos
    "arcade", "blog", "site", "website",         # outward-facing content
    "portfolio", "client",                       # personal / client work
)

#: Secret-looking text shapes. A note matching any of these is skipped and
#: counted as `skipped_secret`; the matched value is never copied, quoted or
#: logged. Covers the lane's provider key prefixes (OpenRouter sk-or-, Groq
#: gsk_, Gemini AIza, generic sk-), GitHub/GitLab/Slack token prefixes, the
#: Bearer header shape the client writes, and NAME=value lines whose name
#: ends in a credential word.
SECRET_PATTERNS = (
    re.compile(r"sk-or-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gsk_[A-Za-z0-9_-]{8,}"),
    re.compile(r"AIza[A-Za-z0-9_-]{8,}"),
    # Old-implementation thresholds (8) and word-boundary guard restored; it keeps
    # "task-management" / "disk-partition" from matching mid-word.
    re.compile(r"(?i)\bsk-(?:ant|proj)-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}"),
    re.compile(r"(?i)\bgithub_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"(?i)\bhf_[A-Za-z0-9]{8,}"),
    re.compile(r"glpat-[A-Za-z0-9_-]{10,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?im)^[ \t]*[A-Za-z0-9_]*"
        r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|APIKEY)[0-9]*"
        r"[ \t]*=[ \t]*\S+"),
)

#: The served note's first line, written by scheduler._store_default and the
#: ramp's emit: `# <stage>: <key> (<iso>) - <tag>, free lane, model <m>`.
_NOTE_HEADER = re.compile(
    r"^#\s+(?P<stage>\S+):\s+(?P<key>.*?)\s*\((?P<iso>[^)]*)\)\s*-.*?"
    r"free lane,\s*model\s+(?P<model>.+?)\s*$")

#: The grading instruction, verbatim at the top of every sheet.md.
INSTRUCTIONS = (
    "Each item shows two texts, A and B, written for the same task. For each "
    "item decide which of them you would accept as the finished deliverable "
    "as-is, or with only trivial edits. Answer with one verdict per item: "
    "`A` (only A acceptable), `B` (only B acceptable), `both`, or `neither`. "
    "Judge usefulness, accuracy to the task and clarity, not length or "
    "style. Do not guess which text came from which source.")

#: Verdict -> the set of side letters it marks acceptable.
VERDICT_SETS = {"a": frozenset({"A"}), "b": frozenset({"B"}),
                "both": frozenset({"A", "B"}), "neither": frozenset()}

PASS_RATE = 0.80          #: acceptable_rate at or above this passes
PASS_MIN_GRADED = 10      #: a PASS needs at least this many graded items
TARGET_GRADED = 20        #: the report notes when fewer were graded
REFERENCE_SANITY = 0.80   #: below this the grader is probably miscalibrated


def _iso(now) -> str:
    if now is None:
        return datetime.now().isoformat(timespec="seconds")
    try:
        return now.isoformat(timespec="seconds")
    except (AttributeError, TypeError):
        return str(now)


def _looks_secret(text: str) -> bool:
    return any(p.search(text) for p in SECRET_PATTERNS)


def _parse_note(path: Path) -> dict | None:
    """Read one served note; None when it is not the served-note shape."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    first = (text.splitlines() or [""])[0]
    m = _NOTE_HEADER.match(first)
    if not m:
        return None
    return {"id": Path(path).stem, "name": Path(path).name,
            "stage": m.group("stage"), "key": m.group("key").strip(),
            "iso": m.group("iso"), "model": m.group("model").strip(),
            "text": text}


def collect_candidates(served_dir, out_dir, n=20, now=None) -> dict:
    """Copy the newest `n` draft/summary served notes into `out_dir` as
    `<id>.candidate.txt`, header line (which names the model) stripped.

    Read-only over `served_dir` - nothing is written there. Notes whose key
    names a protected repo or outward-facing content count as
    `skipped_scope`; notes matching a secret pattern count as
    `skipped_secret` and are never copied, quoted or logged. Model names go
    only into `candidates.json` in `out_dir`, which never reaches the
    grader's sheet.
    """
    served = Path(served_dir)
    out = Path(out_dir)
    try:
        paths = sorted(served.glob("*.md"))
    except OSError:
        paths = []
    notes, skipped_stage, skipped_format = [], 0, 0
    for path in paths:
        note = _parse_note(path)
        if note is None:
            skipped_format += 1
        elif note["stage"] not in DRAFT_STAGES:
            skipped_stage += 1
        else:
            notes.append(note)
    notes.sort(key=lambda x: (x["iso"], x["name"]), reverse=True)

    collected, meta = [], []
    skipped_secret, skipped_scope = [], []
    for note in notes:
        if len(collected) >= n:
            break
        if any(marker in f"{note['key']} {note['id']}".lower()
               for marker in SCOPE_MARKERS):
            skipped_scope.append(note["id"])
            continue
        if _looks_secret(note["text"]):
            skipped_secret.append(note["id"])
            continue
        body = note["text"].split("\n", 1)[1] if "\n" in note["text"] else ""
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{note['id']}.candidate.txt").write_text(
            body.strip() + "\n", encoding="utf-8")
        collected.append(note["id"])
        meta.append({"id": note["id"], "model": note["model"],
                     "stage": note["stage"], "key": note["key"],
                     "iso": note["iso"], "source": note["name"]})
    out.mkdir(parents=True, exist_ok=True)
    candidates_path = out / "candidates.json"
    candidates_path.write_text(
        json.dumps({"at": _iso(now), "served_dir": str(served), "n": n,
                    "candidates": meta}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    return {"collected": collected, "candidates": len(collected),
            "skipped_secret": len(skipped_secret),
            "skipped_scope": len(skipped_scope),
            "skipped_stage": skipped_stage,
            "skipped_format": skipped_format,
            "skipped_secret_ids": skipped_secret,
            "skipped_scope_ids": skipped_scope,
            "candidates_json": str(candidates_path)}


def build_sheet(pair_dir, out_dir, seed) -> dict:
    """Shuffle every complete `<id>.candidate.txt`/`<id>.reference.txt` pair
    into a blind A/B sheet. `random.Random(seed)` picks each item's A side;
    the same seed and folder give byte-identical outputs. Incomplete pairs
    are reported and excluded, never guessed. sheet.md carries no id, file
    name, model name or candidate/reference wording; key.json is the
    unblinding map and is never shown to the grader."""
    pairs = Path(pair_dir)
    cand, ref = {}, {}
    try:
        files = list(pairs.iterdir())
    except OSError:
        files = []
    for p in files:
        if p.name.endswith(".candidate.txt"):
            cand[p.name[:-len(".candidate.txt")]] = p
        elif p.name.endswith(".reference.txt"):
            ref[p.name[:-len(".reference.txt")]] = p
    incomplete = set(cand) ^ set(ref)
    complete = []
    for ident in sorted(set(cand) & set(ref)):
        try:
            c_text = cand[ident].read_text(encoding="utf-8").strip()
            r_text = ref[ident].read_text(encoding="utf-8").strip()
        except OSError:
            incomplete.add(ident)
            continue
        complete.append((ident, c_text, r_text))

    rng = random.Random(seed)
    key = {"seed": seed, "items": {}}
    lines = [INSTRUCTIONS, ""]
    template = []
    for num, (ident, c_text, r_text) in enumerate(complete, 1):
        item = f"{num:02d}"
        a_is_candidate = rng.random() < 0.5
        a_text, b_text = (c_text, r_text) if a_is_candidate else (r_text, c_text)
        key["items"][item] = {"id": ident,
                              "candidate": "A" if a_is_candidate else "B",
                              "reference": "B" if a_is_candidate else "A"}
        lines += [f"## Item {item}", "", "### A", "", a_text, "",
                  "### B", "", b_text, ""]
        template.append({"item": item, "verdict": ""})

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "sheet.md").write_text("\n".join(lines), encoding="utf-8")
    (out / "key.json").write_text(
        json.dumps(key, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out / "verdicts.template.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in template), encoding="utf-8")
    return {"items": len(complete), "incomplete": sorted(incomplete),
            "seed": seed, "sheet": str(out / "sheet.md"),
            "key": str(out / "key.json"),
            "verdicts_template": str(out / "verdicts.template.jsonl")}


def score(key_path, verdicts_path) -> dict:
    """Join the grader's verdicts (JSONL `{"item", "verdict"}`, verdict
    case-insensitive one of a/b/both/neither) onto the key and compute the
    acceptable rates. Missing, blank or invalid verdicts land in `ungraded`
    and leave the denominator; a verdict naming an item outside the key is
    an `errors` entry, never a crash."""
    key = json.loads(Path(key_path).read_text(encoding="utf-8"))
    items = key.get("items") if isinstance(key, dict) else None
    if not isinstance(items, dict):
        raise ValueError(f"{key_path}: no 'items' object in key")
    raw = Path(verdicts_path).read_text(encoding="utf-8").splitlines()
    verdicts, errors = {}, []
    for lineno, line in enumerate(raw, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            errors.append({"line": lineno, "error": "malformed json"})
            continue
        if not isinstance(row, dict):
            errors.append({"line": lineno, "error": "not a json object"})
            continue
        item = str(row.get("item") or "").strip()
        if item not in items:
            errors.append({"line": lineno, "item": item,
                           "error": "item not in key"})
            continue
        verdicts[item] = str(row.get("verdict") or "").strip().lower()

    graded = cand_ok = ref_ok = 0
    head_to_head = {"only_candidate": 0, "only_reference": 0,
                    "both": 0, "neither": 0}
    ungraded, per_item = [], {}
    for item in sorted(items):
        acceptable = VERDICT_SETS.get(verdicts.get(item, ""))
        if acceptable is None:
            ungraded.append(item)
            continue
        entry = items[item] or {}
        c_ok = entry.get("candidate") in acceptable
        r_ok = entry.get("reference") in acceptable
        graded += 1
        cand_ok += c_ok
        ref_ok += r_ok
        head_to_head["both" if c_ok and r_ok else
                     "only_candidate" if c_ok else
                     "only_reference" if r_ok else "neither"] += 1
        per_item[item] = {"verdict": verdicts[item],
                          "candidate_acceptable": c_ok,
                          "reference_acceptable": r_ok}

    rate = cand_ok / graded if graded else 0.0
    ref_rate = ref_ok / graded if graded else 0.0
    verdict = ("PASS" if graded >= PASS_MIN_GRADED and rate >= PASS_RATE
               else "FAIL")
    notes = []
    if graded < TARGET_GRADED:
        notes.append(f"only {graded} items graded (< {TARGET_GRADED} target)")
    if graded and ref_rate < REFERENCE_SANITY:
        notes.append(f"reference acceptable rate {ref_rate:.2f} is below "
                     f"{REFERENCE_SANITY} - the grader may be miscalibrated")
    return {"seed": key.get("seed"), "graded": graded, "ungraded": ungraded,
            "errors": errors, "candidate_acceptable": cand_ok,
            "reference_acceptable": ref_ok, "acceptable_rate": rate,
            "acceptable_percent": round(rate * 100, 1),
            "reference_acceptable_rate": ref_rate,
            "reference_acceptable_percent": round(ref_rate * 100, 1),
            "head_to_head": head_to_head, "items": per_item,
            "verdict": verdict, "notes": notes}


def render_score(result) -> str:
    """The score dict as markdown: rates, head-to-head, ungraded and error
    lists, then a bare PASS/FAIL line."""
    h = result["head_to_head"]
    lines = [
        "# Blind grade score", "",
        f"- items graded: {result['graded']}",
        f"- candidate acceptable: {result['candidate_acceptable']} "
        f"(rate {result['acceptable_rate']:.3f} = "
        f"{result['acceptable_percent']}%)",
        f"- reference acceptable: {result['reference_acceptable']} "
        f"(rate {result['reference_acceptable_rate']:.3f} = "
        f"{result['reference_acceptable_percent']}%)",
        "- head to head: "
        f"only candidate {h['only_candidate']}, "
        f"only reference {h['only_reference']}, "
        f"both {h['both']}, neither {h['neither']}",
        "- ungraded items: "
        + (", ".join(result["ungraded"]) if result["ungraded"] else "none"),
        "- error lines: "
        + ("; ".join(f"line {e['line']} ({e['error']})"
                     for e in result["errors"])
           if result["errors"] else "none"),
    ]
    for note in result.get("notes") or []:
        lines.append(f"- note: {note}")
    lines += ["", "## Verdict", "", result["verdict"], ""]
    return "\n".join(lines)


def write_score(result, path):
    """Render the report to `path` (parents created); returns the path."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_score(result), encoding="utf-8")
    return out


def main(argv=None) -> int:
    """`collect|sheet|score` - exit 0 on success, non-zero on bad input."""
    parser = argparse.ArgumentParser(
        prog="agentflow_free.blind_grade",
        description="Blind A/B grading harness for free-lane drafts.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect", help="served notes -> candidate texts")
    p.add_argument("served_dir")
    p.add_argument("out_dir")
    p.add_argument("--n", type=int, default=20)
    p = sub.add_parser("sheet", help="pair folder -> blind sheet + key")
    p.add_argument("pair_dir")
    p.add_argument("out_dir")
    p.add_argument("--seed", type=int, default=1)
    p = sub.add_parser("score", help="key + verdicts -> score report")
    p.add_argument("key_path")
    p.add_argument("verdicts_path")
    p.add_argument("--out", default=None,
                   help="report path; default score.md next to key.json")
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            if not Path(args.served_dir).is_dir():
                raise ValueError(f"served dir not found: {args.served_dir}")
            result = collect_candidates(args.served_dir, args.out_dir,
                                        n=args.n)
            print(json.dumps(result, indent=2, sort_keys=True))
        elif args.command == "sheet":
            if not Path(args.pair_dir).is_dir():
                raise ValueError(f"pair dir not found: {args.pair_dir}")
            result = build_sheet(args.pair_dir, args.out_dir, args.seed)
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            result = score(args.key_path, args.verdicts_path)
            out = (Path(args.out) if args.out
                   else Path(args.key_path).parent / "score.md")
            write_score(result, out)
            print(render_score(result))
            print(f"report written to {out}")
        return 0
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
