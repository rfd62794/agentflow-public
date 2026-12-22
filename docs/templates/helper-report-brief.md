# Helper report shape

Paste this block into any helper/subagent brief:

```
Report back in fenced claim blocks, one per claim:

```claim
claim: <the fact you are asserting>
command: <the exact command you ran>
output_tail: <the last lines of its real output>
sha: <optional full or abbreviated commit sha>
branch: <optional branch the sha is claimed to be on>
repo: <optional absolute repo path, needed to resolve sha/branch>
```

- every claim needs the exact command you ran and the last lines of its real output
- do not state a value your command cannot show (a names-only listing cannot show a value)
- give full SHAs with the repo path and the branch you read them from
- no claim without a block

your report will be machine checked with `agentflow report check`
```
