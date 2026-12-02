from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlparse
from urllib.request import Request

from nanomuse.schema import RiskLevel, ToolResult
from nanomuse.tools.base import BaseTool


def _inside(p:Path,root:Path)->bool:
    try:p.resolve().relative_to(root.resolve());return True
    except Exception:return False

def _public_url(url:str)->str:
    from app.tools.nemo_tools import _safe_url
    return _safe_url(url)

class ToolsManager(BaseTool):
    name: str = 'tools_manager'
    description: str = 'Centralny menedżer narzędzi. list/check/register/download/install/remove; pliki narzędzi wyłącznie w katalogu aplikacji/narzedzia (nigdy workspace).'
    parameters: ClassVar[dict] = {'type':'object','properties':{'action':{'type':'string','enum':['list','check','register','download','install','remove']},'name':{'type':'string'},'source':{'type':'string'},'kind':{'type':'string','enum':['script','binary','python','npm','repo']},'package':{'type':'string'},'confirm':{'type':'boolean'},'description':{'type':'string'}},'required':['action']}
    risk: RiskLevel = RiskLevel.MODERATE;egress: bool = True
    root:Path
    tools_dir:Path
    workspace:Path
    full_access:bool=False
    def __init__(self,root:Path,workspace:Path|None=None,full_access:bool=False,**kwargs):
        d=root/'narzedzia'
        ws=workspace or (root/'workspace')
        super().__init__(root=root,tools_dir=d,workspace=ws,full_access=full_access,**kwargs)
        for p in (d/'bin',d/'scripts',d/'packages'/'python',d/'packages'/'npm',d/'repos',d/'downloads'):p.mkdir(parents=True,exist_ok=True)
    @property
    def registry(self):return self.tools_dir/'registry.json'
    def _load(self):
        try:
            d=json.loads(self.registry.read_text(encoding='utf-8'));return d if isinstance(d,dict) else {'tools':[]}
        except Exception:return {'version':1,'tools':[]}
    def _save(self,data):
        tmp=self.registry.with_suffix('.json.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(tmp,self.registry)
    def _record(self,name,kind,path,description='',source=''):
        d=self._load();rows=d.setdefault('tools',[])
        rows=[x for x in rows if x.get('name')!=name]
        rows.append({'id':uuid.uuid4().hex[:12],'name':name,'kind':kind,'path':str(path),'description':description[:300],'source':source[:500],'installed_at':time.time(),'exists':Path(path).exists()})
        d['version']=1;d['tools']=rows;self._save(d)
    def _name(self,name):
        n=re.sub(r'[^A-Za-z0-9_.-]+','_',str(name or '').strip()).strip('._-')
        if not n or len(n)>100:raise ValueError('Nazwa nieprawidłowa.')
        return n
    async def execute(self,action='list',name='',source='',kind='script',package='',confirm=False,description='',**_):
        try:
            reg=self._load();rows=reg.get('tools',[])
            if action=='list':
                return ToolResult(output=json.dumps(rows,ensure_ascii=False,indent=2))
            if action=='check':
                status=[]
                for r in rows:
                    p=Path(r.get('path',''));status.append({**r,'exists':p.exists(),'executable':p.is_file() and os.access(p,os.X_OK)})
                return ToolResult(output=json.dumps({'registered':len(rows),'items':status,'root':str(self.tools_dir)},ensure_ascii=False,indent=2))
            if action=='register':
                nm=self._name(name);p=Path(source);p=p if p.is_absolute() else self.tools_dir/p;p=p.resolve()
                if not _inside(p,self.tools_dir) or not p.exists():return ToolResult.fail('register wymaga istniejącego pliku/katalogu wewnątrz narzedzia/.')
                if p.is_file() and kind in ('script','binary'):p.chmod(p.stat().st_mode|0o111)
                self._record(nm,kind,p,description,source);return ToolResult(output=f'Zarejestrowano {nm}: {p}')
            if action=='download':
                nm=self._name(name or Path(urlparse(source).path).name);url=_public_url(source)
                out=(self.tools_dir/'downloads'/nm).resolve()
                if not _inside(out,self.tools_dir):return ToolResult.fail('Nieprawidłowa ścieżka.')
                req=Request(url,headers={'User-Agent':'AnonymousAgent tools_manager'})
                from app.tools.nemo_tools import PUBLIC_OPENER
                def fetch():
                    with PUBLIC_OPENER.open(req,timeout=45) as resp:
                        _public_url(resp.geturl())
                        if int(resp.headers.get('Content-Length') or 0)>100*1024*1024:raise ValueError('Plik przekracza 100 MB.')
                        return resp.read(100*1024*1024+1)
                data=await asyncio.to_thread(fetch)
                if len(data)>100*1024*1024:return ToolResult.fail('Plik przekracza 100 MB.')
                out.write_bytes(data)
                if kind in ('script','binary'):out.chmod(out.stat().st_mode|0o111)
                self._record(nm,kind,out,description,url);return ToolResult(output=f'Pobrano {len(data)} B do {out}')
            if action=='install':
                nm=self._name(name or package or Path(source.rstrip('/')).stem);kind=kind or 'script'
                if kind=='python':
                    pkg=package or name
                    if not re.fullmatch(r'[A-Za-z0-9_.-]+',pkg):return ToolResult.fail('Nieprawidłowa nazwa pakietu Python.')
                    target=(self.tools_dir/'packages'/'python'/nm).resolve();target.mkdir(parents=True,exist_ok=True)
                    cmd=[sys.executable,'-m','pip','install','--disable-pip-version-check','--no-input','--prefer-binary','--target',str(target),pkg]
                    r=await asyncio.to_thread(subprocess.run,cmd,capture_output=True,text=True,timeout=600)
                    if r.returncode:return ToolResult.fail((r.stderr or r.stdout)[-5000:])
                    self._record(nm,'python',target,description,pkg);return ToolResult(output=f'Zainstalowano pakiet {pkg} do {target}')
                if kind=='npm':
                    pkg=package or name
                    if not re.fullmatch(r'[A-Za-z0-9@/_.-]+',pkg):return ToolResult.fail('Nieprawidłowa nazwa npm.')
                    prefix=self.tools_dir/'packages'/'npm';prefix.mkdir(parents=True,exist_ok=True)
                    if not shutil.which('npm'):return ToolResult.fail('npm nie jest zainstalowany.')
                    r=await asyncio.to_thread(subprocess.run,['npm','install','--prefix',str(prefix),pkg],capture_output=True,text=True,timeout=600)
                    if r.returncode:return ToolResult.fail((r.stderr or r.stdout)[-5000:])
                    self._record(nm,'npm',prefix,description,pkg);return ToolResult(output=f'Zainstalowano npm {pkg} do {prefix}')
                if kind=='repo':
                    source=_public_url(source)
                    if not source.startswith('https://'):return ToolResult.fail('Repozytorium musi używać HTTPS.')
                    repo_dir=(self.tools_dir/'repos'/nm).resolve()
                    if not _inside(repo_dir,self.tools_dir):return ToolResult.fail('Nieprawidłowa ścieżka repo.')
                    if repo_dir.exists():return ToolResult.fail('Katalog repo już istnieje. Użyj innej nazwy lub remove.')
                    if not shutil.which('git'):return ToolResult.fail('git nie jest dostępny.')
                    r=await asyncio.to_thread(subprocess.run,['git','clone','--depth','1',source,str(repo_dir)],capture_output=True,text=True,timeout=600)
                    if r.returncode:return ToolResult.fail((r.stderr or r.stdout)[-4000:])
                    self._record(nm,'repo',repo_dir,description,source);return ToolResult(output=f'Repo sklonowane: {repo_dir}')
                if kind in ('script','binary'):
                    if not source:return ToolResult.fail('install script/binary wymaga source URL lub lokalnej ścieżki.')
                    local=Path(source).expanduser()
                    if not local.is_absolute():local=self.workspace/local
                    local=local.resolve()
                    if local.exists() and local.is_file():
                        if not (self.full_access or _inside(local,self.workspace) or _inside(local,self.tools_dir)):
                            return ToolResult.fail('Odmowa: lokalny plik źródłowy musi znajdować się w workspace (lub narzedzia/).')
                        target_dir=self.tools_dir/'bin' if kind=='binary' else self.tools_dir/'scripts'
                        target_dir.mkdir(parents=True,exist_ok=True)
                        dest=(target_dir/nm).resolve()
                        if not _inside(dest,self.tools_dir):return ToolResult.fail('Nieprawidłowa ścieżka.')
                        shutil.copy2(local,dest)
                        if kind=='binary':dest.chmod(dest.stat().st_mode|0o111)
                        self._record(nm,kind,dest,description,str(local))
                        return ToolResult(output=f'Zainstalowano {nm}: {dest}')
                    return await self.execute(action='download',name=nm,source=source,kind=kind,description=description)
                return ToolResult.fail('Obsługiwane kind: script, binary, python, npm, repo.')
            if action=='remove':
                if not confirm:return ToolResult.fail('Usuwanie wymaga confirm=true oraz nazwy z rejestru.')
                match=next((x for x in rows if x.get('name')==name or x.get('id')==name),None)
                if not match:return ToolResult.fail('Nie ma takiego wpisu w registry.')
                p=Path(match.get('path','')).resolve()
                if not _inside(p,self.tools_dir) or p==self.tools_dir:return ToolResult.fail('Odmowa usunięcia ścieżki poza narzedzia/.')
                # packages/repos may be shared: remove only tool-owned directories/files and reject package roots.
                if match.get('kind')=='npm':
                    pkg=match.get('source') or match.get('name')
                    if shutil.which('npm') and pkg:
                        rr=await asyncio.to_thread(subprocess.run,['npm','uninstall','--prefix',str(self.tools_dir/'packages'/'npm'),str(pkg)],capture_output=True,text=True,timeout=180)
                        if rr.returncode:return ToolResult.fail((rr.stderr or rr.stdout)[-2000:])
                    reg['tools']=[x for x in rows if x.get('name')!=match.get('name') and x.get('id')!=match.get('id')];self._save(reg)
                    return ToolResult(output=f'Odinstalowano npm: {pkg}')
                if p in (self.tools_dir/'packages'/'python',self.tools_dir/'packages'/'npm',self.tools_dir/'bin',self.tools_dir/'scripts',self.tools_dir/'downloads'):return ToolResult.fail('Nie usuwam wspólnego katalogu instalacyjnego.')
                if match.get('kind')=='python' and p.exists() and p.is_dir():shutil.rmtree(p)
                if p.is_dir():shutil.rmtree(p)
                elif p.is_file():p.unlink()
                reg['tools']=[x for x in rows if x.get('name')!=match.get('name') and x.get('id')!=match.get('id')];self._save(reg)
                return ToolResult(output=f'Usunięto zarejestrowane narzędzie: {match.get("name")}')
            return ToolResult.fail('Nieznana akcja.')
        except Exception as e:return ToolResult.fail(f'tools_manager: {type(e).__name__}: {e}')
