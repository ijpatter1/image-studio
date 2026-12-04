"""Review packets for an independent reviewer, and saved reviews."""

from __future__ import annotations

from pathlib import Path

from . import store
from .images import contact_sheet, sharpness
from .jobs import read_record, write_record

COMMON = """- request: does the image do what the request asked, including everything it asked to leave out?
- references: do inputs match their reference images (shape, color, material, count of parts)? Where a reference's note and its image disagree, the image is right.
- text: any text spelled correctly and legible; no stray letters or fake logos.
- artifacts: seams, smears, melted or duplicated objects, repeated textures, halos, AI tells.
- technical: sharp at 100% where it should be; resolution and framing fit the intended use.
- rights: recognisable branded designs, logos, artworks, real people or private details that should not be there."""

SUBJECT = """- likeness: does each subject match its reference photos and its description (overall shape, proportions, colors and where they are, distinctive marks, age or wear)?
- anatomy: for people and animals, correct count of limbs, digits, eyes, ears and teeth; no invented, merged or missing parts; nothing anatomically unwanted on show.
- pose: when a base photo was used, are position, pose, angle and proportions kept?"""

PROFILES = {
    "general": SUBJECT + "\n" + COMMON,
    "photo": SUBJECT + "\n" + COMMON + "\n- light: one consistent light direction and color; shadows and reflections agree with it.",
    "diagram": """- request: every element the request lists is present, nothing extra.
- text: every label spelled exactly as requested and legible at the intended size; no invented words.
- structure: arrows, connections and groupings say what was asked; nothing points to the wrong box.
- layout: aligned, evenly spaced, readable order; nothing clipped at the edges.
- artifacts: smeared glyphs, broken lines, duplicated shapes.
- technical: resolution and contrast fit the intended use.""",
    "illustration": """- request: does the image do what the request asked, including everything it asked to leave out?
- style: matches the style references (palette, line or outline weight, shading, level of detail); one consistent style across the whole image.
- palette: colours stay within the project's palette; each character keeps its own colours and markings (no colours swapped or blended between characters).
- likeness: each character matches its reference sprites or drawings (proportions, face, distinctive features) and stays the same character across images.
- readability: silhouettes and faces still read at the size the art will be used at; important things are not lost in busy backgrounds.
- text: any text spelled exactly as requested and legible; no stray letters.
- artifacts: smears, melted shapes, extra limbs or eyes, noise where flat colour is expected, fake pixel grids of uneven size.
- rights: recognisable characters, logos or artworks from elsewhere that should not be there.""",
    "product": """- likeness: the product matches its reference photos exactly (shape, proportions, color, material, finish, part count, branding placement).
""" + COMMON + "\n- light: consistent light; reflections on glossy surfaces plausible.",
}

REVIEWER_INSTRUCTIONS = """You are an independent reviewer. You did not make these images and you have not seen the conversation that produced them. Your job is to find what is wrong.
1. Look for failures before strengths. Judge each candidate against its references and the request, never against the other candidates.
2. Zoom in with inspect_image on the places where models fail: faces, eyes, hands, edges where things meet, any text, and anything the references show in detail. Previews are too small to judge these.
3. For every candidate call record_review once: verdict "pass", "fix" or "reject"; a score per applicable criterion; and findings that each name a place and a problem ("mug handle on the wrong side compared with R2", "label reads 'Studoi'"). If you find nothing wrong at 100%, say so explicitly.
4. Do not regenerate or edit anything. Report only."""


def rubric_text(project, profile: str | None = None) -> str:
    profile = profile or (project.rubric_profile if project else "general")
    text = "Score each criterion 1 to 5 (5 = no problems found at 100% zoom). Skip criteria that do not apply.\n"
    text += PROFILES.get(profile, PROFILES["general"])
    if project and project.root and project.rubric:
        p = project.inside(project.rubric)
        if p and p.exists():
            text += "\n\nProject rubric (in addition):\n" + p.read_text(encoding="utf-8").strip()
    return text


