@echo off
setlocal DisableDelayedExpansion
set "PY=D:\shamela-v4-ocr-pro\ext_runtime\python\python.exe"
if not exist "%PY%" exit /b 2
pushd "%~dp0" || exit /b 3
"%PY%" -B -X utf8 -c "import sys,os,runpy;sys.path.insert(0,os.getcwd());runpy.run_path('00_Backup.py',run_name='__main__')"
if errorlevel 1 goto fail
"%PY%" -B -X utf8 -c "import sys,os,runpy;sys.path.insert(0,os.getcwd());runpy.run_path('01_Inspect.py',run_name='__main__')"
if errorlevel 1 goto fail
"%PY%" -B -X utf8 -c "import sys,os,runpy;sys.path.insert(0,os.getcwd());runpy.run_path('02_Purge_Original_Books.py',run_name='__main__')"
if errorlevel 1 goto fail
"%PY%" -B -X utf8 -c "import sys,os,runpy;sys.path.insert(0,os.getcwd());runpy.run_path('03_Import_ABLibrary.py',run_name='__main__')"
if errorlevel 1 goto fail
"%PY%" -B -X utf8 -c "import sys,os,runpy;sys.path.insert(0,os.getcwd());runpy.run_path('04_Verify.py',run_name='__main__')"
if errorlevel 1 goto fail
"%PY%" -B -X utf8 -c "import sys,os,runpy;sys.path.insert(0,os.getcwd());runpy.run_path('05_Swap.py',run_name='__main__')"
if errorlevel 1 goto fail
popd
exit /b 0
:fail
popd
exit /b 1
