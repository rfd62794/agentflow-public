"""Which labelled Reviews `eval judge-calibrate --limit N` replays.

The selector used to take the newest N labelled attempts and only then try to
read their run logs, so N unreadable items meant 0 scored and an undefined
kappa. It now filters to SCOREABLE items first - a readable local run log and
directive - then takes the newest N, balanced between accept and sendback, and
keeps a skip-reason histogram for the report. Offline and pure: no model call.
"""

from __future__ import annotations

from pathlib import Path

MIN_SCOREABLE = 10


def log_dir_for(settings, fallback) -> Path:
    """The dispatch-log dir runs.jsonl lives in: the install's own
    (settings.dispatch_logs), else `fallback`. The queue's module default is a
    repo-relative dir that only exists once `_export_for_queue` ran, which the
    settings-free `eval` verbs never do."""
    own = getattr(settings, "dispatch_logs", None) if settings else None
    return Path(own) if own else Path(str(fallback))


def skip_reason(item: dict) -> str | None:
    """Why an attached item cannot be judged, or None when it is scoreable.
    `no-signal` only exists when a Signal was attached (--signal review):
    the judge is never asked on the log tail alone then."""
    if item.get("skip"):
        return str(item["skip"])
    signal = item.get("signal")
    if signal is not None and getattr(signal, "empty", False):
        return "no-signal"
    if not item.get("log_tail"):
        return "unreadable"
    if not item.get("directive_head"):
        return "no-directive"
    return None


def select_scoreable(items: list[dict], limit: int) -> tuple[list[dict], dict]:
    """(the newest `limit` scoreable items, balanced accept/sendback; the
    skip-reason histogram over ALL items). If one label runs short the other
    fills the remainder. Result is newest first."""
    hist: dict[str, int] = {}
    good = []
    for item in sorted(items, key=lambda r: r["started"], reverse=True):
        reason = skip_reason(item)
        if reason:
            hist[reason] = hist.get(reason, 0) + 1
        else:
            good.append(item)
    by_label = {lab: [i for i in good if i["label"] == lab]
                for lab in ("accept", "sendback")}
    half = limit // 2
    take = {lab: by_label[lab][:half] for lab in by_label}
    chosen = take["accept"] + take["sendback"]
    for lab in by_label:                       # fill the shortfall, newest first
        rest = [i for i in by_label[lab] if i not in chosen]
        chosen += rest[:max(0, limit - len(chosen))]
    chosen.sort(key=lambda r: r["started"], reverse=True)
    return chosen[:limit], hist


def _hist_lines(hist: dict) -> str:
    return "\n".join(f"- {k}: {v}" for k, v in sorted(hist.items())) or "- (none)"


def shortfall_text(hist: dict, *, requested: int, selected: int) -> str:
    """Report/console text when fewer than `requested` items were scoreable."""
    if selected >= requested:
        return ""
    return (f"Only {selected} of {requested} requested Reviews were scoreable "
            f"(readable local run log and directive). Skipped, by reason:\n"
            f"{_hist_lines(hist)}\n")


def too_few_message(hist: dict, *, selected: int) -> str:
    return (f"eval judge-calibrate: {selected} scoreable labelled Reviews "
            f"(needs >= {MIN_SCOREABLE}); nothing sent to the judge. Skipped, "
            f"by reason:\n{_hist_lines(hist)}")
