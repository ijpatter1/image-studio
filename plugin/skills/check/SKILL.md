---
name: check
description: Check that image-studio is working and up to date. Use when image-studio tools fail or a model refuses requests, when the person asks whether image-studio needs updating, or when they ask what changed in a new version.
---

# Checking image-studio

This is for the person using image-studio, who may not be technical. It reads and reports; it changes nothing. Never edit files inside the installed extension, such as `models.toml`. An update replaces them, and a hand edit can break the server.

## 1. The install

Call `studio_info`. It costs nothing.

- `replicate` not ok: tell them how to fix it (roll a new token at replicate.com/account/api-tokens, then open Settings, then Plugins, search for image-studio, click its Settings, and paste it), and stop there until it's fixed.
- Note the `version` for step 3.
- Spending: report `spend_today` with its `spend_note`. It's image-studio's own estimate, not Replicate's bill. Replicate's API doesn't report a balance or free runs left, so for those, send them to replicate.com/account/billing. Never give a balance or a free-run count yourself.
- If `studio_info` itself is missing, the extension is off or not installed. Tell them to open Settings, then Plugins, search for image-studio, and switch it on, and start a new chat. If it isn't listed there, the setup guide covers installing it.
- `replicate` says Replicate answered with an error (not 401): quote the status code and say it's on Replicate's side or the account's (billing, for example). Suggest checking replicate.com/account.

## 2. The models

Call `list_models` with `check: true`. It reads each model's current settings from Replicate and bills nothing.

Report in plain words:
- how many models work;
- each model with a problem: its label, and what the problem means for them, in plain words, not the error text. Usually that model will refuse requests until image-studio is updated, while every other model still works. Suggest a working model with similar notes in the meantime.

## 3. Is there a newer version?

`studio_info` already looked: its `update` field says whether a newer release exists. Always report it, even when it's up to date.

- Up to date: say so, with the version.
- Update available: say what changed, in a few lines from `whats_new`, and especially whether it fixes a model from step 2. Then give the steps in `how_to_update`: download the newest file from https://github.com/ijpatter1/image-studio/releases/latest/download/image-studio.mcpb, double-click it (if nothing happens in Claude desktop, right-click it, then Open With, then Claude), and confirm the update. If it asks for the token again, paste it again. Then start a new chat and run this check again.
- Could not check: give them https://github.com/ijpatter1/image-studio/releases to look at themselves.

If a model works in the check but a run is refused, the refusal message says why. 402 means the account has no billing or credit for that model; the free models in `free_trial_models` still work. 410 means Replicate retired the model, and a newer release removes it. Pass the message on; don't add a cause of your own.

## 4. Still broken?

If a model is broken in the newest version, or something else fails, help them report it at https://github.com/ijpatter1/image-studio/issues. Draft the report for them: the version, the model and the exact problem text from step 2. Leave out the token and any file paths, including the `state`, `one_offs` and `library` paths from `studio_info`, because they contain the Mac's user name.
