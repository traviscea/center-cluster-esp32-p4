@echo off
rem Double-click this file to set up, build and flash the gauge cluster on Windows.
setlocal
cd /d "%~dp0"
title Gauge Cluster Setup

if exist "%ProgramFiles%\Git\cmd\git.exe" set "PATH=%PATH%;%ProgramFiles%\Git\cmd"

call :find_python
if defined PY goto have_python
echo Python was not found. It is needed to build the project.
where winget >nul 2>nul
if errorlevel 1 goto manual_python
echo Windows will now install Python 3.12 from python.org.
winget install --exact --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :find_python
if defined PY goto have_python

:manual_python
echo.
echo Install Python 3.12 from https://www.python.org/downloads/
echo Tick "Add python.exe to PATH" in the installer, then run this file again.
pause
exit /b 1

:have_python
where git >nul 2>nul
if not errorlevel 1 goto run
where winget >nul 2>nul
if errorlevel 1 goto run
echo Git was not found. Windows will now install it.
winget install --exact --id Git.Git --accept-package-agreements --accept-source-agreements
if exist "%ProgramFiles%\Git\cmd\git.exe" set "PATH=%PATH%;%ProgramFiles%\Git\cmd"

:run
%PY% "scripts\setup_wizard.py" %*
set "RESULT=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %RESULT%

:find_python
set "PY="
for %%V in (3.12 3.13 3.11 3.10) do if not defined PY call :try_python py -%%V
if not defined PY if exist "%LocalAppData%\Programs\Python\Python312\python.exe" call :try_python "%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PY call :try_python python
if not defined PY call :try_python py -3
exit /b 0

:try_python
%* -c "import sys; sys.exit(sys.version_info[:2] < (3, 9))" >nul 2>nul
if not errorlevel 1 set PY=%*
exit /b 0
