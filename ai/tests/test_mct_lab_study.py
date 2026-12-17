import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from mlng_ai.mct_lab_study import external_trial, hybrid, normal_limits


def test_no_test_truth_in_recipe_limits():
    d = pd.DataFrame(
        {
            "life": ["A", "A", "B", "B"],
            "time": [1, 3, 2, 100],
            "label": [0, 1, 0, 0],
            "material": 1,
            "feed": 0.25,
            "depth": 0.75,
        }
    )
    known = d.life == "A"
    assert normal_limits(d, known) == {(1, 0.75, 0.25): 2}
    d.loc[~known, "label"] = 1
    assert normal_limits(d, known) == {(1, 0.75, 0.25): 2}


def test_hybrid_preserves_clock_and_has_no_access_to_test_labels():
    time = np.tile(np.arange(1, 61), 3)
    tool = np.repeat([1, 2, 3], 60)
    y = (time >= np.choose(tool - 1, [45, 50, 42])).astype(int)
    x = np.column_stack([np.log(time), time**2])
    score, params, _ = hybrid(x, time, y, tool == 1, tool == 2)
    y[tool == 3] = 0
    second, p2, _ = hybrid(x, time, y, tool == 1, tool == 2)
    np.testing.assert_array_equal(score, second)
    assert params == p2
    assert (score[time > 49] > 0).all()
    assert (score[time <= 44] <= 0).all()
    with pytest.raises(ValueError):
        hybrid(x, time, y, tool == 1, tool == 1)


def test_workpiece_leak_rejected():
    d = pd.DataFrame({"TollIndex": [2, 7, 102], "SampleIndex": [20, 21, 20]})
    with pytest.raises(ValueError, match="Group overlap"):
        external_trial(d)


def test_public_results_are_summary_only_and_match():
    data = json.loads((Path(__file__).resolve().parents[2] / "factory-lab/study.json").read_text())
    assert set(data) == {"version", "gains", "nasa", "machines", "limits"}
    assert len(data["nasa"]) == 145 and len(data["machines"]) == 3
    rows = [r for r in data["nasa"] if r["stage"] == "test"]
    assert len(rows) == 29
    assert all(len(r["wave"]) == 48 and len(r["decisions"]) == 3 for r in rows)
    assert [
        sum(r["vb"] >= data["limits"][0] and not r["decisions"][1][j] for r in rows) for j in (0, 1)
    ] == [9, 1]
    records = [r for m in data["machines"] for r in m["rows"]]
    assert all(r[4] <= r[5] for r in records)
    assert [sum(r[3] < data["limits"][1] and r[j] for r in records) for j in (4, 5)] == [8, 12]
    assert [sum(r[3] >= data["limits"][1] and not r[j] for r in records) for j in (4, 5)] == [14, 0]
