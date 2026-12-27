"""Isolated Xvfb desktop for Nemo. No shell command execution and no DISPLAY=:0 access."""
from __future__ import annotations
import ctypes, ctypes.util, hashlib, io, json, os, re, shutil, signal, subprocess, threading, time, unicodedata
from pathlib import Path
from typing import Any

class VirtualDesktopError(RuntimeError): pass

ALLOWED_GUI_APPS = frozenset({
    'xmessage', 'zenity', 'yad', 'kdialog',
    'xed', 'mousepad', 'gedit', 'kate', 'kwrite', 'geany', 'pluma', 'leafpad', 'notepadqq', 'code',
    'libreoffice', 'soffice', 'lowriter', 'localc', 'loimpress', 'lodraw',
    'evince', 'okular', 'zathura', 'atril', 'mupdf',
    'gimp', 'inkscape', 'krita', 'blender', 'audacity', 'vlc', 'mpv',
    'eog', 'feh', 'ristretto', 'gpicview', 'gwenview', 'viewnior',
    'xcalc', 'galculator', 'gnome-calculator', 'kcalc', 'mate-calc', 'xclock', 'xeyes', 'xlogo',
    'zaproxy', 'zap', 'burpsuite', 'wireshark', 'meld', 'kdiff3', 'dbeaver',
    'firefox', 'firefox-esr', 'chromium', 'chromium-browser', 'google-chrome', 'thunderbird',
})

