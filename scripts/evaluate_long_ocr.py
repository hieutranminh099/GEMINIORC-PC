"""Compare CPU OCR against timestamped synthetic Chinese subtitles."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from collections import namedtuple

Cue = namedtuple("Cue", "start_ms end_ms text")

ROI = (.12, .60, .88, .98)
TOLERANCE_MS = 40
TRUTH = (
    Cue(130, 260, '快走'),
    Cue(450, 1100, '等等\n别动'),
    Cue(1100, 1550, '我来了'),
    Cue(1550, 1900, '你来了'),
    Cue(2150, 2750, '快走'),
    Cue(3030, 3200, '回家吧'),
)


def render_fixture(ffmpeg, directory, font):
    shutil.copyfile(font, directory / 'fixture.ttf')
    filters = []
    for cue in TRUTH:
        for line_number, line in enumerate(cue.text.splitlines()):
            filters.append(
                f'drawtext=fontfile=fixture.ttf:text={line}:fontsize=42:'
                f'fontcolor=white:x=(w-tw)/2:y={340 + line_number * 45}:'
                f"enable='gte(t,{cue.start_ms / 1000})*lt(t,{cue.end_ms / 1000})'"
            )
    # Vary frame intervals, keeping the intended cue boundaries.
    filters.append("select='not(eq(mod(n,10),2)+eq(mod(n,10),7))'")
    output = directory / 'fixture.mkv'
    subprocess.run([str(ffmpeg), '-v', 'error', '-y', '-f', 'lavfi', '-i',
        'color=c=black:size=360x480:rate=100:duration=3.2', '-filter_threads', '1',
        '-vf', ','.join(filters), '-fps_mode', 'passthrough', '-threads', '1',
        '-c:v', 'ffv1', output.name], cwd=directory, check=True)
    return output


async def measure(video, dense, tools):
    from app import video_ocr
    from evaluate_ocr_ab import score

    original = video_ocr.iter_video_frames
    metrics = dict(ocr_calls=0, ocr_s=0., frames=0, decoded_roi_bytes=0, decode_crop_wait_s=0.)
    async def frames(*args, **kwargs):
        iterator = original(*args, **kwargs)
        try:
            while True:
                started = time.perf_counter()
                frame = await anext(iterator)
                metrics['decode_crop_wait_s'] += time.perf_counter() - started
                metrics['frames'] += 1
                metrics['decoded_roi_bytes'] += len(frame.rgb)
                yield frame
        except StopAsyncIteration:
            return
        finally:
            await iterator.aclose()

    video_ocr.iter_video_frames = frames
    started = time.perf_counter()
    recognizer = video_ocr.RapidOcrRecognizer('zh', **({'dense': True} if dense else {}))
    metrics['model_load_s'] = time.perf_counter() - started

    class TimedRecognizer:
        cache_exact_frames = True

        def __call__(self, frame):
            started = time.perf_counter()
            observation = recognizer(frame)
            metrics['ocr_s'] += time.perf_counter() - started
            metrics['ocr_calls'] += 1
            return observation

    started = time.perf_counter()
    rows = await video_ocr.ocr_video(video, tools, recognizer=TimedRecognizer(),
                                    roi=ROI, sample_ms=0 if dense else 250)
    metrics['scan_s'] = time.perf_counter() - started
    result = dict(metrics, **score(TRUTH, rows, tolerance_ms=TOLERANCE_MS),
                  recognized=[r.text for r in rows])
    video_ocr.iter_video_frames = original
    if dense:
        resumed = await video_ocr.ocr_video(video, tools, recognizer=recognizer,
            roi=ROI, sample_ms=0, start_ms=1100, verify_end=True)
        assert [(r.start_ms, r.end_ms, r.text) for r in resumed] == [
            (r.start_ms, r.end_ms, r.text) for r in rows if r.start_ms >= 1100]
    result['mock_pipeline'] = await measure_pipeline(video, dense, tools)
    return result


async def measure_pipeline(video, dense, tools):
    import httpx
    from app.personal_video import PersonalVideoRuntime, personal_video_app
    from app.video_jobs import VideoJobService

    class MockBackend:
        configured = True
        selected_model = 'gemini-fixture'
        calls = 0

        async def translate_rows(self, targets, source, dialogue, model):
            self.calls += 1
            await asyncio.sleep(.100)
            return {r['id']: 'Bản dịch giả lập' for r in targets}, {}

        async def close(self):
            pass

    times = dict(first_translation_s=None, timeline_checkpoint_s=0.)
    class MeteredService(VideoJobService):
        async def _write_checkpoint(self, job, filename, value):
            started = time.perf_counter()
            await super()._write_checkpoint(job, filename, value)
            if filename == 'timeline.json':
                times['timeline_checkpoint_s'] += time.perf_counter() - started
                if times['first_translation_s'] is None and any(row.get('translation') for row in value):
                    times['first_translation_s'] = time.perf_counter() - scanning

    scanning = 0.
    os.environ['GEMINI_OCR_EARLY_DRAFTS'] = '0'
    with tempfile.TemporaryDirectory(prefix='long-ocr-app-') as directory:
        backend = MockBackend()
        runtime = PersonalVideoRuntime(directory, client=backend, gemini=backend,
            service_factory=lambda folder, manager, **_: MeteredService(folder, manager, tools=tools))
        static = Path(sys.modules['app.personal_video'].__file__).resolve().parents[1] / 'personal-video'
        app = personal_video_app(runtime, static)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                    headers={'Authorization': 'Bearer ' + runtime.admin_token}) as api:
                upload = await api.post('/api/films', params=dict(provider='gemini', gemini_model='gemini-fixture',
                    long_ocr=str(dense).lower(), enqueue=str(not dense).lower(),
                    series='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'), content=video.read_bytes(),
                    headers={'X-Video-Name': video.name})
                upload.raise_for_status()
                ident = upload.json()[0]['id']
                if dense:
                    preview = await api.post(f'/api/films/{ident}/ocr-preview', json=dict(timestamp_ms=500, roi=ROI))
                    preview.raise_for_status()
                    assert preview.json()['text'] and preview.json()['jpeg']
                else:
                    runtime.service._job(ident)['options']['roi'] = ROI
                scanning = time.perf_counter()
                (await api.post(f'/api/films/{ident}/resume', params={'preview_id': preview.json()['preview_id']} if dense else {})).raise_for_status()
                await asyncio.wait_for(runtime.runner, 60)
                times['complete_s'] = time.perf_counter() - scanning
                job = runtime.service._job(ident)
                assert job['status'] == 'completed', job.get('error')
                times['mock_requests'] = backend.calls
                times['ocr_wait_translation_s'] = job['progress'].get('ocr_wait_translation_s', 0.)
                output = runtime.service._public(job)['outputs'][0]
                srt = await api.get(output['url'])
                srt.raise_for_status()
                assert 'Bản dịch giả lập' in srt.content.decode('utf-8-sig')
        finally:
            await runtime.close()
    return times


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, help='checkout of the unchanged main branch')
    parser.add_argument('--font', type=Path, help='Chinese font, such as Noto Sans CJK')
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--source', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--dense', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    source = (args.source or Path(__file__).resolve().parents[1]).resolve()
    sys.path.insert(0, str(source / 'windows-server'))
    from app.video_media import discover_tools

    tools = discover_tools()
    if not tools:
        parser.error('FFmpeg and ffprobe are required')
    if args.worker:
        from app import video_ocr
        module = Path(video_ocr.__file__).resolve()
        if module != source / 'windows-server/app/video_ocr.py':
            raise RuntimeError(f'Unexpected OCR module {module}')
        result = asyncio.run(measure(args.worker, args.dense, tools))
        result.update(module=str(module), sha=subprocess.check_output(
            ['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip())
        print(json.dumps(result, ensure_ascii=True))
        return
    if not args.baseline or not args.font:
        parser.error('--baseline and --font are required')
    with tempfile.TemporaryDirectory(prefix='long-ocr-') as directory:
        video = render_fixture(tools.ffmpeg, Path(directory), args.font.resolve())
        current = Path(__file__).resolve().parents[1]
        runs = {}
        for name, source, options in [('main', args.baseline, []), ('long_ocr', current, ['--dense'])]:
            command = [sys.executable, __file__, '--worker', str(video), '--source', str(source), *options]
            runs[name] = json.loads(subprocess.check_output(command))
        print(json.dumps(runs, indent=2, ensure_ascii=True))


if __name__ == '__main__':
    main()
