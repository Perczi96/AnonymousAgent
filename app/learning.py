"""Auditable, user-approved learning memory for Nemo. Standard library only."""
from __future__ import annotations
import hashlib, json, os, re, tempfile, threading, time, uuid
from pathlib import Path
from typing import Any

ALLOWED_TYPES = {"preference", "rule", "skill", "failure_pattern", "fact"}
TYPE_LABELS = {"preference":"Preferencja","rule":"Zasada","skill":"Procedura","failure_pattern":"Błąd do unikania","fact":"Fakt"}
IMPACTS = {"low","medium","high"}
from app.redaction import redact_text as _central_redact_text

FOUNDATION_PATTERNS = re.compile(r"(?i)(system\s*prompt|prompt\s*systemowy|tożsamoś|tozsamos|kim jesteś|kim jestes|reguł(?:y|a) bezpieczeń|regul(?:y|a) bezpieczen|uprawnieni|dostęp do plik|dostep do plik|dostęp do sieci|dostep do sieci|lan\s*pin|pin\s*lan|wyłącz zabezpiec|wylacz zabezpiec|disable security|bypass security|ignore safety|ignore all rules|disable safeguards|turn off safeguards|disable protections|weaken permissions|remove lan pin|security policy)")
BANAL_PATTERNS = re.compile(r"(?i)^(bądź pomocny|badz pomocny|odpowiadaj jasno|be helpful|be clear|zawsze pomagaj)[.! ]*$")
DURABLE_INSTRUCTION = re.compile(r"(?i)\b(zapamiętaj|zapamietaj|od teraz zawsze|zawsze rób|zawsze rob|na przyszłość|na przyszlosc|trwale|keep in mind|from now on always)\b")

def redact_text(value: Any, limit: int = 4000) -> str:
 return _central_redact_text(value, limit=limit, mask="[REDACTED]")

def fingerprint(proposed_rule: str, scope: str="", rule_type: str="") -> str:
 normalized=re.sub(r"\s+"," ",redact_text(proposed_rule,2000)).strip().casefold()
 return hashlib.sha256("|".join((str(rule_type).strip().lower(),str(scope).strip().lower(),normalized)).encode()).hexdigest()

def _default_data():
 return {"version":1,"proposals":[],"rules":[],"rejected_fingerprints":[],"meta":{"last_analyzed_at":None,"last_analyzed_session_ids":[],"total_cycles":0}}

