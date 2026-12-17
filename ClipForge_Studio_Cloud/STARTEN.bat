@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Bojan Studio
echo ==========================================
echo          CLIPFORGE STUDIO
echo ==========================================
where py >nul 2>nul
if %errorlevel%==0 (set PY=py) else (
  where python >nul 2>nul
  if %errorlevel%==0 (set PY=python) else (
    echo Python wurde nicht gefunden.
    echo Bitte Python von https://www.python.org/downloads/ installieren.
    echo Bei der Installation "Add Python to PATH" aktivieren.
    pause
    exit /b 1
  )
)
echo.
echo Installiere bzw. aktualisiere die benoetigten Pakete...
%PY% -m pip install --upgrade pip
%PY% -m pip install --upgrade -r requirements.txt
if errorlevel 1 (
  echo.
  echo Installation fehlgeschlagen. Pruefe deine Internetverbindung.
  pause
  exit /b 1
)
echo.
echo Starte Bojan. Fenster offen lassen!
%PY% app.py
pause
