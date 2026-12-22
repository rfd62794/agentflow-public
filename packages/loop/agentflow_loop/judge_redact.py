"""The eval judge's redaction pass - now the shared scrub.scrub_text.

Transcripts leave the machine, so egress is opt-in and prompts are redacted:
the layered pass (PEM bodies, credential headers, env and secret-hinted
assignments, URL userinfo passwords, >=16-char tokens after a hint name or a
: = @ separator, the known token shapes, the secrets_file's own path/name)
lives in `agentflow_loop.scrub.scrub_text` - moved verbatim under
Ledger_Shared_Scrub_At_Write so the ledger write boundary shares the one
rule. `redact` stays here as the thin alias every caller and test reaches
through `eval_judge.redact` / `judge_prompt`; it keeps the old positional
`secrets_file` signature.
"""

from __future__ import annotations

from agentflow_loop.scrub import scrub_text


def redact(text: str, secrets_file=None) -> str:
    return scrub_text(text, secrets_file=secrets_file)
