"""Reference images and subjects.

Collections of references live in two kinds of places:
  - the shared library (LIBRARY_DIR): refs/<role folder>/ and subjects/<name>/
  - each project folder: refs/<role folder>/ and subjects/<name>/

A subject is anything whose identity must hold across images (a pet, a product, a person who has
consented). Its folder holds photos/, identity.md (the description added to prompts) and subject.toml
(display name, named photo sets, default license).

Reference ids:
  <stem>            a reference in the current project (or the shared library if unique there)
  lib:<stem>        a reference in the shared library
  <subject>/<stem>  a photo of a subject
  a path            any image file under your home folder (for one-offs)
  an output id      an image this server generated
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import tomli_w

from . import store
from .config import LIBRARY_DIR, user_path
from .images import IMAGE_EXT, RAW_EXT, image_size

ROLE_FOLDERS = {
    "bases": "base", "props": "prop", "backgrounds": "background", "styles": "style",
    "other": "other", "inspiration": "inspiration",
}
FIELDS = ["id", "role", "file", "license", "item_rights", "notes", "notes_verified", "sha256", "width",
          "height", "bytes", "mtime", "added", "missing"]
STEM = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
REF_ID = re.compile(r"^[a-z0-9_][a-z0-9_-]*$")  # file ids may start with "_" (camera files: _DSC2669.jpg)


def stem_id(path: Path) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", path.stem.lower()).strip("-")


@dataclass
class Collection:
    """A folder of references with one manifest: a refs/ tree, or one subject's photos."""
    name: str                      # "lib", a project name, or a subject name
    root: Path                     # folder that file paths are relative to
    folders: dict                  # folder path relative to root -> role
    subject: str = ""              # set for subject collections
    default_license: dict = field(default_factory=dict)  # role -> license text

    @property
    def manifest(self) -> Path:
        return self.root / "manifest.csv"


DELIMITERS: dict[str, str] = {}  # manifest path -> the separator it was saved with (European Excel uses ";")


def load_manifest(path: Path) -> dict[str, dict]:
    """Reads whatever Excel or Numbers saved (UTF-8 with or without BOM, Windows, Mac Roman; comma, semicolon
    or tab separated). Columns the user added are kept."""
    if not path.exists():
        return {}
    raw = path.read_bytes()
    text = ""
    for enc in ("utf-8-sig", "cp1252", "mac_roman"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    first = text.splitlines()[0] if text else ""
    delim = max((",", ";", "\t"), key=first.count) if first else ","
    DELIMITERS[str(path)] = delim
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    reader.fieldnames = [(f or "").strip().lower() for f in (reader.fieldnames or [])]
    if "id" not in reader.fieldnames:
        raise ValueError(f"{path} has no 'id' column in its first row. Expected: {', '.join(FIELDS)}")
    rows = {}
    for row in reader:
        row = {k: (v or "").strip() for k, v in row.items() if k}
        if row.get("id"):
            rows[row["id"]] = row
    return rows


def _serialise(rows: dict[str, dict], delimiter: str = ",") -> str:
    extra = list(dict.fromkeys(k for r in rows.values() for k in r if k not in FIELDS))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS + extra, extrasaction="ignore", delimiter=delimiter)
    w.writeheader()
    for row in sorted(rows.values(), key=lambda r: (r.get("role", ""), r["id"])):
        w.writerow({k: str(row.get(k, "")) for k in FIELDS + extra})
    return buf.getvalue()


def save_manifest(path: Path, rows: dict[str, dict]) -> None:
    # UTF-8 with a byte-order mark: Excel then reads accents correctly, and Numbers ignores the mark
    store.atomic_write(path, "\ufeff" + _serialise(rows, DELIMITERS.get(str(path), ",")))


def _lock_name(c: Collection) -> str:
    return "manifest-" + hashlib.sha1(str(c.manifest).encode()).hexdigest()[:12]


