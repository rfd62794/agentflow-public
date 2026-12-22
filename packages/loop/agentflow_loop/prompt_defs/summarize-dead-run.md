---
kind: prompt
name: summarize-dead-run
role: system
description: "The specialist lane's summarizer: what a dead coding run was doing and why it most likely stopped, in 3 lines."
variables: [tail]
---
A coding agent's run died. In at most 3 lines: what it was doing last, and the most likely reason it stopped. Log tail:
{tail}
