from fastapi.testclient import TestClient
import app.server as server


def test_quick_switch_changes_provider_model_without_sending_api_key(monkeypatch):
    secret = 'profile-key-never-return'
    data = {'provider_profiles': {
        'nvidia': {'template':'nvidia','base_url':'https://api.example.invalid/v1','api_key':secret,'model':'model-a'},
        'openrouter': {'template':'openrouter','base_url':'https://router.example.invalid/v1','api_key':'sk-or-v1-other-secret','model':'model-b'}},
        'provider': {'template':'nvidia','base_url':'https://api.example.invalid/v1','api_key':secret,'model':'model-a'},
        'llm': {'provider':'nvidia','base_url':'https://api.example.invalid/v1','api_key':secret,'model':'model-a'},
        'app_network': {}}
    monkeypatch.setattr(server.settings_store,'data',data)
    monkeypatch.setattr(server.settings_store,'save',lambda:True)
    monkeypatch.setattr(server,'SESSIONS',{})
    response=TestClient(server.create_app()).post('/api/model/quick-switch',json={'source':'profile','profile_id':'openrouter','model':'model-b'})
    assert response.status_code==200 and response.json()['ok']
    assert response.json()['provider']=='openrouter' and response.json()['model']=='model-b'
    assert server.settings_store.data['provider']['api_key']=='sk-or-v1-other-secret'
    assert server.settings_store.data['llm']['model']=='model-b'
    assert secret not in response.text and 'sk-or-v1-other-secret' not in response.text


def test_quick_switch_rejects_unconfigured_model(monkeypatch):
    monkeypatch.setattr(server.settings_store,'data',{'provider_profiles':{'nvidia':{'model':'known'}},'llm':{},'app_network':{}})
    response=TestClient(server.create_app()).post('/api/model/quick-switch',json={'source':'profile','profile_id':'nvidia','model':'unknown'})
    assert response.status_code==400


def test_quick_model_selector_is_compact_and_present():
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    ui=(root/'app/ui.html').read_text()
    css=(root/'app/static/nemo_addons.css').read_text()
    assert 'id="quickModelSelect"' in ui and 'function refreshQuickModelOptions()' in ui
    assert '/api/model/quick-switch' in ui
    assert '.quick-model-select' in css and '@media(max-width:600px)' in css
    assert 'backdrop-filter' not in css


def test_lan_warning_is_visible_only_when_lan_enabled_without_pin():
    from pathlib import Path
    ui=(Path(__file__).resolve().parents[1]/'app/ui.html').read_text()
    assert 'id="lanSecurityWarning"' in ui
    assert "nw.lan_enabled!==false&&!nw.pin_set" in ui
    assert '/api/lan-logout' in ui


def test_lan_warning_is_visible_only_when_lan_enabled_without_pin():
    from pathlib import Path
    ui=(Path(__file__).resolve().parents[1]/'app/ui.html').read_text()
    assert 'id="lanSecurityWarning"' in ui
    assert "nw.lan_enabled!==false&&!nw.pin_set" in ui
    assert '/api/lan-logout' in ui


def test_settings_marks_misfiled_nvidia_key_as_not_configured_for_openrouter(monkeypatch):
    data={'provider_profiles':{
        'nvidia':{'template':'nvidia','api_key':'nvapi-test-key','model':'nvidia/model'},
        'openrouter':{'template':'openrouter','api_key':'nvapi-not-an-openrouter-key','model':'openrouter/model'}},
        'provider':{},'llm':{},'app_network':{}}
    monkeypatch.setattr(server.settings_store,'data',data)
    response=TestClient(server.create_app()).get('/api/settings')
    profiles=response.json()['provider_profiles']
    assert profiles['nvidia']['_api_key_set'] is True
    assert profiles['openrouter']['_api_key_set'] is False
    assert profiles['openrouter']['api_key']==''
    assert TestClient(server.create_app()).post('/api/model/quick-switch',json={'source':'profile','profile_id':'openrouter','model':'openrouter/model'}).status_code==403
