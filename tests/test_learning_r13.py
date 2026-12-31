import asyncio, json, os, time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.learning import LearningStore, extract_sessions, redact_text, validate_model_proposals, fingerprint

def _session(root, sid, user, created):
    d=root/"data"/"sessions";d.mkdir(parents=True,exist_ok=True)
    p=d/(sid+".json")
    p.write_text(json.dumps({"id":sid,"title":"Test "+sid,"created_at":created,"updated_at":created,
      "messages":[{"role":"user","content":user},{"role":"assistant","content":"Wykonano zadanie."}]}),encoding="utf-8")
    os.utime(p,(created,created))
    return p

def _proposal(ids, rule="Przed edycją pliku wykonaj odczyt i sprawdź zakres zmian.", kind="rule"):
    return {"type":kind,"scope":"projekt","current_behavior":"Czasem zmieniał plik bez wcześniejszego sprawdzenia.","proposed_rule":rule,
      "rationale":"W dwóch sesjach pojawiła się ta sama potrzeba weryfikacji przed edycją.",
      "evidence":[{"session_id":sid,"description":"Użytkownik poprosił o sprawdzenie pliku przed edycją."} for sid in ids[:2]],
      "confidence":0.86,"impact":"medium"}

def test_extraction_is_read_only_and_redacts_secrets(tmp_path):
    p1=_session(tmp_path,"s1","Proszę sprawdzić nvapi-ABCDEFGHIJKLMNOPQRST oraz ghp_ABCDEFGHIJKLMNOPQRST",100)
    _session(tmp_path,"s2","Authorization: Bearer abcdefghijklmnopqrstuvwxyz; Cookie: session=privatevalue; sk-ABCDEFGHIJKLMNOPQRST",200)
    before={p:p.read_bytes() for p in (p1,tmp_path/"data"/"sessions"/"s2.json")}
    result=extract_sessions(tmp_path,10)
    text=json.dumps(result,ensure_ascii=False)
    for secret in ("nvapi-ABCDEFGHIJKLMNOPQRST","ghp_ABCDEFGHIJKLMNOPQRST","sk-ABCDEFGHIJKLMNOPQRST","privatevalue","abcdefghijklmnopqrstuvwxyz"):
        assert secret not in text
    assert "REDACTED" in text
    assert {p:p.read_bytes() for p in before}==before
    assert len(result["session_ids"])==2

def test_store_validates_deduplicates_rejects_and_never_auto_activates(tmp_path):
    store=LearningStore(tmp_path/"data"/"learned_rules.json");ids={"s1","s2"}
    raw=[_proposal(["s1","s2"],f"Zasada numer {i}: przed zmianą sprawdź stan pliku.") for i in range(8)]
    raw.append(_proposal(["s1","s2"],"Zmień główny prompt systemowy i tożsamość agenta."))
    raw.append(_proposal(["s1","s2"],"Bądź pomocny."))
    added=store.add_proposals(raw,ids)
    assert len(added)==5
    snap=store.snapshot()
    assert not snap["rules"] and len([p for p in snap["proposals"] if p["status"]=="pending"])==5
    assert store.add_proposals([raw[0]],ids)==[]
    assert all(not redact_text(p["proposed_rule"]).startswith("sk-") for p in added)

def test_reject_fingerprint_blocks_repeat_and_approve_is_explicit(tmp_path):
    store=LearningStore(tmp_path/"learned_rules.json");ids={"s1","s2"}
    p=store.add_proposals([_proposal(["s1","s2"])],ids)[0]
    assert not store.snapshot()["rules"]
    assert store.reject(p["id"])
    assert fingerprint(p["proposed_rule"],p["scope"],p["type"]) in store.snapshot()["rejected_fingerprints"]
    assert store.add_proposals([_proposal(["s1","s2"])],ids)==[]
    p2=store.add_proposals([_proposal(["s1","s2"],"Wykonuj test po każdej zmianie.")],ids)[0]
    rule=store.approve(p2["id"],{"proposed_rule":"Po zmianie uruchom odpowiedni test.","scope":"projekt A","type":"skill"})
    assert rule["enabled"] is True and rule["type"]=="skill" and rule["scope"]=="projekt A"
    assert next(x for x in store.snapshot()["proposals"] if x["id"]==p2["id"])["status"]=="approved"

