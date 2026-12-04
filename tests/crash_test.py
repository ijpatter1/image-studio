"""Kill the server at every stage of a job, restart it (two processes at once, as Claude desktop sometimes
does), and check that nothing is created twice, nothing paid for is lost, and every job ends.

    uv run python tests/crash_test.py
"""

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).parent))
import smoke_test as fake  # noqa: E402  the fake Replicate and helpers

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

FINAL = ("saved", "partial", "failed")
check = fake.check


def reset_fake() -> None:
    for k in ("uploads", "bodies"):
        fake.S[k].clear()
    for k in ("preds", "polls"):
        fake.S[k].clear()
    fake.S["fail_polls"] = 0


def params(home: Path, crash: str | None) -> StdioServerParameters:
    env = {**fake.env(home), "STALE_MINUTES": "0.05"}
    if crash:
        env["IMAGE_STUDIO_CRASH_AT"] = crash
    return StdioServerParameters(command=sys.executable, args=["-m", "studio.server"], cwd=str(fake.CODE), env=env)


async def call(home: Path, crash: str | None, tool: str, args: dict, timeout: float = 60):
    """One tool call in a fresh server process. Returns the result, or None if the server died."""
    try:
        async with stdio_client(params(home, crash)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return await asyncio.wait_for(s.call_tool(tool, args), timeout)
    except Exception:
        return None


def jobs(home: Path) -> dict:
    try:
        return json.loads((home / ".image-studio/jobs.json").read_text())
    except Exception:
        return {}


async def recover(home: Path, job_id: str, rounds: int = 30) -> str | None:
    """Two server processes at once keep checking the job until it reaches a final status."""
    async def one():
        async with stdio_client(params(home, None)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                for _ in range(rounds):
                    res = await s.call_tool("check_job", {"job_id": job_id, "wait_seconds": 5})
                    if not res.isError and fake.text(res).get("status") in FINAL:
                        return fake.text(res)["status"]
                    await asyncio.sleep(1)
                return None
    results = await asyncio.gather(one(), one())
    return results[0] if results[0] == results[1] else f"disagree: {results}"


def pngs(home: Path, job_id: str) -> list[Path]:
    return [p for p in home.rglob("*.png") if job_id in p.name and "_selects" not in p.parts]


async def scenario(name: str, crash: str, request: dict, expect: str) -> None:
    reset_fake()
    home = fake.make_home()
    res = await call(home, crash, "generate", {"wait_seconds": 20, **request})
    died = res is None
    state = jobs(home)
    if not state:
        check(False, f"[{name}] a job was recorded before the crash")
        return
    job_id = max(state, key=lambda k: state[k].get("created_at", ""))
    created = len(fake.S["bodies"])
    check(died, f"[{name}] server died at {crash} (created so far: {created})")

    if expect == "nothing-created":
        status = await recover(home, job_id)
        check(status == "failed" and len(fake.S["bodies"]) == 0, f"[{name}] job ends failed, nothing created ({status})")
        res = await call(home, None, "generate", {"wait_seconds": 20, **request})
        check(res is not None and not res.isError and fake.text(res)["status"] == "saved",
              f"[{name}] the same request can simply be run again")
    elif expect == "maybe-created":
        status = await recover(home, job_id)
        err = jobs(home)[job_id].get("error", "")
        check(status == "failed" and "may have reached" in err, f"[{name}] job ends failed, flagged as possibly created")
        res = await call(home, None, "generate", {"wait_seconds": 20, **request})
        check(res is not None and res.isError and "no answer" in res.content[0].text,
              f"[{name}] a plain retry is refused")
        res = await call(home, None, "check_job", {})
        match = fake.text(res)["replicate"]["matching_unanswered_requests"] if res else "no answer"
        check(match is None, f"[{name}] no matching prediction offered (none exists)")
        res = await call(home, None, "generate", {"wait_seconds": 20, "repeat": True, **request})
        check(res is not None and not res.isError and len(fake.S["bodies"]) == 1, f"[{name}] repeat=true runs it once")
    elif expect == "created-unrecorded":
        status = await recover(home, job_id)
        check(status == "failed" and len(fake.S["bodies"]) == 1, f"[{name}] job ends failed; 1 prediction exists")
        res = await call(home, None, "check_job", {})
        match = (fake.text(res)["replicate"]["matching_unanswered_requests"] or []) if res else []
        check(len(match) == 1 and match[0]["job_id"] == job_id, f"[{name}] check_job() offers the lost prediction to its job")
        if match:
            res = await call(home, None, "collect_prediction", {"job_id": job_id, "prediction_id": match[0]["prediction_id"]})
            check(res is not None and fake.text(res)["status"] == "saved", f"[{name}] collect_prediction saves it")
        check(len(fake.S["bodies"]) == 1 and len(pngs(home, job_id)) == 1, f"[{name}] one prediction, one saved image")
    elif expect.startswith("resume"):
        status = await recover(home, job_id)
        want = expect.split(":")[1]
        n = len(pngs(home, job_id))
        sidecars = all(p.with_suffix(".json").exists() for p in pngs(home, job_id))
        made = len(fake.S["bodies"])
        check(status == want and n == made * int(request.get("count", 1) if request.get("model") != "krea-3" else 1)
              and sidecars and made == created,
              f"[{name}] resumes to {want}: {made} created, {n} saved with records ({status})")
        if want == "partial":
            err = jobs(home)[job_id].get("error", "")
            check("stopped after creating 1 of 2" in err, f"[{name}] the missing prediction is explained")
    fake.shutil.rmtree(home, ignore_errors=True)


async def main():
    threading.Thread(target=lambda: uvicorn.run(fake.app, host="127.0.0.1", port=fake.PORT, log_level="warning"),
                     daemon=True).start()
    time.sleep(1)
    one = {"request": "a test image"}
    slow = {"request": "SLOW test image"}
    with_input = {"request": "redraw image 1", "inputs": [{"id": "~/photos/diagram-sketch.png"}]}
    await scenario("job recorded", "after_new_job", one, "nothing-created")
    await scenario("mid upload", "after_upload", with_input, "nothing-created")
    await scenario("before create", "before_create", one, "maybe-created")
    await scenario("create answered, not recorded", "after_create", one, "created-unrecorded")
    await scenario("while polling", "after_poll", slow, "resume:saved")
    await scenario("mid save", "mid_save", one, "resume:saved")
    await scenario("after save", "after_save", one, "resume:saved")
    await scenario("between creates", "before_create#2",
                   {"request": "two takes", "model": "krea-3", "count": 2, "seed": 1}, "resume:partial")
    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
