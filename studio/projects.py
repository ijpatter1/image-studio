"""Projects: a folder with project.toml that sets subjects, slots, model, briefs, prompts, rubric, guards, outputs.

Example project.toml:

    name = "spring-campaign"
    description = "Product shots for the spring email"
    subjects = ["mug"]                  # subject folders (project subjects/ or the shared library)
    slots = ["01-hero", "02-detail"]    # optional; when set, every generation names its slot
    default_model = "sunburst"
    output_dir = "out"                  # relative to the project, or a folder under your home folder
    rubric = "review/rubric.md"         # optional; added to the review rubric
    rubric_profile = "photo"            # general, photo, diagram or product
    briefs = [                          # text added to prompts, in order
        { file = "brief/style.md", in_edits = false },
        "brief/rules.md",
    ]

    [role_folders]                      # extra refs/ folders and the role their images play
    poses = "base"

    [default_license]                   # license recorded automatically for new files of a role
    base = "own photo"

    [prompts]                           # optional overrides of the line written for each input role
    style = "Image {n} is the series style reference{note}. Match its light and palette; ignore its content."

    default_upscaler = "topaz"          # optional; the upscaler upscale uses when none is named
    independent_review = false          # optional; true asks for a review_packet subagent after each round

    [print]                             # optional; the printed size, so upscale(target="print") knows the pixels
    width_in = 8
    height_in = 8
    bleed_in = 0.125                    # added on every side
    dpi = 300
    sharpen = "none"                    # none or light: output sharpening on the print copy

    [guards]
    require_license = true              # refuse inputs without a recorded license
    final_min_px = 2048                 # both sides of an image marked final must be at least this
    max_images_per_call = 8
    max_cost_per_call = 2.0             # US dollars, for models with a known price
    max_edit_depth = 1                  # edits allowed on top of a generated image
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import tomli_w

from . import store
from .config import DEFAULT_MODEL, OUTPUT_DIR, user_path
from .library import ROLE_FOLDERS, STEM, Collection

GUARD_DEFAULTS = {"require_license": True, "final_min_px": 0, "max_images_per_call": 8,
                  "max_cost_per_call": 5.0, "max_edit_depth": 2}
ONE_OFF_GUARDS = {"require_license": False, "final_min_px": 0, "max_images_per_call": 4,
                  "max_cost_per_call": 2.0, "max_edit_depth": 3}
RUBRIC_PROFILES = ("general", "photo", "diagram", "product", "illustration")
SPEC_DIRS = ("brief/", "review/", "specs/")


@dataclass
class Project:
    name: str
    root: Path | None
    description: str = ""
    subjects: list = field(default_factory=list)
    slots: list = field(default_factory=list)
    default_model: str = DEFAULT_MODEL
    output_dir: Path = OUTPUT_DIR
    rubric: str = ""
    rubric_profile: str = "general"
    briefs: list = field(default_factory=list)
    role_folders: dict = field(default_factory=dict)
    default_license: dict = field(default_factory=dict)
    prompts: dict = field(default_factory=dict)
    guards: dict = field(default_factory=lambda: dict(ONE_OFF_GUARDS))
    problems: list = field(default_factory=list)   # settings that were ignored, shown by list_projects
    input_background: str = ""                      # colour transparent inputs are put on; "keep" sends alpha
    groups: list = field(default_factory=list)      # [[groups]]: briefs and rubric for some slots only
    default_upscaler: str = ""                      # upscaler used when upscale names none
    independent_review: bool = False                # true: prompt for a review_packet subagent after each round
    print_spec: dict = field(default_factory=dict)  # [print]: width_in, height_in, bleed_in, dpi, sharpen

    def print_px(self) -> tuple[int, int] | None:
        """The printed size in pixels, bleed included, or None when the project sets no [print] size."""
        s = self.print_spec
        if not s:
            return None
        bleed = 2 * s["bleed_in"]
        return round((s["width_in"] + bleed) * s["dpi"]), round((s["height_in"] + bleed) * s["dpi"])

    def background(self) -> str | None:
        from .config import INPUT_BACKGROUND
        value = self.input_background or INPUT_BACKGROUND
        return None if value.lower() == "keep" else value

    @property
    def is_one_off(self) -> bool:
        return self.root is None

    def collection(self) -> Collection | None:
        if self.root is None:
            return None
        folders = {f"refs/{k}": v for k, v in {**ROLE_FOLDERS, **self.role_folders}.items()}
        return Collection(name=self.name, root=self.root, folders=folders, default_license=self.default_license)

    def slot_folder(self, slot: str | None) -> Path:
        if self.root is None:
            folder = self.output_dir / datetime.now().strftime("%Y-%m-%d")
        elif self.slots:
            if not slot:
                raise ValueError(f"Project {self.name} has slots; pass one of: {', '.join(self.slots)} "
                                 "(or leave the project out for a one-off).")
            folder = self.output_dir / self.match_slot(slot)
        else:
            name = (slot or "misc").strip().lower()
            if not STEM.match(name):
                raise ValueError("Slot names use lowercase letters, digits, - and _ only.")
            folder = self.output_dir / name
        folder = folder.resolve()
        if not folder.is_relative_to(self.output_dir) or folder == self.output_dir:
            raise ValueError(f"Slot '{slot}' does not name a folder inside {self.output_dir}.")
        return folder

    def match_slot(self, slot: str) -> str:
        s = slot.strip().lower()
        for full in self.slots:
            num, _, name = full.partition("-") if re.match(r"^\d+-", full) else ("", "", full)
            if s in (full, name) or (num and s.isdigit() and int(s) == int(num)):
                return full
        raise ValueError(f"Unknown slot '{slot}' for {self.name}. Slots: {', '.join(self.slots)}.")

    def inside(self, file: str) -> Path | None:
        """A path from project.toml, only if it stays inside the project folder."""
        if not self.root or not file:
            return None
        p = (self.root / file).resolve()
        return p if p.is_relative_to(self.root.resolve()) else None

    def _brief_text(self, file: str) -> str:
        p = self.inside(file)
        if not p or not p.exists():
            return ""
        text = re.sub(r"<!--.*?-->", "", p.read_text(encoding="utf-8"), flags=re.S)
        lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and "TODO" not in ln]
        return "\n".join(lines).strip()

    def brief_blocks(self, editing: bool) -> list[tuple[str, str]]:
        out = []
        for item in self.briefs:
            spec = {"file": item} if isinstance(item, str) else dict(item)
            if editing and not spec.get("in_edits", True):
                continue
            body = self._brief_text(spec["file"])
            if body:
                out.append((spec.get("title") or Path(spec["file"]).stem.replace("-", " ").capitalize(), body))
        return out

    def for_slot(self, slot: str | None) -> "Project":
        """This project as seen from one slot: the briefs and rubric of every [[groups]] entry whose slots match
        it (names or patterns with *), applied in order. A group's briefs are added after the project's, or
        replace them with replace_briefs = true; its rubric and rubric_profile replace the project's."""
        import copy
        import fnmatch
        if not slot or not self.groups:
            return self
        out = copy.copy(self)
        briefs = list(self.briefs)
        for g in self.groups:
            if not any(fnmatch.fnmatchcase(slot, pat) for pat in g.get("slots", [])):
                continue
            briefs = (list(g.get("briefs", [])) if g.get("replace_briefs") else briefs + list(g.get("briefs", [])))
            if g.get("rubric"):
                out.rubric = g["rubric"]
            if g.get("rubric_profile"):
                out.rubric_profile = g["rubric_profile"]
        out.briefs = briefs
        return out

    def summary(self) -> dict:
        return {"project": self.name, "folder": str(self.root) if self.root else None,
                "description": self.description, "subjects": self.subjects, "slots": self.slots,
                "default_model": self.default_model, "output_dir": str(self.output_dir),
                "briefs": self.briefs, "rubric": self.rubric or None, "rubric_profile": self.rubric_profile,
                "groups": self.groups or None,
                "default_upscaler": self.default_upscaler or None, "independent_review": self.independent_review,
                "print": ({**self.print_spec, "pixels": "x".join(map(str, self.print_px()))} if self.print_spec else None),
                "guards": self.guards, "role_folders": {**ROLE_FOLDERS, **self.role_folders},
                "problems": self.problems or None}


