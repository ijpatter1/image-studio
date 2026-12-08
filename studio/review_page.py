"""A review page for a person: images in a fixed grid with cell codes, pick or reject and a note per image.

The page is a self-contained HTML file meant to be published as a Claude Artifact with the `db` and `user`
capabilities. Choices are saved in the artifact's database (collection "decisions", one document per output
id), where Claude reads them back and applies them with select_output. Where saving is unavailable the page
still works as a readable sheet: the person replies in chat with the cell codes.
"""

from __future__ import annotations

import base64
import html
import io
import json
from pathlib import Path

from PIL import Image as PILImage

from .images import fit, is_pixel_art, open_rgb, to_srgb, open_image

MAX_CELLS = 48
MAX_COLUMNS = 6       # wider rows wrap onto a continuation row, so every image stays readable
DOC_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.:@+")


def doc_id(item_id: str) -> str:
    """The database document id for an output or reference id: characters a document id cannot hold (such as
    '/', spaces, accents) are written as ~XX hex bytes. An id that would still be unusable (over 200 bytes, or
    '.' or '..') becomes 'h~' and a hash of it. The mapping is returned with the page, so Claude can read back."""
    import hashlib
    out = "".join(ch if ch in DOC_SAFE else "".join(f"~{b:02X}" for b in ch.encode("utf-8")) for ch in item_id)
    if len(out) > 200 or out in (".", "..", ""):
        out = "h~" + hashlib.sha1(item_id.encode("utf-8")).hexdigest()
    return out


def _image_file(path: Path, out: Path, side: int, exact: bool = False) -> str:
    """Write a preview next to the page: JPEG for photos and paintings, PNG enlarged with hard edges for pixel art,
    PNG with its alpha for an image with a transparent background (shown on a checkerboard).
    exact: a 100% crop, written as PNG pixel for pixel so fine detail can be compared. Returns "pixel", "photo",
    "cutout" or "crop"."""
    if exact:
        open_rgb(path).save(out.with_suffix(".png"), "PNG")
        return "crop"
    with open_image(path) as raw:
        im = to_srgb(raw)
        im.load()
    if is_pixel_art(im):
        fit(im.convert("RGBA"), 512).save(out.with_suffix(".png"), "PNG")
        return "pixel"
    if im.mode == "RGBA" and im.getchannel("A").getextrema()[0] < 255:
        im.thumbnail((side, side), PILImage.LANCZOS)
        im.save(out.with_suffix(".png"), "PNG")
        return "cutout"
    im = open_rgb(path)
    im.thumbnail((side, side), PILImage.LANCZOS)
    im.save(out.with_suffix(".jpg"), "JPEG", quality=84)
    return "photo"


def layout(rows: list[str], cells: list[dict]) -> tuple[list[str], list[str], list[dict], dict]:
    """Give every cell a row index and column number, wrapping rows wider than MAX_COLUMNS onto continuation rows,
    and a code (row letter, column number). cells carry 'row' (index into rows) and 'col' (column label)."""
    out_rows, out_cells, columns, first = [], [], [], {}
    # when any row is wider than the page allows, columns become plain positions for every row
    wide = any(len({c["col"] for c in cells if c["row"] == ri}) > MAX_COLUMNS for ri in range(len(rows)))
    for ri, label in enumerate(rows):
        first[ri] = len(out_rows)
        members = [c for c in cells if c["row"] == ri]
        step = MAX_COLUMNS if wide else max(1, len(members))
        for start in range(0, max(1, len(members)), step):
            part = members[start:start + step]
            out_rows.append(label if start == 0 else f"{label} (continued)")
            for k, c in enumerate(part):
                col = str(k + 1) if wide else c["col"]
                if col not in columns:
                    columns.append(col)
                out_cells.append({**c, "row": len(out_rows) - 1, "col": col, "meta": (
                    f"{c['col']} · {c.get('meta')}" if wide and c.get("meta") else c.get("meta"))})
    if len(out_rows) > 26:
        raise ValueError(f"A review page holds at most 26 rows; this round needs {len(out_rows)}. Split it.")
    for c in out_cells:
        c["code"] = f"{chr(65 + c['row'])}{columns.index(c['col']) + 1}"
    return out_rows, columns, out_cells, first


