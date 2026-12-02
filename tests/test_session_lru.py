from collections import OrderedDict
from pathlib import Path
from nanomuse.schema import Message
import app.server as server


class ActiveTask:
    def done(self): return False


def test_lru_evicts_only_idle_sessions_and_reload_restores_history_and_attachments(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'ROOT', tmp_path)
    monkeypatch.setattr(server, 'SESSIONS', OrderedDict())
    monkeypatch.setattr(server, 'ACTIVE_CHATS', {})
    monkeypatch.setattr(server, 'CHAT_LOCKS', {})
    monkeypatch.setattr(server, 'INTERRUPTED_SESSIONS', {})
    monkeypatch.setattr(server, 'SESSION_CACHE_MAX', 2)
    monkeypatch.setenv('NEMO_SESSION_CACHE_MAX', '2')

    _, a = server.get_or_create_session('session-a')
    a.messages.append(Message.user('A remains active'))
    a.save(touch=True)
    server.ACTIVE_CHATS['session-a'] = {'task': ActiveTask()}

    _, b = server.get_or_create_session('session-b')
    b.messages.append(Message.user('Persist this history'))
    b.attachments = [{'id':'att-b','owner_session_id':'session-b','name':'notes.txt','path':str(tmp_path/'upload.txt'),'size':12}]
    b.save(touch=True)

    server.get_or_create_session('session-c')
    assert 'session-a' in server.SESSIONS  # active run is never evicted
    assert 'session-b' not in server.SESSIONS  # least-recently-used idle session is evicted
    assert len(server.SESSIONS) <= 2

    _, restored = server.get_or_create_session('session-b')
    assert any(getattr(m, 'content', '') == 'Persist this history' for m in restored.messages)
    assert restored.attachments[0]['id'] == 'att-b'
    assert restored.attachments[0]['owner_session_id'] == 'session-b'
    assert len(server.SESSIONS) <= 2


def test_pending_plan_and_pending_approval_prevent_eviction():
    class Session:
        pending_plan={'title':'awaiting approval'}
        _current_emit=None
        class Approvals:
            _pending={}
            def pending(self): return list(self._pending.values())
        approvals=Approvals()
        def save(self,touch=False): return True
    sess=Session()
    assert server._session_has_live_work('pending',sess)
    sess.pending_plan=None
    sess.approvals._pending={'approval-1':{}}
    assert server._session_has_live_work('pending',sess)


def test_pending_plan_and_pending_approval_prevent_eviction():
    class Session:
        pending_plan={'title':'awaiting approval'}
        _current_emit=None
        class Approvals:
            def __init__(self): self._pending={}
            def pending(self): return list(self._pending.values())
        approvals=Approvals()
        def save(self,touch=False): return True
    sess=Session()
    assert server._session_has_live_work('pending',sess)
    sess.pending_plan=None
    sess.approvals._pending={'approval-1':{}}
    assert server._session_has_live_work('pending',sess)
