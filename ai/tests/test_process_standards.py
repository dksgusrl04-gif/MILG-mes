"""공정 기준서 + 소모품 손상 원장 — 7개 공정 공통 기법 (현장 MES 에서 검증한 방식의 일반화)"""
import copy

import numpy as np
import pandas as pd
import pytest

from mlng_ai import consumable_ledger as cl
from mlng_ai import process_standards as ps
from mlng_ai import validate_process_standards as vps


def _mct(days=10, drift_tool=None, seed=0, spikes=0):
    rng = np.random.default_rng(seed)
    rows = []
    t0 = pd.Timestamp('2026-11-02 08:00')
    tools = [(1, 'EM10 엔드밀', 1000.0), (2, 'FC50 페이스커터', 2000.0), (3, 'M6 TAP', 600.0), (4, '4.2 D/R 드릴', 700.0)]
    for d in range(days):
        for tno, name, load in tools:
            k = 1 + 0.01 * d if tno == drift_tool else 1.0
            for i in range(300):
                rows.append({'Update_time': t0 + pd.Timedelta(days=d, seconds=tno * 1000 + i), 'ToolNo': tno, 'ToolName': name,
                             'RunState': '가동중·절삭', 'Cur_Max': load * k * (1 + .03 * rng.standard_normal()),
                             'Vib_X_mms': 2 + rng.random(), 'Vib_Y_mms': 1.0, 'Vib_Z_mms': 1.0, 'SpindleRPM': 3000, 'Feed': 500,
                             'ProgName': 'O100', 'FanucOk': 1, 'VibOk': 1, 'CurOk': 1})
    df = pd.DataFrame(rows)
    if spikes:
        df.loc[df.sample(spikes, random_state=1).index, 'Vib_X_mms'] = 40.0
    return df


# ───────────────────────── 기준서
def test_all_seven_standards_load_and_follow_the_same_contract():
    assert ps.names() == ['mct', 'injection', 'welding', 'screw', 'pressfit', 'press', 'heat']
    for n in ps.names():
        s = ps.load(n)
        assert sum(f['weight'] for f in s['factors']) == 100
        assert [x['at'] for x in s['levels']][-1] == 100 and s['order_at'] == 70
        assert s['claims']['life_is_conversion'] is True and s['claims']['causal_effects'] is False
        assert s['status'] == 'initial' and s['trends'] and s['scenarios']
        assert ps.fingerprint(s) == ps.fingerprint(ps.load(n))
        assert ps.summary(s)['consumable'] == s['consumable']['name']
    assert ps.load('용접')['id'] == 'std-welding' and ps.load('열처리')['unit']['parallel'] is True
    with pytest.raises(ValueError):
        ps.load('도장')


@pytest.mark.parametrize('change,msg', [
    (lambda s: s['factors'][0].update(weight=1), '가중치 합'),
    (lambda s: s['factors'][1].update(kind='magic'), 'kind'),
    (lambda s: s['claims'].update(life_is_conversion=False), '환산값'),
    (lambda s: s['life'].update(default=12345), 'life'),
    (lambda s: s['levels'].append({'at': 50, 'name': 'x'}), '오름차순'),
    (lambda s: s['factors'][1].update(threshold={'quantile': 1.5}), 'threshold'),
])
def test_validate_refuses_broken_or_overclaiming_standards(change, msg):
    s = copy.deepcopy(ps.load('mct'))
    change(s)
    with pytest.raises(ValueError, match=msg):
        ps.validate(s)


def test_resolve_alias_regex_combine_similar_and_user_override():
    std = ps.load('mct')
    df = pd.DataFrame({'Update_time': ['2026-01-01 00:00:00'], 'ToolNo': [1], 'Cur_Max': [1.0], 'Vib_X_mms': [1.0],
                       'Vib_Z_mms': [3.0], 'SpindleRPMs': [100], 'FanucOk': [1], 'CurOk': [1]})
    m = ps.resolve(df, std)
    assert m['load']['columns'] == ['Cur_Max'] and m['load']['method'] == 'alias'
    assert m['vibration']['columns'] == ['Vib_X_mms', 'Vib_Z_mms']                 # 정규식 + 합치기(max)
    assert m['quality_ok']['columns'] == ['FanucOk', 'CurOk']
    assert m['rpm']['method'] == 'similar' and m['rpm']['confirm'] is True         # 유사도는 «확인 필요»
    assert m['feed']['columns'] == []
    assert ps.resolve(df, std, {'load': 'Vib_Z_mms'})['load'] == {'columns': ['Vib_Z_mms'], 'method': 'user', 'confidence': 1.0}
    with pytest.raises(ValueError):
        ps.resolve(df, std, {'load': '없는칼럼'})


