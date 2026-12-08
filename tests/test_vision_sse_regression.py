import io
import json
import uuid
import unittest
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from fastapi.testclient import TestClient
from app.analytics import AnalyticsStore
import app.server as server

class VisionSSERegression(unittest.TestCase):
    def setUp(self):
        self.root_tmp=tempfile.TemporaryDirectory(prefix="nemo-vision-test-")
        self.original_root=server.ROOT
        server.ROOT=Path(self.root_tmp.name)
        self.analytics_patch=patch.object(server,"analytics_store",AnalyticsStore(Path(self.root_tmp.name)/"data"/"analytics.jsonl"))
        self.analytics_patch.start()
        self.client=TestClient(server.create_app())
        self.sid='vision-regression-'+uuid.uuid4().hex[:8]
        b=io.BytesIO();Image.new('RGB',(1200,800),'white').save(b,format='PNG')
        response=self.client.post('/api/attachments/upload',files={'file':('regression.png',b.getvalue(),'image/png')},data={'session_id':self.sid})
        self.assertEqual(response.status_code,200)
        self.aid=response.json()['attachments'][0]['id']
    def tearDown(self):
        try:self.client.delete('/api/session/'+self.sid)
        except Exception:pass
        shutil.rmtree(Path(server.ROOT)/'data'/'uploads'/self.sid,ignore_errors=True)
        self.analytics_patch.stop()
        server.ROOT=self.original_root
        self.root_tmp.cleanup()
    def test_vision_exception_emits_error_and_done(self):
        async def fail(*args,**kwargs):raise RuntimeError('mock Vision HTTP 429')
        with patch('app.attachments.analyze_images',fail):
            response=self.client.post('/api/chat',json={'session_id':self.sid,'text':'test image','attachment_ids':[self.aid]})
        events=[json.loads(line[5:].strip()) for line in response.iter_lines() if line and line.startswith('data:')]
        kinds=[e.get('type') for e in events]
        self.assertIn('error',kinds);self.assertIn('done',kinds)
        self.assertTrue(any('429' in e.get('text','') for e in events if e.get('type')=='error'))
    def test_error_event_masks_api_secret(self):
        async def fail(*args,**kwargs):raise RuntimeError('HTTP 401 Bearer nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456')
        with patch('app.attachments.analyze_images',fail):
            response=self.client.post('/api/chat',json={'session_id':self.sid,'text':'test image','attachment_ids':[self.aid]})
        events=[json.loads(line[5:].strip()) for line in response.iter_lines() if line and line.startswith('data:')]
        err=next(e.get('text','') for e in events if e.get('type')=='error')
        self.assertIn('401',err);self.assertIn('[SECRET MASKED]',err)
        self.assertNotIn('nvapi-',err);self.assertNotIn('ABCDEFGHIJKLMNOPQRSTUVWXYZ123456',err)
        self.assertIn('done',[e.get('type') for e in events])
    def test_stream_starts_before_vision_call(self):
        async def fail(*args,**kwargs):raise RuntimeError('mock timeout')
        with patch('app.attachments.analyze_images',fail):
            response=self.client.post('/api/chat',json={'session_id':self.sid,'text':'test image','attachment_ids':[self.aid]})
        events=[json.loads(line[5:].strip()) for line in response.iter_lines() if line and line.startswith('data:')]
        self.assertEqual(events[0].get('type'),'meta')
        self.assertEqual(events[1].get('type'),'status')
        self.assertEqual(events[-1].get('type'),'done')

if __name__=='__main__':unittest.main()
