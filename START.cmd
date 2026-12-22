@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 2
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if exist "程序\runtime\python.exe" set "PY=程序\runtime\python.exe"
if not exist "程序\field1211.py" goto incomplete
"%PY%" -B -X utf8 -c "import sys; assert sys.version_info >= (3,11); import numpy, scipy.optimize" || goto missing
if not exist "程序\receiver\pocket_trk.exe" echo 未安装 PocketSDR，现场定位与导航回放不可用。IQ 录制可独立运行。
"%PY%" -B -X utf8 -u "程序\field1211.py" %*
set "rc=%errorlevel%"
goto done
:incomplete
echo 未找到采集程序。请先完整解压整个仓库。
set "rc=2"
goto done
:missing
echo 请按 README.md 配置 Python 环境并安装 requirements.txt 中的依赖。
set "rc=2"
:done
popd
if not "%rc%"=="0" pause
exit /b %rc%
