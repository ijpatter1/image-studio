"""Trace line art or flat-colour art into an SVG, locally and for free, with vtracer.

The geometry comes from the tracer, never from a person or a model typing path data, so the SVG cannot drift
from the drawing. The second step only regroups the traced paths under names and tidies the file."""
from __future__ import annotations

import io
import re

from PIL import Image as PILImage, ImageDraw, ImageFont

MAX_SIDE = 4096          # larger sources are scaled down before tracing
MANY_PATHS = 400         # above this the source is probably a photo or shaded art
GROUP_NAME = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
RESERVED = ("other", "title")   # other: paths no group names; title: the SVG title's id
_PATH = re.compile(r'<path\b([^>]*?)\sd="([^"]+)"([^>]*)/>')
_FILL = re.compile(r'fill="([^"]+)"')
_NUM = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _vtracer():
    try:
        import vtracer
    except ImportError as e:  # the extension installs it; a hand-made environment may not have it
        raise ValueError("Tracing needs the vtracer package: run `uv sync` in the image-studio folder.") from e
    if not hasattr(vtracer, "Config"):
        raise ValueError("Tracing needs vtracer 1.0 or later: run `uv sync` in the image-studio folder.")
    return vtracer


def tone_check(im: PILImage.Image) -> dict:
    """How much of the image is mid-tone (neither near-white nor near-black). Line art is almost all white and
    black; a photo or a shaded drawing is not, and traces into thousands of blobs."""
    g = im.convert("L")
    if max(g.size) > 512:
        g.thumbnail((512, 512))
    hist = g.histogram()
    total = sum(hist) or 1
    mid = sum(hist[48:208]) / total
    return {"mid_tone_share": round(mid, 3)}


