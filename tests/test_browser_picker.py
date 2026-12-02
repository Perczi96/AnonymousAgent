import subprocess
from unittest.mock import patch
from app import browser_picker


def test_zenity_timeout_falls_back_without_second_dialog():
    browsers = [("google-chrome", "/usr/bin/google-chrome"), ("chromium", "/usr/bin/chromium")]
    with patch.object(browser_picker.shutil, "which", return_value="/usr/bin/zenity"), \
         patch("subprocess.run", side_effect=subprocess.TimeoutExpired("zenity", 30)):
        assert browser_picker.choose_browser(browsers) == "/usr/bin/google-chrome"


def test_zenity_user_cancel_still_returns_none():
    browsers = [("google-chrome", "/usr/bin/google-chrome"), ("chromium", "/usr/bin/chromium")]
    cancelled = subprocess.CompletedProcess(["zenity"], 1, "", "")
    with patch.object(browser_picker.shutil, "which", return_value="/usr/bin/zenity"), \
         patch("subprocess.run", return_value=cancelled):
        assert browser_picker.choose_browser(browsers) is None
