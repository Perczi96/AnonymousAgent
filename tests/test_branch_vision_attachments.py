import asyncio, tempfile, unittest, io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from nanomuse.schema import Message
from app.branching import branch_messages
from app.attachments import prepare_upload, analyze_images

class BranchingTests(unittest.TestCase):
    def test_selected_tool_call_includes_complete_result_pair(self):
        msgs=[{'role':'user','content':'task'},
              {'role':'assistant','tool_calls':[{'id':'c1','name':'a'},{'id':'c2','name':'b'}]},
              {'role':'tool','tool_call_id':'c1','content':'r1'},
              {'role':'tool','tool_call_id':'c2','content':'r2'},
              {'role':'assistant','content':'done'}]
        branch,err=branch_messages(msgs,1)
        self.assertIsNone(err);self.assertEqual(len(branch),4)
        callids={c['id'] for c in branch[1]['tool_calls']}
        resultids={m['tool_call_id'] for m in branch if m['role']=='tool'}
        self.assertEqual(callids,resultids);self.assertEqual(len(msgs),5)
    def test_selected_tool_result_starts_with_matching_call(self):
        msgs=[{'role':'user','content':'x'},{'role':'assistant','tool_calls':[{'id':'a'}]},{'role':'tool','tool_call_id':'a','content':'ok'}]
        branch,err=branch_messages(msgs,2)
        self.assertIsNone(err);self.assertEqual([x['role'] for x in branch],['assistant','tool'])
    def test_incomplete_call_group_is_removed(self):
        msgs=[{'role':'user','content':'x'},{'role':'assistant','tool_calls':[{'id':'a'},{'id':'b'}]},{'role':'tool','tool_call_id':'a','content':'partial'}]
        branch,err=branch_messages(msgs,1)
        self.assertIsNone(err);self.assertEqual(branch,[msgs[0]])

class AttachmentTests(unittest.TestCase):
    def test_text_upload_safe_and_clipped(self):
        with tempfile.TemporaryDirectory() as td:
            a=prepare_upload(Path(td),'session_1','../../secret.txt',b'x'*13000,'text/plain')
            self.assertEqual(a['name'],'secret.txt');self.assertIn('[ucięto',a['text']);self.assertTrue(Path(a['path']).is_file());self.assertNotIn('base64',a)
    def test_image_compressed_and_direct_vision_path_only(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            buf=io.BytesIO();Image.new('RGB',(2500,1200),(10,20,30)).save(buf,'PNG')
            a=prepare_upload(Path(td),'s','photo.png',buf.getvalue(),'image/png')
            original=Image.open(a['path']);self.assertEqual(original.size,(2500,1200));self.assertTrue(a['path'].endswith('.png'));original.close()
            im=Image.open(a['vision_path']);self.assertLessEqual(max(im.size),1600);self.assertTrue(a['vision_path'].endswith('.jpg'));im.close()
            summary,paths,label=asyncio.run(analyze_images(Path(td),{}, {'model':'primary','provider':'openai'},[a],'describe',mode='direct'))
            self.assertEqual(paths,[a['vision_path']]);self.assertEqual(label,'primary');self.assertFalse(summary)
    def test_vision_fallback_second_model(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'test.png';from PIL import Image;Image.new('RGB',(1,1)).save(p)
            settings={'provider_profiles':{'visionA':{'template':'nvidia','base_url':'https://nim.example/v1','api_key':'fake-a'},'visionB':{'template':'openrouter','base_url':'https://router.example/v1','api_key':'fake-b'}},'vision_models':[{'provider':'visionA','model':'first','enabled':True},{'provider':'visionB','model':'second','enabled':True}]}
            attachments=[{'name':'img.png','kind':'image','path':str(p)}]
            calls=[]
            class Fake:
                def __init__(self,model):self.model=model
                async def ask(self,*args,**kwargs):
                    if self.model=='first':raise RuntimeError('429 rate limit')
                    return SimpleNamespace(content='OCR: TEST; scena: pixel',to_message=lambda:SimpleNamespace(content='OCR: TEST; scena: pixel'))
            def factory(cfg,**kw):calls.append(cfg.model);return Fake(cfg.model)
            with patch('nanomuse.llm.create_llm',factory):
                result,paths,label=asyncio.run(analyze_images(Path(td),settings,{'model':'text-main','provider':'openai'},attachments,'read it',mode='dedicated'))
            self.assertEqual(calls,['first','second']);self.assertEqual(label,'openrouter / second');self.assertIn('OCR: TEST',result);self.assertEqual(paths,[])

class PlanTests(unittest.TestCase):
    def test_plan_proposal_creates_visible_steps_and_saves(self):
        with tempfile.TemporaryDirectory() as td:
            obj=object.__new__(__import__('app.nemo_session',fromlist=['NemoSession']).NemoSession)
            obj.root=Path(td);obj.session_id='plan_test';obj.data_dir=Path(td)/'data';obj.app_settings={};obj.lang='pl';obj.custom_prompt='';obj.system_prompt_enabled=True;obj.reinject_every=5;obj.access_mode='workspace';obj.thinking_level='off';obj.llm_config={};obj.user_msg_count=0;obj.messages=[];obj.archived_messages=[];obj.created_at=1;obj.updated_at=1;obj.title='Nowa sesja';obj.plan=[];obj.plan_first=False;obj.pending_plan=None;obj.attachments=[];obj.branch_meta=None;obj.exact_mode=True;obj.interrupted=False;obj.last_usage={};obj.last_prompt_estimate=0;obj.llm=SimpleNamespace(ask=lambda *a,**k:None)
            class FakeLLM:
                async def ask(self,*a,**k):return SimpleNamespace(content='{"title":"Test","steps":[{"text":"Krok A"},{"text":"Krok B"},{"text":"Krok C"}]}',to_message=lambda:SimpleNamespace(content=''))
            obj.llm=FakeLLM()
            draft=asyncio.run(obj.propose_plan('zrób test',lambda e:None))
            self.assertEqual(len(draft['steps']),3);self.assertEqual(obj.messages[-1].role.value,'assistant');self.assertTrue((Path(td)/'data'/'sessions'/'plan_test.json').is_file())

if __name__=='__main__':unittest.main()