def build(folder: Path, title: str, subtitle: str, rows: list[str], cells: list[dict], sizes: list[int] | None = None,
          row_text: dict | None = None, choices: tuple = (("pick", "Pick"), ("reject", "Reject"))) -> dict:
    """Write the page and its images into `folder` (index.html plus img/). cells: {row (index into rows), col
    (column label), id, file, caption, meta, review}. row_text: {row index: text shown across that row}.
    Returns the page path, the image files to publish with it, and each cell's code."""
    if len(cells) > MAX_CELLS:
        raise ValueError(f"A review page holds at most {MAX_CELLS} images; split the round.")
    rows, columns, cells, first = layout(rows, cells)
    side = 1600 if len(cells) <= 12 else 1200
    (folder / "img").mkdir(parents=True, exist_ok=True)
    data, files = [], {}
    for c in cells:
        stem = folder / "img" / c["code"]
        kind = _image_file(Path(c["file"]), stem, side, bool(c.get("exact")))
        name = f"img/{c['code']}.{'png' if kind in ('pixel', 'crop', 'cutout') else 'jpg'}"
        files[name] = str(folder / name)
        data.append({**{k: c.get(k) for k in ("row", "col", "code", "id", "caption", "meta", "review")},
                     "doc": doc_id(c["id"]), "src": name, "kind": kind})
    text = {str(first[i]): t for i, t in (row_text or {}).items() if i in first}
    payload = json.dumps({"title": title, "subtitle": subtitle, "rows": rows, "columns": columns, "cells": data,
                          "sizes": sizes or [], "rowText": text,
                          "choices": [{"value": v, "label": l} for v, l in choices]}, ensure_ascii=False)
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") \
        .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    head, tail = TEMPLATE.split("__DATA__")
    page = head.replace("__TITLE__", html.escape(title)) + payload + tail
    path = folder / "index.html"
    path.write_text(page, encoding="utf-8")
    total = len(page.encode()) + sum(Path(f).stat().st_size for f in files.values())
    return {"page": str(path), "files": files, "codes": {c["code"]: c["id"] for c in cells},
            "doc_ids": {c["id"]: doc_id(c["id"]) for c in cells if doc_id(c["id"]) != c["id"]} or None,
            "total_kb": total // 1024}


TEMPLATE = r"""<title>__TITLE__</title>
<meta name="claude:viewport-fit-sides" content="cover">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap">
<style>
/* Layout: a light-table. Rows are requests, columns are models; every image has a code you can answer with. */
:root {
  --bg: #eef0f2; --surface: #ffffff; --well: #e3e6ea; --fg: #1d2329; --muted: #5d6873; --line: #cfd5db;
  --accent: #2b59c3; --pick: #1f7a4d; --pick-bg: #dcefe5; --reject: #b3362d; --reject-bg: #f6dfdc;
  --sans: "IBM Plex Sans", system-ui, -apple-system, "Segoe UI", sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, "SF Mono", Menlo, monospace;
}
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --bg: #15191d; --surface: #1d2328; --well: #11151a; --fg: #e6eaee; --muted: #9aa5b0; --line: #2f373f;
  --accent: #7ea2ff; --pick: #5fd39a; --pick-bg: #18392a; --reject: #ff8a7d; --reject-bg: #43211d; color-scheme: dark } }
:root[data-theme="dark"] {
  --bg: #15191d; --surface: #1d2328; --well: #11151a; --fg: #e6eaee; --muted: #9aa5b0; --line: #2f373f;
  --accent: #7ea2ff; --pick: #5fd39a; --pick-bg: #18392a; --reject: #ff8a7d; --reject-bg: #43211d; color-scheme: dark }
body { background: var(--bg); color: var(--fg); font: 15px/1.5 var(--sans); }
.wrap { padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); padding-block: 24px 48px; max-width: 1600px; margin: 0 auto; display: grid; gap: 20px; }
header { display: grid; gap: 6px; }
h1 { font-size: 24px; font-weight: 600; margin: 0; text-wrap: balance; }
.sub { color: var(--muted); margin: 0; }
.status { font-size: 13px; color: var(--muted); display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
.status b { color: var(--fg); font-weight: 500; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); display: inline-block; }
.dot.on { background: var(--pick); }
.grid { display: grid; gap: 12px; align-items: start; }
.colhead, .rowhead { font: 500 12px/1.3 var(--mono); letter-spacing: .04em; text-transform: uppercase; color: var(--muted); }
.colhead { padding: 0 4px 2px; }
.rowhead { padding-top: 8px; overflow-wrap: anywhere; }
.rowhead .letter { display: block; font-size: 20px; color: var(--fg); letter-spacing: 0; }
.cell { background: var(--surface); border: 1px solid var(--line); border-radius: 6px; display: grid; min-width: 0; overflow: hidden; }
.cell.pick { border-color: var(--pick); box-shadow: inset 0 0 0 1px var(--pick); }
.cell.reject { border-color: var(--reject); }
.cell.reject .shot img { opacity: .45; }
.shot { background: var(--well); position: relative; aspect-ratio: 4 / 3; cursor: zoom-in; border: 0; padding: 0; width: 100%; display: block; }
.shot img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; display: block; }
.shot img.pixel { image-rendering: pixelated; }
img.cutout { background: repeating-conic-gradient(#c8cdd2 0 25%, #ffffff 0 50%) 0 0 / 16px 16px; }
.info { padding: 10px 12px 12px; display: grid; gap: 8px; }
.top { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.code { font: 600 15px/1 var(--mono); background: var(--fg); color: var(--surface); padding: 4px 7px; border-radius: 4px; }
.meta { font: 12px/1.4 var(--mono); color: var(--muted); overflow-wrap: anywhere; }
.caption { font-size: 13px; overflow-wrap: anywhere; }
.review { font: 500 11px/1 var(--mono); text-transform: uppercase; letter-spacing: .05em; padding: 3px 6px; border-radius: 3px; border: 1px solid var(--line); color: var(--muted); }
.review.pass { color: var(--pick); border-color: var(--pick); }
.review.reject { color: var(--reject); border-color: var(--reject); }
.actions { display: flex; gap: 8px; }
.actions button { flex: 1; font: 500 14px var(--sans); padding: 8px 10px; border-radius: 4px; border: 1px solid var(--line); background: var(--surface); color: var(--fg); cursor: pointer; min-height: 40px; }
.actions button[aria-pressed="true"].p { background: var(--pick-bg); border-color: var(--pick); color: var(--pick); }
.actions button[aria-pressed="true"].r { background: var(--reject-bg); border-color: var(--reject); color: var(--reject); }
.actions button:disabled { cursor: default; opacity: .55; }
textarea { width: 100%; box-sizing: border-box; font: 14px/1.4 var(--sans); color: var(--fg); background: var(--bg); border: 1px solid var(--line); border-radius: 4px; padding: 7px 8px; resize: vertical; min-height: 38px; }
button:focus-visible, textarea:focus-visible, .shot:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.sizes { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; padding: 10px 12px 0; }
.sizes .pair { display: flex; gap: 6px; align-items: flex-end; }
.sizes .tile { display: grid; place-items: center; padding: 6px; border-radius: 6px; }
.sizes .tile.light { background: #f4f5f7; } .sizes .tile.dark { background: #1b1e22; }
.sizes img { border-radius: 22.5%; display: block; }
.sizes .lbl { font: 11px var(--mono); color: var(--muted); }
dialog { border: 0; padding: 0; background: transparent; max-width: 96vw; max-height: 94vh; }
dialog::backdrop { background: rgba(10, 12, 15, .82); }
dialog img { max-width: 96vw; max-height: 90vh; display: block; }
dialog img.pixel { image-rendering: pixelated; min-width: min(80vmin, 900px); }
dialog p { color: #fff; font: 13px var(--mono); margin: 6px 0 0; }
.note { font-size: 13px; color: var(--muted); }
.rowtext { grid-column: 1 / -1; background: var(--surface); border: 1px solid var(--line); border-radius: 6px; padding: 12px 14px; max-width: 80ch; white-space: pre-wrap; font-size: 14px; }
.rowtext b { display: block; font: 500 12px var(--mono); text-transform: uppercase; letter-spacing: .04em; color: var(--muted); margin-bottom: 4px; }
@media (max-width: 720px) {
  .grid { grid-template-columns: 1fr !important; }
  .colhead { display: none; }
  .rowhead { padding-top: 16px; }
}
@media (prefers-reduced-motion: no-preference) { .cell { transition: border-color .15s, box-shadow .15s; } }
</style>
<div class="wrap">
  <header>
    <h1 id="title"></h1>
    <p class="sub" id="subtitle"></p>
    <div class="status"><span><span class="dot" id="dot"></span> <span id="saving">Connecting…</span></span><span id="counts"></span></div>
  </header>
  <main class="grid" id="grid" aria-label="Images under review"></main>
  <p class="note" id="footnote"></p>
</div>
<dialog id="viewer"><img id="big" alt=""><p id="bigcap"></p></dialog>
<script id="data" type="application/json">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById("data").textContent);
const state = {};             // output id -> {verdict, note}
let db = null, me = null;
document.getElementById("title").textContent = D.title;
document.getElementById("subtitle").textContent = D.subtitle;
const grid = document.getElementById("grid");
const cols = Math.max(1, D.columns.length);
grid.style.gridTemplateColumns = `minmax(64px, 120px) repeat(${cols}, minmax(0, 1fr))`;

function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

if (D.columns.length > 1 || D.columns[0]) {
  grid.append(el("div"));
  for (const c of D.columns) grid.append(el("div", "colhead", c || ""));
}
const byKey = new Map(D.cells.map(c => [c.row + "|" + c.col, c]));
const cards = new Map();
D.rows.forEach((r, i) => {
  if (D.rowText[String(i)]) { const t = el("div", "rowtext"); t.append(el("b", null, "Description to check against these pictures"), document.createTextNode(D.rowText[String(i)])); grid.append(t); }
  const h = el("div", "rowhead");
  h.append(el("span", "letter", String.fromCharCode(65 + i)), document.createTextNode(r));
  grid.append(h);
  for (const c of D.columns) {
    const cell = byKey.get(i + "|" + c);
    grid.append(cell ? card(cell) : el("div"));
  }
});

function card(c) {
  const box = el("article", "cell"); box.setAttribute("aria-label", c.code);
  const shot = el("button", "shot"); shot.type = "button"; shot.title = "Open full size";
  const img = new Image(); img.src = c.src; img.alt = `${c.code}: ${c.caption || c.id}`; img.loading = "lazy";
  if (c.kind === "pixel" || c.kind === "cutout") img.className = c.kind;
  shot.append(img); shot.onclick = () => openBig(c);
  box.append(shot);
  if (D.sizes.length) {
    const s = el("div", "sizes");
    for (const px of D.sizes) {
      const pair = el("div", "pair");
      for (const t of ["light", "dark"]) {
        const tile = el("div", "tile " + t);
        const mini = new Image(); mini.src = c.src; mini.alt = ""; mini.style.maxWidth = px + "px"; mini.style.maxHeight = px + "px";
        if (px >= 64 && c.kind === "pixel") mini.style.imageRendering = "pixelated";
        tile.append(mini); pair.append(tile);
      }
      const wrap = el("div"); wrap.append(pair, el("div", "lbl", px + " px")); s.append(wrap);
    }
    box.append(s);
  }
  const info = el("div", "info");
  const top = el("div", "top");
  top.append(el("span", "code", c.code));
  if (c.review) top.append(el("span", "review " + c.review, "review: " + c.review));
  info.append(top);
  if (c.caption) info.append(el("div", "caption", c.caption));
  const meta = el("div", "meta", c.meta || ""); meta.title = c.id; info.append(meta);
  const acts = el("div", "actions");
  const p = el("button", "p", D.choices[0].label), r = el("button", "r", D.choices[1].label);
  for (const b of [p, r]) { b.type = "button"; b.disabled = true; b.setAttribute("aria-pressed", "false"); }
  p.onclick = () => choose(c.doc, D.choices[0].value); r.onclick = () => choose(c.doc, D.choices[1].value);
  acts.append(p, r); info.append(acts);
  const note = el("textarea"); note.id = "note-" + c.doc; note.rows = 1; note.placeholder = "Note (optional)"; note.disabled = true;
  note.setAttribute("aria-label", `Note on ${c.code}`);
  let timer = null;
  note.oninput = () => { clearTimeout(timer); timer = setTimeout(() => save(c.doc, { note: note.value.trim() }), 700); };
  note.onchange = () => { clearTimeout(timer); save(c.doc, { note: note.value.trim() }); };
  info.append(note); box.append(info);
  cards.set(c.doc, { box, p, r, note });
  return box;
}

function openBig(c) {
  const d = document.getElementById("viewer"), b = document.getElementById("big");
  b.src = c.src; b.className = c.kind === "pixel" || c.kind === "cutout" ? c.kind : ""; b.alt = c.code;
  document.getElementById("bigcap").textContent = `${c.code} · ${c.caption || c.id}`;
  d.showModal(); d.onclick = () => d.close();
}

function paint(id) {
  const s = state[id] || {}, k = cards.get(id); if (!k) return;
  const A = D.choices[0].value, B = D.choices[1].value;
  k.box.classList.toggle("pick", s.verdict === A); k.box.classList.toggle("reject", s.verdict === B);
  k.p.setAttribute("aria-pressed", String(s.verdict === A)); k.r.setAttribute("aria-pressed", String(s.verdict === B));
  if (document.activeElement !== k.note) k.note.value = s.note || "";
  const all = Object.values(state).filter(Boolean);
  document.getElementById("counts").textContent =
    `${all.filter(x => x.verdict === D.choices[0].value).length} ${D.choices[0].label.toLowerCase()} · ${all.filter(x => x.verdict === D.choices[1].value).length} ${D.choices[1].label.toLowerCase()} · ${D.cells.length} images`;
}

function choose(id, v) { const cur = (state[id] || {}).verdict; save(id, { verdict: cur === v ? null : v }); }

const saved = {}, chain = {};
function save(id, patch) {
  if (!db) return;
  state[id] = { ...(state[id] || {}), ...patch }; paint(id);
  // one write at a time per document, each sending the latest state, so a later write never undoes an earlier choice
  chain[id] = (chain[id] || Promise.resolve()).then(() => write(id));
}
async function write(id) {
  const cell = D.cells.find(c => c.doc === id);
  const body = { ...(state[id] || {}), id: cell ? cell.id : id, at: new Date().toISOString() };
  if (me) body.by = me;
  try {
    await db.collection("decisions").doc(id).set(body);
    saved[id] = body;
  } catch (e) {
    if (saved[id]) state[id] = { ...saved[id] }; else delete state[id];   // show what is really saved
    paint(id);
    document.getElementById("saving").textContent = "Could not save " + (cell ? cell.code : id) + ": " +
      (e && e.message || "unknown error") + ". Reply in chat with the codes instead.";
  }
}

for (const c of D.cells) paint(c.doc);
document.getElementById("footnote").textContent =
  "Codes are row letter and column number. Picks and notes save as you go, and Claude reads them back; or reply in chat with codes, for example “B2, but a bigger head”.";

(async () => {
  try {
    db = await claude.use("db");
    const user = await claude.use("user");
    if (user) { try { me = await user.id(); } catch (e) {} }
  } catch (e) { db = null; }
  const saving = document.getElementById("saving");
  if (!db) { saving.textContent = "Saving is not available in this view. Reply in chat with the codes."; return; }
  for (const k of cards.values()) { k.p.disabled = false; k.r.disabled = false; k.note.disabled = false; }
  document.getElementById("dot").classList.add("on");
  saving.textContent = "Choices save automatically";
  db.collection("decisions").onSnapshot(snap => {
    for (const d of snap.docs) { const v = d.data(); if (v) { state[d.id] = { ...v }; saved[d.id] = { ...v }; paint(d.id); } }
  }, () => { saving.textContent = "Lost the connection to saved choices; reload the page."; });
})();
</script>
"""
