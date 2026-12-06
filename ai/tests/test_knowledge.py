"""현장 공정 지식(knowledge.py) — 해석 · 데이터 대조 · 승인 · 시나리오 반영, 그리고 «지식 0개 = 이전과 같음»"""
import os
import sqlite3
import sys
from contextlib import contextmanager

import numpy as np
import pandas as pd
import pytest

from mlng_ai import knowledge as K
from mlng_ai.local_inputs import fit_engine

ENG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'milg_engine')
sys.path.insert(0, ENG)
pytest.importorskip('yaml')
import engine  # noqa: E402
import schema  # noqa: E402
from milg_core import MilgEngineClassifier  # noqa: E402


def _shop(n=600, seed=0):
    rng = np.random.default_rng(seed)
    t = pd.date_range('2026-11-02 06:00', periods=n, freq='37min')
    m = rng.choice(['1호기', '2호기', '3호기'], n)
    pm = (t.hour >= 12) & (t.hour < 18)
    cur = rng.normal(10, 1, n) + np.where((m == '3호기') & pm, 2.5, 0)       # 3호기 오후 = 원래 높음 (정상)
    trq = rng.normal(50, 5, n)
    y = rng.random(n) < 1 / (1 + np.exp(-((trq - 50) / 5 * 1.8 - 3)))       # 토크가 오르면 불량
    return pd.DataFrame({'StartTime': t.astype(str), 'Machine': m, 'Spindle_Current': cur, 'Torque': trq, 'Vibration': rng.normal(0, 1, n),
                         'result': np.where(y, 'NG', 'OK')})


@pytest.fixture
def store(tmp_path):
    path = tmp_path / 'k.sqlite3'

    @contextmanager
    def db():
        c = sqlite3.connect(path)
        try:
            with c:
                yield c
        finally:
            c.close()
    return K.Store(db)


def test_parse_normal_condition_with_machine_and_time():
    d = _shop()
    it = K.parse('3호기는 오후에 전류가 원래 높아요', list(d.columns), df=d)
    assert it['kind'] == 'normal_condition' and it['signal'] == 'Spindle_Current' and it['direction'] == 'up'
    assert it['when'] == {'column': 'Machine', 'in': ['3호기']}
    assert it['when_time'] == {'column': 'StartTime', 'hour_between': [12, 18]}
    assert not it['questions'] and not it['missing']


def test_parse_risk_signal_missing_and_ambiguous():
    d = _shop()
    r = K.parse('토크가 오르면 공구가 깨질 위험이 커요', list(d.columns), df=d)
    assert (r['kind'], r['signal'], r['direction']) == ('risk_signal', 'Torque', 'up')
    miss = K.parse('냉각수 유량이 낮으면 위험해요', list(d.columns), df=d)
    assert miss['signal'] is None and miss['missing'] and K.check(miss, d)['verdict'] == 'missing_data'
    amb = K.parse('전류가 오르면 위험', ['Spindle_Current', 'Servo_Current'])
    assert amb['signal'] is None and amb['signal_options'] == ['Spindle_Current', 'Servo_Current'] and amb['questions']
    assert K.parse('이 경고는 칩 걸림 때문이었음', list(d.columns))['kind'] == 'cause'
    with pytest.raises(ValueError):
        K.parse('', [])


def test_check_supports_contradicts_and_refuses():
    d = _shop()
    ok = K.check(K.parse('3호기는 오후에 전류가 원래 높아요', list(d.columns), df=d), d, 'result', 'NG')
    assert ok['verdict'] == 'supported' and ok['shift_sd'] > 1
    wrong = K.check(K.parse('3호기는 오후에 전류가 원래 낮아요', list(d.columns), df=d), d, 'result', 'NG')
    assert wrong['verdict'] == 'contradicted'
    none = K.check(K.parse('1호기는 진동이 원래 높아요', list(d.columns), df=d), d)
    assert none['verdict'] in ('no_effect', 'contradicted')
    risk = K.check(K.parse('토크가 오르면 위험', list(d.columns), df=d), d, 'result', 'NG')
    assert risk['verdict'] == 'supported' and risk['auc'] > .7
    assert K.check(K.parse('토크가 오르면 위험', list(d.columns), df=d), d)['verdict'] == 'needs_label'
    bad = d.copy(); hot = (bad.Machine == '3호기'); bad.loc[hot, 'result'] = np.where(np.random.default_rng(1).random(hot.sum()) < .5, 'NG', 'OK')
    worse = K.check(K.parse('3호기는 전류가 원래 높아요', list(bad.columns), df=bad), bad.assign(Spindle_Current=bad.Spindle_Current + hot * 3), 'result', 'NG')
    assert worse['verdict'] == 'contradicted' and '불량률' in worse['message']


