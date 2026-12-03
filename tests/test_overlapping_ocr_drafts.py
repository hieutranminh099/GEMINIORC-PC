"""Exercise the authenticated film upload API with synthetic OCR and a delayed provider."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from time import perf_counter

import httpx
import pytest

from app import video_jobs, video_ocr
from app.personal_video import PersonalVideoRuntime, personal_video_app
from app.video_dialogue import valid_mappings
from app.video_jobs import VideoJobService
from app.video_media import Toolchain, VideoMetadata, VideoSegment
from test_personal_video import FakePlan

ROOT = Path(__file__).resolve().parents[1]
LINES = json.loads((ROOT/'tests/fixtures/film_dialogue_zh_vi.json').read_text('utf8')) * 3
IDS = [f'ocr-{i:06}' for i in range(1,len(LINES)+1)]


class Scenario:
    def __init__(self, folder, monkeypatch, overlap, fault=None):
        self.folder, self.fault = folder, fault
        self.calls, self.starts = [], []
        self.active = self.peak = 0
        self.gate = asyncio.Event()
        self.started = asyncio.Event()
        self.plan = FakePlan()
        self.plan.translate_rows = self.translate
        monkeypatch.setenv('GEMINI_OCR_EARLY_DRAFTS', '1')
        monkeypatch.setenv('GEMINI_OCR_OVERLAP_DRAFTS', '1' if overlap else '0')
        monkeypatch.setattr(video_ocr, 'ocr_video', self.scan)
        monkeypatch.setattr(video_jobs, 'probe_video', self.probe)

    async def probe(self, *args, **kwargs):
        return VideoMetadata(len(LINES)*1000, 640, 360, 24, ({'index':0,'type':'video','codec':'h264'},), 12, 'mp4')

    async def scan(self, *args, start_ms, checkpoint, progress, **kwargs):
        self.starts.append(start_ms)
        for i in range(start_ms//1000,len(LINES)):
            await asyncio.sleep(.008)
            await progress(i/len(LINES))
            cue = VideoSegment('local', i*1000, (i+1)*1000, LINES[i]['zh'], 'zh', .99, 'OCR')
            await checkpoint([cue.as_dict()], (i+1)*1000)
        return []

    async def translate(self, rows, source, dialogue):
        self.active += 1
        self.peak = max(self.active,self.peak)
        ids = [row['id'] for row in rows]
        self.calls.append((ids, dialogue))
        call = len(self.calls)
        try:
            if call == (2 if self.fault else 1):
                self.started.set()
                await self.gate.wait()
            await asyncio.sleep(.12)
            response = []
            for row in rows:
                i = IDS.index(row['id'])
                assert row['text'] == LINES[i]['zh']
                response.append(dict(id=row['id'],translation=LINES[i]['vi']))
            if self.fault == 'partial' and call == 2:
                response = response[:-1] + [response[0]]
            return valid_mappings(response, rows), dict(provider_calls=1)
        finally:
            self.active -= 1

    @asynccontextmanager
    async def open(self):
        def service(directory, manager, **kwargs):
            return VideoJobService(directory, manager, tools=Toolchain('ffmpeg','ffprobe'),
                                   recognizer_factory=lambda _: object())
        runtime = PersonalVideoRuntime(self.folder, client=self.plan, service_factory=service)
        app = personal_video_app(runtime,ROOT/'windows-server/personal-video')
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                    headers={'Authorization':'Bearer '+runtime.admin_token}) as api:
                yield runtime, api
        finally:
            await runtime.close()


async def upload(api):
    response = await api.post('/api/films',content=b'synthetic',headers={'X-Video-Name':'fixture.mp4'})
    response.raise_for_status()
    return response.json()[0]['id']


async def observed(api, minimum):
    async with asyncio.timeout(5):
        while True:
            job = (await api.get('/api/state')).json()['jobs'][0]
            if job['progress']['segments'] >= minimum:
                return job
            await asyncio.sleep(.005)


@pytest.mark.parametrize('hold_request',[True,False], ids=['backpressure','same-latency'])
async def test_pair(tmp_path, monkeypatch, hold_request):
    runs = []
    for overlap in (False,True):
        scenario = Scenario(tmp_path/str(overlap),monkeypatch,overlap)
        async with scenario.open() as (runtime,api):
            if not hold_request:
                scenario.gate.set()
            started = perf_counter()
            ident = await upload(api)
            await asyncio.wait_for(scenario.started.wait(), 5)
            boundary = 22 if overlap else 12
            if hold_request:
                job = await observed(api,boundary)
                await asyncio.sleep(.035)
                assert (await observed(api,boundary))['progress']['segments'] == boundary
                assert job['progress']['translated'] == 0 and not job['outputs']
                scenario.gate.set()
            async with asyncio.timeout(5):
                while not (await api.get(f'/api/films/{ident}/captions')).json():
                    await asyncio.sleep(.005)
            first = perf_counter()-started
            await asyncio.wait_for(runtime.runner,5)
            total = perf_counter()-started
            final = await runtime.service.detail(ident)
            assert final['status'] == 'completed' and scenario.peak == 1
            rows = [(r['id'],r['start_ms'],r['end_ms'],r['text'],r['translation']) for r in final['segments']]
            assert rows == [(IDS[i],i*1000,(i+1)*1000,line['zh'],line['vi']) for i,line in enumerate(LINES)]
            runs.append((rows,scenario.calls))
            print(f'overlap={overlap} held={boundary if hold_request else 0} first={first:.3f}s full={total:.3f}s peak={scenario.peak}')
    assert runs[0] == runs[1]


@pytest.mark.parametrize('fault',['cancel','partial'])
async def test_restart_during_second_batch(tmp_path, monkeypatch, fault):
    scenario = Scenario(tmp_path/'restart',monkeypatch,True,fault)
    async with scenario.open() as (runtime,api):
        ident = await upload(api)
        await asyncio.wait_for(scenario.started.wait(),5)
        job = await observed(api, 28)
        assert job['progress']['translated'] == 10 and not job['outputs']
        if fault == 'cancel':
            (await api.post(f'/api/films/{ident}/pause')).raise_for_status()
        else:
            scenario.gate.set()
            await asyncio.wait_for(runtime.runner,5)
            assert runtime.service._job(ident)['error_code'] == 'invalid_mapping'
        assert scenario.active == 0
        saved = runtime.service._read_timeline(ident)
        cursor = saved[-1]['ocr_resume_ms']
        translated = {r['id'] for r in saved if r.get('translation')}
        assert len(translated) == (10 if fault == 'cancel' else 18)
        await runtime.service.edit(ident,[dict(id=IDS[10],translation='Bản sửa tay')])
        assert (await api.post(f'/api/films/{ident}/mp4')).json()['code'] == 'source_incomplete'
    before = len(scenario.calls)
    async with scenario.open() as (runtime,api):
        (await api.post(f'/api/films/{ident}/resume')).raise_for_status()
        await asyncio.wait_for(runtime.runner,5)
        final = await runtime.service.detail(ident)
        assert scenario.starts == [0,cursor] and final['status'] == 'completed'
        assert [r['id'] for r in final['segments']] == IDS
        assert [r['end_ms'] for r in final['segments']] == list(range(1000,len(IDS)*1000+1,1000))
        manual = final['segments'][10]
        assert (manual['quality'],manual['translation']) == ('user_approved','Bản sửa tay')
        resent = {i for batch,_ in scenario.calls[before:] for i in batch}
        assert not resent.intersection(translated | {IDS[10]})

async def test_cancel_waits_for_checkpoint_replacement(tmp_path, monkeypatch):
    import threading
    service = VideoJobService(tmp_path, None, tools=Toolchain('ffmpeg','ffprobe'))
    job = {'id':'ab'*12,'overlap_drafts':True,'progress':{}}
    service._path(job['id']).mkdir()
    original = video_jobs._atomic_json
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    rows = [{'id':'first','translation':''}]
    def delay_first_write(path, value):
        if path.name == 'timeline.json' and len(value) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        original(path,value)
    monkeypatch.setattr(video_jobs,'_atomic_json',delay_first_write)
    first = asyncio.create_task(service._write_timeline(job,rows))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        first.cancel()
        rows[0]['translation'] = 'Đã lưu'
        rows.append({'id':'second','translation':''})
        second = asyncio.create_task(service._write_timeline(job,rows))
        await asyncio.sleep(.02)
        assert not first.done() and not second.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert service._read_timeline(job['id']) == rows
    assert job['progress']['translated'] == 1
