import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.nemo_session import await_stream_with_timeouts, IdleStreamTimeout, TotalLLMTimeout, _ActivityStream


def test_stream_can_run_longer_than_idle_window_when_chunks_keep_arriving():
    async def run():
        activity = asyncio.Event()
        last = [asyncio.get_running_loop().time()]
        async def stream():
            for _ in range(5):
                await asyncio.sleep(0.06)
                last[0] = asyncio.get_running_loop().time()
                activity.set()
            return "complete"
        task = asyncio.create_task(stream())
        return await await_stream_with_timeouts(task, activity, last, total_timeout=1.0, idle_timeout=0.1)
    assert asyncio.run(run()) == "complete"


def test_stream_idle_timeout_is_clear_and_cancels_task():
    async def run():
        activity = asyncio.Event()
        last = [asyncio.get_running_loop().time()]
        task = asyncio.create_task(asyncio.sleep(5))
        with pytest.raises(asyncio.TimeoutError, match="idle stream timeout"):
            await await_stream_with_timeouts(task, activity, last, total_timeout=2.0, idle_timeout=0.05)
        assert task.cancelling() > 0
    asyncio.run(run())


def test_production_uses_60_second_idle_and_setting_total_timeout_for_primary_and_fallback():
    src = Path('app/nemo_session.py').read_text()
    assert 'await_stream_with_timeouts(task, activity, last_activity, total_timeout, 60.0, started=started)' in src
    assert '_instrument_raw_stream(llm_obj, activity, last_activity, loop)' in src
    assert 'getattr(getattr(llm_obj, "settings", None), "timeout", None)' in src
    assert 'float(llm.get("timeout", 180) or 180)' in src
    assert 'float(timeout or 180)' in src
    assert 'timeout=45.0' not in src