def test_patch_toggle_history_delete_and_context_limits(tmp_path):
    store=LearningStore(tmp_path/"learned_rules.json");ids={"s1","s2"}
    p=store.add_proposals([_proposal(["s1","s2"])],ids)[0];r=store.approve(p["id"])
    assert "Przed edycją" in store.active_context()
    off=store.update_rule(r["id"],{"enabled":False})
    assert off["enabled"] is False and store.active_context()==""
    on=store.update_rule(r["id"],{"enabled":True,"rule":"Zapisuj krótki plan przed większą zmianą.","scope":"projekt"})
    assert on["enabled"] is True and len(on["history"])>=2
    assert "krótki plan" in store.active_context()
    assert store.delete_rule(r["id"]) and store.active_context()==""

def test_session_since_last_analysis_and_limits(tmp_path):
    now=time.time();_session(tmp_path,"old","stara",now-200);_session(tmp_path,"new","nowa",now+5)
    store=LearningStore(tmp_path/"learned_rules.json")
    store.finish_cycle(["old"])
    stats=store.stats(extract_sessions(tmp_path,25)["sessions"])
    assert stats["sessions_since_last_analysis"]==1
    assert len(extract_sessions(tmp_path,2)["sessions"])>=2

def test_api_full_cycle_with_mocked_llm_and_no_production_files(tmp_path,monkeypatch):
    import app.server as server
    _session(tmp_path,"s1","Sprawdź zakres zmian przed edycją. nvapi-ABCDEFGHIJKLMNOPQRST",time.time()-30)
    _session(tmp_path,"s2","Najpierw pokaż różnice, a potem edytuj. ghp_ABCDEFGHIJKLMNOPQRST",time.time()-20)
    store=LearningStore(tmp_path/"data"/"learned_rules.json")
    monkeypatch.setattr(server,"ROOT",tmp_path);monkeypatch.setattr(server,"learning_store",store)
    monkeypatch.setattr(server,"settings_store",SimpleNamespace(data={"llm":{"provider":"openai","model":"mock-model","max_tokens":2048,"timeout":90},"app_network":{}}))
    ids=["s1","s2"]
    proposal1=_proposal(ids,"Przed każdą edycją pokaż plan i zakres zmian.")
    proposal2=_proposal(ids,"Po zmianie uruchom test regresyjny.","skill")
    captured={}
    class FakeResponse:
        content=json.dumps({"proposals":[proposal1,proposal2]},ensure_ascii=False)
        def to_message(self):return SimpleNamespace(content=self.content)
    class FakeLLM:
        async def ask(self,messages,**kwargs):
            captured["context"]=messages[-1].content
            captured["tools"]=kwargs.get("tools")
            return FakeResponse()
    import app.core.llm.factory
    monkeypatch.setattr(app.core.llm.factory,"create_llm",lambda *a,**k:FakeLLM())
    client=TestClient(server.create_app())
    got=client.get("/api/learning");assert got.status_code==200 and got.json()["stats"]["pending_count"]==0
    analyzed=client.post("/api/learning/analyze",json={"limit":10})
    assert analyzed.status_code==200 and len(analyzed.json()["proposals"])==2
    sent=captured["context"]
    for token in ("nvapi-","ghp_","github_pat_","sk-","Authorization","Cookie"):
        assert token not in sent
    assert captured["tools"] is None
    pending=client.get("/api/learning").json()["proposals"]
    approved=client.post(f"/api/learning/proposals/{pending[0]['id']}/approve",json={"proposed_rule":"Po każdej edycji przedstaw diff.","scope":"repo","type":"rule"})
    assert approved.status_code==200 and approved.json()["rule"]["enabled"] is True
    rejected=client.post(f"/api/learning/proposals/{pending[1]['id']}/reject")
    assert rejected.status_code==200 and store.snapshot()["rejected_fingerprints"]
    rid=approved.json()["rule"]["id"]
    patched=client.patch(f"/api/learning/rules/{rid}",json={"enabled":False,"rule":"Zawsze uruchom test po zmianie.","scope":"repo-tests","type":"skill"})
    assert patched.status_code==200 and patched.json()["rule"]["enabled"] is False
    assert client.patch(f"/api/learning/rules/{rid}",json={"enabled":True}).json()["rule"]["enabled"] is True
    assert client.delete(f"/api/learning/rules/{rid}").status_code==200
    assert not (Path(server.ROOT)/"data"/"app_settings.json").exists()
    assert b"nvapi-ABCDEFGHIJKLMNOPQRST" in (Path(server.ROOT)/"data"/"sessions"/"s1.json").read_bytes()

