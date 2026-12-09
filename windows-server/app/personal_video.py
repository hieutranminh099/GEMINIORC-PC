"""Loopback-only, upload-to-result personal workflow using existing video stages."""
from __future__ import annotations

import asyncio
import json
import time
import math
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import secrets
import re
from types import SimpleNamespace
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .chatgpt_plan import ChatGPTError, ChatGPTPlanClient
from .provider import GeminiProvider, TranslationError
from .video_dialogue import INSTRUCTIONS, cue_text, scenes, translation_schema, windows
from .video_jobs import _atomic_json
from .resources import ResourceManager
from .storage import Store
from .translation_memory import TranslationMemoryManager
from .video_jobs import MAX_VIDEO_BYTES, VideoJobService, VideoOptions
from .video_media import VideoMediaError, discover_tools, validate_roi


LONG_OCR_MAX_CUES = 10
LONG_OCR_INPUT_BUDGET = 16000
LONG_OCR_REQUEST_INTERVAL = 1.
LONG_OCR_ATTEMPTS = 3
LONG_OCR_MAX_RETRY_WAIT = 60.


class LocalCooldown(TranslationError):
    """No provider request was issued."""


class PersonalVideoManager:
    """Adapter to the established checkpoint/media runner, with an isolated store."""
    def __init__(self, store, client, directory, gemini):
        self.store, self.client = store, client
        self.provider = self
        self.route = 'chatgpt'
        self.gemini = gemini
        self.gemini_model = ''
        self.directory = directory
        self.cooldown_file = directory/'provider-waits.json'
        saved = json.loads(self.cooldown_file.read_text('utf-8')) if self.cooldown_file.exists() else {}
        self.waits = saved.get('deadlines', saved)
        self.wait_reasons = saved.get('reasons', {})
        self.checkpoint_model = client.selected_model
        self.resources = ResourceManager(slots=1)
        self.memory = TranslationMemoryManager(store)
        self.revision = 0
        self.contexts = {}
        self.next_gemini_request = 0.

    @property
    def configured(self):
        return self.client.configured if self.route == 'chatgpt' else self.gemini.configured

    def settings(self):
        # The existing media runner's 'api' gate denotes an official backend.
        # This store is never shared with the Gemini/Live store or its cache.
        return SimpleNamespace(provider='api', memory_enabled=False,
            fast_model=self.checkpoint_model, smart_model=self.checkpoint_model,
            quality_model=self.checkpoint_model)

    def require_revision(self, revision):
        if revision != self.revision:
            raise ChatGPTError('CHATGPT_CONNECTION_CHANGED', 'Kết nối thay đổi. Tiến độ được giữ để tiếp tục.')

    async def _request(self, provider, targets, source, dialogue, on_send=None):
        delay = self.waits.get(provider, 0)-time.time()
        if delay > 0:
            raise LocalCooldown(self.wait_reasons.get(provider, 'provider_cooldown'), f'{provider} đang chờ đến hạn gửi lại.',
                                   retry_after_ms=math.ceil(delay*1000))
        if provider == 'chatgpt' and not self.client.configured:
            raise ChatGPTError('CHATGPT_PLAN_DISABLED', 'Hãy đăng nhập và cấp quyền dùng gói ChatGPT.')
        try:
            if provider == 'gemini':
                if on_send:
                    on_send()
                return await self.gemini.translate_rows(targets, source, dialogue, self.gemini_model)
            if not self.client.models:
                await self.client.list_models()
            return await self.client.translate_rows(targets, source, dialogue)
        except TranslationError as error:
            if error.retry_after_ms:
                self.waits[provider] = time.time()+error.retry_after_ms/1000
                self.wait_reasons[provider] = error.code
                _atomic_json(self.cooldown_file, dict(deadlines=self.waits, reasons=self.wait_reasons))
            raise

    def _gemini_delay(self):
        delay = max(self.next_gemini_request - time.monotonic(),
                    self.waits.get('gemini', 0) - time.time(), 0.)
        blocked = getattr(self.gemini, 'availability_error', lambda: None)()
        if blocked and blocked.retry_after_ms:
            delay = max(delay, blocked.retry_after_ms / 1000)
        return delay

    async def _translate_long_group(self, service, job, rows, group, context, ready, stage, scene_rows=None):
        scene_rows = group if scene_rows is None else scene_rows
        pending = [row for row in group if not row.get('translation', '').strip()
                   and row.get('quality') != 'user_approved']
        started = time.monotonic()
        split = False
        try:
            attempt = 0
            def count_request():
                nonlocal attempt
                attempt += 1
                job['progress']['ai_calls'] += 1
                self.next_gemini_request = time.monotonic() + LONG_OCR_REQUEST_INTERVAL

            while attempt < LONG_OCR_ATTEMPTS:
                if not pending:
                    return
                targets = [cue_text(row) for row in pending]
                source = job['options']['source']
                # UTF-8 bytes give a conservative local estimate without an
                # additional provider request. Include system text and schema.
                target_ids = {r['id'] for r in targets}
                order = context.get('turn_order', [])
                references = {r['id']: r for r in context.get('context', [])}
                neighbors = set()
                for index, ident in enumerate(order):
                    if ident in target_ids:
                        neighbors.update(order[max(0,index-2):index+3])
                neighbors -= target_ids
                for row in scene_rows:
                    if row['id'] in neighbors:
                        item = cue_text(row, 300)
                        if row.get('translation'):
                            item.update(vi=row['translation'][:300], approved=row.get('quality')=='user_approved')
                        references[row['id']] = item
                dialogue = dict(context, context=[references[i] for i in order if i in references
                                                  and i in neighbors and i not in target_ids])
                payload = dict(targets=targets, source_language=source, **dialogue)
                def estimate():
                    return len(json.dumps([INSTRUCTIONS, payload, translation_schema(targets)],
                                          ensure_ascii=False).encode('utf-8'))
                estimated = estimate()
                if len(pending) == 1 and estimated > LONG_OCR_INPUT_BUDGET:
                    for ref in dialogue['context']:
                        for key in ('text', 'vi'):
                            if key in ref:
                                ref[key] = ref[key][:80]
                    estimated = estimate()
                if len(targets) > LONG_OCR_MAX_CUES or estimated > LONG_OCR_INPUT_BUDGET:
                    if len(pending) == 1:
                        raise VideoMediaError('translation_budget', 'Một câu và ngữ cảnh vượt ngân sách dịch Gemini.')
                    split = True
                    middle = len(pending) // 2
                    await self._translate_long_group(service, job, rows, pending[:middle], context, ready, stage, scene_rows)
                    await self._translate_long_group(service, job, rows, pending[middle:], context, ready, stage, scene_rows)
                    return
                delay = self._gemini_delay()
                if delay > LONG_OCR_MAX_RETRY_WAIT:
                    raise TranslationError('provider_cooldown',
                        f'Gemini yêu cầu chờ {math.ceil(delay)} giây. Đã lưu tiến độ.',
                        retry_after_ms=math.ceil(delay*1000))
                if delay:
                    await asyncio.sleep(delay)
                    continue
                await ready(stage)
                async with self.resources.permit('video'):
                    if self._gemini_delay() > 0:
                        continue
                    try:
                        accepted, usage = await self._request('gemini', targets, source, dialogue, on_send=count_request)
                    except LocalCooldown:
                        continue
                    except TranslationError as error:
                        if (attempt == LONG_OCR_ATTEMPTS or error.code not in
                                {'quota_exceeded', 'video_gemini_overloaded', 'provider_unavailable'}):
                            raise
                        self.next_gemini_request = max(self.next_gemini_request,
                            time.monotonic() + (error.retry_after_ms / 1000 if error.retry_after_ms else 2 ** (attempt-1)))
                        continue
                for row in pending:
                    text = accepted.get(row['id'])
                    if isinstance(text, str) and 0 < len(text.strip()) <= 8000:
                        row.update(translation=text.strip(), quality='draft', translation_provider='gemini')
                pending = [row for row in pending if not row.get('translation', '').strip()]
                for key in ('input_tokens', 'output_tokens'):
                    job['progress'][key] = job['progress'].get(key, 0) + usage.get(key, 0)
                if stage == 'translating':
                    job['progress']['percent'] = round(100 * sum(bool(r.get('translation')) for r in rows) / len(rows), 1)
                await service._write_timeline(job, rows)
            if pending:
                raise VideoMediaError('invalid_mapping', 'Gemini vẫn thiếu ID sau khi thử lại. Đã lưu những câu hợp lệ.')
        finally:
            if not split:
                progress = job['progress']
                progress['translation_elapsed_s'] = progress.get('translation_elapsed_s', 0.) + time.monotonic() - started

    async def translate_timeline(self, service, job, rows, ready, *, draft=False, horizon=None):
        source = job['options']['source']
        visible = rows if horizon is None else rows[:horizon]
        for group, context in windows(visible, job.get('scene_notes', ''), job.get('film_glossary', ''), hold_back=2 if draft else 0):
            stage = 'extracting' if draft else 'translating'
            if job.get('long_ocr'):
                await self._translate_long_group(service, job, rows, group, context, ready, stage)
                continue
            await ready(stage)
            targets = [cue_text(r) for r in group]
            provider = job.get('active_provider', 'chatgpt')
            async with self.resources.permit('video'):
                try:
                    accepted, usage = await self._request(provider, targets, source, context)
                except TranslationError as error:
                    job['progress']['ai_calls'] += getattr(error, 'diagnostics', {}).get('provider_calls', 0)
                    if (provider != 'gemini' or not job.get('auto_switch') or
                            error.code not in {'quota_exceeded', 'video_gemini_overloaded'}):
                        raise
                    job['active_provider'] = provider = 'chatgpt'
                    await service._save(job)
                    accepted, usage = await self._request(provider, targets, source, context)
            for row in group:
                if row['id'] in accepted:
                    row.update(translation=accepted[row['id']], quality='draft', translation_provider=provider)
            for key in ('input_tokens','output_tokens'):
                job['progress'][key] = job['progress'].get(key, 0)+usage.get(key, 0)
            job['progress']['ai_calls'] += usage.get('provider_calls', 1)
            if not draft:
                job['progress']['percent'] = round(100*sum(bool(r.get('translation')) for r in rows)/len(rows), 1)
            await service._write_timeline(job, rows)
            if any(not r.get('translation') for r in group):
                raise VideoMediaError('invalid_mapping', 'Đã lưu các ID hợp lệ. Tiếp tục để dịch các câu còn thiếu.')
        if not draft and any(not r.get('translation','').strip() for r in rows):
            raise VideoMediaError('untranslated', 'Còn câu chưa có bản dịch. Kiểm tra timeline trước khi xuất.')