# ───────────────────────── 계산
def test_factor_formulas_match_hand_calculation():
    """부하 비율×시간(하한) · 임계 초과분 · 신선도 · 급변 · 게이트 — 손으로 계산한 값과 같아야 한다"""
    std = ps.load('mct')
    df = pd.DataFrame({
        'Update_time': pd.to_datetime(['2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-01 00:00:01',
                                       '2026-01-01 00:00:02', '2026-01-01 00:00:03', '2026-01-01 00:00:04']),
        'ToolNo': [1, 1, 1, 2, 2, 0], 'RunState': ['절삭'] * 5 + ['절삭'],
        'Cur_Max': [100.0, 300.0, 10.0, 200.0, 200.0, 999.0], 'Vib_X_mms': [1.0, 1.0, 20.0, 20.0, 1.0, 1.0],
        'VibAgeMs': [10, 10, 10, 900, 10, 10], 'Feed': [100, 100, 900, 100, 100, 100], 'SpindleRPM': [1000] * 6,
        'FanucOk': 1, 'VibOk': 1, 'CurOk': 1})
    ov = {'base': {'value': 100.0}, 'overload': {'value': 200.0}, 'shock': {'value': 10.0},
          'change': {'signals': {'feed': {'thr': 500, 'scale': 1000}, 'rpm': {'thr': 100, 'scale': 1000}}}}
    m = ps.resolve(df, std)
    P = ps.prepare(df, std, m)
    ref = cl.reference(P, std, np.ones(len(P), bool), True, ov)
    F = cl.factors(P, std, ref)
    assert list(P['dt']) == [0.5, 0.5, 1, 1, 1, 0]                      # 같은 초 2행 → 반씩
    assert list(P['gate']) == [1, 1, 1, 1, 1, 0]                        # 공구 0 은 안 센다
    assert F['base'].tolist() == pytest.approx([0.5, 1.5, 0.2, 2.0, 2.0, 0])      # 10/100 → 하한 0.2
    assert F['overload'].tolist() == pytest.approx([0, 0.25, 0, 0, 0, 0])         # (300-200)/200 × 0.5
    assert F['shock'].tolist() == pytest.approx([0, 0, 1.0, 0, 0, 0])             # 900ms 지난 값은 안 센다
    assert F['change'].tolist() == pytest.approx([0, 0, 0.8, 0, 0, 0])            # 같은 공구 이송 800 급변
    U = cl.units(F, P, std, ps.quality(P, std, m), np.ones(len(P), bool))
    assert U['uncollected'] == ['alarm'] and sum(U['effective_weights'].values()) == pytest.approx(100)
    assert U['effective_weights']['base'] == pytest.approx(100 * 60 / 95, abs=.01)  # 알람 미수집 → 재배분


def test_ledger_calibration_intensity_levels_order_and_replacement_reset():
    std = ps.load('mct')
    df = _mct(days=5)
    r = cl.run(df, std, ref_confirmed=True, life=7, weekly_hours=168, with_trends=False)
    S = r['segments']['all']
    rows = {c['consumable']: c for c in S['consumables']}
    hours = S['exposure']
    assert hours == pytest.approx(5 * 4 * 300 / 3600, rel=1e-3)
    assert sum(c['wear'] for c in S['consumables']) == pytest.approx(100 * hours / (7 * 24), rel=1e-3)  # 세트 = 기준 수명
    assert np.mean([c['intensity'] for c in S['consumables']]) == pytest.approx(1.0, rel=1e-3)
    assert rows['2']['intensity'] > 1.5 and rows['3']['mode'] == 'breakage' and rows['4']['mode'] == 'breakage'
    assert rows['1']['mode'] == 'wear' and rows['1']['group'] == 'EM'
    # 기준을 짧게 → 단계 · 발주 권고
    r2 = cl.run(df, std, life=1, weekly_hours=7, anchor='2', with_trends=False)
    top = r2['segments']['all']['consumables'][0]
    assert top['consumable'] == '2' and top['level'] == '교체' and top['order'] is True
    assert any(a['rule'] == 'wear100' and a['level'] == 'danger' for a in r2['alerts'])
    # 교체 이후만 센다 (보정 자는 그대로)
    rep = [{'consumable': '2', 'at': '2026-11-05 00:00', 'kind': 'replacement', 'note': '날 교체'}]
    r3 = cl.run(df, std, life=1, weekly_hours=7, anchor='2', replacements=rep, with_trends=False)
    t3 = next(c for c in r3['segments']['all']['consumables'] if c['consumable'] == '2')
    assert t3['counted_from']['at'].startswith('2026-11-05') and t3['wear'] == pytest.approx(top['wear'] * 2 / 5, rel=.05)
    assert t3['raw_full'] == pytest.approx(top['raw_full'])


