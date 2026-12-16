"""공정 기준서 공개 데이터 점검 — 정답이 있는 곳은 분리도, 없는 곳은 정답 없는 지표로 본다.

  python -m mlng_ai.validate_process_standards --press 소성가공폴더/data --heat 열처리예지보전/data/data.csv
  → reports/process-standards/report.md · report.json

  프레스(KAMP 소성가공 예지보전)  정상 20,000행 · 이상 600행 (10 Hz)
      정상 앞 70% 로 기준을 잡고 → 정상 뒤 30% 와 이상 구간의 «시간당 손상 누적» 비교
      2초 창(20행) 즉시 경보: 기준 창에서 예산(5%)을 맞춘 배수 → 정상 뒤 30% 오경보율 · 이상 창 검출률
  열처리(KAMP 열처리 예지보전)    존 8개(소입 4 · 건조 2 · 솔트 2)의 온도·히터 출력 — 정답 없음
      존별 손상 원장 · «같은 온도인데 출력이 오르는가» 추세 · 내부 일관성 · 순위 안정성
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import consumable_ledger as cl
from . import process_standards as ps

OUT = Path(__file__).resolve().parent.parent / 'reports' / 'process-standards'
HEAT_ZONES = [('소입1', '소입로 온도 1 Zone', '소입1존 OP'), ('소입2', '소입로 온도 2 Zone', '소입2존 OP'),
              ('소입3', '소입로 온도 3 Zone', '소입3존 OP'), ('소입4', '소입로 온도 4 Zone', '소입4존 OP'),
              ('건조1', '건조로 온도 1 Zone', '건조 1존 OP'), ('건조2', '건조로 온도 2 Zone', '건조 2존 OP'),
              ('솔트1', '솔트조 온도 1 Zone', '솔트 1존 OP'), ('솔트2', '솔트조 온도 2 Zone', '솔트 2존 OP')]


def _pipeline(df, std, ref_mask):
    df = df.reset_index(drop=True)
    m = ps.resolve(df, std)
    P = ps.prepare(df, std, m)
    q = ps.quality(P, std, m)
    mask = pd.Series(np.asarray(ref_mask, bool), index=df.index).loc[P.index].to_numpy()
    ref = cl.reference(P, std, mask, confirmed=True)
    F = cl.factors(P, std, ref)
    U = cl.units(F, P, std, q, mask)
    raw = sum(F[k] * U['units'].get(k, 0.0) for k in F.columns)
    return P, q, ref, F, U, raw, mask


def press_check(normal: pd.DataFrame, outlier: pd.DataFrame, window: int = 20) -> dict:
    std = ps.load('press')
    budget = std['alarm_budget']
    n = normal.copy()
    o = outlier.copy()
    n['_part'], o['_part'] = 'normal', 'outlier'
    df = pd.concat([n, o], ignore_index=True)
    df['die_id'] = 'D1'
    df = df.drop(columns=[c for c in ('Equipment_state',) if c in df])          # 정답 칼럼은 계산에 안 넣는다
    t = pd.to_datetime(df['TimeStamp'])
    cut = t[df['_part'] == 'normal'].quantile(0.7)
    ref_mask = (df['_part'] == 'normal') & (t <= cut)
    P, q, ref, F, U, raw, mask = _pipeline(df, std, ref_mask)
    part = df.loc[P.index, '_part']
    hold = (part == 'normal') & ~pd.Series(mask, index=P.index)
    out = part == 'outlier'

    def rate(sel):
        h = float(P.loc[sel, 'dt'].sum()) / 3600
        return float(raw[sel].sum()) / h if h > 0 else None, {k: float((F.loc[sel, k] * U['units'][k]).sum()) for k in F.columns}
    r_ref, f_ref = rate(pd.Series(mask, index=P.index))
    r_hold, f_hold = rate(hold)
    r_out, f_out = rate(out)
    # 2초 창 즉시 경보 — 충격(진동) 초과 배수의 창별 최대값
    f = next(x for x in std['factors'] if x['id'] == 'shock')
    x = cl._fvals(P, f)
    th = cl._lookup(P, ref['factors']['shock'])
    ratio = ((x - th) / th.abs()).clip(lower=-1)
    W = pd.DataFrame({'r': ratio, 'part': part, 'ref': mask})
    W['w'] = W.groupby('part').cumcount() // window
    win = W.groupby(['part', 'w']).agg(r=('r', 'max'), ref=('ref', 'all'), n=('r', 'size')).reset_index()
    win = win[win['n'] == window]
    rw = win.loc[win['ref'], 'r']
    need = float(np.quantile(rw, 1 - budget))
    use = max(need, f['instant_ratio'])
    hw = win[(win['part'] == 'normal') & ~win['ref']]
    ow = win[win['part'] == 'outlier']
    return {'rows': {'reference': int(mask.sum()), 'normal_holdout': int(hold.sum()), 'outlier': int(out.sum())},
            'effective_weights': U['effective_weights'], 'uncollected': U['uncollected'], 'uncalibrated': U['uncalibrated'],
            'damage_per_hour': {'reference': r_ref, 'normal_holdout': r_hold, 'outlier': r_out,
                                'outlier_vs_holdout': (r_out / r_hold) if r_hold else None},
            'factor_share_outlier': {k: round(100 * v / (sum(f_out.values()) or 1), 1) for k, v in f_out.items()},
            'factor_share_holdout': {k: round(100 * v / (sum(f_hold.values()) or 1), 1) for k, v in f_hold.items()},
            'instant': {'window_rows': window, 'standard_ratio': f['instant_ratio'], 'budget': budget,
                        'reference_windows': int(len(rw)), 'ratio_used': round(use, 3),
                        'holdout_false_alarm': float((hw['r'] >= use).mean()) if len(hw) else None, 'holdout_windows': int(len(hw)),
                        'outlier_detection': float((ow['r'] >= use).mean()) if len(ow) else None, 'outlier_windows': int(len(ow)),
                        'standard_ratio_holdout_false_alarm': float((hw['r'] >= f['instant_ratio']).mean()) if len(hw) else None},
            'quality': {k: v['status'] for k, v in q.items()}}


def melt_heat(df: pd.DataFrame, zones=HEAT_ZONES) -> pd.DataFrame:
    parts = []
    for z, tc, oc in zones:
        if tc in df and oc in df:
            parts.append(pd.DataFrame({'time': df['TAG_MIN'], 'zone': z, 'temperature': df[tc], 'output': df[oc],
                                       '배정번호': df.get('배정번호')}))
    return pd.concat(parts, ignore_index=True)


def heat_check(raw_df: pd.DataFrame) -> dict:
    std = ps.load('heat')
    L = melt_heat(raw_df)
    L = L[pd.to_numeric(L['temperature'], errors='coerce').notna() & pd.to_numeric(L['output'], errors='coerce').notna()]
    t = pd.to_datetime(L['time'])
    ref_until = t.quantile(0.3)
    r = cl.run(L, std, ref_until=str(ref_until), ref_confirmed=True)
    S = next(iter(r['segments'].values()))
    tr = r['trends'][0]
    return {'rows': int(len(L)), 'span': [str(t.min()), str(t.max())], 'reference_until': str(ref_until),
            'effective_weights': r['units']['effective_weights'], 'uncollected': r['units']['uncollected'],
            'zones': [{'zone': c['consumable'], 'hours': c['exposure'], 'wear': c['wear'], 'intensity': c['intensity'],
                       'share': c['share'], 'factor_share': c['factor_share']} for c in S['consumables']],
            'life': S['life'], 'anchor': S['anchor_label'],
            'trend': {'status': tr['status'], 'unit': tr.get('unit'),
                      'zones': [{'zone': c['consumable'], 'pct': c['pct'], 'rows': c['rows'], 'groups': c['groups'], 'flag': c['flag']}
                                for c in tr['consumables']]},
            'consistency': r['consistency'], 'alerts': {k: sum(1 for a in r['alerts'] if a['kind'] == k)
                                                        for k in ('wear', 'order', 'intensity', 'trend', 'quality')}}


def to_md(res: dict) -> str:
    L = ['# 공정 기준서 공개 데이터 점검', '', '기준서: ai/profiles/standards/*.json · 계산: mlng_ai/consumable_ledger.py', '']
    p = res.get('press')
    if p:
        d, i = p['damage_per_hour'], p['instant']
        L += ['## 프레스 — KAMP 소성가공 예지보전 (정상 20,000행 · 이상 600행, 10 Hz)', '',
              f"- 기준: 정상 앞 70% ({p['rows']['reference']:,}행) · 점검: 정상 뒤 30% ({p['rows']['normal_holdout']:,}행) · 이상 {p['rows']['outlier']:,}행",
              f"- 실효 가중치 {p['effective_weights']} · 미수집 {p['uncollected'] or '없음'} · 기본 배수 사용 {p['uncalibrated'] or '없음'}",
              f"- 시간당 손상 누적: 기준 {d['reference']:.3g} · 정상 뒤 30% {d['normal_holdout']:.3g} · 이상 {d['outlier']:.3g} "
              f"→ **이상 구간이 정상의 {d['outlier_vs_holdout']:.1f}배**",
              f"- 이상 구간 인자 비중 {p['factor_share_outlier']} (정상 {p['factor_share_holdout']})",
              f"- 2초 창 즉시 경보: 기준서 배수 {i['standard_ratio']} 그대로면 정상 오경보 {i['standard_ratio_holdout_false_alarm']:.1%}. "
              f"기준 창 {i['reference_windows']}개로 예산 {i['budget']:.0%} 를 맞춘 배수 {i['ratio_used']} → "
              f"정상 뒤 30% 오경보 **{i['holdout_false_alarm']:.1%}** ({i['holdout_windows']}창) · 이상 창 검출 **{i['outlier_detection']:.1%}** ({i['outlier_windows']}창)",
              '- 한계: 이상 데이터가 다른 날(07-17) 2분 남짓이다. 날짜 차이와 이상을 가를 수 없다. 금형 교체 이력이 없어 마모율(%)은 검증 대상이 아니다.', '']
    h = res.get('heat')
    if h:
        L += ['## 열처리 — KAMP 열처리 예지보전 (존 8개, 정답 없음)', '',
              f"- {h['rows']:,}행(존×시각) · {h['span'][0]} ~ {h['span'][1]} · 기준 ~{h['reference_until']}",
              f"- 실효 가중치 {h['effective_weights']} · 미수집 {h['uncollected'] or '없음'}",
              f"- 내부 일관성(일별 손상 속도 변동계수 중앙값) {h['consistency']['cv_median']} · 순위 안정성 {h['consistency']['rank_stability']} · 기간 {h['consistency']['periods']}일",
              '', '| 존 | 가동 h | 사용강도 | 기여도 | 같은 온도 출력 추세 |', '|---|---:|---:|---:|---|']
        tz = {z['zone']: z for z in h['trend']['zones']}
        for z in h['zones']:
            t = tz.get(z['zone'])
            ts = f"{t['pct']:+.2f}{h['trend']['unit']}{' ← 표시' if t['flag'] else ''}" if t else '자료 부족'
            L.append(f"| {z['zone']} | {z['hours']:.1f} | {(z['intensity'] or 0):.2f} | {z['share']:.1f}% | {ts} |")
        L += ['', '- 추세는 «원인 후보» 다. 히터 교체·정비 이력이 없어 열화 여부는 확인하지 못했다.', '']
    return '\n'.join(L)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--press', help='소성가공 예지보전 data 폴더 (press_data_normal.csv · outlier_data.csv)')
    ap.add_argument('--heat', help='열처리 예지보전 data.csv')
    ap.add_argument('--out', default=str(OUT))
    a = ap.parse_args(argv)
    res = {}
    if a.press:
        d = Path(a.press)
        res['press'] = press_check(pd.read_csv(d / 'press_data_normal.csv'), pd.read_csv(d / 'outlier_data.csv'))
    if a.heat:
        try:
            raw = pd.read_csv(a.heat, encoding='utf-8')
        except UnicodeDecodeError:
            raw = pd.read_csv(a.heat, encoding='cp949')
        res['heat'] = heat_check(raw)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'report.json').write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float), encoding='utf-8')
    (out / 'report.md').write_text(to_md(res), encoding='utf-8')
    print(to_md(res))


if __name__ == '__main__':
    main()
