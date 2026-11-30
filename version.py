"""Central version and GitHub repository configuration for Nemo updates."""
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parents[1]
try:
    APP_VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip() or "1.0.2"
except Exception:
    APP_VERSION = "1.0.2"
GITHUB_REPO = os.environ.get("NEMO_UPDATE_REPO", "").strip() or ""
