"""Turns the request and its labelled inputs into the prompt sent to the model."""

from __future__ import annotations

from .library import IDENTITY_CAVEAT, Ref, Subject
from .projects import Project

ROLE_ORDER = ["source", "base", "subject", "layout", "style", "prop", "background", "other"]
SENDABLE_ROLES = set(ROLE_ORDER)

TEMPLATES = {
    "source": "Image {n} is the current image{of}. Change only what the instructions describe and keep everything "
              "else the same.",
    "base": "Image {n} is the base photo{of}{note}. Keep the position, pose or orientation, proportions and "
            "identifying details of {who} exactly as photographed; adjust only the lighting so {who} fits the new "
            "scene. Replace everything else with the new scene.{placeholders}",
    "base_placeholders": " Objects in this photo that stand in for the objects in the prop images are placeholders: "
                         "replace them with the objects shown in those images.",
    "subject": "Image {n} is a photo of {who}{note}. Use it to keep {who}'s appearance exact.{not_pose}",
    "subject_not_pose": " Do not copy its pose or background.",
    "layout": "Image {n} is the approved layout{note}. Match its composition, objects, setting and lighting."
              "{match_subject}",
    "layout_match_subject": " {who} must match image(s) {subject_images}, not the version in this image.",
    "style": "Image {n} is a style reference{note}. Match its lighting, color palette, finish and medium. "
             "Ignore its subject and content.",
    "prop": "Image {n} shows an object{note}. Reproduce the object itself faithfully; use only the object and "
            "ignore any hands, people, floor or surroundings in that photo.",
    "background": "Image {n} is a setting reference{note}. Use it for the environment; leave out any people, "
                  "hands and clutter in it.",
    "other": "Image {n} is a reference{of}{note}.",
    "note": " ({notes}; if this description and the image disagree, follow the image)",
}


def order_inputs(inputs: list[tuple[str, Ref]]) -> list[tuple[str, Ref]]:
    # a role outside ROLE_ORDER (an inspiration image) sorts last, so the input check can refuse it by name
    return sorted(inputs, key=lambda x: ROLE_ORDER.index(x[0]) if x[0] in ROLE_ORDER else len(ROLE_ORDER))


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def described(names: list[str], describe: bool | list[str] = True) -> list[str]:
    """The subjects whose written description goes in the prompt: all of those named (True), none (False), or only
    the ones listed."""
    if describe is True or describe is None:
        return list(names)
    if describe is False:
        return []
    return [s for s in names if s in describe]


def assemble(project: Project, inputs: list[tuple[str, Ref]], request: str, subjects: dict[str, Subject],
             extra_subjects: list[str], editing: bool, use_briefs: bool,
             placeholders: bool, describe: bool | list[str] = True) -> tuple[str, list[str]]:
    """Returns the prompt and the names of the subjects it is about: those shown in an input (ref.shows) plus
    those named explicitly. Each one's description is included unless describe leaves it out."""
    t = {**TEMPLATES, **project.prompts}
    names = list(dict.fromkeys([s for _, r in inputs for s in r.shows] + list(extra_subjects)))
    display = {s: (subjects[s].display_name if s in subjects else s) for s in names}

    def who_of(ref: Ref) -> str:
        return _join([display[s] for s in ref.shows]) if ref.shows else "the main subject"

    # which inputs show each subject's true appearance (subject photos and base photos)
    evidence: dict[str, list[str]] = {}
    for n, (role, ref) in enumerate(inputs, 1):
        if role in ("subject", "base"):
            for s in ref.shows:
                evidence.setdefault(s, []).append(str(n))
    has_props = any(role == "prop" for role, _ in inputs)
    has_scene_source = any(role in ("base", "layout") for role, _ in inputs)
    lines = []
    for n, (role, ref) in enumerate(inputs, 1):
        who = who_of(ref)
        note = t["note"].format(notes=ref.notes) if ref.notes else ""
        match = "".join(t["layout_match_subject"].format(who=display[s], subject_images=", ".join(evidence[s]))
                        for s in ref.shows if s in evidence) if role == "layout" else ""
        lines.append(t[role].format(
            n=n, who=who, note=note, of=f" of {who}" if ref.shows else "",
            placeholders=t["base_placeholders"] if placeholders and has_props else "",
            not_pose=t["subject_not_pose"] if has_scene_source else "",
            match_subject=match,
        ))
    parts = []
    if lines:
        parts.append("Inputs:\n" + "\n".join(lines))
    parts.append(("Instructions:\n" if editing else "Request:\n") + request.strip())
    for s in described(names, describe):
        if s in subjects and subjects[s].identity():
            parts.append(f"About {display[s]} ({IDENTITY_CAVEAT.lower().rstrip('.')}):\n{subjects[s].identity()}")
    if use_briefs:
        for title, body in project.brief_blocks(editing):
            parts.append(f"{title}:\n{body}")
    return "\n\n".join(parts), names


ROLE_FIELDS = {"n", "who", "note", "of", "placeholders", "not_pose", "match_subject"}
TEMPLATE_FIELDS = {**{r: ROLE_FIELDS for r in ROLE_ORDER}, "note": {"notes"},
                   "layout_match_subject": {"who", "subject_images"}, "base_placeholders": set(), "subject_not_pose": set()}


def _fields(text: str, depth: int = 0):
    import string
    for _, field, spec, conversion in string.Formatter().parse(text):
        if field is not None:
            if spec or conversion:
                raise ValueError(f"{{{field}}} has a format spec or conversion; placeholders must be plain")
            yield field


def check_templates(templates: dict) -> tuple[dict, list[str]]:
    """Project overrides under [prompts]: returns the usable ones and a problem per one left out. Only the
    placeholders that template receives are allowed, with no attribute or index access, also inside format specs."""
    good, problems = {}, []
    for role, text in templates.items():
        if role not in TEMPLATE_FIELDS:
            problems.append(f"[prompts] {role}: not a template name, ignored; names: {', '.join(TEMPLATE_FIELDS)}")
            continue
        try:
            bad = [f for f in _fields(str(text)) if f not in TEMPLATE_FIELDS[role]]
        except ValueError as e:
            problems.append(f"[prompts] {role}: {e}; the default is used")
            continue
        if bad:
            allowed = ", ".join("{" + f + "}" for f in sorted(TEMPLATE_FIELDS[role])) or "none"
            problems.append(f"[prompts] {role} uses {{{bad[0]}}}; allowed: {allowed} (literal braces are {{{{ and }}}}); "
                            "the default is used")
            continue
        good[role] = str(text)
    return good, problems
