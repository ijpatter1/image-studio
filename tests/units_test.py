"""In-process tests of the parts that do not need a server: input images, manifests, prompt assembly for every
combination of input roles, and path safety. Spends nothing.

    uv run --group qa python tests/units_test.py
"""

import io
import json
import itertools
import os
import re
import sys
import tempfile
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="studio-units-")).resolve()
os.environ.update({"HOME": str(HOME), "IMAGE_STUDIO_HOME": str(HOME / ".image-studio"),
                   "IMAGE_STUDIO_IGNORE_DOTENV": "1", "REPLICATE_API_TOKEN": "r8_test", "KEEP_AWAKE": "0"})
CODE = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(CODE))

from PIL import Image, ImageCms  # noqa: E402
from pillow_heif import register_heif_opener  # noqa: E402

from studio import config, images, library, projects, prompts  # noqa: E402

register_heif_opener()
failed = False


def check(cond, msg):
    global failed
    print(("PASS " if cond else "FAIL ") + msg)
    failed |= not cond


def raises(fn, *words) -> bool:
    try:
        fn()
    except Exception as e:
        return all(w.lower() in str(e).lower() for w in words)
    return False


pics = HOME / "pics"
pics.mkdir()

# ---------------------------------------------------------------- input images

p3 = (FIX / "display-p3.icc").read_bytes()
pure_red = Image.new("RGB", (400, 300), (255, 0, 0))
pure_red.save(pics / "p3.heic", icc_profile=p3, quality=95)
pure_red.save(pics / "p3.jpg", icc_profile=p3, quality=95)
srgb = images.open_rgb(pics / "p3.heic")
r, g, b = srgb.getpixel((200, 150))
check(srgb.size == (400, 300) and r > 250 and g < 60 and b < 60, f"Display P3 HEIC converted to sRGB (red came out {r},{g},{b})")
r2, g2, b2 = images.open_rgb(pics / "p3.jpg").getpixel((200, 150))
check(abs(r2 - r) < 6 and abs(g2 - g) < 12, "Display P3 JPEG converts the same way")
noisy = Image.merge("RGB", [Image.effect_noise((400, 300), 40) for _ in range(3)])
noisy.save(pics / "photo.heic", icc_profile=p3, quality=95)
data, name, ctype, size = images.prepare_input(pics / "photo.heic", full_size=False)
check(ctype == "image/jpeg" and name == "photo.jpg" and "icc_profile" not in Image.open(io.BytesIO(data)).info,
      "HEIC photo sent as a plain sRGB JPEG")
flat = Image.new("RGB", (400, 300), (255, 255, 255))
flat.paste((0x4A, 0x23, 0x38), (100, 100, 300, 200))
flat.save(pics / "flat.png")
data, name, ctype, size = images.prepare_input(pics / "flat.png", full_size=False)
check(ctype == "image/png", "a flat image with few colours is sent as PNG (no JPEG smudging)")

cmyk = Image.new("CMYK", (300, 200), (0, 255, 255, 0))
cmyk.save(pics / "cmyk.jpg", icc_profile=(FIX / "cmyk.icc").read_bytes())
cmyk.save(pics / "cmyk-noprofile.jpg")
for f in ("cmyk.jpg", "cmyk-noprofile.jpg"):
    im = images.open_rgb(pics / f)
    check(im.mode == "RGB" and im.getpixel((10, 10))[0] > 150, f"CMYK JPEG ({f}) opens as RGB and stays red")

Image.new("I;16", (300, 200), 40000).save(pics / "gray16.tif")
im = images.open_rgb(pics / "gray16.tif")
check(im.mode == "RGB" and 150 < im.getpixel((5, 5))[0] < 160, "16-bit grayscale TIFF scaled to 8-bit")

try:
    import numpy as np
    arr = np.zeros((120, 160, 3), dtype=np.uint16)
    arr[..., 0] = 65535
    import tifffile  # noqa: F401
    have_rgb16 = True
except Exception:
    have_rgb16 = False
if have_rgb16:
    tifffile.imwrite(pics / "rgb16.tif", arr)
    ok = True
    try:
        im = images.open_rgb(pics / "rgb16.tif")
        ok = im.getpixel((5, 5))[0] > 250
    except Exception as e:
        ok = "16-bit" in str(e) or "export" in str(e).lower()
    check(ok, "16-bit RGB TIFF opens red, or is refused with export advice")

big = Image.new("RGB", (12000, 9000), (10, 120, 200))
big.save(pics / "huge.jpg", quality=80)
data, name, ctype, size = images.prepare_input(pics / "huge.jpg", full_size=False)
check(max(size) == 2048 and size[0] / size[1] == 12000 / 9000 and len(data) < 4_000_000, f"12000 px photo sent at {size}")

rgba = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
rgba.paste((255, 0, 0, 255), (50, 50, 150, 150))
rgba.save(pics / "cutout.png")
data, name, ctype, size = images.prepare_input(pics / "cutout.png", full_size=False, background=None)
check(ctype == "image/png" and Image.open(io.BytesIO(data)).mode == "RGBA", "transparent PNG keeps its alpha when asked")
data, name, ctype, size = images.prepare_input(pics / "cutout.png", full_size=False)
check(Image.open(io.BytesIO(data)).convert("RGB").getpixel((5, 5)) == (255, 255, 255),
      "by default a transparent PNG is sent on white (some models turn transparency black)")
pal = rgba.convert("P")
pal.info["transparency"] = 0
pal.save(pics / "palette.png", transparency=0)
data, name, ctype, size = images.prepare_input(pics / "palette.png", full_size=False)
check(ctype == "image/png", "palette PNG with transparency sent as PNG")

rot = Image.new("RGB", (400, 200), (0, 200, 0))
exif = rot.getexif()
exif[274] = 6  # rotate 90 on display
rot.save(pics / "rotated.jpg", exif=exif)
check(images.image_size(pics / "rotated.jpg") == (200, 400) and images.open_rgb(pics / "rotated.jpg").size == (200, 400),
      "EXIF rotation applied (portrait stays portrait)")

Image.new("RGB", (64, 64), (1, 2, 3)).save(pics / "photo.webp")
check(images.image_size(pics / "photo.webp") == (64, 64), "WebP reads")
good = io.BytesIO()
Image.new("RGB", (500, 500), (9, 9, 9)).save(good, "JPEG")
(pics / "broken.jpg").write_bytes(good.getvalue()[:300])
check(raises(lambda: images.open_rgb(pics / "broken.jpg")), "truncated JPEG raises an error, not a hang")
(pics / "shot.NEF").write_bytes(b"x")
check(raises(lambda: images.image_size(pics / "shot.NEF"), "raw", "export"), "camera raw refused with export advice")

# ---------------------------------------------------------------- manifests and odd file names

