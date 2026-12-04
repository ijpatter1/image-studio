---
name: image-studio-release
description: Maintainer routine for image-studio. Use when updating dependencies, checking Replicate for changed or new models, updating models.toml, or building and publishing a new release (the .mcpb extension and the plugin skills).
---

# Updating and releasing image-studio

For the maintainer working in this repo. Users get updates two ways: the extension (`.mcpb`) from GitHub releases, which they install by hand, and the plugin skills, which they get from the marketplace in this repo. A server or `models.toml` fix reaches users only through a release. A skill fix needs a push to `main` with a higher `version` in `plugin/.claude-plugin/plugin.json`; the plugin's version moves on its own and doesn't have to match the server's. Until it's confirmed that Claude picks up a skill change without a version bump, always bump it.

Work in this order and stop at the first step that fails. Report what you found at each step before changing anything that bills money.

## 1. Baseline

- `git status` is clean, and you are on `main` or a branch from it.
- All three test suites pass, one at a time, because the first two share a port:
  `uv run python tests/smoke_test.py`, `uv run python tests/crash_test.py`, `uv run --group qa python tests/units_test.py`.
- Run them again with `uv run -p 3.14 ...` (and any newer Python). Claude desktop installs its own Python for the extension, and on 4 Dec 2026 it chose 3.14, so users may run a newer Python than the one you develop on.

## 2. Replicate

Run `uv run python scripts/check_replicate.py`. It bills nothing and prints three things:

- Entries whose schema no longer matches. Read the model's page at `https://replicate.com/<slug>/llms.txt` and its live schema, then fix the entry in `models.toml`: field names, value lists, size tables, limits. Update the "read <date>" line at the top of the file.
- The schema check can't see a retired model: Replicate keeps the page and schema but answers `410 Gone` to every run (google/imagen-4, Dec 2026). If users report a 410, remove the entry.
- Entries whose latest version changed since the baseline in `replicate-versions.json`. A new version can change behaviour without breaking the schema. Read the page for changes in limits, sizes or price, and update `notes` and `price`. If behaviour matters for a model's `notes` (speed, real output sizes, how much an edit redraws), measure it with one cheap real call. Say what it will cost first and get the maintainer's yes.
- Image models in Replicate's image collections that `models.toml` doesn't have, most-run first. Don't add them all. Propose at most a few, each with a reason (it leads an editing or text-to-image ranking, or it fills a gap such as a faithful upscaler), and add only the ones the maintainer picks. A new entry follows the field guide at the top of `models.toml`.

Then run `uv run python -m studio.server --check`. It needs the token in `.env` and confirms every entry against the live schemas.

## 3. Dependencies

- `uv lock --upgrade`, then `uv sync --group qa --group dev`, then the three test suites again.
- `mcp` is pinned on purpose (`mcp==1.30.0` in `pyproject.toml`), because the 2.x SDK renamed the server class and other APIs. Before moving the pin, read the MCP Python SDK release notes from the 1.30.0 tag on, and change the pin only with tests passing. If it's a major version, make it its own release.
- Summarise what moved in `uv.lock`: the package, old version and new version, for direct dependencies only.

## 4. Version and build

- Choose the version. Patch for model entry fixes and dependency bumps. Minor for new tools, new models or changed behaviour.
- Set it in `pyproject.toml` and `manifest.json`, then run `uv lock` so the lock file records the new version. If any skill changed, bump `plugin/.claude-plugin/plugin.json` too.
- `./scripts/build_extension.sh`. It checks the two versions agree and `uv.lock` is current, validates the manifest, packs `dist/image-studio-<version>.mcpb`, and checks the bundle has no `.env`, token or local-only folders.
- Install test, the one step only the maintainer can do. Wait for it.
  - First turn off any from-source image-studio entry in Claude desktop's config, so two servers don't run the same tools and share `~/.image-studio`.
  - Install the `.mcpb` (double-click it), start a new chat, and run the plugin's check skill. `studio_info` should show the new version, a working token with `token_from: extension settings`, and a `library` path inside the chosen image folder. `list_models(check=true)` should show every entry ok.
  - For a release that changes packaging, `manifest.json` or dependencies, repeat the install on a macOS user account with no uv, Python or Homebrew. The first launch downloads Python and the dependencies, so note whether Claude desktop waits long enough or times out.

## 5. Publish

- Get an independent review of the full diff since the last release tag, from a subagent that hasn't seen this work. Give it the diff and this skill, and ask for anything that would break users or leak a secret.
- `uv run python scripts/check_replicate.py --record` to make today's versions the new baseline. It refuses if any model failed the check. Then commit everything, including `replicate-versions.json` and `uv.lock`.
- Tag `v<version>` and push the commit and the tag.
- `gh release create v<version> dist/image-studio-<version>.mcpb --title "image-studio <version>" --notes-file <notes>`. Write the notes for users, not developers: which models were fixed or added, and what changed for them. The check skill reads these notes and shows them to users.

## Rules

- Never commit `.env`, anything in `dev/`, or files with personal paths. `build_extension.sh` checks the bundle, and `git status` shows what will be committed.
- Keep `models.toml` comments and `notes` factual and dated, and give a source for each limit or price.
- Don't change user-facing behaviour in a patch release.
