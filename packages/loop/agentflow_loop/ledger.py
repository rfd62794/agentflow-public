"""One line per agent run: what it was for and what it cost."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Protocol

COST_BASIS = "subscription"


class UsageLedger(Protocol):
    def record(self, entry: dict | None) -> bool: ...


class LocalLedger:
    def __init__(self, settings):
        self.path = Path(settings.ledger_file)
        self.secrets_file = getattr(settings, "secrets_file", None)

    def record(self, entry: dict | None) -> bool:
        if not entry:
            return False
        from agentflow_loop import ledgers
        row = {"ts": datetime.now().isoformat(timespec="seconds"), **entry}
        return ledgers.append_path(self.path, "ledger", row,
                                   secrets_file=self.secrets_file) is not None


def usage_from(envelope, task: str, agent: str = "claude") -> dict | None:
    """Turn a `claude -p --output-format json` envelope into a ledger record, or None.

    Cache creation and cache reads are billed input, so they are counted as input tokens:
    reporting `input_tokens` alone described a real 41,572-token call as 2 tokens.
    The envelope's session_id is kept as `session` when it has one.
    """
    if not isinstance(envelope, dict):
        return None
    usage = envelope.get("usage") or {}
    tokens_in = sum(int(usage.get(k) or 0) for k in
                    ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    model_usage = envelope.get("modelUsage") or {}
    model = next(iter(model_usage), None) or "claude-unknown"
    record = {
        "provider": "anthropic",
        "model": model,
        "pool": COST_BASIS,
        "source": agent,
        "agent": agent,
        "task": task,
        "status": 500 if envelope.get("is_error") else 200,
        "tokens_in": tokens_in,
        "tokens_out": int(usage.get("output_tokens") or 0),
        "cost_usd": float(envelope.get("total_cost_usd") or 0.0),
        "cost_basis": COST_BASIS,
    }
    # The run's transcript session: a `claude -p` run also leaves a transcript the
    # budget scanner reads, and the usage ledger's collect uses this id to count the
    # run once (agentflow_loop.usage_ledger_io.collect).
    session = str(envelope.get("session_id") or "")
    if session:
        record["session"] = session
    return record
