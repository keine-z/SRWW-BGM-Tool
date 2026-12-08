@echo off
rem ASCII-only bat (safe under any codepage). Entry script: run_tool.py
cd /d "%~dp0"

rem Use the real windowless pythonw.exe that lives next to the real python.exe.
set "PYW="
set "PYP="
for /f "usebackq delims=" %%i in (`python -c "import sys;print(sys.executable)" 2^>nul`) do set "PYP=%%~dpi"
if defined PYP if exist "%PYP%pythonw.exe" set "PYW=%PYP%pythonw.exe"

if defined PYW (
    start "SRWW BGM Tool" "%PYW%" "run_tool.py"
    exit /b 0
)

rem Fallbacks: official windowless launcher, then console python.
where pyw >nul 2>nul
if not errorlevel 1 (
    start "SRWW BGM Tool" pyw -3 "run_tool.py"
    exit /b 0
)
start "SRWW BGM Tool" python "run_tool.py"
exit /b 0
