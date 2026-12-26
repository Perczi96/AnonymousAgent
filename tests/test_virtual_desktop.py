import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app.tools.virtual_desktop import VirtualDesktop, VirtualDesktopError


def test_display_selection_never_uses_zero_and_stop_is_idempotent(tmp_path):
    m = VirtualDesktop(tmp_path)
    if not shutil.which('Xvfb'):
        pytest.skip('Xvfb unavailable')
    try:
        state = m.start(1024, 600)
        assert state['running'] is True
        assert state['display'] != ':0'
        assert 90 <= int(state['display'][1:]) <= 120
    finally:
        assert m.stop()['running'] is False
        assert m.stop()['running'] is False


def test_launch_validation_rejects_shell_and_data_paths(tmp_path):
    m = VirtualDesktop(tmp_path)
    with pytest.raises(VirtualDesktopError):
        m.launch_app('bash', ['-c', 'echo unsafe'])
    with pytest.raises(VirtualDesktopError):
        m.launch_app('python3', ['script.py'])
    with pytest.raises(VirtualDesktopError):
        m.launch_app('xfce4-terminal', ['--command=cat ../../data/app_settings.json'])
    with pytest.raises(VirtualDesktopError):
        m.launch_app('xed', ['../../data/app_settings.json'])
    m.display = ':99'
    m._proc = type('P', (), {'poll': lambda self: None})()
    (tmp_path / 'data').mkdir()
    protected = tmp_path / 'data' / 'app_settings.json'; protected.write_text('{}')
    with pytest.raises(VirtualDesktopError):
        m.launch_app('xmessage', [str(protected)])
    with pytest.raises(VirtualDesktopError):
        m.launch_app('xmessage', ['data/app_settings.json'])
    m._proc = None


def test_click_bounds_are_validated(tmp_path):
    m = VirtualDesktop(tmp_path)
    m.width, m.height = 800, 600
    m.display = ':99'
    m._proc = type('P', (), {'poll': lambda self: None})()
    with pytest.raises(VirtualDesktopError):
        m.click(800, 10)
    with pytest.raises(VirtualDesktopError):
        m.move(-1, 0)
    m._proc = None


def test_type_text_never_echoes_or_logs_text(tmp_path, monkeypatch):
    m = VirtualDesktop(tmp_path)
    m.display = ':99'
    m._proc = type('P', (), {'poll': lambda self: None})()
    captured = []
    monkeypatch.setattr(m, '_action', lambda fn: captured.append('action'))
    result = m.type_text('tajne hasło żółć')
    assert result == {'ok': True, 'characters': len('tajne hasło żółć')}
    assert 'tajne hasło żółć' not in repr(captured)
    m._proc = None


def test_tesseract_tsv_rows_are_grouped(monkeypatch, tmp_path):
    m = VirtualDesktop(tmp_path)
    m.display = ':99'
    m._proc = type('P', (), {'poll': lambda self: None})()
    monkeypatch.setattr(m, 'capture_frame', lambda: {'bytes': _tiny_jpeg(), 'width': 1280, 'height': 720, 'sha256': 'x'})
    tsv = ('level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n'
           '5\t1\t1\t1\t1\t1\t10\t20\t50\t20\t90\tKLIKNIJ\n'
           '5\t1\t1\t1\t1\t2\t65\t20\t40\t20\t90\tTEST\n')
    class R: returncode=0; stdout=tsv.encode()
    monkeypatch.setattr(shutil, 'which', lambda name: '/usr/bin/tesseract' if name == 'tesseract' else None)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: type('Proc',(),{'returncode':0,'communicate':lambda self,**kw:(R.stdout,b'')})())
    data = m.inspect_screen()
    assert data['texts'][0]['text'] == 'KLIKNIJ TEST'
    assert data['texts'][0]['x'] == 58
    assert [w['text'] for w in data['word_boxes']] == ['KLIKNIJ','TEST']
    assert data['word_boxes'][0]['x'] == 35 and data['word_boxes'][1]['x'] == 85
    m._proc = None


