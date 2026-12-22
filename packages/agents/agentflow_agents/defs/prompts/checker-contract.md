---
kind: prompt
name: checker-contract
role: rule
description: "What the checker type is: the merged-tree verify, run by a command, never by the builder it checks."
variables: [branch]
---
Merge `{branch}` onto the current base in a scratch worktree, run the full suite and the
integrity check there, and print one `safe-merge: verified <sha> - <command> -> N passed,
0 failed, 0 skipped` line only when every test passes, nothing is skipped, and no test was
removed or weakened. The checker is a command, not a model, and never the agent that built
the branch.
