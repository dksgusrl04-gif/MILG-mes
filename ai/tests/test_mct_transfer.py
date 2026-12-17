"""Offline MCT transfer tests. No training data or active state is required."""

import numpy as np
import pandas as pd
import pytest
from mlng_ai.mct_transfer import (
    CHANNELS,
    calibrated_clock,
    conditions,
    cut,
    nasa_predict,
    nasa_replay,
    relative,
    rescue_margin,
    rotation_check,
    verify_stiehl,
    wear_regression,
)


def test_relative_anchors_separate_lives_without_future_access():
    x = np.arange(1.0, 101.0).reshape(-1, 1)
    life = np.array(["A", "B"] * 50)
    all_rows = relative(x, life)
    np.testing.assert_array_equal(all_rows[:40], 0)
    for n in (1, 12, 39, 41, 61, 79):
        np.testing.assert_array_equal(relative(x[:n], life[:n]), all_rows[:n])
    for k in ("A", "B"):
        idx = life == k
        np.testing.assert_array_equal(relative(x[idx], life[idx]), all_rows[idx])
    x[3] = np.nan
    with pytest.raises(ValueError):
        relative(x, life)


def test_cut_respects_tie_and_rejects_invalid_validation():
    y = np.array([0] * 20 + [1])
    scores = np.array(list(range(18)) + [20, 20, 100], float)
    assert cut(y, scores, 0.05) == 20
    assert cut(y, scores, 0) == 20
    with pytest.raises(ValueError):
        cut(y + 1, scores, 0.05)
    scores[-1] = np.nan
    with pytest.raises(ValueError):
        cut(y, scores, 0.05)


def test_never_suppresses_old_alarm_and_no_input_fallback():
    base = np.array([0.0, 0.5, 0.6, 1.0])
    score = np.array([0.9, 0.1, 0.1, 0.1])
    np.testing.assert_array_equal(rescue_margin(base, 0.5, score, 0.8) > 0, [True, False, True, True])
    np.testing.assert_array_equal(rescue_margin(base, 0.5, None, None) > 0, base > 0.5)
    with pytest.raises(ValueError):
        rescue_margin(base, 0.5, score * np.nan, 0.8)


def test_calibration_not_affected_by_test_labels():
    times = np.tile([1, 2, 3, 4, 5], 3)
    rise = times * 0.05
    labels = (times > 2).astype(int)
    tr = np.arange(15) < 5
    val = (np.arange(15) >= 5) & (np.arange(15) < 10)
    _, scores, p = calibrated_clock(times, rise, labels, tr, val)
    labels[~(tr | val)] = 1 - labels[~(tr | val)]
    _, scores2, q = calibrated_clock(times, rise, labels, tr, val)
    np.testing.assert_array_equal(scores, scores2)
    assert p == q
    with pytest.raises(ValueError):
        calibrated_clock(times, rise, labels, tr, tr)


def test_nasa_replay_no_labels_and_no_test_feedback():
    rng = np.random.default_rng(42)
    ids = np.repeat(np.arange(8), 8)
    times = np.tile(np.arange(8), 8)
    d = pd.DataFrame(
        {
            "life": ids,
            "material": 1 + ids % 2,
            "time": times,
            "depth": 0.75,
            "feed": 0.25,
            "label": (times >= 4).astype(int),
        }
    )
    for k in CHANNELS:
        d[k] = rng.normal(size=len(d))
        d[k + "_span"] = rng.normal(size=len(d))
    base = np.linspace(0.01, 0.99, len(d))
    tr = ids < 6
    val = ids == 6
    _, _, model, score = nasa_predict(d, tr, val, base, 0.85)
    d.loc[ids == 7, "label"] = 0
    _, _, m2, s2 = nasa_predict(d, tr, val, base, 0.85)
    assert model == m2
    np.testing.assert_allclose(score, s2)
    np.testing.assert_allclose(score, nasa_replay(d.drop(columns="label"), model, base, 0.85))
    for key, bad in (("time", -1), ("depth", np.inf), ("feed", 0), ("material", 3)):
        with pytest.raises(ValueError):
            conditions(d.assign(**{key: bad}))


def test_axial_regression_blind_to_holdout_labels_and_future():
    ids = np.repeat(np.arange(3), 80)
    t = np.tile(np.arange(80), 3)
    d = pd.DataFrame(
        {
            "tool_id": ids,
            "force_z_mean": 30.0 - t,
            "torque_spindle_rms": 1 + 0.01 * t,
            "wear_um": t * 2,
            "tool_ng": (t >= 60).astype(int),
        }
    )

    def score():
        return wear_regression(d, ids, ids == 0, ids == 1, 0.05)

    orig, threshold, m = score()
    d.loc[ids == 2, ["tool_ng", "wear_um"]] = 0
    d.loc[len(d) - 1, "force_z_mean"] = 100.0
    changed, t2, m2 = score()
    assert (threshold, m) == (t2, m2)
    np.testing.assert_array_equal(orig[:-1], changed[:-1])


def test_mismatched_stiehl_reference_rejected(tmp_path):
    rows = pd.DataFrame(
        {
            "file": ["a", "b"],
            "machine": 1,
            "tool": 1,
            "run": [1, 2],
            "contact_min": [1, 2],
            "wear_um": [0, 1],
            "tool_id": "M1T1",
        }
    )
    ref = tmp_path / "reference.csv"
    rows.to_csv(ref, index=False)
    verify_stiehl(rows, ref)
    rows.loc[0, "wear_um"] = 999
    with pytest.raises(ValueError):
        verify_stiehl(rows, ref)


def test_one_regressing_fold_blocks_candidate():
    before = {"recall": 0.5, "false_positive_rate": 0.0, "auc": 0.9}
    r = {"hold": []}
    rotation_check(
        r,
        [
            {"test": "A", "before": before, "after": before},
            {"test": "B", "before": before, "after": dict(before, recall=1.0, false_positive_rate=0.01)},
        ],
    )
    assert r["rotation_flags"] == ["B"]
    assert "rotation_regression" in r["hold"]
