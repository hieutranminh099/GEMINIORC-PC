"""Local and Google Drive synced Movie Library (Kho phim), wire-compatible with APK `MovieLibrary.kt`.

Supports both Schema-1 (exported MP4) and Schema-2 (source video + frozen subtitle timeline +
APK VideoSubtitleStyle + sourceRoi + SHA-256 revision) so movies translated on PC sync
seamlessly to the Android APK and vice versa.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import struct
import time
import uuid
from contextlib import suppress
from pathlib import Path

from .google_drive_sync import DriveSyncError, GoogleDriveSync, _sha256_file
from .video_jobs import ALLOWED_EXTENSIONS, MAX_VIDEO_BYTES, _atomic_json
from .video_media import Toolchain, VideoMediaError, export_srt, preview_frame, probe_video

UUID_RE = re.compile(r'^[a-f0-9-]{36}$')
DEFAULT_APK_ROI = [0.06, 0.72, 0.94, 0.96]


def default_subtitle_style() -> dict:
    return {
        'position': 0.86,
        'sizeFraction': 0.045,
        'background': False,
        'outline': True,
        'frame': None,
        'blurOriginal': True,
        'yellowText': True,
        'legacyDefault': False,
    }


def normalize_subtitle_style(raw: dict | None) -> dict:
    base = default_subtitle_style()
    if not isinstance(raw, dict):
        return base
    pos = float(raw.get('position', base['position']))
    size = float(raw.get('sizeFraction', base['sizeFraction']))
    frame = raw.get('frame')
    clean_frame = None
    if isinstance(frame, (list, tuple)) and len(frame) == 4:
        vals = [round(max(0., min(1., float(v))), 4) for v in frame]
        if vals[2] - vals[0] >= 0.099 and vals[3] - vals[1] >= 0.039:
            clean_frame = vals
    legacy = bool(raw.get('legacyDefault', False))
    return {
        'position': round(max(0.05, min(0.95, pos)), 4),
        'sizeFraction': round(max(0.02, min(0.09, size)), 4),
        'background': bool(raw.get('background', base['background'])),
        'outline': bool(raw.get('outline', base['outline'])),
        'frame': clean_frame,
        'blurOriginal': bool(raw.get('blurOriginal', base['blurOriginal'])),
        'yellowText': bool(raw.get('yellowText', base['yellowText'])),
        'legacyDefault': legacy,
    }


def _kt_str(value) -> str:
    """Match Kotlin Any.toString() for revision hashing (booleans lowercase, clean floats)."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        # Round to 32-bit float precision like Kotlin Float.toString()
        f32 = struct.unpack('f', struct.pack('f', value))[0]
        return str(round(f32, 6))
    return str(value)


def compute_source_revision(
    sha256: str,
    size_bytes: int,
    width: int,
    height: int,
    cues: list[dict],
    style: dict,
    source_roi: list[float],
    source_mode: str = 'OCR',
) -> str:
    """Byte-for-byte compatible with Kotlin `MovieSourceSnapshot.revision(...)`."""
    digest = hashlib.sha256()

    def feed(value) -> None:
        data = _kt_str(value).encode('utf-8')
        digest.update(struct.pack('>I', len(data)))
        digest.update(data)

    frame = style.get('frame')
    header_fields = [
        sha256,
        int(size_bytes),
        int(width),
        int(height),
        float(style.get('position', 0.86)),
        float(style.get('sizeFraction', 0.045)),
        bool(style.get('background', False)),
        bool(style.get('outline', True)),
        float(frame[0]) if frame else '',
        float(frame[1]) if frame else '',
        float(frame[2]) if frame else '',
        float(frame[3]) if frame else '',
    ]
    for item in header_fields:
        feed(item)

    if not style.get('legacyDefault', False):
        for item in ('subtitle-appearance-v2', bool(style.get('blurOriginal', True)), bool(style.get('yellowText', True))):
            feed(item)

    roi_rounded = [round(float(v), 4) for v in source_roi]
    if roi_rounded != DEFAULT_APK_ROI or source_mode != 'AUTO':
        feed('source-region-v1')
        feed(source_mode)
        for v in roi_rounded:
            feed(float(v))

    for c in cues:
        for item in (
            c['id'],
            int(c['startMs']),
            int(c['endMs']),
            c['source'],
            c.get('translation', ''),
            bool(c.get('approved', False)),
            c.get('origin', 'OCR'),
            c.get('model', ''),
            c.get('error', ''),
            c.get('localDraft', ''),
            c.get('refinementState', ''),
        ):
            feed(item)

    return digest.hexdigest()


