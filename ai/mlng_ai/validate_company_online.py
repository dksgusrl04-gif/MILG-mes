"""Frozen online-score threshold evaluation. Writes candidates, never activates.

Public experiments are domain proxies, not actual customer companies. Old test
data may have been inspected before; this is not a new blind field validation.
"""
import argparse
import hashlib
import json
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.io import loadmat
from threadpoolctl import threadpool_limits
from .company_adapt import CompanyEngine
from .local_inputs import LocalScaler
from .model import CumulativeModel
from .evaluate_processes import metrics
from .strict_evaluation import threshold_on_validation

POLICY = dict(min_auc=.75, min_recall=.5, max_fpr=.10, calibration_fpr=.05,
              min_positives=5, min_normals=20, auc_regression_tolerance=.01,
              recall_regression_tolerance=.05)


def source_manifest(nasa_path, arc_directory):
    files = [Path(nasa_path), *sorted(Path(arc_directory).glob('welding_data_part*of4.csv'))]
    result = []
    for path in files:
        with path.open('rb') as stream:
            sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        result.append({'file': path.name, 'bytes': path.stat().st_size, 'sha256': sha})
    return result


def nasa(path):
    rows = []
    for row in loadmat(path)['mill'][0]:
        # Only actual measured wear; no future interpolation of missing labels.
        vb = row['VB'].ravel()
        if not len(vb) or not np.isfinite(vb[0]):
            continue
        d = dict(domain=str(int(row['material'][0][0])), group=str(int(row['case'][0][0])),
                 y=int(vb[0] >= .2))
        for sensor in ('smcAC', 'smcDC', 'vib_table', 'vib_spindle', 'AE_table', 'AE_spindle'):
            signal = row[sensor].ravel().astype(float)
            signal = signal[len(signal)//4:3*len(signal)//4]
            d[sensor+'_rms'] = np.sqrt(np.mean(signal**2))
            d[sensor+'_std'] = np.std(signal)
            d[sensor+'_range'] = np.ptp(signal)
        rows.append(d)
    return pd.DataFrame(rows)


def arc(directory):
    frames = []
    for path in sorted(Path(directory).glob('welding_data_part*of4.csv')):
        print('Reading', path.name, flush=True)
        # Deterministic decimation, before looking at labels. Run IDs remain
        # intact for splitting; adjacent windows never cross a run boundary.
        offset = 0
        for chunk in pd.read_csv(path, chunksize=5000):
            keep = (np.arange(len(chunk))+offset) % 10 == 0
            offset += len(chunk)
            chunk = chunk.loc[keep & chunk.label.isin([0, 1])]
            if chunk.empty:
                continue
            I = chunk[[c for c in chunk if c.startswith('I_')]].to_numpy(float)
            V = chunk[[c for c in chunk if c.startswith('V_')]].to_numpy(float)
            d = {'domain': chunk.exp_id.astype(str).to_numpy(),
                 'group': (chunk.exp_id.astype(str)+'/'+chunk.welding_run_id.astype(str)).to_numpy(),
                 'y': chunk.label.eq(0).to_numpy(int)}
            for name, signal in [('current', I), ('voltage', V), ('power', I*V)]:
                d[name+'_mean'] = signal.mean(1)
                d[name+'_std'] = signal.std(1)
                d[name+'_max'] = signal.max(1)
                d[name+'_min'] = signal.min(1)
            frames.append(pd.DataFrame(d))
    if not frames:
        raise ValueError('No arc measurement files')
    return pd.concat(frames, ignore_index=True)


def evaluate(frame, name, out):
    columns = [c for c in frame if c not in ('domain', 'group', 'y')]
    valid = np.isfinite(frame[columns].to_numpy(float)).all(1)
    d = frame.loc[valid].reset_index(drop=True)
    result = dict(dataset=name, rows=len(d), invalid_rows=int((~valid).sum()), folds=[])
    for domain in sorted(d.domain.unique()):
        src = d.domain.ne(domain).to_numpy()
        target = d.domain.eq(domain).to_numpy()
        groups = list(dict.fromkeys(d.loc[target, 'group']))
        fold = dict(domain=domain, passed=False, groups=len(groups))
        result['folds'].append(fold)
        if len(groups) < 5:
            fold['reason'] = 'Fewer than five independent target groups'
            continue
        a, b = int(len(groups)*.6), int(len(groups)*.8)
        masks = [target & d.group.isin(g).to_numpy() for g in (groups[:a], groups[a:b], groups[b:])]
        y = d.y.to_numpy(int)
        fold['split'] = {key: {'groups': sorted(d.loc[m, 'group'].unique()), 'rows': int(m.sum()),
                              'positives': int(y[m].sum()), 'normals': int((1-y[m]).sum())}
                         for key, m in zip(('train', 'validation', 'test'), masks)}
        if any(len(np.unique(y[m])) != 2 for m in masks):
            fold['reason'] = 'Each split must contain both observed outcomes'
            continue
        tr, va, te = masks
        source_scaler = LocalScaler(True).fit(d.loc[src, columns])
        target_scaler = LocalScaler(True).fit(d.loc[tr, source_scaler.cols])
        if target_scaler.cols != source_scaler.cols:
            fold['reason'] = 'Target training sensor contract differs'
            continue
        base = CumulativeModel(source_scaler.names, tau_beta=.3, tau_delta=1.)
        batches = []
        for domain_src in sorted(d.loc[src, 'domain'].unique()):
            m = src & d.domain.eq(domain_src).to_numpy()
            base.add_process(domain_src, (y[m].sum()+.5)/(m.sum()+1))
            batches.append((domain_src, source_scaler.transform(d.loc[m]), y[m], np.ones(m.sum())))
        base.update(batches, lam=1., weight_cap=1e9, iters=50)
        xtr, xv, xt = [target_scaler.transform(d.loc[m]) for m in masks]
        model = CompanyEngine.build(base, xtr, y[tr])
        scores = {'online': (model.predict_online(xv)['risk_score'], model.predict_online(xt)['risk_score']),
                  'existing_probability': (model.prob(xv), model.prob(xt)),
                  'deviation_rule': (np.abs(xv).max(1), np.abs(xt).max(1))}
        fold['candidates'] = {}
        for method, (vscore, tscore) in scores.items():
            threshold = threshold_on_validation(y[va], vscore, POLICY['calibration_fpr'])
            fold['candidates'][method] = {'threshold': threshold,
                'validation': metrics(y[va], vscore, threshold), 'test': metrics(y[te], tscore, threshold)}
        # Record duplicates instead of making deployment claims from shared rows.
        fingerprints = pd.util.hash_pandas_object(d[target_scaler.cols], index=False)
        duplicate_count = sum(len(set(fingerprints[m1]) & set(fingerprints[m2]))
                              for m1, m2 in ((src, target), (tr, va), (tr, te), (va, te)))
        fold['cross_partition_duplicate_fingerprints'] = duplicate_count
        reasons = []
        for split in ('validation', 'test'):
            new = fold['candidates']['online'][split]
            old = fold['candidates']['existing_probability'][split]
            if new['positives'] < POLICY['min_positives'] or new['negatives'] < POLICY['min_normals']:
                reasons.append(split+': insufficient outcomes')
            if new['auc'] < POLICY['min_auc'] or new['recall'] < POLICY['min_recall'] or new['false_positive_rate'] > POLICY['max_fpr']:
                reasons.append(split+': absolute performance gate')
            if new['auc'] < old['auc']-POLICY['auc_regression_tolerance'] or new['recall'] < old['recall']-POLICY['recall_regression_tolerance']:
                reasons.append(split+': regression versus existing probability')
        if duplicate_count:
            reasons.append('overlapping feature rows across partitions')
        fold.update(passed=not reasons, reasons=reasons)
        # Research candidate only. Deployment also needs reviewed provenance,
        # raw input adapter and process-specific validation beyond this proxy.
        bundle = {'model': model.to_dict(), 'columns': target_scaler.cols,
                  'scaler': {'mean': target_scaler.mu.tolist(), 'std': target_scaler.sd.tolist(),
                             'median': target_scaler.median.tolist(), 'clip': target_scaler.clip, 'two_sided': True},
                  'score_type': 'company_blended_log_intensity_v1', 'evaluation': fold,
                  'research_only': True}
        dest = out / (name+'-'+str(domain).replace('/', '_')+'-candidate.json')
        dest.write_text(json.dumps(bundle, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
        print(name, domain, 'PASS' if fold['passed'] else 'HOLD', reasons, flush=True)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--nasa', required=True)
    p.add_argument('--arc', required=True)
    p.add_argument('--out', default='reports/company-online')
    args = p.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    report = dict(policy=POLICY, production_modified=False, reused_public_data=True,
                  independent_field_validation=False, datasets=[],
                  split_order='First appearance of whole groups in source; not verified wall-clock chronology',
                  sources=source_manifest(args.nasa, args.arc))
    with threadpool_limits(limits=2):
        for name, frame in [('nasa_milling', nasa(args.nasa)), ('arc_welding', arc(args.arc))]:
            report['datasets'].append(evaluate(frame, name, out))
    folds = [f for d in report['datasets'] for f in d['folds']]
    report['all_domains_passed'] = bool(folds) and all(f['passed'] for f in folds)
    report['passing_domains'] = sum(f['passed'] for f in folds)
    (out/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    lines = ['# Company online score threshold evaluation', '', 'Research replay; not new field validation. Production models unchanged.', '',
             '| Dataset / domain | AUC | Recall | FPR | Status |', '|---|---|---|---|---|']
    for d in report['datasets']:
        for f in d['folds']:
            m = f.get('candidates', {}).get('online', {}).get('test', {})
            lines.append(f"| {d['dataset']} / {f['domain']} | {m.get('auc', '-')} | {m.get('recall', '-')} | {m.get('false_positive_rate', '-')} | {'PASS' if f['passed'] else 'HOLD'} |")
    lines += ['', 'See report.json for split identities, validation thresholds, baselines, duplicates and hold reasons.']
    (out/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
    print('Saved:', out, 'passing domains:', report['passing_domains'], '/', len(folds))


if __name__ == '__main__':
    main()
