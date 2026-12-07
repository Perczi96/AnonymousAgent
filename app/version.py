"""Central version and GitHub repository configuration for Nemo updates."""
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parents[1]
try:
    APP_VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip() or "1.2.0"
except Exception:
    APP_VERSION = "1.2.0"
GITHUB_REPO = "Perczi96/AnonymousAgent"
