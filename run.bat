@echo off
cd /d "%~dp0"
echo Checking Web Push dependency (pywebpush)...
python -c "import pywebpush" 2>nul
if errorlevel 1 (
    echo Installing pywebpush for background Web Push notifications...
    python -m pip install -r requirements.txt
)
echo.
echo Starting VTU Stipend Radar PWA...
echo Open http://localhost:8080 in Chrome/Edge to use or install the app.
echo Press Ctrl+C to stop.
echo.
python server.py
pause