lib_root = HOME / "proj"
(lib_root / "refs/props").mkdir(parents=True)
weird = lib_root / "refs/props" / "Rex à la plage 🐶 (1).jpg"
Image.new("RGB", (80, 80), (200, 100, 50)).save(weird)
coll = library.Collection(name="p", root=lib_root, folders={"refs/props": "prop"})
rows, added, problems, _ = library.sync(coll)
rid = added[0] if added else ""
check(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", rid or "") is not None, f"accented, emoji file name gets a usable id ({rid})")

before = coll.manifest.stat().st_mtime_ns
library.sync(coll)
check(coll.manifest.stat().st_mtime_ns == before, "an unchanged folder does not rewrite the manifest")


def manifest_roundtrip(raw: bytes, label: str):
    coll.manifest.write_bytes(raw)
    rows = library.load_manifest(coll.manifest)
    check(rid in rows and rows[rid].get("license") == "Café photo", f"{label} manifest read")
    library.update_row(coll, rid, notes="checked")
    text = coll.manifest.read_text(encoding="utf-8")
    check("Café photo" in text, f"{label}: license survives a save")
    return text


row = f"{rid},prop,refs/props/{weird.name},Café photo,,,,,,,,,,"
header = "id,role,file,license,item_rights,notes,notes_verified,sha256,width,height,bytes,mtime,added,missing"
manifest_roundtrip(("﻿" + header + "\r\n" + row + "\r\n").encode("utf-8"), "Excel UTF-8 with BOM")
manifest_roundtrip((header + "\n" + row + "\n").encode("cp1252", errors="replace"), "Excel Windows-1252")
manifest_roundtrip((header + "\n" + row + "\n").encode("utf-8"), "Numbers UTF-8")
manifest_roundtrip((header.replace(",", ";") + "\n" + row.replace(",", ";") + "\n").encode("utf-8"),
                   "semicolon-separated (European Excel)")
text = manifest_roundtrip((header + ",photographer\n" + row + ",Alex\n").encode("utf-8"), "extra user column")
check("photographer" in text and "Alex" in text, "a column the user added is kept")
manifest_roundtrip(("ID,Role,File,License\n" + f"{rid},prop,refs/props/{weird.name},Café photo\n").encode("utf-8"),
                   "capitalised short header")

# ---------------------------------------------------------------- prompt assembly, every role combination

subj = {}
for name, disp in (("rex", "Rex"), ("mug", "Blue Mug")):
    d = HOME / "subjects" / name
    s, _ = library.create_subject(name, disp, "thing", HOME / "subjects", "own")
    (d / "identity.md").write_text(f"# {disp}\n{disp} is described here.\n")
    subj[name] = library.load_subject(d)
proj = projects.Project(name="t", root=None)
roles = ["base", "subject", "layout", "style", "prop", "background", "other"]
bad = []
count = 0
for k in range(1, len(roles) + 1):
    for combo in itertools.combinations(roles, k):
        for shows in ([], ["rex"], ["rex", "mug"]):
            count += 1
            ins = [(role, library.Ref(id=f"{role}1", path=Path("/x"), role=role, kind="ref",
                                      shows=list(shows) if role in ("base", "subject", "layout") else [],
                                      notes="a note" if role == "prop" else ""))
                   for role in combo]
            ins = prompts.order_inputs(ins)
            text, names = prompts.assemble(proj, ins, "do it", subj, [], False, False, placeholders=True)
            lines = [ln for ln in text.split("\n") if ln.startswith("Image ")]
            nums = [int(re.match(r"Image (\d+)", ln).group(1)) for ln in lines]
            problems = []
            shows = shows if set(combo) & {"base", "subject", "layout"} else []
            if nums != list(range(1, len(ins) + 1)):
                problems.append(f"numbering {nums}")
            if re.search(r"\{[a-z_]+\}", text):
                problems.append("unfilled placeholder")
            if shows and "the main subject" in text:
                problems.append("generic subject despite shows")
            for s in shows:
                if f"About {subj[s].display_name}" not in text:
                    problems.append(f"no description for {s}")
            if not shows and "About " in text:
                problems.append("description without a subject")
            if ("placeholders" in text) != ("base" in combo and "prop" in combo):
                problems.append("placeholder line wrong")
            if "layout" in combo and shows and ("base" in combo or "subject" in combo) and "must match image" not in text:
                problems.append("no layout match line")
            if problems:
                bad.append(f"{combo} {shows}: {', '.join(problems)}")
check(not bad, f"{count} role and subject combinations assemble cleanly" + (f": {bad[:3]}" if bad else ""))
base_rex = [("base", library.Ref(id="b", path=Path("/x"), role="base", kind="ref", shows=["rex"]))]
text, names = prompts.assemble(proj, base_rex, "set and light", subj, [], False, False, False, describe=False)
check(names == ["rex"] and "About " not in text and "follow the photos" not in text and "base photo of Rex" in text,
      "describe=False: the base photo still names the subject, but no description or caveat is sent")
text, _ = prompts.assemble(proj, base_rex, "x", subj, ["mug"], False, False, False, describe=["mug"])
check("About Blue Mug" in text and "About Rex" not in text, "describe as a list keeps only the subjects named")
text, _ = prompts.assemble(proj, [], "a diagram", subj, [], False, False, False)
check(text == "Request:\na diagram", "no inputs: the prompt is just the request")

# ---------------------------------------------------------------- path safety

(HOME / ".ssh").mkdir()
(HOME / ".ssh/key.png").write_bytes(b"x")
(HOME / "link-out").symlink_to("/etc")
(HOME / "link-hidden").symlink_to(HOME / ".ssh")
check(raises(lambda: config.user_path("~/../../etc/passwd"), "outside"), "'..' out of home refused")
check(raises(lambda: config.user_path("~/link-out/passwd"), "outside"), "symlink out of home refused")
check(raises(lambda: config.user_path("~/.ssh/key.png"), "hidden"), "hidden folder refused")
check(raises(lambda: config.user_path("~/link-hidden/key.png"), "hidden"), "symlink into a hidden folder refused")
check(raises(lambda: config.user_path("/Volumes/Card/x.jpg"), "outside"), "/Volumes refused for ordinary paths")
check(str(config.user_path("/Volumes/Card/x.jpg", allow_volumes=True)) == "/Volumes/Card/x.jpg", "/Volumes allowed for imports")
check(raises(lambda: library.resolve("../../etc/passwd", None, None, lambda _: None)), "a reference id with '..' refused")
pr = HOME / "projx"
pr.mkdir()
(pr / "project.toml").write_text('name = "projx"\nslots = ["01-a"]\n')
p = projects.load_project(pr)
check(raises(lambda: p.slot_folder("../../x")), "slot traversal refused")
check(p.inside("../outside.md") is None and p.inside("brief/a.md") is not None, "project file paths stay inside the project")
(pr / "project.toml").write_text('name = "projx"\noutput_dir = "/etc"\n')
check(raises(lambda: projects.load_project(pr), "outside"), "output_dir outside home refused")
(pr / "project.toml").write_text('name = "projx"\noutput_dir = "~/.hidden"\n')
check(raises(lambda: projects.load_project(pr), "hidden"), "output_dir in a hidden folder refused")

# ---------------------------------------------------------------- forward compatibility of models.toml

from studio import models  # noqa: E402

orig = models.MODELS_FILE
tmp = HOME / "models.toml"
tmp.write_text(orig.read_text() + '\n[future]\nslug = "x/y"\nsome_new_field = 1\n')
models.MODELS_FILE = tmp
try:
    loaded = models.load_models()
    check("future" in loaded and "sunburst" in loaded, "a models.toml with fields from a newer version still loads")
finally:
    models.MODELS_FILE = orig

# a resolution set through extra that the entry does not map (Nano Banana 3's 8K) is priced by its own key
nb3 = models.load_models()["nano-banana-3"]
runs, _ = models.build_inputs(nb3, "x", 0, "1:1", "4k", "minimal", 1, None, {"resolution": "8K"})
check(runs[0]["resolution"] == "8K" and runs[0]["thinking_level"] == "minimal"
      and models.estimate_cost(nb3, runs, "4k", 0) == 0.34, "8K through extra is priced at the 8K price")
runs, _ = models.build_inputs(nb3, "x", 0, "1:1", "2k", None, 1, None, None)
check(models.estimate_cost(nb3, runs, "2k", 0) == 0.05, "nano-banana-3 at 2k is priced per image")

# the update check in studio_info: version comparison, and a lookup that fails never raises
import asyncio  # noqa: E402
from studio import server  # noqa: E402
check(server._version_key("v0.10.0") > server._version_key("0.9.3") and server._version_key("0.2.0") == (0, 2, 0),
      "release versions compare as numbers")
server._latest.clear()
_saved_url = server.RELEASES_URL
server.RELEASES_URL = "http://127.0.0.1:9/releases/latest"  # nothing listens on port 9
try:
    st = asyncio.run(server.update_status("0.2.0"))
    check(st["status"].startswith("could not check"), "an unreachable release page is reported, not raised")
    server._latest.update(tag="v0.2.0", notes="", page="")
    check(asyncio.run(server.update_status("0.2.0"))["status"].startswith("up to date"), "the same version is up to date")
finally:
    server.RELEASES_URL = _saved_url
    server._latest.clear()

# ---------------------------------------------------------------- more path and template safety

(HOME / "Library/Messages").mkdir(parents=True)
check(raises(lambda: config.user_path("~/Library/Messages/x.jpg"), "system"), "~/Library refused")
check(raises(lambda: config.user_path("~/library/Messages/x.jpg"), "system"), "~/library refused whatever the letter case")
check(raises(lambda: config.user_path("/Volumes/Card/.Trashes/x.jpg", allow_volumes=True), "hidden"),
      "hidden folders on external drives refused")
(pr / "project.toml").write_text('name = "projx"\n[prompts]\nstyle = "Image {n} {n.__class__}"\n'
                                 'prop = "Image {n:{who.__class__.__name__}}"\nnote = " ({n})"\ninspiration = "x"\n'
                                 'subject = "Image {who:999999999}"\n')
pt = projects.load_project(pr)
check(not pt.prompts and len(pt.problems) == 5 and any("n.__class__" in x for x in pt.problems),
      "unsafe, nested or misplaced template fields and unknown template names are left out and reported; the project still loads")
(pr / "project.toml").write_text('name = "projx"\n[prompts]\nstyle = "Image {n}{note}: match {{this}} literally"\n')
check(projects.load_project(pr).prompts["style"].startswith("Image"), "a template with known fields and escaped braces loads")
(HOME / "Library/CloudStorage/Dropbox").mkdir(parents=True)
check(str(config.user_path("~/Library/CloudStorage/Dropbox/a.jpg")).endswith("Dropbox/a.jpg")
      and str(config.user_path("~/Library/Mobile Documents/x.jpg")).endswith("x.jpg"),
      "cloud-drive folders inside ~/Library are allowed")
raw = coll.manifest.read_bytes()
check(raw.startswith(b"\xef\xbb\xbf"), "manifests are saved as UTF-8 with a byte-order mark (Excel reads accents)")

# ---------------------------------------------------------------- SVG, pixel art and snapping to a grid

from studio import review  # noqa: E402

(pics / "board.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100" viewBox="0 0 200 100">'
                                 '<rect x="0" y="0" width="100" height="100" fill="#4A2338"/></svg>', encoding="utf-8")
sv = images.open_image(pics / "board.svg")
check(sv.size == (2048, 1024), f"an SVG is drawn at 2048 px on its long side ({sv.size})")
check(sv.convert("RGBA").getpixel((10, 10))[:3] == (0x4A, 0x23, 0x38) and sv.convert("RGBA").getpixel((2000, 10))[3] == 0,
      "SVG colours exact, unfilled area transparent")
check(images.image_size(pics / "board.svg") == (2048, 1024), "image_size reads an SVG")
data, name, ctype, size = images.prepare_input(pics / "board.svg", full_size=False)
sent = Image.open(io.BytesIO(data))
check(sent.mode == "RGB" and sent.getpixel((1500, 500)) == (255, 255, 255) and ctype == "image/png",
      "a transparent SVG is sent flattened on white, as PNG")
data, _, _, _ = images.prepare_input(pics / "board.svg", full_size=False, background=None)
check(Image.open(io.BytesIO(data)).mode == "RGBA", "background 'keep' sends the transparency")
(pics / "bad.svg").write_text("<svg", encoding="utf-8")
check(raises(lambda: images.open_image(pics / "bad.svg")), "a broken SVG raises an error")

# a 48 px sprite: transparent background, pink body, dark outline, white eye highlight inside the body
sprite = Image.new("RGBA", (48, 48), (0, 0, 0, 0))
for x in range(10, 38):
    for y in range(14, 34):
        edge = x in (10, 37) or y in (14, 33)
        sprite.putpixel((x, y), (0x4A, 0x23, 0x38, 255) if edge else (0xF7, 0xA6, 0xC6, 255))
sprite.putpixel((20, 20), (255, 255, 255, 255))
sprite.save(pics / "sprite.png")
check(images.is_pixel_art(sprite), "a 48 px sprite is recognised as pixel art")
check(not images.is_pixel_art(Image.merge("RGB", [Image.effect_noise((64, 64), 60) for _ in range(3)])),
      "a noisy photo is not pixel art")
big = images.input_image(pics / "sprite.png", full_size=False, background="#FFFFFF")
check(big.size == (1056, 1056), f"a 48 px sprite is enlarged in whole steps to at least 1024 ({big.size})")
cols = {c for _, c in big.getcolors(maxcolors=16) or []}
check(cols == {(255, 255, 255), (0x4A, 0x23, 0x38), (0xF7, 0xA6, 0xC6)}, "enlarged with hard edges: no new colours")
data, name, ctype, _ = images.prepare_input(pics / "sprite.png", full_size=False)
check(ctype == "image/png", "pixel art is sent as PNG, never JPEG")
shown = images.fit(sprite, 512)
check(shown.size == (480, 480) and len(shown.getcolors(maxcolors=16) or []) <= 4, "previews enlarge sprites with hard edges")

# generated art: an anti-aliased blob on white with a white highlight inside, at 1024 px
art = Image.new("RGB", (1024, 1024), (255, 255, 255))
from PIL import ImageDraw as _D  # noqa: E402
d = _D.Draw(art)
d.ellipse((200, 300, 824, 724), fill=(0x4A, 0x23, 0x38))
d.ellipse((230, 330, 794, 694), fill=(0xF2, 0x9C, 0xBE))
d.ellipse((400, 420, 460, 480), fill=(255, 255, 255))
art = art.resize((512, 512), Image.LANCZOS).resize((1024, 1024), Image.LANCZOS)  # soft edges like a model's
art.save(pics / "art.png")
palette = [(0x4A, 0x23, 0x38), (0xF7, 0xA6, 0xC6), (255, 255, 255)]
a1, _, _sc = images.pixelate(pics / "art.png", 48, 48, palette, None, "average", True, True, padding=1)
a2, _, _sc = images.pixelate(pics / "art.png", 48, 48, palette, None, "average", True, True, padding=1)
check(a1.tobytes() == a2.tobytes(), "pixelate is deterministic")
check(a1.size == (48, 48), "pixelate gives the exact grid")
opaque = {c[:3] for _, c in a1.getcolors(maxcolors=64) if c[3]}
check(opaque <= set(palette), f"only palette colours are used ({opaque - set(palette)})")
check(all(a1.getpixel((x, 0))[3] == 0 for x in range(48)) and all(a1.getpixel((0, y))[3] == 0 for y in range(48)),
      "padding 1 keeps the border empty")
inside_white = [a1.getpixel((x, y)) for x in range(48) for y in range(48) if a1.getpixel((x, y)) == (255, 255, 255, 255)]
check(len(inside_white) >= 1, "a white highlight inside the subject stays (only edge-connected background is cleared)")
check(a1.getpixel((24, 2))[3] == 0, "the background around the subject is transparent")
tile, _, _sc = images.pixelate(pics / "art.png", 16, 16, palette, None, "average", False, False)
check(all(c[3] == 255 for _, c in tile.getcolors(maxcolors=64)), "transparent=false keeps every cell opaque (tiles)")
check(images.palette_of(pics / "sprite.png")[0] == (0xF7, 0xA6, 0xC6), "palette_of lists the most used colour first")
check(len(images.palette_of(pics / "art.png", colours=4)) == 4, "palette_of gives a set number of colours from a non-pixel image")
check(raises(lambda: images.hex_colour("pink"), "colour"), "a colour that is not hex is refused")
check(raises(lambda: images.pixelate(pics / "art.png", 4, 4, None, 8, "average", True, True, padding=2), "padding"),
      "padding that leaves no room is refused")
cn, _, _sc = images.pixelate(pics / "sprite.png", 48, 48, None, 8, "centre", False, False)
check(cn.tobytes() == sprite.tobytes(), "centre sampling a true 48 px sprite at 48 gives it back unchanged")

# regressions from the adversarial review of the pixel-art work
import resource  # noqa: E402
huge = pics / "huge.svg"
huge.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="30000" height="30000" viewBox="0 0 10 10">'
                '<rect width="10" height="10" fill="#F7A6C6"/></svg>', encoding="utf-8")
