@echo off
rem Builds VoiceSearch.exe on this PC. Double-click to run. Takes a few minutes.
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Get it from python.org and tick "Add Python to PATH" in the installer.
  pause
  exit /b 1
)
echo Setting up (this downloads about 500 MB the first time)...
python -m venv .venv || goto :failed
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip >nul
python install.py --build || goto :failed
echo Building the app...
pyinstaller VoiceSearch.spec --noconfirm || goto :failed
echo.
echo Done! Open the dist\VoiceSearch folder and double-click VoiceSearch.exe.
echo You can move that whole folder anywhere, e.g. into Documents.
explorer dist\VoiceSearch
pause
exit /b 0

:failed
echo.
echo Something went wrong. Scroll up to see the error.
pause
exit /b 1
