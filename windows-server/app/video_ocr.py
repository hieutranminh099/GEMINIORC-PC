"""Incremental burned-in subtitle OCR with bounded frame memory and real PTS.

The recognizer is replaceable for deterministic tests. Optional RapidOCR runs
locally on CPU; no video frame is sent to Gemini or another service.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass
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
                lines.append((top, bottom, left, source_text, float(confidence)))
        if not lines:
            return OcrObservation('', 0., uncertain=True)
        if self.dense:
            # Keep a weak standalone reading, but do not concatenate weak
            # background detections onto clearly recognized subtitle rows.
            confident = [line for line in lines if line[4] >= .5]
            if confident and len(confident) != len(lines):
                observed = _read_subtitle_boxes(confident, preserve_rows=True)
                return OcrObservation(observed.text, observed.confidence, uncertain=True)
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
    return OcrObservation(separator.join(' '.join(box[3] for box in row) for row in ordered_rows),
                          sum(box[4] for box in ordered) / len(ordered))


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


async def ocr_video(path, tools: Toolchain, *, language='zh', recognizer=None,
                     roi=(.05, .65, .95, .98), sample_ms=250,
                     wait_ready=None, cancel_event=None, progress=None,
                     checkpoint=None, start_ms=0, verify_end=False, metrics=None):
    """OCR one ROI incrementally; callbacks may persist finished cues as checkpoints.

    Identical ROI pixels reuse the last observation for up to one second. This
    does not assume similar-looking subtitles are the same, and changes anywhere
    inside the ROI trigger OCR at the next sample. Frames never accumulate in RAM.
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
    last_hash, last_ocr, last_recognized_ms = None, OcrObservation('', 0.), -1000
    # A deterministic local recognizer may reuse identical cropped pixels, including a
    # repeated blank frame. Keep only digests and readings for this one scan.
    readings = OrderedDict() if getattr(recognizer, 'cache_exact_frames', False) is True else None
    completed = 0
    last_seen = None
    last_rgb = None
    last_checkpoint_ms = start_ms
    frames = iter_video_frames(path, tools, metadata=metadata, roi=roi,
            sample_ms=sample_ms, wait_ready=wait_ready, cancel_event=cancel_event, start_ms=start_ms, **({'decode_metrics': metrics} if metrics is not None else {}))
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
                last_hash, last_ocr, last_recognized_ms = fingerprint, observation, frame.timestamp_ms
            else:
                observation = last_ocr
            accumulator.add(frame.timestamp_ms, observation)
            unsaved = len(accumulator.segments) - completed
            if checkpoint is not None and unsaved and (
                    not dense or unsaved >= 8 or frame.timestamp_ms - last_checkpoint_ms >= 2000):
                # Resume at the first frame of an open cue, even if the write
                # batches several earlier closures.
                cursor = accumulator.current['start_ms'] if accumulator.current else frame.timestamp_ms
                await persist(accumulator.segments[completed:], cursor)
                completed = len(accumulator.segments)
                last_checkpoint_ms = frame.timestamp_ms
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
