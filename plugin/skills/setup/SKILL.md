---
name: setup
description: Get someone started with image-studio, the Claude desktop extension for making and editing images through Replicate. Use when they want to install image-studio, connect their Replicate account, or set it up for what they are making (one-off images, a pet or product across many images, a printed calendar or cards, game or app art), or when the image-studio tools are missing.
---

# Getting started with image-studio

The person may not be technical. Use plain words, one step at a time, and wait for them to finish a step before giving the next. Never ask them to open Terminal or edit Claude's config files. The only file they may ever paste into is a project's `project.toml`, and only if their project needs it (step 4).

Tools need file paths, which most people don't know how to find. To get them: in Finder, select the files (or the one file), hold the Option key, right-click, choose "Copy ... as Pathname", and paste into the chat. That gives one full path per line.

## 1. Is it installed?

Look for image-studio's tools (`studio_info`, `generate`, `list_models`). If they are there, go to step 2.

If not, walk them through installing the extension. It runs on a Mac with the Claude desktop app.

1. Replicate account: sign up at replicate.com, add a payment method under Account, then Billing (most image models are paid), and create a token at replicate.com/account/api-tokens. It starts with `r8_`. Tell them every image is billed to this account, usually a few cents each, and some models cost more.
2. Download the newest `image-studio-<version>.mcpb` from https://github.com/ijpatter1/image-studio/releases/latest.
3. Double-click the file, or drag it into the Claude desktop window. Claude desktop shows an install screen.
4. On that screen: paste the token, keep or change the image folder, and set a daily spending limit. The default is 25 US dollars.
5. Install, make sure the extension is turned on, then start a new chat. The tools appear in new chats.

If it was installed but the tools are missing: open Settings, then Extensions, check that image-studio is turned on, and start a new chat.

## 2. Check it works

Call `studio_info`. It costs nothing.

- `replicate` says ok: tell them which Replicate account it's connected to and where their images will be saved.
- Token rejected or missing: Settings, then Extensions, then image-studio, paste the token again, then a new chat.
- Can't reach Replicate: check the Mac is online, then try again.

Then call `list_models` and tell them in one or two sentences which models they have, using the labels, not the keys. Don't list every field.

## 3. Ask what they are making

Ask one question with these choices, and let them answer in their own words:

- One-off images (an illustration, a diagram, a mood board, a social post)
- The same pet, product or person across many images
- Something printed (a calendar, cards, a poster, a book)
- Art for a game or an app (characters, icons, pixel art)

## 4. Set up for their answer

Do only what their answer needs. Explain each thing you create in one line.

One-off images: nothing to set up. Offer to make a first image together, with no project and `quality: "low"`. Say what it will cost if `list_models` shows a price, and say so if the price isn't known. Images land in dated folders inside their image folder.

A recurring subject (a pet, a product, a person):
1. Ask for 3 to 6 recent, sharp photos showing the subject clearly from different angles, anywhere in their home folder, and for their paths (copied as described above). Recent matters: a pet's face changes with age.
2. `create_subject` with a simple name and kind. For a person, the kind must say they have consented, and only use photos of people who agreed to this. Set `default_license` to "own photo" if the photos are theirs.
3. `import_images` with those photos and `subject` set.
4. Look at the photos and write the identity description from what they show, not from what the person tells you about them. Save it with `write_text`, with `file: "identity"` and the subject named.
5. Check the description with them: `review_page(check=["subject:<name>"])` builds a page that puts it beside the photos. Publish that page as an Artifact, as the workflows skill describes, and read their answer back. Fix the description if they say it's wrong. When they approve it, record that with `set_subject_info` and `identity_verified` set to their name and today's date.

Something printed:
1. Ask for the finished size, the bleed (the extra edge the printer trims off, often 0.125 inch on each side) and the resolution (the printer's dots per inch, usually 300). Their printer gives these.
2. `create_project` in a folder under their home folder, with one slot per page or piece. A slot is one place an image goes; for a calendar, `00-cover` and `01-jan` to `12-dec`.
3. The print size lives in the project's `project.toml`, which the tools can't edit. Give them the exact lines to paste at the end of that file. For example, for an 8 by 8 inch calendar:

   ```toml
   [print]
   width_in = 8
   height_in = 8
   bleed_in = 0.125
   dpi = 300
   ```

   Tell them where the file is: in Finder, open the project folder you created and find `project.toml`. Double-clicking won't open it in a text editor, so: right-click it, choose Open With, then TextEdit. Paste the lines at the very end, save, close, and come back. Check that it took by calling `list_projects`: the project should show a `print` section with pixel sizes.
4. If there's a recurring subject, set it up as above.
5. Write the style and the rules into the project's briefs with `write_text` (`brief/style.md`, `brief/rules.md`), from what they tell you about the look they want.

Game or app art:
1. `create_project` with slots for concept art and for each asset or asset group.
2. `import_images` their existing art. Boards and finished sprites go in `styles`, so the look can be sent to the model. Images that are only for inspiration go in `inspiration`, which is never sent to a model.
3. Write the style rules and palette into the briefs.
4. Concept art and pixel assets usually need different looks. Each look needs a slot group in `project.toml`, which lets some slots use their own brief and review rubric. If they need one, write the brief file with `write_text` first, then give them lines like these to paste at the end of `project.toml` (opened as in the print step), with their own slot names:

   ```toml
   [[groups]]
   slots = ["asset-*"]
   briefs = ["brief/style-pixel.md", "brief/rules.md"]
   replace_briefs = true
   rubric_profile = "illustration"
   ```

   `slots` takes slot names or patterns with `*`. Check with `list_projects`, which reports a group that matches no slot.

## 5. Rights and money

Say both of these once, briefly:

- Only send photos they own or are licensed to use with AI tools. Many stock libraries ban this. Inspiration images from other photographers go in `inspiration`, which is never sent.
- Every image is billed by Replicate. Drafts at low quality cost less. image-studio stops before a call goes past the project's limits or the daily limit, and asks first.

## 6. Hand over

From here, the workflows skill has the order of work: a round of images, checking them, picking on a review page, then finals. Offer to start their first round. Tell them that if something stops working later, they can ask Claude to check image-studio. That runs the check skill.
