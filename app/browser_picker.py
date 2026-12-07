"""Small startup chooser for Chromium-family browsers. No third-party dependencies."""
from __future__ import annotations
import os, shutil, sys
from pathlib import Path

_BROWSER_NAMES = {
    "google-chrome": ("google-chrome-stable", "google-chrome", "chrome"),
    "chromium": ("chromium", "chromium-browser"),
    "brave": ("brave-browser", "brave"),
    "edge": ("microsoft-edge", "microsoft-edge-stable", "msedge"),
    "vivaldi": ("vivaldi", "vivaldi-stable"),
}

def _windows_paths():
    bases=[os.environ.get("PROGRAMFILES"),os.environ.get("PROGRAMFILES(X86)"),os.environ.get("LOCALAPPDATA")]
    rels={"google-chrome":["Google/Chrome/Application/chrome.exe"],"chromium":["Chromium/Application/chrome.exe"],"brave":["BraveSoftware/Brave-Browser/Application/brave.exe"],"edge":["Microsoft/Edge/Application/msedge.exe"],"vivaldi":["Vivaldi/Application/vivaldi.exe"]}
    found=[]
    for label, paths in rels.items():
        for base in bases:
            if base:
                for rel in paths:
                    path=Path(base)/rel
                    if path.is_file():found.append((label,str(path)));break
            if any(x[0]==label for x in found):break
    return found

def detect_browsers():
    found=[]
    if os.name=="nt": return _windows_paths()
    for label,names in _BROWSER_NAMES.items():
        for name in names:
            path=shutil.which(name)
            if path and os.path.isfile(path) and os.access(path,os.X_OK):
                found.append((label,path));break
    return found

def _label(name):
    return {"google-chrome":"Google Chrome","chromium":"Chromium","brave":"Brave","edge":"Microsoft Edge","vivaldi":"Vivaldi"}.get(name,name)

def choose_browser(browsers=None):
    """Return executable path; None means cancelled/no selection. Empty list means no detected browser."""
    browsers=detect_browsers() if browsers is None else browsers
    if not browsers:return ""
    if len(browsers)==1:return browsers[0][1]
    if os.name!="nt" and shutil.which("zenity"):
        try:
            args=["zenity","--list","--title=Nemo","--text=W której przeglądarce uruchomić Nemo?","--column=Przeglądarka","--column=Executable","--print-column=2"]
            for name,path in browsers:args.extend([_label(name),path])
            import subprocess
            try:
                out=subprocess.run(args,capture_output=True,text=True,timeout=30)
            except subprocess.TimeoutExpired:
                # Zenity can be left open indefinitely by the user. After the
                # bounded wait, continue startup with the first detected browser
                # instead of opening a second, unbounded Tk dialog.
                return browsers[0][1]
            if out.returncode==0 and out.stdout.strip():
                choice=out.stdout.strip().split("|",1)[-1]
                if any(choice==p for _,p in browsers):return choice
            return None
        except Exception:
            return browsers[0][1]
    try:
        import tkinter as tk
        from tkinter import ttk
        result={"path":None}
        root=tk.Tk();root.title("Anonymous Agent — Nemo");root.resizable(False,False)
        root.geometry("360x150");root.attributes("-topmost",True)
        ttk.Label(root,text="W której przeglądarce uruchomić Nemo?",padding=12).pack()
        selected=tk.StringVar(value=browsers[0][1]); combo=ttk.Combobox(root,state="readonly",values=[_label(n) for n,_ in browsers],width=36)
        combo.current(0);combo.pack(padx=12,pady=5)
        def ok():result["path"]=browsers[combo.current()][1];root.destroy()
        def cancel():root.destroy()
        buttons=ttk.Frame(root);buttons.pack(pady=8);ttk.Button(buttons,text="Uruchom",command=ok).pack(side="left",padx=5);ttk.Button(buttons,text="Anuluj",command=cancel).pack(side="left",padx=5)
        root.protocol("WM_DELETE_WINDOW",cancel);root.mainloop();return result["path"]
    except Exception:
        if sys.stdin.isatty():
            print("W której przeglądarce uruchomić Nemo?")
            for i,(name,path) in enumerate(browsers,1):print(f"[{i}] {_label(name)}")
            try:
                value=input("Wybór (Enter = 1, q = anuluj): ").strip()
                if value.lower()=="q":return None
                idx=int(value or "1")-1
                return browsers[idx][1] if 0<=idx<len(browsers) else None
            except Exception:return None
        # Noninteractive service/session: choose deterministic first detected.
        return browsers[0][1]


def detect_tor_browser():
    """Return Tor Browser launcher path for the agent worker only; never the Nemo UI."""
    if os.name == "nt":
        bases = [Path(os.environ.get("USERPROFILE", "")) / "Desktop" / "Tor Browser" / "Browser" / "firefox.exe",
                 Path(os.environ.get("LOCALAPPDATA", "")) / "Tor Browser" / "Browser" / "firefox.exe"]
        return next((str(p) for p in bases if p.is_file()), None)
    home = Path.home()
    candidates = [home / "tor-browser" / "Browser" / "start-tor-browser",
                  home / ".local/share/torbrowser/tbb/x86_64/tor-browser/Browser/start-tor-browser",
                  Path("/opt/tor-browser/Browser/start-tor-browser"),
                  home / "Desktop/Tor Browser/Browser/start-tor-browser",
                  home / "Pulpit/Tor Browser/Browser/start-tor-browser"]
    for base in (home / "Desktop", home / "Pulpit"):
        try:
            candidates.extend(base.glob("Tor Browser*/Browser/start-tor-browser"))
        except Exception:
            pass
    return next((str(p.resolve()) for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)


def detect_firefox():
    """Find a native Firefox executable for the optional BiDi worker."""
    if os.name == "nt":
        bases = [Path(os.environ.get("PROGRAMFILES", "")) / "Mozilla Firefox/firefox.exe",
                 Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Mozilla Firefox/firefox.exe",
                 Path(os.environ.get("LOCALAPPDATA", "")) / "Mozilla Firefox/firefox.exe"]
        return next((str(p) for p in bases if p.is_file()), None)
    path = shutil.which("firefox") or shutil.which("firefox-esr")
    return path if path and os.path.isfile(path) and os.access(path, os.X_OK) else None
