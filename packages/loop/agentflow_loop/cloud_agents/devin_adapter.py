"""The Devin v3 sessions adapter (spec 1.1): request builder + session calls.

Everything goes to https://api.devin.ai/v3/organizations/{org_id}/... behind
the injectable HttpClient seam, so every test runs on a fake. The key and the
org id are constructor arguments only: neither is stored on the handle, logged,
or placed in the prompt, and AdapterError text is re-scrubbed against both so a
provider error that echoes the Authorization header or the request path (an
RFC 7807 `instance`) still cannot carry them. Facts, sources and what is NOT
verified: docs/notes/cloud-devin-v3-facts.md. Anything the reference leaves
open fails closed: an unrecognised status is "unknown" (never done), a missing
ACU figure is None (never zero).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from agentflow_loop.cloud_agents import settings as cloud_settings
from agentflow_loop.cloud_agents.adapter import (
    AdapterError, CloudHandle, SessionStatus)
from agentflow_loop.cloud_agents.http import HttpClient

BASE_URL = "https://api.devin.ai/v3"

#: values shorter than this are never scrubbed (the "-" test placeholder would
#: otherwise rewrite every hyphen in an error message).
_MIN_SCRUB = 4

#: suspended + one of these = the session went quiet waiting on a person.
_SUSPENDED_WAITING = frozenset({"inactivity", "user_request"})
#: suspended + one of these = the plan/org refused more compute, or it errored.
_SUSPENDED_DEAD = frozenset({
    "usage_limit_exceeded", "out_of_credits", "out_of_quota",
    "no_quota_allocation", "payment_declined", "org_usage_limit_exceeded",
    "user_usage_limit_exceeded", "total_session_limit_exceeded",
    "contract_expired", "error"})


def result_schema() -> dict:
    """The structured_output_schema sent at create: the headless-contract
    object (prompt_defs/headless-contract.md) as JSON Schema Draft 7,
    self-contained and far under the 64 KB cap."""
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "summary": {"type": "string"},
            "verdict": {"type": "string"},
            "details_md": {"type": "string"},
            "status_change": {
                "type": ["object", "null"],
                "properties": {
                    "status": {"type": "string"},
                    "note": {"type": "string"},
                    "assigned_to": {"type": "string"},
                },
            },
        },
        "required": ["summary", "verdict"],
    }


def build_request(prompt: str, *, run_id: str, slug: str, repo: str,
                  install: str, max_acu_limit: int, schema: dict) -> dict:
    """The exact dict POSTed to /v3/organizations/{org_id}/sessions (spec 1.4
    step 4): only fields the v3 create reference lists. v3 has no idempotency
    key, so a retried create is NOT safe - the run id rides as a tag and the
    caller never retries. `secret_ids` [] means no org secrets and
    `session_secrets` is never present; `create_as_user_id` is never sent.
    `repo` travels in the prompt, not a wire field."""
    return {
        "prompt": prompt,
        "max_acu_limit": int(max_acu_limit),
        "tags": ["agentflow", slug, run_id, install],
        "title": slug,
        "secret_ids": [],
        "structured_output_schema": schema,
        "structured_output_required": True,
    }


@dataclass(frozen=True)
class DevinRequest:
    """create()'s argument: the wire body plus the handle context the body
    alone does not carry (repo and branch live in the prompt, not the dict).
    `mode`/`pr` mark a Tower-pilot review session (read-only, no push)."""
    body: dict
    run_id: str
    slug: str
    repo: str
    branch: str
    mode: str = "build"
    pr: int | None = None


def secret_path(settings) -> Path | None:
    """The ONE file DEVIN_API_KEY and DEVIN_ORG_ID are read from (WP5):
    [cloud_agents.devin] api_key_file when set (relative = under state_dir),
    else the install's secrets_file. A set-but-missing api_key_file never
    falls back to the other file."""
    named = cloud_settings.load(settings).devin.api_key_file
    if named:
        path = Path(named)
        if not path.is_absolute():
            path = Path(getattr(settings, "state_dir", ".")) / path
        return path
    fallback = getattr(settings, "secrets_file", None)
    return Path(fallback) if fallback else None


def _read(settings, name: str) -> str | None:
    path = secret_path(settings)
    if path is None:
        return None
    from agentflow_loop import secrets_cmd
    value, _count = secrets_cmd.read_secret_ex(path, name)
    return value


def load_key(settings) -> str | None:
    """DEVIN_API_KEY (a `cog_` service-user key - NOT the CLI session token
    credentials.toml holds, which devin_track reads). Read at call time,
    returned to the caller, never written anywhere; None when absent."""
    return _read(settings, "DEVIN_API_KEY")


def load_org_id(settings) -> str | None:
    """DEVIN_ORG_ID from the same file as the key. Read at call time, never
    stored on the handle or echoed; None when absent, which refuses the launch."""
    return _read(settings, "DEVIN_ORG_ID")


def devin_id(session_id) -> str:
    """The v3 path identifier: the session id prefixed with `devin-` (get,
    archive and messages take it that way). Idempotent; "" stays ""."""
    sid = str(session_id or "").strip()
    return sid if not sid or sid.startswith("devin-") else f"devin-{sid}"


def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "Accept": "application/json",
            "Content-Type": "application/json"}


def _scrub(text, secrets) -> str:
    out = str(text)
    for value in secrets:
        if value and len(str(value)) >= _MIN_SCRUB:
            out = out.replace(str(value), "***")
    return out


def _failure(resp, secrets) -> str | None:
    """The scrubbed failure text for a Response, or None on a clean JSON 2xx.
    A v3 RFC 7807 body contributes its `detail` (else `title`); the raw error
    text is the fallback."""
    ok = 200 <= resp.status < 300 and resp.body is not None
    if resp.error is None and ok:
        return None
    text = None
    if isinstance(resp.body, dict):
        for field in ("detail", "title"):
            if isinstance(resp.body.get(field), str) and resp.body[field]:
                text = f"HTTP {resp.status}: {resp.body[field]}"
                break
    if text is None:
        text = resp.error or f"HTTP {resp.status}: not a JSON object answer"
    return _scrub(text, secrets)[:300]


def map_status(body: dict) -> str:
    """The v3 status/status_detail pair -> working | blocked | finished |
    expired | unknown. Anything not listed in the reference is "unknown",
    which the poll treats as still-running until the timeout - never a pass.
    `exit` -> finished only hands the session to ingest, which still demands a
    valid verdict; whether exit can also mean a cancelled session is
    UNVERIFIED (docs/notes/cloud-devin-v3-facts.md)."""
    status = str(body.get("status") or "")
    detail = str(body.get("status_detail") or "")
    if status in ("new", "claimed", "resuming"):
        return "working"
    if status == "running":
        return {"working": "working", "waiting_for_user": "blocked",
                "waiting_for_approval": "blocked",
                "finished": "finished"}.get(detail, "unknown")
    if status == "exit":
        return "finished"
    if status == "error":
        return "expired"
    if status == "suspended":
        if detail in _SUSPENDED_WAITING:
            return "blocked"
        if detail in _SUSPENDED_DEAD:
            return "expired"
    return "unknown"


def probe_self(client: HttpClient, key: str, org_id: str | None = None, *,
               base_url: str = BASE_URL) -> dict:
    """GET /v3/self, read-only, never raises, never returns key or org id
    text: {ok, status, principal_type, service_user_name, org_match, error}.
    `org_match` is True/False when both org ids are known, else None."""
    out = {"ok": False, "status": 0, "principal_type": None,
           "service_user_name": None, "org_match": None, "error": None}
    secrets = (key, org_id)
    if not key:
        out["error"] = "no key"
        return out
    try:
        resp = client.request("GET", f"{(base_url or BASE_URL).rstrip('/')}/self",
                              headers=_headers(key), body=None, timeout=30)
    except Exception as exc:                                    # noqa: BLE001
        out["error"] = _scrub(exc, secrets)[:300]
        return out
    out["status"] = int(resp.status)
    out["error"] = _failure(resp, secrets)
    body = resp.body if out["error"] is None else None
    if isinstance(body, dict) and isinstance(body.get("principal_type"), str):
        out["ok"] = True
        out["principal_type"] = body["principal_type"]
        name = body.get("service_user_name")
        out["service_user_name"] = name if isinstance(name, str) else None
        if org_id and isinstance(body.get("org_id"), str):
            out["org_match"] = body["org_id"] == org_id
    elif out["error"] is None:
        out["error"] = "/v3/self answered without a principal"
    return out


class DevinAdapter:
    """The CloudAdapter Protocol over the Devin v3 organization sessions API."""

    def __init__(self, client: HttpClient, key: str, org_id: str,
                 base_url: str = BASE_URL):
        self._client = client
        self._key = key
        self._org = org_id
        self._base = (base_url or BASE_URL).rstrip("/")

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self._org:
            raise AdapterError("no Devin org id: refusing the call")
        url = f"{self._base}/organizations/{quote(self._org, safe='')}{path}"
        resp = self._client.request(
            method, url, headers=_headers(self._key), body=body, timeout=60)
        # The client already scrubs headers; scrub again against the key and
        # the org id so a fake, a future client or a problem `instance` can
        # never surface either.
        text = _failure(resp, (self._key, self._org))
        if text is not None:
            raise AdapterError(text, status=resp.status)
        return resp.body

    def _session_path(self, handle: CloudHandle, suffix: str = "") -> str:
        return f"/sessions/{quote(devin_id(handle.session_id), safe='')}{suffix}"

    def create(self, request: DevinRequest) -> CloudHandle:
        """POST .../sessions, then the handle - the caller writes the run row
        BEFORE the first status poll (spec 1.4 step 5), so a crash cannot
        orphan a paid session. The handle's session_id is the devin_id."""
        body = self._call("POST", "/sessions", body=request.body)
        sid = devin_id(body.get("session_id") or body.get("devin_id"))
        if not sid:
            raise AdapterError("create answered without a session id (url "
                               f"{body.get('url') or 'unknown'})")
        return CloudHandle(
            where="cloud-devin",
            session_id=sid,
            url=str(body.get("url") or ""),
            run_id=request.run_id,
            slug=request.slug,
            repo=request.repo,
            branch=request.branch,
            created_at=datetime.now().isoformat(timespec="seconds"),
            mode=request.mode,
            pr=request.pr)

    def status(self, handle: CloudHandle) -> SessionStatus:
        """GET .../sessions/{devin_id}. A figure the response lacks is absent
        (None), never zero."""
        body = self._call("GET", self._session_path(handle))
        prs = body.get("pull_requests")
        first = prs[0] if isinstance(prs, list) and prs else None
        pr_url = first.get("pr_url") if isinstance(first, dict) else None
        structured = body.get("structured_output")
        acus = body.get("acus_consumed")
        real = isinstance(acus, (int, float)) and not isinstance(acus, bool)
        return SessionStatus(
            state=map_status(body),
            structured_output=structured if isinstance(structured, dict) else None,
            pr_url=pr_url if isinstance(pr_url, str) else None,
            raw=body,
            acus=float(acus) if real else None)

    def result(self, handle: CloudHandle) -> dict | None:
        """The session's structured_output - the contract block as data."""
        return self.status(handle).structured_output

    def cancel(self, handle: CloudHandle) -> bool:
        """Stays False: archive() sleeps a running session, but nothing in the
        reference says that stops ACU billing, and no terminate call is wired.
        The harness marks the handle dead locally; max_acu_limit is the real
        backstop (spec 1.5)."""
        return False

    def archive(self, handle: CloudHandle) -> bool:
        """POST .../sessions/{devin_id}/archive: archive the session and put it
        to sleep. Not cancel(): see there. False on any provider refusal."""
        try:
            self._call("POST", self._session_path(handle, "/archive"))
        except AdapterError:
            return False
        return True

    def cost(self, handle: CloudHandle) -> dict | None:
        """{"acus": n} from the session's own acus_consumed, or None when the
        response carries none (unknown: the caller must price it at the cap)."""
        acus = self.status(handle).acus
        return {"acus": acus} if acus is not None else None

    def list_sessions(self, first: int = 25, after: str | None = None) -> dict:
        """One page: GET .../sessions?first=N[&after=cursor] ->
        {items, end_cursor, has_next_page, total} (v3 cursor pagination)."""
        query = {"first": int(first)}
        if after:
            query["after"] = after
        return self._call("GET", f"/sessions?{urlencode(query)}")

    def iter_sessions(self, page_size: int = 50, max_pages: int = 20):
        """Every session dict, following end_cursor; stops at the last page, a
        missing cursor (fail closed - never loops) or max_pages."""
        after = None
        for _ in range(max_pages):
            page = self.list_sessions(first=page_size, after=after)
            yield from (i for i in page.get("items") or () if isinstance(i, dict))
            after = page.get("end_cursor")
            if not page.get("has_next_page") or not after:
                return
