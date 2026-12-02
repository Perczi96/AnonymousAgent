import hashlib
from fastapi.testclient import TestClient
import app.server as server


def _pbkdf(pin, salt, iterations=310000):
    return hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), iterations).hex()


def test_pin_setting_uses_pbkdf2_and_does_not_expose_hash(monkeypatch):
    monkeypatch.setattr(server.settings_store, 'data', {'app_network': {'lan_enabled': True, 'port': 8765}})
    monkeypatch.setattr(server.settings_store, 'save', lambda: True)
    response = TestClient(server.create_app()).post('/api/settings', json={'app_network': {'lan_enabled': True, 'port': 8765, 'pin': '2468'}})
    assert response.status_code == 200
    nw = server.settings_store.data['app_network']
    assert nw['pin_hash_algo'] == 'pbkdf2_sha256'
    assert nw['pin_iterations'] >= 300000
    assert len(nw['pin_salt']) == 32 and len(nw['pin_hash']) == 64
    assert 'pin_hash' not in response.json()['settings']['app_network']
    assert '2468' not in response.text


def test_pbkdf2_login_rate_limit_and_cookie_flags(monkeypatch):
    salt = '11' * 16
    monkeypatch.setattr(server.settings_store, 'data', {'app_network': {'pin_hash_algo':'pbkdf2_sha256','pin_iterations':310000,'pin_salt':salt,'pin_hash':_pbkdf('2468',salt)}})
    monkeypatch.setattr(server, 'LAN_PIN_TRIES', {})
    client = TestClient(server.create_app(), base_url='https://testserver')
    for _ in range(5):
        assert client.post('/api/lan-auth', json={'pin':'0000'}).status_code == 401
    assert client.post('/api/lan-auth', json={'pin':'2468'}).status_code == 429
    monkeypatch.setattr(server, 'LAN_PIN_TRIES', {})
    ok = client.post('/api/lan-auth', json={'pin':'2468'})
    assert ok.status_code == 200
    cookie = ok.headers.get('set-cookie','').lower()
    assert 'httponly' in cookie and 'samesite=strict' in cookie and 'secure' in cookie
    logout = client.post('/api/lan-logout')
    assert logout.status_code == 200 and 'max-age=0' in logout.headers.get('set-cookie','').lower()


def test_legacy_sha256_pin_migrates_after_successful_login(monkeypatch):
    salt = '22' * 16
    old_hash = hashlib.sha256((salt + '1357').encode()).hexdigest()
    monkeypatch.setattr(server.settings_store, 'data', {'app_network': {'pin_salt':salt,'pin_hash':old_hash}})
    monkeypatch.setattr(server.settings_store, 'save', lambda: True)
    monkeypatch.setattr(server, 'LAN_PIN_TRIES', {})
    response = TestClient(server.create_app()).post('/api/lan-auth', json={'pin':'1357'})
    assert response.status_code == 200
    nw = server.settings_store.data['app_network']
    assert nw['pin_hash_algo'] == 'pbkdf2_sha256'
    assert nw['pin_hash'] != old_hash


def test_no_pin_remains_optional(monkeypatch):
    monkeypatch.setattr(server.settings_store, 'data', {'app_network': {'lan_enabled':True,'pin_hash':'','pin_salt':''}})
    response = TestClient(server.create_app()).post('/api/lan-auth', json={'pin':''})
    assert response.status_code == 200 and response.json()['pin_required'] is False


def test_rate_limit_resets_after_60_seconds(monkeypatch):
    salt='33'*16
    monkeypatch.setattr(server.settings_store,'data',{'app_network':{'pin_hash_algo':'pbkdf2_sha256','pin_iterations':310000,'pin_salt':salt,'pin_hash':_pbkdf('2468',salt)}})
    monkeypatch.setattr(server,'LAN_PIN_TRIES',{'testclient':{'tries':5,'blocked_until':100.0}})
    monkeypatch.setattr(server.time,'time',lambda:200.0)
    response=TestClient(server.create_app()).post('/api/lan-auth',json={'pin':'0000'})
    assert response.status_code==401
    assert server.LAN_PIN_TRIES['testclient']['tries']==1


def test_rate_limit_resets_after_60_seconds(monkeypatch):
    salt='33'*16
    monkeypatch.setattr(server.settings_store,'data',{'app_network':{'pin_hash_algo':'pbkdf2_sha256','pin_iterations':310000,'pin_salt':salt,'pin_hash':_pbkdf('2468',salt)}})
    monkeypatch.setattr(server,'LAN_PIN_TRIES',{'testclient':{'tries':5,'blocked_until':100.0}})
    monkeypatch.setattr(server.time,'time',lambda:200.0)
    response=TestClient(server.create_app()).post('/api/lan-auth',json={'pin':'0000'})
    assert response.status_code==401
    assert server.LAN_PIN_TRIES['testclient']['tries']==1
