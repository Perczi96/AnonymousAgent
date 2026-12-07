from pathlib import Path


def test_release_version_and_frontend_cache_namespace():
    root = Path(__file__).resolve().parents[1]
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    assert version == "1.2.0"
    version_py = (root / "app" / "version.py").read_text(encoding="utf-8")
    assert 'or "1.2.0"' in version_py and 'APP_VERSION = "1.2.0"' in version_py
    ui = (root / "app" / "ui.html").read_text(encoding="utf-8")
    sw = (root / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")
    assert "20261207-v1.2.0" in ui
    assert "nemo-shell-v1-20261207-v1.2.0" in sw
    assert "20261207-v1.2.0" in sw
