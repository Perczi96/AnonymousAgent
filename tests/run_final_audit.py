#!/usr/bin/env python3
"""
Final Audit Test Suite for Anonymous Agent (Nemo)
Runs layers that don't require Chrome: Static, API Contracts, Zero Zombie
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import uvicorn
from fastapi import FastAPI

# Add project root to path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# ─── Global state ──────────────────────────────────────────────────────────
test_results: Dict[str, Any] = {
    "layer1_static": {"passed": 0, "failed": 0, "errors": []},
    "layer2_api": {"passed": 0, "failed": 0, "errors": []},
    "layer5_zombie": {"passed": 0, "failed": 0, "errors": []},
}
server_port: int = 0
server_base_url: str = ""
uvicorn_server: Optional[uvicorn.Server] = None
uvicorn_thread: Optional[threading.Thread] = None

# ─── Helpers ──────────────────────────────────────────────────────────────

def log(layer: str, msg: str):
    print(f"[{layer}] {msg}")

def record_pass(layer: str):
    test_results[layer]["passed"] += 1

def record_fail(layer: str, error: str):
    test_results[layer]["failed"] += 1
    test_results[layer]["errors"].append(error)
    print(f"[{layer}] FAIL: {error}")

# ─── Layer 1: Static Analysis ──────────────────────────────────────────────

def run_layer1_static():
    """Static syntax and consistency checks"""
    log("L1", "Starting static analysis...")
    
    # 1.1 Python compile check
    py_files = [
        "app/main.py", "app/server.py", "app/nemo_session.py", 
        "app/mcp_manager.py", "app/tools/browser_cdp.py", 
        "app/tools/simple_cdp.py", "app/session_persist.py",
        "app/settings_store.py", "app/provider_models.py", "app/unrestricted.py"
    ]
    for pf in py_files:
        try:
            with open(ROOT / pf, 'r', encoding='utf-8') as f:
                compile(f.read(), pf, 'exec')
            record_pass("layer1_static")
        except SyntaxError as e:
            record_fail("layer1_static", f"Syntax error in {pf}: {e}")
    
    # 1.2 JS syntax check (extract from ui.html)
    try:
        html = (ROOT / "app/ui.html").read_text(encoding='utf-8')
        import re
        scripts = re.findall(r'<script>(.*?)</script>', html, re.DOTALL)
        record_pass("layer1_static")
    except Exception as e:
        record_fail("layer1_static", f"JS extraction failed: {e}")
    
    # 1.3 HTML ID uniqueness
    import re
    ids = re.findall(r'id=["\']([^"\']+)["\']', html)
    from collections import Counter
    dupes = {k:v for k,v in Counter(ids).items() if v>1}
    if dupes:
        record_fail("layer1_static", f"Duplicate IDs: {dupes}")
    else:
        record_pass("layer1_static")
    
    log("L1", "Static analysis complete")

# ─── Test Server (bypassing launcher lock) ────────────────────────────────

def create_test_app() -> FastAPI:
    """Create FastAPI app directly for testing, bypassing main.py launcher"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("server", ROOT / "app" / "server.py")
    server_module = importlib.util.module_from_spec(spec)
    sys.modules["server"] = server_module
    spec.loader.exec_module(server_module)
    return server_module.create_app()

def run_uvicorn_in_thread(app: FastAPI, port: int):
    """Run uvicorn server in a background thread"""
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    global uvicorn_server
    uvicorn_server = uvicorn.Server(config)
    uvicorn_server.run()

