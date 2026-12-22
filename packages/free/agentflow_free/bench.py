"""Repeatable free-model benchmarks: one task, many forced models, one row each.

The bench measures the answer `client.ask()` returns at adaptive per-model
limits. It never retries provider results itself, never reads reasoning as an
answer, uses no LLM judge and writes no key, Authorization header or raw
response. `provider_rows.jsonl` is input for the deterministic router's
provider table in SHADOW mode only: nothing in live routing reads it here,
live use waits for the ADR 2.7 promotion gate, and `routing.py` is unchanged.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_free import call_meta, client, inventory, usage
from agentflow_free.bench_credits import credits_fetcher  # noqa: F401 - re-exported

DEFAULT_MAX_USD = 0.25
BENCH_DIR = "bench"
PROVIDER_ROWS_FILE = "provider_rows.jsonl"


class BenchError(Exception):
    """Bad bench input: an unknown task or rubric, or a malformed model spec."""


@dataclass(frozen=True)
class Score:
    """The rubric result: fraction hit, item ids hit/missed and rubric errors."""

    score: float
    hit: list[str]
    missed: list[str]
    errors: list[str]


def fixture_dir() -> Path:
    """The shipped synthetic fixtures, resolved from this file - never cwd."""
    package_file = Path(__file__).resolve()
    tests_fixtures = package_file.parents[1] / "tests_free" / "fixtures" / "bench"
    if tests_fixtures.is_dir():
        return tests_fixtures
    return package_file.parent / "fixtures" / "bench"


def _json_object(path: Path, what: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BenchError(f"{what} {path} is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise BenchError(f"{what} {path} is not a JSON object")
    return data


def _clean_fixture_name(name: str, what: str) -> str:
    text = str(name or "").strip()
    if text.endswith(".json"):
        text = text[:-5]
    if not text or "/" in text or "\\" in text or ":" in text:
        raise BenchError(f"{what} name {name!r} is not a plain fixture name")
    return text


def load_task(state_dir, name: str) -> dict:
    """Load `<name>.json`, first from state, then from the shipped fixtures."""
    clean = _clean_fixture_name(name, "task")
    candidates = []
    if state_dir is not None:
        candidates.append(Path(state_dir) / "free" / BENCH_DIR / "tasks" / f"{clean}.json")
    candidates.append(fixture_dir() / f"{clean}.json")
    for path in candidates:
        if path.is_file():
            task = _json_object(path, "task")
            break
    else:
        raise BenchError(f"task {clean!r} not found in state or shipped fixtures")
    missing = [field for field in ("name", "kind", "prompt", "notes")
               if not isinstance(task.get(field), str)]
    if missing:
        raise BenchError(f"task {clean!r} is missing text fields: {', '.join(missing)}")
    return task


def load_rubric(file=None) -> dict:
    """Load a rubric file; absent means the shipped `review_rubric.json`."""
    if file is None:
        path = fixture_dir() / "review_rubric.json"
    else:
        path = Path(file)
        if not path.is_file():
            candidate = fixture_dir() / str(file)
            if candidate.is_file():
                path = candidate
            elif not str(file).endswith(".json") and (fixture_dir() / f"{file}.json").is_file():
                path = fixture_dir() / f"{file}.json"
    if not path.is_file():
        raise BenchError(f"rubric file not found: {file}")
    rubric = _json_object(path, "rubric")
    if not isinstance(rubric.get("name"), str):
        raise BenchError(f"rubric {path} has no text name")
    if rubric.get("mode") not in ("regex", "keywords"):
        raise BenchError(f"rubric {path} mode must be regex or keywords")
    if not isinstance(rubric.get("items"), list) or not rubric["items"]:
        raise BenchError(f"rubric {path} has no items")
    return rubric


def score(answer: str, rubric: dict) -> Score:
    """Score `answer` against the rubric. Pure, LLM-free; an invalid regex is
    one reported rubric error, a zero for that item and never a crash."""
    items = rubric.get("items") if isinstance(rubric, dict) else []
    mode = rubric.get("mode") if isinstance(rubric, dict) else "regex"
    text = str(answer or "")
    lowered = text.lower()
    hit, missed, errors = [], [], []
    for index, item in enumerate(items if isinstance(items, list) else []):
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or f"item-{index + 1}")
        matched = False
        if mode == "keywords":
            words = item.get("words")
            matched = (isinstance(words, list) and bool(words)
                       and all(isinstance(word, str) and word.lower() in lowered
                               for word in words))
        else:
            pattern = str(item.get("pattern") or "")
            try:
                matched = bool(re.search(pattern, text, flags=re.IGNORECASE))
            except re.error as exc:
                errors.append(f"{item_id}: invalid regex {pattern!r} ({exc})")
                matched = False
        (hit if matched else missed).append(item_id)
    total = len(hit) + len(missed)
    return Score((len(hit) / total) if total else 0.0, hit, missed, errors)


def parse_model_spec(spec: str) -> tuple[str, str]:
    """`provider:model`, splitting on the FIRST colon only (`:free` survives)."""
    provider, sep, model = str(spec or "").partition(":")
    if not sep or not provider or not model:
        raise BenchError(f"model spec {spec!r} must be provider:model")
    return provider, model


def parse_models(models) -> list[tuple[str, str]]:
    """A comma string or iterable of specs as `(provider, model)` pairs."""
    if isinstance(models, str):
        raw = [part.strip() for part in models.split(",")]
    else:
        raw = [(f"{part[0]}:{part[1]}" if isinstance(part, (tuple, list)) and len(part) == 2
                else str(part).strip()) for part in (models or [])]
    return [parse_model_spec(part) for part in raw if part]


def forced_lane_cfg(lane_cfg: dict, provider: str, model: str) -> dict:
    """The base lane config with exactly this provider/model forced for ask()."""
    forced = dict(lane_cfg or {})
    forced["providers"] = [provider]
    forced["models"] = {provider: model}
    return forced


def production_ask_fn(settings, *, opener=None, read_secret=None):
    """Bind the bench seam to client.ask at a forced one-model lane."""
    base_lane = getattr(settings, "free", None) or {}

    def ask_one(provider: str, model: str, prompt: str, kind: str):
        lane = forced_lane_cfg(base_lane, provider, model)
        return client.ask(lane, prompt, kind=kind, settings=settings,
                          opener=opener, read_secret=read_secret)

    return ask_one


def _inventory_row(state_dir, provider: str, model: str) -> dict:
    try:
        doc = inventory.load(state_dir) or {}
        rows = ((doc.get("providers") or {}).get(provider) or {}).get("models") or []
    except Exception:                                   # noqa: BLE001
        return {}
    for row in rows:
        if isinstance(row, dict) and row.get("id") == model:
            return row
    return {}


def is_free_model(state_dir, provider: str, model: str) -> bool:
    """client.ask's free test: free-tier provider, `:free` or inventory-free."""
    return client._free_slug(provider, str(model or ""),
                             _inventory_row(state_dir, provider, model))


