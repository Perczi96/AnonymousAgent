from __future__ import annotations
import io, json, mimetypes, re, uuid, zipfile, asyncio
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 20 * 1024 * 1024
TEXT_LIMIT = 12000
TEXT_EXTS = {'.txt','.md','.py','.js','.ts','.tsx','.jsx','.json','.csv','.yaml','.yml','.log','.html','.css','.sh','.sql','.xml','.toml','.ini','.cfg','.diff','.patch','.rb','.go','.rs','.java','.c','.cpp','.h','.php','.swift','.kt'}
IMAGE_EXTS = {'.png','.jpg','.jpeg','.webp','.gif','.bmp'}


def safe_name(name: str) -> str:
    n = Path(str(name or 'file')).name
    n = re.sub(r'[^\w.() -]+', '_', n, flags=re.UNICODE).strip(' .')[:120]
    return n or 'file'


def _decode_text(data: bytes) -> str:
    for enc in ('utf-8-sig','utf-8','cp1250','latin-1'):
        try: return data.decode(enc)
        except UnicodeDecodeError: continue
    return data.decode('utf-8','replace')


def prepare_upload(root: Path, session_id: str, name: str, data: bytes, mime: str = '') -> dict[str, Any]:
    if len(data) > MAX_FILE_BYTES: raise ValueError('Plik przekracza limit 20 MB.')
    sid = ''.join(c for c in str(session_id) if c.isalnum() or c in '-_')
    if not sid: raise ValueError('Nieprawidłowy identyfikator sesji.')
    clean = safe_name(name); ext = Path(clean).suffix.lower(); owner_dir = (root/'data'/'uploads'/sid).resolve()
    owner_dir.mkdir(parents=True, exist_ok=True)
    fid = uuid.uuid4().hex
    path = owner_dir / (fid + ext)
    kind = 'file'; extracted = ''; preview_path = None
    if ext in IMAGE_EXTS or (mime or '').startswith('image/'):
        try:
            from PIL import Image, ImageOps
            im = Image.open(io.BytesIO(data)); im = ImageOps.exif_transpose(im); im.thumbnail((1600,1600))
            if im.mode in ('RGBA','LA') or (im.mode=='P' and 'transparency' in im.info):
                rgba=im.convert('RGBA');background=Image.new('RGBA',rgba.size,(255,255,255,255));background.alpha_composite(rgba);im=background.convert('RGB')
            elif im.mode!='RGB': im=im.convert('RGB')
            # Keep provider payloads modest: target <=1.5MB; progressively reduce dimensions/quality.
            encoded=None
            for edge,quality in ((1600,85),(1280,80),(1024,76),(800,72)):
                work=im.copy();work.thumbnail((edge,edge));buf=io.BytesIO();work.save(buf,format='JPEG',quality=quality,optimize=True);encoded=buf.getvalue()
                if len(encoded)<=1_500_000:break
            path=path.with_suffix('.jpg');path.write_bytes(encoded)
            kind='image';mime='image/jpeg' if path.suffix=='.jpg' else 'image/png';preview_path=str(path)
        except Exception as e: raise ValueError('Nie udało się przetworzyć obrazu: '+str(e)[:160])
    else:
        path.write_bytes(data)
        if ext in TEXT_EXTS:
            extracted=_decode_text(data)
        elif ext=='.pdf':
            try:
                from pypdf import PdfReader
                reader=PdfReader(io.BytesIO(data));extracted='\n'.join((p.extract_text() or '') for p in reader.pages)
            except Exception as e: extracted='[Nie udało się odczytać PDF: '+str(e)[:120]+']'
        elif ext=='.docx':
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    xml=z.read('word/document.xml').decode('utf-8','replace')
                from xml.etree import ElementTree as ET
                tree=ET.fromstring(xml);extracted='\n'.join(t.text or '' for t in tree.iter() if t.tag.endswith('}t'))
            except Exception as e: extracted='[Nie udało się odczytać DOCX: '+str(e)[:120]+']'
    full_path=str(path.resolve())
    clipped=extracted[:TEXT_LIMIT]
    if extracted and len(extracted)>TEXT_LIMIT: clipped += '\n… [ucięto; pełny plik: '+full_path+']'
    return {'id':fid,'owner_session_id':sid,'name':clean,'mime':mime or mimetypes.guess_type(clean)[0] or 'application/octet-stream','size':len(data),'kind':kind,'path':full_path,'preview_path':preview_path,'text':clipped,'text_chars':len(extracted)}


def _vision_profile(settings: dict, entry: dict) -> dict:
    pid=str(entry.get('provider') or entry.get('profile') or '').strip()
    profiles=settings.get('provider_profiles') or {}
    profile=profiles.get(pid) if isinstance(profiles,dict) else None
    if not isinstance(profile,dict):
        profile=next((v for v in profiles.values() if isinstance(v,dict) and (v.get('template')==pid or v.get('provider')==pid)),{})
    active=settings.get('provider') or {}
    if not profile and (active.get('template')==pid or active.get('provider')==pid): profile=active
    profile=dict(profile or {})
    provider=profile.get('template') or profile.get('provider') or pid
    provider_aliases={'nvidia':'openai','google':'gemini','cerebras':'custom','together':'custom','openai_compatible':'custom','pollinations':'custom','lmstudio':'lm-studio','lm_studio':'lm-studio'}
    provider=provider_aliases.get(str(provider).lower(),provider)
    return {'provider':provider,'base_url':entry.get('base_url') or profile.get('base_url') or '', 'api_key':profile.get('api_key') or '', 'model':str(entry.get('model') or entry.get('model_id') or '').strip(), 'timeout':int(profile.get('timeout') or 90), 'max_tokens':int(entry.get('max_tokens') or 4096), 'temperature':0.1,'vision':'auto'}

