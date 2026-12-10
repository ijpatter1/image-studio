"""End-to-end test against a fake Replicate that mimics several models' schemas. Spends nothing.

    uv run python tests/smoke_test.py
"""

import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import uvicorn
from PIL import Image as PILImage
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CODE = Path(__file__).resolve().parent.parent
PORT = 9533
BASE = f"http://127.0.0.1:{PORT}/v1"
S = {"uploads": [], "bodies": [], "preds": {}, "polls": {}, "fail_polls": 0, "other_host_auth": None}


def png_bytes(w, h, color=(180, 120, 90)):
    b = io.BytesIO()
    PILImage.new("RGB", (w, h), color).save(b, "PNG")
    return b.getvalue()


SCHEMAS = {
    "openai/gpt-image-2.5-sunburst": {
        "prompt": {"type": "string", "maxLength": 32000}, "input_images": {"type": "array"},
        "aspect_ratio": {"enum": ["1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "auto", "1024x1024",
                                  "1536x1024", "1024x1536", "1536x1152", "1152x1536", "2048x2048", "2048x1152",
                                  "1152x2048", "3840x2160", "2160x3840"]},
        "quality": {"enum": ["low", "medium", "high", "xhigh", "max", "auto"], "nullable": True},
        "number_of_images": {"type": "integer", "minimum": 1, "maximum": 10},
        "output_format": {"enum": ["webp", "png", "jpeg"]},
        "openai_api_key": {"type": "string"}, "background": {"enum": ["auto", "transparent", "opaque"]},
    },
    "google/nano-banana-2.1": {
        "prompt": {"type": "string"}, "image_input": {"type": "array", "maxItems": 14},
        "aspect_ratio": {"enum": ["1:1", "3:2", "2:3", "16:9", "9:16", "4:3", "3:4", "match_input_image"]},
        "resolution": {"enum": ["1K", "2K", "4K"]}, "output_format": {"enum": ["jpg", "png"]},
    },
    "google/nano-banana-3": {
        "prompt": {"type": "string"}, "image_input": {"type": "array"},
        "aspect_ratio": {"enum": ["match_input_image", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16",
                                  "16:9", "21:9"]},
        "resolution": {"enum": ["1K", "2K", "4K", "8K"]}, "output_format": {"enum": ["jpg", "png"]},
        "thinking_level": {"enum": ["high", "minimal"]}, "transparent_background": {"type": "boolean"},
    },
    "krea/krea-3": {
        "prompt": {"type": "string"}, "images": {"type": "array", "maxItems": 8},
        "aspect_ratio": {"enum": ["1:1", "16:9", "3:2", "auto"]}, "resolution": {"enum": ["1k", "2k"]},
        "seed": {"type": "integer"},
    },
    "xai/grok-imagine-image-2": {
        "prompt": {"type": "string"}, "image": {"type": "string"},
        "aspect_ratio": {"enum": ["1:1", "16:9", "9:16"]}, "resolution": {"enum": ["1k", "2k"]},
        "quality": {"enum": ["low", "medium"]},
    },
    # deliberately different from models.toml, to prove a mismatch is caught before anything is billed
    "black-forest-labs/flux-3-image": {
        "prompt": {"type": "string"}, "images": {"type": "array"},
        "resolution": {"enum": ["1 MP", "2 MP"]}, "output_format": {"enum": ["png"]},
    },
}
SCHEMAS.update({
    "topazlabs/image-upscale": {
        "image": {"type": "string"}, "upscale_factor": {"enum": ["None", "2x", "4x", "6x"]},
        "enhance_model": {"enum": ["Standard V2", "Low Resolution V2", "CGI", "High Fidelity V2", "Text Refine"]},
        "output_format": {"enum": ["jpg", "png"]}, "face_enhancement": {"type": "boolean"},
        "subject_detection": {"enum": ["None", "All", "Foreground", "Background"]},
    },
    "philz1337x/clarity-pro-upscaler": {
        "image": {"type": "string"}, "scale_factor": {"type": "integer"},
        "creativity": {"type": "number", "minimum": -10, "maximum": 10}, "output_format": {"enum": ["png", "jpg"]},
    },
})
UPSCALERS = {"topazlabs/image-upscale", "philz1337x/clarity-pro-upscaler"}
SINGLE_OUTPUT = {"google/nano-banana-2.1", "google/nano-banana-3", "krea/krea-3", "xai/grok-imagine-image-2"} | UPSCALERS


def auth_ok(req: Request) -> bool:
    return req.headers.get("authorization") == "Bearer r8_test"


async def model_info(req: Request):
    slug = f"{req.path_params['owner']}/{req.path_params['name']}"
    if slug not in SCHEMAS:
        return JSONResponse({"detail": "not found"}, 404)
    props, comps = {}, {}
    for k, v in SCHEMAS[slug].items():
        if "enum" in v:  # put enums behind $ref like Replicate does; nullable ones behind anyOf
            comps[k] = {"type": "string", "enum": v["enum"]}
            ref = {"$ref": f"#/components/schemas/{k}"}
            props[k] = {"anyOf": [ref, {"type": "null"}]} if v.get("nullable") else {"allOf": [ref]}
        else:
            props[k] = v
    comps["Input"] = {"properties": props}
    return JSONResponse({"latest_version": {"id": "v1", "openapi_schema": {"components": {"schemas": comps}}}})


async def files(req: Request):
    if not auth_ok(req):
        return JSONResponse({}, 401)
    form = await req.form()
    data = await form["content"].read()
    im = PILImage.open(io.BytesIO(data))
    S["uploads"].append({"type": form["content"].content_type, "size": im.size, "mode": im.mode,
                         "corner": im.convert("RGBA").getpixel((0, 0))})
    fid = f"f{len(S['uploads'])}"
    S.setdefault("file_sizes", {})[fid] = im.size
    return JSONResponse({"id": fid, "urls": {"get": f"{BASE}/files/{fid}"}, "expires_at": "2099-01-01T00:00:00Z"}, 201)


async def create(req: Request):
    if not auth_ok(req):
        return JSONResponse({}, 401)
    slug = f"{req.path_params['owner']}/{req.path_params['name']}"
    body = await req.json()
    inp = body["input"]
    for k, v in inp.items():  # behave like Replicate: reject unknown inputs and bad enum values
        spec = SCHEMAS[slug].get(k)
        if spec is None or ("enum" in spec and v not in spec["enum"]):
            return JSONResponse({"detail": f"bad input {k}"}, 422)
    if slug == "xai/grok-imagine-image-2" and "image" in inp and not inp["image"].startswith("data:image/"):
        return JSONResponse({"detail": "Invalid image format ''"}, 422)  # like the real model with extensionless URLs
    S["bodies"].append({"slug": slug, "input": inp})
    pid = f"p{len(S['bodies']):03d}abcdefgh"
    n = inp.get("number_of_images", 1)
    size = str(inp.get("aspect_ratio", "1024x1024"))
    if "x" in size and size[0].isdigit():
        w, h = (int(v) for v in size.split("x"))
    else:
        w = h = 2048 if inp.get("resolution") in ("2K", "2k") else 1024
    if slug in UPSCALERS:  # the size the upscaler would return: the uploaded source times its factor
        k = int(str(inp.get("upscale_factor", inp.get("scale_factor", 2))).strip("x"))
        sw, sh = S["file_sizes"][str(inp["image"]).rsplit("/", 1)[-1]]
        w, h = sw * k, sh * k
    prompt = inp.get("prompt", "")
    S["preds"][pid] = {"slug": slug, "n": n, "w": w, "h": h, "slow": "SLOW" in prompt, "subject": "canal" in prompt, "data": "DATAURL" in prompt,
                       "svg": "SVGOUT" in prompt, "dict": "DICTOUT" in prompt, "other": "OTHERHOST" in prompt,
                       "fail": ("PARTIAL" in prompt and inp.get("seed") == 8) or "BADINPUT" in prompt,
                       "aborted": "ABORTED" in prompt, "stuck": "STUCK" in prompt and inp.get("seed") == 7,
                       "stall": "STALLDL" in prompt and inp.get("seed") == 7, "gzip": "BADGZIP" in prompt,
                       "prompt": prompt,
                       "transparent": inp.get("transparent_background") is True or inp.get("background") == "transparent",
                       "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    S["polls"][pid] = 0
    if "LOSTRESPONSE" in prompt:
        await asyncio.sleep(3)  # longer than the server's CREATE_TIMEOUT: the prediction exists, the answer is lost
    if "GATEWAY" in prompt:
        return Response("bad gateway", status_code=502)  # the prediction exists, the proxy says otherwise
    if S["preds"][pid]["stuck"]:
        return JSONResponse({"id": pid, "status": "processing"}, 201)
    if S["preds"][pid]["slow"]:
        return JSONResponse({"id": pid, "status": "processing"}, 201)
    return JSONResponse(done(pid), 201)


def done(pid):
    p = S["preds"][pid]
    if p["aborted"]:
        return {"id": pid, "status": "aborted", "error": None, "created_at": p["created_at"]}
    if p["fail"]:
        error = "ModelError: The input was invalid. (E006)" if "BADINPUT" in p["prompt"] else "NSFW filter"
        return {"id": pid, "status": "failed", "error": error, "created_at": p["created_at"]}
    if p["data"]:
        urls = ["data:image/png;base64," + base64.b64encode(png_bytes(64, 64)).decode()]
    elif p["svg"]:
        urls = ["data:image/svg+xml;base64," + base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode()]
    elif p["other"]:
        urls = [f"http://localhost:{PORT}/open/{pid}.png"]
    elif p["gzip"]:
        urls = [f"http://127.0.0.1:{PORT}/badgzip/{pid}.png"]
    elif p["stall"]:
        urls = [f"http://127.0.0.1:{PORT}/stall/{pid}.png"]
    else:
        urls = [f"http://127.0.0.1:{PORT}/out/{pid}/{i}.png" for i in range(p["n"])]
    out = urls[0] if p["slug"] in SINGLE_OUTPUT else urls
    if p["dict"]:
        out = {"images": urls}
    return {"id": pid, "status": "succeeded", "version": "v1", "output": out, "metrics": {"predict_time": 3.1},
            "created_at": p["created_at"], "model": p["slug"], "input": {"prompt": p["prompt"]}}


async def get_pred(req: Request):
    pid = req.path_params["pid"]
    if pid == "orphan0001":
        return JSONResponse({"id": pid, "status": "succeeded", "model": "openai/gpt-image-2.5-sunburst",
                             "input": {"prompt": "something made on the website"}, "output": []})
    if S["fail_polls"]:
        S["fail_polls"] -= 1
        return Response("bad gateway", status_code=502)
    if pid not in S["preds"]:
        return JSONResponse({"detail": "not found"}, 404)
    S["polls"][pid] += 1
    if S["preds"][pid]["stuck"]:
        return JSONResponse({"id": pid, "status": "processing", "model": S["preds"][pid]["slug"]})
    if S["preds"][pid]["slow"] and S["polls"][pid] < 5:
        return JSONResponse({"id": pid, "status": "processing", "model": S["preds"][pid]["slug"]})
    return JSONResponse(done(pid))


async def list_preds(req: Request):
    results = [{"id": pid, "model": p["slug"], "status": "succeeded", "created_at": p["created_at"],
                "input": {"prompt": p["prompt"]}} for pid, p in S["preds"].items()]
    results.append({"id": "orphan0001", "model": "openai/gpt-image-2.5-sunburst", "status": "succeeded",
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600)),
                    "input": {"prompt": "something made on the website"}})
    return JSONResponse({"results": results})