def test_workspace_download_route_confines_paths_to_session_workspace(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server
    sid = 'test-session-safe'
    ws = tmp_path / 'workspace' / 'sessions' / sid
    ws.mkdir(parents=True)
    (ws / 'hello.md').write_text('hello', encoding='utf-8')
    outside = tmp_path / 'secret.txt'
    outside.write_text('nope', encoding='utf-8')
    fake = SimpleNamespace(workspace=ws)
    monkeypatch.setattr(server, 'get_or_create_session', lambda _sid: (_sid, fake))
    client = TestClient(server.create_app())
    ok = client.get(f'/api/sessions/{sid}/workspace/download', params={'path':'hello.md'})
    assert ok.status_code == 200 and ok.content == b'hello'
    assert 'attachment' in ok.headers.get('content-disposition', '').lower()
    bad = client.get(f'/api/sessions/{sid}/workspace/download', params={'path':'../secret.txt'})
    assert bad.status_code == 404
    absolute = client.get(f'/api/sessions/{sid}/workspace/download', params={'path':str(outside)})
    assert absolute.status_code == 404


def test_vision_legacy_text_is_hidden_only_in_ui_not_prompt_or_backend_context():
    ui = Path('app/ui.html').read_text()
    assert 'Analiza obrazów przez Vision:' in ui
    assert "details.className='vision-analysis-fold'" in ui
    assert 'attachment_refs' in Path('app/server.py').read_text()
    # The backend continues to append analyzed image context to the user turn.
    backend = Path('app/server.py').read_text()
    assert 'task_text += \"\\n\\n[Analiza obrazów przez Vision:' in backend


def test_download_button_and_current_date_prompt_are_present():
    ui = Path('app/ui.html').read_text()
    prompt = Path('app/nemo_session.py').read_text()
    assert 'workspace/download?path=' in ui
    assert 'Dzisiejsza data:' in prompt
    assert 'automatycznie przycisk pobierania w czacie' in prompt


def test_quick_model_switch_uses_active_provider_cache_and_filters_unconfigured_profiles():
    ui = Path('app/ui.html').read_text()
    assert "const cached=cache[activeBase]" in ui
    assert "profile._api_key_set||(['ollama','lmstudio'].includes(pid)&&profile.base_url)" in ui
    assert "prof._api_key_set||['ollama','lmstudio'].includes(prof.template)" in ui
    assert "settings=await fetch('/api/settings'" in ui
    assert "refreshQuickModelOptions();" in ui
    server = Path('app/server.py').read_text()
    assert 'cached_models=cache.get(cache_url,[])' in server
    assert 'key.startswith("sk-or-v1-")' in server
    assert 'old_provider.get("api_key","") if str(old_provider.get("template") or "")==profile_id' in server


def test_thinking_quick_switch_is_two_way_with_model_settings():
    ui = Path('app/ui.html').read_text()
    assert "quick.id='thinkingQuickLevel'" in ui
    assert "original.value=quick.value;await changeThinking()" in ui
    assert "thinkingQuick.value=document.getElementById('thinkingLevel').value" in ui
    assert "document.getElementById('thinkingLevel').addEventListener('change', changeThinking)" in ui


def test_multiline_legacy_vision_block_is_moved_out_of_user_bubble():
    ui=Path('app/ui.html').read_text()
    assert 'function splitVisionUserContent(raw)' in ui
    assert 'const marker=display.search(/\\[Analiza obrazów przez Vision:' in ui
    assert 'const legacy=/(?:📸|📷)' in ui
    assert 'display.slice(close+1)' in ui
    assert "contentNode.innerHTML = role==='assistant' ? formatMsg(displayContent)" in ui
    assert "pre.textContent=visionDetails" in ui


def test_self_healing_user_messages_are_system_folds_without_user_actions():
    ui=Path('app/ui.html').read_text()
    assert 'function isInternalSystemUserMessage(raw)' in ui
    assert "div.className='msg '+(internal?'system-note'" in ui
    assert "system-note-fold" in ui
    assert "(activeRunContainer||chat).appendChild(div); maybeScrollChat(); return div;" in ui
    assert 'Auto-korekta narzędzia (rozwiń)' in ui


def test_composer_context_pill_is_inside_toolbar_and_has_no_empty_container():
    js=Path('app/static/nemo_addons.js').read_text()
    css=Path('app/static/nemo_addons.css').read_text()
    assert "ensureEl('nemo-ctx-bar', html, composer, false)" in js
    assert 'composer.appendChild(el)' in js
    assert '.composer-tools-row{' in css and 'display:flex!important' in css
    assert 'height:auto!important;min-height:0!important' in css
    assert '.nemo-ctx-bar{' in css and 'display:inline-flex!important' in css
    assert 'flex:0 0 auto!important' in css


def test_chat_bubbles_wrap_paths_but_pre_keeps_horizontal_scroll():
    css=Path('app/static/nemo_addons.css').read_text()
    assert 'overflow-wrap:anywhere!important;word-break:break-word!important' in css
    assert '.msg .content pre,.msg .content pre code{overflow-x:auto!important;white-space:pre!important' in css


def test_idle_timeout_error_is_not_mislabeled_as_total_300_seconds():
    from app.error_utils import provider_error
    err=IdleStreamTimeout(60,73.4)
    text=provider_error(err,'Główny model','test-model',300)
    assert 'timeout ciszy po 60 s' in text and 'łącznie 73 s' in text
    assert 'timeout po 300 s' not in text
    total=TotalLLMTimeout(300,300.2)
    text=provider_error(total,'Główny model','test-model',300)
    assert 'przekroczony łączny Timeout LLM (300 s' in text


def test_raw_reasoning_and_tool_call_chunks_reset_idle_timer():
    async def run():
        activity=asyncio.Event();last=[asyncio.get_running_loop().time()];loop=asyncio.get_running_loop()
        class FakeStream:
            def __init__(self):self.i=0
            def __aiter__(self):return self
            async def __anext__(self):
                if self.i>=4:raise StopAsyncIteration
                await asyncio.sleep(.06);self.i+=1
                return {'reasoning_content':'thinking'} if self.i%2 else {'tool_calls':[{'index':0}]}
        proxy=_ActivityStream(FakeStream(),activity,last,loop)
        async def consume():
            async for _chunk in proxy:pass
            return 'ok'
        task=asyncio.create_task(consume())
        return await await_stream_with_timeouts(task,activity,last,total_timeout=.8,idle_timeout=.1)
    assert asyncio.run(run())=='ok'


def test_vision_parser_extracts_complete_legacy_and_wrapped_multiline_blocks():
    import subprocess, textwrap
    ui=Path('app/ui.html').read_text()
    start=ui.index('function splitVisionUserContent(raw)')
    end=ui.index('\nfunction isInternalSystemUserMessage',start)
    helper=ui[start:end]
    script=helper+textwrap.dedent(r'''
      const a=splitVisionUserContent('Sprawdź proszę zdjęcie.\n📸 test.jpg Analiza test.jpg:\nPełny opis sceny:\nOCR: poufny tekst\nOdpowiedź na pytanie: wynik');
      if(a.display!=='Sprawdź proszę zdjęcie.' || !a.vision.includes('Pełny opis sceny:') || !a.vision.includes('Odpowiedź na pytanie: wynik'))process.exit(2);
      const b=splitVisionUserContent('Pytanie użytkownika\n[Obraz: test.jpg | lokalny plik /home/private/test.jpg]\n[Analiza obrazów przez Vision: test.jpg]\nOpis\nOCR: wynik');
      if(b.display.includes('/home/private') || b.display.includes('Analiza obrazów') || !b.vision.includes('OCR: wynik'))process.exit(3);
      const c=splitVisionUserContent('Wiadomość bez zdjęcia');if(c.display!=='Wiadomość bez zdjęcia'||c.vision)process.exit(4);
    ''')
    result=subprocess.run(['node','-e',script],capture_output=True,text=True)
    assert result.returncode==0,result.stderr


def test_raw_stream_instrumentation_wraps_sdk_chunks_and_restores_client():
    from types import SimpleNamespace
    from app.nemo_session import _instrument_raw_stream
    async def run():
        async def original_create(**kwargs):
            class Stream:
                def __aiter__(self):return self
                async def __anext__(self):raise StopAsyncIteration
            return Stream()
        api=SimpleNamespace(create=original_create)
        llm=SimpleNamespace(client=SimpleNamespace(chat=SimpleNamespace(completions=api)))
        event=asyncio.Event();last=[asyncio.get_running_loop().time()]
        completions,original=_instrument_raw_stream(llm,event,last,asyncio.get_running_loop())
        assert completions is api and api.create is not original
        stream=await api.create(stream=True)
        assert isinstance(stream,_ActivityStream)
        async for _ in stream:pass
        api.create=original
        assert api.create is original
    asyncio.run(run())


def test_total_timeout_and_external_http_timeout_have_distinct_messages():
    from app.error_utils import provider_error
    async def run():
        activity=asyncio.Event();last=[asyncio.get_running_loop().time()]
        task=asyncio.create_task(asyncio.sleep(2))
        with pytest.raises(TotalLLMTimeout):
            await await_stream_with_timeouts(task,activity,last,total_timeout=.05,idle_timeout=1.0)
    asyncio.run(run())
    class ReadTimeout(Exception):pass
    external=ReadTimeout('read timed out');external.nemo_elapsed_s=91
    text=provider_error(external,'Główny model','test-model',300)
    assert 'timeout połączenia / serwera po 91 s' in text
    assert 'timeout po 300 s' not in text
