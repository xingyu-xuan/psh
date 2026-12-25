@echo off
rem psh shortcut: no args starts a session from psh.remote.json; other args pass through
setlocal
set "PSH_PY=py"
where py >nul 2>nul || set "PSH_PY=python"
if "%~1"=="" (
  %PSH_PY% -m psh serve --detach
  exit /b %ERRORLEVEL%
)
%PSH_PY% -m psh %*
exit /b %ERRORLEVEL%
