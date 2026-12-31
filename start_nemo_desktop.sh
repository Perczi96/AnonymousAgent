#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PYTHON=""
for candidate in python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys;raise SystemExit(0 if sys.version_info >= (3,11) else 1)' >/dev/null 2>&1; then
    PYTHON="$candidate"
    break
  fi
done
if [[ -z "$PYTHON" ]]; then
  notify-send "Nemo" "Python 3.11+ nie znaleziony." 2>/dev/null || true
  exit 1
fi
if ! "$PYTHON" -c 'import venv' >/dev/null 2>&1; then
  notify-send "Nemo" "Brakuje python3-venv. Zainstaluj pakiet python3-venv." 2>/dev/null || true
  exit 1
fi

if [[ -x "$DIR/.venv_linux/bin/python" ]]; then
  PY="$DIR/.venv_linux/bin/python"
elif [[ -x "$DIR/.venv/bin/python" ]]; then
  PY="$DIR/.venv/bin/python"
else
  "$PYTHON" -m venv "$DIR/.venv"
  PY="$DIR/.venv/bin/python"
fi

if ! "$PY" -c 'import uvicorn, fastapi, httpx, pydantic, cryptography, qrcode, yaml, multipart' >/dev/null 2>&1; then
  "$PY" -m pip install -r "$DIR/requirements.txt" || {
    notify-send "Nemo" "Instalacja zależności nie powiodła się." 2>/dev/null || true
    exit 1
  }
fi

CHROMIUM="$(command -v chromium || command -v chromium-browser || command -v google-chrome || true)"
URL="http://127.0.0.1:8766/?nemo_app=1"
UI_PROFILE="$DIR/data/nemo-ui-profile"
LOG="$DIR/data/nemo-launcher.log"

if [[ -z "$CHROMIUM" ]]; then
  notify-send "Nemo" "Nie znaleziono Chromium/Chrome." 2>/dev/null || true
  exit 1
fi

if ! curl --silent --fail --max-time 1 http://127.0.0.1:8766/api/health >/dev/null 2>&1; then
  mkdir -p "$DIR/data"
  setsid nohup env NEMO_SKIP_BROWSER=1 ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER=0 \
    "$PY" -m app.main >>"$LOG" 2>&1 </dev/null &
fi

ready=0
for _ in $(seq 1 70); do
  if curl --silent --fail --max-time 1 http://127.0.0.1:8766/api/health >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" -ne 1 ]]; then
  notify-send "Nemo" "Serwer nie uruchomił się. Sprawdź data/nemo-launcher.log." 2>/dev/null || true
  exit 1
fi

mkdir -p "$UI_PROFILE"
# Detect the existing Chromium process by the unique UI profile path.
for pid in $(pgrep -u "$(id -u)" -x chromium 2>/dev/null || true); do
  if [[ -r "/proc/$pid/cmdline" ]] && grep -aFq -- "$UI_PROFILE" "/proc/$pid/cmdline"; then
    exit 0
  fi
done

exec "$CHROMIUM" --user-data-dir="$UI_PROFILE" --no-first-run \
  --no-default-browser-check --class=anonymous-agent-nemo-ui \
  --window-size=1280,820 --app="$URL"
