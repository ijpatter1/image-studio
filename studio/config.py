"""Settings, paths and the shared state directory.

Precedence for every setting: the repo's .env, then ~/.image-studio/.env, then the process environment,
then ~/.image-studio/config.toml, then the default here. .env files come first so that setup.sh's check
and the server Claude desktop starts always use the same token. Tests set IMAGE_STUDIO_IGNORE_DOTENV=1.
"""

from __future__ import annotations

import logging
import os
import sys
import tomllib
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("IMAGE_STUDIO_HOME", "~/.image-studio")).expanduser().resolve()
HOME = Path.home().resolve()
VOLUMES = Path("/Volumes")


def _read_dotenv(path: Path) -> dict:
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


# The Claude desktop extension passes its settings as environment variables and sets IMAGE_STUDIO_EXTENSION=1.
# Then .env files are ignored, so a token left in an old .env cannot override the one in the extension's settings.
FROM_EXTENSION = os.environ.get("IMAGE_STUDIO_EXTENSION") == "1"
DOTENV = {} if (os.environ.get("IMAGE_STUDIO_IGNORE_DOTENV") or FROM_EXTENSION) else {
    **_read_dotenv(STATE_DIR / ".env"), **_read_dotenv(CODE_ROOT / ".env")}

try:
    FILE_CONFIG = tomllib.loads((STATE_DIR / "config.toml").read_text(encoding="utf-8"))
except (FileNotFoundError, tomllib.TOMLDecodeError):
    FILE_CONFIG = {}


def _env(key: str) -> str:
    """A process environment value, ignoring an unfilled extension placeholder such as ${user_config.x}, which a
    host may pass through when an optional setting is left empty."""
    value = os.environ.get(key, "")
    return "" if value.startswith("${") and value.endswith("}") else value


def setting(key: str, default: str = "") -> str:
    return DOTENV.get(key) or _env(key) or str(FILE_CONFIG.get(key.lower(), default))


def path_setting(key: str, default: str) -> Path:
    return Path(os.path.expandvars(setting(key, default))).expanduser().resolve()


TOKEN = setting("REPLICATE_API_TOKEN")
TOKEN_SOURCE = ("extension settings" if FROM_EXTENSION else ".env file" if DOTENV.get("REPLICATE_API_TOKEN")
                else "environment" if _env("REPLICATE_API_TOKEN") else "config.toml")
# Provider keys a model may take directly ("bring your own key"); only ever read from .env files.
BYOK = {k: v for k, v in DOTENV.items() if k.endswith("_API_KEY") and v}
API = setting("REPLICATE_API_BASE", "https://api.replicate.com/v1")
# where studio_info looks for a newer release (GitHub's latest-release API; a fake server in the tests)
RELEASES_URL = setting("RELEASES_URL", "https://api.github.com/repos/ijpatter1/image-studio/releases/latest")
OUTPUT_DIR = path_setting("OUTPUT_DIR", "~/Pictures/Claude")          # one-offs land in <OUTPUT_DIR>/<date>/
LIBRARY_DIR = path_setting("LIBRARY_DIR", "~/Pictures/Claude/library")  # shared subjects and references
DEFAULT_MODEL = setting("DEFAULT_MODEL", "sunburst")
DEFAULT_UPSCALER = setting("DEFAULT_UPSCALER", "topaz")  # upscale's model when neither the call nor the project names one
MAX_INPUT_SIDE = int(setting("MAX_INPUT_SIDE", "2048"))
POLL_SECONDS = float(setting("POLL_SECONDS", "3"))
RETRY_BASE = float(setting("RETRY_BASE", "2"))
JOB_LIFETIME_MINUTES = float(setting("JOB_LIFETIME_MINUTES", "58"))  # Replicate keeps outputs about an hour
CREATE_TIMEOUT = float(setting("CREATE_TIMEOUT", "90"))  # seconds to wait for Replicate to answer a create request
DEFAULT_WAIT = float(setting("DEFAULT_WAIT", "40"))  # Claude desktop reportedly cancels local tool calls near 60 s
KEEP_AWAKE = setting("KEEP_AWAKE", "1") not in ("0", "false", "no")
STALE_MINUTES = float(setting("STALE_MINUTES", "5"))  # a job silent this long is treated as abandoned by its process
INPUT_BACKGROUND = setting("INPUT_BACKGROUND", "#FFFFFF")  # transparent inputs are put on this; "keep" sends alpha
if not (INPUT_BACKGROUND.lower() == "keep" or __import__("re").fullmatch(r"#[0-9a-fA-F]{6}", INPUT_BACKGROUND)):
    INPUT_BACKGROUND = "#FFFFFF"  # an unusable value falls back to white rather than failing every upload
SCHEMA_MAX_AGE_HOURS = float(setting("SCHEMA_MAX_AGE_HOURS", "24"))
DAILY_MAX_IMAGES = int(setting("DAILY_MAX_IMAGES", "150"))      # across all projects; confirm=true goes past it
DAILY_MAX_COST = float(setting("DAILY_MAX_COST", "25"))         # US dollars, counting models with known prices
UNPRICED_CONFIRM_ABOVE = int(setting("UNPRICED_CONFIRM_ABOVE", "4"))  # images per call on models without a price
REPLICATE_HOSTS = ("replicate.com", "replicate.delivery")

for d in (STATE_DIR, STATE_DIR / "locks", STATE_DIR / "schemas"):
    d.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(process)d %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stderr), logging.FileHandler(STATE_DIR / "server.log")],
)
log = logging.getLogger("studio")


def user_path(raw: str, allow_volumes: bool = False) -> Path:
    """Resolve a path the user or Claude passed in; a relative path is taken from the home folder. Allowed: the
    home folder (not hidden folders), and for imports also external drives under /Volumes."""
    p = Path(os.path.expandvars(str(raw))).expanduser()
    p = (p if p.is_absolute() else HOME / p).resolve()  # a relative path means relative to the home folder
    if allow_volumes and p.is_relative_to(VOLUMES):
        if any(part.startswith(".") for part in p.relative_to(VOLUMES).parts):
            raise ValueError(f"{raw} is inside a hidden folder; pick a normal folder.")
        return p
    if not p.is_relative_to(HOME):
        where = f"{HOME}" + (" or /Volumes" if allow_volumes else "")
        raise ValueError(f"{raw} is outside {where}; only paths there are allowed.")
    parts = p.relative_to(HOME).parts
    # macOS file names are case-insensitive by default, so ~/library is ~/Library
    in_library = bool(parts) and parts[0].lower() == "library" and not (
        len(parts) > 1 and parts[1].lower() in {a.lower() for a in LIBRARY_ALLOWED})
    if any(part.startswith(".") for part in parts) or in_library:
        raise ValueError(f"{raw} is inside a hidden or system folder; pick a normal folder.")
    return p


LIBRARY_ALLOWED = {"CloudStorage", "Mobile Documents"}  # Dropbox, Google Drive, OneDrive, iCloud Drive
