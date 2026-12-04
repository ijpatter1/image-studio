"""Crash points for tests. Set IMAGE_STUDIO_CRASH_AT=<point>[#n] and the server exits abruptly the n-th time
(default first) it reaches that point, as if it had been killed. Unset, every call is a no-op."""

from __future__ import annotations

import os

_SPEC = os.environ.get("IMAGE_STUDIO_CRASH_AT", "")
_counts: dict[str, int] = {}


def point(name: str) -> None:
    if not _SPEC:
        return
    want, _, n = _SPEC.partition("#")
    if want != name:
        return
    _counts[name] = _counts.get(name, 0) + 1
    if _counts[name] == int(n or 1):
        os._exit(86)
