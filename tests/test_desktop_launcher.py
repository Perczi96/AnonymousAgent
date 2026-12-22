from pathlib import Path


def test_desktop_launcher_is_portable_and_supports_both_linux_venvs():
    root = Path(__file__).resolve().parents[1]
    launcher = (root / "start_nemo_desktop.sh").read_text(encoding="utf-8")
    assert 'DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"' in launcher
    assert '"$DIR/.venv_linux/bin/python"' in launcher
    assert '"$DIR/.venv/bin/python"' in launcher
    assert '"$PYTHON" -m venv "$DIR/.venv"' in launcher
    assert '"$PY" -m pip install -r "$DIR/requirements.txt"' in launcher
    assert "/home/pinokio" not in launcher and "/home/mint" not in launcher


def test_desktop_launcher_remains_executable_and_uses_local_chromium():
    root = Path(__file__).resolve().parents[1]
    launcher = root / "start_nemo_desktop.sh"
    assert launcher.stat().st_mode & 0o111
    text = launcher.read_text(encoding="utf-8")
    assert "command -v chromium" in text
    assert "--user-data-dir=\"$UI_PROFILE\"" in text
    assert "--app=\"$URL\"" in text
