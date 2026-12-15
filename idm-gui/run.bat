@echo off
REM Launch IDM-GUI with the best Python found on this machine.
REM Double-click this file to run the app without touching a terminal.

setlocal EnableDelayedExpansion
cd /d "%~dp0"

REM Reject the Microsoft Store stub: it "succeeds" at launching but has no
REM Python and just pops the Store.
set "PY="

where py >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY=py -3"
)

if not defined PY (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PY (
            echo %%~fI | find /i "WindowsApps" >nul || (
                %%~fI -c "import sys" >nul 2>&1 && set "PY=%%~fI"
            )
        )
    )
)

if not defined PY (
    for %%P in (
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
        "%USERPROFILE%\anaconda3\python.exe"
        "%USERPROFILE%\miniconda3\python.exe"
        "%USERPROFILE%\AppData\Local\anaconda3\python.exe"
        "C:\ProgramData\anaconda3\python.exe"
        "C:\anaconda3\python.exe"
        "D:\anaconda3\python.exe"
    ) do (
        if not defined PY if exist %%P (
            %%~P -c "import sys" >nul 2>&1 && set "PY=%%~fP"
        )
    )
)

REM Last resort: scan each drive root for a "Users\<name>\anaconda3" layout,
REM which covers relocated home folders like D:\Users\name\anaconda3.
if not defined PY (
    for %%D in (C D E F) do (
        if not defined PY if exist "%%D:\Users\%USERNAME%\anaconda3\python.exe" (
            "%%D:\Users\%USERNAME%\anaconda3\python.exe" -c "import sys" >nul 2>&1 && set "PY=%%D:\Users\%USERNAME%\anaconda3\python.exe"
        )
        if not defined PY if exist "%%D:\Users\%USERNAME%\miniconda3\python.exe" (
            "%%D:\Users\%USERNAME%\miniconda3\python.exe" -c "import sys" >nul 2>&1 && set "PY=%%D:\Users\%USERNAME%\miniconda3\python.exe"
        )
    )
)

if not defined PY (
    echo [IDM-GUI] No usable Python found. Install Python 3.10+ from
    echo           https://www.python.org/downloads/ and tick
    echo           "Add python.exe to PATH", then run this file again.
    pause
    exit /b 1
)

REM Check the Qt binding once, so a missing dependency is explained here
REM rather than as a traceback.
%PY% -c "import PyQt5" >nul 2>&1
if errorlevel 1 (
    %PY% -c "import PyQt6" >nul 2>&1
    if errorlevel 1 (
        echo [IDM-GUI] Installing dependencies, please wait...
        %PY% -m pip install -r requirements.txt
        if errorlevel 1 (
            echo [IDM-GUI] Install failed. Try manually:
            echo           %PY% -m pip install PyQt5 cryptography
            pause
            exit /b 1
        )
    )
)

echo [IDM-GUI] Starting...
%PY% idm_gui.py
if errorlevel 1 pause
endlocal
