"""Direct adapters against a fake Gemini API, with Replicate (the fake from smoke_test) as the fallback.
Spends nothing.

    uv run python tests/direct_test.py
"""

import asyncio
import base64
import io
import json
import shutil
import sys
import threading
import time
from pathlib import Path

import uvicorn
from PIL import Image as PILImage
from starlette.requests import Request
from starlette.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import smoke_test as fake  # noqa: E402  the fake Replicate server and the test helpers
from smoke_test import S, check, err, text  # noqa: E402

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

G = {"bodies": [], "keys": [], "model_checks": []}
GBASE = f"http://127.0.0.1:{fake.PORT}/gemini/v1beta"


def rgba_png(w, h):
    im = PILImage.new("RGBA", (w, h), (0, 0, 0, 0))
    im.paste((247, 166, 198, 255), (w // 4, h // 4, 3 * w // 4, 3 * h // 4))
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


async def gemini_model(req: Request):
    G["model_checks"].append(req.path_params["model"])
    if req.headers.get("x-goog-api-key") == "bad":
        return JSONResponse({"error": {"code": 403, "message": "API key not valid"}}, 403)
    return JSONResponse({"name": f"models/{req.path_params['model']}"})


async def gemini_generate(req: Request):
    model = req.path_params["call"].removesuffix(":generateContent")
    body = await req.json()
    G["bodies"].append({"model": model, "body": body})
    G["keys"].append(req.headers.get("x-goog-api-key"))
    prompt = " ".join(p.get("text", "") for p in body["contents"][0]["parts"])
    if "OVERLOADED" in prompt:
        return JSONResponse({"error": {"code": 503, "message": "The model is overloaded."}}, 503)
    if "HANGUP" in prompt:
        await asyncio.sleep(4)  # longer than GEMINI_TIMEOUT: the request was sent, the answer is lost
    if "BLOCKED" in prompt:
        return JSONResponse({"promptFeedback": {"blockReason": "SAFETY"}, "candidates": []})
    size = {"1K": 1024, "2K": 2048, "4K": 4096}[body["generationConfig"].get("imageConfig", {}).get("imageSize", "1K")]
    transparent = body["generationConfig"].get("imageConfig", {}).get("background") == "TRANSPARENT"
    data = rgba_png(size, size) if transparent else fake.png_bytes(size, size)
    task = body["generationConfig"].get("imageConfig", {}).get("task")
    if task == "SVG_LAYERING":  # an editable SVG as text, then the PNG preview
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
               '<g id="background"><rect width="64" height="64" fill="#fff"/></g>'
               '<g id="dots-red"><circle cx="10" cy="10" r="3" fill="red"/></g>'
               '<g id="dots-green"><circle cx="30" cy="30" r="3" fill="green"/></g>'
               '<g id="candy-canes"><path d="M40 50 L40 20" stroke="red" stroke-width="4"/></g>'
               '<g id="title"><text x="5" y="60">Joy</text></g></svg>')
        extra = [{"text": svg}]
    elif "Decompose the layers" in prompt:  # a background then transparent layers
        extra = [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(rgba_png(size, size)).decode()}}
                 for _ in range(2)]
    else:
        extra = []
    thought = {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(fake.png_bytes(8, 8)).decode()},
               "thought": True}
    return JSONResponse({"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "Here it is."}, thought,
        {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(data).decode()}}, *extra]}}],
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 1120, "totalTokenCount": 1132}})


fake.app.add_route("/gemini/v1beta/models/{model}", gemini_model)
fake.app.add_route("/gemini/v1beta/models/{call}", gemini_generate, methods=["POST"])
# the live Nano Banana 2.1 schema has search inputs, which the direct route does not translate yet
fake.SCHEMAS["google/nano-banana-2.1"]["google_search"] = {"type": "boolean"}


def env(home: Path, key: str = "g_test") -> dict:
    return {**fake.env(home), "GEMINI_API_KEY": key, "GEMINI_API_BASE": GBASE, "GEMINI_TIMEOUT": "2"}


async def session(home, fn, key="g_test"):
    params = StdioServerParameters(command=sys.executable, args=["-m", "studio.server"], cwd=str(fake.CODE),
                                   env=env(home, key))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


