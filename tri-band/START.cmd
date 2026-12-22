@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
pushd "%~dp0" || exit /b 1
if not exist "field.py" goto incomplete
if not exist "recorder_ui.py" goto incomplete
if not exist "capture_acceptance.py" goto incomplete
if exist "runtime\python.exe" goto portable
python -c "import sys,struct;sys.exit(not(sys.version_info>=(3,8) and struct.calcsize('P')==8))" >nul 2>nul
if not errorlevel 1 goto usepython
py -3 -c "import sys,struct;sys.exit(not(sys.version_info>=(3,8) and struct.calcsize('P')==8))" >nul 2>nul
if not errorlevel 1 goto usepy
echo Install 64-bit Python 3.8 or newer and add it to PATH.
set "run_rc=1"
goto end
:incomplete
echo Please extract all files first. 请先完整解压整个压缩包，再启动 START.cmd。
set "run_rc=2"
goto end
:portable
"%~dp0runtime\python.exe" -X utf8 -B -u "%~dp0field.py" %*
set "run_rc=%ERRORLEVEL%"
goto end
:usepython
python -B -u "%~dp0field.py" %*
set "run_rc=%ERRORLEVEL%"
goto end
:usepy
py -3 -B -u "%~dp0field.py" %*
set "run_rc=%ERRORLEVEL%"
:end
popd
if "%~1"=="" pause
exit /b %run_rc%
