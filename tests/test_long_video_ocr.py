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
        rows = [dict(id=str(i), text='中' * 2000) for i in range(5)]
        # Verify byte-budget split still triggers independently of cue cap.
        await runtime.manager._translate_long_group(Service(), job, rows, rows, {}, ready, 'translating')
        assert sum(size for _, size in calls) == 5
        assert len(calls) == 2 and calls[1][0] - calls[0][0] >= .024
        calls.clear()
        over_cap = personal_video.LONG_OCR_MAX_CUES + 1
        rows = [dict(id=str(i), text=f'句{i}') for i in range(over_cap)]
        await runtime.manager._translate_long_group(Service(), job, rows, rows, {}, ready, 'translating')
        assert len(calls) == 2 and sum(size for _, size in calls) == over_cap
        assert max(size for _, size in calls) <= personal_video.LONG_OCR_MAX_CUES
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


def test_glyph_stability_distinguishes_moving_background_from_char_change():
    import numpy as np
    h, w = 40, 120
    # Frame A: moving dark-ish background + crisp white vertical/horizontal strokes for 2 chars
    rng = np.random.default_rng(7)
    bg_a = rng.integers(10, 90, size=(h, w, 3), dtype=np.uint8)
    bg_b = rng.integers(10, 90, size=(h, w, 3), dtype=np.uint8)
    mask_same = np.zeros((h, w), dtype=bool)
    mask_same[8:32, 16:22] = True   # char 1 stroke
    mask_same[18:24, 12:34] = True  # char 1 crossbar
    mask_same[8:32, 68:74] = True   # char 2 stroke
    mask_same[18:24, 62:86] = True  # char 2 crossbar
    img_a = bg_a.copy()
    img_a[mask_same] = 250
    img_same = bg_b.copy()
    img_same[mask_same] = 250
    # Frame C: 1-character change (char 1 changes shape, char 2 unchanged)
    img_changed = bg_b.copy()
    mask_changed = np.zeros((h, w), dtype=bool)
    mask_changed[8:14, 12:34] = True
    mask_changed[26:32, 12:34] = True
    mask_changed[8:32, 68:74] = True
    mask_changed[18:24, 62:86] = True
    img_changed[mask_changed] = 250

    fa = video_ocr.VideoFrame(0, w, h, img_a.tobytes())
    fb = video_ocr.VideoFrame(120, w, h, img_same.tobytes())
    fc = video_ocr.VideoFrame(240, w, h, img_changed.tobytes())
    boxes = ((10, 6, 90, 34),)
    assert video_ocr._glyphs_stable(fa, fb, boxes) is True
    assert video_ocr._glyphs_stable(fa, fc, boxes) is False


async def test_translation_resilience_unknown_ids_empty_disconnect_and_cancel_during_429(tmp_path, monkeypatch):
    monkeypatch.setattr(personal_video, 'LONG_OCR_REQUEST_INTERVAL', 0.)
    from app.video_dialogue import valid_mappings
    rows_check = [dict(id='ocr-1'), dict(id='ocr-2')]
    # Unknown IDs, duplicates, and blank strings are filtered out by valid_mappings.
    parsed = valid_mappings([
        dict(id='ocr-1', translation='Ổn'),
        dict(id='unknown-99', translation='Lạ'),
        dict(id='ocr-2', translation='   '),
    ], rows_check)
    assert parsed == {'ocr-1': 'Ổn'}

    # Empty response & disconnect retries preserve already-saved valid IDs.
    calls = []
    class FlakyGemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            calls.append([t['id'] for t in targets])
            if len(calls) == 1:
                return {'ocr-1': 'Đã lưu', 'unknown-id': 'Bỏ qua'}, {}
            if len(calls) == 2:
                raise TranslationError('provider_unavailable', 'Mất kết nối tạm thời', retry_after_ms=5)
            return {}, {}

    runtime = PersonalVideoRuntime(tmp_path / 'flaky', client=FakePlan(), gemini=FlakyGemini())
    class Service:
        async def _write_timeline(self, job, rows):
            pass
    job = dict(options={'source': 'zh'}, progress={'ai_calls': 0})
    rows = [dict(id='ocr-1', text='你好'), dict(id='ocr-2', text='再见')]
    try:
        with pytest.raises(personal_video.VideoMediaError) as exc:
            await runtime.manager._translate_long_group(Service(), job, rows, rows,
                dict(turn_order=['ocr-1', 'ocr-2']), lambda _: asyncio.sleep(0), 'translating')
        assert exc.value.code == 'invalid_mapping'
        assert rows[0]['translation'] == 'Đã lưu'
        assert not rows[1].get('translation')
        assert calls == [['ocr-1', 'ocr-2'], ['ocr-2'], ['ocr-2']]
    finally:
        await runtime.close()

    # Cancelling while sleeping on 429 cooldown must stop promptly.
    class QuotaGemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            raise TranslationError('quota_exceeded', '429', retry_after_ms=30000)
    runtime2 = PersonalVideoRuntime(tmp_path / 'cancel429', client=FakePlan(), gemini=QuotaGemini())
    job2 = dict(options={'source': 'zh'}, progress={'ai_calls': 0})
    rows2 = [dict(id='ocr-1', text='好')]
    try:
        task = asyncio.create_task(runtime2.manager._translate_long_group(
            Service(), job2, rows2, rows2, {}, lambda _: asyncio.sleep(0), 'translating'))
        await asyncio.sleep(.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1.)
    finally:
        await runtime2.close()


