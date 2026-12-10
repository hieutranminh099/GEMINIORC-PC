import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import app.video_jobs as media_jobs
from app.chatgpt_plan import ChatGPTError
from app.personal_video import PersonalVideoRuntime, personal_video_app
from app.video_jobs import VideoJobService
from app.video_media import Toolchain, VideoMetadata, VideoSegment


class FakePlan:
    configured = True
    selected_model = 'test-model'
    models = [dict(id='test-model', name='Test model')]
    last_error = ''
    def __init__(self):
        self.calls = []
        self.fail = False
        self.block = None
    def public_state(self):
        return dict(connected=True, plan_enabled=self.configured, model=self.selected_model, models=self.models)
    async def translate_rows(self, rows, source, dialogue=None):
        self.calls.append(rows)
        if self.block:
            await self.block.wait()
        if self.fail and len(self.calls) == 2:
            raise ChatGPTError('CHATGPT_USAGE_LIMIT', 'Hạn mức thử nghiệm')
        return {r['id']: 'Bản dịch '+r['text'] for r in rows}, dict(input_tokens=10, output_tokens=10)
    async def list_models(self):
        return self.models
    async def close(self):
        pass


@pytest.fixture
async def personal(tmp_path, monkeypatch):
    metadata = VideoMetadata(duration_ms=30000, width=640, height=360, fps=24,
        streams=({'index': 0, 'type': 'video', 'codec': 'h264', 'is_text': False},
            {'index': 1, 'type': 'subtitle', 'codec': 'subrip', 'is_text': True}), size_bytes=100, format_name='matroska')
    rows = [VideoSegment(id=f'cue-{i}', start_ms=i*1000, end_ms=i*1000+900, text=f'你好朋友{i}', language='zh') for i in range(23)]
    extracted, rendered = [], []
    async def probe(*args, **kwargs):
        return metadata
    async def extract(*args, **kwargs):
        extracted.append(True)
        return rows
    async def render(input_path, output, segments, tools, **kwargs):
        assert len(segments) == 23 and all(s.translation for s in segments)
        assert [s.start_ms for s in segments] == [r.start_ms for r in rows]
        rendered.append(True)
        Path(output).write_bytes(b'synthetic-mp4')
    monkeypatch.setattr(media_jobs, 'probe_video', probe)
    monkeypatch.setattr(media_jobs, 'extract_subtitle_stream', extract)
    monkeypatch.setattr(media_jobs, 'render_video', render)
    client = FakePlan()
    def service(directory, manager, **kwargs):
        return VideoJobService(directory, manager, tools=Toolchain(tmp_path/'ffmpeg', tmp_path/'ffprobe'))
    runtime = PersonalVideoRuntime(tmp_path/'app', client=client, service_factory=service)
    env = SimpleNamespace(runtime=runtime, plan=client, extracted=extracted, rendered=rendered)
    yield env
    await runtime.close()


async def submit(runtime):
    chunks = [b'synthetic-media']
    async def reader(size):
        return chunks.pop(0) if chunks else b''
    jobs = await runtime.import_and_start('phim.mkv', reader)
    return jobs[0]['id']


async def finish(runtime):
    async with asyncio.timeout(3):
        await runtime.runner


async def test_selecting_film_automatically_extracts_translates_and_exports(personal):
    runtime = personal.runtime
    ident = await submit(runtime)
    await finish(runtime)
    job = await runtime.service.detail(ident, limit=2000)
    assert job['status'] == 'completed'
    assert job['progress']['translated'] == 23
    assert {o['format'] for o in job['outputs']} == {'srt'}
    assert len(personal.extracted) == 1 and not personal.rendered
    assert [len(c) for c in personal.plan.calls] == [10, 10, 3]
    assert all(r['quality'] == 'draft' for r in job['segments'])
    assert all(r['id'] == f'cue-{i}' for i, r in enumerate(job['segments']))
    assert runtime.store.db.execute('SELECT count(*) FROM translation_memory').fetchone()[0] == 0