check(images.open_image(huge).size == (2048, 2048), "an SVG declaring 30000 px renders at 2048 without a full-size pass")
# ru_maxrss is in bytes on macOS and in kilobytes on Linux; the bound is about 2 GB on both
rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 if sys.platform == "darwin" else 1)
check(rss_kb < 2_000_000, f"and memory stays bounded ({rss_kb / 1024:.0f} MB)")
secret = HOME / ".secret"
secret.mkdir()
Image.new("RGB", (10, 10), (255, 0, 0)).save(secret / "key.png")
(pics / "leak.svg").write_text(f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                               f'width="10" height="10"><image xlink:href="{secret}/key.png" width="10" height="10"/></svg>')
check(raises(lambda: images.open_image(pics / "leak.svg"), "hidden"), "an SVG linking to a file in a hidden folder is refused")
(pics / "leak2.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
                                '<image href="file:///etc/hosts" width="10" height="10"/></svg>')
check(raises(lambda: images.open_image(pics / "leak2.svg"), "outside"), "an SVG linking outside home is refused")
Image.new("RGB", (10, 10), (0, 0, 255)).save(pics / "blue.png")
(pics / "rel.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
                              '<image href="blue.png" width="10" height="10"/></svg>')
check(images.open_image(pics / "rel.svg").convert("RGB").getpixel((1000, 1000)) == (0, 0, 255),
      "an SVG's relative image link is read from the SVG's own folder")
gray = Image.merge("RGB", [Image.effect_noise((300, 200), 50)] * 3)
check(not images.is_pixel_art(gray), "a black-and-white photo is not pixel art")
logo = Image.new("RGB", (600, 600), (255, 255, 255))
_D.Draw(logo).ellipse((100, 100, 500, 500), fill=(30, 60, 160))
logo = logo.resize((150, 150), Image.LANCZOS)
check(not images.is_pixel_art(logo), "an anti-aliased small logo is not pixel art")
yb = Image.new("RGB", (200, 100), (255, 255, 255))
yb.paste((255, 250, 120), (20, 20, 90, 80))
yb.paste((40, 40, 40), (110, 20, 180, 80))
yb.save(pics / "yellow.png")
y1, _, _sc = images.pixelate(pics / "yellow.png", 32, 16, [(255, 250, 120), (40, 40, 40), (255, 255, 255)], None, "average", True, False)
check(y1.getpixel((3, 8))[:3] == (255, 250, 120), "trim keeps a pale yellow part (colour difference, not brightness)")
rs = Image.new("RGB", (200, 200), (255, 255, 255))
rs.paste((200, 30, 30), (50, 50, 150, 150))
rs.save(pics / "redsq.png")
r1, _, _sc = images.pixelate(pics / "redsq.png", 16, 16, [(200, 30, 30), (255, 255, 255)], None, "average", True, False, padding=2)
check(r1.getpixel((0, 0)) == (255, 255, 255, 255) and r1.getpixel((8, 8))[:3] == (200, 30, 30),
      "padding takes the background colour, not the subject's")
four = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
for k, c in enumerate([(220, 30, 30), (30, 30, 220), (30, 200, 30), (240, 240, 40)]):
    four.paste(c + (255,), (k * 10, 10, k * 10 + 10, 30))
