import asyncio
import json
from pathlib import Path
import time
from urllib.parse import quote

import httpx
import pytest

from app import personal_video, video_jobs, video_ocr
from app.personal_video import PersonalVideoRuntime, personal_video_app
from app.provider import TranslationError
from app.video_dialogue import INSTRUCTIONS, translation_schema
from app.video_jobs import VideoJobService
from app.video_media import Toolchain, VideoMetadata, VideoSegment
from test_personal_video import FakePlan

ROOT = Path(__file__).resolve().parents[1]


async def test_long_film_resume_partial_quota_context_and_export(tmp_path, monkeypatch):
    duration = 75 * 60 * 1000
    cue_count = 600
    interval = duration // cue_count
    real_sleep = asyncio.sleep
    early_wakes = []
    async def early_sleep(delay):
        if 0 < delay <= .016 and len(early_wakes) < 5:
            early_wakes.append(delay)
            return await real_sleep(0)
        await real_sleep(delay)
    monkeypatch.setattr(asyncio, 'sleep', early_sleep)
    requests, starts = [], []
    first = asyncio.Event()
    gate = asyncio.Event()
    active = peak = 0
    retries = 0
    first_saved = None
    monkeypatch.setattr(personal_video, 'LONG_OCR_REQUEST_INTERVAL', 0.)

    async def probe(*args, **kwargs):
        return VideoMetadata(duration, 360, 640, 25,
            ({'index': 0, 'type': 'video', 'codec': 'h264'}, {'index': 1, 'type': 'subtitle', 'codec': 'srt', 'is_text': True}), 12, 'mp4')

    async def scan(*args, start_ms, checkpoint, progress, sample_ms, **kwargs):
        assert sample_ms == 0
        starts.append(start_ms)
        for i in range(start_ms // interval, cue_count):
            await asyncio.sleep(0)
            await progress(i / cue_count)
            text = ('小林→母亲：走吧', '等一下')[i % 2]
            cue = VideoSegment('local', i * interval, (i + 1) * interval - 600,
                               text, 'zh', .99, 'OCR')
            await checkpoint([cue.as_dict()], (i + 1) * interval)
        await progress((duration - 30) / duration)
        await progress(1.)
        return []

    async def preview(*args):
        return 400, video_ocr.OcrObservation('走吧' if args[4] == 400 else '', .98), 'fixture'

    class FakeGemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            nonlocal active, peak, retries, first_saved
            active += 1
            peak = max(active, peak)
            ids = [row['id'] for row in targets]
            requests.append(ids)
            try:
                assert source == 'zh' and model == 'gemini-test'
                assert set(ids) <= set(dialogue['turn_order'])
                if len(requests) == 1:
                    assert len(ids) == 2
                    assert dialogue['film_glossary'] == '小林→母亲=con/mẹ'
                    assert len(dialogue['context']) == 2
                    first_saved = ids[0]
                    return {first_saved: 'Đi thôi'}, {}
                if len(requests) == 2:
                    assert ids == ['ocr-000002']
                    assert any(ref.get('vi') == 'Đi thôi' and ref['text'] for ref in dialogue['context'])
                    retries += 1
                    raise TranslationError('quota_exceeded', '429 giả lập', retry_after_ms=15)
                if len(requests) == 3:
                    assert ids == ['ocr-000002']
                    first.set()
                    await gate.wait()
                return {ident: 'Bản nháp' for ident in ids}, dict(provider_calls=1)
            finally:
                active -= 1

    monkeypatch.setattr(video_jobs, 'probe_video', probe)
    monkeypatch.setattr(video_ocr, 'ocr_video', scan)
    monkeypatch.setattr(video_ocr, 'preview_ocr', preview)

    def service(directory, manager, **kwargs):
        return VideoJobService(directory, manager, tools=Toolchain('ffmpeg', 'ffprobe'),
                               recognizer_factory=lambda _: object())

    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=FakeGemini(),
                                   service_factory=service)
    app = personal_video_app(runtime, ROOT / 'windows-server/personal-video')
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url='http://127.0.0.1', headers={'Authorization': 'Bearer ' + runtime.admin_token}) as api:
            upload = await api.post('/api/films?provider=gemini&gemini_model=gemini-test&long_ocr=true',
                content=b'fixture', headers={'X-Video-Name': 'film.mp4',
                'X-Film-Glossary': quote('小林→母亲=con/mẹ')})
            upload.raise_for_status()
            ident = upload.json()[0]['id']
            job = runtime.service._job(ident)
            assert job['status'] == 'imported'
            endpoint = f'/api/films/{ident}'
            assert (await api.post(endpoint + '/resume')).json()['code'] == 'ocr_preview_required'
            empty = (await api.post(endpoint + '/ocr-preview', json=dict(timestamp_ms=100, roi=[0, .5, 1, 1]))).json()
            assert empty['jpeg'] and not empty['text']
            assert (await api.post(endpoint + '/resume', params={'preview_id':empty['preview_id']})).status_code == 400
            result = await api.post(endpoint + '/ocr-preview', json=dict(timestamp_ms=400, roi=[0, .5, 1, 1]))
            assert result.json()['text'] == '走吧'
            assert (await api.post(endpoint + '/resume', params={'preview_id':empty['preview_id'],
                'confirm_blank':True})).status_code == 400
            (await api.post(endpoint + '/resume', params={'preview_id':result.json()['preview_id']})).raise_for_status()
            await asyncio.wait_for(first.wait(), 5)
            first_time = time.perf_counter() - started
            await asyncio.sleep(.03)
            assert peak == 1 and retries == 1 and early_wakes
            assert job['progress']['ai_calls'] == len(requests)
            assert job['progress']['segments'] == 12
            (await api.post(endpoint + '/pause')).raise_for_status()
            saved = runtime.service._read_timeline(ident)
            assert saved[0]['translation'] == 'Đi thôi'
            await runtime.service.edit(ident, [dict(id='ocr-000003', translation='Sửa tay')])
            attempts_before_resume = len(requests)
            gate.set()
            (await api.post(endpoint + '/resume')).raise_for_status()
            await asyncio.wait_for(runtime.runner, 15)
            final = await runtime.service.detail(ident, limit=1000)
            assert final['status'] == 'completed' and final['progress']['ocr_percent'] == 100, (final.get('error_code'), final.get('error_type'), final.get('error'))
            assert starts == [0, saved[-1]['ocr_resume_ms']]
            assert final['total_segments'] == cue_count
            assert final['segments'][0]['translation'] == 'Đi thôi'
            assert final['segments'][2]['translation'] == 'Sửa tay'
            assert final['segments'][2]['quality'] == 'user_approved'
            assert all('ocr-000001' not in ids and 'ocr-000003' not in ids
                       for ids in requests[attempts_before_resume:])
            srt = next(o for o in final['outputs'] if o['format'] == 'srt')
            assert 'Sửa tay' in (await api.get(srt['url'])).content.decode('utf-8-sig')
            print(f'mock first confirmed={first_time:.3f}s total={time.perf_counter()-started:.3f}s calls={len(requests)}')
    finally:
        await runtime.close()