def record(out) -> dict:
    return json.loads(Path(out["file"]).with_suffix(".json").read_text())


async def main():
    threading.Thread(target=lambda: uvicorn.run(fake.app, host="127.0.0.1", port=fake.PORT, log_level="warning"),
                     daemon=True).start()
    time.sleep(1)
    home = fake.make_home()

    async def direct(s):
        info = text(await s.call_tool("studio_info", {}))
        g = info["direct_routes"]["google"]
        check(g["state"] == "on" and {"nano-banana-3", "nano-banana-2.1", "nano-banana-pro"} <= set(g["models"]),
              f"studio_info lists the Google route as on, with the Nano Banana models ({g})")
        listed = {m["model"]: m for m in text(await s.call_tool("list_models", {}))}
        check(listed["nano-banana-3"]["direct_routes"]["google"]["state"] == "on"
              and listed["sunburst"].get("direct_routes") is None, "list_models shows which models have a direct route")

        # 1. a run that can go direct goes direct, and nothing reaches Replicate
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "A sticker of a pink square.", "model": "nano-banana-3",
                                             "transparent": True})
        r = text(res) if not res.isError else {}
        gb = G["bodies"][-1] if G["bodies"] else {}
        cfg = (gb.get("body") or {}).get("generationConfig", {})
        check(not res.isError and r.get("status") == "saved" and len(S["bodies"]) == before,
              f"nano-banana-3 runs on Google and Replicate creates nothing ({err(res)[:300]})")
        check(gb.get("model") == "gemini-nano-banana-3" and cfg.get("imageConfig") == {"aspectRatio": "1:1",
              "imageSize": "1K", "background": "TRANSPARENT"} and cfg.get("thinkingConfig") == {"thinkingLevel": "HIGH"}
              and G["keys"][-1] == "g_test",
              f"the run is translated: model id, size, transparency, Replicate's default thinking level ({cfg})")
        out = r["outputs"][0]
        rec = record(out)
        im = PILImage.open(out["file"])
        check(im.size == (1024, 1024) and im.getchannel("A").getextrema()[0] == 0,
              "the saved image is Google's answer (the thought image is skipped), alpha kept")
        check(rec["route"]["provider"] == "google" and rec["route"]["provider_model"] == "gemini-nano-banana-3"
              and rec["prediction"]["provider"] == "google" and rec["prediction"]["id"].startswith("google-")
              and rec["prediction"]["metrics"]["candidatesTokenCount"] == 1120,
              f"the record names the route, the provider's model and its token counts ({rec['route']})")
        check(r.get("route") == "google", f"the job result says it ran on Google ({r.get('route')})")

        # 2. an edit sends the source inline
        res = await s.call_tool("edit", {"source": out["id"], "instructions": "Make it blue.", "resolution": "2k"})
        parts = G["bodies"][-1]["body"]["contents"][0]["parts"]
        check(not res.isError and text(res)["status"] == "saved" and "inlineData" in parts[0]
              and parts[-1]["text"] and G["bodies"][-1]["body"]["generationConfig"]["imageConfig"]["imageSize"] == "2K",
              f"an edit sends the source image inline, then the prompt ({err(res)[:200]})")

        # 3. Google refuses before doing any work: the same run goes to Replicate
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "OVERLOADED pink square.", "model": "nano-banana-3"})
        r = text(res) if not res.isError else {}
        if r.get("status") not in ("saved",):
            res, r = await fake.collect(s, r.get("job_id"))
        check(r.get("status") == "saved" and len(S["bodies"]) == before + 1
              and S["bodies"][-1]["slug"] == "google/nano-banana-3"
              and S["bodies"][-1]["input"].get("thinking_level") is None,
              f"a 503 from Google falls back to Replicate, with the run as Replicate takes it ({r})")
        rec = record(r["outputs"][0])
        check("fell back" in (r.get("route") or "") and "503" in r["route"]
              and rec["prediction"]["provider"] == "replicate" and rec["prediction"].get("replicate_id")
              and "503" in rec["prediction"].get("fallback", ""),
              f"the job and the record say it fell back and why ({r.get('route')})")

        # 4. an input the direct route cannot translate: Replicate, with a note
        before_g = len(G["bodies"])
        res = await s.call_tool("generate", {"request": "A map of Kyoto.", "model": "nano-banana-2.1",
                                             "extra": {"google_search": True}})
        r = text(res) if not res.isError else {}
        check(not res.isError and len(G["bodies"]) == before_g and S["bodies"][-1]["slug"] == "google/nano-banana-2.1"
              and "google_search" in (r.get("route") or ""),
              f"google_search goes to Replicate, and the result says why ({r.get('route')})")

        # 5. lost after sending: no fallback, so nothing is paid for twice
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "HANGUP pink square.", "model": "nano-banana-3"})
        r = text(res) if not res.isError else {}
        if r.get("status") not in ("failed",):
            res, r = await fake.collect(s, r.get("job_id"), want=("failed",))
        check(r.get("status") == "failed" and len(S["bodies"]) == before and "may have billed" in json.dumps(r),
              f"a lost answer fails without a Replicate run, and says Google may have billed it ({r.get('problems')})")

        # 6. Google answers with no image: a failure, not a fallback (Replicate runs the same model)
        res = await s.call_tool("generate", {"request": "BLOCKED square.", "model": "nano-banana-3"})
        r = text(res) if not res.isError else {}
        if r.get("status") not in ("failed",):
            res, r = await fake.collect(s, r.get("job_id"), want=("failed",))
        check(r.get("status") == "failed" and "SAFETY" in json.dumps(r) and len(S["bodies"]) == before,
              f"a blocked prompt fails with Google's reason ({r.get('problems')})")

        # 7. features: a layered SVG, saved beside its PNG preview
        res = await s.call_tool("generate", {"request": "A holiday pattern.", "model": "nano-banana-3", "output": "svg"})
        r = text(res) if not res.isError else {}
        cfg = G["bodies"][-1]["body"]["generationConfig"]["imageConfig"]
        out = (r.get("outputs") or [{}])[0]
        rec = record(out) if out.get("file") else {}
        check(not res.isError and cfg.get("task") == "SVG_LAYERING" and rec.get("svg", "").endswith(".svg")
              and Path(rec["svg"]).read_text().startswith("<svg") and out.get("svg"),
              f"output='svg' asks Google for SVG_LAYERING and saves the SVG beside the PNG ({err(res)[:300]})")
        svg_id = out.get("id")

        # 8. svg_layers lists the layers, then takes out a group by its prefix
        listed = text(await s.call_tool("svg_layers", {"source": svg_id}))
        names = [x["name"] for x in listed["layers"]]
        check([x["n"] for x in listed["layers"]] == [1, 2, 3, 4, 5] and names == ["background", "dots-red", "dots-green", "candy-canes", "title"]
              and any(x.get("text") == ["Joy"] for x in listed["layers"]),
              f"svg_layers lists the named layers and their text ({listed['layers']})")
        res = await s.call_tool("svg_layers", {"source": svg_id, "remove": ["dots"], "label": "no dots"})
        r = text(res) if not res.isError else {}
        left = Path(r.get("svg", "/nonexistent")).read_text() if r.get("svg") else ""
        check(not res.isError and sorted(r["removed"]) == ["dots-green", "dots-red"] and "circle" not in left
              and "candy-canes" in left and Path(r["png"]).is_file() and r["id"].split("_")[2] == "svg",
              f"remove=['dots'] takes out every dots layer and keeps the rest, as a new svg output ({err(res)[:300]})")
        again = text(await s.call_tool("svg_layers", {"source": r["id"]}))
        check([x["name"] for x in again["layers"]] == ["background", "candy-canes", "title"],
              "the copy can be listed and cut again")

        # 9. layers: a background and transparent layers, one output each
        res = await s.call_tool("generate", {"request": "A sticker sheet.", "model": "nano-banana-3",
                                             "output": "layers"})
        r = text(res) if not res.isError else {}
        outs = r.get("outputs") or []
        recs = [record(o) for o in outs]
        check(not res.isError and len(outs) == 3 and [x.get("layer", {}).get("n") for x in recs] == [1, 2, 3]
              and recs[0]["layer"].get("background") and not recs[1]["layer"].get("background"),
              f"output='layers' saves each layer as its own output, the background first ({err(res)[:300]})")

        # 10. a mask edit: the base, then the mask, each marked
        mask = home / "mask.png"
        mi = PILImage.new("L", (64, 64), 0)
        mi.paste(255, (16, 16, 48, 48))
        mi.save(mask)
        res = await s.call_tool("edit", {"source": svg_id, "instructions": "Replace the dot with a star.",
                                         "mask": str(mask)})
        parts = G["bodies"][-1]["body"]["contents"][0]["parts"]
        kinds = [p.get("imageMetadata", {}).get("referenceType") for p in parts if "inlineData" in p]
        mp = next((p for p in parts if p.get("imageMetadata", {}).get("referenceType") == "MASK"), None)
        sent = PILImage.open(io.BytesIO(base64.b64decode(mp["inlineData"]["data"]))) if mp else None
        check(not res.isError and kinds[:2] == ["BASE_IMAGE", "MASK"] and sent is not None
              and set(sent.convert("L").getdata()) <= {0, 255},
              f"a mask edit sends the source as BASE_IMAGE and a pure black and white mask as MASK ({err(res)[:300]})")

        # 11. a feature run never falls back: Replicate has no such feature
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "OVERLOADED pattern.", "model": "nano-banana-3",
                                             "output": "svg"})
        r = text(res) if not res.isError else {}
        if not res.isError and r.get("status") not in ("failed",):
            res, r = await fake.collect(s, r.get("job_id"), want=("failed",))
        check(len(S["bodies"]) == before and (res.isError or r.get("status") == "failed"),
              f"a refused feature run fails instead of going to Replicate ({err(res)[:200] or r.get('problems')})")

        # 12. a model without the feature is refused before anything is sent
        before, before_g = len(S["bodies"]), len(G["bodies"])
        res = await s.call_tool("generate", {"request": "A pattern.", "model": "nano-banana-pro", "output": "svg"})
        check(res.isError and "nano-banana-3" in err(res) and len(S["bodies"]) == before
              and len(G["bodies"]) == before_g,
              f"a model with no svg route is refused and the error names one that has it ({err(res)[:200]})")

        # 13. models without a direct route are untouched
        before_g = len(G["bodies"])
        res = await s.call_tool("generate", {"request": "A diagram.", "model": "sunburst"})
        check(not res.isError and len(G["bodies"]) == before_g and S["bodies"][-1]["slug"].startswith("openai/"),
              "sunburst still runs on Replicate")
    await session(home, direct)

    async def bad_key(s):
        before_g = len(G["bodies"])
        res = await s.call_tool("generate", {"request": "A pink square.", "model": "nano-banana-3"})
        r = text(res) if not res.isError else {}
        check(not res.isError and len(G["bodies"]) == before_g and S["bodies"][-1]["slug"] == "google/nano-banana-3"
              and "403" in (r.get("route") or ""),
              f"a key Google rejects sends the run to Replicate before anything is uploaded ({r.get('route')})")
    await session(home, bad_key, key="bad")

    async def no_key(s):
        info = text(await s.call_tool("studio_info", {}))
        res = await s.call_tool("generate", {"request": "A pink square.", "model": "nano-banana-3"})
        r = text(res) if not res.isError else {}
        check("GEMINI_API_KEY" in info["direct_routes"]["google"]["state"]
              and S["bodies"][-1]["slug"] == "google/nano-banana-3" and "GEMINI_API_KEY" in (r.get("route") or ""),
              f"without a key everything runs on Replicate, and studio_info says why ({r.get('route')})")
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "A pattern.", "model": "nano-banana-3", "output": "svg"})
        check(res.isError and "GEMINI_API_KEY" in err(res) and "Nothing was sent" in err(res)
              and len(S["bodies"]) == before,
              f"a feature with no key is refused, says why, and sends nothing ({err(res)[:200]})")
    await session(home, no_key, key="")

    shutil.rmtree(home)
    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
