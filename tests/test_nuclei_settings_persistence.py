import json

from fastapi.testclient import TestClient

import app.server as server
from app.settings_store import AppSettings


def test_main_settings_save_does_not_reset_nuclei_opt_in(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    nuclei_cfg = data / "nuclei_config.json"
    original = {"enabled": True, "binary_path": "/mock/nuclei"}
    nuclei_cfg.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "settings_store", AppSettings(data / "app_settings.json"))
    client = TestClient(server.create_app())
    response = client.post("/api/settings", json={"ui_theme": "dark"})
    assert response.status_code == 200
    assert json.loads(nuclei_cfg.read_text(encoding="utf-8")) == original
