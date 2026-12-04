"""Copy the guides in studio/guides into the plugin's skills, so both ways of getting them say the same thing.

    python3 scripts/sync_guides.py           # write plugin/skills/<name>/SKILL.md from studio/guides/<name>.md
    python3 scripts/sync_guides.py --check   # exit 1 if any skill differs from its guide (build_extension.sh runs this)

studio/guides is the single source: the extension serves those files through its guide tool and its prompts.
Edit the guides, never the skill files.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESCRIPTIONS = {
    "setup": "Get someone started with image-studio, the Claude desktop extension for making and editing images "
             "through Replicate. Use when they want to install image-studio, connect or create their Replicate "
             "account, or set it up for what they are making (one-off images, a pet or product across many images, "
             "a printed calendar or cards, game or app art), or when the image-studio tools are missing or have no "
             "Replicate token.",
    "check": "Check that image-studio is working and up to date. Use when image-studio tools fail or a model refuses "
             "requests, when the person asks whether image-studio needs updating, or when they ask what changed in a "
             "new version.",
    "workflows": "Use when doing image work with the image-studio tools: setting up a project, running a round that "
                 "ends with the person's picks, cropping and upscaling finals, pixel-art assets, or bringing outside "
                 "work back in.",
}


def skill_text(name: str) -> str:
    body = (ROOT / "studio" / "guides" / f"{name}.md").read_text(encoding="utf-8")
    return f"---\nname: {name}\ndescription: {DESCRIPTIONS[name]}\n---\n\n{body}"


def main() -> int:
    check = "--check" in sys.argv
    stale = []
    for name in DESCRIPTIONS:
        path = ROOT / "plugin" / "skills" / name / "SKILL.md"
        want = skill_text(name)
        have = path.read_text(encoding="utf-8") if path.exists() else None
        if have == want:
            continue
        if check:
            stale.append(str(path.relative_to(ROOT)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(want, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
    if stale:
        print("Out of date (run python3 scripts/sync_guides.py): " + ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
