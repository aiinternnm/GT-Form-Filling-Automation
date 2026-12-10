@echo off
REM Accuracy scoreboard: scores Python and Gemini on the sample emails in accuracy\samples.
REM   run_accuracy.bat                  all cases (Gemini answers are cached, so repeats are free)
REM   run_accuracy.bat --no-gemini      Python only (instant)
REM   run_accuracy.bat --refresh-gemini ask Gemini again
REM   run_accuracy.bat --add NAME FILE  add new emails as a draft case
setlocal
cd /d "%~dp0"
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if exist "venv\Scripts\python.exe" set "PY=venv\Scripts\python.exe"
"%PY%" accuracy\scoreboard.py %*
echo.
pause
