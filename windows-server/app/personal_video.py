"""Loopback-only, upload-to-result personal workflow using existing video stages."""
from __future__ import annotations

import asyncio
import inspect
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
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .chatgpt_plan import ChatGPTError, ChatGPTPlanClient
from .gemini_vault import GeminiKeyVault
from .google_drive_sync import DriveSyncError, GoogleDriveSync
from .movie_library import MovieLibrary, default_subtitle_style, normalize_subtitle_style
from .provider import GeminiProvider, TranslationError
from .video_dialogue import INSTRUCTIONS, cue_text, reusable_translation_key, scenes, translation_schema, windows
from .video_jobs import _atomic_json
from .resources import ResourceManager
from .storage import Store
from .translation_memory import TranslationMemoryManager
from .video_jobs import MAX_VIDEO_BYTES, VideoJobService, VideoOptions
from .video_media import VideoMediaError, discover_tools, preview_frame, validate_roi


LONG_OCR_MAX_CUES = 20
LONG_OCR_INPUT_BUDGET = 28000
LONG_OCR_REQUEST_INTERVAL = 0.4
LONG_OCR_ATTEMPTS = 3
LONG_OCR_OVERLOAD_EXTRA_RETRIES = 2
LONG_OCR_MAX_RETRY_WAIT = 60.


class LocalCooldown(TranslationError):
    """No provider request was issued."""


