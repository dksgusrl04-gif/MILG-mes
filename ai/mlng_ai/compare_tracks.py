"""두 엔진 방식 비교 — 같은 데이터 · 같은 판정 단위(창) · 같은 임계값 규칙 · 같은 지표

  A 학습형 (기존 방식)   창 통계(평균·표준편차·최대·최소·폭) → NormalBaseline(중앙값·MAD) 이상 점수
  B 기준서형 (공정 기준서) 공정 기준서의 손상 인자 → 창별 손상 속도(누적 손상 ÷ 시간)
  C 혼합 (실험)         A 특성 + B 인자별 손상 속도 → NormalBaseline

  임계값은 셋 다 alarm_budget.calibrate(기준 창 점수, 5%) — 같은 «오경보 약속» 으로 잡는다.
  지표: AUC(정상 대 이상 순위) · 정상 창 오경보율(약속 5%) · 이상 창 검출률 · 묶음(실험) 단위 AUC

  python -m mlng_ai.compare_tracks --press 소성가공/data --precision 정밀가공자원최적화/data --cnc "CNC 비식별화 원본데이터_1209"
  → reports/track-compare/report.md · report.json

  각 방식을 업그레이드할 때마다 이 비교를 다시 돌려 ENGINE_TRACKS_KO.md 의 기록 표에 한 줄 남긴다.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import alarm_budget as ab
from . import consumable_ledger as cl
from . import process_standards as ps
from .normal import NormalBaseline

OUT = Path(__file__).resolve().parent.parent / 'reports' / 'track-compare'
TRACKS = {'A': '학습형 (기존: 정상 기준선)', 'B': '기준서형 (공정 기준서 · 손상 원장)', 'C': '혼합 (A 특성 + B 손상 속도)'}
STATS = ('mean', 'std', 'max', 'min')


def auc(neg, pos) -> float | None:
    """Mann-Whitney AUC — 이상(pos)이 정상(neg)보다 점수가 높을 확률 (동점 0.5)"""
    neg, pos = np.asarray(neg, float), np.asarray(pos, float)
    neg, pos = neg[np.isfinite(neg)], pos[np.isfinite(pos)]
    if not len(neg) or not len(pos):
        return None
    r = pd.Series(np.r_[neg, pos]).rank().to_numpy()
    return float((r[len(neg):].sum() - len(pos) * (len(pos) + 1) / 2) / (len(neg) * len(pos)))


def windows(df: pd.DataFrame, size: int, group: str | None = None) -> pd.Series:
    """묶음(실험·파일) 안에서 연속 size 행씩 창 번호. 꼬리의 모자란 창은 -1"""
    g = df[group] if group else pd.Series(0, index=df.index)
    pos = df.groupby(g, sort=False).cumcount()
    n = g.map(g.value_counts())
    w = (pos // size).where(pos < (n // size) * size, -1)
    key = g.astype(str) + '#' + w.astype(str)
    return key.where(w >= 0, None)


def features_a(df: pd.DataFrame, win: pd.Series, channels: list) -> pd.DataFrame:
    X = df[channels].apply(pd.to_numeric, errors='coerce')
    X = X.loc[win.notna()]
    agg = X.groupby(win[win.notna()]).agg(list(STATS))
    agg.columns = [f'{c}__{s}' for c, s in agg.columns]
    for c in channels:
        agg[f'{c}__p2p'] = agg[f'{c}__max'] - agg[f'{c}__min']
    return agg


def scores_b(df: pd.DataFrame, win: pd.Series, standard: str, columns: dict, ref_rows) -> tuple[pd.DataFrame, dict]:
    """기준서형: 행별 손상 → 창별 손상 속도(전체 · 인자별). 기준 행으로 임계·단위를 잡는다"""
    std = ps.load(standard)
    d = df.reset_index(drop=True)
    w = win.reset_index(drop=True)
    m = ps.resolve(d, std, columns)
    P = ps.prepare(d, std, m)
    q = ps.quality(P, std, m)
    mask = pd.Series(np.asarray(ref_rows, bool)).loc[P.index].to_numpy()
    ref = cl.reference(P, std, mask, confirmed=True)
    F = cl.factors(P, std, ref)
    U = cl.units(F, P, std, q, mask)
    W = pd.DataFrame({k: F[k] * U['units'].get(k, 0.0) for k in F.columns}, index=P.index)
    W['raw'] = W.sum(axis=1)
    W['dt'] = P['dt'] * P['gate']
    W['win'] = w.loc[P.index]
    W = W[W['win'].notna()]
    g = W.groupby('win')
    dt = g['dt'].sum()
    out = pd.DataFrame({'B_rate': g['raw'].sum() / dt.where(dt > 0)})
    for f in F.columns:
        out[f'B_{f}'] = g[f].sum() / dt.where(dt > 0)
    info = {'effective_weights': U['effective_weights'], 'uncollected': U['uncollected'], 'uncalibrated': U['uncalibrated'],
            'mapping': {k: v['columns'] for k, v in m.items() if v['columns']}}
    return out, info


def evaluate(score: pd.Series, role: pd.Series, unit: pd.Series | None = None, alpha: float = 0.05) -> dict:
    """role: ref(기준 정상) · normal(점검 정상) · abnormal(이상)"""
    s = score.astype(float)
    ref = s[role == 'ref'].dropna()
    nor = s[role == 'normal'].dropna()
    abn = s[role == 'abnormal'].dropna()
    cal = ab.calibrate(ref.to_numpy(), alpha)
    th = cal['threshold']
    res = {'auc': auc(nor, abn), 'threshold': th, 'promise': alpha, 'false_alarm': float((nor > th).mean()) if len(nor) else None,
           'detection': float((abn > th).mean()) if len(abn) else None, 'n_ref': int(len(ref)), 'n_normal': int(len(nor)),
           'n_abnormal': int(len(abn))}
    if unit is not None:
        us = s.groupby(unit).mean()
        ur = role.groupby(unit).first()
        res['unit_auc'] = auc(us[ur == 'normal'], us[ur == 'abnormal'])
        res['n_units'] = {'normal': int((ur == 'normal').sum()), 'abnormal': int((ur == 'abnormal').sum())}
    return res


def compare(df: pd.DataFrame, *, channels: list, standard: str, columns: dict, role_row: pd.Series, size: int = 20,
            group: str | None = None, context: str | None = None, unit_col: str | None = None, alpha: float = 0.05) -> dict:
    """df 행마다 role_row(ref · normal · abnormal) — 창의 역할은 첫 행을 따른다(창은 묶음을 넘지 않는다)"""
    df = df.reset_index(drop=True)
    role_row = pd.Series(np.asarray(role_row), index=df.index)
    win = windows(df, size, group)
    keep = win.notna()
    role = role_row[keep].groupby(win[keep]).first()
    unit = df.loc[keep, unit_col].groupby(win[keep]).first() if unit_col else None
    ctx = df.loc[keep, context].groupby(win[keep]).first() if context else None
    A = features_a(df, win, channels)
    B, binfo = scores_b(df, win, standard, columns, (role_row == 'ref').to_numpy())
    idx = role.index
    A, B = A.reindex(idx), B.reindex(idx)
    cols_a = [c for c in A.columns if A.loc[role == 'ref', c].std() > 0]
    out = {'windows': {r: int((role == r).sum()) for r in ('ref', 'normal', 'abnormal')}, 'window_rows': size,
           'standard': standard, 'b_info': binfo, 'tracks': {}}

    def nb(X, cols):
        D = X[cols].copy()
        if ctx is not None:
            D['_ctx'] = ctx.reindex(D.index).astype(str)
        m = NormalBaseline(min_rows=20).fit(D[role == 'ref'], cols, group='_ctx' if ctx is not None else None)
        return m.score(D)['score']

    out['tracks']['A'] = evaluate(nb(A, cols_a), role, unit, alpha)
    out['tracks']['B'] = evaluate(B['B_rate'], role, unit, alpha)
    H = pd.concat([A[cols_a], B.drop(columns=['B_rate'])], axis=1)
    cols_h = [c for c in H.columns if H.loc[role == 'ref', c].std() > 0]
    out['tracks']['C'] = evaluate(nb(H, cols_h), role, unit, alpha)
    return out


# ───────────────────────── 공개 데이터 묶음
def load_shift(df: pd.DataFrame, col: str, role) -> float | None:
    """이상 구간 부하 평균이 점검 정상보다 몇 % 높은지 (음수면 낮음)"""
    role = np.asarray(role)
    x = pd.to_numeric(df[col], errors='coerce').to_numpy()
    n, a = np.nanmean(x[role == 'normal']), np.nanmean(x[role == 'abnormal'])
    if not np.isfinite(n) or n == 0 or not np.isfinite(a):
        return None
    return float((a - n) / abs(n))


def bench_press(folder) -> dict:
    """KAMP 소성가공 예지보전 — 정상 20,000행 · 이상 600행 (10 Hz). 정상 앞 70% 기준 · 뒤 30% 점검"""
    d = Path(folder)
    n = pd.read_csv(d / 'press_data_normal.csv')
    o = pd.read_csv(d / 'outlier_data.csv')
    n['_file'], o['_file'] = 'normal', 'outlier'
    df = pd.concat([n, o], ignore_index=True).drop(columns=['Equipment_state'], errors='ignore')
    df['die_id'] = 'D1'
    t = pd.to_datetime(df['TimeStamp'])
    cut = t[df['_file'] == 'normal'].quantile(0.7)
    role = np.where(df['_file'] == 'outlier', 'abnormal', np.where(t <= cut, 'ref', 'normal'))
    df['_part'] = np.where(df['_file'] == 'outlier', 'outlier', np.where(t <= cut, 'n_ref', 'n_eval'))
    r = compare(df, channels=['AI0_Vibration', 'AI1_Vibration', 'AI2_Current'], standard='press', columns={},
                role_row=role, size=20, group='_part')
    r['name'] = '프레스 — KAMP 소성가공 예지보전'
    r['caveat'] = '이상 데이터가 다른 날 2분 남짓 — 날짜 차이와 이상을 완전히 가를 수 없다'
    r['load_shift'] = load_shift(df, 'AI2_Current', role)
    return r


def bench_precision(folder) -> dict:
    """KAMP 정밀가공 자원최적화 — 정상(02-03, 3시간) · 이상(02-04, 24분), 전류 · 강도(Intensity)"""
    d = Path(folder)
    n = pd.read_excel(d / 'normal.xlsx')
    o = pd.read_excel(d / 'anomaly.xlsx')
    n['_file'], o['_file'] = 'normal', 'anomaly'
    df = pd.concat([n, o], ignore_index=True)
    df['tool'] = 1
    t = pd.to_datetime(df['Time'])
    cut = t[df['_file'] == 'normal'].quantile(0.7)
    role = np.where(df['_file'] == 'anomaly', 'abnormal', np.where(t <= cut, 'ref', 'normal'))
    df['_part'] = np.where(df['_file'] == 'anomaly', 'anomaly', np.where(t <= cut, 'n_ref', 'n_eval'))
    r = compare(df, channels=['Intensity', 'Current'], standard='mct',
                columns={'time': 'Time', 'consumable': 'tool', 'load': 'Current', 'vibration': 'Intensity'},
                role_row=role, size=20, group='_part')
    r['name'] = 'MCT 정밀가공 — KAMP 정밀가공 자원최적화'
    r['caveat'] = '이상 데이터가 다른 날 — 날짜 차이가 섞일 수 있다'
    r['load_shift'] = load_shift(df, 'Current', role)
    return r


def _series_key(e: pd.DataFrame, channels: list) -> str:
    """실험 신호 지문 — 같은 신호가 다른 실험 번호로 들어간 경우를 찾는다"""
    import hashlib
    a = e[channels].round(3).to_numpy()
    return hashlib.md5(a.tobytes()).hexdigest()[:12]


def bench_cnc(folder) -> dict:
    """CNC 밀링 공구 마모(실험 25개, 마모 14 · 새 공구 11). 절삭(Layer) 구간만.
    새 공구 실험을 번갈아 기준 · 점검으로 나누고, 마모 공구 실험을 이상으로 본다 (실험 단위로 분리).
    신호가 똑같은 실험은 하나만 남기고, 같은 신호인데 라벨(새 공구/마모)이 서로 다르면 모두 뺀다."""
    d = Path(folder)
    meta = pd.read_csv(d / 'train.csv')
    sub = next(p for p in d.iterdir() if p.is_dir())
    ch = ['S_OutputCurrent', 'S_OutputPower', 'X_OutputCurrent', 'Y_OutputCurrent', 'Z_OutputCurrent', 'S_ActualVelocity']
    exps, groups = {}, {}
    for _, r in meta.iterrows():
        no = int(r['No'])
        e = pd.read_csv(sub / f"experiment_{no:02d}.csv")
        e = e[e['Machining_Process'].astype(str).str.startswith('Layer')].copy()
        exps[no] = (r, e)
        groups.setdefault(_series_key(e, ch), []).append(no)
    conflict, dup = [], []
    keep = set()
    for nos in groups.values():
        labels = {exps[n][0]['tool_condition'] for n in nos}
        if len(labels) > 1:
            conflict += nos
        else:
            keep.add(nos[0])
            dup += nos[1:]
    unworn = sorted(n for n in keep if exps[n][0]['tool_condition'] == 'unworn')
    ref_ids = set(unworn[::2])
    parts = []
    for no in sorted(keep):
        r, e = exps[no]
        e = e.copy()
        e['exp'] = no
        e['feedrate'] = r['feedrate']
        e['time'] = pd.Timestamp('2020-01-01') + pd.to_timedelta(no, unit='D') + pd.to_timedelta(np.arange(len(e)) * 0.1, unit='s')
        e['_role'] = ('abnormal' if r['tool_condition'] == 'worn' else ('ref' if no in ref_ids else 'normal'))
        parts.append(e)
    df = pd.concat(parts, ignore_index=True)
    res = compare(df, channels=ch, standard='mct',
                  columns={'time': 'time', 'consumable': 'exp', 'load': 'S_OutputCurrent', 'rpm': 'S_ActualVelocity',
                           'feed': 'feedrate', 'program': 'feedrate'},
                  role_row=df['_role'], size=20, group='exp', context='feedrate', unit_col='exp')
    res['name'] = f'MCT 공구 마모 — CNC 밀링 실험 {len(meta)}개 중 {len(keep)}개 (새 공구 · 마모 공구)'
    res['data_check'] = {'experiments': len(meta), 'used': len(keep), 'same_signal_dropped': sorted(dup),
                         'label_conflict_dropped': sorted(conflict)}
    res['caveat'] = (f'신호가 똑같은 실험 {len(dup)}개 제외, 같은 신호인데 새 공구/마모 라벨이 엇갈린 실험 {len(conflict)}개 제외 '
                     f'{sorted(conflict)} · 실험마다 이송·클램프 압력이 달라 실험 간 차이가 마모 차이보다 크다 · 진동 미수집(기준서형 충격 인자 빠짐)')
    res['load_shift'] = load_shift(df, 'S_OutputCurrent', df['_role'])
    return res


def to_md(results: list) -> str:
    L = ['# 엔진 두 방식 비교 — 같은 데이터 · 같은 창 · 같은 오경보 약속(5%)', '',
         '- A ' + TRACKS['A'] + ' · B ' + TRACKS['B'] + ' · C ' + TRACKS['C'],
         '- 임계값: 기준 창 점수로 alarm_budget.calibrate(5%) — 세 방식 동일',
         '- AUC 는 임계값과 무관한 순위 성능, 오경보율 · 검출률은 그 임계값에서의 결과', '']
    for r in results:
        w = r['windows']
        L += [f"## {r['name']}", '', f"창 {r['window_rows']}행 · 기준 {w['ref']} · 점검 정상 {w['normal']} · 이상 {w['abnormal']}  ",
              f"기준서 {r['standard']} · 실효 가중치 {r['b_info']['effective_weights']} · 미수집 {r['b_info']['uncollected'] or '없음'}", '',
              '| 방식 | AUC | 정상 오경보율 | 이상 검출률 | 실험 단위 AUC |', '|---|---:|---:|---:|---:|']
        for k in ('A', 'B', 'C'):
            t = r['tracks'][k]
            ua = t.get('unit_auc')
            L.append(f"| {k} {TRACKS[k]} | {t['auc']:.3f} | {t['false_alarm']:.1%} | {t['detection']:.1%} | "
                     f"{'-' if ua is None else f'{ua:.3f}'} |")
        L += ['']
        ls = r.get('load_shift')
        if ls is not None:
            L.append(f"- 이상 구간 부하(전류) 평균: 점검 정상 대비 {f'{1 + ls:.1f}배' if ls >= 1 else f'{ls:+.1%}'}")
            if ls < -0.05:
                L.append('- 기준서형은 \'부하가 높을수록 손상\' 한 방향으로만 본다 — 부하가 낮아지는 이상은 점수가 낮게 나와 AUC 가 0.5 아래로 떨어진다 (다음 개선 대상)')
        L += [f"- 한계: {r['caveat']}", '']
    return '\n'.join(L)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--press')
    ap.add_argument('--precision')
    ap.add_argument('--cnc')
    ap.add_argument('--out', default=str(OUT))
    a = ap.parse_args(argv)
    res = []
    if a.press:
        res.append(bench_press(a.press))
    if a.precision:
        res.append(bench_precision(a.precision))
    if a.cnc:
        res.append(bench_cnc(a.cnc))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'report.json').write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float), encoding='utf-8')
    (out / 'report.md').write_text(to_md(res), encoding='utf-8')
    print(to_md(res))


if __name__ == '__main__':
    main()