four.save(pics / "four.png")
f1, _, _sc = images.pixelate(pics / "four.png", 40, 40, None, 4, "centre", False, True)
check({c[:3] for _, c in f1.getcolors(64) if c[3]} == {(220, 30, 30), (30, 30, 220), (30, 200, 30), (240, 240, 40)},
      "transparent pixels do not use up the colour budget")
close = [(74, 35, 56), (75, 35, 57), (76, 36, 58), (247, 166, 198)]
cl = Image.new("RGB", (4, 1))
for k, c in enumerate(close):
    cl.putpixel((k, 0), c)
cl.save(pics / "close.png")
c1, _, _sc = images.pixelate(pics / "close.png", 4, 1, close, None, "centre", False, False)
check([c1.getpixel((k, 0))[:3] for k in range(4)] == close, "palette mapping is exact nearest colour")
sw = pics / "swatches.svg"
sw.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="300" height="50">' + "".join(
    f'<rect x="{k * 50}" y="0" width="50" height="50" fill="{c}"/>' for k, c in enumerate(
        ["#4A2338", "#F7A6C6", "#E997BC", "#FBD0E1", "#E4386F", "#F06BA0"])) + '<circle cx="25" cy="25" r="9" fill="#FFF"/></svg>')
sw_pal = images.palette_of(sw, colours=7)
check(len(sw_pal) == 7 and all(min(max(abs(a - b) for a, b in zip(c, t)) for c in sw_pal) <= 6
      for t in [(0x4A, 0x23, 0x38), (0xF7, 0xA6, 0xC6), (0xE9, 0x97, 0xBC), (0xFB, 0xD0, 0xE1), (0xE4, 0x38, 0x6F),
                (0xF0, 0x6B, 0xA0), (255, 255, 255)]),
      "palette_of on an SVG swatch board takes its main colours, not blended edge colours")
key = Image.new("RGB", (20, 20), (255, 0, 255))
key.paste((10, 120, 10), (5, 5, 15, 15))
key.save(pics / "key.png", transparency=(255, 0, 255))
data, _, _, _ = images.prepare_input(pics / "key.png", full_size=False)
check(Image.open(io.BytesIO(data)).convert("RGB").getpixel((0, 0)) == (255, 255, 255), "a colour-key PNG is flattened on white")
corner = Image.new("RGB", (40, 40), (200, 30, 30))
corner.paste((255, 255, 255), (0, 0, 20, 40))
corner.save(pics / "split.png")
s1, notes, _sc = images.pixelate(pics / "split.png", 8, 8, [(200, 30, 30), (255, 255, 255)], None, "average", False, True)
check(any("No clear background" in n for n in notes) and all(c[3] == 255 for _, c in s1.getcolors(64)),
      "with no clear background nothing is cleared, and it says so")
Image.new("RGB", (1, 1), (9, 9, 9)).save(pics / "dot.png")
check(raises(lambda: images.pixelate(pics / "dot.png", 8, 8, None, None, "average", True, True), "background"),
      "an image that is all background is refused with a reason")
rp, _, _sc = images.pixelate(pics / "sprite.png", 48, 48, None, None, "centre", False, True)
check({c[:3] for _, c in rp.getcolors(64) if c[3]} <= {c[:3] for _, c in sprite.getcolors(64) if c[3]},
      "re-snapping pixel art without a palette keeps its own colours")

# regressions from the second review
import time as _t  # noqa: E402
outside = Path(tempfile.mkdtemp(prefix="studio-outside-")).resolve()
Image.new("RGB", (10, 10), (255, 0, 0)).save(outside / "red.png")
o = str(outside / "red.png")
tricks = {
    "a '>' in an earlier attribute": f'<image data-x=">" href="{o}" width="10" height="10"/>',
    "a decoy attribute first": f'<image data-href="ok.png" href="{o}" width="10" height="10"/>',
    "xlink:href and href together": f'<image xlink:href="blue.png" href="{o}" width="10" height="10"/>',
    "character entities": '<image href="' + o.replace("/", "&#47;") + '" width="10" height="10"/>',
    "inside a pattern": f'<defs><pattern id="p" width="10" height="10"><image href="{o}" width="10" height="10"/></pattern></defs>',
}
for label, body in tricks.items():
    f = pics / "trick.svg"
    f.write_text('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="10" height="10">'
                 + body + "</svg>")
    check(raises(lambda: images.open_image(f), "outside"), f"SVG link check holds against {label}")
(pics / "dtd.svg").write_text(f'<!DOCTYPE svg [<!ENTITY p "{o}">]><svg xmlns="http://www.w3.org/2000/svg" '
                              'width="10" height="10"><image href="&p;" width="10" height="10"/></svg>')
