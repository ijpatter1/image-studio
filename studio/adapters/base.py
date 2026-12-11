"""What every provider adapter shares: errors, retried requests, preparing inputs, reading outputs, and the
prediction lifecycle for providers whose API answers in one long call.

Replicate is the primary adapter. A direct adapter (Google, ...) is an override for the models whose
models.toml entry has a `direct.<provider>` table; runs fall back to Replicate wherever that is safe."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import secrets
import time
from pathlib import Path

import httpx

from .. import store
from ..config import RETRY_BASE, STATE_DIR, log
from ..images import prepare_input

RETRY_STATUS = {429, 500, 502, 503, 504}
DIRECT_DIR = STATE_DIR / "direct"  # inputs sent to, and outputs received from, direct providers


class NetworkDown(RuntimeError):
    """The provider could not be reached (network down, DNS, 5xx, 429) after several attempts. Worth retrying."""


class Permanent(RuntimeError):
    """An error that retrying cannot fix (bad URL, unreadable output)."""


class Refused(RuntimeError):
    """A direct provider turned the request down before doing any work, so nothing was billed and the run can
    safely go to Replicate instead (bad key, model not available, rate limit, overloaded, inputs too large)."""


class Uncertain(RuntimeError):
    """The request may have reached the provider and been billed (a timeout after sending). Never falls back,
    so nothing is paid for twice."""


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True)


async def request(c: httpx.AsyncClient, method: str, url: str, *, attempts: int = 6, who: str = "Replicate",
                  **kw) -> httpx.Response:
    """A request that is safe to repeat, retried on network errors and on 429 and 5xx answers."""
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
    raise NetworkDown(f"{who} unreachable after {attempts} attempts: {last}")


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
        return [v for v in output.values() if isinstance(v, str) and v.startswith(("http", "data:", "local:"))]
    return []


def local_ref(rel: str) -> str:
    return "local:" + rel


def local_path(ref: str) -> Path:
    """The file behind a local: reference, which must stay inside the direct folder."""
    p = (DIRECT_DIR / ref.removeprefix("local:")).resolve()
    if not p.is_relative_to(DIRECT_DIR.resolve()):
        raise Permanent(f"Not a local output: {ref[:120]}")
    return p


def _inline(path: Path, full_size: bool, background: str | None, min_side: int = 0, max_mp: float = 0.0) -> tuple[str, dict]:
    """A JPEG data URL under 1 MB (Replicate's recommended limit for data URLs)."""
    from PIL import Image as PILImage
    from ..images import flatten, input_image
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


class Adapter:
    """One provider's API. Children set `name` and implement create, get and store_input; everything else is
    shared. Inputs always arrive in the model's Replicate vocabulary (the names in models.toml), so models are
    described once and each direct adapter translates for its own API."""

    name = ""
    id_prefix = ""  # prediction ids this adapter makes start with it ("" for Replicate's own ids)

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"

    # -- routing (direct adapters override)
    def configured(self) -> bool:
        return True

    def missing(self) -> str:
        """Why the adapter is not configured, for the route note."""
        return ""

    def entry(self, m) -> dict:
        """The model's direct.<name> table in models.toml ({} for a model this adapter does not serve)."""
        return (getattr(m, "direct", None) or {}).get(self.name) or {}

    def unsupported(self, m, run_input: dict) -> str | None:
        """Why this run cannot go through this adapter (an input it cannot translate), or None."""
        return None

    async def ready(self, c: httpx.AsyncClient, m) -> str | None:
        """A cheap check that the provider will take requests for this model (key valid, model available)."""
        return None

    # -- inputs
    async def store_input(self, c: httpx.AsyncClient, data: bytes, filename: str, ctype: str, digest: str) -> str:
        raise NotImplementedError

    async def upload(self, c: httpx.AsyncClient, path: Path, full_size: bool, inline: bool = False,
                     background: str | None = "#FFFFFF", min_side: int = 0, max_mp: float = 0.0,
                     exact: bool = False, max_bytes: int = 0) -> dict:
        """Prepare an input image (the same preparation for every provider) and hand it to the provider."""
        if inline:
            url, info = await asyncio.to_thread(_inline, path, full_size, background, min_side, max_mp)
            return {"url": url, **info}
        data, filename, ctype, size = await asyncio.to_thread(prepare_input, path, full_size, background, min_side,
                                                              max_mp, exact, max_bytes)
        digest = store.sha256_bytes(data)
        url = await self.store_input(c, data, filename, ctype, digest)
        return {"url": url, "sent_sha256": digest, "sent_size": list(size), "sent_format": ctype}

    # -- predictions
    async def create(self, c: httpx.AsyncClient, m, model_input: dict, fallback: bool = True) -> dict:
        """Start one prediction. fallback=False: a direct adapter never hands this run to Replicate (it uses
        inputs only the direct route has)."""
        raise NotImplementedError

    async def get(self, c: httpx.AsyncClient, prediction_id: str, attempts: int = 6) -> dict | None:
        raise NotImplementedError

    # -- outputs
    def auth_for(self, url: str) -> dict:
        return {}

    async def fetch_output(self, c: httpx.AsyncClient, url: str) -> bytes:
        if url.startswith("data:"):
            try:
                return base64.b64decode(url.split(",", 1)[1])
            except Exception as e:
                raise Permanent(f"Unreadable data URL output ({e})") from e
        if url.startswith("local:"):
            p = local_path(url)
            if not p.exists():
                raise Permanent(f"The output file {p.name} is missing.")
            return await asyncio.to_thread(p.read_bytes)
        if not url.startswith(("http://", "https://")):
            raise Permanent(f"Output is not a URL: {url[:120]}")
        r = await request(c, "GET", url, headers=self.auth_for(url), timeout=180)
        if r.status_code in (404, 410):
            raise Permanent(f"Download refused ({r.status_code}); the output has expired.")
        if 400 <= r.status_code < 500:  # 401/403 and the like may pass (token change, a host hiccup): retry next pass
            raise NetworkDown(f"Download refused ({r.status_code}); will retry.")
        if r.status_code >= 400:
            raise NetworkDown(f"Download failed ({r.status_code}).")
        return r.content


# ---------------------------------------------------------------- providers that answer in one call

TASKS: dict[str, asyncio.Task] = {}
LOST_AFTER = 300  # seconds past the call timeout after which an unfinished call with no live owner is lost


class SyncAdapter(Adapter):
    """For APIs with no job id to poll: the request is held open until the image comes back (Gemini's
    generateContent). Each call becomes a local prediction, recorded on disk before anything is sent, so the job
    code follows it exactly like a Replicate prediction. When the provider refuses before doing any work, the
    same run is handed to Replicate and the local prediction follows that one instead."""

    call_timeout = 360.0

    async def call(self, c: httpx.AsyncClient, m, model_input: dict) -> tuple[list[tuple[bytes, str]], dict]:
        """Run one request: ([(image bytes, mime type)], metrics). Raises Refused, Uncertain or another error."""
        raise NotImplementedError

    # records
    def _record_path(self, pid: str) -> Path:
        return DIRECT_DIR / "predictions" / f"{pid}.json"

    def _load(self, pid: str) -> dict | None:
        return store.load_json(self._record_path(pid), None)

    def _update(self, pid: str, **fields) -> dict:
        with store.locked(f"direct-{pid}"):
            rec = self._load(pid) or {}
            rec.update(fields, updated_at=store.now().isoformat())
            store.atomic_write(self._record_path(pid), json.dumps(rec, indent=2, default=str))
            return rec

    async def store_input(self, c, data: bytes, filename: str, ctype: str, digest: str) -> str:
        ext = ".png" if ctype == "image/png" else ".jpg"
        rel = f"inputs/{digest}{ext}"
        p = DIRECT_DIR / rel
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(store.atomic_write, p, data)
        return local_ref(rel)

    async def create(self, c, m, model_input: dict, fallback: bool = True) -> dict:
        pid = f"{self.id_prefix}{secrets.token_hex(8)}"
        shown = {k: v for k, v in model_input.items() if not str(k).endswith("api_key")}
        rec = await asyncio.to_thread(self._update, pid, id=pid, status="starting", model=m.slug,
                                      provider=self.name, provider_model=self.entry(m).get("model"),
                                      created_at=store.now().isoformat(), owner=os.getpid(), input=shown)
        task = asyncio.get_running_loop().create_task(self._work(pid, m, model_input, fallback))
        TASKS[pid] = task
        task.add_done_callback(lambda t: TASKS.pop(pid, None))
        return self._as_prediction(rec)

    async def _work(self, pid: str, m, model_input: dict, fallback: bool = True) -> None:
        from . import REPLICATE  # the primary, imported here because it imports this module
        await asyncio.to_thread(self._update, pid, status="processing")
        started = time.monotonic()
        try:
            async with client() as c:
                images, metrics = await self.call(c, m, model_input)
            refs = []
            for n, (data, mime) in enumerate(images, 1):
                rel = f"outputs/{pid}_{n}{'.jpg' if 'jpeg' in mime else '.svg' if 'svg' in mime else '.png'}"
                p = DIRECT_DIR / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(store.atomic_write, p, data)
                refs.append(local_ref(rel))
            await asyncio.to_thread(self._update, pid, status="succeeded", output=refs,
                                    completed_at=store.now().isoformat(),
                                    metrics={"predict_time": round(time.monotonic() - started, 1), **metrics})
        except Refused as e:
            if not fallback:
                await asyncio.to_thread(self._update, pid, status="failed", completed_at=store.now().isoformat(),
                                        error=f"{self.name} refused it ({e}); it uses inputs only the direct route "
                                              "has, so it was not sent to Replicate. Nothing was billed.")
                return
            log.warning("%s refused %s (%s); running it on Replicate", self.name, pid, e)
            try:
                async with client() as c:
                    run = await self._for_replicate(c, m, model_input)
                    pred = await REPLICATE.create(c, m, run)
            except Exception as e2:
                await asyncio.to_thread(self._update, pid, status="failed",
                                        error=f"{self.name} refused it ({e}), and Replicate could not take it "
                                              f"either: {e2}"[:800])
                return
            await asyncio.to_thread(self._update, pid, status="delegated", delegate="replicate",
                                    delegate_id=pred["id"], fallback=f"{self.name} refused it: {e}"[:500])
        except Exception as e:  # Uncertain or an unreadable answer: no fallback, so nothing is paid for twice
            await asyncio.to_thread(self._update, pid, status="failed", error=str(e)[:800],
                                    completed_at=store.now().isoformat())

    async def _for_replicate(self, c, m, model_input: dict) -> dict:
        """The same run, with the inputs stored here uploaded to Replicate instead."""
        from . import REPLICATE

        async def move(ref):
            if not (isinstance(ref, str) and ref.startswith("local:")):
                return ref
            p = local_path(ref)
            data = await asyncio.to_thread(p.read_bytes)
            ctype = "image/png" if p.suffix == ".png" else "image/jpeg"
            return await REPLICATE.store_input(c, data, p.name, ctype, p.stem)

        run = dict(model_input)
        field = m.images_field
        if field and field in run:
            run[field] = [await move(r) for r in run[field]] if isinstance(run[field], list) else await move(run[field])
        return run

    def _alive(self, rec: dict) -> bool:
        if rec.get("owner") == os.getpid():
            return rec["id"] in TASKS
        age = (store.now() - store.parse_time(rec.get("created_at"))).total_seconds()
        if age > self.call_timeout + LOST_AFTER:
            return False
        try:
            os.kill(int(rec.get("owner") or 0), 0)
            return True
        except (OSError, ValueError):
            return False

    def _as_prediction(self, rec: dict) -> dict:
        return {"id": rec["id"], "status": rec.get("status"), "model": rec.get("model"), "output": rec.get("output"),
                "error": rec.get("error"), "created_at": rec.get("created_at"),
                "completed_at": rec.get("completed_at"), "metrics": rec.get("metrics"),
                "provider": rec.get("provider"), "provider_model": rec.get("provider_model"), "version": None}

    async def get(self, c, prediction_id: str, attempts: int = 6) -> dict | None:
        from . import REPLICATE
        rec = await asyncio.to_thread(self._load, prediction_id)
        if rec is None:
            return None
        if rec.get("status") == "delegated":
            pred = await REPLICATE.get(c, rec["delegate_id"], attempts)
            if pred is None:
                return None
            return {**pred, "id": prediction_id, "provider": "replicate", "replicate_id": rec["delegate_id"],
                    "fallback": rec.get("fallback")}
        if rec.get("status") in ("starting", "processing") and not self._alive(rec):
            rec = await asyncio.to_thread(
                self._update, prediction_id, status="failed",
                error=f"the server stopped while {self.name} was making this image; {self.name} may still have "
                      "billed it. Nothing was saved, so run it again.")
        return self._as_prediction(rec)


def prune(days: float = 3) -> None:
    """Remove direct inputs, outputs and records older than a few days (outputs are saved into projects as
    soon as they arrive, so these copies are only needed while a job runs)."""
    cutoff = time.time() - days * 86400
    for sub in ("inputs", "outputs", "predictions"):
        folder = DIRECT_DIR / sub
        if not folder.exists():
            continue
        for p in folder.iterdir():
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
