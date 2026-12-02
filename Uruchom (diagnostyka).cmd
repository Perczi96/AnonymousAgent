@echo off
setlocal
cd /d "%~dp0"
echo Uruchamianie Anonymous Agent (Nemo)...
echo.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m app.main
) else (
  echo Nie znaleziono srodowiska .venv.
)
echo.
echo Jesli pojawil sie blad, skopiuj go i wyslij.
echo Log (jesli istnieje): %~dp0data\app.log
pause