async def test_quota_preserves_checkpoint_and_resume_only_translates_missing(personal):
    personal.plan.fail = True
    ident = await submit(personal.runtime)
    await finish(personal.runtime)
    job = await personal.runtime.service.detail(ident, limit=2000)
    assert job['status'] == 'failed' and job['error_code'] == 'CHATGPT_USAGE_LIMIT'
    assert job['progress']['translated'] == 10 and not personal.rendered
    saved = job['segments'][:10]
    personal.plan.fail = False
    await personal.runtime.resume(ident)
    await finish(personal.runtime)
    job = await personal.runtime.service.detail(ident, limit=2000)
    assert job['status'] == 'completed'
    assert job['segments'][:10] == saved
    assert len(personal.extracted) == 1
    assert [len(c) for c in personal.plan.calls] == [10, 10, 10, 3]


async def test_pause_keeps_source_and_stops_automatic_exports(personal):
    personal.plan.block = asyncio.Event()
    ident = await submit(personal.runtime)
    while not personal.plan.calls:
        await asyncio.sleep(.01)
    await personal.runtime.pause(ident)
    job = await personal.runtime.service.detail(ident)
    assert job['status'] == 'cancelled' and not personal.rendered and not personal.runtime.busy
    personal.plan.block = None
    await personal.runtime.resume(ident)
    await finish(personal.runtime)
    assert personal.runtime.service._job(ident)['status'] == 'completed'
    assert len(personal.extracted) == 1


async def test_unauthorized_upload_blocked_before_reading_source(personal):
    personal.plan.configured = False
    async def reader(size):
        raise AssertionError('Must not read film before consent')
    with pytest.raises(ChatGPTError):
        await personal.runtime.import_and_start('film.mp4', reader)
    assert not personal.runtime.service.jobs


async def test_loopback_api_requires_session_token_and_does_not_expose_credentials(personal):
    root = Path(__file__).resolve().parents[1]/'windows-server/personal-video'
    app = personal_video_app(personal.runtime, root)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as browser:
        assert (await browser.get('/api/state')).status_code == 401
        assert (await browser.get('/api/state', headers={b'Authorization': b'Bearer \xff'})).status_code == 401
        auth = {'Authorization': 'Bearer '+personal.runtime.admin_token}
        state = await browser.get('/api/state', headers=auth)
        assert state.status_code == 200 and 'access_token' not in state.text
        html = await browser.get('/')
        assert html.status_code == 200 and personal.runtime.admin_token not in html.text
        assert "frame-ancestors 'none'" in html.headers['content-security-policy']
        forbidden = await browser.get('/api/state', headers=dict(auth, Host='attacker.invalid'))
        assert forbidden.status_code == 400
        uploaded = await browser.post('/api/films', content=b'synthetic-media', headers=dict(auth, **{'X-Video-Name': 'film.mkv', 'Content-Type': 'application/octet-stream'}))
        assert uploaded.status_code == 200
        await finish(personal.runtime)
        job = personal.runtime.service.list_jobs()[0]
        assert (await browser.get('/api/video/files/'+job['id']+'/mp4')).status_code == 400
        assert not personal.rendered
        await browser.post('/api/films/'+job['id']+'/mp4', headers=auth)
        await finish(personal.runtime)
        job = personal.runtime.service.list_jobs()[0]
        output = next(o for o in job['outputs'] if o['format'] == 'mp4')
        downloaded = await browser.get(output['url'])
        assert downloaded.status_code == 200 and downloaded.content == b'synthetic-mp4'
        assert 'filename*=utf-8' not in downloaded.headers['content-disposition']
        assert 'filename="film.vi.mp4"' in downloaded.headers['content-disposition']