def sync(c: Collection) -> tuple[dict[str, dict], list[str], list[str], set[str]]:
    """Bring the manifest in line with the files. New files are added; changed files are re-hashed and, unless
    the role has a default license, lose their license (it belonged to the old image) and their verified mark.
    Missing files keep their row, flagged. Returns rows, added ids, problems, duplicate ids."""
    with store.locked(_lock_name(c)):
        rows = load_manifest(c.manifest)
        before = _serialise(rows)
        seen: dict[str, str] = {}
        added, problems, dups = [], [], set()
        for folder, role in c.folders.items():
            d = c.root / folder
            d.mkdir(parents=True, exist_ok=True)
            for p in sorted(d.rglob("*")):
                if not p.is_file() or p.name.startswith("."):
                    continue
                if p.suffix.lower() in RAW_EXT:
                    problems.append(f"{p.relative_to(c.root)} is a camera raw file; export a JPEG or TIFF to use it.")
                    continue
                if p.suffix.lower() not in IMAGE_EXT:
                    continue
                rid = stem_id(p)
                rel = p.relative_to(c.root).as_posix()
                if rid in seen:
                    dups.add(rid)
                    problems.append(f"Two files share the id '{rid}' ({seen[rid]} and {rel}); rename one.")
                    continue
                seen[rid] = rel
                st = p.stat()
                old = rows.get(rid) or {}
                if (old.get("file") == rel and old.get("bytes") == str(st.st_size)
                        and old.get("mtime") == f"{st.st_mtime:.0f}" and old.get("sha256")):
                    old["missing"] = ""
                    continue
                try:
                    w, h = image_size(p)
                except Exception as e:
                    problems.append(f"Cannot read {rel}: {e}")
                    continue
                digest = store.sha256_file(p)
                default = c.default_license.get(role, "")
                license_, verified = old.get("license", ""), old.get("notes_verified", "")
                if old and (old.get("role") != role or (old.get("sha256") and old["sha256"] != digest)):
                    if license_ and not default:
                        problems.append(f"'{rid}' changed (new content or moved to {folder}/); its license was "
                                        "cleared, record it again.")
                    license_, verified = "", ""
                rows[rid] = {
                    **old,  # keeps any columns the user added
                    "id": rid, "role": role, "file": rel, "license": license_ or default,
                    "item_rights": old.get("item_rights", ""), "notes": old.get("notes", ""),
                    "notes_verified": verified, "sha256": digest, "width": w, "height": h,
                    "bytes": st.st_size, "mtime": f"{st.st_mtime:.0f}",
                    "added": old.get("added") or datetime.now().strftime("%Y-%m-%d"), "missing": "",
                }
                if not old:
                    added.append(rid)
        for rid, row in rows.items():
            if rid not in seen:
                row["missing"] = "yes"
        if _serialise(rows) != before or not c.manifest.exists():
            save_manifest(c.manifest, rows)
        return rows, added, problems, dups


def update_row(c: Collection, rid: str, **fields) -> dict:
    rows, _, _, _ = sync(c)
    with store.locked(_lock_name(c)):
        rows = load_manifest(c.manifest)
        if rid not in rows:
            raise ValueError(f"No reference '{rid}' in {c.name}.")
        rows[rid].update({k: v for k, v in fields.items() if v is not None})
        save_manifest(c.manifest, rows)
        return rows[rid]


IDENTITY_CAVEAT = "Where this description and the photos disagree, follow the photos."


# ---------------------------------------------------------------- subjects

