"""The context pack (docs/superpowers/specs/2026-10-03-context-pack.md): one
deterministic, versioned, token-budgeted bundle of four fixed sections - rules,
snapshot, memory, handoff - plus the proposal path by which agents suggest
memory without writing it. Layers point inward: cli_commands -> adapters ->
builder -> core; core imports nothing from the rest of the package."""