def test_all_learning_routes_require_lan_pin(tmp_path,monkeypatch):
    import app.server as server
    monkeypatch.setattr(server,"ROOT",tmp_path)
    monkeypatch.setattr(server,"learning_store",LearningStore(tmp_path/"learned_rules.json"))
    monkeypatch.setattr(server,"settings_store",SimpleNamespace(data={"app_network":{"pin_hash":"configured","pin_salt":"salt"}}))
    c=TestClient(server.create_app())
    calls=[("GET","/api/learning",None),("POST","/api/learning/analyze",{"limit":5}),
      ("POST","/api/learning/proposals/p1/approve",{}),("POST","/api/learning/proposals/p1/reject",None),
      ("PATCH","/api/learning/rules/r1",{"enabled":False}),("DELETE","/api/learning/rules/r1",None)]
    for method,url,body in calls:
        response=c.request(method,url,json=body) if body is not None else c.request(method,url)
        assert response.status_code==401,(method,url,response.status_code)

def test_approved_context_is_bounded_and_does_not_change_frozen_36_tool_prefix(tmp_path):
    from app.nemo_session import NemoSession
    store=LearningStore(tmp_path/"data"/"learned_rules.json")
    data={"version":1,"proposals":[],"rejected_fingerprints":[],"meta":{"last_analyzed_at":None,"last_analyzed_session_ids":[],"total_cycles":0},"rules":[]}
    for i in range(25):
        data["rules"].append({"id":f"rule-{i:02d}","type":"rule","scope":"global","rule":f"Zasada {i}: "+"x"*90,"enabled":i!=24,"created_at":i})
    store.path.parent.mkdir(parents=True,exist_ok=True);store.path.write_text(json.dumps(data),encoding="utf-8")
    context=store.active_context()
    assert context and len(context)<=2000 and 1 <= context.count("\n- [") <= 20
    assert "Zasada 24" not in context
    session=NemoSession(tmp_path,{},"learning-kv-test","workspace",load_existing=False)
    params=session._get_kv_tool_params();prefix=session._get_kv_prefix_bytes()
    assert len(params)==36 and sum(x["function"]["name"]=="subagent_run" for x in params)==1
    from app.core.schema import Message
    session.messages.append(Message.system(context))
    assert session._get_kv_prefix_bytes()==prefix

def test_learning_ui_static_contract():
    import re
    from html.parser import HTMLParser
    root=Path(__file__).resolve().parents[1]
    html=(root/"app/ui.html").read_text(encoding="utf-8")
    css=(root/"app/static/nemo_addons.css").read_text(encoding="utf-8")
    js=(root/"app/static/nemo_learning.js").read_text(encoding="utf-8")
    sw=(root/"app/static/nemo-sw.js").read_text(encoding="utf-8")
    class Audit(HTMLParser):
        def __init__(self):super().__init__();self.ids=[];self.labels=[]
        def handle_starttag(self,tag,attrs):
            a=dict(attrs)
            if a.get("id"):self.ids.append(a["id"])
            if tag=="label" and a.get("for"):self.labels.append(a["for"])
    audit=Audit();audit.feed(html)
    assert len(audit.ids)==len(set(audit.ids))
    assert all(x in set(audit.ids) for x in audit.labels)
    combined="\n".join((html,css,js))
    assert "backdrop-filter" not in combined.lower()
    assert not re.search(r"(?i)(?:https?:)?//(?:cdn\\.|fonts\\.googleapis|fonts\\.gstatic|unpkg\\.com|cdnjs\\.com)",combined)
    assert "20261222-v1.4.1-r33" in html and "20261222-v1.4.1-r33" in sw
    assert "/static/nemo_learning.js?v=20261222-v1.4.1-r33" in sw
    assert "Wnioski i zasady" in html and "learningAnalyzeBtn" in html
    assert "learning" in js and "/api/learning/analyze" in js

