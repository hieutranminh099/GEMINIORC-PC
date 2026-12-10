"""Google Drive OAuth 2.0 (Desktop loopback + PKCE) and APK-compatible appDataFolder sync.

Wire-compatible with Android APK `DriveVideoRepository.kt` (`com.gemini.ocr`):
- Scope: https://www.googleapis.com/auth/drive.appdata + openid + email
- Spaces: appDataFolder (must use a Desktop OAuth Client ID from the same Google Cloud Project as the APK)
- Manifest kinds: movie-manifest (schema 1), movie-source-manifest (schema 2), movie-progress, media
- Private Gemini API vault: gemini-api-vault (optional sync of user's API keys within their own appDataFolder)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode

import httpx

from .security import protect_secret, unprotect_secret

APPDATA_SCOPE = 'https://www.googleapis.com/auth/drive.appdata'
OAUTH_SCOPES = f'{APPDATA_SCOPE} openid email'
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
USERINFO_URL = 'https://www.googleapis.com/oauth2/v3/userinfo'
DRIVE_API = 'https://www.googleapis.com/drive/v3'
DRIVE_UPLOAD_API = 'https://www.googleapis.com/upload/drive/v3'
MAX_MANIFEST = 32 * 1024 * 1024
UPLOAD_CHUNK = 8 * 1024 * 1024
MAX_MEDIA = 20 * 1024**3
VALID_ID_RE = re.compile(r'[a-zA-Z0-9_-]{1,200}')

MOVIE_MEDIA_TYPES = {
    'mp4': 'video/mp4',
    'mkv': 'video/x-matroska',
    'webm': 'video/webm',
    'mov': 'video/quicktime',
    'avi': 'video/x-msvideo',
    '3gp': 'video/3gpp',
    'ts': 'video/mp2t',
}


class DriveSyncError(RuntimeError):
    def __init__(self, code: str, message: str, *, needs_auth: bool = False):
        super().__init__(message)
        self.code = code
        self.needs_auth = needs_auth


def _sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open('rb') as f:
        while chunk := f.read(128 * 1024):
            size += len(chunk)
            if size > MAX_MEDIA:
                raise DriveSyncError('media_too_large', 'Mỗi tệp sao lưu tối đa 20 GiB.')
            h.update(chunk)
    if size <= 0:
        raise DriveSyncError('empty_media', 'Tệp nguồn trống.')
    return size, h.hexdigest()


def _valid_id(file_id: str) -> str:
    if not isinstance(file_id, str) or not VALID_ID_RE.fullmatch(file_id):
        raise DriveSyncError('invalid_drive_id', 'ID Google Drive không hợp lệ.')
    return file_id


class GoogleDriveSync:
    """Manages Desktop OAuth credentials, tokens (DPAPI), and Drive appDataFolder sync."""

    def __init__(
        self,
        directory: Path,
        *,
        app_root: Path | None = None,
        drive_api: str = DRIVE_API,
        drive_upload_api: str = DRIVE_UPLOAD_API,
        token_url: str = TOKEN_URL,
        userinfo_url: str = USERINFO_URL,
        client: httpx.AsyncClient | None = None,
    ):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.app_root = Path(app_root) if app_root else None
        self.drive_api = drive_api.rstrip('/')
        self.drive_upload_api = drive_upload_api.rstrip('/')
        self.token_url = token_url
        self.userinfo_url = userinfo_url
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(60., connect=20.))

        self.oauth_file = self.directory / 'google-oauth-client.dpapi'
        self.token_file = self.directory / 'google-drive-token.dpapi'
        self.state_file = self.directory / 'google-drive-state.json'

        self.client_id: str = ''
        self.client_secret: str = ''
        self.access_token: str = ''
        self.refresh_token: str = ''
        self.token_expiry: float = 0.
        self.account_email: str = ''
        self.writer_id: str = ''
        self.last_status: str = 'Chưa kết nối Google Drive.'
        self.needs_auth: bool = False
        self.busy: bool = False

        self._pending_auth: dict | None = None
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        if self.state_file.is_file():
            with suppress(OSError, ValueError):
                st = json.loads(self.state_file.read_text(encoding='utf-8'))
                self.account_email = str(st.get('account_email', ''))
                self.writer_id = str(st.get('writer_id', ''))
                self.last_status = str(st.get('last_status', self.last_status))
                self.needs_auth = bool(st.get('needs_auth', False))
        if not self.writer_id:
            self.writer_id = str(uuid.uuid4())
            self._save_state()
        if self.oauth_file.is_file():
            with suppress(OSError, ValueError, RuntimeError):
                cfg = json.loads(unprotect_secret(self.oauth_file.read_text(encoding='utf-8')))
                self.client_id = str(cfg.get('client_id', '')).strip()
                self.client_secret = str(cfg.get('client_secret', '')).strip()
        if not self.client_id:
            self._auto_discover_oauth()
        if self.token_file.is_file():
            with suppress(OSError, ValueError, RuntimeError):
                tok = json.loads(unprotect_secret(self.token_file.read_text(encoding='utf-8')))
                self.refresh_token = str(tok.get('refresh_token', ''))
                self.access_token = str(tok.get('access_token', ''))
                self.token_expiry = float(tok.get('token_expiry', 0.))

    def _auto_discover_oauth(self) -> None:
        env_id = os.environ.get('GEMINI_ORC_GOOGLE_CLIENT_ID', '').strip()
        env_sec = os.environ.get('GEMINI_ORC_GOOGLE_CLIENT_SECRET', '').strip()
        if env_id and '.apps.googleusercontent.com' in env_id:
            self.client_id, self.client_secret = env_id, env_sec
            return
        roots = [self.directory.parent, self.directory]
        if self.app_root:
            roots.insert(0, self.app_root)
        candidates: list[Path] = []
        for root in roots:
            if not root or not root.is_dir():
                continue
            candidates.append(root / 'google-oauth-desktop.json')
            with suppress(OSError):
                candidates.extend(sorted(root.glob('client_secret*.json'))[:3])
        for candidate in candidates:
            if candidate.is_file():
                with suppress(OSError, ValueError, DriveSyncError):
                    self.configure_oauth(raw_json=candidate.read_text(encoding='utf-8'))
                    return

    def _save_state(self) -> None:
        tmp = self.state_file.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps({
                'account_email': self.account_email,
                'writer_id': self.writer_id,
                'last_status': self.last_status,
                'needs_auth': self.needs_auth,
            }, ensure_ascii=False), encoding='utf-8')
            tmp.replace(self.state_file)
        finally:
            tmp.unlink(missing_ok=True)

    def _save_encrypted(self, path: Path, data: dict) -> None:
        tmp = path.with_suffix('.tmp')
        try:
            tmp.write_text(protect_secret(json.dumps(data, ensure_ascii=False)), encoding='utf-8')
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    def set_status(self, message: str, *, busy: bool | None = None, needs_auth: bool | None = None) -> None:
        self.last_status = message
        if busy is not None:
            self.busy = busy
        if needs_auth is not None:
            self.needs_auth = needs_auth
        self._save_state()

    @property
    def oauth_configured(self) -> bool:
        return bool(self.client_id)

    @property
    def connected(self) -> bool:
        return bool(self.account_email and (self.refresh_token or self.access_token) and not self.needs_auth)

    def public_state(self) -> dict:
        masked_cid = f'{self.client_id[:12]}…{self.client_id[-16:]}' if len(self.client_id) > 32 else self.client_id
        return {
            'oauth_configured': self.oauth_configured,
            'client_id_masked': masked_cid,
            'connected': self.connected,
            'account_email': self.account_email,
            'status': self.last_status,
            'needs_auth': self.needs_auth,
            'busy': self.busy,
        }

    def configure_oauth(self, *, raw_json: str = '', client_id: str = '', client_secret: str = '') -> dict:
        """Accept either a downloaded Google Cloud Desktop OAuth JSON or manual client_id/client_secret."""
        if raw_json and raw_json.strip():
            try:
                parsed = json.loads(raw_json)
            except ValueError as err:
                raise DriveSyncError('invalid_oauth_json', 'Tệp JSON OAuth Desktop không hợp lệ.') from err
            section = parsed.get('installed') or parsed.get('web') or parsed
            if not isinstance(section, dict):
                raise DriveSyncError('invalid_oauth_json', 'Không tìm thấy mục installed/client_id trong JSON OAuth.')
            client_id = str(section.get('client_id', '')).strip()
            client_secret = str(section.get('client_secret', '')).strip()
        else:
            client_id = client_id.strip()
            client_secret = client_secret.strip()
        if not client_id or '.apps.googleusercontent.com' not in client_id:
            raise DriveSyncError('invalid_client_id', 'Client ID cần có dạng *.apps.googleusercontent.com từ Google Cloud Console.')
        self.client_id = client_id
        self.client_secret = client_secret
        self._save_encrypted(self.oauth_file, {'client_id': client_id, 'client_secret': client_secret})
        self.set_status('Đã lưu OAuth Desktop Client (mã hóa DPAPI). Bấm "Kết nối Google Drive" để đăng nhập.')
        return self.public_state()

    def begin_sign_in(self, redirect_uri: str) -> str:
        if not self.oauth_configured:
            raise DriveSyncError(
                'oauth_not_configured',
                'Chưa cấu hình OAuth Desktop Client ID (cùng Google Cloud Project với bản APK).',
                needs_auth=True,
            )
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
        self._pending_auth = {
            'state': state,
            'verifier': verifier,
            'redirect_uri': redirect_uri,
            'created_at': time.monotonic(),
        }
        params = {
            'client_id': self.client_id,
            'redirect_uri': redirect_uri,
            'response_type': 'code',
            'scope': OAUTH_SCOPES,
            'state': state,
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'access_type': 'offline',
            'prompt': 'consent select_account',
        }
        self.set_status('Đang chờ bạn chọn tài khoản Google và cấp quyền Drive…')
        return f'{AUTH_URL}?{urlencode(params)}'

    async def finish_sign_in(self, params: dict) -> str:
        pending = self._pending_auth
        self._pending_auth = None
        if not pending or time.monotonic() - pending['created_at'] > 600:
            raise DriveSyncError('oauth_expired', 'Phiên đăng nhập Google đã hết hạn. Hãy bấm kết nối lại.', needs_auth=True)
        if params.get('error'):
            raise DriveSyncError('oauth_denied', 'Bạn đã hủy hoặc từ chối cấp quyền Google Drive.', needs_auth=True)
        if params.get('state') != pending['state'] or not params.get('code'):
            raise DriveSyncError('oauth_invalid', 'Tham số callback Google OAuth không hợp lệ.', needs_auth=True)

        data = {
            'client_id': self.client_id,
            'code': params['code'],
            'code_verifier': pending['verifier'],
            'grant_type': 'authorization_code',
            'redirect_uri': pending['redirect_uri'],
        }
        if self.client_secret:
            data['client_secret'] = self.client_secret
        try:
            resp = await self.client.post(self.token_url, data=data)
        except httpx.HTTPError as err:
            raise DriveSyncError('oauth_network', 'Không kết nối được tới máy chủ Google OAuth.') from err
        if resp.status_code != 200:
            raise DriveSyncError('oauth_token_failed', f'Google OAuth từ chối mã xác thực (HTTP {resp.status_code}). Kiểm tra Client ID/Secret và quyền Test Users.', needs_auth=True)
        tok = resp.json()
        granted = str(tok.get('scope', '')).split()
        if APPDATA_SCOPE not in granted:
            raise DriveSyncError('drive_scope_missing', 'Bạn chưa cấp quyền dữ liệu riêng của ứng dụng (drive.appdata) trên Google Drive.', needs_auth=True)
        access = str(tok.get('access_token', '')).strip()
        refresh = str(tok.get('refresh_token', '')).strip() or self.refresh_token
        expires_in = int(tok.get('expires_in', 3600))
        if not access:
            raise DriveSyncError('oauth_no_token', 'Google không trả về access token.', needs_auth=True)

        # Verify email via userinfo
        u_resp = await self.client.get(self.userinfo_url, headers={'Authorization': f'Bearer {access}'})
        if u_resp.status_code != 200:
            raise DriveSyncError('userinfo_failed', 'Không xác minh được email tài khoản Google.', needs_auth=True)
        email = str(u_resp.json().get('email', '')).strip()
        if not email or '@' not in email:
            raise DriveSyncError('userinfo_invalid', 'Google không trả địa chỉ email hợp lệ.', needs_auth=True)

        self.access_token = access
        self.refresh_token = refresh
        self.token_expiry = time.time() + max(60, expires_in - 60)
        self.account_email = email
        self._save_encrypted(self.token_file, {
            'access_token': self.access_token,
            'refresh_token': self.refresh_token,
            'token_expiry': self.token_expiry,
        })
        self.set_status(f'Đã kết nối Google Drive: {email}.', needs_auth=False)
        return email

    def disconnect(self) -> None:
        self.access_token = ''
        self.refresh_token = ''
        self.token_expiry = 0.
        self.account_email = ''
        with suppress(OSError):
            self.token_file.unlink(missing_ok=True)
        self.set_status('Đã ngắt kết nối Google Drive trên máy này. Dữ liệu trên máy và Drive vẫn được giữ.', needs_auth=False)

    async def _ensure_access_token(self) -> str:
        if not self.account_email:
            raise DriveSyncError('drive_auth_required', 'Cần kết nối tài khoản Google Drive trước.', needs_auth=True)
        if self.access_token and time.time() < self.token_expiry:
            return self.access_token
        if not self.refresh_token or not self.client_id:
            self.set_status('Phiên Google Drive đã hết hạn. Hãy kết nối lại.', needs_auth=True)
            raise DriveSyncError('drive_auth_required', 'Cần kết nối lại tài khoản Google Drive.', needs_auth=True)
        data = {
            'client_id': self.client_id,
            'grant_type': 'refresh_token',
            'refresh_token': self.refresh_token,
        }
        if self.client_secret:
            data['client_secret'] = self.client_secret
        try:
            resp = await self.client.post(self.token_url, data=data)
        except httpx.HTTPError as err:
            raise DriveSyncError('drive_network', 'Không kết nối được tới Google để làm mới phiên.') from err
        if resp.status_code != 200:
            self.set_status('Phiên Google Drive đã hết hạn hoặc bị thu hồi. Hãy kết nối lại.', needs_auth=True)
            raise DriveSyncError('drive_auth_required', 'Cần kết nối lại tài khoản Google Drive.', needs_auth=True)
        tok = resp.json()
        self.access_token = str(tok.get('access_token', ''))
        self.token_expiry = time.time() + max(60, int(tok.get('expires_in', 3600)) - 60)
        self._save_encrypted(self.token_file, {
            'access_token': self.access_token,
            'refresh_token': self.refresh_token,
            'token_expiry': self.token_expiry,
        })
        return self.access_token

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        token = await self._ensure_access_token()
        headers = dict(kwargs.pop('headers', {}))
        headers['Authorization'] = f'Bearer {token}'
        try:
            resp = await self.client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as err:
            raise DriveSyncError('drive_network', 'Lỗi mạng khi giao tiếp với Google Drive.') from err
        if resp.status_code == 401:
            self.token_expiry = 0.
            token = await self._ensure_access_token()
            headers['Authorization'] = f'Bearer {token}'
            resp = await self.client.request(method, url, headers=headers, **kwargs)
        if resp.status_code == 401:
            self.set_status('Cần kết nối lại Google Drive.', needs_auth=True)
            raise DriveSyncError('drive_auth_required', 'Google Drive từ chối phiên đăng nhập. Hãy kết nối lại.', needs_auth=True)
        if resp.status_code == 403:
            raise DriveSyncError('drive_forbidden', 'Google Drive từ chối quyền hoặc vượt hạn mức. Kiểm tra Drive API và dung lượng.')
        if resp.status_code == 404:
            raise DriveSyncError('drive_not_found', 'Tệp không còn trên Google Drive. Hãy tải lại danh sách.')
        if resp.status_code == 429:
            raise DriveSyncError('drive_rate_limit', 'Google Drive đang giới hạn lượt gọi; hãy thử lại sau.')
        if resp.status_code >= 400 and resp.status_code != 308:
            raise DriveSyncError('drive_http_error', f'Google Drive trả về mã lỗi HTTP {resp.status_code}.')
        return resp

    async def list_files(self, query: str) -> list[dict]:
        rows: list[dict] = []
        page_token: str | None = None
        while True:
            params = {
                'spaces': 'appDataFolder',
                'q': f'trashed = false and ({query})',
                'pageSize': '1000',
                'fields': 'nextPageToken,files(id,name,size,appProperties)',
            }
            if page_token:
                params['pageToken'] = page_token
            resp = await self._request('GET', f'{self.drive_api}/files', params=params)
            body = resp.json()
            rows.extend(body.get('files', []))
            page_token = body.get('nextPageToken') or None
            if not page_token or len(rows) >= 50000:
                break
        return rows

    async def download_bytes(self, file_id: str, limit: int = MAX_MANIFEST) -> bytes:
        _valid_id(file_id)
        resp = await self._request('GET', f'{self.drive_api}/files/{file_id}', params={'alt': 'media'})
        if len(resp.content) > limit:
            raise DriveSyncError('manifest_too_large', 'Dữ liệu manifest Google Drive vượt giới hạn cho phép.')
        return resp.content

    async def download_file_verified(self, descriptor: dict, output: Path) -> None:
        file_id = _valid_id(descriptor['id'])
        expected_size = int(descriptor['size'])
        expected_sha = str(descriptor['sha256'])
        token = await self._ensure_access_token()
        part = output.with_name(output.name + '.pending')
        h = hashlib.sha256()
        count = 0
        try:
            async with self.client.stream(
                'GET',
                f'{self.drive_api}/files/{file_id}',
                params={'alt': 'media'},
                headers={'Authorization': f'Bearer {token}'},
            ) as resp:
                if resp.status_code == 401:
                    raise DriveSyncError('drive_auth_required', 'Cần kết nối lại Google Drive.', needs_auth=True)
                if resp.status_code >= 400:
                    raise DriveSyncError('drive_download_failed', f'Không tải được tệp từ Google Drive (HTTP {resp.status_code}).')
                with part.open('wb') as out:
                    async for chunk in resp.aiter_bytes(128 * 1024):
                        count += len(chunk)
                        if count > expected_size:
                            raise DriveSyncError('size_mismatch', 'Tệp cloud vượt kích thước đã khai báo.')
                        out.write(chunk)
                        h.update(chunk)
            if count != expected_size or h.hexdigest() != expected_sha:
                raise DriveSyncError('checksum_mismatch', 'Kiểm tra SHA-256 thất bại; bản tải chưa được lưu.')
            part.replace(output)
        finally:
            part.unlink(missing_ok=True)

    async def find_media(self, sha256: str, size: int) -> str | None:
        files = await self.list_files(
            f"appProperties has {{ key='kind' and value='media' }} and appProperties has {{ key='sha256' and value='{sha256}' }}"
        )
        for item in files:
            if str(item.get('size', '')) == str(size):
                return item['id']
        return None

    async def verify_upload(self, file_id: str, expected_size: int, expected_sha: str) -> None:
        _valid_id(file_id)
        resp = await self._request('GET', f'{self.drive_api}/files/{file_id}', params={'fields': 'size,sha256Checksum'})
        meta = resp.json()
        if str(meta.get('size', '')) != str(expected_size) or meta.get('sha256Checksum') != expected_sha:
            raise DriveSyncError('verify_failed', 'Google Drive chưa xác minh đúng dung lượng/SHA-256.')

    async def upload_resumable(
        self,
        *,
        role: str,
        size: int,
        sha256: str,
        mime: str,
        data_source: Path | bytes,
        project_id: str,
        revision: str,
        title: str = '',
        updated_at: int = 0,
        source_bytes: int = 0,
        final_kind: str = 'media',
        verify_server: bool = False,
        writer_id: str | None = None,
    ) -> str:
        props = {
            'kind': final_kind,
            'projectId': project_id,
            'revision': revision,
            'sha256': sha256,
        }
        if writer_id:
            props['writerId'] = writer_id
        if role.endswith('manifest') or role in ('movie-progress', 'gemini-api-vault'):
            props['title'] = title[:25]
            props['updatedAt'] = str(updated_at)
            props['sourceBytes'] = str(source_bytes)
        staging_props = dict(props, kind='staging')
        metadata = {
            'name': f'gemini-ocr-{project_id}-{revision}-{role}',
            'parents': ['appDataFolder'],
            'appProperties': staging_props,
        }
        init_resp = await self._request(
            'POST',
            f'{self.drive_upload_api}/files',
            params={'uploadType': 'resumable', 'fields': 'id'},
            headers={
                'X-Upload-Content-Type': mime,
                'X-Upload-Content-Length': str(size),
                'Content-Type': 'application/json; charset=utf-8',
            },
            content=json.dumps(metadata, ensure_ascii=False).encode('utf-8'),
        )
        session_url = init_resp.headers.get('Location') or init_resp.headers.get('location')
        if not session_url:
            raise DriveSyncError('upload_session_missing', 'Google Drive không trả về phiên upload.')

        uploaded_hash = hashlib.sha256()
        offset = 0
        file_id = ''
        if isinstance(data_source, bytes):
            stream_ctx = None
        else:
            stream_ctx = data_source.open('rb')
        try:
            while offset < size:
                wanted = min(UPLOAD_CHUNK, size - offset)
                chunk = data_source[offset:offset + wanted] if isinstance(data_source, bytes) else stream_ctx.read(wanted)
                if not chunk:
                    raise DriveSyncError('source_changed', 'Tệp nguồn thay đổi trong lúc tải lên.')
                uploaded_hash.update(chunk)
                end_byte = offset + len(chunk) - 1
                is_final = offset + len(chunk) == size
                put_resp = await self._request(
                    'PUT',
                    session_url,
                    headers={
                        'Content-Range': f'bytes {offset}-{end_byte}/{size}',
                        'Content-Type': mime,
                    },
                    content=chunk,
                )
                offset += len(chunk)
                if is_final:
                    file_id = _valid_id(put_resp.json()['id'])
        finally:
            if stream_ctx is not None:
                stream_ctx.close()

        if uploaded_hash.hexdigest() != sha256:
            with suppress(Exception):
                await self._request('DELETE', f'{self.drive_api}/files/{file_id}')
            raise DriveSyncError('source_changed', 'Tệp nguồn thay đổi trong lúc tải lên; chưa tạo bản cloud.')
        if verify_server:
            await self.verify_upload(file_id, size, sha256)
        await self._request(
            'PATCH',
            f'{self.drive_api}/files/{file_id}',
            params={'fields': 'id'},
            headers={'Content-Type': 'application/json; charset=utf-8'},
            content=json.dumps({'appProperties': props}, ensure_ascii=False).encode('utf-8'),
        )
        return file_id

    # ---------------- Gemini API Vault in appDataFolder ----------------

    async def save_api_vault(self, payload: dict) -> str:
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        sha = hashlib.sha256(raw).hexdigest()
        existing = await self.list_files(
            f"appProperties has {{ key='kind' and value='gemini-api-vault' }} and appProperties has {{ key='revision' and value='{sha}' }}"
        )
        if existing:
            return existing[0]['id']
        return await self.upload_resumable(
            role='gemini-api-vault',
            size=len(raw),
            sha256=sha,
            mime='application/json',
            data_source=raw,
            project_id='gemini-api-vault',
            revision=sha,
            title='gemini-api-vault',
            updated_at=int(payload.get('updated_at') or int(time.time() * 1000)),
            final_kind='gemini-api-vault',
        )

    async def load_api_vault(self) -> dict | None:
        files = await self.list_files("appProperties has { key='kind' and value='gemini-api-vault' }")
        if not files:
            return None
        newest = max(files, key=lambda item: int((item.get('appProperties') or {}).get('updatedAt', '0') or 0))
        raw = await self.download_bytes(newest['id'])
        return json.loads(raw.decode('utf-8'))

    # ---------------- APK-Compatible Movie Library Sync ----------------

    async def list_movies(self) -> list[dict]:
        """List all APK-compatible movie-manifest & movie-source-manifest items with merged watch progress."""
        pos_files = await self.list_files("appProperties has { key='kind' and value='movie-progress' }")
        pos_by_movie: dict[str, dict[str, dict]] = {}
        for item in pos_files:
            props = item.get('appProperties') or {}
            mid = props.get('projectId', '')
            writer = props.get('writerId', 'legacy')
            if not mid:
                continue
            prev = pos_by_movie.setdefault(mid, {}).get(writer)
            key_cur = (int(props.get('updatedAt', '0') or 0), props.get('revision', ''))
            key_prev = (int((prev.get('appProperties') or {}).get('updatedAt', '0') or 0), (prev.get('appProperties') or {}).get('revision', '')) if prev else (-1, '')
            if key_cur >= key_prev:
                pos_by_movie[mid][writer] = item

        m1 = await self.list_files("appProperties has { key='kind' and value='movie-manifest' }")
        m2 = await self.list_files("appProperties has { key='kind' and value='movie-source-manifest' }")
        latest_by_movie: dict[str, dict] = {}
        for item in m1 + m2:
            props = item.get('appProperties') or {}
            mid = props.get('projectId', '')
            if not mid:
                continue
            prev = latest_by_movie.get(mid)
            ts_cur = int(props.get('updatedAt', '0') or 0)
            ts_prev = int((prev.get('appProperties') or {}).get('updatedAt', '0') or 0) if prev else -1
            if ts_cur >= ts_prev:
                latest_by_movie[mid] = item

        records: list[dict] = []
        for mid, item in latest_by_movie.items():
            try:
                raw = await self.download_bytes(item['id'])
                envelope = json.loads(raw.decode('utf-8'))
                if envelope.get('kind') != 'movie' or envelope.get('schema') not in (1, 2):
                    continue
                movie = dict(envelope['movie'])
                movie['cloudId'] = item['id']
                movie['syncState'] = 'CLOUD'
                movie['accountEmail'] = self.account_email
                movie['_media'] = envelope.get('media', [])
                episodes = [dict(ep) for ep in movie.get('episodes', [])]
                updated_at = int(movie.get('updatedAt') or movie.get('confirmedAt') or 0)

                for p_item in pos_by_movie.get(mid, {}).values():
                    with suppress(Exception):
                        p_raw = json.loads((await self.download_bytes(p_item['id'])).decode('utf-8'))
                        if p_raw.get('schema') != 1 or p_raw.get('kind') != 'movie-progress' or p_raw.get('movieId') != mid:
                            continue
                        snap_at = int(p_raw.get('updatedAt') or 0)
                        updated_at = max(updated_at, snap_at)
                        ep_map = {r['id']: r for r in p_raw.get('episodes', []) if isinstance(r, dict) and 'id' in r}
                        for ep in episodes:
                            row = ep_map.get(ep['id'])
                            if not row:
                                continue
                            inc_ts = int(row.get('positionUpdatedAt') or snap_at)
                            cur_ts = int(ep.get('positionUpdatedAt') or 0)
                            inc_pos = max(0, min(int(ep.get('durationMs') or 0), int(row.get('positionMs') or 0)))
                            if inc_ts > cur_ts:
                                ep['positionMs'] = inc_pos
                                ep['positionUpdatedAt'] = inc_ts
                                ep['positionConflict'] = bool(row.get('positionConflict', False))
                            elif inc_ts == cur_ts and inc_pos != int(ep.get('positionMs') or 0):
                                ep['positionMs'] = min(int(ep.get('positionMs') or 0), inc_pos)
                                ep['positionConflict'] = True
                movie['episodes'] = episodes
                movie['updatedAt'] = updated_at
                records.append(movie)
            except Exception:
                continue
        records.sort(key=lambda r: int(r.get('confirmedAt') or 0), reverse=True)
        return records

    async def publish_movie(self, movie: dict, portable_movie: dict, on_progress: Callable[[str], None] | None = None) -> str:
        """Upload media blobs + cover + APK-compatible movie-manifest / movie-source-manifest."""
        media_rows = []
        source_movie = any(ep.get('source') is not None for ep in movie.get('episodes', []))
        for ep in movie.get('episodes', []):
            src = ep.get('source')
            local_path = Path(src['localPath']) if (src and src.get('localPath')) else Path(ep.get('path', ''))
            if not local_path.is_file():
                raise DriveSyncError('missing_episode_media', 'Không tìm thấy tệp video nguồn trên máy để đồng bộ.')
            ext = local_path.suffix.lstrip('.').lower()
            mime = MOVIE_MEDIA_TYPES.get(ext, 'application/octet-stream')
            size, sha = await asyncio.to_thread(_sha256_file, local_path)
            if src and (sha != src['sha256'] or size != int(src['bytes'])):
                raise DriveSyncError('source_changed', 'Video nguồn đã thay đổi; không đồng bộ bản khác với snapshot đã xác nhận.')
            if on_progress:
                on_progress(f"Đang tải {ep['title'][:50]} lên Google Drive…")
            existing = await self.find_media(sha, size)
            if existing:
                await self.verify_upload(existing, size, sha)
                file_id = existing
            else:
                file_id = await self.upload_resumable(
                    role='movie-media',
                    size=size,
                    sha256=sha,
                    mime=mime,
                    data_source=local_path,
                    project_id=movie['id'],
                    revision='movie',
                    final_kind='media',
                    verify_server=True,
                )
            media_rows.append({
                'role': 'episode',
                'episodeId': ep['id'],
                'id': file_id,
                'size': size,
                'sha256': sha,
                'mime': mime,
            })

        cover_path = Path(movie.get('coverPath', '')) if movie.get('coverPath') else None
        if cover_path and cover_path.is_file():
            c_size, c_sha = await asyncio.to_thread(_sha256_file, cover_path)
            existing = await self.find_media(c_sha, c_size)
            if existing:
                await self.verify_upload(existing, c_size, c_sha)
                c_id = existing
            else:
                c_id = await self.upload_resumable(
                    role='movie-media',
                    size=c_size,
                    sha256=c_sha,
                    mime='image/jpeg',
                    data_source=cover_path,
                    project_id=movie['id'],
                    revision='movie',
                    final_kind='media',
                    verify_server=True,
                )
            media_rows.append({
                'role': 'cover',
                'id': c_id,
                'size': c_size,
                'sha256': c_sha,
                'mime': 'image/jpeg',
            })

        manifest_kind = 'movie-source-manifest' if source_movie else 'movie-manifest'
        envelope = {
            'schema': 2 if source_movie else 1,
            'kind': 'movie',
            'movie': portable_movie,
            'media': media_rows,
        }
        raw = json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if len(raw) > MAX_MANIFEST:
            raise DriveSyncError('manifest_too_large', 'Danh mục phim vượt 32 MiB.')
        rev = hashlib.sha256(raw).hexdigest()
        existing = await self.list_files(
            f"appProperties has {{ key='kind' and value='{manifest_kind}' }} and appProperties has {{ key='projectId' and value='{movie['id']}' }} and appProperties has {{ key='revision' and value='{rev}' }}"
        )
        if existing:
            return existing[0]['id']
        total_bytes = sum(int(m['size']) for m in media_rows)
        return await self.upload_resumable(
            role='movie-manifest',
            size=len(raw),
            sha256=rev,
            mime='application/json',
            data_source=raw,
            project_id=movie['id'],
            revision=rev,
            title=movie['title'],
            updated_at=int(movie.get('updatedAt') or int(time.time() * 1000)),
            source_bytes=total_bytes,
            final_kind=manifest_kind,
            verify_server=True,
        )

    async def publish_movie_progress(self, movie: dict) -> str:
        if not movie.get('cloudId'):
            raise DriveSyncError('not_synced', 'Đồng bộ phim lên Drive trước khi gửi vị trí xem.')
        envelope = {
            'schema': 1,
            'kind': 'movie-progress',
            'movieId': movie['id'],
            'writerId': self.writer_id,
            'updatedAt': int(movie.get('updatedAt') or int(time.time() * 1000)),
            'episodes': [
                {
                    'id': ep['id'],
                    'positionMs': int(ep.get('positionMs') or 0),
                    'positionUpdatedAt': int(ep.get('positionUpdatedAt') or 0),
                    'positionConflict': bool(ep.get('positionConflict', False)),
                }
                for ep in movie.get('episodes', [])
            ],
        }
        raw = json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        rev = hashlib.sha256(raw).hexdigest()
        existing = await self.list_files(
            f"appProperties has {{ key='kind' and value='movie-progress' }} and appProperties has {{ key='projectId' and value='{movie['id']}' }} and appProperties has {{ key='revision' and value='{rev}' }}"
        )
        if existing:
            return existing[0]['id']
        return await self.upload_resumable(
            role='movie-progress',
            size=len(raw),
            sha256=rev,
            mime='application/json',
            data_source=raw,
            project_id=movie['id'],
            revision=rev,
            title=movie['title'],
            updated_at=int(envelope['updatedAt']),
            final_kind='movie-progress',
            verify_server=True,
            writer_id=self.writer_id,
        )

    async def download_movie_media(self, cloud_id: str, dest_folder: Path, on_progress: Callable[[str], None] | None = None) -> dict:
        raw = await self.download_bytes(cloud_id)
        envelope = json.loads(raw.decode('utf-8'))
        movie = dict(envelope['movie'])
        media_rows = envelope.get('media', [])
        dest_folder.mkdir(parents=True, exist_ok=True)
        rev = str(uuid.uuid4())
        episodes = []
        for idx, ep in enumerate(movie.get('episodes', [])):
            ep = dict(ep)
            matches = [m for m in media_rows if m.get('role') == 'episode' and m.get('episodeId') == ep['id']]
            if len(matches) != 1:
                raise DriveSyncError('invalid_media_manifest', 'Danh mục media của tập phim không hợp lệ.')
            desc = matches[0]
            mime = desc.get('mime', 'video/mp4')
            ext = next((k for k, v in MOVIE_MEDIA_TYPES.items() if v == mime), 'mp4')
            target = dest_folder / f'{rev}-{idx}.{ext}'
            if on_progress:
                on_progress(f"Đang tải {ep['title'][:50]} về máy…")
            await self.download_file_verified(desc, target)
            ep['path'] = str(target)
            if ep.get('source') is not None:
                src = dict(ep['source'])
                src['localPath'] = str(target)
                src['uri'] = target.as_uri()
                ep['source'] = src
            episodes.append(ep)
        covers = [m for m in media_rows if m.get('role') == 'cover']
        cover_path = ''
        if covers:
            c_target = dest_folder / f'{rev}-cover.jpg'
            await self.download_file_verified(covers[0], c_target)
            cover_path = str(c_target)
        movie['episodes'] = episodes
        movie['coverPath'] = cover_path
        movie['cloudId'] = cloud_id
        movie['syncState'] = 'SYNCED'
        movie['accountEmail'] = self.account_email
        movie['message'] = 'Đã tải về và xác minh SHA-256; có thể xem ngoại tuyến.'
        return movie

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()
