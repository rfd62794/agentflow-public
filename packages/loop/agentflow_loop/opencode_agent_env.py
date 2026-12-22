"""Pure builders for the OpenCode agent lane: argv, child environment, project config.

Everything here is side-effect free except `scrub_output`, which only transforms text.
The deny rules written by `build_project_config` are GUARDRAILS, not a sandbox: the
child still runs as the owner's OS user. The last-match-wins ordering they rely on is
UNVERIFIED until the owner-run smoke test (docs/opencode-smoke-test.md) records a pass.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import quote

KEY_VAR = "OPENCODE_API_KEY"
MODEL_RE = re.compile(r"^[\w.\-/]+$")
MIN_FRAGMENT = 12

# The child sees ONLY these names (matched case-insensitively, as Windows does) plus
# anything starting with an allowed prefix. Every other variable - cloud credentials,
# tokens, AGENTFLOW_*, DQ_ACTOR, OPENCODE_CONFIG* overrides - is dropped.
ENV_ALLOW = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
    "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS", "OS", "LANG",
})
ENV_ALLOW_PREFIXES = ("PROCESSOR_",)


def valid_model(model) -> bool:
    return isinstance(model, str) and bool(MODEL_RE.match(model))


def build_argv(cli: str, model: str, prompt: str, prompt_file=None) -> list[str]:
    """The exact one-shot CLI argv; a prompt file carries the message instead of argv."""
    if not valid_model(model):
        raise ValueError("invalid model name")
    argv = [str(cli), "run", "--model", str(model), "--format", "json",
            "--archived", "--standalone", "--auto"]
    if prompt_file is not None:
        return argv + ["--file", str(prompt_file), "--", "Follow the instructions in the attached file."]
    return argv + ["--", str(prompt)]


def build_env(parent_env: dict, key: str, *, scratch=None, config_path=None) -> dict:
    """An allow-listed child environment: only the OpenCode Go key survives as a credential.

    `scratch` (a directory) points git/gh config at empty files there so a push or a
    `gh` call finds no stored credentials; `config_path` names our generated project
    config explicitly, so an inherited OPENCODE_CONFIG* override cannot replace it.
    OPENCODE_DISABLE_CLAUDE_CODE stops the CLI loading the owner's ~/.claude folder
    (private instructions and skills) into the model's context.
    """
    env = {}
    for name, value in parent_env.items():
        upper = str(name).upper()
        if upper in ENV_ALLOW or upper.startswith(ENV_ALLOW_PREFIXES):
            env[name] = value
    env["OPENCODE_DISABLE_CLAUDE_CODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if scratch is not None:
        scratch = str(scratch)
        env["GIT_CONFIG_GLOBAL"] = scratch + "/gitconfig"
        env["GH_CONFIG_DIR"] = scratch + "/gh"
    if config_path is not None:
        env["OPENCODE_CONFIG"] = str(config_path)
    env[KEY_VAR] = key
    return env


def build_project_config() -> dict:
    """The ordered `opencode.json` permission table: broad allow first, denies last."""
    return {
        "$schema": "https://opencode.ai/config.json",
        "permission": {
            "bash": {
                "*": "allow",
                "git push*": "deny",
                "*git*push*": "deny",
                "*git*remote*": "deny",
                "*git*config*": "deny",
                "gh *": "deny",
                "gh*": "deny",
                "*gh.exe*": "deny",
                "*\\gh*": "deny",
                "*&& gh *": "deny",
                "curl*": "deny",
                "wget*": "deny",
                "*Invoke-WebRequest*": "deny",
                "*Invoke-RestMethod*": "deny",
                "*iwr *": "deny",
                "*irm *": "deny",
                "powershell*": "deny",
                "pwsh*": "deny",
                "*.env*": "deny",
            },
            "read": {
                "*": "allow",
                "*.env": "deny",
                "*.env.*": "deny",
            },
            "edit": {
                "*": "allow",
                "*.env": "deny",
                "*.env.*": "deny",
            },
            "external_directory": "deny",
            "webfetch": "deny",
        },
    }


def permission_order_ok(config: dict) -> bool:
    """True only when every tool's broad allow precedes at least one specific deny."""
    permission = config.get("permission") if isinstance(config, dict) else None
    if not isinstance(permission, dict) or not permission:
        return False
    for rules in permission.values():
        if isinstance(rules, str):
            if rules != "deny":
                return False
            continue
        if not isinstance(rules, dict):
            return False
        entries = list(rules.items())
        star = next((i for i, (pattern, effect) in enumerate(entries)
                     if pattern == "*" and effect == "allow"), None)
        if star is None:
            return False
        if any(effect == "deny" for pattern, effect in entries[:star] if pattern != "*"):
            return False
        if not any(effect == "deny" for pattern, effect in entries[star + 1:]
                   if pattern != "*"):
            return False
    return True


def key_variants(key: str) -> set[str]:
    """The key and its common re-encodings: base64, hex, percent, reversed, \\u escapes."""
    if not key:
        return set()
    raw = key.encode("utf-8", "replace")
    forms = {
        key, key[::-1], quote(key, safe=""),
        raw.hex(), raw.hex().upper(),
        "".join(f"\\u{ord(ch):04x}" for ch in key),
    }
    for encoder in (base64.b64encode, base64.urlsafe_b64encode):
        text = encoder(raw).decode("ascii")
        forms.update({text, text.rstrip("=")})
    return {form for form in forms if form}


def _fragments(variant: str) -> set[str]:
    if len(variant) < MIN_FRAGMENT:
        return {variant}
    return {variant[i:i + MIN_FRAGMENT] for i in range(len(variant) - MIN_FRAGMENT + 1)}


def redact_key(text: str, key: str) -> str:
    """Replace the key, every variant of it and any >=12-character piece of one."""
    if not key or not text:
        return text
    for variant in key_variants(key):
        starts = _fragments(variant)
        width = min(len(variant), MIN_FRAGMENT)
        out, i, n = [], 0, len(text)
        while i < n:
            if text[i:i + width] in starts:
                j = i + width
                while j < n and text[i:j + 1] in variant:
                    j += 1
                out.append("[redacted]")
                i = j
            else:
                out.append(text[i])
                i += 1
        text = "".join(out)
    return text