class VirtualDesktop:
    def __init__(self, workspace: str | Path | None = None):
        self.workspace = Path(workspace).resolve() if workspace else None
        self._lock = threading.RLock(); self._proc = None; self._wm = None; self._apps: dict[int, subprocess.Popen] = {}
        self.display = None; self.width = 1280; self.height = 720; self.last_activity = time.monotonic(); self._focused_window_id=None; self._last_launched_pid=None
        self.idle_minutes = 15; self.human_control = False; self._idle_thread = None; self._stopping = False
        self._x = None; self._xtst = None; self._wallpaper_pixmap = 0; self._wallpaper_display = None

    def _libs(self):
        if self._x is not None: return
        xname, tname = ctypes.util.find_library('X11'), ctypes.util.find_library('Xtst')
        if not xname or not tname: raise VirtualDesktopError('Brak systemowych bibliotek libX11/libXtst.')
        self._x, self._xtst = ctypes.CDLL(xname), ctypes.CDLL(tname)
        self._x.XOpenDisplay.argtypes=[ctypes.c_char_p]; self._x.XOpenDisplay.restype=ctypes.c_void_p
        self._x.XCloseDisplay.argtypes=[ctypes.c_void_p]
        self._x.XDefaultScreen.argtypes=[ctypes.c_void_p]; self._x.XDefaultScreen.restype=ctypes.c_int
        self._x.XDefaultRootWindow.argtypes=[ctypes.c_void_p]; self._x.XDefaultRootWindow.restype=ctypes.c_ulong
        self._x.XDefaultVisual.argtypes=[ctypes.c_void_p,ctypes.c_int]; self._x.XDefaultVisual.restype=ctypes.c_void_p
        self._x.XDefaultDepth.argtypes=[ctypes.c_void_p,ctypes.c_int]; self._x.XDefaultDepth.restype=ctypes.c_int
        self._x.XCreatePixmap.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_uint,ctypes.c_uint,ctypes.c_uint]; self._x.XCreatePixmap.restype=ctypes.c_ulong
        self._x.XCreateGC.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_ulong,ctypes.c_void_p]; self._x.XCreateGC.restype=ctypes.c_void_p
        self._x.XFreeGC.argtypes=[ctypes.c_void_p,ctypes.c_void_p]
        self._x.XPutImage.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_uint,ctypes.c_uint]
        self._x.XSetWindowBackgroundPixmap.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_ulong]
        self._x.XSetWindowBackground.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_ulong]
        self._x.XClearWindow.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        self._x.XFreePixmap.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        self._x.XCreateImage.restype=ctypes.c_void_p
        self._x.XCreateImage.argtypes=[ctypes.c_void_p,ctypes.c_void_p,ctypes.c_uint,ctypes.c_int,ctypes.c_int,ctypes.c_void_p,ctypes.c_uint,ctypes.c_uint,ctypes.c_int,ctypes.c_int]
        self._x.XDestroyImage.argtypes=[ctypes.c_void_p]
        self._x.XGetImage.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_int,ctypes.c_int,ctypes.c_uint,ctypes.c_uint,ctypes.c_ulong,ctypes.c_int]
        self._x.XGetImage.restype=ctypes.c_void_p
        self._x.XRaiseWindow.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        self._x.XSetInputFocus.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong]
        self._x.XGetInputFocus.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_ulong),ctypes.POINTER(ctypes.c_int)]
        self._x.XKillClient.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        self._x.XDestroyWindow.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        self._x.XKeysymToKeycode.argtypes=[ctypes.c_void_p,ctypes.c_ulong]; self._x.XKeysymToKeycode.restype=ctypes.c_ubyte
        self._x.XSelectInput.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_long]
        self._x.XDestroyWindow.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        self._xtst.XTestFakeMotionEvent.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_ulong]
        self._xtst.XTestFakeButtonEvent.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.c_int,ctypes.c_ulong]
        self._xtst.XTestFakeKeyEvent.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.c_int,ctypes.c_ulong]
        self._x.XFlush.argtypes=[ctypes.c_void_p]
        self._x.XSync.argtypes=[ctypes.c_void_p,ctypes.c_int]

    def _display_call(self, callback):
        self._libs(); d=self._x.XOpenDisplay(self.display.encode())
        if not d: raise VirtualDesktopError('Nie można połączyć się z wirtualnym ekranem X11.')
        try: return callback(d)
        finally: self._x.XCloseDisplay(d)

    def _touch(self): self.last_activity=time.monotonic()
    def status(self):
        with self._lock:
            from app.platform_utils import is_windows
            if is_windows() or os.name != 'posix':
                return {
                    'ok': True,
                    'supported_os': False,
                    'available': False,
                    'running': False,
                    'display': None,
                    'width': self.width,
                    'height': self.height,
                    'windows': [],
                    'human_control': False,
                    'idle_minutes': self.idle_minutes,
                    'method': 'X11/Xvfb (unavailable on Windows)',
                    'requires_lan_pin': True,
                    'active_display': None,
                    'reason': 'Wirtualny pulpit X11 (Xvfb) jest dostępny wyłącznie na Linuxie.',
                    'note': 'Wirtualny pulpit X11 (Xvfb) nie jest obsługiwany na Windows.',
                }
            available=bool(shutil.which('Xvfb') and ctypes.util.find_library('X11') and ctypes.util.find_library('Xtst'))
            return {'ok':True,'supported_os':True,'available':available,'running':bool(self._proc and self._proc.poll() is None),'display':self.display,'width':self.width,'height':self.height,'windows':self.list_windows(touch=False) if self._proc and self._proc.poll() is None else [],'human_control':self.human_control,'idle_minutes':self.idle_minutes,'method':'libX11 + libXtst','requires_lan_pin':True,'active_display':self.display if self._proc and self._proc.poll() is None else None,'note':(f'To jest Twój izolowany pulpit {self.display}. Uruchamiaj aplikacje GUI przez virtual_desktop(action=launch_app), nigdy na fizycznym :0.' if self._proc and self._proc.poll() is None else 'Uruchom własny ekran przez virtual_desktop(action=start). Nigdy nie używaj fizycznego :0.')}

    def _set_default_wallpaper(self):
        # Paint a low-noise Pillow gradient onto this Xvfb root window only.
        if not self.display or self.display == ':0': return False
        pixmap=0
        try:
            from PIL import Image
            from PIL import ImageDraw
            image=Image.new('RGB',(self.width,self.height))
            draw=ImageDraw.Draw(image)
            stops=((13,19,31),(19,28,46),(11,16,26))
            for y in range(self.height):
                ty=y/max(1,self.height-1)
                if ty < .52: t=ty/.52; a,b=stops[0],stops[1]
                else: t=(ty-.52)/.48; a,b=stops[1],stops[2]
                # Horizontal scanline fill is fast and produces a clean, OCR-friendly gradient.
                color=tuple(max(0,min(255,int(a[i]*(1-t)+b[i]*t))) for i in range(3))
                draw.line((0,y,self.width-1,y),fill=color)
            self._libs()
            d=self._x.XOpenDisplay(self.display.encode())
            if not d: raise RuntimeError('XOpenDisplay')
            try:
                screen=self._x.XDefaultScreen(d); root=self._x.XDefaultRootWindow(d)
                visual=self._x.XDefaultVisual(d,screen); depth=self._x.XDefaultDepth(d,screen)
                # Xvfb's 24-bit TrueColor visual uses 32-bit padded pixels on supported Linux builds.
                raw=bytearray(self.width*self.height*4)
                rgb=image.tobytes()
                for i in range(self.width*self.height):
                    r,g,b=rgb[i*3:i*3+3]; j=i*4
                    raw[j:j+4]=bytes((b,g,r,0))
                libc=ctypes.CDLL(ctypes.util.find_library('c') or 'libc.so.6')
                libc.malloc.argtypes=[ctypes.c_size_t]; libc.malloc.restype=ctypes.c_void_p
                libc.memcpy.argtypes=[ctypes.c_void_p,ctypes.c_void_p,ctypes.c_size_t]
                data=libc.malloc(len(raw))
                if not data: raise MemoryError('wallpaper image buffer')
                source=(ctypes.c_ubyte*len(raw)).from_buffer(raw)
                libc.memcpy(data,ctypes.cast(source,ctypes.c_void_p),len(raw))
                ximage=self._x.XCreateImage(d,visual,depth,2,0,data,self.width,self.height,32,0)
                if not ximage: raise RuntimeError('XCreateImage')
                try:
                    pixmap=self._x.XCreatePixmap(d,root,self.width,self.height,depth)
                    if not pixmap: raise RuntimeError('XCreatePixmap')
                    gc=self._x.XCreateGC(d,pixmap,0,None)
                    if not gc: raise RuntimeError('XCreateGC')
                    try:
                        self._x.XPutImage(d,pixmap,gc,ximage,0,0,0,0,self.width,self.height)
                        self._x.XSetWindowBackgroundPixmap(d,root,pixmap)
                        self._x.XClearWindow(d,root); self._x.XSync(d,0)
                    finally: self._x.XFreeGC(d,gc)
                finally: self._x.XDestroyImage(ximage)
                self._wallpaper_pixmap=int(pixmap)
                self._wallpaper_display=d  # keep owning X connection alive; closing it frees the pixmap
                d=None
                return True
            finally:
                if d: self._x.XCloseDisplay(d)
        except Exception:
            # Guaranteed quiet fallback; no wallpaper daemon or external package.
            try:
                self._display_call(lambda d:(self._x.XSetWindowBackground(d,self._x.XDefaultRootWindow(d),0x111827),self._x.XClearWindow(d,self._x.XDefaultRootWindow(d)),self._x.XSync(d,0)))
                return False
            except Exception: return False

    def start(self,width=1280,height=720):
        with self._lock:
            from app.platform_utils import is_windows
            if is_windows() or os.name != 'posix':
                raise VirtualDesktopError('Wirtualny pulpit X11 (Xvfb) jest dostępny wyłącznie na Linuxie.')
            if not shutil.which('Xvfb'): raise VirtualDesktopError('Xvfb nie jest zainstalowany w systemie.')
            width=max(640,min(1920,int(width))); height=max(480,min(1200,int(height)))
            if self._proc and self._proc.poll() is None: return self.status()
            chosen=None
            for n in range(90,121):
                if not Path(f'/tmp/.X11-unix/X{n}').exists() and not Path(f'/tmp/.X{n}-lock').exists(): chosen=n; break
            if chosen is None: raise VirtualDesktopError('Brak wolnego displaya X11 w zakresie :90–:120.')
            self.display=f':{chosen}'; self.width=width; self.height=height; self._stopping=False
            self._proc=subprocess.Popen(['Xvfb',self.display,'-screen','0',f'{width}x{height}x24','-ac','-nolisten','tcp'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env={**os.environ,'DISPLAY':self.display},start_new_session=True)
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                if self._proc.poll() is not None: raise VirtualDesktopError('Xvfb zakończył się podczas uruchamiania.')
                if Path(f'/tmp/.X11-unix/X{chosen}').exists(): break
                time.sleep(.05)
            else: self.stop(); raise VirtualDesktopError('Xvfb nie utworzył gniazda X11 w limicie czasu.')
            # Reuse an already-installed lightweight window manager, isolated to this display.
            wm=shutil.which('openbox') or shutil.which('fluxbox') or shutil.which('xfwm4')
            if wm:
                argv=[wm,'--display',self.display,'--compositor=off'] if Path(wm).name=='xfwm4' else [wm]
                try: self._wm=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env={**os.environ,'DISPLAY':self.display},start_new_session=True)
                except Exception: self._wm=None
            self._set_default_wallpaper()
            self._touch()
            if not self._idle_thread or not self._idle_thread.is_alive():
                self._idle_thread=threading.Thread(target=self._idle_watch,daemon=True); self._idle_thread.start()
            return self.status()

    def _idle_watch(self):
        while not self._stopping:
            time.sleep(5)
            with self._lock:
                if self._idle_expired():
                    self.stop(); return

    def _idle_expired(self, now=None):
        return bool(self._proc and self._proc.poll() is None and (time.monotonic() if now is None else float(now))-self.last_activity >= max(1,int(self.idle_minutes))*60)

    def _kill_group(self,p):
        if not p: return
        from app.platform_utils import is_windows, kill_process_tree_win32
        if is_windows():
            if p.poll() is None and not kill_process_tree_win32(p.pid):
                try: p.terminate()
                except Exception: pass
            try: p.wait(timeout=1.2)
            except Exception:
                if p.poll() is None and not kill_process_tree_win32(p.pid):
                    try: p.kill()
                    except Exception: pass
                try: p.wait(timeout=1)
                except Exception: pass
            return
        try:
            if p.poll() is None: os.killpg(p.pid,signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError): pass
        try: p.wait(timeout=1.2)
        except Exception:
            try: os.killpg(p.pid,signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError): pass
            try: p.wait(timeout=1)
            except Exception: pass

    def stop(self):
        with self._lock:
            self._stopping=True
            for p in list(self._apps.values()): self._kill_group(p)
            self._apps.clear(); self._kill_group(self._wm); self._wm=None
            if self._wallpaper_pixmap and self._wallpaper_display:
                try:
                    self._x.XFreePixmap(self._wallpaper_display,self._wallpaper_pixmap)
                    self._x.XSync(self._wallpaper_display,0)
                except Exception: pass
            if self._wallpaper_display:
                try: self._x.XCloseDisplay(self._wallpaper_display)
                except Exception: pass
            self._wallpaper_display=None; self._wallpaper_pixmap=0
            self._kill_group(self._proc); self._proc=None
            if self.display:
                n=self.display[1:]
                for p in (Path(f'/tmp/.X11-unix/X{n}'),Path(f'/tmp/.X{n}-lock')):
                    try: p.unlink(missing_ok=True)
                    except Exception: pass
            self.display=None; self.human_control=False; self._focused_window_id=None; self._last_launched_pid=None
            return {'ok':True,'running':False}

    def _require(self, touch=True):
        if not self._proc or self._proc.poll() is not None or not self.display: raise VirtualDesktopError('Wirtualny pulpit jest wyłączony.')
        if touch: self._touch()

    def launch_app(self,command,args=None):
        with self._lock:
            self._require()
            self._apps={pid:p for pid,p in self._apps.items() if p.poll() is None}
            if len(self._apps)>=6: raise VirtualDesktopError('Limit 6 uruchomionych aplikacji został osiągnięty.')
            if not isinstance(command, str) or not re.fullmatch(r'[A-Za-z0-9_+-]{1,100}', command):
                raise VirtualDesktopError('Dozwolona jest nazwa aplikacji GUI z białej listy, bez ścieżek i interpreterów/powłok.')
            if command.lower() not in ALLOWED_GUI_APPS:
                raise VirtualDesktopError(f'Aplikacja «{command}» nie znajduje się na bezpiecznej białej liście aplikacji GUI.')
            argv=[command]+(args or [])
            if not isinstance(args or [],list): raise VirtualDesktopError('Argumenty muszą być listą tekstów.')
            cmd_l = command.lower()
            dangerous_common_flags = (
                '-c', '--command', '-e', '--execute', '--exec', '--eval',
                '--inspect', '--inspect-brk', '--no-sandbox', '--renderer-cmd-prefix',
            )
            dangerous_prefixes = (
                '--command=', '--exec=', '--eval=', '--inspect=', '--inspect-brk=',
                '--renderer-cmd-prefix=', 'file:', 'macro:', 'vnd.sun.star.script:',
                'vnd.sun.star.expand:', 'javascript:', 'data:',
            )
            per_app_blocked_flags = {
                'code': ('--enable-proposed-api', '--install-extension', '--extensions-dir', '--user-data-dir', '--remote-debugging-port', '--disable-extensions', '--force-disable-user-env', '--locate-shell-integration-path', '-r', '--reuse-window'),
                'libreoffice': ('--headless', '--accept', '--norestore', '--env:', '--script', '--infilter', '--convert-to', '--outdir'),
                'soffice': ('--headless', '--accept', '--norestore', '--env:', '--script', '--infilter', '--convert-to', '--outdir'),
                'lowriter': ('--headless', '--accept', '--norestore', '--env:', '--script', '--infilter', '--convert-to', '--outdir'),
                'localc': ('--headless', '--accept', '--norestore', '--env:', '--script', '--infilter', '--convert-to', '--outdir'),
                'loimpress': ('--headless', '--accept', '--norestore', '--env:', '--script', '--infilter', '--convert-to', '--outdir'),
                'lodraw': ('--headless', '--accept', '--norestore', '--env:', '--script', '--infilter', '--convert-to', '--outdir'),
                'vlc': ('--lua', '--extraintf', '--intf', '-i', '--telnet', '--http-password', '--rc-host', '--plugin-path', '--run-time', '--sout', '--sub-filter', '--config', '--vlm-conf'),
            }
            blocked_for_app = per_app_blocked_flags.get(cmd_l, ())
            for x in (args or []):
                if not isinstance(x,str) or '\x00' in x:
                    raise VirtualDesktopError('Argumenty są nieprawidłowe, wskazują chronione dane lub zawierają polecenie powłoki.')
                xl = x.strip().lower()
                if xl in dangerous_common_flags or any(xl.startswith(pref) for pref in dangerous_prefixes):
                    raise VirtualDesktopError('Argumenty są nieprawidłowe, wskazują chronione dane lub zawierają polecenie powłoki.')
                if any(xl == flag or xl.startswith(flag + '=') for flag in blocked_for_app):
                    raise VirtualDesktopError(f'Flaga «{x[:40]}» jest zablokowana dla aplikacji «{command}» ze względów bezpieczeństwa.')
                if '..' in Path(x).parts or re.search(r'(?:^|[=/\\])data(?:[/\\]|$)',x,re.I):
                    raise VirtualDesktopError('Argumenty są nieprawidłowe, wskazują chronione dane lub zawierają polecenie powłoki.')
                if Path(x).is_absolute() and self.workspace:
                    try: Path(x).resolve().relative_to(self.workspace.resolve())
                    except ValueError: raise VirtualDesktopError('Aplikacja może otwierać wyłącznie pliki bieżącego workspace.')
            executable=shutil.which(command) if '/' not in command else str(Path(command).resolve())
            if not executable: raise VirtualDesktopError('Nie znaleziono aplikacji w systemie.')
            if self.workspace:
                cwd=self.workspace
                if not cwd.is_dir(): cwd=None
            else: cwd=None
            for item in (args or []):
                raw=item.split('=',1)[-1] if '=' in item and '/' in item else item
                candidate=Path(raw).expanduser()
                if '/' in raw or candidate.exists():
                    resolved=(candidate if candidate.is_absolute() else ((cwd or Path.cwd())/candidate)).resolve()
                    protected=[]
                    if self.workspace:
                        protected.append((self.workspace/'data').resolve())
                        protected.append((self.workspace.parent.parent/'data').resolve())
                    if any(resolved==folder or folder in resolved.parents for folder in protected):
                        raise VirtualDesktopError('Dostęp do katalogu data/ jest zabroniony.')
                    if candidate.exists() and self.workspace and not (resolved==self.workspace or self.workspace in resolved.parents):
                        raise VirtualDesktopError('Pliki uruchamiane przez aplikację muszą należeć do workspace sesji.')
            from app.redaction import scrub_env
            env={**scrub_env(dict(os.environ)),'DISPLAY':self.display}
            if cwd:
                private=cwd/'.nemo_virtual_desktop'
                for folder in ('config','cache','data'): (private/folder).mkdir(parents=True,exist_ok=True)
                env.update({'HOME':str(cwd),'XDG_CONFIG_HOME':str(private/'config'),'XDG_CACHE_HOME':str(private/'cache'),'XDG_DATA_HOME':str(private/'data')})
            p=subprocess.Popen([executable]+(args or []),cwd=str(cwd) if cwd else None,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True,shell=False)
            self._apps[p.pid]=p; self._last_launched_pid=p.pid; self._focused_window_id=None; self._touch(); return {'ok':True,'pid':p.pid}

    def list_windows(self,touch=True):
        if not self.display: return []
        if touch: self._require()
        env={**os.environ,'DISPLAY':self.display}
        try:
            out=subprocess.run(['wmctrl','-lpGx'],env=env,capture_output=True,text=True,timeout=2,check=False).stdout if shutil.which('wmctrl') else ''
            rows=[]
            for line in out.splitlines():
                parts=line.split(None,9)
                if len(parts)>=10:
                    try: rows.append({'id':parts[0],'desktop':parts[1],'pid':int(parts[2]),'x':int(parts[3]),'y':int(parts[4]),'width':int(parts[5]),'height':int(parts[6]),'class':parts[7],'title':parts[9][:160], 'active':False})
                    except Exception: continue
            if rows:
                try:
                    active=subprocess.run(['xprop','-root','_NET_ACTIVE_WINDOW'],env=env,capture_output=True,text=True,timeout=1,check=False).stdout
                    match=re.search(r'0x[0-9a-fA-F]+',active); active_id=match.group(0).lower() if match else ''
                    for row in rows: row['active']=row['id'].lower()==active_id
                except Exception: pass
                self._mark_active(rows)
                return rows
        except Exception: pass
        # Xvfb may run without a window manager; discover direct root children via xwininfo.
        try:
            out=subprocess.run(['xwininfo','-root','-tree'],env=env,capture_output=True,text=True,timeout=2,check=False).stdout
            rows=[]
            for line in out.splitlines():
                m=re.search(r'^\s+(0x[0-9a-fA-F]+)\s+"([^"]*)".*?\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)',line)
                if m and len(line)-len(line.lstrip())<=5 and int(m.group(3))>=50 and int(m.group(4))>=30:
                    wid=m.group(1); pid=0; klass=''
                    try:
                        info=subprocess.run(['xprop','-id',wid,'WM_CLASS','_NET_WM_PID'],env=env,capture_output=True,text=True,timeout=1,check=False).stdout
                        cm=re.search(r'WM_CLASS[^=]*=\s*"[^"]*",\s*"([^"]+)"',info)
                        pm=re.search(r'_NET_WM_PID[^=]*=\s*(\d+)',info)
                        klass=cm.group(1) if cm else ''; pid=int(pm.group(1)) if pm else 0
                    except Exception: pass
                    rows.append({'id':wid,'desktop':'-1','pid':pid,'x':int(m.group(5)),'y':int(m.group(6)),'width':int(m.group(3)),'height':int(m.group(4)),'class':klass,'title':m.group(2)[:160]})
            try:
                active=subprocess.run(['xprop','-root','_NET_ACTIVE_WINDOW'],env=env,capture_output=True,text=True,timeout=1,check=False).stdout
                match=re.search(r'0x[0-9a-fA-F]+',active); active_id=match.group(0).lower() if match else ''
                for row in rows: row['active']=row['id'].lower()==active_id
            except Exception: pass
            self._mark_active(rows)
            return rows
        except Exception: return []

    def _mark_active(self,rows):
        focused=(self._focused_window_id or '').lower()
        matched=False
        for row in rows:
            row['active']=bool(focused and row['id'].lower()==focused)
            if row['active']: matched=True
        if not matched and self._last_launched_pid:
            for row in rows:
                if row.get('pid')==self._last_launched_pid: row['active']=True; matched=True

    def _window(self,window_id):
        if not re.fullmatch(r'0x[0-9a-fA-F]+',str(window_id)): raise VirtualDesktopError('Nieprawidłowy identyfikator okna.')
        if not any(w['id'].lower()==str(window_id).lower() for w in self.list_windows(touch=False)): raise VirtualDesktopError('Okno nie należy do wirtualnego pulpitu.')
        return str(window_id)
    def _active_window_id(self):
        try:
            out=subprocess.run(['xprop','-root','_NET_ACTIVE_WINDOW'],env={**os.environ,'DISPLAY':self.display},capture_output=True,text=True,timeout=1,check=False).stdout
            match=re.search(r'0x[0-9a-fA-F]+',out)
            if match: return match.group(0).lower()
        except Exception: pass
        try:
            def focused(d):
                window=ctypes.c_ulong(); revert=ctypes.c_int()
                self._x.XGetInputFocus(d,ctypes.byref(window),ctypes.byref(revert))
                return hex(window.value).lower()
            return self._display_call(focused)
        except Exception: return ''
    def _activate_window(self,window_id):
        wid=str(window_id); xid=int(wid,16)
        if shutil.which('wmctrl'):
            try: subprocess.run(['wmctrl','-ia',wid],env={**os.environ,'DISPLAY':self.display},timeout=2,check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            except Exception: pass
        def activate(d):
            self._x.XRaiseWindow(d,xid)
            self._x.XSetInputFocus(d,xid,2,0)
            self._x.XFlush(d); self._x.XSync(d,0)
        self._display_call(activate)
        self._focused_window_id=wid
        time.sleep(.04)
        return self._active_window_id()==wid.lower()
    def focus_window(self,window_id):
        self._require(); wid=self._window(window_id)
        self._activate_window(wid)
        return {'ok':True,'focused_window_id':wid,'focus_requested':True,'active_window_id':self._active_window_id()}
    def close_window(self,window_id):
        self._require(); wid=self._window(window_id)
        if shutil.which('wmctrl'):
            try: subprocess.run(['wmctrl','-ic',wid],env={**os.environ,'DISPLAY':self.display},timeout=2,check=False)
            except Exception: pass
        time.sleep(.12)
        if any(w['id'].lower()==wid.lower() for w in self.list_windows(touch=False)):
            self._display_call(lambda d:(self._x.XKillClient(d,int(wid,16)),self._x.XFlush(d)))
            time.sleep(.12)
        if any(w['id'].lower()==wid.lower() for w in self.list_windows(touch=False)):
            # Last resort only for a window owned by an app launched by this manager.
            try:
                out=subprocess.run(['xprop','-id',wid,'_NET_WM_PID'],env={**os.environ,'DISPLAY':self.display},capture_output=True,text=True,timeout=1,check=False).stdout
                match=re.search(r'=\s*(\d+)',out); pid=int(match.group(1)) if match else 0
                proc=self._apps.get(pid)
                if proc: self._kill_group(proc); self._apps.pop(pid,None)
                else: self._display_call(lambda d:(self._x.XDestroyWindow(d,int(wid,16)),self._x.XFlush(d)))
            except Exception: pass
        return {'ok':True}


    def capture_frame(self,quality=65):
        self._require(touch=False); quality=max(30,min(90,int(quality)))
        # In-process XGetImage avoids spawning ffmpeg for every inspection (notably ocr=False).
        try:
            from PIL import Image
            class XImageHeader(ctypes.Structure):
                _fields_=[('width',ctypes.c_int),('height',ctypes.c_int),('xoffset',ctypes.c_int),('format',ctypes.c_int),('data',ctypes.c_void_p),('byte_order',ctypes.c_int),('bitmap_unit',ctypes.c_int),('bitmap_bit_order',ctypes.c_int),('bitmap_pad',ctypes.c_int),('depth',ctypes.c_int),('bytes_per_line',ctypes.c_int),('bits_per_pixel',ctypes.c_int),('red_mask',ctypes.c_ulong),('green_mask',ctypes.c_ulong),('blue_mask',ctypes.c_ulong)]
            def grab(d):
                root=self._x.XDefaultRootWindow(d)
                ptr=self._x.XGetImage(d,root,0,0,self.width,self.height,ctypes.c_ulong(-1).value,2)
                if not ptr: raise RuntimeError('XGetImage failed')
                try:
                    meta=XImageHeader.from_address(ptr)
                    raw=ctypes.string_at(meta.data,meta.bytes_per_line*self.height)
                    if meta.bits_per_pixel==32 and meta.byte_order==0: mode='BGRX'
                    elif meta.bits_per_pixel==24 and meta.byte_order==0: mode='BGR'
                    elif meta.bits_per_pixel==32 and meta.byte_order==1: mode='XRGB'
                    else: raise RuntimeError(f'Unsupported XImage format {meta.bits_per_pixel}/{meta.byte_order}')
                    image=Image.frombytes('RGB',(self.width,self.height),raw,'raw',mode,meta.bytes_per_line,1)
                    buf=io.BytesIO(); image.save(buf,format='JPEG',quality=quality,optimize=False)
                    return buf.getvalue()
                finally: self._x.XDestroyImage(ptr)
            payload=self._display_call(grab)
            if payload: return {'bytes':payload,'width':self.width,'height':self.height,'sha256':hashlib.sha256(payload).hexdigest(),'mime':'image/jpeg'}
        except Exception:
            pass
        # Portable fallback for unusual XImage layouts.
        p=subprocess.run(['ffmpeg','-loglevel','error','-f','x11grab','-framerate','5','-video_size',f'{self.width}x{self.height}','-i',self.display+'.0','-frames:v','1','-q:v',str(max(2,round((100-quality)/8)) ),'-f','image2pipe','-vcodec','mjpeg','pipe:1'],capture_output=True,timeout=4,check=False,env={**os.environ,'DISPLAY':self.display})
        if p.returncode or not p.stdout: raise VirtualDesktopError('Nie udało się przechwycić klatki X11.')
        return {'bytes':p.stdout,'width':self.width,'height':self.height,'sha256':hashlib.sha256(p.stdout).hexdigest(),'mime':'image/jpeg'}

    def inspect_screen(self,ocr=True,grid=False,save_path=None,region=None,window_id=None,ocr_lang='pol+eng',ocr_timeout=20,find=None):
        """Capture the root screen; window_id selects metadata only so popup menus outside client bounds remain visible."""
        self._require(); frame=self.capture_frame(); windows=[{**w,'w':w.get('width'),'h':w.get('height')} for w in self.list_windows(touch=False)]
        offset_x=offset_y=0; target_window=None
        if window_id:
            target_window=next((w for w in windows if str(w.get('id','')).lower()==str(window_id).lower()),None)
            if not target_window: raise VirtualDesktopError('Nie znaleziono okna window_id na wirtualnym ekranie.')
        if region is not None:
            if isinstance(region,dict): vals=[region.get(k) for k in ('x','y','width','height')]
            elif isinstance(region,(list,tuple)) and len(region)==4: vals=list(region)
            else: raise VirtualDesktopError('region musi mieć postać [x,y,width,height] lub obiektu x/y/width/height.')
            try: offset_x,offset_y,rw,rh=map(int,vals)
            except Exception: raise VirtualDesktopError('Nieprawidłowe wymiary region.')
            if offset_x<0 or offset_y<0 or rw<1 or rh<1 or offset_x+rw>self.width or offset_y+rh>self.height: raise VirtualDesktopError('region wykracza poza granice ekranu.')
        else: rw,rh=self.width,self.height
        from PIL import Image, ImageDraw
        image=Image.open(io.BytesIO(frame['bytes'])).convert('RGB')
        if region is not None: image=image.crop((offset_x,offset_y,offset_x+rw,offset_y+rh))
        path=None
        def save_image(with_grid):
            nonlocal path
            if not self.workspace and not save_path: raise VirtualDesktopError('Zapis zrzutu wymaga workspace sesji.')
            target=Path(save_path).resolve() if save_path else (self.workspace/f'vdesktop_inspect_{int(time.time()*1000)}.jpg').resolve()
            if self.workspace and target!=self.workspace and self.workspace not in target.parents: raise VirtualDesktopError('Zapis dozwolony wyłącznie w workspace sesji.')
            target.parent.mkdir(parents=True,exist_ok=True)
            output=image.copy()
            if with_grid:
                draw=ImageDraw.Draw(output)
                for x in range(0,output.width,100):
                    draw.line((x,0,x,output.height),fill=(65,190,185),width=1); draw.text((x+3,3),str(offset_x+x),fill=(100,235,220),stroke_width=1,stroke_fill=(10,20,30))
                for y in range(0,output.height,100):
                    draw.line((0,y,output.width,y),fill=(65,190,185),width=1); draw.text((3,y+3),str(offset_y+y),fill=(100,235,220),stroke_width=1,stroke_fill=(10,20,30))
            output.save(target,format='JPEG',quality=78,optimize=False); path=str(target)
            return str(target.relative_to(self.workspace)) if self.workspace and self.workspace in target.parents else str(target)
        if grid or not ocr: save_image(bool(grid))
        texts=[]; word_boxes=[]; timed_out=False; elapsed_ms=0
        if ocr and shutil.which('tesseract'):
            # Grayscale BMP avoids compression overhead; keep original scale to avoid
            # amplifying subtle root-wallpaper gradients into false OCR glyphs.
            ocr_scale=1.0
            gray=image.convert('L')
            buf=io.BytesIO(); gray.save(buf,format='BMP'); payload=buf.getvalue()
            proc=subprocess.Popen(['tesseract','stdin','stdout','--oem','1','--psm','11','-l',str(ocr_lang or 'eng'),'tsv'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True,env={**os.environ,'OMP_THREAD_LIMIT':'1'})
            started=time.monotonic()
            try: out,err=proc.communicate(input=payload,timeout=max(1,min(20,float(ocr_timeout))))
            except subprocess.TimeoutExpired:
                timed_out=True
                try: os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError: pass
                try: out,err=proc.communicate(timeout=1)
                except Exception: out=b''
            elapsed_ms=round((time.monotonic()-started)*1000)
            if not timed_out and proc.returncode==0:
                lines=out.decode('utf-8','replace').splitlines()
                grouped={}
                for line in lines[1:]:
                    a=line.split('\t')
                    if len(a)<12 or not a[11].strip(): continue
                    try:
                        block,par,row=map(int,a[2:5]); x,y,w,h=map(int,a[6:10]); conf=float(a[10])
                        if conf<15: continue
                        key=(block,par,row); item=grouped.setdefault(key,{'parts':[],'left':x,'top':y,'right':x+w,'bottom':y+h,'confidence':[]})
                        word_boxes.append({'text':a[11].strip(),'x':offset_x+x+w//2,'y':offset_y+y+h//2,'box':[offset_x+x,offset_y+y,w,h],'confidence':round(conf)})
                        item['parts'].append(a[11].strip()); item['left']=min(item['left'],x); item['top']=min(item['top'],y); item['right']=max(item['right'],x+w); item['bottom']=max(item['bottom'],y+h); item['confidence'].append(conf)
                    except Exception: pass
                for item in grouped.values():
                    x=round((item['left']+item['right'])/(2*ocr_scale)); y=round((item['top']+item['bottom'])/(2*ocr_scale))
                    left=round(item['left']/ocr_scale); top=round(item['top']/ocr_scale); bw=round((item['right']-item['left'])/ocr_scale); bh=round((item['bottom']-item['top'])/ocr_scale)
                    texts.append({'text':' '.join(item['parts'])[:100],'x':offset_x+x,'y':offset_y+y,'confidence':round(sum(item['confidence'])/len(item['confidence'])),'box':[offset_x+left,offset_y+top,bw,bh]})
                texts.sort(key=lambda item:(item['y'],item['x']))
            elif not timed_out:
                # OCR engine failure is also non-fatal; return the image.
                timed_out=True
        def _fold_label(value):
            value=str(value or '').translate(str.maketrans({'ł':'l','Ł':'l'})).lower()
            return ''.join(ch for ch in unicodedata.normalize('NFKD',value) if not unicodedata.combining(ch))
        matches=[]
        if find:
            needle=_fold_label(find)
            if needle:
                for source,items in (('word',word_boxes),('text',texts)):
                    for item in items:
                        if needle in _fold_label(item.get('text','')):
                            matches.append({'source':source,'text':item.get('text',''),'x':int(item.get('x',0)),'y':int(item.get('y',0)),'box':item.get('box')})
        if timed_out:
            saved=save_image(True)
            return {'ok':True,'ocr_timed_out':True,'warning':'OCR przekroczył limit lub nie zakończył poprawnie pracy na tym ekranie. Zapisano zrzut z siatką współrzędnych.','display':self.display,'resolution':[self.width,self.height],'windows':windows,'texts':[],'word_boxes':[],'matches':matches,'screenshot_path':saved,'ocr_elapsed_ms':elapsed_ms,'target_window':target_window,'hint':f'OCR przekroczył limit na tym gęstym ekranie — zapisałem zrzut z siatką współrzędnych w {saved}. Możesz odczytać go narzędziem Vision / obrazem albo wywołać inspect_screen z zawężonym region lub ocr=false.'}
        return {'ok':True,'ocr_timed_out':False,'texts':texts[:200],'word_boxes':word_boxes[:500],'matches':matches[:100],'windows':windows,'display':self.display,'resolution':[self.width,self.height],'width':rw,'height':rh,'sha256':frame['sha256'],'screenshot_path':path,'ocr_elapsed_ms':elapsed_ms,'target_window':target_window}

    def _action(self,fn): self._require(); self._display_call(lambda d:(fn(d),self._x.XFlush(d),self._x.XSync(d,0)))
    def move(self,x,y):
        self._coords(x,y); self._action(lambda d:self._xtst.XTestFakeMotionEvent(d,-1,int(x),int(y),0)); return {'ok':True}
    def _coords(self,x,y):
        self._require()
        if not (0<=int(x)<self.width and 0<=int(y)<self.height): raise VirtualDesktopError('Współrzędne poza granicami wirtualnego ekranu.')
    def _frame_hash(self):
        return self.capture_frame(quality=65)['sha256']
    def _interaction_result(self,before):
        time.sleep(.13)
        after=self._frame_hash()
        return {'ok':True,'screen_changed':before!=after,'sha256_before':before,'sha256_after':after}
    def click(self,x,y,button='left',clicks=1):
        self._coords(x,y); b={'left':1,'middle':2,'right':3}.get(button)
        if b is None: raise VirtualDesktopError('Nieobsługiwany przycisk myszy.')
        before=self._frame_hash()
        windows=self.list_windows(touch=False)
        target=next((w for w in windows if w['x']<=int(x)<w['x']+w['width'] and w['y']<=int(y)<w['y']+w['height']),None)
        focus_id=target['id'] if target else self._active_window_id()
        if focus_id:
            try: self._activate_window(focus_id)
            except Exception: pass
        def send(d):
            self._xtst.XTestFakeMotionEvent(d,-1,int(x),int(y),0)
            self._x.XFlush(d); time.sleep(.04)
            for _ in range(max(1,min(3,int(clicks)))):
                self._xtst.XTestFakeButtonEvent(d,b,1,0)
                self._x.XFlush(d); time.sleep(.06)
                self._xtst.XTestFakeButtonEvent(d,b,0,0)
                self._x.XFlush(d); time.sleep(.04)
            self._x.XSync(d,0)
        self._action(send)
        if focus_id: self._focused_window_id=focus_id
        return self._interaction_result(before)
    def drag(self,x1,y1,x2,y2):
        self._coords(x1,y1); self._coords(x2,y2)
        def f(d): self._xtst.XTestFakeMotionEvent(d,-1,int(x1),int(y1),0); self._xtst.XTestFakeButtonEvent(d,1,1,0); self._xtst.XTestFakeMotionEvent(d,-1,int(x2),int(y2),0); self._xtst.XTestFakeButtonEvent(d,1,0,0)
        self._action(f); return {'ok':True}
    def scroll(self,x,y,delta_y):
        self._coords(x,y); b=4 if int(delta_y)<0 else 5
        def f(d):
            self._xtst.XTestFakeMotionEvent(d,-1,int(x),int(y),0)
            for _ in range(min(20,abs(int(delta_y)))): self._xtst.XTestFakeButtonEvent(d,b,1,0); self._xtst.XTestFakeButtonEvent(d,b,0,0)
        self._action(f); return {'ok':True}
    def press_key(self,key):
        self._require(); aliases={'Return':0xff0d,'Escape':0xff1b,'Tab':0xff09,'BackSpace':0xff08,'Up':0xff52,'Down':0xff54,'Left':0xff51,'Right':0xff53,'Delete':0xffff,'Home':0xff50,'End':0xff57,'space':0x20}
        parts=str(key).split('+'); mods={'ctrl':0xffe3,'alt':0xffe9,'shift':0xffe1,'super':0xffeb}
        if len(parts)>3: raise VirtualDesktopError('Nieobsługiwany skrót klawiszowy.')
        before=self._frame_hash()
        active=self._active_window_id()
        if active:
            try: self._activate_window(active)
            except Exception: pass
        def f(d):
            codes=[]
            for m in parts[:-1]:
                c=self._x.XKeysymToKeycode(d,mods.get(m.lower(),0))
                if not c: raise VirtualDesktopError('Nieznany modyfikator klawisza.')
                codes.append(c)
            sym=aliases[parts[-1]] if parts[-1] in aliases else (ord(parts[-1]) if len(parts[-1])==1 else 0)
            if parts[-1].startswith('F') and parts[-1][1:].isdigit(): sym=0xffbd+int(parts[-1][1:])
            c=self._x.XKeysymToKeycode(d,sym)
            if not c: raise VirtualDesktopError('Nieobsługiwany klawisz.')
            for m in codes: self._xtst.XTestFakeKeyEvent(d,m,1,0)
            self._xtst.XTestFakeKeyEvent(d,c,1,0); self._x.XFlush(d); time.sleep(.05)
            self._xtst.XTestFakeKeyEvent(d,c,0,0)
            for m in reversed(codes): self._xtst.XTestFakeKeyEvent(d,m,0,0)
            self._x.XFlush(d); time.sleep(.04)
        self._action(f)
        return self._interaction_result(before)
    def type_text(self,text):
        self._require()
        if not isinstance(text,str) or len(text)>4000: raise VirtualDesktopError('Tekst musi mieć maksymalnie 4000 znaków.')
        def f(d):
            shift=self._x.XKeysymToKeycode(d,0xffe1); ctrl=self._x.XKeysymToKeycode(d,0xffe3)
            def tap(sym, shifted=False):
                code=self._x.XKeysymToKeycode(d,sym)
                if not code: raise VirtualDesktopError('Nieobsługiwany znak w aktualnym układzie X11.')
                if shifted: self._xtst.XTestFakeKeyEvent(d,shift,1,0)
                self._xtst.XTestFakeKeyEvent(d,code,1,0); self._xtst.XTestFakeKeyEvent(d,code,0,0)
                if shifted: self._xtst.XTestFakeKeyEvent(d,shift,0,0)
            for ch in text:
                cp=ord(ch)
                if cp<128: tap(cp,ch.isalpha() and ch.isupper()); continue
                # GTK/Qt Unicode input: Ctrl+Shift+U, hexadecimal code point, Return.
                self._xtst.XTestFakeKeyEvent(d,ctrl,1,0); self._xtst.XTestFakeKeyEvent(d,shift,1,0); tap(ord('u'))
                self._x.XFlush(d); self._x.XSync(d,0); time.sleep(.015)
                self._xtst.XTestFakeKeyEvent(d,shift,0,0); self._xtst.XTestFakeKeyEvent(d,ctrl,0,0)
                for digit in format(cp,'x'):
                    tap(ord(digit)); self._x.XFlush(d); self._x.XSync(d,0); time.sleep(.004)
                tap(0xff0d); self._x.XFlush(d); self._x.XSync(d,0); time.sleep(.01)
        self._action(f)
        return {'ok':True,'characters':len(text)}

_MANAGER=VirtualDesktop()
def get_virtual_desktop(): return _MANAGER

# Opt-in tool: added to Nemo's tool collection only when data/virtual_desktop.json enables it.
try:
    from nanomuse.tools.base import BaseTool
    from nanomuse.schema import RiskLevel, ToolResult
    from typing import ClassVar
    class VirtualDesktopTool(BaseTool):
        name: str = 'virtual_desktop'
        description: str = ('Twój własny, odizolowany ekran GUI to Wirtualny Pulpit X11 (np. DISPLAY=:90), obsługiwany WYŁĄCZNIE przez virtual_desktop. Fizyczny pulpit użytkownika DISPLAY=:0 jest ZAKAZANY dla aplikacji GUI agenta. KAŻDĄ aplikację okienkową (ZAP, edytory, przeglądarki, narzędzia desktopowe) uruchamiaj przez virtual_desktop(action=launch_app); jeśli ekran nie działa, najpierw virtual_desktop(action=start). NIGDY nie uruchamiaj GUI przez shell. Akcje: status, start, stop, launch_app, list_windows, focus_window, close_window, inspect_screen, click, drag, scroll, type_text, press_key. inspect_screen domyślnie używa pol+eng; parametr find wyszukuje etykiety bez rozróżniania wielkości liter i polskich znaków; window_id NIE przycina zrzutu (popupy menu mogą wystawać poza okno), a region=[x,y,width,height] przycina tylko jawnie. Dla małych ikon użyj ocr=false, grid=true. Po kliknięciu/klawiszu sprawdzaj screen_changed i hashe; menu rozwijane i zakładki klikaj na podstawie word_boxes (indywidualne słowa), nie środka zbiorczego boxa texts; po kliknięciu sprawdzaj screen_changed i wykonaj inspect_screen. Nie używaj fizycznego :0. Nie steruj, gdy użytkownik przejął kontrolę.')
        parameters: ClassVar[dict] = {'type':'object','properties':{'action':{'type':'string','enum':['status','start','stop','launch_app','list_windows','focus_window','close_window','inspect_screen','click','drag','scroll','type_text','press_key']},'command':{'type':'string'},'args':{'type':'array','items':{'type':'string'}},'window_id':{'type':'string'},'x':{'type':'integer'},'y':{'type':'integer'},'x1':{'type':'integer'},'y1':{'type':'integer'},'x2':{'type':'integer'},'y2':{'type':'integer'},'delta_y':{'type':'integer'},'text':{'type':'string'},'key':{'type':'string'},'width':{'type':'integer'},'height':{'type':'integer'},'ocr':{'type':'boolean','default':True},'grid':{'type':'boolean','default':False},'region':{'oneOf':[{'type':'array','items':{'type':'integer'},'minItems':4,'maxItems':4},{'type':'object','properties':{'x':{'type':'integer'},'y':{'type':'integer'},'width':{'type':'integer'},'height':{'type':'integer'}},'required':['x','y','width','height']}]},'ocr_lang':{'type':'string','enum':['eng','pol','pol+eng'],'default':'pol+eng'},'ocr_timeout':{'type':'number','maximum':20},'find':{'type':'string'}},'required':['action']}
        risk: RiskLevel = RiskLevel.MODERATE
        workspace: Path
        def __init__(self, workspace, **kwargs): super().__init__(workspace=Path(workspace).resolve(), **kwargs)
        async def execute(self,action='',**kw):
            import asyncio
            m=get_virtual_desktop()
            try:
                if action=='status':
                    state=await asyncio.to_thread(m.status); state['note']='To jest Twój izolowany pulpit. Uruchamiaj aplikacje GUI przez virtual_desktop(action=launch_app), nigdy na fizycznym :0.' if state.get('running') else 'Uruchom własny ekran przez virtual_desktop(action=start). Nigdy nie używaj fizycznego :0.'
                    return ToolResult(output=str(state))
                # Resolve the shared config from the actual session workspace ancestry.
                # Session workspaces can be nested differently after restore/branching.
                candidates=[self.workspace,*self.workspace.parents]
                config_path=next((base/'data'/'virtual_desktop.json' for base in candidates if (base/'data'/'virtual_desktop.json').is_file()),None)
                if config_path is None:
                    base=self.workspace.parent.parent if self.workspace.parent.name=='workspace' else self.workspace.parent
                    config_path=base/'data'/'virtual_desktop.json'
                try: enabled=bool(json.loads(config_path.read_text(encoding='utf-8')).get('enabled',False))
                except Exception: enabled=False
                if not enabled: return ToolResult.fail('Dostęp agenta do Wirtualnego pulpitu jest wyłączony. Włącz go: Ustawienia → Aplikacja → Wirtualny pulpit X11 (Xvfb) → Włącz dla agenta + Zapisz pulpit.')
                if m.human_control: return ToolResult.fail('Użytkownik przejął kontrolę nad Wirtualnym pulpitem. Poczekaj na oddanie kontroli.')
                if action in {'focus_window','close_window','inspect_screen','click','drag','scroll','type_text','press_key'}:
                    windows=await asyncio.to_thread(m.list_windows)
                    protected=('terminal','thunar','nemo','nautilus','pcmanfm','dolphin','konsole','xterm','mate-terminal','gnome-terminal')
                    if any(any(token in (str(w.get('class',''))+' '+str(w.get('title',''))).lower() for token in protected) for w in windows):
                        return ToolResult.fail('Agent nie steruje terminalem ani menedżerem plików. Zamknij je lub przejmij kontrolę w panelu Pulpit.')
                if action=='start': return ToolResult(output=str(await asyncio.to_thread(m.start,kw.get('width',1280),kw.get('height',720))))
                if action=='stop': return ToolResult(output=str(await asyncio.to_thread(m.stop)))
                if action=='launch_app':
                    command=kw.get('command','')
                    if str(command).lower() in {'xfce4-terminal','xterm','gnome-terminal','konsole','mate-terminal','thunar','nemo','nautilus','pcmanfm','dolphin'}: return ToolResult.fail('Agent nie uruchamia terminala ani menedżera plików. Uruchom je ręcznie w panelu Pulpit.')
                    m.workspace=self.workspace
                    result=await asyncio.to_thread(m.launch_app,command,kw.get('args',[]))
                elif action=='list_windows': result=await asyncio.to_thread(m.list_windows)
                elif action=='focus_window': result=await asyncio.to_thread(m.focus_window,kw.get('window_id'))
                elif action=='close_window': result=await asyncio.to_thread(m.close_window,kw.get('window_id'))
                elif action=='inspect_screen':
                    m.workspace=self.workspace
                    result=await asyncio.to_thread(m.inspect_screen,kw.get('ocr',True),kw.get('grid',False),None,kw.get('region'),kw.get('window_id'),kw.get('ocr_lang','pol+eng'),kw.get('ocr_timeout',20),kw.get('find'))
                elif action=='click': result=await asyncio.to_thread(m.click,kw.get('x'),kw.get('y'))
                elif action=='drag': result=await asyncio.to_thread(m.drag,kw.get('x1'),kw.get('y1'),kw.get('x2'),kw.get('y2'))
                elif action=='scroll': result=await asyncio.to_thread(m.scroll,kw.get('x'),kw.get('y'),kw.get('delta_y',1))
                elif action=='type_text': result=await asyncio.to_thread(m.type_text,kw.get('text',''))
                elif action=='press_key': result=await asyncio.to_thread(m.press_key,kw.get('key',''))
                else: return ToolResult.fail('Nieznana akcja Wirtualnego pulpitu.')
                return ToolResult(output=str(result))
            except Exception as exc: return ToolResult.fail(f'Wirtualny pulpit: {type(exc).__name__}: {exc}')
except Exception:
    VirtualDesktopTool = None