def test_dialogue_pronouns_multi_role_qa_and_uncertain_ocr():
    from app.video_dialogue import windows
    glossary = '\n'.join([
        '小林 = Tiểu Lâm',
        '母亲 = mẹ',
        '陈总 = sếp Trần',
        '小林→母亲 = con/mẹ',
        '小林→陈总 = em/anh',
    ])
    notes = '\n'.join([
        '00:00 | Tiểu Lâm nói với mẹ trong bếp',
        '00:20 | Tiểu Lâm gặp sếp Trần ở công ty',
        '00:40 | Hành lang bệnh viện',
    ])
    rows = [
        dict(id='c1', start_ms=0, end_ms=1000, text='吃饭了吗？', source_type='OCR', confidence=.95),
        dict(id='c2', start_ms=1200, end_ms=2200, text='吃过了。', source_type='OCR', confidence=.95, review_required=True),
        dict(id='c3', start_ms=20000, end_ms=21000, text='文件准备好了吗？', source_type='OCR', confidence=.95),
        dict(id='c4', start_ms=21200, end_ms=22200, text='准备好了。', source_type='OCR', confidence=.95),
        dict(id='c5', start_ms=40000, end_ms=41000, text='你先回去吧。', source_type='OCR', confidence=.95),
    ]
    batches = list(windows(rows, notes, glossary))
    assert len(batches) == 3
    # Scene 1 (Vietnamese scene note + dropped-subject Q&A): matches 小林→母亲 only, NOT 小林→陈总.
    t1, ctx1 = batches[0]
    assert '小林→母亲 = con/mẹ' in ctx1['film_glossary']
    assert '小林→陈总' not in ctx1['film_glossary']
    # review_required marks uncertain_source=True on cue_text.
    from app.video_dialogue import cue_text
    assert cue_text(t1[1]).get('uncertain_source') is True
    # Scene 2 (multi-role switch for Tiểu Lâm): matches 小林→陈总 only, NOT 小林→母亲.
    _, ctx2 = batches[1]
    assert '小林→陈总 = em/anh' in ctx2['film_glossary']
    assert '小林→母亲' not in ctx2['film_glossary']
    # Scene 3 (no speaker evidence): no forced pronoun pair in glossary.
    _, ctx3 = batches[2]
    assert ctx3['film_glossary'] == ''


async def test_frame_preview_endpoint_and_gemini_verified_flag(tmp_path, monkeypatch):
    async def probe(*args, **kwargs):
        return VideoMetadata(10000, 360, 640, 25, ({'index': 0, 'type': 'video', 'codec': 'h264'},), 12, 'mp4')
    async def fake_frame(*args, **kwargs):
        return b'\xff\xd8\xff\xd9'
    monkeypatch.setattr(video_jobs, 'probe_video', probe)
    monkeypatch.setattr(personal_video, 'preview_frame', fake_frame)

    def service(directory, manager, **kwargs):
        return VideoJobService(directory, manager, tools=Toolchain('ffmpeg', 'ffprobe'))

    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), service_factory=service)
    app = personal_video_app(runtime, ROOT / 'windows-server/personal-video')
    auth = {'Authorization': 'Bearer ' + runtime.admin_token}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1', headers=auth) as api:
            assert (await api.post('/api/gemini', json={'key': 'AQ.synthetic_fixture_456'})).status_code == 200
            st = (await api.get('/api/state')).json()
            assert st['gemini_ready'] is True and st['gemini_verified'] is False
            upload = await api.post('/api/films?provider=gemini&gemini_model=gemini-2.5-flash&long_ocr=true',
                content=b'fixture', headers={'X-Video-Name': 'portrait.mp4'})
            upload.raise_for_status()
            ident = upload.json()[0]['id']
            frame = await api.get(f'/api/films/{ident}/frame?timestamp_ms=1500')
            assert frame.status_code == 200 and frame.headers['content-type'] == 'image/jpeg'
            assert frame.content == b'\xff\xd8\xff\xd9'
    finally:
        await runtime.close()


