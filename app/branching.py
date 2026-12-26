from __future__ import annotations
import copy
from typing import Any


def _role(message: Any) -> str:
    role=getattr(message,'role',None)
    if hasattr(role,'value'): role=role.value
    if role is None and isinstance(message,dict): role=message.get('role')
    return str(role or '')


def _tool_call_ids(message: Any) -> list[str]:
    calls=getattr(message,'tool_calls',None) or (message.get('tool_calls') or [] if isinstance(message,dict) else [])
    ids=[]
    for tc in calls:
        tid=getattr(tc,'id',None) or (tc.get('id') if isinstance(tc,dict) else None)
        if tid: ids.append(str(tid))
    return ids


def _tool_result_id(message: Any) -> str:
    tid=getattr(message,'tool_call_id',None) or (message.get('tool_call_id') if isinstance(message,dict) else None)
    return str(tid or '')


def branch_messages(messages: list[Any], index: int) -> tuple[list[Any],str|None]:
    """Copy history through a UI message index and complete its tool-call transaction."""
    if not isinstance(index,int) or index<0 or index>=len(messages): return [],'bad_index'
    start=0;end=index
    if _role(messages[index])=='tool':
        cid=_tool_result_id(messages[index])
        for j in range(index-1,-1,-1):
            if _role(messages[j])=='assistant' and cid in _tool_call_ids(messages[j]): start=j;break
    changed=True
    while changed:
        changed=False
        for j in range(start,end+1):
            ids=_tool_call_ids(messages[j]) if _role(messages[j])=='assistant' else []
            if not ids:continue
            found=set()
            for k in range(j+1,len(messages)):
                if _role(messages[k])=='tool' and _tool_result_id(messages[k]) in ids:found.add(_tool_result_id(messages[k]))
                if found==set(ids):
                    if k>end:end=k;changed=True
                    break
            if found!=set(ids):end=j-1;changed=True;break
    copied=[]
    for message in messages[start:end+1]:
        if _role(message) != 'system':
            copied.append(copy.deepcopy(message))
            continue
        content=str(getattr(message,'content','') or '')
        if content.startswith(("[NEMO INTERNAL RESEARCH-GATE]", "[NEMO INTERNAL SELF-HEALING]")):
            copied.append(copy.deepcopy(message))
    tool_ids={_tool_result_id(m) for m in copied if _role(m)=='tool'}
    safe=[]
    for m in copied:
        if _role(m)=='assistant' and _tool_call_ids(m):
            ids=_tool_call_ids(m);valid=[x for x in ids if x in tool_ids]
            if not valid:continue
            if len(valid)!=len(ids):
                try:m.tool_calls=[tc for tc in m.tool_calls if str(getattr(tc,'id','') or '') in valid]
                except Exception:continue
        safe.append(m)
    return safe,None if safe else 'empty_branch'


def inherit_branch_state(parent: Any, child: Any) -> Any:
    """Copy the cumulative research/plan/skill state into a new Branch session."""
    for name, default in (
        ("active_skills", []),
        ("research_state", {}),
        ("plan", []),
        ("plan_history", []),
        ("_plan_title", "Plan"),
        ("pending_plan", None),
        ("plan_first", False),
        ("exact_mode", False),
    ):
        try:
            setattr(child, name, copy.deepcopy(getattr(parent, name, default)))
        except Exception:
            setattr(child, name, copy.deepcopy(default))
    return child