@dataclass
class Subject:
    name: str
    root: Path
    display_name: str
    kind: str
    sets: dict
    default_set: str
    default_license: str
    identity_verified: str = ""   # who checked identity.md against current photos, and when

    def identity(self) -> str:
        p = self.root / "identity.md"
        if not p.exists():
            return ""
        text = re.sub(r"<!--.*?-->", "", p.read_text(encoding="utf-8"), flags=re.S)
        lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and "TODO" not in ln]
        return "\n".join(lines).strip()

    def collection(self) -> Collection:
        return Collection(name=self.name, root=self.root, folders={"photos": "subject"}, subject=self.name,
                          default_license={"subject": self.default_license})

    def config(self) -> dict:
        cfg = {"display_name": self.display_name, "kind": self.kind, "default_license": self.default_license,
               "identity_verified": self.identity_verified}
        if self.default_set:
            cfg["default_set"] = self.default_set
        if self.sets:
            cfg["sets"] = self.sets
        return cfg

    def save(self) -> None:
        header = ("# Subject settings. sets are named groups of photo ids used with subject_set=\"name:set\".\n"
                  "# identity_verified records who checked identity.md against current photos.\n")
        store.atomic_write(self.root / "subject.toml", header + tomli_w.dumps(self.config()))


def load_subject(path: Path) -> Subject:
    cfg = {}
    if (path / "subject.toml").exists():
        cfg = tomllib.loads((path / "subject.toml").read_text(encoding="utf-8"))
    sets = cfg.get("sets", {})
    if not isinstance(sets, dict) or not all(isinstance(v, list) for v in sets.values()):
        raise ValueError(f"{path / 'subject.toml'}: sets must be a table of lists of photo ids.")
    return Subject(name=path.name, root=path, display_name=str(cfg.get("display_name", path.name)),
                   kind=str(cfg.get("kind", "")), sets=sets, default_set=str(cfg.get("default_set", "")),
                   default_license=str(cfg.get("default_license", "")),
                   identity_verified=str(cfg.get("identity_verified", "")))


def subject_dirs(project_root: Path | None) -> list[Path]:
    dirs = [project_root / "subjects"] if project_root else []
    return dirs + [LIBRARY_DIR / "subjects"]


def find_subjects(project_root: Path | None, problems: list | None = None) -> dict[str, Subject]:
    """Subjects visible from a project (its own subjects/ first, then the shared library). A subject whose
    subject.toml cannot be read is skipped and reported in problems, so one bad file breaks nothing else."""
    found: dict[str, Subject] = {}
    for d in reversed(subject_dirs(project_root)):  # project subjects override library ones of the same name
        if d.is_dir():
            for p in sorted(d.iterdir()):
                if p.is_dir() and STEM.match(p.name):
                    try:
                        found[p.name] = load_subject(p)
                    except Exception as e:
                        if problems is not None:
                            problems.append(f"subject {p.name}: {e}")
    return found


IDENTITY_TEMPLATE = """# {display_name}
<!--
Added word for word to prompts that show {display_name}. Describe, from current photos, what someone who
knows {display_name} would check: overall shape and proportions, colors and where they are, distinctive
marks or details, and any signs of age or wear. Keep it to what the photos show; lines containing TODO
are left out. After editing, record who checked it with set_subject_info(identity_verified=...).
-->
TODO describe from current photos
"""


def create_subject(name: str, display_name: str, kind: str, where: Path, default_license: str) -> tuple[Subject, bool]:
    if not STEM.match(name):
        raise ValueError("Subject names use lowercase letters, digits, - and _ only.")
    root = where / name
    existed = (root / "subject.toml").exists()
    (root / "photos").mkdir(parents=True, exist_ok=True)
    if not existed:
        Subject(name=name, root=root, display_name=display_name, kind=kind, sets={}, default_set="",
                default_license=default_license).save()
    if not (root / "identity.md").exists():
        store.atomic_write(root / "identity.md", IDENTITY_TEMPLATE.format(display_name=display_name))
    return load_subject(root), existed


# ---------------------------------------------------------------- resolving ids

@dataclass
class Ref:
    id: str
    path: Path
    role: str
    kind: str                # ref, subject, output, path
    license: str = ""
    item_rights: str = ""
    notes: str = ""
    notes_verified: str = ""
    subject: str = ""
    shows: list = field(default_factory=list)   # subjects visible in the image


def library_collection() -> Collection:
    return Collection(name="lib", root=LIBRARY_DIR / "refs", folders=dict(ROLE_FOLDERS))


