queue_snapshot is a deterministic specialist: its `command` prints today's
queue counts by status, counted from the `| Status |` rows inside the
`<!-- queue:start -->` blocks of `docs/directives/*.md`.

The command runs with the directive's worktree as its working directory and its
stdout becomes the note verbatim (markdown_note contract). No model is ever
called — the roster row exists so the job is visible, logged and retryable like
every other specialist, while costing nothing to run.
