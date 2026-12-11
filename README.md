# image-studio

A local MCP server that gives Claude desktop image generation and editing through Replicate, with a choice of models. It handles one-off images (a diagram, a mood board) and full projects (a social media campaign, a product shoot) with recurring subjects, briefs, review and guards.

## Get started

You need a Mac with the Claude desktop app.

1. [Download image-studio](https://github.com/ijpatter1/image-studio/releases/latest/download/image-studio.mcpb).
2. Double-click the file, then Install. You can leave the Replicate token empty.
3. Switch it on: in Claude desktop, open Settings, then Plugins, search for image-studio, and switch it on.
4. Start a new chat and say "set up image-studio".

Claude takes it from there: creating a free Replicate account if you don't have one, where to paste its token, and your first image. Some models are free to try on a new Replicate account. Every other model needs billing set up on Replicate, and each image is billed to your account.

To update, ask Claude to "check image-studio". It says whether a newer version exists and what changed.

### What's inside

The extension carries its own guides, so there's nothing else to install. Claude reads them with the `guide` tool, and you can open them yourself from the + menu in a chat: Set up image-studio, Check image-studio, and Work through a round.

Models marked `free_trial` (FLUX.1 dev, FLUX1.1 Pro, FLUX.1 Kontext Pro, Ideogram 3.0 Turbo and the Topaz upscaler) run a limited number of times on a new account without billing. Replicate's API reports no balance or prices, so image-studio's spend figures are estimates from published prices. The guards below cap spending per call and per day. The extension has only been used on macOS.

### Skills for Cowork and Claude Code

The same guides are available as skills in the plugin in `plugin/`, for Cowork and Claude Code. In Claude desktop, go to Settings, then Plugins, add the marketplace `ijpatter1/image-studio`, and install the image-studio plugin. Chat doesn't need it.

### From source

For development, or to run from a clone instead of the extension:

```bash
git clone https://github.com/ijpatter1/image-studio.git
cd image-studio
./setup.sh
```

`setup.sh` installs dependencies with uv (and offers to install uv), stores your Replicate token in `.env`, checks every model entry against Replicate's live schemas, and prints the block for Claude desktop's config (Claude menu > Settings > Developer > Edit Config). Restart Claude desktop afterwards. `./setup.sh --new-token` replaces the token.

## Where things live

```
~/Pictures/Claude/<date>/          one-off images and their JSON records
~/Pictures/Claude/library/         shared library
  subjects/<name>/                 a recurring subject: photos/, identity.md, subject.toml
  refs/<role folder>/              references any project can use (lib:<id>)
<project folder>/                  a project (create_project or register_project)
  project.toml                     subjects, slots, default model, briefs, rubric, guards, output folder
  brief/                           text added to prompts
  specs/                           shoot spec sheets and other working notes (read_text, write_text)
  refs/<role folder>/              the project's references; manifest.csv records license, item rights, notes
  subjects/<name>/                 subjects private to this project (optional)
  out/<slot>/                      outputs and records; _selects/ holds final picks
~/.image-studio/                   jobs, upload cache, output index, model schemas, spend ledger, server.log
                                   (config.toml here can set OUTPUT_DIR, LIBRARY_DIR, DAILY_MAX_IMAGES and the rest)
```

Reference files can be JPEG, PNG, HEIC, TIFF, WebP or SVG. An SVG is drawn at 2048 px on its long side. Transparent inputs are sent on white, because some models turn transparency black; a project can set `input_background` to another colour like `"#F2EADA"` or to `"keep"` (the global default is `INPUT_BACKGROUND`). Pixel art (an image with at most 64 colours) is scaled with hard edges and sent as PNG, so a 48 px sprite reaches the model as crisp 22 px blocks rather than a blur.

Role folders: `bases` (photos whose subject and pose are kept), `props`, `backgrounds`, `styles`, `other`, `inspiration` (planning only, never sent to a model). A project can add folders and map them to roles.

## Concepts

- Model: an entry in `models.toml` that maps generic settings (aspect, 1k/2k/4k, quality, count, seed) onto one Replicate model's inputs. Entries are checked against the model's live schema before the first call, so a wrong entry fails before anything is billed. Adding a model is adding an entry. The words 1k, 2k and 4k are each model's own sizes: Seedream's 1K is 1408 px square and Nano Banana 2's 4K is 5504x3072, so `list_models` shows each model's own sizes. Where a model publishes limits on input images (FLUX 3: each at least 256 px on its short side and at most 16 MP), inputs are enlarged or reduced to meet them, and a shape that cannot meet both is refused by name; when a prediction fails, `check_job` lists the size of each input sent.
- Subject: anything whose identity must hold across images (a pet, a product, a consenting person). Its `identity.md` is added to prompts that show it, with the instruction to follow the photos where the two disagree. `describe_subjects=false` on `generate` or `edit` leaves every description out so the photos alone carry the likeness (useful with pose photos shot the same day, when a description written from older photos pushes the wrong way); a list of names keeps only those, and the record's `described` says what was sent. `subject.toml` holds named photo sets (`subject_set="rex:core"`) and `identity_verified`, who last checked the description against current photos. `set_subject_info` changes these; rewriting `identity.md` clears the check.
- Input roles: base, subject, layout (an approved composition), style, prop, background, other. The server writes one line per input saying what it is for. Each input can say which subjects it `shows`; subject photos and generated images fill that in themselves, and a base photo in a project with one subject is assumed to show it (with a warning). An explicit empty `shows` means the image shows no subject: nothing is assumed and no description is added for it. Notes on references are marked unverified until checked, and the prompt tells the model to follow the image when a note disagrees.
- Placeholders: when a base photo has stand-in objects to swap for prop references, pass `placeholders=true`.
- Rights: each reference records `license` (rights to the photo) and `item_rights` (rights to what it shows). Projects can require licenses; uncertain item rights produce warnings.

## Tools

Setup and status: `studio_info` (version, whether the Replicate token works, where files go, today's spend, the free models; free), `guide` (the setup, check and workflows guides).
Generation: `generate` (no inputs needed for one-offs), `edit` (a generated image, a reference or any photo; keeps the source's aspect and resolution unless told otherwise), `check_job` (with no id it also lists predictions on Replicate that match a create request whose answer was lost), `collect_prediction` (attaches such a prediction to its job and saves it).
Outputs: `list_outputs`, `view_image`, `inspect_image` (100% crops), `compare_images` (measured change between two images), `select_output` (concept or final; picking an image a reviewer rejected is recorded as an overrule), `add_output` (brings in an image made elsewhere, such as a hand clean-up, a retouch or art drawn in code, with a note of how it was made and a link to the output it came from, so it can be reviewed and picked like a generated one).
Pixel art: `pixelate` snaps an image to an exact grid (`48x48`) and a fixed palette (hex colours, or the colours of one or more references: all of a pixel-art image's colours, or a set number of distinct colours from a painting, small accents kept). Methods: `average`, `majority` (keeps one-block outlines and flat colours when the source has many more blocks than the grid) and `centre`. It clears the background around the subject, keeps `padding` cells free, can drop lone cells and add an outline, takes a fixed `scale` so a set of sprites keeps its relative sizes (it reports the scale it used), and can save an enlarged copy flattened onto a colour (an app icon at 1024). Local, free and deterministic; the result is an output (kind `pix`) next to its source. Image models only imitate pixel art, so the route is: generate large on a plain background, approve, snap, clean up, and bring the clean-up back with `add_output`.

SVG: `trace` turns line art (or flat-colour art with `mode="colour"`) into an SVG with vtracer. Local, free and exact: the first pass saves the trace as an output (kind `trace`, a PNG preview with the `.svg` beside it) and shows every path numbered; a second call with `groups` names the parts and writes the final SVG, cropped to the drawing, with one colour set by the page (`currentColor`) for line art. Make the drawing first with `edit` or `generate` (a clean black line drawing on white), fix it there, then trace. Marking a trace final copies its SVG to `_selects`.
Print: `upscale` enlarges a settled final to the project's print size with an upscaler from models.toml (or a free local resample) and saves a copy at the exact size with its DPI; see Upscaling.
Review: the person judges the images. After a round, the conversation checks them at 100% with `inspect_image` and builds the person's `review_page`; generation results name that as the next step. An independent review is optional: with `independent_review = true` in project.toml (or when the person asks), the conversation hands the output ids to a subagent that has not seen it, which calls `review_packet`, zooms in with `inspect_image`, and saves each verdict with `record_review` (which records who reviewed); generation results then name that as the next step, and `project_status` and `select_output` point out images without one. Rubric profiles: general, photo, diagram, product, illustration; a project sets its default with `rubric_profile`, can add its own rubric file, and can give some slots their own (see slot groups). For the person: `review_page` writes a small HTML page and its images (in the project's `review/` folder) with every image under a code (A1, B2; rows wider than six wrap), pick, reject and a note on each, optionally each image at small sizes; published as a Claude Artifact with the images as its files and the `db` and `user` capabilities, it saves the person's answers where Claude can read them back. With `check`, the same page asks whether reference notes and subject descriptions are right for their pictures. `project_status` lists everything still waiting: unchecked notes and descriptions, missing licences, picks made without an independent review, slots without a pick (empty ones included), overrules. Slots removed from project.toml are archived: their images stay where they are and are still found by id, `project_status` lists them under `archived_slots` instead of asking for picks, and new generations and edits need a current slot. A review packet covers images that share one set of briefs and rubric; images from different slot groups go in separate packets.
Setup: `list_models` (`check=true` probes every size, resolution and quality of every entry), `list_projects` (also reports unreadable project or subject files and today's spend), `create_project`, `register_project`, `create_subject`, `set_subject_info`, `import_images` (from your home folder or /Volumes), `list_refs`, `set_ref_info`, `read_text`, `write_text`.

## Project workflow (a photo shoot with generated scenes)

1. Setup: create the subject from current photos and write its identity description; check each reference note against its photo (`set_ref_info(notes_verified=...)`).
2. Ideation: themes and props per slot, in the project's brief files.
3. Concepts: `generate` with subject photos and prop references at low quality, several candidates. Check them at 100% and have the person pick on a `review_page`; approve one per slot with `select_output(stage="concept")`.
4. Shoot spec sheet (in `specs/`): from each approved concept, write the pose, camera height and angle, lens, light direction, placeholder props matched to the real prop's footprint, and framing (including bleed).
5. Shoot and raw development: develop camera raw files (NEF and others) in Lightroom, Camera Raw or the camera maker's software: white balance, exposure, lens corrections. Export 8-bit JPEG (quality 90+) or 8-bit TIFF, long edge 3000 px or more, any of sRGB, Adobe RGB or Display P3. Keep the raws as masters outside the project. Import the exports with `import_images` into the base or subject folders.
6. Finals: `generate` with the pose photo as `base` (with `placeholders=true` if it has stand-in props), the approved concept as `layout`, props and subject photos, at the project's final resolution. Check at 100% and have the person pick on a `review_page`; mark the pick with `select_output(stage="final")`.
7. Corrections: `edit` within the project's edit-depth limit; check the change with `compare_images`; finish anything else in an image editor.
8. Print size: `upscale` each picked final once, as the last step (see Upscaling). Its print copy is the file to retouch and place.
9. Post-production: generated outputs are sRGB PNGs with no embedded profile (they carry C2PA Content Credentials that say they are AI-generated), so assign sRGB when opening them; print copies from `upscale` have the sRGB profile embedded. Retouch, then soft-proof against the printer's profile.

## Project workflow (game art: concept art, then assets)

1. Setup: import the existing art as references (boards and sprites into `styles`, character sprites as `subject` photos; `inspiration` is never sent to a model, so anything meant to steer the look goes in `styles`), and put the style rules and palette in briefs. If concept art and assets have different looks, give each its own slot group.
2. Concept art: `generate` at full size with the style references; check at 100%; the person picks on a `review_page`; `select_output(stage="concept")`.
3. Assets: generate each asset large on a plain background, asking for chunky pixel art with few, large blocks; `pixelate` to its grid with the locked palette (try `majority` when the generated art has many more blocks than the grid; pass one `scale` across a set); clean up what the snap could not keep, by hand or script, and bring it back with `add_output`; review at native size; `select_output(stage="final")`.

## Slot groups (project.toml)

Briefs and the rubric can differ by slot, for projects that mix looks (painted concepts and pixel assets, or concept and final photos):

```toml
briefs = ["brief/style-painted.md", "brief/rules.md"]

[[groups]]
slots = ["a01-*", "store-*"]        # slot names, or patterns with *
briefs = ["brief/style-pixel.md", "brief/rules.md"]
replace_briefs = true               # default false: added after the project's briefs
rubric = "review/pixel-rubric.md"
rubric_profile = "illustration"
```

Every group whose slots match applies, in order; `list_projects` reports a group that matches no slot.

## Cropping and straightening

`crop_output(source, box, rotate)` crops an output to `box` ([left, top, right, bottom] as fractions of the picture after straightening) and straightens it by `rotate` degrees (clockwise positive) about its centre first. Nothing is repainted: the result is a new output of kind `crop`, linked to its source, which stays as it was, and it inherits the source's independent review. A box that would reach past the turned picture's edge is refused. Crop before upscaling; the result says how large the print upscale of the crop will be.

## Upscaling

`upscale(source)` enlarges one image to the project's print size, or to `target="2475x2475"`, or by `factor=2`. Set the print size once in project.toml:

```toml
default_upscaler = "topaz"   # optional; otherwise DEFAULT_UPSCALER (topaz)

[print]
width_in = 8
height_in = 8
bleed_in = 0.125             # on every side
dpi = 300
sharpen = "none"             # or "light": output sharpening on the print copy, after resizing
```

What it does:

- Picks the smallest factor the upscaler offers that reaches the size (2048 px to 2475 px is 1.21x, so 2x), within the model's published output limit, and checks the request against the model's live schema before anything is billed.
- Saves the upscaler's result as a new output (kind `up`) linked to its source, and a copy beside it at exactly the asked size: `<id>@2475x2475.png`, resampled with Lanczos, sRGB profile embedded, 300 dpi written in.
- Reports `change_from_parent`: the result shrunk back to the source's size and compared. A faithful upscaler keeps it low; a high raw difference means fine detail was repainted, which is where a face can stop looking like its subject. Check faces at 100% with `inspect_image`.
- Refuses to upscale an upscale (enlarge once, from the original; `again=true` overrides), sources over a model's input limit (it never shrinks a source to fit), and results over 150 MP. A target whose shape differs slightly is trimmed evenly from the edges of the print copy, never stretched: for print up to the bleed, for exact pixels up to 1%; anything more is refused (crop first). Selecting an upscale as final copies its print copy to `_selects/` too.
- The source is sent at its own size (small images are not enlarged first, as references are), JPEG sources as JPEG.
- A faithful upscale counts as reviewed when its source has an independent review; a generative one needs its own.
- To compare upscalers, `review_page(ids, region=[l, t, r, b])` shows the same region of every image pixel for pixel at the print size (upscales by their print copy, the source resampled to match).
- Upscaled masters and print copies carry no C2PA Content Credentials of their own (the upscaler or the resample makes a new file). Their PNG Description says they are AI-generated and names the output they came from; the original output keeps its credentials.
- `model="local"` resamples here instead: free and immediate, but it adds no detail; fine up to about 1.5x.

Upscalers are entries in models.toml with `kind = "upscale"`, so `list_models(check=true)` checks them like the image models. Each says whether it is `faithful` (sharpens what is there: topaz, bria, recraft-crisp) or `generative` (repaints detail: clarity-pro). For a recurring subject, use a faithful one; a generative upscale is one more generation. Upscalers whose price Replicate does not publish need `confirm=true` above 40 MP.

## Guards (per project, in project.toml)

`require_license`, `final_min_px` (smallest size of both sides accepted as a final), `max_images_per_call`, `max_cost_per_call` (for models with a published price), `max_edit_depth`. Across all projects: a model without a published price needs `confirm=true` above 4 images per call (`UNPRICED_CONFIRM_ABOVE`) or at 4k, and a daily ledger stops at `DAILY_MAX_IMAGES` (150) images or `DAILY_MAX_COST` ($25 on priced models). An identical request still in flight is refused, so a retried tool call cannot pay twice. Any of these can be passed with `confirm=true`.

## Direct routes

Every model runs on Replicate by default. A model can also have a direct route to its provider's own API, which reaches features and settings Replicate doesn't expose. Replicate stays the primary: a direct route is an override, and a run falls back to Replicate wherever that is safe.

The code is in `studio/adapters/`. `Adapter` (in `base.py`) holds what every provider shares: preparing inputs, retries, reading outputs and the prediction lifecycle. `ReplicateAdapter` is the primary. A direct adapter is another child class. `SyncAdapter` is the parent for APIs that answer in one long call: it records each call on disk as a local prediction, so jobs follow it like a Replicate prediction.

A model gets a direct route with a `direct.<provider>` line in its `models.toml` entry, giving the provider's model id and any defaults needed to match Replicate's (Nano Banana 3 sends Replicate's default thinking level, high, because Google's own default is medium). Models are described once, in Replicate's input names, and each adapter translates them for its API.

| Provider | Models | Key |
|---|---|---|
| Google (Gemini API) | Nano Banana 3, 2.1 and Pro | `GEMINI_API_KEY`, a paid-tier key from Google AI Studio |

A run goes direct only when all of these hold. Otherwise it runs on Replicate, and the result's `route` says why.

- The provider's key is set (`.env`, or the extension's settings), and `DIRECT_ROUTES` is not `off`.
- The adapter can translate every input of the run. For example, Nano Banana 2.1's `google_search` still goes to Replicate.
- A free check of the key and model succeeds (once every ten minutes).

If the provider then refuses before doing any work (an error answer, a rate limit, overloaded, inputs too large to send inline), the same run goes to Replicate. A request that may already have been billed, such as one whose answer was lost after it was sent, fails instead of falling back, so nothing is paid for twice. Each output's record says which route made it (`route`, and `prediction.provider`). `studio_info` and `list_models` show each route and whether it's on.

### Direct-only features

Some things exist only on a provider's own API. They are named once, as features, so any model whose direct route can do them lists them in `models.toml` (`direct.<provider>.features`) and the tools work the same for every such model:

| Feature | Tool setting | What you get | Models now |
|---|---|---|---|
| `svg` | `generate` or `edit` with `output="svg"` | An editable layered SVG (named layers, live text, embedded images) saved beside a PNG preview | Nano Banana 3 |
| `layers` | `output="layers"` | A filled-in background and transparent PNG layers, each its own output (`record.layer`) | Nano Banana 3 |
| `mask` | `edit` with `mask=<black and white image>` | An edit limited to the white area; the black area is kept | Nano Banana 3 |

A feature run never falls back to Replicate, because Replicate can't do it: when the route is off or refuses, the run is refused or fails and says why. A model without the feature is refused before anything is sent, and the error names the models that have it. Settings that only one provider takes, with no shared meaning, go in `direct.<provider>.options` and are passed through `extra` (Nano Banana 3: `thinking_level = "medium"`, `task = "upscale"`).

`svg_layers` lists the layers of any output that carries an SVG (from `output="svg"` or a named `trace`) and saves a copy without some of them, so every dot or every candy cane comes out in one call. A name also matches layers that start with it as a word: `remove=["dots"]` takes out `dots-red` and `dots-green`. It is free; no model runs.

Direct inputs and outputs wait in `~/.image-studio/direct/` while a job runs. Copies older than three days are removed when the server starts.

## Jobs

Tool calls return within about 40 seconds (Claude desktop reportedly cancels local tool calls near a minute), with the job id. Jobs keep running in the background, ride out network drops until 58 minutes after they started (Replicate keeps outputs about an hour), resume after Claude desktop restarts, and keep a Mac from idle sleep while running (closing the lid still sleeps it). A job is recorded before anything is uploaded, every create request is recorded before it is sent and never retried, and each prediction is saved as soon as it finishes: a job ends `saved`, `partial` (some images saved, the rest reported) or `failed`.

## Test

```bash
uv run python tests/smoke_test.py      # the server against a fake Replicate that mimics several models' schemas
uv run python tests/crash_test.py      # kills the server at each step of a job and checks nothing is lost or paid twice
uv run --group qa python tests/units_test.py   # input images, SVG and pixel art, manifests, prompts, path safety
uv run python tests/direct_test.py     # direct routes against a fake Gemini API, with the fake Replicate as fallback
```

All four cost nothing. Run them one at a time (the smoke, crash and direct tests share a port).

## Guides

The guides live in `studio/guides/`, ship inside the extension, and are copied into the plugin's skills by `scripts/sync_guides.py`:

- `setup`: installs and connects image-studio, including creating the accounts, then sets up a project for what you are making.
- `workflows`: the order of work in a round, from generation to the person's picks, crops, upscales and finals.
- `check`: checks the token and every model, and whether a newer release exists.

## Maintaining

`.claude/skills/image-studio-release/SKILL.md` is the maintainer routine for Claude Code: check Replicate for changed or new models (`scripts/check_replicate.py`, which bills nothing), upgrade dependencies, build the extension (`scripts/build_extension.sh`) and publish a release. `docs/resilience-checklist.md` has checks to run by hand at the Mac (Wi-Fi off, quitting the app, closing the lid mid-job).

## Status

image-studio was built for one person's projects: a printed calendar, game art and one-off images. It works and has tests, but expect rough edges, and expect model entries in `models.toml` to go stale as Replicate's models change. `list_models(check=true)` checks every entry against Replicate's live schemas, so a broken entry shows up before anything is billed, and the check skill tells you when a release fixes it.

## Licence

MIT. See `LICENSE`. Test fixture licences are in `tests/fixtures/README.md`.
