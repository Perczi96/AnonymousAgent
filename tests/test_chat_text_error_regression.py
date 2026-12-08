import json
import uuid
import unittest
import tempfile
from pathlib import Path
from fastapi.testclient import TestClient
from unittest.mock import patch
from app.analytics import AnalyticsStore
import app.server as server
from app.nemo_session import NemoSession, ChatEvent
from app.error_utils import sanitize_error, provider_error

class ChatTextErrorRegression(unittest.TestCase):
    def setUp(self):
        self.root_tmp=tempfile.TemporaryDirectory(prefix="nemo-chat-test-")
        self.original_root=server.ROOT
        server.ROOT=Path(self.root_tmp.name)
        self.analytics_patch=patch.object(server,"analytics_store",AnalyticsStore(Path(self.root_tmp.name)/"data"/"analytics.jsonl"))
        self.analytics_patch.start()
        self.client=TestClient(server.create_app())
        self.sid='text-regression-'+uuid.uuid4().hex[:8]
    def tearDown(self):
        try:self.client.delete('/api/session/'+self.sid)
        except Exception:pass
        self.analytics_patch.stop()
        server.ROOT=self.original_root
        self.root_tmp.cleanup()
    def test_text_chat_has_initialized_image_paths(self):
        async def fake_chat(self,text,emit,**kwargs):
            emit(ChatEvent('assistant',{'content':'MOCK_TEXT_OK'}))
            return 'MOCK_TEXT_OK'
        with patch.object(NemoSession,'chat',fake_chat):
            response=self.client.post('/api/chat',json={'session_id':self.sid,'text':'test','access_mode':'workspace'})
        events=[json.loads(line[5:].strip()) for line in response.iter_lines() if line and line.startswith('data:')]
        kinds=[e.get('type') for e in events]
        self.assertIn('assistant',kinds);self.assertNotIn('error',kinds);self.assertIn('done',kinds)
    def test_sanitizer_masks_api_secrets(self):
        text='nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 Bearer abcdef123 ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456'
        safe=sanitize_error(text)
        for secret in ('nvapi-','Bearer abcdef','ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ','sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
            self.assertNotIn(secret,safe)
    def test_provider_error_has_readable_http_reason(self):
        class Err(Exception):
            status_code=401
        self.assertIn('HTTP 401',provider_error(Err('Unauthorized'),'Vision','model-x'))
        self.assertIn('nieprawidłowy klucz API',provider_error(Err('Unauthorized'),'Vision','model-x'))

if __name__=='__main__':unittest.main()
