#!/usr/bin/env bash
# Builds the Claude desktop extension: dist/image-studio-<version>.mcpb
#   ./scripts/build_extension.sh
# Checks that manifest.json and pyproject.toml agree on the version and uv.lock is current, validates the
# manifest, packs, and checks the bundle holds no secrets or local-only files.
set -euo pipefail
cd "$(dirname "$0")/.."
fail() { printf '\n!! %s\n' "$*" >&2; exit 1; }

command -v npx >/dev/null || fail "Node.js is needed to build (npx). Install it from nodejs.org."
MCPB=(npx --yes @anthropic-ai/mcpb@2)

V_MANIFEST=$(python3 -c 'import json;print(json.load(open("manifest.json"))["version"])')
V_PYPROJECT=$(python3 -c 'import tomllib;print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
[ "$V_MANIFEST" = "$V_PYPROJECT" ] || fail "Versions differ: manifest.json $V_MANIFEST, pyproject.toml $V_PYPROJECT"
command -v uv >/dev/null && { uv lock --check || fail "uv.lock is out of date: run uv lock, then the tests"; }

"${MCPB[@]}" validate manifest.json
mkdir -p dist
OUT="dist/image-studio-$V_MANIFEST.mcpb"
rm -f "$OUT"
"${MCPB[@]}" pack . "$OUT"

LIST=$(python3 -c 'import sys,zipfile;print("\n".join(zipfile.ZipFile(sys.argv[1]).namelist()))' "$OUT")
echo "$LIST" | grep -qx "main.py" || fail "main.py is missing from the bundle"
echo "$LIST" | grep -qx "pyproject.toml" || fail "pyproject.toml is missing from the bundle"
if echo "$LIST" | grep -E '(^|/)\.env$|^dev/|^tests/|^\.venv/|^docs/' ; then fail "Local-only files are in the bundle (above)"; fi
python3 - "$OUT" <<'PY' || fail "The bundle contains something that looks like a Replicate token"
import re, sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
bad = [n for n in z.namelist() if re.search(rb"r8_[A-Za-z0-9]{20,}", z.read(n))]
print("\n".join(bad)); sys.exit(1 if bad else 0)
PY
echo
echo "Built $OUT ($(du -h "$OUT" | cut -f1), $(echo "$LIST" | wc -l | tr -d ' ') files)"