def bbox(d: str) -> tuple[float, float, float, float]:
    """Box around a path's points and control points (a little larger than the drawn curve, never smaller)."""
    xs, ys = [], []
    x = y = sx = sy = 0.0
    cmd = None
    last_ctrl = None   # the previous curve's last control point, for the reflected one of S and T
    toks = _TOKEN.findall(d)
    i = 0
    sizes = {"m": 2, "l": 2, "h": 1, "v": 1, "c": 6, "s": 4, "q": 4, "t": 2, "a": 7, "z": 0}

    def num():
        nonlocal i
        v = float(toks[i])
        i += 1
        return v

    while i < len(toks):
        t = toks[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in "Zz":
                x, y = sx, sy
                continue
        elif cmd is None:
            raise ValueError("Path data starts with a number.")
        lo = cmd.lower()
        if lo == "z":
            raise ValueError("Path data has a number straight after Z.")
        n = sizes[lo]
        if i + n > len(toks) or any(toks[j].isalpha() for j in range(i, i + n)):
            break
        rel = cmd.islower()
        bx, by = (x, y) if rel else (0.0, 0.0)
        if lo in "hv":
            last_ctrl = None
        if lo == "h":
            x = bx + num() if rel else num()
            pts = [(x, y)]
        elif lo == "v":
            y = by + num() if rel else num()
            pts = [(x, y)]
        elif lo == "a":
            rx, ry, _, _, _ = num(), num(), num(), num(), num()
            ex, ey = num(), num()
            ex, ey = bx + ex, by + ey
            # the arc's ellipse (its radii grow when the ends are further apart than they allow) holds both ends,
            # so every point of it is within twice its largest radius of either end
            r2 = 2 * max(abs(rx), abs(ry), ((ex - x) ** 2 + (ey - y) ** 2) ** 0.5 / 2)
            pts = [(x - r2, y - r2), (x + r2, y + r2)]
            x, y = ex, ey
            last_ctrl = None
        else:
            vals = [num() for _ in range(n)]
            pts = [(bx + vals[k], by + vals[k + 1]) for k in range(0, n, 2)]
            if lo in "st":
                ref = (2 * x - last_ctrl[0], 2 * y - last_ctrl[1]) if last_ctrl else (x, y)
                pts.insert(0, ref)
            last_ctrl = pts[-2] if lo in "csqt" and len(pts) >= 2 else None
            x, y = pts[-1]
            if lo == "m":
                sx, sy = x, y
                cmd = "l" if rel else "L"   # numbers after a moveto are lineto
        for px, py in pts:
            xs.append(px)
            ys.append(py)
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def paths_of(svg: str) -> list[dict]:
    out = []
    for m in _PATH.finditer(svg):
        attrs = m.group(1) + m.group(3)
        f = _FILL.search(attrs)
        tr = re.search(r'transform="translate\(([-\d.]+),\s*([-\d.]+)\)"', attrs)
        d = m.group(2)
        x0, y0, x1, y1 = bbox(d)
        if tr:
            tx, ty = float(tr.group(1)), float(tr.group(2))
            x0, x1, y0, y1 = x0 + tx, x1 + tx, y0 + ty, y1 + ty
        out.append({"d": d, "fill": f.group(1) if f else None,
                    "translate": [float(tr.group(1)), float(tr.group(2))] if tr else None,
                    "box": [round(x0), round(y0), round(x1 - x0), round(y1 - y0)]})
    return out


def trace(im: PILImage.Image, mode: str = "lines", threshold: int = 140, speckle: int = 4,
          colours: int = 8) -> dict:
    """Trace an image. Returns the paths (in drawing order), the canvas size and the scale used."""
    vt = _vtracer()
    scale = 1.0
    if max(im.size) > MAX_SIDE:
        scale = MAX_SIDE / max(im.size)
        im = im.resize((round(im.width * scale), round(im.height * scale)), PILImage.LANCZOS)
    rgba = im.convert("RGBA")
    flat = PILImage.new("RGBA", rgba.size, (255, 255, 255, 255))
    flat.alpha_composite(rgba)   # transparent areas count as background
    if mode == "lines":
        g = flat.convert("L").point(lambda v: 0 if v < threshold else 255)
        src = g.convert("RGBA")
        cfg = vt.Config.bw()
    else:
        src = flat
        cfg = vt.Config.poster()
        cfg.max_colors = colours
    cfg.filter_speckle = speckle
    svg = cfg.convert_pixels(src.tobytes(), src.width, src.height)
    paths = paths_of(svg)
    if mode == "colour" and paths:
        # the first stacked shape covering the whole canvas is the background: drop it
        b = paths[0]["box"]
        if b[0] <= 1 and b[1] <= 1 and b[2] >= src.width - 2 and b[3] >= src.height - 2:
            paths = paths[1:]
    return {"paths": paths, "width": src.width, "height": src.height, "scale": scale}


def _round(d: str, places: int = 1) -> str:
    """Round every number in path data. Rebuilt token by token with a separator between numbers, because
    tracers pack numbers with no gap ('66.15-.04', '.87.4') and rounding in place would merge them."""
    out: list[str] = []
    prev_num = False
    for t in _TOKEN.findall(d):
        if t.isalpha():
            out.append(t)
            prev_num = False
            continue
        v = round(float(t), places)
        s = f"{v:.{places}f}".rstrip("0").rstrip(".") if places else str(int(v))
        if s in ("-0", ""):
            s = "0"
        out.append(("," if prev_num else "") + s)
        prev_num = True
    return "".join(out)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _path_tag(p: dict, mode: str, pid: str | None, places: int | None) -> str:
    d = _round(p["d"], places) if places is not None else p["d"]
    attrs = f' id="{pid}"' if pid else ""
    if mode == "colour" and p.get("fill"):
        attrs += f' fill="{p["fill"]}"'
    if p.get("translate"):
        tx, ty = p["translate"]
        attrs += f' transform="translate({tx:g},{ty:g})"'
    return f'<path{attrs} d="{d}"/>'


def raw_svg(t: dict, mode: str) -> str:
    """The first pass: every path numbered p0, p1, ... on the source's canvas."""
    fill = ' fill="currentColor"' if mode == "lines" else ""
    lines = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{t["width"]}" height="{t["height"]}" '
             f'viewBox="0 0 {t["width"]} {t["height"]}"{fill}>']
    lines += ["  " + _path_tag(p, mode, f"p{i}", None) for i, p in enumerate(t["paths"])]
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def check_groups(groups: dict, n: int) -> tuple[list[tuple[str, list[int]]], list[int]]:
    """Validate names and path numbers. Returns the groups in order and the numbers no group names."""
    if not groups:
        raise ValueError("groups is empty: map each group name to its path numbers.")
    seen: dict[int, str] = {}
    out = []
    for name, nums in groups.items():
        if not GROUP_NAME.match(name):
            raise ValueError(f"Group name '{name}' must be lower case letters, digits and hyphens, starting with a letter.")
        if name in RESERVED:
            raise ValueError(f"'{name}' is kept for the file's own use (other: paths no group names; title: the "
                             "SVG's title); choose another name.")
        if not isinstance(nums, list) or not nums:
            raise ValueError(f"Group '{name}' needs a list of path numbers.")
        clean = []
        for k in nums:
            if isinstance(k, bool) or not isinstance(k, int):
                raise ValueError(f"Group '{name}': path numbers are whole numbers, as in the first trace (p12 is 12).")
            if not 0 <= k < n:
                raise ValueError(f"Group '{name}': there is no path {k}; the trace has paths 0 to {n - 1}.")
            if k in seen:
                raise ValueError(f"Path {k} is in both '{seen[k]}' and '{name}'.")
            seen[k] = name
            clean.append(k)
        out.append((name, clean))
    rest = [k for k in range(n) if k not in seen]
    return out, rest