def test_store_only_approves_supported_and_exports_yaml(store):
    d = _shop()
    good = K.parse('토크가 오르면 위험', list(d.columns), df=d)
    rec = store.add(good, '품질 담당', 'wizard', evidence=K.check(good, d, 'result', 'NG'))
    weak = K.parse('진동이 오르면 위험', list(d.columns), df=d)
    rec2 = store.add(weak, '작업자', 'widget', evidence=K.check(weak, d, 'result', 'NG'))
    with pytest.raises(ValueError, match='맞음'):
        store.decide(rec2['id'], 'approve', '품질 책임자')
    assert K.to_yaml(store.list()).startswith('#')                         # 승인 전에는 내보낼 것이 없다
    store.decide(rec['id'], 'approve', '품질 책임자')
    store.decide(rec2['id'], 'reject', '품질 책임자', '데이터와 다름')
    with pytest.raises(ValueError):
        store.decide(rec['id'], 'reject', '품질 책임자')
    with pytest.raises(ValueError):
        store.update(rec['id'], {'direction': 'down'})
    block = K.to_scenario(store.list())
    assert len(block) == 1 and block[0]['signal'] == 'Torque' and block[0]['approved_by'] == '품질 책임자'
    import yaml
    cfg = {'scenario': 'X', 'process': 'p', 'title': 't', 'unit': {'type': 'table', 'path': 'x.csv'}, 'task': 'binary',
           'label': {'source': 'column', 'column': 'result', 'positive': ['NG']}, **yaml.safe_load(K.to_yaml(store.list()))}
    assert not schema.validate_config(cfg).errors


def test_no_knowledge_changes_nothing():
    d = _shop()
    cfg = {'task': 'binary'}
    c2, d2, notes = K.apply_scenario(cfg, d)
    assert c2 is cfg and d2 is d and notes == []
    X, y = d[['Spindle_Current', 'Torque', 'Vibration']], (d.result == 'NG').astype(int)
    a = MilgEngineClassifier().fit(X, y).predict_proba(X)
    b = MilgEngineClassifier(priors={}).fit(X, y).predict_proba(X)
    c = MilgEngineClassifier(priors={'없는칼럼': (0.3, 0.15)}).fit(X, y).predict_proba(X)
    assert np.array_equal(a, b) and np.array_equal(a, c)
    Z = np.random.default_rng(0).normal(size=(200, 3)); yy = (Z[:, 0] > 1).astype(float)
    m1, m2 = fit_engine('k', Z, yy, ['a', 'b', 'c']), fit_engine('k', Z, yy, ['a', 'b', 'c'], priors=None)
    assert np.array_equal(m1.m, m2.m)


def test_prior_moves_the_engine_toward_the_stated_direction():
    d = _shop(n=60, seed=3)                                  # 데이터가 적을 때 사전 정보가 의미 있다
    X, y = d[['Spindle_Current', 'Torque', 'Vibration']], (d.result == 'NG').astype(int)
    base = MilgEngineClassifier(two_sided=False).fit(X, y)
    know = MilgEngineClassifier(two_sided=False, priors={'Torque': (0.3, 0.15)}).fit(X, y)
    beta = lambda m: {e['slot']: e['beta'] for e in m.model_.process_effects('scenario')['effects']}['L:Torque']
    assert beta(know) > beta(base)
    from mlng_ai.model import CumulativeModel
    M = CumulativeModel(['a']); M.set_prior('a', .3, .1)
    assert M.m[0] == .3 and abs(M.S[0, 0] - .01) < 1e-12
    M.add_process('p', .1); M.update([('p', np.ones((5, 1)), np.zeros(5), np.ones(5))])
    with pytest.raises(ValueError):
        M.set_prior('a', 0)


