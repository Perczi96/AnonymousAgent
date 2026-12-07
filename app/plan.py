"""Checklist progress tool with forgiving normalization for fast models."""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from nanomuse.tools.base import BaseTool, ToolResult, RiskLevel

VALID_STATUSES = ("pending", "in_progress", "done", "retry", "failed", "skipped")
STATUS_ALIASES = {"completed":"done", "complete":"done", "finished":"done", "running":"in_progress", "active":"in_progress", "error":"failed"}
STATUS_LABELS = {"pending":"⬜", "in_progress":"🔵", "done":"🟢", "retry":"🟠", "failed":"🔴", "skipped":"⏭️"}

def normalize_status(value: Any) -> str:
    status = str(value or "pending").strip().lower().replace("-", "_").replace(" ", "_")
    status = STATUS_ALIASES.get(status, status)
    return status if status in VALID_STATUSES else "pending"

def normalize_plan(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out=[]
    for i,s in enumerate(steps or []):
        if not isinstance(s,dict): continue
        sid=str(s.get("id") or s.get("step_id") or f"step-{i+1}")
        text=str(s.get("text") or s.get("name") or "").strip()
        out.append({"id":sid,"text":text,"status":normalize_status(s.get("status"))})
    return out

def mark_plan_started(plan: list[dict[str, Any]]) -> bool:
    """Set the first pending step active at the moment a plan is approved."""
    if not plan: return False
    if plan[0].get("status") == "pending":
        plan[0]["status"]="in_progress"
        return True
    return False

def _id_candidates(value: Any) -> list[str]:
    if value is None: return []
    if isinstance(value, bool): return []
    raw=str(value).strip()
    if not raw: return []
    candidates=[raw]
    if raw.isdigit():
        n=int(raw); candidates += [f"step-{n}", f"step_{n}", str(n-1), f"step-{n-1}"]
    m=re.fullmatch(r"(?:step[-_ ]?)?(\d+)",raw,re.I)
    if m:
        n=int(m.group(1)); candidates += [str(n),f"step-{n}",f"step_{n}",str(n-1),f"step-{n-1}"]
    return list(dict.fromkeys(candidates))

def _resolve_step(plan: list[dict[str,Any]], identifier: Any) -> int | None:
    if identifier is None: return None
    for candidate in _id_candidates(identifier):
        for i,s in enumerate(plan):
            if str(s.get("id"))==candidate: return i
    if isinstance(identifier,int) and not isinstance(identifier,bool):
        if 1 <= identifier <= len(plan): return identifier-1
        if 0 <= identifier < len(plan): return identifier
    text=str(identifier).strip().lower()
    if text:
        matches=[i for i,s in enumerate(plan) if (text==str(s.get("text","")).strip().lower()
                 or text in str(s.get("text","")).strip().lower())]
        if len(matches)==1: return matches[0]
    return None

class PlanUpdateTool(BaseTool):
    name: str="plan_update"
    description: str=("Update an active checklist. Batch updates/done_steps can change several steps in one call; prefer one batch call over one call per step. "
        "Use only for meaningful status changes; work-tool progress is auto-synced. Step aliases: step_id/id/step/step_index/index. "
        "Statuses: pending/in_progress/done/retry/failed/skipped; aliases completed/complete/finished, running/active, error. "
        "Never mark a step done until its deliverable is verified from a real tool result or read-back. "
        "Do not create a new ad-hoc plan unless Plan mode is enabled or the user explicitly asks for a checklist; primarily update an approved plan.")
    parameters: dict[str,Any]={
      "type":"object","properties":{
        "title":{"type":"string"}, "action":{"type":"string","enum":["update","replace","create"]},
        "steps":{"type":"array","items":{"type":"object","properties":{"id":{"type":"string"},"step_id":{"type":"string"},"text":{"type":"string"},"name":{"type":"string"},"status":{"type":"string"}}}},
        "step_id":{"type":["string","integer"]},"id":{"type":["string","integer"]},"step":{"type":["string","integer"]},"step_index":{"type":["string","integer"]},"index":{"type":["string","integer"]},
        "status":{"type":"string"},
        "updates":{"type":"array","items":{"type":"object","properties":{"step_id":{"type":["string","integer"]},"id":{"type":["string","integer"]},"step":{"type":["string","integer"]},"step_index":{"type":["string","integer"]},"index":{"type":["string","integer"]},"status":{"type":"string"},"text":{"type":"string"}}}},
        "done_steps":{"type":"array","items":{"type":["string","integer"]}},
      },"additionalProperties":False
    }
    risk: RiskLevel=RiskLevel.SAFE
    def __init__(self,on_update:Callable[[str,list[dict[str,Any]]],None],get_plan:Callable[[],list[dict[str,Any]]]|None=None,**kw:Any):
        super().__init__(**kw); self._on_update=on_update; self._get_plan=get_plan
    def _identifier(self,obj:dict[str,Any])->Any:
        for key in ("step_id","id","step","step_index","index"):
            if key in obj: return obj[key]
        return None
    async def execute(self,title:str="",steps:Optional[list]=None,action:str="update",updates:Optional[list]=None,done_steps:Optional[list]=None,status:Any=None,step_id:Any=None,id:Any=None,step:Any=None,step_index:Any=None,index:Any=None,**kw:Any)->ToolResult:
        current=normalize_plan((self._get_plan() if self._get_plan else []) or [])
        # Legacy full-list creation/replacement remains supported.
        if isinstance(steps,list) and steps and (action in ("create","replace") or any(isinstance(x,dict) and ("text" in x or "name" in x) for x in steps)):
            plan=normalize_plan(steps)
            if not plan: return ToolResult.fail("Brak kroków. Przykład: plan_update(steps=[{id:'step-1',text:'...',status:'pending'}]).")
            self._on_update(title or "Plan",plan)
            return ToolResult(output=f"Plan zaktualizowany ({len(plan)} kroków)")
        plan=current
        if not plan:
            # Allow first call to initialize checklist from list of step strings/dicts.
            if isinstance(steps,list):
                plan=normalize_plan([x if isinstance(x,dict) else {"text":str(x)} for x in steps])
                if plan: self._on_update(title or "Plan",plan)
            if not plan:return ToolResult.fail("Brak aktywnego planu. Przykład: plan_update(steps=[{id:'step-1',text:'Krok',status:'pending'}]).")
        batch=[]
        if updates:
            batch.extend(x for x in updates if isinstance(x,dict))
        if done_steps:
            batch.extend({"step_id":x,"status":"done"} for x in done_steps)
        direct={"step_id":step_id,"id":id,"step":step,"step_index":step_index,"index":index,"status":status}
        if status is not None or any(v is not None for k,v in direct.items() if k!="status"):
            batch.append({k:v for k,v in direct.items() if v is not None})
        if steps and not batch:
            # With an active checklist, treat list entries as updates—not a destructive replacement.
            for item in steps:
                if isinstance(item,dict) and item.get("status") is not None: batch.append(item)
        if not batch:
            return ToolResult.fail("Podaj status i identyfikator kroku, np. plan_update(step_id='1', status='in_progress').")
        errors=[]; changed=0
        for item in batch:
            ident=self._identifier(item); idx=_resolve_step(plan,ident)
            if idx is None and item.get("status") is not None and ident is None:
                idx=next((i for i,s in enumerate(plan) if s["status"] in ("pending","retry")),None)
            if idx is None:
                errors.append(str(ident)); continue
            st=normalize_status(item.get("status"))
            if "status" not in item: errors.append(str(ident)); continue
            plan[idx]["status"]=st
            if item.get("text") or item.get("name"):plan[idx]["text"]=str(item.get("text") or item.get("name")).strip()
            changed+=1
        if changed:
            self._on_update(title or "Plan",plan)
        if errors:
            return ToolResult(output=f"Zaktualizowano {changed}; nie znaleziono kroków: {', '.join(errors)}. Użyj np. plan_update(step_id='1', status='done').")
        return ToolResult(output=f"Checklistę zaktualizowano: {changed} krok(ów).")