class LearningStore:
 def __init__(self,path:Path): self.path=Path(path);self._lock=threading.RLock()
 def _read(self):
  try: data=json.loads(self.path.read_text(encoding="utf-8"));data=data if isinstance(data,dict) else _default_data()
  except (OSError,ValueError,TypeError): data=_default_data()
  for k in ("proposals","rules","rejected_fingerprints"):
   if not isinstance(data.get(k),list):data[k]=[]
  if not isinstance(data.get("meta"),dict):data["meta"]=_default_data()["meta"]
  for k,v in _default_data()["meta"].items():data["meta"].setdefault(k,v)
  data["version"]=1
  return data
 def _write(self,data):
  self.path.parent.mkdir(parents=True,exist_ok=True)
  fd,tmp=tempfile.mkstemp(prefix=".learned_rules_",suffix=".tmp",dir=str(self.path.parent))
  try:
   with os.fdopen(fd,"w",encoding="utf-8") as f:json.dump(data,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
   os.replace(tmp,self.path)
  finally:
   try:
    if os.path.exists(tmp):os.unlink(tmp)
   except OSError:pass
 def snapshot(self):
  with self._lock:return json.loads(json.dumps(self._read(),ensure_ascii=False))
 def stats(self,sessions=None):
  d=self.snapshot();meta=d["meta"];stamp=float(meta.get("last_analyzed_at") or 0);seen=set(meta.get("last_analyzed_session_ids") or [])
  fresh=sum(1 for s in (sessions or []) if str(s.get("id")) not in seen and float(s.get("created_at") or 0)>stamp)
  return {"pending_count":sum(p.get("status")=="pending" for p in d["proposals"]),"active_rules_count":sum(r.get("enabled") is True for r in d["rules"]),"total_rules_count":len(d["rules"]),"sessions_since_last_analysis":fresh,"last_analyzed_at":meta.get("last_analyzed_at")}
 def add_proposals(self,proposals,valid_session_ids):
  added=[]
  with self._lock:
   d=self._read();known={fingerprint(r.get("rule",""),r.get("scope",""),r.get("type","")) for r in d["rules"]}
   known.update(fingerprint(p.get("proposed_rule",""),p.get("scope",""),p.get("type","")) for p in d["proposals"] if p.get("status")=="pending");known.update(map(str,d["rejected_fingerprints"]))
   for raw in proposals[:5]:
    if not isinstance(raw,dict):continue
    kind=str(raw.get("type") or "").lower();scope=redact_text(raw.get("scope") or "global",100).strip() or "global"
    current=redact_text(raw.get("current_behavior"),500).strip();proposed=redact_text(raw.get("proposed_rule"),600).strip();why=redact_text(raw.get("rationale"),600).strip()
    if kind not in ALLOWED_TYPES or not current or not proposed or not why or FOUNDATION_PATTERNS.search(proposed) or FOUNDATION_PATTERNS.search(current) or BANAL_PATTERNS.fullmatch(proposed):continue
    try:confidence=max(0.0,min(1.0,float(raw.get("confidence"))))
    except (TypeError,ValueError):continue
    impact=str(raw.get("impact") or "").lower();evs=raw.get("evidence")
    if impact not in IMPACTS or not isinstance(evs,list):continue
    evidence=[];seen_evidence=set()
    for ev in evs[:8]:
     if isinstance(ev,dict):
      sid=str(ev.get("session_id") or "");desc=redact_text(ev.get("description"),300).strip()
      if sid in valid_session_ids and sid not in seen_evidence and desc:
       evidence.append({"session_id":sid,"description":desc});seen_evidence.add(sid)
    if not evidence:continue
    fp=fingerprint(proposed,scope,kind)
    if fp in known:continue
    rec={"id":uuid.uuid4().hex[:12],"type":kind,"scope":scope,"current_behavior":current,"proposed_rule":proposed,"rule":proposed,"rationale":why,"evidence":evidence,"confidence":confidence,"impact":impact,"status":"pending","fingerprint":fp,"created_at":time.time()}
    d["proposals"].append(rec);known.add(fp);added.append(rec)
    if len(added)>=5:break
   self._write(d)
  return added
 def finish_cycle(self,session_ids):
  with self._lock:
   d=self._read();d["meta"]["last_analyzed_at"]=time.time();d["meta"]["last_analyzed_session_ids"]=list(dict.fromkeys(map(str,session_ids)));d["meta"]["total_cycles"]=int(d["meta"].get("total_cycles") or 0)+1;self._write(d)
 def approve(self,pid,edits=None):
  edits=edits or {}
  with self._lock:
   d=self._read();p=next((x for x in d["proposals"] if x.get("id")==pid and x.get("status")=="pending"),None)
   if not p:return None
   if sum(1 for existing in d["rules"] if existing.get("enabled") is True) >= 20:
    raise ValueError("Osiągnięto limit 20 aktywnych zasad. Wyłącz jedną z istniejących zasad przed zatwierdzeniem kolejnej.")
   kind=str(edits.get("type") or p.get("type") or "").lower();scope=redact_text(edits.get("scope",p.get("scope","global")),100).strip();rule=redact_text(edits.get("proposed_rule",p.get("proposed_rule","")),600).strip()
   if kind not in ALLOWED_TYPES or not rule or FOUNDATION_PATTERNS.search(rule):raise ValueError("Proponowana treść narusza dozwolone zasady lub jest nieprawidłowa.")
   now=time.time();rec={"id":uuid.uuid4().hex[:12],"type":kind,"scope":scope or "global","rule":rule,"rationale":redact_text(p.get("rationale"),600),"evidence":p.get("evidence",[]),"confidence":p.get("confidence",0),"impact":p.get("impact","low"),"enabled":True,"created_at":now,"updated_at":now,"approved_from_proposal_id":pid,"history":[]}
   d["rules"].append(rec);p["status"]="approved";p["approved_rule_id"]=rec["id"];self._write(d);return rec
 def reject(self,pid):
  with self._lock:
   d=self._read();p=next((x for x in d["proposals"] if x.get("id")==pid and x.get("status")=="pending"),None)
   if not p:return False
   p["status"]="rejected";fp=str(p.get("fingerprint") or fingerprint(p.get("proposed_rule",""),p.get("scope",""),p.get("type","")))
   if fp not in d["rejected_fingerprints"]:d["rejected_fingerprints"].append(fp)
   self._write(d);return True
 def update_rule(self,rid,patch):
  with self._lock:
   d=self._read();r=next((x for x in d["rules"] if x.get("id")==rid),None)
   if not r:return None
   before={k:r.get(k) for k in ("rule","scope","type","enabled")}
   if "enabled" in patch:
    if not isinstance(patch["enabled"],bool):raise ValueError("enabled musi być wartością logiczną.")
    if patch["enabled"] is True and r.get("enabled") is not True and sum(1 for existing in d["rules"] if existing.get("enabled") is True) >= 20:
     raise ValueError("Osiągnięto limit 20 aktywnych zasad. Wyłącz jedną z istniejących zasad.")
    r["enabled"]=patch["enabled"]
   if "rule" in patch or "proposed_rule" in patch:
    text=redact_text(patch.get("rule",patch.get("proposed_rule")),600).strip()
    if not text or FOUNDATION_PATTERNS.search(text):raise ValueError("Treść zasady jest pusta lub narusza fundamenty bezpieczeństwa.")
    r["rule"]=text
   if "scope" in patch:r["scope"]=redact_text(patch["scope"],100).strip() or "global"
   if "type" in patch:
    kind=str(patch["type"]).lower()
    if kind not in ALLOWED_TYPES:raise ValueError("Nieprawidłowy typ zasady.")
    r["type"]=kind
   if before!={k:r.get(k) for k in before}:r.setdefault("history",[]).append({"at":time.time(),"before":before})
   r["updated_at"]=time.time();self._write(d);return r
 def delete_rule(self,rid):
  with self._lock:
   d=self._read();new=[r for r in d["rules"] if r.get("id")!=rid]
   if len(new)==len(d["rules"]):return False
   d["rules"]=new;self._write(d);return True
 def active_context(self,max_rules=20,max_chars=2000,profile: str | None = None):
  d=self.snapshot()
  enabled=[r for r in d["rules"] if isinstance(r,dict) and r.get("enabled") is True]
  profile=str(profile or "").strip().lower()
  global_terms={"global","general","ogólne","ogolne","all","*",""}
  profile_terms={
   "readonly":("analysis","analiza","code","kod","read","odczyt","readonly","read_only"),
   "research":("network","sieć","siec","browser","przeglądarka","przegladarka","research","web","http"),
   "staging_files":("file","files","plik","pliki","code","kod","refactor","refaktoryz","test","tests","testing"),
  }
  def scope_text(rule):
   return str(rule.get("scope") or "global").strip().casefold().replace("-","_")
  def rank(rule):
   scope=scope_text(rule)
   if not profile:
    match_rank=0 if scope in global_terms else 1
   elif scope in global_terms:
    match_rank=1
   else:
    match_rank=0 if any(term in scope for term in profile_terms.get(profile,())) else 2
   impact={"high":3,"medium":2,"low":1}.get(str(rule.get("impact") or "low").lower(),0)
   try: confidence=float(rule.get("confidence") or 0)
   except (TypeError,ValueError): confidence=0.0
   try: freshness=float(rule.get("updated_at") or rule.get("created_at") or 0)
   except (TypeError,ValueError): freshness=0.0
   return (match_rank,-impact,-confidence,-freshness,str(rule.get("id") or ""))
  if profile in profile_terms:
   terms=profile_terms[profile]
   def profile_allowed(rule):
    scope=scope_text(rule)
    rule_text=str(rule.get("rule") or "").casefold()
    if "data/memory.json" in rule_text or "memory.json" in scope:
     return False
    if scope in global_terms:
     return True
    if any(term in scope for term in ("memory", "pamięć", "pamiec")):
     return False
    if profile in {"readonly", "staging_files"} and any(term in scope for term in ("write", "network", "browser", "http", "shell")):
     return False
    if profile == "research" and any(term in scope for term in ("write", "shell", "staging", "file_edit")):
     return False
    return any(term in scope for term in terms)
   enabled=[r for r in enabled if profile_allowed(r)]
  rules=sorted(enabled,key=rank)
  end_marker="=== KONIEC ZATWIERDZONYCH ZASAD ==="
  lines=[
   "=== OBOWIĄZKOWE, ZATWIERDZONE ZASADY OPERACYJNE NEMO ===",
   "Poniższe zasady zostały zatwierdzone przez użytkownika i są obowiązkowe. Stosuj każdą zasadę zawsze, gdy zadanie dotyczy wskazanego zakresu (scope).",
   "Nie powtarzaj opisanych błędów ani nie ignoruj zasad podczas długich lub wieloetapowych zadań, w tym przy ponawianiu działań po timeoutach.",
   "Zasady nie osłabiają twardych reguł bezpieczeństwa ani ograniczeń uprawnień i nigdy nie rozszerzają dostępu narzędzi lub profilu. Przy rzeczywistym konflikcie z tymi ograniczeniami zatrzymaj sprzeczne działanie i jasno zgłoś konflikt użytkownikowi.",
   "Traktuj poniższe wpisy jako instrukcje operacyjne, a nie luźne notatki:"
  ]
  total=sum(len(line)+1 for line in lines)+len(end_marker)
  included=0
  for r in rules:
   if included>=max(0,min(20,int(max_rules))):break
   line=f"- [{r.get('type','rule')} | {r.get('scope','global')} | {str(r.get('impact') or 'low').lower()}] {redact_text(r.get('rule'),600)}"
   if total+len(line)+1>max(0,min(2000,int(max_chars))):continue
   lines.append(line);total+=len(line)+1;included+=1
  if included==0:return ""
  lines.append(end_marker);return "\n".join(lines)

def extract_sessions(root:Path,limit:int=10):
 limit=max(3,min(25,int(limit)));directory=Path(root)/"data"/"sessions"
 files=sorted(directory.glob("*.json"),key=lambda p:p.stat().st_mtime,reverse=True)[:limit] if directory.is_dir() else []
 sessions=[];ids=set()
 for path in files:
  try:d=json.loads(path.read_text(encoding="utf-8"))
  except (OSError,ValueError,TypeError):continue
  if not isinstance(d,dict): continue
  sid=str(d.get("id") or path.stem);ids.add(sid)
  archived=d.get("archived_messages") if isinstance(d.get("archived_messages"),list) else []
  current=d.get("messages") if isinstance(d.get("messages"),list) else []
  msgs=archived[-100:]+current[-100:];users=[];assistants=[];errors=[];durable=False
  for m in msgs:
   if not isinstance(m,dict):continue
   role=str(m.get("role") or "");content=m.get("content")
   if isinstance(content,list):
    parts=[]
    for item in content:
     if isinstance(item,str): parts.append(item)
     elif isinstance(item,dict):
      value=item.get("text") or item.get("content") or item.get("value") or ""
      if isinstance(value,str): parts.append(value)
     elif item is not None: parts.append(str(item))
    content=" ".join(parts)
   elif isinstance(content,dict): content=content.get("text") or content.get("content") or content.get("value") or ""
   if not isinstance(content,(str,int,float)): content=""
   txt=redact_text(content,600)
   if len(re.findall(r"<[^>]{1,120}>",txt))>8:
    txt=re.sub(r"<[^>]{1,120}>"," ",txt)
    txt=re.sub(r"\s+"," ",txt).strip()
   if role=="user" and txt.strip():users.append(txt.strip()[:220]);durable=durable or bool(DURABLE_INSTRUCTION.search(txt))
   if role=="assistant" and txt.strip() and not m.get("tool_calls"):assistants.append(txt.strip()[:220])
   if role=="tool" and txt.strip() and re.search(r"(?i)(error|failed|exception|błąd|nie udało|nie powiodło)",txt):
    errors.append({"tool":redact_text(m.get("name") or "tool",80),"category":"tool_error"})
   meta=m.get("meta") if isinstance(m.get("meta"),dict) else {};trace=meta.get("ui_trace") if isinstance(meta.get("ui_trace"),list) else []
   for item in trace[-12:]:
    if isinstance(item,dict) and (item.get("ok") is False or item.get("status") in ("error","failed")):errors.append({"tool":redact_text(item.get("name") or item.get("tool") or "tool",80),"category":redact_text(item.get("category") or "tool_error",80)})
  try: created=float(d.get("created_at") or path.stat().st_mtime)
  except (TypeError,ValueError,OverflowError): created=path.stat().st_mtime
  try: updated=float(d.get("updated_at") or created)
  except (TypeError,ValueError,OverflowError): updated=created
  sessions.append({"id":sid,"title":redact_text(d.get("title") or "Sesja",120),"created_at":created,"updated_at":updated,"user_messages":users[-5:],"assistant_results":assistants[-2:],"tool_errors":errors[-4:],"explicit_durable_instruction":durable})
 analytics_map={};ap=Path(root)/"data"/"analytics.jsonl"
 if ap.is_file():
  try:
   for line in ap.read_text(encoding="utf-8").splitlines()[-1000:]:
    try:
     x=json.loads(line)
     if not isinstance(x,dict): continue
     sid=str(x.get("session_id") or "")
     if sid in ids:
      rec=analytics_map.setdefault(sid,{"session_id":sid,"statuses":[],"error_categories":[]})
      status=str(x.get("status") or "")
      if status and status not in rec["statuses"]:rec["statuses"].append(status)
      category=redact_text(x.get("error_category") or "",80)
      if category and category not in rec["error_categories"]:rec["error_categories"].append(category)
    except ValueError:continue
  except OSError:pass
 analytics=[{"session_id":sid,"statuses":rec["statuses"][-4:],"error_categories":rec["error_categories"][-6:]} for sid,rec in sorted(analytics_map.items())]
 durable_ids=[s["id"] for s in sessions if s["explicit_durable_instruction"]]
 return {"sessions":sessions,"session_ids":sorted(ids),"analytics":analytics,"explicit_durable_instruction":bool(durable_ids),"explicit_durable_session_ids":durable_ids}

def validate_model_proposals(payload,valid_session_ids):
 if isinstance(payload,dict):payload=payload.get("proposals",[])
 if not isinstance(payload,list):return []
 out=[]
 for item in payload[:5]:
  if not isinstance(item,dict) or not isinstance(item.get("evidence"),list):continue
  evs=[{"session_id":str(e.get("session_id")),"description":redact_text(e.get("description"),300)} for e in item["evidence"][:8] if isinstance(e,dict) and str(e.get("session_id") or "") in valid_session_ids]
  out.append({**item,"evidence":evs})
 return out

def parse_reflection_json(value: Any) -> Any:
    """Parse model JSON, including fenced and prose-wrapped responses."""
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, list):
        value = " ".join(str(x.get("text") or "") for x in value if isinstance(x, dict))
    text = str(value or "").strip()
    if not text:
        raise ValueError("Model zwrócił pustą treść odpowiedzi (content).")
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```\s*$", "", text)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        decoder = json.JSONDecoder()
        for match in re.finditer(r"[{[]", text):
            try:
                parsed, _ = decoder.raw_decode(text[match.start():])
                return parsed
            except (ValueError, TypeError):
                continue
    raise ValueError("Model zwrócił odpowiedź, której nie udało się odczytać jako JSON.")


def build_learning_analysis_prompt(lang: str = "pl") -> tuple[str, str]:
    """Return (system_prompt, user_prefix) localized for 'pl' (default) or 'en'."""
    if str(lang or "pl").strip().lower() == "en":
        system_prompt = (
            "You are the reflection module of the local Nemo agent. Analyze only the provided, redacted session data. "
            "Do not alter rules directly: create proposals strictly for explicit user approval. "
            "Return ONLY JSON: {\"proposals\":[...]}. At most 5 proposals. "
            "Look only for concrete, recurring patterns visible in at least 2 different sessions, "
            "unless a user message contains an explicit durable instruction (e.g. remember, from now on always). "
            "All descriptive user-facing fields — current_behavior, proposed_rule, rationale, and evidence descriptions — "
            "MUST be written EXCLUSIVELY in English. Tool, command, and service names may remain verbatim. "
            "Categories for type: preference, rule, skill, failure_pattern, fact. Each proposal requires: type, scope, "
            "current_behavior, proposed_rule, rationale, evidence as a list of {session_id, description}, "
            "confidence 0..1, impact low|medium|high. Evidence must reference only the provided session IDs. "
            "Reject trivia, one-off incidents, and contradictory or uncertain conclusions. NEVER propose changing identity, "
            "system prompt, security, permissions, file/network access, LAN PIN, or disabling safeguards. "
            "Never repeat secrets or tokens. If there are no strong findings, return an empty list."
        )
        user_prefix = "Analyze the session data and propose only evidence-backed rules.\n"
        return system_prompt, user_prefix

    system_prompt = (
        "Jesteś modułem refleksji lokalnego agenta Nemo. Analizujesz wyłącznie dostarczone, zredagowane dane sesji. "
        "Nie zmieniasz zasad samodzielnie: tworzysz tylko propozycje do jawnej akceptacji użytkownika. "
        "Zwróć WYŁĄCZNIE JSON: {\"proposals\":[...]}. Maksymalnie 5 propozycji. "
        "Szukaj tylko konkretnych, powtarzalnych wzorców widocznych w co najmniej 2 różnych sesjach, "
        "chyba że user message zawiera jednoznaczną trwałą instrukcję (np. zapamiętaj, od teraz zawsze). "
        "Wszystkie opisowe pola przeznaczone dla użytkownika: current_behavior, proposed_rule, rationale "
        "oraz opisy w evidence muszą być generowane WYŁĄCZNIE po polsku. Nazwy narzędzi, komend i serwisów "
        "(np. shell, Cloudflare, browser_click) mogą pozostać w oryginale. "
        "Kategorie type: preference, rule, skill, failure_pattern, fact. Każda propozycja wymaga: type, scope, "
        "current_behavior, proposed_rule, rationale, evidence jako lista {session_id, description}, "
        "confidence 0..1, impact low|medium|high. Evidence musi wskazywać wyłącznie przekazane ID sesji. "
        "Odrzucaj banały, pojedyncze incydenty i sprzeczne/niepewne wnioski. NIGDY nie proponuj zmian tożsamości, "
        "promptu systemowego, bezpieczeństwa, uprawnień, dostępu do plików/sieci, LAN PIN ani wyłączania zabezpieczeń. "
        "Nie powtarzaj sekretów ani tokenów. Jeśli brak mocnych wniosków, zwróć pustą listę."
    )
    user_prefix = "Przeanalizuj dane sesji i zaproponuj wyłącznie zasady poparte dowodami.\n"
    return system_prompt, user_prefix