async def test_pause_during_blank_stretch_resumes_from_saved_progress_without_resetting_to_zero(tmp_path, monkeypatch):
    """Pausing during a long silent/blank stretch (0 cues so far) must preserve extraction_progress_ms and ocr_percent."""
    duration = 100_000  # 100s
    starts = []
    reached_30s = asyncio.Event()
    pause_gate = asyncio.Event()

    async def probe(*args, **kwargs):
        return VideoMetadata(duration, 360, 640, 25, ({'index': 0, 'type': 'video', 'codec': 'h264'},), 12, 'mp4')

    async def fake_frames(*args, start_ms=0, **kwargs):
        starts.append(start_ms)
        if start_ms == 0:
            # 30 seconds of blank video with no subtitles yet, then wait for pause
            for ts in range(0, 31_000, 1000):
                yield video_ocr.VideoFrame(ts, 2, 2, bytes([0] * 12))
            reached_30s.set()
            await pause_gate.wait()
        else:
            # Resumed from >= 30s -> deliver 1 subtitle at 50s and reach EOF
            yield video_ocr.VideoFrame(start_ms, 2, 2, bytes([0] * 12))
            yield video_ocr.VideoFrame(50_000, 2, 2, bytes(range(1, 13)))
            yield video_ocr.VideoFrame(52_000, 2, 2, bytes([0] * 12))
            yield video_ocr.VideoFrame(99_500, 2, 2, bytes([0] * 12))

    class SimpleRec:
        cache_exact_frames = False
        def __call__(self, frame):
            if frame.rgb[0] == 1:
                return video_ocr.OcrObservation('继续', .99)
            return video_ocr.OcrObservation('', 0.)

    class FakeGemini(FakePlan):
        async def translate_rows(self, targets, source, dialogue, model):
            return {t['id']: 'Tiếp tục' for t in targets}, {}

    monkeypatch.setattr(video_jobs, 'probe_video', probe)
    monkeypatch.setattr(video_ocr, 'probe_video', probe)
    monkeypatch.setattr(video_ocr, 'iter_video_frames', fake_frames)
    monkeypatch.setattr(video_ocr, 'preview_ocr', lambda *a: asyncio.sleep(0, result=(500, video_ocr.OcrObservation('继续', .99), 'jpg')))

    def service(directory, manager, **kwargs):
        return VideoJobService(directory, manager, tools=Toolchain('ffmpeg', 'ffprobe'),
                               recognizer_factory=lambda _: SimpleRec())

    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=FakeGemini(), service_factory=service)
    app = personal_video_app(runtime, ROOT / 'windows-server/personal-video')
    auth = {'Authorization': 'Bearer ' + runtime.admin_token}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1', headers=auth) as api:
            up = await api.post('/api/films?provider=gemini&gemini_model=gemini-2.5-flash&long_ocr=true',
                content=b'fixture', headers={'X-Video-Name': 'long.mp4'})
            up.raise_for_status()
            ident = up.json()[0]['id']
            pv = (await api.post(f'/api/films/{ident}/ocr-preview', json={'timestamp_ms': 500, 'roi': [0, .5, 1, 1]})).json()
            (await api.post(f'/api/films/{ident}/resume', params={'preview_id': pv['preview_id']})).raise_for_status()
            await asyncio.wait_for(reached_30s.wait(), 5)
            # Pause while 0 cues have been found yet at 30% progress
            (await api.post(f'/api/films/{ident}/pause')).raise_for_status()
            paused_job = runtime.service._job(ident)
            assert paused_job['extraction_progress_ms'] >= 30_000
            assert paused_job['progress']['ocr_percent'] >= 30.0

            # Resume -> must start from >= 30_000 ms, NOT 0!
            (await api.post(f'/api/films/{ident}/resume')).raise_for_status()
            await asyncio.wait_for(runtime.runner, 5)
            final = runtime.service._job(ident)
            assert final['status'] == 'completed'
            assert len(starts) == 2 and starts[0] == 0 and starts[1] >= 30_000
    finally:
        await runtime.close()
