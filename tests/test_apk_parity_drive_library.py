import asyncio
import hashlib
import json
import struct
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.gemini_vault import GeminiKeyVault
from app.google_drive_sync import GoogleDriveSync
from app.movie_library import MovieLibrary, compute_source_revision, default_subtitle_style
from app.personal_video import PersonalVideoRuntime, personal_video_app
from app.video_jobs import VideoJobService
from app.video_media import Toolchain, VideoMetadata, VideoSegment
import app.video_jobs as media_jobs
from test_personal_video import FakePlan

ROOT = Path(__file__).resolve().parents[1]


def test_gemini_vault_dpapi_persistence_and_multikey_modes(tmp_path):
    v1 = GeminiKeyVault(tmp_path / 'vault')
    k1 = 'AIza_synthetic_primary_001'
    k2 = 'AQ.synthetic_backup_002'
    k3 = 'AIza_synthetic_third_003'
    v1.set_single_key(k1, slot=1, model='gemini-2.5-flash', mode='FAILOVER')
    v1.configure(slots_updates={2: k2, 3: k3}, mode='BALANCED')
    assert v1.configured and len(v1.active_keys()) == 3
    # Public state never leaks raw keys
    pub_json = json.dumps(v1.public_state())
    assert k1 not in pub_json and k2 not in pub_json and k3 not in pub_json

    # Reload from DPAPI file on restart
    v2 = GeminiKeyVault(tmp_path / 'vault')
    assert v2.mode == 'BALANCED' and v2.model == 'gemini-2.5-flash'
    assert v2.slots == {1: k1, 2: k2, 3: k3}

    # Balanced round-robin rotates across all 3 keys
    picked = [v2.next_key()[0] for _ in range(3)]
    assert picked == [1, 2, 3]

    # Failover skips cooled-down key 1 and picks key 2 immediately
    v2.configure(mode='FAILOVER')
    v2.record_cooldown(k1, 30.)
    assert v2.next_key() == (2, k2)
    assert v2.min_cooldown_remaining() == 0.


def test_apk_movie_source_revision_hash_matches_kotlin_protocol():
    style = default_subtitle_style()
    cues = [{
        'id': 'ocr-000001',
        'startMs': 1000,
        'endMs': 2500,
        'source': '你好',
        'translation': 'Xin chào',
        'approved': True,
        'origin': 'OCR',
        'model': 'user-edited',
        'error': '',
        'localDraft': '',
        'refinementState': '',
    }]
    sha = 'a' * 64
    rev = compute_source_revision(sha, 12345, 720, 1280, cues, style, [0.06, 0.72, 0.94, 0.96], 'OCR')

    # Independently compute Kotlin's exact length-prefixed SHA-256
    h = hashlib.sha256()
    for val in [
        sha, '12345', '720', '1280', '0.86', '0.045', 'false', 'true', '', '', '', '',
        'subtitle-appearance-v2', 'true', 'true',
        'source-region-v1', 'OCR', '0.06', '0.72', '0.94', '0.96',
        'ocr-000001', '1000', '2500', '你好', 'Xin chào', 'true', 'OCR', 'user-edited', '', '', '',
    ]:
        raw = val.encode('utf-8')
        h.update(struct.pack('>I', len(raw)))
        h.update(raw)
    assert rev == h.hexdigest()


