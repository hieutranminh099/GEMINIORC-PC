import copy
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'gate_ocr_ab', Path(__file__).resolve().parents[1] / 'scripts/gate_ocr_ab.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def sample():
    cue = dict(start_ms=250, end_ms=500, text='好')
    metrics = dict(missed_cues=0, duplicate_cues=0, other_unmatched_cues=0,
                   mistimed_cues=0)
    return dict(video_sha256='a'*64, truth=[cue], runs=[
        dict(repeat=i, threads=t, cues=[copy.copy(cue)], metrics=dict(metrics),
             wall_seconds=10 if t == 1 else 8, cpu_seconds=10)
        for i in range(3) for t in (1, 2)
    ])


def test_passes_only_useful_speedup():
    assert gate.evaluate(sample())['passed']
    report = sample()
    for run in report['runs'][1::2]:
        run['wall_seconds'] = 9.8
    assert not gate.evaluate(report)['passed']


def test_rejects_changed_cues_even_if_counts_match():
    report = sample()
    report['runs'][1]['cues'][0]['end_ms'] += 1
    assert not gate.evaluate(report)['passed']


@pytest.mark.parametrize('metric', ['missed_cues', 'duplicate_cues', 'mistimed_cues',
                                     'other_unmatched_cues'])
def test_rejects_ground_truth_failures(metric):
    report = sample()
    report['runs'][1]['metrics'][metric] = 1
    assert not gate.evaluate(report)['passed']


def test_rejects_excess_cpu_and_incomplete_pairs():
    report = sample()
    for run in report['runs'][1::2]:
        run['cpu_seconds'] = 15
    assert not gate.evaluate(report)['passed']
    report['runs'].pop()
    with pytest.raises(ValueError):
        gate.evaluate(report)
