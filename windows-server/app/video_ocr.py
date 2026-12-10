"""Incremental burned-in subtitle OCR with bounded frame memory and real PTS.

The recognizer is replaceable for deterministic tests. Optional RapidOCR runs
locally on CPU; no video frame is sent to Gemini or another service.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import time
import unicodedata

from .video_media import (INPUT_FORMATS, Toolchain, VideoCancelled, VideoMediaError,
    VideoSegment, _input, _process_options, _ready, probe_video, stop_process,
    validate_roi, wait_process_ready)


@dataclass(frozen=True)
class OcrObservation:
    text: str
    confidence: float
    uncertain: bool = False
    boxes: tuple[tuple[int, int, int, int], ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class VideoFrame:
    timestamp_ms: int
    width: int
    height: int
    rgb: bytes


def ocr_available():
    try:
        import importlib.util
        return importlib.util.find_spec('rapidocr_onnxruntime') is not None
    except (ValueError, ImportError):
        return False


class RapidOcrRecognizer:
    """Lazy-loaded, local Chinese/English CPU recognizer; never downloads weights."""
    cache_exact_frames = True

    def __init__(self, language='zh', *, rec_model_path=None, rec_keys_path=None, model_roots=(), dense=False):
        self.language=language
        self.dense = dense
        if rec_model_path is None and language in ('ja', 'ko'):
            filename = {'ja': 'japan_PP-OCRv4_rec_mobile.onnx', 'ko': 'korean_PP-OCRv4_rec_mobile.onnx'}[language]
            for root in model_roots:
                for directory in (Path(root), Path(root) / 'ocr'):
                    if (directory / filename).is_file():
                        rec_model_path = directory / filename
                        break
                if rec_model_path is not None:
                    break
        if language not in ('zh', 'en') and rec_model_path is None:
            raise VideoMediaError('ocr_language_unavailable', 'OCR video hiện có mô hình Trung/Anh. Nhật/Hàn cần mô hình nhận dạng riêng; có thể dùng subtitle stream.')
        try:
            from rapidocr_onnxruntime import RapidOCR
            options = dict(det_use_cuda=False, rec_use_cuda=False, cls_use_cuda=False,
                           intra_op_num_threads=2 if os.getenv('GEMINI_OCR_TWO_THREADS') == '1' else 1,
                           inter_op_num_threads=1)
            if rec_model_path is not None:
                if not Path(rec_model_path).is_file():
                    raise VideoMediaError('ocr_model_missing', 'Không tìm thấy mô hình OCR đã cấu hình.')
                options['rec_model_path'] = str(rec_model_path)
            if rec_keys_path is not None:
                options['rec_keys_path'] = str(rec_keys_path)
            self.engine = RapidOCR(**options)
        except ImportError as error:
            raise VideoMediaError('ocr_unavailable', 'Chưa có RapidOCR. Cài rapidocr_onnxruntime và onnxruntime CPU trong môi trường ứng dụng; không cần GPU.') from error

    def __call__(self, frame: VideoFrame) -> OcrObservation:
        import numpy as np
        # FFmpeg's raw bytes are RGB; RapidOCR's ndarray convention is BGR.
        image = np.frombuffer(frame.rgb, dtype=np.uint8).reshape(frame.height, frame.width, 3)[:, :, ::-1].copy()
        # Keep low-scoring text for review in dense mode. A detector with
        # no boxes can then be distinguished from unrecognized boxes.
        result, _ = self.engine(image, text_score=0.) if self.dense else self.engine(image)
        if not result:
            return OcrObservation('', 0.)
        lines = []
        for box, text, confidence in result:
            source_text=str(text).strip()
            source_pattern={'zh':r'[\u3400-\u9fff\uf900-\ufaff]','ja':r'[\u3040-\u30ff\u3400-\u9fff]','ko':r'[\uac00-\ud7af\u1100-\u11ff]'}.get(self.language)
            if source_text and (source_pattern is None or re.search(source_pattern,source_text)):
                top = min(float(point[1]) for point in box)
                bottom = max(float(point[1]) for point in box)
                left = min(float(point[0]) for point in box)
                right = max(float(point[0]) for point in box)
                lines.append((top, bottom, left, source_text, float(confidence), right))
        if not lines:
            return OcrObservation('', 0., uncertain=True)
        if self.dense:
            # Keep a weak standalone reading, but do not concatenate weak
            # background detections onto clearly recognized subtitle rows.
            confident = [line for line in lines if line[4] >= .5]
            if confident and len(confident) != len(lines):
                observed = _read_subtitle_boxes(confident, preserve_rows=True)
                return OcrObservation(observed.text, observed.confidence, uncertain=True, boxes=observed.boxes)
        return _read_subtitle_boxes(lines, preserve_rows=self.dense)


def _read_subtitle_boxes(lines, *, preserve_rows=False):
    if not lines:
        return OcrObservation('', 0.)
    # Group fragments by baseline height, not absolute y buckets. Comparing
    # against a fixed row anchor avoids chaining separate rows together.
    rows = []
    for line in sorted(lines, key=lambda b: ((b[0]+b[1])/2, b[2], b[0], b[3])):
        top, bottom = line[:2]
        best, distance = None, float('inf')
        for row in rows:
            a, z = row[0][:2]
            height = min(z-a, bottom-top)
            delta = abs((top+bottom-a-z)/2)
            if height > 0 and delta <= height*.45 and min(z,bottom)-max(a,top) >= height*.55 and delta < distance:
                best, distance = row, delta
        if best is None:
            rows.append([line])
        else:
            best.append(line)
    ordered_rows = [sorted(row, key=lambda b: (b[2], b[0], b[3])) for row in rows]
    ordered = [box for row in ordered_rows for box in row]
    separator = '\n' if preserve_rows else ' '
    boxes = tuple(
        (int(box[2]), int(box[0]), int(box[5]), int(box[1]))
        for box in ordered if len(box) >= 6
    )
    return OcrObservation(separator.join(' '.join(box[3] for box in row) for row in ordered_rows),
                          sum(box[4] for box in ordered) / len(ordered), boxes=boxes)


def _identity(text):
    # Only typography/whitespace changes merge. Never fuzzy-match names, numbers,
    # negation or pronouns just to make a lower latency/duplicate statistic.
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', text)).strip()


class SubtitleAccumulator:
    """Track separate occurrences of identical text across confirmed gaps.

    Sparse scanning confirms a blank with two samples. Dense scanning closes
    at the first confirmed blank and marks uncertain or isolated readings.
    """
    def __init__(self, *, language='', min_confidence=.5, empty_frames=2, max_segments=20000, dense=False):
        self.language, self.min_confidence = language, min_confidence
        self.empty_frames, self.max_segments = empty_frames, max_segments
        self.dense = dense
        self.uncertain_start = None
        self.review_ids = set()
        self.segments = []
        self.current = None
        self.blank_start = None
        self.blank_count = 0
        self.last_timestamp = -1

    def add(self, timestamp_ms: int, observation: OcrObservation):
        if timestamp_ms < self.last_timestamp or timestamp_ms < 0:
            raise VideoMediaError('invalid_pts', 'Mốc thời gian khung OCR không tăng đều.')
        self.last_timestamp = timestamp_ms
        if self.dense and observation.uncertain and not observation.text.strip():
            if self.current is not None:
                if self.uncertain_start is None:
                    self.uncertain_start = timestamp_ms
                self.current['review'] = True
            return
        text = ''
        if self.dense:
            text = ' '.join(observation.text.split())
        elif observation.confidence >= self.min_confidence:
            text = _identity(observation.text)
        if not text:
            if self.current is not None:
                self.blank_start = timestamp_ms if self.blank_start is None else self.blank_start
                self.blank_count += 1
                if self.blank_count >= self.empty_frames:
                    self._close(self.blank_start)
            return
        if self.current and self.current['key'] == text:
            self.blank_start, self.blank_count = None, 0
            self.uncertain_start = None
            self.current['review'] |= observation.uncertain or observation.confidence < self.min_confidence
            self.current['confidence_sum'] += observation.confidence
            self.current['count'] += 1
            return
        if self.current:
            self._close(self.blank_start if self.blank_start is not None else
                        self.uncertain_start if self.uncertain_start is not None else timestamp_ms)
        self.current = dict(key=text, text=observation.text.strip() if self.dense else text, start_ms=timestamp_ms,
                            confidence_sum=observation.confidence, count=1,
                            review=observation.uncertain or observation.confidence < self.min_confidence)

    def _close(self, end_ms):
        if self.current is not None:
            if len(self.segments) >= self.max_segments:
                raise VideoMediaError('too_many_segments', 'Video có quá nhiều câu; hãy chia thành các dự án nhỏ hơn.')
            if end_ms > self.current['start_ms']:
                if self.dense and (self.current['count'] == 1 or self.current['review']):
                    self.review_ids.add(f'ocr-{len(self.segments)+1:06}')
                self.segments.append(VideoSegment(f'ocr-{len(self.segments)+1:06}',
                    self.current['start_ms'], end_ms, self.current['text'], self.language,
                    round(self.current['confidence_sum'] / self.current['count'], 5), 'OCR'))
        self.current, self.blank_start, self.blank_count = None, None, 0
        self.uncertain_start = None

    def finish(self, duration_ms):
        self._close(self.blank_start if self.blank_start is not None else
                    self.uncertain_start if self.uncertain_start is not None else duration_ms)
        return list(self.segments)


async def iter_video_frames(path, tools: Toolchain, *, metadata=None, roi=(.05, .65, .95, .98),
                            sample_ms=250, max_width=1280, wait_ready=None, cancel_event=None, start_ms=0, decode_metrics=None):
    path = _input(path)
    if (sample_ms != 0 and not 100 <= sample_ms <= 2000) or not 128 <= max_width <= 1920:
        raise VideoMediaError('invalid_sampling', 'Chu kỳ OCR cần 100–2.000 ms; độ rộng tối đa 128–1.920 px.')
    roi = validate_roi(roi)
    await _ready(wait_ready, cancel_event)
    metadata = metadata or await probe_video(path, tools, cancel_event=cancel_event, wait_ready=wait_ready)
    left, top, right, bottom = roi
    x, y = int(left * metadata.width), int(top * metadata.height)
    crop_w, crop_h = max(2, int((right-left)*metadata.width)), max(2, int((bottom-top)*metadata.height))
    width = min(max_width, crop_w)
    height = max(2, round(crop_h * width / crop_w))
    # select uses source frame presentation timestamps. Unlike fps=4 it does not
    # synthesize constant-rate frames or fabricate missing source timestamps.
    select = f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{sample_ms/1000:.6f})'," if sample_ms else ''
    # Parse integer PTS in microseconds. showinfo's rounded pts_time loses
    # precision near the end of long films.
    filters = (f'{select}crop={crop_w}:{crop_h}:{x}:{y},scale={width}:{height},'
               'settb=1/1000000,showinfo=checksum=0,format=rgb24')
    seek = ['-ss', f'{start_ms/1000:.3f}', '-copyts', '-start_at_zero'] if start_ms else []
    fail_on_decode_error = ['-xerror'] if not sample_ms else []
    command = [tools.ffmpeg, '-hide_banner', '-loglevel', 'info', '-nostdin', *fail_on_decode_error, '-threads', '1',
        '-protocol_whitelist', 'file,pipe', '-format_whitelist', INPUT_FORMATS, *seek, '-i', path,
        '-map', f'0:{metadata.video_stream_index}', '-an', '-sn', '-vf', filters, '-filter_threads', '1',
        '-fps_mode', 'passthrough', '-threads', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1']
    process = await asyncio.create_subprocess_exec(*map(str, command), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **_process_options())
    timestamps = asyncio.Queue(maxsize=8)
    async def read_timestamps():
        while line := await process.stderr.readline():
            if b'showinfo' in line:
                match = re.search(rb'\bpts:\s*(-?\d+)', line)
                if match:
                    await timestamps.put(max(0, round(int(match.group(1)) / 1000)))
        await timestamps.put(None)
    reader = asyncio.create_task(read_timestamps())
    try:
        frame_size = width * height * 3
        while True:
            await wait_process_ready(process, wait_ready, cancel_event)
            started = time.perf_counter()
            try:
                raw = await process.stdout.readexactly(frame_size)
            except asyncio.IncompleteReadError as error:
                if error.partial:
                    raise VideoMediaError('truncated_frame', 'FFmpeg trả khung hình OCR không hoàn chỉnh.') from None
                break
            timestamp = await timestamps.get()
            if timestamp is None:
                raise VideoMediaError('missing_pts', 'Không đọc được timestamp gốc của khung OCR.')
            if decode_metrics is not None:
                decode_metrics['decode_crop_wait_s'] += time.perf_counter() - started
            yield VideoFrame(timestamp, width, height, raw)
        await process.wait()
        if process.returncode:
            raise VideoMediaError('decode_failed', 'FFmpeg không giải mã được video để OCR.')
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        async def drain(pipe):
            while await pipe.read(65536):
                pass
        await asyncio.gather(stop_process(process), drain(process.stdout), drain(process.stderr))


def _obs_same(a: OcrObservation, b: OcrObservation) -> bool:
    at, bt = ' '.join(a.text.split()), ' '.join(b.text.split())
    if not at and not bt:
        return a.uncertain == b.uncertain
    return at == bt


def _glyphs_stable(anchor: VideoFrame, current: VideoFrame, boxes) -> bool:
    """Check whether high-contrast subtitle strokes inside detected boxes stayed intact.

    Operates per character-sized horizontal tile so a single-character change
    immediately triggers OCR while moving backgrounds behind static text stay skipped.
    """
    if not boxes or anchor.width != current.width or anchor.height != current.height:
        return False
    try:
        import numpy as np
    except ImportError:
        return False
    a_img = np.frombuffer(anchor.rgb, dtype=np.uint8).reshape(anchor.height, anchor.width, 3)
    c_img = np.frombuffer(current.rgb, dtype=np.uint8).reshape(current.height, current.width, 3)
    for x0, y0, x1, y1 in boxes:
        lx, rx = max(0, min(anchor.width, x0)), max(0, min(anchor.width, x1))
        ty, by = max(0, min(anchor.height, y0)), max(0, min(anchor.height, y1))
        w, h = rx - lx, by - ty
        if w < 4 or h < 4:
            return False
        # Fast integer luma approximation inside the small text box only.
        a_box = a_img[ty:by, lx:rx]
        c_box = c_img[ty:by, lx:rx]
        a_luma = (a_box[:, :, 0].astype(np.int16) * 77 + a_box[:, :, 1].astype(np.int16) * 150 + a_box[:, :, 2].astype(np.int16) * 29) >> 8
        c_luma = (c_box[:, :, 0].astype(np.int16) * 77 + c_box[:, :, 1].astype(np.int16) * 150 + c_box[:, :, 2].astype(np.int16) * 29) >> 8
        p08, p20, p80, p95 = np.percentile(a_luma, (8, 20, 80, 95))
        if p95 - p20 >= 50:
            thresh = max(p95 - 28, (p95 + p20) * .55)
            fg = a_luma >= thresh
        elif p80 - p08 >= 50:
            thresh = min(p08 + 28, (p80 + p08) * .45)
            fg = a_luma <= thresh
        else:
            return False
        if int(fg.sum()) < 12:
            return False
        tile_w = max(8, h)
        for sx in range(0, w, tile_w):
            ex = min(w, sx + tile_w)
            fg_t = fg[:, sx:ex]
            count = int(fg_t.sum())
            if count < 6:
                continue
            diff = np.abs(a_luma[:, sx:ex][fg_t] - c_luma[:, sx:ex][fg_t])
            if float(diff.mean()) > 26. and float((diff > 38).mean()) > .24:
                return False
    return True


async def ocr_video(path, tools: Toolchain, *, language='zh', recognizer=None,
                     roi=(.05, .65, .95, .98), sample_ms=250,
                     wait_ready=None, cancel_event=None, progress=None,
                     checkpoint=None, start_ms=0, verify_end=False, metrics=None, scan_state=None):
    """OCR one ROI incrementally; callbacks may persist finished cues as checkpoints.

    Identical ROI pixels reuse the last observation. In dense mode with a
    deterministic local recognizer, moving backgrounds use bounded coarse-to-fine
    stepping with glyph-mask stability checks and binary transition search so
    exact source PTS boundaries, 1-character changes, and short (~130 ms) cues
    are preserved while avoiding redundant RapidOCR calls.
    """
    await _ready(wait_ready, cancel_event)
    metadata = await probe_video(path, tools, cancel_event=cancel_event, wait_ready=wait_ready)
    recognizer = recognizer or await asyncio.to_thread(RapidOcrRecognizer, language, dense=sample_ms == 0)
    dense = sample_ms == 0
    accumulator = SubtitleAccumulator(language=language, dense=dense, empty_frames=1 if dense else 2)
    if metrics is not None:
        metrics.update(decode_crop_wait_s=0., ocr_s=0., checkpoint_s=0., ocr_calls=0, frames=0)
    def checkpoint_rows(segments):
        return [dict(segment.as_dict(), review_required=segment.id in accumulator.review_ids)
                if dense else segment.as_dict() for segment in segments]
    async def persist(segments, timestamp):
        started = time.perf_counter()
        await checkpoint(checkpoint_rows(segments), timestamp)
        if metrics is not None:
            metrics['checkpoint_s'] += time.perf_counter() - started
    # A deterministic local recognizer may reuse identical cropped pixels, including a
    # repeated blank frame. Keep only digests and readings for this one scan.
    cache_exact = getattr(recognizer, 'cache_exact_frames', False) is True
    readings = OrderedDict() if cache_exact else None
    completed = 0
    last_seen = None
    last_checkpoint_ms = start_ms

    async def commit_observation(ts_ms: int, obs: OcrObservation):
        nonlocal completed, last_checkpoint_ms
        accumulator.add(ts_ms, obs)
        safe_cursor = accumulator.current['start_ms'] if accumulator.current else ts_ms
        unsaved = len(accumulator.segments) - completed
        if scan_state is not None:
            scan_state['safe_cursor_ms'] = max(scan_state.get('safe_cursor_ms', start_ms), safe_cursor)
            scan_state['unsaved_rows'] = checkpoint_rows(accumulator.segments[completed:]) if unsaved else []
        if checkpoint is not None:
            if unsaved and (not dense or unsaved >= 8 or ts_ms - last_checkpoint_ms >= 2000):
                # Resume at the first frame of an open cue, even if the write
                # batches several earlier closures.
                await persist(accumulator.segments[completed:], safe_cursor)
                completed = len(accumulator.segments)
                last_checkpoint_ms = ts_ms
                if scan_state is not None:
                    scan_state['unsaved_rows'] = []
            elif dense and not unsaved and safe_cursor > last_checkpoint_ms and ts_ms - last_checkpoint_ms >= 2000:
                # Advance resume cursor periodically even during long silent/blank stretches.
                await persist([], safe_cursor)
                last_checkpoint_ms = ts_ms

    async def eval_frame(frame: VideoFrame) -> OcrObservation:
        fingerprint = hashlib.blake2b(frame.rgb, digest_size=16).digest()
        if readings is not None and fingerprint in readings:
            observation = readings[fingerprint]
            readings.move_to_end(fingerprint)
        else:
            # A crop made of one RGB value contains no visible glyph.
            # Counting triplets avoids allocating a full comparison image.
            if dense and frame.rgb.count(frame.rgb[:3]) * 3 == len(frame.rgb):
                observation = OcrObservation('', 0.)
            else:
                started = time.perf_counter()
                try:
                    observation = await asyncio.to_thread(recognizer, frame)
                except VideoMediaError:
                    raise
                except Exception as error:
                    raise VideoMediaError('ocr_frame_failed',
                        f'OCR không đọc được khung hình tại {frame.timestamp_ms} ms.') from error
                if metrics is not None:
                    metrics['ocr_s'] += time.perf_counter() - started
                    metrics['ocr_calls'] += 1
            if readings is not None:
                readings[fingerprint] = observation
                if len(readings) > 64:
                    readings.popitem(last=False)
        if not isinstance(observation, OcrObservation):
            raise VideoMediaError('invalid_ocr_result', 'Bộ OCR trả dữ liệu không hợp lệ.')
        return observation

    frames = iter_video_frames(path, tools, metadata=metadata, roi=roi,
            sample_ms=sample_ms, wait_ready=wait_ready, cancel_event=cancel_event, start_ms=start_ms, **({'decode_metrics': metrics} if metrics is not None else {}))

    if dense and cache_exact:
        anchor_frame = None
        anchor_obs = None
        buffer = []

        async def flush_span(probe_obs: OcrObservation):
            nonlocal anchor_frame, anchor_obs
            if not buffer:
                return
            if _obs_same(anchor_obs, probe_obs):
                for item in buffer[:-1]:
                    await commit_observation(item.timestamp_ms, anchor_obs)
                await commit_observation(buffer[-1].timestamp_ms, probe_obs)
            else:
                # Binary search for the exact first frame where the subtitle changed.
                lo, hi = 0, len(buffer) - 1
                obs_map = {hi: probe_obs}
                while lo < hi:
                    mid = (lo + hi) // 2
                    mid_obs = await eval_frame(buffer[mid])
                    obs_map[mid] = mid_obs
                    if _obs_same(anchor_obs, mid_obs):
                        lo = mid + 1
                    else:
                        hi = mid
                for item in buffer[:lo]:
                    await commit_observation(item.timestamp_ms, anchor_obs)
                first_new = obs_map[lo]
                await commit_observation(buffer[lo].timestamp_ms, first_new)
                if lo + 1 < len(buffer):
                    if _obs_same(first_new, probe_obs):
                        for item in buffer[lo + 1:-1]:
                            await commit_observation(item.timestamp_ms, first_new)
                        await commit_observation(buffer[-1].timestamp_ms, probe_obs)
                    else:
                        # A third transition occurred inside this short span; inspect each frame.
                        for idx in range(lo + 1, len(buffer)):
                            obs_i = obs_map[idx] if idx in obs_map else await eval_frame(buffer[idx])
                            await commit_observation(buffer[idx].timestamp_ms, obs_i)
            anchor_frame = buffer[-1]
            anchor_obs = probe_obs
            buffer.clear()

        async with aclosing(frames):
            async for frame in frames:
                if frame.timestamp_ms < start_ms:
                    continue
                await _ready(wait_ready, cancel_event)
                last_seen = frame.timestamp_ms
                if metrics is not None:
                    metrics['frames'] += 1
                if anchor_frame is None:
                    anchor_obs = await eval_frame(frame)
                    anchor_frame = frame
                    await commit_observation(frame.timestamp_ms, anchor_obs)
                elif not buffer and frame.rgb == anchor_frame.rgb:
                    # Pixel-identical ROI: zero-cost reuse.
                    anchor_frame = frame
                    await commit_observation(frame.timestamp_ms, anchor_obs)
                else:
                    buffer.append(frame)
                    elapsed = frame.timestamp_ms - anchor_frame.timestamp_ms
                    if len(buffer) >= 16:
                        should_probe = True
                    elif elapsed < 110:
                        should_probe = False
                    elif anchor_obs.text.strip() and anchor_obs.confidence >= .7 and anchor_obs.boxes:
                        should_probe = elapsed >= 500 or not _glyphs_stable(anchor_frame, frame, anchor_obs.boxes)
                    else:
                        should_probe = True
                    if should_probe:
                        probe_obs = await eval_frame(frame)
                        await flush_span(probe_obs)
                if progress is not None:
                    await progress(min(1. - 1e-12, frame.timestamp_ms / metadata.duration_ms))
        if buffer:
            probe_obs = await eval_frame(buffer[-1])
            await flush_span(probe_obs)
    else:
        last_hash, last_ocr, last_recognized_ms = None, OcrObservation('', 0.), -1000
        last_rgb = None
        async with aclosing(frames):
            async for frame in frames:
                if frame.timestamp_ms < start_ms:
                    continue
                await _ready(wait_ready, cancel_event)
                last_seen = frame.timestamp_ms
                if metrics is not None:
                    metrics['frames'] += 1
                fingerprint = last_hash if frame.rgb == last_rgb else hashlib.blake2b(frame.rgb, digest_size=16).digest()
                last_rgb = frame.rgb
                if fingerprint != last_hash or frame.timestamp_ms-last_recognized_ms >= 1000:
                    observation = await eval_frame(frame)
                    last_hash, last_ocr, last_recognized_ms = fingerprint, observation, frame.timestamp_ms
                else:
                    observation = last_ocr
                await commit_observation(frame.timestamp_ms, observation)
                if progress is not None:
                    await progress(min(1. - 1e-12, frame.timestamp_ms / metadata.duration_ms))
    if verify_end and start_ms < metadata.duration_ms and (
            last_seen is None or metadata.duration_ms-last_seen > 2000):
        # Do not extend an open cue to EOF or persist an unrecoverable EOF cursor.
        raise VideoMediaError('ocr_scan_incomplete', 'Chưa đọc đủ khung OCR để chốt câu cuối.')
    result = accumulator.finish(metadata.duration_ms)
    if checkpoint is not None and len(result) > completed:
        await persist(result[completed:], metadata.duration_ms)
    if progress is not None:
        await progress(1.)
    return result


def _preview_frame(frame, recognizer):
    import base64
    import cv2
    import numpy as np

    observation = recognizer(frame)
    image = np.frombuffer(frame.rgb, dtype=np.uint8).reshape(frame.height, frame.width, 3)
    ok, encoded = cv2.imencode('.jpg', cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
    if not ok:
        raise VideoMediaError('ocr_preview_image', 'Không tạo được ảnh thử OCR.')
    return frame.timestamp_ms, observation, base64.b64encode(encoded).decode('ascii')


async def preview_ocr(path, tools, metadata, roi, timestamp_ms, recognizer):
    frames = iter_video_frames(path, tools, metadata=metadata, roi=roi, sample_ms=0,
                               start_ms=timestamp_ms)
    try:
        async for frame in frames:
            if frame.timestamp_ms >= timestamp_ms:
                return await asyncio.to_thread(_preview_frame, frame, recognizer)
        raise VideoMediaError('ocr_preview_empty', 'Không tìm thấy khung hình tại mốc thử OCR.')
    finally:
        await frames.aclose()
