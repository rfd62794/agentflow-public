"""`agentflow reclaim suggest` - the read-only report. Pure: every machine
number (snapshot rows, free RAM, the three floors, the caller's self chain)
arrives as an argument; cli_commands/reclaim.py wires the real values.

The report answers "which memory is safe to give back": groups sorted by MB,
what closing the closeable ones would do to free RAM against the verify-full,
verify-scoped and admission floors, and which groups only a person may close
(ask) or never should (leave).
"""

from __future__ import annotations

import json

from agentflow_loop import reclaim_classify as rc

DEFAULT_MIN_MB = 50.0


def _fit(projected: float, floor_gb: float) -> str:
    short = float(floor_gb) - projected
    return "meets" if short <= 0 else f"short by {short:.1f} GB"


def build_report(rows, free_gb: float, floors: dict, self_pids,
                 min_mb: float = DEFAULT_MIN_MB) -> dict:
    """The suggest report as a JSON-safe dict: groups (verdict/mb/count/label/
    reason) over min_mb, biggest first, plus free_gb, closeable_mb, ask_mb and
    one floor row per {label: gb} entry projecting free RAM if all closeable
    groups closed and if closeable+ask closed, each marked "meets" or
    "short by X GB"."""
    groups = [g for g in rc.classify(rows, rc.load_catalog(), self_pids)
              if g["mb"] >= float(min_mb)]
    groups.sort(key=lambda g: -g["mb"])
    closeable_mb = round(sum(g["mb"] for g in groups
                             if g["verdict"] == "closeable"), 1)
    ask_mb = round(sum(g["mb"] for g in groups if g["verdict"] == "ask"), 1)
    floor_rows = []
    for label, floor_gb in floors.items():
        proj_close = float(free_gb) + closeable_mb / 1024
        proj_ask = proj_close + ask_mb / 1024
        floor_rows.append({
            "label": str(label), "floor_gb": float(floor_gb),
            "closeable_gb": round(proj_close, 2),
            "with_ask_gb": round(proj_ask, 2),
            "closeable": _fit(proj_close, floor_gb),
            "with_ask": _fit(proj_ask, floor_gb)})
    return {"free_gb": round(float(free_gb), 2), "min_mb": float(min_mb),
            "groups": groups, "closeable_mb": closeable_mb,
            "ask_mb": ask_mb, "floors": floor_rows}


def render_text(report: dict) -> list[str]:
    """One line per group (verdict, MB, count, label, reason) then the floor
    lines; the caller prints them."""
    lines = [f"free {report['free_gb']:.1f} GB - closeable "
             f"{report['closeable_mb']:.0f} MB, ask {report['ask_mb']:.0f} MB"]
    for g in report["groups"]:
        lines.append(f"{g['verdict']:<9} {g['mb']:>7.0f} MB  x{g['count']:<3} "
                     f"{g['label']}  {g['reason']}")
    for f in report["floors"]:
        lines.append(f"{f['label']}: floor {f['floor_gb']:g} GB - "
                     f"closeable -> {f['closeable_gb']:.1f} GB ({f['closeable']}), "
                     f"+ask -> {f['with_ask_gb']:.1f} GB ({f['with_ask']})")
    return lines


def render_json(report: dict) -> str:
    return json.dumps(report, indent=2)