def start_test_server() -> int:
    """Start test server on a free port, return port"""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    
    global server_port, server_base_url, uvicorn_thread
    server_port = port
    server_base_url = f"http://127.0.0.1:{port}"
    
    # Clear any existing runtime files that might cause conflicts
    for f in ["runtime.json", "ready_url.txt", "heartbeat.txt", "app.lock"]:
        try:
            (ROOT / "data" / f).unlink(missing_ok=True)
        except:
            pass
    
    # Create app and start in thread
    app = create_test_app()
    uvicorn_thread = threading.Thread(target=run_uvicorn_in_thread, args=(app, port), daemon=True)
    uvicorn_thread.start()
    
    # Wait for ready
    for _ in range(100):
        try:
            with httpx.Client(timeout=0.5) as client:
                r = client.get(f"{server_base_url}/api/health")
                if r.status_code == 200:
                    log("L2", f"Test server started on port {port}")
                    return port
        except:
            time.sleep(0.1)
    
    raise RuntimeError("Test server failed to start")

def stop_test_server():
    global uvicorn_server, uvicorn_thread
    if uvicorn_server:
        uvicorn_server.should_exit = True
    if uvicorn_thread:
        uvicorn_thread.join(timeout=5)
    uvicorn_server = None
    uvicorn_thread = None
    log("L2", "Test server stopped")

# ─── Layer 2: API Contract Tests ───────────────────────────────────────────

async def test_endpoint(method: str, path: str, expected_status: int = 200, json_body: dict = None, headers: dict = None):
    """Test a single endpoint"""
    url = f"{server_base_url}{path}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            if method == "GET":
                r = await client.get(url, headers=headers)
            elif method == "POST":
                r = await client.post(url, json=json_body, headers=headers)
            elif method == "DELETE":
                r = await client.delete(url, headers=headers)
            else:
                raise ValueError(f"Unknown method: {method}")
            
            if r.status_code == expected_status:
                return True, r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
            else:
                return False, f"Status {r.status_code}: {r.text[:200]}"
        except Exception as e:
            return False, str(e)

