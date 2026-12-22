---
kind: prompt
name: queue-counts
description: Report today's directive queue counts by status.
role: skill
executes: true
needs:
  - tool:queue-snapshot
  - grant:Exec(uv run agentflow status)
---
Run the queue-snapshot tool and paste its output verbatim; add nothing.
