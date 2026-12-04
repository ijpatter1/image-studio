---
name: setup
description: Get someone started with image-studio, the Claude desktop extension for making and editing images through Replicate. Use when they want to install image-studio, connect or create their Replicate account, or set it up for what they are making (one-off images, a pet or product across many images, a printed calendar or cards, game or app art), or when the image-studio tools are missing or have no Replicate token.
---

# Getting started with image-studio

The person may not be technical. Use plain words, one step at a time, and wait for them to finish a step before giving the next. When a screen doesn't match these steps (a website or Claude desktop changed), ask them to describe what they see, and go from that. Don't guess at buttons or icons. Never ask them to open Terminal or edit Claude's config files. The only file they may ever paste into is a project's `project.toml`, and only if their project needs it (step 4).

Tools need file paths, which most people don't know how to find. To get them: in Finder, select the files (or the one file), hold the Option key, right-click, choose "Copy ... as Pathname", and paste into the chat. That gives one full path per line.

## 1. Is it installed?

Look for image-studio's tools (`studio_info`, `generate`, `list_models`). If they are there, go to step 2.

If not, walk them through installing it. It needs a Mac with the Claude desktop app.

1. Download it: https://github.com/ijpatter1/image-studio/releases/latest/download/image-studio.mcpb
2. Double-click the downloaded file. Claude desktop shows an install screen.
3. On that screen they can leave the Replicate token empty for now; step 2 below sorts it out. Keep or change the image folder, and keep the daily spending limit (25 US dollars) unless they want a lower one. Then Install.
4. A new extension starts switched off. In Claude desktop, open Settings, then Plugins, search for image-studio, and switch it on. Then start a new chat. The tools appear in new chats.

If it was installed but the tools are missing: open Settings, then Plugins, search for image-studio, and switch it on if it's off, and start a new chat.

## 2. Connect Replicate

Call `studio_info`. It costs nothing.

If `replicate` says ok: tell them which Replicate account it's connected to and where their images will be saved, then go to "Their models" below.

If it says there's no token, they need a Replicate account and its token. Ask first whether they already have a Replicate account; if they do, skip to step 3. Otherwise assume they have neither a GitHub nor a Replicate account, and take one step at a time:

1. Replicate signs people in with GitHub, so they need a GitHub account first. They can create one at github.com, and GitHub lets them sign up with their Google account. GitHub may email a code to confirm the address.
2. Sign in at replicate.com with GitHub. GitHub shows a screen asking to authorize Replicate; they accept it. That creates the Replicate account.
3. Open replicate.com/account/api-tokens. A new account already has a token there, but it's masked (`r8_` followed by stars) and can't be copied. Click Roll next to it: Replicate replaces it with a new token and shows it in full, once. Copy it straight away. Nothing uses the old token yet, so rolling it loses nothing.
4. In Claude desktop: open Settings, then Plugins, search for image-studio, and click its Settings. Paste the token into the Replicate token field and save.
5. Call `studio_info` again in this chat. The saved token normally takes effect at once, so it should say ok; carry on here. If it still says no token, ask them to start a new chat and type "continue setting up image-studio" (or pick Set up image-studio from the + menu), then check again there and carry on from "Their models" below. If it still says no token in the new chat, quit Claude desktop completely (Claude menu, then Quit), reopen it, and check again.

No card is needed to start: some models are free to try on a new account. Other models, such as GPT Image 2.5 Sunburst, need billing set up at replicate.com/account/billing first.

Other answers from `studio_info`:
- Token rejected: roll it again on Replicate and paste the new one in the same place (step 4).
- Can't reach Replicate: check the Mac is online, then try again.

### Their models

Tell them in one or two sentences which models they have, using the labels (from `studio_info` and `list_models`), not the keys. Say which are free to try on a new account: `studio_info` lists them under `free_trial_models`, and `list_models` marks each with `free_trial`. If they haven't set up billing on Replicate, only those will run.

## 3. Ask what they are making

Ask one question with these choices, and let them answer in their own words:

- One-off images (an illustration, a diagram, a mood board, a social post)
- The same pet, product or person across many images
- Something printed (a calendar, cards, a poster, a book)
- Art for a game or an app (characters, icons, pixel art)

## 4. Set up for their answer

Do only what their answer needs. Explain each thing you create in one line.

One-off images: nothing to set up. Offer to make a first image together, with no project. If they haven't set up billing, use one of the free models. Images land in dated folders inside their image folder.

A recurring subject (a pet, a product, a person):
1. Ask for 3 to 6 recent, sharp photos showing the subject clearly from different angles, anywhere in their home folder, and for their paths (copied as described above). Recent matters: a pet's face changes with age.
2. `create_subject` with a simple name and kind. For a person, the kind must say they have consented, and only use photos of people who agreed to this. Set `default_license` to "own photo" if the photos are theirs.
3. `import_images` with those photos and `subject` set.
4. Look at the photos and write the identity description from what they show, not from what the person tells you about them. Save it with `write_text`, with `file: "identity"` and the subject named.
5. Check the description with them: `review_page(check=["subject:<name>"])` builds a page that puts it beside the photos. Publish that page as an Artifact, as the workflows guide describes (`guide('workflows')`), and read their answer back. Fix the description if they say it's wrong. When they approve it, record that with `set_subject_info` and `identity_verified` set to their name and today's date.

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
- Free models run a limited number of times on a new account. Replicate doesn't say how many are left. Every other model is billed by Replicate, and image-studio stops before a call goes past the project's limits or the daily limit, and asks first.

## Money and refusals: say only what you know

Replicate's API doesn't report a balance, what a run cost, or how many free runs are left. So:

- Never state what an image cost. Each result has a `cost_note`: pass on what it says. A published-price estimate is an estimate, and a free model's run may have cost nothing.
- When a run is refused, pass on image-studio's message as it is. It names the reason Replicate gave (402 means no billing or no credit for that model; 410 means Replicate retired the model) and what to do. Don't add a cause of your own, such as an earlier run using up credit.
- For the real balance and charges, send them to replicate.com/account/billing.

## 6. Hand over

From here, the workflows guide (`guide('workflows')`) has the order of work: a round of images, checking them, picking on a review page, then finals. Offer to start their first round. Tell them that if something stops working later, they can ask Claude to check image-studio. That runs the check guide (`guide('check')`).
