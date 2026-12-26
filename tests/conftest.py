"""Keep API tests isolated from the real user's app_settings.json."""

import pytest


@pytest.fixture(autouse=True)
def isolate_global_app_settings_store(tmp_path):
    import app.server as server
    from app.settings_store import default_settings

    store = server.settings_store
    previous_data = store.data
    previous_path = store.path
    store.data = default_settings()
    store.path = tmp_path / "isolated-app-settings.json"
    try:
        yield
    finally:
        store.data = previous_data
        store.path = previous_path


@pytest.fixture(autouse=True)
def isolate_clipboard_availability(monkeypatch):
    """Keep 36-tool KV-cache tests portable on Linux hosts that have xclip/xsel installed."""
    import app.nemo_session as nemo_session

    original = nemo_session.clipboard_backend_available

    def _portable_clipboard(which=None):
        if which is not None:
            return original(which)
        return False

    monkeypatch.setattr(nemo_session, "clipboard_backend_available", _portable_clipboard)
