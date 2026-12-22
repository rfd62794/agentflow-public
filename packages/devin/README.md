# DevinCLIMCP

A supervised harness for headless Devin CLI runs: preflight, launch, watch, recover, verify.

Devin does the build work in the Trinity, dispatched by DirectiveQueueMCP. The queue owns
the launch; this package adopts the launched run and carries the supervision that used to
fall to an interactive Claude session. It detects; the queue decides.

See `docs/superpowers/specs/2026-09-19-devin-cli-harness-design.md`.