def test_segment_split_on_model_change():
    df = _mct(days=4)
    df['part_model'] = np.where(df['Update_time'] < pd.Timestamp('2026-11-04'), 'A', 'B')
    df.loc[(df['part_model'] == 'B') & (df['ToolNo'] == 1), 'ToolNo'] = 9            # 모델이 바뀌면 공구 세트도 바뀐다
    r = cl.run(df, 'mct', with_trends=False)
    assert set(r['segments']) == {'A', 'B'}
    assert '9' not in {c['consumable'] for c in r['segments']['A']['consumables']}
    assert '1' not in {c['consumable'] for c in r['segments']['B']['consumables']}


def test_condition_normalized_trend_flags_only_the_drifting_tool():
    r = cl.run(_mct(days=10, drift_tool=2), 'mct', ref_confirmed=True)
    tr = r['trends'][0]
    by = {c['consumable']: c for c in tr['consumables']}
    assert tr['status'] == 'ok' and by['2']['flag'] and by['2']['pct'] == pytest.approx(7.0, abs=1.5)   # 1%/일 ≈ 7%/주
    assert not any(by[k]['flag'] for k in ('1', '3', '4'))
    assert any(a['kind'] == 'trend' and a['consumable'] == '2' and '원인 후보' in a['body'] for a in r['alerts'])


def test_instant_events_respect_alarm_budget_with_approval_only_proposal():
    df = _mct(days=6, spikes=60)
    r = cl.run(df, 'mct', ref_until='2026-11-04 23:59', ref_confirmed=True, with_trends=False)
    rr = r['reference_event_rates']['shock']
    assert rr['within_budget'] is False and rr['proposed_ratio'] > rr['instant_ratio']
    assert any('승인 후 반영' in n for n in r['notes'])
    assert any(a['kind'] == 'event' and a['level'] == 'danger' for a in r['alerts'])       # 파손형(탭·소경 드릴)
    s = copy.deepcopy(ps.load('mct'))
    next(f for f in s['factors'] if f['id'] == 'shock')['instant_ratio'] = rr['proposed_ratio']
    r2 = cl.run(df, s, ref_until='2026-11-04 23:59', ref_confirmed=True, with_trends=False)
    assert r2['reference_event_rates']['shock']['per_consumable_period'] <= .05 + 1e-9


def test_mutes_are_per_consumable_and_rule_expire_and_reraise_on_escalation():
    items = [{'consumable': '2', 'rule': 'wear70', 'level': 'warn'}, {'consumable': '2', 'rule': 'event:shock', 'level': 'danger'},
             {'consumable': '3', 'rule': 'wear70', 'level': 'warn'}]
    now = '2026-12-01 12:00'
    mutes = [{'consumable': '2', 'rule': 'wear70', 'level': 'warn', 'until': '2026-12-08 00:00'}]
    left = cl.apply_mutes(items, mutes, now)
    assert [(a['consumable'], a['rule']) for a in left] == [('2', 'event:shock'), ('3', 'wear70')]
    assert len(cl.apply_mutes(items, [dict(mutes[0], until='2026-11-30 00:00')], now)) == 3      # 기한 지남
    up = [{'consumable': '2', 'rule': 'wear70', 'level': 'danger'}]
    assert cl.apply_mutes(up, mutes, now) == up                                                  # 단계 상승 → 다시