async def test_gemini_key_accepts_authorization_and_standard_formats(personal):
    runtime = personal.runtime
    static = Path(__file__).resolve().parents[1] / 'windows-server' / 'personal-video'
    app = personal_video_app(runtime, static)
    auth = {'Authorization': 'Bearer ' + runtime.admin_token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
            base_url='http://127.0.0.1', headers=auth) as browser:
        standard = 'AIza_synthetic_fixture'
        authorization = 'AQ.synthetic_fixture_123'
        for key in (standard, authorization):
            response = await browser.post('/api/gemini', json={'key': f'  {key}\n'})
            assert response.status_code == 200
            assert runtime.gemini_key == key
            assert key not in (await browser.get('/api/state')).text

        for invalid in ('AQ.synthetic.with.extra.dots', 'AQ.synthetic\nfixture', None):
            response = await browser.post('/api/gemini', json={'key': invalid})
            assert response.status_code == 400
            assert response.json()['code'] == 'invalid_key'
            assert runtime.gemini_key == authorization

        # CSP allows blob: for frame scrubbing and media playback
        html_resp = await browser.get('/')
        csp = html_resp.headers['content-security-policy']
        assert "img-src 'self' data: blob:" in csp and "media-src 'self' blob:" in csp

        # Key verification on save (verify=True)
        async def ok_verify(model=''):
            return True, f'Kiểm thử thành công: {model}'
        runtime.gemini.verify_key = ok_verify
        res_ok = await browser.post('/api/gemini', json={'key': standard, 'model': 'gemini-2.5-flash', 'verify': True})
        assert res_ok.status_code == 200 and res_ok.json()['verified'] is True
        assert (await browser.get('/api/state')).json()['gemini_verified'] is True

        async def fail_verify(model=''):
            return False, 'Khóa Gemini không hợp lệ.'
        runtime.gemini.verify_key = fail_verify
        res_fail = await browser.post('/api/gemini', json={'key': authorization, 'model': 'gemini-2.5-flash', 'verify': True})
        assert res_fail.status_code == 200 and res_fail.json()['verified'] is False
        assert (await browser.get('/api/state')).json()['gemini_verified'] is False


async def test_busy_blocks_second_film_and_keeps_existing_job(personal):
    personal.plan.block = asyncio.Event()
    ident = await submit(personal.runtime)
    with pytest.raises(Exception) as error:
        await submit(personal.runtime)
    assert getattr(error.value, 'code') == 'video_busy'
    assert len(personal.runtime.service.jobs) == 1
    await personal.runtime.pause(ident)


async def test_browser_refresh_uses_http_only_session_and_rejects_cross_origin_changes(personal):
    root = Path(__file__).resolve().parents[1]/'windows-server/personal-video'
    app = personal_video_app(personal.runtime, root)
    origin = 'http://127.0.0.1'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as browser:
        auth = {'Authorization': 'Bearer '+personal.runtime.admin_token, 'Origin': origin}
        session = await browser.post('/api/session', headers=auth)
        assert session.status_code == 200
        cookie = session.headers['set-cookie'].lower()
        assert 'httponly' in cookie and 'samesite=strict' in cookie and 'path=/api/' in cookie
        # After a refresh there is no launcher fragment/header, only the browser session.
        state = await browser.get('/api/state')
        assert state.status_code == 200
        assert personal.runtime.browser_token not in state.text
        assert (await browser.post('/api/close', headers={'Origin': 'https://unrelated.invalid'})).status_code == 403
        assert (await browser.post('/api/close')).status_code == 403
        assert (await browser.post('/api/close', headers={'Origin': origin})).status_code == 200
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as stranger:
        assert (await stranger.get('/api/state')).status_code == 401
        assert (await stranger.post('/api/session')).status_code == 401


async def test_completed_film_resume_is_a_no_op_without_extra_ai_or_render(personal):
    ident = await submit(personal.runtime)
    await finish(personal.runtime)
    before = await personal.runtime.service.detail(ident, limit=2000)
    calls = len(personal.plan.calls)
    await personal.runtime.resume(ident)
    assert await personal.runtime.service.detail(ident, limit=2000) == before
    assert len(personal.plan.calls) == calls and not personal.rendered


