"""Benchmark the production burned-in subtitle OCR pipeline on synthetic video."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows-server'))

from app.video_media import discover_tools
from app.video_ocr import ocr_video


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


# All boundaries are source-frame aligned (25 fps). Include a cue spanning
# a cut, adjacent cues at a cut, gaps, and a legitimate repeated sentence.
TRUTH = (
    Cue(480, 1440, '快走'),
    Cue(1720, 2960, '等等'),
    Cue(3200, 4000, '别动'),
    Cue(4000, 4480, '看那边'),
    Cue(5000, 6000, '快走'),
    Cue(6360, 7000, '我来了'),
    Cue(7480, 8000, '回家吧'),
)
DURATION = 8
CUTS = (2.4, 4.0, 6.8)
SAMPLE_MS = 250


def render_fixture(ffmpeg, directory, font):
    """Burn cues into pixels using their half-open ground truth intervals."""
    shutil.copyfile(font, directory / 'fixture-font.ttf')
    filters = [
        'hue=h=40*t',
        f"negate=enable='gte(t,{CUTS[0]})*lt(t,{CUTS[1]})+gte(t,{CUTS[2]})'",
    ]
    for cue in TRUTH:
        filters.append(
            f"drawtext=fontfile=fixture-font.ttf:text={cue.text}:fontsize=42:"
            "fontcolor=white:borderw=3:bordercolor=black:x=(w-tw)/2:y=h*0.79:"
            f"enable='gte(t,{cue.start_ms / 1000})*lt(t,{cue.end_ms / 1000})'"
        )
    video = directory / 'synthetic.mkv'
    subprocess.run([
        ffmpeg, '-v', 'error', '-nostdin', '-y', '-f', 'lavfi',
        '-i', f'testsrc2=size=640x360:rate=25:duration={DURATION}',
        '-filter_threads', '1', '-vf', ','.join(filters),
        '-map_metadata', '-1', '-fflags', '+bitexact', '-flags:v', '+bitexact',
        '-threads', '1', '-c:v', 'ffv1', video.name,
    ], cwd=directory, check=True)
    return video


def normalize(text):
    return ''.join(unicodedata.normalize('NFKC', text).split())


def score(reference, observed, tolerance_ms=SAMPLE_MS):
    """Match exact normalized text and overlapping intervals one to one."""
    candidates = []
    for ref in reference:
        overlaps = []
        for index, cue in enumerate(observed):
            overlap = min(ref.end_ms, cue.end_ms) - max(ref.start_ms, cue.start_ms)
            if overlap > 0 and normalize(ref.text) == normalize(cue.text):
                error = abs(cue.start_ms - ref.start_ms) + abs(cue.end_ms - ref.end_ms)
                overlaps.append((-overlap, error, index))
        candidates.append([index for _, _, index in sorted(overlaps)])

    owners = {}

    def assign(ref_index, seen):
        for obs_index in candidates[ref_index]:
            if obs_index in seen:
                continue
            seen.add(obs_index)
            if obs_index not in owners or assign(owners[obs_index], seen):
                owners[obs_index] = ref_index
                return True
        return False

    for ref_index in range(len(reference)):
        assign(ref_index, set())

    matched_refs = set(owners.values())
    duplicates = {
        index for ref_index in matched_refs for index in candidates[ref_index]
        if index not in owners
    }
    timing = []
    for obs_index, ref_index in sorted(owners.items(), key=lambda pair: pair[1]):
        ref, cue = reference[ref_index], observed[obs_index]
        timing.append(dict(reference_index=ref_index, observed_index=obs_index,
                           start_error_ms=cue.start_ms - ref.start_ms,
                           end_error_ms=cue.end_ms - ref.end_ms))
    start_errors = [abs(pair['start_error_ms']) for pair in timing]
    end_errors = [abs(pair['end_error_ms']) for pair in timing]
    matched = len(owners)
    return dict(
        reference_cues=len(reference), observed_cues=len(observed),
        matched_cues=matched, sentence_recall=matched / len(reference) if reference else None,
        duplicate_cues=len(duplicates),
        missed_cues=len(reference) - matched,
        other_unmatched_cues=len(observed) - matched - len(duplicates),
        timing_tolerance_ms=tolerance_ms,
        mistimed_cues=sum(max(start, end) > tolerance_ms
                          for start, end in zip(start_errors, end_errors)),
        start_mae_ms=statistics.mean(start_errors) if start_errors else None,
        end_mae_ms=statistics.mean(end_errors) if end_errors else None,
        timing=timing,
    )


def cpu_seconds():
    import resource

    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def measure(video, tools):
    cpu_start = cpu_seconds()
    wall_start = time.perf_counter()
    cues = asyncio.run(ocr_video(video, tools, language='zh', sample_ms=SAMPLE_MS))
    wall = time.perf_counter() - wall_start
    cpu = cpu_seconds() - cpu_start
    return dict(wall_seconds=wall, cpu_seconds=cpu, cpu_percent=100 * cpu / wall,
                cues=[asdict(Cue(c.start_ms, c.end_ms, c.text)) for c in cues])


def write_report(path, value):
    """Atomically publish a JSON file; a killed worker cannot truncate a checkpoint."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def benchmark(tools, font, repeats, checkpoint_dir=None):
    script = Path(__file__).resolve()
    if checkpoint_dir is not None:
        checkpoint_dir.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='ocr-ab-') as temporary:
        video = render_fixture(tools.ffmpeg, Path(temporary), font)
        video_sha256 = hashlib.sha256(video.read_bytes()).hexdigest()
        runs = []
        for repeat in range(1, repeats + 1):
            for threads in ((1, 2) if repeat % 2 else (2, 1)):
                env = dict(os.environ, GEMINI_OCR_TWO_THREADS=str(threads - 1))
                result = json.loads(subprocess.check_output(
                    [sys.executable, script, '--worker', video], env=env, text=True,
                    encoding='utf-8',
                ))
                observed = [Cue(**cue) for cue in result['cues']]
                run = dict(repeat=repeat, threads=threads,
                           metrics=score(TRUTH, observed), **result)
                if checkpoint_dir is not None:
                    write_report(checkpoint_dir / f'pair-{repeat:03d}-threads-{threads}.json',
                                 dict(video_sha256=video_sha256, **run))
                runs.append(run)

    summary = {}
    for threads in (1, 2):
        group = [run for run in runs if run['threads'] == threads]
        medians = {key: statistics.median(run[key] for run in group)
                   for key in ('wall_seconds', 'cpu_seconds', 'cpu_percent')}
        quality = ('sentence_recall', 'duplicate_cues', 'mistimed_cues',
                   'start_mae_ms', 'end_mae_ms')
        summary[threads] = dict(
            medians, **{key: [run['metrics'][key] for run in group] for key in quality}
        )

    return dict(
        video_sha256=video_sha256, font_sha256=hashlib.sha256(font.read_bytes()).hexdigest(),
        python=sys.version.split()[0], platform=platform.platform(),
        available_cpus=len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count(),
        packages={name: version(name) for name in
                  ('rapidocr-onnxruntime', 'onnxruntime', 'opencv-python', 'numpy')},
        ffmpeg=subprocess.check_output([tools.ffmpeg, '-version'], text=True).splitlines()[0],
        sample_ms=SAMPLE_MS, cuts_seconds=CUTS, truth=[asdict(cue) for cue in TRUTH],
        runs=runs, summary=summary,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--font', type=Path, help='Chinese font file, e.g. Noto Sans CJK')
    parser.add_argument('--repeats', type=int, default=4, help='paired runs (default: 4)')
    parser.add_argument('--output', type=Path, help='also write the JSON report to this path')
    parser.add_argument('--checkpoint-dir', type=Path, help='new directory for individual run reports')
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != 'posix':
        parser.error('CPU accounting requires a POSIX host')
    tools = discover_tools()
    if tools is None:
        parser.error('ffmpeg and ffprobe must be on PATH')
    if args.worker:
        result = measure(args.worker, tools)
    else:
        if args.font is None or not args.font.is_file():
            parser.error('--font must point to an existing Chinese font file')
        if args.repeats < 1:
            parser.error('--repeats must be positive')
        if args.checkpoint_dir is not None and args.checkpoint_dir.exists():
            parser.error('--checkpoint-dir must not already exist')
        result = benchmark(tools, args.font.resolve(), args.repeats, args.checkpoint_dir)
    report = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        write_report(args.output, result)
    sys.stdout.buffer.write((report + '\n').encode('utf-8'))


if __name__ == '__main__':
    main()
