---
name: workflows
description: Use when doing image work with the image-studio tools: setting up a project, running a round that ends with the person's picks, cropping and upscaling finals, pixel-art assets, or bringing outside work back in.
---

# Working with image-studio

image-studio's tools generate and edit images through Replicate, keep a record of every image, and hold projects (subjects, references, briefs, slots, guards). This guide is the order of work that has held up in real projects. The tool descriptions have the details; read them when a step names a tool.

## Before anything: what the person will look at

Every round ends with the person choosing. The person judges the images; do not hand them to review subagents by default.

- After each round, check every new image yourself at 100% with `inspect_image` (the face, the edges, whatever the request changed) and say plainly what you see, good and bad.
- Then make the person's page with `review_page`. It writes a small `index.html` and the images beside it; read the page, then publish it as an Artifact with `file_path` set to the page, `files` set to the image map the tool returned, and capabilities `{"db": {}, "user": {}}`. If the chat runs away from the computer that holds the files, copy the page and images across first. Tell the person in one line what is on it. Their answers arrive in the artifact's `decisions` collection; read them, apply picks with `select_output`, and act on notes. Answers given in chat use the cell codes the tool returned.
- An independent review (a fresh subagent calling `review_packet`, then `record_review`) is optional: run one only when the person asks for it, or when the project sets `independent_review = true` in project.toml. Images from slots with different briefs or rubrics (slot groups) then go in separate packets, and the reviewer records who it is plainly, e.g. "independent subagent, fresh context".
- Do not draw your own comparison sheets or contact sheets; the page is the fixed format.
- `project_status` is the list of what is waiting: unchecked notes and descriptions, missing licences, slots with no pick (including empty ones), archived slots. Use it when you report, instead of repeating warnings.

## Setting up a project

1. `create_project` with slots that match the deliverables (concepts, pages, or concept and asset slots for a game). Slots removed from project.toml later are archived: their images stay findable by id.
2. `import_images` into the right folders. `styles`, `props`, `backgrounds`, `bases` and subject photos can be sent to a model; `inspiration` never is. If the look of the project lives in boards or mood images, put at least some in `styles`, or no request can carry the look. SVG, pixel art and small images need no preparation; image-studio enlarges and flattens them for each model.
3. Recurring subjects (a pet, a product, a character) become subjects with `create_subject`; write the description from the photos, not from memory.
4. Record licences and notes with `set_ref_info`, then check notes and descriptions with the person using `review_page(check=[...])`, which puts each text beside its pictures. A description approved from text alone has misled edits before.
5. Briefs (style, rules) go in `brief/` and are added to prompts. If the project has more than one look (painted concepts and pixel assets, concepts and finals), give each look a slot group in project.toml rather than switching briefs off or pasting style into requests.

## A round

1. `generate` (or `edit` for a change to an existing image). Ask for two candidates when results vary. To compare models, run the same request on each. When the base is a recent photo of the subject, pass `describe_subjects: false` so the photo alone carries the likeness; a written description made from older photos pulls the wrong way.
2. Check what came back at full size with `inspect_image`; for an edit, `compare_images` shows how much changed and where.
3. The person's page, as above.
4. `select_output(stage="concept")` for an approved direction, `stage="final"` for the deliverable.

Choosing a model: `list_models` gives what each provider publishes about its model (`notes`), with its sizes, references and options. The notes don't rank models for a task. When the choice matters, run the same request on two or three candidates and let the person compare. Never suggest a model marked `deprecated`; suggest its `replaced_by` instead, and run a deprecated model only when the person names it.

## Finals: crop, then upscale once

- `crop_output(source, box, rotate)` crops and straightens without repainting anything; the result is a new output linked to its source. Crop before upscaling, and crop the original, never an upscale.
- `upscale` (the project's default upscaler, `target="print"`) enlarges once, last, and saves an exact print-size copy beside the result. Check the face at 100% afterwards, then mark the upscale as the final.

## Pixel-art assets

The route that worked: generate the asset large on a plain background, asking for chunky pixel art with few, large blocks; approve it; snap it with `pixelate` to its grid and palette; clean up what the snap could not keep; bring the clean-up back with `add_output`.

- `palette_from` can take the existing art (several references at once) so new assets share its colours.
- When the generated art has about twice as many blocks as the grid or more, try `method="majority"`; it keeps one-block outlines that averaging loses. Thin legs and antennae may still need hand placement.
- For a set (several creatures, a row of icons), snap the largest first and pass its reported `scale` to the rest so sizes stay relative.
- With no palette given, background-coloured details inside the subject (a white eye highlight on a white ground) are kept. To clear enclosed pockets of background instead, pass a palette without the background colour.
- `despeckle` removes cells with no same-coloured neighbour, diagonals included, so one-cell diagonal lines stay.
- Tiles: snap with `transparent=false`. Check that a tile repeats by drawing it 3 by 3 in your own code before showing it.
- Delivery copies at a whole-number scale (an icon at 1024) come from `export_scale`.
- For icons and other small-use images, `review_page(sizes=[180, 60, 29])` shows each candidate at real sizes.

## SVG from a drawing

Image models make pixels, so an SVG is made in two steps: a clean drawing, then `trace`.

1. Make the drawing with `edit` (from a photo) or `generate`: a clean black line drawing on plain white, even line weight, no shading. Ask for what is visible in the source, exactly as it is, and don't describe details yourself: the model draws a described feature from the description, not from the photo. Small details (teeth, text) come out right only when they are large enough to see, so crop the source to the subject first when it is small in the frame.
2. Fix the drawing before tracing. Tracing is free and copies the drawing exactly, mistakes included.
3. `trace(source)` saves a first pass and shows every path numbered. Work out which numbers are which parts.
4. `trace(source=<first pass id>, groups={...}, title=...)` writes the final SVG with named groups, cropped to the drawing. Never write or change path data yourself.

`mode="colour"` traces flat-colour art (logos, stickers) and keeps each shape's colour. Photos and shaded drawings trace into blobs; the result warns when the source looks like one. Marking a trace as final copies its SVG to `_selects` beside the PNG preview.

## Work made outside image-studio

Hand clean-ups, retouches in a photo editor, and art drawn in code all come back with `add_output`, naming how they were made and the output they came from. Then they can be checked and picked like generated images. Do not import finished work as references just to get it into the project.

## Money

Models with a published price are checked against the project's limits before anything is sent; models without one need `confirm=true` above a few images. Before a round, say what it will cost at published prices when that's known, and say when it isn't. After a run, never state what it cost: pass on the result's `cost_note`, because Replicate reports no prices or balance, and models marked `free_trial` may have cost nothing. When Replicate refuses a run, pass on image-studio's message (402: no billing or credit for that model; 410: the model is retired) without adding a cause of your own.