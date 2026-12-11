"""Replicate: the primary adapter. Every model runs here unless a direct adapter takes it."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from urllib.parse import urlparse

import httpx

from .. import store
from ..config import API, CREATE_TIMEOUT, FROM_EXTENSION, REPLICATE_HOSTS, TOKEN
from .base import Adapter, NetworkDown, Permanent, client, output_urls, request  # noqa: F401 (re-exported)


def headers() -> dict:
    if not TOKEN:
        raise RuntimeError("No Replicate token. If the person has no Replicate account yet, read guide('setup'), which "
                           "walks them through it; the token goes in Claude desktop under Settings, then Plugins, "
                           "then image-studio."
                           if FROM_EXTENSION else "REPLICATE_API_TOKEN is not set. Run ./setup.sh in the image-studio folder.")
    return {"Authorization": f"Bearer {TOKEN}"}


def is_replicate_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    api_host = (urlparse(API).hostname or "").lower()
    return host == api_host or any(host == h or host.endswith("." + h) for h in REPLICATE_HOSTS)


class ReplicateAdapter(Adapter):
    name = "replicate"

    def auth_for(self, url: str) -> dict:
        return headers() if is_replicate_host(url) else {}  # the token goes to Replicate hosts only

    async def store_input(self, c: httpx.AsyncClient, data: bytes, filename: str, ctype: str, digest: str) -> str:
        url = await asyncio.to_thread(store.cached_upload, digest)
        if url:
            return url
        r = await request(c, "POST", f"{API}/files", headers=headers(),
                          files={"content": (filename, data, ctype)}, timeout=180)
        if r.status_code >= 400:
            raise RuntimeError(f"Upload of {filename} failed ({r.status_code}): {r.text[:300]}")
        body = r.json()
        expires = body.get("expires_at") or (store.now() + timedelta(hours=12)).isoformat()
        await asyncio.to_thread(store.remember_upload, digest, body["urls"]["get"], expires)
        return body["urls"]["get"]

    async def create(self, c: httpx.AsyncClient, m, model_input: dict, fallback: bool = True) -> dict:
        """Never retried: if a request reached Replicate, a retry would create and bill a second prediction."""
        slug = m if isinstance(m, str) else m.slug
        try:
            r = await c.post(f"{API}/models/{slug}/predictions",
                             headers={**headers(), "Content-Type": "application/json"},
                             json={"input": model_input}, timeout=CREATE_TIMEOUT)
        except httpx.TransportError as e:
            raise RuntimeError(f"Network error while creating a prediction ({e}). It may have been created; call "
                               "check_job() to look for it before trying again.") from e
        if r.status_code >= 500:  # a gateway error can arrive after the prediction was made
            raise RuntimeError(f"Replicate answered {r.status_code} to the create request. The prediction may have been "
                               "created; call check_job() to look for it before trying again.")
        if r.status_code == 402:
            from ..models import BILLING_PAGE, free_trial_models  # imported here: models imports this module
            free = ", ".join(free_trial_models()) or "none listed"
            raise Permanent(f"Replicate refused to run {slug}: 402 Payment Required. The Replicate account has no billing "
                            f"set up, or its credit has run out, for this model. Nothing was charged for this request. "
                            f"Models a new account can try without billing: {free} (a limited number of runs). To use "
                            f"{slug}, add billing at {BILLING_PAGE}. Replicate's own words: {r.text[:300]}")
        if r.status_code == 410:
            raise Permanent(f"Replicate refused to run {slug}: 410 Gone. Replicate has retired this model, so it will "
                            f"refuse every request; nothing was charged. Pick another model; a newer image-studio "
                            f"release removes it. Replicate's own words: {r.text[:300]}")
        if r.status_code >= 400:
            raise RuntimeError(f"Replicate rejected the request ({r.status_code}): {r.text[:800]}")
        try:
            body = r.json()
            body["id"]
        except Exception as e:
            raise RuntimeError(f"Replicate's answer to the create request could not be read ({e}). The prediction may "
                               "have been created; call check_job() to look for it before trying again.") from e
        return body

    async def get(self, c: httpx.AsyncClient, prediction_id: str, attempts: int = 6) -> dict | None:
        r = await request(c, "GET", f"{API}/predictions/{prediction_id}", headers=headers(), timeout=30,
                          attempts=attempts)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RuntimeError(f"Could not read prediction {prediction_id} ({r.status_code}): {r.text[:200]}")
        return r.json()

    async def recent(self, c: httpx.AsyncClient, pages: int = 3) -> list[dict]:
        url, out = f"{API}/predictions", []
        for _ in range(pages):
            r = await request(c, "GET", url, headers=headers(), timeout=30, attempts=2)
            if r.status_code >= 400:
                raise RuntimeError(f"Could not list predictions ({r.status_code}).")
            body = r.json()
            out += body.get("results", [])
            url = body.get("next")
            if not url:
                break
        return out

    async def schema(self, c: httpx.AsyncClient, slug: str) -> dict:
        r = await request(c, "GET", f"{API}/models/{slug}", headers=headers(), timeout=20, attempts=2)
        if r.status_code >= 400:
            raise RuntimeError(f"Could not read the schema of {slug} ({r.status_code}): {r.text[:200]}")
        return r.json()
