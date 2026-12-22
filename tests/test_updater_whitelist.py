from app.updater import _ALLOWED_TOP, _allowed


def test_release_updater_whitelist_includes_changelog_and_linux_desktop_launcher():
    assert "CHANGELOG.md" in _ALLOWED_TOP
    assert "start_nemo_desktop.sh" in _ALLOWED_TOP
    assert _allowed("CHANGELOG.md")
    assert _allowed("start_nemo_desktop.sh")


def test_release_updater_whitelist_still_excludes_private_user_data():
    for path in ("data/app_settings.json", "workspace/report.txt", "narzedzia/tool.py", "AGENTS.md"):
        assert not _allowed(path)
