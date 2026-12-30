"""Feature-pack audit: testuje wszystkie 8 ulepszeń + zero regresji.
Uruchamiać w .venv. Zapisuje wynik do data/feature_pack_audit.txt.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RESULTS: list[str] = []
PASS = 0
FAIL = 0


def ok(msg: str) -> None:
    global PASS
    PASS += 1
    RESULTS.append(f"PASS: {msg}")


def bad(msg: str) -> None:
    global FAIL
    FAIL += 1
    RESULTS.append(f"FAIL: {msg}")


def section(title: str) -> None:
    RESULTS.append("")
    RESULTS.append("=" * 70)
    RESULTS.append(title)
    RESULTS.append("=" * 70)


# ============================================================
# 1. REGRESJA: moduły i endpointy (bez sieci, gdzie się da)
# ============================================================
def test_py_compile() -> None:
    section("1. REGRESJA — py_compile")
    files = [
        "app/server.py", "app/nemo_session.py", "app/reasoning_config.py",
        "app/fallback.py", "app/context_compress.py", "app/approvals.py",
        "app/skills.py", "app/plan.py",
        "app/session_persist.py", "app/settings_store.py",
    ]
    for f in files:
        p = ROOT / f
        r = subprocess.run(
            [sys.executable, "-m", "py_compile", str(p)],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            ok(f"py_compile {f}")
        else:
            bad(f"py_compile {f}: {r.stderr.strip()}")


def test_node_check() -> None:
    section("1. REGRESJA — node --check")
    js = ROOT / "app" / "static" / "nemo_addons.js"
    r = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
    if r.returncode == 0:
        ok("node --check nemo_addons.js")
    else:
        bad(f"node --check nemo_addons.js: {r.stderr.strip()}")


def test_ui_no_duplicate_ids() -> None:
    section("1. REGRESJA — UI: zero duplikatów id")
    html = (ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    ids = re.findall(r'id="([^"]+)"', html)
    dups = [i for i in set(ids) if ids.count(i) > 1]
    if not dups:
        ok(f"zero duplikatów id ({len(ids)} id)")
    else:
        bad(f"duplikaty id: {dups}")


def test_api_routes_match_ui() -> None:
    section("1. REGRESJA — trasy API vs wywołania fetch w UI")
    html = (ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    raw = re.findall(r'["\'](/api/[^"\']+)["\']', html)
    ui_calls = set()
    for c in raw:
        path = c.split("?", 1)[0]  # odrzuć query string
        if path in ("/api/session/",) or path.count("//") > 0:
            continue
        ui_calls.add(path)
    server = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
    defs = set(re.findall(r'@app\.(?:get|post|put|delete|patch|websocket)\(["\'](/api/[^"\']+)["\']', server))
    # normalizuj parametry ścieżki {session_id} -> {x}
    norm = lambda s: re.sub(r"\{[^}]+\}", "{}", s)
    norm_defs = {norm(d) for d in defs}
    missing = [c for c in sorted(ui_calls) if norm(c) not in norm_defs and not (c.endswith("/") and any(d.startswith(c) for d in defs))]
    if not missing:
        ok(f"wszystkie {len(ui_calls)} wywołania /api z UI mają trasę w server.py")
    else:
        bad(f"brak trasy w server.py dla: {missing}")


# ============================================================
# 2. REASONING CONFIG (jednostkowe, 4 modele)
# ============================================================
def test_reasoning_config() -> None:
    section("2. REASONING CONFIG — 4 modele")
    from app.reasoning_config import resolve_thinking, capabilities, normalize_level
    # OpenAI reasoning -> reasoning_effort, nie thinking
    r = resolve_thinking("high", "gpt-5", "openai", 4096)
    if r == {"reasoning_effort": "high"}:
        ok("gpt-5 high -> reasoning_effort=high")
    else:
        bad(f"gpt-5 high -> {r}")
    r = resolve_thinking("auto", "gpt-5", "openai", 4096)
    if r == {}:
        ok("gpt-5 auto -> {} (brak parametru)")
    else:
        bad(f"gpt-5 auto -> {r}")
    # Anthropic -> thinking.budget
    r = resolve_thinking("medium", "claude-3-5-sonnet", "anthropic", 8192)
    if r.get("thinking", {}).get("type") == "budget" and r["thinking"]["budget_tokens"] > 0:
        ok("claude medium -> thinking.budget")
    else:
        bad(f"claude medium -> {r}")
    # generic bez reasoning -> {}
    r = resolve_thinking("high", "llama-3.1-8b-instruct", "generic", 4096)
    if r == {}:
        ok("llama-3.1 high -> {} (brak wsparcia)")
    else:
        bad(f"llama-3.1 high -> {r}")
    # normalize_level aliasy
    if normalize_level("wyłączony") == "off" and normalize_level("domyślny") == "auto":
        ok("normalize_level aliasy PL")
    else:
        bad("normalize_level aliasy PL")
    # capabilities: gpt-5 xhigh
    c = capabilities("openai", "gpt-5")
    if c["supports"] and "max" in c["levels"]:
        ok("capabilities gpt-5 supports + max")
    else:
        bad(f"capabilities gpt-5 -> {c}")
    # capabilities: brak wsparcia
    c = capabilities("generic", "llama-3.1-8b-instruct")
    if c["supports"] is False:
        ok("capabilities generic supports=False")
    else:
        bad(f"capabilities generic -> {c}")


# ============================================================
# 3. APPROVALS (Human-in-the-Loop)
# ============================================================
def test_approvals() -> None:
    section("3. HUMAN-IN-THE-LOOP — approvals")
    from app.approvals import ApprovalManager, is_risky_shell, is_risky_browser_text, risk_description
    m = ApprovalManager(timeout=0.2)

    async def run_flow() -> None:
        nonlocal res, res2, n
        # wykrywanie ryzyka (synchroniczne)
        if is_risky_shell("rm -rf /tmp/x") and is_risky_shell("del /f /q C:\\x"):
            ok("is_risky_shell rm/del")
        else:
            bad("is_risky_shell")
        if is_risky_browser_text("Kup teraz") and is_risky_browser_text("Usuń konto"):
            ok("is_risky_browser_text PL")
        else:
            bad("is_risky_browser_text PL")
        if is_risky_browser_text("buy now") and is_risky_browser_text("remove account"):
            ok("is_risky_browser_text EN")
        else:
            bad("is_risky_browser_text EN")
        # allow/deny przepływa (begin wymaga running loop)
        aid = m.begin("shell", "rm -rf /tmp/x", "usuwanie plików")
        res = await m.wait(aid, timeout=0.05)
        # respond allow
        aid2 = m.begin("shell", "echo x", "bezpieczna")
        await m.respond(aid2, "allow")
        res2 = await m.wait(aid2, timeout=5)
        # deny_all (Stop)
        aid3 = m.begin("shell", "rm x", "usuwanie")
        n = await m.deny_all("stopped")

    res = None
    res2 = None
    n = -1
    asyncio.run(run_flow())
    if res is not None and res["decision"] == "deny":
        ok("approval timeout -> deny (brak deadlocka)")
    else:
        bad(f"approval timeout -> {res}")
    if res2 is not None and res2["decision"] == "allow":
        ok("approval respond allow")
    else:
        bad(f"approval respond allow -> {res2}")
    if n == 1:
        ok("deny_all Stop -> 1 odrzucona")
    else:
        bad(f"deny_all -> {n}")
    # risk_description niepusta
    if risk_description("shell", "rm -rf /"):
        ok("risk_description zwraca opis")
    else:
        bad("risk_description puste")


# ============================================================
# 4. PLAN (checklista)
# ============================================================
def test_plan() -> None:
    section("4. CHECKLISTA PLANU")
    from app.plan import normalize_plan, PlanUpdateTool
    steps = [{"id": "s1", "text": "Krok 1", "status": "pending"}, {"id": "s2", "text": "Krok 2", "status": "done"}]
    norm = normalize_plan(steps)
    if len(norm) == 2 and norm[1]["status"] == "done":
        ok("normalize_plan poprawne")
    else:
        bad(f"normalize_plan -> {norm}")
    # nieprawidłowy status -> pending
    norm = normalize_plan([{"id": "s1", "text": "x", "status": "cos" }])
    if norm[0]["status"] == "pending":
        ok("normalize_plan naprawia zły status")
    else:
        bad(f"normalize_plan zły status -> {norm}")
    # PlanUpdateTool wywołuje callback
    calls = []
    tool = PlanUpdateTool(on_update=lambda title, steps: calls.append((title, len(steps))))
    asyncio.run(tool.execute(title="Plan X", steps=[{"id": "a", "text": "t", "status": "pending"}]))
    if calls and calls[0][0] == "Plan X" and calls[0][1] == 1:
        ok("PlanUpdateTool wywołuje on_update")
    else:
        bad(f"PlanUpdateTool -> {calls}")


# ============================================================
# 5. SYSTEM PROMPT PIPELINE
def test_instruction_pipeline() -> None:
    section("5. SYSTEM PROMPT")
    from app.nemo_session import NemoSession
    audit_root = Path(tempfile.mkdtemp(prefix="nemo-instruction-audit-"))
    cfg = {"llm": {"provider": "openai", "model": "gpt-4o-mini"},
           "custom_system_prompt": "AUDIT GLOBAL PROMPT", "system_prompt_enabled": True,
           "reinject_every": 4, "active_preset_instruction": "MUST BE IGNORED"}
    session = NemoSession(audit_root, cfg, "instruction-audit", "workspace", load_existing=False)
    if "AUDIT GLOBAL PROMPT" in session.messages[1].content and "MUST BE IGNORED" not in session.messages[1].content:
        ok("globalny System Prompt trafia do kontekstu; legacy preset ignorowany")
    else:
        bad("nieprawidłowa zawartość dynamicznego kontekstu")
    if session.reinject_every == 4 and session.system_prompt_enabled:
        ok("ustawienia System Prompt zachowane")
    else:
        bad("ustawienia System Prompt nie zostały załadowane")
    session.user_msg_count = 4
    if session._should_reinject():
        ok("przypominanie działa zgodnie z reinject_every")
    else:
        bad("przypominanie nie uruchomiło się na granicy interwału")
    session.user_msg_count = 3
    if not session._should_reinject():
        ok("przypominanie nie uruchamia się przed interwałem")
    else:
        bad("przypominanie uruchomiło się przed interwałem")
    session.update_settings({**cfg, "system_prompt_enabled": False}, touch=False)
    if "AUDIT GLOBAL PROMPT" not in "\n".join(m.content for m in session.messages) and not session._should_reinject():
        ok("wyłączenie System Prompt usuwa instrukcję i przypominanie")
    else:
        bad("wyłączenie System Prompt nie zadziałało")
    from app.server import create_app
    audit_app = create_app()
    if not any("preset" in route.path.lower() for route in audit_app.routes):
        ok("endpointy presetów usunięte z API")
    else:
        bad("pozostały endpointy presetów")
    if not (ROOT / "app" / "presets.py").exists():
        ok("moduł presetów usunięty")
    else:
        bad("moduł presetów nadal istnieje")
    shutil.rmtree(audit_root, ignore_errors=True)


# 6. SKILLS CRUD + /komenda
# ============================================================
def test_skills() -> None:
    section("6. SKILLE CRUD + /komenda")
    from app.skills import list_skills, save_skill, delete_skill, get_skill, parse_skill_command
    audit_root = Path(tempfile.mkdtemp(prefix="nemo-skills-audit-"))
    skills = list_skills(audit_root)
    names = [s["name"] for s in skills]
    if {"research", "audyt", "streszczenie"}.issubset(set(names)):
        ok("3 szablony skilli utworzone")
    else:
        bad(f"skille startowe: {names}")
    # parse_skill_command
    cmd, rest = parse_skill_command("/research coś tam")
    if cmd == "research" and rest == "coś tam":
        ok("parse_skill_command /research")
    else:
        bad(f"parse_skill_command -> {cmd}, {rest}")
    if parse_skill_command("zwykła wiadomość") == (None, "zwykła wiadomość"):
        ok("parse_skill_command nie-/tekst")
    else:
        bad("parse_skill_command nie-/tekst")
    # CRUD testowego skilla
    sv = save_skill(audit_root, "test_skill_audit", "# /test_skill\n\ntest treść")
    if sv["name"] == "test_skill_audit":
        ok("save skill testowy")
    else:
        bad(f"save skill -> {sv}")
    g = get_skill(audit_root, "test_skill_audit")
    if g and "test treść" in g["content"]:
        ok("get skill testowy")
    else:
        bad("get skill testowy")
    if delete_skill(audit_root, "test_skill_audit"):
        ok("delete skill testowy")
    else:
        bad("delete skill testowy")
    shutil.rmtree(audit_root, ignore_errors=True)


# ============================================================
# 7. KONTEKST / KOMPRESJA (endpointy shape)
# ============================================================
def test_context_compress_shape() -> None:
    section("7. KONTEKST / KOMPRESJA — shape endpointów")
    from app.context_compress import estimate_tokens, estimate_messages_tokens, should_compress, compress_history
    if estimate_tokens("abcd") == 1:
        ok("estimate_tokens ~4 znaki/token")
    else:
        bad(f"estimate_tokens -> {estimate_tokens('abcd')}")
    class M:
        def __init__(self, c): self.content = c
        role = type("R", (), {"value": "user"})()
    msgs = [M("x" * 1000), M("y" * 1000)]
    if estimate_messages_tokens(msgs) > 0:
        ok("estimate_messages_tokens > 0")
    else:
        bad("estimate_messages_tokens 0")
    if should_compress([M("z" * 200) for _ in range(50)], max_messages=10, token_budget=100):
        ok("should_compress wykrywa dépasse")
    else:
        bad("should_compress")


# ============================================================
# MAIN
# ============================================================
def main() -> None:
    test_py_compile()
    test_node_check()
    test_ui_no_duplicate_ids()
    test_api_routes_match_ui()
    test_reasoning_config()
    test_approvals()
    test_plan()
    test_instruction_pipeline()
    test_skills()
    test_context_compress_shape()
    RESULTS.append("")
    RESULTS.append("=" * 70)
    RESULTS.append(f"WYNIK: PASS={PASS} FAIL={FAIL} RAZEM={PASS + FAIL}")
    RESULTS.append("=" * 70)
    out = "\n".join(RESULTS) + "\n"
    Path("/tmp/anonymous_agent_feature_pack_audit.txt").write_text(out, encoding="utf-8")
    print(out)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