def paid_budget_usd(lane_cfg: dict) -> float:
    """`[free.pool] paid_budget_usd`, defensively: absent/malformed/negative = 0."""
    pool = (lane_cfg or {}).get("pool")
    if not isinstance(pool, dict):
        return 0.0
    try:
        value = float(pool.get("paid_budget_usd", 0))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value >= 0 else 0.0


def _finite_number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def cost_estimates(state_dir) -> dict:
    """Newest known per-call cost by `provider:model`, from earlier reports."""
    folder = Path(state_dir) / "free" / BENCH_DIR
    try:
        paths = sorted(folder.glob("*.json"), reverse=True)
    except OSError:
        return {}
    estimates = {}
    for path in paths:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = doc.get("rows") if isinstance(doc, dict) else []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            cost = _finite_number(row.get("usd"))
            spec = str(row.get("model") or "")
            if cost is None or not spec or spec in estimates:
                continue
            estimates[spec] = cost
    return estimates


def normalise_credits(payload: dict) -> dict | None:
    """OpenRouter's credits payload as usage.record_credits' balance/used shape."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    total_used = data.get("total_used", data.get("total_usage"))
    balance = data.get("balance")
    if balance is None:
        credits = _finite_number(data.get("total_credits"))
        used = _finite_number(total_used)
        if credits is not None and used is not None:
            balance = credits - used
    if balance is None and total_used is None:
        return None
    return {"balance": balance, "total_used": total_used}


def _record_credits(state_dir, credits_fetch) -> None:
    """One advisory credits reading; probe failures never affect the bench."""
    if credits_fetch is None:
        return
    try:
        payload = credits_fetch()
        credits = normalise_credits(payload)
        if credits is not None:
            usage.record_credits(state_dir, "openrouter", credits)
    except Exception:                                   # noqa: BLE001
        pass


def _retry_after(meta: dict) -> float | None:
    for key in ("retry_after", "retry_after_s", "retry-after"):
        value = _finite_number((meta or {}).get(key))
        if value is not None and value >= 0:
            return value
    headers = (meta or {}).get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                seconds = _finite_number(value)
                if seconds is not None and seconds >= 0:
                    return seconds
    return None


def failure_reason(reason, meta: dict) -> str:
    """Normalize an ask() failure into the bench's fixed unfinished vocabulary."""
    meta = meta if isinstance(meta, dict) else {}
    event = str(meta.get("limits_event") or "").lower()
    text = f"{reason or ''} {meta.get('last_error') or ''}".lower()
    if "truncated after retries" in text:
        return "truncated after retries"
    if "truncated; paid model not retried" in text:
        return "truncated; paid model not retried"
    if "api_key" in text or "api key" in text or "no key" in text \
            or "in env or secrets_file" in text:
        return "no key"
    if any(term in text for term in ("budget", "daily limit", "exhausted until",
                                     "paced by provider", "adaptive backoff",
                                     "adaptive min_interval")):
        return "budget"
    if event == "timeout" or "timeout" in text or "timed out" in text:
        return "timeout"
    if event == "rate_limited" or "http 429" in text:
        hint = _retry_after(meta)
        if hint is not None:
            return f"rate_limited; retry after {hint:g}s"
        return "rate_limited"
    if event == "unavailable" or "http 503" in text:
        return "unavailable"
    if "paid model" in text:
        return "paid model"
    fixed = {"truncated after retries", "truncated; paid model not retried",
             "rate_limited", "unavailable", "timeout", "no key", "budget",
             "paid model"}
    return str(reason) if str(reason) in fixed else "unavailable"


