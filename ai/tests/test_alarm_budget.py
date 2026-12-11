"""오경보 예산 — 보장 범위 · 감시 · 재보정 제안 (실패 기록: 검증 구간 임계값이 다른 조건에서 오경보 9~24%)"""
import json

import numpy as np
import pytest

from mlng_ai.alarm_budget import AlarmBudget, calibrate, guarantee, min_normals


def test_guarantee_is_exact_rank_bound_and_refuses_too_few_normals():
    s = np.arange(1, 100, dtype=float)                       # 99 normals
    g = guarantee(s, 95.0)
    assert g['exceed'] == 4 and g['false_alarm_bound'] == pytest.approx(5 / 100)
    c = calibrate(s, .05)
    assert c['false_alarm_bound'] <= .05 and c['threshold'] == 95.0
    assert min_normals(.05) == 19
    with pytest.raises(ValueError, match='19'):
        calibrate(s[:18], .05)
    with pytest.raises(ValueError):
        guarantee([1.0, np.nan], 0.5)


def test_bound_holds_on_fresh_normals_from_same_condition():
    rng = np.random.default_rng(0)
    rates = []
    for _ in range(400):
        c = calibrate(rng.normal(size=60), .1)
        rates.append((rng.normal(size=2000) > c['threshold']).mean())
    assert np.mean(rates) <= .1 + .005                        # 평균 오경보율이 보장 범위 안


def test_monitor_rarely_fires_without_change_and_fires_fast_with_change():
    rng = np.random.default_rng(1)
    false = 0
    for _ in range(500):
        g = AlarmBudget(0.0, .05)
        for a in rng.random(600) < .05:
            g.observe(1.0 if a else -1.0)
        false += g.status() == 'EXCEEDED'
    assert false / 500 < .03
    delays = []
    for _ in range(200):
        g = AlarmBudget(0.0, .05)
        for i, a in enumerate(rng.random(600) < .25, 1):
            if g.observe(1.0 if a else -1.0) == 'EXCEEDED':
                delays.append(i)
                break
    assert len(delays) == 200 and np.median(delays) <= 60          # 실제 중앙값 약 47건 (예산 5% → 실제 25%)


def test_proposal_needs_enough_recent_normals_and_approval_and_roundtrips():
    g = AlarmBudget(0.0, .05)
    for v in np.linspace(.5, 2, 40):
        g.observe(float(v))                                   # 조건이 바뀌어 정상이 모두 임계값 위
    assert g.status() == 'EXCEEDED' and g.summary()['exceeded_after_normals'] >= 20
    p = g.proposal()
    assert p['requires_approval'] and p['threshold'] > 0 and p['false_alarm_bound'] <= .05 and p['previous_threshold'] == 0.0
    h = AlarmBudget.from_dict(json.loads(json.dumps(g.to_dict())))
    assert h.summary() == g.summary()
    assert AlarmBudget(0.0, .05).proposal() is None
    with pytest.raises(ValueError):
        AlarmBudget(0.0, 1.5)
