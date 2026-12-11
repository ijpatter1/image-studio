"""Image handling: color conversion, inputs for upload, previews, contact sheets, crops and measurements."""

from __future__ import annotations

import io
import re
from pathlib import Path

from mcp.server.fastmcp.utilities.types import Image
from PIL import Image as PILImage
from PIL import ImageChops, ImageCms, ImageDraw, ImageFilter, ImageOps, ImageStat

from .config import MAX_INPUT_SIDE, log

try:  # iPhone photos
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover
    pass

PILImage.MAX_IMAGE_PIXELS = 200_000_000
SRGB = ImageCms.createProfile("sRGB")
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".tif", ".tiff", ".svg"}
SVG_SIDE = 2048            # SVGs are drawn at this long side
SMALL_SIDE = 512           # images smaller than this are enlarged before sending
PIXEL_ART_COLOURS = 64    # an image with at most this many colours is treated as pixel art
RAW_EXT = {".nef", ".cr2", ".cr3", ".arw", ".dng", ".raf", ".orf", ".rw2"}


def to_srgb(im: PILImage.Image) -> PILImage.Image:
    """Orient, handle 16-bit grayscale, convert embedded profiles (Display P3, Adobe RGB, CMYK) to sRGB."""
    im = ImageOps.exif_transpose(im)
    if im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
        key = im.info.get("transparency")
        wide = im.convert("I")
        im = wide.point(lambda v: v * (1 / 256)).convert("L")
        if isinstance(key, int):  # a 16-bit colour key: make it real transparency before the depth is reduced
            import numpy as np
            im.putalpha(PILImage.fromarray(np.where(np.asarray(wide) == key, 0, 255).astype(np.uint8), "L"))
            im = im.convert("RGBA")
    has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode in ("P", "L", "RGB") and "transparency" in im.info)
    target = "RGBA" if has_alpha else "RGB"
    if has_alpha and im.mode in ("L", "RGB"):  # a colour-key PNG: make the key colour really transparent
        im = im.convert("RGBA")
    icc = im.info.get("icc_profile")
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            base = im if im.mode in ("RGB", "RGBA", "CMYK", "L") else im.convert(target)
            out = ImageCms.profileToProfile(base, src, SRGB, outputMode="RGBA" if base.mode == "RGBA" else "RGB")
            return out if out.mode == target or not has_alpha else out.convert(target)
        except Exception as e:
            log.warning("color profile conversion skipped: %s", e)
    return im.convert(target)


def open_image(path: Path) -> PILImage.Image:
    if path.suffix.lower() in RAW_EXT:
        raise ValueError(f"{path.name} is a camera raw file. Develop it (white balance, exposure) and export an "
                         "8-bit JPEG or TIFF first; see the README's raw development step.")
    if path.suffix.lower() == ".svg":
        return render_svg(path)
    return PILImage.open(path)


def _check_svg_links(text: str, folder: Path) -> None:
    """Every file an SVG refers to is read by the renderer, so each must pass the same folder rules as any path.
    The SVG is parsed as XML (so entities and attribute order cannot hide a link); DTDs are refused outright."""
    import xml.etree.ElementTree as ET
    from .config import user_path
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise ValueError("SVG files with a DOCTYPE or entity declarations are not accepted; export the SVG without one.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"not a readable SVG ({e}).")
    for el in root.iter():
        for name, value in el.attrib.items():
            if name.rsplit("}", 1)[-1].lower() != "href":
                continue
            href = value.strip()
            if not href or href.startswith(("data:", "#")):
                continue
            if re.match(r"^[a-z][a-z0-9+.-]*:", href, re.IGNORECASE) and not href.lower().startswith("file:"):
                continue  # http and other schemes are never fetched by the renderer
            if href.lower().startswith("file:"):
                from urllib.parse import unquote, urlparse
                href = unquote(urlparse(href).path)
            href = href.split("#", 1)[0]
            user_path(str(href if Path(href).is_absolute() else folder / href))


def render_svg(path: Path, side: int = SVG_SIDE) -> PILImage.Image:
    """Draw an SVG to fit a `side` x `side` square (transparent where the SVG has no fill)."""
    import resvg_py
    if path.stat().st_size > 20_000_000:
        raise ValueError(f"{path.name} is over 20 MB; export a PNG instead.")
    text = path.read_text(encoding="utf-8", errors="replace")
    _check_svg_links(text, path.parent)
    kw = {"svg_string": text, "resources_dir": str(path.parent)}
    # giving both width and height fits the drawing inside that box, whatever size the file declares
    first = PILImage.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(width=64, height=64, **kw))))
    w, h = first.size
    if not w or not h:
        raise ValueError(f"{path.name} has no drawable size.")
    if max(w, h) / min(w, h) > 20:
        raise ValueError(f"{path.name} is about {w}:{h}, too long and thin to use as an image.")
    return PILImage.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(width=side, height=side, **kw))))