async def test_pausing_an_old_film_cannot_cancel_another_active_film(personal):
    old = await submit(personal.runtime)
    await finish(personal.runtime)
    personal.plan.block = asyncio.Event()
    current = await submit(personal.runtime)
    while len(personal.plan.calls) < 4:
        await asyncio.sleep(.01)
    with pytest.raises(Exception) as error:
        await personal.runtime.pause(old)
    assert getattr(error.value, 'code') == 'video_not_active'
    assert personal.runtime.active_id == current and personal.runtime.busy
    assert not personal.runtime.runner.done()
    # Active film cannot be deleted while running, but idle film can be deleted cleanly
    with pytest.raises(Exception) as del_err:
        await personal.runtime.delete_film(current)
    assert getattr(del_err.value, 'code') == 'video_busy'
    await personal.runtime.delete_film(old)
    assert old not in personal.runtime.service.jobs
    await personal.runtime.pause(current)
    assert not personal.runtime.busy and personal.runtime.active_id is None
    await personal.runtime.delete_film(current)
    assert not personal.runtime.service.jobs


async def test_gemini_to_chatgpt_partial_restart_preserves_context_and_edits(personal, monkeypatch):
    from app.provider import TranslationError
    runtime=personal.runtime
    gemini_groups=[]
    chat_groups=[]
    class TestGemini:
        configured=True
        async def translate_rows(self, targets, source, context, model):
            gemini_groups.append((targets,context))
            if len(gemini_groups)==2:
                raise TranslationError('video_gemini_overloaded','503',retry_after_ms=120000)
            return {r['id']:'Gemini fixture' for r in targets}, {}
    runtime.gemini=runtime.manager.gemini=TestGemini()
    monkeypatch.setattr(runtime.gemini,'close',personal.plan.close,raising=False)
    async def partial(targets, source, context):
        chat_groups.append((targets,context))
        return {targets[0]['id']:'ChatGPT fixture'}, {}
    personal.plan.translate_rows=partial
    chunks=[b'synthetic']
    async def reader(size):
        return chunks.pop() if chunks else b''
    ident=(await runtime.import_and_start('test.mp4',reader,provider='gemini',gemini_model='gemini-fixture',
        auto_switch=True,film_glossary='小林 = Tiểu Lâm'))[0]['id']
    await finish(runtime)
    state=await runtime.service.detail(ident)
    assert state['status']=='failed' and state['progress']['translated']==11
    assert chat_groups[0]==gemini_groups[1]
    assert chat_groups[0][1]['context'][0]['vi']=='Gemini fixture'
    await runtime.service.edit(ident,[dict(id='cue-12',translation='Đã sửa tay')])
    # New runtime reconstructs both timeline and provider selection from disk.
    reopened=PersonalVideoRuntime(runtime.directory,client=FakePlan(),service_factory=lambda directory,manager,**kw:
        VideoJobService(directory,manager,tools=runtime.service.tools))
    try:
        await reopened.resume(ident)
        await finish(reopened)
        restored=await reopened.service.detail(ident)
        assert restored['status']=='completed' and len(personal.extracted)==1
        assert restored['segments'][12]['translation']=='Đã sửa tay' and restored['segments'][12]['quality']=='user_approved'
        sent={r['id'] for group in reopened.client.calls for r in group}
        assert sent=={f'cue-{i}' for i in range(11,23) if i!=12}
        assert reopened.manager.waits['gemini']>0
    finally:
        await reopened.close()


@pytest.mark.parametrize('status,enabled,expected',[('quota_exceeded',False,0),('provider_unavailable',True,0),
    ('provider_configuration',True,0),('quota_exceeded',True,1)])
