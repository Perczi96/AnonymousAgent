from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app import server


ROOT = Path(__file__).resolve().parents[1]


def _provider_switch_harness() -> str:
    ui = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    start = ui.index("const PROVIDER_CATALOG={")
    end = ui.index("\nfunction refreshQuickModelOptions()", start)
    provider_code = ui[start:end]
    return r"""
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {value:'', placeholder:'', textContent:'', options:[], innerHTML:'', title:''});
  return elements.get(id);
}
const document = { getElementById: element };
function nt(_key, fallback) { return fallback || ''; }
let settings = {provider_profiles:{}, ui_language:'pl'};
""" + provider_code + r"""
providerSwitch('openai');
if (!settings.provider || settings.provider.template !== 'openai') {
  throw new Error('providerSwitch did not initialize selected provider state');
}
if (Object.prototype.hasOwnProperty.call(settings.provider, 'clear_api_key')) {
  throw new Error('provider switch created a transient clear_api_key command');
}
settings = {provider_profiles:{openai:{template:'openai', _api_key_set:true}}, ui_language:'pl'};
providerSwitch('openai');
if (settings.provider._api_key_set !== true || !element('apiKey').placeholder.includes('Klucz zapisany')) {
  throw new Error('provider switch dropped saved-key indicator');
}
settings.provider = {template:'openai', _api_key_set:true};
element('providerTemplate').value = 'openrouter';
providerSwitch('openrouter');
if (settings.provider_profiles.openai._api_key_set !== true) {
  throw new Error('saving previous provider dropped saved-key indicator');
}
process.stdout.write(JSON.stringify({ok:true, template:settings.provider.template}));
"""


def test_provider_switch_is_safe_when_fresh_profile_has_no_provider():
    ui = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "settings.provider.clear_api_key=false" not in ui
    result = subprocess.run(
        ["node", "-e", _provider_switch_harness()],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["template"] == "openrouter"


def test_fresh_profile_settings_response_does_not_require_provider_object():
    response = TestClient(server.create_app()).get("/api/settings")
    assert response.status_code == 200
    payload = response.json()
    assert "provider" not in payload
    assert payload.get("provider_profiles") == {}


def test_settings_api_without_clear_command_preserves_saved_provider_keys(monkeypatch):
    state = {
        "provider": {"template": "openai", "api_key": "active-secret", "model": "gpt-test"},
        "provider_profiles": {
            "openai": {"template": "openai", "api_key": "profile-secret", "model": "gpt-test", "temperature": 0.4},
            "nvidia": {"template": "nvidia", "api_key": "nvidia-secret", "model": "nim-test", "keep": "untouched"},
        },
        "llm": {"api_key": "legacy-secret"},
        "app_network": {},
    }
    monkeypatch.setattr(server.settings_store, "data", state)
    monkeypatch.setattr(server.settings_store, "save", lambda: True)
    response = TestClient(server.create_app()).post(
        "/api/settings",
        json={
            "provider": {"template": "openai", "api_key": "", "model": "gpt-test"},
            "provider_profiles": {
                "openai": {"template": "openai", "api_key": "", "_api_key_set": True, "model": "gpt-test"}
            },
        },
    )
    assert response.status_code == 200
    saved = server.settings_store.data
    assert saved["provider"]["api_key"] == "profile-secret"
    assert saved["provider_profiles"]["openai"]["api_key"] == "profile-secret"
    assert saved["provider_profiles"]["nvidia"] == {
        "template": "nvidia", "api_key": "nvidia-secret", "model": "nim-test", "keep": "untouched"
    }
    assert "clear_api_key" not in saved["provider"]
    assert all("clear_api_key" not in p for p in saved["provider_profiles"].values())
    assert "_api_key_set" not in saved["provider"]
    assert "_api_key_set" not in saved["provider_profiles"]["openai"]


def test_explicit_clear_command_is_consumed_and_clears_only_selected_provider(monkeypatch):
    state = {
        "provider": {"template": "openai", "api_key": "active-secret", "model": "gpt-test"},
        "provider_profiles": {
            "openai": {"template": "openai", "api_key": "profile-secret", "model": "gpt-test"},
            "nvidia": {"template": "nvidia", "api_key": "nvidia-secret", "model": "nim-test"},
        },
        "llm": {"api_key": "legacy-secret"},
        "app_network": {},
    }
    monkeypatch.setattr(server.settings_store, "data", state)
    monkeypatch.setattr(server.settings_store, "save", lambda: True)
    response = TestClient(server.create_app()).post(
        "/api/settings",
        json={"provider": {"template": "openai", "api_key": "", "clear_api_key": True, "model": "gpt-test"}},
    )
    assert response.status_code == 200
    saved = server.settings_store.data
    assert saved["provider"]["api_key"] == ""
    assert saved["provider_profiles"]["openai"]["api_key"] == ""
    assert saved["provider_profiles"]["nvidia"]["api_key"] == "nvidia-secret"
    assert saved["llm"]["api_key"] == ""
    assert "clear_api_key" not in saved["provider"]
    assert all("clear_api_key" not in p for p in saved["provider_profiles"].values())
