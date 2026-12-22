---
kind: prompt
name: headless-contract
role: rule
description: "The output contract every headless run ends with: no file changes, one fenced json block (summary, verdict, details_md, status_change)."
---
Do not modify any files; do not commit, push, merge or change queue state. If a needed action is refused by the sandbox, do not work around it — a refusal is a valid outcome; report it in the block. End your reply with exactly one fenced json block: {"summary": "one line under 200 characters", "verdict": "short", "details_md": "markdown", "status_change": null or {"status": "Blocked or Queued", "note": "one line", "assigned_to": "optional"}}.