def _successful(ok, answer, meta: dict) -> bool:
    """Only a real stop answer is scoreable; reasoning text is never inspected."""
    return bool(ok) and isinstance(answer, str) and bool(answer.strip()) \
        and (meta or {}).get("finish_reason") == "stop"


def _meta_int(meta: dict, *names, default=0):
    for name in names:
        value = (meta or {}).get(name)
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    return default


def _base_row(spec: str) -> dict:
    return {"model": spec, "finished": False, "attempts": 0,
            "final_max_tokens": None, "completion_tokens": 0,
            "seconds": 0.0, "usd": None, "score": "-", "hit": [],
            "missed": [], "finish_reason": None}


def _skipped_row(spec: str, reason: str) -> dict:
    row = _base_row(spec)
    row["reason"] = reason
    return row


def _sorted_rows(rows: list[dict]) -> list[dict]:
    def key(row: dict):
        if row.get("finished") is True:
            score_value = _finite_number(row.get("score"))
            cost = _finite_number(row.get("usd"))
            return (0, -(score_value or 0.0),
                    cost if cost is not None else float("inf"))
        return (1, 0.0, 0.0)

    return sorted(rows, key=key)          # stable: unfinished keeps input order


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value).replace("|", "\\|")


def render_markdown(rows: list[dict]) -> str:
    """The printable report table, already sorted for display."""
    header = ("| model | finished | attempts | final max tokens | completion tokens | "
              "seconds | usd | score | hit | missed | reason | finish reason |")
    lines = ["# Free model bench", "", header,
             "|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|"]
    for row in rows:
        lines.append("| " + " | ".join([
            _cell(row.get("model")), _cell(row.get("finished")),
            _cell(row.get("attempts")), _cell(row.get("final_max_tokens")),
            _cell(row.get("completion_tokens")), _cell(row.get("seconds")),
            _cell(row.get("usd")), _cell(row.get("score")),
            _cell(", ".join(row.get("hit") or [])),
            _cell(", ".join(row.get("missed") or [])),
            _cell(row.get("reason") or "-"), _cell(row.get("finish_reason")),
        ]) + " |")
    return "\n".join(lines) + "\n"