def test_uncollected_signal_is_reported_not_counted_as_zero():
    df = _mct(days=3).drop(columns=['Vib_X_mms', 'Vib_Y_mms', 'Vib_Z_mms'])
    r = cl.run(df, 'mct', with_trends=False)
    assert r['quality']['vibration']['status'] == 'missing' and 'shock' in r['units']['uncollected']
    assert 'shock' not in r['units']['effective_weights']
    assert any(a['kind'] == 'quality' and a['title'].startswith('vibration') for a in r['alerts'])
    assert any('확인 필요' in n for n in r['notes'])                                             # 기준 구간 미확인


def test_label_free_comparison_metrics():
    df = _mct(days=6)
    std = ps.load('mct')
    m = ps.resolve(df, std)
    P = ps.prepare(df, std, m)
    q = ps.quality(P, std, m)
    mask = (P['order'] < len(P) * .4).to_numpy()
    s2 = copy.deepcopy(std)
    for f in s2['factors']:
        if f['kind'] == 'excess':
            f['scope'] = 'consumable'
    out = cl.compare(P, std, q, mask, {'global': std, 'consumable': s2}, proxy={'1': 10 * 3000, '2': 50 * 3000, '3': 6 * 3000, '4': 4.2 * 3000})
    for v in out.values():
        assert v['periods'] == 6 and v['cv_n'] == 4 and 0.9 <= v['rank_stability'] <= 1.0
        assert v['physical'] > 0.5                                         # 큰 지름 · 같은 회전수 → 더 닳는다