class PersonalVideoRuntime:
    def __init__(self, directory, *, client=None, gemini=None, media_roots=(), service_factory=VideoJobService):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.client = client or ChatGPTPlanClient(self.directory/'chatgpt')
        self.store = Store(self.directory/'project-store')
        self.gemini_key = ''
        self.gemini = gemini or GeminiProvider(lambda: self.gemini_key)
        self.manager = PersonalVideoManager(self.store, self.client, self.directory, self.gemini)
        self.service = service_factory(self.directory/'films', self.manager, tools=discover_tools(media_roots))
        self.service.runtime_roots = list(map(Path, media_roots)) + self.service.runtime_roots
        self.admin_token = secrets.token_urlsafe(32)
        self.browser_token = secrets.token_urlsafe(32)
        self.port = 0
        self.runner = None
        self.active_id = None
        self.uploading = False
        self.lock = asyncio.Lock()

    @property
    def busy(self):
        return self.uploading or self.runner is not None and not self.runner.done()

    def require_idle(self):
        if self.busy:
            raise VideoMediaError('video_busy', 'Đang xử lý phim. Tạm dừng hoặc đợi hoàn tất trước khi đổi kết nối.')

    async def prepare(self, job):
        provider = job.get('active_provider', 'chatgpt')
        self.manager.route = provider
        self.manager.gemini_model = job.get('gemini_model', '')
        if not self.manager.configured:
            raise ChatGPTError('CHATGPT_PLAN_DISABLED' if provider=='chatgpt' else 'no_api_key',
                               'Chưa cấp quyền cho nhà cung cấp đã chọn.')
        if provider == 'chatgpt' and not self.client.models:
            await self.client.list_models()
        # Legacy projects retain their checkpoint identity across model/provider changes.
        self.manager.checkpoint_model = job.get('translation_model') or 'film-dialogue-v2'

    async def import_and_start(self, name, reader, source='zh', *, provider='chatgpt', auto_switch=False,
                               scene_notes='', film_glossary='', gemini_model='', enqueue=False, series='', long_ocr=False):
        async with self.lock:
            if not enqueue:
                self.require_idle()
            if long_ocr and (source != 'zh' or provider != 'gemini' or auto_switch or enqueue):
                raise VideoMediaError('invalid_long_ocr', 'Video dài dùng một phim tiếng Trung và Gemini API.')
            if enqueue and not re.fullmatch(r'[a-f0-9-]{36}', series):
                raise VideoMediaError('invalid_series','Thiếu mã bộ phim.')
            if provider not in ('chatgpt','gemini'):
                raise VideoMediaError('provider_invalid', 'Chọn ChatGPT hoặc Gemini.')
            if provider=='gemini' and (not self.gemini.configured or not re.fullmatch(r'gemini-[a-z0-9.-]{1,90}',gemini_model)):
                raise VideoMediaError('gemini_configuration','Cần khóa và model Gemini do bạn chọn cho phiên này.')
            if (provider=='chatgpt' or auto_switch) and not self.client.configured:
                raise ChatGPTError('CHATGPT_PLAN_DISABLED','Cần cấp quyền dùng gói ChatGPT trước khi chọn phim.')
            if len(scene_notes)>4000 or len(film_glossary)>1600:
                raise VideoMediaError('invalid_context','Ghi chú phim quá dài.')
            try:
                list(scenes([],scene_notes))
            except ValueError as error:
                raise VideoMediaError('invalid_context', str(error)) from None
            self.uploading = True
            try:
                public = await self.service.import_upload(name, reader)
                job = self.service._job(public['id'])
                early = long_ocr or os.getenv('GEMINI_OCR_EARLY_DRAFTS') == '1'
                job.update(early_drafts=early, overlap_drafts=long_ocr or (early and os.getenv('GEMINI_OCR_OVERLAP_DRAFTS') == '1'), active_provider=provider, auto_switch=auto_switch and provider=='gemini',
                           gemini_model=gemini_model, scene_notes=scene_notes, film_glossary=film_glossary,
                           options=VideoOptions(source=source, method='ocr' if long_ocr else 'auto', use_memory=False, private=True, save_memory=False).model_dump(),
                           queue_pending=enqueue, series=series if enqueue else '')
                if long_ocr:
                    job['long_ocr'] = True
                await self.service._save(job)
                if not enqueue and not long_ocr:
                    await self._start_job(job)
                return self.service.list_jobs()
            finally:
                self.uploading = False

    async def check_ocr(self, ident, timestamp_ms, roi):
        async with self.lock:
            self.require_idle()
            job = self.service._job(ident)
            if not job.get('long_ocr') or job['status'] != 'imported':
                raise VideoMediaError('invalid_preview_job', 'Thử OCR trước khi bắt đầu quét phim dài.')
            if type(timestamp_ms) is not int or not 0 <= timestamp_ms < job['metadata']['duration_ms']:
                raise VideoMediaError('invalid_preview_time', 'Mốc thử OCR phải nằm trong thời lượng phim.')
            roi = validate_roi(roi)
            from .video_ocr import RapidOcrRecognizer, preview_ocr
            factory = self.service.recognizer_factory or (lambda language: RapidOcrRecognizer(language, dense=True))
            recognizer = await asyncio.to_thread(factory, 'zh')
            pts, observation, jpeg = await preview_ocr(self.service._path(ident)/job['input'],
                self.service.tools, self.service._metadata(job), roi, timestamp_ms, recognizer)
            job['options']['roi'] = roi
            job['ocr_preview_checked'] = bool(observation.text.strip())
            job['ocr_preview_at'] = timestamp_ms
            job['ocr_preview_id'] = secrets.token_hex(16)
            await self.service._save(job)
            return dict(preview_id=job['ocr_preview_id'], timestamp_ms=pts, text=observation.text, confidence=observation.confidence, jpeg=jpeg)

    async def _start_job(self, job):
        if job.get('long_ocr') and job['status'] == 'imported' and not job.get('ocr_preview_checked'):
            raise VideoMediaError('ocr_preview_required', 'Thử OCR tại một cảnh có chữ trước khi quét.')
        await self.prepare(job)
        await self.service.start(job['id'], job['options'])
        job['queue_pending'] = False
        await self.service._save(job)
        self.active_id = job['id']
        self.runner = asyncio.create_task(self._finish(job['id']), name='personal-film')

    async def _finish(self, ident):
        try:
            await self.service.task
            if self.service._job(ident)['status'] != 'ready':
                return
            await self.service.export(ident, dict(format='srt'))
            job = self.service._job(ident)
            job['status'] = 'completed'
            job['progress']['stage'] = 'completed'
            await self.service._save(job)
            async with self.lock:
                pending = sorted((j for j in self.service.jobs.values() if j.get('queue_pending') and j.get('series')==job.get('series') and j['status']=='imported'), key=lambda j:j['created_at'])
                if pending and not self.service.closed:
                    next_job = pending[0]
                    try:
                        await self._start_job(next_job)
                    except (VideoMediaError, TranslationError) as error:
                        next_job.update(status='failed', error=str(error), error_code=error.code)
                        await self.service._save(next_job)
        except asyncio.CancelledError:
            job = self.service._job(ident)
            job.update(status='interrupted' if self.service.closed else 'cancelled',
                error='Đã lưu tiến độ. Có thể tiếp tục phần chưa hoàn tất.')
            await self.service._save(job)
            raise
        except (VideoMediaError, ChatGPTError) as error:
            job = self.service._job(ident)
            job.update(status='failed', error=str(error), error_code=error.code)
            await self.service._save(job)
        except Exception:
            job = self.service._job(ident)
            job.update(status='failed', error='Chưa xuất được kết quả. Nguồn và tiến độ đã lưu được giữ.', error_code='PERSONAL_EXPORT_FAILED')
            await self.service._save(job)
        finally:
            if self.active_id == ident:
                self.active_id = None

    async def resume(self, ident, preview_id=None, confirm_blank=False):
        async with self.lock:
            self.require_idle()
            job = self.service._job(ident)
            outputs = job.get('outputs', {})
            if job['status'] == 'completed' and all(kind in outputs and
                    (self.service._path(ident)/outputs[kind]).is_file() for kind in ('srt',)):
                return  # A completed film must not consume AI or render space again.
            if job.get('long_ocr') and job['status'] == 'imported':
                if not preview_id or preview_id != job.get('ocr_preview_id'):
                    raise VideoMediaError('ocr_preview_required', 'Thử lại đúng vùng chữ và mốc đang chọn.')
                if confirm_blank:
                    job['ocr_preview_checked'] = True
            await self._start_job(job)

    async def render_mp4(self, ident):
        async with self.lock:
            self.require_idle()
            job = self.service._job(ident)
            if 'mp4' in job['outputs']:
                return
            await self.service.export(ident, dict(format='mp4', quality='balanced'))
            self.active_id = ident
            self.runner = asyncio.create_task(self._finish(ident), name='personal-render')

    async def pause(self, ident):
        # Cancel cooperatively to persist the existing checkpoint and admit a later resume.
        async with self.lock:
            self.service._job(ident)
            if self.active_id != ident:
                raise VideoMediaError('video_not_active', 'Phim này không phải phim đang xử lý. Hãy làm mới danh sách.')
            await self.service.action(ident, 'cancel')
            if self.runner and not self.runner.done():
                self.runner.cancel()
                await asyncio.gather(self.runner, return_exceptions=True)

    async def close(self):
        await self.service.close()
        if self.runner and not self.runner.done():
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
        await self.manager.memory.flush()
        await self.gemini.close()
        await self.client.close()
        self.store.close()