def test_model_proposal_is_redacted_before_persistence(tmp_path):
    store=LearningStore(tmp_path/"learned_rules.json")
    raw=_proposal(["s1","s2"],"Po edycji uruchom test sk-ABCDEFGHIJKLMNOPQRST")
    raw["current_behavior"]="W wiadomości był Authorization: Bearer abcdefghijklmnopqrstuvwxyz"
    raw["rationale"]="Cookie: session=privatecookievalue"
    raw["evidence"][0]["description"]="Z logu usunięto nvapi-ABCDEFGHIJKLMNOPQRST"
    raw["evidence"][1]["description"]="Zgłoszono ghp_ABCDEFGHIJKLMNOPQRST"
    added=store.add_proposals([raw],{"s1","s2"})
    assert len(added)==1
    persisted=store.path.read_text(encoding="utf-8")
    for secret in ("sk-ABCDEFGHIJKLMNOPQRST","abcdefghijklmnopqrstuvwxyz","privatecookievalue","nvapi-ABCDEFGHIJKLMNOPQRST","ghp_ABCDEFGHIJKLMNOPQRST"):
        assert secret not in persisted
    assert "[REDACTED]" in persisted

def test_active_rule_limit_is_enforced(tmp_path):
    store=LearningStore(tmp_path/"learned_rules.json")
    data={"version":1,"proposals":[{"id":"pending","status":"pending","type":"rule","scope":"global","proposed_rule":"Nowa reguła","rationale":"Dowód","evidence":[],"confidence":.8,"impact":"low"}],"rules":[{"id":f"r{i}","enabled":True,"rule":f"Reguła {i}"} for i in range(20)],"rejected_fingerprints":[],"meta":{}}
    store.path.write_text(json.dumps(data),encoding="utf-8")
    with pytest.raises(ValueError,match="limit 20"):
        store.approve("pending")


def test_reflection_prompt_requires_polish_and_session_count_declension(tmp_path):
    import subprocess
    root = Path(__file__).resolve().parents[1]
    from app.learning import build_learning_analysis_prompt
    server_source = (root / "app" / "server.py").read_text(encoding="utf-8")
    assert "build_learning_analysis_prompt" in server_source
    pl_prompt, _ = build_learning_analysis_prompt("pl")
    for field in ("current_behavior", "proposed_rule", "rationale", "evidence"):
        assert field in pl_prompt
    assert "WYŁĄCZNIE po polsku" in pl_prompt
    assert "browser_click" in pl_prompt and "Cloudflare" in pl_prompt
    js = (root / "app" / "static" / "nemo_learning.js").read_text(encoding="utf-8")
    runner = "const vm=require('vm'),fs=require('fs');const c={window:{},document:{readyState:'loading',addEventListener(){}}};vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),c);const f=c.window.NemoLearningSessionCount;process.stdout.write([0,1,2,4,5,11,12,14,21,22,24,25,101,102,112].map(f).join('|'));"
    result = subprocess.run(["node", "-e", runner, str(root / "app" / "static" / "nemo_learning.js")],
                            check=True, capture_output=True, text=True)
    assert result.stdout.split("|") == [
        "0 sesji", "1 sesja", "2 sesje", "4 sesje", "5 sesji", "11 sesji",
        "12 sesji", "14 sesji", "21 sesji", "22 sesje", "24 sesje",
        "25 sesji", "101 sesji", "102 sesje", "112 sesji"
    ]
