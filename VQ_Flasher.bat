@echo off
rem ===================================================================
rem  VQ_Flasher (Nissan VQ40DE, SH7058 ECU) - runs from source (32-bit Python 3).
rem    double-click               -> the window
rem    VQ_Flasher.bat --console   -> the window, plus a console echoing Output
rem    VQ_Flasher.bat --vin       -> command line (any flag; --help lists them)
rem ===================================================================
setlocal
cd /d "%~dp0"

set "PYW=%LocalAppData%\Programs\Python\Python314-32\pythonw.exe"
set "PY=%LocalAppData%\Programs\Python\Python314-32\python.exe"

if "%~1"=="" goto :window
if /i "%~1"=="--console" goto :console
goto :cli

:window
rem No console: the window has its own Output panel.
py -3-32 -c "import sys" >nul 2>&1
if %errorlevel%==0 (
    where pyw >nul 2>&1
    if not errorlevel 1 (
        start "" pyw -3-32 app\gui.py
        goto :eof
    )
    goto :console
)
if exist "%PYW%" (
    start "" "%PYW%" app\gui.py
    goto :eof
)
if exist "%PY%" goto :console
goto :nopython

:console
py -3-32 -c "import sys" >nul 2>&1
if %errorlevel%==0 (
    py -3-32 app\gui.py
    goto :done
)
if exist "%PY%" (
    "%PY%" app\gui.py
    goto :done
)
goto :nopython

:cli
py -3-32 -c "import sys" >nul 2>&1
if %errorlevel%==0 (
    py -3-32 app\gui.py %*
    goto :done
)
if exist "%PY%" (
    "%PY%" app\gui.py %*
    goto :done
)

:nopython
echo.
echo  32-bit Python 3 was not found.
echo  Install it from python.org (Windows installer, 32-bit), then run this again.
echo.

:done
echo.
echo  (finished - press a key to close this window)
pause >nul
endlocal
