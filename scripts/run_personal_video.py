"""Launch the personal video application on loopback."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import socket
import sys
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / 'windows-server' / 'personal-video'
sys.path.insert(0, str(ROOT / 'windows-server'))


def default_data_dir():
    local = os.environ.get('LOCALAPPDATA')
    return (Path(local) if local else Path.home() / '.local' / 'share') / 'GeminiOCR-New'


@contextmanager
def lock_directory(directory):
    with (directory / 'instance.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            if lock.tell() == 0:
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError:
            yield False
        else:
            yield True


async def run_server(server, sock, base_url, access_url, no_browser, ready, desktop=False):
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started and not task.done():
        await asyncio.sleep(.05)
    if not server.started:
        await task
        raise RuntimeError('Không khởi động được máy chủ cục bộ.')
    try:
        ready()
    except OSError:
        server.should_exit = True
        await task
        raise
    if desktop:
        # The desktop launcher reads this handshake through its private stdout pipe.
        print(json.dumps(dict(url=access_url, owns_server=True)), flush=True)
    else:
        print(f'Gemini OCR đang chạy tại {base_url}. Nhấn Ctrl+C để dừng.', flush=True)
    if not (no_browser or desktop) and not webbrowser.open(access_url):
        server.should_exit = True
        await task
        raise RuntimeError('Không mở được trình duyệt mặc định. Kiểm tra cài đặt rồi thử lại.')
    await task


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=default_data_dir())
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--check-installation', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--desktop', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('--port phải từ 0 đến 65535.')
    try:
        from app.personal_video import PersonalVideoRuntime, personal_video_app
        from app.security import protect_secret, unprotect_secret
        import uvicorn
        if not (STATIC / 'index.html').is_file():
            raise RuntimeError('Thiếu giao diện cá nhân. Hãy giải nén đầy đủ thư mục bản phát hành.')
        if args.check_installation:
            return 0

        directory = args.data_dir.resolve()
        directory.mkdir(parents=True, exist_ok=True)
        instance = directory / 'window.dpapi'
        with lock_directory(directory) as acquired:
            if not acquired:
                if os.name == 'nt' and not args.check and (args.desktop or not args.no_browser) and instance.is_file():
                    with suppress(OSError, ValueError, KeyError, RuntimeError):
                        saved = json.loads(unprotect_secret(instance.read_text(encoding='utf-8')))['url']
                        if re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}/#access=[\w-]{43}', saved):
                            if args.desktop:
                                print(json.dumps(dict(url=saved, owns_server=False)), flush=True)
                                return 0
                            if webbrowser.open(saved):
                                return 0
                raise RuntimeError('Thư mục dữ liệu đang được một phiên Gemini OCR khác sử dụng.')
            if args.check:
                runtime = PersonalVideoRuntime(directory, media_roots=[ROOT / '.tools' / 'video-runtime'])
                try:
                    print(json.dumps(dict(media_ready=runtime.service.tools is not None, static_ready=True)))
                    return 0 if runtime.service.tools is not None else 1
                finally:
                    asyncio.run(runtime.close())

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                if os.name == 'nt' and hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(('127.0.0.1', args.port))
                runtime = PersonalVideoRuntime(directory, media_roots=[ROOT / '.tools' / 'video-runtime'])
                runtime.port = sock.getsockname()[1]
                base = f'http://127.0.0.1:{runtime.port}'
                access = f'{base}/#access={runtime.admin_token}'
                app = personal_video_app(runtime, STATIC)
                config = uvicorn.Config(app, host='127.0.0.1', port=runtime.port, access_log=False,
                    log_level='warning', log_config=None, server_header=False, date_header=False)
                server = uvicorn.Server(config)
                runtime.request_shutdown = lambda: setattr(server, 'should_exit', True)
                def ready():
                    if os.name != 'nt':
                        return
                    temporary = instance.with_suffix('.tmp')
                    try:
                        temporary.write_text(protect_secret(json.dumps(dict(url=access))), encoding='utf-8')
                        temporary.replace(instance)
                    finally:
                        temporary.unlink(missing_ok=True)
                try:
                    asyncio.run(run_server(server, sock, base, access, args.no_browser, ready, args.desktop))
                finally:
                    if os.name == 'nt':
                        instance.unlink(missing_ok=True)
        return 0
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        print(f'Không mở được Gemini OCR: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
