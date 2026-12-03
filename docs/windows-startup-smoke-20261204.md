# Windows cold-start smoke, 04/12/2026 (UTC+07)

- On the MSI Windows machine, a clean copy was staged from the release branch changes on base `361cf5e`. No prior project data or provider credentials were copied.
- Reproduced: after the server started, writing Vietnamese readiness text to a legacy Windows redirected stream caused `UnicodeEncodeError`, closing the process. Fixed in `4003190`.
- Re-ran the actual `.cmd` on its isolated data directory: launcher check `media_ready=true`, `static_ready=true`; HTTP page `200`; authenticated local `/api/state` `200`, media ready, no jobs, no provider connected.
- Windows test invocation: `python -m pytest -q -p no:cacheprovider tests/test_personal_video.py tests/test_video_media.py tests/test_ocr_burned_in_rows.py -k 'not real_burned_in_chinese'`: **46 passed, 1 deselected**. The tests do not prove a real provider translation.
- A real 35-minute video is being scanned on Windows; no claim of speed, completion, or translation quality yet. Provider authorization in the fresh staging app is needed before a real translation. No film or subtitles are in this repository.