def to_provider_rows(report: dict) -> list[dict]:
    """Pure projection of finished rows for the router's future shadow table."""
    started = str((report or {}).get("started") or "")
    date = started[:10]
    workload = str((report or {}).get("workload_class") or "")
    out = []
    for row in (report or {}).get("rows") or []:
        if not isinstance(row, dict) or row.get("finished") is not True:
            continue
        quality = _finite_number(row.get("score"))
        if quality is None:
            continue
        provider, sep, model = str(row.get("model") or "").partition(":")
        provider = row.get("provider") or (provider if sep else None)
        if not provider or not model:
            continue
        out.append({"provider": provider, "model": model,
                    "workload_class": workload, "quality": quality,
                    "usd_per_call": _finite_number(row.get("usd")),
                    "seconds_p50": _finite_number(row.get("seconds")),
                    "source": "bench", "date": date})
    return out


def write_report(report: dict, state_dir) -> dict:
    """Atomically write `<date>.json`/`.md` and append provider_rows.jsonl."""
    started = str(report.get("started") or "")
    date = started[:10] or datetime.now().date().isoformat()
    folder = Path(state_dir) / "free" / BENCH_DIR
    written = dict(report)
    written["rows"] = _sorted_rows(list(report.get("rows") or []))
    json_path = folder / f"{date}.json"
    md_path = folder / f"{date}.md"
    markdown = render_markdown(written["rows"])
    _atomic_write(json_path, json.dumps(written, indent=2, sort_keys=True) + "\n")
    _atomic_write(md_path, markdown)
    rows_path = folder / PROVIDER_ROWS_FILE
    rows_path.parent.mkdir(parents=True, exist_ok=True)
    provider_rows = to_provider_rows(written)
    with open(rows_path, "a", encoding="utf-8") as handle:
        for row in provider_rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    return {"json_path": json_path, "md_path": md_path,
            "provider_rows_path": rows_path, "markdown": markdown,
            "report": written}


