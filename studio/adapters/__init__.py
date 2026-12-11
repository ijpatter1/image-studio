"""Provider adapters. Replicate is the primary; a direct adapter is an override for the models whose models.toml
entry has a direct.<provider> table, and every run falls back to Replicate wherever that is safe:

  - no key for the provider, or DIRECT_ROUTES=off      -> Replicate
  - an input the direct adapter cannot translate         -> Replicate
  - the provider refuses before doing any work           -> Replicate (bad key, model unavailable, rate limit...)
  - the request may have been billed (lost after sending) -> no fallback, so nothing is paid for twice
"""

from __future__ import annotations

from ..config import setting
from .base import Adapter, NetworkDown, Permanent, Refused, Uncertain, client, output_urls  # noqa: F401
from .google import GoogleAdapter
from .replicate import ReplicateAdapter

REPLICATE = ReplicateAdapter()
DIRECT: dict[str, Adapter] = {a.name: a for a in (GoogleAdapter(),)}
ALL: list[Adapter] = [REPLICATE, *DIRECT.values()]


def direct_enabled() -> bool:
    return setting("DIRECT_ROUTES", "on").lower() not in ("off", "0", "false", "no")


def for_prediction(prediction_id: str) -> Adapter:
    """The adapter that made a prediction, from its id."""
    for a in DIRECT.values():
        if a.id_prefix and str(prediction_id).startswith(a.id_prefix):
            return a
    return REPLICATE


async def route(c, m, runs: list[dict], only: dict | None = None) -> tuple[Adapter, str | None]:
    """The adapter a job's runs go to, and a note when a direct route exists but is not used. `only` names the
    providers whose direct-only inputs the runs use (layered SVG, a thinking level Replicate lacks...): those runs
    must go direct, so a route that is not available raises before anything is uploaded or billed."""
    if not m.direct:
        return REPLICATE, None
    notes = []
    names = list(only) if only else list(m.direct)
    for name in names:
        a = DIRECT.get(name)
        if a is None:
            notes.append(f"{name}: this version has no adapter for it")
            continue
        if not direct_enabled():
            notes.append(f"{name}: direct routes are switched off (DIRECT_ROUTES)")
            continue
        if not a.configured():
            notes.append(f"{name}: {a.missing()}")
            continue
        why = next((w for w in (a.unsupported(m, r) for r in runs) if w), None) or await a.ready(c, m)
        if why:
            notes.append(f"{name}: {why}")
            continue
        return a, None
    if only:
        wanted = ", ".join(f"{k.lstrip('_')}={'a mask' if k == '_mask' else repr(v)}" for keys in only.values() for k, v in keys.items())
        raise ValueError(f"{wanted} exists only on {m.key}'s direct route, which is not available ("
                         + "; ".join(notes) + "). Nothing was sent or billed.")
    return REPLICATE, "Ran on Replicate, not direct (" + "; ".join(notes) + ")."


def routes(m) -> dict | None:
    """What list_models shows about a model's direct routes."""
    if not m.direct:
        return None
    out = {}
    for name, entry in m.direct.items():
        a = DIRECT.get(name)
        state = ("no adapter in this version" if a is None else "switched off (DIRECT_ROUTES)"
                 if not direct_enabled() else a.missing() if not a.configured() else "on")
        out[name] = {"model": entry.get("model"), "state": state}
    return out


async def fetch_output(c, url: str) -> bytes:
    """Any adapter's output: a local file from a direct provider, a data URL, or a download (Replicate's
    token goes only to Replicate hosts)."""
    return await REPLICATE.fetch_output(c, url)