def grouped_svg(t: dict, mode: str, groups: list[tuple[str, list[int]]], rest: list[int], title: str | None,
                margin: float = 0.02) -> tuple[str, list[float]]:
    """The final file: named groups (paths keep drawing order inside each), the canvas cropped to the drawing
    with a small margin, coordinates rounded to one decimal, and a title for screen readers."""
    boxes = [p["box"] for p in t["paths"]]
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    # control points can sit outside the canvas; never crop wider than the source
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(t["width"], x1), min(t["height"], y1)
    pad = margin * max(x1 - x0, y1 - y0)
    vb = [round(x0 - pad, 1), round(y0 - pad, 1), round(x1 - x0 + 2 * pad, 1), round(y1 - y0 + 2 * pad, 1)]
    fill = ' fill="currentColor"' if mode == "lines" else ""
    label = f' role="img" aria-labelledby="title"' if title else ""
    lines = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb[0]:g} {vb[1]:g} {vb[2]:g} {vb[3]:g}"{fill}{label}>']
    if title:
        lines.append(f'  <title id="title">{_esc(title)}</title>')
    order = groups + ([("other", rest)] if rest else [])
    for name, nums in order:
        lines.append(f'  <g id="{name}">')
        lines += ["    " + _path_tag(t["paths"][k], mode, None, 1) for k in sorted(nums)]
        lines.append("  </g>")
    lines.append("</svg>")
    return "\n".join(lines) + "\n", vb


def render(svg: str, width: int, height: int) -> PILImage.Image:
    """Draw an SVG at an exact size (transparent where nothing is drawn)."""
    import resvg_py
    return PILImage.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(svg_string=svg, width=width, height=height)))).convert("RGBA")


def on_white(im: PILImage.Image) -> PILImage.Image:
    bg = PILImage.new("RGBA", im.size, (255, 255, 255, 255))
    bg.alpha_composite(im.convert("RGBA"))
    return bg.convert("RGB")


def match(source: PILImage.Image, drawn: PILImage.Image, mode: str, threshold: int) -> float:
    """Share of pixels where the traced SVG differs from the source (after the same black and white step for
    line art). Small values are edge pixels only."""
    import numpy as np
    a = source.convert("RGBA")
    flat = PILImage.new("RGBA", a.size, (255, 255, 255, 255))
    flat.alpha_composite(a)
    b = on_white(drawn).resize(a.size)
    if mode == "lines":
        ga = flat.convert("L").point(lambda v: 0 if v < threshold else 255)
        gb = b.convert("L").point(lambda v: 0 if v < 128 else 255)
        return float((np.asarray(ga) != np.asarray(gb)).mean())
    da = np.asarray(flat.convert("RGB"), dtype=np.int16)
    db = np.asarray(b, dtype=np.int16)
    return float((np.abs(da - db).max(axis=2) > 48).mean())


def numbered(drawn: PILImage.Image, paths: list[dict], side: int = 1024) -> PILImage.Image:
    """The first-pass preview: the trace faded, each path (but the largest) boxed in red and numbered in blue,
    so Claude can tell which number is which part. `drawn` is the trace at its traced size."""
    im = on_white(drawn)
    im = PILImage.blend(im, PILImage.new("RGB", im.size, "white"), 0.55)
    k = side / max(im.size)
    im = im.resize((round(im.width * k), round(im.height * k)), PILImage.LANCZOS)
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.load_default(size=15)
    except TypeError:  # Pillow before 10.1
        font = ImageFont.load_default()
    if not paths:
        return im
    biggest = max(range(len(paths)), key=lambda i: paths[i]["box"][2] * paths[i]["box"][3])
    for i, p in enumerate(paths):
        x, y, w, h = (v * k for v in p["box"])
        if i != biggest:
            d.rectangle([x, y, x + w, y + h], outline=(220, 0, 0))
        d.text((x + w / 2, y + h / 2), str(i), fill=(0, 0, 200), font=font, anchor="mm",
               stroke_width=2, stroke_fill=(255, 255, 255))
    return im
