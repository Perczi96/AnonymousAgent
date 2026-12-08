from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
from nanomuse.schema import Message

import app.server as server


def _tool_cycle(index: int, payload_size: int = 18000):
    call_id = f"call-{index}"
    return [
        SimpleNamespace(role="user", content=f"Zadanie użytkownika {index}", tool_calls=[]),
        SimpleNamespace(role="assistant", content="", tool_calls=[
            SimpleNamespace(id=call_id, function=SimpleNamespace(name="browser_read_page", arguments='{"mode":"default"}'))
        ]),
        SimpleNamespace(role="tool", content=(f"wynik-{index}-" + "DANE " * payload_size), tool_call_id=call_id, tool_calls=[]),
        SimpleNamespace(role="assistant", content=f"Wykonano krok {index}", tool_calls=[]),
    ]


class _FakeSession:
    def __init__(self, messages):
        self.messages = messages
        self.archived_messages = []
        self.llm = None
        self.llm_config = {"model": "local-test", "provider": "local", "context_window": 120000}
        self.lang = "pl"
        self.tools = None
        self.title = "Test kompresji"
        self._compression_last_at = time.time() + 100000
        self._compression_cooldown_until = 999999999
        self.saved = False

    def save(self, touch=True):
        self.saved = True
        return True


def _client_for(monkeypatch, tmp_path, sess):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda root, sid: {"session_id": sid})
    monkeypatch.setattr(server, "get_or_create_session", lambda sid: (sid, sess))
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    return TestClient(server.create_app())


def test_short_one_message_returns_http_200_noop(monkeypatch, tmp_path):
    sess = _FakeSession([SimpleNamespace(role="user", content="Cześć", tool_calls=[])])
    client = _client_for(monkeypatch, tmp_path, sess)
    response = client.post("/api/session/old-short-session/compress")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True and data["compressed"] is False
    assert "Historia jest już minimalna" in data["reason"]
    assert "HTTP 422" not in data["reason"]


def test_four_heavy_turns_are_really_compacted_and_tool_pairs_survive(monkeypatch, tmp_path):
    messages = [Message.system("Stała instrukcja systemowa")]
    for index in range(4):
        messages.extend(_tool_cycle(index))
    sess = _FakeSession(messages)
    client = _client_for(monkeypatch, tmp_path, sess)
    response = client.post("/api/session/evicted-from-lru/compress")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True and data["compressed"] is True
    assert data["history_after_tokens"] < data["history_before_tokens"] * 0.5
    assert data["saved_tokens"] > 0
    assert sess.saved is True
    # The last two complete turns retain both tool-call declarations and their matching results.
    calls = {tc.id for msg in sess.messages for tc in (getattr(msg, "tool_calls", None) or [])}
    results = {getattr(msg, "tool_call_id", None) for msg in sess.messages if getattr(msg, "role", None) == "tool"}
    assert calls == results
    # Full originals were archived, even when active prompt copies were shortened.
    assert len(sess.archived_messages) >= 2


def test_manual_compression_ignores_auto_cooldown_and_lru_is_rehydrated(monkeypatch, tmp_path):
    messages = [Message.system("system")]
    for index in range(4):
        messages.extend(_tool_cycle(index, payload_size=4000))
    sess = _FakeSession(messages)
    called = []
    original = server.get_or_create_session

    def rehydrate(sid):
        # The session is deliberately absent from the in-memory cache; the endpoint
        # must ask the normal disk-loading path for it rather than requiring cache membership.
        assert sid not in server.SESSIONS
        called.append(sid)
        return sid, sess

    monkeypatch.setattr(server, "SESSIONS", {})
    monkeypatch.setattr(server, "get_or_create_session", rehydrate)
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda root, sid: {"session_id": sid})
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    response = TestClient(server.create_app()).post("/api/session/old-disk-session/compress")
    assert response.status_code == 200 and response.json()["compressed"] is True
    assert called == ["old-disk-session"]


def test_manual_compression_route_remains_lan_pin_protected(monkeypatch, tmp_path):
    salt = "44" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"2468", bytes.fromhex(salt), 310000).hex()
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {
        "pin_hash_algo": "pbkdf2_sha256", "pin_iterations": 310000,
        "pin_salt": salt, "pin_hash": digest,
    }})
    response = TestClient(server.create_app(), base_url="https://testserver").post("/api/session/locked/compress")
    assert response.status_code == 401

def test_auto_compression_boundary_is_safe_and_keeps_six_full_turns():
    from app.context_compress import _recent_cut

    def history(turns):
        rows = [SimpleNamespace(role="system", content="system", tool_calls=[])]
        for index in range(turns):
            call_id = f"auto-{index}"
            rows.extend([
                SimpleNamespace(role="user", content=f"request-{index}", tool_calls=[]),
                SimpleNamespace(role="assistant", content="", tool_calls=[
                    SimpleNamespace(id=call_id, function=SimpleNamespace(name="tool", arguments="{}"))
                ]),
                SimpleNamespace(role="tool", content=f"result-{index}", tool_call_id=call_id, tool_calls=[]),
                SimpleNamespace(role="assistant", content=f"intermediate-{index}", tool_calls=[]),
                SimpleNamespace(role="assistant", content=f"done-{index}", tool_calls=[]),
            ])
        return rows

    # These histories exceed the message-count guard but are shorter than six turns;
    # the previous users[-6] indexing could raise for 4–5 turns.
    assert _recent_cut(history(4)) == 0
    assert _recent_cut(history(5)) == 0
    assert _recent_cut(history(6)) == 0
    seven = history(7)
    cut = _recent_cut(seven)
    assert seven[cut].role == "user"
    assert sum(1 for row in seven[cut:] if row.role == "user") == 6
    calls = {tc.id for row in seven[cut:] for tc in (row.tool_calls or [])}
    results = {row.tool_call_id for row in seven[cut:] if row.role == "tool"}
    assert calls == results
