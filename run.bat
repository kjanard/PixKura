@echo off
title PixKura Bootstrapper
cd /d "%~dp0"

:: [Test Mode] Run automated unit test suite in tests/ directory
if /I "%~1"=="--test" goto run_tests
if /I "%~1"=="-t" goto run_tests

:: [Debug/Console Mode] Launch with terminal output for live debugging
if /I "%~1"=="--console" goto run_console
if /I "%~1"=="-c" goto run_console
if /I "%~1"=="--debug" goto run_console

:: Launch via splash_launcher.py so the PixKura logo appears immediately while loading
:: 1. Check Virtual Environment in project folder (.venv or venv)
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" splash_launcher.py %*
    exit /b 0
)
if exist "venv\Scripts\pythonw.exe" (
    start "" "venv\Scripts\pythonw.exe" splash_launcher.py %*
    exit /b 0
)

:: 2. Check pythonw in PATH (background launch without console window)
where pythonw >nul 2>nul
if %errorlevel% equ 0 (
    start "" pythonw splash_launcher.py %*
    exit /b 0
)

:: 3. Check Windows Python Launcher (pyw)
where pyw >nul 2>nul
if %errorlevel% equ 0 (
    start "" pyw splash_launcher.py %*
    exit /b 0
)

:: 4. Check Local AppData Python installations (Python 3.9 - 3.13+)
for /d %%D in ("%USERPROFILE%\AppData\Local\Programs\Python\Python3*") do (
    if exist "%%D\pythonw.exe" (
        start "" "%%D\pythonw.exe" splash_launcher.py %*
        exit /b 0
    )
    if exist "%%D\python.exe" (
        start "" "%%D\python.exe" splash_launcher.py %*
        exit /b 0
    )
)

:: 5. Fallback to standard python in PATH
where python >nul 2>nul
if %errorlevel% equ 0 (
    start "" python splash_launcher.py %*
    exit /b 0
)

:: Error: Python not found
echo ========================================================
echo ERROR: Python was not found on your system.
echo Please install Python 3.10 - 3.12 and enable "Add Python to PATH".
echo ========================================================
pause
exit /b 1

:run_console
echo [*] Launching PixKura in Console / Debug mode...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" splash_launcher.py %*
    set "EXIT_CODE=%errorlevel%"
    pause
    exit /b %EXIT_CODE%
)
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" splash_launcher.py %*
    set "EXIT_CODE=%errorlevel%"
    pause
    exit /b %EXIT_CODE%
)
where python >nul 2>nul
if %errorlevel% equ 0 (
    python splash_launcher.py %*
    set "EXIT_CODE=%errorlevel%"
    pause
    exit /b %EXIT_CODE%
)
py splash_launcher.py %*
set "EXIT_CODE=%errorlevel%"
pause
exit /b %EXIT_CODE%

:run_tests
echo [*] Running PixKura Automated Unit Test Suite (tests/)...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m unittest discover -s tests -p "test_*.py" -v
    exit /b %errorlevel%
)
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" -m unittest discover -s tests -p "test_*.py" -v
    exit /b %errorlevel%
)
where python >nul 2>nul
if %errorlevel% equ 0 (
    python -m unittest discover -s tests -p "test_*.py" -v
    exit /b %errorlevel%
)
py -m unittest discover -s tests -p "test_*.py" -v
exit /b %errorlevel%