def personal_video_app(runtime, static_path):
    @asynccontextmanager
    async def lifespan(app):
        yield
        await runtime.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost', 'testserver'])

    @app.middleware('http')
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    cookie_name = 'personal_video_'+str(runtime.port)

    def admin(request: Request, authorization: str = Header(default='')):
        header_valid = secrets.compare_digest(authorization.encode('utf-8'), ('Bearer '+runtime.admin_token).encode('utf-8'))
        cookie_valid = secrets.compare_digest(request.cookies.get(cookie_name, '').encode('utf-8'), runtime.browser_token.encode('utf-8'))
        if not (header_valid or cookie_valid):
            raise HTTPException(401, 'Mở app bằng lối tắt Dịch phim cá nhân trên máy.')
        origin = request.headers.get('origin')
        expected_origin = str(request.base_url).rstrip('/')
        if origin is not None and origin != expected_origin or (
                not header_valid and request.method not in {'GET', 'HEAD', 'OPTIONS'} and origin != expected_origin):
            raise HTTPException(403, 'Yêu cầu phải xuất phát từ cửa sổ Dịch phim cá nhân.')

    @app.exception_handler(ChatGPTError)
    @app.exception_handler(VideoMediaError)
    async def failure(request, error):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=409 if error.code == 'video_busy' else 400,
            content=dict(error=str(error), code=error.code))

    @app.get('/')
    async def index():
        return FileResponse(Path(static_path)/'index.html')

    @app.post('/api/session', dependencies=[Depends(admin)])
    async def session(request: Request):
        # Exchange the launcher capability for an HTTP-only, same-site browser session.
        # OAuth credentials remain server-side; reloading this page needs no new sign-in.
        from fastapi.responses import JSONResponse
        response = JSONResponse(dict(ok=True))
        response.set_cookie(cookie_name, runtime.browser_token, httponly=True, samesite='strict', path='/api/')
        return response

    @app.get('/auth/callback')
    async def callback(request: Request):
        try:
            if any(len(request.query_params.getlist(key)) != 1 for key in ('state', 'code', 'client_id', 'error') if key in request.query_params):
                raise ChatGPTError('CHATGPT_CALLBACK_INVALID', 'Lượt đăng nhập không hợp lệ.')
            await runtime.client.finish_sign_in(dict(request.query_params))
            runtime.client.last_error = ''
            message = 'Đã kết nối tài khoản. Quay lại cửa sổ Dịch phim cá nhân để chọn phim.'
            if not runtime.client.configured:
                message = 'Đã đăng nhập nhưng chưa được cấp quyền dùng gói ChatGPT. Quay lại app để kiểm tra.'
            return HTMLResponse('<!doctype html><html lang="vi"><meta charset="utf-8"><title>Kết nối ChatGPT</title><body><h1>'+message+'</h1></body></html>')
        except ChatGPTError as error:
            runtime.client.last_error = str(error)
            # Never reflect callback parameters or provider diagnostic text into HTML.
            return HTMLResponse('<!doctype html><html lang="vi"><meta charset="utf-8"><title>Kết nối chưa hoàn tất</title><body><h1>Chưa kết nối được. Quay lại app để xem nguyên nhân và thử lại.</h1></body></html>', status_code=400)

    @app.get('/api/state', dependencies=[Depends(admin)])
    async def state():
        return dict(account=runtime.client.public_state(), jobs=runtime.service.list_jobs(), gemini_ready=runtime.gemini.configured, waits=runtime.manager.waits, busy=bool(runtime.busy), active_id=runtime.active_id,
            media_ready=runtime.service.tools is not None, data_location=str(runtime.directory))

    @app.post('/api/account/login', dependencies=[Depends(admin)])
    async def login(plan: bool = False):
        async with runtime.lock:
            runtime.require_idle()
            return dict(url=runtime.client.begin_sign_in(f'http://127.0.0.1:{runtime.port}/auth/callback', plan=plan))

    @app.post('/api/account/models', dependencies=[Depends(admin)])
    async def models():
        async with runtime.lock:
            runtime.require_idle()
            try:
                await runtime.client.list_models()
                runtime.client.last_error = ''
            except ChatGPTError as error:
                runtime.client.last_error = str(error)
                raise
        return runtime.client.public_state()

    @app.post('/api/account/model', dependencies=[Depends(admin)])
    async def model(request: Request):
        async with runtime.lock:
            runtime.require_idle()
            data = await request.json()
            runtime.client.select_model(data.get('model'))
        return runtime.client.public_state()

    @app.post('/api/account/logout', dependencies=[Depends(admin)])
    async def logout():
        async with runtime.lock:
            runtime.require_idle()
            revoked = await runtime.client.disconnect()
        return dict(revoked=revoked)

    @app.post('/api/gemini', dependencies=[Depends(admin)])
    async def gemini(request: Request):
        async with runtime.lock:
            runtime.require_idle()
            key = (await request.json()).get('key', '')
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{10,150}', key):
                raise VideoMediaError('invalid_key', 'Khóa Gemini không hợp lệ.')
            runtime.gemini_key = key
        return dict(ok=True)

    @app.post('/api/films', dependencies=[Depends(admin)])
    async def upload(request: Request, source: str = 'zh', x_video_name: str = Header(default=''),
                     provider: str = 'chatgpt', auto_switch: bool = False, enqueue: bool = False,
                     gemini_model: str = '', series: str = '', long_ocr: bool = False, x_film_glossary: str = Header(default=''), x_scene_notes: str = Header(default='')):
        if source not in {'zh', 'ja', 'ko', 'en'}:
            raise VideoMediaError('invalid_source', 'Ngôn ngữ nguồn chưa được hỗ trợ.')
        try:
            length = int(request.headers.get('content-length', '0'))
        except ValueError:
            raise VideoMediaError('upload_limit', 'Dung lượng tệp chưa hợp lệ.') from None
        if length < 0 or length > MAX_VIDEO_BYTES:
            raise VideoMediaError('upload_limit', 'Tệp phim vượt dung lượng cho phép.')
        stream = request.stream().__aiter__()
        carry = b''
        async def reader(size):
            nonlocal carry
            while not carry:
                carry = await anext(stream, b'')
                if not carry:
                    return b''
            result, carry = carry[:size], carry[size:]
            return result
        # Raw streaming avoids spooling a whole film into the Windows C: temp folder.
        return await runtime.import_and_start(unquote(x_video_name)[:300], reader, source, provider=provider, auto_switch=auto_switch,
            gemini_model=gemini_model, enqueue=enqueue, series=series, long_ocr=long_ocr, film_glossary=unquote(x_film_glossary), scene_notes=unquote(x_scene_notes))

    @app.post('/api/films/{ident}/ocr-preview', dependencies=[Depends(admin)])
    async def ocr_preview(ident: str, request: Request):
        data = await request.json()
        if not isinstance(data, dict):
            raise VideoMediaError('invalid_preview', 'Nhập mốc và vùng thử OCR.')
        return await runtime.check_ocr(ident, data.get('timestamp_ms'), data.get('roi'))

    @app.post('/api/films/{ident}/resume', dependencies=[Depends(admin)])
    async def resume(ident: str, preview_id: str = '', confirm_blank: bool = False):
        await runtime.resume(ident, preview_id, confirm_blank)
        return dict(ok=True)

    @app.post('/api/films/{ident}/pause', dependencies=[Depends(admin)])
    async def pause(ident: str):
        await runtime.pause(ident)
        return dict(ok=True)

    @app.post('/api/films/{ident}/mp4', dependencies=[Depends(admin)])
    async def mp4(ident: str):
        await runtime.render_mp4(ident)
        return dict(ok=True)

    @app.get('/api/films/{ident}/ocr-review', dependencies=[Depends(admin)])
    async def ocr_review(ident: str, offset: int = 0):
        runtime.service._job(ident)
        rows = await runtime.service.preview_rows(ident)
        flagged = [dict(timestamp_ms=row['start_ms'], text=row['text']) for row in rows
                   if row.get('review_required')]
        offset = max(0, offset)
        return dict(total=len(flagged), rows=flagged[offset:offset+50])

    @app.get('/api/films/{ident}/captions', dependencies=[Depends(admin)])
    async def captions(ident: str):
        runtime.service._job(ident)
        rows = await runtime.service.preview_rows(ident)
        return [dict(start=r['start_ms'], end=r['end_ms'], text=r['translation'])
                for r in rows if r.get('translation')]

    @app.post('/api/close', dependencies=[Depends(admin)])
    async def close():
        if hasattr(runtime, 'request_shutdown'):
            runtime.request_shutdown()
        return dict(ok=True)

    @app.get('/api/video/files/{ident}/{kind}')
    async def download(ident: str, kind: str, token: str = ''):
        if kind not in {'mp4', 'srt', 'source'}:
            raise HTTPException(404)
        path = runtime.service.file(ident, kind, token)
        if kind == 'source':
            return FileResponse(path)
        source_name = Path(runtime.service._job(ident)['name']).stem
        title = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', '_', source_name).strip(' .')[:150] or 'Phim'
        return FileResponse(path, filename=title+'.vi.'+kind, content_disposition_type='attachment')

    app.mount('/assets', StaticFiles(directory=static_path), name='personal-assets')
    return app
