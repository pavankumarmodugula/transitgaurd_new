@echo off
REM ============================================================
REM  TransitGuard AI - one-click start for Windows (quick-start mode, SQLite)
REM  Double-click this file, or run it from a terminal in this folder.
REM ============================================================
cd /d "%~dp0"
title TransitGuard AI v1.2.0

REM --- warn if another (old) TransitGuard server is already using port 8000
netstat -ano | findstr /R /C:":8000 .*LISTENING" >nul
if %errorlevel%==0 (
  echo.
  echo  !!! Something is already running on port 8000 - probably an OLD TransitGuard window.
  echo  !!! Close every other TransitGuard / uvicorn terminal window, then run this file again.
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  python -m venv .venv || (echo Python not found - install Python 3.12+ and tick "Add to PATH" & pause & exit /b 1)
)
call ".venv\Scripts\activate.bat"

echo Installing / updating packages (first run takes a few minutes)...
python -m pip install --disable-pip-version-check -q -r requirements.txt || (echo Package install failed & pause & exit /b 1)

if not exist ".env" (
  echo Creating .env for quick-start mode ^(SQLite database file^)...
  copy /Y ".env.example" ".env" >nul
  powershell -NoProfile -Command "(Get-Content .env) -replace '^DATABASE_URL=.*','DATABASE_URL=sqlite:///./transitguard.db' | Set-Content .env"
)

echo Preparing database and demo data...
python -m app.seed

echo.
echo ============================================================
echo   TransitGuard AI v1.2.0 is starting from:
echo   %cd%
echo   Open  http://localhost:8000   (press Ctrl+C here to stop)
echo   Check the version at  http://localhost:8000/api/health
echo ============================================================
echo.
python -m uvicorn app.main:app --port 8000
pause
