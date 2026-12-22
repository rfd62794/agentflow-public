"""The shared write-boundary scrubber (Ledger_Shared_Scrub_At_Write).

`eval_judge.redact` was the strongest scrubber the repo had - a layered,
conservative pass: PEM bodies, credential headers, env and secret-hinted
assignments, URL userinfo passwords, any >=16-char token after a hint name
or a : = @ separator, the known token shapes and the secrets_file's own
path/name (case- and separator-insensitive). It moved here verbatim as
`scrub_text` so one rule serves every writer, not only the judge's prompt
egress; `judge_redact.redact` stays as the thin alias every existing caller
and test still reaches.

`scrub_record` applies `scrub_text` to every string value of a record,
recursively through lists and dicts, leaving keys, numbers, bools and None
untouched. `ledgers.append`/`append_path` run it on every record before
writing, so a ledger line is scrubbed once at the boundary instead of each
reader inheriting whatever rule its writer happened to have. Pure; the
`secrets_file` path is the only config input.

`scrub_home_paths` (username segment of a home path -> [user]) is NOT part
of `scrub_text`: ledger rows are scrubbed at write and a run record's
`log_path` under C:\\Users\\<name>\\AppData must stay readable at rest or
boot_reconcile / deaths._exit_record / exitwatch.load_exit miss the file.
The rule is egress-only - only text leaving the machine opts in, today the
few-shot block's input_head and render.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop import silver
from agentflow_loop.context_pack import redact as _pack_redact


# A dotenv-style assignment at the start of a line: `NAME=value` or
# `export NAME=value` (a pasted .env block is just consecutive ones), case-
# insensitive on the name. The name stays - it is harmless and keeps the
# transcript readable - the value goes.
_ENV_LINE_RE = re.compile(
    r"(?im)^([ \t]*(?:export[ \t]+)?[A-Za-z][A-Za-z0-9_]*=[ \t]*)[^\r\n]*")

# A secret-hinted name carrying a value anywhere on a line - the shapes the
# env-line rule misses: mid-line and short assignments (`db_password=short1`,
# `token: abc`) and quoted names (`{"api_key": "..."}`, where the quote after
# the name is what defeats the shared assignment check). The name, quoting and
# an optional `Bearer ` prefix stay; the value goes. `author:`/`authors:` is a
# git field, not a credential - the exact run `author(s)` keeps it readable.
# Linear AND fail-safe: a match starts only at the START of a name-class run
# (a lookbehind, O(1) per position - without it every position rescanned the
# run, quadratic on 'a.a.a.' runs, 139 s at 48k chars) and a lookahead checks
# the run holds a hint word. The name is the WHOLE run, unbounded, so a hint
# behind any length of name-class prefix still masks (an earlier {0,127} bound
# let a 130-char prefix defeat the scrub).
_NAME_CLASS = r"[A-Za-z0-9_.-]"
_HINT_WORDS = (r"(?:key|token|secret|password|passwd|auth|session|cookie|"
               r"credential|csrf|xsrf)")
_HINT_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<!" + _NAME_CLASS + r")"
    r"(?=" + _NAME_CLASS + r"*?" + _HINT_WORDS + r")"
    r"(?!authors?[\"']?[ \t]*[:=])"
    r"(" + _NAME_CLASS + r"+[\"']?[ \t]*[:=][ \t]*[\"']?(?:Bearer[ \t]+)?)"
    r"([^\s\"',;\[\]{}@]+)")

# `scheme://user:pass@host` URL userinfo - the password half goes. The scheme
# and userinfo spans are bounded: an unbounded `[a-zA-Z0-9+.-]*` re-scanned
# the whole tail at every letter position on 'a.a.a.'-style text.
_URL_USERINFO_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]{0,63}://[^\s/@:'\"]{1,255}:)([^\s/@'\"]{1,255})(@)")

# A PEM private key: the whole armored block goes, and a truncated one (a log
# tail cut mid-key) still loses its base64 body. The `^[ \t]*` anchors let
# both match indented, e.g. a key quoted inside a config dump. `PRIVATE KEY`
# allows trailing words too - `-----BEGIN PGP PRIVATE KEY BLOCK-----` keeps
# a word between KEY and the dashes. A truncated PGP block still loses its
# armor: beside base64 lines the body rule takes `Header: value` armor lines
# and the blank line between headers and body, so the BEGIN marker never
# stands alone.
_PEM_BLOCK_RE = re.compile(
    r"(?ms)^[ \t]*-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----.*?"
    r"^[ \t]*-----END [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----[^\r\n]*")
_PEM_BODY_RE = re.compile(
    r"(?m)^[ \t]*-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----\r?\n"
    r"(?:[ \t]*[A-Za-z0-9+/=]{4,}[ \t]*(?=\r?\n|$)\r?\n?"
    r"|[ \t]*[A-Za-z][\w -]*:[^\r\n]*\r?\n?"
    r"|[ \t]*\r?\n)+")

# A credential header anywhere in a line, not only at a line start - the
# `Authorization: Basic <b64>` inside a quoted `curl -H` string leaks the
# same. `author:`/`authors:` is a git field, not a credential - the lookahead
# keeps it readable. Same run-start + hint-lookahead shape as the hint pass:
# linear, and the name is the whole run so no prefix length defeats it.
_HDR_CLASS = r"[A-Za-z0-9_-]"
_HEADER_RE = re.compile(
    r"(?i)(?<!" + _HDR_CLASS + r")(?!authors?[ \t]*:)"
    r"(?=" + _HDR_CLASS + r"*?(?:cookie|session|auth|csrf|xsrf))"
    r"(" + _HDR_CLASS + r"+[ \t]*:[ \t]*)[^\r\n]*")

# The conservative generic pass that replaced the per-shape rules: a token of
# >=16 chars from [A-Za-z0-9+/=_%.-] right after a secret-hinted name's : or
# =, or within ~3 chars of any : = @ not followed by / (URLs and C:/ paths
# survive); whitespace, newlines and quotes may sit in the gap. Group 1 is
# the kept context, group 2 the masked token.
# The name branch starts only at a name-class run start (linear) with a
# hint-word lookahead; a run that begins `author(s)` + a non-word char needs
# the hint word at offset >=1 (the old regex could still start mid-run).
_GEN_WORDS = r"(?:key|token|secret|pass|auth|cookie|session|credential)"
_GENERIC_SECRET_RE = re.compile(
    r"(?i)((?:(?<!" + _NAME_CLASS + r")[\"']?"
    r"(?:(?!authors?\b)(?=" + _NAME_CLASS + r"*?" + _GEN_WORDS + r")"
    r"|(?=" + _NAME_CLASS + r"+?" + _GEN_WORDS + r"))"
    + _NAME_CLASS + r"+[\"']?[ \t\"']*[:=][\s\"']{0,4}"
    r"|[:=@](?!/)[\s\"']{0,3}))"
    r"([A-Za-z0-9+/=_%.-]{16,})")

# The generic pass's one exemption: a >=16-char token that is only a lowercase
# snake_case identifier (words joined by underscores), carries no hint word
# itself, AND directly follows the death-classifier note's 'death-classifier: '
# prefix. That note embeds its signature slug there (refused_confirmation et
# al) and the pass masked all thirteen >=16-char names to '[redacted]'
# (2026-10-11). The exemption used to fire on ANY bare-separator context -
# but 'db: correct_horse_battery_staple' is a credential shape, not a name, so
# the check now looks at the text immediately before the token, not just at
# group 1 (Sonnet review #688420). 'name: snake_slug', 'name= snake_slug' and
# hinted-name contexts all still mask.
_SNAKE_ID_RE = re.compile(r"[a-z]+(?:_[a-z0-9]+)+")
_WS_QUOTE_RE = re.compile(r"[\s\"']")
_HINT_WORD_RE = re.compile(
    r"(?i)(?:key|token|secret|pass|auth|cookie|session|credential)")


def _ends_with_death_classifier(s: str, end: int) -> bool:
    """True when s[:end] ends with 'death-classifier' + spaces/tabs + ':' +
    <=3 whitespace/quote chars - the old $-anchored regex answered this by
    copying and scanning the whole prefix per match; only the gap before the
    token is read here, so a prompt dense with matches stays linear."""
    i = end
    for _ in range(3):
        if i == 0 or not _WS_QUOTE_RE.match(s[i - 1]):
            break
        i -= 1
    if i == 0 or s[i - 1] != ":":
        return False
    i -= 1
    while i > 0 and s[i - 1] in " \t":
        i -= 1
    return i >= 16 and s[i - 16:i] == "death-classifier"


# The generic pass's second exemption: a ledger task key is `<prefix>:<repo>/
# <directive>.md` (detect.py: review:, exited:, triage:) and the pass masked
# the whole `review:DemoRepo/Demo_Directive.md` path to `review:[redacted]`
# (2026-10-12) - a path, not a credential. The exemption needs BOTH the known
# task prefix immediately before the token AND a token that is wholly a
# relative path (>=1 separator, a `.ext` leaf, only word/dot/dash segment
# characters). A base64-ish token (+ = % chars, no extension leaf) or any
# other context still masks. Segment and depth bounds keep the fullmatch
# linear on long tokens.
_TASK_PREFIXES = ("review:", "exited:", "triage:")
_TASK_PATH_RE = re.compile(
    r"[\w.-]{1,128}(?:[\\/][\w.-]{1,128}){1,32}\.[A-Za-z0-9]{1,5}")


def _ends_with_task_prefix(s: str, end: int) -> bool:
    """True when s[:end] ends with 'review:'/'exited:'/'triage:' at a
    non-word boundary - the old (?:^|[^A-Za-z0-9_-])(...):$ prefix scan,
    answered by reading only the characters right before the token."""
    for word in _TASK_PREFIXES:
        i = end - len(word)
        if i < 0 or s[i:end].lower() != word:
            continue
        return i == 0 or not (s[i - 1].isascii()
                              and (s[i - 1].isalnum() or s[i - 1] in "_-"))
    return False

# A home-directory path leaks the local account name: C:\Users\<name>\...,
# C:\Documents and Settings\<name>\..., \\server\users\<name> and
# \\server\share\<name> (the per-user share convention), /Users/<name>/...,
# /home/<name>/.... Only the <name> segment is masked (to `[user]`, not the
# generic [redacted] - it is a username, not a credential); the rest of the
# path stays, so a scrubbed path is still a path. The name may end at a
# separator or the string's end - a bare `C:\Users\robert` still masks -
# while `/homeless/x`, `myUsers/x/` and `\\server\public\docs` (no
# `/home/`, word-boundary `Users`, or users/share share-name shape) never
# fire. The (?<![\w.-]) lookbehind on the /Users//home/ branches keeps a
# URL path segment out of the rule - https://x.com/home/about/ is a page
# route, not a home dir.
# Egress-only: applied by scrub_home_paths, never by scrub_text - see the
# module docstring.
_USER_PATH_RE = re.compile(
    r"(?i)([A-Za-z]:[\\/]+(?:Users|Documents and Settings)[\\/]+"
    r"|(?<![\w.-])/Users/|(?<![\w.-])/home/"
    r"|\\\\[^\\/\s]+[\\/]+(?:(?:users|share)\$?[\\/])+)"
    r"([^\\/\s]+)(?=[\\/]|$)")


def _generic_secret_sub(m: re.Match) -> str:
    """context + REDACTED, except the death-classifier signature slug: group 1
    is only the ': ' separator for the bare branch, so the exemption tests the
    text right before the token - 'death-classifier: refused_confirmation'
    keeps its slug while 'db: a_snake_slug' and 'token: a_snake_slug' both
    mask."""
    context, token = m.group(1), m.group(2)
    if _SNAKE_ID_RE.fullmatch(token) and not _HINT_WORD_RE.search(token) \
            and _ends_with_death_classifier(m.string, m.start(2)):
        return m.group(0)
    if _ends_with_task_prefix(m.string, m.start(2)) \
            and _TASK_PATH_RE.fullmatch(token):
        return m.group(0)
    return context + silver.REDACTED


def _path_re(text: str) -> re.Pattern:
    """`text` as an escaped literal that still matches when the case or the
    path separators differ - C:\\a\\secrets.env vs c:/a/SECRETS.ENV."""
    parts = [p for p in re.split(r"[\\/]+", str(text)) if p]
    return re.compile(r"[\\/]+".join(re.escape(p) for p in parts),
                      re.IGNORECASE)


def scrub_text(text: str, *, secrets_file=None) -> str:
    """`text` with what must never reach an outside provider stripped: PEM
    private-key bodies (indented or truncated too), credential header values
    anywhere in a line, env/dotenv and secret-hinted assignment values, URL
    userinfo passwords, any >=16-char token after a secret-hinted name or a
    : = @ separator, the known token shapes (sk-*/gh*/xox*/AKIA/ASIA/AIza/
    bare-JWT/Bearer/... via the shared context_pack redactor), and the
    install's secrets_file path and filename - case- and
    separator-insensitive. Home-directory
    usernames are deliberately NOT masked here - that rule is egress-only,
    see scrub_home_paths."""
    out = str(text or "")
    if secrets_file:
        path = Path(str(secrets_file))
        for form in (str(path), path.as_posix(), path.name):
            out = _path_re(form).sub(silver.REDACTED, out)
    out = _PEM_BLOCK_RE.sub(silver.REDACTED, out)
    out = _PEM_BODY_RE.sub(silver.REDACTED, out)
    out = _HEADER_RE.sub(lambda m: m.group(1) + silver.REDACTED, out)
    out = _ENV_LINE_RE.sub(lambda m: m.group(1) + silver.REDACTED, out)
    out = _HINT_ASSIGNMENT_RE.sub(lambda m: m.group(1) + silver.REDACTED, out)
    out = _URL_USERINFO_RE.sub(
        lambda m: m.group(1) + silver.REDACTED + m.group(3), out)
    out = _GENERIC_SECRET_RE.sub(_generic_secret_sub, out)
    return _pack_redact.redact(out)


def scrub_record(record: dict, *, secrets_file=None) -> dict:
    """`record` with `scrub_text` applied to every string value, recursively
    through lists and dicts - keys, numbers, bools and None untouched. A new
    container is returned; the input is never mutated (pure). `cwd`/`host`/
    `path`-like values keep their shape: a scrubbed path is still a path -
    only a secret-hinted segment is masked."""
    if isinstance(record, str):
        return scrub_text(record, secrets_file=secrets_file)
    if isinstance(record, dict):
        return {k: scrub_record(v, secrets_file=secrets_file)
                for k, v in record.items()}
    if isinstance(record, tuple) and hasattr(record, "_fields") \
            and hasattr(record, "_asdict"):
        # a namedtuple: its __new__ takes the fields positionally, so the
        # plain-tuple branch's type(row)(generator) crashed with TypeError.
        # Iterate the row itself - field order, same as _asdict() - and
        # rebuild the same type. A subclass with a custom __new__ still
        # rejects the field-wise call, so _make and finally a plain tuple
        # are the fallbacks - the scrubbed values are never returned raw.
        scrubbed = [scrub_record(v, secrets_file=secrets_file) for v in record]
        try:
            return type(record)(*scrubbed)
        except (TypeError, ValueError):
            pass
        try:
            return type(record)._make(scrubbed)
        except (TypeError, ValueError, AttributeError):
            return tuple(scrubbed)
    if isinstance(record, (list, tuple)):
        return type(record)(scrub_record(v, secrets_file=secrets_file)
                            for v in record)
    return record


def scrub_home_paths(text: str) -> str:
    """`text` with the username segment of a home-directory path masked to
    `[user]` (C:\\Users\\<name>, /Users/<name>, /home/<name>; the rest of
    the path kept).

    EGRESS-ONLY, deliberately not in scrub_text: ledgers.append runs
    scrub_record over every row at write, and a run record's `log_path`
    under C:\\Users\\<name>\\AppData\\Local\\AgentFlow must stay readable
    at rest - masking it left boot_reconcile, deaths._exit_record and
    exitwatch.load_exit pointing at files that do not exist (second-round
    regression, 2026-10-12). Only text leaving the machine calls this -
    the few-shot block's input_head and render."""
    return _USER_PATH_RE.sub(r"\g<1>[user]", str(text or ""))
