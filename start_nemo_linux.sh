#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
echo "========================================"
echo " Anonymous Agent - Nemo"
echo "========================================"
PYTHON=""
for candidate in python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys;raise SystemExit(0 if sys.version_info >= (3,11) else 1)' >/dev/null 2>&1; then PYTHON="$candidate"; break; fi
done
if [[ -z "$PYTHON" ]]; then
  echo "Python 3.11+ nie znaleziony. Zainstaluj np.: sudo apt install python3 python3-venv"
  read -r -p "Nacisnij Enter, aby zamknac..." || true
  exit 1
fi
if ! "$PYTHON" -c 'import venv' >/dev/null 2>&1; then
  echo "Brakuje python3-venv. Doinstaluj: sudo apt install python3-venv"
  read -r -p "Nacisnij Enter, aby zamknac..." || true
  exit 1
fi
if [[ "$OSTYPE" == linux* && -x .venv_linux/bin/python ]]; then
  VENV_PY=".venv_linux/bin/python"
  echo "Używam istniejącego środowiska Linux: .venv_linux"
else
  VENV_PY=".venv/bin/python"
  if [[ ! -x "$VENV_PY" ]]; then
    echo "Tworzę .venv..."
    "$PYTHON" -m venv .venv
  fi
fi
if ! "$VENV_PY" -c 'import uvicorn, fastapi, httpx, pydantic, cryptography, qrcode, yaml, multipart' >/dev/null 2>&1; then
  echo "Brak wymaganych bibliotek — instaluję requirements.txt..."
  "$VENV_PY" -m pip install -r requirements.txt || { echo "Instalacja zależności nie powiodła się."; exit 1; }
else
  echo "Zależności są już dostępne; pomijam zbędne pip upgrade/install."
fi
export ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER=1
echo "Uruchamiam Nemo..."
restart_count=0
while true; do
  if "$VENV_PY" -m app.main "$@"; then rc=0; else rc=$?; fi
  if [[ "$rc" -eq 42 ]]; then
    restart_count=$((restart_count+1))
    if [[ "$restart_count" -gt 3 ]]; then
      echo "Zbyt wiele restartow aktualizacyjnych. Zatrzymuje launcher."
      exit 42
    fi
    echo "Restartowanie Nemo po aktualizacji…"
    sleep 1
    continue
  fi
  exit "$rc"
done
