#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# Pick Python from Linux venv (preferred), then generic venv, then system python3
if [ -x "$DIR/.venv_linux/bin/python" ]; then
  PY="$DIR/.venv_linux/bin/python"
elif [ -x "$DIR/.venv/bin/python" ]; then
  PY="$DIR/.venv/bin/python"
else
  PY="python3"
fi

export ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER=0

# Keep the selected browser path in this shell across update restarts (exit 42).
restart_count=0
while true; do
  if "$PY" -m app.main; then rc=0; else rc=$?; fi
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
