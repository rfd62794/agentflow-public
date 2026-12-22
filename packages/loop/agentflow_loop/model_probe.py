"""`agentflow model-probe <slug>` - run the fixed probe task on one model and
record what it cost.

The task is docs/probes/model-probe.md: write one marker line into a fresh
scratch dir under state_dir/models/probes/. Nothing here touches a repo or a
directive. Every spawned probe lands in state_dir/models/probes.jsonl - the
record is written in a `finally`, so a timeout or a crash mid-wait is still a
line (success false), never a silent spend. `agentflow models report` reads
the file back as its probes table.
"""

from __future__ import annotations

import json
import re
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PROBE_DOC = Path(__file__).resolve().parents[3] / "docs" / "probes" / "model-probe.md"
MARKER = "probe-marker.txt"
PROBES_FILE = "probes.jsonl"
DEFAULT_TIMEOUT_MINUTES = 20.0
POLL_SECONDS = 5.0

_PROMPT_RE = re.compile(r"^## Prompt\s*\n+```text\n(.*?)\n```", re.MULTILINE | re.DOTALL)


class ProbeError(Exception):
    """The probe could not start; nothing was spawned."""


def prompt(nonce: str, doc: Path = PROBE_DOC) -> str:
    """The probe prompt with this run's nonce filled in."""
    try:
        text = doc.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProbeError(f"cannot read the probe task {doc}: {exc}") from exc
    match = _PROMPT_RE.search(text)
    if not match or "{nonce}" not in match.group(1):
        raise ProbeError(f"{doc} has no `## Prompt` text block carrying {{nonce}}")
    return match.group(1).replace("{nonce}", nonce)


def expected_marker(nonce: str) -> str:
    return f"AGENTFLOW-PROBE-OK {nonce}"


def verify(workdir: Path, nonce: str) -> bool:
    """The marker exists and holds exactly the expected line (one trailing
    newline tolerated - editors and shells add it)."""
    try:
        text = (Path(workdir) / MARKER).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return text.rstrip("\r\n") == expected_marker(nonce)


