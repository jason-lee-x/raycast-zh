@echo off
rem Windows launcher for raycast-zh.
setlocal
set "REPO_ROOT=%~dp0.."
where py >nul 2>nul
if %ERRORLEVEL%==0 (
  py -3 "%REPO_ROOT%\scripts\cli.py" %*
) else (
  python "%REPO_ROOT%\scripts\cli.py" %*
)
exit /b %ERRORLEVEL%
