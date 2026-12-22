"""Sonnet-equivalent weighted tokens per model family."""

DEFAULT_WEIGHTS = {"opus": 5.0, "fable": 5.0, "sonnet": 1.0, "haiku": 0.33}

# The least-squares weight fit (L4) only engages once this many snapshot deltas exist.
FIT_MIN = 20
# Fitted weights are clamped into this range so one weird week cannot zero a family.
FIT_CLAMP = (0.2, 10.0)


def family(model: str) -> str:
    """'claude-opus-5' -> 'opus', 'claude-haiku-4-5-20251001' -> 'haiku'; unknown -> 'sonnet'."""
    model = model or ""
    for fam in DEFAULT_WEIGHTS:
        if fam in model:
            return fam
    return "sonnet"


def base_units(usage: dict) -> float:
    """Unweighted tokens for one message - the unit the weight fit works in."""
    u = usage or {}
    return (
        (u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)) * 1.0
        + u.get("cache_read_input_tokens", 0) * 0.1
        + u.get("output_tokens", 0) * 5.0
    )


def units(usage: dict, model: str, weights: dict = DEFAULT_WEIGHTS) -> float:
    """Sonnet-equivalent weighted tokens for one message:
    (input_tokens + cache_creation_input_tokens) * 1.0 + cache_read_input_tokens * 0.1
    + output_tokens * 5.0, all times weights[family(model)]. Missing keys count as 0."""
    return base_units(usage) * weights.get(family(model), 1.0)


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gauss elimination with partial pivoting on the n x n system a x = b.
    None when the system is singular (a family column of all zeros lands here)."""
    n = len(b)
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            return None
        a[col], a[piv] = a[piv], a[col]
        for row in range(col + 1, n):
            f = a[row][col] / a[col][col]
            for k in range(col, n):
                a[row][k] -= f * a[col][k]
            b[row] -= f * b[col]
    x = [0.0] * n
    for row in range(n - 1, -1, -1):
        x[row] = (b[row] - sum(a[row][k] * x[k] for k in range(row + 1, n))) / a[row][row]
    return x


def fit(deltas: list, default: dict = DEFAULT_WEIGHTS) -> dict | None:
    """Least-squares family weights from snapshot deltas (spec L4).

    `deltas` is a list of (per-family base-unit deltas, pct-delta as a fraction):
    pct_delta ~= sum_f w_f * units_f / weekly_capacity. The capacity is unknown,
    so the fit solves for g_f = w_f / capacity and recovers the weights as
    g_f / g_sonnet - sonnet is the reference unit and is never re-scaled.
    Each weight is clamped to FIT_CLAMP; None when fewer than FIT_MIN deltas or
    the sonnet coefficient is unidentifiable.
    """
    fams = list(default)
    idx = {f: i for i, f in enumerate(fams)}
    if len(deltas) < FIT_MIN:
        return None
    n = len(fams)
    m = [[0.0] * n for _ in range(n)]
    b = [0.0] * n
    for units_by_fam, dy in deltas:
        row = [float(units_by_fam.get(f, 0.0)) for f in fams]
        for i in range(n):
            b[i] += row[i] * dy
            for j in range(n):
                m[i][j] += row[i] * row[j]
    # A tiny ridge keeps a nearly-absent family from making the system singular.
    ridge = max(max(m[i][i] for i in range(n)), 1.0) * 1e-9
    for i in range(n):
        m[i][i] += ridge
    g = _solve(m, b)
    if g is None or g[idx["sonnet"]] <= 0:
        return None
    lo, hi = FIT_CLAMP
    out = dict(default)
    for f in fams:
        if f == "sonnet":
            continue
        out[f] = min(hi, max(lo, g[idx[f]] / g[idx["sonnet"]]))
    return out