def append(probes_file: Path, record: dict) -> None:
    probes_file.parent.mkdir(parents=True, exist_ok=True)
    with open(probes_file, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _known_slug(state_dir: Path, slug: str) -> bool:
    from agentflow_models import inventory
    catalog = inventory.load_snapshot(state_dir / "models")
    if catalog is None:
        raise ProbeError(f"no models catalog snapshot under {state_dir / 'models'} - "
                         "run `agentflow models refresh`")
    return catalog.variant(slug) is not None or catalog.family(slug) is not None


def _default_launch(devin_cli: str, slug: str, text: str, workdir: Path, log_path: Path):
    """The real spawn: the queue's own devin config writer and launcher, so a
    probe runs under exactly the rules a dispatch does, scoped to its scratch dir."""
    from directive_queue_mcp import runner
    devin_config = runner.write_devin_config(log_path.with_suffix(".devin.json"), workdir)
    command = runner.build_command("devin", devin_cli, text, None, devin_config, model=slug)
    return runner.launch(command, workdir, log_path)


def _default_sessions(workdir: Path) -> list:
    try:
        from devin_cli_mcp import registry
        return registry.sessions_for(workdir)
    except Exception:
        return []


@dataclass
class Seams:
    """Everything that touches the world, so tests never spawn a model."""
    launch: object = _default_launch
    sessions: object = _default_sessions
    clock: object = time.monotonic
    sleep: object = time.sleep
    now: object = None
    nonce: object = None


def run(state_dir: Path, devin_cli: str, slug: str, *,
        timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES, seams: Seams | None = None) -> dict:
    """Probe `slug` once and return the record appended to probes.jsonl.

    Refused before any spawn (ProbeError): a slug the catalog snapshot does not
    list, or a missing snapshot or probe task. After the spawn the record is
    always written: success is the marker check, cost comes from the newest
    devin session in the scratch dir, minutes is wall clock to exit or timeout.
    """
    seams = seams or Seams()
    state_dir = Path(state_dir)
    if not _known_slug(state_dir, slug):
        raise ProbeError(f"{slug!r} is not in the models catalog snapshot "
                         "(see `agentflow models list`)")
    nonce = (seams.nonce or (lambda: secrets.token_hex(8)))()
    text = prompt(nonce)
    now = (seams.now or (lambda: datetime.now().astimezone()))()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", slug)
    workdir = state_dir / "models" / "probes" / f"{safe}_{now.strftime('%Y%m%d_%H%M%S')}_{nonce[:6]}"
    try:
        workdir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise ProbeError(f"cannot create a fresh scratch dir {workdir}: {exc}") from exc
    log_path = workdir.parent / f"{workdir.name}.log"
    record = {"ts": now.isoformat(timespec="seconds"), "slug": slug, "success": False,
              "acu": 0.0, "credits": 0.0, "minutes": 0.0, "session_id": None, "note": ""}
    started = seams.clock()
    try:
        try:
            process = seams.launch(devin_cli, slug, text, workdir, log_path)
        except Exception as exc:                      # noqa: BLE001 - recorded, then raised
            record["note"] = f"launch failed: {exc}"
            raise ProbeError(record["note"]) from exc
        deadline = started + timeout_minutes * 60
        while process.poll() is None:
            if seams.clock() >= deadline:
                record["note"] = f"timed out after {timeout_minutes:g} min"
                try:
                    process.kill()
                except OSError:
                    pass
                break
            seams.sleep(POLL_SECONDS)
        else:
            code = process.poll()
            if code:
                record["note"] = f"exited {code}"
        record["success"] = verify(workdir, nonce)
        if not record["success"] and not record["note"]:
            record["note"] = "marker missing or wrong"
        found = list(seams.sessions(workdir) or ())
        if found:
            newest = max(found, key=lambda s: getattr(s, "last_activity", 0))
            record["session_id"] = newest.id
            record["acu"] = round(float(newest.acu or 0.0), 4)
            record["credits"] = round(float(newest.credits or 0.0), 4)
        elif not record["note"]:
            record["note"] = "no devin session found for the scratch dir"
    finally:
        record["minutes"] = round(max(0.0, seams.clock() - started) / 60, 2)
        append(state_dir / "models" / PROBES_FILE, record)
    return record


def read(probes_file: Path) -> list[dict]:
    """Every well-formed probes.jsonl line; a malformed one is skipped."""
    try:
        lines = Path(probes_file).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("slug"):
            out.append(obj)
    return out


def _num(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def probes_text(records: list[dict]) -> str:
    """The `models report` probes table: slug x runs, success %, mean ACU,
    mean credits, mean minutes - cheapest mean credits first."""
    if not records:
        return "no probes yet - `agentflow model-probe <slug>`"
    by_slug: dict[str, list[dict]] = {}
    for rec in records:
        by_slug.setdefault(str(rec["slug"]), []).append(rec)
    rows = []
    for slug, recs in by_slug.items():
        n = len(recs)
        ok = sum(1 for r in recs if r.get("success") is True)
        rows.append((slug, n, ok / n, sum(_num(r.get("acu")) for r in recs) / n,
                     sum(_num(r.get("credits")) for r in recs) / n,
                     sum(_num(r.get("minutes")) for r in recs) / n))
    rows.sort(key=lambda r: (r[4], r[0]))
    lines = [f"{'probe slug':28} {'runs':>4} {'ok%':>5} {'acu':>6} {'credits':>8} {'min':>6}"]
    for slug, n, rate, acu, credits, minutes in rows:
        lines.append(f"{slug:28} {n:>4} {rate:>5.0%} {acu:>6.2f} {credits:>8.2f} {minutes:>6.1f}")
    return "\n".join(lines)


def main(settings, args) -> int:
    try:
        record = run(settings.state_dir, settings.devin_cli, args.slug,
                     timeout_minutes=args.timeout)
    except ProbeError as exc:
        print(f"model-probe: {exc}", file=sys.stderr)
        return 2
    verdict = "ok" if record["success"] else f"FAILED ({record['note']})"
    print(f"{record['slug']}: {verdict} - {record['acu']:.2f} ACU, "
          f"{record['credits']:.2f} credits, {record['minutes']:.1f} min "
          f"(session {record['session_id'] or '-'})")
    return 0 if record["success"] else 1
