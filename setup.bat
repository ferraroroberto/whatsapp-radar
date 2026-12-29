@echo off
chcp 65001 >nul
REM ============================================================================
REM  SETUP - one-shot installer for a fresh clone
REM ----------------------------------------------------------------------------
REM  1. Creates .venv (if missing).
REM  2. Installs runtime + dev deps.
REM  3. Generates the PWA icons.
REM  After this runs once, `tray.bat` is enough for day-to-day use.
REM ============================================================================

setlocal
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%" || exit /b 1

set "VENV_PY=%SCRIPT_DIR%.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [1/3] Creating .venv...
    python -m venv .venv || exit /b 1
)

echo [2/3] Installing Python requirements...
"%VENV_PY%" -m pip install --upgrade pip || exit /b 1
"%VENV_PY%" -m pip install -r requirements.txt -r requirements-dev.txt || exit /b 1

echo [3/3] Generating PWA icons...
set "SCAFFOLD_DIR=%PROJECT_SCAFFOLDING_DIR%"
if "%SCAFFOLD_DIR%"=="" if exist "%USERPROFILE%\.fleet\root\project-scaffolding\scripts\brand_gen.py" set "SCAFFOLD_DIR=%USERPROFILE%\.fleet\root\project-scaffolding"
REM machine-path-exempt: fallback for a machine without the fleet root link yet
REM user-path-exempt: the same declared fallback
if "%SCAFFOLD_DIR%"=="" set "SCAFFOLD_DIR=E:\automation\project-scaffolding"
if exist "%SCAFFOLD_DIR%\scripts\brand_gen.py" (
    "%VENV_PY%" scripts\gen_icons.py || exit /b 1
) else (
    echo   Skipping: no project-scaffolding checkout at "%SCAFFOLD_DIR%".
    echo   Icons are already committed, so this is a no-op for a fresh clone;
    echo   set PROJECT_SCAFFOLDING_DIR and run scripts\gen_icons.py yourself
    echo   only if the brand changes.
)

echo.
echo ============================================================================
echo  Setup complete. Start the tray with:  tray.bat
echo  Or run the webapp standalone:        scripts\webapp.bat
echo ============================================================================
exit /b 0