class PersonalVideoManager:
    """Adapter to the established checkpoint/media runner, with an isolated store."""
    def __init__(self, store, client, directory, gemini, vault=None):
        self.store, self.client = store, client
        self.provider = self
        self.route = 'chatgpt'
        self.gemini = gemini
        self.vault = vault
        self.active_gemini_key = ''
        self.gemini_model = ''
        self.gemini_verified = False
        self.directory = directory
        self.cooldown_file = directory/'provider-waits.json'
        saved = json.loads(self.cooldown_file.read_text('utf-8')) if self.cooldown_file.exists() else {}
        self.waits = saved.get('deadlines', saved)
        self.wait_reasons = saved.get('reasons', {})
        self.checkpoint_model = client.selected_model
        self.resources = ResourceManager(slots=3, max_video=3)
        self.memory = TranslationMemoryManager(store)
        self.revision = 0
        self.contexts = {}
        self.next_gemini_request = 0.
        self.next_key_request = {}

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
                slot, selected_key = (self.vault.next_key() if self.vault else (1, ''))
                if selected_key:
                    self.active_gemini_key = selected_key
                    key_wait = self.next_key_request.get(slot, 0.) - time.monotonic()
                    if key_wait > 0:
                        await asyncio.sleep(key_wait)
                    self.next_key_request[slot] = time.monotonic() + LONG_OCR_REQUEST_INTERVAL
                if on_send:
                    on_send()
                try:
                    if selected_key and 'api_key' in inspect.signature(self.gemini.translate_rows).parameters:
                        result = await self.gemini.translate_rows(
                            targets, source, dialogue, self.gemini_model, api_key=selected_key)
                    else:
                        result = await self.gemini.translate_rows(targets, source, dialogue, self.gemini_model)
                except TranslationError as err:
                    if self.vault and selected_key and err.code in {'quota_exceeded', 'video_gemini_overloaded'}:
                        cd_s = (err.retry_after_ms / 1000) if err.retry_after_ms else 15.
                        self.vault.record_cooldown(selected_key, cd_s)
                        # If another key in the multi-key pool is immediately available, avoid blocking globally.
                        if self.vault.min_cooldown_remaining() <= 0.:
                            raise TranslationError(err.code, err.args[0], retry_after_ms=50) from None
                    raise
                if self.vault and selected_key:
                    self.vault.clear_cooldown(selected_key)
                    self.vault.set_verified(slot, True)
                self.gemini_verified = True
                return result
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
        # In multi-key BALANCED mode with >=2 ready keys, per-key pacing handles
        # throttling inside _request() so concurrent workers don't serialize.
        multi_balanced = bool(self.vault and self.vault.mode == 'BALANCED' and len(self.vault.slots) >= 2)
        if self.vault and len(self.vault.slots) > 1 and self.vault.min_cooldown_remaining() <= 0.:
            _, ready_key = self.vault.next_key()
            if ready_key and ready_key != self.active_gemini_key:
                self.active_gemini_key = ready_key
            if multi_balanced:
                return max(self.waits.get('gemini', 0) - time.time(), 0.)
        delay = max(self.next_gemini_request - time.monotonic(),
                    self.waits.get('gemini', 0) - time.time(), 0.)
        blocked = getattr(self.gemini, 'availability_error', lambda: None)()
        if blocked and blocked.retry_after_ms:
            delay = max(delay, blocked.retry_after_ms / 1000)
        return delay

    @staticmethod
    def _apply_local_repeat_cache(job, rows, pending):
        """Instantly reuse safe, pronoun-neutral translations already completed in this film."""
        known = {}
        for row in rows:
            tr = (row.get('translation') or '').strip()
            if tr:
                ck = reusable_translation_key(row)
                if ck and ck not in known:
                    known[ck] = tr
        if not known:
            return pending, 0
        hits = 0
        remaining = []
        for row in pending:
            ck = reusable_translation_key(row)
            if ck and ck in known:
                row.update(translation=known[ck], quality='draft', translation_provider='gemini_cache')
                hits += 1
            else:
                remaining.append(row)
        if hits:
            job['progress']['cache_hits'] = job['progress'].get('cache_hits', 0) + hits
        return remaining, hits

    async def _translate_long_group(self, service, job, rows, group, context, ready, stage, scene_rows=None):
        scene_rows = group if scene_rows is None else scene_rows
        pending = [row for row in group if not row.get('translation', '').strip()
                   and row.get('quality') != 'user_approved']
        pending, cache_hits = self._apply_local_repeat_cache(job, rows, pending)
        if cache_hits:
            if stage == 'translating' and rows:
                job['progress']['percent'] = round(100 * sum(bool(r.get('translation')) for r in rows) / len(rows), 1)
            await service._write_timeline(job, rows)
        if not pending:
            return
        started = time.monotonic()
        split = False
        try:
            attempt = 0
            overload_retries = 0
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
                    if delay >= 1.5:
                        job['progress']['waiting_reason'] = f'Đang chờ hạn mức Gemini ({math.ceil(delay)}s)...'
                        if hasattr(service, '_save'):
                            await service._save(job)
                    deadline = time.monotonic() + delay
                    while True:
                        await ready(stage)
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        await asyncio.sleep(min(1.0, rem))
                    if job['progress'].pop('waiting_reason', None) is not None and hasattr(service, '_save'):
                        await service._save(job)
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
                        if error.code in {'invalid_response', 'content_blocked'}:
                            if len(pending) > 1:
                                split = True
                                middle = len(pending) // 2
                                await self._translate_long_group(service, job, rows, pending[:middle], context, ready, stage, scene_rows)
                                await self._translate_long_group(service, job, rows, pending[middle:], context, ready, stage, scene_rows)
                                return
                            if error.code == 'content_blocked':
                                # Isolate a single blocked cue for manual review instead of aborting the whole film.
                                row = pending[0]
                                row.update(translation=row['text'], quality='draft', review_required=True,
                                           translation_provider='gemini')
                                pending = []
                                await service._write_timeline(job, rows)
                                return
                            if attempt < LONG_OCR_ATTEMPTS:
                                self.next_gemini_request = max(self.next_gemini_request, time.monotonic() + 2 ** (attempt - 1))
                                continue
                            raise
                        if error.code == 'video_gemini_overloaded' and overload_retries < LONG_OCR_OVERLOAD_EXTRA_RETRIES:
                            overload_retries += 1
                            attempt = max(0, attempt - 1)
                            self.next_gemini_request = max(self.next_gemini_request,
                                time.monotonic() + (error.retry_after_ms / 1000 if error.retry_after_ms else 3.))
                            continue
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
        stage = 'extracting' if draft else 'translating'
        if job.get('long_ocr'):
            batch_windows = list(windows(visible, job.get('scene_notes', ''), job.get('film_glossary', ''),
                                         hold_back=2 if draft else 0, max_cues=LONG_OCR_MAX_CUES))
            concurrency = (min(3, len(self.vault.slots))
                           if (self.vault and self.vault.mode == 'BALANCED' and len(self.vault.slots) >= 2)
                           else 1)
            if concurrency > 1 and len(batch_windows) > 1:
                sem = asyncio.Semaphore(concurrency)
                async def _run_one(grp, ctx):
                    async with sem:
                        await self._translate_long_group(service, job, rows, grp, ctx, ready, stage)
                await asyncio.gather(*(_run_one(grp, ctx) for grp, ctx in batch_windows))
            else:
                for group, context in batch_windows:
                    await self._translate_long_group(service, job, rows, group, context, ready, stage)
            if not draft and any(not r.get('translation','').strip() for r in rows):
                raise VideoMediaError('untranslated', 'Còn câu chưa có bản dịch. Kiểm tra timeline trước khi xuất.')
            return
        for group, context in windows(visible, job.get('scene_notes', ''), job.get('film_glossary', ''), hold_back=2 if draft else 0):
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
    def __init__(self, directory, *, client=None, gemini=None, media_roots=(), service_factory=VideoJobService, drive=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.client = client or ChatGPTPlanClient(self.directory/'chatgpt')
        self.store = Store(self.directory/'project-store')
        self.vault = GeminiKeyVault(self.directory/'vault')
        self._runtime_gemini_key = ''
        def _resolve_key():
            if hasattr(self, 'manager') and self.manager.active_gemini_key:
                return self.manager.active_gemini_key
            return self.gemini_key
        self.gemini = gemini or GeminiProvider(_resolve_key)
        self.manager = PersonalVideoManager(self.store, self.client, self.directory, self.gemini, vault=self.vault)
        self.drive = drive or GoogleDriveSync(self.directory/'google-drive', app_root=Path(__file__).resolve().parents[2])
        self.service = service_factory(self.directory/'films', self.manager, tools=discover_tools(media_roots))
        self.service.runtime_roots = list(map(Path, media_roots)) + self.service.runtime_roots
        self.movies = MovieLibrary(self.directory/'movie-library', tools=self.service.tools, drive=self.drive)
        self.admin_token = secrets.token_urlsafe(32)
        self.browser_token = secrets.token_urlsafe(32)
        self.port = 0
        self.runner = None
        self.active_id = None
        self.uploading = False
        self.lock = asyncio.Lock()

    @property
    def gemini_key(self):
        return self._runtime_gemini_key or self.vault.primary_key()

    @gemini_key.setter
    def gemini_key(self, value):
        self._runtime_gemini_key = ''
        if hasattr(self, 'manager'):
            self.manager.active_gemini_key = ''
        if value:
            self.vault.set_single_key(value, slot=1)
        else:
            self.vault.clear_all()

    @property
    def busy(self):
        return self.uploading or self.runner is not None and not self.runner.done()

    def require_idle(self):
        if self.busy:
            raise VideoMediaError('video_busy', 'Đang xử lý phim. Tạm dừng hoặc đợi hoàn tất trước khi đổi kết nối.')

    async def prepare(self, job):
        provider = job.get('active_provider', 'chatgpt')
        self.manager.route = provider
        selected_model = job.get('gemini_model', '')
        vault_model = getattr(self.vault, 'model', '')
        if provider == 'gemini' and vault_model and (
                not selected_model
                or (selected_model == 'gemini-2.5-flash' and vault_model != selected_model)
                or job.get('error_code') == 'provider_configuration'):
            selected_model = vault_model
            job['gemini_model'] = selected_model
        self.manager.gemini_model = selected_model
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
            return dict(preview_id=job['ocr_preview_id'], timestamp_ms=pts, text=observation.text,
                        confidence=observation.confidence, uncertain=bool(observation.uncertain), jpeg=jpeg)

    async def get_frame_jpeg(self, ident, timestamp_ms):
        job = self.service._job(ident)
        metadata = self.service._metadata(job)
        if type(timestamp_ms) is not int or timestamp_ms < 0:
            raise VideoMediaError('invalid_preview_time', 'Mốc xem trước không hợp lệ.')
        clamped = min(timestamp_ms, max(0, metadata.duration_ms - 1))
        return await preview_frame(self.service._path(ident)/job['input'], self.service.tools, clamped, width=960, metadata=metadata)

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
            st = normalize_subtitle_style(job.get('subtitle_style'))
            meta = job.get('metadata') or {}
            height = int(meta.get('height') or 1080)
            font_size = max(18, min(120, round(height * float(st['sizeFraction']))))
            pos_val = float(st['position'])
            pos_name = 'top' if pos_val < 0.35 else 'center' if pos_val < 0.65 else 'bottom'
            margin_v = max(12, min(400, round(height * (pos_val if pos_name == 'top' else (1. - pos_val)))))
            roi = job.get('options', {}).get('roi')
            style_spec = dict(
                font_size=font_size,
                color='#FFE84D' if st['yellowText'] else '#FFFFFF',
                outline=2.5 if st['outline'] else 0.,
                background=bool(st['background']),
                background_opacity=.72 if st['background'] else .65,
                position=pos_name,
                margin_v=margin_v,
                cover_roi=tuple(roi) if (st['blurOriginal'] and roi) else None,
            )
            await self.service.export(ident, dict(format='mp4', quality='balanced', style=style_spec))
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

    async def delete_film(self, ident):
        async with self.lock:
            self.service._job(ident)
            if self.active_id == ident and self.busy:
                raise VideoMediaError('video_busy', 'Hãy bấm Tạm dừng dự án này trước khi xóa.')
            return await self.service.delete(ident)

    async def close(self):
        await self.service.close()
        if self.runner and not self.runner.done():
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
        await self.manager.memory.flush()
        await self.drive.close()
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
            'Referrer-Policy': 'no-referrer', 'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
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
    @app.exception_handler(DriveSyncError)
    @app.exception_handler(TranslationError)
    async def failure(request, error):
        from fastapi.responses import JSONResponse
        code = getattr(error, 'code', 'error')
        return JSONResponse(status_code=409 if code == 'video_busy' else 400,
            content=dict(error=str(error), code=code, needs_auth=bool(getattr(error, 'needs_auth', False))))

    @app.exception_handler(Exception)
    async def unexpected_failure(request, error):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500,
            content=dict(error='Lỗi nội bộ máy chủ cục bộ. Hãy thử lại.', code='internal_error', needs_auth=False))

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
        email = runtime.drive.account_email
        return dict(account=runtime.client.public_state(), jobs=runtime.service.list_jobs(),
            gemini_ready=runtime.gemini.configured, gemini_verified=runtime.manager.gemini_verified or runtime.vault.any_verified,
            gemini_vault=runtime.vault.public_state(), drive=runtime.drive.public_state(),
            movie_count=len(runtime.movies.list_movies(account_email=email)),
            waits=runtime.manager.waits, busy=bool(runtime.busy), active_id=runtime.active_id,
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
        body = await request.json()
        if not isinstance(body, dict):
            raise VideoMediaError('invalid_key', 'Dữ liệu khóa Gemini không hợp lệ.')
        model = body.get('model') if isinstance(body.get('model'), str) else None
        mode = body.get('mode') if isinstance(body.get('mode'), str) else None
        sync_drive = body.get('sync_drive') if isinstance(body.get('sync_drive'), bool) else None
        verify = bool(body.get('verify', False))
        slot = int(body.get('slot', 1)) if isinstance(body.get('slot', 1), int) else 1

        async with runtime.lock:
            runtime.require_idle()
            if 'slots' in body and isinstance(body['slots'], dict):
                updates = {}
                for k_str, val in body['slots'].items():
                    try:
                        s_num = int(k_str)
                    except (ValueError, TypeError):
                        continue
                    updates[s_num] = val
                try:
                    runtime.vault.configure(slots_updates=updates, mode=mode, model=model,
                        sync_drive=sync_drive, account_email=runtime.drive.account_email)
                except ValueError as err:
                    raise VideoMediaError('invalid_key', str(err)) from None
                runtime.manager.gemini_verified = runtime.vault.any_verified
                verify_target_slot = next((s for s in (1, 2, 3) if s in runtime.vault.slots), 1)
                verify_key_val = runtime.vault.slots.get(verify_target_slot, '')
            elif 'key' in body:
                try:
                    verify_key_val = runtime.vault.set_single_key(body.get('key', ''), slot=slot,
                        model=model, mode=mode, sync_drive=sync_drive, account_email=runtime.drive.account_email)
                except ValueError as err:
                    raise VideoMediaError('invalid_key', str(err)) from None
                verify_target_slot = slot
                runtime.manager.gemini_verified = False
            else:
                try:
                    runtime.vault.configure(mode=mode, model=model, sync_drive=sync_drive,
                        account_email=runtime.drive.account_email)
                except ValueError as err:
                    raise VideoMediaError('invalid_key', str(err)) from None
                verify_target_slot = 1
                verify_key_val = runtime.vault.primary_key()

        drive_synced = False
        drive_note = ''
        if runtime.vault.sync_drive and runtime.drive.connected and runtime.vault.configured:
            try:
                await runtime.drive.save_api_vault(runtime.vault.export_vault_payload())
                drive_synced = True
            except Exception:
                drive_note = ' (Chưa đồng bộ được lên Drive; đã lưu mã hóa DPAPI trên máy.)'

        if not verify or not verify_key_val or not hasattr(runtime.gemini, 'verify_key'):
            return dict(ok=True, verified=runtime.vault.any_verified, drive_synced=drive_synced,
                        vault=runtime.vault.public_state())
        target_model = (model or runtime.vault.model or '').strip()
        try:
            verified, message = await runtime.gemini.verify_key(target_model, key=verify_key_val)
        except TypeError:
            verified, message = await runtime.gemini.verify_key(target_model)
        async with runtime.lock:
            if runtime.vault.slots.get(verify_target_slot) == verify_key_val:
                runtime.vault.set_verified(verify_target_slot, verified)
                runtime.manager.gemini_verified = runtime.vault.any_verified
        if drive_synced:
            message = f'{message} Đã ghi nhớ khóa bằng tài khoản Google Drive ({runtime.drive.account_email}).'
        elif drive_note:
            message = message + drive_note
        return dict(ok=True, verified=verified, message=message, drive_synced=drive_synced,
                    vault=runtime.vault.public_state())

    @app.post('/api/gemini/verify', dependencies=[Depends(admin)])
    async def gemini_verify(request: Request):
        body = await request.json()
        slot = int(body.get('slot', 1)) if isinstance(body, dict) and isinstance(body.get('slot', 1), int) else 1
        model = str(body.get('model') or runtime.vault.model or '').strip() if isinstance(body, dict) else runtime.vault.model
        key = runtime.vault.slots.get(slot, '')
        if not key:
            raise VideoMediaError('no_api_key', f'Chưa nhập khóa Gemini ở vị trí {slot}.')
        if not hasattr(runtime.gemini, 'verify_key'):
            return dict(ok=True, verified=False, message='Backend hiện tại không hỗ trợ kiểm thử trực tuyến.')
        try:
            verified, message = await runtime.gemini.verify_key(model, key=key)
        except TypeError:
            verified, message = await runtime.gemini.verify_key(model)
        runtime.vault.set_verified(slot, verified)
        runtime.manager.gemini_verified = runtime.vault.any_verified
        return dict(ok=True, slot=slot, verified=verified, message=message, vault=runtime.vault.public_state())

    @app.post('/api/gemini/clear', dependencies=[Depends(admin)])
    async def gemini_clear():
        async with runtime.lock:
            runtime.require_idle()
            runtime.vault.clear_all()
            runtime.manager.gemini_verified = False
            runtime.manager.active_gemini_key = ''
        return dict(ok=True, vault=runtime.vault.public_state())

    # ---------------- Google Drive OAuth & Sync ----------------

    @app.post('/api/drive/oauth-config', dependencies=[Depends(admin)])
    async def drive_oauth_config(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise DriveSyncError('invalid_oauth_json', 'Thiếu tệp JSON cấu hình Google Desktop.')
        state_data = runtime.drive.configure_oauth(
            raw_json=str(body.get('raw_json', '')),
            client_id=str(body.get('client_id', '')),
            client_secret=str(body.get('client_secret', '')),
        )
        if body.get('auto_connect'):
            redirect_uri = f'http://127.0.0.1:{runtime.port}/auth/google/callback'
            return dict(state_data, url=runtime.drive.begin_sign_in(redirect_uri))
        return state_data

    @app.post('/api/drive/connect', dependencies=[Depends(admin)])
    async def drive_connect():
        redirect_uri = f'http://127.0.0.1:{runtime.port}/auth/google/callback'
        return dict(url=runtime.drive.begin_sign_in(redirect_uri))

    @app.get('/auth/google/callback')
    async def google_callback(request: Request):
        try:
            email = await runtime.drive.finish_sign_in(dict(request.query_params))
            # Auto-restore Gemini API vault from appDataFolder if user has keys saved on Drive
            restored_note = ''
            with suppress(Exception):
                remote_vault = await runtime.drive.load_api_vault()
                if remote_vault and runtime.vault.merge_remote_vault(remote_vault):
                    restored_note = ' Đã khôi phục khóa Gemini đã lưu từ Google Drive.'
                elif runtime.vault.sync_drive and runtime.vault.configured:
                    runtime.vault.configure(account_email=email)
                    await runtime.drive.save_api_vault(runtime.vault.export_vault_payload())
            with suppress(Exception):
                await runtime.movies.refresh_from_drive()
            return HTMLResponse(
                '<!doctype html><html lang="vi"><meta charset="utf-8"><title>Kết nối Google Drive</title>'
                f'<body style="font-family:Segoe UI,Arial;background:#0f1b2e;color:#edf3fb;padding:32px"><h1>Đã kết nối Google Drive ({email})</h1>'
                f'<p>Đã đồng bộ Kho phim.{restored_note} Bạn có thể đóng tab này và quay lại cửa sổ Gemini ORC.</p></body></html>'
            )
        except DriveSyncError as error:
            runtime.drive.set_status(str(error), needs_auth=error.needs_auth)
            return HTMLResponse(
                '<!doctype html><html lang="vi"><meta charset="utf-8"><title>Chưa kết nối Google Drive</title>'
                '<body style="font-family:Segoe UI,Arial;background:#0f1b2e;color:#edf3fb;padding:32px">'
                '<h1>Chưa kết nối được Google Drive.</h1><p>Quay lại cửa sổ Gemini ORC để xem nguyên nhân và thử lại.</p></body></html>',
                status_code=400,
            )

    @app.post('/api/drive/disconnect', dependencies=[Depends(admin)])
    async def drive_disconnect():
        runtime.drive.disconnect()
        return runtime.drive.public_state()

    @app.post('/api/drive/sync', dependencies=[Depends(admin)])
    async def drive_sync():
        vault_restored = False
        if runtime.vault.sync_drive:
            with suppress(Exception):
                remote_vault = await runtime.drive.load_api_vault()
                if remote_vault and runtime.vault.merge_remote_vault(remote_vault):
                    vault_restored = True
                elif runtime.vault.configured:
                    await runtime.drive.save_api_vault(runtime.vault.export_vault_payload())
        movies = await runtime.movies.refresh_from_drive()
        return dict(ok=True, movies=movies, vault_restored=vault_restored,
                    drive=runtime.drive.public_state(), vault=runtime.vault.public_state())

    # ---------------- Movie Library (Kho phim) ----------------

    @app.get('/api/movies', dependencies=[Depends(admin)])
    async def list_movies(query: str = '', sort: str = 'recent'):
        return dict(
            movies=runtime.movies.list_movies(account_email=runtime.drive.account_email, query=query, sort=sort),
            drive=runtime.drive.public_state(),
        )

    @app.post('/api/movies/from-job/{ident}', dependencies=[Depends(admin)])
    async def movie_from_job(ident: str, request: Request):
        body = await request.json() if request.headers.get('content-length', '0') not in ('', '0') else {}
        title = str(body.get('title', '')) if isinstance(body, dict) else ''
        upload_drive = bool(body.get('upload', False)) if isinstance(body, dict) else False
        job = runtime.service._job(ident)
        rows = await runtime.service.preview_rows(ident)
        source_path = runtime.service._path(ident) / job['input']
        movie = await runtime.movies.save_from_job(
            job=job,
            source_path=source_path,
            rows=rows,
            title=title,
            style=job.get('subtitle_style'),
            account_email=runtime.drive.account_email,
        )
        if upload_drive and runtime.drive.connected:
            movie = await runtime.movies.upload_to_drive(movie['id'])
        return movie

    @app.post('/api/movies/import', dependencies=[Depends(admin)])
    async def movie_import(request: Request, x_video_name: str = Header(default='')):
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
        return await runtime.movies.import_local_file(
            unquote(x_video_name)[:300], reader, account_email=runtime.drive.account_email
        )

    @app.post('/api/movies/{movie_id}/upload', dependencies=[Depends(admin)])
    async def movie_upload(movie_id: str):
        return await runtime.movies.upload_to_drive(movie_id)

    @app.post('/api/movies/{movie_id}/download', dependencies=[Depends(admin)])
    async def movie_download(movie_id: str):
        return await runtime.movies.download_from_drive(movie_id)

    @app.post('/api/movies/{movie_id}/progress', dependencies=[Depends(admin)])
    async def movie_progress(movie_id: str, request: Request):
        body = await request.json()
        return await runtime.movies.update_progress(
            movie_id, str(body.get('episode_id', '')), int(body.get('position_ms', 0))
        )

    @app.delete('/api/movies/{movie_id}', dependencies=[Depends(admin)])
    async def movie_delete(movie_id: str):
        await runtime.movies.delete_local(movie_id)
        return dict(ok=True)

    @app.get('/api/movies/{movie_id}/cover', dependencies=[Depends(admin)])
    async def movie_cover(movie_id: str):
        rec = runtime.movies.get(movie_id)
        cover = Path(rec.get('coverPath', '')) if rec.get('coverPath') else None
        if not cover or not cover.is_file():
            raise HTTPException(404)
        return FileResponse(cover, media_type='image/jpeg')

    @app.get('/api/movies/{movie_id}/episodes/{ep_id}/media', dependencies=[Depends(admin)])
    async def movie_media(movie_id: str, ep_id: str):
        return FileResponse(runtime.movies.episode_media_path(movie_id, ep_id))

    @app.get('/api/movies/{movie_id}/episodes/{ep_id}/frame', dependencies=[Depends(admin)])
    async def movie_episode_frame(movie_id: str, ep_id: str, timestamp_ms: int = 0):
        path = runtime.movies.episode_media_path(movie_id, ep_id)
        if not runtime.service.tools:
            raise VideoMediaError('ffmpeg_missing', 'Chưa có FFmpeg trên máy.')
        jpeg = await preview_frame(path, runtime.service.tools, max(0, int(timestamp_ms)), width=960)
        return Response(content=jpeg, media_type='image/jpeg')

    @app.get('/api/movies/{movie_id}/episodes/{ep_id}/captions', dependencies=[Depends(admin)])
    async def movie_captions(movie_id: str, ep_id: str):
        return runtime.movies.episode_captions(movie_id, ep_id)

    @app.get('/api/movies/{movie_id}/episodes/{ep_id}/srt', dependencies=[Depends(admin)])
    async def movie_srt(movie_id: str, ep_id: str):
        title, content = runtime.movies.episode_srt(movie_id, ep_id)
        safe = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', '_', title).strip(' .')[:150] or 'Phim'
        return Response(
            content=content.encode('utf-8-sig'),
            media_type='text/plain; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename="{safe}.vi.srt"'},
        )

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

    @app.get('/api/films/{ident}/frame', dependencies=[Depends(admin)])
    async def film_frame(ident: str, timestamp_ms: int = 0):
        jpeg = await runtime.get_frame_jpeg(ident, timestamp_ms)
        return Response(content=jpeg, media_type='image/jpeg')

    @app.post('/api/films/{ident}/resume', dependencies=[Depends(admin)])
    async def resume(ident: str, preview_id: str = '', confirm_blank: bool = False):
        await runtime.resume(ident, preview_id, confirm_blank)
        return dict(ok=True)

    @app.post('/api/films/{ident}/pause', dependencies=[Depends(admin)])
    async def pause(ident: str):
        await runtime.pause(ident)
        return dict(ok=True)

    @app.delete('/api/films/{ident}', dependencies=[Depends(admin)])
    async def delete_film(ident: str):
        await runtime.delete_film(ident)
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

    @app.get('/api/films/{ident}/segments', dependencies=[Depends(admin)])
    async def film_segments(ident: str, offset: int = 0, limit: int = 100):
        return await runtime.service.detail(ident, offset=max(0, offset), limit=min(500, max(1, limit)))

    @app.post('/api/films/{ident}/segments', dependencies=[Depends(admin)])
    async def film_edit_segments(ident: str, request: Request):
        body = await request.json()
        changes = body.get('changes', []) if isinstance(body, dict) else []
        if not isinstance(changes, list) or not changes:
            raise VideoMediaError('invalid_segment', 'Không có thay đổi phụ đề nào.')
        return await runtime.service.edit(ident, changes)

    @app.post('/api/films/{ident}/style', dependencies=[Depends(admin)])
    async def film_style(ident: str, request: Request):
        body = await request.json()
        async with runtime.lock:
            job = runtime.service._job(ident)
            job['subtitle_style'] = normalize_subtitle_style(body if isinstance(body, dict) else None)
            await runtime.service._save(job)
        return dict(ok=True, style=job['subtitle_style'])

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
