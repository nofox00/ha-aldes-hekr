@echo off
setlocal
title Aldes / Hekr cmdId probe
cd /d "%~dp0"

where python >nul 2>nul
if not errorlevel 1 goto runpy
where py >nul 2>nul
if not errorlevel 1 goto runpy3
goto nopython

:runpy
python "%~dp0aldes_cmd_probe.py"
goto done

:runpy3
py -3 "%~dp0aldes_cmd_probe.py"
goto done

:nopython
echo.
echo   Python not found.
echo   Install Python 3.7+ from python.org and tick "Add Python to PATH".
echo.
pause

:done
echo.
pause
endlocal