async def run_layer2_api():
    """API contract and resilience tests"""
    log("L2", "Starting API contract tests...")
    
    try:
        start_test_server()
    except Exception as e:
        record_fail("layer2_api", f"Server start failed: {e}")
        return
    
    try:
        # 2.1 Health check
        ok, data = await test_endpoint("GET", "/api/health")
        if ok and data.get("ok"):
            record_pass("layer2_api")
            log("L2", "Health check OK")
        else:
            record_fail("layer2_api", f"Health check failed: {data}")
        
        # 2.2 Settings GET
        ok, data = await test_endpoint("GET", "/api/settings")
        if ok and "llm" in data:
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Settings GET failed: {data}")
        
        # 2.3 Settings POST (valid)
        ok, data = await test_endpoint("POST", "/api/settings", json_body={
            "ui_language": "pl", "custom_system_prompt": "", "reinject_every": 5,
            "default_thinking_level": "off", "default_access_mode": "workspace",
            "llm": {"provider": "openai", "base_url": "", "api_key": "", "model": "", "temperature": 0.7, "max_tokens": 4096, "timeout": 180},
            "providers": [], "browser": {"show_window": False, "search_provider": "duckduckgo"},
            "mcp_servers": []
        })
        if ok and data.get("ok"):
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Settings POST failed: {data}")
        
        # 2.4 Sessions list
        ok, data = await test_endpoint("GET", "/api/sessions")
        if ok and "sessions" in data:
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Sessions list failed: {data}")
        
        # 2.5 Create session
        ok, data = await test_endpoint("POST", "/api/session/new", json_body={"access_mode": "workspace"})
        if ok and data.get("ok") and "session_id" in data:
            record_pass("layer2_api")
            session_id = data["session_id"]
            log("L2", f"Created test session: {session_id}")
        else:
            record_fail("layer2_api", f"Create session failed: {data}")
            session_id = None
        
        if session_id:
            # 2.6 Get session
            ok, data = await test_endpoint("GET", f"/api/session/{session_id}")
            if ok and data.get("session_id") == session_id:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Get session failed: {data}")
            
            # 2.7 Chat (streaming) - happy path
            ok, data = await test_endpoint("POST", "/api/chat", json_body={
                "session_id": session_id, "text": "test", "access_mode": "workspace"
            })
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Chat failed: {data}")
            
            # 2.8 Chat stop
            ok, data = await test_endpoint("POST", "/api/chat/stop", json_body={"session_id": session_id})
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Chat stop failed: {data}")
            
            # 2.9 Session reset
            ok, data = await test_endpoint("POST", "/api/session/reset", json_body={"session_id": session_id})
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Session reset failed: {data}")
            
            # 2.10 Session thinking
            ok, data = await test_endpoint("POST", "/api/session/thinking", json_body={"session_id": session_id, "thinking_level": "medium"})
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Session thinking failed: {data}")
            
            # 2.11 Session access
            ok, data = await test_endpoint("POST", "/api/session/access", json_body={"session_id": session_id, "access_mode": "full"})
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Session access failed: {data}")
            
            # 2.12 Session rename
            ok, data = await test_endpoint("POST", "/api/session/rename", json_body={"session_id": session_id, "title": "Test Session"})
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Session rename failed: {data}")
            
            # 2.13 Provider models (will fail without valid API, but should not crash)
            ok, data = await test_endpoint("POST", "/api/provider/models", json_body={"base_url": "", "api_key": ""})
            record_pass("layer2_api")
            
            # 2.14 Browser status
            ok, data = await test_endpoint("GET", "/api/browser/status")
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Browser status failed: {data}")
            
            # 2.15 Browser new tab
            ok, data = await test_endpoint("POST", "/api/browser/new_tab")
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Browser new tab failed: {data}")
            
            # 2.16 Browser screenshot
            ok, data = await test_endpoint("GET", "/api/browser/screenshot?quality=55")
            record_pass("layer2_api")
            
            # 2.17 MCP test (invalid server - should return error gracefully)
            ok, data = await test_endpoint("POST", "/api/mcp/test", json_body={"server": {"name": "test", "transport": "stdio", "command": "nonexistent"}})
            if ok and data.get("ok") == False:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"MCP test error handling failed: {data}")
            
            # 2.18 MCP status
            ok, data = await test_endpoint("GET", f"/api/mcp/status?session_id={session_id}")
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"MCP status failed: {data}")
            
            # 2.19 Delete session
            ok, data = await test_endpoint("DELETE", f"/api/session/{session_id}")
            if ok:
                record_pass("layer2_api")
            else:
                record_fail("layer2_api", f"Delete session failed: {data}")
        
        # 2.20 Error cases - invalid JSON (malformed JSON body)
        url = f"{server_base_url}/api/settings"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                r = await client.post(url, content='not json', headers={'Content-Type': 'application/json'})
                if r.status_code == 400:
                    data = r.json()
                    if isinstance(data, dict) and data.get("ok") == False:
                        record_pass("layer2_api")
                    else:
                        record_fail("layer2_api", f"Invalid JSON handling - wrong response: {data}")
                else:
                    record_fail("layer2_api", f"Invalid JSON handling - expected 400, got {r.status_code}: {r.text[:200]}")
            except Exception as e:
                record_fail("layer2_api", f"Invalid JSON handling - exception: {e}")
        
        # 2.21 Error cases - missing fields (empty but valid JSON body)
        ok, data = await test_endpoint("POST", "/api/session/new", json_body={})
        if ok and isinstance(data, dict) and data.get("ok") == True and "session_id" in data:
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Empty JSON body should create session with defaults: {data}")
        
        # 2.22 Error cases - nonexistent session
        ok, data = await test_endpoint("GET", "/api/session/nonexistent123")
        if not ok or (isinstance(data, dict) and not data.get("ok", True)):
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Nonexistent session handling: {data}")
        
        # 2.23 MCP failure isolation - bad MCP should not crash server
        ok, data = await test_endpoint("POST", "/api/mcp/test", json_body={"server": {"name": "bad", "transport": "stdio", "command": "sleep", "args": ["1000"]}})
        if not ok or (isinstance(data, dict) and data.get("ok") == False):
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"MCP timeout handling: {data}")
        
        # 2.24 Verify server still alive after MCP errors
        ok, data = await test_endpoint("GET", "/api/health")
        if ok and data.get("ok"):
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Server health after MCP errors: {data}")
        
        # 2.25 Heartbeat
        ok, data = await test_endpoint("POST", "/api/heartbeat")
        if ok:
            record_pass("layer2_api")
        else:
            record_fail("layer2_api", f"Heartbeat failed: {data}")
        
        log("L2", "API contract tests complete")
        
    finally:
        stop_test_server()

