from __future__ import annotations
import asyncio
import sys
import tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from nanomuse.schema import Message
from app.context_compress import should_compress, compress_history, messages_to_archive, estimate_messages_tokens

ROOT=Path(__file__).resolve().parents[1]

class MockResponse:
    def __init__(self, text): self.text=text
    def to_message(self): return Message.assistant(self.text)
class MockLLM:
    def __init__(self): self.calls=[]; self.seen_chars=0
    async def ask(self, messages, **kwargs):
        text=messages[0].content
        self.calls.append(text); self.seen_chars+=len(text)
        return MockResponse(f"Summary chunk {len(self.calls)}; chars={len(text)}")

def test_compaction_trigger():
    messages=[Message.user("x"*7200) for _ in range(100)]
    assert should_compress(messages,40,150000)
    assert not should_compress(messages,40,2000000)

def test_bounded_history_compression():
    messages=[Message.system("base system")]
    messages += [Message.user(f"Message {i}: "+("data "*12000)) for i in range(30)]
    assert estimate_messages_tokens(messages)>150000
    llm=MockLLM()
    compressed=asyncio.run(compress_history(llm,messages,keep_last=12))
    # Current compressor intentionally caps each archived message excerpt at 5k chars
    # and makes one bounded semantic-summary request; this test guards that contract.
    assert len(llm.calls)==1, f"expected one bounded summary request, got {len(llm.calls)}"
    assert 100000 < llm.seen_chars < 130000, "summary input is no longer bounded as expected"
    assert len(compressed)<len(messages)
    assert any("Summary chunk" in (m.content or "") for m in compressed)
    archived=messages_to_archive(messages,12)
    assert len(archived)>=len(messages)-14

def test_source_regressions():
    session=(ROOT/"app/nemo_session.py").read_text()
    server=(ROOT/"app/server.py").read_text()
    browser=(ROOT/"app/tools/browser_cdp.py").read_text()
    ui=(ROOT/"app/ui.html").read_text()
    launcher=(ROOT/"Start_Nemo_Windows.bat").read_text()
    main=(ROOT/"app/main.py").read_text()
    assert "await _compact_context()" in session
    assert "if rebuild_llm or True" not in session
    assert "task.cancel()" not in server[server.index("async def gen()"):server.index("return StreamingResponse(gen()")]
    assert "task.cancel()" in server[server.index("@app.post(\"/api/chat/stop\")"):]
    assert "if (m.idx !== undefined && m.idx !== null) ? m.idx : i" not in ui
    assert "ANONYMOUS_AGENT_HOST=0.0.0.0" not in launcher
    assert 'bind_host = "0.0.0.0" if net.get("lan_enabled"' in main
    assert 'ANONYMOUS_AGENT_HOST' not in main
    settings_defaults=(ROOT/"app/settings_store.py").read_text()
    assert '"lan_enabled": False' in settings_defaults
    assert 'preferred_browser' in main
    assert 'id="browserChoice"' in ui and 'id="agentBrowserEngine"' in ui and 'Firefox (WebDriver BiDi)' in ui
    assert 'HTTP wyłącznie na loopback' in ui and 'LAN używa HTTPS' in ui
    wait_chunk=browser[browser.index("class BrowserWait"):browser.index("class BrowserWaitForText")]
    assert "return ToolResult(output=f" in wait_chunk and "elapsed = await mgr.with_page(tab_index, _smart_wait)" in wait_chunk
    assert "time.time() - start_time" not in wait_chunk.split("await mgr.with_page(tab_index, _smart_wait)")[1]
    sel=browser[browser.index("class BrowserSelect"):]
    assert "_unwrap_semantic_frame(selector,frame_id)" not in sel
    assert "_unwrap_semantic_frame(selector,None)" in sel

def test_tls_bootstrap():
    from app import main as app_main
    with tempfile.TemporaryDirectory(prefix="nemo_tls_test_") as td:
        previous_root=app_main.ROOT
        app_main.ROOT=Path(td)
        try:
            cert,key=app_main._ensure_tls_certificate()
            assert Path(cert).exists() and Path(key).exists()
        finally:
            app_main.ROOT=previous_root

def main():
    test_compaction_trigger()
    test_bounded_history_compression()
    test_source_regressions()
    test_tls_bootstrap()
    print("REPAIR REGRESSION: PASS=4 FAIL=0")

if __name__ == "__main__":
    main()
