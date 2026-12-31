"""Restrict sensitive local files to their owner on POSIX and Windows.

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def keep_private(path: Path | str) -> None:
    """Make ``path`` readable only by the current owner/account."""
    if sys.platform == "win32":
        import subprocess

        user = os.environ.get("USERNAME")
        if user:
            subprocess.run(
                ["icacls", os.fspath(path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
                capture_output=True,
                check=False,
            )
    else:
        os.chmod(path, 0o600)


__all__ = ["keep_private"]
