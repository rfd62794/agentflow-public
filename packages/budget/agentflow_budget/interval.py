"""Wilson score intervals and the small-sample label, shared by both scorecards.

agentflow_budget is dependency-free and cannot import agentflow_loop, so the Wilson
interval the eval scorecard (`agentflow eval report`) prints lives here and the loop
package re-exports it. Every rate shows its k/n and its interval, and a window under
LOW_N earns the `low n` label - a label, never a verdict.
"""

from __future__ import annotations

import math

LOW_N = 15


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """The Wilson score interval: honest at the small n a harness produces, where the
    normal approximation gives impossible bounds (Bowyer et al. 2025)."""
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def low_n(n: int, floor: int = LOW_N) -> bool:
    """True when the window is too small to read a rate from."""
    return n < floor


def rate_text(k: int, n: int) -> str:
    """`8/20 40% [22%-61%]` - the count, the rate and its Wilson 95% interval;
    `-` when nothing merged."""
    ci = wilson(k, n)
    if ci is None:
        return "-"
    return f"{k}/{n} {k / n:.0%} [{ci[0]:.0%}-{ci[1]:.0%}]"