def packet(ids: list[str], project, subjects: dict, profile: str | None, blind: bool = False) -> tuple[dict, list]:
    candidates, refs = [], {}
    for n, oid in enumerate(ids, 1):
        png, rec = read_record(oid)
        entry = {
            "label": f"C{n}", "id": oid, "size": f"{rec.get('width')}x{rec.get('height')}",
            "model": rec["model"].get("key") if isinstance(rec.get("model"), dict) else rec.get("model"), "request": rec.get("request") or rec.get("scene"),
            "kind": rec.get("kind"), "slot": rec.get("slot"), "inputs": [], "sharpness": sharpness(png),
        }
        for x in rec.get("inputs", []):
            key = x.get("id")
            if key not in refs:
                refs[key] = {"label": f"R{len(refs) + 1}", "id": key, "role": x.get("role") or x.get("slot"),
                             "shows": x.get("shows") or ([x["subject"]] if x.get("subject") else []),
                             "notes": x.get("notes", ""), "notes_verified": bool(x.get("notes_verified")),
                             "item_rights": x.get("item_rights", ""), "file": x.get("file")}
            entry["inputs"].append(f"image {x.get('n')} = {refs[key]['label']} ({refs[key]['role']})")
        if rec.get("change_from_parent"):
            entry["change_from_parent"] = rec["change_from_parent"]
        if blind:  # the reviewer judges the image, not the model's reputation
            entry.pop("model", None)
            entry["id"] = f"see id_for_recording[{n - 1}]"
        candidates.append((entry, png, rec))
    subject_names = sorted({s for _, _, rec in candidates for s in rec.get("subjects") or []})
    identities = {s: {"description": subjects[s].identity(),
                      "checked_against_current_photos": subjects[s].identity_verified or "not recorded"}
                  for s in subject_names if s in subjects and subjects[s].identity()}
    rules = [{"title": t, "text": b} for t, b in project.brief_blocks(editing=False)] if project.root else []
    text = {
        "instructions": REVIEWER_INSTRUCTIONS,
        "project": project.name if project.root else "one-off",
        "project_description": project.description or None,
        "project_briefs": rules or None,
        "rubric": rubric_text(project, profile),
        "subject_descriptions": identities,
        "candidates": [c for c, _, _ in candidates],
        "id_for_recording": ids if blind else None,
        "references": list(refs.values()),
        "how_to_record": "record_review(id=<candidate id>, verdict, scores={criterion: 1-5}, findings=[...], "
                         "reviewer='<who you are, e.g. independent subagent, fresh context>')",
    }
    sheet = contact_sheet([(c["label"], p) for c, p, _ in candidates])
    ref_paths = [(r["label"], Path(r["file"])) for r in refs.values() if r.get("file") and Path(r["file"]).exists()]
    ref_sheet = contact_sheet(ref_paths) if ref_paths else None
    images = [i for i in (sheet, ref_sheet) if i is not None]
    return text, images


def record(output_id: str, verdict: str, scores: dict, findings: list[str], reviewer: str) -> dict:
    png, rec = read_record(output_id)
    with store.locked(f"record-{output_id}"):
        rec = store.load_json(png.with_suffix(".json"), rec)
        entry = {"at": store.now().isoformat(), "reviewer": reviewer, "verdict": verdict,
                 "scores": scores, "findings": findings}
        rec.setdefault("reviews", []).append(entry)
        picked = [k for k, v in (rec.get("picks") or {}).items() if v]
        if verdict == "reject" and picked and is_independent(reviewer):
            # a reviewer rejecting an image the person already picked is the same disagreement, recorded the same way
            rec.setdefault("overrules", []).append({"stage": picked[-1], "at": entry["at"], "review_verdict": "reject",
                                                    "review_at": entry["at"], "reviewer": reviewer,
                                                    "note": "rejected after it was picked"})
        write_record(png, rec)
    return entry


def is_independent(reviewer: str) -> bool:
    """Whether a recorded reviewer says it was independent of the conversation that made the image. Negations
    ("not independent", "isn't fully independent") and self-reviews ("self check", "main conversation (made these
    images)") count as not independent; saying it did NOT see the main conversation does not."""
    import re as _re
    t = _re.sub(r"[-_]+", " ", reviewer.lower()).replace("\u2019", "").replace("'", "")
    if "independent" not in t:
        return False
    if _re.search(r"\b(not|non|never|isnt|wasnt|arent|werent|hardly)\b(\s+\w+){0,2}\s+independent", t):
        return False
    if any(w in t for w in ("self review", "self check", "made these", "made the images", "made them")):
        return False
    for m in _re.finditer(r"main conversation", t):
        before = t[max(0, m.start() - 40):m.start()]
        if not _re.search(r"\b(not|didnt|did not|never|without|outside|apart from)\b", before):
            return False
    return True


def latest(rec: dict) -> dict | None:
    reviews = rec.get("reviews") or []
    if not reviews:
        return None
    r = reviews[-1]
    scores = [v for v in (r.get("scores") or {}).values() if isinstance(v, (int, float))]
    return {"verdict": r.get("verdict"), "mean_score": round(sum(scores) / len(scores), 2) if scores else None,
            "reviewer": r.get("reviewer")}
