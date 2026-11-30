#!/usr/bin/env python3
"""Szybkie sprawdzenie dostępnych narzędzi dla Anonymous Agent (Nemo)."""
from __future__ import annotations
import os, shutil, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "narzedzia"
BIN_DIR = TOOLS_DIR / "bin"
VENV_BIN = ROOT / (".venv/Scripts" if os.name == "nt" else ".venv_linux/bin")
PY_TOOLS = TOOLS_DIR / "packages" / "python"
if PY_TOOLS.exists():
    sys.path.insert(0, str(PY_TOOLS))
    for package_dir in PY_TOOLS.iterdir():
        if package_dir.is_dir():
            sys.path.insert(0, str(package_dir))

SYSTEM_CMDS = [
    "python3", "pip", "git", "curl", "wget", "jq", "rg", "fdfind",
    "chromium", "google-chrome-stable", "node", "npm", "go", "cargo",
    "nmap", "ffmpeg",
]
PY_PACKAGES = [
    "requests", "beautifulsoup4", "bs4", "lxml", "readability",
    "ruff", "playwright", "pillow", "aiohttp", "httpx",
]

def has_cmd(name: str) -> str:
    venv_candidate = VENV_BIN / name
    if os.name == "nt":
        venv_candidate = VENV_BIN / (name + ".exe" if not Path(name).suffix else name)
    if venv_candidate.exists() and os.access(venv_candidate, os.X_OK):
        return str(venv_candidate)
    p = shutil.which(name)
    if p:
        return p
    # also check narzedzia/bin
    cand = BIN_DIR / name
    if cand.exists() and os.access(cand, os.X_OK):
        return str(cand)
    return ""

def has_py(pkg: str) -> bool:
    try:
        __import__(pkg if pkg != "beautifulsoup4" else "bs4")
        return True
    except Exception:
        return False

def main():
    print("== Narzędzia systemowe ==")
    for c in SYSTEM_CMDS:
        p = has_cmd(c)
        print(f"{'OK' if p else 'BRAK':4}  {c:20} {p}")
    # also show anything executable in narzedzia/bin
    if BIN_DIR.exists():
        extras = [p for p in sorted(BIN_DIR.iterdir()) if p.is_file() and os.access(p, os.X_OK)]
        extras = [p for p in extras if p.name not in SYSTEM_CMDS]
        if extras:
            print("\n== Narzędzia w narzedzia/bin ==")
            for p in extras:
                print(f"OK    {p.name:20} {p}")

    print("\n== Pakiety Python (bieżące środowisko) ==")
    for pkg in PY_PACKAGES:
        print(f"{'OK' if has_py(pkg) else 'BRAK':4}  {pkg}")

    print(f"\n== Rejestr narzędzi Nemo ==")
    registry=TOOLS_DIR / "registry.json"
    try:
        import json
        rows=json.loads(registry.read_text(encoding="utf-8")).get("tools",[])
        for item in rows:
            path=Path(item.get("path",""))
            print(f"{'OK' if path.exists() else 'BRAK':4} {item.get('name','?'):24} {item.get('kind','?'):10} {path}")
    except FileNotFoundError:
        print("Rejestr jeszcze nie istnieje.")
    except Exception as e:
        print(f"Błąd odczytu registry: {e}")
    print(f"\n== Folder na dodatkowe narzędzia ==")
    print(f"{TOOLS_DIR}")
    print("Instaluj/pobieraj przez tools_manager; binarki umieszczaj w narzedzia/bin/.")

if __name__ == "__main__":
    main()
