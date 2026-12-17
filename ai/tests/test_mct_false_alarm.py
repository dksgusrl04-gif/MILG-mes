import json
from pathlib import Path

import numpy as np
import pytest
from mlng_ai.mct_false_alarm import check_decisions, dispersion_guard, gap, sustained


def test_no_delay_of_scheduled_checks():
    assert sustained(np.arange(1, 7), [0, 1, 1, 0, 1, 1], 10, [0, 0, 1, 1, 1, 1]).tolist() == [
        False,
        False,
        True,
        True,
        True,
        True,
    ]


def test_reset_and_causality():
    t = np.array([1.0, 3.0, 6.0, 7.0, 8.0, 12.0, 17.0])
    alert = np.array([1, 1, 1, 0, 1, 1, 1])
    result = sustained(t, alert, 5, np.zeros(len(t)))
    assert result.tolist() == [False, False, True, False, False, False, True]
    for end in range(1, len(t)):
        assert np.array_equal(result[:end], sustained(t[:end], alert[:end], 5, np.zeros(end)))


def test_bad_clock():
    for clock in ([1, 1], [1, 0], [1, np.nan]):
        with pytest.raises(ValueError):
            sustained(np.array(clock), [1, 1], 5, [0, 0])
    with pytest.raises(ValueError):
        gap(np.array([1, 2]), np.array([0, 0]))


def test_calibration_insensitive_to_current_life():
    time = np.tile(np.arange(1, 101), 3)
    tool = np.repeat([1, 2, 3], 100)
    y = (time > np.choose(tool - 1, [70, 90, 75])).astype(int)
    assert dispersion_guard(time, y, tool == 1, tool == 2, 15)
    time[tool == 3] = 0
    y[tool == 3] = 1
    assert dispersion_guard(time, y, tool == 1, tool == 2, 15)
    assert not dispersion_guard(time, y, tool == 1, tool == 2, 25)


def test_does_not_offset_a_lost_detection_with_an_unrelated_gain():
    result = check_decisions(
        np.array([1, 1, 0]), np.array([True, False, True]), np.array([False, True, False])
    )
    assert result["lost_detections"] == 1


def test_public_preserves_all_hits_and_time_checks():
    d = json.loads((Path(__file__).resolve().parents[2] / "factory-lab/study.json").read_text())
    old = fp = hits = 0
    for m in d["machines"]:
        for r, c in zip(m["rows"], m["confirmed"], strict=True):
            assert r[4] <= c <= r[5]
            if r[3] >= d["limits"][1]:
                assert r[5] == c
                hits += c
            else:
                old += r[5]
                fp += c
    assert (hits, old, fp) == (292, 12, 8)
