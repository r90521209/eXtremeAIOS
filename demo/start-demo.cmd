@echo off
rem Double-click launcher of the live demo (XAIOS-347; docs/demo-laptop.md). Keep this file pure ASCII with CRLF.
rem Arguments are passed on to python -m aios.console.demo_start.
rem AIOS_PYTHON: use this interpreter. AIOS_DEMO_NO_PAUSE: do not keep the window open after a failure.
setlocal
chcp 65001 >nul
set "PYTHONPATH=%~dp0..\services"
pushd "%~dp0.."
if defined AIOS_PYTHON goto chosen
if exist "%~dp0..\.venv\Scripts\python.exe" goto venv
where py >nul 2>nul
if not errorlevel 1 goto launcher
python -m aios.console.demo_start %*
goto done
:chosen
"%AIOS_PYTHON%" -m aios.console.demo_start %*
goto done
:venv
rem The MCP servers that claude starts are "python3" from PATH: the virtual environment must come first (README).
set "PATH=%~dp0..\.venv\Scripts;%PATH%"
"%~dp0..\.venv\Scripts\python.exe" -m aios.console.demo_start %*
goto done
:launcher
py -3 -m aios.console.demo_start %*
:done
set "CODE=%ERRORLEVEL%"
popd
if "%CODE%"=="0" exit /b 0
if not defined AIOS_DEMO_NO_PAUSE pause
exit /b %CODE%
