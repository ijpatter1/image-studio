"""Google's Gemini API, direct, for the Nano Banana models.

Runs reach this adapter in the Replicate vocabulary of the model's models.toml entry (prompt, image_input,
aspect_ratio, resolution, thinking_level, transparent_background, output_format) and are translated into one
generateContent request. Anything it cannot translate goes to Replicate instead."""

from __future__ import annotations

import asyncio
import base64
import time

import httpx

from ..config import setting
from .base import Refused, SyncAdapter, Uncertain, local_path

KEY_SETTING = "GEMINI_API_KEY"
API = setting("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta")
INLINE_BUDGET = 18_000_000  # bytes of base64 images per request; larger runs go to Replicate (which takes URLs)
READY_SECONDS = 600         # how long a successful key-and-model check is trusted
RETRIES = 2                 # extra tries on 429 and 503 before handing the run to Replicate
RETRY_STATUS = {429, 503}

# Replicate input -> what it becomes here. Anything else in a run sends that run to Replicate.
HANDLED = {"prompt", "image_input", "aspect_ratio", "resolution", "thinking_level", "transparent_background",
           "output_format", "allow_fallback_model", "task", "_output", "_mask"}
# Layer decomposition has no parameter on Google's side: it is asked for in the prompt (Google's NB3 guide).
LAYERS_PROMPT = ("\n\nDecompose the layers in this image. Return a clean background layer first, with every "
                 "foreground element removed and what was behind it filled in. Then return one full-canvas "
                 "transparent PNG layer for each group of similar elements, each element kept at its exact pixel "
                 "position.")


def key() -> str:
    return setting(KEY_SETTING)


class GoogleAdapter(SyncAdapter):
    name = "google"
    id_prefix = "google-"
    call_timeout = float(setting("GEMINI_TIMEOUT", "360"))  # layered SVG needs at least 300 s, per Google

    def __init__(self) -> None:
        self._ready: dict[str, float] = {}

    def configured(self) -> bool:
        return bool(key())

    def missing(self) -> str:
        return f"no {KEY_SETTING} is set"

    def unsupported(self, m, run_input: dict) -> str | None:
        extra = sorted(k for k in run_input if k not in HANDLED and k != m.images_field)
        if extra:
            return f"the direct route does not take {', '.join(extra)} yet"
        return None

    async def ready(self, c: httpx.AsyncClient, m) -> str | None:
        model = self.entry(m).get("model")
        if not model:
            return "its models.toml entry names no Google model"
        if time.monotonic() - self._ready.get(model, -1e9) < READY_SECONDS:
            return None
        try:
            r = await c.get(f"{API}/models/{model}", headers={"x-goog-api-key": key()}, timeout=20)
        except httpx.TransportError as e:
            return f"Google could not be reached ({type(e).__name__})"
        if r.status_code == 200:
            self._ready[model] = time.monotonic()
            return None
        return f"Google answered {r.status_code} for {model}: {_message(r)}"

    def body(self, m, run: dict, images: list[tuple]) -> dict:
        """The generateContent request for one run (images as (mime type, bytes) or (mime type, bytes, reference
        type): BASE_IMAGE and MASK mark a binary-mask edit)."""
        entry = self.entry(m)
        run = {**(entry.get("defaults") or {}), **run}
        parts = []
        for mime, data, *kind in images:
            part: dict = {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}
            if kind and kind[0]:
                part["imageMetadata"] = {"referenceType": kind[0]}
            parts.append(part)
        output = run.get("_output") or "image"
        parts.append({"text": run.get("prompt", "") + (LAYERS_PROMPT if output == "layers" else "")})
        image_config: dict = {}
        if run.get("aspect_ratio") and run["aspect_ratio"] != "match_input_image":
            image_config["aspectRatio"] = run["aspect_ratio"]
        if run.get("resolution"):
            image_config["imageSize"] = str(run["resolution"]).upper()
        if run.get("transparent_background"):
            image_config["background"] = "TRANSPARENT"
        if output == "svg":
            run = {**run, "task": "svg_layering"}
        if run.get("task"):  # svg_layering (an editable SVG plus a PNG preview) or upscale
            image_config["task"] = str(run["task"]).upper()
        config: dict = {"responseModalities": ["TEXT", "IMAGE"]}
        if image_config:
            config["imageConfig"] = image_config
        if run.get("thinking_level"):
            config["thinkingConfig"] = {"thinkingLevel": str(run["thinking_level"]).upper()}
        return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}

    async def call(self, c: httpx.AsyncClient, m, run: dict) -> tuple[list[tuple[bytes, str]], dict]:
        refs = run.get(m.images_field) or []
        refs = refs if isinstance(refs, list) else [refs]
        async def read(ref, kind=None):
            p = local_path(ref)
            return ("image/png" if p.suffix == ".png" else "image/jpeg", await asyncio.to_thread(p.read_bytes), kind)

        images = [await read(ref) for ref in refs]
        if run.get("_mask"):  # the source (first image) is the base; the mask follows it; other references after
            images = [(*images[0][:2], "BASE_IMAGE"), await read(run["_mask"], "MASK"), *images[1:]]
        if sum(len(d) for _, d, _ in images) * 4 / 3 > INLINE_BUDGET:
            raise Refused("the input images are too large to send inline")
        body = self.body(m, run, images)
        url = f"{API}/models/{self.entry(m)['model']}:generateContent"
        for attempt in range(RETRIES + 1):
            try:
                r = await c.post(url, headers={"x-goog-api-key": key(), "Content-Type": "application/json"},
                                 json=body, timeout=httpx.Timeout(self.call_timeout, connect=20))
            except httpx.ConnectError as e:  # never reached Google
                raise Refused(f"Google could not be reached ({e})") from e
            except httpx.TransportError as e:  # sent, then lost: Google may have made and billed the image
                raise Uncertain(f"the connection to Google was lost after the request was sent ({type(e).__name__}); "
                                "Google may have billed it. Run it again if you want it.") from e
            if r.status_code in RETRY_STATUS and attempt < RETRIES:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            break
        if r.status_code >= 400:  # Google bills only what it generates
            raise Refused(f"{r.status_code}: {_message(r)}")
        return _images(r.json())


def _message(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error", {}).get("message") or r.text)[:300]
    except Exception:
        return r.text[:300]


def _images(body: dict) -> tuple[list[tuple[bytes, str]], dict]:
    """The images of a generateContent answer (thought images skipped), or an error saying why there are none."""
    images, texts, reasons = [], [], []
    for cand in body.get("candidates") or []:
        if cand.get("finishReason"):
            reasons.append(cand["finishReason"])
        for part in (cand.get("content") or {}).get("parts") or []:
            if part.get("thought"):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                images.append((base64.b64decode(inline["data"]), inline.get("mimeType") or inline.get("mime_type")
                               or "image/png"))
            elif part.get("text", "").lstrip().startswith(("<svg", "<?xml")):  # an SVG sent as text
                images.append((part["text"].encode("utf-8"), "image/svg+xml"))
            elif part.get("text"):
                texts.append(part["text"])
    usage = body.get("usageMetadata") or {}
    metrics = {k: usage[k] for k in ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount",
                                     "totalTokenCount") if k in usage}
    if not images:
        blocked = (body.get("promptFeedback") or {}).get("blockReason")
        why = blocked or ", ".join(reasons) or "no reason given"
        said = f" The model said: {' '.join(texts)[:300]}" if texts else ""
        raise RuntimeError(f"Google returned no image ({why}).{said}")
    return images, metrics