check(raises(lambda: images.open_image(pics / "dtd.svg"), "doctype"), "an SVG with entity declarations is refused")
(pics / "slow.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg">' + "<image a " * 40000)
t0 = _t.time()
check(raises(lambda: images.open_image(pics / "slow.svg")) and _t.time() - t0 < 3, "a malformed SVG is refused quickly")
(pics / "tall.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="1" height="200000"><rect width="1" height="200000"/></svg>')
check(raises(lambda: images.open_image(pics / "tall.svg"), "thin"), "a very tall, thin SVG is refused without a huge render")
(pics / "tall2.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="1000"><rect width="100" height="1000" fill="#F00"/></svg>')
check(images.open_image(pics / "tall2.svg").size == (205, 2048), "a tall SVG fits 2048 on its long side")
(pics / "flat.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" shape-rendering="crispEdges">'
                               '<rect width="16" height="16" fill="#FFFFFF"/><rect x="4" y="4" width="8" height="8" fill="#4A2338"/></svg>')
fl, _, _sc = images.pixelate(pics / "flat.svg", 8, 8, None, None, "centre", True, True)
check(fl.getpixel((4, 4))[:3] == (0x4A, 0x23, 0x38), "a flat SVG can be snapped without a palette")
import random as _r  # noqa: E402
rr = _r.Random(3)
noisy_bg = Image.new("RGB", (200, 200))
noisy_bg.putdata([tuple(250 + rr.randint(-2, 2) for _ in range(3)) for _ in range(200 * 200)])
noisy_bg.paste((200, 30, 30), (60, 60, 140, 140))
noisy_bg.save(pics / "noisybg.png")
nb, notes, _sc = images.pixelate(pics / "noisybg.png", 16, 16, [(200, 30, 30), (250, 250, 250)], None, "average", True, True, 2)
check(not notes and nb.getpixel((0, 0))[3] == 0 and nb.getpixel((8, 8))[:3] == (200, 30, 30),
      "a generated sprite on a slightly noisy background is trimmed and cleared")
k16 = Image.new("I;16", (10, 10), 40000)
k16.paste(1000, (3, 3, 7, 7))
k16.save(pics / "k16.png", transparency=40000)
check(images.to_srgb(Image.open(pics / "k16.png")).getpixel((0, 0))[3] == 0, "a 16-bit grayscale colour key becomes transparency")

# ---------------------------------------------------------------- after the Gulp test
# a painting-like scene: mostly greens with a small pink flower; the accent must survive a 6-colour palette
scene = Image.new("RGB", (400, 300), (60, 120, 70))
_D.Draw(scene).rectangle((0, 150, 400, 300), fill=(40, 90, 60))
_D.Draw(scene).rectangle((0, 0, 400, 60), fill=(150, 200, 170))
_D.Draw(scene).ellipse((300, 100, 312, 112), fill=(240, 110, 170))
scene = scene.filter(__import__("PIL.ImageFilter", fromlist=["x"]).GaussianBlur(2))
scene = Image.blend(scene, Image.merge("RGB", [Image.effect_noise((400, 300), 20)] * 3), 0.08)  # a painting's grain
scene.save(pics / "scene.png")
sp = images.palette_of(pics / "scene.png", colours=6)
check(any(c[0] > 180 and c[1] < 150 for c in sp), f"a small pink accent survives a 6-colour palette from a painting ({sp})")
union = images.palette_from_images([pics / "sprite.png", pics / "scene.png"], colours=4)
check(union[:3] == images.palette_of(pics / "sprite.png")[:3] and len(union) == len(set(union)),
      "palettes from several references are joined in order without repeats")

# generated-style pixel art: 46 blocks across at 20 px per block, a one-block outline round a body
blk = Image.new("RGB", (46, 30), (237, 230, 218))
d = _D.Draw(blk)
d.rectangle((4, 8, 40, 22), fill=(0x4A, 0x23, 0x38))
d.rectangle((5, 9, 39, 21), fill=(0xB4, 0x9A, 0x72))
d.rectangle((8, 11, 9, 12), fill=(0x33, 0x20, 0x3B))
big = blk.resize((920, 600), Image.NEAREST)
big.save(pics / "blocks.png")
gpal = [(0x4A, 0x23, 0x38), (0xB4, 0x9A, 0x72), (0x33, 0x20, 0x3B), (0x7E, 0x5E, 0x55), (0x8E, 0x73, 0x58)]  # with in-between browns
maj, _, _ = images.pixelate(pics / "blocks.png", 24, 24, gpal, None, "majority", True, True, 1)
avg, _, _ = images.pixelate(pics / "blocks.png", 24, 24, gpal, None, "average", True, True, 1)
def count(im, c):
    return sum(1 for px in im.getdata() if px[3] and px[:3] == c)
check(count(maj, gpal[0]) > count(avg, gpal[0]), f"majority keeps more of a one-block outline than average "
      f"({count(maj, gpal[0])} vs {count(avg, gpal[0])} outline cells)")
check(all(px[3] == 0 for px in [maj.getpixel((0, 0)), maj.getpixel((23, 23))]), "majority clears the background")

# a background pocket inside the shape, with a background colour that is not in the palette
ring = Image.new("RGB", (200, 200), (237, 230, 218))
_D.Draw(ring).rectangle((20, 20, 180, 180), fill=(0x4A, 0x23, 0x38))
_D.Draw(ring).rectangle((80, 80, 120, 120), fill=(237, 230, 218))
ring.save(pics / "ring.png")
for meth in ("average", "centre", "majority"):
    rg, _, _ = images.pixelate(pics / "ring.png", 10, 10, [(0x4A, 0x23, 0x38), (255, 255, 255)], None, meth, True, True)
    check(rg.getpixel((5, 5))[3] == 0, f"{meth}: a background pocket inside the shape is cleared when its colour is not in the palette")

# one scale across a set keeps relative sizes
Image.new("RGB", (400, 200), (255, 255, 255)).save(pics / "wide.png")
w1 = Image.new("RGB", (400, 200), (255, 255, 255)); _D.Draw(w1).rectangle((0, 50, 399, 150), fill=(10, 10, 10)); w1.save(pics / "big.png")
w2 = Image.new("RGB", (400, 200), (255, 255, 255)); _D.Draw(w2).rectangle((100, 80, 299, 120), fill=(10, 10, 10)); w2.save(pics / "small.png")
b1, _, sc = images.pixelate(pics / "big.png", 24, 24, [(10, 10, 10)], None, "average", True, True)
b2, _, _ = images.pixelate(pics / "small.png", 24, 24, [(10, 10, 10)], None, "average", True, True, scale=sc)
check(b1.getbbox()[2] - b1.getbbox()[0] == 24 and 11 <= b2.getbbox()[2] - b2.getbbox()[0] <= 13,
      f"with a shared scale a half-width subject comes out half as wide ({b1.getbbox()}, {b2.getbbox()}, scale {sc})")
check(raises(lambda: images.pixelate(pics / "big.png", 24, 24, [(10, 10, 10)], None, "average", True, True, scale=2), "scale"),
      "a scale that does not fit the grid is refused with the cells it needs")

# despeckle and outline
spk = Image.new("RGBA", (12, 12), (0, 0, 0, 0))
for x in range(2, 10):
    for y in range(2, 10):
        spk.putpixel((x, y), (200, 30, 30, 255))
spk.putpixel((5, 5), (30, 30, 200, 255))
spk.save(pics / "speck.png")
ds, _, _ = images.pixelate(pics / "speck.png", 12, 12, None, None, "centre", False, True, despeckle=True)
check(ds.getpixel((5, 5))[:3] == (200, 30, 30), "despeckle replaces a lone cell")
ol, _, _ = images.pixelate(pics / "speck.png", 12, 12, [(200, 30, 30), (30, 30, 200)], None, "centre", False, True,
                           outline=(0x4A, 0x23, 0x38))
check(ol.getpixel((1, 5))[:3] == (0x4A, 0x23, 0x38) and ol.getpixel((0, 5))[3] == 0, "outline adds one ring of cells")

# published input limits: enlarge a thin strip to the minimum side, refuse a shape that cannot fit
strip = Image.new("RGB", (1790, 146), (100, 150, 120))
fitted = images.fit_limits(strip, 256, 16, "strip.png")
check(256 <= min(fitted.size) <= 300 and fitted.width * fitted.height <= 16_000_000, f"a thin strip is enlarged to the model's minimum ({fitted.size})")
check(raises(lambda: images.fit_limits(Image.new("RGB", (2000, 100)), 256, 0.3, "x.png"), "too long and thin"),
      "a shape that cannot meet both limits is refused by name")

# per-slot briefs and rubric
gp = HOME / "work/groups"
(gp / "brief").mkdir(parents=True)
(gp / "brief/style.md").write_text("Painted look.")
(gp / "brief/pixel.md").write_text("Pixel look.")
(gp / "project.toml").write_text('name = "groups"\nslots = ["c01-concept", "a01-sprite"]\nbriefs = ["brief/style.md"]\n'
                                 '[[groups]]\nslots = ["a01-*"]\nbriefs = ["brief/pixel.md"]\nreplace_briefs = true\n'
                                 'rubric_profile = "illustration"\n[[groups]]\nslots = ["zz-*"]\n')
gproj = projects.load_project(gp)
check([t for t, _ in gproj.for_slot("c01-concept").brief_blocks(False)] == ["Style"]
      and [b for _, b in gproj.for_slot("a01-sprite").brief_blocks(False)] == ["Pixel look."]
      and gproj.for_slot("a01-sprite").rubric_profile == "illustration" and gproj.rubric_profile == "general",
      "a slot group replaces the briefs and rubric for its slots only")
check(any("zz-*" in x for x in gproj.problems), "a group whose slots match nothing is reported")

# regressions from the review of the queue build
sp12 = Image.new("RGBA", (12, 12), (0, 0, 0, 0))
for x in range(2, 10):
    for y in range(2, 10):
        sp12.putpixel((x, y), (200, 30, 30, 255))
sp12.save(pics / "sp12.png")
up, _, _ = images.pixelate(pics / "sp12.png", 32, 32, [(200, 30, 30)], None, "majority", False, True)
check(sum(1 for px in up.getdata() if px[3]) == 32 * 32 * 64 // 144 or sum(1 for px in up.getdata() if px[3]) > 400,
      f"majority enlarging a small sprite leaves no holes ({sum(1 for px in up.getdata() if px[3])} opaque cells)")
diag = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
for k in range(16):
    diag.putpixel((k, k), (0x4A, 0x23, 0x38, 255))
diag.save(pics / "diag.png")
dd, _, _ = images.pixelate(pics / "diag.png", 16, 16, None, None, "centre", False, True, despeckle=True)
check(sum(1 for px in dd.getdata() if px[3]) == 16, "despeckle keeps a one-cell diagonal line")
disc = Image.new("RGB", (200, 200), (255, 255, 255))
_D.Draw(disc).ellipse((20, 20, 180, 180), fill=(200, 30, 30))
_D.Draw(disc).ellipse((60, 60, 80, 80), fill=(255, 255, 255))
disc.save(pics / "disc.png")
for meth in ("average", "majority"):
    dk, _, _ = images.pixelate(pics / "disc.png", 20, 20, None, None, meth, True, True)
    check(dk.getpixel((6, 6))[3] == 255 and dk.getpixel((6, 6))[:3] == (255, 255, 255),
          f"{meth} with no palette keeps a white highlight inside the subject")
big, _, sc1 = images.pixelate(pics / "big.png", 24, 24, [(10, 10, 10)], None, "average", True, True)
again, _, sc2 = images.pixelate(pics / "big.png", 24, 24, [(10, 10, 10)], None, "average", True, True, scale=sc1)
check(big.getbbox() == again.getbbox(), f"the reported scale reproduces the same cells ({sc1}, {big.getbbox()} vs {again.getbbox()})")

from studio import review_page as rpage  # noqa: E402
cells = [{"row": 0, "col": f"m{k}", "id": f"x{k}", "file": str(pics / "sprite.png"), "caption": None, "meta": "", "review": None}
         for k in range(8)] + [{"row": 1, "col": "m0", "id": "y0", "file": str(pics / "sprite.png"),
                                "caption": "<!--<script>", "meta": "", "review": None}]
pg = rpage.build(HOME / "page1", "Title with __DATA__ in it", "sub", ["Same label", "Same label"], cells)
html_text = Path(pg["page"]).read_text()
check(len(pg["codes"]) == 9 and {"A1", "A6", "B1", "B2", "C1"} <= set(pg["codes"]),
      f"two rows with the same label stay separate, and a row wider than six wraps ({sorted(pg['codes'])})")
check("<!--" not in html_text.split('id="data"')[1].split("</script>")[0] and html_text.count("<script") == 2,
      "text in captions cannot break out of the page data")
check(html_text.count("__DATA__") == 2 and "<title>Title with __DATA__ in it</title>" in html_text
      and json.loads(html_text.split('type="application/json">')[1].split("</script>")[0])["cells"][0]["code"] == "A1",
      "a title containing the data marker does not swallow the data")
check(all(Path(f).exists() for f in pg["files"].values()) and len(html_text) < 60_000,
      f"images are separate files and the page itself stays small ({len(html_text) // 1024} KB)")
check(rpage.doc_id("rex/front photo é") == "rex~2Ffront~20photo~20~C3~A9", f"ids map to valid document ids ({rpage.doc_id('rex/front photo é')})")
check(raises(lambda: rpage.layout([f"r{i}" for i in range(27)], [{"row": i, "col": "1", "id": str(i), "file": ""} for i in range(27)]), "26 rows"),
      "more than 26 rows is refused")
check(review.is_independent("independent subagent, fresh context") and not review.is_independent("main-conversation self check (not fully independent)")
      and not review.is_independent("not fully independent"), "independence wording with hyphens and qualifiers is read correctly")

# second verification round
check(not review.is_independent("isn't independent") and not review.is_independent("wasn\u2019t independent")
      and review.is_independent("independent reviewer (not the main conversation)")
      and review.is_independent("independent subagent; did not see the main conversation")
      and not review.is_independent("main conversation (made these images), not independent"),
      "independence: negations with apostrophes, and reviewers that say they are not the main conversation")
long_id = "/Users/someone/Library/Mobile Documents/" + "a" * 200 + "/Rex on the porch (2).png"
check(rpage.doc_id(long_id).startswith("h~") and len(rpage.doc_id(long_id)) <= 200 and rpage.doc_id("..").startswith("h~"),
      "ids too long or reserved for a document id are hashed")
huge = Image.new("RGB", (8192, 4096), (255, 255, 255))
_D.Draw(huge).rectangle((1024, 1024, 7168, 3072), fill=(10, 10, 10))
huge.save(pics / "huge.png")
hb, _, hsc = images.pixelate(pics / "huge.png", 64, 64, [(10, 10, 10)], None, "average", True, True)
check(abs(hsc - 6144 / 64) < 0.2, f"scale is counted in pixels of the original file, even above 4096 px ({hsc})")
two, _, _ = images.pixelate(pics / "disc.png", 20, 20, None, 2, "average", True, True)
check(len({px[:3] for px in two.getdata() if px[3]}) <= 2, "colours=2 means two colours, the background included")
img, info = images.crop(pics / "sprite.png", None, 768)
check(info["shown_at_percent"] == 1600 and Image.open(io.BytesIO(img.data)).size == (768, 768),
      "inspecting a 48 px sprite shows it at 16x as exact blocks")
check("illustration" in review.PROFILES and "palette" in review.PROFILES["illustration"].lower(),
      "the illustration rubric exists and checks the palette")

# ---------------------------------------------------------------- camera file names
cam = HOME / "camproj"
(cam / "refs" / "bases").mkdir(parents=True)
Image.new("RGB", (600, 600), (150, 100, 80)).save(cam / "refs" / "bases" / "_DSC2669.jpg")
(cam / "project.toml").write_text('name = "camproj"\n')
cp = projects.load_project(cam)
r = library.resolve("_dsc2669", cp.collection(), cam, lambda _x: None)
check(r.id == "_dsc2669" and r.path.name == "_DSC2669.jpg", "a camera file such as _DSC2669.jpg resolves by its id")

# ---------------------------------------------------------------- upscalers
ups = {k: m for k, m in models.load_models().items() if m.is_upscaler}
check({"topaz", "bria", "recraft-crisp", "clarity-pro"} <= set(ups),
      f"upscaler entries load as kind upscale ({', '.join(ups)})")
check(all(m.behaviour in ("faithful", "generative") for m in ups.values()), "every upscaler says faithful or generative")
tz, cl, rc = ups["topaz"], ups["clarity-pro"], ups["recraft-crisp"]
# a stand-in with a 17 MP output limit and no published price (the retired google/upscaler entry had these)
gu = models.Model(key="limited", slug="test/limited-upscaler", kind="upscale", behaviour="faithful",
                  images_field="image", images_kind="single", images_max=1, scale_field="upscale_factor",
                  scale_map={"2": "x2", "4": "x4"}, max_output_mp=17)
check(raises(lambda: models.build_inputs(tz, "x", 1, "1:1", "1k", None, 1, None, None), "upscaler"),
      "generate and edit refuse an upscaler")
f, v, n = models.pick_scale(tz, 2475 / 2048, 2048, 2048)
check(f == 2 and v == "2x" and n, f"2048 to 2475 picks topaz 2x and says it resamples ({f}, {v})")
f, v, _ = models.pick_scale(tz, 2475 / 1024, 1024, 1024)
check(f == 4 and v == "4x", "1024 to 2475 needs more than 2x, so 4x")
check(raises(lambda: models.pick_scale(gu, 2.5, 2048, 2048), "17 MP"),
      "an output limit is respected: a 17 MP upscaler cannot go past it")
f, v, _ = models.pick_scale(gu, 1.2, 2048, 2048)
check(f == 2 and v == "x2", "its 2x still fits 17 MP at 2048 px")
f, v, n = models.pick_scale(rc, 1.2, 2048, 2048)
check(f is None and v is None and n, "a model with no factor field chooses its own")
run, _ = models.upscale_input(tz, "2x", None, None, None)
check(run == {"output_format": "png", "face_enhancement": False, "upscale_factor": "2x", "enhance_model": "High Fidelity V2"},
      f"topaz input: fixed fields, factor and default mode ({run})")
check(raises(lambda: models.upscale_input(tz, "2x", "Sharpest", None, None), "modes"), "an unknown mode is refused")
check(raises(lambda: models.upscale_input(tz, "2x", None, -2, None), "no creativity"),
      "creativity is refused where the model has none")
check(raises(lambda: models.upscale_input(cl, 2, None, -11, None), "-10"), "creativity outside its range is refused")
check(raises(lambda: models.upscale_input(cl, 2, None, None, {"scale_factor": 16}), "upscale tool"),
      "extra cannot set the factor behind the guards")
check(models.upscale_cost(tz, 4096, 4096) == 0.05 and models.upscale_cost(tz, 6144, 6144) == 0.10,
      "topaz price from its output-size table (16.8 MP $0.05, 37.7 MP $0.10)")
check(models.upscale_cost(cl, 4096, 4096) == round(0.03 * 4096 * 4096 / 1e6, 3) and models.upscale_cost(cl, 100, 100) == 0.03,
      "clarity price per output megapixel with its minimum")
check(models.upscale_cost(gu, 4096, 4096) is None and models.upscale_cost(tz, None, None) is None,
      "unknown prices stay unknown")
check(models.check_entry(tz, {"image": {"type": "string"}, "upscale_factor": {"enum": ["None", "2x", "4x", "6x"]},
                              "enhance_model": {"enum": tz.mode_values}, "output_format": {"enum": ["jpg", "png"]},
                              "face_enhancement": {"type": "boolean"}}) == [],
      "an upscaler entry passes against a matching schema")
probs = models.check_entry(tz, {"image": {"type": "string"}, "upscale_factor": {"enum": ["2x", "4x"]},
                                "enhance_model": {"enum": tz.mode_values}, "output_format": {"enum": ["jpg"]}})
check(any("6x" in x for x in probs) and any("png" in x for x in probs) and any("face_enhancement" in x for x in probs),
      f"a mismatched upscaler entry names each problem ({probs})")
check(tz.summary()["kind"] == "upscale" and tz.summary()["factors"] == [2.0, 4.0, 6.0], "list_models describes upscalers")

(pr / "project.toml").write_text('name = "projx"\n[print]\nwidth_in = 8\nheight_in = 8\nbleed_in = 0.125\n')
pp = projects.load_project(pr)
check(pp.print_px() == (2475, 2475) and pp.print_spec["dpi"] == 300, f"8 x 8 in with 0.125 in bleed at 300 dpi is 2475 px ({pp.print_px()})")
(pr / "project.toml").write_text('name = "projx"\n[print]\nwidth_in = 8\n')
pp = projects.load_project(pr)
check(pp.print_px() is None and any("[print]" in x for x in pp.problems), "an incomplete [print] is reported, not used")

src = pics / "fit-src.png"
Image.new("RGBA", (1000, 1000), (200, 120, 90, 255)).save(src)
data, cut = images.fit_exact(src, (2475, 2475), 300, "light", "AI-generated test note")
fit = Image.open(io.BytesIO(data))
check(fit.size == (2475, 2475) and fit.mode == "RGB" and round(fit.info.get("dpi", (0, 0))[0]) == 300
      and fit.info.get("icc_profile") and "AI-generated" in fit.info.get("Description", "") and cut == {"width": 0, "height": 0},
      "the fitted copy is exact size, RGB, 300 dpi, sRGB profile embedded, with an AI note")
wide = pics / "wide.png"
im4 = Image.new("RGB", (1000, 1250), (0, 0, 0))
im4.paste((255, 255, 255), (0, 0, 1000, 10))  # a white band along the top edge
im4.save(wide)
data, cut = images.fit_exact(wide, (2475, 3075), None, "none")
fit = Image.open(io.BytesIO(data))
check(fit.size == (2475, 3075) and cut["height"] == 19 and cut["width"] == 0,
      f"a slightly different shape is trimmed evenly, never stretched (8x10 in with bleed from 4:5: {cut})")
small = pics / "small.jpg"
Image.new("RGB", (300, 200), (120, 140, 160)).save(small, quality=90)
b, name, ctype, size = images.prepare_input(small, True, "#FFFFFF", exact=True)
check(size == (300, 200) and ctype == "image/jpeg", "an upscaler's source goes at its own size; a JPEG stays JPEG")
check(raises(lambda: images.prepare_input(src, True, "#FFFFFF", exact=True, max_bytes=100), "MB"),
      "a source over a model's file-size limit is refused, not shrunk")
check(raises(lambda: models.pick_scale(tz, 6, 3500, 3500), "150 MP"),
      "results are capped at 150 MP, even where the model allows more")
run, nts = models.upscale_input(tz, "2x", None, None, {"face_enhancement": True})
check(run["face_enhancement"] is True and any("generative" in n for n in nts), "extra that makes topaz repaint is warned about")
check(raises(lambda: models.upscale_input(tz, "2x", None, None, {"enhance_model": "CGI"}), "mode"),
      "extra cannot set the mode behind the tool's checks")
check(raises(lambda: images.fit_exact(src, (10, 10), None, "heavy"), "none or light"), "unknown sharpening is refused")

# ---------------------------------------------------------------- billing and retired models
import asyncio as _aio  # noqa: E402
import httpx as _hx  # noqa: E402
from studio.adapters import replicate as _rep  # noqa: E402
from studio.adapters import Permanent as _Perm  # noqa: E402

def _create_with(status, body):
    async def go():
        transport = _hx.MockTransport(lambda req: _hx.Response(status, json=body))
        async with _hx.AsyncClient(transport=transport) as c:
            old = _rep.TOKEN
            _rep.TOKEN = "r8_test"
            try:
                return await _rep.ReplicateAdapter().create(c, "openai/gpt-image-2.5-sunburst", {"prompt": "x"})
            finally:
                _rep.TOKEN = old
    return _aio.run(go())

try:
    _create_with(402, {"detail": "You have insufficient credit"})
    check(False, "a 402 is refused")
except _Perm as e:
    msg = str(e)
    check("402 Payment Required" in msg and "flux-dev" in msg and "account/billing" in msg and "insufficient credit" in msg,
          "a 402 names the cause, the free models, the billing page and Replicate's own words")
try:
    _create_with(410, {"detail": "Gone"})
    check(False, "a 410 is refused")
except _Perm as e:
    check("410 Gone" in str(e) and "retired" in str(e), "a 410 says the model is retired")
ms = models.load_models()
check(ms["flux-dev"].free_trial and not ms["sunburst"].free_trial and "flux-dev" in models.free_trial_models()
      and "imagen-4" not in ms, "free models are flagged; imagen-4 (retired) is gone")
check("May have been free" in models.cost_note(ms["flux-dev"], None)
      and "estimate" in models.cost_note(ms["krea-3"], 0.05)
      and "unknown" in models.cost_note(ms["sunburst"], None), "cost notes say what an estimate means")
check(ms["topaz"].summary()["free_trial"] and ms["flux-dev"].summary()["free_trial"], "list_models marks free models")

# ---------------------------------------------------------------- GPT Image 2.6 and options set through extra
for _k in ("sunburst-2.6", "flare-2.6"):
    _m = ms[_k]
    check(_m.summary()["options_via_extra"] == {"complexity": ["low", "medium", "high"]}
          and _m.slug == f"openai/gpt-image-2.6-{_k.split('-')[0]}" and not _m.is_deprecated,
          f"{_k} loads with complexity listed as an option set through extra")
_sch = {"prompt": {"type": "string"}, "input_images": {"type": "array"},
        "aspect_ratio": {"enum": ["auto"] + sorted(set(ms["flare-2.6"].size_table.values()))},
        "quality": {"enum": ["low", "medium", "high", "xhigh", "max", "auto"]},
        "complexity": {"enum": ["low", "medium", "high"]}, "background": {"enum": ["auto", "transparent", "opaque"]},
        "number_of_images": {"type": "integer"}, "output_format": {"enum": ["webp", "png", "jpeg", "gif"]},
        "openai_api_key": {"type": "string"}}
check(models.check_entry(ms["flare-2.6"], _sch) == [], "flare-2.6 matches a schema like its published one")
_sch2 = dict(_sch, complexity={"enum": ["low", "high"]})
check(any("medium" in x for x in models.check_entry(ms["flare-2.6"], _sch2)),
      "the check probes each option value and reports one the schema lacks")
_runs, _ = models.build_inputs(ms["sunburst-2.6"], "x", 0, "1:1", "1k", "low", 1, None, {"complexity": "low"}, False)
check(_runs[0].get("complexity") == "low" and _runs[0]["aspect_ratio"] == "1024x1024",
      "complexity passes through extra")
check(ms["sunburst-2.6"].summary()["options_via_extra"] is not None
      and ms["sunburst"].summary()["options_via_extra"] is None, "models without options show options_via_extra: null")
check(raises(lambda: models.build_inputs(ms["flare-2.6"], "x", 0, "1:1", "1k", "low", 1, None,
                                         {"complexity": "extreme"}, False), "complexity", "low, medium, high"),
      "an option value outside its list is refused before anything is sent")
check(raises(lambda: models.build_inputs(ms["flare-2.6"], "x", 0, "1:1", "1k", "low", 1, None,
                                         {"output_format": "svg"}, False), "output_format", "cannot change"),
      "extra cannot change a fixed value such as output_format (an SVG or GIF could not be saved)")
_r, _ = models.build_inputs(ms["flare-2.6"], "x", 0, "1:1", "1k", "low", 1, None, {"output_format": "png"}, False)
check(_r[0]["output_format"] == "png", "extra repeating a fixed value is fine")
_om = models.Model(key="om", slug="x/om", aspect_field="aspect_ratio", resolution_field="resolution",
                   resolution_map={"1k": "1K"}, quality_field="quality", quality_values=["low"],
                   options={"style": "abc", "quality": ["low"], "mood": ["calm", "loud"]})
_op = models.check_entry(_om, {"prompt": {"type": "string"}, "aspect_ratio": {"enum": ["1:1"]},
                               "resolution": {"enum": ["1K"]}, "quality": {"enum": ["low"]},
                               "mood": {"enum": ["calm"]}})
check(any("options.style must be a list" in x for x in _op) and any("options.quality" in x for x in _op)
      and any("loud" in x for x in _op) and not any("'a'" in x for x in _op),
      "the check refuses a non-list option and one image-studio already sets, and probes a model with no size table")

# ---------------------------------------------------------------- notes hold provider facts only
_own = [k for k, m in ms.items() for w in ("Measured", "measured", "Edit test", "in testing", "Not measured")
        if w in m.notes or w in m.label or w in m.deprecated]
check(not _own, "model notes, labels and deprecation reasons carry no results of our own tests"
      + (f" (found in {', '.join(sorted(set(_own)))})" if _own else ""))
check("notes" in ms["sunburst"].summary() and "measured" not in ms["sunburst"].summary(),
      "list_models shows notes, not measured")

# ---------------------------------------------------------------- deprecated models
for _k, _m in ms.items():
    if _m.replaced_by:
        _r = ms.get(_m.replaced_by)
        check(_r is not None and not _r.is_deprecated and _r.kind == _m.kind and _m.deprecated,
              f"{_k} is replaced by a current {_m.kind} model and says why")
check(ms["gpt-image-2"].replaced_by == "flare" and ms["gpt-image-2"].is_deprecated
      and not ms["flare"].is_deprecated and not ms["nano-banana-pro"].is_deprecated,
      "gpt-image-2 is deprecated in favour of flare; flare and nano-banana-pro are not")
_d = ms["gpt-image-2"].summary()["deprecated"]
check(_d and _d["replaced_by"] == "flare" and "use flare instead" in _d["advice"] and "names it" in _d["advice"],
      "list_models marks a deprecated model with its replacement and the advice not to suggest it")
_fd = models.Model(key="fd", slug="x/fd", free_trial=True, replaced_by="flare")
check(_fd.summary()["free_trial"] is None, "a deprecated model is not offered as free")
check(ms["flare"].summary()["deprecated"] is None and ms["topaz"].summary()["deprecated"] is None,
      "current models and upscalers carry deprecated: null")
_order = [m.is_deprecated for m in ms.values()]
check(_order == sorted(_order), "deprecated models are listed after every current model")
check(models.get_model("gpt-image-2", "sunburst").key == "gpt-image-2"
      and models.get_model("openai/gpt-image-2", "sunburst").key == "gpt-image-2",
      "a deprecated model still runs when named, by key or slug")
_w = {c: models.deprecation_warning(ms["gpt-image-2"], c) for c in ("named", "default", "source", "project")}
check(all("gpt-image-2 is deprecated" in w and "flare replaces it" in w for w in _w.values())
      and "asked for by name" in _w["named"] and "changing default_model to flare" in _w["default"]
      and "server's own default" in _w["default"] and "model='flare'" in _w["source"]
      and "setting default_model to flare" in _w["project"],
      "a run on a deprecated model warns, naming the replacement and why it ran")
check("changing default_upscaler" in models.deprecation_warning(ms["gpt-image-2"], "default", "default_upscaler"),
      "an upscale on a deprecated default names default_upscaler")
_m, _n = models.choose_model("gpt-image-2", None, "sunburst")
check(_m.key == "gpt-image-2" and "asked for by name" in _n, "a named deprecated model runs, with a warning")
_m, _n = models.choose_model(None, "gpt-image-2", "sunburst")
check(_m.key == "flare" and "uses flare" in _n and "model='gpt-image-2'" in _n,
      "an edit of a deprecated model's image uses the replacement and says how to keep the original")
_m, _n = models.choose_model(None, "openai/gpt-image-2", "sunburst")
check(_m.key == "flare", "a source recorded by slug is replaced too")
_m, _n = models.choose_model(None, None, "gpt-image-2")
check(_m.key == "gpt-image-2" and "default" in _n, "a deprecated default runs, with a warning to change it")
_m, _n = models.choose_model(None, "nano-banana-2", "sunburst")
check(_m.key == "nano-banana-2" and _n is None, "an edit keeps a current source model, with no warning")
check(models.deprecation_warning(ms["flare"]) is None, "a current model runs without a deprecation warning")
_old_file = models.MODELS_FILE
_tmp_models = HOME / "models-deprecated.toml"
_tmp_models.write_text('''[old]
slug = "x/old"
deprecated = "Retired upstream."
[older]
slug = "x/older"
replaced_by = "missing"
''', encoding="utf-8")
models.MODELS_FILE = _tmp_models
try:
    _tm = models.load_models()
    check(_tm["old"].is_deprecated and _tm["old"].replaced_by == ""
          and "use another model" in _tm["old"].summary()["deprecated"]["advice"]
          and "flare" not in (models.deprecation_warning(_tm["old"], "source") or "x")
          and "pass another model" in models.deprecation_warning(_tm["old"], "source"),
          "a model deprecated with no replacement is marked and still loads")
    check(_tm["older"].is_deprecated and _tm["older"].replaced_by == ""
          and "missing" not in _tm["older"].summary()["deprecated"]["advice"],
          "a replaced_by naming an unknown model is dropped (and logged), never suggested")
    check(models.choose_model(None, "older", "old")[0].key == "older",
          "an edit of a deprecated model with no replacement keeps it, with a warning")
finally:
    models.MODELS_FILE = _old_file

# ---------------------------------------------------------------- trace
from studio import trace as _tr  # noqa: E402
check(_tr.bbox("M10,20c5,0,10,5,10,10l-30,0z") == (-10.0, 20.0, 20.0, 30.0),
      "a path's box follows relative curves and lines")
check(_tr.bbox("M0,0L10,0 10,10H-5V-3") == (-5.0, -3.0, 10.0, 10.0),
      "numbers after a moveto and implicit repeats are lines; H and V move one axis")
check(_tr.bbox("m5,5 2,2c.5.5,1,1,1.5,1.5") == (5.0, 5.0, 8.5, 8.5),
      "packed decimals (.5.5) and a relative moveto with implicit lineto")
_rd = _tr._round("M1.26,-0.04c.87.4,10.0,3")
check([float(x) for x in re.findall(r"-?\d*\.?\d+", _rd)] == [1.3, 0.0, 0.9, 0.4, 10.0, 3.0],
      f"coordinates round to one decimal and keep their order ({_rd})")
for _raw, _want in [("M66.15-.04", [66.2, 0.0]), ("M10.96.5", [11.0, 0.5]), ("M5.5.04", [5.5, 0.0]),
                    ("c15.81,.32-1e1.5", [15.8, 0.3, -10.0, 0.5])]:
    _got = [float(x) for x in re.findall(r"-?\d*\.?\d+", _tr._round(_raw))]
    check(_got == _want, f"rounding never merges packed numbers: {_raw} -> {_tr._round(_raw)}")
check(_tr.bbox("M0,0C0,10,10,10,10,0S20,-10,20,0") == (0.0, -10.0, 20.0, 10.0),
      "S adds the reflected control point to the box")
_abox = _tr.bbox("M0,0A5,5,0,0,1,10,0")
check(_abox[1] <= -5 and _abox[0] <= 0 and _abox[2] >= 10, f"an arc's box holds its bulge ({_abox})")
check(raises(lambda: _tr.bbox("M0,0Z5,5"), "after Z"), "a number straight after Z is refused, not crashed on")
check(raises(lambda: _tr.check_groups({"title": [0]}, 3), "kept"), "the group name 'title' is kept for the SVG title")
check(raises(lambda: _tr.check_groups({}, 3), "empty"), "empty groups are refused")
check(raises(lambda: _tr.check_groups({"eyes": [True]}, 3), "whole numbers"), "a true/false path number is refused")
check(raises(lambda: _tr.check_groups({"eyes": ["p1"]}, 3), "whole numbers"), "a 'p1' string is refused with a hint")
check(raises(lambda: _tr.check_groups({"1eyes": [1]}, 3), "lower case"), "a name starting with a digit is refused")
_g, _rest = _tr.check_groups({"b": [2], "a": [0]}, 4)
check(_g == [("b", [2]), ("a", [0])] and _rest == [1, 3], "groups keep their order and the rest is listed")
_lines = Image.new("RGB", (200, 200), "white")
from PIL import ImageDraw as _ID  # noqa: E402
_ID.Draw(_lines).line([20, 100, 180, 100], fill="black", width=8)
_t = _tr.trace(_lines)
check(len(_t["paths"]) == 1 and _t["scale"] == 1.0 and abs(_t["paths"][0]["box"][2] - 160) <= 4,
      f"one line traces to one path of the right width ({_t['paths'][0]['box'] if _t['paths'] else None})")
_svg = _tr.raw_svg(_t, "lines")
_drawn = _tr.render(_svg, 200, 200)
check(_tr.match(_lines, _drawn, "lines", 140) < 0.01, "the traced line redraws over the source")
_face = Image.new("RGB", (600, 600), "white")
_fd = _ID.Draw(_face)
_fd.ellipse([60, 60, 540, 540], outline="black", width=9)
import random as _rnd  # noqa: E402
_rg = _rnd.Random(7)
for _k in range(60):  # many short curved strokes, like the wrinkles of a face drawing
    _x, _y = _rg.randint(90, 470), _rg.randint(90, 470)
    _fd.arc([_x, _y, _x + _rg.randint(20, 60), _y + _rg.randint(10, 40)], _rg.randint(0, 180), _rg.randint(200, 340),
            fill="black", width=_rg.randint(2, 6))
_fd.ellipse([210, 230, 247, 268], fill="black")
_ft = _tr.trace(_face)
_fr = _tr.raw_svg(_ft, "lines")
_fsv, _fvb = _tr.grouped_svg(_ft, "lines", [("all", list(range(len(_ft["paths"]))))], [], "t")
_counts = [(len(_tr._TOKEN.findall(p["d"])), len(_tr._TOKEN.findall(_tr._round(p["d"])))) for p in _ft["paths"]]
check(all(a == b for a, b in _counts), f"rounding keeps every path's token count on a real trace ({len(_counts)} paths)")
_fullvb = re.sub(r'viewBox="[^"]*"', 'viewBox="0 0 600 600"', _fsv, count=1)
_diff = _tr.match(_tr.on_white(_tr.render(_fr, 600, 600)), _tr.render(_fullvb, 600, 600), "lines", 128)
check(_diff < 0.005, f"the named SVG redraws the first pass ({_diff:.3%} differ)")
_big = Image.new("RGB", (5000, 2500), "white")
_ID.Draw(_big).ellipse([500, 500, 2000, 2000], outline="black", width=40)
_tb = _tr.trace(_big)
check(_tb["width"] == _tr.MAX_SIDE and _tb["scale"] < 1, "a source over 4096 px is traced scaled down")
_t["paths"].append({"d": "M-50,-50L-40,-40", "fill": None, "translate": None, "box": [-50, -50, 10, 10]})
_fsvg, _vb = _tr.grouped_svg(_t, "lines", [("line", [0])], [1], None)
check(_vb[0] >= -5 and _vb[1] >= -5, f"the crop never reaches outside the source canvas ({_vb})")
_photo = Image.effect_noise((256, 256), 60).convert("RGB")
check(_tr.tone_check(_photo)["mid_tone_share"] > 0.5 and _tr.tone_check(_lines)["mid_tone_share"] < 0.05,
      "a noisy image reads as mid-grey; line art does not")

# ---------------------------------------------------------------- unfilled extension settings
import subprocess as _sp  # noqa: E402
_r2 = _sp.run([sys.executable, "-c", "from studio import config; print(repr(config.TOKEN))"],
              cwd=str(Path(__file__).resolve().parent.parent), capture_output=True, text=True,
              env={**os.environ, "IMAGE_STUDIO_EXTENSION": "1", "REPLICATE_API_TOKEN": "${user_config.replicate_api_token}"})
check(_r2.stdout.strip() == "''", f"an unfilled placeholder token counts as no token ({_r2.stdout.strip()} {_r2.stderr[-200:]})")

# ---------------------------------------------------------------- guides
_r = _sp.run([sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "sync_guides.py"), "--check"],
             capture_output=True, text=True)
check(_r.returncode == 0, f"the plugin's skills match studio/guides ({_r.stdout.strip()})")
from studio import server as _srv  # noqa: E402
check("Start here" in (_srv.mcp.instructions or "") and "guide('setup')" in _srv.mcp.instructions,
      "the server instructions tell Claude to start with studio_info and the setup guide")
check(all(len(_srv.guide_text(n)) > 1000 for n in ("setup", "check", "workflows")), "every guide ships with the server")

print("\nALL PASSED" if not failed else "\nSOME CHECKS FAILED")
sys.exit(1 if failed else 0)
