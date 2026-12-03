"""Short, offline profile of the Windows film upload route. Run with OCR_MOTION_PROFILE=1."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
from time import perf_counter
from unittest.mock import patch

import httpx
import pytest

from app import video_ocr
from app.personal_video import PersonalVideoRuntime, personal_video_app
from app.video_media import discover_tools
from test_personal_video_native import SyntheticPlan


@pytest.mark.skipif(os.getenv('OCR_MOTION_PROFILE') != '1', reason='Opt-in CPU benchmark')
async def test_motion_upload(tmp_path):
    tools = discover_tools()
    assert tools
    words = ['你好朋友', '我来洗碗']
    (tmp_path/'sub.srt').write_text(
        f'1\n00:00:00,000 --> 00:00:00,999\n{words[0]}\n\n'
        f'2\n00:00:01,000 --> 00:00:01,999\n{words[1]}\n', encoding='utf-8-sig')
    subprocess.run([str(tools.ffmpeg), '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=s=1280x720:r=12:d=2', '-filter_threads', '1', '-vf',
                    "subtitles=sub.srt:force_style='FontName=Microsoft YaHei,FontSize=22,MarginV=22,Outline=2'",
                    '-threads', '1', '-c:v', 'libx264', '-preset', 'ultrafast', 'motion.mp4'],
                   cwd=tmp_path, check=True, timeout=30)
    data = (tmp_path/'motion.mp4').read_bytes()
    times = Counter()
    recognizer = video_ocr.RapidOcrRecognizer()
    engine = recognizer.engine
    threads = engine.text_rec.session.session.get_session_options().intra_op_num_threads
    assert threads == (2 if os.getenv('GEMINI_OCR_TWO_THREADS') == '1' else 1)
    # Warm the same ONNX sessions and kernels before starting the measured upload.
    frames = video_ocr.iter_video_frames(tmp_path/'motion.mp4', tools)
    try:
        recognizer(await anext(frames))
        async for _ in frames:
            pass
    finally:
        await frames.aclose()

    def timed_engine(image):
        result, elapsed = engine(image)
        if elapsed:
            for name, seconds in zip(('detect', 'classify', 'recognize'), elapsed):
                times[name] += seconds
        times['calls'] += 1
        return result, elapsed

    recognizer.engine = timed_engine
    original_frames = video_ocr.iter_video_frames

    async def timed_frames(*args, **kwargs):
        frames = original_frames(*args, **kwargs)
        try:
            while True:
                start = perf_counter()
                frame = await anext(frames, None)
                times['decode_wait'] += perf_counter() - start
                if frame is None:
                    return
                yield frame
        finally:
            await frames.aclose()

    runtime = PersonalVideoRuntime(tmp_path/'run', client=SyntheticPlan())
    runtime.service.recognizer_factory = lambda language: recognizer
    write = runtime.service._write_timeline

    async def timed_write(job, rows):
        start = perf_counter()
        await write(job, rows)
        if job.get('status') != 'completed' and rows and not any(r.get('translation') for r in rows):
            times['source_timeline_write'] += perf_counter() - start
        if rows:
            times.setdefault('first_source', perf_counter() - started)
        if any(r.get('translation') for r in rows):
            times.setdefault('first_translation', perf_counter() - started)

    runtime.service._write_timeline = timed_write
    app = personal_video_app(runtime, Path(__file__).resolve().parents[1]/'windows-server/personal-video')
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            headers = {'Authorization': 'Bearer '+runtime.admin_token, 'X-Video-Name': 'motion.mp4'}
            with patch.object(video_ocr, 'iter_video_frames', timed_frames):
                started = perf_counter()
                upload = await client.post('/api/films', headers=headers, content=data)
                upload.raise_for_status()
                await asyncio.wait_for(runtime.runner, 120)
            times['total'] = perf_counter() - started
            job = await runtime.service.detail(upload.json()[0]['id'])
            assert job['status'] == 'completed', job.get('error')
            assert any(o['format'] == 'srt' for o in job['outputs'])
            timeline = [[r[k] for k in ('id', 'start_ms', 'end_ms', 'text')] for r in job['segments']]
            print(json.dumps(dict(media_sha256=hashlib.sha256(data).hexdigest(),
                                  threads=threads, times=dict(times), timeline=timeline), ensure_ascii=True))
            assert timeline == [['ocr-000001', 0, 1000, words[0]], ['ocr-000002', 1000, 2000, words[1]]]
    finally:
        await runtime.close()