def is_pixel_art(im: PILImage.Image) -> bool:
    """At most 64 distinct colours: drawn on a grid, so it is scaled with hard edges and sent as PNG. Photos
    (grayscale ones included) and anti-aliased drawings resized smoothly have far more. A flat logo with very few
    colours also counts, which only costs it blockier edges when a small copy is enlarged."""
    return im.convert("RGBA").getcolors(maxcolors=PIXEL_ART_COLOURS) is not None


def scale_up(im: PILImage.Image, target: int) -> PILImage.Image:
    """Enlarge a small image so its long side reaches `target`: whole-number steps with hard edges for pixel
    art (so each pixel becomes a crisp block), smooth for anything else."""
    if max(im.size) >= target:
        return im
    if is_pixel_art(im):
        k = max(1, -(-target // max(im.size)))
        return im.resize((im.width * k, im.height * k), PILImage.NEAREST)
    s = target / max(im.size)
    return im.resize((round(im.width * s), round(im.height * s)), PILImage.LANCZOS)


def flatten(im: PILImage.Image, background: str | None) -> PILImage.Image:
    """Put a transparent image on a plain colour (some models turn transparency black). None keeps alpha."""
    if background is None or im.mode != "RGBA":
        return im
    bg = PILImage.new("RGB", im.size, background)
    bg.paste(im, mask=im.split()[-1])
    return bg


def open_rgb(path: Path) -> PILImage.Image:
    im = to_srgb(open_image(path))
    if im.mode == "RGBA":
        bg = PILImage.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im


def image_size(path: Path) -> tuple[int, int]:
    with open_image(path) as im:
        return ImageOps.exif_transpose(im).size


def to_jpeg(im: PILImage.Image, quality: int = 78) -> Image:
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=quality)
    return Image(data=buf.getvalue(), format="jpeg")


def fit(im: PILImage.Image, side: int) -> PILImage.Image:
    """Shrink to fit `side`, or enlarge pixel art with hard edges so a 48 px sprite is visible."""
    if max(im.size) > side:
        im = im.copy()
        im.thumbnail((side, side))
        return im
    if max(im.size) * 2 <= side and is_pixel_art(im):
        k = side // max(im.size)
        return im.resize((im.width * k, im.height * k), PILImage.NEAREST)
    return im


def preview(path: Path, max_side: int = 768) -> Image:
    return to_jpeg(fit(open_rgb(path), max_side), 75)


def contact_sheet(items: list[tuple[str, Path]], width: int = 1024) -> Image | None:
    """Numbered thumbnails in a grid, so many images cost one preview."""
    items = [(label, p) for label, p in items if p and Path(p).exists()]
    if not items:
        return None
    n = len(items)
    cols = 1 if n == 1 else 2 if n <= 4 else 3 if n <= 9 else 4
    rows = -(-n // cols)
    tile = width // cols
    sheet = PILImage.new("RGB", (cols * tile, rows * tile), (245, 245, 245))
    draw = ImageDraw.Draw(sheet)
    for i, (label, path) in enumerate(items):
        try:
            im = fit(open_rgb(Path(path)), tile - 8)
        except Exception:
            continue
        x, y = (i % cols) * tile, (i // cols) * tile
        sheet.paste(im, (x + (tile - im.width) // 2, y + (tile - im.height) // 2))
        draw.rectangle([x + 4, y + 4, x + 4 + 7 * len(label) + 12, y + 24], fill=(0, 0, 0))
        draw.text((x + 9, y + 8), label, fill=(255, 255, 255))
    return to_jpeg(sheet, 75)


def fit_limits(im: PILImage.Image, min_side: int, max_mp: float, name: str) -> PILImage.Image:
    """Meet a model's published input limits: enlarge so the short side reaches min_side, reduce so the image
    stays under max_mp megapixels. Refuses a shape that cannot meet both (a long thin strip)."""
    pixel = is_pixel_art(im)
    if min_side and min(im.size) < min_side:
        k = min_side / min(im.size)
        k = float(-(-min_side // min(im.size))) if pixel else k
        im = im.resize((round(im.width * k), round(im.height * k)), PILImage.NEAREST if pixel else PILImage.LANCZOS)
    if max_mp and im.width * im.height > max_mp * 1_000_000:
        k = (max_mp * 1_000_000 / (im.width * im.height)) ** 0.5
        w, h = max(1, int(im.width * k)), max(1, int(im.height * k))
        if min_side and min(w, h) < min_side:
            raise ValueError(f"{name} is too long and thin for this model: it needs every input at least {min_side} px "
                             f"on its short side and at most {max_mp:g} MP. Crop it nearer to square, or use another model.")
        im = im.resize((w, h), PILImage.NEAREST if pixel else PILImage.LANCZOS)
    return im


def input_image(path: Path, full_size: bool, background: str | None, min_side: int = 0,
                max_mp: float = 0.0, exact: bool = False) -> PILImage.Image:
    """The image as sent to a model: sRGB; references downscaled to MAX_INPUT_SIDE (pixel art with hard edges);
    small images enlarged (pixel art in whole-number steps); the model's published size limits met;
    transparency flattened onto `background`."""
    im = to_srgb(open_image(path))
    if exact:  # an upscaler's source: sent at its own size, never enlarged or reduced here
        return flatten(im, background)
    if not full_size and MAX_INPUT_SIDE and max(im.size) > MAX_INPUT_SIDE:
        im = im.copy()
        im.thumbnail((MAX_INPUT_SIDE, MAX_INPUT_SIDE), PILImage.NEAREST if is_pixel_art(im) else PILImage.LANCZOS)
    im = scale_up(im, 2 * SMALL_SIDE) if max(im.size) < SMALL_SIDE else im
    im = fit_limits(im, min_side, max_mp, path.name)
    return flatten(im, background)


def prepare_input(path: Path, full_size: bool, background: str | None = "#FFFFFF", min_side: int = 0,
                  max_mp: float = 0.0, exact: bool = False, max_bytes: int = 0) -> tuple[bytes, str, str, tuple[int, int]]:
    """References: JPEG (PNG if transparent or pixel art, so edges stay exact).
    Generated images passed back in (edit sources, layouts): PNG at full size.
    exact (an upscaler's source): its own size; a JPEG source stays JPEG (quality 97) rather than growing into a
    PNG many times larger. max_bytes: a model's file-size limit; a PNG over it goes as JPEG, and a file still over
    it is refused rather than shrunk."""
    im = input_image(path, full_size, background, min_side, max_mp, exact)
    if exact:
        buf = io.BytesIO()
        jpeg_source = path.suffix.lower() in (".jpg", ".jpeg") and im.mode == "RGB"
        if not jpeg_source:
            im.save(buf, "PNG")
        if jpeg_source or (max_bytes and buf.tell() > max_bytes and im.mode == "RGB"):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=97)
        data = buf.getvalue()
        if max_bytes and len(data) > max_bytes:
            raise ValueError(f"{path.name} is {len(data) / 1e6:.1f} MB as sent; this model takes files up to "
                             f"{max_bytes / 1e6:g} MB. Choose another upscaler.")
        jpeg = data[:2] == b"\xff\xd8"
        return data, path.stem + (".jpg" if jpeg else ".png"), "image/jpeg" if jpeg else "image/png", im.size
    buf = io.BytesIO()
    if full_size or im.mode == "RGBA" or is_pixel_art(im):
        im.save(buf, "PNG")
        return buf.getvalue(), path.stem + ".png", "image/png", im.size
    im.save(buf, "JPEG", quality=92)
    return buf.getvalue(), path.stem + ".jpg", "image/jpeg", im.size


def crop(path: Path, region: list[float] | None, max_side: int) -> tuple[Image, dict]:
    """A region given as fractions [left, top, right, bottom], at native resolution unless larger than max_side."""
    im = open_rgb(path)
    w, h = im.size
    if region:
        if len(region) != 4 or not all(0 <= v <= 1 for v in region) or region[0] >= region[2] or region[1] >= region[3]:
            raise ValueError("region must be [left, top, right, bottom] as fractions between 0 and 1.")
        box = (int(region[0] * w), int(region[1] * h), int(region[2] * w), int(region[3] * h))
        im = im.crop(box)
    else:
        box = (0, 0, w, h)
    native = im.size
    scale = 1.0
    if max(im.size) > max_side:
        scale = max_side / max(im.size)
        im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), PILImage.LANCZOS)
    elif max(im.size) * 2 <= max_side and is_pixel_art(im):  # small pixel art: whole-number blocks, so pixels can be counted
        k = max_side // max(im.size)
        im, scale = im.resize((im.width * k, im.height * k), PILImage.NEAREST), float(k)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return Image(data=buf.getvalue(), format="png"), {"box_px": list(box), "crop_px": list(native),
                                                          "shown_at_percent": round(scale * 100)}
    return to_jpeg(im, 88), {"box_px": list(box), "crop_px": list(native), "shown_at_percent": round(scale * 100)}


def cover_crop(src: tuple[int, int], size: tuple[int, int]) -> dict:
    """Scaling src to cover size keeps its shape; this is what falls outside, in pixels of the result."""
    k = max(size[0] / src[0], size[1] / src[1])
    w, h = src[0] * k, src[1] * k
    return {"width": round(w - size[0]), "height": round(h - size[1])}


def fit_exact(path: Path, size: tuple[int, int], dpi: int | None = None, sharpen: str = "none",
              note: str = "") -> tuple[bytes, dict]:
    """A copy at exactly `size` px for a print or delivery size: scaled with Lanczos to cover the size and centred,
    so the shape is never stretched (what falls outside is reported, in px); sRGB with the profile embedded, the DPI
    written in, transparency flattened onto white, optional light output sharpening after resizing, and `note`
    written into the file's Description. The source is never changed."""
    if sharpen not in ("none", "light"):
        raise ValueError("sharpen is none or light.")
    im = flatten(to_srgb(open_image(path)), "#FFFFFF").convert("RGB")
    cropped = cover_crop(im.size, tuple(size))
    if im.size != tuple(size):
        im = ImageOps.fit(im, tuple(size), PILImage.LANCZOS, centering=(0.5, 0.5))
    if sharpen == "light":
        im = im.filter(ImageFilter.UnsharpMask(radius=1.0, percent=60, threshold=2))
    from PIL.PngImagePlugin import PngInfo
    meta = PngInfo()
    if note:
        meta.add_itxt("Description", note)
    meta.add_itxt("Software", "image-studio")
    buf = io.BytesIO()
    kw = {"icc_profile": ImageCms.ImageCmsProfile(SRGB).tobytes(), "pnginfo": meta}
    if dpi:
        kw["dpi"] = (dpi, dpi)
    im.save(buf, "PNG", **kw)
    return buf.getvalue(), cropped


def sharpness(path: Path) -> float:
    """Variance of the edge response on a 1024 px copy: higher is crisper. Comparable only between similar images."""
    im = open_rgb(path).convert("L")
    im.thumbnail((1024, 1024))
    edges = im.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128))
    return round(ImageStat.Stat(edges).var[0], 1)


def difference(a: Path, b: Path) -> tuple[dict, Image]:
    """How much image b differs from image a: mean difference raw and blurred (0-255), plus a heat map."""
    ia, ib = open_rgb(a).convert("RGB"), open_rgb(b).convert("RGB")
    if ia.size != ib.size:
        ib = ib.resize(ia.size, PILImage.LANCZOS)
    raw = ImageChops.difference(ia, ib).convert("L")
    blurred = ImageChops.difference(ia.filter(ImageFilter.GaussianBlur(6)),
                                    ib.filter(ImageFilter.GaussianBlur(6))).convert("L")
    stats = {
        "mean_difference": round(ImageStat.Stat(raw).mean[0], 2),
        "mean_difference_blurred": round(ImageStat.Stat(blurred).mean[0], 2),
        "share_of_pixels_changed_over_16": round(sum(raw.histogram()[17:]) / (ia.width * ia.height), 3),
        "mean_brightness_change": round(ImageStat.Stat(ib.convert("L")).mean[0] - ImageStat.Stat(ia.convert("L")).mean[0], 2),
    }
    heat = blurred.point(lambda v: min(255, v * 8)).convert("RGB")
    heat.thumbnail((768, 768))
    return stats, to_jpeg(heat, 80)


# ---------------------------------------------------------------- snapping art to a pixel grid

def hex_colour(c: str) -> tuple[int, int, int]:
    c = str(c).strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", c):
        raise ValueError(f"'{c}' is not a colour like #4A2338.")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _colours_of(im: PILImage.Image, limit: int) -> list[tuple[int, int, int]]:
    counts = im.convert("RGBA").getcolors(maxcolors=PIXEL_ART_COLOURS) or []
    colours = [c[:3] for n, c in sorted(counts, reverse=True) if c[3] >= 128]
    return list(dict.fromkeys(colours))[:limit]


def distinct_colours(im: PILImage.Image, k: int) -> list[tuple[int, int, int]]:
    """k colours that cover the visible image and stay distinct from each other. Every visible pixel is put in
    one of 512 colour bins (8 levels per channel; each colour is the mean of its pixels); bins smaller than 0.01% of the image are noise and dropped.
    Then colours are picked greedily by the square root of their area times the square of their distance from the colours
    already chosen, so a small accent (a flower in a green scene) survives where an area-only reduction drops it."""
    np = _np()
    a = np.asarray(im.convert("RGBA"))
    pts = a[..., :3][a[..., 3] >= 128].astype(np.int64)
    if not len(pts):
        return []
    bins = (pts[:, 0] // 32) * 64 + (pts[:, 1] // 32) * 8 + pts[:, 2] // 32
    counts = np.bincount(bins, minlength=512)
    sums = np.stack([np.bincount(bins, weights=pts[:, c], minlength=512) for c in range(3)], axis=1)
    keep = counts >= max(1, len(pts) * 0.0001)
    cand = sums[keep] / counts[keep][:, None]
    area = counts[keep].astype(np.float64)
    order = np.argsort(-area, kind="stable")
    cand, area = cand[order], area[order]
    chosen = [0]
    while len(chosen) < min(k, len(cand)):
        d = np.sqrt(((cand[:, None, :] - cand[chosen][None, :, :]) ** 2).sum(axis=2)).min(axis=1)
        score = np.sqrt(area) * d * d
        score[chosen] = -1
        far = d >= 12  # a near-copy of a chosen colour (grain, a bin boundary) is not a new colour
        if far.any():
            score[~far] = -1
        chosen.append(int(score.argmax()))
    return [tuple(int(round(v)) for v in cand[i]) for i in chosen]


def palette_of(path: Path, limit: int = 64, colours: int | None = None) -> list[tuple[int, int, int]]:
    """The colours of a reference: all of a pixel-art image's colours, most used first; for anything else
    (a painting, a photo, an SVG) `colours` distinct colours (16 by default) that keep small accents."""
    im = to_srgb(open_image(path)).convert("RGBA")
    if path.suffix.lower() != ".svg" and is_pixel_art(im):
        return _colours_of(im, limit)
    return distinct_colours(im, min(limit, colours or 16))


def palette_from_images(paths: list[Path], colours: int | None = None) -> list[tuple[int, int, int]]:
    """The union of several references' colours, in order, without repeats, at most 256."""
    out: list[tuple[int, int, int]] = []
    for p in paths:
        out += palette_of(p, limit=256, colours=colours)
    return list(dict.fromkeys(out))[:256]


def _np():
    import numpy
    return numpy


def _nearest(rgb, palette):
    """Map every pixel (an H x W x 3 array) to the nearest palette colour, exactly (squared RGB distance; ties go
    to the earlier palette entry)."""
    np = _np()
    pal = np.asarray(palette, dtype=np.int32)
    flat = rgb.reshape(-1, 3).astype(np.int32)
    uniq, inverse = np.unique(flat, axis=0, return_inverse=True)
    best = np.empty(len(uniq), dtype=np.int64)
    for start in range(0, len(uniq), 4096):
        chunk = uniq[start:start + 4096]
        d = ((chunk[:, None, :] - pal[None, :, :]) ** 2).sum(axis=2)
        best[start:start + 4096] = d.argmin(axis=1)
    return pal[best[inverse.reshape(-1)]].reshape(rgb.shape).astype(np.uint8)


def _border_colour(rgb) -> tuple[tuple[int, int, int] | None, float]:
    """The typical colour of the image's border (its median, so slight noise in a generated background does not
    matter) and the share of the border within 24 of it on every channel."""
    np = _np()
    edge = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]]).reshape(-1, 3).astype(np.int16)
    colour = np.median(edge, axis=0).round().astype(np.int16)
    share = float((np.abs(edge - colour).max(axis=1) <= 24).mean())
    return tuple(int(v) for v in colour), share


