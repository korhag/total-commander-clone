@echo off
setlocal EnableExtensions
cd /d "%~dp0.."

rem Manual GitHub update. The Python helper checks korhag/waypane on main,
rem protects local changes, and verifies the staged build before installing.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -E scripts\rebuild_windows.py --mode remote --restart
) else (
    py -3 -E scripts\rebuild_windows.py --mode remote --restart
)
exit /b %errorlevel%
