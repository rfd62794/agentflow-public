"""The production OpenRouter `GET /credits` fetch seam for the bench."""

from __future__ import annotations

import json
import urllib.request

from agentflow_free import client


def credits_fetcher(settings, *, opener=None, read_secret=None):
    """The production zero-argument OpenRouter `GET /credits` fetch seam."""
    opener = opener or urllib.request.urlopen

    def fetch():
        key = client._key(settings, "openrouter", read_secret)
        if not key:
            return None
        base = client.PROVIDERS["openrouter"].rstrip("/")
        request = urllib.request.Request(f"{base}/credits")
        # Unredirected: urllib copies ordinary headers onto a redirected request,
        # which would hand the key to whatever host a 3xx names.
        request.add_unredirected_header("Authorization", f"Bearer {key}")
        try:
            with opener(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:                               # noqa: BLE001 - probe failure is no reading
            return None

    return fetch