def test_local_llm_only_on_this_pc():
    with pytest.raises(ValueError, match='localhost'):
        K.local_llm('https://api.example.com')
    assert callable(K.local_llm('http://127.0.0.1:11434'))
    it = K._merge_llm(K.parse('이거 좀 이상해요', ['Torque']), {'kind': 'risk_signal', 'signal': 'Torque', 'direction': 'up', 'when': {'column': 'rm -rf', 'in': ['x']}}, ['Torque'])
    assert (it['kind'], it['signal'], it['direction'], it['when']) == ('risk_signal', 'Torque', 'up', {})


def _anomaly(tmp_path, knowledge=''):
    rng = np.random.default_rng(5)
    n = 900
    d = pd.DataFrame({'u': np.arange(n), 't': np.arange(n), 'tool': rng.choice(['T1', 'T2'], n), 'Machine': rng.choice(['1호기', '2호기', '3호기'], n)})
    for c in ['i1', 'i2', 'v1']:
        d[c] = rng.normal(0, 1, n) + np.where(d.Machine == '3호기', 2.5, 0)        # 3호기는 원래 높음
    bad = np.zeros(n, bool); bad[rng.choice(np.arange(600, n), 20, replace=False)] = True
    d.loc[bad, ['i1', 'i2', 'v1']] += 2.0
    d['label'] = np.where(bad, 'NG', 'OK')
    d.to_csv(tmp_path / 'u.csv', index=False)
    (tmp_path / 'a.yaml').write_text(f'''
scenario: A-K
process: 시험
title: 공정 지식 반영 시험
data_root: .
unit: {{type: table, path: u.csv, id: u}}
task: anomaly
features: {{exclude: [u, t, tool, label, Machine]}}
split: {{method: time, column: t, test_size: 0.33}}
anomaly:
  context: [tool]
  label_eval: {{column: label, positive: [NG]}}
output: {{carry_columns: [tool]}}
{knowledge}''', encoding='utf-8')
    r = engine.run(str(tmp_path / 'a.yaml'), str(tmp_path / 'out'), 1e9)
    p = pd.read_csv(tmp_path / 'out' / 'A-K' / 'predictions.csv')
    return r, p


def test_scenario_normal_condition_reduces_false_alarms(tmp_path):
    k = '''knowledge:
  - {id: k3, kind: normal_condition, text: 3호기는 전류가 원래 높아요, signal: i1, direction: up, when: {column: Machine, in: [3호기]}, approved_by: 품질 책임자}
'''
    (tmp_path / 'a').mkdir(); (tmp_path / 'b').mkdir()
    _, p0 = _anomaly(tmp_path / 'a', '')
    _, p1 = _anomaly(tmp_path / 'b', k)
    lab = pd.read_csv(tmp_path / 'a' / 'u.csv').set_index('u').label
    fa = lambda p: ((p.decision != 'OK') & (lab.loc[p.unit_id].to_numpy() == 'OK')).mean()
    assert 'knw_k3' not in p0.columns
    assert fa(p1) < fa(p0)                                       # 3호기를 따로 비교하니 오경보가 준다


def test_scenario_risk_signal_prior_reaches_milg(tmp_path, monkeypatch):
    d = _shop(); d['shot'] = np.arange(len(d)); d['day'] = np.repeat([f'd{i}' for i in range(6)], 100)
    d.drop(columns=['StartTime', 'Machine']).to_csv(tmp_path / 's.csv', index=False)
    seen = {}
    real = engine.candidates
    def spy(task, names, priors=None):
        seen['p'] = priors
        return real(task, names, priors)
    monkeypatch.setattr(engine, 'candidates', spy)
    (tmp_path / 's.yaml').write_text('''
scenario: T-K
process: 시험
title: 위험 신호 반영
data_root: .
unit: {type: table, path: s.csv, id: shot}
task: binary
label: {source: column, column: result, positive: [NG]}
features: {exclude: [shot, day]}
split: {method: group, group: day, test_groups: [d5]}
model: {candidates: [milg]}
knowledge:
  - {id: k9, kind: risk_signal, signal: Torque, direction: up, text: 토크가 오르면 위험}
''', encoding='utf-8')
    r = engine.run(str(tmp_path / 's.yaml'), str(tmp_path / 'out'), 1e9)
    assert seen['p'] == {'Torque': (K.PRIOR_MEAN, K.PRIOR_SD)} and r['best_model'] == 'milg'
