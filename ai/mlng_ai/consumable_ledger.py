"""소모품 손상 원장 — 공정 기준서(process_standards)대로 «무엇이 얼마나 닳았나» 를 센다.

협력 업체 J사 공구 마모 MES 에서 쓰던 기법을 공정 공통으로 옮긴 것이다.

  1. 기준 구간     reference()      사람이 확인한 정상 구간에서 중앙값·백분위 임계를 잡아 얼린다 (해시)
  2. 인자 누적     factors()        base(부하 비율×시간) · excess(임계 초과분) · deficit(부족분) · change(급변) · event(알람)
  3. 단위 역산     units()          가중치 = 목표 기여 비율. 미수집 인자는 빼고 나머지에 재배분
  4. 원장         ledger()         기준 소모품·기준 수명으로 마모율(%) 환산 · 사용강도 · 단계 · 발주 권고 · 교체 이후만 누적
  5. 추세         trends()         같은 조건 묶음에서 신호가 오르는가 (가중치 없는 관측 사실 → 다른 계산의 검증 자)
  6. 즉시 이벤트   instant_events() 파손형 공구의 큰 충격·과부하 — 기준 구간 경보율을 오경보 예산과 대조
  7. 경보         alerts() · apply_mutes()   결정적 규칙 + 근거. 끄기는 «소모품+규칙» · 단계가 오르면 다시 · 기한
  8. 모델 비교     compare()        정답 없이: 내부 일관성(변동계수) · 순위 안정성 · 물리 정합

말하지 않는 것: 예상 수명은 환산값(소모품 내구성이 같다는 전제)이다. 교체 이력으로 보정하기 전에는 예측이 아니다.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

import numpy as np
import pandas as pd

from . import process_standards as ps

MUTE_LV = {'info': 0, 'warn': 1, 'danger': 2}
MIN_ROWS = 50


def _sig_vals(P, s):
    return pd.to_numeric(P[s], errors='coerce') if s in P else pd.Series(np.nan, index=P.index)


def _fvals(P, f):
    """인자가 보는 값. baseline='period' 면 «같은 소모품 · 같은 날(기간) 운전 수준» 대비 비율로 본다
    — 설정값(레시피)이 바뀌어도 그 자체를 과열·과부하로 세지 않기 위해서다."""
    x = _sig_vals(P, f['signal'])
    if f.get('baseline') == 'period':
        g = P['gate'] > 0
        med = x.where(g).groupby([P['consumable'].astype(str), P['period']]).transform('median')
        x = x / med.where(med.abs() > 0)
    return x


def _delta(P, s, parallel):
    """급변 크기 |Δ|. 순차 공정은 바로 앞 행이 같은 소모품일 때만, 동시 공정은 같은 소모품의 직전 기록과 비교"""
    v = _sig_vals(P, s).fillna(0)
    c = P['consumable'].astype(str)
    if parallel:
        return v.groupby(c).diff().abs().fillna(0)
    return v.diff().abs().where(c.eq(c.shift()), 0).fillna(0)


def _scope_keys(P, scope):
    if scope == 'consumable':
        return P['consumable'].astype(str)
    if scope == 'context':
        ctx = P['program'].astype(str) if 'program' in P else ''
        return P['consumable'].astype(str) + '|' + ctx
    return pd.Series('*', index=P.index)


def _stat(x: pd.Series, f: dict, low=False):
    x = x.dropna()
    if not len(x):
        return None
    th = f.get('threshold') or {}
    if f['kind'] == 'base':
        return float(np.median(np.abs(x)))
    if 'fixed' in th:
        return float(th['fixed'])
    return float(np.quantile(x, th['quantile']))


# ───────────────────────── 1. 기준 구간
def reference(P: pd.DataFrame, std: dict, mask=None, confirmed: bool = False, overrides: dict | None = None) -> dict:
    """mask: 기준(정상)으로 쓸 행 (True). 없으면 앞 30% — 이 경우 confirmed=False 로 남겨 화면이 «확인 필요» 를 띄운다.
    overrides: {인자id: {'value': v}} 또는 change 인자 {인자id: {'signals': {신호: {'thr': a, 'scale': b}}}}"""
    if mask is None:
        cut = P['order'].quantile(0.3)
        mask = P['order'] <= cut
        how = 'first_30pct'
    else:
        how = 'given'
    R = P[pd.Series(mask, index=P.index).astype(bool) & (P['gate'] > 0)]
    overrides = overrides or {}
    out = {'rows': int(len(R)), 'how': how, 'confirmed': bool(confirmed),
           'from': str(R['time'].min()) if 'time' in R and len(R) else None,
           'to': str(R['time'].max()) if 'time' in R and len(R) else None, 'factors': {}}
    for f in std['factors']:
        fid, ov = f['id'], overrides.get(f['id'], {})
        if f['kind'] == 'event':
            out['factors'][fid] = {}
            continue
        if f['kind'] == 'change':
            d = {}
            for s in f['signals']:
                if s in ov.get('signals', {}):
                    d[s] = dict(ov['signals'][s])
                    continue
                if s not in R:
                    continue
                v = _sig_vals(P, s).fillna(0)
                dv = _delta(P, s, std['unit'].get('parallel'))
                dr = dv[R.index]
                dr = dr[dr > 0]
                th = f['threshold']
                thr = float(th['fixed']) if 'fixed' in th else (float(np.quantile(dr, th['quantile'])) if len(dr) else None)
                sc = float(np.median(np.abs(v[R.index]))) if len(R) else None
                d[s] = {'thr': thr, 'scale': sc if sc else None}
            out['factors'][fid] = {'signals': d}
            continue
        s = f['signal']
        scope = f.get('scope', 'global')
        if 'value' in ov:
            out['factors'][fid] = {'scope': 'global', 'values': {'*': float(ov['value'])}, 'n': {}}
            continue
        if s not in R:
            out['factors'][fid] = {'scope': scope, 'values': {}, 'n': {}}
            continue
        x = _fvals(P, f).loc[R.index]
        vals = {'*': _stat(x, f)}
        ns = {'*': int(x.notna().sum())}
        if scope != 'global':
            keys = _scope_keys(R, scope)
            for key, xx in x.groupby(keys):
                if xx.notna().sum() >= MIN_ROWS:
                    vals[key] = _stat(xx, f)
                    ns[key] = int(xx.notna().sum())
            if scope == 'context':
                for key, xx in x.groupby(R['consumable'].astype(str)):
                    if xx.notna().sum() >= MIN_ROWS:
                        vals.setdefault(key, _stat(xx, f))
        out['factors'][fid] = {'scope': scope, 'values': vals, 'n': ns}
    out['hash'] = hashlib.sha256(json.dumps(out, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return out


def _lookup(P, rf):
    vals = rf.get('values', {})
    g = vals.get('*')
    scope = rf.get('scope', 'global')
    if scope == 'global' or len(vals) <= 1:
        return pd.Series(g, index=P.index, dtype=float)
    keys = _scope_keys(P, scope)
    v = keys.map(vals)
    if scope == 'context':
        v = v.fillna(P['consumable'].astype(str).map(vals))
    return v.fillna(g).astype(float)


# ───────────────────────── 2. 인자 누적 (단위 곱하기 전)
def factors(P: pd.DataFrame, std: dict, ref: dict) -> pd.DataFrame:
    F = pd.DataFrame(index=P.index)
    gate, dt = P['gate'].to_numpy(float), P['dt'].to_numpy(float)
    for f in std['factors']:
        fid, k = f['id'], f['kind']
        rf = ref['factors'].get(fid, {})
        if k == 'change':
            acc = np.zeros(len(P))
            for s, d in rf.get('signals', {}).items():
                if s not in P or not d.get('thr') or not d.get('scale'):
                    continue
                dv = _delta(P, s, std['unit'].get('parallel')).to_numpy(float)
                acc += np.where(dv > d['thr'], dv / d['scale'], 0)
            F[fid] = acc * gate
            continue
        s = f.get('signal')
        if s not in P:
            F[fid] = 0.0
            continue
        if k == 'event':
            F[fid] = _sig_vals(P, s).fillna(0).to_numpy(float) * dt * gate
            continue
        x = _fvals(P, f).fillna(0).to_numpy(float)
        th = _lookup(P, rf).to_numpy(float)
        ok = np.isfinite(th) & (np.abs(th) > 0)
        th = np.where(ok, th, 1.0)
        if k == 'base':
            v = np.where(ok, np.maximum(np.abs(x) / np.abs(th), f.get('floor', 0.0)), 0)
        elif k == 'excess':
            v = np.where(ok & (x > th), (x - th) / np.abs(th), 0)
        else:  # deficit
            v = np.where(ok & (x < th), (th - x) / np.abs(th), 0)
        if 'valid' in f:
            a = _sig_vals(P, f['valid']['signal'])
            if a.notna().any():
                lo, hi = f['valid']['between']
                a = a.fillna(lo)          # 나이 값이 빈 행은 신선한 것으로 본다
                v = np.where((a >= lo) & (a <= hi), v, 0)
        F[fid] = v * dt * gate
    return F


# ───────────────────────── 3. 단위 역산
def units(F: pd.DataFrame, P: pd.DataFrame, std: dict, q: dict, ref_mask=None, fixed: dict | None = None) -> dict:
    """가중치(목표 기여 비율)가 기준 구간에서 맞도록 단위 상수를 역산한다.
    신호가 없거나 전량 0 → 미수집(단위 0, 가중치 재배분). 기준 구간에 한 번도 안 생긴 인자 → 기본 배수."""
    if fixed:
        return {'units': dict(fixed), 'effective_weights': None, 'uncollected': [], 'uncalibrated': [], 'how': 'fixed'}
    R = F if ref_mask is None else F[pd.Series(ref_mask, index=F.index).astype(bool)]
    expo = float((P.loc[R.index, 'dt'] * P.loc[R.index, 'gate']).sum()) or 1.0
    S = R.sum()
    dead = []
    for f in std['factors']:
        sigs = f.get('signals') or [f['signal']]
        if all(q.get(s, {}).get('status') in ('missing', 'dead') for s in sigs):
            dead.append(f['id'])
    live = [f for f in std['factors'] if f['id'] not in dead and S.get(f['id'], 0) > 0]
    wsum = sum(f['weight'] for f in live) or 1.0
    u, eff = {}, {}
    for f in live:
        eff[f['id']] = round(100 * f['weight'] / wsum, 2)
        u[f['id']] = (f['weight'] / wsum) / float(S[f['id']])
    base_rate = u.get('base', 0) * float(S.get('base', 0)) / expo
    uncal = []
    for f in std['factors']:
        if f['id'] in dead:
            u[f['id']] = 0.0
        elif f['id'] not in u:
            u[f['id']] = float(f.get('uncalibrated_multiplier', 10)) * base_rate
            uncal.append(f['id'])
    return {'units': u, 'effective_weights': eff, 'uncollected': dead, 'uncalibrated': uncal, 'how': 'reference'}


def _mode(std, name, cid, breakage_ids):
    b = (std.get('modes') or {}).get('breakage')
    if not b:
        return 'wear'
    if str(cid) in {str(x) for x in (breakage_ids or [])}:
        return 'breakage'
    name = name or ''
    if b.get('name_regex') and re.search(b['name_regex'], name):
        return 'breakage'
    if b.get('drill_regex'):
        m = re.search(b['drill_regex'], name)
        d = next((g for g in (m.groups() if m else ()) if g), None)   # «8.5DR» · «DR 4.2» 둘 다
        try:
            if d is not None and float(d) < b.get('drill_below_mm', 6.0):
                return 'breakage'
        except ValueError:
            pass
    return 'wear'


def _group(std, name):
    for g in std.get('groups', []):
        if re.search(g['regex'], name or ''):
            return g['id']
    return 'ETC' if std.get('groups') else None


# ───────────────────────── 4. 원장
def ledger(P: pd.DataFrame, F: pd.DataFrame, U: dict, std: dict, replacements=None, life=None, anchor=None,
           weekly_hours=None, breakage_ids=None) -> dict:
    life_spec = std['life']
    L = float(life or life_spec['default'])
    anchor = anchor if anchor is not None else life_spec.get('anchor', 'set')
    wh = float(weekly_hours or life_spec.get('weekly_hours') or 168)
    u = U['units']
    raw = sum(F[k].to_numpy(float) * u.get(k, 0.0) for k in F.columns)
    W = pd.DataFrame({k: F[k] * u.get(k, 0.0) for k in F.columns}, index=F.index)
    W['raw'] = raw
    time_basis = std['unit']['basis'] == 'time'
    reps = {}
    for r in replacements or []:
        if r.get('kind', 'replacement') in std.get('reset', {}).get('on', ['replacement']):
            at = pd.to_datetime(r.get('at'), errors='coerce')
            if pd.notna(at):
                reps.setdefault(str(r['consumable']), []).append((at, r.get('kind', 'replacement'), r.get('note', '')))
    levels = sorted(std['levels'], key=lambda x: -x['at'])
    order_at = std.get('order_at', 70)
    out = {}
    for seg, Ps in P.groupby('segment', sort=False):
        G = Ps[Ps['gate'] > 0]
        if not len(G):
            continue
        WG = W.loc[G.index]
        by = WG.groupby(G['consumable'].astype(str))
        tot = by.sum()
        cnt = G.groupby(G['consumable'].astype(str))['dt'].sum()
        # 순차(한 번에 하나: MCT 공구) → 노출 = 설비 가동 합. 동시(존·건·스테이션) → 소모품 한 개의 평균 노출
        expo_units = float(cnt.mean()) if std['unit'].get('parallel') else float(G['dt'].sum())
        exposure = expo_units / 3600.0 if time_basis else expo_units
        names = G['consumable_name'].astype(str).groupby(G['consumable'].astype(str)).agg(
            lambda s: next((x for x in s if x and x != 'nan'), '')) if 'consumable_name' in G else {}
        full = tot['raw']
        n = len(full)
        mean_raw = float(full.sum() / n) if n else 0.0
        if anchor == 'set':
            a_raw, a_label = float(full.sum()), '세트 전체'
        elif anchor == 'mean':
            a_raw, a_label = mean_raw, f'평균 {std["consumable"]["name"]} ({n}개 기준)'
        else:
            a_raw = float(full.get(str(anchor), 0.0))
            a_label = f'{std["consumable"]["name"]} {anchor}'
            if a_raw <= 0:
                a_raw, a_label, anchor = float(full.sum()), '세트 전체 (지정 기준이 이 구간에 없음)', 'set'
        life_expo = L * wh / 7.0 if life_spec['unit'] == 'days' else L
        k = 100.0 * exposure / (life_expo * a_raw) if a_raw > 0 and life_expo > 0 else 0.0
        if time_basis and 'time' in G:
            span = (G['time'].max().normalize() - G['time'].min().normalize()).days + 1
            mul = (L / span) if life_spec['unit'] == 'days' and span > 0 else (life_expo / exposure if exposure else 0)
        else:
            span = None
            mul = life_expo / exposure if exposure else 0.0
        rows = []
        for cid in full.index:
            t = tot.loc[cid]
            nm = names.get(cid, '') if len(names) else ''
            counted = float(t['raw'])
            since = None
            if cid in reps and 'time' in G:
                gi = G.index[G['consumable'].astype(str) == cid]
                last = G.loc[gi, 'time'].max()
                done = [x for x in reps[cid] if x[0] <= last]
                if done:
                    at, kind, note = max(done)
                    keep = gi[G.loc[gi, 'time'] >= at]
                    counted = float(WG.loc[keep, 'raw'].sum())
                    since = {'at': str(at), 'kind': kind, 'note': note}
            wear = k * counted
            lv = next((x['name'] for x in levels if wear >= x['at']), '정상')
            mode = _mode(std, nm, cid, breakage_ids)
            fac = {f: float(t[f]) for f in F.columns}
            fsum = sum(fac.values()) or 1.0
            row = {'consumable': cid, 'name': nm, 'group': _group(std, nm), 'mode': mode,
                   'exposure': round(float(cnt[cid]) / (3600.0 if time_basis else 1.0), 4),
                   'raw': counted, 'raw_full': float(t['raw']), 'share': round(100 * float(t['raw']) / (full.sum() or 1), 3),
                   'wear': round(wear, 3), 'level': lv, 'order': bool(wear >= order_at),
                   'intensity': round(float(t['raw']) / mean_raw, 3) if mean_raw > 0 else None,
                   'life_conversion': round(L * a_raw / float(t['raw']), 2) if t['raw'] > 0 else None,
                   'projection': round(k * float(t['raw']) * mul, 3) if mul else None,
                   'factor_share': {f: round(100 * v / fsum, 2) for f, v in fac.items()}, 'counted_from': since}
            if mode == 'breakage':
                b = std['modes']['breakage']
                row['stress'] = float(sum(fac.get(f, 0) for f in b['factors']))
            rows.append(row)
        rows.sort(key=lambda r: (-r['wear'], -(r['intensity'] or 0)))
        out[str(seg)] = {'exposure': round(exposure, 4), 'exposure_unit': 'hours' if time_basis else 'cycles',
                         'span_days': span, 'k': k, 'anchor': anchor, 'anchor_label': a_label, 'anchor_raw': a_raw,
                         'life': L, 'life_unit': life_spec['unit'], 'weekly_hours': wh if life_spec['unit'] == 'days' else None,
                         'horizon_multiplier': round(mul, 4) if mul else None,
                         'consumables': rows, 'over_mean': sum(1 for r in rows if (r['intensity'] or 0) > 1.0)}
    return out


# ───────────────────────── 5. 조건 정규화 추세
def trends(P: pd.DataFrame, std: dict, q: dict) -> list:
    out = []
    G = P[P['gate'] > 0]
    has_time = 'time' in G
    for t in std.get('trends', []):
        s = t['signal']
        if q.get(s, {}).get('status') not in ('ok', 'weak') or s not in G:
            out.append({'signal': s, 'status': 'not_collected', 'meaning': t['meaning'], 'consumables': []})
            continue
        y = _sig_vals(G, s)
        keys = [G['consumable'].astype(str)]
        names = ['consumable']
        for c, b in (t.get('condition') or {}).items():
            if c not in G:
                continue
            v = G[c]
            if b:
                v = (_sig_vals(G, c) / b).round() * b
            keys.append(v.astype(str))
            names.append(c)
        D = pd.DataFrame({f'k{i}': k for i, k in enumerate(keys)})
        D['y'] = y
        D['period'] = G['period']
        D = D[D['y'].notna()]
        agg = D.groupby([f'k{i}' for i in range(len(keys))] + ['period'])['y'].agg(['mean', 'size']).reset_index()
        agg = agg[agg['size'] >= t.get('min_per_period', 30)]
        if has_time:
            d0 = pd.to_datetime(agg['period'])
            agg['x'] = (d0 - d0.min()).dt.days.astype(float) if len(agg) else []
            per = 7.0
            unit = '%/주'
        else:
            agg['x'] = agg['period'].str[1:].astype(float) if len(agg) else []
            per = 1000.0 / float(std['unit'].get('period_cycles', 500))
            unit = '%/1000회'
        res = []
        for key, g in agg.groupby([f'k{i}' for i in range(len(keys))]):
            if g['x'].nunique() < t.get('min_periods', 4):
                continue
            base = float(np.average(g['mean'], weights=g['size']))
            if base == 0:
                continue
            sl = np.polyfit(g['x'].to_numpy(float), g['mean'].to_numpy(float), 1, w=np.sqrt(g['size'].to_numpy(float)))[0]
            key = key if isinstance(key, tuple) else (key,)
            res.append({'consumable': key[0], 'group': dict(zip(names[1:], key[1:])), 'periods': int(g['x'].nunique()),
                        'rows': int(g['size'].sum()), 'base': base, 'pct': float(100 * sl * per / abs(base))})
        byc = {}
        for r in res:
            a = byc.setdefault(r['consumable'], [0.0, 0, 0])
            a[0] += r['pct'] * r['rows']
            a[1] += r['rows']
            a[2] += 1
        flag = t.get('flag_pct_per_week', 1.0)
        rows = []
        for c, (sw, n, g) in byc.items():
            pct = sw / n
            bad = pct >= flag if t['bad'] == 'up' else pct <= -flag
            rows.append({'consumable': c, 'pct': round(pct, 3), 'rows': n, 'groups': g, 'flag': bool(bad)})
        rows.sort(key=lambda r: -(r['pct'] if t['bad'] == 'up' else -r['pct']))
        out.append({'signal': s, 'bad': t['bad'], 'unit': unit, 'status': 'ok' if rows else 'not_enough_data',
                    'meaning': t['meaning'], 'consumables': rows, 'detail': sorted(res, key=lambda r: -abs(r['pct']))[:50]})
    return out


# ───────────────────────── 6. 즉시 이벤트 + 기준 구간 경보율
def instant_events(P: pd.DataFrame, std: dict, ref: dict, ref_mask=None, limit=200) -> dict:
    G = P[P['gate'] > 0]
    ev, rates = [], {}
    for f in std['factors']:
        r = f.get('instant_ratio')
        if r is None or f['kind'] != 'excess' or f['signal'] not in G:
            continue
        x = _fvals(P, f).loc[G.index]
        th = _lookup(G, ref['factors'].get(f['id'], {}))
        ratio = (x - th) / th.abs()
        hit = ratio >= r
        if 'valid' in f and f['valid']['signal'] in G:
            lo, hi = f['valid']['between']
            a = _sig_vals(G, f['valid']['signal']).fillna(lo)
            hit &= (a >= lo) & (a <= hi)
        if ref_mask is not None:
            m = pd.Series(ref_mask, index=P.index).loc[G.index].astype(bool)
            Hr = hit[m]
            unit_rate = float(Hr.mean()) if len(Hr) else None
            per = G.loc[m].groupby([G.loc[m, 'consumable'].astype(str), G.loc[m, 'period']]).size()
            hp = Hr.groupby([G.loc[m, 'consumable'].astype(str), G.loc[m, 'period']]).any()
            period_rate = float(hp.mean()) if len(per) else None
            budget = std.get('alarm_budget', 0.05)
            use = period_rate if std['unit']['basis'] == 'time' else unit_rate
            # 예산을 맞추려면 즉시 경보 배수를 얼마로 올려야 하나 — 제안만 한다 (승인 후 반영)
            rr = ratio[m].where(np.isfinite(ratio[m]))
            if std['unit']['basis'] == 'time':
                mx = rr.groupby([G.loc[m, 'consumable'].astype(str), G.loc[m, 'period']]).max().dropna()
            else:
                mx = rr.dropna()
            need = float(np.quantile(mx, 1 - budget)) if len(mx) else None
            rates[f['id']] = {'per_unit': unit_rate, 'per_consumable_period': period_rate, 'budget': budget,
                              'within_budget': None if use is None else bool(use <= budget),
                              'basis': 'per_consumable_period' if std['unit']['basis'] == 'time' else 'per_unit',
                              'instant_ratio': r,
                              'proposed_ratio': None if (use is None or use <= budget or need is None) else round(max(need, r), 3)}
        idx = hit[hit].index[-limit:]
        for i in idx:
            ev.append({'time': str(G.at[i, 'time']) if 'time' in G else None, 'consumable': str(G.at[i, 'consumable']),
                       'program': str(G.at[i, 'program']) if 'program' in G else None, 'factor': f['id'], 'label': f['label'],
                       'value': float(x.at[i]), 'threshold': float(th.at[i]), 'ratio': round(float(ratio.at[i]), 3)})
    ev.sort(key=lambda e: (e['time'] or '', e['consumable']), reverse=True)
    return {'events': ev[:limit], 'reference_rates': rates}


# ───────────────────────── 7. 경보 · 끄기
def alerts(L: dict, std: dict, q: dict, tr: list, inst: dict, last_time=None, now=None, max_stale_hours=24) -> list:
    out = []
    levels = sorted(std['levels'], key=lambda x: -x['at'])
    cname = std['consumable']['name']
    modes = {}
    for seg, S in L.items():
        for r in S['consumables']:
            modes[r['consumable']] = r['mode']
            for x in levels:
                if r['wear'] >= x['at']:
                    lvl = 'danger' if x['at'] >= 90 else 'warn'
                    out.append({'kind': 'wear', 'rule': f"wear{x['at']}", 'level': lvl, 'consumable': r['consumable'],
                                'title': f"{cname} {r['consumable']} {r['name']} — {x['name']}".strip(),
                                'body': f"마모율 {r['wear']:.1f}% (기준 {x['at']}%) · 기여도 {r['share']:.1f}%",
                                'evidence': f"기준 {S['anchor_label']} = {S['life']:g}{'일' if S['life_unit'] == 'days' else '회'} · 구간 {seg}"})
                    break
            if r['order'] and not any(a['consumable'] == r['consumable'] and a['rule'] == 'order' for a in out):
                out.append({'kind': 'order', 'rule': 'order', 'level': 'info', 'consumable': r['consumable'],
                            'title': f"{cname} {r['consumable']} — 발주 권고", 'body': f"마모율 {r['wear']:.1f}% ≥ {std.get('order_at', 70)}%",
                            'evidence': '교체 준비 전에 재고 확보'})
            iv = r['intensity'] or 0
            if iv >= std.get('intensity_warn', 2.0) and not any(a['consumable'] == r['consumable'] and a['kind'] == 'wear' for a in out):
                out.append({'kind': 'intensity', 'rule': 'intensity', 'level': 'warn', 'consumable': r['consumable'],
                            'title': f"{cname} {r['consumable']} — 사용강도 과다", 'body': f"평균의 {iv:.1f}배로 소모 중",
                            'evidence': '일괄 교체 주기 안에 먼저 닳는 소모품'})
    for t in tr:
        for r in t['consumables']:
            if r['flag']:
                out.append({'kind': 'trend', 'rule': f"trend:{t['signal']}", 'level': 'warn', 'consumable': r['consumable'],
                            'title': f"{cname} {r['consumable']} — 같은 조건 {t['signal']} {'상승' if t['bad'] == 'up' else '하락'}",
                            'body': f"{r['pct']:+.2f}{t['unit']} · 원인 후보: {t['meaning']} → 조사 등록 권장",
                            'evidence': f"조건 묶음 {r['groups']}개 · {r['rows']:,}행 (가중치 없는 관측값)"})
    grp = {}
    for e in inst['events']:                       # 소모품 + 인자 별로 묶는다 (최근 것 + 횟수)
        g = grp.setdefault((e['consumable'], e['factor']), dict(e, n=0))
        g['n'] += 1
    for (c, fid), e in list(grp.items())[:30]:
        brk = modes.get(c) == 'breakage'
        out.append({'kind': 'event', 'rule': f"event:{fid}", 'level': 'danger' if brk else 'warn', 'consumable': c,
                    'title': f"{cname} {c} — {e['label']}{' (파손형)' if brk else ''} {e['n']}회",
                    'body': f"최근 {e['time'] or ''} · 값 {e['value']:.3g} (임계 {e['threshold']:.3g}, +{100 * e['ratio']:.0f}%)",
                    'evidence': f"프로그램 {e['program']}" if e.get('program') else ''})
    for k, s in q.items():
        if s['required'] and s['status'] in ('missing', 'dead'):
            out.append({'kind': 'quality', 'rule': 'quality', 'level': 'danger', 'consumable': None,
                        'title': f'{k} — {"없음" if s["status"] == "missing" else "전량 0"}', 'body': s['meaning'], 'evidence': '필수 신호'})
        elif s['status'] in ('missing', 'dead') and any((f.get('signal') == k or k in f.get('signals', [])) for f in std['factors']):
            out.append({'kind': 'quality', 'rule': 'quality', 'level': 'info', 'consumable': None,
                        'title': f'{k} — 미수집', 'body': f"{s['meaning']} · 해당 인자는 빼고 가중치를 나머지에 재배분",
                        'evidence': '0 으로 세지 않음'})
    if last_time is not None and now is not None:
        h = (pd.Timestamp(now) - pd.Timestamp(last_time)).total_seconds() / 3600
        if h > max_stale_hours:
            out.append({'kind': 'freshness', 'rule': 'freshness', 'level': 'warn', 'consumable': None,
                        'title': f'데이터 지연 {h:.0f}시간', 'body': f'마지막 기록 {last_time}', 'evidence': '수집 확인'})
    order = {'danger': 0, 'warn': 1, 'info': 2}
    out.sort(key=lambda a: order.get(a['level'], 3))
    return out


def mute_key(consumable, rule) -> str:
    return f"{'-' if consumable is None else consumable}|{rule or ''}"


def apply_mutes(items: list, mutes: list, now=None) -> list:
    """끄기: «소모품 + 규칙» 단위 · 기한이 지나면 다시 · 끌 때보다 단계가 오르면 다시 뜬다."""
    now = pd.Timestamp(now or datetime.now())
    live = {}
    for m in mutes or []:
        until = m.get('until')
        if until and pd.Timestamp(until) < now:
            continue
        live[mute_key(m.get('consumable'), m.get('rule'))] = m
    keep = []
    for a in items:
        m = live.get(mute_key(a.get('consumable'), a.get('rule')))
        if not m or MUTE_LV.get(a.get('level'), 0) > MUTE_LV.get(m.get('level'), 0):
            keep.append(a)
    return keep


# ───────────────────────── 8. 정답 없이 모델 비교
def _spearman(a, b):
    a, b = pd.Series(a).rank(), pd.Series(b).rank()
    if a.std() == 0 or b.std() == 0 or len(a) < 3:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def consistency(P, F, U) -> dict:
    """내부 일관성 · 순위 안정성 — 정답(교체 이력) 없이 잴 수 있는 것"""
    G = P[P['gate'] > 0]
    raw = sum(F.loc[G.index, k] * U['units'].get(k, 0.0) for k in F.columns)
    D = pd.DataFrame({'c': G['consumable'].astype(str), 'p': G['period'], 'raw': raw, 'dt': G['dt']})
    per = D.groupby(['c', 'p']).agg(raw=('raw', 'sum'), dt=('dt', 'sum')).reset_index()
    per = per[per['dt'] > 0]
    per['rate'] = per['raw'] / per['dt']
    cv = per.groupby('c')['rate'].agg(lambda s: float(s.std() / s.mean()) if len(s) >= 3 and s.mean() > 0 else np.nan).dropna()
    periods = sorted(per['p'].unique())
    cum = per.pivot_table(index='c', columns='p', values='raw', aggfunc='sum').reindex(columns=periods).fillna(0).cumsum(axis=1)
    rs = [_spearman(cum[periods[i - 1]], cum[periods[i]]) for i in range(1, len(periods))]
    rs = [r for r in rs if r is not None]
    return {'cv_median': round(float(cv.median()), 4) if len(cv) else None, 'cv_n': int(len(cv)),
            'rank_stability': round(float(np.mean(rs)), 4) if rs else None, 'periods': len(periods)}


def physical(L: dict, proxy: dict) -> float | None:
    """물리 정합 — 소모품별 사용강도와 물리 대리값(예: 지름×회전수)의 순위상관. 양수여야 맞다."""
    a, b = [], []
    for S in L.values():
        for r in S['consumables']:
            if r['consumable'] in proxy and r['exposure'] > 0:
                a.append(r['raw_full'] / r['exposure'])
                b.append(proxy[r['consumable']])
    return _spearman(a, b)


def compare(P, std, q, ref_mask, variants: dict, proxy: dict | None = None) -> dict:
    """variants: {'이름': 기준서 변형}  예) 임계 범위 global ↔ consumable"""
    out = {}
    for name, sv in variants.items():
        ref = reference(P, sv, ref_mask)
        F = factors(P, sv, ref)
        U = units(F, P, sv, q, ref_mask)
        L = ledger(P, F, U, sv)
        out[name] = dict(consistency(P, F, U), physical=physical(L, proxy) if proxy else None)
    return out


# ───────────────────────── 전체 실행
def run(df: pd.DataFrame, standard, columns=None, ref_mask=None, ref_until=None, ref_confirmed=False, overrides=None,
        fixed_units=None, replacements=None, life=None, anchor=None, weekly_hours=None, breakage_ids=None,
        mutes=None, now=None, with_trends=True) -> dict:
    std = ps.load(standard) if isinstance(standard, str) else standard
    ps.validate(std)
    df = df.reset_index(drop=True)
    mapping = ps.resolve(df, std, columns)
    P = ps.prepare(df, std, mapping)
    q = ps.quality(P, std, mapping)
    if ref_mask is not None:          # 원본 행 순서 기준 → P 순서로
        ref_mask = pd.Series(np.asarray(ref_mask, dtype=bool), index=df.index).loc[P.index].to_numpy()
    elif ref_until is not None and 'time' in P:
        ref_mask = (P['time'] <= pd.Timestamp(ref_until)).to_numpy()
    if ref_mask is None:
        ref_mask = (P['order'] <= P['order'].quantile(0.3)).to_numpy()
        how = 'first_30pct'
    else:
        how = 'given'
    ref = reference(P, std, ref_mask, ref_confirmed, overrides)
    ref['how'] = how
    F = factors(P, std, ref)
    U = units(F, P, std, q, ref_mask, fixed_units)
    L = ledger(P, F, U, std, replacements, life, anchor, weekly_hours, breakage_ids)
    tr = trends(P, std, q) if with_trends else []
    inst = instant_events(P, std, ref, ref_mask)
    last = P['time'].max() if 'time' in P and len(P) else None
    al = alerts(L, std, q, tr, inst, last, now)
    shown = apply_mutes(al, mutes, now) if mutes else al
    notes = []
    if not ref['confirmed']:
        notes.append('기준 구간을 사람이 확인하지 않았다 — 앞부분을 임시로 썼다 (확인 필요)')
    if std['status'] == 'initial':
        notes.append('초기 기준서 — 가중치·수명은 현장 교체·정비 이력으로 보정 전이다')
    notes.append('예상 수명·기준일 예상은 환산값이다 (소모품 내구성이 같다는 전제). 마모율은 기록이고 예상과 섞지 않는다')
    for fid, rr in inst['reference_rates'].items():
        if rr.get('within_budget') is False:
            notes.append(f"즉시 경보({fid})가 기준 구간에서 예산 {rr['budget']:.0%} 를 넘는다 "
                         f"({rr['per_consumable_period' if rr['basis'] == 'per_consumable_period' else 'per_unit']:.1%}) — "
                         f"배수 {rr['instant_ratio']} → {rr['proposed_ratio']} 제안 (승인 후 반영)")
    for k, s in q.items():
        if s.get('confirm'):
            notes.append(f"{k} ← {s['columns']} 는 이름 유사도로 찾았다 — 확인 필요")
    return {'standard': {'id': std['id'], 'process': std['process'], 'version': std['version'], 'status': std['status'],
                         'fingerprint': ps.fingerprint(std)},
            'mapping': {k: v['columns'] for k, v in mapping.items() if v['columns']}, 'quality': q,
            'reference': ref, 'units': U, 'gated_rows': int((P['gate'] > 0).sum()), 'rows': int(len(P)),
            'segments': L, 'trends': tr, 'events': inst['events'][:50], 'reference_event_rates': inst['reference_rates'],
            'alerts': shown, 'muted': len(al) - len(shown), 'consistency': consistency(P, F, U),
            'last_time': None if last is None else str(last), 'notes': notes}


def md(r: dict, top: int = 10) -> str:
    s = r['standard']
    L = [f"# {s['process']} 소모품 원장 ({s['id']} v{s['version']} · {s['status']})", '',
         f"- 판정 단위 {r['gated_rows']:,} / 전체 {r['rows']:,}  · 기준 구간 {r['reference']['rows']:,}행 "
         f"({'확인됨' if r['reference']['confirmed'] else '확인 필요'}) · 해시 {r['reference']['hash']}"]
    ew = r['units'].get('effective_weights')
    if ew:
        L.append('- 실효 가중치 ' + ' · '.join(f'{k} {v:g}%' for k, v in ew.items()))
    if r['units'].get('uncollected'):
        L.append('- 미수집 인자 ' + ', '.join(r['units']['uncollected']))
    for seg, S in r['segments'].items():
        L += ['', f"## 구간 {seg} — 노출 {S['exposure']:g} {'시간' if S['exposure_unit'] == 'hours' else '회'} · 기준 {S['anchor_label']} = {S['life']:g}{'일' if S['life_unit'] == 'days' else '회'}",
              '', '| 소모품 | 이름 | 형 | 마모율 | 단계 | 사용강도 | 기여도 |', '|---|---|---|---:|---|---:|---:|']
        for c in S['consumables'][:top]:
            L.append(f"| {c['consumable']} | {c['name'][:18]} | {'파손' if c['mode'] == 'breakage' else '마모'} | {c['wear']:.1f}% | {c['level']} | "
                     f"{(c['intensity'] or 0):.2f} | {c['share']:.1f}% |")
    for t in r['trends']:
        fl = [c for c in t['consumables'] if c['flag']]
        L.append(f"\n- 추세 {t['signal']} ({t['status']}): {len(fl)}개 표시 — {t['meaning']}")
    L.append(f"\n- 경보 {len(r['alerts'])}건 (끈 것 {r['muted']}건)")
    for n in r['notes']:
        L.append(f'- ※ {n}')
    return '\n'.join(L)