def one_off() -> Project:
    return Project(name="one-off", root=None)


def _check_slots(slots) -> list[str]:
    if not isinstance(slots, list) or not all(isinstance(s, str) and STEM.match(s) for s in slots):
        raise ValueError("slots must be a list of names using lowercase letters, digits, - and _ only "
                         "(for example '01-hero').")
    return slots


def _background(value, problems: list) -> str:
    value = str(value or "")
    if not value or value.lower() == "keep" or re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value
    problems.append(f"input_background must be 'keep' or a colour like '#FFFFFF', not {value!r}; the default is used")
    return ""


def _print_spec(raw, problems: list) -> dict:
    """[print] as numbers, or {} (with the reason in problems) when it is missing or unusable."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        problems.append("[print] must be a table; ignored")
        return {}
    try:
        spec = {"width_in": float(raw["width_in"]), "height_in": float(raw["height_in"]),
                "bleed_in": float(raw.get("bleed_in", 0)), "dpi": int(raw.get("dpi", 300)),
                "sharpen": str(raw.get("sharpen", "none"))}
    except (KeyError, TypeError, ValueError):
        problems.append("[print] needs width_in and height_in as numbers (bleed_in, dpi and sharpen are optional); ignored")
        return {}
    if spec["width_in"] <= 0 or spec["height_in"] <= 0 or spec["bleed_in"] < 0 or not 72 <= spec["dpi"] <= 1200:
        problems.append("[print] sizes must be positive and dpi between 72 and 1200; ignored")
        return {}
    if spec["sharpen"] not in ("none", "light"):
        problems.append("[print] sharpen must be none or light; using none")
        spec["sharpen"] = "none"
    return spec


def load_project(root: Path) -> Project:
    cfg = tomllib.loads((root / "project.toml").read_text(encoding="utf-8"))
    out = Path(str(cfg.get("output_dir", "out"))).expanduser()
    out_path = user_path(str(out if out.is_absolute() else root / out))
    profile = cfg.get("rubric_profile", "general")
    if profile not in RUBRIC_PROFILES:
        raise ValueError(f"rubric_profile must be one of {', '.join(RUBRIC_PROFILES)}.")
    from .prompts import check_templates
    templates, template_problems = check_templates(cfg.get("prompts", {}))
    for f in [cfg.get("rubric", "")] + [b if isinstance(b, str) else dict(b).get("file", "") for b in cfg.get("briefs", [])]:
        if f and not (root / f).resolve().is_relative_to(root.resolve()):
            raise ValueError(f"{f} is outside the project folder; briefs and the rubric must be inside it.")
    groups = _check_groups(cfg.get("groups", []), root, cfg.get("slots", []), template_problems)
    name = str(cfg.get("name", root.name))
    if not STEM.match(name):
        raise ValueError("name uses lowercase letters, digits, - and _ only.")
    return Project(
        name=name, root=root, description=str(cfg.get("description", "")),
        subjects=list(cfg.get("subjects", [])), slots=_check_slots(cfg.get("slots", [])),
        default_model=cfg.get("default_model", DEFAULT_MODEL), output_dir=out_path,
        rubric=cfg.get("rubric", ""), rubric_profile=profile, briefs=cfg.get("briefs", []),
        role_folders=cfg.get("role_folders", {}), default_license=cfg.get("default_license", {}),
        prompts=templates, guards={**GUARD_DEFAULTS, **cfg.get("guards", {})}, problems=template_problems,
        input_background=_background(cfg.get("input_background", ""), template_problems), groups=groups,
        default_upscaler=str(cfg.get("default_upscaler", "")),
        independent_review=bool(cfg.get("independent_review", False)),
        print_spec=_print_spec(cfg.get("print"), template_problems),
    )


def _check_groups(raw, root: Path, slots: list, problems: list) -> list:
    """[[groups]] entries that are usable; each problem is reported and the entry (or field) left out."""
    import fnmatch
    if not isinstance(raw, list):
        problems.append("groups must be a list of [[groups]] tables; ignored")
        return []
    good = []
    for n, g in enumerate(raw, 1):
        if not isinstance(g, dict) or not g.get("slots"):
            problems.append(f"[[groups]] entry {n} has no slots; ignored")
            continue
        g = dict(g)
        pats = [str(x) for x in (g["slots"] if isinstance(g["slots"], list) else [g["slots"]])]
        g["slots"] = pats
        if slots and not any(fnmatch.fnmatchcase(str(s), pat) for pat in pats for s in slots):
            problems.append(f"[[groups]] entry {n}: slots {pats} match none of the project's slots")
        files = [b if isinstance(b, str) else dict(b).get("file", "") for b in g.get("briefs", [])] + [g.get("rubric", "")]
        if any(f and not (root / f).resolve().is_relative_to(root.resolve()) for f in files):
            problems.append(f"[[groups]] entry {n} names a file outside the project folder; ignored")
            continue
        for f in files:
            if f and not (root / f).exists():
                problems.append(f"[[groups]] entry {n}: {f} does not exist yet; it is skipped until it does")
        if g.get("rubric_profile") and g["rubric_profile"] not in RUBRIC_PROFILES:
            problems.append(f"[[groups]] entry {n}: rubric_profile must be one of {', '.join(RUBRIC_PROFILES)}; left out")
            g.pop("rubric_profile")
        good.append(g)
    return good


def all_projects(problems: list | None = None) -> dict[str, Project]:
    """Registered projects. One that cannot be read is skipped and reported in problems."""
    found = {}
    for raw in store.registered_projects():
        root = Path(raw)
        if not (root / "project.toml").exists():
            if problems is not None:
                problems.append(f"{root}: no project.toml (moved or deleted?)")
            continue
        try:
            p = load_project(root)
        except Exception as e:
            if problems is not None:
                problems.append(f"{root / 'project.toml'}: {e}")
            continue
        if p.name in found and problems is not None:
            problems.append(f"two registered projects are named {p.name}: {found[p.name].root} and {root}")
        found.setdefault(p.name, p)
    return found


def get_project(name: str | None, root: str | None = None) -> Project:
    """A project by name, or for an output's record by the folder it was made in (survives a rename)."""
    if not name or name == "one-off":
        return one_off()
    problems: list[str] = []
    projects = all_projects(problems)
    if root:
        want = Path(root).resolve()
        for raw in store.registered_projects():  # every registered folder, even one whose name another project took
            if Path(raw).resolve() == want and (want / "project.toml").exists():
                try:
                    return load_project(want)
                except Exception:
                    break
    if name in projects:
        return projects[name]
    if root:
        try:
            r = user_path(root)
        except ValueError:
            r = None
        if r and (r / "project.toml").exists():
            return load_project(r)
    hint = f" Problems: {'; '.join(problems)}." if problems else ""
    raise ValueError(f"Unknown project '{name}'. Projects: {', '.join(projects) or 'none registered'} "
                     f"(create_project or register_project adds one).{hint}")