class MockDriveServer:
    """In-memory Google Drive v3 appDataFolder mock implementing resumable uploads & appProperties."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.seq = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        qs = parse_qs(url.query)
        path = url.path

        # Resumable upload session PUT
        if path.startswith('/upload-session/'):
            sid = path.rsplit('/', 1)[-1]
            sess = self.sessions[sid]
            sess['data'].extend(request.content)
            cr = request.headers.get('content-range', '')
            total = int(cr.split('/')[-1])
            if len(sess['data']) < total:
                return httpx.Response(308, headers={'Range': f'bytes=0-{len(sess["data"]) - 1}'})
            self.seq += 1
            fid = f'drv_{self.seq:04d}'
            blob = bytes(sess['data'])
            self.files[fid] = {
                'id': fid,
                'name': sess['meta']['name'],
                'size': str(len(blob)),
                'sha256Checksum': hashlib.sha256(blob).hexdigest(),
                'appProperties': dict(sess['meta'].get('appProperties', {})),
                'content': blob,
            }
            return httpx.Response(200, json={'id': fid})

        # Resumable upload init POST
        if request.method == 'POST' and path == '/upload/drive/v3/files':
            self.seq += 1
            sid = f'sess_{self.seq}'
            self.sessions[sid] = {'meta': json.loads(request.content.decode('utf-8')), 'data': bytearray()}
            return httpx.Response(200, headers={'Location': f'http://drive.mock/upload-session/{sid}'})

        # List files in appDataFolder
        if request.method == 'GET' and path == '/drive/v3/files':
            assert qs.get('spaces') == ['appDataFolder']
            q = (qs.get('q') or [''])[0]
            matched = []
            for f in self.files.values():
                props = f['appProperties']
                ok = True
                for key, val in [
                    ('kind', None), ('projectId', None), ('revision', None), ('sha256', None),
                ]:
                    import re
                    m = re.search(rf"key='{key}' and value='([^']+)'", q)
                    if m and props.get(key) != m.group(1):
                        ok = False
                if ok:
                    matched.append({
                        'id': f['id'],
                        'name': f['name'],
                        'size': f['size'],
                        'appProperties': props,
                    })
            return httpx.Response(200, json={'files': matched})

        # File GET / PATCH / DELETE
        if path.startswith('/drive/v3/files/'):
            fid = path.rsplit('/', 1)[-1]
            if fid not in self.files:
                return httpx.Response(404, json={'error': 'not found'})
            f = self.files[fid]
            if request.method == 'GET':
                if qs.get('alt') == ['media']:
                    return httpx.Response(200, content=f['content'])
                return httpx.Response(200, json={
                    'id': f['id'],
                    'size': f['size'],
                    'sha256Checksum': f['sha256Checksum'],
                })
            if request.method == 'PATCH':
                body = json.loads(request.content.decode('utf-8'))
                f['appProperties'].update(body.get('appProperties', {}))
                return httpx.Response(200, json={'id': fid})
            if request.method == 'DELETE':
                del self.files[fid]
                return httpx.Response(204)

        return httpx.Response(404)


async def test_google_drive_appdata_movie_sync_and_api_vault_roundtrip(tmp_path):
    server = MockDriveServer()
    transport = httpx.MockTransport(server.handler)

    def make_drive(folder: Path) -> GoogleDriveSync:
        d = GoogleDriveSync(
            folder,
            drive_api='http://drive.mock/drive/v3',
            drive_upload_api='http://drive.mock/upload/drive/v3',
            client=httpx.AsyncClient(transport=transport),
        )
        d.account_email = 'user@example.com'
        d.access_token = 'synthetic-access-token'
        d.token_expiry = 9999999999.
        return d

    # Device A: save a translated film to Kho phim + upload to Drive + save Gemini API vault
    drive_a = make_drive(tmp_path / 'devA' / 'drive')
    lib_a = MovieLibrary(tmp_path / 'devA' / 'movies', tools=None, drive=drive_a)
    vault_a = GeminiKeyVault(tmp_path / 'devA' / 'vault')
    vault_a.set_single_key('AQ.synthetic_drive_vault_key_123', slot=1, model='gemini-2.5-flash')
    await drive_a.save_api_vault(vault_a.export_vault_payload())

    src_video = tmp_path / 'sample.mp4'
    src_video.write_bytes(b'synthetic-chinese-drama-video-bytes-12345')
    fake_job = {
        'id': 'a' * 24,
        'name': 'Phim Trung.mp4',
        'long_ocr': True,
        'options': {'roi': [0.06, 0.72, 0.94, 0.96]},
        'metadata': {'duration_ms': 60000, 'width': 720, 'height': 1280},
        'subtitle_style': default_subtitle_style(),
    }
    rows = [
        {'id': 'ocr-000001', 'start_ms': 1000, 'end_ms': 3000, 'text': '快走', 'translation': 'Đi mau', 'quality': 'user_approved', 'source_type': 'OCR', 'confidence': 0.99},
    ]
    saved = await lib_a.save_from_job(job=fake_job, source_path=src_video, rows=rows, account_email='user@example.com')
    uploaded = await lib_a.upload_to_drive(saved['id'])
    assert uploaded['syncState'] == 'SYNCED' and uploaded['cloudId']

    # Update watch progress on Device A -> synced to Drive as movie-progress
    await lib_a.update_progress(saved['id'], uploaded['episodes'][0]['id'], 15000)

    # Device B (fresh PC or APK): sync catalog & restore API vault from the exact same appDataFolder
    drive_b = make_drive(tmp_path / 'devB' / 'drive')
    lib_b = MovieLibrary(tmp_path / 'devB' / 'movies', tools=None, drive=drive_b)
    vault_b = GeminiKeyVault(tmp_path / 'devB' / 'vault')
    assert not vault_b.configured

    remote_vault = await drive_b.load_api_vault()
    assert vault_b.merge_remote_vault(remote_vault) is True
    assert vault_b.primary_key() == 'AQ.synthetic_drive_vault_key_123'

    movies_b = await lib_b.refresh_from_drive()
    assert len(movies_b) == 1
    m = movies_b[0]
    assert m['title'] == 'Phim Trung' and m['syncState'] == 'CLOUD'
    assert m['episodes'][0]['positionMs'] == 15000
    assert m['episodes'][0]['cueCount'] == 1

    # Download offline & verify SHA-256, captions, and SRT export
    offline = await lib_b.download_from_drive(m['id'])
    assert offline['syncState'] == 'SYNCED' and offline['availableOffline'] is True
    caps = lib_b.episode_captions(m['id'], offline['episodes'][0]['id'])
    assert caps == [{'start': 1000, 'end': 3000, 'text': 'Đi mau'}]
    _, srt = lib_b.episode_srt(m['id'], offline['episodes'][0]['id'])
    assert 'Đi mau' in srt

    await drive_a.close()
    await drive_b.close()


async def test_cue_review_edit_and_subtitle_style_api(tmp_path, monkeypatch):
    metadata = VideoMetadata(duration_ms=10000, width=720, height=1280, fps=25,
        streams=({'index': 0, 'type': 'video', 'codec': 'h264', 'is_text': False},
                 {'index': 1, 'type': 'subtitle', 'codec': 'subrip', 'is_text': True}), size_bytes=100, format_name='mp4')
    rows = [VideoSegment(id='cue-1', start_ms=500, end_ms=2000, text='你好', language='zh')]
    async def probe(*a, **kw): return metadata
    async def extract(*a, **kw): return rows
    monkeypatch.setattr(media_jobs, 'probe_video', probe)
    monkeypatch.setattr(media_jobs, 'extract_subtitle_stream', extract)

    def service(directory, manager, **kwargs):
        return VideoJobService(directory, manager, tools=Toolchain(tmp_path/'ffmpeg', tmp_path/'ffprobe'))

    runtime = PersonalVideoRuntime(tmp_path / 'app', client=FakePlan(), service_factory=service)
    app = personal_video_app(runtime, ROOT / 'windows-server/personal-video')
    auth = {'Authorization': 'Bearer ' + runtime.admin_token}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1', headers=auth) as api:
            up = await api.post('/api/films', content=b'fixture', headers={'X-Video-Name': 'test.mp4'})
            up.raise_for_status()
            await asyncio.wait_for(runtime.runner, 5)
            ident = up.json()[0]['id']

            # Style API
            st = await api.post(f'/api/films/{ident}/style', json={'yellowText': False, 'blurOriginal': True, 'sizeFraction': 0.055, 'position': 0.78})
            assert st.status_code == 200 and st.json()['style']['yellowText'] is False

            # Segments GET & inline edit POST
            segs = (await api.get(f'/api/films/{ident}/segments')).json()
            assert segs['total_segments'] == 1
            edited = await api.post(f'/api/films/{ident}/segments', json={'changes': [{'id': 'cue-1', 'translation': 'Chào bạn (đã sửa)', 'quality': 'user_approved'}]})
            assert edited.status_code == 200
            assert edited.json()['segments'][0]['translation'] == 'Chào bạn (đã sửa)'
            assert edited.json()['segments'][0]['quality'] == 'user_approved'

            # Save directly into Kho phim
            saved = await api.post(f'/api/movies/from-job/{ident}', json={'title': 'Phim Đã Sửa'})
            assert saved.status_code == 200 and saved.json()['title'] == 'Phim Đã Sửa'
            listed = (await api.get('/api/movies')).json()
            assert len(listed['movies']) == 1 and listed['movies'][0]['episodes'][0]['cueCount'] == 1
    finally:
        await runtime.close()
