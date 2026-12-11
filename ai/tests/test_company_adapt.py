import json

import numpy as np
import pytest

from mlng_ai.company_adapt import CompanyEngine, between_company_tau, strip
from mlng_ai.model import CumulativeModel


def _company(rng, n, shift, k=6):
    Z = rng.normal(0, 1, (n, k))
    eta = -2.0 + 1.2 * Z[:, 0] + 0.8 * Z[:, 1] + shift * Z[:, 2]
    y = (rng.random(n) < 1 - np.exp(-np.exp(eta))).astype(float)
    return Z, y


def _base(rng, k=6):
    M = CumulativeModel([f's{i}' for i in range(k)], tau_beta=0.3, tau_delta=1.0)
    batches = []
    for c, shift in enumerate((0.0, 0.3, -0.3)):
        Z, y = _company(rng, 800, shift, k)
        M.add_process(f'src{c}', y.mean())
        batches.append((f'src{c}', Z, y, np.ones(len(y))))
    M.update(batches, lam=1.0, weight_cap=1e9, iters=50)
    return M


def _auc(y, s):
    o = np.argsort(s); r = np.empty(len(s)); r[o] = np.arange(1, len(s) + 1)
    p = y.sum(); return (r[y == 1].sum() - p * (p + 1) / 2) / (p * (len(y) - p))


def test_strip_removes_other_companies_but_keeps_shared_effects():
    rng = np.random.default_rng(0); base = _base(rng)
    s = strip(base)
    assert s.procs == [] and np.allclose(s.m, base.m[:base.K])


def test_between_company_tau_is_small_when_companies_agree():
    rng = np.random.default_rng(1); tau = between_company_tau(_base(rng))
    assert tau.shape == (6,) and np.all(tau <= 1.0) and np.median(tau) < 0.5


def test_small_test_file_does_not_destroy_base_knowledge():
    rng = np.random.default_rng(2); base = _base(rng)
    Zt, yt = _company(rng, 4000, 0.2)
    Zs, ys = _company(rng, 15, 0.2)
    eng = CompanyEngine.build(base, Zs, ys)
    naive = strip(base); naive.add_process('x', (ys.sum() + .5) / 16)
    naive.update([('x', Zs, ys, np.ones(15))], lam=1.0, weight_cap=1e9, iters=50)
    a_eng = _auc(yt, eng.score(Zt)); a_naive = _auc(yt, np.log(naive.predict('x', Zt, np.ones(len(Zt)))[0]))
    assert a_eng >= a_naive - 0.01 and a_eng > 0.75


def test_handover_roundtrip_and_continued_learning():
    rng = np.random.default_rng(3); base = _base(rng)
    Zs, ys = _company(rng, 50, 0.4)
    eng = CompanyEngine.build(base, Zs, ys)
    back = CompanyEngine.from_dict(json.loads(json.dumps(eng.to_dict())))
    Zt, _ = _company(rng, 200, 0.4)
    assert np.allclose(eng.score(Zt), back.score(Zt))
    Zn, yn = _company(rng, 300, 0.4)
    back.learn(Zn, yn)
    assert back.rows == 350 and back.weight() > eng.weight()


def test_online_score_is_independent_of_batch_and_order():
    rng = np.random.default_rng(8)
    Z, y = _company(rng, 50, .2)
    eng = CompanyEngine.build(_base(rng), Z, y)
    batch = eng.predict_online(Z)
    singles = np.concatenate([eng.predict_online(row[None, :])['risk_score'] for row in Z])
    assert np.allclose(batch['risk_score'], singles)
    assert np.allclose(batch['risk_score'], eng.predict_online(Z[::-1])['risk_score'][::-1])
    assert np.ptp(singles) > .01 and not batch['calibrated_probability']
    assert len(eng.predict_online(Z[:0])['risk_score']) == 0
    with pytest.raises(ValueError, match='predict_online'):
        eng.score(Z[:1])
    back = CompanyEngine.from_dict(json.loads(json.dumps(eng.to_dict())))
    assert np.allclose(batch['risk_score'], back.predict_online(Z)['risk_score'])


def test_equal_rows_have_equal_rank_and_bad_update_cannot_mutate():
    rng = np.random.default_rng(9)
    Z, y = _company(rng, 50, .2)
    eng = CompanyEngine.build(_base(rng), Z, y)
    assert np.all(eng.score(np.repeat(Z[:1], 4, axis=0)) == .5)
    before = json.dumps(eng.to_dict())
    for bad_z, bad_y in [(Z * np.nan, y), (Z, y * np.nan), (Z, y[:-1]), (Z, -np.ones(len(y)))]:
        with pytest.raises(ValueError):
            eng.learn(bad_z, bad_y)
        assert json.dumps(eng.to_dict()) == before
