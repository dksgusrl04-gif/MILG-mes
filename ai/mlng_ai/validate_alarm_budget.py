"""오경보 예산 감시 재현 시험 — 기업 점수 시험(validate_company_online)과 같은 분할 · 같은 모델로,
«검증 구간 임계값을 그대로 쓰기» 와 «보장 범위 + 감시 + 재보정 제안» 을 시험 구간 순서대로 비교한다.

가정 (보고서에 그대로 적는다)
  - 시험 구간의 작업은 원본 순서대로 들어오고, 정상 작업은 검사로 곧바로 «정상» 이 확인된다고 본다.
  - 재보정 제안은 나오는 즉시 승인된다고 본다 (실제로는 사람이 승인).
  - 공개 데이터 재현이며 현장 실증이 아니다. 운영 모델 · 위젯 · 임계값은 바꾸지 않는다.
사용: python -m mlng_ai.validate_alarm_budget --nasa <mill.mat> --arc-features <p1..p4.csv 폴더> [--out reports/alarm-budget]
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .alarm_budget import AlarmBudget, calibrate, guarantee, min_normals
from .company_adapt import CompanyEngine
from .evaluate_processes import metrics
from .local_inputs import LocalScaler
from .model import CumulativeModel
from .strict_evaluation import threshold_on_validation

ALPHA = 0.05


def _rates(y, alert):
    y, alert = np.asarray(y, int), np.asarray(alert, bool)
    neg, pos = (y == 0).sum(), (y == 1).sum()
    return {'normals': int(neg), 'defects': int(pos),
            'false_alarm_rate': float(alert[y == 0].mean()) if neg else None,
            'recall': float(alert[y == 1].mean()) if pos else None}


def replay(y_val, s_val, y_test, s_test, alpha=ALPHA, window=50):
    """시험 구간을 순서대로 흘리며: 초과 감지 → 최근 확인 정상으로 재보정 제안 → (승인 가정) 적용 → 새 감시 시작"""
    static_thr = threshold_on_validation(y_val, s_val, alpha)
    cal = calibrate(s_val[y_val == 0], alpha)
    guard = AlarmBudget(cal['threshold'], cal['false_alarm_bound'], window=window)
    thr, events = cal['threshold'], []
    alerts = np.zeros(len(s_test), bool)
    first_detect = None
    for i, (y, s) in enumerate(zip(y_test, s_test)):
        alerts[i] = s > thr
        if y == 0:
            guard.observe(s, alerts[i])
            if guard.status() == 'EXCEEDED':
                first_detect = first_detect or sum(1 for v in y_test[:i + 1] if v == 0)
                p = guard.proposal(alpha)
                if p:
                    events.append({'row': i + 1, 'threshold': p['threshold'], 'bound': p['false_alarm_bound']})
                    thr = p['threshold']
                    guard = AlarmBudget(thr, p['false_alarm_bound'], window=window)
    static = s_test > static_thr
    out = {'validation_normals': int((y_val == 0).sum()), 'static_threshold': static_thr,
           'static_validation_bound': guarantee(s_val[y_val == 0], static_thr)['false_alarm_bound'],
           'calibrated': cal, 'static_test': _rates(y_test, static), 'budget_test': _rates(y_test, alerts),
           'first_detection_after_normals': first_detect, 'recalibrations': events, 'final_guard': guard.summary()}
    if events:
        tail = slice(events[0]['row'], None)
        out['after_first_recalibration'] = {'static': _rates(y_test[tail], static[tail]), 'budget': _rates(y_test[tail], alerts[tail])}
    return out


def null_false_triggers(budget=ALPHA, n=600, runs=2000, seed=0):
    """조건이 그대로일 때(정상 오경보율 = 예산) 감시가 잘못 울리는 비율"""
    rng = np.random.default_rng(seed)
    hit = 0
    for _ in range(runs):
        g = AlarmBudget(0.0, budget)
        for a in rng.random(n) < budget:
            g.observe(1.0 if a else -1.0)
            if g.status() == 'EXCEEDED':
                hit += 1
                break
    return {'budget': budget, 'confirmed_normals_per_run': n, 'runs': runs, 'false_trigger_rate': hit / runs}


def arc_features(folder):
    frames = [pd.read_csv(p) for p in sorted(Path(folder).glob('p*.csv'))]
    if not frames:
        raise ValueError('No arc feature files')
    d = pd.concat(frames, ignore_index=True)
    d['domain'] = d['domain'].astype(str)
    return d


def evaluate(frame, name):
    columns = [c for c in frame if c not in ('domain', 'group', 'y')]
    d = frame.loc[np.isfinite(frame[columns].to_numpy(float)).all(1)].reset_index(drop=True)
    y = d.y.to_numpy(int)
    folds = []
    for domain in sorted(d.domain.unique()):
        src, target = d.domain.ne(domain).to_numpy(), d.domain.eq(domain).to_numpy()
        groups = list(dict.fromkeys(d.loc[target, 'group']))
        if len(groups) < 5:
            folds.append({'domain': domain, 'skipped': 'fewer than five groups'})
            continue
        a, b = int(len(groups) * .6), int(len(groups) * .8)
        tr, va, te = [target & d.group.isin(g).to_numpy() for g in (groups[:a], groups[a:b], groups[b:])]
        if any(len(np.unique(y[m])) != 2 for m in (tr, va, te)):
            folds.append({'domain': domain, 'skipped': 'split lacks both outcomes'})
            continue
        ss = LocalScaler(True).fit(d.loc[src, columns])
        ts = LocalScaler(True).fit(d.loc[tr, ss.cols])
        base = CumulativeModel(ss.names, tau_beta=.3, tau_delta=1.)
        batches = []
        for ds in sorted(d.loc[src, 'domain'].unique()):
            m = src & d.domain.eq(ds).to_numpy()
            base.add_process(ds, (y[m].sum() + .5) / (m.sum() + 1))
            batches.append((ds, ss.transform(d.loc[m]), y[m], np.ones(m.sum())))
        base.update(batches, lam=1., weight_cap=1e9, iters=50)
        xtr, xv, xt = [ts.transform(d.loc[m]) for m in (tr, va, te)]
        model = CompanyEngine.build(base, xtr, y[tr])
        methods = {'online': (model.predict_online(xv)['risk_score'], model.predict_online(xt)['risk_score']),
                   'existing_probability': (model.prob(xv), model.prob(xt)),
                   'deviation_rule': (np.abs(xv).max(1), np.abs(xt).max(1))}
        fold = {'domain': domain, 'methods': {}}
        for k, (sv, st) in methods.items():
            if (y[va] == 0).sum() < min_normals(ALPHA):
                fold['methods'][k] = {'skipped': f'validation normals < {min_normals(ALPHA)}'}
                continue
            fold['methods'][k] = replay(y[va], np.asarray(sv), y[te], np.asarray(st))
            fold['methods'][k]['test_auc'] = metrics(y[te], st, float(np.median(st)))['auc']
        folds.append(fold)
        print(name, domain, flush=True)
    return {'dataset': name, 'folds': folds}


def _pct(v):
    return '-' if v is None else f'{v:.1%}'


def main():
    from .validate_company_online import nasa
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--nasa', required=True)
    p.add_argument('--arc-features', required=True)
    p.add_argument('--out', default='reports/alarm-budget')
    a = p.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    report = {'alpha': ALPHA, 'production_modified': False, 'independent_field_validation': False,
              'assumptions': ['test rows replayed in source order', 'normal outcomes confirmed immediately',
                              'recalibration proposal approved immediately'],
              'null_check': null_false_triggers(), 'datasets': [evaluate(nasa(a.nasa), 'nasa_milling'), evaluate(arc_features(a.arc_features), 'arc_welding')]}
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, default=float), encoding='utf-8')
    L = ['# 오경보 예산 감시 재현 시험', '', f"예산 {ALPHA:.0%} · 공개 데이터 재현 (현장 실증 아님) · 운영 모델 변경 없음", '',
         f"조건이 그대로일 때 잘못 울린 비율: {report['null_check']['false_trigger_rate']:.1%} (정상 확인 {report['null_check']['confirmed_normals_per_run']}건 × {report['null_check']['runs']}회)", '',
         '| 데이터 / 조건 | 점수 | 검증 임계값 그대로: 시험 오경보 · 검출 | 감시 | 첫 감지까지 정상 확인 수 | 재보정 횟수 | 첫 재보정 이후 오경보 (그대로 → 감시 적용) | 첫 재보정 이후 검출 (그대로 → 감시 적용) |',
         '|---|---|---|---|---:|---:|---|---|']
    for ds in report['datasets']:
        for f in ds['folds']:
            for k, r in f.get('methods', {}).items():
                if 'skipped' in r:
                    continue
                st, bt, af = r['static_test'], r['budget_test'], r.get('after_first_recalibration')
                L.append(f"| {ds['dataset']} / {f['domain']} | {k} | {_pct(st['false_alarm_rate'])} · {_pct(st['recall'])} | {'초과 감지' if r['first_detection_after_normals'] else '정상 범위'} | {r['first_detection_after_normals'] or '-'} | {len(r['recalibrations'])} | "
                         + (f"{_pct(af['static']['false_alarm_rate'])} → {_pct(af['budget']['false_alarm_rate'])} | {_pct(af['static']['recall'])} → {_pct(af['budget']['recall'])} |" if af else '- | - |'))
    (out / 'report.md').write_text('\n'.join(L) + '\n', encoding='utf-8')
    print('\n'.join(L))


if __name__ == '__main__':
    main()