async def test_input_budget_and_send_interval_are_independent_of_cue_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(personal_video, 'LONG_OCR_REQUEST_INTERVAL', .025)
    calls = []
    class Gemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            budget = len(json.dumps([INSTRUCTIONS, dict(targets=targets, source_language=source, **dialogue),
                                     translation_schema(targets)], ensure_ascii=False).encode())
            assert budget <= personal_video.LONG_OCR_INPUT_BUDGET
            calls.append((time.monotonic(), len(targets)))
            return {target['id']: 'Dịch' for target in targets}, {}

    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=Gemini())
    job = dict(options={'source': 'zh'}, progress={'ai_calls': 0})
    rows = [dict(id=str(i), text='中' * 2000) for i in range(3)]

    class Service:
        async def _write_timeline(self, job, rows):
            pass

    async def ready(stage):
        pass

    try:
        await runtime.manager._translate_long_group(Service(), job, rows, rows, {}, ready, 'translating')
        assert sum(size for _, size in calls) == 3
        assert len(calls) == 2 and calls[1][0] - calls[0][0] >= .024
        calls.clear()
        rows = [dict(id=str(i), text='中') for i in range(11)]
        await runtime.manager._translate_long_group(Service(), job, rows, rows, {}, ready, 'translating')
        assert len(calls) == 2 and sum(size for _, size in calls) == 11
        assert max(size for _, size in calls) <= 10
    finally:
        await runtime.close()


def test_dense_ocr_preserves_single_frame_and_does_not_bridge_confirmed_blank():
    scan = video_ocr.SubtitleAccumulator(language='zh', dense=True, empty_frames=1)
    for pts, text, confidence, uncertain in [
        (0, '我来了', .97, False), (30, '', 0., True), (45, '你来了', .42, False),
        (65, '', 0., False), (120, '我来了', .98, False), (170, '我来了', .99, False),
    ]:
        scan.add(pts, video_ocr.OcrObservation(text, confidence, uncertain=uncertain))
    cues = scan.finish(190)
    assert [(cue.start_ms, cue.end_ms, cue.text) for cue in cues] == [
        (0, 30, '我来了'), (45, 65, '你来了'), (120, 190, '我来了')]
    assert scan.review_ids == {cues[0].id, cues[1].id}