def _to_apk_cue(row: dict) -> dict:
    return {
        'id': str(row['id']),
        'startMs': int(row['start_ms']),
        'endMs': int(row['end_ms']),
        'source': str(row['text']),
        'translation': str(row.get('translation', '')).strip(),
        'approved': row.get('quality') == 'user_approved',
        'origin': str(row.get('source_type', 'OCR')),
        'model': 'user-edited' if row.get('quality') == 'user_approved' else str(row.get('translation_provider', 'gemini')),
        'error': '',
        'localDraft': '',
        'refinementState': '',
        'rawZh': str(row['text']),
        'correctedZh': '',
        'draftVi': '',
        'polishedVi': '',
        'ocrConfidence': float(row['confidence']) if isinstance(row.get('confidence'), (int, float)) else None,
        'qualityFlags': ['review_required'] if row.get('review_required') else [],
        'version': 1,
    }


def portable_movie_dict(record: dict) -> dict:
    """Strip local filesystem paths and account email for APK-compatible Drive upload."""
    episodes = []
    has_source = False
    for ep in record.get('episodes', []):
        src = ep.get('source')
        p_src = None
        if src is not None:
            has_source = True
            st = dict(src['style'])
            legacy = bool(st.pop('legacyDefault', False))
            if legacy:
                st.pop('blurOriginal', None)
                st.pop('yellowText', None)
            src_schema = 1 if (legacy and src.get('sourceRoi') == DEFAULT_APK_ROI and src.get('sourceMode', 'AUTO') == 'AUTO') else 2
            p_src = {
                'schema': src_schema,
                'projectId': '',
                'uri': '',
                'sha256': src['sha256'],
                'bytes': int(src['bytes']),
                'width': int(src['width']),
                'height': int(src['height']),
                'cues': src['cues'],
                'style': st,
                'revision': src['revision'],
                'revisedAt': int(src['revisedAt']),
                'sourceRoi': [float(v) for v in src.get('sourceRoi', DEFAULT_APK_ROI)],
                'sourceMode': src.get('sourceMode', 'OCR'),
            }
        episodes.append({
            'id': ep['id'],
            'title': ep['title'],
            'path': '',
            'durationMs': int(ep['durationMs']),
            'positionMs': int(ep.get('positionMs', 0)),
            'positionUpdatedAt': int(ep.get('positionUpdatedAt', 0)),
            'positionConflict': bool(ep.get('positionConflict', False)),
            'source': p_src,
        })
    return {
        'schema': 2 if has_source else 1,
        'id': record['id'],
        'title': record['title'],
        'episodes': episodes,
        'accountEmail': '',
        'syncState': 'CLOUD',
        'cloudId': '',
        'coverPath': '',
        'confirmedAt': int(record['confirmedAt']),
        'message': '',
        'updatedAt': int(record.get('updatedAt', record['confirmedAt'])),
    }