def run_bench(state_dir, lane_cfg: dict, models, task: dict, rubric: dict, *,
              max_usd: float = DEFAULT_MAX_USD, ask_fn, credits_fetch=None,
              clock=None, now=None) -> dict:
    """Run one task against each forced model and write the dated report.

    `ask_fn(provider, model, prompt, kind)` is the only provider seam. It is
    called at most once per model: adaptive retries belong to D6's `ask()`,
    and a 429/503 is recorded rather than retried here.
    """
    if state_dir is None:
        raise BenchError("bench needs settings.state_dir")
    if ask_fn is None:
        raise BenchError("bench needs an ask_fn seam")
    state_dir = Path(state_dir)
    clock = clock or time.monotonic
    moment = now() if callable(now) else (now or datetime.now().astimezone())
    specs = parse_models(models)
    estimates = cost_estimates(state_dir)
    try:
        ceiling = float(max_usd)
    except (TypeError, ValueError):
        ceiling = DEFAULT_MAX_USD
    if not math.isfinite(ceiling) or ceiling < 0:
        ceiling = DEFAULT_MAX_USD

    # The credits probe sends the OpenRouter key: only run it when the bench
    # actually targets an openrouter model.
    if not any(provider == "openrouter" for provider, _ in specs):
        credits_fetch = None
    rows = []
    total_usd = 0.0
    aborted = False
    _record_credits(state_dir, credits_fetch)
    for provider, model in specs:
        spec = f"{provider}:{model}"
        free = is_free_model(state_dir, provider, model)
        estimate = estimates.get(spec) if spec in estimates else None
        if not free:
            if paid_budget_usd(lane_cfg) <= 0:
                rows.append(_skipped_row(
                    spec, "paid model: [free.pool] paid_budget_usd is 0"))
                continue
            if estimate is None:
                rows.append(_skipped_row(spec, "paid model: cost unknown"))
                continue
        if estimate is not None and total_usd + estimate > ceiling:
            aborted = True
            break

        started = clock()
        try:
            with call_meta.repo_scope(task.get("repo")):
                ok, answer, meta = ask_fn(provider, model, task["prompt"], task["kind"])
        except Exception:                               # noqa: BLE001 - never raise into the bench
            ok, answer, meta = False, "unavailable", {}
        elapsed = max(0.0, float(clock() - started))
        meta = meta if isinstance(meta, dict) else {}
        cost = _finite_number(meta.get("cost_usd"))
        if cost is not None:
            total_usd += cost

        row = _base_row(spec)
        row["attempts"] = _meta_int(meta, "attempts", default=1)
        row["final_max_tokens"] = meta.get("max_tokens_used")
        row["completion_tokens"] = _meta_int(meta, "tokens_out", "completion_tokens", default=0)
        row["seconds"] = round(elapsed, 3)
        row["usd"] = cost
        row["finish_reason"] = meta.get("finish_reason")
        if _successful(ok, answer, meta):
            scored = score(answer, rubric)
            row.update({"finished": True, "score": round(scored.score, 6),
                        "hit": list(scored.hit), "missed": list(scored.missed)})
        else:
            row["reason"] = failure_reason(answer, meta)
        rows.append(row)

    _record_credits(state_dir, credits_fetch)
    sorted_rows = _sorted_rows(rows)
    started_iso = moment.isoformat(timespec="seconds") if hasattr(moment, "isoformat") else str(moment)
    report = {"task": str(task.get("name") or ""),
              "rubric": str(rubric.get("name") or ""),
              "workload_class": str(task.get("kind") or ""),
              "started": started_iso, "max_usd": ceiling,
              "total_usd": round(total_usd, 6), "rows": sorted_rows}
    written = write_report(report, state_dir)
    finished = any(row.get("finished") is True for row in sorted_rows)
    exit_code = 4 if aborted else (0 if finished else 1)
    return {"exit_code": exit_code, "report": written["report"],
            "markdown": written["markdown"], "json_path": written["json_path"],
            "md_path": written["md_path"],
            "provider_rows_path": written["provider_rows_path"],
            "aborted": aborted}


def main(settings, args, *, read_secret=None, opener=None, ask_fn=None,
         credits_fetch=None, clock=None, now=None) -> int:
    """`agentflow free bench` handler; production wires the real ask/credits seams."""
    try:
        task = load_task(getattr(settings, "state_dir", None), args.task)
        rubric = load_rubric(getattr(args, "rubric", None))
        lane = getattr(settings, "free", None) or {}
        ask_one = ask_fn or production_ask_fn(settings, opener=opener,
                                              read_secret=read_secret)
        fetch = credits_fetch
        if fetch is None:
            fetch = credits_fetcher(settings, opener=opener, read_secret=read_secret)
        result = run_bench(settings.state_dir, lane, args.models, task, rubric,
                           max_usd=getattr(args, "max_usd", DEFAULT_MAX_USD),
                           ask_fn=ask_one, credits_fetch=fetch,
                           clock=clock, now=now)
    except BenchError as exc:
        print(f"free bench: {exc}", file=sys.stderr)
        return 2
    print(result["markdown"], end="")
    return int(result["exit_code"])
