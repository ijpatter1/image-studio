---
name: image-studio-release
description: Maintainer routine for image-studio. Use when updating dependencies, checking Replicate for changed or new models, updating models.toml, or building and publishing a new release (the .mcpb extension and the plugin skills).
---

# Updating and releasing image-studio

For the maintainer working in this repo. Users install one thing: the extension (`.mcpb`) from GitHub releases. It carries the server and its guides (`studio/guides/`, served by the `guide` tool, the + menu prompts and the server instructions), so every change, guidance included, reaches extension users only through a release. The plugin in `plugin/` is optional, for Cowork and Claude Code; its skills are copies of the guides. A guide change reaches plugin users with a push to `main` and a higher `version` in `plugin/.claude-plugin/plugin.json`, which moves on its own.

Work in this order and stop at the first step that fails. Report what you found at each step before changing anything that bills money.

## 1. Baseline

- `git status` is clean, and you are on `main` or a branch from it.
- All four test suites pass, one at a time, because the smoke, crash and direct tests share a port:
  `uv run python tests/smoke_test.py`, `uv run python tests/crash_test.py`, `uv run --group qa python tests/units_test.py`,
  `uv run python tests/direct_test.py`.
- Run them again with `uv run -p 3.14 ...` (and any newer Python). Claude desktop installs its own Python for the extension, and on 4 Dec 2026 it chose 3.14, so users may run a newer Python than the one you develop on.

## 2. Replicate

Run `uv run python scripts/check_replicate.py`. It bills nothing and prints three things:

- Entries whose schema no longer matches. Read the model's page at `https://replicate.com/<slug>/llms.txt` and its live schema, then fix the entry in `models.toml`: field names, value lists, size tables, limits. Update the "read <date>" line at the top of the file.
- The schema check can't see a retired model: Replicate keeps the page and schema but answers `410 Gone` to every run (google/imagen-4, Dec 2026). If users report a 410, remove the entry.
- Entries whose latest version changed since the baseline in `replicate-versions.json`. A new version can change behaviour without breaking the schema. Read the page for changes in limits, sizes or price, and update `notes` and `price`. `notes` carry only what the provider publishes, dated and with its source. Never put our own test results in them: other people's Claude reads these notes and would treat one small test as fact. A live call may still check that an entry works (sizes, limits), but its results stay out of the notes.
- When a newer model in the same family arrives, check whether it supersedes an older entry: it must be at least as good in every way, price, speed, sizes, aspects, references and options included, with no case where the older one is the better choice. Only then set `replaced_by` and a dated, sourced `deprecated` on the older entry. A deprecated model still runs when named; Claude stops suggesting it. Remove the entry later, in its own release, once nothing needs it.
- Image models in Replicate's image collections that `models.toml` doesn't have, most-run first. Don't add them all. Propose at most a few, each with a reason (it leads an editing or text-to-image ranking, or it fills a gap such as a faithful upscaler), and add only the ones the maintainer picks. A new entry follows the field guide at the top of `models.toml`.

Then run `uv run python -m studio.server --check`. It needs the token in `.env` and confirms every entry against the live schemas.

## 3. Dependencies

- `uv lock --upgrade`, then `uv sync --group qa --group dev`, then the four test suites again.
- `mcp` is pinned on purpose (`mcp==1.30.0` in `pyproject.toml`), because the 2.x SDK renamed the server class and other APIs. Before moving the pin, read the MCP Python SDK release notes from the 1.30.0 tag on, and change the pin only with tests passing. If it's a major version, make it its own release.
- Summarise what moved in `uv.lock`: the package, old version and new version, for direct dependencies only.

## 4. Version and build

- Choose the version. Patch for model entry fixes and dependency bumps. Minor for new tools, new models or changed behaviour.
- Guidance lives in `studio/guides/` and nowhere else. After editing a guide, run `python3 scripts/sync_guides.py` so the plugin's skills match; the build refuses if they don't.
- Set it in `pyproject.toml` and `manifest.json`, then run `uv lock` so the lock file records the new version. If any skill changed, bump `plugin/.claude-plugin/plugin.json` too.
- `./scripts/build_extension.sh`. It checks the two versions agree, `uv.lock` is current and the plugin's skills match the guides, validates the manifest, packs `dist/image-studio-<version>.mcpb` plus the fixed-name copy `dist/image-studio.mcpb`, and checks the bundle has the guides and no `.env`, token or local-only folders.
- Install test, the one step only the maintainer can do. Wait for it.
  - First turn off any from-source image-studio entry in Claude desktop's config, so two servers don't run the same tools and share `~/.image-studio`.
  - Install `dist/image-studio.mcpb` (double-click it) with the token left empty. In a new chat, `studio_info` should say no token set (not "rejected"), which confirms how Claude desktop passes an empty optional setting.
  - Say "set up image-studio" and follow the setup guide to the end: paste the token under Settings, then Plugins, then image-studio, and check that `studio_info` then shows ok with `token_from: extension settings` and a `library` path inside the chosen image folder. Note whether the token was picked up in the same chat or needed a new one, and keep the setup guide's step 5 true to what happened.
  - Pick Check image-studio from the + menu: `list_models(check=true)` should show every entry ok.
  - For a release that changes packaging, `manifest.json` or dependencies, repeat the install on a macOS user account with no uv, Python or Homebrew. The first launch downloads Python and the dependencies, so note whether Claude desktop waits long enough or times out.

## 5. Publish

- Get an independent review of the full diff since the last release tag, from a subagent that hasn't seen this work. Give it the diff and this skill, and ask for anything that would break users or leak a secret.
- `uv run python scripts/check_replicate.py --record` to make today's versions the new baseline. It refuses if any model failed the check. Then commit everything, including `replicate-versions.json` and `uv.lock`.
- Tag `v<version>` and push the commit and the tag.
- `gh release create v<version> dist/image-studio.mcpb --title "image-studio <version>" --notes-file <notes>`. Upload it under exactly that name: the README, the setup guide and the check guide all link to `.../releases/latest/download/image-studio.mcpb`, which GitHub points at the newest release's file of that name. Write the notes for users, not developers: which models were fixed or added, and what changed for them. The check guide reads these notes and shows them to users.
- After the release, open https://github.com/ijpatter1/image-studio/releases/latest/download/image-studio.mcpb in a logged-out browser and check it downloads.

## Rules

- Never commit `.env`, anything in `dev/`, or files with personal paths. `build_extension.sh` checks the bundle, and `git status` shows what will be committed.
- Keep `models.toml` comments and `notes` factual and dated, and give a source for each limit or price. `notes` hold provider-published facts only, never our own tests.
- Don't change user-facing behaviour in a patch release.
