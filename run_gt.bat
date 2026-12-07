@echo off
REM GT Order Automation - one-click runner
REM Drop order files into inbox\pending, then double-click this file.
REM Extra arguments are passed through to main.py, e.g.:  run_gt.bat --no-fill
REM                                                       run_gt.bat --no-gemini --log-level DEBUG

setlocal
cd /d "%~dp0"

REM Pick the Python interpreter (project venv if present, otherwise system Python)
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if exist "venv\Scripts\python.exe" set "PY=venv\Scripts\python.exe"

if "%PY%"=="python" (
    where python >nul 2>nul
    if errorlevel 1 (
        echo Python was not found. Install Python and add it to PATH, then try again.
        pause
        exit /b 1
    )
)

REM Install dependencies once (a marker file avoids re-installing every run)
if not exist ".deps_installed" (
    echo Installing dependencies...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Dependency installation failed.
        pause
        exit /b 1
    )
    echo done> ".deps_installed"
)

echo.
echo Running GT Order Automation...
echo.
"%PY%" main.py %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo Finished successfully.
) else if "%RC%"=="2" (
    echo Finished - some orders need manual review.
) else (
    echo Finished with errors ^(exit code %RC%^). Check output\logs\errors.log
)
pause
exit /b %RC%
