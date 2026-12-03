@echo off
setlocal
rem TurboLink launcher: first run creates its own Python environment (short path, so libtorrent's DLL loads).
set "TLV=%LOCALAPPDATA%\TurboLink\venv"
if not exist "%TLV%\Scripts\python.exe" (
  echo First run: setting up TurboLink ^(one time, ~10 MB^)...
  python -m venv "%TLV%" || (echo Python 3.10+ is required: https://www.python.org/downloads/ & exit /b 1)
  "%TLV%\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check libtorrent==2.1.3 || exit /b 1
)
"%TLV%\Scripts\python.exe" -I "%~dp0turbolink.py" %*
