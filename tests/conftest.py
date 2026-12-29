"""Keep API tests isolated from the real user's app_settings.json and logs."""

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
def isolate_app_log_and_storage_health(tmp_path, monkeypatch):
    import app.main as nemo_main
    from app.storage_safety import reset_storage_health

    monkeypatch.setattr(nemo_main, "LOG_FILE", tmp_path / "isolated-app.log")
    reset_storage_health()
    try:
        yield
    finally:
        reset_storage_health()

