"""The layers of an SVG: list them, and write a copy without some of them. Works on any SVG an output carries
(a layered SVG from a direct route, or a named trace), so removing every dot or every candy cane is one call."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

SVG = "http://www.w3.org/2000/svg"
NS = {"svg": SVG}
for prefix, uri in (("", SVG), ("xlink", "http://www.w3.org/1999/xlink"),
                    ("inkscape", "http://www.inkscape.org/namespaces/inkscape"),
                    ("sodipodi", "http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd")):
    ET.register_namespace(prefix, uri)
DRAWN = {"g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "image", "use"}
LABELS = ("{http://www.inkscape.org/namespaces/inkscape}label", "data-name", "aria-label", "id", "class")


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _name(el) -> str | None:
    for key in LABELS:
        if el.get(key):
            return el.get(key)
    title = el.find("svg:title", NS)
    return title.text.strip() if title is not None and title.text else None


def _container(root):
    """The element whose children are the layers: the root, or the single group wrapping everything."""
    node = root
    while True:
        kids = [k for k in node if _tag(k) in DRAWN]
        if len(kids) == 1 and _tag(kids[0]) == "g" and not _name(kids[0]):
            node = kids[0]
            continue
        return node


def layers(text: str) -> tuple[ET.Element, ET.Element, list[dict]]:
    root = ET.fromstring(text)
    box = _container(root)
    out = []
    for i, el in enumerate((k for k in box if _tag(k) in DRAWN), start=1):
        counts: dict[str, int] = {}
        for sub in el.iter():
            t = _tag(sub)
            if t in DRAWN - {"g"}:
                counts[t] = counts.get(t, 0) + 1
        texts = [" ".join(t.itertext()).strip() for t in el.iter(f"{{{SVG}}}text")]
        out.append({"n": i, "name": _name(el), "kind": _tag(el), "elements": counts,
                    "text": [t for t in texts if t][:5] or None, "_el": el})
    return root, box, out


def _matches(layer: dict, wanted: str) -> bool:
    w = wanted.strip().lower()
    if w.isdigit():
        return layer["n"] == int(w)
    name = (layer["name"] or "").lower()
    return name == w or bool(re.search(rf"(^|[^a-z0-9]){re.escape(w)}", name))


def without(text: str, remove: list[str] | None, keep: list[str] | None) -> tuple[str, list[str], list[str]]:
    """The SVG without the chosen layers: (svg, removed names, kept names). remove and keep take layer names (a
    name matches whole words at its start, so 'dots' removes 'dots-red' and 'dots_green') or numbers."""
    root, box, found = layers(text)
    if keep:
        drop = [x for x in found if not any(_matches(x, k) for k in keep)]
    else:
        drop = [x for x in found if any(_matches(x, r) for r in remove or [])]
    unmatched = [w for w in (keep or remove or []) if not any(_matches(x, w) for x in found)]
    if unmatched:
        names = ", ".join(f"{x['n']}: {x['name'] or '(unnamed)'}" for x in found)
        raise ValueError(f"No layer matches {', '.join(unmatched)}. Layers: {names}.")
    if not drop:
        raise ValueError("That would remove nothing.")
    for x in drop:
        box.remove(x["_el"])
    label = lambda x: x["name"] or f"layer {x['n']}"  # noqa: E731
    kept = [label(x) for x in found if x not in drop]
    return ET.tostring(root, encoding="unicode"), [label(x) for x in drop], kept


def public(found: list[dict]) -> list[dict]:
    return [{k: v for k, v in x.items() if k != "_el" and v} for x in found]
