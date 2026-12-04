"""Replicate HTTP API: uploads, predictions, model schemas."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import store
from .config import API, CREATE_TIMEOUT, REPLICATE_HOSTS, RETRY_BASE, TOKEN, FROM_EXTENSION
from .images import prepare_input

RETRY_STATUS = {429, 500, 502, 503, 504}


class NetworkDown(RuntimeError):
    """Replicate could not be reached (network down, DNS, 5xx, 429) after several attempts. Worth retrying."""


class Permanent(RuntimeError):
    """An error that retrying cannot fix (bad URL, unreadable output)."""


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


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True)


async def request(c: httpx.AsyncClient, method: str, url: str, *, attempts: int = 6, **kw) -> httpx.Response:
    last: Exception | None = None
    for i in range(attempts):
        try:
            r = await c.request(method, url, **kw)
            if r.status_code not in RETRY_STATUS:
                return r
            last = RuntimeError(f"{r.status_code} from {url.split('?')[0]}: {r.text[:200]}")
        except (httpx.UnsupportedProtocol, httpx.InvalidURL) as e:
            raise Permanent(f"Not a usable URL: {url[:120]} ({e})") from e
        except httpx.TransportError as e:
            last = e
        if i < attempts - 1:
            await asyncio.sleep(min(RETRY_BASE * 2 ** i, 30))
    raise NetworkDown(f"Replicate unreachable after {attempts} attempts: {last}")


def _inline(path: Path, full_size: bool, background: str | None, min_side: int = 0, max_mp: float = 0.0) -> tuple[str, dict]:
    """A JPEG data URL under 1 MB (Replicate's recommended limit for data URLs)."""
    import io
    from .images import flatten, input_image
    from PIL import Image as PILImage
    im = flatten(input_image(path, full_size, background, min_side, max_mp), "#FFFFFF").convert("RGB")
    side, quality = 2048, 92
    while True:
        copy = im.copy()
        copy.thumbnail((side, side), PILImage.LANCZOS)
        buf = io.BytesIO()
        copy.save(buf, "JPEG", quality=quality)
        data = buf.getvalue()
        if len(data) < 950_000 or side <= 512:
            break
        side, quality = int(side * 0.8), max(80, quality - 4)
    info = {"sent_sha256": store.sha256_bytes(data), "sent_size": list(copy.size), "sent_format": "image/jpeg (inline)"}
    return "data:image/jpeg;base64," + base64.b64encode(data).decode(), info


async def upload(c: httpx.AsyncClient, path: Path, full_size: bool, inline: bool = False,
                 background: str | None = "#FFFFFF", min_side: int = 0, max_mp: float = 0.0,
                 exact: bool = False, max_bytes: int = 0) -> dict:
    if inline:
        url, info = await asyncio.to_thread(_inline, path, full_size, background, min_side, max_mp)
        return {"url": url, **info}
    data, filename, ctype, size = await asyncio.to_thread(prepare_input, path, full_size, background, min_side, max_mp,
                                                          exact, max_bytes)
    digest = store.sha256_bytes(data)
    info = {"sent_sha256": digest, "sent_size": list(size), "sent_format": ctype}
    url = await asyncio.to_thread(store.cached_upload, digest)
    if url:
        return {"url": url, **info}
    r = await request(c, "POST", f"{API}/files", headers=headers(),
                      files={"content": (filename, data, ctype)}, timeout=180)
    if r.status_code >= 400:
        raise RuntimeError(f"Upload of {path.name} failed ({r.status_code}): {r.text[:300]}")
    body = r.json()
    expires = body.get("expires_at") or (store.now() + timedelta(hours=12)).isoformat()
    await asyncio.to_thread(store.remember_upload, digest, body["urls"]["get"], expires)
    return {"url": body["urls"]["get"], **info}


async def create_prediction(c: httpx.AsyncClient, slug: str, model_input: dict) -> dict:
    """Never retried: if a request reached Replicate, a retry would create and bill a second prediction."""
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
        from .models import BILLING_PAGE, free_trial_models  # imported here: models imports this module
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


async def get_prediction(c: httpx.AsyncClient, prediction_id: str, attempts: int = 6) -> dict | None:
    r = await request(c, "GET", f"{API}/predictions/{prediction_id}", headers=headers(), timeout=30, attempts=attempts)
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise RuntimeError(f"Could not read prediction {prediction_id} ({r.status_code}): {r.text[:200]}")
    return r.json()


async def recent_predictions(c: httpx.AsyncClient, pages: int = 3) -> list[dict]:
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


def output_urls(output) -> list[str]:
    """Normalise the shapes models return: a URL, a list of URLs, or dicts/lists holding them."""
    if output is None:
        return []
    if isinstance(output, str):
        return [output]
    if isinstance(output, list):
        urls = []
        for item in output:
            urls += output_urls(item)
        return urls
    if isinstance(output, dict):
        for key in ("images", "image", "output", "outputs", "url", "urls", "files"):
            if key in output:
                return output_urls(output[key])
        return [v for v in output.values() if isinstance(v, str) and v.startswith(("http", "data:"))]
    return []


async def fetch_output(c: httpx.AsyncClient, url: str) -> bytes:
    if url.startswith("data:"):
        try:
            return base64.b64decode(url.split(",", 1)[1])
        except Exception as e:
            raise Permanent(f"Unreadable data URL output ({e})") from e
    if not url.startswith(("http://", "https://")):
        raise Permanent(f"Output is not a URL: {url[:120]}")
    hdrs = headers() if is_replicate_host(url) else {}  # the token goes to Replicate hosts only
    r = await request(c, "GET", url, headers=hdrs, timeout=180)
    if r.status_code in (404, 410):
        raise Permanent(f"Download refused ({r.status_code}); the output has expired.")
    if 400 <= r.status_code < 500:  # 401/403 and the like may pass (token change, a host hiccup): retry next pass
        raise NetworkDown(f"Download refused ({r.status_code}); will retry.")
    if r.status_code >= 400:
        raise NetworkDown(f"Download failed ({r.status_code}).")
    return r.content


async def model_schema(c: httpx.AsyncClient, slug: str) -> dict:
    r = await request(c, "GET", f"{API}/models/{slug}", headers=headers(), timeout=20, attempts=2)
    if r.status_code >= 400:
        raise RuntimeError(f"Could not read the schema of {slug} ({r.status_code}): {r.text[:200]}")
    return r.json()