# ───────────────────────── 공정별 (공개 데이터 칼럼 이름)
def _cycles(n_cons, n, cols, seed=0, drift=None, start='2026-10-01'):
    rng = np.random.default_rng(seed)
    rows = []
    t0 = pd.Timestamp(start)
    for c in range(n_cons):
        for i in range(n):
            day = i * 10 // n
            r = {'_c': c, '_i': i, '_t': t0 + pd.Timedelta(days=day, minutes=c * 600 + i % (n // 10) * 3)}
            for k, (mu, sd) in cols.items():
                v = mu * (1 + sd * rng.standard_normal())
                if drift and c == 0 and k in drift:
                    v *= 1 + drift[k] * day
                r[k] = v
            rows.append(r)
    return pd.DataFrame(rows)


def test_injection_kamp_columns_mould_pm_and_check_ring_trend():
    d = _cycles(2, 600, {'Max_Injection_Pressure': (1500, .03), 'Cushion_Position': (650, .01), 'Plasticizing_Time': (6, .02),
                         'Cycle_Time': (60, .01), 'Mold_Temperature_1': (80, .01), 'Mold_Temperature_3': (75, .01)},
                drift={'Cushion_Position': -0.003})
    d['TimeStamp'] = d['_t']
    d['MOLD_CD'] = d['_c'].map({0: 'M-A', 1: 'M-B'})
    d['PART_NAME'] = 'CN7'
    r = cl.run(d, 'injection', ref_confirmed=True, life=20000)
    assert r['mapping']['mold_temp'] == ['Mold_Temperature_1', 'Mold_Temperature_3']
    S = r['segments']['all']
    assert S['exposure_unit'] == 'cycles' and S['exposure'] == 600 - 10 * 10              # 매일 재가동 직후 10샷 제외
    assert np.mean([c['wear'] for c in S['consumables']]) == pytest.approx(100 * S['exposure'] / 20000, rel=1e-6)
    cush = next(t for t in r['trends'] if t['signal'] == 'cushion')
    flagged = [c['consumable'] for c in cush['consumables'] if c['flag']]
    assert flagged == ['M-A']                                                # 쿠션량 감소 = 체크링 마모 원인 후보


def test_welding_screw_pressfit_press_heat_run_on_public_style_columns():
    w = _cycles(2, 1000, {'Current': (10, .02), 'Voltage': (1.2, .02), 'Force': (3.5, .02)}, drift={'Voltage': -0.004})
    w['Date'] = w['_t']
    w['gun_id'] = w['_c'].map({0: 'G1', 1: 'G2'})
    w['Welding Spot'] = w['_i'] % 4
    w['expulsion'] = 0
    rw = cl.run(w, 'welding', ref_confirmed=True)
    assert rw['segments']['all']['exposure'] == 1000 and 'expulsion' in rw['units']['uncalibrated']
    vt = next(t for t in rw['trends'] if t['signal'] == 'voltage')
    assert [c['consumable'] for c in vt['consumables'] if c['flag']] == ['G1']

    s = _cycles(2, 300, {'final_torque': (5, .02), 'final_angle': (720, .02), 'gradient': (0.01, .05)})
    s['time'] = s['_t']
    s['spindle'] = s['_c'].map({0: 'S1', 1: 'S2'})
    s['bit_name'] = s['_c'].map({0: 'PH2 비트', 1: 'M2 비트'})
    rs = cl.run(s, 'screw')
    modes = {c['consumable']: c['mode'] for c in rs['segments']['all']['consumables']}
    assert modes == {'S1': 'wear', 'S2': 'breakage'}

    p = _cycles(1, 300, {'Fmax': (8000, .02), 'side_force': (200, .05), 'final_position': (12, .001)})
    p['time'] = p['_t']
    p['station'] = 'ST1'
    assert cl.run(p, 'pressfit')['segments']['all']['consumables'][0]['consumable'] == 'ST1'

    n = 3000
    rng = np.random.default_rng(1)
    pr = pd.DataFrame({'TimeStamp': pd.date_range('2022-07-12', periods=n, freq='100ms'),
                       'AI0_Vibration': rng.normal(0, .07, n), 'AI1_Vibration': rng.normal(0, .1, n),
                       'AI2_Current': 200 * np.sin(np.arange(n) / 3)})
    ou = pr.iloc[:600].copy()
    ou['TimeStamp'] = pd.date_range('2022-07-17', periods=600, freq='100ms')
    ou[['AI0_Vibration', 'AI1_Vibration']] *= 5
    res = vps.press_check(pr, ou)
    assert res['damage_per_hour']['outlier_vs_holdout'] > 1.2
    assert res['instant']['holdout_false_alarm'] <= .1 and res['instant']['outlier_detection'] > .5

    t = pd.date_range('2022-01-03', periods=6 * 24 * 60, freq='min')
    raw = pd.DataFrame({'TAG_MIN': t, '배정번호': 1})
    for z, tc, oc in vps.HEAT_ZONES[:4]:
        raw[tc] = 860 + rng.normal(0, .5, len(t))
        raw[oc] = 60 * (1 + rng.normal(0, .01, len(t)))
    raw['소입1존 OP'] *= 1 + 0.004 * (np.arange(len(t)) / 1440)                       # 같은 온도에 출력 상승
    h = vps.heat_check(raw)
    assert {z['zone'] for z in h['zones']} == {'소입1', '소입2', '소입3', '소입4'}
    assert [z['zone'] for z in h['trend']['zones'] if z['flag']] == ['소입1']
    assert h['zones'][0]['hours'] == pytest.approx(6 * 24, rel=.01)                    # 동시 가동 존 — 존마다 시간을 따로 센다


def test_md_report_states_conversion_and_reference_status():
    r = cl.run(_mct(days=3), 'mct', with_trends=False)
    text = cl.md(r)
    assert '환산값' in text and '확인 필요' in text and '| 소모품 |' in text


def test_setpoint_change_is_not_counted_as_overheat_and_parallel_zones_get_their_own_deltas():
    """공개 데이터 점검에서 찾은 실패: 염욕 설정 온도 329→332℃ 변경을 «과열» 로 세어 존 손상의 99% 가 과열이 됐다.
    과열은 그날 운전 수준 대비로 본다 (baseline=period). 동시 가동 존의 급변은 존마다 따로 계산한다."""
    rng = np.random.default_rng(3)
    t = pd.date_range('2022-01-03', periods=8 * 24 * 60, freq='min')
    raw = pd.DataFrame({'TAG_MIN': t, '배정번호': 1})
    for z, tc, oc in vps.HEAT_ZONES[6:8]:
        raw[tc] = 329 + rng.normal(0, .2, len(t))
        raw[oc] = 65 * (1 + rng.normal(0, .01, len(t)))
    raw.loc[raw['TAG_MIN'] >= '2022-01-07', '솔트조 온도 1 Zone'] += 3.0          # 설정 온도 변경
    h = vps.heat_check(raw)
    by = {z['zone']: z for z in h['zones']}
    assert abs(by['솔트1']['factor_share']['overheat'] - by['솔트2']['factor_share']['overheat']) < 5   # 바꾼 존 ≈ 안 바꾼 존
    assert by['솔트1']['factor_share']['cycling'] > 0                           # 존 내부 급변이 0 으로 사라지지 않는다
    assert abs(by['솔트1']['intensity'] - by['솔트2']['intensity']) < .3