async def test_split_keeps_adjacent_speaker_and_translation(tmp_path, monkeypatch):
    monkeypatch.setattr(personal_video, 'LONG_OCR_MAX_CUES', 1)
    monkeypatch.setattr(personal_video, 'LONG_OCR_REQUEST_INTERVAL', 0)
    rows = [dict(id='mother', text='母亲：快走'), dict(id='child', text='知道了')]
    class Gemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            key = targets[0]['id']
            assert dialogue['turn_order'] == ['mother', 'child']
            ref, = dialogue['context']
            if key == 'child':
                assert (ref['text'], ref['vi'], ref['approved']) == ('母亲：快走', 'Con đi đi', False)
            else:
                assert ref['id'] == 'child'
            return {key: 'Con đi đi' if key == 'mother' else 'Con biết rồi'}, {}
    class Service:
        async def _write_timeline(self, job, rows):
            pass
    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=Gemini())
    try:
        await runtime.manager._translate_long_group(Service(), dict(options={'source':'zh'}, progress={'ai_calls':0}),
            rows, rows, dict(turn_order=['mother','child']), lambda _:asyncio.sleep(0), 'translating')
    finally:
        await runtime.close()


async def test_quota_deadline_with_early_clock_and_delayed_permit(tmp_path, monkeypatch):
    from types import SimpleNamespace
    now = 100.
    sends, sleeps = [], []
    class Gemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            sends.append(now)
            if len(sends) == 1:
                raise TranslationError('quota_exceeded', '429', retry_after_ms=1000)
            return {'one': 'Xong'}, {}
    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=Gemini())
    class Service:
        async def _write_timeline(self, job, rows):
            pass
    async def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds / 2 if len(sleeps) == 1 else seconds
    async def ready(stage):
        if now == 101.:
            runtime.manager.waits['gemini'] = 101.25
    monkeypatch.setattr(personal_video, 'time', SimpleNamespace(time=lambda:now, monotonic=lambda:now))
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    job = dict(options={'source':'zh'}, progress={'ai_calls':0})
    rows = [dict(id='one',text='好')]
    try:
        await runtime.manager._translate_long_group(Service(), job, rows, rows, {}, ready, 'translating')
        assert sleeps == [1., .5, .25]
        assert sends == [100., 101.25] and job['progress']['ai_calls'] == 2
    finally:
        await runtime.close()


async def test_read_failure_keeps_last_closed_cue_checkpoint(monkeypatch):
    from app.video_media import VideoMediaError
    async def probe(*args, **kwargs):
        return VideoMetadata(5000, 2, 2, 25, (), 100, 'mp4')
    async def frames(*args, **kwargs):
        for pts, value in [(0, 1), (2000, 2), (2200, 3)]:
            yield video_ocr.VideoFrame(pts, 2, 2, bytes(range(value,value+12)))
    def recognize(frame):
        if frame.timestamp_ms == 2200:
            raise OSError('fixture read failure')
        return video_ocr.OcrObservation('前' if frame.timestamp_ms == 0 else '后', .99)
    saved = []
    async def checkpoint(rows, cursor):
        saved.append((rows, cursor))
    monkeypatch.setattr(video_ocr, 'probe_video', probe)
    monkeypatch.setattr(video_ocr, 'iter_video_frames', frames)
    with pytest.raises(VideoMediaError, match='2200 ms') as failure:
        await video_ocr.ocr_video('fixture', None, recognizer=recognize, sample_ms=0, checkpoint=checkpoint)
    assert failure.value.code == 'ocr_frame_failed'
    assert len(saved) == 1 and saved[0][1] == 2000 and saved[0][0][0]['text'] == '前'


def test_moving_background_weak_boxes_do_not_change_clear_dialogue():
    recognizer = object.__new__(video_ocr.RapidOcrRecognizer)
    recognizer.language, recognizer.dense = 'zh', True
    rect = [[0,0],[10,0],[10,10],[0,10]]
    boxes = [(rect, '你好朋友', .99), (rect, '福', .21)]
    recognizer.engine = lambda image, **kwargs: (boxes, [])
    frame = video_ocr.VideoFrame(0, 2, 2, bytes(range(12)))
    assert recognizer(frame) == video_ocr.OcrObservation('你好朋友', .99, uncertain=True)
    boxes.pop(0)
    assert recognizer(frame).text == '福'
