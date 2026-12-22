import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .store import list_memories

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# Captured once at module import (process start) — must not move into a function
_STARTED_AT: str = datetime.now(timezone.utc).isoformat()


def _get_git_commit() -> str:
    """Return short HEAD hash, or 'unknown' if git is unavailable."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3,
            cwd=Path(__file__).parent.parent,
            creationflags=_NO_WINDOW
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


_GIT_COMMIT: str = _get_git_commit()

_INSTANCE_LABEL: str = os.environ.get("RFD_MEMORY_INSTANCE_LABEL", "unlabeled")


def get_service_info(db_path: str) -> dict:
    """Report the running process's identity — same values regardless of
    which transport (MCP or REST) is asking. recall_mode names the recall path
    actually live in this process: "embeddings" when the optional extra is
    installed, "fts" when recall is FTS5/BM25-only."""
    from .embeddings import is_model_loaded, embeddings_available
    return {
        "git_commit": _GIT_COMMIT,
        "started_at": _STARTED_AT,
        "db_path": str(Path(db_path).resolve()),
        "memory_count": len(list_memories(db_path=db_path)),
        "pid": os.getpid(),
        "instance_label": _INSTANCE_LABEL,
        "model_loaded": is_model_loaded(),
        "recall_mode": "embeddings" if embeddings_available() else "fts",
    }
