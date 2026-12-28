@echo off
rem Starts Lunos. On the first start it also fetches the official Python runtime from
rem python.org into this folder. Nothing is installed and no admin rights are needed.
setlocal
cd /d "%~dp0"
set "PYVER=3.13.17"

if exist "python\pythonw.exe" goto start

echo First start: downloading Python %PYVER% from python.org ...
if exist python.new rd /s /q python.new
curl.exe -fL -o python.zip "https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-embed-amd64.zip"
if errorlevel 1 goto installed
md python.new
tar.exe -xf python.zip -C python.new
if errorlevel 1 goto installed
del python.zip
ren python.new python
if not exist "python\pythonw.exe" goto failed

:start
start "" "python\pythonw.exe" "%~dp0lunos_windows.py"
exit /b 0

:installed
rem No download (offline, proxy): an installed Python 3.10 or newer does as well.
pythonw.exe -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if errorlevel 1 goto failed
start "" pythonw.exe "%~dp0lunos_windows.py"
exit /b 0

:failed
echo.
echo Python could not be downloaded. Do it by hand:
echo   1. Download https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-embed-amd64.zip
echo   2. Extract it into a folder named "python" next to this file
echo   3. Start Lunos.cmd again
pause
exit /b 1
