@echo off
rem Start the overlay with no console window. Use python main.py for --check etc.
setlocal
cd /d "%~dp0"
rem The GPU build of torch lives in its own environment (see README, Graphics card).
if exist "%LOCALAPPDATA%\mira-gpu\Scripts\pythonw.exe" (
    start "" "%LOCALAPPDATA%\mira-gpu\Scripts\pythonw.exe" main.py %*
    exit /b 0
)
if not exist ".venv\Scripts\pythonw.exe" (
    echo The virtual environment is missing: .venv\Scripts\pythonw.exe
    echo Create it from this folder:
    echo     py -3.12 -m venv .venv
    echo     .venv\Scripts\pip install anthropic mss requests Pillow
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" main.py %*
exit /b 0
