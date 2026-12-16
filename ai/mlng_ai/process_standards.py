"""공정 기준서 — 공정마다 «무엇이 닳고, 무엇으로 세고, 언제 알리는가» 를 한 장으로 정한다.

현장 MES(협력 업체 J사 공구 마모 화면)에서 검증한 기법을 공정 공통 틀로 옮겼다.
공정별 차이는 profiles/standards/<공정>.json 에만 있고, 계산은 consumable_ledger.py 하나가 한다.

  load(name)            기준서 읽기 + 검사 (mct · injection · welding · screw · pressfit · press · heat)
  resolve(df, std)      칼럼 이름 → 기준서 신호 (별칭 → 정규식 → 이름 유사도, 유사도는 «확인 필요»)
  prepare(df, std)      판정 단위 표로 바꾼다 (시간 배분 · 게이트 · 구간 · 기간)
  quality(P, std)       신호별 수집 상태 — 없음 · 전량 0 · 약함 · 정상 (0 으로 세지 않고 «미수집» 으로 표시)

원칙
  - 기준서는 스크립트·수식을 실행하지 않는다. 정해진 종류(base · excess · deficit · change · event)만 쓴다.
  - 가중치는 «인자별 목표 기여 비율» 이다. 단위 상수는 기준 구간에서 역산해 얼린다.
  - 예상 수명은 환산값이다. 예측 정확도를 주장하지 않는다 (claims.life_is_conversion).
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent / 'profiles' / 'standards'
NAMES = ('mct', 'injection', 'welding', 'screw', 'pressfit', 'press', 'heat')
ALIAS = {'MCT': 'mct', '절삭': 'mct', '사출': 'injection', '용접': 'welding', '체결': 'screw', '압입': 'pressfit',
         '프레스': 'press', '소성가공': 'press', '열처리': 'heat'}
KINDS = ('base', 'excess', 'deficit', 'change', 'event')
ROLES = ('time', 'key', 'label', 'context', 'segment', 'gate', 'measure', 'condition', 'event', 'quality')
SIMILAR_MIN = 0.85


def names() -> list:
    return [n for n in NAMES if (ROOT / f'{n}.json').exists()]


def load(name: str) -> dict:
    key = ALIAS.get(name, name)
    if key not in NAMES:
        raise ValueError(f'알 수 없는 공정 기준서: {name} (가능: {", ".join(NAMES)})')
    std = json.loads((ROOT / f'{key}.json').read_text(encoding='utf-8'))
    validate(std)
    return std


def fingerprint(std: dict) -> str:
    return hashlib.sha256(json.dumps(std, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def validate(std: dict) -> None:
    def need(ok, msg):
        if not ok:
            raise ValueError(f"[{std.get('id', '?')}] {msg}")
    need(std.get('schema_version') == 1, '지원하지 않는 기준서 형식')
    for k in ('id', 'process', 'version', 'unit', 'signals', 'factors', 'levels', 'life'):
        need(k in std, f'{k} 없음')
    need(std['status'] in ('initial', 'field_calibrated'), 'status 는 initial · field_calibrated')
    need(std['unit'].get('basis') in ('time', 'cycle'), 'unit.basis 는 time · cycle')
    need(isinstance(std['unit'].get('parallel', False), bool), 'unit.parallel 은 true · false (소모품이 동시에 도는가)')
    sig = std['signals']
    need('consumable' in sig and sig['consumable'].get('role') == 'key', '소모품 키(consumable) 필요')
    need('load' in sig and sig['load'].get('role') == 'measure', '주 부하 신호(load) 필요')
    for k, s in sig.items():
        need(s.get('role') in ROLES, f'{k}: role 이상')
        need(isinstance(s.get('aliases'), list) and s['aliases'], f'{k}: aliases 필요')
        for a in s['aliases']:
            if a.startswith('re:'):
                re.compile(a[3:])
        need(s.get('combine') in (None, 'max', 'absmax', 'mean', 'all'), f'{k}: combine 이상')
    ids = [f['id'] for f in std['factors']]
    need(len(ids) == len(set(ids)) and 'base' in ids, '인자 id 중복 또는 base 없음')
    for f in std['factors']:
        need(f['kind'] in KINDS, f"{f['id']}: kind 이상")
        need(f.get('weight', 0) > 0, f"{f['id']}: weight > 0")
        for s in (f.get('signals') or [f.get('signal')]):
            need(s in sig, f"{f['id']}: 신호 {s} 가 signals 에 없음")
        th = f.get('threshold')
        if f['kind'] in ('excess', 'deficit', 'change'):
            need(isinstance(th, dict) and (('quantile' in th and 0 < th['quantile'] < 1) or 'fixed' in th),
                 f"{f['id']}: threshold 는 quantile(0~1) 또는 fixed")
        need(f.get('scope', 'global') in ('global', 'consumable', 'context'), f"{f['id']}: scope 이상")
        need(f.get('baseline') in (None, 'period'), f"{f['id']}: baseline 은 period 만")
        if 'valid' in f:
            need(f['valid'].get('signal') in sig and len(f['valid'].get('between', [])) == 2, f"{f['id']}: valid 이상")
    need(abs(sum(f['weight'] for f in std['factors']) - 100) < 1e-6, '가중치 합은 100')
    lv = [x['at'] for x in std['levels']]
    need(lv == sorted(lv) and lv[-1] == 100 and lv[0] > 0, '단계는 오름차순 · 마지막 100')
    need(0 < std.get('order_at', 70) <= 100, 'order_at 은 1~100')
    life = std['life']
    need(life.get('unit') in ('days', 'cycles') and life.get('default') in life.get('options', []), 'life 이상')
    need(life.get('anchor', 'set') in ('set', 'mean'), 'life.anchor 는 set · mean (특정 소모품은 실행 때 지정)')
    if life['unit'] == 'days':
        need(std['unit']['basis'] == 'time' and life.get('weekly_hours', 0) > 0, '일 단위 수명은 시간 기준 + weekly_hours 필요')
    need(std.get('claims', {}).get('life_is_conversion') is True, '예상 수명은 환산값으로만 표시 (claims.life_is_conversion)')
    need(std['claims'].get('causal_effects') is False and std['claims'].get('automatic_machine_control') is False,
         '인과 효과·설비 자동 제어는 주장하지 않는다')
    mode = (std.get('modes') or {}).get('breakage')
    if mode:
        need(set(mode.get('factors', [])) <= set(ids) and mode.get('instant') in ids, '파손형 인자 이상')
    for t in std.get('trends', []):
        need(t['signal'] in sig and t.get('bad') in ('up', 'down'), f"추세 {t.get('signal')}: 신호·방향 이상")
        for c in (t.get('condition') or {}):
            need(c in sig, f'추세 조건 {c} 가 signals 에 없음')


# ───────────────────────── 칼럼 → 신호
def _norm(s) -> str:
    return re.sub(r'[\s_\-\.()/·]+', '', str(s)).lower()


def resolve(df: pd.DataFrame, std: dict, columns: dict | None = None) -> dict:
    """신호마다 칼럼을 찾는다. columns={'load': '내칼럼'} 으로 사람이 정한 것이 최우선.

    단계  user(사람 지정) 1.00 → alias(별칭·정규식) 1.00 → similar(이름 유사도 ≥0.85, 확인 필요)
    """
    cols = list(df.columns)
    ncols = {_norm(c): c for c in cols}
    out = {}
    for k, s in std['signals'].items():
        if columns and k in columns:
            want = columns[k] if isinstance(columns[k], list) else [columns[k]]
            miss = [c for c in want if c not in cols]
            if miss:
                raise ValueError(f'{k}: 지정한 칼럼이 없음 {miss}')
            out[k] = {'columns': want, 'method': 'user', 'confidence': 1.0}
            continue
        found = []
        for a in s['aliases']:
            if a.startswith('re:'):
                rx = re.compile(a[3:])
                found += [c for c in cols if rx.search(str(c)) and c not in found]
            elif _norm(a) in ncols and ncols[_norm(a)] not in found:
                found.append(ncols[_norm(a)])
            if found and not s.get('combine'):
                break
        if found:
            out[k] = {'columns': found if s.get('combine') else found[:1], 'method': 'alias', 'confidence': 1.0}
            continue
        best, score = None, 0.0
        for a in s['aliases']:
            if a.startswith('re:') or len(_norm(a)) < 4:
                continue
            for nc, c in ncols.items():
                r = difflib.SequenceMatcher(None, _norm(a), nc).ratio()
                if r > score:
                    best, score = c, r
        if best is not None and score >= SIMILAR_MIN:
            out[k] = {'columns': [best], 'method': 'similar', 'confidence': round(score, 2), 'confirm': True}
        else:
            out[k] = {'columns': [], 'method': None, 'confidence': 0.0}
    return out


def _num(x: pd.Series) -> pd.Series:
    return pd.to_numeric(x, errors='coerce')


def _combine(df, cols, how):
    if len(cols) == 1 and how != 'absmax':
        return _num(df[cols[0]])
    m = df[cols].apply(_num)
    if how == 'absmax':
        return m.abs().max(axis=1)
    if how == 'mean':
        return m.mean(axis=1)
    if how == 'all':
        return (m == 1).all(axis=1).astype(float).where(m.notna().any(axis=1))
    return m.max(axis=1)


def row_seconds(ts: pd.Series, max_gap: float) -> np.ndarray:
    """같은 시각에 몰린 행들에 다음 시각까지의 간격을 균등 분배한다 (간격 상한 max_gap 초).
    1초 해상도 로그에서 같은 초에 여러 행이 찍히는 문제를 푸는 방식이다."""
    if getattr(ts.dt, 'tz', None) is not None:
        ts = ts.dt.tz_convert(None)
    s = ts.astype('datetime64[ns]').astype('int64').to_numpy() / 1e9
    uq, inv, cnt = np.unique(s, return_inverse=True, return_counts=True)
    gap = np.clip(np.diff(uq, append=uq[-1]), 0, max_gap)
    return (gap / cnt)[inv]


def _flag(x: pd.Series) -> pd.Series:
    n = _num(x)
    s = x.astype(str).str.strip().str.lower()
    txt = ~s.isin(['', '0', '0.0', 'nan', 'none', 'false', 'ok', '정상', '-'])
    return np.where(n.notna(), (n.fillna(0) != 0), txt).astype(float)


def prepare(df: pd.DataFrame, std: dict, mapping: dict | None = None) -> pd.DataFrame:
    """원본 표 → 판정 단위 표 P.  칼럼: 신호 이름 + dt(초 또는 1) · gate(0/1) · segment · period · order"""
    mapping = mapping or resolve(df, std)
    sig = std['signals']
    P = pd.DataFrame(index=df.index)
    for k, m in mapping.items():
        cols = m['columns']
        if not cols:
            continue
        role = sig[k]['role']
        if role == 'time':
            P[k] = pd.to_datetime(df[cols[0]], errors='coerce')
        elif role in ('key', 'label', 'context', 'segment') or (role == 'gate' and not sig[k].get('combine')):
            v = df[cols[0]]
            n = _num(v)
            v = np.where(n.notna() & (n == n.round()), n.round().astype('Int64').astype(str), v.astype(str))
            P[k] = pd.Series(v, index=df.index).replace({'nan': '', '<NA>': '', 'None': ''})
        elif role == 'event':
            P[k] = _flag(df[cols[0]]) if len(cols) == 1 else df[cols].apply(_flag).max(axis=1)
        else:
            x = _combine(df, cols, sig[k].get('combine') or 'max')
            P[k] = x.abs() if sig[k].get('abs') else x
    if 'time' in P:
        P = P[P['time'].notna()].sort_values('time', kind='stable')
    P['order'] = np.arange(len(P))
    if std['unit']['basis'] == 'time':
        if 'time' not in P:
            raise ValueError('시간 기준 공정인데 시각 칼럼을 못 찾음 — columns={"time": ...} 로 지정')
        gap = float(std['unit'].get('max_gap_sec', 1.0))
        if std['unit'].get('parallel') and 'consumable' in P:
            # 여러 소모품이 동시에 도는 공정(존 · 건 · 스테이션) — 시각 배분을 소모품별로 따로 한다
            P['dt'] = 0.0
            for _, ix in P.groupby('consumable').groups.items():
                P.loc[ix, 'dt'] = row_seconds(P.loc[ix, 'time'], gap)
        else:
            P['dt'] = row_seconds(P['time'], gap)
    else:
        P['dt'] = 1.0
    P['consumable'] = P['consumable'] if 'consumable' in P else ''
    gate = pd.Series(True, index=P.index)
    for g in std.get('gate', []):
        s = g['signal']
        if s not in P:
            if g.get('optional'):
                continue
            gate &= False
            continue
        v = P[s]
        if 'contains_any' in g:
            gate &= v.astype(str).str.contains('|'.join(map(re.escape, g['contains_any'])), regex=True)
        if 'gt' in g:
            n = _num(v)
            gate &= np.where(n.notna(), n > g['gt'], v.astype(str).str.len() > 0)
        if 'eq' in g:
            gate &= _num(v) == g['eq']
    skip = std['unit'].get('skip_after_gap')
    if skip and 'time' in P:
        gap = P.groupby('consumable')['time'].diff().dt.total_seconds().fillna(np.inf)
        start = (gap > skip['gap_minutes'] * 60).astype(int)
        run = start.groupby(P['consumable']).cumsum()
        k = P.groupby([P['consumable'], run]).cumcount()
        gate &= ~(k < skip['cycles'])
    P['gate'] = gate.astype(float)
    P['segment'] = P['segment'].where(P['segment'].astype(str).str.len() > 0, 'all') if 'segment' in P else 'all'
    if 'time' in P:
        P['period'] = P['time'].dt.strftime('%Y-%m-%d')
    else:
        P['period'] = (P['order'] // int(std['unit'].get('period_cycles', 500))).map(lambda i: f'B{i:05d}')
    return P


def quality(P: pd.DataFrame, std: dict, mapping: dict) -> dict:
    """신호별 수집 상태. 전량 0 인 칼럼은 «0 으로 셈» 이 아니라 «미수집» 이다."""
    G = P[P['gate'] > 0]
    out = {}
    for k, s in std['signals'].items():
        m = mapping.get(k, {})
        if not m.get('columns'):
            st = 'missing'
            nz = None
        elif s['role'] in ('measure', 'condition', 'event', 'quality'):
            v = pd.to_numeric(G[k], errors='coerce') if k in G else pd.Series(dtype=float)
            nz = float((v.fillna(0) != 0).mean()) if len(v) else 0.0
            if s['role'] == 'event':
                st = 'ok' if nz > 0 else 'no_events'
            else:
                st = 'dead' if nz == 0 else ('weak' if nz < 0.5 else 'ok')
        else:
            st, nz = 'ok', None
        out[k] = {'status': st, 'nonzero': None if nz is None else round(nz, 4), 'columns': m.get('columns', []),
                  'method': m.get('method'), 'confirm': bool(m.get('confirm')), 'meaning': s.get('meaning', ''),
                  'required': bool(s.get('required'))}
    return out


def summary(std: dict) -> dict:
    """화면·문서용 한 장 요약"""
    return {'id': std['id'], 'process': std['process'], 'process_ko': std.get('process_ko'), 'version': std['version'],
            'status': std['status'], 'question': std.get('question'), 'unit': std['unit']['name'],
            'consumable': std['consumable']['name'],
            'factors': [{'id': f['id'], 'label': f['label'], 'weight': f['weight'], 'why': f.get('why', '')} for f in std['factors']],
            'trends': [t['meaning'] for t in std.get('trends', [])],
            'life': std['life'], 'levels': std['levels'], 'order_at': std.get('order_at', 70),
            'breakage': bool((std.get('modes') or {}).get('breakage')), 'scenarios': std.get('scenarios', []),
            'data_requirements': std.get('data_requirements', {}), 'not_claimed': std.get('not_claimed', []),
            'fingerprint': fingerprint(std)}


def copy_with(std: dict, **changes) -> dict:
    """현장 보정본 만들기 (원본 파일은 안 바꾼다). 검사를 다시 통과해야 한다."""
    s = copy.deepcopy(std)
    for k, v in changes.items():
        s[k] = v
    validate(s)
    return s
