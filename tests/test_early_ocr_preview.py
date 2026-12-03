"""Synthetic upload/preview gate. No FFmpeg, model, account or network required."""
import asyncio
from pathlib import Path
from time import perf_counter

import httpx
import pytest

from app import video_jobs, video_ocr
from app.personal_video import personal_video_app
from app.video_dialogue import valid_mappings
from app.video_media import VideoMetadata, VideoSegment
from test_personal_video import personal, finish


@pytest.mark.parametrize('mode', ['draft', 'partial', 'truncated', 'off'])
async def test_preview_before_eof(personal, monkeypatch, mode):
    runtime = personal.runtime
    if mode == 'off':
        monkeypatch.delenv('GEMINI_OCR_EARLY_DRAFTS', raising=False)
    else:
        monkeypatch.setenv('GEMINI_OCR_EARLY_DRAFTS', '1')
    gate, reached = asyncio.Event(), asyncio.Event()
    starts, eof, requests = [], [], []
    duration = 24000

    async def probe(*args, **kwargs):
        return VideoMetadata(duration, 640, 360, 24, ({'index': 0, 'type': 'video', 'codec': 'h264'},), 32, 'mp4')

    async def scan(*args, start_ms, checkpoint, progress, **kwargs):
        starts.append(start_ms)
        for i in range(start_ms//1000, 24):
            row = VideoSegment('local', i*1000, (i+1)*1000, f'对话{i}', 'zh', .99, 'OCR')
            await progress(i*1000/duration)
            await checkpoint([row.as_dict()], (i+1)*1000)
            if mode == 'truncated' and i == 12:
                return []
            if i == 11 and len(starts) == 1:
                reached.set()
                await gate.wait()
        eof.append(perf_counter())
        return []

    async def provider(rows, source, dialogue):
        requests.append(([r['id'] for r in rows], dialogue))
        output = [dict(id=r['id'], translation='dịch '+r['text']) for r in rows]
        if mode == 'partial' and len(requests) == 1:
            output = output[:-1] + [output[0], dict(id='foreign', translation='sai')]
        return valid_mappings(output, rows), {'provider_calls': 1}

    monkeypatch.setattr(video_jobs, 'probe_video', probe)
    monkeypatch.setattr(video_ocr, 'ocr_video', scan)
    runtime.service.recognizer_factory = lambda language: object()
    monkeypatch.setattr(personal.plan, 'translate_rows', provider)
    root = Path(__file__).resolve().parents[1]/'windows-server/personal-video'
    app = personal_video_app(runtime, root)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                 headers={'Authorization': 'Bearer '+runtime.admin_token}) as api:
        started = perf_counter()
        upload = await api.post('/api/films', content=b'synthetic', headers={'X-Video-Name': 'test.mp4'})
        upload.raise_for_status()
        ident = upload.json()[0]['id']
        path = '/api/films/'+ident
        if mode == 'partial':
            await finish(runtime)
            assert runtime.service._job(ident)['error_code'] == 'invalid_mapping'
        else:
            await asyncio.wait_for(reached.wait(), 5)
        captions = (await api.get(path+'/captions')).json()
        observed = perf_counter()
        state = (await api.get('/api/state')).json()['jobs'][0]
        assert not state['outputs'] and not state['extraction_complete'] and not eof
        if mode == 'truncated':
            gate.set()
            await finish(runtime)
            job = runtime.service._job(ident)
            assert job['error_code'] == 'ocr_scan_incomplete'
            assert not job['extraction_complete'] and not job['outputs']
            return
        if mode == 'off':
            assert captions == [] and requests == []
            gate.set()
        else:
            expected = range(1, 9) if mode == 'partial' else range(10)
            assert [c['start'] for c in captions] == [i*1000 for i in expected]
            assert requests[0][0] == [f'ocr-{i:06}' for i in range(1,11)]
            assert [r['id'] for r in requests[0][1]['context']] == ['ocr-000011','ocr-000012']
            if mode == 'draft':
                (await api.post(path+'/pause')).raise_for_status()
            saved = runtime.service._read_timeline(ident)
            assert len(saved) == 12
            assert (await api.post(path+'/mp4')).json()['code'] == 'source_incomplete'
            await runtime.service.edit(ident, [dict(id='ocr-000012', translation='sửa tay')])
            if mode == 'draft':
                # Simulate project.json lagging the already-replaced atomic timeline.
                runtime.service._job(ident)['extraction_progress_ms'] = 11000
                await runtime.service._save(runtime.service._job(ident))
            (await api.post(path+'/resume')).raise_for_status()
        await finish(runtime)
        final = await runtime.service.detail(ident)
        assert final['status'] == 'completed', final.get('error')
        assert [o['format'] for o in final['outputs']] == ['srt']
        assert [r['id'] for r in final['segments']] == [f'ocr-{i:06}' for i in range(1,25)]
        assert [r['end_ms'] for r in final['segments']] == list(range(1000,25000,1000))
        if mode != 'off':
            assert starts == [0, 12000]
            assert observed < eof[0]
            print(f'{mode}: {len(captions)} drafts via API {observed-started:.3f}s, EOF {eof[0]-started:.3f}s')
            later = [item for ids, _ in requests[1:] for item in ids]
            assert not set(later).intersection(saved[i]['id'] for i in expected)
            assert 'ocr-000012' not in later
            assert final['segments'][11]['translation'] == 'sửa tay'
            assert final['segments'][11]['quality'] == 'user_approved'
            assert any('ocr-000010' in ctx['turn_order'] for ids,ctx in requests[1:] if 'ocr-000011' in ids)

async def test_truncated_decoder_does_not_commit_open_cue_at_eof(monkeypatch):
    async def probe(*args, **kwargs):
        return VideoMetadata(24000, 10, 10, 4, (), 1, 'mp4')

    async def frames(*args, **kwargs):
        for pts in (0, 250, 500):
            yield video_ocr.VideoFrame(pts, 1, 1, b'abc')

    checkpoints = []
    async def checkpoint(rows, pts):
        checkpoints.append(pts)

    monkeypatch.setattr(video_ocr, 'probe_video', probe)
    monkeypatch.setattr(video_ocr, 'iter_video_frames', frames)
    with pytest.raises(video_ocr.VideoMediaError) as error:
        await video_ocr.ocr_video('synthetic', None, recognizer=lambda f: video_ocr.OcrObservation('你好', 1),
                                  verify_end=True, checkpoint=checkpoint)
    assert error.value.code == 'ocr_scan_incomplete' and checkpoints == []