async def test_switch_only_on_admitted_error_and_explicit_consent(personal, status, enabled, expected, monkeypatch):
    from app.provider import TranslationError
    runtime=personal.runtime
    runtime.gemini_key='offline-fixture'
    async def reject(*args):
        raise TranslationError(status,'Gemini fixture',retry_after_ms=120000)
    monkeypatch.setattr(runtime.gemini,'translate_rows',reject)
    chat_calls=[]
    async def exhausted(*args):
        chat_calls.append(True)
        raise ChatGPTError('CHATGPT_USAGE_LIMIT','Quota fixture',retry_after_ms=120000)
    personal.plan.translate_rows=exhausted
    chunks=[b'test']
    async def reader(size):
        return chunks.pop() if chunks else b''
    ident=(await runtime.import_and_start('test.mp4',reader,provider='gemini',gemini_model='gemini-offline',auto_switch=enabled))[0]['id']
    await finish(runtime)
    job=await runtime.service.detail(ident)
    assert job['status']=='failed' and not job['outputs'] and job['progress']['translated']==0
    assert len(chat_calls)==expected
    await runtime.resume(ident)
    await finish(runtime)
    assert len(chat_calls)==expected and len(personal.extracted)==1


async def test_translate_button_preserves_reported_speech_on_source_only_fixture(personal, monkeypatch):
    from app.video_media import parse_extracted_subtitles
    source = (Path(__file__).parent/'fixtures/reported-dialogue.zh.srt').read_bytes()
    cues = parse_extracted_subtitles(source, language='zh')
    from dataclasses import replace
    probe = media_jobs.probe_video
    async def fixture_probe(*args, **kwargs):
        return replace(await probe(*args, **kwargs), duration_ms=62000)
    monkeypatch.setattr(media_jobs, 'probe_video', fixture_probe)
    async def extract(*args, **kwargs):
        return cues
    monkeypatch.setattr(media_jobs, 'extract_subtitle_stream', extract)
    runtime = personal.runtime
    root = Path(__file__).resolve().parents[1]/'windows-server/personal-video'
    app = personal_video_app(runtime, root)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as browser:
        response = await browser.post('/api/films', content=b'synthetic', headers={
            'Authorization':'Bearer '+runtime.admin_token, 'X-Video-Name':'reported.mp4'})
        assert response.status_code == 200
        await finish(runtime)
    sent = [r for group in personal.plan.calls for r in group]
    assert len(sent) == len(cues) == 15
    assert [r['text'] for r in sent] == [r.text for r in cues]
    assert all('speaker_label' not in r for r in sent)


@pytest.mark.anyio
async def test_aq_key_verifies_via_count_tokens_and_handles_deprecated_model():
    from app.provider import GeminiProvider, TranslationError
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get('x-goog-api-key'),
                     json.loads(request.content.decode('utf-8')) if request.content else None))
        if 'gemini-2.5-flash' in str(request.url):
            return httpx.Response(404, json={'error': {
                'code': 404, 'status': 'NOT_FOUND',
                'message': 'This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.5-flash-lite.'
            }})
        if request.url.path.endswith(':countTokens'):
            return httpx.Response(200, json={'totalTokens': 2})
        return httpx.Response(200, json={
            'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps({
                'translations': [{'id': 'c1', 'translation': 'Xin chào'}]
            })}]}}],
            'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5},
        })

    aq_key = 'AQ.Ab8RN6SyntheticStudioTestKey1234567890_abcdefg'
    provider = GeminiProvider(lambda: aq_key, transport=httpx.MockTransport(handler))
    try:
        ok_old, msg_old = await provider.verify_key('gemini-2.5-flash')
        assert ok_old is False
        assert 'gemini-3.5-flash-lite' in msg_old

        ok, msg = await provider.verify_key('gemini-3.5-flash-lite')
        assert ok is True
        assert seen[-1][0] == 'POST'
        assert seen[-1][1] == 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:countTokens'
        assert seen[-1][2] == aq_key

        translated, usage = await provider.translate_rows(
            [{'id': 'c1', 'text': '你好'}], 'zh', {'context': [], 'turn_order': ['c1']}, 'gemini-3.5-flash-lite')
        assert translated == {'c1': 'Xin chào'}
        assert usage['provider_calls'] == 1
        assert seen[-1][1] == 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent'

        with pytest.raises(TranslationError) as exc:
            await provider.translate_rows(
                [{'id': 'c1', 'text': '你好'}], 'zh', {'context': [], 'turn_order': ['c1']}, 'gemini-2.5-flash')
        assert exc.value.code == 'provider_configuration'
        assert 'gemini-3.5-flash-lite' in str(exc.value)
    finally:
        await provider.close()