class MovieLibrary:
    """Local movie library with 2-way Google Drive sync matching APK `MovieLibrary.kt`."""

    def __init__(self, directory: Path, tools: Toolchain | None = None, drive: GoogleDriveSync | None = None):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.tools = tools
        self.drive = drive
        self.lock = asyncio.Lock()

    def _folder(self, movie_id: str) -> Path:
        if not isinstance(movie_id, str) or not UUID_RE.fullmatch(movie_id):
            raise VideoMediaError('invalid_movie_id', 'ID phim không hợp lệ.')
        path = (self.root / movie_id).resolve()
        if path.parent != self.root:
            raise VideoMediaError('invalid_movie_id', 'Đường dẫn Kho phim không hợp lệ.')
        return path

    def _read_one(self, movie_id: str) -> dict | None:
        path = self._folder(movie_id) / 'movie.json'
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def _save_one(self, record: dict) -> dict:
        folder = self._folder(record['id'])
        folder.mkdir(parents=True, exist_ok=True)
        _atomic_json(folder / 'movie.json', record)
        return record

    def all_records(self) -> list[dict]:
        rows = []
        for entry in self.root.iterdir():
            if entry.is_dir() and UUID_RE.fullmatch(entry.name):
                rec = self._read_one(entry.name)
                if rec:
                    rows.append(rec)
        return rows

    def get(self, movie_id: str) -> dict:
        rec = self._read_one(movie_id)
        if rec is None:
            raise VideoMediaError('movie_not_found', 'Không tìm thấy phim trong Kho phim.')
        return rec

    def _public_record(self, rec: dict) -> dict:
        episodes = []
        for ep in rec.get('episodes', []):
            src = ep.get('source')
            local_path = (src.get('localPath') if src else '') or ep.get('path', '')
            available = bool(local_path and Path(local_path).is_file())
            episodes.append({
                'id': ep['id'],
                'title': ep['title'],
                'durationMs': int(ep.get('durationMs', 0)),
                'positionMs': int(ep.get('positionMs', 0)),
                'positionUpdatedAt': int(ep.get('positionUpdatedAt', 0)),
                'positionConflict': bool(ep.get('positionConflict', False)),
                'availableOffline': available,
                'hasSubtitles': bool(src and src.get('cues')),
                'cueCount': len(src.get('cues', [])) if src else 0,
                'style': normalize_subtitle_style(src.get('style')) if src else default_subtitle_style(),
                'mediaUrl': f"/api/movies/{rec['id']}/episodes/{ep['id']}/media" if available else '',
                'captionsUrl': f"/api/movies/{rec['id']}/episodes/{ep['id']}/captions" if (src and src.get('cues')) else '',
            })
        has_cover = bool(rec.get('coverPath') and Path(rec['coverPath']).is_file())
        return {
            'id': rec['id'],
            'title': rec['title'],
            'episodes': episodes,
            'accountEmail': rec.get('accountEmail', ''),
            'syncState': rec.get('syncState', 'LOCAL'),
            'cloudId': rec.get('cloudId', ''),
            'coverUrl': f"/api/movies/{rec['id']}/cover" if has_cover else '',
            'confirmedAt': int(rec.get('confirmedAt', 0)),
            'updatedAt': int(rec.get('updatedAt', rec.get('confirmedAt', 0))),
            'message': rec.get('message', ''),
            'availableOffline': all(ep['availableOffline'] for ep in episodes) if episodes else False,
        }

    def list_movies(self, *, account_email: str = '', query: str = '', sort: str = 'recent') -> list[dict]:
        q = query.strip().lower()
        visible = [
            rec for rec in self.all_records()
            if (not rec.get('accountEmail') or rec.get('accountEmail') == account_email)
            and (not q or q in rec.get('title', '').lower())
        ]
        if sort == 'name':
            visible.sort(key=lambda r: r.get('title', '').lower())
        elif sort == 'episodes':
            visible.sort(key=lambda r: (len(r.get('episodes', [])), int(r.get('confirmedAt', 0))), reverse=True)
        else:
            visible.sort(key=lambda r: int(r.get('confirmedAt', 0)), reverse=True)
        return [self._public_record(r) for r in visible]

    async def _extract_cover(self, video_path: Path, cover_path: Path, duration_ms: int) -> str:
        if not self.tools:
            return ''
        try:
            ts = min(max(0, duration_ms // 5), max(0, duration_ms - 1))
            jpeg = await preview_frame(video_path, self.tools, ts, width=480)
            await asyncio.to_thread(cover_path.write_bytes, jpeg)
            return str(cover_path)
        except Exception:
            return ''

    async def save_from_job(
        self,
        *,
        job: dict,
        source_path: Path,
        rows: list[dict],
        title: str = '',
        style: dict | None = None,
        account_email: str = '',
    ) -> dict:
        """Freeze a translated video job into an APK Schema-2 MovieRecord (no re-encode required)."""
        if not rows or any(not r.get('translation', '').strip() for r in rows):
            raise VideoMediaError('untranslated', 'Hoàn tất bản dịch tất cả các câu trước khi lưu vào Kho phim.')
        if not source_path.is_file():
            raise VideoMediaError('video_missing', 'Không tìm thấy tệp video nguồn của dự án.')

        async with self.lock:
            movie_id = str(uuid.uuid4())
            ep_id = str(uuid.uuid4())
            folder = self._folder(movie_id)
            folder.mkdir(parents=True, exist_ok=True)

            ext = source_path.suffix.lower() or '.mp4'
            dest_media = folder / f'episode-0{ext}'
            await asyncio.to_thread(shutil.copy2, source_path, dest_media)
            size, sha = await asyncio.to_thread(_sha256_file, dest_media)

            meta = job['metadata']
            duration_ms = int(meta['duration_ms'])
            width = int(meta['width'])
            height = int(meta['height'])
            cover = await self._extract_cover(dest_media, folder / 'cover.jpg', duration_ms)

            clean_style = normalize_subtitle_style(style or job.get('subtitle_style'))
            roi = [round(float(v), 4) for v in job.get('options', {}).get('roi', DEFAULT_APK_ROI)]
            source_mode = 'OCR' if job.get('long_ocr') or job.get('extraction_method') == 'ocr' else 'AUTO'
            apk_cues = [_to_apk_cue(r) for r in rows]
            now_ms = int(time.time() * 1000)
            revision = compute_source_revision(sha, size, width, height, apk_cues, clean_style, roi, source_mode)

            clean_title = (title.strip() or Path(job['name']).stem)[:200] or 'Phim đã dịch'
            record = {
                'schema': 2,
                'id': movie_id,
                'title': clean_title,
                'episodes': [{
                    'id': ep_id,
                    'title': clean_title,
                    'path': str(dest_media),
                    'durationMs': duration_ms,
                    'positionMs': 0,
                    'positionUpdatedAt': 0,
                    'positionConflict': False,
                    'source': {
                        'schema': 2,
                        'projectId': '',
                        'uri': dest_media.as_uri(),
                        'localPath': str(dest_media),
                        'sha256': sha,
                        'bytes': size,
                        'width': width,
                        'height': height,
                        'cues': apk_cues,
                        'style': clean_style,
                        'revision': revision,
                        'revisedAt': now_ms,
                        'sourceRoi': roi,
                        'sourceMode': source_mode,
                    },
                }],
                'accountEmail': account_email,
                'syncState': 'LOCAL',
                'cloudId': '',
                'coverPath': cover,
                'confirmedAt': now_ms,
                'updatedAt': now_ms,
                'message': 'Đã lưu vào Kho phim trên máy (tương thích bản APK).',
            }
            self._save_one(record)
            return self._public_record(record)

    async def import_local_file(self, filename: str, reader, *, account_email: str = '') -> dict:
        """Import an existing video file straight into Kho phim (matching APK 'Nhập phim từ tệp')."""
        if not self.tools:
            raise VideoMediaError('ffmpeg_missing', 'Chưa có FFmpeg/ffprobe trên máy.')
        clean_name = Path(str(filename).replace('/', '\\')).name[:240]
        ext = Path(clean_name).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise VideoMediaError('unsupported_video', 'Chọn tệp MP4, MKV, MOV, WebM, AVI, M4V, MTS hoặc TS.')

        async with self.lock:
            movie_id = str(uuid.uuid4())
            folder = self._folder(movie_id)
            folder.mkdir(parents=True, exist_ok=True)
            dest = folder / f'video{ext}'
            size = 0
            try:
                with dest.open('wb') as out:
                    while chunk := await reader(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_VIDEO_BYTES:
                            raise VideoMediaError('upload_limit', 'Tệp video vượt giới hạn 20 GiB.')
                        await asyncio.to_thread(out.write, chunk)
                if not size:
                    raise VideoMediaError('empty_video', 'Tệp video rỗng.')
                meta = await probe_video(dest, self.tools)
                cover = await self._extract_cover(dest, folder / 'cover.jpg', meta.duration_ms)
                title = Path(clean_name).stem.strip()[:200] or 'Phim đã nhập'
                now_ms = int(time.time() * 1000)
                record = {
                    'schema': 1,
                    'id': movie_id,
                    'title': title,
                    'episodes': [{
                        'id': movie_id,
                        'title': title,
                        'path': str(dest),
                        'durationMs': meta.duration_ms,
                        'positionMs': 0,
                        'positionUpdatedAt': 0,
                        'positionConflict': False,
                        'source': None,
                    }],
                    'accountEmail': account_email,
                    'syncState': 'LOCAL',
                    'cloudId': '',
                    'coverPath': cover,
                    'confirmedAt': now_ms,
                    'updatedAt': now_ms,
                    'message': 'Đã nhập từ tệp và lưu trong máy.',
                }
                self._save_one(record)
                return self._public_record(record)
            except BaseException:
                await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
                raise

    async def update_progress(self, movie_id: str, episode_id: str, position_ms: int) -> dict:
        async with self.lock:
            rec = self.get(movie_id)
            now_ms = int(time.time() * 1000)
            found = False
            for ep in rec.get('episodes', []):
                if ep['id'] == episode_id:
                    ep['positionMs'] = max(0, min(int(ep.get('durationMs', 0)), int(position_ms)))
                    ep['positionUpdatedAt'] = now_ms
                    ep['positionConflict'] = False
                    found = True
                    break
            if not found:
                raise VideoMediaError('episode_not_found', 'Không tìm thấy tập phim.')
            rec['updatedAt'] = now_ms
            self._save_one(rec)
        # Best-effort sync of watch position to Drive when already synced
        if self.drive and self.drive.connected and rec.get('cloudId') and rec.get('accountEmail') == self.drive.account_email:
            with suppress(Exception):
                await self.drive.publish_movie_progress(rec)
        return self._public_record(rec)

    async def refresh_from_drive(self) -> list[dict]:
        if not self.drive or not self.drive.connected:
            raise DriveSyncError('drive_auth_required', 'Cần kết nối tài khoản Google Drive trước khi đồng bộ Kho phim.', needs_auth=True)
        self.drive.set_status('Đang tải danh mục Kho phim từ Google Drive…', busy=True)
        try:
            remote_list = await self.drive.list_movies()
            email = self.drive.account_email
            async with self.lock:
                for remote in remote_list:
                    existing = self._read_one(remote['id'])
                    if existing is None:
                        clean = dict(remote)
                        clean.pop('_media', None)
                        clean['accountEmail'] = email
                        clean['syncState'] = 'CLOUD'
                        clean['message'] = 'Có trên Google Drive (từ APK/thiết bị khác). Bấm Tải về để xem ngoại tuyến.'
                        self._save_one(clean)
                    else:
                        # Merge watch positions & cloudId without overwriting local downloaded files
                        merged_eps = []
                        remote_map = {ep['id']: ep for ep in remote.get('episodes', [])}
                        for ep in existing.get('episodes', []):
                            rep = remote_map.get(ep['id'])
                            if rep:
                                r_ts = int(rep.get('positionUpdatedAt', 0))
                                l_ts = int(ep.get('positionUpdatedAt', 0))
                                if r_ts > l_ts:
                                    ep['positionMs'] = int(rep.get('positionMs', 0))
                                    ep['positionUpdatedAt'] = r_ts
                                    ep['positionConflict'] = bool(rep.get('positionConflict', False))
                            merged_eps.append(ep)
                        existing['episodes'] = merged_eps
                        existing['cloudId'] = remote['cloudId']
                        existing['accountEmail'] = email
                        existing['updatedAt'] = max(int(existing.get('updatedAt', 0)), int(remote.get('updatedAt', 0)))
                        has_local = all(
                            bool(((e.get('source') or {}).get('localPath') or e.get('path', '')) and
                                 Path((e.get('source') or {}).get('localPath') or e.get('path', '')).is_file())
                            for e in merged_eps
                        )
                        existing['syncState'] = 'SYNCED' if has_local else 'CLOUD'
                        self._save_one(existing)
            self.drive.set_status(f'Đã đồng bộ Kho phim từ Google Drive ({len(remote_list)} phim trên cloud).', busy=False)
            return self.list_movies(account_email=email)
        except Exception as err:
            self.drive.set_status(str(err), busy=False, needs_auth=getattr(err, 'needs_auth', False))
            raise

    async def upload_to_drive(self, movie_id: str) -> dict:
        if not self.drive or not self.drive.connected:
            raise DriveSyncError('drive_auth_required', 'Cần kết nối Google Drive trước khi tải phim lên.', needs_auth=True)
        rec = self.get(movie_id)
        email = self.drive.account_email
        if rec.get('accountEmail') and rec['accountEmail'] != email:
            raise DriveSyncError('account_mismatch', 'Phim này thuộc tài khoản Google khác.')
        rec['syncState'] = 'UPLOADING'
        rec['accountEmail'] = email
        rec['message'] = 'Đang tải phim lên Google Drive…'
        self._save_one(rec)
        self.drive.set_status(f"Đang đồng bộ {rec['title'][:50]} lên Google Drive…", busy=True)
        try:
            def on_progress(msg: str) -> None:
                rec['message'] = msg
                self._save_one(rec)
                self.drive.set_status(msg, busy=True)

            cloud_id = await self.drive.publish_movie(rec, portable_movie_dict(rec), on_progress=on_progress)
            rec['cloudId'] = cloud_id
            rec['syncState'] = 'SYNCED'
            rec['message'] = f'Đã đồng bộ lên Google Drive ({email}) · Bản APK có thể thấy ngay.'
            self._save_one(rec)
            self.drive.set_status(f"Đã tải lên Google Drive: {rec['title'][:50]}.", busy=False)
            return self._public_record(rec)
        except Exception as err:
            rec['syncState'] = 'FAILED'
            rec['message'] = str(err)
            self._save_one(rec)
            self.drive.set_status(str(err), busy=False, needs_auth=getattr(err, 'needs_auth', False))
            raise

    async def download_from_drive(self, movie_id: str) -> dict:
        if not self.drive or not self.drive.connected:
            raise DriveSyncError('drive_auth_required', 'Cần kết nối Google Drive trước khi tải phim về.', needs_auth=True)
        rec = self.get(movie_id)
        if not rec.get('cloudId'):
            raise DriveSyncError('no_cloud_copy', 'Phim này chưa có bản trên Google Drive.')
        self.drive.set_status(f"Đang tải {rec['title'][:50]} từ Google Drive về máy…", busy=True)
        try:
            def on_progress(msg: str) -> None:
                rec['message'] = msg
                self._save_one(rec)
                self.drive.set_status(msg, busy=True)

            downloaded = await self.drive.download_movie_media(rec['cloudId'], self._folder(movie_id), on_progress=on_progress)
            self._save_one(downloaded)
            self.drive.set_status(f"Đã tải xong {downloaded['title'][:50]}; có thể xem ngoại tuyến.", busy=False)
            return self._public_record(downloaded)
        except Exception as err:
            self.drive.set_status(str(err), busy=False, needs_auth=getattr(err, 'needs_auth', False))
            raise

    async def delete_local(self, movie_id: str) -> None:
        async with self.lock:
            folder = self._folder(movie_id)
            if folder.is_dir():
                await asyncio.to_thread(shutil.rmtree, folder)

    def episode_media_path(self, movie_id: str, episode_id: str) -> Path:
        rec = self.get(movie_id)
        ep = next((e for e in rec.get('episodes', []) if e['id'] == episode_id), None)
        if not ep:
            raise VideoMediaError('episode_not_found', 'Không tìm thấy tập phim.')
        raw = (ep.get('source') or {}).get('localPath') or ep.get('path', '')
        path = Path(raw) if raw else None
        if not path or not path.is_file():
            raise VideoMediaError('media_not_downloaded', 'Tập phim chưa có trên máy. Bấm "Tải ngoại tuyến" trước.')
        return path

    def episode_captions(self, movie_id: str, episode_id: str) -> list[dict]:
        rec = self.get(movie_id)
        ep = next((e for e in rec.get('episodes', []) if e['id'] == episode_id), None)
        if not ep or not ep.get('source'):
            return []
        return [
            {'start': int(c['startMs']), 'end': int(c['endMs']), 'text': c.get('translation', '')}
            for c in ep['source'].get('cues', [])
            if c.get('translation', '').strip()
        ]

    def episode_srt(self, movie_id: str, episode_id: str) -> tuple[str, str]:
        rec = self.get(movie_id)
        ep = next((e for e in rec.get('episodes', []) if e['id'] == episode_id), None)
        if not ep or not ep.get('source'):
            raise VideoMediaError('no_subtitles', 'Tập phim này không có phụ đề rời.')
        rows = [
            {
                'id': c['id'],
                'start_ms': int(c['startMs']),
                'end_ms': int(c['endMs']),
                'text': c.get('source', ''),
                'translation': c.get('translation', ''),
            }
            for c in ep['source'].get('cues', [])
        ]
        return ep['title'], export_srt(rows)
