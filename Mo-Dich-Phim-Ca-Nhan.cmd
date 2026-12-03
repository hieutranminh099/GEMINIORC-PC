@echo off
setlocal
if exist "%~dp0build\python312\pythonw.exe" (
    start "" /b "%~dp0build\python312\pythonw.exe" "%~dp0scripts\run_personal_video.py" --data-dir "%~dp0build\personal-candidate" %*
) else (
    start "" /b "E:\GeminiOCR-build\personal-video\python312\pythonw.exe" "%~dp0scripts\run_personal_video.py" --data-dir "%~dp0build\personal-candidate" %*
)
endlocal
