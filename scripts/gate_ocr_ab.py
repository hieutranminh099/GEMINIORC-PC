"""Reject an OCR speed candidate that regresses an annotated A/B run.

Exit 0 only for a passing clip; this is not a Windows rollout approval.
"""
import argparse
import json
import math
import statistics
import sys
from pathlib import Path


def evaluate(report, min_speedup=.15, max_cpu_growth=.20):
    pairs = {}
    for run in report['runs']:
        number, threads = run['repeat'], run['threads']
        if threads not in (1, 2) or threads in pairs.setdefault(number, {}):
            raise ValueError('each repeat must contain one run per thread count')
        for metric in ('wall_seconds', 'cpu_seconds'):
            if not math.isfinite(run[metric]) or run[metric] <= 0:
                raise ValueError(f'invalid {metric}')
        pairs[number][threads] = run
    if len(pairs) < 3 or any(set(p) != {1, 2} for p in pairs.values()):
        raise ValueError('at least three complete A/B pairs are required')
    if not report.get('video_sha256') or not report.get('truth'):
        raise ValueError('missing video identity or annotated cues')

    speedups = []
    cpu_growth = []
    reasons = []
    for repeat, runs in sorted(pairs.items()):
        base, fast = runs[1], runs[2]
        speedups.append(1 - fast['wall_seconds'] / base['wall_seconds'])
        cpu_growth.append(fast['cpu_seconds'] / base['cpu_seconds'] - 1)
        if base['cues'] != fast['cues']:
            reasons.append(f'pair {repeat}: output text or timestamps differ')
        quality = fast['metrics']
        for key in ('missed_cues', 'duplicate_cues', 'other_unmatched_cues', 'mistimed_cues'):
            if quality[key] != 0:
                reasons.append(f'pair {repeat}: {key} = {quality[key]}')
    speed, cpu = statistics.median(speedups), statistics.median(cpu_growth)
    if speed < min_speedup:
        reasons.append('median paired speedup below threshold')
    if cpu > max_cpu_growth:
        reasons.append('median paired CPU growth exceeds threshold')
    return dict(passed=not reasons, pairs=len(pairs), median_speedup=speed,
                median_cpu_growth=cpu, reasons=reasons,
                scope='this annotated clip only; does not approve Windows defaults')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    try:
        result = evaluate(json.loads(args.report.read_text(encoding='utf-8')))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