def _near(rgb, colour, tol: int):
    np = _np()
    return (np.abs(rgb.astype(np.int16) - np.asarray(colour, dtype=np.int16)).max(axis=2) <= tol)


def _outside(mask):
    """Cells of `mask` connected to the image edge (so light details inside the subject stay)."""
    np = _np()
    h, w = mask.shape
    seen = np.zeros_like(mask)
    todo = [(y, x) for x in range(w) for y in (0, h - 1)] + [(y, x) for y in range(h) for x in (0, w - 1)]
    while todo:
        y, x = todo.pop()
        if seen[y, x] or not mask[y, x]:
            continue
        seen[y, x] = True
        todo += [(b, a) for b, a in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)) if 0 <= b < h and 0 <= a < w]
    return seen


def _trim_box(rgba, bg) -> tuple[int, int, int, int] | None:
    """The box around everything that is visible and not background (any channel differing by more than 24)."""
    np = _np()
    keep = rgba[..., 3] >= 128
    if bg is not None:
        keep &= ~_near(rgba[..., :3], bg, 24)
    ys, xs = np.nonzero(keep)
    if not len(xs):
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _majority(im: PILImage.Image, w: int, h: int, palette, bg) -> tuple:
    """Each cell takes the most common palette colour among its source pixels (after mapping every pixel to the
    palette), so one-block outlines and flat colours survive a large reduction. Returns (rgb, visible, bg_cells):
    a cell is background when transparency or the background colour covers more than half of it."""
    np = _np()
    # every cell gets k x k samples: at least one (a small source is enlarged with hard edges), at most 16,
    # and no more than about 4 million samples in all, which keeps memory and time bounded on big grids
    budget = max(1, int((4_000_000 / (w * h)) ** 0.5))
    kx = max(1, min(16, budget, round(im.width / w) or 1))
    ky = max(1, min(16, budget, round(im.height / h) or 1))
    sw, sh = w * kx, h * ky
    a = np.asarray(im.resize((sw, sh), PILImage.NEAREST) if (sw, sh) != im.size else im)
    rgb, alpha = a[..., :3], a[..., 3]
    pal = np.asarray(palette, dtype=np.int32)
    flat = rgb.reshape(-1, 3).astype(np.int32)
    uniq, inverse = np.unique(flat, axis=0, return_inverse=True)
    best = np.empty(len(uniq), dtype=np.int64)
    for start in range(0, len(uniq), 4096):
        chunk = uniq[start:start + 4096]
        best[start:start + 4096] = ((chunk[:, None, :] - pal[None, :, :]) ** 2).sum(axis=2).argmin(axis=1)
    idx = best[inverse.reshape(-1)].reshape(sh, sw)
    background = alpha < 128
    if bg is not None:
        background |= np.abs(rgb.astype(np.int16) - np.asarray(bg, dtype=np.int16)).max(axis=2) <= 24
    P = len(pal)
    idx = np.where(background, P, idx)  # P stands for background
    cell = ((np.arange(sh) // ky)[:, None] * w + (np.arange(sw) // kx)[None, :]).reshape(-1)
    n = kx * ky
    bg_count = np.bincount(cell, weights=(idx.reshape(-1) == P), minlength=w * h)
    bg_cells = (bg_count * 2 > n).reshape(h, w)
    # most common non-background colour per cell, counted sparsely: (cell, colour) pairs
    keep = idx.reshape(-1) != P
    pairs = cell[keep].astype(np.int64) * (P + 1) + idx.reshape(-1)[keep]
    uniq_pairs, counts = np.unique(pairs, return_counts=True)
    cells_of, colour_of = uniq_pairs // (P + 1), uniq_pairs % (P + 1)
    order = np.lexsort((-counts, cells_of))  # by cell, then most counted first (ties: lowest palette index)
    first = np.ones(len(order), dtype=bool)
    first[1:] = cells_of[order][1:] != cells_of[order][:-1]
    colour = np.zeros(w * h, dtype=np.int64)
    has_colour = np.zeros(w * h, dtype=bool)
    colour[cells_of[order][first]] = colour_of[order][first]
    has_colour[cells_of[order][first]] = True
    out = pal[colour].reshape(h, w, 3).astype(np.uint8)
    visible = ~bg_cells & has_colour.reshape(h, w)
    return out, visible, bg_cells


def _despeckle(rgba):
    """Replace cells that share their colour with none of their eight neighbours (diagonals count, so one-cell
    diagonal lines stay) by the most common colour around them (transparency counts as a colour)."""
    np = _np()
    h, w = rgba.shape[:2]
    key = [[tuple(int(v) for v in rgba[y, x]) if rgba[y, x, 3] else (0, 0, 0, 0) for x in range(w)] for y in range(h)]
    out = rgba.copy()
    for y in range(h):
        for x in range(w):
            if not rgba[y, x, 3]:
                continue
            eight = [key[b][a] for a in (x - 1, x, x + 1) for b in (y - 1, y, y + 1)
                     if (a, b) != (x, y) and 0 <= a < w and 0 <= b < h]
            if key[y][x] in eight:
                continue
            out[y, x] = max(set(eight), key=eight.count)
    return out


def _add_outline(rgba, colour):
    """A one-cell outline in `colour` on the empty cells touching the shape."""
    np = _np()
    solid = rgba[..., 3] > 0
    ring = np.zeros_like(solid)
    ring[1:, :] |= solid[:-1, :]
    ring[:-1, :] |= solid[1:, :]
    ring[:, 1:] |= solid[:, :-1]
    ring[:, :-1] |= solid[:, 1:]
    ring &= ~solid
    out = rgba.copy()
    out[ring] = list(colour) + [255]
    return out


def pixelate(path: Path, width: int, height: int, palette: list[tuple[int, int, int]] | None, colours: int | None,
             method: str, trim: bool, transparent: bool, padding: int = 0, scale: float | None = None,
             despeckle: bool = False, outline: tuple[int, int, int] | None = None) -> tuple[PILImage.Image, list[str], float]:
    """Snap an image to a width x height grid and a fixed set of colours. Not generative: the same input always
    gives the same result. Returns the image, notes for the caller, and the scale used (source pixels per cell).

    method 'majority' maps every source pixel to the palette and gives each cell its most common colour (keeps
    one-block outlines and flat colours when shrinking a lot); 'average' takes each cell's mean colour; 'centre'
    samples the middle of each cell (for art already drawn on the target grid). The background is the typical
    colour of the image border (or transparency); transparent clears it around the subject. When the background
    colour is in the palette only the part connected to the edge is cleared (so a white highlight inside stays);
    otherwise every background cell is cleared. padding keeps cells free on each side. scale fixes the source
    pixels per cell instead of filling the grid, so a set of sprites keeps its relative sizes. despeckle replaces
    lone cells; outline adds a one-cell outline in that colour around the shape. Without a palette, a pixel-art
    source keeps its own colours and anything else gets `colours` (16 by default) distinct colours."""
    np = _np()
    notes: list[str] = []
    im = to_srgb(open_image(path)).convert("RGBA")
    full_width = im.width
    if max(im.size) > 4096:  # a cell never needs more than this; keeps memory bounded on huge inputs
        im.thumbnail((4096, 4096), PILImage.BOX)
    shrink = full_width / im.width  # scale is counted in pixels of the original file
    src_pixel_art = is_pixel_art(im)
    arr = np.asarray(im)
    has_alpha = bool((arr[..., 3] < 128).any())
    bg, share = (None, 1.0) if has_alpha else _border_colour(arr[..., :3])
    if bg is not None and share <= 0.5:
        notes.append("No clear background colour on the border, so nothing was cleared or trimmed as background.")
        bg = None
    if trim:
        box = _trim_box(arr, bg)
        if box is None:
            raise ValueError("The image is all background; there is nothing to snap.")
        im = im.crop(box)
    inner_w, inner_h = width - 2 * padding, height - 2 * padding
    if inner_w < 1 or inner_h < 1:
        raise ValueError("padding leaves no room on the grid.")
    if scale:
        scale = scale / shrink
        w, h = max(1, round(im.width / scale)), max(1, round(im.height / scale))
        if w > inner_w or h > inner_h:
            raise ValueError(f"At scale {scale:g} the subject needs {w}x{h} cells, more than the {inner_w}x{inner_h} "
                             "inside the padding. Use a larger scale or grid.")
        used_scale = round(scale * shrink, 4)
    else:
        s = min(inner_w / im.width, inner_h / im.height)  # fit without stretching
        w, h = max(1, min(inner_w, round(im.width * s))), max(1, min(inner_h, round(im.height * s)))
        used_scale = round(shrink / s, 4)  # original pixels per cell; passing it back gives the same cells
    auto_palette = not palette
    if not palette:
        own = _colours_of(im, PIXEL_ART_COLOURS) if src_pixel_art else None
        if own and (not colours or len(own) <= colours):
            palette = own  # pixel art keeps its own colours
        else:
            notes.append(f"Reduced to {colours or 16} distinct colours chosen from the image; pass palette or "
                         "colours to control this.")
            visible_src = im.copy()
            if bg is not None:
                a = np.asarray(visible_src).copy()
                a[..., 3][_near(a[..., :3], bg, 24)] = 0
                visible_src = PILImage.fromarray(a, "RGBA")
            palette = distinct_colours(visible_src, colours or 16) or [(0, 0, 0)]
    bg_in_palette = bg is not None and any(max(abs(a - b) for a, b in zip(bg, c)) <= 24 for c in palette)
    if auto_palette and bg is not None and not bg_in_palette:
        # with no palette given, a background-coloured detail inside the subject (a white highlight on a white
        # ground) is kept: only background connected to the edge is cleared, and the colour joins the palette.
        # Pass a palette without the background colour to clear enclosed pockets too.
        palette = list(palette)
        if colours and len(palette) >= colours:  # the background colour counts toward `colours`
            palette = palette[:max(1, colours - 1)]
        palette = palette + [tuple(int(v) for v in bg)]
        bg_in_palette = True
    if method == "majority":
        snapped, visible, bg_cells = _majority(im, w, h, palette, bg)
        rgb = snapped
        if bg is not None and not transparent:
            snapped[bg_cells] = _nearest(np.asarray([[bg]], dtype=np.uint8), palette)[0, 0]
            visible = visible | bg_cells
        elif bg is not None and bg_in_palette:  # keep background-coloured details inside the shape
            inside = bg_cells & ~_outside(bg_cells)
            snapped[inside] = _nearest(np.asarray([[bg]], dtype=np.uint8), palette)[0, 0]
            visible = visible | inside
    else:
        small = np.asarray(im.resize((w, h), PILImage.BOX if method == "average" else PILImage.NEAREST, reducing_gap=None))
        visible = small[..., 3] >= 128
        rgb = small[..., :3]
        snapped = _nearest(rgb, palette)
        if transparent and bg is not None:
            near = _near(rgb, bg, 40) & visible
            visible = visible & ~(_outside(near) if bg_in_palette else near)
    alpha = np.where(visible, 255, 0).astype(np.uint8)
    snapped = snapped.copy()
    snapped[alpha == 0] = 0  # transparent cells carry no colour
    if not (alpha > 0).any():
        raise ValueError("Nothing is left after clearing the background; try transparent=false.")
    if transparent or bg is None:
        fill = (0, 0, 0, 0)
    else:
        fill = tuple(int(v) for v in _nearest(np.asarray([[bg]], dtype=np.uint8), palette)[0, 0]) + (255,)
    cells = np.zeros((height, width, 4), dtype=np.uint8)
    cells[...] = fill
    ox, oy = (width - w) // 2, (height - h) // 2
    block = np.dstack([snapped, alpha])
    region = cells[oy:oy + h, ox:ox + w]
    region[alpha > 0] = block[alpha > 0]
    if despeckle:
        cells = _despeckle(cells)
    if outline is not None:
        if fill[3]:
            notes.append("outline was skipped: the background is filled, so there is no empty cell to draw it on.")
        else:
            cells = _add_outline(cells, outline)
            if padding < 1:
                notes.append("With padding 0 the outline is cut where the shape touches the edge; padding=1 leaves room.")
    return PILImage.fromarray(cells, "RGBA"), notes, used_scale


def prepare_mask(path: Path, size: tuple[int, int]) -> bytes:
    """A mask for an edit, as models take it: PNG, exactly the size the source was sent at, pure black and white
    (white = change, black = keep). Transparent pixels count as black."""
    with PILImage.open(path) as im:
        im.load()
        if im.mode in ("RGBA", "LA") or "transparency" in im.info:
            rgba = im.convert("RGBA")
            black = PILImage.new("RGBA", rgba.size, (0, 0, 0, 255))
            black.alpha_composite(rgba)
            grey = black.convert("L")
        else:
            grey = im.convert("L")
    grey = grey.resize(size, PILImage.NEAREST).point(lambda v: 255 if v >= 128 else 0)
    if not grey.getbbox():
        raise ValueError(f"The mask {path.name} has no white area, so nothing would change.")
    buf = io.BytesIO()
    grey.save(buf, "PNG")
    return buf.getvalue()