def _from_row(c: Collection, row: dict, qualified: str, kind: str) -> Ref:
    if row.get("missing"):
        raise ValueError(f"'{qualified}' is in the manifest but its file {row['file']} is missing.")
    return Ref(id=qualified, path=c.root / row["file"], role=row["role"], kind=kind, license=row.get("license", ""),
               item_rights=row.get("item_rights", ""), notes=row.get("notes", ""),
               notes_verified=row.get("notes_verified", ""), subject=c.subject,
               shows=[c.subject] if c.subject else [])


def resolve(raw: str, project_collection: Collection | None, project_root: Path | None, find_output) -> Ref:
    rid = (raw or "").strip()
    out = find_output(rid)
    if out is not None:
        return Ref(id=rid, path=out, role="output", kind="output", license="generated by image-studio")
    looks_like_path = rid.startswith(("/", "~")) or (
        "/" in rid and rid.split("/", 1)[0] not in find_subjects(project_root) and Path(rid).suffix.lower() in IMAGE_EXT | RAW_EXT)
    if looks_like_path:
        p = user_path(rid)
        if find_output(p.stem) == p:  # a generated image given by path is that output (edit depth, full size)
            return Ref(id=p.stem, path=p, role="output", kind="output", license="generated by image-studio")
        if not p.is_file():
            raise ValueError(f"No file at {rid}.")
        image_size(p)  # fails clearly on raw or unreadable files
        # a path to a file that is already a reference keeps its license, rights and notes
        candidates = [(project_collection, ""), (library_collection(), "lib:")]
        candidates += [(s.collection(), f"{n}/") for n, s in find_subjects(project_root).items()]
        for c, prefix in candidates:
            if c is None or not p.is_relative_to(c.root):
                continue
            rel = p.relative_to(c.root).as_posix()
            if not any(rel.startswith(f.rstrip("/") + "/") for f in c.folders):
                continue
            rows, _, _, _ = sync(c)
            row = next((r for r in rows.values() if r.get("file") == rel), None)
            if row:
                return _from_row(c, row, prefix + row["id"], "subject" if c.subject else "ref")
        return Ref(id=str(p), path=p, role="other", kind="path")
    if "/" in rid and not looks_like_path:
        subj_name, stem = rid.split("/", 1)
        subjects = find_subjects(project_root)
        if subj_name not in subjects:
            raise ValueError(f"No subject '{subj_name}'. Subjects: {', '.join(subjects) or 'none yet'}.")
        c = subjects[subj_name].collection()
        rows, _, _, dups = sync(c)
        if stem in dups:
            raise ValueError(f"'{rid}' is the id of two files; rename one.")
        if stem not in rows:
            hint = f" If you meant a file in your home folder, write ~/{rid}." if "." in stem else ""
            raise ValueError(f"Subject '{subj_name}' has no photo '{stem}'. Call list_refs(subject='{subj_name}').{hint}")
        return _from_row(c, rows[stem], rid, "subject")
    if rid.startswith("lib:"):
        c, stem = library_collection(), rid[4:]
        rows, _, _, dups = sync(c)
        if stem not in rows or stem in dups:
            raise ValueError(f"No single library reference '{stem}'.")
        return _from_row(c, rows[stem], rid, "ref")
    if not REF_ID.match(rid):
        raise ValueError(f"'{rid}' is not a reference id, an output id or a path.")
    hits = []
    for c in [x for x in (project_collection, library_collection()) if x]:
        rows, _, _, dups = sync(c)
        if rid in dups:
            raise ValueError(f"'{rid}' is the id of two files in {c.name}; rename one.")
        if rid in rows:
            hits.append((c, rows[rid]))
    if not hits:
        raise ValueError(f"No reference, subject photo or output with id '{rid}'. Call list_refs.")
    c, row = hits[0]
    return _from_row(c, row, rid if c.name != "lib" else f"lib:{rid}", "ref")