@pytest.mark.anyio
async def test_phase1_repeat_cache_skips_pronoun_neutral_and_keeps_pronouns(tmp_path, monkeypatch):
    import app.personal_video as pv
    monkeypatch.setattr(pv, 'LONG_OCR_REQUEST_INTERVAL', 0.)
    sent_ids = []

    class FakeGemini:
        configured = True
        async def translate_rows(self, targets, source, dialogue, model):
            sent_ids.extend(t['id'] for t in targets)
            return {t['id']: 'Vi:' + t['text'] for t in targets}, {'input_tokens': 10, 'output_tokens': 5}
        async def close(self):
            pass

    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=FakeGemini())
    job = dict(long_ocr=True, options={'source': 'zh'}, progress={'ai_calls': 0, 'cache_hits': 0})
    rows = [
        dict(id='c1', start_ms=0, end_ms=1000, text='谢谢', translation='Cảm ơn'),
        dict(id='c2', start_ms=1000, end_ms=2000, text='我错了', translation='Tôi sai rồi'),
        dict(id='c3', start_ms=2000, end_ms=3000, text='谢谢', translation=''),
        dict(id='c4', start_ms=3000, end_ms=4000, text='我错了', translation=''),
    ]

    class Service:
        async def _write_timeline(self, job, rows):
            pass
        async def _save(self, job):
            pass

    async def ready(stage):
        pass

    try:
        await runtime.manager.translate_timeline(Service(), job, rows, ready)
        assert rows[2]['translation'] == 'Cảm ơn'
        assert rows[2]['translation_provider'] == 'gemini_cache'
        assert job['progress']['cache_hits'] == 1
        assert sent_ids == ['c4']
    finally:
        await runtime.close()


@pytest.mark.anyio
async def test_phase2_balanced_multi_key_runs_batches_in_parallel(tmp_path, monkeypatch):
    import app.personal_video as pv
    monkeypatch.setattr(pv, 'LONG_OCR_REQUEST_INTERVAL', 0.)
    in_flight = 0
    max_in_flight = 0

    class ParallelGemini:
        configured = True
        async def translate_rows(self, targets, source, dialogue, model):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return {t['id']: 'Vi:' + t['text'] for t in targets}, {'input_tokens': 10, 'output_tokens': 5}
        async def close(self):
            pass

    runtime = PersonalVideoRuntime(tmp_path, client=FakePlan(), gemini=ParallelGemini())
    runtime.vault.configure(
        slots_updates={1: 'AIzaSySyntheticKeyOne1234567890', 2: 'AIzaSySyntheticKeyTwo1234567890'},
        mode='BALANCED',
        model='gemini-3.5-flash-lite',
    )
    job = dict(long_ocr=True, options={'source': 'zh'}, progress={'ai_calls': 0, 'cache_hits': 0})
    # Two separate scenes (5s gap) so windows() yields 2 independent batches
    rows = [
        dict(id='s1', start_ms=0, end_ms=1000, text='第一场', translation=''),
        dict(id='s2', start_ms=7000, end_ms=8000, text='第二场', translation=''),
    ]

    class Service:
        async def _write_timeline(self, job, rows):
            pass
        async def _save(self, job):
            pass

    async def ready(stage):
        pass

    try:
        await runtime.manager.translate_timeline(Service(), job, rows, ready)
        assert max_in_flight == 2
        assert all(r['translation'].startswith('Vi:') for r in rows)
    finally:
        await runtime.close()
