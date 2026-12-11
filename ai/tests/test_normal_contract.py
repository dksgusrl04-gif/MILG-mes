"""Failure reproductions for the normal-reference public entry point."""
import numpy as np
import pandas as pd
import pytest
from mlng_ai.normal import NormalBaseline


def reference():
    return pd.DataFrame({'load': np.arange(30, dtype=float),
                         'current': np.arange(30, dtype=float) / 10, 'tool': 'A'})


@pytest.mark.parametrize('bad', [np.nan, np.inf, -np.inf, 'broken'])
def test_partial_sensor_failure_is_not_normal(bad):
    m = NormalBaseline(min_rows=5).fit(reference(), ['load', 'current'], 'tool')
    r = m.score(pd.DataFrame({'load': [bad], 'current': [1.5], 'tool': ['A']})).iloc[0]
    assert r.status == 'INVALID_INPUT' and not r.eligible and np.isnan(r.score)
    assert r.missing_features == 'load'


def test_missing_column_and_context_are_explicit():
    m = NormalBaseline(min_rows=5).fit(reference(), ['load', 'current'], 'tool')
    assert m.score(pd.DataFrame({'current': [1.5], 'tool': ['A']})).status.iloc[0] == 'INVALID_INPUT'
    assert m.score(reference().drop(columns='tool')).status.eq('CONTEXT_MISSING').all()


def test_refit_does_not_keep_old_tool_reference():
    m = NormalBaseline(min_rows=5).fit(reference(), ['load'], 'tool')
    m.fit(reference().assign(tool='B'), ['load'], 'tool')
    assert 'A' not in m.ref
    r = m.score(reference(), require_context=True)
    assert r.status.eq('NO_BASELINE').all() and r.score.isna().all()
    assert m.score(reference()).status.eq('REFERENCE_ONLY').all()


def test_invalid_reference_rows_excluded_and_audited():
    clean = reference()
    dirty = pd.concat([clean, clean.iloc[:1].assign(load=np.inf), clean.iloc[:1].assign(current=np.nan)])
    m = NormalBaseline(min_rows=5).fit(dirty, ['load', 'current'], 'tool')
    expected = NormalBaseline(min_rows=5).fit(clean, ['load', 'current'], 'tool')
    assert np.allclose(m.score(clean).score, expected.score(clean).score)
    assert m.to_dict()['fit_audit']['excluded_rows'] == 2


def test_failed_refit_cannot_leave_previous_model_active():
    m = NormalBaseline(min_rows=5).fit(reference(), ['load'], 'tool')
    with pytest.raises(ValueError, match='Insufficient'):
        m.fit(reference().assign(load=np.nan), ['load'], 'tool')
    assert m.ref == {}
    assert m.score(reference()).status.eq('NO_BASELINE').all()


def test_clean_scores_preserve_original_formula():
    d = reference()
    m = NormalBaseline(min_rows=5).fit(d, ['load', 'current'], 'tool')
    med, scale, _, _ = m.ref['A']
    expected = np.sqrt(np.square(np.clip((d[['load', 'current']].to_numpy() - med) / scale, -10, 10)).mean(1))
    assert np.allclose(m.score(d).score, expected)
    assert m.score(d).eligible.all()