def create_project(folder: str, name: str, description: str, subjects: list[str], slots: list[str],
                   default_model: str, output_dir: str, rubric_profile: str = "general") -> tuple[Project, bool]:
    root = user_path(folder)
    if not STEM.match(name):
        raise ValueError("Project names use lowercase letters, digits, - and _ only.")
    _check_slots(slots)
    existed = (root / "project.toml").exists()
    if not existed:
        check_name_free(name, root)
        out = Path(output_dir).expanduser()
        user_path(str(out if out.is_absolute() else root / out))  # refuse a bad output folder before writing anything
        root.mkdir(parents=True, exist_ok=True)
        cfg = {"name": name, "description": description, "subjects": subjects, "slots": slots,
               "default_model": default_model, "output_dir": output_dir,
               "briefs": [{"file": "brief/style.md", "in_edits": False}, "brief/rules.md"],
               "rubric_profile": rubric_profile,
               "guards": {"require_license": True, "max_images_per_call": 8, "max_edit_depth": 1}}
        store.atomic_write(root / "project.toml", "# See the image-studio README for every setting.\n" + tomli_w.dumps(cfg))
        for f, text in (("brief/style.md", "# Style\n<!-- Added to generation prompts (not edits). -->\nTODO\n"),
                        ("brief/rules.md", "# Rules\n<!-- Added to every prompt. -->\nTODO\n")):
            if not (root / f).exists():
                store.atomic_write(root / f, text)
        for folder_name in ROLE_FOLDERS:
            (root / "refs" / folder_name).mkdir(parents=True, exist_ok=True)
        (root / "specs").mkdir(exist_ok=True)
    p = load_project(root)  # validates before registering
    check_name_free(p.name, root)
    store.register_project(root)
    return p, existed


def check_name_free(name: str, root: Path) -> None:
    other = all_projects().get(name)
    if other and other.root and other.root.resolve() != root.resolve():
        raise ValueError(f"A project named {name} is already registered at {other.root}; pick another name "
                         "(or unregister_project the other one).")


def unregister(name_or_folder: str) -> str:
    projects = all_projects()
    target = str(projects[name_or_folder].root) if name_or_folder in projects else str(user_path(name_or_folder))
    with store.locked("projects"):
        items = store.load_json(store.PROJECTS_FILE, [])
        if target not in items:
            raise ValueError(f"{name_or_folder} is not registered. Registered: {', '.join(items) or 'none'}.")
        store.save_json(store.PROJECTS_FILE, [i for i in items if i != target])
    return target
