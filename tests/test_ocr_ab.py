import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from evaluate_ocr_ab import Cue, TRUTH, render_fixture, score


def test_score_counts_occurrences_and_only_overlapping_duplicates():
    reference = [Cue(0, 1000, '快走'), Cue(1200, 2200, '快走'), Cue(2600, 3000, '等等')]
    observed = [
        Cue(0, 200, '快走'),
        Cue(300, 1000, '快 走'),
        Cue(1200, 1950, '快走'),
        Cue(2200, 2300, '快走'),
        Cue(2600, 3000, '等'),
    ]

    result = score(reference, observed)
    assert result['sentence_recall'] == 2 / 3
    assert result['missed_cues'] == 1
    assert result['duplicate_cues'] == 1
    assert result['other_unmatched_cues'] == 2
    assert result['mistimed_cues'] == 1  # Exactly 250 ms is within tolerance.
    assert result['start_mae_ms'] == 150
    assert result['end_mae_ms'] == 125
    assert [pair['observed_index'] for pair in result['timing']] == [1, 2]
    assert result['timing'][1]['end_error_ms'] == -250


def test_a_long_prediction_cannot_recover_two_occurrences():
    reference = [Cue(100, 500, '等等'), Cue(700, 1200, '等等')]
    spanning = Cue(200, 1100, '等等')
    assert score(reference, [spanning])['matched_cues'] == 1
    assert score(reference, [spanning, Cue(110, 210, '等等')])['matched_cues'] == 2


def test_score_keeps_text_changes_and_reports_no_timing_for_misses():
    result = score([Cue(100, 500, '别走！')], [Cue(100, 500, '别走')])
    assert result['sentence_recall'] == 0
    assert result['other_unmatched_cues'] == 1
    assert result['start_mae_ms'] is None
    assert result['timing'] == []
    assert score([Cue(100, 500, '别走！')], [Cue(100, 500, '别走!')])['sentence_recall'] == 1


def test_fixture_is_reproducible_and_contains_only_video(tmp_path):
    ffmpeg = shutil.which('ffmpeg')
    ffprobe = shutil.which('ffprobe')
    if not ffmpeg or not ffprobe or not shutil.which('fc-list'):
        pytest.skip('fixture test needs FFmpeg, ffprobe and fontconfig')
    fonts = subprocess.check_output(['fc-list', '-f', '%{file}\n', ':lang=zh-cn'], text=True)
    if not fonts.strip():
        pytest.skip('fixture test needs a Simplified Chinese font')
    font = Path(sorted(set(fonts.splitlines()))[0])

    digests = []
    for name in ('first', 'second'):
        directory = tmp_path / name
        directory.mkdir()
        video = render_fixture(ffmpeg, directory, font)
        digests.append(hashlib.sha256(video.read_bytes()).hexdigest())
    assert digests[0] == digests[1]

    streams = subprocess.check_output([
        ffprobe, '-v', 'error', '-count_frames', '-show_entries',
        'stream=codec_type,nb_read_frames', '-of', 'csv=p=0', video,
    ], text=True)
    assert streams.strip() == 'video,200'
    assert score(TRUTH, TRUTH)['sentence_recall'] == 1


def test_keeps_completed_run_if_next_worker_fails(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    import evaluate_ocr_ab as ab

    font = tmp_path / 'font'
    font.write_bytes(b'font')
    checkpoint_dir = tmp_path / 'checkpoints'

    def render(_ffmpeg, directory, _font):
        video = directory / 'video.mkv'
        video.write_bytes(b'one fixture')
        return video

    def worker(args, *, env, **_kwargs):
        if env['GEMINI_OCR_TWO_THREADS'] == '1':
            raise subprocess.CalledProcessError(1, args)
        return json.dumps(dict(cues=[], wall_seconds=1, cpu_seconds=1))

    monkeypatch.setattr(ab, 'render_fixture', render)
    monkeypatch.setattr(ab.subprocess, 'check_output', worker)
    with pytest.raises(subprocess.CalledProcessError):
        ab.benchmark(SimpleNamespace(ffmpeg='ffmpeg'), font, 1, checkpoint_dir)
    [completed] = checkpoint_dir.iterdir()
    assert completed.name == 'pair-001-threads-1.json'
    result = json.loads(completed.read_text())
    assert result['video_sha256'] == hashlib.sha256(b'one fixture').hexdigest()
    assert result['metrics']['missed_cues'] == len(TRUTH)
    with pytest.raises(FileExistsError):
        ab.benchmark(SimpleNamespace(ffmpeg='ffmpeg'), font, 1, checkpoint_dir)
