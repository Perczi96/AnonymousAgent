@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "URL_FILE=%~dp0data\ready_url.txt"
if exist "%URL_FILE%" del /f /q "%URL_FILE%" >nul 2>&1

set "ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER=1"
rem Dostęp z telefonu / innego urządzenia w tej samej sieci LAN (reguła firewalla: "Anonymous Agent LAN")

rem Sprawdz czy serwer juz dziala (sprawdz runtime.json i port)
set "RUNTIME_JSON=%~dp0data\runtime.json"
powershell -NoProfile -WindowStyle Hidden -Command "& { [System.Net.ServicePointManager]::ServerCertificateValidationCallback = {$true}; if (Test-Path '%RUNTIME_JSON%') { $j = Get-Content '%RUNTIME_JSON%' | ConvertFrom-Json; $port = $j.port; try { $resp = Invoke-WebRequest -Uri ($j.url.TrimEnd('/')+'/api/health') -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop; if ($resp.StatusCode -eq 200) { Write-Output ('EXISTS:'+$port+':'+$j.url); exit 0 } } catch { } }; exit 1 }" 2>nul | findstr /r "^EXISTS:" >nul
if %ERRORLEVEL% EQU 0 (
  for /f "tokens=2* delims=:" %%A in ('powershell -NoProfile -WindowStyle Hidden -Command "& { if (Test-Path '%RUNTIME_JSON%') { $j = Get-Content '%RUNTIME_JSON%' | ConvertFrom-Json; Write-Output ('EXISTS:'+$j.port+':'+$j.url) } }"') do (
    echo Serwer juz dziala na porcie %%A.
    echo Adres: %%B
    set "APP_URL=%%B"
    goto open_browser_existing
  )
)

rem Uruchom serwer w tle przez PowerShell (pełne odczepienie procesu)
if exist ".venv\Scripts\pythonw.exe" (
  powershell -NoProfile -WindowStyle Hidden -Command "Start-Process '.venv\Scripts\pythonw.exe' -ArgumentList '-m app.main' -WorkingDirectory '%~dp0'"
) else if exist ".venv\Scripts\python.exe" (
  powershell -NoProfile -WindowStyle Hidden -Command "Start-Process '.venv\Scripts\python.exe' -ArgumentList '-m app.main' -WorkingDirectory '%~dp0'"
) else (
  echo Nie znaleziono srodowiska .venv. Uruchom najpierw instalacje.
  pause
  exit /b 1
)

rem Czekaj do 45 sekund, az aplikacja zapisze ready_url.txt
set /a TRIES=0
:wait_loop
if exist "%URL_FILE%" goto read_url
set /a TRIES+=1
if %TRIES% GEQ 45 goto fallback_url
if %TRIES% EQU 1 echo Uruchamianie serwera...
if %TRIES% EQU 10 echo Serwer wciaz startuje...
if %TRIES% EQU 20 echo To moze chwile potrwac...
if %TRIES% EQU 30 echo Prawie gotowe...
timeout /t 1 /nobreak >nul
goto wait_loop

:read_url
set "APP_URL="
for /f "usebackq delims=" %%A in ("%URL_FILE%") do (
  if not defined APP_URL set "APP_URL=%%A"
)
if defined APP_URL goto open_browser

:fallback_url
set "APP_URL="
if exist "%~dp0data\runtime.json" (
  rem Use PowerShell to parse JSON correctly
  for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "& { $j = Get-Content '%~dp0data\runtime.json' | ConvertFrom-Json; Write-Output $j.url }"`) do (
    if not defined APP_URL set "APP_URL=%%A"
  )
)
if not defined APP_URL (
  for /f "usebackq tokens=2 delims= " %%A in (`findstr /r /c:"URL: http" "%~dp0data\app.log"`) do (
    set "APP_URL=%%A"
  )
)
if not defined APP_URL goto done

:open_browser_existing
rem Serwer juz dziala - tylko otworz Chrome z CDP
timeout /t 1 /nobreak >nul
set "CHROME_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"

if defined CHROME_EXE (
  start "" "%CHROME_EXE%" --remote-debugging-port=9222 --user-data-dir="%~dp0data\chrome-agent-profile" --no-first-run --no-default-browser-check "%APP_URL%"
) else (
  start "" explorer.exe "%APP_URL%"
)
goto done

:open_browser

rem Mala pauza na spadek obciazenia CPU/RAM po starcie Uvicorna
timeout /t 1 /nobreak >nul

set "CHROME_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"

if defined CHROME_EXE (
  start "" "%CHROME_EXE%" --remote-debugging-port=9222 --user-data-dir="%~dp0data\chrome-agent-profile" --no-first-run --no-default-browser-check "%APP_URL%"
) else (
  start "" explorer.exe "%APP_URL%"
)

:done
rem Pokaz adres LAN (dla telefonu), jesli serwer nasluchuje na 0.0.0.0
if exist "%~dp0data\lan_url.txt" (
  for /f "usebackq delims=" %%A in ("%~dp0data\lan_url.txt") do (
    echo.
    echo ==========================================
    echo  Serwer dziala.
    echo  Z tego komputera:  %APP_URL%
    echo  Z telefonu (LAN):  %%A
    echo ==========================================
  )
)
endlocal
exit /b 0
