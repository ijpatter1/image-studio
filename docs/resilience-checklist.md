# Resilience checklist (layer 3)

These checks need someone at the Mac, because they use the real Claude desktop app, the real network and a real sleep. Each one starts a cheap job (Sunburst at quality low), interrupts it, and checks that the image still arrives exactly once. Ask Claude to run the "start" step and the "check" step; you do the "you" step.

For every check the pass condition is the same: `check_job()` shows the job as saved with one image, and Replicate's dashboard shows one prediction for it (no duplicate).

1. Wi-Fi off mid-job
   - Start: a 4k Sunburst one-off (`aspect=16:9, resolution=4k, quality=low, confirm=true, wait_seconds=0`), which takes about 20 s on Replicate.
   - You: turn Wi-Fi off right after the call returns, wait one minute, turn it back on.
   - Check: `check_job(job_id)`.

2. Quit the app mid-job
   - Start: the same 4k job.
   - You: Cmd+Q Claude desktop as soon as the call returns, reopen it after 30 s, say "back".
   - Check: `check_job(job_id)` (the job resumes on restart).

3. Lid closed mid-job
   - Start: the same 4k job.
   - You: close the lid for two minutes, then open it.
   - Check: `check_job(job_id)`. The Mac sleeps with the lid closed whatever the server does; this checks that the job finishes after wake, within the hour Replicate keeps outputs.

4. Two jobs at once
   - Start: two different one-offs back to back with `wait_seconds=0`.
   - Check: both saved, two predictions in total.

5. The one-minute limit
   - Start: a Seedream 5 Pro one-off with ten references (it takes two to three minutes) and the default wait.
   - Check: the call returns with status running after about 40 s without an error, and `check_job` collects it later.

6. Identical request while the first runs
   - Start: the 4k job, then the same call again at once.
   - Check: the second call is refused with the first job's id; nothing new on Replicate.

7. Grok image input: done on 23 October (an edit with `model=grok-imagine-2` saved at 1024 px; before the fix it failed with "Invalid image format").

## Results, 23 October 2026 (final build)

All passed. Each job saved exactly one image with its record, and `check_job()` showed no unaccounted predictions on Replicate.

1. Wi-Fi off: the image finished on Replicate at 8:41:56 while offline and was saved at 8:43:37, after the network came back, without any prompting.
2. Quit the app: finished on Replicate at 8:44:16 while the app was closed; the restarted server resumed the job and saved it at 8:46:39.
3. Lid closed: the first try finished before the Mac went to sleep, so it was repeated with a Seedream job of two to three minutes. The Mac's power log shows it was asleep and woke at 8:53:23 when the lid opened; the server's polling carried on after the wake, the image finished on Replicate at 8:53:38 and was saved within a second.
4. Two jobs at once: both saved, one image each.
5. One-minute limit: a 10-reference Seedream call returned "running" after about 40 s with no error and was collected later.
6. Identical request while the first ran: refused with the first job's id, even with `confirm=true` and a different label.
7. Grok image input: passed (see above).
