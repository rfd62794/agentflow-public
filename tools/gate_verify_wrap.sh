#!/usr/bin/env bash
# gate_verify_wrap.sh - run a repo's gate.sh under agentflow verify and re-emit
# its verdict as a pytest-parseable summary line.
#
# gate.sh's last line is `GATE <tier> <GREEN|RED> <sha12> tests=P/T fail=F
# browser=... smoke=...` (ElderIchor docs/process/gate.md), which
# verify_recipe.counts_of cannot read - it needs `<n> passed` / `<n> failed`
# text on stdout, and the gate's own reporters write to $LOG files instead.
# This wrapper streams the gate's output through, then - only when a GATE
# verdict line was captured - prints `P passed, F failed` (the last matching
# count wins in counts_of, so the gate's own totals beat any pytest tail it
# echoed on RED) and exits with the gate's own code. A gate that dies before
# its verdict leaves no counts -> verify records "no test summary", a hold,
# never safe.
#
# Skip counts are deliberately not synthesized: gate P/T folds browser/smoke
# and quarantine skips into T-P-F, and echoing them would trip verify's
# AgentFlow-specific 0-skip floor on skips the gate intends. The gate's exit
# code is the pass rule; the GATE line stays in the transcript as evidence.
#
# Lives in AgentFlow, not the gated repo: verify runs recipes in a worktree of
# the branch under test, so a repo-internal helper is absent on heads that
# predate it. Reference it by absolute path from [verify.recipes.<repo>]:
#   test = ["bash C:/Github/AgentFlow/tools/gate_verify_wrap.sh tools/gate/gate.sh full --require smoke,browser"]
# (other installs point at their own AgentFlow checkout path).
set -u
[ $# -ge 1 ] || { echo "usage: $0 <path-to-gate.sh> [gate args...]" >&2; exit 2; }
gate=$1; shift
cap=$(mktemp "${TMPDIR:-/tmp}/gate-wrap.XXXXXX")
bash "$gate" "$@" 2>&1 | tee "$cap"
rc=${PIPESTATUS[0]}
line=$(grep -oE 'tests=[0-9]+/[0-9]+ fail=[0-9]+' "$cap" | tail -1)
if [ -n "$line" ]; then
  p=${line#tests=}; p=${p%%/*}
  f=${line##*fail=}
  echo "gate-wrap: ${p:-0} passed, ${f:-0} failed"
else
  echo "gate-wrap: no GATE verdict line in gate output"
fi
rm -f "$cap"
exit "$rc"
