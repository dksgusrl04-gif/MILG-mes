"""엔진 두 방식(학습형 · 기준서형) + 혼합 비교 — 같은 창 · 같은 임계 규칙 · 같은 지표"""
import numpy as np
import pandas as pd
import pytest

from mlng_ai import compare_tracks as ct


def test_auc_and_windows_basics():
    assert ct.auc([0, 1, 2], [3, 4]) == 1.0
    assert ct.auc([3, 4], [0, 1]) == 0.0
    assert ct.auc([1, 1], [1, 1]) == 0.5
    assert ct.auc([], [1]) is None
    df = pd.DataFrame({'g': ['a'] * 5 + ['b'] * 4})
    w = ct.windows(df, 2, 'g')
    assert [x if isinstance(x, str) else None for x in w] == ['a#0', 'a#0', 'a#1', 'a#1', None, 'b#0', 'b#0', 'b#1', 'b#1']   # 묶음을 넘지 않고 꼬리는 버린다


def _press(n_ref=4000, n_norm=2000, n_abn=600, seed=0):
    rng = np.random.default_rng(seed)
    parts = []
    for part, n, k, day in (('n_ref', n_ref, 1.0, 12), ('n_eval', n_norm, 1.0, 13), ('outlier', n_abn, 5.0, 17)):
        t = pd.date_range(f'2022-07-{day}', periods=n, freq='100ms')
        parts.append(pd.DataFrame({'TimeStamp': t, 'AI0_Vibration': rng.normal(0, .07 * k, n),
                                   'AI1_Vibration': rng.normal(0, .1 * k, n), 'AI2_Current': 200 * np.sin(np.arange(n) / 3),
                                   '_part': part}))
    df = pd.concat(parts, ignore_index=True)
    df['die_id'] = 'D1'
    role = df['_part'].map({'n_ref': 'ref', 'n_eval': 'normal', 'outlier': 'abnormal'})
    return df, role


def test_all_three_tracks_share_windows_threshold_rule_and_metrics():
    df, role = _press()
    r = ct.compare(df, channels=['AI0_Vibration', 'AI1_Vibration', 'AI2_Current'], standard='press', columns={},
                   role_row=role, size=20, group='_part')
    assert r['windows'] == {'ref': 200, 'normal': 100, 'abnormal': 30}
    for k in ('A', 'B', 'C'):
        t = r['tracks'][k]
        assert t['n_ref'] == 200 and t['n_normal'] == 100 and t['n_abnormal'] == 30 and t['promise'] == .05
        assert t['auc'] > .95 and t['detection'] > .8 and t['false_alarm'] <= .15
    assert 'shock' in r['b_info']['effective_weights']
    assert 'change' in r['b_info']['uncollected']                    # SPM 없음 → 미수집으로 표시


def test_no_signal_difference_gives_chance_level_for_every_track():
    df, role = _press(seed=3)
    rng = np.random.default_rng(9)
    m = df['_part'] == 'outlier'
    df.loc[m, ['AI0_Vibration', 'AI1_Vibration']] = rng.normal(0, [.07, .1], (m.sum(), 2))
    r = ct.compare(df, channels=['AI0_Vibration', 'AI1_Vibration', 'AI2_Current'], standard='press', columns={},
                   role_row=role, size=20, group='_part')
    for k in ('A', 'B', 'C'):
        assert 0.25 < r['tracks'][k]['auc'] < 0.75                      # 차이가 없으면 어느 방식도 «잘 맞힌다» 고 나오면 안 된다


def test_cnc_style_benchmark_reports_unit_level_auc(tmp_path):
    rng = np.random.default_rng(1)
    meta = []
    sub = tmp_path / 'CNC Virtual Data set _v2'
    sub.mkdir()
    for i in range(1, 13):
        worn = i % 2 == 0
        meta.append({'No': i, 'material': 'aluminum', 'feedrate': 6, 'clamp_pressure': 4,
                     'tool_condition': 'worn' if worn else 'unworn', 'machining_finalized': 'yes', 'passed_visual_inspection': 'yes'})
        n = 400
        k = 1.25 if worn else 1.0
        e = pd.DataFrame({'S_OutputCurrent': 300 * k * (1 + .05 * rng.standard_normal(n)),
                          'S_OutputPower': .1 * k * (1 + .05 * rng.standard_normal(n)),
                          'X_OutputCurrent': 320 + rng.standard_normal(n), 'Y_OutputCurrent': 320 + rng.standard_normal(n),
                          'Z_OutputCurrent': rng.standard_normal(n), 'S_ActualVelocity': 53 + rng.standard_normal(n),
                          'Machining_Process': ['Prep'] * 20 + ['Layer 1 Up'] * (n - 20)})
        e.to_csv(sub / f'experiment_{i:02d}.csv', index=False)
    pd.DataFrame(meta).to_csv(tmp_path / 'train.csv', index=False)
    r = ct.bench_cnc(tmp_path)
    assert r['tracks']['A']['n_units'] == {'normal': 3, 'abnormal': 6}
    for k in ('A', 'B', 'C'):
        assert r['tracks'][k]['unit_auc'] == pytest.approx(1.0)
    assert r['b_info']['mapping']['load'] == ['S_OutputCurrent']
    md = ct.to_md([r])
    assert '| A 학습형' in md and '| B 기준서형' in md and '실험 단위 AUC' in md
    assert r['data_check'] == {'experiments': 12, 'used': 12, 'same_signal_dropped': [], 'label_conflict_dropped': []}
    assert r['load_shift'] == pytest.approx(.25, abs=.03)


def test_cnc_duplicate_signals_are_removed(tmp_path):
    """같은 신호 · 같은 라벨이면 하나만, 같은 신호인데 라벨이 엇갈리면 모두 뺀다"""
    import shutil
    rng = np.random.default_rng(7)
    meta = []
    sub = tmp_path / 'CNC Virtual Data set _v2'
    sub.mkdir()
    for i in range(1, 15):
        worn = i % 2 == 0
        meta.append({'No': i, 'material': 'aluminum', 'feedrate': 6, 'clamp_pressure': 4,
                     'tool_condition': 'worn' if worn else 'unworn', 'machining_finalized': 'yes', 'passed_visual_inspection': 'yes'})
        n = 300
        k = 1.25 if worn else 1.0
        e = pd.DataFrame({'S_OutputCurrent': 300 * k * (1 + .05 * rng.standard_normal(n)),
                          'S_OutputPower': .1 * k * (1 + .05 * rng.standard_normal(n)),
                          'X_OutputCurrent': 320 + rng.standard_normal(n), 'Y_OutputCurrent': 320 + rng.standard_normal(n),
                          'Z_OutputCurrent': rng.standard_normal(n), 'S_ActualVelocity': 53 + rng.standard_normal(n),
                          'Machining_Process': ['Layer 1 Up'] * n})
        e.to_csv(sub / f'experiment_{i:02d}.csv', index=False)
    shutil.copy(sub / 'experiment_02.csv', sub / 'experiment_04.csv')   # 마모 = 마모 (같은 라벨 복제)
    shutil.copy(sub / 'experiment_05.csv', sub / 'experiment_06.csv')   # 새 공구 = 마모 (라벨 엇갈림)
    pd.DataFrame(meta).to_csv(tmp_path / 'train.csv', index=False)
    r = ct.bench_cnc(tmp_path)
    assert r['data_check'] == {'experiments': 14, 'used': 11, 'same_signal_dropped': [4], 'label_conflict_dropped': [5, 6]}
    assert '12개 중' not in r['name'] and '14개 중 11개' in r['name']
