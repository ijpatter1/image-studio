---
name: image-studio-workflows
description: How to run image work with the image-studio tools: setting up a project, a round of generation with independent review and the person's picks, pixel-art assets, and bringing outside work back in.
---

# Working with image-studio

image-studio's tools generate and edit images through Replicate, keep a record of every image, and hold projects (subjects, references, briefs, slots, guards). This skill is the order of work that has held up in real projects. The tool descriptions have the details; read them when a step names a tool.

## Before anything: what the person will look at

Every round ends with the person choosing. Plan for that from the start:

- After each round in a project, hand the new output ids to a fresh subagent that has not seen the conversation and tell it to call `review_packet` with them (blind when comparing models). Skip this only if the person said to. Images from slots with different briefs or rubrics (slot groups) go in separate packets. The reviewer records who it is plainly, e.g. "independent subagent, fresh context".
- Then make the person's page with `review_page`. It writes a small `index.html` and the images beside it; read the page, then publish it as an Artifact with `file_path` set to the page, `files` set to the image map the tool returned, and capabilities `{"db": {}, "user": {}}`. If the chat runs away from the computer that holds the files, copy the page and images across first. Tell the person in one line what is on it. Their answers arrive in the artifact's `decisions` collection; read them, apply picks with `select_output`, and act on notes. Answers given in chat use the cell codes the tool returned.
- Do not draw your own comparison sheets or contact sheets; the page is the fixed format.
- `project_status` is the list of what is waiting: unchecked notes and descriptions, missing licences, picks made without an independent review, slots with no pick (including empty ones). Use it when you report, instead of repeating warnings.

## Setting up a project

1. `create_project` with slots that match the deliverables (twelve calendar months, or concept and asset slots for a game).
2. `import_images` into the right folders. `styles`, `props`, `backgrounds`, `bases` and subject photos can be sent to a model; `inspiration` never is. If the look of the project lives in boards or mood images, put at least some in `styles`, or no request can carry the look. SVG, pixel art and small images need no preparation; image-studio enlarges and flattens them for each model.
3. Recurring subjects (a pet, a product, a character) become subjects with `create_subject`; write the description from the photos, not from memory.
4. Record licences and notes with `set_ref_info`, then check notes and descriptions with the person using `review_page(check=[...])`, which puts each text beside its pictures. A description approved from text alone has misled edits before.
5. Briefs (style, rules) go in `brief/` and are added to prompts. If the project has more than one look (painted concepts and pixel assets, concepts and finals), give each look a slot group in project.toml rather than switching briefs off or pasting style into requests.

## A round

1. `generate` (or `edit` for a change to an existing image). Ask for two candidates when results vary. To compare models, run the same request on each.
2. Check what came back at full size with `inspect_image`; for an edit, `compare_images` shows how much changed and where.
3. Independent review, then the person's page, as above.
4. `select_output(stage="concept")` for an approved direction, `stage="final"` for the deliverable.

Choosing a model: `list_models` carries measured notes (speed, real sizes, how much an edit redraws). For a small change that must leave the rest alone, pick the model whose notes say it changes least.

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

## Work made outside image-studio

Hand clean-ups, retouches in a photo editor, and art drawn in code all come back with `add_output`, naming how they were made and the output they came from. Then they can be reviewed and picked like generated images. Do not import finished work as references just to get it into the project.

## Money

Models with a published price are checked against the project's limits before anything is sent; models without one need `confirm=true` above a few images. Say what a round will cost when it is known, and say when it is not.
