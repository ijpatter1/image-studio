#!/usr/bin/env bash
# One-time setup on the Mac:  ./setup.sh            (or: bash setup.sh)
# Replace the stored token:   ./setup.sh --new-token
# Installs dependencies, stores the Replicate token, checks every model entry against Replicate,
# and prints the block for Claude desktop's config.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
ROOT="$(pwd)"
STATE="${IMAGE_STUDIO_HOME:-$HOME/.image-studio}"
NEW_TOKEN=0
[ "${1:-}" = "--new-token" ] && NEW_TOKEN=1
say() { printf '\n==> %s\n' "$*"; }
fail() { printf '\n!! %s\n' "$*" >&2; exit 1; }

say "Finding uv"
UV="$(command -v uv || true)"
for c in "$HOME/.local/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv "$HOME/.cargo/bin/uv"; do
  if [ -z "$UV" ] && [ -x "$c" ]; then UV="$c"; fi
done
if [ -z "$UV" ]; then
  [ -t 0 ] || fail "uv is not installed. Run this script in Terminal so it can ask before installing uv."
  read -rp "uv is not installed. Install it with Astral's official installer? [y/N] " yn
  [[ "$yn" =~ ^[Yy] ]] || fail "uv is required: https://docs.astral.sh/uv/"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  UV="$HOME/.local/bin/uv"
fi
echo "$UV"

say "Installing dependencies"
"$UV" sync --quiet

say "Folders"
mkdir -p "$STATE" "$HOME/Pictures/Claude/library/subjects" "$HOME/Pictures/Claude/library/refs"
echo "state: $STATE"
echo "one-offs: $HOME/Pictures/Claude/<date>/   library: $HOME/Pictures/Claude/library/"

say "Replicate token"
CURRENT="$(grep -s '^REPLICATE_API_TOKEN=' .env | head -1 | cut -d= -f2- || true)"
if [ "$NEW_TOKEN" = 1 ] || ! [[ "$CURRENT" =~ ^r8_[A-Za-z0-9]{20,}$ ]]; then
  [ -t 0 ] || fail "No valid token in .env. Run this script in Terminal so it can ask for the token."
  read -rsp "Replicate API token (r8_...): " TOKEN; echo
  [[ "$TOKEN" =~ ^r8_[A-Za-z0-9]{20,}$ ]] || fail "That does not look like a Replicate token."
  { echo "REPLICATE_API_TOKEN=$TOKEN"; grep -sv '^REPLICATE_API_TOKEN=' .env || true; } > .env.tmp
  mv .env.tmp .env
  chmod 600 .env
  echo "Saved to .env"
else
  echo "Using the token already in .env (./setup.sh --new-token to replace it)"
fi

say "Checking the token and every model entry against Replicate"
set +e
"$UV" run --quiet python -m studio.server --check
RC=$?
set -e
[ "$RC" = 1 ] && fail "Fix the problem above, then run ./setup.sh again."
[ "$RC" = 2 ] && echo "Some model entries need fixing in models.toml (above); every other model works."

say "Paste this into Claude desktop's config"
"$UV" run --quiet python - "$UV" "$ROOT" <<'PY'
import json, sys
uv, root = sys.argv[1], sys.argv[2]
print(json.dumps({"mcpServers": {"image-studio": {
    "command": uv,
    "args": ["run", "--quiet", "--directory", root, "python", "-m", "studio.server"],
}}}, indent=2))
PY
cat <<'EOF'

Claude menu > Settings > Developer > Edit Config opens claude_desktop_config.json.
Add the "image-studio" entry inside "mcpServers".
Then quit Claude desktop with Cmd+Q and reopen it.
EOF
