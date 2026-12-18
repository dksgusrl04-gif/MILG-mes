import hashlib
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from mlng_ai.mct_comparison import disable, prepare, report
from mlng_ai.mct_shadow import PROCESS, RMS, advance, digest, register
from mlng_ai.mct_transfer import relative
from mlng_ai.pilot import PilotEngine, write_json

CTX = dict(machine_id="MC", part_number="part", program="v1")
INFO = dict(tool_family="mill", unit="s", force_unit="N", torque_unit="N*m")


def history():
    rows = []
    for i in range(80):
        t = i % 40 + 1
        name = "A" if i < 40 else "B"
        rows.append(
            dict(
                **CTX,
                **INFO,
                lot_id=name,
                tool_run_id=name,
                tool_step=t,
                contact_time=t,
                observed_at=f"2025-01-01T00:{i // 60:02}:{i % 60:02}Z",
                inspection_id=str(i),
                cycle_id=str(i),
                criterion="VB",
                wear_label=int(t > 25),
                **dict.fromkeys(RMS, t),
            )
        )
    return pd.DataFrame(rows)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    release = tmp_path / "release"
    write_json(release / "routes.json", {})
    write_json(
        release / "release.json", dict(id="test", processes={PROCESS: {}}, routes_sha256=digest("{}"))
    )
    write_json(
        tmp_path / "pilot-active.json",
        dict(
            release=str(release),
            sha256=hashlib.sha256((release / "release.json").read_bytes()).hexdigest(),
        ),
    )
    engine = PilotEngine(tmp_path)
    engine.router = SimpleNamespace(routes=lambda: {PROCESS: {"sha256": "sha"}})
    monkeypatch.setattr(
        engine,
        "predict",
        lambda *args: dict(
            process=PROCESS, model_sha256="sha", mode="test", rows=[dict(p=0.4, alert=True)]
        ),
    )
    return engine


def event(tool="C", step=1):
    return dict(
        process=PROCESS,
        cycle_id=tool + str(step),
        lot_id=tool,
        tool_step=step,
        tool_run_id=tool,
        context=CTX,
        observed_at=f"2025-01-0{2 if tool == 'C' else 3}T00:00:{step:02}Z",
        rows=[dict.fromkeys(RMS, step)],
        mct_comparison=dict(INFO, contact_time=step),
    )


def test_isolation(installed):
    e = installed
    model = prepare(e, history())
    key = register(e, model)
    p = event()
    r = e.submit(p)
    assert r["rows"] == [dict(p=0.4, alert=True)] and not r["mct_shadow"]["confirmed"]
    assert e.submit(p) == r
    assert e.submit(dict(event("F"), demo=True))["mct_shadow"]["status"] == "not_configured"
    assert (
        e.submit(dict(event("G"), context=dict(CTX, machine_id="other")))["mct_shadow"]["status"]
        == "not_configured"
    )
    assert e.submit(event("A"))["mct_shadow"]["status"] == "overlap"
    assert (
        e.submit(dict(event("C", 2), mct_comparison=dict(INFO, contact_time=1)))["mct_shadow"]["status"]
        == "time_order"
    )
    assert e.submit(event("C", 3))["mct_shadow"]["status"] == "new_tool_required"
    assert (
        e.submit(dict(event("D"), mct_comparison=dict(INFO, unit="min")))["mct_shadow"]["status"]
        == "unit_mismatch"
    )
    with e.db() as db:
        db.execute("UPDATE mct_comparisons SET body='bad'")
    assert e.submit(event("E"))["mct_shadow"]["status"] == "invalid_config"
    disable(e, key)
    assert e.submit(event("H"))["mct_shadow"]["status"] == "not_configured"
    assert "mct_shadow" not in e.submit(dict(event("I"), mct_comparison=None))


def test_streaming_matches_batch():
    rng = np.random.default_rng(10)
    v = rng.random((140, 4))
    x = relative(v, np.zeros(len(v)))
    fit = dict(coef=rng.random(9), intercept=-1)
    model = dict(model=fit, initial=10.0, earliest=10.0, limit=110.0, guard=2.0, delay=5.0)
    state = {}
    for i, s in enumerate(v, 1):
        state, r = advance(model, state, s, i)
        expected = max(i / 110 - 1, min(i / 10 - 1, np.r_[i / 10, x[i - 1]] @ fit["coef"] - 3))
        assert r["prior_score"] == pytest.approx(expected)
        assert (r["score"] > 0) == r["confirmed"]
        assert not r["scheduled"] or r["confirmed"]
        assert len(state["recent"]) <= 35


def test_incomplete_or_overlapping_history(installed):
    h = history()
    for broken in (
        h.iloc[1:],
        h.iloc[::-1],
        h.assign(inspection_id="X"),
        h.assign(lot_id="L"),
        h.assign(unit="source"),
        h.assign(force_x_rms=-1),
    ):
        with pytest.raises(ValueError):
            prepare(installed, broken)


def test_inspection_gate(installed):
    key = register(installed, prepare(installed, history()))
    data = []
    for tool in ["C", "D"]:
        for step in range(1, 41):
            p = event(tool, step)
            installed.submit(p)
            data.append(
                dict(
                    cycle_id=p["cycle_id"],
                    inspection_id=p["cycle_id"],
                    criterion="VB",
                    wear_label=int(step > 25),
                )
            )
    labels = pd.DataFrame(data)
    r = report(installed, key, labels)
    assert not r["applied"] and r["metrics"]["score"]["test"]["tp"] == 15
    assert "clock_score_test_loss" in r["hold"] and r["lost"] == {"C": 0, "D": 0}
    with pytest.raises(ValueError):
        report(installed, key, labels.iloc[:-1])
    with pytest.raises(ValueError):
        report(installed, key, labels.assign(criterion="other"))
    installed.submit(dict(event("E"), mct_comparison=dict(INFO, unit="min")))
    assert "incomplete_observations" in report(installed, key, labels)["hold"]
    assert register(installed, prepare(installed, history())) != key
    assert "test_support" in report(installed, key, labels.assign(wear_label=0))["hold"]