async def analyze_images(root: Path, settings: dict, main_config: dict, attachments: list[dict], question: str, mode: str = 'auto', on_status=None, timeout_seconds: float = 45.0) -> tuple[str,list[str],str]:
    images=[a for a in attachments if a.get('kind')=='image' and a.get('path')]
    if not images: return '',[],''
    main_model=str(main_config.get('model') or '');main_provider=str(main_config.get('provider') or '')
    aliases={'nvidia':'openai','google':'gemini','cerebras':'custom','together':'custom','openai_compatible':'custom','pollinations':'custom','lmstudio':'lm-studio','lm_studio':'lm-studio'}
    main_provider=aliases.get(main_provider.lower(),main_provider)
    main_has_image=any(str(x.get('model') or x.get('model_id') or '')==main_model and _vision_profile(settings,x).get('provider')==main_provider for x in (settings.get('vision_models') or []))
    direct=(mode=='direct') or (mode=='auto' and main_has_image)
    if direct: return '',[str(a['path']) for a in images],main_model
    candidates=[x for x in (settings.get('vision_models') or []) if isinstance(x,dict) and x.get('enabled',True) and x.get('model',x.get('model_id'))]
    if mode=='auto' and not candidates: return '',[str(a['path']) for a in images],main_model
    if not candidates: raise RuntimeError('Brak skonfigurowanych modeli Vision; dodaj modele lub wybierz tryb bezpośredni.')
    from nanomuse.config import LLMSettings
    from nanomuse.llm import create_llm
    from nanomuse.schema import Message
    prompt=('Przeanalizuj dokładnie załączony obraz. Zwróć: pełny opis sceny, cały czytelny tekst (OCR), '
            'elementy UI/kod/błędy jeśli są, istotne szczegóły i niepewności. Odpowiedz po polsku, konkretnie. '
            'Uwzględnij pytanie użytkownika: '+(question or 'Opisz obraz.') )
    errors=[]
    for entry in candidates[:5]:
        cfg=_vision_profile(settings,entry)
        cfg['timeout']=min(max(int(cfg.get('timeout') or 42),10),int(timeout_seconds))
        raw_provider=str(entry.get('provider') or entry.get('profile') or cfg['provider'])
        display_provider={'nvidia':'NVIDIA NIM','openai':'OpenAI','google':'Google','gemini':'Google Gemini'}.get(raw_provider.lower(),raw_provider)
        if on_status: on_status(f"Analizuję obraz ({display_provider} / {cfg['model']})…")
        if not cfg['model'] or not cfg['base_url']: errors.append(f"{cfg['provider']}/{cfg['model']}: brak profilu lub base URL");continue
        try:
            llm=create_llm(LLMSettings(**cfg,max_retries=0),data_dir=root/'data')
            results=[]
            for img in images[:5]:
                resp=await asyncio.wait_for(llm.ask([Message.user(prompt,images=[img['path']])],tools=None,tool_choice='none'),timeout=cfg['timeout'])
                content=getattr(resp,'content',None)
                if not content and hasattr(resp,'to_message'):
                    try: content=resp.to_message().content
                    except Exception: pass
                if isinstance(content,list): content='\n'.join(str(getattr(b,'text',None) or (b.get('text') if isinstance(b,dict) else '') or b) for b in content)
                content=str(content or '').strip()
                if not content:
                    finish=getattr(resp,'finish_reason',None)
                    usage=getattr(resp,'usage',None)
                    usage_tokens=getattr(usage,'completion_tokens',None) if usage is not None else None
                    reasoning_len=len(str(getattr(resp,'reasoning',None) or ''))
                    raise RuntimeError(f"Model zwrócił pustą odpowiedź (content); finish_reason={finish or 'brak'}, completion_tokens={usage_tokens if usage_tokens is not None else 'brak'}, reasoning_chars={reasoning_len}")
                results.append(content)
            label=f"{cfg['provider']} / {cfg['model']}"
            return '\n\n'.join(f"Analiza {im['name']}:\n{txt}" for im,txt in zip(images,results)),[],label
        except asyncio.TimeoutError as e:
            from app.error_utils import provider_error, sanitize_error
            err=provider_error(e, "Vision", cfg['model'], cfg['timeout'])
            errors.append(err)
            if on_status:on_status(sanitize_error(f"{err}; próbuję kolejny model Vision…",260))
        except Exception as e:
            from app.error_utils import provider_error, sanitize_error
            err=provider_error(e, "Vision", cfg['model'], cfg['timeout'])
            errors.append(err)
            if on_status:on_status(sanitize_error(f"{err}; próbuję kolejny model Vision…",260))
    raise RuntimeError('Modele Vision nie zadziałały: '+' | '.join(errors))
