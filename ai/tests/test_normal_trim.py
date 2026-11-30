import numpy as np
import pandas as pd
import pytest

from mlng_ai.normal import NormalBaseline


def _data(seed=0, n=400, bad=40):
    rng = np.random.default_rng(seed)
    X = rng.normal(0, 1, (n + bad, 4))
    X[n:] += 4.0                              # 기준 기간에 섞인 불량
    df = pd.DataFrame(X, columns=list('abcd'))
    df['g'] = np.where(np.arange(n + bad) % 2 == 0, 'p1', 'p2')
    return df


def test_trim_default_off_matches_previous_behaviour():
    df = _data()
    a = NormalBaseline(q=0.99, min_rows=10).fit(df, list('abcd'), 'g').score(df)['score']
    b = NormalBaseline(q=0.99, min_rows=10, trim=0.0).fit(df, list('abcd'), 'g').score(df)['score']
    assert np.allclose(a, b)


def test_trim_removes_contamination_from_baseline():
    ref = _data()
    rng = np.random.default_rng(1)
    test = pd.DataFrame(np.vstack([rng.normal(0, 1, (200, 4)), rng.normal(2.0, 1, (200, 4))]), columns=list('abcd'))
    test['g'] = 'p1'
    y = np.r_[np.zeros(200), np.ones(200)]
    plain = NormalBaseline(q=0.99, min_rows=10).fit(ref, list('abcd'), 'g')
    trimmed = NormalBaseline(q=0.99, min_rows=10, trim=0.1).fit(ref, list('abcd'), 'g')
    # 다듬은 기준의 임계값이 불량에 덜 끌려가 → 같은 이상 데이터에서 알림이 더 많다
    alert_plain = plain.score(test)['alert'].to_numpy()[y == 1].mean()
    alert_trim = trimmed.score(test)['alert'].to_numpy()[y == 1].mean()
    assert alert_trim > alert_plain
    assert trimmed.to_dict()['trim'] == 0.1


def test_trim_validates_range():
    with pytest.raises(ValueError):
        NormalBaseline(trim=0.6)