async def out_file(req: Request):
    if not auth_ok(req):
        return Response(status_code=401)
    p = S["preds"][req.path_params["pid"]]
    if p.get("subject"):  # a figure on a plain background, for the pixel-art tests
        im = PILImage.new("RGB", (p["w"], p["h"]), (255, 255, 255))
        im.paste((247, 166, 198), (p["w"] // 4, p["h"] // 3, 3 * p["w"] // 4, 2 * p["h"] // 3))
        b = io.BytesIO()
        im.save(b, "PNG")
        return Response(b.getvalue(), media_type="image/png")
    if p.get("transparent"):  # a figure on a transparent background
        im = PILImage.new("RGBA", (p["w"], p["h"]), (0, 0, 0, 0))
        im.paste((247, 166, 198, 255), (p["w"] // 4, p["h"] // 4, 3 * p["w"] // 4, 3 * p["w"] // 4))
        b = io.BytesIO()
        im.save(b, "PNG")
        return Response(b.getvalue(), media_type="image/png")
    return Response(png_bytes(p["w"], p["h"]), media_type="image/png")


async def open_file(req: Request):
    S["other_host_auth"] = req.headers.get("authorization")
    return Response(png_bytes(64, 64), media_type="image/png")


async def bad_gzip(req: Request):
    return Response(b"this is not gzip", media_type="image/png", headers={"Content-Encoding": "gzip"})


async def stall_file(req: Request):
    return Response("bad gateway", status_code=502)


async def account(req: Request):
    return JSONResponse({"username": "tester"})


async def latest_release(req: Request):  # stands in for GitHub's latest-release API
    return JSONResponse({"tag_name": "v99.0.0", "body": "Adds a test model.", "html_url": "https://example.test/r"})


app = Starlette(routes=[
    Route("/v1/files", files, methods=["POST"]),
    Route("/v1/models/{owner}/{name}/predictions", create, methods=["POST"]),
    Route("/v1/models/{owner}/{name}", model_info),
    Route("/v1/predictions", list_preds),
    Route("/v1/predictions/{pid}", get_pred),
    Route("/out/{pid}/{name}", out_file),
    Route("/open/{name}", open_file),
    Route("/stall/{name}", stall_file),
    Route("/badgzip/{name}", bad_gzip),
    Route("/v1/account", account),
    Route("/releases/latest", latest_release),
])


def text(res):
    try:
        return json.loads(res.content[0].text)
    except Exception:
        raise AssertionError(f"not JSON (isError={res.isError}): {res.content[0].text[:600]}")


def err(res) -> str:
    return res.content[0].text if res.isError else ""


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        check.failed = True


check.failed = False


def make_home() -> Path:
    home = Path(tempfile.mkdtemp(prefix="studio-home-")).resolve()  # macOS: /var is a link to /private/var
    pics = home / "photos"
    pics.mkdir()
    for name, color, size in [("rex-face.jpg", (150, 90, 60), (3000, 2000)), ("rex-body.jpg", (140, 80, 50), (3000, 2000)),
                              ("rex-pose.jpg", (160, 100, 70), (3000, 3000)), ("blanket.png", (220, 220, 200), (1200, 1200)),
                              ("rug.png", (200, 180, 150), (1000, 1000)), ("style.jpg", (100, 120, 140), (1000, 1000)),
                              ("moodboard.jpg", (90, 90, 90), (800, 800)), ("diagram-sketch.png", (255, 255, 255), (900, 600)),
                              ("kitchen.jpg", (200, 190, 170), (3000, 2000))]:
        PILImage.new("RGB", size, color).save(pics / name)
    (pics / "shoot.NEF").write_bytes(b"not really a raw file")
    import random
    rnd = random.Random(1)
    noise = PILImage.frombytes("RGB", (2400, 2400), bytes(rnd.getrandbits(8) for _ in range(2400 * 2400 * 3)))
    noise.save(pics / "noisy.jpg", quality=95)
    return home


def env(home: Path) -> dict:
    return {**os.environ, "HOME": str(home), "IMAGE_STUDIO_HOME": str(home / ".image-studio"),
            "IMAGE_STUDIO_IGNORE_DOTENV": "1", "REPLICATE_API_TOKEN": "r8_test", "REPLICATE_API_BASE": BASE,
            "RELEASES_URL": BASE.removesuffix("/v1") + "/releases/latest",
            "POLL_SECONDS": "0.3", "RETRY_BASE": "0.1", "KEEP_AWAKE": "0", "CREATE_TIMEOUT": "1"}


def params(home: Path):
    return StdioServerParameters(command=sys.executable, args=["-m", "studio.server"], cwd=str(CODE), env=env(home))


async def session(home, fn):
    async with stdio_client(params(home)) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


async def collect(s, job_id, want=("saved",)):
    res = None
    for _ in range(30):
        res = await s.call_tool("check_job", {"job_id": job_id, "wait_seconds": 10})
        if not res.isError and text(res).get("status") in want:
            return res, text(res)
    return res, text(res)


async def main():
    threading.Thread(target=lambda: uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning"), daemon=True).start()
    time.sleep(1)
    home = make_home()
    pics = home / "photos"
    proj = home / "work" / "spring"
    lib = home / "Pictures/Claude/library"

    async def part1(s):
        tools = sorted(t.name for t in (await s.list_tools()).tools)
        check({"generate", "edit", "check_job", "collect_prediction", "review_packet", "record_review", "inspect_image",
               "compare_images", "list_models", "create_project", "create_subject", "set_subject_info",
               "import_images", "trace"} <= set(tools), f"tools: {len(tools)}")

        g = await s.call_tool("guide", {"name": "setup"})
        gtext = g.content[0].text
        check(not g.isError and "Connect Replicate" in gtext and "releases/latest/download/image-studio.mcpb" in gtext,
              "guide('setup') returns the setup guide")
        check((await s.call_tool("guide", {"name": "bogus"})).isError, "an unknown guide is refused")
        prompts_list = sorted(p.name for p in (await s.list_prompts()).prompts)
        check(prompts_list == ["check", "setup", "workflows"], f"the three guides are prompts ({prompts_list})")
        pr = await s.get_prompt("check")
        check("Checking image-studio" in pr.messages[0].content.text, "a prompt carries its guide")

        info = text(await s.call_tool("studio_info", {}))
        import tomllib
        want = tomllib.loads((CODE / "pyproject.toml").read_text())["project"]["version"]
        check(info["version"] == want and info["replicate"].startswith("ok"),
              f"studio_info reports the version and a working token ({info['version']}, {info['replicate'][:80]})")

        up = info["update"]
        check(up["status"] == "update available" and up["latest"] == "99.0.0" and "test model" in up["whats_new"]
              and "image-studio.mcpb" in up["how_to_update"], f"studio_info says a newer release is out ({up})")

        res = text(await s.call_tool("list_models", {"check": True}))
        status = {m["model"]: m.get("check", "") for m in res}
        check(status["sunburst"] == "ok" and status["nano-banana-2.1"] == "ok" and status["krea-3"] == "ok",
              f"sunburst, nano-banana-2.1 and krea-3 entries match their schemas ({status['sunburst'][:200]})")
        check(status["nano-banana-3"] == "ok", f"nano-banana-3 entry matches its schema ({status['nano-banana-3'][:200]})")
        check(status["flux-3-image"].startswith("problem") and "1 MP" in status["flux-3-image"],
              "a mismatched entry is reported with the allowed values")

        # one-off, no inputs: plain text-to-image
        res = await s.call_tool("generate", {"request": "A clean system diagram with the title \"Image studio\".",
                                             "label": "diagram v1"})
        r = text(res)
        check(not res.isError and r["status"] == "saved", "one-off with no inputs works")
        check(Path(r["outputs"][0]["file"]).parent.parent == home / "Pictures" / "Claude", "one-off saved under ~/Pictures/Claude/<date>/")
        body = S["bodies"][-1]["input"]
        check(body["prompt"].startswith("Request:") and "diagram v1" not in body["prompt"] and "input_images" not in body,
              "plain prompt, label not sent, no image field")
        check(body["output_format"] == "png" and body["aspect_ratio"] == "1024x1024", "sunburst size mapped to 1024x1024")

        # schema mismatch fails before anything is created
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "x", "model": "flux-3-image"})
        check(res.isError and "does not match the live schema" in err(res) and len(S["bodies"]) == before,
              "mismatched model refused before any prediction is created")
        # B9: nullable enum behind anyOf, integer bounds
        res = await s.call_tool("generate", {"request": "x", "extra": {"quality": "ultra"}})
        check(res.isError and "ultra" in err(res) and "allowed" in err(res), "enum behind anyOf is checked")
        res = await s.call_tool("generate", {"request": "x", "extra": {"output_format": "png", "number_of_images": 0}})
        check(res.isError and "below the minimum" in err(res), "integer minimum is checked")
        check(len(S["bodies"]) == before, "nothing created by refused requests")

        # aspects the model lacks snap to the nearest it has, with a note
        r = text(await s.call_tool("generate", {"request": "portrait", "aspect": "4:5"}))
        check(S["bodies"][-1]["input"]["aspect_ratio"] == "1152x1536" and "nearest" in json.dumps(r["warnings"]),
              "4:5 on sunburst snaps to 3:4 with a note")
        res = await s.call_tool("generate", {"request": "banner", "aspect": "16:9"})
        check(res.isError and "resolution='2k'" in err(res), "snapping up to a bigger size needs confirm")
        r = text(await s.call_tool("generate", {"request": "banner", "aspect": "16:9", "confirm": True}))
        check(S["bodies"][-1]["input"]["aspect_ratio"] == "2048x1152" and r["prompt_sent"].startswith("Request:"),
              "with confirm, 16:9 at 1k becomes 16:9 at 2k; the result shows the prompt sent")
        r = text(await s.call_tool("generate", {"request": "grok edit", "model": "grok-imagine-2",
                                                "inputs": [{"id": "photos/noisy.jpg"}]}))
        img = S["bodies"][-1]["input"].get("image", "")
        check(r["status"] == "saved" and img.startswith("data:image/jpeg;base64,") and len(img) < 1_300_000,
              "a model that rejects file URLs gets its image as a data URL under 1 MB (noisy 2400 px photo shrunk)")
        check(r["inputs"][0]["id"].endswith("photos/noisy.jpg"), "a home-relative path works as an input id")
        r = text(await s.call_tool("generate", {"request": "portrait", "aspect": "4:5", "model": "krea-3"}))
        check(S["bodies"][-1]["input"]["aspect_ratio"] == "1:1" and "nearest" in json.dumps(r["warnings"]),
              "plain-ratio model snaps to the nearest ratio in its schema")

        # one-off with a path input
        res = await s.call_tool("generate", {"request": "Redraw image 1 neatly.", "inputs": [{"id": str(pics / "diagram-sketch.png")}]})
        r = text(res)
        check(not res.isError and r["inputs"][0]["n"] == 1 and r["inputs"][0]["role"] == "other",
              "one-off accepts a file path; result lists the input numbering")
        res = await s.call_tool("generate", {"request": "x", "inputs": [{"id": str(pics / "shoot.NEF")}]})
        check(res.isError and "raw" in err(res).lower(), "camera raw file refused with export advice")

        # B4: output shapes
        res = await s.call_tool("generate", {"request": "DICTOUT"})
        check(not res.isError and text(res)["status"] == "saved", "output given as a dict of URLs is saved")
        res = await s.call_tool("generate", {"request": "SVGOUT", "wait_seconds": 15})
        r = text(res)
        check(r["status"] == "failed" and "raster" in json.dumps(r["problems"]), "non-raster output fails cleanly, no retry loop")
        res = await s.call_tool("generate", {"request": "DATAURL"})
        check(not res.isError and text(res)["status"] == "saved", "data: URL output saved")
        # B8: the token goes to Replicate hosts only
        S["other_host_auth"] = "not called"
        res = await s.call_tool("generate", {"request": "OTHERHOST"})
        check(not res.isError and text(res)["status"] == "saved" and S["other_host_auth"] is None,
              "token not sent to a non-Replicate host (and the download happened)")

        # a subject in the shared library
        r = text(await s.call_tool("create_subject", {"name": "rex", "display_name": "Rex \"the boxer\"", "kind": "dog",
                                                      "default_license": "own photo"}))
        check(Path(r["folder"]) == lib / "subjects/rex", "subject created in the shared library")
        r = text(await s.call_tool("create_subject", {"name": "rex", "display_name": "Other"}))
        check("already existed" in r.get("note", ""), "creating an existing subject says so")
        r = text(await s.call_tool("import_images", {"paths": [str(pics / "rex-face.jpg"), str(pics / "rex-body.jpg"),
                                                              str(pics / "shoot.NEF")], "subject": "rex"}))
        check(len(r["copied"]) == 2 and r["refused"], "subject photos imported; raw refused")
        identity_tpl = (lib / "subjects/rex/identity.md").read_text()
        check("dog" not in identity_tpl.lower() and "teeth" not in identity_tpl.lower(), "identity template is neutral")
        await s.call_tool("write_text", {"file": "identity", "subject": "rex",
                                         "content": "# Rex\nRex is a brindle boxer with a white chest blaze.\nTODO ears"})
        r = text(await s.call_tool("set_subject_info", {"subject": "rex", "display_name": "Rex", "sets": {"core": ["rex-face", "rex-body"]},
                                                        "default_set": "core"}))
        check(r["sets"] == {"core": ["rex-face", "rex-body"]}, "subject sets saved through set_subject_info")
        res = await s.call_tool("set_subject_info", {"subject": "rex", "sets": {"core": ["nope"]}})
        check(res.isError and "nope" in err(res), "unknown photo in a set refused")
        r = text(await s.call_tool("list_refs", {"subject": "rex"}))
        check(r["count"] == 2 and all(x["license"] == "own photo" for x in r["refs"]), "subject photos get the default license")

        # a project with slots that uses the subject (B5: quotes in the description)
        res = await s.call_tool("create_project", {"folder": str(proj / ".." / "bad"), "name": "bad", "slots": ["../x"]})
        check(res.isError and "slots" in err(res), "slot names with path parts refused")
        res = await s.call_tool("create_project", {"folder": str(home / "work/oddout"), "name": "oddout", "output_dir": "/tmp/x"})
        check(res.isError and not (home / "work/oddout/project.toml").exists(), "bad output_dir refused before writing")
        res = await s.call_tool("create_project", {"folder": str(home / "work/oddout"), "name": "oddout", "output_dir": "renders"})
        check(not res.isError and text(res)["output_dir"].endswith("work/oddout/renders"), "same folder works with a good output_dir")
        r = text(await s.call_tool("create_project", {"folder": str(proj), "name": "spring", "subjects": ["rex"],
                                                      "description": 'The "spring" set',
                                                      "slots": ["01-hero", "02-detail", "03_extra"]}))
        check(r["slots"] == ["01-hero", "02-detail", "03_extra"] and r["default_model"] == "sunburst"
              and r["description"] == 'The "spring" set', "project created with slots, quotes kept, default model")
        r = text(await s.call_tool("create_project", {"folder": str(proj), "name": "spring"}))
        check("already existed" in r.get("note", ""), "creating an existing project says so")
        res = await s.call_tool("create_project", {"folder": str(home / "work/spring-copy"), "name": "spring"})
        check(res.isError and "already registered" in err(res) and not (home / "work/spring-copy/project.toml").exists(),
              "a second project with the same name refused, nothing left behind")
        r = text(await s.call_tool("create_project", {"folder": "work/relative", "name": "relative"}))
        check(r["folder"] == str(home / "work/relative"), "a relative folder is taken from the home folder")
        res = await s.call_tool("unregister_project", {"project": "relative"})
        r = text(await s.call_tool("list_projects", {}))
        check(not res.isError and all(x["project"] != "relative" for x in r["projects"]) and (home / "work/relative/project.toml").exists(),
              "unregister_project removes it from the list and keeps its files")
        toml = (proj / "project.toml").read_text().replace(
            "[guards]", '[role_folders]\nposes = "base"\n\n[default_license]\nbase = "own photo"\n\n[guards]\nfinal_min_px = 2048')
        (proj / "project.toml").write_text(toml)
        (proj / "brief/style.md").write_text("# Style\nSoft window light, sage and cream.\n")
        (proj / "brief/rules.md").write_text("# Rules\nNo text in images.\n")
        await s.call_tool("import_images", {"paths": [str(pics / "blanket.png"), str(pics / "rug.png")],
                                            "to_role_folder": "props", "project": "spring"})
        await s.call_tool("import_images", {"paths": [str(pics / "style.jpg")], "to_role_folder": "styles", "project": "spring"})
        await s.call_tool("import_images", {"paths": [str(pics / "moodboard.jpg")], "to_role_folder": "inspiration", "project": "spring"})
        await s.call_tool("import_images", {"paths": [str(pics / "rex-pose.jpg")], "to_role_folder": "poses", "project": "spring"})

        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero",
                                             "inputs": [{"id": "rex-pose"}, {"id": "blanket"}]})
        check(res.isError and "no license" in err(res), "unlicensed prop refused in a project")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero", "inputs": [{"id": "moodboard"}]})
        check(res.isError and "inspiration" in err(res), "inspiration refused")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero",
                                             "inputs": [{"id": "style"}, {"id": "moodboard"}]})
        check(res.isError and "inspiration" in err(res), "inspiration refused by name among other inputs")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero",
                                             "inputs": [{"id": str(pics / "blanket.png")}]})
        check(res.isError and "import" in err(res), "raw paths refused where licenses are required")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero", "subjects": ["ghost"]})
        check(res.isError and "ghost" in err(res), "unknown subject refused")
        await s.call_tool("set_ref_info", {"project": "spring", "id": "blanket", "license": "own photo",
                                           "item_rights": "friend's item, permission pending", "notes": "cream knit blanket"})
        await s.call_tool("set_ref_info", {"project": "spring", "id": "rug", "license": "own photo"})
        await s.call_tool("set_ref_info", {"project": "spring", "id": "style", "license": "own photo", "item_rights": "own"})
        res = await s.call_tool("generate", {"request": "Rex asleep on the blanket.", "project": "spring", "slot": "hero",
                                             "inputs": [{"id": "blanket"}, {"id": "rug"}, {"id": "rex-pose"}],
                                             "subject_set": "rex", "placeholders": True})
        r = text(res)
        check(not res.isError and r["status"] == "saved", "project generation with base, subject set and props")
        w = " | ".join(r.get("warnings") or [])
        check("not been checked" in w and "pending" in w, "warnings for unverified note and pending item rights")
        check("rug: no item rights" in w, "warning for a prop with no item rights recorded")
        check("assumed this base photo shows rex" in w, "base photo assumed to show the project's only subject, with a warning")
        check("identity description has not been checked" in w, "warning for an unchecked identity description")
        p = S["bodies"][-1]["input"]["prompt"]
        check(p.startswith("Inputs:\nImage 1 is the base photo of Rex"), "base photo first and named after the subject")
        check("position, pose or orientation" in p and "markings" not in p, "base wording is generic")
        check("Image 2 is a photo of Rex" in p and "Do not copy its pose" in p, "subject photos labelled, pose not copied")
        check("Image 4 shows an object (cream knit blanket; if this description and the image disagree, follow the image)" in p,
              "prop note says the image wins")
        check("placeholders" in p, "placeholder line present when asked")
        check("About Rex (where this description and the photos disagree, follow the photos):\nRex is a brindle boxer" in p
              and "TODO" not in p, "subject identity added with its caveat, TODO lines skipped")
        check("Style:\nSoft window light" in p and "Rules:\nNo text" in p, "project briefs added")
        hero = r["outputs"][0]["id"]
        check("review_packet" not in (r.get("next") or "") and "review_page" in (r.get("next") or ""),
              "by default a project generation points to the person's review page, not an independent review")
        check(hero.startswith("01-hero_") and (proj / "out/01-hero" / f"{hero}.png").exists(), "saved in the project's slot folder")
        check(max(S["uploads"][-5]["size"]) == 2048 or any(max(u["size"]) == 2048 for u in S["uploads"][-6:]),
              "3000 px photo sent at 2048")

        # base without props and without placeholders: no placeholder line; explicit shows
        await s.call_tool("generate", {"request": "Rex on grass.", "project": "spring", "slot": "1",
                                       "inputs": [{"id": "rex-pose", "shows": ["rex"]}, {"id": "rug"}]})
        check("placeholder" not in S["bodies"][-1]["input"]["prompt"], "no placeholder line unless asked")
        # an explicit empty shows means no subject: nothing assumed, no description
        res = await s.call_tool("generate", {"request": "Grass.", "project": "spring", "slot": "1",
                                             "inputs": [{"id": "rex-pose", "shows": []}]})
        pr, w = S["bodies"][-1]["input"]["prompt"], json.dumps(text(res).get("warnings"))
        check("About Rex" not in pr and "of Rex" not in pr and "assumed" not in w, "shows=[] on a base: no subject assumed")
        # describe_subjects=false: the base still names Rex, but the photos alone carry the likeness
        res = await s.call_tool("generate", {"request": "Rex on grass.", "project": "spring", "slot": "1",
                                             "inputs": [{"id": "rex-pose", "shows": ["rex"]}], "describe_subjects": False})
        pr = S["bodies"][-1]["input"]["prompt"]
        rec = json.loads((proj / "out/01-hero" / (text(res)["outputs"][0]["id"] + ".json")).read_text())
        check("base photo of Rex" in pr and "About Rex" not in pr and "follow the photos" not in pr
              and rec["subjects"] == ["rex"] and rec["described"] == [], "describe_subjects=false leaves the description out")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "1",
                                             "inputs": [{"id": "rex-pose", "shows": ["rex"]}], "describe_subjects": ["bogus"]})
        check(res.isError, "describe_subjects with an unknown subject is refused")
        # crop_output: straighten and crop, linked to its source, nothing repainted
        res = await s.call_tool("crop_output", {"source": hero, "box": [0.1, 0.1, 0.8, 0.8], "rotate": 3, "note": "test"})
        r = text(res)
        crec = json.loads(Path(r["file"]).with_suffix(".json").read_text())
        check(not res.isError and "_crop_" in r["id"] and crec["parent"] == hero and crec["kind"] == "crop"
              and crec["settings"]["rotate"] == 3, "crop_output saves a linked crop")
        check(not (await s.call_tool("view_image", {"id": r["id"]})).isError, "a crop is findable by id")
        res = await s.call_tool("crop_output", {"source": hero, "box": [0, 0, 1, 1], "rotate": 5})
        check(res.isError and "past the picture" in err(res), "a turned crop that reaches past the edge is refused")
        res = await s.call_tool("crop_output", {"source": hero, "box": [0.5, 0.1, 0.4, 0.8]})
        check(res.isError, "a back-to-front box is refused")
        # the board's automatic square for a turn sits exactly on the edge; inward rounding must accept it
        import math as _m
        a = _m.radians(5.9); sq = 1 / (_m.cos(a) + _m.sin(a)); lo, hi = round((1 - sq) / 2, 4), round((1 + sq) / 2, 4)
        res = await s.call_tool("crop_output", {"source": hero, "box": [lo, lo, hi, hi], "rotate": 5.9})
        rr = text(res) if not res.isError else {}
        wh = rr.get("size", "0x0").split("x")
        check(not res.isError and wh[0] == wh[1], f"an edge-touching square crop at 5.9 degrees is accepted and stays square ({rr.get('size')} {err(res)[:120]})")
        res = await s.call_tool("crop_output", {"source": hero, "box": [0.999, 0.5, 1, 0.501]})
        check(res.isError and "larger crop" in err(res), "a crop of a few pixels is refused")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "1",
                                             "inputs": [{"id": "rex/rex-face", "shows": []}]})
        pr, w = S["bodies"][-1]["input"]["prompt"], json.dumps(text(res).get("warnings"))
        check("photo of Rex" in pr and "empty shows was ignored" in w, "an identity photo keeps its subject despite shows=[]")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "1",
                                             "inputs": [{"id": "rex-pose", "shows": []}], "describe_subjects": ["rex"]})
        check("no description was added" in json.dumps(text(res).get("warnings")), "describe_subjects naming an absent subject warns")
        res = await s.call_tool("edit", {"source": hero, "instructions": "Warmer light.", "describe_subjects": False})
        pr = S["bodies"][-1]["input"]["prompt"]
        check(not res.isError and "current image of Rex" in pr and "About Rex" not in pr, "edit with describe_subjects=false")
        res = await s.call_tool("edit", {"source": hero, "instructions": "Warmer light.", "source_shows": []})
        pr = S["bodies"][-1]["input"]["prompt"]
        check(not res.isError and "of Rex" not in pr and "About Rex" not in pr, "edit with source_shows=[]: no subject")
        res = await s.call_tool("edit", {"source": hero, "instructions": "Warmer light.", "source_shows": ["rex"]})
        check("About Rex" in S["bodies"][-1]["input"]["prompt"], "edit with source_shows given keeps the description")
        # style reference showing a subject
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "1",
                                             "inputs": [{"id": "style", "shows": ["rex"]}]})
        check("style reference shows rex" in json.dumps(text(res).get("warnings")), "warning when a style reference shows a subject")
        # B20: underscores in a slot
        res = await s.call_tool("generate", {"request": "extra", "project": "spring", "slot": "03_extra"})
        extra_id = text(res)["outputs"][0]["id"]
        check(extra_id.startswith("03_extra_") and not (await s.call_tool("view_image", {"id": extra_id})).isError,
              "slot with an underscore gives a findable output id")

        # nano banana: different field names, single output, 2K
        res = await s.call_tool("generate", {"request": "Rex portrait.", "project": "spring", "slot": "detail",
                                             "model": "nano-banana-2.1", "subject_set": "rex:core", "resolution": "2k"})
        b = S["bodies"][-1]
        check(not res.isError and b["slug"] == "google/nano-banana-2.1" and b["input"]["resolution"] == "2K"
              and len(b["input"]["image_input"]) == 2, "nano-banana mapping: image_input, 2K")
        nano = text(res)["outputs"][0]["id"]

        # transparent backgrounds: each model's own input from models.toml, alpha kept on the way out and back in
        res = await s.call_tool("generate", {"request": "A sticker of a pink square.", "model": "nano-banana-3",
                                             "transparent": True})
        b = S["bodies"][-1]["input"]
        cut = text(res)["outputs"][0] if not res.isError else {}
        check(not res.isError and b.get("transparent_background") is True
              and PILImage.open(cut["file"]).getchannel("A").getextrema()[0] == 0,
              "transparent=true sends nano-banana-3's transparent_background and keeps the alpha")
        res = await s.call_tool("generate", {"request": "A sticker.", "model": "sunburst", "transparent": True})
        check(not res.isError and S["bodies"][-1]["input"].get("background") == "transparent",
              "the same option sends sunburst's background=transparent")
        res = await s.call_tool("generate", {"request": "A sticker.", "model": "krea-3", "transparent": True})
        check(res.isError and "cannot make a transparent" in err(res) and "nano-banana-3" in err(res)
              and "sunburst" in err(res), "a model without transparency is refused, naming the ones that have it")
        before = len(S["uploads"])
        res = await s.call_tool("edit", {"source": cut["id"], "instructions": "Make it blue."})
        ups = S["uploads"][before:]
        check(not res.isError and S["bodies"][-1]["input"].get("transparent_background") is True
              and any(u["mode"] == "RGBA" for u in ups), f"an edit of a transparent image stays transparent ({ups})")
        res = await s.call_tool("edit", {"source": cut["id"], "instructions": "Put it on grass.", "transparent": False})
        check(not res.isError and "transparent_background" not in S["bodies"][-1]["input"],
              "transparent=false on an edit makes it opaque")
        rp = text(await s.call_tool("review_page", {"ids": [cut["id"], nano], "title": "Cut-outs"}))
        page = Path(rp["page"]).read_text()
        check(any(f.endswith(".png") for f in rp["files"]) and "cutout" in page,
              "review_page shows a transparent image as PNG on a checkerboard")

        # krea: one image per prediction, seeds increment
        before = len(S["bodies"])
        res = await s.call_tool("generate", {"request": "Three takes.", "model": "krea-3", "count": 3, "seed": 7})
        r = text(res)
        seeds = [x["input"]["seed"] for x in S["bodies"][before:]]
        check(not res.isError and len(r["outputs"]) == 3 and seeds == [7, 8, 9], "krea runs 3 predictions with seeds 7, 8, 9")
        check(any("one image per prediction" in w for w in r.get("warnings") or []), "told that krea runs several predictions")
        # B1: one failed prediction does not lose the others
        res = await s.call_tool("generate", {"request": "PARTIAL takes.", "model": "krea-3", "count": 3, "seed": 7})
        r = text(res)
        check(r["status"] == "partial" and len(r["outputs"]) == 2 and "NSFW" in json.dumps(r["problems"]),
              "partial job: 2 of 3 saved, the failure reported")

        # guards
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero", "count": 10})
        check(res.isError and "limit" in err(res), "image-count guard")
        res = await s.call_tool("generate", {"request": "x", "project": "spring", "slot": "hero", "count": 5})
        check(res.isError and "no known price" in err(res), "unpriced model needs confirm above the threshold")
        res = await s.call_tool("generate", {"request": "x", "aspect": "16:9", "resolution": "4k"})
        check(res.isError and "no known price" in err(res), "unpriced model needs confirm at 4k")
        spend = home / ".image-studio/spend.json"
        saved_spend = spend.read_text()
        spend.write_text(json.dumps({datetime.now().strftime("%Y-%m-%d"): {"images": 1000, "known_cost": 0, "unpriced_images": 1000}}))
        res = await s.call_tool("generate", {"request": "x"})
        check(res.isError and "daily limit" in err(res), "daily image limit")
        spend.write_text(saved_spend)
        r = text(await s.call_tool("list_projects", {}))
        check(r["spend_today"]["images"] >= 10, "daily ledger counts images")

        # B17: both sides of a final must be big enough
        res = await s.call_tool("generate", {"request": "wide", "project": "spring", "slot": "detail", "aspect": "16:9",
                                             "resolution": "2k"})
        wide = text(res)["outputs"][0]["id"]
        res = await s.call_tool("select_output", {"id": wide, "stage": "final"})
        check(res.isError and "both sides" in err(res), "a 2048x1152 image cannot be a 2048 final")
        res = await s.call_tool("select_output", {"id": hero, "stage": "final"})
        check(res.isError and "2048" in err(res), "a 1024 px image cannot be marked final where 2048 is required")
        r = text(await s.call_tool("select_output", {"id": nano, "stage": "final"}))
        target = proj / "out/02-detail/_selects" / f"{nano}.png"
        check(target.exists(), "2048 px final copied to _selects")
        target.write_bytes(png_bytes(2048, 2048, (0, 200, 0)))
        r = text(await s.call_tool("select_output", {"id": nano, "stage": "final", "selected": False}))
        check("warning" in r and target.exists(), "edited select not deleted")

        # edits: depth guard, size inherited, change measured
        res = await s.call_tool("edit", {"source": nano, "instructions": "Make the ears darker.",
                                         "inputs": [{"id": "rex/rex-face"}]})
        r = text(res)
        e1 = r["outputs"][0]["id"]
        b = S["bodies"][-1]
        check(b["slug"] == "google/nano-banana-2.1" and b["input"]["resolution"] == "2K", "edit keeps the source's model and size")
        check(b["input"]["prompt"].startswith("Inputs:\nImage 1 is the current image of Rex"), "edit source labelled with its subject")
        check(any(u["type"] == "image/png" and u["size"] == (2048, 2048) for u in S["uploads"][-2:]),
              "edit source sent full size as PNG")
        check("mean_difference_blurred" in r["outputs"][0].get("change_from_parent", {}), "edit result reports the change")
        res = await s.call_tool("edit", {"source": e1, "instructions": "And brighter."})
        check(res.isError and "edit number 2" in err(res), "second edit refused by the project's depth guard")
        r = text(await s.call_tool("compare_images", {"a": nano, "b": e1}))
        check("mean_difference_blurred" in r, "compare_images measures the change")
        res = await s.call_tool("compare_images", {"a": nano, "b": wide})
        check(res.isError and "different shapes" in err(res), "images of different shapes are not compared")
        # B7: edit of one's own photo keeps its aspect; wide aspect on sunburst
        res = await s.call_tool("edit", {"source": str(pics / "kitchen.jpg"), "instructions": "Tidy the counter."})
        check(not res.isError and S["bodies"][-1]["input"]["aspect_ratio"] == "1536x1024",
              "edit of a 3:2 photo keeps 3:2 (1536x1024)")
        src_wide = text(await s.call_tool("generate", {"request": "banner", "aspect": "16:9", "resolution": "2k"}))["outputs"][0]["id"]
        await s.call_tool("edit", {"source": src_wide, "instructions": "warmer"})
        check(S["bodies"][-1]["input"]["aspect_ratio"] == "2048x1152", "edit of a 16:9 image keeps 16:9 at 2k")

        # review
        res = await s.call_tool("review_packet", {"ids": [hero, nano]})
        pk = text(res)
        check(len(res.content) == 3 and pk["candidates"][0]["label"] == "C1"
              and "Rex is a brindle boxer" in pk["subject_descriptions"]["rex"]["description"],
              "review packet: text, candidate sheet, reference sheet, subject description")
        check("independent reviewer" in pk["instructions"] and "likeness" in pk["rubric"] and pk["project"] == "spring"
              and any("No text" in b["text"] for b in pk["project_briefs"]), "packet carries instructions, rubric, project and briefs")
        pk = text(await s.call_tool("review_packet", {"ids": [hero, nano], "blind": True}))
        check(all("model" not in c and hero not in c["id"] for c in pk["candidates"])
              and pk["id_for_recording"] == [hero, nano],
              "a blind packet hides the model and still says which id to record against")
        pk = text(await s.call_tool("review_packet", {"ids": [extra_id], "profile": "diagram"}))
        check("structure" in pk["rubric"] and "likeness" not in pk["rubric"], "diagram rubric profile")
        res = await s.call_tool("inspect_image", {"id": nano, "region": [0.25, 0.25, 0.75, 0.75]})
        check(text(res)["crop_px"] == [1024, 1024] and text(res)["shown_at_percent"] == 100, "inspect_image crops at 100%")
        res = await s.call_tool("record_review", {"id": hero, "verdict": "fix", "scores": {"likeness": 2}, "findings": ["x"]})
        check(res.isError, "record_review requires a reviewer")
        res = await s.call_tool("record_review", {"id": hero, "verdict": "pass", "scores": {"likeness": 99},
                                                  "findings": ["x"], "reviewer": "t"})
        check(res.isError, "scores outside 1-5 refused")
        res = await s.call_tool("record_review", {"id": hero, "verdict": "pass", "scores": {"likeness": 5},
                                                  "findings": [], "reviewer": "t"})
        check(res.isError, "a review with no findings refused")
        await s.call_tool("record_review", {"id": hero, "verdict": "fix", "scores": {"likeness": 2, "anatomy": 4},
                                            "findings": ["left ear tip missing"], "reviewer": "independent subagent"})
        r = text(await s.call_tool("list_outputs", {"project": "spring", "verdict": "fix", "show": False}))
        check(r["count"] == 1 and r["outputs"][0]["review"]["mean_score"] == 3.0, "reviews saved and filterable")
        r = text(await s.call_tool("list_outputs", {"show": False}))
        check(r["outputs"][-1]["n"] == len(r["outputs"]) and r["outputs"][-1]["label"] == "diagram v1",
              "list numbers and each output's own label are kept apart")

        shutil.copy(pics / "rex-face.jpg", pics / "Rex Face.png")
        r = text(await s.call_tool("import_images", {"paths": [str(pics / "Rex Face.png")], "subject": "rex"}))
        res = await s.call_tool("view_image", {"id": "rex/rex-face"})
        check(r["copied"][0].endswith("Rex Face-2.png") and not res.isError,
              "an import whose id would clash gets a new name; the existing photo still resolves")
        res = await s.call_tool("edit", {"source": str(next((proj / "out").rglob(f"{e1}.png"))), "instructions": "again"})
        check(res.isError and "edit number 2" in err(res), "an output given by its file path still counts edit depth")

        # an output imported as a reference gets its own id; a path to a reference keeps its license
        r = text(await s.call_tool("import_images", {"paths": [str(proj / "out/01-hero" / f"{hero}.png")],
                                                     "to_role_folder": "other", "project": "spring"}))
        check(r["copied"][0].endswith(f"{hero}-ref.png"), "an imported output is named <id>-ref")
        await s.call_tool("set_ref_info", {"project": "spring", "id": f"{hero}-ref", "license": "generated, own"})
        res = await s.call_tool("generate", {"request": "variation", "project": "spring", "slot": "hero",
                                             "inputs": [{"id": r["copied"][0]}]})
        check(not res.isError and text(res)["inputs"][0]["id"] == f"{hero}-ref",
              "a path to a reference file uses that reference and its license")

        # text files: specs, identity verification cleared on rewrite
        res = await s.call_tool("read_text", {"file": "specs/missing.md", "project": "spring"})
        check(res.isError and "No file" in err(res), "reading a missing file is an error, not an empty answer")
        r = await s.call_tool("write_text", {"file": "specs/01-hero.md", "project": "spring", "content": "# Shot list\n- Rex on blanket"})
        check(not r.isError and (proj / "specs/01-hero.md").exists(), "spec sheets can be written under specs/")
        await s.call_tool("set_subject_info", {"subject": "rex", "identity_verified": "tester today"})
        r = await s.call_tool("write_text", {"file": "identity", "subject": "rex", "content": "# Rex\nRex is a brindle boxer."})
        check("cleared" in r.content[0].text and 'identity_verified = ""' in (lib / "subjects/rex/subject.toml").read_text(),
              "rewriting an identity clears its verified mark")

        # B5: one broken file does not break the rest
        (lib / "subjects/broken").mkdir(parents=True)
        (lib / "subjects/broken/subject.toml").write_text('display_name = "unterminated\n')
        r = text(await s.call_tool("list_projects", {}))
        check(any("broken" in x for x in r["problems"] or []) and any(x["project"] == "spring" for x in r["projects"]),
              "a broken subject.toml is reported, other projects still listed")
        shutil.rmtree(lib / "subjects/broken")

        # B3: an identical request still in flight is refused, unless confirmed
        S["fail_polls"] = 0
        r1 = text(await s.call_tool("generate", {"request": "SLOW same", "wait_seconds": 0}))
        res = await s.call_tool("generate", {"request": "SLOW same", "wait_seconds": 0})
        check(res.isError and r1["job_id"] in err(res), "identical in-flight request refused with its job id")
        check(r1["status"] in ("uploading", "submitting", "running") and r1.get("job_id"), "no-wait call returns the job id at once")
        res = await s.call_tool("generate", {"request": "SLOW same", "wait_seconds": 0, "confirm": True})
        check(res.isError and r1["job_id"] in err(res), "confirm=true alone does not bypass the duplicate guard")
        res = await s.call_tool("generate", {"request": "SLOW same", "wait_seconds": 0, "repeat": True})
        check(not res.isError, "repeat=true runs an identical request again")
        await collect(s, r1["job_id"])

        # network errors, quick return
        S["fail_polls"] = 20
        r = text(await s.call_tool("generate", {"request": "SLOW outage", "wait_seconds": 0}))
        jid = r["job_id"]
        status = None
        for _ in range(60):
            status = {j["job_id"]: j["status"] for j in text(await s.call_tool("check_job", {}))["jobs"]}.get(jid)
            if status == "saved":
                break
            await asyncio.sleep(1)
        check(status == "saved" and S["fail_polls"] == 0, f"job rides out 20 failed polls on its own ({status})")

        # B13: create requests whose answer is lost (timeout) or wrong (a 502 after the prediction was made)
        res = await s.call_tool("generate", {"request": "LOSTRESPONSE", "wait_seconds": 15})
        check(res.isError and "check_job" in err(res), "lost create answer: told to check before retrying")
        res = await s.call_tool("generate", {"request": "LOSTRESPONSE", "wait_seconds": 15})
        check(res.isError and "no answer" in err(res), "retrying a request whose create got no answer is refused")
        res = await s.call_tool("generate", {"request": "GATEWAY", "wait_seconds": 15})
        check(res.isError and "may have been created" in err(res), "a 502 on create is treated as maybe created")
        lst = text(await s.call_tool("check_job", {}))
        match = lst["replicate"]["matching_unanswered_requests"] or []
        jobs_by_id = {j["job_id"]: j for j in lst["jobs"]}
        check(len(match) == 2 and len({m["prediction_id"] for m in match}) == 2
              and lst["replicate"]["other_unknown_predictions_last_hour"] >= 1,
              "check_job() offers each lost prediction to one job, unrelated ones counted apart")
        res = await s.call_tool("collect_prediction", {"job_id": match[0]["job_id"] if match else "x",
                                                       "prediction_id": "orphan0001"})
        check(res.isError and "different prompt" in err(res), "collect_prediction refuses a prediction from another prompt")
        for mt in match:
            r = text(await s.call_tool("collect_prediction", {"job_id": mt["job_id"], "prediction_id": mt["prediction_id"]}))
            check(r["status"] == "saved" and len(r["outputs"]) == 1, f"collect_prediction saves the lost prediction ({mt['job_id']})")

        # Replicate's "aborted" status ends a job
        r = text(await s.call_tool("generate", {"request": "ABORTED", "wait_seconds": 15}))
        check(r["status"] == "failed" and "aborted" in json.dumps(r["problems"]), "an aborted prediction ends the job")
        # predictions are followed together: a finished one is saved while another is still running
        r = text(await s.call_tool("generate", {"request": "STUCK pair", "model": "krea-3", "count": 2, "seed": 7,
                                                "wait_seconds": 5}))
        stuck_job = r["job_id"]
        await asyncio.sleep(2)
        lst = {j["job_id"]: j for j in text(await s.call_tool("check_job", {}))["jobs"]}
        check(lst[stuck_job]["status"] == "running" and len(lst[stuck_job]["outputs"] or []) == 1,
              "second prediction saved while the first is still processing")
        jf = home / ".image-studio/jobs.json"
        state = json.loads(jf.read_text())
        state[stuck_job]["updated_at"] = "2000-01-01T00:00:00+00:00"  # quiet for a long time, still running
        jf.write_text(json.dumps(state))
        res = await s.call_tool("generate", {"request": "STUCK pair", "model": "krea-3", "count": 2, "seed": 7,
                                             "wait_seconds": 5})
        check(res.isError and stuck_job in err(res), "an identical request is refused while the first is still running, however quiet")
        r = text(await s.call_tool("generate", {"request": "STALLDL pair", "model": "krea-3", "count": 2, "seed": 7,
                                                "wait_seconds": 5}))
        lst = {j["job_id"]: j for j in text(await s.call_tool("check_job", {}))["jobs"]}
        check(lst[r["job_id"]]["status"] == "running" and len(lst[r["job_id"]]["outputs"] or []) == 1,
              "a download that keeps failing does not hold up the other prediction")
        r = text(await s.call_tool("generate", {"request": "BADGZIP", "wait_seconds": 6}))
        await asyncio.sleep(1)
        r2 = text(await s.call_tool("check_job", {"job_id": r["job_id"], "wait_seconds": 2}))
        check(r2["status"] == "running" and "DecodingError" in (r2.get("last_problem") or ""),
              "an unexpected download error is reported on the job instead of killing it")
        res = await s.call_tool("generate", {"request": "x", "model": "krea-3", "extra": {"num_outputs": 4}})
        check(res.isError and "count" in err(res), "a count passed through extra is refused")

        res = await s.call_tool("generate", {"request": "SLOW restart", "project": "spring", "slot": "hero", "wait_seconds": 0})
        await asyncio.sleep(1)
        return text(res)["job_id"]

    jid = await session(home, part1)

    async def one():
        return await session(home, lambda s: collect(s, jid))
    results = await asyncio.gather(one(), one())
    check(all(r[1]["status"] == "saved" for r in results), "restart: job resumed, collected by two servers at once")
    hero_pngs = [p for p in (proj / "out/01-hero").glob("*.png")]
    check(len([p for p in hero_pngs if jid in p.name]) == 1, "two servers on one job save it once")

    # B6: a hand-edited project.toml with a traversal slot is refused at load
    bad = home / "work/evil"
    bad.mkdir(parents=True)
    (bad / "project.toml").write_text('name = "evil"\nslots = ["../../escape"]\n')
    async def part2(s):
        res = await s.call_tool("register_project", {"folder": str(bad)})
        check(res.isError and "slots" in err(res), "project.toml with a path in a slot refused")
        (bad / "project.toml").write_text('name = "evil"\nbriefs = ["../../../etc/hosts"]\n')
        res = await s.call_tool("register_project", {"folder": str(bad)})
        check(res.isError and "outside the project" in err(res), "a brief outside the project folder is refused")
        # B20: records keep working after the project is renamed
        t = (proj / "project.toml").read_text().replace('name = "spring"', 'name = "spring-2027"')
        (proj / "project.toml").write_text(t)
        r = text(await s.call_tool("list_outputs", {"project": "spring-2027", "show": False}))
        hero_id = next(o["id"] for o in r["outputs"] if o["slot"] == "01-hero")
        res = await s.call_tool("select_output", {"id": hero_id, "stage": "concept"})
        check(not res.isError, "an output still finds its project after a rename")
    await session(home, part2)


    # pixel-art project: SVG and sprite references, the input background, and snapping outputs to a grid
    game = home / "work/game"
    (pics / "board.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90">'
                                    '<rect x="20" y="20" width="60" height="40" fill="#F7A6C6"/></svg>')
    spr = PILImage.new("RGBA", (48, 48), (0, 0, 0, 0))
    for x in range(12, 36):
        for y in range(16, 32):
            spr.putpixel((x, y), (0x4A, 0x23, 0x38, 255) if x in (12, 35) or y in (16, 31) else (0xF7, 0xA6, 0xC6, 255))
    spr.save(pics / "rosita-48.png")

    async def part3(s):
        r = text(await s.call_tool("create_project", {"folder": str(game), "name": "game", "rubric_profile": "illustration"}))
        check(r.get("rubric_profile") == "illustration" or "illustration" in json.dumps(r), "project with the illustration rubric")
        res = await s.call_tool("import_images", {"project": "game", "paths": [str(pics / "board.svg"), str(pics / "rosita-48.png")],
                                                  "to_role_folder": "styles"})
        check(not res.isError, "SVG and a 48 px sprite import as references" + (f": {err(res)[:300]}" if res.isError else ""))
        refs = text(await s.call_tool("list_refs", {"project": "game"}))
        ids = [x["id"] for x in (refs.get("refs") if isinstance(refs, dict) else refs)]
        svg_id = next((i for i in ids if "board" in i), None)
        spr_id = next((i for i in ids if "rosita" in i), None)
        check(bool(svg_id and spr_id), f"both references listed ({ids})")
        for rid in (svg_id, spr_id):
            await s.call_tool("set_ref_info", {"id": rid, "project": "game", "license": "own work", "item_rights": "own design"})
        before = len(S["uploads"])
        res = await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "A canal scene in this style.",
                                             "inputs": [{"id": svg_id, "role": "style"}, {"id": spr_id, "role": "style"}]})
        check(not res.isError, "generate with an SVG and a sprite as inputs" + (f": {err(res)[:300]}" if res.isError else ""))
        ups = S["uploads"][before:]
        check(any(u["type"] == "image/png" and max(u["size"]) == 2048 and u["mode"] == "RGB" and u["corner"][:3] == (255, 255, 255)
                  for u in ups), f"the SVG is sent drawn at 2048 px on white ({ups})")
        check(any(u["size"] == (1056, 1056) and u["type"] == "image/png" for u in ups), "the sprite is sent enlarged with hard edges")
        gen_id = text(res)["outputs"][0]["id"]
        res = await s.call_tool("pixelate", {"source": gen_id, "grid": "48x48", "palette": ["#4A2338", "#F7A6C6", "#B47A5A"],
                                             "padding": 1, "label": "sprite"})
        check(not res.isError, "pixelate a generated image" + (f": {err(res)[:300]}" if res.isError else ""))
        pr = text(res)
        pix = Path(pr["file"])
        rec = json.loads(pix.with_suffix(".json").read_text())
        im = PILImage.open(pix)
        check(im.size == (48, 48) and rec["kind"] == "pix" and rec["parent"] == gen_id and rec["project"] == "game"
              and rec["slot"] == "concepts", f"pixelated output saved next to its source with a record ({rec.get('slot')})")
        check({c[:3] for _, c in im.convert("RGBA").getcolors(256) if c[3]} <= {(0x4A, 0x23, 0x38), (0xF7, 0xA6, 0xC6), (0xB4, 0x7A, 0x5A)},
              "only the given palette is used")
        outs = text(await s.call_tool("list_outputs", {"project": "game", "show": False}))
        check(any(o["id"] == pr["id"] for o in outs["outputs"]), "the pixelated image is listed as an output")
        res = await s.call_tool("pixelate", {"source": spr_id, "grid": "32x32", "palette_from": spr_id, "project": "game",
                                             "slot": "props"})
        check(not res.isError and PILImage.open(text(res)["file"]).size == (32, 32), "pixelate a reference with its own palette")
        res = await s.call_tool("pixelate", {"source": gen_id, "grid": "48 by 48"})
        check(res.isError and "48x48" in err(res), "a bad grid is refused with an example")
        res = await s.call_tool("pixelate", {"source": gen_id, "grid": "48x48", "palette": ["pink"]})
        check(res.isError and "colour" in err(res).lower(), "a palette entry that is not a hex colour is refused")
        res = await s.call_tool("edit", {"source": pr["id"], "instructions": "Give it a happy face."})
        check(not res.isError, "a pixelated output can be edited by a model" + (f": {err(res)[:300]}" if res.isError else ""))
        res = await s.call_tool("select_output", {"id": pr["id"], "stage": "final"})
        check(not res.isError, "a pixelated output can be selected")
        # a project that keeps transparency in its inputs
        t = (game / "project.toml").read_text()
        (game / "project.toml").write_text('input_background = "keep"\n' + t)
        before = len(S["uploads"])
        res = await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "Same style, new scene.",
                                             "inputs": [{"id": svg_id, "role": "style"}], "repeat": True})
        ups = S["uploads"][before:]
        check(not res.isError and any(u["mode"] == "RGBA" for u in ups), f"input_background = keep sends transparency ({ups} {res.content[0].text[:500]})")
        (game / "project.toml").write_text('input_background = "#12"\n' + t)
        res = await s.call_tool("list_projects", {})
        check("input_background" in res.content[0].text, "a bad input_background is reported as a project problem")
    await session(home, part3)

    # after the Gulp test: outside images, status, overrules, per-slot briefs, review as the next step, pixelate options
    (game / "brief").mkdir(exist_ok=True)
    (game / "brief" / "paint.md").write_text("PAINTED-STYLE-MARKER")
    (game / "brief" / "pixel.md").write_text("PIXEL-STYLE-MARKER")

    async def part4(s):
        refs = text(await s.call_tool("list_refs", {"project": "game"}))
        ids = [x["id"] for x in (refs.get("refs") if isinstance(refs, dict) else refs)]
        svg_id = next(i for i in ids if "board" in i)
        spr_id = next(i for i in ids if "rosita" in i)
        import tomllib, tomli_w
        cfg = tomllib.loads((game / "project.toml").read_text())
        cfg.pop("input_background", None)
        cfg["briefs"] = ["brief/paint.md"]
        cfg["groups"] = [{"slots": ["sprites"], "briefs": ["brief/pixel.md"], "replace_briefs": True}]
        cfg["independent_review"] = True  # this project opts in to independent reviews
        (game / "project.toml").write_text(tomli_w.dumps(cfg))
        r = text(await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "A canal at dawn."}))
        body = S["bodies"][-1]["input"]["prompt"]
        check("PAINTED-STYLE-MARKER" in body and "PIXEL-STYLE-MARKER" not in body, "a slot outside the group gets the project's briefs")
        check("review_packet" in (r.get("next") or ""), "a project with independent_review = true names a review as the next step")
        concept_id = r["outputs"][0]["id"]
        r2 = text(await s.call_tool("generate", {"project": "game", "slot": "sprites", "request": "A canal sprite, chunky pixels."}))
        body = S["bodies"][-1]["input"]["prompt"]
        check("PIXEL-STYLE-MARKER" in body and "PAINTED-STYLE-MARKER" not in body, "the group's briefs replace the project's for its slot")
        sprite_id = r2["outputs"][0]["id"]
        # pixelate: majority, export, reported scale
        res = await s.call_tool("pixelate", {"source": sprite_id, "grid": "24x24", "method": "majority", "padding": 1,
                                             "palette": ["#F7A6C6", "#4A2338"], "export_scale": 8, "export_background": "#3C8478"})
        check(not res.isError, "pixelate with majority and an export" + (f": {err(res)[:300]}" if res.isError else ""))
        pr = text(res)
        ex = PILImage.open(pr["export"]["file"])
        check(ex.size == (192, 192) and ex.mode == "RGB" and ex.getpixel((0, 0)) == (0x3C, 0x84, 0x78),
              "the export is 8 times larger and flattened onto the colour")
        check(pr.get("scale_used") and pr["scale_used"] > 1, "pixelate reports the scale it used")
        res = await s.call_tool("pixelate", {"source": sprite_id, "grid": "24x24", "scale": pr["scale_used"] * 2,
                                             "palette": ["#F7A6C6", "#4A2338"]})
        check(not res.isError and PILImage.open(text(res)["file"]).getbbox()[2] - PILImage.open(text(res)["file"]).getbbox()[0] <= 12,
              "a doubled scale gives a subject half as wide")
        res = await s.call_tool("pixelate", {"source": sprite_id, "grid": "24x24", "palette_from": [sprite_id, concept_id], "colours": 4})
        check(not res.isError, "palette_from takes several references, paintings included" + (f": {err(res)[:300]}" if res.isError else ""))
        # an image made outside image-studio comes back as an output
        cleaned = home / "photos" / "cleaned.png"
        PILImage.open(pr["file"]).save(cleaned)
        res = await s.call_tool("add_output", {"file": str(cleaned), "made_by": "hand clean-up in a pixel editor", "parent": pr["id"]})
        check(not res.isError, "add_output brings an outside image in" + (f": {err(res)[:300]}" if res.isError else ""))
        ao = text(res)
        rec = json.loads(Path(ao["file"]).with_suffix(".json").read_text())
        check(rec["kind"] == "ext" and rec["parent"] == pr["id"] and rec["slot"] == "sprites" and rec["made_by"].startswith("hand")
              and "change_from_parent" in ao, "the outside image has a record linked to its parent, in the parent's slot")
        res = await s.call_tool("review_packet", {"ids": [ao["id"]]})
        check(not res.isError, "an outside image can be reviewed")
        await s.call_tool("record_review", {"id": ao["id"], "verdict": "reject", "scores": {"style": 2},
                                            "findings": ["outline broken at the tail"], "reviewer": "independent subagent, fresh context"})
        r = text(await s.call_tool("select_output", {"id": ao["id"], "stage": "final", "note": "I like it anyway"}))
        rec = json.loads(Path(ao["file"]).with_suffix(".json").read_text())
        check("overrules_review" in r and rec.get("overrules") and rec["overrules"][0]["note"] == "I like it anyway",
              "picking a rejected image records that the person overruled the reviewer")
        st = text(await s.call_tool("project_status", {"project": "game"}))
        check(st.get("not_independently_reviewed", {}).get("count", 0) >= 2 and ao["id"] in (st.get("picks_overruling_review") or [])
              and "sprites" in st.get("slots", {}), f"project_status lists unreviewed outputs, overrules and slots ({list(st)})")
        res = await s.call_tool("add_output", {"file": str(home / "photos" / "missing.png"), "made_by": "x y z", "project": "game"})
        check(res.isError, "add_output refuses a missing file")
        res = await s.call_tool("add_output", {"file": "/etc/hosts", "made_by": "x y z", "project": "game"})
        check(res.isError and "outside" in err(res), "add_output refuses a file outside home")
        # trace: line art to SVG, numbered first, then named groups
        from PIL import ImageDraw
        art = PILImage.new("RGB", (600, 600), "white")
        dr = ImageDraw.Draw(art)
        dr.ellipse([100, 100, 500, 500], outline="black", width=12)
        dr.ellipse([220, 230, 260, 270], fill="black")
        dr.ellipse([340, 230, 380, 270], fill="black")
        dr.arc([200, 250, 400, 420], 20, 160, fill="black", width=10)
        art.save(home / "photos" / "face-lines.png")
        res = await s.call_tool("trace", {"source": str(home / "photos" / "face-lines.png"), "project": "game", "slot": "sprites"})
        check(not res.isError, "trace line art" + (f": {err(res)[:300]}" if res.isError else ""))
        t1 = text(res)
        rec = json.loads(Path(t1["png"]).with_suffix(".json").read_text())
        svg1 = Path(t1["svg"]).read_text()
        check(rec["kind"] == "trace" and rec["settings"]["stage"] == "first" and rec["slot"] == "sprites"
              and rec["estimated_cost"] == 0 and 'id="p0"' in svg1 and 'fill="currentColor"' in svg1
              and len(t1["path_boxes"]) == t1["paths"] >= 4, f"the first pass saves a numbered SVG beside its PNG ({t1.get('paths')})")
        check(any(c.type == "image" for c in res.content), "the first pass shows the numbered preview")
        check(float(t1["differs_from_source"].split("%")[0]) < 2, f"the trace matches its source ({t1['differs_from_source']})")
        check(not t1.get("warnings"), f"clean line art gives no warning ({t1.get('warnings')})")
        n = t1["paths"]
        big = max(t1["path_boxes"], key=lambda k: t1["path_boxes"][k][2] * t1["path_boxes"][k][3])
        ring = [int(big[1:])]
        res = await s.call_tool("trace", {"source": t1["id"], "groups": {"ring": ring, "Eyes": [1]}})
        check(res.isError and "lower case" in err(res), "a group name with capitals is refused")
        res = await s.call_tool("trace", {"source": t1["id"], "groups": {"ring": ring, "eyes": [n]}})
        check(res.isError and "no path" in err(res), "a path number past the end is refused")
        res = await s.call_tool("trace", {"source": t1["id"], "groups": {"ring": ring, "eyes": ring}})
        check(res.isError and "both" in err(res), "a path in two groups is refused")
        res = await s.call_tool("trace", {"source": t1["id"], "groups": {"other": ring}})
        check(res.isError and "other" in err(res), "the group name 'other' is kept for unnamed paths")
        res = await s.call_tool("trace", {"source": sprite_id, "groups": {"ring": [0]}})
        check(res.isError and "first-pass trace" in err(res), "groups need a first-pass trace as source")
        res = await s.call_tool("trace", {"source": t1["id"]})
        check(res.isError and "already a trace" in err(res), "tracing a trace again is refused")
        res = await s.call_tool("trace", {"source": t1["png"], "project": "game"})
        check(res.isError and "already a trace" in err(res), "tracing a trace by its file path is refused too")
        res = await s.call_tool("select_output", {"id": t1["id"], "stage": "final"})
        check(res.isError and "first-pass" in err(res), "a first-pass trace cannot be a final")
        Path(t1["svg"]).write_text(svg1.replace('id="p0" d="M', 'id="p0" d="M1,1L'))
        res = await s.call_tool("trace", {"source": t1["id"], "groups": {"ring": ring}})
        check(res.isError and "changed since it was traced" in err(res), "an edited first-pass SVG is refused")
        Path(t1["svg"]).write_text(svg1)
        rest = [k for k in range(n) if k not in ring]
        res = await s.call_tool("trace", {"source": t1["id"], "groups": {"ring": ring, "features": rest[:-1]},
                                          "title": "A face <test> & more"})
        check(not res.isError, "name the groups" + (f": {err(res)[:300]}" if res.isError else ""))
        t2 = text(res)
        svg2 = Path(t2["svg"]).read_text()
        rec2 = json.loads(Path(t2["png"]).with_suffix(".json").read_text())
        check('<g id="ring">' in svg2 and '<g id="features">' in svg2 and '<g id="other">' in svg2
              and "&lt;test&gt; &amp;" in svg2 and 'id="p' not in svg2 and rec2["parent"] == t1["id"]
              and rec2["settings"]["stage"] == "named" and any("other" in w for w in t2.get("warnings") or []),
              "the named SVG has the groups, an escaped title, unnamed paths in 'other', and links to the first pass")
        vb = [float(v) for v in svg2.split('viewBox="')[1].split('"')[0].split()]
        check(vb[0] > 50 and vb[1] > 50 and vb[2] < 500 and vb[3] < 500, f"the named SVG is cropped to the drawing ({vb})")
        check(len(svg2.split('<path')) - 1 == n, "every traced path is in the named SVG")
        r = text(await s.call_tool("select_output", {"id": t2["id"], "stage": "final"}))
        check(r.get("copied_svg_to") and Path(r["copied_svg_to"]).read_text() == svg2,
              f"a trace marked final copies its SVG to _selects ({r})")
        r = text(await s.call_tool("select_output", {"id": t2["id"], "stage": "final", "selected": False}))
        check(r.get("removed_svg") and not Path(r["removed_svg"]).exists(), "unmarking the final removes the SVG copy")
        res = await s.call_tool("trace", {"source": str(home / "photos" / "noisy.jpg"), "project": "game", "slot": "sprites",
                                          "speckle": 16})
        check(not res.isError and any("mid-grey" in w for w in text(res).get("warnings") or []),
              "tracing a photo warns that it is not line art" + (f": {err(res)[:300]}" if res.isError else ""))
        white = home / "photos" / "blank.png"
        PILImage.new("RGB", (200, 200), "white").save(white)
        res = await s.call_tool("trace", {"source": str(white), "project": "game"})
        check(res.isError and "Nothing to trace" in err(res), "a blank image is refused")
        flat = PILImage.new("RGB", (300, 300), (240, 230, 200))
        ImageDraw.Draw(flat).rectangle([60, 60, 240, 240], fill=(200, 40, 40))
        ImageDraw.Draw(flat).ellipse([110, 110, 190, 190], fill=(30, 60, 160))
        flat.save(home / "photos" / "logo.png")
        res = await s.call_tool("trace", {"source": str(home / "photos" / "logo.png"), "project": "game", "mode": "colour",
                                          "colours": 4})
        tc = text(res) if not res.isError else {}
        svgc = Path(tc["svg"]).read_text() if tc else ""
        check(not res.isError and "currentColor" not in svgc and "fill=\"#" in svgc and tc["paths"] <= 4,
              "colour mode keeps each shape's colour and drops the background" + (f": {err(res)[:300]}" if res.isError else f" ({tc.get('paths')})"))
        outs = text(await s.call_tool("list_outputs", {"project": "game", "slot": "sprites", "show": False}))
        check(any(o["id"] == t2["id"] for o in outs["outputs"]), "traces are listed as outputs")
        # a failed prediction shows the input sizes that were sent
        res = await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "BADINPUT canal",
                                             "inputs": [{"id": svg_id, "role": "style"}]})
        r = text(res)
        check(r.get("inputs_sent") and r["inputs_sent"][0]["size"], f"a failed prediction lists the input sizes sent ({r.get('inputs_sent')})")
        # reminders about unchecked notes come once per session
        warns = []
        for _ in range(2):
            r = text(await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "Another canal.",
                                                    "inputs": [{"id": spr_id, "role": "style"}], "repeat": True}))
            warns.append(sum("not been checked" in w for w in (r.get("warnings") or [])))
        check(warns[1] == 0, f"an unchecked-note reminder is not repeated in the same session ({warns})")
        # a call that fails does not use up a reminder
        await s.call_tool("set_ref_info", {"id": svg_id, "project": "game", "notes": "a pink rectangle on a cream board"})
        res = await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "Fails on count.",
                                             "inputs": [{"id": svg_id, "role": "style"}], "count": 50})
        r = text(await s.call_tool("generate", {"project": "game", "slot": "concepts", "request": "Works.",
                                                "inputs": [{"id": svg_id, "role": "style"}]}))
        check(res.isError and any("not been checked" in w for w in (r.get("warnings") or [])),
              "a reminder that went out with a failed call is given again with the next one")
        # slots declared but empty are listed; one pick of a rejected image is one overrule
        st = text(await s.call_tool("project_status", {"project": "game"}))
        r = text(await s.call_tool("select_output", {"id": ao["id"], "stage": "concept"}))
        rec = json.loads(Path(ao["file"]).with_suffix(".json").read_text())
        check(len(rec["overrules"]) == 1 and "overrules_review" not in r, "picking a rejected image again does not add another overrule")
        # a review packet refuses images whose slots have different briefs
        res = await s.call_tool("review_packet", {"ids": [sprite_id, concept_id]})
        check(res.isError and "slot" in err(res), "a review packet refuses images from slots with different briefs")
        gst = text(await s.call_tool("project_status", {"project": "game"}))
        check("rex" not in (gst.get("descriptions_unchecked") or []), "project_status leaves out subjects the project does not use")
        st = text(await s.call_tool("project_status", {"project": "spring-2027"}))
        check("02-detail" in (st.get("slots_without_pick") or []), "project_status lists declared slots that have no images yet")
        # the person's review page
        outs = text(await s.call_tool("list_outputs", {"project": "game", "show": False}))["outputs"]
        some = [o["id"] for o in outs][:6]
        res = await s.call_tool("review_page", {"ids": some, "title": "Sprites and concepts", "sizes": [60, 29]})
        check(not res.isError, "review_page writes a page" + (f": {err(res)[:300]}" if res.isError else ""))
        rp = text(res)
        page = Path(rp["page"]).read_text()
        check(Path(rp["page"]).parent.parent == game / "review" and set(rp["codes"].values()) == set(some)
              and "A1" in rp["codes"] and "decisions" in page and len(rp["files"]) == len(some)
              and all(Path(f).exists() for f in rp["files"].values()),
              "the page lists every image with a code, as files beside it, and saves to the decisions collection")
        check("<script" in page and "</script>" in page and "__DATA__" not in page, "the page data is filled in")
        rows_seen = {}
        for code in rp["codes"]:
            rows_seen.setdefault(code[0], []).append(int(code[1:]))
        check(all(sorted(v) == list(range(1, len(v) + 1)) for v in rows_seen.values()),
              f"codes run 1, 2, 3 in every row when the rows are not a model comparison ({sorted(rp['codes'])})")
        res = await s.call_tool("review_page", {"check": [spr_id, svg_id], "project": "game"})
        check(not res.isError and "Right" in Path(text(res)["page"]).read_text(),
              "review_page builds a notes check with right and wrong answers" + (f": {err(res)[:300]}" if res.isError else ""))
        res = await s.call_tool("review_page", {"check": ["subject:rex"], "project": "spring-2027"})
        check(not res.isError and any("/" in v for v in text(res)["codes"].values()),
              "review_page shows a subject's photos with its description to check" + (f": {err(res)[:300]}" if res.isError else ""))
        res = await s.call_tool("review_page", {"ids": some[:1], "check": [spr_id]})
        check(res.isError, "review_page refuses outputs and checks together")
    await session(home, part4)

    async def part5(s):  # upscaling for print
        printy = home / "work" / "printy"
        r = text(await s.call_tool("create_project", {"folder": str(printy), "name": "printy", "slots": ["01-jan"]}))
        with (printy / "project.toml").open("a") as f:
            f.write('\n[print]\nwidth_in = 8\nheight_in = 8\nbleed_in = 0.125\ndpi = 300\n')
        g = text(await s.call_tool("generate", {"project": "printy", "slot": "01-jan", "request": "A calm page."}))
        gid = g["outputs"][0]["id"]
        res = await s.call_tool("generate", {"project": "printy", "slot": "01-jan", "request": "x", "model": "topaz"})
        check(res.isError and "upscaler" in err(res), "generate refuses an upscaler")
        res = await s.call_tool("upscale", {"source": gid, "model": "sunburst"})
        check(res.isError and "not an upscaler" in err(res), "upscale refuses an image model")
        res = await s.call_tool("upscale", {"source": gid, "target": "2475x1650"})
        check(res.isError and "Crop" in err(res), "a target of another shape is refused, never cropped")
        res = await s.call_tool("upscale", {"source": gid})
        r = text(res)
        if r.get("status") != "saved":
            res, r = await collect(s, r["job_id"])
        body = S["bodies"][-1]
        check(not res.isError and r["status"] == "saved" and body["slug"] == "topazlabs/image-upscale"
              and body["input"]["upscale_factor"] == "4x" and body["input"]["enhance_model"] == "High Fidelity V2"
              and "prompt" not in body["input"], f"print size by default: 1024 px needs 2.42x, so topaz 4x, no prompt ({body['input']})")
        fid = body["input"]["image"].rsplit("/", 1)[-1]
        check(S["file_sizes"][fid] == (1024, 1024) and S["uploads"][int(fid[1:]) - 1]["type"] == "image/png",
              "the source goes up at full size as PNG")
        up = r["outputs"][0]
        rec = json.loads(Path(up["file"]).with_suffix(".json").read_text())
        fit = rec["fitted"]
        fim = PILImage.open(fit["file"])
        check(rec["kind"] == "up" and rec["parent"] == gid and up["size"] == "4096x4096" and fit["size"] == [2475, 2475]
              and fim.size == (2475, 2475) and round(fim.info["dpi"][0]) == 300 and fim.info.get("icc_profile"),
              "the upscale is kept, with a copy at exactly 2475 px, 300 dpi, sRGB profile embedded")
        check("change_from_parent" in up and "how_to_read_change" in r and "upscale" in r["how_to_read_change"],
              "the result says how far the upscale moved from its source")
        check(rec["estimated_cost"] == 0.05, "topaz's price is estimated from its output size")
        res = await s.call_tool("upscale", {"source": up["id"]})
        check(res.isError and "already an upscale" in err(res) and "again=true" in err(res),
              "an upscale is not upscaled again without again=true")
        r = text(await s.call_tool("edit", {"source": up["id"], "instructions": "x", "wait_seconds": 0}))
        check(any("is an upscale" in w for w in r.get("warnings") or []), "editing an upscale is pointed out")
        check("AI-generated" in PILImage.open(fit["file"]).info.get("Description", ""),
              "the print copy says it is AI-generated")
        res = await s.call_tool("upscale", {"source": gid, "model": "clarity-pro", "factor": 2, "creativity": -3})
        r = text(res)
        if r.get("status") != "saved":
            res, r = await collect(s, r["job_id"])
        body = [b for b in S["bodies"] if b["slug"] == "philz1337x/clarity-pro-upscaler"][-1]["input"]
        check(r["status"] == "saved" and body["scale_factor"] == 2 and body["creativity"] == -3
              and any("generative" in w for w in r.get("warnings") or []), "a generative upscaler is warned about")
        res = await s.call_tool("upscale", {"source": gid, "model": "topaz", "creativity": 2})
        check(res.isError and "creativity" in err(res), "creativity is refused for a model without it")
        r = text(await s.call_tool("upscale", {"source": gid, "model": "local", "target": "1100x1100"}))
        lim = PILImage.open(r["outputs"][0]["file"])
        check(lim.size == (1100, 1100) and r["outputs"][0]["change_from_parent"] and r["status"] == "saved"
              and not any("adds no detail" in w for w in r.get("warnings") or [])
              and any("not picked" in w for w in r.get("warnings") or []),
              "a small enlargement can be a free local resample; an unpicked source is pointed out")
        r = text(await s.call_tool("upscale", {"source": gid, "model": "local", "target": "print"}))
        check(any("adds no detail" in w for w in r.get("warnings") or []), "a large local resample is warned about")
        one = text(await s.call_tool("generate", {"request": "one-off"}))["outputs"][0]["id"]
        res = await s.call_tool("upscale", {"source": one})
        check(res.isError and "no print size" in err(res), "a one-off has no print size")
        rv = await s.call_tool("record_review", {"id": gid, "verdict": "pass", "scores": {"likeness": 4},
                                                 "findings": ["nothing found at 100%"],
                                                 "reviewer": "independent subagent, fresh context"})
        check(not rv.isError, "review recorded" + (f": {err(rv)[:200]}" if rv.isError else ""))
        sel = text(await s.call_tool("select_output", {"id": up["id"], "stage": "final"}))
        check(Path(sel["copied_to"]).exists() and Path(sel["copied_fitted_to"]).exists(),
              "picking an upscale as final copies the upscale and its print copy to _selects")
        check("faithful upscale" in sel.get("review", "") and "warning_review" not in sel,
              "a faithful upscale counts as reviewed when its source was")
        tiny = text(await s.call_tool("upscale", {"source": str(pics / "rug.png"), "model": "clarity-pro", "factor": 2}))
        if tiny.get("status") != "saved":
            _, tiny = await collect(s, tiny["job_id"])
        b = [x for x in S["bodies"] if x["slug"] == "philz1337x/clarity-pro-upscaler"][-1]["input"]
        check(S["file_sizes"][b["image"].rsplit("/", 1)[-1]] == (1000, 1000) and tiny["outputs"][0]["size"] == "2000x2000",
              "a photo source is sent at its own size and the factor applies to it")
        res = await s.call_tool("review_page", {"ids": [gid, up["id"]], "region": [0.4, 0.4, 0.6, 0.6], "columns": "none",
                                                "title": "Upscaler faces"})
        check(not res.isError, "review_page with a region" + (f": {err(res)[:300]}" if res.isError else ""))
        rp = text(res)
        shots = [PILImage.open(f) for f in rp["files"].values()]
        check(all(f.endswith(".png") for f in rp["files"]) and {im.size for im in shots} == {(495, 495)},
              f"region crops are PNG, the same region at the print size for every image ({[im.size for im in shots]})")
        models_list = text(await s.call_tool("list_models", {"check": True}))
        st = {m["model"]: m for m in models_list}
        check(st["topaz"]["check"] == "ok" and st["clarity-pro"]["check"] == "ok" and st["topaz"]["kind"] == "upscale",
              f"upscaler entries match their schemas ({st['topaz']['check'][:200]}; {st['clarity-pro']['check'][:200]})")
    await session(home, part5)

    # B18: --check exits non-zero when an entry does not match
    rc = subprocess.run([sys.executable, "-m", "studio.server", "--check"], cwd=str(CODE), env=env(home),
                        capture_output=True, text=True)
    check(rc.returncode == 2 and "flux-3-image" in rc.stdout, "setup check exits 2 when a model entry is wrong")

    shutil.rmtree(home)
    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
