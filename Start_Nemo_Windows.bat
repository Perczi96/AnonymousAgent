@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
echo ========================================
echo  Anonymous Agent - Nemo
echo ========================================
set "PY="
where py >nul 2>nul
if !ERRORLEVEL! EQU 0 (
  py -3 -c "import sys;raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>nul
  if !ERRORLEVEL! EQU 0 set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul
  if !ERRORLEVEL! EQU 0 (
    python -c "import sys;raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>nul
    if !ERRORLEVEL! EQU 0 set "PY=python"
  )
)
if not defined PY (
  echo Python 3.11+ nie znaleziony.
  echo Zainstaluj: winget install Python.Python.3.12
  echo Po instalacji uruchom ponownie ten plik.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo Tworzenie srodowiska...
  %PY% -m venv .venv
  if errorlevel 1 goto error
)
echo Instalowanie / aktualizacja zaleznosci...
.venv\Scripts\python.exe -m pip install --upgrade pip
if errorlevel 1 goto error
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto error
set "ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER=1"
echo Uruchamiam Nemo. Nie zamykaj tego okna, aby widziec logi.
set "RESTARTS=0"
:run_nemo
.venv\Scripts\python.exe -m app.main
set "RC=!ERRORLEVEL!"
if !RC! EQU 42 (
  set /a RESTARTS+=1
  if !RESTARTS! GTR 3 goto restart_limit
  echo Restartowanie Nemo po aktualizacji…
  timeout /t 1 /nobreak >nul
  goto run_nemo
)
if not !RC! EQU 0 goto error

goto end
:restart_limit
echo Zbyt wiele restartow aktualizacyjnych. Zatrzymuje launcher.
set "RC=42"
goto end
:error
echo.
echo Uruchomienie nie powiodlo sie. Sprawdz komunikat powyzej.
pause
:end
endlocal & exit /b %RC%