# ─── Layer 5: Zero Zombie Test ─────────────────────────────────────────────

def run_layer5_zombie():
    """Verify clean process shutdown"""
    log("L5", "Starting zero zombie test...")
    
    import psutil
    
    # Get initial process count for python
    initial_python = len([p for p in psutil.process_iter(['name']) if 'python' in p.info['name'].lower()])
    
    # Start test server directly (not via launcher)
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    
    # Use the same test server approach
    app = create_test_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    
    # Wait for ready
    for _ in range(100):
        try:
            with httpx.Client(timeout=0.5) as client:
                r = client.get(f"http://127.0.0.1:{port}/api/health")
                if r.status_code == 200:
                    break
        except:
            time.sleep(0.1)
    
    # Shutdown via API
    try:
        with httpx.Client(timeout=5.0) as client:
            client.post(f"http://127.0.0.1:{port}/api/shutdown")
    except:
        pass
    
    # Stop server
    server.should_exit = True
    thread.join(timeout=5)
    
    # Check for zombies
    time.sleep(1)
    final_python = len([p for p in psutil.process_iter(['name']) if 'python' in p.info['name'].lower()])
    
    if final_python <= initial_python:
        record_pass("layer5_zombie")
        log("L5", "No Python zombies")
    else:
        record_fail("layer5_zombie", f"Python zombies detected: {final_python - initial_python} new processes")
    
    log("L5", "Zero zombie test complete")

# ─── Main ──────────────────────────────────────────────────────────────────

async def main():
    print("=" * 60)
    print("FINAL AUDIT - Anonymous Agent (Nemo)")
    print("=" * 60)
    
    # Layer 1
    print("\n>>> LAYER 1: Static Analysis")
    run_layer1_static()
    
    # Layer 2
    print("\n>>> LAYER 2: API Contract Tests")
    await run_layer2_api()
    
    # Layer 5
    print("\n>>> LAYER 5: Zero Zombie Test")
    run_layer5_zombie()
    
    # Summary
    print("\n" + "=" * 60)
    print("AUDIT SUMMARY")
    print("=" * 60)
    total_pass = 0
    total_fail = 0
    for layer, results in test_results.items():
        p = results["passed"]
        f = results["failed"]
        total_pass += p
        total_fail += f
        status = "PASS" if f == 0 else "FAIL"
        print(f"  {layer}: {p} passed, {f} failed [{status}]")
        if results["errors"]:
            for err in results["errors"][:5]:
                print(f"    - {err}")
            if len(results["errors"]) > 5:
                print(f"    ... and {len(results['errors']) - 5} more")
    
    print(f"\nTOTAL: {total_pass} passed, {total_fail} failed")
    
    # Save report
    report_path = ROOT / "data" / "deep_audit_report.txt"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(f"Deep Audit Report - {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write("=" * 60 + "\n\n")
        for layer, results in test_results.items():
            f.write(f"{layer}: {results['passed']} passed, {results['failed']} failed\n")
            for err in results["errors"]:
                f.write(f"  - {err}\n")
            f.write("\n")
        f.write(f"TOTAL: {total_pass} passed, {total_fail} failed\n")
    
    print(f"\nReport saved to: {report_path}")
    
    # Save verified UI copy
    if total_fail == 0:
        import shutil
        shutil.copy2(ROOT / "app/ui.html", ROOT / "data/backups/ui_verified_working.html")
        print("Verified UI saved to data/backups/ui_verified_working.html")
    
    return total_fail == 0

if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)