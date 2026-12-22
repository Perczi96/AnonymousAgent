from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, ClassVar

from nanomuse.schema import RiskLevel, ToolResult
from nanomuse.tools.base import BaseTool

from app.nemo_session import _venv_env

_LOCK=threading.RLock()
_PROCS:dict[str,dict[str,Any]]={}
def _status(rec):
    p=rec['process'];rc=p.poll()
    if rc is not None:rec['state']='exited';rec['returncode']=rc
    return {'id':rec['id'],'name':rec['name'],'command':rec['command'][:400],'state':rec['state'],'returncode':rec.get('returncode'),'started_at':rec['started_at'],'log':str(rec['log'])}

def stop_all(timeout=3):
    with _LOCK:rows=list(_PROCS.values())
    for r in rows:
        p=r['process']
        try:
            if os.name!='nt':os.killpg(p.pid,signal.SIGTERM)
            elif p.poll() is None:p.terminate()
        except Exception:pass
    deadline=time.time()+timeout
    if os.name!='nt' and rows:time.sleep(min(0.75, max(0.0, timeout)))
    for r in rows:
        p=r['process']
        try:p.wait(timeout=max(0,deadline-time.time()))
        except Exception:pass
        try:
            if os.name!='nt':os.killpg(p.pid,signal.SIGKILL)
            elif p.poll() is None:p.kill()
        except Exception:pass
    with _LOCK:_PROCS.clear()

class BackgroundProcessTool(BaseTool):
    name: str = 'background_process'
    description: str = 'Zarządza procesami w tle (serwery, dłuższe zadania): start/status/logs/stop/list. Start w workspace, zapis logów w data/background_logs; procesy są zamykane przy shutdown.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'action':{'type':'string','enum':['start','status','logs','stop','list']},'command':{'type':'string'},'name':{'type':'string'},'id':{'type':'string'},'log_lines':{'type':'integer','default':100}},'required':['action']}
    risk: RiskLevel = RiskLevel.MODERATE;egress: bool = True
    root:Path;workspace:Path;sandbox:Any=None
    async def execute(self,action='list',command='',name='',id='',log_lines=100,**_):
        try:
            if action=='list':
                with _LOCK:return ToolResult(output='\n'.join(str(_status(r)) for r in _PROCS.values()) or 'Brak procesów.')
            if action=='start':
                if not command.strip():return ToolResult.fail('start wymaga command.')
                self.workspace.mkdir(parents=True,exist_ok=True)
                logdir=self.root/'data'/'background_logs';logdir.mkdir(parents=True,exist_ok=True)
                pid=uuid.uuid4().hex[:12];logfile=logdir/(pid+'.log')
                env=os.environ.copy();env.update(_venv_env())
                f=logfile.open('ab')
                argv=[os.environ.get('SHELL') or '/bin/sh','-lc',command] if os.name!='nt' else ['cmd.exe','/c',command]
                if self.sandbox is not None and getattr(self.sandbox,'active',False):argv=self.sandbox.wrap(argv,network=False,cwd=self.workspace)
                kwargs={'cwd':str(self.workspace),'env':env,'stdout':f,'stderr':subprocess.STDOUT,'stdin':subprocess.DEVNULL,'shell':False,'close_fds':True}
                if os.name!='nt':kwargs['start_new_session']=True
                p=subprocess.Popen(argv,**kwargs);f.close()
                rec={'id':pid,'name':name or command[:80],'command':command,'process':p,'state':'running','started_at':time.time(),'log':logfile}
                with _LOCK:_PROCS[pid]=rec
                return ToolResult(output=f'Uruchomiono proces {pid}; log: {logfile}')
            with _LOCK:
                rec=_PROCS.get(id)
                if action=='list':return ToolResult(output='\n'.join(str(_status(r)) for r in _PROCS.values()) or 'Brak procesów.')
                if not rec:return ToolResult.fail('Nieznany id procesu.')
                if action=='status':return ToolResult(output=str(_status(rec)))
                if action=='logs':
                    n=max(1,min(int(log_lines),500));data=rec['log'].read_text(encoding='utf-8',errors='replace').splitlines()[-n:]
                    return ToolResult(output='\n'.join(data))
                if action=='stop':
                    p=rec['process']
                    leader_already_exited = p.poll() is not None
                    try:
                        if os.name!='nt':os.killpg(p.pid,signal.SIGTERM)
                        elif not leader_already_exited:p.terminate()
                    except Exception:pass
                    try:p.wait(timeout=4)
                    except Exception:pass
                    if os.name!='nt':time.sleep(0.75)
                    # Kill any child that ignored SIGTERM even if the group leader exited.
                    try:
                        if os.name!='nt':os.killpg(p.pid,signal.SIGKILL)
                        elif p.poll() is None:p.kill()
                    except Exception:pass
                    rec['state']='stopped'
                    note=' (proces główny już zakończony; sprawdzono grupę potomną)' if leader_already_exited else ''
                    return ToolResult(output=f'Zatrzymano {id}.{note}')
            return ToolResult.fail('Nieznana akcja.')
        except Exception as e:return ToolResult.fail(f'background_process: {type(e).__name__}: {e}')
