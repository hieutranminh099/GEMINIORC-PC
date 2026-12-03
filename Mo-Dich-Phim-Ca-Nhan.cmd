@echo off
setlocal
set "ROOT=%~dp0"
set "LAUNCH=%ROOT%scripts\run_personal_video.py"
set "BUNDLED=%ROOT%build\python312\python.exe"
set "VENV=%ROOT%.venv\Scripts\python.exe"
if not exist "%LAUNCH%" goto missing

if exist "%BUNDLED%" (
    "%BUNDLED%" "%LAUNCH%" --check-installation >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON=%BUNDLED%"
        goto launch
    )
)

if not exist "%VENV%" (
    where py >nul 2>&1
    if not errorlevel 1 py -3.12 -m venv "%ROOT%.venv"
    if not exist "%VENV%" python -m venv "%ROOT%.venv"
    if not exist "%VENV%" goto no_python
)
set "PYTHON=%VENV%"
"%PYTHON%" "%LAUNCH%" --check-installation >nul 2>&1
if not errorlevel 1 goto launch
echo Installing Gemini OCR dependencies. This can take several minutes...
"%PYTHON%" -m pip install -r "%ROOT%windows-server\requirements.txt"
if errorlevel 1 goto failure

:launch
"%PYTHON%" "%LAUNCH%" %*
if errorlevel 1 goto failure
exit /b 0

:missing
echo Missing launcher script. Extract the complete Gemini OCR release and try again.
goto failure

:no_python
echo Python could not create an environment. Install Python 3.12 or use the complete Windows bundle.
goto failure

:failure
echo Gemini OCR did not start or did not pass its check. Read the message above.
if "%~1"=="" pause
exit /b 1
