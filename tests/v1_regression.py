from pathlib import Path
import asyncio
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.context_compress import should_compress
from app.fallback import is_retryable_error, ask_with_fallback_chain

def test_context_threshold_contract():
    from types import SimpleNamespace
    many=[SimpleNamespace(content='x'*1000,tool_calls=None) for _ in range(50)]
    assert should_compress(many,40,100)
    assert not should_compress(many,40,10_000_000)

def test_retry_classification():
    assert not is_retryable_error(Exception("401 Unauthorized: invalid API key"))
    assert not is_retryable_error(Exception("404 model not found"))
    assert not is_retryable_error(Exception("400 invalid parameter"))
    assert not is_retryable_error(Exception("403 billing quota"))
    assert is_retryable_error(Exception("429 rate limit"))
    assert is_retryable_error(Exception("HTTP 503 service unavailable"))
    assert is_retryable_error(TimeoutError("timed out"))

async def test_fallback_on_permanent_error():
    async def primary(*args,**kwargs): raise Exception("401 Unauthorized")
    async def backup(*args,**kwargs): return "backup result"
    result=await ask_with_fallback_chain(primary,[backup],["backup"])
    assert result=="backup result"

def test_takeover_and_ux_wiring():
    session=(ROOT/"app/nemo_session.py").read_text()
    server=(ROOT/"app/server.py").read_text()
    ui=(ROOT/"app/ui.html").read_text()
    css=(ROOT/"app/static/nemo_addons.css").read_text()
    assert "pause_event=pause_event,resume_event=resume_event" in server
    assert '/api/chat/takeover' in server and '/api/chat/resume' in server
    assert "paused_for_user" in session and "resumed_after_user" in session
    assert "async def _retry_wait" in session and "Za {remaining}s" in session
    assert "browserPreviewBtn" in ui and "setPreviewOpen" in ui
    assert "takeoverBtn" in ui and "takeoverInlineBtn" in ui and "resumeControlBtn" in ui
    assert "liveActivityHistory" in ui
    assert "#browserPreviewBtn{display:inline-flex!important" in css
    assert "main.preview-open" in css

if __name__=="__main__":
    test_context_threshold_contract();test_retry_classification();asyncio.run(test_fallback_on_permanent_error());test_takeover_and_ux_wiring()
    print("V1 REGRESSION: PASS=4 FAIL=0")
