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
            await await_stream_with_timeouts(task, activity, last, total_timeout=2.0, idle_timeout=0.05, first_chunk_timeout=0.05)
        assert task.cancelling() > 0
    asyncio.run(run())


def test_production_uses_150_second_first_chunk_grace_240_second_idle_and_setting_total_timeout():
    src = Path('app/nemo_session.py').read_text()
    assert 'await_stream_with_timeouts(task, activity, last_activity, total_timeout, min(240.0, total_timeout), started=started, first_chunk_timeout=min(150.0, total_timeout), on_wait=on_stream_wait)' in src
    assert 'first_chunk_timeout: float | None = None' in src
    assert 'idle_timeout: float = 120.0' in src
    assert 'asyncio.wait(\n                {task, activity_waiter}' in src
    assert 'if task.done():\n            break' in src
    assert 'return _ActivityStream(stream, activity, last_activity, loop, on_tool_activity=on_tool_activity)' in src
    assert '_instrument_raw_stream(llm_obj, activity, last_activity, loop, on_tool_activity=on_tool_stream_activity, on_raw_tool_activity=on_raw_tool_stream_activity)' in src
    assert 'response.stream = _ActivityByteStream(response.stream, activity, last_activity, loop, on_tool_activity=on_raw_tool_activity)' in src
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
    assert "quick.addEventListener('change',async()=>{await changeThinking(quick.value);});" in ui
    assert "original.addEventListener('change',()=>{quick.value=original.value;});" in ui
    assert "fetch('/api/thinking'" in ui
    assert "if(!r.ok||!d.ok)throw new Error" in ui
    assert "toast('Nie udało się zapisać poziomu myślenia:" in ui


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
    assert "appendInternalTraceNote" in ui
    assert "if(internal){appendInternalTraceNote(raw);return null;}" in ui
    assert "NEMO INTERNAL SELF-HEALING" in ui or "SELF-HEALING" in ui
    assert "system-note-fold" not in ui
    assert 'Auto-korekta narzędzia (rozwiń)' not in ui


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
    err=IdleStreamTimeout(120,133.4)
    text=provider_error(err,'Główny model','test-model',300)
    assert 'timeout ciszy po 120 s' in text and 'łącznie 133 s' in text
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


def test_sdk_and_httpx_stream_instrumentation_wraps_parsed_and_raw_sse_chunks():
    from types import SimpleNamespace
    from app.nemo_session import _instrument_raw_stream, _ActivityStream, _ActivityByteStream
    async def run():
        async def original_create(**kwargs):
            if not kwargs.get("stream"):
                return kwargs
            class Stream:
                def __init__(self): self.sent=False
                def __aiter__(self): return self
                async def __anext__(self):
                    if self.sent: raise StopAsyncIteration
                    self.sent=True
                    delta=SimpleNamespace(content=None,reasoning_content=None,tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments='{"x":1}'))])
                    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])
            return Stream()
        api=SimpleNamespace(create=original_create)
        create_before=api.create
        class RawStream:
            def __init__(self): self.sent=False
            def __aiter__(self): return self
            async def __anext__(self):
                if self.sent: raise StopAsyncIteration
                self.sent=True
                return b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{}"}}]}}]}\n\n'
        response=SimpleNamespace(headers={"content-type":"text/event-stream"},is_stream_consumed=False,stream=RawStream())
        async def original_send(*args, **kwargs):
            return response
        http=SimpleNamespace(send=original_send)
        llm=SimpleNamespace(client=SimpleNamespace(chat=SimpleNamespace(completions=api),_client=http))
        event=asyncio.Event();last=[asyncio.get_running_loop().time()]
        raw_progress=[]
        completions,original,http_client,send_original=_instrument_raw_stream(llm,event,last,asyncio.get_running_loop(),on_raw_tool_activity=lambda: raw_progress.append(True))
        assert completions is api and api.create is not original
        assert http_client is http and send_original is original_send and http.send is not original_send
        wrapped_response=await http.send(object())
        assert wrapped_response is response and isinstance(response.stream,_ActivityByteStream)
        raw_chunks=[chunk async for chunk in response.stream]
        await asyncio.sleep(0)
        assert raw_chunks and event.is_set() and raw_progress == [True]
        stream=await api.create(stream=True)
        assert isinstance(stream,_ActivityStream)
        async for _chunk in stream: pass
        await asyncio.sleep(0)
        assert event.is_set() and last[0] > 0
        api.create=original
        http.send=send_original
        assert api.create is create_before and http.send is original_send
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


def test_chat_loop_uses_two_push_auto_continue_guard_and_persists_response_metadata():
    src = Path("app/nemo_session.py").read_text(encoding="utf-8")
    assert "tools_used_in_run = False" in src
    assert "auto_continue_count = 0" in src
    assert "should_auto_continue_after_tool_work(" in src
    assert "self.messages.append(Message.system(auto_continue_instruction(self.lang)))" in src
    assert "auto_continue_count < 2" in src
    assert 'finish_reason in {"length", "max_tokens"}' in src
    assert 'assistant.meta["nemo_response"]' in src
    assert "response_usage_counts(resp)" in src
