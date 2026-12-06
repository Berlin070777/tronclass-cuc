@echo off
rem ===========================================================
rem  tronclass-picker launcher for Windows
rem  Keep this file ASCII-only: cmd.exe parses .bat with the GBK
rem  code page, so Chinese text here would break into garbage
rem  commands. All Chinese output comes from Python.
rem
rem  First run sets up .venv + Playwright, then serves the panel.
rem  Already set up: it just starts the service.
rem  Set TRONCLASS_NO_BROWSER=1 to run without opening a browser.
rem  Set TRONCLASS_SKIP_BOOTSTRAP=1 to skip the setup check.
rem ===========================================================
chcp 65001 >nul 2>nul
setlocal
cd /d "%~dp0"

set PYEXE=python
where python >nul 2>nul
if not errorlevel 1 goto :checkver
set PYEXE=py -3
where py >nul 2>nul
if not errorlevel 1 goto :checkver
goto :nopython

:checkver
%PYEXE% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 goto :havepython
rem "where python" may hit the Microsoft Store stub; try the launcher once
if /i "%PYEXE%"=="py -3" goto :oldpython
set PYEXE=py -3
where py >nul 2>nul
if errorlevel 1 goto :oldpython
goto :checkver

:havepython

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if "%TRONCLASS_SKIP_BOOTSTRAP%"=="1" goto :run

rem Idempotent setup: .venv, Playwright, config.json, MCP configs
if "%TRONCLASS_NO_BROWSER%"=="1" (
    %PYEXE% -m tronclass_picker bootstrap --quiet
) else (
    %PYEXE% -m tronclass_picker bootstrap
)
if errorlevel 1 goto :bootfail

:run
if not exist ".venv\Scripts\python.exe" goto :noboot

if "%TRONCLASS_NO_BROWSER%"=="1" (
    .venv\Scripts\python.exe -m tronclass_picker --no-scan --no-browser %*
) else (
    .venv\Scripts\python.exe -m tronclass_picker --no-scan %*
)
set RC=%errorlevel%
echo.
pause
endlocal & exit /b %RC%

:noboot
echo.
echo   [ERROR] .venv was not created. Run this file again, or:
echo     python -m tronclass_picker bootstrap
echo.
pause
exit /b 125

:bootfail
echo.
echo   [ERROR] Setup failed. Check the messages above.
echo   You can retry with:  python -m tronclass_picker bootstrap
echo.
pause
exit /b 124

:nopython
echo.
echo   [ERROR] Python was not found in PATH.
echo.
echo   Install Python 3.10 or newer from https://www.python.org/downloads/
echo   and tick "Add python.exe to PATH" in the installer, then start
echo   this file again.
echo.
pause
exit /b 127

:oldpython
echo.
echo   [ERROR] Python 3.10 or newer is required.
echo.
echo   Run this to see the version in use:  %PYEXE% --version
echo.
pause
exit /b 126