@pytest.mark.skipif(not all(shutil.which(x) for x in ('Xvfb', 'ffmpeg', 'tesseract', 'xmessage', 'zenity')), reason='X11 live prerequisites missing')
def test_live_xvfb_ocr_click_type_and_cleanup(tmp_path):
    # tkinter is not installed on this image; xmessage + zenity provide a real lightweight GUI path.
    m = VirtualDesktop(tmp_path)
    def wait_window(predicate, timeout=6.0):
        deadline = time.monotonic() + timeout
        current = []
        while time.monotonic() < deadline:
            current = m.list_windows(touch=False)
            match = next((w for w in current if predicate(w)), None)
            if match:
                return match, current
            time.sleep(0.1)
        return None, current
    def wait_process_exit(process, timeout=4.0):
        deadline = time.monotonic() + timeout
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        return process.poll() is not None
    try:
        m.start(1280, 720)
        display_socket = Path('/tmp/.X11-unix') / ('X' + m.display[1:])
        xvfb_process, wm_process = m._proc, m._wm
        button = m.launch_app('xmessage', ['-geometry', '500x200+100+100', '-buttons', 'KLIKNIJ TEST:0', 'TEST OK'])
        windows = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            windows = m.list_windows(touch=False)
            if any('xmessage' in str(w.get('class', '')).lower() for w in windows):
                break
            time.sleep(0.1)
        assert any('xmessage' in str(w.get('class', '')).lower() for w in windows), 'xmessage window did not become visible'
        # Wait for the mapped window's first paint before invoking the several-second OCR subprocess.
        time.sleep(1.2)
        screen = m.inspect_screen(ocr=True, ocr_timeout=20)
        found = next((x for x in screen['texts'] if 'KLIKNIJ TEST' in x['text'].upper()), None)
        assert found, f"Tesseract did not find KLIKNIJ TEST; timed_out={screen.get('ocr_timed_out')} elapsed_ms={screen.get('ocr_elapsed_ms')} texts={screen.get('texts')}"
        click_result = m.click(found['x'], found['y'])
        click_deadline = time.monotonic() + 3.0
        while m._apps[button['pid']].poll() is None and time.monotonic() < click_deadline:
            time.sleep(0.1)
        assert m._apps[button['pid']].poll() is not None, f"GUI button did not receive the click; click={click_result}; OCR={found}"
        entry = m.launch_app('zenity', ['--entry', '--title=TEST', '--text=Wpisz tekst', '--width=500'])
        win, windows = wait_window(lambda w: w.get('title') == 'TEST', timeout=8.0)
        assert win, f'Zenity entry window did not appear; windows={windows}'
        assert win['class'] and win['pid'] > 0
        m.click(win['x'] + win['width']//2, win['y'] + 20)
        m.type_text('Nemo zażółć gęślą jaźń 123')
        time.sleep(0.8)
        typed_screen=m.inspect_screen(ocr_lang='pol+eng',ocr_timeout=20)
        ocr_texts=typed_screen['texts']; assert any('Nemo' in x['text'] and 'zażółć' in x['text'] for x in ocr_texts), ocr_texts
        m.press_key('Return')
        assert wait_process_exit(m._apps[entry['pid']], timeout=4.0), 'Zenity did not close after Return'
        closer = m.launch_app('xmessage', ['-geometry', '300x120+100+100', '-buttons', 'ZAMKNIJ:0', 'TEST'])
        close_window, windows = wait_window(lambda w: w.get('title') == 'xmessage' and int(w.get('width') or 0) == 300 and int(w.get('height') or 0) == 120, timeout=8.0)
        assert close_window, f'Closing xmessage window did not appear; windows={windows}'
        m.focus_window(close_window['id'])
        assert next(w for w in m.list_windows() if w['id'] == close_window['id'])['active'] is True
        m.close_window(close_window['id'])
        assert wait_process_exit(m._apps[closer['pid']], timeout=4.0), 'xmessage did not close after close_window'
        frame = m.capture_frame()
        assert frame['mime'] == 'image/jpeg' and frame['bytes'][:2] == b'\xff\xd8'
    finally:
        app_processes = list(m._apps.values())
        m.stop()
        assert not display_socket.exists()
        assert xvfb_process.poll() is not None
        assert wm_process is None or wm_process.poll() is not None
        assert all(p.poll() is not None for p in app_processes)


def test_desktop_http_lan_pin_and_local_access(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.server import create_app, settings_store
    import app.server as server
    cfg=tmp_path/'virtual_desktop.json'; cfg.write_text('{"enabled":false}',encoding='utf-8')
    monkeypatch.setattr(server,'_DESKTOP_CONFIG_PATH',cfg)
    monkeypatch.setattr(settings_store, 'save', lambda: None)
    network = settings_store.data.setdefault('app_network', {})
    old_hash = network.get('pin_hash', '')
    try:
        network['pin_hash'] = ''
        lan = TestClient(create_app(), base_url='http://127.0.0.1:8765', client=('192.168.1.77', 45678), headers={'Host':'127.0.0.1:8765'})
        response = lan.get('/api/desktop/state')
        assert response.status_code == 403
        assert 'PIN' in response.json()['error']
        local = TestClient(create_app(), base_url='http://127.0.0.1:8765', client=('127.0.0.1', 45678), headers={'Host':'127.0.0.1:8765'})
        response = local.get('/api/desktop/state')
        assert response.status_code == 200
        assert response.json()['enabled'] is False
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect) as exc:
            with lan.websocket_connect('/api/desktop/live-stream',headers={'Host':'127.0.0.1:8765','Origin':'http://127.0.0.1:8765'}):
                pass
        assert exc.value.code == 4403
    finally:
        network['pin_hash'] = old_hash


def test_desktop_http_and_ws_reject_bad_lan_auth(monkeypatch):
    from fastapi.testclient import TestClient
    from app.server import create_app, settings_store
    monkeypatch.setattr(settings_store, 'save', lambda: None)
    network=settings_store.data.setdefault('app_network',{})
    old_hash=network.get('pin_hash','')
    try:
        network['pin_hash']='test-hash-not-a-secret'
        client=TestClient(create_app(),base_url='http://127.0.0.1:8765',client=('192.168.1.78',45679),headers={'Host':'127.0.0.1:8765'})
        assert client.get('/api/desktop/state').status_code==401
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect('/api/desktop/live-stream',headers={'Host':'127.0.0.1:8765','Origin':'http://127.0.0.1:8765'}):
                pass
        assert exc.value.code == 4401
    finally:
        network['pin_hash']=old_hash


def test_virtual_desktop_tool_is_strictly_opt_in_and_preserves_36_base_tools(tmp_path):
    import json
    from app.nemo_session import NemoSession
    disabled = NemoSession(tmp_path, {}, 'vd-disabled', 'workspace', load_existing=False)
    before = [tool.name for tool in disabled.tools]
    assert len(before) == 36
    assert 'virtual_desktop' not in before
    config = tmp_path / 'data' / 'virtual_desktop.json'
    config.write_text(json.dumps({'enabled': True, 'width': 1280, 'height': 720, 'idle_minutes': 15}), encoding='utf-8')
    enabled = NemoSession(tmp_path, {}, 'vd-enabled', 'workspace', load_existing=False)
    after = [tool.name for tool in enabled.tools]
    assert len(after) == 37
    assert after[:-1] == before
    assert after[-1] == 'virtual_desktop'


def test_idle_timeout_is_based_on_real_user_or_agent_activity(tmp_path):
    m=VirtualDesktop(tmp_path);m.idle_minutes=1;m.last_activity=100.0
    m._proc=type('P',(),{'poll':lambda self:None})()
    assert m._idle_expired(now=159.9) is False
    assert m._idle_expired(now=160.0) is True
    m._proc=None


def test_agent_tool_respects_disabled_setting_and_human_takeover(tmp_path):
    import asyncio, json
    from app.tools.virtual_desktop import VirtualDesktopTool, get_virtual_desktop
    root=tmp_path; workspace=root/'workspace'/'agent-session'; workspace.mkdir(parents=True)
    config=root/'data'/'virtual_desktop.json'; config.parent.mkdir(exist_ok=True)
    tool=VirtualDesktopTool(workspace=workspace)
    config.write_text(json.dumps({'enabled':False}),encoding='utf-8')
    disabled=asyncio.run(tool.execute(action='start'))
    assert 'wyłączony' in str(disabled).lower()
    config.write_text(json.dumps({'enabled':True}),encoding='utf-8')
    manager=get_virtual_desktop(); manager.human_control=True
    try:
        paused=asyncio.run(tool.execute(action='click',x=1,y=1))
        assert 'przejął kontrolę' in str(paused).lower()
        manager.human_control=False
        blocked=asyncio.run(tool.execute(action='launch_app',command='thunar',args=[]))
        assert 'menedżera plików' in str(blocked).lower()
        manager.list_windows=lambda:[{'id':'0x10','title':'Terminal','class':'Xfce4-terminal','x':0,'y':0,'width':400,'height':300,'active':True}]
        guarded=asyncio.run(tool.execute(action='type_text',text='PRIVATE TEXT'))
        assert 'nie steruje terminalem' in str(guarded).lower()
    finally:
        manager.human_control=False


def test_main_settings_save_does_not_reset_virtual_desktop_flag(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    import app.server as server
    cfg=tmp_path/'virtual_desktop.json'
    cfg.write_text(json.dumps({'enabled':True,'width':1280,'height':720,'idle_minutes':15}),encoding='utf-8')
    monkeypatch.setattr(server,'_DESKTOP_CONFIG_PATH',cfg)
    monkeypatch.setattr(server.settings_store, 'save', lambda: None)
    client=TestClient(server.create_app())
    response=client.post('/api/settings',json={'ask_before_risky':False})
    assert response.status_code==200, response.text
    assert json.loads(cfg.read_text(encoding='utf-8'))['enabled'] is True


def test_agent_dispatcher_reads_current_shared_flag_and_allows_actions_without_restart(tmp_path, monkeypatch):
    import asyncio, json
    import app.tools.virtual_desktop as vd
    from app.tools.virtual_desktop import VirtualDesktopTool
    root=tmp_path; workspace=root/'workspace'/'nested'/'session'; workspace.mkdir(parents=True)
    config=root/'data'/'virtual_desktop.json'; config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({'enabled':False}),encoding='utf-8')
    tool=VirtualDesktopTool(workspace=workspace)
    assert 'Włącz dla agenta' in str(asyncio.run(tool.execute(action='press_key',key='Return')))
    config.write_text(json.dumps({'enabled':True}),encoding='utf-8')
    manager=vd.get_virtual_desktop()
    monkeypatch.setattr(manager,'status',lambda:{'running':True})
    monkeypatch.setattr(manager,'list_windows',lambda touch=True:[])
    monkeypatch.setattr(manager,'inspect_screen',lambda *a,**k:{'ok':True,'texts':[]})
    monkeypatch.setattr(manager,'focus_window',lambda wid:{'ok':True})
    monkeypatch.setattr(manager,'press_key',lambda key:{'ok':True})
    async def run(action,**kw):
        result=await tool.execute(action=action,**kw)
        assert 'Wirtualny pulpit jest wyłączony w Ustawieniach aplikacji' not in str(result)
        assert 'Dostęp agenta do Wirtualnego pulpitu jest wyłączony' not in str(result)
        assert 'Error' not in str(result)
        return result
    for action,kw in [('status',{}),('list_windows',{}),('inspect_screen',{}),('focus_window',{'window_id':'0x10'}),('press_key',{'key':'Return'})]:
        assert asyncio.run(run(action,**kw)) is not None


@pytest.mark.skipif(not all(shutil.which(x) for x in ('Xvfb','ffmpeg','tesseract')),reason='X11 wallpaper prerequisites missing')
def test_live_wallpaper_is_not_black_compact_jpeg_and_ocr_empty(tmp_path):
    from PIL import Image, ImageStat
    import io
    m=VirtualDesktop(tmp_path)
    try:
        m.start(1280,720)
        frame=m.capture_frame()
        image=Image.open(io.BytesIO(frame['bytes'])).convert('RGB')
        stat=ImageStat.Stat(image)
        assert max(stat.stddev)>1.0
        assert image.getpixel((640,360)) != (0,0,0)
        assert len(frame['bytes']) < 100_000
        inspected=m.inspect_screen(ocr=True)
        assert inspected['texts']==[]
        assert m._wallpaper_pixmap
    finally:
        m.stop()
        assert m._wallpaper_pixmap==0


def _tiny_jpeg():
    from PIL import Image
    import io
    b=io.BytesIO(); Image.new('RGB',(1280,720),(20,30,45)).save(b,format='JPEG'); return b.getvalue()


def test_virtual_desktop_description_and_status_forbid_physical_display(tmp_path, monkeypatch):
    import app.tools.virtual_desktop as vd
    from app.tools.virtual_desktop import VirtualDesktopTool
    desc=VirtualDesktopTool(workspace=tmp_path).description
    assert 'ZAKAZANY' in desc
    assert 'launch_app' in desc and 'NIGDY' in desc
    m=vd.get_virtual_desktop(); monkeypatch.setattr(m,'status',lambda:{'ok':True,'running':True,'display':':90','active_display':':90','note':'To jest Twój izolowany pulpit; nigdy :0.'})
    tool=VirtualDesktopTool(workspace=tmp_path)
    import asyncio
    out=str(asyncio.run(tool.execute(action='status')))
    assert ':90' in out and 'fizycznym :0' in out


def test_shell_display_guard_routes_only_enabled_running_virtual_desktop(tmp_path, monkeypatch):
    import json
    import app.tools.virtual_desktop as vd
    from app.nemo_session import _shell_virtual_display
    m=vd.get_virtual_desktop(); old=(m.display,m._proc)
    m.display=':90'; m._proc=type('P',(),{'poll':lambda self:None})()
    cfg=tmp_path/'data'/'virtual_desktop.json'; cfg.parent.mkdir(); cfg.write_text('{"enabled":true}')
    try:
        env={'DISPLAY':':0','PATH':'/bin'}
        assert _shell_virtual_display('xmessage hello',env,tmp_path/'workspace')['DISPLAY']==':90'
        explicit={'DISPLAY':':0'}
        assert _shell_virtual_display('DISPLAY=:0 xmessage hello',explicit,tmp_path/'workspace')['DISPLAY']==':0'
        cfg.write_text('{"enabled":false}')
        disabled={'DISPLAY':':0'}
        assert _shell_virtual_display('xmessage hello',disabled,tmp_path/'workspace')['DISPLAY']==':0'
        cfg.write_text('{"enabled":true}')
        m._proc=type('P',(),{'poll':lambda self:1})()
        stopped={'DISPLAY':':0'}
        assert _shell_virtual_display('xmessage hello',stopped,tmp_path/'workspace')['DISPLAY']==':0'
    finally: m.display,m._proc=old


def test_inspect_screen_ocr_false_grid_and_region_global_coordinates(tmp_path, monkeypatch):
    import io
    from PIL import Image
    m=VirtualDesktop(tmp_path); m.display=':90'; m._proc=type('P',(),{'poll':lambda self:None})()
    raw=_tiny_jpeg(); monkeypatch.setattr(m,'capture_frame',lambda:{'bytes':raw,'width':1280,'height':720,'sha256':'framehash'})
    monkeypatch.setattr(m,'list_windows',lambda touch=False:[{'id':'0x10','title':'ZAP','x':100,'y':50,'width':500,'height':300}])
    monkeypatch.setattr(shutil,'which',lambda x:'/usr/bin/tesseract')
    class R: returncode=0; stdout=('level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n5\t1\t1\t1\t1\t1\t10\t20\t50\t20\t90\tAlert\n').encode()
    monkeypatch.setattr(subprocess,'Popen',lambda *a,**k:type('Proc',(),{'communicate':lambda self,**kw:(R.stdout,b''),'returncode':0})())
    noocr=m.inspect_screen(ocr=False,grid=True)
    assert noocr['texts']==[] and noocr['screenshot_path'].endswith('.jpg')
    saved=tmp_path/noocr['screenshot_path']; assert saved.is_file()
    data=m.inspect_screen(ocr=True,region=[100,50,500,300])
    assert data['texts'][0]['x']==135 and data['texts'][0]['y']==80
    data2=m.inspect_screen(ocr=True,window_id='0x10')
    # window_id selects the client but must preserve root-screen coordinates and popup area.
    assert data2['texts'][0]['x']==35 and data2['texts'][0]['y']==30
    assert data2['target_window']['id']=='0x10'
    m._proc=None


def test_inspect_screen_tesseract_timeout_kills_group_and_returns_grid_fallback(tmp_path, monkeypatch):
    import subprocess as sp
    m=VirtualDesktop(tmp_path); m.display=':90'; m._proc=type('P',(),{'poll':lambda self:None})()
    monkeypatch.setattr(m,'capture_frame',lambda:{'bytes':_tiny_jpeg(),'width':1280,'height':720,'sha256':'framehash'})
    monkeypatch.setattr(m,'list_windows',lambda touch=False:[{'id':'0x22','title':'ZAP','x':1,'y':2,'width':600,'height':400}])
    monkeypatch.setattr(shutil,'which',lambda x:'/usr/bin/tesseract')
    class Fake:
        pid=98765; returncode=None
        def __init__(self): self.calls=0
        def communicate(self,**kw):
            self.calls+=1
            if self.calls==1: raise sp.TimeoutExpired('tesseract',20)
            self.returncode=-9; return b'',b''
    fake=Fake(); monkeypatch.setattr(sp,'Popen',lambda *a,**k:fake)
    killed=[]; monkeypatch.setattr(os,'killpg',lambda pid,sig:killed.append((pid,sig)))
    result=m.inspect_screen(ocr=True)
    assert result['ok'] is True and result['ocr_timed_out'] is True
    assert result['windows'][0]['title']=='ZAP' and result['screenshot_path']
    assert (tmp_path/result['screenshot_path']).is_file()
    assert killed and killed[0][0]==fake.pid
    m._proc=None


def test_tesseract_is_single_threaded_and_uses_sparse_gui_mode(tmp_path, monkeypatch):
    m=VirtualDesktop(tmp_path); m.display=':90'; m._proc=type('P',(),{'poll':lambda self:None})()
    monkeypatch.setattr(m,'capture_frame',lambda:{'bytes':_tiny_jpeg(),'width':1280,'height':720,'sha256':'x'})
    monkeypatch.setattr(m,'list_windows',lambda touch=False:[])
    monkeypatch.setattr(shutil,'which',lambda x:'/usr/bin/tesseract')
    seen={}
    class P:
        returncode=0
        def communicate(self,**kw): return b'level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n',b''
    def fake(*args,**kwargs): seen.update(kwargs); seen['argv']=args[0]; return P()
    monkeypatch.setattr(subprocess,'Popen',fake)
    m.inspect_screen(ocr=True)
    assert seen['env']['OMP_THREAD_LIMIT']=='1'
    assert '--psm' in seen['argv'] and seen['argv'][seen['argv'].index('--psm')+1]=='11'
    assert seen['start_new_session'] is True
    assert seen['argv'][seen['argv'].index('-l')+1]=='pol+eng'
    m._proc=None


def test_click_activates_current_window_and_uses_realistic_xtest_timing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    m=VirtualDesktop(tmp_path); m.display=':90'; m.width=1280; m.height=720
    m._proc=type('P',(),{'poll':lambda self:None})()
    calls=[]; sleeps=[]
    class X:
        def XFlush(self,d): calls.append(('flush',))
        def XSync(self,d,v): calls.append(('sync',))
    class T:
        def XTestFakeMotionEvent(self,d,screen,x,y,delay): calls.append(('move',x,y))
        def XTestFakeButtonEvent(self,d,b,pressed,delay): calls.append(('button',b,pressed))
    m._x=X(); m._xtst=T()
    hashes=iter(['before','after'])
    monkeypatch.setattr(m,'_frame_hash',lambda:next(hashes))
    monkeypatch.setattr(m,'list_windows',lambda touch=False:[])
    monkeypatch.setattr(m,'_active_window_id',lambda:'0x10')
    activated=[]
    monkeypatch.setattr(m,'_activate_window',lambda wid:activated.append(wid) or True)
    monkeypatch.setattr(m,'_action',lambda fn:fn(None))
    monkeypatch.setattr('app.tools.virtual_desktop.time.sleep',lambda seconds:sleeps.append(seconds))
    result=m.click(50,50)
    assert activated==['0x10']
    assert calls[:2]==[('move',50,50),('flush',)]
    assert ('button',1,1) in calls and ('button',1,0) in calls
    assert .03<=sleeps[0]<=.05 and .05<=sleeps[1]<=.08
    assert result=={'ok':True,'screen_changed':True,'sha256_before':'before','sha256_after':'after'}
    m._proc=None


def test_focus_window_sets_confirmed_x11_focus(tmp_path,monkeypatch):
    m=VirtualDesktop(tmp_path); m.display=':90'; m._proc=type('P',(),{'poll':lambda self:None})()
    monkeypatch.setattr(m,'_window',lambda wid:wid)
    monkeypatch.setattr(m,'_activate_window',lambda wid:wid=='0x42')
    result=m.focus_window('0x42')
    assert result['focused_window_id']=='0x42' and result['focus_requested'] is True
    m._proc=None


def test_press_key_f10_and_reports_screen_hashes(tmp_path,monkeypatch):
    from types import SimpleNamespace
    m=VirtualDesktop(tmp_path); m.display=':90'; m._proc=type('P',(),{'poll':lambda self:None})()
    events=[]
    class X:
        def XKeysymToKeycode(self,d,sym): events.append(('keycode',sym)); return 44
        def XFlush(self,d): pass
        def XSync(self,d,v): pass
    class T:
        def XTestFakeKeyEvent(self,d,key,pressed,delay): events.append(('key',key,pressed))
    m._x=X(); m._xtst=T()
    hashes=iter(['pre','post']); monkeypatch.setattr(m,'_frame_hash',lambda:next(hashes))
    monkeypatch.setattr(m,'_active_window_id',lambda:'')
    monkeypatch.setattr(m,'_action',lambda fn:fn(None))
    monkeypatch.setattr('app.tools.virtual_desktop.time.sleep',lambda *_:None)
    result=m.press_key('F10')
    assert ('keycode',0xffc7) in events
    assert result['screen_changed'] is True and result['sha256_before']=='pre' and result['sha256_after']=='post'
    m._proc=None


def test_inspect_screen_find_folds_polish_diacritics_and_returns_word_coordinates(monkeypatch, tmp_path):
    m = VirtualDesktop(tmp_path)
    m.display = ':99'
    m._proc = type('P', (), {'poll': lambda self: None})()
    monkeypatch.setattr(m, 'capture_frame', lambda: {'bytes': _tiny_jpeg(), 'width': 1280, 'height': 720, 'sha256': 'x'})
    tsv = ('level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n'
           '5\t1\t1\t1\t1\t1\t100\t40\t70\t20\t90\tżądanie\n'
           '5\t1\t2\t1\t1\t1\t300\t80\t65\t20\t90\tZadanie\n')
    class Proc:
        returncode = 0
        def communicate(self, **kwargs): return tsv.encode(), b''
    monkeypatch.setattr(shutil, 'which', lambda name: '/usr/bin/tesseract' if name == 'tesseract' else None)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: Proc())
    data = m.inspect_screen(find='Żądanie')
    matches = [item for item in data['matches'] if item['source'] == 'word']
    assert [(item['text'], item['x'], item['y'], item['box']) for item in matches] == [
        ('żądanie', 135, 50, [100, 40, 70, 20]),
        ('Zadanie', 332, 90, [300, 80, 65, 20]),
    ]
    m._proc = None
