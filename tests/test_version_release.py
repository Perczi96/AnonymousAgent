from pathlib import Path


def test_release_version_and_frontend_cache_namespace():
    root = Path(__file__).resolve().parents[1]
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    assert version == "1.4.0"
    version_py = (root / "app" / "version.py").read_text(encoding="utf-8")
    assert 'or "1.4.0"' in version_py and 'APP_VERSION = "1.4.0"' in version_py
    ui = (root / "app" / "ui.html").read_text(encoding="utf-8")
    sw = (root / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")
    assert "20261222-v1.4.0-r33" in ui
    assert "nemo-shell-v1.4.0-r33" in sw
    assert "20261222-v1.4.0-r33" in sw
    assert "/static/nemo_command_palette.js?v=20261222-v1.4.0-r33" in sw
